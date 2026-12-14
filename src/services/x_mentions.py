"""X API v2 提及拉取（design.md §5）：``GET /2/users/:id/mentions``，since_id + 分页 + 去重 + 高水位。

水位契约（重要）：**先入库去重，再推进高水位**。本模块提供：
- ``fetch_mentions``：分页拉取（``pagination.next_token`` 直到无更多或到 ``max_pages`` 上限），
  ``since_id`` 注入查询参数；
- ``ingest``：按注入的 seen-store 去重并登记已见，返回**新事件**；高水位由调用方在处理完
  分页结果后再推进——这样「拉到 → 处理失败」时高水位不会丢事件；
- ``get_watermark`` / ``set_watermark``：水位读写，委托注入 store。

**首次绑定「从现在开始」**：``since_id=None`` 时不回溯全部历史——只拉第一页作基线
（后续增量由本次推进的高水位驱动）。要回溯历史，调用方需先显式指定 ``since_id``。

依赖全部**构造注入**：``client``（``httpx.AsyncClient``）、``store``（水位 + 去重），
外加可选的 ``credential_service``（取账号 access token，协议同 ``x_oauth``）与
``rate_limiter``（``x_rate.XRateLimiter``）。不做真网络；未授权能力一律 UNSUPPORTED。
"""

from __future__ import annotations

from typing import Any, Protocol, Sequence

import httpx

from src.services.x_oauth import CredentialService, _coerce, account_id_of
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)

API_BASE = "https://api.twitter.com/2"
MENTIONS_ENDPOINT = "mentions"  # 限流器里的端点名（账号 + 端点联合键）
MENTIONS_MAX_RESULTS = 100  # /2/users/:id/mentions 的单页上限（X 文档 5~100）


class MentionsStore(Protocol):
    """水位 + 去重存储协议（生产实现由集成阶段接 config_store 的 watermark / seen 表）。"""

    def get_watermark(self, account_id: str) -> str | None: ...

    def set_watermark(self, account_id: str, tweet_id: str) -> None: ...

    def is_seen(self, account_id: str, tweet_id: str) -> bool: ...

    def mark_seen(self, account_id: str, tweet_ids: Sequence[str]) -> None: ...


class InMemoryMentionsStore:
    """参考实现：进程内水位 + 去重（单测与本地联调可用，不持久化）。"""

    def __init__(self) -> None:
        self._watermarks: dict[str, str] = {}
        self._seen: dict[str, set[str]] = {}

    def get_watermark(self, account_id: str) -> str | None:
        return self._watermarks.get(account_id)

    def set_watermark(self, account_id: str, tweet_id: str) -> None:
        self._watermarks[account_id] = tweet_id

    def is_seen(self, account_id: str, tweet_id: str) -> bool:
        return tweet_id in self._seen.setdefault(account_id, set())

    def mark_seen(self, account_id: str, tweet_ids: Sequence[str]) -> None:
        self._seen.setdefault(account_id, set()).update(tweet_ids)


