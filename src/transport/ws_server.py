import asyncio
import json
from collections import deque
from typing import TYPE_CHECKING, Dict, Optional

if TYPE_CHECKING:  # 仅类型注解，避免 transport 反向依赖 core 业务
    from src.core.message_router import MessageRouter

import websockets

from src.config import Settings
from src.utils.logging_setup import get_logger
from src.utils.metrics import registry
from src.utils.trace import trace_context

logger = get_logger(__name__)

# Metrics
_M_WS_EVENTS = registry.counter("ws_events_total", "WS/HTTP 收到的事件总数（按 post_type）", ["post_type"])
_M_RECONNECT = registry.counter("websocket_reconnect_total", "WebSocket 服务重连次数")
_MAX_QUEUED_EVENTS = 32


class WebSocketServer:
    """NapCat 反向 WebSocket 服务。

    业务场景是单连接（花璃只对接一个 NapCat 实例），因此：
    - 已有连接时拒绝新连接（1008），避免 self.ws 被覆盖导致状态错乱
    - shutdown() 提供优雅停机：停重连、关连接、释放任务
    - 重连采用逐档递增退避（5→10→20→40→60 封顶，倍增接近指数）
    - 每条事件进入时建立独立 trace_id（contextvars），贯穿处理链路
    """

    def __init__(self, config: Settings, message_router: "MessageRouter"):
        self.config = config
        self.message_router = message_router
        self.ws: Optional[websockets.WebSocketServerProtocol] = None
        self._pending: Dict[str, asyncio.Future] = {}
        self._running = True
        self._draining = False  # shutdown 已开始：不再接收新事件
        self._drain_timeout = 15.0  # 等待 in-flight 事件处理的上限（秒）
        self._server_task: Optional[asyncio.Task] = None
        self._handler_task: Optional[asyncio.Task] = None  # 当前连接的处理任务（shutdown 时等待/取消）
        self._server: Optional[websockets.Server] = None


    async def send_action(self, action: str, params: dict, timeout: float = 8.0) -> dict:
        """经 OneBot WS 发送 API 调用（NapCat 反向 WS 支持 action/echo）。失败抛异常。"""
        if self.ws is None:
            raise ConnectionError("WS 未连接")
        import uuid
        echo = uuid.uuid4().hex
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[echo] = fut
        try:
            await self.ws.send(json.dumps({"action": action, "params": params, "echo": echo}))
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(echo, None)
            if fut.done() and not fut.cancelled():
                # The connection may fail while send() is still in progress.
                fut.exception()

    async def run(self):
        """启动 WebSocket 服务器（带自动重连与逐档递增退避）。"""
        while self._running:
            try:
                logger.info("Starting WebSocket server on %s:%s", self.config.WS_HOST, self.config.WS_PORT)
                self._server = await websockets.serve(
                    self._handler,
                    self.config.WS_HOST,
                    self.config.WS_PORT,
                    ping_interval=30,
                    ping_timeout=20,
                    close_timeout=10,
                )
                logger.info("WebSocket server started, waiting for connections...")
                self._server_task = asyncio.current_task()
                # 保持运行：被 shutdown() 置 _running=False 或任务被取消时退出
                while self._running:
                    await asyncio.sleep(1)
            except asyncio.CancelledError:
                self._draining = True
                logger.info("WebSocket server task cancelled")
                break
            except Exception as e:
                logger.exception("WebSocket server error: %s", e)
                await self._close_server()
                # 逐档递增退避（倍增封顶，接近指数退避）：5→10→20→40→60 秒
                for delay in [5, 10, 20, 40, 60]:
                    if not self._running:
                        break
                    logger.warning("WebSocket 服务异常，%ss 后重连（第 %s 档）", delay, [5, 10, 20, 40, 60].index(delay) + 1)
                    _M_RECONNECT.inc()
                    await asyncio.sleep(delay)
                    if not self._running:
                        break
        await self._close_server()

    async def shutdown(self) -> None:
        """优雅停机：停止接收新事件（draining）→ 关闭连接 → 等待/取消 in-flight 处理 → 释放服务。"""
        self._running = False
        self._draining = True
        if self.ws is not None:
            try:
                await self.ws.close(code=1000, reason="shutdown")
                await self.ws.wait_closed()
            except Exception as e:
                logger.debug("关闭连接异常: %s", e)
            self.ws = None
            self.message_router.global_state.ws_connected = False
        # 等待进行中的事件处理（如 AI 请求）完成；超过上限则取消（shutdown 优先级更高）
        handler_task = self._handler_task
        if handler_task is not None and handler_task is not asyncio.current_task():
            try:
                await asyncio.wait_for(asyncio.shield(handler_task), timeout=self._drain_timeout)
                logger.debug("in-flight 事件处理已结束")
            except asyncio.TimeoutError:
                logger.warning("in-flight 事件处理超过 %ss，取消", self._drain_timeout)
                handler_task.cancel()
                try:
                    await handler_task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001 - 关闭路径
                    pass
            self._handler_task = None
        if self._server_task is not None and self._server_task is not asyncio.current_task():
            self._server_task.cancel()
            try:
                await self._server_task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.debug("关闭 server 任务异常: %s", e)
        await self._close_server()
        logger.info("WebSocket server 已优雅关闭", extra={"event": "ws_shutdown_finished"})

    async def _close_server(self) -> None:
        if self._server is not None:
            try:
                self._server.close()
                await self._server.wait_closed()
            except Exception as e:
                logger.debug("关闭 server 异常: %s", e)
            self._server = None

    async def _handler(self, ws: websockets.WebSocketServerProtocol):
        # 可选鉴权（WS_TOKEN）：配置后，NapCat 握手需携带
        # Authorization: Bearer <token> 头，或 URL 带 ?access_token=<token>
        # （OneBot11 规范约定；默认空=不鉴权，保持向后兼容）
        token = getattr(self.config, "WS_TOKEN", "") or ""
        if token:
            auth_ok = False
            try:
                request = getattr(ws, "request", None)
                if request is not None:
                    auth_header = request.headers.get("Authorization", "")
                    auth_ok = auth_header == f"Bearer {token}"
            except Exception:
                auth_ok = False
            if not auth_ok:
                try:
                    from urllib.parse import parse_qs, urlparse
                    # websockets 14+/17 的 handler 收到 ServerConnection：路径在
                    # ws.request.path；旧版本/假对象才回退 ws.path。
                    request = getattr(ws, "request", None)
                    path = (getattr(request, "path", "") or "") if request is not None else ""
                    if not path:
                        path = getattr(ws, "path", "") or ""
                    query = parse_qs(urlparse(path).query)
                    auth_ok = (query.get("access_token") or [""])[0] == token
                except Exception:
                    auth_ok = False
            if not auth_ok:
                logger.warning("WS 鉴权失败，拒绝连接")
                try:
                    await ws.close(code=1008, reason="unauthorized")
                except Exception:
                    pass
                return

        # 单连接守卫：已有连接时拒绝新的 NapCat 连接，防止 self.ws 被覆盖
        if self._draining or self.ws is not None:
            logger.warning("仅允许单连接，拒绝新的 NapCat 连接")
            try:
                await ws.close(code=1008, reason="仅允许单连接")
            except Exception:
                pass
            return
        logger.info("OneBot WebSocket connected")
        self.ws = ws
        self.message_router.global_state.ws_connected = True
        self._handler_task = asyncio.current_task()
        events = deque()
        worker = None
        try:
            async for message in ws:
                logger.debug("WS raw: %s", message[:200])
                try:
                    if isinstance(message, bytes):
                        message = message.decode('utf-8')
                    if isinstance(message, str):
                        data = json.loads(message)
                    else:
                        data = message
                    # API 响应（echo 匹配）：解掉等待中的 send_action 请求
                    if not isinstance(data, dict):
                        continue
                    if data.get("echo"):
                        fut = self._pending.get(str(data["echo"]))
                        if fut is not None and not fut.done():
                            fut.set_result(data)
                        continue
                    if self._draining:
                        continue
                    if len(events) >= _MAX_QUEUED_EVENTS:
                        logger.warning("WS event queue full, skipping event")
                        continue
                    # Keep processing events in arrival order while the reader handles action echoes.
                    events.append(data)
                    if worker is None or worker.done():
                        worker = asyncio.create_task(self._process_events(events))
                except (UnicodeError, json.JSONDecodeError) as e:
                    logger.error("WS frame decode error: %s", e)
        except websockets.ConnectionClosed:
            logger.warning("OneBot WebSocket disconnected")
        finally:
            self.message_router.global_state.ws_connected = False
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(ConnectionError("WS 已断开"))
            try:
                if worker is not None:
                    await asyncio.wait_for(worker, timeout=self._drain_timeout)
            except asyncio.TimeoutError:
                logger.warning("in-flight WS event processing timed out during disconnect")
            finally:
                if self.ws is ws:
                    self.ws = None
                if self._handler_task is asyncio.current_task():
                    self._handler_task = None

    async def _process_events(self, events: deque) -> None:
        while events and not self._draining:
            data = events.popleft()
            with trace_context() as tid:
                try:
                    logger.info(
                        "ws_event post_type=%s type=%s",
                        data.get("post_type"), data.get("message_type") or data.get("notice_type") or "-",
                        extra={"event": "ws_event_received"},
                    )
                    _M_WS_EVENTS.inc({"post_type": str(data.get("post_type", "unknown"))})
                    async with self.message_router.process_semaphore:
                        await asyncio.wait_for(
                            self.message_router.process_event(data),
                            timeout=self.config.EVENT_PROCESS_TIMEOUT,
                        )
                    logger.debug("ws_event processed trace=%s", tid)
                except asyncio.TimeoutError:
                    logger.error("Event processing timeout (>=%ss), skipped", self.config.EVENT_PROCESS_TIMEOUT)
                except Exception as e:
                    logger.exception("Event processing error: %s", e)
