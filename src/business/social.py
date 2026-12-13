"""Account desk policies. Inbound messages stay in the inbox, with no cross-room search."""

import json
import re
import time
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from uuid import uuid4

from src.identity.session import SessionKey

SCENES = {"qq": {"group"}, "wechat": {"private", "group"}, "instagram": {"private"}, "feishu": {"group"}}


def check(ok, reason="invalid"):
    if not ok:
        raise ValueError(reason)


def clean(text, limit=1200):
    text = text.strip()
    check(0 < len(text) <= limit and "\0" not in text and "[cq:" not in text.casefold())
    return text


def questions(messages):
    groups = defaultdict(list)
    for m in reversed(messages):
        text = unicodedata.normalize("NFKC", m["text"]).strip()
        if text.endswith("?") or re.search("怎么|如何|请问|为什么|哪里|能否|什么时候|吗$", text):
            key = re.sub(r"[\s?。！!]+", "", text.casefold())
            if key:
                groups[key].append(m)
    return sorted(groups.values(), key=len, reverse=True)


def minutes(selected):
    # Only explicit statements are promoted to decisions or assignments.
    def category(line):
        if re.search("待办|负责人|截止|TODO|action item", line, re.I):
            return "todo"
        if re.search("决定|决议|已确认|结论|decision", line, re.I):
            return "decision"
        return "memo"

    return [(category(m["text"]), m) for m in reversed(selected)]


@dataclass
class Snapshot:
    key: SessionKey
    version: int
    actor: str
    changed: int
    data: dict
    messages: list
    receipt: str

    @property
    def head(self):
        return self.messages[0]["message_id"] if self.messages else ""

    @property
    def state(self):
        return self.data.get("state", "open")

    def sources(self):
        ids = self.data.get("sources", [])
        return [m for m in self.messages if m["message_id"] in ids]

    def valid(self):
        return (
            len(self.sources()) == len(self.data.get("sources", []))
            and self.head == self.data.get("head")
            and bool(self.head)
        )


def guard(repo, platform, key):
    """Generation fence even if a takeover was released while the model ran."""
    if not repo or platform not in {"wechat", "instagram"} or not key:
        return 0
    with repo.transaction() as conn:
        row = conn.execute(
            "SELECT version,payload FROM business_desks WHERE platform=? AND session_key=?", (platform, key.composite())
        ).fetchone()
    if not row:
        return 0
    if json.loads(row[1]).get("state") in {"manual", "taken"}:
        return None
    return row[0]


