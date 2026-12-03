"""2.19.7 → 3.0.0 迁移模块单测（design.md §8 验收第 5 条：本机完整验收）。

测试构造一份 2.19.7 样本（手工 .env + settings.db 待同步/app_config + 人格/插件 KV），
覆盖：来源分类 / 归属 / 脱敏 / 事务应用 / 幂等 / dry_run / 空数据 / keep_unknown。

测试不依赖任何真实 secret：涉及凭据键一律用占位串。
"""

from __future__ import annotations

import sqlite3

import pytest

from src.config_store import ConfigStore
from src.config_store.credentials import CredentialService, SecretBackend
from src.migration import (
    ACTION_BIND,
    ACTION_CREATE_ACCOUNT,
    ACTION_CREATE_CONNECTION,
    ACTION_CREDENTIAL_REF,
    ACTION_KEEP_UNKNOWN,
    ACTION_SET_CONFIG,
    SOURCE_APP_CONFIG,
    SOURCE_DEFAULT,
    SOURCE_MANUAL_ENV,
    SOURCE_PENDING_DB,
    MigrationPlan,
    apply_migration,
    build_migration_plan,
)
from src.repositories.account_repository import AccountRepository
from src.repositories.settings_repository import SettingsRepository

BOT_QQ = "123456789"
DEEPSEEK_KEY = "sk-testsecret-abcdef123456"
NAPCAT_TOKEN = "tok-napcat-secret-xyz"

_LEGACY_ENV = """\
# 手工编辑的 2.19.7 .env
BOT_QQ=123456789
DEEPSEEK_API_KEY=sk-testsecret-abcdef123456
DEEPSEEK_API_URL=https://api.deepseek.com/chat/completions
QQ_PROTOCOL=onebot
NAPCAT_WS_MODE=forward
NAPCAT_WS_URL=ws://127.0.0.1:3001
NAPCAT_ACCESS_TOKEN=tok-napcat-secret-xyz
CONTEXT_SIZE=500
BOT_NICKNAME=花璃
MEMORY_PATH=./data/memory.db
"""


class MemoryBackend(SecretBackend):
    """测试用 secret 后端（替代 FileVault，避免落盘文件）。"""

    def __init__(self) -> None:
        self._store: dict[str, str] = {}

    @property
    def name(self) -> str:
        return "memory_test"

    def get(self, ref_id: str) -> str | None:
        return self._store.get(ref_id)

    def put(self, ref_id: str, value: str) -> None:
        self._store[ref_id] = value

    def delete(self, ref_id: str) -> None:
        self._store.pop(ref_id, None)


@pytest.fixture()
def legacy_root(tmp_path):
    """构造 2.19.7 样本：.env（手工值 + secrets）+ settings.db（待同步 + app_config + 人格/插件 KV）。"""
    root = tmp_path / "legacy"
    (root / "data").mkdir(parents=True)
    (root / ".env").write_text(_LEGACY_ENV, encoding="utf-8")

    repo = SettingsRepository(str(root / "data" / "settings.db"))
    # app_config：已发布运行值（非待同步）；USER_COOLDOWN 恰好等于内置默认（5）
    repo.set_configs({"WEB_UI_PORT": "9090", "REPLY_PROBABILITY": "0.5", "CONTEXT_SIZE": "400", "USER_COOLDOWN": "5"})
    # app_config + 待同步（sync_env=True → app_config_env_pending）
    repo.set_configs({"MAX_REPLY_LENGTH": "50", "AI_ENABLED": "false"}, sync_env=True)
    repo.upsert_persona({"id": "custom1", "name": "自定义人格", "builtin": False, "description": "测试人格"})
    repo.set_global_persona_id("custom1")
    repo.set_group_persona_id(111, "custom1")
    repo.set_plugin_kv("demo", "k1", "v1")
    repo.close()
    return root


@pytest.fixture()
def three_stores(tmp_path):
    """3.0 侧三库（各自独立连接，对齐生产装配形态）。"""
    data = tmp_path / "fresh"
    data.mkdir()
    account_repo = AccountRepository(str(data / "identity.db"))
    config_store = ConfigStore(str(data / "config_store.db"))
    backend = MemoryBackend()
    credential_service = CredentialService(str(data / "config_store.db"), backend=backend)
    yield account_repo, config_store, credential_service
    account_repo.close()
    config_store.close()
    credential_service.close()


