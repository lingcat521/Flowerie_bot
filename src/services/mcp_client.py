"""McpClient：最小 MCP（Model Context Protocol）客户端。

协议：MCP over HTTP（JSON-RPC 2.0）。
支持方法：
- initialize：握手（成功后发送 notifications/initialized）
- tools/list：获取工具列表
- tools/call：调用工具

安全边界：
- 工具 allowlist 由 McpToolManager 在调用层强制（本客户端只负责协议）
- URL 字面量校验（sanitizer.validate_mcp_server_url）：scheme/userinfo/回环/私网等
- **DNS 解析结果校验 + 连接 pin**（sanitizer.validate_mcp_resolved_ips +
  build_pinned_request_target）：连接前解析并校验主机名，实际连接固定到已校验 IP
  （保留 Host 头与 HTTPS SNI），防止校验后 httpx 二次解析被 DNS rebinding 绕过
- **不跟随重定向**：httpx follow_redirects=False 显式关闭，3xx 按错误处理，
  不会二次跳转到内网（redirect 后重新执行策略由"根本不跟随"保证）
- 会话过期（HTTP 404 / session 类 400）：清空 session/initialized 并重连一次
- 超时 / 取消 / 日志 / 指标 由调用方（ToolManager）负责
"""
import asyncio
import ipaddress
import json
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

import httpx

from src.core.sanitizer import (
    build_pinned_request_target,
    validate_mcp_resolved_ips,
    validate_mcp_server_url,
)
from src.services.mcp_auth import McpAuthStrategy, NoneAuth
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)


class McpError(Exception):
    """MCP 协议/调用错误。"""


def _first_ip(ips: List[str]) -> str:
    """从已校验的解析结果里选第一个可用 IP（规范化 IPv4-mapped IPv6）。"""
    for raw in ips or []:
        try:
            ip = ipaddress.ip_address(str(raw).split("%")[0])
        except ValueError:
            continue
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return str(ip)
    return ""


