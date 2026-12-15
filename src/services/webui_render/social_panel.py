"""Server-rendered platform workspaces with session-bound forms."""

import base64
import json
from datetime import datetime
from urllib.parse import urlencode

from src.business.projects import KINDS, STEPS, ZONE, agenda
from src.business.social import SCENES, minutes, questions
from src.services.i18n import DEFAULT_LOCALE, build_context, current

from .chats_panel import chat_session_url
from .graphics import icon
from .platform_pages import account_page_url
from .x_panel import card, esc, label, link, mac, session, stamp

MODES = {
    "wechat": ("open", "manual"),
    "instagram": ("open", "taken", "resolved"),
    "feishu": ("open", "selected"),
    "qq": ("open", "review"),
}


def tr(key):
    return (current() or build_context(locale=DEFAULT_LOCALE)).tr("social." + key)


def path(pid, aid, **kw):
    base = account_page_url(pid, aid, "business")
    return base + ("?" + urlencode(kw) if kw else "")


def entry(pid, aid, key=None):
    if pid not in SCENES or (key and key.conversation_type not in SCENES[pid]):
        return ""
    href = path(pid, aid, room=key.composite()) if key else path(pid, aid)
    return f'<div class="actions-row workflow-link"><a class="btn small" href="{esc(href)}">{icon(pid, "inline-icon")}{tr(pid)}</a></div>'


def tick(name, key):
    return f'<label class="x-check"><input type="checkbox" name="{name}" value="yes" required>{tr(key)}</label>'


def body(text="", key="draft"):
    return f'<label>{tr(key)}<textarea name="text" rows="5" required maxlength="1200">{esc(text)}</textarea></label>'


def snippet(m):
    return esc(m["text"][:260] or "[" + m["content_type"] + "]")


