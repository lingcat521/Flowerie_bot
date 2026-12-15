"""第四批审计回归：transport / adapters / identity / main / sender（fix2-transport）。

覆盖 audit4_transport 11 项、audit4_adapters #2/#5/#6/#9/#10/#16、
audit4_runtime #6（webhook_ingress 冲突日志/重复 path）、audit4_services2 sender.py:250。
全部 [FIXTURE]/回环级，不依赖真实协议端。
"""
import asyncio
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def _wait_until(predicate, timeout=2.0, interval=0.01):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return False


# ------------------------------------------------------------------ transport #1

async def test_forward_ws_event_processing_does_not_block_echo(monkeypatch):
    """事件处理中经 Sender → OneBotWSChannel 发 action，echo 由读取循环立即回执。"""
    import src.transport.ws_forward_client as wf
    from src.services.sender import Sender

    class FakeWS:
        def __init__(self, initial):
            self.incoming = asyncio.Queue()
            self.incoming.put_nowait(initial)
            self.sent_frames = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            return await self.incoming.get()

        async def send(self, text):
            frame = json.loads(text)
            self.sent_frames.append(frame)
            if frame.get("action") == "send_group_msg":
                self.incoming.put_nowait({
                    "status": "ok", "retcode": 0,
                    "data": {"message_id": 4242}, "echo": frame["echo"],
                })

        async def close(self, *args, **kwargs):
            pass

    fake_ws = FakeWS({
        "post_type": "message", "message_type": "group",
        "group_id": 100, "user_id": 200, "message_id": 1,
        "raw_message": "hello", "time": 1,
    })
    config = SimpleNamespace(
        NAPCAT_WS_URL="ws://fake/ws", NAPCAT_ACCESS_TOKEN="",
        NAPCAT_WS_AUTH_MODE="header", EVENT_PROCESS_TIMEOUT=5,
        QQ_PROTOCOL="onebot", SEND_VIA_WS="auto",
        HTTP_API_BASE="http://127.0.0.1:9", MAX_REPLY_LENGTH=40,
    )
    result = {}
    processed = asyncio.Event()

    class Router:
        global_state = SimpleNamespace(ws_connected=False)
        process_semaphore = asyncio.Semaphore(1)

        async def process_event(self, data):
            res = await sender.send_group_message(100, "reply", retries=0)
            result["send_ok"] = res
            result["during_wait_qsize"] = fake_ws.incoming.qsize()
            processed.set()

    client = wf.NapCatForwardClient(config, Router())
    sender = Sender(config, ws_sender=lambda action, params: client.send_action(
        action, params, timeout=1.0))
    sender._ensure_channel()  # noqa: SLF001 - 断言选择的是 WS 通道

    async def fake_connect(url, **kwargs):
        return fake_ws

    monkeypatch.setattr(wf.websockets, "connect", fake_connect)
    task = asyncio.create_task(client._connect_and_listen())
    try:
        await asyncio.wait_for(processed.wait(), timeout=2.0)
        assert result["send_ok"] is True
        assert result["during_wait_qsize"] == 0, "echo 必须在事件处理等待期间被读取循环消费"
        assert fake_ws.sent_frames[0]["action"] == "send_group_msg"
        assert client._pending == {}
    finally:
        task.cancel()
        try:
            await task
        except BaseException:
            pass


# ------------------------------------------------------------------ transport #2

