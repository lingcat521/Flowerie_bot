"""Native X studio contracts with a simulated provider. No real network requests."""

import asyncio
import io
import json
import os
import re
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from PIL import Image

from src.business.store import Store
from src.business.x_discussion import context, decide, ingest, post_id, segments
from src.business.x_journal import XError
from src.runtime.x_studio import XStudio
from src.services.webui_render.x_panel import TABS, url
from tests import test_webui_platform as web

platform = web.platform
client = web.client
ENV = {
    "FLOWERIE_X_CLIENT_ID": "app",
    "FLOWERIE_X_CALLBACK": "https://example.org/panel/x/callback",
    "FLOWERIE_X_THREADS": "1",
}


def post(key="101", author="22", text="怎么升级？", parent="", invited=True):
    return dict(
        id=key,
        author_id=author,
        text=text,
        conversation_id="99",
        entities={"mentions": [{"username": "test", "id": "7"}] if invited else []},
        referenced_tweets=[{"type": "replied_to", "id": parent}] if parent else [],
    )


class Fake:
    def __init__(self):
        self.now = 1800000000
        self.user = "7"
        self.writes = []
        self.posts = {"101": post(), "99": post("99", "7", "公开说明", invited=False)}
        self.pages = []
        self.outcomes = []
        self.refresh = 0

    def __call__(self, r):
        assert r.url.host == "api.x.com"
        path = r.url.path
        if path == "/2/oauth2/token":
            self.refresh += 1
            return httpx.Response(
                200,
                json=dict(
                    access_token="dummy-secret-" + str(self.refresh),
                    refresh_token="offline-token",
                    scope="tweet.read users.read offline.access tweet.write media.write",
                    expires_in=7200,
                ),
            )
        assert r.headers["authorization"].startswith("Bearer dummy-secret-")
        if path == "/2/users/me":
            return httpx.Response(200, json={"data": {"id": self.user, "username": "test" + self.user}})
        if path.endswith("/mentions"):
            if self.pages:
                return self.pages.pop(0)
            return httpx.Response(200, json={"data": [self.posts["101"]], "meta": {"result_count": 1}})
        if path.startswith("/2/tweets/"):
            row = self.posts.get(path.split("/")[-1])
            if row == "forbidden":
                return httpx.Response(403, json={})
            return httpx.Response(200, json={"data": row}) if row else httpx.Response(404, json={})
        if path == "/2/media/upload":
            assert json.loads(r.content)["media_category"] == "tweet_image"
            return httpx.Response(200, json={"data": {"id": "88"}})
        assert path == "/2/tweets" and r.method == "POST"
        self.writes.append(json.loads(r.content))
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            if outcome == "timeout":
                raise httpx.ReadTimeout("mock")
            return httpx.Response(outcome, json={})
        return httpx.Response(201, json={"data": {"id": str(700 + len(self.writes))}})


def instance(f, db, services):
    return XStudio(
        db,
        services.account_repo,
        services.credential_service,
        env=ENV.copy(),
        client=httpx.AsyncClient(transport=httpx.MockTransport(f)),
        clock=lambda: f.now,
    )


async def connect(x, aid="", mode="media"):
    start = x.begin("test", aid, mode)
    x.receive(start.state, "code")
    return await x.finish(start.state, "test")


@pytest.fixture
async def world(platform):
    db = Store(str(platform["tmp"] / "x.db"))
    f = Fake()
    x = instance(f, db, platform["services"])
    platform["server"].x_studio = x
    try:
        yield x, f, await connect(x)
    finally:
        await x.close()
        db.close()


def args(x, aid, **fields):
    return dict(generation=x.identity(aid)["generation"], confirm="yes", **fields)


def ready(x, aid, text="test", due=0, **kw):
    d = x.draft(aid, text, **kw)
    return x.review(aid, d["key"], d["rev"], "approve", due)


async def send(x, aid, d):
    return await x.execute(aid, "publish", args(x, aid, key=d["key"], rev=d["rev"]))


