"""面板静态资产与模板：确保「CSS/模板是真实文件」这条路线不退化。

背景：面板的 CSS 与页面壳从 Python 字符串搬到了真实文件
（static/panel.css、templates/*.html）。这类改动最容易出的问题是
「文件没被打进发布包」或「模板占位符忘了替换」，所以单独用一组测试盯住。
"""
import re

from src.services.webui_render.assets import asset_path, read_asset, template_path
from src.services.webui_render.pages import (
    render_login_page,
    render_panel_page,
    render_register_page,
)
from src.services.webui_render.theme import (
    PANEL_ASSET_VER,
    PANEL_CSS,
    PANEL_CSS_REV,
    panel_asset_body,
)


def test_static_css_exists_and_is_real_file():
    """CSS 必须是磁盘上的真实文件（不是 Python 字符串）。"""
    assert asset_path("panel.css").is_file()
    css = read_asset("panel.css")
    assert len(css) > 8000                      # 面板样式规模
    assert "{{THEME_VARS}}" in css               # 占位符保留在文件里，由 Python 注入主题变量


def test_panel_css_placeholder_is_substituted():
    """PANEL_CSS 里不能残留占位符（否则主题变量整块丢失）。"""
    assert "{{THEME_VARS}}" not in PANEL_CSS
    assert ".theme-default {" in PANEL_CSS        # 主题变量已注入（theme_css_block 输出）
    assert PANEL_CSS_REV and len(PANEL_CSS_REV) == 8


def test_panel_css_has_key_layout_rules():
    """曾经踩过的布局坑，规则必须还在。"""
    for rule in (
        "grid-template-columns:216px minmax(0,1fr)",   # .row 自适应两列
        "table {width:100%",                            # 表格不再塌缩
        "pre,.log-box {white-space:pre-wrap",                    # 示例文本不溢出
        ".nick-grid {",                                 # 群昵称卡片网格
        "w-gid",                                       # 宽度工具类
        "@media (min-width:768px)",                    # 平板断点
    ):
        assert rule in PANEL_CSS, rule


def test_templates_exist():
    for name in ("panel.html", "login.html", "register.html", "register_closed.html"):
        assert template_path(name).is_file(), name


def test_pages_link_stylesheet_and_leave_no_placeholder():
    """页面必须外链 CSS，且占位符全部替换完毕。"""
    pages = {
        "login": render_login_page("用户名或密码错误"),
        "register": render_register_page("ok"),
        "register_closed": render_register_page("", closed=True),
        "panel": render_panel_page(theme_class="theme-dark", bg_rules="body{background:#121417}",
                                   msg_html="", body_html="<p>hi</p>", active_tab="nicknames",
                                   panel_bg_css="rgba(24,27,31,0.9)"),
    }
    for name, html in pages.items():
        assert "/panel/static/panel.css?v=" + PANEL_ASSET_VER in html, name
        assert not re.search(r"\{\{[a-z_]+\}\}", html), name
        assert "<!DOCTYPE html>" in html, name


def test_panel_page_keeps_dynamic_bits():
    """模板化之后，动态内容仍要正确注入。"""
    html = render_panel_page(theme_class="theme-sakura", bg_rules="body{background:#FDEEF3}",
                             msg_html="<div class='msg'>提示</div>", body_html="<p>正文</p>",
                             active_tab="account", panel_bg_css="rgba(255,255,255,0.82)", glass=True)
    assert "theme-sakura" in html and "pglass" in html
    assert 'style="--panel-bg:rgba(255,255,255,0.82)"' in html
    assert "body{background:#FDEEF3}" in html
    assert "<div class='msg'>提示</div>" in html and "<p>正文</p>" in html
    assert "用户状态" in html and 'class="tab active"' in html
    assert "panel-foot" in html


# ---------- 分辨率自适应（PC / 平板 / 手机）----------

def _css_without_conditional_blocks(css: str) -> str:
    """去掉 @media 块后的基础 CSS（用于检查「无条件的固定宽度」）。"""
    out, i = [], 0
    while True:
        match = re.search(r"@(?:media|container)\b", css[i:])
        at = i + match.start() if match else -1
        if at < 0:
            out.append(css[i:])
            break
        out.append(css[i:at])
        brace = css.find("{", at)
        depth, j = 1, brace + 1
        while j < len(css) and depth:
            if css[j] == "{":
                depth += 1
            elif css[j] == "}":
                depth -= 1
            j += 1
        i = j
    return "".join(out)


def test_no_fixed_width_can_overflow_a_phone():
    """无条件的固定宽度不得 ≥320px —— 否则 360px 宽的手机必然横向溢出。"""
    import re
    base = _css_without_conditional_blocks(PANEL_CSS)
    offenders = [(m.group(1), int(m.group(2)))
                 for m in re.finditer(r"(?<![a-z-])(width|min-width)\s*:\s*(\d+)px", base)
                 if int(m.group(2)) >= 320]
    assert offenders == [], offenders


