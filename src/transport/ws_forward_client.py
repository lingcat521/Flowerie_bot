"""NapCatForwardClient：正向 WebSocket 客户端（Flowerie 连接 NapCat 的 WS server）。

与 WebSocketServer（反向 = NapCat 连接 Flowerie）二选一，由 NAPCAT_WS_MODE 决定：
- reverse：src/transport/ws_server.py（原有行为）
- forward：本客户端（Flowerie 作为 client 连接 NAPCAT_WS_URL）

安全与健壮性（requirement 7.2）：
- 仅 ws:// / wss://（启动校验）；wss 由 websockets 自动 TLS
- 鉴权：NAPCAT_ACCESS_TOKEN 通过 Authorization 头 + URL access_token 参数（OneBot11 约定）；
  **任何日志不包含带 token 的 URL**
- 超时：连接超时 + 单条事件处理超时（复用 EVENT_PROCESS_TIMEOUT）
- 重连：逐档递增退避 5→10→20→40→60 封顶
- 心跳：websockets 内建 ping（30s interval / 20s timeout）
- 事件处理隔离：trace_id 独立 + 并发信号量 + 单条超时（一条慢消息不卡整群）
- shutdown：优雅断开 + 取消在途任务
"""
import asyncio
import json
import uuid
from collections import deque
from typing import Optional
from urllib.parse import urlencode, urlparse, urlunparse

import websockets

from src.utils.logging_setup import get_logger
from src.utils.metrics import registry
from src.utils.trace import trace_context

logger = get_logger(__name__)

_M_WS_EVENTS = registry.counter("ws_events_total", "WS/HTTP 收到的事件总数（按 post_type）", ["post_type"])
_M_RECONNECT = registry.counter("websocket_reconnect_total", "WebSocket 服务重连次数")

_RECONNECT_DELAYS = [5, 10, 20, 40, 60]

#: 事件队列上限（背压：读取循环只做轻量分发，事件由 worker 顺序处理）
_MAX_QUEUED_EVENTS = 32


def redact_ws_url(url: str) -> str:
    """去除 URL 查询串与 fragment（access_token 等敏感参数绝不进日志/UI）。"""
    try:
        parts = urlparse(url)
        return urlunparse((parts.scheme, parts.netloc, parts.path, "", "", ""))
    except ValueError:
        return "<invalid-url>"


