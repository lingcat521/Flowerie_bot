"""B5a 反向 WS 多账号生产装配（计划书 §三 B5；b0d §5.3 八项先决条件的组合根接线）。

把已实现的 :class:`src.transport.ws_multi_account.MultiAccountWSServer`（传输层，
700 行，本轮**不改动**）接入生产生命周期。本模块是组合根助手，本身不含传输
协议逻辑，只做「装配 / 绑定令牌 / 事件回调 / 出站适配 / 生命周期」五件事：

- **端口所有者（b0d §5.3-1）**：独立端口 ``FLOWERIE_WS_MULTI_PORT``（默认 0
  自动分配，``actual_port`` 可读），与存量 ``WS_PORT`` 错开。存量 ``ws_server``
  保持默认 QQ 账号**单一所有者**（main.py 四选一逻辑不变）；本服务只服
  ``transport="reverse_ws"`` 的装配账号。默认 QQ（BOT_QQ）的 reverse_ws 记录
  仍交还存量兼容路径（``STATUS_SKIPPED_REVERSE_WS``），避免同账号双入口
  重复消费。两服务可共存的运行时判定见 :meth:`WSMultiProductionService.status`
  （端口 / 连接数 / 账号归属一键可查）。
- **装配分流（§5.3-2）**：``AccountRuntimeAssembler(reverse_ws_production=...)``
  新增装配分支——reverse_ws 账号产出 ``STATUS_ASSEMBLED_REVERSE_WS`` 的
  ``AccountRuntime``；``_TRANSPORTS_ASSEMBLED`` 语义不动（装配器只加分支，
  不改既有签名）。装配产物经 ``AccountRuntime.reverse_ws_server`` 持有服务端
  引用，出站经 ``AccountScopeSender`` → 服务端 ``send_action``。
- **bind token（§5.3-3）**：:class:`WSBindTokenService` 按凭据服务命名约定
  ``wsbind:{account_id}:token``（kind 复用既有合法值 ``onebot_token``，不改
  credentials.py）每账号一个接入令牌，ref 落
  ``connection_params[ws_bind_token_ref]``；``rotate_token`` 轮换后立即生效
  （resolver 每次校验现场 resolve）。未提供 CredentialService 时
  resolver=None——按 ws_multi_account 既有语义，携带 account/token 的连接被拒。
  ⚠️ 已知边界：服务端 resolver 签名是 ``(token) -> bool``（不含 account），
  令牌属「reverse_ws 网关接入级」凭据：query 里的 account 由服务端信任，
  身份不符依赖服务端既有的冲突告警（ws_multi_account.py:524-543）。
- **协议与解析（§5.3-4）**：``parser_factory`` 复用
  ``account_assembly.make_account_parser``；协议由首帧探测或 query
  ``?protocol=``/``?platform=`` 指定（传输层既有能力，本层不重复）。
- **on_event（§5.3-5）**：复刻 ``_make_on_event`` 的装配侧处理（OB11
  ``stringify_event_ids`` + 绑定身份兜底），然后投递 B2 契约层
  ``BusinessEventDispatcher.dispatch``——插件总线投递在 B2 层补齐，本层不重复。
- **出站路由（§5.3-6）**： ``AccountScopeSender`` 持有
  ``_MultiServerActionRouter``（duck-type manager 的 ``dispatch_action``），
  选侵入最小的方式——不改 ``UniversalConnectionManager``；回执走 B3 的
  结构化收据（``AccountSendReceipt``，accepted/failed/unknown）。
- **生命周期（§5.3-7）**：``start()`` 起 ``run()`` 任务并等端口就绪；
  ``shutdown()`` 委派服务端优雅停机；``status()`` 是给 WebUI 账号面板 / 向导
  的只读查询函数（面板展示属 UI 半边，本轮只提供查询函数）。
- **重复连接（§5.3-8）**：出站归最新连接（传输层既有语义）；``status()``
  暴露 ``unbound_connections`` 与缓冲帧数，供向导提示补绑定。

证据等级：[CODE] 组合根装配（依据本仓库既有模块契约）；双账号回环 [FIXTURE]
（ReferenceGateway 进程内回环，非真机协议端——真机验收 BLOCKED BY EXTERNAL
DEPENDENCY，与 b0d §5.1 同口径登记）。
"""

