# Flowerie 3.0.0 配置库键索引

> 生成方式：`python tools/gen_config_reference.py` 从 `src/config_store/schema.py` 的
> `BUILTIN_KEYS` / `ENV_MANAGED_KEYS` 全量程序化生成（含中文 description）；schema 加键或改描述后重跑即更新，
> 请勿手改本文件；`--check` 模式用于 CI 漂移守卫。
> **默认值与 `src/config.py` 逐字一致（有自动断言守护：
> `tests/test_migration_from_2x.py::test_builtin_registry_covers_all_global_settings_fields`）**；
> 作用域 / 类型 / 生效模式 / 校验均取自注册表元数据，未做人工改写。

## 读表说明

- **作用域**：注册键均为 `global`。软件 / 账号 / 连接类配置（`BOT_QQ`、`QQ_PROTOCOL`、`CLIENT_PROFILE`、
  `NAPCAT_*`、`MILKY_*` 等）不进全局注册表，由身份记录与连接参数承载（design.md §2 键归属裁决）；
  取值优先级为「会话覆盖 > 账号覆盖 > 软件默认 > 全局默认 > 内置默认」，仅对可继承键生效。
- **生效模式**：`immediate`（改完立即生效）/ `reconnect`（需重连本账号）/ `restart`（需重启宿主）。
- **校验**：`int/float` 的范围为取值范围；`list_int` 的范围为列表长度；`enum` 为允许值；`str` 可带正则。
- **默认（空）**：注册表默认值为 `None`（`list_int` 键留空 = 不限制 / 使用处另行解析）。
- **导出脱敏**：说明中标注「导出脱敏」的密钥类键，导出 / 日志 / 插件上下文只出引用与状态，绝不出明文。

## 全局键（builtin，面板可读写，237 项）

### 模型 / AI（17 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| AI_ENABLED | global（可继承） | bool | true | immediate（立即生效） | AI 回复总开关（关=不请求 Provider，普通功能不受影响） |
| AI_MAX_RETRIES | global（可继承） | int（取值 0~20） | 3 | immediate（立即生效） | 单次逻辑 AI 操作的最大重试次数 |
| MAX_CONCURRENT_AI | global（可继承） | int（取值 1~100） | 3 | restart（需重启宿主） | 同时处理消息的并发上限（需重启） |
| CONTEXT_SIZE | global（可继承） | int（取值 1~2000） | 300 | immediate（立即生效） | 带上多少条历史对话 |
| DEEPSEEK_MODEL | global（可继承） | str | deepseek-flash | immediate（立即生效） | 群聊对话模型名（以服务端 /v1/models 列为准） |
| DEEPSEEK_API_URL | global（可继承） | str（正则 ^https?://.+） | https://api.deepseek.com/chat/completions | restart（需重启宿主） | 对话模型 API 地址（本机模型填 http://127.0.0.1:<端口>/v1/chat/completions） |
| DEEPSEEK_MAX_TOKENS | global（可继承） | int（取值 1~65536） | 200 | immediate（立即生效） | AI 输出 token 上限（max_tokens） |
| DEEPSEEK_API_KEY | global（可继承） | str | （空） | immediate（立即生效） | 对话模型 API 密钥（导出时脱敏） |
| AI_ALLOW_LOOPBACK_NO_KEY | global（可继承） | bool | true | immediate（立即生效） | 本机回环模型免密钥：地址为 127.0.0.1/localhost/::1 时允许 API 密钥留空 |
| REPLY_PROBABILITY | global（可继承） | float（取值 0.0~1.0） | 0.35 | immediate（立即生效） | 接话频率：被 @ 时按此概率回复（1.0=句句都回） |
| MENTION_REPLY_GATE_ENABLED | global（可继承） | bool | false | immediate（立即生效） | @ 门控（仅官方桥接部署开；NapCat 保持关=@ 必回） |
| TOXIC_MODEL | global（可继承） | str | deepseek-flash | immediate（立即生效） | 引战检测模型（留空回退 DeepSeek） |
| VISION_ENABLED | global（可继承） | bool | true | immediate（立即生效） | 图片识图总开关（关闭后不描述群图/转发图） |
| VISION_TIMEOUT | global（可继承） | int（取值 1~600） | 30 | immediate（立即生效） | 识图超时（秒） |
| VISION_ROUTE_MODE | global（可继承） | enum（auto/external/native） | auto | immediate（立即生效） | 谁来识图：auto=能用主模型就用/external=始终用外部识图服务/native=只用主模型 |
| MEMORY_ENABLED | global（可继承） | bool | true | immediate（立即生效） | 长期记忆总开关（关=不读/写；短期 Context 不受影响） |
| PERSONA_DEFAULT | global（可继承） | str | flowerie | immediate（立即生效） | 默认人格 |

### 网页搜索（4 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| AI_SEARCH_ENABLED | global（可继承） | bool | false | immediate（立即生效） | AI 搜索工具开关（web_search/web_fetch） |
| SEARCH_ENGINES | global（可继承） | str | ddg,bing,searxng,ddg-lite | immediate（立即生效） | 启用引擎与回退顺序（逗号分隔） |
| SEARCH_MAX_RESULTS | global（可继承） | int（取值 1~10） | 5 | immediate（立即生效） | 默认结果条数 |
| SEARCH_TIMEOUT | global（可继承） | int（取值 10~30） | 10 | immediate（立即生效） | 单引擎请求超时（秒） |

