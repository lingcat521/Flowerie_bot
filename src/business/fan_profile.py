"""Instagram fan profile built from local interaction history.

A profile is derived, never stored as free text: active hours, topic leanings and
contact cadence come from counted events, so every number on the page can be
traced back to specific interactions. Nothing here calls Instagram.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

#: A fan is "recent" if they interacted inside this window (seconds).
RECENT_WINDOW = 14 * 86400.0

#: Topic keywords per bucket. Extending the list is a data change.
TOPICS = {
    "摄影": ("照片", "拍照", "摄", "构图", "镜头", "相机", "photo"),
    "旅行": ("旅行", "旅游", "机票", "酒店", "出发", "抵达", "trip"),
    "美食": ("吃", "餐厅", "咖啡", "甜点", "好喝", "food", "coffee"),
    "穿搭": ("穿搭", "衣服", "搭配", "品牌", "outfit"),
    "宠物": ("猫", "狗", "宠物", "撸", "pet"),
    "工作": ("上班", "加班", "项目", "会议", "deadline", "work"),
    "情绪": ("开心", "难过", "累", "emo", "心情"),
}

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS flowerie_fan_events(
        id INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT NOT NULL, fan TEXT NOT NULL,
        kind TEXT NOT NULL, text TEXT NOT NULL, created DOUBLE PRECISION NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS flowerie_fan_acct ON flowerie_fan_events(account, created)",
    "CREATE INDEX IF NOT EXISTS flowerie_fan_who ON flowerie_fan_events(account, fan, created)",
)


@dataclass
class FanProfile:
    fan: str
    events: int = 0
    first_seen: float = 0.0
    last_seen: float = 0.0
    hours: dict = field(default_factory=dict)     #: 0-23 -> count
    topics: dict = field(default_factory=dict)    #: bucket -> count
    kinds: dict = field(default_factory=dict)

    @property
    def active_hours(self) -> list:
        """Top three hours by count; empty when there is no signal."""
        ranked = sorted(self.hours.items(), key=lambda kv: -kv[1])[:3]
        return [int(hour) for hour, _ in ranked if _ > 0]

    @property
    def top_topics(self) -> list:
        return [name for name, _ in sorted(self.topics.items(), key=lambda kv: -kv[1])[:3]]

    def recency_days(self, now: float | None = None) -> float:
        stamp = float(now if now is not None else time.time())
        return round(max(0.0, stamp - self.last_seen) / 86400.0, 1)

    def summary(self, now: float | None = None) -> dict:
        if now is None:
            now = getattr(self, "_now", None)
        return {
            "fan": self.fan,
            "events": self.events,
            "active_hours": self.active_hours,
            "top_topics": self.top_topics,
            "kinds": dict(self.kinds),
            "recency_days": self.recency_days(now),
        }


def classify(text: str) -> list:
    """Return every topic bucket a text touches (may be empty)."""
    body = str(text or "").lower()
    if not body:
        return []
    return [name for name, keys in TOPICS.items() if any(k in body for k in keys)]


def build(fan: str, events, tz: str = "Asia/Shanghai") -> FanProfile:
    """Fold raw events into one profile. Pure: same events give the same profile."""
    profile = FanProfile(fan=fan)
    try:
        zone = ZoneInfo(tz or "Asia/Shanghai")
    except Exception:  # noqa: BLE001 - 时区数据缺失时退回进程本地时区
        zone = None
    for event in events:
        at = float(getattr(event, "created", 0) or 0)
        if at <= 0:
            continue
        profile.events += 1
        profile.first_seen = min(profile.first_seen or at, at)
        profile.last_seen = max(profile.last_seen, at)
        hour = (datetime.fromtimestamp(at, zone).hour if zone is not None
                else time.localtime(at).tm_hour)
        profile.hours[hour] = profile.hours.get(hour, 0) + 1
        kind = str(getattr(event, "kind", "") or "message")
        profile.kinds[kind] = profile.kinds.get(kind, 0) + 1
        for bucket in classify(getattr(event, "text", "")):
            profile.topics[bucket] = profile.topics.get(bucket, 0) + 1
    return profile


class FanProfiles:
    """Record interaction events and rebuild profiles on demand."""

    def __init__(self, store, clock=time.time, tz: str = "Asia/Shanghai"):
        self.store, self.clock, self.tz = store, clock, tz
        statements = _SCHEMA
        if getattr(store, "pg", False):
            statements = tuple(s.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")
                               for s in statements)
        with self.store.transaction() as sql:
            for statement in statements:
                sql(statement)

    def record(self, account: str, fan: str, kind: str = "message",
               text: str = "", now: float | None = None) -> None:
        if not account or not fan:
            return
        stamp = float(now if now is not None else self.clock())
        with self.store.transaction() as sql:
            sql(
                """INSERT INTO flowerie_fan_events(account,fan,kind,text,created)
                   VALUES(?,?,?,?,?)""",
                (str(account), str(fan), str(kind), str(text)[:500], stamp),
            )

    def events(self, account: str, fan: str, limit: int = 2000) -> list:
        with self.store.transaction(write=False) as sql:
            rows = sql(
                """SELECT kind,text,created FROM flowerie_fan_events
                   WHERE account=? AND fan=? ORDER BY created DESC LIMIT ?""",
                (str(account), str(fan), int(limit)),
            ).fetchall()
        return [{"kind": r[0], "text": r[1], "created": r[2]} for r in rows]

    def profile(self, account: str, fan: str, now: float | None = None) -> FanProfile:
        rows = self.events(account, fan)
        events = [type("E", (), {"kind": r["kind"], "text": r["text"], "created": r["created"]})
                  for r in rows]
        profile = build(fan, events, self.tz)
        profile._now = now  # type: ignore[attr-defined] - 供 top() 传递调用方时间
        return profile

    def fans(self, account: str, limit: int = 50) -> list:
        """Fan ids ordered by most recent interaction."""
        with self.store.transaction(write=False) as sql:
            rows = sql(
                """SELECT fan, COUNT(*), MAX(created) FROM flowerie_fan_events
                   WHERE account=? GROUP BY fan ORDER BY MAX(created) DESC LIMIT ?""",
                (str(account), int(limit)),
            ).fetchall()
        return [{"fan": r[0], "events": int(r[1] or 0), "last_seen": float(r[2] or 0)}
                for r in rows]

    def top(self, account: str, limit: int = 10, now: float | None = None) -> list:
        """Most engaged fans: event count, with recency as tie-break."""
        out = []
        for row in self.fans(account, limit=200):
            profile = self.profile(account, row["fan"], now)
            out.append(profile.summary(now))
        out.sort(key=lambda item: (-item["events"], item["recency_days"]))
        return out[:limit]