from __future__ import annotations

import asyncio
import secrets
from typing import Any, Callable, Dict, List, Optional

from src.config_store.credentials import CredentialService
from src.config_store.store import ConfigStore
from src.core.account_scope import AccountScope
from src.identity.models import AccountBinding, AccountRecord, ConnectionRecord
from src.repositories.account_repository import AccountRepository
from src.runtime.account_assembly import (
    STATUS_ASSEMBLED_REVERSE_WS,
    STATUS_SKIPPED_REVERSE_WS,
    AccountRuntime,
    AccountScopeSender,
    EventOutCallback,
    _AccountConfigView,
    make_account_parser,
    stringify_event_ids,
)
from src.transport.ws_multi_account import AuthTokenResolver, MultiAccountWSServer
from src.utils.logging_setup import get_logger

__all__ = [
    "WS_BIND_TOKEN_PARAM",
    "WSBindTokenService",
    "WSMultiProductionService",
    "ws_bind_token_label",
]

logger = get_logger(__name__)

#: bind token 的 ref 落 connection_params 的键名（向导 / 导出只见 ref，不见明文）
WS_BIND_TOKEN_PARAM = "ws_bind_token_ref"

#: 凭据服务里的 kind：onebot_token 是 CREDENTIAL_KINDS 既有合法值（不改 credentials.py）
_WS_BIND_TOKEN_KIND = "onebot_token"


def ws_bind_token_label(account_id: str) -> str:
    """bind token 在凭据服务里的 label（命名约定见 b0-summary 凭据隔离接缝行）。"""
    return "wsbind:%s:token" % account_id


