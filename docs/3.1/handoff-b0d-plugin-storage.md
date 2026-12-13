# B0-D 侦察交接：插件链路 / SDK 契约 + 存储与运行生命周期

- 分支：`feat/3.1.0`
- 实际 HEAD：**`bd8f3776fadfe11091d97d0fd5b65f8e4ab45638`**（`docs: v3.1.0 验收登记骨架与基线测试记录`，2026-12-05 23:59:21 +0800）
- 核对时间：**2026-12-06 00:07 +08:00**。注意：本轮侦察开始时 HEAD 为计划书预期的 `c4f7372`，侦察期间共享工作树被其他 wave 推进到 `bd8f377`（`c4f7372` 的直接后继，仅追加 docs 提交）。本报告所有行号以 `bd8f377` 为准。
- 模式：**只读侦察**。未修改任何 `src/`、`requirements*`、`.github/workflows/*`、测试文件。

---

## 1. 事件分发与 SDK 契约（§二.5 插件链路现状）

### 1.1 主链：单点解析 → 插件投递 → 业务分支

`src/core/message_router.py:188-207` `MessageRouter.process_event` 是唯一事件入口：

```python
event = self._event_parser.parse(data)          # :190 单点解析（OneBot raw → InternalEvent）
if self.plugin_manager is not None:             # :192-196 插件投递在业务分支之前
    try:
        await self.plugin_manager.dispatch_event(event.kind, self._plugin_payload(event))
    except Exception as e:                       # 插件异常被隔离，不阻塞主消息流程
        logger.error("plugin_dispatch_error ...")
if event.kind == "message":                     # :197-207 业务分支
    ... _handle_message / handle_private_event
elif event.kind == "notice": ...
```

**关键事实**：插件事件投递（`dispatch_event`）与业务回复决策（`_handle_message`）是**同一方法内的两个串行阶段，互相独立**——插件拿到的 payload 是只读快照，插件返回的 actions 由 PluginManager 自行执行（见 1.4），**与 AI 回复路径没有任何协调机制**。

### 1.2 事件对象结构

- 领域事件：`src/adapters/proto.py:44-95` `InternalEvent`（dataclass），`kind` ∈ `message | notice | request | lifecycle | unknown`（:47），`notice_kind` / `request_kind` / `lifecycle_kind` 为 kind 专属字段（:61-68）。
- 投递给插件的 payload：`message_router.py:209-238` `_plugin_payload()`——`{kind, scope, group_id, user_id, message_id, time, text[:2000], at_list[:20], images[:10], reply_id, operator_id, trace_id}`，notice/request/lifecycle 各附 `*_kind` 字段。`trace_id` 来自 `src/utils/trace.py` 的上下文（:212-216）。
- 插件侧 SDK 事件模型：`plugin_sdk/flowerie_sdk/event.py` `BotEvent`（领域语义子集：kind/scope/text/at_list/images/message_id/reply_id + matcher_name/args）。

### 1.3 宿主事件类型与权限矩阵

`src/plugins/manager.py:82-83` `_EVENT_PERMISSION`：

| 事件类型 | 所需已批准权限 | 实际发射方 |
|---|---|---|
| `message` | `read_message` | `message_router.py:194`（`event.kind`） |
| `notice` | `read_message` | 同上 |
| `request` / `lifecycle` | `read_message`（兜底，:780 `.get(event_type, "read_message")`） | 同上 |
| `schedule` | `scheduler` | `PluginScheduler`（`manager.py:160-161` 注入 `self.dispatch_event`） |
| `group_message` / `command` | `read_message` | **[UNKNOWN] 无任何宿主发射方**——`_EVENT_PERMISSION` 里的死键（全仓库 grep 无 `dispatch_event("group_message"|"command")`）。可能是历史遗留或预留给未来分发，B2 若要按群/命令维度分发需先确认。 |

### 1.4 分发实现与三种插件订阅形态

`PluginManager.dispatch_event`（`manager.py:771-815`）：

