# Changelog

## [4.1.1] - 2026-12-16

全仓深度审计修复 + 三处 CI 回归修复。4.1.0 的功能范围不变。

### 全仓深度审计修复

- 完成四批全仓只读审计（源码、插件/SDK、WebUI、文档与 pytest 测试自身），修复约 300 项缺陷：插件运行时死锁/权限/沙箱、传输与 webhook 鉴权、WebUI XSS/CSRF/SSRF/密钥脱敏、核心重放与预算、配置/迁移、服务层与测试自身的假通过/资源泄漏，并补充回归测试与文档同步。
- 详见 [docs/4.1/RELEASE.md](docs/4.1/RELEASE.md) 与 [docs/4.1/PROGRESS.md](docs/4.1/PROGRESS.md)。

### CI 回归修复

- `tests/test_storage_backend.py` 改用固定参数构造 Settings，不再依赖本机 `.env`（CI 无 `.env` 时不再校验失败）。
- 插件页 CSP `form-action` 恢复为 `'self'`（path-only 的 CSP source 无效，Chromium 会阻止表单提交）。
- `tests/acceptance_check.py` 的 Cookie 写请求补 `Origin` 与 `Sec-Fetch-Site: same-origin`，通过 CSRF 中间件。

## [4.1.0] - 2026-12-14

业务深度：记忆会变淡、回复会先想、表情会记账，后台第一次能回答「它为什么没回」。
进度与未完成项见 [docs/4.1/PROGRESS.md](docs/4.1/PROGRESS.md)。

### 记忆

- **遗忘曲线**：半衰期 30 天 + 访问加成（+35%/次，上限 2.5 倍）+ 0.01 地板；只影响排序，不删除任何一条。
- **冲突裁决**：可信度 × 时间，产出 keep / replace / reject / duplicate，不是简单的「新的覆盖旧的」。
- 访问计数只在**模型真的展开记忆**时累加（页面浏览不计）。

### 回复决策

- 三阶段决策（要不要回 → 怎么回 → 说多少）+ 追问去重 + 沉默原因。
- 决策轨迹落库并自动裁剪；**「没回」也记一条**，出问题时才有线索。

### 表情反馈

- 发送 / 被回 / 被赞 / 被嫌分别计数；负反馈权重高于正反馈。
- 样本不足 5 次时比例只作参考，不参与排序。

### 平台能力

- **QQ**：群体关系矩阵（回复 / @ / 引用 / 同话题）+ 情绪词典打分（程度副词放大削弱，认不出不计样本）。
- **Instagram**：粉丝画像（活跃时段 / 话题偏好 / 互动频次）。
- **X**：提及聚类成话题，热度按不同帖子计（刷屏不涨热度）。
- **飞书**：多维表格 CRUD + 六种字段本地校验 + 注入式 transport。
- **微信**：语音转写供应商抽象（未配置即 unsupported，不伪造文本）+ 朋友圈能力探测。
- **跨平台**：素材按内容哈希登记，共享只建引用；私密素材不能跨账号、不能进群。

### WebUI

- 新增**洞察页**六分节：记得的事 / 回不回 / 表情 / 谁和谁熟 / 常来的人 / 聊什么。
- 新增**媒体库页**：上传登记 / 共享到会话 / 撤销，手机优先两列布局。
- **全部页面文案重写**：清理约 283 处内部术语（房间 / 权重 / 衰减 / 样本 / 作用域 / 装配 …），
  并加文案门禁测试，页面再出现术语即失败。

### 运行时接线

- 七处：记忆 touch、回复轨迹、表情发出、表情归因、QQ 关系与情绪、IG 粉丝事件、飞书 transport。
- 全部 fail-open：记录失败只写 debug 日志，绝不影响消息主流程。

### 国际化

- 语言从 4 种扩到 **12 种**（新增 es-ES / ru-RU / ko-KR / pt-BR / fr-FR / de-DE / ar / th-TH），
  覆盖 nav + common 共 85 条。剩余 8 种未交付，i18n 门禁如实报 936 条空译文。

### 验证

- 新增测试 128 条；全量 4289 passed / 91 skipped / 0 failed。
- ruff 全过；架构门禁 message_router.py 650 行上限内（当前 627）。

## [4.0.0] - 2026-12-13

五平台工作台、按需记忆、会话事项提醒、五语言提醒策略查询与旧库兼容修复。升级和实验功能范围见 [发布说明](docs/4.0/RELEASE.md)。

