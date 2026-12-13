"""X API v2 发帖（design.md §5）：``POST /2/tweets`` + 草稿/人工发布状态机。

⚠️ **X 自动化规则**：<https://help.twitter.com/en/rules-and-policies/x-automation-rules>
自动回复（基于触发条件自动 @ 回复）需要 X 书面批准。Flowerie 3.0 首发只做
**「收件（mentions）→ 拟稿（draft）→ 人工发布（publish）」**，不做任何自动回复：
本模块的 ``publish`` / ``create_post`` 一律由人工或人工批准后的流程显式调用。

状态机（design.md §5）：``draft | pending_receipt | sent | failed``

- ``draft(account, text, in_reply_to=None) -> draft_id``：只入库，不打 API；
- ``publish(draft_id)``：草稿标记 ``published`` 后打 ``POST /2/tweets``，结果落 publish 记录；
- **写请求已发出未收到回执 → ``pending_receipt``，绝不自动重发**（X 侧可能已发出，
  重发会造成重复发帖）；``resolve_pending(publish_id, tweet_id=...)`` 供事后**人工**核对；
- 服务端 5xx、写入后失联或成功响应缺少有效 ID → ``pending_receipt``；明确拒绝 → ``failed``。

回复格式：``in_reply_to`` 生成 ``{"reply": {"in_reply_to_tweet_id": ...}}``。
依赖全部构造注入：``client``、``store``（草稿 + publish 记录），可选 ``credential_service``
（账号 token，协议同 ``x_oauth``）与 ``rate_limiter``。DM（``dm.write``）一律 UNSUPPORTED。
"""

from __future__ import annotations

import asyncio
import secrets
import threading
import time
from contextlib import asynccontextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol
from weakref import WeakValueDictionary

import httpx

from src.services.x_oauth import CredentialService, _coerce, account_id_of
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)

API_BASE = "https://api.twitter.com/2"
POSTS_ENDPOINT = "tweets"  # 限流器里的端点名

STATUS_SENT = "sent"
STATUS_FAILED = "failed"
STATUS_PENDING = "pending_receipt"  # 写请求已发出，未收到回执：**绝不自动重发**

DRAFT_STATUS_DRAFT = "draft"
DRAFT_STATUS_PUBLISHED = "published"  # 已尝试发布（结果看 publish 记录）

ERROR_SUMMARY_LIMIT = 200


class PostsStore(Protocol):
    """草稿与回执的基础接口。

    多进程共享后端应提供 publication_transaction() 异步事务上下文，让读后写
    跨连接互斥。可选 list_publish(account_id) 列举回执，get_draft_publish(draft_id)
    可查旧版本使用随机 publish_id 的记录。新草稿回执的主键由 draft_id 确定。
    """

    def save_draft(self, draft: dict[str, Any]) -> None: ...

    def get_draft(self, draft_id: str) -> dict[str, Any] | None: ...

    def list_drafts(self, account_id: str) -> list[dict[str, Any]]: ...

    def save_publish(self, record: dict[str, Any]) -> None: ...

    def get_publish(self, publish_id: str) -> dict[str, Any] | None: ...


@dataclass
class Draft:
    """草稿：待人工发布（或留档）的推文文本。"""

    draft_id: str
    account_id: str
    text: str
    in_reply_to: str | None = None
    status: str = DRAFT_STATUS_DRAFT
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Draft:
        return cls(**data)


@dataclass
class PublishRecord:
    """一次发布尝试的结果记录（sent / failed / pending_receipt）。"""

    publish_id: str
    account_id: str
    text: str
    in_reply_to: str | None = None
    draft_id: str | None = None
    status: str = STATUS_PENDING
    tweet_id: str | None = None
    error: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PublishRecord:
        return cls(**data)


