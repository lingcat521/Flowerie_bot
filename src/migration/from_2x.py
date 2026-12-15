"""2.19.7 → 3.0.0 迁移模块：预览（build_migration_plan）+ 事务应用（apply_migration）。

契约源：docs/3.0/design.md §2（配置库 / 键归属裁决）、§7 文件布局、§8 验收第 5 条。

纪律（不可违反）：
- 迁移对 2.x 数据**只读**：旧 settings.db 一律以 ``sqlite3 ...mode=ro`` 打开，
  绝不修改旧 .env / 旧 settings.db；写只发生在 3.0 侧新库。
- secret 脱敏：MigrationItem.old_value 是脱敏视图（secret 只显示
  「已配置/长度」，不展示任何明文字符）；明文只存在 MigrationPlan.raw_values，
  仅供 apply 写入 vault，绝不进日志/报告/导出。
- 幂等：apply 先查 migration_state，已有 3.0.0 记录 → 返回 already_migrated，
  不重复造账号、不重复建凭据引用。
- 键归属（[DOC] §2）：BOT_QQ/QQ_PROTOCOL/CLIENT_PROFILE/NAPCAT_*/MILKY_* → 账号+
  连接记录（参数归 connection_params，不参与继承）；含 KEY/SECRET/TOKEN/PASSWORD
  的全局键 → 凭据引用（config 存 ref_id）；其余登记键 → set_config global；
  未登记键 → keep_unknown，脱敏列出。
证据等级：[DOC] design.md 契约源；[CODE] 本模块实现；[INFERENCE] 从 2.x 行为推断。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from dotenv import dotenv_values

from src.config_store import BUILTIN_KEY_MAP, SCOPE_GLOBAL
from src.config_store.schema import SOURCE_ENV_MANAGED, ConfigKey, normalize_value
from src.identity.models import (
    AccountBinding,
    AccountRecord,
    ConnectionRecord,
    PlatformRecord,
    new_account_id,
    new_binding_id,
    new_connection_id,
)

logger = logging.getLogger(__name__)

MIGRATION_VERSION = "3.0.0"

SOURCE_APP_CONFIG = "app_config"  # 已发布运行值（settings.db app_config，非待同步）
SOURCE_PENDING_DB = "pending_db"  # 待同步（app_config_env_pending）
SOURCE_MANUAL_ENV = "manual_env"  # 手工编辑的 .env
SOURCE_DEFAULT = "default"  # src/config.py 的 Settings 字段默认

ACTION_SET_CONFIG = "set_config"
ACTION_CREATE_ACCOUNT = "create_account"
ACTION_CREATE_CONNECTION = "create_connection"
ACTION_BIND = "bind"
ACTION_CREDENTIAL_REF = "credential_ref"
ACTION_KEEP_UNKNOWN = "keep_unknown"

# 预览阶段的稳定占位作用域（真实 acc_*/conn_* 由 apply 时生成）：
ACCOUNT_SCOPE_PLACEHOLDER = "account:qq-default"
CONNECTION_SCOPE_PLACEHOLDER = "connection:qq-default"

# 键归属裁决（[DOC] §2）：账号 / 连接键（不进配置库全局键；末三个为 2.x legacy 连接通道键）
ACCOUNT_KEYS = frozenset({"BOT_QQ"})
CONNECTION_KEYS = frozenset(
    "QQ_PROTOCOL CLIENT_PROFILE NAPCAT_WS_MODE NAPCAT_WS_URL NAPCAT_WS_AUTH_MODE"
    " NAPCAT_ACCESS_TOKEN MILKY_API_BASE MILKY_EVENT_URL MILKY_ACCESS_TOKEN"
    " WS_TOKEN HTTP_API_BASE SEND_VIA_WS".split()
)

# 精确后缀判定，避免 DEEPSEEK_MAX_TOKENS / WEB_UI_TOKEN_TTL_SECONDS 这类
# 「词中含 TOKEN」的非 secret 键被误判为凭据（store.py 的显示脱敏仍用宽泛标记）。[INFERENCE]
_SECRET_SUFFIXES = ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD")
_CONNECTION_TOKEN_KEYS = frozenset({"NAPCAT_ACCESS_TOKEN", "MILKY_ACCESS_TOKEN", "WS_TOKEN"})
_REF_PREFIX = "__REF__:"  # config 写入项的凭据占位值（注册后替换为真实 ref_id）


def _is_secret_key(key: str) -> bool:
    """是否为 secret 凭据键：以 _KEY/_TOKEN/_SECRET/_PASSWORD 结尾，且不是注册的 bool 键。"""
    if not any(key.upper().endswith(suffix) for suffix in _SECRET_SUFFIXES):
        return False
    meta = BUILTIN_KEY_MAP.get(key)
    return not (meta is not None and meta.value_type == "bool")  # AI_ALLOW_LOOPBACK_NO_KEY 类不是凭据


def _credential_kind(key: str) -> str:
    """按 key 类别映射凭据 kind（[DOC] §3）。"""
    if key in _CONNECTION_TOKEN_KEYS:
        return "onebot_token"
    if "PASSWORD" in key.upper():
        return "password"
    return "api_key"


def _mask_value(key: str, raw: str) -> str:
    """脱敏视图：secret 只显示「已配置/长度」，绝不输出任何明文字符（含短密钥）。"""
    if not _is_secret_key(key):
        return raw if raw != "" else "（空）"
    if not raw:
        return "未配置"
    return f"已配置(长度={len(raw)})"


def _display(value: Any) -> str:
    """默认值 → 可读字符串（normalize_value 可接受的字符串形态）。

    结构化值（list/tuple/dict）一律完整 ``json.dumps``，**不做截断**：本函数的输出
    作为 source=default 的兜底值进入 ``plan.raw_values``，被 apply 的 set_config 分支
    拿来比较/写盘（``batch_set`` 会按 json 校验拒绝非法 JSON）——截断串（如
    ``text[:57] + "..."``）会让 POKE_REPLIES 这类长列表默认值注册后整个迁移校验失败。
    截断只允许出现在纯展示场景，不得回流到要写盘的兜底值。
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple, dict)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _truthy(raw: str) -> bool:
    return str(raw).strip().lower() in ("true", "yes", "on", "1")


