"""多账号反向 WebSocket 服务（design.md §4「通用 OneBot」+ §9 装配，阶段二）。

与存量 ``ws_server.WebSocketServer``（NapCat 单连接守卫，服务全局单账号）并存：
**不改存量文件**——QQ 默认账号的存量反向 WS 路径继续用 ``ws_server``；本模块服务
「一个端点可同时承载多个网关连接、每个连接绑定一个本地账号」的新多账号场景。

连接路由（三种识别方式，按优先级，[DOC] design.md §4）：
1. **绑定 token**：握手 URL query ``?account=<account_id>&token=<bind_token>``（每账号
   一个接入令牌，由装配方生成与校验；校验失败拒绝 1008），连接立即可投递。
2. **self 身份**：无 query 绑定时按首帧事件确定绑定——OB12 取
   ``self.platform/self.user_id``（复用 ``implementation_probe.detect_self_from_event``）；
   OB11 事件无 self 字段，取事件 ``self_id``（NapCat/go-cqhttp 惯例），缺 self_id 时
   后台发只读 ``get_login_info``（design.md §4）。以 (platform, user_id) 反查
   ``account_repo.get_binding_by_self``。命中前的帧进**有界缓冲**（默认 32 条，满则
   丢旧记日志），绑定后按序回放。
3. 都无法确定 → 连接保持但标 ``unbound``，事件只缓冲不投递，并记日志提示管理员补绑定
   （design.md §4「身份缺失或冲突时提示补绑定」）。补绑定后后续任意一帧触发绑定并
   回放全部缓冲。

每条连接独立持有自己的 echo 配对表与读取任务；``send_action(account_id, ...)`` 路由到
该账号的连接，未绑定/离线/超时返回**结构化错误不抛**；断开时清理本连接 ``_pending``
（``set_exception(ConnectionError)``）。单连接异常/掉线不影响其他连接。run()/shutdown()
对齐存量 ws_server：serve + 逐档退避重试；shutdown 关连接、等 in-flight 事件投递
（drain_timeout 封顶后取消）、释放服务。

证据：[CODE]（真机未验证，design.md §8 验收项 2 BLOCKED 登记）；测试用 ``ReferenceGateway`` 本地回环验收（[FIXTURE]）。

已知边界（诚实登记）：
- OB11 无平台字段：由可选 query ``?platform=qq`` 给出，否则默认 ``qq``；多平台 OB11
  端点必须靠 query 显式指定。``get_login_info`` 探测每连接一次，且**必须在后台任务里
  等回执**——读取循环同步等会自死锁（响应帧靠同一循环读取）；实现不支持时连接保持
  unbound，由管理员补绑定（不猜测身份）。
- 一个账号挂多条连接时出站路由归**最新**连接（旧连接事件仍按该账号投递并记警告）。
- 协议按首帧形态探测（``post_type`` → 11；``type``+``detail_type`` → 12），或由 query
  ``?protocol=`` 显式指定；探测不到用 ``default_protocol``。
"""

import asyncio
import json
import uuid
from collections import deque
from typing import Any, Callable, Dict, List, Optional, Set
from urllib.parse import parse_qs, urlparse

import websockets

from src.adapters.implementation_probe import detect_self_from_event
from src.adapters.proto import EventParser, InternalEvent
from src.utils.logging_setup import get_logger
from src.utils.metrics import registry
from src.utils.trace import trace_context

logger = get_logger(__name__)

_M_WS_EVENTS = registry.counter("ws_multi_events_total", "多账号反向 WS 收到的事件帧总数（按账号）", ["account"])

#: unbound 连接的事件缓冲上限（design.md §4：有界队列，满则丢旧记日志）
MAX_BUFFERED_EVENTS = 32

#: OB11 事件没有平台字段，未由 query 指定时的默认平台
OB11_DEFAULT_PLATFORM = "qq"

_CLOSE_POLICY_VIOLATION = 1008  # 策略违规（鉴权失败/缺 token）
_CLOSE_SHUTDOWN = 1000

