# Flowerie 3.0.0 发行说明

> 版本：**3.0.0**（单一版本源 `pyproject.toml`；启动横幅显示 `Flowerie · 花璃   v3.0.0`）。
> 管理员升级步骤见 [UPGRADE.md](UPGRADE.md)；配置库全量键索引见 [CONFIG_REFERENCE.md](CONFIG_REFERENCE.md)；
> 验收状态与证据等级一律以 [acceptance.md](acceptance.md) 为准——本文**不删缺口、不把 BLOCKED 写成 SUPPORTED**。

## 1. 这一期做了什么

3.0 把花璃从「QQ 单账号插件平台」变成「多软件、多账号的插件平台」：管理员先选软件和账号，再选连接方式、
会话与插件；同一台 Flowerie 可以同时服务 QQ、微信、Instagram、飞书和 X。配套地，日常配置从 `.env`
手工编辑收敛进**配置库**，WebUI 按**软件**重排，多个插件可以组成一套独立发布、升级和回退的「插件应用」。

## 2. 主要新特性

- **多账号多平台**：软件（Platform）/ 账号（Account）/ 实现 / 连接（Connection）各自独立标识；外部 ID
  一律不透明字符串（保留前导零、超长数字、非数字 ID）。一个微信端掉线，其他账号继续收发；消息沿原账号
  回复。内置 QQ / 微信 / Instagram / 飞书 / X，可加自定义软件。验收：`[CODE/FIXTURE]`（单测 + 参考网关
  双账号回环）；真机闭环 **BLOCKED BY EXTERNAL DEPENDENCY**。
- **通用 OneBot 接入**：OB11 / OB12 双协议生产解析与动作序列化（ID 全字符串）、实现探测（只读）、统一连接
  管理（`forward_ws` / `http_webhook` / 反向 WS 存量路径）。新软件只要能输出 OneBot 事件即有正式接入路径。
- **配置库取代大部分 .env**：`data/config_store.db`（键注册表 + 按作用域取值 + 修订号 + 审计 + 脱敏 TOML
  导出/导入预览）。取值优先级「会话 > 账号 > 软件 > 全局 > 内置默认」；页面区分立即生效 / 需重连 / 需重启。
- **X 官方 API v2**：每账号 OAuth 2.0 + PKCE 绑定、提及拉取（分页去重 + 高水位）、人工发帖与回复、
  按账号端点限流与 429 恢复、写请求「结果待核对」不自动重发。自动化回复需 X 书面批准——首发只做
  「收件、拟稿、人工发布」。验收：`[FIXTURE]`（MockTransport 全分支）；真账号 BLOCKED。
- **WebUI 按软件重排**：软件一级导航 + 账号工作区；账号名、软件名与操作目标在每个写入页面持续可见；
  重要操作关闭 JavaScript 也能完成（沿用服务端表单）。旧书签可定位到迁移后的 QQ 账号或全局页。
- **可组合插件应用**：`flowerie.app.json` 应用清单 + `services.json` 服务契约 + 部署事务引擎（安装/升级/
  回退的事务性与中断幂等已由 FaultyTxn 证明）+ CLI 开发工具 `tools/app_cli.py`（check / test / pack）。
  应用升级有差异表（组件替换 / 新增权限 / 受影响范围），授权按已批准范围取交集。
- **2.19.7 → 3.0.0 自动迁移**：详见 [UPGRADE.md](UPGRADE.md)。

## 3. 升级必读

从 2.19.7 升级的管理员请按 [UPGRADE.md](UPGRADE.md) 执行：备份 → （可选）预演 → 升级 → 核对。
关键行为变化：

- 迁移后日常编辑只写配置库；旧「待同步队列」与按 `.env` 修改时间回写的路径退出运行；
- 卸载默认**保留可恢复数据**，「删除数据」需显式选择——依赖旧卸载行为的管理脚本要更新；
- 同 ID 的新来源需重新批准，数据恢复须明确选择原部署；
- `FLOWERIE_MIGRATE_3X=manual` 可把迁移延后到 Web UI 手动执行。

## 4. 已知限制（如实列出，与 acceptance.md 同步）

发布条件六项中，第 5 项（2.19.7 样本升级迁移）**可在本机完整验收**（`[FIXTURE]`）；其余真机部分
**BLOCKED BY EXTERNAL DEPENDENCY**。已知缺口（不删）：

1. **真机网关验收 BLOCKED**：微信 / Instagram / 飞书测试网关与账号、真机协议端（QQ：NapCat + 一个非
   NapCat 实现）未提供；代码侧 OB11/OB12 双协议通路与 fixture 级参考网关已交付，接好即可用。
2. **FileVault 非加密**：凭据库在桌面优先系统钥匙串；回落实现是 0600 JSON 文件（`data/vault.json`），
   信任模型与 `.env` 等价（文件权限保护），非加密——平台限制（stdlib 无 AES、不允许新增依赖）。
