# B0a 侦察交接：事件分发与账号装配链路

- 日期：2026-12-05
- 分支：`feat/3.1.0`
- 实际 HEAD SHA：**c4f73723125bd25589425ffff08c7031addc8eb6**（`c4f7372 style: 采用 2.19.7 视觉回退基稿（v3.1.0 接线起点）`），与预期一致
- 基稿确认：commit message 记录维护者提供的 `Flowerie-3.0.0-2.19.7-style.zip`（sha256 `f451c5f3…5dce82`，基线 `feat/3.0.0@1154192`）[CODE]
- 侦察性质：**只读**。未改业务代码、未改 `src/plugins/runtime.py` / `requirements*.txt` / `.github/workflows/*`，未提 Issue、未推送远端。唯一写入即本文件。

---

## 1. 入站事件 → `AccountRouter.process_event` 完整调用链

以下按「帧进站 → 路由器处理」顺序列出，全部为 [CODE]（读到真实代码）。

### A. 连接层（`src/transport/universal_connections.py`）

| 步 | 位置 | 说明 |
|---|---|---|
| A1 | `src/transport/universal_connections.py:67` | `EventCallback = Callable[[str, Dict[str, Any]], Any]` —— 连接级回调签名：`async (account_id, frame) -> None`（同步亦可） |
| A2 | `src/transport/universal_connections.py:307` 附近（`_read_loop`，`:323` 处投递） | forward_ws 读取循环：非 `echo` 帧交给 `_deliver_event` |
| A3 | `src/transport/universal_connections.py:245` `ingest_event()`，`:257` 投递 | http_webhook 专用入口：外部 HTTP 处理器把上报负载喂进来（`main.py:584-596` 的 `WebhookIngressServer` 驱动） |
| A4 | `src/transport/universal_connections.py:400` `_deliver_event()` | **连接层→装配层接驳点**：`self._on_event(self.account_id, frame)`，回调异常吞掉只记日志（`:406`）——连接与业务之间的硬隔离边界 |

### B. 装配层（`src/runtime/account_assembly.py`）

| 步 | 位置 | 说明 |
|---|---|---|
| B1 | `src/runtime/account_assembly.py:463-493` `_make_on_event()`（闭包 `on_event` 定义在 `:470`） | 每账号的连接级回调：`parser.parse(frame)`（`:472`，解析失败跳过该帧）→ `event.account_id = account_id`（`:477`）→ OB11 路径 `stringify_event_ids(event)`（`:479`）→ `self_identity` 兜底（`:480-482`）→ `await callback(runtime, event)`（`:489`） |
| B2 | `src/runtime/account_assembly.py:78` | `EventOutCallback = Callable[["AccountRuntime", InternalEvent], Awaitable[None]]` —— **装配层→业务层接驳点**：`async (AccountRuntime, InternalEvent) -> None` |
| B3 | `src/runtime/account_assembly.py:537-563` `router_event_handler()`（闭包 `on_event_out` 在 `:543`） | 组合根便利工具：调 `router.process_event`（`:548`），回执只记日志（`:553-561`）；router 自身保证不抛，此处再加一层兜底 |

### C. 组合根（`main.py`）

| 步 | 位置 | 说明 |
|---|---|---|
| C1 | `main.py:405-406` | `_conn_manager = UniversalConnectionManager()`；`_account_router = AccountRouter()` |
| C2 | `main.py:408-428` | `_scoped_ai_call`（直连 `ai_client.chat_once`，失败回 None）+ `_assembler = AccountRuntimeAssembler(..., on_event_out=router_event_handler(_account_router, _scoped_ai_call))` |
| C3 | `main.py:429-433` | `await _assembler.assemble_all()`；装配失败不拖垮 2.x 主链路 |
| C4 | `main.py:575-601` | 只对 `status == STATUS_ASSEMBLED` 的账号 `start_all()`；http_webhook 账号额外启动 `WebhookIngressServer`（`main.py:582-599`） |

### D. 路由层（`src/core/account_scope.py`）

