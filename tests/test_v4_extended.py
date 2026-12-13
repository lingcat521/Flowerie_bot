import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.business.privacy import TOOL, current_view
from src.business.shared import SharedMemory
from src.business.store import Store
from src.business.threads import focus, mark_turn
from src.runtime.workflows import Workflows
from src.services.qzone_auto import QzoneAutoPoster
from tests.test_router_regression import build_router, make_config
from tests.test_tagged_memory import GROUP, LOCAL, OTHER, PRIVATE, WX, connect, index
from tests.test_v4_workflows import NOW, request


@pytest.fixture
def flow(tmp_path):
    router = build_router()[0]
    db = Store(str(tmp_path / "data.db"))
    flow = Workflows(db, router, None, None, {}, None, None, lambda: NOW)
    yield flow
    db.close()


async def test_unbind_even_after_expansion(flow):
    service = flow.memory
    service.save(OTHER, WX, "饮品=乌龙茶")
    await connect(service)

    async def generate():
        view = current_view.get()
        tag = index(view)[0]["tag"]
        assert "乌龙茶" in await view.wrap([], None)[1](TOOL, {"tag": tag})
        await service.identities.pair(OTHER, "/解绑", "", 20)
        return "乌龙茶", None

    assert "变动" in (await service.run(LOCAL, PRIVATE, "喝什么", generate))[0]


async def test_explicit_ai_memory_off_blocks_all_tags(flow):
    flow.memory.save(LOCAL, PRIVATE, "饮品=乌龙茶")
    flow.config.AI_MEMORY_ENABLED = False

    async def generate():
        assert not current_view.get().prompt()
        return "空", None

    assert await flow.memory.run(LOCAL, PRIVATE, "还记得吗", generate) == ("空", None)


async def test_scope_is_checked_against_recipient(flow):
    flow.memory.save(LOCAL, PRIVATE, "昵称=薄荷", True)

    async def generate():
        assert not current_view.get().prompt()
        return "无", None

    await flow.memory.run(LOCAL, flow.room(-999), "昵称", generate)


async def test_forget_does_not_cross_legacy_sessions(flow):
    flow.memory.save(LOCAL, GROUP, "饮品=牛奶")
    flow.memory.save(LOCAL, PRIVATE, "饮品=乌龙茶")
    await flow.forget(123, 456, "牛奶")
    assert [f.text for f in flow.memory.read(LOCAL, PRIVATE)] == ["饮品=乌龙茶"]
    assert await flow.forget(123) == 0
    assert await flow.forget(-456, 456) == 1


async def test_opaque_user_id_and_recheck(flow):
    flow.memory.save(OTHER, WX, "昵称=薄荷", True)
    allowed = True

    async def generate():
        nonlocal allowed
        view = current_view.get()
        tag = index(view)[0]["tag"]
        allowed = False
        assert await view.wrap([], None)[1](TOOL, {"tag": tag}) == "标签不可用"
        return "无", None

    await flow.memory.run(OTHER, WX, "昵称", generate, authorize=lambda: allowed)


async def test_task_digest_resolves_changes_and_withdrawals(flow):
    before = flow.agenda.execute(request("/决议 周四更新", moderator=True), NOW)
    uid = before.split()[0]
    await flow.digest(123, "2026-12-12", NOW)
    flow.agenda.execute(request(f"/修订 {uid} 周五更新", moderator=True), NOW + 1)
    flow.agenda.execute(request("/决议 新议题", moderator=True), NOW + 1)
    text = flow.agenda.execute(request("/回顾 2026-12-12"), NOW + 2)
    assert "周五" in text and "新议题" not in text and "周四" not in text
    flow.agenda.execute(request(f"/取消 {uid}", moderator=True), NOW + 3)
    assert "周五" not in flow.agenda.execute(request("/回顾 2026-12-12"), NOW + 4)


async def test_qzone_review_and_double_confirmation(flow, monkeypatch):
    monkeypatch.setenv("FLOWERIE_QZONE_REVIEW", "true")
    registry = Mock()
    registry.describe_pool = AsyncMock(return_value=[])
    registry.call_tool = AsyncMock(return_value='{"ok": true, "tid":"r"}')
    chat = AsyncMock(return_value=('{"content":"今天读了哪些书？"}', None, False))
    poster = QzoneAutoPoster(make_config(), lambda: registry, chat)
    poster.editorial = flow.editorial
    result = await poster.once()
    assert result["status"] == "draft"
    assert "读了" in await flow.editorial.moderate("/草稿 查看 " + result["uid"], poster.publish_payload)
    registry.call_tool.assert_not_awaited()
    await asyncio.gather(
        *(flow.editorial.moderate("/草稿 发布 " + result["uid"], poster.publish_payload) for _ in range(2))
    )
    registry.call_tool.assert_awaited_once()


def test_parallel_topics_and_explicit_quote():
    history = []

    def add(uid, text, quoted=None):
        history.append({"user_id": uid, "message": text, "time": NOW + len(history)})
        return mark_turn(history, SimpleNamespace(message_id=len(history), reply_id=quoted), False)

    add(1, "服务器升级")
    add(2, "明天吃面")
    turn = add(1, "刚才那个呢")
    assert turn["relation"] == "follow_up" and "服务器升级" in focus(history, turn, "")
    add(1, "周末放假")
    assert add(1, "刚才那个呢")["relation"] == "ambiguous"
    turn = add(1, "刚才那个呢", 2)
    assert "明天吃面" in focus(history, turn, "")