### 行为与回复（16 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| ONLY_REPLY_WHEN_AT | global（可继承） | bool | false | immediate（立即生效） | 仅回复 @ 消息（哑巴模式） |
| USER_COOLDOWN | global（可继承） | int（取值 0~86400） | 5 | immediate（立即生效） | 用户冷却（秒） |
| BOT_COOLDOWN | global（可继承） | int（取值 0~86400） | 2 | immediate（立即生效） | 机器人冷却（秒） |
| MAX_REPLY_LENGTH | global（可继承） | int（取值 1~1000） | 40 | immediate（立即生效） | 最大回复长度 |
| MAX_CONSECUTIVE_REPLIES | global（可继承） | int（取值 0~100） | 3 | immediate（立即生效） | 连续回复上限 |
| SPLIT_REPLY_ENABLED | global（可继承） | bool | true | immediate（立即生效） | 分句发送：短回复按空格与标点拆成多条独立消息 |
| SPLIT_REPLY_LOWER | global（可继承） | int（取值 1~200） | 40 | immediate（立即生效） | 低于此长度才拆分 |
| SPLIT_REPLY_DISABLE_AT | global（可继承） | int（取值 1~2000） | 100 | immediate（立即生效） | 高于此长度不拆分，整条发送 |
| SPLIT_REPLY_MAX_MESSAGES | global（可继承） | int（取值 1~20） | 3 | immediate（立即生效） | 单次分句回复最多条数 |
| NIGHT_SILENCE_START | global（可继承） | int（取值 0~23） | 0 | immediate（立即生效） | 夜间静默开始（小时 0-23） |
| NIGHT_SILENCE_END | global（可继承） | int（取值 1~24） | 8 | immediate（立即生效） | 夜间静默结束（小时 1-24） |
| ACTIVE_CHAT_PROBABILITY | global（可继承） | float（取值 0.0~1.0） | 0.1 | immediate（立即生效） | 主动聊天循环触发概率 |
| PROACTIVE_CHAT_ENABLED | global（可继承） | bool | true | immediate（立即生效） | 主动聊天总开关 |
| REPEAT_ENABLED | global（可继承） | bool | true | immediate（立即生效） | 复读检测开关 |
| ANTI_SPAM_ENABLED | global（可继承） | bool | true | immediate（立即生效） | 防刷/冷却逻辑开关 |
| POKE_REPLY_ENABLED | global（可继承） | bool | true | immediate（立即生效） | 戳戳回复开关 |

### 稳定性与预算（6 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| EVENT_PROCESS_TIMEOUT | global（可继承） | int（取值 1~3600） | 90 | immediate（立即生效） | 单条消息处理超时（秒）：超过视为卡死跳过 |
| AI_CIRCUIT_BREAKER_FAILURES | global（可继承） | int（取值 1~1000） | 10 | immediate（立即生效） | 连续失败多少次就先暂停这个模型（每个模型单独算） |
| AI_CIRCUIT_BREAKER_PAUSE_SECONDS | global（可继承） | int（取值 1~86400） | 60 | immediate（立即生效） | AI 熔断冷却（秒） |
| DAILY_AI_CALL_BUDGET | global（可继承） | int（取值 0~1000000000） | 1000 | immediate（立即生效） | 全局每日 AI 调用上限（0=不限；>0 时超出即闭嘴） |
| GROUP_DAILY_AI_CALL_BUDGET | global（可继承） | int（取值 0~1000000000） | 300 | immediate（立即生效） | 每群每日 AI 调用上限（0=不限） |
| BUDGET_EXHAUSTED_NOTICE | global（可继承） | bool | true | immediate（立即生效） | 额度用尽时在群里说一句提示（每天每群一次） |

### Web UI（4 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| WEB_UI_ENABLED | global（可继承） | bool | true | restart（需重启宿主） | Web UI 开关（需重启） |
| WEB_UI_PORT | global（可继承） | int（取值 1~65535） | 8080 | restart（需重启宿主） | Web UI 端口（需重启） |
| WEB_UI_ALLOW_LAN | global（可继承） | bool | false | restart（需重启宿主） | 绑定 0.0.0.0 局域网可访问（需重启；请勿直接暴露公网） |
| WEB_UI_TOKEN_TTL_SECONDS | global（可继承） | int（取值 60~604800） | 3600 | immediate（立即生效） | 登录 token 有效期（秒） |

### 枚举类全局键（2 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| STORAGE_BACKEND | global（可继承） | enum（sqlite/postgres） | sqlite | restart（需重启宿主） | 存储后端（sqlite=默认；postgres=可选） |
| PLUGIN_PROTECTION | global（可继承） | enum（normal/relaxed/unsafe） | normal | immediate（立即生效） | 插件保护级别（normal/relaxed/unsafe；unsafe 风险自负） |

