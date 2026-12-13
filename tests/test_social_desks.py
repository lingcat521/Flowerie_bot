"""Real Web UI, business database and outbox. Network transport is replaced."""

import asyncio
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.business.social import Desk, guard
from src.identity.models import AccountRecord, PlatformRecord
from src.identity.session import SessionKey
from src.repositories.business_repository import BusinessRepository
from src.runtime.account_assembly import STATUS_ASSEMBLED, AccountSendReceipt
from src.runtime.business_outbox import BusinessOutbox
from src.services.reply_policy import current_session_key
from src.services.webui_render.social_panel import path
from tests import test_v4_desk as fixtures
from tests.test_webui_platform import auth

platform = fixtures.platform
client = fixtures.client
flow = fixtures.flow


def populate(app):
    repo = BusinessRepository(str(app["tmp"] / "social.db"))
    rt = {}
    records = app["services"].account_repo
    server = app["server"]
    server._business_repository = repo
    server._business_runtime_resolver = rt.get
    server._business_outbox = BusinessOutbox(repo)
    worlds = {}
    for i, (pid, name, scene, texts) in enumerate(
        [
            ("qq", "QQ", "group", ["如何安装？", "如何安装?", "什么时候更新？"]),
            ("wechat", "微信", "private", ["能帮我确认一下上线时间吗？"]),
            ("instagram", "Instagram", "private", ["请问新图集什么时候发布？"]),
            ("feishu", "飞书", "group", ["决定周五发布预览版", "待办：小林整理反馈", "下周复盘"]),
        ]
    ):
        aid = f"acc_{i:08x}"
        records.upsert_platform(PlatformRecord(pid, name, "", kind="onebot", built_in=True))
        records.upsert(AccountRecord(aid, pid, "花璃 · " + name, "", "active", "", 1700000000, 1700000000))
        key = SessionKey(aid, scene, "901")
        repo.upsert_session(key)
        for idx, text in enumerate(texts):
            repo.record_message(
                key, direction="inbound", source="mock", text=text, event_kind="message", upstream_message_id=str(idx)
            )
        send = AsyncMock(return_value=AccountSendReceipt(True, message_id="123"))
        rt[aid] = SimpleNamespace(
            platform_id=pid,
            account_id=aid,
            status=STATUS_ASSEMBLED,
            scope=True,
            sender=SimpleNamespace(send_group_receipt=send, send_private_receipt=send),
            connection=SimpleNamespace(state="online"),
            reverse_ws_server=None,
        )
        worlds[pid] = Desk(repo, pid, aid), key, send
    return worlds


@pytest.fixture
def desks(platform):
    worlds = populate(platform)
    try:
        yield worlds
    finally:
        platform["server"]._business_repository.close()


async def get(c, url):
    res = await c.get(url, headers=auth(c))
    assert res.status == 200, await res.text()
    html = await res.text()
    assert "文案暂缺" not in html and 'class="x-desk social-desk"' in html
    assert "no-store" in res.headers["Cache-Control"]
    return html


def fields(html, op, **kw):
    block = re.search(f'data-op="{op}"(.*?)</form>', html, re.S)
    assert block, op
    data = dict(re.findall(r'name="(payload|proof)" value="([^"]+)"', block[1]))
    return {**data, **kw}


@pytest.mark.parametrize("pid", ["instagram", "feishu"])
async def test_native_publish(client, desks, pid, monkeypatch):
    import httpx

    from src.business.native_jobs import listing

    desk, key, send = desks[pid]
    base = path(pid, key.account_id)
    url = path(pid, key.account_id, studio=1)
    calls = []

    def handler(req):
        calls.append(req.url.path)
        assert req.headers["Authorization"] == "Bearer fake-test"
        if pid == "instagram":
            if req.method == "GET":
                return httpx.Response(200, json={"status_code": "FINISHED"})
            return httpx.Response(200, json={"id": "991"})
        return httpx.Response(200, json={"code": 0, "data": {"document": {"document_id": "doc101"}}})

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    assert "studio=1" in await get(client, base)
    data = fields(
        await get(client, url), "native_add", title="Post", text="Hello", image="https://example.org/photo.jpg"
    )
    assert await submit(client, base, data) == 303
    assert "native_prepare" not in await get(client, url)
    for name, value in [("TOKEN", "fake-test"), ("USER_ID", "123"), ("VERSION", "v23.0")]:
        monkeypatch.setenv("FLOWERIE_" + pid.upper() + "_" + key.account_id + "_" + name, value)
    for op in ("native_prepare", "native_commit"):
        html = await get(client, url)
        assert "fake-test" not in html
        data = fields(html, op)
        assert await submit(client, base, data) == 400
        data["confirm"] = "yes"
        assert await submit(client, base, data) == 303
        assert await submit(client, base, data) == 409
    assert listing(desk, 0)[0]["stage"] == "sent"
    assert len(calls) == (3 if pid == "instagram" else 2)
    send.assert_not_called()


