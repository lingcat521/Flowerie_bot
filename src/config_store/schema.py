"""配置库键注册表与值校验（design.md §2 契约源）。

- ConfigKey：单个配置键的元数据（作用域种类 / 值类型 / 默认值 / 是否继承 / 生效模式 / 校验规则 / 来源 / 说明）。
- BUILTIN_KEYS：从 src/config.py 挑选的一批**全局类**键（source="builtin"，面板可读写）。
- ENV_MANAGED_KEYS：由启动环境管理的键（source="env_managed"，面板只读，写拒绝）。
- validate_value / normalize_value：按 validation 中的 type/min/max/enum/regex 做类型化校验。

校验规则JSON 形如 {"type": "int|float|bool|str|enum|json|list_int", "min":, "max":, "enum": [...], "regex": "..."}。
对 list_int，min/max 约束的是列表长度；对 str/enum，regex 要求全串匹配。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

SCOPE_GLOBAL = "global"
SCOPE_PLATFORM = "platform"
SCOPE_ACCOUNT = "account"
SCOPE_CONVERSATION = "conversation"

SOURCE_BUILTIN = "builtin"
SOURCE_ENV_MANAGED = "env_managed"

MODE_IMMEDIATE = "immediate"
MODE_RECONNECT = "reconnect"
MODE_RESTART = "restart"

VALID_VALUE_TYPES = ("int", "float", "bool", "str", "enum", "json", "list_int")


@dataclass(frozen=True)
class ConfigKey:
    """单个配置键的注册元数据。"""

    key: str
    scope_kind: str = SCOPE_GLOBAL
    value_type: str = "str"
    default_value: object = None
    inheritable: bool = True
    effective_mode: str = MODE_IMMEDIATE
    validation: dict = field(default_factory=dict)
    source: str = SOURCE_BUILTIN
    description: str = ""


def _key(
    key: str,
    value_type: str,
    default_value: object,
    *,
    inheritable: bool = True,
    effective_mode: str = MODE_IMMEDIATE,
    validation: dict | None = None,
    source: str = SOURCE_BUILTIN,
    description: str = "",
) -> ConfigKey:
    """构造 ConfigKey 的简写：validation 自动补上 type 字段。"""
    full_validation = {"type": value_type}
    full_validation.update(validation or {})
    return ConfigKey(
        key=key,
        scope_kind=SCOPE_GLOBAL,
        value_type=value_type,
        default_value=default_value,
        inheritable=inheritable,
        effective_mode=effective_mode,
        validation=full_validation,
        source=source,
        description=description,
    )


# ---------- builtin 全局键（从 src/config.py 挑选的常用子集，约 50 个） ----------
BUILTIN_KEYS: tuple[ConfigKey, ...] = (
    # ---- 模型 / AI ----
    _key("AI_ENABLED", "bool", True, description="AI 回复总开关（关=不请求 Provider，普通功能不受影响）"),
    _key("AI_MAX_RETRIES", "int", 3, validation={"min": 0, "max": 20}, description="单次逻辑 AI 操作的最大重试次数"),
    _key("MAX_CONCURRENT_AI", "int", 3, effective_mode=MODE_RESTART, validation={"min": 1, "max": 100},
         description="同时处理消息的并发上限（需重启）"),
    _key("CONTEXT_SIZE", "int", 300, validation={"min": 1, "max": 2000}, description="注入对话的历史条数"),
    _key("DEEPSEEK_MODEL", "str", "deepseek-flash", description="群聊对话模型名（以服务端 /v1/models 列为准）"),
    _key("DEEPSEEK_API_URL", "str", "https://api.deepseek.com/chat/completions",
         effective_mode=MODE_RESTART, validation={"regex": r"^https?://.+"},
         description="对话模型 API 地址（本机模型填 http://127.0.0.1:<端口>/v1/chat/completions）"),
    _key("DEEPSEEK_MAX_TOKENS", "int", 200, validation={"min": 1, "max": 65536}, description="AI 输出 token 上限（max_tokens）"),
    _key("DEEPSEEK_API_KEY", "str", "", description="对话模型 API 密钥（导出时脱敏）"),
    _key("AI_ALLOW_LOOPBACK_NO_KEY", "bool", True,
         description="本机回环模型免密钥：地址为 127.0.0.1/localhost/::1 时允许 API 密钥留空"),
    _key("REPLY_PROBABILITY", "float", 0.35, validation={"min": 0.0, "max": 1.0},
         description="接话频率：被 @ 时按此概率回复（1.0=句句都回）"),
    _key("MENTION_REPLY_GATE_ENABLED", "bool", False,
         description="@ 门控（仅官方桥接部署开；NapCat 保持关=@ 必回）"),
    _key("TOXIC_MODEL", "str", "deepseek-flash", description="引战检测模型（留空回退 DeepSeek）"),
    _key("VISION_ENABLED", "bool", True, description="图片识图总开关（关闭后不描述群图/转发图）"),
    _key("VISION_TIMEOUT", "int", 30, validation={"min": 1, "max": 600}, description="识图超时（秒）"),
    _key("VISION_ROUTE_MODE", "enum", "auto", validation={"enum": ["auto", "external", "native"]},
         description="识图路由：auto=主模型支持时直看/external=永远外部识图/native=强制主模型直看"),
    _key("MEMORY_ENABLED", "bool", True, description="长期记忆总开关（关=不读/写；短期 Context 不受影响）"),
    _key("PERSONA_DEFAULT", "str", "flowerie", description="默认人格 id（兜底）"),
    # ---- 网页搜索 ----
    _key("AI_SEARCH_ENABLED", "bool", False, description="AI 搜索工具开关（web_search/web_fetch）"),
    _key("SEARCH_ENGINES", "str", "ddg,bing,searxng,ddg-lite", description="启用引擎与回退顺序（逗号分隔）"),
    _key("SEARCH_MAX_RESULTS", "int", 5, validation={"min": 1, "max": 10}, description="默认结果条数"),
    _key("SEARCH_TIMEOUT", "int", 10, validation={"min": 10, "max": 30}, description="单引擎请求超时（秒）"),
    # ---- 行为与回复 ----
    _key("ONLY_REPLY_WHEN_AT", "bool", False, description="仅回复 @ 消息（哑巴模式）"),
    _key("USER_COOLDOWN", "int", 5, validation={"min": 0, "max": 86400}, description="用户冷却（秒）"),
    _key("BOT_COOLDOWN", "int", 2, validation={"min": 0, "max": 86400}, description="机器人冷却（秒）"),
    _key("MAX_REPLY_LENGTH", "int", 40, validation={"min": 1, "max": 1000}, description="最大回复长度"),
    _key("MAX_CONSECUTIVE_REPLIES", "int", 3, validation={"min": 0, "max": 100}, description="连续回复上限"),
    _key("SPLIT_REPLY_ENABLED", "bool", True, description="分句发送：短回复按空格与标点拆成多条独立消息"),
    _key("SPLIT_REPLY_LOWER", "int", 40, validation={"min": 1, "max": 200}, description="低于此长度才拆分"),
    _key("SPLIT_REPLY_DISABLE_AT", "int", 100, validation={"min": 1, "max": 2000}, description="高于此长度不拆分，整条发送"),
    _key("SPLIT_REPLY_MAX_MESSAGES", "int", 3, validation={"min": 1, "max": 20}, description="单次分句回复最多条数"),
    _key("NIGHT_SILENCE_START", "int", 0, validation={"min": 0, "max": 23}, description="夜间静默开始（小时 0-23）"),
    _key("NIGHT_SILENCE_END", "int", 8, validation={"min": 1, "max": 24}, description="夜间静默结束（小时 1-24）"),
    _key("ACTIVE_CHAT_PROBABILITY", "float", 0.10, validation={"min": 0.0, "max": 1.0},
         description="主动聊天循环触发概率"),
    _key("PROACTIVE_CHAT_ENABLED", "bool", True, description="主动聊天总开关"),
    _key("REPEAT_ENABLED", "bool", True, description="复读检测开关"),
    _key("ANTI_SPAM_ENABLED", "bool", True, description="防刷/冷却逻辑开关"),
    _key("POKE_REPLY_ENABLED", "bool", True, description="戳戳回复开关"),
    # ---- 稳定性与预算 ----
    _key("EVENT_PROCESS_TIMEOUT", "int", 90, validation={"min": 1, "max": 3600},
         description="单条消息处理超时（秒）：超过视为卡死跳过"),
    _key("AI_CIRCUIT_BREAKER_FAILURES", "int", 10, validation={"min": 1, "max": 1000},
         description="AI 熔断失败阈值（Provider 级，可重试瞬时失败计数）"),
    _key("AI_CIRCUIT_BREAKER_PAUSE_SECONDS", "int", 60, validation={"min": 1, "max": 86400},
         description="AI 熔断冷却（秒）"),
    _key("DAILY_AI_CALL_BUDGET", "int", 1000, validation={"min": 0, "max": 1000000000},
         description="全局每日 AI 调用上限（0=不限；>0 时超出即闭嘴）"),
    _key("GROUP_DAILY_AI_CALL_BUDGET", "int", 300, validation={"min": 0, "max": 1000000000},
         description="每群每日 AI 调用上限（0=不限）"),
    _key("BUDGET_EXHAUSTED_NOTICE", "bool", True, description="额度用尽时在群里说一句提示（每天每群一次）"),
    # ---- Web UI ----
    _key("WEB_UI_ENABLED", "bool", True, effective_mode=MODE_RESTART, description="Web UI 开关（需重启）"),
    _key("WEB_UI_PORT", "int", 8080, effective_mode=MODE_RESTART, validation={"min": 1, "max": 65535},
         description="Web UI 端口（需重启）"),
    _key("WEB_UI_ALLOW_LAN", "bool", False, effective_mode=MODE_RESTART,
         description="绑定 0.0.0.0 局域网可访问（需重启；请勿直接暴露公网）"),
    _key("WEB_UI_TOKEN_TTL_SECONDS", "int", 3600, validation={"min": 60, "max": 604800},
         description="登录 token 有效期（秒）"),
    # ---- 枚举类全局键 ----
    _key("STORAGE_BACKEND", "enum", "sqlite", effective_mode=MODE_RESTART,
         validation={"enum": ["sqlite", "postgres"]}, description="存储后端（sqlite=默认；postgres=可选）"),
    _key("PLUGIN_PROTECTION", "enum", "normal", validation={"enum": ["normal", "relaxed", "unsafe"]},
         description="插件保护级别（normal/relaxed/unsafe；unsafe 风险自负）"),
)

# ---------- env_managed 键（启动环境管理，面板只读，写拒绝） ----------
ENV_MANAGED_KEYS: tuple[ConfigKey, ...] = (
    _key("FLOWERIE_DATA_DIR", "str", "", inheritable=False, effective_mode=MODE_RESTART,
         source=SOURCE_ENV_MANAGED, description="数据目录根（由启动环境管理，面板只读）"),
    _key("WS_HOST", "str", "127.0.0.1", inheritable=False, effective_mode=MODE_RESTART,
         source=SOURCE_ENV_MANAGED, description="反向 WS 监听地址（由启动环境管理，面板只读）"),
    _key("WS_PORT", "int", 3001, inheritable=False, effective_mode=MODE_RESTART,
         validation={"min": 1, "max": 65535}, source=SOURCE_ENV_MANAGED,
         description="反向 WS 端口（由启动环境管理，面板只读）"),
    _key("LOG_LEVEL", "enum", "INFO", inheritable=False, effective_mode=MODE_RESTART,
         validation={"enum": ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]},
         source=SOURCE_ENV_MANAGED, description="日志级别（由启动环境管理，面板只读）"),
    _key("LOG_FORMAT", "enum", "text", inheritable=False, effective_mode=MODE_RESTART,
         validation={"enum": ["text", "json"]}, source=SOURCE_ENV_MANAGED,
         description="日志格式 text/json（由启动环境管理，面板只读）"),
)

ALL_REGISTERED_KEYS: tuple[ConfigKey, ...] = BUILTIN_KEYS + ENV_MANAGED_KEYS

BUILTIN_KEY_MAP: dict[str, ConfigKey] = {k.key: k for k in ALL_REGISTERED_KEYS}


def normalize_value(key: ConfigKey, value: object) -> object:
    """按 key.validation 把用户输入规范化为原生 Python 值；非法抛 ValueError（信息不含 secret）。

    返回值会被 json.dumps 编码后存入 config_values.value。
    """
    vtype = key.validation.get("type") or key.value_type
    vmin = key.validation.get("min")
    vmax = key.validation.get("max")
    if vtype == "int":
        if isinstance(value, bool):
            raise ValueError(f"{key.key} 必须是整数，当前: {value!r}")
        if isinstance(value, int):
            num = value
        elif isinstance(value, str):
            try:
                num = int(value.strip())
            except ValueError:
                raise ValueError(f"{key.key} 必须是整数，当前: {value!r}") from None
        else:
            raise ValueError(f"{key.key} 必须是整数，当前: {value!r}")
        _check_range(key.key, num, vmin, vmax)
        return num
    if vtype == "float":
        if isinstance(value, bool):
            raise ValueError(f"{key.key} 必须是数字，当前: {value!r}")
        if isinstance(value, (int, float)):
            num = float(value)
        elif isinstance(value, str):
            try:
                num = float(value.strip())
            except ValueError:
                raise ValueError(f"{key.key} 必须是数字，当前: {value!r}") from None
        else:
            raise ValueError(f"{key.key} 必须是数字，当前: {value!r}")
        if num != num or num in (float("inf"), float("-inf")):
            raise ValueError(f"{key.key} 不能是 NaN/Infinity")
        _check_range(key.key, num, vmin, vmax)
        return num
    if vtype == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            low = value.strip().lower()
            if low in ("true", "yes", "on", "1"):
                return True
            if low in ("false", "no", "off", "0"):
                return False
        elif isinstance(value, int) and value in (0, 1):
            return bool(value)
        raise ValueError(f"{key.key} 必须是布尔值（true/false），当前: {value!r}")
    if vtype == "str":
        if value is None:
            raise ValueError(f"{key.key} 不能为空值")
        text = value if isinstance(value, str) else str(value)
        regex = key.validation.get("regex")
        if regex is not None and not re.fullmatch(regex, text):
            raise ValueError(f"{key.key} 取值不符合格式要求")
        return text
    if vtype == "enum":
        candidates = key.validation.get("enum") or []
        raw = value.strip() if isinstance(value, str) else str(value)
        for candidate in candidates:
            if isinstance(candidate, str) and candidate.lower() == raw.lower():
                return candidate
        raise ValueError(f"{key.key} 必须是 {candidates} 之一，当前: {value!r}")
    if vtype == "list_int":
        if isinstance(value, str):
            text = value.strip()
            if text.startswith("["):
                try:
                    data = json.loads(text)
                except json.JSONDecodeError:
                    raise ValueError(f"{key.key} 必须是整数列表（JSON 数组或逗号分隔），当前: {value!r}") from None
            else:
                data = [part.strip() for part in text.split(",") if part.strip()]
        elif isinstance(value, (list, tuple)):
            data = list(value)
        else:
            raise ValueError(f"{key.key} 必须是整数列表（JSON 数组或逗号分隔），当前: {value!r}")
        numbers = []
        for item in data:
            if isinstance(item, bool):
                raise ValueError(f"{key.key} 整数列表含非法元素: {item!r}")
            if isinstance(item, int):
                numbers.append(item)
            elif isinstance(item, str):
                try:
                    numbers.append(int(item.strip()))
                except ValueError:
                    raise ValueError(f"{key.key} 整数列表含非法元素: {item!r}") from None
            else:
                raise ValueError(f"{key.key} 整数列表含非法元素: {item!r}")
        _check_range(key.key, len(numbers), vmin, vmax, subject="列表长度")
        return numbers
    if vtype == "json":
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError:
                raise ValueError(f"{key.key} 必须是合法 JSON，当前: {value!r}") from None
        elif isinstance(value, (dict, list, str, int, float, bool)) or value is None:
            parsed = value
        else:
            raise ValueError(f"{key.key} 必须是合法 JSON，当前: {value!r}")
        try:
            json.dumps(parsed, ensure_ascii=False)
        except (TypeError, ValueError):
            raise ValueError(f"{key.key} 必须是可序列化的 JSON 值") from None
        return parsed
    raise ValueError(f"{key.key} 的校验类型未知: {vtype!r}")


def _check_range(key_name: str, num, vmin, vmax, *, subject: str = "取值") -> None:
    if vmin is not None and num < vmin:
        raise ValueError(f"{key_name} {subject}不能小于 {vmin}，当前: {num}")
    if vmax is not None and num > vmax:
        raise ValueError(f"{key_name} {subject}不能大于 {vmax}，当前: {num}")


def validate_value(key: ConfigKey, value: object) -> tuple[bool, str | None]:
    """按 validation 校验取值，返回 (ok, error)。error 为 None 表示合法。"""
    try:
        normalize_value(key, value)
    except ValueError as exc:
        return False, str(exc)
    return True, None


__all__ = [
    "ConfigKey",
    "BUILTIN_KEYS",
    "ENV_MANAGED_KEYS",
    "ALL_REGISTERED_KEYS",
    "BUILTIN_KEY_MAP",
    "normalize_value",
    "validate_value",
    "SCOPE_GLOBAL",
    "SCOPE_PLATFORM",
    "SCOPE_ACCOUNT",
    "SCOPE_CONVERSATION",
    "SOURCE_BUILTIN",
    "SOURCE_ENV_MANAGED",
    "MODE_IMMEDIATE",
    "MODE_RECONNECT",
    "MODE_RESTART",
    "VALID_VALUE_TYPES",
]
