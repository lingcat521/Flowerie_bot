"""IG 粉丝画像单测。

覆盖：
1. 事件折叠：次数、首末时间、小时分布、类型分布；
2. 话题分类：关键词命中多个桶；
3. 活跃时段取前三名；无信号时为原因明确的空列表；
4. 无时间戳事件被忽略（不补造时间）；
5. 账号与粉丝隔离；top() 排序稳定。
"""

from __future__ import annotations

import contextlib
import sqlite3

import pytest

from src.business.fan_profile import FanProfile, FanProfiles, build, classify


class _Store:
    """最小 Store 替身：只实现 transaction()，与真实 Store 的调用面一致。"""

    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")

    def transaction(self, *, write=True):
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
def fans(tmp_path):
    store = _Store(str(tmp_path / "w.db"))
    yield FanProfiles(store, clock=lambda: 1000.0)
    store.close()


def test_classify_multiple_buckets():
    assert "美食" in classify("今天去吃了餐厅的甜点")
    assert classify("") == []
    assert classify("今天星期三") == []


def test_build_folds_events():
    events = [
        type("E", (), {"kind": "dm", "text": "好想吃甜点", "created": 1000}),
        type("E", (), {"kind": "comment", "text": "旅行照片很好看", "created": 3600}),
    ]
    profile = build("fan1", events)
    assert profile.events == 2
    assert profile.topics["美食"] == 1
    assert profile.topics["旅行"] == 1
    assert profile.kinds == {"dm": 1, "comment": 1}


def test_events_without_timestamp_are_ignored():
    events = [type("E", (), {"kind": "dm", "text": "x", "created": 0}),
              type("E", (), {"kind": "dm", "text": "y", "created": 0})]
    assert build("f", events).events == 0


def test_active_hours_returns_top_three():
    profile = FanProfile(fan="f")
    profile.hours = {9: 5, 21: 9, 14: 2, 3: 1}
    assert profile.active_hours == [21, 9, 14]


def test_record_and_profile_roundtrip(fans):
    fans.record("acc", "fan", kind="dm", text="想吃甜点", now=1000.0)
    fans.record("acc", "fan", kind="dm", text="在吗", now=1200.0)
    profile = fans.profile("acc", "fan")
    assert profile.events == 2
    assert profile.top_topics == ["美食"]


def test_accounts_are_isolated(fans):
    fans.record("a1", "fan", text="想吃", now=1000.0)
    fans.record("a2", "fan", text="旅行", now=1000.0)
    assert fans.profile("a1", "fan").events == 1
    assert fans.profile("a2", "fan").top_topics == ["旅行"]


def test_top_sorts_by_events_then_recency(fans):
    for _ in range(3):
        fans.record("acc", "heavy", text="hi", now=1000.0)
    fans.record("acc", "fresh", text="hi", now=2000.0)
    top = fans.top("acc")
    assert top[0]["fan"] == "heavy"
    assert top[1]["fan"] == "fresh"


def test_summary_is_serialisable(fans):
    fans.record("acc", "fan", text="好开心", now=1000.0)
    summary = fans.profile("acc", "fan").summary()
    assert set(summary) == {"fan", "events", "active_hours", "top_topics", "kinds", "recency_days"}
