# 生命周期架构优化验收

基线为 main 分支提交 `9364b242267177d191e76396892178d19a3ff36d`（v2.19.5）。实现对应用户提供的《Flowerie_bot 底层架构优化计划书》A0、A1、A2、B、C。配置事务方案已按用户要求舍弃。

本报告记录 `f92b50a` 生命周期阶段的交付。后续按新指令追加的配置事务与恢复规则见[配置说明](../guides/configuration.md)。

## A0 基线资源表

以下创建和关闭关系已通过源码确认。基线只运行组件级关闭测试，真实入口异常回收随后由新增测试验证。

A0 时“创建位置、实际打开位置、正常关闭责任、缺失的中断清理”均标记为**源码确认**。“生产入口的实际关闭次数、半启动回收和异常时顺序”标记为**待验证**，随后在 A1/A2 的生产装配测试中验证。

| 组件 | 创建位置 | 实际打开资源 | 调用方 | 基线正常关闭 | 基线启动中断 |
|---|---|---|---|---|---|
| 路由后台任务 | `main → MessageRouter` | `MessageRouter.start` 注册任务 | 主动聊天、备份、摘要等 | `MessageRouter.stop` | start 到 WS run 之前缺少外层清理 |
| 插件运行时 | `main → PluginManager` | `start_all` 启动子进程和调度器 | 路由、Web UI、插件通信 | `PluginManager.shutdown` | 启动阶段缺少外层清理 |
| Web UI | `main → WebUIServer` | `start` 创建 runner 和 TCP site | 管理员 HTTP 请求 | `stop` | 监听失败时 runner 未清理 |
| 共享搜索 | `main → WebSearchService` | 第一次访问 `client` | AI 工具、插件平台、Web UI | 无显式 close | 无显式 close |
| 工具画像库 | `main → ProfileStore` | 第一次读写触发 `_ensure` | AI 工具读取已有画像 | 无显式 close | 无显式 close |
| 提取画像库 | `main → MemberProfileService(ProfileStore)` | 第一次读写触发 `_ensure` | 摘要后提取、画像管理 | `MemberProfileService.close` 关闭自己 store | 启动阶段缺少外层清理 |
| 摘要库 | `main → DigestStore` | 启动时 `load_all` 或第一次保存 | 每日摘要、插件平台 | 无显式 close | 无显式 close |
| AIClient、Sender | `main` 的 `async with` | 异步上下文入口 | 消息路由及工具 | 原有上下文退出 | 已进入的上下文负责退出 |
| SettingsRepository、MemoryManager | `main` | 构造时打开存储 | 配置、记忆及备份 | 手工关闭段 | 校验或装配失败可绕过关闭段 |
| BlossomMemory | `main` | 模型客户端和存储构造时 | 高级记忆 | manager 的 close | 部分构造失败缺少回收 |

CI 使用 Python 3.14。本次准备了独立 Python 3.14 环境并安装 requirements.txt、pytest、pytest-asyncio、ruff、psycopg 和 psycopg-pool。修改前执行：

```sh
python -m pytest -q tests/test_main_wiring.py tests/test_graceful_shutdown.py
```

结果为 **4 passed**。这组基线验证组件启动和关闭，未证明真实入口能清理启动中断。

## 实现与行为约束

A1、A2 在 main.py 内使用标准库 AsyncExitStack 记录释放责任。停止顺序为 Web UI 和 WS 入口、插件和适配器实例、路由后台任务及最后一次备份、借用的搜索与解析客户端和库、Sender 和 AIClient、基础存储。AIClient 和 Sender 继续由原有异步上下文管理。

共享搜索、工具画像库、提取画像服务和摘要库分别登记自己的关闭责任。工具画像读取保持独立于 PROFILE_ENABLED。Blossom 模型客户端在整个管理器构造成功前登记临时释放责任，成功后转交管理器。单个清理失败记录完整异常，其余释放步骤继续执行，启动或运行的原始异常继续传播。

WebUIServer.start 在 setup 或 listen 失败时清理 runner。端口冲突仍由 main 捕获后继续启动机器人。stop 可在半启动或已停止状态调用。HTTP 监听生命周期集中在 src/transport/webui_lifecycle.py，WebUIServer 继承原有公开方法，满足仓库的模块大小守卫及传输依赖边界。

B 将 PolicyEngine 和 BudgetManager 移到 MemeSummaryService 构造之前。梗总结直接接收 budget 参数，聊天、已启用的每日摘要和画像服务共享同一对象。

C 仅提取模型回复后的连续 `if reply` 分支到 ReplyDispatchMixin._dispatch_group_reply。记忆更新和空回复兜底仍留在原路由位置。测试固定了重复回复、显式表情包失败后返回、成功后状态更新、表情包冷却和多文本发送轨迹。多文本沿用原有整次回复计数和合并上下文行为。将 Git 基线中该分支提取成临时函数，再执行同一组轨迹测试，结果为 5 passed；新方法执行同组测试同样通过。

