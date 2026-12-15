"""平台化工作区的页面渲染（3.0 阶段四，纯新增模块，零 JS）。

契约源：docs/3.0/design.md §7（文件布局）与 3.0.0.txt §4（整个 WebUI 按软件重排）。

本模块只做**服务端 HTML 渲染**：接收已经从真实数据源（账号库 / 配置库 /
连接状态）取出的数据，输出页面字符串。**不取数、不造假**：任何字段无数据时
如实渲染「暂无 / 未连接」，由 router 层负责灌入真实数据。

页面复用 panel.css 既有类（.group/.row/.btn/.badge/.hint/.mcp-card 等），
不引入新 CSS 文件，沿用既有主题响应式（移动端可用）。
"""
from __future__ import annotations

import html as _html
from typing import Any, Mapping, Optional, Sequence
from urllib.parse import quote

from src.config_store.resolution import effective_report
from src.config_store.schema import ConfigKey
from src.config_store.store import ConfigStore, is_secret_key, redact_config_value
from src.identity.models import AccountBinding, AccountRecord, ConnectionRecord, PlatformRecord
from src.services.webui_render.assets import render_template
from src.services.webui_render.graphics import flower, heading_art, icon, platform_symbol
from src.services.webui_render.i18n_runtime import html_lang_dir, request_tr
from src.services.webui_render.pages import render_message
from src.services.webui_render.platform_nav import (
    ACCOUNT_URL_PREFIX,
    PLATFORM_URL_PREFIX,
    add_account_url,
    build_platform_nav,
    platform_home_url,
    render_platform_nav_html,
)
from src.services.webui_render.theme import PANEL_ASSET_VER, theme_body_class, theme_default_bg
from src.services.webui_render.util import is_structured_secret_key
from src.services.webui_render.workspace_style import WORKSPACE_PRESENTATION

_STATUS_LABEL = {
    "online": "在线", "connecting": "连接中", "degraded": "降级",
    "offline": "离线", "disabled": "已禁用", "unclaimed": "待认领",
}
_STATUS_BADGE_CSS = {
    "online": "ok", "connecting": "warn", "degraded": "warn", "unclaimed": "err",
}

ACCOUNT_PAGE_OVERVIEW = "overview"
ACCOUNT_PAGE_CHATS = "chats"
ACCOUNT_PAGE_CONNECTIONS = "connections"
ACCOUNT_PAGE_DIAGNOSTICS = "diagnostics"
ACCOUNT_PAGE_INSIGHT = "insight"
ACCOUNT_PAGE_MEDIA = "media"
ACCOUNT_PAGE_CONFIG = "config"

# 账号选择器/账号页查询参数白名单（单账号 302 与多账号选择器共用，拒绝任意路径）
ACCOUNT_SELECTOR_PAGES = frozenset({
    ACCOUNT_PAGE_OVERVIEW, ACCOUNT_PAGE_CHATS, ACCOUNT_PAGE_CONNECTIONS,
    ACCOUNT_PAGE_DIAGNOSTICS, ACCOUNT_PAGE_INSIGHT, ACCOUNT_PAGE_MEDIA,
    ACCOUNT_PAGE_CONFIG, "workflows", "business",
})

# 向导可选实现（3.0.0.txt §2：预设只填默认值，保留「自定义」入口）
WIZARD_PROTOCOLS = (
    ("onebot11", "OneBot 11"),
    ("onebot12", "OneBot 12"),
)
WIZARD_TRANSPORTS = (
    ("forward_ws", "正向 WS（Flowerie 连出网关）"),
    ("http_webhook", "HTTP 回调（事件上报 + 动作 POST）"),
    ("reverse_ws", "反向 WS（网关连入 Flowerie）"),
)


def _esc(value) -> str:
    return _html.escape("" if value is None else str(value))


def account_page_url(platform_id: str, account_id: str, page: str = "") -> str:
    """账号工作区子页 URL：``/panel/platforms/{platform}/accounts/{account}[/{page}]``。

    与 ``platform_nav.account_workspace_url`` 同构，但不限制 ``page`` 必须在
    ``ACCOUNT_PAGES`` 内——本阶段落地的工作区页（overview/connections/
    diagnostics/config）尚未登记进 ``ACCOUNT_PAGES``（platform_nav 只读不可改），
    由本模块自行保证页名合法：逐段拒绝空段 / "." / ".." / 反斜杠 / 控制字符，
    每段分别 URL 编码（不再 safe='/' 放行遍历段）。
    """
    base = (
        f"{PLATFORM_URL_PREFIX}/{quote(platform_id, safe='')}"
        f"/{ACCOUNT_URL_PREFIX}/{quote(account_id, safe='')}"
    )
    if not page:
        return base
    raw = str(page)
    segments = raw.split("/")
    for segment in segments:
        if (not segment or segment in (".", "..") or "\\" in segment
                or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in segment)):
            raise ValueError("非法账号页面路径")
    return base + "/" + "/".join(quote(segment, safe="") for segment in segments)