3. **http_poll 未实现**：取事件动作轮询按实现能力开放（真机阶段），当前登记 UNKNOWN。
4. **reverse_ws 多连接服务端未装配**：`MultiAccountWSServer` 服务端本体已交付（`[FIXTURE]` 11 passed），
   但 main.py 组合根只装配 forward_ws / http_webhook；反向多账号服务端接线是收尾任务（默认 QQ 账号
   走反向 WS 时仍用存量 `ws_server` 单连接路径，行为与 2.x 一致）。
5. **插件应用体系剩余件**：锁文件 `flowerie.lock.json` 落盘与跨机导出复现、`services.call(alias, ...)`
   别名解析调用链（接 PluginBus）、应用管理 WebUI 页、五语言 SDK 在应用上下文的复验、三平台产物实测、
   花璃群刊首发应用编排（fixture 已具备）均属阶段五收尾。
6. **XOAuth `_invalid` 只增不减**：重绑后无公开清除接口，需新实例才恢复 `is_authorized`（建议补
   `clear_invalid`）。
7. **`List[str]` 内容键迁移缺口**：`from_2x._display` 对 list 默认 60 字符截断，
   `POKE_REPLIES` / `ADMIN_RESPONSE_RULES` 等内容键无法注册（会被截断成非法 JSON）；schema 增列
   `list_str` 类型后补。
8. **WebUI 旧入口**：`/panel/nicknames` 已有 GET 路由不能覆盖；`/panel?tab=nicknames` 查询式书签需改
   `_handle_panel` 内部逻辑（待裁决）。
9. **platform_nav 台账**：`ACCOUNT_PAGES` 未登记 overview / connections / diagnostics / config 页名
   （platform_pages 已用 `account_page_url` 绕开校验）。

## 5. 外部依赖待提供项（等待管理员）

| 依赖 | 用途 | 状态 |
| --- | --- | --- |
| 微信测试网关与账号（Akasha-WeChat / WeFlow OB11、ComWeChat OB12、onebots 微信适配器任一） | 微信侧真机闭环 | 未提供 |
| Instagram 测试账号（onebots Instagram Messaging 适配器） | IG 私信真机闭环 | 未提供 |
| 飞书测试网关与账号（onebots 飞书适配器） | 飞书群聊真机闭环 + 纵向原型 | 未提供 |
| X 开发者应用与 OAuth 测试账号 | X 全链路 | 未提供 |
| 真机协议端与测试群（QQ：NapCat + 一个非 NapCat 实现） | 发布条件 1/2/3 真机部分 | 未提供 |

依赖到位后按 acceptance.md「兼容台账」逐项登记（网关版本 / 账号类型 / 传输模式 / 入站文本 / 回执）。

## 6. 验收状态索引

| 发布条件 | 当前状态 | 证据等级 |
| --- | --- | --- |
| 1. QQ 回归 + 微信/IG/飞书真机闭环 | QQ 代码基线未动；真机 BLOCKED | `[CODE]` / BLOCKED |
| 2. 通用 OneBot 正反向 WS / Webhook+HTTP | forward_ws 与 http_webhook `[FIXTURE]`；reverse_ws 多连接服务端已交付未装配；http_poll UNKNOWN | `[FIXTURE]` |
| 3. 多账号不串用 / 掉线隔离 | 单测 + fixture 双账号回环；真机 BLOCKED | `[FIXTURE]` |
| 4. X OAuth 绑定 / 提及 / 人工发布 / 异常恢复 | 代码 + MockTransport 全分支；真账号 BLOCKED | `[FIXTURE]` |
| 5. 2.19.7 样本升级迁移 | **可在本机完整验收**（构造样本 + 逐项比对 + 幂等） | `[FIXTURE]` |
| 6. v1 插件兼容 + 五语言 SDK + 三平台产物 | 兼容性单测保底；插件应用剩余件属阶段五 | `[CODE]` |

纵向原型（QQ + 飞书双账号同时在线、各回原账号、面板改账号设置只影响该账号）已交付 `[FIXTURE]`
（`tests/test_vertical_prototype.py`）；真机闭环 BLOCKED。

## 7. 文档索引

- [UPGRADE.md](UPGRADE.md)：2.19.7 → 3.0.0 管理员升级指南（备份 / 预演 / 核对 / 回退）
- [CONFIG_REFERENCE.md](CONFIG_REFERENCE.md)：配置库键索引（程序化生成，默认值与 `src/config.py` 逐字一致）
- [design.md](design.md)：3.0 阶段一设计基线（契约源）
- [acceptance.md](acceptance.md)：验收登记（证据等级 / 外部依赖 / 已知缺口）
