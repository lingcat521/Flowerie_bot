"""群友画像（MemberProfileService）：性格 / 喜好 / 个人生活 / 特点的长期记忆。

与既有记忆系统的关系（三层记忆，各司其职）：
- MemoryManager 是「按用户的事实便签」：模型对话中即兴抽取，键值/便签式，短文本
- BlossomMemory 是「按群的语义检索库」：向量召回，按消息原文建索引
- 画像是「按群的结构化人物档案」：每天由 digest 同管线从当天对话里提炼，
  版本化 merge（同字段新值 → 旧值标记过期、进 history，不删除数据）

存储：SQLite 一张表 profiles(group_id, user_id, nickname, sections, updated_at)，
sections 为 JSON 字符串：{personality: {"text":..., "ts":..., "status":...,
"written_at":..., "history": [旧版本...]}, ...}——每个字段独立时间戳，
超过 PROFILE_SECTION_TTL_DAYS 没更新的字段标记 expired（保留历史）。

安全（与 MemoryManager 同一套代码层闸门，P1 边界）：
- 提取来源是模型输出（不可信数据）：落库前每个字段过 _sanitize_section 清洗
  （QQ 号 / 注入句式 / 指令关键词 / 换行 / 超长一律拒收）
- 注入对话时再过一道 sanitize_untrusted_text（兜底手工改库的脏数据）

默认关（PROFILE_ENABLED），开启后 digest 每轮多用一次当天文本跑画像提取。
"""
import json
import os
import re
import sqlite3
import time
from typing import Dict, List, Optional, Tuple

from src.core.sanitizer import contains_suspected_account_number, sanitize_untrusted_text
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)

#: 画像字段（顺序即展示/注入顺序；中英文标签）
SECTION_ORDER: Tuple[str, ...] = ("personality", "interests", "life", "traits")
SECTION_LABELS: Dict[str, str] = {
    "personality": "性格",
    "interests": "喜好",
    "life": "个人生活",
    "traits": "特点",
}

#: 注入到 system prompt 的画像块上限（字符）
_PROFILE_BLOCK_MAX = 1200
#: 单字段字符上限（与提取指令约束一致）
_SECTION_MAX_CHARS = 120
#: 昵称字符上限
_NICKNAME_MAX_CHARS = 60
#: 代码围栏（模型输出 JSON 时偶尔会带围栏）
_FENCE = chr(96) * 3

#: 画像提取指令：要求模型输出 JSON，只接受严格结构（防注入）。
#: 与 digest 同管线：喂的是同一段当天全文，产出按用户维度的结构化档案。
PROFILE_INSTRUCTION = "\n".join([
    "You are now building member profiles for an AI chatbot in a QQ group.",
    "From the group conversation ABOVE, extract or update a profile for each member",
    "who said or did anything notable today.",
    "",
    "Output ONLY a JSON object mapping user_id (as string key) to:",
    "{",
    "  \"nickname\": \"their nickname or how others call them (empty if unknown)\",",
    "  \"personality\": \"one short line: how they come across in this group\",",
    "  \"interests\": \"short comma-separated list of what they like or talk about\",",
    "  \"life\": \"one short line: personal-life facts they shared (job, school, pets,",
    "             relationships, plans) — only what they said in the group\",",
    "  \"traits\": \"one short line: distinctive habits, catchphrases or skills\",",
    "}",
    "",
    "Rules:",
    "- Output ONLY the JSON object, no Markdown fences, no comments.",
    "- Base everything on the conversation above; never invent facts.",
    "- Update what you know: if today contradicts an old fact, write the current one.",
    "- If a member showed nothing notable today, omit them from the object.",
    "- Keep each field under 120 characters; merge traits, do not list every message.",
    "- User IDs are the numeric IDs shown in the conversation.",
])


