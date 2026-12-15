"""按账号装配运行时（组合根助手）—— design.md §9 阶段二「按账号装配」。

定位
----
这是 ``main.py`` 组合根与库级骨架之间的**装配层**：本身不含业务规则，只把阶段一
已入库的模块接线成「每账号一份」的运行时：

- ``AccountRepository``（身份）→ 账号 / 绑定 / 连接记录；
- ``ConfigStore``（配置）→ 连接参数（``connection_params`` 表）+ 账号级配置视图；
- ``CredentialService``（凭据）→ ``secret_resolver``，只接受引用；
- ``UniversalConnectionManager``（传输）→ 每账号一条 ``UniversalConnection``；
- ``AccountScope`` / ``AccountRouter``（账号作用域）→ 每账号一份状态与出站句柄。

装配产物 ``AccountRuntime`` 交给组合根分流：``on_event_out`` 是装配完成后的总事件
回调（签名 ``async (AccountRuntime, InternalEvent) -> None``），典型实现是包一层
``router_event_handler(router, ai_call)`` 调 ``AccountRouter.process_event``；
QQ 兼容路径（默认 QQ 账号）由组合根自行分流到既有 ``MessageRouter``，本模块不参与。

隔离不变式（[DOC] design.md §9 第 6 条，硬门禁）
------------------------------------------------
**单账号装配失败只记日志并跳过，不得抛崩整个启动**。``assemble_all()`` 对每个账号
单独 try/except：失败账号返回 ``status="failed"`` 的 ``AccountRuntime``（``error``
字段写明原因），其余账号照常装配。连接级隔离（掉线/回调异常不波及其他账号）由
``UniversalConnectionManager`` 已有语义保证。

reverse_ws（[DOC] design.md §9 第 5 条）
----------------------------------------
默认 QQ 账号若是 reverse_ws，**继续走既有 ``ws_server`` 兼容路径**；本模块不为
reverse_ws 建任何 ``UniversalConnection``（``universal_connections`` 的阶段二缺口）。
跳过的账号以 ``status="skipped_reverse_ws"`` 返回，组合根据此分流到存量路径。
``http_poll`` 同理标 ``skipped_unsupported``（标 UNSUPPORTED 跳过，不编造能力）。

B5a 追加（不改上述行为）：组合根注入 ``reverse_ws_production``（见
``src/runtime/ws_multi_production.py``）后，reverse_ws 账号改走
MultiAccountWSServer，产物状态 ``STATUS_ASSEMBLED_REVERSE_WS``（不建
UniversalConnection，出站经 ``AccountRuntime.reverse_ws_server``）；默认 QQ
账号仍交还存量路径（单所有者）。

证据等级：装配逻辑 [CODE]（依据本仓库既有模块契约）；双协议回环验收 [FIXTURE]
（进程内 ReferenceGateway，见 tests/test_account_assembly.py，非真机协议端）。
"""
from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional

from src.adapters.implementation_probe import probe as probe_implementation
from src.adapters.milky_parser import MilkyEventParser
from src.adapters.onebot12_actions import OneBot12ActionSerializer
from src.adapters.onebot12_parser import OneBot12EventParser
from src.adapters.onebot_parser import OneBotEventParser
from src.adapters.proto import EventParser, InternalEvent
from src.config_store import resolve as resolve_config
from src.config_store.credentials import CredentialService
from src.config_store.store import ConfigStore
from src.core.account_scope import AccountRouter, AccountScope, AICall
from src.identity.models import AccountRecord, ConnectionRecord
from src.identity.session import SessionKey
from src.repositories.account_repository import AccountRepository
from src.transport.action_channels import _MILKY_ACTIONS  # 只读引用：OB11 端点 → Milky action 名
from src.transport.universal_connections import (
    UniversalConnection,
    UniversalConnectionManager,
)
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)

#: 装配状态（AccountRuntime.status 取值）
STATUS_ASSEMBLED = "assembled"
STATUS_FAILED = "failed"
STATUS_SKIPPED_REVERSE_WS = "skipped_reverse_ws"
STATUS_SKIPPED_UNSUPPORTED = "skipped_unsupported"
#: B5a：reverse_ws 账号经 MultiAccountWSServer 装配成功（b0d §5.3-2）。
#: 与 STATUS_ASSEMBLED 区分：该账号不持有 UniversalConnection，出站经
#: AccountRuntime.reverse_ws_server（MultiAccountWSServer）。
STATUS_ASSEMBLED_REVERSE_WS = "assembled_reverse_ws"

#: 传输筛选：只有这两种传输进 UniversalConnection（design.md §9 第 3 条）
_TRANSPORTS_ASSEMBLED = ("forward_ws", "http_webhook")

