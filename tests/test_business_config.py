"""B4 账号配置（后端半边）单测：计划书 §三 B4 的必须证明项。

覆盖：
1. 保存（account 覆盖）→ 重启（新 ConfigStore 对象读同一 db）→ 生效；
2. 修改与恢复继承：account 覆盖 → 删除 account 值 → 回落 global / builtin；
   `effective` 的来源字段正确；`effective_report` 的 pending 级正确；
3. 非法值不生效：超范围 int / 非法 enum → 拒绝且旧值保留；
4. 保留期不误删其他账号：A/B 两账号各有过期与未过期数据，prune A →
   B 全在、A 只删过期的；retention 0=永久；
5. 注册幂等：register_business_keys 两次调用不破坏已写入值；
6. revision 冲突（ConfigConflictError）透传（UI 半边映射 409）；
7. 自动答复「一次只允许一条自动回复路径」的裁决口径。

全程本地 SQLite，不联网、不需要真机；未验证项见交接（真机/组合根接线）。
"""

from __future__ import annotations

import time

import pytest

from src.config_store import (
    SCOPE_GLOBAL,
    ConfigConflictError,
    ConfigStore,
)
from src.identity.session import SessionKey
from src.repositories.business_repository import BusinessRepository
from src.services.business_config import (
    AUTO_REPLY_POLICY_ALL,
    AUTO_REPLY_POLICY_ALLOWED_ONLY,
    AUTO_REPLY_POLICY_OFF,
    AUTO_REPLY_SESSIONS_KEY,
    BUSINESS_ENABLED_KEY,
    INBOX_RETENTION_DAYS_KEY,
    X_POLL_ENABLED_KEY,
    auto_reply_policy,
    auto_reply_sessions,
    auto_reply_targets,
    business_enabled,
    config_business_toggle,
    delete_account,
    effective,
    effective_report_for_account,
    inbox_retention_days,
    prune_inbox,
    register_business_keys,
    set_account,
    set_auto_reply_sessions,
    x_poll_enabled,
)

ACC_A = "acc_aaaa1111"
ACC_B = "acc_bbbb2222"
NOW = 2_000_000_000.0  # 确定性基准时钟（2003-05-18 附近，远离 time.time 干扰）


def _session_key(account_id: str, external_id: str) -> SessionKey:
    return SessionKey(account_id=account_id, conversation_type="group", external_id=external_id, scope_extra="")


@pytest.fixture()
def store(tmp_path):
    s = ConfigStore(str(tmp_path / "config_store.db"))
    yield s
    s.close()


@pytest.fixture()
def repo(tmp_path):
    r = BusinessRepository(str(tmp_path / "business.db"))
    yield r
    r.close()


# ---------- 1. 保存 → 重启 → 生效 ----------


def test_account_value_survives_restart(tmp_path):
    """account 覆盖写入 → 换一个 ConfigStore 对象（模拟重启）读同一 db → 生效值 + 来源正确。"""
    db_path = str(tmp_path / "config_store.db")
    first = ConfigStore(db_path)
    set_account(first, ACC_A, BUSINESS_ENABLED_KEY, True, actor="webui")
    first.close()

    second = ConfigStore(db_path)
    value, source = effective(second, ACC_A, BUSINESS_ENABLED_KEY)
    assert value is True
    assert source == f"account:{ACC_A}"
    assert business_enabled(second, ACC_A) is True
    # 审计留痕：actor 记入 config_audit
    actors = {
        row[0] for row in second._conn.execute("SELECT actor FROM config_audit WHERE key=?", (BUSINESS_ENABLED_KEY,))
    }
    assert "webui" in actors
    second.close()


def test_effective_source_builtin_and_global(store):
    """未写任何值 → builtin；写 global → global；写 account → account。"""
    value, source = effective(store, ACC_A, INBOX_RETENTION_DAYS_KEY)
    assert value == 30 and source == "builtin"

    store.set(SCOPE_GLOBAL, "", INBOX_RETENTION_DAYS_KEY, 15, actor="admin")
    value, source = effective(store, ACC_A, INBOX_RETENTION_DAYS_KEY)
    assert value == 15 and source == "global"

    set_account(store, ACC_A, INBOX_RETENTION_DAYS_KEY, 7)
    value, source = effective(store, ACC_A, INBOX_RETENTION_DAYS_KEY)
    assert value == 7 and source == f"account:{ACC_A}"


# ---------- 2. 修改与恢复继承 ----------


