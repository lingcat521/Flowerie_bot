"""WebUI 按软件重排的导航骨架（3.0 阶段四，纯新增模块）。

契约源：docs/3.0/design.md §7（文件布局：``src/services/webui_render/platform_nav.py``）
与 3.0.0.txt §4（整个 WebUI 按软件重排：一级入口、路由、旧入口归属表）。[DOC]

本模块只产出导航数据结构与**零 JS** 的服务端 HTML 片段，复用 panel.css 既有类
（``.tabs`` / ``.tab`` / ``.tab.active`` / ``.nav-group`` / ``.nav-label`` /
``.nav-section`` / ``.badge`` 等），不引入新 CSS 文件。既有面板（pages.py 等）的
迁移由阶段四统一进行，本模块不改动任何既有面板文件。

路由约定（3.0.0.txt §4）：
- 软件一级入口：``/panel/overview``、``/panel/platforms/{platform}``、
  ``/panel/apps``、``/panel/system``
- 账号工作区：``/panel/platforms/{platform}/accounts/{account}``，页面后缀见 ``ACCOUNT_PAGES``
- 旧书签重定向：``LEGACY_ROUTE_MAP`` + ``resolve_legacy_route``
"""
from __future__ import annotations

import html as _html
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from urllib.parse import parse_qs, quote, urlsplit

from src.identity.models import AccountRecord, PlatformRecord
from src.services.webui_render.graphics import icon as svg_icon
from src.services.webui_render.graphics import platform_symbol
from src.services.webui_render.i18n_runtime import request_tr

# --- 路由常量（3.0.0.txt §4「建议路由使用 /panel/platforms/{platform}/accounts/{account}/…」）---

PANEL_PREFIX = "/panel"
PLATFORM_URL_PREFIX = f"{PANEL_PREFIX}/platforms"
OVERVIEW_URL = f"{PANEL_PREFIX}/overview"
APPS_URL = f"{PANEL_PREFIX}/apps"
SYSTEM_URL = f"{PANEL_PREFIX}/system"
ADD_ACCOUNT_URL = f"{PLATFORM_URL_PREFIX}/new"  # 「添加账号」入口，恒在导航中
ACCOUNT_URL_PREFIX = "accounts"

# 内置软件固定顺序（3.0.0.txt §4 一级入口表：总览/QQ/微信/Instagram/飞书/X/其他软件/插件应用/系统）
BUILTIN_PLATFORM_ORDER = ("qq", "wechat", "instagram", "feishu", "x")
BUILTIN_PLATFORM_META = {
    "qq": ("QQ", "🐧"),
    "wechat": ("微信", "💬"),
    "instagram": ("Instagram", "📷"),
    "feishu": ("飞书", "🐦"),
    "x": ("X / Twitter", "𝕏"),
}
CUSTOM_PLATFORM_ICON = "🔌"  # 自定义软件无图标时的兜底

# 导航分组语义标记：render 按此分节，build 按此排序
SECTION_OVERVIEW = "overview"
SECTION_PLATFORM = "platform"
SECTION_OTHER = "other"
SECTION_APPS = "apps"
SECTION_SYSTEM = "system"

# 账号工作区页面名常量表（3.0.0.txt §4 各软件页面：收件箱/群管理/连接/诊断/应用 等）。
# 中文页名是宿主默认语言（zh-CN）的回落常量；可见文案键为
# ``nav.account_page.<page>``，渲染方经 ``account_page_label`` 取译文（L3b 的
# platform_pages 正文页消费；本模块的 URL 契约不依赖译文）。
ACCOUNT_PAGES = {
    "inbox": "收件箱",
    "chats": "会话",
    "private": "私聊",
    "admin": "群管理",
    "qzone": "QQ空间",
    "nicknames": "群昵称",
    "persona": "人格",
    "knowledge": "知识",
    "profiles": "成员画像",
    "rules": "回复规则",
    "connection": "连接",
    "diagnosis": "诊断",
    "apps": "应用",
    "mentions": "提及",
    "drafts": "草稿与已发",
    "dm": "私信",
    "usage": "API 使用量",
    # 账号工作区落地页（3.0.0.txt §4：platform_pages 已实现的 overview/connections/
    # diagnostics/config；登记后 account_workspace_url 的页名校验对它们放行）
    "overview": "总览",
    "connections": "连接",
    "diagnostics": "诊断",
    "config": "配置",
    "insight": "洞察",
    "media": "媒体库",
}

