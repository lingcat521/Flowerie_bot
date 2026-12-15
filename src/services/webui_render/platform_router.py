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
import math
import re
import secrets
import time
from html import escape
from typing import Any, Callable, Optional
from urllib.parse import quote, urlencode, urlsplit

from aiohttp import web

from src.business.desk import Desk
from src.config_store.schema import SCOPE_ACCOUNT
from src.config_store.store import ConfigConflictError, EnvManagedError, is_secret_key
from src.identity.models import (
    AccountBinding,
    AccountRecord,
    ConnectionRecord,
    PlatformRecord,
    new_account_id,
    new_binding_id,
    new_connection_id,
)
from src.identity.session import SessionKey
from src.services.i18n import DEFAULT_LOCALE, build_context, current
from src.services.webui_render.chats_panel import (
    PENDING_PAGE,
    PENDING_PAGE_SIZE,
    SESSIONS_PAGE_SIZE,
    chat_session_url,
    chats_base_url,
    render_chat_detail,
    render_chats_not_wired,
    render_chats_pending,
)
from src.services.webui_render.i18n_runtime import request_subject
from src.services.webui_render.platform_nav import LEGACY_ROUTE_MAP, resolve_legacy_route
from src.services.webui_render.platform_pages import (
    ACCOUNT_PAGE_CHATS,
    ACCOUNT_PAGE_CONFIG,
    ACCOUNT_PAGE_CONNECTIONS,
    ACCOUNT_PAGE_DIAGNOSTICS,
    ACCOUNT_PAGE_OVERVIEW,
    ACCOUNT_SELECTOR_PAGES,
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
    BusinessServices,
    PlatformServices,
    account_status_map,
    app_get,
    collect_problems,
    get_business_services,
    get_platform_services,
    get_reverse_ws_endpoint,
    pending_event_counts,
)
from src.services.webui_render.util import is_structured_secret_key, parse_ascii_int
from src.services.webui_render.workspace_style import workspace_page_kind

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
# 新建自定义平台 ID：小写字母开头，只允许小写字母/数字/_/-，并拒绝路由保留段
_CUSTOM_PLATFORM_ID_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_RESERVED_PLATFORM_IDS = frozenset({
    "new", "accounts", "platforms", "apps", "system", "overview", "workflows",
    "x", "qq", "wechat", "instagram", "feishu",
})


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
    server = app_get(request, "webui_server")
    return web.Response(
        text=render_platform_page(
            body_html=body_html, nav=nav, msg_html=msg_html,
            page_title=page_title, page_description=page_description,
            page_key=workspace_page_kind(request.path), theme=_theme(request),
            appearance=server._panel_appearance(subject=request_subject(server, request)),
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


async def x_callback(request):
    # SameSite=Strict cookies may be absent on the cross-site return. Store only
    # a short-lived code and require a same-origin POST by the initiating session.
    from .x_panel import BASE, tr

    studio = getattr(app_get(request, "webui_server"), "x_studio", None)
    state = request.query.get("state", "")
    if not studio:
        raise web.HTTPNotFound()
    try:
        studio.receive(state, request.query.get("code", ""))
    except ValueError:
        raise web.HTTPBadRequest(text=tr("expired")) from None
    body = (
        f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<form method="post" action="{BASE}/finish"><input type="hidden" name="state" value="{_esc(state)}">'
        f'<button type="submit">{tr("finish")}</button></form>'
    )
    return web.Response(
        text=body,
        content_type="text/html",
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; form-action 'self'; frame-ancestors 'none'",
        },
    )


async def x_panel(request):
    import base64

    from src.business.x_journal import XError

    from .x_panel import BASE, TABS, View, session, tr, unpack, url

    studio = getattr(app_get(request, "webui_server"), "x_studio", None)
    if not studio:
        raise web.HTTPServiceUnavailable(text=tr("offline"))
    aid = request.match_info.get("account", "")
    tab = request.query.get("tab", "today")
    if tab not in TABS:
        raise web.HTTPNotFound()
    if aid:
        _resolve_account(get_platform_services(request), "x", aid)
    try:
        if request.method == "POST":
            data = await request.post()
            if request.path == BASE + "/finish":
                aid = await studio.finish(str(data.get("state", "")), session(request))
                raise web.HTTPSeeOther(url(aid, "access"))
            signed = unpack(request, aid, data)
            action = signed["action"]
            if signed["tab"] != tab:
                raise XError("expired")
            if action == "bind":
                if data.get("confirm") != "yes":
                    raise XError("confirm")
                mode = str(data["mode"])
                start = studio.begin(session(request), aid, "media" if mode == "mediaScope" else mode)
                raise web.HTTPSeeOther(start.url, headers={"Referrer-Policy": "no-referrer"})
            fields = {
                k: str(data[k])
                for k in (
                    "confirm",
                    "text",
                    "title",
                    "topic",
                    "source",
                    "body",
                    "limit",
                    "profile",
                    "auto",
                    "model",
                    "post",
                    "remote",
                    "due",
                    "fact",
                    "media",
                    "alt",
                )
                if k in data
            }
            if action == "media":
                upload = data["image"]
                if not isinstance(upload, web.FileField):
                    raise XError("invalid")
                fields["image"] = upload.file.read(850001)
            result = await studio.execute(aid, action, {**fields, **signed})
            if result and result.get("state") in ("unknown", "sent", "retry"):
                raise web.HTTPSeeOther(url(aid, "history"))
            if result:
                raise web.HTTPSeeOther(url(aid, "edit", draft=result["key"]))
            raise web.HTTPSeeOther(url(aid, tab))
        if "asset" in request.match_info:
            studio.identity(aid, active=False)
            item = studio.db.get(aid, "media", request.match_info["asset"])
            if not item or not item.get("image"):
                raise web.HTTPNotFound()
            return web.Response(
                body=base64.b64decode(item["image"]),
                content_type="image/png",
                headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
            )
        view = View(request, studio, aid, tab)
        body = view.render()
    except web.HTTPException:
        raise
    except (ValueError, KeyError, TypeError) as exc:
        error = str(exc) if isinstance(exc, XError) else "invalid"
        return web.Response(
            status=409 if error == "stale" else 400, text=tr(error), headers={"Cache-Control": "no-store"}
        )
    except Exception:
        return web.Response(status=503, text=tr("network"), headers={"Cache-Control": "no-store"})
    response = _page(
        request,
        body,
        page_title=tr("studio"),
        page_description=tr("subtitle"),
        current_account=aid,
        current_platform="x",
    )
    response.headers.update(
        {
            "Cache-Control": "private, no-store",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "frame-ancestors 'none'; form-action 'self' https://x.com",
        }
    )
    return response


async def handle_overview(request: web.Request) -> web.Response:
    services = get_platform_services(request)
    repo = services.account_repo
    body = render_overview_home(
        repo.list_platforms(), repo.list(),
        status_map=account_status_map(repo),
        pending_map=pending_event_counts(request),
        problems=collect_problems(repo),
    )
    if getattr(app_get(request, "webui_server"), "workflows", None):
        body = workflow_link("/panel/workflows") + body
    if getattr(app_get(request, "webui_server"), "x_studio", None):
        from .x_panel import link
        body = '<div class="actions-row workflow-link">' + link("/panel/x", "studio") + '</div>' + body
    return _page(request, body, page_title="总览",
                 page_description="各软件、已连接账号、待处理事件和需要人工处理的问题。",
                 current_platform="overview")


# --- 骨架页（系统 / 插件应用：旧入口重定向的落点，内容由后续阶段迁入） ---


async def handle_apps(request: web.Request) -> web.Response:
    body = render_skeleton("插件应用", "插件的包、版本、依赖、升级、回滚与部署范围。"
                           "软件内部的「应用」页只管理当前账号的授权。", _APPS_SECTIONS)
    return _page(request, body, page_title="插件应用", current_platform="apps")


async def handle_system(request: web.Request) -> web.Response:
    links = "".join(
        f'<a class="tab" href="/panel/system/{key}">{_esc(label)}</a>'
        for key, label in _SYSTEM_SECTIONS
    )
    body = f'<fieldset class="group"><legend>系统设置</legend><div class="workspace-grid">{links}</div></fieldset>'
    return _page(request, body, page_title="系统", current_platform="system",
                 page_description="管理通用配置、外观和运行日志。")


async def handle_system_section(request: web.Request) -> web.Response:
    section = request.match_info["section"]
    if section not in _SYSTEM_SECTION_TITLES:
        raise web.HTTPNotFound(text="未知系统页面")
    tab = {"users": "account"}.get(section, section)
    raise web.HTTPFound(f"/panel?tab={tab}")


# --- 添加账号（「添加账号」始终可见） ---


async def handle_add_account(request: web.Request) -> web.Response:
    services = get_platform_services(request)
    target = request.query.get("platform", "") or request.match_info.get("platform", "")
    body = render_add_account(services.account_repo.list_platforms(), target_platform=target)
    return _page(request, body, page_title="添加账号",
                 page_description="选软件 → 建账号 → 进入连接向导。")


async def handle_account_create(request: web.Request) -> web.Response:
    from .platform_nav import BUILTIN_PLATFORM_META

    services = get_platform_services(request)
    repo = services.account_repo
    form = await request.post()
    raw_platform = str(form.get("platform", "")).strip()
    platform_id = raw_platform
    custom = raw_platform == "__custom__"
    custom_display = ""
    display_name = str(form.get("display_name", "")).strip()
    errors: list[str] = []
    if not display_name:
        errors.append("账号名称不能为空")
    if custom:
        platform_id = str(form.get("new_platform_id", "")).strip()
        custom_display = str(form.get("new_platform_display", "")).strip()
        if (not _CUSTOM_PLATFORM_ID_RE.fullmatch(platform_id)
                or platform_id in _RESERVED_PLATFORM_IDS):
            errors.append("新软件 ID 非法（小写字母开头，仅小写字母数字 _ -，长度 1..32，且不得使用保留名）")
        if not custom_display:
            errors.append("新软件名称不能为空")
        if not errors and any(p.platform_id == platform_id for p in repo.list_platforms()):
            errors.append(f"软件 {platform_id} 已存在，请直接在列表中选择")
    elif raw_platform:
        if raw_platform == "x" and getattr(app_get(request, "webui_server"), "x_studio", None):
            raise web.HTTPFound("/panel/x")
        if raw_platform in {"qq", "wechat", "instagram", "feishu"}:
            pass
        elif not any(p.platform_id == raw_platform for p in repo.list_platforms()):
            errors.append(f"未知软件：{raw_platform}")
    else:
        errors.append("请选择软件")
    if not errors and platform_id and repo.get_account_by_platform_and_display(platform_id, display_name) is not None:
        errors.append(f"账号「{display_name}」在 {platform_id} 下已存在")
    if errors:
        body = render_add_account(repo.list_platforms(), target_platform=platform_id, errors=errors)
        return _page(request, body, page_title="添加账号",
                     msg_html=_message("; ".join(errors), False))
    now = time.time()
    # 全部校验（含账号重名）通过后才写入平台与账号，避免失败时残留孤儿平台。
    if custom:
        repo.upsert_platform(PlatformRecord(
            platform_id=platform_id, display_name=custom_display,
            icon="", kind="custom", built_in=False))
    elif raw_platform in {"qq", "wechat", "instagram", "feishu"}:
        if not any(p.platform_id == raw_platform for p in repo.list_platforms()):
            repo.upsert_platform(PlatformRecord(
                platform_id=raw_platform, display_name=BUILTIN_PLATFORM_META[raw_platform][0],
                icon=raw_platform, kind="onebot", built_in=True))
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
    if page not in ACCOUNT_SELECTOR_PAGES:
        page = ACCOUNT_PAGE_OVERVIEW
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


async def handle_workflows(request):
    from .workflow_panel import VIEWS, FormError, render_desk, sign, submit, tr

    server = app_get(request, "webui_server")
    flow = getattr(server, "workflows", None)
    if flow is None:
        raise web.HTTPServiceUnavailable(text=tr("offline"))
    services = get_platform_services(request)
    platform = request.match_info.get("platform", "")
    account = request.match_info.get("account", "")
    if account:
        record, software = _resolve_account(services, platform, account)
        desk = Desk("multi", account)
        caption = f"{software.display_name} · {record.display_name} · {account}"
    else:
        desk = Desk("default", str(flow.config.BOT_QQ))
        caption = tr("default") + " · " + desk.account
    views = VIEWS if not account else ("agenda", "memory", "activity")
    view = request.query.get("view", "agenda")
    if view not in views:
        raise web.HTTPNotFound()
    raw = request.query.get("page", "1")
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 6 or int(raw) < 1:
        raise web.HTTPBadRequest()
    page = int(raw) - 1
    active = request.query.get("all") != "1"

    def url(number):
        return request.path + "?" + urlencode(dict(view=view, page=number + 1, all=int(not active)))

    if request.method == "POST":
        try:
            result = await submit(request, server, desk, view)
        except FormError as error:
            return web.Response(status=error.status, text=str(error), headers={"Cache-Control": "no-store"})
        raise web.HTTPSeeOther(url(page) + "&result=" + result + "&receipt=" + sign(request, desk, {"result": result}))

    body = await render_desk(request, flow, desk, services, views, view, page, active, url)
    result = request.query.get("result", "")
    notice = (
        _message(tr(result), result in ("saved", "published"))
        if result in {"saved", "sync", "published", "uncertain"}
        and request.query.get("receipt") == sign(request, desk, {"result": result})
        else ""
    )
    response = _page(
        request,
        body,
        page_title=tr("title"),
        page_description=caption,
        current_account=account,
        current_platform=platform or "",
        msg_html=notice,
    )
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def workflow_link(url):
    from .graphics import icon

    return (f'<div class="actions-row workflow-link"><a class="btn small" href="{_esc(url)}">'
            f'{icon("diagnostics", "inline-icon")}{_esc(_ctx().tr("desk.title"))}</a></div>')


async def handle_social(request):
    from src.business.social import SCENES, Desk
    from src.services.reply_policy import runtime_can_send

    from .social_panel import MODES, View, path, tr
    from .x_panel import unpack

    pid, aid = request.match_info["platform"], request.match_info["account"]
    if pid not in SCENES:
        raise web.HTTPNotFound()
    account, platform = _resolve_account(get_platform_services(request), pid, aid)
    biz = get_business_services(request)
    if not biz or not biz.repository:
        raise web.HTTPServiceUnavailable(text=tr("gateway"))
    desk = Desk(biz.repository, pid, aid)
    rt = biz.runtime_resolver(aid)
    enabled = (
        account.status == "active"
        and biz.outbox
        and rt
        and rt.account_id == aid
        and rt.platform_id == pid
        and runtime_can_send(rt)
    )
    view = View(request, desk, account, enabled)
    try:
        if request.method == "POST":
            form = await request.post()
            proof = unpack(request, view.scope, form)
            if account.status != "active" or (proof["action"] == "send" and not enabled):
                raise web.HTTPConflict(text=tr("offline"))
            if proof["action"].startswith("native_"):
                from src.business.native_jobs import apply_job
                await apply_job(desk,proof,form)
                raise web.HTTPSeeOther(path(pid,aid,studio="1"))
            if proof["action"] == "send":
                await biz.outbox.send_from_desk(rt, desk, view.actor, proof, form)
            else:
                desk.apply(view.actor, proof, form)
            raise web.HTTPSeeOther(path(pid, aid, room=proof["room"]))
        if "studio" in request.query and pid in ("instagram","feishu"):
            from .native_panel import studio
            studio_page = int(request.query.get("page", "0"))
            if not 0 <= studio_page < 1000000:
                raise ValueError("invalid page")
            body=studio(view,studio_page)
        elif "calendar" in request.query and pid in ("wechat","feishu"):
            from .native_panel import calendar
            return web.Response(body=calendar(desk),content_type="text/calendar",headers={
                "Cache-Control":"private, no-store","Content-Disposition":"attachment; filename=flowerie.ics"})
        elif "room" in request.query:
            body = view.detail(desk.read(request.query["room"]))
        else:
            mode = request.query.get("mode", "all")
            page = int(request.query.get("page", "0"))
            if mode not in ("all", *MODES[pid]) or not 0 <= page < 1000000:
                raise web.HTTPBadRequest()
            body = view.page(page, mode)
    except (KeyError, TypeError, ValueError) as exc:
        reason = str(exc) if str(exc) in {"stale", "unknown", "owner", "expired"} else "invalid"
        return web.Response(
            status=409 if reason != "invalid" else 400, text=tr(reason), headers={"Cache-Control": "no-store"}
        )
    response = _page(
        request,
        body,
        page_title=tr(pid),
        page_description=platform.display_name + " · " + aid,
        current_account=aid,
        current_platform=pid,
    )
    response.headers.update({"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"})
    return response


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
    if getattr(app_get(request, "webui_server"), "workflows", None):
        body = workflow_link(account_page_url(platform_id, account_id, "workflows")) + body
    from .social_panel import entry
    body = entry(platform_id, account_id) + body
    studio = getattr(app_get(request, "webui_server"), "x_studio", None)
    if platform_id == "x" and studio and studio.db.get(account_id, "identity"):
        from .x_panel import link, url
        body = link(url(account_id),"studio") + link(url(account_id,"access"),"access")
    return _page(request, body, page_title=f"{account.display_name} · 概览",
                 current_platform=platform_id, current_account=account_id)


async def handle_account_chats(request: web.Request) -> web.Response:
    """会话列表（B3-UI）：list_sessions_by_account 分页游标 + 最近消息预览 + 待核对计数。"""
    services = get_platform_services(request)
    account, platform = _resolve_account(services, request.match_info["platform"],
                                         request.match_info["account"])
    biz = get_business_services(request)
    page_title = _ctx().tr("inbox.chats.page_title", account=account.display_name)
    if biz is None or biz.repository is None:
        body = render_chats_not_wired(account, platform)
        return _page(request, body, page_title=page_title,
                     current_platform=platform.platform_id, current_account=account.account_id)
    repo = biz.repository
    sessions = repo.list_sessions_by_account(
        account.account_id, limit=SESSIONS_PAGE_SIZE + 1, cursor=_list_cursor(request))
    page_sessions = sessions[:SESSIONS_PAGE_SIZE]
    next_cursor = page_sessions[-1].cursor() if len(sessions) > SESSIONS_PAGE_SIZE and page_sessions else None
    last_messages = {
        record.session_key: repo.last_message(SessionKey.from_composite(record.session_key))
        for record in page_sessions
    }
    body = render_account_chats(
        account, platform, page_sessions,
        last_messages=last_messages, next_cursor=next_cursor, pending_count=_pending_count(biz, account.account_id),
    )
    from .social_panel import entry
    body = entry(platform.platform_id, account.account_id) + body
    return _page(request, body, page_title=page_title,
                 current_platform=platform.platform_id, current_account=account.account_id)


# --- 账号会话：详情 / 文本回复 / 待核对（B3-UI 正文接线） ---


def _ctx():
    """请求级 i18n 上下文（中间件已绑定；离线渲染回落宿主默认语言，不设进程语言）。"""
    return current() or build_context(locale=DEFAULT_LOCALE)


def _new_reply_operation_key() -> str:
    """表单层幂等键（B3 §6-2）：页面渲染时生成、随表单隐藏域提交——
    浏览器双击 / 回退重提同一表单时命中同一键 → 原子认领拦截、不重发。"""
    return "chatreply_" + secrets.token_hex(8)


def _resolve_session(segment: str, account: AccountRecord) -> SessionKey:
    """URL 路径段 → SessionKey：格式非法 → 404（invalid_session_key）；
    归属其他账号 → 404（session_not_found，§二.1 账号归属）。"""
    try:
        key = SessionKey.from_composite(segment)
    except ValueError:
        raise web.HTTPNotFound(text=_ctx().tr("inbox.chats.invalid_session_key")) from None
    if key.account_id != account.account_id:
        raise web.HTTPNotFound(text=_ctx().tr("inbox.chats.session_not_found"))
    return key


def _list_cursor(request: web.Request) -> Optional[tuple[float, str]]:
    """解析会话或待核对列表下一页的时间戳与唯一键。"""
    when = request.query.get("before_ts", "")
    key = request.query.get("before_key", "")
    if not when or not key or len(key) > 512:
        return None
    try:
        ts = float(when)
    except ValueError:
        return None
    if not math.isfinite(ts) or ts < 0:
        return None
    return (ts, key)


def _pending_count(biz: Optional[BusinessServices], account_id: str) -> int:
    return biz.outbox.count_pending(account_id) if biz is not None and biz.outbox is not None else 0


def _receipt_from_query(request: web.Request, repo, session_key: SessionKey) -> Optional[dict]:
    """PRG 重定后带回执三态：?receipt=accepted|failed|unknown|duplicate&upstream=…&detail=…"""
    state = request.query.get("receipt", "")
    if not state:
        return None
    if state in ("accepted", "failed", "unknown"):
        record = repo.get_operation(request.query.get("op", ""))
        if record is None or record.account_id != session_key.account_id or record.session_key != session_key.composite():
            return None
        return {"state": record.status, "upstream_message_id": record.upstream_message_id or "",
                "detail": record.detail or ""}
    return {"state": state} if state in ("empty", "duplicate", "no_runtime") else None



async def handle_chat_detail(request: web.Request) -> web.Response:
    """会话详情：消息流（list_messages）+ 文本回复表单 + 回执三态显示。"""
    services = get_platform_services(request)
    account, platform = _resolve_account(services, request.match_info["platform"],
                                         request.match_info["account"])
    biz = get_business_services(request)
    page_title = _ctx().tr("inbox.chats.page_title", account=account.display_name)
    if biz is None or biz.repository is None:
        body = render_chats_not_wired(account, platform)
        return _page(request, body, page_title=page_title,
                     current_platform=platform.platform_id, current_account=account.account_id)
    repo = biz.repository
    session_key = _resolve_session(request.match_info["session_key"], account)
    session = repo.get_session(session_key)
    if session is None:
        raise web.HTTPNotFound(text=_ctx().tr("inbox.chats.session_not_found"))
    messages = repo.list_messages(session_key)
    # 回复对象：最近一条带上游 ID 的入站消息（无则空串——上游 ID 原义不入资源）
    reply_target = ""
    for message in reversed(messages):
        if message.direction == "inbound" and message.upstream_message_id:
            reply_target = str(message.upstream_message_id)
            break
    form_operation_key = request.query.get("op") or _new_reply_operation_key()
    if repo.get_operation(form_operation_key) is not None:
        form_operation_key = _new_reply_operation_key()
    body = render_chat_detail(
        account, platform, session, messages,
        reply_target=reply_target,
        operation_key=form_operation_key,
        receipt=_receipt_from_query(request, repo, session_key),
        pending_count=_pending_count(biz, account.account_id),
    )
    from .social_panel import entry
    body = entry(platform.platform_id, account.account_id, session_key) + body
    return _page(request, body, page_title=page_title,
                 current_platform=platform.platform_id, current_account=account.account_id)


def _chat_detail_params(form: Any) -> tuple[str, str, int]:
    """回复表单字段：正文 / 幂等键 / 草稿版本（隐藏域，防双击的关键）。"""
    text = str(form.get("text", "")).strip()
    operation_key = str(form.get("operation_key", "")).strip()
    try:
        draft_version = int(str(form.get("draft_version", "1")))
    except ValueError:
        draft_version = 1
    return text, operation_key, max(1, draft_version)


async def handle_chat_reply(request: web.Request) -> web.Response:
    """文本回复 POST：outbox.send 出站（三态回执落库）→ PRG 重定向回详情看回执。

    双击防护靠表单隐藏域的 operation_key：第二次提交命中原子认领，sent=False，
    页面显示「已提交过，未重发」——不是发送失败（B3 §6-4）。
    """
    services = get_platform_services(request)
    account, platform = _resolve_account(services, request.match_info["platform"],
                                         request.match_info["account"])
    biz = get_business_services(request)
    if biz is None or biz.repository is None or biz.outbox is None:
        body = render_chats_not_wired(account, platform)
        return _page(request, body, page_title=_ctx().tr("inbox.chats.page_title", account=account.display_name),
                     msg_html=_message(_ctx().tr("inbox.chats.not_wired"), False),
                     current_platform=platform.platform_id, current_account=account.account_id)
    repo = biz.repository
    session_key = _resolve_session(request.match_info["session_key"], account)
    session = repo.get_session(session_key)
    if session is None:
        raise web.HTTPNotFound(text=_ctx().tr("inbox.chats.session_not_found"))
    form = await request.post()
    if platform.platform_id=="instagram" and session_key.conversation_type=="private":
        from .social_panel import path
        raise web.HTTPSeeOther(path("instagram",account.account_id,room=session_key.composite()))
    text, operation_key, draft_version = _chat_detail_params(form)
    target = str(form.get("target", "")).strip()
    if not text:
        # 空正文：原页回显校验错误，保留同一幂等键（仍未发送）
        raise web.HTTPFound(
            chat_session_url(platform.platform_id, account.account_id, session_key.composite())
            + f"?receipt=empty&op={quote(operation_key or _new_reply_operation_key())}")
    if not operation_key:
        operation_key = _new_reply_operation_key()
    runtime = biz.runtime_resolver(account.account_id)
    if runtime is None:
        raise web.HTTPFound(
            chat_session_url(platform.platform_id, account.account_id, session_key.composite())
            + f"?receipt=no_runtime&op={quote(operation_key)}")
    try:
        result = await biz.outbox.send(
            runtime, session_key, text,
            operation_key=operation_key, target=target, draft_version=draft_version,
        )
    except ValueError:
        raise web.HTTPConflict(text=_ctx().tr("inbox.chats.confirm_conflict")) from None
    operation = result.operation
    if result.duplicate:
        state = "duplicate"
    elif operation is not None:
        state = operation.status
    else:
        state = "unknown"
    raise web.HTTPFound(
        chat_session_url(platform.platform_id, account.account_id, session_key.composite())
        + f"?receipt={quote(state)}"
        + f"&op={quote(operation_key)}")


async def handle_chats_pending(request: web.Request) -> web.Response:
    """待核对页：outbox.list_pending（unknown 发件记录）+ 人工补记入口。"""
    services = get_platform_services(request)
    account, platform = _resolve_account(services, request.match_info["platform"],
                                         request.match_info["account"])
    biz = get_business_services(request)
    ctx = _ctx()
    if biz is None or biz.outbox is None:
        body = render_chats_not_wired(account, platform)
        return _page(request, body, page_title=ctx.tr("inbox.chats.pending_page_title", account=account.display_name),
                     current_platform=platform.platform_id, current_account=account.account_id)
    operations = biz.outbox.list_pending(account.account_id, limit=PENDING_PAGE_SIZE + 1, cursor=_list_cursor(request))
    page = operations[:PENDING_PAGE_SIZE]
    next_cursor = (page[-1].updated_at, page[-1].operation_key) if len(operations) > PENDING_PAGE_SIZE else None
    body = render_chats_pending(
        account, platform, page, next_cursor=next_cursor,
        msg=request.query.get("msg", ""),
        msg_ok=request.query.get("msg_ok", "1") != "0",
    )
    return _page(request, body, page_title=ctx.tr("inbox.chats.pending_page_title", account=account.display_name),
                 current_platform=platform.platform_id, current_account=account.account_id)


def _pending_redirect(platform_id: str, account_id: str, msg: str, ok: bool) -> web.Response:
    kind = "1" if ok else "0"
    return web.HTTPFound(f"{chats_base_url(platform_id, account_id)}/{PENDING_PAGE}"
                         f"?msg={quote(msg)}&msg_ok={kind}")


async def handle_pending_confirm(request: web.Request) -> web.Response:
    """人工补记为已送达（凭远端上游消息 ID 证据；只允许 unknown → accepted）。"""
    services = get_platform_services(request)
    account, platform = _resolve_account(services, request.match_info["platform"],
                                         request.match_info["account"])
    biz = get_business_services(request)
    ctx = _ctx()
    if biz is None or biz.outbox is None:
        return _pending_redirect(platform.platform_id, account.account_id,
                                 ctx.tr("inbox.chats.not_wired"), False)
    form = await request.post()
    upstream = str(form.get("upstream_message_id", "")).strip()
    if not upstream:
        return _pending_redirect(platform.platform_id, account.account_id,
                                 ctx.tr("inbox.chats.confirm_missing"), False)
    if biz.outbox.confirm_delivered(request.match_info["operation_key"], upstream, account_id=account.account_id):
        return _pending_redirect(platform.platform_id, account.account_id,
                                 ctx.tr("inbox.chats.confirm_done", upstream=upstream), True)
    return _pending_redirect(platform.platform_id, account.account_id,
                             ctx.tr("inbox.chats.confirm_conflict"), False)


async def handle_pending_mark_failed(request: web.Request) -> web.Response:
    """人工补记为失败（上游排障后回查；只允许 unknown → failed）。"""
    services = get_platform_services(request)
    account, platform = _resolve_account(services, request.match_info["platform"],
                                         request.match_info["account"])
    biz = get_business_services(request)
    ctx = _ctx()
    if biz is None or biz.outbox is None:
        return _pending_redirect(platform.platform_id, account.account_id,
                                 ctx.tr("inbox.chats.not_wired"), False)
    form = await request.post()
    detail = str(form.get("detail", "")).strip()
    if biz.outbox.mark_failed(request.match_info["operation_key"], detail=detail, account_id=account.account_id):
        return _pending_redirect(platform.platform_id, account.account_id,
                                 ctx.tr("inbox.chats.mark_failed_done"), True)
    return _pending_redirect(platform.platform_id, account.account_id,
                             ctx.tr("inbox.chats.confirm_conflict"), False)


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


def _valid_ws_url(value: str) -> bool:
    text = str(value or "").strip()
    if not text or len(text) > 800:
        return False
    try:
        parts = urlsplit(text)
        _ = parts.port  # 触发端口合法性校验
    except ValueError:
        return False
    return (parts.scheme in ("ws", "wss") and bool(parts.hostname)
            and parts.username is None and parts.password is None)


def _valid_http_url(value: str) -> bool:
    text = str(value or "").strip()
    if not text or len(text) > 800:
        return False
    try:
        parts = urlsplit(text)
        _ = parts.port
    except ValueError:
        return False
    return (parts.scheme in ("http", "https") and bool(parts.hostname)
            and parts.username is None and parts.password is None)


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
    if len(label) > 120:
        errors.append("连接备注不能超过 120 字")
    if len(impl_hint) > 64:
        errors.append("实现名不能超过 64 字")
    if transport == "forward_ws" and not _valid_ws_url(gateway_url):
        errors.append("正向 WS 需要填写合法网关 URL（ws:// 或 wss://，需包含主机且禁止 userinfo）")
    if transport == "http_webhook":
        if not _valid_http_url(http_action_url):
            errors.append("HTTP 回调需要填写合法动作 API 地址（http:// 或 https://）")
        if http_event_url and not _valid_http_url(http_event_url):
            errors.append("事件回调地址 http_event_url 必须是合法的 http:// 或 https:// URL")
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
        server = app_get(request, "multi_account_ws_server", services.reverse_ws_server)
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
    if (is_secret_key(key) or is_structured_secret_key(key)) and str(value).strip() == "":
        raise web.HTTPFound(
            f"{account_page_url(platform.platform_id, account.account_id)}/{ACCOUNT_PAGE_CONFIG}"
            f"?msg={quote('未填写新值，保持原配置不变')}")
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
        f"?msg={quote('已保存，只对这个账号生效')}")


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


