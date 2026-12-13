"""config_store 单测：DDL 幂等 / 类型校验 / 继承层级 / env_managed 保护 /
revision 冲突 / 审计 / batch 预览 / 连接参数独立性 / TOML 脱敏导出导入。

测试不依赖任何真实 secret：涉及凭据键一律用占位串。
"""

from __future__ import annotations

import sqlite3

import pytest

from src.config_store import (
    BUILTIN_KEYS,
    ENV_MANAGED_KEYS,
    REDACTED,
    SCOPE_GLOBAL,
    ConfigConflictError,
    ConfigKey,
    ConfigStore,
    EnvManagedError,
    effective_report,
    resolve,
    validate_value,
)
from src.config_store.schema import normalize_value

ACC = "acc_aabbccdd"
PLATFORM = "qq"
CONV = f"{ACC}|group|123456|"


@pytest.fixture()
def store(tmp_path):
    s = ConfigStore(str(tmp_path / "config_store.db"))
    yield s
    s.close()


# ---------- DDL 与注册 ----------
def test_ddl_idempotent_and_tables(tmp_path):
    db_path = str(tmp_path / "config_store.db")
    first = ConfigStore(db_path)
    first.set("global", "", "MAX_REPLY_LENGTH", 42)
    first.close()
    # 重复打开（DDL 再跑一遍 + 键再注册一遍）必须幂等，既有取值不丢
    second = ConfigStore(db_path)
    tables = {row[0] for row in second._conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"config_keys", "config_values", "config_audit",
            "connection_params", "migration_state"} <= tables
    assert second.get("global", "", "MAX_REPLY_LENGTH") == 42
    second.close()


def test_register_keys_idempotent(store):
    before = len(store.list_keys())
    assert before == len(BUILTIN_KEYS) + len(ENV_MANAGED_KEYS)
    # 重复注册同批键：不报错、条数不变
    n = store.register_keys(BUILTIN_KEYS)
    assert n == len(BUILTIN_KEYS)
    assert len(store.list_keys()) == before


def test_builtin_keys_have_builtin_source(store):
    for meta in store.list_keys(source="builtin"):
        assert meta.source == "builtin"
    env_keys = store.list_keys(source="env_managed")
    assert {m.key for m in env_keys} == {"FLOWERIE_DATA_DIR", "WS_HOST", "WS_PORT",
                                         "LOG_LEVEL", "LOG_FORMAT"}


# ---------- 类型校验 ----------
def test_validate_value_int_bool_float():
    assert validate_value(ConfigKey("X", value_type="int", validation={"type": "int", "min": 1, "max": 10}), 5)[0]
    ok, err = validate_value(ConfigKey("X", value_type="int", validation={"type": "int", "min": 1, "max": 10}), 0)
    assert not ok and "不能小于 1" in err
    ok, err = validate_value(ConfigKey("X", value_type="int", validation={"type": "int"}), "abc")
    assert not ok and "必须是整数" in err
    ok, err = validate_value(ConfigKey("X", value_type="int", validation={"type": "int"}), True)
    assert not ok
    ok, err = validate_value(ConfigKey("X", value_type="float",
                                        validation={"type": "float", "min": 0.0, "max": 1.0}), 0.5)
    assert ok and not err


def test_validate_value_bool_variants():
    key = ConfigKey("X", value_type="bool", validation={"type": "bool"})
    for good in (True, "true", "FALSE", "yes", "off", 1, 0):
        assert validate_value(key, good)[0], good
    for bad in ("maybe", 2, None, 1.5):
        assert not validate_value(key, bad)[0], bad


def test_validate_value_enum_and_regex():
    key = ConfigKey("X", value_type="enum", validation={"type": "enum", "enum": ["auto", "native"]})
    ok, err = validate_value(key, "AUTO")
    assert ok and normalize_value(key, "AUTO") == "auto"
    ok, err = validate_value(key, "weird")
    assert not ok and "必须是" in err
    regex_key = ConfigKey("X", value_type="str", validation={"type": "str", "regex": r"^https?://.+"})
    assert validate_value(regex_key, "http://127.0.0.1:8080/v1")[0]
    assert not validate_value(regex_key, "ftp://x")[0]