async def test_ws_server_accepts_query_and_header_token():
    """websockets 17 的 handler 只有 ws.request.path：query / header 两种鉴权都可用。"""
    import websockets
    from websockets.exceptions import ConnectionClosed

    from src.transport.ws_server import WebSocketServer

    port = _free_port()
    config = SimpleNamespace(WS_HOST="127.0.0.1", WS_PORT=port, WS_TOKEN="secret-token",
                             EVENT_PROCESS_TIMEOUT=5)
    state = SimpleNamespace(ws_connected=False)

    class Router:
        global_state = state
        process_semaphore = asyncio.Semaphore(1)

        async def process_event(self, data):
            return None

    server = WebSocketServer(config, Router())
    run_task = asyncio.create_task(server.run())
    try:
        assert await _wait_until(lambda: server._server is not None)
        async with websockets.connect(
                f"ws://127.0.0.1:{port}/?access_token=secret-token", open_timeout=3) as ws:
            await ws.send('{"post_type":"meta_event","meta_event_type":"heartbeat"}')
            await asyncio.sleep(0.05)
            assert ws.state.name == "OPEN"
            assert state.ws_connected is True
        assert await _wait_until(lambda: server.ws is None)

        async with websockets.connect(
                f"ws://127.0.0.1:{port}/", open_timeout=3,
                additional_headers={"Authorization": "Bearer secret-token"}) as ws:
            await ws.send('{"post_type":"meta_event","meta_event_type":"heartbeat"}')
            await asyncio.sleep(0.05)
            assert ws.state.name == "OPEN"
        assert await _wait_until(lambda: server.ws is None)

        # 错误 query token 被 1008 拒绝
        try:
            async with websockets.connect(
                    f"ws://127.0.0.1:{port}/?access_token=wrong", open_timeout=3) as ws:
                await ws.send('{"post_type":"meta_event"}')
                await asyncio.sleep(0.05)
                try:
                    await ws.recv()
                except ConnectionClosed as exc:
                    assert exc.rcvd is not None and exc.rcvd.code == 1008
                else:
                    raise AssertionError("错误 token 应被拒绝")
        except ConnectionClosed as exc:
            assert exc.rcvd is not None and exc.rcvd.code == 1008
    finally:
        await server.shutdown()
        if not run_task.done():
            run_task.cancel()
        try:
            await run_task
        except BaseException:
            pass


# ------------------------------------------------------------------ transport #3

class _FakeResp:
    def __init__(self, status=200, body=None):
        self.status = status
        self._body = body if body is not None else {"status": "ok", "retcode": 0, "data": None}

    async def json(self, content_type=None):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    def __init__(self, body):
        self.calls = []
        self.body = body

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "json": json})
        return _FakeResp(200, self.body)


async def test_onebot_ws_channel_recall_uses_ws_and_checks_envelope():
    from src.services.sender import Sender
    from src.transport.action_channels import OneBotWSChannel, make_action_channel

    config = SimpleNamespace(QQ_PROTOCOL="onebot", SEND_VIA_WS="auto",
                             HTTP_API_BASE="http://127.0.0.1:3000/", MAX_REPLY_LENGTH=40)
    ws_calls = []

    async def ws_sender(action, params):
        ws_calls.append((action, params))
        return {"status": "ok", "retcode": 0, "data": None}

    session = _FakeSession({"status": "failed", "retcode": 100, "message": "no permission"})
    channel = make_action_channel(config, session, ws_sender)
    assert isinstance(channel, OneBotWSChannel)
    assert await channel.recall(12345) is True
    assert ws_calls == [("delete_msg", {"message_id": 12345})]
    assert session.calls == []

    sender = Sender(config, ws_sender=ws_sender)
    sender.session = session
    assert await sender.delete_msg(999, scope="group") is True
    assert ws_calls[-1] == ("delete_msg", {"message_id": 999})
    assert session.calls == []

    # WS 业务失败 → False
    async def ws_fail(action, params):
        return {"status": "failed", "retcode": 100, "message": "no permission"}

    failing = make_action_channel(config, session, ws_fail)
    assert await failing.recall(1) is False


async def test_onebot_http_channel_recall_parses_response_body():
    from src.transport.action_channels import OneBotHTTPChannel

    config = SimpleNamespace(QQ_PROTOCOL="onebot", HTTP_API_BASE="http://127.0.0.1:3000/")
    failed = _FakeSession({"status": "failed", "retcode": 100, "message": "no permission"})
    channel = OneBotHTTPChannel(config, failed)
    assert await channel.recall(1) is False
    assert len(failed.calls) == 1

    ok_session = _FakeSession({"status": "ok", "retcode": 0, "data": None})
    assert await OneBotHTTPChannel(config, ok_session).recall(2) is True


# ------------------------------------------------------------------ transport #4/#5

