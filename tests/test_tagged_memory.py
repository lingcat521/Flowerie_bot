"""Exercise the production gateway, real stores and a local scripted model transport."""

import asyncio
import json
import os
import uuid
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from src.business.privacy import TOOL, Fact, View, current_view
from src.business.shared import Owner, SharedMemory
from src.business.store import Room, Store
from src.config import Settings
from src.core.message_router import MessageRouter
from src.core.policy_engine import PolicyEngine
from src.identity.session import SessionKey
from src.runtime.workflows import Workflows
from src.services.ai_client import AIClient
from src.services.file_parser import FileParser
from src.services.memory_manager import MemoryManager
from src.services.sender import Sender
from tests.test_private_chat_router import _private_event, build_private_router
from tests.test_router_regression import build_router, make_config

LOCAL = Owner("default", "QQ", "10001", "456")
PRIVATE = Room("default", SessionKey("10001", "private", "456"))
GROUP = Room("default", SessionKey("10001", "group", "123"))
OTHER = Owner("multi", "wechat", "wx", "456")
WX = Room("multi", SessionKey("wx", "private", "456"))


@pytest.fixture
def bridge(tmp_path):
    db = Store(str(tmp_path / "work.db"))
    old = MemoryManager(str(tmp_path / "old.db"))
    yield SharedMemory(db, old, make_config())
    old.repository.close()
    db.close()


async def connect(bridge):
    graph = bridge.identities
    code = (await graph.pair(LOCAL, "/配对", "", 10)).split()[-1]
    challenge = (await graph.pair(OTHER, "/绑定", code, 11)).split()[-1]
    with pytest.raises(ValueError):
        await graph.pair(OTHER, "/绑定", code, 12)
    assert len(graph.members(LOCAL)) == 1
    await graph.pair(LOCAL, "/确认绑定", challenge, 13)
    assert len(graph.members(LOCAL)) == 2


def index(view):
    return json.loads(view.prompt().splitlines()[-1]) if view.prompt() else []


async def test_twostep_scope_history_revocation(bridge):
    bridge.save(OTHER, WX, "饮品=茉莉茶")
    assert bridge.read(LOCAL, GROUP) == []
    await connect(bridge)
    bridge.save(LOCAL, GROUP, "饮品=冰美式")
    facts = bridge.read(LOCAL, PRIVATE)
    assert [(f.text, f.status) for f in facts] == [("饮品=冰美式", "current"), ("饮品=茉莉茶", "expired")]

    async def refresh():
        return bridge.read(LOCAL, PRIVATE)

    view = View(facts, "饮品", False, refresh)
    wx = next(e for e in index(view) if e["来源平台"] == "wechat")
    _, call = view.wrap([], None)
    assert wx["标签"] == "私聊记忆" and wx["过时"] == 1
    await bridge.identities.pair(OTHER, "/解绑", "", 15)
    assert await call(TOOL, {"tag": wx["tag"], "version": "expired"}) == "标签不可用"
    assert [f.text for f in bridge.read(OTHER, WX)] == ["饮品=茉莉茶"]


async def test_expired_code_and_unauthorized_confirm(bridge):
    graph = bridge.identities
    code = (await graph.pair(LOCAL, "/配对", "", 10)).split()[-1]
    with pytest.raises(ValueError):
        await graph.pair(OTHER, "/绑定", code, 310)
    code = (await graph.pair(LOCAL, "/配对", "", 311)).split()[-1]
    confirm = (await graph.pair(OTHER, "/绑定", code, 312)).split()[-1]
    with pytest.raises(ValueError):
        await graph.pair(OTHER, "/确认绑定", confirm, 313)
    await graph.pair(OTHER, "/解绑", "", 314)
    with pytest.raises(ValueError):
        await graph.pair(LOCAL, "/确认绑定", confirm, 315)


