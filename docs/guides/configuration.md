# 配置说明

> 优先级：**Web UI 持久化配置 > 环境变量（`.env`）> 代码默认值**。
> Web UI 保存会先将整批配置事务提交到 `data/settings.db`，再更新运行配置，并原子同步项目根 `.env`，保留注释与原有变量。

数据库保存失败时整批回滚，运行配置和 `.env` 保持保存前的值。数据库提交后若 `.env` 暂时无法写入，页面会提示“配置已保存到数据库，.env 待同步”。已提交的值立即供支持热更新的功能使用，文件同步会在下次保存或重启时重试。

首次运行新版会自动创建 `app_config_env_pending` 表，用来记录待同步的配置键。恢复时从现有 `app_config` 表读取最新值，同步确认后清除待办记录。旧数据库可直接打开，现有配置数据保留。仍在等待同步的键以数据库中的已提交值为准；其他键继续支持手工修改较新的 `.env` 后重启生效。

- **首次启动**（项目根无 `.env`）自动释放完整模板：`main.ensure_env_template()` → `src/services/env_template.py`，
  由 `src/services/config_schema.py:SCHEMA` 渲染（配置项带中文说明和分类，与 Web UI 配置页同源）；已有 `.env` 不覆盖。
- **启动校验**（`src/config.py:validate_config()`，fail-fast，见文末「启动校验」）：必填缺失/占位值、端口冲突、枚举非法、区间越界一律拒绝启动。
- 下表「默认」= 代码默认值；说明标 **重启** 的项改后需重启，其余热更新（完整重启清单见文末）。
- 配置库键索引（含 `business.*` / `memory.cleanup_*` 等非 `.env` 面板键）见 [CONFIG_REFERENCE.md](../3.0/CONFIG_REFERENCE.md)，由 `tools/gen_config_reference.py` 生成，`--check` 作漂移守卫。

## 文件解析

Web UI 入口为 **工具与扩展 → 文件解析**。可保存开关、格式及资源上限，并用当前设置上传文件预览提取结果。

| 配置 | 默认 | 作用 |
|---|---|---|
| `FILE_PARSE_ENABLED` | `true` | 群文件、管理预览、HTTP 和插件 API 的总开关 |
| `FILE_PARSE_GROUP_UPLOAD_ENABLED` | `true` | 允许读取群内上传文件，并把提取文本纳入同一群、同一上传者后续消息的上下文 |
| `FILE_PARSE_FORMATS` | `txt,pdf,docx,xlsx,csv` | 逗号分隔；空值禁用所有格式 |
| `FILE_PARSE_TEXT_FALLBACK` | `true` | 启用 TXT 时，其他扩展名尝试使用 UTF-8 解码 |
| `MAX_FILE_DOWNLOAD_BYTES` | `2097152` | 文件输入字节上限 |
| `MAX_FILE_TEXT_CHARS` | `8000` | 输出文本字符上限 |
| `MAX_PDF_PAGES` | `100` | PDF 最多读取页数 |
| `MAX_EXCEL_CELLS` | `50000` | XLSX 最多读取单元格数 |
| `MAX_CSV_ROWS` | `10000` | CSV 最多读取行数 |

