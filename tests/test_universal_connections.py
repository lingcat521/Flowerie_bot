"""universal_connections 验收测试（design.md §4 / §8 验收项 2、3）。

做法：**进程内假网关**（``asyncio.start_server``，说 JSON-lines）模拟 OneBot 协议端——
收到带 echo 的 action 帧回响应，可主动推事件帧、可踢连接；UniversalConnection 通过
注入的假 connector（原生 TCP 包装成 send/recv/close 的 ConnectionLike）复用
``WebSocketTransport`` 的全部传输语义。全程 loopback，不联网、不需要 websockets。
证据等级：[FIXTURE]（进程内回环网关）。
"""
import asyncio
import json
import time
from urllib.parse import urlsplit

import pytest

from src.transport.transports import ReconnectPolicy
from src.transport.universal_connections import UniversalConnection, UniversalConnectionManager


# ---------------------------------------------------------------- 假网关
class _TcpConnection:
    """把 TCP 流包装成 WebSocketTransport 要求的 ConnectionLike（send/recv/close）。"""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self._writer = writer

    async def send(self, text: str) -> None:
        self._writer.write((text + "\n").encode())
        await self._writer.drain()

    async def recv(self) -> str:
        line = await self._reader.readline()
        if not line:
            raise ConnectionResetError("gateway closed")
        return line.decode()

    async def close(self) -> None:
        self._writer.close()


class FakeGateway:
    """进程内 JSON-lines 假网关：echo 配对响应 + 主动推事件 + 踢连接。"""

    def __init__(self) -> None:
        self.server: asyncio.AbstractServer | None = None
        self.writers: list[asyncio.StreamWriter] = []
        self.actions: list[dict] = []
        self.connects = 0

    async def start(self) -> "FakeGateway":
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return self

    @property
    def port(self) -> int:
        assert self.server is not None
        return self.server.sockets[0].getsockname()[1]

    @property
    def url(self) -> str:
        return "ws://127.0.0.1:%d/ws" % self.port

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connects += 1
        self.writers.append(writer)
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                try:
                    frame = json.loads(line.decode())
                except ValueError:
                    continue
                self.actions.append(frame)
                if frame.get("action") and frame.get("echo") is not None:
                    resp = {
                        "action": frame["action"],
                        "echo": frame["echo"],
                        "status": "ok",
                        "retcode": 0,
                        "data": {"message_id": 42, "reply_to": frame["action"]},
                    }
                    writer.write((json.dumps(resp) + "\n").encode())
                    await writer.drain()
        except Exception:  # noqa: BLE001 - 客户端断开等，测伪服务器不抛
            pass
        finally:
            if writer in self.writers:
                self.writers.remove(writer)
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass

    async def push_event(self, frame: dict) -> None:
        for writer in list(self.writers):
            try:
                writer.write((json.dumps(frame, ensure_ascii=False) + "\n").encode())
                await writer.drain()
            except Exception:  # noqa: BLE001
                pass

    async def kick(self) -> None:
        for writer in list(self.writers):
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass
        self.writers.clear()

    async def stop(self) -> None:
        for writer in list(self.writers):
            writer.close()
        self.writers.clear()
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()


def tcp_connector(record: list | None = None):
    """假 WS connector：解析 ws://host:port 路径，开真 TCP 回环连接。"""

    async def _connect(url: str, headers: dict | None = None) -> _TcpConnection:
        parts = urlsplit(url)
        host = parts.hostname or "127.0.0.1"
        port = parts.port or 80
        if record is not None:
            record.append({"url": url, "headers": dict(headers or {})})
        reader, writer = await asyncio.open_connection(host, port)
        return _TcpConnection(reader, writer)

    return _connect


async def _wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.01)
    return True


@pytest.fixture
async def gateway_factory():
    """每个测试按需创建互不干扰的假网关（双账号隔离测试的关键）。"""
    made: list[FakeGateway] = []

    async def _make() -> FakeGateway:
        gw = FakeGateway()
        await gw.start()
        made.append(gw)
        return gw

    yield _make
    for gw in made:
        await gw.stop()