class WSBindTokenService:
    """每账号一个反向 WS 接入令牌（b0d §5.3-3）。

    - 明文存凭据服务后端（FileVault / keyring，信任模型同 ``.env``）；
    - ref 落 ``connection_params``，界面 / 日志 / 导出只见 ref；
    - ``ensure_token`` 幂等；``rotate_token`` 轮换后旧令牌立即失效（resolver
      每次校验都现场 resolve，不缓存）；
    - ``current_token`` 返回明文：仅服务端内部 / 向导「一次性展示」使用，
      不进日志（本服务的日志只记 ref 与账号）。
    """

    def __init__(self, config_store: ConfigStore, credential_service: Optional[CredentialService]) -> None:
        self._config = config_store
        self._creds = credential_service
        self._account_refs: Dict[str, str] = {}

    @property
    def enabled(self) -> bool:
        """是否启用令牌绑定（无凭据服务时降级：resolver=None，按传输层既有语义）。"""
        return self._creds is not None

    # ---------- 写入 ----------

    def ensure_token(self, account_id: str, connection_id: str, connection_params: Dict[str, str]) -> str:
        """取（或首次生成）该账号的接入令牌明文。幂等。

        已有有效 ref → 直接 resolve；ref 丢失或明文失效 → 重新注册并写回
        connection_params（保持「一号一 ref」）。
        """
        self._require_creds()
        ref = self._ref_of(account_id, connection_params)
        if ref is not None:
            value = self._resolve(ref)
            if value:
                self._account_refs[account_id] = ref
                return value
            self._delete_ref(ref)  # 状态非 configured / 明文丢失：清旧 ref 重建
        return self._register_token(account_id, connection_id)

    def rotate_token(self, account_id: str, connection_id: str) -> str:
        """轮换令牌：新明文写入后端，旧令牌立即失效（resolver 现场 resolve）。"""
        creds = self._require_creds()
        params = dict(self._config.list_connection_params(connection_id))
        ref = self._ref_of(account_id, params)
        token = secrets.token_hex(16)
        if ref is None:
            self._register_token(account_id, connection_id, token=token)
        else:
            creds.rotate(ref, token)
            self._account_refs[account_id] = ref
            logger.info("ws_bind_token_rotated account=%s ref=%s", account_id, ref)
        return token

    # ---------- 读取 ----------

    def current_token(self, account_id: str) -> Optional[str]:
        """当前令牌明文（仅服务端内部 / 向导一次性展示；不进日志）。"""
        ref = self._account_refs.get(account_id)
        if ref is None:
            return None
        return self._resolve(ref)

    def make_resolver(self) -> Optional[AuthTokenResolver]:
        """构造传输层要的 ``auth_token_resolver``（无凭据服务时 None=降级拒绝）。"""
        if self._creds is None:
            return None

        def resolver(token: str) -> bool:
            if not token:
                return False
            for ref in list(self._account_refs.values()):
                value = self._resolve(ref)
                if value and secrets.compare_digest(str(value), str(token)):
                    return True
            return False

        def check_account(account: str, token: str) -> bool:
            """账号级 token 校验：token 必须属于指定 account（防跨账号绑定）。"""
            if not account or not token:
                return False
            ref = self._account_refs.get(str(account))
            if not ref:
                return False
            value = self._resolve(ref)
            return bool(value and secrets.compare_digest(str(value), str(token)))

        resolver.check_account = check_account  # type: ignore[attr-defined]
        return resolver

    # ---------- 内部 ----------

    def _require_creds(self) -> CredentialService:
        if self._creds is None:
            raise RuntimeError("WSBindTokenService 未配置凭据服务（token 绑定不可用）")
        return self._creds

    def _register_token(self, account_id: str, connection_id: str, token: Optional[str] = None) -> str:
        creds = self._require_creds()
        value = token if token is not None else secrets.token_hex(16)
        ref = creds.register(
            ws_bind_token_label(account_id),
            _WS_BIND_TOKEN_KIND,
            value=value,
            metadata={"account_id": account_id, "purpose": "ws_bind"},
        )
        self._config.set_connection_param(connection_id, WS_BIND_TOKEN_PARAM, ref)
        self._account_refs[account_id] = ref
        logger.info("ws_bind_token_issued account=%s ref=%s", account_id, ref)
        return value

    def _ref_of(self, account_id: str, connection_params: Dict[str, str]) -> Optional[str]:
        ref = str((connection_params or {}).get(WS_BIND_TOKEN_PARAM) or "").strip()
        if ref:
            return ref
        creds = self._creds
        if creds is None:
            return None
        label = ws_bind_token_label(account_id)
        for item in creds.list():  # 状态视图，不含明文
            if item.get("label") == label:
                return str(item.get("ref_id") or "") or None
        return None

    def _resolve(self, ref: str) -> Optional[str]:
        creds = self._creds
        if creds is None:
            return None
        try:
            return creds.resolve(ref)
        except Exception as exc:  # noqa: BLE001 - 校验路径容错：解析失败按无效令牌处理
            logger.warning("ws_bind_token_resolve_failed ref=%s err=%s", ref, exc)
            return None

    def _delete_ref(self, ref: str) -> None:
        creds = self._creds
        if creds is None:
            return
        try:
            creds.delete(ref)
        except Exception as exc:  # noqa: BLE001 - 清理失败不影响后续注册
            logger.warning("ws_bind_token_delete_failed ref=%s err=%s", ref, exc)


class _MultiServerActionRouter:
    """把 ``MultiAccountWSServer`` 适配成 ``AccountScopeSender`` 需要的 manager。

    出站路由（b0d §5.3-6）选侵入最小的方式：不改 ``UniversalConnectionManager``，
    只 duck-type 它的 ``dispatch_action(account_id, action, params) -> dict``。
    服务端 ``send_action`` 结构化错误不抛，归一化回执直接给 B3 收据链路。
    """

    def __init__(self, server: MultiAccountWSServer) -> None:
        self._server = server

    async def dispatch_action(self, account_id: str, action: str, params: Optional[dict] = None) -> dict:
        return await self._server.send_action(account_id, action, params)


class _LazyBotParser:
    """token 绑定连接的延迟 ``bot_qq`` 解析器（b0d §5.3-4 的边界补件）。

    传输层 ``parser_factory`` 拿到的 ``bot_qq`` 来自 ``state.self_identity``；
    **token 绑定的连接在首帧前尚无该身份**（传输层只在 self 反查绑定时填充），
    OB11 的 @bot 判定会因 ``bot_qq`` 为空失效。此处按首帧自身身份
    （OB12 ``self.user_id`` / OB11 ``self_id``）补齐后再建真实解析器
    （每连接一次，构造后缓存）。OB12 解析器本身也会把事件 self 算入自身，
    延迟补齐主要服务 OB11。
    """

    def __init__(self, bot_qq: str, build: Callable[[str], Any]) -> None:
        self._bot_qq = bot_qq
        self._build = build
        self._parser: Optional[Any] = None

    def parse(self, raw: Dict[str, Any]) -> Any:
        if self._parser is None:
            self._parser = self._build(self._bot_qq or _frame_self_user_id(raw))
        return self._parser.parse(raw)