# 旧入口 → 新归属（3.0.0.txt §4「现有功能的去向」表）。
# 配置/文件解析/搜索/自动化→系统；人格→系统（通用人格模板），其账号级绑定归账号工作区；
# 群知识/成员画像/私聊→账号会话（旧数据全部来自 QQ，先定位到 QQ 账号选择器）；
# 群管理/群昵称/QQ空间→QQ 账号；插件→插件应用；外观/日志/用户状态→系统。
_QQ_ACCOUNT_SELECTOR = f"{PLATFORM_URL_PREFIX}/qq/accounts"

LEGACY_ROUTE_MAP = {
    "config": f"{SYSTEM_URL}/config",
    "files": f"{SYSTEM_URL}/files",
    "search": f"{SYSTEM_URL}/search",
    "automation": f"{SYSTEM_URL}/automation",
    "persona": f"{SYSTEM_URL}/persona",
    "knowledge": f"{_QQ_ACCOUNT_SELECTOR}?page=knowledge",
    "profiles": f"{_QQ_ACCOUNT_SELECTOR}?page=profiles",
    "private": f"{_QQ_ACCOUNT_SELECTOR}?page=private",
    "admin": f"{_QQ_ACCOUNT_SELECTOR}?page=admin",
    "nicknames": f"{_QQ_ACCOUNT_SELECTOR}?page=nicknames",
    "qzone": f"{_QQ_ACCOUNT_SELECTOR}?page=qzone",
    "plugins": APPS_URL,
    "appearance": f"{SYSTEM_URL}/appearance",
    "logs": f"{SYSTEM_URL}/logs",
    "account": f"{SYSTEM_URL}/users",
}


def _esc(value) -> str:
    return _html.escape("" if value is None else str(value))


def account_page_label(page: str) -> str:
    """账号工作区页名（可见文案）：有请求上下文时取 ``nav.account_page.<page>`` 译文，
    否则回落 ``ACCOUNT_PAGES`` 内的宿主默认字面量；未知页名回落页名本身。"""
    return request_tr(f"nav.account_page.{page}", ACCOUNT_PAGES.get(page, page))


# 软件导航里的合成入口（总览/插件应用/系统）与「面板与诊断」固定项：展示名是
# 宿主可翻译文案（用户内容/平台品牌名除外），按 platform_id 映射到资源键。
_SYNTHETIC_LABEL_KEYS = {
    "overview": "nav.platform.overview",
    "apps": "nav.platform.apps",
    "system": "nav.platform.system",
    "appearance": "nav.platform.item.appearance",
    "logs": "nav.platform.item.logs",
    "account": "nav.platform.item.account",
}


def _item_label(item: "PlatformNavItem") -> str:
    """导航项展示名：合成入口走资源键；软件/账号展示名是用户内容或平台品牌名，不翻译。"""
    key = _SYNTHETIC_LABEL_KEYS.get(item.platform_id)
    if key is None:
        return item.display_name
    return request_tr(key, item.display_name)


# --- 导航数据结构 ---


@dataclass
class AccountNavItem:
    """账号导航项：软件下的一个账号（账号工作区入口）。"""

    account_id: str  # 稳定本地 ID（acc_*），全库唯一
    platform_id: str
    account_display: str  # "工作微信"
    status: str = "offline"  # online/offline/connecting/degraded/unclaimed/disabled，由调用方注入
    pending_count: int = 0  # 待处理事件/问题计数钩子，由调用方注入
    url: str = ""
    active: bool = False  # 当前账号高亮