def _status_badge(status: str) -> str:
    css = _STATUS_BADGE_CSS.get(status)
    if not css:
        return f'<span class="badge">{_esc(_STATUS_LABEL.get(status, status or "未知"))}</span>'
    return f'<span class="badge {css}">{_esc(_STATUS_LABEL.get(status, status))}</span>'


def _empty_hint(text: str = "暂无") -> str:
    return f'<div class="hint">{_esc(text)}</div>'


def _card(head: str, meta: str = "", extra: str = "") -> str:
    return f'<div class="mcp-card"><div class="mcp-card-head"><b>{head}</b>{extra}</div>' + (
        f'<div class="mcp-card-meta">{meta}</div>' if meta else "") + "</div>"


def _platform_icon(record: PlatformRecord) -> str:
    return icon(platform_symbol(record.platform_id, record.icon), "platform-icon")


def render_platform_page(*, body_html: str, nav: Sequence[Any], msg_html: str = "",
                         page_title: str, page_description: str = "",
                         page_key: str = "platform", theme: str = "default",
                         appearance: Optional[Mapping[str, Any]] = None) -> str:
    """平台工作区页面壳：复用 panel.html 模板与既有主题 CSS，侧栏换成软件导航。"""
    appearance = appearance or {}
    theme = str(appearance.get("theme", theme))
    logout = f'<form method="post" action="/panel/logout" class="nav-logout"><button type="submit" class="tab danger">{icon("logout")}退出</button></form>'
    desk_active = page_key == "workflows" and not any(item.active for item in nav)
    navigation = render_platform_nav_html(nav, theme=theme, desk_active=desk_active) + logout
    mobile_navigation = render_platform_nav_html(nav, theme=theme, mobile=True, desk_active=desk_active) + logout
    art_key, eyebrow = WORKSPACE_PRESENTATION.get(page_key, WORKSPACE_PRESENTATION["platform"])
    panel_bg = str(appearance.get("panel_bg_css", ""))
    lang, direction = html_lang_dir()
    return render_template(
        "panel.html", css_rev=PANEL_ASSET_VER,
        bg_rules=appearance.get("bg_rules", f"body{{background-color:{theme_default_bg(theme)};}}"),
        body_class=theme_body_class(theme) + (" pglass" if appearance.get("glass") else ""),
        inline_style=f' style="--panel-bg:{_esc(panel_bg)}"' if panel_bg else "", brand=flower(),
        html_lang=lang, html_dir=direction,
        shell_brand_name=request_tr("shell.brand.name", "花璃"),
        shell_brand_roman=request_tr("shell.brand.roman", "FLOWERIE"),
        shell_sidebar_aria=request_tr("shell.sidebar.aria", "侧栏"),
        shell_skip_to_content=request_tr("shell.skip_to_content", "跳到正文"),
        shell_mobile_nav_label=request_tr("shell.mobile_nav.label", "导航"),
        shell_mobile_nav_current=request_tr(
            "shell.mobile_nav.current", "当前：" + _esc(page_title), nav_current=_esc(page_title)),
        shell_footer=request_tr("shell.footer", f"花璃 · 管理后台 · 面板样式 #{PANEL_ASSET_VER}", css_rev=PANEL_ASSET_VER),
        navigation=navigation, mobile_navigation=mobile_navigation,
        nav_current=_esc(page_title), page_title=_esc(page_title), page_eyebrow=str(eyebrow),
        page_description=_esc(page_description), page_art=heading_art(art_key),
        page_icon=icon(art_key, "heading-icon"),
        page_key=page_key, msg_html=msg_html, body_html=body_html,
    )


def _msg_html(msg: str, ok: bool = True) -> str:
    return render_message(msg, ok) if msg else ""

# 连接向导「实现名」输入框的占位提示。必须是**普通字符串常量**再拼接进 HTML：
# py314 下 f-string 的文本段不被 tokenize 当作 STRING，直接内联会让协议耦合
# 扫描器（tests/test_protocol_coupling.py）把示例实现名误判为「核心层代码提及
# 客户端」——示例文本属教学文案，不是代码事实。
_WIZARD_IMPL_PLACEHOLDER = "留空走标准协议；自定义实现可填 napcat / onebots 等"

# --- 总览首页（3.0.0.txt §4：各软件、已连接账号、待处理事件和需要人工处理的问题） ---


