"""X 后台轮询编排 + 草稿-发布闭环单测（design.md §5 / 验收映射 4：MockTransport 全分支覆盖）。

全部请求经 ``httpx.MockTransport`` 桩，不触真 API、不做真网络；凭据一律注入桩，
不含任何真实密钥（占位串）。本文件覆盖：

- run_once 五路裁决：正常 / 探测未授权（不 invalidate）/ 401 标记失效（恰好一次）/
  429 暂停（窗口 + 下一轮不再请求）/ 网络异常（指数退避 1x 2x 4x 封顶 + 成功归零）；
- run_forever 优雅停止（当前轮跑完即退出、睡眠期间停止立即醒来）；
- 隐私边界：PollResult 序列化与日志都不含提及正文 / 草稿全文；
- XPublishWorkflow：拟稿 → 人工发布 → pending_receipt「结果待核对」→ reconcile 幂等闭环。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

import httpx
import pytest

from src.identity.models import AccountBinding, AccountRecord, ConnectionRecord
from src.repositories.account_repository import AccountRepository
from src.services.x_mentions import InMemoryMentionsStore, XMentions
from src.services.x_oauth import XOAuth
from src.services.x_poller import (
    REASON_OK,
    REASON_RATE_PAUSED,
    REASON_TRANSIENT,
    REASON_UNAUTHORIZED,
    REASON_UNBOUND,
    PollResult,
    XMentionsPollLoop,
    XPublishWorkflow,
)
from src.services.x_posts import InMemoryPostsStore, XPosts
from src.services.x_rate import XRateLimiter
from src.services.x_workflow import XUnauthorizedError, XWorkflow

ACC1 = "acc_00000001"
ACC2 = "acc_00000002"
X_USER_ID = "2244994945"
MENTIONS_PATH = f"GET /2/users/{X_USER_ID}/mentions"
POSTS_PATH = "POST /2/tweets"

SECRET_MENTION_TEXT = "超级隐私提及正文-DO-NOT-LEAK-1234567890"


# --------------------------------------------------------------------------- 桩


class StubCreds:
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


class FakeClock:
    """可推进的注入时钟（run_once 的 started_at/finished_at 与 ledger 共用）。"""

    def __init__(self, now: float = 1_700_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class ScriptedTransport:
    """按脚本回放的 MockTransport：元素是 httpx.Response 或异常实例。"""

    def __init__(self, script: list, on_request=None):
        self.script = list(script)
        self.calls: list[httpx.Request] = []
        self.on_request = on_request

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.on_request is not None:
            self.on_request(request)
        if not self.script:
            return httpx.Response(404, json={"error": "脚本耗尽"})
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))

    def mention_calls(self) -> int:
        return sum(1 for c in self.calls if c.url.path.endswith("/mentions"))

    def tweets_calls(self) -> int:
        return sum(1 for c in self.calls if c.method == "POST" and c.url.path == "/2/tweets")


def mentions_page(tweet_ids: list[str], *, text: str = "hi", next_token: str | None = None) -> httpx.Response:
    meta: dict = {}
    if next_token:
        meta["next_token"] = next_token
    return httpx.Response(200, json={"data": [{"id": tid, "text": f"{text} {tid}"} for tid in tweet_ids],
                                     "meta": meta})


def rate_429(clock: FakeClock, *, reset_in: float = 900.0) -> httpx.Response:
    return httpx.Response(429, headers={"x-rate-limit-remaining": "0",
                                        "x-rate-limit-reset": str(int(clock.now + reset_in))})


class FakeSleep:
    """记录延迟、可在第 n 次入睡后置位 stop_event 的假睡眠。"""

    def __init__(self, stop_event: asyncio.Event | None = None, stop_after: int = 0):
        self.delays: list[float] = []
        self._stop_event = stop_event
        self._stop_after = stop_after

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        if self._stop_event is not None and len(self.delays) >= self._stop_after:
            self._stop_event.set()


def bound_repo(account_id: str = ACC1, user_id: str = X_USER_ID) -> AccountRepository:
    """带 X 绑定的身份仓库（XWorkflow.find_x_binding 需要 protocol=x_api 的绑定）。"""
    repo = AccountRepository(":memory:")
    now = time.time()
    repo.upsert(AccountRecord(account_id=account_id, platform_id="x", display_name="X 测试号",
                              created_at=now, updated_at=now))
    repo.upsert_connection(ConnectionRecord(connection_id="conn_test1", transport="http_poll",
                                            protocol="x_api", created_at=now, updated_at=now))
    repo.upsert_binding(AccountBinding(binding_id="bind_test1", account_id=account_id,
                                        connection_id="conn_test1",
                                        self_identity={"platform": "x", "user_id": user_id}))
    return repo


def make_loop(
    transport: ScriptedTransport,
    *,
    ledger: XRateLimiter | None = None,
    invalidator=None,
    pause_until=None,
    clock: FakeClock | None = None,
    interval: float = 60.0,
    backoff_base: float = 1.0,
    backoff_max: float = 4.0,
    sleep=None,
    store: InMemoryMentionsStore | None = None,
    bound_account: str = ACC1,
) -> tuple[XMentionsPollLoop, XWorkflow, XOAuth]:
    """装配共享 oauth / workflow 的轮询编排器（rate_ledger 与 workflow 共用同一 ledger）。"""
    creds = StubCreds({"x_client_id": "cid-test", "x_client_secret": "test-secret",
                       f"x:{bound_account}:access_token": "a"})
    client = transport.client()
    oauth = XOAuth(client, creds, StubScopes())
    mentions = XMentions(client, store or InMemoryMentionsStore(), credential_service=creds, rate_limiter=ledger)
    posts = XPosts(client, InMemoryPostsStore(), credential_service=creds)
    workflow = XWorkflow(oauth, mentions, posts, bound_repo(bound_account),
                         binding=None, rate_limiter=ledger)
    loop = XMentionsPollLoop(oauth, workflow, interval_getter=lambda: interval,
                             clock=clock or FakeClock(), rate_ledger=ledger,
                             pause_until=pause_until, invalidator=invalidator,
                             backoff_base=backoff_base, backoff_max=backoff_max, sleep=sleep)
    return loop, workflow, oauth


class InvalidatorSpy:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def __call__(self, account_id: str, reason: str) -> None:
        self.calls.append((account_id, reason))


# --------------------------------------------------------------- run_once：五路裁决


async def test_run_once_ok_counts_and_ids_only():
    """正常路径：注入时钟生效；结果只有计数与 ID 列表，正文当场丢弃；水位已推进。"""
    clock = FakeClock()
    store = InMemoryMentionsStore()
    transport = ScriptedTransport([mentions_page(["3", "2"], text=SECRET_MENTION_TEXT)])
    loop, workflow, _ = make_loop(transport, clock=clock, store=store)

    result = await loop.run_once(ACC1)

    assert result.reason == REASON_OK
    assert result.request_sent is True and result.skipped is False
    assert result.new_count == 2
    assert result.new_ids == ["3", "2"]
    assert result.started_at == clock.now and result.finished_at == clock.now
    # 水位由 workflow 内部推进（先入库去重、全部分页处理完才推进）
    assert store.get_watermark(ACC1) == "3"
    assert store.is_seen(ACC1, "3") and store.is_seen(ACC1, "2")
    assert transport.mention_calls() == 1


async def test_run_once_unauthorized_skips_without_invalidating():
    """探测未授权：跳过、不发请求、不调 invalidate（探测失效 ≠ 标记失效）。"""
    spy = InvalidatorSpy()
    transport = ScriptedTransport([mentions_page(["3"])])
    loop, _, oauth = make_loop(transport, invalidator=spy)
    oauth.mark_invalid(ACC1)

    result = await loop.run_once(ACC1)

    assert result.reason == REASON_UNAUTHORIZED
    assert result.skipped is True and result.request_sent is False
    assert result.invalidated is False
    assert spy.calls == []
    assert transport.calls == []


async def test_run_once_401_invalidates_exactly_once():
    """401 → invalidate 恰好一次；下一轮起进入「探测未授权」跳过，不重复登记。"""
    spy = InvalidatorSpy()
    transport = ScriptedTransport([httpx.Response(401, json={"error": "invalid_token"}),
                                   mentions_page(["3"])])
    loop, _, oauth = make_loop(transport, invalidator=spy)

    first = await loop.run_once(ACC1)
    assert first.reason == REASON_UNAUTHORIZED
    assert first.invalidated is True and first.request_sent is True
    assert len(spy.calls) == 1
    assert spy.calls[0] == (ACC1, "提及轮询 401（拉取返回 401）")

    # 授权标记已被翻转（workflow 的 mark_invalid），第二轮跳过、不再登记
    second = await loop.run_once(ACC1)
    assert second.reason == REASON_UNAUTHORIZED
    assert second.invalidated is False and second.request_sent is False
    assert len(spy.calls) == 1
    assert transport.mention_calls() == 1


async def test_run_once_429_pauses_and_next_round_makes_no_request():
    """429 → 按响应窗口暂停（ledger + 注入 pause_until 通知）；下一轮窗口内不再请求。"""
    clock = FakeClock()
    ledger = XRateLimiter(clock=clock)
    pauses: list[tuple[str, float]] = []
    transport = ScriptedTransport([rate_429(clock)])
    loop, _, _ = make_loop(transport, ledger=ledger, clock=clock,
                           pause_until=lambda aid, until: pauses.append((aid, until)))

    result = await loop.run_once(ACC1)

    assert result.reason == REASON_RATE_PAUSED
    assert result.request_sent is True and result.paused_until == clock.now + 900
    assert pauses == [(ACC1, clock.now + 900)]
    assert ledger.is_paused(ACC1, "mentions")

    # 第二轮：窗口未过 → 跳过，不发请求
    second = await loop.run_once(ACC1)
    assert second.reason == REASON_RATE_PAUSED
    assert second.request_sent is False and second.skipped is True
    assert transport.mention_calls() == 1


async def test_run_once_rate_exhausted_pause_is_reported():
    """额度耗尽（remaining=0 且 reset 未到）同样裁决 rate_paused（x_rate 的 ledger 语义）。"""
    clock = FakeClock()
    ledger = XRateLimiter(clock=clock)
    transport = ScriptedTransport([
        httpx.Response(200, json={"data": [], "meta": {}},
                       headers={"x-rate-limit-remaining": "0",
                                "x-rate-limit-reset": str(int(clock.now + 600))}),
    ])
    loop, _, _ = make_loop(transport, ledger=ledger, clock=clock)

    result = await loop.run_once(ACC1)

    assert result.reason == REASON_RATE_PAUSED
    assert result.paused_until == clock.now + 600


async def test_run_once_transient_exponential_backoff_caps_and_resets():
    """网络异常：退避序列 1x/2x/4x 封顶；成功后归零，再次异常从 1x 重新开始。"""
    transport = ScriptedTransport([
        httpx.ConnectError("boom-1"),
        httpx.ConnectError("boom-2"),
        httpx.ConnectTimeout("boom-3"),
        httpx.ConnectError("boom-4"),
        mentions_page(["9"]),
        httpx.ConnectError("boom-5"),
    ])
    loop, _, _ = make_loop(transport, backoff_base=1.0, backoff_max=4.0)

    delays = [(await loop.run_once(ACC1)).retry_delay for _ in range(4)]
    assert delays == [1.0, 2.0, 4.0, 4.0]

    ok = await loop.run_once(ACC1)
    assert ok.reason == REASON_OK and ok.new_ids == ["9"]

    again = await loop.run_once(ACC1)
    assert again.reason == REASON_TRANSIENT and again.retry_delay == 1.0
    assert again.error == "ConnectError"


async def test_run_once_unbound_workflow_error_is_structured():
    """工作流拒绝（未绑定 X 身份）：结构化成 unbound，按正常间隔下轮再试，不退避。"""
    repo = AccountRepository(":memory:")  # 无任何 X 绑定
    creds = StubCreds({"x_client_id": "cid", "x_client_secret": "sec"})
    client = httpx.AsyncClient()
    oauth = XOAuth(client, creds, StubScopes())
    workflow = XWorkflow(oauth, XMentions(client, InMemoryMentionsStore()),
                         XPosts(client, InMemoryPostsStore()), repo)
    loop = XMentionsPollLoop(oauth, workflow, backoff_base=1.0, backoff_max=4.0)

    result = await loop.run_once(ACC1)

    assert result.reason == REASON_UNBOUND
    assert result.request_sent is False and result.retry_delay == 0.0


# --------------------------------------------------------------- run_forever


async def test_run_forever_graceful_stop_mid_round_no_wait():
    """stop_event 在当前轮拉取期间置位：该轮跑完即退出，不等下一轮间隔（sleep 未被调用）。"""
    stop_event = asyncio.Event()
    transport = ScriptedTransport([mentions_page(["5"])],
                                  on_request=lambda _req: stop_event.set())
    sleep = FakeSleep()
    loop, _, _ = make_loop(transport, interval=60.0, sleep=sleep)

    results = await loop.run_forever(ACC1, stop_event=stop_event)

    assert [r.reason for r in results] == [REASON_OK]
    assert sleep.delays == []  # 没有睡间隔就退出了
    assert transport.mention_calls() == 1


async def test_run_forever_sleep_interval_from_getter_and_stop_wakes():
    """间隔取自 interval_getter；睡眠期间 stop_event 置位立即醒来退出。"""
    stop_event = asyncio.Event()
    transport = ScriptedTransport([mentions_page(["5"]), mentions_page(["6"])])
    sleep = FakeSleep(stop_event=stop_event, stop_after=0)  # 第一次入睡即停止
    loop, _, _ = make_loop(transport, interval=7.0, sleep=sleep)

    results = await loop.run_forever(ACC1, stop_event=stop_event)

    assert [r.reason for r in results] == [REASON_OK]
    assert sleep.delays == [7.0]  # 间隔来自注入的 getter，不是退避
    assert transport.mention_calls() == 1


async def test_run_forever_transient_rounds_use_backoff_delay():
    """transient 轮用退避延迟替代正常间隔；恢复后回到正常间隔。"""
    stop_event = asyncio.Event()
    transport = ScriptedTransport([
        httpx.ConnectError("boom"),
        mentions_page(["5"]),
    ])
    sleep = FakeSleep(stop_event=stop_event, stop_after=2)
    loop, _, _ = make_loop(transport, interval=30.0, sleep=sleep, backoff_base=2.0, backoff_max=8.0)

    results = await loop.run_forever(ACC1, stop_event=stop_event)

    assert [r.reason for r in results] == [REASON_TRANSIENT, REASON_OK]
    assert sleep.delays == [2.0, 30.0]


# --------------------------------------------------------------- 隐私边界


async def test_poll_result_serialization_has_no_mention_text():
    """PollResult 的任何序列化形态（repr / to_dict / json）都不含提及正文。"""
    transport = ScriptedTransport([mentions_page(["3", "2"], text=SECRET_MENTION_TEXT)])
    loop, _, _ = make_loop(transport)

    result = await loop.run_once(ACC1)

    for serialized in (repr(result), repr(result.to_dict()), json.dumps(result.to_dict(), ensure_ascii=False)):
        assert SECRET_MENTION_TEXT not in serialized
        assert "DO-NOT-LEAK" not in serialized
    assert result.new_ids == ["3", "2"] and result.new_count == 2


async def test_mention_text_never_in_logs(caplog):
    """日志只出现账号、计数与 tweet ID，永不出现提及正文。"""
    transport = ScriptedTransport([mentions_page(["3"], text=SECRET_MENTION_TEXT)])
    loop, _, _ = make_loop(transport)

    with caplog.at_level(logging.DEBUG, logger="src.services.x_poller"):
        await loop.run_once(ACC1)

    assert SECRET_MENTION_TEXT not in caplog.text
    assert "DO-NOT-LEAK" not in caplog.text
    assert "新提及 1 条" in caplog.text


async def test_draft_text_truncated_in_logs(caplog):
    """草稿日志只出现截断摘要，全文不进日志。"""
    transport = ScriptedTransport([])
    posts = XPosts(transport.client(), InMemoryPostsStore())
    workflow = XPublishWorkflow(posts)
    long_text = "草稿全文-" + "X" * 200  # 远超 60 字截断线

    with caplog.at_level(logging.INFO, logger="src.services.x_poller"):
        draft_id = await workflow.prepare(ACC1, long_text, in_reply_to="100")

    assert draft_id
    assert "X" * 200 not in caplog.text
    assert "草稿全文-" in caplog.text
    assert "…" in caplog.text
    # 草稿库保存全文（发布要用），只有日志截断
    draft_record = await posts.get_draft(draft_id)
    assert draft_record is not None and draft_record.text == long_text


# --------------------------------------------------------------- 发布闭环


def make_publisher(transport: ScriptedTransport, **kwargs) -> tuple[XPublishWorkflow, XPosts]:
    posts = XPosts(transport.client(), InMemoryPostsStore())
    return XPublishWorkflow(posts, **kwargs), posts


async def test_prepare_publish_sent_closed_loop():
    """草稿 → 人工发布 → sent：PublishResult 回带 tweet_id；草稿标记 published。"""
    transport = ScriptedTransport([httpx.Response(201, json={"data": {"id": "999", "text": "hi"}})])
    workflow, posts = make_publisher(transport)

    draft_id = await workflow.prepare(ACC1, "你好，人工发布", in_reply_to="100")
    result = await workflow.publish(ACC1, draft_id)

    assert result.status == "sent" and result.tweet_id == "999"
    body = json.loads(transport.calls[-1].content)
    assert body == {"text": "你好，人工发布", "reply": {"in_reply_to_tweet_id": "100"}}
    assert (await posts.get_draft(draft_id)).status == "published"


async def test_publish_pending_receipt_reconcile_closed_loop():
    """写请求已发出未收到回执 → 「结果待核对」→ 人工核对回执闭环；全程不重发。"""
    transport = ScriptedTransport([
        httpx.Response(200, json={}),  # HTTP 成功但无 data → pending_receipt
    ])
    workflow, _ = make_publisher(transport)

    draft_id = await workflow.prepare(ACC1, "待核对帖", in_reply_to="100")
    published = await workflow.publish(ACC1, draft_id)
    assert published.status == "pending_receipt"
    assert published.tweet_id is None

    # 待核对清单
    pending = await workflow.list_pending(ACC1)
    assert len(pending) == 1
    assert pending[0].publish_id == published.publish_id
    assert pending[0].text_excerpt == "待核对帖"
    assert pending[0].attempted_at > 0

    # 人工核对：拿到真实 tweet_id
    reconciled = await workflow.reconcile(ACC1, published.publish_id, fresh_tweet_id="777")
    assert reconciled.status == "sent" and reconciled.tweet_id == "777"

    # 核对后清单清空
    assert await workflow.list_pending(ACC1) == []
    # 全程只发过一次写请求（pending_receipt 不自动重发）
    assert transport.tweets_calls() == 1


async def test_reconcile_is_idempotent():
    """重复 reconcile 幂等：结论不变、不重发、记录不叠加。"""
    transport = ScriptedTransport([httpx.Response(200, json={})])
    workflow, _ = make_publisher(transport)

    draft_id = await workflow.prepare(ACC1, "幂等核对")
    published = await workflow.publish(ACC1, draft_id)

    first = await workflow.reconcile(ACC1, published.publish_id, fresh_tweet_id="777")
    second = await workflow.reconcile(ACC1, published.publish_id, fresh_tweet_id="777")
    third = await workflow.reconcile(ACC1, published.publish_id, fresh_tweet_id="777")

    assert (first.status, first.tweet_id) == (second.status, second.tweet_id) == (third.status, third.tweet_id)
    assert first.status == "sent"
    assert transport.tweets_calls() == 1  # reconcile 从不打 API
    assert await workflow.list_pending(ACC1) == []


async def test_list_pending_lists_only_pending_receipt():
    """list_pending 只列 pending_receipt：sent 与 failed 的发布不出现在清单。"""
    transport = ScriptedTransport([
        httpx.Response(201, json={"data": {"id": "900"}}),   # sent
        httpx.Response(200, json={}),                         # pending
        httpx.Response(400, json={"error": "invalid"}),       # failed
    ])
    workflow, _ = make_publisher(transport)

    sent_id = await workflow.publish(ACC1, await workflow.prepare(ACC1, "已发"))
    pending_id = await workflow.publish(ACC1, await workflow.prepare(ACC1, "待核对"))
    failed_id = await workflow.publish(ACC1, await workflow.prepare(ACC1, "失败"))

    assert sent_id.status == "sent" and pending_id.status == "pending_receipt" and failed_id.status == "failed"

    pending = await workflow.list_pending(ACC1)
    assert [p.publish_id for p in pending] == [pending_id.publish_id]
    # 条目字段级：只含 publish_id / text_excerpt / attempted_at
    assert set(pending[0].__dict__) == {"publish_id", "text_excerpt", "attempted_at"}


async def test_publish_rejects_cross_account_draft():
    """跨账号发布拒绝：草稿属于 ACC2，ACC1 不能发布它。"""
    transport = ScriptedTransport([])
    workflow, posts = make_publisher(transport)
    draft_id = await posts.draft(ACC2, "别人的草稿", in_reply_to="1")

    with pytest.raises(ValueError, match="不能由账号"):
        await workflow.publish(ACC1, draft_id)
    assert transport.calls == []


async def test_publish_refuses_when_account_unauthorized():
    """注入授权探测：授权失效时发布被拒，不发写请求（闭环前置检查）。"""
    transport = ScriptedTransport([httpx.Response(201, json={"data": {"id": "1"}})])
    workflow, _ = make_publisher(transport, authorization_probe=lambda aid: aid != ACC1)

    with pytest.raises(XUnauthorizedError):
        await workflow.publish(ACC1, await workflow.prepare(ACC1, "文本"))

    assert transport.tweets_calls() == 0


async def test_publish_missing_draft_raises_keyerror():
    transport = ScriptedTransport([])
    workflow, _ = make_publisher(transport)
    with pytest.raises(KeyError):
        await workflow.publish(ACC1, "draft_does_not_exist")


async def test_prepare_blank_text_raises():
    transport = ScriptedTransport([])
    workflow, _ = make_publisher(transport)
    with pytest.raises(ValueError, match="草稿文本不能为空"):
        await workflow.prepare(ACC1, "   ")


# --------------------------------------------------------------- 组装纪律


def test_poll_result_is_summary_shape():
    """PollResult 数据契约：字段即摘要边界（无 text/mention 字段）。"""
    result = PollResult(account_id=ACC1, reason=REASON_OK, started_at=0.0, finished_at=1.0,
                        new_count=1, new_ids=["7"])
    assert set(result.to_dict()) == {
        "account_id", "reason", "request_sent", "skipped", "invalidated",
        "new_count", "new_ids", "retry_delay", "paused_until", "error",
        "started_at", "finished_at",
    }


def test_no_auto_reply_paths_in_module():
    """准入项：轮询/发布编排不得引入任何「自动回复」调用路径。"""
    import src.services.x_poller as mod

    doc = mod.__doc__
    assert "人工发布" in doc and "绝不自动重发" in doc and "自动回复" in doc
    assert not any(name.startswith("auto_reply") or "reply_draft_auto" in name
                   for name in dir(mod.XMentionsPollLoop))


async def test_invalid_reconcile_owner_preserves_pending_record():
    workflow, posts = make_publisher(ScriptedTransport([httpx.Response(200, json={})]))
    result = await workflow.publish(ACC1, await workflow.prepare(ACC1, "draft"))
    with pytest.raises(ValueError):
        await workflow.reconcile(ACC2, result.publish_id, fresh_tweet_id="11")
    stored = await posts.resolve_pending(result.publish_id)
    assert stored.status == "pending_receipt" and stored.tweet_id is None


@pytest.mark.parametrize("response", [
    httpx.ReadTimeout("lost receipt"), httpx.Response(502),
    httpx.Response(201, json={"data": [1]}),
    httpx.Response(201, json={"data": {"id": " "}}),
])
async def test_publish_uncertain_response_stays_pending(response):
    transport = ScriptedTransport([response])
    workflow, _ = make_publisher(transport)
    result = await workflow.publish(ACC1, await workflow.prepare(ACC1, "draft"))
    assert result.status == "pending_receipt" and result.tweet_id is None
    assert transport.tweets_calls() == 1


def test_long_network_outage_keeps_backoff_capped():
    loop, _, _ = make_loop(ScriptedTransport([]), backoff_base=1.0, backoff_max=4.0)
    for _ in range(1100):
        delay = loop._next_backoff()
    assert delay == 4.0
    loop._reset_backoff()
    assert loop._next_backoff() == 1.0


async def test_capped_poll_resumes_before_advancing_watermark():
    store = InMemoryMentionsStore()
    store.set_watermark(ACC1, "10")
    transport = ScriptedTransport([mentions_page(["14", "13"], next_token="page2"),
                                   mentions_page(["12", "11"])])
    _, workflow, _ = make_loop(transport, store=store)
    first = await workflow.poll_mentions(ACC1, max_pages=1)
    assert [m["id"] for m in first] == ["14", "13"]
    assert store.get_watermark(ACC1) == "10"
    second = await workflow.poll_mentions(ACC1, max_pages=1)
    assert [m["id"] for m in second] == ["12", "11"]
    assert transport.calls[1].url.params["pagination_token"] == "page2"
    assert transport.calls[1].url.params["since_id"] == "10"
    assert store.get_watermark(ACC1) == "14"


async def test_poll_restart_mid_pagination_recovers_remaining_mentions():
    store = InMemoryMentionsStore()
    store.set_watermark(ACC1, "10")
    _, first, _ = make_loop(ScriptedTransport([mentions_page(["12"], next_token="p")]), store=store)
    await first.poll_mentions(ACC1, max_pages=1)
    resumed = ScriptedTransport([mentions_page(["12"], next_token="p"), mentions_page(["11"])])
    _, second, _ = make_loop(resumed, store=store)
    result = await second.poll_mentions(ACC1)
    assert resumed.calls[0].url.params["since_id"] == "10"
    assert [m["id"] for m in result] == ["11"]
    assert store.get_watermark(ACC1) == "12"


async def test_overlapping_polls_preserve_latest_watermark():
    store = InMemoryMentionsStore()
    store.set_watermark(ACC1, "10")
    entered, release = asyncio.Event(), asyncio.Event()

    class DelayedFirstResponse(ScriptedTransport):
        async def handler(self, request):
            response = super().handler(request)
            if len(self.calls) == 1:
                entered.set()
                await release.wait()
            return response

    transport = DelayedFirstResponse([mentions_page(["11"]), mentions_page(["12"])])
    _, workflow, _ = make_loop(transport, store=store)
    first = asyncio.create_task(workflow.poll_mentions(ACC1))
    await asyncio.wait_for(entered.wait(), 2)
    second = asyncio.create_task(workflow.poll_mentions(ACC1))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(first, second)
    assert store.get_watermark(ACC1) == "12"
    assert transport.calls[1].url.params["since_id"] == "11"


async def test_final_available_request_reports_new_mentions():
    clock = FakeClock()
    ledger = XRateLimiter(clock=clock)
    response = mentions_page(["20"])
    response.headers.update({"x-rate-limit-remaining": "0", "x-rate-limit-reset": str(int(clock.now + 60))})
    loop, _, _ = make_loop(ScriptedTransport([response]), ledger=ledger, clock=clock)
    result = await loop.run_once(ACC1)
    assert result.reason == REASON_RATE_PAUSED
    assert result.new_ids == ["20"] and result.new_count == 1


async def test_expired_page_token_recovers_from_committed_watermark():
    store = InMemoryMentionsStore()
    store.set_watermark(ACC1, "10")
    transport = ScriptedTransport([mentions_page(["12"], next_token="expired"), httpx.Response(400),
                                   mentions_page(["12", "11"])])
    _, workflow, _ = make_loop(transport, store=store)
    await workflow.poll_mentions(ACC1, max_pages=1)
    assert await workflow.poll_mentions(ACC1) == []
    assert store.get_watermark(ACC1) == "10"
    result = await workflow.poll_mentions(ACC1)
    assert "pagination_token" not in transport.calls[-1].url.params
    assert [m["id"] for m in result] == ["11"]
    assert store.get_watermark(ACC1) == "12"


async def test_quota_pause_between_pages_resumes_after_reset():
    clock = FakeClock()
    ledger = XRateLimiter(clock=clock)
    store = InMemoryMentionsStore()
    store.set_watermark(ACC1, "10")
    first = mentions_page(["12"], next_token="p")
    first.headers.update({"x-rate-limit-remaining": "0", "x-rate-limit-reset": str(int(clock.now + 60))})
    transport = ScriptedTransport([first, mentions_page(["11"])])
    loop, _, _ = make_loop(transport, ledger=ledger, clock=clock, store=store)
    assert (await loop.run_once(ACC1)).new_ids == ["12"]
    assert transport.mention_calls() == 1 and store.get_watermark(ACC1) == "10"
    clock.advance(61)
    assert (await loop.run_once(ACC1)).new_ids == ["11"]
    assert transport.calls[1].url.params["pagination_token"] == "p"
    assert store.get_watermark(ACC1) == "12"


@pytest.mark.parametrize("response", [
    httpx.Response(201, json={"data": {"id": "888"}}), httpx.Response(502), httpx.Response(400),
])
async def test_repeat_publish_reuses_first_attempt(response):
    transport = ScriptedTransport([response, httpx.Response(200, json={"data": {"id": "999"}})])
    workflow, _ = make_publisher(transport)
    draft = await workflow.prepare(ACC1, "同一草稿")
    first = await workflow.publish(ACC1, draft)
    second = await workflow.publish(ACC1, draft)
    assert transport.tweets_calls() == 1
    assert first == second


async def test_cancelled_post_survives_workflow_recreation():
    entered = asyncio.Event()
    calls = 0

    async def delayed(_):
        nonlocal calls
        calls += 1
        entered.set()
        if calls == 1:
            await asyncio.Event().wait()
        return httpx.Response(201, json={"data": {"id": "99"}})

    store = InMemoryPostsStore()
    async with httpx.AsyncClient(transport=httpx.MockTransport(delayed)) as client:
        flow = XPublishWorkflow(XPosts(client, store))
        draft = await flow.prepare(ACC1, "发送中断")
        task = asyncio.create_task(flow.publish(ACC1, draft))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        recovered = XPublishWorkflow(XPosts(client, store))
        pending = await recovered.list_pending(ACC1)
        assert len(pending) == 1
        retry = await recovered.publish(ACC1, draft)
        assert retry.publish_id == pending[0].publish_id
        assert retry.status == "pending_receipt" and calls == 1


async def test_parallel_publish_and_late_receipt_preserve_confirmation():
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def delayed(_):
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()
        return httpx.Response(503)

    store = InMemoryPostsStore()
    async with httpx.AsyncClient(transport=httpx.MockTransport(delayed)) as client:
        a, b = [XPublishWorkflow(XPosts(client, store)) for _ in range(2)]
        draft = await a.prepare(ACC1, "并发发布")
        first = asyncio.create_task(a.publish(ACC1, draft))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            pending = await b.list_pending(ACC1)
            assert len(pending) == 1
            second = await asyncio.wait_for(b.publish(ACC1, draft), 2)
            assert second.publish_id == pending[0].publish_id
            await b.reconcile(ACC1, second.publish_id, fresh_tweet_id="77")
        finally:
            release.set()
            result = await first
        assert (result.status, result.tweet_id) == ("sent", "77")
        assert not await a.list_pending(ACC1)
        assert calls == 1


async def test_reading_pending_preserves_note_and_attempt_time():
    transport = ScriptedTransport([httpx.Response(503)])
    workflow, posts = make_publisher(transport)
    result = await workflow.publish(ACC1, await workflow.prepare(ACC1, "草稿"))
    stored = await posts.resolve_pending(result.publish_id)
    assert stored.error == result.error and "503" in result.error
    noted = await posts.resolve_pending(result.publish_id, note="已联系上游")
    again = await posts.resolve_pending(result.publish_id)
    assert again == noted
    assert (await workflow.list_pending(ACC1))[0].attempted_at == stored.created_at


async def test_recreated_pending_list_observes_peer_resolution():
    transport = ScriptedTransport([httpx.Response(200, json={})])
    a, posts = make_publisher(transport)
    result = await a.publish(ACC1, await a.prepare(ACC1, "待核对"))
    b = XPublishWorkflow(posts)
    assert [p.publish_id for p in await b.list_pending(ACC1)] == [result.publish_id]
    assert await b.list_pending(ACC2) == []
    await b.reconcile(ACC1, result.publish_id, fresh_tweet_id="123")
    assert await a.list_pending(ACC1) == []


async def test_blank_manual_confirmation_preserves_pending():
    workflow, _ = make_publisher(ScriptedTransport([httpx.Response(503)]))
    result = await workflow.publish(ACC1, await workflow.prepare(ACC1, "草稿"))
    with pytest.raises(ValueError):
        await workflow.reconcile(ACC1, result.publish_id, fresh_tweet_id="   ")
    assert len(await workflow.list_pending(ACC1)) == 1


async def test_legacy_published_draft_without_receipt_cannot_send():
    transport = ScriptedTransport([httpx.Response(201, json={"data":{"id":"1"}})])
    store = InMemoryPostsStore()
    store.save_draft(dict(draft_id="legacy", account_id=ACC1, text="旧草稿", status="published"))
    posts = XPosts(transport.client(), store)
    with pytest.raises(ValueError):
        await posts.publish("legacy")
    assert transport.tweets_calls() == 0


async def test_reopen_draft_store_after_lost_response(tmp_path):
    import shelve

    class StoredPosts:
        def __init__(self, db):
            self.db = db

        def save_draft(self, data):
            self.db[data["draft_id"]] = data

        def get_draft(self, key):
            return self.db.get(key)

        def list_drafts(self, account_id):
            return [row for key, row in self.db.items()
                    if key.startswith("draft_") and row["account_id"] == account_id]

        def save_publish(self, data):
            self.db[data["publish_id"]] = data

        def get_publish(self, key):
            return self.db.get(key)

    path = str(tmp_path / "posts")
    transport = ScriptedTransport([httpx.ReadTimeout("lost receipt")])
    async with transport.client() as client:
        with shelve.open(path) as db:
            a = XPublishWorkflow(XPosts(client, StoredPosts(db)))
            draft_id = await a.prepare(ACC1, "test")
            result = await a.publish(ACC1, draft_id)
        with shelve.open(path) as db:
            b = XPublishWorkflow(XPosts(client, StoredPosts(db)))
            assert [p.publish_id for p in await b.list_pending(ACC1)] == [result.publish_id]
            assert await b.publish(ACC1, draft_id) == result
            await b.reconcile(ACC1, result.publish_id, fresh_tweet_id="77")
        with shelve.open(path) as db:
            c = XPublishWorkflow(XPosts(client, StoredPosts(db)))
            assert await c.list_pending(ACC1) == []
            assert (await c.publish(ACC1, draft_id)).tweet_id == "77"
            assert transport.tweets_calls() == 1