async def test_calendar_export(client, desks):
    desk, key, _ = desks["wechat"]
    url = path("wechat", key.account_id, room=key.composite())
    data = fields(
        await get(client, url), "work_add", title="A,B", kind="promise", detail="private", when="2030-01-01T10:00"
    )
    assert await submit(client, path("wechat", key.account_id), data) == 303
    response = await client.get(path("wechat", key.account_id, calendar=1), headers=auth(client))
    body = await response.text()
    assert "20300101T020000Z" in body and "TRIGGER:-PT15M" in body
    assert "private" not in body and r"A\,B" in body


@pytest.mark.parametrize("pid", ["wechat", "feishu"])
async def test_notice_once(client, desks, pid):
    from src.business.notifications import tick

    desk, key, _ = desks[pid]
    base = path(pid, key.account_id)
    url = path(pid, key.account_id, room=key.composite())
    data = fields(
        await get(client, url),
        "work_add",
        title="meeting",
        kind="promise" if pid == "wechat" else "task",
        detail="internal",
        extra="owner",
        when="2035-01-01T10:00",
    )
    assert await submit(client, base, data) == 303
    item = desk.read(key.composite()).data["projects"][0]
    now = item["due"]
    flow = SimpleNamespace(
        business_repo=desk.repo,
        reminders=SimpleNamespace(quiet=lambda t: False),
        runtimes={key.account_id: SimpleNamespace(platform_id=pid)},
        allowed=lambda room: True,
        deliver=AsyncMock(return_value="accepted"),
    )
    await tick(flow, now)
    flow.deliver.assert_not_called()
    data = fields(await get(client, url), "work_arm")
    assert await submit(client, base, data) == 400
    assert await submit(client, base, dict(data, confirm="yes")) == 303
    await asyncio.gather(tick(flow, now), tick(flow, now))
    flow.deliver.assert_awaited_once()
    assert flow.deliver.await_args.args[1] == "事项提醒 · meeting"
    assert desk.read(key.composite()).data["projects"][0]["notice"] == "accepted"


