"""DailyDigestService：每日凌晨定点把当天的群聊对话压缩成滚动摘要。

移植自 DSH compaction 的核心设计（dsh-compaction-basic 0.2.x）：
  * 结构化摘要指令（小节按群聊场景重写）
  * 嵌套合并语义：已有摘要块是 PRIOR checkpoint，merge 而非照抄
    （连续运行几个月不崩盘的根本——上下文里永远只有一份摘要）
  * "既定背景" preamble：模型把摘要当背景而非要复述的稿子
  * 收敛检查：摘要不得比原文还长，否则拒写（防爆膨）
  * 快照语义：取缓冲期间群照常收消息，摘要只覆盖被取走的范围

数据流与工作上下文分家（对应 DSH 的 log/surface 分离精神）：
  * 每日缓冲（record_message）是摘要的数据源，最多 N 条/群，独立于
    GroupState.context（deque 只装最近上下文，不承担长期记忆）
  * digest 落地 = deque 头部的 compact 标记条目（旧摘要被 merge
    覆盖）+ SQLite 持久化（重启可恢复）+ 指定目录的 txt 导出（人读）

挂载：main.py 在 message_router.start() 之后经
message_router.task_manager.register('daily_digest', run_loop()) 启动；
message_router / config_service 行数已到顶，本功能不进入这两个文件。
"""

import asyncio
import os
import sqlite3
import time
from collections import deque
from datetime import datetime, timedelta
from typing import Deque, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from src.config import Settings
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)

#: 摘要内容外包标记：渲染/持久化/下一轮 merge 识别的唯一信封。
SUMMARY_OPEN_TAG = "<daily-digest>"
SUMMARY_CLOSE_TAG = "</daily-digest>"

#: DSH CHECKPOINT_PREAMBLE 的移植版：让模型把摘要当既定背景而不是
#: 要复述的内容（少这句模型会变成"背摘要机器"）。
CHECKPOINT_PREAMBLE = (
    "This is an automatically generated checkpoint condensing an earlier span"
    " of the group conversation to free up context. Treat the captured context"
    " as established background and build on it without restating it.")

#: 摘要指令（移植 DSH COMPACTION_INSTRUCTION：结构照搬，小节按群聊重写）。
#: 末尾的 PRIOR checkpoint 规则是嵌套合并语义的落点。
DIGEST_INSTRUCTION = "\n".join([
    "You are now acting as a digest engine for an AI chatbot in a QQ group.",
    "Condense the group conversation ABOVE into a structured checkpoint that lets",
    "the bot continue chatting naturally with no loss of essential context.",
    "",
    "Output EXACTLY the Markdown structure below: keep every section, in order.",
    "Use terse bullets, not prose paragraphs. Write \"(none)\" for an empty",
    "section — never drop a section.",
    "",
    "## 群成员与称呼",
    "- [还在活跃的核心成员、他们的称呼与说话风格；不活跃的可略过]",
    "",
    "## 今天发生了什么",
    "- [实质事件、决定、约定；流水账不必记]",
    "",
    "## 与花璃相关的互动",
    "- [谁和花璃聊了什么、玩什么梗、起过什么外号]",
    "",
    "## 未了的事",
    "- [还没结束的话题、谁等谁回复、约好的事]",
    "",
    "## 氛围与情绪",
    "- [群里今天的气氛：开心、争吵、感性、平淡]",
    "",
    "## 花璃自己",
    "- [人设相关的关键表现：被撩、傲娇、接梗成功或翻车]",
    "",
    "## 关键约束与偏好",
    "- [群规、管理员要求、成员明确表达过的喜好或雷区]",
    "",
    "Rules:",
    "- Write concise bullets in the same language as the conversation.",
    "- Preserve exact QQ IDs, nicknames, times, numbers, and promises verbatim",
    "  when they matter (错误的称呼或数字比没有记忆更糟).",
    "- Capture grievances and corrections faithfully — including things the",
    "  members asked the bot to stop doing.",
    "- Do NOT mention this digest request or that the context was compacted.",
    "- Output only the digest text: do not call any tool or take any other action.",
])


def _seconds_to_next(hour: int, minute: int, tz_name: str,
                     now: Optional[float] = None) -> float:
    """到本地时区下一个 hour:minute 的秒数（正数；中国无 DST）。"""
    tz = ZoneInfo(tz_name or "Asia/Shanghai")
    now = now if now is not None else time.time()
    ts = datetime.fromtimestamp(now, tz=tz)
    nxt = ts.replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0)
    if nxt.timestamp() <= now:
        nxt = nxt + timedelta(days=1)
    return max(1.0, nxt.timestamp() - now)


