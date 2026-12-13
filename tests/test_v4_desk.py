"""Exercise production aiohttp handlers with isolated stores and no real external sends."""

import asyncio
import os
import re
import uuid
from html import unescape
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.business.desk import Desk
from src.business.store import Room, Store
from src.identity.session import SessionKey
from src.runtime.workflows import Workflows
from tests import test_webui_platform as fixtures
from tests.test_webui_platform import auth, seed_qq

client = fixtures.client
platform = fixtures.platform

ROOT = "/panel/workflows"
MULTI = "/panel/platforms/qq/accounts/acc_00000000/workflows"


@pytest.fixture
def flow(platform):
    server = platform["server"]
    cfg = server.config
    cfg.MEMORY_ENABLED = cfg.PRIVATE_CHAT_MEMORY_ENABLED = True
    cfg.AI_QZONE_AUTO_ENABLED = cfg.AI_QZONE_ENABLED = True
    router = SimpleNamespace(
        config=cfg,
        memory_manager=None,
        _in_whitelist=lambda gid: gid == 91,
        _qzone_poster=SimpleNamespace(review=True, publish_payload=AsyncMock(return_value={"ok": True, "tid": "t1"})),
    )
    store = Store(str(platform["tmp"] / "work.db"))
    server.workflows = Workflows(store, router, None, None, {}, None, None)
    try:
        yield server.workflows
    finally:
        store.close()


async def page(client, path=ROOT, language="zh-CN"):
    response = await client.get(path, headers={**auth(client), "Accept-Language": language})
    assert response.status == 200
    assert "no-store" in response.headers["Cache-Control"]
    body = await response.text()
    assert "文案暂缺" not in body
    return body


def form(body, op):
    for block in re.findall('<form method="post" class="desk-form">(.*?)</form>', body, re.S):
        fields = {k: unescape(v) for k, v in re.findall('type="hidden" name="([^"]+)" value="([^"]*)"', block)}
        if fields.get("action") == op:
            return fields
    raise AssertionError(op)


async def submit(client, fields, path=ROOT):
    response = await client.post(path, data=fields, headers=auth(client), allow_redirects=False)
    return response.status


def create(flow, room, kind="question", text="public", state="pending"):
    return flow.store.create(room, kind, "alice", state, {"text": text}, int(flow.clock()))[0]


async def test_auth_and_missing_service(client):
    for method in (client.get, client.post):
        assert (await method(ROOT, allow_redirects=False)).status == 302
    assert (await client.get(ROOT, headers=auth(client))).status == 503


async def test_ledger_source_scope_and_escaping(client, flow):
    seed_qq(client, accounts=("one", "two"))
    create(flow, flow.room(91), text="<script>qq</script>")
    create(flow, flow.room(-91), text="never-show")
    for acc in ("acc_00000000", "acc_00000001"):
        create(flow, Room("multi", SessionKey(acc, "group", "91", "a|b")), text="only-" + acc)
    body = await page(client)
    assert "&lt;script&gt;qq" in body and "never-show" not in body and "only-" not in body
    other = await page(client, MULTI)
    assert "only-acc_00000000" in other and "only-acc_00000001" not in other and "script&gt;qq" not in other
    assert "desk-form" not in other
    assert (await client.get(MULTI.replace("/qq/", "/x/"), headers=auth(client))).status == 404
    assert (await client.get(MULTI + "?view=drafts", headers=auth(client))).status == 404
    assert await submit(client, dict(form(body, "answer"), detail="a"), MULTI) == 403


async def test_revisions_and_policy(client, flow):
    room = flow.room(91)
    item = create(flow, room, "decision", "first", "active")
    fields = form(await page(client), "revise")
    assert await submit(client, dict(fields, action="withdraw", confirm="yes")) == 403
    assert await submit(client, dict(fields, detail="second")) == 303
    assert await submit(client, dict(fields, detail="stale")) == 409
    assert flow.store.get(room, item.uid, int(flow.clock())).data["text"] == "second"
    assert flow.store.history(room, item.uid)[-1][2] == "webui"
    fields = form(await page(client), "withdraw")
    assert await submit(client, fields) == 400
    flow.legacy_active = False
    assert await submit(client, dict(fields, confirm="yes")) == 409
    flow.legacy_active = True
    assert await submit(client, dict(fields, confirm="yes")) == 303
    assert item.uid not in await page(client)
    assert item.uid in await page(client, ROOT + "?all=1")


async def test_question_and_case(client, flow):
    room = flow.room(91)
    q = create(flow, room)
    assert await submit(client, dict(form(await page(client), "answer"), detail="ok")) == 303
    assert flow.store.get(room, q.uid, int(flow.clock())).data["answer"] == "ok"
    c = create(flow, room, "case")
    path = ROOT + "?view=cases"
    assert await submit(client, form(await page(client, path), "review"), path) == 303
    fields = form(await page(client, path), "close")
    assert await submit(client, dict(fields, detail="   "), path) == 409
    assert await submit(client, dict(fields, detail="resolved"), path) == 303
    assert flow.store.get(room, c.uid, int(flow.clock())).state == "closed"


