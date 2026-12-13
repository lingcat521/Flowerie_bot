"""SQLite 记忆仓库实现。

职责边界：
- 只做数据存取（CRUD / 检索 / 版本链 / kv）
- 线程安全：check_same_thread=False + RLock（save 走 to_thread 不阻塞事件循环）
- 不包含任何业务规则（版本冲突判定 / 安全闸门 / 审计都在 MemoryManager）

版本化（3.1）：memory 表新增 attribute / status 列（幂等加列），历史版本
永久保留、不删除；memory_kv 新增 written_at 列，旧值挪进 memory_kv_history。
"""
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import List, Optional, Tuple

from src.repositories.base import MemoryNote, MemoryRepository


def _as_int(v) -> Optional[int]:
    try:
        return int(v) if v is not None else None
    except (ValueError, TypeError):
        return None


def _add_column(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    """幂等加列：仓库无版本化迁移机制，重复启动靠 duplicate column 容错。"""
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e).lower():
            raise


def _row_to_note(row: sqlite3.Row) -> MemoryNote:
    return MemoryNote(
        note_id=row["note_id"],
        user_id=row["user_id"],
        group_id=row["group_id"],
        text=row["text"],
        source_user=row["source_user"],
        source_group=row["source_group"],
        source_message_id=row["source_message_id"],
        created_at=row["created_at"],
        confidence=row["confidence"],
        attribute=row["attribute"],
        status=row["status"] or "current",
    )


