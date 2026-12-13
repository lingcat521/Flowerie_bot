"""W1 微信卡（后端半边）：只收件／指定会话自动答复的**策略判定层**。

契约源：docs/3.1 计划书 §三 W1 + b0d §2.4-1（组合根包装口径）。

定位：本模块只回答一个问题——**「这条入站消息要不要真实发起 AI 调用」**。

- 判定顺序（显式禁用优先）：
  1. ``business.enabled`` 生效值为False → ``BUSINESS_DISABLED``（不答复）；
  2. ``business.auto_reply_policy`` 为 ``off``（含未知值，按关闭处理）→ ``POLICY_OFF``；
  3. ``allowed_only`` → 会话键 ``SessionKey.composite()`` **精确匹配**
     :func:`business_config.auto_reply_targets` 返回的清单；不在清单 →
     ``NOT_ALLOWED_SESSION``；会话键为 None（无法定位）同样不允许（安全默认）；
  4. ``all`` → 放行；
  5. **最后**才查发送能力：``can_send=False`` → ``NO_SEND_CAPABILITY``
     （自动答复仅用于已启用且有发送能力的会话，计划书原文明定）。

- 策略读取失败（配置库异常）→ :class:`Decision` ``CONFIG_ERROR``，
  **降级为不允许**（显式禁用优先：不因配置故障乱回）。

- 「只收件」语义：未允许的入站消息**只入箱**。落库由 B2 的
  ``BusinessEventDispatcher`` 在业务开关**之前**完成
  （``src/runtime/business_event_ingress.py`` dispatch 第 3 步先于第 4 步），
  因此策略关闭/拒绝时收件天然保留——本模块**不碰**落库链路。

挂载方式（b0d §2.4-1，**不改** ``AccountRouter._process_message``）：

- :func:`wrap_ai_call_with_reply_policy` 把组合根的 ``AICall`` 包一层，
  不允许则返回 ``None``——AccountRouter 的回执路径自然走 ``empty_reply``
  （预算退款、无出站、无空回复日志噪声，见交接文档实测结论）；
  召唤判定／冷却／预算／上下文／人格在 router 内部**全部保留**，
  被接管的只有「是否真实发起 AI 调用」这一个决策。
- ``AICall`` 契约只有 ``(user_message, context_text, scope)`` 三参数，
  不携带 session_key；:func:`wrap_event_callback_with_session` 包在原
  ``EventOutCallback``（``router_event_handler`` 产物）外层，经
  :data:`current_session_key` 这个 ``ContextVar`` 把会话键沿同一异步任务
  传到 AI 调用层——事件层语义零变化（B2 的「已处理／交还原路由」契约不受影响，
  策略闸门在 router 之内的 AI 调用层，不是事件层）。

- 发送能力：:func:`runtime_can_send` 从 ``AccountRuntime`` 取
  （装配状态 + sender 可用 + 连接 ``state == "online"``；reverse_ws 账号
  出站经 ``MultiAccountWSServer``，见 ``reverse_ws_server`` 字段），不造新概念。

证据等级：[CODE] 本模块实现 + tests/test_reply_policy.py 覆盖
（ReferenceGateway 回环为 [FIXTURE]）；未做真机联调。
"""

from __future__ import annotations

import contextvars
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Optional

from src.config_store.store import ConfigStore
from src.core.account_scope import AccountRouter, AICall
from src.identity.session import SessionKey
from src.runtime.account_assembly import (
    STATUS_ASSEMBLED,
    STATUS_ASSEMBLED_REVERSE_WS,
    AccountRuntime,
    EventOutCallback,
)
from src.services.business_config import (
    AUTO_REPLY_POLICY_ALL,
    AUTO_REPLY_POLICY_ALLOWED_ONLY,
    auto_reply_policy,
    auto_reply_targets,
    business_enabled,
)
from src.utils.logging_setup import get_logger

__all__ = [
    "DecisionReason",
    "Decision",
    "auto_reply_decision",
    "runtime_can_send",
    "current_session_key",
    "wrap_event_callback_with_session",
    "wrap_ai_call_with_reply_policy",
]

logger = get_logger(__name__)

