"""B3 发件出站（后端半边）：发送三态透传 + 发件记录落库（计划书 §二.3 / §三 B3）。

定位
----
独立小模块，**由组合根装配**（B2 契约层 ``BusinessEventDispatcher`` 之后的出站
点）。本模块不改 ``AccountRouter._process_message``（库级骨架），不改
``BusinessEventDispatcher`` 的既有签名——业务消费者（B3-UI 的表单 handler /
工作流）在**已处理**分支里直接调用本模块发送回复，发件记录随之落库。

每个外部写操作有可恢复记录（§二.3）
------------------------------------
出站发送点把这次外部写操作记入 ``business_operations``，四要素在数据库内绑定：

- ``operation_key``：操作键 = 唯一约束（``claim_operation`` 的原子认领依据）；
- ``session_key`` / ``account_id``：目标账号 + 会话键；
- ``draft_version``：草稿版本（本轮由调用方给定；B3-UI 半边接入表单后由表单层
  维护，编辑重发时 +1 且须重新确认）；
- ``status`` ∈ {accepted, failed, unknown}（严格三态，对应
  ``AccountSendReceipt.state``）。

三态映射（§二.3 的两个「必须证明」）::

    回执                    记录状态     行为
    ───────────────────────────────────────────────────────
    ok + 平台 message_id    accepted     已闭环，可回显
    明确失败（错误回执）     failed       不重发，错误文案入 detail
    async / 无 message_id   unknown      待核对：不盲重发
    异常（请求可能已发出）   unknown      待核对：不盲重发

原子认领（双击只产生一份发件记录）
----------------------------------
``BusinessRepository.claim_operation`` 用 ``operation_key`` 主键唯一约束做
``INSERT ... ON CONFLICT DO NOTHING``：重复提交（双击 / 并发重放）只有一个调用
拿到发送权，其余调用直接读回既有记录且**不重发**。终态回写用
``update_operation_status(..., expected_status=...)`` 做条件更新（CAS 守卫），
补记只允许 ``unknown -> accepted``，防止误改已闭环记录。

重启待核对（不盲重发）
---------------------
发送后未收到 message_id（async / 异常 / 写后超时）的记录标 ``unknown``；
``list_pending()`` 给 B3-UI / X3 提供待核对查询入口，
``confirm_delivered()`` / ``mark_failed()`` 提供凭远端证据补记的接口。
**本轮不实现自动重发**——待核对只能人工或凭远端证据补记（§二.3）。

接线点（组合根装配，B3-UI 半边）
--------------------------------
本模块是纯库，不import 组合根。B2 的 ``BusinessEventDispatcher`` 已在 ``main.py``
装配完成；B3-UI 半边在组合根按下述签名装配即可::

    from src.runtime.business_outbox import BusinessOutbox
    _business_outbox = BusinessOutbox(_business_repository)  # 复用 B2 的 repo

    async def _form_handler(runtime, event, session_key):
        result = await _business_outbox.send(
            runtime, session_key, reply_text,
            operation_key=form_operation_key,   # 表单层确定的幂等键
            target=inbound_message_id, draft_version=form_version)
        return result.sent  # 已处理（无论 accepted/failed/unknown，发送都已记账）

    BusinessEventDispatcher(..., business_handler=_form_handler)

证据等级：[CODE] 契约实现 + tests/test_business_outbox.py 覆盖（ReferenceGateway
回环为 [FIXTURE]）；未做真机联调，未接组合根（B3-UI 半边的卡）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, List, Optional

from src.identity.session import SessionKey
from src.repositories.business_repository import (
    BusinessOperationRecord,
    BusinessRepository,
    new_operation_key,
)
from src.runtime.account_assembly import AccountRuntime, AccountSendReceipt
from src.utils.logging_setup import get_logger

__all__ = [
    "OutboxSendResult",
    "BusinessOutbox",
]

logger = get_logger(__name__)

#: 待核对状态（与 OPERATION_STATUSES 的 unknown 对齐，重复声明供阅读者直接定位）
STATUS_UNKNOWN = "unknown"
STATUS_ACCEPTED = "accepted"
STATUS_FAILED = "failed"


@dataclass(frozen=True)
class OutboxSendResult:
    """一次 outbox 发送的结果视图（给 B3-UI / 工作流消费）。

    - ``operation``：该操作键的落库记录（双击时是**既有**记录，可能是上一提交
      的中间态——例如首提交仍在发送途中，状态为 unknown）；
    - ``receipt``：三态回执；未真正发送（重复提交 / 运行时无出站句柄）时为 None；
    - ``sent``：是否真正发起了出站——双击命中、发送被原子认领拦截时为 False。
    """

    operation: BusinessOperationRecord
    receipt: Optional[AccountSendReceipt]
    sent: bool
    duplicate: bool = False


class BusinessOutbox:
    """业务发件出站：发 → 落库 → 三态回写；重复提交只一份记录、不重发。

    :param repo: B1 收件存储（``data/business.db``），发件记录与收件记录同库，
        会话/消息/操作三表共用一套事务与 WAL。
    """

    def __init__(self, repo: BusinessRepository) -> None:
        self._repo = repo

    # ---------- 发送 ----------

    async def send(
        self,
        runtime: AccountRuntime,
        session_key: SessionKey,
        message: str,
        *,
        operation_key: Optional[str] = None,
        target: str = "",
        draft_version: int = 1,
    ) -> OutboxSendResult:
        """发一条业务回复并落库（§二.3 外部写操作的可恢复记录）。

        :param runtime: 该账号的装配运行时（出站走 ``runtime.sender``，沿原账号出站）；
        :param session_key: 目标会话键（账号 + 会话定位，DB 内绑定）；
        :param message: 回复正文；
        :param operation_key: 操作幂等键；不给则生成（调用方想防双击必须自己传确定键）；
        :param target: 操作目标（如被回复的上游消息 id，DB 内绑定）；
        :param draft_version: 草稿版本（B3-UI 表单层维护；同键重发递增且须重新确认）；
        :return: :class:`OutboxSendResult`——重复提交时 ``sent=False`` 且不重发。
        """
        if runtime.account_id != session_key.account_id:
            raise ValueError("runtime account does not own session")
        if session_key.conversation_type not in ("group", "private"):
            raise ValueError("unsupported business conversation type")
        key = operation_key or new_operation_key()
        pending = BusinessOperationRecord(
            operation_key=key,
            account_id=session_key.account_id,
            session_key=session_key.composite(),
            target=target,
            draft_version=draft_version,
            status=STATUS_UNKNOWN,  # 发送结果回执前一律视为结果未知（§二.3）
        )

        # 1. 原子认领（唯一约束 + 条件更新）：双击/并发重放只一份记录、只发一次
        if not self._repo.claim_operation(pending):
            existing = self._repo.get_operation(key)
            if existing is None or (existing.account_id, existing.session_key, existing.target, existing.draft_version) != (
                    pending.account_id, pending.session_key, pending.target, pending.draft_version):
                raise ValueError("operation key is bound to a different request")
            logger.info(
                "business_send_skipped_duplicate operation=%s account=%s（重复提交：不重发）",
                key,
                session_key.account_id,
                extra={"event": "send_duplicate", "operation_key": key, "account_id": session_key.account_id},
            )
            return OutboxSendResult(operation=existing, receipt=None, sent=False, duplicate=True)

        return await self._send_claimed(runtime, session_key, message, key)

    async def send_from_desk(self, runtime, desk, actor, proof, form):
        """Bind the reviewed snapshot and the recoverable outbox row in one commit."""
        if (desk.repo is not self._repo or proof["action"] != "send"
                or runtime.account_id != desk.account or runtime.platform_id != desk.platform):
            raise ValueError("invalid")
        with self._repo.transaction() as conn:
            session_key, message, key, version = desk.apply(actor, proof, form)
            pending = BusinessOperationRecord(
                operation_key=key, account_id=desk.account, session_key=session_key.composite(),
                target="", draft_version=version, status=STATUS_UNKNOWN,
            )
            if not self._repo.claim_operation(pending, conn=conn):
                raise ValueError("stale")
        return await self._send_claimed(runtime, session_key, message, key)

    async def _send_claimed(self, runtime, session_key, message, key):
        sender = runtime.sender
        if sender is None:
            # 装配失败的运行时不该走到这里（B2 交还原路由），防御性记 failed
            self._repo.update_operation_status(
                key, status=STATUS_FAILED, detail="sender unavailable (runtime not assembled)", expected_status=STATUS_UNKNOWN
            )
            return OutboxSendResult(operation=self._repo.get_operation(key), receipt=None, sent=False)

        # 2. 发送（三态回执，异常按「结果未知」处理：请求可能已发出，不盲重发）
        try:
            receipt = await self._dispatch_send(sender, session_key, message)
        except Exception as exc:  # noqa: BLE001 - 发件失败不能拖垮业务链路，按未知落库
            logger.error(
                "business_send_exception operation=%s account=%s err=%s（记 unknown，待核对）",
                key,
                session_key.account_id,
                exc,
                extra={"event": "send_error", "operation_key": key, "account_id": session_key.account_id},
            )
            self._repo.update_operation_status(key, status=STATUS_UNKNOWN, detail="send exception: %s" % exc, expected_status=STATUS_UNKNOWN)
            return OutboxSendResult(operation=self._repo.get_operation(key), receipt=None, sent=True)

        # 3. 三态回写（accepted / failed / unknown 与回执逐字对齐）
        self._repo.update_operation_status(
            key,
            status=receipt.state,
            upstream_message_id=receipt.message_id,
            detail=(receipt.error or ""),
            expected_status=STATUS_UNKNOWN,
        )
        logger.info(
            "business_send_recorded operation=%s status=%s upstream=%s",
            key,
            receipt.state,
            receipt.message_id,
            extra={
                "event": "send_recorded",
                "operation_key": key,
                "status": receipt.state,
                "upstream_message_id": receipt.message_id,
            },
        )
        return OutboxSendResult(operation=self._repo.get_operation(key), receipt=receipt, sent=True)

    async def _dispatch_send(self, sender: Any, session_key: SessionKey, message: str) -> AccountSendReceipt:
        """按会话类型选出站方法；channel/temp 一律走群接口（OB11 无频道动作）。"""
        if session_key.conversation_type == "private":
            return await sender.send_private_receipt(session_key, message)
        return await sender.send_group_receipt(session_key, message)

    # ---------- 待核对（unknown）查询入口（B3-UI / X3 复用） ----------

    def count_pending(self, account_id: str) -> int:
        return self._repo.count_pending_operations(account_id)

    def list_pending(self, account_id: str, *, limit: int = 100,
                     cursor: Optional[tuple[float, str]] = None) -> List[BusinessOperationRecord]:
        """列待核对（unknown）记录：async 受理 / 超时 / 重启中断的发送。

        按 ``updated_at`` 倒序——最近悬而未决的先处理。重启后 ``BusinessRepository``
        新建对象读同一 db，记录仍在（测试覆盖）。
        """
        return self._repo.list_operations_by_account(account_id, status=STATUS_UNKNOWN, limit=limit, cursor=cursor)

    def list_operations(self, account_id: str, *, limit: int = 100) -> List[BusinessOperationRecord]:
        """列该账号全部发件记录（含三态，B3-UI 会话页/账号页用）。"""
        return self._repo.list_operations_by_account(account_id, limit=limit)

    # ---------- 凭远端证据补记（不盲重发） ----------

    def confirm_delivered(self, operation_key: str, upstream_message_id: str, *, detail: str = "", account_id: Optional[str] = None) -> bool:
        """把待核对记录补记为 accepted（带上游平台消息 id）。

        只允许 ``unknown -> accepted``（``expected_status`` 条件更新守卫）：
        已闭环（accepted）或已明确失败（failed）的记录不能被补记覆盖——
        凭远端证据确认的是「结果未知」的那次发送。
        """
        record = self._repo.get_operation(operation_key)
        if account_id is not None and (record is None or record.account_id != account_id):
            return False
        if not upstream_message_id:
            raise ValueError("confirm_delivered 需要上游平台消息 id 作为证据")
        return self._repo.update_operation_status(
            operation_key,
            status=STATUS_ACCEPTED,
            upstream_message_id=str(upstream_message_id),
            detail=detail,
            expected_status=STATUS_UNKNOWN,
        )

    def mark_failed(self, operation_key: str, *, detail: str = "", account_id: Optional[str] = None) -> bool:
        """把待核对记录补记为 failed（凭远端证据确认失败，如上游排障后回查）。

        同样只允许 ``unknown -> failed``；错误文案写入 detail。
        """
        record = self._repo.get_operation(operation_key)
        if account_id is not None and (record is None or record.account_id != account_id):
            return False
        return self._repo.update_operation_status(
            operation_key, status=STATUS_FAILED, detail=detail, expected_status=STATUS_UNKNOWN
        )

    # ---------- 只读视图（测试 / B3-UI 调试用） ----------

    def get(self, operation_key: str) -> Optional[BusinessOperationRecord]:
        """取一条发件记录（不存在返回 None）。"""
        return self._repo.get_operation(operation_key)
