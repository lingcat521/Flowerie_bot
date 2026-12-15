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
#: 否定词会把情绪极性翻转；"不太/不是很"还同时按削弱处理。
NEGATIONS = ("不太", "不是很", "没有", "不要", "不是", "不", "没", "别", "未", "无")
#: 单字词容易误伤复合词（"积累"里的"累"），命中这些词时跳过。
COMPOUND_SKIP = {
    "累": ("积累", "累计", "拖累", "连累"),
    "烦": ("麻烦",),
}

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
    best_index = 10**9
    for polarity, words in ((1, POSITIVE), (-1, NEGATIVE)):
        for word in words:
            start = 0
            while True:
                index = body.find(word, start)
                if index < 0:
                    break
                start = index + max(1, len(word))
                # 英文词要求词边界，避免 "good" 命中 "goodbye"。
                if word.isascii():
                    left = body[index - 1] if index > 0 else ""
                    end = index + len(word)
                    right = body[end] if end < len(body) else ""
                    if (left.isalpha() or left.isdigit()) or (right.isalpha() or right.isdigit()):
                        continue
                # 单字中文词避开复合词误伤（如 积累/麻烦）。
                if len(word) == 1 and word in COMPOUND_SKIP:
                    around = body[max(0, index - 1):index + len(word) + 1]
                    if any(compound in around for compound in COMPOUND_SKIP[word]):
                        continue
                window = body[max(0, index - 4):index]
                tail = window[-4:]
                negated = any(tail.endswith(neg) for neg in NEGATIONS)
                mitigated = any(window.endswith(x) for x in MITIGATOR) or tail.endswith("不太") or tail.endswith("不是很")
                amplified = any(window.endswith(x) for x in AMPLIFIER) and not negated
                intensity = 0.5 if mitigated else 1.6 if amplified else 1.0
                final_polarity = -polarity if negated else polarity
                if intensity > best.intensity or (intensity == best.intensity and index < best_index):
                    best = Sentiment(final_polarity, intensity, word)
                    best_index = index
    return best


class Relations:
    """Per-room interaction matrix plus mood history."""

    def __init__(self, store, clock=time.time):
        self.store, self.clock = store, clock
        statements = _SCHEMA
        if getattr(store, "pg", False):
            statements = tuple(s.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")
                               for s in statements)
        with self.store.transaction() as sql:
            for statement in statements:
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

    @staticmethod
    def _escape_like(text) -> str:
        r"""转义 LIKE 通配符（%、_、\），房间名/外部 ID 中的通配符不再跨房间匹配。"""
        return str(text).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    @staticmethod
    def _room_clause() -> str:
        return "(room=? OR room LIKE ? ESCAPE '\\')"

    def top_pairs(self, room: str, limit: int = 10, exclude: tuple = PSEUDO_PEERS) -> list:
        others = [str(x) for x in exclude]
        clause = ""
        params = [str(room), self._escape_like(room) + "|group:%"]
        if others:
            placeholders = ",".join("?" * len(others))
            clause = " AND src NOT IN (%s) AND dst NOT IN (%s)" % (placeholders, placeholders)
            params.extend(others)
            params.extend(others)
        params.append(int(limit))
        with self.store.transaction(write=False) as sql:
            rows = sql(
                """SELECT src,dst,SUM(weight) AS w,SUM(hits) AS h FROM flowerie_relations
                   WHERE %s%s GROUP BY src,dst ORDER BY w DESC LIMIT ?""" % (self._room_clause(), clause),
                tuple(params),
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
        pattern = self._escape_like(room) + "|group:%"
        params = [str(room), pattern, str(room), pattern]
        if others:
            clause = " WHERE who NOT IN (%s)" % ",".join("?" * len(others))
            params.extend(others)
        params.append(int(limit))
        with self.store.transaction(write=False) as sql:
            rows = sql(
                """SELECT who, SUM(w), SUM(h) FROM (
                       SELECT src AS who, weight AS w, hits AS h FROM flowerie_relations
                        WHERE %s
                       UNION ALL
                       SELECT dst AS who, weight AS w, hits AS h FROM flowerie_relations
                        WHERE %s
                   )""" % (self._room_clause(), self._room_clause()) + clause
                + " GROUP BY who ORDER BY SUM(w) DESC LIMIT ?",
                tuple(params),
            ).fetchall()
        return [{"user": r[0], "weight": round(float(r[1] or 0), 2),
                 "hits": int(r[2] or 0)} for r in rows]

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
                   WHERE %s AND created>=? GROUP BY polarity""" % self._room_clause(),
                (str(room), str(room) + "|group:%", stamp - float(window_seconds)),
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
                   WHERE %s AND who=? AND created>=? GROUP BY polarity""" % self._room_clause(),
                (str(room), str(room) + "|group:%", str(who), stamp - float(window_seconds)),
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
                   WHERE %s AND created>=? GROUP BY who, polarity""" % self._room_clause(),
                (str(room), str(room) + "|group:%", stamp - float(window_seconds)),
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
