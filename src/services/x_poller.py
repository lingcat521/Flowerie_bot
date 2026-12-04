"""X 提及后台轮询编排 + 草稿→人工发布→回执核对闭环（design.md §5 / 需求 §3，阶段三收尾）。

需求 §3（/storage/emulated/0/3.0.0.txt §3）三行表格的**运行时形态**：

| §3 表格行 | 本模块的形态 |
| --- | --- |
| 公开提及 | ``XMentionsPollLoop``：每账号一个后台轮询编排器（``run_once`` 单轮 / ``run_forever`` 循环）。分页全拉、按账号入库去重、处理完所有分页后才推进高水位——这三步**全部在 ``XWorkflow.poll_mentions`` 内部完成**，本层只做「要不要拉、拉失败了怎么办」的编排，绝不碰水位本身。 |
| 发帖、回复 | ``XPublishWorkflow``：收件 → ``prepare`` 拟稿 → ``publish`` 人工发布 →（写请求已发出未收到回执 →「结果待核对」）→ ``reconcile`` 人工核对回执。**首发流程为收件、拟稿、人工发布**；草稿与已发帖子的存储/状态机复用 wave 1 ``x_posts``。 |
| 限流、成本与恢复 | ``run_once`` 五路裁决（见模块下方状态机表）：429 按响应窗口暂停（复用 ``x_rate`` 的 RateLedger 语义，可选注入 ``pause_until`` 通知上层）；网络异常指数退避（``backoff_base``/``backoff_max`` 注入可测）；授权按「探测失效（跳过）vs 标记失效（401 → invalidate 一次）」区分。 |

⚠️ **X 自动化规则**：<https://help.x.com/en/rules-and-x-automation> 自动回复需 X 事先书面批准。
本模块**没有任何「提及 → 自动回复」路径**：轮询只产生计数与 ID 摘要，发布只由人工
（或人工显式批准的流程）经 ``XPublishWorkflow.publish`` 触发；写请求已发出未收到回执时
一律 ``pending_receipt``「结果待核对」，**绝不自动重发**（重发会造成 X 侧重复发帖）。

run_once 五路裁决（状态机表）：

| 裁决 | 触发条件 | 动作 | reason |
| --- | --- | --- | --- |
| 探测未授权 | 调用前 ``is_authorized(account)`` 为 False | 跳过：**不请求、不 invalidate**（探测失效 ≠ 标记失效） | ``unauthorized`` |
| 正常 | 授权有效、限流窗口外、拉取成功 | 返回新提及**计数 + ID 列表**摘要，水位已由 workflow 推进 | ``ok`` |
| 401 标记失效 | 拉取返回 401（workflow 已 ``mark_invalid``，本层观测到授权标记由有效翻转为无效） | ``invalidate`` **恰好一次**；下一轮起走「探测未授权」跳过 | ``unauthorized`` + ``invalidated=True`` |
| 限流暂停 | 拉取返回 429（``x_rate`` 已按响应窗口暂停）或窗口未过 | 记录暂停截止、通知注入的 ``pause_until``；**水位不推进**，下轮重拉 | ``rate_paused`` |
| 网络异常 | ``httpx.HTTPError``（连接/超时等） | 指数退避（``base*1, base*2, base*4 …`` 封顶 ``backoff_max``），成功后归零 | ``transient`` |

> 边缘裁决（防御性，非主路径）：``XWorkflow`` 抛 ``XWorkflowError``（如账号未绑定 X 身份）
> → ``reason="unbound"``（配置态缺失，按正常间隔下轮再试，不退避）。

**观测契约**（重要）：``XWorkflow.poll_mentions`` 内部已吞并 401/429（分别落
``oauth.mark_invalid`` 与 ``x_rate`` 响应窗口暂停）并返回空列表，本层通过**状态跃迁**观测：
- 401 → 授权标记有效→无效；
- 429 → ``rate_ledger`` 未暂停→暂停（因此 ``rate_ledger`` 必须与注入 ``XWorkflow`` 的
  ``rate_limiter`` 是**同一实例**，组合根装配时注意）。
401 的绑定级失效登记（account→disabled / connection→degraded）由本层的 ``invalidator``
完成——把 ``XBinding`` 注入**本层**而非 ``XWorkflow``，可保证「401 → invalidate 恰好一次」。

**隐私边界**（design.md §3 凭据与脱敏纪律的延伸）：提及正文（用户可见的推文文字）**不出
本模块边界**——``PollResult`` 只携带 ``new_count`` 与 ``new_ids``；日志只出现账号 ID、
计数、tweet ID 与异常类型名，永不出现提及正文与 token。草稿文本是管理员输入的本帐号发帖
内容，日志只出现截断摘要（``text_excerpt_limit``，默认 60 字）。

后台任务模式：``run_forever`` 的循环范式对齐 ``message_router`` 经 ``TaskManager.register``
注册的协作式后台任务（组合根可 ``task_manager.register(f"x_poll:{account_id}", loop.run_forever(account, stop_event=stop_event))``），
``stop_event`` 置位后**当前轮跑完即退出，不等下一轮间隔**。

依赖全部构造注入；全部 httpx；测试用 ``httpx.MockTransport``，不触真 API。
真账号链路 = BLOCKED BY EXTERNAL DEPENDENCY；本交付证据等级 [FIXTURE]。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx

from src.services.x_mentions import MENTIONS_ENDPOINT
from src.services.x_oauth import _coerce, account_id_of
from src.services.x_posts import STATUS_PENDING, PublishRecord, XPosts
from src.services.x_rate import DEFAULT_429_BACKOFF
from src.services.x_workflow import XUnauthorizedError, XWorkflow, XWorkflowError
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)

#: 默认轮询间隔（秒）：调用方应注入从配置库读 ``interval_getter``，本层不直连 ConfigStore。
DEFAULT_INTERVAL = 60.0

#: run_once 裁决 reason 常量（状态机表见模块 docstring）。
REASON_OK = "ok"
REASON_UNAUTHORIZED = "unauthorized"
REASON_RATE_PAUSED = "rate_paused"
REASON_TRANSIENT = "transient"
REASON_UNBOUND = "unbound"  # 防御性：工作流拒绝（如账号未绑定 X 身份）

#: 日志里草稿文本的截断长度（草稿是管理员输入的本帐号内容，仍只记摘要）。
TEXT_EXCERPT_LIMIT = 60


# --------------------------------------------------------------- 单轮结果


@dataclass
class PollResult:
    """单轮轮询的裁决结果（**不含提及正文**，只有计数与 ID 列表）。"""

    account_id: str
    reason: str
    started_at: float  # clock() 注入时钟的单调读数
    finished_at: float
    request_sent: bool = False  # 本轮是否真正向 X 发了请求
    skipped: bool = False  # 未发请求即返回（未授权 / 限流窗口内）
    invalidated: bool = False  # 本轮是否因 401 做了绑定级失效登记
    new_count: int = 0
    new_ids: list[str] = field(default_factory=list)
    retry_delay: float = 0.0  # reason=transient 时的指数退避建议（秒）
    paused_until: float | None = None  # reason=rate_paused 时的暂停截止（clock 时基）
    error: str = ""  # 异常类型名 / 工作流拒绝理由（截断，不含正文与 token）

    def to_dict(self) -> dict[str, Any]:
        """结构化摘要（供日志/面板/任务回执；永不包含提及正文与凭据）。"""
        return {
            "account_id": self.account_id,
            "reason": self.reason,
            "request_sent": self.request_sent,
            "skipped": self.skipped,
            "invalidated": self.invalidated,
            "new_count": self.new_count,
            "new_ids": list(self.new_ids),
            "retry_delay": self.retry_delay,
            "paused_until": self.paused_until,
            "error": self.error,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


# --------------------------------------------------------------- 轮询编排器


class XMentionsPollLoop:
    """每账号一个的 X 提及后台轮询编排器。

    用法（组合根 / 测试）：::

        loop = XMentionsPollLoop(binding_or_oauth, workflow,
                                 interval_getter=lambda: config.get("x.poll_interval", 60.0),
                                 rate_ledger=ledger, invalidator=binding.invalidate)
        result = await loop.run_once(account)
        await loop.run_forever(account, stop_event=asyncio.Event())

    ``binding_or_oauth`` 接受 ``XOAuth``（提供 ``is_authorized`` 授权探测）或 ``XBinding``
    （提供 ``invalidate`` 失效登记；其授权探测取内部 ``_oauth`` 字段——XBinding 未公开
    ``is_authorized``，这一处内部耦合集中登记在此）。二者也可经 ``invalidator`` /
    显式参数分别注入。
    """

    def __init__(
        self,
        binding_or_oauth: Any,
        workflow: XWorkflow,
        *,
        interval_getter: Callable[[], float] = lambda: DEFAULT_INTERVAL,
        clock: Callable[[], float] = time.monotonic,
        rate_ledger: Any = None,
        pause_until: Callable[[str, float], Any] | None = None,
        invalidator: Callable[[str, str], Any] | None = None,
        backoff_base: float = 5.0,
        backoff_max: float = 300.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self._workflow = workflow
        self._interval_getter = interval_getter
        self._clock = clock
        self._rate = rate_ledger
        self._pause_until_hook = pause_until
        self._backoff_base = backoff_base
        self._backoff_max = backoff_max
        self._sleep = sleep
        self._transients = 0  # 连续网络异常计数（成功即归零）
        # 授权探测：XOAuth.is_authorized；XBinding 未公开时取其内部 _oauth（仅此一处）
        probe = getattr(binding_or_oauth, "is_authorized", None)
        if not callable(probe):
            inner = getattr(binding_or_oauth, "_oauth", None)
            probe = getattr(inner, "is_authorized", None)
        self._auth_probe = probe if callable(probe) else None
        # 失效登记：显式注入优先，否则取 XBinding.invalidate
        if invalidator is not None:
            self._invalidator: Callable[[str, str], Any] | None = invalidator
        else:
            inv = getattr(binding_or_oauth, "invalidate", None)
            self._invalidator = inv if callable(inv) else None

    # ----------------------------------------------------------- 单轮

    async def run_once(self, account: Any) -> PollResult:
        """跑一轮提及轮询，返回五路裁决之一（裁决表见模块 docstring）。

        本方法**不抛业务异常**（网络异常 / 工作流拒绝都被结构化成 PollResult），
        只有编程错误（无法识别的账号对象等）向上传播。
        """
        aid = account_id_of(account)
        started = self._clock()

        # 裁决一：探测未授权 —— 跳过，不请求、不 invalidate（探测失效 ≠ 标记失效）
        if not await self._authorized(aid):
            logger.info("账号 %s X 授权判定无效，提及轮询跳过（未发请求、未登记失效）", aid)
            return self._result(aid, REASON_UNAUTHORIZED, started, skipped=True)

        # 限流窗口已开：同样跳过（与 XWorkflow 内置检查一致，少打一次请求）
        if self._rate is not None and self._rate.is_paused(aid, MENTIONS_ENDPOINT):
            logger.info("账号 %s 提及端点在 429 暂停窗口内，本轮跳过", aid)
            return self._result(aid, REASON_RATE_PAUSED, started, skipped=True)

        try:
            new_tweets = await self._workflow.poll_mentions(account)
        except httpx.HTTPError as exc:
            # 裁决五：网络异常 → 指数退避
            delay = self._next_backoff()
            logger.warning("账号 %s 提及轮询网络异常 %s，指数退避 %.1fs 后重试", aid, type(exc).__name__, delay)
            return self._result(aid, REASON_TRANSIENT, started, request_sent=True,
                                retry_delay=delay, error=type(exc).__name__)
        except XWorkflowError as exc:
            # 防御性裁决：工作流拒绝（未绑定 X 身份等）—— 配置态问题，正常间隔下轮再试
            self._reset_backoff()
            logger.warning("账号 %s 提及轮询被工作流拒绝: %s（水位不动，下轮重试）", aid, str(exc)[:TEXT_EXCERPT_LIMIT])
            return self._result(aid, REASON_UNBOUND, started, error=str(exc)[:TEXT_EXCERPT_LIMIT])

        # 裁决三：标记失效 —— 授权标记由有效翻转成无效 ⇒ 本轮拉取遭遇 401（workflow 已 mark_invalid）
        if not await self._authorized(aid):
            self._invalidate_once(aid, "提及轮询 401（拉取返回 401）")
            logger.warning("账号 %s 提及轮询遭遇 401：已登记授权失效（仅一次），下轮起跳过", aid)
            return self._result(aid, REASON_UNAUTHORIZED, started, request_sent=True, invalidated=True)

        # 裁决四：限流暂停 —— ledger 由未暂停翻转成暂停（XMentions 已按响应窗口 pause_on_429）
        paused_until: float | None = None
        if self._rate is not None and self._rate.is_paused(aid, MENTIONS_ENDPOINT):
            paused_until = self._ledger_pause_deadline(aid)
            if self._pause_until_hook is not None:
                await _coerce(self._pause_until_hook(aid, paused_until))
            self._reset_backoff()
            logger.info("账号 %s 提及轮询遭遇 429：暂停至 %.1f（水位保持，下轮重拉，不退避）", aid, paused_until)
            return self._result(aid, REASON_RATE_PAUSED, started, request_sent=True, paused_until=paused_until)

        # 裁决二：正常 —— 只取计数与 ID，正文当场丢弃（隐私边界）
        self._reset_backoff()
        new_ids = [str(tweet.get("id")) for tweet in (new_tweets or []) if tweet.get("id")]
        logger.info("账号 %s 提及轮询完成：新提及 %d 条（ids=%s）", aid, len(new_ids), ",".join(new_ids))
        return self._result(aid, REASON_OK, started, request_sent=True,
                            new_count=len(new_ids), new_ids=new_ids)

    # ----------------------------------------------------------- 循环

    async def run_forever(self, account: Any, *, stop_event: asyncio.Event) -> list[PollResult]:
        """后台循环：轮 → 间隔/退避 → 轮 …；``stop_event`` 置位后**当前轮跑完即退出**。

        - 正常轮间隔取 ``interval_getter()``；``transient`` 轮改用 ``PollResult.retry_delay``；
        - 间隔可被打断：``stop_event`` 在睡眠期间置位会立即醒来退出，不再开新一轮；
        - 单轮意外抛出（编程错误）→ 记日志并按退避间隔继续，循环不被拖死。

        组合根装配示例：``task_manager.register(f"x_poll:{aid}", loop.run_forever(account, stop_event=ev))``。
        返回逐轮裁决（供测试与任务回执）。
        """
        results: list[PollResult] = []
        while not stop_event.is_set():
            try:
                result = await self.run_once(account)
            except Exception:  # pragma: no cover - 防御性：单轮编程错误不拖死循环
                logger.exception("账号 %s 提及轮询单轮异常，按退避间隔继续", account_id_of(account))
                delay = self._next_backoff()
                if stop_event.is_set():
                    break
                await self._wait_or_stop(stop_event, delay)
                continue
            results.append(result)
            delay = result.retry_delay if result.reason == REASON_TRANSIENT else self._interval_getter()
            if stop_event.is_set():
                break  # 优雅停止：当前轮跑完即退出，不等下一轮间隔
            if await self._wait_or_stop(stop_event, delay):
                break
        return results

    # ----------------------------------------------------------- 内部方法

    def _result(self, account_id: str, reason: str, started: float, **kwargs: Any) -> PollResult:
        return PollResult(account_id=account_id, reason=reason, started_at=started,
                          finished_at=self._clock(), **kwargs)

    async def _authorized(self, account_id: str) -> bool:
        """授权探测：未注入探测函数时视为有效（交给 workflow 内置检查兜底）。"""
        if self._auth_probe is None:
            return True
        return bool(await _coerce(self._auth_probe(account_id)))

    def _invalidate_once(self, account_id: str, reason: str) -> None:
        """绑定级失效登记：401 时由本层调用**恰好一次**（run_once 单轮内单调用点）。"""
        if self._invalidator is None:
            logger.info("账号 %s 授权失效：未注入 invalidator，仅 oauth 侧标记生效", account_id)
            return
        self._invalidator(account_id, reason)

    def _next_backoff(self) -> float:
        """指数退避：base*1, base*2, base*4 … 封顶 max；成功后由 _reset_backoff 归零。"""
        self._transients += 1
        return min(self._backoff_base * 2 ** (self._transients - 1), self._backoff_max)

    def _reset_backoff(self) -> None:
        self._transients = 0

    def _ledger_pause_deadline(self, account_id: str) -> float:
        """读 ledger 的暂停截止（x_rate 的 RateLedger.snapshot 语义）；读不到则保守回退。"""
        snapshot = getattr(self._rate, "snapshot", None)
        if callable(snapshot):
            try:
                view = snapshot().get(f"{account_id}|{MENTIONS_ENDPOINT}")
            except Exception:  # pragma: no cover - 防御性：非预期 ledger 实现
                view = None
            deadline = view.get("paused_until") if isinstance(view, dict) else None
            if isinstance(deadline, (int, float)):
                return float(deadline)
        return self._clock() + DEFAULT_429_BACKOFF

    async def _wait_or_stop(self, stop_event: asyncio.Event, delay: float) -> bool:
        """睡 ``delay`` 秒；期间 ``stop_event`` 置位则立即醒来。返回是否已停止。"""
        if delay <= 0:
            return stop_event.is_set()
        sleep_task = asyncio.ensure_future(self._sleep(delay))
        stop_task = asyncio.ensure_future(stop_event.wait())
        try:
            done, _pending = await asyncio.wait({sleep_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (sleep_task, stop_task):
                if not task.done():
                    task.cancel()
        return stop_event.is_set()


# --------------------------------------------------------------- 发布闭环


@dataclass
class PublishSummary:
    """``list_pending`` 条目：待核对清单（**只含 id / 文本摘要 / 尝试时间**）。"""

    publish_id: str
    text_excerpt: str
    attempted_at: float


@dataclass
class PublishResult:
    """人工发布结果：``sent`` / ``failed`` / ``pending_receipt``（结果待核对）。"""

    publish_id: str
    status: str
    tweet_id: str | None = None
    error: str = ""


@dataclass
class ReconcileResult:
    """回执核对结果（重复核对幂等：第二次返回与第一次相同的结论，且绝不重发）。"""

    publish_id: str
    status: str
    tweet_id: str | None = None
    note: str = ""


class XPublishWorkflow:
    """草稿 → 人工发布 → 回执核对闭环（§3「首发流程为收件、拟稿、人工发布」）。

    - ``prepare`` 拟稿（只入库，不打 API）；
    - ``publish`` 人工发布：写请求已发出未收到回执 → ``pending_receipt``「结果待核对」，
      **不自动重发**；
    - ``reconcile`` 人工核对：拿到真实 tweet_id 后登记为 ``sent``（``XPosts.resolve_pending``，
      wave 1 已实现），**幂等**；
    - ``list_pending`` 待核对清单。

    权威存储在 ``XPosts`` 的 ``PostsStore``；本层维护一份**本进程经手记录**的视图用于
    ``list_pending``（wave 1 的 ``PostsStore`` 协议尚无 publish 记录的列举方法——组合根
    落地持久化清单时需在存储层补 ``list_publish``，此处为已知缺口登记）。
    """

    def __init__(
        self,
        posts: XPosts,
        *,
        text_excerpt_limit: int = TEXT_EXCERPT_LIMIT,
        authorization_probe: Callable[[str], Any] | None = None,
    ):
        self._posts = posts
        self._text_limit = text_excerpt_limit
        self._auth_probe = authorization_probe
        self._records: dict[str, list[PublishRecord]] = {}  # account_id → 本进程经手的发布记录

    async def prepare(self, account: Any, text: str, *, in_reply_to: str | None = None) -> str:
        """拟稿（§3 首发流程第二步）：只入草稿库，不打 API，返回 ``draft_id``。"""
        if not text or not text.strip():
            raise ValueError("草稿文本不能为空")
        aid = account_id_of(account)
        draft_id = await self._posts.draft(account, text, in_reply_to=in_reply_to)
        logger.info("账号 %s 拟稿 %s（回复 %s）：%s", aid, draft_id, in_reply_to, self._excerpt(text))
        return draft_id

    async def publish(self, account: Any, draft_id: str) -> PublishResult:
        """人工发布（§3 首发流程第三步）：只应由人工或人工显式批准的流程调用。

        前置检查：草稿存在、归属同一账号（**跨账号发布拒绝**）、授权有效（注入
        ``authorization_probe`` 时）。发布语义完全委托 ``XPosts.publish``：
        ``pending_receipt`` 绝不自动重发，事后由人工经 ``reconcile`` 核对。
        """
        aid = account_id_of(account)
        if self._auth_probe is not None and not bool(await _coerce(self._auth_probe(aid))):
            raise XUnauthorizedError(f"账号 {aid} 授权已失效，无法发布")
        draft = await self._posts.get_draft(draft_id)
        if draft is None:
            raise KeyError(f"草稿不存在: {draft_id}")
        if draft.account_id != aid:
            raise ValueError(f"草稿 {draft_id} 属于账号 {draft.account_id}，不能由账号 {aid} 发布")
        record = await self._posts.publish(draft_id)
        self._remember(record)
        logger.info("账号 %s 发布草稿 %s → %s（tweet_id=%s，文本摘要=%s）",
                    aid, draft_id, record.status, record.tweet_id, self._excerpt(record.text))
        return PublishResult(publish_id=record.publish_id, status=record.status,
                             tweet_id=record.tweet_id, error=record.error)

    async def reconcile(self, account: Any, publish_id: str, *, fresh_tweet_id: str) -> ReconcileResult:
        """补核对（§3「写请求已发出却未收到回执时显示『结果待核对』」的收口）。

        人工在 X 侧查证后，把真实 ``tweet_id`` 登记进来 → ``sent``。**幂等**：对已核对
        的记录重复调用返回相同结论，不打任何 API、不重发。
        """
        aid = account_id_of(account)
        record = await self._posts.resolve_pending(publish_id, tweet_id=fresh_tweet_id)
        if record.account_id != aid:
            raise ValueError(f"发布记录 {publish_id} 属于账号 {record.account_id}，不能由账号 {aid} 核对")
        self._remember(record)
        logger.info("账号 %s 核对发布 %s → %s（tweet_id=%s）", aid, publish_id, record.status, record.tweet_id)
        return ReconcileResult(publish_id=record.publish_id, status=record.status,
                               tweet_id=record.tweet_id, note=record.error)

    async def list_pending(self, account: Any) -> list[PublishSummary]:
        """待核对清单：``pending_receipt`` 状态的发布记录，只含 id / 文本摘要 / 尝试时间。"""
        aid = account_id_of(account)
        summaries: list[PublishSummary] = []
        for record in self._records.get(aid, []):
            if record.status == STATUS_PENDING:
                summaries.append(PublishSummary(
                    publish_id=record.publish_id,
                    text_excerpt=self._excerpt(record.text),
                    attempted_at=record.updated_at,
                ))
        return summaries

    # ----------------------------------------------------------- 内部方法

    def _remember(self, record: PublishRecord) -> None:
        """记入本进程视图（按 publish_id 去重替换）。"""
        entries = self._records.setdefault(record.account_id, [])
        for index, existing in enumerate(entries):
            if existing.publish_id == record.publish_id:
                entries[index] = record
                return
        entries.append(record)

    def _excerpt(self, text: str | None) -> str:
        """文本截断摘要（日志与清单共用）：超长截断加省略号，日志永不出现全文。"""
        if not text:
            return ""
        if len(text) <= self._text_limit:
            return text
        return text[: self._text_limit] + "…"
