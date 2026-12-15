"""身份仓库：软件/账号/连接/绑定的 SQLite 持久化。

契约源：docs/3.0/design.md §1（表结构以契约源为准）。

表结构：
- platforms(platform_id PK, display_name, icon, kind, built_in)
- accounts(account_id PK, platform_id, display_name, account_type, status, note,
  created_at, updated_at)：created_at/updated_at 为 REAL（epoch，time.time()）
- connections(connection_id PK, transport, protocol, impl_hint, label, status,
  created_at, updated_at)：连接参数（URL/端口/鉴权引用）一律走 config_store 的
  connection 作用域，不在此表（[DOC] design.md §1/§2）
- bindings(binding_id PK, account_id, connection_id, role, self_identity)：
  self_identity 存 JSON 文本；account_id/connection_id 只做逻辑约束
 （仓库层不强制外键，由调用方保证引用有效）

设计要点（沿用仓库层既有风格，见 settings_repository.py）：
- 线程安全：check_same_thread=False + threading.RLock
- row_factory=sqlite3.Row；WAL + busy_timeout
- 只做数据存取，不含业务规则（状态机/迁移判定在上层）
- 非法输入容错：遇到坏行（JSON 损坏等）记日志并跳过，不抛异常打断主流程
"""
import json
import logging
import os
import sqlite3
import threading
import time
from typing import List, Optional

from src.identity.models import (
    AccountBinding,
    AccountRecord,
    ConnectionRecord,
    PlatformRecord,
)

logger = logging.getLogger(__name__)


def _now() -> float:
    return time.time()


def _row_to_platform(row: sqlite3.Row) -> PlatformRecord:
    return PlatformRecord(
        platform_id=row["platform_id"],
        display_name=row["display_name"],
        icon=row["icon"],
        kind=row["kind"],
        built_in=bool(row["built_in"]),
    )


def _row_to_account(row: sqlite3.Row) -> AccountRecord:
    return AccountRecord(
        account_id=row["account_id"],
        platform_id=row["platform_id"],
        display_name=row["display_name"],
        account_type=row["account_type"],
        status=row["status"],
        note=row["note"],
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
    )


def _row_to_connection(row: sqlite3.Row) -> ConnectionRecord:
    return ConnectionRecord(
        connection_id=row["connection_id"],
        transport=row["transport"],
        protocol=row["protocol"],
        impl_hint=row["impl_hint"],
        label=row["label"],
        status=row["status"],
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
    )


def _blank_identity_payload(raw) -> Optional[dict]:
    """仅当 self_identity 是合法 JSON 对象且未填 platform/user_id 时返回其 dict。"""
    if raw is None:
        return {}
    text = str(raw).strip()
    if text in ("", "{}"):
        return {}
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    if str(parsed.get("platform") or "").strip() or str(parsed.get("user_id") or "").strip():
        return None
    return parsed


def _parse_self_identity(raw: str) -> dict:
    """解析 bindings.self_identity；损坏 JSON 记日志并退化为空 dict（不抛异常）。"""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        logger.warning("身份仓库: self_identity JSON 损坏（前 32 字符=%r），退化为空 dict", raw[:32])
        return {}
    if isinstance(parsed, dict):
        return parsed
    logger.warning("身份仓库: self_identity 非 JSON 对象（type=%s），退化为空 dict", type(parsed).__name__)
    return {}


def _row_to_binding(row: sqlite3.Row) -> AccountBinding:
    return AccountBinding(
        binding_id=row["binding_id"],
        account_id=row["account_id"],
        connection_id=row["connection_id"],
        role=row["role"],
        self_identity=_parse_self_identity(row["self_identity"]),
    )


