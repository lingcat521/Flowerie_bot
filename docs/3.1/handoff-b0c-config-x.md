# B0-C 侦察交接：配置库/凭据服务 + X 栈

- 分支：`feat/3.1.0`，核对 HEAD：`c4f73723125bd25589425ffff08c7031addc8eb6`（与预期一致）
- 核对时间：2026-12-05 23:57–00:20（Asia/Shanghai）；本仓库为多 wave 共享工作树，工作树另有未跟踪的 `flowerie-architecture*.svg/html`（非本卡产物，未动）。`src/plugins/runtime.py`、`requirements*.txt`、`.github/workflows/*` 未触碰。
- 证据等级：`[CODE]` 读到真实代码 / `[DOC]` 仅文档 / `[INFERENCE]` 推断 / `[UNKNOWN]` 未知。本文未做任何业务代码改动。

---

## A. 配置库与凭据（B4 依赖）

### A1. 键注册表 `src/config_store/schema.py`（630 行）

**结构 [CODE]**

- `ConfigKey` 不可变 dataclass（schema.py:33-45），字段即「键登记」全部维度：
  `key` / `scope_kind`（global|platform|account|conversation，常量见 schema.py:18-21）/ `value_type`（int|float|bool|str|enum|json|list_int，schema.py:30）/ `default_value` / `inheritable` / `effective_mode`（immediate|reconnect|restart，schema.py:26-28）/ `validation`（dict：type/min/max/enum/regex，min/max 对 list_int 约束的是列表长度，schema.py:8-9）/ `source`（builtin|env_managed）/ `description`。
- `BUILTIN_KEYS`（schema.py:77-460）：**全为 `scope_kind=SCOPE_GLOBAL`** 的全局类键，由 `_key(...)` 工厂构造（schema.py:48-72，自动把 `value_type` 补进 `validation.type`）。规模：`_key(...)` 调用约 150+ 条，按业务域分注释块（模型/AI、网页搜索、行为、预算、Web UI、Blossom 记忆、群熔断、摘要/画像、群管理、私聊、QQ空间、主动发言、存档审计、表情包、梗知识、MCP、文件解析、数据治理）。
- `ENV_MANAGED_KEYS`（schema.py:463-477）：5 条 env_managed 键（FLOWERIE_DATA_DIR/WS_HOST/WS_PORT/LOG_LEVEL/LOG_FORMAT），面板只读、写拒绝。
- 汇总：`ALL_REGISTERED_KEYS = BUILTIN_KEYS + ENV_MANAGED_KEYS`（schema.py:479），`BUILTIN_KEY_MAP`（schema.py:481）。运行时也可经 `ConfigStore.register_keys()` 追加（见 A2）。
- 校验执行：`normalize_value(key, value)`（schema.py:484-593）按 validation 做类型化规范化，非法抛 ValueError；`validate_value`（schema.py:603-609）返回 (ok, error)。

**扩展方式（B4 新键登记结论）[CODE]**

1. 全局类业务键（如 `x_poll_enabled`、`feishu_knowledge_enabled`、`wechat_assistant_enabled` 这类总开关）：**在 `BUILTIN_KEYS` 元组里加一行 `_key(...)`**，模式为
   `_key("KEY_NAME", "bool", False, description="中文说明")`；
   带取值范围的加 `validation={"min":..,"max":..}`；需要重启生效的加 `effective_mode=MODE_RESTART`；枚举用 `"enum"` + `validation={"enum":[...]}`；整数列表用 `"list_int"`。键名全大写下划线（既有风格）。
2. **非全局作用域键**（账号级、不继承类，如 `ig_inbox_retention_days` 若按账号隔离）：`_key` 工厂强制 global，**不能用它**——照 `x_binding.py` 的运行时登记模式：构造时 `config.register_keys((ConfigKey(key=..., scope_kind=SCOPE_ACCOUNT, value_type="int", default_value=..., inheritable=False, description=...),))`，示例见 x_binding.py:87-99（`x.granted_scopes`）与 x_binding.py:163-170（`x.client_id_ref` / `x.client_secret_ref`）。`register_keys` 幂等（UPSERT 元数据，不触碰已写入取值，store.py:171-196）。
3. 未登记键直接 `set()` 会抛 `KeyError("未知配置键")`（store.py:229-233）——新业务键必须先登记再写。

**B4 新键登记模板（照抄既有真实键）[CODE]**

最简单的真实键（schema.py:79）：
```python
_key("AI_ENABLED", "bool", True, description="AI 回复总开关（关=不请求 Provider，普通功能不受影响）"),
```
带校验/重启模式的真实键（schema.py:140-141）：
```python
_key("WEB_UI_PORT", "int", 8080, effective_mode=MODE_RESTART, validation={"min": 1, "max": 65535},
     description="Web UI 端口（需重启）"),
```
B4 建议写法（以 `x_poll_enabled` 为例，推断命名风格）：
```python
_key("X_POLL_ENABLED", "bool", False, description="X 提及轮询总开关（关=不启动后台轮询任务）"),
_key("IG_INBOX_RETENTION_DAYS", "int", 7, validation={"min": 0, "max": 36500},
     description="Instagram 收件箱保留天数（0=永久）"),  # 若为账号级则改用 ConfigKey + register_keys 模式
```

