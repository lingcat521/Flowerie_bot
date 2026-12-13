"""B3 发件出站验收测试（计划书 §三 B3 后端半边）。

做法：**进程内 ReferenceGateway**（tests/fixtures/reference_gateway，[FIXTURE] 证据等级）
扮 OB11 forward_ws 网关，OB11 帧从 forward_ws 进站 → AccountRuntimeAssembler 装配 →
BusinessEventDispatcher（B2 契约层）→ 业务 handler 用 BusinessOutbox 发回复 →
回执三态透传进 business_operations。

必须证明（计划书 §二.3 后半边）：
- **回环**：发一条回复 → 网关收到 → 记录 accepted + 上游 message_id；
- **双击**：同一操作键二次（并发）提交只产生一份发件记录、只一条出站；
- **写后超时/重启**：async 响应（上游已受理、无 message_id）→ 记录 unknown + 无重发；
  「重启」（新建仓储对象读同一 db）后记录仍在、仍为 unknown、可凭证据补记 accepted。

传输链路说明（诚实登记）：3.0 出站链路的 WS 传输用 ``_onebot_response_reader``
（transports.py:59-64）把 OneBot async 帧（status="async", retcode=1）压平成
``{"ok": False, "error": "retcode=1 status=async"}``（错误串不含 msg/wording）。
本测试用网关子类发出**真实 async 帧**，经真实传输链路到达 AccountScopeSender，
由 ``_receipt_from_result`` 按错误签名还原成「结果未知」——是当前管线下的真行为，
不是在接收侧模拟三态。真机网关的 async 语义验收仍为 BLOCKED BY EXTERNAL DEPENDENCY。
"""

import asyncio
import threading
import time

import pytest

from src.core.account_scope import AccountRouter
from src.identity.session import SessionKey
from src.repositories.business_repository import (
    OPERATION_STATUSES,
    BusinessOperationRecord,
    BusinessRepository,
)
from src.runtime.account_assembly import (
    AccountRuntimeAssembler,
    AccountScopeSender,
    AccountSendReceipt,
    _receipt_from_result,
    router_event_handler,
)
from src.runtime.business_event_ingress import BusinessEventDispatcher
from src.runtime.business_outbox import BusinessOutbox
from src.transport.universal_connections import UniversalConnectionManager
from tests.fixtures.reference_gateway import ReferenceGateway
from tests.test_account_assembly import (
    _RecordingManager,
    _seed,
    _start_with_gateways,
    _Stores,
)

_SELF_USER_ID = "100200300"
_ACCOUNT_ID = "acc_qq_demo"
_SEND_ACTIONS = ("send_group_msg", "send_private_msg", "send_message")


@pytest.fixture
def stores(tmp_path):
    """复用 test_account_assembly 的三库夹具（identity/config_store/vault）。"""
    bundle = _Stores(tmp_path)
    yield bundle
    bundle.close()