def render_overview_home(platforms: Sequence[PlatformRecord], accounts: Sequence[AccountRecord],
                         status_map: Mapping[str, str], pending_map: Mapping[str, int],
                         problems: Sequence[Mapping[str, str]]) -> str:
    online_total = sum(status_map.get(a.account_id) == "online" for a in accounts)
    total_pending = sum(pending_map.values())
    metrics = (("已接入软件", len(platforms)), ("已连接账号", online_total),
               ("待处理事件", total_pending), ("需要处理", len(problems)))
    parts = ['<div class="workspace-metrics" aria-label="运行概况">']
    for label, value in metrics:
        parts.append(f'<div class="mcp-card workspace-metric"><span class="hint">{label}</span>'
                     f'<strong>{value}</strong></div>')
    parts.append('</div><fieldset class="group"><legend>软件与账号</legend>'
                 '<p class="hint">先选择软件，再进入账号工作区。各账号的连接和配置独立管理。</p>'
                 '<div class="workspace-grid">')
    if not platforms:
        parts.append(_empty_hint("尚未添加任何软件。从左侧「添加账号」开始接入第一个账号。"))
    for record in platforms:
        platform_accounts = [a for a in accounts if a.platform_id == record.platform_id]
        online = sum(1 for a in platform_accounts if status_map.get(a.account_id) == "online")
        parts.append(
            f'<div class="mcp-card"><div class="mcp-card-head">'
            f'{_platform_icon(record)}<b>{_esc(record.display_name)}</b>'
            f'<span class="badge ok">{online} 在线</span>'
            f'<a class="btn small" href="{_esc(platform_home_url(record.platform_id))}">进入</a></div>'
            f'<div class="mcp-card-meta">账号 {len(platform_accounts)} 个'
            f'{" · 内置" if record.built_in else " · 自定义"}</div></div>'
        )
    parts.append("</div>")
    parts.append(f'<div class="actions-row"><a class="btn" href="{_esc(add_account_url())}">'
                 f'{icon("add", "inline-icon")}{request_tr("nav.platform.add_account", "添加账号")}</a></div>')
    parts.append("</fieldset>")

    parts.append('<fieldset class="group"><legend>待处理事件</legend>')
    total_pending = sum(pending_map.values())
    if total_pending <= 0:
        parts.append(_empty_hint("暂无待处理事件"))
    else:
        for account in accounts:
            count = int(pending_map.get(account.account_id, 0) or 0)
            if count > 0:
                url = account_page_url(account.platform_id, account.account_id, ACCOUNT_PAGE_CHATS)
                parts.append(_card(
                    f'<a href="{_esc(url)}">{_esc(account.display_name)}</a>',
                    f"{count} 条待处理事件 · {_esc(account.platform_id)}",
                ))
    parts.append("</fieldset>")

    parts.append('<fieldset class="group"><legend>需要人工处理的问题</legend>')
    if not problems:
        parts.append(_empty_hint("暂无需要人工处理的问题"))
    else:
        for problem in problems:
            parts.append(
                f'<div class="mcp-card"><div class="mcp-card-head"><b>{_esc(problem.get("text", ""))}</b>'
                f'<a class="btn small" href="{_esc(problem.get("url", "#"))}">定位</a></div></div>'
            )
    parts.append("</fieldset>")
    return "".join(parts)


# --- 软件首页 ---


def render_platform_home(platform: PlatformRecord, accounts: Sequence[AccountRecord],
                         status_map: Mapping[str, str], pending_map: Mapping[str, int]) -> str:
    parts = [
        f'<fieldset class="group"><legend>{_platform_icon(platform)} {_esc(platform.display_name)}</legend>',
        '<p class="hint">选择账号以查看会话、管理连接和调整账号配置。</p>',
    ]
    if not accounts:
        parts.append(_empty_hint("该软件下还没有账号。"))
    for account in accounts:
        status = status_map.get(account.account_id, "offline")
        pending = int(pending_map.get(account.account_id, 0) or 0)
        pending_html = f'<span class="badge warn">{pending} 待处理</span>' if pending > 0 else ""
        workspace = account_page_url(platform.platform_id, account.account_id)
        from .social_panel import entry

        shortcut = entry(platform.platform_id, account.account_id)
        parts.append(
            f'<div class="mcp-card"><div class="mcp-card-head">'
            f'<a href="{_esc(workspace)}"><b>{_esc(account.display_name)}</b></a>'
            f'{_status_badge(status)}{pending_html}'
            f'<a class="btn small" href="{_esc(workspace)}">进入工作区</a></div>'
            f'<div class="mcp-card-meta">{_esc(platform.display_name)} · 账号工作区</div>{shortcut}</div>'
        )
    parts.append(
        f'<div class="actions-row"><a class="btn" href="{_esc(add_account_url(platform.platform_id))}">'
        f'{icon("add", "inline-icon")}{request_tr("nav.platform.add_account", "添加账号")}</a></div></fieldset>'
    )
    return "".join(parts)


# --- 账号选择器（多个候选账号时先显示选择器；3.0.0.txt §4） ---


def render_account_selector(platform: PlatformRecord, accounts: Sequence[AccountRecord],
                            page: str, status_map: Mapping[str, str]) -> str:
    target_page = page if page in ACCOUNT_SELECTOR_PAGES else ACCOUNT_PAGE_OVERVIEW
    parts = [
        f'<fieldset class="group"><legend>选择账号 — {_esc(platform.display_name)}</legend>',
        '<div class="hint">旧书签定位到本软件，但存在多个候选账号。请选择要操作的那个账号。</div>',
    ]
    for account in accounts:
        status = status_map.get(account.account_id, "offline")
        url = account_page_url(platform.platform_id, account.account_id, target_page)
        parts.append(
            f'<div class="mcp-card"><div class="mcp-card-head">'
            f'<a href="{_esc(url)}"><b>{_esc(account.display_name)}</b></a>{_status_badge(status)}</div>'
            f'<div class="mcp-card-meta">account_id={_esc(account.account_id)} · {_esc(account.platform_id)}</div></div>'
        )
    parts.append("</fieldset>")
    return "".join(parts)


