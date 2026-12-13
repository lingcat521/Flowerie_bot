"""Sticker usage feedback: turn send/outcome pairs into per-room preference weights.

The manager already knows *which* stickers exist and *how* to send one. What it did
not know is whether a sticker landed: was it followed by a reply, a reaction, or
silence? Without that, "personalised recommendation" can only be a random pick.

The model here is deliberately simple and explainable:

    weight = (replied + 0.6 * reacted - 1.5 * negative) / sent, decayed by age

A sticker never sent keeps weight 0 and falls back to the caller's default order.
Negative feedback is weighted harder than positive because one bad sticker costs
more than one good one.

Storage is a single table keyed by (room, name). Rows are created on first send,
so upgraded installs need no migration.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class OutcomeWeight:
    """How much each outcome moves the score. Kept public for the WebUI to explain."""

    replied: float = 1.0
    reacted: float = 0.6
    ignored: float = 0.0
    negative: float = -1.5

    def value(self, outcome: str) -> float:
        return {
            "replied": self.replied,
            "reacted": self.reacted,
            "ignored": self.ignored,
            "negative": self.negative,
        }.get(str(outcome or "").strip().lower(), 0.0)


@dataclass(frozen=True)
class StickerStat:
    """Accumulated counters for one sticker in one room."""

    name: str
    sent: int = 0
    replied: int = 0
    reacted: int = 0
    ignored: int = 0
    negative: int = 0
    updated: float = 0.0

    def weight(self, now: float, weights: OutcomeWeight | None = None,
               half_life_days: float = 60.0) -> float:
        weights = weights or OutcomeWeight()
        if self.sent <= 0:
            return 0.0
        raw = (
            weights.value("replied") * self.replied
            + weights.value("reacted") * self.reacted
            + weights.value("ignored") * self.ignored
            + weights.value("negative") * self.negative
        ) / float(self.sent)
        # Old evidence fades so a sticker that stopped working can recover.
        if self.updated > 0 and half_life_days > 0:
            age_days = max(0.0, (now - self.updated) / 86400.0)
            raw *= 0.5 ** (age_days / half_life_days)
        return raw

    def acceptance(self) -> float:
        """Share of sends that drew any positive signal, for human reading."""
        if self.sent <= 0:
            return 0.0
        return (self.replied + self.reacted) / float(self.sent)


_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS flowerie_sticker_stats(
        room TEXT NOT NULL, name TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0,
        replied INTEGER NOT NULL DEFAULT 0, reacted INTEGER NOT NULL DEFAULT 0,
        ignored INTEGER NOT NULL DEFAULT 0, negative INTEGER NOT NULL DEFAULT 0,
        updated DOUBLE PRECISION NOT NULL, PRIMARY KEY(room, name))""",
    "CREATE INDEX IF NOT EXISTS flowerie_sticker_updated ON flowerie_sticker_stats(room, updated)",
)

#: Outcomes that are attributed to the most recent send in the room.
OUTCOMES = ("replied", "reacted", "ignored", "negative")


class StickerFeedback:
    """Record sends and outcomes, then rank candidates for one room."""

    def __init__(self, store, clock=time.time):
        self.store = store
        self.clock = clock
        with self.store.transaction() as sql:
            for statement in _SCHEMA:
                sql(statement)

    def record_send(self, room: str, name: str, now: float | None = None) -> None:
        stamp = float(now if now is not None else self.clock())
        with self.store.transaction() as sql:
            sql(
                """INSERT INTO flowerie_sticker_stats(room,name,sent,updated) VALUES(?,?,1,?)
                   ON CONFLICT(room,name) DO UPDATE SET sent=sent+1, updated=excluded.updated""",
                (str(room), str(name), stamp),
            )

    def record_outcome(self, room: str, name: str, outcome: str,
                       now: float | None = None) -> bool:
        """Attribute one outcome to a sticker. Unknown outcomes are refused, not guessed."""
        column = str(outcome or "").strip().lower()
        if column not in OUTCOMES:
            raise ValueError("unknown outcome: %r" % (outcome,))
        stamp = float(now if now is not None else self.clock())
        with self.store.transaction() as sql:
            changed = sql(
                "UPDATE flowerie_sticker_stats SET %s=%s+1, updated=? WHERE room=? AND name=?"
                % (column, column),
                (stamp, str(room), str(name)),
            ).rowcount
        return bool(changed)

    def stats(self, room: str) -> list[StickerStat]:
        with self.store.transaction(write=False) as sql:
            rows = sql(
                """SELECT name,sent,replied,reacted,ignored,negative,updated
                   FROM flowerie_sticker_stats WHERE room=? ORDER BY name""",
                (str(room),),
            ).fetchall()
        return [
            StickerStat(
                name=str(row[0]), sent=int(row[1] or 0), replied=int(row[2] or 0),
                reacted=int(row[3] or 0), ignored=int(row[4] or 0),
                negative=int(row[5] or 0), updated=float(row[6] or 0.0),
            )
            for row in rows
        ]

    def last_sent(self, room: str, *, within: float, now: float | None = None):
        """Most recently sent sticker in the room, or None outside the window.

        Used to attribute an inbound reply to the sticker it answered without
        keeping per-message state in the router.
        """
        stamp = float(now if now is not None else self.clock())
        with self.store.transaction(write=False) as sql:
            row = sql(
                """SELECT name, updated FROM flowerie_sticker_stats
                   WHERE room=? ORDER BY updated DESC LIMIT 1""",
                (str(room),),
            ).fetchone()
        if not row:
            return None
        name, updated = str(row[0]), float(row[1] or 0.0)
        if updated <= 0 or (stamp - updated) > float(within):
            return None
        return name

    def rank(self, room: str, candidates, now: float | None = None) -> list:
        """Order candidates by learned weight, unknown stickers last but not dropped.

        Ties keep the caller's original order so a fresh install behaves exactly
        like the previous random pick.
        """
        stamp = float(now if now is not None else self.clock())
        known = {stat.name: stat.weight(stamp) for stat in self.stats(room)}
        order = {name: index for index, name in enumerate(candidates)}
        return sorted(
            candidates,
            key=lambda name: (-known.get(str(name), 0.0), order[str(name)]),
        )

    def summary(self, room: str, now: float | None = None) -> list:
        """Rows for the WebUI: weight, acceptance rate and sample size together."""
        stamp = float(now if now is not None else self.clock())
        return [
            {
                "name": stat.name,
                "sent": stat.sent,
                "replied": stat.replied,
                "reacted": stat.reacted,
                "ignored": stat.ignored,
                "negative": stat.negative,
                "weight": round(stat.weight(stamp), 3),
                "acceptance": round(stat.acceptance(), 3),
                "sample_ok": stat.sent >= 5,
            }
            for stat in self.stats(room)
        ]


def confidence(sent: int) -> float:
    """Sample-size confidence in (0,1); below five sends the number is noise."""
    if sent <= 0:
        return 0.0
    return round(1.0 - math.exp(-sent / 5.0), 3)