class Desk:
    def __init__(self, repo, platform, account, clock=time.time):
        check(platform in SCENES)
        self.repo, self.platform, self.account, self.clock = repo, platform, account, clock

    def read(self, composite):
        key = SessionKey.from_composite(composite)
        check(key.account_id == self.account and key.conversation_type in SCENES[self.platform])
        with self.repo.transaction() as conn:
            check(self.repo.get_session(key), "stale")
            row = conn.execute(
                "SELECT * FROM business_desks WHERE platform=? AND session_key=?", (self.platform, composite)
            ).fetchone()
            messages = [
                dict(m)
                for m in conn.execute(
                    """SELECT message_id,text,content_type,created_at FROM business_messages
                WHERE account_id=? AND session_key=? AND direction='inbound' AND event_kind IN ('message','')
                ORDER BY created_at DESC,rowid DESC LIMIT 80""",
                    (self.account, composite),
                )
            ]
            data = json.loads(row["payload"]) if row else {}
            op = self.repo.get_operation(data["op"]) if data.get("op") else None
            result = Snapshot(
                key,
                row["version"] if row else 0,
                row["actor"] if row else "",
                row["changed"] if row else 0,
                data,
                messages,
                (op.status if op else "unknown") if data.get("op") else "",
            )
            if self.platform == "instagram" and result.state == "resolved" and result.head != data.get("closed_at"):
                data.update(state="open", owner="", draft="")
            return result

    def page(self, index, mode):
        kinds = sorted(SCENES[self.platform])
        flt = ",".join("?" for _ in kinds)
        # Filter before paging. New inbound messages reopen finished Instagram conversations.
        state = """CASE WHEN d.platform='instagram' AND json_extract(d.payload,'$.state')='resolved'
             AND json_extract(d.payload,'$.closed_at') IS NOT (SELECT message_id FROM business_messages m
             WHERE m.session_key=s.session_key AND m.account_id=s.account_id AND direction='inbound'
             AND event_kind IN ('message','') ORDER BY created_at DESC,m.rowid DESC LIMIT 1)
             THEN 'open' ELSE coalesce(json_extract(d.payload,'$.state'),'open') END"""
        with self.repo.transaction() as conn:
            rows = conn.execute(
                f"""SELECT s.session_key,{state} AS mode FROM business_sessions s
                LEFT JOIN business_desks d ON s.session_key=d.session_key AND d.platform=?
                WHERE s.account_id=? AND s.conversation_type IN ({flt}) AND (?='all' OR ({state})=?)
                ORDER BY s.last_active_at DESC,s.session_key LIMIT 13 OFFSET ?""",
                (self.platform, self.account, *kinds, mode, mode, index * 12),
            ).fetchall()
            return [self.read(r[0]) for r in rows[:12]], len(rows) > 12

    def apply(self, actor, proof, form):
        with self.repo.transaction() as conn:
            s = self.read(proof["room"])
            check(proof["rev"] == s.version and proof["head"] == s.head, "stale")
            check(s.receipt != "unknown", "unknown")
            d = s.data
            previous = d.get("history", [])
            action = proof["action"]
            now = int(self.clock())
            send = None
            if action.startswith("work_"):
                from .projects import change
                change(self.platform, s, actor, now, proof, form)
            elif action == "send":
                check(s.valid() and d.get("draft") and not s.receipt, "stale")
                check(form.get("consent") == "yes" and not s.key.scope_extra)
                if self.platform == "instagram":
                    check(s.state == "taken" and d.get("owner") == actor, "owner")
                elif self.platform == "wechat":
                    check(s.state == "manual")
                d["op"] = "bizop_" + uuid4().hex[:12]
                send = (s.key, clean(d["draft"]), d["op"], s.version)
            elif self.platform == "wechat":
                if action == "take":
                    check(s.state == "open")
                    d.update(state="manual", owner=actor)
                elif action == "resume":
                    check(s.state == "manual")
                    check(form.get("confirm") == "yes")
                    projects = d.get("projects", [])
                    d.clear()
                    d["projects"] = projects
                elif action == "follow":
                    check(s.state == "manual")
                    due = int(form.get("hours", 0))
                    check(due in (1, 4, 24, 72))
                    d.update(note=clean(form.get("note", ""), 240), due=now + 3600 * due)
                elif action == "save":
                    check(s.state == "manual")
                    self.save(s, form, [s.head])
                else:
                    raise ValueError("invalid")
            elif self.platform == "instagram":
                if action == "claim":
                    check(s.state == "open")
                    d.update(state="taken", owner=actor)
                elif action == "release":
                    check(s.state == "taken" and (actor == d["owner"] or form.get("override") == "yes"), "owner")
                    d.update(state="open", owner="")
                else:
                    check(s.state == "taken" and d["owner"] == actor, "owner")
                    if action == "save":
                        self.save(s, form, [s.head])
                    elif action == "resolve":
                        check(form.get("confirm") == "yes")
                        d.update(state="resolved", closed_at=s.head, owner="", draft="")
                    else:
                        raise ValueError("invalid")
            elif self.platform == "feishu":
                if action == "collect":
                    ids = list(dict.fromkeys(form.getall("source", [])))
                    check(
                        1 <= len(ids) <= 12 and set(ids) <= {m["message_id"] for m in s.messages if m["text"].strip()}
                    )
                    projects = d.get("projects", [])
                    d.clear()
                    d.update(sources=ids, state="selected", projects=projects)
                elif action == "clear":
                    projects = d.get("projects", [])
                    d.clear()
                    d["projects"] = projects
                elif action == "save":
                    check(s.sources() and len(s.sources()) == len(d["sources"]), "stale")
                    self.save(s, form, d["sources"])
                else:
                    raise ValueError("invalid")
            elif action == "answer":
                match = next((g for g in questions(s.messages) if g[0]["message_id"] == proof["question"]), None)
                check(match, "stale")
                self.save(s, form, [m["message_id"] for m in match])
                d["state"] = "review"
            elif action == "clear":
                d.clear()
            else:
                raise ValueError("invalid")
            history = d.setdefault("history", previous)
            history.append([now, actor, action])
            d["history"] = history[-10:]
            conn.execute(
                "INSERT OR REPLACE INTO business_desks(platform,session_key,version,changed,actor,payload) VALUES(?,?,?,?,?,?)",
                (self.platform, s.key.composite(), s.version + 1, now, actor, json.dumps(d, ensure_ascii=False)),
            )
            return send

    @staticmethod
    def save(s, form, ids):
        check(s.head)
        s.data.update(draft=clean(form.get("text", "")), head=s.head, sources=ids, op="")
