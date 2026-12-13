"""统一账号连接管理器（design.md §4「通用 OneBot 接入 / 统一连接管理」，阶段一）。

职责
----
一个账号的一条协议通道由 :class:`UniversalConnection` 持有，上层（账号作用域运行时）
只通过 :class:`UniversalConnectionManager` 与之交互：

- ``forward_ws``：Flowerie 主动连出（复用 ``transports.WebSocketTransport``，
  真实 I/O 用 ``websockets_connector()``，测试注入假 connector）。
- ``http_webhook``：事件由外部 HTTP 处理器经 ``ingest_event()`` 喂入，
  动作经 ``transports.HTTPTransport``（poster 注入）出站。

复用而非重发明
--------------
传输语义（echo 配对 request()、退避 ReconnectPolicy、错误可观测、幂等断开）
全部来自 ``src/transport/transports.py``；本模块只在其上叠加**账号级**语义：
状态机（offline/connecting/online/degraded）、按账号分发事件、按账号路由动作、
单账号异常隔离（回调异常 / 重连耗尽 / 管理器操作失败都不抛给调用方）。

凭据
----
连接参数只接受**引用 id**（``auth_ref`` -> 凭据库 ref_id，见 design.md §3），
明文 token 一律拒绝（构造期校验）。``secret_resolver`` 由组合根注入，
本模块不落盘、不在日志里输出任何 secret。

已知缺口（诚实登记，不假装可用）
--------------------------------
- ``reverse_ws`` 多连接复用服务端**本阶段不做**：design.md §4 明确要求 reverse_ws
  与现有 ``ws_server`` 一起在阶段二改造；design.md §8 验收项 2 亦将 reverse_ws
  标为「阶段二交付」。因此 ``transport_kind`` 不接受 ``reverse_ws``；本模块不为
  反向 WS 提供任何可用路径，需要它请等阶段二。
- ``transports.WebSocketTransport`` 只能通过 ``access_token`` 产生**单一**鉴权头，
  任意静态 headers 只能在 connector 层合并（见 ``_wrap_connector``）；
  ``HTTPTransport`` 同理（见 ``_wrap_poster``）。
- ``HTTPTransport.request(action, ...)`` 会把 action 拼进 URL 路径
  （``base_url/<action>``），http_webhook 的动作出站路径沿用该行为。
"""
import asyncio
import json
import time
from typing import Any, Callable, Dict, Optional
from urllib.parse import urlsplit, urlunsplit

from src.transport.transports import (
    HTTPTransport,
    ReconnectPolicy,
    WebSocketTransport,
    aiohttp_poster,
    websockets_connector,
)
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)

#: 支持的传输种类（reverse_ws 见模块 docstring：阶段二缺口）。
TRANSPORT_KINDS = ("forward_ws", "http_webhook")

#: 支持的协议族（动词语义由 adapters 层负责，这里只做路由与透传）。
PROTOCOLS = ("onebot11", "onebot12", "milky")

#: 连接状态机：offline -> connecting -> online；异常退避耗尽 -> degraded。
STATES = ("offline", "connecting", "online", "degraded")

#: params 里这些键被拒绝：明文凭据只能走凭据引用（design.md §3）。
_FORBIDDEN_PARAM_KEYS = ("access_token", "token", "secret", "password", "api_key")

EventCallback = Callable[[str, Dict[str, Any]], Any]
StateCallback = Callable[[str, str, str], Any]
SecretResolver = Callable[[str], Optional[str]]


def _redact_url(url: str) -> str:
    """去掉 URL 查询串与 fragment（access_token 等敏感参数绝不进日志/UI）。"""
    try:
        parts = urlsplit(str(url or ""))
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except ValueError:
        return "<invalid-url>"


