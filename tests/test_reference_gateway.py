"""参考实现网关夹具的本地回环验收（验收项 2；证据等级 [FIXTURE]）。

覆盖 design.md §4「通用 OneBot 接入」三条路径的夹具级回环：
- 正向 WS：`WebSocketTransport(websockets_connector())` 连入夹具 → 动作回执 + 事件推送
- Webhook+HTTP：`HTTPTransport(aiohttp_poster())` 打夹具 HTTP 动作端点；
  `post_event()` 把事件投递到 webhook 接收端（aiohttp.web stand-in）
- 反向 WS：`connect_reverse()` 让夹具主动连入「Flowerie 侧」WS 服务端（websockets stand-in）
以及：OB12 模式（get_supported_actions / self.platform）、event_id_mode=none（OB11 无统一事件 id）、
单连接守卫（新连接顶替旧连接）、多账号夹具互不串扰。

⚠️ 本测试验收的是「Flowerie 传输契约 + 夹具」的回路，不是真机协议端。
"""
import asyncio
import json
import time

import websockets
from aiohttp import web

from src.transport.transports import HTTPTransport, WebSocketTransport, aiohttp_poster, websockets_connector
from tests.fixtures.reference_gateway import ReferenceGateway

IDENTITY = {"platform": "qq", "user_id": "100200300"}


async def _start(**kwargs) -> ReferenceGateway:
    gateway = ReferenceGateway(**kwargs)
    await gateway.start()
    return gateway


async def _ws_transport(gateway: ReferenceGateway, **kwargs) -> WebSocketTransport:
    transport = WebSocketTransport("ws://127.0.0.1:%d" % gateway.actual_port,
                                   connector=websockets_connector(), **kwargs)
    assert await transport.connect()
    return transport