| 步 | 位置 | 说明 |
|---|---|---|
| D1 | `src/core/account_scope.py:499-528` `AccountRouter.process_event()` | 主分派点：`kind != "message"` → 返回 None（`:507-509`）；`session_key_for` 定位失败 → None（`:510-514`）；无 actor → None（`:515-518`）；否则进 `_process_message`（`:520`）；整体 try/except 兜底回 `reason=internal_error`（`:521-528`） |
| D2 | `src/core/account_scope.py:530-619` `_process_message()` | 编排骨架：消息去重 → 召唤判定（@/回复 bot/名字唤起）→ 冷却闸门 → 预算闸门（唯一扣减点）→ `ai_call` → `scope.send` 沿原账号出站 → 记账 |

### E. 对照：默认 QQ 旧路径（`MessageRouter`）

- `main.py:484-498`：`_overlap_qq` 为真时 `ws_server = _IdleIngress()`（`main.py:113-131`），存量 NapCat/Milky 入口不启动；否则默认 QQ 走 `WebSocketServer` / `MilkyClient` / `NapCatForwardClient` → `MessageRouter.process_event`（`src/core/message_router.py:190`），事件经插件投递后进 `_handle_message`。
- `src/core/message_router.py:192-196`：插件投递 `plugin_manager.dispatch_event(event.kind, payload)` 在业务分支**之前**，返回执行摘要 list，**不构成「已处理→跳过主链路」的短路语义**（插件动作以 actions 列表回传，由 PluginManager 执行副作用）。

### 🔌 生产回调分派业务的接驳点（B1/B2 挂载位置，核心结论）

**当前不存在「已处理／交还原路由」的返回值契约**——这是 v3.1 需要新增的接缝。可挂载的位置按侵入度从低到高 [INFERENCE]：

1. **首选：`EventOutCallback`（`src/runtime/account_assembly.py:78`；注入点在 `main.py:428`）**
   - 签名 `async (AccountRuntime, InternalEvent) -> None`。v3.1 业务消费者可包一层 `on_event_out`：先跑自己的业务判定，返回「已处理」则不调 `router_event_handler`；「交还」则透传给原 router。
   - 现状缺口：回调返回值被忽略（`account_assembly.py:489` 只 await，不看返回），需要 v3.1 定义返回值语义（如 `None`/`{"handled": bool}`）并在 B1/B2 实施时遵守。
   - 优点：组合根一行替换，不改 `AccountRouter`/`UniversalConnection`；事件在此已是 `InternalEvent` 且 `account_id`/字符串 ID 已归一（OB11 经 `stringify_event_ids`）。
2. **次选：`AccountRouter.process_event` 内加前置消费钩子**（`src/core/account_scope.py:499` 入口处）
   - 需改库级骨架签名（`process_event` 新增 `consumer` 注入或类属性），侵入度中等；好处是拿到了 `session_key_for` 的会话定位结果后再判定。
3. **对照既有插件路径**（`src/core/message_router.py:192-196` + `src/plugins/manager.py:771` + `src/plugins/runtime.py:462`）：插件侧以 actions 列表回传、由 manager 执行副作用——是「旁路执行」而非「短路决策」，v3.1 若要避免双答不能照抄该语义 [INFERENCE]。

**避免双答的既有防线**（可复用，无需新造）[CODE]：
- 出站唯一性：`_process_message` 只在 `scope.send` 成功后记账（`account_scope.py:608-619`），单事件只会产生一次出站。
- `_overlap_qq`（`main.py:444-461`）：默认 QQ 被 3.0 装配接管时，存量入口 `_IdleIngress` 不启动——这是「同账号双入口重复回复」的既有闸门。
- 连接层回调异常隔离（`universal_connections.py:402-406`）与装配层兜底（`account_assembly.py:488-491`）：业务消费者抛异常不会拖停连接，但也意味着「消费者挂了」时事件会静默丢失——v3.1 需显式处理 [INFERENCE]。

---

## 2. `AccountRuntimeAssembler` 装配机制

### 2.1 按 transport_kind 装配（[CODE]）

- 入口 `assemble_all()`：`src/runtime/account_assembly.py:337-362`。遍历 `account_repo.list()` 中 `status == "active"` 的账号，逐个 `_assemble_account`（`:364-431`）；单账号失败只标 `status=failed`（隔离不变式，`:349-355`）。
- 传输筛选（`account_assembly.py:375-391`）：
  - `reverse_ws` → `STATUS_SKIPPED_REVERSE_WS`（`:376-383`），走存量 `ws_server` 兼容路径；
  - 非 `forward_ws`/`http_webhook`（`_TRANSPORTS_ASSEMBLED`，`:72`）→ `STATUS_SKIPPED_UNSUPPORTED`（含 `http_poll`）；
  - `_PROTOCOLS_ASSEMBLED = ("onebot11", "onebot12", "milky")`（`:75`），未知协议由 `make_account_parser`（`:122-143`）抛 `ValueError` → 标 failed。