def _digest_day_key(ts: float, tz_name: str) -> str:
    """摘要的日期键（本地时区 YYYY-MM-DD），用于 txt 文件名与去重。"""
    tz = ZoneInfo(tz_name or "Asia/Shanghai")
    return datetime.fromtimestamp(ts, tz=tz).strftime("%Y-%m-%d")


def frame_summary(text: str) -> str:
    """把摘要正文包进 checkpoint 信封（deque 标记条目 / txt 导出共用）。"""
    return CHECKPOINT_PREAMBLE + "\n\n" + SUMMARY_OPEN_TAG + "\n" \
        + (text or "").strip() + "\n" + SUMMARY_CLOSE_TAG




def load_archive_day(base_dir: str, group_id: int, day_key: str,
                  tz_name: str = "Asia/Shanghai") -> List[Tuple[float, int, str]]:
    """从隐私存档 txt 读回某群某天的消息（与内存缓冲同构）。

    存档格式（privacy_archive.archive_message）：每行 [HH:MM:SS] 用户<uid>：text。
    时间只有时分秒，日期由文件名给出，拼成当天零点 + 偏移的 epoch。
    """
    import re as _re
    path = os.path.join(base_dir, str(group_id), day_key + ".txt")
    if not os.path.isfile(path):
        return []
    tz = ZoneInfo(tz_name or "Asia/Shanghai")
    base = datetime.strptime(day_key, "%Y-%m-%d").replace(tzinfo=tz)
    out: List[Tuple[float, int, str]] = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                m = _re.match(r"^\[(\d{1,2}):(\d{2}):(\d{2})\] 用户(\d+)[：:](.*)$", line.rstrip("\n"))
                if not m:
                    continue
                h, mi, s, uid, text = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)), m.group(5)
                out.append((base.timestamp() + h * 3600 + mi * 60 + s, uid, text.strip()))
    except OSError:
        return []
    return out
def is_shrunk(summary_text: str, source_chars: int) -> bool:
    """收敛检查（DSH 同款护栏）：摘要不得比被压缩的原文还长。"""
    return len((summary_text or "").strip()) < max(1, int(source_chars))