@dataclass
class PlatformNavItem:
    """软件导航项：一级入口（内置软件、自定义软件或合成入口）。"""

    platform_id: str  # "qq" | "wechat" | ... | "overview"/"apps"/"system" 合成入口
    display_name: str
    icon: str = ""
    url: str = ""
    active: bool = False  # 当前平台（或其下账号）高亮
    section: str = SECTION_PLATFORM  # overview | platform | other | apps | system
    status: str = "offline"  # 由下属账号状态聚合
    pending_count: int = 0  # 下属账号 pending_count 之和
    accounts: list[AccountNavItem] = field(default_factory=list)


# --- URL 生成 ---


def account_workspace_url(platform_id: str, account_id: str, page: str = "") -> str:
    """生成账号工作区 URL：``/panel/platforms/{platform}/accounts/{account}[/{page}]``。

    ``page`` 必须是 ``ACCOUNT_PAGES`` 中的合法页面名（3.0.0.txt §4 示例
    ``/panel/platforms/feishu/accounts/work/inbox``）。[DOC]
    """
    if page and page not in ACCOUNT_PAGES:
        raise ValueError(f"未知账号工作区页面 {page!r}，合法值见 ACCOUNT_PAGES")
    url = (
        f"{PLATFORM_URL_PREFIX}/{quote(platform_id, safe='')}"
        f"/{ACCOUNT_URL_PREFIX}/{quote(account_id, safe='')}"
    )
    return f"{url}/{quote(page, safe='')}" if page else url


def platform_home_url(platform_id: str) -> str:
    """软件一级入口 URL：``/panel/platforms/{platform}``。"""
    return f"{PLATFORM_URL_PREFIX}/{quote(platform_id, safe='')}"


def add_account_url(platform_id: str = "") -> str:
    """「添加账号」入口 URL：指定软件时落在该软件下，否则是全局入口。"""
    if not platform_id:
        return ADD_ACCOUNT_URL
    return f"{platform_home_url(platform_id)}/{ACCOUNT_URL_PREFIX}/new"


# --- 导航构建 ---


def _account_status(record: AccountRecord, status_map: Mapping[str, str]) -> str:
    injected = status_map.get(record.account_id)
    if injected:
        return injected
    # 未注入时回落到记录状态：unclaimed/disabled 有界面含义，其余按离线显示
    return record.status if record.status in ("unclaimed", "disabled") else "offline"


def _rollup_status(account_items: list[AccountNavItem]) -> str:
    for status in ("online", "degraded", "connecting", "unclaimed"):
        if any(a.status == status for a in account_items):
            return status
    return "offline"


def _account_item(record: AccountRecord, status_map: Mapping[str, str],
                  pending_map: Mapping[str, int], current_account: str) -> AccountNavItem:
    return AccountNavItem(
        account_id=record.account_id,
        platform_id=record.platform_id,
        account_display=record.display_name,
        status=_account_status(record, status_map),
        pending_count=int(pending_map.get(record.account_id, 0) or 0),
        url=account_workspace_url(record.platform_id, record.account_id),
        active=current_account == record.account_id,
    )


def _platform_item(record: PlatformRecord, account_records: Sequence[AccountRecord],
                   status_map: Mapping[str, str], pending_map: Mapping[str, int],
                   current_platform: str, current_account: str, section: str) -> PlatformNavItem:
    default_name, default_icon = BUILTIN_PLATFORM_META.get(record.platform_id, ("", CUSTOM_PLATFORM_ICON))
    account_items = [
        _account_item(a, status_map, pending_map, current_account) for a in account_records
    ]
    active = current_platform == record.platform_id or any(a.active for a in account_items)
    return PlatformNavItem(
        platform_id=record.platform_id,
        display_name=record.display_name or default_name or record.platform_id,
        icon=record.icon or default_icon,
        url=platform_home_url(record.platform_id),
        active=active,
        section=section,
        status=_rollup_status(account_items),
        pending_count=sum(a.pending_count for a in account_items),
        accounts=account_items,
    )


def _synthetic_item(platform_id: str, display_name: str, icon: str, url: str,
                    section: str, current_platform: str) -> PlatformNavItem:
    return PlatformNavItem(
        platform_id=platform_id, display_name=display_name, icon=icon, url=url,
        active=current_platform == platform_id, section=section,
    )


