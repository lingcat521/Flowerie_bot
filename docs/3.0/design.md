# Flowerie 3.0.0 设计基线

> 需求来源：`/storage/emulated/0/3.0.0.txt`（管理员提案，基线核实）。代码基线：`11a8932`（v2.19.7）。
> 本文件是 3.0 阶段一（账号与配置底座）的**唯一契约源**：子代理任务、后续集成与验收登记都以这里的字段名、文件路径和表结构为准。阶段二~六的补充设计在各自阶段追加到本目录。

## 0. 总则（不可违反）

- 纵向原型先行（§7 开头）：现有 QQ + 一个非 NapCat 端同时在线，回复回原账号；面板改该账号设置只影响它。
- **绝不 FAKE PASS**：需要真机/外部账号的验收项一律标 `BLOCKED BY EXTERNAL DEPENDENCY`；证据等级 `[CODE]/[DOC]/[FIXTURE]/[INFERENCE]/[UNKNOWN]` 如实标注；`UNKNOWN` 不得写成 `SUPPORTED`。
- 禁改：`src/plugins/runtime.py`、`requirements*.txt`、`.github/workflows/*`。
- 行数上限：`web_ui.py ≤460`、`ai_client.py ≤430`、`config_service.py ≤700`、`message_router.py ≤650`、`web_ui_assets.py ≤120`。新模块单文件 ≤700 行，超限就拆。
- ruff 零告警（line-length 120，select E/F/W/I/B，target py314）；新功能必须有测试；测试不做真机/真网络。
- 新代码一律**增量式**：不动 2.x 的 QQ 单账号主链路（`message_router`/`main.py` 的既有路径保持可回归），3.0 能力以新模块 + 组合根装配引入。QQ 侧由迁移产生隐式「默认 QQ 账号」，老插件走 QQ 兼容视图。
- 新模块单文件 ≤700 行（迁移模块 `src/migration/from_2x.py` 特批 ≤900，逻辑密度高）；超限就拆。

## 1. 身份模型（软件 / 账号 / 实现 / 连接 / 会话）

软件（Platform）、账号（Account）、连接（Connection）、绑定（Binding）各自独立标识；外部 ID 一律**不透明字符串**（保留前导零、超长数字、非数字 ID）。

```python
# src/identity/models.py
@dataclass(frozen=True)
class PlatformRecord:
    platform_id: str        # "qq" | "wechat" | "instagram" | "feishu" | "x" | 自定义（小写字母数字_-，≤32）
    display_name: str       # "微信"
    icon: str = ""          # emoji 或图标名
    kind: str = "onebot"    # "onebot"（走 OneBot 协议族）| "x"（官方 API）| "custom"
    built_in: bool = False  # qq/wechat/instagram/feishu/x 为内置软件名，可被管理员禁用但不可删

@dataclass(frozen=True)
class AccountRecord:
    account_id: str         # 稳定本地 ID："acc_" + 8 位 hex（secrets），全库唯一，永不复用
    platform_id: str
    display_name: str       # "工作微信"
    account_type: str = ""  # 软件内账号类型：wechat="personal"|"official"|"enterprise"；ig="professional"；其余默认 ""
    status: str = "active"  # active | disabled | unclaimed（迁移中无法确定归属的数据归此账号）
    note: str = ""
    created_at: float
    updated_at: float

@dataclass(frozen=True)
class ConnectionRecord:
    connection_id: str      # "conn_" + 8 位 hex
    transport: str          # "forward_ws" | "reverse_ws" | "http_webhook" | "http_poll"
    protocol: str           # "onebot11" | "onebot12" | "milky" | "x_api"
    impl_hint: str = ""     # 管理员手填或探测出的实现名（napcat/onebots/comwechat...）
    label: str = ""         # "公司反向 WS"
    # 连接参数（URL、端口、路径、鉴权引用）一律走 config_store 的 connection 作用域，不在此列
    status: str = "offline" # offline | connecting | online | degraded | disabled
    created_at: float
    updated_at: float

@dataclass(frozen=True)
class AccountBinding:
    binding_id: str         # "bind_" + 8 位 hex
    account_id: str
    connection_id: str
    role: str = "both"      # "event"（只接事件）| "action"（只发动作）| "both"
    self_identity: dict = field(default_factory=dict)
    # 网关上报的账号身份：{"platform": "qq", "user_id": "12345"} 等；
    # 一个端点承载多账号时，按事件里的 self 显式映射到本地账号（OB12 self.platform/self.user_id；OB11 get_login_info）。
```