def test_has_all_responsive_breakpoints():
    """四档断点必须齐全：宽屏 PC / 平板横屏 / 平板竖屏 / 手机 / 小屏手机。"""
    for breakpoint in (480, 768, 1024, 1440):
        assert f"min-width:{breakpoint}px" in PANEL_CSS


def test_layout_stacks_on_narrow_screens():
    base = _css_without_conditional_blocks(PANEL_CSS)
    assert ".row {display:grid;grid-template-columns:minmax(0,1fr)" in base
    assert ".form-inline,.rule-add,.nick-add {display:grid;grid-template-columns:minmax(0,1fr)" in base
    assert ".desktop-sidebar {display:none}" in base


def test_templates_declare_viewport():
    """没有 viewport meta，手机上会按 980px 缩放渲染 —— 必查。"""
    for name in ("panel.html", "login.html", "register.html", "register_closed.html"):
        html = template_path(name).read_text(encoding="utf-8")
        assert 'name="viewport"' in html and "width=device-width" in html, name


def test_static_css_route_serves_injected_css():
    """回归：静态路由必须返回**注入主题变量后**的 CSS。

    直接回文件内容会残留 {{THEME_VARS}} 占位符 → .theme-default{--input-bg:...} 整段失效
    → 输入框「透明无边框」、按钮白底白字（导致登录页看不到输入框，线上真实踩过）。
    """
    body = panel_asset_body("panel.css")
    assert body == PANEL_CSS
    assert "{{THEME_VARS}}" not in body
    assert "--input-bg:" in body and "--accent:" in body and ".theme-default" in body
    assert "input[type=text]" in body
    # 不存在的资源要返回 None（路由据此 404），不能抛异常
    assert panel_asset_body("does-not-exist.css") is None


def test_css_url_changes_with_asset_generation():
    """回归：CSS 引用 URL 必须带「资源代际」。

    踩坑：只改服务端生成逻辑（不改 CSS 文件）时内容指纹不变，
    浏览器会一直用缓存里的旧样式，用户怎么刷新都没用（手机上更是没法强刷）。
    所以 URL 必须随「资源代际」变化。
    """
    assert PANEL_ASSET_VER.startswith(PANEL_CSS_REV)
    assert "-" in PANEL_ASSET_VER and len(PANEL_ASSET_VER) > len(PANEL_CSS_REV)
    html = render_login_page()
    assert "?v=" + PANEL_ASSET_VER in html



def test_panel_asset_body_rejects_traversal_names():
    """纵深防御：sink 自身必须拒绝一切非「纯文件名」的输入（Code Scanning path-injection）。

    路由 handler 已经拦了 / \\ .. ，但保证不能只存在于调用方 —— 这里把 sink 层的不变量固定下来。
    """
    assert panel_asset_body("panel.css") is not None
    for bad in ("../secret.css", "a/b.css", "..", "", None, "x.txt", "panel.css/../x"):
        assert panel_asset_body(bad) is None, bad


def test_panel_has_native_navigation_and_landmarks():
    html = render_panel_page(theme_class="theme-default", bg_rules="", msg_html="",
                             body_html="<div>body</div>", active_tab="config")
    assert '<aside class="desktop-sidebar"' in html
    assert '<details class="mobile-navigation">' in html
    assert '<summary>导航 <span>当前：配置</span></summary>' in html
    assert 'href="#main-content"' in html
    assert html.count('id="main-content"') == 1
    assert not re.search(r'<script\b|\son\w+=|javascript:', html, re.I)


def test_both_navigations_list_the_same_pages():
    from src.services.webui_render.pages import _TABS

    html = render_panel_page(theme_class="", bg_rules="", msg_html="",
                             body_html="", active_tab="qzone")
    assert len(_TABS) == 15
    assert ("files", "/panel?tab=files", "文件解析") in _TABS
    for key, url, _ in _TABS:
        variant = ' active' if key == 'qzone' else ''
        assert html.count(f'class="tab{variant}" href="{url}"') == 2
    assert html.count('href="/panel?tab=qzone" aria-current="page"') == 2
    assert html.count('action="/panel/logout"') == 2
    assert html.count('method="post" action="/panel/logout"') == 2
    assert html.count('class="heading-art"') == 1


def test_config_directory_grouped_and_foldable():
    """配置入口（v2.19.x）：常用分类 + 高级配置 + 功能专页，折叠用原生 details。"""
    from src.services.webui_render.config_panel import _render_settings_index

    html = _render_settings_index(["AI", "Bot"], {"AI": "AI / Provider 配置", "Bot": "基础配置"})
    assert 'class="group settings-directory"' in html
    assert '<nav class="cats"' in html
    assert "常用配置" in html
    assert "高级配置" in html
    assert '<details class="cfg-group settings-directory">' in html, "功能专页应可折叠"
    assert 'class="cat"' in html, "分类入口链接"
    assert "AI / Provider 配置" in html and "基础配置" in html


def test_config_category_nav_css_rules():
    """配置入口与折叠分组的样式规则存在（v2.19.x 结构）。"""
    for rule in (".settings-directory", ".cats {", ".cfg-group",
                 ".cfg-caret", ".cfg-summary"):
        assert rule in PANEL_CSS, rule