class View:
    def __init__(self, request, desk, account, enabled):
        self.desk, self.p, self.a = desk, desk.platform, desk.account
        self.account, self.enabled = account, enabled
        self.subject = session(request)
        self.actor = self.subject[:12]
        self.scope = "social:" + self.p + ":" + self.a

    def form(self, s, action, fields="", **kwargs):
        info = dict(room=s.key.composite(), action=action, rev=s.version, head=s.head, **kwargs)
        raw = base64.urlsafe_b64encode(json.dumps(info).encode()).decode()
        sig = mac(self.subject, self.scope, raw)
        return (
            f'<form class="x-form" method="post" data-op="{action}" action="{path(self.p, self.a)}">'
            f'<input type="hidden" name="payload" value="{raw}"><input type="hidden" name="proof" value="{sig}">'
            f'{fields}<button class="btn small" type="submit">{tr(action)}</button></form>'
        )

    def page(self, index, mode):
        rows, more = self.desk.page(index, mode)
        nav = ""
        for key in ("all", *MODES[self.p]):
            attr = ' aria-current="page"' if mode == key else ""
            nav += f'<a href="{esc(path(self.p, self.a, mode=key))}"{attr}>{self.state(key)}</a>'
        info = ""
        if self.p in KINDS and not index and mode == "all":
            upcoming = ""
            for room, item in agenda(self.desk):
                href = esc(path(self.p, self.a, room=room))
                upcoming += f'<a class="btn small" href="{href}">{esc(item["title"])}</a>' + self.progress(item)
            info = card(tr(self.p + "Board"), upcoming or label(tr("workEmpty")))
        info += f'<nav class="desk-tabs">{nav}</nav><div class="social-list">'
        for s in rows:
            info += self.row(s)
        if not rows:
            info += card(tr("empty"), label(tr("gateway")))
        info += "</div>"
        if index:
            info += link(path(self.p, self.a, mode=mode, page=index - 1), "prev")
        if more:
            info += link(path(self.p, self.a, mode=mode, page=index + 1), "next")
        for kind in (
            ["calendar"]
            if self.p == "wechat"
            else ["studio", "calendar"]
            if self.p == "feishu"
            else ["studio"]
            if self.p == "instagram"
            else []
        ):
            href = path(self.p, self.a, **{kind: "1"})
            info = (
                f'<a class="btn small" href="{esc(href)}">{icon(self.p, "inline-icon")}{tr(self.p + kind)}</a>' + info
            )
        return self.shell(info)

    def shell(self, content):
        top = f'<div class="x-head">{icon(self.p, "platform-icon")}<b>{esc(self.account.display_name)}</b>'
        top += f'<a class="btn small" href="{account_page_url(self.p, self.a, "chats")}">{tr("inbox")}</a></div>'
        return '<section class="x-desk social-desk">' + top + label(tr(self.p + "Hint")) + content + "</section>"

    def state(self, key):
        return tr(self.p + "Open" if key == "open" else key)

    def row(self, s):
        href = path(self.p, self.a, room=s.key.composite())
        content = f'<a class="btn small" href="{esc(href)}">{tr("process")}</a>'
        if s.messages:
            content += label(stamp(s.messages[0]["created_at"]))
            if self.p == "qq":
                content += label(tr("questions") + " · " + str(len(questions(s.messages))))
        if s.data.get("owner"):
            content += label(tr("operator") + " · " + s.data["owner"])
        if s.data.get("due"):
            content += self.deadline(s)
        return card(self.caption(s), content, f'<span class="badge">{self.state(s.state)}</span>')

    def caption(self, s):
        return " · ".join(filter(None, [tr(s.key.conversation_type), s.key.external_id, s.key.scope_extra]))

    def deadline(self, s):
        due = s.data["due"]
        return label(tr("overdue" if due <= self.desk.clock() else "due") + " · " + stamp(due))

    def detail(self, s):
        d = s.data
        back = f'<div class="desk-line"><a class="btn small" href="{path(self.p, self.a)}">{tr("back")}</a>'
        chat = chat_session_url(self.p, self.a, s.key.composite())
        back += f'<a class="btn small" href="{esc(chat)}">{tr("context")}</a></div>'
        recent = "".join(
            f"<blockquote>{snippet(m)}{label(stamp(m['created_at']))}</blockquote>" for m in s.messages[:3]
        )
        if d.get("owner"):
            recent += label(tr("operator") + " · " + d["owner"])
        result = (
            back
            + '<div class="social-detail"><div>'
            + card(self.caption(s), recent or label(tr("empty")), f'<span class="badge">{self.state(s.state)}</span>')
        )
        if s.receipt:
            result += card(
                tr(s.receipt),
                label(d["op"])
                + f'<a class="btn small" href="{account_page_url(self.p, self.a, "chats")}/pending">{tr("pending")}</a>',
            )
        if d.get("history"):
            items = "".join(label(stamp(t) + " · " + actor + " · " + tr(a)) for t, actor, a in reversed(d["history"]))
            result += f"<details><summary>{tr('history')}</summary>{items}</details>"
        result += "</div><div>"
        if s.receipt != "unknown" and self.account.status == "active":
            result += getattr(self, self.p)(s)
            if self.p in KINDS and (self.p != "instagram" or (s.state == "taken" and d.get("owner") == self.actor)):
                result += self.projects(s)
            if d.get("draft") and (self.p != "instagram" or d.get("owner") == self.actor):
                result += self.review(s)
        elif self.account.status != "active":
            result += label(tr("offline"))
        return self.shell(result + "</div></div>")

    def progress(self, item):
        state = STEPS[self.p][item["step"]]
        line = tr(item["kind"]) + " · " + tr(state)
        if item["due"]:
            if state != "finished" and item["due"] <= self.desk.clock():
                line += " · " + tr("overdue")
            line += " · " + stamp(item["due"])
        return label(line) + (label(item["extra"]) if item.get("extra") else "")

    def inputs(self, item):
        options = ""
        for kind in KINDS[self.p]:
            selected = " selected" if item.get("kind") == kind else ""
            options += f'<option value="{kind}"{selected}>{tr(kind)}</option>'
        when = datetime.fromtimestamp(item["due"], ZONE).strftime("%Y-%m-%dT%H:%M") if item.get("due") else ""
        required = " required" if self.p == "instagram" else ""
        return (
            f'<label>{tr("workKind")}<select name="kind">{options}</select></label>'
            f'<label>{tr("workTitle")}<input name="title" required maxlength="100" value="{esc(item.get("title", ""))}"></label>'
            f'<label>{tr(self.p + "Extra")}<input name="extra" maxlength="180" value="{esc(item.get("extra", ""))}"></label>'
            f'<label>{tr(self.p + "Detail")}<textarea name="detail" rows="3" maxlength="1200"{required}>{esc(item.get("detail", ""))}</textarea></label>'
            f'<label>{tr("workTime")}<input name="when" type="datetime-local" value="{when}"></label>'
        )

    def projects(self, s):
        items = s.data.get("projects", [])
        content = label(tr("localOnly"))
        if self.p == "wechat" and s.messages:
            content += label(tr("lastContact") + " · " + stamp(s.messages[0]["created_at"]))
        if self.p == "feishu":
            owners = {}
            for row in items:
                if row["step"] < 2:
                    name = row.get("extra") or tr("noOwner")
                    owners[name] = owners.get(name, 0) + 1
            content += "".join(label(name + " × " + str(count)) for name, count in owners.items())
        if len(items) < 60:
            content += f"<details><summary>{icon(self.p, 'inline-icon')}{tr('work_add')}</summary>"
            content += self.form(s, "work_add", self.inputs({})) + "</details>"
        if self.p == "feishu" and any(
            tag != "memo" and m["message_id"] not in {i["source"] for i in items} for tag, m in minutes(s.sources())
        ):
            content += self.form(s, "work_import")
        for item in sorted(items, key=lambda i: (i["step"] == len(STEPS[self.p]) - 1, i["due"] or float("inf"))):
            uid = item["uid"]
            if self.p in ("wechat", "feishu") and not s.key.scope_extra:
                state = item.get("notice")
                if state:
                    content += label(item["title"] + " · " + tr("notice_" + state))
                    if state in ("unknown","sending") and item.get("noticeOp"):
                        content+=label(item["noticeOp"])
                if state == "armed":
                    content += self.form(s, "work_disarm", uid=uid)
                elif not state and item["due"] > self.desk.clock() and item["step"] < 2:
                    content += label(item["title"] + " · " + stamp(item["due"]))
                    content += self.form(s, "work_arm", tick("confirm", "armHint"), uid=uid)
            if (
                self.p == "instagram"
                and item["due"]
                and item["step"] < 3
                and any(j != item and j["step"] < 3 and j["due"] == item["due"] for j in items)
            ):
                content += label(tr("slotConflict") + " · " + item["title"])
            content += f"<details><summary>{esc(item['title'])}{self.progress(item)}</summary>"
            content += label(item["detail"]) + label(item["by"] + " · " + stamp(item["changed"]))
            if item["source"]:
                content += label(tr("sources") + " · " + item["source"])
            if item["step"] < len(STEPS[self.p]) - 1:
                content += self.form(s, "work_next", label(tr(STEPS[self.p][item["step"] + 1])), uid=uid)
                content += self.form(s, "work_edit", self.inputs(item), uid=uid)
            if item["step"]:
                content += self.form(s, "work_reset", uid=uid)
            content += self.form(s, "work_remove", tick("confirm", "removeHint"), uid=uid) + "</details>"
        return card(tr(self.p + "Board") + " · " + str(len(items)) + "/60", content)

    def review(self, s):
        text = f'<div class="desk-copy">{esc(s.data["draft"])}</div>'
        if not s.valid():
            text += label(tr("stale"))
        elif s.key.scope_extra:
            text += label(tr("scope"))
        elif not self.enabled:
            text += label(tr("offline"))
        elif not s.receipt:
            text += self.form(s, "send", tick("consent", "consent"))
        return card(self.account.display_name + " · " + self.caption(s), text)

    def wechat(self, s):
        d = s.data
        if s.state != "manual":
            return card(tr("service"), self.form(s, "take"))
        info = self.deadline(s) if d.get("due") else ""
        info += self.form(
            s,
            "follow",
            f'<label>{tr("note")}<input name="note" value="{esc(d.get("note", ""))}" maxlength="240" required></label>'
            + f'<label>{tr("hours")}<select name="hours">'
            + "".join(f"<option>{h}</option>" for h in (1, 4, 24, 72))
            + "</select></label>",
        )
        if s.head:
            info += self.form(s, "save", body(d.get("draft", "")))
        return card(tr("service"), info + self.form(s, "resume", tick("confirm", "resumeHint")))

    def instagram(self, s):
        if s.state == "resolved":
            return label(tr("resolvedHint"))
        if s.state == "open":
            return self.form(s, "claim") if s.head else ""
        if s.data.get("owner") != self.actor:
            return self.form(s, "release", tick("override", "override"))
        return card(
            tr("instagramTitle"),
            self.form(s, "save", body(s.data.get("draft", "")))
            + self.form(s, "release")
            + self.form(s, "resolve", tick("confirm", "resolveHint")),
        )

    def feishu(self, s):
        from uuid import uuid4

        ids = s.data.get("sources", [])
        fields = ""
        for m in s.messages:
            if not m["text"].strip():
                continue
            checked = " checked" if m["message_id"] in ids else ""
            fields += f'<label class="x-check"><input type="checkbox" name="source" value="{esc(m["message_id"])}"{checked}><span>{snippet(m)}{label(stamp(m["created_at"]) + " · " + m["message_id"])}</span></label>'
        result = card(tr("sources"), self.form(s, "collect", fields)) if fields else ""
        if ids:
            if len(s.sources()) == len(ids):
                selected = minutes(s.sources())
                lines = [tr(k) + " · " + m["text"] + " [" + m["message_id"] + "]" for k, m in selected]
                result += card(
                    tr("minutes"), self.form(s, "save", body(s.data.get("draft", "\n".join(lines)), "content"))
                )
            else:
                result += label(tr("stale"))
            result += self.form(s, "clear")
            if s.valid() and s.data.get("draft"):
                result += self.form(
                    s,
                    "native_minutes",
                    f'<label>{tr("workTitle")}<input required name="title" maxlength="100"></label>',
                    uid=uuid4().hex,
                )
        return result

    def qq(self, s):
        groups = questions(s.messages)
        result = self.form(s, "clear") if s.data.get("draft") else ""
        for group in groups:
            m = group[0]
            value = s.data.get("draft", "") if m["message_id"] in s.data.get("sources", []) else ""
            times = "".join(label(stamp(q["created_at"]) + " · " + q["message_id"]) for q in group)
            details = f"<details><summary>{snippet(m)} · ×{len(group)}</summary>{times}"
            result += details + self.form(s, "answer", body(value), question=m["message_id"]) + "</details>"
        return card(tr("questions"), result or label(tr("empty")))
