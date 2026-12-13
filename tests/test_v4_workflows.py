"""End-to-end command and workflow contracts, without real outbound platform writes."""

import asyncio
import json
import os
import uuid
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from src.business.agenda import Agenda, Request, parse_time, zone
from src.business.delivery import Reminders
from src.business.documents import Documents
from src.business.editorial import Editorial
from src.business.store import Room, Store
from src.identity.session import SessionKey
from src.runtime.business_outbox import BusinessOutbox
from src.runtime.workflows import Workflows
from src.services.ai_client import AIClient
from src.services.business_config import AUTO_REPLY_POLICY_KEY, BUSINESS_ENABLED_KEY, set_account
from src.services.qzone_auto import QzoneAutoPoster
from src.services.sender import Sender
from tests.test_account_assembly import _start_with_gateways, _Stores
from tests.test_business_event_ingress import _at_message, _make_b2_world, _session_key, _wait_for
from tests.test_private_chat_router import _group_event, _private_event, build_private_router
from tests.test_router_regression import build_router, make_config

TZ = zone("Asia/Shanghai")
NOW = int(datetime(2026, 12, 12, 12, tzinfo=TZ).timestamp())
ROOM = Room("default", SessionKey("10001", "group", "123"))


@pytest.fixture
def store(tmp_path):
    db = Store(str(tmp_path / "work.db"))
    yield db
    db.close()


def request(text, actor="456", **kw):
    return Request(ROOM, actor, text, **kw)


@pytest.mark.parametrize(
    "clock,minutes", [("20分钟后", 20), ("明天08:30", 1230), ("2026-12-12T12:45", 45), ("1h", 60), ("后天12:00", 2880)]
)
def test_clock(clock, minutes):
    assert parse_time(clock, NOW, TZ) == NOW + minutes * 60


@pytest.mark.parametrize("clock", ["0m", "-1h", "过会", "今天9:30", "今天25:01", "31天", "2026-12-32T14:00"])
def test_uncertain_or_invalid_time_never_guessed(clock):
    with pytest.raises(ValueError):
        parse_time(clock, NOW, TZ)


@pytest.mark.parametrize("postgres", [False, True])
async def test_restart_claim_and_concurrency(tmp_path, postgres):
    path = os.getenv("TEST_POSTGRES_URL") if postgres else str(tmp_path / "restart.db")
    if not path:
        pytest.skip("TEST_POSTGRES_URL required")
    room = Room("multi", SessionKey(uuid.uuid4().hex, "group", "007", "segment|thread"))
    one = Store(path, postgres=postgres)
    command = Request(room, "A", "/提醒 1分钟后 检查备份", "message-1")
    try:
        agenda = Agenda(one, TZ.key)
        replies = await asyncio.gather(*(asyncio.to_thread(agenda.execute, command, NOW) for _ in range(8)))
        assert len(set(replies)) == 1
        assert len(one.items(room, "task", NOW)) == 1
    finally:
        one.close()
    a, b = Store(path, postgres=postgres), Store(path, postgres=postgres)
    try:

        async def slow(*args):
            await asyncio.sleep(0.03)
            return "accepted"

        send = AsyncMock(side_effect=slow)
        clocks = [Reminders(x, make_config(), TZ, lambda _: True, send) for x in (a, b)]
        await asyncio.gather(*(clock.tick(NOW + 60) for clock in clocks))
        await clocks[0].tick(NOW + 61)
        sent = [call for call in send.await_args_list if call.args[0] == room]
        assert len(sent) == 1
        (item,) = b.items(room, "task", NOW + 61)
        assert item.state == "notified"
        assert [x[-1] for x in a.history(room, item.uid)] == ["open", "unknown", "notified"]
        assert b.delete(item)
        assert not a.history(room, item.uid)
    finally:
        a.close()
        b.close()


async def test_delivery_uncertain_never_retries(store):
    agenda = Agenda(store, TZ.key)
    uid = agenda.execute(request("/提醒 1m 备份"), NOW).split()[0]
    send = AsyncMock(side_effect=TimeoutError)
    timer = Reminders(store, make_config(), TZ, lambda _: True, send)
    await timer.tick(NOW + 60)
    await timer.tick(NOW + 160)
    assert send.await_count == 1
    assert store.get(ROOM, uid, NOW + 160).state == "unknown"
    with pytest.raises(ValueError):
        agenda.execute(request("/改期 " + uid + " 1h"), NOW + 161)


