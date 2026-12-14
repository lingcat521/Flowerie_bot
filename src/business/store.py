"""Durable work items. The same compare-and-swap and history transaction runs on both databases."""

import hashlib
import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace

from src.identity.session import SessionKey


@dataclass(frozen=True)
class Room:
    lane: str
    session: SessionKey

    def key(self):
        return json.dumps([self.lane, self.session.composite()], ensure_ascii=False)

    @classmethod
    def parse(cls, value):
        lane, session = json.loads(value)
        return cls(lane, SessionKey.from_composite(session))


def fingerprint(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True)
class Item:
    room: Room
    uid: str
    kind: str
    owner: str
    state: str
    version: int
    changed: int
    due: int
    expires: int
    data: dict

    @classmethod
    def read(cls, row):
        return cls(Room.parse(row[0]), *row[1:-1], json.loads(row[-1])) if row else None


_FIELDS = "room,uid,kind,owner,state,version,changed,due,expires,payload"
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS flowerie_facts(
        uid TEXT PRIMARY KEY, owner TEXT NOT NULL, source TEXT NOT NULL, slot TEXT NOT NULL,
        body TEXT NOT NULL, protected INTEGER NOT NULL, written DOUBLE PRECISION NOT NULL,
        status TEXT NOT NULL, replaced_by TEXT, event TEXT UNIQUE)""",
    "CREATE INDEX IF NOT EXISTS flowerie_facts_version ON flowerie_facts(owner,slot,status,written)",
    "CREATE UNIQUE INDEX IF NOT EXISTS flowerie_facts_live ON flowerie_facts(owner,slot) WHERE status='current'",
    """CREATE TABLE IF NOT EXISTS flowerie_fact_access(
        owner TEXT NOT NULL, uid TEXT NOT NULL, accessed DOUBLE PRECISION NOT NULL,
        count INTEGER NOT NULL, PRIMARY KEY(owner,uid))""",
    """CREATE TABLE IF NOT EXISTS flowerie_fact_sources(
        uid TEXT PRIMARY KEY, source TEXT NOT NULL DEFAULT 'legacy')""",
    """CREATE TABLE IF NOT EXISTS flowerie_mentions(
        account TEXT NOT NULL, external_id TEXT NOT NULL, text TEXT NOT NULL,
        created DOUBLE PRECISION NOT NULL, author TEXT NOT NULL DEFAULT '',
        PRIMARY KEY(account,external_id))""",
    "CREATE INDEX IF NOT EXISTS flowerie_mentions_recent ON flowerie_mentions(account,created)",
    """CREATE TABLE IF NOT EXISTS flowerie_members(
        id TEXT PRIMARY KEY, person TEXT NOT NULL, lane TEXT NOT NULL, platform TEXT NOT NULL,
        account TEXT NOT NULL, actor TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS flowerie_member_person ON flowerie_members(person)",
    """CREATE TABLE IF NOT EXISTS flowerie_work(
        room TEXT NOT NULL, uid TEXT NOT NULL, kind TEXT NOT NULL, owner TEXT NOT NULL,
        state TEXT NOT NULL, version INTEGER NOT NULL, changed BIGINT NOT NULL, due BIGINT NOT NULL,
        expires BIGINT NOT NULL, payload TEXT NOT NULL, source TEXT NOT NULL,
        PRIMARY KEY(room,uid), UNIQUE(room,source))""",
    """CREATE TABLE IF NOT EXISTS flowerie_changes(
        room TEXT NOT NULL, uid TEXT NOT NULL, version INTEGER NOT NULL, changed BIGINT NOT NULL,
        actor TEXT NOT NULL, reason TEXT NOT NULL, state TEXT NOT NULL,
        PRIMARY KEY(room,uid,version),
        FOREIGN KEY(room,uid) REFERENCES flowerie_work(room,uid) ON DELETE CASCADE)""",
    "CREATE INDEX IF NOT EXISTS flowerie_ready ON flowerie_work(kind,state,due)",
    "CREATE INDEX IF NOT EXISTS flowerie_recent ON flowerie_work(room,kind,changed)",
    "CREATE INDEX IF NOT EXISTS flowerie_expiry ON flowerie_work(expires)",
)