# --- 账号洞察：记忆衰减 / 回复决策 / 表情反馈（v4.1） ---


def _insight_scope(services, account) -> str:
    """洞见作用域：优先「平台:外部身份」，与运行时写入口径一致。

    运行时（旧单实例路由）只知道 BOT_QQ，因此写入用 qq:<qq>；绑定记录里上报过
    self.user_id 的账号能算出同一个值。没有绑定信息时退回 account_id，页面照样
    能打开，只是读到的是空态（不伪造数据）。
    """
    try:
        for binding in _bindings(services, account):
            record = binding[0] if isinstance(binding, tuple) else binding
            self_id = getattr(record, "self_identity", None) or {}
            user_id = str(self_id.get("user_id") or "").strip()
            platform = str(self_id.get("platform") or account.platform_id or "").strip()
            if user_id and platform:
                return f"{platform}:{user_id}"
    except Exception:  # noqa: BLE001 - 解析失败不阻断页面
        pass
    return f"{account.platform_id}:{account.account_id}"


async def handle_insight(request: web.Request) -> web.Response:
    """账号洞察页：三块真实数据 + 一个不发送消息的决策试算。

    每一块都从业务工作库读真实行；库未装配时渲染明确的装配提示，
    不伪造空数据，也不做占位页。
    """
    from src.business.reply_plan import Signal, TraceLog, looks_like_question, plan
    from src.business.sticker_feedback import StickerFeedback

    from .insight_panel import render_insight, render_not_wired

    services = get_platform_services(request)
    platform_id = request.match_info["platform"]
    account_id = request.match_info["account"]
    account, platform = _resolve_account(services, platform_id, account_id)
    biz = get_business_services(request)
    if biz is None or getattr(biz, "store", None) is None:
        body = render_not_wired()
        return _page(request, body, page_title=_ctx().tr("nav.account_page.insight"),
                     current_platform=platform.platform_id,
                     current_account=account.account_id)

    store = biz.store
    scope = _insight_scope(services, account)
    section = str(request.query.get("section") or "memory")
    if section not in ("memory", "replies", "stickers", "relations", "fans", "trends"):
        section = "memory"

    dry_text = ""
    dry_result = None
    if request.method == "POST":
        form = await request.post()
        if str(form.get("action") or "") != "dry_run":
            raise web.HTTPBadRequest(text="unsupported action")
        dry_text = str(form.get("text") or "")[:500]
        signal = Signal(
            text=dry_text,
            mentioned=str(form.get("mentioned") or "") == "yes",
            direct=str(form.get("mentioned") or "") == "yes",
            is_question=looks_like_question(dry_text),
            has_task=str(form.get("has_task") or "") == "yes",
            quiet=str(form.get("quiet") or "") == "yes",
        )
        result = plan(signal)
        dry_result = {"action": result.action, "reason": result.reason, "trace": result.trace()}
        try:
            TraceLog(store).record("r:" + scope, "dry-run", signal, result)
        except Exception:  # noqa: BLE001 - 试算日志写失败不影响返回
            pass
        section = "replies"

    facts = []
    if section == "memory":
        try:
            from src.business.memory_decay import access_by_refs, rank
            from src.business.store import Room

            source_keys = {str(account.account_id)}
            if ":" in str(scope):
                source_keys.add(str(scope).split(":", 1)[1])
            with store.transaction(write=False) as sql:
                rows = sql(
                    """SELECT uid,body,written,protected,status,source FROM flowerie_facts
                       ORDER BY written DESC LIMIT 2000""",
                ).fetchall()

            def _belongs(source):
                try:
                    return Room.parse(str(source)).session.account_id in source_keys
                except Exception:  # noqa: BLE001 - 兼容非 Room.key 格式的历史行
                    return any('"' + key + "|" in str(source) for key in source_keys)

            selected = [r for r in rows if _belongs(r[5]) and (r[4] or "current") == "current"]
            try:
                access = access_by_refs(store, [r[0] for r in selected])
            except Exception:  # noqa: BLE001 - 访问表缺失时按零次访问处理
                access = {}

            class _Row:
                __slots__ = ("ref", "text", "written", "accessed", "count", "protected", "summary")

                def __init__(self, ref, text, written, protected):
                    self.ref, self.text, self.written = ref, text, written
                    self.protected = protected
                    at, count = access.get(ref, (0.0, 0))
                    self.accessed, self.count = at, count
                    self.summary = text[:40]

                def baseline(self):
                    return max(self.written or 0.0, self.accessed or 0.0)

            live = [_Row(r[0], str(r[1] or ""), float(r[2] or 0), bool(r[3])) for r in selected]
            for ref, body, written, protected in _legacy_memory_rows(request, scope, platform.platform_id):
                live.append(_Row(ref, body, written, protected))
            if live:
                missing_refs = [r.ref for r in live if r.ref and r.ref not in access]
                if missing_refs:
                    try:
                        access.update(access_by_refs(store, missing_refs))
                    except Exception:  # noqa: BLE001
                        pass
                    for row in live:
                        if row.ref in missing_refs:
                            at, count = access.get(row.ref, (0.0, 0))
                            row.accessed, row.count = at, count
            facts = rank(live, time.time())
        except Exception:  # noqa: BLE001 - 读失败按空态展示，不阻断页面
            facts = []

    traces = []
    if section == "replies":
        try:
            traces = TraceLog(store).recent("r:" + scope)
        except Exception:  # noqa: BLE001
            traces = []

    stickers = []
    if section == "stickers":
        try:
            stickers = StickerFeedback(store).summary(scope)
        except Exception:  # noqa: BLE001
            stickers = []

    room_mood = None
    pairs = core = low_mood = ()
    if section == "relations":
        try:
            from src.business.qq_relations import Relations

            relations = Relations(store)
            room_mood = relations.room_mood(scope)
            pairs = relations.top_pairs(scope)
            core = relations.core_members(scope)
            low_mood = relations.low_mood_members(scope)
        except Exception:  # noqa: BLE001 - 读失败按空态展示
            room_mood, pairs, core, low_mood = None, (), (), ()

    fans = ()
    if section == "fans":
        try:
            from src.business.fan_profile import FanProfiles

            profiles = FanProfiles(store)
            fans = profiles.top(scope)
            if not fans:
                for fallback_key in (account.account_id,
                                     "%s:%s" % (platform.platform_id, account.account_id)):
                    if fallback_key != scope:
                        fans = profiles.top(fallback_key)
                        if fans:
                            break
        except Exception:  # noqa: BLE001
            fans = ()

    trends = ()
    if section == "trends":
        try:
            import json as _json
            from datetime import datetime as _dt

            from src.business.x_trend import Mention, trend

            items = []
            with store.transaction(write=False) as sql:
                try:
                    rows = sql(
                        """SELECT external_id,text,created,author FROM flowerie_mentions
                           WHERE account IN (?,?) ORDER BY created DESC LIMIT 500""",
                        (scope, account.account_id),
                    ).fetchall()
                except Exception:  # noqa: BLE001 - 历史库缺 author 列时降级
                    rows = sql(
                        """SELECT external_id,text,created FROM flowerie_mentions
                           WHERE account IN (?,?) ORDER BY created DESC LIMIT 500""",
                        (scope, account.account_id),
                    ).fetchall()
                    rows = [(r[0], r[1], r[2], "") for r in rows]
                items = [Mention(tid=str(r[0]), text=str(r[1] or ""), created=float(r[2] or 0),
                                 author=str(r[3] or "")) for r in rows]
                if not items and platform.platform_id == "x":
                    try:
                        x_rows = sql(
                            """SELECT key_id,data,changed FROM flowerie_x
                               WHERE account=? AND kind='post' ORDER BY changed DESC LIMIT 500""",
                            (account.account_id,),
                        ).fetchall()
                    except Exception:  # noqa: BLE001 - X 尚未使用过时无该表
                        x_rows = []
                    for key_id, raw_data, changed in x_rows:
                        try:
                            data = _json.loads(raw_data or "{}")
                        except Exception:  # noqa: BLE001
                            continue
                        created = 0.0
                        created_at = str(data.get("created") or "")
                        if created_at:
                            try:
                                created = _dt.fromisoformat(created_at.replace("Z", "+00:00")).timestamp()
                            except ValueError:
                                created = 0.0
                        if created <= 0:
                            created = float(changed or 0)
                        items.append(Mention(tid=str(key_id), text=str(data.get("text") or ""),
                                             created=created, author=str(data.get("author") or "")))
            min_authors = 2 if any(m.author for m in items) else 1
            trends = trend(items, window_seconds=7 * 86400, min_authors=min_authors)
        except Exception:  # noqa: BLE001 - 表缺失或无数据时按空态展示
            trends = ()

    body = render_insight(
        platform.platform_id, account.account_id, section=section,
        facts=facts, traces=traces, stickers=stickers,
        dry_text=dry_text, dry_result=dry_result,
        room_mood=room_mood, pairs=pairs, core=core, low_mood=low_mood,
        fans=fans, trends=trends,
    )
    return _page(request, body, page_title=_ctx().tr("nav.account_page.insight"),
                 current_platform=platform.platform_id,
                 current_account=account.account_id)