async def test_cancel_wins_against_stale_claim(store):
    agenda = Agenda(store, TZ.key)
    uid = agenda.execute(request("/提醒 1m 编译"), NOW).split()[0]
    (stale,) = store.ready(NOW + 60)
    with pytest.raises(ValueError):
        agenda.execute(request("/取消 " + uid, "789"), NOW + 60)
    agenda.execute(request("/改期 " + uid + " 1h"), NOW + 60)
    assert not store.change(stale, "unknown", "clock", "claim", NOW + 60)
    agenda.execute(request("/完成 " + uid), NOW + 61)
    assert not store.ready(NOW + 3700)


async def test_quiet_window_disabled_and_stale(store):
    agenda = Agenda(store, TZ.key)
    uid = agenda.execute(request("/提醒 1m 备份"), NOW).split()[0]
    send = AsyncMock()
    timer = Reminders(store, make_config(NIGHT_SILENCE_START=23, NIGHT_SILENCE_END=7), TZ, lambda _: False, send)
    assert timer.quiet(NOW + 12 * 3600)
    await timer.tick(NOW + 61)
    assert store.ready(NOW + 62) == []
    await timer.tick(NOW + 20 * 3600)
    assert store.get(ROOM, uid, NOW + 20 * 3600).state == "missed"
    send.assert_not_awaited()


def test_review_updates_and_group_permissions(store):
    agenda = Agenda(store, TZ.key)
    with pytest.raises(ValueError):
        agenda.execute(request("/决议 周六上线"), NOW)
    uid = agenda.execute(request("/决议 周六上线", moderator=True), NOW).split()[0]
    agenda.execute(request(f"/修订 {uid} 周日上线", moderator=True), NOW + 1)
    ask = agenda.execute(request("/问题 谁负责"), NOW).split()[0]
    agenda.execute(request(f"/答复 {ask} 小明"), NOW + 2)
    agenda.execute(request("/待办 个人事务", "other"), NOW)
    text = agenda.execute(request("/回顾"), NOW + 3)
    assert "周日上线" in text and "小明" in text and "周六" not in text and "个人事务" not in text
    agenda.execute(request(f"/取消 {uid}", moderator=True), NOW + 4)
    assert "上线" not in agenda.execute(request("/回顾"), NOW + 5)


def test_review_before_resolution_and_appeal(store):
    agenda = Agenda(store, TZ.key)
    uid = agenda.execute(request("/举报 刷屏", reply_id="111"), NOW).split()[1]
    with pytest.raises(ValueError):
        agenda.execute(request("/复核 " + uid), NOW)
    with pytest.raises(ValueError):
        agenda.execute(request("/结案 " + uid + " 直接关闭", moderator=True), NOW)
    agenda.execute(request("/复核 " + uid, "admin", moderator=True), NOW)
    agenda.execute(request("/结案 " + uid + " 已核实", "admin", moderator=True), NOW)
    assert "复核中" in agenda.execute(request("/申诉 " + uid + " 还有证据"), NOW)
    assert store.get(ROOM, uid, NOW).data["evidence"] == "111"


def test_document_search_version_scope_and_expiry(store):
    docs = Documents(store)
    capture = request("/收录 示例")
    docs.stage(ROOM, "456", "one.txt", "a\n旧版", NOW)
    assert not store.items(ROOM, "document", NOW)
    assert docs.take(request("/收录", "999"), NOW) is None
    one = docs.execute(capture, NOW, docs.take(capture, NOW)).split()[1]
    assert one in docs.execute(capture, NOW, docs.take(capture, NOW))
    docs.stage(ROOM, "456", "two.txt", "a\n新版", NOW)
    two = docs.execute(capture, NOW, docs.take(capture, NOW)).split()[1]
    assert "L2 新版" in docs.execute(request("/检索 新版"), NOW)
    assert "+新版" in docs.execute(request(f"/对比 {one} {two}"), NOW)
    assert "暂无" not in docs.execute(request("/资料"), NOW)
    assert one not in docs.execute(request("/资料", "789"), NOW)
    assert one not in docs.execute(Request(Room("multi", ROOM.session), "456", "/资料"), NOW)
    docs.execute(request("/删资料 " + one), NOW)
    assert not store.get(ROOM, one, NOW)
    assert docs.take(capture, NOW + 301) is None
    assert not store.items(ROOM, "document", NOW + 7 * 86400)