def test_duplicate_does_not_erase_history(flow):
    service = SharedMemory(flow.store, None, flow.config, clock=lambda: NOW)
    first = service.save(LOCAL, GROUP, "甜度=五分糖")
    second = service.save(LOCAL, PRIVATE, "甜度=少糖")
    assert second == service.save(LOCAL, PRIVATE, "甜度=少糖")
    service.save(LOCAL, PRIVATE, "饮品=果茶")
    entries = service.read(LOCAL, PRIVATE)
    assert len(entries) == 3 and len([x for x in entries if x.status == "current"]) == 2
    assert next(r for r in entries if r.ref == first[0]).status == "expired"


def test_scoped_search_keeps_current_versions_and_origin(flow):
    uid = flow.agenda.execute(request("/决议 旧版计划", moderator=True), NOW).split()[0]
    flow.agenda.execute(request("/修订 " + uid + " 新版计划", moderator=True), NOW + 1)
    flow.agenda.execute(request("/待办 他人计划", "other"), NOW)
    flow.documents.stage(GROUP, "456", "test.txt", "版本计划", NOW)
    req = request("/收录")
    flow.documents.execute(req, NOW, flow.documents.take(req, NOW))
    found = flow.documents.execute(request("/检索 计划"), NOW + 2)
    assert "新版计划" in found and "v2" in found and "L1" in found
    assert "他人" not in found and "旧版" not in found


async def test_private_multi_user_without_mention_still_passes_policy(flow):
    from src.adapters.proto import InternalEvent
    from src.core.account_scope import AccountRouter, AccountScope
    from src.services.reply_policy import wrap_event_callback_with_session

    sender = Mock(send_private=AsyncMock(return_value=True))
    scope = AccountScope("wx", "wechat", sender, make_config(ANTI_SPAM_ENABLED=False, USER_AI_CALL_MIN_INTERVAL=0))
    runtime = SimpleNamespace(scope=scope, platform_id="wechat")
    flow.runtimes["wx"] = runtime
    router = AccountRouter()
    flow.allowed = lambda room: room == WX
    router.private_allowed = flow.private_allowed
    flow.memory.save(OTHER, WX, "饮品=鲜榨梨汁", True)

    async def model(**kwargs):
        view = current_view.get()
        assert index(view)[0]["隐私"] == "高"
        return "好", None

    async def handle(runtime, event):
        async def call(text, ctx, scope):
            return (await flow.account_chat(scope, text, ctx, SimpleNamespace(chat_once=model)))[0]

        await router.process_event(runtime.scope, event, ai_call=call)

    dispatch = wrap_event_callback_with_session(handle, router)
    for n, scene in enumerate(("friend", "stranger")):
        await dispatch(
            runtime,
            InternalEvent(
                scope="private", kind="message", scene=scene, actor_id=456, message_id=n + 1, text="有记录吗"
            ),
        )
    assert sender.send_private.await_count == 1
    assert current_view.get() is None


async def test_webhook_owns_http_session_through_headers_restart_and_cancellation(monkeypatch):
    import aiohttp
    from aiohttp import web

    from src.transport.universal_connections import UniversalConnection

    sessions = []
    real = aiohttp.ClientSession

    def record(*args, **opts):
        session = real(*args, **opts)
        sessions.append(session)
        return session

    monkeypatch.setattr(aiohttp, "ClientSession", record)

    async def answer(req):
        assert req.headers["X-Test"] == "flowerie"
        return web.json_response({"retcode": 0, "status": "ok", "data": {}})

    app = web.Application()
    app.router.add_post("/get_login_info", answer)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    conn = UniversalConnection(
        "acct",
        "http_webhook",
        "onebot11",
        {"url": f"http://127.0.0.1:{runner.addresses[0][1]}", "headers": {"X-Test": "flowerie"}},
        lambda *a: None,
    )
    try:
        for cancel in (False, True):
            task = asyncio.create_task(conn.run())
            assert await conn.wait_state("online")
            assert (await conn.request("get_login_info"))["ok"]
            assert (await conn.request("get_login_info"))["ok"]
            assert not sessions[-1].closed
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                await asyncio.gather(conn.stop(), conn.stop())
                await task
            assert sessions[-1].closed
            assert not (await conn.request("get_login_info"))["ok"]
        assert len(sessions) == 2
    finally:
        await conn.stop()
        for session in sessions:
            await session.close()
        await runner.cleanup()


async def test_injected_poster_remains_caller_owned():
    from src.transport.universal_connections import UniversalConnection

    poster = AsyncMock(return_value=(200, '{"retcode":0,"status":"ok","data":{}}'))
    conn = UniversalConnection(
        "acct", "http_webhook", "onebot11", {"url": "http://fixture.invalid"}, lambda *a: None, poster=poster
    )
    assert (await conn.request("get_login_info"))["ok"]
    await conn.stop()
    poster.aclose.assert_not_awaited()


async def test_ws_reconnect_closes_previous_connection_before_replacement():
    from src.transport.transports import ReconnectPolicy
    from src.transport.universal_connections import UniversalConnection

    created = []

    async def connect(*args, **kwargs):
        channel = Mock()
        channel.close = AsyncMock()
        channel.recv = AsyncMock(side_effect=ConnectionError("gone"))
        if created:
            channel.recv = asyncio.Event().wait
        created.append(channel)
        return channel

    conn = UniversalConnection(
        "bot",
        "forward_ws",
        "onebot11",
        {"url": "ws://fixture.invalid"},
        lambda *args: None,
        connector=connect,
        reconnect_policy=ReconnectPolicy(attempts=4, base_delay=0.01),
    )
    task = asyncio.create_task(conn.run())
    try:
        async with asyncio.timeout(5):
            while len(created) < 2:
                await asyncio.sleep(0.01)
        created[0].close.assert_awaited_once()
    finally:
        await conn.stop()
        await task
    created[1].close.assert_awaited_once()
