import base64
import json
import time
from datetime import UTC, datetime
from uuid import uuid4

from src.business.native_jobs import config, listing
from src.business.projects import STEPS
from src.business.social import check

from .social_panel import path, tick, tr
from .x_panel import card, esc, label, link, mac, stamp


def studio(v, page):
    check(0 <= page < 100000)
    ready = bool(config(v.desk))
    active = v.account.status == "active"

    def button(op, fields, row):
        payload = dict(action=op, uid=row["uid"], rev=row["rev"])
        raw = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
        sig = mac(v.subject, v.scope, raw)
        title = tr(v.p + op if op in ("native_prepare", "native_commit") else op)
        return (
            f'<form method="post" class="x-form" data-op="{op}" action="{path(v.p, v.a)}">'
            f'<input type="hidden" name="payload" value="{raw}"><input type="hidden" name="proof" value="{sig}">'
            f'{fields}<button class="btn small">{title}</button></form>'
        )

    output = f'<a class="btn small" href="{path(v.p, v.a)}">{tr("back")}</a>'
    output += label(tr("configured" if ready else "needConfig"))
    if active:
        fields = f'<label>{tr("workTitle")}<input required maxlength="100" name="title"></label>'
        if v.p == "instagram":
            fields += (
                "<label>"
                + tr("workKind")
                + '<select name="media">'
                + "".join(
                    f'<option value="{kind}">{tr("media_" + kind)}</option>' for kind in ("photo", "reels", "stories")
                )
                + "</select></label>"
            )
            fields += f'<label>{tr("mediaUrl")}<input required type="url" name="image" maxlength="2048"></label>'
        fields += f'<label>{tr("content")}<textarea required name="text" maxlength="1200" rows="5"></textarea></label>'
        output += card(tr(v.p + "studio"), button("native_add", fields, dict(uid=uuid4().hex, rev=0)))
    rows = listing(v.desk, page)
    for row in rows[:10]:
        d = json.loads(row["content"])
        stage = row["stage"]
        body = label(stamp(row["changed"] / 1e9)) + label(tr("job_" + stage))
        if d.get("image"):
            body += label(tr("media_" + d.get("media", "photo"))) + label(d["image"])
        body += f'<div class="desk-copy">{esc(d["text"])}</div>'
        if row["remote"]:
            body += label(row["remote"])
            if v.p == "feishu":
                body += f'<a class="btn small" rel="noreferrer" href="https://www.feishu.cn/docx/{esc(row["remote"])}">{tr("docLink")}</a>'
        if row["result"]:
            body += label(row["result"] if stage == "sent" else tr(row["result"]))
        if active and stage == "uncertain" and time.time_ns() - row["changed"] >= 300_000_000_000:
            body += button("native_archive", tick("confirm", "archiveHint"), row)
        if active and stage != "uncertain":
            if ready and stage in ("draft", "prepared"):
                body += button(
                    "native_prepare" if stage == "draft" else "native_commit", tick("confirm", "cloudConfirm"), row
                )
            body += button("native_delete", tick("confirm", "localDelete"), row)
        output += card(d["title"], body)
    if page:
        output += link(path(v.p, v.a, studio=1, page=page - 1), "prev")
    if len(rows) > 10:
        output += link(path(v.p, v.a, studio=1, page=page + 1), "next")
    return v.shell(output)


def calendar(desk):
    def utc(t):
        return datetime.fromtimestamp(t, UTC).strftime("%Y%m%dT%H%M%SZ")

    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Flowerie//Tasks//EN"]
    with desk.repo.transaction() as db:
        rows = db.execute(
            """SELECT j.value FROM business_desks d JOIN business_sessions s
          ON d.session_key=s.session_key JOIN json_each(d.payload,'$.projects') j
          WHERE d.platform=? AND s.account_id=?""",
            (desk.platform, desk.account),
        )
        for row in rows:
            item = json.loads(row[0])
            if not item["due"] or item["step"] == len(STEPS[desk.platform]) - 1:
                continue
            title = " ".join(item["title"].splitlines()).replace("\\", "\\\\").replace(",", "\\,").replace(";", "\\;")
            lines.extend(
                [
                    "BEGIN:VEVENT",
                    "UID:" + item["uid"] + "@flowerie",
                    "DTSTAMP:" + utc(item["changed"]),
                    "DTSTART:" + utc(item["due"]),
                    "DURATION:PT15M",
                    "SUMMARY:" + title,
                    "BEGIN:VALARM",
                    "ACTION:DISPLAY",
                    "TRIGGER:-PT15M",
                    "DESCRIPTION:Flowerie",
                    "END:VALARM",
                    "END:VEVENT",
                ]
            )
    lines.append("END:VCALENDAR")
    folded = []
    for line in lines:
        part = ""
        for char in line:
            if len((part + char).encode()) > 75:
                folded.append(part)
                part = " "
            part += char
        folded.append(part)
    return ("\r\n".join(folded) + "\r\n").encode()