class Store:
    def __init__(self, path, *, postgres=False):
        self.pg = postgres
        self.lock = threading.RLock()
        if postgres:
            from psycopg_pool import ConnectionPool

            self.pool = ConnectionPool(path, min_size=1, max_size=3, open=False)
            self.pool.open(wait=True, timeout=10)
        else:
            self.db = sqlite3.connect(path, timeout=5, check_same_thread=False)
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("PRAGMA journal_mode=WAL")
        try:
            with self.transaction() as sql:
                for statement in _SCHEMA:
                    sql(statement)
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.pg:
            self.pool.close()
        else:
            with self.lock:
                self.db.close()

    @contextmanager
    def transaction(self, *, write=True):
        if self.pg:
            with self.pool.connection() as conn, conn.transaction():
                yield lambda query, args=(): conn.execute(query.replace("?", "%s"), args)
        else:
            with self.lock, self.db:
                if write:
                    self.db.execute("BEGIN IMMEDIATE")
                yield self.db.execute

    @staticmethod
    def _audit(sql, item, actor, reason):
        sql(
            "INSERT INTO flowerie_changes(room,uid,version,changed,actor,reason,state) VALUES(?,?,?,?,?,?,?)",
            (item.room.key(), item.uid, item.version, item.changed, actor, reason, item.state),
        )

    def create(self, room, kind, owner, state, data, now, *, source=None, due=0, ttl=2592000, cap=0, actor=None):
        """A stable upstream id gives a stable create result even after restart."""
        key = room.key()
        uid = uuid.uuid4().hex[:12]
        token = fingerprint(kind, owner, str(source) if source is not None else uid)
        item = Item(room, uid, kind, owner, state, 1, now, due, now + ttl, data)
        with self.transaction() as sql:
            if cap:
                if self.pg:
                    sql("SELECT pg_advisory_xact_lock(hashtext(?))", (key + kind + owner,))
                previous = sql(
                    f"SELECT {_FIELDS} FROM flowerie_work WHERE room=? AND source=? AND expires>?",
                    (key, token, now),
                ).fetchone()
                if previous:
                    return Item.read(previous), False
                count = sql(
                    """SELECT count(*) FROM flowerie_work
                    WHERE room=? AND kind=? AND owner=? AND state=? AND expires>?""",
                    (key, kind, owner, state, now),
                ).fetchone()[0]
                if count >= cap:
                    raise ValueError("同类未结束记录已达上限，请先清理。")
            # 清除同一 source 的过期占位行，避免 UNIQUE(room, source) 阻止重建
            sql("DELETE FROM flowerie_work WHERE room=? AND source=? AND expires<=?",
                (key, token, now))
            inserted = sql(
                f"""INSERT INTO flowerie_work({_FIELDS},source)
                VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(room,source) DO NOTHING""",
                (key, uid, kind, owner, state, 1, now, due, now + ttl, json.dumps(data, ensure_ascii=False), token),
            ).rowcount
            if not inserted:
                return Item.read(
                    sql(f"SELECT {_FIELDS} FROM flowerie_work WHERE room=? AND source=?", (key, token)).fetchone()
                ), False
            self._audit(sql, item, actor or owner, "create")
            return item, True

    def get(self, room, uid, now):
        with self.transaction(write=False) as sql:
            return Item.read(
                sql(
                    f"SELECT {_FIELDS} FROM flowerie_work WHERE room=? AND uid=? AND expires>?", (room.key(), uid, now)
                ).fetchone()
            )

    def items(self, room, kind, now, *, state=None, owner=None, limit=30):
        query = f"SELECT {_FIELDS} FROM flowerie_work WHERE room=? AND kind=? AND expires>?"
        args = [room.key(), kind, now]
        for field, value in (("owner", owner), ("state", state)):
            if value is not None:
                query += f" AND {field}=?"
                args.append(value)
        query += " ORDER BY changed DESC,uid DESC LIMIT ?"
        with self.transaction(write=False) as sql:
            return [Item.read(row) for row in sql(query, (*args, min(200, max(1, limit))))]

    def change(self, item, state, actor, reason, now, *, data=None, due=None):
        """A stale reader cannot revive a cancelled task or claim the same delivery twice."""
        updated = replace(
            item,
            state=state,
            version=item.version + 1,
            changed=now,
            due=item.due if due is None else due,
            data=item.data if data is None else data,
        )
        with self.transaction() as sql:
            if not sql(
                """UPDATE flowerie_work SET state=?,version=?,changed=?,due=?,payload=?
                       WHERE room=? AND uid=? AND version=? AND state=? AND expires>?""",
                (
                    state,
                    updated.version,
                    now,
                    updated.due,
                    json.dumps(updated.data, ensure_ascii=False),
                    item.room.key(),
                    item.uid,
                    item.version,
                    item.state,
                    now,
                ),
            ).rowcount:
                return None
            self._audit(sql, updated, actor, reason)
            return updated

    def history(self, room, uid):
        with self.transaction(write=False) as sql:
            return sql(
                """SELECT version,changed,actor,reason,state FROM flowerie_changes
                WHERE room=? AND uid=? ORDER BY version""",
                (room.key(), uid),
            ).fetchall()

    def ready(self, now, limit=32):
        with self.transaction(write=False) as sql:
            return [
                Item.read(row)
                for row in sql(
                    f"""SELECT {_FIELDS} FROM flowerie_work
                    WHERE kind='task' AND state='open' AND due>0 AND due<=? AND expires>?
                    ORDER BY due,uid LIMIT ?""",
                    (now, now, limit),
                )
            ]

    def purge(self, now):
        with self.transaction() as sql:
            sql("DELETE FROM flowerie_work WHERE expires<=?", (now,))

    def delete(self, item):
        with self.transaction() as sql:
            return bool(
                sql(
                    "DELETE FROM flowerie_work WHERE room=? AND uid=? AND version=?",
                    (item.room.key(), item.uid, item.version),
                ).rowcount
            )