async def test_callback(client, world):
    x, f, aid = world
    headers = web.auth(client)
    assert (await client.get("/panel/x", allow_redirects=False)).status == 302
    raw = await (await client.get("/panel/x", headers=headers)).text()
    hidden = dict(re.findall('type="hidden" name="(.*?)" value="([^"]*)"', raw))
    resp = await client.post(
        "/panel/x", headers=headers, data=dict(hidden, mode="read", confirm="yes"), allow_redirects=False
    )
    assert resp.status == 303
    urlbits = urlsplit(resp.headers["Location"])
    assert urlbits.hostname == "x.com"
    state = parse_qs(urlbits.query)["state"][0]
    cb = await client.get("/panel/x/callback", params={"state": state, "code": "mock-code"})
    assert cb.status == 200 and "mock-code" not in await cb.text()
    body = {"state": state}
    assert (
        await client.post(
            "/panel/x/finish", data=body, headers={"Authorization": "Bearer " + client["server"]._issue_token()}
        )
    ).status == 400
    assert (await client.post("/panel/x/finish", data=body, headers=headers, allow_redirects=False)).status == 303
    assert (await client.post("/panel/x/finish", data=body, headers=headers)).status == 400
    assert "tweet.write" not in x.identity(aid)["scopes"]
    with pytest.raises(XError, match="readonly"):
        ready(x, aid)


async def test_refresh_cannot_elevate_read_grant(world):
    x, f, aid = world
    await connect(x, aid, "read")
    f.now += 7300
    await x.sync(aid)
    assert "tweet.write" not in x.identity(aid)["scopes"]
    with pytest.raises(XError, match="readonly"):
        ready(x, aid)
    assert not f.writes


async def test_rebind_and_refresh(world):
    x, f, a = world
    d = ready(x, a)
    f.user = "8"
    with pytest.raises(XError, match="identity"):
        await connect(x, a)
    assert x.identity(a)["user"] == "7"
    b = await connect(x)
    with pytest.raises(XError):
        await send(x, b, d)
    f.user = "7"
    await connect(x, a)
    with pytest.raises(XError):
        await send(x, a, d)
    f.now += 7200
    await x.sync(a)
    assert f.refresh == 5 and not f.writes
    x.offline(a, disconnect=True)
    with pytest.raises(XError):
        await x.sync(a)
    assert x.identity(b)["active"]


async def test_cursor_restart(world, platform):
    x, f, a = world
    await x.sync(a)
    f.pages = [
        httpx.Response(200, json={"data": [post("105")], "meta": {"next_token": "more"}}),
        httpx.Response(429, headers={"x-rate-limit-reset": str(f.now + 300)}),
    ]
    with pytest.raises(XError, match="limited"):
        await x.sync(a)
    assert x.db.get(a, "sync")["since"] == "101"
    two = Store(str(platform["tmp"] / "x.db"))
    other = instance(f, two, platform["services"])
    try:
        with pytest.raises(XError, match="limited"):
            await other.sync(a)
        f.now += 301
        f.pages = [httpx.Response(200, json={"data": [post("103"), post("105")], "meta": {}})]
        assert await other.sync(a) == 1
        assert other.db.get(a, "sync")["since"] == "105"
    finally:
        await other.close()
        two.close()


async def test_reply_and_claim(world):
    x, f, a = world
    await x.sync(a)
    d = ready(x, a, target="101")
    results = await asyncio.gather(send(x, a, d), send(x, a, d), return_exceptions=True)
    assert len(f.writes) == 1 and f.writes[0]["reply"]["in_reply_to_tweet_id"] == "101"
    assert sum(isinstance(r, XError) for r in results) == 1
    with pytest.raises(XError, match="answered"):
        ready(x, a, target="101")