通过 Web UI 保存立即生效。关闭群文件开关可保留手动预览和 API，同时停止群文件自动解析。API 与 SDK 用法见[文件解析接口](../reference/plugin-platform-api.md#文件解析)。

## 已移除的配置键（v2.18.0）

以下键在 v2.18.0 被删除（框架不再支持对应机制），Web UI 中已不可见；
若 `.env` 里仍保留，启动时会当作未知键跳过（`config_persisted_unknown`），不影响运行。

| 键 | 原机制 | 现状 |
| :--- | :--- | :--- |
| `STREAM_REPLY_ENABLED` / `_MIN_FLUSH` / `_MAX_FLUSH` | 流式分句回复 | 删除（框架本身不支持 SSE 增量发送） |
| `MULTI_REPLY_ENABLED` / `_MAX_MESSAGES` / `_INTERVAL_MODE` / `_MIN_INTERVAL` / `_MAX_INTERVAL` | AI 自主多条（JSON messages） | 删除，拆分统一由分句规则完成 |
| `SPLIT_REPLY_SEGMENT_LIMIT` / `SPLIT_REPLY_INTERVAL_MODE` | 分段长度/间隔 | 删除，长度由解析层规则决定、溢出用 4~6 秒缓存补发 |

## 新增的配置键（v2.18.0）

| 键 | 默认 | 说明 |
| :--- | :--- | :--- |
| `SPLIT_REPLY_ENABLED` | `true` | 分句发送总开关（短回复按空格与标点拆成多条独立消息） |
| `SPLIT_REPLY_LOWER` | `40` | 低于此长度才分句 |
| `SPLIT_REPLY_DISABLE_AT` | `100` | 高于此长度整条发（不分句） |
| `SPLIT_REPLY_MAX_MESSAGES` | `3` | 单次最多分句条数，超出进缓存隔 4~6 秒补发 |
| `REPLY_PROBABILITY` | `0.35` | 接话概率（0~1） |
| `MENTION_REPLY_GATE_ENABLED` | `false` | @ 门控。默认关＝真实 @ 必回（NapCat）；官方桥接部署需开启并配 `REPLY_PROBABILITY` |
| `DEEPSEEK_MAX_TOKENS` | `200` | AI 输出 token 上限 |
| `VISION_ROUTE_MODE` | `auto` | `auto`／`external`／`native` 识图路由 |
| `NATIVE_VISION_MODELS` | `Agents-A1,Sage-A1.5` | 主模型原生识图白名单（逗号分隔） |
| `VISION_CHAT_MAX_TOKENS` | `8000` | 主模型直看时的独立 token 预算 |
| `VISION_REPLY_ON_IMAGE` | `false` | 纯图片消息是否触发回复（默认不回，防刷屏） |
| `STICKER_MARKER_ENABLED` | `true` | 允许 `[STICKER:文件名]` 标记选图（标记始终剥离，不外发） |
| `STICKER_REPLY_PROBABILITY` | `0.10` | 被 @／叫名字后附随机图概率 |
| `STICKER_INDEX_LIMIT` | `30` | 单次扫描新索引上限（0=不限） |
| `STICKER_INDEX_WORKERS` | `4` | 索引并发数 |
| `STICKER_NATIVE_MAX_IMAGES` | `4` | 直看模式下内联候选图张数 |
| `AI_STICKER_ENABLED` | `false` | AI 可用 `sticker_search`／`sticker_send` 工具 |
| `MAX_CONSECUTIVE_REPLIES` / `BOT_CONSECUTIVE_REPLY_COOLDOWN` | `3` / `60` | 连回上限与封群时长（@ 召唤已绕过节流） |

## 必填

| 变量 | 说明 |
| :--- | :--- |
| `DEEPSEEK_API_KEY` | 对话模型密钥（仍为 `sk-your...` 占位值会在启动时报错；**接本机回环模型时可留空**，见下） |
| `BOT_QQ` | 机器人 QQ 号（正整数） |

> **本机回环模型免密钥（v2.7.0）**：把 `DEEPSEEK_API_URL` 指向 `127.0.0.1` / `localhost` / `::1`
> 时，`DEEPSEEK_API_KEY` 可以留空——自建 Ollama / llama.cpp / vLLM / LM Studio 等通常不校验密钥，
> 此时客户端**不发送** `Authorization` 头（不再发 `Bearer ` 这种非法空令牌）。
> 第三方厂商地址仍然强制要求密钥；只放宽回环这一种情况。
> 想恢复严格模式（回环也必须填 key）：`AI_ALLOW_LOOPBACK_NO_KEY=false`。

## AI / Provider

| 变量 | 说明 | 默认 |
| :--- | :--- | :--- |
| `AI_ENABLED` | AI 回复总开关（关=不请求 Provider，普通功能不受影响） | `true` |
| `DEEPSEEK_API_URL` | 对话模型接口地址（第三方厂商 或 本机回环模型的 `/v1/chat/completions`） | `https://api.deepseek.com/chat/completions` |
| `DEEPSEEK_MODEL` | 群聊对话模型名（以服务端 `/v1/models` 列为准） | `deepseek-flash` |
| `AI_ALLOW_LOOPBACK_NO_KEY` | 本机回环免密钥开关（地址为 loopback 时允许密钥留空） | `true` |
| `TOXIC_API_KEY` / `TOXIC_API_URL` / `TOXIC_MODEL` | 引战检测 AI（留空回退 DeepSeek 的 key/网址） | 空 / 空 / `deepseek-flash` |
| `VISION_API_KEY` / `VISION_API_URL` | 识图视觉模型（留空回退 DeepSeek） | 空 |
| `VISION_MODEL` / `VISION_TIMEOUT` | 识图模型 / 超时（秒） | `deepseek-flash` / `30` |
| `VISION_ENABLED` | 识图总开关（关=不描述群图与转发图，省 token 且减少图片隐私顾虑） | `true` |
| `VISION_FORWARD_IMAGES` | 是否识别合并转发内的图片 | `false` |
| `MAX_AI_INPUT_CHARS` | 单次 AI 输入（上下文+消息）最大字符数 | `8000` |

## 群消息 AI 分析

在 Web UI 的「配置 → AI / Provider 配置」可分别填写喜好提取和语义引战检测的接口地址、模型名和密钥。面板保存后立即生效，并写入 `.env`。直接编辑 `.env` 时重启后生效。例如，喜好提取用本机模型，引战用另一家服务：

```dotenv
MESSAGE_ANALYSIS_GROUP_IDS=[123456789]
MESSAGE_ANALYSIS_PREFERENCE_API_URL=http://127.0.0.1:11434/v1/chat/completions
MESSAGE_ANALYSIS_PREFERENCE_MODEL=你的本地模型名
MESSAGE_ANALYSIS_PREFERENCE_API_KEY=
MESSAGE_ANALYSIS_TOXIC_API_URL=https://provider.example/v1/chat/completions
MESSAGE_ANALYSIS_TOXIC_MODEL=你的引战检测模型名
MESSAGE_ANALYSIS_TOXIC_API_KEY=你的服务密钥
TOXIC_GROUP_IDS=[123456789]
```

`MESSAGE_ANALYSIS_GROUP_IDS` 默认为 `[]`。引战只在同时出现在 `TOXIC_GROUP_IDS` 的群里检测。如果某项任务没有可用的地址和模型名，则跳过该项。喜好保存通过校验的完整原话（不超过 100 字），并沿用长期记忆开关、按群禁用设置和原有存储，群友仍可用 `/memory` 查看或删除自己的记忆。群友画像的每日提取继续由摘要任务负责。

专用地址和模型留空时，分别继承 `MESSAGE_ANALYSIS_API_URL` 和 `MESSAGE_ANALYSIS_MODEL`。地址留空继承时，密钥也可继承 `MESSAGE_ANALYSIS_API_KEY`。填了专用地址就使用该任务的专用密钥，密钥为空则发送无鉴权请求。面板的密钥输入框留空会保留现有值，可以勾选「清除已保存的密钥」来清空。`TOXIC_API_URL` 等旧配置仍用于未开启语义分析的群。

保存配置后，可以在「用户状态 → API 厂商连接状态」点击「喜好提取」和「语义引战检测」卡片的「连通性测试」。按钮使用各自生效的地址、模型和密钥发送 ping，可在选定启用群之前测试。

喜好模型收到当前文本，引战模型还会收到最近四条同群文本。发言者使用临时编号，API 请求不附带 QQ 号、群号、文件或图片。使用远程模型时，这些文本会发往对应服务。两项任务的地址、模型和密钥相同时合并为一次请求，配置不同时并行请求。

`MESSAGE_ANALYSIS_TIMEOUT` 默认 3 秒。`MESSAGE_ANALYSIS_DAILY_LIMIT` 和 `MESSAGE_ANALYSIS_GROUP_DAILY_LIMIT` 分别限制每日全局和单群调用次数，默认为 1000 和 300，与对话预算独立。用两个模型分析同一条消息会分别计数。繁忙、超时、额度用尽或结果无法解析时，跳过受影响的任务并继续处理消息。

## 分句回复（SPLIT_REPLY_*）

> 开启 `SPLIT_REPLY_ENABLED`（默认）时，一次 AI 回复可按规则拆成多条独立消息逐条发送；关闭时整条回复一条消息发出，与旧版行为一致。

| 变量 | 说明 | 默认 |
| :--- | :--- | :--- |
| `SPLIT_REPLY_ENABLED` | 分句发送总开关 | `true` |
| `SPLIT_REPLY_LOWER` | 低于此长度才尝试分句 | `40` |
| `SPLIT_REPLY_DISABLE_AT` | 高于此长度整条发送、不分句 | `100` |
| `SPLIT_REPLY_MAX_MESSAGES` | 单次最多分句条数；超出片段进入缓存，隔 4~6 秒补发 | `3` |

- 规则：总长小于 `SPLIT_REPLY_LOWER` 时按空格与标点分句；大于 `SPLIT_REPLY_DISABLE_AT` 或两者之间时整条发送。
- 拆出的多条消息属于同一轮逻辑发言：只计一次连续回复、上下文合并记录；达到 `MAX_CONSECUTIVE_REPLIES`（默认 3）仍按既有规则进入 `BOT_CONSECUTIVE_REPLY_COOLDOWN` 冷却。
- 旧的流式分句（`STREAM_REPLY_*`）与 AI 自主多条（`MULTI_REPLY_*`）已在 v2.18.0 删除，见上方「已移除的配置键」；当前不注入内部 `reply` 工具。
- 本地预演（不需要 QQ）：`python3 scripts/multi_reply_demo.py`（`--disabled` / `--max-messages N` / `--lower N` / `--disable-at N` / `--fast` 可对比配置效果）。

## 协议端与连接

| 变量 | 说明 | 默认 |
| :--- | :--- | :--- |
| `QQ_PROTOCOL` | 协议端：`onebot`（NapCat 等）/ `milky`（Lagrange.Milky / Yogurt 等）；**重启** | `onebot` |
| `CLIENT_PROFILE` | 出站段按哪个客户端档案收敛：空=不收敛（与历史一致）/ `go-cqhttp` / `napcat` / `llbot` / `onebot11:<client>` / `milky:<client>`；取值必须是 [client-profiles.md](../reference/client-profiles.md) 登记过的客户端，未调查的名字只记一条日志、不做收敛 | 空 |
| `MILKY_API_BASE` | Milky 协议端 HTTP 根（`/api/<action>`）；**重启** | `http://127.0.0.1:8080` |
| `MILKY_EVENT_URL` | Milky 事件推送 WebSocket；**重启** | `ws://127.0.0.1:8080/event` |
| `MILKY_ACCESS_TOKEN` | Milky Bearer 鉴权 token；**重启** | 空 |
| `WS_HOST` / `WS_PORT` | 反向 WS 监听地址/端口（NapCat 连入）；**重启** | `127.0.0.1` / `3001` |
| `HTTP_API_BASE` | NapCat HTTP API；**重启** | `http://127.0.0.1:3000` |
| `WS_TOKEN` | 反向 WS 鉴权 token（空=不鉴权，建议仅在绑 loopback 时留空）；**重启** | 空 |
| `SEND_VIA_WS` | 发送通道：`auto`（WS 优先，不可用回退 HTTP）/ `true`（仅 WS）/ `false`（仅 HTTP）。**WS 下行需要 reverse（`NAPCAT_WS_MODE=reverse`）或 forward 模式**；Milky 协议的 action 走自己的 HTTP，`true` 会回退并输出 warning | `auto` |
| `NAPCAT_WS_MODE` | `reverse`（本机做 WS 服务端，原有行为）/ `forward`（连接 NapCat 正向 WS）；**重启** | `reverse` |
| `NAPCAT_WS_URL` | `forward` 必填，`ws://` 或 `wss://`；**重启** | 空 |
| `NAPCAT_ACCESS_TOKEN` | `forward` 鉴权 token（绝不写日志）；**重启** | 空 |
| `NAPCAT_WS_AUTH_MODE` | forward 鉴权通道：`header`（`Authorization: Bearer`，URL 不带 token）/ `query`（`?access_token=`，OneBot11 约定）——**两者互斥，绝不同时发送**；**重启** | `header` |

## 机器人行为

| 变量 | 说明 | 默认 |
| :--- | :--- | :--- |
| `BOT_NICKNAME` | 全局昵称（Web UI「群昵称」页可按群覆盖） | `花璃` |
| `ONLY_REPLY_WHEN_AT` | 哑巴模式（只回 @） | `false` |
| `USER_COOLDOWN` / `BOT_COOLDOWN` | 同一用户 / 机器人自身冷却（秒） | `5` / `2` |
| `MAX_REPLY_LENGTH` | 单条回复最大长度 | `40` |
| `MAX_CONSECUTIVE_REPLIES` | 连续回复上限（超出进入冷却） | `3` |
| `BOT_CONSECUTIVE_REPLY_COOLDOWN` | 连续回复后的冷却（秒） | `60` |
| `CONTEXT_SIZE` | 上下文条数 | `300` |
| `MAX_CUSTOM_PROMPT_LENGTH` | 自定义 Prompt 最大长度；**重启** | `2000` |
| `POKE_REPLY_ENABLED` / `POKE_REPLIES` | 戳戳回复开关 / 回复语（textarea，每行一条，共 34 条内置） | `true` / 内置列表 |
| `REPEAT_ENABLED` / `REPEAT_WINDOW` / `REPEAT_THRESHOLD` | 复读检测开关 / 窗口（秒）/ 触发次数 | `true` / `120` / `3` |
| `ANTI_SPAM_ENABLED` | 防刷/冷却逻辑开关 | `true` |
| `TOXIC_GROUP_IDS` / `TOXIC_WARNING_COOLDOWN` | 引战检测群号（空=不检测）/ 警告冷却（秒） | 空 / `900` |

## 主动聊天

| 变量 | 说明 | 默认 |
| :--- | :--- | :--- |
| `PROACTIVE_CHAT_ENABLED` | 主动聊天循环总开关 | `true` |
| `NIGHT_SILENCE_START` / `NIGHT_SILENCE_END` | 夜间静默时段（小时；要求 `0<=start<end<=24`） | `0` / `8` |
| `ACTIVE_CHAT_COOLDOWN` | 主动聊天冷却（秒） | `180` |
| `PROACTIVE_MESSAGE_MIN_PROBABILITY` / `PROACTIVE_MESSAGE_MAX_PROBABILITY` | 上下文随机回复概率钳制区间（`min<=max`） | `0.01` / `0.05` |
| `PROACTIVE_MESSAGE_BASE_PROBABILITY` | 基础概率 | `0.03` |
| `PROACTIVE_MESSAGE_USER_BOOST` | 最近 5 条中用户消息 ≥2 条时的增量 | `0.01` |
| `PROACTIVE_MESSAGE_SINGLE_USER_PROBABILITY` | 最近消息全部来自同一用户时的低概率 | `0.02` |
| `PROACTIVE_MESSAGE_SHORT_MESSAGE_PROBABILITY` | 最近一条消息 <2 字时的低概率 | `0.02` |
| `PROACTIVE_MESSAGE_EMPTY_CONTEXT_PROBABILITY` | 群尚无上下文时的概率 | `0.02` |
| `PROACTIVE_MESSAGE_BOT_MULTIPLIER` | 机器人连续发言 ≥2 条时的衰减系数（1.0=不衰减） | `0.3` |
| `ACTIVE_CHAT_PROBABILITY` | 主动聊天循环触发概率 | `0.10` |
| `ACTIVE_CHAT_INTERVAL_MIN_SECONDS` / `ACTIVE_CHAT_INTERVAL_MAX_SECONDS` | 轮询间隔下限/上限（秒，`1<=min<=max<=3600`） | `5` / `10` |
| `ACTIVE_CHAT_CONSECUTIVE_COOLDOWN_SECONDS` | 连续主动发言 ≥2 次后的冷却（秒） | `1800` |

## 稳定性、熔断与预算

| 变量 | 说明 | 默认 |
| :--- | :--- | :--- |
| `EVENT_PROCESS_TIMEOUT` | 单条消息处理超时（秒；超时视为卡死跳过） | `90` |
| `MAX_CONCURRENT_AI` | 同时处理的 AI/识图并发上限；**重启** | `3` |
| `AI_MAX_RETRIES` | 单次逻辑 AI 操作最大重试次数（每次尝试单独过预算闸门） | `3` |
| `AI_CIRCUIT_BREAKER_FAILURES` / `AI_CIRCUIT_BREAKER_PAUSE_SECONDS` | Provider 级熔断阈值 / 冷却（4xx 不计入） | `10` / `60` |
| `GROUP_CIRCUIT_BREAKER_FAILURES` / `GROUP_CIRCUIT_BREAKER_PAUSE_SECONDS` | 群级熔断阈值 / 冷却 | `5` / `30` |
| `GROUP_CIRCUIT_BREAKER_MAX_GROUPS` / `GROUP_CIRCUIT_BREAKER_TTL_SECONDS` | 群级熔断器容量上限 / 空闲 TTL（秒）；容量项**重启** | `1000` / `604800` |
| `DAILY_AI_CALL_BUDGET` / `GROUP_DAILY_AI_CALL_BUDGET` | 全局 / 每群每日 AI 调用上限（0=不限） | `1000` / `300` |
| `USER_AI_CALL_MIN_INTERVAL` | 同一用户两次 AI 回复最小间隔（秒，0=不限） | `10` |
| `BUDGET_EXHAUSTED_NOTICE` | 额度用尽时在群里提示一句（每天每群一次） | `true` |
| `CONTEXT_BACKUP_PATH` / `CONTEXT_BACKUP_INTERVAL` | 上下文周期备份库（SQLite）/ 间隔（秒）；路径**重启** | `./data/context_backup.db` / `60` |
| `LOG_LEVEL` / `LOG_FORMAT` | 日志级别 / 格式（`text` 人类可读、`json` JSON lines 含 `trace_id`/`event`）；**重启** | `INFO` / `text` |

## 记忆与知识

| 变量 | 说明 | 默认 |
| :--- | :--- | :--- |
| `MEMORY_ENABLED` | 长期记忆总开关（关=不读/写；短期 Context 不受影响） | `true` |
| `MEMORY_PATH` | 记忆库（SQLite；旧 `memory.json` 自动迁移）；**重启** | `./data/memory.db` |
| `MEMORY_TTL_DAYS` / `MODEL_MEMORY_TTL_DAYS` | 用户原话 / AI 推断记忆保留天数（0=永久） | `0` / `30` |
| `MEMORY_DISABLED_GROUPS` | 完全禁止写入记忆的群号（逗号分隔） | 空 |
| `AUDIT_LOG_PATH` | 记忆审计日志；**重启** | `./data/audit.log` |
| `AUDIT_LOG_MAX_MB` | 审计日志轮转上限（MB；0=不轮转） | `0` |
| `MEME_LEARNING_ENABLED` | 群聊梗知识每日总结任务总开关 | `false` |
| `MEME_KNOWLEDGE_DB_PATH` | 梗知识库（SQLite，按群隔离）；**重启** | `./data/knowledge.db` |
| `MEME_SUMMARY_INTERVAL_HOURS` | 总结周期（小时） | `24` |
| `MAX_GROUP_MEMES` / `MEME_MAX_SUMMARY_CANDIDATES` | 每群知识条数上限 / 单群单轮候选梗上限 | `500` / `20` |
| `MEME_BUFFER_PER_GROUP` | 每群消息缓冲上限（条）；**重启** | `1000` |
| `MEME_MAX_GROUPS_PER_RUN` / `MEME_MIN_MESSAGES_PER_SUMMARY` | 单轮最多处理群数 / 少于该消息数不总结 | `20` / `10` |

## 花语记忆（BlossomMemory，默认全关）

> 总开关 OFF = 零模型资源（不加载 embedding / reranker / 向量库）；子开关只在总开关 ON 时生效，各自默认关。
> 开启子链路但未配模型/地址 → 启动 fail-fast。

| 变量 | 说明 | 默认 |
| :--- | :--- | :--- |
| `BLOSSOM_MEMORY_ENABLED` | 总开关 | `false` |
| `BLOSSOM_MEMORY_EMBEDDING_ENABLED` / `BLOSSOM_MEMORY_RERANKER_ENABLED` / `BLOSSOM_MEMORY_EXTRACT_ENABLED` / `BLOSSOM_MEMORY_RETRIEVAL_ENABLED` | 向量模型 / 重排序 / 自动提取 / 长期检索 四子开关 | 全 `false` |
| `BLOSSOM_MEMORY_EMBEDDING_MODEL` / `BLOSSOM_MEMORY_EMBEDDING_API_URL` / `BLOSSOM_MEMORY_EMBEDDING_API_KEY` | Embedding（OpenAI-compatible） | 空 |
| `BLOSSOM_MEMORY_RERANKER_MODEL` / `BLOSSOM_MEMORY_RERANKER_API_URL` / `BLOSSOM_MEMORY_RERANKER_API_KEY` | Reranker | 空 |
| `BLOSSOM_MEMORY_VECTOR_DIMENSION` | 向量维度 | `1024` |
| `BLOSSOM_MEMORY_RETRIEVAL_TOP_K` / `BLOSSOM_MEMORY_RERANK_TOP_K` | 检索 / 重排 Top K | `5` / `3` |
| `BLOSSOM_MEMORY_SIMILARITY_THRESHOLD` | 相似度阈值 | `0.6` |
| `BLOSSOM_MEMORY_MAX_ENTRIES` | 每组语义记忆条目上限（超限清理最旧） | `2000` |
| `BLOSSOM_MEMORY_TTL_DAYS` | 语义记忆 TTL（天，0=永久） | `90` |
| `BLOSSOM_MEMORY_DAILY_EXTRACT_LIMIT` | 每日自动提取上限（0=不提取） | `20` |

## MCP 工具

| 变量 | 说明 | 默认 |
| :--- | :--- | :--- |
| `MCP_ENABLED` | 总开关（`true` 时必须配好 server，否则启动失败，不静默降级） | `false` |
| `MCP_SERVER_URL` / `MCP_SERVER_NAME` | 单 server 地址 / 名称（`MCP_SERVERS` 为空时回退使用）；名称**重启** | 空 / `mcp` |
| `MCP_SERVERS` | 多 server JSON 数组：`[{"name","url","allowed_tools"?,"timeout"?,"enabled"?,"auth"?}]`；name 唯一且合法、url 过 SSRF 校验、`auth` 非法（未知 type / 缺字段 / header 注入）**启动即报错**；**重启** | 空 |
| `MCP_TIMEOUT` / `MCP_MAX_TOOL_CALLS` | 单次调用超时（秒）/ 单轮工具调用次数上限 | `15` / `5` |
| `MCP_ALLOWED_TOOLS` | 工具 allowlist（逗号分隔；空=放行所有工具） | 空 |
| `MCP_ALLOWED_HOSTS` | 显式放行的本地/内网主机白名单（仅这些地址可绕过回环/私网拒绝）；**重启** | 空 |
| `MCP_CIRCUIT_FAILURES` / `MCP_CIRCUIT_PAUSE_SECONDS` | MCP 独立熔断阈值 / 冷却（每 server 各自独立） | `5` / `60` |
| `MCP_AUTH_TYPE` / `MCP_AUTH_TOKEN` | 单 server 认证方式（`none`/`bearer`/`api_key`/`header`/`basic`）与 token（`MCP_SERVERS` 为空时生效）；凭据不进日志/错误/SDK 返回值 | 空 |
| `MCP_AUTH_HEADER` / `MCP_AUTH_USERNAME` / `MCP_AUTH_PASSWORD` | api_key 的自定义 header 名（缺省 `X-API-Key`）/ basic 的用户名与密码 | 空 |

## 网页搜索

| 变量 | 说明 | 默认 |
| :--- | :--- | :--- |
| `AI_SEARCH_ENABLED` | AI 自主搜索工具总开关（Web UI「自动化」页统一管理） | `false` |
| `SEARCH_ENGINES` | 启用引擎与回退顺序（逗号分隔；可选 `ddg` / `ddg-lite` / `bing` / `searxng` / `deepseek-native`） | `ddg,bing,searxng,ddg-lite` |
| `SEARCH_PAID_ENABLED` | **付费搜索总开关**。`false` 时 `deepseek-native` 从执行链彻底剔除，即使显式写进 `SEARCH_ENGINES` 也不用 | `true` |
| `SEARCH_DEEPSEEK_PRIORITY` | 付费开关允许时，是否把可用的原生搜索自动排到链首 | `true` |
| `SEARCH_DEEPSEEK_BASE_URL` | DeepSeek 原生搜索端点（Anthropic 兼容） | `https://api.deepseek.com/anthropic/v1` |
| `SEARCH_DEEPSEEK_MODEL` | 原生搜索用的模型名 | `deepseek-v4-flash` |
| `SEARCH_DEEPSEEK_API_KEY` | 搜索专用 Key；留空则复用 `DEEPSEEK_API_KEY`。后台脱敏显示，可清除以恢复复用 | 空 |
| `SEARCH_DEEPSEEK_MAX_USES` | 每个模型回合允许调用服务端搜索的次数（1–10） | `3` |
| `SEARCH_MAX_RESULTS` / `SEARCH_TIMEOUT` | 默认结果条数（1–10）/ 单引擎超时（秒） | `5` / `10` |
| `SEARCH_CACHE_TTL` / `SEARCH_SAFE_SEARCH` | 结果缓存分钟数（0=禁用，最大 5）/ 安全搜索 `off`/`moderate`/`strict` | `5` / `off` |
| `SEARCH_BLOCKED_DOMAINS` | 结果域名黑名单（逗号分隔，命中直接丢弃） | 空 |
| `SEARCH_SEARXNG_INSTANCES` | SearXNG 公共实例列表（逗号或换行分隔；留空=内置 6 个） | 空 |
| `SEARCH_FETCH_MAX_CHARS` | `web_fetch` 正文截断字数（1000–8000） | `2000` |
| `SEARCH_PROOF_REQUIRED` | 要求搜索结果附来源 URL（开=模型必须引用来源；关=仅提示） | `true` |

全部热更新。两个付费相关开关的区别、原生搜索的实现原理与成本，见 [网页搜索](../features/search.md)。
## Web UI

| 变量 | 说明 | 默认 |
| :--- | :--- | :--- |
| `WEB_UI_ENABLED` | 管理后台开关（只监听配置的 host）；**重启** | `true` |
| `WEB_UI_HOST` / `WEB_UI_PORT` | 监听地址 / 端口（端口不能与 `WS_PORT` 相同，否则启动报错）；**重启** | `127.0.0.1` / `8080` |
| `WEB_UI_ALLOW_LAN` | `true` 时改绑 `0.0.0.0`（局域网/公网可访问，启动日志输出安全警告）；**重启** | `false` |
| `WEB_UI_TOKEN_TTL_SECONDS` | 登录 token 有效期（秒，区间 60~604800） | `3600` |
| `WEB_UI_USERNAME` / `WEB_UI_PASSWORD` | 初始管理账号；**不在 SCHEMA/配置表单中**——由 `/panel/register` 注册页管理，密码只存 scrypt 哈希 | `admin` / 空 |

- 访问：`http://127.0.0.1:8080/panel`（v3.0 起按「工作台 → 软件 → 账号 → 页面」组织：工作台有总览 / 软件与账号 / 插件应用 / 外观 / 日志 / 用户状态，每个账号另有独立工作区，含 v4.1 的洞察与媒体库；全部零 JavaScript 服务端渲染，见 [Web UI](../features/web-ui.md)）。
- **Bootstrap Lock**：`WEB_UI_PASSWORD` 允许为空（= UNINITIALIZED，此时拒绝一切登录），公开注册页是创建**第一个**管理员的唯一入口；
  系统一旦初始化（`.env` 或 `settings.db` 已有凭据）注册**永久关闭**，改账号走登录态「用户状态」页（需当前密码），
  注销 = 显式重置回 UNINITIALIZED 才能重新注册。详见 [security.md](../reference/security.md)、[web-ui.md](../features/web-ui.md)。

## 插件系统

| 变量 | 说明 | 默认 |
| :--- | :--- | :--- |
| `PLUGIN_DIR` | 插件目录（扫描其中 `*/manifest.json` 自动发现；发现 ≠ 执行，默认禁用）；**重启** | `./plugins` |
| `PLUGIN_PROTECTION` | 保护级别 `normal` / `relaxed` / `unsafe`（只影响运行时资源限制；**任何级别都不豁免** manifest 校验/管理员权限/进程隔离/日志/崩溃保护/权限强制） | `normal` |
| `PLUGIN_MAX_COUNT` | 注册表插件总数上限；**重启** | `100` |
| `PLUGIN_URL_MAX_BYTES` / `PLUGIN_URL_TIMEOUT` | URL 下载插件包大小上限（字节）/ 超时（秒） | `5242880` / `15` |
| `PLUGIN_ZIP_MAX_UNZIPPED_BYTES` / `PLUGIN_ZIP_MAX_FILES` | ZIP 解压后总大小上限（防 Zip Bomb）/ 包内文件数上限 | `52428800` / `200` |
| `PLUGIN_LEGACY_CALL_TIMEOUT` / `PLUGIN_LEGACY_CALL_TIMEOUT_MAX` | 旧通道（`plugin_call` / `event` / `service`）单次投递默认超时 / 上限（秒） | `3` / `30` |

支持 Python（`plugin.py`）、Node（`index.js`/`package.json`）、任意语言（exec，stdin/stdout JSON-Lines）与 JSON 声明式（`runtime=json`，无代码执行）；
运行在独立子进程，崩溃/超时被隔离标记 `crashed`。详见 [plugin-developer-guide.md](../plugins/plugin-developer-guide.md)。

## 表情包、文件解析与资源限制

| 变量 | 说明 | 默认 |
| :--- | :--- | :--- |
| `STICKER_DIR` / `STICKER_ENABLED` | 表情包目录（**空=禁用**）/ 功能开关；目录**重启** | 空 / `false` |
| `STICKER_DB_PATH` / `STICKER_COOLDOWN` / `STICKER_MAX_LIST` | Vision 索引缓存库（**重启**）/ 每群冷却（秒）/ 提供模型描述上限 | `./data/stickers.db` / `60` / `30` |
| `MAX_FILE_TEXT_CHARS` / `MAX_FILE_DOWNLOAD_BYTES` | 文件解析提取文本上限（字符）/ 下载解码字节上限 | `8000` / `2097152` |
| `MAX_PDF_PAGES` / `MAX_EXCEL_CELLS` / `MAX_CSV_ROWS` | PDF 页数 / Excel 单元格 / CSV 行数上限 | `100` / `50000` / `10000` |
| `MAX_IMAGES_PER_MESSAGE` | 单条消息最多识图张数 | `10` |
| `MAX_FORWARD_DEPTH` / `MAX_FORWARD_MESSAGES` / `MAX_FORWARD_NODES` / `MAX_FORWARD_FETCHES` | 转发展开深度 / 消息总数 / 遍历节点数 / 单条消息拉取次数四重上限 | `5` / `100` / `500` / `20` |
| `MAX_IMAGE_DOWNLOAD_BYTES` / `IMAGE_DOWNLOAD_MAX_REDIRECTS` | 单张图片下载上限（字节）/ 重定向次数 | `10485760` / `3` |
| `IMAGE_ALLOWED_HOSTS` | 图片主机白名单（空=放行所有 http/https，设置后只放行白名单 + NapCat 本地 loopback） | 空 |
| `ARCHIVE_ENABLED` / `ARCHIVE_BASE_DIR` | 消息存档开关（默认关，隐私优先）/ 存档目录（**重启**） | `false` / `./data/archive` |
| `ARCHIVE_RETENTION_DAYS` / `ARCHIVE_MAX_SIZE_MB` | 存档保留天数（0=永久）/ 每群目录大小上限 MB（0=不限） | `0` / `0` |

> 表情包索引：首次扫描用视觉模型生成描述并按文件内容哈希缓存（存 `STICKER_DB_PATH`）；重启复用缓存不重复调 API；
> 文件被替换（同名不同内容）重新分析；Vision 失败记 failed 状态，**24 小时**后才允许自动重试（绝不每条消息重试）。

## 白名单、人格与数据路径

| 变量 | 说明 | 默认 |
| :--- | :--- | :--- |
| `ALLOWED_GROUP_IDS` | 允许群号白名单（空=所有群） | 空 |
| `ADMIN_QQ_IDS` | 管理员 QQ（可执行 `/memory_clear` `/memory_dump` 等） | 空 |
| `PERSONA_DEFAULT` | 默认（兜底）人格 id（内置 `flowerie` / `atri` / `isla`） | `flowerie` |
| `MAX_PERSONA_PROMPT_LENGTH` / `PERSONA_MAX_COUNT` | 单个人格 system_prompt 最大长度（字，**重启**）/ 自定义人格总数上限（内置不计） | `8000` / `200` |
| `ADMIN_RESPONSE_RULES` | 管理员补充发言规则（textarea，每行一条；优先级：安全策略 > 人格 > 人格内置规则 > 本条）；Web UI **人格页**编辑 | 4 条内置 |
| `GROUP_NICKNAMES_PATH` | 群特色昵称存储（Web UI「群昵称」页；留空恢复默认）；**重启** | `./data/nicknames.json` |
| `GROUP_STYLE_RULES_PATH` | 群专属发言规则存储（优先级：群专属 > 管理员补充 > 内置默认）；**重启** | `./data/style_rules.json` |
| `SETTINGS_DB_PATH` | 设置库（自定义 Prompt / Web UI 可编辑配置 / 人格 / webui_prefs）；**重启，谨慎修改** | `./data/settings.db` |
| `FLOWERIE_DATA_DIR` | 数据目录根（由启动环境管理，面板只读）；**重启** | 空 |
| `STORAGE_BACKEND` / `DATABASE_URL` | 存储后端 `sqlite` / `postgres`；PG 必填连接串 | `sqlite` / 空 |

## 功能总开关（都是一次性关停对应副作用的真实门控）

| 键 | 默认 | 关掉后 |
| --- | --- | --- |
| `AI_ENABLED` | `true` | 不执行 AI 回复 / Provider 请求 |
| `MEMORY_ENABLED` | `true` | 不读/写长期记忆（短期 Context 不受影响） |
| `PROACTIVE_CHAT_ENABLED` | `true` | 主动聊天循环停止 |
| `REPEAT_ENABLED` | `true` | 复读检测停止 |
| `ANTI_SPAM_ENABLED` | `true` | 防刷/冷却停止 |
| `POKE_REPLY_ENABLED` | `true` | 不回应戳一戳 |
| `ARCHIVE_ENABLED` | `false` | （默认关）不写消息存档 |
| `STICKER_ENABLED` | `false` | （默认关）不发表情包 |
| `MCP_ENABLED` | `false` | （默认关）不调用外部工具 |
| `MEME_LEARNING_ENABLED` | `false` | （默认关）不做每日梗总结 |
| `SPLIT_REPLY_ENABLED` | `true` | 不拆分，短回复整条发送 |
| `BLOSSOM_MEMORY_ENABLED` | `false` | （默认关）零模型资源 |

## 配置库扩展键（business.* / memory.cleanup_*）

以下键不来自 `.env` / `Settings`，存放在配置库（`data/config_store.db`），由 Web UI 或 ConfigStore 读写；完整索引与校验规则见 [CONFIG_REFERENCE.md](../3.0/CONFIG_REFERENCE.md)。

| 键 | 默认 | 说明 |
| :--- | :--- | :--- |
| `business.enabled` | `false` | 由新版业务接管消息（默认关；可按账号单独打开） |
| `business.inbox_retention_days` | `30` | 业务收件保留天数（0=永久；清理只删该账号的过期会话/消息） |
| `business.auto_reply_policy` | `off` | 自动答复范围：`off` 关 / `allowed_only` 仅允许清单会话 / `all` 全部 |
| `memory.cleanup_enabled` | `false` | 记忆自动清理开关（默认关=永久保留；开启后达到条数上限按周期清理） |
| `memory.cleanup_max_notes` | `50` | 触发清理的条数上限（单用户单群维度，含历史版本） |
| `memory.cleanup_keep` | `25` | 清理后保留的最近条数（不足上限不触发；优先保留 current） |
| `memory.cleanup_period` | `monthly` | 清理周期：`daily` / `monthly`（每月 1 日）/ `yearly`（每年 1 月 1 日） |
| `memory.cleanup_time` | `03:00` | 清理执行时刻（HH:MM 24 小时制） |

## 存储后端扩展（SQLite 默认 / PostgreSQL 可选）

- 业务只依赖 Repository 接口；`STORAGE_BACKEND=postgres` 时用 `Postgres*Repository` 平行实现（psycopg 软依赖，需自备 PG）。
- 迁移工具（幂等、失败安全——源库不动）：
  `python -m src.services.storage_migrate --sqlite ./data/memory.db --postgres <DSN> [--blossom ./data/blossom_memory.db]`

## 启动校验与重启清单

启动即校验（`validate_config`，不通过直接退出）：`DEEPSEEK_API_KEY` 非占位、`BOT_QQ>0`、
`WS_PORT`/`WEB_UI_PORT` 在 1~65535 且**两者不相同**、`NIGHT_SILENCE` `0<=start<end<=24`、
`MAX_CONCURRENT_AI>=1`、主动发言概率均为 0~1 有限数且 `MIN<=MAX`、`1<=ACTIVE_CHAT_INTERVAL_MIN<=MAX<=3600`、
`PLUGIN_PROTECTION` 三选一、`NAPCAT_WS_MODE` `reverse|forward`（forward 必须给合法 `ws://`/`wss://` URL）、
`NAPCAT_WS_AUTH_MODE` `header|query`、`STORAGE_BACKEND` `sqlite|postgres`（postgres 必须给 `DATABASE_URL`）、
`MCP_ENABLED=true` 必须有可用 server（URL 过 SSRF 校验、name 唯一、工具名合法）、`BLOSSOM_*` 子链路开启必须配齐模型与地址。

需要**重启**生效的项（`SCHEMA` 中 `hot_reload=false`，共 39 项）：
`BOT_QQ`、`QQ_PROTOCOL`、`MILKY_API_BASE`、`MILKY_EVENT_URL`、`MILKY_ACCESS_TOKEN`、`GROUP_STYLE_RULES_PATH`、
`GROUP_NICKNAMES_PATH`、`MAX_CUSTOM_PROMPT_LENGTH`、`WS_HOST`、`WS_PORT`、`HTTP_API_BASE`、`WS_TOKEN`、
`NAPCAT_WS_MODE`、`NAPCAT_WS_URL`、`NAPCAT_ACCESS_TOKEN`、`NAPCAT_WS_AUTH_MODE`、`MAX_CONCURRENT_AI`、
`GROUP_CIRCUIT_BREAKER_MAX_GROUPS`、`CONTEXT_BACKUP_PATH`、`MEMORY_PATH`、`AUDIT_LOG_PATH`、`STICKER_DIR`、
`STICKER_DB_PATH`、`MCP_SERVER_NAME`、`MCP_SERVERS`、`MCP_ALLOWED_HOSTS`、`WEB_UI_ENABLED`、`WEB_UI_HOST`、
`WEB_UI_ALLOW_LAN`、`WEB_UI_PORT`、`LOG_LEVEL`、`LOG_FORMAT`、`ARCHIVE_BASE_DIR`、`SETTINGS_DB_PATH`、
`MAX_PERSONA_PROMPT_LENGTH`、`PLUGIN_DIR`、`PLUGIN_MAX_COUNT`、`MEME_KNOWLEDGE_DB_PATH`、`MEME_BUFFER_PER_GROUP`。


## 接入本机自建模型（v2.7.0）

Web UI「配置 → AI」与 `.env` 都支持；下面两种填法二选一（关键在地址必须是 loopback）：

```bash
# 例 1：Ollama（默认 11434，OpenAI 兼容路径 /v1）
DEEPSEEK_API_URL=http://127.0.0.1:11434/v1/chat/completions
DEEPSEEK_MODEL=qwen2.5:7b
DEEPSEEK_API_KEY=

# 例 2：vLLM / llama.cpp server（OpenAI 兼容）
DEEPSEEK_API_URL=http://127.0.0.1:8000/v1/chat/completions
DEEPSEEK_MODEL=your-local-model
DEEPSEEK_API_KEY=
```

要点：

- 只有 `127.0.0.1` / `localhost` / `[::1]` 算回环；局域网地址（`192.168.x.x`、`10.x`）**不算**，
  仍要求密钥——局域网服务通常设了密码。
- 分句回复由本地规则完成，不依赖服务端流式/SSE；Ollama / vLLM / llama.cpp 均可直接使用。
- 视觉识图 / 引战检测 / 花语记忆（向量、重排）各有独立地址配置，留空会**回退用对话模型的
  地址与密钥**——本机部署通常只需配对话模型一处。
- 服务没起来时启动校验仍会失败（那是连不通，不是密钥问题），按日志查端口。
- Web UI 的「用户状态」页会把这类模型显示为「本机回环 · 免密钥」，不会误报「未配置 Key」。

> 相关文档：[security.md](../reference/security.md)（安全边界）、[web-ui.md](../features/web-ui.md)（面板细节）、
> [client-profiles.md](../reference/client-profiles.md)（`CLIENT_PROFILE` 取值）、[memory.md](../features/memory.md)（记忆体系）、
> [mcp.md](../features/mcp.md)（MCP 配置示例）、[plugin-developer-guide.md](../plugins/plugin-developer-guide.md)（插件开发）。

---

## 每日群聊摘要（长期挂机不重启）

花璃的群上下文是固定容量的（`CONTEXT_SIZE`，默认 300 条）——以前超过就被
静默丢弃，挂机几天后早期的群聊记忆就彻底没了。开启每日摘要后，花璃每天
凌晨把当天的对话压缩成一份**滚动摘要**，连续运行几个月也能记住群里
约过什么、谁和谁什么关系、花璃自己翻过什么车。

设计移植自 DeepSeek Harness 的会话压缩模块（compaction）：

- **嵌套合并**：新摘要会把旧摘要作为 PRIOR checkpoint merge 进来，而不是
  堆叠——上下文里永远只有一份摘要
- **既定背景**：模型被要求把摘要当背景、不复述，所以花璃不会"背课文"
- **收敛检查**：摘要比原文还长就拒写，防止越压越胖
- 摘要落在三处：内存上下文（重启可从 SQLite 恢复）、摘要库、
  txt 文件（`DIGEST_EXPORT_DIR`，可以直接打开看）

### 开启

```ini
DIGEST_ENABLED=true
DIGEST_DB_PATH=./data/digest.db    # 摘要持久化库（checkpoint / last_date；需重启）
DIGEST_AT_HOUR=0            # 本地时区触发时刻（0 = 00:00）
DIGEST_AT_MINUTE=0
DIGEST_TIMEZONE=Asia/Shanghai
DIGEST_MIN_MESSAGES=10      # 缓冲不足该条数的安静群跳过
DIGEST_MAX_CHARS=400000     # 单群喂给摘要的字符上限
DIGEST_BUFFER_PER_GROUP=12000   # 每群消息缓冲上限（条；需重启）
DIGEST_MAX_GROUPS_PER_RUN=20    # 单轮最多处理群数
DIGEST_EXPORT_DIR=./data/digests   # 留空则只存库不导出 txt
```

### 行为边界

- 默认**关**，不开就是以前的完全行为；开了也只影响摘要与文本输出
- 安静的群（一天不足 `DIGEST_MIN_MESSAGES` 条，默认 10）**自动跳过**，不烧额度
- 摘要调用计入共享 AI 预算（`DAILY_AI_CALL_BUDGET`），不会绕过三层预算
- 摘要失败保留当天缓冲，下一轮重试
- 摘要条目是独立的 checkpoint，不挤占主动聊天的近 5 条概率窗口
- 摘要数据源 `DIGEST_SOURCE`：`buffer`（默认，内存缓冲）/ `archive`（隐私存档 txt，需开 `ARCHIVE_ENABLED`；存档无料时自动回落 buffer）

> 相关：[memory.md](../features/memory.md)（记忆体系——摘要属于会话内连续性，
> 花语记忆属于跨会话人格记忆，二者互补）。

## 群友画像（PROFILE_*，默认关）

每日摘要跑完后，花璃会用**同一段当天对话**多跑一次结构化提炼，给每位当天有表现的群友建立/更新一份长期画像：**性格 / 喜好 / 个人生活 / 特点**。之后每次群聊，最近活跃成员的画像块会注入对话上下文（不可信数据区，优先级低于安全规则），让花璃记得「谁喜欢什么、谁是什么性格」。

与记忆体系的关系（三层记忆互补）：

- 记忆库（`/memory`）：按用户的事实便签，对话中即兴抽取，短文本
- 花语记忆（BlossomMemory）：按群的语义向量检索
- **群友画像：按群的结构化人物档案，每日集中提炼，merge 语义更新**

### 开启

```ini
PROFILE_ENABLED=true
PROFILE_DB_PATH=./data/profiles.db   # 画像持久化库（按群×用户隔离）
PROFILE_MAX_TOKENS=2048              # 画像提取输出上限
PROFILE_MAX_MEMBERS=8                # 注入对话的活跃成员画像上限
PROFILE_SECTION_TTL_DAYS=30          # 单字段多少天没更新就淘汰（0=永久保留）
```

### 行为边界

- 默认**关**，不开就是以前的完全行为；需 `DIGEST_ENABLED=true` 才会自动提炼（画像提取挂在每日摘要成功之后，复用当天文本）
- **merge 语义**：新提到的字段覆盖旧字段，没提到的保留；超过 `PROFILE_SECTION_TTL_DAYS` 没更新的字段自动淘汰（过时就不再当作画像）
- **安全闸门**：提取来源是模型输出（不可信数据），落库前每个字段都过清洗（QQ 号 / 注入句式 / 指令关键词 / 换行 / 超长一律拒收）；注入对话时再清洗一次（兜底手工改库的脏数据）
- 画像失败（AI 故障 / JSON 解析失败）**不影响摘要主流程**
- 管理面：Web UI「群友画像」页按群查看 / 手工修正 / 删除；群内 `/profile` 查看花璃对自己的画像

## 私聊（PRIVATE_CHAT_*，v2.14.0）

让花璃在私聊里也能聊天，并且**按 QQ 号完全隔离**：每个人独立的上下文、记忆、人格解析、AI 预算与冷却，互不可见。默认关闭（防止陌生人私聊烧额度）。

```ini
PRIVATE_CHAT_ENABLED=false            # 私聊总开关
PRIVATE_CHAT_ALLOWED_QQS=             # 允许私聊的 QQ（逗号分隔；留空=只允许 ADMIN_QQ_IDS）
PRIVATE_CHAT_ALLOW_STRANGERS=false    # 是否允许临时会话/陌生人
PRIVATE_CHAT_COOLDOWN_SECONDS=3       # 同一人冷却（秒）
PRIVATE_CHAT_CONTEXT_SIZE=40          # 注入的历史条数
PRIVATE_CHAT_MEMORY_ENABLED=true      # 私聊记忆（与群聊记忆分开存）
```

### 隔离实现（为什么不会串号）

- 私聊用**虚拟会话 key = -QQ号** 作为上下文/记忆/预算的键；QQ 群号恒为正，永不冲突
- 回复走 `send_private_message`，但记忆/上下文/预算记账都用虚拟 key
- 命令同样可用（`/help` `/memory` `/forget` `/profile`），回复自动走私聊通道；群管理指令在私聊里明确拒绝
- AI 能力与群聊一致：识图、内置工具（QQ空间/记忆）、人格、花语记忆不受影响

### 行为边界

- 默认关；名单为空时只允许 `ADMIN_QQ_IDS`，不会有人人可私聊的意外
- 临时会话/陌生人默认拒绝（`PRIVATE_CHAT_ALLOW_STRANGERS` 才放行）
- 冷却按用户独立；AI 预算沿用群级/全局闸门（虚拟 key 独立计数）
- Web UI「私聊」页：开关状态、允许名单编辑、每人记忆条数与清空

## 群管理控制台 / QQ空间（ADMIN_* / QZONE_*，v2.10.0）

Web UI 两个专属页签的开关与默认值。**两者默认开启**，不需要在 `.env` 里写任何东西；
想关掉或改默认权限时再显式配置：

```ini
ADMIN_CONSOLE_ENABLED=true           # 群管理控制台开关（关=「群管理」页提示不可用；SDK 直接调用不受限）
ADMIN_COMMANDS_ENABLED=true          # 群内管理指令开关（/admin /mute /unmute；关=指令不响应）
ADMIN_ROLE_CACHE_SECONDS=60          # Bot/成员角色查询缓存秒数（0=不缓存）
QZONE_ENABLED=true                   # QQ空间功能开关（关=「QQ空间」页提示不可用）
QZONE_DEFAULT_UGC_RIGHT=1            # 默认查看权限：1 所有人 / 4 好友 / 16 部分好友 / 64 仅自己 / 128 部分好友不可见
QZONE_HISTORY_PATH=./data/qzone_history.json  # 本机发布历史（tid/摘要/权限/时间）
QZONE_MAX_HISTORY=100                # 历史最大条数（超出淘汰最旧）
```

### 行为边界

- **图片/头像来源**：本地绝对路径（`/sdcard/a.jpg`、`~/a.jpg`）自动归一化成 `file://` URI
  再交协议端（NapCat 上传器只认 URI）；相对路径明确报错。`http(s)://` 与 `base64://` 原样支持
- QQ空间是 **NapCat 扩展动作**（`send_qzone_msg` / `delete_qzone_msg`）：Lagrange / Milky 上返回
  「明确不支持」，不会静默失败
- 群管理控制台操作与 SDK `set_group_admin` 等走同一套 Adapter 能力接口；页面只做参数校验与结果回显
- 面板操作结果就地回显，失败不抛异常（管理操作不能打崩面板）

### 群内管理指令（/admin /mute /unmute）

花璃会**先自检自己的管理员权限**再动手，避免“喊了没反应”：

```ini
/admin                     # 查看花璃和你在本群的权限（群主/管理员/普通成员）
/mute 123456 10m           # 禁言 10 分钟（单位：s/m/h/d，不写单位=秒）
/unmute 123456             # 解除禁言
```

- 发起人必须是**群主/管理员**（或 `ADMIN_QQ_IDS` 白名单）；花璃自己也必须是管理员，否则直接给出原因
- 时长上限 30 天（OneBot 限制）；`/mute 123456` 不写时长默认 10 分钟
- 角色查询有 `ADMIN_ROLE_CACHE_SECONDS`（默认 60s）缓存，不会每次刷平台接口
- 这条链路不经过 LLM：指令由 `CommandHandler` 直接处理，无注入面

## AI 自主工具层（v2.12.0；v2.17.0 扩展，默认全关）

让模型像真人一样自己动手：模型在一轮对话里可以调用内置工具（与 MCP 工具同一形状），
每个工具都有开关 + 权限护栏 + 配额，默认全部关闭。Web UI「自动化」页统一管理全部开关。

```ini
AI_QZONE_ENABLED=false               # 允许 AI 自己发/删 QQ空间说说
AI_QZONE_MAX_PER_DAY=1               # 每天最多发几条（0=不限）
AI_QZONE_AUTO_ENABLED=false          # 定时自己发动态（后台任务，间隔见下）
AI_QZONE_AUTO_INTERVAL_HOURS=24
AI_ADMIN_ENABLED=false               # 允许 AI 自主禁言/解禁（仍需群主/管理员指使）
AI_STICKER_ENABLED=false             # 允许 AI 搜索/发送表情包（受群级冷却约束）
AI_MEMORY_ENABLED=false              # 允许 AI 主动读取当前用户的群记忆
AI_SEARCH_ENABLED=false              # 允许 AI 自主搜索网页 / 抓网页正文
AI_GROUP_INFO_ENABLED=false          # 允许 AI 查看群成员名单
AI_PROFILES_ENABLED=false            # 允许 AI 读群友画像
AI_KNOWLEDGE_ENABLED=false           # 允许 AI 检索本群知识/梗
AI_POKE_ENABLED=false                # 允许 AI 戳一戳（不戳管理员/自己/Bot）
AI_TOOL_PROMPT=true                 # 给模型注入「工具怎么用」（关=只靠工具 schema）
QZONE_IMAGE_DIR=./data/qzone_images  # 配图池：把图丢这里，AI 会识图后自己挑
QZONE_IMAGE_INDEX_PATH=./data/qzone_image_index.json  # 识图描述缓存
QZONE_IMAGE_MAX=50                   # 图片池上限
QZONE_IMAGE_DESCRIBE_LIMIT=12        # 单次列图最多识图几张（省视觉额度）
```

### 工具清单

| 工具 | 作用 | 护栏 |
| :--- | :--- | :--- |
| `qzone_list_images` | 列出配图池 + 每张图的识图描述 | 需 `AI_QZONE_ENABLED`；识图结果按 mtime 缓存 |
| `qzone_post` | 发说说（正文 + 自选配图 + 权限） | 每日额度、正文 ≤2000 字、图片必须来自配图池 |
| `qzone_delete` | 按 tid 删说说 | 同上 |
| `group_status` | 看 Bot 与自己的群权限 | 只读 |
| `group_mute` / `group_unmute` | 禁言/解禁 | 需 `AI_ADMIN_ENABLED`；**发起人必须是群主/管理员**，Bot 自己也要有管理权限；单次 ≤24h |
| `memory_recall` | 读当前用户在本群的长期记忆 | 只读、只限当前用户 |
| `web_search` / `web_fetch` | 搜实时信息 / 抓网页正文 | 需 `AI_SEARCH_ENABLED`；结果按不可信外部数据处理，详见 [网页搜索](../features/search.md) |
| `group_members` | 看当前群成员名单（昵称/角色） | 需 `AI_GROUP_INFO_ENABLED`；只读 |
| `member_profile` | 看某成员的群友画像 | 需 `AI_PROFILES_ENABLED`；只读，无画像直说 |
| `group_knowledge` | 检索本群知识/梗 | 需 `AI_KNOWLEDGE_ENABLED`；只读 |
| `sticker_search` / `sticker_send` | 搜索可用表情包 / 给当前群发一张表情包（纯图） | 需 `AI_STICKER_ENABLED`；受群级冷却限制 |
| `poke` | 戳一戳群成员 | 需 `AI_POKE_ENABLED`；**不戳管理员/不戳调用者/不戳 Bot**，身份实时校验 |

### 自主发动态（像真人一样活着）

`AI_QZONE_AUTO_ENABLED=true` 后，后台任务每 `AI_QZONE_AUTO_INTERVAL_HOURS` 小时：

1. 扫一遍配图池，用视觉模型生成/复用每张图的描述；
2. 取最近群聊做素材（只作素材，不复述）；
3. 让模型**自己决定**写什么、配哪几张图，必须输出 JSON `{content, images}`；
4. 走 `qzone_post` 同一套额度/校验后发布；解析不出 JSON 就**不发**（绝不猜内容）。

> 识图用的是现有 `VISION_*` 配置；没开识图时图片仍可发，但模型看不到图片内容，挑图只能靠文件名。
> 群管理工具只接受「当前群主/管理员」发起的会话——模型无法凭空对陌生人动手。

> AI 自主管理动作需显式开启 `AI_ADMIN_ENABLED`，且仍要求发起人是群主/管理员、Bot 具备管理权限；除 AI 工具外，管理动作还可走面板、群内命令与插件 `group_manage` 权限路径。