### 模型补充：引战检测 / 群消息分析（15 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| TOXIC_API_KEY | global（可继承） | str | （空） | immediate（立即生效） | 引战检测 API 密钥（留空回退 DeepSeek；导出脱敏） |
| TOXIC_API_URL | global（可继承） | str | （空） | immediate（立即生效） | 引战检测 API 地址（留空回退 DeepSeek） |
| MESSAGE_ANALYSIS_GROUP_IDS | global（可继承） | list_int | [] | immediate（立即生效） | 启用独立群消息分析的群号列表 |
| MESSAGE_ANALYSIS_API_URL | global（可继承） | str | （空） | immediate（立即生效） | 群消息分析模型 API 地址 |
| MESSAGE_ANALYSIS_API_KEY | global（可继承） | str | （空） | immediate（立即生效） | 群消息分析模型 API 密钥（导出脱敏） |
| MESSAGE_ANALYSIS_MODEL | global（可继承） | str | （空） | immediate（立即生效） | 群消息分析模型名 |
| MESSAGE_ANALYSIS_PREFERENCE_API_URL | global（可继承） | str | （空） | immediate（立即生效） | 群消息偏好提炼模型 API 地址 |
| MESSAGE_ANALYSIS_PREFERENCE_API_KEY | global（可继承） | str | （空） | immediate（立即生效） | 群消息偏好提炼模型 API 密钥（导出脱敏） |
| MESSAGE_ANALYSIS_PREFERENCE_MODEL | global（可继承） | str | （空） | immediate（立即生效） | 群消息偏好提炼模型名 |
| MESSAGE_ANALYSIS_TOXIC_API_URL | global（可继承） | str | （空） | immediate（立即生效） | 分析专用引战检测 API 地址 |
| MESSAGE_ANALYSIS_TOXIC_API_KEY | global（可继承） | str | （空） | immediate（立即生效） | 分析专用引战检测 API 密钥（导出脱敏） |
| MESSAGE_ANALYSIS_TOXIC_MODEL | global（可继承） | str | （空） | immediate（立即生效） | 分析专用引战检测模型名 |
| MESSAGE_ANALYSIS_TIMEOUT | global（可继承） | int（取值 1~30） | 3 | immediate（立即生效） | 单条群消息分析超时（秒） |
| MESSAGE_ANALYSIS_DAILY_LIMIT | global（可继承） | int（最小 1） | 1000 | immediate（立即生效） | 全局每日群消息分析调用上限 |
| MESSAGE_ANALYSIS_GROUP_DAILY_LIMIT | global（可继承） | int（最小 1） | 300 | immediate（立即生效） | 每群每日群消息分析调用上限 |

### 模型补充：视觉识图（8 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| VISION_API_KEY | global（可继承） | str | （空） | immediate（立即生效） | 识图 API 密钥（留空回退 DeepSeek；导出脱敏） |
| VISION_API_URL | global（可继承） | str | （空） | immediate（立即生效） | 识图 API 地址（留空回退 DeepSeek） |
| VISION_MODEL | global（可继承） | str | deepseek-flash | immediate（立即生效） | 识图模型名（留空回退 DeepSeek） |
| NATIVE_VISION_MODELS | global（可继承） | str | Agents-A1,Sage-A1.5 | immediate（立即生效） | 主模型原生识图白名单（逗号分隔） |
| VISION_REPLY_ON_IMAGE | global（可继承） | bool | false | immediate（立即生效） | 纯图片消息是否触发 AI 回复（关=只识图不回） |
| VISION_CHAT_MAX_TOKENS | global（可继承） | int（取值 1~65536） | 8000 | immediate（立即生效） | 识图对话 token 上限 |
| VISION_FORWARD_IMAGES | global（可继承） | bool | false | immediate（立即生效） | 识别合并转发（聊天记录）里的图片 |
| MAX_CUSTOM_PROMPT_LENGTH | global（可继承） | int（取值 1~100000） | 2000 | immediate（立即生效） | 自定义 Prompt（全局/群聊）最大长度 |

### 模型补充：AI 内置工具层（12 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| AI_TOOL_PROMPT | global（可继承） | bool | true | immediate（立即生效） | 把「工具怎么用」的说明一起发给模型（关掉就只能靠工具自身的描述） |
| AI_ADMIN_ENABLED | global（可继承） | bool | false | immediate（立即生效） | AI 可自主禁言/解禁（仍要求发起人是群主/管理员） |
| AI_STICKER_ENABLED | global（可继承） | bool | false | immediate（立即生效） | AI 可自主搜索/发送表情包（仍受群级冷却约束） |
| AI_MEMORY_ENABLED | global（可继承） | bool | false | immediate（立即生效） | AI 可主动读取当前用户的群记忆 |
| AI_GROUP_INFO_ENABLED | global（可继承） | bool | false | immediate（立即生效） | AI 可查看群成员名单 |
| AI_PROFILES_ENABLED | global（可继承） | bool | false | immediate（立即生效） | AI 可读群友画像 |
| AI_KNOWLEDGE_ENABLED | global（可继承） | bool | false | immediate（立即生效） | AI 可检索群知识/梗 |
| AI_POKE_ENABLED | global（可继承） | bool | false | immediate（立即生效） | AI 可戳一戳（不戳管理员/自己/Bot） |
| AI_QZONE_ENABLED | global（可继承） | bool | false | immediate（立即生效） | AI 可自主发表/删除 QQ空间说说 |
| AI_QZONE_MAX_PER_DAY | global（可继承） | int（取值 0~100） | 1 | immediate（立即生效） | AI 每天最多发几条说说（0=不限） |
| AI_QZONE_AUTO_ENABLED | global（可继承） | bool | false | immediate（立即生效） | AI 定时自己发说说（像真人一样偶尔发动态） |
| AI_QZONE_AUTO_INTERVAL_HOURS | global（可继承） | int（取值 1~720） | 24 | immediate（立即生效） | AI 自主发动态间隔（小时） |