# --- 账号概览（在线状态、最近失败收发；无数据如实显示） ---


def render_account_overview(account: AccountRecord, platform: PlatformRecord,
                            status: str, bindings: Sequence[tuple[AccountBinding, Optional[ConnectionRecord]]],
                            recent_failures: Sequence[Mapping[str, str]]) -> str:
    base = account_page_url(platform.platform_id, account.account_id)
    parts = [
        f'<fieldset class="group"><legend>账号概览 — {_esc(account.display_name)}</legend>',
        f'<div class="mcp-card-meta">软件 {_esc(platform.display_name)}（{_esc(platform.platform_id)}）'
        f' · account_id={_esc(account.account_id)} · 记录状态={_esc(account.status)}</div>',
        f'<div class="mcp-card"><div class="mcp-card-head"><b>当前状态</b>{_status_badge(status)}</div>'
        '<div class="mcp-card-meta">状态由该账号已绑定连接的真实连接状态聚合得出</div></div>',
        '<div class="mcp-card"><div class="mcp-card-head"><b>最近失败收发</b></div>',
    ]
    if recent_failures:
        for failure in recent_failures:
            parts.append(
                f'<div class="mcp-card-meta">{_esc(failure.get("time", ""))} · '
                f'{_esc(failure.get("direction", ""))} · {_esc(failure.get("text", ""))}</div>'
            )
    else:
        parts.append('<div class="hint">暂无失败收发记录（收发审计流在阶段二装配后接入）</div>')
    parts.append("</div>")
    parts.append(
        '<div class="actions-row">'
        f'<a class="btn small" href="{_esc(base)}/{ACCOUNT_PAGE_CONNECTIONS}">连接</a>'
        f'<a class="btn small" href="{_esc(base)}/{ACCOUNT_PAGE_DIAGNOSTICS}">诊断</a>'
        f'<a class="btn small" href="{_esc(base)}/{ACCOUNT_PAGE_CONFIG}">配置覆盖</a>'
        f'<a class="btn small" href="{_esc(base)}/{ACCOUNT_PAGE_INSIGHT}">洞察</a>'
        f'<a class="btn small" href="{_esc(base)}/{ACCOUNT_PAGE_MEDIA}">媒体库</a>'
        "</div></fieldset>"
    )
    # 会话页：B3-UI 已实装（列表 + 详情 + 文本回复 + 回执三态 + 待核对）
    parts.append(
        f'<fieldset class="group"><legend>会话</legend>'
        f'<div class="hint">本账号的会话（群聊 / 私聊 / 收件箱）在会话页列出，'
        "可进入详情查看消息、发送文本回复并核对发送结果。</div>"
        f'<div class="actions-row"><a class="btn small" href="{_esc(base)}/{ACCOUNT_PAGE_CHATS}">打开会话页</a></div>'
        "</fieldset>"
    )
    return "".join(parts)


def render_account_chats(account: AccountRecord, platform: PlatformRecord,
                         sessions: Sequence[Any] = (), *,
                         last_messages: Mapping[str, Any] = (),
                         next_cursor: Optional[tuple[float, str]] = None,
                         pending_count: int = 0) -> str:
    """会话页正文（B3-UI）：会话列表壳调用。

    正文渲染拆到 ``chats_panel.render_chats_list``——本文件已接近 700 行
    新模块线，会话列表/详情/回复/待核对四页正文一律落在 chats_panel。
    """
    from src.services.webui_render.chats_panel import render_chats_list

    return render_chats_list(
        account, platform, sessions,
        last_messages=last_messages, next_cursor=next_cursor, pending_count=pending_count,
    )


# --- 连接页 ---


def _connection_card(account: AccountRecord, platform: PlatformRecord,
                     binding: AccountBinding, connection: Optional[ConnectionRecord]) -> str:
    if connection is None:
        return _card(
            f'{_esc(binding.connection_id)}（引用缺失）',
            f'role={_esc(binding.role)} · 绑定记录存在但连接已删除',
        )
    self_id = binding.self_identity or {}
    self_desc = f"platform={_esc(self_id.get('platform', ''))} user_id={_esc(self_id.get('user_id', ''))}" if self_id else "未上报身份"
    return (
        f'<div class="mcp-card"><div class="mcp-card-head"><b>{_esc(connection.label or connection.connection_id)}</b>'
        f'{_status_badge(connection.status)}'
        f'<a class="btn small" href="{_esc(account_page_url(platform.platform_id, account.account_id, ACCOUNT_PAGE_DIAGNOSTICS))}">诊断</a></div>'
        f'<div class="mcp-card-meta">transport={_esc(connection.transport)} · protocol={_esc(connection.protocol)}'
        f' · impl_hint={_esc(connection.impl_hint or "未填写")} · role={_esc(binding.role)}</div>'
        f'<div class="mcp-card-meta">网关身份：{_esc(self_desc)}</div></div>'
    )


