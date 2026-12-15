# Flowerie 4.1 进度记录

> 本文件记录**实际做了什么、测了什么、还剩什么**。不写未验证的完成状态。

## 一、已交付

### 切片一：记忆 / 回复 / 表情 + 洞察页

| 模块 | 行数 | 职责 |
| :--- | ---: | :--- |
| `src/business/memory_decay.py` | 181 | 遗忘曲线（半衰期 30 天 + 访问加成 + 地板）与冲突裁决（可信度 × 时间） |
| `src/business/reply_plan.py` | 297 | 三阶段决策、追问去重、沉默原因、决策日志（落库 + 自动裁剪） |
| `src/business/sticker_feedback.py` | 180 | 发送/结果计数 → 房间内权重排序 + 样本置信度 |

### 切片二：群体关系 / 粉丝画像 / 热点 / 飞书表格 / 媒体共享 / 微信能力

| 模块 | 行数 | 职责 | 平台 |
| :--- | ---: | :--- | :--- |
| `src/business/qq_relations.py` | 240 | 互动矩阵（回复/@/引用/同话题）+ 情绪词典打分（程度副词放大/削弱） | QQ |
| `src/business/fan_profile.py` | 152 | 互动事件折叠 → 活跃时段 / 话题偏好 / 互动频次 | Instagram |
| `src/business/x_trend.py` | 116 | 提及分词 → 共享词聚类 → 热度按不同提及数计（刷屏不涨热度） | X |
| `src/services/feishu_bitable.py` | 156 | 多维表格 CRUD + 六种字段类型本地校验 + 注入式 transport | 飞书 |
| `src/business/media_share.py` | 154 | 素材注册（内容哈希）+ 跨平台引用 + 隐私门禁（私密素材不出账号/不进群） | 跨平台 |
| `src/services/wechat_capabilities.py` | 143 | 语音转写供应商抽象（无供应商即 unsupported）+ 朋友圈能力探测与分档 | 微信 |

### WebUI 洞察页（六个分节）

`/panel/platforms/{platform}/accounts/{account}/insight`（GET + POST）

| 分节 | 数据来源 | 交互 |
| :--- | :--- | :--- |
| 记忆 | `flowerie_facts` + `flowerie_fact_access` | 只读，含衰减分解 |
| 回复决策 | `flowerie_reply_traces` | 决策试算（不发送） |
| 表情反馈 | `flowerie_sticker_stats` | 只读 |
| 群体关系 | `flowerie_relations` + `flowerie_moods` | 只读 |
| 粉丝画像 | `flowerie_fan_events` | 只读 |
| 热点 | `flowerie_mentions`（缺失时空态） | 只读 |

入口：账号总览页「洞察」按钮。

### 视觉契约

不新增 CSS / JS / 图形资源，全部复用：

- `fieldset.group` + `legend`
- `.mcp-card / .mcp-card-head / .mcp-card-meta`
- `.table-wrap` + `<table>`（`th scope="col"`）
- `.empty-state` + `.empty-icon`
- `.row / .row-info / .row-title / .row-key / .row-control`
- `.badge / .badge.warn / .badge.ok`
- `graphics.icon()` 内联 SVG（`aria-hidden` + `focusable="false"`）
- `<nav class="tabs"><ul><li><a class="tab active" aria-current="page">`

由 `tests/test_insight_panel.py` 扫描渲染产物断言：类名必须在 `panel.css` 中存在、无 `<script>`、无内联 `style`。

## 二、验证结果

```
测试口径       通过/跳过数以当次 pytest 汇总为准（不再手写固定数字）
ruff           All checks passed
compileall     通过
```

未执行：`tests/e2e`（本机无浏览器）、`tests/sdk` 与 `test_cross_language_call_matrix`（缺 go 工具链）、`test_plugin_runtime`（需单独串行）。

## 三、未完成项（如实登记，无占位代码）

