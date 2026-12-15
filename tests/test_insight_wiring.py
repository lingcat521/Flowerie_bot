"""洞察记录器接线单测（v4.1 运行时接线）。

覆盖：
1. 记录器在所有写入路径上都落库：入站（关系/情绪/表情归因）、决策、表情发出、粉丝事件；
2. 表情归因：窗口内最近一次发送才会被计为「被回复」，超窗口不计；
3. 降级：底层 store 抛异常时，记录器静默返回，不向调用方抛；
4. 建表失败时整体停用（enabled=False），宿主照常运行；
5. MessageRouter 提供 _insight_scope 且 insight=None 时所有钩子是空操作；
6. reply_dispatch 与 main.py 的接线点存在（源码断言，防回退）。
"""

from __future__ import annotations

import ast
import contextlib
import sqlite3
from pathlib import Path

import pytest


def _read_source(rel: str) -> str:
    return Path(rel).read_text(encoding="utf-8")

from src.business.insight_recorder import Inbound, InsightRecorder
from src.business.reply_plan import Signal, plan


class _Store:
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


class _BrokenStore:
    def transaction(self, *, write=True):
        raise RuntimeError("db down")


@pytest.fixture
def recorder(tmp_path):
    store = _Store(str(tmp_path / "w.db"))
    yield InsightRecorder(store, clock=lambda: 1000.0)
    store.close()


def test_inbound_records_relation_and_mood(recorder):
    recorder.on_inbound(Inbound(room="qq:1", user="u1", text="太开心了",
                                mentioned=True, now=1000.0))
    mood = recorder.relations.room_mood("qq:1")
    assert mood["samples"] == 1 and mood["balance"] > 0
    assert any(item["user"] == "u1" for item in recorder.relations.core_members("qq:1"))


def test_inbound_neutral_text_records_no_mood(recorder):
    recorder.on_inbound(Inbound(room="qq:1", user="u1", text="今天星期三", now=1000.0))
    assert recorder.relations.room_mood("qq:1")["samples"] == 0


def test_sticker_outcome_attributed_within_window(recorder):
    recorder.on_sticker_sent("qq:1", "cat.png", now=1000.0)
    recorder.on_inbound(Inbound(room="qq:1", user="u1", text="哈哈", now=1010.0))
    stats = {s.name: s for s in recorder.stickers.stats("qq:1")}
    assert stats["cat.png"].sent == 1 and stats["cat.png"].replied == 1


def test_sticker_outcome_ignored_outside_window(recorder):
    recorder.on_sticker_sent("qq:1", "cat.png", now=1000.0)
    recorder.on_inbound(Inbound(room="qq:1", user="u1", text="哈哈", now=1000.0 + 10_000))
    stats = {s.name: s for s in recorder.stickers.stats("qq:1")}
    assert stats["cat.png"].replied == 0


def test_decision_is_persisted_with_trace(recorder):
    signal = Signal(text="在吗", mentioned=True)
    recorder.on_decision("qq:1", signal, plan(signal, now=1000.0), now=1000.0)
    rows = recorder.traces.recent("r:qq:1")
    assert rows and rows[0]["trace"][0]["stage"] == "gate"


def test_fan_event_is_persisted(recorder):
    recorder.on_fan_event("acc", "fan1", "dm", "想吃甜点", now=1000.0)
    assert recorder.fans.profile("acc", "fan1").events == 1


def test_broken_store_disables_recorder_without_raising():
    recorder = InsightRecorder(_BrokenStore())
    assert recorder.enabled is False
    # 停用后所有钩子都是空操作，不抛异常
    recorder.on_inbound(Inbound(room="r", user="u", text="x"))
    recorder.on_sticker_sent("r", "cat.png")
    recorder.on_decision("r", Signal(text="x"), plan(Signal(text="x")))
    recorder.on_fan_event("a", "f", "dm", "x")


def test_router_wires_recorder_without_growing():
    src = _read_source("src/core/message_router.py")
    assert "self.insight = None" in src
    assert "from src.business.insight_recorder import note_decision, note_inbound" in src
    assert "note_inbound(self.insight, self.config, msg, raw_time)" in src
    assert "note_decision(self.insight, self.config, msg, should_reply)" in src


def test_router_stays_within_architecture_gate():
    lines = len(_read_source("src/core/message_router.py").splitlines())
    assert lines <= 650, f"message_router.py 行数 {lines} 超限 650"


def test_should_reply_lives_in_reply_dispatch():
    router = _read_source("src/core/message_router.py")
    dispatch = _read_source("src/core/reply_dispatch.py")
    assert "def _should_reply" not in router
    assert "def _should_reply" in dispatch


def test_reply_dispatch_records_sticker_send():
    src = _read_source("src/core/reply_dispatch.py")
    assert "on_sticker_sent" in src
    assert "getattr(self, \"insight\", None)" in src


def test_main_wires_recorder():
    src = _read_source("main.py")
    assert "InsightRecorder(_work_store)" in src
    assert "message_router.insight =" in src


def test_memory_view_calls_on_open():
    src = _read_source("src/business/privacy.py")
    assert "on_open" in src
    assert "self.on_open(selected)" in src
    shared = _read_source("src/business/shared.py")
    assert "on_open=_touch" in shared
    assert "memory_decay import touch" in shared


def test_dispatcher_accepts_insight_and_gates_on_platform():
    import inspect

    from src.runtime.business_event_ingress import BusinessEventDispatcher

    params = inspect.signature(BusinessEventDispatcher.__init__).parameters
    assert "insight" in params and params["insight"].default is None
    src = _read_source("src/runtime/business_event_ingress.py")
    assert "self._insight = insight" in src
    # 结构断言：on_fan_event 调用必须位于 platform_id == "instagram" 的条件分支内
    tree = ast.parse(src)
    gated = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        test_src = ast.unparse(node.test)
        if "instagram" in test_src and "platform_id" in test_src:
            if any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                   and n.func.attr == "on_fan_event" for n in ast.walk(node)):
                gated = True
                break
    assert gated, "on_fan_event 必须受 runtime.platform_id == 'instagram' 条件门控"


def test_main_shares_one_recorder_with_router_and_dispatcher():
    src = _read_source("main.py")
    assert "_insight = InsightRecorder(_work_store)" in src
    assert "message_router.insight = _insight" in src
    assert "insight=_insight," in src
    # 创建必须早于使用（否则运行期 NameError）
    assert src.index("_insight = InsightRecorder") < src.index("insight=_insight,")
