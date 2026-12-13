"""One-shot, operator-approved notices, isolated from notes and imported text."""

import asyncio
import json
from uuid import uuid4

from .social import Desk
from .store import Room


def due_rows(repo, now):
    with repo.transaction() as db:
        return db.execute(
            """
        SELECT d.platform,s.account_id,s.session_key,json_extract(j.value,'$.uid')
        FROM business_desks d JOIN business_sessions s ON s.session_key=d.session_key
        JOIN json_each(d.payload,'$.projects') j
        WHERE d.platform IN ('wechat','feishu') AND (json_extract(j.value,'$.notice')='armed'
          OR (json_extract(j.value,'$.notice')='sending' AND json_extract(j.value,'$.claimed')<=?))
          AND json_extract(j.value,'$.due')<=? AND coalesce(json_extract(j.value,'$.retry'),0)<=?
        ORDER BY json_extract(j.value,'$.due') LIMIT 12""",
            (now - 300, now, now),
        ).fetchall()


def change(desk, room, uid, now, operation, receipt=None, allowed=False):
    with desk.repo.transaction() as db:
        if not db.execute(
            "SELECT 1 FROM business_sessions WHERE session_key=? AND account_id=?", (room, desk.account)
        ).fetchone():
            return
        snap = desk.read(room)
        item = next((x for x in snap.data.get("projects", []) if x["uid"] == uid), None)
        if not item:
            return
        if receipt is not None:
            if item.get("noticeOp") != operation or item.get("notice") != "sending":
                return
            item["notice"] = receipt
        elif item.get("notice") == "sending" and item.get("claimed", now) <= now - 300:
            item["notice"] = "unknown"
        elif item.get("notice") != "armed" or not 0 < item["due"] <= now or item.get("retry", 0) > now:
            return
        elif now - item["due"] > 43200:
            item["notice"] = "missed"
        elif not allowed or snap.key.scope_extra or snap.receipt == "unknown":
            item["retry"] = now + 300
        else:
            item.update(notice="sending", noticeOp=operation, claimed=now)
        db.execute(
            "UPDATE business_desks SET payload=?,version=version+1 WHERE platform=? AND session_key=?",
            (json.dumps(snap.data, ensure_ascii=False), desk.platform, room),
        )
        if receipt is None and item["notice"] == "sending":
            return Room("multi", snap.key), item["title"]


async def tick(flow, now):
    if flow.business_repo is None or flow.reminders.quiet(now):
        return
    for pid, aid, room, uid in await asyncio.to_thread(due_rows, flow.business_repo, now):
        now = int(flow.clock()) if hasattr(flow,"clock") else now
        if flow.reminders.quiet(now):
            return
        desk = Desk(flow.business_repo, pid, aid)
        from src.identity.session import SessionKey

        target = Room("multi", SessionKey.from_composite(room))
        rt = flow.runtimes.get(aid)
        allowed = getattr(rt, "platform_id", None) == pid and flow.allowed(target)
        op = "bizop_" + uuid4().hex[:12]
        claim = change(desk, room, uid, now, op, allowed=allowed)
        if not claim:
            continue
        target, title = claim
        try:
            status = await asyncio.wait_for(flow.deliver(target, "事项提醒 · " + title, op), 20)
        except Exception:
            status = "unknown"
        change(desk, room, uid, now, op, status if status in ("accepted", "failed") else "unknown")
