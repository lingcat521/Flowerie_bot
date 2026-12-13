# 3.1.0 Bug 排查与修复 · 第 02 批

基线：本地 `d7aaa40`（上一批续接包）。本轮代码审查覆盖身份键、正反向 WS 发送、业务出站/回执、账号会话页面、记忆保留事务；并运行项目全量回归、架构/协议/ReDoS 门禁及验收脚本。不推送远端，不调用真实账号。

## 已修复的 10 类问题 [CODE / FIXTURE]

| 编号 | 问题与实际影响 | 修复 | 回归证据 |
| --- | --- | --- | --- |
| B01 | SessionKey 允许分隔符进入账号/外部 ID，序列化后可与另一会话别名；非字符串 ID 也会混成同一字符串键 | 拒绝空值、非字符串、保留分隔符；scope_extra 继续允许分隔符并保持往返 | test_session_components_cannot_alias_another_key |
| B02 | 发送器不验证 SessionKey 的账号和类型，可能从错误账号或使用错误的群/私聊动作出站 | 出站前验证 owner/type，明确失败且零网关调用 | test_sender_rejects_wrong_account_and_wrong_conversation_type |
| B03 | Outbox 接受与目标会话不同账号的 runtime，落库归属与实际出站账号错配 | 认领前校验账号，拒绝并且不留伪发件记录 | test_outbox_rejects_runtime_account_mismatch |
| B04 | 操作键碰撞时会直接读回其他账号/会话的记录，或把不同草稿版本误作同一请求 | 核对账号、会话、目标与版本；不一致拒绝，Web 路径返回 409 | test_duplicate_operation_cannot_return_foreign_account_record |
| B05 | 人工补记/标失败只看 operation_key，未把 URL 账号与记录归属绑定 | 服务层接受并核验 account_id，两个真实 POST 路由传入当前账号 | test_pending_write_cannot_cross_account_url（confirm / mark-failed） |
| B06 | 网络等待期间人工补记成功，迟到回执又无条件覆盖终态 | 所有自动回写增加 expected_status=unknown 的 CAS | test_delayed_receipt_cannot_overwrite_manual_resolution |
| B07 | 保留策略逐条删除后才写周期标记，数据库故障会半清理；不同连接可重复认领同一周期 | SQLite 立即事务/嵌套保存点；PostgreSQL 单连接事务与表级写锁；资格、删除和标记同事务 | test_retention_rolls_back_partial_delete / test_two_connections_clean_same_slot_only_once |
| B08 | 账号停用后，缓存的已装配发送器仍能发消息 | 每次出站从账号仓储重查状态，失效/删除/读取异常均拒绝；正向与反向 WS 都接线 | test_cached_sender_rechecks_disabled_account_before_dispatch / test_production_assembled_sender_stops_after_account_disabled |
| B09 | URL 可伪造 accepted/上游 ID；错误详情还进入跳转 URL 的浏览历史 | 成功/失败/未知回执读取数据库并校验账号会话；跳转不再携带上游 ID 和错误详情 | test_receipt_query_cannot_forge_sent_result |
| B10 | 回复成功后的新表单仍使用已消耗操作键，正常发送下一条回复被当成重复提交 | 新渲染表单使用新键；原提交表单双击继续用旧键拦重；空表单等未认领键仍可复用 | test_each_new_reply_form_gets_fresh_operation_key / 原双击测试 |

业务出站不把 channel/temp 盲映射为 group；这些类型缺少匹配发送动作时明确拒绝。本轮没有把缺失的适配功能冒充为已支持。

## 修复前后证据

在独立 worktree `d7aaa40` 放入本轮新增回归：`before-all.txt` 中 **13 failed / 26 passed**。另外 `new-reply-before.txt` 复现连续回复缺陷，`disabled-before.txt` 从真实 AccountRuntimeAssembler + 本机网关复现停用后仍发出消息。回归全部使用本地 SQLite 和 loopback 网关，不涉及真实联系人。

最终结果见本目录 `bugfix-02-evidence/`。各测试组有交集，不能相加作为总测试数。中间修复过程的失败与最终结果分开保留。

## 验证条件与限制

- Python 3.14.10；真实 Go 1.24.4。插件运行时测试独立串行，端到端跳过项保留原环境原因。
- 最终验收在独立副本执行；为并发实例避让，仅该副本的 main HTTP / 组件 HTTP / WS 端口分别映射到 18180 / 18181 / 18182，交付源码验收脚本保持原默认端口。
- 最终验收的 pytest 使用 `PYTEST_ADDOPTS='-n 2 --ignore=tests/e2e --ignore=tests/test_plugin_runtime.py'`，被拆出的两组另外执行并附原始日志。
- 未修改 `src/plugins/runtime.py`、依赖清单或 GitHub 工作流；未改外观 CSS 或图形。
- PostgreSQL 的事务实现经代码审查，缺少真实 PostgreSQL 服务验证；不能标作实机通过。
- 此次全量回归通过不等于“没有其他 Bug”，也不代表 3.1.0 尚未完成的四业务、翻译和真机验收已经交付。原缺口台账继续保留。

## 最终验证结果

- 独立验收脚本：**37/37**；内部最终全量 pytest：**3794 passed / 119 skipped / 1 xpassed / 0 failed**，198.17 秒。见 final-acceptance.txt。
- 串行插件运行时：**13 passed**；E2E：**6 passed / 17 skipped**，缺浏览器产物及 javac/rustc 等的理由见 e2e.txt。
- 出站、事务、真实会话页面等定向回归：**53 passed**，见 after-all.txt。
- 账号装配/正反向 WS/出站/保留策略定向回归：**51 passed**，见 transport.txt。
- 架构/协议/ReDoS/核心行数门禁：**20 passed**；Ruff、compileall 与 diff --check 通过。
- 执行初期有一次并发验收端口冲突和中断。保留 final-acceptance-raw.txt；成功进程退出码为 0，final-acceptance.txt 截取成功进程从首行到首个 37/37 汇总的连续输出，排除文件尾部来自先前中断进程的残留，不更改测试结果。