## 验证范围与回退

`tests/test_main_lifecycle.py` 调用生产 `main()`，用临时真实 SQLite 库、模拟 HTTP 传输以及替换的 QQ WS 运行边界验证正常关闭和失败关闭。覆盖摘要开关、画像提取关闭时读取旧数据、Web UI 关闭时搜索、预算对象同一性、router.start 后失败、插件部分启动失败、WS 失败、取消和清理失败。另用实际临时 TCP 端口验证 Web UI 冲突降级。

数据库结构、插件协议和用户配置与基线一致。回退 C 可恢复 message_router.py、reply_dispatch.py 并删除对应新增测试。回退 A1/A2/B 可恢复 main.py、web_ui.py、blossom_memory.py 及两个静态接线测试，删除新增 main 生命周期测试和 src/transport/webui_lifecycle.py。所有恢复均以该基线为参照。

| 卡片 | 本地提交 | 评审内容 |
|---|---|---|
| A1 | `a98af28` | 共享搜索和辅助库正常关闭 |
| A2 | `5cf33d4`、`f62418c`、`be1a931` | 启动中断清理、错误隔离、Web UI 半启动清理和生命周期模块 |
| B | `3ba99ca` | 构造时注入共享预算 |
| C | `7f2a210` | 群聊发送职责提取和轨迹测试 |

整轮回退可在该分支逆序 revert 上表中的提交。单独回退某卡片时应检查后续卡片的依赖并运行其验收用例。

## 实际验收记录

在上述 Python 3.14 环境执行项目 CI 分组命令：

```sh
python -m pytest -q -rs --ignore=tests/sdk --ignore=tests/webui --ignore=tests/e2e
python -m pytest -q -rs tests/sdk tests/webui tests/e2e
python tests/acceptance_check.py
ruff check .
```

- Python 3.14.10，requirements.txt 及 CI Python 测试依赖已安装。
- 最终核心 CI 分组为 **2582 passed、58 skipped、2 warnings**，耗时 183.10 秒。跳过项包括真实网关、未提供的编译器与 PostgreSQL 服务。
- 生产生命周期、画像、摘要、共享预算及群聊发送轨迹的定向测试为 76 passed。
- 路由、私聊、跨协议、原有优雅关闭、预算、组合根接线及 Web UI 定向测试为 141 passed。
- 最终 HTTP 生命周期模块定位后，架构守卫、main 生命周期、Web UI、组合根及优雅关闭定向测试为 115 passed。
- 最终代码使用隔离目录和配置启动真实 main.py 子进程，HTTP 返回 200，随后发送 SIGINT。进程正常完成 shutdown_finished 并以状态 0 退出，无 shutdown_cleanup_failed 或未关闭客户端日志。
- Ruff 全仓库检查及 git diff --check 通过。
- SDK、插件 Web UI 与浏览器矩阵执行结果为 185 passed、18 skipped、1 failed。唯一失败为 `test_mobile_navigation_expands_and_links_clickable`，原始 `9364b24` 的同一用例独立复跑同样失败。
- `python tests/acceptance_check.py` 为 36/37 项通过。其中“实际启动 main.py”通过，真实端口返回 HTTP 200；另起的 WebUIServer 组件登录、配置读写、重启加载、主题、上传及隔离检查均通过。
- 验收脚本中的全量 pytest 子阶段失败。该脚本将同步 Playwright 浏览器夹具和异步单测放在同一个 pytest 进程；在原始提交运行失败的手机导航用例再运行原有三项优雅关闭测试，可复现 4 failed，后三项报 `Runner.run() cannot be called from a running event loop`。CI 原本将浏览器 E2E 放在独立作业，本次也按其分组分别执行并记录结果。
- 未验证真实 QQ 网关和真实模型调用。PostgreSQL 未配置 TEST_POSTGRES_URL，相关用例跳过；Java 编译器及部分其他语言工具链未提供，相应矩阵用例按仓库规则跳过。浏览器已安装并实际执行 Chromium 检查。

上述浏览器与验收脚本问题在基线同样可复现。其页面布局及测试编排属于本次生命周期计划之外，保留失败证据供后续处理。

## 后续配置事务

2026-11-27 按新指令基于生命周期交付 `f92b50a` 实现配置事务。整批配置及待同步键一起提交到 SQLite，成功后发布运行配置，再同步 .env；文件写入或同步确认失败时保留待办，下次保存或启动时恢复。新增表仅记录待同步键，旧数据库自动升级。

新增 11 项测试覆盖配置行或待办行写入失败回滚、文件同步失败、两个进程中断点、同步确认失败、并发批量保存、旧库升级、API 警告、密钥清除及数据库失败响应。相关回归为 194 passed。最终核心 CI 分组为 **2593 passed、58 skipped、2 warnings**，耗时 178.78 秒，Ruff 和差异检查通过。环境跳过范围与生命周期阶段一致。