def test_milky_group_file_upload_uses_user_id_actor_and_caches_pending_file():
    from src.adapters.milky_parser import MilkyEventParser
    from src.core.message_router import MessageRouter

    ev = MilkyEventParser(bot_qq=10001).parse({
        "time": time.time(), "self_id": 10001, "event_type": "group_file_upload",
        "data": {"group_id": 123456, "user_id": 456789, "file_id": "f1",
                 "file_name": "a.zip", "file_size": 2048},
    })
    assert ev.kind == "notice" and ev.notice_kind == "group_upload"
    assert ev.scope == "group"
    assert ev.actor_id == 456789 and ev.group_id == 123456
    assert ev.notice_file["name"] == "a.zip"

    class StubRouter:
        def __init__(self):
            self.config = SimpleNamespace(FILE_PARSE_ENABLED=True,
                                          FILE_PARSE_GROUP_UPLOAD_ENABLED=True)
            self.global_state = SimpleNamespace(pending_files={})

        def _in_whitelist(self, gid):
            return True

        def _prune_pending_files(self):
            MessageRouter._prune_pending_files(self)

    stub = StubRouter()
    MessageRouter._handle_group_upload(stub, ev)
    assert len(stub.global_state.pending_files) == 1


def test_milky_notice_group_scene_peer_id_fields():
    from src.adapters.milky_parser import MilkyEventParser

    parser = MilkyEventParser(bot_qq=10001)
    recall = parser.parse({
        "time": 1, "self_id": 10001, "event_type": "message_recall",
        "data": {"message_scene": "group", "peer_id": 123456, "message_seq": 5,
                 "sender_id": 456789, "operator_id": 1, "display_suffix": ""},
    })
    assert recall.scope == "group" and recall.group_id == 123456
    assert recall.target_id is None, "peer_id 是群号，不能塞进 target_id"
    assert recall.actor_id == 456789 and recall.operator_id == 1

    recall_target = parser.parse({
        "time": 1, "self_id": 10001, "event_type": "message_recall",
        "data": {"message_scene": "group", "peer_id": 123456, "message_seq": 6,
                 "sender_id": 456789, "operator_id": 1, "target_user_id": 222,
                 "display_suffix": ""},
    })
    assert recall_target.group_id == 123456 and recall_target.target_id == 222

    increase = parser.parse({
        "time": 1, "self_id": 10001, "event_type": "group_member_increase",
        "data": {"message_scene": "group", "peer_id": 999, "user_id": 111,
                 "operator_id": 2},
    })
    assert increase.scope == "group" and increase.group_id == 999
    assert increase.actor_id == 111 and increase.target_id is None


# ------------------------------------------------------------------ transport #6/#7

def test_milky_client_event_url_encodes_token_and_checks_parsed_query():
    from urllib.parse import parse_qs, urlsplit

    from src.transport.milky_ws_client import MilkyClient

    router = SimpleNamespace(process_semaphore=asyncio.Semaphore(1),
                             process_event=None)
    token = "a&b#c+d%"
    client = MilkyClient(SimpleNamespace(
        MILKY_EVENT_URL="ws://127.0.0.1:8080/event", MILKY_ACCESS_TOKEN=token), router)
    parts = urlsplit(client._event_url())
    assert parse_qs(parts.query).get("access_token") == [token]
    assert parts.fragment == ""

    # 路径包含 access_token 字样不应误判为已有参数
    client2 = MilkyClient(SimpleNamespace(
        MILKY_EVENT_URL="ws://127.0.0.1:8080/access_token/event",
        MILKY_ACCESS_TOKEN="real-token"), router)
    parts2 = urlsplit(client2._event_url())
    assert parts2.path == "/access_token/event"
    assert parse_qs(parts2.query).get("access_token") == ["real-token"]

    # 其它 query 参数保留；已有 access_token 参数不重复追加
    client3 = MilkyClient(SimpleNamespace(
        MILKY_EVENT_URL="ws://127.0.0.1:8080/event?x=1", MILKY_ACCESS_TOKEN=token), router)
    parts3 = urlsplit(client3._event_url())
    q3 = parse_qs(parts3.query)
    assert q3.get("x") == ["1"] and q3.get("access_token") == [token]
    client4 = MilkyClient(SimpleNamespace(
        MILKY_EVENT_URL="ws://127.0.0.1:8080/event?access_token=old",
        MILKY_ACCESS_TOKEN="new"), router)
    assert client4._event_url() == "ws://127.0.0.1:8080/event?access_token=old"