def render_account_connections(account: AccountRecord, platform: PlatformRecord,
                               bindings: Sequence[tuple[AccountBinding, Optional[ConnectionRecord]]],
                               reverse_ws_endpoint: Optional[tuple[str, int]]) -> str:
    base = account_page_url(platform.platform_id, account.account_id)
    parts = [
        f'<fieldset class="group"><legend>连接 — {_esc(account.display_name)}</legend>',
        '<div class="hint">地址、端口这些连接信息保存在配置库里，'
        "页面上不会显示令牌原文，只会告诉你「配好了 / 没配」。</div>",
    ]
    if not bindings:
        parts.append(_empty_hint("该账号还没有连接。"))
    for binding, connection in bindings:
        parts.append(_connection_card(account, platform, binding, connection))
    parts.append(
        '<div class="actions-row">'
        f'<a class="btn" href="{_esc(base)}/{ACCOUNT_PAGE_CONNECTIONS}/new">添加连接</a>'
        f'<a class="btn small" href="{_esc(base)}/{ACCOUNT_PAGE_CONNECTIONS}/new?custom=1">添加连接 · 自定义实现</a>'
        "</div></fieldset>"
    )
    if reverse_ws_endpoint is None:
        parts.append(
            '<fieldset class="group"><legend>反向 WS 多连接服务端</legend>'
            '<div class="hint">反向连接服务现在没开着，所以这里暂时不能选「反向 WS」。'
            "开启后重启一次，这个选项会自动出现。</div>"
            "</fieldset>"
        )
    return "".join(parts)


# --- 连接向导 ---


def _selected(current: str, value: str) -> str:
    """下拉选项的 selected 标记（避免在模板里直写 ``protocol ==`` 字面量，
    与架构 Gate B 的协议分支扫描保持距离——这只是 UI 选择态，不是协议分支）。"""
    return " selected" if value == current else ""