def _cfg_item(key: str, value: str) -> dict:
    """组装一条 config 写入项（actor=migration，落 config 值与审计）。"""
    return {"scope_kind": SCOPE_GLOBAL, "scope_id": "", "key": key, "value": value, "actor": "migration"}


def _equals_builtin_default(meta: ConfigKey, raw: str) -> bool:
    """effective value 是否等于键注册表内置默认。

    相等则 apply 不落盘（计 resolved_by_default）：默认值由 BUILTIN_KEYS 承载，
    钉死会让迁移后的安装永远跟不上 schema 默认值演进；预览仍列全这些项
    （验收项 5 的逐项比对需要 source=default 的完整快照）。
    """
    try:
        normalized = normalize_value(meta, raw)
    except ValueError:
        return False
    try:
        default = normalize_value(meta, meta.default_value)
    except (TypeError, ValueError):
        return False
    return normalized == default


@dataclass
class MigrationItem:
    """单条迁移项。old_value 是**脱敏视图**；明文存 MigrationPlan.raw_values 仅供 apply。"""

    key: str
    old_value: str
    source: str  # app_config | pending_db | manual_env | default
    target_scope: str  # global | platform:qq | account:qq-default | connection:qq-default | unknown
    action: str  # set_config | create_account | create_connection | bind | credential_ref | keep_unknown
    note: str = ""


@dataclass
class BindingDescriptor:
    """归属描述符（binding_descriptor）：人格/群知识/私聊记忆/插件 KV 的归属登记。

    只登记归属，不做物理 rekey——物理迁移属阶段六（[DOC] §7）。
    """

    kind: str  # personas | group_persona | plugin_kv | meme_knowledge | private_memory
    count: int
    detail: str = ""
    scope: str = ACCOUNT_SCOPE_PLACEHOLDER
    note: str = "归属登记（binding_descriptor）：物理 rekey 属阶段六"


@dataclass
class SecretRefPlan:
    """凭据引用计划：哪些 key 要建凭据引用。"""

    key: str
    kind: str
    label: str


@dataclass
class MigrationPlan:
    """迁移计划（纯预览、无副作用）。raw_values 含 secret 明文，仅供 apply 写入
    vault；**绝不进日志、报告、导出或界面**。"""

    items: list[MigrationItem] = field(default_factory=list)
    account_bindings: list[BindingDescriptor] = field(default_factory=list)
    unclaimed: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    secret_refs: list[SecretRefPlan] = field(default_factory=list)
    raw_values: dict[str, str] = field(default_factory=dict)
    bot_qq: Optional[str] = None
    has_2x_data: bool = False


