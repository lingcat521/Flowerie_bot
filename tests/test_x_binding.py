"""X 阶段三胶水层单测（design.md §5 / 需求 §3 / 验收映射 4）。

覆盖：绑定全流程（token 换取 → users/me → 身份模型落库 → scopes 保存 → token 只在 vault
不在表）、串行刷新（并发两个 refresh，token 端点被串行调用）、失效标记、
提及分页 + 高水位推进顺序、首次绑定「从现在开始」（无 since_id）、
拟稿 → 人工发布 → pending_receipt 不重发。

全部请求经 ``httpx.MockTransport`` 桩（[FIXTURE] 证据等级），不触真 API、不做真网络；
凭据一律注入桩或临时目录 vault，不含任何真实密钥（占位串 "test-secret"/"test-access"）。
复用 ``tests/test_x_api.py`` 的桩（StubCreds / StubScopes / CountingTransport 等）。
真账号链路 = BLOCKED BY EXTERNAL DEPENDENCY。
"""

from __future__ import annotations

import asyncio
import glob
import json

import httpx
import pytest

from src.config_store.credentials import CredentialService, FileVaultBackend
from src.config_store.store import ConfigStore
from src.repositories.account_repository import AccountRepository
from src.services.x_binding import (
    PARAM_ACCESS_TOKEN_REF,
    PARAM_REFRESH_TOKEN_REF,
    ConfigGrantedScopes,
    VaultCredentialStore,
    XBinding,
)
from src.services.x_mentions import InMemoryMentionsStore, XMentions
from src.services.x_oauth import TokenResult, XOAuth
from src.services.x_posts import InMemoryPostsStore, XPosts
from src.services.x_rate import XRateLimiter
from src.services.x_workflow import XNotBoundError, XRatePausedError, XUnauthorizedError, XWorkflow
from tests.test_x_api import (
    ACC1,
    BlockingCreds,
    CountingTransport,
    FakeClock,
    StubCreds,
    StubScopes,
    json_response,
    mentions_page,
    token_ok,
)

X_USER_ID = "2244994945"
MENTIONS_PATH = "GET /2/users/2244994945/mentions"
TWEETS_PATH = "POST /2/tweets"


def users_me_ok(user_id: str = X_USER_ID, username: str = "flowerie") -> httpx.Response:
    return json_response(200, {"data": {"id": user_id, "name": "Flowerie", "username": username}})


def bind_routes(**extra) -> dict[str, list[httpx.Response]]:
    """绑定所需路由（token + users/me），可并入额外路由（同一 transport 共享队列）。"""
    routes: dict[str, list[httpx.Response]] = {
        "POST /2/oauth2/token": [token_ok()],
        "GET /2/users/me": [users_me_ok()],
    }
    for key, value in extra.items():
        routes[key] = value
    return routes


def mentions_pages(pages: list[list[str]]) -> list[httpx.Response]:
    """[[ids], [ids], ...] → 带 next_token 串联的分页响应队列。"""
    responses: list[httpx.Response] = []
    for index, ids in enumerate(pages):
        next_token = f"tok{index + 1}" if index < len(pages) - 1 else None
        responses.append(mentions_page(ids, next_token))
    return responses


def tweets_call_count(transport: CountingTransport) -> int:
    """对 POST /2/tweets 的调用次数（断言「不重发」时排除绑定阶段的请求）。"""
    return sum(1 for c in transport.calls if c.method == "POST" and c.url.path == "/2/tweets")


def _assemble(transport: CountingTransport, repo: AccountRepository, *,
              store: InMemoryMentionsStore | None = None,
              rate_limiter=None) -> tuple[XBinding, XWorkflow]:
    """装配共享同一 oauth 的「绑定 + 工作流」（桩凭据路径，不经 vault）。"""
    client = transport.client()
    creds = StubCreds({"x_client_id": "cid-test", "x_client_secret": "test-secret"})
    oauth = XOAuth(client, creds, StubScopes())
    binding = XBinding(oauth, repo)
    posts = XPosts(client, InMemoryPostsStore(), credential_service=creds)
    mentions = XMentions(client, store or InMemoryMentionsStore(), credential_service=creds)
    workflow = XWorkflow(oauth, mentions, posts, repo, binding=binding, rate_limiter=rate_limiter)
    return binding, workflow