async def test_milky_client_clean_close_backoff_and_reset(monkeypatch):
    import src.transport.milky_ws_client as mwc
    from src.transport.milky_ws_client import MilkyClient

    class FakeWS:
        def __init__(self, messages=()):
            self._messages = list(messages)

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._messages:
                raise StopAsyncIteration
            return self._messages.pop(0)

        async def close(self):
            pass

    class FakeConn:
        def __init__(self, state, messages=()):
            self.state = state
            self.messages = messages

        async def __aenter__(self):
            self.state["connects"] += 1
            return FakeWS(self.messages)

        async def __aexit__(self, *args):
            return False

    # 1) 对端正常关闭：按 5→10→20 退避，而不是零退避紧密重连
    state = {"connects": 0}
    delays = []
    router = SimpleNamespace(process_semaphore=asyncio.Semaphore(1), process_event=None)
    client = MilkyClient(SimpleNamespace(
        MILKY_EVENT_URL="ws://127.0.0.1:9/event", MILKY_ACCESS_TOKEN=""), router)

    async def fake_sleep(delay):
        delays.append(delay)
        if len(delays) >= 3:
            client._running = False

    monkeypatch.setattr(mwc, "asyncio", SimpleNamespace(
        CancelledError=asyncio.CancelledError, sleep=fake_sleep,
        wait_for=asyncio.wait_for))
    monkeypatch.setattr(mwc.websockets, "connect",
                        lambda url, **kwargs: FakeConn(state))
    await client.run()
    assert state["connects"] == 3
    assert delays == [5, 10, 20]

    # 2) 收到过消息后连接稳定：退避档位归零（两次均从 5 开始）
    state2 = {"connects": 0}
    delays2 = []
    msg = json.dumps({"event_type": "message_receive", "data": {}})

    async def fake_process_event(data):
        return None

    router2 = SimpleNamespace(process_semaphore=asyncio.Semaphore(1),
                              process_event=fake_process_event)
    client2 = MilkyClient(SimpleNamespace(
        MILKY_EVENT_URL="ws://127.0.0.1:9/event", MILKY_ACCESS_TOKEN="",
        EVENT_PROCESS_TIMEOUT=5), router2)

    async def fake_sleep2(delay):
        delays2.append(delay)
        if len(delays2) >= 2:
            client2._running = False

    monkeypatch.setattr(mwc, "asyncio", SimpleNamespace(
        CancelledError=asyncio.CancelledError, sleep=fake_sleep2,
        wait_for=asyncio.wait_for))
    monkeypatch.setattr(mwc.websockets, "connect",
                        lambda url, **kwargs: FakeConn(state2, messages=[msg]))
    await client2.run()
    assert state2["connects"] == 2
    assert delays2 == [5, 5]


# ------------------------------------------------------------------ transport #8

async def test_ws_multi_rebinds_pending_identity_after_binding_added():
    from src.adapters.onebot_parser import OneBotEventParser
    from src.transport.ws_multi_account import MultiAccountWSServer

    class Repo:
        def __init__(self):
            self.binding = None

        def get_binding_by_self(self, platform, user_id):
            if str(user_id) == "10001":
                return self.binding
            return None

    class FakeWS:
        def __init__(self):
            self.request = SimpleNamespace(path="/")
            self.incoming = asyncio.Queue()
            self.sent = []

        def __aiter__(self):
            return self

        async def __anext__(self):
            return await self.incoming.get()

        async def send(self, text):
            frame = json.loads(text)
            self.sent.append(frame)
            if frame.get("action") == "get_login_info":
                self.incoming.put_nowait(json.dumps({
                    "status": "ok", "retcode": 0,
                    "data": {"user_id": 10001, "nickname": "bot"},
                    "echo": frame["echo"],
                }))

        async def close(self, *args, **kwargs):
            pass

    repo = Repo()
    delivered = []

    async def on_event(account_id, ev):
        delivered.append((account_id, ev.message_id))

    server = MultiAccountWSServer(
        "127.0.0.1", 0,
        parser_factory=lambda proto, bot: OneBotEventParser(bot_qq=bot or None),
        on_event=on_event, account_repo=repo,
        auth_token_resolver=None, request_timeout=0.3, drain_timeout=1.0,
    )
    ws = FakeWS()
    handler = asyncio.create_task(server._handler(ws))  # noqa: SLF001
    try:
        ws.incoming.put_nowait(json.dumps({
            "post_type": "message", "message_type": "group", "group_id": 111,
            "user_id": 222, "message_id": 1, "raw_message": "before", "time": 1,
        }))
        assert await _wait_until(lambda: bool(server._connections))
        state = next(iter(server._connections))  # noqa: SLF001
        assert await _wait_until(
            lambda: state.pending_identity == {"platform": "qq", "user_id": "10001"}
            and state.login_probed and len(state.buffer) == 1)
        assert state.account_id is None

        repo.binding = SimpleNamespace(account_id="acc_bound")
        ws.incoming.put_nowait(json.dumps({
            "post_type": "message", "message_type": "group", "group_id": 111,
            "user_id": 222, "message_id": 2, "raw_message": "after", "time": 2,
        }))
        assert await _wait_until(lambda: state.account_id == "acc_bound"
                                 and len(delivered) == 2)
        assert delivered == [("acc_bound", 1), ("acc_bound", 2)]
        stats = server.stats()
        assert stats["unbound_connections"] == 0
        assert stats["buffered_events"] == 0
    finally:
        handler.cancel()
        try:
            await handler
        except BaseException:
            pass


