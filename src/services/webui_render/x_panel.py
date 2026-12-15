"""X studio views. The host provides authentication, page chrome and request routing."""

import base64
import hashlib
import hmac
import json
import secrets
from datetime import UTC, datetime
from html import escape
from urllib.parse import urlencode

from src.business.x_discussion import PROFILES, context, decide
from src.business.x_discussion import similar as text_similar
from src.business.x_journal import require
from src.services.i18n import DEFAULT_LOCALE, build_context, current

from .graphics import icon

KEY = secrets.token_bytes(32)
TABS = ("today", "discuss", "edit", "memory", "history", "access")
BASE = "/panel/x"


def esc(s):
    return escape(str(s))


def tr(key):
    ctx = current() or build_context(locale=DEFAULT_LOCALE)
    return ctx.tr("xdesk." + key)


def stamp(ts):
    if not ts:
        return "—"
    ctx = current() or build_context(locale=DEFAULT_LOCALE)
    return esc(ctx.format_datetime(datetime.fromtimestamp(ts, UTC)))


def url(aid="", tab="today", **kw):
    path = f"/panel/platforms/x/accounts/{aid}/studio" if aid else BASE
    return path + "?" + urlencode(dict(tab=tab, **kw))


def session(request):
    auth = request.headers.get("Authorization", "")
    token = (auth[7:] if auth.startswith("Bearer ") else "") or request.cookies.get("fb_token", "")
    return hmac.new(KEY, token.encode(), hashlib.sha256).hexdigest()


def mac(subject, aid, data):
    return hmac.new(KEY, json.dumps([subject, aid, data]).encode(), hashlib.sha256).hexdigest()


def unpack(request, aid, data):
    raw = str(data.get("payload", ""))
    proof = str(data.get("proof", ""))
    require(proof.isascii() and hmac.compare_digest(proof, mac(session(request), aid, raw)), "expired")
    return json.loads(base64.urlsafe_b64decode(raw))


def link(href, key):
    return f'<a class="btn small" href="{esc(href)}">{tr(key)}</a>'


def label(text):
    return f'<div class="hint">{esc(text)}</div>'


def badge(key):
    tone = (
        "ok"
        if key in ("sent", "active", "approved", "done", "ok")
        else "warn"
        if key in ("unknown", "stale", "retry", "offline", "review", "failed")
        else ""
    )
    return f'<span class="badge {tone}">{tr(key)}</span>'


def card(title, body, extra=""):
    return (
        f'<article class="mcp-card"><header class="mcp-card-head"><b>{esc(title)}</b>{extra}</header>{body}</article>'
    )


def field(key, name, value="", *, multi=False, required=True, kind="text"):
    attrs = f'name="{name}"' + (" required" if required else "")
    control = (
        f'<textarea {attrs} rows="4">{esc(value)}</textarea>'
        if multi
        else f'<input type="{kind}" {attrs} value="{esc(value)}">'
    )
    return f"<label>{tr(key)}{control}</label>"


def check(key, name, on=False, required=False):
    return f'<label class="x-check"><input type="checkbox" name="{name}" value="yes"{" checked" if on else ""}{" required" if required else ""}>{tr(key)}</label>'


def select(key, name, values, chosen=""):
    items = "".join(
        f'<option value="{esc(k)}"{" selected" if k == chosen else ""}>{esc(v)}</option>' for k, v in values
    )
    return f'<label>{tr(key)}<select name="{name}">{items}</select></label>'