class NapCatForwardClient:
    """正向 WS 客户端（NapCat 作为 server，Flowerie 作为 client）。"""

    def __init__(self, config, message_router, reconnect_delays=None):
        self.config = config
        self.message_router = message_router
        self._delays = list(reconnect_delays or _RECONNECT_DELAYS)
        self._reconnect_idx = 0
        self._running = True
        self._ws: Optional["websockets.WebSocketClientProtocol"] = None
        self._task: Optional[asyncio.Task] = None
        self._connect_timeout = 10.0
        self._drain_timeout = 15.0
        self._url = str(getattr(config, "NAPCAT_WS_URL", "") or "").strip()
        self._token = str(getattr(config, "NAPCAT_ACCESS_TOKEN", "") or "")
        # forward 鉴权通道（header/query，互斥——同一连接绝不双份凭据）
        self._auth_mode = str(getattr(config, "NAPCAT_WS_AUTH_MODE", "header") or "header").lower().strip()
        # action 请求-响应（SEND_VIA_WS）：echo -> Future，由读取循环内的 _dispatch_action_response 分发
        self._pending: dict[str, asyncio.Future] = {}

    # ---------- 生命周期 ----------
    async def run(self):
        """保持运行：连接 → 收消息 → 断开（自动重连退避）。"""
        self._task = asyncio.current_task()
        while self._running:
            if not self._url:
                logger.error("napcat_ws_url_missing: NAPCAT_WS_URL 未配置", extra={"event": "ws_error"})
                self._running = False
                break
            try:
                await self._connect_and_listen()
            except asyncio.CancelledError:
                logger.info("NapCat forward client cancelled")
                break
            except Exception as e:  # noqa: BLE001 - 连接失败/断开 → 退避重连
                logger.warning("napcat_ws_disconnected reason=%s", type(e).__name__,
                               extra={"event": "ws_disconnected"})
                self._mark_disconnected()
            if not self._running:
                break
            # 逐档退避（5→10→20→40→60 后保持 60s）：每次断开只睡当前档，之后轮转到下一档
            delay = self._delays[min(self._reconnect_idx, len(self._delays) - 1)]
            self._reconnect_idx += 1
            logger.warning("NapCat 正向 WS 将在 %ss 后重连（第 %s 次断开）", delay, self._reconnect_idx)
            _M_RECONNECT.inc()
            await asyncio.sleep(delay)
        await self._cleanup()

    # ---------- action 发送（SEND_VIA_WS：正向下行） ----------
    def ws_ready(self) -> bool:
        """连接是否可用于发送（供通道选择判断，避免断线期间静默丢消息）。"""
        return self._ws is not None

    async def send_action(self, action: str, params: dict,
                          timeout: float = 10.0) -> dict:
        """经 forward WS 发送 OneBot action（echo 匹配请求-响应）。

        forward 连接是双向的：发出的 action 带 echo，NapCat 在同一连接回响应，
        由读取循环内的 _dispatch_action_response 立即交回这里（事件处理在独立
        worker 中执行，不会阻塞 echo 读取）。
        未连接时抛 RuntimeError —— 通道层据此决定是否回退 HTTP。
        """
        ws = self._ws
        if ws is None:
            raise RuntimeError("forward WS 未连接")
        echo = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending[echo] = fut
        try:
            await ws.send(json.dumps(
                {"action": action, "params": params, "echo": echo},
                ensure_ascii=False))
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(echo, None)

    def _dispatch_action_response(self, data: dict) -> bool:
        """识别 action 响应（有 echo、无 post_type）并交回等待方。

        返回 True 表示这条帧已被 action 通道消费，不应再进事件处理。
        迟到的/无主的响应同样吞掉（否则会被当成未知事件噪音）。
        """
        echo = data.get("echo")
        if not echo or "post_type" in data:
            return False
        fut = self._pending.get(echo)
        if fut is not None and not fut.done():
            fut.set_result(data)
        return True
    async def shutdown(self) -> None:
        self._running = False
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await ws.close(code=1000, reason="shutdown")
            except Exception:  # noqa: BLE001
                pass
        if self._task is not None and self._task is not asyncio.current_task():
            try:
                await asyncio.wait_for(asyncio.shield(self._task), timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            except Exception:  # noqa: BLE001
                pass
        self._mark_disconnected()

    # ---------- 连接与消息循环 ----------
    async def _connect_and_listen(self) -> None:
        headers = None
        connect_url = self._url
        if self._token:
            # 鉴权通道（NAPCAT_WS_AUTH_MODE，互斥，绝不双份凭据）：
            # - header（默认）：Authorization: Bearer <token>（URL 不变，避免代理/访问日志泄漏）
            # - query：URL ?access_token=<token>（OneBot11/NapCat 约定；日志只记脱敏 URL）
            parsed = urlparse(self._url)
            if self._auth_mode == "query":
                # token 必须 URL 编码（防 & / # 等字符破坏查询串）
                connect_url = urlunparse((parsed.scheme, parsed.netloc, parsed.path, "",
                                          urlencode({"access_token": self._token}), parsed.fragment))
            else:
                headers = {"Authorization": f"Bearer {self._token}"}
        logger.info("napcat_ws_connecting url=%s", redact_ws_url(self._url),
                    extra={"event": "ws_connecting"})
        connect_kwargs = {
            "ping_interval": 30,
            "ping_timeout": 20,
            "max_size": 8 * 1024 * 1024,      # 单帧上限（防异常大包）
            "max_queue": 64,                   # 背压上限（防缓慢消费打爆内存）
            "open_timeout": self._connect_timeout,
            "close_timeout": 10,
        }
        if headers is not None:
            # websockets 14+ 用 additional_headers；12/13 用 extra_headers（兼容处理）
            try:
                connect_kwargs["additional_headers"] = headers
                ws = await websockets.connect(connect_url, **connect_kwargs)
            except TypeError:
                connect_kwargs.pop("additional_headers", None)
                connect_kwargs["extra_headers"] = headers
                ws = await websockets.connect(connect_url, **connect_kwargs)
        else:
            ws = await websockets.connect(connect_url, **connect_kwargs)
        events: deque = deque()
        worker: Optional[asyncio.Task] = None
        try:
            async with ws:
                self._ws = ws
                self.message_router.global_state.ws_connected = True
                logger.info("napcat_ws_connected url=%s", redact_ws_url(self._url),
                            extra={"event": "ws_connected"})
                async for message in ws:
                    if not self._running:
                        break
                    data = self._decode_frame(message)
                    if data is None:
                        continue
                    if not isinstance(data, dict):
                        logger.warning("forward WS non-object frame ignored")
                        continue
                    # action 响应优先：有 echo 无 post_type 的帧属于请求-响应通道，
                    # 必须在读取循环内立即分发；event 处理不能让读取循环自锁。
                    if self._dispatch_action_response(data):
                        continue
                    if len(events) >= _MAX_QUEUED_EVENTS:
                        logger.warning("forward WS event queue full, skipping event")
                        continue
                    events.append(data)
                    if worker is None or worker.done():
                        worker = asyncio.create_task(self._process_events(events))
        finally:
            # 正常 close / 对端重启都会走到这里：统一清连接标记并失败在途请求
            self._mark_disconnected()
            if worker is not None and not worker.done():
                try:
                    await asyncio.wait_for(worker, timeout=self._drain_timeout)
                except asyncio.TimeoutError:
                    logger.warning(
                        "in-flight forward WS event processing timed out during disconnect")
                    worker.cancel()
                    try:
                        await worker
                    except asyncio.CancelledError:
                        pass
                except Exception as e:  # noqa: BLE001 - 断开清理路径
                    logger.debug("forward WS worker cleanup error: %s", e)

    def _decode_frame(self, message):
        """帧解码：畸形 JSON / 编码错误记日志并返回 None（跳过该帧）。"""
        try:
            if isinstance(message, bytes):
                message = message.decode("utf-8")
            data = json.loads(message) if isinstance(message, str) else message
        except (UnicodeError, json.JSONDecodeError) as e:
            logger.error("forward WS frame decode error: %s", e)
            return None
        return data

    async def _process_message(self, message) -> None:
        """处理单条帧（保留的直接调用入口；读取循环走 decode + 队列 worker）。"""
        data = self._decode_frame(message)
        if not isinstance(data, dict):
            return
        if self._dispatch_action_response(data):
            return
        await self._process_event(data)

    async def _process_events(self, events: deque) -> None:
        while events:
            data = events.popleft()
            await self._process_event(data)

    async def _process_event(self, data: dict) -> None:
        try:
            with trace_context() as tid:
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
            logger.error("Event processing timeout (>=%ss), skipped: %s",
                         self.config.EVENT_PROCESS_TIMEOUT, str(data)[:100])
        except Exception as e:  # noqa: BLE001 - 单条事件异常不中断循环
            logger.exception("Event processing error: %s", e)

    def _mark_disconnected(self) -> None:
        if self._ws is not None:
            self._ws = None
        # 断线时让在途 action 立即失败（调用方决定回退 HTTP），而不是等超时
        pending, self._pending = self._pending, {}
        for fut in pending.values():
            if not fut.done():
                fut.set_exception(RuntimeError("forward WS 已断开"))
        if self.message_router is not None:
            self.message_router.global_state.ws_connected = False

    async def _cleanup(self) -> None:
        self._mark_disconnected()
        logger.info("NapCat forward client stopped", extra={"event": "ws_shutdown_finished"})