1. 遍历 `repository.list_plugins()` 中 `enabled` 的插件（:781-782）；
2. 权限闸：事件所需权限不在 `approved_permissions` 则不投递（:787-789，"权限不是提示文字"）；
3. `schedule` 事件按 `payload["plugin_id"]` 定向（:785-786）；
4. SDK matcher 模式：已注册 matcher 的插件只投递命中事件，payload 附 `matched` 列表（:792-797，匹配实现 `_match_plugin_payload` :817-836，命中按 priority 降序）；
5. 三种执行形态：
   - **JSON 声明式插件**（`manifest.runtime == "json"`）：宿主侧规则匹配 `_declarative_match`（:839-859，`_rule_matches` 组合条件 :861+），命中即直接执行声明动作，无代码执行；
   - **子进程插件**：`rt.dispatch_event(event_type, payload)`（`runtime.py:462-476`）经 JSON-Lines 发 `event` 方法，返回 `actions` 列表（截断到 `max_actions` 上限）；
   - 返回的 actions 统一走 `_execute_action`（`manager.py:1059-1082`）：权限检查 → `_run_action` → 结构化摘要。

子进程协议（`src/plugins/protocol.py`）：

- 线格式：JSON-Lines over stdio；必需方法 `initialize/event/health/shutdown`（:43），可选能力 `context.get/config.*/permission.check/storage.*/webui.*/plugin.call|event|cancel`（:45-61），**引擎不调用未声明的方法**（能力握手 `negotiate_initialize` :133-147）。
- 反向通道（插件→引擎）：`method=="action"`（动作请求，`runtime.py:516-519`）与 `method=="engine"`（engine op：config/permission/context/message_analysis/models.ping/plugin.*，`protocol.py:76-79`，`runtime.py:520-524, 546-561`）。
- `ENGINE_INTERNAL_METHODS = ("hook",)`（`protocol.py:62-63`）：宿主→插件的同步 hook 通道，经 `_runtime_hook_call`（`manager.py:188-211`）调用，`runner` 侧分派（`runner/python_runner.py:1674`）。实际使用的 hook 名：`on_plugin_test`（`manager.py:1280`）、`on_plugin_event`（:1428）。
- 插件间通信总线：`src/plugins/router.py` `PluginBus`（call/emit/cancel，:230-457），`PluginRouter` 注册表（:88-165），trace_id/hop_count 全链路传播（:248, :254-261）。

### 1.5 插件能力清单（宿主既有扩展点）

| 扩展点 | 入口 | 证据 |
|---|---|---|
| 事件订阅（子进程 `event`） | `PluginManager.dispatch_event` | manager.py:771 |
| SDK matcher 订阅 | `matcher_register` action + 宿主侧匹配 | manager.py:2114, :817-836 |
| 声明式 JSON 规则 | manifest.declarations | manager.py:839-859 |
| 动作（插件→宿主副作用） | `_handle_action` / `_run_action` | runtime.py:570-585, manager.py:1978+ |
| engine op 反向通道 | `_handle_engine_op` | runtime.py:546-561 |
| hook（宿主→插件同步调用） | `_runtime_hook_call` | manager.py:188-211 |
| 插件间通信 | `PluginBus.call/emit/cancel` | router.py:230-457 |
| 定时任务 | `PluginScheduler`（interval/delay/daily） | scheduler.py |
| WebUI 协议 | webui.page/action/asset | protocol.py:55-56, manager.py:242-255 |
| 插件存储 KV | `plugin_kv`（settings.db）+ storage.* op | settings_repository.py:96-99, protocol.py:51-53 |

### 1.6 B2 关键结论：避免同一事件两份回复

**现状没有任何"回复决策"的统一闸门。** 插件 action 中的发送类动作（`send_message`/`send_many` `manager.py:1844-1977`、`_sender_forward` :2203、`_action_send_many` :1930）直接调 `Sender` 出站，与 `MessageRouter` 的 `_dispatch_group_reply`（`reply_dispatch.py:29`）互不知情。当前靠**人工约定**（插件不写发送动作或业务层关 AI 回复）避免双答，代码层面无强制。

B2 的业务消费者若要"只接管该工作流的回复决策，保留已有插件订阅、追踪和无关命令"，**不要**在 `dispatch_event` 与 `_handle_message` 之间加拦截（会破坏插件订阅的"业务前投递"不变式）；推荐接入点见第 2.4 节。

---

## 2. 消息路由与 `_scoped_ai_call`

### 2.1 既有 AI 回复决策路径（2.x 单账号，默认 QQ）

`MessageRouter._handle_message`（`message_router.py:245-427`）：

