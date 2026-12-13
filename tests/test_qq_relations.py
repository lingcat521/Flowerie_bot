"""QQ 群体关系与情绪感知单测。

覆盖：
1. 互动矩阵：记录、去重、自环忽略、未知类型拒绝；
2. 核心成员按双向权重排序；
3. 情绪词典：正/负识别、程度副词放大与削弱、无信号返回 0；
4. 房间情绪与个人情绪的窗口聚合、空窗口 known=False；
5. 低情绪成员筛选需要最少样本。
"""

from __future__ import annotations

import contextlib
import sqlite3

import pytest

from src.business.qq_relations import Relations, score_sentiment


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
def rel(tmp_path):
    store = _Store(str(tmp_path / "w.db"))
    yield Relations(store, clock=lambda: 1000.0)
    store.close()


def test_unknown_kind_is_rejected(rel):
    with pytest.raises(ValueError):
        rel.record("r", "a", "b", kind="nope")


def test_self_interaction_is_ignored(rel):
    rel.record("r", "a", "a")
    assert rel.top_pairs("r") == []


def test_pairs_accumulate_and_rank(rel):
    rel.record("r", "a", "b", weight=2.0)
    rel.record("r", "a", "b")
    rel.record("r", "c", "d", weight=5.0)
    pairs = rel.top_pairs("r")
    assert pairs[0]["a"] == "c" and pairs[0]["weight"] == 5.0
    assert pairs[1]["hits"] == 2


def test_core_members_count_both_directions(rel):
    rel.record("r", "a", "b", weight=3.0)
    rel.record("r", "b", "a", weight=3.0)
    rel.record("r", "c", "d", weight=1.0)
    core = rel.core_members("r")
    assert core[0]["user"] in ("a", "b")
    assert core[0]["weight"] == 6.0


def test_between_is_symmetric(rel):
    rel.record("r", "a", "b", kind="mention")
    rel.record("r", "b", "a", kind="reply")
    both = rel.between("r", "b", "a")
    assert both["mention"]["hits"] == 1
    assert both["reply"]["hits"] == 1


def test_sentiment_detects_positive_and_negative():
    assert score_sentiment("今天好开心").polarity == 1
    assert score_sentiment("太累了").polarity == -1
    assert score_sentiment("今天星期三").polarity == 0


def test_amplifier_and_mitigator_scale_intensity():
    assert score_sentiment("超级开心").intensity > score_sentiment("开心").intensity
    assert score_sentiment("有点难过").intensity < score_sentiment("难过").intensity


def test_neutral_text_writes_no_mood(rel):
    assert rel.record_mood("r", "a", "今天星期三").polarity == 0
    assert rel.room_mood("r")["samples"] == 0
    assert rel.room_mood("r")["known"] is False


def test_room_mood_balance(rel):
    rel.record_mood("r", "a", "太开心了")
    rel.record_mood("r", "b", "有点难过")
    mood = rel.room_mood("r")
    assert mood["samples"] == 2
    assert mood["balance"] > 0


def test_user_mood_and_window(rel):
    rel.record_mood("r", "a", "开心", now=1000.0)
    assert rel.user_mood("r", "a", now=1001.0)["samples"] == 1
    assert rel.user_mood("r", "a", window_seconds=10, now=2000.0)["samples"] == 0


def test_low_mood_members_requires_minimum_samples(rel):
    for _ in range(2):
        rel.record_mood("r", "sad", "难过")
    assert rel.low_mood_members("r", minimum=3) == []
    for _ in range(2):
        rel.record_mood("r", "sad", "难过")
    low = rel.low_mood_members("r", minimum=3)
    assert low and low[0]["user"] == "sad"


def test_core_members_exclude_pseudo_peers(rel):
    """bot / room 是记录关系时的占位对端，不能占满核心成员榜。"""
    rel.record("r", "u1", "bot", weight=5.0)
    rel.record("r", "u2", "room", weight=9.0)
    rel.record("r", "u1", "u2", weight=1.0)
    core = rel.core_members("r")
    users = [item["user"] for item in core]
    assert users == ["u2", "u1"]
    # 与 bot 的互动仍计入 u1 的参与度（5 + 1），只是 bot 自己不上榜
    assert core[1]["weight"] == 6.0
    # 仍可显式要求包含占位对端
    assert {item["user"] for item in rel.core_members("r", exclude=())} >= {"bot", "room"}