class InMemoryPostsStore:
    """参考实现：进程内草稿 + publish 记录（单测与本地联调可用，不持久化）。"""

    def __init__(self) -> None:
        self._drafts: dict[str, dict[str, Any]] = {}
        self._publish: dict[str, dict[str, Any]] = {}
        self._by_draft: dict[str, str] = {}
        self._lock = threading.RLock()

    @asynccontextmanager
    async def publication_transaction(self):
        # All operations on this backend are synchronous while the lock is held.
        with self._lock:
            yield

    def save_draft(self, draft: dict[str, Any]) -> None:
        with self._lock:
            self._drafts[draft["draft_id"]] = dict(draft)

    def get_draft(self, draft_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._drafts.get(draft_id)
            return dict(row) if row else None

    def list_drafts(self, account_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(d) for d in self._drafts.values() if d["account_id"] == account_id]

    def save_publish(self, record: dict[str, Any]) -> None:
        with self._lock:
            self._publish[record["publish_id"]] = dict(record)
            if record.get("draft_id"):
                self._by_draft[record["draft_id"]] = record["publish_id"]

    def get_publish(self, publish_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._publish.get(publish_id)
            return dict(row) if row else None

    def get_draft_publish(self, draft_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self.get_publish(self._by_draft.get(draft_id, ""))

    def list_publish(self, account_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._publish.values() if r["account_id"] == account_id]


# Older injected stores may use async get/save methods. Share their critical
# section across workflows on the same loop and release unused locks.
_journal_locks: WeakValueDictionary = WeakValueDictionary()


class XPosts:
    """发帖 + 草稿状态机。所有发请求路径都不自动重发（``pending_receipt`` 人工核对）。"""

    def __init__(
        self,
        client: httpx.AsyncClient,
        store: PostsStore,
        *,
        credential_service: CredentialService | None = None,
        rate_limiter: Any = None,
    ):
        self._client = client
        self._store = store
        self._creds = credential_service
        self._rate = rate_limiter

    # --------------------------------------------------------------- 草稿

    async def draft(self, account: Any, text: str, in_reply_to: str | None = None) -> str:
        """创建草稿（仅入库，不打 API），返回 ``draft_id``。"""
        if not text or not text.strip():
            raise ValueError("草稿文本不能为空")
        record = Draft(
            draft_id=self._new_id("draft_"),
            account_id=account_id_of(account),
            text=text,
            in_reply_to=in_reply_to,
        )
        await _coerce(self._store.save_draft(record.to_dict()))
        logger.info("账号 %s 创建草稿 %s（回复 %s）", record.account_id, record.draft_id, in_reply_to)
        return record.draft_id

    async def list_drafts(self, account: Any) -> list[Draft]:
        """列出该账号的草稿（含已尝试发布的留档）。"""
        rows = await _coerce(self._store.list_drafts(account_id_of(account)))
        return [Draft.from_dict(row) for row in rows]

    async def get_draft(self, draft_id: str) -> Draft | None:
        row = await _coerce(self._store.get_draft(draft_id))
        return Draft.from_dict(row) if row else None

    # --------------------------------------------------------------- 发布

    async def publish(self, draft_id: str) -> PublishRecord:
        """发布指定草稿：草稿标记 ``published``，然后打 ``POST /2/tweets``。

        返回 publish 记录（``sent`` / ``failed`` / ``pending_receipt``）。
        ⚠️ 自动化规则：本方法只应由人工或人工显式批准的流程调用（见模块 docstring）。
        """
        draft = await self.get_draft(draft_id)
        if draft is None:
            raise KeyError(f"草稿不存在: {draft_id}")
        return await self._post(draft.account_id, draft.text, in_reply_to=draft.in_reply_to,
                                draft_id=draft.draft_id)

    async def create_post(self, account: Any, text: str, *, in_reply_to: str | None = None) -> PublishRecord:
        """直接发帖（跳过草稿）。同样受状态机约束：``pending_receipt`` 不自动重发。"""
        if not text or not text.strip():
            raise ValueError("推文文本不能为空")
        return await self._post(account_id_of(account), text, in_reply_to=in_reply_to)

    async def resolve_pending(self, publish_id: str, *, tweet_id: str | None = None,
                              note: str = "", account_id: str | None = None) -> PublishRecord:
        """人工核对 ``pending_receipt`` 记录。

        - 不传 ``tweet_id``：仅返回当前记录（供人工在 X 应用里查证）；
        - 传 ``tweet_id``：标记为 ``sent`` 并记下推文 id（人工确认确已发出时用）；
        - 无论如何**不会自动重发**：核对结论为「未发出」时由人工重新走 draft/publish。

        ⚠️ 本方法不调任何 X API；它是登记台，不是重发器。
        """
        async with self._journal():
            row = await _coerce(self._store.get_publish(publish_id))
            if row is None:
                raise KeyError(f"publish 记录不存在: {publish_id}")
            record = PublishRecord.from_dict(row)
            if account_id is not None and record.account_id != account_id:
                raise ValueError(f"发布记录 {publish_id} 不属于账号 {account_id}")
            if tweet_id is not None and (not isinstance(tweet_id, str) or not tweet_id.strip()):
                raise ValueError("tweet_id 不能为空")
            if record.status != STATUS_PENDING or (tweet_id is None and not note):
                return record
            if tweet_id is not None:
                record.status = STATUS_SENT
                record.tweet_id = tweet_id.strip()
                logger.info("publish %s 人工核对为已发送（tweet_id=%s）", publish_id, record.tweet_id)
            if note:
                record.error = note
            record.updated_at = time.time()
            await _coerce(self._store.save_publish(record.to_dict()))
            return record

    async def list_pending(self, account_id: str) -> list[PublishRecord]:
        async with self._journal():
            listing = getattr(self._store, "list_publish", None)
            if listing is not None:
                rows = await _coerce(listing(account_id))
            else:
                # Legacy stores have no publish listing. New draft attempts have a
                # stable key so their receipts remain discoverable after reopening.
                drafts = await self.list_drafts(account_id)
                rows = [await self._draft_receipt(d.draft_id) for d in drafts]
            return [PublishRecord.from_dict(r) for r in rows
                    if r and r["account_id"] == account_id and r["status"] == STATUS_PENDING]

    # ------------------------------------------------------------- 内部方法

    @asynccontextmanager
    async def _journal(self):
        key = id(asyncio.get_running_loop()), id(self._store)
        lock = _journal_locks.setdefault(key, asyncio.Lock())
        transaction = getattr(self._store, "publication_transaction", nullcontext)
        async with lock, transaction():
            yield

    async def _draft_receipt(self, draft_id: str) -> dict[str, Any] | None:
        lookup = getattr(self._store, "get_draft_publish", None)
        if lookup is not None:
            return await _coerce(lookup(draft_id))
        return await _coerce(self._store.get_publish(f"pub_{draft_id}"))

    async def _claim(self, record: PublishRecord) -> PublishRecord | None:
        async with self._journal():
            draft = None
            if record.draft_id:
                draft = await self.get_draft(record.draft_id)
                if draft is None:
                    raise KeyError(f"草稿不存在: {record.draft_id}")
                existing = await self._draft_receipt(record.draft_id)
                if existing:
                    if draft.status == DRAFT_STATUS_DRAFT:
                        draft.status = DRAFT_STATUS_PUBLISHED
                        await _coerce(self._store.save_draft(draft.to_dict()))
                    return PublishRecord.from_dict(existing)
                if draft.status != DRAFT_STATUS_DRAFT:
                    raise ValueError(f"草稿 {record.draft_id} 已尝试发布，请人工核对")
            await _coerce(self._store.save_publish(record.to_dict()))
            if draft:
                draft.status = DRAFT_STATUS_PUBLISHED
                await _coerce(self._store.save_draft(draft.to_dict()))
            return None

    async def _finish(self, record: PublishRecord) -> PublishRecord:
        async with self._journal():
            row = await _coerce(self._store.get_publish(record.publish_id))
            # A manual confirmation during the HTTP request takes precedence.
            if row and row["status"] != STATUS_PENDING:
                return PublishRecord.from_dict(row)
            if row and row.get("error") and record.status == STATUS_PENDING:
                record.error = row["error"]
            record.updated_at = time.time()
            await _coerce(self._store.save_publish(record.to_dict()))
            return record

    async def _post(self, account_id: str, text: str, *, in_reply_to: str | None = None,
                    draft_id: str | None = None) -> PublishRecord:
        record = PublishRecord(
            publish_id=f"pub_{draft_id}" if draft_id else self._new_id("pub_"),
            account_id=account_id,
            text=text,
            in_reply_to=in_reply_to,
            draft_id=draft_id,
            status=STATUS_PENDING,
        )
        existing = await self._claim(record)
        if existing is not None:
            return existing
        try:
            headers = await self._auth_headers(account_id)
        except Exception:
            record.status = STATUS_FAILED
            record.error = "获取发布凭据失败，请求未发出"
            await self._finish(record)
            raise
        body: dict[str, Any] = {"text": text}
        if in_reply_to:
            body["reply"] = {"in_reply_to_tweet_id": in_reply_to}
        try:
            resp = await self._client.post(f"{API_BASE}/tweets", json=body, headers=headers)
        except httpx.HTTPError as exc:
            record.status = STATUS_FAILED if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)) else STATUS_PENDING
            record.error = f"网络错误: {exc}"
            logger.warning("账号 %s 发帖网络失败: %s", account_id, exc)
            return await self._finish(record)
        if self._rate is not None:
            if resp.status_code == 429:
                self._rate.pause_on_429(account_id, POSTS_ENDPOINT, resp.headers)
            else:
                self._rate.update(account_id, POSTS_ENDPOINT, resp.headers)
        if not resp.is_success:
            record.status = STATUS_PENDING if resp.is_server_error else STATUS_FAILED
            record.error = _error_summary(resp)
        else:
            # HTTP 成功：有 data.id → sent；响应体缺 data → pending_receipt（绝不自动重发）。
            data = _safe_json(resp).get("data") or {}
            tweet_id = data.get("id") if isinstance(data, dict) else None
            if type(tweet_id) in (str, int) and str(tweet_id).strip():
                record.status = STATUS_SENT
                record.tweet_id = str(tweet_id)
            else:
                record.status = STATUS_PENDING
                record.error = "响应体缺少 data（写请求已发出，结果待人工核对）"
        record = await self._finish(record)
        logger.info("账号 %s 发帖结果 %s（tweet_id=%s）", account_id, record.status, record.tweet_id)
        return record

    async def _auth_headers(self, account_id: str) -> dict[str, str]:
        if self._creds is None:
            return {}
        access_token = await _coerce(self._creds.resolve(f"x:{account_id}:access_token"))
        if not access_token:
            return {}
        return {"Authorization": f"Bearer {access_token}"}

    @staticmethod
    def _new_id(prefix: str) -> str:
        return f"{prefix}{secrets.token_hex(16)}"


def _error_summary(resp: httpx.Response, limit: int = ERROR_SUMMARY_LIMIT) -> str:
    """错误体摘要：状态码 + 截断响应体（供 UI/日志，不含敏感信息）。"""
    return f"HTTP {resp.status_code}: {_safe_json(resp)!r}"[:limit]


def _safe_json(resp: httpx.Response) -> dict[str, Any]:
    try:
        parsed = resp.json()
    except Exception:  # pragma: no cover - 防御性：非 JSON 响应体
        return {}
    return parsed if isinstance(parsed, dict) else {}
