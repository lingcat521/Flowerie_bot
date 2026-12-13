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


# ---------- builtin 全局键（src/config.py Settings 的全部全局类字段；账号/连接/env_managed 与
# ---------- 部署层路径键按 design.md §2/§5 不在此列） ----------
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
    # ---- 模型补充：引战检测 / 群消息分析 ----
    _key("TOXIC_API_KEY", "str", None, description="引战检测 API 密钥（留空回退 DeepSeek；导出脱敏）"),
    _key("TOXIC_API_URL", "str", None, description="引战检测 API 地址（留空回退 DeepSeek）"),
    _key("MESSAGE_ANALYSIS_GROUP_IDS", "list_int", [], description="启用独立群消息分析的群号列表"),
    _key("MESSAGE_ANALYSIS_API_URL", "str", "", description="群消息分析模型 API 地址"),
    _key("MESSAGE_ANALYSIS_API_KEY", "str", "", description="群消息分析模型 API 密钥（导出脱敏）"),
    _key("MESSAGE_ANALYSIS_MODEL", "str", "", description="群消息分析模型名"),
    _key("MESSAGE_ANALYSIS_PREFERENCE_API_URL", "str", "", description="群消息偏好提炼模型 API 地址"),
    _key("MESSAGE_ANALYSIS_PREFERENCE_API_KEY", "str", "", description="群消息偏好提炼模型 API 密钥（导出脱敏）"),
    _key("MESSAGE_ANALYSIS_PREFERENCE_MODEL", "str", "", description="群消息偏好提炼模型名"),
    _key("MESSAGE_ANALYSIS_TOXIC_API_URL", "str", "", description="分析专用引战检测 API 地址"),
    _key("MESSAGE_ANALYSIS_TOXIC_API_KEY", "str", "", description="分析专用引战检测 API 密钥（导出脱敏）"),
    _key("MESSAGE_ANALYSIS_TOXIC_MODEL", "str", "", description="分析专用引战检测模型名"),
    _key("MESSAGE_ANALYSIS_TIMEOUT", "int", 3, validation={"min": 1, "max": 30},
         description="单条群消息分析超时（秒）"),
    _key("MESSAGE_ANALYSIS_DAILY_LIMIT", "int", 1000, validation={"min": 1},
         description="全局每日群消息分析调用上限"),
    _key("MESSAGE_ANALYSIS_GROUP_DAILY_LIMIT", "int", 300, validation={"min": 1},
         description="每群每日群消息分析调用上限"),
    # ---- 模型补充：视觉识图 ----
    _key("VISION_API_KEY", "str", None, description="识图 API 密钥（留空回退 DeepSeek；导出脱敏）"),
    _key("VISION_API_URL", "str", None, description="识图 API 地址（留空回退 DeepSeek）"),
    _key("VISION_MODEL", "str", "deepseek-flash", description="识图模型名（留空回退 DeepSeek）"),
    _key("NATIVE_VISION_MODELS", "str", "Agents-A1,Sage-A1.5", description="主模型原生识图白名单（逗号分隔）"),
    _key("VISION_REPLY_ON_IMAGE", "bool", False, description="纯图片消息是否触发 AI 回复（关=只识图不回）"),
    _key("VISION_CHAT_MAX_TOKENS", "int", 8000, validation={"min": 1, "max": 65536},
         description="识图对话 token 上限"),
    _key("VISION_FORWARD_IMAGES", "bool", False, description="识别合并转发（聊天记录）里的图片"),
    _key("MAX_CUSTOM_PROMPT_LENGTH", "int", 2000, validation={"min": 1, "max": 100000},
         description="自定义 Prompt（全局/群聊）最大长度"),
    # ---- 模型补充：AI 内置工具层 ----
    _key("AI_TOOL_PROMPT", "bool", True, description="给模型注入「工具怎么用」说明（关=只靠工具 schema）"),
    _key("AI_ADMIN_ENABLED", "bool", False, description="AI 可自主禁言/解禁（仍要求发起人是群主/管理员）"),
    _key("AI_STICKER_ENABLED", "bool", False, description="AI 可自主搜索/发送表情包（仍受群级冷却约束）"),
    _key("AI_MEMORY_ENABLED", "bool", False, description="AI 可主动读取当前用户的群记忆"),
    _key("AI_GROUP_INFO_ENABLED", "bool", False, description="AI 可查看群成员名单"),
    _key("AI_PROFILES_ENABLED", "bool", False, description="AI 可读群友画像"),
    _key("AI_KNOWLEDGE_ENABLED", "bool", False, description="AI 可检索群知识/梗"),
    _key("AI_POKE_ENABLED", "bool", False, description="AI 可戳一戳（不戳管理员/自己/Bot）"),
    _key("AI_QZONE_ENABLED", "bool", False, description="AI 可自主发表/删除 QQ空间说说"),
    _key("AI_QZONE_MAX_PER_DAY", "int", 1, validation={"min": 0, "max": 100},
         description="AI 每天最多发几条说说（0=不限）"),
    _key("AI_QZONE_AUTO_ENABLED", "bool", False, description="AI 定时自己发说说（像真人一样偶尔发动态）"),
    _key("AI_QZONE_AUTO_INTERVAL_HOURS", "int", 24, validation={"min": 1, "max": 720},
         description="AI 自主发动态间隔（小时）"),
    # ---- 高级记忆（LivingMemory / Blossom）----
    _key("BLOSSOM_MEMORY_ENABLED", "bool", False,
         description="高级记忆（LivingMemory）总开关（默认关=零模型资源）"),
    _key("BLOSSOM_MEMORY_EMBEDDING_ENABLED", "bool", False, description="向量模型（Embedding）子开关"),
    _key("BLOSSOM_MEMORY_RERANKER_ENABLED", "bool", False, description="重排序模型（Reranker）子开关"),
    _key("BLOSSOM_MEMORY_EXTRACT_ENABLED", "bool", False, description="自动提取记忆子开关"),
    _key("BLOSSOM_MEMORY_RETRIEVAL_ENABLED", "bool", False, description="长期记忆检索子开关"),
    _key("BLOSSOM_MEMORY_EMBEDDING_MODEL", "str", "", effective_mode=MODE_RESTART, description="向量模型名"),
    _key("BLOSSOM_MEMORY_EMBEDDING_API_URL", "str", "", effective_mode=MODE_RESTART,
         description="向量模型 API 地址（OpenAI 兼容）"),
    _key("BLOSSOM_MEMORY_EMBEDDING_API_KEY", "str", "", description="向量模型 API 密钥（导出脱敏）"),
    _key("BLOSSOM_MEMORY_RERANKER_MODEL", "str", "", effective_mode=MODE_RESTART, description="重排序模型名"),
    _key("BLOSSOM_MEMORY_RERANKER_API_URL", "str", "", effective_mode=MODE_RESTART,
         description="重排序模型 API 地址"),
    _key("BLOSSOM_MEMORY_RERANKER_API_KEY", "str", "", description="重排序模型 API 密钥（导出脱敏）"),
    _key("BLOSSOM_MEMORY_VECTOR_DIMENSION", "int", 1024, validation={"min": 1, "max": 8192},
         description="向量维度"),
    _key("BLOSSOM_MEMORY_RETRIEVAL_TOP_K", "int", 5, validation={"min": 1, "max": 100}, description="检索召回条数"),
    _key("BLOSSOM_MEMORY_RERANK_TOP_K", "int", 3, validation={"min": 1, "max": 100},
         description="重排序后保留条数"),
    _key("BLOSSOM_MEMORY_SIMILARITY_THRESHOLD", "float", 0.6, validation={"min": 0.0, "max": 1.0},
         description="语义相似度阈值"),
    _key("BLOSSOM_MEMORY_MAX_ENTRIES", "int", 2000, validation={"min": 1, "max": 1000000},
         description="每组语义记忆条目上限（超限清理最旧）"),
    _key("BLOSSOM_MEMORY_TTL_DAYS", "int", 90, validation={"min": 0, "max": 36500},
         description="语义记忆保留天数（0=永久）"),
    _key("BLOSSOM_MEMORY_DAILY_EXTRACT_LIMIT", "int", 20, validation={"min": 0, "max": 100000},
         description="每日自动提取上限（防刷量）"),
    # ---- 群级熔断与限速 ----
    _key("GROUP_CIRCUIT_BREAKER_FAILURES", "int", 5, validation={"min": 1, "max": 1000},
         description="群级熔断失败阈值（该群逻辑请求连续失败即熔断该群）"),
    _key("GROUP_CIRCUIT_BREAKER_PAUSE_SECONDS", "int", 30, validation={"min": 1, "max": 86400},
         description="群级熔断冷却（秒）"),
    _key("GROUP_CIRCUIT_BREAKER_MAX_GROUPS", "int", 1000, validation={"min": 1, "max": 100000},
         description="群级熔断器容量上限（超出淘汰最旧）"),
    _key("GROUP_CIRCUIT_BREAKER_TTL_SECONDS", "int", 604800, validation={"min": 1, "max": 31536000},
         description="群级熔断器空闲 TTL（秒）"),
    _key("USER_AI_CALL_MIN_INTERVAL", "int", 10, validation={"min": 0, "max": 86400},
         description="同一用户两次 AI 回复的最小间隔（秒，0=不限）"),
    # ---- 上下文备份 / 每日摘要 / 群友画像 ----
    _key("CONTEXT_BACKUP_INTERVAL", "int", 60, validation={"min": 1, "max": 3600},
         description="上下文崩溃持久化备份周期（秒）"),
    _key("DIGEST_ENABLED", "bool", False, description="每日群聊摘要总开关（凌晨定点压缩当天对话）"),
    _key("DIGEST_AT_HOUR", "int", 0, validation={"min": 0, "max": 23}, description="摘要触发时刻（小时，本地时区）"),
    _key("DIGEST_AT_MINUTE", "int", 0, validation={"min": 0, "max": 59}, description="摘要触发时刻（分钟）"),
    _key("DIGEST_TIMEZONE", "str", "Asia/Shanghai", effective_mode=MODE_RESTART, description="摘要触发时区"),
    _key("DIGEST_MIN_MESSAGES", "int", 10, validation={"min": 1, "max": 100000},
         description="缓冲不足该条数的安静群跳过"),
    _key("DIGEST_MAX_CHARS", "int", 400000, validation={"min": 1, "max": 100000000},
         description="单群喂给摘要的字符上限"),
    _key("DIGEST_BUFFER_PER_GROUP", "int", 12000, validation={"min": 1, "max": 1000000},
         description="每群消息缓冲上限（条）"),
    _key("DIGEST_MAX_GROUPS_PER_RUN", "int", 20, validation={"min": 1, "max": 10000},
         description="单轮最多处理群数（防爆额度）"),
    _key("DIGEST_SOURCE", "enum", "buffer", validation={"enum": ["buffer", "archive"]},
         description="摘要数据源：buffer=内存缓冲 / archive=隐私存档 txt"),
    _key("PROFILE_ENABLED", "bool", False, description="群友画像总开关（开=每日摘要后提炼并注入对话）"),
    _key("PROFILE_MAX_TOKENS", "int", 2048, validation={"min": 1, "max": 65536},
         description="画像提取的输出上限（token）"),
    _key("PROFILE_MAX_MEMBERS", "int", 8, validation={"min": 1, "max": 200},
         description="注入对话的活跃成员画像上限"),
    _key("PROFILE_SECTION_TTL_DAYS", "int", 30, validation={"min": 0, "max": 36500},
         description="画像单字段多少天没更新就淘汰（0=永久）"),
    # ---- 群管理 / 管理员 / 白名单 ----
    _key("ADMIN_CONSOLE_ENABLED", "bool", True, description="群管理控制台开关（关=面板提示不可用）"),
    _key("ADMIN_COMMANDS_ENABLED", "bool", True,
         description="群内管理指令开关（/mute /unmute /admin；关=指令不响应）"),
    _key("ADMIN_ROLE_CACHE_SECONDS", "int", 60, validation={"min": 0, "max": 86400},
         description="Bot/成员角色查询缓存秒数（0=不缓存，每次都问平台）"),
    _key("ADMIN_QQ_IDS", "list_int", None, description="管理员 QQ 列表（可执行 /memory_clear 等管理指令）"),
    _key("ALLOWED_GROUP_IDS", "list_int", None, description="群白名单（空=不限）"),
    _key("TOXIC_GROUP_IDS", "list_int", None, description="启用引战检测的群列表"),
    _key("MEMORY_DISABLED_GROUPS", "list_int", None, description="这些群里完全禁止写入记忆"),
    # ---- 私聊 ----
    _key("PRIVATE_CHAT_ENABLED", "bool", False, description="私聊总开关（关=私聊消息一律不理）"),
    _key("PRIVATE_CHAT_ALLOWED_QQS", "list_int", None, description="允许私聊的 QQ（空=只允许管理员）"),
    _key("PRIVATE_CHAT_ALLOW_STRANGERS", "bool", False, description="是否允许临时会话/陌生人私聊"),
    _key("PRIVATE_CHAT_COOLDOWN_SECONDS", "int", 3, validation={"min": 0, "max": 86400},
         description="同一人私聊冷却（秒）"),
    _key("PRIVATE_CHAT_CONTEXT_SIZE", "int", 40, validation={"min": 1, "max": 2000},
         description="私聊注入的历史条数"),
    _key("PRIVATE_CHAT_MEMORY_ENABLED", "bool", True, description="私聊记忆写入/读取（按 QQ 独立隔离）"),
    # ---- QQ空间 ----
    _key("QZONE_ENABLED", "bool", True, description="QQ空间功能开关（关=面板提示不可用）"),
    _key("QZONE_DEFAULT_UGC_RIGHT", "int", 1, validation={"min": 1, "max": 128},
         description="默认查看权限（1 所有人 / 4 好友 / 16 部分好友 / 64 仅自己）"),
    _key("QZONE_MAX_HISTORY", "int", 100, validation={"min": 1, "max": 100000},
         description="本机发布历史最大条数（超出淘汰最旧）"),
    _key("QZONE_IMAGE_MAX", "int", 50, validation={"min": 1, "max": 10000},
         description="QQ空间配图池上限（按修改时间取最新 N 张）"),
    _key("QZONE_IMAGE_DESCRIBE_LIMIT", "int", 12, validation={"min": 1, "max": 200},
         description="单次列图时最多识图几张（防打爆视觉额度）"),
    # ---- 主动发言与复读补充 ----
    _key("ACTIVE_CHAT_COOLDOWN", "int", 180, validation={"min": 0, "max": 86400},
         description="主动聊天循环冷却（秒）"),
    _key("BOT_CONSECUTIVE_REPLY_COOLDOWN", "int", 60, validation={"min": 0, "max": 86400},
         description="连续回复后的冷却（秒）"),
    _key("ACTIVE_CHAT_INTERVAL_MIN_SECONDS", "int", 5, validation={"min": 1, "max": 3600},
         description="主动聊天轮询间隔下限（秒）"),
    _key("ACTIVE_CHAT_INTERVAL_MAX_SECONDS", "int", 10, validation={"min": 1, "max": 3600},
         description="主动聊天轮询间隔上限（秒）"),
    _key("ACTIVE_CHAT_CONSECUTIVE_COOLDOWN_SECONDS", "int", 1800, validation={"min": 0, "max": 86400},
         description="连续主动发言后的冷却（秒）"),
    _key("PROACTIVE_MESSAGE_MIN_PROBABILITY", "float", 0.01, validation={"min": 0.0, "max": 1.0},
         description="上下文随机回复概率钳制下限"),
    _key("PROACTIVE_MESSAGE_MAX_PROBABILITY", "float", 0.05, validation={"min": 0.0, "max": 1.0},
         description="上下文随机回复概率钳制上限"),
    _key("PROACTIVE_MESSAGE_BASE_PROBABILITY", "float", 0.03, validation={"min": 0.0, "max": 1.0},
         description="上下文随机回复基础概率"),
    _key("PROACTIVE_MESSAGE_USER_BOOST", "float", 0.01, validation={"min": 0.0, "max": 1.0},
         description="最近 5 条中用户消息 >= 2 时的概率增量"),
    _key("PROACTIVE_MESSAGE_SINGLE_USER_PROBABILITY", "float", 0.02, validation={"min": 0.0, "max": 1.0},
         description="最近消息全来自同一用户时的低概率（防刷屏）"),
    _key("PROACTIVE_MESSAGE_SHORT_MESSAGE_PROBABILITY", "float", 0.02, validation={"min": 0.0, "max": 1.0},
         description="最近一条消息 < 2 字符时的低概率"),
    _key("PROACTIVE_MESSAGE_EMPTY_CONTEXT_PROBABILITY", "float", 0.02, validation={"min": 0.0, "max": 1.0},
         description="群尚无上下文时使用的概率"),
    _key("PROACTIVE_MESSAGE_BOT_MULTIPLIER", "float", 0.3, validation={"min": 0.0, "max": 1.0},
         description="最近 3 条中机器人 >= 2 条时的衰减系数"),
    _key("REPEAT_WINDOW", "int", 120, validation={"min": 0, "max": 86400}, description="复读检测窗口（秒）"),
    _key("REPEAT_THRESHOLD", "int", 3, validation={"min": 1, "max": 100}, description="复读判定阈值（条）"),
    _key("TOXIC_WARNING_COOLDOWN", "int", 900, validation={"min": 0, "max": 86400},
         description="引战警告冷却（秒）"),
    # ---- 存档与审计 ----
    _key("ARCHIVE_ENABLED", "bool", False, description="启用消息存档（默认关，隐私优先）"),
    _key("ARCHIVE_RETENTION_DAYS", "int", 0, validation={"min": 0, "max": 36500},
         description="存档保留天数（0=永久；>0 自动清理过期文件）"),
    _key("ARCHIVE_MAX_SIZE_MB", "int", 0, validation={"min": 0, "max": 1048576},
         description="每群存档目录总大小上限 MB（0=不限；超出删最旧）"),
    _key("AUDIT_LOG_MAX_MB", "int", 0, validation={"min": 0, "max": 10240},
         description="审计日志轮转上限（MB）；0=不轮转"),
    # ---- 表情包（Sticker）----
    _key("STICKER_ENABLED", "bool", False, description="表情包功能总开关"),
    _key("STICKER_NATIVE_MAX_IMAGES", "int", 4, validation={"min": 0, "max": 20},
         description="主模型原生识图时内联图片本体张数上限（防 token 爆炸）"),
    _key("STICKER_REPLY_PROBABILITY", "float", 0.10, validation={"min": 0.0, "max": 1.0},
         description="被 @ 或叫名字回复后附带表情包的概率"),
    _key("STICKER_MARKER_ENABLED", "bool", True,
         description="允许模型用文本标记 [STICKER:文件名] 选表情包"),
    _key("STICKER_INDEX_LIMIT", "int", 30, validation={"min": 0, "max": 1000},
         description="表情包扫描时新索引的数量上限（0=不限）"),
    _key("STICKER_INDEX_WORKERS", "int", 4, validation={"min": 1, "max": 32}, description="表情包索引并发数"),
    _key("STICKER_COOLDOWN", "int", 60, validation={"min": 0, "max": 86400},
         description="同一群两次表情包的最小间隔（秒）"),
    _key("STICKER_MAX_LIST", "int", 30, validation={"min": 1, "max": 500},
         description="提供给模型的可用表情包描述上限（防 token 膨胀）"),
    # ---- 群聊梗/黑话知识层（Meme Knowledge）----
    _key("MEME_LEARNING_ENABLED", "bool", False, description="每日梗总结任务总开关（默认关）"),
    _key("MEME_SUMMARY_INTERVAL_HOURS", "int", 24, validation={"min": 1, "max": 720},
         description="每日总结周期（小时）"),
    _key("MAX_GROUP_MEMES", "int", 500, validation={"min": 10, "max": 100000},
         description="每群知识条数上限（防无限增长）"),
    _key("MEME_BUFFER_PER_GROUP", "int", 1000, validation={"min": 50, "max": 1000000},
         description="每群消息缓冲上限（条）"),
    _key("MEME_MAX_GROUPS_PER_RUN", "int", 20, validation={"min": 1, "max": 10000},
         description="单轮总结最多处理的群数（防 AI 风暴）"),
    _key("MEME_MIN_MESSAGES_PER_SUMMARY", "int", 10, validation={"min": 1, "max": 100000},
         description="群消息少于该数不总结（宁缺毋滥）"),
    _key("MEME_MAX_SUMMARY_CANDIDATES", "int", 20, validation={"min": 1, "max": 1000},
         description="单群单轮最多写入的候选梗数"),
    # ---- 网页搜索（补充）----
    _key("SEARCH_DEEPSEEK_BASE_URL", "str", "https://api.deepseek.com/anthropic/v1", effective_mode=MODE_RESTART,
         description="DeepSeek 原生搜索 API 根（Anthropic 兼容 Messages）"),
    _key("SEARCH_DEEPSEEK_MODEL", "str", "deepseek-v4-flash", description="DeepSeek 原生搜索模型名"),
    _key("SEARCH_DEEPSEEK_API_KEY", "str", "", description="原生搜索密钥（留空复用 DEEPSEEK_API_KEY；导出脱敏）"),
    _key("SEARCH_DEEPSEEK_MAX_USES", "int", 3, validation={"min": 1, "max": 10},
         description="单次请求最多内部搜索轮数"),
    _key("SEARCH_DEEPSEEK_PRIORITY", "bool", True,
         description="有可用凭据时自动把原生搜索排到链首（无凭据则剔除）"),
    _key("SEARCH_PAID_ENABLED", "bool", True,
         description="付费搜索总开关（关=彻底禁用原生搜索，即使显式配置也不用）"),
    _key("SEARCH_CACHE_TTL", "int", 5, validation={"min": 0, "max": 5},
         description="结果缓存分钟数（0=禁用）"),
    _key("SEARCH_SAFE_SEARCH", "enum", "off", validation={"enum": ["off", "moderate", "strict"]},
         description="安全搜索（off/moderate/strict；Bing/DDG 生效）"),
    _key("SEARCH_FETCH_MAX_CHARS", "int", 2000, validation={"min": 1000, "max": 8000},
         description="web_fetch 正文截断字数"),
    _key("SEARCH_PROOF_REQUIRED", "bool", True, description="结果附来源 URL 要求（开=模型必须引用来源）"),
    # ---- MCP（外部工具）----
    _key("MCP_ENABLED", "bool", False, effective_mode=MODE_RESTART,
         description="MCP 外部工具总开关（默认关，管理员主动配置后启用）"),
    _key("MCP_SERVER_URL", "str", "", effective_mode=MODE_RESTART, description="（单 server）MCP server 地址（HTTP/SSE）"),
    _key("MCP_SERVER_NAME", "str", "mcp", effective_mode=MODE_RESTART, description="（单 server）MCP server 名称"),
    _key("MCP_SERVERS", "str", "", effective_mode=MODE_RESTART,
         description="多 server JSON：[{name,url,allowed_tools?,timeout?,enabled?,auth?}, ...]"),
    _key("MCP_TIMEOUT", "int", 15, validation={"min": 1, "max": 3600},
         description="单次工具调用超时（秒，多 server 未单独指定时用此值）"),
    _key("MCP_MAX_TOOL_CALLS", "int", 5, validation={"min": 1, "max": 100},
         description="单轮对话工具调用次数上限（所有 server 合计）"),
    _key("MCP_ALLOWED_TOOLS", "str", "",
         description="工具 allowlist（逗号分隔，空=放行所有工具）"),
    _key("MCP_CIRCUIT_FAILURES", "int", 5, validation={"min": 1, "max": 1000},
         description="MCP 独立熔断：连续失败阈值（每个 server 各自独立）"),
    _key("MCP_CIRCUIT_PAUSE_SECONDS", "int", 60, validation={"min": 1, "max": 86400},
         description="MCP 熔断冷却（秒）"),
    _key("MCP_AUTH_TYPE", "enum", "", effective_mode=MODE_RESTART,
         validation={"enum": ["", "none", "bearer", "api_key", "header", "basic"]},
         description="（单 server）认证类型：none/bearer/api_key/header/basic（空=无认证）"),
    _key("MCP_AUTH_TOKEN", "str", "", effective_mode=MODE_RESTART,
         description="（单 server）bearer / api_key 的密钥（导出脱敏）"),
    _key("MCP_AUTH_HEADER", "str", "", effective_mode=MODE_RESTART,
         description="（单 server）api_key 的 header 名 / header 模式的 name"),
    _key("MCP_AUTH_USERNAME", "str", "", effective_mode=MODE_RESTART, description="（单 server）basic 用户名"),
    _key("MCP_AUTH_PASSWORD", "str", "", effective_mode=MODE_RESTART,
         description="（单 server）basic 密码（导出脱敏）"),
    # ---- Web UI（补充）----
    _key("WEB_UI_HOST", "str", "127.0.0.1", effective_mode=MODE_RESTART,
         description="Web UI 监听地址（需重启）"),
    _key("WEB_UI_USERNAME", "str", "admin", description="Web UI 登录用户名"),
    _key("WEB_UI_PASSWORD", "str", "", description="Web UI 登录密码（导出脱敏；空=未初始化，走公开注册页）"),
    # ---- Persona（补充）----
    _key("MAX_PERSONA_PROMPT_LENGTH", "int", 8000, validation={"min": 500, "max": 100000},
         description="单个人格 system_prompt 最大长度（字）"),
    _key("PERSONA_MAX_COUNT", "int", 200, validation={"min": 1, "max": 10000},
         description="自定义人格总数上限（内置不计，防无限增长）"),
    # ---- 插件系统（补充）----
    _key("PLUGIN_MAX_COUNT", "int", 100, validation={"min": 1, "max": 10000},
         description="注册表插件总数上限（防无限增长）"),
    _key("PLUGIN_URL_MAX_BYTES", "int", 5242880, validation={"min": 1024, "max": 104857600},
         description="URL 下载插件包大小上限（字节，5MB）"),
    _key("PLUGIN_URL_TIMEOUT", "int", 15, validation={"min": 1, "max": 600},
         description="URL 下载超时（秒）"),
    _key("PLUGIN_ZIP_MAX_UNZIPPED_BYTES", "int", 52428800, validation={"min": 1024, "max": 1073741824},
         description="解压后总大小上限（字节，50MB，防 Zip Bomb）"),
    _key("PLUGIN_ZIP_MAX_FILES", "int", 200, validation={"min": 1, "max": 10000},
         description="包内文件数上限"),
    _key("PLUGIN_LEGACY_CALL_TIMEOUT", "int", 3, validation={"min": 1, "max": 300},
         description="旧通道（plugin_call/event/service）单次投递超时（秒）"),
    _key("PLUGIN_LEGACY_CALL_TIMEOUT_MAX", "int", 30, validation={"min": 1, "max": 3600},
         description="旧通道超时上限（插件可在 payload 请求，但不超此值）"),
    # ---- 文件解析与资源限制 ----
    _key("FILE_PARSE_ENABLED", "bool", True, description="文件解析总开关"),
    _key("FILE_PARSE_GROUP_UPLOAD_ENABLED", "bool", True, description="群上传文件解析开关"),
    _key("FILE_PARSE_FORMATS", "str", "txt,pdf,docx,xlsx,csv",
         description="可解析格式（逗号分隔：txt/pdf/docx/xlsx/csv）"),
    _key("FILE_PARSE_TEXT_FALLBACK", "bool", True, description="无法解析时回退为纯文本提示"),
    _key("MAX_FILE_TEXT_CHARS", "int", 8000, validation={"min": 1, "max": 1000000},
         description="文件解析后提取文本的最大字符数"),
    _key("MAX_FILE_DOWNLOAD_BYTES", "int", 2097152, validation={"min": 1, "max": 104857600},
         description="文件下载解码字节兜底上限（2MB）"),
    _key("MAX_PDF_PAGES", "int", 100, validation={"min": 1, "max": 10000}, description="PDF 最多解析页数"),
    _key("MAX_EXCEL_CELLS", "int", 50000, validation={"min": 1, "max": 10000000},
         description="Excel 最多解析单元格数"),
    _key("MAX_CSV_ROWS", "int", 10000, validation={"min": 1, "max": 1000000}, description="CSV 最多解析行数"),
    _key("MAX_AI_INPUT_CHARS", "int", 8000, validation={"min": 1, "max": 1000000},
         description="单次 AI 输入（上下文+消息）最大字符数"),
    _key("MAX_IMAGES_PER_MESSAGE", "int", 10, validation={"min": 1, "max": 100},
         description="单条消息最多识图张数（防图片轰炸）"),
    _key("MAX_FORWARD_DEPTH", "int", 5, validation={"min": 1, "max": 50}, description="嵌套转发最大展开深度"),
    _key("MAX_FORWARD_MESSAGES", "int", 100, validation={"min": 1, "max": 10000},
         description="转发展开后的消息总数上限"),
    _key("MAX_FORWARD_NODES", "int", 500, validation={"min": 1, "max": 100000},
         description="转发递归遍历节点总数上限"),
    _key("MAX_FORWARD_FETCHES", "int", 20, validation={"min": 1, "max": 1000},
         description="单条消息最多 /get_forward_msg 拉取次数（含缓存去重）"),
    _key("MAX_IMAGE_DOWNLOAD_BYTES", "int", 10485760, validation={"min": 1, "max": 104857600},
         description="单张图片下载大小上限（10MB）"),
    _key("IMAGE_DOWNLOAD_MAX_REDIRECTS", "int", 3, validation={"min": 0, "max": 10},
         description="图片下载最大重定向次数"),
    # ---- 数据治理 ----
    _key("MEMORY_TTL_DAYS", "int", 0, validation={"min": 0, "max": 36500},
         description="用户原话记忆保留天数（0=永久保留）"),
    _key("MODEL_MEMORY_TTL_DAYS", "int", 30, validation={"min": 0, "max": 36500},
         description="AI 推断记忆（model）保留天数（低信任，超期自动过期）"),
    # ---- 业务接管（B4；键名沿用 B2 实际读取的 business.enabled，小写点分命名；账号级
    #      非继承键 business.auto_reply_sessions / business.x_poll_enabled 由
    #      src/services/business_config.py 的 register_business_keys 运行时登记）----
    _key("business.enabled", "bool", False,
         description="业务接管总开关（默认关：未显式开启前事件一律走原路由；account 作用域可覆盖）"),
    _key("business.inbox_retention_days", "int", 30, validation={"min": 0, "max": 36500},
         description="业务收件保留天数（0=永久；可按账号继承覆盖，prune_inbox 只删该账号的过期会话/消息）"),
    _key("business.auto_reply_policy", "enum", "off", validation={"enum": ["off", "allowed_only", "all"]},
         description="自动答复范围（一次只允许一条自动回复路径：off=关 / allowed_only=仅允许清单会话 / all=全部）"),
    # ---- 记忆版本化清理（3.1；默认关=记忆永久保留，贴合按年长期保存的用法；
    #      清理只在单用户单群维度，优先清 expired，current 最后才动）----
    _key("memory.cleanup_enabled", "bool", False,
         description="记忆自动清理开关（默认关=永久保留；开=达到条数上限后按周期清理）"),
    _key("memory.cleanup_max_notes", "int", 50, validation={"min": 1},
         description="触发清理的条数上限（单用户单群维度，含历史版本）"),
    _key("memory.cleanup_keep", "int", 25, validation={"min": 1},
         description="清理后保留的最近条数（不足上限不触发；优先保留 current）"),
    _key("memory.cleanup_period", "enum", "monthly", validation={"enum": ["daily", "monthly", "yearly"]},
         description="清理周期：daily=按日 / monthly=按月（每月 1 日）/ yearly=按年（每年 1 月 1 日）"),
    _key("memory.cleanup_time", "str", "03:00", validation={"regex": r"^([01][0-9]|2[0-3]):[0-5][0-9]$"},
         description="清理执行时刻（HH:MM 24 小时制；与周期共同决定下一次清理时间）"),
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