@dataclass
class ApplyResult:
    """apply_migration 的结果（不含 secret 明文）。"""

    status: str = "ok"  # ok | already_migrated | dry_run | skipped | error
    created_account_id: Optional[str] = None
    created_connection_id: Optional[str] = None
    created_binding_id: Optional[str] = None
    created_ref_ids: list[str] = field(default_factory=list)
    applied_items: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass
class _Rollback:
    """回滚记账：apply 落盘阶段失败时显式回滚本次创建的记录。"""

    ref_ids: list[str] = field(default_factory=list)
    account_id: Optional[str] = None
    connection_id: Optional[str] = None
    binding_id: Optional[str] = None
    conn_params: list[tuple[str, str]] = field(default_factory=list)


def _read_env(repo_root: Path) -> tuple[dict[str, str], bool]:
    """解析旧 .env（python-dotenv；取全部非注释键），返回 (值表, 文件是否存在)。"""
    env_path = repo_root / ".env"
    if not env_path.is_file():
        return {}, False
    values: dict[str, str] = {}
    try:
        # interpolate=False：${VAR} 按字面保留（与 EnvFileStore 同口径，绝不用宿主环境展开密钥）
        for key, value in dotenv_values(str(env_path), encoding="utf-8-sig", interpolate=False).items():
            if key is not None and value is not None:
                values[str(key)] = str(value)
    except Exception as exc:  # noqa: BLE001 - 解析失败不阻断预览，降级为告警
        logger.warning("迁移: .env 解析失败（%s），按空处理", exc)
        return {}, True
    return values, True


