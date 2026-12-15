"""应用部署状态模型与 ``apps.db`` 存储层（需求 §6.4 第 3/4 条的事务底座）。

本模块只做两件事：

1. 领域模型 ``Deployment`` / 可序列化持久形式 ``AppDeploymentRecord``；
2. 独立 SQLite 库（默认 ``data/apps.db``，路径经构造参数注入）的表结构与 CRUD。

硬约束（来自 docs/3.0/design.md §0 与任务卡）：

- **绝不改既有库的 schema**：本库是独立文件，与 ``settings.db`` / ``config_store.db``
  完全隔离；对 ``settings.db`` 只以只读连接读 ``plugin_kv`` 归属行（见 app_deploy.py）。
- 事务真实使用：``transaction()`` 上下文以 ``BEGIN IMMEDIATE`` 开启，成功 ``commit``、
  异常 ``rollback``，不存在假事务。
- 所有写操作幂等：主键冲突走 upsert，重复执行结果一致。

状态机（文字转换图，引擎层 app_deploy.py 驱动）::

    (build_plan) ──prepare_switch──> candidate ──activate──> active
                                        │                     │
                                        │                  新修订 activate
                                        ▼                     ▼
                                     failed              rolled_back(旧修订)
                                        △                     │
                                        └──rollback(候选失败)──┘
                                     rolled_back(当前修订) ──rollback──> active(旧修订再激活)

证据等级：[CODE] 单元测试覆盖（tests/test_app_deploy.py）；真机部署/升级回归属
发布验收条件 6，需真机环境，此处不 FAKE PASS。
"""
from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

__all__ = [
    "DEPLOYMENT_STATUSES",
    "OP_STATUSES",
    "Deployment",
    "AppDeploymentRecord",
    "AppDeploymentStore",
    "new_deployment_id",
    "new_op_id",
]

DEPLOYMENT_STATUSES = ("candidate", "active", "failed", "rolled_back")
OP_STATUSES = ("pending", "done", "failed")
OP_KINDS = ("activate", "rollback")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS deployments (
    deployment_id     TEXT PRIMARY KEY,          -- "deploy_" + 8 hex，全库唯一
    app_id            TEXT NOT NULL,             -- 应用 ID（flowerie.app.json 的 id）
    revision          INTEGER NOT NULL,          -- 激活的修订号，从 1 起
    status            TEXT NOT NULL,             -- candidate|active|failed|rolled_back
    component_versions TEXT NOT NULL,            -- JSON {component_id: version}
    data_version      INTEGER NOT NULL DEFAULT 1,-- 应用数据格式版本
    activated_at      REAL,                      -- 激活时间戳（status=active 时有义）
    superseded_at     REAL,                      -- 被取代时间戳
    failure_reason    TEXT NOT NULL DEFAULT '',  -- 失败/回退原因
    created_at        REAL NOT NULL,
    updated_at        REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_deployments_app ON deployments(app_id, revision);

CREATE TABLE IF NOT EXISTS bindings (
    deployment_id      TEXT NOT NULL,            -- 归属部署
    alias              TEXT NOT NULL,            -- 消费侧调用别名（如 "layout"）
    service            TEXT NOT NULL,            -- 服务名（如 flowerie.journal.layout）
    provider_component TEXT NOT NULL,            -- 提供方组件
    consumer_component TEXT NOT NULL,            -- 消费方组件
    major              INTEGER NOT NULL,         -- 服务主版本
    -- 协议唯一键是 (consumer, alias)：不同 consumer 允许复用同一 alias
    PRIMARY KEY (deployment_id, consumer_component, alias)
);

CREATE TABLE IF NOT EXISTS app_permissions (
    deployment_id TEXT NOT NULL,                 -- 归属部署
    component     TEXT NOT NULL,                 -- 声明权限的组件
    permission    TEXT NOT NULL,                 -- 权限名（manifest.permissions 条目）
    PRIMARY KEY (deployment_id, component, permission)
);

CREATE TABLE IF NOT EXISTS ops_log (
    op_id         TEXT PRIMARY KEY,              -- "op_" + 12 hex
    deployment_id TEXT NOT NULL,
    kind          TEXT NOT NULL,                 -- activate|rollback
    attempts      INTEGER NOT NULL DEFAULT 0,    -- 可重试的尝试计数
    status        TEXT NOT NULL,                 -- pending|done|failed
    reason        TEXT NOT NULL DEFAULT '',
    detail        TEXT NOT NULL DEFAULT '{}',    -- JSON：受影响写入、已发消息等
    at            REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ops_deploy ON ops_log(deployment_id, at);
"""


def new_deployment_id() -> str:
    """生成部署 ID："deploy_" + 8 位 hex（secrets，全库唯一）。"""
    return "deploy_" + secrets.token_hex(4)


def new_op_id() -> str:
    """生成操作记录 ID："op_" + 12 位 hex。"""
    return "op_" + secrets.token_hex(6)


@dataclass
class Deployment:
    """一次应用部署的领域状态（§6.4 第 3 条「整组激活」的状态机载体）。

    - ``revision``：激活的修订号，从 1 起，每次成功 activate 递增；
    - ``status``：candidate（候选已就绪）/ active（宿主只向该修订放行）/
      failed（候选握手/健康检查失败）/ rolled_back（被更新或回退取代）；
    - ``data_version``：应用数据格式版本，激活时写大则回退需显式开关（§6.4 第 4 条）。
    """

    deployment_id: str
    app_id: str
    revision: int
    status: str = "candidate"
    component_versions: dict = field(default_factory=dict)
    data_version: int = 1
    activated_at: float | None = None
    superseded_at: float | None = None
    failure_reason: str = ""

    def __post_init__(self) -> None:
        if self.status not in DEPLOYMENT_STATUSES:
            raise ValueError(f"非法部署状态: {self.status!r}（允许 {DEPLOYMENT_STATUSES}）")
        if self.revision < 1:
            raise ValueError(f"修订号必须 >= 1，当前 {self.revision}")
        if not isinstance(self.component_versions, dict):
            raise ValueError("component_versions 必须是 dict")

    def to_dict(self) -> dict:
        return {
            "deployment_id": self.deployment_id,
            "app_id": self.app_id,
            "revision": self.revision,
            "status": self.status,
            "component_versions": dict(self.component_versions),
            "data_version": self.data_version,
            "activated_at": self.activated_at,
            "superseded_at": self.superseded_at,
            "failure_reason": self.failure_reason,
        }

    @classmethod
    def from_dict(cls, data: dict) -> Deployment:
        return cls(
            deployment_id=data["deployment_id"],
            app_id=data["app_id"],
            revision=int(data["revision"]),
            status=data.get("status", "candidate"),
            component_versions=dict(data.get("component_versions") or {}),
            data_version=int(data.get("data_version", 1)),
            activated_at=data.get("activated_at"),
            superseded_at=data.get("superseded_at"),
            failure_reason=data.get("failure_reason", ""),
        )


@dataclass
class AppDeploymentRecord:
    """``Deployment`` 的可序列化持久形式（``deployments`` 表一行 ↔ dict）。

    在领域模型之上附加 ``created_at`` / ``updated_at`` 两个库内审计字段，
    ``to_dict`` / ``from_dict`` 保证整条记录可以无损往返（导出、预览、传输用）。
    """

    deployment_id: str
    app_id: str
    revision: int
    status: str
    component_versions: dict
    data_version: int = 1
    activated_at: float | None = None
    superseded_at: float | None = None
    failure_reason: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict:
        return {
            "deployment_id": self.deployment_id,
            "app_id": self.app_id,
            "revision": self.revision,
            "status": self.status,
            "component_versions": dict(self.component_versions),
            "data_version": self.data_version,
            "activated_at": self.activated_at,
            "superseded_at": self.superseded_at,
            "failure_reason": self.failure_reason,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> AppDeploymentRecord:
        return cls(
            deployment_id=data["deployment_id"],
            app_id=data["app_id"],
            revision=int(data["revision"]),
            status=data["status"],
            component_versions=dict(data.get("component_versions") or {}),
            data_version=int(data.get("data_version", 1)),
            activated_at=data.get("activated_at"),
            superseded_at=data.get("superseded_at"),
            failure_reason=data.get("failure_reason", ""),
            created_at=float(data.get("created_at", 0.0)),
            updated_at=float(data.get("updated_at", 0.0)),
        )

    @classmethod
    def from_deployment(cls, dep: Deployment, now: float, *, created_at: float | None = None) -> AppDeploymentRecord:
        return cls(
            **dep.to_dict(),
            created_at=created_at if created_at is not None else now,
            updated_at=now,
        )

    def to_deployment(self) -> Deployment:
        return Deployment.from_dict({k: v for k, v in self.to_dict().items()
                                     if k not in ("created_at", "updated_at")})


def _row_to_record(row: sqlite3.Row) -> AppDeploymentRecord:
    return AppDeploymentRecord(
        deployment_id=row["deployment_id"],
        app_id=row["app_id"],
        revision=int(row["revision"]),
        status=row["status"],
        component_versions=json.loads(row["component_versions"]),
        data_version=int(row["data_version"]),
        activated_at=row["activated_at"],
        superseded_at=row["superseded_at"],
        failure_reason=row["failure_reason"] or "",
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
    )


class AppDeploymentStore:
    """``apps.db`` 的存储层：建库建表（幂等）+ 部署/绑定/权限/操作记录 CRUD。

    所有变更方法接受可选的 ``conn``：传入时加入调用方的事务（``transaction()``
    上下文内），不传入则使用内部连接并立即提交。读取方法一律只读。
    """

    def __init__(self, db_path: str, *, clock: Callable[[], float] = time.time):
        self.db_path = str(db_path)
        self._clock = clock
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.commit()
            self._migrate_bindings_schema()

    def _migrate_bindings_schema(self) -> None:
        """旧库 bindings 主键为 (deployment_id, alias)；迁移为 (deployment_id, consumer, alias)。"""
        cols = self._conn.execute("PRAGMA table_info(bindings)").fetchall()
        pk_cols = [c["name"] for c in sorted(cols, key=lambda x: int(x["pk"])) if int(c["pk"] or 0)]
        if pk_cols == ["deployment_id", "consumer_component", "alias"]:
            return
        self._conn.execute("ALTER TABLE bindings RENAME TO bindings_legacy")
        self._conn.execute("""
            CREATE TABLE bindings (
                deployment_id      TEXT NOT NULL,
                alias              TEXT NOT NULL,
                service            TEXT NOT NULL,
                provider_component TEXT NOT NULL,
                consumer_component TEXT NOT NULL,
                major              INTEGER NOT NULL,
                PRIMARY KEY (deployment_id, consumer_component, alias)
            )""")
        self._conn.execute(
            "INSERT OR IGNORE INTO bindings "
            "(deployment_id, alias, service, provider_component, consumer_component, major) "
            "SELECT deployment_id, alias, service, provider_component, consumer_component, major "
            "FROM bindings_legacy")
        self._conn.execute("DROP TABLE bindings_legacy")
        self._conn.commit()

    # ---------- 事务 ----------
    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """``BEGIN IMMEDIATE`` 显式事务：成功 commit，异常 rollback 并重抛。"""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except Exception:
                self._conn.rollback()
                raise
            else:
                self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def connection(self) -> sqlite3.Connection:
        """内部连接（供引擎在同一连接上驱动事务，避免多连接写锁竞争）。"""
        return self._conn

    # ---------- 部署记录 ----------
    def save_deployment(self, dep: Deployment, *, conn: sqlite3.Connection | None = None) -> None:
        """upsert 一条部署记录（幂等：重复写同 deployment_id 结果一致）。"""
        now = self._clock()
        c = conn or self._conn
        payload = json.dumps(dict(dep.component_versions), ensure_ascii=False, sort_keys=True)
        with self._lock if conn is None else _NullCtx():
            existing = c.execute(
                "SELECT created_at FROM deployments WHERE deployment_id=?", (dep.deployment_id,)).fetchone()
            created_at = float(existing["created_at"]) if existing else now
            c.execute(
                """INSERT INTO deployments (deployment_id, app_id, revision, status, component_versions,
                       data_version, activated_at, superseded_at, failure_reason, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(deployment_id) DO UPDATE SET
                       status=excluded.status, component_versions=excluded.component_versions,
                       data_version=excluded.data_version, activated_at=excluded.activated_at,
                       superseded_at=excluded.superseded_at, failure_reason=excluded.failure_reason,
                       updated_at=excluded.updated_at""",
                (dep.deployment_id, dep.app_id, dep.revision, dep.status, payload, dep.data_version,
                 dep.activated_at, dep.superseded_at, dep.failure_reason, created_at, now))
            if conn is None:
                self._conn.commit()

    def get_deployment(self, deployment_id: str) -> Deployment | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM deployments WHERE deployment_id=?", (deployment_id,)).fetchone()
            return _row_to_record(row).to_deployment() if row else None

    def list_deployments(self, app_id: str) -> list[Deployment]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM deployments WHERE app_id=? ORDER BY revision", (app_id,)).fetchall()
            return [_row_to_record(r).to_deployment() for r in rows]

    def load_active(self, app_id: str) -> Deployment | None:
        """只读取**已提交**的活动记录（candidate/failed 均不算，§6.4 第 3 条）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM deployments WHERE app_id=? AND status='active' ORDER BY revision DESC LIMIT 1",
                (app_id,)).fetchone()
            return _row_to_record(row).to_deployment() if row else None

    def is_active(self, deployment_id: str) -> bool:
        """宿主放行判定：只有 status=active 的修订可写，旧实例迟到动作据此拒绝。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM deployments WHERE deployment_id=? AND status='active'",
                (deployment_id,)).fetchone()
            return row is not None

    def next_revision(self, app_id: str) -> int:
        """该应用的下一个修订号（从 1 起）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(revision) AS max_rev FROM deployments WHERE app_id=?", (app_id,)).fetchone()
            max_rev = int(row["max_rev"] or 0)
            return max_rev + 1

    # ---------- 绑定（bindings） ----------
    def replace_bindings(self, deployment_id: str, bindings: list[dict],
                         *, conn: sqlite3.Connection | None = None) -> None:
        """整组替换该部署的绑定（先删后插，同一事务内幂等）。"""
        c = conn or self._conn
        rows = [(
            deployment_id,
            str(b.get("alias", "")),
            str(b.get("service", "")),
            str(b.get("provider", b.get("provider_component", ""))),
            str(b.get("consumer", b.get("consumer_component", ""))),
            int(b.get("major", 1)),
        ) for b in bindings]
        with self._lock if conn is None else _NullCtx():
            c.execute("DELETE FROM bindings WHERE deployment_id=?", (deployment_id,))
            c.executemany(
                """INSERT OR REPLACE INTO bindings
                       (deployment_id, alias, service, provider_component, consumer_component, major)
                   VALUES (?,?,?,?,?,?)""",
                rows)
            if conn is None:
                self._conn.commit()

    def list_bindings(self, deployment_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT alias, service, provider_component, consumer_component, major "
                "FROM bindings WHERE deployment_id=? ORDER BY alias, consumer_component",
                (deployment_id,)).fetchall()
            return [{"alias": r["alias"], "service": r["service"],
                     "provider_component": r["provider_component"],
                     "consumer_component": r["consumer_component"],
                     "major": r["major"]} for r in rows]

    # ---------- 权限快照 ----------
    def replace_permissions(self, deployment_id: str, permissions: dict,
                            *, conn: sqlite3.Connection | None = None) -> None:
        """整组替换该部署声明的权限快照（component -> [permission]）。"""
        c = conn or self._conn
        rows = [(deployment_id, comp, perm)
                for comp, perms in permissions.items()
                for perm in perms]
        with self._lock if conn is None else _NullCtx():
            c.execute("DELETE FROM app_permissions WHERE deployment_id=?", (deployment_id,))
            c.executemany(
                "INSERT OR REPLACE INTO app_permissions (deployment_id, component, permission) VALUES (?,?,?)",
                rows)
            if conn is None:
                self._conn.commit()

    def list_permissions(self, deployment_id: str) -> dict:
        with self._lock:
            rows = self._conn.execute(
                "SELECT component, permission FROM app_permissions WHERE deployment_id=? "
                "ORDER BY component, permission", (deployment_id,)).fetchall()
            out: dict[str, list[str]] = {}
            for r in rows:
                out.setdefault(r["component"], []).append(r["permission"])
            return out

    # ---------- 操作记录（ops_log） ----------
    def begin_op(self, deployment_id: str, kind: str, *, reason: str = "") -> str:
        """开启/重试一条操作记录：最近一条 pending/failed 记录 attempts+1 复用。

        单独事务提交，保证激活事务中途崩溃后重试仍能看到 attempts 计数。
        """
        if kind not in OP_KINDS:
            raise ValueError(f"非法操作类型: {kind!r}（允许 {OP_KINDS}）")
        now = self._clock()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT op_id, attempts FROM ops_log WHERE deployment_id=? AND kind=? "
                    "AND status IN ('pending','failed') ORDER BY at DESC LIMIT 1",
                    (deployment_id, kind)).fetchone()
                if row and row["attempts"] is not None:
                    # pending 或 failed 都允许重试：attempts 累加，状态回到 pending
                    op_id = row["op_id"]
                    attempts = int(row["attempts"]) + 1
                    self._conn.execute(
                        "UPDATE ops_log SET attempts=?, status='pending', reason=?, at=? WHERE op_id=?",
                        (attempts, reason, now, op_id))
                else:
                    op_id = new_op_id()
                    self._conn.execute(
                        "INSERT INTO ops_log (op_id, deployment_id, kind, attempts, status, reason, detail, at) "
                        "VALUES (?,?,?,1,'pending',?,'{}',?)",
                        (op_id, deployment_id, kind, reason, now))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            return op_id

    def finish_op(self, op_id: str, status: str, *, reason: str = "", detail: dict | None = None,
                  conn: sqlite3.Connection | None = None) -> None:
        """标记操作记录终态（done/failed），detail 为 JSON 明细。"""
        if status not in OP_STATUSES:
            raise ValueError(f"非法操作状态: {status!r}（允许 {OP_STATUSES}）")
        c = conn or self._conn
        with self._lock if conn is None else _NullCtx():
            if detail is None:
                # 未提供新 detail 时保留已有明细（如 outbound_messages），不静默清空
                c.execute("UPDATE ops_log SET status=?, reason=? WHERE op_id=?",
                          (status, reason, op_id))
            else:
                payload = json.dumps(detail, ensure_ascii=False)
                c.execute("UPDATE ops_log SET status=?, reason=?, detail=? WHERE op_id=?",
                          (status, reason, payload, op_id))
            if conn is None:
                self._conn.commit()

    def append_op_detail(self, op_id: str, key: str, value: Any,
                         *, conn: sqlite3.Connection | None = None) -> None:
        """向操作记录的 detail JSON 追加一个列表条目（如已发送的消息）。"""
        c = conn or self._conn
        with self._lock if conn is None else _NullCtx():
            row = c.execute("SELECT detail FROM ops_log WHERE op_id=?", (op_id,)).fetchone()
            if row is None:
                raise KeyError(f"操作记录不存在: {op_id}")
            data = json.loads(row["detail"] or "{}")
            bucket = data.setdefault(key, [])
            if isinstance(value, (dict, list, str, int, float, bool)) or value is None:
                bucket.append(value)
            c.execute("UPDATE ops_log SET detail=? WHERE op_id=?",
                      (json.dumps(data, ensure_ascii=False), op_id))
            if conn is None:
                self._conn.commit()

    def latest_op(self, deployment_id: str, kind: str | None = None) -> dict | None:
        """读取最近一条操作记录（detail 已解析）。"""
        with self._lock:
            if kind is None:
                row = self._conn.execute(
                    "SELECT * FROM ops_log WHERE deployment_id=? ORDER BY at DESC LIMIT 1",
                    (deployment_id,)).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM ops_log WHERE deployment_id=? AND kind=? ORDER BY at DESC LIMIT 1",
                    (deployment_id, kind)).fetchone()
            if row is None:
                return None
            out = dict(row)
            out["detail"] = json.loads(row["detail"] or "{}")
            return out

    def get_op(self, op_id: str) -> dict | None:
        """读取单条操作记录（detail 已解析）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ops_log WHERE op_id=?", (op_id,)).fetchone()
            if row is None:
                return None
            out = dict(row)
            out["detail"] = json.loads(row["detail"] or "{}")
            return out

    def list_ops(self, deployment_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ops_log WHERE deployment_id=? ORDER BY at", (deployment_id,)).fetchall()
            out = []
            for row in rows:
                rec = dict(row)
                rec["detail"] = json.loads(row["detail"] or "{}")
                out.append(rec)
            return out


class _NullCtx:
    """conn 由调用方持有时，锁/提交都由调用方负责的空上下文。"""

    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc_info: Any) -> None:
        return None