async def _bind(binding: XBinding, account_id: str = ACC1):
    return await binding.bind_account(account_id=account_id, code="c", redirect_uri="cb",
                                      code_verifier="v")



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


# --------------------------------------------------------------------------- 真库夹具

class _Stores:
    """真实三库（identity / config_store / vault 全部落在 tmp_path），与组合根装配同构。"""

    def __init__(self, tmp_path):
        self.repo = AccountRepository(str(tmp_path / "identity.db"))
        self.config = ConfigStore(str(tmp_path / "config_store.db"))
        self.creds = CredentialService(
            str(tmp_path / "config_store.db"),
            backend=FileVaultBackend(str(tmp_path / "vault.json")))
        self.vault = VaultCredentialStore(self.creds, self.config, self.repo)
        self.vault.store("x_client_id", "cid-test")
        self.vault.store("x_client_secret", "test-secret")

    def close(self):
        self.repo.close()
        self.config.close()
        self.creds.close()


@pytest.fixture
def stores(tmp_path):
    bundle = _Stores(tmp_path)
    yield bundle
    bundle.close()


def _files_text(tmp_path, pattern: str) -> str:
    """读 tmp_path 下匹配文件的全部字节（含 -wal/-shm：WAL 未检查点时数据在旁路文件）。"""
    chunks: list[str] = []
    for path in sorted(glob.glob(str(tmp_path / pattern))):
        with open(path, "rb") as fh:
            chunks.append(fh.read().decode("utf-8", "ignore"))
    return "\n".join(chunks)


# --------------------------------------------------------------------------- 桩 OAuth（测串行用）

class NonSerializingOAuth(XOAuth):
    """自身不做串行的 OAuth 桩（refresh 不加锁）：用来证明 XBinding.refresh_serial 的编排锁。

    若编排层不串行，两个并发 refresh 会让 ``active`` 出现 2（peak==2）。
    """

    def __init__(self):
        super().__init__(httpx.AsyncClient(), StubCreds())
        self.active = 0
        self.peak = 0

    async def refresh(self, account) -> TokenResult:
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(0.02)
        self.active -= 1
        return TokenResult(ok=True, access_token=f"t{self.peak}")


# --------------------------------------------------------------------------- 绑定全流程