- 绑定选取（`:365-373`）：`both > event > action` 角色排序取首条；`connection_params` 从 config_store 读（`_read_connection_params`，`:433-461`，url 优先级 `url > gateway_url > http_action_url`）。
- 装配产物：`AccountRuntime` dataclass（`:230-247`）——`scope`/`parser`/`sender`/`connection`/`impl_report`；失败/跳过账号仅 `account_id`/`platform_id`/`status`/`error` 有效。
- `UniversalConnection` 注册：`:409-417`（`transport_kind=connection.transport`，`on_event=on_event`，`secret_resolver=credential_service.resolve`）；manager 注册是异步故 `assemble_all` 是协程。
- 生命周期：`start_all()`（`:497-502`，先 `manager.start_all()` 再 best-effort 探测）、`stop_all()`（`:504-506`）。组合根在 `main.py:577` 注册 `stop_all`，`:601` 调 `start_all`。

### 2.2 事件回调签名（[CODE]）

- 连接级：`EventCallback`（`universal_connections.py:67`）= `async (account_id: str, frame: Dict[str, Any]) -> None`。
- 装配级（生产回调）：`EventOutCallback`（`account_assembly.py:78`）= `async (AccountRuntime, InternalEvent) -> None`。
- `InternalEvent`（`src/adapters/proto.py:43-107`）：`event_id`/`kind`/`scope`/`scene`/`account_id`（组合根分发前填入，`:72-74`）等；`EventParser.parse(raw) -> InternalEvent`（`:104-107`）。

### 2.3 发送器（sender）按账号取到（[CODE]）

- 装配期：`AccountScopeSender`（`account_assembly.py:159-224`），构造在 `_assemble_account` 的 `:401-402`，per-account 专用，实现 `account_scope.ScopeSender` 协议（`account_scope.py:59-72`）。
- 取用路径：`AccountRuntime.sender`（字段，`:243`）；路由层用 `scope.sender` 经 `AccountScope.send()`（`account_scope.py:442-456`）——私聊走 `send_private`，其余（群/频道/临时）走 `send_group`。
- 出站实现（`AccountScopeSender._send`，`:196-224`）：按 protocol 分支组帧——onebot12 经 `OneBot12ActionSerializer`（`:200-204`）、milky 经 `_MILKY_ACTIONS` 动名词映射（`:205-208`）、onebot11 默认（`:209-211`）——再走 `manager.dispatch_action(account_id, action, params)`（`:212`）。

### 2.4 返回值语义（[CODE]）

- 发送器：`send_group`/`send_private`/`AccountScope.send` 全部 **bool**——成功 True，失败/异常兜底 False（`account_assembly.py:188-194`、`account_scope.py:442-456`，ScopeSender 契约：出站失败绝不抛）。
- 路由回执：`AccountRouter.process_event` 返回 `Optional[dict]`（`account_scope.py:499-503`）——`{"ok": bool, "account_id", "session_key"(composite), "reply", "reason"}`；`None` = 事件未被骨架处理（非 message / 无法定位会话 / 无 actor）。`reason` 枚举见 `_process_message`：`duplicate` / `not_summoned` / `bot_cooldown` / `user_cooldown` / `budget:<user|global|group>` / `empty_message` / `ai_error` / `empty_reply` / `send_failed` / `internal_error` / `""`(ok)。
- `router_event_handler` 只把回执转成日志（`account_assembly.py:553-561`），**上层目前不消费回执**——v3.1 业务卡若要按回执决策需自行接线 [INFERENCE]。

---

## 3. `SessionKey.composite()` 实现与字段类型

[CODE] `src/identity/session.py`（全文 56 行）：

