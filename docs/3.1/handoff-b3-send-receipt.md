# B3 发送与收件页 — 后端半边交接（发送三态透传 + 发件记录落库）

- 分支：`feat/3.1.0`；基线 commit（B2 提交）：`f817219d5a2946e44c601016bf17f91b43b7edd8`
- 核对时间：**2026-12-06 01:55 +08:00**（行号以本文档对应提交为准）
- 证据等级：[CODE] 契约实现 + tests/test_business_outbox.py；回环全程
  ReferenceGateway 进程内夹具（[FIXTURE]），**未做真机联调**。
- 范围：**仅后端半边**。Web UI 正文页部分不做（计划书 §六：UI 卡以 L1 为前置，
  L1 尚在运行）。组合根接线留给 B3-UI 半边（签名见 §6）。

## 1. 改动文件与符号

| 文件 | 性质 | 符号 |
| --- | --- | --- |
| `src/runtime/account_assembly.py` | 共享树，**只加不改**（既有 `send_group`/`send_private` bool 语义逐例保持） | `AccountSendReceipt`（dataclass，:177）、`_MESSAGE_ID_KEYS`、`_ASYNC_ERROR_MARKERS`（:173）、`_extract_message_id`（:215）、`_is_async_error`（:226）、`_receipt_from_result`（:233）、`AccountScopeSender.send_group_receipt/send_private_receipt`（:299/:303）、`_send_receipt`（:307，替换原 `_send`，私有方法无外部调用方） |
| `src/repositories/business_repository.py` | B1 仓库，**只加新方法 + 向后兼容新 kwarg** | `claim_operation`（:661，`INSERT ... ON CONFLICT DO NOTHING` 原子认领）、`list_operations_by_account`（:709，账号级操作记录查询）、`update_operation_status(..., expected_status=None)`（:632，可选条件更新/CAS 守卫；不给时既有无条件语义不变） |
| `src/runtime/business_outbox.py` | **新文件**，256 行（≤700 硬门禁） | `BusinessOutbox.send`（:120）、`list_pending`（:212）、`confirm_delivered`（:226）、`mark_failed`（:243）、`OutboxSendResult`（:94） |
| `tests/test_business_outbox.py` | **新文件**，12 用例 | 回环 / 双击（并发+串行）/ async+重启 / 明确失败 / bool 兼容 / 回执规范形态单元 / 仓储原子认领与 CAS 守卫 |

未改：`main.py`、`business_event_ingress.py`、`transports.py`、`AccountRouter._process_message`、插件运行时、requirements、workflow。

## 2. 三态透传的精确落点

**落点选择**：`AccountScopeSender`（account_assembly.py:159-311）增加结构化方法，
既有 bool 方法保留为薄包装——与 b0d §4.3 的「最小改动」建议一致。

- 回执数据结构：`AccountSendReceipt(ok, async_pending, message_id, error)`
  （account_assembly.py:177）；`.state` 属性输出严格三态
  `accepted | failed | unknown`，与 `OPERATION_STATUSES` 逐字对齐。
- 三态判定（`_receipt_from_result`，:233）：
  - `ok + message_id` → `accepted`；`ok` 但**无** message_id → `unknown`
    （「无 message_id 的受理不能声称成功」，§二.3）；
  - 明确失败（`ok=False`，非 async）→ `failed`；
  - `async_pending`（OneBot async，retcode=1）→ 一律 `unknown`。
- ⚠️ **关键发现（诚实登记，[CODE]）**：3.0 出站链路的 WS/HTTP 传输用
  `_onebot_response_reader`（transports.py:59-64）**不**用
  `parse_onebot_response`，OneBot async 帧被压平成
  `{"ok": False, "error": "retcode=1 status=async"}`——async 位在传输层就丢了
  （b0d §4.1 表格里「AccountScopeSender 从 result["ok"] 塌缩」的真实上游原因）。
  本轮按「不改共享文件既有行为」纪律**不动 transports.py**，而是在
  `_is_async_error`（:226）按该阅读器的错误签名（`retcode=1` 与 `async` 同时
  出现）把 async 从「明确失败」还原成「结果未知」。`_receipt_from_result` 同时
  接受规范形态（`{"ok": True, "async": True, "data": None}`）——传输层未来切换到
  `parse_onebot_response` 时无需改本模块。
  **根因修复建议（后续 wave）**：让 transports.py 的响应阅读器复用
  `parse_onebot_response` 并在 `request()` 返回里保留 async 位（需要改共享文件
  既有行为，须单独评估对 2.x Sender/探测链路的影响）。
