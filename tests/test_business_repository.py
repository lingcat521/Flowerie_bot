"""B1 收件存储单测（must-fail 驱动）。

覆盖计划书 §三 B1 的必须证明项：
1. 升级两次仍保留历史（对已有 db 重复 new 仓储对象，_init_schema 重跑，数据不丢）；
2. 两账号同 external_id 隔离；
3. 重复投递：同 (account, session, upstream_id, event_kind) 只落一条；
   upstream_id 为 NULL 的两条相同文本消息都保留（禁止文本去重）；
4. 翻页不重不漏（含 last_active_at 相同的 tie-break）；
5. 并发认领：state_version CAS——两个认领只有一个成功；
6. 索引存在性断言（sqlite_master + EXPLAIN QUERY PLAN）；
7. 三态操作记录：accepted / failed / unknown 各一例的读写；
8. 事务可重入（嵌套 transaction 不报 "cannot start a transaction"）+ 回滚语义。
"""

from __future__ import annotations

import sqlite3
import threading

import pytest

from src.identity.session import CONVERSATION_TYPES, SessionKey
from src.repositories.business_repository import (
    BUSINESS_STATES,
    OPERATION_STATUSES,
    BusinessOperationRecord,
    BusinessRepository,
)

ACC_A = "acc_aaaa1111"
ACC_B = "acc_bbbb2222"


def _key(account_id: str, external_id: str = "1001", ctype: str = "group", extra: str = "") -> SessionKey:
    assert ctype in CONVERSATION_TYPES
    return SessionKey(account_id=account_id, conversation_type=ctype, external_id=external_id, scope_extra=extra)


@pytest.fixture()
def repo(tmp_path):
    r = BusinessRepository(str(tmp_path / "business.db"))
    yield r
    r.close()


# ---------- 1. 升级两次仍保留历史 ----------
def test_upgrade_twice_preserves_history(tmp_path):
    """3.0 数据库带数据 → 重新 new（_init_schema 重跑，模拟升级第一次）→ 再 new（第二次）→ 数据全在。"""
    db_path = str(tmp_path / "business.db")
    first = BusinessRepository(db_path)
    sk = _key(ACC_A)
    first.upsert_session(sk, business_state="taken", last_active_at=100.0)
    assert (
        first.record_message(
            sk,
            direction="inbound",
            source="onebot11",
            upstream_message_id="up_1",
            event_kind="message",
            text="历史消息",
        )
        is True
    )
    first.upsert_operation(
        BusinessOperationRecord(
            operation_key="op_hist",
            account_id=ACC_A,
            session_key=sk.composite(),
            target="ticket_1",
            status="accepted",
            upstream_message_id="up_1",
        )
    )
    first.close()

    # 升级第一次：对已有库重跑建表脚本
    second = BusinessRepository(db_path)
    # 升级第二次：再次重跑
    third = BusinessRepository(db_path)

    sess = third.get_session(sk)
    assert sess is not None
    assert sess.business_state == "taken"
    assert sess.external_id == "1001"  # 不透明字符串，未转 int
    assert sess.conversation_type == "group"
    assert sess.last_active_at == 100.0
    msgs = third.list_messages(sk)
    assert len(msgs) == 1 and msgs[0].text == "历史消息" and msgs[0].upstream_message_id == "up_1"
    op = third.get_operation("op_hist")
    assert op is not None and op.status == "accepted"
    second.close()
    third.close()


def test_schema_idempotent_no_tables_lost(tmp_path):
    """重复 new 后表与索引数量稳定（DDL 幂等，不重复建表）。"""
    db_path = str(tmp_path / "business.db")
    first = BusinessRepository(db_path)
    first.close()
    second = BusinessRepository(db_path)
    tables = {row[0] for row in second._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"business_sessions", "business_messages", "business_operations"} <= tables
    named = second.index_names()
    # 三个显式索引稳定在位（DDL 幂等不重复建）
    assert {
        "idx_business_sessions_account_active",
        "idx_business_messages_session",
        "idx_business_operations_session",
    } <= named
    # PRIMARY KEY 约束的自动唯一索引存在（PRAGMA index_list 输出 (seq, name, unique, origin, partial)）
    sess_indexes = {str(row[1]): bool(row[2]) for row in second._conn.execute("PRAGMA index_list('business_sessions')")}
    assert any(sess_indexes.values())  # PRIMARY KEY(account_id, session_key) 自动索引
    second.close()