### A2. `src/config_store/store.py`（669 行）——ConfigStore

**表结构 [CODE]**（store.py:119-168，`_init_schema` 全部 `CREATE TABLE IF NOT EXISTS`）：
`config_keys` / `config_values`（PK = scope_kind+scope_id+key，含 revision/updated_at/updated_by，索引 idx_config_values_key）/ `config_audit`（每次写追加）/ `connection_params`（PK = connection_id+key，不参与继承）/ `migration_state`（version PK）。WAL + busy_timeout=5000（store.py:111-117），`check_same_thread=False + RLock`。

**5 级继承实际生效顺序 [CODE]（resolution.py，131 行）**

- 链定义 resolution.py:23：`_LADDER = (conversation, account, platform, global)`，末级兜底 `builtin`（内置默认）。
- `resolve(store, scope_kind, scope_id, key, platform_id=None)`（resolution.py:55-74）：仅 `inheritable=true` 的键逐级回退；非继承键只在自身作用域查找，未写入返回内置默认。conversation 的 scope_id 约定为 `SessionKey.composite()`（`"{account_id}|{type}|{external_id}|{extra}"`），从中切出 account_id 做账号级回退（resolution.py:38-44）；**platform_id 由调用方提供，未提供时跳过软件级，不猜测**（resolution.py:11-12）。
- `effective_report()`（resolution.py:77-128）给 UI 展示「生效值 / pending 被覆盖级」。

**revision 冲突 409 语义 [CODE]**

- `ConfigConflictError`（store.py:42-43）：写时携带的 `expect_revision` 与当前 revision 不匹配（对应 HTTP 409）。
- `set()`（store.py:294-333）：`expect_revision != current` 抛 ConfigConflictError；env_managed 键写拒绝抛 `EnvManagedError`（store.py:46-47）；未知键 KeyError；取值非法 ValueError。写值 = config_values UPSERT + config_audit 追加，`with self._lock, self._conn` 单事务提交，revision = current+1。
- `delete()`（store.py:335-362）同语义（删除回落到更粗作用域/默认值，同样追加审计）。
- `get_revision()` 未写入返回 0（store.py:245-256、278-281）。

**账号级覆盖 API [CODE]**

- `set("account", account_id, key, value, *, expect_revision=None, actor="system") -> int` / `get("account", account_id, key)` / `list_scope_values("account", account_id)`。作用域合法性由 `_norm_scope` 校验（store.py:236-243：global 的 scope_id 必须为空串）。
- 生效值读取走 `resolution.resolve(store, "account", account_id, key, platform_id=...)`；`_require_key` 先查 `BUILTIN_KEY_MAP` 再查表（store.py:229-233），即**BUILTIN_KEYS 里的键无需先落 config_keys 表即可写**。

**`batch_set` / `import_toml` 签名 [CODE]**

- `batch_set(self, items: Sequence[dict], dry_run: bool = False, default_actor: str = "system") -> list[dict]`（store.py:365-441）。items 每条字段：`scope_kind / scope_id / key / value`，可选 `expect_revision / actor`。语义：先逐条校验生成预览（条目字段 `{"scope_kind","scope_id","key","old","new","revision","ok","error","skipped","actor"}`），**dry_run 或任一 not ok → 全部不落盘（all-or-nothing）**；预览 revision 用内存 overlay 避免同批同键重复计数（store.py:374、417）。
- `import_toml(self, text: str, dry_run: bool = False, default_actor: str = "system") -> list[dict]`（store.py:582-655）：tomllib 解析，顶层只接受 `global / platform.<id> / account.<id> / conversation.<id> / connection_params.<id>`；值为 `"<redacted>"` 的条目**跳过不回填**（store.py:597-598）；connection_params 条目从 batch_set 输入里分拣出来单独走 `set_connection_param`（store.py:632-655，注释说明混入会让 batch_set 全量静默不落盘——w8-stage6 缺陷 B，有 xfail 守护）。
- 导出脱敏语义：`export_toml(redact=True)`（store.py:531-580）把键名含 `KEY/SECRET/TOKEN/PASSWORD`（子串匹配，宽泛）的值替换为 `"<redacted>"`；TOML 序列化为手写仅标准库实现（store.py:63-93）。

**账号级按账号隔离的连接参数 [CODE]**：`set_connection_param / get_connection_param / delete_connection_param / list_connection_params`（store.py:467-513），独立表、有 expect_revision 冲突检查，值必须是字符串。

### A3. `src/config_store/credentials.py`（399 行）——CredentialService

**API [CODE]**

