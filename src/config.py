import json
import re
from typing import Annotated, List, Optional
from urllib.parse import urlsplit

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from src.core.sanitizer import validate_mcp_server_url
from src.services.mcp_auth import build_auth
from src.utils.message_analysis_config import validate_analysis_config

FILE_PARSE_FORMAT_NAMES = ("txt", "pdf", "docx", "xlsx", "csv")
DEFAULT_FILE_PARSE_FORMATS = ",".join(FILE_PARSE_FORMAT_NAMES)


def normalize_file_formats(value: str) -> str:
    formats = dict.fromkeys(item.strip().lower() for item in value.split(",") if item.strip())
    if any(item not in FILE_PARSE_FORMAT_NAMES for item in formats):
        raise ValueError("支持的格式为 txt、pdf、docx、xlsx、csv")
    return ",".join(formats)


class Settings(BaseSettings):
    # ---- 功能总开关（Web UI 可切换；运行时门控见各组件判断点）----
    AI_ENABLED: bool = True              # 关：不执行 AI 回复/Provider 请求（普通功能不受影响）
    MEMORY_ENABLED: bool = True          # 关：不读/写长期记忆（短期 Context 不受影响）
    BLOSSOM_MEMORY_ENABLED: bool = False  # 高级记忆（LivingMemory）总开关：默认 OFF——零模型资源
    # 高级记忆四子开关（总开关 ON 时才生效；各自默认关闭）
    BLOSSOM_MEMORY_EMBEDDING_ENABLED: bool = False   # 向量模型（Embedding）
    BLOSSOM_MEMORY_RERANKER_ENABLED: bool = False    # 重排序模型（Reranker）
    BLOSSOM_MEMORY_EXTRACT_ENABLED: bool = False     # 自动提取记忆
    BLOSSOM_MEMORY_RETRIEVAL_ENABLED: bool = False   # 长期记忆检索
    # 向量模型配置（Embedding API：OpenAI-compatible）
    BLOSSOM_MEMORY_EMBEDDING_MODEL: str = ""
    BLOSSOM_MEMORY_EMBEDDING_API_URL: str = ""
    BLOSSOM_MEMORY_EMBEDDING_API_KEY: str = ""
    # 重排序模型配置
    BLOSSOM_MEMORY_RERANKER_MODEL: str = ""
    BLOSSOM_MEMORY_RERANKER_API_URL: str = ""
    BLOSSOM_MEMORY_RERANKER_API_KEY: str = ""
    # 检索/存储参数
    BLOSSOM_MEMORY_VECTOR_DIMENSION: int = 1024
    BLOSSOM_MEMORY_RETRIEVAL_TOP_K: int = 5
    BLOSSOM_MEMORY_RERANK_TOP_K: int = 3
    BLOSSOM_MEMORY_SIMILARITY_THRESHOLD: float = 0.6
    BLOSSOM_MEMORY_MAX_ENTRIES: int = 2000        # 每组语义记忆条目上限（超限清理最旧）
    BLOSSOM_MEMORY_TTL_DAYS: int = 90             # 语义记忆 TTL（0=永久）
    BLOSSOM_MEMORY_DAILY_EXTRACT_LIMIT: int = 20  # 每日自动提取上限（防刷量）
    PROACTIVE_CHAT_ENABLED: bool = True   # 主动聊天循环总开关
    REPEAT_ENABLED: bool = True           # 复读检测开关
    ANTI_SPAM_ENABLED: bool = True        # 防刷/冷却逻辑开关

    # ---- 存储后端（默认 SQLite；可选 PostgreSQL——需自建 PG 服务器）----
    STORAGE_BACKEND: str = "sqlite"   # "sqlite" | "postgres"
    DATABASE_URL: str = ""            # postgres://user:pass@host:5432/db（postgres 后端必填）

    # DeepSeek
    QQ_PROTOCOL: str = "onebot"          # 协议端：onebot（NapCat 等）| milky（Milky 协议端，如 Lagrange.Milky/Yogurt）
    MILKY_API_BASE: str = "http://127.0.0.1:8080"   # Milky 协议端 HTTP 根（/api/<action>）
    # 出站段按**哪个客户端档案**收敛（空 = 不收敛，行为与历史一致）：
    #   "go-cqhttp" / "napcat" / "llbot"      → 客户端名（协议按通道推断）
    #   "onebot11:llbot" / "milky:llbot"      → 同名客户端出现在两套协议里时显式写协议
    # 取值必须是 docs/reference/client-profiles.md 里登记过的客户端；未调查的名字不会做任何收敛（只记一条日志）
    CLIENT_PROFILE: str = ""
    MILKY_EVENT_URL: str = "ws://127.0.0.1:8080/event"  # Milky 事件推送 WebSocket
    MILKY_ACCESS_TOKEN: str = ""         # Bearer 鉴权（协议端 access_token）
    DEEPSEEK_API_KEY: str = Field(...)  # 环境变量名 = 字段名（pydantic-settings）
    DEEPSEEK_API_URL: str = "https://api.deepseek.com/chat/completions"
    DEEPSEEK_MODEL: str = "deepseek-flash"      # 官方模型列表：deepseek-flash / deepseek-v4-pro
    # 本机回环模型免 key（v2.7.0）：DEEPSEEK_API_URL 指向 127.0.0.1 / localhost / ::1 时
    # 允许 DEEPSEEK_API_KEY 为空（自建 Ollama / llama.cpp / vLLM / LM Studio 等）。
    # 默认开：只放宽启动校验，不改动任何已有部署；设 false 可恢复「必须填 key」的严格模式。
    AI_ALLOW_LOOPBACK_NO_KEY: bool = True

    # 引战检测 AI（可选；留空则回退用 DeepSeek 的 key/网址/模型）
    TOXIC_API_KEY: Optional[str] = None
    TOXIC_API_URL: Optional[str] = None
    TOXIC_MODEL: Optional[str] = "deepseek-flash"

    # 独立群消息分析模型（仅配置的群启用）
    MESSAGE_ANALYSIS_GROUP_IDS: Annotated[List[int], NoDecode] = []
    MESSAGE_ANALYSIS_API_URL: str = ""
    MESSAGE_ANALYSIS_API_KEY: str = ""
    MESSAGE_ANALYSIS_MODEL: str = ""
    MESSAGE_ANALYSIS_PREFERENCE_API_URL: str = ""
    MESSAGE_ANALYSIS_PREFERENCE_API_KEY: str = ""
    MESSAGE_ANALYSIS_PREFERENCE_MODEL: str = ""
    MESSAGE_ANALYSIS_TOXIC_API_URL: str = ""
    MESSAGE_ANALYSIS_TOXIC_API_KEY: str = ""
    MESSAGE_ANALYSIS_TOXIC_MODEL: str = ""
    MESSAGE_ANALYSIS_TIMEOUT: int = Field(3, ge=1, le=30)
    MESSAGE_ANALYSIS_DAILY_LIMIT: int = Field(1000, ge=1)
    MESSAGE_ANALYSIS_GROUP_DAILY_LIMIT: int = Field(300, ge=1)

    # 视觉识图（花璃看图用；可选，留空回退用 DeepSeek key/网址）
    VISION_API_KEY: Optional[str] = None
    VISION_API_URL: Optional[str] = None
    VISION_ENABLED: bool = True       # 图片识图总开关（关闭：不描述群图/转发图，省 token+隐私）
    VISION_MODEL: Optional[str] = "deepseek-flash"
    VISION_TIMEOUT: int = 30
    # 识图路由：auto=主模型支持时直看/不支持走外部；external=永远外部识图；native=强制主模型直看
    VISION_ROUTE_MODE: str = "auto"
    # 主模型原生识图白名单（VISION_ROUTE_MODE=auto 时据此判断 DEEPSEEK_MODEL 是否支持识图）
    NATIVE_VISION_MODELS: str = "Agents-A1,Sage-A1.5"  # 逗号分隔
    # 纯图片消息（无文本）是否触发 AI 回复：False=只识图记录上下文不回（防刷屏）；True=每图必回
    VISION_REPLY_ON_IMAGE: bool = False
    VISION_CHAT_MAX_TOKENS: int = 8000

    # 是否识别合并转发（聊天记录）里的图片（默认关闭，可省视觉 token；想开在 .env 里设 true）
    VISION_FORWARD_IMAGES: bool = False

    # 稳定性
    # 单条消息处理超时（秒）：超过视为卡死跳过，防止一条慢消息堵住整个群
    EVENT_PROCESS_TIMEOUT: int = 90
    # 同时处理消息的并发上限（AI/识图都会吃这个额度，防止突发消息打爆 API）
    MAX_CONCURRENT_AI: int = 3
    # 单次逻辑 AI 操作的最大重试次数（首次尝试 + 重试；每次尝试都单独过预算闸门）
    AI_MAX_RETRIES: int = 3
    # 自定义 Prompt（全局/群聊）最大长度
    MAX_CUSTOM_PROMPT_LENGTH: int = 2000
    # AI 熔断（防失败风暴打爆 API）：
    # - Provider 级（全局）：计可重试瞬时失败（超时/网络/429/5xx），4xx 不计
    # - 群级：该群逻辑请求连续失败即熔断该群，防止单群故障拖垮其他群
    AI_CIRCUIT_BREAKER_FAILURES: int = 10
    AI_CIRCUIT_BREAKER_PAUSE_SECONDS: int = 60
    GROUP_CIRCUIT_BREAKER_FAILURES: int = 5
    GROUP_CIRCUIT_BREAKER_PAUSE_SECONDS: int = 30
    GROUP_CIRCUIT_BREAKER_MAX_GROUPS: int = 1000   # 群级熔断器容量上限（超出淘汰最旧）
    GROUP_CIRCUIT_BREAKER_TTL_SECONDS: int = 604800  # 群级熔断器空闲 TTL（7 天）
    # 上下文崩溃持久化：周期备份最近 50 条上下文（SQLite），意外去世后重启自动恢复
    CONTEXT_BACKUP_PATH: str = "./data/context_backup.db"
    CONTEXT_BACKUP_INTERVAL: int = 60
    # 每日群聊摘要（移植 DSH compaction：凌晨定点把当天对话压缩成滚动摘要，
    # merge 进 deque 独立 checkpoint + SQLite 持久化 + txt 导出。默认关=零变化）
    DIGEST_ENABLED: bool = False
    DIGEST_DB_PATH: str = "./data/digest.db"  # 摘要持久化库（checkpoint / last_date）
    DIGEST_AT_HOUR: int = 0            # 触发时刻（本地时区），0=00:00
    DIGEST_AT_MINUTE: int = 0
    DIGEST_TIMEZONE: str = "Asia/Shanghai"
    DIGEST_MIN_MESSAGES: int = 10      # 缓冲不足该条数的安静群跳过
    DIGEST_MAX_CHARS: int = 400000     # 单群喂给摘要的字符上限（1M 上下文，全量喂）
    DIGEST_BUFFER_PER_GROUP: int = 12000  # 每群消息缓冲上限（覆盖日均七八千条的活跃群）
    DIGEST_MAX_GROUPS_PER_RUN: int = 20  # 单轮最多处理群数（防爆额度）
    DIGEST_EXPORT_DIR: str = "./data/digests"  # 摘要 txt 导出目录（空=不导出）
    DIGEST_SOURCE: str = "buffer"    # 摘要数据源：buffer=内存缓冲 / archive=隐私存档 txt（ARCHIVE_ENABLED 开启时可用）
    # 群友画像（长期记忆：性格/喜好/个人生活/特点；默认关=零变化）
    PROFILE_ENABLED: bool = False          # 画像总开关（开=每日摘要后提炼并注入对话）
    PROFILE_DB_PATH: str = "./data/profiles.db"  # 画像持久化库（按群×用户隔离）
    PROFILE_MAX_TOKENS: int = 2048         # 画像提取的输出上限（token）
    PROFILE_MAX_MEMBERS: int = 8           # 注入对话的活跃成员画像上限
    PROFILE_SECTION_TTL_DAYS: int = 30     # 单字段多少天没更新就淘汰（0=永久保留）

    # 群管理控制台（v2.10：Web UI「群管理」页 + SDK 群管扩展）
    ADMIN_CONSOLE_ENABLED: bool = True     # 群管理控制台开关（关=面板提示不可用；SDK 直接调用不受限）
    ADMIN_COMMANDS_ENABLED: bool = True    # 群内管理指令开关（/mute /unmute /admin；关=指令不响应）
    ADMIN_ROLE_CACHE_SECONDS: int = 60     # Bot/成员角色查询缓存秒数（0=不缓存，每次都问平台）
    # AI 内置工具层（v2.12.0：模型自主调用；全部默认关，按需开启）
    AI_QZONE_ENABLED: bool = False         # AI 可自主发表/删除 QQ空间说说
    AI_QZONE_MAX_PER_DAY: int = 1          # AI 每天最多发几条说说（0=不限）
    AI_QZONE_AUTO_ENABLED: bool = False    # AI 定时自己发说说（像真人一样偶尔发动态）
    AI_QZONE_AUTO_INTERVAL_HOURS: int = 24 # 自主发动态间隔（小时）
    AI_ADMIN_ENABLED: bool = False         # AI 可自主禁言/解禁（仍要求发起人是群主/管理员）
    AI_STICKER_ENABLED: bool = False        # AI 可自主调用工具搜索/发送表情包（仍受群级冷却约束）
    AI_MEMORY_ENABLED: bool = False        # AI 可主动读取当前用户的群记忆
    AI_SEARCH_ENABLED: bool = False        # AI 搜索工具开关（v2.15.0：web_search/web_fetch）
    AI_GROUP_INFO_ENABLED: bool = False    # AI 查看群成员名单（v2.17.0）
    AI_PROFILES_ENABLED: bool = False      # AI 读群友画像（v2.17.0）
    AI_KNOWLEDGE_ENABLED: bool = False     # AI 检索群知识/梗（v2.17.0）
    AI_POKE_ENABLED: bool = False          # AI 戳一戳（v2.17.0；不戳管理员/自己/Bot）
    AI_TOOL_PROMPT: bool = True            # 给模型注入「工具怎么用」说明（关=只靠工具 schema）
    # 私聊（v2.14.0：按 QQ 号隔离的上下文/记忆/人格/AI；默认关）
    PRIVATE_CHAT_ENABLED: bool = False     # 私聊总开关（关=私聊消息一律不理）
    PRIVATE_CHAT_ALLOWED_QQS: Optional[List[int]] = None   # 允许私聊的 QQ（空=只允许 ADMIN_QQ_IDS）
    PRIVATE_CHAT_ALLOW_STRANGERS: bool = False   # 是否允许临时会话/陌生人私聊
    PRIVATE_CHAT_COOLDOWN_SECONDS: int = 3       # 同一人私聊冷却（秒）
    PRIVATE_CHAT_CONTEXT_SIZE: int = 40          # 私聊注入的历史条数
    PRIVATE_CHAT_MEMORY_ENABLED: bool = True     # 私聊记忆写入/读取（独立隔离）
    QZONE_IMAGE_DIR: str = "./data/qzone_images"          # 配图池目录（AI 从这里挑图）
    QZONE_IMAGE_INDEX_PATH: str = "./data/qzone_image_index.json"  # 识图描述缓存
    QZONE_IMAGE_MAX: int = 50              # 图片池上限（按修改时间取最新的 N 张）
    QZONE_IMAGE_DESCRIBE_LIMIT: int = 12   # 单次列图时最多识图几张（防一次调用打爆视觉额度）
    # QQ空间（v2.10：Web UI「QQ空间」页 + SDK qzone_* 能力，底层 NapCat send/delete_qzone_msg）
    QZONE_ENABLED: bool = True             # QQ空间功能开关（关=面板提示不可用）
    QZONE_DEFAULT_UGC_RIGHT: int = 1       # 默认查看权限（1 所有人 / 4 好友 / 16 部分好友 / 64 仅自己 / 128 部分好友不可见）
    QZONE_HISTORY_PATH: str = "./data/qzone_history.json"  # 本机发布历史（tid/摘要/权限/时间）
    QZONE_MAX_HISTORY: int = 100           # 历史最大条数（超出淘汰最旧）

    # Bot
    BOT_QQ: int = Field(...)  # 环境变量名 = 字段名
    BOT_NICKNAME: str = "花璃"
    GROUP_STYLE_RULES_PATH: str = "./data/style_rules.json"
    GROUP_NICKNAMES_PATH: str = "./data/nicknames.json"   # 群特色昵称存储

    # Connection
    WS_HOST: str = "127.0.0.1"
    WS_PORT: int = 3001
    SEND_VIA_WS: str = "auto"      # 发送通道：auto（WS 优先→HTTP 回退）/ true / false
    HTTP_API_BASE: str = "http://127.0.0.1:3000"
    # 可选：反向 WS 鉴权 token（空=不鉴权，仅建议在 WS_HOST 绑 loopback 时留空；
    # 设置后 NapCat 握手需带 Authorization: Bearer <token> 或 ?access_token=<token>）
    WS_TOKEN: str = ""

    # Behavior
    ONLY_REPLY_WHEN_AT: bool = False
    USER_COOLDOWN: int = 5
    BOT_COOLDOWN: int = 2
    # 接话频率：群消息被 @ 时按此概率决定是否接话；1.0=句句都回
    # 注意：仅在 MENTION_REPLY_GATE_ENABLED=True 时对 @ 生效（官方桥接部署才需要，
    # 因为桥接器对每条官方消息都注入 @；NapCat 等真实 @ 场景保持默认 False，@ 必回）
    REPLY_PROBABILITY: float = 0.35
    MENTION_REPLY_GATE_ENABLED: bool = False
    MAX_REPLY_LENGTH: int = 40
    MAX_CONSECUTIVE_REPLIES: int = 3
    # 分句发送（Fragment Split）：短回复按空格与标点拆成多条独立消息，
    # 对齐群友连发短句的风格。仅以下三条规则，其余切分逻辑已移除：
    # 1) 总长 > SPLIT_REPLY_DISABLE_AT（100）：整条发送，不拆
    # 2) 总长 < SPLIT_REPLY_LOWER（40）：按空格与标点拆分
    # 3) 40~100：整条发送
    SPLIT_REPLY_ENABLED: bool = True
    SPLIT_REPLY_LOWER: int = 40        # 低于此长度才拆分
    SPLIT_REPLY_DISABLE_AT: int = 100  # 高于此长度不拆分（整条发送）
    SPLIT_REPLY_MAX_MESSAGES: int = 3  # 单次最多 3 条；多出的进缓存隔 4~6s 发送
    # AI 输出 token 上限（max_tokens）
    DEEPSEEK_MAX_TOKENS: int = 200
    CONTEXT_SIZE: int = 300
    LOG_LEVEL: str = "INFO"
    # 日志格式：text=开发环境人类可读；json=生产环境 JSON lines（含 trace_id/event 字段）
    LOG_FORMAT: str = "text"

    # Random active chat
    NIGHT_SILENCE_START: int = 0
    NIGHT_SILENCE_END: int = 8
    ACTIVE_CHAT_COOLDOWN: int = 180
    BOT_CONSECUTIVE_REPLY_COOLDOWN: int = 60

    # ===== 主动发言概率（全部可配置，默认值 = 原硬编码值，行为零变化）=====
    # 上下文随机回复概率（ContextManager.should_reply_by_context，1%~5% 那套逻辑）：
    #   base        基础概率（0.03）
    #   user_boost  最近 5 条中用户消息 >= 2 时的增量（+0.01）
    #   single_user 最近消息全部来自同一用户时改用低概率（0.02，防单用户刷屏）
    #   short_msg   最近一条消息 < 2 字符时改用低概率（0.02）
    #   empty_ctx   群尚无上下文时使用（0.02）
    #   bot_mult    最近 3 条中机器人 >= 2 条时乘以的衰减系数（0.3）
    #   min/max     最终概率钳制区间（0.01 ~ 0.05）
    PROACTIVE_MESSAGE_MIN_PROBABILITY: float = 0.01
    PROACTIVE_MESSAGE_MAX_PROBABILITY: float = 0.05
    PROACTIVE_MESSAGE_BASE_PROBABILITY: float = 0.03
    PROACTIVE_MESSAGE_USER_BOOST: float = 0.01
    PROACTIVE_MESSAGE_SINGLE_USER_PROBABILITY: float = 0.02
    PROACTIVE_MESSAGE_SHORT_MESSAGE_PROBABILITY: float = 0.02
    PROACTIVE_MESSAGE_EMPTY_CONTEXT_PROBABILITY: float = 0.02
    PROACTIVE_MESSAGE_BOT_MULTIPLIER: float = 0.3
    # 主动聊天循环（ActiveChatManager / MessageRouter._active_chat_loop）：
    #   probability                       每次 should_active_chat 的触发概率（原硬编码 0.10）
    #   interval_min/max_seconds          轮询间隔（原 hardcode random.randint(5,10)）
    #   consecutive_cooldown_seconds      连续主动发言 >= 2 次后的冷却（原 1800 秒）
    ACTIVE_CHAT_PROBABILITY: float = 0.10
    ACTIVE_CHAT_INTERVAL_MIN_SECONDS: int = 5
    ACTIVE_CHAT_INTERVAL_MAX_SECONDS: int = 10
    ACTIVE_CHAT_CONSECUTIVE_COOLDOWN_SECONDS: int = 1800

    # Repeat
    REPEAT_WINDOW: int = 120
    REPEAT_THRESHOLD: int = 3

    # Toxic warning
    TOXIC_WARNING_COOLDOWN: int = 900

    # Poke
    POKE_REPLY_ENABLED: bool = True
    POKE_REPLIES: List[str] = [
        "戳人家干嘛...", "别戳了...！", "唔...别戳啦", "（缩脑袋）",
        "好痒...别闹", "好啦好啦 让你戳", "唔 真拿你没办法", "（哈气）",
        "干什么...！", "呀...！", "再戳我就不理你了哦", "（躲开）",
        "你手不累嘛", "戳一下就够了哦", "（揉揉被戳的地方）",
        "哼 再戳就生气了", "（缩头）", "你完蛋了 我记仇了",
        "戳回去！", "反弹！", "（反手戳你）", "你的手指不要啦？",
        "再戳就收费了喔", "（假装躲闪）", "（叹气）", "杂鱼 不准戳我",
        "（摊手）", "你是不是无聊了", "找我玩嘛", "（歪头）",
        "嘤？", "（茫然）", "？", "哈！！！",
    ]

    # File paths
    MEMORY_PATH: str = "./data/memory.db"       # 记忆库（SQLite；旧 memory.json 会自动迁移到同目录 .db）
    ARCHIVE_BASE_DIR: str = "./data/archive"
    ARCHIVE_ENABLED: bool = False          # 是否启用消息存档（默认关，隐私优先；开=true 才写入 archive/）
    ARCHIVE_RETENTION_DAYS: int = 0        # 存档保留天数（0=永久；>0 自动清理过期文件）
    ARCHIVE_MAX_SIZE_MB: int = 0           # 每群存档目录总大小上限 MB（0=不限；超出删最旧）
    AUDIT_LOG_PATH: str = "./data/audit.log"
    AUDIT_LOG_MAX_MB: int = 0                # 审计日志轮转上限（MB）；0=不轮转（默认，保持历史行为）
    # 应用设置库（自定义 Prompt / Web UI 可编辑配置），SQLite
    SETTINGS_DB_PATH: str = "./data/settings.db"
    # 表情包（Sticker）：目录由环境变量指定，空=禁用；Vision 索引缓存于 SQLite
    STICKER_DIR: str = ""
    STICKER_DB_PATH: str = "./data/stickers.db"
    STICKER_ENABLED: bool = False
    # 主模型原生识图时，选表情包上下文里内联的图片本体张数（防 token 爆炸）
    STICKER_NATIVE_MAX_IMAGES: int = 4
    # 被 @ 或叫名字回复后，附带一张随机表情包的概率（0~1，默认 0.10）
    STICKER_REPLY_PROBABILITY: float = 0.10
    # 允许模型用文本标记 [STICKER:文件名] 选表情包（与分句开关无关；标记永远剥离，不发给用户）
    STICKER_MARKER_ENABLED: bool = True
    # 表情包扫描时新索引的数量上限（native 识图每张都要花模型调用；0=不限）
    STICKER_INDEX_LIMIT: int = 30
    # 表情包索引并发数（主模型每张约 60-90s；并发 4 路约 1.5h 完成 280 张）
    STICKER_INDEX_WORKERS: int = 4
    STICKER_COOLDOWN: int = 60          # 同一群两次表情包的最小间隔（秒）
    STICKER_MAX_LIST: int = 30          # 提供给模型的可用表情包描述上限（防 token 膨胀）
    # 网页搜索（v2.15.0：免 key 原生引擎；Web UI「网页搜索」页试搜/自检）
    SEARCH_ENGINES: str = "ddg,bing,searxng,ddg-lite"   # 启用引擎与回退顺序（逗号分隔）
    # DeepSeek 原生搜索（Anthropic 兼容 Messages + 服务端 web_search 工具）
    # 引擎名 `deepseek-native`；不填 key 时复用 DEEPSEEK_API_KEY
    SEARCH_DEEPSEEK_BASE_URL: str = "https://api.deepseek.com/anthropic/v1"
    SEARCH_DEEPSEEK_MODEL: str = "deepseek-v4-flash"
    SEARCH_DEEPSEEK_API_KEY: str = ""      # 留空 = 复用 DEEPSEEK_API_KEY
    SEARCH_DEEPSEEK_MAX_USES: int = 3      # 单次请求最多内部搜索轮数（1-10）
    SEARCH_DEEPSEEK_PRIORITY: bool = True  # 有可用凭据时自动把原生搜索排到链首（无凭据则剔除）
    SEARCH_PAID_ENABLED: bool = True       # 付费搜索总开关（关=彻底禁用 deepseek-native，即使显式配置也不用）
    SEARCH_MAX_RESULTS: int = 5          # 默认结果条数（1-10）
    SEARCH_TIMEOUT: int = 10             # 单引擎请求超时（秒；10-30）
    SEARCH_CACHE_TTL: int = 5            # 结果缓存分钟数（0=禁用，最大 5）
    SEARCH_SAFE_SEARCH: str = "off"      # off / moderate / strict（Bing/DDG 生效）
    SEARCH_BLOCKED_DOMAINS: Annotated[List[str], NoDecode] = []  # 域名黑名单（命中域名的结果直接丢弃）
    SEARCH_SEARXNG_INSTANCES: Annotated[List[str], NoDecode] = []  # SearXNG 公共实例（留空=内置 6 个）
    SEARCH_FETCH_MAX_CHARS: int = 2000   # web_fetch 正文截断字数（1000-8000）
    SEARCH_PROOF_REQUIRED: bool = True   # 结果附来源 URL 要求（开=模型必须引用来源）
    # MCP（外部工具）：默认关闭，管理员主动配置后启用；仅 allowlist 内的工具可调用。
    # 插件式多 server：MCP_SERVERS 为 JSON 数组（每个元素含 name/url/allowed_tools/
    # timeout/enabled），为空时回退到下方单 server 字段（向后兼容）。
    MCP_ENABLED: bool = False
    MCP_SERVER_URL: str = ""            # （单 server）MCP server 地址（HTTP/SSE）
    MCP_SERVER_NAME: str = "mcp"        # （单 server）MCP server 名称
    MCP_SERVERS: str = ""               # 多 server JSON：[{"name","url","allowed_tools"?,"timeout"?,"enabled"?}, ...]
    MCP_TIMEOUT: int = 15               # 单次工具调用超时（秒，多 server 未单独指定时用此值）
    MCP_MAX_TOOL_CALLS: int = 5         # 单轮对话工具调用次数上限（所有 server 合计）
    MCP_ALLOWED_TOOLS: str = ""         # 逗号分隔的工具 allowlist（空=放行所有工具；多 server 未单独指定时用此值）
    MCP_ALLOWED_HOSTS: Optional[List[str]] = None  # 显式放行的本地/内网主机白名单（逗号分隔；仅这些地址可绕过回环/私网拒绝）
    MCP_CIRCUIT_FAILURES: int = 5       # MCP 独立熔断：连续失败阈值（每个 server 各自独立）
    MCP_CIRCUIT_PAUSE_SECONDS: int = 60 # MCP 熔断冷却
    # 单 server（legacy）认证：多 server 时把 auth 写进每个 MCP_SERVERS 元素里
    MCP_AUTH_TYPE: str = ""             # none | bearer | api_key | header | basic（空 = 无认证）
    MCP_AUTH_TOKEN: str = ""            # bearer / api_key 的密钥（敏感）
    MCP_AUTH_HEADER: str = ""           # api_key 的 header 名 / header 模式的 name
    MCP_AUTH_USERNAME: str = ""         # basic 用户名
    MCP_AUTH_PASSWORD: str = ""         # basic 密码（敏感）
    # Web UI（管理后台）：默认关闭；必须认证；端口与反向 WS 端口（WS_PORT）错开
    WEB_UI_ENABLED: bool = True       # 默认开启（只监听 127.0.0.1）；对外需显式 WEB_UI_ALLOW_LAN=true
    WEB_UI_HOST: str = "127.0.0.1"
    # 显式开关：true 时强制绑定 0.0.0.0（局域网/公网可访问）。默认 false=仅本机，
    # 请勿把管理后台直接暴露公网；开启后启动日志会输出安全警告。
    WEB_UI_ALLOW_LAN: bool = False
    WEB_UI_PORT: int = 8080
    WEB_UI_USERNAME: str = "admin"
    WEB_UI_PASSWORD: str = ""
    WEB_UI_TOKEN_TTL_SECONDS: int = 3600  # 登录 token 有效期

    # Persona（人格系统）：人格资源存 settings.db（personas / group_persona /
    # persona_global 表），内置预设见 src/services/persona_presets.py
    PERSONA_DEFAULT: str = "flowerie"      # 默认（兜底）人格 id
    MAX_PERSONA_PROMPT_LENGTH: int = 8000  # 单个人格 system_prompt 最大长度（字）
    PERSONA_MAX_COUNT: int = 200           # 自定义人格总数上限（内置不计，防无限增长）
    # 管理员补充发言规则（每行一条；优先级：安全策略 > 人格 > 人格内置规则 > 本条；
    # 不得覆盖安全策略——运行时策略/清洗/记忆校验不会被任何 prompt 文本绕过）
    ADMIN_RESPONSE_RULES: List[str] = [
        "回复尽量在15～20字以内 简洁自然 严禁话唠",
        "用空格代替逗号 不可以使用句号 问号 感叹号等标点符号",
        "绝对不使用任何 emoji 表情",
        "短句为主 极少用感叹号和波浪号表达语气 不可过度使用",
    ]

    # ===== 插件系统（Plugin System v1：受控插件运行时） =====
    # 插件目录：扫描其中的 */manifest.json 自动发现（发现 ≠ 自动执行，默认禁用）
    PLUGIN_DIR: str = "./plugins"
    # 插件保护级别：normal（推荐）/ relaxed / unsafe（仅可信插件，作者概不负责）
    # 任何级别都保留：manifest 校验 / 管理员权限 / 进程隔离 / 日志 / 崩溃保护 /
    # 资源限制 / 权限强制（PermissionManager 不被豁免）
    PLUGIN_PROTECTION: str = "normal"
    PLUGIN_MAX_COUNT: int = 100            # 注册表插件总数上限（防无限增长）
    PLUGIN_URL_MAX_BYTES: int = 5242880    # URL 下载插件包大小上限（5MB）
    PLUGIN_URL_TIMEOUT: int = 15           # URL 下载超时（秒）
    PLUGIN_ZIP_MAX_UNZIPPED_BYTES: int = 52428800  # 解压后总大小上限（50MB，防 Zip Bomb）
    PLUGIN_ZIP_MAX_FILES: int = 200        # 包内文件数上限
    PLUGIN_LEGACY_CALL_TIMEOUT: int = 3    # 旧通道（plugin_call/event/service）单次投递超时（秒，默认=历史硬编码值）
    PLUGIN_LEGACY_CALL_TIMEOUT_MAX: int = 30  # 旧通道超时上限（插件可在 payload 请求，但不超此值）

    # ===== NapCat WebSocket（正向 / 反向 二选一） =====
    # reverse：Flowerie 作为 WS 服务端（NapCat 连接过来，即原有行为）
    # forward：Flowerie 作为客户端连接 NapCat 的正向 WS 服务（NAPCAT_WS_URL）
    NAPCAT_WS_MODE: str = "reverse"
    NAPCAT_WS_URL: str = ""                # forward 模式必填（ws:// 或 wss://）
    NAPCAT_ACCESS_TOKEN: str = ""          # forward 鉴权 token（绝不清写入日志）
    # forward 鉴权通道（两种约定二选一，**绝不同时发送**）：
    # header（默认）：Authorization: Bearer <token>（URL 不带 token，不在代理/访问日志泄漏）
    # query：URL ?access_token=<urlencoded token>（OneBot11/NapCat 约定；日志已脱敏）
    NAPCAT_WS_AUTH_MODE: str = "header"

    # 群聊梗/黑话知识层（Meme Knowledge）：独立 knowledge.db，按群完全隔离
    MEME_LEARNING_ENABLED: bool = False            # 每日梗总结任务总开关（默认关）
    MEME_KNOWLEDGE_DB_PATH: str = "./data/knowledge.db"
    MEME_SUMMARY_INTERVAL_HOURS: int = 24          # 每日总结周期（小时）
    MAX_GROUP_MEMES: int = 500                     # 每群知识条数上限（防无限增长）
    MEME_BUFFER_PER_GROUP: int = 1000              # 每群消息缓冲上限（条）
    MEME_MAX_GROUPS_PER_RUN: int = 20              # 单轮总结最多处理的群数（防 AI 风暴）
    MEME_MIN_MESSAGES_PER_SUMMARY: int = 10        # 群消息少于该数不总结（宁缺毋滥）
    MEME_MAX_SUMMARY_CANDIDATES: int = 20          # 单群单轮最多写入的候选梗数

    # White list
    ALLOWED_GROUP_IDS: Optional[List[int]] = None
    TOXIC_GROUP_IDS: Optional[List[int]] = None
    # 记忆隐私：这些群里完全禁止写入记忆
    MEMORY_DISABLED_GROUPS: Optional[List[int]] = None
    # 管理员 QQ（可执行 /memory_clear /memory_dump）
    ADMIN_QQ_IDS: Optional[List[int]] = None

    # ===== 安全审计加固（P1/P2/P3）=====
    # 资源限制：防止超大文件/超长输入消耗 CPU/RAM/Token
    FILE_PARSE_ENABLED: bool = True
    FILE_PARSE_GROUP_UPLOAD_ENABLED: bool = True
    FILE_PARSE_FORMATS: str = DEFAULT_FILE_PARSE_FORMATS
    FILE_PARSE_TEXT_FALLBACK: bool = True
    MAX_FILE_TEXT_CHARS: int = Field(default=8000, ge=1, le=1000000)        # 文件解析后提取文本的最大字符数
    MAX_FILE_DOWNLOAD_BYTES: int = Field(default=2097152, ge=1, le=104857600)  # 文件下载解码字节兜底上限（2MB，防 NapCat 返回超预期内容）
    MAX_PDF_PAGES: int = Field(default=100, ge=1, le=10000)               # PDF 最多解析页数
    MAX_EXCEL_CELLS: int = Field(default=50000, ge=1, le=10000000)           # Excel 最多解析单元格数
    MAX_CSV_ROWS: int = Field(default=10000, ge=1, le=1000000)              # CSV 最多解析行数
    MAX_AI_INPUT_CHARS: int = 8000         # 单次 AI 输入（上下文+消息）最大字符数
    MAX_IMAGES_PER_MESSAGE: int = 10       # 单条消息最多识图张数（防图片轰炸）
    # 转发解析预算（防套娃转发 DoS）：深度/消息数/节点数/拉取次数四重上限
    MAX_FORWARD_DEPTH: int = 5             # 嵌套转发最大展开深度
    MAX_FORWARD_MESSAGES: int = 100        # 展开后的消息总数上限
    MAX_FORWARD_NODES: int = 500           # 递归遍历节点总数上限
    MAX_FORWARD_FETCHES: int = 20          # 单条消息最多 /get_forward_msg 拉取次数（含缓存去重）
    # 预算默认收紧（安全默认而非 0=不限）：个人 Bot 用量远低于此，公开群也不会被无限刷
    DAILY_AI_CALL_BUDGET: int = 1000       # 全局每日 AI 调用次数上限（0=不限；>0 时超出即闭嘴）
    GROUP_DAILY_AI_CALL_BUDGET: int = 300  # 每群每日 AI 调用次数上限（0=不限；防止一个群刷光全局额度）
    USER_AI_CALL_MIN_INTERVAL: int = 10    # 同一用户两次 AI 回复的最小间隔秒数（0=不限；per-user 限速）
    BUDGET_EXHAUSTED_NOTICE: bool = True   # 额度用尽时在群里说一句提示（每天每群一次）
    MAX_IMAGE_DOWNLOAD_BYTES: int = 10485760  # 单张图片下载大小上限（10MB）
    IMAGE_DOWNLOAD_MAX_REDIRECTS: int = 3  # 图片下载最大重定向次数
    # 可选图片主机白名单（逗号分隔；空=放行所有 http/https，设置后只放行白名单+NapCat 本地 loopback）
    IMAGE_ALLOWED_HOSTS: Optional[List[str]] = None
    # 数据治理
    MEMORY_TTL_DAYS: int = 0               # 用户原话记忆保留天数（0=永久保留）
    MODEL_MEMORY_TTL_DAYS: int = 30        # AI 推断记忆(model)保留天数（低信任，默认 30 天自动过期）

    @field_validator("ALLOWED_GROUP_IDS", "TOXIC_GROUP_IDS", "MEMORY_DISABLED_GROUPS", "ADMIN_QQ_IDS",
                     "PRIVATE_CHAT_ALLOWED_QQS", mode="before")
    @classmethod
    def parse_list(cls, v):
        if isinstance(v, str):
            if v.strip() == "":
                return []
            return [int(x.strip()) for x in v.split(",") if x.strip().isdigit()]
        return v

    @field_validator("IMAGE_ALLOWED_HOSTS", "MCP_ALLOWED_HOSTS", mode="before")
    @classmethod
    def parse_str_list(cls, v):
        if isinstance(v, str):
            if v.strip() == "":
                return []
            return [x.strip().lower() for x in v.split(",") if x.strip()]
        return v

    @field_validator("SEARCH_BLOCKED_DOMAINS", "SEARCH_SEARXNG_INSTANCES", "MESSAGE_ANALYSIS_GROUP_IDS", mode="before")
    @classmethod
    def parse_csv_or_json_list(cls, value, info):
        if not isinstance(value, str):
            return value
        if value.lstrip().startswith("["):
            return json.loads(value)
        items = [item.strip() for item in value.split(",") if item.strip()]
        if info.field_name == "SEARCH_BLOCKED_DOMAINS":
            return [item.lower() for item in items]
        return items

    @field_validator("FILE_PARSE_FORMATS")
    @classmethod
    def validate_file_parse_formats(cls, value: str) -> str:
        return normalize_file_formats(value)

    @field_validator("LOG_FORMAT", mode="before")
    @classmethod
    def parse_log_format(cls, v):
        val = str(v or "text").lower()
        if val not in ("text", "json"):
            raise ValueError(f"LOG_FORMAT 必须是 'text' 或 'json'，当前: {v!r}")
        return val

    @field_validator("ADMIN_RESPONSE_RULES", mode="before")
    @classmethod
    def parse_response_rules(cls, v):
        """管理员补充发言规则：支持 JSON 数组（Web UI 保存格式）或按行/逗号分隔的纯文本。"""
        if isinstance(v, str):
            raw = v.strip()
            if raw.startswith("["):
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    return []
                if isinstance(data, list):
                    return [str(x).strip() for x in data if str(x).strip()]
            return [x.strip() for x in raw.replace("\\n", "\n").split("\n") if x.strip()]
        if isinstance(v, (list, tuple)):
            return [str(x).strip() for x in v if str(x).strip()]
        return []

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8-sig", extra="ignore")