def test_validate_value_json_and_list_int():
    json_key = ConfigKey("X", value_type="json", validation={"type": "json"})
    assert normalize_value(json_key, '{"a": [1, 2]}') == {"a": [1, 2]}
    assert normalize_value(json_key, {"b": 1}) == {"b": 1}
    assert not validate_value(json_key, "{not json")[0]
    list_key = ConfigKey("X", value_type="list_int",
                         validation={"type": "list_int", "min": 0, "max": 3})
    assert normalize_value(list_key, "1, 2, 3") == [1, 2, 3]
    assert normalize_value(list_key, "[7]") == [7]
    ok, err = validate_value(list_key, [1, 2, 3, 4])
    assert not ok and "列表长度" in err  # max=3 约束长度
    ok, err = validate_value(list_key, "1,x")
    assert not ok and "非法元素" in err


# ---------- 继承层级 ----------
def test_inheritance_ladder_hit_highest_level(store):
    key = "REPLY_PROBABILITY"  # inheritable=True，float 0~1
    # 从粗到细各放一个值
    store.set("global", "", key, 0.1)                     # 全局默认
    store.set("platform", PLATFORM, key, 0.2)             # 软件默认
    store.set("account", ACC, key, 0.3)                   # 账号覆盖
    store.set("conversation", CONV, key, 0.4)             # 会话覆盖
    value, source = resolve(store, "conversation", CONV, key, platform_id=PLATFORM)
    assert value == 0.4
    assert source == f"conversation:{CONV}"
    # 撤掉会话级 → 命中账号级
    store.delete("conversation", CONV, key)
    value, source = resolve(store, "conversation", CONV, key, platform_id=PLATFORM)
    assert value == 0.3 and source == f"account:{ACC}"
    # 再撤账号级 → 软件级
    store.delete("account", ACC, key)
    value, source = resolve(store, "conversation", CONV, key, platform_id=PLATFORM)
    assert value == 0.2 and source == f"platform:{PLATFORM}"
    # 软件级 → 全局
    store.delete("platform", PLATFORM, key)
    value, source = resolve(store, "conversation", CONV, key, platform_id=PLATFORM)
    assert value == 0.1 and source == "global"
    # 全局也没了 → 内置默认
    store.delete("global", "", key)
    value, source = resolve(store, "conversation", CONV, key, platform_id=PLATFORM)
    assert value == 0.35 and source == "builtin"


def test_inheritance_falls_back_without_platform_id(store):
    store.set("global", "", "USER_COOLDOWN", 9)
    store.set("account", ACC, "USER_COOLDOWN", 12)
    value, source = resolve(store, "account", ACC, "USER_COOLDOWN")  # 未给 platform_id：跳过软件级
    assert value == 12 and source == f"account:{ACC}"
    value, source = resolve(store, "global", "", "USER_COOLDOWN")
    assert value == 9 and source == "global"


def test_non_inheritable_key_only_own_scope(store):
    # 自造一个非继承键做可控验证（store.register_keys 支持）
    store.register_keys([ConfigKey("TEST_LOCAL_KEY", value_type="int",
                                   inheritable=False, validation={"type": "int"})])
    store.set("conversation", CONV, "TEST_LOCAL_KEY", 7)
    value, source = resolve(store, "account", ACC, "TEST_LOCAL_KEY")
    assert value is None and source == "builtin"  # account 作用域没有，不等同于继承
    value, source = resolve(store, "conversation", CONV, "TEST_LOCAL_KEY")
    assert value == 7


def test_effective_report_lists_levels(store):
    store.set("global", "", "MAX_REPLY_LENGTH", 50)
    store.set("account", ACC, "MAX_REPLY_LENGTH", 80)
    report = effective_report(store, "conversation", CONV, "MAX_REPLY_LENGTH",
                              platform_id=PLATFORM)
    labels = [level["label"] for level in report["levels"]]
    assert labels == [f"conversation:{CONV}", f"account:{ACC}",
                      f"platform:{PLATFORM}", "global"]
    states = {level["label"]: level["state"] for level in report["levels"]}
    assert states[f"account:{ACC}"] == "effective"
    assert states["global"] == "pending"
    assert report["effective_value"] == 80
    assert report["effective_scope"] == f"account:{ACC}"
    assert report["pending_changes"] == 1