def test_delete_account_restores_inheritance(store):
    """account 覆盖 → 删除 account 值 → 回落 global；再删 global → 回落 builtin。"""
    store.set(SCOPE_GLOBAL, "", INBOX_RETENTION_DAYS_KEY, 15, actor="admin")
    set_account(store, ACC_A, INBOX_RETENTION_DAYS_KEY, 7)
    assert inbox_retention_days(store, ACC_A) == 7

    assert delete_account(store, ACC_A, INBOX_RETENTION_DAYS_KEY) is True
    value, source = effective(store, ACC_A, INBOX_RETENTION_DAYS_KEY)
    assert value == 15 and source == "global"
    # 再删一次：已无 account 值，返回 False（无变化）
    assert delete_account(store, ACC_A, INBOX_RETENTION_DAYS_KEY) is False

    assert store.delete(SCOPE_GLOBAL, "", INBOX_RETENTION_DAYS_KEY) is True
    value, source = effective(store, ACC_A, INBOX_RETENTION_DAYS_KEY)
    assert value == 30 and source == "builtin"


def test_effective_report_marks_pending_levels(store):
    """account 与 global 都写值时，effective_report 展示 account=effective、global=pending。"""
    store.set(SCOPE_GLOBAL, "", INBOX_RETENTION_DAYS_KEY, 15)
    set_account(store, ACC_A, INBOX_RETENTION_DAYS_KEY, 7)

    report = effective_report_for_account(store, ACC_A, INBOX_RETENTION_DAYS_KEY)
    assert report["key"] == INBOX_RETENTION_DAYS_KEY
    assert report["effective_value"] == 7
    assert report["effective_scope"] == f"account:{ACC_A}"
    assert report["inheritable"] is True
    assert report["pending_changes"] == 1
    by_scope = {(level["scope_kind"], level["scope_id"]): level for level in report["levels"]}
    assert by_scope[("account", ACC_A)]["state"] == "effective"
    assert by_scope[("global", "")]["state"] == "pending"
    # 删除 account 值后，global 升为 effective、pending 清零
    delete_account(store, ACC_A, INBOX_RETENTION_DAYS_KEY)
    report = effective_report_for_account(store, ACC_A, INBOX_RETENTION_DAYS_KEY)
    assert report["effective_value"] == 15
    assert report["effective_scope"] == "global"
    assert report["pending_changes"] == 0


# ---------- 3. 非法值不生效（旧值保留） ----------


def test_invalid_values_rejected_and_old_value_preserved(store):
    """超范围 int / 负数 / 非法 enum → 抛 ValueError，已写入的旧值不受影响。"""
    set_account(store, ACC_A, INBOX_RETENTION_DAYS_KEY, 7)
    with pytest.raises(ValueError):
        set_account(store, ACC_A, INBOX_RETENTION_DAYS_KEY, 36501)  # 超上限
    with pytest.raises(ValueError):
        set_account(store, ACC_A, INBOX_RETENTION_DAYS_KEY, -1)  # 低于下限
    assert inbox_retention_days(store, ACC_A) == 7

    set_account(store, ACC_A, "business.auto_reply_policy", AUTO_REPLY_POLICY_ALLOWED_ONLY)
    with pytest.raises(ValueError):
        set_account(store, ACC_A, "business.auto_reply_policy", "sometimes")
    assert auto_reply_policy(store, ACC_A) == AUTO_REPLY_POLICY_ALLOWED_ONLY


def test_global_builtin_keys_validate_too(store):
    """全局键的非法值同样在 store.set 处被拒（BUILTIN_KEYS 登记的 validation 生效）。"""
    store.set(SCOPE_GLOBAL, "", INBOX_RETENTION_DAYS_KEY, 10)
    with pytest.raises(ValueError):
        store.set(SCOPE_GLOBAL, "", INBOX_RETENTION_DAYS_KEY, 99999)
    with pytest.raises(ValueError):
        store.set(SCOPE_GLOBAL, "", "business.auto_reply_policy", "lazy")
    assert store.get(SCOPE_GLOBAL, "", INBOX_RETENTION_DAYS_KEY) == 10


def test_unregistered_key_write_raises_keyerror(store):
    """键登记闸：未登记的业务键写抛 KeyError（先正式登记再写）。"""
    with pytest.raises(KeyError):
        set_account(store, ACC_A, "business.unknown_key", 1)


# ---------- 4. 保留期不误删其他账号 ----------


