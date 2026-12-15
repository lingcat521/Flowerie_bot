"""取消传播与资源释放测试（场景 5/11/12）。"""
import asyncio
import tempfile
import threading

import pytest

from src.services.memory_manager import MemoryManager
from tests.test_router_regression import build_router


async def test_ai_request_cancellation_releases_semaphore():
    """真实获取点 _do_active_chat 被取消：semaphore 释放，且后续 AI 请求可继续。"""
    from tests.test_router_regression import make_config
    router, _config, ai, sender, _mm = build_router(
        make_config(MAX_CONCURRENT_AI=1, USER_AI_CALL_MIN_INTERVAL=0))
    calls = []
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def hung_chat(**kwargs):
        calls.append("hung")
        entered.set()
        try:
            await asyncio.sleep(60)  # 永不返回
        except asyncio.CancelledError:
            cancelled.set()
            raise

    ai.chat_once = hung_chat
    router.policy_engine.add_context(123, 456, "大家聊点什么", is_bot=False)

    task = asyncio.create_task(router._do_active_chat(123))
    await asyncio.wait_for(entered.wait(), timeout=5)
    assert calls == ["hung"], "被测路线未真正进入 AI 调用"
    assert router.process_semaphore.locked(), "AI 在途期间应持有 process_semaphore"

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled.is_set(), "AI 请求未收到取消传播"
    assert not router.process_semaphore.locked(), "取消后 semaphore 未释放"

    async def quick_chat(**kwargs):
        calls.append("quick")
        return "后续正常回复", None

    ai.chat_once = quick_chat
    await asyncio.wait_for(router._do_active_chat(123), timeout=5)
    assert calls == ["hung", "quick"], "取消后后续 AI 请求未正常执行"
    assert any("后续正常回复" in str(message) for _gid, message in sender.sent)


async def test_cancelled_memory_write_does_not_corrupt():
    """记忆写入中途被取消：数据库不损坏，后续写入正常。

    asyncio.to_thread 的 commit 一旦发出无法取消（线程会跑完），
    因此"第一笔"可能已落库也可能未落库——两种结果都合法，关键是库完好。
    """
    tmp = tempfile.TemporaryDirectory()
    try:
        mm = MemoryManager(f"{tmp.name}/m.db")

        task = asyncio.create_task(mm.append_memory_text(1, 10, "第一笔"))
        await asyncio.sleep(0)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        # 取消后仍可正常写入与读取
        await mm.append_memory_text(1, 10, "第二笔")
        notes = mm.get_user_notes(1, 10)
        assert "第二笔" in notes
        assert len(notes) in (1, 2)  # 第一笔可能已落库（线程不可取消）
        mm.close()
    finally:
        tmp.cleanup()


async def test_cancellation_not_swallowed_by_except_exception():
    """except Exception 不吞 CancelledError（CancelledError 是 BaseException）。"""
    caught = []

    async def work():
        try:
            await asyncio.sleep(60)
        except Exception as e:  # noqa: BLE001
            caught.append(e)
            raise

    task = asyncio.create_task(work())
    await asyncio.sleep(0)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    # except Exception 没有捕获到 CancelledError
    assert caught == []
    assert task.cancelled()


async def test_to_thread_commit_not_blocked_by_cancel():
    """asyncio.to_thread 的 commit 被取消：线程内提交仍完成，数据不丢。"""
    tmp = tempfile.TemporaryDirectory()
    try:
        from src.repositories.sqlite_repository import SQLiteMemoryRepository

        repo = SQLiteMemoryRepository(f"{tmp.name}/m.db")
        repo.insert_note(__import__("src.repositories.base", fromlist=["MemoryNote"]).MemoryNote(
            user_id=1, group_id=10, text="数据"))
        started = threading.Event()
        done = threading.Event()

        def commit_and_signal():
            started.set()
            try:
                repo.commit()
            finally:
                done.set()

        task = asyncio.create_task(asyncio.to_thread(commit_and_signal))
        await asyncio.wait_for(asyncio.to_thread(started.wait, 5), timeout=5)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert await asyncio.wait_for(asyncio.to_thread(done.wait, 5), timeout=5), "commit 线程未完成"
        repo.close()
        # 重新打开验证数据落盘
        repo2 = SQLiteMemoryRepository(f"{tmp.name}/m.db")
        assert len(repo2.list_all_notes()) == 1
        repo2.close()
    finally:
        tmp.cleanup()