```
白名单(:259) → 去重(:281-287) → assemble(:289) → /命令(:296) → 分析器/复读/引战(:299-325)
→ _should_reply(:365, 判定实现 :434-450：ONLY_REPLY_WHEN_AT / 回复bot / 名字唤起 / @门 / 上下文概率)
→ 防刷冷却(:370-385) → 预算预检 ai_gateway.precheck_allowed(:389)
→ guarded_chat(:403 → AiGateway.guarded_chat，预算/熔断/人格/知识/重试的唯一准入点，:608-612)
→ apply_memory_update(:418) → _dispatch_group_reply(:427)
→ _send_reply(reply_dispatch.py:70：plan_from_config + send_plan(reply_sender.py:26-58) 逐条发送)
→ Sender.send_group_message（bool）
```

私聊：`src/core/private_chat.py` `handle_private_event`（message_router.py:202 分流），按 QQ 号隔离。

### 2.2 3.0 多账号路径（并行管线，与 2.x 互斥分流）

```
UniversalConnection.on_event
  → account_assembly._make_on_event().on_event (:470-493：parse → 注入 account_id → OB11 stringify_event_ids)
  → router_event_handler.on_event_out (:543-561)
  → AccountRouter.process_event (account_scope.py:499-619)
  → _process_message：去重(:542) → 召唤判定(:550-560) → 冷却(:563-574) → ScopedBudget.check(:577)
  → ai_call(user_message, context_text, scope) (:591)
  → scope.send → AccountScopeSender._send (account_assembly.py:196-224) → UniversalConnectionManager.dispatch_action
```

**关键差异（B2 必须知道）**：
- 3.0 路径**完全不经 `MessageRouter`**：没有 `dispatch_event`（插件订阅拿不到 3.0 账号的事件）、没有 AiGateway/BudgetManager（用自带 `ScopedBudget` account_scope.py:94-194）、没有 `_should_reply` 概率簇/复读/引战/表情包/分段回复（`account_scope.py:639-646` 缺口清单自认）。
- 2.x 与 3.0 的互斥由组合根保证：`main.py:444-461` `_qq_taken_over_by_3x()` 判定默认 QQ 账号是否被 3.0 连接接管，若接管则 `ws_server = _IdleIngress()`（:484-485，不监听不发送，`send_action` 返回结构化失败 :123-125）——**这就是现成的"避免同一账号双入口重复回复"机制**。

### 2.3 `_scoped_ai_call` 定义与签名

`main.py:408-423`：

```python
async def _scoped_ai_call(user_message: str, context_text: str,
                          scope: AccountScope) -> Optional[str]:
    """AccountRouter 的 AI 调用入口：直连 AIClient.chat_once（单次尝试）。
    预算/冷却由 ScopedBudget 在 router 内按会话扣减 …"""
    try:
        _reply, _mem = await ai_client.chat_once(
            user_message=user_message, context=context_text, is_mentioned=True)
    except Exception:
        logger.exception("scoped_ai_call_failed account=%s", scope.account_id)
        return None
    return _reply
```

- 类型别名 `AICall = Callable[[str, str, "AccountScope"], Awaitable[Optional[str]]]`（`account_scope.py:76`）。
- 注入点：`main.py:425-428` `AccountRuntimeAssembler(..., on_event_out=router_event_handler(_account_router, _scoped_ai_call))`。
- 特点：单次尝试、无重试/无熔断/无人格注入；`is_mentioned=True` 写死（回复决策由 router 的召唤判定保证，见 docstring）。

### 2.4 W1「只收件 / 指定会话自动答复」策略接入推荐点

推荐**组合根层包装 `_scoped_ai_call`**（3.0 账号）+ **`MessageRouter.guarded_chat` 层或 `_should_reply` 层**（2.x 账号）双轨但单层生效，具体：

