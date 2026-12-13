"""平台化工作区的路由分发（3.0 阶段四，纯新增模块）。

契约源：3.0.0.txt §4「建议路由使用 ``/panel/platforms/{platform}/accounts/{account}/…``」
与 docs/3.0/design.md §7（文件布局）。

本模块属于 Web UI 应用服务器面（与 ``webui_panels/*`` 同类：使用 aiohttp 的
``web`` 模块做 HTTP 路由与响应，**不**做协议传输——协议传输一律在 src/transport）。

职责：
- 路由分发：总览首页 / 软件首页 / 账号工作区（概览·会话·连接·诊断·配置覆盖）/
  连接向导 / 添加账号 / 系统与插件应用骨架页。
- 账号与授权核对：GET 与 POST 都从路由参数核对账号存在、账号属于该软件，
  并沿用 ``web_ui.py`` 的会话鉴权（``_check_token``，导入复用，不另造体系）。
- 旧入口重定向：把 ``platform_nav.LEGACY_ROUTE_MAP`` 落成真实路由（旧 URL →
  新位置 302）；存在多个候选账号时落到账号选择器页。

零 JavaScript：所有写入都是标准服务端表单 POST。数据一律从三库真实读取，
无数据则如实渲染「暂无 / 未连接」。
"""
from __future__ import annotations

import functools
import re
import time
from html import escape
from typing import Any, Callable, Optional
from urllib.parse import quote

from aiohttp import web

from src.config_store.schema import SCOPE_ACCOUNT
from src.config_store.store import ConfigConflictError, EnvManagedError
from src.identity.models import (
    AccountBinding,
    AccountRecord,
    ConnectionRecord,
    PlatformRecord,
    new_account_id,
    new_binding_id,
    new_connection_id,
)
from src.services.webui_render.platform_nav import LEGACY_ROUTE_MAP, resolve_legacy_route
from src.services.webui_render.platform_pages import (
    ACCOUNT_PAGE_CHATS,
    ACCOUNT_PAGE_CONFIG,
    ACCOUNT_PAGE_CONNECTIONS,
    ACCOUNT_PAGE_DIAGNOSTICS,
    ACCOUNT_PAGE_OVERVIEW,
    account_page_url,
    render_account_chats,
    render_account_config,
    render_account_connections,
    render_account_diagnostics,
    render_account_overview,
    render_account_selector,
    render_add_account,
    render_connection_wizard,
    render_overview_home,
    render_platform_home,
    render_platform_page,
    render_skeleton,
)
from src.services.webui_render.platform_services import (
    PlatformServices,
    account_status_map,
    app_get,
    collect_problems,
    get_platform_services,
    get_reverse_ws_endpoint,
    pending_event_counts,
)

# 旧入口重定向白名单：与既有字面 GET 路由冲突的旧入口不注册（/panel/nicknames
# 已是既有页面路由，见下），其余条目全部落成真实重定向路由。
LEGACY_REDIRECT_KEYS = tuple(key for key in LEGACY_ROUTE_MAP if key != "nicknames")

_SYSTEM_SECTIONS = (
    ("config", "配置 · 全局默认值"), ("files", "文件解析"), ("search", "搜索"),
    ("automation", "自动化"), ("persona", "人格 · 通用模板"), ("appearance", "外观"),
    ("logs", "日志 · 跨平台"), ("users", "用户状态 · 管理员"),
)
_SYSTEM_SECTION_TITLES = dict(_SYSTEM_SECTIONS)
_APPS_SECTIONS = ("安装", "版本与依赖", "升级与回滚", "部署范围（软件 / 账号 / 会话）")

_PLATFORM_ID_PATTERN = r"[A-Za-z0-9_.\-]{1,32}"
_ACCOUNT_ID_PATTERN = r"acc_[0-9a-f]{8}"
_PLATFORM_ID_RE = re.compile(_PLATFORM_ID_PATTERN)


def _esc(value) -> str:
    return escape("" if value is None else str(value))