- dataclass 定义：`:23-28`——`account_id: str`、`conversation_type: str`（合法集合 `CONVERSATION_TYPES = frozenset({"group","private","channel","temp"})`，`:18`）、`external_id: str`（**不透明的外部会话 ID，类型标注 str**，`:27`）、`scope_extra: str = ""`（`:28`）。
- `composite()`：`:39-42`——`f"{account_id}|{conversation_type}|{external_id}|{scope_extra}"`，唯一字典键。
- `from_composite()`：`:44-55`——`split("|", 3)` 反解析，非 4 段抛 `ValueError`；可完整保留含 `|` 的 `scope_extra`。
- 构造期校验：`__post_init__`（`:30-37`）非法 `conversation_type` 直接 `ValueError`（程序员错误）。
- **外部 ID 是字符串，未转 int**——`session_key_for`（`account_scope.py:479-497`）一律 `str(event.group_id)` / `str(event.actor_id)`；OB11 解析器产出 int ID 时由装配层 `stringify_event_ids`（`account_assembly.py:106-116`，`_ID_FIELDS` 在 `:86-94`）在**新多账号路径**归一为 str，存量 QQ 主链路保持 2.x int 语义不变（`:110-112`）。
- `composite()` 的消费点：`ScopedPolicyState` 全部状态键（`account_scope.py:230-238` 等）、`ScopedBudget.check/peek/refund/spend`（`:129-194`）、出站日志与回执（`account_assembly.py:221-223`、`account_scope.py:635`）。

---

## 4. implementation_registry / capabilities / implementation_probe 公开 API

### 4.1 `src/adapters/capabilities.py`（236 行，[CODE]）

- `Capability`（`:22-42`）：18 项规范能力名（点分层级），`CANONICAL_CAPABILITIES`（`:45-55`）为 Gate G 全集。
- `CapState`（`:58-65`）：`SUPPORTED/PARTIAL/EMULATED/UNSUPPORTED/UNKNOWN`。**语义**（docstring `:10-14`）：`supported` 有明确代码路径+客户端证据；`partial` 通路存在需自拼装/只覆盖部分形态；`unsupported` 无可用路径；`unknown` 证据不足≠不支持（Gate H：不得自动降级）。
- `CapabilitySet`（`:68-94`）：`state()` 未声明返回 `unknown` 且不自动降级（`:80-82`）；`supports()` 仅 `SUPPORTED` 为真；非法状态构造期抛 `ValueError`。
- `AdapterDescriptor`（`:97-105`）；内置 `_onebot11/_milky/_onebot12`（`:108-208`）；`descriptors()` / `get_descriptor(protocol_id)`（`:214-223`，未登记抛 `KeyError`）；`capability_coverage(protocol_id)`（`:234-236`）= 已显式声明能力 / 18。

### 4.2 `src/adapters/implementation_registry.py`（532 行，[CODE]）

- `ImplementationProfile`（`:123-197`，frozen dataclass）：`impl_name`（主键）、`platform_target`、`protocol`（限 onebot11/12/milky）、`transports`、`introspection_version`、`capability_overrides`（未列出一律 unknown）、`evidence_level`（verified/partial/unknown）、`evidence_notes`、`probed_at`。`cap_state()`（`:167-169`）未登记返回 unknown。
- `ImplementationRegistry`（`:311-531`）：
  - `register()`（`:386-393`）管理员显式 upsert（全量替换）；`unregister()`（`:395-401`）；`get/list_all/list_by_platform/list_by_protocol`（`:403-420`）。
  - `record_probe(impl_name, report)`（`:423-496`）：**保守单调规则**——新探测 unknown 不覆盖已有等级；verified 只能被新 verified 覆盖；partial 可升 unknown→partial。能力覆盖只从 OB12 `get_supported_actions` 动作清单派生（`_ACTION_CAPABILITY_MAP`，`:82-89`：send_message/delete_message/upload_file），**清单里 absent 的能力保持原状（unknown ≠ unsupported）**；未登记实现抛 `KeyError`。
  - `export_table()`（`:499-531`）：兼容台账行；`evidence_level == unknown` 的行 `blocked = "BLOCKED BY EXTERNAL DEPENDENCY"`（`:64`）+ 备注「真机联调未做」（`:67`）。
  - 持久化：独立 sqlite 库（默认 `data/impl_registry.db`，路径注入），只建自己的表，`threading.RLock` 单进程线程安全（`:33-37`）。