- 表 `credential_refs`（credentials.py:43-56）：`ref_id PK / label / kind / backend / status / expires_at / created_at / rotated_at / metadata(JSON)`，索引按 status。**自开独立 sqlite 连接**，与 store.py 共用同一个 `config_store.db`（WAL 下不互斥，credentials.py:8-9、194-198）。
- 状态机（credentials.py:17-18）：`missing`（register 未给值）→ `configured`（有值）→ `expired`（check_expiry 标记）/ `revoked`（revoke）。
- 写入：`register(label, kind, value=None, *, expires_at=None, metadata=None) -> ref_id`（"cref_"+8 位 hex，credentials.py:244-284）；`rotate(ref_id, new_value)`（明文覆盖、status→configured、清 expires_at，credentials.py:286-302）；`revoke(ref_id)`（删 backend 明文、status→revoked，credentials.py:304-312）；`delete(ref_id)`（记录+明文一起删，幂等，credentials.py:314-320）。
- 读取：`resolve(ref_id) -> str|None`（**仅服务端内部调用**；只对 status="configured" 返回明文，missing/revoked/expired 一律 None，credentials.py:323-339）；`status(ref_id)` / `list()` / `check_expiry()`（把过期且 configured 的标为 expired，credentials.py:354-372）——**所有面向界面/导出的返回值只有元数据，永不包含 secret**（`_row_to_dict`，credentials.py:382-398）。
- kind 词表（credentials.py:32-38）：`onebot_token / oauth_refresh / oauth_client / api_key / password`。

**令牌按账号隔离的实际做法 [CODE]**

- `credential_refs` 表本身**没有 account_id 列**——账号隔离不是表级隔离，而是由调用层约定 ref 命名 + 引用落点实现：
  - X 栈约定 ref 形如 `x:{account_id}:access_token` / `x:{account_id}:refresh_token`（`x_oauth.py:316-320` 的 `_access_ref/_refresh_ref`），应用级 `x_client_id` / `x_client_secret`（x_oauth.py:44-46）。
  - `VaultCredentialStore`（x_binding.py:141-258）把上述 ref 翻译成 `cref_*`：token ref_id 落 **connection_params**（`x_access_token_ref` / `x_refresh_token_ref`，x_binding.py:69-70、237），client ref_id 落 **config 全局键**（`x.client_id_ref` / `x.client_secret_ref`，x_binding.py:72-73、220-224）。
  - 首次绑定时身份记录尚未落库，先 `claim_connection(account_id, connection_id)` 预登记映射（x_binding.py:172-174、317-318）。
- 导出脱敏语义：配置库导出时含 KEY/SECRET/TOKEN/PASSWORD 子串的键值脱敏（store.py 宽泛标记）；migration 侧用**后缀**判定（`_KEY/_TOKEN/_SECRET/_PASSWORD` 结尾且非 bool 键，from_2x.py:74-84），避免 `DEEPSEEK_MAX_TOKENS` 这类「词中含 TOKEN」被误判（两处口径不同，是有意的设计差，[CODE]）。
- Secret 后端：`SecretBackend` 协议（get/put/delete，credentials.py:63-81）；`KeyringSecretBackend`（keyring 可导入时，桌面）否则回落 `FileVaultBackend`（明文 JSON 单文件、posix 0600、原子 tmp+replace，credentials.py:117-188）。**FileVault 非加密存储**，信任模型与 .env 等价（stdlib 无 AES 且项目不允许新增依赖，credentials.py:11-15）。

### A4. `src/migration/from_2x.py`（752 行）——2.x → 3.0 迁移

- 入口：`build_migration_plan(repo_root, *, account_repo=None, config_store=None) -> MigrationPlan`（from_2x.py:312-445，**纯预览、对 2.x 数据全程只读**：旧 settings.db 以 `mode=ro` 打开，from_2x.py:246）+ `apply_migration(plan, *, account_repo, config_store, credential_service, dry_run=False) -> ApplyResult`（from_2x.py:569-752）。
- 迁移标记：`MIGRATION_VERSION = "3.0.0"`（from_2x.py:46），记入 config_store 的 `migration_state` 表；apply 先查 `applied_migrations()`，已有记录 → `already_migrated`（幂等，from_2x.py:585-596）。**R3 要接 3.1：新增版本号标记（如 `"3.1.0"`）走同一 `record_migration(version, notes)` 入口（store.py:521-528，UPSERT 语义），不要复用 "3.0.0" 字符串**。
- 已迁移范围：.env 全部非注释键 + settings.db 的 `app_config` / `app_config_env_pending` / `personas` / `group_persona` / `plugin_kv`（from_2x.py:241-274）；值优先级 app_config > pending_db > manual_env > default（from_2x.py:346-360）。键归属裁决（from_2x.py:64-84）：BOT_QQ→账号；NAPCAT_*/MILKY_*/WS_TOKEN 等→连接参数；secret 后缀键→凭据引用（config 全局值存 `__REF__:<key>` 占位，注册后替换为真实 ref_id，from_2x.py:627-634）；其余登记键→global set_config；未登记键 keep_unknown。归属描述符（binding_descriptor）**只登记归属不做物理 rekey**（from_2x.py:163-173）。
- 启动闸门（main.py:186-210）：`FLOWERIE_MIGRATE_3X=auto`（默认）启动时自动跑，幂等、失败只记日志不阻断 2.x 主链路；`=manual` 延后到 Web UI。
- 落盘为两阶段（三库独立连接无法跨库单事务）：阶段一 `batch_set(dry_run=True)` 全量校验，任一不过零落盘；阶段二按依赖序提交（凭据→身份→config 批量写→connection_params→migration_state），失败按 `_Rollback` 记账显式回滚（from_2x.py:536-566、653-751）。**B1/R3 若要加 3.1 侧数据迁移，可复用这套「dry_run 预演 + 显式回滚」范式。**