#: 装配期允许的协议（与 universal_connections.PROTOCOLS 对齐；x_api 不走通用装配）
_PROTOCOLS_ASSEMBLED = ("onebot11", "onebot12", "milky")

#: 事件回调签名（与 universal_connections.EventCallback 一致）
EventOutCallback = Callable[["AccountRuntime", InternalEvent], Awaitable[None]]


# --------------------------------------------------------------------------
# ID 字符串化（OB11 新路径用，design.md §1：外部 ID 一律不透明字符串）
# --------------------------------------------------------------------------
#: InternalEvent 里承载「外部 ID」语义的字段：OB11 解析器按事件原样填 int，
#: 新多账号路径统一归一成 str（前导零 / 超长数字 / 非数字 ID 原样保留）。
_ID_FIELDS = (
    "context_group_id",
    "group_id",
    "actor_id",
    "message_id",
    "reply_id",
    "operator_id",
    "target_id",
)


def _stringify_id(value: Any) -> Any:
    """int → str；str 原样；None 保持 None（字段缺失不变成 "None"）。"""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return str(value)


def stringify_event_ids(event: InternalEvent) -> InternalEvent:
    """把 InternalEvent 的外部 ID 字段规范成 str（纯函数，不改语义）。

    - 只做**类型归一**：int/str/None 三态的语义完全不变，event_id（稳定去重键）
      与 raw_data（隔离保留区）一律不动；
    - 供**新多账号路径**用（OB11 解析器产出 int ID）；存量 QQ 主链路（MessageRouter）
      不走这里，保持 2.x 的 int 语义不变（design.md §0 增量式）；
    - 返回新事件对象（dataclasses.replace），原对象不被修改。
    """
    updates = {name: _stringify_id(getattr(event, name)) for name in _ID_FIELDS}
    return dataclasses.replace(event, **updates)


# --------------------------------------------------------------------------
# 解析器装配
# --------------------------------------------------------------------------
def make_account_parser(connection: ConnectionRecord, *, bot_qq: str = "") -> EventParser:
    """按连接协议取该账号的事件解析器（design.md §9 第 3 条）。

    - ``onebot11`` → ``OneBotEventParser``（ID 按事件原样解析，新路径在装配层再经
      :func:`stringify_event_ids` 归一成 str）；
    - ``onebot12`` → ``OneBot12EventParser``（ID 已原生全部字符串）；
    - ``milky`` → ``MilkyEventParser``；
    - 其余协议（含 x_api / 未知值）抛 ``ValueError``，由装配处捕获标 failed。

    :param bot_qq: 该账号自身的平台用户 ID（来自绑定的 self_identity），用于
        @机器人 / 回复机器人判定；空串=不判定。
    """
    protocol = str(connection.protocol or "").strip().lower()
    if protocol == "onebot11":
        # OneBotEventParser 内部把 bot_qq 统一成 str 比较，传 str 或 int 均可
        return OneBotEventParser(bot_qq or None)
    if protocol == "onebot12":
        return OneBot12EventParser(bot_qq or None)
    if protocol == "milky":
        # MilkyEventParser 内部同样 str() 化 bot_qq（milky_parser._scan_segments）
        return MilkyEventParser(bot_qq or None)
    raise ValueError("不支持的连接协议: %r（支持：%s）" % (connection.protocol, _PROTOCOLS_ASSEMBLED))


# --------------------------------------------------------------------------
# 账号出站句柄（实现 account_scope.ScopeSender 协议）
# --------------------------------------------------------------------------
def _milky_message(message: Any) -> Any:
    """Milky 出站消息必须是段数组（OutgoingSegment）；纯文本自动转 text 段。

    行为对齐 ``action_channels.MilkyHTTPChannel``（既有协议端约束，只读引用）。
    """
    if isinstance(message, str):
        return [{"type": "text", "data": {"text": message}}]
    return message


# --------------------------------------------------------------------------
# 发送回执三态（§二.3「上游已接受 / 明确失败 / 结果未知」）
# --------------------------------------------------------------------------
#: 平台消息 id 的候选键：OB11/OB12 用 data.message_id，Milky 用 data.message_seq
#: （兼容口径与 sender.py:198-207 的 send_msg_raw 一致）
_MESSAGE_ID_KEYS = ("message_id", "message_seq")

#: 3.0 出站链路的响应阅读器 ``_onebot_response_reader``（transports.py:59-64）把
#: OneBot async 帧（status="async", retcode=1）**压平**成
#: ``{"ok": False, "error": "retcode=1 status=async"}``——ok 位取自
#: ``(status in (None,"ok")) and (retcode in (None,0))``，async 帧落进失败分支。
#: 该阅读器在多 wave 共享文件 ``transports.py`` 内，本轮按「不改既有行为」纪律
#: 不动它，而是在 :func:`_receipt_from_result` 里按其错误签名把 async 从「明确失败」
#: 中还原出来。[CODE] 证据：transports.py:59-64 + tests/test_business_outbox.py 回环
_ASYNC_ERROR = "retcode=1 status=async"