会话键（所有下游状态的定位键）：

```python
# src/identity/session.py
@dataclass(frozen=True)
class SessionKey:
    account_id: str
    conversation_type: str   # "group" | "private" | "channel" | "temp"
    external_id: str         # 不透明的外部会话 ID（群号/用户号/频道号）
    scope_extra: str = ""    # 可选 "tenant/channel/topic" 归一化串
    def composite(self) -> str:  # 唯一字典键：f"{account_id}|{conversation_type}|{external_id}|{scope_extra}"
```

外部 ID 校验：允许 `[A-Za-z0-9_.\-@:+]{1,128}`，其余字符拒绝并记日志（不抛异常打断主流程）。`as_int()` 兼容取值只服务 QQ 兼容视图（能转 int 才转）。

## 2. 配置库（取代大部分 .env）

表（SQLite，`data/config_store.db`，WAL）：

- `config_keys(key TEXT PK, scope_kind, value_type, default_value, inheritable BOOL, effective_mode, validation, source TEXT, description)`
  - `scope_kind`：`global | platform | account | conversation`（连接归入 account 作用域的子表，见下）
  - `effective_mode`：`immediate | reconnect | restart`（页面据此提示）
  - `source`：`builtin | env_managed`（`env_managed` = 由启动环境管理，面板只读，写拒绝）
  - `validation`：JSON，`{"type": "int|float|bool|str|enum|json|list_int", "min":, "max":, "enum": [...], "regex": "..."}`
- `config_values(scope_kind, scope_id, key, value TEXT, revision INTEGER, updated_at, updated_by)` PK(scope_kind, scope_id, key)
  - `scope_id`：global→`""`；platform→platform_id；account→account_id；conversation→SessionKey.composite()
- `config_audit(id INTEGER PK, scope_kind, scope_id, key, old_value, new_value, revision, actor, at)`（每次写追加）
- `connection_params(connection_id, key, value, revision)` —— 连接参数（url/token ref 等）独立表，**连接参数不参与继承**（「连接地址、凭据绑定等仅在自己的作用域设置」）
- `migration_state(version TEXT PK, applied_at, notes)` —— 迁移完成标记

取值优先级（仅 `inheritable=true` 的键）：`会话覆盖 > 账号覆盖 > 软件默认 > 全局默认 > 内置默认`。应用授权不参与继承（「应用授权按已批准范围取交集，不能靠配置继承扩大权限」）。并发编辑用 `revision` 检出冲突（写时带期望 revision，不匹配即 409）。

**键归属裁决（阶段一集成时定）**：
- `BOT_QQ`、`QQ_PROTOCOL`、`CLIENT_PROFILE`、`NAPCAT_*`、`MILKY_*` 不进配置库全局键——3.0 里它们是**账号/连接数据**，由迁移模块转成 account + connection 记录。
- `DEEPSEEK_API_KEY` 等一切含 secret 的配置键，配置库里**只存凭据引用 ref_id**（值类型 str，TOML 脱敏规则自动覆盖），secret 本体进凭据库；迁移阶段自动建立引用。
- `env_managed` 维持现有 5 键（`FLOWERIE_DATA_DIR`、`WS_HOST`、`WS_PORT`、`LOG_LEVEL`、`LOG_FORMAT`），不扩。

导出/导入：脱敏 TOML 导出（凭据只出引用与状态，绝不出 secret）；导入复用类型校验并给预览（dry_run）。

## 3. 凭据引用（ CredentialRef）

- 表 `credential_refs(ref_id PK, label, kind, backend, status, expires_at, created_at, rotated_at, metadata)`；`kind ∈ onebot_token | oauth_refresh | oauth_client | api_key | password`；`status ∈ configured | expired | missing | revoked`。
- Secret 本体不落配置库。`SecretBackend` 协议：`get(ref_id) -> str | None`、`put(ref_id, value)`、`delete(ref_id)`。两实现：
  - `KeyringSecretBackend`：`keyring` 可导入时使用（桌面环境；Termux/服务器一般不可用）。
  - `FileVaultBackend`：单独的 0600 JSON 文件（默认 `data/vault.json`，路径可由启动环境覆盖）。**信任模型与今日 `.env` 等价（文件权限保护），非加密**——在模块 docstring 与验收登记里如实写明这是平台限制（stdlib 无 AES、不允许新增依赖）。`cryptography`/`keyring` 缺失时自动回落到它。