### A5. 业务表现状与建表/升级机制（B1 依赖）

**现有 SQLite 库与表（全部 `CREATE TABLE IF NOT EXISTS`，构造函数内 `_init_schema()` 建表）[CODE]**

| 库 / 模块 | 表 | DDL 位置 |
| --- | --- | --- |
| `config_store.db` ← `ConfigStore` | config_keys / config_values / config_audit / connection_params / migration_state | store.py:122-167 |
| `config_store.db` ← `CredentialService` | credential_refs | credentials.py:44-56 |
| 同库 ← `AccountRepository` | platforms / accounts / connections / bindings | account_repository.py:130-167 |
| `settings.db` ← `SettingsRepository` | prompt_config / app_config / app_config_env_pending / webui_prefs / personas / group_persona / persona_global / plugins / admin_bootstrap / plugin_kv | settings_repository.py:43-99 |
| memory.db ← `SQLiteMemoryRepository` | memory / memory_kv | sqlite_repository.py:60-79 |
| knowledge.db ← `MemeKnowledgeRepository` | （梗知识两表） | meme_knowledge_repository.py:47、63 |
| ← `BlossomMemoryRepository` | （Blossom 记忆表） | blossom_memory_repository.py:84 |
| ← `StickerRepository` | （表情包表） | sticker_repository.py:35 |
| ← `daily_digest` | digest | daily_digest.py:159 |
| ← `profile_manager` | profiles | profile_manager.py:110 |
| impl_registry.db ← `implementation_registry` | （实现登记表，独立库，绝不触碰既有库） | adapters/implementation_registry.py:35-106 |
| ← `context_backup` / 插件 deploy_state / lifecycle | （各自独立表） | core/context_backup.py:48-57、plugins/app_deploy_state.py:56-88、plugins/app_lifecycle.py:96-106 |

组合根装配（main.py:165-175）：`config_store.db` 与 `settings.db` 同目录；`AccountRepository(_store_db)` / `ConfigStore(_store_db)` / `CredentialService(_store_db)` **三库共用同一文件**（WAL 多连接安全），生命周期挂 `AsyncExitStack` 统一关闭。WebUI 取数侧 `webui_render/platform_services.py:38-90` 按同样规则推导路径并各开自己的连接。

**B1 应遵循的建表与升级事务机制结论 [CODE]**

1. **建表机制 = 构造函数 `_init_schema()` + `executescript("CREATE TABLE IF NOT EXISTS ...")` + commit**，即开即用、天然可重入（整个仓库所有仓库类统一风格，account_repository.py:127-168 是最贴近 B1 的模板：身份四表 + 索引 `idx_accounts_platform` / `idx_bindings_account`）。
2. **可重入升级的真实做法 = 没有版本化 schema 迁移框架**：全仓库没有 `PRAGMA user_version` / `ALTER TABLE` / schema 版本演进机制（grep 确认无命中）。仅有的「升级标记」机制是 config_store 的 `migration_state` 表（`applied_migrations()` / `record_migration(version, notes)`，store.py:516-528，UPSERT 幂等），from_2x.py 用它做迁移闸门。**B1 补会话/消息/业务状态表时：新表照 `CREATE TABLE IF NOT EXISTS` 模式写进自己仓库类的 `_init_schema()`；若需「老库升级到新结构」，需自建版本化升级逻辑（目前无先例可抄），最稳妥是只加新表不改既有表结构，升级幂等性靠 IF NOT EXISTS 承载。**
3. 线程安全与事务纪律（仓库层统一）：`check_same_thread=False + threading.RLock`；WAL + `busy_timeout=5000`（容错降级，只读介质不报错）；写操作 `with self._lock, self._conn:` 单事务；非法输入容错（坏行记日志跳过，不抛异常打断主流程，account_repository.py:80-92）。
4. 仓库层不做业务规则（状态机/迁移判定在上层），JSON 字段（如 bindings.self_identity）落入 TEXT 列、读取侧容错解析；查询避免依赖 SQLite JSON1 扩展（account_repository.py:332-350 用 Python 侧过滤）。

---

## B. X 栈（X1-X4 依赖）

### B6. `x_binding.py`（411 行）+ `x_oauth.py`（364 行）：绑定全流程

