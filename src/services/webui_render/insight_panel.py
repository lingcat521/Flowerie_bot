"""Account insight page: what the bot remembers, why it replied, how it is doing.

Copy rule: every label must be understandable without knowing the data model.
No "room", no "weight", no "decay", no "sample". When a number needs a formula to
explain it, show a word instead ("记得很清楚" rather than 0.500).
"""

from __future__ import annotations

import html as _html
import time

from src.business.memory_decay import FactRef, explain

from .graphics import icon as svg_icon
from .platform_pages import account_page_url

INSIGHT_PAGE = "insight"

TABS = (
    ("memory", "记得的事"),
    ("replies", "回不回"),
    ("stickers", "表情"),
    ("relations", "谁和谁熟"),
    ("fans", "常来的人"),
    ("trends", "聊什么"),
)

SECTION_ICONS = {
    "memory": "knowledge", "replies": "private", "stickers": "qzone",
    "relations": "admin", "fans": "profiles", "trends": "search",
}

#: 结果码 -> 人话
RESULT_WORDS = {
    "reply": "回了", "ask": "先问一句", "silent": "没回", "defer": "等会儿再说",
}
REASON_WORDS = {
    "summoned": "在叫它", "engaged": "正聊着", "answer": "正常回答",
    "policy_skipped": "规则里没让它回", "burst_cooldown": "刚回过，隔一会儿",
    "quiet_hours": "免打扰时段", "not_addressed": "没叫它", "low_signal": "没在聊它",
    "already_answered": "这个问过了", "disabled": "自动回复关着",
    "missing_field": "信息不全，先问清楚", "burst_merge": "并进上一条",
    "single": "单独回一条", "bot_cooldown": "刚回过，隔一会儿",
    "user_cooldown": "同一个人发得太快", "budget": "今天的额度用完了",
    "send_failed": "发送没成功", "empty_reply": "想好了但没内容可发",
    "image_only": "只有图片，没有文字", "self_claim": "只是记下这句话",
    "repeat": "跟着复读了一句", "mention_gate": "这次 @ 没被放行",
    "ai_error": "想回的时候出错了",
}
STAGE_WORDS = {"gate": "要不要回", "direction": "怎么回", "content": "说多少"}


def esc(value):
    return _html.escape(str(value if value is not None else ""), quote=True)


def url(platform_id, account_id, section="memory"):
    base = account_page_url(platform_id, account_id, INSIGHT_PAGE)
    return base + ("?section=" + section if section else "")


def _group(title, icon_name, body):
    return (f'<fieldset class="group"><legend>{svg_icon(icon_name, "nav-icon")}'
            f"{esc(title)}</legend>{body}</fieldset>")


def _empty(icon_name, text):
    return f'<div class="empty-state">{svg_icon(icon_name, "empty-icon")}<p>{esc(text)}</p></div>'


