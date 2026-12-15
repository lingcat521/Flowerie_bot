import time
from datetime import datetime
from typing import Tuple

from src.config import Settings
from src.models import GlobalState
from src.services.sender import Sender
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)


class BudgetManager:
    """AI 调用预算（从 MessageRouter 拆分）：全局 + 每群 + 每用户三层限速。

    - 全局预算：整个 Bot 每日 AI 调用上限，防 API 额度被刷爆
    - 群级预算：防止一个群刷光全局额度
    - 用户限速：同一用户两次 AI 回复的最小间隔
    - 额度用尽提示：每天每群最多发一次，避免刷屏
    """

    def __init__(self, config: Settings, global_state: GlobalState, sender: Sender):
        self.config = config
        self.global_state = global_state
        self.sender = sender
        # check() 调用前的用户限速时间戳快照，供 refund() 回退（W5：流式失败降级不二次扣费）
        self._prev_user_call: dict = {}
        # (group_id, user_id) -> 最近一次未结算 check 的 token（有界：每键最多 1 条）
        self._refund_tokens: dict = {}
        self._refund_pending: dict = {}
        self._token_seq: int = 0
    def check_with_token(self, group_id: int, user_id: int, user_interval: bool = True) -> Tuple[bool, str, dict | None]:
        """与 check 同语义，但把本次扣减的退款凭据显式返回（token 一一对应）。

        token 不被内部保管：调用方成功后丢弃，失败时用 ``refund(..., token=token)``
        精确回退该次请求，避免并发乱序退款错位与无界 token 栈。
        """
        today = datetime.now().strftime("%Y-%m-%d")
        if self.global_state.ai_budget_date != today:
            # 跨天重置
            self.global_state.ai_budget_date = today
            self.global_state.ai_budget_count = 0
            self.global_state.group_ai_budget_count.clear()
            self.global_state.budget_notified_groups.clear()

        # 用户级限速（per-user rate limit，只对聊天主路径生效）
        if user_interval and self.config.USER_AI_CALL_MIN_INTERVAL > 0:
            last = self.global_state.user_ai_last_call.get(user_id, 0.0)
            if time.time() - last < self.config.USER_AI_CALL_MIN_INTERVAL:
                return False, "user", None

        # 全局预算
        if self.config.DAILY_AI_CALL_BUDGET > 0 and self.global_state.ai_budget_count + 1 > self.config.DAILY_AI_CALL_BUDGET:
            return False, "global", None

        # 群级预算
        gcount = self.global_state.group_ai_budget_count.get(group_id, 0) + 1
        if self.config.GROUP_DAILY_AI_CALL_BUDGET > 0 and gcount > self.config.GROUP_DAILY_AI_CALL_BUDGET:
            return False, "group", None

        self.global_state.ai_budget_count += 1
        self.global_state.group_ai_budget_count[group_id] = gcount
        prev_ts = None
        written_ts = None
        if user_interval:
            prev_ts = self.global_state.user_ai_last_call.get(user_id, 0.0)
            self._prev_user_call[user_id] = prev_ts
            written_ts = time.time()
            self.global_state.user_ai_last_call.set(user_id, written_ts)
        self._token_seq += 1
        token = {
            "id": self._token_seq,
            "group_id": group_id,
            "user_id": user_id,
            "date": today,
            "user_interval": bool(user_interval),
            "prev_ts": prev_ts,
            "written_ts": written_ts,
        }
        return True, "", token

    def check(self, group_id: int, user_id: int, user_interval: bool = True) -> Tuple[bool, str]:
        """返回 (是否允许, 拒绝原因)。原因: ''(允许) / 'user'(用户限速) / 'global'(全局预算) / 'group'(群预算)。

        user_interval=False：不检查也不更新用户聊天限速（用于引战检测等旁路调用，
        避免"先 toxic 后 chat"把同一条消息自己的限速触发掉）。
        """
        allowed, reason, token = self.check_with_token(group_id, user_id, user_interval=user_interval)
        if allowed and token is not None:
            # 兼容旧调用：对外只保留最近一条 token；待退款队列同样有界（最多 4 条），
            # 优先按最早未结算请求回退，避免成功回复永久堆积/乱序退款覆盖新消息。
            key = (group_id, user_id)
            self._refund_tokens[key] = [token]
            pending = self._refund_pending.get(key)
            if pending is None:
                pending = []
                self._refund_pending[key] = pending
            pending.append(token)
            if len(pending) > 4:
                del pending[:-4]
        return allowed, reason

    def refund(self, group_id: int, user_id: int, user_interval: bool = True, *,
               token: dict | None = None) -> None:
        """回退一次 check() 的扣减（带日期/代次校验，跨天或重复 refund 不污染新账）。

        传入 token 时只回退该次请求；未传时回退该键最近一条 token（兼容旧调用）。
        仅当用户限速时间戳仍是本次写入值时才恢复 prev_ts，不覆盖后续成功消息的时间戳。
        """
        key = (group_id, user_id)
        if token is None:
            pending = self._refund_pending.get(key)
            if pending:
                token = pending.pop(0)
                if not pending:
                    self._refund_pending.pop(key, None)
            else:
                tokens = self._refund_tokens.get(key)
                if not tokens:
                    return
                token = tokens.pop()
                if not tokens:
                    self._refund_tokens.pop(key, None)
        else:
            if token.get("group_id") != group_id or token.get("user_id") != user_id:
                return
            pending = self._refund_pending.get(key)
            if pending:
                kept_pending = [t for t in pending if t is not token and t.get("id") != token.get("id")]
                if kept_pending:
                    self._refund_pending[key] = kept_pending
                else:
                    self._refund_pending.pop(key, None)
        tokens = self._refund_tokens.get(key)
        if tokens:
            kept = [t for t in tokens if t is not token and t.get("id") != token.get("id")]
            if kept:
                self._refund_tokens[key] = kept
            else:
                self._refund_tokens.pop(key, None)
        today = datetime.now().strftime("%Y-%m-%d")
        if token.get("date") != today or self.global_state.ai_budget_date != token.get("date"):
            return  # 跨天/账期已切换：不动新一天的计数与用户时间戳
        self.global_state.ai_budget_count = max(0, int(self.global_state.ai_budget_count) - 1)
        gcount = int(self.global_state.group_ai_budget_count.get(group_id, 0))
        if gcount > 0:
            self.global_state.group_ai_budget_count[group_id] = gcount - 1
        if user_interval and token.get("user_interval") and token.get("prev_ts") is not None:
            current = self.global_state.user_ai_last_call.get(user_id, 0.0)
            written = token.get("written_ts")
            if written is None or current == written:
                self.global_state.user_ai_last_call.set(user_id, token["prev_ts"])
            self._prev_user_call.pop(user_id, None)
            self._prev_user_call.pop(user_id, None)

    def spend(self, group_id: int) -> None:
        """后台批量任务（每日摘要 / 群友画像）计入预算：消耗全局+群级计数，不通知。

        与 check() 的差别：
        - 不检查用户限速（后台任务无触发对象）
        - 额度已超限时**不拦**——调用方应先用 peek/自有闸门判断是否跳过；
          本方法只负责「这次调用确实花了」的记账
        - 不发「额度用尽」群提示（凌晨任务禁止打扰；拒绝由调用方静默跳过）
        调用方约定：先闸门（耗尽则跳过、保留缓冲下轮再试）→ 本方法记账 → 发请求。
        """
        today = datetime.now().strftime("%Y-%m-%d")
        if self.global_state.ai_budget_date != today:
            self.global_state.ai_budget_date = today
            self.global_state.ai_budget_count = 0
            self.global_state.group_ai_budget_count.clear()
            self.global_state.budget_notified_groups.clear()
        self.global_state.ai_budget_count += 1
        gcount = self.global_state.group_ai_budget_count.get(group_id, 0)
        self.global_state.group_ai_budget_count[group_id] = gcount + 1

    def peek(self, group_id: int, user_id: int, user_interval: bool = True) -> Tuple[bool, str]:
        """只读预检：与 check 同一套拒绝条件，但**不消耗预算、不更新任何状态**。

        供上层在构建上下文/表情包之前短路；真正的扣减仍只发生在 check()（唯一扣减点）。
        跨天时按「已归零的新一天」计算 —— check() 会在真正调用时完成跨天重置。
        拒绝原因与 check 逐条对应：'' / 'user' / 'global' / 'group'。
        """
        today = datetime.now().strftime("%Y-%m-%d")
        same_day = self.global_state.ai_budget_date == today
        if user_interval and self.config.USER_AI_CALL_MIN_INTERVAL > 0:
            last = self.global_state.user_ai_last_call.get(user_id, 0.0)
            if time.time() - last < self.config.USER_AI_CALL_MIN_INTERVAL:
                return False, "user"
        budget_count = self.global_state.ai_budget_count if same_day else 0
        if self.config.DAILY_AI_CALL_BUDGET > 0 and budget_count + 1 > self.config.DAILY_AI_CALL_BUDGET:
            return False, "global"
        gcount = (self.global_state.group_ai_budget_count.get(group_id, 0) if same_day else 0) + 1
        if self.config.GROUP_DAILY_AI_CALL_BUDGET > 0 and gcount > self.config.GROUP_DAILY_AI_CALL_BUDGET:
            return False, "group"
        return True, ""

    async def notify_exhausted(self, group_id: int) -> None:
        """额度用尽提示：每天每群最多发一次，避免刷屏。"""
        today = datetime.now().strftime("%Y-%m-%d")
        if self.global_state.budget_notified_groups.get(group_id) == today:
            return
        self.global_state.budget_notified_groups[group_id] = today
        cap = self.config.GROUP_DAILY_AI_CALL_BUDGET or self.config.DAILY_AI_CALL_BUDGET or 0
        used = self.global_state.ai_budget_count
        try:
            await self.sender.send_group_message(
                group_id, f"今日AI额度已用尽（已用{used}次/上限{cap}次），明天再来找花璃玩吧～"
            )
        except Exception as e:
            logger.error(f"额度提示发送失败: {e}")
