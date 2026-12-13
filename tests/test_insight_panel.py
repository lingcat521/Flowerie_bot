"""洞察面板渲染与路由接线单测（v4.1 WebUI）。

覆盖：
1. 渲染三块内容：记忆表格、决策轨迹、表情统计；
2. 空态文案存在且不是占位页（有解释、有下一步）；
3. 未装配时返回明确的装配提示，不伪造数据；
4. 试算表单回显三阶段判定；
5. HTML 转义：消息里的尖括号不会注入；
6. 路由已注册 GET/POST；
7. i18n：四种语言都有 account_page.insight 文案。
"""

from __future__ import annotations

import os

import pytest

from src.services.webui_render import insight_panel as panel


def test_memory_table_renders_scores():
    class Fact:
        ref = "u1"
        text = "喜欢茉莉茶"
        written = 0.0
        accessed = 0.0
        count = 0
        protected = False
        summary = "喜欢茉莉茶"

    html = panel.render_memory([Fact()], now=30 * 86400)
    assert "喜欢茉莉茶" in html
    assert "记得很清楚" in html or "还记得" in html   # 数值换成文字，人能看懂
    assert "半衰期" not in html       # 内部公式不上页面
    assert "<script" not in html


def test_memory_empty_state_explains_next_step():
    html = panel.render_memory([], now=0)
    assert "还没记住什么" in html
    assert "占位" not in html and "样本" not in html


def test_replies_renders_trace_badges():
    traces = [{
        "room": "r", "text": "在吗", "action": "reply", "reason": "summoned",
        "trace": [{"stage": "gate", "action": "reply", "reason": "summoned", "score": 1.0}],
        "created": 0.0,
    }]
    html = panel.render_replies(traces)
    assert "要不要回：在叫它" in html
    assert "要不要回" in html   # 三阶段：要不要回 → 怎么回 → 说多少


def test_stickers_table_shows_acceptance_and_confidence():
    rows = [{
        "name": "cat.png", "sent": 6, "replied": 3, "reacted": 1, "ignored": 2,
        "negative": 0, "weight": 0.61, "acceptance": 0.667, "sample_ok": True,
    }]
    html = panel.render_stickers(rows)
    assert "cat.png" in html
    assert "67%" in html
    assert "数据够不够" in html


def test_stickers_small_sample_is_flagged():
    rows = [{
        "name": "x.png", "sent": 1, "replied": 0, "reacted": 0, "ignored": 1,
        "negative": 0, "weight": 0.0, "acceptance": 0.0, "sample_ok": False,
    }]
    assert "还用得少" in panel.render_stickers(rows)


def test_dry_run_echoes_verdict():
    result = {
        "action": "silent", "reason": "burst_cooldown",
        "trace": [{"stage": "gate", "action": "silent", "reason": "burst_cooldown", "score": 0.0}],
    }
    html = panel.render_dry_run("qq", "acc_12345678", "继续", result)
    assert "不会回" in html
    assert "刚回过，隔一会儿" in html


def test_escaping_prevents_html_injection():
    result = {"action": "reply", "reason": "ok",
              "trace": [{"stage": "gate", "action": "reply", "reason": "<script>", "score": 1}]}
    html = panel.render_dry_run("qq", "acc_12345678", "<img src=x onerror=alert(1)>", result)
    assert "<img" not in html
    assert "&lt;img" in html


def test_not_wired_is_explicit_not_a_placeholder():
    html = panel.render_not_wired()
    assert "还读不到数据" in html
    assert "装配" not in html and "注入" not in html


def test_insight_page_lists_all_sections():
    html = panel.render_insight("qq", "acc_12345678", section="memory", facts=[])
    for label in ("记得的事", "回不回", "表情", "谁和谁熟", "常来的人", "聊什么"):
        assert label in html


def test_route_registered_for_get_and_post():
    src = open(os.path.join("src", "services", "webui_render", "platform_router.py"),
               encoding="utf-8").read()
    assert 'route("GET", f"{account_base}/insight", handle_insight)' in src
    assert 'route("POST", f"{account_base}/insight", handle_insight)' in src