def _theme(request: Any) -> str:
    server = app_get(request, "webui_server")
    get_prefs = getattr(server, "_get_prefs", None)
    if not callable(get_prefs):
        return "default"
    try:
        return str(get_prefs().get("theme") or "default")
    except Exception:  # noqa: BLE001 - 主题读取失败回落默认，不阻断页面
        return "default"


def _message(text: str, ok: bool) -> str:
    from src.services.webui_render.pages import render_message
    return render_message(text, ok) if text else ""


def _page(request: web.Request, body_html: str, *, page_title: str,
          page_description: str = "", page_key: str = "platform",
          msg_html: str = "", current_platform: str = "",
          current_account: str = "") -> web.Response:
    """统一页面壳：构建软件导航（真实数据）并渲染。"""
    from src.services.webui_render.platform_nav import build_platform_nav

    services = get_platform_services(request)
    repo = services.account_repo
    nav = build_platform_nav(
        repo.list_platforms(), repo.list(),
        status_map=account_status_map(repo),
        pending_map=pending_event_counts(request),
        current_platform=current_platform,
        current_account=current_account,
    )
    return web.Response(
        text=render_platform_page(
            body_html=body_html, nav=nav, msg_html=msg_html,
            page_title=page_title, page_description=page_description,
            page_key=page_key, theme=_theme(request),
        ),
        content_type="text/html", charset="utf-8",
    )


def _require_auth(check_token: Callable[[web.Request], bool]) -> Callable:
    """会话鉴权装饰器：未登录一律 302 到 /panel（登录页），零 JS 表单同样受保护。"""

    def decorator(handler: Callable) -> Callable:
        @functools.wraps(handler)
        async def wrapper(request: web.Request) -> web.StreamResponse:
            if not check_token(request):
                raise web.HTTPFound("/panel")
            return await handler(request)

        return wrapper

    return decorator


def _resolve_account(services: PlatformServices, platform_id: str,
                     account_id: str) -> tuple[AccountRecord, PlatformRecord]:
    """从路由参数核对账号：存在 + 属于该软件，否则 404（GET/POST 同一核对）。"""
    repo = services.account_repo
    account = repo.get(account_id)
    platform = next((p for p in repo.list_platforms() if p.platform_id == platform_id), None)
    if account is None or platform is None or account.platform_id != platform_id:
        raise web.HTTPNotFound(text="账号或软件不存在")
    return account, platform


def _bindings(services: PlatformServices,
              account: AccountRecord) -> list[tuple[AccountBinding, Optional[ConnectionRecord]]]:
    repo = services.account_repo
    return [(binding, repo.get_connection(binding.connection_id))
            for binding in repo.list_bindings(account.account_id)]


def _recent_failures(request: web.Request, account_id: str) -> list:
    injected = app_get(request, "platform_recent_failures")
    if not isinstance(injected, dict):
        return []
    value = injected.get(account_id)
    return list(value) if isinstance(value, list) else []


# --- 总览首页 ---


async def handle_overview(request: web.Request) -> web.Response:
    services = get_platform_services(request)
    repo = services.account_repo
    body = render_overview_home(
        repo.list_platforms(), repo.list(),
        status_map=account_status_map(repo),
        pending_map=pending_event_counts(request),
        problems=collect_problems(repo),
    )
    return _page(request, body, page_title="总览",
                 page_description="各软件、已连接账号、待处理事件和需要人工处理的问题。",
                 current_platform="overview")


# --- 骨架页（系统 / 插件应用：旧入口重定向的落点，内容由后续阶段迁入） ---


async def handle_apps(request: web.Request) -> web.Response:
    body = render_skeleton("插件应用", "插件的包、版本、依赖、升级、回滚与部署范围。"
                           "软件内部的「应用」页只管理当前账号的授权。", _APPS_SECTIONS)
    return _page(request, body, page_title="插件应用", current_platform="apps")


async def handle_system(request: web.Request) -> web.Response:
    body = render_skeleton("系统", "模型、搜索、MCP、文件解析、全局默认值、凭据引用、"
                             "外观、管理员、备份与跨平台日志。", [label for _, label in _SYSTEM_SECTIONS])
    return _page(request, body, page_title="系统", current_platform="system")