# ---------- env_managed 保护 ----------
def test_env_managed_write_rejected_read_ok(store):
    with pytest.raises(EnvManagedError):
        store.set("global", "", "WS_PORT", 9999)
    with pytest.raises(EnvManagedError):
        store.delete("global", "", "LOG_LEVEL")
    # 批量里同样拒绝
    preview = store.batch_set([{"scope_kind": "global", "scope_id": "",
                                "key": "WS_PORT", "value": 9999}])
    assert preview[0]["ok"] is False and "env_managed" in preview[0]["error"]
    # 读取不报错：未写入时返回内置默认
    assert store.get("global", "", "WS_PORT") is None
    value, source = resolve(store, "global", "", "WS_PORT")
    assert value == 3001 and source == "builtin"


# ---------- revision 冲突 ----------
def test_revision_conflict_detection(store):
    rev1 = store.set("global", "", "MAX_REPLY_LENGTH", 50)
    assert rev1 == 1
    # 用旧 revision 写 → 冲突
    with pytest.raises(ConfigConflictError):
        store.set("global", "", "MAX_REPLY_LENGTH", 60, expect_revision=0)
    # 用当前 revision 写 → 成功，revision 递增
    rev2 = store.set("global", "", "MAX_REPLY_LENGTH", 60, expect_revision=rev1)
    assert rev2 == 2
    # 首次写入当前 revision 为 0：expect_revision=0 也可以
    assert store.set("account", ACC, "BOT_COOLDOWN", 7, expect_revision=0) == 1


# ---------- 审计 ----------
def test_audit_records_writes(store):
    store.set("global", "", "AI_ENABLED", False, actor="admin1")
    store.set("global", "", "AI_ENABLED", True, actor="admin2")
    store.delete("global", "", "AI_ENABLED", actor="admin1")
    entries = store.audit_log(key="AI_ENABLED")
    # 新到旧：delete / set True / set False
    assert len(entries) == 3
    assert entries[0]["new_value"] is None and entries[0]["old_value"] is True
    assert entries[0]["actor"] == "admin1"
    assert entries[0]["revision"] == 3
    assert entries[2]["old_value"] is None and entries[2]["new_value"] is False
    assert entries[2]["revision"] == 1
    assert entries[1]["revision"] == 2
    assert entries[0]["scope_kind"] == SCOPE_GLOBAL and entries[0]["scope_id"] == ""


# ---------- batch_set ----------
def test_batch_set_dry_run_does_not_persist(store):
    items = [
        {"scope_kind": "global", "scope_id": "", "key": "AI_ENABLED", "value": False},
        {"scope_kind": "account", "scope_id": ACC, "key": "USER_COOLDOWN", "value": 30},
    ]
    preview = store.batch_set(items, dry_run=True)
    assert all(entry["ok"] for entry in preview)
    assert preview[0]["new"] is False and preview[0]["old"] is None
    assert preview[1]["new"] == 30
    # 没落盘
    assert store.get("global", "", "AI_ENABLED") is None
    assert store.get("account", ACC, "USER_COOLDOWN") is None
    # 审计也没有
    assert store.audit_log() == []


def test_batch_set_atomic_rejects_invalid(store):
    items = [
        {"scope_kind": "global", "scope_id": "", "key": "AI_ENABLED", "value": False},
        {"scope_kind": "global", "scope_id": "", "key": "MAX_REPLY_LENGTH",
         "value": 99999},  # 超范围（max=1000）
    ]
    preview = store.batch_set(items)
    assert preview[0]["ok"] is True
    assert preview[1]["ok"] is False and "不能大于" in preview[1]["error"]
    # 非法条目导致整批不落盘
    assert store.get("global", "", "AI_ENABLED") is None


