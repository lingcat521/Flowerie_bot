"""X API v2 客户端单测（design.md §5 / 验收映射 4：MockTransport 全分支覆盖）。

全部请求经 ``httpx.MockTransport`` 桩，不触真 API、不做真网络；凭据一律注入桩，
不含任何真实密钥（占位串 "test-secret"）。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re

import httpx
import pytest

from src.services.x_mentions import InMemoryMentionsStore, XMentions
from src.services.x_oauth import (
    XOAuth,
    generate_code_challenge,
    generate_code_verifier,
)
from src.services.x_posts import InMemoryPostsStore, XPosts
from src.services.x_rate import XRateLimiter

TOKEN_HOST = "https://api.twitter.com"
ACC1 = "acc_00000001"


# --------------------------------------------------------------------------- 桩


@pytest.fixture(autouse=True)
def _close_httpx_clients(monkeypatch):
    """测试结束统一关闭本用例创建的 httpx.AsyncClient（含同步用例里的客户端）。"""
    created = []
    real_init = httpx.AsyncClient.__init__

    def tracking_init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        created.append(self)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", tracking_init)
    yield
    for client in created:
        if not client.is_closed:
            try:
                asyncio.run(client.aclose())
            except Exception:  # noqa: BLE001 - 清理路径不抛
                pass


class StubCreds:
    """同步凭据桩（dict 后端，密钥为占位串）。"""

    def __init__(self, values: dict[str, str] | None = None):
        self.db: dict[str, str] = dict(values or {})

    def resolve(self, ref_id: str) -> str | None:
        return self.db.get(ref_id)

    def store(self, ref_id: str, value: str) -> None:
        self.db[ref_id] = value


class StubScopes:
    def __init__(self) -> None:
        self.db: dict[str, list[str]] = {}

    def get_scopes(self, account_id: str) -> list[str]:
        return self.db.get(account_id, [])

    def set_scopes(self, account_id: str, scopes: list[str]) -> None:
        self.db[account_id] = list(scopes)


class CountingTransport:
    """带请求计数与可编程路由的 MockTransport 包装。"""

    def __init__(self, routes: dict[str, list[httpx.Response]]):
        self.calls: list[httpx.Request] = []
        self.routes = routes  # 方法+路径 → 按顺序消费的响应队列

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        key = f"{request.method} {request.url.path}"
        queue = self.routes.get(key)
        if queue is None:
            return httpx.Response(404, json={"error": f"未路由: {key}"})
        if len(queue) > 1:
            return queue.pop(0)
        return queue[0]

    @property
    def call_count(self) -> int:
        return len(self.calls)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


def token_ok(**overrides) -> httpx.Response:
    body = {"token_type": "bearer", "expires_in": 7200, "scope": "users.read tweet.read offline.access",
            "access_token": "test-access", "refresh_token": "test-refresh"}
    body.update(overrides)
    return httpx.Response(200, json=body)


def json_response(status: int, body: dict | None = None) -> httpx.Response:
    return httpx.Response(status, json=body if body is not None else {})


def basic_auth_header(client_id: str, client_secret: str) -> str:
    raw = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    return f"Basic {raw}"


class FakeClock:
    def __init__(self, now: float = 1_700_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


# --------------------------------------------------------------------------- PKCE

def test_pkce_verifier_shape():
    verifier = generate_code_verifier()
    # 64 字节 urlsafe → 86 个可打印字符（RFC 7636 要求 43~128，仅含 urlsafe 字符）
    assert re.fullmatch(r"[A-Za-z0-9_-]{43,128}", verifier)
    assert len(verifier) == 86
    assert generate_code_verifier() != generate_code_verifier()


def test_pkce_challenge_s256_vector():
    # RFC 7636 附录 B 的标准向量
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    expected = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    assert generate_code_challenge(verifier) == expected
    # 与本地直接计算一致，且无 base64 填充
    digest = hashlib.sha256(verifier.encode()).digest()
    assert generate_code_challenge(verifier) == base64.urlsafe_b64encode(digest).decode().rstrip("=")
    assert "=" not in generate_code_challenge(verifier)


# --------------------------------------------------------------------------- 授权 URL

def test_authorization_url_params():
    creds = StubCreds({"x_client_id": "cid-test", "x_client_secret": "test-secret"})
    oauth = XOAuth(httpx.AsyncClient(), creds)
    start = oauth.authorization_url("http://localhost/cb", ["tweet.read", "users.read"], "state123")
    url = httpx.URL(start.url)
    assert str(url).startswith("https://twitter.com/i/oauth2/authorize?")
    params = dict(url.params)
    assert params["response_type"] == "code"
    assert params["client_id"] == "cid-test"
    assert params["redirect_uri"] == "http://localhost/cb"
    assert params["scope"] == "tweet.read users.read"
    assert params["state"] == "state123"
    assert params["code_challenge_method"] == "S256"
    # 返回的 verifier 与 URL 里的 challenge 是一对（S256 派生）
    assert params["code_challenge"] == generate_code_challenge(start.code_verifier)
    assert start.state == "state123"


def test_authorization_url_without_client_id_raises():
    oauth = XOAuth(httpx.AsyncClient(), StubCreds())
    with pytest.raises(ValueError, match="client_id"):
        oauth.authorization_url("http://localhost/cb", ["tweet.read"], "s")


# --------------------------------------------------------------------------- 换 token

async def test_exchange_code_success():
    transport = CountingTransport({"POST /2/oauth2/token": [token_ok(access_token="test-access-1")]})
    creds = StubCreds({"x_client_id": "cid-test", "x_client_secret": "test-secret"})
    scopes = StubScopes()
    oauth = XOAuth(transport.client(), creds, scopes)
    result = await oauth.exchange_code(ACC1, "code-abc", "http://localhost/cb", "verifier-xyz")
    assert result.ok
    assert result.access_token == "test-access-1"
    assert result.refresh_token == "test-refresh"
    assert result.scopes == ["users.read", "tweet.read", "offline.access"]
    # token 落注入的凭据库（按账号 ref），实际授予 scopes 落 scope_store
    assert creds.db[f"x:{ACC1}:access_token"] == "test-access-1"
    assert creds.db[f"x:{ACC1}:refresh_token"] == "test-refresh"
    assert scopes.db[ACC1] == ["users.read", "tweet.read", "offline.access"]
    # confidential client 走 Basic 认证；form 带 PKCE 必填项
    req = transport.calls[0]
    assert req.headers["authorization"] == basic_auth_header("cid-test", "test-secret")
    form = dict(req.url.params) if req.url.params else {}
    assert form or req.content  # form 编码在 body 中
    body = req.content.decode()
    assert "grant_type=authorization_code" in body
    assert "code=code-abc" in body
    assert "code_verifier=verifier-xyz" in body


async def test_exchange_code_400_keeps_existing_authorization():
    """换 token 400 是本次授权请求参数/授权码错误，不代表已保存账号授权失效。"""
    transport = CountingTransport({"POST /2/oauth2/token": [json_response(400, {"error": "invalid_grant"})]})
    creds = StubCreds({"x_client_id": "cid-test", "x_client_secret": "test-secret"})
    oauth = XOAuth(transport.client(), creds)
    assert oauth.is_authorized(ACC1) is True
    result = await oauth.exchange_code(ACC1, "bad-code", "http://localhost/cb", "v")
    assert not result.ok
    assert not result.revoked
    assert "400" in result.error
    assert oauth.is_authorized(ACC1) is True


# --------------------------------------------------------------------------- refresh

async def test_refresh_success_stores_rotated_token():
    transport = CountingTransport({"POST /2/oauth2/token": [token_ok(access_token="new-access", refresh_token="new-refresh")]})
    creds = StubCreds({"x_client_id": "cid-test", "x_client_secret": "test-secret",
                       f"x:{ACC1}:refresh_token": "old-refresh"})
    oauth = XOAuth(transport.client(), creds)
    result = await oauth.refresh(ACC1)
    assert result.ok
    assert result.access_token == "new-access"
    assert creds.db[f"x:{ACC1}:access_token"] == "new-access"
    assert creds.db[f"x:{ACC1}:refresh_token"] == "new-refresh"
    body = transport.calls[0].content.decode()
    assert "grant_type=refresh_token" in body
    assert "refresh_token=old-refresh" in body


async def test_refresh_serializes_per_account():
    """同一账号并发刷新：共享锁串行化，第二个请求必须等第一个完整走完才发出。"""
    creds = BlockingCreds({"x_client_id": "cid-test", "x_client_secret": "test-secret",
                           f"x:{ACC1}:refresh_token": "r0"})
    transport = CountingTransport({"POST /2/oauth2/token": [
        token_ok(access_token="t1", refresh_token="r1"), token_ok(access_token="t2", refresh_token="r2")]})
    oauth = XOAuth(transport.client(), creds)

    task1 = asyncio.create_task(oauth.refresh(ACC1))
    await creds.first_store.wait()  # 第一个请求已拿到响应，正卡在写凭据（锁仍持有）
    task2 = asyncio.create_task(oauth.refresh(ACC1))
    await asyncio.sleep(0.02)
    assert transport.call_count == 1  # 第二次刷新在排队，未发出请求
    assert not task2.done()
    creds.proceed.set()
    r1, r2 = await asyncio.gather(task1, task2)
    assert transport.call_count == 2
    assert r1.access_token == "t1" and r2.access_token == "t2"
    # 后写不覆盖前者的回执：两次结果各自对应自己的响应；凭据库最终是第二次（最新）的旋转 token
    assert creds.db[f"x:{ACC1}:refresh_token"] == "r2"
    assert oauth.is_authorized(ACC1)


class BlockingCreds(StubCreds):
    """第一次 store() 阻塞到测试放行，用来制造「刷新进行中」的重叠窗口。"""

    def __init__(self, values):
        super().__init__(values)
        self.store_calls = 0
        self.first_store = asyncio.Event()
        self.proceed = asyncio.Event()

    async def store(self, ref_id: str, value: str) -> None:
        self.store_calls += 1
        if self.store_calls == 1:
            self.first_store.set()
            await self.proceed.wait()
        self.db[ref_id] = value


async def test_refresh_401_revokes_and_short_circuits():
    transport = CountingTransport({"POST /2/oauth2/token": [json_response(401, {"error": "invalid_token"})]})
    creds = StubCreds({"x_client_id": "cid-test", "x_client_secret": "test-secret",
                       f"x:{ACC1}:refresh_token": "r0"})
    oauth = XOAuth(transport.client(), creds)
    result = await oauth.refresh(ACC1)
    assert not result.ok and result.revoked
    assert oauth.is_authorized(ACC1) is False
    # 失效后再次刷新：不抛崩、不再发请求
    again = await oauth.refresh(ACC1)
    assert again.revoked
    assert transport.call_count == 1


async def test_refresh_without_refresh_token_revokes():
    oauth = XOAuth(httpx.AsyncClient(), StubCreds({"x_client_id": "cid", "x_client_secret": "test-secret"}))
    result = await oauth.refresh(ACC1)
    assert result.revoked
    assert not result.ok


# --------------------------------------------------------------------------- users/me

async def test_users_me_success_and_401():
    transport = CountingTransport({"GET /2/users/me": [
        json_response(200, {"data": {"id": "2244994945", "name": "Flowerie", "username": "flowerie"}}),
        json_response(401, {"error": "invalid_token"}),
    ]})
    creds = StubCreds({f"x:{ACC1}:access_token": "test-access"})
    oauth = XOAuth(transport.client(), creds)
    ok = await oauth.users_me(ACC1)
    assert ok.ok and ok.user == {"id": "2244994945", "name": "Flowerie", "username": "flowerie"}
    assert transport.calls[0].headers["authorization"] == "Bearer test-access"
    bad = await oauth.users_me(ACC1)
    assert not bad.ok and bad.revoked
    assert oauth.is_authorized(ACC1) is False


async def test_users_me_without_token():
    oauth = XOAuth(httpx.AsyncClient(), StubCreds())
    result = await oauth.users_me(ACC1)
    assert result.revoked and not result.ok


# --------------------------------------------------------------------------- mentions

MENTIONS_PATH = "GET /2/users/2244994945/mentions"


def mentions_page(tweet_ids: list[str], next_token: str | None = None) -> httpx.Response:
    meta: dict = {}
    if next_token:
        meta["next_token"] = next_token
    return json_response(200, {"data": [{"id": tid, "text": f"hi {tid}"} for tid in tweet_ids], "meta": meta})


async def test_mentions_pagination_and_since_id():
    transport = CountingTransport({MENTIONS_PATH: [mentions_page(["3", "2"], "tok1"), mentions_page(["1"])]})
    store = InMemoryMentionsStore()
    mentions = XMentions(transport.client(), store, credential_service=StubCreds({f"x:{ACC1}:access_token": "a"}))
    tweets = await mentions.fetch_mentions(ACC1, "2244994945", since_id="9")
    assert [t["id"] for t in tweets] == ["3", "2", "1"]
    first, second = transport.calls
    assert first.url.params["since_id"] == "9"
    assert first.url.params["max_results"] == "100"
    assert second.url.params["pagination_token"] == "tok1"
    assert second.url.params["since_id"] == "9"
    assert first.headers["authorization"] == "Bearer a"


async def test_mentions_ingest_dedup_and_watermark():
    store = InMemoryMentionsStore()
    store.mark_seen(ACC1, ["2"])  # 已见过
    mentions = XMentions(httpx.AsyncClient(), store)
    new = await mentions.ingest(ACC1, [{"id": "3"}, {"id": "2"}, {"id": "1"}])
    assert [t["id"] for t in new] == ["3", "1"]
    # 处理完后由调用方推进水位（本模块不推）
    assert store.get_watermark(ACC1) is None
    await mentions.set_watermark(ACC1, "3")
    assert await mentions.get_watermark(ACC1) == "3"
    # 重复 ingest 幂等
    again = await mentions.ingest(ACC1, [{"id": "3"}, {"id": "1"}])
    assert again == []


async def test_mentions_baseline_single_page():
    """首次绑定「从现在开始」：since_id=None 只拉第一页作基线，不回溯全部历史。"""
    transport = CountingTransport({MENTIONS_PATH: [mentions_page(["3", "2"], "tok1"),
                                                   mentions_page(["1"])]})
    mentions = XMentions(transport.client(), InMemoryMentionsStore())
    tweets = await mentions.fetch_mentions(ACC1, "2244994945")  # 无 since_id → 基线
    assert [t["id"] for t in tweets] == ["3", "2"]
    assert transport.call_count == 1
    assert "since_id" not in transport.calls[0].url.params


async def test_mentions_429_pauses_rate_limiter():
    clock = FakeClock()
    limiter = XRateLimiter(clock=clock)
    transport = CountingTransport({MENTIONS_PATH: [
        httpx.Response(429, headers={"x-rate-limit-remaining": "0", "x-rate-limit-reset": str(int(clock.now + 900))})]})
    mentions = XMentions(transport.client(), InMemoryMentionsStore(), rate_limiter=limiter)
    with pytest.raises(httpx.HTTPStatusError):
        await mentions.fetch_mentions(ACC1, "2244994945", since_id="9")
    assert limiter.is_paused(ACC1, "mentions")
    clock.now += 901
    assert not limiter.is_paused(ACC1, "mentions")


# --------------------------------------------------------------------------- posts

def test_automation_docstring_present():
    """准入项：X 自动化规则（自动回复需书面批准）必须写进模块 docstring。"""
    import src.services.x_posts as mod
    doc = mod.__doc__
    assert "自动化规则" in doc and "人工发布" in doc and "绝不自动重发" in doc


async def test_create_post_success_and_reply():
    transport = CountingTransport({"POST /2/tweets": [json_response(201, {"data": {"id": "999", "text": "hi"}})]})
    posts = XPosts(transport.client(), InMemoryPostsStore())
    record = await posts.create_post(ACC1, "hello", in_reply_to="123")
    assert record.status == "sent"
    assert record.tweet_id == "999"
    import json
    assert json.loads(transport.calls[0].content) == {"text": "hello", "reply": {"in_reply_to_tweet_id": "123"}}


async def test_create_post_failed_records_error_summary():
    transport = CountingTransport({"POST /2/tweets": [json_response(400, {"error": "invalid text"})]})
    posts = XPosts(transport.client(), InMemoryPostsStore())
    record = await posts.create_post(ACC1, "x")
    assert record.status == "failed"
    assert "HTTP 400" in record.error
    assert record.tweet_id is None


async def test_pending_receipt_never_auto_resends():
    """HTTP 成功但响应体缺 data → pending_receipt；后续核对不重发。"""
    transport = CountingTransport({"POST /2/tweets": [json_response(200, {})]})
    store = InMemoryPostsStore()
    posts = XPosts(transport.client(), store)
    record = await posts.create_post(ACC1, "hello")
    assert record.status == "pending_receipt"
    assert record.tweet_id is None
    # 人工核对（只读登记）：仍未发出、无重发
    checked = await posts.resolve_pending(record.publish_id)
    assert checked.status == "pending_receipt"
    assert transport.call_count == 1
    # 人工确认已发出：登记为 sent，仍无重发
    resolved = await posts.resolve_pending(record.publish_id, tweet_id="777")
    assert resolved.status == "sent" and resolved.tweet_id == "777"
    assert transport.call_count == 1


async def test_draft_state_machine():
    transport = CountingTransport({"POST /2/tweets": [json_response(201, {"data": {"id": "888"}})]})
    store = InMemoryPostsStore()
    posts = XPosts(transport.client(), store)
    draft_id = await posts.draft(ACC1, "draft text", in_reply_to="123")
    drafts = await posts.list_drafts(ACC1)
    assert len(drafts) == 1 and drafts[0].draft_id == draft_id and drafts[0].status == "draft"
    record = await posts.publish(draft_id)
    assert record.status == "sent" and record.tweet_id == "888"
    (draft,) = await posts.list_drafts(ACC1)
    assert draft.status == "published"
    with pytest.raises(KeyError):
        await posts.publish("draft_missing")


async def test_post_429_marks_failed_and_pauses():
    clock = FakeClock()
    transport = CountingTransport({"POST /2/tweets": [
        httpx.Response(429, headers={"x-rate-limit-remaining": "0", "x-rate-limit-reset": str(int(clock.now + 600))})]})
    limiter = XRateLimiter(clock=clock)
    posts = XPosts(transport.client(), InMemoryPostsStore(), rate_limiter=limiter)
    record = await posts.create_post(ACC1, "hi")
    assert record.status == "failed" and "429" in record.error
    assert limiter.is_paused(ACC1, "tweets")
    clock.now += 601
    assert not limiter.is_paused(ACC1, "tweets")


# --------------------------------------------------------------------------- 限流器

def test_rate_limiter_update_and_snapshot():
    clock = FakeClock()
    limiter = XRateLimiter(clock=clock)
    limiter.update(ACC1, "mentions", {"x-rate-limit-remaining": "5", "x-rate-limit-reset": str(clock.now + 900)})
    assert not limiter.is_paused(ACC1, "mentions")
    snap = limiter.snapshot()
    key = f"{ACC1}|mentions"
    assert snap[key]["remaining"] == 5
    assert snap[key]["paused"] is False
    # 额度耗尽：窗口内暂停，窗口外恢复
    limiter.update(ACC1, "mentions", {"x-rate-limit-remaining": "0", "x-rate-limit-reset": str(clock.now + 900)})
    assert limiter.is_paused(ACC1, "mentions")
    clock.now += 901
    assert not limiter.is_paused(ACC1, "mentions")


def test_rate_limiter_pause_and_window():
    clock = FakeClock()
    limiter = XRateLimiter(clock=clock)
    limiter.pause(ACC1, "tweets", clock.now + 60)
    assert limiter.is_paused(ACC1, "tweets")
    assert not limiter.is_paused(ACC1, "mentions")  # 端点间互不影响
    clock.now += 61
    assert not limiter.is_paused(ACC1, "tweets")


def test_rate_limiter_429_uses_reset_window():
    clock = FakeClock()
    limiter = XRateLimiter(clock=clock)
    until = limiter.pause_on_429(ACC1, "mentions", {"x-rate-limit-reset": str(clock.now + 300)})
    assert until == pytest.approx(clock.now + 300)
    assert limiter.is_paused(ACC1, "mentions")
    clock.now += 301
    assert not limiter.is_paused(ACC1, "mentions")


def test_rate_limiter_429_missing_reset_falls_back():
    clock = FakeClock()
    limiter = XRateLimiter(clock=clock)
    until = limiter.pause_on_429(ACC1, "mentions", {})
    assert until == pytest.approx(clock.now + 60)  # DEFAULT_429_BACKOFF
    assert limiter.is_paused(ACC1, "mentions")


def test_rate_limiter_unknown_endpoint_not_paused():
    assert not XRateLimiter().is_paused(ACC1, "tweets")


async def test_overlapping_pages_emit_each_mention_once():
    mentions = XMentions(httpx.AsyncClient(), InMemoryMentionsStore())
    batch = [{"id": "2"}, {"id": "1"}, {"id": "2"}]
    assert await mentions.ingest("acc", batch) == batch[:2]


@pytest.mark.parametrize("header", ["inf", "1e200"])
async def test_unusable_rate_reset_preserves_429_result(header):
    clock = FakeClock()
    limiter = XRateLimiter(clock=clock)
    transport = CountingTransport({"POST /2/tweets": [
        httpx.Response(429, headers={"x-rate-limit-reset": header})]})
    posts = XPosts(transport.client(), InMemoryPostsStore(), rate_limiter=limiter)
    record = await posts.publish(await posts.draft(ACC1, "hello"))
    assert record.status == "failed" and "429" in record.error
    assert limiter.snapshot()[f"{ACC1}|tweets"]["paused_until"] == clock.now + 60


def test_split_rate_headers_match_pause_snapshot():
    clock = FakeClock()
    limiter = XRateLimiter(clock=clock)
    limiter.update(ACC1, "tweets", {"x-rate-limit-reset": str(clock.now + 300)})
    limiter.update(ACC1, "tweets", {"x-rate-limit-remaining": "0"})
    assert limiter.is_paused(ACC1, "tweets")
    view = limiter.snapshot()[f"{ACC1}|tweets"]
    assert view["paused"] and view["paused_until"] == clock.now + 300


def test_overlapping_429_returns_effective_end():
    clock = FakeClock()
    limiter = XRateLimiter(clock=clock)
    limiter.pause(ACC1, "tweets", clock.now + 300)
    assert limiter.pause_on_429(ACC1, "tweets", {}) == clock.now + 300