def _read_legacy_db(db_path: Path) -> Optional[dict[str, Any]]:
    """只读旧 settings.db：app_config、待同步键、人格/群人格/插件 KV。文件不存在返回 None。"""
    if not db_path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        logger.warning("迁移: 旧库无法只读打开（%s）: %s", db_path, exc)
        return None
    data: dict[str, Any] = {"app_config": {}, "pending": set(), "personas": [], "group_persona": [], "plugin_kv": []}

    def rows(sql: str) -> list[dict]:
        return [dict(row) for row in conn.execute(sql)]

    try:
        tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except sqlite3.Error as exc:
        logger.warning("迁移: 旧库表清单读取失败（%s）: %s", db_path, exc)
        tables = set()

    def read_part(name: str, loader) -> None:
        if name not in tables:
            return
        try:
            loader()
        except sqlite3.Error as exc:
            # One optional/old table must not hide otherwise readable legacy data.
            logger.warning("迁移: 旧库表 %s 读取失败（%s）: %s", name, db_path, exc)

    read_part("app_config", lambda: data.__setitem__(
        "app_config", {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM app_config")}
    ))
    read_part("app_config_env_pending", lambda: data.__setitem__(
        "pending", {r["key"] for r in conn.execute("SELECT key FROM app_config_env_pending")}
    ))

    def read_personas() -> None:
        columns = {str(r["name"]) for r in conn.execute("PRAGMA table_info(personas)")}
        builtin = "builtin" if "builtin" in columns else "0 AS builtin"
        data["personas"] = rows(f"SELECT id, name, {builtin} FROM personas ORDER BY id")

    read_part("personas", read_personas)
    read_part("group_persona", lambda: data.__setitem__(
        "group_persona", rows("SELECT group_id, persona_id FROM group_persona ORDER BY group_id")
    ))
    read_part("plugin_kv", lambda: data.__setitem__(
        "plugin_kv", rows(
            "SELECT plugin_id, COUNT(*) AS kv_count FROM plugin_kv GROUP BY plugin_id ORDER BY plugin_id"
        )
    ))
    conn.close()
    return data


def _settings_defaults() -> dict[str, Any]:
    """取 src/config.py Settings 的字段默认（旧默认值参照源），不实例化 Settings。"""
    try:
        from src.config import Settings
    except Exception as exc:  # noqa: BLE001 - 预览不应因导入失败而中断
        logger.warning("迁移: 无法导入 Settings（%s），默认值回落到键注册表", exc)
        return {}
    try:
        from pydantic_core import PydanticUndefined  # type: ignore[import-not-found]
    except ImportError:  # pragma: no cover - pydantic 环境一致性由上游保证
        PydanticUndefined = None
    defaults: dict[str, Any] = {}
    for name, field_info in Settings.model_fields.items():
        try:
            default = (
                field_info.default_factory() if field_info.default_factory is not None else field_info.get_default()
            )
        except Exception:  # noqa: BLE001
            default = None
        if PydanticUndefined is not None and default is PydanticUndefined:
            default = None
        defaults[name] = default
    return defaults


def _valid_bot_qq(raw: str) -> Optional[str]:
    """BOT_QQ 校验：非空数字字符串且为正（外部 ID 保留原样，含前导零）。"""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text.isdecimal():
        return None
    try:
        return text if int(text) > 0 else None
    except ValueError:
        return None  # 超出 Python 整数转换长度限制的旧配置同样按非法处理


def build_migration_plan(repo_root: str | Path, *, account_repo=None, config_store=None) -> MigrationPlan:
    """构建迁移计划（纯预览，无副作用；对 2.x 数据全程只读）。

    - 解析旧 .env（全部非注释键 → manual_env）与旧 settings.db 的
      app_config / app_config_env_pending；旧默认值参照 src/config.py 的 Settings。
    - 旧有效值优先级：app_config（已发布运行值）> pending_db（待同步）
      > manual_env > default，逐条标注来源。[INFERENCE] 2.x 运行时对非待同步键
      允许更新的 .env 覆盖 db，此处按契约源裁决的优先级执行。
    - 无 2.x 数据（无 .env 且无 settings.db）时返回空计划，apply 安全跳过。
    - account_repo / config_store 可选：仅用于 warnings 标记 3.0 侧已存在的
      迁移记录/默认账号（预检，不做任何写操作）。
    """
    root = Path(repo_root)
    plan = MigrationPlan()
    env_values, env_exists = _read_env(root)

    settings_db = root / "data" / "settings.db"
    override = env_values.get("SETTINGS_DB_PATH", "").strip()
    if override:
        candidate = Path(override)
        if not candidate.is_absolute():
            candidate = root / candidate
        if candidate.is_file():
            settings_db = candidate
    legacy = _read_legacy_db(settings_db)
    db_exists = legacy is not None
    if legacy is None:
        legacy = {"app_config": {}, "pending": set(), "personas": [], "group_persona": [], "plugin_kv": []}

    app_config: dict[str, str] = legacy["app_config"]
    pending: set[str] = legacy["pending"]
    defaults = _settings_defaults()
    plan.has_2x_data = env_exists or db_exists

    def effective(key: str) -> tuple[str, str]:
        """有效值解析（优先级：app_config > pending_db > manual_env > default）。"""
        if key in pending and key in app_config:
            return app_config[key], SOURCE_PENDING_DB
        if key in app_config:
            return app_config[key], SOURCE_APP_CONFIG
        if key in env_values:
            return env_values[key], SOURCE_MANUAL_ENV
        default = defaults.get(key)
        if default is None:
            meta = BUILTIN_KEY_MAP.get(key)
            default = meta.default_value if meta else None
        # source=default 兜底值用**原始序列化**（_display 对结构化值不截断），
        # 保证 apply 的 set_config 分支拿到的是合法 JSON 而非被截断的展示串。
        return _display(default), SOURCE_DEFAULT

    keys: set[str] = set()
    if plan.has_2x_data:
        keys |= set(env_values) | set(app_config) | set(BUILTIN_KEY_MAP) | CONNECTION_KEYS
        if "BOT_QQ" in env_values or "BOT_QQ" in app_config:
            keys.add("BOT_QQ")

    for key in sorted(keys):
        raw, source = effective(key)
        plan.raw_values[key] = raw
        if key in ACCOUNT_KEYS:
            action, scope = ACTION_CREATE_ACCOUNT, (ACCOUNT_SCOPE_PLACEHOLDER if _valid_bot_qq(raw) else "unknown")
        elif key in CONNECTION_KEYS:
            action, scope = ACTION_CREATE_CONNECTION, CONNECTION_SCOPE_PLACEHOLDER
        elif _is_secret_key(key):
            action, scope = ACTION_CREDENTIAL_REF, SCOPE_GLOBAL
        elif key in BUILTIN_KEY_MAP:
            action, scope = ACTION_SET_CONFIG, SCOPE_GLOBAL
        else:
            action, scope = ACTION_KEEP_UNKNOWN, "unknown"
        note = ""
        if action == ACTION_SET_CONFIG and BUILTIN_KEY_MAP[key].source == SOURCE_ENV_MANAGED:
            note = "env_managed：由启动环境管理，apply 跳过写入（值仍由 .env 提供）"
        elif action == ACTION_CREDENTIAL_REF and key not in BUILTIN_KEY_MAP:
            note = "未登记键：apply 建凭据引用但不写配置（待阶段六登记键后补绑）"
        elif action == ACTION_KEEP_UNKNOWN:
            note = "未登记在 3.0 键注册表：保留不迁移，脱敏列出待人工裁决"
        plan.items.append(
            MigrationItem(
                key=key, old_value=_mask_value(key, raw), source=source, target_scope=scope, action=action, note=note
            )
        )

    # ---- BOT_QQ 与 self 绑定
    bot_qq_raw, _ = effective("BOT_QQ") if "BOT_QQ" in keys else ("", SOURCE_DEFAULT)
    plan.bot_qq = _valid_bot_qq(bot_qq_raw)
    if "BOT_QQ" in keys and plan.bot_qq:
        plan.items.append(
            MigrationItem(
                key=f"binding:self:qq:{plan.bot_qq}",
                old_value=f"platform=qq, user_id={plan.bot_qq}",
                source=next((i.source for i in plan.items if i.key == "BOT_QQ"), SOURCE_DEFAULT),
                target_scope=ACCOUNT_SCOPE_PLACEHOLDER,
                action=ACTION_BIND,
                note="3.0 账号-连接 self 绑定（platform=qq, user_id=str(BOT_QQ)）",
            )
        )
    elif plan.has_2x_data and not plan.bot_qq:
        plan.warnings.append(
            f"BOT_QQ 缺失或非法（值={_mask_value('BOT_QQ', bot_qq_raw)}）：无法创建默认 QQ 账号，"
            "账号/连接类数据归属待人工裁决"
        )

    # ---- 凭据引用计划（secret 且有值；含连接鉴权 token——参数表存 ref）
    for item in plan.items:
        needs_ref = item.action == ACTION_CREDENTIAL_REF or (
            item.action == ACTION_CREATE_CONNECTION and _is_secret_key(item.key)
        )
        if needs_ref and plan.raw_values.get(item.key, ""):
            plan.secret_refs.append(
                SecretRefPlan(key=item.key, kind=_credential_kind(item.key), label=f"migration:{item.key}")
            )

    # ---- 归属描述符（只登记归属，不做物理 rekey）
    _collect_binding_descriptors(plan, legacy, root, ACCOUNT_SCOPE_PLACEHOLDER if plan.bot_qq else "unknown")

    # ---- 预检告警
    if not env_exists:
        plan.warnings.append(f"未找到 2.x .env（{root / '.env'}），manual_env 来源为空")
    if not db_exists:
        plan.warnings.append(f"未找到 2.x settings.db（{settings_db}），app_config/pending_db 来源为空")
    if config_store is not None:
        try:
            if MIGRATION_VERSION in config_store.applied_migrations():
                plan.warnings.append("目标配置库已存在 3.0.0 迁移记录：apply 将返回 already_migrated")
        except Exception as exc:  # noqa: BLE001
            logger.warning("迁移: 预检 migration_state 失败: %s", exc)
    if account_repo is not None and plan.bot_qq:
        try:
            existed = account_repo.get_account_by_platform_and_display("qq", f"QQ · {plan.bot_qq}")
            if existed:
                plan.warnings.append(f"默认 QQ 账号已存在（{existed.account_id}）：重复 apply 不会新建")
        except Exception as exc:  # noqa: BLE001
            logger.warning("迁移: 预检默认账号失败: %s", exc)
    return plan


def _collect_binding_descriptors(plan: MigrationPlan, legacy: dict[str, Any], root: Path, claim_scope: str) -> None:
    """人格/群知识/私聊记忆/插件 KV 的归属登记；BOT_QQ 缺失时归入 unclaimed。"""

    def _add(kind: str, count: int, detail: str = "") -> None:
        if claim_scope == ACCOUNT_SCOPE_PLACEHOLDER:
            plan.account_bindings.append(BindingDescriptor(kind=kind, count=count, detail=detail, scope=claim_scope))
        else:
            plan.unclaimed.append(
                {
                    "kind": kind,
                    "count": count,
                    "detail": detail,
                    "scope": "unknown",
                    "reason": "BOT_QQ 缺失/非法，无法确定归属账号",
                    "note": "物理迁移属阶段六",
                }
            )

    if legacy["personas"]:
        builtin_count = sum(1 for p in legacy["personas"] if p.get("builtin"))
        _add(
            "personas",
            len(legacy["personas"]),
            f"内置 {builtin_count} / 自定义 {len(legacy['personas']) - builtin_count}",
        )
    if legacy["group_persona"]:
        groups = ", ".join(str(g["group_id"]) for g in legacy["group_persona"][:5])
        _add("group_persona", len(legacy["group_persona"]), f"群: {groups}")
    if legacy["plugin_kv"]:
        parts = ", ".join(f"{row['plugin_id']}={row['kv_count']}" for row in legacy["plugin_kv"])
        _add("plugin_kv", sum(row["kv_count"] for row in legacy["plugin_kv"]), parts)
    knowledge_db = root / "data" / "knowledge.db"
    if knowledge_db.is_file():
        _add("meme_knowledge", 1, f"群知识库存在（{knowledge_db}）")
    if _truthy(plan.raw_values.get("PRIVATE_CHAT_ENABLED", "")):
        _add("private_memory", 1, "PRIVATE_CHAT_ENABLED=true：私聊记忆按账号隔离")


def _connection_spec(plan: MigrationPlan) -> tuple[str, str, str, str]:
    """(transport, protocol, impl_hint, label)：由 NAPCAT_WS_MODE / MILKY_* 决定。

    [INFERENCE] Milky 协议端动作为 HTTP、事件为 WS（MILKY_EVENT_URL），
    四选一传输里 http_poll 是最小错配，精确语义由阶段二 universal_connections 落地；
    连接参数全部归 connection_params 表（不参与继承 [DOC] §2）。
    """
    raw = plan.raw_values
    if (raw.get("QQ_PROTOCOL") or "onebot").strip().lower() == "milky":
        transport, protocol = "http_poll", "milky"
    else:
        mode = (raw.get("NAPCAT_WS_MODE") or "reverse").strip().lower()
        transport, protocol = ("forward_ws" if mode == "forward" else "reverse_ws"), "onebot11"
    impl_hint = (raw.get("CLIENT_PROFILE") or "").strip()
    label = f"QQ · {plan.bot_qq}（2.19.7 迁移）" if plan.bot_qq else "QQ（2.19.7 迁移）"
    return transport, protocol, impl_hint, label


def _connection_params(plan: MigrationPlan, created_refs: dict[str, str]) -> dict[str, str]:
    """连接参数（全部归 connection_params 表，不参与继承 [DOC] §2）。"""
    raw = plan.raw_values
    params: dict[str, str] = {}

    def put(key: str, param_name: str, *, is_ref: bool = False) -> None:
        value = (raw.get(key) or "").strip()
        if not value:
            return
        if is_ref:
            ref_id = created_refs.get(key)
            if ref_id:
                params[param_name] = ref_id
        else:
            params[param_name] = value

    _transport, protocol, _impl, _label = _connection_spec(plan)
    if protocol == "milky":
        put("MILKY_API_BASE", "api_base")
        put("MILKY_EVENT_URL", "event_url")
        put("MILKY_ACCESS_TOKEN", "access_token_ref", is_ref=True)
    elif (raw.get("NAPCAT_WS_MODE") or "reverse").strip().lower() == "forward":
        put("NAPCAT_WS_URL", "ws_url")
        put("NAPCAT_WS_AUTH_MODE", "ws_auth_mode")
        put("NAPCAT_ACCESS_TOKEN", "access_token_ref", is_ref=True)
    else:
        put("WS_TOKEN", "ws_token_ref", is_ref=True)
    put("HTTP_API_BASE", "http_api_base")
    put("SEND_VIA_WS", "send_via_ws")
    return params


def _rollback(account_repo, config_store, credential_service, rb: _Rollback) -> None:
    """显式回滚本次新增：连接参数、身份记录、凭据引用（均走仓库公开删除接口）。

    删除顺序与落盘顺序相反：绑定 → 连接 → 账号（cascade_bindings=False，绑定已先行删除）；
    任一删除失败只告警不抛，避免回滚本身抛异常掩盖原始错误。
    """
    for connection_id, key in rb.conn_params:
        try:
            config_store.delete_connection_param(connection_id, key)
        except Exception as exc:  # noqa: BLE001
            logger.warning("迁移回滚: connection_param 删除失败 %s/%s: %s", connection_id, key, exc)
    if rb.binding_id:
        try:
            account_repo.delete_binding(rb.binding_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("迁移回滚: 绑定删除失败 %s: %s", rb.binding_id, exc)
    if rb.connection_id:
        try:
            account_repo.delete_connection(rb.connection_id, cascade_bindings=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("迁移回滚: 连接删除失败 %s: %s", rb.connection_id, exc)
    if rb.account_id:
        try:
            account_repo.delete_account(rb.account_id, cascade_bindings=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("迁移回滚: 账号删除失败 %s: %s", rb.account_id, exc)
    for ref_id in rb.ref_ids:
        try:
            credential_service.delete(ref_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("迁移回滚: 凭据引用删除失败 %s: %s", ref_id, exc)


def apply_migration(
    plan: MigrationPlan, *, account_repo, config_store, credential_service, dry_run: bool = False
) -> ApplyResult:
    """事务性应用迁移计划（两阶段策略，三库独立 sqlite 连接无法跨库单一事务）。

    阶段一（预演，不落盘）：migration_state 已有 3.0.0 → already_migrated（不重复
    造账号/建引用）；空 plan → 安全跳过；config 写入项全部经 batch_set(dry_run=True)
    校验，任一不过则零落盘终止。dry_run=True 只做本阶段。
    阶段二（落盘，按依赖序提交，失败显式回滚本次新增）：credential refs →
    platform/account/connection/binding → config 批量写（batch_set「全部成功才落盘」，
    actor=migration 并追加审计）→ connection_params → migration_state。任一步失败时
    按 _rollback 记账显式回滚；platform qq 为内置幂等 upsert，残留无副作用。
    """
    result = ApplyResult()

    # ---- 阶段一：预演 ----
    try:
        already = MIGRATION_VERSION in config_store.applied_migrations()
    except Exception as exc:  # noqa: BLE001
        result.errors.append(f"读取 migration_state 失败: {exc}")
        result.status = "error"
        return result
    if already:
        result.status = "already_migrated"
        result.skipped.append(
            {"reason": "already_migrated", "detail": "已存在 3.0.0 迁移记录：不重复造账号、不重复建凭据引用"}
        )
        return result
    if not plan.items:
        result.status = "skipped"
        result.skipped.append({"reason": "no_2x_data", "detail": "无 2.x 数据，空迁移安全跳过"})
        return result
    if not plan.bot_qq:
        result.status = "error"
        result.errors.append("BOT_QQ 缺失或非法，无法创建默认 QQ 账号（请先在 2.x 配置合法 BOT_QQ）")
        return result

    # ---- 组装 config 写入项（secret 项的值以 __REF__:<key> 占位，注册后替换为真实 ref_id；
    #      effective value 等于内置默认的 set_config 项不落盘，计 resolved_by_default）
    config_items: list[dict] = []
    for item in plan.items:
        raw = plan.raw_values.get(item.key, "")
        if item.action == ACTION_SET_CONFIG:
            meta = BUILTIN_KEY_MAP.get(item.key)
            if meta is None:
                result.skipped.append({"key": item.key, "reason": "键未注册，跳过写入"})
            elif meta.source == SOURCE_ENV_MANAGED:
                result.skipped.append({"key": item.key, "reason": "env_managed 由启动环境管理，不写入配置库"})
            elif not raw:
                result.skipped.append({"key": item.key, "reason": "值为空，跳过写入"})
            elif _equals_builtin_default(meta, raw):
                result.skipped.append({"key": item.key, "reason": "resolved_by_default"})
            else:
                config_items.append(_cfg_item(item.key, raw))
        elif item.action == ACTION_CREDENTIAL_REF:
            if not raw:
                result.skipped.append({"key": item.key, "reason": "secret 未配置，跳过"})
            elif item.key in BUILTIN_KEY_MAP and BUILTIN_KEY_MAP[item.key].source != SOURCE_ENV_MANAGED:
                config_items.append(_cfg_item(item.key, _REF_PREFIX + item.key))
            else:
                result.skipped.append({"key": item.key, "reason": "未登记键：建引用但不写配置（待阶段六补绑）"})

    def _resolve(value: str, refs: dict[str, str]) -> str:
        return refs.get(value[len(_REF_PREFIX) :], value) if value.startswith(_REF_PREFIX) else value

    validate_items = [{**it, "value": _resolve(it["value"], {})} for it in config_items]
    preview = config_store.batch_set(validate_items, dry_run=True, default_actor="migration")
    bad = [entry for entry in preview if not entry["ok"]]
    if bad:
        result.status = "error"
        result.errors.extend(f"配置校验失败: {entry['key']}: {entry['error']}" for entry in bad)
        return result

    if dry_run:
        result.status = "dry_run"
        result.applied_items = [
            {"key": e["key"], "action": ACTION_SET_CONFIG, "scope": SCOPE_GLOBAL, "new": e["new"]} for e in preview
        ]
        result.applied_items.extend(
            {"key": ref.key, "action": ACTION_CREDENTIAL_REF, "ref_id": "<pending>"} for ref in plan.secret_refs
        )
        result.applied_items.append({"action": ACTION_CREATE_ACCOUNT, "display_name": f"QQ · {plan.bot_qq}"})
        return result

    # ---- 阶段二：落盘 ----
    rb = _Rollback()
    try:
        # A. 凭据引用（secret 本体只进 vault；config 全局值存 ref_id）
        created_refs: dict[str, str] = {}
        for ref in plan.secret_refs:
            raw = plan.raw_values.get(ref.key, "")
            if not raw:
                continue
            ref_id = credential_service.register(ref.label, ref.kind, raw)
            rb.ref_ids.append(ref_id)
            created_refs[ref.key] = ref_id
        result.created_ref_ids = list(rb.ref_ids)

        # B. 身份：平台 qq（built_in）→ 默认账号 → 连接 → self 绑定
        account_repo.upsert_platform(PlatformRecord("qq", "QQ", "", "onebot", True))
        now = time.time()
        rb.account_id = new_account_id()
        display_name = f"QQ · {plan.bot_qq}"
        account_repo.upsert(
            AccountRecord(
                rb.account_id, "qq", display_name, "", "active", "2.19.7 → 3.0.0 迁移产生的默认 QQ 账号", now, now
            )
        )
        transport, protocol, impl_hint, label = _connection_spec(plan)
        rb.connection_id = new_connection_id()
        account_repo.upsert_connection(
            ConnectionRecord(rb.connection_id, transport, protocol, impl_hint, label, "offline", now, now)
        )
        rb.binding_id = new_binding_id()
        account_repo.upsert_binding(
            AccountBinding(
                rb.binding_id, rb.account_id, rb.connection_id, "both", {"platform": "qq", "user_id": str(plan.bot_qq)}
            )
        )
        result.created_account_id, result.created_connection_id, result.created_binding_id = (
            rb.account_id,
            rb.connection_id,
            rb.binding_id,
        )
        result.applied_items.extend(
            [
                {
                    "action": ACTION_CREATE_ACCOUNT,
                    "account_id": rb.account_id,
                    "display_name": display_name,
                    "platform_id": "qq",
                },
                {
                    "action": ACTION_CREATE_CONNECTION,
                    "connection_id": rb.connection_id,
                    "transport": transport,
                    "protocol": protocol,
                    "impl_hint": impl_hint,
                },
                {
                    "action": ACTION_BIND,
                    "binding_id": rb.binding_id,
                    "self_identity": {"platform": "qq", "user_id": str(plan.bot_qq)},
                },
            ]
        )

        # C~E 同一 ConfigStore 事务：任一步失败连同已写入的 config_values 与 audit 整体回滚
        with config_store.transaction(write=True):
            # C. config 批量写（原子：全部成功才落盘；占位值替换为真实 ref_id）
            final_items = [{**it, "value": _resolve(it["value"], created_refs)} for it in config_items]
            entries = config_store.batch_set(final_items, default_actor="migration")
            bad_entries = [entry for entry in entries if not entry["ok"]]
            if bad_entries:
                raise RuntimeError(
                    "config 批量写入失败: " + "; ".join(f"{entry['key']}: {entry['error']}" for entry in bad_entries)
                )

            # D. 连接参数（全部归 connection_params 表）
            for param_key, param_value in _connection_params(plan, created_refs).items():
                config_store.set_connection_param(rb.connection_id, param_key, param_value)
                rb.conn_params.append((rb.connection_id, param_key))

            # E. 迁移标记
            config_store.record_migration(
                MIGRATION_VERSION,
                notes=f"2.19.7 → {MIGRATION_VERSION}：账号 {rb.account_id}、连接 {rb.connection_id}、"
                f"config {len(entries)} 项、凭据 {len(rb.ref_ids)} 个（actor=migration）",
            )
        result.applied_items.extend(
            {
                "key": e["key"],
                "action": ACTION_SET_CONFIG,
                "scope": SCOPE_GLOBAL,
                "new": e["new"],
                "revision": e["revision"],
            }
            for e in entries
        )
        result.status = "ok"
    except Exception as exc:  # noqa: BLE001 - 回滚路径必须吞掉二次异常
        _rollback(account_repo, config_store, credential_service, rb)
        result.status = "error"
        result.errors.append(f"迁移失败，已回滚本次新增: {exc}")
        logger.error("迁移 apply 失败已回滚: %s", exc)
    return result
