"""Serve the built-in panel shell and the three authentication pages."""
from src.services.webui_render.assets import render_template
from src.services.webui_render.graphics import auth_art, flower, heading_art, icon
from src.services.webui_render.i18n_runtime import html_lang_dir, request_tr
from src.services.webui_render.theme import PANEL_ASSET_VER
from src.services.webui_render.util import _esc

# 以下三张表是宿主默认语言（zh-CN）的**回落常量**：L3a 已把可见文案迁到资源键
# （shell.* / nav.* / page.<key>.* / auth.* / status.*，见 docs/3.1/l0-inventory.md
# §18.4 命名约定），渲染时经 ``request_tr`` 按当前请求上下文取译文；未绑定上下文
# （离线脚本、无 i18n 装配的单元测试）时直接使用这里的字面量，输出与迁移前一致。
_NAV_GROUPS = (
    ("run_config", "运行配置", (("config", "配置"),)),
    ("chat_memory", "对话与记忆", (("persona", "人格"), ("knowledge", "群聊知识"),
                                  ("profiles", "群友画像"), ("private", "私聊"))),
    ("qq_community", "QQ 与社群", (("admin", "群管理"), ("nicknames", "群昵称"), ("qzone", "QQ空间"))),
    ("tools_ext", "工具与扩展", (("files", "文件解析"), ("search", "网页搜索"),
                                 ("automation", "自动化"), ("plugins", "插件"))),
    ("panel_diag", "面板与诊断", (("appearance", "外观"), ("logs", "日志"), ("account", "用户状态"))),
)
_TABS = tuple((key, "/panel" if key == "config" else f"/panel?tab={key}", label)
               for _, _, items in _NAV_GROUPS for key, label in items)
_PAGES = {
    "config": ("配置管理", "Configuration", "管理模型、连接及功能参数。"),
    "persona": ("人格管理", "Persona Studio", "编辑人格、提示词与群聊发言规则。"),
    "knowledge": ("群聊知识管理", "Knowledge Library", "按群查阅、搜索和维护梗与黑话。"),
    "profiles": ("群友画像", "Member Atlas", "查看和维护各群成员的画像。"),
    "admin": ("群管理（Bot 管理员）", "Group Guard", "向指定群或成员发起管理操作。"),
    "qzone": ("QQ空间", "Qzone Gallery", "发表说说并查看本机发布历史。"),
    "private": ("私聊", "Private Conversations", "管理私聊允许名单与用户记忆。"),
    "nicknames": ("群特色昵称", "Nameplate Workshop", "按群与人格设置机器人的称呼。"),
    "plugins": ("插件管理", "Extension Bay", "安装、配置和管理插件与扩展权限。"),
    "files": ("文件解析", "File Parsing", "控制群文件处理，或上传文件预览提取结果。"),
    "search": ("网页搜索", "Search Observatory", "配置搜索服务并测试可用性。"),
    "automation": ("自动化", "Automation Flow", "配置 AI 自动化能力及其执行条件。"),
    "appearance": ("外观美化", "Appearance Lab", "选择主题，调整背景与面板材质。"),
    "logs": ("日志", "Event Stream", "查阅页面加载时的运行日志。"),
    "account": ("用户状态", "Account Identity", "管理管理员账号并查看加载时的服务状态。"),
}


def _nav_group_label(group_key: str, fallback: str) -> str:
    return request_tr(f"nav.group.{group_key}", fallback)


def _nav_tab_label(tab_key: str, fallback: str) -> str:
    return request_tr(f"nav.tab.{tab_key}", fallback)


def _navigation(active, *, mobile=False):
    links = {}
    for key, url, label in _TABS:
        selected = ' aria-current="page"' if key == active else ""
        css_class = "tab active" if key == active else "tab"
        links[key] = f'<a class="{css_class}" href="{url}"{selected}>{icon(key)}<span>{_nav_tab_label(key, label)}</span></a>'
    groups = [f'<div class="nav-group"><a class="tab" href="/panel/overview">{icon("overview")}<span>{request_tr("nav.overview_link", "总览与账号")}</span></a></div>']
    groups.append(f'<div class="nav-group"><a class="tab" href="/panel/workflows">{icon("diagnostics")}<span>{request_tr("desk.title", "业务工作台")}</span></a></div>')
    for group_key, label, items in _NAV_GROUPS:
        entries = "<ul>" + "".join(f"<li>{links[key]}</li>" for key, _ in items) + "</ul>"
        if mobile:
            if len(items) == 1:
                groups.append(links[items[0][0]])
                continue
            opened = " open" if any(key == active for key, _ in items) else ""
            groups.append(
                f'<details class="nav-section" name="panel-nav-group"{opened}>'
                f'<summary>{_nav_group_label(group_key, label)}</summary>{entries}</details>'
            )
        else:
            groups.append(f'<div class="nav-group"><p class="nav-label">{_nav_group_label(group_key, label)}</p>{entries}</div>')
    return (
        f'<nav class="tabs" aria-label="{request_tr("nav.aria", "管理导航")}">{"".join(groups)}</nav>'
        f'<form method="post" action="/panel/logout" class="nav-logout"><button type="submit" class="tab danger">{icon("logout")}{request_tr("nav.logout", "退出")}</button></form>'
    )