- `known_descriptions()`（`:264-273`）：文档级 [DOC] 描述清单（napcat/lagrange.onebot/llbot/onebots/com_wechat/akashawe_chat/weflow/onebot_woap + 本仓库 [CODE] reference-bridge）。

### 4.3 `src/adapters/implementation_probe.py`（370 行，[CODE]）

- `EvidenceLevel`（`:36-42`）：`VERIFIED/PARTIAL/UNKNOWN`。**语义**（docstring `:16-19`）：verified = 实现身份+自身账号身份都拿到数据；partial = 部分探测成功（如 OB12 无事件可拿 self，协议如此非实现不支持）；unknown = 全部失败/超时。
- `probe(protocol, *, http_post=None, ws_request=None, timeout=8.0)`（`:116-145`）：**探测入口**，只读（OB11: `get_version_info`/`get_login_info`；OB12: `get_version`/`get_status`/`get_supported_actions`），永不抛异常；未注入任何传输时直接返回 unknown 报告（`:135-138`）；未知协议抛 `ValueError`（参数错误）。
- `ImplementationReport`（`:80-107`）：impl_name 默认 `"[UNKNOWN]"`（不猜测实现名）、supported_actions、quirks、evidence_level、notes、probed_at；`to_dict()`。
- `detect_self_from_event(event)`（`:148-170`）：从事件帧提 OB12 self 身份；OB11 事件恒 None（协议差异，非缺陷）。
- `Quirk`（`:45-61`）：7 个已知特性标记（no_unified_event_id、impl_name_not_reported、self_requires_event 等）。
- 装配侧调用：`AccountRuntimeAssembler._probe_runtime`（`account_assembly.py:508-531`）——start_all 后仅对 online 的 OB11/OB12 连接 best-effort 探测，结果写 `runtime.impl_report`。

### 4.4 「注册名称不能证明能收发」在代码里的体现 [CODE]

- `ImplementationProfile.capability_overrides` 未列出的能力一律按 `unknown` 处理（`:133-134` 注释、`:167-169`），**不自动降级为 unsupported**——登记名只是管理员写入，能力状态必须由探测或显式覆盖提供。
- `record_probe` 的保守单调规则与 `KeyError`（未登记先 register）——探测不猜实现名、登记不自升级。
- `export_table` 对 unknown 行标 BLOCKED + 「真机联调未做」——登记≠验证。
- `capabilities.py` docstring `:12-14`：`unknown` 不得当成 `unsupported`；实现级台账 docstring（`implementation_registry.py:20-31`）明确「探测缺席一律 unknown」「FAKE PASS 禁令」。
- OB12 能力注释（`capabilities.py:197-205`）多处标 `NOT_REAL_DEVICE_VALIDATED`——代码路径存在但未实机验证，**注册/声明与真收发是两件事**。

---

## 5. 基线测试真实输出

命令（Termux，`-n 2`）：

```
python -m pytest -q -n 2 tests/test_account_assembly.py tests/test_account_scope.py \
  tests/test_universal_connections.py tests/test_implementation_registry.py \
  tests/test_implementation_probe.py
```

真实输出（exit code + 尾部摘要）：

```
bringing up nodes...
bringing up nodes...

........................................................................ [ 52%]
.................................................................        [100%]
137 passed in 11.53s
EXIT=0
```

**137 passed，0 skip，0 fail，exit code 0。** 逐文件用例数（`--collect-only`）：

| 文件 | 用例数 |
|---|---|
| tests/test_account_assembly.py | 14 |
| tests/test_account_scope.py | 49 |
| tests/test_universal_connections.py | 14 |
| tests/test_implementation_registry.py | 37 |
| tests/test_implementation_probe.py | 23 |
| 合计 | 137 |

环境：Python 3.14.10，pytest-xdist `-n 2`（遵守记忆约束：<3GB 内存不用 `-n 4`）。`/storage/emulated` 为 noexec，未做编译类操作。

---

## 6. `render_account_chats` 静态槽位（B3 正文槽位）

[CODE] `src/services/webui_render/platform_pages.py`：

- `render_account_chats(account, platform)` 定义：`:291-300`。当前输出纯静态占位：
  - `:292` docstring「会话页占位骨架（[TODO]）」
  - `:295-296`：`<div class="hint">[TODO] 本账号的会话（群聊 / 私聊 / 收件箱）在此列出。会话事件流由阶段二组合根装配注入，本阶段只提供路由与页面骨架。</div>`
  - `:297-298`：`<div class="mcp-card"><div class="mcp-card-head"><b>收件箱</b></div><div class="hint">暂无会话</div></div>`——**「暂无会话」静态正文在 `:298`**。
