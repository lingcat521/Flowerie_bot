"""Web UI 认证域处理器（登录/注册/token/API JSON 接口）。

从 WebUIServer 拆分（防上帝类）：只包含认证与会话相关处理器，
通过 self 访问 WebUIServer 核心（_tokens/_login_fails/_verify_admin 等）。
"""
import json
import time
from urllib.parse import urlsplit

from aiohttp import web

from src.config_store.store import redact_config_value
from src.services.web_ui_assets import render_login_page, render_register_page
from src.services.webui_render.util import is_structured_secret_key
from src.utils.logging_setup import get_logger, get_recent_logs
from src.utils.metrics import registry

logger = get_logger(__name__)


def extract_request_token(request: web.Request) -> str:
    """提取本次请求实际使用的 token（Bearer 优先，否则 Cookie）。"""
    auth = request.headers.get("Authorization", "")
    token = auth[7:] if auth.startswith("Bearer ") else ""
    if not token:
        token = request.cookies.get("fb_token", "")
    return token


def record_login_fail(fails: dict, ip: str, now: float,
                      window: float = 60.0, limit: int = 512) -> None:
    """记录一次登录失败；有界清理过期/最旧 IP，绝不整表 clear 重置锁定。"""
    if len(fails) >= limit:
        cutoff = now - window
        for key in list(fails):
            kept = [t for t in fails[key] if t > cutoff]
            if kept:
                fails[key] = kept
            else:
                fails.pop(key, None)
        while len(fails) >= limit:
            oldest = min(fails, key=lambda k: min(fails[k]))
            fails.pop(oldest, None)
    entries = fails.setdefault(ip, [])
    entries.append(now)
    if len(entries) > 64:
        del entries[:-64]


def _url_host_port(value: str, fallback_scheme: str = ""):
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = urlsplit(raw if "://" in raw else "//" + raw)
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return None
    if not host:
        return None
    if port is None:
        scheme = (parsed.scheme or fallback_scheme or "").lower()
        if scheme == "http":
            port = 80
        elif scheme == "https":
            port = 443
    return host, port


def _same_host(url: str, host: str, scheme: str = "") -> bool:
    origin = _url_host_port(url)
    target = _url_host_port(host, scheme)
    return origin is not None and target is not None and origin == target


def _origin_proof_ok(request: web.Request, *, require: bool) -> bool:
    origin = request.headers.get("Origin", "")
    sfs = request.headers.get("Sec-Fetch-Site", "")
    referer = request.headers.get("Referer", "")
    if sfs:
        return sfs.lower() == "same-origin"
    scheme = getattr(request, "scheme", "")
    if origin:
        return _same_host(origin, request.host, scheme)
    if referer:
        return _same_host(referer, request.host, scheme)
    return not require


async def _json_object(request: web.Request):
    """解析 JSON 对象：拒绝非 JSON Content-Type、非 UTF-8/畸形 JSON 及非对象值。"""
    ctype = str(request.headers.get("Content-Type", "") or "").split(";", 1)[0].strip().lower()
    if ctype and ctype != "application/json":
        return None
    try:
        body = await request.json()
    except (TypeError, ValueError):
        return None
    return body if isinstance(body, dict) else None


def _request_is_https(request: web.Request, config) -> bool:
    """仅当本次请求实际为 HTTPS（或显式信任代理的 X-Forwarded-Proto=https）才置 Secure。"""
    if bool(getattr(request, "secure", False)):
        return True
    if str(getattr(request, "scheme", "")).lower() == "https":
        return True
    if getattr(config, "WEB_UI_TRUST_PROXY", False):
        proto = str(request.headers.get("X-Forwarded-Proto", "") or "").split(",")[0].strip().lower()
        if proto == "https":
            return True
    return False


@web.middleware
async def webui_csrf_middleware(request: web.Request, handler):
    """Cookie 会话的写请求必须携带同源证据（Origin/Referer/Sec-Fetch-Site）。

    - Bearer token 请求（脚本/API）不受 CSRF 影响，直接放行；
    - Cookie 会话的 POST/PUT/PATCH/DELETE 必须来自同源；缺失/跨站一律 403；
    - 登录/注册写请求若带跨站 Origin/Sec-Fetch-Site 也拒绝（登录 CSRF）；
    - HTTPS 响应补 HSTS。
    """
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        auth = request.headers.get("Authorization", "")
        cookie = request.cookies.get("fb_token", "")
        if cookie and not auth.startswith("Bearer "):
            if not _origin_proof_ok(request, require=True):
                return web.json_response({"error": "CSRF 校验失败（非同源请求）"}, status=403)
        elif request.path in ("/panel/login", "/panel/register",
                               "/api/login", "/api/register"):
            if not _origin_proof_ok(request, require=False):
                return web.json_response({"error": "CSRF 校验失败（非同源请求）"}, status=403)
    resp = await handler(request)
    if bool(getattr(request, "secure", False)) and isinstance(resp, web.StreamResponse):
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return resp


