"""Web UI MCP 域处理器（多 server 卡片式编辑/测试）。

从 WebUIServer 拆分（防上帝类）：MCP_SERVERS 结构化读写 + 连通性测试。
"""
import asyncio
import json
import re
from typing import Dict, List, Tuple
from urllib.parse import quote, urlsplit

from aiohttp import web

from src.core.sanitizer import validate_mcp_resolved_ips, validate_mcp_server_url
from src.services.mcp_auth import merge_auth_spec
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)
_MCP_PING_MAX_BYTES = 64 * 1024


class McpPanelMixin:

    def _read_mcp_servers(self) -> List[dict]:
        raw = self.config_service.get_value("MCP_SERVERS") or ""
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return []
        return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []

    def _save_mcp_servers(self, servers: List[dict]) -> Tuple[bool, str]:
        js = json.dumps(servers, ensure_ascii=False, separators=(",", ":"))
        ok, msg = self.config_service.update("MCP_SERVERS", js)
        return ok, msg

    def _mcp_tool_counts(self) -> Dict[str, int]:
        """{server_name: 已同步工具数}，用于卡片显示真实工具数量。"""
        counts: Dict[str, int] = {}
        if self._tool_manager is None:
            return counts
        try:
            for s in getattr(self._tool_manager, "_servers", []) or []:
                counts[getattr(s, "name", "")] = len(getattr(s, "schemas", {}) or {})
        except Exception:  # noqa: BLE001
            pass
        return counts

    def _get_mcp_test_status(self) -> Dict[str, tuple]:
        """{server_name: (ok, msg)} 最近一次测试结果（用于卡片显示）。"""
        out: Dict[str, tuple] = {}
        for k, v in self.config_service.repository.list_prefs():
            if k.startswith("mcp_test_"):
                name = k[len("mcp_test_"):]
                ok_str, _, msg = v.partition("|")
                out[name] = (ok_str == "ok", msg)
        return out

    def _mcp_allowed_hosts(self) -> List[str]:
        """读取管理员显式配置的 MCP_ALLOWED_HOSTS（唯一允许内网/回环的信任边界）。"""
        raw = getattr(getattr(self, "config", None), "MCP_ALLOWED_HOSTS", None)
        if isinstance(raw, str):
            return [h.strip() for h in raw.split(",") if h.strip()]
        return [str(h).strip() for h in (raw or []) if str(h).strip()]

    @staticmethod
    def _mcp_server_error(name: str, url: str, tools: str,
                          allowed_hosts: list | None = None) -> str:
        if not name:
            return "名称必填"
        if not re.fullmatch(r"[A-Za-z0-9_.\-]+", name):
            return "名称只能含字母/数字/点/横线/下划线"
        if not url:
            return "地址必填"
        if not re.match(r"^(https?|sse)://", url):
            return "地址需以 http:// https:// 或 sse:// 开头"
        ok, reason = validate_mcp_server_url(url, allowed_hosts)
        if not ok:
            return f"地址不合法（不允许回环/私网/链路本地等目标）：{reason}"
        for token in (t.strip() for t in tools.split(",") if t.strip()):
            if not re.fullmatch(r"[A-Za-z0-9_.\-]+", token):
                return f"工具名非法: {token}"
        return ""

    async def _mcp_ping(self, url: str, timeout: int) -> Tuple[bool, str]:
        """测试 MCP server 连通性：SSRF 校验（URL + DNS IP）+ 不跟随重定向 + 限制响应体。"""
        allowed_hosts = self._mcp_allowed_hosts()
        ok, reason = validate_mcp_server_url(url, allowed_hosts)
        if not ok:
            if reason.startswith("scheme_rejected"):
                return False, "地址需以 http:// https:// 开头"
            return False, f"地址不合法：{reason}"
        try:
            parts = urlsplit(str(url).strip())
            host = (parts.hostname or "").lower()
            port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
        except ValueError:
            return False, "地址不合法：invalid_url"
        if not host:
            return False, "地址不合法：host_missing"
        total_timeout = max(1, min(int(timeout or 15), 30))
        try:
            loop = asyncio.get_running_loop()
            infos = await asyncio.wait_for(loop.getaddrinfo(host, port), timeout=total_timeout)
            ips = [info[4][0] for info in infos]
        except Exception:  # noqa: BLE001 - DNS 失败/超时按拒绝处理
            return False, "连接失败：DNS 解析失败或地址不可达"
        ok, reason = validate_mcp_resolved_ips(host, ips, allowed_hosts)
        if not ok:
            return False, f"地址不合法：{reason}"
        import aiohttp as _aiohttp
        payload = {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                       "clientInfo": {"name": "flowerie", "version": "2.0.0"}},
        }
        try:
            async with _aiohttp.ClientSession() as sess:
                async with sess.post(url, json=payload, allow_redirects=False,
                                     timeout=_aiohttp.ClientTimeout(total=total_timeout)) as resp:
                    if 300 <= resp.status < 400:
                        return False, f"HTTP {resp.status}，已拒绝重定向"
                    if resp.status >= 400:
                        return False, f"HTTP {resp.status}，连接失败"
                    raw = await resp.content.read(_MCP_PING_MAX_BYTES + 1)
                    if len(raw) > _MCP_PING_MAX_BYTES:
                        return False, "响应过大，已拒绝"
                    try:
                        data = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        return False, f"HTTP {resp.status} 返回非 JSON"
                    info = data.get("result", {}).get("serverInfo", {}) if isinstance(data, dict) else {}
                    server = info.get("name", "MCP") if isinstance(info, dict) else "MCP"
                    version = info.get("version", "") if isinstance(info, dict) else ""
                    return True, f"连接成功：{server} {version}".strip()
        except Exception as e:  # noqa: BLE001
            return False, f"连接失败：{e}"

    @staticmethod
    def _form_flag(form, name: str) -> bool:
        """表单复选框：真 aiohttp 用 getall，测试桩用 get。"""
        if hasattr(form, "getall"):
            return name in form and "1" in form.getall(name)
        return bool(form.get(name, ""))

    def _form_auth(self, form, index, servers):
        """按表单组装 auth（留空 = 保持原 secret；勾选清除才删除）。返回 (spec, error)。"""
        prev = None
        if index is not None and 0 <= index < len(servers):
            prev = servers[index].get("auth")
        return merge_auth_spec(
            form.get("mcp_auth_type", "none"), prev,
            token=str(form.get("mcp_auth_token", "") or ""),
            header=str(form.get("mcp_auth_header", "") or ""),
            username=str(form.get("mcp_auth_username", "") or ""),
            password=str(form.get("mcp_auth_password", "") or ""),
            clear=self._form_flag(form, "mcp_auth_clear"),
        )

    async def _handle_panel_mcp_edit(self, request: web.Request) -> web.Response:
        if not self._check_token(request):
            return web.HTTPFound("/panel")
        form = await request.post()
        action = str(form.get("mcp_action", "") or "save").strip()
        servers = self._read_mcp_servers()
        raw_index = str(form.get("mcp_index", "")).strip()
        index = None
        if raw_index or action in ("delete", "toggle", "test", "edit"):
            try:
                index = int(raw_index)
            except ValueError:
                index = -1
            original = form.get("mcp_original_name")
            if not 0 <= index < len(servers) or (
                original is not None and servers[index].get("name") != original
            ):
                return web.HTTPFound("/panel?cat=MCP&msg=" + quote("服务器列表已变化，请刷新后重试") + "&err=1")
        if action == "delete":
            servers.pop(index)
            ok, msg = self._save_mcp_servers(servers)
            return web.HTTPFound(f"/panel?cat=MCP&msg={quote(msg)}&err={'1' if not ok else ''}")
        if action == "toggle":
            target = servers[index]
            target["enabled"] = not bool(target.get("enabled", True))
            ok, msg = self._save_mcp_servers(servers)
            if ok:
                state = "已启用" if target["enabled"] else "已停用"
                msg = f"{target.get('name', '')} {state}"
            return web.HTTPFound(f"/panel?cat=MCP&msg={quote(msg)}&err={'1' if not ok else ''}")
        if action == "test":
            tgt = servers[index]
            ok, msg = await self._mcp_ping(str(tgt.get("url", "")), int(tgt.get("timeout", 15) or 15))
            self._set_pref(f"mcp_test_{tgt.get('name', index)}", ("ok" if ok else "err") + "|" + msg)
            return web.HTTPFound(f"/panel?cat=MCP&msg={quote(msg)}&err={'1' if not ok else ''}")
        # 添加 / 保存
        name = str(form.get("mcp_name", "") or "").strip()
        url = str(form.get("mcp_url", "") or "").strip()
        tools = ",".join(t.strip() for t in str(form.get("mcp_tools", "") or "").split(",") if t.strip())
        try:
            timeout = int(form.get("mcp_timeout", "15") or 15)
            if timeout < 1:
                timeout = 15
        except (TypeError, ValueError):
            timeout = 15
        enabled = self._form_flag(form, "mcp_enabled")
        err = self._mcp_server_error(name, url, tools, self._mcp_allowed_hosts())
        if err:
            return web.HTTPFound(f"/panel?cat=MCP&msg={quote(err)}&err=1")
        if action not in ("save", "edit", "add") or (action == "add" and index is not None):
            return web.HTTPFound("/panel?cat=MCP&msg=" + quote("无效操作") + "&err=1")
        if any(i != index and item.get("name") == name for i, item in enumerate(servers)):
            return web.HTTPFound(f"/panel?cat=MCP&msg={quote('名称已存在：' + name)}&err=1")
        auth_spec, auth_err = self._form_auth(form, index, servers)
        if auth_err:
            return web.HTTPFound(f"/panel?cat=MCP&msg={quote(auth_err)}&err=1")
        new_srv = {"name": name, "url": url, "allowed_tools": tools, "timeout": timeout,
                   "enabled": enabled, "auth": auth_spec}
        if index is not None:
            old = servers[index]
            # Keep inherited defaults dynamic when editing unrelated fields.
            if old.get("allowed_tools") is None and old.get("tools") is None:
                default_tools = self.config_service.get_value("MCP_ALLOWED_TOOLS") or ""
                if tools == ",".join(t.strip() for t in default_tools.split(",") if t.strip()):
                    del new_srv["allowed_tools"]
            if old.get("timeout") is None and timeout == int(self.config_service.get_value("MCP_TIMEOUT") or 15):
                del new_srv["timeout"]
            servers[index] = new_srv
            local_msg = f"MCP 服务器「{name}」已更新（重启后生效）"
        else:
            servers.append(new_srv)
            local_msg = f"已添加 MCP 服务器「{name}」（重启后生效）"
        ok, msg = self._save_mcp_servers(servers)
        if not ok:
            return web.HTTPFound(f"/panel?cat=MCP&msg={quote(msg)}&err=1")
        return web.HTTPFound(f"/panel?cat=MCP&msg={quote(local_msg)}")
