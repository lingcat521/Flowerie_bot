"""SEND_VIA_WS：forward 模式的 action 下行（echo 匹配）。"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from src.transport.ws_forward_client import NapCatForwardClient


class _FakeWs:
    closed = False

    def __init__(self):
        self.sent = []

    async def send(self, msg):
        self.sent.append(json.loads(msg))


def _make_client(ws):
    cfg = SimpleNamespace(NAPCAT_WS_URL="ws://127.0.0.1:1", NAPCAT_ACCESS_TOKEN="",
                          NAPCAT_WS_AUTH_MODE="header", EVENT_PROCESS_TIMEOUT=5)
    router = SimpleNamespace(global_state=SimpleNamespace(ws_connected=False),
                             process_semaphore=asyncio.Semaphore(1),
                             process_event=lambda data: asyncio.sleep(0))
    client = NapCatForwardClient(cfg, router)
    client._ws = ws
    return client


@pytest.mark.asyncio
async def test_send_action_echo_roundtrip():
    ws = _FakeWs()
    client = _make_client(ws)

    async def respond():
        await asyncio.sleep(0.05)
        echo = ws.sent[0]["echo"]
        assert client._dispatch_action_response(
            {"echo": echo, "status": "ok", "retcode": 0, "data": {"message_id": 7}})
        return None

    task = asyncio.create_task(respond())
    resp = await client.send_action("send_group_msg", {"group_id": 1, "message": "hi"})
    await task
    assert resp["status"] == "ok"
    assert ws.sent[0]["action"] == "send_group_msg"
    assert ws.sent[0]["params"] == {"group_id": 1, "message": "hi"}


@pytest.mark.asyncio
async def test_action_response_not_treated_as_event():
    ws = _FakeWs()
    client = _make_client(ws)
    # 有 echo 无 post_type -> 被 action 通道消费
    assert client._dispatch_action_response({"echo": "abc", "status": "ok"}) is True
    # 正常事件 -> 不被消费
    assert client._dispatch_action_response(
        {"post_type": "message", "echo": "abc"}) is False


@pytest.mark.asyncio
async def test_send_action_raises_when_disconnected():
    client = _make_client(None)
    assert client.ws_ready() is False
    with pytest.raises(RuntimeError, match="未连接"):
        await client.send_action("send_group_msg", {"group_id": 1})


@pytest.mark.asyncio
async def test_disconnect_fails_pending_actions():
    ws = _FakeWs()
    client = _make_client(ws)
    pending = asyncio.create_task(client.send_action("send_group_msg", {"group_id": 1}, timeout=5))
    await asyncio.sleep(0.02)
    client._mark_disconnected()
    with pytest.raises(RuntimeError):
        await pending