def render_message(msg, ok):
    """消息条：``role=status/alert`` + 图标 + 转义后的 msg 文本（msg 来自处理器，属动态内容）。"""
    if not msg:
        return ""
    if ok:
        cls, role, symbol = "ok", "status", "ok"
        label = request_tr("shell.message.ok", "成功")
    else:
        cls, role, symbol = "err", "alert", "error"
        label = request_tr("shell.message.err", "错误")
    return f'<div class="msg {cls}" role="{role}">{icon(symbol, "message-icon", label=label)}<span>{_esc(msg)}</span></div>'


# 三个认证页的可见文案：键 →（占位名，回落字面量）；壳层品牌/口号跨页共用。
_AUTH_STRINGS = {
    "login": (
        ("auth_title", "auth.login.title", "登录 · 花璃"),
        ("auth_heading", "auth.login.heading", "登录管理后台"),
        ("auth_sub", "auth.login.sub", "使用管理员账号登录花璃。"),
        ("auth_username", "auth.field.username", "用户名"),
        ("auth_password", "auth.field.password", "密码"),
        ("auth_submit", "auth.login.submit", "登录"),
        ("auth_register_link", "auth.login.register_link", "注册管理员账号"),
    ),
    "register": (
        ("auth_title", "auth.register.title", "注册 · 花璃"),
        ("auth_heading", "auth.register.heading", "创建管理员账号"),
        ("auth_sub", "auth.register.sub", "注册仅在首次初始化时开放。创建账号后，公开注册将关闭。"),
        ("auth_username", "auth.register.username_label", "新用户名（3~32 字符）"),
        ("auth_password", "auth.register.password_label", "新密码（至少 6 位）"),
        ("auth_submit", "auth.register.submit", "注册首个管理员"),
        ("auth_back_link", "auth.login.back_link", "返回登录"),
    ),
    "register_closed": (
        ("auth_title", "auth.closed.title", "注册已关闭 · 花璃"),
        ("auth_heading", "auth.closed.heading", "注册已关闭"),
        ("auth_sub", "auth.closed.sub", "系统已完成管理员账号初始化，公开注册已永久关闭。"),
        ("auth_hint", "auth.closed.hint", "如需修改账号，请登录后打开「用户状态」。"),
        ("auth_back_link", "auth.login.back_link", "返回登录"),
    ),
}


def _auth_page(page, msg, ok):
    lang, direction = html_lang_dir()
    strings = {name: request_tr(key, fallback)
               for name, key, fallback in _AUTH_STRINGS[page]}
    return render_template(
        f"{page}.html", css_rev=PANEL_ASSET_VER, brand=flower(), html_lang=lang, html_dir=direction,
        decoration=auth_art(page), lock=icon("lock", "auth-lock"), msg_html=render_message(msg, ok),
        shell_brand_name=request_tr("shell.brand.name", "花璃"),
        shell_brand_roman=request_tr("shell.brand.roman", "FLOWERIE"),
        auth_tagline=request_tr("auth.tagline", "让每一次连接，都井然有序。"),
        **strings,
    )


def render_login_page(msg: str = "") -> str:
    return _auth_page("login", msg, False)


def render_register_page(msg: str = "", ok: bool = True, closed: bool = False) -> str:
    return _auth_page("register_closed" if closed else "register", msg, ok)


def render_panel_page(*, theme_class: str, bg_rules: str, msg_html: str,
                      body_html: str, active_tab: str, panel_bg_css: str = "", glass: bool = False) -> str:
    tab = active_tab if active_tab in _PAGES else "config"
    title, eyebrow, description = _PAGES[tab]
    inline_style = f' style="--panel-bg:{panel_bg_css}"' if panel_bg_css else ""
    lang, direction = html_lang_dir()
    nav_current = next(label for key, _, label in _TABS if key == tab)
    return render_template(
        "panel.html", css_rev=PANEL_ASSET_VER, bg_rules=bg_rules or "",
        body_class=theme_class + (" pglass" if glass else ""), inline_style=inline_style,
        brand=flower(), html_lang=lang, html_dir=direction,
        navigation=_navigation(tab), mobile_navigation=_navigation(tab, mobile=True),
        nav_current=_nav_tab_label(tab, nav_current),
        page_title=request_tr(f"page.{tab}.title", title),
        page_eyebrow=request_tr(f"page.{tab}.eyebrow", eyebrow),
        page_description=request_tr(f"page.{tab}.description", description),
        page_art=heading_art(tab), page_icon=icon(tab, "heading-icon"),
        page_key=tab, msg_html=msg_html, body_html=body_html,
        shell_brand_name=request_tr("shell.brand.name", "花璃"),
        shell_brand_roman=request_tr("shell.brand.roman", "FLOWERIE"),
        shell_sidebar_aria=request_tr("shell.sidebar.aria", "侧栏"),
        shell_skip_to_content=request_tr("shell.skip_to_content", "跳到正文"),
        shell_mobile_nav_label=request_tr("shell.mobile_nav.label", "导航"),
        shell_mobile_nav_current=request_tr("shell.mobile_nav.current", "当前：" + nav_current, nav_current=nav_current),
        shell_footer=request_tr("shell.footer", f"花璃 · 管理后台 · 面板样式 #{PANEL_ASSET_VER}", css_rev=PANEL_ASSET_VER),
    )
