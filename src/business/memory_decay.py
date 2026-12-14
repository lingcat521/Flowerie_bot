"""Forgetting curve and conflict arbitration for personal facts.

The version chain in ``flowerie_facts`` answers *which value is current*; this module
answers *how strongly a fact is remembered* and *which of two competing writes wins*.

Decay is deliberately separate from deletion: a decayed fact stays readable and
searchable, it only ranks lower. Nothing here removes rows.

Scoring inputs are the three things the caller actually has: when the fact was
written, when it was last read, and how often it was read. Access history lives in
its own table (``flowerie_fact_access``) so the existing facts table needs no
migration on upgraded installs.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass

#: Source trust order used by conflict arbitration. A higher number wins a slot.
SOURCE_TRUST = {
    "user": 1.0,
    "operator": 0.9,
    "plugin": 0.8,
    "model": 0.6,
    "legacy": 0.5,
}


@dataclass(frozen=True)
class DecayParams:
    """Tunable forgetting curve. Defaults are one month half-life, no hard cutoff."""

    half_life_days: float = 30.0
    #: Access adds a multiplicative boost per read, capped so a single popular fact
    #: cannot outrank everything forever.
    access_boost: float = 0.35
    max_boost: float = 2.5
    #: Score never reaches zero; a very old fact still sorts above a nonexistent one.
    floor: float = 0.01

    def __post_init__(self):
        if not self.half_life_days > 0:
            raise ValueError("half_life_days must be positive")
        if not 0 < self.floor < 1:
            raise ValueError("floor must be in (0, 1)")
        if self.access_boost < 0 or self.max_boost < 1:
            raise ValueError("access_boost must be >= 0 and max_boost >= 1")


@dataclass(frozen=True)
class FactRef:
    """Just the fields the curve needs. Keeps this module free of ORM/row shapes."""

    ref: str
    written: float
    accessed: float = 0.0
    count: int = 0
    protected: bool = False

    def baseline(self) -> float:
        """Timestamp of the most recent interaction of any kind."""
        return max(self.written or 0.0, self.accessed or 0.0)


def decay_factor(age_seconds: float, params: DecayParams) -> float:
    """Exponential half-life curve on the age, clamped to (floor, 1]."""
    if age_seconds <= 0:
        return 1.0
    half_life = params.half_life_days * 86400.0
    value = 0.5 ** (age_seconds / half_life)
    return max(params.floor, min(1.0, value))


def access_multiplier(count: int, params: DecayParams) -> float:
    """Diminishing returns on reads: 1 + boost * log2(1 + count), capped.

    log2(1 + count) gives the documented +access_boost on the first read
    (count=1 -> log2(2)=1) while still diminishing and respecting max_boost.
    """
    if count <= 0:
        return 1.0
    boost = 1.0 + params.access_boost * math.log1p(count) / math.log(2.0)
    return min(params.max_boost, boost)


def score(fact: FactRef, now: float, params: DecayParams | None = None) -> float:
    """Remembering strength in (0, max_boost]. Higher means keep near the top."""
    params = params or DecayParams()
    age = max(0.0, float(now) - fact.baseline())
    return decay_factor(age, params) * access_multiplier(fact.count, params)


def rank(facts, now: float, params: DecayParams | None = None):
    """Order facts by strength, strongest first. Ties keep the newer write first."""
    params = params or DecayParams()
    return sorted(
        facts,
        key=lambda f: (score(f, now, params), float(getattr(f, "written", 0) or 0.0)),
        reverse=True,
    )


def touch(store, owner_key: str, ref: str, now: float | None = None) -> None:
    """Record one read of a fact. Missing rows start at count=1."""
    stamp = float(now if now is not None else time.time())
    with store.transaction() as sql:
        sql(
            """INSERT INTO flowerie_fact_access(owner,uid,accessed,count) VALUES(?,?,?,1)
               ON CONFLICT(owner,uid) DO UPDATE SET accessed=excluded.accessed, count=count+1""",
            (owner_key, ref, stamp),
        )


def access_map(store, owner_key: str) -> dict[str, tuple[float, int]]:
    """Load access history for one owner: ref -> (last accessed, count)."""
    with store.transaction(write=False) as sql:
        rows = sql(
            "SELECT uid,accessed,count FROM flowerie_fact_access WHERE owner=?",
            (owner_key,),
        ).fetchall()
    return {str(ref): (float(at or 0), int(count or 0)) for ref, at, count in rows}


def access_by_refs(store, refs) -> dict[str, tuple[float, int]]:
    """Load access counters by fact ref across owners (uid is globally unique)."""
    keys = [str(ref) for ref in dict.fromkeys(refs or ()) if ref]
    if not keys:
        return {}
    # 保持 SQL 参数个数可控；分批查询避免 SQLite 变量上限。
    out: dict[str, tuple[float, int]] = {}
    for start in range(0, len(keys), 200):
        chunk = keys[start:start + 200]
        placeholders = ",".join("?" for _ in chunk)
        with store.transaction(write=False) as sql:
            rows = sql(
                "SELECT uid,MAX(accessed),SUM(count) FROM flowerie_fact_access "
                "WHERE uid IN (" + placeholders + ") GROUP BY uid",
                tuple(chunk),
            ).fetchall()
        for ref, at, count in rows:
            out[str(ref)] = (float(at or 0), int(count or 0))
    return out


@dataclass(frozen=True)
class Resolution:
    """Outcome of one competing write against the current value of a slot."""

    action: str  #: "keep" | "replace" | "reject" | "duplicate"
    reason: str
    trust_existing: float
    trust_incoming: float

    @property
    def replaces(self) -> bool:
        return self.action == "replace"


def trust_of(source: str) -> float:
    """Unknown sources are treated as the weakest trusted writer, never as authoritative."""
    return SOURCE_TRUST.get(str(source or "").strip().lower(), SOURCE_TRUST["legacy"])


def arbitrate(
    *, existing_value: str, existing_source: str, existing_at: float,
    incoming_value: str, incoming_source: str, now: float,
) -> Resolution:
    """Decide whether a new write supersedes the current one.

    Rules, in order:
    1. Identical value from any source is a duplicate: no new version is created.
    2. A strictly more trusted source replaces regardless of age (a user correction
       beats a model guess even if the guess is newer).
    3. Equal trust is resolved by time: newer wins.
    4. A less trusted source never overwrites a more trusted one; it is rejected so
       the caller can surface it as a rejected candidate instead of losing it.
    """
    if str(existing_value).strip() == str(incoming_value).strip():
        return Resolution("duplicate", "same_value", trust_of(existing_source), trust_of(incoming_source))
    old_trust, new_trust = trust_of(existing_source), trust_of(incoming_source)
    if new_trust > old_trust:
        return Resolution("replace", "higher_trust", old_trust, new_trust)
    if new_trust < old_trust:
        return Resolution("reject", "lower_trust", old_trust, new_trust)
    if float(now) > float(existing_at):
        return Resolution("replace", "newer", old_trust, new_trust)
    return Resolution("keep", "not_newer", old_trust, new_trust)


def explain(fact: FactRef, now: float, params: DecayParams | None = None) -> dict:
    """Human-facing breakdown for the WebUI memory panel (no hidden math)."""
    params = params or DecayParams()
    age = max(0.0, float(now) - fact.baseline())
    decay = decay_factor(age, params)
    boost = access_multiplier(fact.count, params)
    return {
        "age_days": round(age / 86400.0, 1),
        "decay": round(decay, 4),
        "access_count": fact.count,
        "access_boost": round(boost, 3),
        "score": round(decay * boost, 4),
        "half_life_days": params.half_life_days,
    }