- 界面/日志/插件上下文/导出一律只看引用与状态（"已配置/到期/更换"），永远取不到明文。`resolve(ref_id)` 仅服务端内部调用。

## 4. 通用 OneBot 接入

- 实现探测（`src/adapters/implementation_probe.py`，**只读**）：OB11 调 `get_version_info`/`get_login_info`；OB12 调 `get_version`/`get_status`/`get_supported_actions`。产出 `ImplementationReport(impl_name, impl_version, protocol, self_identity, supported_actions[], quirks[], evidence_level)`，超时/失败如实记录。事件 WS 与动作 WS 可分别探测。
- OB12 生产化（`src/adapters/onebot12_parser.py` 补齐 + 新 `src/adapters/onebot12_actions.py`）：ID 全部保持字符串；段解析与 OB11 侧能力对齐（text/mention/image/reply/file/record/video/xml/json/forward/face…）；动作序列化（内部动作 → OB12 `send_message`、`delete_message`、`get_message`…）+ 回执归一化 `{"ok","data","error"}` + 资源读取映射。OB12 未定义的能力标 `UNSUPPORTED`，不编造。
- 统一连接管理（`src/transport/universal_connections.py`）：每个账号的连接由 `UniversalConnection` 持有（复用 `transports.py` 的 `WebSocketTransport`/`HTTPTransport`，I/O 注入）；支持 `forward_ws`（Flowerie 连出）与 `http_webhook`（事件进 HTTP 端点 + 动作 POST 出去）；每连接独立重连/退避/心跳与收发队列；事件经回调按账号分发；动作按账号路由出站。
- **`reverse_ws` 多连接复用服务端**（`src/transport/ws_multi_account.py`，已交付）：`MultiAccountWSServer` 三级路由（query token 绑定 > 事件 self 身份绑定 > unbound 有界缓冲 32 条，补绑定后按序回放）；`send_action(account_id, ...)` 分账号路由，未绑定/离线/超时/断开一律结构化错误不抛；单连接异常隔离；`run()`/`shutdown()` 对齐 `ws_server` 语义。OB11 的 self 身份在事件缺 `self_id` 时后台发 `get_login_info` 探测绑定（同步等回执会自死锁——响应帧要靠同一读取循环，故改后台任务，语义等价，模块 docscript 注明）。OB11 平台名由可选 query `?platform=` 给出（默认 "qq"，OB11 规范无平台字段）。[FIXTURE] 11 passed（ReferenceGateway connect_reverse 双连接回环）；真机多实现端点 BLOCKED BY EXTERNAL DEPENDENCY。**组合根尚未装配该服务**（main.py 目前只对 forward_ws/http_webhook 账号装配；反向多账号服务端接线 = 阶段二收尾或阶段六联调任务，见「已知缺口」）。
- 换实现先以只读候选连接核对同一账号与会话映射，再切换唯一出站通道；无法证明 ID 对应时提示人工绑定（`unclaimed` 账号流）。

## 5. X API v2（`src/services/x_*.py`）

- `x_oauth.py`：OAuth 2.0 Authorization Code + PKCE（生成 code_verifier/challenge、授权 URL、换 token、**每账号串行刷新**）；`GET /2/users/me` 绑定；实际授予 scopes 入库；refresh token 交凭据库。
- `x_mentions.py`：`GET /2/users/:id/mentions`，`since_id` + 全分页拉取；事件按账号入库去重后再推进高水位（watermark 表）；首次绑定可选「从现在开始」。
- `x_posts.py`：`POST /2/tweets`（回复带 `reply.in_reply_to_tweet_id`）；草稿/人工发布/已发帖子状态机（`draft | pending_receipt | sent | failed`）；**写请求已发出未收到回执 → "结果待核对"，不自动重发**。
- `x_rate.py`：按账号+端点记录剩余额度/重置时间；429 按响应窗口暂停；授权失效提示重绑。连通性检查默认只读。
- 可选 DM（`dm.read`/`dm.write`）按实际授权开放，未授权一律 `UNSUPPORTED`。
- 全部 httpx；测试用 `httpx.MockTransport`，不触真 API。自动化回复需 X 书面批准——首发只做"收件、拟稿、人工发布"。

## 6. 账号作用域运行时（`src/core/account_scope.py`）