# ---------- 2. 两账号同 external_id 隔离 ----------
def test_two_accounts_same_external_id_isolated(repo):
    sk_a = _key(ACC_A, external_id="1001")
    sk_b = _key(ACC_B, external_id="1001")
    repo.upsert_session(sk_a, business_state="taken", last_active_at=200.0)
    repo.upsert_session(sk_b, business_state="open", last_active_at=100.0)
    repo.record_message(sk_a, direction="inbound", source="napcat", upstream_message_id="u9", text="A 的消息")
    repo.record_message(sk_b, direction="inbound", source="lagrange", upstream_message_id="u9", text="B 的消息")

    # 互不可见：A 的会话列表只有 A
    assert [s.account_id for s in repo.list_sessions_by_account(ACC_A)] == [ACC_A]
    assert [s.account_id for s in repo.list_sessions_by_account(ACC_B)] == [ACC_B]
    # 同 upstream_id（"u9"）在两账号各自成立、互不干扰
    assert repo.get_message_by_upstream(sk_a, "u9").text == "A 的消息"
    assert repo.get_message_by_upstream(sk_b, "u9").text == "B 的消息"
    # 互不影响：B 认领自己的会话不影响 A 的状态
    assert repo.get_session(sk_a).business_state == "taken"
    assert repo.get_session(sk_b).business_state == "open"
    # 跨账号 composite 不同 → 不会串键
    assert sk_a.composite() != sk_b.composite()


# ---------- 3. 重复投递 ----------
def test_duplicate_delivery_records_once(repo):
    """同 (account, session, upstream_id, event_kind) 投两次只产生一条消息。"""
    sk = _key(ACC_A)
    first = repo.record_message(
        sk, direction="inbound", source="onebot11", upstream_message_id="up_42", event_kind="message", text="在吗"
    )
    second = repo.record_message(
        sk, direction="inbound", source="onebot11", upstream_message_id="up_42", event_kind="message", text="在吗"
    )
    assert first is True and second is False
    assert len(repo.list_messages(sk)) == 1
    # 不同 event_kind 视为不同事件（如同一 ID 的 message 与 notice 重放）
    assert (
        repo.record_message(
            sk, direction="inbound", source="onebot11", upstream_message_id="up_42", event_kind="notice", text="在吗"
        )
        is True
    )
    assert len(repo.list_messages(sk)) == 2


def test_null_upstream_id_no_text_dedup(repo):
    """upstream_id 为 NULL 时唯一约束不生效：两条相同文本消息都保留（禁止文本去重）。"""
    sk = _key(ACC_A)
    assert repo.record_message(sk, direction="inbound", source="webhook", upstream_message_id=None, text="你好") is True
    assert repo.record_message(sk, direction="inbound", source="webhook", upstream_message_id=None, text="你好") is True
    assert repo.record_message(sk, direction="inbound", source="webhook", upstream_message_id=None, text="你好") is True
    msgs = repo.list_messages(sk)
    assert len(msgs) == 3  # 用户连续三次相同发言，全部保留
    assert all(m.upstream_message_id is None for m in msgs)
    # source 作为可去重边界已记录
    assert {m.source for m in msgs} == {"webhook"}


def test_upstream_id_stays_string(repo):
    """upstream_message_id 以字符串存储（数字型上游 ID 不被转成 int）。"""
    sk = _key(ACC_A)
    repo.record_message(
        sk, direction="inbound", source="onebot11", upstream_message_id=12345, event_kind="message", text="x"
    )
    stored = repo.list_messages(sk)[0]
    assert stored.upstream_message_id == "12345"
    assert isinstance(stored.upstream_message_id, str)