def _item_by_key(plan: MigrationPlan, key: str):
    return next((i for i in plan.items if i.key == key), None)


# ---------- 预览：来源分类 / 归属 / 脱敏 ----------


def test_build_plan_source_priority_and_classification(legacy_root):
    plan = build_migration_plan(legacy_root)

    # BOT_QQ：create_account，显示名来源跟随 BOT_QQ
    item = _item_by_key(plan, "BOT_QQ")
    assert item.action == ACTION_CREATE_ACCOUNT
    assert item.target_scope == "account:qq-default"
    assert item.source == SOURCE_MANUAL_ENV

    # 连接键：create_connection
    for key in ("NAPCAT_WS_URL", "NAPCAT_WS_MODE", "QQ_PROTOCOL"):
        assert _item_by_key(plan, key).action == ACTION_CREATE_CONNECTION
        assert _item_by_key(plan, key).target_scope == "connection:qq-default"

    # app_config（已发布运行值）优先于 manual_env：CONTEXT_SIZE 同时存在于两侧
    item = _item_by_key(plan, "CONTEXT_SIZE")
    assert item.source == SOURCE_APP_CONFIG
    assert item.old_value == "400"

    # 待同步项：pending_db 来源
    assert _item_by_key(plan, "MAX_REPLY_LENGTH").source == SOURCE_PENDING_DB
    assert _item_by_key(plan, "AI_ENABLED").source == SOURCE_PENDING_DB

    # 手工 .env 键：manual_env 来源
    assert _item_by_key(plan, "DEEPSEEK_API_URL").source == SOURCE_MANUAL_ENV

    # secret 全局键 → credential_ref
    item = _item_by_key(plan, "DEEPSEEK_API_KEY")
    assert item.action == ACTION_CREDENTIAL_REF
    assert item.target_scope == "global"

    # 默认值项存在（Settings 字段默认）
    item = _item_by_key(plan, "SEARCH_MAX_RESULTS")
    assert item.source == SOURCE_DEFAULT
    assert item.action == ACTION_SET_CONFIG

    # 未登记键 → keep_unknown
    item = _item_by_key(plan, "BOT_NICKNAME")
    assert item.action == ACTION_KEEP_UNKNOWN
    assert item.target_scope == "unknown"
    assert item.old_value == "花璃"  # 非 secret：可见，供人工裁决

    # self 绑定项
    bind = next(i for i in plan.items if i.action == ACTION_BIND)
    assert bind.target_scope == "account:qq-default"
    assert BOT_QQ in bind.key

    assert plan.bot_qq == BOT_QQ
    assert plan.has_2x_data


def test_build_plan_masks_secrets(legacy_root):
    plan = build_migration_plan(legacy_root)
    item = _item_by_key(plan, "DEEPSEEK_API_KEY")
    assert "已配置(长度=" in item.old_value
    assert DEEPSEEK_KEY[:4] in item.old_value
    assert DEEPSEEK_KEY not in item.old_value
    assert "***" in item.old_value
    # 连接 token 同样脱敏
    token_item = _item_by_key(plan, "NAPCAT_ACCESS_TOKEN")
    assert NAPCAT_TOKEN not in token_item.old_value

    # 所有项的脱敏视图都不含完整 secret
    for every in plan.items:
        assert DEEPSEEK_KEY not in every.old_value
        assert NAPCAT_TOKEN not in every.old_value

    # secret_refs 计划：含 key 名与 kind 映射
    ref_keys = {ref.key for ref in plan.secret_refs}
    assert "DEEPSEEK_API_KEY" in ref_keys
    assert "NAPCAT_ACCESS_TOKEN" in ref_keys
    deepseek_ref = next(r for r in plan.secret_refs if r.key == "DEEPSEEK_API_KEY")
    assert deepseek_ref.kind == "api_key"
    assert "DEEPSEEK_API_KEY" in deepseek_ref.label
    napcat_ref = next(r for r in plan.secret_refs if r.key == "NAPCAT_ACCESS_TOKEN")
    assert napcat_ref.kind == "onebot_token"


