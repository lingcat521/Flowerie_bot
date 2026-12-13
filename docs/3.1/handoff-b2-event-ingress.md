# B2 交接：业务事件接入（「已处理／交还原路由」契约）

- 日期：2026-12-06
- 分支：`feat/3.1.0`；基线（B1）HEAD：`df10e8c`
- 核对时间：**2026-12-06 01:05 +08:00**（本报告行号以提交前工作树为准）
- 性质：**实施卡**。新增 `src/runtime/business_event_ingress.py` + 组合根接线
  （main.py）+ 验收测试；未推送远端、未建 Issue。

## 1. 改动文件

| 文件 | 性质 | 说明 |
| --- | --- | --- |
| `src/runtime/business_event_ingress.py`（325 行） | 新增 | 业务事件分发器（契约层） |
| `main.py:425-468` | 改动 | 组合根：BusinessRepository 入 owned 栈 + 可注入 toggle + 分发器包装 on_event_out（仅此一段，+45 行） |
| `tests/test_business_event_ingress.py`（439 行，11 用例） | 新增 | 验收测试（[FIXTURE] ReferenceGateway 回环 + 单元断言） |

**未改动**：`AccountRouter._process_message`、`account_assembly.py`、
`message_router.py`、`src/plugins/runtime.py`、`requirements*.txt`、
`.github/workflows/*`、任何 WebUI 文件（B2 不涉及 Web UI）。

## 2. 契约签名与语义

### 2.1 分发器（组合根注入点，原 `main.py:428` 的 `on_event_out`）

```python
BusinessEventDispatcher(
    *, repo: BusinessRepository, router: AccountRouter,
    toggle: BusinessToggle,            # account_id -> bool（可注入）
    fallback: EventOutCallback,        # 原 router_event_handler（交还原路由）
    business_handler: BusinessHandler | None = None,
    plugin_manager: Any | None = None, # None 容错（纯装配测试）
)
async def dispatch(self, runtime: AccountRuntime, event: InternalEvent) -> None
```

事件流（`dispatch` 内部，永不抛）：

1. **插件总线投递**（§二.5 / b0d §2.4-4，3.0 路径此前缺失）：
   `plugin_manager.dispatch_event(event.kind, plugin_event_payload(event))`，
   try/except 隔离（模仿 `message_router.py:192-196`）；`plugin_manager=None` 跳过。
   payload 字段集**镜像** `MessageRouter._plugin_payload`（测试断言两者输出相等）。
2. **回声**（`_is_self_echo`）：`self_identity.user_id` 非空且 message 的
   `actor_id`（或 notice/request/lifecycle 的 `operator_id`）等于自身 → 只追加
   `direction="echo"` 消息行（带上游 ID 参与重放去重），**不建会话、不入收件箱、
   不走业务、不路由**（防自回复）。
3. **收件先落库**（§二.2）：`record_message(direction="inbound",
   upstream_message_id=message_id 或 event_id 兜底)` → 新消息返回 True 时
   `upsert_session`；**重放**（同 account+session+upstream_id+event_kind，
   返回 False）→ 不重复触发业务、也不再走原路由（无双答）。
4. **业务开关**：`toggle(account_id)` 抛异常 → 视为关闭（不漏答）。
   关闭 → 透传 `fallback`（旧路由能处理）。
5. **业务判定**（可注入 handler）：`business_handler(runtime, event, session_key)`
   返回 True = 已处理 → **不再走 router**（无双答）；返回 False / 抛异常 /
   handler=None → 交还原路由。
6. **异常局限本账号**：落库、开关、handler、handoff 任一步异常只记带
   `account_id` 的 `business_error` 日志并降级交还原路由（b0a §9 漏答防护）。

### 2.2 业务开关（B4 未交付的现实）

- `BUSINESS_TOGGLE_KEY = "business.enabled"`（只定义键名字符串，**不登记 schema**）。
- 组合根默认实现 `_business_toggle(main.py:443)`：
  `config_store.get("account", account_id, key)` 覆盖 > `get("global", None, key)`
  兜底；未写入（B4 登记前必然）→ **视为关闭**，显式开启才生效（`1/true/yes/on`）。
- 读取口已留好：B4 登记同一键名后无需改 B2 代码。

### 2.3 组合根注册

- `BusinessRepository(data/business.db)`——与三库同目录规则
  （`SETTINGS_DB_PATH` 的 dirname），`owned.push_async_callback(_close_owned, close)`
  随 AsyncExitStack 生命周期（模仿 main.py:167-175）。

## 3. 测试（tests/test_business_event_ingress.py）