#: 按 ws_server 的既有写法：serve 失败后逐档递增退避（5→10→20→40→60 封顶）
_BACKOFF_TIERS = (5, 10, 20, 40, 60)

ParserFactory = Callable[[str, str], EventParser]
EventCallback = Callable[[str, InternalEvent], Any]
AuthTokenResolver = Callable[[str], bool]

_PROTOCOL_ALIASES = {
    "onebot11": "onebot11",
    "11": "onebot11",
    "ob11": "onebot11",
    "onebot_v11": "onebot11",
    "onebot12": "onebot12",
    "12": "onebot12",
    "ob12": "onebot12",
    "onebot_v12": "onebot12",
}


def _normalize_protocol(value: Any) -> str:
    """归一化协议名；无法识别返回 ''（交由帧探测兜底）。"""
    norm = str(value or "").strip().lower()
    return _PROTOCOL_ALIASES.get(norm, "")


class _ConnectionState:
    """一条反向 WS 连接的全部可变状态（每连接独立，互不共享）。"""

    def __init__(self, ws: Any) -> None:
        self.ws: Any = ws
        self.account_id: Optional[str] = None
        self.bind_source = self.protocol = ""  # "token" | "self"（""=未绑定）
        self.parser: Optional[EventParser] = None
        self.pending: Dict[str, asyncio.Future] = {}
        self.buffer: deque = deque(maxlen=MAX_BUFFERED_EVENTS)
        self.event_tasks: Set[asyncio.Task] = set()
        self.send_lock: asyncio.Lock = asyncio.Lock()
        self.closed: bool = False
        self.query_platform = self.query_protocol = ""
        self.self_identity: Dict[str, Any] = {}
        self.pending_identity: Dict[str, Any] = {}  # 已观察到但未命中绑定的身份（补绑定提示用）
        self.unbound_logged = self.conflict_logged = False
        self.login_probed: bool = False  # OB11 get_login_info 每连接只探测一次

    def describe(self) -> str:
        return "account=%s" % (self.account_id or "unbound")