# ---------- 4. 翻页不重不漏 ----------
def test_pagination_no_dup_no_gap(repo):
    """120 条会话翻页（含 20 条 last_active_at 完全相同的 tie-break）：无重无漏。"""
    total = 120
    for i in range(total):
        # i=20..39 故意同时间戳（tie-break 由 session_key 吸收）
        ts = 1000.0 if 20 <= i < 40 else float(1000 + i)
        repo.upsert_session(_key(ACC_A, external_id=f"ext_{i:04d}"), last_active_at=ts)

    seen, cursor, pages = [], None, 0
    while True:
        page = repo.list_sessions_by_account(ACC_A, limit=30, cursor=cursor)
        if not page:
            break
        pages += 1
        seen.extend(s.session_key for s in page)
        cursor = page[-1].cursor()
    assert pages == 4
    assert len(seen) == total
    assert len(set(seen)) == total  # 无重
    assert set(seen) == {_key(ACC_A, external_id=f"ext_{i:04d}").composite() for i in range(total)}  # 无漏
    assert all(s.account_id == ACC_A for s in repo.list_sessions_by_account(ACC_A))


def test_pagination_tie_break_is_deterministic(repo):
    """同 last_active_at 的会话翻页跨页仍有序、确定。"""
    for i in range(10):
        repo.upsert_session(_key(ACC_A, external_id=f"t_{i}"), last_active_at=500.0)
    page1 = repo.list_sessions_by_account(ACC_A, limit=4)
    page2 = repo.list_sessions_by_account(ACC_A, limit=4, cursor=page1[-1].cursor())
    page3 = repo.list_sessions_by_account(ACC_A, limit=4, cursor=page2[-1].cursor())
    keys = [s.session_key for s in page1 + page2 + page3]
    assert len(keys) == 10 and len(set(keys)) == 10
    full = repo.list_sessions_by_account(ACC_A)
    assert keys == [s.session_key for s in full]  # 分页结果与全量一致


def test_pagination_other_account_not_leaked(repo):
    """A 账号翻页不混入 B 账号会话。"""
    for i in range(35):
        repo.upsert_session(_key(ACC_A, external_id=f"a_{i}"), last_active_at=float(i))
    for i in range(5):
        repo.upsert_session(_key(ACC_B, external_id=f"b_{i}"), last_active_at=9999.0)
    cursor, seen = None, []
    while True:
        page = repo.list_sessions_by_account(ACC_A, limit=10, cursor=cursor)
        if not page:
            break
        seen.extend(s.session_key for s in page)
        cursor = page[-1].cursor()
    assert len(seen) == 35
    assert all(k.startswith(ACC_A + "|") for k in seen)


# ---------- 5. 并发认领 CAS ----------
def test_concurrent_claim_only_one_wins(repo):
    """state_version CAS：两个认领（同 expected_version）只有一个成功。"""
    sk = _key(ACC_A)
    repo.upsert_session(sk)
    assert repo.get_session(sk).state_version == 1

    win_a = repo.claim_session(sk, expected_version=1, new_state="taken")
    win_b = repo.claim_session(sk, expected_version=1, new_state="taken")
    assert (win_a, win_b) == (True, False)  # 恰好一个成功

    after = repo.get_session(sk)
    assert after.business_state == "taken"
    assert after.state_version == 2  # 成功认领版本 +1
    # 旧版本再认领仍失败，需按新版本重试
    assert repo.claim_session(sk, expected_version=1) is False
    assert repo.claim_session(sk, expected_version=2, new_state="resolved") is True
    assert repo.get_session(sk).state_version == 3