async def handle_system_section(request: web.Request) -> web.Response:
    section = request.match_info["section"]
    label = _SYSTEM_SECTION_TITLES.get(section)
    if label is None:
        raise web.HTTPNotFound(text="未知系统页面")
    body = render_skeleton(f"系统 · {label}", "该区块内容由后续阶段从既有面板迁入，"
                           "本阶段只提供路由与骨架。", (label,))
    return _page(request, body, page_title=f"系统 · {label}", current_platform="system")


# --- 添加账号（「添加账号」始终可见） ---


async def handle_add_account(request: web.Request) -> web.Response:
    services = get_platform_services(request)
    target = request.query.get("platform", "") or request.match_info.get("platform", "")
    body = render_add_account(services.account_repo.list_platforms(), target_platform=target)
    return _page(request, body, page_title="添加账号",
                 page_description="选软件 → 建账号 → 进入连接向导。")


async def handle_account_create(request: web.Request) -> web.Response:
    services = get_platform_services(request)
    repo = services.account_repo
    form = await request.post()
    platform_id = str(form.get("platform", "")).strip()
    display_name = str(form.get("display_name", "")).strip()
    errors: list[str] = []
    if not display_name:
        errors.append("账号名称不能为空")
    if platform_id == "__custom__":
        platform_id = str(form.get("new_platform_id", "")).strip()
        custom_display = str(form.get("new_platform_display", "")).strip()
        if not platform_id or not _PLATFORM_ID_RE.fullmatch(platform_id):
            errors.append("新软件 ID 非法（小写字母数字 _ -，长度 1..32）")
        if not custom_display:
            errors.append("新软件名称不能为空")
        if not errors and any(p.platform_id == platform_id for p in repo.list_platforms()):
            errors.append(f"软件 {platform_id} 已存在，请直接在列表中选择")
        if not errors:
            repo.upsert_platform(PlatformRecord(
                platform_id=platform_id, display_name=custom_display,
                icon="", kind="custom", built_in=False))
    elif platform_id:
        if not any(p.platform_id == platform_id for p in repo.list_platforms()):
            errors.append(f"未知软件：{platform_id}")
    else:
        errors.append("请选择软件")
    if not errors and repo.get_account_by_platform_and_display(platform_id, display_name) is not None:
        errors.append(f"账号「{display_name}」在 {platform_id} 下已存在")
    if errors:
        body = render_add_account(repo.list_platforms(), target_platform=platform_id, errors=errors)
        return _page(request, body, page_title="添加账号",
                     msg_html=_message("; ".join(errors), False))
    now = time.time()
    account = AccountRecord(
        account_id=new_account_id(), platform_id=platform_id, display_name=display_name,
        account_type="", status="active", note="", created_at=now, updated_at=now,
    )
    repo.upsert(account)
    raise web.HTTPFound(account_page_url(platform_id, account.account_id,
                                         f"{ACCOUNT_PAGE_CONNECTIONS}/new"))


# --- 软件首页 ---


async def handle_platform_home(request: web.Request) -> web.Response:
    services = get_platform_services(request)
    repo = services.account_repo
    platform_id = request.match_info["platform"]
    platform = next((p for p in repo.list_platforms() if p.platform_id == platform_id), None)
    if platform is None:
        raise web.HTTPNotFound(text="软件不存在")
    body = render_platform_home(
        platform, repo.list(platform_id),
        status_map=account_status_map(repo), pending_map=pending_event_counts(request),
    )
    return _page(request, body, page_title=platform.display_name,
                 page_description="该软件下的账号与连接入口。", current_platform=platform_id)


# --- 账号选择器（多个候选账号时先显示选择器） ---


async def handle_account_selector(request: web.Request) -> web.Response:
    services = get_platform_services(request)
    repo = services.account_repo
    platform_id = request.match_info["platform"]
    platform = next((p for p in repo.list_platforms() if p.platform_id == platform_id), None)
    if platform is None:
        raise web.HTTPNotFound(text="软件不存在")
    page = request.query.get("page", "") or ACCOUNT_PAGE_OVERVIEW
    accounts = repo.list(platform_id)
    if len(accounts) == 1:
        raise web.HTTPFound(account_page_url(platform_id, accounts[0].account_id, page))
    body = render_account_selector(platform, accounts, page, account_status_map(repo))
    return _page(request, body, page_title=f"选择账号 — {platform.display_name}",
                 current_platform=platform_id)


