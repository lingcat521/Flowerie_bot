"""B2 业务事件接入验收测试（计划书 §三 B2）。

做法：**进程内 ReferenceGateway**（tests/fixtures/reference_gateway，[FIXTURE] 证据等级）
扮 OB11 forward_ws 网关，OB11 帧从 forward_ws 进站 → AccountRuntimeAssembler 装配 →
BusinessEventDispatcher（包在原 router_event_handler 外层）验收：

- 真实协议入站 → 装配 → 会话查到（external_id 为字符串）→ 消息落库（record_message）；
- 业务关闭 → 事件透传原路由（旧路由仍能处理，假 AI 断言回复发出）；
- 业务启用且判定「已处理」→ 原路由不再处理（无双答，精确断言）；
- 机器人自身回声（actor == self user_id）只更新回执，不建会话不入箱；
- 业务分发器抛异常 → 降级交还原路由 + 日志带 account_id；
- 同事件重放：record_message 第二次返 False，不重复触发；
- 3.0 路径事件进插件总线（假 manager 断言 dispatch_event 被调，异常被隔离）。

全程 loopback，不联网、不需要真机；真机验收仍为 BLOCKED BY EXTERNAL DEPENDENCY。
"""

import asyncio
import time

import pytest

from src.core.account_scope import AccountRouter
from src.identity.session import SessionKey
from src.repositories.business_repository import BusinessRepository
from src.runtime.account_assembly import AccountRuntimeAssembler, router_event_handler
from src.runtime.business_event_ingress import (
    BUSINESS_TOGGLE_KEY,
    BusinessEventDispatcher,
    plugin_event_payload,
)
from src.transport.universal_connections import UniversalConnectionManager
from tests.fixtures.reference_gateway import ReferenceGateway
from tests.test_account_assembly import _seed, _start_with_gateways, _Stores

_SELF_USER_ID = "100200300"  # 网关自报账号身份（与 self_identity 一致）


@pytest.fixture
def stores(tmp_path):
    """复用 test_account_assembly 的三库夹具（identity/config_store/vault）。"""
    bundle = _Stores(tmp_path)
    yield bundle
    bundle.close()


class _CountingAiCall:
    """假 AI 调用：计数 + 固定回复（断言「router 是否被调用」）。"""

    def __init__(self, reply: str = "stub-reply") -> None:
        self.reply = reply
        self.calls = 0

    async def __call__(self, user_message: str, context_text: str, scope) -> str:
        self.calls += 1
        return self.reply


class _FakePluginManager:
    """假插件管理器：记录 dispatch_event 调用，可编排异常（断言隔离）。"""

    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list = []
        self.fail = fail

    async def dispatch_event(self, event_type: str, payload: dict) -> list:
        self.calls.append((event_type, payload))
        if self.fail:
            raise RuntimeError("plugin boom")
        return []


async def _make_b2_world(
    stores: _Stores, *, tmp_path, toggle, business_handler=None, plugin_manager=None, ai_call=None
):
    """单账号 OB11 世界：网关 + 装配 + 业务分发器（包原路由）。"""
    gateway = ReferenceGateway(
        protocol="onebot11",
        impl_name="reference-bridge",
        self_identity={"platform": "qq", "user_id": _SELF_USER_ID},
        event_id_mode="none",
    )  # OB11 无统一事件 ID（真实形态）
    await gateway.start()
    _seed(
        stores,
        platform_id="qq",
        account_id="acc_qq_demo",
        connection_id="conn_qq_demo",
        transport="forward_ws",
        protocol="onebot11",
        self_identity={"platform": "qq", "user_id": _SELF_USER_ID},
        params={"url": "ws://127.0.0.1:%d" % gateway.actual_port, "auth_ref": stores.auth_ref},
    )

    repo = BusinessRepository(str(tmp_path / "business.db"))
    router = AccountRouter()
    counting_ai = ai_call if ai_call is not None else _CountingAiCall()
    dispatcher = BusinessEventDispatcher(
        repo=repo,
        router=router,
        toggle=toggle,
        fallback=router_event_handler(router, counting_ai),
        business_handler=business_handler,
        plugin_manager=plugin_manager,
    )
    manager = UniversalConnectionManager()
    dispatch_done = asyncio.Queue()

    async def _tracked_dispatch(runtime, event):
        try:
            return await dispatcher.dispatch(runtime, event)
        finally:
            dispatch_done.put_nowait(event)

    dispatcher._test_dispatch_done = dispatch_done
    assembler = AccountRuntimeAssembler(
        stores.repo, stores.config, stores.creds, manager, router=router, on_event_out=_tracked_dispatch
    )
    runtimes = await assembler.assemble_all()
    return gateway, repo, dispatcher, counting_ai, assembler, runtimes


