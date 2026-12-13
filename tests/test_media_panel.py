"""Media library panel tests (v4.1).

Covers rendering (library/upload/share forms), empty states, escaping, the
no-JS/no-new-CSS contract, and the twelve-language label for the page.
"""

from __future__ import annotations

import os
import re

from src.services.webui_render import media_panel as panel

ITEMS = [
    {"aid": "a1", "kind": "image", "name": "猫.png", "origin_platform": "qq",
     "origin_account": "qq:1", "private": False},
    {"aid": "a2", "kind": "file", "name": "合同.pdf", "origin_platform": "feishu",
     "origin_account": "qq:1", "private": True},
]

PANEL_CLASSES = {
    "tabs", "tab", "active", "nav-icon", "group", "table-wrap", "hint",
    "badge", "warn", "ok", "err", "empty-state", "empty-icon", "row",
    "row-info", "row-title", "row-key", "row-control", "btn", "danger",
    "mcp-card", "mcp-card-head", "mcp-card-meta",
}


def test_library_lists_assets_with_origin():
    html = panel.render_library(ITEMS)
    assert "猫.png" in html and "qq" in html
    assert "私密" in html and "普通" in html
    assert '<div class="table-wrap"' in html


def test_library_empty_state():
    html = panel.render_library([])
    assert '<div class="empty-state">' in html
    assert "还没有素材" in html


def test_upload_form_is_multipart_and_capped():
    html = panel.render_upload("qq", "acc_12345678")
    assert 'enctype="multipart/form-data"' in html
    assert 'name="file"' in html
    assert "上限 900 KB" in html


def test_share_form_requires_explicit_asset():
    html = panel.render_share_form("qq", "acc_12345678", ITEMS)
    assert 'name="aid"' in html
    assert "猫.png" in html
    assert 'name="private_room"' in html


def test_share_form_empty_without_assets():
    html = panel.render_share_form("qq", "acc_12345678", [])
    assert '<div class="empty-state">' in html


def test_revoke_form_only_when_assets_exist():
    assert panel.render_revoke_form("qq", "acc_1", []) == ""
    assert 'value="revoke"' in panel.render_revoke_form("qq", "acc_1", ITEMS)


def test_page_has_no_script_and_no_inline_style():
    html = panel.render_media("qq", "acc_12345678", items=ITEMS)
    assert "<script" not in html
    assert 'style="' not in html
    assert " on" not in html.replace(" on-line", "")  # 无内联事件属性


def test_page_uses_only_known_classes():
    html = panel.render_media("qq", "acc_12345678", items=ITEMS)
    used = {c for attr in re.findall(r'class="([^"]*)"', html) for c in attr.split()}
    assert not (used - PANEL_CLASSES), sorted(used - PANEL_CLASSES)


def test_names_are_escaped():
    html = panel.render_library([{"aid": "x", "kind": "image",
                                  "name": "<script>alert(1)</script>",
                                  "origin_platform": "qq", "origin_account": "a",
                                  "private": False}])
    assert "<script>alert" not in html
    assert "&lt;script&gt;" in html


def test_not_wired_is_explicit_without_jargon():
    html = panel.render_not_wired()
    assert "还读不到数据" in html
    # 用户不需要知道 main.py 或「装配/注入」这类词
    assert "main.py" not in html
    assert "装配" not in html and "注入" not in html


def test_route_registered():
    src = open(os.path.join("src", "services", "webui_render", "platform_router.py"),
               encoding="utf-8").read()
    assert 'route("GET", f"{account_base}/media", handle_media)' in src
    assert 'route("POST", f"{account_base}/media", handle_media)' in src


def test_page_name_registered_and_labelled_in_twelve_locales():
    from src.services.i18n import build_context
    from src.services.webui_render.platform_nav import ACCOUNT_PAGES

    assert ACCOUNT_PAGES["media"] == "媒体库"
    expected = {
        "zh-CN": "媒体库", "zh-TW": "媒體庫", "en-US": "Media", "ja-JP": "メディア",
        "es-ES": "Medios", "ru-RU": "Медиа", "ko-KR": "미디어", "pt-BR": "Mídia",
        "fr-FR": "Médias", "de-DE": "Medien", "ar": "الوسائط", "th-TH": "สื่อ",
    }
    for locale, word in expected.items():
        assert build_context(locale=locale).tr("nav.account_page.media") == word