def test_batch_set_applies_and_increments_revision(store):
    store.set("global", "", "AI_ENABLED", False)
    items = [
        {"scope_kind": "global", "scope_id": "", "key": "AI_ENABLED", "value": True,
         "expect_revision": 1},
        {"scope_kind": "account", "scope_id": ACC, "key": "BOT_COOLDOWN", "value": 9},
    ]
    preview = store.batch_set(items)
    assert all(entry["ok"] for entry in preview)
    assert store.get("global", "", "AI_ENABLED") is True
    assert store.get("account", ACC, "BOT_COOLDOWN") == 9
    assert store.get_revision("global", "", "AI_ENABLED") == 2
    # 批内冲突（expect_revision 过期）不落盘
    bad = store.batch_set([
        {"scope_kind": "global", "scope_id": "", "key": "AI_ENABLED",
         "value": False, "expect_revision": 1},
    ])
    assert bad[0]["ok"] is False
    assert store.get("global", "", "AI_ENABLED") is True


# ---------- 连接参数独立 ----------
def test_connection_params_independent_from_inheritance(store):
    store.set_connection_param("conn_001", "url", "ws://127.0.0.1:3001")
    store.set_connection_param("conn_001", "token_ref", "cred_placeholder_001")
    assert store.get_connection_param("conn_001", "url") == "ws://127.0.0.1:3001"
    assert store.list_connection_params("conn_001")["token_ref"] == "cred_placeholder_001"
    # 不出现在任何作用域的配置表里
    assert store.get("account", ACC, "url") is None
    assert store.list_scope_values("account", ACC) == {}
    assert store.list_scope_values("global", "") == {}
    # 连接参数不参与继承解析：注册键的取值不受连接参数影响
    store.set("account", ACC, "AI_ENABLED", True)
    value, source = resolve(store, "account", ACC, "AI_ENABLED")
    assert value is True and source == f"account:{ACC}"
    # 未注册的键名解析直接报错（连接参数不会隐式成为配置键）
    with pytest.raises(KeyError):
        resolve(store, "account", ACC, "url")
    # 修改不影响 config_values 的键
    store.set_connection_param("conn_001", "url", "ws://10.0.0.2:3001")
    assert store.get_connection_param("conn_001", "url") == "ws://10.0.0.2:3001"
    # revision 冲突同样生效
    with pytest.raises(ConfigConflictError):
        store.set_connection_param("conn_001", "url", "x", expect_revision=99)
    # 删除连接参数不影响 config_values
    assert store.delete_connection_param("conn_001", "token_ref")
    assert "token_ref" not in store.list_connection_params("conn_001")
    assert store.list_scope_values("global", "") == {}


# ---------- TOML 导出 / 导入 ----------
def test_export_toml_redacts_secret_keys(store):
    store.set("global", "", "DEEPSEEK_API_KEY", "placeholder-secret-value")
    store.set("global", "", "DEEPSEEK_MODEL", "deepseek-flash")
    store.set("account", ACC, "MAX_REPLY_LENGTH", 66)
    store.set("platform", PLATFORM, "AI_ENABLED", False)
    store.set_connection_param("conn_002", "token", "placeholder-conn-token")
    text = store.export_toml(redact=True)
    assert f'DEEPSEEK_API_KEY = "{REDACTED}"' in text
    assert "placeholder-secret-value" not in text
    assert 'DEEPSEEK_MODEL = "deepseek-flash"' in text
    assert f'[account."{ACC}"]' in text and "MAX_REPLY_LENGTH = 66" in text
    assert '[platform."qq"]' in text and "AI_ENABLED = false" in text
    assert '[connection_params."conn_002"]' in text
    assert 'token = "<redacted>"' in text
    assert "placeholder-conn-token" not in text
    # redact=False 时原样导出（管理员本地调试用）
    plain = store.export_toml(redact=False)
    assert "placeholder-secret-value" in plain