class SQLiteMemoryRepository(MemoryRepository):
    def __init__(self, db_path: str):
        dirname = os.path.dirname(db_path)
        if dirname:
            os.makedirs(dirname, exist_ok=True)
        self._lock = threading.RLock()
        self._note_write_active = False
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        self._pragma()

    def _pragma(self) -> None:
        # WAL：读写不互斥；busy_timeout：并发写等待而非立刻报 database locked
        with self._lock:
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA busy_timeout=5000")
            except sqlite3.Error:
                pass  # 只读介质/权限不足时静默降级（不影响功能）

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS memory (
                user_id INTEGER NOT NULL,
                group_id INTEGER NOT NULL,
                note_id INTEGER PRIMARY KEY AUTOINCREMENT,
                text TEXT NOT NULL,
                source_user INTEGER,
                source_group INTEGER,
                source_message_id INTEGER,
                created_at REAL,
                confidence TEXT NOT NULL DEFAULT 'model',
                attribute TEXT,
                status TEXT NOT NULL DEFAULT 'current'
            );
            CREATE INDEX IF NOT EXISTS idx_memory_ug ON memory(user_id, group_id);
            CREATE TABLE IF NOT EXISTS memory_kv (
                user_id INTEGER NOT NULL,
                group_id INTEGER NOT NULL,
                key TEXT NOT NULL,
                value TEXT,
                written_at REAL,
                PRIMARY KEY (user_id, group_id, key)
            );
            CREATE TABLE IF NOT EXISTS memory_kv_history (
                user_id INTEGER NOT NULL,
                group_id INTEGER NOT NULL,
                key TEXT NOT NULL,
                value TEXT,
                written_at REAL
            );
            CREATE INDEX IF NOT EXISTS idx_kv_history ON memory_kv_history(user_id, group_id, key, written_at);
            """)
            # 旧库幂等升级（3.1 之前创建的表没有这两列 / kv 没有 written_at）
            _add_column(self._conn, "memory", "attribute", "TEXT")
            _add_column(self._conn, "memory", "status", "TEXT NOT NULL DEFAULT 'current'")
            _add_column(self._conn, "memory_kv", "written_at", "REAL")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_attr ON memory(user_id, group_id, attribute, status)")
            self._conn.commit()

    @contextmanager
    def note_transaction(self, user_id=None, group_id=None):
        """Keep the write lock from the first read through commit."""
        with self._lock:
            pending = self._conn.in_transaction
            outer = not self._note_write_active
            self._conn.execute("SAVEPOINT note_write" if pending else "BEGIN IMMEDIATE")
            self._note_write_active = True
            try:
                yield
                if outer:
                    # Manager writes also flush any preceding direct repository writes.
                    self._conn.commit()
                else:
                    self._conn.execute("RELEASE note_write")
            except BaseException:
                if pending and self._conn.in_transaction:
                    self._conn.execute("ROLLBACK TO note_write")
                    self._conn.execute("RELEASE note_write")
                else:
                    self._conn.rollback()
                raise
            finally:
                self._note_write_active = not outer

    # ---------- 查询 ----------
    def list_notes(self, user_id: int, group_id: int, limit: Optional[int] = None) -> List[MemoryNote]:
        """全部记忆（含 expired，历史追溯用）。"""
        with self._lock:
            if limit is not None:
                rows = self._conn.execute(
                    "SELECT * FROM memory WHERE user_id=? AND group_id=? ORDER BY COALESCE(created_at, 0) DESC, note_id DESC LIMIT ?",
                    (user_id, group_id, limit),
                ).fetchall()
                rows = list(reversed(rows))  # 时间正序
            else:
                rows = self._conn.execute(
                    "SELECT * FROM memory WHERE user_id=? AND group_id=? ORDER BY COALESCE(created_at, 0), note_id",
                    (user_id, group_id),
                ).fetchall()
            return [_row_to_note(r) for r in rows]

    def list_current_notes(self, user_id: int, group_id: int, limit: Optional[int] = None) -> List[MemoryNote]:
        with self._lock:
            if limit is not None:
                rows = self._conn.execute(
                    "SELECT * FROM memory WHERE user_id=? AND group_id=? AND status='current'"
                    " ORDER BY COALESCE(created_at, 0) DESC, note_id DESC LIMIT ?",
                    (user_id, group_id, limit),
                ).fetchall()
                rows = list(reversed(rows))  # 时间正序
            else:
                rows = self._conn.execute(
                    "SELECT * FROM memory WHERE user_id=? AND group_id=? AND status='current'"
                    " ORDER BY COALESCE(created_at, 0), note_id",
                    (user_id, group_id),
                ).fetchall()
            return [_row_to_note(r) for r in rows]

    def list_attribute_history(self, user_id: int, group_id: int, attribute: str,
                               limit: Optional[int] = None) -> List[MemoryNote]:
        """按写入时间倒序（created_at 为主键，note_id 为插入序兜底）。"""
        with self._lock:
            sql = ("SELECT * FROM memory WHERE user_id=? AND group_id=? AND attribute=?"
                   " ORDER BY COALESCE(created_at, 0) DESC, note_id DESC")
            params: list = [user_id, group_id, attribute]
            if limit is not None:
                sql += " LIMIT ?"
                params.append(limit)
            rows = self._conn.execute(sql, params).fetchall()
            return [_row_to_note(r) for r in rows]

    def search_notes(self, user_id: int, group_id: int, keyword: str) -> List[MemoryNote]:
        escaped = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM memory WHERE user_id=? AND group_id=? AND text LIKE ? ESCAPE '\\'",
                (user_id, group_id, f"%{escaped}%"),
            ).fetchall()
            return [_row_to_note(r) for r in rows]

    def list_all_notes(self) -> List[MemoryNote]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM memory").fetchall()
            return [_row_to_note(r) for r in rows]

    def personal_rows(self, user_id):
        """Read current and historical versions across this actor's rooms. Never copy old facts into a second database."""
        with self._lock:
            conn = self._conn
            return conn.execute("""
                SELECT group_id,text,created_at,source_group,status,attribute,note_id FROM memory
                WHERE user_id=?
                UNION ALL SELECT group_id,key || ': ' || value,written_at,group_id,'current',key,0 FROM memory_kv
                WHERE user_id=? AND key<>?
                UNION ALL SELECT group_id,key || ': ' || value,written_at,group_id,'expired',key,0 FROM memory_kv_history
                WHERE user_id=? AND key<>? ORDER BY 3 DESC,7 DESC LIMIT 600""",
                (user_id, user_id, "__flowerie_cleanup_slot__", user_id, "__flowerie_cleanup_slot__")).fetchall()

    def iter_user_groups(self) -> List[Tuple[int, int]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT user_id, group_id FROM memory"
                " UNION SELECT DISTINCT user_id, group_id FROM memory_kv"
            ).fetchall()
            return [(r["user_id"], r["group_id"]) for r in rows]

    # ---------- 写入 ----------
    def insert_note(self, note: MemoryNote) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO memory (user_id, group_id, text, source_user, source_group,"
                " source_message_id, created_at, confidence, attribute, status)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (int(note.user_id), int(note.group_id), note.text,
                 _as_int(note.source_user), _as_int(note.source_group), _as_int(note.source_message_id),
                 note.created_at, note.confidence, note.attribute, note.status or "current"),
            )
            return int(cur.lastrowid)

    def expire_note(self, note_id: int) -> None:
        with self._lock:
            self._conn.execute("UPDATE memory SET status='expired' WHERE note_id=?", (note_id,))

    def delete_note(self, note_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM memory WHERE note_id=?", (note_id,))

    def delete_user_notes(self, user_id: int, group_id: int) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM memory WHERE user_id=? AND group_id=?", (user_id, group_id))
            return cur.rowcount

    def delete_scope_values(self, user_id, group_id, checkpoint):
        # Caller holds note_transaction. Count each visible key once.
        with self._lock:
            target = (user_id, group_id)
            self._conn.execute("DELETE FROM memory_kv_history WHERE user_id=? AND group_id=?", target)
            self._conn.execute("DELETE FROM memory_kv WHERE user_id=? AND group_id=? AND key=?",
                               (*target, checkpoint))
            return self._conn.execute("DELETE FROM memory_kv WHERE user_id=? AND group_id=?", target).rowcount

    def count_notes(self, user_id: int, group_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM memory WHERE user_id=? AND group_id=?", (user_id, group_id)).fetchone()
            return int(row["c"])

    def trim_notes(self, user_id: int, group_id: int, keep: int) -> int:
        """手工管理专用（业务层不再自动调用；记忆永久保留）。"""
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM memory WHERE user_id=? AND group_id=? AND note_id NOT IN ("
                "SELECT note_id FROM memory WHERE user_id=? AND group_id=? ORDER BY COALESCE(created_at, 0) DESC, note_id DESC LIMIT ?)",
                (user_id, group_id, user_id, group_id, keep),
            )
            return cur.rowcount

    def kv_set(self, user_id: int, group_id: int, key: str, value: str) -> None:
        """同 key 不同值 → 旧值挪进 memory_kv_history 再替换；同值跳过。"""
        with self._lock:
            nested = self._conn.in_transaction
            self._conn.execute("SAVEPOINT kv_write" if nested else "BEGIN IMMEDIATE")
            try:
                target = int(user_id), int(group_id), str(key)
                old = self._conn.execute(
                    "SELECT value, written_at FROM memory_kv WHERE user_id=? AND group_id=? AND key=?",
                    target,
                ).fetchone()
                if old is not None and old["value"] == value:
                    if not nested:
                        self._conn.rollback()
                else:
                    if old is not None:
                        self._conn.execute(
                            "INSERT INTO memory_kv_history(user_id, group_id, key, value, written_at)"
                            " VALUES (?, ?, ?, ?, ?)", (*target, old["value"], old["written_at"]),
                        )
                    self._conn.execute(
                        "INSERT OR REPLACE INTO memory_kv(user_id, group_id, key, value, written_at)"
                        " VALUES (?, ?, ?, ?, ?)", (*target, str(value), time.time()),
                    )
                if nested:
                    self._conn.execute("RELEASE kv_write")
                # 有修改时保留原有 commit() 边界，支持调用方继续批量写入。
            except BaseException:
                if nested:
                    self._conn.execute("ROLLBACK TO kv_write")
                    self._conn.execute("RELEASE kv_write")
                else:
                    self._conn.rollback()
                raise

    def kv_list(self, user_id: int, group_id: int) -> List[Tuple[str, str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, value FROM memory_kv WHERE user_id=? AND group_id=?", (user_id, group_id)).fetchall()
            return [(r["key"], r["value"]) for r in rows]

    def list_kv_history(self, user_id: int, group_id: int, key: str,
                        limit: Optional[int] = None) -> List[Tuple[str, float]]:
        with self._lock:
            sql = ("SELECT value, COALESCE(written_at, 0) AS written_at FROM memory_kv_history"
                   " WHERE user_id=? AND group_id=? AND key=? ORDER BY written_at DESC, rowid DESC")
            params: list = [user_id, group_id, str(key)]
            if limit is not None:
                sql += " LIMIT ?"
                params.append(limit)
            rows = self._conn.execute(sql, params).fetchall()
            return [(r["value"], float(r["written_at"])) for r in rows]

    def retain_notes(self, user_id, group_id, maximum, keep, slot, checkpoint):
        from src.repositories.memory_retention import retain_notes

        with self._lock:
            nested = self._conn.in_transaction
            self._conn.execute("SAVEPOINT retention" if nested else "BEGIN IMMEDIATE")
            try:
                count = retain_notes(self._conn, "?", user_id, group_id, maximum, keep, slot, checkpoint)
                self._conn.execute("RELEASE retention" if nested else "COMMIT")
                return count
            except BaseException:
                if nested:
                    self._conn.execute("ROLLBACK TO retention")
                    self._conn.execute("RELEASE retention")
                else:
                    self._conn.rollback()
                raise

    # ---------- 生命周期 ----------
    def commit(self) -> None:
        with self._lock:
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001 - 关闭失败无副作用
                pass
