> 已续接一批修复，详见 [CONTINUATION-01.md](CONTINUATION-01.md)。下文为上传时的历史盘点，未作为全量完成声明。

# Flowerie v3.1.0 — 交接状态盘点（含未完成项）

生成时间：2026-12-07（北京时间）
仓库：`/storage/emulated/0/Flowerie_bot`，分支 **`feat/3.1.0`**，HEAD **`a781217`**
基稿：`feat/3.0.0@1154192` + 2.19.7 视觉回退包（zip sha256 `f451c5f3…dce82`，落盘 commit `c4f7372`）
**推送状态：未推送远端**（维护者要求只本地提交）。

---

## 一、已提交的卡（12 个 commit，代码在库里）

| 卡 | commit | 交付内容 | 测试证据 |
| --- | --- | --- | --- |
| 基稿 | `c4f7372` | 2.19.7 视觉回退包落地（10 改动 + 2 新增，零删除） | WebUI 4 套件 120 passed |
| B0 侦察 | `a4bd753`/`4c86f86`/`aec3b86`/`3539596`/`6c87f2f` | 四路交接 + 总表（事件链/WebUI/配置X栈/插件存储） | 四路基线 137+120+156+52 passed |
| B1 收件存储 | `df10e8c` | `business_repository.py`：会话/消息/操作记录三表 + WAL + CAS 认领 + 翻页 | 29 passed |
| B2 事件接入 | `f817219` | `business_event_ingress.py`：「已处理／交还原路由」契约 + 插件总线补齐 + echo | 11 passed |
| B3 发送后端 | `9d78b6d` | 三态透传 `AccountSendReceipt` + `business_outbox.py` 原子认领 | 12 passed |
| B4 配置后端 | `4e3c300` | `business.*` 五键 + `business_config.py` effective_report + prune | 19 passed |
| B5a 反向 WS | `a781217` | `ws_multi_production.py`：MultiAccountWSServer 接入生产生命周期、双账号回环 | 9 passed |
| L0 文案盘点 | `bc6d335` | ~870 键清单 + 17 份简中参照快照 | 120 passed |
| L1 i18n 核心 | `8a13f99` | `src/services/i18n/` 7 模块：PO 解析/协商/复数/格式化/上下文/检查 | 116 passed |
| L1 门禁修复 | `06174bb` | 三条 i18n 正则摊平，过 ReDoS 门禁 | 124 passed |
| L2 语言抽屉 | `7e3e181` | 外观页语言与地区抽屉 + 用户偏好 subject 隔离 + 303 即时切换 | 14 passed |

HEAD 隔离复验：见本文末「基线验证」。

---

## 二、未完成：**工作树里有 3 个 wave 的半成品（未提交，13 个测试红）**

三个子代理在眠窗中连续挂掉（每次都在长任务中途被宿主挂起），代码留在工作树里但没提交、没跑绿。**这是当前最需要接手的地方。**

### 2.1 mem-versioning —— 记忆版本化（维护者直接下达的产品需求，完成度约 70%）

**已在工作树改好（未提交）**：
- `src/repositories/base.py`：`MemoryNote` 加 `attribute`/`status`；协议加 `list_current_notes`/`expire_note`/`list_attribute_history`
- `src/repositories/sqlite_repository.py`：memory 表幂等加列（attribute/status）+ 索引 + 新方法；**memory_kv 加 `written_at` + `memory_kv_history` 表**（旧值入历史）
- `src/repositories/postgres_memory_repository.py`：功能对等
- `src/services/memory_manager.py`：`append_memory_text` 重写为**版本链写入**（同属性不同值 → 旧标 expired，不删除）；**已删除 85% 相似度去重与矛盾删除逻辑**；`get_memory_context` 只取 current
- `src/services/profile_manager.py`：画像 sections 版本化（旧 section 标过期而非丢弃）
- `src/services/prompt_builder.py`：LLM 记忆指令第 6 条改为新口径
- `src/config_store/schema.py`：我（lead）刚补的 5 个清理配置键（见下）