### 高级记忆（LivingMemory / Blossom）（18 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| BLOSSOM_MEMORY_ENABLED | global（可继承） | bool | false | immediate（立即生效） | 高级记忆（LivingMemory）总开关（默认关=零模型资源） |
| BLOSSOM_MEMORY_EMBEDDING_ENABLED | global（可继承） | bool | false | immediate（立即生效） | 向量模型（Embedding）子开关 |
| BLOSSOM_MEMORY_RERANKER_ENABLED | global（可继承） | bool | false | immediate（立即生效） | 重排序模型（Reranker）子开关 |
| BLOSSOM_MEMORY_EXTRACT_ENABLED | global（可继承） | bool | false | immediate（立即生效） | 自动提取记忆子开关 |
| BLOSSOM_MEMORY_RETRIEVAL_ENABLED | global（可继承） | bool | false | immediate（立即生效） | 长期记忆检索子开关 |
| BLOSSOM_MEMORY_EMBEDDING_MODEL | global（可继承） | str | （空） | restart（需重启宿主） | 向量模型名 |
| BLOSSOM_MEMORY_EMBEDDING_API_URL | global（可继承） | str | （空） | restart（需重启宿主） | 向量模型 API 地址（OpenAI 兼容） |
| BLOSSOM_MEMORY_EMBEDDING_API_KEY | global（可继承） | str | （空） | immediate（立即生效） | 向量模型 API 密钥（导出脱敏） |
| BLOSSOM_MEMORY_RERANKER_MODEL | global（可继承） | str | （空） | restart（需重启宿主） | 重排序模型名 |
| BLOSSOM_MEMORY_RERANKER_API_URL | global（可继承） | str | （空） | restart（需重启宿主） | 重排序模型 API 地址 |
| BLOSSOM_MEMORY_RERANKER_API_KEY | global（可继承） | str | （空） | immediate（立即生效） | 重排序模型 API 密钥（导出脱敏） |
| BLOSSOM_MEMORY_VECTOR_DIMENSION | global（可继承） | int（取值 1~8192） | 1024 | immediate（立即生效） | 向量维度 |
| BLOSSOM_MEMORY_RETRIEVAL_TOP_K | global（可继承） | int（取值 1~100） | 5 | immediate（立即生效） | 检索召回条数 |
| BLOSSOM_MEMORY_RERANK_TOP_K | global（可继承） | int（取值 1~100） | 3 | immediate（立即生效） | 重排序后保留条数 |
| BLOSSOM_MEMORY_SIMILARITY_THRESHOLD | global（可继承） | float（取值 0.0~1.0） | 0.6 | immediate（立即生效） | 多像才算重复（0~1，越大越严格） |
| BLOSSOM_MEMORY_MAX_ENTRIES | global（可继承） | int（取值 1~1000000） | 2000 | immediate（立即生效） | 每组语义记忆条目上限（超限清理最旧） |
| BLOSSOM_MEMORY_TTL_DAYS | global（可继承） | int（取值 0~36500） | 90 | immediate（立即生效） | 语义记忆保留天数（0=永久） |
| BLOSSOM_MEMORY_DAILY_EXTRACT_LIMIT | global（可继承） | int（取值 0~100000） | 20 | immediate（立即生效） | 每日自动提取上限（防刷量） |

### 群级熔断与限速（5 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| GROUP_CIRCUIT_BREAKER_FAILURES | global（可继承） | int（取值 1~1000） | 5 | immediate（立即生效） | 这个群连续失败多少次就先停一停 |
| GROUP_CIRCUIT_BREAKER_PAUSE_SECONDS | global（可继承） | int（取值 1~86400） | 30 | immediate（立即生效） | 群级熔断冷却（秒） |
| GROUP_CIRCUIT_BREAKER_MAX_GROUPS | global（可继承） | int（取值 1~100000） | 1000 | immediate（立即生效） | 群级熔断器容量上限（超出淘汰最旧） |
| GROUP_CIRCUIT_BREAKER_TTL_SECONDS | global（可继承） | int（取值 1~31536000） | 604800 | immediate（立即生效） | 群级熔断器空闲 TTL（秒） |
| USER_AI_CALL_MIN_INTERVAL | global（可继承） | int（取值 0~86400） | 10 | immediate（立即生效） | 同一用户两次 AI 回复的最小间隔（秒，0=不限） |

### 上下文备份 / 每日摘要 / 群友画像（14 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| CONTEXT_BACKUP_INTERVAL | global（可继承） | int（取值 1~3600） | 60 | immediate（立即生效） | 上下文崩溃持久化备份周期（秒） |
| DIGEST_ENABLED | global（可继承） | bool | false | immediate（立即生效） | 每日群聊摘要总开关（凌晨定点压缩当天对话） |
| DIGEST_AT_HOUR | global（可继承） | int（取值 0~23） | 0 | immediate（立即生效） | 摘要触发时刻（小时，本地时区） |
| DIGEST_AT_MINUTE | global（可继承） | int（取值 0~59） | 0 | immediate（立即生效） | 摘要触发时刻（分钟） |
| DIGEST_TIMEZONE | global（可继承） | str | Asia/Shanghai | restart（需重启宿主） | 摘要触发时区 |
| DIGEST_MIN_MESSAGES | global（可继承） | int（取值 1~100000） | 10 | immediate（立即生效） | 缓冲不足该条数的安静群跳过 |
| DIGEST_MAX_CHARS | global（可继承） | int（取值 1~100000000） | 400000 | immediate（立即生效） | 单群喂给摘要的字符上限 |
| DIGEST_BUFFER_PER_GROUP | global（可继承） | int（取值 1~1000000） | 12000 | immediate（立即生效） | 每群消息缓冲上限（条） |
| DIGEST_MAX_GROUPS_PER_RUN | global（可继承） | int（取值 1~10000） | 20 | immediate（立即生效） | 单轮最多处理群数（防爆额度） |
| DIGEST_SOURCE | global（可继承） | enum（buffer/archive） | buffer | immediate（立即生效） | 摘要数据源：buffer=内存缓冲 / archive=隐私存档 txt |
| PROFILE_ENABLED | global（可继承） | bool | false | immediate（立即生效） | 群友画像（开着就每天总结一次，把大家的性格喜好记进对话背景） |
| PROFILE_MAX_TOKENS | global（可继承） | int（取值 1~65536） | 2048 | immediate（立即生效） | 画像提取的输出上限（token） |
| PROFILE_MAX_MEMBERS | global（可继承） | int（取值 1~200） | 8 | immediate（立即生效） | 最多带几个人的画像进对话 |
| PROFILE_SECTION_TTL_DAYS | global（可继承） | int（取值 0~36500） | 30 | immediate（立即生效） | 画像多久没更新就不再使用（0=一直保留） |