| 模块 | 状态 | 缺什么 |
| :--- | :--- | :--- |
| QQ 主动聊天 / 空间互动 | 未开工 | 需要运行时钩子与发送侧接线 |
| 微信好友关系 / 语音转写接入 | 部分 | 抽象与门控已就绪；未接供应商 |
| 微信朋友圈 | 部分 | 能力探测已就绪；无真实网关验证 |
| IG 评论管理 / 内容分析 | 未开工 | 需要 IG 网关与真实账号 |
| X 创作规划 / 互动关系 | 部分 | 热点聚类已就绪；排期与关系未做 |
| 飞书审批 / 日程 / 云文档 | 未开工 | 需要飞书自建应用凭据 |
| 跨平台身份关联 / 事项同步 | 部分具备 | 4.0 已有 identity/shared；媒体共享已完成 |
| PostgreSQL 全量 | 未做 | 新表都用 `Store.transaction()` 口径，但未在真实 PG 上跑过 |
| 其余命名空间 / 8 种语言 | 部分 | nav + common 已交付 12 种（见第六节）；其余命名空间与其余 8 种语言（hi-IN 等）未交付，i18n 门禁报 936 条空译文 |

## 四、运行时接线状态（本轮已完成）

| 接线点 | 位置 | 状态 |
| :--- | :--- | :--- |
| 洞察页读取真实表 | handle_insight | 已完成 |
| 记忆衰减 touch() | privacy.View 展开记忆时 -> SharedMemory.run 回调 | 已完成 |
| 回复决策 -> TraceLog | message_router 每轮决策后写轨迹 | 已完成 |
| 表情 record_send | reply_dispatch 发出表情时 | 已完成 |
| 表情 record_outcome | insight_recorder.on_inbound 归因窗口内最近一次发送 | 已完成 |
| QQ 关系/情绪采集 | message_router 入站消息（回复/@/引用/同话题 + 情绪打分） | 已完成 |
| 粉丝事件采集 | BusinessEventDispatcher（仅 platform_id == instagram） | 已完成 |
| 飞书 transport | feishu_bitable.http_transport(token_provider) 工厂就绪 | 待凭据装配 |
| 媒体共享 | 库已就绪，暂无运行时入口 | 待业务页接入 |

### 接线纪律（已由测试钉住）

- 所有写入经 InsightRecorder，内部 try/except + debug 日志：统计失败绝不影响消息主流程
- 建表失败时 enabled=False，整套记录停用，宿主照常运行
- message_router.py 保持在架构门禁 650 行以内（当前实测 649 行）
- 记录器由组合根创建一次，同时交给路由器与事件分发器（同一个库、同一口径）

### 作用域口径

写入用 qq:<BOT_QQ>（旧单实例路由唯一知道的外部身份），页面读取用
<platform>:<self_identity.user_id>，两者对同一个 QQ 账号算出同一个值；
没有绑定信息时退回 platform:account_id，页面显示空态而不是伪造数据。


## 五、媒体库页（v4.1 第二 UI）

- 路由：/panel/platforms/{platform}/accounts/{account}/media（GET + POST）
- 四块：媒体库列表 / 登记素材（multipart，900KB 上限）/ 共享到会话 / 撤销共享
- 手机优先两列（素材 / 来源），级别做成徽章，长 ID 截断
- 空态与拒绝原因都是明确文案，不伪造数据
- 已用 DSH 内置浏览器在 390px 与 768px 两档实拍确认排版

## 六、语言：4 -> 12

已交付 nav + common 两个命名空间（85 条）：zh-CN / zh-TW / en-US / ja-JP /
es-ES / ru-RU / ko-KR / pt-BR / fr-FR / de-DE / ar / th-TH。

其余 8 个语言（hi-IN / id-ID / it-IT / nl-NL / pl-PL / tr-TR / uk-UA / vi-VN）
仍未交付，i18n 门禁继续如实报错（936 条空译文），不掩盖。

## 七、4.1.1：全仓深度审计修复

- 四批只读审计：覆盖源码（核心 / 运行时 / 适配器 / 传输 / 服务 / 插件 / SDK）、WebUI 与文档、pytest 测试自身；
  修复约 300 项缺陷，新增 11 个回归测试文件（`tests/test_41_fixes.py`、`test_41_deep_fixes.py`、
  `test_41_third_fixes.py`、`test_41_batch4_*.py`）。
- 三处 CI 回归修复：
  - `tests/test_storage_backend.py` 不再依赖本机 `.env`；
  - 插件页 CSP `form-action` 恢复 `'self'`；
  - `tests/acceptance_check.py` 的 Cookie 写请求补 `Origin` / `Sec-Fetch-Site: same-origin`（过 CSRF 中间件）。
- 版本号：`pyproject.toml` 4.1.0 → 4.1.1；README / 文档中心 / 各指南的「当前版本」同步；CHANGELOG 新增 `[4.1.1]`。
