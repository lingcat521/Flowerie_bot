"""Local, room-scoped workflows. No transport calls or implicit publishing."""

import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from .social import check, clean, minutes

KINDS = {
    "wechat": ("promise", "birthday", "preference", "reconnect"),
    "instagram": ("post", "story", "reel", "collab"),
    "feishu": ("task", "decisionLog", "meeting", "risk"),
}
STEPS = {
    "wechat": ("planned", "contacting", "finished"),
    "instagram": ("idea", "checking", "ready", "finished"),
    "feishu": ("planned", "working", "finished"),
}
ZONE = timezone(timedelta(hours=8))


def values(pid, form):
    kind = form["kind"]
    check(kind in KINDS[pid])
    date = form.get("when", "")
    due = 0
    if date:
        dt = datetime.strptime(date, "%Y-%m-%dT%H:%M")
        check(1971 <= dt.year <= 9998)
        due = int(dt.replace(tzinfo=ZONE).timestamp())
    detail = form.get("detail", "").strip()
    extra = form.get("extra", "").strip()
    if extra:
        extra = clean(extra, 180)
        if pid == "instagram":
            tags = {}
            for word in extra.replace(",", " ").replace("，", " ").split():
                tag = word.lstrip("#")
                check(tag and tag.replace("_", "a").isalnum())
                tags.setdefault(tag.casefold(), "#" + tag)
            extra = " ".join(tags.values())
            check(len(extra) <= 180)
    return dict(
        kind=kind, title=clean(form["title"], 100), due=due, extra=extra, detail=clean(detail) if detail else ""
    )


def change(pid, s, actor, now, proof, form):
    check(pid in KINDS)
    if pid == "instagram":
        check(s.state == "taken" and s.data.get("owner") == actor, "owner")
    items = s.data.setdefault("projects", [])
    steps = STEPS[pid]
    op = proof["action"]

    def insert(fields, source=""):
        check(len(items) < 60)
        items.append(dict(**fields, uid=uuid4().hex, source=source, step=0, created=now, changed=now, by=actor))

    if op == "work_add":
        insert(values(pid, form))
        return
    if op == "work_import":
        check(pid == "feishu" and s.sources() and len(s.sources()) == len(s.data["sources"]), "stale")
        known = {i["source"] for i in items}
        for tag, msg in minutes(s.sources()):
            if tag == "memo" or msg["message_id"] in known:
                continue
            insert(
                dict(kind="task" if tag == "todo" else "decisionLog", title=clean(msg["text"][:100]), detail="", due=0),
                msg["message_id"],
            )
        check(any(i["source"] and i["source"] not in known for i in items))
        return
    item = next((i for i in items if i["uid"] == proof["uid"]), None)
    check(item, "stale")
    done = item["step"] == len(steps) - 1
    check(item.get("notice") != "sending", "unknown")
    if op == "work_arm":
        check(
            pid in ("wechat", "feishu")
            and not s.key.scope_extra
            and not done
            and item["due"] > now
            and form.get("confirm") == "yes"
            and not item.get("notice")
        )
        item["notice"] = "armed"
        item.pop("retry",None)
    elif op == "work_disarm":
        check(item.get("notice") == "armed")
        item.pop("notice")
    elif op == "work_edit":
        check(not done)
        item.pop("notice", None)
        item.update(values(pid, form))
        if pid == "instagram":
            item["step"] = 0
    elif op == "work_next":
        check(not done)
        if pid == "instagram":
            check(item["detail"])
        item["step"] += 1
        if item["step"] == len(steps) - 1:
            item.pop("notice", None)
        if item["kind"] == "birthday" and item["due"] and item["step"] == 2:
            dt = datetime.fromtimestamp(item["due"], ZONE)
            year = max(dt.year + 1, datetime.fromtimestamp(now, ZONE).year)
            while year <= 9998:
                try:
                    nxt = int(dt.replace(year=year).timestamp())
                except ValueError:
                    year += 1
                    continue
                if nxt > now:
                    item.update(due=nxt, step=0)
                    break
                year += 1
    elif op == "work_reset":
        item.pop("notice", None)
        item["step"] = 0
    elif op == "work_remove":
        check(form.get("confirm") == "yes")
        items.remove(item)
    else:
        raise ValueError("invalid")
    item.update(changed=now, by=actor)


def agenda(desk):
    with desk.repo.transaction() as conn:
        rows = conn.execute(
            """
            SELECT s.session_key, j.value FROM business_sessions s
            JOIN business_desks d ON d.session_key=s.session_key
            JOIN json_each(d.payload,'$.projects') j
            WHERE s.account_id=? AND d.platform=? AND json_extract(j.value,'$.step') < ?
            ORDER BY nullif(json_extract(j.value,'$.due'),0) ASC NULLS LAST,
                     json_extract(j.value,'$.changed') DESC LIMIT 12
        """,
            (desk.account, desk.platform, len(STEPS[desk.platform]) - 1),
        )
        return [(r[0], json.loads(r[1])) for r in rows]