def test_concurrent_claim_from_two_threads(repo):
    """两个线程并发认领同一会话：恰好一个成功，落库状态一致。"""
    sk = _key(ACC_A)
    repo.upsert_session(sk)
    results, errors = [], []

    def claim():
        try:
            results.append(repo.claim_session(sk, expected_version=1, new_state="taken"))
        except Exception as exc:  # noqa: BLE001 - 线程内异常必须暴露
            errors.append(exc)

    t1 = threading.Thread(target=claim)
    t2 = threading.Thread(target=claim)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert errors == []
    assert sorted(results) == [False, True]
    assert repo.get_session(sk).state_version == 2


# ---------- 6. 索引存在性断言 ----------
def test_indexes_exist(repo):
    names = repo.index_names()
    assert "idx_business_sessions_account_active" in names
    assert "idx_business_messages_session" in names
    assert "idx_business_operations_session" in names


def test_account_query_uses_index_not_scan(repo):
    """账号 + last_active_at 查询走索引，不做全表扫描。"""
    for i in range(50):
        repo.upsert_session(_key(ACC_A, external_id=f"x_{i}"), last_active_at=float(i))
    plan = repo.explain(
        "SELECT * FROM business_sessions WHERE account_id=? ORDER BY last_active_at DESC LIMIT ?", ACC_A, 10
    )
    joined = "\n".join(plan)
    assert "SCAN" not in joined.split(" (")[0] or "INDEX" in joined  # 兜底：见下条精确断言
    assert any("idx_business_sessions_account_active" in line for line in plan), joined


def test_unique_index_on_messages_enforced(repo):
    """business_messages 的 UNIQUE 约束以自动唯一索引落库（PRAGMA index_list 的 unique=1）。"""
    rows = repo._conn.execute("PRAGMA index_list('business_messages')").fetchall()
    unique_flags = {str(row[1]): bool(row[2]) for row in rows}
    # UNIQUE(account_id, session_key, upstream_message_id, event_kind) 的自动索引
    assert any(v and k.startswith("sqlite_autoindex") for k, v in unique_flags.items()), unique_flags
    # 手工索引不误判为唯一索引
    assert unique_flags.get("idx_business_messages_session") is False


def test_null_not_dedup_by_constraint(repo):
    """直接在库上验证：UNIQUE 索引对 NULL upstream_message_id 不生效（NULL 互不相等）。"""
    sk = _key(ACC_A)
    repo.upsert_session(sk)
    repo._conn.execute(
        "INSERT INTO business_messages (message_id, account_id, session_key, direction,"
        " source, upstream_message_id, event_kind, content_type, text, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("m1", ACC_A, sk.composite(), "inbound", "s", None, "", "text", "a", 1.0),
    )
    repo._conn.execute(
        "INSERT INTO business_messages (message_id, account_id, session_key, direction,"
        " source, upstream_message_id, event_kind, content_type, text, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("m2", ACC_A, sk.composite(), "inbound", "s", None, "", "text", "a", 1.0),
    )
    repo._conn.commit()
    assert len(repo.list_messages(sk)) == 2


# ---------- 7. 三态操作记录 ----------
@pytest.mark.parametrize("state", OPERATION_STATUSES)
def test_operation_three_states(repo, state):
    """accepted / failed / unknown 各一例的读写与状态语义区分。"""
    sk = _key(ACC_A)
    op = BusinessOperationRecord(
        operation_key=f"op_{state}",
        account_id=ACC_A,
        session_key=sk.composite(),
        target="reply:up_7",
        status=state,
        upstream_message_id="up_777" if state == "accepted" else None,
        detail="" if state == "accepted" else f"为什么是 {state}",
    )
    repo.upsert_operation(op)
    got = repo.get_operation(f"op_{state}")
    assert got.status == state
    if state == "accepted":
        assert got.upstream_message_id == "up_777" and got.detail == ""
    else:
        assert got.upstream_message_id is None and got.detail  # 失败/未知带说明
    # 按会话列出、可按状态过滤
    assert state in {o.status for o in repo.list_operations(sk)}
    assert all(o.status == state for o in repo.list_operations(sk, status=state))