# ------------------------------------------------------------------ transport #9/#11 + runtime #6

async def _http_post(port, path, body: bytes, headers=None):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    extra = "".join("%s: %s\r\n" % (k, v) for k, v in (headers or {}).items())
    head = ("POST %s HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n%s"
            "Content-Length: %d\r\n\r\n" % (path, extra, len(body))).encode()
    writer.write(head + body)
    await writer.drain()
    resp = await reader.read(400)
    writer.close()
    return resp


async def test_webhook_replay_is_deduplicated():
    from src.transport.universal_connections import UniversalConnection, UniversalConnectionManager
    from src.transport.webhook_ingress import WebhookIngressServer

    manager = UniversalConnectionManager()
    delivered = []

    async def on_event(account_id, frame):
        delivered.append((account_id, frame.get("message_id")))

    conn = UniversalConnection("acc_1", "http_webhook", "onebot12",
                               {"url": "http://127.0.0.1:1"}, on_event)
    conn.self_identity = {"platform": "qq", "user_id": "bot-1"}
    await manager.register(conn)
    conn._set_state("online")  # noqa: SLF001
    server = WebhookIngressServer(
        manager, routes_by_path={"/hook/a": "acc_1"}, port=0,
        required_token="tok", request_timeout=1.0)
    await server.start()
    try:
        body = json.dumps({
            "type": "message", "detail_type": "group", "message_id": "m1",
            "group_id": "g1", "user_id": "u1",
            "message": [{"type": "text", "data": {"text": "hi"}}],
        }).encode()
        headers = {"X-Webhook-Token": "tok"}
        first = await _http_post(server.actual_port, "/hook/a", body, headers)
        second = await _http_post(server.actual_port, "/hook/a", body, headers)
        assert b"200 OK" in first and b'"ok": true' in first
        assert b"200 OK" in second and b'"duplicate": true' in second
        assert delivered == [("acc_1", "m1")]
        assert server.accepted == 1
        assert server.duplicates == 1
        assert server.rejected == 0

        # 不同事件仍正常投递
        body2 = json.dumps({
            "type": "message", "detail_type": "group", "message_id": "m2",
            "group_id": "g1", "user_id": "u1",
            "message": [{"type": "text", "data": {"text": "hi2"}}],
        }).encode()
        third = await _http_post(server.actual_port, "/hook/a", body2, headers)
        assert b'"ok": true' in third and b"duplicate" not in third
        assert delivered[-1] == ("acc_1", "m2")
        assert server.accepted == 2

        # 无 message_id/event id 的通知负载按规范化摘要去重
        notice = json.dumps({
            "type": "notice", "detail_type": "group_upload",
            "group_id": "g1", "user_id": "u1",
        }).encode()
        r1 = await _http_post(server.actual_port, "/hook/a", notice, headers)
        r2 = await _http_post(server.actual_port, "/hook/a", notice, headers)
        assert b'"ok": true' in r1 and b'"duplicate": true' in r2
        assert server.duplicates == 2
        assert len(delivered) == 3
    finally:
        await server.stop()


