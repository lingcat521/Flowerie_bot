"""按账号装配运行时验收测试（design.md §9 阶段二组合根装配）。

做法：**进程内 ReferenceGateway**（tests/fixtures/reference_gateway，[FIXTURE] 证据等级）
分别扮 OB12 forward_ws 账号与 OB11 forward_ws 账号，经
``AccountRuntimeAssembler`` 装配后验收：

- 双账号事件分流（event.account_id 正确、OB11 路径外部 ID 为 str）；
- ScopeSender 出站走各自账号的连接（双账号隔离）；
- reverse_ws 账号被跳过（走存量 ws_server 兼容路径）；装配期坏账号不阻塞其他；
- OB12 动作经 OneBot12ActionSerializer（网关侧收到 send_message）。

全程 loopback，不联网、不需要真机；真机验收仍为 BLOCKED BY EXTERNAL DEPENDENCY。
"""
import asyncio
import time

import pytest

from src.adapters.milky_parser import MilkyEventParser
from src.adapters.onebot12_parser import OneBot12EventParser
from src.adapters.onebot_parser import OneBotEventParser
from src.adapters.proto import InternalEvent
from src.config_store.credentials import CredentialService, FileVaultBackend
from src.config_store.store import ConfigStore
from src.core.account_scope import AccountRouter
from src.identity.models import AccountBinding, AccountRecord, ConnectionRecord, PlatformRecord
from src.identity.session import SessionKey
from src.repositories.account_repository import AccountRepository
from src.runtime.account_assembly import (
    STATUS_ASSEMBLED,
    STATUS_FAILED,
    STATUS_SKIPPED_REVERSE_WS,
    AccountRuntimeAssembler,
    AccountScopeSender,
    make_account_parser,
    router_event_handler,
    stringify_event_ids,
)
from src.transport.universal_connections import UniversalConnectionManager
from tests.fixtures.reference_gateway import ReferenceGateway


# ---------------------------------------------------------------- 公共夹具
class _Stores:
    def __init__(self, tmp_path):
        self.repo = AccountRepository(str(tmp_path / "identity.db"))
        self.config = ConfigStore(str(tmp_path / "config_store.db"))
        self.creds = CredentialService(
            str(tmp_path / "config_store.db"),
            backend=FileVaultBackend(str(tmp_path / "vault.json")))
        self.auth_ref = self.creds.register("测试网关 token", "onebot_token", value="sec-ret-1")

    def close(self):
        self.repo.close()
        self.config.close()
        self.creds.close()


@pytest.fixture
def stores(tmp_path):
    bundle = _Stores(tmp_path)
    yield bundle
    bundle.close()


def _seed(stores: _Stores, *, platform_id: str, account_id: str, connection_id: str,
          transport: str, protocol: str, self_identity: dict,
          params: dict, role: str = "both", account_status: str = "active") -> None:
    """种子一条「平台 → 账号 → 连接 → 绑定 → 连接参数」的完整记录。"""
    now = time.time()
    stores.repo.upsert_platform(PlatformRecord(platform_id=platform_id, display_name=platform_id))
    stores.repo.upsert(AccountRecord(
        account_id=account_id, platform_id=platform_id, display_name=account_id,
        status=account_status, created_at=now, updated_at=now))
    stores.repo.upsert_connection(ConnectionRecord(
        connection_id=connection_id, transport=transport, protocol=protocol,
        created_at=now, updated_at=now))
    stores.repo.upsert_binding(AccountBinding(
        binding_id="bind_" + connection_id[len("conn_"):], account_id=account_id,
        connection_id=connection_id, role=role, self_identity=self_identity))
    for key, value in params.items():
        stores.config.set_connection_param(connection_id, key, value)


class _EventCollector:
    """on_event_out 收集器：按账号累积事件，可等待指定期望条数。"""

    def __init__(self) -> None:
        self.events: dict = {}

    def make_callback(self):
        async def on_event_out(runtime, event):
            self.events.setdefault(runtime.account_id, []).append(event)
        return on_event_out

    async def wait_for(self, account_id: str, count: int, timeout: float = 10.0) -> list:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if len(self.events.get(account_id, [])) >= count:
                return self.events[account_id]
            await asyncio.sleep(0.02)
        return self.events.get(account_id, [])


async def _start_with_gateways(assembler: AccountRuntimeAssembler, runtimes) -> None:
    await assembler.start_all()
    for runtime in runtimes:
        if runtime.connection is not None:
            assert await runtime.connection.wait_state("online", timeout=10.0), \
                "account=%s 未上线" % runtime.account_id