- `AccountScope`：一个账号 = 一份运行时状态（上下文/冷却/预算/记忆/人格绑定全部按 `SessionKey.composite()` 定位），共享进程级服务（AIClient、PersonaManager 等）。
- `AccountRouter`：`process_event(scope, event)` → 组装/决策/AI/回复，回复**沿原账号出站**。阶段一做库级 skeleton + 单测；`main.py` 组合根装配在阶段二接入。QQ 兼容视图（`legacy_compat.py`）把数字 QQ 语义映射到默认账号的作用域，老插件无感。

## 7. 文件布局与分工

| 模块 | 文件 | 阶段 |
| --- | --- | --- |
| 身份模型 | `src/identity/{__init__,models,session}.py` | 1 |
| 身份存储 | `src/repositories/account_repository.py` | 1 |
| 配置库 | `src/config_store/{__init__,schema,store,resolution,credentials}.py` | 1 |
| 迁移 | `src/migration/{__init__,from_2x}.py` | 1（预览+事务应用） |
| OB12 生产化 | `src/adapters/onebot12_parser.py`（改）、`src/adapters/onebot12_actions.py`（新） | 1→2 |
| 实现探测 | `src/adapters/implementation_probe.py` | 1 |
| 统一连接 | `src/transport/universal_connections.py` | 1→2 |
| X API v2 | `src/services/x_{oauth,mentions,posts,rate}.py` | 3 |
| 账号作用域 | `src/core/account_scope.py`、`src/core/legacy_compat.py` | 1→2 |
| WebUI 重排 | `src/services/webui_render/platform_nav.py` 等 | 4 |
| 插件应用 | `src/plugins/apps/`、`tools/flowerie-app` | 5 |

## 8. 验收映射与 BLOCKED 登记

六项发布条件 → 当前状态（ fase 一完成时）：

1. QQ 回归 + 微信/IG/飞书真机闭环 —— **BLOCKED BY EXTERNAL DEPENDENCY**（管理员未提供网关与账号）；代码侧交付 OB11/OB12 双协议真收发通路与 fixture 级参考网关。
2. 通用 OneBot 正反向 WS / Webhook+HTTP —— forward_ws 与 http_webhook 代码 + fixture 验收；reverse_ws 多连接复用阶段二交付；真机标 BLOCKED。
3. 多账号不串用 / 掉线隔离 —— 单测 + fixture 双账号回环验收（[FIXTURE]）；真机标 BLOCKED。
4. X OAuth 绑定/提及/人工发布/异常恢复 —— 代码 + MockTransport 测试桩全分支覆盖；真账号标 BLOCKED。
5. 2.19.7 样本升级迁移 —— **可在本机完整验收**（含手工 .env、DB 待同步、插件 KV 的构造样本 + 逐项比对 + 重复迁移幂等）。
6. v1 插件兼容 + 五语言 SDK 跨语言调用 + 三平台产物 —— 兼容性单测本阶段保底（QQ 路径不动）；插件应用（§6）属阶段五。

> 外部依赖清单（等待管理员）：微信/Instagram/飞书测试网关与账号；X 开发者应用与 OAuth 测试账号；真机协议端与测试群。

## 9. 阶段二组合根装配（main.py 多账号分流）

纵向原型接线规范（「现有 QQ + 一个非 NapCat 端同时在线」的最小可运行路径）：

1. **启动早开三库**（`owned` 栈）：`AccountRepository` / `ConfigStore`（`register_keys(BUILTIN_KEYS)` 幂等）/ `CredentialService`。`ConfigStore` 打开 `data/config_store.db`；三库独立连接（WAL 多连接安全）。
2. **迁移闸门**：检测到 2.x 布局（旧 `settings.db` 存在且 `migration_state` 无 3.0.0 记录）→ `build_migration_plan` 预览写日志 + `apply_migration`（事务、幂等）。原型阶段以编程方式调用（集成测试直接调模块）；正式 UI 确认入口归阶段四。
3. **按账号装配**：`list active accounts` → 取每账号的事件/动作绑定与连接 →
   - `forward_ws` / `http_webhook` 连接 → `UniversalConnection`（`secret_resolver = CredentialService.resolve`）注册进 `UniversalConnectionManager`；
   - 每账号解析器按 `connection.protocol` 取（`make_parser` 扩展：onebot11 / onebot12 / milky，OB11/OB12 走字符串 ID 解析器）；
   - 每账号状态 = `AccountScope`（`SessionKey` 复合键）。