async def test_webhook_run_returns_after_stop():
    from src.transport.universal_connections import UniversalConnectionManager
    from src.transport.webhook_ingress import WebhookIngressServer

    server = WebhookIngressServer(UniversalConnectionManager(), port=0, request_timeout=1.0)
    run_task = asyncio.create_task(server.run())
    try:
        assert await _wait_until(lambda: server.actual_port is not None)
        await server.stop()
        await asyncio.wait_for(run_task, timeout=1.0)
        assert run_task.done()
        assert server.actual_port is None
    finally:
        if not run_task.done():
            run_task.cancel()
            try:
                await run_task
            except BaseException:
                pass


async def test_webhook_path_priority_conflict_and_duplicate_route_logged(caplog):
    from src.transport.universal_connections import UniversalConnection, UniversalConnectionManager
    from src.transport.webhook_ingress import WebhookIngressServer

    caplog.set_level(logging.WARNING, logger="src.transport.webhook_ingress")
    manager = UniversalConnectionManager()
    delivered = []

    async def on_event(account_id, frame):
        delivered.append((account_id, frame.get("message_id")))

    for account_id, uid in (("acc_a", "u1"), ("acc_b", "u2")):
        conn = UniversalConnection(account_id, "http_webhook", "onebot12",
                                   {"url": "http://127.0.0.1:1"}, on_event)
        conn.self_identity = {"platform": "feishu", "user_id": uid}
        await manager.register(conn)
        conn._set_state("online")  # noqa: SLF001
    server = WebhookIngressServer(
        manager, routes_by_path={"/hook/a": "acc_a", "/hook": "acc_a", "hook": "acc_b"},
        port=0, required_token="tok", request_timeout=1.0)
    assert "webhook_ingress_duplicate_path" in caplog.text
    body = json.dumps({
        "type": "message", "detail_type": "group", "message_id": "m3",
        "self": {"platform": "feishu", "user_id": "u2"},
    }).encode()
    await server.start()
    try:
        resp = await _http_post(server.actual_port, "/hook/a", body,
                                {"X-Webhook-Token": "tok"})
        assert b'"ok": true' in resp
        assert delivered[-1] == ("acc_a", "m3"), "path 优先级保持不变"
        assert server.conflicts == 1
        assert "webhook_ingress_path_identity_conflict" in caplog.text
    finally:
        await server.stop()


# ------------------------------------------------------------------ transport #10 main SIGTERM

def test_main_installs_sigterm_handler_and_gracefully_cancels():
    import main as app

    source = (ROOT / "main.py").read_text(encoding="utf-8")
    assert "import signal" in source
    assert "signal.SIGTERM" in source
    assert "loop.add_signal_handler" in source
    assert "sender=sender" in source

    class FakeLoop:
        def __init__(self, fail=False):
            self.fail = fail
            self.added = None
            self.removed = []

        def add_signal_handler(self, sig, callback):
            if self.fail:
                raise NotImplementedError
            self.added = (sig, callback)

        def remove_signal_handler(self, sig):
            self.removed.append(sig)
            return True

    class FakeTask:
        def __init__(self):
            self.cancelled = False

        def done(self):
            return False

        def cancel(self):
            self.cancelled = True
            return True

    loop = FakeLoop()
    task = FakeTask()
    remove = app._install_sigterm_handler(loop, task)
    assert remove is not None and loop.added[0] == signal.SIGTERM
    loop.added[1]()
    assert task.cancelled is True
    remove()
    assert loop.removed == [signal.SIGTERM]
    assert app._install_sigterm_handler(FakeLoop(fail=True), FakeTask()) is None


@pytest.mark.skipif(not hasattr(signal, "SIGTERM") or os.name != "posix",
                    reason="SIGTERM 集成测试仅 POSIX")
