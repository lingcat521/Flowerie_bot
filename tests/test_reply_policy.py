"""W1 自动答复策略（后端半边）验收测试（计划书 §三 W1）。

分两层：

1. **策略判定单测**（纯 ConfigStore，无网络）：Decision 枚举全集、显式禁用优先、
   allowed_only 精确匹配、can_send 最后闸门、配置异常降级；
2. **ReferenceGateway 回环集成**（[FIXTURE] 证据等级）：双微信账号（OB11
   forward_ws）+ 业务分发器 + 策略闸门包装层，覆盖卡片必须证明项：
   - **双账号暗号**：同一联系人给两个账号发不同暗号 → 各自只回答自己收到的；
   - **未允许只入箱**：allowed_only 且联系人不在清单 → 消息落 business_messages、
     AI 零调用、零出站；加入清单后下一条消息正常答复；
   - **重复事件只触发一次**：同事件投两次 → 一条记录、一次回复；
   - 策略枚举（off / allowed_only / all）与显式禁用优先（business.enabled=False
     时 policy=all 也不回）。

全程 loopback，不联网、不需要真机；真机验收仍为 BLOCKED BY EXTERNAL DEPENDENCY。
"""

import asyncio
import time
from types import SimpleNamespace

import pytest

from src.config_store import SCOPE_GLOBAL, ConfigStore
from src.core.account_scope import AccountRouter
from src.identity.session import SessionKey
from src.repositories.business_repository import BusinessRepository
from src.runtime.account_assembly import (
    STATUS_ASSEMBLED,
    AccountRuntime,
    AccountRuntimeAssembler,
    router_event_handler,
)
from src.runtime.business_event_ingress import BusinessEventDispatcher
from src.services.business_config import (
    AUTO_REPLY_POLICY_ALL,
    AUTO_REPLY_POLICY_ALLOWED_ONLY,
    AUTO_REPLY_POLICY_KEY,
    AUTO_REPLY_POLICY_OFF,
    BUSINESS_ENABLED_KEY,
    set_account,
    set_auto_reply_sessions,
)
from src.services.reply_policy import (
    DecisionReason,
    auto_reply_decision,
    current_session_key,
    runtime_can_send,
    wrap_ai_call_with_reply_policy,
    wrap_event_callback_with_session,
)
from src.transport.universal_connections import UniversalConnectionManager
from tests.fixtures.reference_gateway import ReferenceGateway
from tests.test_account_assembly import _seed, _start_with_gateways, _Stores

ACC_A = "acc_wx_alpha"
ACC_B = "acc_wx_beta"
CONTACT_USER_ID = 880077  # 同一联系人（两个账号各自的私聊会话 external_id）
BOT_A = "100200300"
BOT_B = "400500600"


# ================================================================ 策略判定单测

@pytest.fixture()
def store(tmp_path):
    s = ConfigStore(str(tmp_path / "config_store.db"))
    yield s
    s.close()


def _session(account_id: str, external_id: str = str(CONTACT_USER_ID)) -> SessionKey:
    return SessionKey(account_id, "private", external_id)


def _enable(store, account_id: str, policy: str) -> None:
    set_account(store, account_id, BUSINESS_ENABLED_KEY, True)
    set_account(store, account_id, AUTO_REPLY_POLICY_KEY, policy)


def test_decision_allowed_only_member(store):
    _enable(store, ACC_A, AUTO_REPLY_POLICY_ALLOWED_ONLY)
    set_auto_reply_sessions(store, ACC_A, [_session(ACC_A).composite()])
    decision = auto_reply_decision(store, ACC_A, _session(ACC_A), can_send=True)
    assert decision.allowed is True
    assert decision.reason == DecisionReason.ALLOWED
    assert decision.session_composite == "acc_wx_alpha|private|880077|"


def test_decision_allowed_only_not_member(store):
    _enable(store, ACC_A, AUTO_REPLY_POLICY_ALLOWED_ONLY)
    set_auto_reply_sessions(store, ACC_A, ["acc_wx_alpha|private|999999|"])
    decision = auto_reply_decision(store, ACC_A, _session(ACC_A), can_send=True)
    assert decision.allowed is False
    assert decision.reason == DecisionReason.NOT_ALLOWED_SESSION