class McpClient:
    def __init__(self, url: str, name: str = "mcp", timeout: float = 15.0,
                 allowed_hosts: Optional[List[str]] = None,
                 auth: Optional[McpAuthStrategy] = None):
        # SSRF 防线①：构造即校验，非法 URL（内网/回环/私网/非法 scheme/userinfo 等）直接拒绝；
        # allowed_hosts 为用户显式放行的本地/内网主机白名单（管理员明确建立的信任边界）
        ok, reason = validate_mcp_server_url(url, allowed_hosts)
        if not ok:
            raise McpError(f"MCP_SERVER_URL 不合法: {reason}")
        self.url = url
        self.name = name
        self.timeout = timeout
        self.allowed_hosts = list(allowed_hosts or [])
        self._parts = urlsplit(url)
        self._client: Optional[httpx.AsyncClient] = None
        self._session_id: Optional[str] = None
        self._initialized = False
        # 认证策略在构造时注入一次（不在这里解析配置、不读库/env）；None = 无认证
        self._auth: McpAuthStrategy = auth or NoneAuth()

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            # follow_redirects=False 显式关闭：3xx 不会二次跳转（redirect SSRF 边界）
            self._client = httpx.AsyncClient(timeout=self.timeout, follow_redirects=False)
        return self._client

    def auth_info(self) -> Dict[str, Any]:
        """认证状态（供 Core API / 插件 SDK）：只有 type 与 configured，绝不含 secret。"""
        return self._auth.info()

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def _resolve_ips(self, host: str, port: int) -> List[str]:
        """解析主机名 → IP 列表（可被测试覆写，避免真实 DNS）。"""
        infos = await asyncio.get_running_loop().getaddrinfo(host, port)
        return [info[4][0] for info in infos]

    async def _resolve_checked_ips(self) -> List[str]:
        """SSRF 防线②：校验全部 DNS 解析结果并返回它们。"""
        host = (self._parts.hostname or "").lower()
        if not host:
            raise McpError("mcp host missing")
        port = self._parts.port or (443 if self._parts.scheme == "https" else 80)
        try:
            ips = await self._resolve_ips(host, port)
        except Exception as e:  # noqa: BLE001 - 解析失败按拒绝处理
            raise McpError(f"mcp dns resolve failed: {e}") from e
        ok, reason = validate_mcp_resolved_ips(host, ips, self.allowed_hosts)
        if not ok:
            raise McpError(f"MCP DNS 解析结果不合法: {reason}")
        return ips

    async def _check_dns(self) -> None:
        """SSRF 防线②：连接前校验 DNS 解析结果（每次请求前执行，防 DNS rebinding）。

        主机在 MCP_ALLOWED_HOSTS 白名单内 → 放行；否则任何解析出的
        回环/私网/链路本地/组播/保留/未指定 IP 一律拒绝。
        """
        await self._resolve_checked_ips()

    async def _post_payload(self, payload: Dict[str, Any]):
        """带认证发送请求；真实 httpx 客户端连接 pin 到已校验 IP（保留 Host/SNI）。"""
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if self._session_id:
            headers["mcp-session-id"] = self._session_id
        # 认证层统一注入：所有 RPC（initialize / tools/list / tools/call / session 后续请求）
        # 都走这里，不存在漏掉认证的方法；策略本身不含任何 IO
        headers = self._auth.apply(headers)
        ips = await self._resolve_checked_ips()
        client = self._get_client()
        request_url = self.url
        extensions: Optional[Dict[str, Any]] = None
        if isinstance(client, httpx.AsyncClient):
            ip = _first_ip(ips)
            if not ip:
                raise McpError("mcp dns resolve failed: no usable ip")
            try:
                request_url, host_headers, ext = build_pinned_request_target(self.url, ip)
            except ValueError as e:
                raise McpError(f"mcp dns resolve failed: {e}") from e
            headers.update(host_headers)
            extensions = ext or None
        try:
            if isinstance(client, httpx.AsyncClient):
                return await client.post(request_url, headers=headers, json=payload,
                                         extensions=extensions)
            return await client.post(request_url, headers=headers, json=payload)
        except httpx.TimeoutException as e:
            raise McpError(f"mcp timeout: {e}") from e
        except httpx.HTTPError as e:
            raise McpError(f"mcp http error: {e}") from e

    @staticmethod
    def _session_invalid_response(resp) -> bool:
        if resp.status_code == 404:
            return True
        if resp.status_code == 400:
            try:
                return "session" in (resp.text or "").lower()
            except Exception:  # noqa: BLE001
                return False
        return False

    async def _rpc(self, method: str, params: Optional[Dict[str, Any]] = None,
                   _allow_retry: bool = True) -> Dict[str, Any]:
        """发送 JSON-RPC 请求，返回 result（非 error）。"""
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params:
            payload["params"] = params
        resp = await self._post_payload(payload)
        if self._session_invalid_response(resp) and _allow_retry and method != "initialize" \
                and (self._initialized or self._session_id):
            # 会话过期：丢弃旧 session 并重连一次（重新 initialize + initialized 通知）
            self._session_id = None
            self._initialized = False
            await self.initialize()
            return await self._rpc(method, params, _allow_retry=False)
        if resp.status_code != 200:
            if resp.status_code in (400, 404):
                self._session_id = None
                self._initialized = False
            raise McpError(f"mcp http {resp.status_code}")
        session_id = resp.headers.get("mcp-session-id")
        if session_id:
            self._session_id = session_id
        # MCP 可能返回 SSE 流（单事件）或 JSON
        content_type = resp.headers.get("content-type", "")
        text = resp.text
        data = None
        if "text/event-stream" in content_type:
            # 解析 SSE：取第一个 data: 行
            for line in text.splitlines():
                line = line.strip()
                if line.startswith("data:"):
                    try:
                        data = json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        continue
                    break
        else:
            try:
                data = json.loads(text)
            except json.JSONDecodeError as e:
                raise McpError("mcp invalid json response") from e
        if not isinstance(data, dict):
            raise McpError("mcp invalid json response")
        if "error" in data and data["error"] is not None:
            err = data["error"]
            raise McpError(f"mcp rpc error: {err.get('message', err) if isinstance(err, dict) else err}")
        result = data.get("result", {})
        if not isinstance(result, dict):
            return {"_raw": result}
        return result

    async def _notify(self, method: str) -> None:
        """发送 JSON-RPC 通知（无 id）：接受 200/202/204，失败仅记告警不阻塞握手。"""
        try:
            resp = await self._post_payload({"jsonrpc": "2.0", "method": method})
        except McpError as e:
            logger.warning("mcp notification %s failed: %s", method, e)
            return
        if resp.status_code not in (200, 202, 204):
            logger.warning("mcp notification %s http %s", method, resp.status_code)

    async def initialize(self) -> None:
        """MCP 握手（幂等）：initialize 成功后必须发送 notifications/initialized。"""
        if self._initialized:
            return
        await self._rpc("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "flowerie-bot", "version": "2.0.0"},
        }, _allow_retry=False)
        await self._notify("notifications/initialized")
        self._initialized = True

    async def list_tools(self) -> List[Dict[str, Any]]:
        """列出可用工具：[{name, description, inputSchema}]。"""
        await self.initialize()
        result = await self._rpc("tools/list")
        tools = result.get("tools", [])
        return tools if isinstance(tools, list) else []

    async def call_tool(self, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """调用工具，返回 result。"""
        await self.initialize()
        return await self._rpc("tools/call", {"name": tool_name, "arguments": arguments})

    async def read_catalog(self, namespace: str, selector: str = "", *, cursor: str = "",
                           arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if namespace not in ("resources", "prompts"):
            raise ValueError("unknown MCP namespace")
        await self.initialize()
        if not selector:
            return await self._rpc(f"{namespace}/list", {"cursor": cursor} if cursor else {})
        if namespace == "resources":
            return await self._rpc("resources/read", {"uri": selector})
        return await self._rpc("prompts/get", {"name": selector, "arguments": arguments or {}})