class XMentions:
    """提及事件拉取器。调用方典型增量流程::

        wm = await mentions.get_watermark(account)
        tweets = await mentions.fetch_mentions(account, user_id, since_id=wm)
        new = await mentions.ingest(account, tweets)
        for t in new:
            ...处理...
        if new:
            await mentions.set_watermark(account, newest_id(new))
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        store: MentionsStore,
        *,
        credential_service: CredentialService | None = None,
        rate_limiter: Any = None,
    ):
        self._client = client
        self._store = store
        self._creds = credential_service
        self._rate = rate_limiter

    async def fetch_mentions(
        self,
        account: Any,
        user_id: str,
        *,
        since_id: str | None = None,
        max_pages: int = 10,
    ) -> list[dict[str, Any]]:
        """分页拉取某账号收到的提及（X 返回最新在前）。

        ``since_id`` 注入查询参数；``since_id=None`` → **基线模式**：只拉第一页，
        不回溯历史（「从现在开始」语义，见模块 docstring）。分页由
        ``meta.next_token`` 驱动，到 ``max_pages`` 上限或无更多为止。
        """
        tweets, _ = await self.fetch_batch(account, user_id, since_id=since_id, max_pages=max_pages)
        return tweets

    async def fetch_batch(self, account: Any, user_id: str, *, since_id: str | None,
                          max_pages: int, token: str | None = None) -> tuple[list[dict[str, Any]], str | None]:
        """返回本批提及和下一页游标；首次建立基线只读一页。"""
        if max_pages < 1:
            raise ValueError("max_pages must be positive")
        aid = account_id_of(account)
        params: dict[str, Any] = {"max_results": MENTIONS_MAX_RESULTS}
        if since_id:
            params["since_id"] = since_id
        url = f"{API_BASE}/users/{user_id}/mentions"
        tweets: list[dict[str, Any]] = []
        pages = max_pages if since_id else 1  # 基线模式只拉一页
        for _ in range(pages):
            if token:
                params["pagination_token"] = token
            resp = await self._get(aid, url, params)
            body = resp.json()
            tweets.extend(body.get("data") or [])
            token = (body.get("meta") or {}).get("next_token") if since_id else None
            if not token:
                break
            if self._rate is not None and self._rate.is_paused(aid, MENTIONS_ENDPOINT):
                break
        logger.info("账号 %s 拉取提及 %d 条（since_id=%s）", aid, len(tweets), since_id)
        return tweets, token

    async def ingest(self, account: Any, tweets: Sequence[dict[str, Any]],
                     *, mark_seen: bool = True) -> list[dict[str, Any]]:
        """按 seen-store 去重并返回**新事件**（保持原顺序）。

        ``mark_seen=False`` 时只去重不改 seen（供调用方在推进水位成功后统一登记，
        避免水位写入失败时事件被 seen 永久吞掉）；默认 True 保持既有语义。
        重复调用对同一批 tweet 幂等。
        """
        aid = account_id_of(account)
        new_tweets: list[dict[str, Any]] = []
        batch_ids: set[str] = set()
        for tweet in tweets:
            tweet_id = str(tweet.get("id") or "")
            if not tweet_id or tweet_id in batch_ids or await _coerce(self._store.is_seen(aid, tweet_id)):
                continue
            batch_ids.add(tweet_id)
            new_tweets.append(tweet)
        if mark_seen and new_tweets:
            await _coerce(self._store.mark_seen(aid, [str(t["id"]) for t in new_tweets]))
        logger.info("账号 %s 提及去重后新事件 %d 条", aid, len(new_tweets))
        return new_tweets

    async def mark_seen(self, account: Any, tweet_ids: Sequence[str]) -> None:
        """登记已处理（由调用方在业务处理/水位推进成功后调用）。"""
        ids = [str(x) for x in tweet_ids if str(x)]
        if ids:
            await _coerce(self._store.mark_seen(account_id_of(account), ids))

    async def get_watermark(self, account: Any) -> str | None:
        """读高水位（最新已处理 tweet id）。"""
        return await _coerce(self._store.get_watermark(account_id_of(account)))

    async def set_watermark(self, account: Any, tweet_id: str) -> None:
        """推进高水位。应由调用方在**处理完**分页结果后调用（见模块 docstring 的水位契约）。"""
        await _coerce(self._store.set_watermark(account_id_of(account), tweet_id))

    # ------------------------------------------------------------- 内部方法

    async def _get(self, account_id: str, url: str, params: dict[str, Any]) -> httpx.Response:
        auth_headers = await self._auth_headers(account_id)
        resp = await self._client.get(url, params=params, headers=auth_headers)
        if self._rate is not None:
            if resp.status_code == 429:
                self._rate.pause_on_429(account_id, MENTIONS_ENDPOINT, resp.headers)
            else:
                self._rate.update(account_id, MENTIONS_ENDPOINT, resp.headers)
        if resp.status_code == 401:
            logger.warning("账号 %s 拉取提及鉴权失败（401），需重新绑定", account_id)
        resp.raise_for_status()
        return resp

    async def _auth_headers(self, account_id: str) -> dict[str, str]:
        if self._creds is None:
            return {}
        access_token = await _coerce(self._creds.resolve(f"x:{account_id}:access_token"))
        if not access_token:
            return {}
        return {"Authorization": f"Bearer {access_token}"}
