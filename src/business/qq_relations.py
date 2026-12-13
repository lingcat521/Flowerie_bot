"""QQ group relations and mood, computed locally from the message stream.

Two questions this answers that 4.0 could not:

* who talks to whom (an interaction matrix per room), and who are the people a
  group actually revolves around;
* how the room and each person feel right now, from a small explicit lexicon.

Both are deliberately local and explainable: no model call, no external service,
no guessed numbers. A message with no recognisable sentiment contributes nothing
rather than being scored as neutral-positive filler.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

#: 记录关系时使用的非成员对端（机器人自身 / 房间整体），不进核心成员榜。
PSEUDO_PEERS = ("bot", "room")

#: Interaction kinds that count toward a relation edge.
KINDS = ("reply", "mention", "quote", "same_thread")

#: Small, explicit sentiment lexicon. Extending it is a data change, not a code
#: change; anything not listed contributes zero.
POSITIVE = (
    "开心", "高兴", "喜欢", "爱了", "好耶", "棒", "赞", "谢谢", "感谢", "太好了",
    "舒服", "期待", "厉害", "可爱", "笑死", "哈哈", "嘿嘿", "嘿嘿嘿", "nice", "good",
)
NEGATIVE = (
    "难过", "伤心", "生气", "烦", "讨厌", "难受", "累", "崩", "破防", "无语",
    "emo", "哭", "委屈", "焦虑", "失望", "恶心", "垃圾", "气死", "烦死",
)
#: Modifiers that scale the intensity of the nearest sentiment word.
AMPLIFIER = ("太", "特别", "超级", "非常", "巨", "超", "真的很", "好")
MITIGATOR = ("有点", "稍微", "一点点", "略", "还算")

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS flowerie_relations(
        room TEXT NOT NULL, src TEXT NOT NULL, dst TEXT NOT NULL, kind TEXT NOT NULL,
        hits INTEGER NOT NULL DEFAULT 0, weight DOUBLE PRECISION NOT NULL DEFAULT 0,
        updated DOUBLE PRECISION NOT NULL, PRIMARY KEY(room, src, dst, kind))""",
    "CREATE INDEX IF NOT EXISTS flowerie_rel_room ON flowerie_relations(room, updated)",
    """CREATE TABLE IF NOT EXISTS flowerie_moods(
        id INTEGER PRIMARY KEY AUTOINCREMENT, room TEXT NOT NULL, who TEXT NOT NULL,
        polarity INTEGER NOT NULL, intensity DOUBLE PRECISION NOT NULL,
        word TEXT NOT NULL, created DOUBLE PRECISION NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS flowerie_mood_room ON flowerie_moods(room, created)",
    "CREATE INDEX IF NOT EXISTS flowerie_mood_who ON flowerie_moods(room, who, created)",
)


@dataclass(frozen=True)
class Sentiment:
    polarity: int    #: +1 正向 / -1 负向 / 0 未识别
    intensity: float
    word: str


def score_sentiment(text: str) -> Sentiment:
    """Return the strongest sentiment hit in one message.

    Intensity starts at 1.0; an amplifier within three characters before the
    word raises it, a mitigator lowers it. Only one hit is reported so a long
    rant cannot drown out the actual signal in the aggregate.
    """
    body = str(text or "")
    if not body:
        return Sentiment(0, 0.0, "")
    best = Sentiment(0, 0.0, "")
    for polarity, words in ((1, POSITIVE), (-1, NEGATIVE)):
        for word in words:
            index = body.find(word)
            if index < 0:
                continue
            window = body[max(0, index - 3):index]
            intensity = 1.0
            if any(window.endswith(x) for x in AMPLIFIER):
                intensity = 1.6
            elif any(window.endswith(x) for x in MITIGATOR):
                intensity = 0.5
            if intensity > best.intensity:
                best = Sentiment(polarity, intensity, word)
    return best


class Relations:
    """Per-room interaction matrix plus mood history."""

    def __init__(self, store, clock=time.time):
        self.store, self.clock = store, clock
        with self.store.transaction() as sql:
            for statement in _SCHEMA:
                sql(statement)

    # ---------- 关系 ----------
    def record(self, room: str, src: str, dst: str, kind: str = "reply",
               weight: float = 1.0, now: float | None = None) -> None:
        """Record one interaction src -> dst. Self-interaction is ignored."""
        if not src or not dst or str(src) == str(dst):
            return
        if kind not in KINDS:
            raise ValueError("unknown interaction kind: %r" % (kind,))
        stamp = float(now if now is not None else self.clock())
        with self.store.transaction() as sql:
            sql(
                """INSERT INTO flowerie_relations(room,src,dst,kind,hits,weight,updated)
                   VALUES(?,?,?,?,1,?,?)
                   ON CONFLICT(room,src,dst,kind) DO UPDATE SET
                     hits=hits+1, weight=weight+excluded.weight, updated=excluded.updated""",
                (str(room), str(src), str(dst), kind, float(weight), stamp),
            )

    def top_pairs(self, room: str, limit: int = 10) -> list:
        with self.store.transaction(write=False) as sql:
            rows = sql(
                """SELECT src,dst,SUM(weight) AS w,SUM(hits) AS h FROM flowerie_relations
                   WHERE room=? GROUP BY src,dst ORDER BY w DESC LIMIT ?""",
                (str(room), int(limit)),
            ).fetchall()
        return [{"a": r[0], "b": r[1], "weight": round(float(r[2] or 0), 2),
                 "hits": int(r[3] or 0)} for r in rows]

    def core_members(self, room: str, limit: int = 10,
                     exclude: tuple = PSEUDO_PEERS) -> list:
        """Rank members by total interaction weight in both directions.

        机器人自身与「房间」是记录关系时的占位对端，不是成员：默认不列出来，
        否则榜单会被 "bot"/"room" 占满。与它们的互动仍然计入成员权重——
        找人聊天本身就是参与度，只是不该占一个「成员」的位置。
        """
        others = [str(x) for x in exclude]
        clause = ""
        params = [str(room), str(room)]
        if others:
            clause = " WHERE who NOT IN (%s)" % ",".join("?" * len(others))
            params.extend(others)
        params.append(int(limit))
        with self.store.transaction(write=False) as sql:
            rows = sql(
                """SELECT who, SUM(w) FROM (
                       SELECT src AS who, weight AS w FROM flowerie_relations WHERE room=?
                       UNION ALL
                       SELECT dst AS who, weight AS w FROM flowerie_relations WHERE room=?
                   )""" + clause + " GROUP BY who ORDER BY SUM(w) DESC LIMIT ?",
                tuple(params),
            ).fetchall()
        return [{"user": r[0], "weight": round(float(r[1] or 0), 2)} for r in rows]

    def between(self, room: str, a: str, b: str) -> dict:
        with self.store.transaction(write=False) as sql:
            rows = sql(
                """SELECT kind,SUM(hits),SUM(weight) FROM flowerie_relations
                   WHERE room=? AND ((src=? AND dst=?) OR (src=? AND dst=?)) GROUP BY kind""",
                (str(room), str(a), str(b), str(b), str(a)),
            ).fetchall()
        return {kind: {"hits": int(h or 0), "weight": round(float(w or 0), 2)}
                for kind, h, w in rows}

    # ---------- 情绪 ----------
    def record_mood(self, room: str, who: str, text: str,
                    now: float | None = None) -> Sentiment:
        """Score one message and persist the hit. Neutral text writes nothing."""
        hit = score_sentiment(text)
        if hit.polarity == 0:
            return hit
        stamp = float(now if now is not None else self.clock())
        with self.store.transaction() as sql:
            sql(
                """INSERT INTO flowerie_moods(room,who,polarity,intensity,word,created)
                   VALUES(?,?,?,?,?,?)""",
                (str(room), str(who), hit.polarity, hit.intensity, hit.word, stamp),
            )
        return hit

    def room_mood(self, room: str, window_seconds: float = 86400.0,
                  now: float | None = None) -> dict:
        """Weighted mood balance in the window. Empty window reports itself."""
        stamp = float(now if now is not None else self.clock())
        with self.store.transaction(write=False) as sql:
            rows = sql(
                """SELECT polarity, SUM(intensity), COUNT(*) FROM flowerie_moods
                   WHERE room=? AND created>=? GROUP BY polarity""",
                (str(room), stamp - float(window_seconds)),
            ).fetchall()
        positive = negative = 0.0
        samples = 0
        for polarity, weight, count in rows:
            samples += int(count or 0)
            if int(polarity) > 0:
                positive = float(weight or 0)
            else:
                negative = float(weight or 0)
        total = positive + negative
        return {
            "samples": samples,
            "positive": round(positive, 2),
            "negative": round(negative, 2),
            "balance": round((positive - negative) / total, 3) if total else 0.0,
            "known": total > 0,
        }

    def user_mood(self, room: str, who: str, window_seconds: float = 86400.0,
                  now: float | None = None) -> dict:
        stamp = float(now if now is not None else self.clock())
        with self.store.transaction(write=False) as sql:
            rows = sql(
                """SELECT polarity, SUM(intensity), COUNT(*) FROM flowerie_moods
                   WHERE room=? AND who=? AND created>=? GROUP BY polarity""",
                (str(room), str(who), stamp - float(window_seconds)),
            ).fetchall()
        positive = negative = 0.0
        samples = 0
        for polarity, weight, count in rows:
            samples += int(count or 0)
            if int(polarity) > 0:
                positive = float(weight or 0)
            else:
                negative = float(weight or 0)
        total = positive + negative
        return {
            "samples": samples,
            "balance": round((positive - negative) / total, 3) if total else 0.0,
            "known": total > 0,
        }

    def low_mood_members(self, room: str, window_seconds: float = 86400.0,
                         threshold: float = -0.3, minimum: int = 3,
                         limit: int = 10, now: float | None = None) -> list:
        """Members whose recent balance is clearly negative and well sampled."""
        stamp = float(now if now is not None else self.clock())
        with self.store.transaction(write=False) as sql:
            rows = sql(
                """SELECT who, polarity, SUM(intensity), COUNT(*) FROM flowerie_moods
                   WHERE room=? AND created>=? GROUP BY who, polarity""",
                (str(room), stamp - float(window_seconds)),
            ).fetchall()
        agg = {}
        for who, polarity, weight, count in rows:
            item = agg.setdefault(who, {"positive": 0.0, "negative": 0.0, "samples": 0})
            item["samples"] += int(count or 0)
            if int(polarity) > 0:
                item["positive"] += float(weight or 0)
            else:
                item["negative"] += float(weight or 0)
        out = []
        for who, item in agg.items():
            total = item["positive"] + item["negative"]
            if item["samples"] < minimum or total <= 0:
                continue
            balance = (item["positive"] - item["negative"]) / total
            if balance <= threshold:
                out.append({"user": who, "balance": round(balance, 3),
                            "samples": item["samples"]})
        return sorted(out, key=lambda x: x["balance"])[:limit]