1. **3.0 账号（主目标）**：在 `main.py:408` 处把 `_scoped_ai_call` 包一层策略装饰器（`policy_wrapper(ai_call, policy_store)`），在调 `ai_client.chat_once` 前查"该会话是否开启自动答复/只收件"。此时 `AccountRouter` 内部的召唤判定、冷却、预算、去重**全部保留**，被接管的只有"是否真实发起 AI 调用与回复"这一决策——这正是"只接管该工作流的回复决策"。**不要**改 `AccountRouter._process_message` 本身（库级骨架，多 wave 共享）。
2. **2.x 默认账号**：同一策略挂在 `MessageRouter._should_reply`（message_router.py:434）之前——即在 `_handle_message:365` 处或 `guarded_chat:608` 外包一层；两处选一处，避免重复判定。
3. **避免双答的具体机制**（按优先级）：
   - 账号级入口互斥已存在（`_qq_taken_over_by_3x` / `_IdleIngress`），保证一个账号只有一个事件入口 → 一个回复链路；
   - 策略闸门**只加一层**：3.0 加在 `_scoped_ai_call` 包装层，就不要再在 `AiGateway` 里加同名策略（反之亦然）；
   - 插件发送动作与 AI 回复的双答风险目前**无代码机制**（1.6）——B2 若需要强保证，可在 `_execute_action` 的发送类动作前加"该会话回复决策已被工作流接管"的运行时标记（需新增状态，评为中等改动，W1 不必做）。
4. **保留插件订阅**：若 3.0 账号也要让既有插件订阅事件，需在 `router_event_handler`（account_assembly.py:543-561）或 `_make_on_event` 的 `on_event` 里补一行 `plugin_manager.dispatch_event(event.kind, payload)`（模仿 message_router.py:192-196）。**目前缺失**——3.0 账号事件不进插件总线，这是 B2 的一个明确补件点。

---

## 3. 存储现状（B1 地基）

### 3.1 `data/` 目录实测布局（2026-12-06）

| 文件 | 写入方（构造/路径来源） | 证据 |
|---|---|---|
| `settings.db` | `SettingsRepository`（main.py:147；10+ 表） | settings_repository.py:41-110 |
| `config_store.db` | `ConfigStore` + `AccountRepository` + `CredentialService` 三库同文件（main.py:167-175） | main.py:167-175 |
| `apps.db` | `AppDeploymentStore`（src/plugins/app_deploy_state.py） | app_deploy_state.py:248-263 |
| `memory.db` | `MemoryManager` → `SQLiteMemoryRepository` | sqlite_repository.py:37-46 |
| `knowledge.db` | `BlossomMemoryManager`（默认 OFF） | blossom_memory_repository.py:84 |
| `context_backup.db` | `PolicyEngine` 上下文备份 | context_backup.py:48-57 |
| `stickers.db` | `StickerRepository` | sticker_repository.py:35 |
| `digest.db` | `DigestStore`（DIGEST_ENABLED 开时） | daily_digest.py:159, main.py:536-539 |
| `profiles.db` | `ProfileStore`（PROFILE_ENABLED 开时） | profile_manager.py:110, main.py:519-521 |
| 目录 `candidates/` `stickers/` `webui_accept/` | 部署候选/表情包/WebUI 上传 | data/ 实测 |

另：`MemeKnowledgeRepository`（`meme_knowledge_repository.py:47-63`）走 `MEME_KNOWLEDGE_DB_PATH`；存储后端可切 postgres（`main.py:69-94`，`STORAGE_BACKEND=postgres`，绝不静默回退）。

### 3.2 建表与升级（migration）机制结论

- **没有 schema version 机制。** 全仓库 grep `PRAGMA user_version` / `schema_version`（SQL 语义）：**零命中**。所有仓库的建表一律是构造期 `CREATE TABLE IF NOT EXISTS` + `executescript` + `commit`（可重入，例：`account_repository.py:127-168`、`sqlite_repository.py:57-80`、`app_deploy_state.py:261-263`）。
- 与"升级"相关的现有机制（**都不是 schema 版本管理**）：
  1. `config_store.db` 的 `migration_state` 表（`config_store/store.py:162-171`，`version TEXT PK`）+ `applied_migrations()` / `record_migration(version, notes)`（:516-527）。消费方：`src/migration/from_2x.py:434, 586, 741`——**按迁移名（MIGRATION_VERSION 字符串）幂等标记**，与表结构演变无关；
  2. `apps.db` deployments 表的 `data_version` 列（`app_deploy_state.py:62`，应用数据格式版本，激活时写大则回退需显式开关）；
  3. 插件存储 JSON 的 `schema_version`（`manager.py:1136, 1195-1198`，`_DB_SCHEMA_V = 1`，JSON 文档级版本）。
