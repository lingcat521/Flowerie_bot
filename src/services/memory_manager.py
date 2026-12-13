"""记忆业务层（MemoryManager）：只负责业务规则，不感知存储细节。

业务职责（3.1 版本化改造）：
- 版本链写入：同 (user_id, group_id, attribute) 的新值把旧 current 标记 expired
- 完全相同的值跳过（唯一保留的跳过；不允许扩展成相似度跳过）
- 追加式事件日志：current 与 expired 都永久保留，历史按 created_at 可追溯
  （默认永久保留；仅显式启用时按日历周期执行保留策略）
- 安全闸门（validate_memory_content）与审计日志不变
- 旧版 memory.json 一次性迁移（写入走 repository 接口）
- 对外保持原有接口（get_user_memory / append_memory_text / ...）

存储职责：全部委托给 MemoryRepository（当前实现 SQLiteMemoryRepository）。
未来替换 PostgresRepository / RedisRepository 时无需修改本类。
"""
import asyncio
import json
import os
import re
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from typing import Any, Dict, List, Optional, Tuple
from unicodedata import normalize

from src.core.conversation import terms
from src.core.sanitizer import validate_memory_content
from src.repositories.base import MemoryNote, MemoryRepository
from src.repositories.sqlite_repository import SQLiteMemoryRepository
from src.services.memory_cleanup import CHECKPOINT, cleanup_notes
from src.utils.logging_setup import get_logger
from src.utils.metrics import registry

logger = get_logger(__name__)


# Metrics
_M_READ = registry.counter("memory_read_total", "记忆库读取次数")
_M_WRITE = registry.counter("memory_write_total", "记忆库写入次数")


def _resolve_db_path(path: str) -> str:
    """兼容旧配置：以 .json 结尾的路径自动映射到同目录 .db 文件。"""
    if path and str(path).lower().endswith(".json"):
        return str(path)[:-5] + ".db"
    return path