async def test_router_default_private_and_daily(store):
    router, cfg, ai, sender, _ = build_private_router()
    sender.send_business_text = AsyncMock(return_value=True)
    plugins = SimpleNamespace(dispatch_event=AsyncMock())
    flow = Workflows(store, router, None, None, {}, None, plugins, lambda: NOW)
    router.workflows = flow
    await router.process_event(_private_event("/待办 私聊任务"))
    await router.process_event(_group_event("/问题 如何升级"))
    assert ai.calls == 0
    assert sender.send_business_text.await_count == 2
    assert "私聊任务" in flow.agenda.review(flow.room(-456), "456", NOW)
    assert "私聊任务" not in flow.agenda.review(flow.room(123), "456", NOW)
    await flow.digest(123, "2026-12-12", NOW)
    await flow.digest(123, "2026-12-12", NOW)
    plugins.dispatch_event.assert_awaited_once()
    payload = plugins.dispatch_event.await_args.args[1]
    assert payload["counts"]["question"] == 1 and "如何升级" not in str(payload)


async def test_real_gateway_toggle_and_replay(tmp_path, store):
    stores = _Stores(tmp_path)
    router = build_router()[0]

    async def handle(rt, ev, key):
        return await flow.multi(rt, ev, key)

    gateway, repo, _, ai, assembler, runtimes = await _make_b2_world(
        stores, tmp_path=tmp_path, toggle=lambda _: True, business_handler=handle
    )
    try:
        account = _session_key().account_id
        set_account(stores.config, account, BUSINESS_ENABLED_KEY, True)
        set_account(stores.config, account, AUTO_REPLY_POLICY_KEY, "all")
        flow = Workflows(
            store,
            router,
            stores.config,
            BusinessOutbox(repo),
            {r.account_id: r for r in runtimes},
            None,
            None,
            lambda: NOW,
        )
        await _start_with_gateways(assembler, runtimes)
        assert await gateway.wait_for_client()
        frame = _at_message()
        frame["message"][-1]["data"]["text"] = frame["raw_message"] = "/待办 备份"
        await gateway.push_event(frame)
        assert await _wait_for(lambda: gateway.sent_messages, 3)
        await gateway.push_event(frame)
        set_account(stores.config, account, AUTO_REPLY_POLICY_KEY, "off")
        await gateway.push_event(dict(frame, message_id=7002))
        assert await _wait_for(lambda: repo.get_message_by_upstream(_session_key(), "7002", "message"))
        assert ai.calls == 0 and len(gateway.sent_messages) == 1
        assert len(store.items(Room("multi", _session_key()), "task", NOW)) == 1
    finally:
        await assembler.stop_all()
        await gateway.stop()
        repo.close()
        stores.close()


async def test_sender_keeps_business_ids_and_plain_segments():
    sender = Sender(make_config())
    sender._post = AsyncMock(return_value={"ok": True})
    assert await sender.send_business_text(123, "a" * 100, private=False)
    assert sender._post.await_args.args[1]["message"][0]["data"]["text"] == "a" * 100


async def test_public_drafts_do_not_read_group_context_and_replay(store):
    reg = Mock()
    reg.describe_pool = AsyncMock(return_value=[])
    reg.call_tool = AsyncMock(return_value='{"ok":true,"tid":"01"}')
    context = Mock()
    context.groups = {777: Mock()}
    context.get_context_text.return_value = "群聊内容不可公开"
    chat = AsyncMock(return_value=('{"content":"喜欢{云}吗","images":[]}', None, False))
    poster = QzoneAutoPoster(make_config(), lambda: reg, chat, context_provider=context)
    poster.editorial = Editorial(store, ROOM, lambda: NOW)
    assert (await poster.once())["tid"] == "01"
    assert await poster.once() is None
    context.get_context_text.assert_not_called()
    reg.call_tool.assert_awaited_once()
    chat.return_value = ('{"content":"其他","images":["unknown.png"]}', None, False)
    assert await poster.once() is None
    assert reg.call_tool.await_count == 1


async def test_model_routes_and_full_json(monkeypatch):
    monkeypatch.setenv("FLOWERIE_MODEL_EDITORIAL", "draft")
    cfg = make_config(DEEPSEEK_MODEL="default", DEEPSEEK_API_KEY="unit", DEEPSEEK_API_URL="https://fixture.invalid")
    ai = AIClient(cfg, Mock())
    content = json.dumps({"content": "clouds" * 40})

    def send(req):
        payload = json.loads(req.content)
        assert payload["model"] == "draft" and "tools" not in payload
        assert "secret" not in str(payload)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        ai.client = client
        assert await ai.chat_once("compose", "secret", purpose="editorial", tools=[{}]) == (content, None)
