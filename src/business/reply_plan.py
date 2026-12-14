"""Three-stage reply planning: whether to answer, in which direction, and what to say.

The existing reply_policy answers "may this account auto-reply at all"; this module
answers "should this particular message get an answer, and if not, why".

Everything here is a pure function of a signal plus a small amount of history, so
both the runtime and the WebUI decision log use the same code path and cannot
disagree about why a message was ignored.

Silence is a first-class outcome with a recorded reason, never a dropped message:
the operator can see "ignored because a reply went out 3s ago" instead of guessing.
"""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass, field


class SilenceReason:
    """Reasons a message is deliberately not answered (stable strings for logs/UI)."""

    BURST = "burst_cooldown"
    FOREIGN = "not_addressed"
    LOW_SIGNAL = "low_signal"
    ALREADY_ANSWERED = "already_answered"
    QUIET_HOURS = "quiet_hours"
    DISABLED = "disabled"


class AskReason:
    """Reasons to ask a clarifying question instead of answering."""

    MISSING_FIELD = "missing_field"
    AMBIGUOUS_TARGET = "ambiguous_target"
    CONFIRM_RISKY = "confirm_risky"


@dataclass(frozen=True)
class Signal:
    """What the planner knows about one inbound message."""

    text: str
    mentioned: bool = False
    direct: bool = False
    is_question: bool = False
    has_task: bool = False
    seconds_since_bot_reply: float = 1e9
    seconds_since_user_message: float = 1e9
    burst_count: int = 0
    quiet: bool = False
    enabled: bool = True
    group_activity: float = 0.0


@dataclass(frozen=True)
class Stage:
    """One decision step. action is reply | ask | silent | defer."""

    stage: str
    action: str
    reason: str
    score: float = 0.0


@dataclass
class Plan:
    stages: list[Stage] = field(default_factory=list)

    @property
    def action(self) -> str:
        return self.stages[-1].action if self.stages else "silent"

    @property
    def reason(self) -> str:
        return self.stages[-1].reason if self.stages else SilenceReason.DISABLED

    @property
    def will_reply(self) -> bool:
        return self.action in ("reply", "ask")

    def trace(self) -> list:
        return [
            {"stage": s.stage, "action": s.action, "reason": s.reason, "score": round(s.score, 3)}
            for s in self.stages
        ]


_QUESTION_RE = re.compile(r"[?\uff1f]|\u5417|\u5462|\u5982\u4f55|\u600e\u4e48|\u4e3a\u4ec0\u4e48")


def normalize_question(text: str) -> str:
    """Collapse whitespace and punctuation so rephrasings of one question match."""
    body = re.sub(r"[\s\u3000]+", "", str(text or ""))
    body = re.sub(r"[?\uff1f!\uff01\u3002.,\uff0c\u3001;\uff1b:\uff1a]", "", body)
    return body[:120].lower()


def question_fingerprint(text: str) -> str:
    return hashlib.sha256(normalize_question(text).encode("utf-8")).hexdigest()[:16]


def looks_like_question(text: str) -> bool:
    return bool(_QUESTION_RE.search(str(text or "")))


@dataclass
class AskedQuestions:
    """Bounded memory of what the bot already asked, per room."""

    window_seconds: float = 1800.0
    limit: int = 64
    entries: dict = field(default_factory=dict)

    def asked_recently(self, text: str, now: float) -> bool:
        stamp = self.entries.get(question_fingerprint(text))
        return stamp is not None and (now - stamp) <= self.window_seconds

    def remember(self, text: str, now: float) -> None:
        key = question_fingerprint(text)
        self.entries[key] = now
        if len(self.entries) > self.limit:
            stale = sorted(self.entries, key=self.entries.get)[: len(self.entries) - self.limit]
            for key in stale:
                self.entries.pop(key, None)

    def prune(self, now: float) -> None:
        for key in [k for k, at in self.entries.items() if now - at > self.window_seconds]:
            self.entries.pop(key, None)


@dataclass(frozen=True)
class PlanPolicy:
    """Tunables kept in one place so the WebUI can display what it enforces."""

    burst_window: float = 45.0
    burst_limit: int = 2
    low_signal_gap: float = 1800.0
    quiet_penalty: float = 1.0


def plan(signal: Signal, policy: PlanPolicy | None = None,
         asked: AskedQuestions | None = None, now: float | None = None) -> Plan:
    """Run the three stages and return the full trace.

    Stage 1 (gate) decides reply vs silence. Stage 2 (direction) decides
    answer vs ask. Stage 3 (content) only annotates whether a burst merge is
    needed; the actual text is produced by the model, not here.
    """
    policy = policy or PlanPolicy()
    now = float(now if now is not None else time.time())
    result = Plan()
    if not signal.enabled:
        result.stages.append(Stage("gate", "silent", SilenceReason.DISABLED))
        return result
    if signal.quiet and not (signal.mentioned or signal.direct):
        result.stages.append(Stage("gate", "silent", SilenceReason.QUIET_HOURS))
        return result
    if (not (signal.mentioned or signal.direct)
            and signal.burst_count >= policy.burst_limit
            and signal.seconds_since_bot_reply <= policy.burst_window):
        result.stages.append(Stage("gate", "silent", SilenceReason.BURST, 0.0))
        return result

    gate = _gate_score(signal, policy)
    summoned = signal.mentioned or signal.direct
    if not summoned and gate < 0.35:
        reason = SilenceReason.FOREIGN if signal.group_activity >= 0.5 else SilenceReason.LOW_SIGNAL
        result.stages.append(Stage("gate", "silent", reason, gate))
        return result
    result.stages.append(Stage("gate", "reply", "summoned" if summoned else "engaged", gate))

    direction = _direction(signal, asked, now)
    result.stages.append(direction)
    if direction.action == "ask":
        if asked is not None and asked.asked_recently(signal.text, now):
            result.stages[-1] = Stage("direction", "reply",
                                      SilenceReason.ALREADY_ANSWERED, direction.score)
        else:
            if asked is not None:
                asked.remember(signal.text, now)
            result.stages.append(Stage("content", "ask", direction.reason, direction.score))
            return result

    burst = signal.seconds_since_bot_reply <= policy.burst_window
    reason = (SilenceReason.ALREADY_ANSWERED if direction.reason == SilenceReason.ALREADY_ANSWERED
              else ("burst_merge" if burst else "single"))
    result.stages.append(Stage("content", "reply", reason, gate))
    return result