- **没有 ALTER TABLE / 列演进的先例代码**。B1 若新表只是新增，沿用 `IF NOT EXISTS` 即可天然可重入；若需改既有表列，需自建版本机制（仓库内无模仿对象，[UNKNOWN]）。
- 线程安全范式统一：`sqlite3.connect(path, check_same_thread=False)` + `row_factory = sqlite3.Row` + `threading.RLock`；WAL + busy_timeout 在 `AccountRepository._pragma`（:118-125）/`SQLiteMemoryRepository._pragma`（:48-55）设置（`AppDeploymentStore` **没有**设 WAL——见 3.3 风险）。

### 3.3 B1 补业务表的最小模仿对象

**首选：`src/plugins/app_deploy_state.py`（`AppDeploymentStore`）**——独立 db 文件、不动既有库、真事务、幂等 upsert，与 B1 需求同构度最高。

- **DDL**：`src/plugins/app_deploy_state.py:55-99`（`_SCHEMA` 常量，4 表 + 2 索引，逐列中文注释，`deployments` 主键 `deployment_id TEXT PRIMARY KEY`、`created_at/updated_at REAL NOT NULL`、JSON 列 `component_versions TEXT NOT NULL`）。
- **建库（可重入）**：`app_deploy_state.py:255-263`
  ```python
  self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
  self._conn.row_factory = sqlite3.Row
  with self._lock:
      self._conn.executescript(_SCHEMA)
      self._conn.commit()
  ```
- **升级事务（BEGIN IMMEDIATE，真 commit/rollback）**：`app_deploy_state.py:266-277`
  ```python
  @contextmanager
  def transaction(self) -> Iterator[sqlite3.Connection]:
      with self._lock:
          self._conn.execute("BEGIN IMMEDIATE")
          try:
              yield self._conn
          except Exception:
              self._conn.rollback()
              raise
          else:
              self._conn.commit()
  ```
- **幂等 upsert（created_at 只首次写）**：`save_deployment` `app_deploy_state.py:288-309`（`INSERT ... ON CONFLICT(...) DO UPDATE SET ...`，先 SELECT 保留 created_at）。绑定整组替换：`replace_bindings` :348-368（同事务内先删后插）。
- **单连接共享（写避免多连接锁竞争）**：`connection()` :283-285，变更方法接受可选 `conn` 加入调用方事务（:251-252 契约说明）。

**建议补一处偏离**：模仿 `AccountRepository._pragma`（`account_repository.py:118-125`）加 `PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000`——`AppDeploymentStore` 未设，多进程/多连接写时有 `database locked` 风险（生产路径 main.py 里 settings/config_store/memory 等都设了 WAL）。

**次选模仿对象**：`AccountRepository`（`account_repository.py:105-168`）——三表 + 索引 + WAL，主键全部 TEXT（3.0 ID 不透明字符串范式，design.md §1），适合身份类表。

---

## 4. 发送器回执语义（§二.3）

### 4.1 现有 sender 返回值

| API | 返回 | 证据 |
|---|---|---|
| `Sender.send_group_message` | `bool` | sender.py:140-166 |
| `Sender.send_private_message` | `bool` | sender.py:543-552 |
| `Sender.send_group_message_with_image` | `bool`（重试 2 次，间隔 2s） | sender.py:99-130 |
| `Sender.send_msg_raw` | `{"ok": bool, "message_id": int\|None}` | sender.py:168-215 |
| 其他动作 API（`_post` 直返） | 原始 `{"ok", "data", ...}` dict | sender.py:336+ |
| 3.0 `AccountScopeSender.send_group/private` | `bool`（从 `result["ok"]` 塌缩） | account_assembly.py:196-224 |
| 多条回复编排 `send_plan` | `List[object]`（逐条结果）；失败抛 `MultiReplyError(sent, failed_index)` | reply_sender.py:17-58 |

### 4.2 三态在底层如何区分

底层动作通道 `OneBotHTTPChannel.post`（`action_channels.py:91-103`）→ `parse_onebot_response`（`src/transport/onebot_response.py:24-44`），**三态分得清**：

- `status="ok"` / retcode=0 → `{"ok": True, "data": ...}`（明确成功，data 带平台消息 id）；
- `status="async"` / retcode=1 → `{"ok": True, "async": True, "data": None}`（**上游已受理、结果未知**，规范如此，onebot_response.py:9-11 有规范/实现双证据引注）；
- 其他 → `{"ok": False, "error": "retcode=... wording/msg/message"}`（明确失败，取三个消息字段里最有信息量的一条）。