**`XBinding.bind_account` 全流程 [CODE]**（x_binding.py:299-355）

签名：`async def bind_account(self, *, code: str, redirect_uri: str, code_verifier: str, account_id: str | None = None, display_name: str = "") -> BindResult`。

1. `aid = account_id or new_account_id()`；`account_id` 给定 = **重绑**（沿用已有 X 连接与绑定，token ref 被 rotate 覆盖，account 状态恢复 active，x_binding.py:308-310）。
2. `find_x_binding(repo, aid)` 查既有绑定/连接（x_binding.py:112-126），决定 `connection_id` 复用还是新建；`vault.claim_connection(aid, connection_id)` 预登记（x_binding.py:317-318）。
3. `oauth.exchange_code(aid, code, redirect_uri, code_verifier)`（x_oauth.py:200-228）：POST `https://api.twitter.com/2/oauth2/token`，form 带 `grant_type=authorization_code` + code + redirect_uri + code_verifier；confidential client 走 Basic auth（有 client_id+client_secret 时，x_oauth.py:322-328），公开客户端退化 form client_id。成功把 access/refresh token 明文经 `creds.store` 落 vault、把**实际授予**的 scopes 落 scope_store（X 可能授予少于申请，以响应体 scope 字段为准，x_oauth.py:344-352），并**自动清除同账号失效标记**（`_clear_invalid`，x_oauth.py:345-347）。失败返回 `BindResult(ok=False, revoked=...)`，**不创建任何身份记录**。
4. `oauth.users_me(aid)`（x_oauth.py:261-281）：`GET /2/users/me` + Bearer；401 → revoked=True 且 `mark_invalid`。
5. 身份落库（x_binding.py:336-351）：`upsert_platform(PlatformRecord("x","X","𝕏","x",built_in=True))` → `upsert(AccountRecord(aid, "x", display_name or username, status="active"))` → `upsert_connection(ConnectionRecord(connection_id, transport="x_api", protocol="x_api", impl_hint="x-api-v2", label="X API v2 (...)", status="online"))` → `upsert_binding(AccountBinding(binding_id, aid, connection_id, role="both", self_identity={"platform":"x","user_id":<str X 用户 ID>}))`。返回 `BindResult(ok, account_id, connection_id, binding_id, user, scopes)`。

**PKCE / state / verifier / 回调语义 [CODE]**

- PKCE 材料（x_oauth.py:103-111）：`code_verifier` = `secrets.token_urlsafe(64)`（86 字符，RFC 7636 区间内）；`code_challenge` = S256 摘要 base64url 去填充。
- 授权 URL（x_oauth.py:166-196）：`authorization_url(redirect_uri, scopes, state, *, code_verifier=None, client_id_ref=None) -> AuthorizationStart(url, state, code_verifier)`；端点 `https://twitter.com/i/oauth2/authorize`，参数 response_type=code + client_id + redirect_uri + scope + state + code_challenge + code_challenge_method=S256。**每次调用内部生成一对 PKCE 材料，返回的 verifier/state 必须由调用方在会话/缓存中暂存，换 token 时原样传回——本模块不落库**（x_oauth.py:177-179 明确说明「授权流程的会话归属由集成阶段的会话层管理」）。
- 默认 scopes（x_oauth.py:49）：`offline.access / users.read / tweet.read / like.read / post.read`；DM 相关 scope 一律 UNSUPPORTED（x_oauth.py:19-20）。
- **一次性消费语义 [UNKNOWN/GAP]**：代码里**没有 state 存储、没有 state 一次性消费校验、没有 CSRF 重放防护**——state 只是一个透传参数。X1 落地时若要state 一次性消费，需在会话层自建（当前无先例）。
- 有效期/失效语义 [CODE]：失效标记是**进程内 set**（`_invalid: set[str]`，x_oauth.py:161-162），`is_authorized` / `mark_invalid` / `clear_invalid`（x_oauth.py:285-314）；**重启后失效标记丢失**（x_oauth.py:51-52 注释自认「进程级，重启后由凭据库/集成阶段重新判定」）。刷新串行：每账号一把 `asyncio.Lock`（x_oauth.py:237-239；XBinding.refresh_serial 再加一道编排锁，x_binding.py:359-374）。`XBinding.invalidate`（x_binding.py:378-410）：account.status→disabled（成因写进 note，最近 500 字符）、connection.status→degraded、`oauth.mark_invalid`，**不删 vault 令牌**（revoke 不可逆且重绑时 rotate 覆盖旧值）。

**MentionsStore / PostsStore 的内存实现接口与可替换点 [CODE]**