- 导出名注册：`:667`（`"render_account_chats"` 在 `__all__`）。
- 相关联动槽位（同一文件，B3 可能一起改）[CODE]：
  - `:89` `_empty_hint(text="暂无")` helper；
  - `:281-287`：账号详情页里的「会话」fieldset 占位（`[TODO] 会话列表（收件箱 / 群聊 / 私聊）属阶段二会话流接入后的实装内容`，`:284`）；
  - `:173` `_empty_hint("暂无待处理事件")`、`:187`「暂无需要人工处理的问题」、`:272`「暂无失败收发记录」——同文件其它静态空态槽位。
- 模块头 `:7` 明确「如实渲染『暂无 / 未连接』，由 router 层负责灌入真实数据」——B3 改正文时数据灌入应走 router 层，不在 render 层造数据 [INFERENCE]。

---

## 7. 汇总：已有测试与基线失败

- **基线无失败、无 skip**：见 §5，137 passed / exit 0。
- 既有测试覆盖（按文件内容推断 [INFERENCE]，文件名与用例数为 [CODE]）：
  - `test_account_assembly.py`（14）：装配状态机（assembled/failed/skipped_reverse_ws/skipped_unsupported）、`stringify_event_ids`、`router_event_handler` 回执、ReferenceGateway 进程内回环（[FIXTURE] 级，模块 docstring 声明「非真机协议端」）。
  - `test_account_scope.py`（49）：SessionKey composite/from_composite、ScopedBudget check/peek/refund/spend、冷却与连续回复惩罚、去重、复读、prune。
  - `test_universal_connections.py`（14）：连接状态机与回执归一。
  - `test_implementation_registry.py`（37）：保守单调规则断言（implementation_registry.py:25 明确「有测试断言」）。
  - `test_implementation_probe.py`（23）：OB11/OB12 探测回放（[FIXTURE] 回放数据）。
- 未覆盖 / 风险项：
  - 真机联调全链 BLOCKED（无网关与账号，`docs/3.0/design.md:153` 同口径）[DOC]。
  - OB12 reverse_ws 多连接服务端**组合根未装配**（`docs/3.0/design.md:116`）[DOC]——reverse_ws 账号目前全部走存量路径。
  - `AccountRouter` 缺口清单（`account_scope.py:639-646` [CODE]）：主动聊天概率簇、群白名单、多条回复分段、表情包/文件组装、引战检测、记忆指令、额度用尽提示均未接入——v3.1 业务卡若依赖这些能力需先补。

---

## 8. B1/B2/W1/F1/X1 各卡「准备复用的位置」清单

> 卡片语义未在仓库文档中找到（`docs/3.1/` 尚不存在；`docs/3.0/design.md` 无 B1/B2/W1/F1/X1 编号）——以下按任务书指给我的侦察范围反推各卡用途，位置全部 [CODE]，卡片归属定义为 [INFERENCE]。

### B1（事件分发业务消费卡）

- `src/runtime/account_assembly.py:78` `EventOutCallback` —— 业务消费者回调类型定义处。
- `main.py:428` `on_event_out=router_event_handler(...)` —— 组合根注入点，一行替换为业务包装。
- `src/runtime/account_assembly.py:537-563` `router_event_handler` —— 既有包装实现，可被业务包装嵌套调用（交还原路由）。
- `src/runtime/account_assembly.py:470-493` 连接级 `on_event` —— 若需要在 parse 前拦截原始 frame（不推荐，ID 尚未归一）。
- `src/core/account_scope.py:499-528` `process_event` 入口 —— 若需在会话定位后判定。
- `src/core/account_scope.py:479-497` `session_key_for` —— 会话定位复用（external_id 一律 str）。

### B2（路由/回执消费卡）

