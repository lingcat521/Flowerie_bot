"""X 提及编排 + 人工发帖编排（design.md §5 / 需求 §3，阶段三胶水层）。

⚠️ **X 自动化规则**：<https://help.x.com/en/rules-and-policies/x-automation>
自动回复（基于触发条件自动 @ 回复）需 X 事先书面批准。Flowerie 3.0 首发只做
**「收件（poll_mentions）→ 拟稿（prepare_reply_draft）→ 人工发布（publish_draft）」**，
本模块**不做任何自动回复**：没有任何「提及 → 自动回复」的调用路径。

水位契约（需求 §3 原文「处理完所有分页后再推进高水位」）：``poll_mentions`` 先把
全部分页拉完、经 ``ingest`` 按账号去重落库，**之后**才推进 since_id 高水位——
拉取或处理失败时水位不动，下一轮重拉，事件不丢。水位取「本批最新 id」并与现水位
比较取大，绝不回退。

写请求已发出未收到回执 → ``pending_receipt``，**绝不自动重发**（wave 1 ``x_posts``
已实现该语义，本层只正确调用 + 前置检查）。

依赖全部构造注入（oauth / mentions / posts / repo / 可选 binding、rate_limiter），
不改任何 wave 1 原子能力。全部 httpx；测试用 MockTransport，不触真 API。
真账号链路 = BLOCKED BY EXTERNAL DEPENDENCY。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

import httpx

from src.repositories.account_repository import AccountRepository
from src.services.x_binding import find_x_binding
from src.services.x_mentions import MENTIONS_ENDPOINT, XMentions
from src.services.x_oauth import XOAuth, account_id_of
from src.services.x_posts import POSTS_ENDPOINT, PublishRecord, XPosts
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)


class XWorkflowError(RuntimeError):
    """X 编排层错误基类（结构化失败，不抛 httpx 异常给上层）。"""


class XNotBoundError(XWorkflowError):
    """账号尚未绑定 X 身份（无 platform=x 的 self_identity）。"""


class XUnauthorizedError(XWorkflowError):
    """账号授权已失效（401 已标记），操作前置检查不通过。"""


class XRatePausedError(XWorkflowError):
    """该账号该端点处于 429 暂停窗口内（design.md §5「429 按响应窗口暂停」）。"""


def _newer_id(candidate: str, current: str) -> bool:
    """tweet id 新旧比较：两者都是纯数字（X 雪花 id）时按数值比较，否则按字符串比较。"""
    if candidate.isdigit() and current.isdigit():
        return int(candidate) > int(current)
    return candidate > current


@dataclass(frozen=True)
class _MentionCursor:
    user_id: str
    since_id: str | None
    token: str
    newest: str | None


class XWorkflow:
    """提及收件 + 拟稿/人工发布编排器（组合 wave 1 原子能力 + 身份仓库）。

    用法（组合根装配 / 测试）：::

        workflow = XWorkflow(oauth, XMentions(client, store), XPosts(client, store), repo,
                             binding=binding, rate_limiter=limiter)
        new = await workflow.poll_mentions(account_id)
        draft_id = await workflow.prepare_reply_draft(account_id, "回复草稿", mention=new[0])
        record = await workflow.publish_draft(draft_id)  # 人工触发
    """

    def __init__(self, oauth: XOAuth, mentions: XMentions, posts: XPosts,
                 repo: AccountRepository, *, binding: Any = None,
                 rate_limiter: Any = None, max_pages: int = 10):
        self._oauth = oauth
        self._mentions = mentions
        self._posts = posts
        self._repo = repo
        self._binding = binding
        self._rate = rate_limiter
        self._max_pages = max_pages
        self._cursors: dict[str, _MentionCursor] = {}
        self._poll_locks: dict[str, asyncio.Lock] = {}

    # --------------------------------------------------------------- 收件

    async def poll_mentions(self, account: Any, *, max_pages: int | None = None) -> list[dict[str, Any]]:
        """拉取某账号的新提及（需求 §3：since_id + 分页 + 去重 + 高水位）。

        - 无水位（首次绑定）→ ``fetch_mentions`` 自动进入基线模式，只拉第一页
          （「从现在开始」，不回溯历史）；
        - 全部分页拉完、``ingest`` 去重落库后才推进高水位（本模块的核心契约）；
        - 401 → 标记授权失效（经 ``XBinding.invalidate`` 落身份表）并返回空列表；
          429 / 其他 HTTP 错误 → 记日志返回空列表（**水位不推进**，下轮重拉）；
        - 限流窗口内或授权已失效 → 直接跳过，不发请求。

        返回**新提及**列表（已去重，X 返回顺序：最新在前）。
        """
        aid = account_id_of(account)
        async with self._poll_locks.setdefault(aid, asyncio.Lock()):
            return await self._poll_mentions(aid, self._max_pages if max_pages is None else max_pages)

    async def _poll_mentions(self, aid: str, max_pages: int) -> list[dict[str, Any]]:
        if not self._oauth.is_authorized(aid):
            logger.info("账号 %s 授权已失效，跳过提及轮询", aid)
            return []
        if self._rate is not None and self._rate.is_paused(aid, MENTIONS_ENDPOINT):
            logger.info("账号 %s 提及端点在 429 暂停窗口内，本轮跳过", aid)
            return []
        binding = find_x_binding(self._repo, aid)
        if binding is None or not binding.self_identity.get("user_id"):
            raise XNotBoundError(f"账号 {aid} 未绑定 X 身份（无 platform=x 的 self_identity）")
        user_id = str(binding.self_identity["user_id"])

        since_id = await self._mentions.get_watermark(aid)
        cursor = self._cursors.get(aid)
        if cursor and (cursor.user_id != user_id or cursor.since_id != since_id):
            self._cursors.pop(aid)
            cursor = None
        try:
            tweets, token = await self._mentions.fetch_batch(
                aid, user_id, since_id=since_id, max_pages=max_pages, token=cursor.token if cursor else None)
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code if exc.response is not None else 0
            if cursor and status == 400:
                # 游标失效；保留已提交水位，下轮从首页重新去重。
                self._cursors.pop(aid, None)
            if status == 401:
                self._oauth.mark_invalid(aid)
                if self._binding is not None:
                    self._binding.invalidate(aid, "拉取提及 401")
                logger.warning("账号 %s 拉取提及 401：标记授权失效", aid)
            elif status == 429:
                logger.info("账号 %s 拉取提及 429：限流窗口内，本轮跳过（水位保持）", aid)
            else:
                logger.warning("账号 %s 拉取提及失败: HTTP %s（水位保持，下轮重拉）", aid, status)
            return []

        # 未翻完页时沿用既有行为：已返回页面先登记 seen，靠游标续扫；
        # 最后一页暂不登记，等水位推进成功后再登记，避免水位写入失败丢事件。
        new_tweets = await self._mentions.ingest(aid, tweets, mark_seen=bool(token))
        newest = cursor.newest if cursor else since_id
        for tweet in tweets:
            candidate = str(tweet.get("id") or "")
            if candidate and (newest is None or _newer_id(candidate, newest)):
                newest = candidate
        if token:
            self._cursors[aid] = _MentionCursor(user_id, since_id, token, newest)
        else:
            if newest and newest != since_id:
                await self._mentions.set_watermark(aid, newest)
            self._cursors.pop(aid, None)
            if new_tweets:
                await self._mentions.mark_seen(aid, [str(t.get("id") or "") for t in new_tweets])
        logger.info("账号 %s 本轮新提及 %d 条（since_id=%s → %s）",
                    aid, len(new_tweets), since_id,
                    await self._mentions.get_watermark(aid))
        return new_tweets

    # ----------------------------------------------------- 拟稿 + 人工发布

    async def prepare_reply_draft(self, account: Any, text: str, *,
                                  in_reply_to: str | None = None,
                                  mention: dict[str, Any] | None = None) -> str:
        """拟稿（§3 首发流程「收件、拟稿、人工发布」第二步）：只入 ``XPosts`` Draft 存储。

        ``in_reply_to`` 或 ``mention``（poll_mentions 返回的推文 dict，取其 ``id``）
        二者必给其一，指定被回复的推文。不打任何 API、不做任何合规判定——
        X 的「自助客户回复限定」与自动化规则在**人工发布**环节由人确认。
        """
        target = in_reply_to or (mention.get("id") if mention else None)
        reply_to = str(target).strip() if type(target) in (int, str) else ""
        if not reply_to:
            raise ValueError("回复草稿必须指定 in_reply_to（或传入 mention 推文）")
        return await self._posts.draft(account, text, in_reply_to=reply_to)

    async def publish_draft(self, draft_id: str) -> PublishRecord:
        """人工发布（§3 第三步）：只应由人工或人工显式批准的流程调用。

        前置检查：授权有效（否则 ``XUnauthorizedError``）、限流窗口外（否则
        ``XRatePausedError``）。发布语义完全委托 ``XPosts.publish``：写请求已发出
        未收到回执 → ``pending_receipt``，**绝不自动重发**，事后由人工经
        ``XPosts.resolve_pending`` 核对。
        """
        draft = await self._posts.get_draft(draft_id)
        if draft is None:
            raise KeyError(f"草稿不存在: {draft_id}")
        if not self._oauth.is_authorized(draft.account_id):
            raise XUnauthorizedError(f"账号 {draft.account_id} 授权已失效，无法发布")
        if self._rate is not None and self._rate.is_paused(draft.account_id, POSTS_ENDPOINT):
            raise XRatePausedError(f"账号 {draft.account_id} 发帖端点在 429 暂停窗口内")
        return await self._posts.publish(draft_id)
