"""多阶段回复决策单测（v4.1 业务深度）。

覆盖：
1. 三阶段结构：gate → direction → content，顺序稳定；
2. 被召唤（@ / 私聊）时无条件通过 gate；
3. 连发窗口：窗口内超限则沉默，原因可读；
4. 静默时段：除非被召唤否则沉默；
5. 追问：欠描述任务生成 ask，且同一问题不重复追问；
6. 沉默原因是稳定字符串（供 WebUI 显示与日志检索）；
7. TraceLog 落库与裁剪（SQLite 本地）。
"""

from __future__ import annotations

import sqlite3

import pytest

from src.business.reply_plan import (
    AskedQuestions,
    AskReason,
    Signal,
    SilenceReason,
    TraceLog,
    looks_like_question,
    normalize_question,
    plan,
    question_fingerprint,
)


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
def store(tmp_path):
    s = _Store(str(tmp_path / "work.db"))
    yield s
    s.close()


def test_summoned_always_passes_gate():
    p = plan(Signal(text="在吗", mentioned=True), now=1000)
    assert p.stages[0].stage == "gate"
    assert p.stages[0].action == "reply"
    assert p.stages[0].reason == "summoned"
    assert p.will_reply


def test_stage_order_is_stable():
    p = plan(Signal(text="今天吃什么", mentioned=True, is_question=True), now=1000)
    assert [s.stage for s in p.stages] == ["gate", "direction", "content"]


def test_burst_window_silences_without_summons():
    p = plan(Signal(text="继续", burst_count=2, seconds_since_bot_reply=3), now=1000)
    assert p.action == "silent"
    assert p.reason == SilenceReason.BURST


def test_burst_allowed_when_summons():
    p = plan(Signal(text="喂", mentioned=True, burst_count=9,
                    seconds_since_bot_reply=1), now=1000)
    assert p.will_reply


def test_quiet_hours_silence_unless_summons():
    quiet = plan(Signal(text="随便说说", quiet=True), now=1000)
    assert quiet.reason == SilenceReason.QUIET_HOURS
    summoned = plan(Signal(text="在吗", quiet=True, mentioned=True), now=1000)
    assert summoned.will_reply


def test_low_signal_room_chatter_is_silent():
    p = plan(Signal(text="哈哈哈", group_activity=0.9,
                    seconds_since_bot_reply=999, seconds_since_user_message=9999), now=1000)
    assert p.action == "silent"
    assert p.reason in (SilenceReason.FOREIGN, SilenceReason.LOW_SIGNAL)


def test_underspecified_task_asks_once():
    asked = AskedQuestions()
    signal = Signal(text="帮我", mentioned=True, has_task=True)
    first = plan(signal, asked=asked, now=1000)
    assert first.stages[-1].action == "ask"
    assert first.stages[-1].reason == AskReason.MISSING_FIELD
    second = plan(signal, asked=asked, now=1010)
    assert second.stages[-1].action == "reply"
    assert second.stages[-1].reason == SilenceReason.ALREADY_ANSWERED


def test_asked_questions_expire_after_window():
    asked = AskedQuestions(window_seconds=60)
    asked.remember("帮我", now=1000)
    assert asked.asked_recently("帮我", now=1030)
    assert not asked.asked_recently("帮我", now=1200)
    asked.prune(now=1200)
    assert asked.entries == {}


def test_asked_questions_is_bounded():
    asked = AskedQuestions(limit=3, window_seconds=10**9)
    for i in range(10):
        asked.remember(f"问题{i}", now=float(i))
    assert len(asked.entries) == 3


def test_normalization_matches_rephrasings():
    assert question_fingerprint("你 在吗？") == question_fingerprint("你在吗")
    assert normalize_question("  今天  吃什么？ ") == "今天吃什么"


def test_looks_like_question_detects_chinese_and_ascii():
    assert looks_like_question("你在吗")
    assert looks_like_question("why?")
    assert not looks_like_question("好的")


def test_disabled_short_circuits():
    p = plan(Signal(text="hi", enabled=False), now=1000)
    assert p.action == "silent"
    assert p.reason == SilenceReason.DISABLED


def test_trace_log_records_and_trim(store):
    log = TraceLog(store, limit=3)
    for i in range(6):
        log.record("acc", "room", Signal(text=f"m{i}"), plan(Signal(text="x", mentioned=True), now=i), now=float(i))
    rows = log.recent("acc", limit=10)
    assert len(rows) == 3
    assert rows[0]["created"] == 5.0
    assert rows[0]["trace"][0]["stage"] == "gate"