def build_platform_nav(
    platforms: Sequence[PlatformRecord],
    accounts: Sequence[AccountRecord],
    *,
    status_map: Mapping[str, str] | None = None,
    pending_map: Mapping[str, int] | None = None,
    current_platform: str = "",
    current_account: str = "",
) -> list[PlatformNavItem]:
    """按 3.0.0.txt §4 构建软件一级导航：总览 → 内置软件 → 自定义软件 → 插件应用 → 系统。

    - 内置软件按固定顺序（QQ/微信/Instagram/飞书/X）出现，仅列出已添加（传入）的软件；
    - 自定义软件自动入列，归入「其他软件」分组（section=other），按展示名排序；
    - 「添加账号」入口由渲染层恒定输出（``add_account_url``）；
    - 当前平台/账号高亮（active=True）；status_map/pending_map 由调用方按 account_id 注入。
    """
    status_map = dict(status_map or {})
    pending_map = dict(pending_map or {})
    accounts_by_platform: dict[str, list[AccountRecord]] = {}
    for record in accounts:
        accounts_by_platform.setdefault(record.platform_id, []).append(record)

    items: list[PlatformNavItem] = [
        _synthetic_item("overview", "总览", "overview", OVERVIEW_URL, SECTION_OVERVIEW, current_platform)
    ]

    known = {p.platform_id: p for p in platforms}
    for platform_id in BUILTIN_PLATFORM_ORDER:
        record = known.get(platform_id)
        if record is not None:
            items.append(_platform_item(
                record, accounts_by_platform.get(platform_id, []),
                status_map, pending_map, current_platform, current_account, SECTION_PLATFORM,
            ))

    custom_records = sorted(
        (p for p in platforms if p.platform_id not in BUILTIN_PLATFORM_ORDER),
        key=lambda p: (p.display_name, p.platform_id),
    )
    for record in custom_records:
        items.append(_platform_item(
            record, accounts_by_platform.get(record.platform_id, []),
            status_map, pending_map, current_platform, current_account, SECTION_OTHER,
        ))

    items.append(_synthetic_item("apps", "插件应用", "plugins", APPS_URL, SECTION_APPS, current_platform))
    items.append(_synthetic_item("system", "系统", "config", SYSTEM_URL, SECTION_SYSTEM, current_platform))
    return items


# --- 零 JS 服务端渲染（复用 panel.css 既有类） ---


_STATUS_BADGE = {
    # status → (CSS 类, 宿主默认回落文案)；可见文案键 status.<state>（跨页复用状态词）
    "online": ("ok", "在线"),
    "connecting": ("warn", "连接中"),
    "degraded": ("warn", "降级"),
    "unclaimed": ("err", "待认领"),
}

_PENDING_TITLE = "待处理事件/问题"


def _status_badge(status: str) -> str:
    entry = _STATUS_BADGE.get(status)
    if entry is None:
        return ""  # offline/disabled 不出角标，减少视觉噪音
    css, fallback = entry
    label = request_tr(f"status.{status}", fallback)
    return f'<span class="badge {css}">{label}</span>'


def _status_badge_excluding(status: str, excluded: str) -> str:
    return "" if status == excluded else _status_badge(status)


def _pending_badge(count: int) -> str:
    if count <= 0:
        return ""
    title = request_tr("nav.platform.pending_title", _PENDING_TITLE)
    return f'<span class="badge warn" title="{_esc(title)}">{count}</span>'


def _tab_link(url: str, text: str, badge_html: str = "", *, active: bool = False, icon: str = "") -> str:
    css_class = "tab active" if active else "tab"
    current = ' aria-current="page"' if active else ""
    return (
        f'<a class="{css_class}" href="{_esc(url)}"{current}>'
        f"{svg_icon(platform_symbol('', icon)) if icon else ''}<span>{_esc(text)}</span>{badge_html}</a>"
    )