# --- 账号媒体库：登记 / 共享 / 撤销（v4.1） ---


async def handle_media(request: web.Request) -> web.Response:
    """媒体库页：上传登记、共享引用、撤销。全部无 JS，表单提交后 303 回本页。"""
    from src.business.media_share import MediaLibrary

    from .media_panel import MAX_UPLOAD, render_media, render_not_wired

    services = get_platform_services(request)
    platform_id = request.match_info["platform"]
    account_id = request.match_info["account"]
    account, platform = _resolve_account(services, platform_id, account_id)
    biz = get_business_services(request)
    if biz is None or getattr(biz, "store", None) is None:
        return _page(request, render_not_wired(), page_title=_ctx().tr("nav.account_page.media"),
                     current_platform=platform.platform_id, current_account=account.account_id)

    library = MediaLibrary(biz.store)
    # 归属键用不可变的 平台:账号ID，不随 binding.self_identity 变化而漂移。
    scope = "%s:%s" % (platform.platform_id, account.account_id)
    notice, errored = "", False

    if request.method == "POST":
        if request.content_length and request.content_length > MAX_UPLOAD + 64 * 1024:
            return _page(request, render_media(platform.platform_id, account.account_id,
                                               items=_media_items(library, scope),
                                               notice="文件超过大小上限", errored=True),
                         page_title=_ctx().tr("nav.account_page.media"),
                         current_platform=platform.platform_id, current_account=account.account_id)
        form = await request.post()
        action = str(form.get("action") or "")
        if action == "register":
            upload = form.get("file")
            data = b""
            if upload is not None and getattr(upload, "file", None) is not None:
                data = upload.file.read(MAX_UPLOAD + 1)
            if not data:
                notice, errored = "没有选择文件", True
            elif len(data) > MAX_UPLOAD:
                notice, errored = "文件超过大小上限", True
            else:
                filename = str(getattr(upload, "filename", "") or "")
                name = str(form.get("name") or filename or "")[:200]
                try:
                    library.register(
                        data, kind=_guess_kind(filename or name), origin_platform=platform.platform_id,
                        origin_account=scope, origin_room="",
                        name=name or "未命名素材",
                        private=str(form.get("private") or "") == "yes",
                    )
                    notice = "已登记"
                except ValueError as exc:
                    notice, errored = str(exc), True
        elif action == "share":
            room = str(form.get("room") or "")[:120]
            result = library.share(
                str(form.get("aid") or ""), platform=platform.platform_id, account=scope,
                room=room,
                private_room=_room_is_private(biz, account, room),
            )
            notice, errored = _share_notice(result.reason), result.refused
        elif action == "revoke":
            ok = library.revoke(str(form.get("aid") or ""), platform=platform.platform_id,
                                account=scope, room=str(form.get("room") or "")[:120])
            notice, errored = ("已撤销" if ok else "没有这条共享记录"), not ok
        else:
            raise web.HTTPBadRequest(text="unsupported action")
        if not errored:
            raise web.HTTPSeeOther(str(request.path))

    body = render_media(platform.platform_id, account.account_id,
                        items=_media_items(library, scope), notice=notice, errored=errored)
    return _page(request, body, page_title=_ctx().tr("nav.account_page.media"),
                 current_platform=platform.platform_id, current_account=account.account_id)