**还差**：
1. **旧测试没改**：`tests/test_memory_manager.py` 4 个用例仍断言旧语义（期望"高相似度被跳过、只留 1 条"），现在实际留 2 条（1 current + 1 expired）→ 需按新语义重写（高相似但不同值 = 两个版本、旧的 expired、context 只含新的）
2. **清理逻辑没实现**：配置键已登记但 `MemoryManager` 还没有按开关/上限/周期执行清理的代码（要求：开关关=不清理；开=达 max_notes 后按 period（daily/monthly/yearly）+ cleanup_time 到点执行；**只清 expired 优先、current 最后**；只在单 (user_id, group_id) 维度）
3. **main.py 未接线**：`MemoryManager(...)` 构造处（main.py:209）需读上述配置并传入
4. `docs/3.1/memory-versioning.md` 设计文档未写

**已登记的配置键**（`src/config_store/schema.py` BUILTIN_KEYS 末尾，本次会话刚加，未提交）：
```
memory.cleanup_enabled     bool   默认 False（永久保留）
memory.cleanup_max_notes   int    默认 50   （触发上限）
memory.cleanup_keep        int    默认 25   （保留条数）
memory.cleanup_period      enum   daily|monthly|yearly  默认 monthly
memory.cleanup_time        str    "03:00"（HH:MM，已加 ReDoS 安全正则校验）
```

### 2.2 b3ui-chats-page —— B3 UI 半边（会话页 + 回复表单，完成度约 85%）

**已在工作树改好（未提交）**：`platform_pages.py`/`platform_router.py`/`platform_services.py` 正文接线、新模块 `src/services/webui_render/chats_panel.py`、资源命名空间 `locales/inbox/`、`tests/test_webui_chats.py`（大部分用例通过）

**还差 1 个失败**：`test_async_receipt_pending_and_survives_restart` —— 页面渲染出 `{{shell_footer}}` 未替换占位符。**根因是跨 wave 集成断裂**：L3a 把模板占位符改成 `{{shell_footer}}`，B3-UI 的新渲染路径没有喂这个变量。修法：在 chats 页渲染路径补 `shell_footer`（走 `request_tr`），或让 `render_platform_page` 统一兜底。

### 2.3 l3a-shell-nav —— L3a 壳层/导航迁移（完成度约 80%）

**已在工作树改好（未提交）**：`pages.py`（_PAGES/_NAV_GROUPS 迁移）、`platform_nav.py`、`workspace_style.py`（16 条 eyebrow）、`graphics.py`（图标 aria）、5 个模板、`i18n_runtime.py` 新增 `request_tr()` 注入点；资源命名空间已建：`locales/{auth,nav,page,shell,status,workspace,plugin}/`（各 4 个 P0 语言）

**还差**：`tests/test_i18n_l3_shell.py` 没写（该卡要求的测试：资源值驱动断言、缺键回退、无翻译器兼容、`check_resources(['zh-CN'])` 零错误）；`{{shell_footer}}` 与 B3-UI 的集成点要统一。

---

## 三、完全未开工的卡（计划书 §三/§四/§五/§六）