def _make_conn(gateway_url: str, on_event, *, account_id: str = "acc_a", **kwargs):
    defaults = dict(
        account_id=account_id,
        transport_kind="forward_ws",
        protocol="onebot11",
        params={"url": gateway_url},
        on_event=on_event,
        connector=tcp_connector(),
        reconnect_policy=ReconnectPolicy(attempts=3, base_delay=0.01, max_delay=0.05),
        degraded_retry_delay=0.02,
    )
    defaults.update(kwargs)
    return UniversalConnection(**defaults)


async def _gather(*tasks):
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


# ---------------------------------------------------------------- 构造期校验
def test_rejects_plaintoken_and_bad_kind():
    on_event = lambda a, f: None  # noqa: E731
    with pytest.raises(ValueError, match="明文凭据"):
        UniversalConnection("acc_a", "forward_ws", "onebot11",
                            {"url": "ws://127.0.0.1:1", "access_token": "plaintext"}, on_event)
    with pytest.raises(ValueError, match="auth_ref"):
        UniversalConnection("acc_a", "forward_ws", "onebot11",
                            {"url": "ws://127.0.0.1:1", "token": "x"}, on_event)
    with pytest.raises(ValueError, match="Authorization"):
        UniversalConnection("acc_a", "http_webhook", "onebot11",
                            {"url": "http://127.0.0.1:1", "headers": {"Authorization": "Bearer x"}},
                            on_event)
    with pytest.raises(ValueError, match="ws://"):
        UniversalConnection("acc_a", "forward_ws", "onebot11", {"url": "http://127.0.0.1:1"}, on_event)
    with pytest.raises(ValueError, match="protocol"):
        UniversalConnection("acc_a", "forward_ws", "telegram", {"url": "ws://127.0.0.1:1"}, on_event)
    with pytest.raises(ValueError, match="reverse_ws|transport_kind"):
        UniversalConnection("acc_a", "reverse_ws", "onebot11", {"url": "ws://127.0.0.1:1"}, on_event)
    with pytest.raises(ValueError, match="url"):
        UniversalConnection("acc_a", "forward_ws", "onebot11", {}, on_event)


def test_status_dict_initial():
    conn = UniversalConnection("acc_a", "http_webhook", "onebot12",
                               {"url": "http://gw.example/api", "auth_ref": "ref_1"},
                               lambda a, f: None)
    status = conn.status_dict()
    assert status["state"] == "offline"
    assert status["transport_kind"] == "http_webhook"
    assert status["protocol"] == "onebot12"
    assert status["url"] == "http://gw.example/api"
    assert status["self_identity"] == {}


# ---------------------------------------------------------------- forward_ws
async def test_forward_ws_event_inbound_and_request(gateway_factory):
    gateway = await gateway_factory()
    events: list[tuple] = []
    states: list[tuple] = []
    conn = _make_conn(gateway.url,
                      lambda aid, frame: events.append((aid, frame)),
                      on_state=lambda aid, new, old: states.append((aid, new, old)))
    task = asyncio.ensure_future(conn.run())
    try:
        assert await conn.wait_state("online"), "forward_ws 应连上假网关"
        await gateway.push_event({"post_type": "message", "message_type": "group",
                                  "raw_message": "hi", "self_id": "10001"})
        assert await _wait_until(lambda: events), "事件应入站到 on_event"
        assert events[0][0] == "acc_a"
        assert events[0][1]["raw_message"] == "hi"

        resp = await conn.request("get_login_info", {"no_cache": True})
        assert resp["ok"] is True
        assert resp["data"]["reply_to"] == "get_login_info"
        assert gateway.actions[-1]["action"] == "get_login_info"
        assert gateway.actions[-1]["echo"]

        # 带 echo 的响应帧不应进入事件回调
        assert all("raw_message" in f or "post_type" in f for _, f in events)
        assert ("acc_a", "connecting", "offline") in states
        assert ("acc_a", "online", "connecting") in states
    finally:
        await conn.stop()
        await _gather(task)
    assert conn.state == "offline"


