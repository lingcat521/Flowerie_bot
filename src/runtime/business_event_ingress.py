"""B2 业务事件接入：3.0 装配链路的「已处理／交还原路由」契约层。

挂载位置：组合根 ``main.py`` 把 ``AccountRuntimeAssembler(on_event_out=...)``
从 ``router_event_handler(router, ai_call)`` 换成本模块的
``BusinessEventDispatcher.dispatch``——**不改** ``AccountRouter._process_message``
（库级骨架，多 wave 共享），契约全部包在本模块（装配回调包装层）。

事件流（每条经装配层 parse/account_id/stringify 后到达）::

    dispatch(runtime, event)
      ├─ 1. 插件总线投递（§二.5）：plugin_manager.dispatch_event(kind, payload)
      │      —— 3.0 路径此前缺失（b0d §2.4-4），模仿 message_router.py:192-196，
      │      异常隔离；plugin_manager 为 None 时容错跳过（纯装配测试场景）
      ├─ 2. 机器人自身回声（echo）：只落 echo 回执行，不建会话、不入收件箱、不路由
      ├─ 3. 收件先落库（§二.2）：record_message（重放返 False）+ upsert_session
      │      重放（同上游 ID 再次到达）→ 不重复触发业务，也不再走原路由
      ├─ 4. 业务开关（可注入 callable）：关闭 → 透传给原 router_event_handler
      ├─ 5. 业务判定（可注入 handler）：判定「已处理」→ 不再走 router（无双答）
      └─ 6. 未处理 / 开关关闭 / 任一步异常 → 交还原路由（降级，不漏答）

**「已处理／交还原路由」契约**（b0a §9 风险项的漏答防护）：

- 业务分发器自身任何异常（落库、开关、业务 handler、回声判定）都**降级交还
  原路由**，并记日志带 account_id——业务挂了不能让本账号事件无人处理；
- 降级（handoff）仍失败时只记日志（事件在该账号内丢失，不抛出——装配层
  ``_make_on_event`` 已有兜底，此处再加一层 account 级隔离）；
- 业务异常**局限在本账号**：dispatcher 是 per-call 无状态的，一个账号的
  异常不会传播到别的账号（事件分发以 account_id 为边界）。

**回声契约**（echo）：

- 判定：事件 self_identity.user_id 非空，且 message 事件的 actor_id（或
  notice/request/lifecycle 的 operator_id）等于该自身 user_id——即机器人自己
  发出被上游回放 / 自身动作的回执；
- 行为：只追加一条 ``direction="echo"`` 的消息行（B1 预留方向，回执痕迹，
  带上游 ID 参与重放去重），**不 upsert/touch 会话**（不建会话、不断会话
  状态）、**不走业务判定**、**不交还路由**（避免机器人自回复）。

**开关来源**：``BUSINESS_TOGGLE_KEY``（B4 未交付 schema 登记）：组合根默认实现
从 ``config_store`` 按 account scope 读（account 覆盖 > global，未写入视为
关闭，显式开启才生效）。本模块**不定义 schema 键**，只提供读取口与可注入的
``BusinessToggle`` callable。

证据等级：[CODE] 契约实现 + tests/test_business_event_ingress.py 覆盖
（ReferenceGateway 回环为 [FIXTURE]）；未做真机联调。
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Dict, Optional

from src.adapters.proto import InternalEvent
from src.core.account_scope import AccountRouter
from src.identity.session import SessionKey
from src.repositories.business_repository import BusinessRepository
from src.runtime.account_assembly import AccountRuntime, EventOutCallback
from src.utils.logging_setup import get_logger

__all__ = [
    "BUSINESS_TOGGLE_KEY",
    "BusinessToggle",
    "BusinessHandler",
    "BusinessEventDispatcher",
    "plugin_event_payload",
]

logger = get_logger(__name__)

#: 业务总开关的配置键名（config_store 的 account / global 作用域）。
#:
#: B4 交付 schema 登记前该键**未登记**：``ConfigStore.get`` 读不到已写入值时
#: 返回 None → 视为关闭；B4 登记同一键名后即可经 WebUI / account scope 开启。
#: 本模块只读不写、不登记——键定义属 B4 的卡。
BUSINESS_TOGGLE_KEY = "business.enabled"

#: 业务开关：``account_id -> 是否启用业务接管``。抛异常按「关闭」处理（降级旧路由）。
BusinessToggle = Callable[[str], bool]

#: 业务消费者：收到**新**（非重放、非回声）事件时判定「已处理」。
#:
#: - 返回 True：业务已接管（如人工/工作流答复），**不再走原路由**（无双答）；
#: - 返回 False：交还原路由；
#: - 抛异常：按「未处理」处理（降级交还原路由，b0a §9 漏答防护）；
#: - ``session_key`` 为 None 表示会话无法定位（事件仍会到达 handler，由业务
#:   自行决定是否接管）。
BusinessHandler = Callable[[AccountRuntime, InternalEvent, Optional[SessionKey]], Awaitable[bool]]


def plugin_event_payload(event: InternalEvent) -> Dict[str, Any]:
    """投递给插件总线的事件负载（领域语义快照）。

    字段集**镜像** ``MessageRouter._plugin_payload``（message_router.py:209-238），
    保证 3.0 账号事件与 2.x 默认账号事件在插件订阅侧同构；两边刻意不共用
    导入（3.0 链路不依赖 2.x MessageRouter 的重依赖链），字段增删需同步。
    """
    payload: Dict[str, Any] = {
        "kind": event.kind,
        "scope": event.scope,
        "group_id": event.group_id,
        "user_id": event.actor_id,
        "message_id": event.message_id,
        "time": event.timestamp,
        "text": event.text[:2000],
        "at_list": [str(a) for a in event.mentions[:20]],
        "images": event.images[:10],
        "reply_id": event.reply_id,
        "operator_id": event.operator_id or event.actor_id,
        "trace_id": "",
    }
    if event.kind == "notice":
        payload["notice_kind"] = event.notice_kind
    elif event.kind == "request":
        payload["request_kind"] = event.request_kind
    elif event.kind == "lifecycle":
        payload["lifecycle_kind"] = event.lifecycle_kind
    return payload


def _upstream_message_id(event: InternalEvent) -> Optional[str]:
    """去重用的上游 ID：优先 message_id，缺失时用稳定 event_id（notice 类回放保护）。"""
    if event.message_id is not None:
        return str(event.message_id)
    return event.event_id or None


def _event_source(runtime: AccountRuntime) -> str:
    """消息行的 source：协议端实现名（探测报告优先，未探测时退协议标识）。"""
    report = runtime.impl_report
    if isinstance(report, dict):
        name = report.get("impl_name")
        if name:
            return str(name)
    connection = runtime.connection_record
    if connection is not None:
        return str(connection.protocol or "unknown")
    return "unknown"


def _content_type(event: InternalEvent) -> str:
    """消息内容类型：text/notice/image/file/mixed（MESSAGE_CONTENT_TYPES）。"""
    if event.kind != "message":
        return "notice"
    if event.images or event.image_files:
        return "mixed" if event.text else "image"
    if event.files:
        return "file"
    return "text"


def _is_self_echo(event: InternalEvent) -> bool:
    """机器人自身回声判定：事件自身 user_id 非空且触发者就是自己。"""
    self_uid = str((event.self_identity or {}).get("user_id") or "")
    if not self_uid:
        return False
    if event.kind == "message":
        return event.actor_id is not None and str(event.actor_id) == self_uid
    return event.operator_id is not None and str(event.operator_id) == self_uid


class BusinessEventDispatcher:
    """业务事件分发器：包在原 ``on_event_out``（router_event_handler）外层。

    :param repo: B1 收件存储（``data/business.db``），事件先落库再处理。
    :param router: 账号作用域编排器——仅复用其 ``session_key_for`` 做会话定位，
        **不调用** ``process_event``（那是原路由 fallback 的职责）。
    :param toggle: 业务开关 callable（见 :data:`BusinessToggle`）。
    :param fallback: 原 ``EventOutCallback``（通常是 ``router_event_handler``）；
        开关关闭 / 业务未处理 / 任一步异常时交还。
    :param business_handler: 可选的业务消费者（见 :data:`BusinessHandler`）；
        None 时开关开启也一律交还原路由（不漏答）。
    :param plugin_manager: 可选的插件管理器（``dispatch_event``）；None 时跳过
        插件投递（纯装配测试 / 插件未初始化场景容错）。
    """

    def __init__(
        self,
        *,
        repo: BusinessRepository,
        router: AccountRouter,
        toggle: BusinessToggle,
        fallback: EventOutCallback,
        business_handler: Optional[BusinessHandler] = None,
        plugin_manager: Optional[Any] = None,
        insight: Optional[Any] = None,
        claim_lease_seconds: float = 300.0,
    ) -> None:
        self._repo = repo
        self._router = router
        self._toggle = toggle
        self._fallback = fallback
        self._business_handler = business_handler
        self._plugin_manager = plugin_manager
        # 业务信号记录器（InsightRecorder）：只读账号/粉丝信号，失败自行降级
        self._insight = insight
        self._claim_lease_seconds = max(1.0, float(claim_lease_seconds or 300.0))

    async def dispatch(self, runtime: AccountRuntime, event: InternalEvent) -> None:
        """总事件回调：回声 → 落库/认领去重 → 插件投递 → 开关 → 业务判定 → （交还原路由）。

        去重与并发认领先于插件投递（done 重放 / processing 并发直接跳过，不重复
        触发插件与业务副作用）；处理失败释放回 pending 供重放重试。
        永不向调用方抛异常（装配层另有兜底，此处按账号隔离 + 降级）。
        """
        account_id = runtime.account_id

        from src.business.shared_commands import protected_command
        if protected_command(event):
            # Pairing codes and explicit personal notes never enter the general inbox, plugin bus or fallback.
            try:
                if self._business_handler and runtime.scope is not None and not _is_self_echo(event) and self._toggle(account_id):
                    key = self._safe_session_key(runtime, event)
                    await self._business_handler(runtime, event, key)
            except Exception as exc:
                logger.warning("personal_command_failed error=%s", type(exc).__name__)
            return

        scope = runtime.scope
        if scope is None:
            # 装配失败的账号本不该收到事件；仍尽力补插件投递后交还原路由
            await self._dispatch_plugins(account_id, event)
            await self._handoff(runtime, event, reason="no_scope")
            return

        # 1. 机器人自身回声：只更新回执，不建会话不入箱不路由
        if _is_self_echo(event):
            if self._record_echo(account_id, runtime, event):
                await self._dispatch_plugins(account_id, event)
            return

        # 2. 收件先落库（§二.2）+ 原子认领（pending/过期 processing -> processing）
        session_key = self._safe_session_key(runtime, event)
        upstream_id = _upstream_message_id(event)
        can_claim = session_key is not None and upstream_id is not None
        claimed = False
        if can_claim:
            recorded = False
            try:
                with self._repo.transaction() as conn:
                    recorded = self._repo.record_message(
                        session_key,
                        direction="inbound",
                        source=_event_source(runtime),
                        upstream_message_id=upstream_id,
                        event_kind=event.kind,
                        content_type=_content_type(event),
                        text=event.text,
                        conn=conn,
                    )
                    if recorded and self._insight is not None and runtime.platform_id == "instagram":
                        try:
                            from src.business.insight_recorder import account_scope

                            fan_scope = account_scope(
                                runtime.platform_id, account_id, getattr(event, "self_identity", None))
                            self._insight.on_fan_event(
                                fan_scope, str(getattr(event, "actor_id", "") or ""),
                                session_key.conversation_type, str(getattr(event, "text", "") or ""),
                            )
                        except Exception:  # noqa: BLE001 - 统计失败不影响事件处理
                            pass
                    if recorded:
                        self._repo.upsert_session(session_key, conn=conn)
            except Exception as exc:  # noqa: BLE001 - 落库失败不丢事件：降级原路由
                logger.error(
                    "business_record_failed account=%s err=%s（降级交还原路由）",
                    account_id,
                    exc,
                    extra={"event": "business_error", "account_id": account_id},
                )
                await self._handoff(runtime, event, reason="record_failed")
                return
            claimer = getattr(self._repo, "claim_message_delivery", None)
            if callable(claimer):
                try:
                    claim_state = claimer(
                        session_key, upstream_id, event.kind or "",
                        lease_seconds=self._claim_lease_seconds,
                    )
                except Exception as exc:  # noqa: BLE001 - 认领失败不丢事件：降级原路由
                    logger.error(
                        "business_claim_failed account=%s err=%s（降级交还原路由）",
                        account_id, exc,
                        extra={"event": "business_error", "account_id": account_id},
                    )
                    await self._handoff(runtime, event, reason="claim_failed")
                    return
                if claim_state == "done":
                    logger.info(
                        "business_event_replay account=%s kind=%s upstream=%s",
                        account_id, event.kind, upstream_id,
                        extra={"account_id": account_id, "upstream_message_id": upstream_id},
                    )
                    return
                if claim_state == "busy":
                    logger.info(
                        "business_event_replay_inflight account=%s kind=%s upstream=%s",
                        account_id, event.kind, upstream_id,
                        extra={"account_id": account_id, "upstream_message_id": upstream_id,
                               "event": "business_retry"},
                    )
                    return
                if claim_state == "claimed":
                    claimed = True
                    if not recorded:
                        logger.warning(
                            "business_event_replay_retry account=%s kind=%s upstream=%s",
                            account_id, event.kind, upstream_id,
                            extra={"account_id": account_id, "upstream_message_id": upstream_id,
                                   "event": "business_retry"})
                else:
                    logger.warning("business_claim_missing account=%s upstream=%s",
                                   account_id, upstream_id)
            else:
                # 兼容无 CAS 接口的旧/替身仓库：至少保留 done 重放跳过语义
                if not recorded:
                    getter = getattr(self._repo, "get_message_delivery", None)
                    delivery = getter(session_key, upstream_id, event.kind or "") if callable(getter) else "done"
                    if delivery == "done":
                        logger.info(
                            "business_event_replay account=%s kind=%s upstream=%s",
                            account_id, event.kind, upstream_id,
                            extra={"account_id": account_id, "upstream_message_id": upstream_id},
                        )
                        return
                    if delivery == "processing":
                        logger.info("business_event_replay_inflight account=%s upstream=%s",
                                    account_id, upstream_id)
                        return
                    logger.warning(
                        "business_event_replay_retry account=%s kind=%s upstream=%s state=%s",
                        account_id, event.kind, upstream_id, delivery,
                        extra={"account_id": account_id, "upstream_message_id": upstream_id,
                               "event": "business_retry"})
                claimed = True

        # 3. 插件总线投递（去重/认领之后，§二.5）：重放 done 或并发 processing 不会重复触发插件
        await self._dispatch_plugins(account_id, event)

        # 4. 业务开关（可注入 callable；异常视为关闭）
        try:
            enabled = bool(self._toggle(account_id))
        except Exception as exc:  # noqa: BLE001 - 开关读取失败不漏答
            logger.error(
                "business_toggle_failed account=%s err=%s（视为关闭，交还原路由）",
                account_id,
                exc,
                extra={"event": "business_error", "account_id": account_id},
            )
            enabled = False

        delivered = False
        if not enabled:
            delivered = await self._handoff(runtime, event, reason="business_off")
        else:
            # 5. 业务判定：已处理 → 不再走 router（无双答）
            handled = False
            handler = self._business_handler
            if handler is not None:
                try:
                    handled = bool(await handler(runtime, event, session_key))
                except Exception as exc:  # noqa: BLE001 - 业务异常局限本账号 + 降级
                    logger.error(
                        "business_handler_failed account=%s err=%s（降级交还原路由）",
                        account_id,
                        exc,
                        extra={"event": "business_error", "account_id": account_id},
                    )
                    handled = False

            # 6. 交还原路由（业务未处理）
            if handled:
                delivered = True
            else:
                delivered = await self._handoff(runtime, event, reason="not_handled")

        if claimed:
            if delivered:
                self._mark_delivered(session_key, upstream_id, event)
            else:
                self._release_delivery(session_key, upstream_id, event)

    def _safe_session_key(self, runtime: AccountRuntime, event: InternalEvent):
        """session_key_for 的安全封装：空 ID/非法 ID 不抛异常，返回 None。"""
        scope = runtime.scope
        if scope is None:
            return None
        try:
            return self._router.session_key_for(scope, event)
        except Exception as exc:  # noqa: BLE001 - 畸形事件不应打断分发链
            logger.warning(
                "business_session_key_failed account=%s kind=%s err=%s",
                runtime.account_id, event.kind, exc,
                extra={"event": "business_error", "account_id": runtime.account_id},
            )
            return None

    async def _dispatch_plugins(self, account_id: str, event: InternalEvent) -> None:
        plugin_manager = self._plugin_manager
        if plugin_manager is None:
            return
        try:
            await plugin_manager.dispatch_event(event.kind, plugin_event_payload(event))
        except Exception as exc:  # noqa: BLE001 - 插件系统异常绝不影响主流程
            logger.error(
                "plugin_dispatch_error account=%s reason=%s",
                account_id,
                exc,
                extra={"event": "plugin_error", "account_id": account_id},
            )

    def _release_delivery(self, session_key, upstream_id, event) -> None:
        """未成功交付：processing -> pending，保留供平台重放重试。"""
        if session_key is None or not upstream_id:
            return
        releaser = getattr(self._repo, "release_message_delivery", None)
        if not callable(releaser):
            return
        try:
            releaser(session_key, upstream_id, event.kind or "")
        except Exception as exc:  # noqa: BLE001 - 释放失败仅告警（租约到期仍可恢复）
            logger.warning("business_release_failed err=%s", exc)

    def _mark_delivered(self, session_key, upstream_id, event) -> None:
        if session_key is None or not upstream_id:
            return
        marker = getattr(self._repo, "mark_message_delivered", None)
        if not callable(marker):
            return
        try:
            marker(session_key, upstream_id, event.kind or "")
        except Exception as exc:  # noqa: BLE001 - 标记失败不影响已交付结果
            logger.warning("business_mark_delivered_failed err=%s", exc)
    async def _handoff(self, runtime: AccountRuntime, event: InternalEvent, *, reason: str) -> bool:
        """降级交还原路由；明确成功（未抛异常且未返回 False）才返回 True。"""
        try:
            outcome = await self._fallback(runtime, event)
        except Exception as exc:  # noqa: BLE001 - 原路由自身另有兜底，此处最后防线
            logger.error(
                "business_handoff_failed account=%s reason=%s err=%s",
                runtime.account_id,
                reason,
                exc,
                extra={"event": "business_error", "account_id": runtime.account_id},
            )
            return False
        if outcome is False:
            logger.warning(
                "business_handoff_rejected account=%s reason=%s",
                runtime.account_id, reason,
                extra={"event": "business_error", "account_id": runtime.account_id},
            )
            return False
        return True

    def _record_echo(self, account_id: str, runtime: AccountRuntime, event: InternalEvent) -> bool:
        """回声落库：只追加 echo 消息行（回执痕迹），不建会话、不路由。返回是否新写入。"""
        scope = runtime.scope
        session_key = self._safe_session_key(runtime, event) if scope is not None else None
        if session_key is None:
            logger.debug("business_echo_no_session account=%s kind=%s", account_id, event.kind)
            return False
        try:
            return bool(self._repo.record_message(
                session_key,
                direction="echo",
                source=_event_source(runtime),
                upstream_message_id=_upstream_message_id(event),
                event_kind=event.kind,
                content_type=_content_type(event),
                text=event.text,
            ))
        except Exception as exc:  # noqa: BLE001 - 回执落库失败不影响主链路
            logger.warning("business_echo_record_failed account=%s err=%s", account_id, exc)
            return False