命令与真实输出（Termux，`-n 2`）：

```
python -m pytest -q -n 2 tests/test_business_event_ingress.py tests/test_business_repository.py \
  tests/test_account_assembly.py tests/test_account_scope.py tests/test_universal_connections.py
→ 117 passed in 17.66s（exit 0）

python -m pytest -q tests/test_vertical_prototype.py      # 串行（子进程启 main.py）
→ 2 passed in 43.52s（exit 0）
```

覆盖（逐条对卡片验收线）：

| 用例 | 断言 |
| --- | --- |
| `test_gateway_ingress_records_session_and_message` | OB11 帧从 forward_ws 进站 → 装配 → `get_session` 返回（external_id 为字符串 `"556677"`、state=open）→ 消息行 inbound |
| `test_business_off_delegates_to_legacy_router` | toggle=False → 透传原路由：假 AI 回复到达网关（send_group_msg） |
| `test_business_on_no_double_answer` | toggle=True + handler=True → handler 收到事件（session_key.external_id 字符串），**ai.calls==0 且无出站**（精确无双答） |
| `test_self_echo_updates_receipt_only` | actor==self → echo 消息行落库；无会话行；会话消息只剩 echo 行；handler/AI/出站均为零 |
| `test_business_handler_failure_degrades_to_legacy_router` | handler 抛异常 → 旧路由仍回复 + caplog 含 `business_handler_failed` 与 `acc_qq_demo` |
| `test_toggle_failure_degrades_to_legacy_router` | toggle 抛异常 → 旧路由仍回复 |
| `test_replayed_event_not_retriggered` | 同帧投两次 → `record_message` 直调返 False、消息行仅 1 条、ai.calls==1、出站仅 1 条 |
| `test_plugin_bus_receives_3x_account_events` | 假 manager：`dispatch_event("message", payload)` 被调，字段（stringify 后 group_id="556677"）正确；回复仍发出 |
| `test_plugin_bus_failure_isolated` | manager 抛异常 → 主链路照常（落库 + 回复） |
| `test_plugin_event_payload_mirrors_message_router_fields` | 单元：与 `MessageRouter._plugin_payload` 输出全等 |
| `test_business_toggle_key_constant_is_string` | 开关键名常量为字符串（B4 待登记） |

质量门：`ruff check` 零告警（新文件）；新文件 `ruff format --check` 通过；
新模块 325 行 ≤700。**注意**：`main.py` 在基线 HEAD 即不满足
`ruff format --check`（全量格式化会产生大量与 B2 无关的 diff，违背共享工作树
纪律，故未执行；本卡新增行本身无新 format 告警，`ruff check main.py` 零告警）。

## 4. 证据等级与未验证项

- [FIXTURE] 网关回环：ReferenceGateway（非真机协议端），OB11 forward_ws 路径。
- [CODE] 契约实现；[DOC] 计划书 §二.2/§二.5 与 b0a/b0d 交接。
- **未验证**：
  1. 真机联调（无网关/账号）——BLOCKED BY EXTERNAL DEPENDENCY，与 3.0 验收单同口径；
  2. reverse_ws / http_webhook 账号路径的分发器行为（装配层跳过 reverse_ws；
     http_webhook 事件经同一 `on_event_out`，契约相同但未单独回环验收）；
  3. OB12/milky 协议的 echo 判定（OB12 self 来自事件段，逻辑同构，未单独回环）；
  4. 真实 PluginManager（`PluginManager.dispatch_event` 需插件运行时初始化，
     测试用假 manager；组合根注入的是真 manager，其权限/子进程隔离逻辑未在本卡重测）；
  5. `business.db` 在多进程/只读介质的降级（B1 已覆盖 WAL，本卡未重测）。

## 5. B3 的最小下一步

1. 组合根把发送三态透传给业务层（b0a §2.4 / b0d §4.3 的最小改动口径）：
   `_process_message` 出站记账处 / `AccountScopeSender` 回执不要把 async 塌缩成
   bool，业务侧用 `upsert_operation(status=accepted|failed|unknown,
   upstream_message_id=...)` 落操作记录——B2 已把事件入口和收件箱接通，
   B3 只需在「回复发出」这一个点接线。
2. 会话页正文槽 `render_account_chats`（platform_pages.py:291-300）接
   `list_sessions_by_account` / `list_messages`——B1 的分页游标已就绪。
3. 3.0 路径插件 payload 与 2.x 的字段同步责任（本卡镜像了 `_plugin_payload`，
   字段增删需两边同步，已在 `plugin_event_payload` docstring 标注）。