def _legacy_memory_rows(request, scope: str, platform_id: str) -> list:
    """旧单实例 QQ 的 MemoryManager 记忆（data/memory.db），供洞察页合并展示。"""
    if platform_id != "qq":
        return []
    server = app_get(request, "webui_server")
    config = getattr(server, "config", None)
    bot_qq = str(getattr(config, "BOT_QQ", "") or "").strip()
    if not bot_qq or str(scope) != "qq:" + bot_qq:
        return []
    manager = getattr(server, "_memory_manager", None)
    repository = getattr(manager, "repository", None)
    lister = getattr(repository, "iter_user_groups", None)
    reader = getattr(repository, "personal_rows", None)
    if not callable(lister) or not callable(reader):
        return []
    from src.business.privacy import sensitive
    from src.business.store import fingerprint

    out = []
    seen_users = set()
    try:
        pairs = lister()
    except Exception:  # noqa: BLE001
        return []
    for raw_user, _gid in pairs or ():
        user = str(raw_user)
        if user in seen_users:
            continue
        seen_users.add(user)
        if len(seen_users) > 100:
            break
        try:
            numeric_user = parse_ascii_int(str(raw_user), allow_negative=True)
            records = reader(numeric_user if numeric_user is not None else raw_user)
        except Exception:  # noqa: BLE001
            continue
        for gid, body, stamp, _source, status, _attribute, note_id in records:
            if status != "current" or not body:
                continue
            ref = ("legacy:%s:%s" % (user, note_id) if note_id
                   else "legacy:%s:%s" % (user, fingerprint(str(gid), str(body))[:16]))
            text = str(body)
            out.append((ref, text, float(stamp or 0), bool(sensitive(text))))
            if len(out) >= 2000:
                return out
    return out