async def _make_dual_world(stores: _Stores, *, on_event_out=None, probe: bool = False):
    """双账号世界：OB11 QQ 网关 + OB12 飞书网关 + reverse_ws 账号 + 坏参数账号。"""
    gw_qq = ReferenceGateway(
        protocol="onebot11", impl_name="reference-bridge",
        self_identity={"platform": "qq", "user_id": "100200300"},
        event_id_mode="none")  # OB11 无统一事件 ID（真实形态；stable 模式另测）
    gw_feishu = ReferenceGateway(
        protocol="onebot12", impl_name="reference-bridge",
        self_identity={"platform": "feishu", "user_id": "90001"})
    await gw_qq.start()
    await gw_feishu.start()

    _seed(stores, platform_id="qq", account_id="acc_qq_demo", connection_id="conn_qq_demo",
          transport="forward_ws", protocol="onebot11",
          self_identity={"platform": "qq", "user_id": "100200300"},
          params={"url": "ws://127.0.0.1:%d" % gw_qq.actual_port,
                  "auth_ref": stores.auth_ref})
    _seed(stores, platform_id="feishu", account_id="acc_feishu_demo", connection_id="conn_feishu_demo",
          transport="forward_ws", protocol="onebot12",
          self_identity={"platform": "feishu", "user_id": "90001"},
          params={"url": "ws://127.0.0.1:%d" % gw_feishu.actual_port})
    _seed(stores, platform_id="qq", account_id="acc_rev_demo", connection_id="conn_rev_demo",
          transport="reverse_ws", protocol="onebot11",
          self_identity={"platform": "qq", "user_id": "111111111"},
          params={"url": "ws://127.0.0.1:9/unused"})
    _seed(stores, platform_id="qq", account_id="acc_bad_demo", connection_id="conn_bad_demo",
          transport="forward_ws", protocol="onebot12",
          self_identity={"platform": "qq", "user_id": "222222222"},
          params={})  # 坏连接参数：缺 url

    manager = UniversalConnectionManager()
    assembler = AccountRuntimeAssembler(
        stores.repo, stores.config, stores.creds, manager,
        router=AccountRouter(), on_event_out=on_event_out, probe=probe)
    runtimes = await assembler.assemble_all()
    return gw_qq, gw_feishu, manager, assembler, runtimes


# ---------------------------------------------------------------- 解析器装配
def test_make_account_parser_dispatch():
    ob11 = make_account_parser(ConnectionRecord("c1", "forward_ws", "onebot11",
                                                created_at=0, updated_at=0), bot_qq="123")
    assert isinstance(ob11, OneBotEventParser)
    ob12 = make_account_parser(ConnectionRecord("c2", "forward_ws", "onebot12",
                                                created_at=0, updated_at=0))
    assert isinstance(ob12, OneBot12EventParser)
    milky = make_account_parser(ConnectionRecord("c3", "forward_ws", "milky",
                                                 created_at=0, updated_at=0), bot_qq="123")
    assert isinstance(milky, MilkyEventParser)


def test_make_account_parser_unknown_protocol():
    for protocol in ("x_api", "unknown", ""):
        with pytest.raises(ValueError):
            make_account_parser(ConnectionRecord("c9", "forward_ws", protocol, created_at=0, updated_at=0))


def test_stringify_event_ids_only_type_normalization():
    event = InternalEvent(
        kind="message", scope="group", group_id=556677, actor_id=999111,
        message_id=7001, reply_id=7000, operator_id=999111, target_id=100200300,
        context_group_id=445566,
        raw_data={"post_type": "message", "message_id": 7001, "group_id": 556677})
    out = stringify_event_ids(event)
    assert out.group_id == "556677"
    assert out.actor_id == "999111"
    assert out.message_id == "7001"
    assert out.reply_id == "7000"
    assert out.operator_id == "999111"
    assert out.target_id == "100200300"
    assert out.context_group_id == "445566"
    # raw_data 与 event_id 不动（保留语义）
    assert out.raw_data == event.raw_data and out.raw_data["message_id"] == 7001
    assert out.event_id == event.event_id
    # 原对象不被修改（纯函数）
    assert event.group_id == 556677


def test_stringify_event_ids_keeps_str_and_none():
    event = InternalEvent(kind="message", scope="private", actor_id="user-42",
                          group_id=None, message_id="ref-msg-0001")
    out = stringify_event_ids(event)
    assert out.actor_id == "user-42"           # str 原样（前导零/非数字 ID 保留）
    assert out.group_id is None                # None 保持 None
    assert out.message_id == "ref-msg-0001"