# --- 账号工作区子页 ---


async def handle_account_root(request: web.Request) -> web.Response:
    raise web.HTTPFound(account_page_url(
        request.match_info["platform"], request.match_info["account"], ACCOUNT_PAGE_OVERVIEW))


async def handle_account_overview(request: web.Request) -> web.Response:
    services = get_platform_services(request)
    platform_id = request.match_info["platform"]
    account_id = request.match_info["account"]
    account, platform = _resolve_account(services, platform_id, account_id)
    status = account_status_map(services.account_repo).get(account.account_id, "offline")
    body = render_account_overview(
        account, platform, status, _bindings(services, account),
        _recent_failures(request, account.account_id),
    )
    return _page(request, body, page_title=f"{account.display_name} · 概览",
                 current_platform=platform_id, current_account=account_id)


async def handle_account_chats(request: web.Request) -> web.Response:
    services = get_platform_services(request)
    account, platform = _resolve_account(services, request.match_info["platform"],
                                         request.match_info["account"])
    body = render_account_chats(account, platform)
    return _page(request, body, page_title=f"{account.display_name} · 会话",
                 current_platform=platform.platform_id, current_account=account.account_id)


async def handle_account_connections(request: web.Request) -> web.Response:
    services = get_platform_services(request)
    platform_id = request.match_info["platform"]
    account_id = request.match_info["account"]
    account, platform = _resolve_account(services, platform_id, account_id)
    body = render_account_connections(account, platform, _bindings(services, account),
                                      get_reverse_ws_endpoint(request))
    return _page(request, body, page_title=f"{account.display_name} · 连接",
                 msg_html=_message(request.query.get("msg", ""), True),
                 current_platform=platform_id, current_account=account_id)


async def handle_account_diagnostics(request: web.Request) -> web.Response:
    services = get_platform_services(request)
    platform_id = request.match_info["platform"]
    account_id = request.match_info["account"]
    account, platform = _resolve_account(services, platform_id, account_id)
    result = app_get(request, "platform_last_test_result")
    body = render_account_diagnostics(account, platform, _bindings(services, account),
                                      result if isinstance(result, dict) else None)
    return _page(request, body, page_title=f"{account.display_name} · 诊断",
                 current_platform=platform_id, current_account=account_id)


async def handle_account_config(request: web.Request) -> web.Response:
    services = get_platform_services(request)
    platform_id = request.match_info["platform"]
    account_id = request.match_info["account"]
    account, platform = _resolve_account(services, platform_id, account_id)
    body = render_account_config(account, platform, services.config_store,
                                 services.config_store.list_keys())
    return _page(request, body, page_title=f"{account.display_name} · 配置覆盖",
                 msg_html=_message(request.query.get("msg", ""), True),
                 current_platform=platform_id, current_account=account_id)


# --- 连接向导 ---


def _wizard_params(form: Any) -> tuple[str, str, str]:
    return (
        str(form.get("protocol", "")).strip(),
        str(form.get("transport", "")).strip(),
        str(form.get("impl_hint", "")).strip(),
    )


def _wizard_errors(protocol: str, transport: str,
                   reverse_ws_endpoint: Optional[tuple[str, int]]) -> list[str]:
    errors: list[str] = []
    if protocol not in ("onebot11", "onebot12"):
        errors.append("请选择协议版本（OneBot 11 / OneBot 12）")
    if transport not in ("forward_ws", "http_webhook", "reverse_ws"):
        errors.append("请选择传输方式")
    if transport == "reverse_ws" and reverse_ws_endpoint is None:
        errors.append("反向 WS 多连接服务端未运行，暂不可选（design.md §4：不假装可用）")
    return errors