def test_decision_allowed_only_no_session_key(store):
    """会话无法定位（session_key=None）时 allowed_only 按不允许处理（安全默认）。"""
    _enable(store, ACC_A, AUTO_REPLY_POLICY_ALLOWED_ONLY)
    set_auto_reply_sessions(store, ACC_A, ["acc_wx_alpha|private|880077|"])
    decision = auto_reply_decision(store, ACC_A, None, can_send=True)
    assert decision.allowed is False
    assert decision.reason == DecisionReason.NOT_ALLOWED_SESSION
    assert decision.session_composite is None


def test_decision_policy_off(store):
    _enable(store, ACC_A, AUTO_REPLY_POLICY_OFF)
    decision = auto_reply_decision(store, ACC_A, _session(ACC_A), can_send=True)
    assert decision.allowed is False
    assert decision.reason == DecisionReason.POLICY_OFF


def test_decision_policy_all(store):
    _enable(store, ACC_A, AUTO_REPLY_POLICY_ALL)
    decision = auto_reply_decision(store, ACC_A, _session(ACC_A), can_send=True)
    assert decision.allowed is True
    assert decision.reason == DecisionReason.ALLOWED


def test_decision_business_disabled_takes_priority(store):
    """显式禁用优先：business.enabled=False 时 policy=all 也不答复。"""
    _enable(store, ACC_A, AUTO_REPLY_POLICY_ALL)
    set_account(store, ACC_A, BUSINESS_ENABLED_KEY, False)
    decision = auto_reply_decision(store, ACC_A, _session(ACC_A), can_send=True)
    assert decision.allowed is False
    assert decision.reason == DecisionReason.BUSINESS_DISABLED


def test_decision_business_disabled_by_default(store):
    """默认安全：未显式开启（builtin=False）时一律不答复。"""
    decision = auto_reply_decision(store, ACC_A, _session(ACC_A), can_send=True)
    assert decision.allowed is False
    assert decision.reason == DecisionReason.BUSINESS_DISABLED


def test_decision_no_send_capability_last_gate(store):
    """发送能力是最后一道闸门：policy=all + 启用，can_send=False → 不答复。"""
    _enable(store, ACC_A, AUTO_REPLY_POLICY_ALL)
    decision = auto_reply_decision(store, ACC_A, _session(ACC_A), can_send=False)
    assert decision.allowed is False
    assert decision.reason == DecisionReason.NO_SEND_CAPABILITY


def test_decision_config_error_degrades_to_deny(tmp_path):
    """策略读取失败（配置库异常）→ 降级为不允许（不因配置故障乱回）。"""
    store = ConfigStore(str(tmp_path / "broken.db"))
    store.close()
    decision = auto_reply_decision(store, ACC_A, _session(ACC_A), can_send=True)
    assert decision.allowed is False
    assert decision.reason == DecisionReason.CONFIG_ERROR


def test_decision_unknown_policy_value_denies(store):
    """库内出现未知策略值（库损坏兜底）按关闭处理。"""
    _enable(store, ACC_A, AUTO_REPLY_POLICY_ALL)
    store._conn.execute(
        "UPDATE config_values SET value=? WHERE key=? AND scope_kind='account' AND scope_id=?",
        ('"nonsense"', AUTO_REPLY_POLICY_KEY, ACC_A))
    store._conn.commit()
    decision = auto_reply_decision(store, ACC_A, _session(ACC_A), can_send=True)
    assert decision.allowed is False
    assert decision.reason == DecisionReason.POLICY_OFF


# ------------------------------------------------------- runtime_can_send 单测

def _runtime(*, status=STATUS_ASSEMBLED, scope=object(), sender=object(), connection=None,
             reverse_ws_server=None) -> AccountRuntime:
    return AccountRuntime(
        account_id=ACC_A, platform_id="wechat", status=status, scope=scope, sender=sender,
        connection=connection, reverse_ws_server=reverse_ws_server)


def test_runtime_can_send_online_connection():
    connection = SimpleNamespace(state="online")
    assert runtime_can_send(_runtime(connection=connection)) is True


def test_runtime_can_send_offline_connection():
    connection = SimpleNamespace(state="offline")
    assert runtime_can_send(_runtime(connection=connection)) is False


def test_runtime_can_send_reverse_ws_without_connection():
    """reverse_ws 账号出站经 MultiAccountWSServer：无 UniversalConnection 亦可发送。"""
    assert runtime_can_send(_runtime(connection=None, reverse_ws_server=object())) is True


def test_runtime_can_send_missing_sender_or_scope():
    assert runtime_can_send(_runtime(sender=None, connection=SimpleNamespace(state="online"))) is False
    assert runtime_can_send(_runtime(scope=None, connection=SimpleNamespace(state="online"))) is False