#: AI 调用层可见的「当前会话键」：由事件层包装
#: (:func:`wrap_event_callback_with_session`) 在交还原路由前置入，
#: 同一异步任务内的 AI 调用包装层据此做会话级策略判定。
current_session_key: contextvars.ContextVar[Optional[SessionKey]] = contextvars.ContextVar(
    "w1_reply_policy_session_key", default=None
)


current_actor = contextvars.ContextVar("workflow_actor", default=("", False))


class DecisionReason(str, Enum):
    """策略判定理由（给 UI / 日志用；``str`` 枚举便于序列化）。"""

    ALLOWED = "allowed"
    BUSINESS_DISABLED = "business_disabled"
    POLICY_OFF = "policy_off"
    NOT_ALLOWED_SESSION = "not_allowed_session"
    NO_SEND_CAPABILITY = "no_send_capability"
    CONFIG_ERROR = "config_error"


@dataclass(frozen=True)
class Decision:
    """一次自动答复策略判定的结果。

    :ivar allowed: 是否允许真实发起 AI 调用（False = 只入件不答复）。
    :ivar reason: 判定理由（:class:`DecisionReason`，结构化日志/UI 用）。
    :ivar account_id: 判定所针对的账号（日志定位用）。
    :ivar session_composite: 会话键 composite（无法定位时为 None）。
    """

    allowed: bool
    reason: DecisionReason
    account_id: str
    session_composite: Optional[str] = None


def auto_reply_decision(
    store: ConfigStore,
    account_id: str,
    session_key: Optional[SessionKey],
    *,
    can_send: bool,
) -> Decision:
    """判定「该账号该会话的这条消息是否自动答复」。

    判定顺序与显式禁用优先原则见模块 docstring；**纯函数**（不写配置库、
    不改任何运行时状态），供 AI 调用包装层与 UI 取数共用同一口径。

    :param store: 配置库（取 ``business.enabled`` / ``business.auto_reply_policy``
        / ``business.auto_reply_sessions`` 的**生效值**，B4 的 resolution 口径）。
    :param account_id: 账号本地 ID（``AccountScope.account_id``）。
    :param session_key: 会话键；``None`` 表示会话无法定位（allowed_only 下
        按不允许处理，安全默认）。
    :param can_send: 该账号当前是否具备发送能力（由调用方经
        :func:`runtime_can_send` 等口径取）。
    :return: :class:`Decision`；配置读取异常一律降级为不允许。
    """
    composite = session_key.composite() if session_key is not None else None
    try:
        if not business_enabled(store, account_id):
            return Decision(False, DecisionReason.BUSINESS_DISABLED, account_id, composite)
        policy = auto_reply_policy(store, account_id)
        if policy == AUTO_REPLY_POLICY_ALL:
            pass  # 全部会话允许（发送能力最后再查）
        elif policy == AUTO_REPLY_POLICY_ALLOWED_ONLY:
            targets = auto_reply_targets(store, account_id) or []
            if composite is None or composite not in targets:
                return Decision(False, DecisionReason.NOT_ALLOWED_SESSION, account_id, composite)
        else:
            # 未知策略值（写入侧 enum validation 已挡；库损坏兜底）按关闭处理
            return Decision(False, DecisionReason.POLICY_OFF, account_id, composite)
    except Exception as exc:  # noqa: BLE001 - 配置故障降级为不允许（显式禁用优先）
        logger.warning(
            "reply_policy_config_error account=%s session=%s err=%s（降级为不答复）",
            account_id,
            composite,
            exc,
            extra={"event": "reply_policy_denied", "account_id": account_id,
                   "session_key": composite, "reason": DecisionReason.CONFIG_ERROR.value},
        )
        return Decision(False, DecisionReason.CONFIG_ERROR, account_id, composite)

    # 最后查发送能力：自动答复仅用于已启用且有发送能力的会话（计划书原文）
    if not can_send:
        return Decision(False, DecisionReason.NO_SEND_CAPABILITY, account_id, composite)
    return Decision(True, DecisionReason.ALLOWED, account_id, composite)


#: 视为「已装配可出站」的运行时状态（B5a 的 reverse_ws 产物单列）。
_SENDABLE_STATUS = (STATUS_ASSEMBLED, STATUS_ASSEMBLED_REVERSE_WS)


