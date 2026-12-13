"""Account-local projections for the authenticated operator. Never load personal payloads."""

import json
from dataclasses import dataclass

from .agenda import Request
from .store import _FIELDS, Item, Room

PAGE_SIZE = 12
OPS = {
    ("case", "pending"): {"review": "/复核"},
    ("case", "review"): {"close": "/结案"},
    ("question", "pending"): {"answer": "/答复"},
    ("decision", "active"): {"revise": "/修订", "withdraw": "/取消"},
}


@dataclass(frozen=True)
class Desk:
    lane: str
    account: str

    def prefix(self, origin):
        # Use the canonical JSON encoding including the trailing session separator.
        return json.dumps([self.lane, f"{self.account}|{origin}|"], ensure_ascii=False)[:-2]

    def matches(self, room):
        return room.lane == self.lane and room.session.account_id == self.account

    def counts(self, store, now):
        totals = {}
        with store.transaction(write=False) as sql:
            for origin in ("group", "private"):
                prefix = self.prefix(origin)
                for kind, state, count in sql(
                    """SELECT kind,state,count(*) FROM flowerie_work
                    WHERE substr(room,1,?)=? AND expires>? AND kind IN ('task','document')
                    GROUP BY kind,state""",
                    (len(prefix), prefix, now),
                ):
                    totals[kind, state] = totals.get((kind, state), 0) + count
        return totals

    def memory(self, store):
        # Count source-local versions. Exclude the whole field if any revision is protected.
        result = {}
        with store.transaction(write=False) as sql:
            for origin in ("group", "private"):
                prefix = self.prefix(origin)
                for state, count, stamp in sql(
                    """SELECT f.status,count(*),max(f.written) FROM flowerie_facts f
                    WHERE substr(f.source,1,?)=? AND f.protected=0 AND NOT EXISTS (
                        SELECT 1 FROM flowerie_facts p
                        WHERE p.owner=f.owner AND p.slot=f.slot AND p.protected<>0)
                    GROUP BY f.status""",
                    (len(prefix), prefix),
                ):
                    result[origin, state] = (count, stamp)
        return result

    def records(self, store, now, view, page, active):
        prefix = self.prefix("group")
        kinds = "kind='case'" if view == "cases" else "kind IN ('question','decision')"
        states = "AND state IN ('active','pending','review')" if active else ""
        with store.transaction(write=False) as sql:
            rows = sql(
                f"""SELECT {_FIELDS} FROM flowerie_work WHERE substr(room,1,?)=? AND expires>?
                AND {kinds} {states} ORDER BY changed DESC,uid DESC,room LIMIT ? OFFSET ?""",
                (len(prefix), prefix, now, PAGE_SIZE + 1, page * PAGE_SIZE),
            ).fetchall()
        items = [Item.read(row) for row in rows[:PAGE_SIZE]]
        return [(x, store.history(x.room, x.uid)[-6:]) for x in items if self.matches(x.room)], len(rows) > PAGE_SIZE

    def operations(self, flow, item):
        if (
            self.lane != "default"
            or not self.matches(item.room)
            or item.room.session.conversation_type != "group"
            or not flow.allowed(item.room)
        ):
            return {}
        return OPS.get((item.kind, item.state), {})

    def apply(self, flow, room_key, uid, version, action, detail):
        room = Room.parse(room_key)
        if not self.matches(room) or room.session.conversation_type != "group":
            raise ValueError
        now = int(flow.clock())
        item = flow.store.get(room, uid, now)
        if not item or item.version != version or action not in self.operations(flow, item):
            raise ValueError
        op = self.operations(flow, item)[action]
        if action in {"answer", "revise", "close"}:
            if not 1 <= len(detail.strip()) <= 200 or "\0" in detail:
                raise ValueError
        elif detail:
            raise ValueError
        req = Request(room, "webui", f"{op} {uid} {detail}".strip(), moderator=True)
        flow.agenda.execute(req, now, expected_version=version)

    def drafts(self, flow, page):
        room = flow.editorial.room
        if self.lane != "default" or room.session.account_id != self.account:
            return [], False
        with flow.store.transaction(write=False) as sql:
            rows = sql(
                f"""SELECT {_FIELDS} FROM flowerie_work WHERE room=? AND kind='post' AND expires>?
                ORDER BY CASE WHEN state='draft' THEN 0 ELSE 1 END,changed DESC,uid DESC LIMIT ? OFFSET ?""",
                (room.key(), int(flow.clock()), PAGE_SIZE + 1, page * PAGE_SIZE),
            ).fetchall()
        return [Item.read(row) for row in rows[:PAGE_SIZE]], len(rows) > PAGE_SIZE

    def traces(self, snapshot):
        for event in reversed(snapshot):
            room = Room.parse(event["room"])
            if not self.matches(room):
                continue
            # No command arguments, actor, external IDs, pairing or memory operations.
            action = event["action"]
            if action in {"/问题", "/答复", "/决议", "/修订", "/回顾"}:
                action = "agenda"
            elif action in {"/举报", "/复核", "/结案", "/申诉", "/事件"}:
                action = "cases"
            elif action in {"/提醒", "/改期", "/完成", "/取消", "/待办", "/记录", "/事项"}:
                action = "task"
            elif action in {"/收录", "/资料", "/检索", "/对比", "/删资料"}:
                action = "document"
            elif action not in {"send", "reply", "topic", "quote", "new", "ambiguous", "follow_up"}:
                continue
            reason = event["reason"]
            if reason in {
                "handled",
                "denied",
                "invalid",
                "error",
                "accepted",
                "unknown",
                "failed",
                "candidate",
                "listen",
                "bot_cooldown",
                "user_cooldown",
                "budget",
                "sent",
                "unsent",
                "allowed",
                "business_disabled",
                "policy_off",
                "not_allowed_session",
                "no_send_capability",
                "config_error",
            }:
                yield event["at"], room.session.conversation_type, action, reason
