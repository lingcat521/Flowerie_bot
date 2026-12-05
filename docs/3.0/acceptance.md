# Flowerie 3.0.0 验收登记

> 对应 `/storage/emulated/0/3.0.0.txt` §7 末尾「可以发 3.0.0 的条件」。
> **登记纪律**：每条记录证据等级 `[CODE]/[DOC]/[FIXTURE]/[INFERENCE]/[UNKNOWN]`；真机/外部账号未到位前一律 `BLOCKED BY EXTERNAL DEPENDENCY`，不用模拟数据冒充真机；缺口不删、UNKNOWN 不升 SUPPORTED。

## 外部依赖清单（等待管理员提供）

| 依赖 | 用途 | 状态 |
| --- | --- | --- |
| 微信测试网关与账号（Akasha-WeChat/WeFlow OB11、ComWeChat OB12、onebots 微信适配器 任一） | 验收项 1 的微信侧真机闭环 | **未提供** |
| Instagram 测试账号（onebots Instagram Messaging 适配器） | 验收项 1 的 IG 私信真机闭环 | **未提供** |
| 飞书测试网关与账号（onebots 飞书适配器） | 验收项 1 的飞书群聊真机闭环 + 纵向原型 | **未提供** |
| X 开发者应用与 OAuth 测试账号 | 验收项 4 的 X 全链路 | **未提供** |
| 真机协议端与测试群（QQ：NapCat + 一个非 NapCat 实现） | 验收项 1/2/3 真机部分 | **未提供** |

## 六项发布条件当前状态

### 1. QQ 回归 + 微信/IG/飞书真机收发闭环
- QQ OneBot11 路径回归：**代码基线未动**（`message_router`/`main.py` 既有链路保持），回归门禁沿用既有 pytest 套件 `[CODE]`。
- QQ Milky 路径回归：同上 `[CODE]`。
- 微信 / Instagram / 飞书真机闭环：**BLOCKED BY EXTERNAL DEPENDENCY**。
- 代码侧交付（供真机接好后直接用）：OB11/OB12 双协议生产解析（`src/adapters/onebot12_parser.py`、`onebot12_actions.py`）`[CODE]`、统一连接管理（`src/transport/universal_connections.py`）`[FIXTURE]` 级双账号回环测试、实现探测 `src/adapters/implementation_probe.py` `[CODE]`。
- 「至少两种独立项目的非 NapCat 端、OB11 与 OB12 均有成功案例」：待真机阶段填写（登记表模板见下「兼容台账」）。

### 2. 通用 OneBot 配置跑通正反向 WS / Webhook+HTTP
- 正向 WS（Flowerie 连出）：`UniversalConnection(transport_kind="forward_ws")` `[FIXTURE]`（进程内假网关验收：事件入站/动作出站/断线重连/多账号隔离）。
- Webhook + HTTP 动作：`http_webhook` 模式 `[FIXTURE]`。
- 反向 WS 多连接复用：`MultiAccountWSServer`（`src/transport/ws_multi_account.py`）已交付 `[FIXTURE]`（三级路由/token 绑定/unbound 缓冲回放/单连接隔离，11 passed）；**组合根装配未接**（main.py 目前只装配 forward_ws/http_webhook）——收尾任务，不假装已接。
- 只在实现提供取事件动作时开放轮询：**待真机**（HTTP 轮询 `http_poll` 登记 UNKNOWN，未实现）。
- 每个扩展功能独立记录支持/部分/未知/不支持：见「兼容台账」。

### 3. 多账号多平台不串用 + 掉线隔离
- 单测/fixture 级：`tests/test_account_scope.py`（双账号同外部会话 ID 状态隔离）+ `tests/test_universal_connections.py`（掉线隔离）`[FIXTURE]`。
- 真机（同平台两账号、多账号网关共用外部会话 ID）：**BLOCKED BY EXTERNAL DEPENDENCY**。

### 4. X OAuth 绑定 + 提及 + 人工发布 + 异常恢复
- 代码 + `httpx.MockTransport` 测试桩全分支：OAuth2 PKCE、mentions 分页/去重/高水位、发帖/回复、pending_receipt、429/401 恢复 `[FIXTURE]`。
- 编排胶水层（wave 6）：`x_binding.py`（bind_account/refresh_serial/invalidate）+ `x_workflow.py`（poll_mentions/拟稿→人工发布）+ 19 passed `[FIXTURE]`；token 明文字节级扫描确认不落库表（只进 vault）。
- 真账号链路：**BLOCKED BY EXTERNAL DEPENDENCY**。
- DM：按授权开放，未授权一律 UNSUPPORTED `[DOC]`。
- 原子能力缺口登记：`XOAuth._invalid` 集合只增不减（重绑后无公开清除接口，需新实例才恢复 `is_authorized`），建议补 `clear_invalid`。

