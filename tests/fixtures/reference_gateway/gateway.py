"""进程内 OneBot 参考实现网关 —— 本地回环验收夹具。

警告：本夹具仅用于本地回环验收，证据等级 [FIXTURE]，不是真机协议端！

- 它存在的唯一价值是让 Flowerie 的「通用 OneBot 接入」（design.md §4）在没有真机网关时
  也能被**自动化验收**：正向 WS / 反向 WS / Webhook+HTTP 三条接入路径都可以在进程内
  跑通完整回环（动作请求→回执、事件上报→接收）。
- `impl_name` 默认是 "reference-bridge"——刻意不在 Flowerie 任何内置实现名单里，
  用来模拟「从未见过的实现」，检验实现探测（`src/adapters/implementation_probe.py`）
  与通用接入路径是否对未知实现保持宽容、正确降级。
- 它**绝不**能被当作真机证据：所有行为都是人为构造的（动作回执、事件帧、连接守卫），
  与 NapCat / Lagrange / go-cqhttp 等真机的字段形态、时序、 quirks 没有对应关系。
  真机验收必须等待管理员提供协议端（design.md §8 验收项 1/2 的 BLOCKED 登记）。

传输约束（与 src/transport/transports.py 的线格式对齐）：
- 请求帧 ``{"action": str, "params": dict, "echo": any}``（WebSocket 文本帧一条一行，
  以 ``\\n`` 分帧，兼容无尾换行的 JSON 文本）；响应帧 ``{"status","retcode","data","echo"}``。
- 事件帧是一行 JSON 且**不带 echo**（带上 echo 会被客户端当动作回执吃掉）。
- HTTP 动作端点（可选，``enable_http=True``）兼容 ``HTTPTransport`` 的约定：
  ``POST {base}/{action}``，请求体是 params（也接受完整信封体），响应体是 OB 信封。
"""
import asyncio
import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

#: 夹具自报的实现版本（随意、稳定；真机版本只能由真机自报）
IMPL_VERSION = "0.1.0-reference"

#: OneBot 12 `get_status` / 11 `get_status` 的公共假状态
_FAKE_STATUS = {"online": True, "good": True}

#: 未定义动作的 OneBot 标准失败 retcode（[DOC] OB12 action 响应：unsupported action）
RETCODE_UNSUPPORTED = 10003
#: 请求本身不合法（非 JSON / 不是 dict / 缺 action）
RETCODE_INVALID_REQUEST = 10002


def _plain_text(segments: Any) -> str:
    """把消息段数组里所有 text 段拼成纯文本（给 OB11 的 raw_message 用）。"""
    parts: List[str] = []
    for seg in segments or []:
        if isinstance(seg, dict) and seg.get("type") == "text":
            data = seg.get("data") or {}
            if isinstance(data, dict):
                parts.append(str(data.get("text", "")))
    return "".join(parts)