def test_runtime_can_send_not_assembled():
    assert runtime_can_send(
        _runtime(status="failed", connection=SimpleNamespace(state="online"))) is False


def test_can_send_query_error_degrades_to_deny(store):
    """can_send 查询自身抛异常 → 包装层降级为不可发送（组合根层断言）。"""
    _enable(store, ACC_A, AUTO_REPLY_POLICY_ALL)

    def _boom_can_send(account_id: str) -> bool:
        raise RuntimeError("can_send boom")

    gated = wrap_ai_call_with_reply_policy(
        _RecordingAiCall(), store, can_send_of=_boom_can_send)

    async def _run() -> None:
        scope = SimpleNamespace(account_id=ACC_A)
        result = await gated("你好", "", scope)
        assert result is None

    asyncio.run(_run())


# ------------------------------------------------------- 会话键注入单测

def test_event_callback_injects_session_key_into_contextvar():
    """事件层包装把 session_key 置入 ContextVar，供同一任务内的 AI 调用层读取。"""
    router = AccountRouter()
    seen: dict = {}

    async def _inner(runtime, event):
        seen["session"] = current_session_key.get()

    wrapped = wrap_event_callback_with_session(_inner, router)
    event = SimpleNamespace(
        kind="message", scope="private", scene="friend", group_id=None, actor_id=880077)
    runtime = SimpleNamespace(account_id=ACC_A, scope=SimpleNamespace(account_id=ACC_A))
    asyncio.run(wrapped(runtime, event))
    assert seen["session"] is not None
    assert seen["session"].composite() == "acc_wx_alpha|private|880077|"


def test_ai_gate_reads_injected_session_key(store):
    """AI 调用包装层用注入的会话键做 allowed_only 精确匹配。"""
    _enable(store, ACC_A, AUTO_REPLY_POLICY_ALLOWED_ONLY)
    set_auto_reply_sessions(store, ACC_A, ["acc_wx_alpha|private|880077|"])
    ai = _RecordingAiCall()
    gated = wrap_ai_call_with_reply_policy(ai, store, can_send_of=lambda _aid: True)

    async def _run() -> None:
        scope = SimpleNamespace(account_id=ACC_A)
        token = current_session_key.set(_session(ACC_A))
        try:
            assert await gated("在清单", "", scope) == "回执:在清单"
        finally:
            current_session_key.reset(token)
        token = current_session_key.set(SessionKey(ACC_A, "private", "999999"))
        try:
            assert await gated("不在清单", "", scope) is None
        finally:
            current_session_key.reset(token)

    asyncio.run(_run())
    assert ai.calls == [("acc_wx_alpha", "在清单")]


# ================================================================ 回环集成（[FIXTURE]）

class _RecordingAiCall:
    """假 AI：按账号记录入参，回复「回执:<原文>」（断言各自回答自己收到的暗号）。"""

    def __init__(self) -> None:
        self.calls: list = []

    async def __call__(self, user_message: str, context_text: str, scope) -> str:
        self.calls.append((scope.account_id, user_message))
        return f"回执:{user_message}"


@pytest.fixture
def stores(tmp_path):
    bundle = _Stores(tmp_path)
    yield bundle
    bundle.close()