### 5. 2.19.7 样本升级迁移
- **可在本机完整验收**：`tests/test_migration_from_2x.py` 构造样本（手工 `.env`、DB 待同步项、app_config、插件 KV）→ 预览逐项比对 → 事务应用 → 重复迁移幂等 `[FIXTURE]`。
- 桌面/手机新增账号、诊断、改配置、发测试消息、撤销授权：WebUI 阶段四验收。

### 6. v1 插件兼容 + 五语言 SDK 跨语言调用 + 三平台产物
- v1 插件兼容：QQ 单账号主链路未动，既有插件测试套件即回归门禁 `[CODE]`；QQ 兼容视图 `src/core/legacy_compat.py`。
- 五语言 SDK 跨语言调用：复用既有 `plugin.call` 总线与 SDK 契约测试，并在插件应用上下文做了跨语言复验 `[CODE]`——`tests/test_sdk_app_context.py`（12 passed, 2 skipped）：caller 固定为 Python SDK 示例插件，callee 为 typescript/rust/ruby/perl 最小插件，真实 `AppTestRig`+`PluginBus` 握手与调用；响应模型断言（成功 keys 恰为 `request_id/ok/result`，错误为 `request_id/ok/error`）；错误路径 `METHOD_NOT_FOUND`（含 exposed 列表）与 `PERMISSION_DENIED`（空授权）；调用统计计数递增、trace 注入不破坏响应模型、`shutdown_all` 后 `/proc` 零残留。go/java 按真实工具链检测 skip（`shutil.which`，理由写明），**不假跑、不把 skip 伪装成 pass**。
- 三平台产物：本机 android-arm64 记 SDK 源码实测（`tests/test_platform_artifact_table_android_arm64`，sha256 摘要）；编译型产物本机未构建不假造；**linux-x64 / win-x64 无对应机器 → `BLOCKED BY EXTERNAL DEPENDENCY`**（需要管理员提供或 CI runner）。
- 插件应用（§6 的安装/升级/回退/锁文件）：**阶段五地基已交付（wave 7）**——应用清单/服务契约解析（`app_spec.py`，45 passed）、部署事务引擎（`app_deploy*.py`，31 passed，含真实事务中断幂等性 FaultyTxn 证明）、CLI 开发工具 check/test/pack（`tools/app_cli.py`，25 passed）、2.x 托管迁移盘点器（`app_inventory.py`，18 passed，只读+脱敏不变式断言）。**尚未交付**：锁文件 `flowerie.lock.json` 落盘与跨机导出复现、`services.call(alias, ...)` 别名解析调用链（接 PluginBus）、应用管理 WebUI 页（详情/升级差异/操作记录）、五语言 SDK 在应用上下文的复验、三平台产物实测、花璃群刊首发应用编排（fixture 已具备）。

## 兼容台账（文档级已登记，真机实测待填）

登记机制：`src/adapters/implementation_registry.py`（`ImplementationRegistry` + `known_descriptions()`）；证据等级与探测结果由 `record_probe` 保守单调写入（verified 不被 partial/unknown 降级）。下表为**文档级 [DOC] 登记**，真机联调后由探测结果替换。

| 软件 | 账号类型 | 协议 | 实现 | 证据等级 | 传输模式 | 入站文本 | 回执 | 备注 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| QQ | 个人 | OB11 | napcat（NapCatQQ，2.x 既有主链路默认协议端） | [DOC] | 反向 WS | 待测 | 待测 | 真机 BLOCKED BY EXTERNAL DEPENDENCY |
| QQ | 个人 | OB11 | lagrange.onebot（SSOL） | [DOC] | 待定 | 待测 | 待测 | BLOCKED |
| QQ | 个人 | OB11 | llbot（另提供 Milky 接入，§2 点名） | [DOC] | 待定 | 待测 | 待测 | BLOCKED |
| 微信 | 个人 | OB11 | akashawe_chat（与 WeFlow 客户端桥接） | [DOC] | 待定 | 待测 | 待测 | BLOCKED |
| 微信 | 个人 | OB11 | weflow（经 Akasha-WeChat 桥） | [DOC] | 待定 | 待测 | 待测 | BLOCKED |
| 微信 | 个人 | OB12 | com_wechat（ComWeChatBotClient） | [DOC] | 待定 | 待测 | 待测 | BLOCKED |
| 微信 | 公众号 | OB11 | onebot_woap（onebot-woap） | [DOC] | 待定 | 待测 | 待测 | BLOCKED |
| 微信/企微/IG/飞书 | 多平台 | OB11/12 | onebots（ClawBot/iLink、公众号、企微、Instagram Messaging、飞书适配器） | [DOC] | 待定 | 待测 | 待测 | BLOCKED |
| （参考）多平台 | — | OB11/12 | reference-bridge（本仓库 tests/fixtures 参考网关） | [CODE] | forward_ws/reverse_ws/http_webhook | [FIXTURE] 回环验证 | [FIXTURE] | 验收条件 2「没有内置名称的参考实现」；真机外 |