本文件记录 Flowerie_bot 的版本变更。版本号遵循 [Semantic Versioning](https://semver.org/)。

> 早期版本的日期为补记（以版本号顺序为准）。

## [2.19.7] - 2026-12-02

### 测试提速：全量从 10 分钟到 4 分 49 秒

- **Rust/Java 示例插件加编译产物缓存**：`run.sh` 原来每次 `mktemp -d` + 全量 `rustc -O`（约 13-17s）
  或 `javac`（约 2-4s）。测试里每个语言用例都会启动一次入口脚本，20 个 rust 用例就是 5 分钟。
  改为固定构建目录 + 比对源文件 mtime，命中即直接 exec；并发编译用临时名 + mv 原子替换。
  构建目录默认落 `$TMPDIR/flowerie-{rust,java}-build`——不能放仓库，`/storage/emulated` 是 noexec。
  **实测：rust 单例 15s -> 0s，15 个 rust 用例 225s -> 1.12s。**
- **接入 pytest-xdist**：`requirements-dev.txt` 登记 `pytest-xdist>=3.6`，
  `pytest -n 4 --ignore=tests/e2e` 全量 289s（2697 passed）。
  已知限制：`tests/test_plugin_runtime.py` 的崩溃/超时用例在并行下 CPU 争抢会让超时判定不准，
  需单独串行跑（13s）；Android 可用内存 < 3GB 时会整机被系统 kill（不是测试失败）。

### 拆分 _run_action：312 行 -> 136 行

`PluginManager._run_action` 是插件 API v1 的唯一副作用出口，原先 40 个 action 分支内联在 312 行里。
按已有边界（comm / permission / storage / ai / memory）抽出 5 个 mixin 模块：

- `src/plugins/action_comm.py`（83 行）：send_message / send_many / delete_message /
  get_message / get_group_history / get_context
- `src/plugins/action_group.py`（98 行）：群/成员查询、group_ban/kick/admin、
  is_group_admin/owner、handle_friend/group_request
- `src/plugins/action_storage.py`（67 行）：kv_get/set/delete/list、file_read/write
- `src/plugins/action_ai_memory.py`（72 行）：ai_chat、mem_update/clear、get/write_memory
- `matcher_register` 抽成 `_act_matcher_register` 方法

行为逐字保留：参数校验、错误文案、发送记录窗口（200 条）、记忆安全校验全部未改。
`manager.py` 2462 -> 2310 行，`_run_action` 312 -> 136 行（纯分派 + 少量工具动作）。

### 修复

- `manager.py` 拆分后 `validate_memory_content` 变成未使用导入（Ruff F401），移至 action_ai_memory。

- 文档：`development.md` 补并行命令与已知限制；`requirements-dev.txt` 登记 pytest-xdist。
## [2.19.6] - 2026-11-29

### 修复：6 处逻辑 bug（Astra 审计 + Sol 修复 + 人工补完）

- **Bootstrap Lock 死锁**：`is_initialized` 把「用户名非空」也当已初始化，而 `WEB_UI_USERNAME`
  有默认值 `admin`。结果是「判定已初始化 → 注册页关闭」与「密码为空 → 拒绝登录」同时成立，
  用户既不能注册也不能登录。改为只认密码。
- **SEND_VIA_WS 静默失效**：`_channel` 在 `__aenter__` 时已建成 HTTP，后续直接赋值 `_ws_sender`
  不会重建通道，晚绑定完全无效。新增 `Sender.bind_ws_sender()` 并在其中重置 `_channel`。
- **forward 模式不支持 WS 下行**：`NapCatForwardClient` 虽持有双向连接却没有 `send_action`，
  `SEND_VIA_WS=true` 在 forward 下静默走 HTTP。本次为它实现 `send_action` + echo 匹配 +
  `ws_ready()`，断线时立即让在途请求失败（而非等超时）。
- **Milky 协议缺少能力告知**：Milky 的 action 走自己的 HTTP，WS 下行不适用。启动时若
  `SEND_VIA_WS=true` 且协议不支持 WS，输出 warning 说明「已回退 HTTP」；`auto` 时只记 debug。
- **MEMBER_PROFILE 用错开关**：画像工具被 `AI_GROUP_INFO_ENABLED` 控制，而非 `AI_PROFILES_ENABLED`。
  拆成两个独立判断，并在工具实现内各加开关守卫（防止工具被缓存后绕过注册检查）。
- **`_ctx` 是实例状态导致跨群串用**：`bind_context` 直接覆盖实例字典，并发对话时后一个群会把
  前一个群的上下文冲掉——群管理工具可能因此在错误的群里执行操作。改为 `ContextVar`，
  `_ctx` 降级为只读 property（十几处读取点零改动）。
- **vision 相对路径解析后未使用**：`os.path.getsize(fp)` 用的是解析结果，`open(file_path)`
  用的却是原始值，相对路径场景必抛 `FileNotFoundError`。改为 `open(fp)`，并把读取改为
  `read(cap + 1)` 双保险（规避检查后文件变大的竞态）。
- **HTTP action 的 GET 静默丢弃 body**：显式约束为「只有 POST/PUT 携带 content/json」，
  其余方法的 body 参数不再被吞。

### 新增测试

- `test_ws_forward_action.py`：forward 的 echo 往返、action 响应不误判为事件、
  断线抛错、断线时在途请求立即失败

## [2.19.5] - 2026-11-24

### 新增：模型探测（SDK 与 Web UI 双入口）

- **`src/services/model_ping.py`**（189 行）：只用固定的最小测试请求探测宿主保存的模型端点，
  逐项报告可达性、耗时与错误；不发送任何用户数据
- **SDK 新方法**：`bot.ping_models(target="all")`，五语言同步
  （Go / Java / Rust / TypeScript / Python）
- **新权限**：`ping_models`（探测会调用模型，可能产生费用，需管理员批准）

### 新增：群消息独立分析

- **`src/services/message_analyzer.py`**（141 行）：用**独立模型**分析群消息，
  一次调用同时产出引战判定与可保存的喜好原话
- **`src/utils/message_analysis_config.py`**（45 行）：配置与任务覆盖解析
- **14 个配置键**：`MESSAGE_ANALYSIS_*`（API_URL / API_KEY / MODEL 三组）+ 适用群、
  超时（3-30s）、全局日限额（默认 1000）、单群日限额（默认 300）
- **SDK 新方法**：`bot.message_analysis_get()` / `bot.message_analysis_update(values)`
- **新权限**：`manage_message_analysis`（改模型、适用群与预算）

### 重构：DDG 结果解析改用标准 HTML 解析器

`src/services/ddg_html.py`（57 行）：把 DuckDuckGo 结果卡片从正则改成
`html.parser.HTMLParser` 子类。正则跨 HTML 结构微调极易失效，标准解析器更稳。

### 重构：拆分 ConfigService（架构 Gate 触发）

新增的群消息分析读写把 `config_service.py` 顶到 774 行，触发架构 Gate
（`test_core_modules_stay_slim` 上限 700，防上帝类回归）。按职责拆出：

- `src/services/message_analysis_service.py`（99 行）：群消息分析配置读写
- `src/utils/password.py`（47 行）：scrypt 口令哈希与旧明文兼容校验
- `config_service.py` 降至 672 行，保留薄委托与 re-export（既有 import 路径不变）

### 修复

- `ANALYSIS_API_KEYS` 在拆分后遗漏导入（三处使用）

### 文档

- `docs/reference/plugin-protocol.md` / `plugin-sdk.md` / `plugin-platform-api.md`
- `docs/guides/configuration.md`（14 个新键）
- `.env_example`

## [2.19.4] - 2026-11-19

### 新增：性能测试工具链（5 个脚本 + 1 份评估文档）

为评估硬件迁移（尤其树莓派）准备，全部只测本地计算，不含网络与 LLM。

- **scripts/bench.py** —— 微基准 16 个用例：分句（短/中/长）、@检测、重复检测、
  SQLite 读写、文件解析、UI 渲染、配置遍历、端到端本地链、进程内存
- **scripts/bench_load.py** —— 负载基准五档：1 到 50 群，附件概率递增
- **scripts/bench_stress.py** —— 全功能压测：9 个子系统同时满速
- **scripts/bench_resources.py** —— 资源谱系：CPU / 内存 / 磁盘 IO / fd / 线程
- **scripts/bench_gpu.py** —— GPU 亲和性检查（四层反向证明零调用路径）
- **docs/guides/performance.md** —— 完整基线 + 树莓派各代折算 + 坑位提示

### 关键实测（Android Dimensity 700）

- 本地处理链 p50 = 0.128 ms，LLM 往返 1000~5000 ms，本地占 0.009%
- 负载五档：10 群 50 msg/s 仅 6% 单核；50 群 947 msg/s 达 78%
- 全功能压测（9 子系统 x 6 路）：1138 ops/s，**0 错误**，RSS 仅 75 MB
- 内存从 1 群到 50 群、1 到 947 msg/s 全程 70~75 MB，无泄漏
- 磁盘：真实速率 25.8 KB/条，每天 8h 约 86 GB/年，SD 卡寿命数百年
- GPU：四层检查全为零（代码 0 引用 / 链接 0 库 / 驱动未打开 / 0 渲染线程）

### 树莓派结论

- **必须 64 位系统**：Python 3.14 预留 10+ GB 虚拟地址空间，32 位 OS 起不来
- Pi 4 (2GB) 即可；Pi 3B+ 全功能压测也只用到三分之一单核
- 真正隐患是 synchronous=FULL 在慢盘上的写入延迟（建议改 NORMAL）

### 修复

- Ruff 17 个告警（I001 导入排序 / F401 未用导入 / F841 / B007 / F541）
- E2E：v2.19.3 导航分组后 details.mobile-navigation 内有 5 个 summary，
  Playwright strict 模式报错，改用 .first 定位总开关

## [2.19.3] - 2026-11-18

### 新功能：DeepSeek 原生搜索

- **新增 `deepseek-native` 引擎**：走 Anthropic 兼容 Messages + 服务端 `web_search_20250305` 工具，
  搜索由模型在服务端执行，返回结构化结果块。摘要在 `text` 块的 `citations[].cited_text` 里，
  按 url 建映射补齐；`page_age` → 发布时间；按 url 去重；无结果块即报错（不降级刮正文）
- **自动编排**：配了可用凭据就把 `deepseek-native` 排到链首，没有就自动剔除——
  避免每次先打一个必然 401 的端点。凭据判定含占位符识别（`sk-original` / `sk-test` 等模板值视为未配置）
- **AI 自主选引擎**：有凭据时 `web_search` 工具多一个可选 `engine` 参数，模型可权衡「准确但要钱」
  与「免费可能被反爬」；无凭据时不暴露该参数（免费引擎之间的差别对模型无决策意义）
- **插件平台 API** 的 `web_search` action 支持 `engine` 参数，且同样遵守付费总开关

### 新功能：付费搜索总开关

- **`SEARCH_PAID_ENABLED`**（默认 true）：关掉后 `deepseek-native` 从执行链彻底剔除，
  即使显式写进 `SEARCH_ENGINES` 也不用。与 `SEARCH_DEEPSEEK_PRIORITY`（只控制是否自动排链首）区分明确
- 新增 `deepseek_native_usable()`：付费开关 且 凭据可用，UI 判断统一用它

### Web UI

- **网页搜索页**显示实际引擎顺序、编排原因、凭据状态、冷却与上次自检结果；可切换付费搜索并直接保存
- **试搜**支持指定优先引擎并显示实际命中；**逐引擎自检**显示耗时与预算，原生搜索用更长预算
- 引擎卡片区分五种状态：付费关闭 / Key 缺失 / 模板值 / 可用 / 冷却中
- **用户状态页**新增「DeepSeek 搜索（原生）」卡片：连通性测试最多等 20 秒、`max_tokens` 16、
  **不发 tools**（不消耗搜索额度）；401 与 404 分别提示（Key 无效 / 端点路径错）
- 搜索专用 Key 在后台脱敏显示，可清除以恢复复用聊天 Key

### 修复

- 占位符黑名单移除过宽的 `sk-xxx`（任何含连续 x 的真 key 会被误判为模板值）
- `test_engine_order_empty_falls_back` 写死「顺序长度 = 4」，加新引擎后失效，改为按语义断言

### 测试

- 新增 `tests/test_search_webui.py`（7 条：路由、热更新、Key 掩码、试搜命中、自检预算、ping 无 tools）
- 新增 `tests/test_web_search_deepseek_native.py`（27 条：结果解析 / 编排矩阵 / 引擎选择 / 付费开关）

## [2.19.2] - 2026-11-16

### 新功能：背景图智能构图 + 日志卡片化

- **响应式背景构图**（`webui_render/background.py`）：背景图不再简单 `cover` 铺满，改为按
  设备（桌面 / 手机）分别配置显示模式与焦点：
  - 模式：`auto`（智能适配）/ `cover`（焦点铺满）/ `contain`（完整显示）/ `soft`（完整显示＋柔化补边）
  - 焦点位置：center / top / bottom / left / right，可自定义百分比
  - 保护区域：可框定不被裁掉的主体范围
  - 外观页提供「预览裁剪」，保存前可看到实际效果
- **日志页卡片化**（`webui_render/logs.py`）：每条日志渲染为可选中卡片，支持按面板透明度
  调整底色（100% 实底，调低透出背景）；新增 `/panel/appearance/log-opacity` 保存端点
- **配置导航分组**（`pages.py` `_NAV_GROUPS`）：侧栏按「运行配置 / 对话与记忆 / QQ 与社群 /
  工具与扩展 / 面板与诊断」五组呈现；手机端多项目分组可折叠（原生 `<details>`）
- **配置页目录化**（`config_panel.py`）：默认入口直接渲染按分类折叠的分组表单；
  `cat=advanced` 与未知分类展示「常用配置 / 高级配置 / 功能专页」索引
- 外观页新增「自定义颜色」输入与面板底纹样式选择

### 修复

- **默认入口看不到任何配置项**：`cat` 为空字符串时被判定为未知分类，直接退回索引页。
  现在空分类归一化为 `all`（`config_panel.py` + `web_ui.py` 双处兜底）
- 测试同步：`test_panel_contains_all_config_keys`（FileParse 已独立为「文件解析」页签）、
  `test_config_category_navigation`（分类直接渲染表单，不再有 `cat active` 标记）、
  `test_appearance_restore_default`（外观改用按设备裁剪结构）、
  `test_config_directory_grouped_and_foldable` / `test_config_category_nav_css_rules`
  （旧的 `_render_cat_nav` 与 `.cats-summary` 系列类已移除，改测 `.settings-directory` /
  `.cats` / `.cfg-group` 新结构）

### 说明

本版合并自第三方提交的 WebUI 增强包，**保留了 v2.19.0 / v2.19.1 的全部成果**：
插件 WebUI SDK、平台 API（25 action）、夜间控制台、文件解析开关、
Android 插件运行时兼容（shebang 与 Perl @INC）。

> 验收：本地全量 pytest 2589 passed / 149 skipped（0 失败）

## [2.19.1] - 2026-11-15

### 修复（Android / Termux 环境下的插件启动）

两处都是"在 Linux CI 里永远不会出现、在 Android 上必然发生"的问题：

- **shebang `#!/usr/bin/env X` 无法被执行**：Android 没有 `/usr/bin/env`，
  内核解析 shebang 直接失败，`runtime: "exec"` 的插件（Ruby / Perl / 任意脚本）
  只能等到 30 秒启动超时。`PluginRuntime` 现在会在 exec 前检查 shebang：
  若为 `env` 形式且该 `env` 路径不存在，则改为「解释器绝对路径 + 脚本」调用
  （`_shebang_interpreter`），Linux 下行为完全不变。
- **Perl 插件的 `@INC` 指向旧前缀**：perl 的模块搜索路径编译进二进制，
  前缀变更后仍去 `/data/data/com.termux/...` 找 `strict.pm`，连 `use strict` 都失败
  （改 `Config.pm` / `Config_heavy.pl` 无效——那是报告而非来源）。
  `PluginRuntime` 现在会探测同前缀的 `lib/perl5`，未显式设置时注入 `PERL5LIB`
  （`_perl_lib_path`），其它语言与用户已配置的值不受影响。

### 文档

- `docs/guides/install-termux.md`：新增「Termux 派生环境已知差异」一节——
  记录已遇到的五类硬编码前缀（`.pc` / 脚本 shebang / Python `subprocess` 的
  `unix_shell` / Perl `@INC` / 插件 `#!/usr/bin/env`）与各自的修法
- `docs/plugins/plugin-developer-guide.md`：exec 插件一节补「无 `/usr/bin/env` 环境」说明

> 验收：本地全量 pytest + rubin/perl 最小插件矩阵均通过

## [2.19.0] - 2026-11-15

> 题眼：**插件生态平台化**——插件不再只能收发消息，而是能画自己的管理页、调用宿主的
> 画像/搜索/QQ空间/群管理能力；控制台同时换成夜间工作台布局。协议仍是 v1，旧插件零改动。

### 新功能一：插件 Web UI SDK（五语言统一组件式页面）

插件不再手写 HTML/CSS —— 只声明**内容**，宿主负责渲染 HTML、跟随控制台主题、校验表单、
显示字段错误。页面在没有浏览器 JavaScript 的情况下即可操作。

```python
from flowerie_sdk import webui

def webui_render(page, context):
    return webui.page(
        webui.text("日报设置", "status"),
        form=webui.form("save", [
            webui.field("limit", "每日报告上限", "integer", required=True),
            webui.field("enabled", "启用日报", "boolean"),
        ]),
    )
```

| SDK | 页面构造入口 |
| :--- | :--- |
| Python | `flowerie_sdk.webui.page(*blocks, form=...)` |
| TypeScript | `webuiView.page(blocks, form, options)` |
| Go | `flowerie.WebUIPage(form, blocks...)` |
| Rust | `webui_view::page(blocks, Some(form))` |
| Java | `FloweriePlugin.WebUIView.page(blocks, form)` |

- 组件：文字 / 状态 / 日志 / 表格（1–12 列 × 500 行，分页 1–50，默认 20）
- 表单：每页 1 个，1–32 字段；类型 `text` / `textarea` / `integer` / `boolean` / `select`
- 边界：字段名 `[a-zA-Z][a-zA-Z0-9_.-]{0,63}`，保留 `plugin_` 前缀与 `get` 动作名；
  渲染后 HTML 总计 ≤ 512 KiB
- **所有展示值由宿主转义**（`WebUIView` 注释即承诺，`<script>` / 属性引号全部转成实体）
- 权限：`webui.view` / `webui.action` / `webui.storage.read|write` / `webui.config.write`；
  旧权限 `web_ui` 继续兼容页面访问与提交

### 新功能二：插件平台 API（25 个 action）

插件从"能说话"升级为"能调平台能力"，全部走权限闸门（manifest 声明 + 管理员批准）：

| 类别 | action |
| :--- | :--- |
| 画像 | `profile_get` / `profile_set_section` / `profile_delete` |
| 搜索 | `web_search` |
| 知识 | `knowledge_list` |
| 人格/昵称 | `persona_resolve` / `nickname_resolve` |
| QQ空间 | `qzone_history` / `qzone_rights` / `qzone_publish` |
| 自动化 | `automation_status` / `schedule_register` / `schedule_list` / `schedule_cancel` |
| 私聊 | `send_private_message` / `user_history` |
| 群管理 | `get_group_members` / `group_ban` / `group_kick` / `group_admin` / `group_whole_ban` / `group_rename` / `group_card` / `group_title` / `group_shut_list` |
| 文档解析 | `file_parse` / `file_parse_local` / `file_parse_status`（权限 `parse_files`） |

支撑层同步改造：自动化模块统一输出 `last_run`（供 `automation_status`）、
画像支持按群分页（`group_profiles` / `list_group_profiles`）、
MCP 客户端支持读取 `resources` / `prompts`（原来只有 `tools`）、
QQ空间动作落审计（`record_gateway_action`）。

### 新功能三：夜间控制台 UI

Web UI 从"顶部文字标签页"改成**桌面侧栏 + 手机底部导航**的双布局：

- 面板页 HTML 1.7 KB → 15 KB，34 个**内联 SVG 图标**（`aria-hidden`，零外链）
- 新增 `skip-link`（跳到正文）、品牌区花标
- 登录页也带品牌花标（883 B → 2448 B）
- `graphics.py`（125 行）：花标 + 每页图标，纯 `math` 计算，无第三方依赖
- `theme.py` 从 255 行精简到 163 行
- **仍是零 JavaScript、零外部资源**

### 新功能四：文件解析开关与格式白名单

- `FILE_PARSE_ENABLED`：文件解析总开关（默认 `true`）——此前**没有开关**，只有上限参数
- `FILE_PARSE_GROUP_UPLOAD_ENABLED`：群文件自动解析单独控制
- `FILE_PARSE_FORMATS`：允许格式白名单（默认 `txt,pdf,docx,xlsx,csv`），
  `normalize_file_formats()` 校验并规范化
- Web UI「文件解析」页把这两个开关置顶为「解析总开关」/「群文件自动解析」
- 顺手修 `message_assembler` 的 `KeyError`：`pending_files.pop(key)` → `pop(key, None)`

### 依赖

- 新增 `tzdata>=2024.1`：`zoneinfo` 在精简环境（容器 / Termux）没有系统时区库，
  缺它时 `daily_digest` 等模块直接抛 `ZoneInfoNotFoundError`
- 新增 `Pillow>=10.0`：GIF 首帧转 PNG（多模态识图 / 表情包）
- 开发依赖新增 `playwright>=1.40`（`tests/e2e/` 真浏览器测试）

### 兼容性

- **Plugin Protocol 仍是 v1**（`plugin-protocol.md` 仅 2 行措辞调整），旧插件无需改动
- 新增 action / 权限均为增量，未改动既有 action 的入参或返回结构
- 配置键全部有默认值，旧 `.env` 可直接沿用

### 文档

- 新增 `docs/plugins/plugin-webui-sdk.md`（81 行）：五语言页面构造入口 + 组件/表单规范
- 新增 `docs/reference/plugin-platform-api.md`（61 行起，含 25 个 action 的参数/权限/返回表）
- 新增 `scripts/generate_env_example.py`：从 SCHEMA 生成 `.env_example`
- `docs/features/web-ui.md`、`docs/guides/configuration.md` 同步

## [2.18.1] - 2026-11-04

### 修复

- **bing 安全搜索参数从未生效**：`_search_bing` 把 `adlt` 拼到了未定义的 `url` 变量上
  （应为 `path`），触发 `F821 undefined name`；修复后 `SEARCH_SAFE_SEARCH` 对 bing 真正起作用
- **ai_gateway 残留死代码**：Native Reply Tool 移除后遗留 `reply_capture` 引用、
  `reply_tools_off` 变量与两处 `if False:` 空分支，一并删除（`F821` / `F841` 清零）
- `ai_client` 移除迁走后遗留的 `os` / `native_vision_active` 导入；
  `reply_parser` 移除未使用的 `disable_at`

### 代码风格

- 修 `ruff` `I001` 导入排序（sticker_manager / message_router / reply_dispatch / ai_client），
  验收恢复全绿

> 验收：Acceptance 37/37、CI pytest 2673 passed（GitHub Actions）

## [2.18.0] - 2026-11-04

> 一句话题眼：**回复表达层重做（分句规则化）+ 表情包全链路（文字标记 / 概率附图 / 工具调用）+
> 识图双路由（主模型直看 or 外部识图）**。删除流式回复与 AI 自主多条两套并行机制，
> 协议层零改动。

### 变更（BREAKING：配置键移除）

- **删除流式分句回复**（框架本身不支持 SSE 增量发送）：移除 `STREAM_REPLY_*` 五个配置键、
  `src/core/stream_reply.py`、`src/services/ai_streaming.py`、`AIClient.chat_stream`、
  `AiGateway.guarded_stream`
- **删除 AI 自主多条（MULTI_REPLY）**：移除 `MULTI_REPLY_*` 五个配置键与原生 Reply Tool
  （`ReplyToolCapture` 注入分支）；回复拆分统一由 `reply_parser` 按规则完成
- **简化分句规则**（只保留三条）：
  1. 总长 > `SPLIT_REPLY_DISABLE_AT`(100) → 整条发送，不拆
  2. 总长 < `SPLIT_REPLY_LOWER`(40) → 按**空格 + 句末标点**（`。！？!?；;`）拆分
  3. 之间 → 整条发送
  - 逗号 / 顿号 / 小数点 / 括号不再作为切点（此前会把 `3.5`、`（气鼓鼓）` 切碎）
  - 单次最多 `SPLIT_REPLY_MAX_MESSAGES`(3) 条，溢出片段进缓存，隔 4~6 秒逐条补发
- `SPLIT_REPLY_SEGMENT_LIMIT` / `SPLIT_REPLY_INTERVAL_MODE` 移除（分段长度改由解析层规则决定）

### 新功能：表情包全链路

- **控制标记剥离进解析层**（与分句开关解耦）：`[STICKER:文件名]` 在 `parse_reply_content`
  第一步就被剥出，文本永不带标记；产出结构化 `SplitSegments.stickers`，发送层据此**单独发图**
  （文本一条、图片一条）
- **三种发表情包通道**（可独立开关）：
  1. 模型文本标记 `[STICKER:xxx]`（`STICKER_MARKER_ENABLED`）
  2. 被 @ / 叫名字回复后按概率附随机图（`STICKER_REPLY_PROBABILITY`，默认 0.10）
  3. **AI 工具调用**（`AI_STICKER_ENABLED`，Web UI「自动化」抽屉）：`sticker_search`
     按关键词检索、`sticker_send` 发图，受群级冷却约束
- 索引侧新增 `STICKER_INDEX_LIMIT`（单次新索引上限）与 `STICKER_INDEX_WORKERS`（并发数），
  支持大目录分批索引；`STICKER_NATIVE_MAX_IMAGES` 控制直看模式下内联的候选图张数
- 表情包描述改为**详细描述**（80–150 字：外观/动作/表情/氛围/适用场景），替换原先 25 字短句

### 新功能：识图双路由

- `VISION_ROUTE_MODE`：`auto`（主模型在白名单 → 自己看图；否则走外部识图）/
  `external`（永远外部）/ `native`（强制主模型直看）
- `NATIVE_VISION_MODELS`：主模型原生识图白名单（逗号分隔）
- `VISION_CHAT_MAX_TOKENS`：直看模式的独立 token 预算（识图推理开销远大于纯文本；
  实测推理型模型单图约消耗 500–3000 reasoning tokens）
- `VISION_REPLY_ON_IMAGE`：纯图片消息（无文本）默认**只识图记上下文、不触发回复**（防刷屏）

### 新功能：接话频率与节流

- `REPLY_PROBABILITY`：接话概率（0~1）
- `MENTION_REPLY_GATE_ENABLED`：@ 门控开关。**默认关**（真实 @ 必回，NapCat 场景）；
  官方桥接部署下桥接器会给每条消息注入 @，开启此键并配合 `REPLY_PROBABILITY` 才能限频
- **@ 召唤绕过节流**：`is_mentioned` / 直接回复 bot 时不再受连回上限与冷却约束
  （节流只约束自发接话）；`MAX_CONSECUTIVE_REPLIES` 默认上限仍为 3 次/封 60 秒可配
- `DEEPSEEK_MAX_TOKENS`：AI 输出 token 上限（此前硬编码 1024）

### 修复

- `reply_dispatch` 分段发送路径补齐表情包标记处理（此前分段消息里的标记会原样发给用户）
- `ai_client` 支持 `file://` 本地图片转 base64 内联（多模态段），GIF 自动取首帧降采样
- 配置读取顺序（db > .env > 代码默认）在长驻看守（watcher）场景下的陷阱说明：
  看守进程持旧 shell 函数会一直用旧环境变量拉子进程，**改配置请走 settings.db / Web UI**

### 文档

- `docs/features/stickers.md` 重写（三通道 + 索引参数 + 描述规范）
- `docs/guides/configuration.md` 补齐新增键与移除键说明
- README 版本与徽章同步

## [2.17.3] - 2026-10-31

### 新功能

- **AI 工具调用全链路审计日志**：每次模型自主调用工具都落日志，含工具名 /
  群 / 用户 / 参数（脱敏截断）/ 成败——`ai_tool_call` → `ai_tool_call_started` →
  `ai_tool_call_completed`，MCP 工具与内置工具同一套事件名
  （`AIClient.chat_with_messages` 签名新增可选 `group_id`/`user_id`，
  向后兼容；内置工具层 `call_tool` 补参数与上下文）

### 优化（日志可读性）

- 配置类启动失败（`validate_config` 抛 ValueError）从「运行异常 + 整段 Python 栈」
  改为一行：`配置错误: <原因>（改正后重启）`
- `apply_persisted` 单键应用失败从 `logger.exception`（刷栈）降为
  一行 warning（含键名/异常类型/原因截断 + 不影响启动）

## [2.17.2] - 2026-10-31

### 修复（启动报错刷屏 + 配置不生效）

- **根因**：14 个键（`AI_SEARCH_ENABLED` / `AI_GROUP_INFO_ENABLED` /
  `AI_PROFILES_ENABLED` / `AI_KNOWLEDGE_ENABLED` / `AI_POKE_ENABLED` /
  `SEARCH_ENGINES` / `SEARCH_MAX_RESULTS` / `SEARCH_TIMEOUT` /
  `SEARCH_CACHE_TTL` / `SEARCH_SAFE_SEARCH` / `SEARCH_BLOCKED_DOMAINS` /
  `SEARCH_SEARXNG_INSTANCES` / `SEARCH_FETCH_MAX_CHARS` /
  `SEARCH_PROOF_REQUIRED`）只在 `SCHEMA` 声明（Web UI 可保存），
  但 pydantic `Settings` **没有对应字段**——`apply_persisted` 的
  `setattr` 直接抛 `ValueError: "Settings" object has no field`，
  启动日志刷一片 `config_persisted_apply_failed`，且用户保存的值
  **重启后被静默丢弃**（配置永远不生效）
- 补齐 `Settings` 字段（默认值与文档一致）；两个列表键
  （`SEARCH_BLOCKED_DOMAINS` / `SEARCH_SEARXNG_INSTANCES`）注册
  before-validator 兼容 .env 逗号写法；`web_search` 读取点兼容
  List / 字符串两种形态
- 新增守卫测试：`SCHEMA` 的每个键必须是 `Settings` 真实字段
  （堵死此类漏申明）+ 列表形态读取测试 + 默认值断言

## [2.17.1] - 2026-10-31

### 变更

- CI 全面升级到 **Python 3.14**（matrix 从 3.9/3.12 收敛为单档 3.14；
  acceptance / compiler 同步；`requires-python >= 3.14`，ruff
  `target-version = "py314"`）——顺带修掉 10 处 `zip()` 缺 `strict=`

## [2.17.0] - 2026-10-30

### 新功能

- **AI 工具层大扩展**（全部默认关，Web UI「自动化」页统一开关）：
  - `group_members`：查看当前群成员名单（昵称/角色）
  - `member_profile`：查看某成员的群友画像（性格/喜好/个人生活/特点）
  - `group_knowledge`：检索本群知识/梗
  - `poke`：戳一戳（护栏：不戳管理员/不戳自己/不戳 Bot；管理员身份实时校验）
  - `web_search` / `web_fetch` 的开关 `AI_SEARCH_ENABLED` 从「配置页·搜索」
    分类迁入「自动化」tab，与其它 AI_* 工具同列
- 新配置项：`AI_GROUP_INFO_ENABLED` / `AI_PROFILES_ENABLED` / `AI_KNOWLEDGE_ENABLED` / `AI_POKE_ENABLED`

### 修复

- 网页搜索 tab：试搜/自检表单提交后页面重载、`<details>` 收起导致按钮「消失」——改为常开
- 自检超时预算：`test_engines` 用 `SEARCH_TIMEOUT`(10s) 作 wait_for 上限，
  但单引擎内部重试链（3 次 × 超时 + 重试间隔）最大 ~34s、SearXNG 串 6 实例 ~48s——
  预算永远不够，自检必然全 TimeoutError。改为 `SEARCH_TIMEOUT × 4`（最小 40s）


## [2.16.0] - 2026-10-30

### 新功能

- **Web UI 新增「自动化」页签**（抽屉内独立 tab）：把原散落在 Qzone / Admin / AI
  分类的 15 个 AI 内置工具层 + QQ空间配套配置集中管理——
  `AI_QZONE_*` / `AI_ADMIN_ENABLED` / `AI_MEMORY_ENABLED` / `AI_TOOL_PROMPT` /
  `QZONE_IMAGE_*` / `QZONE_ENABLED` / `QZONE_DEFAULT_UGC_RIGHT` / `QZONE_HISTORY_*` 等，
  单表单保存（复用 ConfigService 双写 + 热更新）。配置页不再展示这些键。

### 变更

- `Qzone` 配置分类整体迁出（12 键并入 Automation），配置页分类导航少一项;
  `Admin` 分类只剩群管控制台三键


## [2.15.0] - 2026-10-29

### 新功能

- **原生网页搜索（无 key、无 MCP）**：AI 内置工具层新增 `web_search` / `web_fetch`，
  引擎层移植自 dsh-free-search v0.9.14（MIT）的 keyless 部分：
  - 4 个免 key 引擎：DuckDuckGo HTML / DuckDuckGo Lite / Bing / SearXNG（6 公共实例轮询）
  - 失败感知回退链：transient 重试一次、403/429 反爬冷却 60s、总预算 30s
  - Bing 反爬适配（`ck/a` 跳转解包 + 无结果缓存 SERP 判定，issue #38）
  - LRU 结果缓存（TTL 可配 0-5 分钟）、域名黑名单、安全搜索档
  - `web_fetch` 抓正文复用 MCP 同款 SSRF 防线（回环/私网拒绝）
- **Web UI 新增「网页搜索」页签**（抽屉内独立 tab）：引擎状态卡片 + 试搜 + 逐引擎自检（手动触发）

### 优化

- 配置对齐：插件页补 `PLUGIN_LEGACY_CALL_TIMEOUT` / `PLUGIN_LEGACY_CALL_TIMEOUT_MAX` 两键
  （此前只在 .env 可改、WebUI 无入口）

### 变更

- `web_ui.py` 行数门禁 430 → 460（新增搜索 tab 装配）


## [2.14.4] - 2026-10-29

### 优化

- **配置页分类导航不再是一屏气泡**：25 个半透明胶囊改为「折叠一行 + 扁平链接网格」——
  窄屏默认收起（只显示「分类导航 · 当前：X」，点开两列网格），宽屏直接铺开 4 列网格；
  全部零 JS（`<details>/<summary>` 原生）。
- 分组标题的开关状态徽标在窄屏改为灰色文字（`·` 分隔），不再是一排彩色胶囊。
- 分组折叠箭头移到标题左侧（之前靠右会在徽标换行时飘到第二行末尾）。

### 测试

- +2 断言：折叠导航的 DOM 形状（`cats-fold` / 当前分类 / 宽屏网格）与关键 CSS 规则。
- e2e 抽屉用例改名 `test_plugin_panel_drawer_browser.py`：排在 engine 用例之后，
  避免 Playwright 同步 API 抢在 pytest-asyncio 之前占住主线程事件循环。

## [2.14.3] - 2026-10-28

### 修复

- **窄屏导航抽屉点不中 / 被压暗**：遮罩（`.nav-overlay`）原来是 header 的兄弟节点，
  `z-index:50` 直接压在 `.topbar`（`z-index:1`）整层之上——
  抽屉（topbar 内、z-index:60）反而被遮罩盖住：点抽屉按钮实际点到遮罩，抽屉也被压暗。
  修法：遮罩移入 header 内（与抽屉同一层叠上下文），打开时把 `.topbar` 抬到 `
z-index:100`；抽屉 60 > 遮罩 50 才真正生效。

### 测试

- +2 真浏览器用例（tests/e2e/test_panel_drawer_browser.py）：窄屏点 ☰ 后用 `elementFromPoint`
  证明点击命中的是抽屉里的链接（不是遮罩），点页签真的跳转；点遮罩空白处能关闭抽屉。

## [2.14.2] - 2026-10-28

### 测试

- **最小插件矩阵补私聊动作**（tests/sdk 61 条，原 56）：五语言最小插件新增 `dm`
  命令（send_private_message / user_history），新增 test_private_actions_roundtrip ×5，
  断言「插件 → SDK 动作通道 → Sender」整条链路与参数；五个 manifest 补 read_user_info
- **Bot SDK 私聊方法单测**：send_private / get_private_history / private_chat_status
- 文档与报告计数 56 → 61（README / development / capabilities / communication / 最小插件报告）

## [2.14.1] - 2026-10-28

### 修复

- **Ruff 导入顺序 3 处**（v2.14.0 引入，仅静态检查失败）：`web_ui_assets.py`（plugins/private_chat）、
  `web_ui.py`（PrivateChatPanelMixin 位置）、`message_router.py`（private_chat 位置）

## [2.14.0] - 2026-10-28

### 新功能

- **私聊（按 QQ 号完全隔离）**：私聊消息进入独立会话——虚拟会话 key = -QQ 号，
上下文/记忆/人格解析/AI 预算/冷却全部各人独立，互不可见、不与群聊混用。
  - AI 能力与群聊一致：识图、内置工具（QQ空间/记忆）、人格、花语记忆
  - 命令同样可用（/help /memory /forget /profile …），回复自动走私聊通道；群管理指令在私聊里明确拒绝
  - 默认关；允许名单为空时只允许 ADMIN_QQ_IDS；临时会话/陌生人默认拒绝
  - 同一人冷却、上下文条数、私聊记忆开关均可配（PRIVATE_CHAT_*）
- **Web UI「私聊」页**：开关状态、允许名单编辑、每人记忆条数与一键清空（零 JS）
- **SDK/API**：Bot 新增 `send_private` / `get_private_history` / `private_chat_status`；Adapter 新增 `get_private_history`
（OneBot 实现，其余协议明确不支持）；插件动作 `send_private_message` / `user_history` 已有，补齐文档

### 测试

- +14 单元测试（tests/test_private_chat.py）：隔离/允许名单/陌生人/冷却/去重/记忆开关/预算拒绝/命令通道/面板渲染与两个 POST 处理器

## [2.13.0] - 2026-10-28

### 新功能

- **Web UI 导航抽屉（窄屏）**：≤760px 时页签导航收成 ☰ 抽屉，点开从左滑出，点遮罩或跳页签即关闭；宽屏保持一行胶囊。实现是纯 HTML+CSS（隐藏 checkbox + label + :has()），零 JavaScript；旧浏览器不支持 :has() 时用 @supports 兜底退化成可换行胶囊。
- 液态玻璃主题的顶栏磨砂改挂 ::before 伪元素——backdrop-filter 会给 position:fixed 创建包含块，挂在 .topbar 上会让抽屉被限制在顶栏高度内。

### 测试

- +3 单元测试：抽屉标记（checkbox/label/overlay）、CSS 关键规则与 :has() 兜底、11 个页签齐全且无脚本。

## [2.12.3] - 2026-10-28

### 新功能

- **工具使用提示词**（AI_TOOL_PROMPT，默认开）：内置工具启用时，把「什么时候该用哪个工具、红线是什么」作为低优先级补充注入 system prompt——
  - 群管：先用 group_status 自检权限；只在群主/管理员指使时动手；不碰自己与管理员；失败如实说
  - QQ空间：发之前先用 qzone_list_images 看图片描述挑图；第一人称、不提 AI
  - 记忆：需要时用 memory_recall，不编造
  - 工具返回 JSON，ok=false 必须如实告知，不连续重复调用
  - 注入位置在 custom_prompt 之后（严格低于系统安全规则），关掉后只靠工具 schema 自描述

### 测试

- +4 单元测试：说明生成、开关关闭为空、网关确实注入 custom_prompt 且带工具 schema

## [2.12.2] - 2026-10-27

### 修复

- **Ruff 2 条**（v2.12.0 引入，运行时无影响，仅静态检查失败）：
  - ai_tools.py 多余的 Callable 未使用（F401）
  - qzone_auto.py 的 persona 赋值后未使用（F841）——现在真的写进提示词（你就是<人格名>）

## [2.12.1] - 2026-10-27

### 修复

- **启动崩溃**：v2.11.0/v2.12.0 把 message_router.commands.admin_service 与 message_router.ai_tools 的注入写在 MessageRouter 构造之前，启动时 NameError （cannot access local variable 'message_router'），Web UI 起不来；已把两处注入移到路由器构造之后
- 新增静态回归测试 tests/test_main_wiring.py：用 AST 检查 main.py 里 先引用后赋值的变量，防止同类组合根顺序问题再溜进来

## [2.12.0] - 2026-10-27

### 新功能

- **AI 自主工具层**（src/services/ai_tools.py）：模型在一轮对话里可自己调用内置工具，与 MCP 工具同一形状；每个工具都有开关 + 权限护栏 + 配额：
  - qzone_list_images：配图池 + 视觉模型生成的图片描述（按 mtime 缓存，省识图额度）
  - qzone_post / qzone_delete：AI 自己决定发什么、配哪几张图（图片必须来自配图池；每日额度、正文 ≤2000 字）
  - group_status / group_mute / group_unmute：发起人必须是群主/管理员，且 Bot 自己要有管理权限；单次 ≤24h
  - memory_recall：主动回忆当前用户在本群的长期记忆
- **AI 定时自主发动态**（src/services/qzone_auto.py）：按 AI_QZONE_AUTO_INTERVAL_HOURS 让模型自己写说说 + 挑图；必须输出 JSON，解析失败就不发，异常不打断主循环
- 新配置：AI_QZONE_ENABLED / AI_QZONE_MAX_PER_DAY / AI_QZONE_AUTO_ENABLED / AI_QZONE_AUTO_INTERVAL_HOURS / AI_ADMIN_ENABLED / AI_MEMORY_ENABLED / QZONE_IMAGE_DIR / QZONE_IMAGE_INDEX_PATH / QZONE_IMAGE_MAX / QZONE_IMAGE_DESCRIBE_LIMIT（全部默认关或安全默认）

### 架构

- make_tool_caller 增加 extra 层：内置工具 → MCP → 明确错误；网关按需拼装 tools
- 自主发动态逻辑放 service 层（qzone_auto.py），message_router.py 保持 ≤650 行门禁

### 测试

- +19 单元测试（tests/test_ai_tools.py）：开关/schema、识图缓存、路径穿越、发说说额度、群管护栏、工具链顺序、自主发动态 JSON 解析

## [2.11.0] - 2026-10-27

### 新功能

- **群内管理指令（Bot 权限自检 + 禁言/解禁）**：花璃会先查自己在群里的角色，再决定能否管理：
  - `/admin` 查看花璃与自己的群权限（群主 / 管理员 / 普通成员），没权限时给出原因
  - `/mute QQ号 [时长]` 禁言：时长单位 `s/m/h/d`，不写默认 10 分钟，上限 30 天（OneBot 限制）
  - `/unmute QQ号` 解除禁言
  - 权限链：发起人须是群主/管理员（或 `ADMIN_QQ_IDS` 白名单）→ 花璃须有管理员权限 → 平台执行；
    任一步不满足都给出明确原因，不会"喊了没反应"
  - 角色查询带 `ADMIN_ROLE_CACHE_SECONDS`（默认 60s）缓存，不刷平台接口
  - 链路不经过 LLM（`CommandHandler` 直处理），无注入面
- 新增配置 `ADMIN_COMMANDS_ENABLED`（群内指令开关）与 `ADMIN_ROLE_CACHE_SECONDS`（角色缓存）

### 说明

- AI **自主**调用管理动作（LLM 决定禁言）仍未开放：目前只有面板 / 群内指令 / 插件
  `group_manage` 权限三条路径；如需 LLM 自主管理，要单独设计工具与风控

## [2.10.1] - 2026-10-27

### 修复

- **本地路径来源未归一化（同类 bug 一并修）**：面板/插件里填「本地绝对路径」时，参数被原样转发给
  协议端上传器（只认 `file://` / `http(s)://` / `base64://` URI），裸路径会被当成非法来源。
  新增 `src/utils/file_source.py::to_uri_source`（scheme 透传 / 绝对路径补 `file://` / `~` 展开 /
  strict 模式拒相对路径），并修两处：
  - **QQ空间说说图片**：`/sdcard/a.jpg`、`~/a.jpg` 自动转 `file://`；相对路径明确报错
    （原提示文案同步为「本地绝对路径（自动转 file://）」）
  - **群头像** `set_group_portrait`：本地绝对路径同样归一化；base64 裸串等其它形态原样透传

### 测试

- +4 单元测试：归一化 helper 语义、QQ空间校验与发布链路传的是 `file://`、群头像透传

## [2.10.0] - 2026-10-27

### 新功能

- **Bot 群管理控制台**（Web UI「群管理」页签 + SDK 群管扩展）：
  12 个操作——设为/取消管理员、禁言/解禁、踢人（可选拒绝再加群）、改群名片、
  改群名称、设专属头衔、全员禁言开关、禁言列表、退出群聊（群主可解散）。
  服务层 `GroupAdminService`（`src/services/group_admin.py`）统一参数校验与错误收敛，
  面板零 JavaScript；对应 NapCat 实测动作见 `docs/reference/napcat-admin-qzone.md`
- **QQ空间**（Web UI「QQ空间」页签 + SDK `qzone_*`）：
  发说说（正文 + 最多 9 图，支持 file:// / http(s):// / base64://；权限 1/4/16/64/128，
  16/128 需权限对象）、按 tid 删除、本机发布历史（`data/qzone_history.json`，原子落盘）。
  底层为 NapCat `send_qzone_msg` / `delete_qzone_msg` 扩展动作
- **SDK 扩展**：`Bot.set_group_admin / kick_with_reject / get_group_shut_list / leave_group /
  set_group_whole_ban / set_group_card / set_group_name / set_group_special_title /
  qzone_publish / qzone_delete`；`BotAdapter` 新增对应能力接口（默认 UnsupportedOperationError）
- **插件 API 扩展**：`group_shut_list / group_leave / qzone_publish / qzone_delete`
  （新权限 `qzone`；`group_leave` 走 `group_manage`），插件 SDK 门面同步补齐

### 配置

- 新增 `ADMIN_CONSOLE_ENABLED` / `QZONE_ENABLED` / `QZONE_DEFAULT_UGC_RIGHT` /
  `QZONE_HISTORY_PATH` / `QZONE_MAX_HISTORY`（全部进 SCHEMA，配置页可改）

### 测试

- 新增 18 个单元测试：群管操作分发/校验/异常收敛、空间权限校验/发布/删除/历史、
  Adapter 能力映射、两个新面板的零 JavaScript 契约

## [2.9.1] - 2026-10-25

### 修复（架构审计四项）

- **摘要/画像接入共享 AI 预算**：兑现 v2.8.0「摘要调用计入共享 AI 预算」的承诺——
  `BudgetManager` 新增 `spend()`（后台任务专用：计入全局/群级计数、不通知）；
  `DailyDigestService` 与 `MemberProfileService.extract_from_day` 加预算闸门
  （全局/群级额度耗尽时跳过、缓冲保留，与 MemeSummary 同款），调用后 `spend()` 计入
- **AiGateway nicknames provider 缺陷**：第三分支此前返回 persona_manager，
  传裸 store 实例时 `_ns.get(...)` 崩溃；改为与 style_rules 同款的单层包装
- **跨记忆协调**：画像注入按当前发言人过滤与其长期记忆矛盾的字段
  （复用 `MemoryManager._is_contradiction`：记忆「戒奶茶了」⇔ 画像「喜好: 奶茶」
  时以记忆为准剔除该字段；记忆读取失败不阻塞注入）
- **存档日界与摘要时区**：`archive_message` 文件名改用 `raw_time` 定日界
  （午夜跨秒消息不再进错日期文件）；`load_archive_day` 接受调用方传入的
  `DIGEST_TIMEZONE`（此前硬编码 Asia/Shanghai）

### 测试

- 新增 12 个单元测试：预算耗尽跳过/计入、群级额度、无预算兜底、
  记忆矛盾过滤（含他群成员不受影响）、存档日界、nicknames provider 修复回归

## [2.9.0] - 2026-10-25

### 新增：群友画像（PROFILE_*，默认关）——性格/喜好/个人生活/特点的长期记忆

记忆体系补上第三层：花璃每天凌晨摘要之后，用**同一段当天对话**多跑一次
结构化提炼，给当天有表现的群友建立/更新画像（性格 / 喜好 / 个人生活 /
特点），之后群聊时把本群最近活跃成员的画像块注入对话上下文。

与既有记忆互补：记忆库是按用户的事实便签、花语记忆是语义向量检索、
画像是按群的**结构化人物档案**（每日集中提炼 + merge 语义更新）。

- **merge 语义**：新提到的字段覆盖旧字段，没提到的保留；超过
  `PROFILE_SECTION_TTL_DAYS`（默认 30 天）没更新的字段自动淘汰——
  「上个月说过喜欢 X 但一个月没再提」就不再当作画像
- **注入链路**：AiGateway 按群读取 → AIClient 透传 → PromptBuilder 注入
  【不可信数据区】（声明优先级低于安全规则，与花语记忆同处理）
- **安全**：提取来源是模型输出（不可信数据），落库前每个字段过代码层
  闸门（QQ 号 / 注入句式 / 指令关键词 / 换行 / 超长一律拒收），注入前再
  清洗一次兜底手工改库；画像失败（AI 故障 / JSON 解析失败）不影响摘要主流程
- **管理面**：Web UI 新增「群友画像」页（按群查看 / 手工修正 / 删除 /
  清空），群内 `/profile` 查看花璃对自己的画像
- 存储独立 SQLite 库（`PROFILE_DB_PATH`，按群×用户隔离，字段级时间戳）

### 增强：每日摘要全量化 + 分层数据源（承接 v2.8.0）

- digest 缓冲拉到 12000 条/群、摘要喂全量文本（1M 上下文模型可直接全量）
- `chat_once` 新增 `max_tokens` 参数（摘要/画像等离线任务按需提高输出上限）
- 上下文进缓冲时传全文（`digest_text`）：工作 deque 仍存截断文本，
  摘要数据源拿全文
- `DIGEST_SOURCE` 分层设计：`buffer`（默认，零依赖）/ `archive`
  （读隐私存档 txt，跨重启完整；存档无料时自动回落 buffer，不硬耦合存档开关）

### 文档与配置

- `config_schema` 新增 5 个 `PROFILE_*` 配置项（Context 分类，Web UI 配置页、
  .env 模板与 `.env_example` 同步收录）
- `docs/guides/configuration.md` 新增「群友画像」接入段

### 测试

- 新增 25 个单元测试：存储 CRUD / merge 语义（覆盖/保留/字段级 TTL 淘汰）/
  注入块渲染 / 提取链路（成功/围栏容错/清洗闸门/AI 故障降级/非法 JSON）/
  手工编辑 / `/profile` 命令输出
- 架构 Gate 白名单收录新面板文件（`webui_panels/profile_panel.py`）


## [2.8.0] - 2026-10-23

### 新增：每日凌晨群聊摘要（DIGEST_*，默认关）

移植 DSH compaction 的核心设计，让花璃可以**长期挂着不重启**：
上下文不再是 300 条后的断崖式失忆，而是每天凌晨把当天的对话压缩成
一份滚动摘要，连续累积成跨周/跨月的群聊记忆。

- 凌晨定点触发（本地时区，默认 00:00；`DIGEST_AT_HOUR/MINUTE/TIMEZONE` 可调）
- **嵌套合并语义**：已有摘要作为 PRIOR checkpoint 被 merge 而非照抄
  —— 上下文里永远只有一份摘要，连续运行几个月不堆叠、不爆膨
- **既定背景** preamble：模型把摘要当背景而非要复述的稿子
- **收敛检查**：摘要不得比原文还长，否则拒写
- 摘要落地三处：deque 头部独立 checkpoint（跨重启恢复，SQLite 持久化）+
  指定目录 txt 导出（`DIGEST_EXPORT_DIR`，人读副本）
- 预算与降级：摘要调用计入共享 AI 预算；失败保留缓冲下轮重试；
  安静群（不足 `DIGEST_MIN_MESSAGES` 条）自动跳过
- 摘要条目独立于 deque 扫描：主动聊天概率窗口不受污染（集成暗坑已覆盖测试）

### 文档与配置

- `config_schema` 新增 10 个 `DIGEST_*` 配置项（Context 分类，
  Web UI 配置页与 .env 模板自动收录）
- `docs/guides/configuration.md` 新增「每日群聊摘要」接入段

## [2.7.0] - 2026-10-24

> 本版为**修复 + 能力版本（MINOR bump）**：按 v2.6.0 的两份审计（语义冲突 C1–C8、架构链路 W1–W9）
> 把分段/流式链路补齐到真正可用；新增「本机回环模型免密钥」。兼容性：全部新开关默认值与
> v2.6.0 一致或更宽松（只放宽启动校验），旧路径行为零变化。

### 修复 —— P0（丢消息 / 记忆泄漏）

- **C1 冷却计数 × 分段发送**：一轮分段回复 = 一次逻辑发言。此前每段各记一次连续回复，
  第 3 段发完后群被静默 60 秒，**用户下一句话被吞**。现在整轮只计一次（`ReplyPlan.count_as_one`），
  上下文也记合并文本一条，不再出现「半句 半句」碎片。AI 自主多条（MULTI_REPLY）保持原语义。
- **C4/W3 流式绕过 parse_reply_content**：`MEMORY_JSON:` 行此前会**原样发给用户**且记忆不落库。
  新增 `reply_parser.split_memory_lines`，流式逐段剥离，记忆照常写回。

### 修复 —— P1（功能休眠 / 上限被放宽）

- **C2 段长默认 40 = MAX_REPLY_LENGTH**：切分功能事实上从不触发。默认改为 **200**，并在
  `SPLIT_REPLY_ENABLED=true` 时给人设注入「可以写长、用换行分段」提示，让模型输出与切分上限对齐。
- **C3 MULTI_REPLY 上限被 SPLIT 接管**：两开关同开时 AI 多条防刷屏上限从 3 被放宽到 8。
  引入 `SplitSegments`（list 子类）区分来源，两条链各用各的上限。
- **C5 段间隔消解流式及时性**：分段/流式段此前仍按 1.5~4 秒随机间隔发送，8 段要等 12~32 秒。
  新增 `SPLIT_REPLY_INTERVAL_MODE`（默认 `none` = 立即发送）。
- **C7 sender 二次截断**：只开 STREAM 时，最长 200 字的流式段被按 40 再砍一刀并加「...」。
  `Sender._reply_limit()` 现在感知 STREAM。
- **C6 查重/表情包只看首段**：列表回复的 `[STICKER:]` 标记出现在第 2 段会当正文发出去。
  流式与整轮路径都改为逐段处理。

### 修复 —— 架构链路（W 系列）

- **W1 Layer B 实为「攒完再发」**：`collect_stream_segments` 把全部段收齐才返回，
  首句早到的时间被完全丢弃。重写为真·流式：每刷出一段**立即发送**，收尾不再补发。
- **W2 流式绕过人格/群梗/花语记忆/熔断**：`guarded_stream` 此前只有预算闸门。现在与
  `guarded_chat` 共用 `_enrich_base_kwargs` / `_enrich_attempt_kwargs`（人格、管理员规则、
  群梗、自定义 prompt、花语记忆、群昵称、群风格规则全在），并补上 provider/群级熔断的准入与回写。
- **W4 流式空产出自罚双倍预算**：三态结果（ok/empty/error）区分处理——成功但空走兜底，
  不再触发第二次完整请求。
- **W5 流式失败 + 降级双扣预算**：新增 `BudgetManager.refund`（含用户限速时间戳回退），
  流式失败时回退，降级路径只扣一次。
- **W1 半途失败重复刷屏**：已发出部分段后异常，现在只补记账、**不**降级重发整轮。
- **W6 一致性门禁盲区**：新增 `_LOCAL_ACTIONS` 表（split_reply / split_message / merge_message）
  与 permissions 对账测试，本地动作也受门禁约束。
- **W8 SDK 夹具副本**：新增断言「插件夹具副本的公开方法 ⊂ 本体」，防止幻影 API。
- **W9 Termux 环境变量未文档化**：`LD_PRELOAD` / `TERMUX_APP__LEGACY_DATA_DIR` / `PERL5LIB`
  的用途与症状写进 install-termux.md 与插件开发指南。

### 新增 —— 本机回环模型免密钥

- `DEEPSEEK_API_URL` 指向 `127.0.0.1` / `localhost` / `::1` 时，`DEEPSEEK_API_KEY` **可留空**：
  自建 Ollama / llama.cpp / vLLM / LM Studio 等通常不校验密钥，不再强制填假 Key。
- 空密钥时**不发送** `Authorization` 头（此前会发非法的 `Bearer `）。有密钥时行为与历史完全一致。
- 新开关 `AI_ALLOW_LOOPBACK_NO_KEY`（默认 `true`）：设为 `false` 恢复「回环也必须填 Key」的严格模式。
- 三入口齐备：`config.py` 默认值 / `.env_example` 与首次释放的模板 / Web UI 配置项与用户状态页
  （后者把这类模型显示为「本机回环 · 免密钥」，不再误报「未配置 Key」）。
- 覆盖范围：聊天、流式、工具调用、视觉识图、引战检测统一走 `utils/llm_headers.auth_headers`。
- 局域网地址（`192.168.x.x` 等）**不算**回环，仍要求密钥。

### 工程护栏

- message_router.py 仍为 **650 行**（护栏上限），ai_client.py 408 行（≤430）；
  新增模块：`utils/llm_headers.py`，`core/stream_reply.py` 重写为真流式编排。
- 四层测试分离不变；新增 `tests/test_loopback_model.py`（24 项，覆盖 URL 判定 / 请求头 /
  启动校验 / 模板 / Web UI 状态），`tests/test_reply_stream.py` 扩到 27 项（真流式时序 / 三态 /
  记忆剥离 / 逐段表情包），`tests/test_reply_splitter.py` 21 项（C1/C3/C5 语义）。
- 文档回填：本次改动后 CI 实测数字见 `docs/guides/development.md`（数字来自真实测试输出）。

## [2.6.0] - 2026-10-20

> 本版为**功能版本（MINOR bump）**：长回复处理对齐 dsh-qq-bridge——Layer A 边界感知
> 切分替代「超长截断 + 省略号」，Layer B 流式分句缓冲（边生成边按句发送）。
> 兼容性：全部新能力**默认关闭**（SPLIT_REPLY_ENABLED / STREAM_REPLY_ENABLED 均默认
> false），旧路径行为零变化；插件 SDK API 只做加法（新增 split_reply 动作）。

### 新增 —— 长回复边界切分（Layer A）

- **替代 40 字硬截断**：SPLIT_REPLY_ENABLED=true 时，超过段长上限的回复按
  「换行 → 句尾标点 → 逗号 → 空格 → 硬切」优先级切多条独立消息发送，**内容零丢失**、
  不再附加「...」；默认 false = 旧行为（截断 + 省略号）。
- 新增配置：SPLIT_REPLY_SEGMENT_LIMIT（段长上限，默认对齐 MAX_REPLY_LENGTH）、
  SPLIT_REPLY_MAX_MESSAGES（最大条数，防爆屏，默认 8）。
- 切分段不受 MULTI_REPLY_ENABLED 门控与 clamped(1) 影响（切分已是正确形态）；
  发送层 Sender 感知 SPLIT 段长上限，不再二次截断。

### 新增 —— 流式分句缓冲（Layer B）

- STREAM_REPLY_ENABLED=true 时，AI 回复走 SSE 流式：token 增量进句子缓冲，
  命中句尾标点/换行且达最小长度（或达上限）刷出整段，逐段发送；逐 token 到达
  不会在聊天框刷出单词碎片。
- 新增配置：STREAM_REPLY_MIN_FLUSH（默认 8）/ STREAM_REPLY_MAX_FLUSH（默认 200）。
- 流式与整轮请求共用 guarded 准入（预算 / 熔断 / 退避）；流式任何异常自动降级到
  原整轮路径（复用重试体系，不吞错）。

### 新增 —— 插件 SDK 能力透出与最小认证

- **split_reply 动作**：插件可调用 Layer A 边界感知切分（与 split_message 的
  硬切互补）；SDK 方法 bot.split_reply(text, limit)。
- **ai_stream 升级**：从「整轮拿完按 64 字假切片」改为**真实 SSE 流式 + 句子缓冲**，
  chunks 为按句刷出的整段（响应 shape 保持兼容）。
- **最小化插件认证**：split_reply 归入 read_message 权限（与 split_message 同级，
  纯本地语义）；ai_stream 保持 ai_chat；动作→权限映射由运行时校验，manifest 声明。

### 工程护栏（不提高上限，超限即拆分）

- message_router.py 通过抽出 stream_reply / memory_hook 模块压回 **650 行**；
  ai_client.py 408 行（≤430）；新增模块：core/reply_splitter.py、
  core/stream_reply.py、core/memory_hook.py、services/ai_streaming.py。
- 单测 +32：tests/test_reply_splitter.py（16）、test_reply_stream.py（14）、
  test_sdk_split_reply.py（7，SDK 动作与权限映射），含用户实测 case（85 字三行
  日记）零丢失回归。

### 修复

- 发送层截断上限统一为 _reply_limit()：SPLIT 开关下取段长上限，避免对已切分的
  段二次截断。

## [2.5.0] - 2026-09-30

> 本版为**功能版本（MINOR bump）**：MCP 认证能力升级（五种认证方式 + 全链路脱敏）与一轮
> 生产接线闭合（Blossom Memory 的 PostgreSQL 后端、多实例适配器装配层）。
> 兼容性：旧 `MCP_SERVERS` 配置**零迁移继续可用**，`MCP_ENABLED` 与 legacy 单 server 字段不变，
> 公开 SDK API 只做加法；配置项新增 5 项（默认空 = 旧行为）。

### 新增 —— MCP 认证（五语言 SDK 同步）

- **五种认证**：无认证 / `bearer` / `api_key`（自定义 header 名，缺省 `X-API-Key`）/
  `header`（自定义 name+value）/ `basic`；每个 server 内嵌 `auth` 对象
  （`{"type":"bearer","token":"…"}`），缺省或 `null` = 无认证。
- **fail-fast**：未知 type、缺必填字段、header 名非法、header 值含 CR/LF/NUL、覆盖协议保留头
  → 启动即报错，绝不静默降级为「无认证照常连」。
- **注入点唯一**：`initialize` / `tools/list` / `tools/call` 与 session 后续请求全部经
  `McpClient._rpc` 的 `headers = self._auth.apply(headers)`；认证层覆盖同名普通 header。
- **单 server 环境变量兼容**：`MCP_AUTH_TYPE` / `MCP_AUTH_TOKEN` / `MCP_AUTH_HEADER` /
  `MCP_AUTH_USERNAME` / `MCP_AUTH_PASSWORD`（`MCP_SERVERS` 为空时生效）。
- **五语言 SDK facade**：`bot.mcp`（Python）· `ctx.mcp`（TypeScript）· `ctx.MCP()`（Go）·
  `ctx.mcp()`（Rust）· `ctx.mcp()`（Java）→ `servers / tools / call / status / auth`；
  认证状态只回 `none` / `configured` / `error`（运行期 `authenticated` 由 `status` 给出），
  **任何语言都拿不到 token / password**。

### 安全

- 凭据只出现在请求头：**不进 URL、不进日志与错误信息、不进插件 SDK 返回值**；
- Web UI 默认掩码 `********`，编辑时**留空 = 保持原值**，显式勾选才删除；
- 自定义 header 名/值做 CRLF / Header Injection 校验，并禁止覆盖 `Content-Type` /
  `Accept` / `Content-Length` / `Host` / `Mcp-Session-Id`；
- SSRF 与权限校验一个都没放松：回环地址仍需 `MCP_ALLOWED_HOSTS` 白名单，
  `mcp_*` 动作仍需 `http_request` 权限；插件拿不到凭据、也改不了认证配置。

### 修复 —— 生产接线（从生产副作用反向验证）

- **Blossom Memory 的 PostgreSQL 后端接上了**：此前 `STORAGE_BACKEND=postgres` 时花语记忆
  仍会自建 SQLite（配置项影响不到实现）；现在显式注入 `PostgresBlossomMemoryRepository`，
  缺 `DATABASE_URL` 或连不上库直接启动失败，**绝不静默回退 SQLite**。
- **多实例装配层进入生产启动路径**：`InstanceRegistry` / `AdapterInstance` 此前只有测试调用；
  现在组合根持有 registry 并管理 `connect_all` / `disconnect_all` 生命周期，Core 仍只见
  `InternalEvent` / `MessageSender`（加第二个实例不需要改 Core，也没有全局单例）。
- **契约实现的 websockets 兼容**：`src/transport/transports.py` 写死的 `extra_headers` 在
  websockets 14+（实测 17.1）会直接 `TypeError`；改为新参数优先 + 旧参数回退。
- **`EventDispatcher` 公开声明**：生命周期与「不是 Plugin Bus」的边界写进模块头，
  并在 `src/sdk/__all__` 导出。

### 测试与证据

- 新增 **130 条** MCP 认证用例（含真 socket 端到端 + 五语言真进程验收）与 **14 条**接线/契约用例；
- 本机全量 **2353 passed / 169 skipped**（2 个失败为本机 ruby/perl 插件环境问题，CI 绿）；
- CI（`CI` + `Acceptance` 七个作业）全部 success；
- 报告：[MCP 认证最终报告](docs/reports/mcp-auth-final-report.md) ·
  [生产链路报告](docs/architecture/production-wiring-report.md) ·
  [接线审计](docs/architecture/production-wiring-audit.md)。

## [2.4.0] - 2026-09-29

> 本版为**工程质量版本（MINOR bump）**：一轮结构重构（上帝类拆分 + 死代码清理 + 有证据的
> 性能优化）与一轮加固（旧插件通道防护 + 审计日志轮转 + 热点路径优化）。
> 兼容性：默认行为、公开 SDK API、插件权限语义、AI 预算/重试/熔断语义全部保持；
> 配置项只做加法（新增 3 项，默认值等于旧行为）。

### 修复 —— 用户可见缺陷

- **群特色昵称 / 群专属发言规则恢复生效**：此前判断取的是 `kwargs.get("group_id")`，
  而 `group_id` 是 `guarded_chat` 的位置参数 → 两处判断恒假，功能实际不可用。
- **WebUI 4 条断链**：`group_style_rules` 未注入 `WebUIServer`；`POST /panel/nicknames` 与
  `POST /panel/knowledge/config` 无路由；插件 DSL 的默认 `/panel/plugin-actions` 无路由。
  同时给两个未鉴权的 panel handler 补上 `_check_token`（此前未登录也能提交表单）。
- **`received_messages_total` 同名不同 schema 的重复注册**不再吞掉 `post_type` 标签。
- **`runtime.py` 两处裸 `create_task`** 改为登记引用 + 关闭时 cancel/await
  （消除 `Task was destroyed but it is pending!`）。
- `webui_render/__init__.py` 的 `__all__` 补上未导入的 `hex_to_rgb`（`import *` 不再 AttributeError）。
- 花语记忆每日计数跨天清理：`(group_id, date)` 键不再单调增长。

### 加固 —— 旧插件通信通道

- **hop 环保护**：`plugin_call / plugin_event / plugin_service` 复用 Core Router 同一套 hop 机制
  （`MAX_HOP_COUNT=8`），不再只有「不能调用自身」一层防护；A→B→A 之类的递归会被拦下。
- **超时可配置 / 可协商**：`PLUGIN_LEGACY_CALL_TIMEOUT`（默认 **3**，等于历史硬编码值）、
  `PLUGIN_LEGACY_CALL_TIMEOUT_MAX`（默认 30）；插件可在 payload 里请求更短/更长的超时。
- **可观测**：`plugin_legacy_calls_total{result}` 指标 + `loop / timeout / error` 三类日志（不含 payload）。

### 新增 —— 配置项

| 配置项 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `AUDIT_LOG_MAX_MB` | `0` | 审计日志轮转上限（MB）；0 = 不轮转（与旧版一致），>0 时 `audit.log → .1 → .2` 原子滚动 |
| `PLUGIN_LEGACY_CALL_TIMEOUT` | `3` | 旧插件通道单次投递超时（秒） |
| `PLUGIN_LEGACY_CALL_TIMEOUT_MAX` | `30` | 旧插件通道超时上限（秒） |

### 性能 —— 每条都有 benchmark 或调用次数对比

- **上下文崩溃备份移出事件循环**：200 群 × 50 条规模下，同步全表重写 **407.5 ms → 0 ms 阻塞**
  （改 `asyncio.to_thread` + 串行锁；期间 1 ms ticker 推进 578 次）。
- **预算闸门前置**：被预算/限速拒绝的请求不再构建上下文与表情包上下文（各 1 次查询 → **0 次**）。
- **请求级 Persona 缓存**：一次逻辑请求的人格解析由 2 轮降为 **1 轮**（每轮最多 4 次 SQLite），
  仅请求内复用，Web UI 改人格后下次请求即生效。
- **HTTP keepalive 启用**（`max_keepalive_connections` 0 → 5，`keepalive_expiry=30s`）：
  服务端设 `TCP_NODELAY` 时，20 次串行请求 412.8 → **125.5 ms**（RTT≈0）、1914.4 → **206.8 ms**（RTT=80ms）。
- 引战关键词表预计算（每次检测省 42.9 µs）、`_manifest_of` 缓存命中不再重新序列化（16.82 µs → 0）。

### 重构 —— 结构与死代码（等价性证据见 `docs/architecture/refactor-final-report.md`）

- `PluginManager`：WebUI 宿主搬到 `src/plugins/webui_host.py`（540 行）、定时任务搬到
  `src/plugins/scheduler.py`；`context_manager.py` 307 → 154 行（备份存储层独立）。
- 新增 `src/services/reply_parser.py`、`src/services/privacy_archive.py`、`src/core/context_backup.py`。
- 删除 `old_ai_tmp.py`（762 行，拆分前的旧单体）、`src/utils/logger.py`、`AiGuardMixin` 等
  一批零引用代码；删除均先查引用链。

### 工具

- 新增 `scripts/check_imports.py`：本地兜底检查器（import 组序 / F401 / F811 / F821 / 行尾与末尾换行 /
  B007），覆盖本机装不上 ruff 的场景；全仓 363 个文件 0 问题。

### 测试

- 本地全量：**2203 passed / 141 skipped / 1 xfailed**（15 项失败为本机环境缺项：httpx stub、
  ruby/perl 运行时、需真实网络的 URL 安装，与基线逐条相同）。
- CI 三件套（`CI` / `Acceptance` / `Push on main`）全绿。


## [2.3.0] - 2026-09-26

> 本版为**功能版本（MINOR bump）**：插件平台第二阶段（多语言 SDK 实测 + 插件间通信 + Plugin WebUI）、
> 版本号规范化与文档体系整理。兼容性：只做加法 —— 既有插件、既有 action/权限语义、既有协议方法全部保持可用。

### 新增 —— 多语言 SDK 最小化插件实测（任务书《插件测试》）

- **最小插件** `examples/multilang-sdk/{python,typescript,go,rust,java}/`：一个语言一个极简插件，
  只依赖该语言 SDK，统一语义 `ping/get_info/echo/slow/boom/seen` + `test.event` +
  `/sdk@<自己> <命令>`（ping/info/echo/seen/call/route/chain/errors），结果用
  `{"type":"send_message","payload":{…}}` 动作回给引擎；Build 与 Load 分开
  （`build.sh` 真编译进 `.build/`，`run.sh` 只 exec 产物）。
- **实测入口** `tests/sdk/`：真仓库 + 真引擎公开 API（`discover/enable/start_all/dispatch_event/shutdown`）
  + 真插件进程，不 mock 插件、不绕过 SDK 直连 Runtime、不调用 Core 内部 API；覆盖
  Build/Load/Ready/Ping/Info/Echo/Event/Call/Error/Permission/Shutdown 十一行 +
  七条跨（同）语言链路（最低验收 TS→Go / TS→Java / TS→TS）+ 独立启动探针（含子进程 stderr）。
- **SDK 补齐**：Python runner 现在会把**任意事件类型**（如 `test.event`）分派给
  `on_<event>` / `on_event` 钩子（此前只认 6 个内置事件名，自定义事件被静默丢弃）；
  Java 最小插件用 `onEvent` 注册引擎事件（`on()` 是插件间事件订阅）。
- **CI**：新增 SDK 语言矩阵步骤（`pytest -q -s tests/sdk/`，go/rustc/javac/node 真编译真运行），
  全量 pytest 用 `--ignore=tests/sdk` 避免重复构建。
- 文档：`docs/plugin-sdk-minimal-test.md`（契约）、`docs/plugin-sdk-minimal-report.md`
  （§十七 验收表 + §十八 17 问）、`examples/multilang-sdk/README.md`。

### 新增 —— Plugin-to-Plugin 通信（任务书《通信》：协议 + Core Router + 五语言 SDK）

- **协议模型**（`src/plugins/comm.py`）：五类消息 CALL/RESPONSE/EVENT/ERROR/CANCEL 严格区分；
  请求/响应/错误模型；12 个结构化错误码（§二十一 十个 + §十七 `PLUGIN_UNAVAILABLE` +
  §二十二 `PLUGIN_CALL_LOOP`）；语言无关数据类型（含 `{"$bytes":...}` 二进制引用）与
  Normalized DTO（Message/User/Group/File/Image/Event/Context）；`trace_id`/`call_id`/`hop_count` 环保护。
- **Core Router + Communication Bus**（`src/plugins/router.py`）：身份（plugin_id/runtime/version/
  protocol_version/instance_id）、实例寻址（`plugin_a` / `plugin_a#instance1` / 任意健康实例）、
  生命周期结构化错误、权限门、超时（**不杀进程**）、CANCEL、事件广播、真实统计。
- **权限**：与既有 Permission 系统同一套 —— `plugin.call.<target>` /
  `plugin.call.<target>.<method>` / `plugin.call.*` / `plugin.emit`；
  manifest 校验接受动态键；LOCAL 通路同样先过权限（§十五）。
- **五语言 SDK**：`plugin.call/emit/on/expose/cancel`（命名按各语言习惯，语义完全一致），
  入站三方法分派、结构化错误映射、trace/hop 自动传播、嵌套等待不丢消息；能力声明 11 → 14。
- **引擎接线**：反向 op `plugin.call/plugin.emit/plugin.cancel`（身份按连接决定，插件自报
  source 一律被覆盖）；`PluginRuntime.comm_request` 让插件间投递可并发（插件因此可重入，
  A→B→A 的回环才能被环保护真实观察到）；initialize 上下文补上 plugin_id/instance_id。
- **测试**：`tests/test_plugin_comm_model.py`（86，模型层）、`tests/test_plugin_comm_bus.py`
  （17，真子进程真 Core：权限拒绝不投递 / 超时 + CANCEL / A↔B 环保护 / 实例寻址 / WebUI Action 驱动
  插件间调用）、`tests/test_plugin_comm_paths.py`（Python→Go、TS→Java、TS→TS 三条验收路径）、
  `tests/test_plugin_sdk_contract.py` 新增五条跨语言 comm 向量用例。
- **文档**：新增 `docs/plugin-communication.md` 与 `docs/plugin-communication-report.md`；
  `plugin-protocol.md` / `plugin-sdk-capabilities.md` / 四份 SDK 文档同步（可选能力 11 → 14）。
- 兼容性：协议只做加法（新增可选能力组 `plugin`，未声明的能力引擎不会调用）；
  旧的 `plugin_call` / `plugin_event` action 路径与 `plugin_admin` 粗粒度授权行为不变。

### 新增 —— Plugin WebUI 第二阶段验收（真服务器 + 真浏览器 E2E）

- 专用三页测试插件 `examples/plugin-webui-test/`（index / settings / communication，零 JavaScript）与
  五语言最小 WebUI 页面（同一套 `webui.page/action/asset` API）
- `tests/webui/`（102 条）：真 WebUIServer + 真 PluginManager + 真插件进程黑盒 HTTP —— 页面/静态资源、
  结构化错误（PLUGIN_NOT_FOUND / METHOD_NOT_FOUND / TIMEOUT / PLUGIN_ERROR / PERMISSION_DENIED）、
  Config round-trip、WebUI → plugin.call → 另一个插件 → 回页面、事件往返、路径穿越/跨插件隔离/Secret/XSS
- `tests/e2e/`（真 Chromium，CI 21 条）：§8 DOM 断言（document.title / plugin-name / plugin-status /
  settings-form / communication-panel）与三条跨语言链路（Python→Go、TS→Java、Go→Rust）
- 文档：`docs/plugin-webui-test.md`、`docs/plugin-webui-report.md`（Gate A–R 逐条 + QQ/P2P=BLOCKED 单列）

### 变更 —— 版本号规范化（SemVer）

- 2.2.2 之后的历史版本号（2.2.22 / 2.2.222 / 2.2.2222 / 2.2.22222）不符合语义化版本，已重编号为
  **2.2.3 / 2.2.4 / 2.2.5 / 2.2.6**；GitHub Release 的 tag 与标题同步更名（资产内容不变）
- 本版（插件平台第二阶段 + 文档整理）为 **2.3.0**（新功能 → MINOR）

### 变更 —— 文档体系整理

- 全部 `docs/**.md` 重新校对：过时徽章 / 测试数 / 版本号 / 功能清单改对，删除重复与失效内容，保留最大信息量
- **插件开发部分重写为"不看源码即可写插件"**：manifest 全字段、五语言 API 对照、权限全表、存储与配置、
  Plugin WebUI、插件间通信、错误与调试、打包与安装、13 种语言最小实现清单

### 修复 —— 插件运行时关停的生命周期缺陷（实测发现）

- **即发即忘的 shutdown 任务没人收**：`PluginManager._stop_runtime()`（同步函数，disable /
  uninstall / 升级 / refresh 都会走）先把 runtime 从 `_runtimes` 摘掉，再
  `create_task(rt.shutdown())`；`PluginManager.shutdown()` 只遍历 `_runtimes`，于是这个任务
  成了孤儿 —— 事件循环关闭时 asyncio 报 `Task was destroyed but it is pending!`
  （`runtime.py:135/141`；实机跑 `pytest tests/webui` 出现 6 条），且 `_kill()` / `_cleanup()`
  可能没跑完（子进程退出状态没人收、reader/stderr 任务没取消）。
  修：`asyncio_create_task()` 返回 Task，`_stop_runtime()` 登记进 `_shutdown_tasks`，
  `shutdown()` 末尾 `_drain_shutdown_tasks()` 等待并（超时则）cancel 收干净。
- **注定失败的优雅停机**：transport 已被 `close_transport_now()` 同步关闭后，`rt.shutdown()`
  仍会发 `shutdown` 请求 —— 管道已断，请求永远等不到响应，白等一个 3 s 超时再 `_kill()`。
  修：新增 `PluginRuntime.transport_closed()`，已关时跳过请求；`_kill()` 在 transport 已关时
  用更短的等待（0.5 s）避免挂住事件循环关闭。
- 回归用例：`tests/test_plugin_manager.py::test_stop_runtime_shutdown_tasks_are_drained_on_shutdown`、
  `tests/test_plugin_runtime.py::test_shutdown_skips_graceful_request_when_transport_closed`
  （两条在修复前的代码上都会失败，已实测）；`tests/webui/conftest.py` 收尾时再 cancel + gather
  一次残留任务做兜底。

**版本速览**：2.3.0 · 2.2.6 · 2.2.5 · 2.2.4 · 2.2.3 · 2.2.2 · 2.2.0 · 2.1.4 · 2.1.2 · 2.1.1 · 2.1.0 · 2.0.1 · 2.0.0 · 1.7.0 · 1.6.0 · 1.5.0 · 1.4.0 · 1.3.0 · 1.2.0

---

## [2.2.6] - 2026-09-25

> 维护性更新：**无破坏性变更** —— 安全整改 + 原生多条回复 + Milky 能力补齐 + Web UI 修复 + 文档；
> 新能力均默认关闭，关闭时行为与之前完全一致。

### 安全 —— Code Scanning 全量审计（6 类真漏洞修复并关闭）

- 逐条审计 7 类规则共 56 条 open 告警：修复 6 类真漏洞，18 条已举证误报经 API 标记 `dismissed`，其余 32 条如实保留为 open 并标注「暂时无法证明」——**不以清零为目标**
- 越界删除：`PluginManager.uninstall` 可直接用 WebUI 传入的 `../` id 拼路径 `rmtree`；`_file_*` 的包含性检查拿「id 推导出的 base」去比，等于没查 → 新增 `_PLUGIN_ID_RE` + `_plugin_base()`（先校验 id，再对 `plugin_dir` 做 realpath + commonpath），并把净化内联到 sink 同函数
- ReDoS：CQ 码正则的两层 star（嵌套量词）划分不唯一 → 指数回溯（实测 40 个逗号卡死进程）；终版改为单一字符集重复（全模式仅一个量词）+ `_cq_parts` 切分（形状可证线性，不靠引擎优化）
- 日志泄露：验收脚本不再回显密钥片段（日志实参只允许由比较得到的布尔结论挑常量文案）
- 测试里 `tempfile.mktemp` → `mkstemp`；两个 workflow 补 `permissions: contents: read`
- 新增 6 个回归测试文件 / 26 条：SSRF 三层防线顺序、越界 id 全拒、正则形状不变量与仓库级「量词套量词」闸门、站内重定向前缀不变量、日志不得含敏感派生表达式、静态资源文件名白名单
- 报告：`docs/archive/code-scanning-report.md`；逐条判定与残余风险：`docs/security.md`

### 新增 —— 原生多条回复（Multi-Reply）

- **一次回复拆成 1~N 条独立消息逐条发送**，默认关闭（关闭时行为与之前完全一致）
- 新增核心对象 `ReplyPlan`（`src/core/reply_plan.py`）与协议无关的发送编排
  `send_plan`（`src/core/reply_sender.py`）：只接收"怎么发一条"的回调，所有协议共用同一套；
  间隔用可注入的 sleep（可测），失败策略 stop/continue，`MultiReplyError` 携带已发送条数
- SDK：`Bot.send_many` / `Bot.reply_many` / `Event.reply_many`（`src/sdk/` 与 `plugin_sdk/` 双份同步）；
  插件动作 `send_many`（权限同 `send_message`），插件侧不必自己写 for 循环
- AI：模型可输出 `{"messages": [...]}` 结构化多条（允许 json 围栏）；**未开启开关或解析失败一律降级单条**，
  不做换行/标点猜测；提示词仅在开启时注入，并写明条数与每条字数上限
- 配置：`MULTI_REPLY_ENABLED` / `MAX_MESSAGES` / `INTERVAL_MODE` / `MIN_INTERVAL` / `MAX_INTERVAL`
  （进 `config_schema.SCHEMA` → Web UI「配置 → AI」自动出现，热更新）
- 限制不被绕过：条数受 `MULTI_REPLY_MAX_MESSAGES` 约束，且**每条都计一次连续回复**，
  因此 `MAX_CONSECUTIVE_REPLIES` 与冷却照常生效
- 顺手拆分防上帝类：`reply_dispatch.py`（回复分发 mixin）与 `ai_guard_mixin.py`（AI 准入守卫）
  从 `message_router.py` 拆出（682 → 635 行，上限 650）

### 测试

- 新增 `tests/test_multi_reply_core.py`（14）、`tests/test_multi_reply_sdk.py`（4）、`tests/test_multi_reply_ai.py`（5）

### 变更 —— Milky 协议能力补齐

- 出站调用统一入口 `Sender._post`：Milky 模式统一做动作名映射（36 个端点）、Bearer 鉴权、字符串消息自动转 OutgoingSegment 数组；主发送路径不再绕过统一入口（端到端测试抓到的真 bug）
- 能力缺失显式化：`_MILKY_UNSUPPORTED`（9 项）不发请求、直接返回明确错误，便于上游如实降级
- 新增 `tests/test_milky_mapping.py`、`tests/test_milky_end_to_end.py`（假协议端全链路，含 Multi-Reply）
- 文档：`docs/milky-protocol.md` 同步官方 API（协议 1.3，5 组 65 动作），并列出尚未接线的 32 个动作

### 修复 —— Web UI

- **花语记忆总开关 OFF 时整组不再渲染**：此前模型/密钥/参数 14 个键照旧显示（与渲染层注释「总开关 OFF → 全部配置不渲染」不符）；现在 OFF 只留总开关 + 一行提示，ON 后全部展开
- 主题液态玻璃导致的 1px 排版塌陷（选择器断行）

### 文档

- 精简 Code Scanning 审计报告（96 → 47 行）与安全文档小节，事实一条不丢
- `docs/api.md` 由 `scripts/gen_api_md.py` 重生成（161 方法）
- 版本号 / 测试数 / 目录结构等过时表述同步（测试数 1045 → **1121**）

### 测试

- CI：Python 3.9 / 3.12 + PostgreSQL；`ruff check` + `pytest` + 验收脚本；当前 **1121 个测试**

---
### 新增 —— Native Reply Tool（AI 自主决定拆不拆、拆几条）

- 开启 `MULTI_REPLY_ENABLED` 后，模型额外获得内部工具 `reply({"messages": [...]})`：
  由 AI 自主决定消息边界，**不新增配置开关**（与 Multi-Reply 同一开关，Phase 12）
- 工具调用**不直接发送**：只捕获 `messages[]`，再以 `List[str]` 回到既有链路
  （`plan_from_config` 开关门控 + `clamped` 上限 → `ReplySender` → OneBot/Milky），
  因此条数上限、间隔、连续回复计数、冷却、失败策略、协议能力检查全部照旧生效
- provider 不支持 tool calling（带工具请求 4xx）时**同一次请求内**降级为纯文本，不影响正常回复；
  仅当本次只带内部工具时触发，MCP 工具语义不变
- 顺手修掉旧式 JSON 多条在准入层的崩溃：`reply.strip()` / `extract_sticker()` / `is_duplicate_reply()`
  此前把 `list` 当 `str` 用（AttributeError / TypeError）→ 新增 `reply_plan.first_text()` 统一取首条，
  查重、表情包标记、兜底与日志都改用它
- 测试：`tests/test_native_reply_tool.py`（18 条，覆盖任务书 Phase 10 的 12 类断言）；CI 测试数 1121 → **1140**
- 文档：`web-ui.md` 补花语记忆新门控与分类导航/模块清单、`development.md` 结构/CI/计数同步

### 修复 —— CI（子进程 transport 泄漏 + 夜间静默时序用例）

- PluginManager._stop_runtime() 是即发即忘（无运行中事件循环时协程根本不执行），子进程
  transport 因此只能等循环 GC，而 GC 可能落在事件循环关闭之后 →BaseSubprocessTransport
  .__del__ 抛 RuntimeError: Event loop is closed（unraisable；CI 里被 GitHub 标成一行 error）。
  修复：PluginRuntime.close_transport_now()（同步、幂等）+ _stop_runtime() 先同步关再调度
  异步 shutdown + asyncio_create_task() 无循环时 coro.close()；回归测试 2 条（均验证过
  「移除修复就变红」）
- test_active_chat_probability_config 每晚必红：用例把「概率=1.0 就该发言」当断言，但
  should_active_chat 先判夜间静默（NIGHT_SILENCE_START=0 / END=8），真实时钟落在
  00:00~08:00 时必然返回 False。修复：用固定时钟把该模块的 time.time()/localtime() 钉死在
  白天 12 点，断言与运行时刻无关
- CI 实测：3.12 日志里 Event loop is closed 从 1 次 → 0 次，警告 5 条 → 2 条，用例数 1140 → 1142

## [2.2.5] - 2026-09-17

### 新增

- **首次启动释放的 .env 模板与 Web UI 配置页同源**：新增 src/services/env_template.py，
  以 config_schema.SCHEMA 为单源渲染（21 个分组标题 / 165 项配置各自的说明 / 必填·密钥·需重启 三类标记），
  替代原先只取 pydantic Field.description（大多为空）的导出——构建产物首次运行释放的 .env
  现在与手工维护的 .env_example 同样详细，且两处永不漂移。
  main._default_env_text 改为调用该模块（旧实现 1563 字符 -> 345 字符）。

- **任意语言插件（`runtime: "exec"`）13 种语言实测**：仓库新增 `tests/plugins/multilang/`（C · C++ · Go · Rust ·
  Java · C# · Kotlin · PHP · Lua · Ruby · Perl · R · TypeScript，每种一份最小可运行插件）与
  `tests/test_plugin_multilang.py`——CI 里**逐语言真实编译 + 启动子进程**跑完整协议
  （initialize 握手 → message 事件 → 断言返回值 → shutdown），缺工具链则自动 skip（不误报失败）；
  `ci.yml` 补装 `lua5.4` 与 `r-base-core`（runner 镜像自带其余 11 种），13 种**全部真实执行**。
  JVM/.NET/tsc 三类用 3 行 `run.sh` 包装（产物不是可执行文件），脚本语言走 shebang + 执行位。

### 变更

- **Web UI 默认开启（仅本机回环）**：`WEB_UI_ENABLED` 默认 `false → true`（`.env_example` 同步），
  而 `WEB_UI_ALLOW_LAN` **仍默认 `false`** —— 只监听 `127.0.0.1`，不对外暴露；
  首次启动进入注册页创建管理员即可。配套加固：Web UI 端口被占用时只记错误日志、
  bot 继续运行（此前默认关闭，不会遇到这种情况）。
- **默认模型统一为 deepseek-flash**（聊天 / 视觉识图 / 引战检测）：
  官方 /models 当前只提供 deepseek-flash 与 deepseek-v4-pro，
  原默认 deepseek-v4-flash 与视觉默认 deepseek-v4-flash-vision-exp 均已不在列表中。
  VISION_MODEL / TOXIC_MODEL 由此前的「留空回退 DeepSeek」改为显式默认值（回退语义不变）。
  已存在的 .env 与 settings.db 里的旧模型名不会被默认值覆盖，需自行更新。
- **Web UI 平板 / 电脑排版修复（随 2.2.4 合入主线）**：外观页「卡片效果」与人格页「当前绑定」
  两处 .row 嵌套解除 —— 桌面端标签回到左标签列并带上分隔线，手机端渲染逐项一致。

### 文档

- **新增 **插件开发指南 §31「任意语言插件」**（13 种语言完整最小实现）**：exec 协议三分钟说明、
  目录与 manifest 字段表、**13 种语言逐份完整最小实现**（源码与 CI 实测夹具逐字一致）、构建与入口速查、
  按出现频率排序的排查清单、不用真 QQ 的自测方法 —— 目标是不用 Python/Node 也不用扒源码。
- **本轮文档整理（去重 + 更新过时）**：`docs/sdk.md` 把散落两处的三张能力矩阵
  （端点映射/权限、网关兼容、v2.1 缺口台账）收拢为**附录 A**（内容一行未减），并修掉重复的 `## 14` 编号、
  头部版本号（v1.3.0 → 当前）；`docs/web-ui.md` 更新「相关文件」表（模板/CSS/静态路由/渲染层）与
  分辨率自适应五档断点、缓存策略；`docs/development.md` 目录树补 `templates/` `static/` `assets.py`
  `webui_static.py` 与测试数；`docs/README.md` 同步各文档范围；README 徽章与测试数同步 1038 → 1045。

- 全量同步过时文档：README / docs 索引 / Web UI 文档的版本号、runtime 说明（补任意语言 exec）、
  页签数（七个 -> **八个**，补「群昵称」）；插件开发指南新增 §4.5 与 §31（13 种语言清单 + 落地经验）。
- **文档去重与死链修复**：根目录 `AUDIT.md` 与 `docs/archive/architecture-audit.md` 内容 90% 重复，
  已合并为后者一份（保留两版各自的独有章节）并删除根文件；修复 3 条死链
  （README / development.md 指向已移动的 architecture-audit.md 与 qwq-final-report.md）；
  README 由 263 行精简到 222 行（Web UI 页签详解、插件链接三连、文档目录等改为指向权威文档），
  **所有被删细节均已确认存在于对应权威文档**；测试数与版本号等漂移值同步（930 → 1038）。


- **Web UI 改用标准 HTML 文件**：面板的 CSS 与页面壳从 Python 字符串搬到真实文件
  （`src/services/webui_render/static/panel.css` + `templates/*.html`），Python 只填 `{{占位符}}`；
  每页体积 ~17KB → ~1.1KB，CSS 变成可缓存外链；新增 `/panel/static/{name}` 路由
  （文件名白名单防穿越 + `?v=内容指纹` 长缓存）；PyInstaller 补 `--add-data`，
  `static/` 与 `templates/` 会打进发布包（不改会发布即白屏）。
- **分辨率自适应（PC / 平板 / 手机）**：补齐五档断点 —— 宽屏 PC ≥1440px 内容区放宽到 1200px、
  平板横屏 861~1023px 收紧内边距、平板竖屏 ≤860px 全部堆叠单列、手机 ≤720px 按钮全宽与字号收紧、
  小屏 ≤420px 主题卡单列；静态审计确认**无任何 ≥320px 的固定宽度**（360px 手机不会横向溢出）。
- **面板不再被浏览器缓存**：aiohttp 默认不发缓存头，浏览器会启发式缓存整页 HTML，
  导致「代码更新 + 进程重启，页面还是旧布局」；现在对 HTML 统一发 `Cache-Control: no-store`
  （静态资源照常缓存），并在面板页脚显示**样式指纹**便于核对服务端版本。

### 修复

- **登录页看不到输入框（严重）**：面板 CSS 文件里保留着 `{{THEME_VARS}}` 占位符（本该由 Python 注入
  `.theme-default{--input-bg:...}` 等主题变量），但静态路由把文件**原样**返回 → 变量整段失效 →
  `input` 的背景/边框解析失败变成「透明无边框」（看起来就是没有输入框），按钮 `background:var(--accent)`
  失效 + `color:#fff` 变成白底白字。现改由 `panel_asset_body()` 返回**注入变量后**的 CSS，并加回归测试。
- **改了服务端浏览器仍用旧样式**：CSS 曾设 `immutable/max-age=1年`，而「资源怎么生成」变了、文件内容没变时
  URL 不变 → 浏览器永不回源（手机上还无法强刷）。现：① 缓存策略改 `no-cache + ETag`（每次回源校验，未变 304）；
  ② 引用 URL 追加**资源代际** `?v=<内容指纹>-<代际>`，代际一变 URL 就变，用户零操作拿到新样式。
- **面板 HTML 被浏览器缓存**：aiohttp 默认不发缓存头 → 出现「代码更新＋进程重启，页面还是旧布局」。
  现对 `text/html` 统一发 `Cache-Control: no-store`（背景图等静态资源照常缓存），面板页脚显示样式指纹。
- **按项目护栏拆分**：`web_ui.py` 触到 430 行上限（防上帝类回归），新增 `src/services/webui_static.py`
  承载静态资源路由与 `no-store` 中间件，`web_ui.py` 433 → 394 行（不放宽限制）。

- **Web UI 响应式布局（宽屏/平板/手机自适应）**：此前只有 720px/420px 两个断点，平板宽度（800~1000px）没有适配。
  现在补齐 980px/860px 断点，并把 `.row` 从「flex + 固定 300px 标签列」改为
  `grid: minmax(180px,260px) minmax(0,1fr)`，窄屏自动堆叠为单列。
- **启动横幅换字体**：ASCII 艺术字由 figlet `standard` 换成 `big`。原字体的 `W` 顶部断开成两截
  （看着像两个 V），而旁边的 O/E/R 都是紧凑方块，所以特别突兀；`big` 的 W 中间相连、一眼可辨，
  宽度 60 列（80 列终端仍放得下），纯 ASCII 红线不变。
- **同类缺陷一并修掉**（审计出的 5 类、18 处）：
  1. 裸 `<table>` 没有样式（只有 `.plugin-table` 有）→ 列宽塌缩成竖条；
     现为所有 `table` 补基础样式（边框/表头底色/单元格间距），群规则表与群昵称表加类名与 thead/tbody；
  2. `<pre>` 没有样式 → 示例文本横向溢出；现改为自动换行 + 底色 + 圆角；
  3. `.row` 只放标签列（右边空一半）→ 管理员规则列表改为 `<ul class="rules">` 卡片式列表，
     插件配置说明行改用 `.row.single` 整行铺满；
  4. 13 处写死的 `style="max-width:NNNpx"` → 改为宽度工具类（`.w-sm/.w-gid/.w-md/.w-lg`），
     窄屏自动变全宽；
  5. 行内混排的「群号 + 下拉 + 按钮」表单 → 改为 `.form-inline` / `.rule-add` 网格，窄屏堆叠。
- **群特色昵称页改为卡片式**：原来是「群号 / 人设 / 专属昵称」三列表格，宽屏上很散；
  现为响应式卡片网格（`auto-fill minmax(260px,1fr)`），每张卡片显示群号 + 人设徽标（群级/具体人设）+ 昵称输入框，
  底部「新增 / 覆盖」也是卡片。表单字段名不变（`nick_<gid>` / `nick_<gid>__<persona>`），行为与测试断言不变。

### 测试

- 新增 tests/test_env_template.py（10 用例，纯函数、零第三方依赖）。
- 新增 tests/test_plugin_multilang.py（13 种语言参数化黑盒端到端 + 夹具自检）与
  tests/test_banner.py（16 用例）；CI 的 pytest 计数 **930 → 1038**，跳过数 **0**。
- **发布流程加固**：资产上传由 `softprops/action-gh-release` 改为逐文件 + 重试
  （`gh release upload --clobber`，每文件最多 5 次）——此前 GitHub 偶发 500（Unicorn 错误页）
  会中断整步，出现「11 个资产其实都传上去了、job 却是红的」假失败。

## [2.2.4] - 2026-09-17

### 新增 —— 任意语言插件（runtime: "exec"）

- **插件语言不再受限**：entry 直接作为进程执行（编译产物，或带 shebang 的可执行脚本），
  主进程**不经 shell、不假设任何语言** —— Go / Rust / C / C++ / C# / PHP / Ruby / Java / JS / TS……
  只要实现同一套 stdin/stdout JSON-Lines 协议（Plugin API v1），它就是合法插件
- **多平台分包**：新增 platform（any/linux/windows/darwin/android）与 arch（any/x64/arm64/x86）
  两个 manifest 字段（**仅 exec 允许声明**）；与宿主不匹配时拒绝启用，并说明具体原因
- **入口大小分级**：脚本类（python/node）保持 1MB 上限；exec 编译产物放宽到 **32MB**
  （解压后总量仍受 50MB 上限约束）
- **执行位自动补齐**：ZIP 安装与运行时各补一次 chmod +x（Windows 无需）；
  不支持执行位的文件系统（FUSE/sdcardfs）会给出可操作提示
- **零行为变更**：python / node / json 三种 runtime 完全不受影响；权限模型、进程隔离、
  超时与输出上限一律照旧

### 新增 —— Web UI 平板 / 电脑排版修复

- 外观页「卡片效果」与人格页「当前绑定」两处 .row 嵌套解除：
  桌面端标签回到左标签列并带上分隔线，手机端渲染逐项一致

### 测试

- 新增 tests/plugins/minimal_exec_plugin/（POSIX shell 插件）：真启动子进程、真跑
  initialize / event / shutdown 协议，证明「任意语言无需语言专用 runner」
- manifest 测试补齐 exec 的平台/架构校验、非法值拒绝、平台不匹配用例


## [2.2.3] - 2026-09-15

> 维护性更新：**无破坏性变更**（版本号 2.2.2 -> 2.2.3；内容 = 2.2.2 + Web UI 排版修复）。

### 修复

- Web UI 平板 / 电脑排版：解除 row 嵌套（外观页「卡片效果」、人格页「当前绑定」）

### 本版内容

- 群昵称 × 人设隔离 / 用户状态页连通性测试 / OneBot 兼容 全量

## [2.2.2] - 2026-09-04

### 修复

- `VISION_ENABLED` 识图总开关（SCHEMA 注册修复）
- `/panel?tab=nicknames` 白名单修复（点「群昵称」跳配置页的 bug）

### 本版内容

- 群昵称 × 人设隔离 / 用户状态页连通性测试 / OneBot 兼容 全量

## [2.2.0] - 2026-09-03

### 新增 —— OneBot v11 全平台兼容（本版核心）

- **图片识图 file 优先**：`image.file` 标准字段本地读取（绕开 NT CDN 302/UA/引用过期——真·换实现不用改代码）；
  URL 兜底；`file://` / 相对路径容错
- **发送通道 auto**：`SEND_VIA_WS=auto`（默认）WS 优先 → HTTP 自动回退；`true/false` 显式；旧布尔配置兼容
- 连接三模式（反向 WS / 正向 WS / HTTP）；能力探测 + 明确降级（无端点显式报错）
- docs/onebot-compatibility.md 兼容矩阵

### 修复

- `_use_ws` 布尔 `False` 被 `or` 短路成 auto（旧布尔配置失效）→ 显式布尔关闭正确

### 兼容声明

> NapCat / Lagrange / LLOneBot / Koishi 等 OneBot v11 实现：同一 Flowerie 直接跑；能力有的用、没有显式报错。

## [2.1.4] - 2026-09-02

### 修复 —— 实战验证（Termux 真机）

- **WS 发送通道**（`SEND_VIA_WS`）：NapCat 只开 WebSocket（不开 3000 HTTP）也能发消息；
  OneBot action/echo 请求-响应匹配；HTTP 路径保留（默认 false 零行为变化）
- **图片识图恢复**：NT 图 URL 302→CDN 重定向（每跳 SSRF 校验跟随）+ 浏览器 UA/Referer
- **名字唤起必回**：文本含 `BOT_NICKNAME` / 群特色昵称 = 点名（不带 @ 也必回）
- **日志落盘修复**：RotatingFileHandler 不建目录 → 自动建 `logs/`（之前静默无日志文件）
- sender 失败输出完整原因（`message_send_action_failed`）+ vision `last_error`
- websockets 新版 ServerConnection 兼容

## [2.1.2] - 2026-09-02

### 修复 —— 配置列表持久化双格式崩溃（`config_persisted_apply_failed`）

- **根因**：Web UI 保存列表到 settings.db 为 JSON 数组（`[786368680]`），启动 `apply_persisted`
  的 `_coerce` / `_validate` 仅按逗号 split → `ValueError`（ALLOWED_GROUP_IDS / TOXIC_GROUP_IDS）
- **修复**：list-int / list-str 均「JSON 数组优先（元素类型校验）+ 逗号列表兜底（.env 旧写法）」
  ——与 pydantic（`List[int]` 强制 JSON）双向兼容，两种 .env 写法都能启动
- 回归：`test_coerce_accepts_json_list_from_db`（coerce/validate 双格式钉死）


## [2.1.1] - 2026-09-01

### 新增 —— 群特色昵称（BOT_NICKNAME 按群隔离）

- 每个群可设专属称呼（Web UI 新增「群昵称」tab：列表/新增/批量改/留空恢复默认，零 JS）
- 注入链：group nickname store（`./data/nicknames.json`，原子持久化 / ≤20 字 / 控制字符剥离）
  → AiGateway → 常规与工具路径 → system prompt【本群专属称呼】段（与默认相同不注入 = 零行为变化）
- 指令菜单随群昵称；默认仍为 `BOT_NICKNAME=花璃`
- 配置：`GROUP_NICKNAMES_PATH`（schema 注册）；与 Web UI 共享同一 store 实例
- 一致性加固：动作表↔Sender 方法、NS↔端点、动作↔权限映射 三项防回归测试（poke 类断链永久拦截）

### 修复

- poke 群戳路由（`send_poke` 端点实际存在——能力不再被"无端点"埋没）
- webui_panels 导出遗漏（NicknamePanelMixin）、message_router 行数守护（650）/ is_secret 类评审发现 4 项
- 图片 SSRF 默认拒绝私网/元数据 + 登录限速对面板登录生效（安全加固）

## [2.1.0] - 2026-09-01

### 新增 —— Plugin WebUI（插件自有管理控制台，零 JS 红线）

- 受控 DSL：25+ 组件 / 页面 / tab / breadcrumb / 文件 / 权限（`web_ui` + `web_ui.files`）
- 渲染器先转义后结构化；URL scheme / 属性 / style 白名单；上传魔数·大小·名称·穿越 四道闸
- `webui_page(page, action, params, values)` hook（4s 超时 / 异常降级）；路由 GET/POST 零 JS 重渲染
- 一致性钉死：docs 组件表 ↔ 渲染器双向（`test_plugin_webui_consistency`）

### 新增 —— API/SDK 缺口池全覆盖（~180 项）

- PluginApi 60 → **160 个语义方法**（消息/好友/群/社交/文件/AI/Memory/MCP/插件/Web/数据/运行时/开发）
- 无端点能力一律**显式** `not supported in v1`（绝不静默、绝不假功能）；可用者为本地实现或复用生产客户端
- SDK：gap_sdk 层（分面 ai/memory/mcp/db/cache/task/i18n/config/mock + 上下文 + TaskManager 专用后台 loop 真跑）
- Matcher 组合器 `rule_or` / `rule_all` / `rule_not`（主进程 any_of/all_of/not 真支持）
- 权限 +2（`plugin_admin`）；`scripts/gen_api_md.py` 自动生成 api.md（永不漂移）

### 修复 —— 全库白盒 Review（28 条发现）

- **启动崩溃**：config.py 错位校验（启用花语记忆 + 重排即 NameError）
- **功能失效**：`sender._headers` 未定义（表情包图片发送）、语义记忆检索死代码、`group_res` 参数名、
  PluginRuntime hook 通道缺失（WebUI 页 / 插件互调）、重复回复误杀、纯记忆回合重试空转
- **安全**：图片下载 SSRF（默认拒绝私网/元数据/重定向）、登录限速失效（爆破）、Excel zip 炸弹预检、
  MCP 鉴权头透传、跟踪日志路径、sticker 上下文清洗、service 注册名校验

### 测试

- **930 单测（CI pytest 3.9/3.12 + PG）+ 37 项黑盒验收** 全绿；本轮新增黑盒/白盒 ~120 项
  （真进程黑盒、白盒审计 37、一致性 6、DSL 安全 19、文件 11、gate 8 等）

## [2.0.1] - 2026-08-31

### 修复 ——"保存被拦截 / 关不掉 / 什么都没填也报错"

- **根因**：`BLOSSOM_MEMORY_*_API_KEY` / `DATABASE_URL` 为 secret 型但 `is_secret=False`
  → 空/短值不过保密跳过 → 误报"值不合法"；修复后扫描 0 残留
- `_chain_needs_secret` 优先读本次提交值（区分关闭开关 vs 错误提交）
- 每日提取上限放宽 (0,500)；全配置保存路径回归测试补齐

## [2.0.0] - 2026-08-30

### 架构重构（v2 主线）

- 语义层与 OneBot 低耦合：端点串只在 `sender.py` + 适配层；语义层零 `/send_` `/get_` 字符串
- Web UI 零 JS 化（HTML + CSS + 表单）；模型 / API 配置行链状态徽标
- 花语记忆：SQLite 默认 + PostgreSQL 可选；BlossomMemory（向量 / 重排 / 每日限额 / 提取）
- 配置保存智能：保密跳过 / 热重载分组 / 校验提示


## [1.7.0] - 2026-08-29

### 新增 —— 拉格朗日能力对齐 + 低耦合

- 群文件 / 公告 / 精华 / 荣誉 / 资料（`group_folder_*`、`group_notice_*`、`essence_list` 等 ~15）
- `_SENDER_ACTIONS` 转发表（22+ 动作 → 端点；参数白名单；不支持显式报错）
- SDK 语义门面（`group(user)` / `user(me)` / 顶层动作）；OneBot 端点耦合审计测试

## [1.6.0] - 2026-08-28

### 新增 —— Web UI 开关治理 + 持久记忆

- 面板全部配置组可折叠（零 JS `details` 元素）；开关状态可视化；余额预警
- 持久记忆（SQLite；可选 PostgreSQL）；LivingMemory → 花语记忆 BlossomMemory
- 文档二层结构：quick-start（10 分钟）+ 完整参考分离

## [1.5.0] - 2026-08-28

> 注：本版内容原并入 1.6.0 段，本次整理按语义归位。

### 新增（能力对标主流网关；形态自有——语义化分组上下文，端点只在适配层）

- **群操作上下文** `bot.group(gid)`：members / member / mute / kick / set_admin / whole_ban /
  rename / set_card / set_title / send_notice / get_notice / files / files_in / file_url / config /
  config_set / pin / unpin / resource
- **用户与自我**：`bot.user(uid)`（like / tap / card / info）、`bot.me`（info / devices / status / profile）
- **顶层语义动作**：`bot.tap`（戳）/ `bot.emoji`（表情回应）/ `bot.pin` + `bot.unpin`（精华）/
  `bot.like` / `bot.friends`
- **富内容 Builder**：`BotMessage().card(json)` / `.markdown(text)` / `.button(label, action)`
  （合并 keyboard 段；底层转 json/markdown/keyboard 段，网关支持度见 sdk.md 兼容矩阵）
- 权限新增 `bot_profile`（改 Bot 资料）；群写复用 group_manage、读复用 read_group_info、
  好友/自我复用 read_user_info（总计 23）
- 管理端 `_SENDER_ACTIONS` 转发表（22 语义动作 → Sender 端点；参数白名单清洗；
  不支持端点返回明确错误——换网关即激活）

### 修复

- **`_handle_action` 权限拒绝解析错误**：拒绝响应此前被伪装成 `ok=True`（插件误以为成功）
  ——现在原样回传 `{ok: False, denied: True, error}`
- **SDK 注册动作失败不再阻断插件启动**：matcher / schedule 注册被拒时降级为日志

### 测试

- +6：语义动作转发表（18 组端点参数断言）、不支持端点语义、权限拒绝传播、
  SDK 分组上下文转发、富 Builder 出段合并；本地 152 通过、ruff 0

## [1.4.0] - 2026-08-27

### 新增（高频能力补齐；原则：OneBot 已有直接包装，没有的自造但要轻）

- **请求处理**：好友 / 加群请求同意与拒绝（`handle_friend_request` / `handle_group_request`）
- **定时任务**：`bot.schedule(interval=60 / delay=10 / daily="09:30")`；
  主进程轻量调度（asyncio Task，无 cron 依赖）；`schedule_cancel` / `list`
- **等待与多轮**：`bot.wait_for` / `ask` / `confirm` / `select`（插件侧 Session）
- **命令系统**：`event.args`（shlex 参数拆分）；子命令 = 命令名含 `.`；
  `bot.cool_down(key, seconds)` 命令级冷却（限频 / 防刷）
- **KV / 插件缓存**：`bot.kv_get/set/delete/list`（plugin_kv 表按插件隔离；权限 storage）
- **HTTP 扩展**：PUT / DELETE / HEAD（复用既有 SSRF 防线）+ `http_download`（≤10MB 落插件目录）
- **记忆**：`mem_update` / `mem_clear`
- **AI（受限）**：`bot.ai_chat(message, system)`（权限 ai_chat；独立于聊天预算，建议自限频）
- **工具类**：`random_choice` / `random_int` / `now` / `format_time`（内建）
- **多媒体消息**：`BotMessage` 支持 `video()` / `voice()` / `file()`（可带名字）/
  `add_segment()`（通用段，如键盘 UI 平台相关透传）
- 事件负载 + `trace_id`；`event.trigger` / `schedule_id`
- 权限新增：`request_handle` / `scheduler` / `storage` / `ai_chat`

### 修复

- 插件事件负载真正领域化（`kind/scope/text/at_list/images`；CQ 码在下层阉割）；
  `_plugin_event_type` 返回领域 kind（不再 group_message / meta_event）
- `route` 等待队列先于 api 检查（wait_for 未 attach 亦可接收）
- delay 调度触发即清理；shutdown 清理全部调度任务（防泄漏）

### 测试

- +14：KV 往返/隔离、请求处理、调度注册/触发/cancel/list、工具、HTTP 扩展、AI（注入与未注入）、
  记忆、cool_down、args（引号）、等待消息（命中与超时）、schedule 装饰器与路由、多媒体 Builder；
  本地 147 通过、ruff 0

## [1.3.0] - 2026-08-27

### 新增

- **Bot SDK（插件生态第一阶段，三层架构）**：
  - 上层 `plugin_sdk/flowerie_sdk/`：FlowerieBot（send / reply / recall / get_message /
    get_context / 群 API / 权限）+ Matcher 装饰器（command / keyword / regex / prefix / exact）
    + Builder（add_text / at / image / reply）；插件零依赖 HTTP / JSON / SQLite，不接触 OneBot payload
  - 中层 `src/sdk/`：BotEvent（kind/scope 领域语义，零 OneBot 命名）/ BotMessage /
    Matcher（priority 大者先 + block + 可扩展 Rule）/ EventDispatcher（优先级 / 异常隔离 /
    stop / shutdown）/ PermissionChecker（user / group_member / group_admin / group_owner /
    bot_admin / bot_owner，复用 ADMIN_QQ_IDS）/ BotAdapter 抽象
  - 下层 `src/adapters/onebot/`：DTO 瘦身 + Transformer（OneBot raw → BotEvent，CQ 码阉割为
    at_list / images / reply_id；BotMessage → 段数组出站）+ OneBotAdapter（复用 Sender；
    错误统一 BotError 体系：BotAPIError / BotTimeoutError / BotPermissionError /
    MessageNotFoundError / UnsupportedOperationError）
- **消息 API 扩展**：send_reply（引用回复）/ delete_message（撤回，仅限本 bot 已发送记录）/
  get_message / get_group_history / get_context（复用 ContextManager）
- **群 API**：get_group_member(s) / is_group_admin / is_group_owner / group_ban / group_kick（OneBot11）
- **事件投递领域化**：kind / scope / text / at_list / images / reply_id / notice_kind；
  notice / request / lifecycle 钩子（on_notice / on_request / on_lifecycle）
- 新权限：delete_message / read_message_history / group_manage
- 文档：docs/sdk.md（三层架构与 API）、docs/api.md（API 总表）、docs/plugins.md（插件开发入口）

### 变更

- 插件事件负载字段（post_type / message_type / notice_type / sub_type →
  kind / scope / notice_kind；CQ 段不再下沉，改用 at_list / images）
- `NAPCAT_WS_AUTH_MODE`（header / query 互斥鉴权，默认 header 单通道）见 v1.2.x 说明

### 测试

- 新增 SDK 测试（+24）：BotMessage / Transformer CQ 阉割 / Event kind 映射 / Matcher 5 型
  + priority + Rule async / Listener 优先级·隔离·stop / Adapter 错误语义·超时·context
  复用 / Permission / 端到端 SDK 插件（@command → event.reply 全链路 + 未命中不投递）
- 并发 100 事件 / matcher 不互相污染

## [1.2.0] - 2026-08-26

### 新增

- **插件系统（Plugin System v1）**：受控插件运行时。导航栏新增「插件」页（Web UI）。
  支持 Python（`plugin.py`）、Node.js（`index.js` / `package.json`）与 JSON 声明式插件
  （`runtime=json`，`declarations` 规则，无代码执行）。
  安装途径：Web UI 上传 ZIP / URL 下载安装（SSRF 防护 + 大小限制）、本地目录 `plugins/` 自动发现
  （发现 ≠ 自动执行，默认 disabled）。插件运行在独立子进程（`python -I` 隔离 / `node` 子进程），
  stdin/stdout JSON-Lines 协议，崩溃 / 超时被隔离标记 `crashed`。
  相关配置：`PLUGIN_DIR` / `PLUGIN_PROTECTION` / `PLUGIN_URL_MAX_BYTES` / `PLUGIN_URL_TIMEOUT` /
  `PLUGIN_ZIP_MAX_UNZIPPED_BYTES` / `PLUGIN_ZIP_MAX_FILES` / `PLUGIN_MAX_COUNT`。
  详见 [docs/plugin-developer-guide.md](docs/plugins/plugin-developer-guide.md)。
- **第三官方人格「艾拉（Isla）」**：内置 persona `id=isla`（《可塑性记忆》风格原创改编，
  不复制原作台词，温柔克制 / 自贬 / 关键时刻决断路线），与 flowerie / atri 并列。`PERSONA_DEFAULT=flowerie` 保持默认。
- **管理员补充发言规则配置**：`ADMIN_RESPONSE_RULES`（每行一条；Web UI「人格」页编辑；
  优先级：安全策略 > 人格 > 人格内置规则 > 本条；不能覆盖安全策略）。
- **主动发言概率配置化**：`PROACTIVE_MESSAGE_*` 全套（上下文随机回复概率全部可配置）与
  `ACTIVE_CHAT_PROBABILITY` / `ACTIVE_CHAT_INTERVAL_MIN/MAX_SECONDS` /
  `ACTIVE_CHAT_CONSECUTIVE_COOLDOWN_SECONDS`。默认值 = 原硬编码值，行为零变化。
- **NapCat WebSocket 正向模式**：`NAPCAT_WS_MODE=forward`（Flowerie 客户端连接 NapCat 正向 WS，
  需 `NAPCAT_WS_URL=ws://` 或 `wss://` + 可选 `NAPCAT_ACCESS_TOKEN` 鉴权），
  含超时 / 重连退避 / 心跳 / 连接失败处理。

### 变更

- **发言规则配置化**：说话风格规则归属各 Persona（`system_prompt` 内嵌），新增管理员补充规则 `ADMIN_RESPONSE_RULES`；
  全局规则仍以「全局说话风格 & 标点规则」最高优先级注入。
- **Web UI**：面板页签由六个增至七个（新增「插件」）；「人格」页新增管理员补充发言规则编辑；
  「用户状态」页新增修改登录账号表单；「配置」页新增主动发言概率与 NapCat WS 配置。
- **版本号**：1.1.0 → 1.2.0。

### 安全

- **Web UI 注册 Bootstrap Lock**：系统一旦初始化（`.env` 或 `settings.db` 存在管理凭据），公开注册永久关闭
  （GET/POST `/panel/register` 与 `/api/register` 一律 403 / 展示「注册已关闭」）；
  只有 `UNINITIALIZED` 状态才能注册第一个管理员；并发注册用 `admin_bootstrap` 表原子 CAS 保证仅一个成功；
  改账号走登录态 `/panel/account/credentials`（需当前密码）；注销（`/panel/account/unregister`，需当前密码）
  = 显式重置回到 `UNINITIALIZED`；历史已有凭据自动视为已初始化。
- **插件安全**：安装 ZIP 防护（ZIP Slip / Zip Bomb / 符号链接 / 路径穿越 / manifest 注入）、
  URL 下载 SSRF 防护、权限强制（PermissionManager）、进程隔离、日志脱敏；
  保护级别（`PLUGIN_PROTECTION`）任何级别都不豁免 manifest 校验 / 管理员权限 / 进程隔离 / 日志 /
  崩溃保护 / 资源限制 / 权限检查。
- **NapCat WS token 脱敏**：`NAPCAT_ACCESS_TOKEN` 绝不写入日志（URL 查询串剥离后记录）。

## [1.1.0] 及更早

更早版本的变更记录见 [docs/archive/](docs/archive/) 与对应 Release 说明。