class _ScriptedGateway(ReferenceGateway):
    """ReferenceGateway 子类：编排 send 类动作的回执三态（不改共享夹具）。

    :param send_receipt: "ok"（父类记账，回 message_id）/ "async"（OB11 async 帧，
        retcode=1，data 恒 null）/ "failed"（明确失败帧）。

    "ok" 时完全复用父类 ``_dispatch_action``（含 sent_messages 记账 + message_id）；
    "async"/"failed" 时自行记账（无 message_id）并返回对应信封。
    """

    def __init__(self, *args, send_receipt: str = "ok", **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.send_receipt = send_receipt

    def _dispatch_action(self, action, params):
        if action in _SEND_ACTIONS and self.send_receipt != "ok":
            self.sent_messages.append(
                {
                    "action": action,
                    "protocol": self.protocol,
                    "detail_type": params.get("detail_type"),
                    "group_id": params.get("group_id"),
                    "user_id": params.get("user_id"),
                    "message": params.get("message"),
                    "message_id": None,
                    "receipt": self.send_receipt,
                }
            )
            if self.send_receipt == "async":
                # [DOC] OB11 spec：status="async" / retcode=1，data 恒 null
                return {"status": "async", "retcode": 1, "data": None}
            return {"status": "failed", "retcode": 10001, "data": None, "msg": "fixture send failure"}
        return super()._dispatch_action(action, params)


async def _stub_ai_call(user_message: str, context_text: str, scope) -> str:
    return "stub-reply"


async def _make_b3_world(
    stores: _Stores,
    *,
    tmp_path,
    send_receipt: str = "ok",
    make_handler=None,
    toggle=lambda _aid: True,
):
    """单账号 OB11 世界：脚本网关 + 装配 + B2 分发器（业务 handler 用 outbox 发回复）。

    装配顺序对齐组合根：BusinessEventDispatcher 先于 AccountRuntimeAssembler 构造，
    ``on_event_out=dispatcher.dispatch`` 在 ``assemble_all()`` 前注入（装配期的
    ``_make_on_event`` 闭包会捕获该回调，事后改属性无效——故 handler 经
    ``make_handler(outbox)`` 工厂注入，避免事后接线）。
    """
    gateway = _ScriptedGateway(
        protocol="onebot11",
        impl_name="reference-bridge",
        self_identity={"platform": "qq", "user_id": _SELF_USER_ID},
        event_id_mode="none",
        send_receipt=send_receipt,
    )
    await gateway.start()
    _seed(
        stores,
        platform_id="qq",
        account_id=_ACCOUNT_ID,
        connection_id="conn_qq_demo",
        transport="forward_ws",
        protocol="onebot11",
        self_identity={"platform": "qq", "user_id": _SELF_USER_ID},
        params={"url": "ws://127.0.0.1:%d" % gateway.actual_port, "auth_ref": stores.auth_ref},
    )

    repo = BusinessRepository(str(tmp_path / "business.db"))
    outbox = BusinessOutbox(repo)
    handler = make_handler(outbox) if make_handler is not None else None
    router = AccountRouter()
    dispatcher = BusinessEventDispatcher(
        repo=repo,
        router=router,
        toggle=toggle,
        fallback=router_event_handler(router, _stub_ai_call),
        business_handler=handler,
    )
    assembler = AccountRuntimeAssembler(
        stores.repo,
        stores.config,
        stores.creds,
        UniversalConnectionManager(),
        router=router,
        on_event_out=dispatcher.dispatch,
        probe=False,
    )
    runtimes = await assembler.assemble_all()
    return gateway, repo, outbox, assembler, runtimes


def _session_key() -> SessionKey:
    """群 556677 的会话键（external_id 为字符串，design.md §1）。"""
    return SessionKey(_ACCOUNT_ID, "group", "556677")


def _at_message(message_id=7001) -> dict:
    """@bot 的群消息事件帧（进站后由 B2 分发器落库 + 交业务 handler）。"""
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
    """轮询等待谓词为真（事件链路与发送都是异步投递）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        await asyncio.sleep(0.02)
    return None


def _op_with_status(repo: BusinessRepository, key: str, status: str):
    """等待条件：操作记录存在**且**已是给定状态（claim 与回执落库之间有异步窗口）。"""
    op = repo.get_operation(key)
    return op if op is not None and op.status == status else None


# ---------------------------------------------------------------- 回环：accepted + message_id
async def test_send_records_accepted_with_upstream_message_id(stores, tmp_path):
    """[FIXTURE] 回环：业务回复发出 → 网关收到 → 记录 accepted + 上游 message_id。"""
    sent_keys: list = []

    def _make_handler(outbox):
        async def _handler(runtime, event, session_key):
            result = await outbox.send(
                runtime,
                session_key,
                "业务回复：收到",
                operation_key="bizop_reply_7001",
                target=str(event.message_id or ""),
            )
            sent_keys.append(result.operation.operation_key)
            return True

        return _handler

    gateway, repo, outbox, assembler, runtimes = await _make_b3_world(
        stores, tmp_path=tmp_path, send_receipt="ok", make_handler=_make_handler
    )
    try:
        runtime = assembler.get(_ACCOUNT_ID)
        await _start_with_gateways(assembler, [runtime])
        assert await gateway.wait_for_client()
        await gateway.push_event(_at_message())

        sent = await _wait_for(lambda: gateway.sent_messages[:1])
        assert sent is not None, "回复未到达网关"
        assert sent[0]["action"] == "send_group_msg"
        assert sent[0]["group_id"] == "556677"
        assert sent[0]["message"] == "业务回复：收到"

        operation = await _wait_for(lambda: _op_with_status(repo, "bizop_reply_7001", "accepted"))
        assert operation is not None, "发件记录未落库或未达 accepted"
        assert operation.account_id == _ACCOUNT_ID
        assert operation.session_key == _session_key().composite()
        assert operation.status == "accepted"  # 上游已接受
        assert operation.target == "7001"  # 操作目标（被回复的上游消息 id）绑定
        assert operation.draft_version == 1
        # 平台消息 id 保留（网关回执 1000001）且入库为字符串
        assert operation.upstream_message_id == "1000001"
        assert sent_keys == ["bizop_reply_7001"]
    finally:
        await assembler.stop_all()
        await gateway.stop()
        repo.close()


# ---------------------------------------------------------------- 双击：只一份记录、只一条出站
async def test_double_submit_records_once_and_sends_once(stores, tmp_path):
    """[FIXTURE] 同一操作键并发提交两次：只一份发件记录、只一条出站（原子认领）。"""
    submitted = asyncio.Event()

    def _make_handler(outbox):
        async def _handler(runtime, event, session_key):
            # 模拟双击：同一操作键并发提交两次（业务层重复点「发送」）
            await asyncio.gather(
                outbox.send(runtime, session_key, "第一条", operation_key="bizop_dbl"),
                outbox.send(runtime, session_key, "第二条", operation_key="bizop_dbl"),
            )
            submitted.set()
            return True  # 业务已接管：不再交还原路由（B2 无双答契约）

        return _handler

    gateway, repo, outbox, assembler, runtimes = await _make_b3_world(
        stores, tmp_path=tmp_path, send_receipt="ok", make_handler=_make_handler
    )
    try:
        runtime = assembler.get(_ACCOUNT_ID)
        await _start_with_gateways(assembler, [runtime])
        assert await gateway.wait_for_client()
        await gateway.push_event(_at_message())
        assert await _wait_for(lambda: submitted.is_set())

        # 只一条出站（第二次提交被原子认领拦截，没有重发）
        assert len(gateway.sent_messages) == 1, "双击产生了重复出站"
        assert gateway.sent_messages[0]["message"] == "第一条"

        # 只一份发件记录（operation_key 唯一约束；claim 不新增行）
        assert await _wait_for(lambda: _op_with_status(repo, "bizop_dbl", "accepted")), "双击提交后记录未达 accepted"
        operations = repo.list_operations_by_account(_ACCOUNT_ID)
        assert len(operations) == 1, "双击产生了重复发件记录"
        assert operations[0].operation_key == "bizop_dbl"
        assert operations[0].status == "accepted"
        assert operations[0].upstream_message_id == "1000001"
    finally:
        await assembler.stop_all()
        await gateway.stop()
        repo.close()


async def test_duplicate_submit_after_completion_does_not_resend(stores, tmp_path):
    """[FIXTURE] 首次发送已闭环后，同键再提交：读回既有记录，不重发。"""

    def _make_handler(outbox):
        async def _handler(runtime, event, session_key):
            await outbox.send(runtime, session_key, "首次", operation_key="bizop_once")
            return True

        return _handler

    gateway, repo, outbox, assembler, runtimes = await _make_b3_world(
        stores, tmp_path=tmp_path, send_receipt="ok", make_handler=_make_handler
    )
    try:
        runtime = assembler.get(_ACCOUNT_ID)
        await _start_with_gateways(assembler, [runtime])
        assert await gateway.wait_for_client()
        await gateway.push_event(_at_message())
        assert await _wait_for(lambda: _op_with_status(repo, "bizop_once", "accepted")), "首次发送未闭环"
        assert len(gateway.sent_messages) == 1

        # 闭环后同键再提交（双击的串行形态）
        again = await outbox.send(runtime, _session_key(), "再发一次", operation_key="bizop_once")
        assert again.sent is False, "已闭环的操作键被重发"
        assert again.receipt is None
        assert again.operation.operation_key == "bizop_once"
        assert again.operation.status == "accepted"

        assert len(gateway.sent_messages) == 1, "串行双击产生了重复出站"
        assert len(repo.list_operations_by_account(_ACCOUNT_ID)) == 1
    finally:
        await assembler.stop_all()
        await gateway.stop()
        repo.close()


# ---------------------------------------------------------------- async：unknown + 无重发
async def test_async_response_records_unknown_and_no_resend(stores, tmp_path):
    """[FIXTURE] 网关回 async（retcode=1，无 message_id）→ 记录 unknown；不重发。"""
    recorded: list = []

    def _make_handler(outbox):
        async def _handler(runtime, event, session_key):
            result = await outbox.send(runtime, session_key, "async 回复", operation_key="bizop_async")
            recorded.append(result)
            return True  # 业务已接管：不再交还原路由（B2 无双答契约）

        return _handler

    gateway, repo, outbox, assembler, runtimes = await _make_b3_world(
        stores, tmp_path=tmp_path, send_receipt="async", make_handler=_make_handler
    )
    try:
        runtime = assembler.get(_ACCOUNT_ID)
        await _start_with_gateways(assembler, [runtime])
        assert await gateway.wait_for_client()
        await gateway.push_event(_at_message())

        # 等发送全程完成（recorded 在 send 返回后追加，回执已落库）
        assert await _wait_for(lambda: recorded[:1]), "业务回复未发出"
        operation = repo.get_operation("bizop_async")
        assert operation is not None, "async 发件记录未落库"
        assert operation.status == "unknown", "async 被当成成功/失败（塌缩）"
        assert operation.upstream_message_id is None

        # 回执三态：上游已受理、结果未知
        receipt = recorded[0].receipt
        assert receipt is not None
        assert receipt.state == "unknown"
        assert receipt.message_id is None

        # 不盲重发：同键再提交仍是 unknown、无第二条出站
        again = await outbox.send(runtime, _session_key(), "async 再发", operation_key="bizop_async")
        assert again.sent is False
        assert again.operation.status == "unknown"
        assert len(gateway.sent_messages) == 1, "unknown 记录被自动重发"

        # 待核对列表能看到它
        pending = outbox.list_pending(_ACCOUNT_ID)
        assert [op.operation_key for op in pending] == ["bizop_async"]
    finally:
        await assembler.stop_all()
        await gateway.stop()
        repo.close()


# ---------------------------------------------------------------- 写后超时/重启：待核对 + 凭证据补记
async def test_restart_keeps_unknown_and_can_confirm_with_evidence(stores, tmp_path):
    """[FIXTURE] async 记录落库后「重启」（新仓储读同一 db）：仍在、仍 unknown、可补记。"""
    db_path = str(tmp_path / "business.db")

    sent_results: list = []

    def _make_handler(outbox):
        async def _handler(runtime, event, session_key):
            sent_results.append(await outbox.send(runtime, session_key, "待核对回复", operation_key="bizop_restart"))
            return True

        return _handler

    gateway, repo, outbox, assembler, runtimes = await _make_b3_world(
        stores, tmp_path=tmp_path, send_receipt="async", make_handler=_make_handler
    )

    try:
        runtime = assembler.get(_ACCOUNT_ID)
        await _start_with_gateways(assembler, [runtime])
        assert await gateway.wait_for_client()
        await gateway.push_event(_at_message())
        assert await _wait_for(lambda: sent_results[:1]), "业务回复未发出"
        operation = repo.get_operation("bizop_restart")
        assert operation is not None and operation.status == "unknown"
        assert len(gateway.sent_messages) == 1
    finally:
        await assembler.stop_all()
        await gateway.stop()
        repo.close()  # 进程「重启」：关闭旧连接

    # 重启：全新的仓储对象读同一 db 文件
    repo2 = BusinessRepository(db_path)
    outbox2 = BusinessOutbox(repo2)
    try:
        # 记录仍在，仍为 unknown（不丢、不准无证据升级）
        persisted = repo2.get_operation("bizop_restart")
        assert persisted is not None, "重启后发件记录丢失"
        assert persisted.status == "unknown"
        assert persisted.session_key == _session_key().composite()
        assert persisted.account_id == _ACCOUNT_ID

        # 待核对入口（B3-UI / X3 复用）
        pending = outbox2.list_pending(_ACCOUNT_ID)
        assert [op.operation_key for op in pending] == ["bizop_restart"]

        # 凭远端证据补记为 accepted（带上游 message_id）
        confirmed = outbox2.confirm_delivered("bizop_restart", upstream_message_id="2000042")
        assert confirmed is True
        final = repo2.get_operation("bizop_restart")
        assert final.status == "accepted"
        assert final.upstream_message_id == "2000042"

        # 补记有守卫：已闭环的记录不能再被补记（unknown -> accepted 只能一次）
        assert outbox2.confirm_delivered("bizop_restart", upstream_message_id="999") is False
        assert repo2.get_operation("bizop_restart").upstream_message_id == "2000042"

        # 补记后不再出现在待核对列表
        assert outbox2.list_pending(_ACCOUNT_ID) == []

        # 明确失败的补记路径（远端排障后回查确认失败）
        assert outbox2.mark_failed("bizop_restart", detail="evidence: upstream dropped") is False
        assert repo2.get_operation("bizop_restart").status == "accepted"
    finally:
        repo2.close()


# ---------------------------------------------------------------- 明确失败：failed + 不重发
async def test_failed_response_records_failed_and_no_resend(stores, tmp_path):
    """[FIXTURE] 网关回明确失败 → 记录 failed（含错误文案）；同键再提交不重发。"""
    recorded: list = []

    def _make_handler(outbox):
        async def _handler(runtime, event, session_key):
            result = await outbox.send(runtime, session_key, "会失败的回复", operation_key="bizop_fail")
            recorded.append(result)
            return True  # 业务已接管：不再交还原路由（B2 无双答契约）

        return _handler

    gateway, repo, outbox, assembler, runtimes = await _make_b3_world(
        stores, tmp_path=tmp_path, send_receipt="failed", make_handler=_make_handler
    )
    try:
        runtime = assembler.get(_ACCOUNT_ID)
        await _start_with_gateways(assembler, [runtime])
        assert await gateway.wait_for_client()
        await gateway.push_event(_at_message())

        operation = await _wait_for(lambda: _op_with_status(repo, "bizop_fail", "failed"))
        assert operation is not None, "失败记录未落库或未达 failed"
        assert operation.status == "failed"
        assert operation.upstream_message_id is None
        # 传输层把失败帧压平成 "retcode=<n> status=failed"（错误串不含 msg，诚实登记）
        assert operation.detail == "retcode=10001 status=failed", "错误文案未入 detail"

        receipt = recorded[0].receipt
        assert receipt is not None
        assert receipt.state == "failed"
        assert receipt.error == "retcode=10001 status=failed"

        # 失败不自动重发；同键再提交读回 failed 记录
        again = await outbox.send(runtime, _session_key(), "重试", operation_key="bizop_fail")
        assert again.sent is False
        assert again.operation.status == "failed"
        assert len(gateway.sent_messages) == 1, "failed 记录被自动重发"

        # 待核对列表不含明确失败
        assert outbox.list_pending(_ACCOUNT_ID) == []
    finally:
        await assembler.stop_all()
        await gateway.stop()
        repo.close()


# ---------------------------------------------------------------- bool API 兼容：旧调用方不退化
async def test_bool_api_still_matches_legacy_semantics():
    """旧 bool 表面层（send_group/send_private）行为不变：成功 True、失败 False。

    async 经真实传输链路被压平成 ok=False（transports.py 既有行为），旧 bool 本就
    返回 False——Receipt 路径的等价断言见 test_receipt_from_result_*。
    """
    manager = _RecordingManager(result={"ok": True, "data": {"message_id": 42}})
    sender = AccountScopeSender("acc_b", "onebot11", manager)
    assert await sender.send_group(SessionKey("acc_b", "group", "556677"), "x") is True

    manager2 = _RecordingManager(result={"ok": False, "error": "connection not online"})
    sender2 = AccountScopeSender("acc_c", "onebot11", manager2)
    assert await sender2.send_private(SessionKey("acc_c", "private", "u"), "x") is False


def test_receipt_from_result_canonical_three_states():
    """_receipt_from_result 对 parse_onebot_response 规范形态的三态判定。"""
    # 明确成功 + 平台消息 id → accepted
    receipt = _receipt_from_result({"ok": True, "data": {"message_id": 1000001}})
    assert receipt.state == "accepted"
    assert receipt.message_id == "1000001"
    assert receipt.as_bool() is True

    # 规范 async（parse_onebot_response 直出形态）：ok=True + async=True + data=None
    receipt = _receipt_from_result({"ok": True, "async": True, "data": None})
    assert receipt.state == "unknown", "async 被塌缩成明确成功"
    assert receipt.message_id is None
    assert receipt.as_bool() is False, "旧 bool 把 async 当成功（本卡修复点）"

    # 无 message_id 的受理：结果未知而非成功
    receipt = _receipt_from_result({"ok": True, "data": {}})
    assert receipt.state == "unknown"

    # 明确失败
    receipt = _receipt_from_result({"ok": False, "error": "retcode=10001 status=failed"})
    assert receipt.state == "failed"
    assert receipt.error == "retcode=10001 status=failed"

    # 传输层压平的 async（3.0 管线真实形态）：ok=False + 错误签名 → 还原成未知
    receipt = _receipt_from_result({"ok": False, "data": None, "error": "retcode=1 status=async"})
    assert receipt.state == "unknown", "压平的 async 被当成明确失败"
    assert receipt.as_bool() is False

    # message_seq（Milky 兼容口径，sender.py:198-207）
    receipt = _receipt_from_result({"ok": True, "data": {"message_seq": 7}})
    assert receipt.state == "accepted"
    assert receipt.message_id == "7"


def test_receipt_state_property_matches_operation_statuses():
    """AccountSendReceipt.state 与 OPERATION_STATUSES 逐字对齐（落库直接消费）。"""
    assert set(OPERATION_STATUSES) == {"accepted", "failed", "unknown"}
    assert AccountSendReceipt(ok=True, message_id="1").state == "accepted"
    assert AccountSendReceipt(ok=True, async_pending=True).state == "unknown"
    assert AccountSendReceipt(ok=False).state == "failed"
    assert AccountSendReceipt(ok=True, message_id=None).state == "unknown"


# ---------------------------------------------------------------- 仓储层：原子认领与条件更新
def test_claim_operation_atomic_among_concurrent_callers(tmp_path):
    """claim_operation 的唯一约束：两个并发认领只有一个成功。"""
    repo = BusinessRepository(str(tmp_path / "business.db"))
    try:
        op = BusinessOperationRecord(
            operation_key="bizop_race",
            account_id="acc_x",
            session_key="acc_x|group|g|",
            target="",
            draft_version=1,
            status="unknown",
        )
        outcomes: list = []

        def _claim():
            outcomes.append(repo.claim_operation(op))

        threads = [threading.Thread(target=_claim) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert outcomes.count(True) == 1, "并发认领没有互斥（双击会产生两份记录）"
        assert len(repo.list_operations_by_account("acc_x")) == 1
        # 认领失败方读回既有记录（不重发路径）
        assert repo.get_operation("bizop_race").status == "unknown"
    finally:
        repo.close()


def test_update_operation_status_expected_status_guard(tmp_path):
    """条件更新（CAS 守卫）：只有状态匹配的行被更新。"""
    repo = BusinessRepository(str(tmp_path / "business.db"))
    try:
        op = BusinessOperationRecord(
            operation_key="bizop_guard", account_id="acc_y", session_key="acc_y|group|g|", status="unknown"
        )
        assert repo.claim_operation(op) is True

        # 守卫命中：unknown -> accepted
        assert (
            repo.update_operation_status(
                "bizop_guard", status="accepted", upstream_message_id="m-1", expected_status="unknown"
            )
            is True
        )
        # 守卫不命中（已 accepted）：更新被拒
        assert (
            repo.update_operation_status("bizop_guard", status="failed", detail="late", expected_status="unknown")
            is False
        )
        record = repo.get_operation("bizop_guard")
        assert record.status == "accepted"
        assert record.upstream_message_id == "m-1"

        # 不给守卫时为既有行为（无条件更新）
        assert repo.update_operation_status("bizop_guard", status="failed") is True
        assert repo.get_operation("bizop_guard").status == "failed"

        # 非法状态仍然拒绝
        with pytest.raises(ValueError):
            repo.update_operation_status("bizop_guard", status="bogus")
        with pytest.raises(ValueError):
            repo.claim_operation(
                BusinessOperationRecord(
                    operation_key="bizop_bad", account_id="acc_y", session_key="acc_y|group|g|", status="bogus"
                )
            )
    finally:
        repo.close()


def test_claim_operation_after_finalization_still_blocks_resend(tmp_path):
    """记录已闭环（accepted）：同键 claim 仍失败——重发必须换键或递增草稿版本。"""
    repo = BusinessRepository(str(tmp_path / "business.db"))
    try:
        op = BusinessOperationRecord(
            operation_key="bizop_done", account_id="acc_z", session_key="acc_z|group|g|", status="unknown"
        )
        assert repo.claim_operation(op) is True
        repo.update_operation_status("bizop_done", status="accepted", upstream_message_id="m-9")

        # 同键再次认领：唯一约束拒绝（无论当前状态）
        assert repo.claim_operation(op) is False
        assert repo.get_operation("bizop_done").status == "accepted"
        assert repo.get_operation("bizop_done").upstream_message_id == "m-9"
    finally:
        repo.close()


async def test_production_assembled_sender_stops_after_account_disabled(stores, tmp_path):
    from dataclasses import replace

    gateway, repo, outbox, assembler, runtimes = await _make_b3_world(stores,tmp_path=tmp_path)
    try:
        await _start_with_gateways(assembler,runtimes)
        assert await gateway.wait_for_client()
        sender = assembler.get(_ACCOUNT_ID).sender
        assert (await sender.send_group_receipt(_session_key(),'before')).state == 'accepted'
        stores.repo.upsert(replace(stores.repo.get(_ACCOUNT_ID),status='disabled'))
        assert (await sender.send_group_receipt(_session_key(),'after')).state == 'failed'
        assert len(gateway.sent_messages) == 1
    finally:
        await assembler.stop_all()
        await gateway.stop()
        repo.close()


@pytest.mark.parametrize("invalid_id", ["", "   ", False, [], {"id": 7}, 1.5])
def test_invalid_receipt_id_does_not_confirm_delivery(invalid_id):
    receipt = _receipt_from_result({"ok": True, "data": {"message_id": invalid_id}})
    assert receipt.state == "unknown"
    assert receipt.message_id is None


def test_receipt_uses_valid_secondary_id():
    receipt = _receipt_from_result({"ok": True, "data": {"message_id": " ", "message_seq": 0}})
    assert receipt.message_id == "0"


def test_unrelated_error_containing_async_is_a_failure():
    receipt = _receipt_from_result({"ok": False, "error": "retcode=10001 status=async"})
    assert receipt.state == "failed"
    assert receipt.error == "retcode=10001 status=async"
