"""Webhook 事件接收端测试（src/transport/webhook_ingress.py）。

覆盖 design.md §4 的 http_webhook 入站契约 + w8-stage6 缺陷 A 的接收端：
- 路由四路优先级：URL path 前缀 > token > OB12 self 身份 > OB11 self_id；
- 未路由 404 / 非法 JSON 400 / ingest 拒绝 200(ok=false)；
- 单账号处理异常隔离（ingest 抛异常不拖停接收端）；
- 统计计数（requests/accepted/rejected）真实可读。

全部 [FIXTURE] 级：本机回环 asyncio start_server + 内存连接，无真网关。
真机 webhook 联调 BLOCKED BY EXTERNAL DEPENDENCY（见 docs/3.0/acceptance.md）。
"""

import asyncio
import json

import pytest

from src.transport.universal_connections import UniversalConnection, UniversalConnectionManager
from src.transport.webhook_ingress import WebhookIngressServer


def _ob12_event(uid: str, mid: str) -> bytes:
    return json.dumps({
        "type": "message", "detail_type": "group",
        "self": {"platform": "feishu", "user_id": uid},
        "message_id": mid,
        "message": [{"type": "text", "data": {"text": "hello"}}],
    }).encode("utf-8")


def _ob11_event(self_id: int, mid: str) -> bytes:
    return json.dumps({
        "post_type": "message", "message_type": "group",
        "self_id": self_id, "user_id": 20001, "group_id": 70001,
        "message_id": mid, "raw_message": "hello",
    }).encode("utf-8")


async def _post(port: int, body: bytes, path: str = "/", headers: dict = None) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    extra = "".join("%s: %s\r\n" % (k, v) for k, v in (headers or {}).items())
    head = ("POST %s HTTP/1.1\r\nContent-Type: application/json\r\n%s"
            "Content-Length: %d\r\n\r\n" % (path, extra, len(body))).encode("utf-8")
    writer.write(head + body)
    await writer.drain()
    resp = await reader.read(400)
    writer.close()
    return resp


@pytest.fixture
async def stack():
    """双 OB12 + 一 OB11 webhook 连接 + 接收端（path 路由表注入）。"""
    manager = UniversalConnectionManager()
    received: list = []

    async def on_event(account_id, frame):
        received.append((account_id, frame.get("message_id")))

    conns = {}
    for account_id, uid in (("acc_a", "bot-001"), ("acc_b", "bot-002")):
        conn = UniversalConnection(
            account_id, "http_webhook", "onebot12",
            {"url": "http://127.0.0.1:1"}, on_event)
        conn.self_identity = {"platform": "feishu", "user_id": uid}
        await manager.register(conn)
        conn._set_state("online")   # noqa: SLF001 - 测试直接置态，不经 run()
        conns[account_id] = conn
    server = WebhookIngressServer(
        manager, routes_by_path={"/hook/a": "acc_a"}, port=0)
    await server.start()
    try:
        yield server, received, conns
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_route_by_path_prefix(stack):
    """优先级最高：URL path 前缀路由到指定账号（与事件 self 无关）。"""
    server, received, _ = stack
    resp = await _post(server.actual_port, _ob12_event("bot-002", "m1"), "/hook/a/")
    assert b'"ok": true' in resp
    assert received[-1] == ("acc_a", "m1")   # path 覆盖 self（self 是 bot-002）


@pytest.mark.asyncio
async def test_route_by_ob12_self(stack):
    """无 path 匹配时按 OB12 self 平台+用户身份路由。"""
    server, received, _ = stack
    resp = await _post(server.actual_port, _ob12_event("bot-002", "m2"))
    assert b'"ok": true' in resp
    assert received[-1] == ("acc_b", "m2")


@pytest.mark.asyncio
async def test_route_by_token():
    """token 路由：注入 token_resolver 后按 path 首段解析账号（无 self 时）。"""
    manager = UniversalConnectionManager()
    received: list = []

    async def on_event(account_id, frame):
        received.append((account_id, frame.get("message_id")))

    conn = UniversalConnection(
        "acc_t", "http_webhook", "onebot12",
        {"url": "http://127.0.0.1:1"}, on_event)
    await manager.register(conn)
    conn._set_state("online")   # noqa: SLF001
    server = WebhookIngressServer(
        manager, token_resolver=lambda t: "acc_t" if t == "tok-1" else None, port=0)
    await server.start()
    try:
        body = json.dumps({"type": "message", "message_id": "m3"}).encode()
        resp = await _post(server.actual_port, body, "/tok-1/")
        assert b'"ok": true' in resp
        assert received[-1] == ("acc_t", "m3")
        # 错误 token 且无 self → 未路由
        resp2 = await _post(server.actual_port, body, "/tok-other/")
        assert b"account not routed" in resp2
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_route_by_ob11_self_id():
    """OB11 事件无 self 平台字段：按 self_id 匹配已装配连接身份。"""
    manager = UniversalConnectionManager()
    received: list = []

    async def on_event(account_id, frame):
        received.append((account_id, frame.get("message_id")))

    conn = UniversalConnection(
        "acc_qq", "http_webhook", "onebot11",
        {"url": "http://127.0.0.1:1"}, on_event)
    conn.self_identity = {"platform": "qq", "user_id": "10001"}
    await manager.register(conn)
    conn._set_state("online")   # noqa: SLF001
    server = WebhookIngressServer(manager, port=0)
    await server.start()
    try:
        resp = await _post(server.actual_port, _ob11_event(10001, "m4"))
        assert b'"ok": true' in resp
        assert received[-1] == ("acc_qq", "m4")
        # self_id 不匹配 → 未路由
        resp2 = await _post(server.actual_port, _ob11_event(99999, "m5"))
        assert b"account not routed" in resp2
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_unrouted_and_invalid_json(stack):
    """未路由 404 / 非法 JSON 400，均计入 rejected 且不喂 ingest。"""
    server, received, _ = stack
    before = len(received)
    resp = await _post(server.actual_port,
                       b'{"type":"message","self":{"platform":"unknown"}}')
    assert b"account not routed" in resp
    resp2 = await _post(server.actual_port, b"{not json")
    assert b"invalid json body" in resp2
    assert len(received) == before          # 两次失败都没有投递
    assert server.rejected == 2