- `MentionsStore` Protocol（x_mentions.py:34-43）：`get_watermark(account_id) -> str|None` / `set_watermark(account_id, tweet_id)` / `is_seen(account_id, tweet_id) -> bool` / `mark_seen(account_id, tweet_ids)`。参考实现 `InMemoryMentionsStore`（x_mentions.py:46-63：两个 dict，**不持久化**）。协议注释明说「生产实现由集成阶段接 config_store 的 watermark / seen 表」。
- `PostsStore` Protocol（x_posts.py:48-59）：`save_draft(draft: dict)` / `get_draft(draft_id) -> dict|None` / `list_drafts(account_id) -> list[dict]` / `save_publish(record: dict)` / `get_publish(publish_id) -> dict|None`。参考实现 `InMemoryPostsStore`（x_posts.py:104-124，**不持久化**）。
- **可替换点明确**：`XMentions.__init__(client, store, *, credential_service=None, rate_limiter=None)`（x_mentions.py:78-89）与 `XPosts.__init__(client, store, *, credential_service=None, rate_limiter=None)`（x_posts.py:130-141）都是构造注入；X2 只需写一个满足 Protocol 的 SQLite 实现（duck-typing，无需继承）注入即可，**不必改 wave 1 原子模块**。协议方法允许 sync 或 async（`_coerce` 自动 await，x_oauth.py:124-128），便于接异步存储。
- 已登记的持久化缺口 [CODE]：`XPublishWorkflow` docstring 明确写「wave 1 的 PostsStore 协议尚无 publish 记录的列举方法——组合根落地持久化清单时需在存储层补 `list_publish`，此处为已知缺口登记」（x_poller.py:362-364）；`XPublishWorkflow._records` 是**本进程内存视图**（x_poller.py:377），重启后 `list_pending` 清空——X2 需把清单下沉到持久层。

### B7. `x_mentions.py` / `x_posts.py` / `x_workflow.py` / `x_rate.py`

**`XPublishWorkflow.prepare/publish/reconcile` 真实签名与状态机 [CODE]**（x_poller.py:352-447）

- `async def prepare(self, account: Any, text: str, *, in_reply_to: str | None = None) -> str` —— 拟稿，只入草稿库不打 API，返回 draft_id（x_poller.py:379-386）。
- `async def publish(self, account: Any, draft_id: str) -> PublishResult` —— 人工发布：前置检查（草稿存在、**跨账号发布拒绝**、授权有效当注入了 authorization_probe），委托 `XPosts.publish`，返回 `PublishResult(publish_id, status, tweet_id, error)`（x_poller.py:388-408）。
- `async def reconcile(self, account: Any, publish_id: str, *, fresh_tweet_id: str) -> ReconcileResult` —— 人工核对：委托 `XPosts.resolve_pending(publish_id, tweet_id=fresh_tweet_id)` → sent，**幂等**、不打 API、不重发；跨账号核对拒绝（x_poller.py:410-423）。
- `async def list_pending(self, account: Any) -> list[PublishSummary]` —— 待核对清单（只含 id/文本摘要/尝试时间；数据来自进程内存视图，见上缺口）。
- **发布状态枚举 [CODE]**：`sent` / `failed` / `pending_receipt`（x_posts.py:38-40）+ 草稿侧 `draft` / `published`（x_posts.py:42-43）。⚠️ 与任务卡措辞不同：**没有 `pending` / `unknown`**；「写请求已发出未收到回执」的正式名是 `pending_receipt`（绝不由 `pending` 混用），HTTP 成功但响应体缺 `data` 也是 `pending_receipt`（x_posts.py:252-260）。
- 状态机落点：`Draft` / `PublishRecord` dataclass（x_posts.py:62-100），`XPosts._post`（x_posts.py:221-264）按响应落 status；`resolve_pending`（x_posts.py:191-217）只允许从 pending_receipt 转 sent。
- 另有 `XWorkflow`（x_workflow.py:60-168）的 `poll_mentions` / `prepare_reply_draft` / `publish_draft`——是 XWorkflow **不是** XPublishWorkflow；任务卡说的 `XPublishWorkflow` 在 `x_poller.py`（不是 x_workflow.py），两者职责不同（收件编排 vs 发布闭环），X3 落地时注意区分。

**`x_rate.py` 限流暂停语义 [CODE]**（117 行）

- `XRateLimiter` 按「账号 + 端点」记录 `RateEntry(remaining, reset_at, paused_until)`（x_rate.py:34-48）。
- `update(account_id, endpoint, headers)`：从响应头 `x-rate-limit-remaining` / `x-rate-limit-reset` 解析；**额度耗尽（remaining==0）且 reset 未到 → 等同暂停到 reset**（x_rate.py:61-74）。
- `is_paused`：暂停窗口未过 或 remaining==0 且 reset 未到（x_rate.py:76-86）。
- `pause_on_429(account_id, endpoint, headers) -> float`：按响应头 reset 暂停；**缺头回退 60s**（DEFAULT_429_BACKOFF，x_rate.py:96-102）；`pause()` 把 until 钳到「现在+1s」防立即失效（x_rate.py:88-94）。
- `snapshot()`：UI 面板用量视图（x_rate.py:104-107）。
- **重启后是否持久 [CODE/缺口]**：`XRateLimiter` docstring 自认「**纯内存、无外部依赖**」（x_rate.py:10），`_entries` 是进程内 dict（x_rate.py:56）——**429 暂停状态重启后丢失**。X4 若要求暂停跨重启保留，需新增持久层（当前无任何持久化钩子或注入点；`snapshot()` 是只读视图，可作为持久化快照的读取点）。