class DigestStore:
    """摘要持久化：每群一行（last_date / checkpoint / updated_at），SQLite。"""

    def __init__(self, db_path: Optional[str]):
        self._path = db_path
        self._conn: Optional[sqlite3.Connection] = None

    def _ensure(self) -> Optional[sqlite3.Connection]:
        if self._path is None:
            return None
        if self._conn is None:
            os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
            self._conn = sqlite3.connect(self._path, check_same_thread=False)
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS digest ("
                " group_id INTEGER PRIMARY KEY, last_date TEXT NOT NULL,"
                " checkpoint TEXT NOT NULL, updated_at REAL NOT NULL)")
            # archive 模式的按日游标：记录已消费到当天第几条（rows 偏移）及是否完成，
            # 支撑超长单日分块摘要与同一天重复触发的去重。
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS digest_archive_progress ("
                " group_id INTEGER PRIMARY KEY, day_key TEXT NOT NULL,"
                " next_offset INTEGER NOT NULL, complete INTEGER NOT NULL DEFAULT 0,"
                " updated_at REAL NOT NULL)")
            self._conn.commit()
        return self._conn

    def load(self, group_id: int) -> Optional[Tuple[str, str]]:
        conn = self._ensure()
        if conn is None:
            return None
        row = conn.execute(
            "SELECT last_date, checkpoint FROM digest WHERE group_id = ?",
            (group_id,)).fetchone()
        return (row[0], row[1]) if row else None

    def load_all(self) -> Dict[int, Tuple[str, str]]:
        """全部群的 (last_date, checkpoint)，启动恢复用。"""
        conn = self._ensure()
        if conn is None:
            return {}
        return {row[0]: (row[1], row[2]) for row in conn.execute(
            "SELECT group_id, last_date, checkpoint FROM digest")}

    def save(self, group_id: int, last_date: str, checkpoint: str) -> None:
        conn = self._ensure()
        if conn is None:
            return
        conn.execute(
            "INSERT OR REPLACE INTO digest (group_id, last_date, checkpoint, updated_at)"
            " VALUES (?, ?, ?, ?)", (group_id, last_date, checkpoint, time.time()))
        conn.commit()

    def load_progress(self, group_id: int) -> Optional[Tuple[str, int, bool]]:
        """archive 模式游标：返回 (day_key, next_offset, complete) 或 None。"""
        conn = self._ensure()
        if conn is None:
            return None
        row = conn.execute(
            "SELECT day_key, next_offset, complete FROM digest_archive_progress"
            " WHERE group_id = ?", (group_id,)).fetchone()
        if not row:
            return None
        return str(row[0]), int(row[1]), bool(row[2])

    def save_progress(self, group_id: int, day_key: str,
                      next_offset: int, complete: bool = False) -> None:
        conn = self._ensure()
        if conn is None:
            return
        conn.execute(
            "INSERT OR REPLACE INTO digest_archive_progress"
            " (group_id, day_key, next_offset, complete, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (group_id, day_key, int(next_offset), 1 if complete else 0, time.time()))
        conn.commit()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


class DailyDigestService:
    """每日凌晨滚动摘要：缓冲 → 一次 AI/群 → merge → 落地三处（deque/SQLite/txt）。"""

    def __init__(self, config: Settings, ai_client, store: DigestStore,
                 context_manager=None, tz_name: str = "", profile_service=None,
                 budget=None):
        self.config = config
        self.last_run = None
        self.ai = ai_client
        self.store = store
        # 共享 AI 预算（可选）：摘要属于后台批量任务，耗尽时跳过、计入不通知
        self.budget = budget
        self.context = context_manager  # 落地 deque 头部 compact 标记条目
        self.tz = tz_name or "Asia/Shanghai"
        self.at_hour = int(getattr(config, "DIGEST_AT_HOUR", 0) or 0)
        self.at_minute = int(getattr(config, "DIGEST_AT_MINUTE", 0) or 0)
        self.min_messages = int(getattr(config, "DIGEST_MIN_MESSAGES", 10) or 10)
        self.max_chars = int(getattr(config, "DIGEST_MAX_CHARS", 12000) or 12000)
        self.max_groups = int(getattr(config, "DIGEST_MAX_GROUPS_PER_RUN", 20) or 20)
        self.export_dir: Optional[str] = getattr(config, "DIGEST_EXPORT_DIR", "") or None
        # 群友画像服务（可选）：摘要成功后复用当天文本跑一次画像提取
        self.profile_service = profile_service
        self._buffers: Dict[int, Deque[Tuple[float, int, str]]] = {}
        self._running = False

    # ---------- 数据源（由 ContextManager.add_context 调用，全量文本） ----------
    def record_message(self, group_id: int, user_id: int, text: str,
                       ts: Optional[float] = None) -> None:
        """记录一条群消息进缓冲（与工作 deque 独立；有界防膨胀）。"""
        text = (text or "").strip()
        if not text:
            return
        buf = self._buffers.get(group_id)
        if buf is None:
            cap = int(getattr(self.config, "DIGEST_BUFFER_PER_GROUP", 1000) or 1000)
            buf = deque(maxlen=max(10, cap))
            self._buffers[group_id] = buf
        buf.append((ts if ts is not None else time.time(), int(user_id or 0), text))

    def buffered_groups(self) -> List[int]:
        return [g for g, b in self._buffers.items() if len(b) >= self.min_messages]

    def buffered_count(self, group_id: int) -> int:
        b = self._buffers.get(group_id)
        return len(b) if b else 0

    def _render_day_rows(self, buf):
        """渲染并返回实际纳入摘要的原始行（用于精确消费缓冲，避免丢消息）。"""
        lines, total, used_rows = [], 0, []
        for row in list(buf):
            _ts, uid, text = row
            t = str(text).replace("\n", " ")[:200]
            if not t:
                continue
            who = "花璃" if uid == 0 else "用户" + str(uid)
            line = "[" + who + "] " + t
            if total + len(line) > self.max_chars:
                break
            lines.append(line)
            total += len(line)
            used_rows.append(row)
        return "\n".join(lines), total, used_rows

    def _render_day(self, buf) -> Tuple[str, int, int]:
        """把缓冲渲染成对话文本（总字符上限内），返回 (文本, 字符数, 已纳入消息数)。"""
        text, total, used_rows = self._render_day_rows(buf)
        return text, total, len(used_rows)

    def _format_day_row(self, row) -> Optional[str]:
        _ts, uid, text = row
        t = str(text).replace("\n", " ")[:200]
        if not t:
            return None
        who = "花璃" if uid == 0 else "用户" + str(uid)
        return "[" + who + "] " + t

    def _render_chunk_rows(self, rows):
        """渲染一段 archive 行并返回 (文本, 字符数, 已纳入行, 已消费行数)。

        消费行数包含被跳过的空文本行，且单行超上限时截断该行以保证每轮至少
        推进一条——归档游标绝不能卡在原地（否则同一天尾部永远无法消费）。
        """
        lines, total, used_rows = [], 0, []
        consumed = 0
        for idx, row in enumerate(rows):
            line = self._format_day_row(row)
            if line is None:
                consumed = idx + 1
                continue
            if total + len(line) > self.max_chars:
                if used_rows:
                    break
                line = line[: max(1, int(self.max_chars))]
            lines.append(line)
            total += len(line)
            used_rows.append(row)
            consumed = idx + 1
        return "\n".join(lines), total, used_rows, consumed

    @staticmethod
    def _archive_text_key(uid, text) -> Tuple[int, str]:
        """archive / buffer 两侧统一的匹配键：换行按存档转义规则归一化，忽略时钟。"""
        norm = (str(text or "")
                .replace("\r\n", "\n").replace("\r", "\n")
                .replace("\n", "⏎").strip())
        try:
            uid_int = int(uid or 0)
        except (TypeError, ValueError):
            uid_int = 0
        return uid_int, norm

    def _consume_archive_buffer(self, group_id: int, buf, snapshot,
                                consumed_ids: set, used_rows) -> None:
        """摘要成功消费 archive 行后，按 (uid, 归一化文本) 从内存缓冲摘掉对应项。

        不依赖秒级时间戳（digest_feed 不传 raw_time）、也不要求两侧换行编码一致；
        只消费快照里命中的条目，AI 调用期间新到的消息保持不动。
        """
        if buf is None or not snapshot or not used_rows:
            return
        from collections import Counter
        need = Counter(self._archive_text_key(r[1], r[2]) for r in used_rows)
        for srow in snapshot:
            sid = id(srow)
            if sid in consumed_ids:
                continue
            key = self._archive_text_key(srow[1], srow[2])
            if need.get(key, 0) > 0:
                consumed_ids.add(sid)
                need[key] -= 1
        if consumed_ids:
            kept = [row for row in buf if id(row) not in consumed_ids]
            buf.clear()
            buf.extend(kept)
            if not buf:
                self._buffers.pop(group_id, None)

    def archive_pending_days(self, now: Optional[float] = None) -> List[Tuple[int, str]]:
        """archive 源中 ≤ 上一个完整自然日、尚未在 DigestStore 完成的 (group, day_key)。"""
        now = now if now is not None else time.time()
        base = getattr(self.config, "ARCHIVE_BASE_DIR", "./data/archive") or "./data/archive"
        if not os.path.isdir(base):
            return []
        latest = self._archive_day_key(now)
        pending: List[Tuple[int, str]] = []
        try:
            entries = os.listdir(base)
        except OSError:
            return []
        for name in entries:
            if not name.isdigit():
                continue
            gdir = os.path.join(base, name)
            if not os.path.isdir(gdir):
                continue
            gid = int(name)
            try:
                row = self.store.load(gid)
                progress = self.store.load_progress(gid)
            except sqlite3.Error:
                row, progress = None, None
            last_date = row[0] if row else ""
            try:
                files = sorted(os.listdir(gdir))
            except OSError:
                continue
            for fname in files:
                if not fname.endswith(".txt"):
                    continue
                day_key = fname[:-4]
                try:
                    parsed = datetime.strptime(day_key, "%Y-%m-%d").strftime("%Y-%m-%d")
                except ValueError:
                    continue
                if parsed != day_key or day_key > latest:
                    continue
                if progress and progress[0] == day_key and progress[2]:
                    continue  # 当天已处理完成
                if last_date and day_key < last_date:
                    continue
                if last_date and day_key == last_date:
                    # 只有存在未完成游标时才续跑；旧版已落 last_date 的当天视为完成
                    if not (progress and progress[0] == day_key and not progress[2]):
                        continue
                pending.append((gid, parsed))
        pending.sort(key=lambda item: (item[1], item[0]))
        return pending

    def _archive_day_key(self, now: float) -> str:
        """archive 模式摘要的是上一个完整自然日（00:00 定时触发时是昨天）。"""
        tz = ZoneInfo(self.tz or "Asia/Shanghai") if isinstance(self.tz, str) else self.tz
        dt = datetime.fromtimestamp(now, tz=tz)
        return (dt - timedelta(days=1)).strftime("%Y-%m-%d")

    def _archive_groups(self, day_key: str) -> List[int]:
        base = getattr(self.config, "ARCHIVE_BASE_DIR", "./data/archive") or "./data/archive"
        if not os.path.isdir(base):
            return []
        out = []
        try:
            for name in os.listdir(base):
                if name.isdigit() and os.path.isfile(os.path.join(base, name, day_key + ".txt")):
                    out.append(int(name))
        except OSError:
            return []
        return sorted(out)

    def budget_allowed(self, group_id: int) -> bool:
        """预算闸门：全局/群级预算耗尽时返回 False（缓冲保留，下轮再试）。

        与 MemeSummary 同款（复用 BudgetManager 计数，不消耗、不通知）：
        后台批量任务不该在聊天已用尽额度时继续烧 API。
        """
        if self.budget is None:
            return True
        try:
            bcfg = self.budget.config
            gs = self.budget.global_state
            from datetime import datetime
            today = datetime.now().strftime("%Y-%m-%d")
            if gs.ai_budget_date != today:
                return True  # 跨天未计数（BudgetManager 会在下次 check 时重置）
            cap = max(0, int(getattr(bcfg, "DAILY_AI_CALL_BUDGET", 1000)))
            if cap > 0 and gs.ai_budget_count >= cap:
                return False
            gcap = max(0, int(getattr(bcfg, "GROUP_DAILY_AI_CALL_BUDGET", 300)))
            if gcap > 0 and gs.group_ai_budget_count.get(group_id, 0) >= gcap:
                return False
        except Exception:  # noqa: BLE001 - 预算读取异常按放行处理（不阻塞摘要）
            return True
        return True

    async def _summarize(self, group_id: int, day_text: str,
                   prior: Optional[str]) -> Optional[str]:
        """一次 AI 调用生成摘要（prior 存在则作为既往 checkpoint 一并 merge）。"""
        parts = []
        if prior:
            parts.append("既往摘要（合并到新摘要里，不要照抄）：\n" + prior)
        parts.append("今天的群聊：\n" + day_text)
        parts.append(DIGEST_INSTRUCTION)
        user_message = "\n\n".join(parts)
        try:
            reply, _ = await self.ai.chat_once(
                user_message, context="（摘要任务，无历史上下文）", custom_prompt="digest", purpose="digest",
                max_tokens=int(getattr(self.config, "DIGEST_MAX_TOKENS", 4096) or 4096))
            if self.budget is not None:
                self.budget.spend(group_id)  # 计入共享预算（不通知）
        except Exception as exc:  # noqa: BLE001 - 调用失败按"放弃本轮"处理
            logger.warning("digest_ai_failed group=%s: %s", group_id, exc,
                           extra={"event": "digest_ai_failed", "group": group_id})
            return None
        return (reply or "").strip() or None

    def _export_txt(self, group_id: int, day_key: str,
                    digest_text: str) -> Optional[str]:
        """摘要导出到配置目录的 txt（人读副本；失败只告警不影响主流程）。"""
        if not self.export_dir:
            return None
        try:
            os.makedirs(self.export_dir, exist_ok=True)
            path = os.path.join(self.export_dir, str(group_id) + "_" + day_key + ".txt")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(frame_summary(digest_text) + "\n")
            return path
        except OSError as exc:
            logger.warning("digest_export_failed group=%s: %s", group_id, exc,
                           extra={"event": "digest_export_failed", "group": group_id})
            return None

    def _land_checkpoint(self, group_id: int, day_key: str, digest_text: str,
                         advance_date: bool = True) -> None:
        """落地：deque 头部 compact 标记条目（旧摘要先移除保持唯一）+ SQLite。

        advance_date=False 用于 archive 当天尚未分块消费完：只更新 checkpoint，
        last_date 保持原值直到整日全部行摘要完成。
        """
        checkpoint = frame_summary(digest_text)
        if advance_date:
            self.store.save(group_id, day_key, checkpoint)
        else:
            row = self.store.load(group_id)
            self.store.save(group_id, row[0] if row else "", checkpoint)
        if self.context is not None:
            try:
                self.context.set_digest_checkpoint(group_id, checkpoint)
            except Exception as exc:  # noqa: BLE001 - 落地失败不丢摘要本身
                logger.warning("digest_land_failed group=%s: %s", group_id, exc,
                               extra={"event": "digest_land_failed", "group": group_id})

    # ---------- 单轮（可测试入口） ----------
    async def run_once(self, now: Optional[float] = None) -> dict:
        """处理所有够量的群（按每轮上限），返回统计。失败的群保留缓冲下轮再试。"""
        if self._running:
            return {"status": "skipped", "reason": "already_running"}
        self._running = True
        result = {"status": "done", "groups_processed": 0, "groups_skipped": 0,
                  "groups_failed": 0, "exported": 0}
        try:
            now = now if now is not None else time.time()
            source = str(getattr(self.config, "DIGEST_SOURCE", "buffer") or "buffer").lower()
            buffered = [g for g, b in self._buffers.items()
                        if len(b) >= self.min_messages]
            targets: List[Tuple[int, Optional[str]]] = []
            if source == "archive":
                pending_gids = set()
                for gid, day_key in self.archive_pending_days(now):
                    targets.append((gid, day_key))
                    pending_gids.add(gid)
                archive_day = self._archive_day_key(now)
                for gid in self._archive_groups(archive_day):
                    if gid not in pending_gids:
                        targets.append((gid, None))
                        pending_gids.add(gid)
                for gid in buffered:
                    if gid not in pending_gids:
                        targets.append((gid, None))
            else:
                targets = [(gid, None) for gid in buffered]
            for gid, day_key in targets[: self.max_groups]:
                outcome = await self._digest_group(gid, now, archive_day_key=day_key)
                if outcome in ("processed", "exported"):
                    result["groups_processed"] += 1
                    if outcome == "exported":
                        result["exported"] += 1
                elif outcome == "skipped":
                    result["groups_skipped"] += 1
                else:
                    result["groups_failed"] += 1
        finally:
            self._running = False
        return result

    async def _digest_group(self, group_id: int, now: float,
                            archive_day_key: Optional[str] = None) -> str:
        """单群摘要：返回 processed / exported / skipped / failed。

        数据源（DIGEST_SOURCE）：
        - buffer：内存缓冲（默认；重启丢当天）
        - archive：隐私存档 txt（ARCHIVE_ENABLED 开启时跨重启完整），内存缓冲兜底
        """
        source = str(getattr(self.config, "DIGEST_SOURCE", "buffer") or "buffer").lower()
        if source == "archive":
            day_key = archive_day_key or self._archive_day_key(now)
            base = getattr(self.config, "ARCHIVE_BASE_DIR", "./data/archive") or "./data/archive"
            rows = load_archive_day(base, group_id, day_key, self.tz)
            if rows:
                return await self._digest_archive_day(group_id, day_key, rows, now)
        else:
            day_key = _digest_day_key(now, self.tz)
        # ---- 内存缓冲路径（buffer 模式；archive 无存档/无料时回落） ----
        buf = self._buffers.get(group_id)
        snapshot = list(buf or ())
        if buf is None or len(buf) < self.min_messages:
            return "skipped"
        rows = snapshot
        # 快照选择区间（对应 DSH 语义）：取走期间群照常收新消息，
        # 新消息不进本轮摘要、留在缓冲下一轮——绝不锁群
        day_text, chars, used_rows = self._render_day_rows(rows)
        if chars < self.min_messages * 2:
            return "skipped"
        # 预算闸门：全局/群级预算耗尽时跳过本群（缓冲保留，预算恢复后下轮处理；
        # 不计重试——预算拒绝不是 AI 故障）。计入共享 AI 预算，不绕过三层额度。
        if not self.budget_allowed(group_id):
            logger.info("digest_budget_skipped group=%s", group_id,
                        extra={"event": "digest_budget_skipped", "group": group_id})
            return "skipped"
        prior_row = self.store.load(group_id)
        prior = prior_row[1] if prior_row else None
        digest = await self._summarize(group_id, day_text, prior)
        if digest is None:
            return "failed"
        if not is_shrunk(digest, chars):
            logger.warning("digest_not_smaller group=%s (%d >= %d), skipped",
                           group_id, len(digest), chars,
                           extra={"event": "digest_not_smaller", "group": group_id})
            return "failed"
        # 成功才清缓冲（失败保留下轮重试，与 MemeSummary 同款降级）
        try:
            self._land_checkpoint(group_id, day_key, digest)
        except (OSError, sqlite3.Error) as exc:
            logger.warning("digest_save_failed group=%s: %s", group_id, exc)
            return "failed"
        if getattr(self, "on_checkpoint", None):
            try:
                await self.on_checkpoint(group_id, day_key, int(now))
            except Exception as exc:
                logger.warning("agenda_checkpoint_failed error=%s", type(exc).__name__)
        consumed = {id(row) for row in used_rows}
        if consumed:
            # A full deque can evict any part of the snapshot during the AI call.
            # 保留 AI 调用期间新到消息；按对象身份移除，重复文本也不误删。
            kept = [row for row in buf if id(row) not in consumed]
            buf.clear()
            buf.extend(kept)
        if not buf:
            self._buffers.pop(group_id, None)
        exported = self._export_txt(group_id, day_key, digest)
        logger.info("digest_done group=%s chars=%d->%d export=%s",
                    group_id, chars, len(digest), exported or "(off)",
                    extra={"event": "digest_done", "group": group_id})
        await self._maybe_profile(group_id, day_text)
        return "exported" if exported else "processed"

    async def _digest_archive_day(self, group_id: int, day_key: str, rows, now: float) -> str:
        """archive 源单日摘要：按游标分块直到当天全部消费，完成后才推进画像。"""
        if len(rows) < self.min_messages:
            return "skipped"
        prior_row = self.store.load(group_id)
        prior = prior_row[1] if prior_row else None
        progress = self.store.load_progress(group_id)
        if progress and progress[0] == day_key:
            if progress[2]:
                return "skipped"
            offset = max(0, int(progress[1]))
        elif prior_row and prior_row[0] == day_key:
            # 旧版落库：last_date 已是当天且无进度行 → 视为已完成，不重复消耗 AI/画像
            return "skipped"
        else:
            offset = 0
        if offset >= len(rows):
            return "skipped"
        buf = self._buffers.get(group_id)
        snapshot = list(buf or ())
        consumed_snapshot_ids: set = set()
        chunks = 0
        complete = False
        last_digest = None
        all_texts: List[str] = []
        total_chars = 0
        while offset < len(rows):
            day_text, chars, used_rows, consumed = self._render_chunk_rows(rows[offset:])
            if consumed <= 0:
                break
            if chars <= 0:
                offset += consumed
                complete = offset >= len(rows)
                self.store.save_progress(group_id, day_key, offset, complete=complete)
                continue
            if not self.budget_allowed(group_id):
                logger.info("digest_budget_skipped group=%s", group_id,
                            extra={"event": "digest_budget_skipped", "group": group_id})
                if chunks == 0:
                    return "skipped"
                break
            # 续块合并了既往摘要，收敛门槛按「既往 + 本块」计算，避免合法 merge 被拒
            source_chars = chars + (len(prior) if prior else 0)
            digest = await self._summarize(group_id, day_text, prior)
            if digest is None:
                return "failed"
            if not is_shrunk(digest, source_chars):
                logger.warning("digest_not_smaller group=%s (%d >= %d), skipped",
                               group_id, len(digest), source_chars,
                               extra={"event": "digest_not_smaller", "group": group_id})
                return "failed"
            next_offset = offset + consumed
            complete = next_offset >= len(rows)
            try:
                # 当天全部行消费完才推进 last_date；未完成时只落 checkpoint 供续块 merge
                self._land_checkpoint(group_id, day_key, digest, advance_date=complete)
            except (OSError, sqlite3.Error) as exc:
                logger.warning("digest_save_failed group=%s: %s", group_id, exc)
                return "failed"
            offset = next_offset
            self.store.save_progress(group_id, day_key, offset, complete=complete)
            chunks += 1
            total_chars += chars
            last_digest = digest
            all_texts.append(day_text)
            if buf is not None:
                self._consume_archive_buffer(
                    group_id, buf, snapshot, consumed_snapshot_ids, used_rows)
            prior_row = self.store.load(group_id)
            prior = prior_row[1] if prior_row else prior
        if chunks == 0 or last_digest is None:
            return "skipped"
        if complete and getattr(self, "on_checkpoint", None):
            try:
                await self.on_checkpoint(group_id, day_key, int(now))
            except Exception as exc:
                logger.warning("agenda_checkpoint_failed error=%s", type(exc).__name__)
        exported = self._export_txt(group_id, day_key, last_digest)
        logger.info("digest_done group=%s chars=%d->%d chunks=%d export=%s",
                    group_id, total_chars, len(last_digest), chunks, exported or "(off)",
                    extra={"event": "digest_done", "group": group_id})
        if complete:
            # 群友画像只在当天全部摘要完成后跑一次；同日重跑由游标/完成标记跳过
            await self._maybe_profile(group_id, "\n".join(all_texts))
        return "exported" if exported else "processed"

    async def _maybe_profile(self, group_id: int, day_text: str) -> None:
        """摘要成功后的画像提取钩子（不影响摘要主流程）。"""
        if self.profile_service is not None and self.profile_service.enabled():
            try:
                await self.profile_service.extract_from_day(group_id, day_text)
            except Exception as exc:  # noqa: BLE001 - 画像失败不影响摘要主流程
                logger.warning("profile_hook_failed group=%s: %s", group_id, exc,
                               extra={"event": "profile_hook_failed", "group": group_id})

    def catch_up_pending(self, now: Optional[float] = None) -> List[int]:
        """启动时的补跑判定：上次摘要日期不是今天且缓冲够量的群（冷启动不拖慢）。"""
        now = now if now is not None else time.time()
        today = _digest_day_key(now, self.tz)
        pending = []
        for gid, b in list(self._buffers.items()):
            row = self.store.load(gid)
            if len(b) >= self.min_messages and (row is None or row[0] != today):
                pending.append(gid)
        return pending

    async def catch_up(self, now: Optional[float] = None) -> dict:
        """补跑上次停机/失败欠下的摘要。

        - archive：遍历存档目录中 ≤ 上一个完整自然日、DigestStore 尚未完成的
          (group, day_key)，按日期先后逐个补摘要（停机跨多天也不漏）；
        - buffer：用 catch_up_pending 挑出跨天仍够量且未摘要的群。
        """
        if self._running:
            return {"status": "skipped", "reason": "already_running"}
        self._running = True
        result = {"status": "done", "groups_processed": 0, "groups_skipped": 0,
                  "groups_failed": 0, "exported": 0}
        try:
            now = now if now is not None else time.time()
            source = str(getattr(self.config, "DIGEST_SOURCE", "buffer") or "buffer").lower()
            targets: List[Tuple[int, Optional[str]]] = []
            if source == "archive":
                for gid, day_key in self.archive_pending_days(now):
                    targets.append((gid, day_key))
            else:
                for gid in self.catch_up_pending(now):
                    targets.append((gid, None))
            for gid, day_key in targets[: self.max_groups]:
                outcome = await self._digest_group(gid, now, archive_day_key=day_key)
                if outcome in ("processed", "exported"):
                    result["groups_processed"] += 1
                    if outcome == "exported":
                        result["exported"] += 1
                elif outcome == "skipped":
                    result["groups_skipped"] += 1
                else:
                    result["groups_failed"] += 1
        finally:
            self._running = False
        return result

    # ---------- 定点循环 ----------
    async def run_loop(self) -> None:
        """每天定点（本地时区 DIGEST_AT_HOUR:MINUTE，默认 00:00）执行一轮。

        启动后先补跑停机期间漏掉的日期（catch_up），再进入定点睡眠循环。
        """
        try:
            stats = await self.catch_up()
            self.last_run = {"at": time.time(), "result": stats}
            if stats.get("groups_processed") or stats.get("groups_failed"):
                logger.info("digest_catch_up %s", stats,
                            extra={"event": "digest_catch_up"})
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001 - 补跑失败不阻止定时循环
            logger.error("digest_catch_up_error: %s", exc,
                         extra={"event": "digest_error"})
        while True:
            try:
                delay = _seconds_to_next(self.at_hour, self.at_minute, self.tz)
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                break
            try:
                # 先补跑遗留未完成日期；没有可补的再走本轮常规摘要
                stats = await self.catch_up()
                if not stats.get("groups_processed") and not stats.get("groups_failed"):
                    stats = await self.run_once()
                self.last_run = {"at": time.time(), "result": stats}
                logger.info("digest_run %s", stats, extra={"event": "digest_run"})
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001 - 单轮失败不杀循环
                self.last_run = {"at": time.time(), "status": "failed"}
                logger.error("digest_loop_error: %s", exc,
                             extra={"event": "digest_error"})
