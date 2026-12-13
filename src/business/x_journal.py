"""Durable account-local X records on the workflow SQLite/PostgreSQL store."""

import json
import time
from contextlib import contextmanager
from uuid import uuid4

from src.business.store import fingerprint


class XError(ValueError):
    """Stable, non-sensitive reason for operators."""


def uid():
    return uuid4().hex[:20]


def require(condition, code="invalid"):
    if not condition:
        raise XError(code)


class Journal:
    def __init__(self, store, clock=time.time):
        self.store, self.clock = store, clock
        with store.transaction() as sql:
            sql("""CREATE TABLE IF NOT EXISTS flowerie_x (
                account TEXT NOT NULL, kind TEXT NOT NULL, key_id TEXT NOT NULL,
                rev BIGINT NOT NULL, changed BIGINT NOT NULL, data TEXT NOT NULL,
                PRIMARY KEY(account,kind,key_id))""")
            sql("CREATE INDEX IF NOT EXISTS flowerie_x_recent ON flowerie_x(account,kind,changed)")
            sql("""CREATE TABLE IF NOT EXISTS flowerie_x_usage(
                account TEXT NOT NULL, day BIGINT NOT NULL, endpoint TEXT NOT NULL, calls BIGINT NOT NULL,
                PRIMARY KEY(account,day,endpoint))""")

    @contextmanager
    def tx(self, aid):
        with self.store.transaction() as sql:
            if self.store.pg:
                sql("SELECT pg_advisory_xact_lock(hashtext(?))", ("flowerie_x:" + aid,))
            yield Ledger(aid, sql, int(self.clock()))

    def get(self, aid, kind, key="main"):
        with self.store.transaction(write=False) as sql:
            return Ledger(aid, sql, int(self.clock())).get(kind, key)

    def rows(self, aid, kind, limit=100, offset=0):
        with self.store.transaction(write=False) as sql:
            return Ledger(aid, sql, int(self.clock())).rows(kind, limit, offset)

    def usage(self, aid):
        with self.store.transaction(write=False) as sql:
            return dict(
                sql(
                    "SELECT endpoint,calls FROM flowerie_x_usage WHERE account=? AND day=?",
                    (aid, int(self.clock()) // 86400),
                ).fetchall()
            )

    def reserve(self, aid, endpoint, account_cap, app_cap):
        day = int(self.clock()) // 86400
        model = endpoint == "model"
        clause = "endpoint='model'" if model else "endpoint<>'model'"
        # A global lock protects the shared ceiling across workers, even on a fresh day.
        with self.tx("@usage") as t:
            for owner, cap in ((aid, account_cap), ("@app", app_cap)):
                count = t.sql(
                    f"SELECT coalesce(sum(calls),0) FROM flowerie_x_usage WHERE account=? AND day=? AND {clause}",
                    (owner, day),
                ).fetchone()[0]
                require(count < cap, "budget")
                t.sql(
                    """INSERT INTO flowerie_x_usage(account,day,endpoint,calls) VALUES(?,?,?,1)
                    ON CONFLICT(account,day,endpoint) DO UPDATE SET calls=flowerie_x_usage.calls+1""",
                    (owner, day, endpoint),
                )


class Ledger:
    def __init__(self, aid, sql, now):
        self.aid, self.sql, self.now = aid, sql, now

    @staticmethod
    def decode(row):
        return dict(json.loads(row[3]), key=row[0], rev=row[1], changed=row[2]) if row else None

    def get(self, kind, key="main"):
        return self.decode(
            self.sql(
                "SELECT key_id,rev,changed,data FROM flowerie_x WHERE account=? AND kind=? AND key_id=?",
                (self.aid, kind, key),
            ).fetchone()
        )

    def check(self, kind, key, rev):
        old = self.get(kind, key)
        require(old and old["rev"] == int(rev), "stale")
        return old

    def rows(self, kind, limit=None, offset=0):
        query = "SELECT key_id,rev,changed,data FROM flowerie_x WHERE account=? AND kind=? ORDER BY changed DESC,key_id DESC"
        args = [self.aid, kind]
        if limit is not None:
            query += " LIMIT ? OFFSET ?"
            args.extend([limit, offset])
        return [self.decode(row) for row in self.sql(query, args).fetchall()]

    def put(self, kind, key, data):
        payload = {k: v for k, v in data.items() if k not in ("key", "rev", "changed")}
        self.sql(
            """INSERT INTO flowerie_x(account,kind,key_id,rev,changed,data) VALUES(?,?,?,1,?,?)
                 ON CONFLICT(account,kind,key_id) DO UPDATE SET rev=flowerie_x.rev+1,
                 changed=excluded.changed,data=excluded.data""",
            (self.aid, kind, key, self.now, json.dumps(payload, ensure_ascii=False)),
        )
        return self.get(kind, key)

    def drop(self, kind, key):
        self.sql("DELETE FROM flowerie_x WHERE account=? AND kind=? AND key_id=?", (self.aid, kind, key))

    def invalidate(self, dependency, *, erase=False):
        # Dependency identifiers include type, so post IDs cannot collide with facts.
        affected = set()
        for draft in self.rows("draft"):
            if dependency in draft["deps"]:
                affected.add(draft["key"])
                if draft["state"] in {"editing", "approved", "scheduled", "partial", "retry"}:
                    draft["state"] = "stale"
                if erase:
                    draft.update(parts=[], media="", title="")
                self.put("draft", draft["key"], draft)
        if erase:
            for row in self.rows("revision"):
                if row["draft"] in affected or dependency in row.get("deps", {}):
                    self.drop("revision", row["key"])
            for row in self.rows("case"):
                if row.get("draft") in affected:
                    self.drop("case", row["key"])
        return affected

    def fact(self, title, body, source, expected):
        title, body, source = title.strip(), body.strip(), source.strip()
        require(0 < len(title) <= 60 and 0 < len(body) <= 600 and 0 < len(source) <= 240)
        key = fingerprint(title.casefold())[:20]
        prev = self.get("fact", key)
        require(
            (prev or {}).get("rev", 0) == int(expected) or (prev and prev.get("removed") and not int(expected)), "stale"
        )
        if prev:
            if not prev.get("removed"):
                self.put("past", key + "-" + str(prev["rev"]), dict(prev, written=prev["changed"], version=prev["rev"]))
            self.invalidate("fact:" + key)
        return self.put("fact", key, dict(title=title, body=body, source=source))

    def forget(self, kind, key, rev):
        require(kind in {"fact", "media", "post"})
        self.check(kind, key, rev)
        self.invalidate(kind + ":" + key, erase=True)
        if kind == "fact":
            for row in self.rows("past"):
                if row["key"].startswith(key + "-"):
                    self.drop("past", row["key"])
        if kind == "post":
            for row in self.rows("case"):
                if row.get("post") == key:
                    self.drop("case", row["key"])
        # A tombstone prevents an old cursor or a stale form resurrecting the same revision.
        self.put(kind, key, {"removed": True})