async def test_bind_account_full_flow_real_vault(stores, tmp_path):
    """绑定全流程：换 token → users/me → 身份模型落库 → scopes 保存 → token 只在 vault 不在表。"""
    transport = CountingTransport(bind_routes())
    client = transport.client()
    oauth = XOAuth(client, stores.vault, ConfigGrantedScopes(stores.config))
    binding = XBinding(oauth, stores.repo, vault=stores.vault)

    result = await binding.bind_account(code="code-abc", redirect_uri="http://localhost/cb",
                                        code_verifier="v-xyz")

    assert result.ok
    assert result.user == {"id": X_USER_ID, "name": "Flowerie", "username": "flowerie"}
    assert result.scopes == ["users.read", "tweet.read", "offline.access"]

    # ---- 身份模型落库（字段裁决见 x_binding 模块 docstring）
    platform = stores.repo.list_platforms()[0]
    assert platform.platform_id == "x" and platform.kind == "x" and platform.built_in
    account = stores.repo.get(result.account_id)
    assert account.platform_id == "x" and account.status == "active"
    assert account.display_name == "flowerie"
    connection = stores.repo.get_connection(result.connection_id)
    assert connection.transport == "x_api" and connection.protocol == "x_api"
    assert connection.status == "online" and connection.impl_hint == "x-api-v2"
    binding_row = stores.repo.get_binding(result.binding_id)
    assert binding_row.role == "both"
    assert binding_row.self_identity == {"platform": "x", "user_id": X_USER_ID}
    # 按 self 身份反查可用（get_binding_by_self）
    assert stores.repo.get_binding_by_self("x", X_USER_ID).binding_id == result.binding_id

    # ---- 实际授予 scopes 存 config_store 账号作用域（不参与继承）
    meta = stores.config.get_key_meta("x.granted_scopes")
    assert meta.scope_kind == "account" and meta.inheritable is False
    scope_store = ConfigGrantedScopes(stores.config)
    assert scope_store.get_scopes(result.account_id) == ["users.read", "tweet.read", "offline.access"]

    # ---- token 只在 vault 不在任何表：connection_params 只存 ref_id
    params = stores.config.list_connection_params(result.connection_id)
    assert set(params) == {PARAM_ACCESS_TOKEN_REF, PARAM_REFRESH_TOKEN_REF}
    assert all(v.startswith("cref_") for v in params.values())
    # 明文经 ref 可取回（仅服务端内部 resolve 路径）
    assert stores.vault.resolve(f"x:{result.account_id}:access_token") == "test-access"
    assert stores.vault.resolve(f"x:{result.account_id}:refresh_token") == "test-refresh"
    # credential_refs 行：kind=oauth_refresh、status=configured
    oauth_refs = [r for r in stores.creds.list() if r["kind"] == "oauth_refresh"]
    assert len(oauth_refs) == 2
    assert all(r["status"] == "configured" for r in oauth_refs)

    # ---- 库表字节级扫描：config_store.db* / identity.db* 不得出现 token 明文
    config_text = _files_text(tmp_path, "config_store.db*")
    identity_text = _files_text(tmp_path, "identity.db*")
    for secret in ("test-access", "test-refresh"):
        assert secret not in config_text, "token 明文泄漏进 config_store 库表"
        assert secret not in identity_text, "token 明文泄漏进 identity 库表"
    # vault（FileVaultBackend 回落方案，design.md §3 如实登记为非加密）持有明文
    with open(tmp_path / "vault.json", encoding="utf-8") as fh:
        assert "test-access" in fh.read()


async def test_bind_account_token_failure_leaves_no_identity(stores):
    """换 token 失败（400）：不创建任何身份记录，且不把既有账号误标为授权失效。"""
    transport = CountingTransport({
        "POST /2/oauth2/token": [json_response(400, {"error": "invalid_grant"})],
    })
    oauth = XOAuth(transport.client(), stores.vault, ConfigGrantedScopes(stores.config))
    binding = XBinding(oauth, stores.repo, vault=stores.vault)

    result = await binding.bind_account(code="bad", redirect_uri="http://localhost/cb",
                                        code_verifier="v")

    assert not result.ok and not result.revoked
    assert result.account_id and oauth.is_authorized(result.account_id)
    assert "400" in result.error
    assert stores.repo.list() == []
    assert stores.repo.list_platforms() == []


async def test_bind_account_users_me_401_leaves_no_identity(stores):
    """换 token 成功但 users/me 401：不落身份记录，标记授权失效。"""
    transport = CountingTransport(bind_routes() | {
        "GET /2/users/me": [json_response(401, {"error": "invalid_token"})],
    })
    oauth = XOAuth(transport.client(), stores.vault, ConfigGrantedScopes(stores.config))
    binding = XBinding(oauth, stores.repo, vault=stores.vault)

    result = await binding.bind_account(code="c", redirect_uri="http://localhost/cb",
                                        code_verifier="v")

    assert not result.ok and result.revoked
    assert stores.repo.list() == []
    assert not oauth.is_authorized(result.account_id)


