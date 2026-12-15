# Flowerie 文档

> 对应 **v4.1.1**（2026-12-16）：**全仓深度审计修复**（约 300 项缺陷：插件运行时、传输 / Webhook、
> WebUI 安全、核心重放与预算、配置 / 迁移、测试自身）与三处 CI 回归修复。
> 功能基线 **v4.1.0**（2026-12-14）：记忆衰减 / 回复决策 / 表情反馈 / 群体关系 / 粉丝画像 /
> X 热点 / 媒体库 / 12 种语言，以及**全站文案重写**（清理约 283 处内部术语）。
> 前序：**v4.0.0** 按需记忆、会话事项提醒、五语言策略查询；**v3.0.0** 多平台多账号工作台、
> 配置库、X 官方 API、插件应用。更早版本见 `CHANGELOG.md`；历史报告见 [archive/](archive/README.md)。

## 先挑一条路线走

| 你的目标 | 按顺序读 |
| --- | --- |
| 🧩 **写插件** | [quick-start](guides/quick-start.md)（10 分钟小白版）→ [plugin-developer-guide](plugins/plugin-developer-guide.md)（完整参考）→ 按需查 [plugin-webui](plugins/plugin-webui.md) / [plugin-webui-sdk](plugins/plugin-webui-sdk.md) / [plugin-platform-api](reference/plugin-platform-api.md) / [sdk](reference/sdk.md) / [api](reference/api.md)；**不用 Python/Node？** 直接看 [plugin-developer-guide](plugins/plugin-developer-guide.md) §12.2（13 种语言最小实现，照抄即可） |
| 🔧 **部署运维** | 安装（[Windows](guides/install-release-windows.md) · [Linux/macOS/Termux 资产](guides/install-release-guide.md) · [**Termux 权威步骤**](guides/install-termux.md)）→ [configuration](guides/configuration.md) → [web-ui](features/web-ui.md) → [security](reference/security.md) |
| 📰 **了解版本变化** | [4.1 进度与未完成项](4.1/PROGRESS.md) → [4.1 发行说明](4.1/RELEASE.md) → [4.0 发布说明](4.0/RELEASE.md) → [3.0 发行说明](3.0/RELEASE_NOTES.md) → [CHANGELOG](../CHANGELOG.md) |
| 🛠 **改代码** | [development](guides/development.md)（目录结构 / 测试 / CI）→ [sdk](reference/sdk.md)（三层架构）→ [archive/](archive/README.md)（历史审计） |

## 目录结构

| 目录 | 放什么 |
| --- | --- |
| [guides/](guides/) | 上手与运维：快速开始、三种安装方式、配置项、开发约定 |
| [reference/](reference/) | 协议与接口参考：Plugin Protocol / SDK 能力矩阵 / Action·Event API / 消息模型 / 客户端档案与兼容矩阵 / 安全边界 |
| [plugins/](plugins/) | 插件开发：完整参考、五语言 SDK 单页、插件间通信、Plugin WebUI、最小实测契约 |
| [features/](features/) | 子系统说明：记忆、人格、MCP、表情包、Web UI |
| [reports/](reports/) | 验收与审计报告：多语言实测、插件间通信、Plugin WebUI、客户端兼容、缺口台账 |
| [architecture/](architecture/) | 架构审计与重构报告（Phase 0 审计 + 两轮收尾报告） |
| [reverse-engineering/](reverse-engineering/) | 协议逆向记录（OneBot11 / Milky）与来源获取 |
| [4.1/](4.1/) | v4.1：发行说明 + 进度与未完成项（补丁 / 接线清单） |
| [4.0/](4.0/) | v4.0：发布说明 / 通用工作台 / 后端 / 升级 |
| [3.0/](3.0/) | v3.0：发行说明 / 设计 / 升级 / 配置参考 / 验收登记（含 BLOCKED） |
| [archive/](archive/) | 历史版本报告（v1.x ~ v2.2.x） |


## 核心文档（每主题的唯一事实来源）

> ✍️ **维护约定（防重复）**：一个主题**只在下表对应的那一份文档里详细写**，其他地方只放一句摘要 + 链接。
> 改行为时先改这份，再回头核对别处有没有抄旧值 —— **测试数、默认值、页签数、版本号**最容易漂。