def runtime_can_send(runtime: AccountRuntime) -> bool:
    """发送能力口径：从 ``AccountRuntime`` 取（不造新概念）。

    - 装配状态 ∈ ``(assembled, assembled_reverse_ws)`` 且 ``scope`` / ``sender``
      齐备（缺一不可：sender 是出站句柄）；
    - reverse_ws 账号出站经 ``MultiAccountWSServer``（``reverse_ws_server``），
      无 ``UniversalConnection``，视为可发送（离线由发送侧结构化失败兜底）；
    - 其余账号要求 ``runtime.connection.state == "online"``（连接断开/降级时
      不发起自动答复，避免无效调用堆积）。
    """
    if runtime.status not in _SENDABLE_STATUS:
        return False
    if runtime.scope is None or runtime.sender is None:
        return False
    if runtime.reverse_ws_server is not None:
        return True
    connection = runtime.connection
    if connection is None:
        return False
    return connection.state == "online"


def wrap_event_callback_with_session(
    callback: EventOutCallback, router: AccountRouter
) -> EventOutCallback:
    """把会话键注入 :data:`current_session_key` 后再交还原事件回调。

    包在 ``router_event_handler(router, ai_call)`` 的产物外层（组合根装配点）：
    B2 分发器「交还原路由」时先经此处，用 ``router.session_key_for`` 定位
    会话键并置入 ContextVar，同一异步任务内的 AI 调用包装层即可读到。
    事件层语义零变化（异常仍由内层回调各自兜底；本层只做设值/还原）。
    """

    async def on_event_out(runtime: AccountRuntime, event: Any) -> None:  # noqa: ANN001
        session = router.session_key_for(runtime.scope, event) if runtime.scope is not None else None
        token = current_session_key.set(session)
        actor = current_actor.set((str(getattr(event, "actor_id", "") or ""),
                                   getattr(event, "scene", "") not in ("temp", "stranger")))
        try:
            await callback(runtime, event)
        finally:
            current_actor.reset(actor)
            current_session_key.reset(token)

    return on_event_out


def wrap_ai_call_with_reply_policy(
    ai_call: AICall,
    store: ConfigStore,
    *,
    can_send_of: Callable[[str], bool],
    legacy_when_disabled: bool = False,
    on_decision: Optional[Callable[[SessionKey, Decision], None]] = None,
) -> AICall:
    """把策略闸门包在 ``AICall`` 外层（b0d §2.4-1 推荐口径）。

    :param ai_call: 被包装的真实 AI 调用（组合根的 ``_scoped_ai_call``）。
    :param store: 配置库（策略读取）。
    :param can_send_of: ``account_id -> 是否具备发送能力``（组合根从装配产物
        取，见 :func:`runtime_can_send`；策略层不持有装配器，避免循环依赖）。
    :return: 同签名的新 ``AICall``；不允许时记结构化日志并返回 ``None``
        （AccountRouter 回执路径自然走 ``empty_reply``：预算退款、无出站）。
    """
    async def gated_ai_call(user_message: Any, context_text: Any, scope: Any) -> Optional[str]:  # noqa: ANN001
        session_key = current_session_key.get()
        if legacy_when_disabled:
            try:
                if not business_enabled(store, scope.account_id):
                    return await ai_call(user_message, context_text, scope)
            except Exception:
                return None  # A config failure is never permission to send.
        try:
            can_send = bool(can_send_of(scope.account_id))
        except Exception as exc:  # noqa: BLE001 - 能力查询异常降级为不可发送
            logger.warning("reply_policy_can_send_error account=%s err=%s", scope.account_id, exc)
            can_send = False
        decision = auto_reply_decision(store, scope.account_id, session_key, can_send=can_send)
        if on_decision and session_key and session_key.account_id == scope.account_id:
            try:
                on_decision(session_key, decision)
            except Exception:
                logger.warning("reply_policy_trace_failed")
        if not decision.allowed:
            logger.info(
                "reply_policy_denied account=%s session=%s reason=%s",
                decision.account_id,
                decision.session_composite,
                decision.reason.value,
                extra={"event": "reply_policy_denied", "account_id": decision.account_id,
                       "session_key": decision.session_composite,
                       "reason": decision.reason.value},
            )
            return None
        return await ai_call(user_message, context_text, scope)

    return gated_ai_call