def test_sigterm_runs_async_exit_cleanup_in_subprocess():
    script = textwrap.dedent(f"""
        import asyncio, os, signal, sys
        sys.path.insert(0, {str(ROOT)!r})
        import main as app

        started = None
        async def fake_main():
            started.set()
            try:
                await asyncio.sleep(30)
            finally:
                print("CLEANUP_RAN", flush=True)

        async def runner():
            global started
            started = asyncio.Event()
            app._main = fake_main
            task = asyncio.create_task(app.main())
            await asyncio.wait_for(started.wait(), 2)
            os.kill(os.getpid(), signal.SIGTERM)
            try:
                await asyncio.wait_for(task, 3)
            except asyncio.CancelledError:
                pass
            print("DONE", flush=True)

        asyncio.run(runner())
    """)
    proc = subprocess.run([sys.executable, "-c", script], cwd=str(ROOT),
                          capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stderr
    assert "CLEANUP_RAN" in proc.stdout
    assert "DONE" in proc.stdout


# ------------------------------------------------------------------ adapters #2/#5/#6

def test_go_cqhttp_file_segment_requires_path_and_maps_file_with_note():
    from src.adapters.client_profile import GO_CQHTTP
    from src.adapters.onebot_serializer import (
        NOTE_DROPPED_FIELD,
        NOTE_INVALID,
        serialize_segments,
    )

    wire, notes = serialize_segments([
        {"type": "file", "data": {"file": "https://example.test/a.pdf", "name": "a.pdf"}}],
        profile=GO_CQHTTP)
    assert wire == [{"type": "file", "data": {"path": "https://example.test/a.pdf",
                                              "name": "a.pdf"}}]
    assert any(n["reason"] == NOTE_DROPPED_FIELD and n.get("field") == "file→path"
               for n in notes), notes

    wire2, notes2 = serialize_segments([
        {"type": "file", "data": {"name": "a.pdf"}}], profile=GO_CQHTTP)
    assert wire2 == [] and any(n["reason"] == NOTE_INVALID for n in notes2)

    wire3, notes3 = serialize_segments([
        {"type": "file", "data": {"path": "/f1", "name": "a.pdf"}}], profile=GO_CQHTTP)
    assert wire3 == [{"type": "file", "data": {"path": "/f1", "name": "a.pdf"}}]
    assert notes3 == []


def test_go_cqhttp_image_url_dropped_with_note_and_reply_custom_text():
    from src.adapters.client_profile import GO_CQHTTP, ONEBOT11_SPEC
    from src.adapters.onebot_serializer import (
        NOTE_DROPPED_FIELD,
        NOTE_INVALID,
        serialize_segments,
    )

    wire, notes = serialize_segments([
        {"type": "image", "data": {"file": "9f8.image", "type": "flash", "subType": "0",
                                   "url": "https://gchat.qpic.cn/x"}}], profile=GO_CQHTTP)
    assert wire == [{"type": "image", "data": {"file": "9f8.image", "type": "flash",
                                               "subType": "0"}}]
    assert any(n["reason"] == NOTE_DROPPED_FIELD and n.get("field") == "url"
               for n in notes), notes

    # 仅 url：作为 file 映射只记一次 url→file，不再重复记 url 丢弃
    wire_only, notes_only = serialize_segments([
        {"type": "image", "data": {"url": "https://gchat.qpic.cn/x"}}], profile=GO_CQHTTP)
    assert wire_only == [{"type": "image", "data": {"file": "https://gchat.qpic.cn/x"}}]
    assert [n.get("field") for n in notes_only] == ["url→file"]

    wire_reply, notes_reply = serialize_segments([
        {"type": "reply", "data": {"text": "hello world", "user_id": "123456"}}],
        profile=GO_CQHTTP)
    assert wire_reply == [{"type": "reply",
                           "data": {"text": "hello world", "user_id": "123456"}}]
    wire_id, _notes_id = serialize_segments([
        {"type": "reply", "data": {"id": 42}}], profile=GO_CQHTTP)
    assert wire_id == [{"type": "reply", "data": {"id": "42"}}]

    # 规范基线不支持自定义 text 回复 → 仍按 invalid 丢弃
    wire_spec, notes_spec = serialize_segments([
        {"type": "reply", "data": {"text": "hello", "user_id": "123456"}}],
        profile=ONEBOT11_SPEC)
    assert wire_spec == [] and any(n["reason"] == NOTE_INVALID for n in notes_spec)
    assert not any(n["reason"] == NOTE_INVALID for n in notes_reply)


# ------------------------------------------------------------------ adapters #9/#10/#16

def test_implementation_registry_closed_write_raises_and_persists_nothing(tmp_path):
    from src.adapters.implementation_probe import EvidenceLevel
    from src.adapters.implementation_registry import ImplementationProfile, ImplementationRegistry

    db_path = str(tmp_path / "impl.db")

    def profile(name):
        return ImplementationProfile(impl_name=name, platform_target="qq",
                                     protocol="onebot11", transports=("reverse_ws",),
                                     evidence_level=EvidenceLevel.UNKNOWN)

    registry = ImplementationRegistry(db_path)
    registry.register(profile("p1"))
    registry.close()
    with pytest.raises(RuntimeError):
        registry.register(profile("p2"))
    assert registry.get("p2") is None
    with pytest.raises(RuntimeError):
        registry.record_probe("p1", {"evidence_level": "unknown"})
    with pytest.raises(RuntimeError):
        registry.unregister("p1")

    reopened = ImplementationRegistry(db_path)
    try:
        assert [p.impl_name for p in reopened.list_all()] == ["p1"]
    finally:
        reopened.close()

    # 纯内存模式（db_path=None）close 后仍可写（无持久化可丢）
    memory = ImplementationRegistry()
    memory.close()
    memory.register(profile("mem"))
    assert memory.get("mem") is not None


def test_onebot_contract_action_markers_do_not_borrow_milky():
    from src.adapters.contract import milky_under_test, onebot11_under_test

    ob = onebot11_under_test()
    assert "_MILKY_ACTIONS" not in ob.action_markers
    assert {"OneBotWSChannel", "OneBotHTTPChannel", "delete_msg", "recall"} <= set(
        ob.action_markers)
    source = "".join((ROOT / f).read_text(encoding="utf-8") for f in ob.source_files)
    assert all(marker in source for marker in ob.action_markers)
    milky = milky_under_test()
    assert "_MILKY_UNSUPPORTED" in milky.action_markers


async def test_instance_registry_injected_sender_can_send():
    from src.adapters.container import make_instance_registry
    from src.adapters.instance import make_instance

    class FakeSender:
        def __init__(self):
            self.calls = []

        async def call_api(self, endpoint, payload, timeout=10.0):
            self.calls.append((endpoint, dict(payload)))
            return {"ok": True, "data": {"message_id": 9}}

    config = SimpleNamespace(QQ_PROTOCOL="onebot", BOT_QQ=10001)
    sender = FakeSender()
    registry = make_instance_registry(config, parser=object(), sender=sender)
    assert registry.get("primary").channel is None
    assert registry.get("primary").sender is sender
    await registry.connect_all()
    res = await registry.get("primary").send({"group_id": 123, "message": "hi"})
    assert res["ok"] is True
    assert sender.calls == [("send_group_msg", {"group_id": 123, "message": "hi"})]
    assert registry.get("primary").sent[-1]["ok"] is True

    class RawSender:
        def __init__(self):
            self.calls = []

        async def send_msg_raw(self, target, target_id, message, reply_id=None):
            self.calls.append((target, target_id, message, reply_id))
            return {"ok": True, "message_id": 5}

    raw = RawSender()
    inst = make_instance("raw", config, sender=raw)
    await inst.connect()
    res2 = await inst.send({"user_id": "42", "message": "yo", "reply_id": 7},
                           endpoint="send_private_msg")
    assert res2["ok"] is True
    assert raw.calls == [("private", 42, "yo", 7)]
    unsupported = await inst.send({"x": 1}, endpoint="set_group_ban")
    assert unsupported["ok"] is False and "不支持" in unsupported["error"]


# ------------------------------------------------------------------ sender.py:250

async def test_sender_group_history_invalid_count_is_contained():
    from src.services.sender import Sender

    sender = Sender(SimpleNamespace(MAX_REPLY_LENGTH=40))
    bad = await sender.get_group_msg_history(12345, count="not-a-number")
    assert bad["ok"] is False and "ValueError" in bad["error"]

    class FakeChannel:
        def __init__(self):
            self.payloads = []

        async def post(self, endpoint, payload, timeout=10.0):
            self.payloads.append((endpoint, dict(payload)))
            return {"ok": True, "data": {"messages": [
                {"message_id": i, "user_id": 1, "time": 1, "raw_message": "m%d" % i}
                for i in range(30)]}}

    channel = FakeChannel()
    sender._channel = channel  # noqa: SLF001
    ok = await sender.get_group_msg_history(12345, count="50")
    assert ok["ok"] is True and len(ok["messages"]) == 20
    assert channel.payloads[-1][1]["count"] == 20