@dataclass(frozen=True)
class AccountSendReceipt:
    """结构化发送回执：三态 + 平台消息 id（§二.3）。

    - ``ok``：上游未明确拒绝（对齐 ``parse_onebot_response`` 的 ok 位）；
    - ``async_pending``：上游已受理、**结果未知**（OneBot async，retcode=1）；
    - ``message_id``：上游回执里的平台消息 id（accepted 态应有值）；无 message_id
      的受理不能声称成功——``state`` 记为 ``unknown``；
    - ``error``：明确失败时的错误文案。

    ``state`` 与 ``BusinessRepository.OPERATION_STATUSES`` 逐字对齐
    （accepted / failed / unknown），发件落库直接消费。
    """

    ok: bool
    async_pending: bool = False
    message_id: Optional[str] = None
    error: Optional[str] = None

    @property
    def state(self) -> str:
        """三态：accepted=上游已接受（有平台消息 id）/ failed=明确失败 / unknown=结果未知。"""
        if self.async_pending:
            return "unknown"  # 已受理但成败未知：禁止当成成功（§二.3）
        if not self.ok:
            return "failed"
        return "accepted" if self.message_id is not None else "unknown"

    def as_bool(self) -> bool:
        """旧 bool 表面层语义：仅在「上游明确接受且非 async」时为 True。

        既有调用方（``send_group``/``send_private``）经真实传输链路时，async 帧本就
        被压平成 ok=False（旧 bool 也返回 False），此处行为与之逐例一致；
        规范形态（``{"ok": True, "async": True}``）下旧 bool 会把 async 误当成功，
        此处显式纠正——这正是本卡要修的塌缩（b0d §4.3）。
        """
        return self.ok and not self.async_pending


def _extract_message_id(data: Any) -> Optional[str]:
    """从回执 data 里取平台消息 id（OB11/OB12 message_id；Milky message_seq）。"""
    if not isinstance(data, dict):
        return None
    for key in _MESSAGE_ID_KEYS:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
    return None


def _is_async_error(error: Any) -> bool:
    """传输层压平的 async 错误签名（``retcode=1`` 与 ``status=async`` 同时出现）。"""
    return error == _ASYNC_ERROR


def _receipt_from_result(result: Dict[str, Any]) -> AccountSendReceipt:
    """出站动作回执 → 三态结构化回执。

    输入两种形态都吃：

    - 规范形态（``parse_onebot_response`` 直出，HTTP 通道 / 未来传输层升级后）：
      ``{"ok": True, "data": ...}`` / ``{"ok": True, "async": True, "data": None}`` /
      ``{"ok": False, "error": ...}``；
    - 3.0 WS/HTTP 传输层压平形态（transports.py:205 / :397）：async 帧变成
      ``{"ok": False, "error": "retcode=1 status=async"}``——按错误签名还原成
      「上游已受理、结果未知」，**不当作明确失败**。
    """
    ok = bool(result.get("ok"))
    async_pending = bool(result.get("async"))
    error = result.get("error")
    if not ok and (result.get("delivery_unknown") or error in ("timeout", "connection_closed")):
        async_pending = True
    if not ok and not async_pending and _is_async_error(error):
        ok, async_pending = True, True
        error = None  # 压平的 async 错误串不是失败证据
    return AccountSendReceipt(
        ok=ok,
        async_pending=async_pending,
        message_id=_extract_message_id(result.get("data")),
        error=None if ok else (str(error) if error is not None else "send failed"),
    )


