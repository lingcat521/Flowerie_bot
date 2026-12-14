"""Cross-platform media sharing with explicit origin and privacy gates.

An asset is registered once with its origin (platform, account, room) and a
content hash. Sharing creates a reference, never a copy of the bytes: the record
says "this asset may be used in these rooms".

Privacy is enforced here rather than in the caller: an asset marked private can
only be shared to a private room of the same owner, and the reason is returned
so the UI can explain the refusal instead of silently hiding a button.
"""

from __future__ import annotations

import base64
import hashlib
import time
from dataclasses import dataclass

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS flowerie_media(
        aid TEXT PRIMARY KEY, digest TEXT NOT NULL, kind TEXT NOT NULL,
        origin_platform TEXT NOT NULL, origin_account TEXT NOT NULL,
        origin_room TEXT NOT NULL, name TEXT NOT NULL, private INTEGER NOT NULL,
        created DOUBLE PRECISION NOT NULL, content TEXT NOT NULL DEFAULT '')""",
    "CREATE INDEX IF NOT EXISTS flowerie_media_digest ON flowerie_media(digest)",
    """CREATE TABLE IF NOT EXISTS flowerie_media_shares(
        aid TEXT NOT NULL, platform TEXT NOT NULL, account TEXT NOT NULL,
        room TEXT NOT NULL, private_room INTEGER NOT NULL, created DOUBLE PRECISION NOT NULL,
        PRIMARY KEY(aid, platform, account, room))""",
    "CREATE INDEX IF NOT EXISTS flowerie_media_share_room ON flowerie_media_shares(platform, account, room)",
)


def digest_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:32]


@dataclass(frozen=True)
class Media:
    aid: str
    digest: str
    kind: str
    origin_platform: str
    origin_account: str
    origin_room: str
    name: str
    private: bool
    created: float


@dataclass(frozen=True)
class ShareResult:
    ok: bool
    reason: str

    @property
    def refused(self) -> bool:
        return not self.ok


class MediaLibrary:
    """Register assets and share references across platforms."""

    def __init__(self, store, clock=time.time):
        self.store, self.clock = store, clock
        with self.store.transaction() as sql:
            for statement in _SCHEMA:
                sql(statement)
            self._ensure_content_column(sql)

    def _ensure_content_column(self, sql) -> None:
        """升级旧库：补 content 列（新库 CREATE TABLE 已含）。"""
        if getattr(self.store, "pg", False):
            sql("ALTER TABLE flowerie_media ADD COLUMN IF NOT EXISTS content TEXT NOT NULL DEFAULT ''")
            return
        try:
            cols = {row[1] for row in sql("PRAGMA table_info(flowerie_media)").fetchall()}
        except Exception:  # noqa: BLE001
            return
        if "content" not in cols:
            sql("ALTER TABLE flowerie_media ADD COLUMN content TEXT NOT NULL DEFAULT ''")

    @staticmethod
    def _media_from_row(row) -> Media:
        return Media(aid=row[0], digest=row[1], kind=row[2], origin_platform=row[3],
                     origin_account=row[4], origin_room=row[5], name=row[6],
                     private=bool(row[7]), created=float(row[8] or 0))

    def register(self, data: bytes, *, kind: str, origin_platform: str,
                 origin_account: str, origin_room: str, name: str = "",
                 private: bool = False, aid: str = "") -> Media:
        if not data:
            raise ValueError("empty media")
        digest = digest_of(data)
        stamp = float(self.clock())
        record = Media(
            aid=aid or digest[:16], digest=digest, kind=str(kind or "file"),
            origin_platform=str(origin_platform), origin_account=str(origin_account),
            origin_room=str(origin_room), name=str(name or "")[:200],
            private=bool(private), created=stamp,
        )
        content = base64.b64encode(data).decode("ascii")
        with self.store.transaction() as sql:
            existing = sql(
                """SELECT aid,digest,kind,origin_platform,origin_account,origin_room,
                          name,private,created FROM flowerie_media WHERE aid=?""",
                (record.aid,),
            ).fetchone()
            if existing:
                old = self._media_from_row(existing)
                # 同内容再登记绝不能覆盖别人的归属或把私密降级成普通。
                if (old.origin_platform, old.origin_account) != (
                        record.origin_platform, record.origin_account):
                    return old
                keep_private = bool(old.private or record.private)
                sql(
                    "UPDATE flowerie_media SET digest=?,kind=?,name=?,private=?,content=? WHERE aid=?",
                    (record.digest, record.kind, record.name or old.name,
                     1 if keep_private else 0, content, old.aid),
                )
                return Media(aid=old.aid, digest=record.digest, kind=record.kind,
                             origin_platform=old.origin_platform, origin_account=old.origin_account,
                             origin_room=old.origin_room, name=record.name or old.name,
                             private=keep_private, created=old.created)
            sql(
                """INSERT INTO flowerie_media
                   (aid,digest,kind,origin_platform,origin_account,origin_room,name,private,created,content)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (record.aid, record.digest, record.kind, record.origin_platform,
                 record.origin_account, record.origin_room, record.name,
                 int(record.private), record.created, content),
            )
        return record

    def get(self, aid: str) -> Media | None:
        with self.store.transaction(write=False) as sql:
            row = sql(
                """SELECT aid,digest,kind,origin_platform,origin_account,origin_room,
                          name,private,created FROM flowerie_media WHERE aid=?""",
                (str(aid),),
            ).fetchone()
        return self._media_from_row(row) if row else None

    def content(self, aid: str) -> bytes | None:
        """Return stored bytes for one asset (None if absent)."""
        with self.store.transaction(write=False) as sql:
            row = sql("SELECT content FROM flowerie_media WHERE aid=?", (str(aid),)).fetchone()
        if not row or not row[0]:
            return None
        try:
            return base64.b64decode(str(row[0]))
        except Exception:  # noqa: BLE001
            return None

    def share(self, aid: str, *, platform: str, account: str, room: str,
              private_room: bool) -> ShareResult:
        """Share a reference. Refusals carry a stable reason for the UI."""
        media = self.get(aid)
        if media is None:
            return ShareResult(False, "unknown_asset")
        if media.private and not private_room:
            return ShareResult(False, "private_asset_needs_private_room")
        if media.private and (str(account) != media.origin_account
                              or str(platform) != media.origin_platform):
            return ShareResult(False, "private_asset_cross_account")
        stamp = float(self.clock())
        with self.store.transaction() as sql:
            sql(
                """INSERT INTO flowerie_media_shares
                   (aid,platform,account,room,private_room,created) VALUES(?,?,?,?,?,?)
                   ON CONFLICT(aid,platform,account,room) DO UPDATE SET
                     private_room=excluded.private_room, created=excluded.created""",
                (media.aid, str(platform), str(account), str(room),
                 int(bool(private_room)), stamp),
            )
        return ShareResult(True, "shared")

    def shared_with(self, platform: str, account: str, room: str) -> list:
        """Assets visible in one room, with their origin for attribution."""
        with self.store.transaction(write=False) as sql:
            rows = sql(
                """SELECT m.aid,m.kind,m.name,m.origin_platform,m.origin_account,m.private
                   FROM flowerie_media_shares s JOIN flowerie_media m ON m.aid=s.aid
                   WHERE s.platform=? AND s.account=? AND s.room=? ORDER BY m.created DESC""",
                (str(platform), str(account), str(room)),
            ).fetchall()
        return [{"aid": r[0], "kind": r[1], "name": r[2], "origin_platform": r[3],
                 "origin_account": r[4], "private": bool(r[5])} for r in rows]

    def revoke(self, aid: str, *, platform: str, account: str, room: str) -> bool:
        with self.store.transaction() as sql:
            rows = sql(
                """DELETE FROM flowerie_media_shares
                   WHERE aid=? AND platform=? AND account=? AND room=?""",
                (str(aid), str(platform), str(account), str(room)),
            ).rowcount
        return bool(rows)

    def find_by_digest(self, digest: str) -> list:
        with self.store.transaction(write=False) as sql:
            rows = sql(
                "SELECT aid,kind,name,origin_platform FROM flowerie_media WHERE digest=?",
                (str(digest),),
            ).fetchall()
        return [{"aid": r[0], "kind": r[1], "name": r[2], "origin_platform": r[3]}
                for r in rows]