class MemoryManager:
    """按 (user_id, group_id) 隔离的记忆库（业务层，存储经 repository 注入）。"""

    def __init__(self, memory_path: str, ttl_days: int = 0, audit_log_path: Optional[str] = None,
                 model_memory_ttl_days: int = 30, repository: Optional[MemoryRepository] = None,
                 memory_enabled: bool | Callable[[], bool] = True, audit_max_mb: float = 0, cleanup_settings=None):
        # MEMORY_ENABLED 开关：关=不读/写长期记忆（短期 Context 不受影响）
        self._memory_enabled = memory_enabled
        self._cleanup_settings = cleanup_settings or (lambda: {})
        self.memory_path = memory_path
        self.db_path = _resolve_db_path(memory_path)
        # 3.1 口径：记忆永久保留。TTL 配置字段保留（签名兼容）但不再触发任何自动清理。
        self.ttl_days = max(0, int(ttl_days or 0))
        self.model_memory_ttl_days = max(0, int(model_memory_ttl_days or 0))
        self.audit_log_path = audit_log_path
        # 审计日志轮转上限（MB）：0（默认）= 不轮转，行为与历史版本一致
        try:
            self.audit_max_mb = max(0.0, float(audit_max_mb or 0))
        except (TypeError, ValueError):
            self.audit_max_mb = 0.0
        #: 轮转与追加互斥（记忆写入可能发生在 to_thread 里，不能只靠 GIL）
        self._audit_lock = threading.Lock()
        # 存储层注入：默认 SQLite；测试或未来替换可传其他实现
        self.repository: MemoryRepository = repository or SQLiteMemoryRepository(self.db_path)
        self._migrate_from_json()

    @property
    def enabled(self) -> bool:
        setting = self._memory_enabled
        return bool(setting() if callable(setting) else setting)

    def close(self) -> None:
        self.repository.close()

    @contextmanager
    def _note_transaction(self, user_id=None, group_id=None):
        transaction = getattr(self.repository, "note_transaction", None)
        if transaction is None:
            # Older injected repositories implement only the commit-based interface.
            yield
            self.repository.commit()
        else:
            with transaction(user_id, group_id):
                yield

    # ---------- 旧版 JSON 迁移（一次性） ----------
    def _migrate_from_json(self) -> None:
        """首次启动时把旧 memory.json 导入仓库（已有数据则跳过），迁移后原文件改名备份。"""
        legacy = self.memory_path
        if not legacy or not str(legacy).lower().endswith(".json"):
            return
        if not os.path.exists(legacy):
            return
        try:
            with open(legacy, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception as e:
            logger.error("记忆库迁移失败：读取旧 JSON 出错: %s", e)
            return
        if not isinstance(data, dict):
            logger.warning("旧记忆库 JSON 格式异常，跳过迁移")
            return
        inserted = 0
        with self._note_transaction():
            if self.repository.list_all_notes():
                logger.info("记忆库已有数据，跳过 JSON 迁移")
                return
            for note in self._legacy_notes(data):
                self.repository.insert_note(note)
                inserted += 1
        try:
            os.replace(legacy, legacy + ".migrated")
            logger.info("旧记忆库 JSON 已备份为: %s.migrated", legacy)
        except OSError as e:
            logger.warning("旧记忆库 JSON 备份改名失败（可手动删除）: %s", e)
        logger.info("记忆库已从 JSON 迁移: %d 条记忆 -> %s", inserted, self.db_path)

    @staticmethod
    def _legacy_notes(data):
        for key, mem in data.items():
            if "_" not in key:
                continue
            uid_s, gid_s = key.split("_", 1)
            try:
                uid, gid = int(uid_s), int(gid_s)
            except (ValueError, TypeError):
                continue
            notes = mem.get("notes", []) if isinstance(mem, dict) else []
            if not isinstance(notes, list):
                continue
            for note in notes:
                if isinstance(note, str):
                    text, created, conf, src = note, None, "model", {}
                elif isinstance(note, dict):
                    text = note.get("text", "")
                    created = note.get("created_at")
                    conf = note.get("confidence", "model")
                    src = note
                else:
                    continue
                if not isinstance(text, str) or not text.strip():
                    continue
                # 无可靠时间戳的旧数据 → 存 None（永不因 TTL 删除，不误删）
                if not isinstance(created, (int, float)):
                    created = None
                yield MemoryNote(
                    user_id=uid, group_id=gid, text=text.strip(),
                    source_user=src.get("source_user"),
                    source_group=src.get("source_group"),
                    source_message_id=src.get("source_message_id"),
                    created_at=created,
                    confidence=conf if isinstance(conf, str) else "model",
                )

    # ---------- 审计日志（P3） ----------
    def _audit(self, action: str, user_id: int, group_id: int, text: str) -> None:
        if not self.audit_log_path:
            return
        try:
            dirname = os.path.dirname(self.audit_log_path)
            if dirname and not os.path.exists(dirname):
                os.makedirs(dirname, exist_ok=True)
            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            line = f"[{ts}] {action} user={user_id} group={group_id} text={text!r}\n"
            with self._audit_lock:
                self._rotate_audit_if_needed()
                with open(self.audit_log_path, "a", encoding="utf-8") as f:
                    f.write(line)
        except Exception as e:
            logger.error("审计日志写入失败: %s", e)

    def _rotate_audit_if_needed(self) -> None:
        """按 AUDIT_LOG_MAX_MB 轮转审计日志；0（默认）= 完全关闭，保持历史行为。

        滚动 audit.log → .1 → .2（最多两份归档），用 os.replace 原子改名，因此不会
        丢正在写入的记录；超过两份时删除最旧的，磁盘占用有界。
        轮转失败只记 warning，绝不影响记忆写入主流程（调用方已包在 try 里）。
        """
        if self.audit_max_mb <= 0:
            return
        path = self.audit_log_path
        limit = self.audit_max_mb * 1024 * 1024
        try:
            if os.path.getsize(path) < limit:
                return
        except OSError:
            return                      # 文件还不存在（首次写入）→ 无需轮转
        try:
            oldest = path + ".2"
            if os.path.exists(oldest):
                os.remove(oldest)
            if os.path.exists(path + ".1"):
                os.replace(path + ".1", oldest)
            os.replace(path, path + ".1")
            logger.info("audit_log_rotated path=%s max_mb=%s", path, self.audit_max_mb)
        except OSError as e:
            logger.warning("audit_log_rotate_failed path=%s err=%s", path, e)

    # ---------- 查询 ----------
    def get_user_memory(self, user_id: int, group_id: int) -> Dict:
        """返回某用户在群的记忆结构 {"notes": [{text, source_user, ...}]}（兼容旧接口）。"""
        if not self.enabled:
            return {"notes": []}
        notes = [{
            "text": n.text,
            "source_user": n.source_user,
            "source_group": n.source_group,
            "source_message_id": n.source_message_id,
            "created_at": n.created_at,
            "confidence": n.confidence,
        } for n in self.repository.list_notes(user_id, group_id)]
        return {"notes": notes}

    def get_user_notes(self, user_id: int, group_id: int) -> List[str]:
        """返回某用户在群里的记忆文本列表（含历史版本；历史查询兼容接口）。"""
        if not self.enabled:
            return []
        notes = self.repository.list_notes(user_id, group_id)
        _M_READ.inc()
        return [n.text for n in notes if n.text]

    def get_current_notes(self, user_id: int, group_id: int) -> List[str]:
        """返回某用户在群的当前事实（current）记忆文本列表。

        画像矛盾过滤等只关心当前事实的入口用这个；历史版本经
        list_attribute_history 追溯。
        """
        if not self.enabled:
            return []
        notes = self.repository.list_current_notes(user_id, group_id)
        _M_READ.inc()
        return [n.text for n in notes if n.text]

    def list_attribute_history(self, user_id: int, group_id: int, attribute: str,
                               limit: Optional[int] = None) -> List[MemoryNote]:
        """历史版本查询入口（WebUI / 调试）：按写入时间 created_at 倒序，含 current 与 expired。"""
        if not self.enabled:
            return []
        return self.repository.list_attribute_history(user_id, group_id, attribute, limit=limit)

    def list_kv_history(self, user_id: int, group_id: int, key: str,
                        limit: Optional[int] = None) -> List[Tuple[str, float]]:
        """通用键值的历史值查询入口：按写入时间倒序 (value, written_at)。"""
        if not self.enabled:
            return []
        return self.repository.list_kv_history(user_id, group_id, key, limit=limit)

    def iter_user_groups(self) -> List[Tuple[int, int]]:
        """遍历所有 (user_id, group_id) 组合（供管理员 /memory_clear /memory_dump 使用）。"""
        return self.repository.iter_user_groups()

    async def remove_notes_containing(self, user_id: int, group_id: int, keyword: str) -> int:
        """删除包含关键词的记忆，返回删除条数（供 /forget 命令）。"""
        if not keyword:
            return 0

        def remove():
            with self._note_transaction(user_id, group_id):
                hits = self.repository.search_notes(user_id, group_id, keyword)
                for note in hits:
                    self.repository.delete_note(note.note_id)
                return hits

        hits = await asyncio.to_thread(remove)
        for note in hits:
            self._audit("FORGET", user_id, group_id, note.text)
        return len(hits)

    async def clear_user_memory(self, user_id: int, group_id: int) -> int:
        """清空该作用域的笔记、键值和历史；每个可见键计一次。"""
        def clear():
            with self._note_transaction(user_id, group_id):
                count = self.repository.delete_user_notes(user_id, group_id)
                delete_values = getattr(self.repository, "delete_scope_values", None)
                if delete_values is not None:
                    count += delete_values(user_id, group_id, CHECKPOINT)
                return count

        count = await asyncio.to_thread(clear)
        if count:
            self._audit("CLEAR", user_id, group_id, f"{count} 条")
        return count

    async def update_memory(self, user_id: int, group_id: int, key: str, value: Any) -> None:
        """通用键值写入（委托 repository.kv_set）。"""
        if str(key) == CHECKPOINT:
            raise ValueError("reserved memory metadata key")
        if not self.enabled:
            return
        self.repository.kv_set(user_id, group_id, str(key), str(value))
        await self.save()

    # ---------- 记忆矛盾检测（治 misinformation） ----------
    _PREF_LEAD = re.compile(r"^(?:本人|我|现在|以前|之前|最近|已经|比较|特别|真的)\s*")
    _PREF_VERB = r"喜欢|偏好|爱|玩|打|吃|喝|穿|戴|看|听|用|做"
    _PREF_NEGATION = re.compile(rf"^(?:(?:不再|不|没)\s*(?={_PREF_VERB})|讨厌|反感|厌恶|戒掉|戒(?!不掉)|卸载)")
    _PREF_ACTION = re.compile(rf"^(?:{_PREF_VERB})\s*")
    _PREF_QUIT = re.compile(r"^(?:已)?(?:退游|弃坑)了?[，,。\s]+")
    _SUBJECT_QUALIFIER = re.compile(r"不(?:加|含|放|带|要)|(?:无|少|低|多|微)(?:糖|盐|辣|冰|油|咖啡因)")

    @classmethod
    def _strip_preference_lead(cls, text: str) -> str:
        while prefix := cls._PREF_LEAD.match(text):
            text = text[prefix.end():]
        return text

    @classmethod
    def _preference_subject(cls, note: str) -> tuple[str, bool] | None:
        """提取单一偏好断言的对象，只将谓词前的否定或明确退出视作反向。"""
        text = normalize("NFKC", note).strip().rstrip(" 。.!?！")
        text = cls._strip_preference_lead(text)
        quit_prefix = cls._PREF_QUIT.match(text)
        if quit_prefix:
            text = cls._strip_preference_lead(text[quit_prefix.end():])
        negation = cls._PREF_NEGATION.match(text)
        if negation:
            text = text[negation.end():].lstrip()
        # 去掉一层喜好动词及其可选动作，如“喜欢喝”，保留对象中的“不加糖”。
        text = re.sub(r"^(?:喜欢|偏好|爱)\s*", "", text)
        text = cls._PREF_ACTION.sub("", text).removesuffix("了").strip()
        if not text or re.search(r"[,，。！？；;、\n\r!?]", text):
            return None
        return re.sub(r"\s+", "", text).casefold(), bool(negation or quit_prefix)

    @classmethod
    def _is_contradiction(cls, a: str, b: str) -> bool:
        """仅在两个断言明确针对同一对象且倾向相反时判定矛盾（供画像侧标记过期用）。

        3.1 起，笔记写入路径不再单独调用本方法——矛盾就是版本冲突的一种，
        由 append_memory_text 的 attribute 版本链统一处理（旧值标 expired）。
        """
        left, right = cls._preference_subject(a), cls._preference_subject(b)
        return bool(left and right and left[0] == right[0] and left[1] != right[1])

    @staticmethod
    def _same_value(a: str, b: str) -> bool:
        """Only identical stored text is redundant."""
        return a == b

    def _note_attribute(self, note: MemoryNote) -> Optional[str]:
        """有效属性：优先用存储列；旧库行 attribute 为 NULL 时按文本现场提取。"""
        if note.attribute:
            return note.attribute
        subj = self._preference_subject(note.text)
        return subj[0] if subj else None

    async def append_memory_text(
        self,
        user_id: int,
        group_id: int,
        text: str,
        source_user: Optional[int] = None,
        source_group: Optional[int] = None,
        source_message_id: Optional[int] = None,
        confidence: str = "model",
    ) -> None:
        """写入一条记忆（版本化写入，不删除任何数据）。

        - 提取 attribute（_preference_subject 的主语）；提取不出的自由记忆
          attribute=None，不参与版本链、照常追加。
        - 同属性 + 不同值 → 旧 current 标记 expired，新记录作为 current 写入。
        - 同属性 + 完全相同的值 → 跳过（防无意义版本膨胀；唯一保留的跳过）。
        - current 与 expired 都永久保留（追加式事件日志，历史按 created_at 追溯）。

        安全边界（P1）：user_id 是唯一的寻址键，调用方（程序层）传入，
        模型输出中的任何 QQ 号都不会进入这里。
        """
        if not self.enabled:
            return
        if not text or not text.strip():
            return
        text = text.strip()
        # 代码层闸门（纵深防御）：写入路径同样校验，恶意/越界记忆不落库。
        # 正常路径（路由层）已校验，这里兜底直接调用方/脏数据。
        claim = validate_memory_content(text)
        if claim is None:
            logger.info("memory_append_rejected user=%s group=%s len=%d",
                        user_id, group_id, len(text), extra={"event": "memory_append_rejected"})
            return
        text = claim
        subject = self._preference_subject(text)
        attribute = subject[0] if subject else None

        note = MemoryNote(
            user_id=user_id, group_id=group_id, text=text,
            source_user=source_user if source_user is not None else user_id,
            source_group=source_group if source_group is not None else group_id,
            source_message_id=source_message_id, confidence=confidence, attribute=attribute,
        )
        written, superseded = await asyncio.to_thread(self._append_version, note)
        if not written:
            return
        if superseded is not None:
            logger.info("memory_version_superseded user=%s group=%s attribute=%s",
                        user_id, group_id, attribute,
                        extra={"event": "memory_version_superseded"})
            self._audit("SUPERSEDE", user_id, group_id, f"旧={superseded} 新={text}")
        self._audit("WRITE", user_id, group_id, text)
        _M_WRITE.inc()
        logger.info(
            "memory_write user=%s group=%s confidence=%s attribute=%s",
            user_id, group_id, confidence, attribute,
            extra={"event": "memory_write"},
        )
        self.cleanup(user_id, group_id)

    def _append_version(self, note: MemoryNote) -> tuple[bool, Optional[str]]:
        with self._note_transaction(note.user_id, note.group_id):
            current = self.repository.list_current_notes(note.user_id, note.group_id)
            if any(self._same_value(n.text, note.text) for n in current):
                return False, None
            superseded = None
            for old in current:
                if note.attribute is not None and self._note_attribute(old) == note.attribute:
                    self.repository.expire_note(old.note_id)
                    if superseded is None:
                        superseded = old.text
            note.created_at = time.time()
            self.repository.insert_note(note)
            return True, superseded

    def cleanup(self, user_id: int, group_id: int, now=None) -> int:
        """Lazy, opt-in cleanup after writes; one persisted UTC slot per scope."""
        try:
            return cleanup_notes(self.repository, user_id, group_id, self._cleanup_settings(),
                                 time.time() if now is None else now)
        except (ValueError, TypeError, KeyError):
            logger.warning("memory_cleanup_invalid_settings user=%s group=%s", user_id, group_id)
            return 0

    def get_memory_context(self, user_id: int, group_id: int, max_notes: int = 20, max_length: int = 500) -> str:
        """注入 LLM 的记忆上下文：只取 current（当前事实），历史版本不注入。"""
        if not self.enabled:
            return ""
        notes = self.repository.list_current_notes(user_id, group_id, limit=max_notes)
        _M_READ.inc()
        logger.debug(
            "memory_read user=%s group=%s notes=%d", user_id, group_id, len(notes),
            extra={"event": "memory_read"},
        )
        lines = []
        texts = [n.text for n in notes]
        if texts:
            lines.append("关于该用户的记录: " + "; ".join(texts))
        for key, value in self.repository.kv_list(user_id, group_id):
            if key != CHECKPOINT:
                lines.append(f"{key}: {value}")
        full_text = "；".join(lines)
        if len(full_text) > max_length:
            full_text = full_text[:max_length] + "...（已截断）"
        return full_text

    def recall_for_message(self, user_id: int, group_id: int, query: str,
                           max_notes: int = 20, max_length: int = 500) -> str:
        """只对当前版本排序。相关事实优先，分数相同取较新的，旧 KV 也参与匹配。"""
        if not self.enabled or max_length <= 0 or max_notes <= 0:
            return ""
        tokens = terms(query)
        notes = self.repository.list_current_notes(user_id, group_id, limit=120)
        candidates = [note.text for note in reversed(notes)]
        for key, value in self.repository.kv_list(user_id, group_id):
            if key != CHECKPOINT:
                candidates.append(f"{key}: {value}")
        _M_READ.inc()
        unique = dict.fromkeys(s.strip() for s in candidates if s.strip())
        # 同一条事实不因重复写入挤掉其他事实。过长条目不截成意思相反的半句。
        # 口语提问与事实可能没有共同词（“喝点什么”与“茉莉茶”）。
        topics = (
            (("喝什么", "喝点", "饮料", "点单"), ("咖啡", "奶茶", "果汁", "牛奶", "可乐", "茶", "糖")),
            (("吃什么", "吃点", "点菜", "晚饭", "午饭"), ("吃", "忌口", "过敏", "辣", "素食")),
            (("玩什么", "玩点", "游戏"), ("在玩", "玩过", "退游", "游戏")),
            (("怎么称呼", "叫什么"), ("昵称", "称呼", "叫我", "名字")),
            (("听什么", "听歌", "音乐"), ("歌手", "听", "乐队", "音乐")),
        )
        hints = [word for asks, words in topics if any(q in query for q in asks) for word in words]

        def relevance(text):
            overlap = len(tokens & terms(text))
            topic = any(word in text for word in hints)
            constraint = topic and any(word in text for word in ("过敏", "忌口", "不喝", "不吃"))
            return (constraint, overlap * 2 + int(topic))

        ranked = sorted(((relevance(text), text) for text in unique),
                        key=lambda pair: pair[0], reverse=True)
        lines = []
        remaining = max_length
        for score, text in ranked:
            # 未明确要求回顾全部时，最多补两条近况，不把整份个人档案塞给模型。
            if (len(lines) >= 2 and not score[1]
                    and not any(q in query for q in ("记得我", "记住了", "了解我", "关于我"))):
                break
            cost = len(text) + bool(lines)
            if cost > remaining:
                continue
            lines.append(text)
            remaining -= cost
            if len(lines) >= max_notes or remaining == 0:
                break
        return "；".join(lines)

    # ---------- 持久化 ----------
    async def save(self) -> None:
        """提交未落库的写入（to_thread，不阻塞事件循环）。"""
        await asyncio.to_thread(self.repository.commit)