def test_page_name_is_registered_in_account_pages():
    from src.services.webui_render.platform_nav import ACCOUNT_PAGES

    assert ACCOUNT_PAGES["insight"] == "洞察"


@pytest.mark.parametrize("locale,word", [
    ("zh-CN", "洞察"), ("zh-TW", "洞察"), ("en-US", "Insight"), ("ja-JP", "インサイト"),
])
def test_i18n_has_insight_label(locale, word):
    from src.services.i18n import build_context

    assert build_context(locale=locale).tr("nav.account_page.insight") == word


# --- 视觉契约：只许用 panel.css 里已存在的类，不新增 CSS/JS/内联样式 ---

PANEL_CLASSES = {
    "tabs", "tab", "active", "nav-icon",
    "group", "table-wrap", "hint", "badge", "warn", "ok",
    "empty-state", "empty-icon", "row", "row-info", "row-title",
    "row-key", "row-control", "btn", "mcp-card", "mcp-card-head", "mcp-card-meta",
}


def _rendered_samples():
    class Fact:
        ref = "u1"
        text = "喜欢茉莉茶"
        written = 0.0
        accessed = 0.0
        count = 3
        protected = True
        summary = "喜好"

    return {
        "memory": panel.render_memory([Fact()], now=86400),
        "replies": panel.render_replies([
            {"room": "r", "text": "在吗", "action": "reply", "reason": "summoned",
             "trace": [{"stage": "gate", "action": "reply", "reason": "summoned", "score": 1.0}],
             "created": 0.0}]),
        "stickers": panel.render_stickers([
            {"name": "a.png", "sent": 6, "replied": 1, "reacted": 1, "ignored": 0,
             "negative": 0, "weight": 0.3, "acceptance": 0.4, "sample_ok": True}]),
        "dry": panel.render_dry_run("qq", "acc_12345678", "帮我",
                                    {"action": "ask", "reason": "missing_field",
                                     "trace": [{"stage": "gate", "action": "reply",
                                                "reason": "summoned", "score": 1.0}]}),
        "page": panel.render_insight("qq", "acc_12345678"),
        "not_wired": panel.render_not_wired(),
    }


def test_no_script_and_no_inline_style():
    for name, html in _rendered_samples().items():
        assert "<script" not in html, name
        assert " onclick" not in html, name
        assert 'style="' not in html, name


def test_uses_inline_svg_icons_from_graphics():
    html = panel.render_insight("qq", "acc_12345678")
    assert "<svg" in html
    assert 'aria-hidden="true"' in html  # 装饰性图标与既有 _svg 一致
    assert 'focusable="false"' in html


def test_only_known_css_classes_are_used():
    import re

    for name, html in _rendered_samples().items():
        found = set()
        for attr in re.findall(r'class="([^"]*)"', html):
            found.update(attr.split())
        unknown = found - PANEL_CLASSES
        assert not unknown, f"{name} 使用了未登记类名: {sorted(unknown)}"


def test_every_used_class_exists_in_panel_css():
    css = open(os.path.join("src", "services", "webui_render", "static", "panel.css"),
               encoding="utf-8").read()
    for name in sorted(PANEL_CLASSES):
        assert "." + name in css, f"panel.css 中不存在 .{name}"


def test_layout_primitives_match_existing_pages():
    html = panel.render_insight("qq", "acc_12345678")
    assert '<fieldset class="group"><legend>' in html
    assert '<div class="table-wrap"' in html or "还没" in html
    assert '<nav class="tabs"' in html


def test_empty_state_uses_shared_component():
    html = panel.render_memory([], now=0)
    assert '<div class="empty-state">' in html
    assert "<svg" in html

# --- 洞察页新增分节（v4.1 第二切片） ---


class _Fact:
    ref = "u1"
    text = "喜欢茉莉茶"
    written = 0.0
    accessed = 0.0
    count = 3
    protected = False
    summary = "喜好"