async def test_forward_ws_reconnect_after_kick(gateway_factory):
    gateway = await gateway_factory()
    events: list[dict] = []
    conn = _make_conn(gateway.url, lambda aid, frame: events.append(frame),
                      reconnect_policy=ReconnectPolicy(attempts=5, base_delay=0.02, max_delay=0.05))
    task = asyncio.ensure_future(conn.run())
    try:
        assert await conn.wait_state("online")
        await gateway.push_event({"post_type": "notice", "notice_type": "ping"})
        assert await _wait_until(lambda: events)
        connects_before = gateway.connects

        await gateway.kick()
        # 掉线后应自动重连成功：先等新的 TCP 连接建立，再等状态回到 online
        assert await _wait_until(lambda: gateway.connects >= connects_before + 1, timeout=10), \
            "踢线后应建立新的 TCP 连接"
        assert await conn.wait_state("online", timeout=10), "重连后应回到 online"

        await gateway.push_event({"post_type": "notice", "notice_type": "pong"})
        assert await _wait_until(lambda: len(events) >= 2), "重连后事件应继续入站"
        assert events[-1]["notice_type"] == "pong"
    finally:
        await conn.stop()
        await _gather(task)


async def test_degraded_isolation_dispatch(gateway_factory):
    """重连耗尽 -> degraded；同时账号 B 收发不受影响。"""
    gw_a = await gateway_factory()
    gw_b = await gateway_factory()
    connect_calls = {"n": 0}

    async def flaky_connector(url, headers=None):
        if connect_calls["n"] > 0:
            raise ConnectionRefusedError("gateway down")
        connect_calls["n"] += 1
        return await tcp_connector()(url, headers)

    conn_a = _make_conn(gw_a.url, lambda aid, frame: None, account_id="acc_a",
                        connector=flaky_connector,
                        reconnect_policy=ReconnectPolicy(attempts=2, base_delay=0.01, max_delay=0.02))
    events_b: list[dict] = []
    conn_b = _make_conn(gw_b.url, lambda aid, frame: events_b.append(frame), account_id="acc_b")
    manager = UniversalConnectionManager()
    await manager.register(conn_a)
    await manager.register(conn_b)
    await manager.start_all()
    try:
        assert await conn_a.wait_state("online")
        assert await conn_b.wait_state("online")
        await gw_a.kick()
        assert await conn_a.wait_state("degraded", timeout=10)
        assert conn_b.state == "online"
        resp_b = await manager.dispatch_action("acc_b", "get_login_info")
        assert resp_b["ok"] is True
        await gw_b.push_event({"post_type": "message", "raw_message": "b-only"})
        assert await _wait_until(lambda: events_b)
        # degraded 账号的动作路由返回结构化错误，不抛异常
        # （连接在 degraded 后仍周期性重试，dispatch 时可能正处 connecting 窗口，
        #   只要不是 online 就必须返回错误）
        resp_a = await manager.dispatch_action("acc_a", "send_msg", {"message": "x"})
        assert resp_a["ok"] is False
        assert "not online" in resp_a["error"]
    finally:
        await manager.stop_all()


async def test_unregister_isolation(gateway_factory):
    gw_a = await gateway_factory()
    gw_b = await gateway_factory()
    events_b: list[dict] = []
    conn_a = _make_conn(gw_a.url, lambda aid, frame: None, account_id="acc_a")
    conn_b = _make_conn(gw_b.url, lambda aid, frame: events_b.append(frame), account_id="acc_b")
    manager = UniversalConnectionManager()
    await manager.register(conn_a)
    await manager.register(conn_b)
    await manager.start_all()
    try:
        assert await conn_a.wait_state("online")
        assert await conn_b.wait_state("online")
        await manager.unregister("acc_a")
        assert manager.status("acc_a") is None
        assert "acc_a" not in manager.list_online()
        resp = await manager.dispatch_action("acc_a", "get_login_info")
        assert resp["ok"] is False
        assert "not registered" in resp["error"]
        # 账号 B 收发不受影响
        assert "acc_b" in manager.list_online()
        assert (await manager.dispatch_action("acc_b", "get_login_info"))["ok"] is True
        await gw_b.push_event({"post_type": "notice", "notice_type": "x"})
        assert await _wait_until(lambda: events_b)
    finally:
        await manager.stop_all()