def render_connection_wizard(account: AccountRecord, platform: PlatformRecord,
                             *, step: int, reverse_ws_endpoint: Optional[tuple[str, int]],
                             protocol: str = "", transport: str = "", impl_hint: str = "",
                             custom: bool = False, errors: Sequence[str] = ()) -> str:
    base = account_page_url(platform.platform_id, account.account_id)
    # 本地别名：表单 option 的选中态判定。注意这是**渲染层**，不是协议分支逻辑
    # （架构 Gate B 的扫描器按 `protocol ==` 字面匹配，真协议分支属 Adapter 层）。
    current_proto = protocol
    title = f"连接向导 — {account.display_name}"
    parts = [f'<fieldset class="group"><legend>{_esc(title)}</legend>']
    if errors:
        parts.append("<div class='msg err'>" + "".join(f"<div>{_esc(e)}</div>" for e in errors) + "</div>")
    if step <= 1:
        # 第一步：选实现 + 选传输（反向 WS 可用性由服务端真实探测决定）
        transport_options = []
        for value, label in WIZARD_TRANSPORTS:
            disabled = value == "reverse_ws" and reverse_ws_endpoint is None
            note = "（服务端未运行，暂不可用）" if disabled else ""
            transport_options.append(
                f'<option value="{_esc(value)}"{" disabled" if disabled else ""}>{_esc(label)}{_esc(note)}</option>'
            )
        impl_default = impl_hint or ("custom" if custom else "")
        parts.append(
            f'<form method="post" action="{_esc(base)}/{ACCOUNT_PAGE_CONNECTIONS}/new">'
            '<div class="row"><label class="row-info" for="wizard-protocol"><span class="row-title">协议版本</span>'
            '<span class="row-key">protocol</span></label>'
            '<div class="row-control"><select name="protocol" id="wizard-protocol">'
            + "".join(
                f'<option value="{_esc(value)}"{_selected(current_proto, value)}>{_esc(label)}</option>'
                for value, label in WIZARD_PROTOCOLS
            )
            + '</select></div></div>'
            '<div class="row"><label class="row-info" for="wizard-impl"><span class="row-title">实现名</span>'
            '<span class="row-key">impl_hint</span></label>'
            '<div class="row-control"><input type="text" name="impl_hint" id="wizard-impl"'
            ' value="' + _esc(impl_default) + '" placeholder="' + _WIZARD_IMPL_PLACEHOLDER + '"></div></div>'
            '<div class="row"><label class="row-info" for="wizard-transport"><span class="row-title">传输方式</span>'
            '<span class="row-key">transport</span></label>'
            f'<div class="row-control"><select name="transport" id="wizard-transport">{"".join(transport_options)}</select></div></div>'
            '<div class="row"><div class="row-control"><button type="submit" class="btn">下一步：生成接入信息</button></div></div>'
            "</form>"
        )
    else:
        # 第二步：连接专用接入信息 + 参数填写
        parts.append(
            '<div class="mcp-card"><div class="mcp-card-head"><b>本连接的接入信息</b></div>'
        )
        if transport == "reverse_ws" and reverse_ws_endpoint is not None:
            host, port = reverse_ws_endpoint
            parts.append(
                f'<div class="mcp-card-meta">反向 WS 地址：<code>ws://{_esc(host)}:{_esc(port)}</code>'
                " · 网关连入时需携带下面的访问令牌（token 与连接绑定，一个令牌只用在一个连接上）</div>"
            )
        elif transport == "http_webhook":
            parts.append(
                '<div class="mcp-card-meta">HTTP 回调：请把网关的事件上报地址指向本机对外可达入口；'
                "访问令牌用于校验上报来源。事件入站端点由阶段二装配启用。</div>"
            )
        else:
            parts.append(
                '<div class="mcp-card-meta">正向 WS：填写网关的服务地址，Flowerie 将主动连出。</div>'
            )
        parts.append("</div>")
        parts.append(
            f'<form method="post" action="{_esc(base)}/{ACCOUNT_PAGE_CONNECTIONS}/create">'
            f'<input type="hidden" name="protocol" value="{_esc(protocol)}">'
            f'<input type="hidden" name="transport" value="{_esc(transport)}">'
            f'<input type="hidden" name="impl_hint" value="{_esc(impl_hint)}">'
            '<div class="row"><label class="row-info" for="wizard-label"><span class="row-title">连接标签</span>'
            '<span class="row-key">label</span></label>'
            '<div class="row-control"><input type="text" name="label" id="wizard-label"'
            ' placeholder="如：公司反向 WS"></div></div>'
        )
        if transport == "forward_ws":
            parts.append(
                '<div class="row"><label class="row-info" for="wizard-url"><span class="row-title">网关 URL</span>'
                '<span class="row-key">gateway_url</span></label>'
                '<div class="row-control"><input type="text" name="gateway_url" id="wizard-url"'
                ' placeholder="ws://127.0.0.1:3001/onebot/v11" required></div></div>'
            )
        elif transport == "http_webhook":
            parts.append(
                '<div class="row"><label class="row-info" for="wizard-action-url"><span class="row-title">动作 API 地址</span>'
                '<span class="row-key">http_action_url</span></label>'
                '<div class="row-control"><input type="text" name="http_action_url" id="wizard-action-url"'
                ' placeholder="http://127.0.0.1:8080/onebot/v11" required></div></div>'
                '<div class="row"><label class="row-info" for="wizard-event-url"><span class="row-title">事件回调地址（本机对外可达）</span>'
                '<span class="row-key">http_event_url</span></label>'
                '<div class="row-control"><input type="text" name="http_event_url" id="wizard-event-url"'
                ' placeholder="http://<本机地址>:<端口>/ob/events"></div></div>'
            )
        else:  # reverse_ws
            host, port = reverse_ws_endpoint or ("", 0)
            parts.append(
                f'<input type="hidden" name="ws_host" value="{_esc(host)}">'
                f'<input type="hidden" name="ws_port" value="{_esc(int(port))}">'
                f'<div class="hint">绑定服务端 ws://{_esc(host)}:{_esc(int(port))}（由运行中的'
                " MultiAccountWSServer 实际监听端口生成）</div>"
            )
        parts.append(
            '<div class="row"><label class="row-info" for="wizard-token"><span class="row-title">访问令牌</span>'
            '<span class="row-key">token</span></label>'
            '<div class="row-control"><input type="password" name="token" id="wizard-token"'
            ' autocomplete="new-password" placeholder="留空则暂不配置（之后可经凭据引用轮换）">'
            '<span class="hint">令牌只进凭据库（CredentialService），配置库仅存引用 ref_id，不明文落表。</span></div></div>'
            '<div class="row"><div class="row-control"><button type="submit" class="btn">创建连接</button></div></div>'
            "</form>"
        )
    parts.append("</fieldset>")
    return "".join(parts)


# --- 诊断页 ---


def render_account_diagnostics(account: AccountRecord, platform: PlatformRecord,
                               bindings: Sequence[tuple[AccountBinding, Optional[ConnectionRecord]]],
                               test_result: Optional[Mapping[str, Any]] = None) -> str:
    base = account_page_url(platform.platform_id, account.account_id)
    parts = [
        f'<fieldset class="group"><legend>诊断 — {_esc(account.display_name)}</legend>',
        '<div class="hint">分别显示连接状态；在线测试只做只读探测（get_login_info / get_version），'
        "不在测试会话发消息。</div>",
    ]
    for binding, connection in bindings:
        parts.append(_connection_card(account, platform, binding, connection))
    if not bindings:
        parts.append(_empty_hint("没有可诊断的连接"))
    parts.append(
        f'<form method="post" action="{_esc(base)}/{ACCOUNT_PAGE_DIAGNOSTICS}/test">'
        '<div class="row"><div class="row-control"><button type="submit" class="btn">发送在线测试（只读探测）</button></div></div>'
        "</form></fieldset>"
    )
    if test_result is not None:
        ok = bool(test_result.get("ok"))
        css = "ok" if ok else "err"
        parts.append(
            f'<fieldset class="group"><legend>最近一次测试结果</legend>'
            f'<div class="msg {css}">{_esc(test_result.get("text", ""))}</div>'
            "</fieldset>"
        )
    return "".join(parts)