async def handle_connection_wizard(request: web.Request) -> web.Response:
    """GET 渲染当前步骤；POST 提交第一步（选实现 + 选传输）后进入第二步。"""
    services = get_platform_services(request)
    platform_id = request.match_info["platform"]
    account_id = request.match_info["account"]
    account, platform = _resolve_account(services, platform_id, account_id)
    endpoint = get_reverse_ws_endpoint(request)
    if request.method == "GET":
        protocol = request.query.get("protocol", "")
        transport = request.query.get("transport", "")
        impl_hint = request.query.get("impl_hint", "")
        custom = request.query.get("custom", "") == "1"
        step = 2 if (protocol and transport) else 1
        errors: list[str] = []
    else:
        form = await request.post()
        protocol, transport, impl_hint = _wizard_params(form)
        custom = str(form.get("custom", "")) == "1"
        errors = _wizard_errors(protocol, transport, endpoint)
        if not errors:
            qs = (f"protocol={protocol}&transport={transport}"
                  f"&impl_hint={quote(impl_hint)}&custom={int(custom)}")
            raise web.HTTPFound(
                f"{account_page_url(platform_id, account_id)}/connections/new?{qs}")
        step = 1
    body = render_connection_wizard(
        account, platform, step=step, reverse_ws_endpoint=endpoint,
        protocol=protocol, transport=transport, impl_hint=impl_hint,
        custom=custom, errors=errors,
    )
    return _page(request, body, page_title=f"连接向导 — {account.display_name}",
                 current_platform=platform_id, current_account=account_id)


async def handle_connection_create(request: web.Request) -> web.Response:
    """连接向导提交：写身份模型（连接 + 绑定）与连接参数，token 走凭据库。"""
    services = get_platform_services(request)
    platform_id = request.match_info["platform"]
    account_id = request.match_info["account"]
    account, platform = _resolve_account(services, platform_id, account_id)
    form = await request.post()
    protocol, transport, impl_hint = _wizard_params(form)
    label = str(form.get("label", "")).strip()
    token = str(form.get("token", "")).strip()
    endpoint = get_reverse_ws_endpoint(request)
    gateway_url = str(form.get("gateway_url", "")).strip()
    http_action_url = str(form.get("http_action_url", "")).strip()
    http_event_url = str(form.get("http_event_url", "")).strip()
    errors = _wizard_errors(protocol, transport, endpoint)
    if transport == "forward_ws" and not gateway_url.startswith(("ws://", "wss://")):
        errors.append("正向 WS 需要填写网关 URL（ws:// 或 wss:// 开头）")
    if transport == "http_webhook" and not http_action_url.startswith(("http://", "https://")):
        errors.append("HTTP 回调需要填写动作 API 地址（http:// 或 https:// 开头）")
    if errors:
        body = render_connection_wizard(
            account, platform, step=2, reverse_ws_endpoint=endpoint,
            protocol=protocol, transport=transport, impl_hint=impl_hint,
            custom=bool(impl_hint), errors=errors,
        )
        return _page(request, body, page_title=f"连接向导 — {account.display_name}",
                     msg_html=_message("; ".join(errors), False),
                     current_platform=platform_id, current_account=account_id)
    repo = services.account_repo
    now = time.time()
    connection_id = new_connection_id()
    repo.upsert_connection(ConnectionRecord(
        connection_id=connection_id, transport=transport, protocol=protocol,
        impl_hint=impl_hint, label=label, status="offline",
        created_at=now, updated_at=now,
    ))
    ref_id = ""
    if token:
        ref_id = services.credential_service.register(
            label=f"{account.display_name} · {label or transport} 连接令牌",
            kind="onebot_token", value=token,
        )
    store = services.config_store
    store.set_connection_param(connection_id, "auth_ref", ref_id)
    if transport == "forward_ws":
        store.set_connection_param(connection_id, "gateway_url", gateway_url)
    elif transport == "http_webhook":
        store.set_connection_param(connection_id, "http_action_url", http_action_url)
        if http_event_url:
            store.set_connection_param(connection_id, "http_event_url", http_event_url)
    else:  # reverse_ws
        host, port = endpoint or ("", 0)
        store.set_connection_param(connection_id, "ws_host", host)
        store.set_connection_param(connection_id, "ws_port", str(int(port)))
    repo.upsert_binding(AccountBinding(
        binding_id=new_binding_id(), account_id=account.account_id,
        connection_id=connection_id, role="both", self_identity={},
    ))
    msg = "连接已创建（状态：离线）。网关接入并上报身份后，状态与身份在连接页自动更新。"
    raise web.HTTPFound(
        f"{account_page_url(platform_id, account_id)}/{ACCOUNT_PAGE_CONNECTIONS}?msg={quote(msg)}")