### 群管理 / 管理员 / 白名单（7 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| ADMIN_CONSOLE_ENABLED | global（可继承） | bool | true | immediate（立即生效） | 群管理控制台开关（关=面板提示不可用） |
| ADMIN_COMMANDS_ENABLED | global（可继承） | bool | true | immediate（立即生效） | 群内管理指令开关（/mute /unmute /admin；关=指令不响应） |
| ADMIN_ROLE_CACHE_SECONDS | global（可继承） | int（取值 0~86400） | 60 | immediate（立即生效） | Bot/成员角色查询缓存秒数（0=不缓存，每次都问平台） |
| ADMIN_QQ_IDS | global（可继承） | list_int | （空） | immediate（立即生效） | 管理员 QQ 列表（可执行 /memory_clear 等管理指令） |
| ALLOWED_GROUP_IDS | global（可继承） | list_int | （空） | immediate（立即生效） | 群白名单（空=不限） |
| TOXIC_GROUP_IDS | global（可继承） | list_int | （空） | immediate（立即生效） | 启用引战检测的群列表 |
| MEMORY_DISABLED_GROUPS | global（可继承） | list_int | （空） | immediate（立即生效） | 这些群里完全禁止写入记忆 |

### 私聊（6 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| PRIVATE_CHAT_ENABLED | global（可继承） | bool | false | immediate（立即生效） | 私聊总开关（关=私聊消息一律不理） |
| PRIVATE_CHAT_ALLOWED_QQS | global（可继承） | list_int | （空） | immediate（立即生效） | 允许私聊的 QQ（空=只允许管理员） |
| PRIVATE_CHAT_ALLOW_STRANGERS | global（可继承） | bool | false | immediate（立即生效） | 是否允许临时会话/陌生人私聊 |
| PRIVATE_CHAT_COOLDOWN_SECONDS | global（可继承） | int（取值 0~86400） | 3 | immediate（立即生效） | 同一人私聊冷却（秒） |
| PRIVATE_CHAT_CONTEXT_SIZE | global（可继承） | int（取值 1~2000） | 40 | immediate（立即生效） | 私聊里带上多少条历史对话 |
| PRIVATE_CHAT_MEMORY_ENABLED | global（可继承） | bool | true | immediate（立即生效） | 私聊记忆写入/读取（按 QQ 独立隔离） |

### QQ空间（5 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| QZONE_ENABLED | global（可继承） | bool | true | immediate（立即生效） | QQ空间功能开关（关=面板提示不可用） |
| QZONE_DEFAULT_UGC_RIGHT | global（可继承） | int（取值 1~128） | 1 | immediate（立即生效） | 默认查看权限（1 所有人 / 4 好友 / 16 部分好友 / 64 仅自己） |
| QZONE_MAX_HISTORY | global（可继承） | int（取值 1~100000） | 100 | immediate（立即生效） | 本机发布历史最大条数（超出淘汰最旧） |
| QZONE_IMAGE_MAX | global（可继承） | int（取值 1~10000） | 50 | immediate（立即生效） | QQ空间配图池上限（按修改时间取最新 N 张） |
| QZONE_IMAGE_DESCRIBE_LIMIT | global（可继承） | int（取值 1~200） | 12 | immediate（立即生效） | 单次列图时最多识图几张（防打爆视觉额度） |

### 主动发言与复读补充（16 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| ACTIVE_CHAT_COOLDOWN | global（可继承） | int（取值 0~86400） | 180 | immediate（立即生效） | 主动聊天循环冷却（秒） |
| BOT_CONSECUTIVE_REPLY_COOLDOWN | global（可继承） | int（取值 0~86400） | 60 | immediate（立即生效） | 连续回复后的冷却（秒） |
| ACTIVE_CHAT_INTERVAL_MIN_SECONDS | global（可继承） | int（取值 1~3600） | 5 | immediate（立即生效） | 主动聊天轮询间隔下限（秒） |
| ACTIVE_CHAT_INTERVAL_MAX_SECONDS | global（可继承） | int（取值 1~3600） | 10 | immediate（立即生效） | 主动聊天轮询间隔上限（秒） |
| ACTIVE_CHAT_CONSECUTIVE_COOLDOWN_SECONDS | global（可继承） | int（取值 0~86400） | 1800 | immediate（立即生效） | 连续主动发言后的冷却（秒） |
| PROACTIVE_MESSAGE_MIN_PROBABILITY | global（可继承） | float（取值 0.0~1.0） | 0.01 | immediate（立即生效） | 上下文随机回复概率钳制下限 |
| PROACTIVE_MESSAGE_MAX_PROBABILITY | global（可继承） | float（取值 0.0~1.0） | 0.05 | immediate（立即生效） | 上下文随机回复概率钳制上限 |
| PROACTIVE_MESSAGE_BASE_PROBABILITY | global（可继承） | float（取值 0.0~1.0） | 0.03 | immediate（立即生效） | 上下文随机回复基础概率 |
| PROACTIVE_MESSAGE_USER_BOOST | global（可继承） | float（取值 0.0~1.0） | 0.01 | immediate（立即生效） | 最近 5 条里用户说了 2 条以上时，回复概率加多少 |
| PROACTIVE_MESSAGE_SINGLE_USER_PROBABILITY | global（可继承） | float（取值 0.0~1.0） | 0.02 | immediate（立即生效） | 最近消息全来自同一用户时的低概率（防刷屏） |
| PROACTIVE_MESSAGE_SHORT_MESSAGE_PROBABILITY | global（可继承） | float（取值 0.0~1.0） | 0.02 | immediate（立即生效） | 最近一条消息 < 2 字符时的低概率 |
| PROACTIVE_MESSAGE_EMPTY_CONTEXT_PROBABILITY | global（可继承） | float（取值 0.0~1.0） | 0.02 | immediate（立即生效） | 群尚无上下文时使用的概率 |
| PROACTIVE_MESSAGE_BOT_MULTIPLIER | global（可继承） | float（取值 0.0~1.0） | 0.3 | immediate（立即生效） | 最近 3 条里它自己说了 2 条以上时，回复概率乘以多少（1 = 不降） |
| REPEAT_WINDOW | global（可继承） | int（取值 0~86400） | 120 | immediate（立即生效） | 复读检测窗口（秒） |
| REPEAT_THRESHOLD | global（可继承） | int（取值 1~100） | 3 | immediate（立即生效） | 多少人说了同一句话才算复读 |
| TOXIC_WARNING_COOLDOWN | global（可继承） | int（取值 0~86400） | 900 | immediate（立即生效） | 引战警告冷却（秒） |