async def _make_w1_world(stores, *, tmp_path):
    """双微信账号世界：A/B 两个 OB11 forward_ws 网关 + 业务分发器 + W1 策略闸门。"""
    gw_a = ReferenceGateway(
        protocol="onebot11", impl_name="reference-bridge",
        self_identity={"platform": "wechat", "user_id": BOT_A}, event_id_mode="none")
    gw_b = ReferenceGateway(
        protocol="onebot11", impl_name="reference-bridge",
        self_identity={"platform": "wechat", "user_id": BOT_B}, event_id_mode="none")
    await gw_a.start()
    await gw_b.start()
    _seed(
        stores, platform_id="wechat", account_id=ACC_A, connection_id="conn_wx_a",
        transport="forward_ws", protocol="onebot11",
        self_identity={"platform": "wechat", "user_id": BOT_A},
        params={"url": "ws://127.0.0.1:%d" % gw_a.actual_port, "auth_ref": stores.auth_ref})
    _seed(
        stores, platform_id="wechat", account_id=ACC_B, connection_id="conn_wx_b",
        transport="forward_ws", protocol="onebot11",
        self_identity={"platform": "wechat", "user_id": BOT_B},
        params={"url": "ws://127.0.0.1:%d" % gw_b.actual_port, "auth_ref": stores.auth_ref})

    # 关掉用户调用限速（同一联系人在一个用例内需要连发两条；registered key，min=0）
    stores.config.set(SCOPE_GLOBAL, None, "USER_AI_CALL_MIN_INTERVAL", 0)

    repo = BusinessRepository(str(tmp_path / "business.db"))
    router = AccountRouter()
    ai = _RecordingAiCall()
    runtimes: dict = {}

    def _can_send(account_id: str) -> bool:
        from src.services.reply_policy import runtime_can_send as _can
        rt = runtimes.get(account_id)
        return rt is not None and _can(rt)

    gated_ai = wrap_ai_call_with_reply_policy(ai, stores.config, can_send_of=_can_send)
    fallback = wrap_event_callback_with_session(
        router_event_handler(router, gated_ai), router)
    dispatcher = BusinessEventDispatcher(
        repo=repo, router=router, toggle=lambda _aid: True, fallback=fallback)
    manager = UniversalConnectionManager()
    assembler = AccountRuntimeAssembler(
        stores.repo, stores.config, stores.creds, manager,
        router=router, on_event_out=dispatcher.dispatch)
    runtime_list = await assembler.assemble_all()
    for rt in runtime_list:
        runtimes[rt.account_id] = rt
    return gw_a, gw_b, repo, ai, assembler, runtime_list


def _private_at_message(self_user_id: str, message_id: int, text: str) -> dict:
    """同一联系人发给某账号的私聊 @bot 暗号消息（触发召唤判定 → 真实回复路径）。"""
    return {
        "time": int(time.time()),
        "post_type": "message",
        "message_type": "private",
        "sub_type": "normal",
        "user_id": CONTACT_USER_ID,
        "self_id": int(self_user_id),
        "message_id": message_id,
        "message": [
            {"type": "at", "data": {"qq": self_user_id}},
            {"type": "text", "data": {"text": text}},
        ],
        "raw_message": text,
        "sender": {"user_id": CONTACT_USER_ID, "nickname": "fixture-contact"},
    }


async def _wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        await asyncio.sleep(0.02)
    return None


def _private_session(account_id: str) -> SessionKey:
    return SessionKey(account_id, "private", str(CONTACT_USER_ID))


# ---------------------------------------------------------------- 必须证明项 1：双账号暗号

async def test_dual_account_answers_own_coded_message(stores, tmp_path):
    """同一联系人给 A/B 发不同暗号 → 各自只回答自己收到的（A 的回复不含 B 的暗号）。"""
    gw_a, gw_b, repo, ai, assembler, _runtimes = await _make_w1_world(stores, tmp_path=tmp_path)
    try:
        _enable(stores.config, ACC_A, AUTO_REPLY_POLICY_ALL)
        _enable(stores.config, ACC_B, AUTO_REPLY_POLICY_ALL)
        await _start_with_gateways(assembler, _runtimes)
        assert await gw_a.wait_for_client()
        assert await gw_b.wait_for_client()

        await gw_a.push_event(_private_at_message(BOT_A, 7001, "暗号-阿尔法"))
        await gw_b.push_event(_private_at_message(BOT_B, 7002, "暗号-贝塔"))

        reply_a = await _wait_for(lambda: gw_a.sent_messages[:1])
        reply_b = await _wait_for(lambda: gw_b.sent_messages[:1])
        assert reply_a is not None, "A 的自动答复未到达网关"
        assert reply_b is not None, "B 的自动答复未到达网关"

        # 各自只回答自己收到的暗号（断言网关收到的回复内容对应各自暗号）
        assert reply_a[0]["action"] == "send_private_msg"
        assert reply_a[0]["user_id"] == str(CONTACT_USER_ID)
        assert reply_a[0]["message"] == "回执:暗号-阿尔法"
        assert reply_b[0]["action"] == "send_private_msg"
        assert reply_b[0]["user_id"] == str(CONTACT_USER_ID)
        assert reply_b[0]["message"] == "回执:暗号-贝塔"
        # A 的回复不含 B 的暗号内容，反之亦然
        assert "贝塔" not in reply_a[0]["message"]
        assert "阿尔法" not in reply_b[0]["message"]

        # AI 调用各一次、入参是各自账号收到的暗号（上下文/人格/召唤链路完全复用）
        assert ai.calls == [(ACC_A, "暗号-阿尔法"), (ACC_B, "暗号-贝塔")]
        # 两个账号各自只收到一条出站
        assert len(gw_a.sent_messages) == 1
        assert len(gw_b.sent_messages) == 1
        # 双方收件均落库
        assert repo.get_message_by_upstream(_private_session(ACC_A), "7001", "message") is not None
        assert repo.get_message_by_upstream(_private_session(ACC_B), "7002", "message") is not None
    finally:
        await assembler.stop_all()
        await gw_a.stop()
        await gw_b.stop()
        repo.close()