def test_export_import_toml_roundtrip(store, tmp_path):
    store.set("global", "", "DEEPSEEK_MODEL", "deepseek-v4-pro")
    store.set("global", "", "DEEPSEEK_API_KEY", "placeholder-secret-value")
    store.set("account", ACC, "USER_COOLDOWN", 30)
    text = store.export_toml(redact=True)

    # 另一台「干净机器」：dry_run 只预览不落盘，redacted 值自动跳过
    fresh = ConfigStore(str(tmp_path / "imported.db"))
    preview = fresh.import_toml(text, dry_run=True)
    by_key = {entry["key"]: entry for entry in preview}
    assert "DEEPSEEK_API_KEY" not in by_key  # 脱敏值被跳过
    assert by_key["DEEPSEEK_MODEL"]["new"] == "deepseek-v4-pro"
    assert by_key["DEEPSEEK_MODEL"]["old"] is None
    assert by_key["USER_COOLDOWN"]["new"] == 30
    assert fresh.get("global", "", "DEEPSEEK_MODEL") is None  # dry_run 没落盘

    # 真导入：值回填、类型保留，redacted 键保持未设置（凭据由 vault 单独管理）
    preview = fresh.import_toml(text)
    assert all(entry["ok"] for entry in preview)
    assert fresh.get("global", "", "DEEPSEEK_MODEL") == "deepseek-v4-pro"
    assert fresh.get("account", ACC, "USER_COOLDOWN") == 30
    assert fresh.get("global", "", "DEEPSEEK_API_KEY") is None
    fresh.close()

    # 原店导入含 redacted 的导出文本：已有凭据不被 sentinel 覆盖
    store.import_toml(text)
    assert store.get("global", "", "DEEPSEEK_API_KEY") == "placeholder-secret-value"


def test_export_import_toml_conversation_scope(store, tmp_path):
    # conversation 作用域的 scope_id 含 "|"，导出为 quoted key，导入要原样还原
    store.set("conversation", CONV, "USER_COOLDOWN", 17)
    text = store.export_toml()
    assert f'[conversation."{CONV}"]' in text
    fresh = ConfigStore(str(tmp_path / "imported2.db"))
    preview = fresh.import_toml(text, dry_run=True)
    entry = next(e for e in preview if e["scope_kind"] == "conversation")
    assert entry["scope_id"] == CONV and entry["new"] == 17
    fresh.import_toml(text)
    assert fresh.get("conversation", CONV, "USER_COOLDOWN") == 17
    fresh.close()


def test_import_toml_validates_and_rejects_bad_values(store):
    text = """[global]
MAX_REPLY_LENGTH = 99999
"""
    preview = store.import_toml(text)  # 值非法进预览条目（结构性错误才抛 ValueError）
    assert preview[0]["ok"] is False
    assert "不能大于" in preview[0]["error"]
    assert store.get("global", "", "MAX_REPLY_LENGTH") is None  # 不落盘


def test_import_toml_dry_run_bool_and_types_preserved(store, tmp_path):
    text = """[global]
AI_ENABLED = false
CONTEXT_SIZE = 120
"""
    preview = store.import_toml(text, dry_run=True)
    assert preview[0]["new"] is False
    assert preview[1]["new"] == 120
    assert store.get("global", "", "AI_ENABLED") is None
    store.import_toml(text)
    assert store.get("global", "", "AI_ENABLED") is False
    assert store.get("global", "", "CONTEXT_SIZE") == 120


def test_import_toml_unknown_section(store):
    with pytest.raises(ValueError, match="未知配置节"):
        store.import_toml("[not_a_scope]\nX = 1\n")


# ---------- 迁移标记 ----------
def test_migration_state_roundtrip(store):
    assert "config_store.v1" not in store.applied_migrations()
    store.record_migration("config_store.v1", "initial schema")
    assert "config_store.v1" in store.applied_migrations()
    store.record_migration("config_store.v1", "again")  # 幂等
    assert len(store.applied_migrations()) == 1


# ---------- 未知键 / 非法作用域 ----------
def test_unknown_key_and_bad_scope(store):
    with pytest.raises(KeyError):
        store.set("global", "", "NO_SUCH_KEY", 1)
    with pytest.raises(ValueError):
        store.set("galaxy", "", "AI_ENABLED", True)
    with pytest.raises(ValueError):
        store.set("global", "not-empty", "AI_ENABLED", True)


def test_store_get_scope_values_and_audit_shape(store):
    store.set("global", "", "SPLIT_REPLY_ENABLED", False)
    values = store.list_scope_values("global", "")
    assert values == {"SPLIT_REPLY_ENABLED": False}
    entries = store.audit_log()
    assert len(entries) == 1
    assert entries[0]["new_value"] is False


def test_wal_journal_mode(store, tmp_path):
    row = store._conn.execute("PRAGMA journal_mode").fetchone()
    assert row[0].lower() == "wal"
    # 连接可用（sqlite3.Row 工厂）
    assert isinstance(store._conn.execute("SELECT 1").fetchone(), sqlite3.Row)