### 存档与审计（4 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| ARCHIVE_ENABLED | global（可继承） | bool | false | immediate（立即生效） | 启用消息存档（默认关，隐私优先） |
| ARCHIVE_RETENTION_DAYS | global（可继承） | int（取值 0~36500） | 0 | immediate（立即生效） | 存档保留天数（0=永久；>0 自动清理过期文件） |
| ARCHIVE_MAX_SIZE_MB | global（可继承） | int（取值 0~1048576） | 0 | immediate（立即生效） | 每群存档目录总大小上限 MB（0=不限；超出删最旧） |
| AUDIT_LOG_MAX_MB | global（可继承） | int（取值 0~10240） | 0 | immediate（立即生效） | 审计日志轮转上限（MB）；0=不轮转 |

### 表情包（Sticker）（8 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| STICKER_ENABLED | global（可继承） | bool | false | immediate（立即生效） | 表情包功能总开关 |
| STICKER_NATIVE_MAX_IMAGES | global（可继承） | int（取值 0~20） | 4 | immediate（立即生效） | 主模型原生识图时内联图片本体张数上限（防 token 爆炸） |
| STICKER_REPLY_PROBABILITY | global（可继承） | float（取值 0.0~1.0） | 0.1 | immediate（立即生效） | 被 @ 或叫名字回复后附带表情包的概率 |
| STICKER_MARKER_ENABLED | global（可继承） | bool | true | immediate（立即生效） | 允许模型用文本标记 [STICKER:文件名] 选表情包 |
| STICKER_INDEX_LIMIT | global（可继承） | int（取值 0~1000） | 30 | immediate（立即生效） | 表情包扫描时新索引的数量上限（0=不限） |
| STICKER_INDEX_WORKERS | global（可继承） | int（取值 1~32） | 4 | immediate（立即生效） | 表情包索引并发数 |
| STICKER_COOLDOWN | global（可继承） | int（取值 0~86400） | 60 | immediate（立即生效） | 同一群两次表情包的最小间隔（秒） |
| STICKER_MAX_LIST | global（可继承） | int（取值 1~500） | 30 | immediate（立即生效） | 提供给模型的可用表情包描述上限（防 token 膨胀） |

### 群聊梗/黑话知识层（Meme Knowledge）（7 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| MEME_LEARNING_ENABLED | global（可继承） | bool | false | immediate（立即生效） | 每日梗总结任务总开关（默认关） |
| MEME_SUMMARY_INTERVAL_HOURS | global（可继承） | int（取值 1~720） | 24 | immediate（立即生效） | 每日总结周期（小时） |
| MAX_GROUP_MEMES | global（可继承） | int（取值 10~100000） | 500 | immediate（立即生效） | 每群知识条数上限（防无限增长） |
| MEME_BUFFER_PER_GROUP | global（可继承） | int（取值 50~1000000） | 1000 | immediate（立即生效） | 每群消息缓冲上限（条） |
| MEME_MAX_GROUPS_PER_RUN | global（可继承） | int（取值 1~10000） | 20 | immediate（立即生效） | 单轮总结最多处理的群数（防 AI 风暴） |
| MEME_MIN_MESSAGES_PER_SUMMARY | global（可继承） | int（取值 1~100000） | 10 | immediate（立即生效） | 群消息少于该数不总结（宁缺毋滥） |
| MEME_MAX_SUMMARY_CANDIDATES | global（可继承） | int（取值 1~1000） | 20 | immediate（立即生效） | 单群单轮最多写入的候选梗数 |

### 网页搜索（补充）（10 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| SEARCH_DEEPSEEK_BASE_URL | global（可继承） | str | https://api.deepseek.com/anthropic/v1 | restart（需重启宿主） | DeepSeek 原生搜索 API 根（Anthropic 兼容 Messages） |
| SEARCH_DEEPSEEK_MODEL | global（可继承） | str | deepseek-v4-flash | immediate（立即生效） | DeepSeek 原生搜索模型名 |
| SEARCH_DEEPSEEK_API_KEY | global（可继承） | str | （空） | immediate（立即生效） | 原生搜索密钥（留空复用 DEEPSEEK_API_KEY；导出脱敏） |
| SEARCH_DEEPSEEK_MAX_USES | global（可继承） | int（取值 1~10） | 3 | immediate（立即生效） | 单次请求最多内部搜索轮数 |
| SEARCH_DEEPSEEK_PRIORITY | global（可继承） | bool | true | immediate（立即生效） | 配好了密钥就优先用官方搜索，没配就不参与 |
| SEARCH_PAID_ENABLED | global（可继承） | bool | true | immediate（立即生效） | 付费搜索总开关（关=彻底禁用原生搜索，即使显式配置也不用） |
| SEARCH_CACHE_TTL | global（可继承） | int（取值 0~5） | 5 | immediate（立即生效） | 结果缓存分钟数（0=禁用） |
| SEARCH_SAFE_SEARCH | global（可继承） | enum（off/moderate/strict） | off | immediate（立即生效） | 安全搜索（off/moderate/strict；Bing/DDG 生效） |
| SEARCH_FETCH_MAX_CHARS | global（可继承） | int（取值 1000~8000） | 2000 | immediate（立即生效） | web_fetch 正文截断字数 |
| SEARCH_PROOF_REQUIRED | global（可继承） | bool | true | immediate（立即生效） | 结果附来源 URL 要求（开=模型必须引用来源） |