- `message_id` 提取兼容 OB11/OB12 的 `data.message_id` 与 Milky 的
  `data.message_seq`（与 sender.py:198-207 `send_msg_raw` 同一口径），统一 `str()`。
- bool API 兼容（`as_bool()`，:204）：真实管线里 async 本就被压平成 `ok=False`
  （旧 bool 返 False），故既有调用方逐例一致；规范形态下旧 bool 会把 async 误判
  成成功，`as_bool` 显式纠正（塌缩修复点）。既有测试零退化（§4）。

## 3. 发件记录落库与原子认领

- 出站发送点（`BusinessOutbox.send`，business_outbox.py:120）：
  1. `claim_operation` 先以 `operation_key` 主键唯一约束 `INSERT ... ON CONFLICT
     DO NOTHING` 抢占——**双击/并发重放只有一个调用拿到发送权**；认领失败方
     读回既有记录且**不重发**（`OutboxSendResult.sent=False`）；
  2. 沿 `runtime.sender` 出站（group/private 按 `session_key.conversation_type`
     分流），回执三态回写 `update_operation_status(status=receipt.state,
     upstream_message_id=...)`；
  3. 发送异常（请求可能已发出）记 `unknown`，**不盲重发**（§二.3）。
- DB 内绑定：`operation_key`（唯一约束）/ `account_id` / `session_key` /
  `draft_version` / `target` 全部落 `business_operations`。
  `draft_version` 本轮由调用方给定（B3-UI 表单层接表单后维护，编辑重发 +1 且须
  重新确认——`claim` 与 `update_operation_status` 已提供所需的唯一约束与条件更新）。
- 重启待核对：async/异常记录为 `unknown` → `list_pending(account_id)` 查询；
  `confirm_delivered(key, upstream_message_id)` 凭远端证据补记为 accepted
  （`expected_status="unknown"` 守卫：补记只能 `unknown → accepted` 一次，
  已闭环/已失败的记录不可覆盖）；`mark_failed(key, detail)` 同理。
  **本轮不实现自动重发**——任何重发必须换键或递增 draft_version 重新认领。

## 4. 测试（真实输出）

```
$ python -m pytest -q -n 2 tests/test_business_outbox.py
12 passed in 5.69s     # 连跑 5 轮 12 passed（早期版本在 -n 2 下有 flake，
                       # 根因是等待条件只等「记录存在」、回执尚未落库就断言；
                       # 已改为等到最终状态/handler 完成信号）

$ python -m pytest -q -n 2 tests/test_business_repository.py \
    tests/test_business_event_ingress.py tests/test_account_assembly.py
54 passed in 12.17s

$ python -m pytest -q -n 2 tests/test_account_scope.py \
    tests/test_vertical_prototype.py tests/test_universal_connections.py
65 passed in 44.70s

$ ruff check src/runtime/business_outbox.py src/runtime/account_assembly.py \
    src/repositories/business_repository.py tests/test_business_outbox.py
All checks passed!
$ ruff format --check src/runtime/business_outbox.py tests/test_business_outbox.py
2 files already formatted
```

必须证明（§二.3 后半边）逐条覆盖：