def _table(headers, rows, caption=""):
    head = "".join(f'<th scope="col">{esc(h)}</th>' for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    cap = f'<caption class="hint">{esc(caption)}</caption>' if caption else ""
    return ('<div class="table-wrap" tabindex="0" role="region">'
            f"<table>{cap}<thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>")


def memory_label(score: float) -> str:
    """Turn a decay score into a word a person would actually use."""
    if score >= 0.7:
        return "记得很清楚"
    if score >= 0.4:
        return "还记得"
    if score >= 0.15:
        return "有点模糊"
    return "快忘了"


def mood_label(balance: float) -> str:
    if balance >= 0.35:
        return "挺热闹，偏开心"
    if balance >= 0.1:
        return "还不错"
    if balance > -0.1:
        return "平平常常"
    if balance > -0.35:
        return "有点低落"
    return "明显不太好"


def _days_ago(days: int) -> str:
    if days < 1:
        return "今天"
    if days < 31:
        return "%d 天前" % days
    if days < 365:
        return "%d 个月前" % (days // 30)
    return "%d 年前" % (days // 365)


def render_memory(facts, now, params=None, limit=20):
    if not facts:
        return _empty("knowledge", "花璃还没记住什么。聊过几轮之后，这里会列出它记住的事。")
    rows = []
    for fact in facts[:limit]:
        ref = FactRef(
            ref=getattr(fact, "ref", "") or "",
            written=float(getattr(fact, "written", 0) or getattr(fact, "at", 0) or 0),
            accessed=float(getattr(fact, "accessed", 0) or 0),
            count=int(getattr(fact, "count", 0) or 0),
            protected=bool(getattr(fact, "protected", False)),
        )
        detail = explain(ref, now, params)
        text = str(getattr(fact, "text", "") or "")
        title = str(getattr(fact, "summary", "") or "")[:40]
        rows.append([
            f'<b>{esc(title)}</b><div class="hint">{esc(text[:80])}</div>',
            memory_label(detail["score"]),
            _days_ago(int(detail["age_days"])),
            "%d 次" % detail["access_count"],
            '<span class="badge warn">只有自己看得到</span>' if ref.protected
            else '<span class="badge">大家都能提</span>',
        ])
    return _table(("记住的事", "记得多牢", "多久没提", "花璃翻过", "谁能提"), rows,
                  "越久没提、越少翻，排得越靠后——但一条都不会被删掉。")


def render_replies(traces, policy=None):
    if not traces:
        return _empty("private", "还没有记录。下面可以拿一句话试一下它会不会回。")
    rows = []
    for item in traces:
        steps = " → ".join(
            "%s：%s" % (STAGE_WORDS.get(s.get("stage"), s.get("stage")),
                        REASON_WORDS.get(s.get("reason"), s.get("reason")))
            for s in item.get("trace", [])
        )
        stamp = time.strftime("%m-%d %H:%M", time.localtime(item.get("created") or 0))
        action = item.get("action")
        cls = "badge ok" if action in ("reply", "ask") else "badge warn"
        rows.append([
            esc(stamp),
            esc(str(item.get("text", ""))[:40]),
            f'<span class="{cls}">{esc(RESULT_WORDS.get(action, action))}</span>',
            esc(REASON_WORDS.get(item.get("reason"), item.get("reason"))),
            f'<span class="hint">{esc(steps)}</span>',
        ])
    return _table(("时间", "谁说了什么", "结果", "原因", "它怎么想的"), rows,
                  "不回复也是一种决定：这里能看到每次为什么回、为什么没回。")


def render_stickers(summary):
    if not summary:
        return _empty("qzone", "还没用过表情。发出去、有人接着之后，这里会统计。")
    rows = []
    for item in summary:
        sent = int(item.get("sent") or 0)
        enough = bool(item.get("sample_ok", sent >= 5))
        rows.append([
            esc(item.get("name")),
            "%d 次" % sent,
            esc(item.get("replied")),
            esc(item.get("reacted")),
            esc(item.get("negative")),
            "%d%%" % round(float(item.get("acceptance") or 0) * 100),
            "够用" if enough else "还用得少",
        ])
    return _table(("表情", "发了", "有人回", "有人赞", "有人嫌", "接住比例", "数据够不够"), rows,
                  "被嫌弃比被喜欢扣得多；用得少的时候，比例只能当参考。")


def render_relations(room_mood, pairs, core, low_mood):
    mood = room_mood or {}
    if not mood.get("known") and not pairs:
        return _empty("admin", "还没有足够的互动。多聊几天、有人互相回复之后，这里会显示谁和谁熟。")
    parts = []
    if mood.get("known"):
        balance = float(mood.get("balance") or 0)
        parts.append(
            f'<p>最近的气氛：<b>{esc(mood_label(balance))}</b>'
            f'<span class="hint">（看了 {esc(mood.get("samples"))} 条带情绪的消息）</span></p>'
        )
    if core:
        parts.append(_table(
            ("最活跃的人", "互动次数"),
            [[esc(item["user"]), "%d 次" % int(item.get("hits", round(float(item["weight"]))))]
             for item in core],
            "回复、@ 别人、引用别人的话都算一次。",
        ))
    if pairs:
        parts.append(_table(
            ("常来往的两个人", "次数"),
            [[f'{esc(item["a"])} 和 {esc(item["b"])}',
              "%d 次" % int(item.get("hits", round(float(item["weight"]))))] for item in pairs],
            "",
        ))
    if low_mood:
        parts.append(_table(
            ("最近心情不太好的人", "依据"),
            [[esc(item["user"]), "%d 条消息" % item["samples"]] for item in low_mood],
            "消息太少的人不列，避免误判。",
        ))
    return "".join(parts)


def render_fans(profiles):
    if not profiles:
        return _empty("profiles", "还没有人来找过它。收到私信或评论之后就会出现。")
    rows = []
    for item in profiles:
        hours = "、".join("%d 点" % h for h in item.get("active_hours") or []) or "还看不出"
        topics = "、".join(item.get("top_topics") or []) or "还看不出"
        rows.append([
            esc(item.get("fan")),
            "%d 次" % item.get("events", 0),
            esc(hours),
            esc(topics),
            _days_ago(int(item.get("recency_days") or 0)),
        ])
    return _table(("谁", "来过几次", "常在几点", "爱聊什么", "上次来"), rows,
                  "只统计真的来过的人；没互动过的不会凭空出现。")


def render_trends(clusters):
    if not clusters:
        return _empty("search", "最近没有人聊到一起。至少两条帖子说同一件事，才会出现在这里。")
    rows = []
    for item in clusters:
        sample = (item.get("samples") or [{}])[0].get("text", "")
        rows.append([
            f'<b>{esc(item.get("token"))}</b>',
            "%d 条" % item.get("heat", 0),
            "%d 人" % item.get("authors", 0),
            f'<span class="hint">{esc(sample[:60])}</span>',
        ])
    return _table(("聊到的事", "帖子", "多少人", "例子"), rows,
                  "按不同帖子算；同一个人刷屏不会变成热点。")


def render_dry_run(platform_id, account_id, text="", result=None):
    action = url(platform_id, account_id, "replies")
    form = (
        f'<form method="post" action="{esc(action)}">'
        '<input type="hidden" name="action" value="dry_run">'
        '<div class="row"><label class="row-info" for="insight-text">'
        '<span class="row-title">说一句试试</span><span class="row-key">不会发送</span></label>'
        '<div class="row-control">'
        f'<textarea id="insight-text" name="text" rows="3" maxlength="500" required>{esc(text)}</textarea>'
        "</div></div>"
        '<div class="row"><label class="row-info" for="insight-mentioned">'
        '<span class="row-title">是在叫它吗</span><span class="row-key">@ 或私聊</span></label>'
        '<div class="row-control"><input type="checkbox" id="insight-mentioned" '
        'name="mentioned" value="yes"></div></div>'
        '<div class="row"><label class="row-info" for="insight-quiet">'
        '<span class="row-title">现在是免打扰时段吗</span><span class="row-key">夜里</span></label>'
        '<div class="row-control"><input type="checkbox" id="insight-quiet" '
        'name="quiet" value="yes"></div></div>'
        '<div class="row"><label class="row-info" for="insight-task">'
        '<span class="row-title">这是一件要它动手做的事</span><span class="row-key">任务</span></label>'
        '<div class="row-control"><input type="checkbox" id="insight-task" '
        'name="has_task" value="yes"></div></div>'
        '<div class="row"><div class="row-control"><button type="submit" class="btn">试一下</button>'
        '<span class="hint">只是判断会不会回，不会真的发出去。</span></div></div>'
        "</form>"
    )
    if not result:
        return form
    will = result.get("action") in ("reply", "ask")
    cls = "badge ok" if will else "badge warn"
    steps = "".join(
        f'<li>{esc(STAGE_WORDS.get(s["stage"], s["stage"]))}：'
        f'{esc(REASON_WORDS.get(s["reason"], s["reason"]))}</li>'
        for s in result.get("trace", [])
    )
    return (
        form
        + '<div class="mcp-card"><div class="mcp-card-head">'
        f'<b>{"会回" if will else "不会回"}</b><span class="{cls}">'
        f'{esc(REASON_WORDS.get(result.get("reason"), result.get("reason")))}</span></div>'
        f'<ol class="hint">{steps}</ol></div>'
    )


def render_insight(platform_id, account_id, *, section="memory", facts=(), traces=(),
                   stickers=(), now=None, dry_text="", dry_result=None,
                   params=None, policy=None, room_mood=None, pairs=(), core=(),
                   low_mood=(), fans=(), trends=()):
    now = float(now if now is not None else time.time())
    if section == "replies":
        current, icon_name, title = render_replies(list(traces), policy), SECTION_ICONS["replies"], "回不回"
    elif section == "stickers":
        current, icon_name, title = render_stickers(list(stickers)), SECTION_ICONS["stickers"], "表情"
    elif section == "relations":
        current = render_relations(room_mood, pairs, core, low_mood)
        icon_name, title = SECTION_ICONS["relations"], "谁和谁熟"
    elif section == "fans":
        current, icon_name, title = render_fans(list(fans)), SECTION_ICONS["fans"], "常来的人"
    elif section == "trends":
        current, icon_name, title = render_trends(list(trends)), SECTION_ICONS["trends"], "聊什么"
    else:
        section = "memory"
        current, icon_name, title = render_memory(list(facts), now, params), SECTION_ICONS["memory"], "记得的事"

    parts = []
    for key, label in TABS:
        active = key == section
        cls = "tab active" if active else "tab"
        aria = ' aria-current="page"' if active else ""
        parts.append(
            f'<li><a class="{cls}" href="{esc(url(platform_id, account_id, key))}"{aria}>'
            f'{svg_icon(SECTION_ICONS[key], "nav-icon")}<span>{esc(label)}</span></a></li>'
        )
    tabs = f'<nav class="tabs" aria-label="洞察分节"><ul>{"".join(parts)}</ul></nav>'

    body = tabs + _group(title, icon_name, current)
    if section == "replies":
        body += _group("试一下", "automation",
                       render_dry_run(platform_id, account_id, dry_text, dry_result))
    return body


def render_not_wired():
    return _group("这一页还读不到数据", "warning",
                  _empty("warning", "后台没把账号数据接上，所以这里什么都没有。接上之后会自动出现内容。"))


__all__ = [
    "INSIGHT_PAGE", "REASON_WORDS", "RESULT_WORDS", "SECTION_ICONS", "STAGE_WORDS",
    "TABS", "memory_label", "mood_label", "render_dry_run", "render_fans",
    "render_insight", "render_memory", "render_not_wired", "render_relations",
    "render_replies", "render_stickers", "render_trends", "url",
]