@pytest.mark.parametrize("outcome", ["timeout", 503, 200])
async def test_check_remote(world, outcome):
    x, f, a = world
    f.outcomes = [outcome]
    result = await send(x, a, ready(x, a))
    assert result["state"] == "unknown"
    post_data = post("790", "8", "test")
    post_data["created_at"] = datetime.fromtimestamp(f.now, UTC).isoformat()
    f.posts["790"] = post_data
    with pytest.raises(XError, match="mismatch"):
        await x.reconcile(a, result["attempt"], "790")
    post_data["author_id"] = "7"
    post_data["text"] = "something else"
    with pytest.raises(XError, match="mismatch"):
        await x.reconcile(a, result["attempt"], "790")
    post_data["text"] = "test"
    assert (await x.reconcile(a, result["attempt"], "790"))["state"] == "sent"
    assert len(f.writes) == 1


async def test_reply_thread_continues_only_its_own_chain(world):
    x, f, a = world
    await x.sync(a)
    d = ready(x, a, "one\n---\ntwo\n---\nthree", target="101")
    for expected in ("101", "701", "702"):
        d = await send(x, a, d)
        assert f.writes[-1]["reply"]["in_reply_to_tweet_id"] == expected
    assert d["state"] == "sent"
    with pytest.raises(XError, match="answered"):
        ready(x, a, "other", target="101")


async def test_thread(world):
    x, f, a = world
    d = ready(x, a, "one\n---\ntwo\n---\nthree")
    first = await send(x, a, d)
    assert first["state"] == "partial"
    f.outcomes = ["timeout"]
    second = await send(x, a, first)
    assert second["state"] == "unknown"
    with pytest.raises(XError):
        await send(x, a, second)
    assert [w["text"] for w in f.writes] == ["one", "two"]
    assert f.writes[1]["reply"]["in_reply_to_tweet_id"] == "701"


async def test_sources_and_schedule(world):
    x, f, a = world
    with x.db.tx(a) as t:
        fact = t.fact("时间", "周五", "公开公告", 0)
    d = ready(x, a, "周五", fact=fact["key"], due=f.now + 30)
    with x.db.tx(a) as t:
        t.fact("时间", "周日", "公开公告", 1)
    assert x.db.rows(a, "past")[0]["body"] == "周五"
    assert x.db.get(a, "draft", d["key"])["state"] == "stale"
    ready(x, a, "明天我会补链接", due=f.now + 30)
    await x.tick(a)
    assert not f.writes
    f.now += 31
    await x.tick(a)
    await x.tick(a)
    assert len(f.writes) == 1 and x.db.rows(a, "case")[0]["state"] == "candidate"


async def test_private_context_and_removal(world):
    x, f, a = world
    await x.sync(a)
    with x.db.tx(a) as t:
        t.put("identity", "main", dict(t.get("identity"), model=True))
        ingest(t, post("102", "9", "不相关分支"), t.get("identity"), [])
    x.ai = SimpleNamespace(
        config=SimpleNamespace(AI_ENABLED=True), chat_with_messages=AsyncMock(return_value="测试回答")
    )
    d = await x.suggest(a, "", "101")
    prompt = str(x.ai.chat_with_messages.await_args)
    assert "不相关分支" not in prompt and "怎么升级" in prompt
    d = x.review(a, d["key"], d["rev"], "approve")
    del f.posts["101"]
    with pytest.raises(XError, match="removed"):
        await send(x, a, d)
    assert not x.db.get(a, "draft", d["key"])["parts"] and not x.db.rows(a, "revision")
    assert not f.writes


async def test_revoked_lookup_preserves_draft_for_review(world):
    x, f, a = world
    await x.sync(a)
    d = ready(x, a, "草稿", target="101")
    f.posts["101"] = "forbidden"
    with pytest.raises(XError, match="forbidden"):
        await send(x, a, d)
    updated = x.db.get(a, "draft", d["key"])
    assert updated["state"] == "stale" and updated["parts"] == ["草稿"]
    assert not f.writes


