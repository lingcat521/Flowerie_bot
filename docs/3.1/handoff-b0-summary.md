# B0 基线侦察 — 总交接（lead 汇总）

- 分支：`feat/3.1.0`；基稿 commit `c4f7372`（2.19.7 视觉回退包）
- 四路子报告：`handoff-b0a-event.md`（事件/装配）、`handoff-b0b-webui.md`（WEBui 接线）、`handoff-b0c-config-x.md`（配置/凭据/X 栈）、`handoff-b0d-plugin-storage.md`（插件链路/存储/生命周期）
- 基线测试合计：137 + 120 + 156 + 52 = **465 passed，0 fail / 0 skip**（四路实跑，命令与输出见各报告）
- 本仓库为多 wave 共享工作树，行号以各报告标注的核对 HEAD 为准

## 关键接缝（v3.1 实施的挂载点）

| 接缝 | 位置 | 现状 | v3.1 动作 |
| --- | --- | --- | --- |
| 生产回调分派 | `EventOutCallback`（account_assembly.py:78），注入点 main.py:428 | 回调返回值被忽略（:489） | B2 新增「已处理／交还原路由」契约 |
| AI 调用闸门 | `_scoped_ai_call`（main.py:408-423） | 直连 chat_once，单次尝试 | W1 在此处包策略层；**不要**改 `AccountRouter._process_message` |
| 发送三态 | `parse_onebot_response`（onebot_response.py:24-44）分得清 ok/async/failed | bool 表面层把 async 塌缩成 True（sender.py:153、account_assembly.py:213） | B3 最小改动：透传 async 位 + message_id |
| 会话页正文槽 | `render_account_chats`（platform_pages.py:291-300，TODO :295、「暂无会话」:298） | 静态占位 | B3 接真实查询；正文渲染器 appearance-盲，外观在壳层 `platform_router._page()`（:111-135）注入 |
| 业务表建表 | 无 schema 版本机制（全仓库 `PRAGMA user_version` 零命中）；模仿对象 `app_deploy_state.py`（DDL :55-99、建库 :255-263、BEGIN IMMEDIATE 事务 :266-277、幂等 upsert :288-309） | 全仓库 `CREATE TABLE IF NOT EXISTS` 风格 | B1 只加新表不改既有表；**必须补 WAL**（模仿 AccountRepository:118-125，app_deploy_state 未设） |
| 账号级配置键 | `_key()` 工厂强制 global（schema.py:48-72）；账号级非继承键照 `x_binding.py:87-99` 的 `ConfigKey` + `register_keys` 运行时登记 | 未登记键直接写抛 KeyError | B4 双模式登记 |
| 凭据隔离 | `credential_refs` 无 account_id 列；ref 命名约定（`x:{aid}:access_token`）+ ref_id 落 connection_params | FileVault 非加密（信任模型同 .env） | X1/W1 沿用命名约定 |
| 用户偏好 | `webui_prefs` 表无 user 列（settings_repository.py:58-62），外观是进程级全局单份 | `_get_prefs/_set_pref/_panel_appearance` 三处入口 + 两个调用方（app_router、platform_router:132） | L2 加 subject 维度并同步四入口 |
| 3.0 账号事件入插件总线 | `router_event_handler`（account_assembly.py:543-561）/`_make_on_event` **无** `dispatch_event` 调用 | 3.0 账号事件不进插件总线 | B2 补一行（模仿 message_router.py:192-196），保 §二.5 插件链路 |
| 轮询任务 | `BackgroundTaskManager`（task_manager.py）进程级，不支持 per-account 取消；X poller 是纯库、main.py 零接线 | stop_event 协作式机制现成（x_poller.py:236-263） | X2 自建 per-account 注册表或 `AccountRuntime` 持 stop_event |
| 反向 WS | `MultiAccountWSServer`（ws_multi_account.py，700 行）已完整实现，main.py 零引用；装配器显式 skip reverse_ws（account_assembly.py:376） | 8 项接入先决条件见 b0d §5.3 | B5 逐项接入 |

## X 栈缺口清单（X1-X4 必读）

1. **main.py 对 X 栈零接线**（grep 确认）——X1 不只是「接」，要在组合根新建装配
2. **state/verifier 无会话存储、无一次性消费**（x_oauth.py:177-179 明说交给集成阶段）——X1 自建
3. `MentionsStore`（4 方法）/`PostsStore`（5 方法）只有内存实现——X2 写 SQLite 实现直接注入（duck-typing，协议允许 sync/async），**不动原子模块**
4. `PostsStore` 协议缺 `list_publish`（x_poller.py:362-364 已登记缺口）；`XPublishWorkflow.list_pending` 依赖进程内存视图（x_poller.py:377）
5. `XRateLimiter` 纯内存（x_rate.py:10、56）——跨重启暂停需新建持久层
6. 发布状态枚举是 `sent/failed/pending_receipt`（x_posts.py:38-44）——**不是**任务卡措辞的 pending/unknown，以代码为准；`XPublishWorkflow` 在 **x_poller.py:352-447**（不是 x_workflow.py）
7. `x_oauth._invalid` 是进程内 set（重启丢失，x_oauth.py:51-52）——X1 重绑恢复要处理

## 风格包核对结论（§4.1）

8 类符号全部在位且语义一致（b0b 逐符号核对 [CODE]）：`render_platform_page`、`render_platform_nav_html`、`WORKSPACE_PRESENTATION`/`workspace_page_kind`、`templates/panel.html`（15 占位变量）、`theme.py`、`background.py`、`graphics.py`、`panel.css`（768px :323-325 / 1024px :347-360 / `.pglass` :69-71）。组件 `.group`/`.row`/`.btn`/`.badge`/`.hint`/`.mcp-card` 全部既有，业务卡不引入新 CSS。真实浏览器视觉**未验**（本机无 Chromium）→ 三端对照记「视觉待验」。

## 实施顺序决策（按计划书 §六）

```
B0 ✅ → L0（进行中）→ L1 → B1 → B2 → B3 → B4 → W1 → W2
                                     →（B1 完成后并行）B5 预研
L2 可在 L1 后独立完成
之后：B5/W3 → I/F/X → U1/U2 → L3-L6 → R1-R3
```

首条可验证业务里程碑（计划书 §六）：**从模拟网关收一条微信消息 → 网页接管 → 回复**，验证公共设计。

## 纪律提醒（全 wave 生效）

- Web UI 严格 v2.19.7 风格：接线仅限用现有视觉语言表达新业务；新增视觉规则须维护者明确同意（§4.2）
- 所有界面文案走语言资源（L1 提供唯一文案入口后强制）
- 不 FAKE PASS；UNKNOWN 不准无证据升级；真机项标 BLOCKED BY EXTERNAL DEPENDENCY
- 禁改 `src/plugins/runtime.py`、`requirements*.txt`、`.github/workflows/*`
- 新模块 ≤700 行；ruff 零告警；新功能必须带失败用例
- 只提交不推送；未经授权不建 Issue
