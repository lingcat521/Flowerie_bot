import asyncio
import random
import time
from itertools import islice
from typing import Dict, Optional

from src.config import Settings
from src.core.context_backup import ContextBackupStore
from src.core.conversation import participation_factor, similar_reply, terms
from src.core.sanitizer import sanitize_untrusted_text
from src.models import GlobalState, GroupState
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)


def _tail(items, count):
    """Return the last count items in their original order without copying the whole deque."""
    return list(reversed(list(islice(reversed(items), count))))


def build_context_text(config, msgs, digest_checkpoint=None) -> str:
    """共享的上下文文本构建 + MAX_AI_INPUT_CHARS 预算选择（ContextManager / AccountScope 同口径）。

    - 摘要 checkpoint 作为既定背景头部（清洗后）
    - 消息逐条清洗成 `[idx] 用户/机器人: 文本`
    - 超限时优先保留最近对话，并按关键词重合保留被刷走的旧句，同时为摘要头部留空间
    """
    lines = []
    head = ""
    if digest_checkpoint:
        cp_text, _ = sanitize_untrusted_text(str(digest_checkpoint))
        if cp_text.strip():
            head = "[近期群聊摘要（既定背景，不用复述）]\n" + cp_text + "\n\n"
    for idx, m in enumerate(msgs, 1):
        who = "机器人(花璃)" if m.get("is_bot", False) else f"用户{m.get('user_id', 0)}"
        msg_text, _ = sanitize_untrusted_text(str(m.get("message", "")))
        lines.append(f"[{idx}] {who}: {msg_text}")
    text = head + "\n".join(lines)
    limit = max(500, int(getattr(config, "MAX_AI_INPUT_CHARS", 8000)))
    if len(text) <= limit or not lines:
        return text
    query = terms(str(msgs[-1].get("message", ""))) if msgs else set()
    author = msgs[-1].get("user_id") if msgs else None
    prefix = head[:limit // 6].rstrip() if head else ""
    space = limit - len(prefix) - bool(prefix)
    selected = set()

    def include(index):
        nonlocal space
        cost = len(lines[index]) + bool(selected)
        if index not in selected and cost <= space:
            selected.add(index)
            space -= cost

    for i in range(len(lines) - 1, -1, -1):
        if space - len(lines[i]) <= limit // 3 and selected:
            break
        include(i)
    if query:
        scored = []
        for i, msg in enumerate(msgs):
            if i not in selected:
                overlap = len(query & terms(str(msg.get("message", ""))))
                if overlap:
                    scored.append((overlap, msg.get("user_id") == author, i))
        for _, _, i in sorted(scored, reverse=True):
            include(i)
    for i in range(len(lines) - 1, -1, -1):
        include(i)
    return "\n".join(([prefix] if prefix else []) + [lines[i] for i in sorted(selected)])


class ContextManager:
    """群的上下文管理：GroupState 生命周期、上下文读写、崩溃备份、接话概率、重复回复过滤。"""

    def __init__(self, config: Settings, groups: Dict[int, GroupState], global_state: GlobalState):
        self.config = config
        self.groups = groups
        self.global_state = global_state
        self._backup = ContextBackupStore(config)
        # 每日摘要的缓冲喂入钩子（main.py 注入；None=摘要功能未启用，零开销）
        self.digest_feed = None

    def get_group_state(self, group_id: int) -> GroupState:
        if group_id not in self.groups:
            self.groups[group_id] = GroupState(context_size=getattr(self.config, "CONTEXT_SIZE", 300))
        return self.groups[group_id]

    # ---------- 上下文 ----------
    def add_context(self, group_id: int, user_id: int, message: str, is_bot: bool = False,
                    digest_text: Optional[str] = None) -> None:
        """message 进工作 deque；digest_text 默认=message——
        摘要数据源（digest_feed）拿 digest_text，工作上下文仍存截断的 message。"""
        state = self.get_group_state(group_id)
        state.last_activity = time.time()
        state.context.append({
            "user_id": user_id,
            "message": message,
            "is_bot": is_bot,
            "time": state.last_activity
        })
        if self.digest_feed is not None:
            try:
                self.digest_feed(group_id, user_id, digest_text if digest_text is not None else message)
            except Exception as exc:  # noqa: BLE001 - 缓冲失败不影响主链路
                logger.warning("digest_feed_failed group=%s: %s", group_id, exc)

    def get_context_text(self, group_id: int, max_messages: int = 150) -> str:
        state = self.get_group_state(group_id)
        msgs = _tail(state.context, max_messages) if max_messages > 0 else []
        return build_context_text(self.config, msgs, getattr(state, "digest_checkpoint", None))



    # ---------- 每日摘要 checkpoint（deque 之外，独立属性；零扫描污染） ----------
    def set_digest_checkpoint(self, group_id: int, checkpoint: str) -> None:
        """覆盖式写入本群摘要（merge 语义：旧摘要被新摘要取代，永远只有一份）。"""
        self.get_group_state(group_id).digest_checkpoint = checkpoint

    def get_digest_checkpoint(self, group_id: int) -> Optional[str]:
        return getattr(self.get_group_state(group_id), "digest_checkpoint", None)

    def restore_digest_checkpoints(self, rows: Dict[int, str]) -> None:
        """启动时从 DigestStore 恢复各群摘要（跨重启连续性）。"""
        for gid, text in rows.items():
            self.get_group_state(gid).digest_checkpoint = text

    # ---------- 回复概率（主动发言概率全部配置化，默认值=原硬编码，行为零变化） ----------
    @staticmethod
    def _prob(value, default: float) -> float:
        """防御性取值：非法配置（NaN/Inf/越界）兜底为默认值，不抛异常（运行期不炸）。"""
        try:
            v = float(value)
        except (TypeError, ValueError):
            return default
        if v != v or v in (float("inf"), float("-inf")):  # NaN / Inf
            return default
        if not (0.0 <= v <= 1.0):
            return default
        return v

    def should_reply_by_context(self, group_id: int) -> bool:
        state = self.get_group_state(group_id)
        cfg = self.config
        recent_msgs = [m for m in _tail(state.context, 5)
                       if m.get("type") != "compact"]
        if not recent_msgs:
            prob = self._prob(
                getattr(cfg, "PROACTIVE_MESSAGE_EMPTY_CONTEXT_PROBABILITY", 0.02), 0.02)
            return random.random() < prob
        user_msgs = [m for m in recent_msgs if not m["is_bot"]]
        if not user_msgs:
            return False
        prob = self._prob(getattr(cfg, "PROACTIVE_MESSAGE_BASE_PROBABILITY", 0.03), 0.03)
        if len(user_msgs) >= 2:
            prob += self._prob(getattr(cfg, "PROACTIVE_MESSAGE_USER_BOOST", 0.01), 0.01)
        if len(set(m["user_id"] for m in user_msgs)) == 1:
            prob = self._prob(
                getattr(cfg, "PROACTIVE_MESSAGE_SINGLE_USER_PROBABILITY", 0.02), 0.02)
        last_msg = recent_msgs[-1]
        if last_msg and not last_msg.get("is_bot", False) and len(str(last_msg.get("message", ""))) < 2:
            prob = self._prob(
                getattr(cfg, "PROACTIVE_MESSAGE_SHORT_MESSAGE_PROBABILITY", 0.02), 0.02)
        prob *= participation_factor(recent_msgs)
        bot_count = sum(1 for m in recent_msgs[-3:] if m.get("is_bot", False))
        if bot_count >= 2:
            prob *= self._prob(getattr(cfg, "PROACTIVE_MESSAGE_BOT_MULTIPLIER", 0.3), 0.3)
        prob = max(
            self._prob(getattr(cfg, "PROACTIVE_MESSAGE_MIN_PROBABILITY", 0.01), 0.01),
            min(self._prob(getattr(cfg, "PROACTIVE_MESSAGE_MAX_PROBABILITY", 0.05), 0.05), prob),
        )
        roll = random.random()
        logger.debug(f"Context reply prob for group {group_id}: {prob:.2f}, roll={roll:.2f}")
        return roll < prob

    # ---------- 重复回复检测 ----------
    def is_duplicate_reply(self, group_id: int, reply: str) -> bool:
        state = self.get_group_state(group_id)
        return similar_reply(reply, state.recent_bot_replies)

    def add_recent_reply(self, group_id: int, reply: str) -> None:
        state = self.get_group_state(group_id)
        state.recent_bot_replies.append(reply)

    # ---------- 上下文崩溃持久化（SQLite，存储层见 context_backup.py） ----------
    def load_context_backup(self) -> None:
        """启动时从 SQLite 读取上次保存的上下文备份（每群最多恢复最近 50 条 + 最近 200 条已处理消息 id）。"""
        restored = 0
        restored_ids = 0
        try:
            rows, id_rows = self._backup.load()
            for group_id, user_id, message, is_bot, ts in rows:
                state = self.get_group_state(group_id)
                state.context.append({
                    "user_id": user_id,
                    "message": message,
                    "is_bot": bool(is_bot),
                    "time": ts or 0.0,
                })
                restored += 1
            for group_id, message_id in id_rows:
                self.get_group_state(group_id).processed_msg_ids.append(message_id)
                restored_ids += 1
            if restored or restored_ids:
                logger.info(f"上下文备份已恢复: {restored} 条消息, {restored_ids} 条已处理消息 id")
        except Exception as e:
            logger.error(f"加载上下文备份失败: {e}")

    def _backup_save_lock(self) -> asyncio.Lock:
        """备份保存锁（惰性创建：Python 3.9 的 asyncio.Lock 构造时会绑定事件循环）。

        历史实现是同步保存 —— 天然串行；改成线程池后用它保持同样的串行语义，
        避免两次全表重写交错（SQLite 事务虽然安全，但交错会让中间态不可预测）。
        """
        lock = getattr(self, "_backup_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._backup_lock = lock
        return lock

    async def save_context_backup(self) -> None:
        """把每群最近 50 条上下文 + 最近 200 条已处理消息 id 写入 SQLite（单事务全量重写）。

        已处理消息 id 一起持久化：崩溃重启后 NapCat 重投旧消息时不会重复回复。
        同步 SQLite 全表重写放线程池执行，事件循环不被阻塞（fix.txt ⑤ IO-1）。
        """
        try:
            snapshot = {gid: (_tail(st.context, 50), _tail(st.processed_msg_ids, 200))
                        for gid, st in self.groups.items()}
            lock = self._backup_save_lock()
            await lock.acquire()
            try:
                worker = asyncio.get_running_loop().run_in_executor(None, self._write_backup, snapshot)
            except BaseException:
                lock.release()
                raise
            # Cancelling a caller cannot stop a SQLite write in the executor.
            # Keep the slot until the real write ends, including during shutdown.
            worker.add_done_callback(lambda _: lock.release())
            await asyncio.shield(worker)
        except Exception as e:
            logger.error(f"保存上下文备份失败: {e}")

    def _write_backup(self, snapshot) -> None:
        try:
            if self._backup.save(snapshot):
                logger.debug(f"上下文备份已保存: {len(snapshot)} 个群")
        except Exception as e:
            logger.error(f"保存上下文备份失败: {e}")