OneBot WS 通道 `OneBotWSChannel.post`（`action_channels.py:132-142`）复用同一解析；Milky 通道 `MilkyHTTPChannel.post`（:150-182）按 HTTP 状态 + body 判定，同样返 `{"ok","error"}`。

### 4.3 回执缺口（明确标注）

- **`bool` 表面层把 async 塌缩成 True**：`send_group_message` 只看 `res.get("ok")`（sender.py:153），`async=True` 也返回 True——"已接受/结果未知"在业务侧不可区分，平台消息 ID 也丢失。
- `send_msg_raw` 保留了 `message_id`（async 时为 None，并兼容 Milky 的 `message_seq`，sender.py:198-207），但**丢弃了 `async` 标记**——拿不到 message_id 时无法区分"async 已受理"与"data 就是没 id"。
- `AccountScopeSender` 同样只取 bool（account_assembly.py:213）。
- **结论**：三态在传输层（`parse_onebot_response`）区分得了，在业务消费层（bool API）区分不了。B2/B3 若要"上游已接受/明确失败/结果未知" semantics，最小改动是把发送 API 的返回改成 `send_msg_raw` 式 dict 并把 `async` 位透传（`parse_onebot_response` 已经产出了，只需不再被上层吞掉）。

---

## 5. WS 多账号（B5 预研）：MultiAccountWSServer 现状

### 5.1 实现现状

`src/transport/ws_multi_account.py`（700 行）**已完整实现**：一个端点承载多条网关连接、每连接绑一个本地账号；连接路由三种方式（模块 docstring :7-18）：

1. 握手 query `?account=<id>&token=<bind_token>`（token 校验失败拒绝 1008，:325-356）；
2. 首帧 self 身份（OB12 `self.platform/user_id`；OB11 `self_id`，缺失时后台发 `get_login_info`，:443-495）反查 `account_repo.get_binding_by_self`，命中前帧进有界缓冲（默认 32 条，满丢旧，:545-555），绑定后按序回放（:505-515）；
3. 都确定不了 → 连接保持 `unbound`，事件只缓冲不投递 + 日志提示补绑定。

出站 `send_action(account_id, ...)`（:278-300）：echo 配对等回执，未绑定/离线/超时/断开一律**结构化错误不抛**；`stats()` 可观测快照（:193-201）；`run()/shutdown()` 与存量 `ws_server` 同语义（逐档退避 5→60s，:203-234；优雅停机 :236-276）。测试用 `ReferenceGateway` 本地回环验收（[FIXTURE]，真机未验证——docstring :26 自登记 BLOCKED）。

### 5.2 为什么没接入生产生命周期

**main.py 里完全没有 `MultiAccountWSServer` 的引用**（grep 零命中）。现状接线（main.py:484-498）是单账号全局 `ws_server`：`_overlap_qq` → `_IdleIngress` / `MilkyClient` / `NapCatForwardClient` / `WebSocketServer` 四选一，sender 绑 `ws_server.send_action`（:493/:498）。装配侧 (`account_assembly.py:376-391`) 显式把 `reverse_ws` 账号标 `STATUS_SKIPPED_REVERSE_WS` 交给存量兼容路径（design.md §9 第 5 条），`_TRANSPORTS_ASSEMBLED = ("forward_ws", "http_webhook")`（:72）——**`UniversalConnectionManager` 不承载 reverse_ws 服务端语义**，多账号反向 WS 是这条规则外的独立组件。

### 5.3 接入先决条件清单