async def _wait_for(predicate, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        await asyncio.sleep(0.02)
    raise AssertionError("条件在 %.1fs 内未满足" % timeout)


async def _wait_closed(ws, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            await asyncio.wait_for(ws.recv(), 0.25)
        except asyncio.TimeoutError:
            continue
        except websockets.ConnectionClosed:
            return
    raise AssertionError("连接在 %.1fs 内未关闭" % timeout)


# --------------------------------------------------------------------- 正向 WS

async def test_forward_ws_version_and_login_info():
    gateway = await _start(self_identity=IDENTITY)
    transport = await _ws_transport(gateway)
    try:
        version = await transport.request("get_version_info")
        assert version["ok"], version
        assert version["data"]["impl_name"] == "reference-bridge"  # 刻意不在内置名单里
        assert version["data"]["protocol_version"] == "v11.0.0"

        login = await transport.request("get_login_info")
        assert login["ok"], login
        assert login["data"]["user_id"] == 100200300

        status = await transport.request("get_status")
        assert status["ok"] and status["data"]["online"] is True
    finally:
        await transport.disconnect()
        await gateway.stop()


async def test_forward_ws_push_group_message_event():
    gateway = await _start(self_identity=IDENTITY)
    transport = await _ws_transport(gateway)
    try:
        assert await gateway.wait_for_client()
        event = gateway.make_message_event(detail_type="group", group_id=556677, user_id=999111,
                                           message_segments=[{"type": "text", "data": {"text": "hello fixture"}}],
                                           message_id=7001)
        assert await gateway.push_event(event)

        frame = await transport.receive(timeout=5)
        assert frame is not None
        assert "echo" not in frame  # 事件帧绝不带 echo，否则会被当动作回执
        assert frame["post_type"] == "message"
        assert frame["message_type"] == "group"
        assert frame["group_id"] == 556677
        assert frame["user_id"] == 999111
        assert frame["message_id"] == 7001
        assert frame["self_id"] == 100200300
        assert frame["message"][0]["data"]["text"] == "hello fixture"
        assert gateway.events_pushed[0]["message_id"] == 7001
    finally:
        await transport.disconnect()
        await gateway.stop()


async def test_send_group_msg_roundtrip_and_record():
    gateway = await _start(self_identity=IDENTITY)
    transport = await _ws_transport(gateway)
    try:
        segments = [{"type": "text", "data": {"text": "hi from flowerie"}}]
        res = await transport.request("send_group_msg", {"group_id": 556677, "message": segments})
        assert res["ok"], res
        assert isinstance(res["data"]["message_id"], int)  # OB11 message_id 是 int
        assert len(gateway.sent_messages) == 1
        assert gateway.sent_messages[0]["action"] == "send_group_msg"
        assert gateway.sent_messages[0]["group_id"] == 556677
        assert gateway.sent_messages[0]["message"] == segments
    finally:
        await transport.disconnect()
        await gateway.stop()


async def test_unsupported_action_and_get_fallback():
    gateway = await _start(self_identity=IDENTITY)
    transport = await _ws_transport(gateway)
    try:
        failed = await transport.request("cook_dinner", {"menu": "sushi"})
        assert not failed["ok"]
        assert "10003" in failed["error"]  # 夹具协议约定：unsupported action → retcode 10003

        empty = await transport.request("get_mm", {})  # get_* 类空动作兜底：ok + 空 data
        assert empty["ok"]
        assert empty["data"] == {}
    finally:
        await transport.disconnect()
        await gateway.stop()


# --------------------------------------------------------------------- OB12 与事件 id 策略

async def test_ob12_mode():
    gateway = await _start(protocol="onebot12", self_identity=IDENTITY)
    transport = await _ws_transport(gateway)
    try:
        actions = await transport.request("get_supported_actions")
        assert actions["ok"], actions
        assert "send_message" in actions["data"]["actions"]
        assert "get_version" in actions["data"]["actions"]

        version = await transport.request("get_version")
        assert version["ok"]
        assert version["data"]["impl_name"] == "reference-bridge"
        assert version["data"]["protocol_version"] == "v12.0.0"

        assert await gateway.wait_for_client()
        event = gateway.make_message_event(detail_type="group", group_id="556677", user_id="999111",
                                           message_segments=[{"type": "text", "data": {"text": "ob12 event"}}],
                                           message_id="m-1")
        assert await gateway.push_event(event)
        frame = await transport.receive(timeout=5)
        assert frame["type"] == "message"
        assert frame["detail_type"] == "group"
        assert frame["self"]["platform"] == "qq"          # OB12 路由字段：self.platform / self.user_id
        assert frame["self"]["user_id"] == "100200300"
        assert isinstance(frame["group_id"], str)          # OB12 id 全部字符串
        assert isinstance(frame["message_id"], str)
        assert "event_id" in frame                         # event_id_mode=stable（默认）

        res = await transport.request("send_message", {"detail_type": "group", "group_id": "556677",
                                                        "message": [{"type": "text", "data": {"text": "x"}}]})
        assert res["ok"] and isinstance(res["data"]["message_id"], str)
        assert gateway.sent_messages[0]["action"] == "send_message"
    finally:
        await transport.disconnect()
        await gateway.stop()


async def test_event_id_mode_none_has_no_event_id():
    gateway = await _start(event_id_mode="none", self_identity=IDENTITY)
    transport = await _ws_transport(gateway)
    try:
        assert await gateway.wait_for_client()
        assert await gateway.push_event(gateway.make_message_event(detail_type="private", user_id=999111))
        frame = await transport.receive(timeout=5)
        assert "event_id" not in frame  # OB11 路径：事件无统一 id，去重走 message_id
        assert frame["post_type"] == "message"
    finally:
        await transport.disconnect()
        await gateway.stop()


async def test_single_connection_replacement():
    gateway = await _start(self_identity=IDENTITY)
    try:
        first = await websockets.connect("ws://127.0.0.1:%d" % gateway.actual_port)
        assert await gateway.wait_for_client()
        assert gateway.connection_count == 1
        second = await websockets.connect("ws://127.0.0.1:%d" % gateway.actual_port)
        assert await gateway.wait_for_client()
        assert gateway.connection_count == 2  # 新连接顶替旧连接（单连接守卫，模拟 NapCat）
        await _wait_closed(first)

        assert await gateway.push_event(gateway.make_message_event(detail_type="private", user_id=1))
        raw = await asyncio.wait_for(second.recv(), 5)
        assert json.loads(raw)["post_type"] == "message"
        await second.close()
    finally:
        await gateway.stop()


# --------------------------------------------------------------------- Webhook + HTTP

async def test_http_action_endpoint():
    gateway = await _start(enable_http=True)
    poster = aiohttp_poster()
    transport = HTTPTransport("http://127.0.0.1:%d" % gateway.actual_http_port, poster=poster)
    try:
        assert await transport.connect()
        version = await transport.request("get_version_info", {})
        assert version["ok"], version
        assert version["data"]["impl_name"] == "reference-bridge"

        segments = [{"type": "text", "data": {"text": "http send"}}]
        sent = await transport.request("send_group_msg", {"group_id": 42, "message": segments})
        assert sent["ok"]
        assert gateway.sent_messages[0]["action"] == "send_group_msg"
        assert gateway.sent_messages[0]["message"] == segments

        failed = await transport.request("cook_dinner")
        assert not failed["ok"]
        assert "10003" in failed["error"]
    finally:
        await poster.aclose()
        await gateway.stop()


async def test_post_event_to_webhook():
    gateway = await _start(self_identity=IDENTITY)
    received = []

    async def webhook_handler(request):
        received.append(await request.json())
        return web.Response(status=200)

    app = web.Application()
    app.router.add_post("/webhook", webhook_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # noqa: SLF001 - 取自动分配端口（仓库既有写法）
    try:
        event = gateway.make_message_event(detail_type="group", group_id=7, user_id=8,
                                           message_segments=[{"type": "text", "data": {"text": "webhook leg"}}])
        assert await gateway.post_event("http://127.0.0.1:%d/webhook" % port, event)
        await _wait_for(lambda: len(received) > 0)
        assert received[0]["message_type"] == "group"
        assert received[0]["message"][0]["data"]["text"] == "webhook leg"
        assert "echo" not in received[0]
    finally:
        await runner.cleanup()
        await gateway.stop()


# --------------------------------------------------------------------- 反向 WS（夹具作为客户端）

async def test_reverse_ws_gateway_connects_out():
    gateway = await _start(protocol="onebot12", self_identity=IDENTITY)
    received = []

    async def flowerie_side(ws):  # stand-in：Flowerie 侧的反向 WS 服务端
        await ws.send(json.dumps({"action": "get_version", "params": {}, "echo": "probe-1"}))
        async for message in ws:
            received.append(json.loads(message))

    server = await websockets.serve(flowerie_side, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        assert await gateway.connect_reverse("ws://127.0.0.1:%d/" % port)
        event = gateway.make_message_event(detail_type="group", group_id="1", user_id="2",
                                           message_segments=[{"type": "text", "data": {"text": "reverse leg"}}])
        assert await gateway.push_event(event)
        await _wait_for(lambda: len(received) >= 2)

        # 响应与事件的到达顺序不保证，按 echo 标识检索
        response = next(frame for frame in received if frame.get("echo") == "probe-1")
        pushed = next(frame for frame in received if "echo" not in frame)
        assert response["echo"] == "probe-1"              # 反向连接上动作回执按 echo 配对
        assert response["status"] == "ok"
        assert response["data"]["impl_name"] == "reference-bridge"
        assert "echo" not in pushed                       # 事件上报不带 echo
        assert pushed["self"]["platform"] == "qq"
        assert pushed["detail_type"] == "group"
    finally:
        await gateway.disconnect_reverse()
        server.close()
        await server.wait_closed()
        await gateway.stop()


# --------------------------------------------------------------------- 多账号夹具

async def test_two_gateways_no_crosstalk():
    gateway_a = await _start(self_identity={"platform": "qq", "user_id": 100200300})
    gateway_b = await _start(self_identity={"platform": "qq", "user_id": 999888777})
    transport_a = await _ws_transport(gateway_a)
    transport_b = await _ws_transport(gateway_b)
    try:
        assert await gateway_a.wait_for_client()
        assert await gateway_b.wait_for_client()
        assert await gateway_a.push_event(gateway_a.make_message_event(
            detail_type="group", group_id=100, user_id=1,
            message_segments=[{"type": "text", "data": {"text": "A"}}]))
        assert await gateway_b.push_event(gateway_b.make_message_event(
            detail_type="group", group_id=200, user_id=2,
            message_segments=[{"type": "text", "data": {"text": "B"}}]))

        frame_a = await transport_a.receive(timeout=5)
        frame_b = await transport_b.receive(timeout=5)
        assert frame_a["group_id"] == 100
        assert frame_b["group_id"] == 200

        login_a = await transport_a.request("get_login_info")
        login_b = await transport_b.request("get_login_info")
        assert login_a["data"]["user_id"] == 100200300
        assert login_b["data"]["user_id"] == 999888777
    finally:
        await transport_a.disconnect()
        await transport_b.disconnect()
        await gateway_a.stop()
        await gateway_b.stop()