class UniversalConnection:
    """一个账号的一条出向/入向协议通道。

    生命周期：``run()`` 是常驻协程（连出 + 读取循环 + 自动重连），
    ``stop()`` 幂等关闭。所有外部回调（on_event / on_state）的异常都被吞掉并记日志，
    绝不拖停本连接的运行循环，更不拖停管理器里的其他账号。

    :param account_id: 账号本地 ID（不透明字符串）。
    :param transport_kind: "forward_ws" | "http_webhook"。
    :param protocol: "onebot11" | "onebot12" | "milky"。
    :param params: 连接参数。接受 ``url``（必填）、``headers``（静态非鉴权头）、
        ``auth_ref``（凭据引用 id）。**明文 token 一律 ValueError**。
    :param on_event: ``async (account_id, frame) -> None``（同步亦可）；
        只接收**非 echo**的事件帧——带 echo 的帧属于请求-响应通道。
    :param on_state: ``(account_id, new_state, old_state)``（同步亦可，可为 None）。
    :param connector: forward_ws 的 WS 连接原语（测试注入）；默认 ``websockets_connector()``。
    :param poster: http_webhook 的 HTTP 出站原语（测试注入）；默认 ``aiohttp_poster()``。
    :param secret_resolver: ``auth_ref -> token`` 解析器（组合根注入凭据库）。
    """

    def __init__(
        self,
        account_id: str,
        transport_kind: str,
        protocol: str,
        params: Dict[str, Any],
        on_event: EventCallback,
        *,
        on_state: Optional[StateCallback] = None,
        connector: Optional[Callable[..., Any]] = None,
        poster: Optional[Callable[..., Any]] = None,
        reconnect_policy: Optional[ReconnectPolicy] = None,
        secret_resolver: Optional[SecretResolver] = None,
        request_timeout: float = 10.0,
        degraded_retry_delay: float = 30.0,
    ) -> None:
        if not account_id or not isinstance(account_id, str):
            raise ValueError("account_id 必须是非空字符串")
        if transport_kind not in TRANSPORT_KINDS:
            raise ValueError("transport_kind 必须是 %s 之一（reverse_ws 是阶段二缺口）" % (TRANSPORT_KINDS,))
        if protocol not in PROTOCOLS:
            raise ValueError("protocol 必须是 %s 之一" % (PROTOCOLS,))
        if not callable(on_event):
            raise ValueError("on_event 必须是可调用对象")
        if not isinstance(params, dict):
            raise ValueError("params 必须是 dict")

        bad = [k for k in params if k in _FORBIDDEN_PARAM_KEYS]
        if bad:
            raise ValueError("params 拒绝明文凭据键 %s：请改用 auth_ref（凭据引用 id，design.md §3）" % (bad,))
        headers = params.get("headers") or {}
        if not isinstance(headers, dict):
            raise ValueError("params.headers 必须是 dict")
        if any(str(k).lower() == "authorization" for k in headers):
            # headers 里的 Authorization 等价于明文 token，同样拒绝
            raise ValueError("headers 不允许放 Authorization：请改用 auth_ref")
        url = str(params.get("url") or "")
        if not url:
            raise ValueError("params.url 必填")
        scheme = urlsplit(url).scheme.lower()
        if transport_kind == "forward_ws" and scheme not in ("ws", "wss"):
            raise ValueError("forward_ws 的 url 必须是 ws:// 或 wss://")
        if transport_kind == "http_webhook" and scheme not in ("http", "https"):
            raise ValueError("http_webhook 的 url 必须是 http:// 或 https://")
        auth_ref = params.get("auth_ref")
        if auth_ref is not None and (not isinstance(auth_ref, str) or not auth_ref):
            raise ValueError("auth_ref 必须是非空引用 id 字符串")

        self.account_id = account_id
        self.transport_kind = transport_kind
        self.protocol = protocol
        self.self_identity: Dict[str, Any] = {}
        self._url = url
        self._headers = dict(headers)
        self._auth_ref = auth_ref or None
        self._on_event = on_event
        self._on_state = on_state
        self._connector = connector
        self._poster = poster
        self._secret_resolver = secret_resolver
        self._reconnect_policy = reconnect_policy or ReconnectPolicy()
        self._request_timeout = float(request_timeout)
        self._degraded_retry_delay = float(degraded_retry_delay)

        self._state = "offline"
        self._stopped = False
        self._running = False
        self._run_task: Optional[asyncio.Task] = None
        self._transport: Optional[Any] = None
        self._http_obj: Optional[HTTPTransport] = None
        self._owned_poster = None
        self._dead = asyncio.Event()      # 传输层 I/O 失败信号（读取循环据此退出）
        self._stop_event = asyncio.Event()
        #: 可观测：自最近一次 online 以来的连续连接失败次数
        self.connect_failures = 0

    # ---------- 属性 ----------
    @property
    def state(self) -> str:
        return self._state

    def status_dict(self) -> Dict[str, Any]:
        return {
            "account_id": self.account_id,
            "transport_kind": self.transport_kind,
            "protocol": self.protocol,
            "state": self._state,
            "url": _redact_url(self._url),
            "connect_failures": self.connect_failures,
            "self_identity": dict(self.self_identity),
        }

    # ---------- 生命周期 ----------
    async def run(self) -> None:
        """常驻协程：连出/读取/自动重连，直到 stop()。自身不向调用方抛异常。"""
        if self._running:
            logger.warning("connection run 重复启动 account=%s，已忽略", self.account_id)
            return
        self._running = True
        self._stopped = False
        self._stop_event.clear()
        self._run_task = asyncio.current_task()
        try:
            if self.transport_kind == "forward_ws":
                await self._run_forward_ws()
            else:
                await self._run_http_webhook()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 管理器要求单连接异常不外泄
            logger.exception("connection run 意外退出 account=%s err=%s", self.account_id, exc)
            self._set_state("degraded")
        finally:
            self._stopped = True
            await self._shutdown_transport()
            self._running = False
            self._set_state("offline")

    async def stop(self) -> None:
        """幂等关闭：已停止再调无副作用。"""
        self._stopped = True
        self._stop_event.set()
        self._dead.set()
        await self._shutdown_transport()
        self._set_state("offline")
        task = self._run_task
        if task is not None and task is not asyncio.current_task() and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):  # noqa: BLE001
                task.cancel()

    async def wait_state(self, state: str, timeout: float = 10.0) -> bool:
        """等待进入某个状态（测试/运维用），超时返回 False。"""
        deadline = time.monotonic() + timeout
        while self._state != state:
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.01)
        return True

    # ---------- 事件入站 / 动作出站 ----------
    async def ingest_event(self, payload: Any) -> bool:
        """http_webhook 专用：外部 HTTP 处理器把上报负载喂进来。

        基本校验（非 JSON / 非 dict 一律忽略并记日志，不抛异常），
        提取 OB12 的 ``self`` 身份，然后转交 on_event。返回是否被接受。
        """
        if self.transport_kind != "http_webhook":
            logger.warning("ingest_event 仅适用于 http_webhook account=%s，已忽略", self.account_id)
            return False
        frame = self._parse_payload(payload)
        if frame is None or not isinstance(frame, dict):
            logger.warning("ingest_event 非法负载 account=%s，已忽略", self.account_id)
            return False
        self_identity = frame.get("self")
        if isinstance(self_identity, dict):
            self.self_identity = dict(self_identity)
        await self._deliver_event(frame)
        return True

    async def request(self, action: str, params: Optional[Dict[str, Any]] = None,
                      timeout: Optional[float] = None) -> Dict[str, Any]:
        """发送动作并等待响应；**永不抛异常**，失败返回结构化错误。"""
        if self.transport_kind == "forward_ws":
            transport = self._transport
            if transport is None:
                return {"ok": False, "error": "not connected (state=%s)" % self._state}
            try:
                return await transport.request(action, params, timeout)
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": "request: %s: %s" % (type(exc).__name__, exc)}
        if self._stopped:
            return {"ok": False, "error": "connection stopped"}
        try:
            return await self._http_transport().request(action, params, timeout)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": "request: %s: %s" % (type(exc).__name__, exc)}

    # ---------- forward_ws 内部 ----------
    async def _run_forward_ws(self) -> None:
        policy = self._reconnect_policy
        attempts = 0
        while not self._stopped:
            if attempts > 0:
                if attempts >= max(1, policy.attempts):
                    # 重连/退避已耗尽：置 degraded，但不抛异常、不放弃恢复
                    self._set_state("degraded")
                    await self._sleep(self._degraded_retry_delay)
                    attempts = 0
                    continue
                await self._sleep(policy.delay_for(attempts))
            if self._stopped:
                break
            self._set_state("connecting")
            self._dead.clear()
            transport = self._transport = self._build_ws_transport()
            if await transport.connect():
                if self._stopped or self._transport is not transport:
                    await transport.disconnect()
                    return
                attempts = 0
                self.connect_failures = 0
                self._set_state("online")
                await self._read_until_dead()
                # Release the old reader, writer and outstanding requests before replacing the transport.
                await self._shutdown_transport()
                if self._stopped:
                    return
                # 连接掉线：计一次失败，下一轮走退避再重连
                attempts = 1
                self.connect_failures += 1
                continue
            attempts += 1
            self.connect_failures += 1

    async def _read_until_dead(self) -> None:
        """读取循环：把**非 echo**帧交给 on_event；传输层 I/O 失败即退出。"""
        transport = self._transport
        while not self._stopped and not self._dead.is_set():
            try:
                frame = await transport.receive(timeout=0.5)
            except asyncio.TimeoutError:
                frame = None
            except Exception as exc:  # noqa: BLE001 - 契约外的抛错一律当作掉线
                logger.warning("connection read error account=%s err=%s", self.account_id, exc)
                self._dead.set()
                break
            if frame is None:
                continue
            if frame.get("echo") is not None:
                # 带 echo 的帧属于请求-响应通道（含无主迟到响应），不进事件回调
                continue
            await self._deliver_event(frame)

    def _build_ws_transport(self) -> WebSocketTransport:
        return WebSocketTransport(
            url=self._url,
            connector=self._wrap_connector(),
            access_token=self._resolve_token(),
            reconnect_policy=self._reconnect_policy,
            request_timeout=self._request_timeout,
            on_error=self._on_transport_error,
        )

    def _wrap_connector(self) -> Callable[..., Any]:
        """WebSocketTransport 只能用 access_token 产生单一鉴权头；
        静态 headers 在 connector 层合并（transports.py 复用限制，见模块 docstring）。"""
        base = self._connector or websockets_connector()
        if not self._headers:
            return base

        async def _connect(url: str, headers: Optional[Dict[str, str]] = None) -> Any:
            merged = dict(headers or {})
            merged.update(self._headers)
            return await base(url, merged)

        return _connect

    def _on_transport_error(self, message: str) -> None:
        logger.warning("connection transport_error account=%s err=%s", self.account_id, message)
        self._dead.set()

    # ---------- http_webhook 内部 ----------
    async def _run_http_webhook(self) -> None:
        self._set_state("connecting")
        if await self._http_transport().connect():
            self._set_state("online")
            # HTTP 没有服务端推送通道：事件由外部处理器 ingest_event() 喂入，
            # 这里只保持常驻直到 stop()。
            await self._stop_event.wait()
        else:
            self._set_state("degraded")
            await self._stop_event.wait()

    def _http_transport(self) -> HTTPTransport:
        if self._http_obj is None:
            poster = self._wrap_poster()
            self._http_obj = HTTPTransport(
                base_url=self._url,
                poster=poster,
                access_token=self._resolve_token(),
                timeout=self._request_timeout,
            )
        return self._http_obj

    def _wrap_poster(self) -> Callable[..., Any]:
        base = self._poster
        if base is None:
            base = self._owned_poster = aiohttp_poster()

        async def _poster(url: str, json: Optional[Dict[str, Any]] = None,
                          headers: Optional[Dict[str, str]] = None,
                          timeout: float = 10.0) -> Any:
            # A delayed retry from an old connection must not re-open its closed session.
            if self._stopped or (self._poster is None and self._owned_poster is not base):
                raise ConnectionError("HTTP connection closed")
            merged = dict(headers or {})
            merged.update(self._headers)
            return await base(url, json=json, headers=merged, timeout=timeout)

        return _poster

    @staticmethod
    def _parse_payload(payload: Any) -> Any:
        if isinstance(payload, (str, bytes, bytearray)):
            try:
                return json.loads(payload)
            except (ValueError, TypeError):
                return None
        return payload

    # ---------- 共用内部 ----------
    async def _deliver_event(self, frame: Dict[str, Any]) -> None:
        try:
            result = self._on_event(self.account_id, frame)
            if asyncio.iscoroutine(result):
                await result
        except Exception as exc:  # noqa: BLE001 - 回调异常不能拖停连接
            logger.warning("on_event 回调失败 account=%s err=%s", self.account_id, exc)

    def _set_state(self, new_state: str) -> None:
        old = self._state
        if old == new_state:
            return
        self._state = new_state
        logger.info("connection_state account=%s %s -> %s", self.account_id, old, new_state)
        self._notify_state(new_state, old)

    def _notify_state(self, new_state: str, old_state: str) -> None:
        callback = self._on_state
        if callback is None:
            return
        try:
            result = callback(self.account_id, new_state, old_state)
            if asyncio.iscoroutine(result):
                asyncio.ensure_future(self._guard_async_state(result))
        except Exception as exc:  # noqa: BLE001
            logger.warning("on_state 回调失败 account=%s err=%s", self.account_id, exc)

    async def _guard_async_state(self, coro: Any) -> None:
        try:
            await coro
        except Exception as exc:  # noqa: BLE001
            logger.warning("on_state 异步回调失败 account=%s err=%s", self.account_id, exc)

    async def _sleep(self, delay: float) -> None:
        """可被 stop() 打断的睡眠。"""
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=max(0.0, delay))
        except asyncio.TimeoutError:
            pass

    def _resolve_token(self) -> str:
        ref = self._auth_ref
        if not ref:
            return ""
        if self._secret_resolver is None:
            logger.warning("auth_ref=%s 但未注入 secret_resolver，连接将不带鉴权 account=%s", ref, self.account_id)
            return ""
        try:
            token = self._secret_resolver(ref)
        except Exception as exc:  # noqa: BLE001
            logger.warning("secret_resolver 失败 ref=%s account=%s err=%s", ref, self.account_id, exc)
            return ""
        if not token:
            logger.warning("凭据引用 %s 未解析到值 account=%s", ref, self.account_id)
        return str(token or "")

    async def _shutdown_transport(self) -> None:
        http, self._http_obj = self._http_obj, None
        owned, self._owned_poster = self._owned_poster, None
        if http is not None:
            await http.disconnect()
        if owned is not None:
            await owned.aclose()
        transport, self._transport = self._transport, None
        if transport is None:
            return
        try:
            await transport.disconnect()
        except Exception as exc:  # noqa: BLE001
            logger.warning("connection disconnect 失败 account=%s err=%s", self.account_id, exc)


