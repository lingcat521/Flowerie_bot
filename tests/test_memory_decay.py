"""记忆遗忘曲线与冲突裁决单测（v4.1 业务深度）。

覆盖：
1. 半衰期数学：30 天整 = 0.5，60 天 = 0.25，地板值不被穿透；
2. 访问加成：读得越多越靠前，但封顶（不无限膨胀）；
3. 排序：强的事实在前，同分按写入时间新者优先；
4. 冲突裁决四条规则：同值去重 / 高可信覆盖 / 低可信拒绝 / 同可信按时间；
5. 访问记录持久化与读取（SQLite 本地，不联网）；
6. explain() 的字段齐全且与 score() 一致。

不涉及：真实模型调用、Postgres（口径一致但本机无服务）。
"""

from __future__ import annotations

import sqlite3

import pytest

from src.business.memory_decay import (
    DecayParams,
    FactRef,
    access_map,
    access_multiplier,
    arbitrate,
    decay_factor,
    explain,
    rank,
    score,
    touch,
    trust_of,
)

DAY = 86400.0


class _Store:
    """最小 Store 替身：只提供 transaction()，与真实 Store 的调用面一致。"""

    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")

    def transaction(self, *, write=True):
        import contextlib

        @contextlib.contextmanager
        def ctx():
            with self.db:
                if write:
                    self.db.execute("BEGIN IMMEDIATE")
                yield self.db.execute

        return ctx()

    def close(self):
        self.db.close()


@pytest.fixture
def store(tmp_path):
    s = _Store(str(tmp_path / "work.db"))
    s.db.execute(
        """CREATE TABLE IF NOT EXISTS flowerie_fact_access(
            owner TEXT NOT NULL, uid TEXT NOT NULL, accessed DOUBLE PRECISION NOT NULL,
            count INTEGER NOT NULL, PRIMARY KEY(owner, uid))"""
    )
    yield s
    s.close()


def test_half_life_is_exact_at_one_and_two_periods():
    params = DecayParams(half_life_days=30.0)
    assert decay_factor(0, params) == 1.0
    assert decay_factor(30 * DAY, params) == pytest.approx(0.5)
    assert decay_factor(60 * DAY, params) == pytest.approx(0.25)


def test_decay_never_below_floor():
    params = DecayParams(half_life_days=1.0, floor=0.02)
    assert decay_factor(10_000 * DAY, params) == pytest.approx(0.02)


def test_params_reject_invalid_values():
    with pytest.raises(ValueError):
        DecayParams(half_life_days=0)
    with pytest.raises(ValueError):
        DecayParams(floor=1.0)
    with pytest.raises(ValueError):
        DecayParams(max_boost=0.5)


def test_access_boost_grows_then_caps():
    params = DecayParams(access_boost=0.35, max_boost=2.0)
    assert access_multiplier(0, params) == 1.0
    assert access_multiplier(1, params) > 1.0
    assert access_multiplier(10, params) > access_multiplier(1, params)
    assert access_multiplier(10**6, params) == pytest.approx(2.0)


def test_score_combines_decay_and_access():
    params = DecayParams()
    cold = FactRef("a", written=0, accessed=0, count=0)
    warm = FactRef("b", written=0, accessed=0, count=5)
    now = 30 * DAY
    assert score(warm, now, params) > score(cold, now, params)
    assert score(cold, now, params) == pytest.approx(0.5)


def test_rank_orders_by_strength_then_recency():
    params = DecayParams()
    now = 100 * DAY
    old_popular = FactRef("old", written=0, count=20)      # 衰减多但读得多
    new_unread = FactRef("new", written=95 * DAY, count=0)  # 很新但没人读
    ordered = rank([old_popular, new_unread], now, params)
    assert ordered[0].ref == "new"
    # 同分时写入时间新的在前
    a = FactRef("a", written=10 * DAY)
    b = FactRef("b", written=20 * DAY)
    assert [f.ref for f in rank([a, b], now, params)] == ["b", "a"]


def test_arbitrate_duplicate_creates_no_version():
    r = arbitrate(existing_value="猫", existing_source="user", existing_at=10,
                  incoming_value="猫", incoming_source="model", now=99)
    assert r.action == "duplicate"
    assert not r.replaces


def test_arbitrate_higher_trust_wins_regardless_of_age():
    r = arbitrate(existing_value="猫", existing_source="model", existing_at=100,
                  incoming_value="狗", incoming_source="user", now=101)
    assert r.action == "replace"
    assert r.reason == "higher_trust"


def test_arbitrate_lower_trust_is_rejected_not_dropped():
    r = arbitrate(existing_value="猫", existing_source="user", existing_at=10,
                  incoming_value="狗", incoming_source="model", now=999)
    assert r.action == "reject"
    assert r.reason == "lower_trust"


def test_arbitrate_equal_trust_uses_time():
    newer = arbitrate(existing_value="猫", existing_source="plugin", existing_at=10,
                      incoming_value="狗", incoming_source="plugin", now=20)
    older = arbitrate(existing_value="猫", existing_source="plugin", existing_at=10,
                      incoming_value="狗", incoming_source="plugin", now=5)
    assert newer.action == "replace"
    assert older.action == "keep"


def test_unknown_source_is_weakest_not_authoritative():
    assert trust_of("nobody") == trust_of("legacy")
    assert trust_of("") == trust_of("legacy")
    assert trust_of("USER") == trust_of("user")


def test_touch_and_access_map_roundtrip(store):
    touch(store, "owner-1", "uid-a", now=100.0)
    touch(store, "owner-1", "uid-a", now=200.0)
    touch(store, "owner-1", "uid-b", now=150.0)
    data = access_map(store, "owner-1")
    assert data["uid-a"] == (200.0, 2)
    assert data["uid-b"] == (150.0, 1)
    assert access_map(store, "owner-2") == {}


def test_explain_matches_score():
    params = DecayParams()
    fact = FactRef("x", written=10 * DAY, count=3)
    now = 40 * DAY
    detail = explain(fact, now, params)
    assert detail["score"] == pytest.approx(round(score(fact, now, params), 4), abs=1e-6)
    assert detail["half_life_days"] == 30.0
    assert detail["access_count"] == 3
    assert detail["age_days"] == pytest.approx(30.0, abs=0.1)
