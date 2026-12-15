"""Webhook 事件接收端（3.0 组合根补件）。

``UniversalConnection(transport_kind="http_webhook")`` 的事件入站契约是
``ingest_event()``——外部 HTTP 网关把 OB 事件 POST 到本宿主的 HTTP 端点，
本模块负责：

1. 监听 ``FLOWERIE_WEBHOOK_PORT``（默认 0=自动分配；``WS_HOST`` 复用为
   绑定地址，与既有反向 WS 监听一致），提供 ``POST /<connection_token>/``
   或 ``POST /`` 两种路由；
2. 按**连接参数 http_event_url 的 path 前缀**或**事件里的 OB12 self / OB11
   self_id** 匹配账号 → 该账号连接的 ``ingest_event()``；
3. 未匹配到账号、非 JSON、非事件负载一律返回结构化错误（400），**不抛异常**；
4. 单账号处理异常隔离，不影响其他账号与主进程（与 ws_server 同口径）。

与既有传输的关系（design.md §4）：
- 动作出站仍走 ``UniversalConnection.request()``（HTTPTransport POST 到
  网关的 http_action_url）——本模块**只管入站**，不碰动作。
- 反向 WS 账号仍由 ``ws_server`` 兼容路径处理，本模块只服务
  ``transport_kind="http_webhook"`` 的已装配连接。

**已知边界**：
- OB11 事件无平台字段：路由优先按 URL path（连接专用 path），其次按
  ``self_id`` 在已装配连接里查 self_identity（同平台多账号时按 URL
  path 才能精确区分，URL path 即 §3「token 绑定」的 webhook 版）。
- 本模块不读写凭据，不做鉴权决策；token 校验由装配时注入的
  ``token_resolver`` 完成（webhook 的 POST path 里带连接 token，
  校验失败返 401）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
import time
from typing import Any, Callable, Dict, Optional

from src.transport.universal_connections import UniversalConnectionManager

logger = logging.getLogger(__name__)

# 路由用的 OB12/OB11 身份键
_SELF_KEYS = ("self",)
_SELF_ID_KEYS = ("self_id",)

# HTTP 响应语义（与 reference_gateway HTTP 端点对齐：JSON 体 + 状态码）
_OK_BODY = json.dumps({"ok": True}).encode("utf-8")
_DUPLICATE_BODY = json.dumps({"ok": True, "duplicate": True}).encode("utf-8")
_MAX_BODY_BYTES = 1024 * 1024       # 单请求体上限（1 MiB）
_MAX_HEADER_BYTES = 64 * 1024       # 头部总字节上限
_MAX_HEADER_LINES = 100             # 头部行数上限

# 重放保护：同账号同事件 ID（或无 ID 负载的规范化摘要）在时间窗内只投递一次
_REPLAY_WINDOW_SECONDS = 300.0
_REPLAY_MAX_ENTRIES = 4096
_EVENT_ID_KEYS = ("id", "event_id", "message_id")


def _event_replay_key(account_id: str, payload: Dict[str, Any]) -> str:
    """重放键：优先事件 ID（OB12 id / event_id，OB11 message_id），否则整包规范化摘要。"""
    kind = str(payload.get("post_type") or payload.get("type") or "")
    for key in _EVENT_ID_KEYS:
        value = payload.get(key)
        if value is not None and str(value).strip() != "":
            return "%s|%s|%s:%s" % (account_id, kind, key, value)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=False, default=str)
    digest = hashlib.sha256(canonical.encode("utf-8", "replace")).hexdigest()
    return "%s|raw|%s" % (account_id, digest)


class _HeaderLimitError(Exception):
    """请求头超过字节/行数上限（431）。"""


class WebhookIngressServer:
    """HTTP 事件接收端：把外部上报的 OB 事件按账号喂给 ingest_event()。

    :param manager: 已装配连接的 ``UniversalConnectionManager``。
    :param token_resolver: ``connection_token -> account_id``（装配时把
        连接 token 与账号绑定；webhook path 用）。None 时只按事件身分路由。
    :param host: 绑定地址（默认 127.0.0.1，与既有 WS 监听同口径）。
    :param port: 端口；0 = 自动分配（``actual_port`` 可读）。
    :param routes_by_path: ``url path 前缀 -> account_id``（连接参数
        ``http_event_url`` 里声明的 path，装配时注入；优先级最高）。
    """

    def __init__(
        self,
        manager: UniversalConnectionManager,
        *,
        token_resolver: Optional[Callable[[str], Optional[str]]] = None,
        routes_by_path: Optional[Dict[str, str]] = None,
        host: str = "127.0.0.1",
        port: int = 0,
        request_timeout: float = 10.0,
        required_token: str = "",
        replay_window: float = _REPLAY_WINDOW_SECONDS,
    ) -> None:
        self._manager = manager
        self._token_resolver = token_resolver
        self._required_token = str(required_token or "")
        self._routes_by_path: Dict[str, str] = {}
        for raw_prefix, raw_account in (routes_by_path or {}).items():
            prefix = str(raw_prefix or "").strip().lstrip("/")
            account_id = str(raw_account or "")
            if not prefix or not account_id:
                logger.warning("webhook_ingress_invalid_route prefix=%r account=%r",
                               raw_prefix, raw_account)
                continue
            existing = self._routes_by_path.get(prefix)
            if existing is not None and existing != account_id:
                logger.warning(
                    "webhook_ingress_duplicate_path prefix=%s kept=%s ignored=%s",
                    prefix, existing, account_id)
                continue
            self._routes_by_path[prefix] = account_id
        self._host = str(host or "127.0.0.1")
        self._port = int(port or 0)
        self._request_timeout = float(request_timeout)
        self._replay_window = max(0.0, float(replay_window))
        self._replay_cache: Dict[str, float] = {}
        self._server: Optional[asyncio.base_events.Server] = None
        self._serve_task: Optional[asyncio.Task] = None
        self._stop_event: asyncio.Event = asyncio.Event()
        self.requests: int = 0
        self.accepted: int = 0
        self.rejected: int = 0
        self.duplicates: int = 0
        self.conflicts: int = 0
        self._start_lock = asyncio.Lock()

    @property
    def actual_port(self) -> Optional[int]:
        """实际监听端口（port=0 自动分配后可读；未启动 None）。"""
        if self._server is None:
            return None
        try:
            sockets = self._server.sockets or []
            if not sockets:
                return None
            return sockets[0].getsockname()[1]
        except Exception:  # noqa: BLE001 - 可观测性兜底
            return None

    async def start(self) -> None:
        """启动 HTTP 监听（幂等：重复调用忽略）。"""
        async with self._start_lock:
            if self._server is not None:
                return
            self._stop_event.clear()
            self._server = await asyncio.start_server(
                self._handle, self._host, self._port)
            logger.info("webhook_ingress_started host=%s port=%s",
                        self._host, self.actual_port)

    async def stop(self) -> None:
        """关闭监听（幂等）并唤醒 run()。"""
        server, self._server = self._server, None
        self._stop_event.set()
        if server is not None:
            server.close()
            with _suppress():
                await server.wait_closed()

    async def run(self) -> None:
        """阻塞态运行（对齐 ws_server.run 语义）：start 后等关闭。"""
        await self.start()
        try:
            await self._stop_event.wait()
        except asyncio.CancelledError:
            raise
        finally:
            await self.stop()

    # ---------------------------------------------------------------- 路由

    def _route_account(self, path: str) -> Optional[str]:
        norm = str(path or "").strip().lstrip("/")
        for prefix, account_id in sorted(self._routes_by_path.items(),
                                          key=lambda kv: -len(kv[0])):
            if norm == prefix or norm.startswith(prefix.rstrip("/") + "/"):
                return account_id
        return None

    def _request_token(self, path: str, headers: Dict[str, str], *,
                       use_path: bool = True) -> str:
        auth = str(headers.get("authorization", "") or "")
        if auth.startswith("Bearer "):
            return auth[7:].strip()
        supplied = str(headers.get("x-webhook-token", "") or "").strip()
        if supplied:
            return supplied
        if not use_path:
            return ""
        return str(path or "").strip().lstrip("/").split("/", 1)[0]

    def _resolver_accepts(self, path: str, headers: Dict[str, str], *,
                           use_path: bool = True) -> bool:
        if self._token_resolver is None:
            return True
        token = self._request_token(path, headers, use_path=use_path)
        if not token:
            return False
        try:
            return bool(self._token_resolver(token))
        except Exception:  # noqa: BLE001
            return False

    def _payload_identity_account(self, payload: Dict[str, Any]) -> Optional[str]:
        """仅按事件里的 OB12 self / OB11 self_id 身份查已装配账号。"""
        self_obj = payload.get("self") if isinstance(payload.get("self"), dict) else None
        if self_obj:
            platform = str(self_obj.get("platform") or "")
            user_id = str(self_obj.get("user_id") or "")
            for account_id, connection in self._manager._conns.items():  # noqa: SLF001 - manager 无公开枚举
                identity = getattr(connection, "self_identity", None)
                if not isinstance(identity, dict):
                    continue
                if str(identity.get("platform") or "") == platform and \
                        str(identity.get("user_id") or "") == user_id:
                    return account_id
            return None
        self_id = payload.get("self_id")
        if self_id is not None:
            sid = str(self_id)
            for account_id, connection in self._manager._conns.items():  # noqa: SLF001 - 同上
                identity = getattr(connection, "self_identity", None)
                if isinstance(identity, dict) and str(identity.get("user_id") or "") == sid:
                    return account_id
        return None

    def _warn_identity_conflict(self, kind: str, path: str, routed: str,
                                other: Optional[str], payload: Dict[str, Any]) -> None:
        """路由优先级（path/token）与 payload 身份指向不同账号时不再静默。"""
        if other is not None and other != routed:
            self.conflicts += 1
            logger.warning(
                "webhook_ingress_%s_identity_conflict path=%s routed_to=%s payload_identity=%s "
                "self=%s", kind, path, routed, other,
                payload.get("self") if payload.get("self") is not None else payload.get("self_id"))

    def resolve_account(self, path: str, payload: Dict[str, Any]) -> Optional[str]:
        """按优先级解析上报事件归属的 account_id（纯函数，便于单测）。

        优先级：URL path 前缀（连接专用入口）> token（path 段）>
        OB12 self 身份 > OB11 self_id 身份。path/token 命中但 payload 身份指向
        另一账号时记 warning（不静默覆盖）。
        """
        norm = str(path or "").strip().lstrip("/")
        route = self._route_account(path)
        if route:
            self._warn_identity_conflict(
                "path", path, route, self._payload_identity_account(payload), payload)
            return route
        if self._token_resolver is not None:
            head = norm.split("/", 1)[0] if norm else ""
            if not head:
                return None
            account_id = self._token_resolver(head)
            if account_id:
                self._warn_identity_conflict(
                    "token", path, account_id,
                    self._payload_identity_account(payload), payload)
                return account_id
            return None  # token 绑定已启用：错 token 禁止回退 self 路由
        return self._payload_identity_account(payload)

    # ---------------------------------------------------------------- 重放保护

    def _prune_replay_cache(self, now: float) -> None:
        """清掉时间窗外的条目，并在超过上限时丢弃最旧的条目。"""
        if not self._replay_cache:
            return
        cutoff = now - self._replay_window
        for key in [k for k, ts in self._replay_cache.items() if ts <= cutoff]:
            self._replay_cache.pop(key, None)
        overflow = len(self._replay_cache) - _REPLAY_MAX_ENTRIES
        if overflow > 0:
            oldest = sorted(self._replay_cache.items(), key=lambda kv: kv[1])[:overflow]
            for key, _ts in oldest:
                self._replay_cache.pop(key, None)

    def _is_replay(self, key: str, now: float) -> bool:
        if self._replay_window <= 0:
            return False
        self._prune_replay_cache(now)
        ts = self._replay_cache.get(key)
        return ts is not None and (now - ts) < self._replay_window

    def _remember_replay(self, key: str, now: float) -> None:
        if self._replay_window <= 0:
            return
        self._prune_replay_cache(now)
        if key not in self._replay_cache and len(self._replay_cache) >= _REPLAY_MAX_ENTRIES:
            oldest_key = min(self._replay_cache, key=self._replay_cache.get)
            self._replay_cache.pop(oldest_key, None)
        self._replay_cache[key] = now

    # ---------------------------------------------------------------- 处理

    async def _handle(self, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter) -> None:
        started = time.monotonic()
        self.requests += 1
        try:
            line = await asyncio.wait_for(reader.readline(), self._request_timeout)
            if not line:
                return
            parts = line.decode("latin-1", "replace").strip().split(" ")
            if len(parts) < 2 or parts[0].upper() != "POST":
                await self._reply(writer, 405, b'{"ok":false,"error":"method not allowed"}')
                self.rejected += 1
                return
            path = parts[1]
            headers = await self._read_headers(reader)
            if not self._authorized(path, headers):
                await self._reply(writer, 401, b'{"ok":false,"error":"unauthorized: account not routed"}')
                self.rejected += 1
                return
            if (self._token_resolver is not None and not self._required_token
                    and self._route_account(path) is not None
                    and not self._resolver_accepts(path, headers, use_path=False)):
                await self._reply(writer, 401, b'{"ok":false,"error":"unauthorized: account not routed"}')
                self.rejected += 1
                return
            length, length_error = _content_length(headers)
            if length_error:
                await self._reply(writer, 400, b'{"ok":false,"error":"invalid content-length"}')
                self.rejected += 1
                return
            if length > _MAX_BODY_BYTES:
                await self._reply(writer, 413, b'{"ok":false,"error":"request body too large"}')
                self.rejected += 1
                return
            body = await asyncio.wait_for(reader.readexactly(length), self._request_timeout) \
                if length else b""
            payload = _parse_json(body)
            if payload is None:
                await self._reply(writer, 400, b'{"ok":false,"error":"invalid json body"}')
                self.rejected += 1
                return
            account_id = self.resolve_account(path, payload)
            if not account_id:
                auth_required = self._token_resolver is not None or bool(self._required_token)
                status = 401 if auth_required else 404
                await self._reply(
                    writer, status,
                    b'{"ok":false,"error":"unauthorized: account not routed"}'
                    if auth_required else b'{"ok":false,"error":"account not routed"}')
                self.rejected += 1
                logger.warning("webhook_ingress_unrouted path=%s self=%s",
                               path, payload.get("self"))
                return
            connection = self._manager._conns.get(account_id)  # noqa: SLF001
            if connection is None or connection.transport_kind != "http_webhook":
                await self._reply(writer, 404, b'{"ok":false,"error":"connection not webhook"}')
                self.rejected += 1
                return
            replay_key = _event_replay_key(account_id, payload)
            replay_now = time.monotonic()
            if self._is_replay(replay_key, replay_now):
                self.duplicates += 1
                logger.info("webhook_ingress_duplicate account=%s path=%s",
                            account_id, path)
                await self._reply(writer, 200, _DUPLICATE_BODY)
                return
            self._remember_replay(replay_key, replay_now)
            accepted = False
            try:
                accepted = bool(await asyncio.wait_for(
                    connection.ingest_event(payload), self._request_timeout))
            except asyncio.TimeoutError:
                logger.warning("webhook_ingress_timeout account=%s", account_id)
            except Exception as exc:  # noqa: BLE001 - 单账号隔离不变式
                logger.warning("webhook_ingress_failed account=%s err=%s", account_id, exc)
            if accepted:
                self.accepted += 1
                await self._reply(writer, 200, _OK_BODY)
            else:
                # 未接受（超时/异常/明确拒绝）：撤销重放占位，允许网关重试
                self._replay_cache.pop(replay_key, None)
                self.rejected += 1
                await self._reply(writer, 200, b'{"ok":false,"error":"ingest rejected"}')
        except _HeaderLimitError:
            with _suppress():
                await self._reply(writer, 431, b'{"ok":false,"error":"headers too large"}')
            self.rejected += 1
        except asyncio.IncompleteReadError:
            with _suppress():
                await self._reply(writer, 400, b'{"ok":false,"error":"incomplete body"}')
            self.rejected += 1
        except asyncio.TimeoutError:
            with _suppress():
                await self._reply(writer, 408, b'{"ok":false,"error":"read timeout"}')
            self.rejected += 1
        except Exception as exc:  # noqa: BLE001 - 接收端永不拖停主进程
            logger.warning("webhook_ingress_error err=%s", exc)
            self.rejected += 1
        finally:
            with _suppress():
                writer.close()
            logger.debug("webhook_ingress_request latency_ms=%d",
                         int((time.monotonic() - started) * 1000))

    def _authorized(self, path: str, headers: Dict[str, str]) -> bool:
        token = self._required_token
        if not token:
            return True
        auth = str(headers.get("authorization", "") or "")
        if auth.startswith("Bearer ") and secrets.compare_digest(auth[7:].strip(), token):
            return True
        supplied = str(headers.get("x-webhook-token", "") or "")
        if supplied and secrets.compare_digest(supplied, token):
            return True
        head = str(path or "").strip().lstrip("/").split("/", 1)[0]
        return bool(head) and secrets.compare_digest(head, token)

    async def _read_headers(self, reader: asyncio.StreamReader) -> Dict[str, str]:
        out: Dict[str, str] = {}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._request_timeout
        total = 0
        lines = 0
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError
            line = await asyncio.wait_for(reader.readline(), remaining)
            if not line or line in (b"\r\n", b"\n"):
                return out
            total += len(line)
            lines += 1
            if total > _MAX_HEADER_BYTES or lines > _MAX_HEADER_LINES:
                raise _HeaderLimitError
            text = line.decode("latin-1", "replace").rstrip("\r\n")
            if ":" in text:
                k, v = text.split(":", 1)
                out[k.strip().lower()] = v.strip()

    async def _reply(self, writer: asyncio.StreamWriter, status: int, body: bytes) -> None:
        reason = {200: "OK", 400: "Bad Request", 401: "Unauthorized",
                  404: "Not Found", 405: "Method Not Allowed",
                  408: "Request Timeout", 413: "Payload Too Large",
                  431: "Request Header Fields Too Large"}.get(status, "OK")
        head = ("HTTP/1.1 %d %s\r\nContent-Type: application/json\r\n"
                "Content-Length: %d\r\nConnection: close\r\n\r\n" %
                (status, reason, len(body))).encode()
        writer.write(head + body)
        with _suppress():
            await writer.drain()


class _suppress:
    """上下文管理器：吞掉已关闭 socket 的写异常（与 ws_server 同口径）。"""

    def __enter__(self) -> "_suppress":
        return self

    def __exit__(self, *exc_info: Any) -> bool:
        return True


def _content_length(headers: Dict[str, str]):
    """返回 (length, error)；非法/负数/重复歧义（含逗号）均标记 error。"""
    raw = headers.get("content-length")
    if raw is None:
        return 0, False
    text = str(raw).strip()
    if not text or "," in text:
        return 0, True
    try:
        value = int(text)
    except ValueError:
        return 0, True
    if value < 0:
        return 0, True
    return value, False


def _parse_json(body: bytes) -> Optional[Dict[str, Any]]:
    if not body:
        return None
    try:
        parsed = json.loads(body)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


__all__ = ["WebhookIngressServer"]