class AccountRepository:
    """身份存储仓库（data/identity.db 风格；路径由调用方给定）。"""

    def __init__(self, db_path: str):
        dirname = os.path.dirname(db_path)
        if dirname:
            os.makedirs(dirname, exist_ok=True)
        self._lock = threading.RLock()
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
            CREATE TABLE IF NOT EXISTS platforms (
                platform_id TEXT PRIMARY KEY,
                display_name TEXT NOT NULL DEFAULT '',
                icon TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL DEFAULT 'onebot',
                built_in INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS accounts (
                account_id TEXT PRIMARY KEY,
                platform_id TEXT NOT NULL,
                display_name TEXT NOT NULL DEFAULT '',
                account_type TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active',
                note TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_accounts_platform
                ON accounts(platform_id, display_name);
            CREATE TABLE IF NOT EXISTS connections (
                connection_id TEXT PRIMARY KEY,
                transport TEXT NOT NULL DEFAULT 'forward_ws',
                protocol TEXT NOT NULL DEFAULT 'onebot11',
                impl_hint TEXT NOT NULL DEFAULT '',
                label TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'offline',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS bindings (
                binding_id TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                connection_id TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'both',
                self_identity TEXT NOT NULL DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS idx_bindings_account ON bindings(account_id);
            """)
            self._conn.commit()

    # ---------- 账号 ----------
    def upsert(self, account: AccountRecord) -> None:
        """插入或更新账号；created_at 只在首次插入时写入，后续 upsert 不覆盖。[CODE]"""
        now = _now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO accounts (account_id, platform_id, display_name, account_type,"
                " status, note, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?)"
                " ON CONFLICT(account_id) DO UPDATE SET platform_id=excluded.platform_id,"
                " display_name=excluded.display_name, account_type=excluded.account_type,"
                " status=excluded.status, note=excluded.note, updated_at=excluded.updated_at",
                (account.account_id, account.platform_id, account.display_name,
                 account.account_type, account.status, account.note,
                 float(account.created_at) or now, float(account.updated_at) or now),
            )
            self._conn.commit()

    def get(self, account_id: str) -> Optional[AccountRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT account_id, platform_id, display_name, account_type, status, note,"
                " created_at, updated_at FROM accounts WHERE account_id=?",
                (account_id,),
            ).fetchone()
            return _row_to_account(row) if row else None

    def list(self, platform_id: Optional[str] = None) -> List[AccountRecord]:
        """列出账号；给定 platform_id 时只列该软件下的账号。[CODE]"""
        with self._lock:
            if platform_id is None:
                rows = self._conn.execute(
                    "SELECT account_id, platform_id, display_name, account_type, status, note,"
                    " created_at, updated_at FROM accounts ORDER BY created_at, account_id"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT account_id, platform_id, display_name, account_type, status, note,"
                    " created_at, updated_at FROM accounts WHERE platform_id=?"
                    " ORDER BY created_at, account_id",
                    (platform_id,),
                ).fetchall()
            return [_row_to_account(row) for row in rows]

    def get_account_by_platform_and_display(self, platform_id: str,
                                            display_name: str) -> Optional[AccountRecord]:
        """按 (platform_id, display_name) 业务键取账号（迁移「默认 QQ 账号」等场景用）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT account_id, platform_id, display_name, account_type, status, note,"
                " created_at, updated_at FROM accounts WHERE platform_id=? AND display_name=?"
                " ORDER BY created_at LIMIT 1",
                (platform_id, display_name),
            ).fetchone()
            return _row_to_account(row) if row else None

    def update_status(self, account_id: str, status: str) -> bool:
        """更新账号状态（active/disabled/unclaimed）；updated_at 同步刷新。"""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE accounts SET status=?, updated_at=? WHERE account_id=?",
                (status, _now(), account_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    # ---------- 软件 ----------
    def upsert_platform(self, platform: PlatformRecord) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO platforms (platform_id, display_name, icon, kind, built_in)"
                " VALUES (?,?,?,?,?)"
                " ON CONFLICT(platform_id) DO UPDATE SET display_name=excluded.display_name,"
                " icon=excluded.icon, kind=excluded.kind, built_in=excluded.built_in",
                (platform.platform_id, platform.display_name, platform.icon,
                 platform.kind, 1 if platform.built_in else 0),
            )
            self._conn.commit()

    def list_platforms(self, built_in_only: Optional[bool] = None) -> List[PlatformRecord]:
        """列软件；built_in_only=True 只列内置软件，False 只列自定义，None 全部。"""
        with self._lock:
            if built_in_only is None:
                rows = self._conn.execute(
                    "SELECT platform_id, display_name, icon, kind, built_in"
                    " FROM platforms ORDER BY built_in DESC, platform_id"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT platform_id, display_name, icon, kind, built_in"
                    " FROM platforms WHERE built_in=? ORDER BY platform_id",
                    (1 if built_in_only else 0,),
                ).fetchall()
            return [_row_to_platform(row) for row in rows]

    # ---------- 连接 ----------
    def upsert_connection(self, connection: ConnectionRecord) -> None:
        """插入或更新连接；created_at 只在首次插入时写入。[CODE]"""
        now = _now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO connections (connection_id, transport, protocol, impl_hint,"
                " label, status, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?)"
                " ON CONFLICT(connection_id) DO UPDATE SET transport=excluded.transport,"
                " protocol=excluded.protocol, impl_hint=excluded.impl_hint,"
                " label=excluded.label, status=excluded.status, updated_at=excluded.updated_at",
                (connection.connection_id, connection.transport, connection.protocol,
                 connection.impl_hint, connection.label, connection.status,
                 float(connection.created_at) or now, float(connection.updated_at) or now),
            )
            self._conn.commit()

    def get_connection(self, connection_id: str) -> Optional[ConnectionRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT connection_id, transport, protocol, impl_hint, label, status,"
                " created_at, updated_at FROM connections WHERE connection_id=?",
                (connection_id,),
            ).fetchone()
            return _row_to_connection(row) if row else None

    def update_connection_status(self, connection_id: str, status: str) -> bool:
        """更新连接状态（online/offline/...）；不存在返回 False。"""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE connections SET status=?, updated_at=? WHERE connection_id=?",
                (str(status), _now(), connection_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    # ---------- 绑定 ----------
    def upsert_binding(self, binding: AccountBinding) -> None:
        """插入或更新绑定（self_identity 序列化为 JSON 文本）。"""
        try:
            identity_json = json.dumps(binding.self_identity, ensure_ascii=False)
        except (TypeError, ValueError):
            logger.warning("身份仓库: self_identity 不可序列化（binding_id=%s），退化为空 dict",
                           binding.binding_id)
            identity_json = "{}"
        with self._lock:
            self._conn.execute(
                "INSERT INTO bindings (binding_id, account_id, connection_id, role, self_identity)"
                " VALUES (?,?,?,?,?)"
                " ON CONFLICT(binding_id) DO UPDATE SET account_id=excluded.account_id,"
                " connection_id=excluded.connection_id, role=excluded.role,"
                " self_identity=excluded.self_identity",
                (binding.binding_id, binding.account_id, binding.connection_id,
                 binding.role, identity_json),
            )
            self._conn.commit()

    def get_binding(self, binding_id: str) -> Optional[AccountBinding]:
        with self._lock:
            row = self._conn.execute(
                "SELECT binding_id, account_id, connection_id, role, self_identity"
                " FROM bindings WHERE binding_id=?",
                (binding_id,),
            ).fetchone()
            return _row_to_binding(row) if row else None

    def list_bindings(self, account_id: str) -> List[AccountBinding]:
        """列出某账号下的全部绑定（含 self_identity 反序列化）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT binding_id, account_id, connection_id, role, self_identity"
                " FROM bindings WHERE account_id=? ORDER BY binding_id",
                (account_id,),
            ).fetchall()
            return [_row_to_binding(row) for row in rows]

    def get_binding_by_self(self, platform: str, user_id: str) -> Optional[AccountBinding]:
        """按网关上报的 self_identity 反查绑定（OB12 self / OB11 get_login_info 场景）。

        Python 侧过滤：避免依赖 SQLite JSON1 扩展，且对损坏 JSON 行容错跳过。
        若没有已持久化身份的匹配，且恰好存在唯一一条未填身份的 active reverse_ws
        绑定（WebUI 向导新建连接的默认形态），则把本次识别到的身份回填到该绑定
        （并刷新连接状态），避免向导创建的连接永远 unbound。[CODE]
        """
        if not platform or not user_id:
            return None
        uid_text = str(user_id)
        with self._lock:
            rows = self._conn.execute(
                "SELECT binding_id, account_id, connection_id, role, self_identity"
                " FROM bindings"
            ).fetchall()
            for row in rows:
                binding = _row_to_binding(row)
                identity = binding.self_identity
                if str(identity.get("platform", "")) == platform \
                        and str(identity.get("user_id", "")) == uid_text:
                    return binding
            candidates = self._conn.execute(
                "SELECT b.binding_id, b.account_id, b.connection_id, b.role, b.self_identity"
                " FROM bindings b"
                " JOIN connections c ON c.connection_id = b.connection_id"
                " JOIN accounts a ON a.account_id = b.account_id"
                " WHERE c.transport='reverse_ws' AND a.platform_id=? AND a.status='active'",
                (platform,),
            ).fetchall()
            blank = []
            for row in candidates:
                parsed = _blank_identity_payload(row["self_identity"])
                if parsed is not None:
                    blank.append((row, parsed))
            if len(blank) != 1:
                return None
            row, existing = blank[0]
            identity = dict(existing)
            identity["platform"] = platform
            identity["user_id"] = uid_text
            try:
                identity_json = json.dumps(identity, ensure_ascii=False)
            except (TypeError, ValueError):
                return None
            now = _now()
            self._conn.execute(
                "UPDATE bindings SET self_identity=? WHERE binding_id=?",
                (identity_json, row["binding_id"]),
            )
            self._conn.execute(
                "UPDATE connections SET status='online', updated_at=? WHERE connection_id=?"
                " AND status!='disabled'",
                (now, row["connection_id"]),
            )
            self._conn.commit()
            logger.info(
                "身份仓库: 向导空身份绑定已回填 account=%s connection=%s platform=%s user_id=%s",
                row["account_id"], row["connection_id"], platform, uid_text)
            return AccountBinding(
                binding_id=row["binding_id"],
                account_id=row["account_id"],
                connection_id=row["connection_id"],
                role=row["role"],
                self_identity=identity,
            )

    # ---------- 删除（公开接口，供迁移回滚/卸载流使用；级联只删自身子表） ----------
    def delete_binding(self, binding_id: str) -> bool:
        """按 id 删除绑定；不存在返回 False。"""
        with self._lock:
            cur = self._conn.execute("DELETE FROM bindings WHERE binding_id=?", (binding_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def delete_connection(self, connection_id: str, *, cascade_bindings: bool = True) -> bool:
        """删除连接记录；cascade_bindings=True 时一并删除引用它的绑定（防孤儿）。

        不删 config_store 的 connection_params（属配置库职责，由调用方处理）。
        """
        with self._lock:
            if cascade_bindings:
                self._conn.execute("DELETE FROM bindings WHERE connection_id=?", (connection_id,))
            cur = self._conn.execute("DELETE FROM connections WHERE connection_id=?", (connection_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def delete_account(self, account_id: str, *, cascade_bindings: bool = True) -> bool:
        """删除账号记录；cascade_bindings=True 时一并删除它的绑定。

        内置软件记录（platforms）不随账号删除；config_store 的账号作用域值与凭据引用
        属配置库/凭据库职责，由调用方处理。
        """
        with self._lock:
            if cascade_bindings:
                self._conn.execute("DELETE FROM bindings WHERE account_id=?", (account_id,))
            cur = self._conn.execute("DELETE FROM accounts WHERE account_id=?", (account_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass
