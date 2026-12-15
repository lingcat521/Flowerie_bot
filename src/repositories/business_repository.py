"""B1 收件存储：业务会话 / 业务消息 / 业务操作记录的独立 SQLite 库。

契约源：docs/3.1 计划书 §二.2（共享约定）+ B0 侦察交接 handoff-b0d §3（存储现状）。

定位：
- 独立 db 文件（默认 ``data/business.db``，路径经构造参数注入），**不动任何既有库**
  （settings.db / config_store.db / apps.db …），建表模仿 ``app_deploy_state.py``
  的 DDL 常量 + 构造期 ``CREATE TABLE IF NOT EXISTS`` + ``executescript``，天然可重入。
- 在该范式上补 ``AccountRepository._pragma`` 的 WAL + busy_timeout（app_deploy_state
  未设，是 B0 已登记的已知风险 [CODE] handoff-b0d §3.3-5）。
- 事务用 ``BEGIN IMMEDIATE`` 上下文（app_deploy_state.py:266-277 范式），并支持嵌套
  （内层走 SAVEPOINT）：升级/批量写入路径可重入。
- 线程安全：``check_same_thread=False`` + ``row_factory = sqlite3.Row`` +
  ``threading.RLock``（仓库统一范式 [CODE] handoff-b0d §3.2）。
- 查询不依赖 SQLite JSON1 扩展（Python 侧过滤，account_repository.py:332-350 范式）。

共享约定落点（§二.2，逐条）：
- 会话记录保存**账号、会话键、最后活动时间、业务状态和版本**；会话键一律走
  ``SessionKey.composite()``（``{account_id}|{conversation_type}|{external_id}|{scope_extra}``），
  external_id 是**不透明字符串，禁止转 int**（本模块无任何 int(external_id) 转换 [CODE]）。
- 消息记录保存**来源、方向、会话、上游消息或事件 ID、类型、文本及时间**。
- 按上游 ID 的实际唯一范围建唯一约束 ``UNIQUE(account_id, session_key,
  upstream_message_id, event_kind)``——重放同一条上游消息/事件只落一条消息，
  不重复触发 AI、创建工单或发送。
- **无稳定 ID 时**（upstream_message_id 为 NULL）该列不参与唯一约束（SQLite 唯一索引
  中 NULL 互不相等 [CODE]），同时记录 source 作为可去重边界——**禁止按文本去重**，
  用户连续两次相同发言必须都保留。

业务状态枚举（``BUSINESS_STATES``，需写文档供 B2/B3 消费）::

    open      待处理：会话有未处理的消息/事件（初始态）
    taken     已认领：某个处理者（AI 工作流/人工/插件）已接管，并发认领靠
              state_version CAS 保证「两个认领只有一个成功」
    resolved  已解决：处理完成，业务闭环
    closed    已关闭：不再处理（主动关闭/归档）

状态机（B2/B3 驱动，本层只记账）::

    open ──claim──> taken ──resolve──> resolved ──close──> closed
                       │                 │
                       └──reopen──> open <┘

操作记录三态（§二.3 外部写操作的可恢复记录骨架，B3 再用）：
- ``accepted``：上游已明确接受（拿到了上游 message_id 等回执）；
- ``failed``：上游明确失败（拿到错误回执）；
- ``unknown``：结果未知（async 受理 / 超时 / 进程重启中断），重放时必须重试或人工确认，
  禁止当成成功。

证据等级：[CODE] 未接线组合根（main.py 不动，属 B2 范围）；单元测试覆盖
tests/test_business_repository.py。真实多账号注入后的端到端行为属 B2/B3 验收，
此处不 FAKE PASS。
"""

from __future__ import annotations

import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Optional

from src.identity.session import SessionKey

__all__ = [
    "BUSINESS_STATES",
    "MESSAGE_DIRECTIONS",
    "MESSAGE_CONTENT_TYPES",
    "OPERATION_STATUSES",
    "BusinessSessionRecord",
    "BusinessMessageRecord",
    "BusinessOperationRecord",
    "BusinessRepository",
    "new_message_id",
    "new_operation_key",
]

# 业务状态枚举（语义见模块 docstring；B2/B3 消费时以本常量为唯一出处）
BUSINESS_STATES = ("open", "taken", "resolved", "closed")
BUSINESS_STATE_OPEN = "open"

# 消息方向：inbound=上行（用户发出）/ outbound=下行（机器人发出）/ echo=回声（本端发出被上游回放）
MESSAGE_DIRECTIONS = ("inbound", "outbound", "echo")
MESSAGE_CONTENT_TYPES = ("text", "notice", "image", "file", "mixed")

# 操作记录三态（§二.3）：accepted=上游已接受 / failed=明确失败 / unknown=结果未知
OPERATION_STATUSES = ("accepted", "failed", "unknown")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS business_sessions (
    account_id     TEXT NOT NULL,               -- 账号 ID（不透明字符串，见 design.md §1）
    session_key    TEXT NOT NULL,               -- SessionKey.composite()，账号内唯一
    conversation_type TEXT NOT NULL,            -- group|private|channel|temp（SessionKey 校验）
    external_id    TEXT NOT NULL,               -- 不透明外部 ID（群号/用户号/频道号），禁止转 int
    business_state TEXT NOT NULL DEFAULT 'open',-- open|taken|resolved|closed（BUSINESS_STATES）
    state_version  INTEGER NOT NULL DEFAULT 1,  -- 并发认领的 CAS 版本，每次状态迁移 +1
    last_active_at REAL NOT NULL,               -- 最后活动时间（翻页排序键）
    created_at     REAL NOT NULL,               -- 只在首次 upsert 时写
    updated_at     REAL NOT NULL,
    PRIMARY KEY (account_id, session_key)
);
-- 账号分页查询索引：account_id 等值 + last_active_at 排序 + session_key 做 tie-break 覆盖
CREATE INDEX IF NOT EXISTS idx_business_sessions_account_active
    ON business_sessions(account_id, last_active_at, session_key);

CREATE TABLE IF NOT EXISTS native_jobs (
    uid TEXT PRIMARY KEY, platform TEXT NOT NULL, account TEXT NOT NULL,
    stage TEXT NOT NULL, rev INTEGER NOT NULL, content TEXT NOT NULL,
    remote TEXT NOT NULL, changed INTEGER NOT NULL, result TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS native_jobs_account ON native_jobs(platform,account,changed);
CREATE TABLE IF NOT EXISTS business_desks (
    platform TEXT NOT NULL, session_key TEXT NOT NULL, version INTEGER NOT NULL,
    changed INTEGER NOT NULL, actor TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY(platform,session_key)
);
CREATE TRIGGER IF NOT EXISTS business_desk_retention AFTER DELETE ON business_sessions
BEGIN
    DELETE FROM business_desks WHERE session_key=old.session_key;
END;

CREATE TABLE IF NOT EXISTS business_messages (
    message_id          TEXT PRIMARY KEY,       -- "msg_" + 12 hex，全库唯一
    account_id          TEXT NOT NULL,          -- 归属账号
    session_key         TEXT NOT NULL,          -- 归属会话（composite）
    direction           TEXT NOT NULL,          -- inbound|outbound|echo
    source              TEXT NOT NULL,          -- 协议端实现名（可去重边界，无稳定 ID 时兜底）
    upstream_message_id TEXT,                   -- 上游消息/事件 ID（字符串，可空）
    event_kind          TEXT NOT NULL DEFAULT '',-- 事件种类（message|notice|request|…）
    content_type        TEXT NOT NULL DEFAULT 'text', -- text|notice|image|file|mixed
    text                TEXT NOT NULL DEFAULT '',
    created_at          REAL NOT NULL,
    delivery_state      TEXT NOT NULL DEFAULT 'pending', -- pending|processing|done（防重放吞掉未处理消息）
    processing_until    REAL,                   -- processing 租约到期时间（超时可被重放重新认领）
    UNIQUE (account_id, session_key, upstream_message_id, event_kind)
    -- upstream_message_id 为 NULL 时该列不参与唯一约束（SQLite 唯一索引 NULL 互不相等），
    -- 即无稳定上游 ID 的消息不去重，禁止按文本去重
);
CREATE INDEX IF NOT EXISTS idx_business_messages_session
    ON business_messages(account_id, session_key, created_at);

CREATE TABLE IF NOT EXISTS business_operations (
    operation_key       TEXT PRIMARY KEY,       -- 业务操作幂等键（调用方给定或 new_operation_key()）
    account_id          TEXT NOT NULL,          -- 归属账号
    session_key         TEXT NOT NULL,          -- 归属会话（composite）
    target              TEXT NOT NULL DEFAULT '',-- 操作目标（工单 ID / 回复对象等）
    draft_version       INTEGER NOT NULL DEFAULT 1, -- 草稿版本（同 operation_key 的重试计数）
    status              TEXT NOT NULL,          -- accepted|failed|unknown（OPERATION_STATUSES）
    upstream_message_id TEXT,                   -- 上游回执消息 ID（可空；accepted 时应有值）
    detail              TEXT NOT NULL DEFAULT '',-- 状态说明/错误文案（纯文本）
    created_at          REAL NOT NULL,          -- 只在首次 upsert 时写
    updated_at          REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_business_operations_session
    ON business_operations(account_id, session_key, updated_at);
CREATE INDEX IF NOT EXISTS idx_business_operations_status_page
    ON business_operations(account_id, status, updated_at, operation_key);
"""


def new_message_id() -> str:
    """生成消息 ID："msg_" + 12 位 hex（secrets，全库唯一）。"""
    return "msg_" + secrets.token_hex(6)


def new_operation_key() -> str:
    """生成操作记录键："bizop_" + 12 位 hex。"""
    return "bizop_" + secrets.token_hex(6)


@dataclass
class BusinessSessionRecord:
    """业务会话一行（business_sessions 表的可读视图）。

    ``session_key`` 为 ``SessionKey.composite()``，``external_id`` 始终是字符串
    （上游可能给数字型 ID，入库前由调用方 str() 化，本模块不隐式转换）。
    """

    account_id: str
    session_key: str
    conversation_type: str
    external_id: str
    business_state: str = BUSINESS_STATE_OPEN
    state_version: int = 1
    last_active_at: float = 0.0
    created_at: float = 0.0
    updated_at: float = 0.0

    def cursor(self) -> tuple[float, str]:
        """分页游标：(last_active_at, session_key)，用于 list_sessions_by_account 翻页。"""
        return (self.last_active_at, self.session_key)


@dataclass
class BusinessMessageRecord:
    """业务消息一行（business_messages 表的可读视图）。"""

    message_id: str
    account_id: str
    session_key: str
    direction: str
    source: str
    upstream_message_id: Optional[str]
    event_kind: str
    content_type: str
    text: str
    created_at: float
    delivery_state: str = "pending"


@dataclass
class BusinessOperationRecord:
    """业务操作记录一行（business_operations 表的可读视图）。

    ``status`` 三态语义见模块 docstring；``upstream_message_id`` 为 accepted 态的
    上游回执（async 受理时可能为 None → 此时状态应为 unknown，不是 accepted）。
    """

    operation_key: str
    account_id: str
    session_key: str
    target: str = ""
    draft_version: int = 1
    status: str = "unknown"
    upstream_message_id: Optional[str] = None
    detail: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0


def _row_to_session(row: sqlite3.Row) -> BusinessSessionRecord:
    return BusinessSessionRecord(
        account_id=row["account_id"],
        session_key=row["session_key"],
        conversation_type=row["conversation_type"],
        external_id=row["external_id"],
        business_state=row["business_state"],
        state_version=int(row["state_version"]),
        last_active_at=float(row["last_active_at"]),
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
    )


def _row_to_message(row: sqlite3.Row) -> BusinessMessageRecord:
    return BusinessMessageRecord(
        message_id=row["message_id"],
        account_id=row["account_id"],
        session_key=row["session_key"],
        direction=row["direction"],
        source=row["source"],
        upstream_message_id=row["upstream_message_id"],
        event_kind=row["event_kind"],
        content_type=row["content_type"],
        text=row["text"],
        created_at=float(row["created_at"]),
        delivery_state=str(row["delivery_state"] or "pending"),
    )


def _row_to_operation(row: sqlite3.Row) -> BusinessOperationRecord:
    return BusinessOperationRecord(
        operation_key=row["operation_key"],
        account_id=row["account_id"],
        session_key=row["session_key"],
        target=row["target"],
        draft_version=int(row["draft_version"]),
        status=row["status"],
        upstream_message_id=row["upstream_message_id"],
        detail=row["detail"],
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
    )


class _NullCtx:
    """空上下文：变更方法已处在调用方事务内时不再重复加锁（app_deploy_state 范式）。"""

    def __enter__(self) -> None:
        return None

    def __exit__(self, *_args: Any) -> None:
        return None


class BusinessRepository:
    """收件存储（data/business.db）：业务会话 / 消息 / 操作记录的 CRUD + 分页。

    - 建表可重入：构造期 ``executescript(_SCHEMA)``（全 ``IF NOT EXISTS``），
      对已有数据库重复 new 不丢数据（升级两次仍保留历史）。
    - 事务可重入：``transaction()`` 外层 ``BEGIN IMMEDIATE``，嵌套层走 SAVEPOINT。
    - 所有变更方法接受可选 ``conn``：传入时加入调用方事务（不单独提交），
      不传入则使用内部连接并立即提交。
    """

    def __init__(self, db_path: str, *, clock: Callable[[], float] = time.time):
        self.db_path = str(db_path)
        self._clock = clock
        self._lock = threading.RLock()
        self._tx_depth = 0
        dirname = os.path.dirname(self.db_path)
        if dirname:
            os.makedirs(dirname, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        self._pragma()

    def _pragma(self) -> None:
        # WAL：读写不互斥；busy_timeout：并发写等待而非立刻报 database locked
        # 模仿 AccountRepository._pragma（account_repository.py:118-125）
        with self._lock:
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA busy_timeout=5000")
            except sqlite3.Error:
                pass  # 只读介质/权限不足时静默降级（不影响功能）

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(_SCHEMA)
            try:
                cols = {row[1] for row in self._conn.execute(
                    "PRAGMA table_info(business_messages)").fetchall()}
                if "delivery_state" not in cols:
                    self._conn.execute(
                        "ALTER TABLE business_messages ADD COLUMN "
                        "delivery_state TEXT NOT NULL DEFAULT 'pending'")
                if "processing_until" not in cols:
                    self._conn.execute(
                        "ALTER TABLE business_messages ADD COLUMN processing_until REAL")
            except sqlite3.Error:
                pass
            self._conn.commit()

    # ---------- 事务 ----------
    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """显式事务：外层 ``BEGIN IMMEDIATE``，嵌套层 SAVEPOINT；成功 commit/release，异常 rollback。

        可重入设计：同一连接同一锁（RLock）下嵌套 ``with repo.transaction()`` 不抛
        "cannot start a transaction within a transaction"；内层异常回滚到内层保存点，
        外层异常整体回滚。
        """
        with self._lock:
            outer = self._tx_depth == 0
            if outer:
                self._conn.execute("BEGIN IMMEDIATE")
            else:
                self._conn.execute(f"SAVEPOINT tx{self._tx_depth}")
            self._tx_depth += 1
            try:
                yield self._conn
            except BaseException:
                if outer:
                    self._tx_depth = 0
                    self._conn.rollback()
                else:
                    self._tx_depth -= 1
                    self._conn.execute(f"ROLLBACK TO SAVEPOINT tx{self._tx_depth}")
                    self._conn.execute(f"RELEASE SAVEPOINT tx{self._tx_depth}")
                raise
            else:
                if outer:
                    self._tx_depth = 0
                    self._conn.commit()
                else:
                    self._tx_depth -= 1
                    self._conn.execute(f"RELEASE SAVEPOINT tx{self._tx_depth}")

    def connection(self) -> sqlite3.Connection:
        """内部连接（供调用方在同一连接上驱动事务，避免多连接写锁竞争）。"""
        return self._conn

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------- 业务会话 ----------
    def upsert_session(
        self,
        session_key: SessionKey,
        *,
        business_state: Optional[str] = None,
        last_active_at: Optional[float] = None,
        conn: Optional[sqlite3.Connection] = None,
    ) -> BusinessSessionRecord:
        """upsert 一条会话（幂等）：不存在则建（初始 open），存在则刷新状态/活动时间。

        活动时间只前进，显式改变业务状态时递增版本。
        """
        now = self._clock()
        when = last_active_at if last_active_at is not None else now
        state = business_state if business_state is not None else BUSINESS_STATE_OPEN
        if state not in BUSINESS_STATES:
            raise ValueError(f"非法业务状态: {state!r}（允许 {BUSINESS_STATES}）")
        with (self.transaction() if conn is None else nullcontext(conn)) as c:
            c.execute(
                """INSERT INTO business_sessions (account_id, session_key, conversation_type,
                       external_id, business_state, last_active_at, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(account_id, session_key) DO UPDATE SET
                       state_version=state_version + (business_state != COALESCE(?, business_state)),
                       business_state=COALESCE(?, business_state),
                       last_active_at=MAX(last_active_at, excluded.last_active_at),
                       updated_at=excluded.updated_at""",
                (session_key.account_id, session_key.composite(), session_key.conversation_type,
                 session_key.external_id, state, when, now, now, business_state, business_state),
            )
            row = c.execute(
                "SELECT * FROM business_sessions WHERE account_id=? AND session_key=?",
                (session_key.account_id, session_key.composite()),
            ).fetchone()
            return _row_to_session(row)

    def get_session(self, session_key: SessionKey) -> Optional[BusinessSessionRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM business_sessions WHERE account_id=? AND session_key=?",
                (session_key.account_id, session_key.composite()),
            ).fetchone()
            return _row_to_session(row) if row else None

    def touch_session(
        self, session_key: SessionKey, *, when: Optional[float] = None, conn: Optional[sqlite3.Connection] = None
    ) -> bool:
        """刷新会话最后活动时间（不存在则按 open 建一条）。"""
        self.upsert_session(session_key, last_active_at=when, conn=conn)
        return True

    def claim_session(
        self,
        session_key: SessionKey,
        *,
        expected_version: int,
        new_state: str = "taken",
        conn: Optional[sqlite3.Connection] = None,
    ) -> bool:
        """并发认领的 CAS：仅当 state_version == expected_version 时迁移到 new_state 并 +1。

        两个并发认领（同 expected_version）只有一个成功；失败方需重新读取版本重试。
        """
        if new_state not in BUSINESS_STATES:
            raise ValueError(f"非法业务状态: {new_state!r}（允许 {BUSINESS_STATES}）")
        now = self._clock()
        c = conn or self._conn
        with self._lock if conn is None else _NullCtx():
            cur = c.execute(
                """UPDATE business_sessions SET business_state=?, state_version=state_version+1,
                       updated_at=? WHERE account_id=? AND session_key=? AND state_version=?""",
                (new_state, now, session_key.account_id, session_key.composite(), expected_version),
            )
            if conn is None:
                self._conn.commit()
            return cur.rowcount > 0

    def list_sessions_by_account(
        self,
        account_id: str,
        *,
        limit: int = 50,
        cursor: Optional[tuple[float, str]] = None,
    ) -> list[BusinessSessionRecord]:
        """按账号分页列出会话（按 last_active_at 倒序，session_key 做 tie-break）。

        翻页：把上一页最后一条记录的 ``.cursor()`` 作为 ``cursor`` 传入；
        同 last_active_at 的 tie-break 由 session_key 的确定性排序吸收，保证
        **不重不漏**（NULL last_active_at 不存在——列约束 NOT NULL）。
        """
        with self._lock:
            if cursor is None:
                rows = self._conn.execute(
                    """SELECT * FROM business_sessions WHERE account_id=?
                       ORDER BY last_active_at DESC, session_key DESC LIMIT ?""",
                    (account_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """SELECT * FROM business_sessions WHERE account_id=?
                       AND (last_active_at < ? OR (last_active_at = ? AND session_key < ?))
                       ORDER BY last_active_at DESC, session_key DESC LIMIT ?""",
                    (account_id, cursor[0], cursor[0], cursor[1], limit),
                ).fetchall()
            return [_row_to_session(r) for r in rows]

    # ---------- 业务消息 ----------
    def record_message(
        self,
        session_key: SessionKey,
        *,
        direction: str,
        source: str,
        upstream_message_id: Optional[str] = None,
        event_kind: str = "",
        content_type: str = "text",
        text: str = "",
        created_at: Optional[float] = None,
        conn: Optional[sqlite3.Connection] = None,
    ) -> bool:
        """记录一条消息；命中唯一约束（重放）返回 False，新写入返回 True。

        - upstream_message_id 非 NULL：按 (account, session, upstream_id, event_kind)
          去重——重放不重复触发 AI/工单/发送；
        - upstream_message_id 为 NULL：唯一约束不生效（SQLite NULL 互不相等），
          **同文本消息一律保留**——禁止按文本去重吞掉用户连续两次发言。
        """
        if direction not in MESSAGE_DIRECTIONS:
            raise ValueError(f"非法消息方向: {direction!r}（允许 {MESSAGE_DIRECTIONS}）")
        now = self._clock()
        when = created_at if created_at is not None else now
        message_id = new_message_id()
        with (self.transaction() if conn is None else nullcontext(conn)) as c:
            cur = c.execute(
                """INSERT INTO business_messages (message_id, account_id, session_key,
                       direction, source, upstream_message_id, event_kind, content_type, text, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(account_id, session_key, upstream_message_id, event_kind) DO NOTHING""",
                (message_id, session_key.account_id, session_key.composite(), direction, source,
                 upstream_message_id, event_kind, content_type, text, when),
            )
            return cur.rowcount > 0

    def claim_message_delivery(self, session_key: SessionKey, upstream_message_id: str,
                               event_kind: str = "", *, lease_seconds: float = 300.0,
                               now: Optional[float] = None) -> str:
        """原子认领事件处理权：pending/过期 processing -> processing（带租约）。

        返回 "claimed"（认领成功）/ "done"（已交付，重放跳过）/ "busy"（另一消费者
        正在租约内处理，跳过）/ "missing"（消息行不存在）。
        """
        stamp = float(now) if now is not None else float(self._clock())
        until = stamp + max(1.0, float(lease_seconds or 0.0))
        with self.transaction() as c:
            row = c.execute(
                """SELECT delivery_state, processing_until FROM business_messages
                   WHERE account_id=? AND session_key=? AND upstream_message_id=? AND event_kind=?""",
                (session_key.account_id, session_key.composite(),
                 upstream_message_id, event_kind),
            ).fetchone()
            if row is None:
                return "missing"
            state = str(row["delivery_state"] or "pending")
            if state == "done":
                return "done"
            if state == "processing":
                current_until = row["processing_until"]
                if current_until is not None and float(current_until) > stamp:
                    return "busy"
            cur = c.execute(
                """UPDATE business_messages SET delivery_state='processing', processing_until=?
                   WHERE account_id=? AND session_key=? AND upstream_message_id=? AND event_kind=?
                     AND delivery_state!='done'""",
                (until, session_key.account_id, session_key.composite(),
                 upstream_message_id, event_kind),
            )
            return "claimed" if cur.rowcount > 0 else "busy"

    def release_message_delivery(self, session_key: SessionKey, upstream_message_id: str,
                                 event_kind: str = "", *, state: str = "pending") -> bool:
        """交还处理权（processing -> pending），供失败/未交付事件重放重试；done 不被覆盖。"""
        if state not in ("pending", "processing"):
            raise ValueError(f"非法交付状态: {state!r}")
        with self._lock:
            cur = self._conn.execute(
                """UPDATE business_messages SET delivery_state=?, processing_until=NULL
                   WHERE account_id=? AND session_key=? AND upstream_message_id=? AND event_kind=?
                     AND delivery_state!='done'""",
                (state, session_key.account_id, session_key.composite(),
                 upstream_message_id, event_kind),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def mark_message_delivered(self, session_key: SessionKey, upstream_message_id: str,
                               event_kind: str = "") -> bool:
        """标记消息已成功交给业务或原路由（done）；失败保留 pending 供重放重试。"""
        with self._lock:
            cur = self._conn.execute(
                """UPDATE business_messages SET delivery_state='done', processing_until=NULL
                   WHERE account_id=? AND session_key=? AND upstream_message_id=? AND event_kind=?""",
                (session_key.account_id, session_key.composite(),
                 upstream_message_id, event_kind),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def get_message_delivery(self, session_key: SessionKey, upstream_message_id: str,
                             event_kind: str = "") -> Optional[str]:
        """读取一条消息的交付状态（pending|processing|done）；不存在返回 None。"""
        with self._lock:
            row = self._conn.execute(
                """SELECT delivery_state FROM business_messages
                   WHERE account_id=? AND session_key=? AND upstream_message_id=? AND event_kind=?""",
                (session_key.account_id, session_key.composite(),
                 upstream_message_id, event_kind),
            ).fetchone()
            return str(row["delivery_state"] or "pending") if row else None

    def last_message(self, session_key: SessionKey) -> Optional[BusinessMessageRecord]:
        """会话最近一条消息（B3-UI 会话列表预览用；只读，不改变游标语义）。

        与 ``list_messages`` 的正序不同，这里按 created_at 倒序取首条；
        时间戳相同按 SQLite 写入顺序（rowid）取最后一条。
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM business_messages WHERE account_id=? AND session_key=?"
                " ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (session_key.account_id, session_key.composite()),
            ).fetchone()
            return _row_to_message(row) if row else None

    def get_message_by_upstream(
        self, session_key: SessionKey, upstream_message_id: str, event_kind: str = ""
    ) -> Optional[BusinessMessageRecord]:
        """按上游 ID 取消息（重放检测的只读视图；NULL upstream 不适用）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM business_messages WHERE account_id=? AND session_key=?"
                " AND upstream_message_id=? AND event_kind=?",
                (session_key.account_id, session_key.composite(), upstream_message_id, event_kind),
            ).fetchone()
            return _row_to_message(row) if row else None

    def list_messages(self, session_key: SessionKey, *, limit: Optional[int] = None) -> list[BusinessMessageRecord]:
        """按时间正序列出某会话的消息（上下文回放用）。"""
        with self._lock:
            if limit is None:
                rows = self._conn.execute(
                    "SELECT * FROM business_messages WHERE account_id=? AND session_key=?"
                    " ORDER BY created_at, rowid",
                    (session_key.account_id, session_key.composite()),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM business_messages WHERE account_id=? AND session_key=?"
                    " ORDER BY created_at, rowid LIMIT ?",
                    (session_key.account_id, session_key.composite(), limit),
                ).fetchall()
            return [_row_to_message(r) for r in rows]

    # ---------- 业务操作记录 ----------
    def upsert_operation(
        self,
        operation: BusinessOperationRecord,
        *,
        conn: Optional[sqlite3.Connection] = None,
    ) -> None:
        """upsert 一条操作记录（幂等）：created_at 只首次写，draft_version 调用方维护。"""
        if operation.status not in OPERATION_STATUSES:
            raise ValueError(f"非法操作状态: {operation.status!r}（允许 {OPERATION_STATUSES}）")
        now = self._clock()
        c = conn or self._conn
        with self._lock if conn is None else _NullCtx():
            existing = c.execute(
                "SELECT created_at FROM business_operations WHERE operation_key=?",
                (operation.operation_key,),
            ).fetchone()
            created_at = float(existing["created_at"]) if existing else now
            c.execute(
                """INSERT INTO business_operations (operation_key, account_id, session_key,
                       target, draft_version, status, upstream_message_id, detail,
                       created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(operation_key) DO UPDATE SET
                       account_id=excluded.account_id, session_key=excluded.session_key,
                       target=excluded.target, draft_version=excluded.draft_version,
                       status=excluded.status, upstream_message_id=excluded.upstream_message_id,
                       detail=excluded.detail, updated_at=excluded.updated_at""",
                (
                    operation.operation_key,
                    operation.account_id,
                    operation.session_key,
                    operation.target,
                    operation.draft_version,
                    operation.status,
                    operation.upstream_message_id,
                    operation.detail,
                    created_at,
                    now,
                ),
            )
            if conn is None:
                self._conn.commit()

    def get_operation(self, operation_key: str) -> Optional[BusinessOperationRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM business_operations WHERE operation_key=?", (operation_key,)
            ).fetchone()
            return _row_to_operation(row) if row else None

    def update_operation_status(
        self,
        operation_key: str,
        *,
        status: str,
        upstream_message_id: Optional[str] = None,
        detail: str = "",
        conn: Optional[sqlite3.Connection] = None,
        expected_status: Optional[str] = None,
    ) -> bool:
        """更新操作记录状态（三态）；upstream_message_id/detail 缺省时不覆盖既有值。

        :param expected_status: 可选的**条件更新**守卫（B3 CAS 语义）：给定时仅当
            当前状态等于它才更新（例如补记只允许 ``unknown -> accepted``，防止误改
            已闭环的记录）。不给时为无条件更新（既有行为不变）。
        """
        if status not in OPERATION_STATUSES:
            raise ValueError(f"非法操作状态: {status!r}（允许 {OPERATION_STATUSES}）")
        if expected_status is not None and expected_status not in OPERATION_STATUSES:
            raise ValueError(f"非法期望状态: {expected_status!r}（允许 {OPERATION_STATUSES}）")
        now = self._clock()
        c = conn or self._conn
        with self._lock if conn is None else _NullCtx():
            sql = (
                "UPDATE business_operations SET status=?, upstream_message_id=COALESCE(?, upstream_message_id),"
                " detail=CASE WHEN ?='' THEN detail ELSE ? END, updated_at=?"
                " WHERE operation_key=?"
            )
            params: list = [status, upstream_message_id, detail, detail, now, operation_key]
            if expected_status is not None:
                sql += " AND status=?"
                params.append(expected_status)
            cur = c.execute(sql, params)
            if conn is None:
                self._conn.commit()
            return cur.rowcount > 0

    def claim_operation(
        self,
        operation: BusinessOperationRecord,
        *,
        conn: Optional[sqlite3.Connection] = None,
    ) -> bool:
        """原子认领发送配额（B3 §二.3）：``INSERT ... ON CONFLICT(operation_key) DO NOTHING``。

        用 ``operation_key`` 的主键唯一约束做「抢占式认领」：同一操作键的重复提交
        （双击 / 并发重放）**只有一个调用**能插入成功并拿到发送权；认领失败方
        应读取既有记录且**不得重发**。典型用法::

            if not repo.claim_operation(op):      # 双击命中：不重发
                return repo.get_operation(op.operation_key)
            receipt = await sender.send_group_receipt(...)
            repo.update_operation_status(op.operation_key, status=receipt.state, ...)

        认领插入的记录状态由 ``operation.status`` 给定（发送前应为 ``unknown``：
        发送结果未回执前一律视为结果未知，禁止当成成功）。
        """
        if operation.status not in OPERATION_STATUSES:
            raise ValueError(f"非法操作状态: {operation.status!r}（允许 {OPERATION_STATUSES}）")
        now = self._clock()
        c = conn or self._conn
        with self._lock if conn is None else _NullCtx():
            cur = c.execute(
                "INSERT INTO business_operations (operation_key, account_id, session_key,"
                " target, draft_version, status, upstream_message_id, detail,"
                " created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(operation_key) DO NOTHING",
                (
                    operation.operation_key,
                    operation.account_id,
                    operation.session_key,
                    operation.target,
                    operation.draft_version,
                    operation.status,
                    operation.upstream_message_id,
                    operation.detail,
                    now,
                    now,
                ),
            )
            if conn is None:
                self._conn.commit()
            return cur.rowcount > 0

    def count_pending_operations(self, account_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM business_operations WHERE account_id=? AND status='unknown'",
                (account_id,),
            ).fetchone()
            return row[0]

    def list_operations_by_account(
        self,
        account_id: str,
        *,
        status: Optional[str] = None,
        limit: int = 100,
        cursor: Optional[tuple[float, str]] = None,
    ) -> list[BusinessOperationRecord]:
        """按账号和可选状态查询，游标使用上一页末行的 (updated_at, operation_key)。"""
        if status is not None and status not in OPERATION_STATUSES:
            raise ValueError(f"非法操作状态: {status!r}（允许 {OPERATION_STATUSES}）")
        sql = "SELECT * FROM business_operations WHERE account_id=?"
        params = [account_id]
        if status is not None:
            sql += " AND status=?"
            params.append(status)
        if cursor is not None:
            sql += " AND (updated_at, operation_key) < (?, ?)"
            params.extend(cursor)
        sql += " ORDER BY updated_at DESC, operation_key DESC LIMIT ?"
        with self._lock:
            rows = self._conn.execute(sql, (*params, limit)).fetchall()
            return [_row_to_operation(r) for r in rows]

    def list_operations(
        self, session_key: SessionKey, *, status: Optional[str] = None
    ) -> list[BusinessOperationRecord]:
        """列出某会话的操作记录（B3 重放恢复用）；status 可选过滤。"""
        if status is not None and status not in OPERATION_STATUSES:
            raise ValueError(f"非法操作状态: {status!r}（允许 {OPERATION_STATUSES}）")
        with self._lock:
            if status is None:
                rows = self._conn.execute(
                    "SELECT * FROM business_operations WHERE account_id=? AND session_key=? ORDER BY updated_at",
                    (session_key.account_id, session_key.composite()),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM business_operations WHERE account_id=? AND session_key=?"
                    " AND status=? ORDER BY updated_at",
                    (session_key.account_id, session_key.composite(), status),
                ).fetchall()
            return [_row_to_operation(r) for r in rows]

    # ---------- 按账号 + 时间的删除（B4 收件保留期清理）----------
    def delete_sessions_before(self, account_id: str, before: float,
                               *, conn: Optional[sqlite3.Connection] = None) -> int:
        """删除**该账号**最后活动早于 ``before`` 的会话，返回删除条数。

        B4 保留期清理专用：WHERE 条件必带 ``account_id``——绝不允许跨账号误删
        （清理 A 账号时 B 账号的一行都不动）。会话被删后，其消息由
        :meth:`delete_messages_without_session` 收尾，避免悬挂引用。
        """
        c = conn or self._conn
        with self._lock if conn is None else _NullCtx():
            cur = c.execute(
                "DELETE FROM business_sessions WHERE account_id=? AND last_active_at < ?",
                (account_id, before),
            )
            if conn is None:
                self._conn.commit()
            return cur.rowcount

    def delete_messages_before(self, account_id: str, before: float,
                               *, conn: Optional[sqlite3.Connection] = None) -> int:
        """删除**该账号**创建时间早于 ``before`` 的消息，返回删除条数（account_id WHERE 条件）。"""
        c = conn or self._conn
        with self._lock if conn is None else _NullCtx():
            cur = c.execute(
                "DELETE FROM business_messages WHERE account_id=? AND created_at < ?",
                (account_id, before),
            )
            if conn is None:
                self._conn.commit()
            return cur.rowcount

    def delete_messages_without_session(self, account_id: str,
                                        *, conn: Optional[sqlite3.Connection] = None) -> int:
        """删除**该账号**会话已不存在的消息（会话被保留期清理后的悬挂引用收尾）。

        与 ``delete_sessions_before`` 配对使用：会话删掉后其消息若仍保留，
        ``list_messages`` 等按会话查询将永远查不到它们，故在账号内一并清理。
        """
        c = conn or self._conn
        with self._lock if conn is None else _NullCtx():
            cur = c.execute(
                "DELETE FROM business_messages WHERE account_id=?"
                " AND session_key NOT IN (SELECT session_key FROM business_sessions"
                " WHERE account_id=?)",
                (account_id, account_id),
            )
            if conn is None:
                self._conn.commit()
            return cur.rowcount

    # ---------- 自省（测试/运维用） ----------
    def index_names(self) -> set[str]:
        """全部业务索引名（sqlite_master 只读查询，供索引存在性断言）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name LIKE 'business_%'"
            ).fetchall()
            return {r["name"] for r in rows}

    def explain(self, sql: str, *params: Any) -> list[str]:
        """EXPLAIN QUERY PLAN 的文本行（供测试断言查询走索引而非全表扫描）。"""
        with self._lock:
            rows = self._conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
            return [" | ".join(str(v) for v in row) for row in rows]

    def journal_mode(self) -> str:
        """当前 journal_mode（WAL 建库后应为 'wal'；只读介质降级时可能为 'delete'）。"""
        with self._lock:
            return str(self._conn.execute("PRAGMA journal_mode").fetchone()[0])