4. **事件分流**（`process_event` 前注入 `event.account_id`）：
   - **QQ 兼容路径**：平台=qq 且为本机「默认 QQ 账号」（迁移产生）→ 走既有单账号 `MessageRouter`（其 `sender` 绑定该账号出站）。v1 插件零改动。
   - **新多账号路径**：其余账号 → `AccountRouter.process_event(scope, event, ai_call=..., config=...)`，回复经 `scope` 的 `ScopeSender`（内部 = `UniversalConnectionManager.dispatch_action`）**沿原账号出站**。
5. **反向 WS 存量路径保留**：默认 QQ 账号若是 reverse_ws（NapCat 单连接既有行为），继续用 `WebSocketServer`；`MultiAccountWSServer` 的组合根装配（非默认账号走多连接服务端）是收尾任务，真机联调前不急于接线（登记：「服务端已交付 [FIXTURE]，装配未接」）。
6. **隔离不变式**：单账号连接掉线/插件异常不得拖停其他（`UniversalConnectionManager` 已验证）；AI 网关与 Provider 熔断保持进程级共享，预算按账号隔离（`ScopedPolicyState`）。
7. **原型验收脚本**（`tests/test_vertical_prototype.py`，[FIXTURE]）：参考网关 A 扮 QQ 默认账号（OB11 reverse 存量路径），参考网关 B 扮飞书账号（OB12 forward_ws 新路径）→ 两端各发同一文本 → 各自原账号收到回复 → 改飞书账号配置库值重启装配 → 只有飞书账号用新值 → QQ 侧插件行为不变。

> **实现状态（commit 031555f，main.py 已落地 §9 第 1/2/3/5 条 + 第 4 条的分流判定）**：
> - 三库开在 `<SETTINGS_DB_PATH 同目录>/config_store.db`（非硬编码 `data/`），随 `owned` 栈关闭；`ConfigStore` 构造时 `auto_register=True` 自动注册内置键，组合根无需另行 `register_keys`。
> - 迁移闸门由环境变量 `FLOWERIE_MIGRATE_3X` 控制：默认 `auto`（幂等：`already_migrated`/无 2.x 数据 → 跳过；失败只记日志，不阻断 2.x 主链路启动），`manual` 时延后到 Web UI 手动执行（阶段四提供入口）。
> - 事件分流的「默认 QQ 账号判定」以**装配产物的绑定 self_identity**为准（`_qq_taken_over_by_3x`：平台=qq 且 self user_id == BOT_QQ 且 `STATUS_ASSEMBLED`），而非按 platform=qq 一刀切——迁移产生的默认 QQ 账号若仍是 reverse_ws（第 5 条），装配侧返回 `skipped_reverse_ws`，判定自然不成立，存量 `ws_server` 照旧启动。接管为真时存量入口替换为 `_IdleIngress` 占位（不监听、不发送，`run()`/`shutdown()` 对齐 `WebSocketServer` 语义，`send_action` 返回结构化错误），避免同账号双入口重复回复。
> - `_scoped_ai_call`（AICall 契约实现）直连 `AIClient.chat_once`（单次尝试）：预算/冷却由 `ScopedBudget` 在 router 内按会话扣减（一次预算 = 一次真实 API 尝试，与 `guarded_chat` 口径一致）；`is_mentioned=True` 固定传入（AICall 三参数契约不含该位，router 的召唤判定已保证只在应回时调用；提示位透传为延迟项）。
> - 启动顺序：`assembler.start_all()` 在 `message_router.start()` 之后执行；停止顺序为 workers 栈后进先出 → 账号连接先断、路由后停，避免新事件涌入已停的路由。只有 `STATUS_ASSEMBLED` 的账号才 `start_all`（隔离不变式）。
> - [TXT] 冒烟证据：离线临时目录双次启动——首次 `status=ok items=18 skipped=40`（单账号/连接/绑定落库），二次 `already_migrated`；reverse_ws 账号正确让位存量 `ws_server`；退出 exit 0。

**account_scope 裁决（wave 2 复核）**：
- 非召唤接话概率簇：原型阶段新路径不做自发接话（`not_summoned` 回执）；如需，阶段二把 `ContextManager` 概率簇重构为可组合，不在 account_scope 复刻。
- 用户 AI 限速键 `(composite, user_id)`：**维持按会话**。跨会话/跨账号的防刷由账号级预算总额（ScopedBudget 账户层）承担，语义自洽。
- 群白名单、群昵称（name_mention）、额度用尽提示、ReplyPlan 多条分段、channel 场景映射：**阶段二组合根装配时接入**（白名单/昵称走 config_store 账号/会话级覆盖 + legacy_compat 适配；提示与分段经 router 出站）。