# ---------------------------------------------------------------- 双账号事件分流
async def test_dual_accounts_event_routing(stores):
    collector = _EventCollector()
    gw_qq, gw_feishu, _manager, assembler, runtimes = await _make_dual_world(
        stores, on_event_out=collector.make_callback())
    try:
        by_account = {r.account_id: r for r in runtimes}
        assert by_account["acc_qq_demo"].status == STATUS_ASSEMBLED
        assert by_account["acc_feishu_demo"].status == STATUS_ASSEMBLED

        await _start_with_gateways(assembler, [by_account["acc_qq_demo"], by_account["acc_feishu_demo"]])
        assert await gw_qq.wait_for_client()
        assert await gw_feishu.wait_for_client()

        await gw_qq.push_event(gw_qq.make_message_event(
            detail_type="group", group_id=556677, user_id=999111, message_id=7001,
            message_segments=[{"type": "text", "data": {"text": "hi qq"}}]))
        await gw_feishu.push_event(gw_feishu.make_message_event(
            detail_type="group", group_id="feishu-grp-1", user_id="user-42",
            message_segments=[{"type": "text", "data": {"text": "hi feishu"}}]))

        qq_events = await collector.wait_for("acc_qq_demo", 1)
        feishu_events = await collector.wait_for("acc_feishu_demo", 1)
        assert len(qq_events) == 1 and len(feishu_events) == 1

        # 账号归属正确（design.md §9 第 4 条：process_event 前注入 event.account_id）
        qq_ev, feishu_ev = qq_events[0], feishu_events[0]
        assert qq_ev.account_id == "acc_qq_demo"
        assert feishu_ev.account_id == "acc_feishu_demo"
        assert qq_ev.text == "hi qq" and qq_ev.kind == "message"
        assert feishu_ev.text == "hi feishu"

        # OB11 路径外部 ID 为 str（design.md §1：外部 ID 不透明字符串）
        assert isinstance(qq_ev.group_id, str) and qq_ev.group_id == "556677"
        assert isinstance(qq_ev.actor_id, str) and qq_ev.actor_id == "999111"
        assert isinstance(qq_ev.message_id, str) and qq_ev.message_id == "7001"
        # OB11 事件无 self 段：连接级绑定身份兜底
        assert qq_ev.self_identity == {"platform": "qq", "user_id": "100200300"}

        # OB12 原生字符串 ID + self 由解析器从事件提取
        assert feishu_ev.group_id == "feishu-grp-1"
        assert isinstance(feishu_ev.message_id, str)
        assert feishu_ev.self_identity == {"platform": "feishu", "user_id": "90001"}

        # 事件只回到各自账号（双账号隔离）
        assert set(collector.events) == {"acc_qq_demo", "acc_feishu_demo"}
    finally:
        await assembler.stop_all()
        await gw_qq.stop()
        await gw_feishu.stop()


async def test_ob11_stable_event_id_mode_also_parses(stores):
    """ReferenceGateway OB11 stable 模式（事件带 event_id）：解析与 ID 归一同样成立。"""
    gateway = ReferenceGateway(
        protocol="onebot11", self_identity={"platform": "qq", "user_id": "100200300"},
        event_id_mode="stable")
    await gateway.start()
    _seed(stores, platform_id="qq", account_id="acc_stable", connection_id="conn_stable",
          transport="forward_ws", protocol="onebot11",
          self_identity={"platform": "qq", "user_id": "100200300"},
          params={"url": "ws://127.0.0.1:%d" % gateway.actual_port})
    collector = _EventCollector()
    manager = UniversalConnectionManager()
    assembler = AccountRuntimeAssembler(
        stores.repo, stores.config, stores.creds, manager,
        on_event_out=collector.make_callback(), probe=False)
    runtimes = await assembler.assemble_all()
    try:
        await _start_with_gateways(assembler, runtimes)
        assert await gateway.wait_for_client()
        await gateway.push_event(gateway.make_message_event(
            detail_type="private", user_id=777888, message_id=8001,
            message_segments=[{"type": "text", "data": {"text": "stable mode"}}]))
        events = await collector.wait_for("acc_stable", 1)
        assert len(events) == 1
        event = events[0]
        assert event.account_id == "acc_stable"
        assert event.actor_id == "777888" and isinstance(event.actor_id, str)
        assert event.message_id == "8001"
        assert event.kind == "message"
    finally:
        await assembler.stop_all()
        await gateway.stop()