async def test_public_fact_erase_after_switch(world):
    x, _, a = world
    with x.db.tx(a) as t:
        original = t.fact("公告", "旧活动", "主页", 0)
    d = x.draft(a, "旧活动", fact=original["key"])
    x.draft(a, "新活动", key=d["key"], rev=d["rev"])
    with x.db.tx(a) as t:
        t.forget("fact", original["key"], original["rev"])
    assert [r["parts"] for r in x.db.rows(a, "revision")] == [["新活动"]]


async def test_merge_only_same_branch(world):
    x, f, a = world
    info = x.identity(a)
    with x.db.tx(a) as t:
        ingest(t, post(parent="99"), info, [])
        ingest(t, post("102", "44", "已经解决", parent="99"), info, [])
        assert t.get("post", "101")["state"] == "new"
        ingest(t, post("103", "22", "解决了", parent="99"), info, [])
        assert t.get("post", "101")["state"] == "resolved"
        assert decide(t.get("post", "103")) == "resolved"
        assert len(context(t.get, "103")) == 1


async def test_media_web(client, world):
    x, _, a = world
    file = io.BytesIO()
    Image.new("RGB", (8, 8), "navy").save(file, "PNG")
    u = url(a, "edit")
    headers = web.auth(client)
    html = await (await client.get(u, headers=headers)).text()
    form = re.search('enctype="multipart/form-data">(.*?)</form>', html, re.S)[1]
    data = dict(re.findall('type="hidden" name="(.*?)" value="([^"]*)"', form))
    file.seek(0)
    data.update(image=file, alt="蓝色", source="自制", confirm="yes")
    r = await client.post(u, headers=headers, data=data, allow_redirects=False)
    assert r.status == 303, await r.text()
    img = x.db.rows(a, "media")[0]
    res = await client.get(f"/panel/x/asset/{a}/{img['key']}", headers=headers)
    assert res.content_type == "image/png" and "no-store" in res.headers["Cache-Control"]


async def test_media(world):
    x, f, a = world
    file = io.BytesIO()
    Image.new("RGB", (8, 8)).save(file, "PNG")
    await x.execute(a, "media", args(x, a, image=file.getvalue(), alt="sample", source="mine"))
    asset = x.db.rows(a, "media")[0]
    assert (await send(x, a, ready(x, a, media=asset["key"])))["state"] == "sent"
    assert f.writes[0]["media"] == {"media_ids": ["88"]}


async def test_budget_and_readonly(world):
    x, f, a = world
    x.app_cap = 1
    await x.sync(a)
    with pytest.raises(XError, match="budget"):
        await x.sync(a)
    assert x.db.usage(a) == {"mentions": 1}


@pytest.mark.parametrize("tab", TABS)
async def test_web(client, world, tab):
    x, f, a = world
    await x.sync(a)
    ready(x, a)
    r = await client.get(url(a, tab), headers=web.auth(client))
    assert r.status == 200
    body = await r.text()
    assert "dummy-secret" not in body and "文案暂缺" not in body and 'aria-current="page"' in body
    bad = await client.post(url(a, tab), headers=web.auth(client), data={"action": "publish"})
    assert bad.status == 400


def test_post_links():
    assert post_id("https://x.com/i/status/123?s=1") == post_id("https://twitter.com/name/status/123") == "123"
    assert post_id("123") == "123"
    for value in ("https://example.org/name/status/123", "https://x.com/i/status/foo", "12345678901234567890123456"):
        with pytest.raises(XError):
            post_id(value)


def test_length():
    assert segments("好" * 140)
    with pytest.raises(XError):
        segments("好" * 141)


async def test_pg(platform):
    if not (dsn := os.getenv("TEST_POSTGRES_URL")):
        pytest.skip("requires PostgreSQL")
    f = Fake()
    f.user = str(uuid.uuid4().int)[:15]
    db = Store(dsn, postgres=True)
    x = instance(f, db, platform["services"])
    try:
        aid = await connect(x)
        await x.sync(aid)
        d = ready(x, aid)
        assert (await send(x, aid, d))["state"] == "sent"
        assert x.db.usage(aid)["publish"] == 1
    finally:
        await x.close()
        db.close()