def _render_platform(item: PlatformNavItem, *, mobile: bool = True) -> str:
    """手机端使用折叠组；桌面端使用软件链接与当前账号列表。"""
    opened = " open" if item.active else ""
    online_count = sum(1 for a in item.accounts if a.status == "online")
    if online_count:
        # 有在线账号时用计数角标代替聚合「在线」角标，避免重复
        count_label = request_tr("nav.platform.online_count", f"{online_count} 在线", n=online_count)
        summary_badge = f'<span class="badge ok">{count_label}</span>' + _status_badge_excluding(item.status, "online")
    else:
        summary_badge = _status_badge(item.status)
    any_account_active = any(a.active for a in item.accounts)
    add_account = request_tr("nav.platform.add_account", "添加账号")
    symbol = platform_symbol(item.platform_id, item.icon)
    rows = [
        f'<details class="nav-section platform-section" name="platform-nav-group"{opened}>',
        f"<summary>{svg_icon(symbol)}<span>{_esc(_item_label(item))}</span>"
        f"{summary_badge}{_pending_badge(item.pending_count)}</summary>",
        "<ul>",
        f'<li>{_tab_link(item.url, request_tr("nav.platform.account_and_connections", "账号与连接"), "", active=item.active and not any_account_active)}</li>',
    ]
    for account in item.accounts:
        badge = _status_badge(account.status) + _pending_badge(account.pending_count)
        rows.append(f"<li>{_tab_link(account.url, account.account_display, badge, active=account.active)}</li>")
    rows.append(f'<li>{_tab_link(add_account_url(item.platform_id), add_account, "", icon="add")}</li>')
    rows.append("</ul></details>")
    if not mobile:
        heading = _tab_link(item.url, _item_label(item), summary_badge + _pending_badge(item.pending_count),
                            active=item.active and not any_account_active, icon=symbol)
        accounts = "".join(
            f'<li>{_tab_link(a.url, a.account_display, _status_badge(a.status) + _pending_badge(a.pending_count), active=a.active)}</li>'
            for a in item.accounts
        ) if item.active else ""
        account_aria = request_tr("nav.platform.account_list_aria", "{display_name}账号",
                                  display_name=item.display_name)
        return heading + (f'<ul class="account-nav" aria-label="{_esc(account_aria)}">{accounts}</ul>' if accounts else "")
    return "".join(rows)


def _render_platform_group(label: str, items: Sequence[PlatformNavItem], *,
                           empty_hint: str = "", with_add_account: bool = False, mobile: bool = False) -> str:
    """软件分组：每个软件渲染为可折叠 ``<details>``（手机端折叠，零 JS）。``label`` 为已翻译的分组名。"""
    links = "".join(f"<li>{_render_platform(item, mobile=mobile)}</li>" for item in items)
    if not links and empty_hint:
        links = f'<li><p class="hint">{_esc(empty_hint)}</p></li>'
    if with_add_account:
        links += f'<li>{_tab_link(ADD_ACCOUNT_URL, request_tr("nav.platform.add_account", "添加账号"), "", icon="add")}</li>'
    if not links:
        return ""  # 空分组（如没有内置软件）不输出，避免噪音
    if mobile:
        opened = " open" if any(item.active for item in items) else ""
        return (f'<details class="nav-section" name="panel-nav-group"{opened}>'
                f'<summary>{_esc(label)}</summary><ul>{links}</ul></details>')
    return f'<div class="nav-group"><p class="nav-label">{_esc(label)}</p><ul>{links}</ul></div>'


def _render_link_group(label: str, items: Sequence[PlatformNavItem], *, with_add_account: bool = False,
                       mobile: bool = False) -> str:
    """合成入口（总览/插件应用/系统等一级页面）渲染为普通链接。``label`` 为已翻译的分组名。"""
    links = "".join(
        "<li>"
        + _tab_link(
            item.url, _item_label(item), _pending_badge(item.pending_count),
            active=item.active, icon=item.icon,
        )
        + "</li>"
        for item in items
    )
    if with_add_account:
        links += f'<li>{_tab_link(ADD_ACCOUNT_URL, request_tr("nav.platform.add_account", "添加账号"), "", icon="add")}</li>'
    if not links:
        return ""
    if mobile:
        opened = " open" if any(item.active for item in items) else ""
        return (f'<details class="nav-section" name="panel-nav-group"{opened}>'
                f'<summary>{_esc(label)}</summary><ul>{links}</ul></details>')
    return f'<div class="nav-group"><p class="nav-label">{_esc(label)}</p><ul>{links}</ul></div>'