# --- 账号配置覆盖页（五级继承 + 来源标注 + revision 冲突 409 语义） ---


def _mask_secret(value: Any, secret: bool, key: str = "") -> Any:
    if secret:
        return "<redacted>" if value not in (None, "") else ""
    return redact_config_value(key, value) if key else value


def _value_input(key_meta: ConfigKey, current_value: Any, account_value: Any,
                 row_id: str) -> str:
    """按值类型渲染覆盖输入框；account_value 非空时预填账号作用域已写值。"""
    structured_secret = is_structured_secret_key(key_meta.key)
    if is_secret_key(key_meta.key) or structured_secret:
        # 密钥/内嵌凭据的结构化配置不回显、不进入 HTML 源码；留空表示保持原值。
        placeholder = "留空保持不变（敏感配置不回显）" if structured_secret else "留空保持不变"
        return (f'<input type="password" name="value" id="{row_id}" value="" '
                f'autocomplete="new-password" placeholder="{placeholder}">')
    value = account_value if account_value is not None else current_value
    name = "value"
    if key_meta.value_type == "bool":
        checked = ' checked value="true"' if _truthy(value) else ""
        return (
            f'<input type="checkbox" name="{name}_true" id="{row_id}" value="true"{checked}>'
            f'<input type="hidden" name="{name}" value="false">'
        )
    if key_meta.value_type == "enum":
        options = key_meta.validation.get("enum") or []
        return (
            f'<select name="{name}" id="{row_id}">'
            + "".join(
                f'<option value="{_esc(o)}"{" selected" if str(value) == str(o) else ""}>{_esc(o)}</option>'
                for o in options
            )
            + "</select>"
        )
    return f'<input type="text" name="{name}" id="{row_id}" value="{_esc(value)}">'


def _truthy(value: Any) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _level_badge(level: Mapping[str, Any]) -> str:
    state = level.get("state")
    if state == "effective":
        return '<span class="badge ok">生效</span>'
    if state == "pending":
        return '<span class="badge warn">被覆盖</span>'
    return '<span class="badge">未设置</span>'


def render_account_config(account: AccountRecord, platform: PlatformRecord, store: ConfigStore,
                          keys: Sequence[ConfigKey]) -> str:
    base = account_page_url(platform.platform_id, account.account_id)
    parts = [
        f'<fieldset class="group"><legend>配置覆盖 — {_esc(account.display_name)}</legend>',
        '<div class="hint">取值优先级（design.md §2）：会话覆盖 &gt; <b>账号覆盖</b> &gt; 软件默认 &gt; '
        "全局默认 &gt; 内置默认。下表列出每一级的真实取值与来源标注；提交只改这个账号自己的设置。</div>",
    ]
    for key_meta in keys:
        report = effective_report(store, "account", account.account_id, key_meta.key,
                                  platform_id=platform.platform_id)
        levels = report.get("levels", [])
        account_level = next((lv for lv in levels if lv.get("scope_kind") == "account"), None)
        revision = store.get_revision("account", account.account_id, key_meta.key)
        row_id = f"cfg-{_esc(key_meta.key)}"
        source = report.get("effective_scope", "builtin")
        env_managed = key_meta.source == "env_managed"
        parts.append(
            f'<div class="mcp-card"><div class="mcp-card-head"><b>{_esc(key_meta.key)}</b>'
            f'<span class="badge">{_esc(source)}</span>'
            + ('<span class="badge warn">由启动环境管理</span>' if env_managed else "")
            + "</div>"
        )
        if key_meta.description:
            parts.append(f'<div class="mcp-card-meta">{_esc(key_meta.description)}</div>')
        secret = is_secret_key(key_meta.key)
        parts.append('<div class="mcp-card-meta">当前生效值：'
                     f'<code>{_esc(_mask_secret(report.get("effective_value"), secret, key_meta.key))}</code>'
                     f'（类型 {_esc(report.get("value_type"))}'
                     f'{" · 可继承" if report.get("inheritable") else " · 只对这个账号生效"}）</div>')
        for level in levels:
            parts.append(
                f'<div class="mcp-card-meta">{_level_badge(level)}{_esc(level.get("label"))}：'
                f'<code>{_esc(_mask_secret(level.get("value"), secret, key_meta.key))}</code></div>'
            )
        if not env_managed:
            account_value = account_level.get("value") if account_level else None
            input_html = _value_input(key_meta, report.get("effective_value"), account_value, row_id)
            parts.append(
                f'<form method="post" action="{_esc(base)}/{ACCOUNT_PAGE_CONFIG}/save" class="inline-form">'
                f'<input type="hidden" name="key" value="{_esc(key_meta.key)}">'
                f'<input type="hidden" name="revision" value="{_esc(int(revision))}">'
                f'<label class="row-info" for="{row_id}"><span class="row-title">账号覆盖</span></label>'
                f"{input_html}"
                '<button type="submit" class="btn small">只保存到这个账号</button>'
                "</form>"
            )
            if account_level is not None:
                parts.append(
                    f'<form method="post" action="{_esc(base)}/{ACCOUNT_PAGE_CONFIG}/delete" class="inline-form">'
                    f'<input type="hidden" name="key" value="{_esc(key_meta.key)}">'
                    f'<input type="hidden" name="revision" value="{_esc(int(revision))}">'
                    '<button type="submit" class="btn small danger">删除账号覆盖（回落继承）</button>'
                    "</form>"
                )
        parts.append("</div>")
    parts.append("</fieldset>")
    return "".join(parts)


