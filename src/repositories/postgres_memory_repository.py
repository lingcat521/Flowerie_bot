"""PostgreSQL 后端（可选；默认仍为 SQLite）。

- 通过 STORAGE_BACKEND=postgres + DATABASE_URL 启用（配置见 config.py）
- 依赖 psycopg>=3：import 时软加载（未安装/未启用时不会触发）
- 语义与 SQLiteMemoryRepository 完全一致（同一 MemoryRepository 接口）
- 版本化（3.1）：attribute/status 列用 ADD COLUMN IF NOT EXISTS 幂等升级，
  memory_kv 旧值挪进 memory_kv_history；历史版本永久保留
- 向量列说明：BlossomMemory 的向量统一走"存储 + 内存 cosine"策略（与后端无关）；
  pgvector 列为未来可选优化（见 docs/technical-storage.md）
"""
import threading
import time
from contextlib import contextmanager, nullcontext
from typing import List, Optional, Tuple

from src.repositories.base import MemoryNote, MemoryRepository


class PostgresMemoryRepository(MemoryRepository):
    """memory/memory_kv 的 PG 实现（接口平行；业务零改动）。"""

    def __init__(self, database_url: str, pool_size: int = 4):
        try:
            import psycopg  # noqa: F401
            import psycopg_pool
        except ImportError as e:  # pragma: no cover - 依赖缺失提示
            raise RuntimeError(
                "STORAGE_BACKEND=postgres 需要安装 psycopg 与 psycopg-pool "
                "（pip install psycopg psycopg_pool）") from e
        self._active = threading.local()
        self.url = database_url
        self._pool = psycopg_pool.ConnectionPool(
            database_url, min_size=1, max_size=pool_size, open=False,
            kwargs={"autocommit": True})
        self._pool.open(wait=True, timeout=10)
        self._init_schema()

    def _conn(self):
        connection = getattr(self._active, "connection", None)
        return nullcontext(connection) if connection is not None else self._pool.connection()

    @contextmanager
    def note_transaction(self, user_id=None, group_id=None):
        """Pin synchronous repository calls to one transaction on this thread."""
        with self._conn() as conn, conn.transaction():
            if user_id is None:
                # Serialise the first legacy import against all note writers.
                conn.execute("LOCK TABLE memory IN SHARE ROW EXCLUSIVE MODE")
            else:
                conn.execute("LOCK TABLE memory IN ROW EXCLUSIVE MODE")
                scope = f"flowerie:memory:{user_id}:{group_id}"
                conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (scope,))
            previous = getattr(self._active, "connection", None)
            self._active.connection = conn
            try:
                yield
            finally:
                self._active.connection = previous

    def _init_schema(self) -> None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS memory (
                        user_id BIGINT NOT NULL,
                        group_id BIGINT NOT NULL,
                        note_id BIGSERIAL PRIMARY KEY,
                        text TEXT NOT NULL,
                        source_user BIGINT,
                        source_group BIGINT,
                        source_message_id BIGINT,
                        created_at DOUBLE PRECISION,
                        confidence TEXT NOT NULL DEFAULT 'model',
                        attribute TEXT,
                        status TEXT NOT NULL DEFAULT 'current'
                    )""")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_pg_memory_ug ON memory(user_id, group_id)")
                # 旧库幂等升级（PG 原生 IF NOT EXISTS 语法）
                cur.execute("ALTER TABLE memory ADD COLUMN IF NOT EXISTS attribute TEXT")
                cur.execute("ALTER TABLE memory ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'current'")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_pg_memory_attr"
                            " ON memory(user_id, group_id, attribute, status)")
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS memory_kv (
                        user_id BIGINT NOT NULL,
                        group_id BIGINT NOT NULL,
                        key TEXT NOT NULL,
                        value TEXT,
                        written_at DOUBLE PRECISION,
                        PRIMARY KEY (user_id, group_id, key)
                    )""")
                cur.execute("ALTER TABLE memory_kv ADD COLUMN IF NOT EXISTS written_at DOUBLE PRECISION")
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS memory_kv_history (
                        user_id BIGINT NOT NULL,
                        group_id BIGINT NOT NULL,
                        key TEXT NOT NULL,
                        value TEXT,
                        written_at DOUBLE PRECISION
                    )""")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_pg_kv_history"
                            " ON memory_kv_history(user_id, group_id, key, written_at)")

    # ---------- 读 ----------
    @staticmethod
    def _fetch_notes(cur) -> List[MemoryNote]:
        """按 cursor.description 列名解析（与列顺序解耦，兼容新旧库）。"""
        cols = [d[0] for d in (cur.description or [])]
        out = []
        for r in cur.fetchall():
            d = dict(zip(cols, r, strict=True))
            out.append(MemoryNote(
                text=d["text"], user_id=int(d["user_id"]), group_id=int(d["group_id"]),
                note_id=int(d["note_id"]), source_user=d["source_user"],
                source_group=d["source_group"], source_message_id=d["source_message_id"],
                created_at=d["created_at"], confidence=d["confidence"],
                attribute=d.get("attribute"), status=d.get("status") or "current"))
        return out

    def list_notes(self, user_id: int, group_id: int, limit: Optional[int] = None) -> List[MemoryNote]:
        """全部记忆（含 expired，历史追溯用）。"""
        sql = "SELECT * FROM memory WHERE user_id=%s AND group_id=%s ORDER BY COALESCE(created_at, 0) DESC, note_id DESC"
        params: list = [user_id, group_id]
        if limit is not None:
            sql += " LIMIT %s"
            params.append(limit)
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return list(reversed(self._fetch_notes(cur)))  # 时间正序

    def list_current_notes(self, user_id: int, group_id: int, limit: Optional[int] = None) -> List[MemoryNote]:
        sql = ("SELECT * FROM memory WHERE user_id=%s AND group_id=%s AND status='current'"
               " ORDER BY COALESCE(created_at, 0) DESC, note_id DESC")
        params: list = [user_id, group_id]
        if limit is not None:
            sql += " LIMIT %s"
            params.append(limit)
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return list(reversed(self._fetch_notes(cur)))

    def list_attribute_history(self, user_id: int, group_id: int, attribute: str,
                               limit: Optional[int] = None) -> List[MemoryNote]:
        sql = ("SELECT * FROM memory WHERE user_id=%s AND group_id=%s AND attribute=%s"
               " ORDER BY COALESCE(created_at, 0) DESC, note_id DESC")
        params: list = [user_id, group_id, attribute]
        if limit is not None:
            sql += " LIMIT %s"
            params.append(limit)
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return self._fetch_notes(cur)

    def search_notes(self, user_id: int, group_id: int, keyword: str) -> List[MemoryNote]:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM memory WHERE user_id=%s AND group_id=%s AND strpos(text, %s) > 0 "
                    "ORDER BY created_at DESC",
                    (user_id, group_id, keyword))
                return self._fetch_notes(cur)

    def list_all_notes(self) -> List[MemoryNote]:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM memory ORDER BY created_at DESC")
                return self._fetch_notes(cur)

    def personal_rows(self, user_id):
        """Read current and historical versions across this actor's rooms. Never copy old facts into a second database."""
        with self._conn() as conn:
            return conn.execute("""
                SELECT group_id,text,created_at,source_group,status,attribute,note_id FROM memory
                WHERE user_id=%s
                UNION ALL SELECT group_id,key || ': ' || value,written_at,group_id,'current',key,0 FROM memory_kv
                WHERE user_id=%s AND key<>%s
                UNION ALL SELECT group_id,key || ': ' || value,written_at,group_id,'expired',key,0 FROM memory_kv_history
                WHERE user_id=%s AND key<>%s ORDER BY 3 DESC,7 DESC LIMIT 600""",
                (user_id, user_id, "__flowerie_cleanup_slot__", user_id, "__flowerie_cleanup_slot__")).fetchall()

    def iter_user_groups(self) -> List[Tuple[int, int]]:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT user_id, group_id FROM memory UNION SELECT user_id, group_id FROM memory_kv")
                return [(int(r[0]), int(r[1])) for r in cur.fetchall()]

    # ---------- 写 ----------
    def insert_note(self, note: MemoryNote) -> int:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO memory (user_id, group_id, text, source_user, source_group, "
                    "source_message_id, created_at, confidence, attribute, status) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING note_id",
                    (note.user_id, note.group_id, note.text, note.source_user, note.source_group,
                     note.source_message_id, note.created_at, note.confidence,
                     note.attribute, note.status or "current"))
                note_id = int(cur.fetchone()[0])
            return note_id

    def expire_note(self, note_id: int) -> None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE memory SET status='expired' WHERE note_id=%s", (note_id,))

    def delete_note(self, note_id: int) -> None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM memory WHERE note_id=%s", (note_id,))

    def delete_user_notes(self, user_id: int, group_id: int) -> int:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM memory WHERE user_id=%s AND group_id=%s RETURNING note_id",
                            (user_id, group_id))
                deleted = len(cur.fetchall())
            return deleted

    def delete_scope_values(self, user_id, group_id, checkpoint):
        with self._conn() as conn:
            target = (user_id, group_id)
            conn.execute("DELETE FROM memory_kv_history WHERE user_id=%s AND group_id=%s", target)
            conn.execute("DELETE FROM memory_kv WHERE user_id=%s AND group_id=%s AND key=%s",
                         (*target, checkpoint))
            return conn.execute("DELETE FROM memory_kv WHERE user_id=%s AND group_id=%s", target).rowcount

    def count_notes(self, user_id: int, group_id: int) -> int:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM memory WHERE user_id=%s AND group_id=%s",
                            (user_id, group_id))
                return int(cur.fetchone()[0])

    def trim_notes(self, user_id: int, group_id: int, keep: int) -> int:
        """手工管理专用（业务层不再自动调用；记忆永久保留）。"""
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM memory WHERE user_id=%s AND group_id=%s AND note_id IN ("
                    "SELECT note_id FROM memory WHERE user_id=%s AND group_id=%s "
                    "ORDER BY COALESCE(created_at, 0) DESC, note_id DESC OFFSET %s) RETURNING note_id",
                    (user_id, group_id, user_id, group_id, keep))
                deleted = len(cur.fetchall())
            return deleted

    def kv_set(self, user_id: int, group_id: int, key: str, value: str) -> None:
        """同 key 不同值 → 旧值挪进 memory_kv_history 再替换；同值跳过。"""
        target = user_id, group_id, key
        with self.note_transaction(user_id, group_id), self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO memory_kv(user_id, group_id, key, value, written_at) VALUES (%s,%s,%s,%s,%s)"
                " ON CONFLICT (user_id, group_id, key) DO NOTHING", (*target, value, time.time()),
            )
            if cur.rowcount:
                return
            cur.execute(
                "SELECT value, written_at FROM memory_kv WHERE user_id=%s AND group_id=%s AND key=%s FOR UPDATE",
                target,
            )
            previous, written_at = cur.fetchone()
            if previous == value:
                return
            cur.execute(
                "INSERT INTO memory_kv_history(user_id, group_id, key, value, written_at) VALUES (%s,%s,%s,%s,%s)",
                (*target, previous, written_at),
            )
            cur.execute("UPDATE memory_kv SET value=%s, written_at=%s WHERE user_id=%s AND group_id=%s AND key=%s",
                        (value, time.time(), *target))

    def kv_list(self, user_id: int, group_id: int) -> List[Tuple[str, str]]:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT key, value FROM memory_kv WHERE user_id=%s AND group_id=%s",
                            (user_id, group_id))
                return [(r[0], r[1]) for r in cur.fetchall()]

    def list_kv_history(self, user_id: int, group_id: int, key: str,
                        limit: Optional[int] = None) -> List[Tuple[str, float]]:
        sql = ("SELECT value, COALESCE(written_at, 0) FROM memory_kv_history"
               " WHERE user_id=%s AND group_id=%s AND key=%s ORDER BY written_at DESC")
        params: list = [user_id, group_id, key]
        if limit is not None:
            sql += " LIMIT %s"
            params.append(limit)
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return [(r[0], float(r[1])) for r in cur.fetchall()]

    def retain_notes(self, user_id, group_id, maximum, keep, slot, checkpoint):
        from src.repositories.memory_retention import retain_notes

        with self._conn() as conn, conn.transaction():
            # Serialize eligibility/read/delete/checkpoint across all writer processes.
            conn.execute("LOCK TABLE memory IN SHARE ROW EXCLUSIVE MODE")
            return retain_notes(conn, "%s", user_id, group_id, maximum, keep, slot, checkpoint)

    def commit(self) -> None:
        pass  # 每语句自动提交（与 SQLite 实现的事务语义对齐）

    def close(self) -> None:
        self._pool.close()