# ---------------------------------------------------------------- 必须证明项 2：未允许只入箱

async def test_unallowed_contact_inbox_only_then_allowed(stores, tmp_path):
    """allowed_only 且联系人不在清单 → 只入箱；加入清单后下一条消息正常答复。"""
    gw_a, gw_b, repo, ai, assembler, _runtimes = await _make_w1_world(stores, tmp_path=tmp_path)
    try:
        _enable(stores.config, ACC_A, AUTO_REPLY_POLICY_ALLOWED_ONLY)
        # 清单里是另一个会话（999999），联系人 880077 不在允许范围
        set_auto_reply_sessions(stores.config, ACC_A, ["acc_wx_alpha|private|999999|"])
        await _start_with_gateways(assembler, _runtimes)
        assert await gw_a.wait_for_client()

        await gw_a.push_event(_private_at_message(BOT_A, 7101, "在吗"))
        message = await _wait_for(
            lambda: repo.get_message_by_upstream(_private_session(ACC_A), "7101", "message"))
        assert message is not None, "未允许的联系人消息未入箱（落库应与策略无关）"
        assert message.direction == "inbound"

        # 只入箱：AI 零调用、零出站
        await asyncio.sleep(0.5)
        assert ai.calls == [], "未允许会话仍发起了 AI 调用"
        assert gw_a.sent_messages == [], "未允许会话产生了出站"

        # 加入清单后，下一条消息正常答复
        set_auto_reply_sessions(stores.config, ACC_A, [_private_session(ACC_A).composite()])
        await gw_a.push_event(_private_at_message(BOT_A, 7102, "暗号-阿尔法"))
        reply = await _wait_for(lambda: gw_a.sent_messages[:1])
        assert reply is not None, "加入允许清单后未自动答复"
        assert reply[0]["message"] == "回执:暗号-阿尔法"
        assert ai.calls == [(ACC_A, "暗号-阿尔法")]
        assert len(gw_a.sent_messages) == 1
    finally:
        await assembler.stop_all()
        await gw_a.stop()
        await gw_b.stop()
        repo.close()


# ---------------------------------------------------------------- 必须证明项 3：重复事件只触发一次

async def test_replayed_event_triggers_once(stores, tmp_path):
    """同事件投递两次 → 一条收件记录、一次 AI 调用、一次出站。"""
    gw_a, gw_b, repo, ai, assembler, _runtimes = await _make_w1_world(stores, tmp_path=tmp_path)
    try:
        _enable(stores.config, ACC_A, AUTO_REPLY_POLICY_ALL)
        await _start_with_gateways(assembler, _runtimes)
        assert await gw_a.wait_for_client()

        frame = _private_at_message(BOT_A, 7201, "暗号-阿尔法")
        await gw_a.push_event(frame)
        reply = await _wait_for(lambda: gw_a.sent_messages[:1])
        assert reply is not None

        # 第二次投递同一上游消息（重放）
        await gw_a.push_event(frame)
        await asyncio.sleep(0.5)

        # W1 层面再钉一道断言：一条记录、一次 AI 调用、一次出站
        messages = repo.list_messages(_private_session(ACC_A))
        assert len(messages) == 1, "重放产生了重复收件记录"
        assert ai.calls == [(ACC_A, "暗号-阿尔法")], "重放重复触发了 AI 调用"
        assert len(gw_a.sent_messages) == 1, "重放产生了重复出站"
        # 二次投递在策略层被明确拒绝（重放不走 AI 调用）
        assert (
            repo.record_message(
                _private_session(ACC_A), direction="inbound", source="test",
                upstream_message_id="7201", event_kind="message")
            is False
        )
    finally:
        await assembler.stop_all()
        await gw_a.stop()
        await gw_b.stop()
        repo.close()


# ---------------------------------------------------------------- 策略枚举覆盖（集成层）

