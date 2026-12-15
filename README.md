# 花璃 · 多平台账号 × 跨语言插件平台

> **Flowerie v4.1.1**　[4.1 发行说明](docs/4.1/RELEASE.md) · [4.1 进度与未完成项](docs/4.1/PROGRESS.md) · [4.0 发布说明](docs/4.0/RELEASE.md) · [3.0 发行说明](docs/3.0/RELEASE_NOTES.md) · [文档中心](docs/README.md)
> 以下历史版本信息、旧截图及 3.x 交接说明保留供查阅。当前版本以发布说明为准。

<p align="center">
  <b>银发灰瞳的小恶魔系青梅竹马 · DeepSeek 驱动 · QQ / 微信 / Instagram / 飞书 / X</b>
</p>


<p align="center">
  <b>「戳我干嘛，再戳就不理你了哦」</b>
</p>

<div align="center">

[![GitHub Tag](https://img.shields.io/github/v/tag/lingcat521/Flowerie_bot)](https://github.com/lingcat521/Flowerie_bot) [![Build Flowerie_bot](https://github.com/lingcat521/Flowerie_bot/actions/workflows/compiler.yml/badge.svg)](https://github.com/lingcat521/Flowerie_bot/actions/workflows/compiler.yml)
[![Acceptance](https://github.com/lingcat521/Flowerie_bot/actions/workflows/acceptance.yml/badge.svg)](https://github.com/lingcat521/Flowerie_bot/actions/workflows/acceptance.yml)
[![Tests](https://img.shields.io/badge/tests-4586%20passed%20(CI%2C%20Python%203.14)-2ea043)](https://github.com/lingcat521/Flowerie_bot/actions/workflows/ci.yml)
[![Acceptance Tests](https://img.shields.io/badge/acceptance-37%2F37%20passed%20(CI)-2ea043)](https://github.com/lingcat521/Flowerie_bot/actions/workflows/acceptance.yml)

</div>

---
## 这是什么

**花璃（Flowerie）是一个以 QQ Bot 为起点、可同时接多个平台的跨语言插件平台**（当前版本 **v4.1.1**）。

- **多平台多账号（v3.0）**：软件（QQ / 微信 / Instagram / 飞书 / X）→ 账号 → 连接 → 会话
  四层身份；外部 ID 一律按不透明字符串处理（保留前导零与超长数字）；一个账号掉线不影响
  其他账号，消息沿原账号回复。配置库 `data/config_store.db` 接管大部分 `.env`：
  作用域取值（会话 > 账号 > 软件 > 全局 > 内置默认）+ 修订号 + 审计 + 脱敏导出。
- **插件平台是本体**：语言无关的 [Plugin Protocol v1](docs/reference/plugin-protocol.md)（JSON-Lines，任意语言可接入）+
  **五套官方 SDK**（Python / TypeScript / Go / Rust / Java，零第三方依赖，能力对齐）+
  [插件间通信](docs/plugins/plugin-communication.md)（`plugin.call/emit/on`，跨语言经 Core Router，权限/超时/取消/环保护/trace）+
  [Plugin WebUI](docs/plugins/plugin-webui-protocol.md)（插件自带管理页面，零 JavaScript）+
  [插件 WebUI SDK](docs/plugins/plugin-webui-sdk.md)（五语言统一组件式页面，插件只声明内容，宿主渲染 + 转义 + 表单校验）+
  [插件平台 API](docs/reference/plugin-platform-api.md)（25 个 action —— 画像 / 搜索 / 知识 / QQ空间 / 自动化 / 私聊 / 群管理 / 文档解析，全部经权限闸门）。
  受控运行时：独立子进程 + 权限批准 + 保护级别 + 资源上限；CI 里 **13 种语言**最小插件真编译真运行。
- **对话与记忆**：DeepSeek 或任意 OpenAI 兼容厂商驱动的人设对话；**按需记忆**（记忆目录 + 模型按 tag
  展开 `open_memory_tag`，高隐私记忆只在授权私聊可用）；**遗忘曲线**（半衰期 30 天 + 访问加成 +
  0.01 地板，只影响排序、不删除）；冲突按可信度 × 时间裁决；每日摘要、群友画像、人格、群聊梗知识、
  表情包三通道（标记选图 / 概率附随机图 / 工具自主发图，文本与图片永远分开发送）。
- **回复会先想一下（v4.1）**：三阶段决策（要不要回 → 怎么回 → 说多少）+ 追问去重；
  **「没回」也记一条轨迹**，后台能回答「它为什么没回」。
- **洞察与反馈（v4.1）**：WebUI 洞察页六分节 —— 记得的事 / 回不回 / 表情 / 谁和谁熟 / 常来的人 / 聊什么；
  表情按「被回 / 被赞 / 被嫌」加权；QQ 群体关系与情绪；IG 粉丝画像；X 提及聚类。
- **跨平台素材共享（v4.1）**：素材按内容哈希登记，共享只建引用；私密素材不能跨账号、不能进群。
- **零 JavaScript 的 Web 管理后台（v3.0 重排）**：按「工作台 → 软件 → 账号 → 页面」组织；
  桌面侧栏 + 手机底部导航，内联 SVG 图标；v4.1 新增洞察页与媒体库页；
  导航与通用文案支持 **12 种语言**（简中 / 繁中 / 英语 / 日语 / es / ru / ko / pt / fr / de / ar / th）。
- **QQ Bot 是原生场景**：开箱即用的群聊机器人 —— 识图、转发/卡片解析、主动聊天、冷却与预算；
  OneBot11 / Milky / OB12 接入。

## 功能

| 功能 | 说明 |
| :--- | :--- |
| 🏢 多平台账号工作台（v3.0） | 软件 / 账号 / 实现 / 连接 / 会话四层身份；内置 QQ、微信、Instagram、飞书、X，可加自定义软件；配置库 `data/config_store.db` 取代大部分 `.env`（作用域取值 + 修订号 + 审计 + 脱敏导出） |
| 🧠 按需记忆（v4.0） | 记忆目录 + 模型按 tag 展开 `open_memory_tag`；高隐私记忆只在授权私聊可用，群聊中不可引用 |
| 🔮 遗忘曲线（v4.1） | 半衰期 30 天 + 访问加成（+35%/次，上限 2.5 倍）+ 0.01 地板；冲突按可信度 × 时间裁决；**只排序不删除** |
| 🎯 回复决策（v4.1） | 三阶段轨迹 + 追问去重；「没回」也落一条；WebUI「回不回」页可查看与试算（不发送） |
| 📊 洞察（v4.1） | 六分节：记得的事 / 回不回 / 表情 / 谁和谁熟 / 常来的人 / 聊什么 |
| 😀 表情反馈（v4.1） | 被回复 / 被点赞 / 被嫌 / 忽略分别计数；负反馈权重高于正反馈；样本 < 5 次只作参考 |
| 🤝 QQ 群体关系与情绪（v4.1） | 回复 / @ / 引用 / 同话题记一次互动；情绪词典 + 程度副词（认不出情绪不计样本） |
| 📸 IG 粉丝画像 / 🐦 X 热点（v4.1） | 粉丝活跃时段与话题偏好；X 提及按共享词聚类，热度按不同帖子计（刷屏不涨热度） |
| ⏰ 会话事项提醒（v4.0） | 账号业务页创建带时间的事项，可单独勾选一次提醒；只发标题，不带联系人与备注；夜间静默、超期 12 小时跳过 |
| 🗂️ 媒体库（v4.1） | 上传登记（内容哈希）、共享到会话、撤销；私密素材门禁（不能跨账号、不能进群） |
| 🧩 插件应用（v3.0） | `flowerie.app.json` + `services.json` + 事务引擎（安装 / 升级 / 回退中断幂等）+ `tools/app_cli.py` |
| 🌏 12 种语言（v4.1） | 导航与通用文案：简中 / 繁中 / 英语 / 日语 / es-ES / ru-RU / ko-KR / pt-BR / fr-FR / de-DE / ar / th-TH；余 8 种未交付，i18n 门禁如实报错 |
| 💬 AI 对话 | DeepSeek 或任意 OpenAI 兼容厂商驱动，小恶魔系人设，@ 或群聊接话；**也支持本机自建模型**（Ollama / vLLM / llama.cpp / LM Studio，回环地址免填 Key、免发鉴权头） |
| 🌙 每日摘要 | 长期挂机不重启：每天凌晨把当天群聊压缩成滚动摘要（嵌套合并、既定背景、收敛检查），跨周/跨月连续记忆；`DIGEST_ENABLED` 默认关，摘要可导出 txt；`DIGEST_SOURCE` 可选隐私存档 txt 作数据源 |
| 🧑‍🤝‍🧑 群友画像 | 性格/喜好/个人生活/特点的长期记忆：每日摘要后自动提炼（merge 语义更新、字段级 TTL 淘汰），群聊时注入本群活跃成员画像；`PROFILE_ENABLED` 默认关，Web UI 画像页 + `/profile` 命令可查可改 |
| 🤖 AI 自主工具层（v2.12.0；v2.17.0 / v2.19.2 扩展，默认关） | 模型在对话中可自己调用内置工具：QQ空间（发/删/配图识图）· 群管理（禁言/解禁，发起人须群主/管理员）· 记忆读取 · 网页搜索 · 群成员名单 · 群友画像 · 群知识/梗 · 戳一戳（poke 护栏：不戳管理员/自己/Bot）· 表情包检索与发送（v2.19.2）；还能按 AI_QZONE_AUTO_INTERVAL_HOURS 定时自己发动态。全部开关默认关，Web UI「自动化」页统一管理 |
| 💬 私聊（v2.14.0） | 按 QQ 号完全隔离的私聊会话：独立上下文/记忆/人格/预算，AI 能力与群聊一致（识图/工具/记忆），命令同样可用；Web UI「私聊」页管理允许名单与每人记忆；默认关，留空名单=仅管理员可私聊 |
| 🛡️ 群内管理指令（v2.11.0） | 花璃先自检自己的群权限再动手：`/admin` 看双方权限、`/mute QQ号 [10m]` 禁言（s/m/h/d，上限 30 天）、`/unmute QQ号` 解禁；发起人须群主/管理员，权限不足直接说明原因；不经过 LLM |
| 👑 群管理控制台（v2.10.0） | Web UI「群管理」页 12 个操作：设/取消管理员、禁言/解除、踢人（可拒绝再加群）、改群名片、改群名、专属头衔、全员禁言、禁言列表、退群（群主可解散）；SDK `set_group_admin` 等 10 个 Bot 方法 + 插件 API 同步 |
| 🌏 QQ空间（v2.10.0） | Web UI「QQ空间」页：发表说说（正文 + 最多 9 图，本地绝对路径（自动转 file://）/ file:// / http(s):// / base64://；权限 1/4/16/64/128）、按 tid 删除、本机发布历史；SDK `qzone_publish` / `qzone_delete`；底层 NapCat 扩展动作 |
| 🧩 插件 WebUI SDK（v2.19.2） | 插件用 `webui.page()` 声明组件与表单，宿主渲染 HTML、跟随控制台主题、校验字段、显示错误；五种语言同一套结构（Python / TS / Go / Rust / Java），零 JavaScript 可操作，页面值全部服务端转义 |
| 🔌 插件平台 API（v2.19.2） | 25 个宿主能力 action：画像读写、网页搜索、群知识、人格/昵称解析、QQ空间、自动化状态与定时、私聊、群成员/禁言/踢人/改名片/头衔/全员禁言、文档解析；每项绑定权限，manifest 声明 + 管理员批准才生效 |
| 📄 文件解析（v2.19.2 开关化） | `FILE_PARSE_ENABLED` 总开关 + `FILE_PARSE_GROUP_UPLOAD_ENABLED` 群文件开关 + `FILE_PARSE_FORMATS` 格式白名单（txt/pdf/docx/xlsx/csv）；另有文本上限 / 下载字节 / PDF 页数 / Excel 单元格 / CSV 行数等预算 |
| 👁️ 识图 | 图片/表情包/转发内图片，视觉模型描述后自然回复（`VISION_ENABLED` 总开关可关闭）|
| 📦 转发/卡片解析 | 合并转发递归展开（含图片）、JSON 卡片 |
| 🧠 记忆库 | 按用户×群隔离，SQLite 持久化，自动去重，用户可查/删 |
| 🎭 人格系统（Persona） | 全局 / 群聊 / 自定义三级人格，内置花璃 + 亚托莉（ATRI）+ 艾拉（Isla）三套官方预设，Web UI 管理 |
| 💬 群聊梗知识（Meme） | 每群独立梗/黑话知识库，按消息命中注入，24h 批量总结 + MCP 辅助检索 |
| 🎭 自定义 Prompt | 全局 + 群聊两级人格补充（`/prompt` 命令，管理员可改） |
| 🎲 主动发言概率配置化 | `PROACTIVE_MESSAGE_*` 上下文随机回复概率 + `ACTIVE_CHAT_*` 主动聊天循环，全部可配置 |
| 🗣️ 发言规则 | 管理员补充规则（人格页，默认 4 行）+ 按群专属覆盖，注入所有人格最高优先级 |
| 🧩 插件系统（Plugin Protocol v1） | 受控插件运行时：Python / Node / **任意语言（exec，13 种语言 CI 实测：C/C++·Go·Rust·Java·C#·Kotlin·PHP·Lua·Ruby·Perl·R·TypeScript）** / JSON 声明式插件，独立子进程 + 权限批准 + 保护级别（每插件自动 `data/` 数据目录）|
| 🧰 多语言 SDK | **Python / TypeScript / Go / Rust / Java 五套官方 SDK**（零第三方依赖，能力对齐 14 项）；最小插件实测 61 条真跑（含群管 / QQ空间 / 私聊动作）：[SDK 实测报告](docs/reports/plugin-sdk-minimal-report.md) |
| 🔗 插件间通信 | `plugin.call()` / `plugin.emit()` / `plugin.on()` 统一抽象：跨语言经 Core Router，权限/超时/取消/环保护/trace 全链路：[插件间通信](docs/plugins/plugin-communication.md) |
| 🖥️ Plugin WebUI | 插件自带管理页面（HTML+CSS，**零 JavaScript**）：`webui.page/action/asset` + 六项 `webui.*` 权限 + 净化/隔离：[WebUI 协议](docs/plugins/plugin-webui-protocol.md) |
| 🔌 NapCat WebSocket | 正向 / 反向二选一（`NAPCAT_WS_MODE`），forward 支持鉴权 token + 断线重连；多平台走统一连接管理 |
| 🖼️ 表情包 | 目录扫描 + Vision 索引缓存，模型按语境选择发送 |
| 🔧 MCP 工具 | 外部工具调用，插件式多 server + 工具白名单 + 独立熔断 |
| 🔍 网页搜索 | 免 Key 引擎（DDG/Bing/SearXNG）与可选 DeepSeek 原生搜索，支持失败回退、正文抓取、Web UI 指定引擎试搜和自检。[文档](docs/features/search.md) |
| ⚔️ 引战检测 | 默认关键词 + AI 确认，可按群启用独立模型进行语义判断和喜好提取 |
| 🎯 冷却/预算 | 用户/机器人冷却、全局+群+用户三层 AI 预算、复读检测、主动聊天 |
| 🖥️ Web UI | 管理后台（**v3.0 起按软件 → 账号重排**）：工作台（总览 / 软件与账号 / 插件应用 / 外观 / 日志 / 用户状态）+ 每个账号的独立工作区（收件箱 / 会话 / 私聊 / 群管理 / QQ空间 / 群昵称 / 人格 / 知识 / 成员画像 / 回复规则 / 连接 / 诊断 / 应用 / 配置 / **洞察** / **媒体库**），全零 JS 服务端渲染，热更新；导航与通用文案 12 种语言 |
| 🛡️ 安全 | SSRF 防护、Prompt 注入多层防线、知识防污染、日志脱敏、双层熔断、Web UI 注册 Bootstrap Lock、插件权限强制 |

## 快速开始

> 💿 **安装说明**：[Windows exe](docs/guides/install-release-windows.md) · [Linux/macOS/Termux](docs/guides/install-release-guide.md) · [Termux 专用步骤](docs/guides/install-termux.md) · [3.0 升级说明](docs/3.0/UPGRADE.md)

### 环境要求

- Python 3.14+（Linux / macOS / Termux）
- 一个协议端：QQ 用 NapCat（或任意 OneBot11 / OB12 实现）；微信 / Instagram / 飞书 / X 走各自兼容网关或官方 API
- DeepSeek API Key（或任意 OpenAI 兼容厂商 / 本机自建模型）

### 安装

```bash
git clone https://github.com/lingcat521/Flowerie_bot.git
cd Flowerie_bot
pip install -r requirements.txt
cp .env_example .env        # 首次启动的引导项；其余配置进配置库（见下）
```

> 📱 **安卓 / Termux 用户**
> 若在手机上（Termux）安装，请勿使用上述步骤直接装依赖——安卓环境需**绕过 `pydantic` 编译**并依赖预编译库，直接安装会长时间源码编译甚至失败。请务必查看专用安装文档：**[📱 安卓 (Termux) 专用安装](docs/guides/install-termux.md)**。

### 首次配置

`.env` 只保留启动必需项：

```ini
DEEPSEEK_API_KEY=sk-你的密钥
BOT_QQ=你的机器人QQ号          # QQ 账号（其他平台在 Web UI 里加）
```

启动后在 Web UI「软件与账号」里添加软件、账号与连接。其余日常配置写进配置库
`data/config_store.db`（按「会话 > 账号 > 软件 > 全局 > 内置默认」取值），
不再需要手改 `.env`；旧 `.env` 仍可读，升级见 [3.0 升级说明](docs/3.0/UPGRADE.md)。

### 启动

```bash
# 推荐：守护脚本（崩溃自动重启）
bash run.sh

# 或前台运行
python main.py
```

启动成功先看到七彩 **FLOWERIE** 启动横幅（协议 / 模型 / 人格 / Web UI 地址摘要），随后日志出现连接记录。
首次打开 Web UI（`http://127.0.0.1:8080/panel`）是注册页，创建管理员后即可在「软件与账号」里添加账号。

## 配置

完整配置见 [配置](docs/guides/configuration.md)，常用项：

| 变量 | 说明 | 默认 |
| :--- | :--- | :--- |
| `DEEPSEEK_API_KEY` / `DEEPSEEK_MODEL` | DeepSeek 密钥 / 模型 | 必填 / `deepseek-flash` |
| `BOT_QQ` / `BOT_NICKNAME` | 机器人 QQ / 昵称 | 必填 / 花璃 |
| `WS_PORT` / `HTTP_API_BASE` | 反向 WS 端口 / NapCat HTTP 地址 | `3001` / `http://127.0.0.1:3000` |
| `STICKER_DIR` / `STICKER_ENABLED` | 表情包目录 / 开关 | 空 / `false` |
| `MCP_ENABLED` / `MCP_SERVER_URL` / `MCP_SERVERS` / `MCP_ALLOWED_TOOLS` / `MCP_ALLOWED_HOSTS` | MCP 开关 / 单 server 地址 / 多 server 列表(JSON，插件式) / 工具白名单（留空=放行所有）/ 本地·内网主机白名单 | `false` / 空 / 空 / 空 / 空 |
| `PERSONA_DEFAULT` / `MAX_PERSONA_PROMPT_LENGTH` | 默认人格 id（兜底）/ 人格 system_prompt 长度上限 | `flowerie` / `8000` |
| `ADMIN_RESPONSE_RULES` | 管理员补充发言规则（每行一条；优先级：安全策略 > 人格 > 人格内置规则 > 本条，不覆盖安全策略） | 空 |
| `PROACTIVE_MESSAGE_MIN/MAX/_BASE/_USER_BOOST/_SINGLE_USER/_SHORT_MESSAGE/_EMPTY_CONTEXT/_BOT_MULTIPLIER` | 上下文随机回复概率（详见 configuration.md） | `0.01`/`0.05`/`0.03`/`0.01`/`0.02`/`0.02`/`0.02`/`0.3` |
| `ACTIVE_CHAT_PROBABILITY` / `ACTIVE_CHAT_INTERVAL_MIN/MAX_SECONDS` / `ACTIVE_CHAT_CONSECUTIVE_COOLDOWN_SECONDS` | 主动聊天循环概率与间隔/冷却 | `0.10` / `5`/`10` / `1800` |
| `NAPCAT_WS_MODE` / `NAPCAT_WS_URL` / `NAPCAT_ACCESS_TOKEN` | NapCat WS 模式（`reverse`/`forward`）/ forward 地址 / forward 鉴权 token | `reverse` / 空 / 空 | · `NAPCAT_WS_AUTH_MODE`（header/query 互斥鉴权）
| `PLUGIN_DIR` / `PLUGIN_PROTECTION` / `PLUGIN_MAX_COUNT` / `PLUGIN_URL_MAX_BYTES` / `PLUGIN_URL_TIMEOUT` / `PLUGIN_ZIP_MAX_UNZIPPED_BYTES` / `PLUGIN_ZIP_MAX_FILES` | 插件系统：目录 / 保护级别 / 总数上限 / URL 下载大小上限 / 超时 / 解压后总大小上限 / 文件数上限 | `./plugins` / `normal` / `100` / `5242880` / `15` / `52428800` / `200` |
| `MEME_LEARNING_ENABLED` / `MEME_SUMMARY_INTERVAL_HOURS` / `MAX_GROUP_MEMES` | 群聊梗知识学习开关 / 总结周期（小时）/ 每群知识条数上限 | `false` / `24` / `500` |
| `WEB_UI_ENABLED` / `WEB_UI_PORT` / `WEB_UI_USERNAME` / `WEB_UI_PASSWORD` | Web UI 开关 / 端口 / 登录账号 / 密码 | `true` / `8080` / `admin` / 空 |
| `LOG_FORMAT` | 日志格式 `text`/`json` | `text` |

> ⚠️ `WEB_UI_PORT` 不能与 `WS_PORT` 相同（端口冲突时启动会报错）。

## 指令

| 命令 | 权限 | 作用 |
| :--- | :--- | :--- |
| `/help` | 所有人 | 指令菜单 |
| `/memory` / `/forget 关键词` / `/forget_me` | 所有人 | 查看/删除自己的记忆 |
| `/prompt show` | 所有人 | 查看当前生效 Prompt |
| `/prompt set <内容>` / `/prompt reset` | 管理员 | 设置/重置全局 Prompt |
| `/prompt group set <内容>` / `/prompt group reset` | 管理员 | 设置/重置本群 Prompt |
| `/memory_clear` / `/memory_dump` | 管理员 | 清空/导出本群记忆 |

## Web UI

**默认开启**（`WEB_UI_ENABLED=true`，只监听回环 `127.0.0.1`，不对外）—— 访问 `http://127.0.0.1:8080/panel`
（无 JS 兼容面板，手机浏览器也能用）。首次进入是**注册页**，创建第一个管理员即可；
也可提前在 `.env` 设 `WEB_UI_USERNAME` / `WEB_UI_PASSWORD`。
想彻底关闭：`WEB_UI_ENABLED=false`；想让局域网设备访问：`WEB_UI_ALLOW_LAN=true`（默认关闭）。

**v3.0 起导航按「软件 → 账号」重排**，全部纯 HTML + CSS + 服务端渲染，**零 JavaScript**：

- **工作台**（全局）：总览 / 软件与账号 / 插件应用 / 外观 / 日志 / 用户状态
- **软件页**（如 QQ）：该软件的账号列表 + 新增账号 + 待处理事件
- **账号工作区**（每个账号一个，页面顶部持续显示「当前账号」）：
  总览、收件箱、会话、私聊、群管理、QQ空间、群昵称、人格、知识、成员画像、回复规则、
  连接、诊断、应用、配置
- **v4.1 新增**
  - **洞察**（六分节）：记得的事（记得多牢 / 多久没提 / 被翻过几次）/ 回不回（决策轨迹 + 试算，不发送）/
    表情（被回 / 被赞 / 被嫌 / 接住比例）/ 谁和谁熟 / 常来的人 / 聊什么
  - **媒体库**：上传登记（≤ 900KB，按内容哈希）、共享到会话、撤销；私密素材门禁
- **配置库**：日常编辑写 `data/config_store.db`（作用域取值 + 修订号 + 审计），页面区分
  「立即生效 / 需重连 / 需重启」；旧 `.env` 仍可读，迁移见 [3.0 升级说明](docs/3.0/UPGRADE.md)
- **12 种语言**：导航与通用文案支持简中 / 繁中 / 英语 / 日语 / es / ru / ko / pt / fr / de / ar / th；
  其余 8 种未交付（i18n 门禁如实报错）

完整说明见 **[Web UI 说明](docs/features/web-ui.md)** · [4.0 通用工作台](docs/4.0/webui.md) · [3.0 发行说明](docs/3.0/RELEASE_NOTES.md)；
人格见 [人格系统](docs/features/persona.md)，记忆/知识见 [记忆与知识](docs/features/memory.md)，
插件开发见 **[插件开发指南](docs/plugins/plugin-developer-guide.md)**，
安全模型见 **[安全模型](docs/reference/security.md)**，变量说明见 [配置](docs/guides/configuration.md)。

### 如何开启

**默认已开启**，无需任何配置：浏览器打开 `http://127.0.0.1:8080/panel`，首次进入是注册页，创建管理员即可。

> 改端口 / 预设账号密码（`WEB_UI_PORT` 不能与 `WS_PORT` 相同）、对局域网开放（`WEB_UI_ALLOW_LAN=true`，
> 绑定 0.0.0.0 并输出安全警告，请设强密码、勿直接暴露公网）→ 见 [Web UI 说明](docs/features/web-ui.md)。

## MCP

默认关闭。配置 `MCP_ENABLED=true` + `MCP_SERVER_URL`（或插件式多 server：`MCP_SERVERS` JSON，可自行添加任意数量的 MCP 服务，支持本地/内网地址）后，模型可调用白名单内的工具获取实时信息。群聊梗知识的每日总结也会在需要时通过 MCP 检索验证新梗。详见 [MCP 工具](docs/features/mcp.md)。

## Persona（人格系统）

内置三套官方人格：**花璃**（默认）、**亚托莉（ATRI）** 与 **艾拉（Isla）**；管理员可创建完全独立的自定义人格。
人格优先级：**群聊人格 > 全局人格 > 内置默认**，切换人格不影响记忆与上下文。
Web UI「人格」页管理；详细设计见 [人格系统](docs/features/persona.md)。

## 插件系统（Plugin System v1）

受控插件运行时：插件以**独立子进程**运行（Python / Node / **任意语言 exec**），或为**进程内声明式规则**
（JSON，无代码执行），通过 stdin/stdout JSON-Lines 协议与 Flowerie 通信，动作一律由 PermissionManager 强制鉴权。
SDK 模式提供统一 Event / Message / Matcher / Permission 与 Bot Adapter 分层，插件**不接触 OneBot payload**
（最小示例：`@command("hello") async def hello(event): await event.reply("你好")`）。

安装途径：Web UI 上传 ZIP / URL 下载（SSRF 防护 + 大小限制），或放入 `plugins/` 目录自动发现
（**发现 ≠ 自动执行**，默认 disabled，须管理员启用并批准权限）。保护级别 `PLUGIN_PROTECTION`
（`normal`/`relaxed`/`unsafe`）只影响运行时限制，**任何级别都不豁免**权限检查 / 进程隔离 / 日志 /
崩溃保护 / 资源限制 / manifest 校验 / 管理员权限。

开发文档：**[插件开发指南](docs/plugins/plugin-developer-guide.md)（完整参考，含 §12.2 十三种语言任意语言插件）** · [快速开始](docs/guides/quick-start.md) ·
[Plugin WebUI](docs/plugins/plugin-webui.md) · [SDK 手册](docs/reference/sdk.md) · [API 速查](docs/reference/api.md) · [文档中心](docs/README.md)

## 群聊梗知识（Meme Knowledge）

每个群拥有**完全隔离**的梗/黑话知识库：消息命中时只注入相关词条（不可信上下文知识），
`MEME_LEARNING_ENABLED=true` 时每 24 小时批量总结一次群聊并写入新梗（必要时经 MCP 检索验证）。
Web UI「群聊知识」页管理；详细设计见 [记忆与知识](docs/features/memory.md)。

## 开发

```bash
pip install -r requirements-dev.txt
pytest                      # 运行主套件（通过/skip 数见当次输出；建议 -n 2，Python 3.14）
pytest -q -s tests/sdk/     # 多语言 SDK 最小插件实测（CI 84 passed）
pytest -q -s tests/webui/   # Plugin WebUI 真服务器黑盒（CI 104 passed）
pytest -q -s tests/e2e/     # 真浏览器 E2E（需 playwright install chromium）
python tests/acceptance_check.py   # 37 项黑盒验收（起服务 + HTTP + 重启加载 + pytest + ruff）
ruff check .                # 代码检查
```

CI：GitHub Actions 跑 Python 3.14 的 ruff + SDK 矩阵 + Plugin WebUI + 全量 pytest（通过/skip 数见当次 CI 日志）；
另有 Acceptance 与 Release 资产构建（Linux / Windows / macOS × x64 / arm64 + Termux 源码）。

更多工程细节：架构审计见 [架构审计](docs/archive/architecture-audit.md)（历史快照），表情包见 [表情包](docs/features/stickers.md)，
安全模型见 [安全模型](docs/reference/security.md)。

## License

[MIT](LICENSE) © 2026 铃樱（lingcat521）


## 功能开关（Web UI 可切换）

- **AI / 长期记忆 / 主动聊天 / 复读 / 防刷 / 戳戳 / 表情包 / MCP / 存档 / 群梗学习**：Web UI「配置」按分类折叠，每分类顶部开关徽标
- **花语记忆（BlossomMemory，默认关闭）**：语义长期记忆（向量化检索 + 可重排 + 自动提取 + 群隔离）
- **存储后端**：默认 SQLite；可选 PostgreSQL——两者细节与迁移工具见 [配置说明](docs/guides/configuration.md)

## 📚 文档

完整索引（含阅读顺序与「谁需要」）见 **[文档中心](docs/README.md)**，常用入口：

- **安装上手**：[Windows exe](docs/guides/install-release-windows.md) · [Linux/macOS](docs/guides/install-release-guide.md) · [Termux](docs/guides/install-termux.md) · [配置说明](docs/guides/configuration.md)
- **功能使用**：[Web UI](docs/features/web-ui.md) · [人格系统](docs/features/persona.md) · [记忆与知识](docs/features/memory.md) · [MCP 工具](docs/features/mcp.md) · [表情包](docs/features/stickers.md)
- **插件开发**：[快速开始](docs/guides/quick-start.md) · [完整指南](docs/plugins/plugin-developer-guide.md)（**含任意语言：13 种语言最小实现 §12.2**） · [Plugin WebUI](docs/plugins/plugin-webui.md) · [SDK](docs/reference/sdk.md) · [API](docs/reference/api.md)
- **版本说明**：[4.1 进度与未完成项](docs/4.1/PROGRESS.md) · [4.0 发布说明](docs/4.0/RELEASE.md) · [3.0 发行说明](docs/3.0/RELEASE_NOTES.md) · [CHANGELOG](CHANGELOG.md)
- **运维开发**：[安全模型](docs/reference/security.md) · [开发说明](docs/guides/development.md) · [OneBot 兼容](docs/reference/onebot-compatibility.md) · [Milky 协议](docs/reference/milky-protocol.md) · [历史归档](docs/archive/README.md)
