
"""上下文备份线程池化（fix.txt ⑤ IO-1）：不阻塞事件循环 + 保存串行 + 数据一致。

含 micro-benchmark（-s 时打印实测耗时），断言只覆盖可重复的部分。
"""
import asyncio
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.context_backup import ContextBackupStore
from src.core.context_manager import ContextManager
from src.models import GlobalState


def _build(tmp_path, groups=200, msgs=50):
    cfg = SimpleNamespace(CONTEXT_BACKUP_PATH=os.path.join(str(tmp_path), "ctx.db"),
                          CONTEXT_SIZE=300)
    cm = ContextManager(cfg, {}, GlobalState())
    for gid in range(groups):
        st = cm.get_group_state(gid)
        for i in range(msgs):
            st.context.append({"user_id": 1, "message": "m%d" % i, "is_bot": False,
                               "time": 1.0 + i})
        st.processed_msg_ids.extend(range(200))
    return cm, cfg


def test_backup_save_does_not_block_event_loop(tmp_path):
    """旧实现：同步全表重写会把事件循环按住；新实现里 ticker 必须持续推进。"""
    cm, cfg = _build(tmp_path)
    snapshot = {gid: (list(st.context)[-50:], list(st.processed_msg_ids)[-200:])
                for gid, st in cm.groups.items()}
    t0 = time.perf_counter()
    ContextBackupStore(cfg).save(snapshot)
    sync_ms = (time.perf_counter() - t0) * 1000
    assert sync_ms > 0

    ticks = {"n": 0, "stop": False}

    async def measure():
        async def ticker():
            while not ticks["stop"]:
                ticks["n"] += 1
                await asyncio.sleep(0.001)

        task = asyncio.create_task(ticker())
        await cm.save_context_backup()
        ticks["stop"] = True
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(measure())
    print("同步存储层 %.1f ms；to_thread 期间 ticker 推进 %d 次" % (sync_ms, ticks["n"]))
    assert ticks["n"] > 0

    cm2 = ContextManager(cfg, {}, GlobalState())
    cm2.load_context_backup()
    assert len(cm2.groups) == 200
    assert len(cm2.get_group_state(0).context) == 50


def test_concurrent_saves_are_serialized(tmp_path):
    """两次并发保存仍走同一把锁，结果与串行执行一致。"""
    cm, cfg = _build(tmp_path, groups=50, msgs=20)

    async def run_two():
        await asyncio.gather(cm.save_context_backup(), cm.save_context_backup())

    asyncio.run(run_two())
    cm2 = ContextManager(cfg, {}, GlobalState())
    cm2.load_context_backup()
    assert len(cm2.groups) == 50
    assert len(cm2.get_group_state(0).context) == 20



def test_restore_reads_messages_and_ids_from_one_snapshot(tmp_path, monkeypatch):
    _, cfg = _build(tmp_path, groups=0)
    writer = ContextBackupStore(cfg)
    reader = ContextBackupStore(cfg)
    writer.save({1: ([{"message": "old"}], [1])})
    open_connection = reader._open

    def open_with_concurrent_save(path, row_factory=False):
        conn = open_connection(path, row_factory)
        if row_factory:
            def before_query(sql):
                if sql.startswith("SELECT group_id, message_id FROM processed_ids"):
                    writer.save({1: ([{"message": "new"}], [2])})
            conn.set_trace_callback(before_query)
        return conn

    monkeypatch.setattr(reader, "_open", open_with_concurrent_save)
    rows, ids = reader.load()
    assert rows[0][2] == "old" and ids == [(1, 1)]
    assert writer.load()[1] == [(1, 2)]


def test_legacy_migration_does_not_overwrite_newer_save(tmp_path, monkeypatch):
    path = tmp_path / "ctx.json"
    path.write_text('{"1": [{"message":"obsolete"}]}')
    cfg = SimpleNamespace(CONTEXT_BACKUP_PATH=str(path))
    store = ContextBackupStore(cfg)
    migrate = store.migrate_from_json

    def save_before_import(legacy_path):
        ContextBackupStore(cfg).save({1: ([{"message": "current"}], [8])})
        migrate(legacy_path)

    monkeypatch.setattr(store, "migrate_from_json", save_before_import)
    rows, ids = store.load()
    assert rows[0][2] == "current" and ids == [(1, 8)]


def test_legacy_backup_with_utf8_signature(tmp_path):
    path = tmp_path / "old.json"
    path.write_text('{"1":[{"message":"旧消息"}]}', encoding="utf-8-sig")
    store = ContextBackupStore(SimpleNamespace(CONTEXT_BACKUP_PATH=str(path)))
    rows, _ = store.load()
    assert [row[2] for row in rows] == ["旧消息"]


def test_partial_legacy_backup_recovers_independent_fields(tmp_path):
    import json

    path = tmp_path / "old.json"
    path.write_text(json.dumps({
        "1": {"messages": None, "processed_ids": ["8", 2**75, "9"]},
        "2": {"messages": [{"message": "保留"}], "processed_ids": None},
        "3": [{"user_id": {}, "message": "损坏"}, {"message": "正常"}],
        str(2**70): [{"message": "非法群号"}],
    }), encoding="utf-8")
    store = ContextBackupStore(SimpleNamespace(CONTEXT_BACKUP_PATH=str(path)))
    rows, ids = store.load()
    assert [(row[0], row[2]) for row in rows] == [(2, "保留"), (3, "正常")]
    assert sorted(ids) == [(1, 8), (1, 9)]
    assert store.load() == (rows, ids)
    assert path.with_suffix(".json.migrated").exists()


async def test_cancelled_save_cannot_overwrite_next_snapshot(tmp_path, monkeypatch):
    import threading

    cm, cfg = _build(tmp_path, groups=0)
    started = threading.Event()
    resume = threading.Event()
    finished = threading.Event()
    save = cm._backup.save

    def write(snapshot):
        if len(snapshot[1][0]) == 1:
            started.set()
            try:
                assert resume.wait(5)
                return save(snapshot)
            finally:
                finished.set()
        return save(snapshot)

    monkeypatch.setattr(cm._backup, "save", write)
    cm.add_context(1, 2, "旧")
    old = asyncio.create_task(cm.save_context_backup())
    try:
        assert await asyncio.to_thread(started.wait, 5)
        old.cancel()
        await asyncio.gather(old, return_exceptions=True)
        cm.add_context(1, 2, "新")
        new = asyncio.create_task(cm.save_context_backup())
        await asyncio.wait({new}, timeout=0.2)
    finally:
        resume.set()
    assert await asyncio.to_thread(finished.wait, 5)
    await new
    assert [r[2] for r in ContextBackupStore(cfg).load()[0]] == ["旧", "新"]