async def test_memory_and_settings(client, flow):
    room = flow.room(-85)
    owner = flow.owner(room, "85")
    for value in ("饮品=红茶", "饮品=牛奶", "项目=花园"):
        flow.memory.save(owner, room, value)
    uid, _ = flow.memory.save(owner, room, "项目=机密", True)
    path = ROOT + "?view=memory"
    body = await page(client, path)
    assert all(value not in body for value in (uid, "机密", "饮品", "牛奶", "花园", owner.key))
    assert "当前 <strong>1</strong>" in body and "过时 <strong>1</strong>" in body
    fields = dict(
        form(body, "save"), MEMORY_ENABLED="true", PRIVATE_CHAT_MEMORY_ENABLED="false", AI_MEMORY_ENABLED="true"
    )
    assert await submit(client, fields, path) == 303
    assert flow.memory.read(owner, room) is None
    assert client["server"].config_service.repository.get_config("PRIVATE_CHAT_MEMORY_ENABLED") == "false"
    assert await submit(client, fields, path) == 409


async def test_diagnostics(client, flow):
    seed_qq(client)
    room = Room("multi", SessionKey("acc_00000000", "private", "secret-user"))
    flow.trace(room, "/绑定", "error")
    flow.trace(room, "/问题", "denied")
    flow.trace(flow.room(91), "send", "accepted")
    body = await page(client, MULTI + "?view=activity")
    assert "策略拦截" in body and "平台接受" not in body and "secret-user" not in body and "绑定" not in body
    assert "平台接受" in await page(client, ROOT + "?view=activity")


@pytest.mark.parametrize("success", [False, True])
async def test_draft_claim_once(client, flow, success):
    poster = flow.router._qzone_poster
    if not success:
        poster.publish_payload.side_effect = TimeoutError()
    item = await flow.editorial.propose("today", ["pic"], "topic")
    path = ROOT + "?view=drafts"
    fields = form(await page(client, path), "publish")
    assert await submit(client, fields, path) == 400
    fields["confirm"] = "yes"
    statuses = await asyncio.gather(submit(client, fields, path), submit(client, fields, path))
    assert 303 in statuses and set(statuses) <= {303, 409}
    assert poster.publish_payload.await_count == 1
    assert flow.store.get(item.room, item.uid, int(flow.clock())).state == ("published" if success else "unknown")
    assert await submit(client, fields, path) == 409


async def test_draft_cancel(client, flow):
    item = await flow.editorial.propose("cancel", [], "topic")
    path = ROOT + "?view=drafts"
    assert await submit(client, dict(form(await page(client, path), "cancel"), confirm="yes"), path) == 303
    assert flow.store.get(item.room, item.uid, int(flow.clock())).state == "cancelled"
    flow.router._qzone_poster.publish_payload.assert_not_awaited()


async def test_pagination_and_locale(client, flow):
    for i in range(14):
        create(flow, flow.room(91), text=f"row-{i}")
    body = await page(client, ROOT, "en-US")
    assert "Business desk" in body and "Next" in body
    assert body.count("<article") == 12
    assert (await page(client, ROOT + "?page=2")).count("<article") == 2
    assert (await client.get(ROOT + "?page=-1", headers=auth(client))).status == 400


async def test_router_to_diagnostics(client, flow):
    from tests.test_private_chat_router import _group_event, build_private_router

    router, cfg, *_ = build_private_router()
    cfg.ONLY_REPLY_WHEN_AT = True
    router.workflows = flow
    await router.process_event(_group_event("不展示这条消息", gid=91))
    body = await page(client, ROOT + "?view=activity")
    assert "新话题" in body and "只听不回" in body and "不展示这条消息" not in body
    cfg.ONLY_REPLY_WHEN_AT = False
    router._should_reply = lambda *a, **kw: True
    cfg.ANTI_SPAM_ENABLED = True
    router.policy_engine.can_bot_reply = lambda gid: False
    await router.process_event(_group_event("下一条", gid=91, mid=3))
    body = await page(client, ROOT + "?view=activity")
    assert "候选回复" in body and "机器人冷却" in body


async def test_multi_policy_to_diagnostics(client, flow):
    from src.services.reply_policy import current_session_key, wrap_ai_call_with_reply_policy

    acc = seed_qq(client)[0]
    session = SessionKey(acc.account_id, "group", "99")
    call = AsyncMock()
    gated = wrap_ai_call_with_reply_policy(
        call, client["services"].config_store, can_send_of=lambda _: False, on_decision=flow.trace_policy
    )
    token = current_session_key.set(session)
    try:
        await gated("hidden text", "", acc)
    finally:
        current_session_key.reset(token)
    body = await page(client, MULTI + "?view=activity")
    assert "自动回复" in body and "业务已关闭" in body and "hidden text" not in body
    call.assert_not_awaited()


def test_postgres_projection():
    if not (url := os.getenv("TEST_POSTGRES_URL")):
        pytest.skip("TEST_POSTGRES_URL required")
    store = Store(url, postgres=True)
    try:
        account = uuid.uuid4().hex
        room = Room("multi", SessionKey(account, "group", "42"))
        desk = Desk("multi", account)
        item, _ = store.create(room, "question", "a", "pending", {"text": "a"}, 1)
        assert desk.records(store, 2, "agenda", 0, True)[0][0][0] == item
        assert not desk.counts(store, 2) and not desk.memory(store)
    finally:
        store.close()