def test_dotted_backup_keys_roundtrip(store, tmp_path):
    store.set("global", "", "memory.cleanup_enabled", True)
    store.set_connection_param("local", "network.timeout", "30")
    with ConfigStore(str(tmp_path / "restored.db")) as fresh:
        result = fresh.import_toml(store.export_toml())
        assert all(row["ok"] for row in result)
        assert fresh.get("global", "", "memory.cleanup_enabled") is True
        assert fresh.list_connection_params("local") == {"network.timeout": "30"}


def test_restore_old_unquoted_key_backup(store):
    entries = store.import_toml('[global]\nmemory.cleanup_keep = 8\n[connection_params.local]\nnetwork.timeout = "20"')
    assert all(row["ok"] for row in entries)
    assert store.get("global", "", "memory.cleanup_keep") == 8
    assert store.get_connection_param("local", "network.timeout") == "20"


@pytest.mark.parametrize("payload", ['"plain text"', '{"a.b":[null,"x"]}', "null"])
def test_json_backup_preserves_types(store, tmp_path, payload):
    meta = ConfigKey(key="PAYLOAD", value_type="json")
    store.register_keys([meta])
    store.set("global", "", "PAYLOAD", payload)
    with ConfigStore(str(tmp_path / "json.db")) as fresh:
        fresh.register_keys([meta])
        result = fresh.import_toml(store.export_toml())
        assert all(row["ok"] for row in result)
        assert fresh.get_with_revision("global", "", "PAYLOAD") == store.get_with_revision("global", "", "PAYLOAD")


def test_backup_control_chars_roundtrip(store):
    store.set_connection_param("local", "label", "hello\x01there\x7f")
    store.import_toml(store.export_toml())
    assert store.get_connection_param("local", "label") == "hello\x01there\x7f"


def test_invalid_config_does_not_apply_connection_params(store):
    result = store.import_toml('[global]\nMAX_REPLY_LENGTH=99999\n[connection_params.test]\nurl="new"')
    assert not all(entry["ok"] for entry in result)
    assert store.get_connection_param("test", "url") is None


def test_connection_failure_rolls_back_entire_import(store):
    store._conn.execute("""CREATE TRIGGER interrupt_import BEFORE INSERT ON connection_params
        WHEN NEW.key='stop' BEGIN SELECT RAISE(ABORT, 'stop import'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        store.import_toml('[global]\nAI_ENABLED=false\n[connection_params.test]\nurl="new"\nstop="true"')
    assert store.get("global", "", "AI_ENABLED") is None
    assert store.list_connection_params("test") == {}
    assert store.audit_log() == []


def test_batch_repeated_key_audits_previous_step(store):
    item = {"scope_kind": "global", "scope_id": "", "key": "USER_COOLDOWN"}
    changes = [dict(item, value=5), dict(item, value=7, expect_revision=1)]
    assert store.batch_set(changes, dry_run=True)[1]["old"] == 5
    store.batch_set(changes)
    assert store.audit_log()[0]["old_value"] == 5


def test_two_connections_cannot_both_accept_same_revision(tmp_path):
    path = str(tmp_path / "conflict.db")
    with ConfigStore(path) as first, ConfigStore(path) as second:
        first.set("global", "", "USER_COOLDOWN", 4)
        second._conn.execute("PRAGMA busy_timeout=0")
        accepted = []

        def competing_write(sql):
            if sql.lstrip().startswith("INSERT INTO config_values"):
                try:
                    second.set("global", "", "USER_COOLDOWN", 9, expect_revision=1)
                except sqlite3.OperationalError:
                    return  # 第一个写事务尚未提交
                accepted.append("second")

        first._conn.set_trace_callback(competing_write)
        first.set("global", "", "USER_COOLDOWN", 5, expect_revision=1)
        first._conn.set_trace_callback(None)
        assert accepted == []
        with pytest.raises(ConfigConflictError):
            second.set("global", "", "USER_COOLDOWN", 9, expect_revision=1)
        assert [r["revision"] for r in first.audit_log()] == [2, 1]