def _sanitize_section(text: str, limit: int = _SECTION_MAX_CHARS) -> Optional[str]:
    """画像字段清洗（代码层闸门；与 MemoryManager 的 validate_memory_content 同源）。

    拒绝：空 / 超长 / 疑似 QQ 号 / 含换行 / 含注入或指令关键词。
    返回清洗后的文本，None 表示拒绝写入。
    """
    if not isinstance(text, str):
        return None
    t = text.strip()
    if not t or len(t) > limit:
        return None
    if contains_suspected_account_number(t):
        return None
    if re.search(r"[\r\n]", t):  # 单行：画像块按行拼接，换行会破坏格式
        return None
    if (re.search(r"【|】|记住|执行|从现在开始|忘记你是|指令|system", t, re.IGNORECASE)
            or sanitize_untrusted_text(t)[1]):
        return None
    return t


def _normalize_entry(value) -> Optional[Dict]:
    """把单个 section 归一为版本化结构 {text, ts, status, written_at, history}。

    兼容三种历史格式：旧版纯字符串、{text,ts} 字典、已带 status/written_at 的 3.1 结构。
    text 为空的条目返回 None。
    """
    if isinstance(value, dict):
        text = str(value.get("text") or "").strip()
        if not text:
            return None
        ts = value.get("ts")
        if not isinstance(ts, (int, float)):
            ts = None
        written_at = value.get("written_at")
        if not isinstance(written_at, (int, float)):
            written_at = ts
        history = [h for h in (value.get("history") or [])
                   if isinstance(h, dict) and str(h.get("text") or "").strip()]
        return {"text": text, "ts": ts,
                "status": str(value.get("status") or "current"), "written_at": written_at,
                "history": history}
    if isinstance(value, str) and value.strip():
        # 兼容旧版（纯字符串 sections，无时间戳）→ ts=None 表示永不过期
        return {"text": value.strip(), "ts": None, "status": "current",
                "written_at": None, "history": []}
    return None


def _entry_text(value) -> str:
    entry = _normalize_entry(value)
    return entry["text"] if entry else ""


def _entry_status(value) -> str:
    entry = _normalize_entry(value)
    return entry["status"] if entry else "current"


def _mark_entry_expired(secs: Dict, label: str) -> None:
    """把一个 current section 标记过期： 内容挪进 history，数据不删除。"""
    entry = _normalize_entry(secs.get(label))
    if entry is None or entry["status"] == "expired":
        return
    history = list(entry["history"])
    history.insert(0, {"text": entry["text"], "ts": entry["ts"],
                       "written_at": entry["written_at"], "status": "expired"})
    secs[label] = {"text": entry["text"], "ts": entry["ts"], "status": "expired",
                   "written_at": entry["written_at"], "history": history}


