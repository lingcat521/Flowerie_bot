"""第四批审计配置域回归测试（v4.1.0）。

覆盖：
- ConfigStore / ConfigService：MCP_SERVERS 结构化脱敏（导出/审计/脚本展示）
- 连接参数 cref_ 引用导出/导入往返与缺失引用校验
- import_toml 连接参数预览 ok/revision 语义
- 迁移回滚（D/E 阶段失败）不残留 config_values/config_audit/凭据
- 迁移 .env 不做 ${VAR} 展开、短密钥脱敏不含任何明文字符
- CredentialService 惰性过期 / check_expiry 返回值 / revoked 终态 / register 失败清理
- 日志 extra/异常/stack 脱敏、Metrics 并发精确计数
- config_schema secret 分类与显式清空语义；.env 明文密码迁移契约
- validate_config 的 MCP 校验不受 reranker 分支影响
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from src.config import validate_config
from src.config_store.credentials import CredentialService, FileVaultBackend
from src.config_store.store import ConfigStore, is_secret_key
from src.migration import apply_migration, build_migration_plan
from src.repositories.account_repository import AccountRepository
from src.repositories.settings_repository import SettingsRepository
from src.services.config_schema import SCHEMA
from src.services.config_service import ConfigService, is_hashed_password, verify_password
from src.utils.logging_setup import JsonFormatter, TextFormatter
from src.utils.metrics import Counter, Histogram
from tests.test_config_service import FakeSettings, _FakeRepo

_SECRET = "sk-mcp-SUPER-SECRET-TOKEN-123"
_PASSWORD = "pw-mcp-SUPER-SECRET-456"
_HEADER_VALUE = "hdr-mcp-SUPER-SECRET-789"
_MCP_PAYLOAD = [
    {
        "name": "srv-bearer",
        "url": "https://mcp.example.com/sse",
        "auth": {"type": "bearer", "token": _SECRET},
    },
    {
        "name": "srv-basic",
        "url": "https://mcp2.example.com/mcp",
        "auth": {"type": "basic", "username": "alice", "password": _PASSWORD},
    },
    {
        "name": "srv-header",
        "url": "https://mcp3.example.com/mcp",
        "auth": {"type": "header", "name": "X-Custom", "value": _HEADER_VALUE},
    },
]


# ---------- MCP_SERVERS 结构化脱敏 ----------

def test_mcp_servers_export_audit_and_service_display_redact_embedded_auth(tmp_path):
    store = ConfigStore(str(tmp_path / "config_store.db"))
    try:
        payload = json.dumps(_MCP_PAYLOAD, ensure_ascii=False)
        store.set("global", "", "MCP_SERVERS", payload, actor="admin")
        second = json.dumps([{"name": "srv2", "url": "https://mcp4.example.com/mcp",
                              "auth": {"type": "bearer", "token": "sk-batch-secret-000111"}}],
                            ensure_ascii=False)
        preview = store.batch_set([{"scope_kind": "global", "scope_id": "", "key": "MCP_SERVERS",
                                    "value": second}], default_actor="admin")
        assert all(entry["ok"] for entry in preview)

        exported = store.export_toml(redact=True)
        for secret in (_SECRET, _PASSWORD, _HEADER_VALUE, "sk-batch-secret-000111"):
            assert secret not in exported
        assert "<redacted>" in exported
        assert "mcp4.example.com" in exported and "srv2" in exported

        audit = store.audit_log(key="MCP_SERVERS")
        assert len(audit) == 2
        dumped = json.dumps(audit, ensure_ascii=False)
        for secret in (_SECRET, _PASSWORD, _HEADER_VALUE, "sk-batch-secret-000111"):
            assert secret not in dumped
        assert "<redacted>" in dumped
        # 导出文件导回：脱敏值跳过（不把 <redacted> 写回覆盖既有凭据）
        fresh = ConfigStore(str(tmp_path / "fresh.db"))
        try:
            imported = fresh.import_toml(exported, dry_run=True)
            assert all(entry["key"] != "MCP_SERVERS" for entry in imported)
        finally:
            fresh.close()
    finally:
        store.close()

    svc = ConfigService(FakeSettings(MCP_SERVERS=json.dumps(_MCP_PAYLOAD, ensure_ascii=False)), _FakeRepo())
    entry = next(c for c in svc.list_configs() if c["key"] == "MCP_SERVERS")
    for secret in (_SECRET, _PASSWORD, _HEADER_VALUE):
        assert secret not in entry["current"]
    assert "<redacted>" in entry["current"]
    assert "mcp.example.com" in entry["current"]
    # 配置页/编辑路径取实际值仍可读（仅展示层结构化脱敏）
    assert _SECRET in svc.get_value("MCP_SERVERS")


# ---------- 连接参数 cref_ 引用 ----------

def test_connection_params_credential_refs_roundtrip_and_missing_ref(tmp_path):
    assert is_secret_key("ws_token_ref") is False
    assert is_secret_key("access_token_ref") is False

    store = ConfigStore(str(tmp_path / "src.db"))
    try:
        store.set_connection_param("conn_1", "api_base", "http://127.0.0.1:3000")
        store.set_connection_param("conn_1", "ws_token_ref", "cref_abc12345")
        store.set_connection_param("conn_1", "token", "placeholder-conn-token")
        exported = store.export_toml(redact=True)
        assert 'ws_token_ref = "cref_abc12345"' in exported
        assert 'api_base = "http://127.0.0.1:3000"' in exported
        assert "placeholder-conn-token" not in exported
        assert 'token = "<redacted>"' in exported

        fresh = ConfigStore(str(tmp_path / "fresh.db"))
        try:
            preview = fresh.import_toml(exported)
            conn_entries = [e for e in preview if e["scope_kind"] == "connection_params"]
            by_key = {e["key"]: e for e in conn_entries}
            assert by_key["ws_token_ref"]["ok"] is True
            assert by_key["api_base"]["ok"] is True
            assert "token" not in by_key  # 脱敏值跳过
            params = fresh.list_connection_params("conn_1")
            assert params == {"api_base": "http://127.0.0.1:3000", "ws_token_ref": "cref_abc12345"}
        finally:
            fresh.close()
    finally:
        store.close()

    # 同库含 credential_refs 表：不存在的 cref_ 引用要报告缺失且不写入
    db_path = str(tmp_path / "with_cred.db")
    store2 = ConfigStore(db_path)
    creds = CredentialService(db_path, backend=FileVaultBackend(str(tmp_path / "vault.json")))
    try:
        missing = store2.import_toml('[connection_params.c1]\nws_token_ref = "cref_missing123"')
        entry = missing[-1]
        assert entry["scope_kind"] == "connection_params"
        assert entry["ok"] is False and entry["skipped"] is True
        assert "凭据引用不存在" in entry["error"]
        assert store2.get_connection_param("c1", "ws_token_ref") is None

        ref = creds.register("conn", "onebot_token", "tok-value")
        ok_entries = store2.import_toml(f'[connection_params.c2]\nws_token_ref = "{ref}"')
        entry2 = ok_entries[-1]
        assert entry2["ok"] is True and entry2["revision"] is not None
        assert store2.get_connection_param("c2", "ws_token_ref") == ref
    finally:
        creds.close()
        store2.close()


def test_import_toml_connection_ok_reflects_actual_application(tmp_path):
    store = ConfigStore(str(tmp_path / "config_store.db"))
    try:
        dry = store.import_toml(
            '[global]\nAI_ENABLED = false\n[connection_params.c]\nurl = "ws://dry"',
            dry_run=True,
        )
        conn_dry = next(e for e in dry if e["scope_kind"] == "connection_params")
        assert conn_dry["ok"] is True and conn_dry["revision"] is None
        assert store.get_connection_param("c", "url") is None

        mixed = store.import_toml(
            '[global]\nMAX_REPLY_LENGTH = 99999\n[connection_params.c]\nurl = "ws://mixed"'
        )
        conn_mixed = next(e for e in mixed if e["scope_kind"] == "connection_params")
        assert conn_mixed["ok"] is False and conn_mixed["skipped"] is True
        assert conn_mixed["error"]
        assert store.get_connection_param("c", "url") is None

        applied = store.import_toml(
            '[global]\nAI_ENABLED = false\n[connection_params.c]\nurl = "ws://real"'
        )
        assert all(e["ok"] for e in applied), applied
        conn_applied = next(e for e in applied if e["scope_kind"] == "connection_params")
        assert conn_applied["revision"] is not None
        assert store.get_connection_param("c", "url") == "ws://real"
        assert store.get("global", "", "AI_ENABLED") is False
    finally:
        store.close()


def test_config_store_transaction_rolls_back_values_and_audit(tmp_path):
    store = ConfigStore(str(tmp_path / "config_store.db"))
    try:
        with pytest.raises(RuntimeError):
            with store.transaction(write=True):
                store.set("global", "", "MAX_REPLY_LENGTH", 55)
                store.set_connection_param("conn_tx", "url", "ws://tx")
                raise RuntimeError("boom")
        assert store.list_scope_values("global", "") == {}
        assert store.audit_log() == []
        assert store.list_connection_params("conn_tx") == {}
    finally:
        store.close()


# ---------- 迁移 ----------

class _MemoryBackend:
    def __init__(self):
        self.store = {}

    @property
    def name(self):
        return "memory_test"

    def get(self, ref_id):
        return self.store.get(ref_id)

    def put(self, ref_id, value):
        self.store[ref_id] = value

    def delete(self, ref_id):
        self.store.pop(ref_id, None)


def _legacy_root(tmp_path, extra=""):
    root = tmp_path / "legacy"
    (root / "data").mkdir(parents=True, exist_ok=True)
    (root / ".env").write_text(
        "BOT_QQ=123456789\n"
        "DEEPSEEK_API_KEY=sk-testsecret-abcdef123456\n"
        "CONTEXT_SIZE=500\n"
        "USER_COOLDOWN=7\n"
        "NAPCAT_WS_MODE=forward\n"
        "NAPCAT_WS_URL=ws://127.0.0.1:3001\n"
        + extra,
        encoding="utf-8",
    )
    return root


def _three_stores(tmp_path):
    data = tmp_path / "fresh"
    data.mkdir(exist_ok=True)
    account_repo = AccountRepository(str(data / "identity.db"))
    config_store = ConfigStore(str(data / "config_store.db"))
    credential_service = CredentialService(str(data / "config_store.db"), backend=_MemoryBackend())
    return account_repo, config_store, credential_service


def _assert_clean_after_rollback(result, account_repo, config_store, credential_service):
    assert result.status == "error"
    assert result.errors and "回滚" in result.errors[0]
    assert config_store.list_scope_values("global", "") == {}
    assert config_store.audit_log() == []
    assert config_store.applied_migrations() == set()
    assert credential_service.list() == []
    assert account_repo.list() == []
    if result.created_connection_id:
        assert config_store.list_connection_params(result.created_connection_id) == {}


def test_migration_rollback_on_record_migration_failure_clears_config_and_audit(tmp_path, monkeypatch):
    plan = build_migration_plan(_legacy_root(tmp_path))
    account_repo, config_store, credential_service = _three_stores(tmp_path)
    try:
        def boom(*args, **kwargs):
            raise RuntimeError("injected failure at migration_state step")

        monkeypatch.setattr(config_store, "record_migration", boom)
        result = apply_migration(
            plan, account_repo=account_repo, config_store=config_store,
            credential_service=credential_service,
        )
        _assert_clean_after_rollback(result, account_repo, config_store, credential_service)
    finally:
        account_repo.close()
        config_store.close()
        credential_service.close()


def test_migration_rollback_on_connection_param_failure_clears_config_and_audit(tmp_path, monkeypatch):
    plan = build_migration_plan(_legacy_root(tmp_path))
    account_repo, config_store, credential_service = _three_stores(tmp_path)
    try:
        def boom(*args, **kwargs):
            raise RuntimeError("injected failure at connection_params step")

        monkeypatch.setattr(config_store, "set_connection_param", boom)
        result = apply_migration(
            plan, account_repo=account_repo, config_store=config_store,
            credential_service=credential_service,
        )
        _assert_clean_after_rollback(result, account_repo, config_store, credential_service)
    finally:
        account_repo.close()
        config_store.close()
        credential_service.close()


def test_migration_env_does_not_interpolate_environment_variables(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", "/home/secret-eval")
    root = _legacy_root(tmp_path, extra='MCP_AUTH_PASSWORD="p@ss${HOME}"\n')
    plan = build_migration_plan(root)
    assert plan.raw_values["DEEPSEEK_API_KEY"] == "sk-testsecret-abcdef123456"
    assert plan.raw_values["MCP_AUTH_PASSWORD"] == "p@ss${HOME}"
    assert "secret-eval" not in plan.raw_values["MCP_AUTH_PASSWORD"]


def test_migration_mask_short_secrets_never_exposes_characters(tmp_path):
    root = _legacy_root(tmp_path, extra="MCP_AUTH_PASSWORD=abc\n")
    plan = build_migration_plan(root)
    item = next(i for i in plan.items if i.key == "MCP_AUTH_PASSWORD")
    assert item.old_value == "已配置(长度=3)"
    assert "abc" not in item.old_value
    item2 = next(i for i in plan.items if i.key == "DEEPSEEK_API_KEY")
    assert item2.old_value == "已配置(长度=26)"
    assert "sk-t" not in item2.old_value


# ---------- CredentialService ----------

def test_credentials_lazy_expiry_and_check_expiry_returns_expired_status(tmp_path):
    svc = CredentialService(str(tmp_path / "config_store.db"),
                            backend=FileVaultBackend(str(tmp_path / "vault.json")))
    try:
        past = time.time() - 10
        ref = svc.register("old", "api_key", "secret-abc", expires_at=past)
        assert svc.status(ref)["status"] == "configured"
        assert svc.resolve(ref) is None  # 未手工调用 check_expiry 也拒绝返回明文
        assert svc.status(ref)["status"] == "expired"

        ref2 = svc.register("old2", "oauth_refresh", "v", expires_at=past)
        rows = svc.check_expiry()
        assert [r["ref_id"] for r in rows] == [ref2]
        assert rows[0]["status"] == "expired"
        assert svc.status(ref2)["status"] == "expired"

        fresh = svc.register("fresh", "api_key", "fresh-value", expires_at=time.time() + 3600)
        assert svc.resolve(fresh) == "fresh-value"
        assert svc.check_expiry() == []
    finally:
        svc.close()


def test_credentials_revoked_is_terminal_and_register_failure_leaves_no_orphan(tmp_path):
    db_path = str(tmp_path / "config_store.db")
    vault_path = str(tmp_path / "vault.json")
    backend = FileVaultBackend(vault_path)
    svc = CredentialService(db_path, backend=backend)
    try:
        ref = svc.register("x", "password", "p1")
        svc.revoke(ref)
        with pytest.raises(ValueError, match="撤销"):
            svc.rotate(ref, "v2")
        assert svc.status(ref)["status"] == "revoked"
        assert svc.resolve(ref) is None

        with pytest.raises(ValueError, match="JSON"):
            svc.register("bad", "api_key", "orphan-secret", metadata={"bad": object()})
        assert svc.list() == [svc.status(ref)]
        if os.path.exists(vault_path):
            with open(vault_path, encoding="utf-8") as fh:
                vault = json.loads(fh.read())
            assert "orphan-secret" not in json.dumps(vault)
            assert ref not in vault  # revoked 已删明文
    finally:
        svc.close()


# ---------- 日志 / Metrics ----------

def _make_record(msg, *, exc_info=None, extra=None, stack_info=None):
    rec = logging.LogRecord("test", logging.ERROR, __file__, 10, msg, (), exc_info)
    rec.stack_info = stack_info
    for key, value in (extra or {}).items():
        setattr(rec, key, value)
    return rec


def test_logging_redacts_extra_exception_and_stack_info():
    try:
        raise ValueError("upstream failed with sk-EXCsecret987654321")
    except ValueError:
        exc_info = sys.exc_info()
    rec = _make_record(
        "safe message",
        exc_info=exc_info,
        extra={
            "api_key": "sk-EXTRAsecret123456789",
            "token": "Bearer EXTRAsecretabcdef",
            "safe": "normal value",
            "nested": {"password": "pass-EXTRAsecret", "note": "Bearer NESTEDsecret123456"},
            "detail": "url?token=QUERYSECRET123456",
        },
        stack_info="Stack traceback sk-STACKsecret123456789",
    )
    text = TextFormatter().format(rec)
    payload = json.loads(JsonFormatter().format(rec))
    secrets = (
        "sk-EXTRAsecret123456789", "EXTRAsecretabcdef", "sk-EXCsecret987654321",
        "pass-EXTRAsecret", "NESTEDsecret123456", "QUERYSECRET123456",
        "sk-STACKsecret123456789",
    )
    rendered = text + json.dumps(payload, ensure_ascii=False)
    for secret in secrets:
        assert secret not in rendered
    assert "safe message" in text and "normal value" in text
    assert payload["api_key"] == "***"
    assert payload["token"] == "***"
    assert payload["nested"]["password"] == "***"
    assert "Bearer ***" in payload["nested"]["note"]
    assert "sk-***" in payload["exc"]


def test_metrics_counter_and_histogram_thread_safe_exact_counts():
    counter = Counter("batch4_counter", "test")
    hist = Histogram("batch4_hist", "test", buckets=(1.0,))
    old_interval = sys.getswitchinterval()
    errors = []

    def worker_counter():
        try:
            for _ in range(5000):
                counter.inc()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def worker_hist():
        try:
            for _ in range(3000):
                hist.observe(0.5)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    try:
        sys.setswitchinterval(1e-6)
        threads = [threading.Thread(target=worker_counter) for _ in range(8)]
        threads += [threading.Thread(target=worker_hist) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        sys.setswitchinterval(old_interval)
    assert not errors
    assert counter.snapshot()[()] == 40000
    snap = hist.snapshot()
    assert snap["batch4_hist_count"] == 12000
    assert snap["batch4_hist_sum"] == 6000.0


# ---------- config_schema / ConfigService ----------

def test_config_schema_sensitive_keys_marked_secret():
    for key, (_, ctype, is_secret, _, _) in SCHEMA.items():
        if key.endswith(("_KEY", "_TOKEN", "_SECRET", "_PASSWORD")) and not key.endswith("_NO_KEY"):
            assert ctype == "secret" and is_secret is True, key
    assert SCHEMA["MILKY_ACCESS_TOKEN"][1] == "secret"
    assert SCHEMA["MILKY_ACCESS_TOKEN"][2] is True
    assert SCHEMA["SEARCH_DEEPSEEK_API_KEY"][1] == "secret"
    assert SCHEMA["SEARCH_DEEPSEEK_API_KEY"][2] is True


def test_config_service_secret_blank_preserves_and_explicit_clear():
    original = "sk-search-dedicated-987654"
    cfg = FakeSettings(SEARCH_DEEPSEEK_API_KEY=original, MILKY_ACCESS_TOKEN="milky-secret-token-1234")
    repo = _FakeRepo()
    svc = ConfigService(cfg, repo)
    by_key = {c["key"]: c for c in svc.list_configs()}
    assert by_key["SEARCH_DEEPSEEK_API_KEY"]["secret"] is True
    assert by_key["SEARCH_DEEPSEEK_API_KEY"]["type"] == "secret"
    assert original not in by_key["SEARCH_DEEPSEEK_API_KEY"]["current"]
    assert by_key["MILKY_ACCESS_TOKEN"]["secret"] is True
    assert "milky-secret-token-1234" not in by_key["MILKY_ACCESS_TOKEN"]["current"]

    ok, _ = svc.update_many({"SEARCH_DEEPSEEK_API_KEY": "", "SEARCH_MAX_RESULTS": "4"})
    assert ok is True
    assert svc.get_value("SEARCH_DEEPSEEK_API_KEY") == original
    assert cfg.SEARCH_DEEPSEEK_API_KEY == original

    ok, _ = svc.update_many({"SEARCH_DEEPSEEK_API_KEY": "", "clear_search_key": "true",
                             "SEARCH_MAX_RESULTS": "5"})
    assert ok is True
    assert svc.get_value("SEARCH_DEEPSEEK_API_KEY") == ""
    assert cfg.SEARCH_DEEPSEEK_API_KEY == ""
    assert cfg.SEARCH_MAX_RESULTS == 5

    ok, msg = svc.update("MILKY_ACCESS_TOKEN", "")
    assert ok is False and "未输入新值" in msg
    assert svc.get_value("MILKY_ACCESS_TOKEN") == "milky-secret-token-1234"
    assert svc.update("MILKY_ACCESS_TOKEN", "abc")[0] is False
    assert svc.update_many({"MILKY_ACCESS_TOKEN": ""})[0] is False
    assert svc.get_value("MILKY_ACCESS_TOKEN") == "milky-secret-token-1234"
    ok, _ = svc.update("MILKY_ACCESS_TOKEN", "milky-new-token-abcdef")
    assert ok is True
    assert cfg.MILKY_ACCESS_TOKEN == "milky-new-token-abcdef"


def test_config_service_migrates_env_plaintext_password_to_hash(tmp_path):
    repo = SettingsRepository(str(tmp_path / "settings.db"))
    try:
        cfg = FakeSettings(WEB_UI_USERNAME="admin", WEB_UI_PASSWORD="legacy-env-pass")
        svc = ConfigService(cfg, repo)
        assert repo.get_config("WEB_UI_PASSWORD") is None
        assert svc.admin_initialized() is True
        assert svc.migrate_plaintext_password("admin", "legacy-env-pass") is True
        stored = repo.get_config("WEB_UI_PASSWORD")
        assert stored is not None and is_hashed_password(stored)
        assert stored != "legacy-env-pass"
        assert verify_password("legacy-env-pass", stored)
        assert repo.get_config("WEB_UI_USERNAME") == "admin"
        assert cfg.WEB_UI_PASSWORD == stored
        assert svc.admin_initialized() is True
        # 已是哈希：不重复写入
        assert svc.migrate_plaintext_password("admin", "legacy-env-pass") is False
        assert repo.get_config("WEB_UI_PASSWORD") == stored

        # settings.db 存量明文依旧迁移
        repo.set_config("WEB_UI_PASSWORD", "secret123")
        assert svc.migrate_plaintext_password("admin", "secret123") is True
        stored2 = repo.get_config("WEB_UI_PASSWORD")
        assert is_hashed_password(stored2) and stored2 != "secret123"
        assert verify_password("secret123", stored2)
    finally:
        repo.close()


# ---------- validate_config MCP 校验 ----------

def _cfg(**overrides):
    base = dict(
        DEEPSEEK_API_KEY="sk-real-key-123456",
        BOT_QQ=10001,
        WS_PORT=3001,
        MAX_CONCURRENT_AI=3,
        AI_MAX_RETRIES=3,
        USER_COOLDOWN=5,
        BOT_COOLDOWN=2,
        NIGHT_SILENCE_START=0,
        NIGHT_SILENCE_END=8,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_validate_config_mcp_checks_independent_of_reranker():
    # reranker 开启 + MCP 关闭：MCP 参数不参与校验（不因 MCP_TIMEOUT=0 启动失败）
    validate_config(_cfg(
        BLOSSOM_MEMORY_ENABLED=True,
        BLOSSOM_MEMORY_RERANKER_ENABLED=True,
        BLOSSOM_MEMORY_RERANKER_MODEL="rerank-model",
        BLOSSOM_MEMORY_RERANKER_API_URL="https://rerank.example.com",
        MCP_ENABLED=False, MCP_TIMEOUT=0, MCP_ALLOWED_TOOLS="bad tool",
    ))
    # MCP 关闭且 reranker 关闭同样不校验 MCP 参数
    validate_config(_cfg(MCP_ENABLED=False, MCP_TIMEOUT=0, MCP_MAX_TOOL_CALLS=-1))
    # MCP 开启（reranker 关闭）：legacy 与多 server 路径都做通用校验
    with pytest.raises(ValueError, match="MCP_TIMEOUT"):
        validate_config(_cfg(MCP_ENABLED=True, MCP_SERVER_URL="https://mcp.example.com/mcp",
                             MCP_TIMEOUT=0, MCP_MAX_TOOL_CALLS=5, MCP_ALLOWED_TOOLS=""))
    with pytest.raises(ValueError, match="MCP_MAX_TOOL_CALLS"):
        validate_config(_cfg(
            MCP_ENABLED=True,
            MCP_SERVERS=json.dumps([{"name": "s", "url": "https://mcp.example.com/mcp"}]),
            MCP_MAX_TOOL_CALLS=-1,
        ))
    with pytest.raises(ValueError, match="MCP_ALLOWED_TOOLS"):
        validate_config(_cfg(
            MCP_ENABLED=True,
            MCP_SERVERS=json.dumps([{"name": "s", "url": "https://mcp.example.com/mcp",
                                     "allowed_tools": "web_search"}]),
            MCP_ALLOWED_TOOLS="bad tool",
        ))
    validate_config(_cfg(
        MCP_ENABLED=True,
        MCP_SERVERS=json.dumps([{"name": "s", "url": "https://mcp.example.com/mcp"}]),
        MCP_TIMEOUT=15, MCP_MAX_TOOL_CALLS=5, MCP_ALLOWED_TOOLS="web_search",
    ))