@pytest.mark.asyncio
async def test_ingest_exception_isolated():
    """on_event 抛异常时：UniversalConnection 的单账号隔离吞掉异常，
    ingest_event 仍返回 True（设计语义：隔离不变式），接收端不崩、
    计数 accepted=1、后续请求照常——验证接收端视角不感知内部异常。"""
    manager = UniversalConnectionManager()

    async def bad_on_event(account_id, frame):
        raise RuntimeError("boom")

    conn = UniversalConnection(
        "acc_x", "http_webhook", "onebot12",
        {"url": "http://127.0.0.1:1"}, bad_on_event)
    conn.self_identity = {"platform": "feishu", "user_id": "bot-x"}
    await manager.register(conn)
    conn._set_state("online")   # noqa: SLF001
    server = WebhookIngressServer(manager, port=0)
    await server.start()
    try:
        resp = await _post(server.actual_port, _ob12_event("bot-x", "m6"))
        assert b'"ok": true' in resp          # 接收端正常应答
        assert server.accepted == 1           # 隔离语义：连接层吞异常
        assert server.rejected == 0
        # 后续请求照常（接收端未因内部异常卡死）
        resp2 = await _post(server.actual_port, _ob12_event("bot-x", "m7"))
        assert b'"ok": true' in resp2
        assert server.accepted == 2
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_method_not_allowed(stack):
    """GET 拒绝 405。"""
    server, _, _ = stack
    reader, writer = await asyncio.open_connection("127.0.0.1", server.actual_port)
    writer.write(b"GET / HTTP/1.1\r\n\r\n")
    await writer.drain()
    resp = await reader.read(200)
    writer.close()
    assert b"405" in resp.split(b"\r\n")[0]


@pytest.mark.asyncio
async def test_counters_and_idempotent_start(stack):
    """统计计数真实；重复 start 幂等（不二次监听）。"""
    server, _, _ = stack
    before = server.requests
    await _post(server.actual_port, _ob12_event("bot-001", "m7"))
    assert server.requests == before + 1
    assert server.accepted >= 1
    port_before = server.actual_port
    await server.start()                      # 幂等
    assert server.actual_port == port_before


@pytest.mark.asyncio
async def test_actual_port_none_before_start():
    """未启动时 actual_port=None（可观测性契约）。"""
    manager = UniversalConnectionManager()
    server = WebhookIngressServer(manager, port=0)
    assert server.actual_port is None


@pytest.mark.asyncio
async def test_route_priority_path_beats_token_and_self():
    """完整优先级一次断言：path > token > self（同一 path 下三者指向不同账号）。"""
    manager = UniversalConnectionManager()
    received: list = []

    async def on_event(account_id, frame):
        received.append(account_id)

    for account_id, uid in (("by_path", "u1"), ("by_token", "u2"), ("by_self", "u3")):
        conn = UniversalConnection(
            account_id, "http_webhook", "onebot12",
            {"url": "http://127.0.0.1:1"}, on_event)
        conn.self_identity = {"platform": "feishu", "user_id": uid}
        await manager.register(conn)
        conn._set_state("online")   # noqa: SLF001
    routes = {"/shared": "by_path"}
    tokens = {"shared": "by_token", "hook-token": "by_token"}
    server = WebhookIngressServer(
        manager, token_resolver=lambda t: tokens.get(t),
        routes_by_path=routes, port=0)
    await server.start()
    try:
        # path 路由仍需有效 token；通过校验后 path 优先于 token/self
        resp = await _post(server.actual_port,
                           _ob12_event("u3", "m8"), "/shared",
                           headers={"X-Webhook-Token": "hook-token"})
        assert b'"ok": true' in resp
        assert received[-1] == "by_path"
        # 无 token 访问已注册 path 路由 → 401（防路由表绕过）
        denied = await _post(server.actual_port, _ob12_event("u3", "m9"), "/shared")
        assert b"401 Unauthorized" in denied
    finally:
        await server.stop()