class AuthPanelMixin:

    async def _handle_login(self, request: web.Request) -> web.Response:
        ip = request.remote or "unknown"
        if self._login_blocked(ip):
            return web.json_response({"error": "登录尝试过多，请稍后再试"}, status=429)
        body = await _json_object(request)
        if body is None:
            return web.json_response({"error": "请求格式错误"}, status=400)
        username = str(body.get("username", ""))
        password = str(body.get("password", ""))
        if self._verify_admin(username, password):
            token = self._issue_token()
            logger.info("web_ui login success", extra={"event": "config_reload"})
            return web.json_response({"token": token, "expires_in": getattr(self.config, "WEB_UI_TOKEN_TTL_SECONDS", 3600)})
        self._record_login_fail(ip)
        return web.json_response({"error": "用户名或密码错误"}, status=401)

    async def _handle_register(self, request: web.Request) -> web.Response:
        """注册（仅 Bootstrap：系统从未初始化管理员账号时创建第一个管理员）。

        安全设计（Bootstrap Lock）：
        - 一旦系统已初始化（.env 或 settings.db 存在管理凭据），公开注册永久关闭 → 403
        - 未初始化时无需任何口令验证（首次搭建）；并发注册由原子 CAS 保证仅一个成功
        - 初始化后改账号一律走登录态 /panel/account/credentials（需当前密码）
        """
        if self.config_service.admin_initialized():
            return web.json_response(
                {"error": "系统已完成初始化，公开注册已关闭（攻击者无法再自建管理员账号）"},
                status=403)
        ip = request.remote or "unknown"
        if self._login_blocked(ip):
            return web.json_response({"error": "尝试过多，请稍后再试"}, status=429)
        body = await _json_object(request)
        if body is None:
            return web.json_response({"error": "请求格式错误"}, status=400)
        username = str(body.get("username", ""))
        password = str(body.get("password", ""))
        ok, message = self.config_service.register_user(username, password)
        if not ok:
            return web.json_response({"error": message}, status=400)
        logger.info("web_ui register success user=%s", username, extra={"event": "config_reload"})
        return web.json_response({"ok": True, "message": message})

    async def _handle_logout(self, request: web.Request) -> web.Response:
        if not self._check_token(request):
            return web.json_response({"error": "未认证"}, status=401)
        extractor = getattr(self, "_request_token", None)
        if callable(extractor):
            token = extractor(request)
        else:
            auth = request.headers.get("Authorization", "")
            token = auth[7:] if auth.startswith("Bearer ") else request.cookies.get("fb_token", "")
        if token:
            self._tokens.pop(token, None)
        cookie = request.cookies.get("fb_token", "")
        if cookie:
            self._tokens.pop(cookie, None)
        resp = web.json_response({"ok": True})
        if cookie:
            resp.del_cookie("fb_token")
        return resp

    async def _handle_get_config(self, request: web.Request) -> web.Response:
        if not self._check_token(request):
            return web.json_response({"error": "未认证"}, status=401)
        configs = []
        for item in self.config_service.list_configs():
            entry = dict(item)
            if is_structured_secret_key(entry.get("key")):
                entry["current"] = redact_config_value(entry.get("key"), entry.get("current"))
            configs.append(entry)
        return web.json_response({"configs": configs},
                                 headers={"Cache-Control": "no-store"})

    async def _handle_update_config(self, request: web.Request) -> web.Response:
        if not self._check_token(request):
            return web.json_response({"error": "未认证"}, status=401)
        body = await _json_object(request)
        if body is None:
            return web.json_response({"error": "请求格式错误"}, status=400)
        key = str(body.get("key", ""))
        value = body.get("value")
        ok, message = self.config_service.update(key, "" if value is None else str(value))
        status = 200 if ok else 400
        return web.json_response({"ok": ok, "message": message}, status=status)

    async def _handle_get_message_analysis(self, request: web.Request) -> web.Response:
        if not self._check_token(request):
            return web.json_response({"error": "未认证"}, status=401)
        return web.json_response(self.config_service.message_analysis_get())

    async def _handle_update_message_analysis(self, request: web.Request) -> web.Response:
        if not self._check_token(request):
            return web.json_response({"error": "未认证"}, status=401)
        try:
            values = await request.json()
        except ValueError:
            return web.json_response({"ok": False, "error": "请求格式错误"}, status=400)
        result = self.config_service.message_analysis_update(values)
        status = 200 if result["ok"] else 500 if result.get("code") == "write_failed" else 400
        return web.json_response(result, status=status)

    async def _handle_status(self, request: web.Request) -> web.Response:
        if not self._check_token(request):
            return web.json_response({"error": "未认证"}, status=401)
        from src.utils.banner import app_version
        status = {
            "version": app_version(),
            "uptime_seconds": int(time.time() - self._started_at),
            "config_count": len(self.config_service.list_configs()),
        }
        if self._status_provider is not None:
            try:
                status.update(self._status_provider())
            except Exception:  # noqa: BLE001
                pass
        # 指标摘要（低基数，聚合值）
        status["metrics"] = {k: v for k, v in registry.snapshot().items() if k in (
            "received_messages_total", "ws_events_total", "processed_messages_total",
            "rejected_messages_total",
            "ai_requests_total", "ai_attempts_total", "ai_success_total", "ai_failure_total",
            "memory_read_total", "memory_write_total", "message_send_failure_total",
            "mcp_calls_total", "mcp_call_failures_total")}
        return web.json_response(status)

    async def _handle_logs(self, request: web.Request) -> web.Response:
        if not self._check_token(request):
            return web.json_response({"error": "未认证"}, status=401)
        try:
            limit = int(request.query.get("limit", "100"))
        except ValueError:
            limit = 100
        return web.json_response({"logs": get_recent_logs(limit=max(1, min(limit, 500)))})

    async def _handle_root_redirect(self, request: web.Request) -> web.Response:
        """JS 版已移除：根路径与 /webui 重定向到无 JS 面板 /panel。"""
        return web.HTTPFound("/panel")

    async def _handle_panel_login(self, request: web.Request) -> web.Response:
        ip = request.remote or "unknown"
        if self._login_blocked(ip):
            return web.Response(text=render_login_page("尝试过多，请稍后再试"),
                                content_type="text/html", charset="utf-8")
        form = await request.post()
        username = str(form.get("username", ""))
        password = str(form.get("password", ""))
        if self._verify_admin(username, password):
            token = self._issue_token()
            resp = web.HTTPFound("/panel")
            secure_cookie = _request_is_https(request, self.config)
            resp.set_cookie("fb_token", token, httponly=True, samesite="Strict",
                            secure=secure_cookie,
                            max_age=max(60, getattr(self.config, "WEB_UI_TOKEN_TTL_SECONDS", 3600)))
            logger.info("web_ui panel login success", extra={"event": "config_reload"})
            return resp
        self._record_login_fail(request.remote or "unknown")
        return web.Response(text=render_login_page("用户名或密码错误"),
                            content_type="text/html", charset="utf-8")

    async def _handle_panel_register_page(self, request: web.Request) -> web.Response:
        if self.config_service.admin_initialized():
            return web.Response(text=render_register_page(
                "系统已完成初始化，公开注册已关闭。修改账号请用现有账号登录后，"
                "到「用户状态」页操作。", ok=False, closed=True),
                content_type="text/html", charset="utf-8")
        return web.Response(text=render_register_page(), content_type="text/html", charset="utf-8")

    async def _handle_panel_register(self, request: web.Request) -> web.Response:
        """Bootstrap 注册（同 /api/register）：仅系统未初始化时可用。"""
        if self.config_service.admin_initialized():
            return web.Response(text=render_register_page(
                "系统已完成初始化，公开注册已关闭。", ok=False, closed=True),
                content_type="text/html", charset="utf-8")
        ip = request.remote or "unknown"
        if self._login_blocked(ip):
            return web.Response(text=render_register_page("尝试过多，请稍后再试", ok=False),
                                content_type="text/html", charset="utf-8")
        form = await request.post()
        username = str(form.get("username", ""))
        password = str(form.get("password", ""))
        ok, message = self.config_service.register_user(username, password)
        return web.Response(text=render_register_page(message, ok=ok, closed=False),
                            content_type="text/html", charset="utf-8")

    async def _handle_panel_logout(self, request: web.Request) -> web.Response:
        token = request.cookies.get("fb_token", "")
        self._tokens.pop(token, None)
        resp = web.HTTPFound("/panel")
        resp.del_cookie("fb_token")
        return resp