def _room_is_private(biz, account, room: str) -> bool:
    """服务端判定目标会话是否私聊（不信任表单 checkbox）。查不到会话一律按非私聊处理。"""
    room = str(room or "").strip()
    if not room:
        return False
    repository = getattr(biz, "repository", None)
    lister = getattr(repository, "list_sessions_by_account", None)
    if not callable(lister):
        return False
    try:
        sessions = lister(account.account_id, limit=500)
    except Exception:  # noqa: BLE001
        return False
    for session in sessions or ():
        if str(getattr(session, "external_id", "")) == room or str(getattr(session, "session_key", "")) == room:
            return str(getattr(session, "conversation_type", "")) == "private"
    return False


def _media_items(library, scope: str) -> list:
    """本账号登记过的素材（按来源账号过滤，不把别人的库混进来）。"""
    rows = []
    try:
        with library.store.transaction(write=False) as sql:
            rows = sql(
                """SELECT aid,kind,name,origin_platform,origin_account,private,created
                   FROM flowerie_media WHERE origin_account=? ORDER BY created DESC LIMIT 200""",
                (scope,),
            ).fetchall()
    except Exception:  # noqa: BLE001 - 表缺失时按空库展示
        return []
    return [
        {"aid": r[0], "kind": r[1], "name": r[2], "origin_platform": r[3],
         "origin_account": r[4], "private": bool(r[5])}
        for r in rows
    ]


