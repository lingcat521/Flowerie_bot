"""Built-in panel icons share a local, theme-aware SVG renderer."""

import pytest

from src.identity.models import PlatformRecord
from src.services.webui_render.config_panel import _mcp_test_status_html
from src.services.webui_render.graphics import icon
from src.services.webui_render.pages import _navigation
from src.services.webui_render.platform_nav import build_platform_nav, render_platform_nav_html
from src.services.webui_render.platform_pages import render_overview_home, render_platform_home
from src.services.webui_render.plugins import render_plugin_tab


@pytest.mark.parametrize("mobile", [False, True])
def test_overview_uses_same_symbol_in_both_shells(mobile):
    nav = render_platform_nav_html(build_platform_nav([], []), mobile=mobile)
    assert icon("overview") in nav and icon("overview") in _navigation("config", mobile=mobile)
    for symbol in ("config", "plugins", "diagnostics", "add", "appearance", "account", "logs"):
        assert icon(symbol) in nav
    assert not any(g in nav for g in "📊📈⚙🧩🔌＋")


@pytest.mark.parametrize(
    "platform,old,symbol",
    [
        ("qq", "🐧", "qq"),
        ("wechat", "💬", "wechat"),
        ("instagram", "📷", "instagram"),
        ("x", "𝕏", "x"),
        ("feishu", "🐦", "feishu"),
        ("telegram", "✈️", "telegram"),
        ("custom", "💫", "plug"),
        ("other", '<img src="custom">', "plug"),
        ("local", "🎮", "gamepad"),
    ],
)
def test_platform_icon_never_rendered_as_raw_text(platform, old, symbol):
    record = PlatformRecord(platform, "测试🌸", old)
    for mobile in (False, True):
        nav = render_platform_nav_html(build_platform_nav([record], []), mobile=mobile)
        assert icon(symbol) in nav and old not in nav and "测试🌸" in nav
    for page in (render_overview_home([record], [], {}, {}, []), render_platform_home(record, [], {}, {})):
        assert icon(symbol, "platform-icon") in page and old not in page and "测试🌸" in page
    assert record.icon == old


def test_plugin_help_and_mcp_status():
    html = render_plugin_tab([])
    assert icon("knowledge", "inline-icon") in html and icon("warning", "inline-icon warning-icon") in html
    assert "⚠" not in html and "📖" not in html
    for ok in (True, False):
        result = _mcp_test_status_html((ok, "<message>"))
        assert 'role="img"' in result and 'stroke="currentColor"' in result
        assert "&lt;message&gt;" in result and "✔" not in result and "✖" not in result