### MCP（外部工具）（14 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| MCP_ENABLED | global（可继承） | bool | false | restart（需重启宿主） | MCP 外部工具总开关（默认关，管理员主动配置后启用） |
| MCP_SERVER_URL | global（可继承） | str | （空） | restart（需重启宿主） | （单 server）MCP server 地址（HTTP/SSE） |
| MCP_SERVER_NAME | global（可继承） | str | mcp | restart（需重启宿主） | （单 server）MCP server 名称 |
| MCP_SERVERS | global（可继承） | str | （空） | restart（需重启宿主） | 多 server JSON：[{name,url,allowed_tools?,timeout?,enabled?,auth?}, ...] |
| MCP_TIMEOUT | global（可继承） | int（取值 1~3600） | 15 | immediate（立即生效） | 单次工具调用超时（秒，多 server 未单独指定时用此值） |
| MCP_MAX_TOOL_CALLS | global（可继承） | int（取值 1~100） | 5 | immediate（立即生效） | 单轮对话工具调用次数上限（所有 server 合计） |
| MCP_ALLOWED_TOOLS | global（可继承） | str | （空） | immediate（立即生效） | 工具 allowlist（逗号分隔，空=放行所有工具） |
| MCP_CIRCUIT_FAILURES | global（可继承） | int（取值 1~1000） | 5 | immediate（立即生效） | 每个工具服务连续失败多少次就先停用它 |
| MCP_CIRCUIT_PAUSE_SECONDS | global（可继承） | int（取值 1~86400） | 60 | immediate（立即生效） | MCP 熔断冷却（秒） |
| MCP_AUTH_TYPE | global（可继承） | enum（空/none/bearer/api_key/header/basic） | （空） | restart（需重启宿主） | （单 server）认证类型：none/bearer/api_key/header/basic（空=无认证） |
| MCP_AUTH_TOKEN | global（可继承） | str | （空） | restart（需重启宿主） | （单 server）bearer / api_key 的密钥（导出脱敏） |
| MCP_AUTH_HEADER | global（可继承） | str | （空） | restart（需重启宿主） | （单 server）api_key 的 header 名 / header 模式的 name |
| MCP_AUTH_USERNAME | global（可继承） | str | （空） | restart（需重启宿主） | （单 server）basic 用户名 |
| MCP_AUTH_PASSWORD | global（可继承） | str | （空） | restart（需重启宿主） | （单 server）basic 密码（导出脱敏） |

### Web UI（补充）（3 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| WEB_UI_HOST | global（可继承） | str | 127.0.0.1 | restart（需重启宿主） | Web UI 监听地址（需重启） |
| WEB_UI_USERNAME | global（可继承） | str | admin | immediate（立即生效） | Web UI 登录用户名 |
| WEB_UI_PASSWORD | global（可继承） | str | （空） | immediate（立即生效） | Web UI 登录密码（导出脱敏；空=未初始化，走公开注册页） |

### Persona（补充）（2 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| MAX_PERSONA_PROMPT_LENGTH | global（可继承） | int（取值 500~100000） | 8000 | immediate（立即生效） | 单个人格 system_prompt 最大长度（字） |
| PERSONA_MAX_COUNT | global（可继承） | int（取值 1~10000） | 200 | immediate（立即生效） | 自定义人格总数上限（内置不计，防无限增长） |

### 插件系统（补充）（7 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| PLUGIN_MAX_COUNT | global（可继承） | int（取值 1~10000） | 100 | immediate（立即生效） | 注册表插件总数上限（防无限增长） |
| PLUGIN_URL_MAX_BYTES | global（可继承） | int（取值 1024~104857600） | 5242880 | immediate（立即生效） | URL 下载插件包大小上限（字节，5MB） |
| PLUGIN_URL_TIMEOUT | global（可继承） | int（取值 1~600） | 15 | immediate（立即生效） | URL 下载超时（秒） |
| PLUGIN_ZIP_MAX_UNZIPPED_BYTES | global（可继承） | int（取值 1024~1073741824） | 52428800 | immediate（立即生效） | 解压后总大小上限（字节，50MB，防 Zip Bomb） |
| PLUGIN_ZIP_MAX_FILES | global（可继承） | int（取值 1~10000） | 200 | immediate（立即生效） | 包内文件数上限 |
| PLUGIN_LEGACY_CALL_TIMEOUT | global（可继承） | int（取值 1~300） | 3 | immediate（立即生效） | 旧通道（plugin_call/event/service）单次投递超时（秒） |
| PLUGIN_LEGACY_CALL_TIMEOUT_MAX | global（可继承） | int（取值 1~3600） | 30 | immediate（立即生效） | 旧通道超时上限（插件可在 payload 请求，但不超此值） |