async def test_rebind_reuses_connection_and_rotates_tokens(stores):
    """重绑沿用同一 connection/binding，token ref 被 rotate（cref 不增、值更新）。"""
    transport = CountingTransport(bind_routes(
        **{
            "POST /2/oauth2/token": [
                token_ok(access_token="access-1", refresh_token="refresh-1"),
                token_ok(access_token="access-2", refresh_token="refresh-2"),
            ],
            "GET /2/users/me": [users_me_ok(), users_me_ok()],
        }))
    client = transport.client()
    oauth = XOAuth(client, stores.vault, ConfigGrantedScopes(stores.config))
    binding = XBinding(oauth, stores.repo, vault=stores.vault)

    first = await binding.bind_account(account_id=ACC1, code="c1", redirect_uri="cb",
                                       code_verifier="v")
    access_ref = stores.config.get_connection_param(first.connection_id, PARAM_ACCESS_TOKEN_REF)
    assert stores.vault.resolve(f"x:{ACC1}:access_token") == "access-1"

    second = await binding.bind_account(account_id=ACC1, code="c2", redirect_uri="cb",
                                        code_verifier="v")

    assert second.ok
    assert second.account_id == ACC1
    assert second.connection_id == first.connection_id
    assert second.binding_id == first.binding_id
    # 同一个 cref 被 rotate（不新增引用），vault 里是新 token
    assert stores.config.get_connection_param(first.connection_id, PARAM_ACCESS_TOKEN_REF) == access_ref
    assert stores.vault.resolve(f"x:{ACC1}:access_token") == "access-2"
    assert stores.vault.resolve(f"x:{ACC1}:refresh_token") == "refresh-2"
    assert len([r for r in stores.creds.list() if r["kind"] == "oauth_refresh"]) == 2


async def test_rebind_restores_status_after_invalidate(stores):
    """失效标记（account=disabled / connection=degraded）在重绑后恢复 active/online。"""
    transport = CountingTransport(bind_routes(
        **{
            "POST /2/oauth2/token": [token_ok(), token_ok()],
            "GET /2/users/me": [users_me_ok(), users_me_ok()],
        }))
    client = transport.client()
    oauth = XOAuth(client, stores.vault, ConfigGrantedScopes(stores.config))
    binding = XBinding(oauth, stores.repo, vault=stores.vault)

    first = await binding.bind_account(account_id=ACC1, code="c1", redirect_uri="cb",
                                       code_verifier="v")
    binding.invalidate(ACC1, reason="测试失效")
    assert stores.repo.get(ACC1).status == "disabled"
    assert stores.repo.get_connection(first.connection_id).status == "degraded"
    assert not oauth.is_authorized(ACC1)

    second = await binding.bind_account(account_id=ACC1, code="c2", redirect_uri="cb",
                                        code_verifier="v")
    assert second.ok
    assert stores.repo.get(ACC1).status == "active"
    assert stores.repo.get_connection(first.connection_id).status == "online"
    # v4.1 起换 token 成功会自动清除原实例上的失效标记（无需新建实例）
    assert oauth.is_authorized(ACC1) is True


# --------------------------------------------------------------------------- 串行刷新

async def test_refresh_serial_holds_binding_level_lock():
    """编排层串行证明：底层 OAuth 故意不串行（NonSerializingOAuth），两个并发
    refresh_serial 仍被编排锁排队——peak 并发必为 1。"""
    oauth = NonSerializingOAuth()
    binding = XBinding(oauth, AccountRepository(":memory:"))

    r1, r2 = await asyncio.gather(binding.refresh_serial(ACC1), binding.refresh_serial(ACC1))

    assert oauth.peak == 1, "编排锁失效：两个刷新并发进入了临界区"
    assert r1.ok and r2.ok


async def test_refresh_serial_token_endpoint_called_serially():
    """端到端：并发两个 refresh_serial，token 端点被串行调用（第二个请求在第一个
    完整写回凭据前绝不发出）。"""
    creds = BlockingCreds({"x_client_id": "cid-test", "x_client_secret": "test-secret",
                           f"x:{ACC1}:refresh_token": "r0"})
    transport = CountingTransport({"POST /2/oauth2/token": [
        token_ok(access_token="t1", refresh_token="r1"), token_ok(access_token="t2", refresh_token="r2")]})
    oauth = XOAuth(transport.client(), creds)
    binding = XBinding(oauth, AccountRepository(":memory:"))

    task1 = asyncio.create_task(binding.refresh_serial(ACC1))
    await creds.first_store.wait()  # 第一个刷新已拿到响应、正卡在写凭据（锁仍持有）
    task2 = asyncio.create_task(binding.refresh_serial(ACC1))
    await asyncio.sleep(0.02)
    assert transport.call_count == 1  # 第二次刷新在排队，token 端点未被并发调用
    assert not task2.done()
    creds.proceed.set()
    r1, r2 = await asyncio.gather(task1, task2)
    assert transport.call_count == 2
    assert r1.ok and r2.ok
    # 凭据库最终是第二次（最新）的旋转 token
    assert creds.db[f"x:{ACC1}:refresh_token"] == "r2"