1. **端口所有者**：存量 `WebSocketServer` 已占 `WS_PORT`（单账号）；`MultiAccountWSServer` 需独立端口（如 `FLOWERIE_WS_MULTI_PORT`，支持 port=0 自动分配 + `actual_port` :169-179 暴露），并决定两个服务能否共存（存量服务 default QQ 账号时多账号服务服其余账号）。
2. **账号绑定数据**：账号需有 `transport="reverse_ws"` 的 `connections` 记录 + `bindings`（含 `self_identity`），目前装配器跳过这类账号（account_assembly.py:376-383）——需要新增"reverse_ws 账号走 MultiAccountWSServer"的分流分支（不动 `_TRANSPORTS_ASSEMBLED` 语义，另加装配产物类型）。
3. **bind token 生成与校验**：构造参数 `auth_token_resolver: Callable[[str], bool]`（:138-139）需接凭据服务/config_store：每账号一个接入令牌、可轮换；未装配 resolver 时携带 account/token 的连接会被拒（:339-342）。
4. **parser_factory**：`(protocol, bot_qq) -> EventParser`——直接复用 `make_account_parser`（account_assembly.py:122-143）；协议由首帧探测（ws_multi_account.py:410-418）或 query `?protocol=` / `?platform=` 指定。
5. **on_event 回调**：需要复刻 `_make_on_event` 的处理（parse → 注入 `account_id` → OB11 `stringify_event_ids` → 投递 `AccountRouter`/`MessageRouter`），并补 `plugin_manager.dispatch_event`（见 2.4-4，3.0 路径当前无插件投递）。
6. **出站路由**：`Sender` 目前绑全局 `ws_server.send_action`；多账号反向 WS 的出站要走 `MultiAccountWSServer.send_action(account_id, ...)`——`AccountScopeSender` 需要能持有它，或 `UniversalConnectionManager` 增加反向 WS 传输。
7. **生命周期挂接**：`run()` 需像 `ws_server.run()`（main.py:653）一样在 ingress 栈注册（`ingress.push_async_callback(ws_multi.shutdown)`，模仿 :568）并作为最后阻塞点之一；`stats()` 接入 WebUI 账号面板的连接状态展示（当前面板只读存量状态）。
8. **重复连接 semantics**：一个账号多连接时出站路由归最新连接（:517-522）——WebUI 向导需要能看到 `unbound_connection_count` 提示补绑定。

---

## 6. 运行生命周期（main.py 启动/关闭顺序）

### 6.1 启动顺序（main.py，AsyncExitStack 四栈：`owned` / `services` / `workers` / `ingress`）

| # | 动作 | 行号 |
|---|---|---|
| 1 | env 模板、load_config、banner | :135-141 |
| 2 | `settings_repo`（settings.db）入 `owned` | :147-148 |
| 3 | `config_service.apply_persisted` + `validate_config` + `init_logging` | :154-158 |
| 4 | 3.0 三库（account_repo / config_store / credential_service 同文件 config_store.db）入 `owned` | :167-175 |
| 5 | 2.x→3.0 迁移闸门（幂等；FLOWERIE_MIGRATE_3X=manual 跳过） | :180-199 |
| 6 | `MemoryManager`（memory.db）入 `owned` | :209-211 |
| 7 | BlossomMemory（默认 OFF；显式 PG 不回退） | :214-245 |
| 8 | `async with AIClient, Sender, services, workers, ingress` | :252-254 |
| 9 | adapters / instance_registry / sticker / persona / meme / policy_engine / budget / meme_summary / `PluginManager`（:319-326） | :259-326 |
| 10 | `MessageRouter` 构造（:372-390），注入 plugin_manager / event_parser 等 | :372-394 |
| 11 | 3.0 装配：`_scoped_ai_call`（:408-423）→ `AccountRuntimeAssembler.assemble_all()`（:430）→ `_qq_taken_over_by_3x` 判定 | :401-461 |
| 12 | `AiToolRegistry`、ws_server 四选一（idle/milky/forward/reverse）、SEND_VIA_WS 校验 | :470-510 |
| 13 | digest / profile 服务（开关默认关） | :514-553 |
| 14 | `plugin_manager.platform_actions` / blossom 注入 | :555-565 |
| 15 | `ingress` 注册 ws_server.shutdown；`workers` 注册 `message_router.stop`；**`await message_router.start()`**（注册 active_chat / context_backup / sticker_index / mcp_tools_sync / meme_summary 循环到 `task_manager`） | :567-571 |
| 16 | 3.0 连接：`workers` 注册 `_assembler.stop_all`；http_webhook 账号起 `WebhookIngressServer`；**`await _assembler.start_all()`** | :575-623 |
| 17 | daily_digest 循环挂 `message_router.task_manager` | :627-633 |
| 18 | `instance_registry.connect_all()` | :634-635 |
| 19 | `workers` 注册 `plugin_manager.shutdown`；**`await plugin_manager.start_all()`** | :637-638 |
| 20 | `web_ui.start()`（失败不拖垮 bot） | :640-650 |
| 21 | **`await ws_server.run()`**（阻塞至关闭） | :653 |