def test_build_plan_binding_descriptors(legacy_root):
    plan = build_migration_plan(legacy_root)
    kinds = {d.kind for d in plan.account_bindings}
    assert "personas" in kinds
    assert "group_persona" in kinds
    assert "plugin_kv" in kinds
    for descriptor in plan.account_bindings:
        assert descriptor.scope == "account:qq-default"
        assert "阶段六" in descriptor.note
    assert all(d.kind != "private_memory" for d in plan.account_bindings)  # PRIVATE_CHAT_ENABLED 默认关
    assert plan.unclaimed == []  # BOT_QQ 合法 → 无无人认领数据


# ---------- 应用：事务性 / 值正确 / secret 只在 vault ----------


def test_apply_full_migration(legacy_root, three_stores):
    account_repo, config_store, credential_service = three_stores
    plan = build_migration_plan(legacy_root)

    result = apply_migration(
        plan, account_repo=account_repo, config_store=config_store, credential_service=credential_service
    )

    assert result.status == "ok"
    assert not result.errors
    # 账号：恰好一个 QQ 账号，显示名 "QQ · <BOT_QQ>"
    accounts = account_repo.list("qq")
    assert len(accounts) == 1
    assert accounts[0].display_name == f"QQ · {BOT_QQ}"
    assert accounts[0].account_id == result.created_account_id

    # 连接：forward_ws / onebot11（由 NAPCAT_WS_MODE=forward 决定）
    connection = account_repo.get_connection(result.created_connection_id)
    assert connection.transport == "forward_ws"
    assert connection.protocol == "onebot11"

    # self 绑定：platform=qq, user_id=str(BOT_QQ)
    binding = account_repo.get_binding_by_self("qq", BOT_QQ)
    assert binding is not None
    assert binding.account_id == result.created_account_id
    assert binding.connection_id == result.created_connection_id

    # config 值正确（app_config 优先于 manual_env）
    assert config_store.get("global", "", "WEB_UI_PORT") == 9090
    assert config_store.get("global", "", "REPLY_PROBABILITY") == 0.5
    assert config_store.get("global", "", "CONTEXT_SIZE") == 400  # 400 覆盖 .env 的 500
    assert config_store.get("global", "", "MAX_REPLY_LENGTH") == 50
    assert config_store.get("global", "", "AI_ENABLED") is False

    # 等于内置默认值的键不落盘（resolved_by_default）：默认值由 BUILTIN_KEYS 承载
    # SEARCH_MAX_RESULTS：来源为 default（未在 2.x 配置）；USER_COOLDOWN：app_config 显式填了默认值 5
    assert config_store.get("global", "", "SEARCH_MAX_RESULTS") is None
    assert config_store.get("global", "", "USER_COOLDOWN") is None
    skipped_keys = {s.get("key") for s in result.skipped if s.get("reason") == "resolved_by_default"}
    assert "SEARCH_MAX_RESULTS" in skipped_keys
    assert "USER_COOLDOWN" in skipped_keys
    # 预览仍列出这些项（逐项比对有效值需要）
    assert _item_by_key(plan, "SEARCH_MAX_RESULTS").source == SOURCE_DEFAULT
    assert _item_by_key(plan, "USER_COOLDOWN").source == SOURCE_APP_CONFIG

    # secret：config 全局值只是 ref_id；明文只在 vault
    config_key_value = config_store.get("global", "", "DEEPSEEK_API_KEY")
    assert isinstance(config_key_value, str)
    assert config_key_value.startswith("cref_")
    assert DEEPSEEK_KEY not in config_key_value
    assert credential_service.resolve(config_key_value) == DEEPSEEK_KEY

    # config_values 表内任何明文都不含 secret（表级扫描见下方独立用例）

    # 连接参数：全部归 connection_params 表
    params = config_store.list_connection_params(result.created_connection_id)
    assert params["ws_url"] == "ws://127.0.0.1:3001"
    assert params["ws_auth_mode"] == "header"
    assert params["access_token_ref"].startswith("cref_")
    assert credential_service.resolve(params["access_token_ref"]) == NAPCAT_TOKEN
    # 连接参数不进 config_values（不参与继承）
    assert config_store.get("global", "", "NAPCAT_WS_URL") is None

    # migration_state 与审计（actor=migration）
    assert "3.0.0" in config_store.applied_migrations()
    audit = config_store.audit_log(key="DEEPSEEK_API_KEY")
    assert audit and audit[0]["actor"] == "migration"

    # keep_unknown 项不落盘
    assert config_store.get("global", "", "BOT_NICKNAME") is None