class UniversalConnectionManager:
    """按账号注册/路由/隔离 UniversalConnection。

    隔离语义：一个账号的连接异常（掉线、重连耗尽、回调抛错、停止失败）
    不得影响其他账号——所有跨连接操作都逐个 try/except，dispatch_action
    对未注册/离线账号返回结构化错误 ``{"ok": False, "error": ...}``，从不抛异常。
    """

    def __init__(self) -> None:
        self._conns: Dict[str, UniversalConnection] = {}
        self._tasks: Dict[str, asyncio.Task] = {}

    # ---------- 注册 / 注销 ----------
    async def register(self, connection: UniversalConnection) -> None:
        """注册一个连接（account_id 重复时先停止旧连接）。不自动启动。"""
        existing = self._conns.get(connection.account_id)
        if existing is not None and existing is not connection:
            logger.warning("account=%s 已有连接，register 将替换旧连接", connection.account_id)
            await self._safe_stop(existing)
        self._conns[connection.account_id] = connection

    async def unregister(self, account_id: str) -> None:
        """停止并移除一个账号的连接；未知 account_id 是无操作。"""
        connection = self._conns.pop(account_id, None)
        task = self._tasks.pop(account_id, None)
        if connection is not None:
            await self._safe_stop(connection)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    # ---------- 批量生命周期 ----------
    async def start_all(self) -> None:
        """启动所有已注册连接；单个连接启动失败不阻塞其他。"""
        for connection in list(self._conns.values()):
            task = self._tasks.get(connection.account_id)
            if task is not None and not task.done():
                continue
            self._tasks[connection.account_id] = asyncio.ensure_future(self._run_guarded(connection))

    async def stop_all(self) -> None:
        """优雅关闭所有连接；单个连接关闭失败不阻塞其他。"""
        for connection in list(self._conns.values()):
            await self._safe_stop(connection)
        tasks = list(self._tasks.values())
        self._tasks.clear()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_guarded(self, connection: UniversalConnection) -> None:
        try:
            await connection.run()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 隔离：单连接异常不拖停管理器
            logger.exception("connection run 失败 account=%s err=%s", connection.account_id, exc)

    async def _safe_stop(self, connection: UniversalConnection) -> None:
        try:
            await connection.stop()
        except Exception as exc:  # noqa: BLE001
            logger.warning("connection stop 失败 account=%s err=%s", connection.account_id, exc)

    # ---------- 动作路由 ----------
    async def dispatch_action(self, account_id: str, action: str,
                              params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """把动作路由到该账号的连接；未注册/离线返回结构化错误，**不抛异常**。"""
        connection = self._conns.get(account_id)
        if connection is None:
            return {"ok": False, "error": "account not registered", "account_id": account_id}
        if connection.state != "online":
            return {
                "ok": False,
                "error": "connection not online (state=%s)" % connection.state,
                "account_id": account_id,
            }
        try:
            return await connection.request(action, params)
        except Exception as exc:  # noqa: BLE001 - 路由层兜底：任何异常都转成结构化错误
            return {"ok": False, "error": "dispatch: %s: %s" % (type(exc).__name__, exc),
                    "account_id": account_id}

    # ---------- 状态查询 ----------
    def status(self, account_id: str) -> Optional[Dict[str, Any]]:
        connection = self._conns.get(account_id)
        return connection.status_dict() if connection is not None else None

    def list_online(self) -> list:
        return [c.account_id for c in self._conns.values() if c.state == "online"]

    def list_registered(self) -> list:
        return [c.account_id for c in self._conns.values()]