def load_config() -> Settings:
    return Settings()


def _finite_prob(value, name: str) -> float:
    """把配置值规范化为 [0,1] 内的有限小数；非法（NaN/Inf/越界/非数字）抛 ValueError。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 必须是数字（0.0~1.0），当前: {value!r}") from None
    if v != v or v in (float("inf"), float("-inf")):  # NaN / ±Inf
        raise ValueError(f"{name} 不能是 NaN/Infinity，当前: {value!r}")
    if not (0.0 <= v <= 1.0):
        raise ValueError(f"{name} 必须在 0.0~1.0 之间，当前: {value!r}")
    return v


def _validate_active_chat_probs(config: Settings) -> Optional[str]:
    """主动发言概率合法性集中校验（min<=max、非负增量、衰减系数合法、间隔合理）。"""
    keys = ("PROACTIVE_MESSAGE_MIN_PROBABILITY", "PROACTIVE_MESSAGE_MAX_PROBABILITY",
            "PROACTIVE_MESSAGE_BASE_PROBABILITY", "PROACTIVE_MESSAGE_SINGLE_USER_PROBABILITY",
            "PROACTIVE_MESSAGE_SHORT_MESSAGE_PROBABILITY", "PROACTIVE_MESSAGE_EMPTY_CONTEXT_PROBABILITY",
            "PROACTIVE_MESSAGE_BOT_MULTIPLIER", "ACTIVE_CHAT_PROBABILITY")
    values = {}
    for k in keys:
        try:
            values[k] = _finite_prob(getattr(config, k, 0.1), k)
        except ValueError as e:
            return str(e)
    try:
        values["PROACTIVE_MESSAGE_USER_BOOST"] = _finite_prob(
            getattr(config, "PROACTIVE_MESSAGE_USER_BOOST", 0.01), "PROACTIVE_MESSAGE_USER_BOOST")
    except ValueError as e:
        return str(e)
    if values["PROACTIVE_MESSAGE_MIN_PROBABILITY"] > values["PROACTIVE_MESSAGE_MAX_PROBABILITY"]:
        return (
            f"主动发言概率区间非法: MIN({values['PROACTIVE_MESSAGE_MIN_PROBABILITY']}) > "
            f"MAX({values['PROACTIVE_MESSAGE_MAX_PROBABILITY']})（要求 min <= max）")
    try:
        imin = int(getattr(config, "ACTIVE_CHAT_INTERVAL_MIN_SECONDS", 5))
        imax = int(getattr(config, "ACTIVE_CHAT_INTERVAL_MAX_SECONDS", 10))
    except (TypeError, ValueError):
        return "ACTIVE_CHAT_INTERVAL_MIN/MAX_SECONDS 必须是整数"
    if not (1 <= imin <= imax <= 3600):
        return f"主动聊天轮询间隔非法: {imin}~{imax}（要求 1 <= min <= max <= 3600 秒）"
    cd = int(getattr(config, "ACTIVE_CHAT_CONSECUTIVE_COOLDOWN_SECONDS", 1800))
    if not (0 <= cd <= 86400):
        return f"ACTIVE_CHAT_CONSECUTIVE_COOLDOWN_SECONDS 必须在 0~86400 之间（当前: {cd}）"
    return None


def build_legacy_mcp_auth(get) -> Optional[dict]:
    """把单 server 的 MCP_AUTH_* 组装成 auth 配置；未配置/type=none 时返回 None（无认证）。

    get 是一个取值函数（如 settings 的 getattr 包装或 dict.get），便于测试直接喂字典。
    只做组装，合法性由 build_auth 在 parse_mcp_servers 里 fail-fast 校验。
    """
    auth_type = str(get("MCP_AUTH_TYPE", "") or "").strip().lower()
    if not auth_type or auth_type == "none":
        return None
    spec = {"type": auth_type}
    for key, field in (("MCP_AUTH_TOKEN", "token"), ("MCP_AUTH_HEADER", "header"),
                       ("MCP_AUTH_USERNAME", "username"), ("MCP_AUTH_PASSWORD", "password")):
        value = get(key, "")
        if value not in (None, ""):
            spec[field] = str(value)
    return spec


def _checked_auth_spec(spec, where: str):
    """校验并返回 auth 配置（None = 无认证）；非法即抛 ValueError（禁止静默降级）。"""
    if spec is None:
        return None
    try:
        build_auth(spec)
    except Exception as e:  # noqa: BLE001 - 统一转成配置错误（错误信息不含 secret）
        raise ValueError("%s 的 auth 配置非法: %s" % (where, e)) from None
    return spec


def parse_mcp_servers(raw: str, default_timeout: int = 15, default_tools: str = "",
                      default_name: str = "mcp", legacy_url: str = "",
                      legacy_tools: str = "", legacy_auth: Optional[dict] = None) -> List[dict]:
    """解析 MCP_SERVERS（插件式多 server，JSON 数组）；为空时回退 legacy 单 server。

    每个元素：{"name": 必填且唯一, "url": 必填, "allowed_tools"?: 逗号分隔,
              "timeout"?: 秒, "enabled"?: bool, "auth"?: 认证配置}。
    allowed_tools/timeout 缺省用全局值；auth 缺失或 null = 无认证（旧配置零迁移）。
    auth 非法（未知 type、缺 token/username 等）一律抛 ValueError（禁止静默降级）。
    返回 server dict 列表（含 enabled 标记；禁用项由调用方跳过）。
    """
    servers: List[dict] = []
    raw = (raw or "").strip()
    if raw:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            raise ValueError("MCP_SERVERS 必须是合法 JSON 数组") from None
        if not isinstance(data, list):
            raise ValueError("MCP_SERVERS 必须是 JSON 数组")
        for item in data:
            if not isinstance(item, dict):
                raise ValueError(f"MCP_SERVERS 元素必须是对象: {item!r}")
            name = str(item.get("name") or "").strip()
            url = str(item.get("url") or "").strip()
            if not name or not url:
                raise ValueError(f"MCP_SERVERS 元素缺少 name/url: {item!r}")
            if not re.fullmatch(r"[A-Za-z0-9_.\-]+", name):
                raise ValueError(f"MCP_SERVERS 元素 name 非法: {name!r}")
            timeout_raw = item.get("timeout", default_timeout)
            try:
                timeout = int(timeout_raw) if timeout_raw is not None else int(default_timeout)
            except (TypeError, ValueError):
                raise ValueError(f"MCP_SERVERS 元素 timeout 非法: {item!r}") from None
            tools = item.get("allowed_tools")
            if tools is None:
                # 兼容历史字段名：MCP_SERVERS 元素曾用 "tools" 表示同一个白名单
                # （McpToolManager 认 allowed_tools，而 Core API 的 mcp_* 动作历史上认 tools）
                tools = item.get("tools")
            servers.append({
                "name": name,
                "url": url,
                "allowed_tools": str(tools).strip() if tools is not None else str(default_tools).strip(),
                "timeout": timeout,
                "enabled": bool(item.get("enabled", True)),
                "auth": _checked_auth_spec(item.get("auth"), "MCP_SERVERS 元素 %r" % name),
            })
        if servers:
            return servers
    # legacy 单 server（MCP_SERVERS 为空时）
    url = (legacy_url or "").strip()
    if url:
        servers.append({
            "name": default_name or "mcp",
            "url": url,
            "allowed_tools": (legacy_tools or "").strip(),
            "timeout": int(default_timeout),
            "enabled": True,
            "auth": _checked_auth_spec(legacy_auth, "legacy 单 server"),
        })
    return servers

def is_loopback_url(url: str) -> bool:
    """URL 是否指向本机回环（127.0.0.0/8、localhost、::1）。

    用途：本机自建模型服务（Ollama / llama.cpp / vLLM / LM Studio 等）通常不校验
    密钥，回环端点免除 API key 强制校验，避免「本地跑模型还要填个假 key」。
    其它私网地址（192.168.x.x 等）不算回环：局域网服务仍可能校验密码。
    """
    raw = str(url or "").strip()
    if not raw:
        return False
    try:
        host = urlsplit(raw if "//" in raw else "//" + raw).hostname or ""
    except ValueError:
        return False
    host = host.strip("[]").lower()
    if host in ("localhost", "::1", "0:0:0:0:0:0:0:1"):
        return True
    parts = host.split(".")
    if len(parts) == 4 and all(p.isdigit() for p in parts):
        return parts[0] == "127"
    return False


def validate_config(config: Settings) -> None:
    """启动阶段配置校验：必填项缺失/取值非法时直接抛错（进程不启动）。

    - API Key 只检查"已配置"，不打印任何值（敏感保护）
    - 取值范围问题在此集中报错，避免运行期才炸
    """
    _key = str(getattr(config, "DEEPSEEK_API_KEY", "") or "").strip()
    _key_missing = (not _key) or _key.startswith("sk-your")
    if _key_missing:
        # 本机回环模型（自建 Ollama/vLLM 等）通常不校验密钥：URL 指向 loopback 时免填。
        # 开关可关（严格模式），默认开——只放宽校验，不改变任何既有部署的行为。
        _loopback_ok = (bool(getattr(config, "AI_ALLOW_LOOPBACK_NO_KEY", True))
                        and is_loopback_url(getattr(config, "DEEPSEEK_API_URL", "")))
        if not _loopback_ok:
            raise ValueError(
                "DEEPSEEK_API_KEY 未配置或仍为占位值（已生成 .env 模板的，请填入真实 Key 后重启；"
                "接本机回环模型时把 DEEPSEEK_API_URL 指向 127.0.0.1/localhost 即可免填）")
    if getattr(config, "BOT_QQ", 0) <= 0:
        raise ValueError(f"BOT_QQ 必须为正整数，当前: {getattr(config, 'BOT_QQ', 0)}")
    if not (0 < getattr(config, "WS_PORT", 0) < 65536):
        raise ValueError(f"WS_PORT 必须在 1~65535 之间，当前: {getattr(config, 'WS_PORT', 0)}")
    if getattr(config, "MAX_CONCURRENT_AI", 1) < 1:
        raise ValueError(f"MAX_CONCURRENT_AI 必须 >= 1，当前: {getattr(config, 'MAX_CONCURRENT_AI', 1)}")
    if getattr(config, "MESSAGE_ANALYSIS_GROUP_IDS", None):
        validate_analysis_config(config)
    if getattr(config, "AI_MAX_RETRIES", 0) < 0:
        raise ValueError(f"AI_MAX_RETRIES 必须 >= 0，当前: {getattr(config, 'AI_MAX_RETRIES', 0)}")
    if getattr(config, "USER_COOLDOWN", 0) < 0 or getattr(config, "BOT_COOLDOWN", 0) < 0:
        raise ValueError("USER_COOLDOWN / BOT_COOLDOWN 不能为负")
    if (getattr(config, "NIGHT_SILENCE_START", 0) < 0 or getattr(config, "NIGHT_SILENCE_END", 24) > 24
            or getattr(config, "NIGHT_SILENCE_START", 0) >= getattr(config, "NIGHT_SILENCE_END", 24)):
        raise ValueError(
            f"夜间静默时段非法: {getattr(config, 'NIGHT_SILENCE_START', 0)}~{getattr(config, 'NIGHT_SILENCE_END', 24)}"
            "（要求 0<=start<end<=24）")
    if getattr(config, "WEB_UI_ENABLED", False):
        if not (0 < getattr(config, "WEB_UI_PORT", 0) < 65536):
            raise ValueError(f"WEB_UI_PORT 必须在 1~65535 之间，当前: {getattr(config, 'WEB_UI_PORT', 0)}")
        # ⚠️ Web UI 的本地回环端口不能与 NapCat 反向 WS 端口一致（端口冲突）
        if getattr(config, "WEB_UI_PORT", 0) == getattr(config, "WS_PORT", 0):
            raise ValueError(
                f"WEB_UI_PORT ({getattr(config, 'WEB_UI_PORT', 0)}) 与反向 WS 端口 WS_PORT 冲突："
                "Web UI 的本地回环端口不能与 NapCat 反向 WS 端口一致，请修改 WEB_UI_PORT")
        # Bootstrap Lock：WEB_UI_PASSWORD 允许为空（= UNINITIALIZED），此时公开注册页
        # 是唯一入口，用于创建第一个管理员（无凭据时 _verify_admin 拒绝一切登录）。
    # MCP：MCP_ENABLED=true 时必须完整配置，fail-fast，绝不静默降级。
    # 支持插件式多 server（MCP_SERVERS JSON）与 legacy 单 server（MCP_SERVER_URL）。
    if getattr(config, "MCP_ENABLED", False):
        mcp_raw = (getattr(config, "MCP_SERVERS", "") or "").strip()
        allowed_hosts = list(getattr(config, "MCP_ALLOWED_HOSTS", None) or [])
        if mcp_raw:
            # ---- 多 server（MCP_SERVERS JSON）----
            try:
                servers = parse_mcp_servers(
                    mcp_raw,
                    default_timeout=int(getattr(config, "MCP_TIMEOUT", 15)),
                    default_tools=(getattr(config, "MCP_ALLOWED_TOOLS", "") or ""),
                    default_name=(getattr(config, "MCP_SERVER_NAME", "mcp") or "mcp"),
                    legacy_auth=build_legacy_mcp_auth(
                        lambda k, d="": getattr(config, k, d)),
                )
            except ValueError as e:
                raise ValueError(str(e)) from None
            enabled = [s for s in servers if s.get("enabled", True)]
            if not enabled:
                raise ValueError("MCP_ENABLED=true 时 MCP_SERVERS 必须至少包含一个 enabled 的 server")
            seen_names = set()
            for s in enabled:
                name = s["name"]
                if name in seen_names:
                    raise ValueError(f"MCP_SERVERS 中 server name 重复: {name!r}")
                seen_names.add(name)
                ok, reason = validate_mcp_server_url(s["url"], allowed_hosts)
                if not ok:
                    raise ValueError(f"MCP_SERVERS 中 server {name!r} 的 URL 不合法: {reason}")
                if s["timeout"] < 1:
                    raise ValueError(f"MCP_SERVERS 中 server {name!r} 的 timeout 必须 >= 1（秒）")
                for token in (t.strip() for t in s["allowed_tools"].split(",") if t.strip()):
                    if not re.fullmatch(r"[A-Za-z0-9_.\-]+", token):
                        raise ValueError(f"MCP_SERVERS 中 server {name!r} 的 allowed_tools 含非法工具名: {token!r}")
        else:
            # ---- legacy 单 server（保持原有报错文案）----
            mcp_url = (getattr(config, "MCP_SERVER_URL", "") or "").strip()
            if not mcp_url:
                raise ValueError("MCP_ENABLED=true 时必须配置 MCP_SERVER_URL（不允许静默降级为纯聊天）")
            # legacy 单 server 同样执行 SSRF/参数校验（与多 server 一致——历史缺口修复）
            ok, reason = validate_mcp_server_url(mcp_url, allowed_hosts)
            if not ok:
                raise ValueError(f"MCP_SERVER_URL 不合法: {reason}")
            if int(getattr(config, "MCP_TIMEOUT", 15) or 0) < 1:
                raise ValueError("MCP_TIMEOUT 必须 >= 1（秒）")
            if int(getattr(config, "MCP_MAX_TOOL_CALLS", 5) or 0) < 1:
                raise ValueError("MCP_MAX_TOOL_CALLS 必须 >= 1")
            for token in (t.strip() for t in (getattr(config, "MCP_ALLOWED_TOOLS", "") or "").split(",") if t.strip()):
                if not re.fullmatch(r"[A-Za-z0-9_.\-]+", token):
                    raise ValueError(f"MCP_ALLOWED_TOOLS 含非法工具名: {token!r}")
    # LivingMemory（高级记忆）：主开关开启时，启用的子链路必须有完整配置（fail-fast）
    if str(getattr(config, "STORAGE_BACKEND", "sqlite") or "sqlite").lower() == "postgres":
        if not getattr(config, "DATABASE_URL", ""):
            raise ValueError("STORAGE_BACKEND=postgres 时必须配置 DATABASE_URL")
    if str(getattr(config, "STORAGE_BACKEND", "sqlite") or "sqlite").lower() not in ("sqlite", "postgres"):
        raise ValueError("STORAGE_BACKEND 仅支持 sqlite/postgres")
    if getattr(config, "BLOSSOM_MEMORY_ENABLED", False):
        if getattr(config, "BLOSSOM_MEMORY_EMBEDDING_ENABLED", False):
            if not (getattr(config, "BLOSSOM_MEMORY_EMBEDDING_MODEL", "") and
                    getattr(config, "BLOSSOM_MEMORY_EMBEDDING_API_URL", "")):
                raise ValueError("BLOSSOM_MEMORY_ENABLED=true 且向量模型开启时，必须配置 "
                                 "BLOSSOM_MEMORY_EMBEDDING_MODEL 与 BLOSSOM_MEMORY_EMBEDDING_API_URL")
        if getattr(config, "BLOSSOM_MEMORY_RERANKER_ENABLED", False):
            if not (getattr(config, "BLOSSOM_MEMORY_RERANKER_MODEL", "") and
                    getattr(config, "BLOSSOM_MEMORY_RERANKER_API_URL", "")):
                raise ValueError("BLOSSOM_MEMORY_ENABLED=true 且重排序开启时，必须配置 "
                                 "BLOSSOM_MEMORY_RERANKER_MODEL 与 BLOSSOM_MEMORY_RERANKER_API_URL")
            if int(getattr(config, "MCP_TIMEOUT", 15)) < 1:
                raise ValueError(f"MCP_TIMEOUT 必须 >= 1（秒），当前: {getattr(config, 'MCP_TIMEOUT', 15)}")
            allowed = (getattr(config, "MCP_ALLOWED_TOOLS", "") or "").strip()
            for token in (t.strip() for t in allowed.split(",") if t.strip()):
                if not re.fullmatch(r"[A-Za-z0-9_.\-]+", token):
                    raise ValueError(f"MCP_ALLOWED_TOOLS 含非法工具名: {token!r}")
            if int(getattr(config, "MCP_MAX_TOOL_CALLS", 5)) < 0:
                raise ValueError(f"MCP_MAX_TOOL_CALLS 必须 >= 0，当前: {getattr(config, 'MCP_MAX_TOOL_CALLS', 5)}")
    # Persona / 群聊知识（Meme）配置合法性
    if int(getattr(config, "MEME_SUMMARY_INTERVAL_HOURS", 24)) < 1:
        raise ValueError("MEME_SUMMARY_INTERVAL_HOURS 必须 >= 1（小时）")
    if int(getattr(config, "MAX_GROUP_MEMES", 500)) < 10:
        raise ValueError("MAX_GROUP_MEMES 必须 >= 10")
    if int(getattr(config, "MEME_BUFFER_PER_GROUP", 1000)) < 50:
        raise ValueError("MEME_BUFFER_PER_GROUP 必须 >= 50")
    if int(getattr(config, "MEME_MAX_GROUPS_PER_RUN", 20)) < 1:
        raise ValueError("MEME_MAX_GROUPS_PER_RUN 必须 >= 1")
    if int(getattr(config, "MEME_MIN_MESSAGES_PER_SUMMARY", 10)) < 1:
        raise ValueError("MEME_MIN_MESSAGES_PER_SUMMARY 必须 >= 1")
    if int(getattr(config, "MAX_PERSONA_PROMPT_LENGTH", 8000)) < 500:
        raise ValueError("MAX_PERSONA_PROMPT_LENGTH 必须 >= 500")
    if int(getattr(config, "PERSONA_MAX_COUNT", 200)) < 1:
        raise ValueError("PERSONA_MAX_COUNT 必须 >= 1")
    # ===== 主动发言概率（PROACTIVE_MESSAGE_* / ACTIVE_CHAT_*）=====
    _err = _validate_active_chat_probs(config)
    if _err:
        raise ValueError(_err)
    # ===== 插件系统 =====
    protection = str(getattr(config, "PLUGIN_PROTECTION", "normal") or "normal").lower()
    if protection not in ("normal", "relaxed", "unsafe"):
        raise ValueError(f"PLUGIN_PROTECTION 必须是 normal/relaxed/unsafe，当前: {protection!r}")
    if int(getattr(config, "PLUGIN_MAX_COUNT", 100)) < 1:
        raise ValueError("PLUGIN_MAX_COUNT 必须 >= 1")
    if int(getattr(config, "PLUGIN_URL_MAX_BYTES", 5242880)) < 1024:
        raise ValueError("PLUGIN_URL_MAX_BYTES 必须 >= 1024")
    if int(getattr(config, "PLUGIN_ZIP_MAX_FILES", 200)) < 1:
        raise ValueError("PLUGIN_ZIP_MAX_FILES 必须 >= 1")
    # ===== NapCat WebSocket 模式 =====
    ws_mode = str(getattr(config, "NAPCAT_WS_MODE", "reverse") or "reverse").lower()
    if ws_mode not in ("reverse", "forward"):
        raise ValueError(f"NAPCAT_WS_MODE 必须是 reverse/forward，当前: {ws_mode!r}")
    auth_mode = str(getattr(config, "NAPCAT_WS_AUTH_MODE", "header") or "header").lower()
    if auth_mode not in ("header", "query"):
        raise ValueError(f"NAPCAT_WS_AUTH_MODE 必须是 header/query，当前: {auth_mode!r}")
    if ws_mode == "forward":
        ws_url = (getattr(config, "NAPCAT_WS_URL", "") or "").strip()
        if not ws_url:
            raise ValueError("NAPCAT_WS_MODE=forward 时必须配置 NAPCAT_WS_URL")
        from urllib.parse import urlsplit as _urlsplit
        parts = _urlsplit(ws_url)
        if parts.scheme not in ("ws", "wss") or not parts.hostname:
            raise ValueError("NAPCAT_WS_URL 必须是 ws:// 或 wss:// 地址")