### 文件解析与资源限制（17 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| FILE_PARSE_ENABLED | global（可继承） | bool | true | immediate（立即生效） | 文件解析总开关 |
| FILE_PARSE_GROUP_UPLOAD_ENABLED | global（可继承） | bool | true | immediate（立即生效） | 群上传文件解析开关 |
| FILE_PARSE_FORMATS | global（可继承） | str | txt,pdf,docx,xlsx,csv | immediate（立即生效） | 可解析格式（逗号分隔：txt/pdf/docx/xlsx/csv） |
| FILE_PARSE_TEXT_FALLBACK | global（可继承） | bool | true | immediate（立即生效） | 无法解析时回退为纯文本提示 |
| MAX_FILE_TEXT_CHARS | global（可继承） | int（取值 1~1000000） | 8000 | immediate（立即生效） | 文件解析后提取文本的最大字符数 |
| MAX_FILE_DOWNLOAD_BYTES | global（可继承） | int（取值 1~104857600） | 2097152 | immediate（立即生效） | 文件解码最多处理多少字节（默认 2MB） |
| MAX_PDF_PAGES | global（可继承） | int（取值 1~10000） | 100 | immediate（立即生效） | PDF 最多解析页数 |
| MAX_EXCEL_CELLS | global（可继承） | int（取值 1~10000000） | 50000 | immediate（立即生效） | Excel 最多解析单元格数 |
| MAX_CSV_ROWS | global（可继承） | int（取值 1~1000000） | 10000 | immediate（立即生效） | CSV 最多解析行数 |
| MAX_AI_INPUT_CHARS | global（可继承） | int（取值 1~1000000） | 8000 | immediate（立即生效） | 单次 AI 输入（上下文+消息）最大字符数 |
| MAX_IMAGES_PER_MESSAGE | global（可继承） | int（取值 1~100） | 10 | immediate（立即生效） | 单条消息最多识图张数（防图片轰炸） |
| MAX_FORWARD_DEPTH | global（可继承） | int（取值 1~50） | 5 | immediate（立即生效） | 嵌套转发最大展开深度 |
| MAX_FORWARD_MESSAGES | global（可继承） | int（取值 1~10000） | 100 | immediate（立即生效） | 转发展开后的消息总数上限 |
| MAX_FORWARD_NODES | global（可继承） | int（取值 1~100000） | 500 | immediate（立即生效） | 转发递归遍历节点总数上限 |
| MAX_FORWARD_FETCHES | global（可继承） | int（取值 1~1000） | 20 | immediate（立即生效） | 单条消息最多 /get_forward_msg 拉取次数（含缓存去重） |
| MAX_IMAGE_DOWNLOAD_BYTES | global（可继承） | int（取值 1~104857600） | 10485760 | immediate（立即生效） | 单张图片下载大小上限（10MB） |
| IMAGE_DOWNLOAD_MAX_REDIRECTS | global（可继承） | int（取值 0~10） | 3 | immediate（立即生效） | 图片下载最大重定向次数 |

### 数据治理（10 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| MEMORY_TTL_DAYS | global（可继承） | int（取值 0~36500） | 0 | immediate（立即生效） | 用户原话记忆保留天数（0=永久保留） |
| MODEL_MEMORY_TTL_DAYS | global（可继承） | int（取值 0~36500） | 30 | immediate（立即生效） | AI 推断记忆（model）保留天数（低信任，超期自动过期） |
| business.enabled | global（可继承） | bool | false | immediate（立即生效） | 由新版业务接管消息（默认关；关着就走原来的回复流程，可以按账号单独打开） |
| business.inbox_retention_days | global（可继承） | int（取值 0~36500） | 30 | immediate（立即生效） | 业务收件保留天数（0=永久；可按账号继承覆盖，prune_inbox 只删该账号的过期会话/消息） |
| business.auto_reply_policy | global（可继承） | enum（off/allowed_only/all） | off | immediate（立即生效） | 自动答复范围（一次只允许一条自动回复路径：off=关 / allowed_only=仅允许清单会话 / all=全部） |
| memory.cleanup_enabled | global（可继承） | bool | false | immediate（立即生效） | 记忆自动清理开关（默认关=永久保留；开=达到条数上限后按周期清理） |
| memory.cleanup_max_notes | global（可继承） | int（最小 1） | 50 | immediate（立即生效） | 触发清理的条数上限（单用户单群维度，含历史版本） |
| memory.cleanup_keep | global（可继承） | int（最小 1） | 25 | immediate（立即生效） | 清理后保留的最近条数（不足上限不触发；优先保留 current） |
| memory.cleanup_period | global（可继承） | enum（daily/monthly/yearly） | monthly | immediate（立即生效） | 清理周期：daily=按日 / monthly=按月（每月 1 日）/ yearly=按年（每年 1 月 1 日） |
| memory.cleanup_time | global（可继承） | str（正则 ^([01][0-9]\|2[0-3]):[0-5][0-9]$） | 03:00 | immediate（立即生效） | 清理执行时刻（HH:MM 24 小时制；与周期共同决定下一次清理时间） |

## 启动环境管理键（env_managed，面板只读，写拒绝，5 项）

| 键名 | 作用域 | 类型 | 默认 | 生效模式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| FLOWERIE_DATA_DIR | global（不可继承） | str | （空） | restart（需重启宿主） | 数据目录根（由启动环境管理，面板只读） |
| WS_HOST | global（不可继承） | str | 127.0.0.1 | restart（需重启宿主） | 反向 WS 监听地址（由启动环境管理，面板只读） |
| WS_PORT | global（不可继承） | int（取值 1~65535） | 3001 | restart（需重启宿主） | 反向 WS 端口（由启动环境管理，面板只读） |
| LOG_LEVEL | global（不可继承） | enum（DEBUG/INFO/WARNING/ERROR/CRITICAL） | INFO | restart（需重启宿主） | 日志级别（由启动环境管理，面板只读） |
| LOG_FORMAT | global（不可继承） | enum（text/json） | text | restart（需重启宿主） | 日志格式 text/json（由启动环境管理，面板只读） |