**规则**：evidence_level==unknown 的行真机联调前一律标 BLOCKED BY EXTERNAL DEPENDENCY + note「真机联调未做」；unknown 不升 verified，verified 不被 partial/unknown 降级（`ImplementationRegistry` 单调性，37 passed 覆盖）。

## 纵向原型（§7 开头）状态

- 现有 QQ + 一个非 NapCat 端同时在线、回复回原账号：**`tests/test_vertical_prototype.py` 已交付 [FIXTURE]**——QQ 默认账号（OB11 reverse 存量路径）+ 飞书账号（OB12 forward_ws 新路径）同时在线，两端同发同一文本、各自原账号收到罐头回复、无跨账号串号；QQ 侧确认仍走 `message_router`/`ws_server`（v1 插件路径不变）。真机闭环 BLOCKED BY EXTERNAL DEPENDENCY。
- 面板改账号设置 → 重启后只影响该账号：配置库账号作用域 + 迁移 `[CODE/FIXTURE]`；**行为级证据 [FIXTURE]**：飞书账号 `DAILY_AI_CALL_BUDGET=1` → 重启后第二条消息被账号级预算拦截（`budget_rejected` 日志），QQ 侧连发两条照常回复。
- 旧 QQ 插件仍可工作：既有链路未动 `[CODE]`。

## 已知缺口（不删）

- reverse_ws 多连接服务端的**组合根装配**（服务端本体已交付 [FIXTURE]）。
- http_poll（取事件动作轮询）：真机阶段按实现能力开放。
- OB12 能力台账已按 031555f 组合根接线更新（container_wired=True｜forward_ws/http_webhook；MESSAGE_SEND=PARTIAL）；**reverse_ws 多连接服务端的装配未接**仍登记为缺口。
- FileVaultBackend 非加密（平台限制：stdlib 无 AES、不允许新增依赖）。
- 插件应用体系剩余件（锁文件/services.call 调用链/管理页/SDK 复验/三平台产物/群刊编排）：**全部已交付**——锁文件 `app_lock.py`（35 passed）、`services.call` 调用链 `app_services.py`（38 passed）、应用管理页 `app_pages.py`+`app_router.py`（28 passed）、群刊首发应用双排版器验收（13 passed）、托管卸载 `app_lifecycle.py`（22 passed）、X 轮询闭环 `x_poller.py`（23 passed）、五语言 SDK 应用上下文矩阵 `test_sdk_app_context.py`（12 passed, 2 真实工具链 skip）。剩余：三平台产物实测（linux-x64/win-x64 无对应机器 BLOCKED BY EXTERNAL DEPENDENCY）、session_scope 登记表。
- ~~`XOAuth._invalid` 集合只增不减~~ **已修复**：`clear_invalid` 公开方法 + 成功路径自动清除（w8-gapfix）。
- ~~`from_2x._display` 对 list 默认 60 字符截断~~ **已修复**（w8-gapfix）：列表默认值完整序列化，apply 写盘兜底用原始值；POKE_REPLIES 类键的注册阻塞取消（schema 增列 list_str 类型仍待补）。
- WebUI 旧入口 `/panel/nicknames` 已有既有 GET 路由不能覆盖；`/panel?tab=nicknames` 查询式书签需改 `_handle_panel` 内部逻辑（待裁决）。
- ~~platform_nav.ACCOUNT_PAGES 未登记 overview/connections/diagnostics/config 页名~~ **已修复**（w8-gapfix）。
- ~~w8-stage6 缺陷 A（http_webhook 事件入站未接线 + 向导参数名不一致）~~ **已修复**：`src/transport/webhook_ingress.py` 接收端接入 main.py 组合根（路由四路优先级 + 异常隔离，10 passed）；装配器兼容向导键名（url > gateway_url > http_action_url）。
- ~~w8-stage6 缺陷 B（import_toml 把 connection_params 混入 batch_set，配置值静默不落盘）~~ **已修复**：单遍分拣连接/配置列表；xfail 守护已转 xpass。