- `src/core/account_scope.py:632-636` `_receipt()` —— 回执结构生成处（`{"ok","account_id","session_key","reply","reason"}`）。
- `src/core/account_scope.py:530-619` `_process_message` —— reason 全集（duplicate/not_summoned/cooldown/budget/empty/ai_error/send_failed…）。
- `src/runtime/account_assembly.py:543-561` —— 回执当前只转日志的地方（v3.1 要消费回执改这里或其外层）。
- `src/core/account_scope.py:94-194` `ScopedBudget` —— 一次用户消息只扣一次预算 + refund 语义，业务短路时务必保留（`check`/`refund`）。
- 对照：`src/core/message_router.py:190-209` 旧路径 process_event（默认 QQ），B2 若要统一两路需在此分流。

### W1（WebUI 会话页卡）

- `src/services/webui_render/platform_pages.py:291-300` `render_account_chats` —— 正文槽位（「暂无会话」在 `:298`）。
- `:281-287` 账号详情页会话 fieldset；`:89` `_empty_hint`。
- `:667` `__all__` 导出声明（render 函数被 router 层引用的契约面）。
- 模块头 `:7`：「如实渲染暂无/未连接，router 层灌入真实数据」——W1 的数据灌入应在 router 层。

### F1（fixture/参考网关卡）

- `tests/fixtures/reference_gateway/gateway.py`（`implementation_registry.py:256-260` 引用，[CODE] 引用）—— ReferenceGateway 进程内回环验收 fixture。
- `tests/test_account_assembly.py`（14 用例）—— 双协议回环验收既有写法（模块 docstring `[FIXTURE]`）。
- `tests/test_universal_connections.py`（14 用例）、`tests/test_implementation_probe.py`（23 用例）—— 传输/探测回放数据写法。

### X1（实现探测/能力台账卡）

- `src/adapters/implementation_probe.py:116-145` `probe()` —— 探测入口（只读、永不抛）。
- `src/adapters/implementation_registry.py:386-496` `register`/`record_probe` —— 台账写入与保守单调规则。
- `src/adapters/implementation_registry.py:499-531` `export_table` —— 台账导出（BLOCKED 标记）。
- `src/adapters/capabilities.py:108-236` 协议级描述符与 `capability_coverage`。
- `src/runtime/account_assembly.py:508-531` `_probe_runtime` —— 装配侧既有探测接线（start_all 后 best-effort，结果写 `runtime.impl_report`）。
- `src/adapters/implementation_registry.py:264-273` `known_descriptions` —— 内置文档级清单。

---

## 9. 未知项与风险

- [UNKNOWN] B1/B2/W1/F1/X1 各卡的确切需求与验收线（计划书未在仓库内，本报告按侦察范围反推，见 §8 标注）。
- [UNKNOWN] v3.1 计划是否要求「已处理／交还原路由」成为正式契约（当前代码无此返回值语义，见 §1.E 接驳点结论）。若要求，最小改动面是 `EventOutCallback` 的返回值约定 + `account_assembly.py:489` 的 await 处检查——但 `UniversalConnection._deliver_event`（`universal_connections.py:400-406`）同样忽略回调返回值，需一并决策。
- [INFERENCE] 业务消费者抛异常时事件静默丢失（装配层 `:488-491` 兜底只记日志）——v3.1 需明确「消费者故障时交还原路由」的降级策略，否则双答防护会变成漏答。
- [DOC] 真机联调全线 BLOCKED（无网关/账号），与 3.0 验收单同口径；fixture 级回环可用但 `reference-bridge` 刻意不对应任何真机实现（`implementation_registry.py:256-260`）。
- [DOC] `reverse_ws` 多账号服务端（`src/transport/ws_multi_account.py`）已交付但组合根未装配（`docs/3.0/design.md:116`）——reverse_ws 账号走存量路径，B1 若假设统一事件入口需先补接线。
- [CODE] `AccountRouter` 阶段一缺口（`account_scope.py:639-646`）：无主动聊天概率簇/白名单/多条回复分段等——B2 依赖这些能力时属新增工作而非复用。
- [CODE] `_AccountConfigView`（`account_assembly.py:253-278`）取值在首次访问后缓存（装配快照语义），运行中热改配置不生效——业务卡若需热更新需另走路。
- 风险（纪律）：本分支 `feat/3.1.0` 已叠加视觉回退基稿（c4f7372）；B3/W1 动 WebUI 前应先确认 2.19.7 基稿对 platform_pages 的具体改动范围（本次仅核对了 `render_account_chats` 槽位仍在）。