### B8. `x_poller.py`（455 行）：`XMentionsPollLoop.run_once`

**分页/游标/安全水位推进语义 [CODE]**

- 水位契约的真实实现集中在 `XWorkflow.poll_mentions`（x_workflow.py:85-135）：`since_id = mentions.get_watermark(aid)` → `fetch_mentions(aid, user_id, since_id=since_id, max_pages=...)` → `ingest(aid, tweets)` 去重落库 → **之后**才 `set_watermark`；水位取本批最新 id（`tweets[0]`，X 返回最新在前）并经 `_newer_id` 与现水位比较取大，**绝不回退**（x_workflow.py:127-131；`_newer_id` 纯数字按数值比较否则按字符串，x_workflow.py:53-57）。
- 「消息提交后才推进水位」在代码里的体现 [CODE]：`XMentions.ingest` 自身**不推进水位**（x_mentions.py:125-141 注释「去重先于高水位推进…保证处理失败时事件不丢」）；拉取/处理失败（401/429/其他 HTTP 错误）时 `poll_mentions` 返回空列表、**水位不推进**（x_workflow.py:110-124）。`XMentionsPollLoop` 绝不碰水位本身（x_poller.py:7 docstring 明示）。
- 分页 [CODE]：`fetch_mentions`（x_mentions.py:91-123）由 `meta.next_token` 驱动 `pagination_token` 翻页，`max_pages=10` 默认上限；`since_id=None` → **基线模式只拉第一页**（「从现在开始」，不回溯历史，x_mentions.py:111）；去重在 `ingest` 按 seen-store（x_mentions.py:125-141）。

**run_once 五路裁决 [CODE]**（x_poller.py:178-232）

- 裁决一 探测未授权（调用前 `is_authorized` False）→ 跳过：不请求、不 invalidate，`reason="unauthorized"`。
- 限流窗口已开 → 跳过，`reason="rate_paused"`（skipped=True）。
- `workflow.poll_mentions` 抛 `httpx.HTTPError` → `reason="transient"` + 指数退避（`_next_backoff`：base*1, base*2… 封顶 max，成功归零，x_poller.py:284-290）。
- 抛 `XWorkflowError`（如未绑定）→ `reason="unbound"`，正常间隔下轮再试。
- **授权标记由有效翻转为无效 ⇒ 本轮遭遇 401 → `invalidate` 恰好一次**（`_invalidate_once`，x_poller.py:277-282），`reason="unauthorized"` + invalidated=True，下轮起走裁决一。
- ledger 由未暂停翻转为暂停 ⇒ 本轮遭遇 429 → `reason="rate_paused"` + `paused_until` + 通知注入的 `pause_until` 回调（x_poller.py:218-225）。观测契约要求注入 poll loop 的 `rate_ledger` 与注入 XWorkflow 的 `rate_limiter` 是**同一实例**（x_poller.py:31-33）。
- 结果对象 `PollResult` 只有计数与 ID 列表，**提及正文不出模块边界**（隐私边界，x_poller.py:37-40）。

**任务取消机制（X2「停用/重绑/进程退出可取消」）[CODE]**

- `run_forever(account, *, stop_event: asyncio.Event) -> list[PollResult]`（x_poller.py:236-263）：`stop_event` 置位后**当前轮跑完即退出**；间隔睡眠可被打断（`_wait_or_stop` 用 `asyncio.wait(FIRST_COMPLETED)` 同时等 sleep 与 stop_event，置位立即醒来，x_poller.py:305-317）；单轮意外抛异常记日志按退避继续，循环不拖死。
- 后台任务托管：组合根可 `task_manager.register(f"x_poll:{aid}", loop.run_forever(account, stop_event=ev))`（x_poller.py:41-44 示例）。`BackgroundTaskManager`（src/utils/task_manager.py：register 取消同名旧任务、done 回调统一记录、`shutdown(timeout=10)` cancel 全部+超时强杀）——**停用/重绑/进程退出**三路取消统一收口到：置位 stop_event（协作式，当前轮跑完退出）或 TaskManager.cancel/shutdown（强制）。
- **缺口 [CODE]**：目前**没有**「账号停用/重绑 → 自动停止该账号轮询任务」的接线代码（仅在 docstring 示例层面）；X2 需要在组合根监听账号状态变化，主动 cancel 任务或置位 stop_event。run_forever 退出后不会被自动重启，重绑需重新注册任务。

### B9. 基线测试真实输出

核对环境：Termux（Bionic），Python 3.x，工作树 HEAD `c4f7372`。命令与输出（2026-12-05 23:59 实跑）：

