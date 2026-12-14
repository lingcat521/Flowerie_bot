"""表情包使用反馈单测（v4.1 业务深度）。

覆盖：
1. 发出计数与四类结果计数；
2. 权重公式：正反馈加分、负反馈扣分且扣得更重；
3. 时间衰减：旧证据影响变小，可被新证据覆盖；
4. 排序：已知偏好在前，未知表情保留原顺序（不丢失候选）；
5. 未知结果被拒绝而不是静默忽略；
6. 置信度随样本量上升；
7. summary 字段齐全（WebUI 直接用）。
"""

from __future__ import annotations

import sqlite3

import pytest

from src.business.sticker_feedback import (
    OUTCOMES,
    OutcomeWeight,
    StickerFeedback,
    StickerStat,
    confidence,
)

DAY = 86400.0


class _Store:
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
def feedback(tmp_path):
    store = _Store(str(tmp_path / "work.db"))
    yield StickerFeedback(store, clock=lambda: 1000.0)
    store.close()


def test_send_and_outcome_counters(feedback):
    feedback.record_send("r1", "cat.png")
    feedback.record_send("r1", "cat.png")
    assert feedback.record_outcome("r1", "cat.png", "replied")
    stat = feedback.stats("r1")[0]
    assert (stat.sent, stat.replied) == (2, 1)


def test_outcome_without_send_is_refused(feedback):
    assert feedback.record_outcome("r1", "ghost.png", "replied") is False


def test_unknown_outcome_raises(feedback):
    feedback.record_send("r1", "cat.png")
    with pytest.raises(ValueError):
        feedback.record_outcome("r1", "cat.png", "bogus")
    assert set(OUTCOMES) == {"replied", "reacted", "ignored", "negative"}


def test_negative_weighs_more_than_positive():
    w = OutcomeWeight()
    assert abs(w.value("negative")) > w.value("replied")
    assert w.value("ignored") == 0.0
    assert w.value("nonsense") == 0.0


def test_weight_formula_matches_documented_math():
    stat = StickerStat(name="x", sent=4, replied=2, reacted=1, ignored=1, negative=0, updated=0)
    expected = (1.0 * 2 + 0.6 * 1 + 0.0 * 1 + 0.0) / 4
    assert stat.weight(now=0) == pytest.approx(expected)


def test_negative_pulls_weight_below_zero():
    stat = StickerStat(name="x", sent=2, replied=0, reacted=0, ignored=0, negative=2, updated=0)
    assert stat.weight(now=0) < 0


def test_old_evidence_decays():
    # updated=0 表示时间未知，不惩罚（不做衰减）；有真实时间才参与半衰。
    stat = StickerStat(name="x", sent=1, replied=1, updated=DAY)
    fresh = stat.weight(now=DAY, half_life_days=60)
    stale = stat.weight(now=121 * DAY, half_life_days=60)
    assert stale < fresh
    assert stale == pytest.approx(fresh * 0.25, rel=1e-6)


def test_unknown_time_does_not_decay():
    stat = StickerStat(name="x", sent=1, replied=1, updated=0)
    assert stat.weight(now=10_000 * DAY) == pytest.approx(1.0)


def test_rank_keeps_unknown_candidates_in_original_order(feedback):
    for _ in range(5):
        feedback.record_send("r1", "dog.png")
        feedback.record_outcome("r1", "dog.png", "negative")
    ranked = feedback.rank("r1", ["dog.png", "new1.png", "new2.png"])
    assert ranked == ["new1.png", "new2.png", "dog.png"]


def test_rank_ignores_small_samples(feedback):
    feedback.record_send("r1", "dog.png")
    feedback.record_outcome("r1", "dog.png", "negative")
    assert feedback.rank("r1", ["dog.png", "new1.png", "new2.png"]) == ["dog.png", "new1.png", "new2.png"]


def test_rank_prefers_positive_feedback(feedback):
    for name, outcome in (("good.png", "replied"), ("meh.png", "ignored")):
        for _ in range(5):
            feedback.record_send("r1", name)
            feedback.record_outcome("r1", name, outcome)
    assert feedback.rank("r1", ["meh.png", "good.png"])[0] == "good.png"


def test_rooms_are_isolated(feedback):
    feedback.record_send("r1", "cat.png")
    feedback.record_outcome("r1", "cat.png", "negative")
    feedback.record_send("r2", "cat.png")
    feedback.record_outcome("r2", "cat.png", "replied")
    assert feedback.stats("r1")[0].negative == 1
    assert feedback.stats("r2")[0].replied == 1


def test_confidence_grows_with_sample_size():
    assert confidence(0) == 0.0
    assert confidence(2) < confidence(10) < 1.0


def test_summary_marks_small_samples(feedback):
    feedback.record_send("r1", "cat.png")
    feedback.record_outcome("r1", "cat.png", "replied")
    row = feedback.summary("r1")[0]
    assert row["sent"] == 1
    assert row["sample_ok"] is False
    assert {"weight", "acceptance", "name"} <= set(row)