@pytest.mark.parametrize("kind", ["reels", "stories"])
async def test_instagram_media_request(kind):
    import json
    from urllib.parse import parse_qs

    import httpx

    from src.business.native_jobs import dispatch

    def handle(req):
        data = parse_qs(req.content.decode())
        assert data["media_type"] == [kind.upper()]
        assert ("video_url" in data) == (kind == "reels")
        assert ("caption" in data) == (kind == "reels")
        return httpx.Response(200, json={"id": "123"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        content = json.dumps(dict(media=kind, image="https://example.org/asset", text="local"))
        assert await dispatch(client, "instagram", ("fake", "123", "v23.0"), dict(content=content, remote="")) == (
            "prepared",
            "123",
            "",
        )


@pytest.mark.parametrize("success", [True, False])
async def test_tenant_token_before_write(success):
    import httpx

    from src.business.native_jobs import dispatch

    calls = []

    def handle(req):
        calls.append(req.url.path)
        if len(calls) == 1:
            assert req.url.path.endswith("/tenant_access_token/internal")
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "temporary"} if success else {"code": 1})
        assert req.headers["Authorization"] == "Bearer temporary"
        return httpx.Response(200, json={"code": 0, "data": {"document": {"document_id": "test"}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as c:
        result = await dispatch(
            c, "feishu", ("", "app", "fake"), dict(content='{"title":"hello"}', remote="", stage="draft")
        )
        assert result[0] == ("prepared" if success else "draft")
        assert len(calls) == (2 if success else 1)


async def test_memory_relevance_across_pages():
    import json

    from src.business.privacy import TOOL, Fact, View

    facts = [Fact("qq", "group", f"普通{i}", i, summary="测试") for i in range(1, 8)]
    facts.append(Fact("qq", "group", "postgresql", 0, summary="测试"))
    view = View(facts, "postgresql", True)
    _, call = view.wrap([], None)
    result = json.loads(await call(TOOL, {"tag": next(iter(view.entries))}))
    assert result[0]["内容"] == "postgresql"


async def test_minutes_export_local(client, desks):
    desk, key, send = desks["feishu"]
    base = path("feishu", key.account_id)
    room = path("feishu", key.account_id, room=key.composite())
    for op, kw in [
        ("collect", dict(source=desk.read(key.composite()).head)),
        ("save", dict(text="minutes42")),
        ("native_minutes", dict(title="meeting")),
    ]:
        assert await submit(client, base, fields(await get(client, room), op, **kw)) == 303
    assert "minutes42" in await get(client, path("feishu", key.account_id, studio=1))
    send.assert_not_called()


@pytest.mark.parametrize("pid,kind", [("wechat", "birthday"), ("instagram", "story"), ("feishu", "task")])
async def test_project_web(client, desks, pid, kind):
    desk, key, send = desks[pid]
    base = path(pid, key.account_id)
    url = path(pid, key.account_id, room=key.composite())
    if pid == "instagram":
        assert await submit(client, base, fields(await get(client, url), "claim")) == 303
    data = fields(
        await get(client, url),
        "work_add",
        title="Sample<test>",
        kind=kind,
        detail="internal",
        extra="Flowerie #flowerie" if pid == "instagram" else "Lin",
        when="2025-01-01T10:00",
    )
    assert await submit(client, base, data) == 303
    assert await submit(client, base, data) == 409
    assert "Sample&lt;test&gt;" in await get(client, base)
    assert desk.read(key.composite()).data["projects"][0]["extra"] == ("#Flowerie" if pid == "instagram" else "Lin")
    other = desks["wechat" if pid != "wechat" else "feishu"][0]
    assert "Sample" not in await get(client, path(other.platform, other.account))
    for _ in range(3 if pid == "instagram" else 2):
        assert await submit(client, base, fields(await get(client, url), "work_next")) == 303
    assert ("Sample&lt;test&gt;" in await get(client, base)) == (pid == "wechat")
    assert await submit(client, base, fields(await get(client, url), "work_remove", confirm="yes")) == 303
    assert not desk.read(key.composite()).data["projects"]
    send.assert_not_called()


async def test_minutes_to_projects(client, desks):
    desk, key, _ = desks["feishu"]
    base = path("feishu", key.account_id)
    url = path("feishu", key.account_id, room=key.composite())
    ids = [m["message_id"] for m in desk.read(key.composite()).messages]
    for op, kw in [("collect", dict(source=ids)), ("work_import", {}), ("clear", {})]:
        assert await submit(client, base, fields(await get(client, url), op, **kw)) == 303
    assert {i["kind"] for i in desk.read(key.composite()).data["projects"]} == {"decisionLog", "task"}


async def submit(c, url, data):
    r = await c.post(url, headers=auth(c), data=data, allow_redirects=False)
    return r.status


@pytest.mark.parametrize("pid", ["qq", "wechat", "instagram", "feishu"])
async def test_review_send_once(client, desks, pid):
    desk, key, send = desks[pid]
    base = path(pid, key.account_id)
    assert (await client.get(base, allow_redirects=False)).status == 302
    assert "901" in await get(client, base)
    url = path(pid, key.account_id, room=key.composite())
    html = await get(client, url)
    if pid == "qq":
        assert "×2" in html
    else:
        op = {"wechat": "take", "instagram": "claim", "feishu": "collect"}[pid]
        data = fields(html, op)
        if pid == "feishu":
            data["source"] = [m["message_id"] for m in desk.read(key.composite()).messages]
        assert await submit(client, base, data) == 303
        assert await submit(client, base, data) == 409
        html = await get(client, url)
        if pid == "feishu":
            assert "决定 · 决定周五" in html and "待办 · 待办" in html
        if pid == "wechat":
            assert await submit(client, base, fields(html, "follow", note="24h", hours="24")) == 303
            html = await get(client, url)
            assert "24h" in html
    op = "answer" if pid == "qq" else "save"
    data = fields(html, op, text="公开答复 <script>")
    assert await submit(client, base, dict(data, proof="bad")) == 409
    assert await submit(client, base, data) == 303
    assert not send.await_count
    html = await get(client, url)
    assert "&lt;script&gt;" in html
    data = fields(html, "send", consent="yes")
    assert sorted(await asyncio.gather(submit(client, base, data), submit(client, base, data))) == [303, 409]
    send.assert_awaited_once_with(key, "公开答复 <script>")
    assert "网关已受理" in await get(client, url)


async def test_add_from_empty(client):
    for pid in ("qq", "wechat", "instagram", "feishu"):
        url = "/panel/platforms/new?platform=" + pid
        html = await (await client.get(url, headers=auth(client))).text()
        assert f'value="{pid}" selected' in html and 'href="/panel/x"' in html
        assert 'class="inline-icon"' in html
        data = {"platform": pid, "display_name": "primary"}
        assert await submit(client, "/panel/platforms/accounts/create", data) == 302
        a = client["services"].account_repo.list(pid)[0]
        landing = await client.get(f"/panel/platforms/{pid}", headers=auth(client))
        assert path(pid, a.account_id) in await landing.text()


async def test_claim_and_reopen(client, desks):
    d, k, sender = desks["instagram"]
    key = k.composite()
    url = path("instagram", k.account_id, room=key)

    def apply(action, **fields):
        s = d.read(key)
        d.apply("one", dict(room=key, action=action, rev=s.version, head=s.head), fields)

    apply("claim")
    assert guard(d.repo, "instagram", k) is None
    with pytest.raises(ValueError, match="owner"):
        d.apply("two", dict(room=key, action="save", rev=1, head=d.read(key).head), dict(text="blocked"))
    apply("resolve", confirm="yes")
    assert len(d.page(0, "resolved")[0]) == 1
    for direction, mid in (("echo", "echo"), ("inbound", "0")):
        d.repo.record_message(
            k, direction=direction, source="mock", event_kind="message", text="hello", upstream_message_id=mid
        )
    assert d.read(key).state == "resolved"
    d.repo.record_message(k, direction="inbound", source="mock", event_kind="message", content_type="image", text="")
    assert d.read(key).state == "open" and not d.page(0, "resolved")[0]
    assert "[image]" in await get(client, url)
    with pytest.raises(ValueError):
        d.read(SessionKey(k.account_id, "group", "901").composite())
    assert not sender.await_count


async def test_takeover_during_ai(desks, flow):
    d, k, _ = desks["wechat"]
    flow.business_repo = d.repo
    scope = SimpleNamespace(platform_id="wechat", account_id=k.account_id)

    async def run(**kw):
        for action in ("take", "resume"):
            s = d.read(k.composite())
            d.apply("admin", dict(room=k.composite(), action=action, head=s.head, rev=s.version), {"confirm": "yes"})
        return "late", None

    token = current_session_key.set(k)
    try:
        result = await flow.account_chat(scope, "hi", "", SimpleNamespace(chat_once=run))
        assert result == (None, None) and guard(d.repo, "wechat", k) == 2
    finally:
        current_session_key.reset(token)


async def test_scope_version_and_retention(client, desks):
    d, k, send = desks["feishu"]
    key = k.composite()
    other = SessionKey(k.account_id, "group", "901", "tenant|topic")
    d.repo.upsert_session(other)
    d.repo.record_message(other, direction="inbound", source="mock", text="隔离讨论")
    url = path("feishu", k.account_id, room=key)
    html = await get(client, url)
    assert "隔离讨论" not in html
    bad = fields(html, "collect", source=d.read(other.composite()).head)
    assert await submit(client, url, bad) == 400
    good = fields(html, "collect", source=d.read(key).head)
    d.repo.record_message(k, direction="inbound", source="mock", text="later")
    assert await submit(client, url, good) == 409
    assert await submit(client, path("instagram", "acc_00000002"), good) == 409
    assert await submit(client, url, fields(await get(client, url), "collect", source=d.read(key).head)) == 303
    d.repo.delete_sessions_before(k.account_id, before=10**11)
    d.repo.upsert_session(k)
    assert d.read(key).version == 0
    assert not send.await_count


async def test_claim_failure_rolls_back(client, desks, monkeypatch):
    d, k, send = desks["wechat"]
    url = path("wechat", k.account_id, room=k.composite())
    for action, values in [("take", {}), ("save", {"text": "ok"})]:
        assert await submit(client, url, fields(await get(client, url), action, **values)) == 303
    data = fields(await get(client, url), "send", consent="yes")
    with monkeypatch.context() as m:
        m.setattr(d.repo, "claim_operation", lambda op, conn: False)
        assert await submit(client, url, data) == 409
    send.assert_not_awaited()
    assert not d.read(k.composite()).receipt
    assert await submit(client, url, data) == 303
    send.assert_awaited_once()


async def test_unknown_delivery(client, desks):
    d, k, send = desks["wechat"]
    send.side_effect = TimeoutError()
    url = path("wechat", k.account_id, room=k.composite())
    for action, values in [("take", {}), ("save", {"text": "ok"}), ("send", {"consent": "yes"})]:
        assert await submit(client, url, fields(await get(client, url), action, **values)) == 303
    assert d.read(k.composite()).receipt == "unknown"
    assert 'data-op="send"' not in await get(client, url)
    send.assert_awaited_once()