```
$ python -m pytest -q -p no:cacheprovider \
    tests/test_config_store.py tests/test_config_store_credentials.py \
    tests/test_migration_from_2x.py tests/test_x_api.py tests/test_x_binding.py \
    tests/test_x_poller.py tests/test_x_oauth_invalid.py
........................................................................ [ 46%]
........................................................................ [ 92%]
............                                                             [100%]
156 passed in 5.19s
```

分文件用例数（`--collect-only`）：test_config_store.py 28 / test_config_store_credentials.py 29 / test_migration_from_2x.py 20 / test_x_api.py 27 / test_x_binding.py 19 / test_x_poller.py 23 / test_x_oauth_invalid.py 10，合计 156，与上述全绿一致。零失败、零跳过、零告警输出。

---

## C. X1-X4 各卡「准备复用的位置」与缺口汇总

（卡片编号来自 docs/3.1/acceptance.md 卡片状态表，X1-X4 具体范围在仓库文档中未见逐卡展开，以下内容按任务卡本轮指令的侧重点组织，卡片边界本身为 `[INFERENCE]`。）

### X1（X 绑定接线）

- 复用：`XOAuth.authorization_url` → 会话层暂存 verifier/state → 回调 → `XBinding.bind_account(code, redirect_uri, code_verifier, account_id?)`（x_binding.py:299-355）；`VaultCredentialStore`（token ref 自动落 connection_params / 全局键，x_binding.py:141-258）；`ConfigGrantedScopes`（实际授予 scopes 落账号作用域、不继承，x_binding.py:79-109）；重绑路径（传 account_id 即复用身份行）。
- 缺口：**state / verifier 的会话级存储与一次性消费未实现**（x_oauth.py:177-179 明说交给集成阶段；无 state store 先例）[UNKNOWN→需新建]；绑定入口目前只在测试里装配，**组合根（main.py）尚无 X 栈任何接线**（grep 确认 main.py 只引 3.0 三库+迁移，X 模块未装配）[CODE]。

### X2（持久化 + 轮询可取消）

- 复用：`MentionsStore` 协议 4 方法（x_mentions.py:34-43）/ `PostsStore` 协议 5 方法（x_posts.py:48-59）——直接写 SQLite 实现注入，不动原子模块；建表照 A5 结论（`CREATE TABLE IF NOT EXISTS` + RLock + WAL）；取消机制照 B8（stop_event 协作式 + BackgroundTaskManager 强制）。
- 缺口：**两个协议都是内存参考实现，无任何持久化实现**；`PostsStore` 协议缺 `list_publish`（已登记缺口，x_poller.py:362-364），`XPublishWorkflow.list_pending` 依赖进程内存视图（x_poller.py:377），持久化后需下沉；**「账号停用/重绑 → 自动停止轮询」无接线**（B8 缺口）；轮询间隔目前只有 `interval_getter` 注入点（x_poller.py:145、68-69 注释要求调用方从配置库读，但尚无任何键承载它——B4 可考虑登记 `X_POLL_INTERVAL` 类键）。

### X3（发布闭环）

- 复用：状态机 `sent / failed / pending_receipt`（x_posts.py:38-44，**注意任务卡措辞 pending/unknown 与代码不符，以代码为准**）；`XPublishWorkflow.prepare/publish/reconcile/list_pending`（x_poller.py:352-447，publish 跨账号拒绝、reconcile 幂等不重发）；`XPosts.resolve_pending`（x_posts.py:191-217）。
- 缺口：`publish_records` / drafts 无持久存储（同 X2）；`pending_receipt` 清单重启即丢。

### X4（限流与恢复）

- 复用：`XRateLimiter.update / is_paused / pause_on_429 / pause / snapshot`（x_rate.py:51-107）；`snapshot()` 可直接喂 UI 面板。
- 缺口：**限流暂停纯内存、重启后丢失**（x_rate.py:10、56 —— 进程内 dict，无持久化钩子）；跨重启保留需新增持久层（无先例，属新建）。观测契约要求 ledger 与 limiter 同实例（x_poller.py:31-33）。

---

## D. 未知项

1. **X1-X4 卡片的逐卡范围**在仓库文档里未见定义（acceptance.md 只有状态行），本报告按任务指令侧推断边界 `[INFERENCE]`。
2. **state 一次性消费 / CSRF 存储**：代码无实现，集成阶段是否计划新建未知 `[UNKNOWN]`。
3. **3.1 是否有独立设计文档**：docs/3.1 目前只有 acceptance.md 骨架，B4/X 卡的键名（wechat_assistant_enabled 等）与表设计在本仓库无文档出处，本报告给的登记模板是按既有模式推导 `[INFERENCE]`。
4. **配置库 schema 版本化升级机制**：全仓库无 `PRAGMA user_version` / ALTER TABLE 先例，B1 若需改既有表结构属无先例新建 `[UNKNOWN]`。
5. 凭据 `kind` 词表无 X access token 专用项（现有实现借用 `oauth_refresh` + metadata.token_role 区分，x_binding.py:239-258）——B4 若要规范化需扩词表 `[INFERENCE]`。