class MultiAccountWSServer:
    """多账号反向 WebSocket 服务（一个端点承载多个网关连接，每连接绑一个本地账号）。

    :param host/port: 监听地址；port=0 自动分配（见 ``actual_port``）。
    :param parser_factory: ``(protocol: str, bot_qq: str) -> EventParser``，按连接协议建
        解析器（bot_qq 为已知 self.user_id，未知为空串）。
    :param on_event: ``async (account_id, InternalEvent) -> None``，事件投递回调；回调异常
        被捕获并记日志，不影响其他连接。
    :param account_repo: :class:`AccountRepository`，按 self 身份反查绑定。
    :param auth_token_resolver: 连接级 token 校验 ``callable(token: str) -> bool``；None=
        不启用 token 绑定（携带 account/token 的连接拒绝 1008，不静默放行）。
    :param request_timeout: 出站动作等回执的超时秒数。
    :param drain_timeout: shutdown/断开时等 in-flight 事件投递的上限秒数。
    :param default_protocol: 帧探测不出协议时的兜底协议。
    :param max_concurrent_events: in-flight 事件投递并发上限；None=不限（交由上层）。
    """

    def __init__(
        self,
        host: str,
        port: int,
        *,
        parser_factory: ParserFactory,
        on_event: EventCallback,
        account_repo: Any,
        auth_token_resolver: Optional[AuthTokenResolver] = None,
        request_timeout: float = 8.0,
        drain_timeout: float = 15.0,
        default_protocol: str = "onebot12",
        max_concurrent_events: Optional[int] = None,
    ) -> None:
        self._host = host
        self._port = port
        self._parser_factory = parser_factory
        self._on_event = on_event
        self._repo = account_repo
        self._auth_token_resolver = auth_token_resolver
        self._request_timeout = request_timeout
        self._drain_timeout = drain_timeout
        self._default_protocol = _normalize_protocol(default_protocol) or "onebot12"
        self._max_buffered = MAX_BUFFERED_EVENTS
        self._semaphore: Optional[asyncio.Semaphore] = None
        if max_concurrent_events is not None and max_concurrent_events > 0:
            self._semaphore = asyncio.Semaphore(max_concurrent_events)

        self._running: bool = True
        self._draining: bool = False
        self._server: Optional[Any] = None
        self._stop_event: asyncio.Event = asyncio.Event()
        self._run_task: Optional[asyncio.Task] = None
        self._connections: Set[_ConnectionState] = set()
        self._handler_tasks: Set[asyncio.Task] = set()
        self._routes: Dict[str, _ConnectionState] = {}
        self._event_frames_received: int = 0

    @property
    def actual_port(self) -> Optional[int]:
        """实际监听端口（port=0 自动分配后在此可读；未启动/已关闭为 None）。"""
        if self._port:
            return self._port
        if self._server is not None:
            try:
                return self._server.sockets[0].getsockname()[1]
            except Exception:  # noqa: BLE001 - 只读探测，失败如实返回 None
                return None
        return None

    @property
    def connection_count(self) -> int:
        return len(self._connections)

    @property
    def unbound_connection_count(self) -> int:
        return sum(1 for s in self._connections if s.account_id is None)

    def bound_accounts(self) -> List[str]:
        """当前有在线连接的账号（出站路由表快照）。"""
        return sorted(self._routes)

    def stats(self) -> Dict[str, Any]:
        """运维可观测快照（连接数/未绑定数/缓冲帧数/已收事件帧数）。"""
        return {
            "connections": len(self._connections),
            "unbound_connections": self.unbound_connection_count,
            "bound_accounts": self.bound_accounts(),
            "buffered_events": sum(len(s.buffer) for s in self._connections),
            "event_frames_received": self._event_frames_received,
        }

    async def run(self) -> None:
        """启动 WS 服务器并保持运行（与 ws_server.run 同语义：逐档退避重试）。"""
        self._run_task = asyncio.current_task() or self._run_task
        attempt = 0
        while self._running:
            try:
                self._server = await websockets.serve(
                    self._handler,
                    self._host,
                    self._port,
                    ping_interval=30,
                    ping_timeout=20,
                    close_timeout=10,
                )
                attempt = 0
                logger.info("MultiAccountWSServer listening on %s:%s", self._host, self.actual_port)
                await self._stop_event.wait()
                break  # shutdown() 置位
            except asyncio.CancelledError:
                self._draining = True
                logger.info("MultiAccountWSServer run task cancelled")
                break
            except Exception as exc:  # noqa: BLE001 - serve 层异常要保活重试，不拖垮进程
                logger.exception("MultiAccountWSServer serve 失败: %s", exc)
                await self._close_server()
                if not self._running:
                    break
                delay = _BACKOFF_TIERS[min(attempt, len(_BACKOFF_TIERS) - 1)]
                attempt += 1
                logger.warning("MultiAccountWSServer %ss 后重试（第 %s 档）", delay, attempt)
                await asyncio.sleep(delay)
        await self._close_server()

    async def shutdown(self) -> None:
        """优雅停机：停止接收新事件 → 关闭全部连接 → 等 in-flight 投递 → 释放服务。

        单连接清理路径各自按 ``drain_timeout`` 等本连接的 in-flight 事件，超时则取消
        （shutdown 优先级更高），与 ws_server.shutdown 同语义。
        """
        self._running = False
        self._draining = True
        self._stop_event.set()
        for state in list(self._connections):
            try:
                await state.ws.close(code=_CLOSE_SHUTDOWN, reason="shutdown")
            except Exception:  # noqa: BLE001 - 关闭路径，忽略单连接异常
                pass
        for task in list(self._handler_tasks):
            if task is asyncio.current_task():
                continue
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=self._drain_timeout)
            except asyncio.TimeoutError:
                logger.warning("MultiAccountWSServer handler 超过 %ss，取消", self._drain_timeout)
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError, Exception:  # noqa: BLE001
                    pass
            except asyncio.CancelledError, Exception:  # noqa: BLE001
                pass
        await self._close_server()
        run_task = self._run_task
        if run_task is not None and run_task is not asyncio.current_task() and not run_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(run_task), timeout=self._drain_timeout)
            except (asyncio.TimeoutError, Exception) as exc:  # noqa: BLE001
                logger.warning("MultiAccountWSServer run 任务未在 %ss 内结束（%s），取消", self._drain_timeout, exc)
                run_task.cancel()
                try:
                    await run_task
                except asyncio.CancelledError, Exception:  # noqa: BLE001
                    pass
        logger.info("MultiAccountWSServer 已优雅关闭", extra={"event": "ws_multi_shutdown_finished"})

    async def send_action(
        self, account_id: str, action: str, params: Optional[dict] = None, timeout: Optional[float] = None
    ) -> dict:
        """经 account_id 对应的连接发送 OneBot 动作（echo 配对，等回执）。

        **结构化错误不抛**：未绑定/离线/超时/断开一律返回 ``{"ok": False, "error": ...}``；
        成功返回 ``{"ok": True, "data": ...}``（兼容 OB 信封与传输层归一化信封）。
        """
        params = dict(params or {})
        state = self._routes.get(account_id)
        if state is None:
            return self._action_error(account_id, action, "account_not_bound", "账号未绑定到任何在线连接")
        if state.closed or state.ws is None:
            return self._action_error(account_id, action, "account_offline", "账号连接已断开")
        try:
            envelope = await self._request_on(state, action, params, timeout)
        except asyncio.TimeoutError:
            return self._action_error(
                account_id, action, "timeout", "动作请求超时（%ss）" % (timeout or self._request_timeout)
            )
        except (ConnectionError, websockets.ConnectionClosed) as exc:
            return self._action_error(account_id, action, "connection_closed", str(exc))
        return self._normalize_action_response(account_id, action, envelope)

    async def _handler(self, ws: Any) -> None:
        """一条连接一个 handler 任务：单连接异常被捕获，不影响其他连接。"""
        state = _ConnectionState(ws)
        self._connections.add(state)
        task = asyncio.current_task()
        if task is not None:
            self._handler_tasks.add(task)
        try:
            if await self._try_query_bind(state) is False:
                return  # token 校验失败：已在握手后以 1008 拒绝
            async for raw in ws:
                await self._handle_frame(state, raw)
        except websockets.ConnectionClosed:
            logger.info("反向 WS 连接断开 %s", state.describe())
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单连接异常不得波及其他连接
            logger.exception("反向 WS 连接处理异常（已隔离）%s: %s", state.describe(), exc)
        finally:
            await self._cleanup_connection(state)
            if task is not None:
                self._handler_tasks.discard(task)

    async def _try_query_bind(self, state: _ConnectionState) -> Optional[bool]:
        """握手 URL query 的账号绑定（路由方式 a）。返回 None=无 query 绑定；False=已拒绝。"""
        query = self._query_of(state.ws)
        state.query_platform = (query.get("platform") or [""])[0].strip().lower()
        state.query_protocol = _normalize_protocol((query.get("protocol") or [""])[0])
        account = (query.get("account") or [""])[0].strip()
        token = (query.get("token") or [""])[0]
        if not account:
            return None
        if not token:
            logger.warning("反向 WS 携带 account=%s 但缺 token，拒绝", account)
            await self._reject(state, "missing token")
            return False
        resolver = self._auth_token_resolver
        if resolver is None:
            logger.warning("反向 WS 收到 account=%s 绑定但未装配 auth_token_resolver，拒绝", account)
            await self._reject(state, "token resolver unavailable")
            return False
        try:
            checker = getattr(resolver, "check_account", None)
            if callable(checker):
                ok = bool(checker(account, token))
            else:
                ok = bool(resolver(token))
        except Exception as exc:  # noqa: BLE001 - 校验器异常按拒绝处理，不拖垮连接处理
            logger.exception("auth_token_resolver 抛异常，按拒绝处理 account=%s: %s", account, exc)
            ok = False
        if not ok:
            logger.warning("反向 WS 绑定 token 校验失败，拒绝 account=%s", account)
            await self._reject(state, "unauthorized")
            return False
        state.account_id = account
        state.bind_source = "token"
        self._register_route(state)
        logger.info("反向 WS 按 token 绑定 account=%s", account)
        return True

    async def _reject(self, state: _ConnectionState, reason: str) -> None:
        try:
            await state.ws.close(code=_CLOSE_POLICY_VIOLATION, reason=reason)
        except Exception:  # noqa: BLE001
            pass

    async def _handle_frame(self, state: _ConnectionState, raw: Any) -> None:
        """处理一条入站帧：回执走 echo 配对；事件帧按绑定状态投递或缓冲。"""
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", "replace")
        if not isinstance(raw, str):
            return
        line = raw.strip()
        if not line:
            return
        try:
            data = json.loads(line)
        except ValueError as exc:
            logger.error("反向 WS 帧非合法 JSON（已跳过，不影响连接）: %s", exc)
            return
        if not isinstance(data, dict):
            return
        echo = data.get("echo")
        if echo is not None:
            fut = state.pending.get(str(echo))
            if fut is not None and not fut.done():
                fut.set_result(data)
            else:
                logger.debug("反向 WS 收到未知 echo=%r，忽略", echo)
            return
        if self._draining:
            return
        if not state.protocol:
            state.protocol = self._detect_protocol(data, state.query_protocol)
        self._event_frames_received += 1
        _M_WS_EVENTS.inc({"account": state.account_id or "unbound"})

        if state.account_id is None:
            account_id = self._resolve_account(state, data)
            if account_id is None:
                # 之前探测/观察到但当时未命中的身份（如 get_login_info 的 pending_identity）：
                # 管理员补绑定后，用当前这一帧重新查仓库并绑定、回放全部缓冲。
                account_id = self._resolve_pending_identity(state)
            if account_id is None:
                if state.protocol == "onebot11" and "self_id" not in data:
                    # OB11 事件无自身身份：后台发 get_login_info（design.md §4）。读取循环里
                    # 同步等回执会自死锁（响应帧靠同一循环读取），故回执经 echo 分支唤醒后
                    # 再绑定并回放缓冲。
                    self._start_login_probe(state)
                self._buffer_event(state, data)
                return
            await self._bind(state, account_id)
        elif state.bind_source == "token":
            self._check_identity_conflict(state, data)
        await self._deliver(state, data)

    def _detect_protocol(self, data: dict, query_protocol: str) -> str:
        """按帧形态探测协议：OB11 有 post_type，OB12 有 type+detail_type。"""
        if query_protocol:
            return query_protocol
        if "post_type" in data:
            return "onebot11"
        if "type" in data and "detail_type" in data:
            return "onebot12"
        return self._default_protocol

    def _resolve_account(self, state: _ConnectionState, data: dict) -> Optional[str]:
        """从一帧事件解析自身身份并反查绑定（路由方式 b）。命中返回 account_id。"""
        identity = detect_self_from_event(data)  # OB12 self{platform,user_id}；OB11 恒 None
        if identity is not None:
            platform, user_id = identity.get("platform") or "", identity.get("user_id") or ""
            if platform and user_id:
                binding = self._lookup_binding(platform, user_id)
                if binding is not None:
                    state.self_identity = dict(identity)
                    return binding.account_id
            state.pending_identity = dict(identity)
            return None  # OB12 有 self 段但不命中绑定：不回退 OB11 路径
        self_id = data.get("self_id")  # OB11 惯例字段（NapCat/go-cqhttp 事件均携带）
        if self_id is not None and str(self_id) != "":
            platform = state.query_platform or OB11_DEFAULT_PLATFORM
            identity = {"platform": platform, "user_id": str(self_id)}
            binding = self._lookup_binding(platform, identity["user_id"])
            if binding is not None:
                state.self_identity = identity
                return binding.account_id
            state.pending_identity = identity
        return None

    def _resolve_pending_identity(self, state: _ConnectionState) -> Optional[str]:
        """用已观察到的 pending_identity 重查绑定（补绑定后的重绑路径）。"""
        identity = state.pending_identity or {}
        platform = str(identity.get("platform") or "")
        user_id = str(identity.get("user_id") or "")
        if not platform or not user_id:
            return None
        binding = self._lookup_binding(platform, user_id)
        if binding is None:
            return None
        state.self_identity = dict(identity)
        return binding.account_id

    def _start_login_probe(self, state: _ConnectionState) -> None:
        """启动 OB11 ``get_login_info`` 后台探测（每连接一次；回执经 echo 分支唤醒）。"""
        if state.login_probed or state.ws is None:
            return
        state.login_probed = True
        echo = uuid.uuid4().hex
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        state.pending[echo] = fut
        task = asyncio.create_task(self._login_probe_task(state, echo, fut))
        state.event_tasks.add(task)
        task.add_done_callback(state.event_tasks.discard)

    async def _login_probe_task(self, state: _ConnectionState, echo: str, fut: asyncio.Future) -> None:
        """发送 get_login_info → 等回执 → 命中绑定则绑定连接并回放缓冲。"""
        try:
            payload = json.dumps({"action": "get_login_info", "params": {}, "echo": echo}, ensure_ascii=False)
            async with state.send_lock:
                await state.ws.send(payload)
        except (ConnectionError, websockets.ConnectionClosed) as exc:
            logger.warning("OB11 get_login_info 探测发送失败（连接保持 unbound）: %s", exc)
            state.pending.pop(echo, None)
            return
        try:
            envelope = await asyncio.wait_for(fut, timeout=self._request_timeout)
        except asyncio.TimeoutError:
            logger.warning("OB11 get_login_info 探测超时（连接保持 unbound）")
            state.pending.pop(echo, None)
            return
        except ConnectionError, websockets.ConnectionClosed:
            return  # 连接断开：cleanup 已把 pending 置为异常，无需再处理
        state.pending.pop(echo, None)
        # 回执是原始 OB 信封 {status,retcode,data}（也可能是归一化 {ok,data,error}）：两种都认
        raw_ok = envelope.get("ok")
        ok = raw_ok if isinstance(raw_ok, bool) else envelope.get("status") == "ok"
        if not ok:
            logger.warning("OB11 get_login_info 回执失败 retcode=%s，连接保持 unbound", envelope.get("retcode"))
            return
        data = envelope.get("data") or {}
        uid = data.get("user_id")
        if uid is None:
            logger.warning("OB11 get_login_info 回执无 user_id，连接保持 unbound")
            return
        platform = state.query_platform or OB11_DEFAULT_PLATFORM
        identity = {"platform": platform, "user_id": str(uid)}
        binding = self._lookup_binding(platform, identity["user_id"])
        if binding is None:
            state.pending_identity = identity
            logger.warning(
                "OB11 get_login_info 得到身份 %s 但无绑定，连接保持 unbound；请管理员补绑定（design.md §4）", identity
            )
            return
        state.self_identity = identity
        await self._bind(state, binding.account_id)

    def _lookup_binding(self, platform: str, user_id: str) -> Optional[Any]:
        """按 (platform, user_id) 反查绑定；仓库异常容错为 None，不抛。"""
        try:
            return self._repo.get_binding_by_self(platform, user_id)
        except Exception as exc:  # noqa: BLE001 - 仓库故障不应打断连接读取循环
            logger.exception("get_binding_by_self 查询失败（platform=%s user_id=%s）: %s", platform, user_id, exc)
            return None

    async def _bind(self, state: _ConnectionState, account_id: str) -> None:
        """绑定连接并回放缓冲事件（按到达顺序）。"""
        state.account_id = account_id
        if not state.bind_source:
            state.bind_source = "self"
        self._register_route(state)
        buffered = list(state.buffer)
        state.buffer.clear()
        logger.info("反向 WS 连接绑定账号 account=%s（回放缓冲事件 %s 条）", account_id, len(buffered))
        for data in buffered:
            await self._deliver(state, data)

    def _register_route(self, state: _ConnectionState) -> None:
        old = self._routes.get(state.account_id or "")
        if old is not None and old is not state and not old.closed:
            logger.warning("账号 %s 已有在线连接，新连接顶替出站路由（旧连接事件仍归属该账号）", state.account_id)
        if state.account_id:
            self._routes[state.account_id] = state

    def _check_identity_conflict(self, state: _ConnectionState, data: dict) -> None:
        """token 绑定的连接上，事件 self 指向别的账号时提示补绑定（design.md §4）。"""
        if state.conflict_logged:
            return
        identity = detect_self_from_event(data)
        self_id = data.get("self_id")
        if not identity and self_id is not None and str(self_id):
            identity = {"platform": state.query_platform or OB11_DEFAULT_PLATFORM, "user_id": str(self_id)}
        if not identity:
            return
        binding = self._lookup_binding(identity.get("platform") or "", identity.get("user_id") or "")
        if binding is not None and binding.account_id != state.account_id:
            state.conflict_logged = True
            logger.warning(
                "身份冲突：连接按 token 绑定 account=%s，但事件 self=%s 指向 "
                "account=%s；按 token 绑定投递，请管理员核对绑定（design.md §4）",
                state.account_id,
                identity,
                binding.account_id,
            )

    def _buffer_event(self, state: _ConnectionState, data: dict) -> None:
        """unbound 连接的事件进有界缓冲；满则丢旧并记日志（design.md §4）。"""
        if len(state.buffer) >= self._max_buffered:
            logger.warning("unbound 连接缓冲已满（%s 条），丢弃最旧事件 %s", self._max_buffered, state.describe())
        state.buffer.append(data)
        if not state.unbound_logged:
            state.unbound_logged = True
            logger.warning(
                "反向 WS 连接未能确定账号身份（identity=%s），事件缓冲待绑定；请管理员在账号库补绑定（design.md §4）",
                state.pending_identity or "无身份信息",
            )

    async def _deliver(self, state: _ConnectionState, data: dict) -> None:
        """解析事件并投递给 on_event（每帧独立任务 + trace_id，并发交由上层）。"""
        if state.parser is None:
            bot_qq = str(state.self_identity.get("user_id", ""))
            try:
                state.parser = self._parser_factory(state.protocol, bot_qq)
            except Exception as exc:  # noqa: BLE001 - 解析器构造失败不 kills 连接
                logger.exception("parser_factory 构造失败（protocol=%s）: %s", state.protocol, exc)
                return
        try:
            ev = state.parser.parse(data)
        except Exception as exc:  # noqa: BLE001 - 单帧解析失败不中断连接
            logger.exception("事件解析失败（已跳过，不影响连接）: %s", exc)
            return
        ev.account_id = state.account_id or ""
        if not ev.self_identity:
            ev.self_identity = self._event_self_identity(state, data) or dict(state.self_identity)
        task = asyncio.create_task(self._dispatch(state.account_id or "", ev, state))
        state.event_tasks.add(task)
        task.add_done_callback(state.event_tasks.discard)

    def _event_self_identity(self, state: _ConnectionState, data: dict) -> Dict[str, Any]:
        """从帧里补提取 self 身份（OB12 self 段 / OB11 self_id）。"""
        identity = detect_self_from_event(data)
        if identity:
            return dict(identity)
        self_id = data.get("self_id")
        if self_id is not None and str(self_id):
            return {"platform": state.query_platform or OB11_DEFAULT_PLATFORM, "user_id": str(self_id)}
        return {}

    async def _dispatch(self, account_id: str, ev: InternalEvent, state: _ConnectionState) -> None:
        """单事件投递：trace_id 贯穿、回调异常隔离、可选并发上限。"""
        with trace_context() as tid:
            try:
                if self._semaphore is not None:
                    await self._semaphore.acquire()
                try:
                    result = self._on_event(account_id, ev)
                    if asyncio.iscoroutine(result):
                        await result
                finally:
                    if self._semaphore is not None:
                        self._semaphore.release()
                logger.debug("ws_multi 事件已投递 account=%s trace=%s", account_id, tid)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 上层业务异常不得波及其他连接
                logger.exception("on_event 投递异常 account=%s（已隔离）: %s", account_id, exc)

    async def _request_on(
        self, state: _ConnectionState, action: str, params: dict, timeout: Optional[float] = None
    ) -> dict:
        """在指定连接上发出动作并等回执（echo 配对，与 ws_server.send_action 同路数）。"""
        ws = state.ws
        if ws is None:
            raise ConnectionError("WS 连接已关闭")
        echo = uuid.uuid4().hex
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        state.pending[echo] = fut
        try:
            payload = json.dumps({"action": action, "params": params, "echo": echo}, ensure_ascii=False)
            async with state.send_lock:
                await ws.send(payload)
            return await asyncio.wait_for(fut, timeout=timeout or self._request_timeout)
        finally:
            state.pending.pop(echo, None)
            if fut.done() and not fut.cancelled():
                # 连接可能在 send() 期间断开：消费掉潜在异常，避免未检索告警
                fut.exception()

    async def _cleanup_connection(self, state: _ConnectionState) -> None:
        """连接断开清理：失败 pending、摘除出站路由、等本连接 in-flight 事件。"""
        state.closed = True
        for fut in list(state.pending.values()):
            if not fut.done():
                fut.set_exception(ConnectionError("WS 连接已断开"))
        state.pending.clear()
        self._connections.discard(state)
        if state.account_id and self._routes.get(state.account_id) is state:
            del self._routes[state.account_id]
        for task in list(state.event_tasks):
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=self._drain_timeout)
            except asyncio.TimeoutError:
                logger.warning("连接断开后 in-flight 事件投递超过 %ss，取消 %s", self._drain_timeout, state.describe())
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError, Exception:  # noqa: BLE001
                    pass
            except asyncio.CancelledError, Exception:  # noqa: BLE001
                pass
        state.event_tasks.clear()
        state.ws = None
        logger.info("反向 WS 连接清理完成 %s", state.describe())

    async def _close_server(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            try:
                server.close()
                await server.wait_closed()
            except Exception as exc:  # noqa: BLE001
                logger.debug("关闭 server 异常: %s", exc)

    @staticmethod
    def _query_of(ws: Any) -> Dict[str, List[str]]:
        """取握手 query（兼容新旧 websockets API：ws.request.path / ws.path）。"""
        path = ""
        request = getattr(ws, "request", None)
        if request is not None:
            path = getattr(request, "path", "") or ""
        if not path:
            path = getattr(ws, "path", "") or ""
        try:
            return parse_qs(urlparse(path).query)
        except ValueError:
            return {}

    @staticmethod
    def _action_error(account_id: str, action: str, error: str, message: str) -> dict:
        return {"ok": False, "error": error, "message": message, "action": action, "account_id": account_id}

    @staticmethod
    def _normalize_action_response(account_id: str, action: str, envelope: dict) -> dict:
        """归一化回执：兼容 OB 信封 {status,retcode,data,msg} 与传输层归一化 {ok,data,error}。"""
        if isinstance(envelope.get("ok"), bool):
            ok, data, error = envelope["ok"], envelope.get("data"), envelope.get("error")
            status, retcode = envelope.get("status"), envelope.get("retcode")
        else:
            status = envelope.get("status")
            retcode, data = envelope.get("retcode"), envelope.get("data")
            ok = status == "ok" and retcode in (None, 0)
            error = None if ok else (envelope.get("msg") or envelope.get("message"))
        return {
            "ok": ok,
            "async": envelope.get("async") is True or (status == "async" and retcode in (1, None)),
            "status": status,
            "retcode": retcode,
            "data": data,
            "error": error,
            "action": action,
            "account_id": account_id,
        }