# --- 诊断 · 在线测试（只读探测） ---


async def handle_diagnostics_test(request: web.Request) -> web.Response:
    services = get_platform_services(request)
    platform_id = request.match_info["platform"]
    account_id = request.match_info["account"]
    account, platform = _resolve_account(services, platform_id, account_id)
    bindings = _bindings(services, account)
    result: dict[str, Any] = {"ok": False, "text": ""}
    reverse_online = [(b, c) for b, c in bindings
                      if c is not None and c.transport == "reverse_ws" and c.status != "disabled"]
    if not bindings:
        result["text"] = "没有可测试的连接"
    elif reverse_online:
        server = app_get(request, "multi_account_ws_server")
        endpoint = get_reverse_ws_endpoint(request)
        if server is None or endpoint is None:
            result["text"] = "反向 WS 多连接服务端未运行，无法发送测试动作"
        else:
            outcome = await server.send_action(account.account_id, "get_login_info", {}, 5.0)
            if outcome.get("ok"):
                data = outcome.get("data") or {}
                result = {"ok": True,
                          "text": f"探测成功：user_id={data.get('user_id', '?')} "
                                  f"nickname={data.get('nickname', '?')}"}
            else:
                result = {"ok": False, "text": f"探测失败：{outcome.get('error', '未知错误')}"}
    else:
        connection = bindings[0][1]
        result["text"] = (f"传输 {connection.transport if connection else '?'} 的在线探测"
                          "属阶段二装配（UniversalConnectionManager 未注入 WebUI），"
                          "本页暂只展示连接状态")
    body = render_account_diagnostics(account, platform, bindings, result)
    return _page(request, body, page_title=f"{account.display_name} · 诊断",
                 current_platform=platform_id, current_account=account_id)


# --- 账号配置覆盖（五级继承 + revision 冲突 409 语义） ---


def _form_revision(form: Any) -> int:
    try:
        return int(str(form.get("revision", "0")))
    except ValueError:
        return 0


def _config_value(form: Any) -> str:
    if "value_true" in form:
        return "true"
    return str(form.get("value", "")).strip()


def _config_page(request: web.Request, account: AccountRecord, platform: PlatformRecord,
                 services: PlatformServices, msg: str, ok: bool,
                 status: int = 200) -> web.Response:
    body = render_account_config(account, platform, services.config_store,
                                 services.config_store.list_keys())
    page = _page(request, body, page_title=f"{account.display_name} · 配置覆盖",
                 msg_html=_message(msg, ok),
                 current_platform=platform.platform_id, current_account=account.account_id)
    if status != 200:
        page.set_status(status)
    return page


async def handle_config_save(request: web.Request) -> web.Response:
    services = get_platform_services(request)
    account, platform = _resolve_account(services, request.match_info["platform"],
                                         request.match_info["account"])
    form = await request.post()
    key = str(form.get("key", "")).strip()
    value = _config_value(form)
    revision = _form_revision(form)
    try:
        services.config_store.set(SCOPE_ACCOUNT, account.account_id, key, value,
                                  expect_revision=revision, actor="webui")
    except ConfigConflictError:
        return _config_page(
            request, account, platform, services,
            f"{key} 已被他人修改（期望 revision {revision} 与当前不一致），请刷新后重试",
            False, status=409)
    except (EnvManagedError, ValueError, KeyError) as exc:
        return _config_page(request, account, platform, services, str(exc), False)
    raise web.HTTPFound(
        f"{account_page_url(platform.platform_id, account.account_id)}/{ACCOUNT_PAGE_CONFIG}"
        f"?msg={quote('已保存到账号作用域')}")


