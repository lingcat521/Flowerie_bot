"""插件 http_request action 的受限 HTTP 客户端（继承 MCP 同款 SSRF 防线）。

- 仅 http/https + 无 userinfo + 回环/私网/链路本地/组播/保留/0.0.0.0/.local 拒绝
- DNS 解析结果再校验（防 DNS rebinding）
- 不跟随重定向（3xx 判失败，防 redirect 到内网）
- 仅 GET / POST / PUT / DELETE / HEAD；请求体与响应体都有大小上限；响应体截断返回
- 日志不记录任何 URL 查询串（防 access_token 泄漏）
"""
import asyncio
from typing import Any, Dict
from urllib.parse import urlsplit, urlunsplit

from src.core.sanitizer import (
    build_pinned_request_target,
    validate_mcp_resolved_ips,
    validate_mcp_server_url,
)
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)

ALLOWED_METHODS = ("GET", "POST", "PUT", "DELETE", "HEAD")
DEFAULT_MAX_BODY_BYTES = 256 * 1024      # 请求体上限 256KB
DEFAULT_MAX_RESPONSE_BYTES = 256 * 1024  # 响应体上限 256KB
DEFAULT_TIMEOUT = 10.0


def redact_url(url: str) -> str:
    """去除 URL 查询串（access_token 等敏感参数绝不进日志/UI）。"""
    try:
        parts = urlsplit(url)
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", parts.fragment))
    except ValueError:
        return "<invalid-url>"


class PluginHttpError(Exception):
    pass


async def assert_ssrf_ok(url: str) -> None:
    """SSRF 双闸校验（字面量 + DNS 解析结果），供下载等扩展复用；失败抛 PluginHttpError。"""
    try:
        ok, reason = validate_mcp_server_url(url)
    except ValueError as exc:
        raise PluginHttpError(f"invalid url: {exc}") from exc
    if not ok:
        raise PluginHttpError(reason)
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise PluginHttpError(f"invalid url: {exc}") from exc
    await _check_dns(parts)


async def _check_dns(parts) -> list:
    try:
        host = (parts.hostname or "").lower()
        if not host:
            raise PluginHttpError("host missing")
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError as exc:
        raise PluginHttpError(f"invalid host or port: {exc}") from exc
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port)
    except Exception as e:  # noqa: BLE001
        raise PluginHttpError(f"dns resolve failed: {type(e).__name__}") from e
    ips = [info[4][0] for info in infos]
    try:
        ok, reason = validate_mcp_resolved_ips(host, ips, [])
    except (ValueError, UnicodeError) as exc:
        raise PluginHttpError(f"dns rejected: {type(exc).__name__}") from exc
    if not ok:
        raise PluginHttpError(f"dns rejected: {reason}")
    return ips


async def ssrf_request_target(url: str):
    """SSRF 双闸校验并返回 (固定 IP URL, 额外头, httpx extensions)；失败抛 PluginHttpError。"""
    try:
        ok, reason = validate_mcp_server_url(url)
    except ValueError as exc:
        raise PluginHttpError(f"invalid url: {exc}") from exc
    if not ok:
        raise PluginHttpError(reason)
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise PluginHttpError(f"invalid url: {exc}") from exc
    ips = await _check_dns(parts)
    if isinstance(ips, list) and ips:
        try:
            pinned_url, host_headers, extensions = build_pinned_request_target(url, ips[0])
            return pinned_url, host_headers, extensions
        except ValueError as exc:
            raise PluginHttpError(f"pin failed: {exc}") from exc
    return url, {}, {}


async def plugin_http_request(payload: Dict[str, Any],
                              max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
                              timeout: float = DEFAULT_TIMEOUT) -> Dict[str, Any]:
    """执行受限 HTTP 请求。payload: {url, method?, headers?, body?, json?}"""
    import httpx

    if not isinstance(payload, dict):
        return {"ok": False, "error": "payload 必须是对象"}
    url = str(payload.get("url") or "").strip()
    if not url:
        return {"ok": False, "error": "url 为空"}
    method = str(payload.get("method") or "GET").upper()
    if method not in ALLOWED_METHODS:
        return {"ok": False, "error": f"method 仅支持 {', '.join(ALLOWED_METHODS)}"}
    try:
        ok, reason = validate_mcp_server_url(url)
        if not ok:
            return {"ok": False, "error": f"SSRF 防护拒绝: {reason}"}
        parts = urlsplit(url)
        _ = parts.port
    except ValueError as e:
        return {"ok": False, "error": f"SSRF 防护拒绝: URL 不合法: {e}"}
    try:
        ips = await _check_dns(parts)
    except PluginHttpError as e:
        return {"ok": False, "error": f"SSRF 防护拒绝: {e}"}
    headers = payload.get("headers") if isinstance(payload.get("headers"), dict) else {}
    clean_headers = {}
    for k, v in headers.items():
        k = str(k)[:64]
        if k.lower() in ("host", "authorization", "proxy-authorization", "cookie") \
                or k.lower().startswith("x-"):
            continue  # 禁止伪造 Host / 传递敏感头
        clean_headers[k] = str(v)[:256]
    request_url = url
    extensions = {}
    if isinstance(ips, list) and ips:
        try:
            request_url, host_headers, extensions = build_pinned_request_target(url, ips[0])
            clean_headers.update(host_headers)
        except ValueError as e:
            return {"ok": False, "error": f"SSRF 防护拒绝: pin failed: {e}"}
    body = payload.get("body")
    json_data = payload.get("json")
    if json_data is not None and not isinstance(json_data, (dict, list)):
        return {"ok": False, "error": "json 必须是对象或数组"}
    if body is not None and len(str(body)) > DEFAULT_MAX_BODY_BYTES:
        return {"ok": False, "error": f"请求体超过 {DEFAULT_MAX_BODY_BYTES} 字节"}
    request_data = {"content": body, "json": json_data} if method in ("POST", "PUT") else {}
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=min(timeout, 5.0)),
            follow_redirects=False,
        ) as client:
            stream_kwargs = dict(request_data)
            if extensions:
                stream_kwargs["extensions"] = extensions
            async with client.stream(method, request_url, headers=clean_headers,
                                     **stream_kwargs) as resp:
                if resp.status_code >= 300:
                    return {"ok": False, "error": f"HTTP {resp.status_code}（重定向一律拒绝）",
                            "status": resp.status_code}
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    if len(buf) + len(chunk) > max_response_bytes:
                        return {"ok": False, "error": f"响应超过 {max_response_bytes} 字节（已截断）",
                                "status": resp.status_code, "truncated": True}
                    buf.extend(chunk)
                text = buf.decode("utf-8", errors="replace")
                result: Dict[str, Any] = {
                    "ok": True,
                    "status": resp.status_code,
                    "content_type": (resp.headers.get("content-type") or "")[:64],
                    "body": text[:max_response_bytes],
                    "truncated": len(text) > max_response_bytes,
                }
                if resp.status_code == 200 and method == "GET":
                    result["redirected"] = False
                return result
    except httpx.TimeoutException:
        return {"ok": False, "error": f"请求超时（>{timeout}s）"}
    except httpx.HTTPError as e:
        return {"ok": False, "error": f"请求失败: {type(e).__name__}"}
    except (ValueError, UnicodeError) as e:
        return {"ok": False, "error": f"请求失败（URL 不合法或无法编码）: {type(e).__name__}"}