def _seed_two_accounts(repo: BusinessRepository) -> None:
    """A/B 两账号各两条会话 + 消息：一条过期（NOW-100 天）、一条新鲜（NOW-1 天）。"""
    for account_id, external_id, days_ago, direction in (
        (ACC_A, "1001", 100, "inbound"),
        (ACC_A, "1002", 1, "inbound"),
        (ACC_B, "2001", 100, "inbound"),
        (ACC_B, "2002", 1, "outbound"),
    ):
        key = _session_key(account_id, external_id)
        when = NOW - days_ago * 86400.0
        repo.upsert_session(key, last_active_at=when)
        repo.record_message(
            key,
            direction=direction,
            source="test",
            upstream_message_id=f"up-{external_id}",
            event_kind="message",
            content_type="text",
            text=f"msg-{external_id}",
            created_at=when,
        )


def test_prune_inbox_is_account_scoped(repo):
    """prune A（保留 30 天）→ A 只删过期会话/消息；B 的过期与新鲜数据全在。"""
    _seed_two_accounts(repo)

    result = prune_inbox(repo, ACC_A, retention_days=30, now=NOW)

    assert result.account_id == ACC_A
    assert result.pruned is True
    assert result.retention_days == 30
    assert result.deleted_sessions == 1
    assert result.deleted_messages == 1
    assert result.total_deleted == 2
    assert result.cutoff == NOW - 30 * 86400.0

    # A：只剩新鲜会话 1002（其消息也在）
    remaining_a = {s.external_id for s in repo.list_sessions_by_account(ACC_A)}
    assert remaining_a == {"1002"}
    msgs_a = repo.list_messages(_session_key(ACC_A, "1002"))
    assert len(msgs_a) == 1 and msgs_a[0].text == "msg-1002"

    # B：过期与新鲜数据全都原样保留（跨账号零误删）
    remaining_b = {s.external_id for s in repo.list_sessions_by_account(ACC_B)}
    assert remaining_b == {"2001", "2002"}
    for external_id in ("2001", "2002"):
        assert len(repo.list_messages(_session_key(ACC_B, external_id))) == 1


def test_prune_inbox_zero_retention_is_noop(repo):
    """retention_days=0 为永久保留：任何账号都不删。"""
    _seed_two_accounts(repo)
    result = prune_inbox(repo, ACC_A, retention_days=0, now=NOW)
    assert result.pruned is False
    assert result.deleted_sessions == 0 and result.deleted_messages == 0
    assert len(repo.list_sessions_by_account(ACC_A)) == 2
    assert len(repo.list_sessions_by_account(ACC_B)) == 2


def test_prune_inbox_negative_retention_raises(repo):
    """负保留期非法（与配置库 validation min 0 同口径）。"""
    with pytest.raises(ValueError):
        prune_inbox(repo, ACC_A, retention_days=-1, now=NOW)


def test_prune_inbox_removes_orphaned_messages(repo):
    """会话被判过期后，其消息即使 created_at 较新也随会话一并清理（无悬挂引用）。"""
    old = _session_key(ACC_A, "1001")
    repo.upsert_session(old, last_active_at=NOW - 100 * 86400.0)
    # 消息时间很新，但所属会话已过期：先删会话 → 悬挂消息由 delete_messages_without_session 收尾
    repo.record_message(
        old,
        direction="inbound",
        source="test",
        upstream_message_id="up-orphan",
        event_kind="message",
        content_type="text",
        text="orphan",
        created_at=NOW,
    )
    repo.record_message(
        old,
        direction="inbound",
        source="test",
        upstream_message_id="up-orphan2",
        event_kind="message",
        content_type="text",
        text="orphan2",
        created_at=NOW - 100 * 86400.0,
    )

    result = prune_inbox(repo, ACC_A, retention_days=30, now=NOW)
    assert result.deleted_sessions == 1
    assert result.deleted_messages == 2
    assert repo.list_sessions_by_account(ACC_A) == []


def test_prune_uses_configured_retention_end_to_end(store, repo):
    """端到端口径：从配置库读生效保留期 → prune（account 覆盖 10 天）。"""
    _seed_two_accounts(repo)
    set_account(store, ACC_A, INBOX_RETENTION_DAYS_KEY, 10)

    retention = inbox_retention_days(store, ACC_A)
    assert retention == 10
    result = prune_inbox(repo, ACC_A, retention, now=NOW)
    assert result.deleted_sessions == 1
    # B 不受影响
    assert len(repo.list_sessions_by_account(ACC_B)) == 2


# ---------- 5. 注册幂等 ----------