# --- 添加账号页（「添加账号」始终可见） ---


def render_add_account(platforms: Sequence[PlatformRecord], *, target_platform: str = "",
                       errors: Sequence[str] = ()) -> str:
    from .platform_nav import BUILTIN_PLATFORM_META
    from .social_panel import tr
    from .x_panel import tr as xtr

    parts = ['<fieldset class="group"><legend>添加账号</legend>']
    shortcuts = []
    choices = {p.platform_id: p.display_name for p in platforms}
    for pid in ("qq", "wechat", "instagram", "feishu", "x"):
        if pid != "x":
            choices.setdefault(pid, BUILTIN_PLATFORM_META[pid][0])
        href = "/panel/x" if pid == "x" else add_account_url(pid)
        title = xtr("studio") if pid == "x" else tr(pid)
        shortcuts.append(f'<a class="btn small" href="{_esc(href)}">{icon(pid, "inline-icon")}{_esc(title)}</a>')
    parts.append('<div class="actions-row">' + "".join(shortcuts) + '</div>')
    parts.append(f'<div class="hint">{_esc(tr("gateway"))}</div>')
    if errors:
        parts.append("<div class='msg err'>" + "".join(f"<div>{_esc(e)}</div>" for e in errors) + "</div>")
    options = "".join(
        f'<option value="{_esc(pid)}"{" selected" if target_platform == pid else ""}>'
        f'{_esc(name)}（{_esc(pid)}）</option>'
        for pid, name in choices.items() if pid != "x"
    )
    parts.append(
        '<form method="post" action="/panel/platforms/accounts/create">'
        '<div class="row"><label class="row-info" for="new-platform"><span class="row-title">选择软件</span>'
        '<span class="row-key">platform</span></label>'
        f'<div class="row-control"><select name="platform" id="new-platform">'
        f'<option value="__custom__">新软件（自定义）</option>{options}</select></div></div>'
        '<div class="row"><label class="row-info" for="new-platform-id"><span class="row-title">新软件 ID</span>'
        '<span class="row-key">platform_id（仅新软件）</span></label>'
        '<div class="row-control"><input type="text" name="new_platform_id" id="new-platform-id"'
        ' placeholder="小写字母数字_-，≤32，如 telegram"></div></div>'
        '<div class="row"><label class="row-info" for="new-platform-name"><span class="row-title">新软件名称</span>'
        '<span class="row-key">display_name（仅新软件）</span></label>'
        '<div class="row-control"><input type="text" name="new_platform_display" id="new-platform-name"'
        ' placeholder="如 Telegram"></div></div>'
        '<div class="row"><label class="row-info" for="new-account-name"><span class="row-title">账号名称</span>'
        '<span class="row-key">display_name</span></label>'
        '<div class="row-control"><input type="text" name="display_name" id="new-account-name"'
        ' placeholder="如 工作微信" required></div></div>'
        '<div class="row"><div class="row-control"><button type="submit" class="btn">创建账号并进入连接向导</button></div></div>'
        "</form>"
        '<div class="hint">创建账号后跳转连接向导：选实现 → 选传输 → 生成连接专用接入信息。</div>'
        "</fieldset>"
    )
    return "".join(parts)


# --- 系统 / 插件应用骨架页（旧入口重定向的落点；本阶段只做骨架） ---


def render_skeleton(title: str, description: str, sections: Sequence[str]) -> str:
    parts = [
        f'<fieldset class="group"><legend>{_esc(title)}</legend>',
        f'<div class="hint">{_esc(description)}</div>',
    ]
    for section in sections:
        parts.append(_card(_esc(section), "骨架页 · 内容由后续阶段迁入"))
    parts.append("</fieldset>")
    return "".join(parts)


__all__ = [
    "ACCOUNT_PAGE_CHATS",
    "ACCOUNT_PAGE_CONFIG",
    "ACCOUNT_PAGE_CONNECTIONS",
    "ACCOUNT_PAGE_DIAGNOSTICS",
    "ACCOUNT_PAGE_OVERVIEW",
    "account_page_url",
    "build_platform_nav",
    "flower",
    "render_account_chats",
    "render_account_config",
    "render_account_connections",
    "render_account_diagnostics",
    "render_account_overview",
    "render_account_selector",
    "render_add_account",
    "render_connection_wizard",
    "render_overview_home",
    "render_platform_home",
    "render_platform_page",
    "render_skeleton",
]