### 6.2 关闭顺序

AsyncExitStack 逆序 unwind：`ingress`（web_ui.stop → ws_server.shutdown → webhook stop）→ `workers`（**LIFO**：plugin_manager.shutdown → instance_registry.disconnect_all → `_assembler.stop_all` → `message_router.stop`→`task_manager.shutdown(5s)` + `policy_engine.save_context_backup`）→ `services`（sticker/tool/meme/web_search/file_parser/profile_store 等）→ AIClient/Sender → `owned`（blossom/memory/三库/settings）。连接先于路由停止的注释依据 :572-574（"连接先断，避免新事件涌入已停的路由"）。

### 6.3 业务轮询任务挂接点

- 进程级后台任务唯一管理器：`message_router.task_manager`（`BackgroundTaskManager`，`src/utils/task_manager.py:21` `register(name, coro)` / `:73` `shutdown(timeout)`），在 `MessageRouter.start()`（message_router.py:141-162）内按开关注册，随 `message_router.stop()` 统一取消。
- **X poller 现状**：`src/services/x_poller.py` 是纯库（`XMentionsPollLoop.run_forever(account, stop_event=...)`，:236-265），全仓库 **未在 main.py / MessageRouter 中接线**（grep 零命中，仅 tests 引用）——即 B5 里 X 轮询是"已实现待装配"状态。
- 挂接建议（B1/B5）：若轮询与账号生命周期绑定（per-account start/stop），当前 `task_manager` 是进程级、不支持按账号取消——需要 (a) 由 `AccountRuntime` 持有 `stop_event` + 在 `assembler.stop_all` 前置位（模仿 ws_multi_account 的 stop_event 模式 :236-265），或 (b) 在 `AccountRuntimeAssembler` 增加 per-account 任务注册表。进程级任务（与账号无关）继续走 `MessageRouter.start()` 的既有模式。

---

## 7. 测试结果（真实输出）

环境：Termux，`/storage/emulated` noexec；内存约束下 `-n 2`。

```
$ python -m pytest -q -n 2 tests/test_vertical_prototype.py tests/test_account_assembly.py tests/test_x_poller.py
.......................................                                  [100%]
39 passed in 44.32s

$ python -m pytest -q tests/test_plugin_runtime.py   # 串行单独执行
.............                                                            [100%]
13 passed in 5.65s
```

**52 passed, 0 failed, 0 error。**（`test_plugin_runtime.py` 按纪律串行单跑；套件含子进程插件真启动，耗时 5.65s。）

---

## 8. 未知项与风险

1. **`_EVENT_PERMISSION` 的 `group_message` / `command` 两个事件类型无宿主发射方** [UNKNOWN]——B2 若设计按群维度或命令维度的事件分发，需先决策是补发射方还是弃用这两个键。
2. **3.0 账号事件不进插件总线** [CODE]——`router_event_handler` / `_make_on_event` 无 `dispatch_event` 调用；B2 "保留已有插件订阅"若覆盖 3.0 账号必须补此（2.4-4）。
3. **插件发送动作与 AI 回复无双答闸门** [CODE]（1.6）——现有防双答全靠账号入口互斥 + 人工约定。
4. **无 schema 版本机制** [CODE]（3.2）——B1 新表用 `IF NOT EXISTS` 天然可重入；未来改既有表列无先例可循 [UNKNOWN]。
5. **`AppDeploymentStore` 未设 WAL** [CODE]（3.3）——B1 模仿时建议补 `_pragma`。
6. **bool 发送 API 吞掉 async 三态** [CODE]（4.3）——`parse_onebot_response` 已区分，业务层拿不到。
7. **MultiAccountWSServer 真机未验证** [FIXTURE/BLOCKED]（5.1 docstring 自登记）——接入 B5 前需真机回归。
8. **共享工作树风险**：本轮侦察期间 HEAD 由 `c4f7372` 推进到 `bd8f377`（其他 wave 的 docs 提交）。本报告行号基于 `bd8f377`；后续 wave 若改动 `main.py` / `message_router.py` / `account_assembly.py`，行号需重对。
9. **X poller 未接线** [CODE]（6.3）——per-account 轮询的启停机制（stop_event / per-account task registry）在现有 `task_manager` 中不存在，B5 需新增。