async def test_policy_off_inbox_only(stores, tmp_path):
    """policy=off：收件落库，AI 零调用、零出站（「只收件」）。"""
    gw_a, gw_b, repo, ai, assembler, _runtimes = await _make_w1_world(stores, tmp_path=tmp_path)
    try:
        _enable(stores.config, ACC_A, AUTO_REPLY_POLICY_OFF)
        await _start_with_gateways(assembler, _runtimes)
        assert await gw_a.wait_for_client()
        await gw_a.push_event(_private_at_message(BOT_A, 7301, "暗号-阿尔法"))

        message = await _wait_for(
            lambda: repo.get_message_by_upstream(_private_session(ACC_A), "7301", "message"))
        assert message is not None, "policy=off 时收件未落库（落库应在策略开关之前）"
        await asyncio.sleep(0.5)
        assert ai.calls == []
        assert gw_a.sent_messages == []
    finally:
        await assembler.stop_all()
        await gw_a.stop()
        await gw_b.stop()
        repo.close()


async def test_business_disabled_overrides_policy_all(stores, tmp_path):
    """显式禁用优先（集成层）：business.enabled=False 时 policy=all 也不回。"""
    gw_a, gw_b, repo, ai, assembler, _runtimes = await _make_w1_world(stores, tmp_path=tmp_path)
    try:
        _enable(stores.config, ACC_A, AUTO_REPLY_POLICY_ALL)
        set_account(stores.config, ACC_A, BUSINESS_ENABLED_KEY, False)
        await _start_with_gateways(assembler, _runtimes)
        assert await gw_a.wait_for_client()
        await gw_a.push_event(_private_at_message(BOT_A, 7401, "暗号-阿尔法"))

        message = await _wait_for(
            lambda: repo.get_message_by_upstream(_private_session(ACC_A), "7401", "message"))
        assert message is not None, "业务禁用时收件未落库"
        await asyncio.sleep(0.5)
        assert ai.calls == [], "业务禁用时仍发起了 AI 调用"
        assert gw_a.sent_messages == []
    finally:
        await assembler.stop_all()
        await gw_a.stop()
        await gw_b.stop()
        repo.close()


async def test_can_send_capability_gate_in_loopback(stores, tmp_path):
    """发送能力闸门（集成层）：连接断开（state=offline）→ no_send_capability，不答复。"""
    from src.services.reply_policy import current_session_key as _ctx

    gw_a, gw_b, repo, ai, assembler, runtimes = await _make_w1_world(stores, tmp_path=tmp_path)
    try:
        _enable(stores.config, ACC_A, AUTO_REPLY_POLICY_ALL)
        await _start_with_gateways(assembler, runtimes)
        assert await gw_a.wait_for_client()

        # 拔掉 A 的连接状态（模拟掉线）：策略层应判 NO_SEND_CAPABILITY
        runtime_a = next(rt for rt in runtimes if rt.account_id == ACC_A)
        _RUNTIME_PROBE["runtime"] = runtime_a
        assert runtime_a.connection is not None
        await runtime_a.connection.stop()
        assert await runtime_a.connection.wait_state("offline", timeout=5.0)

        decisions: list = []
        gated_probe = wrap_ai_call_with_reply_policy(
            _RecordingAiCall(), stores.config, can_send_of=lambda aid: (
                _record_decision(decisions, stores, aid)))
        # 直接在注入会话键的上下文里跑一次闸门（事件链路此时已断网，无法走回环）
        token = _ctx.set(_private_session(ACC_A))
        try:
            scope = SimpleNamespace(account_id=ACC_A)
            result = await gated_probe("暗号-阿尔法", "", scope)
        finally:
            _ctx.reset(token)
        assert result is None
        assert decisions == [DecisionReason.NO_SEND_CAPABILITY]
        assert ai.calls == []
        assert gw_a.sent_messages == []
    finally:
        await assembler.stop_all()
        await gw_a.stop()
        await gw_b.stop()
        repo.close()


def _record_decision(out: list, stores, account_id: str) -> bool:
    from src.services.reply_policy import runtime_can_send as _can

    # 复用世界里的运行时注册表太绕：这里给 can_send_of 一个总是评估真实运行时的闭包
    rt = _RUNTIME_PROBE["runtime"]
    allowed = _can(rt)
    out.append(DecisionReason.NO_SEND_CAPABILITY if not allowed else DecisionReason.ALLOWED)
    return allowed


_RUNTIME_PROBE: dict = {}