| 证明 | 用例 | 结果 |
| --- | --- | --- |
| 回环 accepted + message_id | `test_send_records_accepted_with_upstream_message_id` | 网关收到 send_group_msg；记录 `accepted` + `upstream_message_id="1000001"` |
| 双击只一份记录、只一条出站 | `test_double_submit_records_once_and_sends_once`（并发 gather）+ `test_duplicate_submit_after_completion_does_not_resend`（串行） | `gateway.sent_messages` 长度 1；`list_operations_by_account` 长度 1；二次提交 `sent=False` |
| 写后超时/重启进待核对 | `test_async_response_records_unknown_and_no_resend` + `test_restart_keeps_unknown_and_can_confirm_with_evidence` | async → `unknown` + 无重发；新仓储读同一 db 记录仍在仍 unknown；`confirm_delivered("…", "2000042")` → accepted 带上游 id；二次补记被守卫拒绝 |
| 明确失败 | `test_failed_response_records_failed_and_no_resend` | `failed` + detail=`retcode=10001 status=failed`；再提交不重发 |
| bool API 不退化 | `test_bool_api_still_matches_legacy_semantics` + 既有 account_assembly 测试 | 成功 True / 失败 False；54+65 既有测试全过 |

⚠️ 测试纪律说明：`_ScriptedGateway` 在**网关侧**编排回执三态（发真实 OB11 async/
failed 信封），async 帧经真实 WS 传输链路（含 `_onebot_response_reader` 压平）
到达发送器——不是在接收侧 mock 三态。失败帧的 `msg` 字段被传输层阅读器丢弃
（错误串只保留 `retcode=… status=…`），detail 断言按真实行为写。

## 5. 未验证项

1. **真机网关 async 语义** [BLOCKED BY EXTERNAL DEPENDENCY]——OneBot async
   （retcode=1）的真实平台行为（何时回 async、是否随后补推事件）未在真机验证。
2. **transports.py 响应阅读器根因未修**（§2）——async 位靠错误签名还原，是该
   管线下的权宜；切到 `parse_onebot_response` 需另开卡评估共享影响。
3. **组合根未接线**——`BusinessOutbox` 是纯库；装配（复用 B2 的
   `_business_repository`）与表单 handler 属 B3-UI 半边（§6 给签名）。
4. **出站消息行未落 `business_messages`（direction="outbound"）**——B1 预留方向；
   本轮只落操作记录。B3-UI 若要在会话视图显示已发回复需另接，注意与 B2 回声
   契约的唯一约束交互（outbound 行带 upstream id 会让同 id 的 echo 落库被判重放）。
5. OB12/Milky 协议的 receipt 路径只经单元覆盖（`_receipt_from_result` 规范形态
   + message_seq）；回环测试均为 OB11。

## 6. B3-UI 半边的最小下一步

1. **组合根装配**（main.py，B2 装配块之后）：

   ```python
   from src.runtime.business_outbox import BusinessOutbox
   _business_outbox = BusinessOutbox(_business_repository)  # 复用 B2 已建的 repo
   ```

2. **表单 handler**（注入 `BusinessEventDispatcher(business_handler=...)`）：

   ```python
   async def _form_handler(runtime, event, session_key) -> bool:
       result = await _business_outbox.send(
           runtime,          # AccountRuntime（出站走 runtime.sender）
           session_key,      # SessionKey（DB 内绑定账号+会话）
           reply_text,       # 表单正文
           operation_key=form_operation_key,   # 表单层幂等键（建议 f"reply:{session_key}|{event.message_id}"）
           target=str(event.message_id or ""), # 被回复的上游消息 id
           draft_version=form_version,         # 表单草稿版本；编辑重发 +1 且须重新确认
       )
       return True  # 已处理：无论 accepted/failed/unknown，发送都已记账（无双答）
   ```

3. **待核对页**（X3 重启恢复同用）：

   ```python
   outbox.list_pending(account_id) -> list[BusinessOperationRecord]   # unknown 记录
   outbox.list_operations(account_id) -> list[BusinessOperationRecord]  # 全部三态
   outbox.confirm_delivered(operation_key, upstream_message_id) -> bool  # 凭证据补记
   outbox.mark_failed(operation_key, detail="") -> bool
   outbox.get(operation_key) -> Optional[BusinessOperationRecord]
   ```

4. UI 侧注意：`OutboxSendResult.sent=False` 即「重复提交被拦截，未重发」——
   页面应提示「该回复已提交过」而非「发送失败」；`status="unknown"` 应显示
   「上游已受理，待核对」，不要显示「已发送」。
