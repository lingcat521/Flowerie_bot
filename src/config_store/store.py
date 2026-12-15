"""配置库：类型化配置的 SQLite 持久化（design.md §2）。

五张表：
- config_keys(key PK, scope_kind, value_type, default_value, inheritable, effective_mode, validation, source, description)
- config_values(scope_kind, scope_id, key, value, revision, updated_at, updated_by) PK(scope_kind, scope_id, key)
- config_audit(id PK, scope_kind, scope_id, key, old_value, new_value, revision, actor, at) —— 每次写追加
- connection_params(connection_id, key, value, revision) PK(connection_id, key) —— 连接参数独立表，不参与继承
- migration_state(version PK, applied_at, notes) —— 迁移完成标记

取值优先级（仅 inheritable=true 的键）在 resolution.py 实现：会话 > 账号 > 软件 > 全局 > 内置默认。
并发编辑用 revision 检出冲突（写时带 expect_revision，不匹配抛 ConfigConflictError）。
导出为脱敏 TOML（键名含 KEY/SECRET/TOKEN/PASSWORD 的值导出为 "<redacted>"）；导入用 tomllib 解析
并复用类型校验，支持 dry_run 预览。TOML 序列化为手写实现（仅标准库）。

线程安全模式同 SettingsRepository（check_same_thread=False + RLock）。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import tomllib
from contextlib import contextmanager
from typing import Any, Iterable, Sequence

from .schema import (
    ALL_REGISTERED_KEYS,
    BUILTIN_KEY_MAP,
    SCOPE_GLOBAL,
    SOURCE_ENV_MANAGED,
    ConfigKey,
    normalize_value,
)

REDACTED = "<redacted>"
# 精确后缀：避免 DEEPSEEK_MAX_TOKENS / WEB_UI_TOKEN_TTL_SECONDS / AI_ALLOW_LOOPBACK_NO_KEY 等误判
_SECRET_SUFFIXES = ("_KEY", "_SECRET", "_TOKEN", "_PASSWORD")
_MIGRATION_VERSION = "config_store.v1"


class ConfigConflictError(Exception):
    """并发编辑冲突：写时携带的 expect_revision 与当前 revision 不匹配（对应 HTTP 409 语义）。"""


class EnvManagedError(Exception):
    """env_managed 键由启动环境管理，配置面板写入被拒绝。"""


def _encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _decode(raw: str) -> Any:
    return json.loads(raw)


_SECRET_MARKERS = ("KEY", "SECRET", "TOKEN", "PASSWORD")


def _is_secret_key(key: str) -> bool:
    upper = str(key or "").upper()
    meta = BUILTIN_KEY_MAP.get(str(key))
    if meta is not None:
        # 已登记内置键：按精确后缀 + 值类型判定，避免 *_MAX_TOKENS / *_NO_KEY 等误伤
        return meta.value_type == "str" and any(upper.endswith(s) for s in _SECRET_SUFFIXES)
    # 凭据引用参数（ws_token_ref / access_token_ref 等）只存 cref_* 引用，不是秘密
    if upper.endswith("_REF"):
        return False
    # 连接参数等未登记键：保留宽松标记匹配（如 token / password）
    return any(marker in upper for marker in _SECRET_MARKERS)


def is_secret_key(key: str) -> bool:
    """公共脱敏判断（WebUI/导出共用同一口径）。"""
    return _is_secret_key(key)


_EMBEDDED_SECRET_FIELDS = frozenset({
    "token", "password", "secret", "api_key", "apikey", "access_token",
    "refresh_token", "authorization", "credential", "credentials",
})
_EMBEDDED_SECRET_SUFFIXES = ("_token", "_secret", "_password", "_api_key", "_apikey")


def _redact_embedded(value: Any, *, in_auth: bool = False) -> Any:
    """递归脱敏可嵌套密钥的 JSON 结构（如 MCP_SERVERS 的 auth.*）。"""
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        for k, v in value.items():
            low = str(k).lower()
            child_auth = in_auth or low == "auth"
            sensitive = (
                low in _EMBEDDED_SECRET_FIELDS
                or low.endswith(_EMBEDDED_SECRET_SUFFIXES)
                or (child_auth and low == "value")
            )
            if sensitive and v not in (None, ""):
                out[k] = REDACTED
            else:
                out[k] = _redact_embedded(v, in_auth=child_auth)
        return out
    if isinstance(value, list):
        return [_redact_embedded(item, in_auth=in_auth) for item in value]
    return value


def _redact_for_key(key: str, value: Any) -> Any:
    """按配置键脱敏：secret 键整体替换；内嵌 JSON/结构中的 auth 字段逐项替换。"""
    if value is None:
        return None
    if _is_secret_key(key):
        return REDACTED
    if isinstance(value, str):
        text = value
        if key == "MCP_SERVERS":
            if not text.strip():
                return text
            try:
                parsed = json.loads(text)
            except (TypeError, ValueError):
                return REDACTED
            redacted = _redact_embedded(parsed)
            return text if redacted == parsed else json.dumps(redacted, ensure_ascii=False)
        stripped = text.lstrip()
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(text)
            except ValueError:
                return text
            if isinstance(parsed, (dict, list)):
                redacted = _redact_embedded(parsed)
                if redacted != parsed:
                    return json.dumps(redacted, ensure_ascii=False)
        return text
    if isinstance(value, (dict, list)):
        return _redact_embedded(value)
    return value


def redact_config_value(key: str, value: Any) -> Any:
    """公共结构化脱敏（WebUI 展示/导出/审计共用）：secret 键与 MCP_SERVERS 内嵌密钥均不泄漏。"""
    return _redact_for_key(key, value)


def _is_ref_value(value: Any) -> bool:
    return isinstance(value, str) and value.startswith("cref_")


def _audit_value_from_encoded(key: str, encoded: str | None) -> str | None:
    """审计列存储的是 JSON 编码串：secret/结构化敏感值脱敏后再编码。"""
    if encoded is None:
        return None
    if _is_secret_key(key):
        return _encode(REDACTED)
    try:
        native = _decode(encoded)
    except (TypeError, ValueError):
        return encoded
    redacted = _redact_for_key(key, native)
    return _encode(redacted)


def _audit_value_from_native(key: str, value: Any) -> str | None:
    if value is None:
        return None
    if _is_secret_key(key):
        return _encode(REDACTED)
    return _encode(_redact_for_key(key, value))


def _contains_redacted(value: Any) -> bool:
    """导入时判断值是否含脱敏占位（含 MCP_SERVERS 等 JSON 内嵌字段）。"""
    if isinstance(value, str):
        if value == REDACTED:
            return True
        stripped = value.strip()
        if stripped.startswith(("{", "[")):
            try:
                return _contains_redacted(json.loads(value))
            except ValueError:
                return False
        return False
    if isinstance(value, dict):
        return any(_contains_redacted(v) for v in value.values())
    if isinstance(value, list):
        return any(_contains_redacted(v) for v in value)
    return False


def _toml_string(text: str) -> str:
    return json.dumps(text, ensure_ascii=False).replace("\x7f", "\\u007f")


def _toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else _toml_string(key)


def _toml_value(value: Any) -> str:
    """把原生 Python 值序列化为 TOML 标量/数组/内联表（手写实现，仅标准库）。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return _toml_string(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        body = ", ".join(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in value.items())
        return "{" + body + "}"
    if value is None:
        return '""'
    return _toml_string(str(value))


class ConfigStore:
    """类型化配置库（data/config_store.db，WAL）。"""

    def __init__(self, db_path: str, *, auto_register: bool = True):
        dirname = os.path.dirname(db_path)
        if dirname:
            os.makedirs(dirname, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        self._pragma()
        if auto_register:
            self.register_keys(ALL_REGISTERED_KEYS)

    @contextmanager
    def _transaction(self, *, write: bool):
        """同一次导入共用事务；修改前先取得 SQLite 写锁，再读取版本。"""
        with self._lock:
            if self._conn.in_transaction:
                yield
                return
            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield

    @contextmanager
    def transaction(self, *, write: bool = True):
        """公开事务上下文：内部写方法复用同一事务，异常时整体回滚（含审计）。"""
        with self._transaction(write=write):
            yield

    def _pragma(self) -> None:
        with self._lock:
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA busy_timeout=5000")
            except sqlite3.Error:
                pass

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS config_keys (
                key TEXT PRIMARY KEY,
                scope_kind TEXT NOT NULL,
                value_type TEXT NOT NULL,
                default_value TEXT NOT NULL DEFAULT '',
                inheritable INTEGER NOT NULL DEFAULT 1,
                effective_mode TEXT NOT NULL DEFAULT 'immediate',
                validation TEXT NOT NULL DEFAULT '{}',
                source TEXT NOT NULL DEFAULT 'builtin',
                description TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS config_values (
                scope_kind TEXT NOT NULL,
                scope_id TEXT NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                revision INTEGER NOT NULL,
                updated_at REAL NOT NULL,
                updated_by TEXT NOT NULL,
                PRIMARY KEY (scope_kind, scope_id, key)
            );
            CREATE INDEX IF NOT EXISTS idx_config_values_key ON config_values(key);
            CREATE TABLE IF NOT EXISTS config_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope_kind TEXT NOT NULL,
                scope_id TEXT NOT NULL,
                key TEXT NOT NULL,
                old_value TEXT,
                new_value TEXT,
                revision INTEGER NOT NULL,
                actor TEXT NOT NULL,
                at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS connection_params (
                connection_id TEXT NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                revision INTEGER NOT NULL,
                PRIMARY KEY (connection_id, key)
            );
            CREATE TABLE IF NOT EXISTS migration_state (
                version TEXT PRIMARY KEY,
                applied_at REAL NOT NULL,
                notes TEXT NOT NULL DEFAULT ''
            );
            """)
            self._conn.commit()

    # ---------- 键注册 ----------
    def register_keys(self, keys: Iterable[ConfigKey]) -> int:
        """注册配置键（幂等）：已存在的键更新元数据，不触碰已写入的取值。返回注册条数。"""
        rows = []
        for meta in keys:
            validation = dict(meta.validation)
            validation.setdefault("type", meta.value_type)
            rows.append((
                meta.key, meta.scope_kind, meta.value_type, _encode(meta.default_value),
                1 if meta.inheritable else 0, meta.effective_mode,
                json.dumps(validation, ensure_ascii=False), meta.source, meta.description,
            ))
        if not rows:
            return 0
        with self._lock, self._conn:
            self._conn.executemany(
                "INSERT INTO config_keys (key, scope_kind, value_type, default_value, inheritable,"
                " effective_mode, validation, source, description)"
                " VALUES (?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET scope_kind=excluded.scope_kind,"
                " value_type=excluded.value_type, default_value=excluded.default_value,"
                " inheritable=excluded.inheritable, effective_mode=excluded.effective_mode,"
                " validation=excluded.validation, source=excluded.source,"
                " description=excluded.description",
                rows,
            )
        return len(rows)

    def get_key_meta(self, key: str) -> ConfigKey | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT key, scope_kind, value_type, default_value, inheritable, effective_mode,"
                " validation, source, description FROM config_keys WHERE key=?",
                (key,),
            ).fetchone()
            if row is None:
                return None
            return ConfigKey(
                key=row["key"],
                scope_kind=row["scope_kind"],
                value_type=row["value_type"],
                default_value=_decode(row["default_value"]),
                inheritable=bool(row["inheritable"]),
                effective_mode=row["effective_mode"],
                validation=json.loads(row["validation"]),
                source=row["source"],
                description=row["description"],
            )

    def list_keys(self, source: str | None = None) -> list[ConfigKey]:
        with self._lock:
            if source is None:
                rows = self._conn.execute(
                    "SELECT key FROM config_keys ORDER BY key").fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT key FROM config_keys WHERE source=? ORDER BY key", (source,)).fetchall()
            return [meta for meta in (self.get_key_meta(r["key"]) for r in rows) if meta]

    def _require_key(self, key: str) -> ConfigKey:
        meta = BUILTIN_KEY_MAP.get(key) or self.get_key_meta(key)
        if meta is None:
            raise KeyError(f"未知配置键: {key}")
        return meta

    # ---------- 作用域工具 ----------
    @staticmethod
    def _norm_scope(scope_kind: str, scope_id: str | None) -> tuple[str, str]:
        if scope_kind not in ("global", "platform", "account", "conversation"):
            raise ValueError(f"未知作用域种类: {scope_kind!r}")
        sid = scope_id or ""
        if scope_kind == SCOPE_GLOBAL and sid:
            raise ValueError("global 作用域的 scope_id 必须为空字符串")
        return scope_kind, sid

    def _current_revision(self, scope_kind: str, scope_id: str, key: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT revision FROM config_values WHERE scope_kind=? AND scope_id=? AND key=?",
                (scope_kind, scope_id, key),
            ).fetchone()
            return row["revision"] if row else 0

    # ---------- 取值 ----------
    def get(self, scope_kind: str, scope_id: str | None, key: str) -> Any:
        """读取某作用域下已写入的取值（不继承）；未写入返回 None。"""
        kind, sid = self._norm_scope(scope_kind, scope_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM config_values WHERE scope_kind=? AND scope_id=? AND key=?",
                (kind, sid, key),
            ).fetchone()
            return _decode(row["value"]) if row else None

    def get_with_revision(self, scope_kind: str, scope_id: str | None, key: str) -> tuple[Any, int] | None:
        kind, sid = self._norm_scope(scope_kind, scope_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT value, revision FROM config_values WHERE scope_kind=? AND scope_id=? AND key=?",
                (kind, sid, key),
            ).fetchone()
            return (_decode(row["value"]), row["revision"]) if row else None

    def get_revision(self, scope_kind: str, scope_id: str | None, key: str) -> int:
        """当前 revision（未写入为 0）。"""
        kind, sid = self._norm_scope(scope_kind, scope_id)
        return self._current_revision(kind, sid, key)

    def list_scope_values(self, scope_kind: str, scope_id: str | None) -> dict[str, Any]:
        """列出某作用域下已写入的全部取值（键 -> 原生值）。"""
        kind, sid = self._norm_scope(scope_kind, scope_id)
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, value FROM config_values WHERE scope_kind=? AND scope_id=? ORDER BY key",
                (kind, sid),
            ).fetchall()
            return {row["key"]: _decode(row["value"]) for row in rows}

    # ---------- 写值 ----------
    def set(self, scope_kind: str, scope_id: str | None, key: str, value: Any,
            *, expect_revision: int | None = None, actor: str = "system") -> int:
        """写入一个配置值（config_values + config_audit，一次事务提交）。

        - expect_revision 非 None 时须等于当前 revision，否则抛 ConfigConflictError。
        - source=env_managed 的键写拒绝抛 EnvManagedError。
        - 取值非法抛 ValueError；未知键抛 KeyError。
        返回写入后的 revision。
        """
        kind, sid = self._norm_scope(scope_kind, scope_id)
        meta = self._require_key(key)
        if meta.source == SOURCE_ENV_MANAGED:
            raise EnvManagedError(f"{key} 由启动环境管理（env_managed），面板只读，写入被拒绝")
        encoded = _encode(normalize_value(meta, value))
        with self._transaction(write=True):
            current = self._current_revision(kind, sid, key)
            if expect_revision is not None and expect_revision != current:
                raise ConfigConflictError(
                    f"{key} 已被他人修改：期望 revision {expect_revision}，当前 {current}（请刷新后重试）")
            old_row = self._conn.execute(
                "SELECT value FROM config_values WHERE scope_kind=? AND scope_id=? AND key=?",
                (kind, sid, key),
            ).fetchone()
            new_revision = current + 1
            now = time.time()
            self._conn.execute(
                "INSERT INTO config_values (scope_kind, scope_id, key, value, revision,"
                " updated_at, updated_by) VALUES (?,?,?,?,?,?,?)"
                " ON CONFLICT(scope_kind, scope_id, key) DO UPDATE SET value=excluded.value,"
                " revision=excluded.revision, updated_at=excluded.updated_at,"
                " updated_by=excluded.updated_by",
                (kind, sid, key, encoded, new_revision, now, actor),
            )
            audit_old = _audit_value_from_encoded(key, old_row["value"] if old_row else None)
            audit_new = _audit_value_from_encoded(key, encoded)
            self._conn.execute(
                "INSERT INTO config_audit (scope_kind, scope_id, key, old_value, new_value,"
                " revision, actor, at) VALUES (?,?,?,?,?,?,?,?)",
                (kind, sid, key, audit_old, audit_new,
                 new_revision, actor, now),
            )
            return new_revision

    def delete(self, scope_kind: str, scope_id: str | None, key: str,
               *, expect_revision: int | None = None, actor: str = "system") -> bool:
        """删除某作用域下的取值（回落到更粗作用域/默认值）；同样追加审计。"""
        kind, sid = self._norm_scope(scope_kind, scope_id)
        meta = self._require_key(key)
        if meta.source == SOURCE_ENV_MANAGED:
            raise EnvManagedError(f"{key} 由启动环境管理（env_managed），面板只读，删除被拒绝")
        with self._transaction(write=True):
            current = self._current_revision(kind, sid, key)
            if expect_revision is not None and expect_revision != current:
                raise ConfigConflictError(
                    f"{key} 已被他人修改：期望 revision {expect_revision}，当前 {current}（请刷新后重试）")
            old_row = self._conn.execute(
                "SELECT value FROM config_values WHERE scope_kind=? AND scope_id=? AND key=?",
                (kind, sid, key),
            ).fetchone()
            if old_row is None:
                return False
            self._conn.execute(
                "DELETE FROM config_values WHERE scope_kind=? AND scope_id=? AND key=?",
                (kind, sid, key),
            )
            audit_old = _audit_value_from_encoded(key, old_row["value"])
            self._conn.execute(
                "INSERT INTO config_audit (scope_kind, scope_id, key, old_value, new_value,"
                " revision, actor, at) VALUES (?,?,?,?,?,?,?,?)",
                (kind, sid, key, audit_old, None, current + 1, actor, time.time()),
            )
            return True

    # ---------- 批量写 ----------
    def batch_set(self, items: Sequence[dict], dry_run: bool = False,
                  default_actor: str = "system") -> list[dict]:
        """批量写配置：先逐条校验并生成预览，dry_run 只校验不落盘；非 dry_run 全部成功才落盘。

        items 为 dict 序列，字段：scope_kind / scope_id / key / value，
        可选 expect_revision / actor。预览条目字段：
        {"scope_kind", "scope_id", "key", "old", "new", "revision", "ok", "error", "skipped"}
        """
        entries: list[dict] = []
        previous: dict[tuple[str, str, str], tuple[Any, int]] = {}
        with self._transaction(write=not dry_run):
            for item in items:
                kind_raw = item.get("scope_kind")
                sid_raw = item.get("scope_id")
                key = item.get("key")
                value = item.get("value")
                expect = item.get("expect_revision")
                entry: dict[str, Any] = {
                    "scope_kind": kind_raw, "scope_id": sid_raw, "key": key,
                    "old": None, "new": None, "revision": None,
                    "ok": False, "error": None, "skipped": False,
                    "actor": item.get("actor") or default_actor,
                }
                entries.append(entry)
                try:
                    kind, sid = self._norm_scope(kind_raw, sid_raw)
                except ValueError as exc:
                    entry["error"] = str(exc)
                    continue
                entry["scope_kind"], entry["scope_id"] = kind, sid
                meta = BUILTIN_KEY_MAP.get(key) or self.get_key_meta(key)
                if meta is None:
                    entry["error"] = f"未知配置键: {key}"
                    continue
                if meta.source == SOURCE_ENV_MANAGED:
                    entry["error"] = f"{key} 由启动环境管理（env_managed），面板只读，写入被拒绝"
                    continue
                try:
                    normalized = normalize_value(meta, value)
                except ValueError as exc:
                    entry["error"] = str(exc)
                    continue
                target = kind, sid, key
                prior = previous.get(target)
                if prior is None:
                    prior = self.get_with_revision(kind, sid, key)
                old, current = prior or (None, 0)
                if expect is not None and expect != current:
                    entry["error"] = (
                        f"{key} 已被他人修改：期望 revision {expect}，当前 {current}（请刷新后重试）")
                    continue
                entry["old"] = old
                entry["new"] = normalized
                entry["revision"] = current + 1
                entry["ok"] = True
                previous[target] = normalized, current + 1
            if dry_run or any(not e["ok"] for e in entries):
                return entries
            now = time.time()
            for entry in entries:
                kind, sid, key = entry["scope_kind"], entry["scope_id"], entry["key"]
                encoded = _encode(entry["new"])
                self._conn.execute(
                    "INSERT INTO config_values (scope_kind, scope_id, key, value, revision,"
                    " updated_at, updated_by) VALUES (?,?,?,?,?,?,?)"
                    " ON CONFLICT(scope_kind, scope_id, key) DO UPDATE SET value=excluded.value,"
                    " revision=excluded.revision, updated_at=excluded.updated_at,"
                    " updated_by=excluded.updated_by",
                    (kind, sid, key, encoded, entry["revision"], now,
                     entry["actor"]),
                )
                audit_old = _audit_value_from_native(key, entry["old"])
                audit_new = _audit_value_from_native(key, entry["new"])
                self._conn.execute(
                    "INSERT INTO config_audit (scope_kind, scope_id, key, old_value, new_value,"
                    " revision, actor, at) VALUES (?,?,?,?,?,?,?,?)",
                    (kind, sid, key, audit_old, audit_new, entry["revision"], entry["actor"], now),
                )
            return entries

    def audit_log(self, key: str | None = None, limit: int = 100) -> list[dict]:
        """读取审计记录（新到旧）。"""
        with self._lock:
            if key is None:
                rows = self._conn.execute(
                    "SELECT id, scope_kind, scope_id, key, old_value, new_value, revision, actor, at"
                    " FROM config_audit ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT id, scope_kind, scope_id, key, old_value, new_value, revision, actor, at"
                    " FROM config_audit WHERE key=? ORDER BY id DESC LIMIT ?",
                    (key, limit),
                ).fetchall()
            def _view(key: str, raw: str | None) -> Any:
                if raw is None:
                    return None
                value = _decode(raw)
                return _redact_for_key(key, value) if value is not None else None

            return [{
                "id": row["id"], "scope_kind": row["scope_kind"], "scope_id": row["scope_id"],
                "key": row["key"],
                "old_value": _view(row["key"], row["old_value"]) if row["old_value"] is not None else None,
                "new_value": _view(row["key"], row["new_value"]) if row["new_value"] else None,
                "revision": row["revision"], "actor": row["actor"], "at": row["at"],
            } for row in rows]

    # ---------- 连接参数（独立表，不参与继承） ----------
    def set_connection_param(self, connection_id: str, key: str, value: str,
                             *, expect_revision: int | None = None) -> int:
        if not isinstance(value, str):
            raise TypeError("连接参数的值必须是字符串（url/token 引用等）")
        with self._transaction(write=True):
            row = self._conn.execute(
                "SELECT revision FROM connection_params WHERE connection_id=? AND key=?",
                (connection_id, key),
            ).fetchone()
            current = row["revision"] if row else 0
            if expect_revision is not None and expect_revision != current:
                raise ConfigConflictError(
                    f"连接参数 {connection_id}/{key} 已被他人修改：期望 revision {expect_revision}，"
                    f"当前 {current}")
            new_revision = current + 1
            self._conn.execute(
                "INSERT INTO connection_params (connection_id, key, value, revision)"
                " VALUES (?,?,?,?)"
                " ON CONFLICT(connection_id, key) DO UPDATE SET value=excluded.value,"
                " revision=excluded.revision",
                (connection_id, key, value, new_revision),
            )
            return new_revision

    def get_connection_param(self, connection_id: str, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM connection_params WHERE connection_id=? AND key=?",
                (connection_id, key),
            ).fetchone()
            return row["value"] if row else None

    def delete_connection_param(self, connection_id: str, key: str) -> bool:
        with self._transaction(write=True):
            cur = self._conn.execute(
                "DELETE FROM connection_params WHERE connection_id=? AND key=?",
                (connection_id, key),
            )
            return cur.rowcount > 0

    def list_connection_params(self, connection_id: str) -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, value FROM connection_params WHERE connection_id=? ORDER BY key",
                (connection_id,),
            ).fetchall()
            return {row["key"]: row["value"] for row in rows}

    # ---------- 迁移标记 ----------
    def applied_migrations(self) -> set[str]:
        with self._lock:
            rows = self._conn.execute("SELECT version FROM migration_state").fetchall()
            return {row["version"] for row in rows}

    def record_migration(self, version: str, notes: str = "") -> None:
        with self._transaction(write=True):
            self._conn.execute(
                "INSERT INTO migration_state (version, applied_at, notes) VALUES (?,?,?)"
                " ON CONFLICT(version) DO UPDATE SET applied_at=excluded.applied_at,"
                " notes=excluded.notes",
                (version, time.time(), notes),
            )

    # ---------- 导出 / 导入 ----------
    def export_toml(self, redact: bool = True) -> str:
        """导出为 TOML 文本。redact=True 时 secret 键与嵌套 auth 字段脱敏为 '<redacted>'。"""
        header = [
            "# Flowerie 配置导出（config_store）",
            "# 作用域节：[global] / [platform.<id>] / [account.<id>] / [conversation.<id>]"
            " / [connection_params.<id>]",
        ]
        if redact:
            header.append(f"# 敏感键与内嵌认证字段已脱敏为 '{REDACTED}'，导入时自动跳过；cref_ 引用原样保留")
        lines = list(header) + [""]

        def _dump_scope(section: str, kind: str, sid: str) -> None:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT key, value FROM config_values WHERE scope_kind=? AND scope_id=?"
                    " ORDER BY key",
                    (kind, sid),
                ).fetchall()
            if not rows:
                return
            lines.append(f"[{section}]")
            for row in rows:
                value = _decode(row["value"])
                if redact and _is_secret_key(row["key"]):
                    value = REDACTED
                else:
                    if redact:
                        value = _redact_for_key(row["key"], value)
                    meta = self.get_key_meta(row["key"])
                    if meta and meta.value_type == "json":
                        value = _encode(value)
                lines.append(f"{_toml_key(row['key'])} = {_toml_value(value)}")
            lines.append("")

        with self._transaction(write=False):
            _dump_scope("global", SCOPE_GLOBAL, "")
            for kind, prefix in (("platform", "platform."), ("account", "account."),
                                 ("conversation", "conversation.")):
                with self._lock:
                    sids = sorted({r["scope_id"] for r in self._conn.execute(
                        "SELECT scope_id FROM config_values WHERE scope_kind=?", (kind,))})
                for sid in sids:
                    _dump_scope(prefix + _toml_string(sid), kind, sid)
            with self._lock:
                conn_ids = sorted({r["connection_id"] for r in self._conn.execute(
                    "SELECT connection_id FROM connection_params")})
            for conn_id in conn_ids:
                params = self.list_connection_params(conn_id)
                if not params:
                    continue
                lines.append(f"[connection_params.{_toml_string(conn_id)}]")
                for key, value in params.items():
                    if redact and _is_secret_key(key) and not _is_ref_value(value):
                        value = REDACTED
                    lines.append(f"{_toml_key(key)} = {_toml_value(value)}")
                lines.append("")
        return "\n".join(lines).rstrip("\n") + "\n"

    def import_toml(self, text: str, dry_run: bool = False,
                    default_actor: str = "system") -> list[dict]:
        """解析 TOML 导入文本并复用类型校验；dry_run 只校验不落盘，返回与 batch_set 同结构的预览。

        顶层只接受配置节：global / platform.<id> / account.<id> / conversation.<id>
        / connection_params.<id>。值为 '<redacted>' 导回时跳过（不覆盖现有凭据）。
        """
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"导入文本不是合法 TOML: {exc}") from None
        items: list[dict] = []

        def fields(body: dict, *, connection: bool, prefix: str = ""):
            # 早期备份把点分键写为裸键，tomllib 会将它们展开成嵌套表。
            for part, value in body.items():
                key = prefix + part
                if isinstance(value, dict) and value and (connection or self.get_key_meta(key) is None):
                    yield from fields(value, connection=connection, prefix=key + ".")
                else:
                    yield key, value

        def _config_items(kind: str, sid: str, body: dict) -> None:
            for key, value in fields(body, connection=False):
                if _contains_redacted(value):
                    continue  # 脱敏值（含嵌套 auth）不回填，避免覆盖现有凭据
                items.append({
                    "scope_kind": kind, "scope_id": sid, "key": key,
                    "value": value, "actor": default_actor,
                })

        for section, body in data.items():
            if not isinstance(body, dict):
                raise ValueError(f"配置节 {section!r} 必须是键值表")
            if section == SCOPE_GLOBAL:
                _config_items(SCOPE_GLOBAL, "", body)
            elif section in ("platform", "account", "conversation"):
                for sid, sub in body.items():
                    if not isinstance(sub, dict):
                        raise ValueError(f"配置节 {section!r} 下的 {sid!r} 必须是键值表")
                    _config_items(section, sid, sub)
            elif section == "connection_params":
                for conn_id, sub in body.items():
                    if not isinstance(sub, dict):
                        raise ValueError(f"connection_params 下的 {conn_id!r} 必须是键值表")
                    for key, value in fields(sub, connection=True):
                        if _contains_redacted(value):
                            continue
                        if isinstance(value, bool):
                            value = "true" if value else "false"
                        elif not isinstance(value, str):
                            value = str(value)
                        items.append({
                            "scope_kind": "connection_params", "scope_id": conn_id,
                            "key": key, "value": value, "actor": default_actor,
                            "_connection": True,
                        })
            else:
                raise ValueError(f"未知配置节: {section!r}")
        # 连接参数条目必须从 batch_set 的输入里**剔除**：batch_set 对未知
        # scope_kind（含 connection_params）判 ok=False 且 all-or-nothing，
        # 混入会让全部配置值静默不落盘（w8-stage6 缺陷 B，xfail 守护）。
        # 单遍分拣：pop 会破坏标记，不能先 pop 再按标记过滤。
        connection_items, config_items = [], []
        for item in items:
            if item.pop("_connection", False):
                connection_items.append(item)
            else:
                config_items.append(item)
        with self._transaction(write=not dry_run):
            preview = self.batch_set(config_items, dry_run=dry_run, default_actor=default_actor)
            config_ok = all(entry["ok"] for entry in preview)
            apply_connections = not dry_run and config_ok
            for item in connection_items:
                entry: dict[str, Any] = {
                    "scope_kind": "connection_params", "scope_id": item["scope_id"],
                    "key": item["key"], "old": None, "new": item["value"],
                    "revision": None, "ok": False, "error": None, "skipped": False,
                }
                entry["old"] = self.get_connection_param(item["scope_id"], item["key"])
                if self._credential_ref_missing(item["value"]):
                    entry["error"] = f"凭据引用不存在: {item['value']}"
                    entry["skipped"] = True
                elif not config_ok:
                    entry["error"] = "配置项校验失败，连接参数未写入"
                    entry["skipped"] = True
                elif dry_run:
                    entry["ok"] = True
                else:
                    entry["revision"] = self.set_connection_param(
                        item["scope_id"], item["key"], item["value"])
                    entry["ok"] = True
                preview.append(entry)
        return preview

    def _credential_ref_missing(self, value: str) -> bool:
        if not _is_ref_value(value):
            return False
        with self._lock:
            has_table = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='credential_refs'"
            ).fetchone()
            if not has_table:
                return False  # 凭据库尚未建立时无法校验（如全新机器导回）
            found = self._conn.execute(
                "SELECT 1 FROM credential_refs WHERE ref_id=?", (value,)
            ).fetchone()
            return found is None

    # ---------- 生命周期 ----------
    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass

    def __enter__(self) -> ConfigStore:
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()