async def test_dispatch_offline_and_unregistered_returns_error_not_raise(gateway_factory):
    gateway = await gateway_factory()
    conn = _make_conn(gateway.url, lambda aid, frame: None, account_id="acc_x")
    manager = UniversalConnectionManager()
    await manager.register(conn)
    # 未启动 -> 离线：结构化错误，不抛异常
    resp = await manager.dispatch_action("acc_x", "get_login_info")
    assert resp["ok"] is False
    assert "offline" in resp["error"]
    # 直接 request 未启动的连接也是结构化错误
    direct = await conn.request("get_login_info")
    assert direct["ok"] is False
    # 未注册账号
    resp = await manager.dispatch_action("acc_missing", "get_login_info")
    assert resp["ok"] is False
    assert "not registered" in resp["error"]


async def test_on_event_exception_does_not_kill_connection(gateway_factory):
    gateway = await gateway_factory()

    def bad_callback(aid, frame):
        raise RuntimeError("boom")

    conn = _make_conn(gateway.url, bad_callback)
    task = asyncio.ensure_future(conn.run())
    try:
        assert await conn.wait_state("online")
        await gateway.push_event({"post_type": "message", "raw_message": "hi"})
        await asyncio.sleep(0.1)
        assert conn.state == "online", "回调异常不应拖停连接"
        resp = await conn.request("get_login_info")
        assert resp["ok"] is True
    finally:
        await conn.stop()
        await _gather(task)


async def test_ws_headers_and_auth_ref_injected_into_connector(gateway_factory):
    gateway = await gateway_factory()
    seen: list[dict] = []

    async def recording_connector(url, headers=None):
        seen.append(dict(headers or {}))
        return await tcp_connector()(url, headers)

    conn = _make_conn(gateway.url, lambda aid, frame: None,
                      connector=recording_connector,
                      params={"url": gateway.url, "headers": {"X-Flowerie": "1"}, "auth_ref": "ref_x"},
                      secret_resolver=lambda ref: {"ref_x": "sekret"}.get(ref))
    task = asyncio.ensure_future(conn.run())
    try:
        assert await conn.wait_state("online")
        assert seen, "connector 应被调用"
        assert seen[-1].get("Authorization") == "Bearer sekret", "auth_ref 应解析成 Bearer 头"
        assert seen[-1].get("X-Flowerie") == "1", "静态 headers 应被合并"
    finally:
        await conn.stop()
        await _gather(task)


async def test_unresolved_auth_ref_connects_without_token_and_warns(gateway_factory):
    gateway = await gateway_factory()
    seen: list[dict] = []
    conn = _make_conn(gateway.url, lambda aid, frame: None,
                      connector=tcp_connector(seen),
                      params={"url": gateway.url, "auth_ref": "ref_y"})
    task = asyncio.ensure_future(conn.run())
    try:
        assert await conn.wait_state("online")
        assert seen[-1]["headers"] == {}, "无 resolver 时应无鉴权头地连出（降级而非崩溃）"
    finally:
        await conn.stop()
        await _gather(task)