def _gate_score(signal: Signal, policy: PlanPolicy) -> float:
    """Heuristic engagement score. Never used to decide when explicitly summoned."""
    score = 0.0
    if signal.mentioned:
        score += 1.0
    if signal.direct:
        score += 1.0
    if signal.is_question:
        score += 0.45
    if signal.has_task:
        score += 0.35
    if signal.seconds_since_bot_reply > policy.burst_window:
        score += 0.2
    if signal.seconds_since_user_message > policy.low_signal_gap:
        score -= 0.25
    score -= max(0.0, min(1.0, signal.group_activity)) * 0.3
    return max(0.0, min(1.0, score))


def _direction(signal: Signal, asked: AskedQuestions | None, now: float) -> Stage:
    """Decide answer vs clarify. Asking only pays off when it unblocks a task."""
    text = str(signal.text or "")
    already = asked is not None and asked.asked_recently(text, now)
    if signal.has_task and _is_underspecified(text):
        # 问过一次就不再问：同一个坑不追第二遍，改按已掌握的信息作答。
        if already:
            return Stage("direction", "reply", SilenceReason.ALREADY_ANSWERED, 0.6)
        return Stage("direction", "ask", AskReason.MISSING_FIELD, 0.6)
    if signal.is_question and already:
        return Stage("direction", "reply", SilenceReason.ALREADY_ANSWERED, 0.5)
    return Stage("direction", "reply", "answer", 1.0)


_UNDERSPECIFIED = re.compile(r"^(\u5e2e\u6211|\u7ed9\u6211|\u6765\u4e00\u4e2a|\u6574\u4e00\u4e2a|\u641e\u4e00\u4e2a|\u5f04\u4e00\u4e2a)")


def _is_underspecified(text: str) -> bool:
    """Short imperative with no object is the classic what-exactly case."""
    compact_text = re.sub(r"[\s\u3000]+", "", text)
    return bool(_UNDERSPECIFIED.match(compact_text)) and len(compact_text) <= 8


_TRACE_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS flowerie_reply_traces(
        id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, room TEXT NOT NULL,
        text TEXT NOT NULL, action TEXT NOT NULL, reason TEXT NOT NULL,
        trace TEXT NOT NULL, created DOUBLE PRECISION NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS flowerie_reply_recent ON flowerie_reply_traces(owner, created)",
)


@dataclass
class TraceLog:
    """Durable record of why the bot answered or stayed silent.

    The WebUI reads this to show a decision trail; keeping it in the same module
    as the planner means the stored reason strings can never drift from the ones
    the planner emits.
    """

    store: object
    limit: int = 200

    def __post_init__(self):
        statements = _TRACE_SCHEMA
        if getattr(self.store, "pg", False):
            statements = tuple(s.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")
                               for s in statements)
        with self.store.transaction() as sql:
            for statement in statements:
                sql(statement)

    def record(self, owner: str, room: str, signal: Signal, result: Plan,
               now: float | None = None) -> None:
        import json

        stamp = float(now if now is not None else time.time())
        with self.store.transaction() as sql:
            sql(
                """INSERT INTO flowerie_reply_traces(owner,room,text,action,reason,trace,created)
                   VALUES(?,?,?,?,?,?,?)""",
                (str(owner), str(room), str(signal.text or "")[:200],
                 result.action, result.reason,
                 json.dumps(result.trace(), ensure_ascii=False), stamp),
            )
            sql(
                "DELETE FROM flowerie_reply_traces WHERE owner=? AND id NOT IN "
                "(SELECT id FROM flowerie_reply_traces WHERE owner=? ORDER BY created DESC LIMIT ?)",
                (str(owner), str(owner), int(self.limit)),
            )

    def recent(self, owner: str, limit: int = 20) -> list:
        import json

        with self.store.transaction(write=False) as sql:
            rows = sql(
                """SELECT room,text,action,reason,trace,created FROM flowerie_reply_traces
                   WHERE owner=? ORDER BY created DESC LIMIT ?""",
                (str(owner), int(limit)),
            ).fetchall()
        return [
            {
                "room": str(row[0]), "text": str(row[1]), "action": str(row[2]),
                "reason": str(row[3]), "trace": json.loads(row[4] or "[]"),
                "created": float(row[5] or 0.0),
            }
            for row in rows
        ]