async def test_refresh_revoked_invalidates_identity():
    """刷新 401 → 自动 invalidate：account→disabled、connection→degraded、note 记成因。"""
    transport = CountingTransport(bind_routes(
        **{"POST /2/oauth2/token": [token_ok(), json_response(401, {"error": "invalid_token"})]}))
    creds = StubCreds({"x_client_id": "cid-test", "x_client_secret": "test-secret"})
    oauth = XOAuth(transport.client(), creds, StubScopes())
    repo = AccountRepository(":memory:")
    binding = XBinding(oauth, repo)

    bound = await binding.bind_account(account_id=ACC1, code="c", redirect_uri="cb",
                                       code_verifier="v")
    assert bound.ok

    result = await binding.refresh_serial(ACC1)

    assert not result.ok and result.revoked
    account = repo.get(ACC1)
    assert account.status == "disabled"
    assert "刷新失败" in account.note
    assert repo.get_connection(bound.connection_id).status == "degraded"
    assert not oauth.is_authorized(ACC1)


# --------------------------------------------------------------------------- invalidate

async def test_invalidate_field_choices_and_note():
    """invalidate 直接调用：account=disabled+note 成因，connection=degraded，其余字段不变。"""
    transport = CountingTransport(bind_routes())
    oauth = XOAuth(transport.client(), StubCreds(), StubScopes())
    repo = AccountRepository(":memory:")
    binding = XBinding(oauth, repo)

    bound = await binding.bind_account(account_id=ACC1, code="c", redirect_uri="cb",
                                       code_verifier="v")
    binding.invalidate(ACC1, reason="token 撤销")

    account = repo.get(ACC1)
    assert account.status == "disabled"
    assert "X 授权失效" in account.note and "token 撤销" in account.note
    connection = repo.get_connection(bound.connection_id)
    assert connection.status == "degraded"
    # transport/protocol 等字段保持不变（只改状态）
    assert connection.protocol == "x_api" and connection.transport == "x_api"
    assert not oauth.is_authorized(ACC1)


# --------------------------------------------------------------------------- 提及编排

class WatermarkObservingTransport(CountingTransport):
    """每个提及请求记录当下水位，用来证明「分页全部拉完才推进水位」。"""

    def __init__(self, routes, store: InMemoryMentionsStore):
        super().__init__(routes)
        self.store = store
        self.watermarks: list[str | None] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if "mentions" in request.url.path:
            self.watermarks.append(self.store.get_watermark(ACC1))
        return super().handler(request)


async def test_poll_mentions_advances_watermark_only_after_all_pages():
    """分页全部拉完才推进高水位：翻后续页时水位仍是旧值，全部去重落库后才推进。"""
    store = InMemoryMentionsStore()
    transport = WatermarkObservingTransport(
        bind_routes(**{MENTIONS_PATH: mentions_pages([["10", "9"], ["12", "11"], ["8"], []])}),
        store)
    repo = AccountRepository(":memory:")
    binding, workflow = _assemble(transport, repo, store=store)
    await _bind(binding)

    # 首次绑定「从现在开始」：无水位 → 基线模式只拉第一页（尽管有 next_token）
    first = await workflow.poll_mentions(ACC1)
    assert [t["id"] for t in first] == ["10", "9"]
    assert transport.call_count == 3  # 绑定 2 次 + 基线 1 页
    assert store.get_watermark(ACC1) == "10"

    # 第二轮：两分页全部拉完、去重落库后，水位才推进
    second = await workflow.poll_mentions(ACC1)
    # 第 2/3/4 个提及请求发出时水位仍是 "10"（分页中途不推进）
    assert transport.watermarks == [None, "10", "10", "10"]
    assert [t["id"] for t in second] == ["12", "11", "8"]  # "9" 已见过被去重
    assert store.get_watermark(ACC1) == "12"

    # 第三轮：无新提及 → 水位不动、返回空
    third = await workflow.poll_mentions(ACC1)
    assert third == []
    assert store.get_watermark(ACC1) == "12"


