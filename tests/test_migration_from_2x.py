"""2.19.7 → 3.0.0 迁移模块单测（design.md §8 验收第 5 条：本机完整验收）。

测试构造一份 2.19.7 样本（手工 .env + settings.db 待同步/app_config + 人格/插件 KV），
覆盖：来源分类 / 归属 / 脱敏 / 事务应用 / 幂等 / dry_run / 空数据 / keep_unknown。

测试不依赖任何真实 secret：涉及凭据键一律用占位串。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Union, get_args, get_origin

import pytest

from src.config import Settings
from src.config_store import BUILTIN_KEY_MAP, SCOPE_GLOBAL, ConfigStore
from src.config_store.credentials import CredentialService, SecretBackend
from src.config_store.schema import SOURCE_BUILTIN, ConfigKey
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
    assert item.old_value == f"已配置(长度={len(DEEPSEEK_KEY)})"
    assert DEEPSEEK_KEY[:4] not in item.old_value  # 不再泄露任何前缀字符
    assert DEEPSEEK_KEY not in item.old_value
    assert "***" not in item.old_value
    # 连接 token 同样脱敏
    token_item = _item_by_key(plan, "NAPCAT_ACCESS_TOKEN")
    assert NAPCAT_TOKEN not in token_item.old_value
    assert token_item.old_value == f"已配置(长度={len(NAPCAT_TOKEN)})"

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


def test_build_plan_reads_remaining_tables_when_old_persona_schema_lacks_builtin(tmp_path):
    """A legacy optional table mismatch must not discard later plugin ownership data."""
    root = tmp_path / "legacy-schema"
    (root / "data").mkdir(parents=True)
    (root / ".env").write_text("BOT_QQ=123456789\n", encoding="utf-8")
    conn = sqlite3.connect(root / "data" / "settings.db")
    conn.executescript(
        "CREATE TABLE personas (id TEXT PRIMARY KEY, name TEXT NOT NULL);"
        "CREATE TABLE plugin_kv (plugin_id TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL);"
        "INSERT INTO personas VALUES ('old-persona', '旧人格');"
        "INSERT INTO plugin_kv VALUES ('old-plugin', 'k', 'secret-value');"
    )
    conn.commit()
    conn.close()

    plan = build_migration_plan(root)
    bindings = {item.kind: item.count for item in plan.account_bindings}
    assert bindings["personas"] == 1
    assert bindings["plugin_kv"] == 1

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
    # 未在 sources 出现、也未登记的键不进入计划，无幽灵项
    # （TOXIC_API_KEY 等已随配置库键注册表补全进入计划，改用仍未登记的示例键）
    assert _item_by_key(plan, "OPENAI_API_KEY") is None


def test_unregistered_secret_key_planned_as_credential_ref(tmp_path):
    """未登记的 secret 键（有值）→ credential_ref，脱敏列出，apply 建引用但不写配置。"""
    root = tmp_path / "secret-unknown"
    (root / "data").mkdir(parents=True)
    # MCP_AUTH_* 已登记进 BUILTIN_KEYS（配置库键注册表补全），这里改用仍未登记的 secret 示例键
    (root / ".env").write_text(
        "BOT_QQ=111111111\nDEEPSEEK_API_KEY=sk-x\nOPENAI_API_KEY=sk-openai-test-123\n", encoding="utf-8"
    )
    plan = build_migration_plan(root)
    item = _item_by_key(plan, "OPENAI_API_KEY")
    assert item.action == ACTION_CREDENTIAL_REF
    assert "sk-openai-test-123" not in item.old_value
    assert "已配置(长度=" in item.old_value
    assert "未登记键" in item.note
    ref = next(r for r in plan.secret_refs if r.key == "OPENAI_API_KEY")
    assert ref.kind == "api_key"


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


# ---------- 注册表覆盖与默认值一致性（src/config.py Settings ↔ BUILTIN_KEY_MAP） ----------

# 不进全局键注册表的 Settings 字段（design.md §2/§5 归属裁决）：
# - 账号/连接键（BOT_QQ/QQ_PROTOCOL/CLIENT_PROFILE/NAPCAT_*/MILKY_*/WS_TOKEN/HTTP_API_BASE/SEND_VIA_WS）：
#   迁移已按账号 + 连接参数处理，不进配置库全局键；
# - env_managed（面板只读，design §2 明确不扩）；
# - BOT_NICKNAME：3.0 里是账号身份字段（昵称随账号），与 BOT_QQ 同批不进全局键；
# - 数据/存储路径与 DATABASE_URL：部署层（§5 启动引导——.env 只需数据目录与库路径）；
#   DATABASE_URL 含内联账密，secret 应以凭据引用入库而非明文配置值；
# - List[str] 字段：§2 固定类型集无 list_str，json 校验不接受 2.x 逗号串；且
#   POKE_REPLIES/ADMIN_RESPONSE_RULES 的默认值超过 from_2x._display 的 60 字符截断，
#   注册会让默认值项被截断写盘（属 from_2x 已知限制，不注册以规避）。
_NOT_GLOBAL_SETTINGS_FIELDS = frozenset(
    {
        "BOT_QQ", "QQ_PROTOCOL", "CLIENT_PROFILE", "NAPCAT_WS_MODE", "NAPCAT_WS_URL",
        "NAPCAT_WS_AUTH_MODE", "NAPCAT_ACCESS_TOKEN", "MILKY_API_BASE", "MILKY_EVENT_URL",
        "MILKY_ACCESS_TOKEN", "WS_TOKEN", "HTTP_API_BASE", "SEND_VIA_WS",
        "WS_HOST", "WS_PORT", "LOG_LEVEL", "LOG_FORMAT",
        "BOT_NICKNAME", "DATABASE_URL", "MEMORY_PATH", "SETTINGS_DB_PATH", "AUDIT_LOG_PATH",
        "ARCHIVE_BASE_DIR", "CONTEXT_BACKUP_PATH", "DIGEST_DB_PATH", "DIGEST_EXPORT_DIR",
        "PROFILE_DB_PATH", "QZONE_IMAGE_DIR", "QZONE_IMAGE_INDEX_PATH", "QZONE_HISTORY_PATH",
        "GROUP_STYLE_RULES_PATH", "GROUP_NICKNAMES_PATH", "STICKER_DIR", "STICKER_DB_PATH",
        "MEME_KNOWLEDGE_DB_PATH", "PLUGIN_DIR",
        "POKE_REPLIES", "ADMIN_RESPONSE_RULES", "SEARCH_BLOCKED_DOMAINS",
        "SEARCH_SEARXNG_INSTANCES", "MCP_ALLOWED_HOSTS", "IMAGE_ALLOWED_HOSTS",
        # 非Settings 字段的 env_managed 键（反向断言用）
        "FLOWERIE_DATA_DIR",
        # 3.1 业务域键（B4）：非 2.x Settings 字段，键名沿用 B2 的 business enabled
        "business.enabled", "business.inbox_retention_days", "business.auto_reply_policy",
        "memory.cleanup_enabled", "memory.cleanup_max_notes", "memory.cleanup_keep",
        "memory.cleanup_period", "memory.cleanup_time",
    }
)

try:
    from pydantic_core import PydanticUndefined as _PYDANTIC_UNDEFINED
except ImportError:  # pragma: no cover - 与 from_2x._settings_defaults 同口径
    _PYDANTIC_UNDEFINED = None


def _settings_default(field_info) -> tuple[object, bool]:
    """取 Settings 字段默认值；必填（无默认）返回 (None, True)。"""
    default = field_info.default_factory() if field_info.default_factory is not None else field_info.get_default()
    if _PYDANTIC_UNDEFINED is not None and default is _PYDANTIC_UNDEFINED:
        return None, True
    return default, False


def _expected_value_types(annotation) -> frozenset[str]:
    """Settings 注解 → 可接受的注册表 value_type 集合（str 类键允许 str/enum）。"""
    if annotation is bool:
        return frozenset({"bool"})
    if annotation is int:
        return frozenset({"int"})
    if annotation is float:
        return frozenset({"float"})
    if annotation is str:
        return frozenset({"str", "enum"})
    origin = get_origin(annotation)
    if origin is list:
        (arg,) = get_args(annotation)
        return frozenset({"list_int"}) if arg is int else frozenset({"json"})
    if origin is Union:
        inner = [arg for arg in get_args(annotation) if arg is not type(None)]
        if len(inner) == 1:
            return _expected_value_types(inner[0])
    raise AssertionError(f"未识别的 Settings 注解: {annotation!r}")


def test_builtin_registry_covers_all_global_settings_fields():
    """所有全局类 Settings 字段必须注册进 BUILTIN_KEYS，且默认值/类型与 Settings 逐字一致。

    跳过账号/连接类、env_managed 与部署层字段（_NOT_GLOBAL_SETTINGS_FIELDS）；
    必填无默认的字段（DEEPSEEK_API_KEY）不参与默认值比对。
    """
    for name, field_info in Settings.model_fields.items():
        if name in _NOT_GLOBAL_SETTINGS_FIELDS:
            continue
        default, required = _settings_default(field_info)
        if required:
            continue
        meta = BUILTIN_KEY_MAP.get(name)
        assert meta is not None, f"全局类 Settings 字段未注册进 BUILTIN_KEYS: {name}"
        assert meta.source == SOURCE_BUILTIN, f"{name} 应为 builtin 全局键，实际 source={meta.source}"
        assert meta.default_value == default, (
            f"{name}: 注册表默认值 {meta.default_value!r} 与 Settings 默认值 {default!r} 不一致")
        assert meta.value_type in _expected_value_types(field_info.annotation), (
            f"{name}: 注册表类型 {meta.value_type} 与 Settings 注解 {field_info.annotation} 不符")


def test_every_registered_key_maps_to_settings_field():
    """反向核对：BUILTIN_KEYS 里不存在凭空发明的键（env_managed 的 FLOWERIE_DATA_DIR 除外）。"""
    for key, meta in BUILTIN_KEY_MAP.items():
        if key in _NOT_GLOBAL_SETTINGS_FIELDS:
            continue
        assert key in Settings.model_fields, f"注册键不是 Settings 字段（幽灵键）: {key}"
        assert meta.scope_kind == SCOPE_GLOBAL


def test_account_and_connection_keys_not_global():
    """账号/连接键明确不进全局注册表（design §2 归属裁决）。"""
    from src.migration.from_2x import ACCOUNT_KEYS, CONNECTION_KEYS

    for key in ACCOUNT_KEYS | CONNECTION_KEYS:
        assert key not in BUILTIN_KEY_MAP or BUILTIN_KEY_MAP[key].source != SOURCE_BUILTIN, (
            f"账号/连接键不应注册为 builtin 全局键: {key}")
        assert key in _NOT_GLOBAL_SETTINGS_FIELDS


# ---------- 补齐键的迁移端到端（不再落 skipped，作为配置项/凭据引用迁入） ----------

_NEWLY_REGISTERED_ENV = """\
# 2.19.7 .env：键注册表补齐前会落 skipped/keep_unknown 的全局类键（含真实有效值）
BOT_QQ=123456789
DEEPSEEK_API_KEY=sk-testsecret-abcdef123456
TOXIC_API_KEY=sk-toxic-test-123456
TOXIC_API_URL=https://toxic.example.com/v1
VISION_MODEL=deepseek-v4-pro
NATIVE_VISION_MODELS=Agents-A1,Preview-X
WEB_UI_USERNAME=flowerie-admin
WEB_UI_PASSWORD=pw-webui-test-123
MCP_ENABLED=true
MCP_AUTH_TYPE=bearer
MCP_AUTH_TOKEN=tok-mcp-test-xyz
SEARCH_DEEPSEEK_API_KEY=sk-search-test-456
SEARCH_DEEPSEEK_BASE_URL=https://api.deepseek.com/anthropic/v2
SEARCH_CACHE_TTL=3
FILE_PARSE_FORMATS=txt,pdf
ADMIN_ROLE_CACHE_SECONDS=120
ADMIN_QQ_IDS=100,200
MAX_PDF_PAGES=50
# 以下两个值恰好等于内置默认 → 迁移不落盘（resolved_by_default，R1 语义保持）
MAX_IMAGES_PER_MESSAGE=10
MCP_MAX_TOOL_CALLS=5
"""

# 非秘密 set_config 项（env 或 DB 来源）→ 迁入后 config_values 的期望值
_EXPECTED_CONFIG_VALUES = {
    "TOXIC_API_URL": "https://toxic.example.com/v1",
    "VISION_MODEL": "deepseek-v4-pro",
    "NATIVE_VISION_MODELS": "Agents-A1,Preview-X",
    "WEB_UI_USERNAME": "flowerie-admin",
    "MCP_ENABLED": True,
    "MCP_AUTH_TYPE": "bearer",
    "SEARCH_DEEPSEEK_BASE_URL": "https://api.deepseek.com/anthropic/v2",
    "SEARCH_CACHE_TTL": 3,
    "FILE_PARSE_FORMATS": "txt,pdf",
    "ADMIN_ROLE_CACHE_SECONDS": 120,
    "ADMIN_QQ_IDS": [100, 200],
    "MAX_PDF_PAGES": 50,
    "SEARCH_FETCH_MAX_CHARS": 4000,  # DB 待同步项
    "VISION_TIMEOUT": 60,            # DB app_config 项
}

# secret 项 → 迁入后 config_values 只存 ref_id，明文只进 vault
_EXPECTED_SECRET_VALUES = {
    "TOXIC_API_KEY": "sk-toxic-test-123456",
    "WEB_UI_PASSWORD": "pw-webui-test-123",
    "MCP_AUTH_TOKEN": "tok-mcp-test-xyz",
    "SEARCH_DEEPSEEK_API_KEY": "sk-search-test-456",
}


@pytest.fixture()
def completed_legacy_root(tmp_path):
    """含补齐键的 2.19.7 样本：.env（手工值 + secrets）+ settings.db（待同步 + app_config）。"""
    root = tmp_path / "legacy-full"
    (root / "data").mkdir(parents=True)
    (root / ".env").write_text(_NEWLY_REGISTERED_ENV, encoding="utf-8")

    repo = SettingsRepository(str(root / "data" / "settings.db"))
    # app_config：已发布运行值（非待同步）
    repo.set_configs({"VISION_TIMEOUT": "60"})
    # 待同步（sync_env=True → app_config_env_pending）
    repo.set_configs({"SEARCH_FETCH_MAX_CHARS": "4000"}, sync_env=True)
    repo.close()
    return root


def test_build_plan_newly_registered_keys_not_skipped(completed_legacy_root):
    """预览：补齐键不再 keep_unknown/未登记，secret 键不再带「未登记键」备注。"""
    plan = build_migration_plan(completed_legacy_root)

    for key in _EXPECTED_CONFIG_VALUES:
        item = _item_by_key(plan, key)
        assert item is not None, f"补齐键未进入迁移计划: {key}"
        assert item.action == ACTION_SET_CONFIG, f"{key}: 动作应为 set_config，实际 {item.action}"
        assert item.target_scope == SCOPE_GLOBAL
        assert item.source in (SOURCE_MANUAL_ENV, SOURCE_PENDING_DB, SOURCE_APP_CONFIG)
    # 来源分类：手工 .env 键 manual_env；DB 待同步键 pending_db；app_config 键 app_config
    assert _item_by_key(plan, "TOXIC_API_URL").source == SOURCE_MANUAL_ENV
    assert _item_by_key(plan, "SEARCH_FETCH_MAX_CHARS").source == SOURCE_PENDING_DB
    assert _item_by_key(plan, "VISION_TIMEOUT").source == SOURCE_APP_CONFIG

    for key in _EXPECTED_SECRET_VALUES:
        item = _item_by_key(plan, key)
        assert item is not None, f"补齐 secret 键未进入迁移计划: {key}"
        assert item.action == ACTION_CREDENTIAL_REF
        assert item.target_scope == SCOPE_GLOBAL
        assert item.note == "", f"{key} 不应再带未登记键备注: {item.note!r}"
        assert _EXPECTED_SECRET_VALUES[key] not in item.old_value  # 脱敏视图
    # 这批键都不再是 keep_unknown
    unknown_keys = {i.key for i in plan.items if i.action == ACTION_KEEP_UNKNOWN}
    assert not (set(_EXPECTED_CONFIG_VALUES) | set(_EXPECTED_SECRET_VALUES)) & unknown_keys


def test_apply_migrates_newly_registered_keys(completed_legacy_root, three_stores):
    """落库：补齐键作为配置项/凭据引用迁入；默认值相等的键仍被跳过（R1 语义）。"""
    account_repo, config_store, credential_service = three_stores
    plan = build_migration_plan(completed_legacy_root)
    result = apply_migration(
        plan, account_repo=account_repo, config_store=config_store, credential_service=credential_service
    )

    assert result.status == "ok"
    assert not result.errors

    # 非秘密键：值落 config_values（类型经 normalize_value 规范化）
    for key, expected in _EXPECTED_CONFIG_VALUES.items():
        assert config_store.get("global", "", key) == expected, f"{key} 迁入值不符"

    # secret 键：config 只存 ref_id，明文只在 vault
    for key, plaintext in _EXPECTED_SECRET_VALUES.items():
        ref_value = config_store.get("global", "", key)
        assert isinstance(ref_value, str) and ref_value.startswith("cref_"), f"{key} 应迁入为凭据引用"
        assert plaintext not in ref_value
        assert credential_service.resolve(ref_value) == plaintext

    # skipped：无「键未注册」；默认值相等的键仍 resolved_by_default
    unregistered = [s for s in result.skipped if s.get("reason") == "键未注册"]
    assert unregistered == []
    resolved_by_default = {s.get("key") for s in result.skipped if s.get("reason") == "resolved_by_default"}
    assert {"MAX_IMAGES_PER_MESSAGE", "MCP_MAX_TOOL_CALLS"} <= resolved_by_default
    assert config_store.get("global", "", "MAX_IMAGES_PER_MESSAGE") is None
    assert config_store.get("global", "", "MCP_MAX_TOOL_CALLS") is None
    # 预览仍列出这些项（逐项比对有效值需要）
    assert _item_by_key(plan, "MAX_IMAGES_PER_MESSAGE").source == SOURCE_MANUAL_ENV
    assert _item_by_key(plan, "MCP_MAX_TOOL_CALLS").source == SOURCE_MANUAL_ENV

    # 表级扫描：config_values 不含任何 secret 明文
    raw = sqlite3.connect(str(completed_legacy_root.parent / "fresh" / "config_store.db"))
    try:
        rows = raw.execute("SELECT key, value FROM config_values").fetchall()
        for key, value in rows:
            for plaintext in _EXPECTED_SECRET_VALUES.values():
                assert plaintext not in value, f"secret 明文泄漏到 config_values: {key}"
    finally:
        raw.close()

    assert "3.0.0" in config_store.applied_migrations()


# ---------- 长列表默认值（POKE_REPLIES 形）的 source=default 迁移（_display 截断修复） ----------


def _poke_replies_key() -> ConfigKey:
    """模拟把 POKE_REPLIES 注册为全局 json 键（与 BUILTIN_KEY_MAP 的注册形态一致）。

    POKE_REPLIES 当前未进注册表（见 _NOT_GLOBAL_SETTINGS_FIELDS 注释——注释中
    「默认值超 60 字符会被截断写盘」的规避理由已随 _display 截断修复失效）；这里
    手工模拟注册，回归「注册后开工不写非法 JSON」。
    """
    return ConfigKey(
        key="POKE_REPLIES",
        scope_kind=SCOPE_GLOBAL,
        value_type="json",
        default_value=Settings.model_fields["POKE_REPLIES"].default,
        validation={"type": "json"},
        source=SOURCE_BUILTIN,
        description="戳戳回复语（每行一条）",
    )


def test_long_list_default_migrates_without_truncated_json(legacy_root, three_stores, monkeypatch):
    """POKE_REPLIES 类长列表默认值注册后：source=default 项不再写被截断的非法 JSON。

    回归 from_2x._display 的 60 字符截断缺口：默认值兜底分支用原始序列化值
    （json.dumps 原值），batch_set 校验通过、默认值项 resolved_by_default 不落盘。
    """
    from src.migration import from_2x

    monkeypatch.setitem(from_2x.BUILTIN_KEY_MAP, "POKE_REPLIES", _poke_replies_key())
    plan = build_migration_plan(legacy_root)

    item = _item_by_key(plan, "POKE_REPLIES")
    assert item is not None, "注册后的 POKE_REPLIES 应进入迁移计划"
    assert item.action == ACTION_SET_CONFIG
    assert item.source == SOURCE_DEFAULT

    # raw_values 存的是原始序列化值：合法 JSON、与 Settings 默认逐项一致、无截断
    raw = plan.raw_values["POKE_REPLIES"]
    expected_json = json.dumps(Settings.model_fields["POKE_REPLIES"].default, ensure_ascii=False)
    assert len(raw) > 60  # 超过旧的 60 字符截断阈值，才构成对截断缺口的回归
    assert raw == expected_json  # 逐字符等于完整序列化（截断串必然在这里露馅）
    assert json.loads(raw) == Settings.model_fields["POKE_REPLIES"].default

    account_repo, config_store, credential_service = three_stores
    result = apply_migration(
        plan, account_repo=account_repo, config_store=config_store, credential_service=credential_service
    )
    assert result.status == "ok"
    assert not result.errors
    # 默认值等于内置默认 → resolved_by_default，该项不落盘
    resolved = {s.get("key") for s in result.skipped if s.get("reason") == "resolved_by_default"}
    assert "POKE_REPLIES" in resolved
    assert config_store.get("global", "", "POKE_REPLIES") is None


def test_long_list_custom_value_migrates_as_valid_json(legacy_root, three_stores, monkeypatch):
    """注册的长列表键带非默认值（app_config 已发布运行值）：作为合法 JSON 迁入配置库。"""
    from src.migration import from_2x

    monkeypatch.setitem(from_2x.BUILTIN_KEY_MAP, "POKE_REPLIES", _poke_replies_key())
    custom = ["戳一戳回复 1", "戳一戳回复 2", "戳一戳回复 3"]
    repo = SettingsRepository(str(legacy_root / "data" / "settings.db"))
    repo.set_configs({"POKE_REPLIES": json.dumps(custom, ensure_ascii=False)})
    repo.close()

    plan = build_migration_plan(legacy_root)
    item = _item_by_key(plan, "POKE_REPLIES")
    assert item is not None
    assert item.source == SOURCE_APP_CONFIG

    account_repo, config_store, credential_service = three_stores
    result = apply_migration(
        plan, account_repo=account_repo, config_store=config_store, credential_service=credential_service
    )
    assert result.status == "ok"
    assert not result.errors
    assert config_store.get("global", "", "POKE_REPLIES") == custom


def test_invalid_numeric_lookalike_does_not_abort_migration(tmp_path):
    (tmp_path / ".env").write_text("BOT_QQ=²\nBOT_NICKNAME=Flowerie\n", encoding="utf-8")
    plan = build_migration_plan(tmp_path)
    assert plan.bot_qq is None
    assert plan.raw_values["BOT_NICKNAME"] == "Flowerie"
    assert any("BOT_QQ" in warning for warning in plan.warnings)