# ---------------------------------------------------------------- http_webhook
async def test_http_webhook_ingest_event_and_action_outbound():
    posted: list[dict] = []

    async def fake_poster(url, json=None, headers=None, timeout=10.0):
        posted.append({"url": url, "json": json, "headers": dict(headers or {})})
        # 注意：参数 json 遮蔽模块名，响应体用字面量构造
        return 200, '{"status": "ok", "retcode": 0, "data": {"message_id": 7}}'

    events: list[tuple] = []
    conn = UniversalConnection(
        account_id="acc_h",
        transport_kind="http_webhook",
        protocol="onebot12",
        params={"url": "http://gw.example/api", "headers": {"X-Flowerie": "1"}, "auth_ref": "ref_1"},
        on_event=lambda aid, frame: events.append((aid, frame)),
        poster=fake_poster,
        secret_resolver=lambda ref: {"ref_1": "tok-abc"}.get(ref),
    )
    # OB12 事件：带 self 身份
    assert await conn.ingest_event({
        "type": "message", "detail_type": "private",
        "self": {"platform": "qq", "user_id": "123"},
        "message": [{"type": "text", "data": {"text": "hi"}}],
    })
    assert events[0][0] == "acc_h"
    assert events[0][1]["type"] == "message"
    assert conn.self_identity == {"platform": "qq", "user_id": "123"}
    # OB11 事件：无 self
    await conn.ingest_event({"post_type": "message", "message_type": "group"})
    assert len(events) == 2
    # 非法负载：忽略且不抛异常
    assert not await conn.ingest_event("not json {")
    assert not await conn.ingest_event([1, 2, 3])
    assert not await conn.ingest_event("")
    assert len(events) == 2
    # 动作出站：走内部 HTTPTransport（action 拼进路径，transports 既有行为）
    resp = await conn.request("send_message", {"message": "hello"})
    assert resp["ok"] is True
    assert resp["data"]["message_id"] == 7
    assert len(posted) == 1
    assert posted[0]["url"] == "http://gw.example/api/send_message"
    # HTTPTransport 既有行为：action 拼进 URL 路径，body 只装 params
    assert posted[0]["json"] == {"message": "hello"}
    assert posted[0]["headers"]["Authorization"] == "Bearer tok-abc"
    assert posted[0]["headers"]["X-Flowerie"] == "1"


async def test_http_webhook_run_lifecycle():
    posted: list[dict] = []

    async def fake_poster(url, json=None, headers=None, timeout=10.0):
        posted.append({"url": url})
        return 200, '{"status": "ok", "retcode": 0, "data": {}}'

    states: list[tuple] = []
    conn = UniversalConnection("acc_h2", "http_webhook", "onebot11",
                               {"url": "http://gw.example/api"},
                               lambda aid, frame: None,
                               poster=fake_poster,
                               on_state=lambda aid, new, old: states.append((aid, new, old)))
    task = asyncio.ensure_future(conn.run())
    try:
        assert await conn.wait_state("online"), "webhook run 后应 online（HTTP connect 仅校验 base_url）"
        assert ("acc_h2", "online", "connecting") in states
    finally:
        await conn.stop()
        await _gather(task)
    assert conn.state == "offline"


async def test_manager_start_all_single_failure_does_not_block_others(gateway_factory):
    gw_b = await gateway_factory()
    bad = UniversalConnection("acc_bad", "forward_ws", "onebot11",
                              {"url": "ws://127.0.0.1:1/ws"}, lambda aid, frame: None,
                              connector=tcp_connector(),
                              reconnect_policy=ReconnectPolicy(attempts=1, base_delay=0.01))
    conn_b = _make_conn(gw_b.url, lambda aid, frame: None, account_id="acc_b")
    manager = UniversalConnectionManager()
    await manager.register(bad)
    await manager.register(conn_b)
    await manager.start_all()
    try:
        # bad 连不上（端口 1 无网关），但 b 正常上线
        assert await conn_b.wait_state("online")
        assert await bad.wait_state("degraded", timeout=10)
        assert "acc_b" in manager.list_online()
    finally:
        await manager.stop_all()
    assert manager.list_online() == []


async def test_double_stop_is_idempotent(gateway_factory):
    gateway = await gateway_factory()
    conn = _make_conn(gateway.url, lambda aid, frame: None)
    task = asyncio.ensure_future(conn.run())
    assert await conn.wait_state("online")
    await conn.stop()
    await conn.stop()
    await _gather(task)
    assert conn.state == "offline"