def render_platform_nav_html(nav: Sequence[PlatformNavItem], *, theme: str = "default", mobile: bool = False, desk_active: bool = False) -> str:
    """把 ``build_platform_nav`` 的结果渲染为零 JS 的服务端 HTML 片段。

    输出结构：``<nav class="tabs">`` 内按「总览 / 软件 / 其他软件 / 插件与系统」分节，
    桌面按软件分组，手机端使用 ``details`` 折叠菜单与账号子级。
    全部类名复用 panel.css（.tabs/.tab/.nav-group/.nav-label/.nav-section/.badge/.hint），
    不写新 CSS 文件；``theme`` 仅作为 ``data-theme`` 钩子供后续主题级联。
    """
    by_section: dict[str, list[PlatformNavItem]] = {}
    for item in nav:
        by_section.setdefault(item.section, []).append(item)
    parts = [
        f'<nav class="tabs platform-nav" data-theme="{_esc(theme)}" aria-label="{request_tr("nav.platform.aria", "软件与账号导航")}">',
        _render_link_group(request_tr("nav.platform.section.workspace", "工作台"), by_section.get(SECTION_OVERVIEW, []), with_add_account=True, mobile=mobile),
        _render_platform_group(request_tr("nav.platform.section.platforms", "软件与账号"), by_section.get(SECTION_PLATFORM, []), mobile=mobile),
        _render_platform_group(
            request_tr("nav.platform.section.other", "其他软件"), by_section.get(SECTION_OTHER, []),
            empty_hint=request_tr("nav.platform.section.other_empty", "尚未添加其他软件"), mobile=mobile,
        ),
        _render_link_group(request_tr("nav.platform.section.tools", "工具与扩展"), by_section.get(SECTION_APPS, []) + by_section.get(SECTION_SYSTEM, []), mobile=mobile),
        _render_link_group(request_tr("nav.platform.section.panel_diag", "面板与诊断"), [
            PlatformNavItem("x-studio", request_tr("xdesk.studio", "X 创作工作台"), "x", "/panel/x"),
            PlatformNavItem("workflows", request_tr("desk.title", "业务工作台"), "diagnostics", "/panel/workflows", active=desk_active),
            PlatformNavItem("appearance", request_tr("nav.platform.item.appearance", "外观"), "appearance", "/panel?tab=appearance"),
            PlatformNavItem("logs", request_tr("nav.platform.item.logs", "日志"), "logs", "/panel?tab=logs"),
            PlatformNavItem("account", request_tr("nav.platform.item.account", "用户状态"), "account", "/panel?tab=account"),
        ], mobile=mobile),
        "</nav>",
    ]
    return "".join(parts)


# --- 旧书签重定向 ---


def resolve_legacy_route(old_path: str) -> str:
    """把 2.x 旧入口（tab key 或 ``/panel?tab=xxx``）解析到 3.0 新路由。

    匹配 ``LEGACY_ROUTE_MAP`` 的旧入口返回新归属；未知路径回落到面板首页 ``/panel``。
    """
    key = old_path.strip() if isinstance(old_path, str) else ""
    if key in LEGACY_ROUTE_MAP:
        return LEGACY_ROUTE_MAP[key]
    try:
        parts = urlsplit(key)
    except ValueError:
        return PANEL_PREFIX
    if parts.path.rstrip("/") == "/panel" and parts.query:
        tab = parse_qs(parts.query).get("tab", [""])[0]
        if tab and tab in LEGACY_ROUTE_MAP:
            return LEGACY_ROUTE_MAP[tab]
    return PANEL_PREFIX