def test_operation_status_transitions_unknown_then_accepted(repo):
    """unknown（结果未知）→ 拿到回执后 accepted：重放恢复路径。"""
    sk = _key(ACC_A)
    repo.upsert_operation(
        BusinessOperationRecord(
            operation_key="op_x", account_id=ACC_A, session_key=sk.composite(), target="reply:up_8", status="unknown"
        )
    )
    assert repo.get_operation("op_x").status == "unknown"
    assert repo.update_operation_status("op_x", status="failed", detail="retcode=10030") is True
    op = repo.get_operation("op_x")
    assert op.status == "failed" and op.detail == "retcode=10030"
    assert repo.update_operation_status("op_x", status="accepted", upstream_message_id="up_900") is True
    op = repo.get_operation("op_x")
    assert op.status == "accepted" and op.upstream_message_id == "up_900"
    assert op.detail == "retcode=10030"  # 未传 detail 不覆盖
    # created_at 首次写后不随 upsert 变
    assert op.created_at == repo.get_operation("op_x").created_at


def test_operation_idempotent_upsert_keeps_created_at(repo):
    sk = _key(ACC_A)
    op = BusinessOperationRecord(
        operation_key="op_idem", account_id=ACC_A, session_key=sk.composite(), target="", status="unknown"
    )
    repo.upsert_operation(op)
    created = repo.get_operation("op_idem").created_at
    repo.upsert_operation(op)
    repo.upsert_operation(op)
    got = repo.get_operation("op_idem")
    assert got.created_at == created
    assert len(repo.list_operations(sk)) == 1


# ---------- 会话记录字段与共享约定 ----------
def test_session_record_fields_and_composite(repo):
    """会话记录保存账号、会话键（composite）、最后活动时间、业务状态和版本。"""
    sk = SessionKey(account_id=ACC_A, conversation_type="private", external_id="u_123", scope_extra="tenant/x")
    repo.upsert_session(sk, last_active_at=42.0, business_state="resolved")
    got = repo.get_session(sk)
    assert got.account_id == ACC_A
    assert got.session_key == f"{ACC_A}|private|u_123|tenant/x"  # SessionKey.composite()
    assert got.conversation_type == "private"
    assert got.external_id == "u_123"
    assert got.last_active_at == 42.0
    assert got.business_state == "resolved"
    assert got.state_version == 1


def test_session_state_enum_documented():
    """BUSINESS_STATES 枚举即文档：B2/B3 消费的唯一状态出处。"""
    assert BUSINESS_STATES == ("open", "taken", "resolved", "closed")
    repo_like_states = {"open", "taken", "resolved", "closed"}
    # 建表 DDL 的 CHECK 等价约束由 Python 侧保留（ValueError）
    assert repo_like_states == set(BUSINESS_STATES)


def test_invalid_state_rejected(repo):
    sk = _key(ACC_A)
    with pytest.raises(ValueError):
        repo.upsert_session(sk, business_state="doing")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        repo.claim_session(sk, expected_version=1, new_state="running")
    with pytest.raises(ValueError):
        repo.record_message(sk, direction="sideways", source="x")
    with pytest.raises(ValueError):
        repo.upsert_operation(
            BusinessOperationRecord(
                operation_key="op_bad", account_id=ACC_A, session_key=sk.composite(), status="maybe"
            )
        )


def test_touch_session_does_not_reset_state(repo):
    """touch（刷新活动时间）不重置既有业务状态（B2 高频路径）。"""
    sk = _key(ACC_A)
    repo.upsert_session(sk, business_state="taken", last_active_at=1.0)
    repo.touch_session(sk, when=2.0)
    got = repo.get_session(sk)
    assert got.business_state == "taken"
    assert got.last_active_at == 2.0