async def handle_config_delete(request: web.Request) -> web.Response:
    services = get_platform_services(request)
    account, platform = _resolve_account(services, request.match_info["platform"],
                                         request.match_info["account"])
    form = await request.post()
    key = str(form.get("key", "")).strip()
    revision = _form_revision(form)
    try:
        services.config_store.delete(SCOPE_ACCOUNT, account.account_id, key,
                                     expect_revision=revision, actor="webui")
    except ConfigConflictError:
        return _config_page(
            request, account, platform, services,
            f"{key} 已被他人修改（期望 revision {revision} 与当前不一致），请刷新后重试",
            False, status=409)
    except (EnvManagedError, KeyError) as exc:
        return _config_page(request, account, platform, services, str(exc), False)
    raise web.HTTPFound(
        f"{account_page_url(platform.platform_id, account.account_id)}/{ACCOUNT_PAGE_CONFIG}"
        f"?msg={quote('账号覆盖已删除，回落到继承取值')}")


# --- 旧入口重定向 ---


def _legacy_redirect(target: str) -> Callable:
    async def handler(request: web.Request) -> web.Response:
        return web.HTTPFound(target)
    return handler


# ============================================================================
# 路由注册（在 web_ui.build_app() 中调用；唯一入口）


def register(app: web.Application, server: Any) -> None:
    """注册平台化工作区全部路由（GET/POST 均过会话鉴权）。"""
    check_token = getattr(server, "_check_token")

    def route(method: str, path: str, handler: Callable) -> None:
        app.router.add_route(method, path, _require_auth(check_token)(handler))

    platform_path = "/panel/platforms/{platform:%s}" % _PLATFORM_ID_PATTERN
    account_base = (platform_path + "/accounts/{account:%s}") % _ACCOUNT_ID_PATTERN

    # 总览 / 插件应用 / 系统（旧入口重定向的落点）
    route("GET", "/panel/overview", handle_overview)
    route("GET", "/panel/apps", handle_apps)
    route("GET", "/panel/system", handle_system)
    route("GET", "/panel/system/{section}", handle_system_section)

    # 添加账号（字面量 new 先于 {platform}/{account} 注册）
    route("GET", "/panel/platforms/new", handle_add_account)
    route("POST", "/panel/platforms/accounts/create", handle_account_create)
    route("GET", platform_path, handle_platform_home)
    route("GET", f"{platform_path}/accounts", handle_account_selector)
    route("GET", f"{platform_path}/accounts/new", handle_add_account)

    # 账号工作区
    route("GET", account_base, handle_account_root)
    route("GET", f"{account_base}/{ACCOUNT_PAGE_OVERVIEW}", handle_account_overview)
    route("GET", f"{account_base}/{ACCOUNT_PAGE_CHATS}", handle_account_chats)
    route("GET", f"{account_base}/{ACCOUNT_PAGE_CONNECTIONS}", handle_account_connections)
    route("GET", f"{account_base}/{ACCOUNT_PAGE_CONNECTIONS}/new", handle_connection_wizard)
    route("POST", f"{account_base}/{ACCOUNT_PAGE_CONNECTIONS}/new", handle_connection_wizard)
    route("POST", f"{account_base}/{ACCOUNT_PAGE_CONNECTIONS}/create", handle_connection_create)
    route("GET", f"{account_base}/{ACCOUNT_PAGE_DIAGNOSTICS}", handle_account_diagnostics)
    route("POST", f"{account_base}/{ACCOUNT_PAGE_DIAGNOSTICS}/test", handle_diagnostics_test)
    route("GET", f"{account_base}/{ACCOUNT_PAGE_CONFIG}", handle_account_config)
    route("POST", f"{account_base}/{ACCOUNT_PAGE_CONFIG}/save", handle_config_save)
    route("POST", f"{account_base}/{ACCOUNT_PAGE_CONFIG}/delete", handle_config_delete)

    # 旧入口重定向（LEGACY_ROUTE_MAP 落成真实路由：旧 URL → 新位置 302）
    for key in LEGACY_REDIRECT_KEYS:
        route("GET", f"/panel/{key}", _legacy_redirect(resolve_legacy_route(key)))


__all__ = ["LEGACY_REDIRECT_KEYS", "register"]