def _guess_kind(name: str) -> str:
    lowered = str(name or "").lower()
    for ext, kind in ((".png", "image"), (".jpg", "image"), (".jpeg", "image"),
                      (".gif", "image"), (".webp", "image"), (".mp4", "video"),
                      (".mp3", "audio"), (".wav", "audio"), (".pdf", "document")):
        if lowered.endswith(ext):
            return kind
    return "file"


def _share_notice(reason: str) -> str:
    return {
        "shared": "已共享",
        "unknown_asset": "素材不存在",
        "private_asset_needs_private_room": "私密素材只能共享到私聊",
        "private_asset_cross_account": "私密素材不能跨账号共享",
    }.get(reason, "共享失败：%s" % reason)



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
    app.router.add_get("/panel/x/callback", x_callback)
    route("POST", "/panel/x/finish", x_panel)
    route("GET", "/panel/x/asset/{account:acc_[0-9a-f]{8}}/{asset:[0-9a-f]{20}}", x_panel)
    for path in ("/panel/x", "/panel/platforms/x/accounts/{account:acc_[0-9a-f]{8}}/studio"):
        route("GET", path, x_panel)
        route("POST", path, x_panel)

    for path in ("/panel/workflows", account_base + "/workflows"):
        route("GET", path, handle_workflows)
        route("POST", path, handle_workflows)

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
    route("GET", account_base + "/business", handle_social)
    route("POST", account_base + "/business", handle_social)
    route("GET", f"{account_base}/{ACCOUNT_PAGE_OVERVIEW}", handle_account_overview)
    route("GET", f"{account_base}/{ACCOUNT_PAGE_CHATS}", handle_account_chats)
    # B3-UI 会话正文：pending 字面量先于 {session_key} 注册（匹配按注册顺序，
    # pending 不会被动态段吃掉；真实 composite 恒含 '|'，不会碰撞）
    route("GET", f"{account_base}/{ACCOUNT_PAGE_CHATS}/{PENDING_PAGE}", handle_chats_pending)
    route("GET", f"{account_base}/{ACCOUNT_PAGE_CHATS}/{{session_key:[^/]+}}", handle_chat_detail)
    route("POST", f"{account_base}/{ACCOUNT_PAGE_CHATS}/{{session_key:[^/]+}}/reply", handle_chat_reply)
    route("POST", f"{account_base}/{ACCOUNT_PAGE_CHATS}/{PENDING_PAGE}/{{operation_key:[A-Za-z0-9_.\\-]+}}/confirm",
          handle_pending_confirm)
    route("POST", f"{account_base}/{ACCOUNT_PAGE_CHATS}/{PENDING_PAGE}/{{operation_key:[A-Za-z0-9_.\\-]+}}/mark-failed",
          handle_pending_mark_failed)
    route("GET", f"{account_base}/{ACCOUNT_PAGE_CONNECTIONS}", handle_account_connections)
    route("GET", f"{account_base}/{ACCOUNT_PAGE_CONNECTIONS}/new", handle_connection_wizard)
    route("POST", f"{account_base}/{ACCOUNT_PAGE_CONNECTIONS}/new", handle_connection_wizard)
    route("POST", f"{account_base}/{ACCOUNT_PAGE_CONNECTIONS}/create", handle_connection_create)
    route("GET", f"{account_base}/{ACCOUNT_PAGE_DIAGNOSTICS}", handle_account_diagnostics)
    route("GET", f"{account_base}/insight", handle_insight)
    route("GET", f"{account_base}/media", handle_media)
    route("POST", f"{account_base}/media", handle_media)
    route("POST", f"{account_base}/insight", handle_insight)
    route("POST", f"{account_base}/{ACCOUNT_PAGE_DIAGNOSTICS}/test", handle_diagnostics_test)
    route("GET", f"{account_base}/{ACCOUNT_PAGE_CONFIG}", handle_account_config)
    route("POST", f"{account_base}/{ACCOUNT_PAGE_CONFIG}/save", handle_config_save)
    route("POST", f"{account_base}/{ACCOUNT_PAGE_CONFIG}/delete", handle_config_delete)

    # 旧入口重定向（LEGACY_ROUTE_MAP 落成真实路由：旧 URL → 新位置 302）
    for key in LEGACY_REDIRECT_KEYS:
        route("GET", f"/panel/{key}", _legacy_redirect(resolve_legacy_route(key)))


__all__ = ["LEGACY_REDIRECT_KEYS", "register"]