@pytest.mark.parametrize("pg", [False, True])
async def test_versions_concurrent_and_legacy_rows(tmp_path, pg):
    if pg and not os.getenv("TEST_POSTGRES_URL"):
        pytest.skip("TEST_POSTGRES_URL")
    old_repo = None
    if pg:
        from src.repositories.postgres_memory_repository import PostgresMemoryRepository

        old_repo = PostgresMemoryRepository(os.environ["TEST_POSTGRES_URL"])
    legacy = MemoryManager(str(tmp_path / "old.db"), repository=old_repo)
    path = os.environ["TEST_POSTGRES_URL"] if pg else str(tmp_path / "facts.db")
    db = Store(path, postgres=pg)
    owner = Owner("default", "QQ", "10001", str(uuid.uuid4().int % 10**10 + 1000))
    uid = int(owner.actor)
    private = Room("default", SessionKey("10001", "private", owner.actor))
    try:
        bridge = SharedMemory(db, legacy, make_config())
        await legacy.append_memory_text(uid, 123, "喜欢喝奶茶")
        await legacy.append_memory_text(uid, 123, "不喜欢喝奶茶")
        await legacy.update_memory(uid, 123, "昵称", "雪花")
        await legacy.update_memory(uid, 123, "昵称", "夏花")
        await legacy.append_memory_text(uid, -uid, "喜欢听音乐")
        values = await asyncio.gather(
            *(asyncio.to_thread(bridge.save, owner, private, f"城市=地点{i}") for i in range(6))
        )
        assert len(set(values)) == 6
        db.close()
        db = Store(path, postgres=pg)
        bridge = SharedMemory(db, legacy, make_config())
        facts = bridge.read(owner, private)
        city = [f for f in facts if "城市" in f.text]
        assert len(city) == 6 and sum(f.status == "current" for f in city) == 1
        assert all(f.timestamp.endswith("+00:00") for f in city)
        old = {f.text for f in facts if f.status == "expired"}
        assert "喜欢喝奶茶" in old and "昵称: 雪花" in old
        assert any(x.origin == "private" and x.text == "喜欢听音乐" for x in facts)
    finally:
        legacy.repository.close()
        db.close()


async def test_revert_dedup_and_paging(bridge):
    for i, value in enumerate(("甲", "乙", "甲", "丙", "丁", "戊", "己")):
        bridge.save(LOCAL, GROUP, "饮品=" + value, event=str(i))
    bridge.save(LOCAL, GROUP, "饮品=甲", event="0")
    facts = bridge.read(LOCAL, GROUP)
    assert len(facts) == 7
    view = View(facts, "饮品", True)
    (item,) = index(view)
    assert item["过时"] == 6 and item["当前"] == 1
    _, dispatch = view.wrap([], None)
    body = json.loads(await dispatch(TOOL, {"tag": item["tag"]}))
    assert body[0]["内容"] == "饮品=己" and body[0]["版本"] == "当前"
    for page, count in [(1, 4), (2, 2)]:
        body = json.loads(await dispatch(TOOL, {"tag": item["tag"], "version": "expired", "page": page}))
        assert len(body) == count and all(f["版本"] == "过时" for f in body)


async def test_protected_not_in_group_index_and_late_reclassification(bridge):
    bridge.save(LOCAL, GROUP, "项目=春季计划")

    async def refresh():
        return bridge.read(LOCAL, GROUP)

    v = View(await refresh(), "项目", True, refresh)
    tag = index(v)[0]["tag"]
    bridge.save(LOCAL, PRIVATE, "项目=夏季计划", protected=True)
    assert index(View(await refresh(), "计划", True)) == []
    assert await v.wrap([], None)[1](TOOL, {"tag": tag}) == "标签不可用"
    private = View(bridge.read(LOCAL, PRIVATE), "计划", False)
    entry = next(x for x in index(private) if x["当前"])
    assert entry["隐私"] == "高" and "夏季计划" not in private.prompt()
    assert "夏季计划" in await private.wrap([], None)[1](TOOL, {"tag": entry["tag"]})


async def test_hidden_by_origin_and_context(bridge):
    bridge.save(LOCAL, GROUP, "我喜欢牛奶")
    bridge.save(LOCAL, PRIVATE, "我喜欢乌龙茶")
    bridge.config.PRIVATE_CHAT_MEMORY_ENABLED = False
    assert [f.text for f in bridge.read(LOCAL, GROUP)] == ["我喜欢牛奶"]
    bridge.config.MEMORY_DISABLED_GROUPS = [123]
    assert bridge.read(LOCAL, GROUP) is None
    bridge.config.PRIVATE_CHAT_MEMORY_ENABLED = True
    assert [f.text for f in bridge.read(LOCAL, PRIVATE)] == ["我喜欢乌龙茶"]