| 域 | 未开工卡 | 依赖/备注 |
| --- | --- | --- |
| 微信 | **W2 接管与恢复**、**W3 端差异** | W2 依赖 W1（W1 后端也在工作树里未提交） |
| 微信 | **W1 UI 半边**（账号页从已收会话选允许范围） | 后端在工作树里 |
| IG | **I1 收件箱**、**I2 拟稿与回复**、**I3 适配实测** | 依赖 B2/B3/B4（已提交） |
| 飞书 | **F1 定向问答**、**F2 群资料**、**F3 纪要草稿与发布** | 依赖 B2/B3/B4 |
| X | **X1 账号授权**、**X2 持久化与启动**、**X3 人工发帖**、**X4 运营状态** | 侦察已明确：main.py 对 X 栈**零接线**、state 无一次性消费、Mentions/PostsStore 只有内存实现、限流暂停不持久 |
| 多实现 | **B5b 实现台账**（同平台两实现、不支持引用时文本可用） | 依赖 B5a（已提交） |
| 配置 UI | **B4 UI 半边**（账号设置页逐键渲染 effective_report） | 接口已就绪 |
| WebUI 整合 | **U1 页面整合登记**、**U2 三端对照** | 本机**无浏览器二进制** → 只能"视觉待验" |
| i18n | **L3b**（3.0 平台工作区页迁移）、**L3c**（旧功能页迁移）、**L4 插件资源生命周期**、**L5 20 语言翻译交付**、**L6 自动化门禁+浏览器验收** | L1/L2 已就绪；**P1-P3 十六语言当前是空占位，`check_resources` 会恒报 336 error**（按设计，属 L5 交付范围） |
| 发布 | **R1 自动化验收**、**R2 真实账号验收**、**R3 升级与恢复** | R2 无凭据/无真机 → 只能"模拟通过／真机待验" |

---

## 四、接手须知（硬约束，来自维护者验收标准）

1. **CI 三项全绿才算完成**（CI / Acceptance / Build）——需要 push 授权后确认
2. 本地必过：`ruff check .` 零告警、`python3 -m compileall -q src/ main.py`、架构门禁 `tests/test_web_ui_persona_knowledge.py`（web_ui.py ≤460、assets ≤120、ai_client ≤430、config_service ≤700、message_router ≤650）、全量测试 `pytest -n 2 --ignore=tests/e2e`
3. 绝不 FAKE PASS；`BLOCKED` 照实写；证据等级 `[CODE]/[DOC]/[FIXTURE]/[MVP]/[INFERENCE]/[UNKNOWN]`
4. 禁改 `src/plugins/runtime.py`、`requirements*.txt`、`.github/workflows/*`
5. Web UI 严格 v2.19.7 风格，不得擅自改视觉；所有文案走语言资源
6. `web_ui.py` 已 456/460，新增逻辑必须外置
7. 环境：Termux，`/storage/emulated` noexec；`pytest -n 2`（-n 4 会被 kill）；`test_plugin_runtime.py` 必须串行

## 五、建议的接手顺序

1. 先把工作树里 3 个半成品收干净（2.1 → 2.2/2.3），跑绿并提交 —— **这是当前最阻塞的事**
2. W1 UI 半边 + W2（微信首个可验证业务闭环：模拟网关收消息 → 网页接管 → 回复）
3. B4 UI 半边 + B5b
4. I1→I2→I3、F1→F2→F3、X1→X2→X3→X4
5. L3b/L3c → L4 → L5（20 语言翻译）→ L6（门禁）
6. U1/U2（有浏览器条件时做视觉，否则如实记"视觉待验"）
7. R1/R2/R3 + 文档版本同步 → 维护者授权后 push 验 CI

---

## 六、基线验证（隔离 worktree 实测，2026-12-07）

```
$ git worktree add $TMPDIR/head-check a781217
$ cd $TMPDIR/head-check && python -m pytest -q -n 2 --ignore=tests/e2e -p no:cacheprovider
3702 passed, 154 skipped, 1 xpassed, 253 warnings in 284.96s (0:04:44)
exit code 0
```

**结论：已提交的 `a781217` 是绿的**（3702 passed / 0 failed）。当前所有红色失败都只出现在工作树里那 3 个未提交半成品上，共 13 个用例：

- `tests/test_memory_manager.py` 4 个（旧去重语义断言过期，需按版本化重写）
- `tests/test_reply_policy.py` 8 个（测试文件缺 `AccountRuntime` 导入，属 W1 后端半成品的测试笔误）
- `tests/test_webui_chats.py` 1 个（`{{shell_footer}}` 占位符跨 wave 未接上）

即：**接手者可以放心从 `a781217` 这个干净基线出发**；工作树里的半成品要么接着修完，要么 `git checkout -- .` 丢弃后按交接文档重做。