class AccountScopeSender:
    """账号作用域出站句柄：把「回复沿原账号出站」落到该账号的连接上。

    实现 ``account_scope.ScopeSender`` 协议（[DOC] design.md §6）：``session_key``
    携带账号与会话定位，本句柄只负责按 ``session_key.external_id``（不透明字符串）
    组协议动作经 ``UniversalConnectionManager.dispatch_action`` 出站。

    - OB11：``send_group_msg`` / ``send_private_msg``，payload ``{group_id|user_id, message}``；
    - OB12：经 ``OneBot12ActionSerializer`` 产 ``send_message`` 帧再分发（帧的 ``self``
      由序列化器按绑定身份组装；per-account 专用连接下 self 非必须，见下方缺口）；
    - milky：动名词映射沿用 ``action_channels._MILKY_ACTIONS``（send_group_msg →
      send_group_message 等，只读引用），消息字符串转 text 段。

    出站结果三态（§二.3）：``send_group_receipt`` / ``send_private_receipt`` 返回
    :class:`AccountSendReceipt`（accepted / failed / unknown + 平台消息 id）；
    旧 bool 方法 ``send_group`` / ``send_private`` 保留，语义不变（失败记日志不抛，
    ScopeSender 契约）。
    """

    def __init__(self, account_id: str, protocol: str, manager: UniversalConnectionManager, *,
                 self_identity: Optional[Dict[str, Any]] = None, account_lookup: Optional[Callable] = None) -> None:
        self.account_id = account_id
        self.protocol = str(protocol or "").strip().lower()
        self._manager = manager
        self._account_lookup = account_lookup
        identity = self_identity or {}
        # OB12 序列化器按本连接的机器人账号身份给非元动作帧带 self（多账号共享连接
        # 时必须；此处 per-account 专用连接，带上是规范容错，不影响专用连接语义）
        self._serializer = OneBot12ActionSerializer(
            platform=str(identity.get("platform") or ""),
            user_id=str(identity.get("user_id") or ""),
        ) if self.protocol == "onebot12" else None

    def update_self_identity(self, identity: Optional[Dict[str, Any]]) -> None:
        """首帧识别到账号自身身份后刷新 OB12 序列化器的 self（身份可为空后补）。"""
        if self.protocol != "onebot12":
            return
        identity = identity or {}
        self._serializer = OneBot12ActionSerializer(
            platform=str(identity.get("platform") or ""),
            user_id=str(identity.get("user_id") or ""),
        )

    async def send_group(self, session_key: SessionKey, message: str) -> bool:
        """发群消息；成功 True，失败/async 受理/异常兜底 False（不抛）。【既有 bool 语义】"""
        return (await self._send_receipt("group", session_key, message)).as_bool()

    async def send_private(self, session_key: SessionKey, message: str) -> bool:
        """发私聊消息；语义同上。【既有 bool 语义】"""
        return (await self._send_receipt("private", session_key, message)).as_bool()

    async def send_group_receipt(self, session_key: SessionKey, message: str) -> AccountSendReceipt:
        """发群消息并返回三态回执（§二.3）：accepted / failed / unknown + 平台消息 id。"""
        return await self._send_receipt("group", session_key, message)

    async def send_private_receipt(self, session_key: SessionKey, message: str) -> AccountSendReceipt:
        """发私聊消息并返回三态回执；语义同上。"""
        return await self._send_receipt("private", session_key, message)

    async def _send_receipt(self, conversation_type: str, session_key: SessionKey,
                            message: Any) -> AccountSendReceipt:
        """组协议动作出站 → 结构化三态回执；失败/异常记日志不抛（ScopeSender 契约）。"""
        if session_key.account_id != self.account_id or session_key.conversation_type != conversation_type:
            return AccountSendReceipt(ok=False, error="account or conversation type mismatch")
        if self._account_lookup is not None:
            try:
                account = self._account_lookup(self.account_id)
                if account is None or account.status != "active":
                    return AccountSendReceipt(ok=False, error="account inactive")
            except Exception:
                return AccountSendReceipt(ok=False, error="account status unavailable")
        try:
            external_id = str(session_key.external_id)
            id_key = "group_id" if conversation_type == "group" else "user_id"
            if self.protocol == "onebot12":
                frame = self._serializer.send_group_message(external_id, message) \
                    if conversation_type == "group" \
                    else self._serializer.send_private_message(external_id, message)
                action, params = str(frame["action"]), dict(frame["params"])
            elif self.protocol == "milky":
                base = "send_group_msg" if conversation_type == "group" else "send_private_msg"
                action = _MILKY_ACTIONS.get(base, base)
                params = {id_key: external_id, "message": _milky_message(message)}
            else:  # onebot11（默认分支，保持与既有端点一致的动名词）
                action = "send_group_msg" if conversation_type == "group" else "send_private_msg"
                params = {id_key: external_id, "message": message}
            result = await self._manager.dispatch_action(self.account_id, action, params)
            receipt = _receipt_from_result(result)
            if receipt.state == "failed":
                logger.warning("account_send_failed account=%s action=%s error=%s",
                               self.account_id, action, receipt.error,
                               extra={"event": "send_failed", "account_id": self.account_id,
                                      "action": action})
            elif receipt.state == "unknown":
                logger.info("account_send_pending account=%s action=%s（发送结果待核对）",
                            self.account_id, action,
                            extra={"event": "send_unknown", "account_id": self.account_id,
                                   "action": action})
            return receipt
        except Exception as exc:  # noqa: BLE001 - ScopeSender 契约：出站失败绝不抛
            # 请求可能已发出：按「结果未知」回报，调用方据此进待核对而非盲重发（§二.3）
            logger.error("account_send_exception account=%s session=%s: %s",
                         self.account_id, session_key.composite(), exc,
                         extra={"event": "send_failed", "account_id": self.account_id})
            return AccountSendReceipt(ok=False, async_pending=True, error="%s: %s" % (type(exc).__name__, exc))


