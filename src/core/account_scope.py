"""账号作用域运行时（3.0 多账号管线的库级骨架）。

契约源：docs/3.0/design.md §6（账号作用域运行时）+ §1（会话键）。

定位：
- 这是**库级骨架**，不是可独立运行的入口。``main.py`` 组合根在**阶段二**把
  ``AccountScope``/``AccountRouter`` 与连接管理、AIClient、PersonaManager 等进程级
  服务装配起来；本模块不 import 任何启动期装配代码。
- QQ 单账号既有链路（``src/core/message_router.py``）**保持不变**：3.0 能力以新模块
  引入，二者由组合根分流（[DOC] design.md §0「增量式」）。旧插件经
  ``src/core/legacy_compat.py`` 的 QQ 兼容视图无感运行。
- 一个账号 = 一份运行时状态（上下文/冷却/预算/去重复读全部按
  ``SessionKey.composite()`` 定位），进程级服务共享（[DOC] design.md §6）。

纪律（[DOC] design.md §0）：
- **不重造业务规则**：本模块只把既有 ``int`` 群号键换成 ``SessionKey.composite()``
  字符串键，配置取值、概率簇、TTL 容器、预算口径一律沿用 ``src/config.Settings``
  （或注入的 config 视图），行为对齐 ``CooldownManager`` / ``BudgetManager`` /
  ``ContextManager`` / ``RepeatDetector`` 的既有实现。
- 阶段一只做最小可用编排骨架 + 单测；主动聊天概率簇、引战检测、消息分析、
  多条回复分段、表情包/文件组装等既有能力**不在本骨架内**（见模块底部「缺口清单」）。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional, Protocol

from src.core import name_mention
from src.core.conversation import similar_reply
from src.core.repeat_detector import RepeatDetector
from src.core.reply_plan import first_text
from src.core.sanitizer import sanitize_untrusted_text
from src.identity.session import SessionKey
from src.models import GroupState
from src.utils.expiring_map import ExpiringMap
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)

# 默认值与 src/config.Settings 逐条一致（[DOC] 复用既有语义，不重造规则）
DEFAULT_CONTEXT_SIZE = 300
DEFAULT_USER_COOLDOWN = 5
DEFAULT_BOT_COOLDOWN = 2
DEFAULT_MAX_CONSECUTIVE_REPLIES = 3
DEFAULT_BOT_CONSECUTIVE_REPLY_COOLDOWN = 60
DEFAULT_DAILY_AI_CALL_BUDGET = 1000
DEFAULT_GROUP_DAILY_AI_CALL_BUDGET = 300
DEFAULT_USER_AI_CALL_MIN_INTERVAL = 10
DEFAULT_MAX_CONTEXT_MESSAGES = 150
USER_STATE_TTL_SECONDS = 86400  # 与 GroupState/GlobalState 的 TTL 容器一致


def _cfg(config: Any, name: str, default: Any) -> Any:
    """防御性配置取值（与 ContextManager._prob 同一纪律：缺键兜底默认值，不抛异常）。"""
    return getattr(config, name, default)


class ScopeSender(Protocol):
    """账号出站句柄契约：回复一律沿「产生事件的那个账号」出站（[DOC] design.md §6）。

    组合根为每个账号注入一个实现（适配该账号的连接/协议）；
    ``session_key`` 携带账号与会话定位，实现方只负责把 ``message`` 发出去。
    """

    async def send_group(self, session_key: SessionKey, message: str) -> bool:
        """发群消息；成功返回 True，失败/异常由调用方兜底（实现方可不抛）。"""
        ...

    async def send_private(self, session_key: SessionKey, message: str) -> bool:
        """发私聊消息；语义同上。"""
        ...


# AI 调用注入点：(user_message, context_text, scope) -> 回复文本（None=放弃回复）
AICall = Callable[[str, str, "AccountScope"], Awaitable[Optional[str]]]


@dataclass
class _MentionShim:
    """name_mention.detect 的账号作用域适配（GroupMessage 语义子集）。

    account scope 版注解：既有 name_mention 按**数字群号**查群特色昵称仓库
    （GroupNicknameStore.entries_for(group_id)）；账号作用域里群号是不透明
    external_id，``group_id`` 置 None。群特色昵称的按账号隔离由组合根在阶段二
    注入账号级 nickname store（见 AccountScope.nickname_store），数字语义的旧
    store 需经 legacy_compat 适配——此处保持 name_mention 既有判定逻辑不变。
    """

    clean_text: str
    group_id: Any = None


class ScopedBudget:
    """AI 调用预算（账号作用域版）：账号总额 + 会话级 + 用户限速三层。

    与 ``BudgetManager`` 的逐条对应（[DOC] design.md §6：一个账号的额度不被另一账号消耗）：
    - 原**全局**层 -> **账号总额**（``ai_budget_count``）：本账号独占，进程内不共享；
    - 原**群**级   -> **会话级**（``session_ai_budget_count``，键=SessionKey.composite()）；
    - 用户限速     -> ``(composite, user_id)`` 二元键（ExpiringMap，TTL 对齐 86400）。

    与 BudgetManager 同口径的规则：
    - ``check`` 是唯一扣减点；跨天先重置；拒绝原因沿用 ``''/'user'/'global'/'group'``
      （``'global'`` 在本作用域语义=账号总额，便于上层复用同一套分支处理）；
    - ``peek`` 只读预检不扣减；``refund`` 回退一次 check() 的扣减（「一次用户消息
      只扣一次预算」）；``spend`` 供后台任务记账（不拦、不通知）。
    - 「额度用尽提示」的发消息动作不属于记账层：由 router/sender 层在阶段二按账号
      出站（避免预算层反向依赖 sender），本类只提供 ``notified`` 状态记账。
    """

    def __init__(self, config: Any):
        self.config = config
        self.ai_budget_date = ""
        self.ai_budget_count = 0
        self.session_ai_budget_count: Dict[str, int] = {}
        self.budget_notified: Dict[str, str] = {}  # composite -> 已提示日期
        self.user_ai_last_call = ExpiringMap(ttl_seconds=USER_STATE_TTL_SECONDS, max_size=4096)
        self._prev_user_call: Dict[tuple, float] = {}  # (composite, user_id) -> check 前时间戳
        self._refund_tokens: Dict[tuple, list] = {}  # 兼容 check()：对外每键最多保留最近 1 条 token
        self._refund_pending: Dict[tuple, list] = {}  # 旧调用待退款队列（同样有界：每个 key 最多 4 条）
        self._token_seq: int = 0

    def _rollover_to_today(self) -> str:
        today = datetime.now().strftime("%Y-%m-%d")
        if self.ai_budget_date != today:
            self.ai_budget_date = today
            self.ai_budget_count = 0
            self.session_ai_budget_count.clear()
            self.budget_notified.clear()
        return today

    @staticmethod
    def _key_of(session_key: SessionKey) -> str:
        return session_key.composite() if hasattr(session_key, "composite") else str(session_key)

    def check_with_token(self, session_key: SessionKey, user_id: int,
                         user_interval: bool = True) -> tuple:
        """与 check 同语义，返回 (是否允许, 拒绝原因, token)；token 由调用方持有。

        同 key/user 并发乱序退款时，token 只恢复自己那一次扣减与仍属于自己的用户时间戳，
        不覆盖后来成功消息写入的更晚时间戳。
        """
        key = self._key_of(session_key)
        self._rollover_to_today()
        if user_interval and _cfg(self.config, "USER_AI_CALL_MIN_INTERVAL",
                                  DEFAULT_USER_AI_CALL_MIN_INTERVAL) > 0:
            last = self.user_ai_last_call.get((key, user_id), 0.0)
            if time.time() - last < _cfg(self.config, "USER_AI_CALL_MIN_INTERVAL",
                                         DEFAULT_USER_AI_CALL_MIN_INTERVAL):
                return False, "user", None
        daily = _cfg(self.config, "DAILY_AI_CALL_BUDGET", DEFAULT_DAILY_AI_CALL_BUDGET)
        if daily > 0 and self.ai_budget_count + 1 > daily:
            return False, "global", None
        gcount = self.session_ai_budget_count.get(key, 0) + 1
        group_daily = _cfg(self.config, "GROUP_DAILY_AI_CALL_BUDGET",
                           DEFAULT_GROUP_DAILY_AI_CALL_BUDGET)
        if group_daily > 0 and gcount > group_daily:
            return False, "group", None
        self.ai_budget_count += 1
        self.session_ai_budget_count[key] = gcount
        prev_ts = None
        written_ts = None
        if user_interval:
            prev_ts = self.user_ai_last_call.get((key, user_id), 0.0)
            self._prev_user_call[(key, user_id)] = prev_ts
            written_ts = time.time()
            self.user_ai_last_call.set((key, user_id), written_ts)
        self._token_seq += 1
        token = {
            "id": self._token_seq,
            "key": key,
            "user_id": user_id,
            "date": self.ai_budget_date,
            "user_interval": bool(user_interval),
            "prev_ts": prev_ts,
            "written_ts": written_ts,
        }
        return True, "", token

    def check(self, session_key: SessionKey, user_id: int, user_interval: bool = True) -> tuple:
        """返回 (是否允许, 拒绝原因)。原因: ''(允许) / 'user' / 'global' / 'group'。

        语义与 BudgetManager.check 逐一一致（通过全部闸门后扣减），
        差别仅是键从 int 群号换成 SessionKey.composite()、全局层换成账号总额。
        """
        allowed, reason, token = self.check_with_token(session_key, user_id, user_interval=user_interval)
        if allowed and token is not None:
            key = (token["key"], user_id)
            self._refund_tokens[key] = [token]
            pending = self._refund_pending.get(key)
            if pending is None:
                pending = []
                self._refund_pending[key] = pending
            pending.append(token)
            if len(pending) > 4:
                del pending[:-4]
        return allowed, reason

    def peek(self, session_key: SessionKey, user_id: int, user_interval: bool = True) -> tuple:
        """只读预检：与 check 同一套拒绝条件，但不消耗预算、不更新任何状态。"""
        key = self._key_of(session_key)
        same_day = self.ai_budget_date == datetime.now().strftime("%Y-%m-%d")
        if user_interval and _cfg(self.config, "USER_AI_CALL_MIN_INTERVAL",
                                  DEFAULT_USER_AI_CALL_MIN_INTERVAL) > 0:
            last = self.user_ai_last_call.get((key, user_id), 0.0)
            if time.time() - last < _cfg(self.config, "USER_AI_CALL_MIN_INTERVAL",
                                         DEFAULT_USER_AI_CALL_MIN_INTERVAL):
                return False, "user"
        budget_count = self.ai_budget_count if same_day else 0
        daily = _cfg(self.config, "DAILY_AI_CALL_BUDGET", DEFAULT_DAILY_AI_CALL_BUDGET)
        if daily > 0 and budget_count + 1 > daily:
            return False, "global"
        gcount = (self.session_ai_budget_count.get(key, 0) if same_day else 0) + 1
        group_daily = _cfg(self.config, "GROUP_DAILY_AI_CALL_BUDGET",
                           DEFAULT_GROUP_DAILY_AI_CALL_BUDGET)
        if group_daily > 0 and gcount > group_daily:
            return False, "group"
        return True, ""

    def refund(self, session_key: SessionKey, user_id: int, user_interval: bool = True, *,
               token: dict | None = None) -> None:
        """回退一次 check() 的扣减（带日期/代次校验，跨天或重复调用不污染新账）。

        传 token 时精确匹配该次 check；未传时兼容旧调用（最近一条 token）。
        """
        key = self._key_of(session_key)
        bucket = (key, user_id)
        if token is None:
            pending = self._refund_pending.get(bucket)
            if pending:
                token = pending.pop(0)
                if not pending:
                    self._refund_pending.pop(bucket, None)
            else:
                tokens = self._refund_tokens.get(bucket)
                if not tokens:
                    return
                token = tokens.pop()
                if not tokens:
                    self._refund_tokens.pop(bucket, None)
        else:
            if token.get("key") != key or token.get("user_id") != user_id:
                return
            pending = self._refund_pending.get(bucket)
            if pending:
                kept_pending = [t for t in pending if t is not token and t.get("id") != token.get("id")]
                if kept_pending:
                    self._refund_pending[bucket] = kept_pending
                else:
                    self._refund_pending.pop(bucket, None)
        tokens = self._refund_tokens.get(bucket)
        if tokens:
            kept = [t for t in tokens if t is not token and t.get("id") != token.get("id")]
            if kept:
                self._refund_tokens[bucket] = kept
            else:
                self._refund_tokens.pop(bucket, None)
        if (token.get("date") != datetime.now().strftime("%Y-%m-%d")
                or self.ai_budget_date != token.get("date")):
            return
        self.ai_budget_count = max(0, int(self.ai_budget_count) - 1)
        gcount = int(self.session_ai_budget_count.get(key, 0))
        if gcount > 0:
            self.session_ai_budget_count[key] = gcount - 1
        if user_interval and token.get("user_interval") and token.get("prev_ts") is not None:
            current = self.user_ai_last_call.get((key, user_id), 0.0)
            written = token.get("written_ts")
            if written is None or current == written:
                self.user_ai_last_call.set((key, user_id), token["prev_ts"])
            self._prev_user_call.pop((key, user_id), None)

    def spend(self, session_key: SessionKey) -> None:
        """后台任务记账：只消耗账号总额+会话级计数，不拦、不通知（与 BudgetManager.spend 对应）。"""
        key = session_key.composite()
        self._rollover_to_today()
        self.ai_budget_count += 1
        self.session_ai_budget_count[key] = self.session_ai_budget_count.get(key, 0) + 1


class ScopedPolicyState:
    """一个账号的策略状态：上下文/冷却/预算/去重全部按 ``SessionKey.composite()`` 定位。

    既有实现（PolicyEngine 持有的 ``Dict[int, GroupState]``）里所有 int 群号键，
    在此一律换成 composite 字符串键；**GroupState 容器本身直接复用**（deque 容量、
    ExpiringMap TTL、recent_bot_replies/processed_msg_ids 的 maxlen 全部沿用既有语义）。

    对齐关系（[DOC] design.md §6）：
    - 上下文 deque：容量 = 注入 context_size（默认 Settings.CONTEXT_SIZE=300），与
      ``ContextManager`` 同构（含摘要 checkpoint 头部与不可信清洗）；
    - 用户冷却：``user_last_time``（ExpiringMap TTL 24h）+ USER_COOLDOWN，对齐
      ``CooldownManager``；
    - 机器人冷却：账号级 BOT_COOLDOWN（原全局 bot_last_reply_global 的账号隔离版）
      + 会话级连续回复惩罚（MAX_CONSECUTIVE_REPLIES / BOT_CONSECUTIVE_REPLY_COOLDOWN）；
    - 预算：见 ``ScopedBudget``；
    - 最近回复去重：复用单账号语序与语气判定；
    - 复读检测：**组合** ``RepeatDetector`` 实例按 session key 分桶（不重写判定逻辑）。
    """

    def __init__(self, config: Any, context_size: Optional[int] = None, *, account_id: str = ""):
        self.config = config
        self.account_id = account_id
        self.context_size = int(context_size if context_size is not None else
                                _cfg(config, "CONTEXT_SIZE", DEFAULT_CONTEXT_SIZE))
        # composite -> 会话状态（复用 GroupState：deque/ExpiringMap/recent_replies 全沿用）
        self.sessions: Dict[str, GroupState] = {}
        # composite -> 该会话独占的复读检测器（组合而非重写，见 check_and_record_repeat）
        self._repeat_detectors: Dict[str, RepeatDetector] = {}
        # 账号级状态（原 GlobalState 中按账号隔离的部分）
        self.bot_last_reply: float = 0.0
        self.budget = ScopedBudget(config)
        # (composite, user_id) -> 用户冷却写入时间戳队列（用于乱序失败时避免覆盖后续成功消息）
        self._user_time_writes: Dict[tuple, list] = {}

    # ---------- 会话状态定位（int 群号键 -> composite 字符串键） ----------
    def get_session_state(self, session_key: SessionKey) -> GroupState:
        """按 SessionKey.composite() 取/建会话状态（对应 CooldownManager.get_group_state）。"""
        key = session_key.composite()
        state = self.sessions.get(key)
        if state is None:
            state = GroupState(context_size=self.context_size)
            self.sessions[key] = state
            logger.debug("account=%s session state created: %s", self.account_id, key)
        return state

    # ---------- 上下文（对齐 ContextManager） ----------
    def add_context(self, session_key: SessionKey, user_id: int, message: str, is_bot: bool = False,
                    digest_text: Optional[str] = None) -> None:
        """消息进工作 deque（容量=self.context_size，同 GroupState 既有语义）。"""
        state = self.get_session_state(session_key)
        state.last_activity = time.time()
        state.context.append({
            "user_id": user_id,
            "message": message,
            "is_bot": is_bot,
            "time": state.last_activity,
        })

    def get_context_text(self, session_key: SessionKey,
                         max_messages: int = DEFAULT_MAX_CONTEXT_MESSAGES) -> str:
        """组装上下文文本：与 ContextManager.get_context_text 逐句对齐
        （摘要 checkpoint 头部 + 历史消息按不可信数据清洗 + ``[idx] 用户/机器人: 文本``）。"""
        from src.core.context_manager import build_context_text, _tail
        state = self.get_session_state(session_key)
        msgs = _tail(state.context, max_messages) if max_messages > 0 else []
        return build_context_text(self.config, msgs, getattr(state, "digest_checkpoint", None))

    def set_digest_checkpoint(self, session_key: SessionKey, checkpoint: str) -> None:
        """覆盖式写入本会话摘要（与 ContextManager.set_digest_checkpoint 同语义）。"""
        self.get_session_state(session_key).digest_checkpoint = checkpoint

    def get_digest_checkpoint(self, session_key: SessionKey) -> Optional[str]:
        return getattr(self.get_session_state(session_key), "digest_checkpoint", None)

    # ---------- 崩溃备份接口占位（阶段一纯内存；阶段二接持久化存储） ----------
    def snapshot(self) -> Dict[str, list]:
        """占位接口：拍本账号全部会话上下文的内存快照（不落盘、不阻塞）。

        阶段二由组合根接入 SQLite 备份存储（对齐 ContextManager.save_context_backup
        的「每会话最近 50 条」语义）；阶段一保持纯方法实现，便于单测验证可快照性。
        """
        try:
            return {key: list(state.context) for key, state in self.sessions.items()}
        except Exception as exc:  # noqa: BLE001 - 快照失败不得影响主链路
            logger.error("account=%s context snapshot failed: %s", self.account_id, exc)
            return {}

    def restore(self, data: Dict[str, list]) -> int:
        """占位接口：从 snapshot() 的输出恢复上下文（非法 composite 跳过并记日志）。"""
        restored = 0
        for key, messages in (data or {}).items():
            try:
                session_key = SessionKey.from_composite(key)
            except ValueError as exc:
                logger.warning("account=%s skip invalid composite on restore: %s (%s)",
                               self.account_id, key, exc)
                continue
            state = self.get_session_state(session_key)
            state.context.clear()
            state.context.extend(messages)
            restored += len(messages)
        return restored

    # ---------- 冷却（对齐 CooldownManager，键换 composite） ----------
    def can_user_reply(self, session_key: SessionKey, user_id: int) -> bool:
        state = self.get_session_state(session_key)
        last = state.user_last_time.get(str(user_id), 0.0)
        return (time.time() - last) >= _cfg(self.config, "USER_COOLDOWN", DEFAULT_USER_COOLDOWN)

    def update_user_time(self, session_key: SessionKey, user_id: int) -> None:
        state = self.get_session_state(session_key)
        now = time.time()
        state.user_last_time.set(str(user_id), now)
        bucket = (session_key.composite(), str(user_id))
        writes = self._user_time_writes.get(bucket)
        if writes is None:
            writes = []
            self._user_time_writes[bucket] = writes
        writes.append(now)
        if len(writes) > 8:
            del writes[:-8]

    def get_user_time(self, session_key: SessionKey, user_id: int) -> float:
        state = self.get_session_state(session_key)
        return float(state.user_last_time.get(str(user_id), 0.0) or 0.0)

    def confirm_user_time(self, session_key: SessionKey, user_id: int, written: float) -> None:
        """消息成功完成：清除该次冷却写入记录（无泄漏）。"""
        bucket = (session_key.composite(), str(user_id))
        writes = self._user_time_writes.get(bucket)
        if not writes:
            return
        kept = [ts for ts in writes if ts != written]
        if kept:
            self._user_time_writes[bucket] = kept
        else:
            self._user_time_writes.pop(bucket, None)

    def restore_user_time(self, session_key: SessionKey, user_id: int, previous: float, *,
                          expected: Optional[float] = None) -> None:
        """恢复用户冷却时间。

        传 expected 时仅当当前值仍是这次消息写入的值才恢复（防覆盖后续消息）；
        旧 3 参调用按写入队列最早一条匹配当前值，当前值已被后续消息覆盖则跳过。
        """
        state = self.get_session_state(session_key)
        current = self.get_user_time(session_key, user_id)
        bucket = (session_key.composite(), str(user_id))
        writes = self._user_time_writes.get(bucket)
        if expected is not None:
            if writes:
                kept = [ts for ts in writes if ts != expected]
                if kept:
                    self._user_time_writes[bucket] = kept
                else:
                    self._user_time_writes.pop(bucket, None)
            if current != expected:
                return
        elif writes:
            written = writes.pop(0)
            if not writes:
                self._user_time_writes.pop(bucket, None)
            if current != written:
                return
        if previous:
            state.user_last_time.set(str(user_id), previous)
        else:
            state.user_last_time.delete(str(user_id))

    def can_bot_reply(self, session_key: SessionKey) -> bool:
        now = time.time()
        if now - self.bot_last_reply < _cfg(self.config, "BOT_COOLDOWN", DEFAULT_BOT_COOLDOWN):
            logger.debug("account=%s bot cooldown (account level)", self.account_id)
            return False
        state = self.get_session_state(session_key)
        if now < state.block_until:
            logger.debug("account=%s session blocked until %s", self.account_id, state.block_until)
            return False
        return True

    def record_bot_reply(self, session_key: SessionKey) -> None:
        """记录一次 bot 回复：刷新账号级 BOT_COOLDOWN 时间 + 会话级连续回复惩罚。"""
        now = time.time()
        self.bot_last_reply = now
        state = self.get_session_state(session_key)
        state.group_last_reply_time = now
        state.consecutive_replies += 1
        logger.debug("account=%s session=%s consecutive replies: %s",
                     self.account_id, session_key.composite(), state.consecutive_replies)
        max_consecutive = _cfg(self.config, "MAX_CONSECUTIVE_REPLIES", DEFAULT_MAX_CONSECUTIVE_REPLIES)
        if state.consecutive_replies >= max_consecutive:
            state.block_until = now + _cfg(self.config, "BOT_CONSECUTIVE_REPLY_COOLDOWN",
                                            DEFAULT_BOT_CONSECUTIVE_REPLY_COOLDOWN)
            state.consecutive_replies = 0
            logger.info("account=%s session=%s entered consecutive-reply cooldown",
                        self.account_id, session_key.composite())

    # ---------- 最近回复去重（对齐 ContextManager） ----------
    def is_duplicate_reply(self, session_key: SessionKey, reply: str) -> bool:
        state = self.get_session_state(session_key)
        return similar_reply(reply, state.recent_bot_replies)

    def add_recent_reply(self, session_key: SessionKey, reply: str) -> None:
        state = self.get_session_state(session_key)
        state.recent_bot_replies.append(reply)

    # ---------- 复读检测（组合 RepeatDetector，按 session key 分桶） ----------
    def check_and_record_repeat(self, session_key: SessionKey, content: str) -> bool:
        """ True 表示应复读。

        实现方式（组合而非重写）：每个 composite 持有**独占的** RepeatDetector 实例，
        其 ``groups`` 桶里只放本会话的 GroupState（用固定占位键 0），从而完整复用
        RepeatDetector 的窗口/阈值/缓存上限语义，键却按 session key 隔离。
        """
        key = session_key.composite()
        detector = self._repeat_detectors.get(key)
        if detector is None:
            detector = RepeatDetector(self.config, {0: self.get_session_state(session_key)})
            self._repeat_detectors[key] = detector
        return detector.check_and_record_repeat(content, 0)

    # ---------- 消息去重（对齐 message_router 的 processed_msg_ids 用法） ----------
    def is_processed(self, session_key: SessionKey, message_id: Optional[int]) -> bool:
        if message_id is None:
            return False
        return message_id in self.get_session_state(session_key).processed_msg_ids

    def mark_processed(self, session_key: SessionKey, message_id: Optional[int]) -> None:
        if message_id is None:
            return
        self.get_session_state(session_key).processed_msg_ids.append(message_id)

    # ---------- 内存治理（对齐 PolicyEngine.prune_stale_*） ----------
    def prune_stale_state(self) -> int:
        """清理 TTL 容器过期条目（业务正确性不依赖它，仅防堆积；对齐 prune_stale_state）。"""
        removed = 0
        for state in self.sessions.values():
            removed += state.user_last_time.cleanup()
        removed += self.budget.user_ai_last_call.cleanup()
        if removed:
            logger.info("account=%s pruned %d expired state entries", self.account_id, removed)
        return removed

    def prune_stale_sessions(self, max_idle_seconds: float = 86400.0) -> int:
        """清理超过 max_idle 无活动的会话状态（对齐 PolicyEngine.prune_stale_groups）。"""
        now = time.time()
        stale = [key for key, state in self.sessions.items()
                 if now - state.last_activity > max_idle_seconds]
        for key in stale:
            self.sessions.pop(key, None)
            self._repeat_detectors.pop(key, None)
        if stale:
            logger.info("account=%s pruned %d inactive session states", self.account_id, len(stale))
        return len(stale)


class AccountScope:
    """一个账号的运行时状态容器（[DOC] design.md §6：上下文/冷却/预算全部按账号隔离）。

    持有：
    - ``account_id`` / ``platform_id``：身份（3.0 账号记录的稳定本地 ID）；
    - ``sender``：出站句柄（注入，满足 ``ScopeSender`` 协议；回复经它沿原账号出站）；
    - ``policy``：本账号独占的 ``ScopedPolicyState``；
    - ``nickname_store``：群特色昵称仓库（组合根阶段二注入账号级 store；
      None=只认 BOT_NICKNAME，与既有 name_mention 行为一致）。
    """

    def __init__(self, account_id: str, platform_id: str, sender: ScopeSender, config: Any,
                 *, context_size: Optional[int] = None, nickname_store: Any = None):
        if not account_id:
            raise ValueError("account_id 不能为空")
        self.account_id = account_id
        self.platform_id = platform_id
        self.sender = sender
        self.config = config
        self.nickname_store = nickname_store
        self.policy = ScopedPolicyState(config, context_size, account_id=account_id)

    async def send(self, session_key: SessionKey, message: str) -> bool:
        """按会话类型沿本账号出站（群/频道/临时走 send_group，私聊走 send_private）。

        实现方异常统一兜底为 False（错路一律结构化日志不抛，由 router 记账）。
        """
        try:
            if session_key.conversation_type == "private":
                return bool(await self.sender.send_private(session_key, message))
            return bool(await self.sender.send_group(session_key, message))
        except Exception as exc:  # noqa: BLE001 - 出站失败不得打断事件处理主链路
            logger.error("account=%s send failed session=%s: %s",
                         self.account_id, session_key.composite(), exc,
                         extra={"event": "send_failed", "account_id": self.account_id,
                                "session_key": session_key.composite()})
            return False


class AccountRouter:
    """账号作用域事件编排（最小可用骨架，阶段一）。

    ``process_event(scope, event, ai_call=..., config=...)`` 编排：
    上下文写入 → 召唤判定（@ / 回复 bot / 名字唤起）→ 冷却/预算闸门 →
    ``ai_call(user_message, context_text, scope)`` → 回复经 ``scope.sender``
    **沿原账号出站** → 记录上下文与最近回复。

    与既有 ``MessageRouter._handle_message`` 的对齐/裁剪：
    - 保留：消息去重、上下文写入、召唤判定（is_mentioned / is_reply_to_bot /
      name_mention）、ANTI_SPAM 冷却闸门（召唤绕过节流，与 is_summoned 一致）、
      预算唯一扣减点、空回复兜底与 refund、出站记账；
    - 阶段二再接：主动聊天概率簇（should_reply_by_context）、引战检测、消息分析、
      记忆指令、多条回复分段（ReplyPlan）、表情包/文件组装、白名单（见缺口清单）。

    结构化日志 + 不抛：任何错路（非消息事件、无法定位会话、无 actor、去重、闸门
    拒绝、AI 异常、出站失败）都返回 ``{"ok": False, "reason": ...}`` 回执或 None，
    绝不把异常抛给调用方（组合根只负责分发）。
    """

    @staticmethod
    def _external_component(value: Any) -> Optional[str]:
        """外部 ID 归一为 SessionKey 合法字符串；空串/空白/分隔符视为不可路由。"""
        if value is None:
            return None
        text = str(value)
        if not text or not text.strip() or "|" in text:
            return None
        return text

    def session_key_for(self, scope: AccountScope, event: Any) -> Optional[SessionKey]:
        """InternalEvent → 账号作用域会话键（external_id 一律字符串，[DOC] design.md §1）。

        - group 场景：external_id=str(group_id)
        - private 场景：external_id=str(actor_id)（_actor 即对方账号）
        - scene="temp"（临时会话，context_group_id 语义）映射到 "temp"
        空串/含分隔符等非法 ID 统一返回 None，不抛异常（绝不抛契约）。
        """
        account_id = scope.account_id
        try:
            if event.scope == "temp" or event.scene in ("temp", "group_temp"):
                ext = self._external_component(event.actor_id)
                if ext is None:
                    return None
                return SessionKey(account_id, "temp", ext)
            if event.scope == "group" or event.scene == "group":
                ext = self._external_component(event.group_id)
                if ext is None:
                    return None
                return SessionKey(account_id, "group", ext)
            if event.scope == "private" or event.scene in ("friend", "stranger"):
                ext = self._external_component(event.actor_id)
                if ext is None:
                    return None
                if event.scene == "temp":
                    return SessionKey(account_id, "temp", ext)
                return SessionKey(account_id, "private", ext)
            return None
        except (TypeError, ValueError) as exc:
            logger.warning("account_scope_invalid_session account=%s err=%s", account_id, exc)
            return None

    async def process_event(self, scope: AccountScope, event: Any, *,
                            ai_call: AICall, config: Any = None) -> Optional[dict]:
        """处理一个事件，返回结构化回执（或 None=事件未被本骨架处理）。

        回执：``{"ok": bool, "account_id", "session_key"（composite）, "reply", "reason"}``。
        """
        if config is None:
            config = scope.config
        if event.kind != "message":
            logger.debug("account_scope_ignore account=%s kind=%s", scope.account_id, event.kind)
            return None
        session_key: Optional[SessionKey] = None
        try:
            session_key = self.session_key_for(scope, event)
            if session_key is None:
                logger.info("account_scope_unroutable account=%s scope=%s scene=%s",
                            scope.account_id, event.scope, event.scene)
                return None
            if not event.actor_id:
                logger.info("account_scope_rejected account=%s reason=no_actor",
                            scope.account_id, extra={"event": "message_rejected"})
                return None
            return await self._process_message(scope, event, session_key, ai_call, config)
        except Exception as exc:  # noqa: BLE001 - 主链路绝不因单事件崩溃
            composite = session_key.composite() if session_key is not None else ""
            logger.error("account_scope_error account=%s session=%s: %s",
                         scope.account_id, composite, exc,
                         extra={"event": "account_scope_error", "account_id": scope.account_id,
                                "session_key": composite})
            return {"ok": False, "account_id": scope.account_id,
                    "session_key": composite, "reply": None,
                    "reason": "internal_error"}

    async def _process_message(self, scope: AccountScope, event: Any,
                               session_key: SessionKey, ai_call: AICall, config: Any) -> dict:
        policy = scope.policy
        composite = session_key.composite()
        user_id = event.actor_id

        logger.info("message_received account=%s session=%s user=%s msg_id=%s",
                    scope.account_id, composite, user_id, event.message_id,
                    extra={"event": "message_received", "account_id": scope.account_id,
                           "session_key": composite, "group_id": event.group_id})

        # 消息去重（在闸门之前：重投旧消息不重复扣预算，与 message_router 一致）
        if policy.is_processed(session_key, event.message_id):
            logger.info("message_rejected account=%s session=%s reason=duplicate",
                        scope.account_id, composite, extra={"event": "message_rejected"})
            return self._receipt(scope, composite, "duplicate")
        policy.mark_processed(session_key, event.message_id)

        text = event.text or ""
        is_mentioned = bool(event.is_mentioned)
        is_reply_to_bot = bool(event.is_reply_to_bot)
        summoned = is_mentioned or is_reply_to_bot
        # 名字唤起（account scope 版：见 _MentionShim 注解）
        name_hit = False if summoned else self._name_mentioned(scope, event, config)

        # 上下文写入（工作上下文存截断文本，摘要口径对齐 ContextManager）
        policy.add_context(session_key, user_id, text[:200], is_bot=False, digest_text=text)
        insight_scope = self._record_inbound(scope, event, session_key, text)

        private_allowed = getattr(self, "private_allowed", None)
        personal = (session_key.conversation_type == "private" and event.scene not in ("stranger", "temp")
                    and callable(private_allowed) and private_allowed(session_key))
        if not (summoned or name_hit or personal):
            logger.debug("not_summoned account=%s session=%s", scope.account_id, composite)
            self._note_account_decision(scope, insight_scope, event, text, "silent", "not_addressed")
            return self._receipt(scope, composite, "not_summoned")

        # 冷却闸门（ANTI_SPAM_ENABLED=false 时豁免，但用户时间仍记录，与 message_router 一致）
        if _cfg(config, "ANTI_SPAM_ENABLED", True):
            # @ / 直接回复 bot = 明确召唤：绕过 bot 节流（is_summoned 语义）
            if not summoned and not policy.can_bot_reply(session_key):
                logger.info("bot_cooldown_skip account=%s session=%s", scope.account_id, composite,
                            extra={"event": "bot_cooldown_skip"})
                self._note_account_decision(scope, insight_scope, event, text, "silent", "bot_cooldown")
                return self._receipt(scope, composite, "bot_cooldown")
            if not (is_mentioned or is_reply_to_bot):
                if not policy.can_user_reply(session_key, user_id):
                    logger.debug("user_cooldown account=%s session=%s user=%s",
                                 scope.account_id, composite, user_id)
                    self._note_account_decision(scope, insight_scope, event, text, "silent", "user_cooldown")
                    return self._receipt(scope, composite, "user_cooldown")
        # 预算闸门（唯一扣减点；reason沿用 BudgetManager 口径）；失败不更新用户冷却
        allowed, budget_reason, budget_token = policy.budget.check_with_token(session_key, user_id)
        if not allowed:
            logger.info("budget_rejected account=%s session=%s user=%s reason=%s",
                        scope.account_id, composite, user_id, budget_reason,
                        extra={"event": "budget_rejected"})
            self._note_account_decision(scope, insight_scope, event, text, "silent", "budget")
            return self._receipt(scope, composite, f"budget:{budget_reason}")
        prev_user_ts = policy.get_user_time(session_key, user_id)
        policy.update_user_time(session_key, user_id)
        written_user_ts = policy.get_user_time(session_key, user_id)

        def rollback_budget():
            policy.budget.refund(session_key, user_id, token=budget_token)
            policy.restore_user_time(session_key, user_id, prev_user_ts, expected=written_user_ts)

        context_text = policy.get_context_text(session_key)
        user_message = text.strip() or ("用户刚刚@了你，但没有说话。" if summoned else "")
        if not user_message:
            rollback_budget()
            self._note_account_decision(scope, insight_scope, event, text, "silent", "empty_reply")
            return self._receipt(scope, composite, "empty_message")

        try:
            reply = await ai_call(user_message, context_text, scope)
        except Exception as exc:  # noqa: BLE001 - AI 异常不计费、不打断
            logger.error("ai_call_failed account=%s session=%s: %s",
                         scope.account_id, composite, exc,
                         extra={"event": "ai_call_failed", "account_id": scope.account_id,
                                "session_key": composite})
            rollback_budget()
            self._note_account_decision(scope, insight_scope, event, text, "silent", "ai_error")
            return self._receipt(scope, composite, "ai_error")

        # first_text 兼容 str / None / 多条 list（与 message_router 兜底同源）
        reply_text = first_text(reply)
        if not reply_text:
            rollback_budget()
            logger.debug("empty_reply account=%s session=%s", scope.account_id, composite)
            self._note_account_decision(scope, insight_scope, event, text, "silent", "empty_reply")
            return self._receipt(scope, composite, "empty_reply")

        # 出站：沿原账号
        sent = await scope.send(session_key, reply_text)
        if not sent:
            rollback_budget()
            self._note_account_decision(scope, insight_scope, event, text, "silent", "send_failed")
            return self._receipt(scope, composite, "send_failed")

        # 记账：bot 冷却 + 连续回复惩罚 + 上下文 + 最近回复去重
        policy.confirm_user_time(session_key, user_id, written_user_ts)
        policy.record_bot_reply(session_key)
        policy.add_context(session_key, 0, reply_text[:200], is_bot=True, digest_text=reply_text)
        policy.add_recent_reply(session_key, reply_text)
        logger.info("reply_sent account=%s session=%s", scope.account_id, composite,
                    extra={"event": "reply_sent", "account_id": scope.account_id,
                           "session_key": composite})
        self._note_account_decision(scope, insight_scope, event, text, "reply",
                                    "summoned" if (summoned or name_hit) else "engaged")
        return self._receipt(scope, composite, "", ok=True, reply=reply_text)

    def _record_inbound(self, scope: AccountScope, event: Any, session_key: SessionKey,
                        text: str) -> str:
        """记录账号作用域入站信号（关系/情绪/决策）；失败不影响主流程。"""
        from src.business.insight_recorder import Inbound, account_scope
        insight_scope = account_scope(
            scope.platform_id, scope.account_id, getattr(event, "self_identity", None))
        insight = getattr(self, "insight", None)
        if insight is None:
            return insight_scope
        try:
            self_id = str((getattr(event, "self_identity", None) or {}).get("user_id") or "")
            targets = [str(m) for m in (getattr(event, "mentions", None) or [])
                       if str(m) not in ("", "all", self_id)]
            group_id = str(event.group_id) if session_key.conversation_type == "group" and event.group_id else ""
            insight.on_inbound(Inbound(
                room=insight_scope, user=str(event.actor_id or ""), text=text,
                mentioned=bool(event.is_mentioned), reply_to_bot=bool(event.is_reply_to_bot),
                has_reply_to_other=bool(getattr(event, "has_reply_to_other", False)),
                has_at_others=bool(getattr(event, "has_at_others", False)),
                now=float(event.timestamp or 0) or 0.0,
                group_id=group_id, at_targets=tuple(targets),
            ))
        except Exception:  # noqa: BLE001
            pass
        return insight_scope

    def _note_account_decision(self, scope: AccountScope, insight_scope: str, event: Any,
                               text: str, action: str, reason: str) -> None:
        insight = getattr(self, "insight", None)
        if insight is None:
            return
        try:
            from src.business.insight_recorder import note_decision

            msg = _MentionShim(clean_text=text)
            msg.is_mentioned = bool(event.is_mentioned)
            msg.is_reply_to_bot = bool(event.is_reply_to_bot)
            note_decision(insight, getattr(scope, "config", None), msg,
                          action in ("reply", "ask"), reason=reason, action=action,
                          scope=insight_scope)
        except Exception:  # noqa: BLE001
            pass

    def _name_mentioned(self, scope: AccountScope, event: Any, config: Any) -> bool:
        """名字唤起检测（复用 src/core/name_mention，account scope 版注解见 _MentionShim）。"""
        if not (event.text or "").strip():
            return False
        shim = _MentionShim(clean_text=event.text, group_id=None)
        try:
            return bool(name_mention.detect(shim, config, scope.nickname_store))
        except Exception as exc:  # noqa: BLE001 - 检测失败视为未唤起，不打断主链路
            logger.warning("name_mention_failed account=%s: %s", scope.account_id, exc)
            return False

    @staticmethod
    def _receipt(scope: AccountScope, composite: str, reason: str, *,
                 ok: bool = False, reply: Optional[str] = None) -> dict:
        return {"ok": ok, "account_id": scope.account_id, "session_key": composite,
                "reply": reply, "reason": reason}


# ---------- 阶段一缺口清单（交付给 lead 裁决，均在模块顶部 docstring 约定内） ----------
# 1. 主动聊天概率簇（ContextManager.should_reply_by_context）未接入：骨架只回
#    明确召唤（@ / 回复 bot / 名字唤起）；非召唤消息回 reason=not_summoned。
# 2. 群白名单（ALLOWED_GROUP_IDS）未接入：3.0 白名单语义拟由 config_store 会话级
#    覆盖提供，阶段二组合根装配。
# 3. 多条回复分段（ReplyPlan/reply_dispatch）、表情包与文件组装、引战检测、
#    记忆指令解析、消息分析器均不在骨架内（共享进程级服务由组合根注入）。
# 4. 额度用尽提示（BudgetManager.notify_exhausted）未实现：发消息属出站动作，
#    由 router 层按账号出站更合逻辑（ScopedBudget 只记账）。