async def test_dual_accounts_send_isolation(stores):
    """出站消息回到各自账号对应的那条连接（双账号隔离）。"""
    collector = _EventCollector()
    gw_qq, gw_feishu, _manager, assembler, runtimes = await _make_dual_world(
        stores, on_event_out=collector.make_callback())
    try:
        by_account = {r.account_id: r for r in runtimes}
        await _start_with_gateways(assembler, [by_account["acc_qq_demo"], by_account["acc_feishu_demo"]])

        ok = await by_account["acc_qq_demo"].sender.send_group(
            SessionKey("acc_qq_demo", "group", "556677"), "hello from qq")
        assert ok is True
        ok = await by_account["acc_qq_demo"].sender.send_private(
            SessionKey("acc_qq_demo", "private", "999111"), "pm from qq")
        assert ok is True
        ok = await by_account["acc_feishu_demo"].sender.send_group(
            SessionKey("acc_feishu_demo", "group", "feishu-grp-1"), "hello from feishu")
        assert ok is True

        # OB11：send_group_msg / send_private_msg，ID 为字符串
        assert [m["action"] for m in gw_qq.sent_messages] == ["send_group_msg", "send_private_msg"]
        assert gw_qq.sent_messages[0]["group_id"] == "556677"
        assert gw_qq.sent_messages[0]["message"] == "hello from qq"
        assert gw_qq.sent_messages[1]["user_id"] == "999111"

        # OB12：经 OneBot12ActionSerializer 的 send_message 动作
        assert [m["action"] for m in gw_feishu.sent_messages] == ["send_message"]
        feishu_send = gw_feishu.sent_messages[0]
        assert feishu_send["detail_type"] == "group"
        assert feishu_send["group_id"] == "feishu-grp-1"
        assert feishu_send["message"] == "hello from feishu"

        # 隔离：QQ 账号的消息从未出现在飞书网关，反之亦然
        assert len(gw_qq.sent_messages) == 2 and len(gw_feishu.sent_messages) == 1
    finally:
        await assembler.stop_all()
        await gw_qq.stop()
        await gw_feishu.stop()


# ---------------------------------------------------------------- 跳过与隔离不变式
async def test_reverse_ws_skipped_and_bad_account_does_not_block(stores):
    collector = _EventCollector()
    _gw_qq, _gw_feishu, manager, assembler, runtimes = await _make_dual_world(
        stores, on_event_out=collector.make_callback())
    try:
        by_account = {r.account_id: r for r in runtimes}
        # reverse_ws 账号被跳过（走存量 ws_server 兼容路径，design.md §9 第 5 条）
        assert by_account["acc_rev_demo"].status == STATUS_SKIPPED_REVERSE_WS
        assert by_account["acc_rev_demo"].connection_record is not None
        assert "acc_rev_demo" not in manager.list_registered()
        # 坏参数账号标 failed 且不阻塞其他账号（§9 隔离不变式）
        assert by_account["acc_bad_demo"].status == STATUS_FAILED
        assert by_account["acc_bad_demo"].error and "url" in by_account["acc_bad_demo"].error
        assert by_account["acc_qq_demo"].status == STATUS_ASSEMBLED
        assert by_account["acc_feishu_demo"].status == STATUS_ASSEMBLED
        # 装配不抛、manager 里只有两个可用账号的连接
        assert manager.list_registered() == ["acc_qq_demo", "acc_feishu_demo"]
    finally:
        await assembler.stop_all()
        await _gw_qq.stop()
        await _gw_feishu.stop()


async def test_disabled_account_not_assembled(stores):
    now = time.time()
    stores.repo.upsert_platform(PlatformRecord(platform_id="qq", display_name="qq"))
    stores.repo.upsert(AccountRecord(
        account_id="acc_off", platform_id="qq", display_name="off",
        status="disabled", created_at=now, updated_at=now))
    manager = UniversalConnectionManager()
    assembler = AccountRuntimeAssembler(stores.repo, stores.config, stores.creds, manager)
    runtimes = await assembler.assemble_all()
    assert all(r.account_id != "acc_off" for r in runtimes)