# --------------------------------------------------------------------------
# 装配产物
# --------------------------------------------------------------------------
@dataclass
class AccountRuntime:
    """一个账号装配完成的运行时视图。

    成功装配（status=assembled）时字段完整；失败/跳过的账号仅保证 account_id /
    platform_id / status / error 有效，其余字段为 None（不做半成品推断）。
    """

    account_id: str
    platform_id: str
    status: str = STATUS_FAILED
    scope: Optional[AccountScope] = None
    parser: Optional[EventParser] = None
    sender: Optional[AccountScopeSender] = None
    connection_record: Optional[ConnectionRecord] = None
    connection: Optional[UniversalConnection] = None
    # B5a：reverse_ws 装配产物持有的 MultiAccountWSServer（用于出站与可观测；
    # transport 为 reverse_ws 时不建 UniversalConnection，此字段替代连接引用）
    reverse_ws_server: Optional[Any] = None
    impl_report: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


# --------------------------------------------------------------------------
# 账号级配置视图（config_store.resolve 注入 AccountScope.config）
# --------------------------------------------------------------------------
class _AccountConfigView:
    """把 config_store 的账号作用域解析包成属性取值视图（``AccountScope._cfg`` 兼容）。

    ``getattr(view, "USER_COOLDOWN")`` → ``resolve(store, "account", account_id, key,
    platform_id=...)``：会话覆盖 > 账号覆盖 > 软件默认 > 全局默认 > 内置默认
    （[DOC] design.md §2）。未知键抛 AttributeError → 调用方兜底默认值。

    取值在首次访问后缓存（装配快照）：配置库的 effective_mode 本就要求
    reconnect/restart 生效，运行中热改不在本视图语义内。
    """

    def __init__(self, store: ConfigStore, account_id: str, platform_id: str) -> None:
        self._store = store
        self._account_id = account_id
        self._platform_id = platform_id

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        try:
            value, _source = resolve_config(
                self._store, "account", self._account_id, name, platform_id=self._platform_id)
        except KeyError:
            raise AttributeError(name) from None
        self.__dict__[name] = value  # 缓存（装配快照语义，见类 docstring）
        return value