class View:
    def __init__(self, request, studio, aid="", tab="today"):
        self.request, self.x, self.aid, self.tab = request, studio, aid, tab
        self.db = studio.db
        self.info = studio.identity(aid, active=False) if aid else {}
        self.now = studio.now()
        self.offset = 0
        self.size = 10

    def form(self, op, inputs="", row=None, *, confirm="", button="", **kw):
        data = dict(action=op, generation=self.info.get("generation", ""), tab=self.tab, **kw)
        if row:
            data.update(key=row["key"], rev=row["rev"])
        raw = base64.urlsafe_b64encode(json.dumps(data).encode()).decode()
        signature = mac(session(self.request), self.aid, raw)
        consent = check(confirm, "confirm", required=True) if confirm else ""
        media = ' enctype="multipart/form-data"' if op == "media" else ""
        return (
            f'<form class="x-form" method="post" action="{esc(url(self.aid, self.tab))}"{media}>'
            f'<input type="hidden" name="payload" value="{raw}"><input type="hidden" name="proof" value="{signature}">'
            f'{inputs}{consent}<button type="submit" class="btn{" small" if op not in ("publish", "compose", "bind", "approve") else ""}">{tr(button or op)}</button></form>'
        )

    def bind(self):
        if not self.x.callback or not self.x.env.get("FLOWERIE_X_CLIENT_ID"):
            return label(tr("setup")) + "<code>FLOWERIE_X_CLIENT_ID · FLOWERIE_X_CALLBACK · /panel/x/callback</code>"
        return self.form(
            "bind",
            select("permissions", "mode", [(k, tr(k)) for k in ("read", "write", "mediaScope")]),
            confirm="authorizeConsent",
        )

    def hub(self):
        body = card(tr("bind"), self.bind())
        for a in self.x.repo.list("x"):
            meta = self.db.get(a.account_id, "identity")
            if meta:
                body += card(
                    "@" + meta["handle"],
                    label(a.account_id) + link(url(a.account_id), "open"),
                    badge("active" if meta["active"] else "offline"),
                )
            else:
                body += card(a.display_name, label(tr("legacy")))
        return body

    def rows(self, kind):
        return [r for r in self.db.rows(self.aid, kind, 10000) if not r.get("removed")]

    def get(self, kind, key):
        return self.db.get(self.aid, kind, key)

    def similar_draft(self, d):
        """仅与本账号的已批准/已发/已排期/部分发送草稿比较（禁止跨账号相似性侧信道）。"""
        for other in self.rows("draft"):
            if other["key"] != d["key"] and other["state"] in {"approved", "sent", "scheduled", "partial"}:
                if text_similar(" ".join(d["parts"]), " ".join(other["parts"])):
                    return True
        return False

    def page(self, rows, render):
        visible = rows[self.offset : self.offset + self.size]
        body = "".join(render(r) for r in visible) or label(tr("empty"))
        if self.offset:
            body += link(url(self.aid, self.tab, start=max(0, self.offset - self.size)), "prev")
        if len(rows) > self.offset + self.size:
            body += link(url(self.aid, self.tab, start=self.offset + self.size), "next")
        return body

    def render(self):
        if not self.aid:
            return '<section class="x-desk">' + self.hub() + "</section>"
        start = self.request.query.get("start", "0")
        require(start.isdecimal() and len(start) < 7)
        self.offset = int(start)
        nav = "".join(
            f'<a href="{esc(url(self.aid, k))}"' + (' aria-current="page"' if self.tab == k else "") + f">{tr(k)}</a>"
            for k in TABS
        )
        return (
            '<section class="x-desk"><div class="x-head">'
            + icon("x")
            + f"<b>@{esc(self.info['handle'])}</b>"
            + badge("active" if self.info["active"] else "offline")
            + link(BASE, "switch")
            + "</div>"
            + '<nav class="desk-tabs">'
            + nav
            + "</nav>"
            + getattr(self, self.tab)()
            + "</section>"
        )

    def today(self):
        inbox = [r for r in self.rows("post") if r["inbox"] and r["state"] == "new"]
        cases = [r for r in self.rows("case") if r["state"] != "done"]
        drafts = self.rows("draft")
        pending = [r for r in self.rows("attempt") if r["state"] == "unknown"]
        metrics = [
            ("mentions", len(inbox), "discuss"),
            ("editing", sum(d["state"] == "editing" for d in drafts), "edit"),
            ("follow", len(cases), "memory"),
            ("unknown", len(pending), "history"),
        ]
        body = (
            '<div class="workspace-metrics">'
            + "".join(
                f'<a class="mcp-card workspace-metric" href="{esc(url(self.aid, tab))}"><span class="hint">{tr(k)}</span><strong>{n}</strong></a>'
                for k, n, tab in metrics
            )
            + "</div>"
        )
        status = self.get("sync", "main") or {}
        schedule = sorted((d for d in drafts if d["state"]=="scheduled"),key=lambda d:d["due"])
        for d in schedule[:5]:
            conflicts=sum(abs(other["due"]-d["due"])<900 for other in schedule)
            body+=card(d.get("title") or d["parts"][0][:60],
                       label(stamp(d["due"]))+link(url(self.aid,"edit"),"edit"),
                       badge("scheduled")+(label(tr("schedule")+" ±15 min × "+str(conflicts)) if conflicts>1 else ""))
        body += card(tr("sync"), label(tr("last") + " " + stamp(status.get("success"))) + self.form("sync"))
        for c in sorted(cases, key=lambda row: row["due"] or 10**12)[:4]:
            body += card(
                c["title"], label(stamp(c["due"])) + link(url(self.aid, "memory"), "follow"), badge(c["state"])
            )
        for r in sorted(inbox, key=lambda p: (self.decision(p) not in {"correct", "clarify", "answer"}, -p["changed"]))[
            :4
        ]:
            body += card(
                r["text"][:120], link(url(self.aid, "discuss", post=r["key"]), "discuss"), badge(self.decision(r))
            )
        return body

    def decision(self, r):
        return decide(r, self.get("stop", r["author"]), self.info["profile"])

    def post(self, r):
        k = r["key"]
        decision = self.decision(r)
        path = context(self.get, k)
        body = f'<p class="desk-copy">{esc(r["text"])}</p>' + label(r["created"] + " · " + tr(r["invitation"]))
        body += f'<a rel="noreferrer" target="_blank" href="https://x.com/i/status/{esc(k)}">{tr("original")} {icon("external", "inline-icon")}</a>'
        if r["baseline"]:
            body += label(tr("baseline"))
        if r["quote"]:
            body += label(tr("quote") + " " + r["quote"])
        if r["parent"] and not any(x["key"] == r["parent"] for x in path):
            body += label(tr("incomplete"))
        for ancestor in reversed(path[1:]):
            body += f"<blockquote>{esc(ancestor['author'])} · {esc(ancestor['text'])}</blockquote>"
        body += '<div class="actions-row">' + self.form("expand", row=r)
        if r["state"] == "new":
            body += self.form("mute", row=r)
        if (
            r["eligible"]
            and r["state"] == "new"
            and decision not in ("resolved", "uninvited")
            and not self.get("stop", r["author"])
            and not self.get("answered", k)
        ):
            body += link(url(self.aid, "edit", target=k), "reply")
        body += "</div>" + self.case_form(target=k) + self.forget(r, "post")
        return card(tr("author") + " " + r["author"], body, badge(decision) + badge(r["state"]))

    def discuss(self):
        body = self.form("sync") + self.form("import", field("link", "post"))
        if k := self.request.query.get("post"):
            r = self.get("post", k)
            require(r and r.get("inbox"), "removed")
            return self.post(r)
        return body + self.page([p for p in self.rows("post") if p["inbox"]], self.post)

    def case_form(self, row=None, target=""):
        return (
            "<details><summary>"
            + tr("follow")
            + "</summary>"
            + self.form(
                "case",
                field("title", "title", (row or {}).get("title", "")) + field("deadline", "due", required=False),
                row,
                target=target,
            )
            + "</details>"
        )

    def forget(self, r, kind):
        return (
            "<details><summary>"
            + tr("forget")
            + "</summary>"
            + self.form("forget", row=r, kind=kind, confirm="removeConfirm")
            + "</details>"
        )

    def memory(self):
        body = label(tr("publicOnly")) + self.case_form()
        for c in sorted(self.rows("case"), key=lambda r: (r["state"] == "done", r["due"] or 10**12)):
            detail = label(stamp(c["due"]))
            if c["post"]:
                detail += link(url(self.aid, "discuss", post=c["post"]), "discuss")
            if c.get("draft"):
                detail += link(url(self.aid, "edit", draft=c["draft"]), "edit")
            if c["state"] != "done":
                detail += self.case_form(c) + self.form("done", row=c)
            body += card(c["title"], detail, badge(c["state"]))

        def fact_form(row=None):
            fields = field("title", "title") if not row else ""
            return self.form(
                "fact",
                fields + field("content", "body", multi=True) + field("source", "source"),
                row,
                confirm="publicConfirm",
                **({"title": row["title"]} if row else {}),
            )

        body += card(tr("fact"), fact_form())
        past = self.rows("past")
        for row in self.rows("fact"):
            old = "".join(
                label(stamp(p["written"]) + " · " + p["body"] + " · " + p["source"])
                for p in past
                if p["key"].startswith(row["key"] + "-")
            )
            body += card(
                row["title"],
                esc(row["body"])
                + label(row["source"] + " · " + stamp(row["changed"]))
                + "<details><summary>"
                + tr("past")
                + "</summary>"
                + old
                + fact_form(row)
                + "</details>"
                + self.forget(row, "fact"),
                badge("current"),
            )
        return body

    def preview(self, row):
        return (
            f'<img class="x-preview" src="{BASE}/asset/{esc(self.aid)}/{esc(row["key"])}" alt="{esc(row["alt"])}">'
            + label(row["source"] + " · " + row["alt"])
        )

    def compose(self, d=None, target=""):
        d = d or {}
        target = d.get("target", target)
        facts = select(
            "fact",
            "fact",
            [("", "—")] + [(r["key"], r["title"] + " · " + r["body"][:50]) for r in self.rows("fact")],
            d.get("fact", ""),
        )
        media = select(
            "media", "media", [("", "—")] + [(r["key"], r["alt"]) for r in self.rows("media")], d.get("media", "")
        )
        body = label(tr("separator")) + self.form(
            "compose",
            field("title", "title", d.get("title", ""), required=False)
            + field("content", "text", "\n---\n".join(d.get("parts", [])), multi=True)
            + facts
            + media,
            d,
            target=target,
        )
        if self.info["model"] and not d:
            body += self.form(
                "suggest", field("topic", "topic", required=not target) + facts, target=target, confirm="aiConsent"
            )
        return body

    def edit(self):
        target = self.request.query.get("target", "")
        selected = self.request.query.get("draft", "")
        if selected:
            d = self.get("draft", selected)
            require(d, "missing")
            return link(url(self.aid, "edit"), "newDraft") + self.detail(d)
        if target:
            post = self.get("post", target)
            require(post and post.get("inbox"), "removed")
            return card(tr("reply") + " · " + target, label(post["text"]) + self.compose(target=target))
        body = card(tr("newDraft"), self.compose())
        uploads = self.form(
            "media",
            field("image", "image", kind="file") + field("alt", "alt") + field("source", "source"),
            confirm="publicConfirm",
        )
        for asset in self.rows("media"):
            uploads += self.preview(asset) + self.forget(asset, "media")
        body += '<details class="group"><summary>' + tr("media") + "</summary>" + uploads + "</details>"

        def draft_card(d):
            return card(
                d["title"] or (d["parts"] or ["—"])[0][:80],
                label(stamp(d["changed"])) + link(url(self.aid, "edit", draft=d["key"]), "open"),
                badge(d["state"]),
            )

        return body + self.page(self.rows("draft"), draft_card)

    def detail(self, d):
        body = label("@" + self.info["handle"] + " · " + self.aid + " · v" + str(d["content_version"]))
        if d["target"]:
            p = self.get("post", d["target"]) or {}
            body += label(tr("reply") + " " + d["target"] + " · " + p.get("author", "") + " · " + p.get("text", ""))
        if d["fact"]:
            f = self.get("fact", d["fact"]) or {}
            body += label(tr("fact") + " · " + f.get("body", "") + " · " + f.get("source", ""))
        for n, part in enumerate(d["parts"], 1):
            body += f'<p class="desk-copy">{n} / {len(d["parts"])}　{esc(part)}</p>'
        if d["media"]:
            asset = self.get("media", d["media"])
            if asset and not asset.get("removed"):
                body += self.preview(asset)
        if d["due"]:
            body += label(tr("schedule") + " " + stamp(d["due"]))
        if self.similar_draft(d):
            body += badge("similar")
        if len(d["parts"]) > 1:
            body += label(tr("threadHint"))
        state = d["state"]
        if (
            state in {"editing", "stale", "approved", "scheduled", "retry"}
            and not d["index"]
            and d["parts"]
            and self.info["generation"] == d["generation"]
        ):
            body += "<details><summary>" + tr("revise") + "</summary>" + self.compose(d) + "</details>"
        if "tweet.write" not in self.info["scopes"]:
            body += label(tr("readonly"))
        elif self.info["active"] and state in {"editing", "retry"}:
            schedule = field("deadline", "due", required=False) if not d["target"] and len(d["parts"]) == 1 else ""
            body += self.form("approve", schedule, d, confirm="approval")
        elif self.info["active"] and state in {"approved", "partial"}:
            body += label(tr("segment") + " " + str(d["index"] + 1)) + self.form("publish", row=d, confirm="publicSend")
        if state not in {"sent", "unknown", "cancelled"}:
            body += self.form("cancel", row=d, confirm="confirm")
        revisions = [r for r in self.rows("revision") if r["draft"] == d["key"]]
        body += (
            "<details><summary>"
            + tr("past")
            + "</summary>"
            + "".join(label("v" + str(r["content_version"]) + " · " + " / ".join(r["parts"])) for r in revisions)
            + "</details>"
        )
        return card(d["title"] or tr("preview"), body, badge(state))

    def history(self):
        def attempt(r):
            text = label(stamp(r["time"]) + " · " + tr("segment") + " " + str(r["index"] + 1))
            text += link(url(self.aid, "edit", draft=r["draft"]), "preview")
            if r["reason"]:
                text += label(tr(r["reason"]))
            if r["state"] == "sent":
                text += f' <a target="_blank" rel="noreferrer" href="https://x.com/i/status/{r["remote"]}">{r["remote"]}</a>'
                metrics = self.get("metrics", r["key"])
                if metrics:
                    text += label(
                        stamp(metrics["changed"])
                        + " · "
                        + " · ".join(f"{k} {v}" for k, v in metrics.items() if k.endswith("_count"))
                    )
                text += self.form("metrics", row=r)
            if r["state"] == "unknown":
                text += self.form("reconcile", field("link", "remote"), r, confirm="confirm")
            return card("@" + self.info["handle"] + " · " + r["key"], text, badge(r["state"]))

        return self.page(self.rows("attempt"), attempt)

    def access(self):
        info = self.info
        usage = self.db.usage(self.aid)
        recent = self.get("poll", "main") or {}
        body = card(
            tr("permissions"),
            label(" · ".join(info["scopes"]))
            + self.bind()
            + (self.form("disconnect", confirm="disconnectHint") if info["active"] else ""),
        )
        values = select("profile", "profile", [(key, tr(key)) for key in PROFILES], info["profile"])
        values += field("limit", "limit", info["limit"], kind="number")
        values += check("auto", "auto", info["auto"]) + check("model", "model", info["model"])
        body += card(tr("settings"), self.form("settings", values, info, confirm="settingsConsent"))
        app = self.db.usage("@app")
        notes = label(
            tr("app") + " " + str(sum(v for k, v in app.items() if k != "model")) + " / " + str(self.x.app_cap)
        )
        notes += label(tr("modelCalls") + " " + str(app.get("model", 0)) + " / " + str(self.x.model_cap))
        notes += label(" · ".join(k + " " + str(v) for k, v in usage.items()))
        notes += label(tr("nextSync") + " " + (stamp(recent.get("next")) if info["auto"] else "—"))
        if recent.get("reason"):
            notes += badge(recent["reason"])
        for r in self.rows("rate"):
            if r["until"] > self.now():
                notes += label(r["key"] + " · " + stamp(r["until"]))
        return body + card(tr("usage"), notes + label(tr("cost")))