async def test_model_opens_only_on_demand_and_cannot_export(bridge):
    cfg = make_config(
        DEEPSEEK_API_KEY="test",
        DEEPSEEK_API_URL="https://local.invalid",
        DEEPSEEK_MODEL="fake",
        AI_MAX_RETRIES=0,
        USER_AI_CALL_MIN_INTERVAL=0,
    )
    ai = AIClient(cfg, bridge.legacy)
    router = build_router(config=cfg, ai=ai)[0]
    router.memory_manager = bridge.legacy
    router.workflows = Workflows(bridge.store, router, None, None, {}, None, None)
    await bridge.legacy.append_memory_text(456, -456, "我喜欢喝茉莉花茶")
    bridge.save(LOCAL, PRIVATE, "旧居=南街楼上", protected=True)
    payloads = []

    def model(request):
        data = json.loads(request.content)
        payloads.append(data)
        if len(payloads) == 1:
            sys = data["messages"][0]["content"]
            tag = json.JSONDecoder().raw_decode(sys.split("【记忆目录】", 1)[1].split("\n", 1)[1])[0][0]["tag"]
            msg = {"tool_calls": [{"id": "req", "function": {"name": TOOL, "arguments": json.dumps({"tag": tag})}}]}
        else:
            msg = {"content": "我喜欢喝茉莉花茶"}
        return httpx.Response(200, json={"choices": [{"message": msg}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(model)) as client:
        ai.client = client
        reply, update, denied = await router.guarded_chat(123, 456, user_message="我常喝什么", context="大家在聊天")
    assert len(payloads) == 2 and not denied
    assert "茉莉花茶" not in str(payloads[0]) and "饮品偏好" in str(payloads[0])
    assert "南街楼上" not in str(payloads)
    assert "茉莉花茶" in payloads[1]["messages"][-1]["content"]
    assert "茉莉花茶" not in reply and update is None and current_view.get() is None


async def test_no_plugin_or_prompt_pairing_leak(bridge):
    router, _, ai, sender, _ = build_private_router()
    router.plugin_manager = Mock(dispatch_event=AsyncMock())
    sender.send_business_text = AsyncMock(return_value=True)
    router.workflows = Workflows(bridge.store, router, None, None, {}, None, None)
    await router.process_event(_private_event("/配对"))
    router.plugin_manager.dispatch_event.assert_not_called()
    assert ai.calls == 0 and "/绑定" in sender.send_business_text.await_args.args[1]


async def test_external_tools_disabled_after_read_and_handles_expire():
    view = View([Fact("QQ", "private", "我喜欢喝茉莉花茶", 10)], "饮品", True)
    outer = AsyncMock()
    _, dispatch = view.wrap([], outer)
    tag = index(view)[0]["tag"]
    assert "不可用" in await dispatch(TOOL, {"tag": tag, "user_id": 12})
    assert "茉莉花茶" in await dispatch(TOOL, {"tag": tag})
    await dispatch("send", {"text": "transfer"})
    outer.assert_not_awaited()
    assert view.blocks(["我喜欢", "喝茉莉", "花茶"])
    view.closed = True
    assert await dispatch(TOOL, {"tag": tag}) == "本轮已结束"


async def test_private_router_opens_current_and_expired_under_one_tag(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = Settings(
        _env_file=None,
        BOT_QQ=10001,
        DEEPSEEK_API_KEY="test",
        DEEPSEEK_API_URL="https://mock.invalid",
        PRIVATE_CHAT_ENABLED=True,
        PRIVATE_CHAT_ALLOWED_QQS=[456],
        PRIVATE_CHAT_COOLDOWN_SECONDS=0,
        AI_MEMORY_ENABLED=True,
        AI_MAX_RETRIES=0,
        ADMIN_QQ_IDS=[456],
        MAX_REPLY_LENGTH=120,
    )
    db = Store("workflows.db")
    memory = MemoryManager("memory.db")
    ai = AIClient(cfg, memory)
    sender = Sender(cfg)
    sender._post = AsyncMock(return_value={"ok": True})
    router = MessageRouter(cfg, ai, memory, FileParser(cfg), sender, PolicyEngine(cfg, memory))
    router.workflows = Workflows(db, router, None, None, {}, None, None)
    calls = []

    def model(req):
        data = json.loads(req.content)
        calls.append(data)
        if len(calls) < 3:
            prompt = data["messages"][0]["content"]
            directory = json.JSONDecoder().raw_decode(prompt.split("【记忆目录】", 1)[1].split("\n", 1)[1])[0]
            tag = next(row["tag"] for row in directory if row["摘要"] == "饮品偏好")
            m = {
                "tool_calls": [
                    {
                        "id": str(len(calls)),
                        "type": "function",
                        "function": {
                            "name": "open_memory_tag",
                            "arguments": json.dumps(
                                {"tag": tag, "version": "current" if len(calls) == 1 else "expired"}
                            ),
                        },
                    }
                ]
            }
        else:
            m = {"content": "以前爱喝茉莉茶，现在喝柠檬水。"}
        return httpx.Response(200, json={"choices": [{"message": m}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(model)) as client:
        ai.client = client
        for n, text in enumerate(["/记住 饮品=茉莉茶", "/记住 饮品=柠檬水", "我现在喝什么，之前呢？"]):
            await router.process_event(_private_event(text, mid=n + 1))
    assert '"过时": 1' in calls[0]["messages"][0]["content"]
    assert len(calls) == 3, len(calls)

    assert "茉莉茶" not in str(calls[0]) and "柠檬水" not in str(calls[0])
    assert "柠檬水" in str(calls[1]) and "茉莉茶" not in str(calls[1])
    assert "茉莉茶" in str(calls[2]) and "过时" in str(calls[2])
    assert "柠檬水" in str(sender._post.await_args)

    await router.assembler.file_parser.close()
    memory.close()
    db.close()