# --------------------------------------------------------------------------
# 装配器
# --------------------------------------------------------------------------
class AccountRuntimeAssembler:
    """按账号装配运行时（design.md §9 第 3/4 条）。

    ``assemble_all()``：list active accounts → 每账号取事件/动作绑定与连接 →
    筛 transport（forward_ws / http_webhook）→ 连接参数走 config_store 的
    ``connection_params``（url / auth_ref 等）→ ``UniversalConnection`` 注册进
    manager（``secret_resolver = credential_service.resolve``）→ 解析器 / 作用域 /
    出站句柄 → 连接的 on_event 回调：parse → ``event.account_id = account_id`` →
    stringify（OB11 路径）→ ``on_event_out(runtime, event)``。

    :param router: 账号作用域编排器（事件分流由组合根经 ``on_event_out`` 驱动）。
    :param on_event_out: 装配完成后的总事件回调；None 时事件仅记日志（组合根未接入）。
    :param probe: start_all 后是否对 online 的 OB11/OB12 连接做只读实现探测
        （best-effort，不阻塞启动；结果写 ``runtime.impl_report``）。
    :param reverse_ws_production: B5a 反向 WS 生产装配器
        （``WSMultiProductionService``，duck-type：有 ``assemble_reverse_ws``）。
        注入后 ``reverse_ws`` 账号改走 MultiAccountWSServer（产物状态
        ``STATUS_ASSEMBLED_REVERSE_WS``）；None 时维持既有跳过语义（默认 QQ
        走存量 ``ws_server``，design.md §9 第 5 条）。为避免循环导入按
        ``Any`` 声明，实现见 ``src/runtime/ws_multi_production.py``。
    """

    def __init__(
        self,
        account_repo: AccountRepository,
        config_store: ConfigStore,
        credential_service: CredentialService,
        connection_manager: UniversalConnectionManager,
        *,
        router: Optional[AccountRouter] = None,
        on_event_out: Optional[EventOutCallback] = None,
        probe: bool = True,
        probe_timeout: float = 5.0,
        reverse_ws_production: Optional[Any] = None,
    ) -> None:
        self._account_repo = account_repo
        self._config_store = config_store
        self._credential_service = credential_service
        self._connection_manager = connection_manager
        self._router = router
        self._on_event_out = on_event_out
        self._probe = bool(probe)
        self._probe_timeout = float(probe_timeout)
        self._reverse_ws_production = reverse_ws_production
        self._runtimes: List[AccountRuntime] = []

    # ---------- 查询 ----------

    @property
    def runtimes(self) -> List[AccountRuntime]:
        """最近一次 assemble_all() 的产物（含失败/跳过账号）。"""
        return list(self._runtimes)

    def get(self, account_id: str) -> Optional[AccountRuntime]:
        for runtime in self._runtimes:
            if runtime.account_id == account_id:
                return runtime
        return None

    def webhook_routes(self) -> Dict[str, str]:
        """从 http_webhook 连接的 http_event_url 提取 path → account_id 路由表。

        重复 path 会记录冲突告警并从路由表剔除（不再静默保留第一个账号，避免
        第二个账号的事件被错误归属到第一个账号）；管理员需为各账号配置唯一 path。
        """
        from urllib.parse import urlsplit
        routes: Dict[str, str] = {}
        conflicted: set = set()
        for runtime in self._runtimes:
            conn = runtime.connection
            record = runtime.connection_record
            if conn is None or record is None or getattr(conn, "transport_kind", "") != "http_webhook":
                continue
            try:
                raw = self._config_store.list_connection_params(record.connection_id)
            except Exception:  # noqa: BLE001 - 路由表缺失不拖停启动
                continue
            event_url = str(raw.get("http_event_url") or "").strip()
            if not event_url:
                continue
            try:
                path = urlsplit(event_url).path or ""
            except ValueError:
                continue
            if not path or path == "/":
                continue
            if path in conflicted:
                logger.warning("webhook_route_conflict path=%s account=%s（重复 path，已忽略）",
                               path, runtime.account_id)
                continue
            if path in routes:
                first = routes.pop(path)
                conflicted.add(path)
                logger.warning(
                    "webhook_route_conflict path=%s accounts=%s,%s（重复事件回调 path 已停用，"
                    "请为账号配置独立 path）", path, first, runtime.account_id)
                continue
            routes[path] = runtime.account_id
        return routes

    # ---------- 装配 ----------

    async def assemble_all(self) -> List[AccountRuntime]:
        """装配全部 active 账号；单账号失败只标 failed，不抛（隔离不变式）。

        协程：装配要把 ``UniversalConnection`` 注册进 manager（manager.register 是异步）。
        """
        runtimes: List[AccountRuntime] = []
        for account in self._account_repo.list():
            if account.status != "active":
                logger.debug("assemble_skip account=%s status=%s", account.account_id, account.status)
                continue
            try:
                if account.platform_id == "x":
                    bindings = self._account_repo.list_bindings(account.account_id)
                    if len(bindings) == 1:
                        conn = self._account_repo.get_connection(bindings[0].connection_id)
                        if conn and conn.protocol == conn.transport == "x_api":
                            continue  # Only a dedicated native connection is owned by XStudio.
                runtimes.append(await self._assemble_account(account))
            except Exception as exc:  # noqa: BLE001 - 隔离不变式：单账号失败不拖停装配
                logger.error("assemble_failed account=%s err=%s", account.account_id, exc,
                             extra={"event": "assemble_failed", "account_id": account.account_id})
                runtimes.append(AccountRuntime(
                    account_id=account.account_id, platform_id=account.platform_id,
                    status=STATUS_FAILED, error="%s: %s" % (type(exc).__name__, exc),
                ))
        self._runtimes = runtimes
        logger.info("assemble_done total=%s assembled=%s failed=%s skipped=%s",
                    len(runtimes),
                    sum(1 for r in runtimes if r.status == STATUS_ASSEMBLED),
                    sum(1 for r in runtimes if r.status == STATUS_FAILED),
                    sum(1 for r in runtimes if r.status.startswith("skipped_")))
        return runtimes

    async def _assemble_account(self, account: AccountRecord) -> AccountRuntime:
        bindings = self._account_repo.list_bindings(account.account_id)
        if not bindings:
            raise ValueError("账号无任何绑定（account_id=%s）" % account.account_id)
        # 绑定选取：both > event（入站连接）；action-only 账号也要连接出站
        ordered = sorted(bindings, key=lambda b: {"both": 0, "event": 1, "action": 2}.get(b.role, 3))
        binding = ordered[0]
        connection = self._account_repo.get_connection(binding.connection_id)
        if connection is None:
            raise ValueError("绑定指向不存在的连接 connection_id=%s" % binding.connection_id)

        # 传输筛选（design.md §9 第 5 条：reverse_ws 走存量 ws_server 兼容路径）
        if connection.transport == "reverse_ws" and self._reverse_ws_production is not None:
            # B5a（b0d §5.3-2）：reverse_ws 账号改走 MultiAccountWSServer 生产装配；
            # 生产装配器未注入时落到下面的既有跳过分支（_TRANSPORTS_ASSEMBLED
            # 语义不变，默认 QQ 的单所有者兼容路径由生产装配器自行判定交还）。
            return self._reverse_ws_production.assemble_reverse_ws(account, binding, connection)
        if connection.transport == "reverse_ws":
            logger.info("assemble_skip_reverse_ws account=%s connection=%s（走存量 ws_server 兼容路径）",
                        account.account_id, connection.connection_id)
            return AccountRuntime(
                account_id=account.account_id, platform_id=account.platform_id,
                status=STATUS_SKIPPED_REVERSE_WS, connection_record=connection,
                error="reverse_ws: 走存量 ws_server 兼容路径（design.md §9 第 5 条）",
            )
        if connection.transport not in _TRANSPORTS_ASSEMBLED:
            logger.warning("assemble_skip_unsupported account=%s transport=%s",
                           account.account_id, connection.transport)
            return AccountRuntime(
                account_id=account.account_id, platform_id=account.platform_id,
                status=STATUS_SKIPPED_UNSUPPORTED, connection_record=connection,
                error="unsupported transport: %s" % connection.transport,
            )

        # 连接参数（config_store connection_params，design.md §2：连接参数不参与继承）
        params = self._read_connection_params(connection.connection_id)

        # self_identity（网关上报的账号身份）→ bot_qq 判定 + 事件身份兜底
        identity = dict(binding.self_identity or {})
        bot_qq = str(identity.get("user_id") or "")

        parser = make_account_parser(connection, bot_qq=bot_qq)
        sender = AccountScopeSender(account.account_id, connection.protocol,
                                    self._connection_manager, self_identity=identity, account_lookup=self._account_repo.get)
        scope = AccountScope(account.account_id, account.platform_id, sender,
                             _AccountConfigView(self._config_store, account.account_id,
                                                account.platform_id))
        runtime_holder: List[AccountRuntime] = []
        on_event = self._make_on_event(account.account_id, connection, parser, identity, runtime_holder)

        connection_obj = UniversalConnection(
            account_id=account.account_id,
            transport_kind=connection.transport,
            protocol=connection.protocol,
            params=params,
            on_event=on_event,
            secret_resolver=self._credential_service.resolve,
        )
        await self._connection_manager.register(connection_obj)
        runtime = AccountRuntime(
            account_id=account.account_id,
            platform_id=account.platform_id,
            status=STATUS_ASSEMBLED,
            scope=scope,
            parser=parser,
            sender=sender,
            connection_record=connection,
            connection=connection_obj,
        )
        runtime_holder.append(runtime)
        logger.info("assemble_ok account=%s platform=%s transport=%s protocol=%s",
                    account.account_id, account.platform_id, connection.transport, connection.protocol)
        return runtime

    def _read_connection_params(self, connection_id: str) -> Dict[str, Any]:
        """从 config_store 读连接参数并组装 UniversalConnection.params。

        url 的来源按优先级兼容：``url``（装配器视角的标准名）>
        ``gateway_url``（WebUI 连接向导 forward_ws）>
        ``http_action_url``（向导 http_webhook 的动作出站地址；
        webhook 入站端点 ``http_event_url`` 由组合根的 HTTP 接收服务 reads）。
        三者均为向导/装配器同一职责的不同键名，统一在此对齐——
        消除 w8-stage6 缺陷 A 的参数名不一致部分。
        """
        raw = self._config_store.list_connection_params(connection_id)
        url = str(raw.get("url") or raw.get("gateway_url")
                  or raw.get("http_action_url") or "").strip()
        if not url:
            raise ValueError("连接缺少 url 参数（connection_id=%s，config_store.connection_params）" % connection_id)
        params: Dict[str, Any] = {"url": url}
        auth_ref = str(raw.get("auth_ref") or "").strip()
        if auth_ref:
            params["auth_ref"] = auth_ref
        headers_raw = raw.get("headers")
        if headers_raw:
            try:
                headers = json.loads(headers_raw)
            except ValueError:
                logger.warning("connection headers 非法 JSON，已忽略 connection_id=%s", connection_id)
                headers = None
            if isinstance(headers, dict):
                params["headers"] = {str(k): str(v) for k, v in headers.items()}
        return params

    def _make_on_event(self, account_id: str, connection: ConnectionRecord, parser: EventParser,
                       identity: Dict[str, Any],
                       runtime_holder: List["AccountRuntime"]) -> Callable[[str, Dict[str, Any]], Any]:
        """连接级事件回调：parse → account_id → stringify（OB11）→ on_event_out。"""
        protocol = str(connection.protocol or "").strip().lower()
        callback = self._on_event_out

        async def on_event(_account_id: str, frame: Dict[str, Any]) -> None:
            try:
                event = parser.parse(frame)
            except Exception as exc:  # noqa: BLE001 - 单帧解析失败不得拖停连接
                logger.warning("event_parse_failed account=%s err=%s", account_id, exc)
                return
            # design.md §9 第 4 条：process_event 前注入 event.account_id
            event.account_id = account_id
            if protocol == "onebot11":
                event = stringify_event_ids(event)
            if not event.self_identity and identity:
                # OB11 事件无 self 段：用连接级绑定身份兜底（OB12 由解析器从事件提取）
                event.self_identity = dict(identity)
            runtime = runtime_holder[0] if runtime_holder else None
            if callback is None or runtime is None:
                logger.debug("event_dropped account=%s kind=%s（on_event_out 未注入或 runtime 未就绪）",
                             account_id, event.kind)
                return
            try:
                await callback(runtime, event)
            except Exception as exc:  # noqa: BLE001 - 总回调失败不得拖停连接
                logger.warning("on_event_out_failed account=%s err=%s", account_id, exc)

        return on_event

    # ---------- 生命周期 ----------

    async def start_all(self) -> None:
        """启动全部已注册连接（manager 级；单连接失败不阻塞其他），随后 best-effort 探测。"""
        await self._connection_manager.start_all()
        if self._probe:
            for runtime in list(self._runtimes):
                await self._probe_runtime(runtime)

    async def stop_all(self) -> None:
        """优雅关闭全部连接（manager 级；单连接失败不阻塞其他）。"""
        await self._connection_manager.stop_all()

    async def _probe_runtime(self, runtime: AccountRuntime) -> None:
        """只读实现探测：可实现就探，不阻塞（design.md §4）。"""
        connection = runtime.connection
        if connection is None or runtime.status != STATUS_ASSEMBLED:
            return
        if connection.protocol not in ("onebot11", "onebot12"):
            return
        try:
            online = await connection.wait_state("online", timeout=self._probe_timeout)
            if not online:
                logger.debug("probe_skip account=%s state=%s（未 online）",
                             runtime.account_id, connection.state)
                return

            async def ws_request(action: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
                return await self._connection_manager.dispatch_action(runtime.account_id, action, params)

            report = await probe_implementation(connection.protocol, ws_request=ws_request,
                                                timeout=self._probe_timeout)
            runtime.impl_report = report.to_dict()
            logger.info("probe_ok account=%s impl=%s evidence=%s",
                        runtime.account_id, report.impl_name, report.evidence_level)
        except Exception as exc:  # noqa: BLE001 - 探测是 best-effort，失败只记日志
            logger.warning("probe_failed account=%s err=%s", runtime.account_id, exc)


# --------------------------------------------------------------------------
# 组合根便利工具
# --------------------------------------------------------------------------
def router_event_handler(router: AccountRouter, ai_call: AICall) -> EventOutCallback:
    """把 AccountRouter 包成 on_event_out 回调（组合根一行接入事件分流）。

    返回 ``async (runtime, event) -> bool``：调 ``router.process_event``，回执记日志。
    内部错误/未路由（scope 缺失、process_event 抛异常、message 事件未被处理、
    回执 reason=internal_error）向上抛出，让外层 BusinessEventDispatcher 知道
    交还失败而保留 pending，不再把失败事件误标 done 永久吞掉重放。
    """
    async def on_event_out(runtime: AccountRuntime, event: InternalEvent) -> bool:
        if runtime.scope is None:
            logger.warning("router_event_handler: scope 缺失 account=%s", runtime.account_id)
            raise RuntimeError("router_event_handler: scope missing")
        try:
            receipt = await router.process_event(runtime.scope, event, ai_call=ai_call)
        except Exception as exc:  # noqa: BLE001 - 分流失败不得拖停其他账号，但要向上报失败
            logger.error("router_event_failed account=%s err=%s", runtime.account_id, exc,
                         extra={"event": "account_scope_error", "account_id": runtime.account_id})
            raise
        if receipt is None:
            if event.kind == "message":
                logger.warning("router_event_unhandled account=%s kind=%s", runtime.account_id, event.kind)
                raise RuntimeError("router_event_handler: message event unhandled")
            logger.debug("router_event_unhandled account=%s kind=%s", runtime.account_id, event.kind)
            return True
        if receipt.get("reason") == "internal_error":
            logger.error("router_event_internal_error account=%s session=%s",
                         runtime.account_id, receipt.get("session_key"),
                         extra={"event": "account_scope_error", "account_id": runtime.account_id})
            raise RuntimeError("router_event_handler: internal_error")
        if receipt.get("ok"):
            logger.info("router_event_ok account=%s session=%s", runtime.account_id,
                        receipt.get("session_key"))
        else:
            logger.debug("router_event_rejected account=%s reason=%s",
                         runtime.account_id, receipt.get("reason"))
        return True

    return on_event_out