class ReferenceGateway:
    """进程内可启动的 OneBot 参考实现（一个/几个 asyncio 任务，不依赖外部进程）。

    覆盖三条接入路径：
    - **正向 WS 服务端**：`start()` 后监听 ``ws://listen_host:actual_port``，
      接受**一条**连接（新连接顶替旧连接，模拟 NapCat 单连接行为）。
    - **反向 WS 客户端**：`connect_reverse(url)` 让夹具主动连入「Flowerie 侧」
      的 WS 服务端，动作回执与事件上报都走这条连接（stand-in 验收反向接入）。
    - **HTTP 动作端点**：`enable_http=True` 时附带一个 ``POST /{action}`` 端点，
      配合 ``HTTPTransport(aiohttp_poster())`` 验收 Webhook+HTTP 的出站动作；
      `post_event(url, event)` 则把事件 POST 到 Flowerie 侧的 webhook 接收端。

    :param protocol: "onebot11" | "onebot12"
    :param impl_name: 自报实现名，默认 "reference-bridge"（刻意不在任何内置名单里）
    :param self_identity: 自身账号身份，如 ``{"platform": "qq", "user_id": "100200300"}``；
        参数化为任意平台/账号，便于多账号夹具
    :param listen_host/listen_port: 正向 WS 监听地址；port=0 自动分配（见 actual_port）
    :param event_id_mode: "stable"（事件带稳定 event_id，OB12 风格）
        | "none"（事件无统一 event_id，OB11 风格）——用于验收两条去重路径
    :param enable_http: 是否附带 HTTP 动作端点（端口 0 自动分配，见 actual_http_port）
    """

    def __init__(self, *, protocol: str = "onebot11", impl_name: str = "reference-bridge",
                 self_identity: Optional[Dict[str, Any]] = None,
                 listen_host: str = "127.0.0.1", listen_port: int = 0,
                 event_id_mode: str = "stable", enable_http: bool = False) -> None:
        norm = str(protocol or "").strip().lower()
        if norm not in ("onebot11", "onebot12"):
            raise ValueError("protocol 只支持 onebot11/onebot12，收到 %r" % (protocol,))
        if event_id_mode not in ("stable", "none"):
            raise ValueError("event_id_mode 只支持 stable/none，收到 %r" % (event_id_mode,))
        self.protocol = norm
        self.impl_name = str(impl_name or "reference-bridge")
        self.self_identity: Dict[str, Any] = dict(self_identity or {"platform": "qq", "user_id": "100200300"})
        self.event_id_mode = event_id_mode
        self._listen_host = str(listen_host or "127.0.0.1")
        self._listen_port = int(listen_port or 0)
        self._enable_http = bool(enable_http)

        #: 已发送消息的记录（send_group_msg/send_private_msg/send_message 的入参 + 回执 message_id）
        self.sent_messages: List[Dict[str, Any]] = []
        #: 已推送事件的记录（push_event 实际写出的事件快照）
        self.events_pushed: List[Dict[str, Any]] = []
        #: 累计接入的连接数（单连接守卫的可观测口）
        self.connection_count = 0

        self._ws_server: Any = None
        self._http_server: Optional[asyncio.base_events.Server] = None
        self._client_ws: Any = None          # 正向 WS：当前唯一客户端连接
        self._reverse_ws: Any = None         # 反向 WS：夹具主动建出的连接
        self._reverse_task: Optional[asyncio.Task] = None
        self._actual_port: Optional[int] = None
        self._actual_http_port: Optional[int] = None
        self._message_seq = 0
        self._event_seq = 0

    # ------------------------------------------------------------------ 生命周期

    @property
    def actual_port(self) -> Optional[int]:
        """正向 WS 实际监听端口（listen_port=0 自动分配后在此可读）。"""
        return self._actual_port

    @property
    def actual_http_port(self) -> Optional[int]:
        """HTTP 动作端点实际监听端口（enable_http=True 且端口 0 自动分配后可读）。"""
        return self._actual_http_port

    async def start(self) -> None:
        """启动正向 WS 服务端（+ 可选 HTTP 动作端点）。重复调用幂等忽略。"""
        import websockets  # 懒 import：与本仓库 transports.py 同一套依赖策略

        if self._ws_server is None:
            self._ws_server = await websockets.serve(self._handle_ws, self._listen_host, self._listen_port)
            self._actual_port = self._ws_server.sockets[0].getsockname()[1]
            logger.info("reference_gateway forward_ws impl=%s proto=%s port=%s",
                        self.impl_name, self.protocol, self._actual_port)
        if self._enable_http and self._http_server is None:
            self._http_server = await asyncio.start_server(self._handle_http, self._listen_host, 0)
            self._actual_http_port = self._http_server.sockets[0].getsockname()[1]
            logger.info("reference_gateway http_actions impl=%s port=%s", self.impl_name, self._actual_http_port)

    async def stop(self) -> None:
        """停止全部服务端/连接。幂等，测试 teardown 直接调。"""
        server, self._ws_server = self._ws_server, None
        if server is not None:
            server.close()
            await server.wait_closed()
        await self.disconnect_reverse()
        client, self._client_ws = self._client_ws, None
        if client is not None:
            try:
                await client.close()
            except Exception:  # noqa: BLE001 - teardown 阶段的异常不能影响幂等语义
                pass
        http, self._http_server = self._http_server, None
        if http is not None:
            http.close()
            await http.wait_closed()
        self._actual_port = None
        self._actual_http_port = None

    async def wait_for_client(self, timeout: float = 5.0) -> bool:
        """等待正向 WS 已有客户端连入（push_event 前调用，消握手竞态）。"""
        deadline = time.monotonic() + timeout
        while self._client_ws is None and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        return self._client_ws is not None

    # ------------------------------------------------------------------ 反向 WS（夹具作为客户端）

    async def connect_reverse(self, url: str, headers: Optional[Dict[str, str]] = None,
                              timeout: float = 5.0) -> bool:
        """反向 WS：夹具主动连入 Flowerie 侧的 WS 服务端（验收反向接入路径）。

        连接成功后，动作用同一条连接回执，事件用 `push_event()` 从这条连接上报。
        """
        import websockets

        await self.disconnect_reverse()
        kwargs: Dict[str, Any] = {}
        if headers:
            kwargs["additional_headers"] = dict(headers)
        try:
            ws = await asyncio.wait_for(websockets.connect(url, **kwargs), timeout)
        except TypeError:
            kwargs.pop("additional_headers", None)
            if headers:
                kwargs["extra_headers"] = dict(headers)
            ws = await asyncio.wait_for(websockets.connect(url, **kwargs), timeout)
        self._reverse_ws = ws
        self._reverse_task = asyncio.ensure_future(self._reverse_loop(ws))
        logger.info("reference_gateway reverse_ws impl=%s url=%s", self.impl_name, url)
        return True

    async def disconnect_reverse(self) -> None:
        task, self._reverse_task = self._reverse_task, None
        ws, self._reverse_ws = self._reverse_ws, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        if ws is not None:
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                pass

    async def _reverse_loop(self, ws: Any) -> None:
        try:
            async for raw in ws:
                await self._process_frame(ws, raw)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 反向连接断开只记日志，由调用方决定重连
            logger.debug("reference_gateway reverse_loop ended impl=%s err=%s", self.impl_name, exc)

    # ------------------------------------------------------------------ 正向 WS 服务端

    async def _handle_ws(self, ws: Any) -> None:
        old, self._client_ws = self._client_ws, ws
        self.connection_count += 1
        if old is not None:
            # 单连接守卫（模拟 NapCat：新连接顶替旧连接）
            logger.warning("reference_gateway 新连接顶替旧连接 impl=%s proto=%s（单连接守卫，模拟 NapCat）",
                           self.impl_name, self.protocol)
            try:
                await old.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            async for raw in ws:
                await self._process_frame(ws, raw)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 客户端断开属正常生命周期
            logger.debug("reference_gateway forward conn ended impl=%s err=%s", self.impl_name, exc)
        finally:
            if self._client_ws is ws:
                self._client_ws = None

    async def _process_frame(self, ws: Any, raw: Any) -> None:
        """处理一条客户端请求帧（JSON-lines：一条消息一行 JSON，按 \\n 分帧）。"""
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", "replace")
        if not isinstance(raw, str):
            await self._send(ws, self._failed(RETCODE_INVALID_REQUEST, "frame is not text"))
            return
        line = raw.strip()
        if not line:
            return
        try:
            frame = json.loads(line)
        except ValueError:
            await self._send(ws, self._failed(RETCODE_INVALID_REQUEST, "invalid json frame"))
            return
        if not isinstance(frame, dict):
            await self._send(ws, self._failed(RETCODE_INVALID_REQUEST, "frame is not a json object"))
            return
        response = self._dispatch_action(frame.get("action"), frame.get("params") or {})
        echo = frame.get("echo")
        if echo is not None:
            response["echo"] = echo
        await self._send(ws, response)

    @staticmethod
    async def _send(ws: Any, payload: Dict[str, Any]) -> None:
        await ws.send(json.dumps(payload, ensure_ascii=False) + "\n")

    # ------------------------------------------------------------------ 事件推送

    def make_message_event(self, *, detail_type: str, group_id: Any = None, user_id: Any = None,
                           message_segments: Optional[List[Dict[str, Any]]] = None,
                           message_id: Any = None) -> Dict[str, Any]:
        """构造一条群/私聊消息事件（OB11 用 post_type/message_type，OB12 用 type/detail_type + self）。

        :param detail_type: "group" | "private"（OB11 的 message_type 同名复用）
        :param message_id: 不给则自动生成（OB11 为 int，OB12 为 str）
        """
        segments = list(message_segments or [{"type": "text", "data": {"text": "reference fixture message"}}])
        self_uid = str(self.self_identity.get("user_id", "100200300"))
        platform = str(self.self_identity.get("platform", "qq"))
        if message_id is None:
            message_id = self._next_message_id()
        event: Dict[str, Any] = {}
        if self.protocol == "onebot11":
            event = {
                "time": int(time.time()),
                "post_type": "message",
                "message_type": str(detail_type),
                "sub_type": "normal",
                "user_id": int(user_id or 0),
                "self_id": int(self_uid),
                "message_id": int(message_id),
                "message": segments,
                "raw_message": _plain_text(segments),
                "sender": {"user_id": int(user_id or 0), "nickname": "fixture-user"},
            }
            if group_id is not None:
                event["group_id"] = int(group_id)
        else:
            event = {
                "type": "message",
                "detail_type": str(detail_type),
                "sub_type": "normal",
                "time": int(time.time()),
                "self": {"platform": platform, "user_id": self_uid},
                "user_id": str(user_id or ""),
                "message_id": str(message_id),
                "message": segments,
                "alt_message": _plain_text(segments),
            }
            if group_id is not None:
                event["group_id"] = str(group_id)
        if self.event_id_mode == "stable":
            event["event_id"] = self._next_event_id()
        return event

    async def push_event(self, event: Dict[str, Any]) -> bool:
        """向当前连接（正向 WS 客户端优先，其次反向 WS）写一行事件 JSON（无 echo，模拟上报）。

        :return: 至少一条连接写出成功为 True；无连接时记日志并返回 False（事件仍记入 events_pushed）
        """
        payload = dict(event)
        payload.pop("echo", None)  # 事件帧绝不能带 echo，否则会被客户端当动作回执
        self.events_pushed.append(payload)
        targets = [ws for ws in (self._client_ws, self._reverse_ws) if ws is not None]
        if not targets:
            logger.warning("reference_gateway push_event 无已连接客户端，事件仅记录未投递 impl=%s", self.impl_name)
            return False
        ok = False
        for ws in targets:
            try:
                await self._send(ws, payload)
                ok = True
            except Exception as exc:  # noqa: BLE001 - 单条连接写失败不阻断其它连接
                logger.warning("reference_gateway push_event 写失败 impl=%s err=%s", self.impl_name, exc)
        return ok

    async def post_event(self, webhook_url: str, event: Optional[Dict[str, Any]] = None,
                         timeout: float = 5.0) -> bool:
        """Webhook 方向：把事件 POST 到 Flowerie 侧的 webhook 接收端（http_webhook 验收）。

        :return: 收到 2xx 为 True
        """
        import aiohttp  # 懒 import

        payload = event or self.make_message_event(detail_type="group")
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(webhook_url, json=payload,
                                        timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                    return 200 <= resp.status < 300
        except Exception as exc:  # noqa: BLE001 - 验收夹具把网络异常如实变成 False
            logger.warning("reference_gateway post_event 失败 url=%s err=%s", webhook_url, exc)
            return False

    # ------------------------------------------------------------------ 动作分发

    def _dispatch_action(self, action: Any, params: Any) -> Dict[str, Any]:
        if not isinstance(action, str) or not action:
            return self._failed(RETCODE_INVALID_REQUEST, "missing action")
        if not isinstance(params, dict):
            return self._failed(RETCODE_INVALID_REQUEST, "params is not an object")
        handler = self._action_table().get(action)
        if handler is None:
            # get_* 类空动作兜底：未知查询动作回 ok + 空 data（模拟部分实现对未知 getter 返空 200）
            if action.startswith("get_"):
                return self._ok({})
            return self._failed(RETCODE_UNSUPPORTED, "unsupported action")
        try:
            data = handler(params)
        except Exception as exc:  # noqa: BLE001 - 夹具内部 bug 不能弄垮连接，如实回 10001
            logger.warning("reference_gateway action 处理异常 action=%s err=%s", action, exc)
            return self._failed(10001, "internal fixture error: %s" % exc)
        return self._ok(data)

    def _action_table(self) -> Dict[str, Any]:
        table: Dict[str, Any] = {
            "get_login_info": self._act_get_login_info,
            "get_status": self._act_get_status,
            "get_supported_actions": self._act_get_supported_actions,
            "send_group_msg": self._act_send_group_msg,
            "send_private_msg": self._act_send_private_msg,
            "send_message": self._act_send_message,
        }
        if self.protocol == "onebot11":
            table["get_version_info"] = self._act_get_version_info
        else:
            table["get_version"] = self._act_get_version
        return table

    # ---- 动作实现 ----

    def _act_get_version_info(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """OB11 get_version_info：实现名字段逐键兜底取到 impl_name/impl_version。"""
        return {"impl_name": self.impl_name, "impl_version": IMPL_VERSION, "protocol_version": "v11.0.0"}

    def _act_get_version(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """OB12 get_version：data = {impl_name, impl_version, protocol_version}。"""
        return {"impl_name": self.impl_name, "impl_version": IMPL_VERSION, "protocol_version": "v12.0.0"}

    def _act_get_login_info(self, params: Dict[str, Any]) -> Dict[str, Any]:
        uid = self.self_identity.get("user_id")
        if self.protocol == "onebot11":
            return {"user_id": int(uid), "nickname": str(self.self_identity.get("nickname") or "reference-account")}
        return {"platform": str(self.self_identity.get("platform", "qq")), "user_id": str(uid)}

    def _act_get_status(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return dict(_FAKE_STATUS)

    def _act_get_supported_actions(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return {"actions": sorted(self._action_table())}

    def _act_send_group_msg(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return self._record_send("send_group_msg", params)

    def _act_send_private_msg(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return self._record_send("send_private_msg", params)

    def _act_send_message(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return self._record_send("send_message", params)

    def _record_send(self, action: str, params: Dict[str, Any]) -> Dict[str, Any]:
        message_id = self._next_message_id()
        self.sent_messages.append({
            "action": action,
            "protocol": self.protocol,
            "detail_type": params.get("detail_type"),
            "group_id": params.get("group_id"),
            "user_id": params.get("user_id"),
            "message": params.get("message"),
            "message_id": message_id,
        })
        return {"message_id": message_id}

    # ------------------------------------------------------------------ HTTP 动作端点（可选）

    async def _handle_http(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                request_line = await asyncio.wait_for(reader.readline(), 30.0)
                if not request_line:
                    break  # 客户端断开
                if request_line in (b"\r\n", b"\n"):
                    continue
                try:
                    method, path, _ = request_line.decode("latin-1").strip().split(" ", 2)
                except ValueError:
                    await self._http_reply(writer, 400, b"bad request line")
                    return
                headers, body = await self._read_http_body(reader)
                if method == "GET" and path.rstrip("/") in ("", "/health"):
                    payload = json.dumps({"status": "ok", "impl": self.impl_name}).encode()
                    await self._http_reply(writer, 200, payload, content_type="application/json")
                    continue
                if method != "POST":
                    await self._http_reply(writer, 405, b"method not allowed")
                    return
                response = self._http_action(path, body)
                await self._http_reply(writer, 200, json.dumps(response, ensure_ascii=False).encode(),
                                       content_type="application/json")
                if headers.get("connection", "").lower() == "close":
                    return
        except (asyncio.TimeoutError, ConnectionResetError, asyncio.IncompleteReadError):
            pass
        except Exception as exc:  # noqa: BLE001 - HTTP 端点异常只关连接，不波及 WS 主路径
            logger.debug("reference_gateway http conn ended err=%s", exc)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    async def _read_http_body(reader: asyncio.StreamReader) -> Tuple[Dict[str, str], bytes]:
        headers: Dict[str, str] = {}
        while True:
            line = await reader.readline()
            if line in (b"\r\n", b"\n", b""):
                break
            key, _, value = line.decode("latin-1").partition(":")
            headers[key.strip().lower()] = value.strip()
        try:
            length = int(headers.get("content-length", "0"))
        except ValueError:
            length = 0
        body = await reader.readexactly(length) if length > 0 else b""
        return headers, body

    def _http_action(self, path: str, body: bytes) -> Dict[str, Any]:
        """HTTP 动作端点：`POST /{action}`，体=params；也接受 {"action","params","echo"} 完整信封。"""
        action = path.lstrip("/").split("?", 1)[0].strip()
        params: Dict[str, Any] = {}
        echo: Any = None
        if body:
            try:
                parsed = json.loads(body)
            except ValueError:
                return self._failed(RETCODE_INVALID_REQUEST, "invalid json body")
            if isinstance(parsed, dict):
                if "action" in parsed:  # 完整信封（如 implementation_probe 的 http_post 约定）
                    action = str(parsed.get("action") or action)
                    raw_params = parsed.get("params")
                    if isinstance(raw_params, dict):
                        params = raw_params
                    echo = parsed.get("echo")
                else:
                    params = parsed
        response = self._dispatch_action(action, params)
        if echo is not None:
            response["echo"] = echo
        return response

    @staticmethod
    async def _http_reply(writer: asyncio.StreamWriter, status: int, body: bytes,
                          content_type: str = "text/plain") -> None:
        reason = {200: "OK", 400: "Bad Request", 405: "Method Not Allowed"}.get(status, "OK")
        head = ("HTTP/1.1 %d %s\r\nContent-Type: %s\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"
                % (status, reason, content_type, len(body))).encode()
        writer.write(head + body)
        await writer.drain()

    # ------------------------------------------------------------------ 信封与自增 id

    @staticmethod
    def _ok(data: Any) -> Dict[str, Any]:
        return {"status": "ok", "retcode": 0, "data": data}

    @staticmethod
    def _failed(retcode: int, msg: str) -> Dict[str, Any]:
        return {"status": "failed", "retcode": retcode, "data": None, "msg": msg}

    def _next_message_id(self) -> Any:
        self._message_seq += 1
        # OB11 的 message_id 是 int；OB12 全部 id 保持字符串（design.md §1：外部 ID 不透明字符串）
        return 1000000 + self._message_seq if self.protocol == "onebot11" else "ref-msg-%04d" % self._message_seq

    def _next_event_id(self) -> str:
        self._event_seq += 1
        # stable：同一夹具实例内按推送顺序稳定可复现（OB12 风格，用于验收事件去重）
        return "ref-event-%06d" % self._event_seq