FAN = [{"fan": "fan1", "events": 7, "active_hours": [21, 9], "top_topics": ["美食", "旅行"],
        "recency_days": 2.0, "kinds": {"dm": 7}}]

CLUSTER = [{"token": "camera", "heat": 5, "authors": 3, "latest": 1000.0,
            "samples": [{"tid": "1", "text": "camera 很好用", "author": "a"}]}]

PAIRS = [{"a": "u1", "b": "u2", "weight": 6.0, "hits": 3}]
CORE = [{"user": "u1", "weight": 9.0}]
LOW = [{"user": "u3", "balance": -0.6, "samples": 4}]
MOOD = {"samples": 10, "positive": 8.0, "negative": 2.0, "balance": 0.6, "known": True}


def test_relations_renders_mood_and_tables():
    html = panel.render_relations(MOOD, PAIRS, CORE, LOW)
    assert "最近的气氛" in html
    assert "房间" not in html
    assert "u1" in html and "u3" in html
    assert '<div class="table-wrap"' in html


def test_relations_empty_state():
    html = panel.render_relations({"known": False}, [], [], [])
    assert '<div class="empty-state">' in html


def test_fans_renders_profile_rows():
    html = panel.render_fans(FAN)
    assert "fan1" in html and "21 点" in html and "美食" in html


def test_fans_empty_state():
    assert "还没有人来找过它" in panel.render_fans([])


def test_trends_renders_clusters():
    html = panel.render_trends(CLUSTER)
    assert "camera" in html and "5" in html


def test_trends_empty_state():
    assert "没有人聊到一起" in panel.render_trends([])


def test_all_six_tabs_are_listed():
    html = panel.render_insight("qq", "acc_12345678")
    labels = [label for _, label in panel.TABS]
    assert len(labels) == 6
    for label in labels:
        assert label in html


def test_new_sections_keep_the_visual_contract():
    import re

    for section in ("relations", "fans", "trends"):
        html = panel.render_insight(
            "qq", "acc_12345678", section=section,
            room_mood=MOOD, pairs=PAIRS, core=CORE, low_mood=LOW,
            fans=FAN, trends=CLUSTER,
        )
        assert "<script" not in html
        assert 'style="' not in html
        used = {c for attr in re.findall(r'class="([^"]*)"', html) for c in attr.split()}
        assert not (used - PANEL_CLASSES), sorted(used - PANEL_CLASSES)


# --- 文案门禁：页面上不许出现数据模型里的词 ---

JARGON = ("房间", "权重", "衰减", "样本", "作用域", "装配", "注入", "幂等",
          "兜底", "凭据", "快照", "句柄", "口径", "端点", "回调", "字段")


def test_no_jargon_anywhere_on_the_page():
    """渲染结果里出现内部术语就是缺陷：用户不懂这些词。"""
    pages = {
        "memory": panel.render_insight("qq", "acc_12345678", facts=[_Fact()]),
        "replies": panel.render_insight("qq", "acc_12345678", section="replies"),
        "stickers": panel.render_insight("qq", "acc_12345678", section="stickers"),
        "relations": panel.render_insight("qq", "acc_12345678", section="relations"),
        "fans": panel.render_insight("qq", "acc_12345678", section="fans"),
        "trends": panel.render_insight("qq", "acc_12345678", section="trends"),
        "not_wired": panel.render_not_wired(),
    }
    for name, html in pages.items():
        found = [w for w in JARGON if w in html]
        assert not found, "%s 页面出现术语 %s" % (name, found)


def test_memory_score_is_a_word_not_a_number():
    """0.500 这种数字对用户没有意义，必须翻译成话。"""
    html = panel.render_memory([_Fact()], 2592000.0)
    assert "0.500" not in html
    assert any(word in html for word in ("记得很清楚", "还记得", "有点模糊", "快忘了"))


def test_labels_read_like_a_person_wrote_them():
    labels = [label for _, label in panel.TABS]
    assert labels == ["记得的事", "回不回", "表情", "谁和谁熟", "常来的人", "聊什么"]