def _session_key() -> SessionKey:
    """群 556677 的会话键（external_id 为字符串，design.md §1）。"""
    return SessionKey("acc_qq_demo", "group", "556677")


def _at_message(message_id=7001) -> dict:
    """@bot 的群消息事件帧（触发旧路由召唤判定 → 真实回复）。"""
    return {
        "time": int(time.time()),
        "post_type": "message",
        "message_type": "group",
        "sub_type": "normal",
        "user_id": 999111,
        "self_id": int(_SELF_USER_ID),
        "message_id": message_id,
        "group_id": 556677,
        "message": [
            {"type": "at", "data": {"qq": _SELF_USER_ID}},
            {"type": "text", "data": {"text": " 你好呀"}},
        ],
        "raw_message": " 你好呀",
        "sender": {"user_id": 999111, "nickname": "fixture-user"},
    }


async def _wait_for(predicate, timeout=10.0):
    """轮询等待谓词为真（事件链路是异步投递）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        await asyncio.sleep(0.02)
    return None


async def _wait_dispatches(dispatcher, count=1, timeout=10.0):
    """等待业务分发器完整跑完 N 次事件（确定性替代固定 sleep 观察窗）。"""
    queue = getattr(dispatcher, "_test_dispatch_done", None)
    assert queue is not None, "测试世界未注入 dispatch 完成队列"
    completed = []
    deadline = time.monotonic() + timeout
    while len(completed) < count:
        remaining = deadline - time.monotonic()
        assert remaining > 0, f"等待事件分发完成超时（已收到 {len(completed)}/{count}）"
        completed.append(await asyncio.wait_for(queue.get(), remaining))
    return completed


# ---------------------------------------------------------------- 入站：落库 + 会话
async def test_gateway_ingress_records_session_and_message(stores, tmp_path):
    """[FIXTURE] OB11 帧从 forward_ws 进站 → 装配 → 会话查到 + 消息落库。"""
    gateway, repo, _dispatcher, _ai, assembler, runtimes = await _make_b2_world(
        stores, tmp_path=tmp_path, toggle=lambda _aid: False
    )
    try:
        await _start_with_gateways(assembler, runtimes)
        assert await gateway.wait_for_client()
        await gateway.push_event(_at_message())

        session = await _wait_for(lambda: repo.get_session(_session_key()))
        assert session is not None, "业务会话未落库"
        assert session.external_id == "556677"  # 字符串，不转 int
        assert session.account_id == "acc_qq_demo"
        assert session.conversation_type == "group"
        assert session.business_state == "open"

        message = await _wait_for(lambda: repo.get_message_by_upstream(_session_key(), "7001", "message"))
        assert message is not None, "业务消息未落库"
        assert message.direction == "inbound"
        assert message.event_kind == "message"
        assert message.upstream_message_id == "7001"
    finally:
        await assembler.stop_all()
        await gateway.stop()
        repo.close()


# ---------------------------------------------------------------- 业务关闭：旧路由能处理
async def test_business_off_delegates_to_legacy_router(stores, tmp_path):
    """toggle=False → 事件透传原路由：假 AI 回复沿原账号出站。"""
    gateway, repo, _dispatcher, ai, assembler, runtimes = await _make_b2_world(
        stores, tmp_path=tmp_path, toggle=lambda _aid: False
    )
    try:
        await _start_with_gateways(assembler, runtimes)
        assert await gateway.wait_for_client()
        await gateway.push_event(_at_message())

        sent = await _wait_for(lambda: gateway.sent_messages[:1])
        assert sent is not None, "回复未到达网关（旧路由未处理）"
        assert sent[0]["action"] == "send_group_msg"
        assert sent[0]["group_id"] == "556677"
        assert sent[0]["message"] == "stub-reply"
        assert ai.calls == 1
    finally:
        await assembler.stop_all()
        await gateway.stop()
        repo.close()


# ---------------------------------------------------------------- 业务启用：无双答
async def test_business_on_no_double_answer(stores, tmp_path):
    """toggle=True 且业务判定已处理 → router 不再处理（ai_call 零调用 + 无出站）。"""
    handled_events: list = []

    async def _handler(runtime, event, session_key):
        handled_events.append((runtime.account_id, event, session_key))
        return True  # 业务已接管

    gateway, repo, dispatcher, ai, assembler, runtimes = await _make_b2_world(
        stores, tmp_path=tmp_path, toggle=lambda _aid: True, business_handler=_handler
    )
    try:
        await _start_with_gateways(assembler, runtimes)
        assert await gateway.wait_for_client()
        await gateway.push_event(_at_message())

        await _wait_for(lambda: len(handled_events) == 1)
        assert len(handled_events) == 1, "业务 handler 未收到事件"
        account_id, event, session_key = handled_events[0]
        assert account_id == "acc_qq_demo"
        assert event.kind == "message"
        assert session_key is not None
        assert session_key.external_id == "556677"  # 字符串

        # 等该次 dispatch 完整结束（含 mark_delivered / 潜在降级分支）再断言无双答
        await _wait_dispatches(dispatcher, 1)
        assert ai.calls == 0, "业务已处理时原路由仍调用 AI（双答）"
        assert gateway.sent_messages == [], "业务已处理时仍有出站消息（双答）"
    finally:
        await assembler.stop_all()
        await gateway.stop()
        repo.close()


# ---------------------------------------------------------------- 回声：只更新回执
async def test_self_echo_updates_receipt_only(stores, tmp_path):
    """机器人自身发出的回执（actor == self user_id）：只落 echo 行，不建会话不路由。"""
    handler_calls: list = []

    async def _should_not_run(runtime, event, session_key):  # 业务不应处理回声
        handler_calls.append((runtime.account_id, event))
        return True

    gateway, repo, dispatcher, ai, assembler, runtimes = await _make_b2_world(
        stores, tmp_path=tmp_path, toggle=lambda _aid: True, business_handler=_should_not_run
    )
    try:
        await _start_with_gateways(assembler, runtimes)
        assert await gateway.wait_for_client()
        await gateway.push_event(
            gateway.make_message_event(
                detail_type="group",
                group_id=556677,
                user_id=int(_SELF_USER_ID),
                message_id=9001,
                message_segments=[{"type": "text", "data": {"text": "我自己的回声"}}],
            )
        )

        echo = await _wait_for(lambda: repo.get_message_by_upstream(_session_key(), "9001", "message"))
        assert echo is not None, "回声未落回执"
        assert echo.direction == "echo"
        assert echo.text == "我自己的回声"

        # 等该事件 dispatch 完整结束再断言没有后续副作用
        await _wait_dispatches(dispatcher, 1)
        # 不建会话：无会话行
        assert repo.get_session(_session_key()) is None, "回声创建了业务会话"
        # 不入箱：本会话只有 echo 回执行，没有 inbound 收件行
        messages = repo.list_messages(_session_key())
        assert [m.direction for m in messages] == ["echo"], "回声进入收件箱（inbound）"
        # 不路由：AI 未被调用、无出站、业务未接管
        assert handler_calls == [], "业务 handler 处理了回声事件"
        assert ai.calls == 0, "回声被原路由处理（自回复风险）"
        assert gateway.sent_messages == []
    finally:
        await assembler.stop_all()
        await gateway.stop()
        repo.close()


# ---------------------------------------------------------------- 异常隔离：降级原路由
async def test_business_handler_failure_degrades_to_legacy_router(stores, tmp_path, caplog):
    """业务分发器抛异常 → 降级交还原路由（旧路由仍处理）+ 日志带 account_id。"""

    async def _boom_handler(runtime, event, session_key):
        raise RuntimeError("business boom")

    gateway, repo, _dispatcher, ai, assembler, runtimes = await _make_b2_world(
        stores, tmp_path=tmp_path, toggle=lambda _aid: True, business_handler=_boom_handler
    )
    try:
        with caplog.at_level("ERROR", logger="src.runtime.business_event_ingress"):
            await _start_with_gateways(assembler, runtimes)
            assert await gateway.wait_for_client()
            await gateway.push_event(_at_message())

            sent = await _wait_for(lambda: gateway.sent_messages[:1])
        assert sent is not None, "业务异常后旧路由未接管（漏答）"
        assert sent[0]["message"] == "stub-reply"
        assert ai.calls == 1
        assert "business_handler_failed" in caplog.text
        assert "acc_qq_demo" in caplog.text  # 日志带 account_id（异常局限在本账号）
    finally:
        await assembler.stop_all()
        await gateway.stop()
        repo.close()


async def test_toggle_failure_degrades_to_legacy_router(stores, tmp_path):
    """开关 callable 抛异常 → 视为关闭，交还原路由（不漏答）。"""

    def _boom_toggle(account_id: str) -> bool:
        raise RuntimeError("toggle boom")

    gateway, repo, _dispatcher, ai, assembler, runtimes = await _make_b2_world(
        stores, tmp_path=tmp_path, toggle=_boom_toggle
    )
    try:
        await _start_with_gateways(assembler, runtimes)
        assert await gateway.wait_for_client()
        await gateway.push_event(_at_message())

        sent = await _wait_for(lambda: gateway.sent_messages[:1])
        assert sent is not None, "开关异常后旧路由未接管（漏答）"
        assert ai.calls == 1
    finally:
        await assembler.stop_all()
        await gateway.stop()
        repo.close()


# ---------------------------------------------------------------- 重放：不重复触发
async def test_replayed_event_not_retriggered(stores, tmp_path):
    """同事件投两次：record_message 第二次返 False，业务与路由均不重复触发。"""
    gateway, repo, dispatcher, ai, assembler, runtimes = await _make_b2_world(
        stores, tmp_path=tmp_path, toggle=lambda _aid: False
    )
    try:
        await _start_with_gateways(assembler, runtimes)
        assert await gateway.wait_for_client()
        frame = _at_message(message_id=7002)
        await gateway.push_event(frame)
        await _wait_for(lambda: gateway.sent_messages[:1])
        await _wait_dispatches(dispatcher, 1)

        # 第二次投递同一上游消息（重放）
        await gateway.push_event(frame)
        await _wait_dispatches(dispatcher, 1)

        # 分发器级重放判定：同上游 ID 再落库被唯一约束拒绝
        assert (
            repo.record_message(
                _session_key(), direction="inbound", source="test", upstream_message_id="7002", event_kind="message"
            )
            is False
        )
        messages = repo.list_messages(_session_key())
        assert len(messages) == 1, "重放产生了重复消息行"
        assert ai.calls == 1, "重放重复触发了原路由（重复回复）"
        assert len(gateway.sent_messages) == 1, "重放产生了重复出站"
    finally:
        await assembler.stop_all()
        await gateway.stop()
        repo.close()


# ---------------------------------------------------------------- 插件总线投递补齐
async def test_plugin_bus_receives_3x_account_events(stores, tmp_path):
    """3.0 账号事件进插件总线：dispatch_event 被调（异常被隔离，主链路不受影响）。"""
    gateway, repo, _dispatcher, _ai, assembler, runtimes = await _make_b2_world(
        stores, tmp_path=tmp_path, toggle=lambda _aid: False, plugin_manager=_FakePluginManager()
    )
    try:
        fake_pm = _dispatcher._plugin_manager
        await _start_with_gateways(assembler, runtimes)
        assert await gateway.wait_for_client()
        await gateway.push_event(_at_message())

        dispatched = await _wait_for(lambda: fake_pm.calls[:1])
        assert dispatched is not None, "插件总线未收到 3.0 账号事件"
        event_type, payload = dispatched[0]
        assert event_type == "message"
        assert payload["kind"] == "message"
        # OB11 路径在装配层经 stringify_event_ids 归一为字符串（design.md §1）
        assert payload["group_id"] == "556677"
        assert payload["user_id"] == "999111"
        assert payload["text"] == "你好呀"
        assert payload["at_list"] == ["100200300"]
        # 插件投递在业务处理之前完成，且回复仍正常发出
        sent = await _wait_for(lambda: gateway.sent_messages[:1])
        assert sent is not None, "插件投递阻塞了主链路"
    finally:
        await assembler.stop_all()
        await gateway.stop()
        repo.close()


async def test_plugin_bus_failure_isolated(stores, tmp_path):
    """插件总线抛异常 → 隔离不阻塞：事件照常落库、旧路由照常回复。"""
    gateway, repo, _dispatcher, _ai, assembler, runtimes = await _make_b2_world(
        stores, tmp_path=tmp_path, toggle=lambda _aid: False, plugin_manager=_FakePluginManager(fail=True)
    )
    try:
        await _start_with_gateways(assembler, runtimes)
        assert await gateway.wait_for_client()
        await gateway.push_event(_at_message())

        sent = await _wait_for(lambda: gateway.sent_messages[:1])
        assert sent is not None, "插件异常拖垮了主链路"
        assert repo.get_message_by_upstream(_session_key(), "7001", "message") is not None, "插件异常导致落库丢失"
    finally:
        await assembler.stop_all()
        await gateway.stop()
        repo.close()


# ---------------------------------------------------------------- 单元：payload 与开关键
def test_plugin_event_payload_mirrors_message_router_fields():
    """plugin_event_payload 与 message_router._plugin_payload 字段集一致（§二.5 契约）。"""
    from src.adapters.proto import InternalEvent
    from src.core.message_router import MessageRouter

    event = InternalEvent(
        event_id="message:group:1:2:3:4",
        kind="notice",
        scope="group",
        scene="group",
        group_id=556677,
        actor_id=999111,
        message_id=7001,
        timestamp=1234567890,
        text="hello",
        mentions=["100200300"],
        notice_kind="poke",
        operator_id=888999,
    )
    assert plugin_event_payload(event) == MessageRouter._plugin_payload(event)


def test_business_toggle_key_constant_is_string():
    """开关键名是 B4 待登记的字符串常量（本卡只留读取口，不登记）。"""
    assert isinstance(BUSINESS_TOGGLE_KEY, str)
    assert BUSINESS_TOGGLE_KEY


async def test_session_write_failure_rolls_back_inbound_message(stores, tmp_path):
    gateway, repo, _, _, assembler, runtimes = await _make_b2_world(
        stores, tmp_path=tmp_path, toggle=lambda _aid: False
    )
    try:
        repo.connection().execute("""
            CREATE TRIGGER reject_session BEFORE INSERT ON business_sessions
            BEGIN SELECT RAISE(ABORT, 'session write failed'); END
        """)
        await _start_with_gateways(assembler, runtimes)
        assert await gateway.wait_for_client()
        await gateway.push_event(_at_message())
        assert await _wait_for(lambda: gateway.sent_messages[:1])
        assert repo.list_messages(_session_key()) == []
        assert repo.get_session(_session_key()) is None
    finally:
        await assembler.stop_all()
        await gateway.stop()
        repo.close()