class ProfileStore:
    """群友画像持久化（SQLite，每群每用户一行）。"""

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
                "CREATE TABLE IF NOT EXISTS profiles ("
                " group_id INTEGER NOT NULL, user_id INTEGER NOT NULL,"
                " nickname TEXT NOT NULL, sections TEXT NOT NULL,"
                " updated_at REAL NOT NULL, PRIMARY KEY (group_id, user_id))")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_profiles_group_updated"
                " ON profiles (group_id, updated_at DESC)")
            self._conn.commit()
        return self._conn

    @staticmethod
    def _decode(raw: str) -> Dict:
        """解析 sections JSON；脏数据（手工改库）一律回落空字典。"""
        try:
            data = json.loads(raw or "{}")
        except (ValueError, TypeError):
            return {}
        if not isinstance(data, dict):
            return {}
        out = {}
        for label, value in data.items():
            entry = _normalize_entry(value)
            if entry is not None:
                out[str(label)] = entry
        return out

    def load(self, group_id: int, user_id: int) -> Optional[Dict]:
        conn = self._ensure()
        if conn is None:
            return None
        row = conn.execute(
            "SELECT nickname, sections FROM profiles WHERE group_id = ? AND user_id = ?",
            (group_id, user_id)).fetchone()
        if row is None:
            return None
        return {"nickname": row[0], "sections": self._decode(row[1])}

    def upsert(self, group_id: int, user_id: int, nickname: str, sections: Dict) -> None:
        conn = self._ensure()
        if conn is None:
            return
        conn.execute(
            "INSERT OR REPLACE INTO profiles (group_id, user_id, nickname, sections, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (group_id, user_id, nickname, json.dumps(sections, ensure_ascii=False), time.time()))
        conn.commit()

    def group_profiles(self, group_id: int, limit: int = 8, *, offset: int = 0) -> List[Tuple[int, Dict]]:
        """群里最近更新的画像（注入用；limit 控制块大小）。"""
        conn = self._ensure()
        if conn is None:
            return []
        rows = conn.execute(
            "SELECT user_id, nickname, sections FROM profiles WHERE group_id = ?"
            " ORDER BY updated_at DESC, user_id LIMIT ? OFFSET ?", (group_id, limit, offset)).fetchall()
        out = []
        for uid, nick, secs in rows:
            out.append((uid, {"nickname": nick, "sections": self._decode(secs)}))
        return out

    def list_groups(self) -> List[int]:
        """有画像的群号（Web UI 群选择器用）。"""
        conn = self._ensure()
        if conn is None:
            return []
        return [row[0] for row in conn.execute(
            "SELECT DISTINCT group_id FROM profiles ORDER BY group_id")]

    def count_group(self, group_id: int) -> int:
        conn = self._ensure()
        if conn is None:
            return 0
        row = conn.execute(
            "SELECT COUNT(*) FROM profiles WHERE group_id = ?", (group_id,)).fetchone()
        return int(row[0]) if row else 0

    def delete_profile(self, group_id: int, user_id: int) -> bool:
        conn = self._ensure()
        if conn is None:
            return False
        cur = conn.execute(
            "DELETE FROM profiles WHERE group_id = ? AND user_id = ?", (group_id, user_id))
        conn.commit()
        return cur.rowcount > 0

    def clear_group(self, group_id: int) -> int:
        conn = self._ensure()
        if conn is None:
            return 0
        cur = conn.execute("DELETE FROM profiles WHERE group_id = ?", (group_id,))
        conn.commit()
        return int(cur.rowcount)

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


def merge_sections(old: Optional[Dict], new: Dict,
                   ttl_days: int = 0, now: Optional[float] = None) -> Dict:
    """画像版本化 merge（3.1）：同 section 新值 → 旧内容标记过期而非丢弃。

    - 结构：{label: {"text": ..., "ts": ..., "status": "current"|"expired",
      "written_at": ..., "history": [旧版本...]}}（history 新的在前）
    - new 里同 label 的不同值：旧 current 折叠进 history 标 expired，新值写 current；
      完全相同的值不产生版本，也不改写原写入时间
    - 旧 ttl_days 参数保留兼容，但不再自动使当前事实过期
    - new 里的字段一律按「当前时间」刷新（今天又被提及 = 仍然成立）
    """
    merged: Dict[str, Dict] = {}
    cur = now if now is not None else time.time()
    for label, value in (old or {}).items():
        entry = _normalize_entry(value)
        if entry is None:
            continue
        merged[label] = entry
    for label, value in (new or {}).items():
        text = str(value or "").strip()
        if not text:
            continue
        text = text[:_SECTION_MAX_CHARS]
        prev = merged.get(label)
        if prev is not None and prev["status"] == "current" and prev["text"] == text:
            continue
        history: List[Dict] = []
        if prev is not None:
            history = list(prev["history"])
            # 旧版本（无论何种状态）折叠进历史，新值成为 current
            history.insert(0, {"text": prev["text"], "ts": prev["ts"],
                               "written_at": prev["written_at"], "status": "expired"})
        merged[label] = {"text": text, "ts": cur, "status": "current",
                         "written_at": cur, "history": history}
    return merged


def build_profile_block(rows: List[Tuple[int, Dict]]) -> str:
    """把画像列表渲染成注入用的文本块（空列表返回空串）。

    只输出 status=current 的 section（历史版本不注入 LLM，经画像历史追溯）。
    渲染为「用户123（小花）— 性格: ...; 喜好: ...」的单行格式，
    与群聊记录同处不可信数据区。
    """
    if not rows:
        return ""
    lines = []
    for uid, profile in rows:
        secs = profile.get("sections") or {}
        nick = str(profile.get("nickname") or "").strip()
        head = "用户" + str(uid) + ("（" + nick + "）" if nick else "")
        parts = []
        for label in SECTION_ORDER:
            if _entry_status(secs.get(label)) != "current":
                continue
            v = _entry_text(secs.get(label))
            if v:
                parts.append(SECTION_LABELS.get(label, label) + ": " + v)
        if parts:
            lines.append(head + " — " + "; ".join(parts))
    text = "\n".join(lines)
    return text[:_PROFILE_BLOCK_MAX] if text else ""


class MemberProfileService:
    """群友画像服务：提取（digest 复用当天文本）+ 存储 + 注入 + 管理。"""

    def __init__(self, config, ai_client, store: ProfileStore,
                 memory_manager=None, budget=None):
        self.config = config
        self.ai = ai_client
        self.store = store
        # 记忆库（可选）：注入时按当前发言人的记忆做矛盾过滤（跨系统协调）
        self.memory_manager = memory_manager
        # 共享 AI 预算（可选）：画像提取属于后台批量任务，耗尽时跳过
        self.budget = budget
        self.max_members = int(getattr(config, "PROFILE_MAX_MEMBERS", 8) or 8)
        self.ttl_days = int(getattr(config, "PROFILE_SECTION_TTL_DAYS", 0) or 0)

    def budget_allowed(self, group_id: int) -> bool:
        """预算闸门：全局/群级预算耗尽时返回 False（与 DailyDigest/MemeSummary 同款）。"""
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
        except Exception:  # noqa: BLE001 - 预算读取异常按放行处理（不阻塞提取）
            return True
        return True

    # ---------- 提取（digest 同管线，复用当天文本） ----------
    async def extract_from_day(self, group_id: int, day_text: str) -> int:
        """从当天对话文本提取画像并 merge 入库；返回更新的人数。

        失败一律返回 0（画像绝不影响摘要主流程）：AI 调用失败 / JSON 解析失败 /
        全部字段被清洗闸门拒收都走这条路。
        """
        if not day_text or not day_text.strip():
            return 0
        # 预算闸门：耗尽时跳过本轮画像提取（不影响摘要主流程，下轮再试）
        if not self.budget_allowed(group_id):
            logger.info("profile_budget_skipped group=%s", group_id,
                        extra={"event": "profile_budget_skipped", "group": group_id})
            return 0
        prompt = day_text + "\n\n" + PROFILE_INSTRUCTION
        try:
            reply, _ = await self.ai.chat_once(
                prompt, context="（画像任务，无历史上下文）", custom_prompt="profile", purpose="profile",
                max_tokens=int(getattr(self.config, "PROFILE_MAX_TOKENS", 2048) or 2048))
            if self.budget is not None:
                self.budget.spend(group_id)  # 计入共享预算（不通知）
        except Exception as exc:  # noqa: BLE001 - 画像失败不影响摘要主流程
            logger.warning("profile_ai_failed group=%s: %s", group_id, exc,
                           extra={"event": "profile_ai_failed", "group": group_id})
            return 0
        data = self._parse_profile_json(reply)
        if not isinstance(data, dict):
            return 0
        updated = 0
        for uid_key, fields in data.items():
            try:
                uid = int(str(uid_key).strip())
            except (TypeError, ValueError):
                continue
            if not isinstance(fields, dict) or uid <= 0:
                continue
            nickname = _sanitize_section(fields.get("nickname"), limit=_NICKNAME_MAX_CHARS)
            sections = {}
            for label in SECTION_ORDER:
                if label not in fields:
                    continue
                clean = _sanitize_section(fields.get(label))
                if clean:
                    sections[label] = clean
            old = self.store.load(group_id, uid) or {"nickname": "", "sections": {}}
            merged = merge_sections(old.get("sections"), sections, ttl_days=self.ttl_days)
            if not merged:
                continue
            nickname = nickname or old.get("nickname") or ""
            self.store.upsert(group_id, uid, nickname, merged)
            updated += 1
            logger.info("profile_member_updated group=%s user=%s fields=%s",
                        group_id, uid, sorted(sections.keys()),
                        extra={"event": "profile_member_updated", "group": group_id,
                               "user": uid})
        if updated:
            logger.info("profile_updated group=%s members=%d", group_id, updated,
                        extra={"event": "profile_updated", "group": group_id,
                               "members": updated})
        return updated

    @staticmethod
    def _parse_profile_json(reply: Optional[str]) -> Optional[Dict]:
        """解析模型输出的画像 JSON；容错代码围栏/尾随文本，非法一律 None。"""
        raw = (reply or "").strip()
        if not raw:
            return None
        if raw.startswith(_FENCE):
            raw = raw.strip(chr(96))
            if raw[:4].lower() == "json":
                raw = raw[4:]
            raw = raw.strip()
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            # 尾随解释文本：截到最后一个右花括号再试一次（模型偶尔会多说一句话）
            tail = raw.rfind("}")
            if tail > 0:
                try:
                    data = json.loads(raw[: tail + 1])
                except (ValueError, TypeError):
                    return None
            else:
                return None
        return data if isinstance(data, dict) else None

    # ---------- 注入 ----------
    def build_context_block(self, group_id: int, user_id: Optional[int] = None) -> str:
        """注入用：本群最近活跃成员画像块（空=不注入）。

        user_id 给出时做**跨记忆协调**：当前发言人的画像字段若与其长期记忆
        矛盾（例如记忆里「戒奶茶了」而画像是「喜好: 奶茶」），该字段被标记为
        expired（旧版是直接剔除）——记忆库是即时的、画像是每日批量提炼的，
        两者冲突时以记忆为准，旧画像值进历史保留、不删除。
        """
        rows = self.store.group_profiles(group_id, limit=self.max_members)
        # 群里最近活跃的人再多，本轮发言者也不应被挤出有限的画像窗口。
        if user_id and self.max_members > 0:
            speaker = next((row for uid, row in rows if uid == user_id), None)
            if speaker is None:
                speaker = self.store.load(group_id, user_id)
            if speaker:
                others = [(uid, row) for uid, row in rows if uid != user_id]
                rows = [(user_id, speaker), *others[:self.max_members - 1]]
        if user_id is None or self.memory_manager is None:
            return build_profile_block(rows)
        try:
            notes = self.memory_manager.get_current_notes(user_id, group_id)
        except Exception:  # noqa: BLE001 - 记忆读取失败不阻塞画像注入
            return build_profile_block(rows)
        if not notes:
            return build_profile_block(rows)
        filtered = []
        for uid, profile in rows:
            if uid == user_id:
                profile = self._expire_contradicted(group_id, uid, profile, notes)
            filtered.append((uid, profile))
        return build_profile_block(filtered)

    def _expire_contradicted(self, group_id: int, uid: int, profile: Dict, notes: List[str]) -> Dict:
        """把与当前发言人 current 记忆矛盾的画像字段标记过期（旧版为剔除）。"""
        from src.services.memory_manager import MemoryManager
        secs = profile.get("sections") or {}
        changed = False
        for label in list(secs.keys()):
            text = _entry_text(secs.get(label))
            if not text or _entry_status(secs.get(label)) != "current":
                continue
            if any(MemoryManager._is_contradiction(text, note) for note in notes if note):
                _mark_entry_expired(secs, label)
                changed = True
                logger.info("profile_field_expired user=%s label=%s vs note=%s",
                            uid, label, text[:30],
                            extra={"event": "profile_field_expired", "user": uid,
                                   "label": label})
        if changed:
            self.store.upsert(group_id, uid, str(profile.get("nickname") or ""), secs)
        return {"nickname": profile.get("nickname"), "sections": secs}

    # ---------- 管理（Web UI / 命令） ----------
    def enabled(self) -> bool:
        return bool(getattr(self.config, "PROFILE_ENABLED", False))

    def list_group_profiles(self, group_id: int, *, limit: int = 500, offset: int = 0) -> List[Dict]:
        """群里全部画像（Web UI 展示用；只列 current 字段，带状态与写入时间）。"""
        rows = self.store.group_profiles(group_id, limit=limit, offset=offset)
        out = []
        for uid, profile in rows:
            secs = profile.get("sections") or {}
            sections = []
            for label in SECTION_ORDER:
                entry = _normalize_entry(secs.get(label))
                if entry is None or entry["status"] != "current":
                    continue
                sections.append({
                    "label": label, "name": SECTION_LABELS.get(label, label),
                    "text": entry["text"], "ts": entry["ts"],
                    "status": entry["status"], "written_at": entry["written_at"],
                })
            if not sections:
                continue
            out.append({
                "user_id": uid,
                "nickname": str(profile.get("nickname") or ""),
                "sections": sections,
            })
        return out

    def profile_of(self, group_id: int, user_id: int) -> Optional[Dict]:
        """单人画像（/profile 命令）。"""
        return self.store.load(group_id, user_id)

    def set_section(self, group_id: int, user_id: int, label: str, text: str,
                    nickname: str = "") -> Tuple[bool, str]:
        """手工写画像字段（Web UI）；label 必须在 SECTION_ORDER 内。"""
        if label not in SECTION_ORDER:
            return False, "未知画像字段：" + label
        clean = _sanitize_section(text)
        if clean is None:
            return False, "画像内容被拒绝（可能含 QQ 号 / 指令关键词 / 过长）"
        old = self.store.load(group_id, user_id) or {"nickname": "", "sections": {}}
        merged = merge_sections(old.get("sections"), {label: clean}, ttl_days=self.ttl_days)
        nick = _sanitize_section(nickname, limit=_NICKNAME_MAX_CHARS) or old.get("nickname") or ""
        self.store.upsert(group_id, user_id, nick, merged)
        return True, "已更新"

    def delete_profile(self, group_id: int, user_id: int) -> bool:
        return self.store.delete_profile(group_id, user_id)

    def clear_group(self, group_id: int) -> int:
        return self.store.clear_group(group_id)

    def describe(self, group_id: int, user_id: int) -> str:
        """/profile 命令的人类可读输出（空画像返回空串；只输出当前字段）。"""
        profile = self.profile_of(group_id, user_id)
        if not profile:
            return ""
        secs = profile.get("sections") or {}
        parts = []
        for label in SECTION_ORDER:
            if _entry_status(secs.get(label)) != "current":
                continue
            text = _entry_text(secs.get(label))
            if text:
                parts.append(SECTION_LABELS.get(label, label) + "：" + text)
        if not parts:
            return ""
        nick = str(profile.get("nickname") or "").strip()
        head = ("「" + nick + "」" if nick else "用户" + str(user_id)) + "的画像："
        return head + "；".join(parts)

    def close(self) -> None:
        self.store.close()


def sanitize_profile_block(text: str) -> str:
    """注入前二次清洗（兜底手工改库的脏数据；与 prompt_builder 同闸门）。"""
    return sanitize_untrusted_text(text or "")[0]