async def test_poll_mentions_watermark_never_regresses():
    """水位只进不退：本批全部比现水位旧时（异常/重放），水位保持。"""
    store = InMemoryMentionsStore()
    store.set_watermark(ACC1, "100")
    store.mark_seen(ACC1, ["101"])
    transport = CountingTransport(
        bind_routes(**{MENTIONS_PATH: [mentions_page(["90", "80"])]}))
    repo = AccountRepository(":memory:")
    binding, workflow = _assemble(transport, repo, store=store)

    bound = await _bind(binding)
    assert bound.ok
    new_tweets = await workflow.poll_mentions(ACC1)

    assert [t["id"] for t in new_tweets] == ["90", "80"]
    assert store.get_watermark(ACC1) == "100"  # 未回退


async def test_poll_mentions_401_invalidates_and_returns_empty():
    """拉提及 401 → 标记授权失效（身份表落 disabled/degraded）并返回空列表，水位不推进。"""
    store = InMemoryMentionsStore()
    store.set_watermark(ACC1, "5")
    transport = CountingTransport(
        bind_routes(**{MENTIONS_PATH: [json_response(401, {"error": "invalid_token"})]}))
    repo = AccountRepository(":memory:")
    binding, workflow = _assemble(transport, repo, store=store)

    bound = await _bind(binding)
    result = await workflow.poll_mentions(ACC1)

    assert result == []
    assert store.get_watermark(ACC1) == "5"  # 失败不推进
    assert not workflow._oauth.is_authorized(ACC1)
    assert repo.get(ACC1).status == "disabled"
    assert repo.get_connection(bound.connection_id).status == "degraded"


async def test_poll_mentions_skips_when_unauthorized():
    """授权已失效（is_authorized=False）：零请求、直接返回空。"""
    store = InMemoryMentionsStore()
    transport = CountingTransport(bind_routes(**{MENTIONS_PATH: [mentions_page(["1"])]}))
    repo = AccountRepository(":memory:")
    binding, workflow = _assemble(transport, repo, store=store)

    await _bind(binding)
    binding.invalidate(ACC1, "测试失效")

    assert await workflow.poll_mentions(ACC1) == []
    assert transport.call_count == 2  # 仅绑定阶段的 2 次请求


async def test_poll_mentions_skips_when_rate_paused():
    """提及端点在 429 暂停窗口内：零请求、直接返回空。"""
    clock = FakeClock()
    limiter = XRateLimiter(clock=clock)
    store = InMemoryMentionsStore()
    transport = CountingTransport(bind_routes(**{MENTIONS_PATH: [mentions_page(["1"])]}))
    repo = AccountRepository(":memory:")
    binding, workflow = _assemble(transport, repo, store=store, rate_limiter=limiter)

    await _bind(binding)
    limiter.pause(ACC1, "mentions", clock.now + 300)

    assert await workflow.poll_mentions(ACC1) == []
    assert transport.call_count == 2  # 仅绑定阶段的 2 次请求


async def test_poll_mentions_unbound_account_raises():
    repo = AccountRepository(":memory:")
    _, workflow = _assemble(CountingTransport(bind_routes()), repo)
    with pytest.raises(XNotBoundError, match="未绑定"):
        await workflow.poll_mentions(ACC1)


# --------------------------------------------------------------------------- 拟稿 + 人工发布