def test_secret_not_in_config_values_plaintext(legacy_root, three_stores, tmp_path):
    """secret 只在 vault，不在 config_values 的任何明文里。"""
    account_repo, config_store, credential_service = three_stores
    plan = build_migration_plan(legacy_root)
    result = apply_migration(
        plan, account_repo=account_repo, config_store=config_store, credential_service=credential_service
    )
    assert result.status == "ok"

    db_path = str(tmp_path / "fresh" / "config_store.db")
    raw = sqlite3.connect(db_path)
    try:
        rows = raw.execute("SELECT scope_kind, scope_id, key, value FROM config_values").fetchall()
        for _kind, _sid, key, value in rows:
            assert DEEPSEEK_KEY not in value, f"secret 明文泄漏到 config_values: {key}"
            assert NAPCAT_TOKEN not in value, f"token 明文泄漏到 config_values: {key}"
    finally:
        raw.close()


def test_apply_idempotent(legacy_root, three_stores):
    """重复迁移只产生一份账号（幂等）。"""
    account_repo, config_store, credential_service = three_stores
    plan = build_migration_plan(legacy_root)
    first = apply_migration(
        plan, account_repo=account_repo, config_store=config_store, credential_service=credential_service
    )
    assert first.status == "ok"

    # 重建计划（2.x 数据未变）再 apply：already_migrated，账号数仍为 1
    plan_again = build_migration_plan(legacy_root)
    second = apply_migration(
        plan_again, account_repo=account_repo, config_store=config_store, credential_service=credential_service
    )
    assert second.status == "already_migrated"
    assert len(account_repo.list("qq")) == 1
    assert len(credential_service.list()) == 2  # DEEPSEEK_API_KEY + NAPCAT_ACCESS_TOKEN
    assert second.created_account_id is None
    assert not second.created_ref_ids


def test_apply_dry_run_no_writes(legacy_root, three_stores):
    account_repo, config_store, credential_service = three_stores
    plan = build_migration_plan(legacy_root)

    result = apply_migration(
        plan, account_repo=account_repo, config_store=config_store, credential_service=credential_service, dry_run=True
    )

    assert result.status == "dry_run"
    assert result.created_account_id is None
    assert account_repo.list() == []
    assert account_repo.list_platforms() == []
    assert config_store.list_scope_values("global", "") == {}
    assert "3.0.0" not in config_store.applied_migrations()
    assert credential_service.list() == []
    assert result.applied_items  # 预览有内容
    assert result.errors == []


def test_no_2x_data_safe_skip(tmp_path):
    """无 2.x 数据（无 .env 且无 settings.db）时 plan 为空，apply 安全跳过。"""
    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    plan = build_migration_plan(empty_root)
    assert plan.items == []
    assert plan.has_2x_data is False
    assert plan.bot_qq is None

    data = tmp_path / "fresh"
    data.mkdir()
    account_repo = AccountRepository(str(data / "identity.db"))
    config_store = ConfigStore(str(data / "config_store.db"))
    credential_service = CredentialService(str(data / "config_store.db"), backend=MemoryBackend())
    try:
        result = apply_migration(
            plan, account_repo=account_repo, config_store=config_store, credential_service=credential_service
        )
        assert result.status == "skipped"
        assert account_repo.list() == []
        assert "3.0.0" not in config_store.applied_migrations()
        # 跳过后重新跑真实迁移仍可进行（未写迁移标记）
        assert plan.has_2x_data is False
    finally:
        account_repo.close()
        config_store.close()
        credential_service.close()


def test_keep_unknown_items_preserved(legacy_root):
    """未知键完整保留（脱敏），不丢失、不落盘。"""
    plan = build_migration_plan(legacy_root)
    unknown = [i for i in plan.items if i.action == ACTION_KEEP_UNKNOWN]
    assert unknown
    keys = {i.key for i in unknown}
    assert "BOT_NICKNAME" in keys
    assert "MEMORY_PATH" in keys
    # 未在 sources 出现的键（如 TOXIC_API_KEY 未设置）不进入计划，无幽灵项
    assert _item_by_key(plan, "TOXIC_API_KEY") is None