def test_register_business_keys_idempotent_preserves_values(store):
    """register_business_keys 调两次：元数据更新、已写入取值不丢、返回条数一致。"""
    register_business_keys(store)
    set_account(store, ACC_A, AUTO_REPLY_SESSIONS_KEY, ["s1", "s2"])
    set_account(store, ACC_A, X_POLL_ENABLED_KEY, True)
    assert x_poll_enabled(store, ACC_A) is True

    n = register_business_keys(store)
    assert n == 2
    # 已写入的账号值原样保留（register_keys 只 UPSERT 元数据，不碰 config_values）
    assert auto_reply_sessions(store, ACC_A) == ["s1", "s2"]
    assert x_poll_enabled(store, ACC_A) is True


def test_account_keys_not_inheritable_no_leak(store):
    """账号级非继承键不参与继承：给 global 写值不会影响 account 的生效读取。"""
    # auto_reply_sessions 是 account 作用域非继承键：未写时回落内置默认（空清单）
    assert auto_reply_sessions(store, ACC_A) == []
    set_auto_reply_sessions(store, ACC_A, [f"{ACC_A}|group|1001|", f"{ACC_A}|group|1001|", ""])
    assert auto_reply_sessions(store, ACC_A) == [f"{ACC_A}|group|1001|"]
    # B 账号读不到 A 的清单（账号隔离）
    assert auto_reply_sessions(store, ACC_B) == []


# ---------- 6. revision 冲突透传 ----------


def test_conflict_error_passthrough(store):
    """expect_revision 与当前不符 → ConfigConflictError 透传（UI 半边映射 409）。"""
    rev = set_account(store, ACC_A, INBOX_RETENTION_DAYS_KEY, 7)
    with pytest.raises(ConfigConflictError):
        set_account(store, ACC_A, INBOX_RETENTION_DAYS_KEY, 9, expect_revision=rev + 99)
    # 用正确 revision 能写入
    assert set_account(store, ACC_A, INBOX_RETENTION_DAYS_KEY, 9, expect_revision=rev) == rev + 1
    assert inbox_retention_days(store, ACC_A) == 9


# ---------- 7. 自动答复单路径 + 业务开关取数 ----------


def test_auto_reply_targets_single_path(store):
    """off → []；allowed_only → 清单；all → None（全部）。政策是唯一开关。"""
    # 默认 off
    assert auto_reply_policy(store, ACC_A) == AUTO_REPLY_POLICY_OFF
    assert auto_reply_targets(store, ACC_A) == []

    set_auto_reply_sessions(store, ACC_A, [f"{ACC_A}|group|1001|"])
    # 政策仍为 off：清单不生效（一次只允许一条自动回复路径）
    assert auto_reply_targets(store, ACC_A) == []

    set_account(store, ACC_A, "business.auto_reply_policy", AUTO_REPLY_POLICY_ALLOWED_ONLY)
    assert auto_reply_targets(store, ACC_A) == [f"{ACC_A}|group|1001|"]

    set_account(store, ACC_A, "business.auto_reply_policy", AUTO_REPLY_POLICY_ALL)
    assert auto_reply_targets(store, ACC_A) is None


def test_config_business_toggle_defaults_and_overrides(store):
    """组合根 toggle：默认关；account 开 → True；异常账号（键未登记场景已兜底）→ False。"""
    toggle = config_business_toggle(store)
    assert toggle(ACC_A) is False

    set_account(store, ACC_A, BUSINESS_ENABLED_KEY, True)
    assert toggle(ACC_A) is True

    # global 开 + account 未写 → 也生效（继承）
    delete_account(store, ACC_A, BUSINESS_ENABLED_KEY)
    store.set(SCOPE_GLOBAL, "", BUSINESS_ENABLED_KEY, True)
    assert toggle(ACC_A) is True
    assert toggle(ACC_B) is True  # B 账号继承全局开


def test_effective_report_for_account_key_unregistered(store):
    """未登记键的 effective_report 与 resolve 同样抛 KeyError（UI 半边需处理）。"""
    with pytest.raises(KeyError):
        effective_report_for_account(store, ACC_A, "business.ghost_key")


def test_clock_defaults_to_wall_time(repo):
    """不传 now 时用 time.time 作基准：10 天前的数据在 7 天保留期下被判过期。"""
    key = _session_key(ACC_A, "1001")
    repo.upsert_session(key, last_active_at=time.time() - 10 * 86400.0)
    repo.record_message(
        key,
        direction="inbound",
        source="t",
        upstream_message_id="up-live",
        event_kind="message",
        content_type="text",
        text="live",
        created_at=time.time() - 10 * 86400.0,
    )
    result = prune_inbox(repo, ACC_A, retention_days=7)
    assert result.pruned is True
    assert result.deleted_sessions == 1
    assert result.deleted_messages == 1
