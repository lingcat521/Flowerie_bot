"""XOAuth 失效标记集合的清除语义（xbind 登记缺口：_invalid 只增不减）。

覆盖：mark→is_authorized False→clear_invalid→True；clear 未标记账号返回 False；
exchange_code / refresh 成功（MockTransport）后自动清除；失败路径不清除；
asyncio 并发 mark/clear 不崩。

全部请求经 ``httpx.MockTransport`` 桩，不触真 API、不做真网络；凭据一律注入桩，
不含任何真实密钥（占位串 "test-secret"）。[FIXTURE]
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from src.services.x_oauth import XOAuth

ACC1 = "acc_00000001"
ACC2 = "acc_00000002"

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


class CountingTransport:
    """带请求计数与可编程路由的 MockTransport 包装。"""

    def __init__(self, routes: dict[str, list[httpx.Response]]):
        self.calls: list[httpx.Request] = []
        self.routes = routes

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


def _client_credentials() -> StubCreds:
    return StubCreds({"x_client_id": "cid-test", "x_client_secret": "test-secret"})


# ---------------------------------------------------------------- clear_invalid 基本语义


def test_mark_then_clear_restores_authorized():
    oauth = XOAuth(httpx.AsyncClient(), _client_credentials())
    assert oauth.is_authorized(ACC1) is True
    oauth.mark_invalid(ACC1)
    assert oauth.is_authorized(ACC1) is False
    # clear_invalid 返回是否实际清除；清除后 is_authorized 恢复
    assert oauth.clear_invalid(ACC1) is True
    assert oauth.is_authorized(ACC1) is True


def test_clear_invalid_unmarked_account_returns_false():
    oauth = XOAuth(httpx.AsyncClient(), _client_credentials())
    assert oauth.clear_invalid(ACC1) is False
    # 已清除后再清一次同样返回 False（幂等，无操作）
    oauth.mark_invalid(ACC1)
    assert oauth.clear_invalid(ACC1) is True
    assert oauth.clear_invalid(ACC1) is False


def test_clear_invalid_scoped_per_account():
    oauth = XOAuth(httpx.AsyncClient(), _client_credentials())
    oauth.mark_invalid(ACC1)
    oauth.mark_invalid(ACC2)
    assert oauth.clear_invalid(ACC1) is True
    assert oauth.is_authorized(ACC1) is True
    assert oauth.is_authorized(ACC2) is False  # ACC2 的标记不受影响


def test_clear_invalid_accepts_account_record_like_object():
    """与 mark_invalid/is_authorized 同口径：接受带 account_id 属性的记录对象。"""

    class _Record:
        account_id = ACC1

    oauth = XOAuth(httpx.AsyncClient(), _client_credentials())
    oauth.mark_invalid(_Record())
    assert oauth.clear_invalid(_Record()) is True
    assert oauth.is_authorized(_Record()) is True


# ---------------------------------------------------------------- 换 token 成功自动清除


async def test_exchange_code_success_clears_invalid():
    transport = CountingTransport({"POST /2/oauth2/token": [token_ok(access_token="fresh-access")]})
    oauth = XOAuth(transport.client(), _client_credentials())
    oauth.mark_invalid(ACC1)
    assert oauth.is_authorized(ACC1) is False

    result = await oauth.exchange_code(ACC1, "code-abc", "http://localhost/cb", "verifier-xyz")

    assert result.ok
    assert result.access_token == "fresh-access"
    # 成功换 token（等价人工重绑）后失效标记自动清除，无需新实例/进程重启
    assert oauth.is_authorized(ACC1) is True


async def test_refresh_short_circuits_while_invalid_existing_semantics():
    """既有语义回归：标记失效后 refresh 直接短路（不发请求）；clear_invalid 恢复后才能刷新。"""
    transport = CountingTransport({"POST /2/oauth2/token": [token_ok(access_token="fresh-access")]})
    creds = StubCreds({**_client_credentials().db, f"x:{ACC1}:refresh_token": "old-refresh"})
    oauth = XOAuth(transport.client(), creds)
    oauth.mark_invalid(ACC1)

    short = await oauth.refresh(ACC1)
    assert short.revoked and not short.ok  # 既有路径：短路、不抛崩
    assert transport.call_count == 0  # 短路：未发请求

    assert oauth.clear_invalid(ACC1) is True
    result = await oauth.refresh(ACC1)
    assert result.ok
    assert transport.call_count == 1


async def test_refresh_success_clears_flag_marked_midflight():
    """refresh 成功清除「刷新在途期间」被外部（如 mentions 401）标记的失效标记。"""
    box: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        # 模拟并发的外部标记（refresh 已通过入口短路检查，请求在途）
        if "oauth" in box:
            box["oauth"].mark_invalid(ACC1)
        return token_ok(access_token="fresh-access")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    oauth = XOAuth(client, StubCreds({**_client_credentials().db, f"x:{ACC1}:refresh_token": "old-refresh"}))
    box["oauth"] = oauth

    result = await oauth.refresh(ACC1)

    assert result.ok
    # 在途期间被打上的标记被成功路径自动清除（内部复用 _clear_invalid）
    assert oauth.is_authorized(ACC1) is True


async def test_token_failure_keeps_invalid_and_clear_works_after():
    """401 失败路径只增不减（既有语义不动）；随后 clear_invalid 仍可手动恢复。"""
    transport = CountingTransport({"POST /2/oauth2/token": [httpx.Response(401, json={"error": "invalid_token"})]})
    creds = StubCreds({**_client_credentials().db, f"x:{ACC1}:refresh_token": "old-refresh"})
    oauth = XOAuth(transport.client(), creds)

    result = await oauth.refresh(ACC1)

    assert not result.ok and result.revoked
    assert oauth.is_authorized(ACC1) is False
    assert oauth.clear_invalid(ACC1) is True
    assert oauth.is_authorized(ACC1) is True


# ---------------------------------------------------------------- 并发安全


async def test_concurrent_mark_and_clear_stay_consistent():
    """asyncio 并发 mark/clear 不崩且终态确定。

    并发安全理由：mark_invalid/clear_invalid 只做单条 set.add/set.remove，CPython
    下字节码级原子且全程无 await，任务间不存在交错窗口；token 端点写操作另有
    _locks[aid] 串行，故此处无需额外锁。
    """
    oauth = XOAuth(httpx.AsyncClient(), _client_credentials())
    accounts = [f"acc_{i:08x}" for i in range(8)]

    async def churn(account_id: str) -> None:
        for _ in range(25):
            oauth.mark_invalid(account_id)
            oauth.clear_invalid(account_id)

    await asyncio.gather(*(churn(a) for a in accounts))

    for account_id in accounts:
        # 每次 mark 后立即 clear，终态应为「未失效」
        assert oauth.is_authorized(account_id) is True


async def test_concurrent_clear_during_token_exchange_does_not_crash():
    """换 token 成功路径里自动清除与并发的手动 clear 同时发生：不抛崩、终态未失效。"""
    transport = CountingTransport({"POST /2/oauth2/token": [token_ok()]})
    oauth = XOAuth(transport.client(), _client_credentials())
    oauth.mark_invalid(ACC1)

    async def manual_clear_loop() -> None:
        for _ in range(20):
            oauth.clear_invalid(ACC1)
            await asyncio.sleep(0)

    exchange = asyncio.create_task(oauth.exchange_code(ACC1, "code-abc", "http://localhost/cb", "v"))
    clearer = asyncio.create_task(manual_clear_loop())
    result = await asyncio.gather(exchange, clearer)

    assert result[0].ok
    assert oauth.is_authorized(ACC1) is True