def test_unregistered_secret_key_planned_as_credential_ref(tmp_path):
    """未登记的 secret 键（有值）→ credential_ref，脱敏列出，apply 建引用但不写配置。"""
    root = tmp_path / "secret-unknown"
    (root / "data").mkdir(parents=True)
    (root / ".env").write_text(
        "BOT_QQ=111111111\nDEEPSEEK_API_KEY=sk-x\nMCP_AUTH_PASSWORD=mpw-test-123\n", encoding="utf-8"
    )
    plan = build_migration_plan(root)
    item = _item_by_key(plan, "MCP_AUTH_PASSWORD")
    assert item.action == ACTION_CREDENTIAL_REF
    assert "mpw-test-123" not in item.old_value
    assert "已配置(长度=" in item.old_value
    assert "未登记键" in item.note
    ref = next(r for r in plan.secret_refs if r.key == "MCP_AUTH_PASSWORD")
    assert ref.kind == "password"


def test_apply_milky_connection(tmp_path, three_stores):
    """QQ_PROTOCOL=milky → transport=http_poll / protocol=milky，参数走 connection_params。"""
    root = tmp_path / "milky"
    (root / "data").mkdir(parents=True)
    (root / ".env").write_text(
        "BOT_QQ=987654321\nDEEPSEEK_API_KEY=sk-milky-test\nQQ_PROTOCOL=milky\n"
        "MILKY_API_BASE=http://127.0.0.1:8080\nMILKY_EVENT_URL=ws://127.0.0.1:8080/event\n"
        "MILKY_ACCESS_TOKEN=milky-tok-1\n",
        encoding="utf-8",
    )

    plan = build_migration_plan(root)
    conn_item = _item_by_key(plan, "QQ_PROTOCOL")
    assert conn_item.action == ACTION_CREATE_CONNECTION

    account_repo, config_store, credential_service = three_stores
    result = apply_migration(
        plan, account_repo=account_repo, config_store=config_store, credential_service=credential_service
    )
    assert result.status == "ok"
    connection = account_repo.get_connection(result.created_connection_id)
    assert connection.protocol == "milky"
    assert connection.transport == "http_poll"
    params = config_store.list_connection_params(result.created_connection_id)
    assert params["api_base"] == "http://127.0.0.1:8080"
    assert params["event_url"] == "ws://127.0.0.1:8080/event"
    assert params["access_token_ref"].startswith("cref_")
    assert credential_service.resolve(params["access_token_ref"]) == "milky-tok-1"


def test_apply_rolls_back_on_credential_failure(legacy_root, three_stores):
    """落盘阶段失败 → 显式回滚本次新增（凭据/身份/配置全部不残留）。"""
    account_repo, config_store, credential_service = three_stores
    plan = build_migration_plan(legacy_root)

    class FlakyCredentialService(CredentialService):
        def __init__(self, inner: CredentialService):
            super().__init__(":memory:", backend=MemoryBackend())
            self._inner = inner
            self._calls = 0

        def register(self, label, kind, value=None, **kwargs):
            self._calls += 1
            if self._calls >= 2:  # 第一个 ref 成功、第二个失败
                raise RuntimeError("vault 模拟故障")
            return self._inner.register(label, kind, value, **kwargs)

        def delete(self, ref_id):
            self._inner.delete(ref_id)

        def list(self):
            return self._inner.list()

    flaky = FlakyCredentialService(credential_service)
    result = apply_migration(plan, account_repo=account_repo, config_store=config_store, credential_service=flaky)

    assert result.status == "error"
    assert result.errors
    assert "回滚" in result.errors[0]
    # 回滚后：无账号、无连接、无配置值、已建的第一个 ref 被删除、无迁移标记
    assert account_repo.list() == []
    assert config_store.list_scope_values("global", "") == {}
    assert credential_service.list() == []
    assert "3.0.0" not in config_store.applied_migrations()


def test_build_plan_missing_bot_qq(tmp_path):
    """BOT_QQ 缺失 → 警告 + 账号/绑定类数据无法归属。"""
    root = tmp_path / "no-bot"
    (root / "data").mkdir(parents=True)
    (root / ".env").write_text("DEEPSEEK_API_KEY=sk-orphan-test\n", encoding="utf-8")
    plan = build_migration_plan(root)
    assert plan.bot_qq is None
    assert any("BOT_QQ" in w for w in plan.warnings)
    bot = _item_by_key(plan, "BOT_QQ")
    assert bot is None  # 无 BOT_QQ 键则无 create_account 项
    # 已登记的 secret 键仍正常规划
    assert _item_by_key(plan, "DEEPSEEK_API_KEY").action == ACTION_CREDENTIAL_REF