| 文档 | 内容 | 谁需要 |
| --- | --- | --- |
| **[quick-start.md](guides/quick-start.md)** | **第一层·小白快速开始**（10 分钟：创建 / manifest / 收发消息 / 记忆 / HTTP / 权限 / 完整例子 / 安装测试） | 插件新人 |
| **[plugin-developer-guide.md](plugins/plugin-developer-guide.md)** | **第二层·完整参考**（Manifest 规则 / Python·Node·JSON / **任意语言 exec §3.4** 与 **§12.2 十三种语言实测清单** / 生命周期 / Event·Action·Permission API / 超时·资源·安全 / 打包 / WebUI 安装） | 插件开发者 |
| **[plugin-developer-guide.md](plugins/plugin-developer-guide.md) §3.4 · §12.2** | **任意语言插件**：exec 协议三分钟说明 + **13 种语言完整最小实现**（C/C++/Go/Rust/Java/Kotlin/C#/TS/PHP/Lua/Ruby/Perl/R）+ 构建入口速查 + 排查清单 | 非 Python/Node 的插件作者 |
| [plugin-webui.md](plugins/plugin-webui.md) | **Plugin WebUI**（DSL 组件全集 / hook / 权限 / 文件 / 安全边界） | 插件开发者 |
| [protocol-implementation.md](reference/protocol-implementation.md) | **协议实现说明**：分层与依赖方向、一次往返经过谁、未知数据安全、档案如何进运行时、语料/契约测试组织、明确还没做的 | 协议/适配层开发者 |
| [client-compatibility-report.md](reports/client-compatibility-report.md) | **客户端兼容扩展最终报告**：§二十四 全部量化指标 + 证据等级分层 + BLOCKED 清单 + §二十二 禁令自查 | 评审 |
| [client-profiles.md](reference/client-profiles.md) | **客户端档案**：一个协议基线 + 多个客户端实现的已验证差异（四态 + quirks）、出站序列化怎么用、新客户端接入清单 | 协议/适配层开发者 |
| [client-compatibility.md](reference/client-compatibility.md) | **Client Compatibility Matrix**：逐能力 × 逐客户端（SUPPORTED/PARTIAL/UNSUPPORTED/UNKNOWN + 证据）| 协议/适配层开发者 |
| [plugin-webui-sdk.md](plugins/plugin-webui-sdk.md) | **五语言 Web UI SDK**（组件、类型化表单、分页与可运行示例） | 插件开发者 |
| [plugin-platform-api.md](reference/plugin-platform-api.md) | **插件平台 API（v2.19.0）**：25 个 action 的参数 / 权限 / 返回字段 —— 画像读写、网页搜索、群知识、人格与昵称解析、QQ空间、自动化状态与定时、私聊、群成员与群管理、文档解析 | 想让插件调用平台能力的开发者 |
| [plugin-webui-protocol.md](plugins/plugin-webui-protocol.md) | **统一 Plugin WebUI 协议**：`webui.page/action/asset` 三个协议方法 + 六项 `webui.*` 权限 + 受控 context + 20 类安全用例落点（五种语言同一套） | 插件开发者 |
| [plugin-protocol.md](reference/plugin-protocol.md) | **Plugin Protocol v1 规范**：JSON-Lines 线格式 / 必需 4 + 可选 14 方法（含插件间通信 3 项）/ 错误模型 / 版本与能力协商 / 选型理由 | 插件开发者 |
| [plugin-communication.md](plugins/plugin-communication.md) | **插件间通信协议**：五类消息 / 请求·响应·错误模型 / 12 个错误码 / 语言无关类型与 DTO / 十四节权限 / LOCAL·CORE·AUTO 路由 / 五语言 API 对照 | 插件开发者 |
| [plugin-sdk-minimal-test.md](plugins/plugin-sdk-minimal-test.md) | **多语言 SDK 最小化插件实测契约**：五种语言的 ping/get_info/echo、/sdk 命令表、动作形状、错误探针、Build/Load 分离 | 插件开发者 + 评审 |
| [plugin-sdk-minimal-report.md](reports/plugin-sdk-minimal-report.md) | **最小化插件实测报告**：§十七 验收表（11 行 × 5 语言）+ 七条跨语言链路 + §十八 17 问 + 五轮红→绿 | 评审 |
| [plugin-webui-migration.md](plugins/plugin-webui-migration.md) | **Plugin WebUI 迁移审计**（DSL → 真实 HTML：审计结论 / 迁移决策 / 不变量 / 证据与复现；状态 DONE） | 评审 |
| [plugin-webui-test.md](plugins/plugin-webui-test.md) | **Plugin WebUI 第二阶段测试说明**：现状审计（DSL vs HTML / 路由 / 零 JS 策略）、测试目录、安全边界、环境与阻塞口径 | 插件开发者 + 评审 |
| [plugin-webui-report.md](reports/plugin-webui-report.md) | **Plugin WebUI 第二阶段最终报告**：环境表 / 五语言矩阵 / 三条 E2E / 安全逐项 / 回归 / QQ-P2P=BLOCKED 单列 / Gate A–R 判定 | 评审 |
| [plugin-webui-e2e-report.md](reports/plugin-webui-e2e-report.md) | **Plugin WebUI 真浏览器 E2E 报告**（任务书 §8/§26/§28/§31）：真 Chromium（Playwright）+ 真 WebUI 服务器 + 真插件进程；本机 BLOCKED 逐项理由 + §28 三条链路状态 + CI 片段 | 评审 |
| [plugin-communication-report.md](reports/plugin-communication-report.md) | **插件间通信最终验收报告**：§二十八 逐项结论 + 三条核心路径 + 禁止事项自查 + 诚实边界 | 评审 |
| [plugin-sdk.md](plugins/plugin-sdk.md) | **多语言 SDK 指南**：五语言 API 对照 / 能力对齐 / 新语言接入清单；单语言参考见 [typescript](plugins/plugin-sdk-typescript.md) · [go](plugins/plugin-sdk-go.md) · [rust](plugins/plugin-sdk-rust.md) · [java](plugins/plugin-sdk-java.md) | 插件开发者（非 Python）|
| [plugin-sdk-capabilities.md](reference/plugin-sdk-capabilities.md) | **Capability Matrix**：逐能力四态（SUPPORTED/PARTIAL/UNSUPPORTED/UNKNOWN）+ CI 证据 | 插件开发者 + 评审 |
| [plugin-final-report.md](reports/plugin-final-report.md) | **三份任务书最终报告**：逐条必答清单 + 真实数字 + 复核命令 | 评审 |
| [sdk.md](reference/sdk.md) | SDK 模式全参考：Event 字段 / BotMessage / Matcher / 多轮交互 / 定时 / 权限 / FAQ + **附录 A 能力与兼容矩阵**（端点映射 / 网关兼容 / v2.1 缺口台账） | 插件开发者 |
| [api.md](reference/api.md) | **API 权威速查总表**（方法 × 作用 × 权限 × 章节，自动生成） | 插件开发者 |
| [configuration.md](guides/configuration.md) | 全部配置项 / `.env` / 优先级 / 功能开关表 / **分句回复（SPLIT_REPLY_*）** / **私聊（PRIVATE_CHAT_*）** / **AI 工具层** / 存储后端与迁移工具 | 运维 |
| [web-ui.md](features/web-ui.md) | Web UI：**v3.0 起按软件 → 账号重排**的工作台、账号工作区各页、**v4.1 洞察页（六分节）与媒体库页**、配置库 / 12 种语言 / 零 JavaScript / 背景裁剪 / 自适应断点 / 缓存 | 运维 |
| [security.md](reference/security.md) | **安全规则权威**：SSRF / 注入 / 权限 / 资源上限 / 指标 / 已知边界 | 运维 + 开发者 |
| [memory.md](features/memory.md) | 记忆体系：Context / Memory / 群知识 / 花语记忆（BlossomMemory） | 运维 + 开发者 |
| [persona.md](features/persona.md) | 人格系统（内置三套 / 群 / 全局 / 管理员补充规则） | 运维 |
| [mcp.md](features/mcp.md) | MCP 工具服务器（单 server / 插件式多 server / SSRF 防护） | 运维 + 开发者 |
| [stickers.md](features/stickers.md) | 表情包系统 | 运维 |
| [search.md](features/search.md) | 网页搜索：4 个免 Key 引擎 + DeepSeek 原生搜索（Anthropic 兼容 + 服务端 web_search 工具）/ 自动编排与回退 / **付费总开关 SEARCH_PAID_ENABLED** / AI 自主选引擎 / SSRF 与不可信输入边界 | 运维 + 开发者 |
| [development.md](guides/development.md) | 开发约定 / 目录结构 / 测试与 CI / 存储后端扩展 | 开发者 |
| [performance.md](guides/performance.md) | **性能基线**：本地处理链实测（0.128 ms）/ 内存占用（85 MB）/ **树莓派各代可行性估算** / SD 卡与 IO 注意事项；跑 `scripts/bench.py` 可复现 | 运维 |
| [install-termux.md](guides/install-termux.md) | **Termux 部署权威步骤**（镜像源 / 依赖 / SSL 与编译报错排查） | 运维 |
| [install-release-guide.md](guides/install-release-guide.md) | Release 资产用法：Linux / macOS / Termux 源码包（含 `build-termux.sh`） | 运维 |
| [install-release-windows.md](guides/install-release-windows.md) | Windows exe 用法 / 首次配置 / 常见问题 | 运维 |
| [onebot-compatibility.md](reference/onebot-compatibility.md) | OneBot v11 全平台兼容（连接层 / 发送通道 / 识图 / 能力矩阵） | 运维 |
| [onebot12-research.md](reference/onebot12-research.md) | **OneBot 12 研究报告**（规范级研究 + 未接入生产的骨架适配器；状态 `NOT_REAL_DEVICE_VALIDATED`，不得声称支持 v12） | 协议/适配层开发者 |
| [milky-protocol.md](reference/milky-protocol.md) | Milky 协议支持（配置 / 事件格式 / API 调用 / 已知边界） | 运维 |
| [protocol-reverse-engineering.md](reverse-engineering/protocol-reverse-engineering.md) | **协议逆向总报告**：客户端源码证据（`[CODE]` 行号）/ 归一化差距 / 下一步 / **更正记录** | 开发者 |
| [client-compatibility.md](reference/client-compatibility.md) | **客户端兼容矩阵**：OneBot 11 / Milky / NapCat / Lagrange / SnowLuma / LLBot 逐项对照 + 生态覆盖分级 | 开发者 |
| [message-model.md](reference/message-model.md) | **归一化消息模型**：`InternalEvent` / `NormalizedSegment` 字段、四协议映射表、`[UNKNOWN]` 清单 | 开发者 |
| [adapter-architecture.md](reference/adapter-architecture.md) | **Adapter 分层架构**：依赖方向硬约束 / 数据流 / 归一化契约 / 接入新客户端五步清单 | 开发者 |
| [mvp-analysis.md](reports/mvp-analysis.md) | **MVP 对照报告**：事实清单 / 为什么能工作 / 值得迁移 / 不能直接迁移 | 开发者 |
| [source-acquisition.md](reverse-engineering/source-acquisition.md) | **源码获取台账**：15 个仓库与 commit、各客户端 `SOURCE_*` 状态（含失败与更正） | 开发者 |
| [architecture/](architecture/README.md) | **架构 ADR 集**：ADR-001 传输解耦 / ADR-002 能力模型 / ADR-003 Adapter 边界与契约 / ADR-004 虚拟协议实验（新增协议 PEC = 0） | 开发者 |
| [architecture/final-acceptance-report.md](architecture/final-acceptance-report.md) | **最终验收报告**（任务书 §36 数字块）：真实数字 + 八项绝对门槛 + BLOCKED 证据 | 开发者 |
| [architecture/acceptance-metrics.md](architecture/acceptance-metrics.md) | **验收 Dashboard**：八项绝对门槛 + Gate A–Z 实测值 + 逐提交 CI 真实结论 | 开发者 |
| [protocol-gap-closure.md](reports/protocol-gap-closure.md) | **协议缺口台账**：A 部分 G1–G8 封口状态 / DoD 九段链 / BLOCKED 与证据 | 开发者 |
| [v2.6.0-semantic-conflicts.md](reports/v2.6.0-semantic-conflicts.md) | **v2.6.0 语义冲突审计**（C1–C8：冷却计数 / 段长休眠 / 上限劫持 / 流式绕过记忆 / 段间隔 / 查重首段 / 二次截断 / 陈旧注释），v2.7.0 已全部修复 | 开发者 |
| [v2.6.0-wiring-audit.md](reports/v2.6.0-wiring-audit.md) | **v2.6.0 架构链路审计**（W1–W9：攒完再发 / 绕过注入链 / 记忆断联 / 双倍预算 / 门禁盲区 / 文档陈旧），v2.7.0 已全部修复 | 开发者 |
| [v2.7.0-loopback-model.md](reports/v2.7.0-loopback-model.md) | **本机回环模型接入**：免密钥判定规则 / 三入口配置 / 覆盖范围 / 局域网为何不放行 | 运维 |
| [v2.8.0-daily-digest.md](reports/v2.8.0-daily-digest.md) | **每日凌晨群聊摘要**（移植 DSH compaction）：嵌套合并 / 既定背景 / 收敛检查 / 定点触发 / 三处落地 / 集成暗坑 | 运维 |
| [napcat-admin-qzone.md](reference/napcat-admin-qzone.md) | **NapCat 群管理 / QQ空间 动作对照**：12 个群管动作与 QQ空间三接口的参数·底层实现·认证链·协议结构（v4.18.41 实测，含文档缺口） | 开发者 |

## 归档

各阶段的审计 / 评审 / 交付报告见 [archive/](archive/README.md) —— 它们是**当时的既定事实记录，不随版本更新**；
查当前行为一律以上表为准。

- [更新公告（announcements）](announcements/v2.18.0.md) — 面向使用者的版本要点