# ---------------------------------------------------------------- 实现探测
async def test_implementation_probe_best_effort(stores):
    collector = _EventCollector()
    gw_qq, gw_feishu, _manager, assembler, runtimes = await _make_dual_world(
        stores, on_event_out=collector.make_callback(), probe=True)
    try:
        by_account = {r.account_id: r for r in runtimes}
        await _start_with_gateways(assembler, [by_account["acc_qq_demo"], by_account["acc_feishu_demo"]])
        # 探测实现就探、不阻塞：参考网关自报 reference-bridge（[FIXTURE]，非真机证据）
        assert by_account["acc_feishu_demo"].impl_report is not None
        assert by_account["acc_feishu_demo"].impl_report["impl_name"] == "reference-bridge"
        assert by_account["acc_qq_demo"].impl_report is not None
    finally:
        await assembler.stop_all()
        await gw_qq.stop()
        await gw_feishu.stop()


# ---------------------------------------------------------------- 端到端：router 出站回原账号
async def _stub_ai_call(user_message: str, context_text: str, scope) -> str:
    return "stub-reply"


async def test_router_end_to_end_reply_goes_back(stores):
    """装配 → @事件 → AccountRouter 编排 → 回复沿原账号出站（[FIXTURE] 回环）。"""
    gw_qq, _gw_feishu, _manager, assembler, runtimes = await _make_dual_world(
        stores, on_event_out=router_event_handler(AccountRouter(), _stub_ai_call))
    try:
        by_account = {r.account_id: r for r in runtimes}
        await _start_with_gateways(assembler, [by_account["acc_qq_demo"]])
        assert await gw_qq.wait_for_client()

        await gw_qq.push_event(gw_qq.make_message_event(
            detail_type="group", group_id=556677, user_id=999111, message_id=7001,
            message_segments=[
                {"type": "at", "data": {"qq": "100200300"}},
                {"type": "text", "data": {"text": " 你好呀"}},
            ]))

        async def _wait_reply(timeout=10.0):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if gw_qq.sent_messages:
                    return gw_qq.sent_messages[0]
                await asyncio.sleep(0.02)
            return None

        sent = await _wait_reply()
        assert sent is not None, "回复未到达网关"
        assert sent["action"] == "send_group_msg"
        assert sent["group_id"] == "556677"
        assert sent["message"] == "stub-reply"
    finally:
        await assembler.stop_all()
        await gw_qq.stop()
        await _gw_feishu.stop()


# ---------------------------------------------------------------- ScopeSender 单元
class _RecordingManager:
    """假 manager：记录 dispatch_action 调用，可编排回执。"""

    def __init__(self, result=None) -> None:
        self.calls: list = []
        self.result = result if result is not None else {"ok": True, "data": {}}

    async def dispatch_action(self, account_id, action, params=None):
        self.calls.append((account_id, action, params))
        return self.result


async def test_milky_sender_action_mapping():
    manager = _RecordingManager()
    sender = AccountScopeSender("acc_m", "milky", manager)
    assert await sender.send_group(SessionKey("acc_m", "group", "123456"), "hi")
    assert await sender.send_private(SessionKey("acc_m", "private", "88888"), "pm")
    # OB11 端点名 → Milky action 名（_MILKY_ACTIONS 只读引用，action_channels.py）
    assert manager.calls[0][1] == "send_group_message"
    assert manager.calls[0][2]["group_id"] == "123456"
    # 纯文本自动转 text 段（与 MilkyHTTPChannel 既有行为一致）
    assert manager.calls[0][2]["message"] == [{"type": "text", "data": {"text": "hi"}}]
    assert manager.calls[1][1] == "send_private_message"
    assert manager.calls[1][2]["user_id"] == "88888"


async def test_sender_failure_returns_false_and_never_raises():
    manager = _RecordingManager(result={"ok": False, "error": "connection not online"})
    sender = AccountScopeSender("acc_x", "onebot11", manager)
    assert await sender.send_group(SessionKey("acc_x", "group", "1"), "x") is False

    class _Exploding:
        async def dispatch_action(self, *args, **kwargs):
            raise RuntimeError("boom")

    sender2 = AccountScopeSender("acc_y", "onebot12", _Exploding())
    assert await sender2.send_private(SessionKey("acc_y", "private", "u"), "x") is False


async def test_ob12_serializer_frame_is_used():
    manager = _RecordingManager()
    sender = AccountScopeSender("acc_z", "onebot12", manager,
                                self_identity={"platform": "feishu", "user_id": "90001"})
    await sender.send_group(SessionKey("acc_z", "group", "g-1"), "hello")
    account_id, action, params = manager.calls[0]
    assert account_id == "acc_z"
    assert action == "send_message"
    # OB12 帧参数：detail_type=group + group_id + message（[DOC] interface/message/actions.md）
    assert params["detail_type"] == "group"
    assert params["group_id"] == "g-1"
    assert params["message"] == "hello"