def _frame_self_user_id(raw: Any) -> str:
    """从事件帧提取自身平台 user_id（OB12 self 段 / OB11 self_id）。"""
    if not isinstance(raw, dict):
        return ""
    self_seg = raw.get("self")
    if isinstance(self_seg, dict):
        user_id = self_seg.get("user_id")
        if user_id not in (None, ""):
            return str(user_id)
    self_id = raw.get("self_id")
    if self_id not in (None, ""):
        return str(self_id)
    return ""


class WSMultiProductionService:
    """反向 WS 多账号生产装配服务（一个进程一个实例，由组合根持有）。

    :param account_repo: 身份仓库（self 身份反查绑定，传输层直接用）。
    :param config_store: 连接参数（bind token ref）+ 账号级配置视图。
    :param credential_service: 凭据服务；None 时降级——token 绑定关闭
        （携带 account/token 的连接按传输层既有语义拒绝）。
    :param on_event_out: B2 契约层总回调（通常是
        ``BusinessEventDispatcher.dispatch``）；None 时事件只记日志。
    :param host/port: 监听地址；port=0 自动分配（:attr:`actual_port` 可读）。
    :param default_qq_bot_id: 默认 QQ 账号的平台 user_id（BOT_QQ）；匹配该身份的
        reverse_ws 记录保持存量 ``ws_server`` 单一所有者（b0d §5.3-1）。
    """

    def __init__(
        self,
        account_repo: AccountRepository,
        config_store: ConfigStore,
        *,
        credential_service: Optional[CredentialService] = None,
        on_event_out: Optional[EventOutCallback] = None,
        host: str = "127.0.0.1",
        port: int = 0,
        default_qq_bot_id: Optional[str] = None,
        request_timeout: float = 8.0,
        drain_timeout: float = 15.0,
        default_protocol: str = "onebot12",
    ) -> None:
        self._repo = account_repo
        self._config = config_store
        self._on_event_out = on_event_out
        self._host = str(host or "127.0.0.1")
        self._port = int(port or 0)
        self._default_qq_bot_id = str(default_qq_bot_id or "").strip() or None
        self.tokens = WSBindTokenService(config_store, credential_service)
        self._runtimes: Dict[str, AccountRuntime] = {}
        self._identities: Dict[str, Dict[str, Any]] = {}
        self._online_marked: set = set()
        self._run_task: Optional[asyncio.Task] = None
        self._server = MultiAccountWSServer(
            self._host,
            self._port,
            parser_factory=self._parser_factory,
            on_event=self._on_event,
            account_repo=account_repo,
            auth_token_resolver=self.tokens.make_resolver(),
            request_timeout=request_timeout,
            drain_timeout=drain_timeout,
            default_protocol=default_protocol,
        )
        self._action_router = _MultiServerActionRouter(self._server)

    # ---------- 查询（WebUI 面板 / 向导的只读口，b0d §5.3-7/8） ----------

    @property
    def server(self) -> MultiAccountWSServer:
        """传输层服务端引用（装配产物持有的同款；供向导/诊断只读使用）。"""
        return self._server

    @property
    def run_task(self) -> Optional[asyncio.Task]:
        return self._run_task

    @property
    def runtimes(self) -> List[AccountRuntime]:
        """reverse_ws 装配产物（按账号 ID 排序）。"""
        return [self._runtimes[aid] for aid in sorted(self._runtimes)]

    def get(self, account_id: str) -> Optional[AccountRuntime]:
        return self._runtimes.get(account_id)

    @property
    def actual_port(self) -> Optional[int]:
        return self._server.actual_port

    @property
    def unbound_connection_count(self) -> int:
        return self._server.unbound_connection_count

    def stats(self) -> Dict[str, Any]:
        return self._server.stats()

    def status(self) -> Dict[str, Any]:
        """只读运维快照：端口 / 连接 / 未绑定连接 / 账号装配与在线状态。

        两个 WS 服务能否共存的判定就在这里：端口互不相同、各自连接数 / 归属
        账号可查（b0d §5.3-1）。面板与向导直接消费本函数（UI 层属其他卡）。
        """
        stats = self._server.stats()
        bound = set(stats["bound_accounts"])
        return {
            "host": self._host,
            "port": self.actual_port,
            "configured_port": self._port or None,
            "connections": stats["connections"],
            "unbound_connections": stats["unbound_connections"],
            "bound_accounts": stats["bound_accounts"],
            "buffered_events": stats["buffered_events"],
            "event_frames_received": stats["event_frames_received"],
            "accounts": [
                {
                    "account_id": aid,
                    "platform_id": runtime.platform_id,
                    "status": runtime.status,
                    "online": aid in bound,
                }
                for aid, runtime in sorted(self._runtimes.items())
            ],
        }

    # ---------- 装配（由 AccountRuntimeAssembler 的 reverse_ws 分支调用） ----------

    def assemble_reverse_ws(
        self, account: AccountRecord, binding: AccountBinding, connection: ConnectionRecord
    ) -> AccountRuntime:
        """装配一个 reverse_ws 账号（b0d §5.3-2）。

        - 默认 QQ（BOT_QQ）的 reverse_ws 记录交还存量兼容路径（单一所有者）；
        - 其余账号：解析器 + ``AccountScopeSender``（出站经本服务）+ ``AccountScope``，
          产出 ``STATUS_ASSEMBLED_REVERSE_WS``；
        - 协议非法 / 参数缺失等异常向上抛，由装配器的隔离不变式兜成
          ``STATUS_FAILED``（与其他传输同一纪律）。
        """
        identity = dict(binding.self_identity or {})
        if self._is_default_qq_account(account, identity):
            logger.info(
                "reverse_ws_default_qq_stays_legacy account=%s（存量 ws_server 单一所有者）", account.account_id
            )
            return AccountRuntime(
                account_id=account.account_id,
                platform_id=account.platform_id,
                status=STATUS_SKIPPED_REVERSE_WS,
                connection_record=connection,
                error="reverse_ws: 默认 QQ 账号保持存量 ws_server（单所有者，b0d §5.3-1）",
            )

        bot_qq = str(identity.get("user_id") or "")
        parser = make_account_parser(connection, bot_qq=bot_qq)
        if self.tokens.enabled:
            # 令牌明文不进日志；ref 已落 connection_params，向导经 ref 展示状态
            self.tokens.ensure_token(
                account.account_id,
                connection.connection_id,
                dict(self._config.list_connection_params(connection.connection_id)),
            )
        sender = AccountScopeSender(
            account.account_id, connection.protocol, self._action_router, self_identity=identity, account_lookup=self._repo.get
        )
        scope = AccountScope(
            account.account_id,
            account.platform_id,
            sender,
            _AccountConfigView(self._config, account.account_id, account.platform_id),
        )
        runtime = AccountRuntime(
            account_id=account.account_id,
            platform_id=account.platform_id,
            status=STATUS_ASSEMBLED_REVERSE_WS,
            scope=scope,
            parser=parser,
            sender=sender,
            connection_record=connection,
            reverse_ws_server=self._server,
        )
        self._runtimes[account.account_id] = runtime
        self._identities[account.account_id] = identity
        logger.info(
            "assemble_reverse_ws_ok account=%s platform=%s protocol=%s",
            account.account_id,
            account.platform_id,
            connection.protocol,
        )
        return runtime

    def _is_default_qq_account(self, account: AccountRecord, identity: Dict[str, Any]) -> bool:
        """默认 QQ 账号判定：已持久化 self_identity 优先；向导新建的空身份连接按账号记录兜底。

        默认 QQ 账号必须留在存量 ws_server 兼容路径（单所有者），否则同账号双入口重复消费。
        """
        default = self._default_qq_bot_id
        if not default:
            return False
        if (str(identity.get("platform") or "") == "qq"
                and str(identity.get("user_id") or "") == default):
            return True
        if str(getattr(account, "platform_id", "") or "") != "qq":
            return False
        haystack = " ".join([
            str(getattr(account, "display_name", "") or ""),
            str(getattr(account, "note", "") or ""),
            str(getattr(account, "account_type", "") or ""),
        ])
        if default in haystack or "默认 QQ" in haystack or "默认qq" in haystack.lower():
            return True
        return False

    # ---------- 事件回调（b0d §5.3-5） ----------

    def _parser_factory(self, protocol: str, bot_qq: str) -> Any:
        """协议 → 账号级解析器（复用 make_account_parser；协议探测在传输层）。"""
        record = ConnectionRecord(
            connection_id="conn_ws_multi",
            transport="reverse_ws",
            protocol=str(protocol or "").strip().lower(),
            created_at=0.0,
            updated_at=0.0,
        )

        def build(bot_qq_value: str) -> Any:
            return make_account_parser(record, bot_qq=bot_qq_value)

        if bot_qq:
            return build(bot_qq)
        # token 绑定连接首帧前无自身身份：延迟到首帧再定 bot_qq
        return _LazyBotParser(bot_qq, build)

    async def _on_event(self, account_id: str, ev: Any) -> None:
        """传输层事件回调：复刻 ``_make_on_event`` 的装配侧处理后投递 B2 契约层。

        传输层已完成 parse + ``account_id`` 注入 + 帧 self_identity 兜底；此处
        只补 OB11 ID 字符串化与连接级绑定身份兜底（与 ``_make_on_event`` 对齐）。
        """
        runtime = self._runtimes.get(account_id)
        if runtime is None:
            logger.warning("ws_multi_event_no_runtime account=%s（装配未覆盖，丢弃）", account_id)
            return
        connection = runtime.connection_record
        protocol = str((connection.protocol if connection is not None else "") or "").strip().lower()
        if protocol == "onebot11":
            ev = stringify_event_ids(ev)
        if not getattr(ev, "self_identity", None):
            identity = self._identities.get(account_id)
            if identity:
                ev.self_identity = dict(identity)
        elif not self._identities.get(account_id):
            # 首帧识别到自身身份（向导空身份绑定回填 / token 绑定首帧 self）：刷新内存身份与出站序列化器
            identity = dict(ev.self_identity)
            self._identities[account_id] = identity
            sender = runtime.sender
            updater = getattr(sender, "update_self_identity", None)
            if callable(updater):
                try:
                    updater(identity)
                except Exception:  # noqa: BLE001 - 身份刷新失败不影响事件投递
                    pass
        if connection is not None and connection.connection_id not in self._online_marked:
            self._online_marked.add(connection.connection_id)
            try:
                updater = getattr(self._repo, "update_connection_status", None)
                if callable(updater):
                    updater(connection.connection_id, "online")
            except Exception:  # noqa: BLE001 - 状态同步 best-effort
                pass
        callback = self._on_event_out
        if callback is None:
            logger.debug(
                "event_dropped account=%s kind=%s（on_event_out 未注入）", account_id, getattr(ev, "kind", None)
            )
            return
        try:
            await callback(runtime, ev)
        except Exception as exc:  # noqa: BLE001 - 回调失败不得拖停连接（传输层另有隔离）
            logger.warning("on_event_out_failed account=%s err=%s", account_id, exc)

    # ---------- 生命周期（b0d §5.3-7） ----------

    async def start(self, timeout: float = 5.0) -> Optional[int]:
        """起 ``run()`` 任务并等端口就绪；返回实际监听端口（best-effort，不抛）。

        组合根在 ingress 栈注册 :meth:`shutdown` 后由 ``AsyncExitStack`` 逆序
        停机（与存量 ``ws_server`` 同栈同纪律）。
        """
        if self._run_task is None:
            self._run_task = asyncio.create_task(self._server.run())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while self.actual_port is None and loop.time() < deadline:
            await asyncio.sleep(0.02)
        if self.actual_port is None:
            logger.warning(
                "ws_multi_not_listening host=%s configured_port=%s（serve 未在 %ss 内就绪，传输层仍在退避重试）",
                self._host,
                self._port or 0,
                timeout,
            )
        return self.actual_port

    async def run(self) -> None:
        """直接阻塞运行（语义同 ``ws_server.run``）；组合根一般用 start()。"""
        await self._server.run()

    async def shutdown(self) -> None:
        """优雅停机：委派传输层（关连接 → 等 in-flight 投递 → 释放服务）。"""
        await self._server.shutdown()