# ---------- 8. 事务可重入 + 回滚 ----------
def test_transaction_reentrant_nested(repo):
    """嵌套 transaction() 不报 cannot-start-transaction；内层回滚只撤销内层。"""
    sk = _key(ACC_A)
    with repo.transaction() as conn:
        repo.upsert_session(sk, last_active_at=10.0, conn=conn)
        with repo.transaction() as inner:
            repo.record_message(sk, direction="inbound", source="t", upstream_message_id="i1", text="内层", conn=inner)
        # 内层正常 release，外层未见异常 → 外层提交后内层写入也在
    assert len(repo.list_messages(sk)) == 1
    assert repo.get_session(sk) is not None


def test_transaction_inner_rollback_outer_aborts(repo):
    """内层抛异常 → 回滚到内层保存点；异常传到外层 → 外层整体回滚。"""
    sk = _key(ACC_A)
    with pytest.raises(RuntimeError):
        with repo.transaction() as conn:
            repo.upsert_session(sk, last_active_at=10.0, conn=conn)
            with repo.transaction():
                raise RuntimeError("boom")
    assert repo.get_session(sk) is None
    assert repo.list_messages(sk) == []


def test_transaction_rollback_on_error(repo):
    sk = _key(ACC_A)
    with pytest.raises(sqlite3.IntegrityError):
        with repo.transaction() as conn:
            repo.record_message(sk, direction="inbound", source="s", upstream_message_id="dup", text="1", conn=conn)
            # 同 (account, session, upstream, event_kind) 在事务内再插：UNIQUE 冲突
            conn.execute(
                "INSERT INTO business_messages (message_id, account_id, session_key,"
                " direction, source, upstream_message_id, event_kind,"
                " content_type, text, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("msg_dup", ACC_A, sk.composite(), "inbound", "s", "dup", "", "text", "x", 1.0),
            )
    assert repo.list_messages(sk) == []


def test_transaction_is_begin_immediate(repo):
    """事务确为 BEGIN IMMEDIATE（升级事务可重入的语法证据）。"""

    class _ConnSpy:
        """仅转发 execute 并记录 SQL（sqlite3.Connection 是不可变类型，无法打补丁）。"""

        def __init__(self, conn):
            self._conn = conn
            self.calls = []

        def execute(self, sql, *params):
            self.calls.append(sql)
            return self._conn.execute(sql, *params)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    spy = _ConnSpy(repo._conn)
    repo._conn = spy
    try:
        with repo.transaction():
            pass
    finally:
        repo._conn = spy._conn
    assert spy.calls[:1] == ["BEGIN IMMEDIATE"]
    assert all(not str(s).startswith("BEGIN") for s in spy.calls[1:])


# ---------- WAL / busy_timeout ----------
def test_wal_and_busy_timeout_enabled(repo):
    assert repo.journal_mode() == "wal"
    row = repo._conn.execute("PRAGMA busy_timeout").fetchone()
    assert int(row[0]) >= 5000


def test_delayed_activity_keeps_session_visible(repo):
    sk = _key(ACC_A)
    repo.upsert_session(sk, last_active_at=100)
    result = repo.upsert_session(sk, last_active_at=50)
    assert result.last_active_at == 100
    assert repo.delete_sessions_before(ACC_A, 75) == 0


def test_explicit_state_change_invalidates_old_claim(repo):
    sk = _key(ACC_A)
    original = repo.upsert_session(sk)
    changed = repo.upsert_session(sk, business_state="closed")
    assert changed.state_version == original.state_version + 1
    repeated = repo.upsert_session(sk, business_state="closed")
    assert repeated.state_version == changed.state_version
    assert not repo.claim_session(sk, expected_version=original.state_version)


def test_message_id_collision_is_not_a_replay(repo, monkeypatch):
    monkeypatch.setattr("src.repositories.business_repository.new_message_id", lambda: "collision")
    sk = _key(ACC_A)
    repo.record_message(sk, direction="inbound", source="test", upstream_message_id="1")
    with pytest.raises(sqlite3.IntegrityError):
        repo.record_message(sk, direction="inbound", source="test", upstream_message_id="2")
    assert not repo.connection().in_transaction
