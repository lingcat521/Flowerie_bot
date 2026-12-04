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
- 真账号链路：**BLOCKED BY EXTERNAL DEPENDENCY**。
- DM：按授权开放，未授权一律 UNSUPPORTED `[DOC]`。

### 5. 2.19.7 样本升级迁移
- **可在本机完整验收**：`tests/test_migration_from_2x.py` 构造样本（手工 `.env`、DB 待同步项、app_config、插件 KV）→ 预览逐项比对 → 事务应用 → 重复迁移幂等 `[FIXTURE]`。
- 桌面/手机新增账号、诊断、改配置、发测试消息、撤销授权：WebUI 阶段四验收。

### 6. v1 插件兼容 + 五语言 SDK 跨语言调用 + 三平台产物
- v1 插件兼容：QQ 单账号主链路未动，既有插件测试套件即回归门禁 `[CODE]`；QQ 兼容视图 `src/core/legacy_compat.py`。
- 五语言 SDK 跨语言调用：复用既有 `plugin.call` 总线与 SDK 契约测试（阶段五在插件应用上下文复验）`[CODE]`。
- 插件应用（§6 的安装/升级/回退/锁文件）：**阶段五交付**，本阶段不做。

## 兼容台账（真机阶段填写；模板）

| 软件 | 账号类型 | 协议 | 实现/版本 | 传输模式 | 入站文本 | 回执 | 备注 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| QQ | 个人 | OB11 | NapCat（版本） | 反向 WS | 待测 | 待测 | 既有路径 |
| 微信 | 个人 | OB11 | Akasha/WeFlow（版本） | 待定 | 待测 | 待测 | BLOCKED |
| 微信 | 个人 | OB12 | ComWeChat（版本） | 待定 | 待测 | 待测 | BLOCKED |
| 微信 | 公众号 | OB11/12 | onebots/wechat、onebot-woap | 待定 | 待测 | 待测 | BLOCKED |
| 企业微信 | 租户 | OB11/12 | onebots 企微适配器 | 待定 | 待测 | 待测 | BLOCKED |
| Instagram | 专业 | OB11 | onebots Instagram Messaging | 待定 | 待测 | 待测 | BLOCKED |
| 飞书 | 租户 | OB12 | onebots 飞书 | 待定 | 待测 | 待测 | BLOCKED |

## 纵向原型（§7 开头）状态

- 现有 QQ + 一个非 NapCat 端同时在线、回复回原账号：**代码路径本阶段交付**（统一连接 + 账号作用域），真机闭环 BLOCKED BY EXTERNAL DEPENDENCY。
- 面板改账号设置 → 重启后只影响该账号：配置库账号作用域 + 迁移 `[CODE/FIXTURE]`；面板 UI 阶段四。
- 旧 QQ 插件仍可工作：既有链路未动 `[CODE]`。

## 已知缺口（不删）

- reverse_ws 多连接服务端的**组合根装配**（服务端本体已交付 [FIXTURE]）。
- http_poll（取事件动作轮询）：真机阶段按实现能力开放。
- OB12 能力台账已按 031555f 组合根接线更新（container_wired=True｜forward_ws/http_webhook；MESSAGE_SEND=PARTIAL）；**reverse_ws 多连接服务端的装配未接**仍登记为缺口。
- FileVaultBackend 非加密（平台限制：stdlib 无 AES、不允许新增依赖）。
- 插件应用体系（§6）：阶段五。
- 配置库键注册表仅覆盖 54 个全局键（2.x 全量 271 键的子集）：待补全注册（进行中）。