async def test_draft_publish_pending_receipt_never_resends():
    """拟稿 → 人工发布 → 写请求已发出未收到回执（pending_receipt）→ 绝不自动重发。"""
    store = InMemoryMentionsStore()
    transport = CountingTransport(bind_routes(**{TWEETS_PATH: [json_response(200, {})]}))
    repo = AccountRepository(":memory:")
    binding, workflow = _assemble(transport, repo, store=store)

    bound = await _bind(binding)
    mention = {"id": "555", "text": "@flowerie 你好"}
    draft_id = await workflow.prepare_reply_draft(bound.account_id, "你好呀", mention=mention)

    draft = await workflow._posts.get_draft(draft_id)
    assert draft.status == "draft" and draft.in_reply_to == "555"

    record = await workflow.publish_draft(draft_id)
    assert record.status == "pending_receipt"
    assert record.tweet_id is None
    assert tweets_call_count(transport) == 1

    # 人工核对（不传 tweet_id）：保持 pending、不重发
    checked = await workflow._posts.resolve_pending(record.publish_id)
    assert checked.status == "pending_receipt"
    # 人工确认已发出：登记 sent，仍然只有一次写请求
    resolved = await workflow._posts.resolve_pending(record.publish_id, tweet_id="777")
    assert resolved.status == "sent" and resolved.tweet_id == "777"
    assert tweets_call_count(transport) == 1
    # 草稿已标记 published
    assert (await workflow._posts.get_draft(draft_id)).status == "published"


async def test_publish_draft_reply_payload_and_authorization_gate():
    """人工发布成功（回复体含 reply.in_reply_to_tweet_id）；授权失效后禁止发布。"""
    store = InMemoryMentionsStore()
    transport = CountingTransport(
        bind_routes(**{TWEETS_PATH: [json_response(201, {"data": {"id": "888", "text": "ok"}})]}))
    repo = AccountRepository(":memory:")
    binding, workflow = _assemble(transport, repo, store=store)

    bound = await _bind(binding)
    with pytest.raises(ValueError, match="in_reply_to"):
        await workflow.prepare_reply_draft(bound.account_id, "裸帖")

    draft_id = await workflow.prepare_reply_draft(bound.account_id, "回复", in_reply_to="555")
    record = await workflow.publish_draft(draft_id)
    assert record.status == "sent" and record.tweet_id == "888"
    assert json.loads(transport.calls[-1].content) == {
        "text": "回复", "reply": {"in_reply_to_tweet_id": "555"}}

    # 授权失效后禁止发布（前置检查，不发出请求）
    binding.invalidate(ACC1, "测试失效")
    draft_id2 = await workflow.prepare_reply_draft(bound.account_id, "再回一条", in_reply_to="556")
    with pytest.raises(XUnauthorizedError):
        await workflow.publish_draft(draft_id2)
    assert tweets_call_count(transport) == 1


async def test_publish_draft_refuses_while_rate_paused():
    clock = FakeClock()
    limiter = XRateLimiter(clock=clock)
    store = InMemoryMentionsStore()
    transport = CountingTransport(
        bind_routes(**{TWEETS_PATH: [json_response(201, {"data": {"id": "9"}})]}))
    repo = AccountRepository(":memory:")
    binding, workflow = _assemble(transport, repo, store=store, rate_limiter=limiter)

    bound = await _bind(binding)
    draft_id = await workflow.prepare_reply_draft(bound.account_id, "hi", in_reply_to="555")
    limiter.pause(ACC1, "tweets", clock.now + 120)

    with pytest.raises(XRatePausedError):
        await workflow.publish_draft(draft_id)
    assert tweets_call_count(transport) == 0


def test_no_automatic_reply_contract():
    """准入项：X 自动化规则必须写进 x_workflow 模块 docstring，且首发只做人工发布。"""
    import src.services.x_workflow as mod

    doc = mod.__doc__
    assert "自动化规则" in doc and "书面批准" in doc
    assert "人工发布" in doc and "绝不自动重发" in doc
    # 编排层不得提供任何自动回复入口
    assert not any(name.startswith("auto") for name in dir(mod.XWorkflow))


@pytest.mark.parametrize("mention", [{"text": "no id"}, {"id": None}, {"id": "  "}])
async def test_reply_draft_requires_present_target(mention):
    transport = CountingTransport(bind_routes())
    repo = AccountRepository(":memory:")
    try:
        _, workflow = _assemble(transport, repo)
        with pytest.raises(ValueError, match="in_reply_to"):
            await workflow.prepare_reply_draft(ACC1, "回复", mention=mention)
        assert await workflow._posts.list_drafts(ACC1) == []
    finally:
        repo.close()
