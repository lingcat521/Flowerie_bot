# L2 抽屉与即时切换交付 — Flowerie v3.1.0（计划书 §5.4 卡 L2）

- 基线 HEAD：`8a13f9949442826729f640b312aeda5b16664e02`（L1 提交）
- 轮次性质：新增为主，最小侵入修改既有入口。未动 `src/plugins/runtime.py`、
  `requirements*.txt`、`.github/workflows/*`、`panel.css`、`main.py`；
  **未碰** B3 wave 正在改的 `src/runtime/account_assembly.py` /
  `src/repositories/business_repository.py`（git status 只提交本卡文件）；
  未推远端、未建 Issue。
- 证据等级：[CODE] = 本轮真实代码/实跑输出；[DOC] = 计划书/交接声明；
  [INFERENCE] = 推断；[UNKNOWN] = 未验证。

## 1. 交付物

| 文件 | 性质 | 说明 |
|---|---|---|
| `src/services/webui_render/i18n_runtime.py` | 新增（181 行） | 请求级装配层：`request_subject` / `resolve_request_i18n` / `bind_request_i18n` / `language_drawer_state` / `negotiate_display_locale` / 校验与选项表（§5.2 语言本名 + IANA 可读子集）/ `html_lang_dir`。**不导入 aiohttp**（Gate P 基线锁定，新文件加 aiohttp 会让架构门禁失败） |
| `src/services/webui_render/appearance.py` | 修改（94→180 行） | 新增 `render_language_drawer()`：原生 `<details class="group">` 抽屉 + 独立 POST 表单 `/panel/appearance/language`；`render_appearance(..., language=状态映射)` 把抽屉拼在**主题表单之前**。复用 `.group/.row/.row-control/.hint/.btn` 与原生 select，**零新增 CSS** |
| `src/services/webui_panels/appearance_panel.py` | 修改（315→385 行） | 模块级 `@web.middleware i18n_middleware`（注册在 `build_app`）+ `_handle_panel_language_save`（校验/持久化/303） |
| `src/services/web_ui.py` | 修改（444→456 行，**未超 460 硬门禁**） | `_pref/_set_pref/_get_prefs/_panel_appearance` 四处入口加 `subject` 维度；注册中间件与 `/panel/appearance/language` 路由；`_panel_page` 接 `request` 传抽屉状态 |
| `src/services/webui_render/pages.py` | 修改 | `render_panel_page` / `_auth_page` 注入 `<html lang="{{html_lang}}" dir="{{html_dir}}">` |
| `src/services/webui_render/platform_pages.py` | 修改 | 3.0 壳 `render_platform_page` 同上 |
| `src/services/webui_render/plugin_webui.py` | 修改 | 插件壳 `plugin.html` 同上 |
| `src/services/webui_render/{app_router,platform_router}.py` | 修改 | 两壳调用方同步：`_panel_appearance(subject=request_subject(server, request))`（§5.1 要求的两个调用方） |
| `templates/{panel,login,register,register_closed,plugin}.html` | 修改 | `lang="zh-CN"` → `lang="{{html_lang}}" dir="{{html_dir}}"`（纯属性注入，不动视觉） |
| `src/services/i18n/locales/ui/*.po`（P0 四语言） | 修改 | 语言链路新增 10 键（section/auto/auto_hint/timezone/current_locale/current_timezone/current_time/hint/error_language/error_timezone），3 个既有键（label/apply/applied）复用 |
| `tests/test_webui_language.py` | 新增（303 行，14 用例） | 见 §4 |

## 2. 偏好存储方案（§5.1）

- **subject 维度**：`webui_prefs` 表不动 schema，用键命名空间 `subj::{subject}::{key}`
  （最小侵入）。subject = 当前 Web UI 用户（`_effective_credentials()[0]`，
  单管理员部署=管理员用户名；`request_subject()` 是唯一取值点，多用户扩展只改这里）。
- **读取 fallback**：`_pref(key, default, subject=s)` 先查 `subj::s::key`，缺失回落
  旧全局键 —— 旧库（无 subject）仍可读（测试 `test_legacy_global_lang_key_fallback`
  直接写入全局 `lang` 键验证）。
- **写入隔离**：语言保存只写 `subj::{s}::lang` / `subj::{s}::timezone` 两个键，
  绝不写 `bg_*`/`panel_*`（测试 `test_language_save_leaves_appearance_prefs_untouched`
  快照前后全部外观键 + 断言用户命名空间内无 bg_/panel_ 前缀键）。
- 外观键仍是全局：`_get_prefs(subject=None)` 行为与改动前完全一致，外观页视觉零变化。

## 3. POST 路由与校验

- 路由：`POST /panel/appearance/language`（`web_ui.build_app` 注册）。
- **CSRF 现状（如实记录）[CODE]**：本项目**无 CSRF token 机制**；所有既有写操作
  （`/panel/appearance` 等）仅靠 `_check_token` 会话校验（Bearer 或 httponly +
  SameSite=Strict cookie）。本卡沿用同一等级，未另造体系。
- 校验：`ui_lang ∈ SUPPORTED_LOCALES ∪ {auto}`；`ui_timezone ∈ zoneinfo
  .available_timezones() ∪ {auto}`（不硬编码全量，瘦部署退静态最小集）。
  失败 → 303 `/panel?tab=appearance&lang_open=1&err=1&msg=…&ui_lang=…`
  （错误提示按用户已保存语言渲染；抽屉展开 + 提交值回显；语言/时区原子落盘，
  任一失败均不写键）。
- 成功 → 303 `/panel?tab=appearance&lang_open=1&msg=<目标语言的成功提示>`
  （`ui.appearance.language.applied`，按生效 locale 经 `build_context` 渲染）。

## 4. 测试命令与真实输出 [CODE]

```
python -m pytest tests/test_webui_language.py -q
→ 14 passed, 25 warnings in 4.64s
```
（警告为既有 aiohttp NotAppKeyWarning / HTTPException-return DeprecationWarning，
与外观/接线无关，沿用基线。）

回归（L1 交接同口径，串行跑）：
```
python -m pytest tests/test_webui_assets.py tests/test_webui_blossom.py \
  tests/test_webui_platform.py tests/test_platform_nav.py \
  tests/test_i18n_core.py tests/test_i18n_format.py -q
→ 236 passed, 115 warnings in 14.20s
```
架构与行数门禁：
```
python -m pytest tests/test_architecture_gates.py tests/test_web_ui_persona_knowledge.py \
  tests/test_protocol_coupling.py -q
→ 42 passed, 1 warning in 22.37s
```
其它二次确认（触及渲染器的测试）：
```
python -m pytest tests/test_web_ui_panel.py tests/test_webui_apps.py tests/test_plugin_webui_html.py \
  tests/test_plugin_webui_gate.py tests/test_plugin_webui_consistency.py \
  tests/test_plugin_webui_integration.py tests/test_plugin_webui_multilang.py \
  tests/test_plugin_webui_protocol.py tests/test_background_crop.py -q
→ 218 passed, 12 skipped, 84 warnings in 53.23s
```
门禁 [CODE]：
```
ruff check .                                    → All checks passed!
ruff check src/services/web_ui.py --select F401 → All checks passed!
ruff format --check src/services/webui_render/i18n_runtime.py tests/test_webui_language.py
                                                → 2 files already formatted
```

覆盖对照（§5.4 必须证明 + §5 硬约束）：
- A 选日语、B 选英语 → 各见各的（`test_two_users_keep_own_language`：subject
  命名空间分离 + 断言响应 HTML 含目标语言抽屉文案）
- 保持进程运行切回自动 → `test_auto_negotiates_per_request`（同会话按请求头逐请求协商）
- 刷新、重新登录后仍生效 → `test_manual_choice_survives_relogin`（真实注册 +
  表单登录拿新 cookie 会话；token 重发后手动选择仍优先于 Accept-Language）
- 无 JS 提交 → `test_no_js_post_returns_see_other_and_opens_drawer`（TestClient
  不启用 JS；断言 303 + Location + 展开抽屉）
- 不改背景/玻璃/上传文件 → `test_language_save_leaves_appearance_prefs_untouched`
  （bg_color/panel_style/panel_opacity/bg_image/bg_image_opacity 前后快照一致 +
  `_panel_appearance(subject)` 渲染值不变）
- 旧全局键 fallback、校验失败就地提示、登录页 `lang`/`dir` 随 Accept-Language
  （ja/en/zh-TW/ar-rtl）、时区生效显示与本地时间示例（`ctx.format_datetime`）

## 5. 行数与格式纪律

- `web_ui.py` 456/460（未超硬门禁；中间件外置到 `appearance_panel.py`、
  drawer 状态计算外置到 `i18n_runtime.py`，门面只留最小接线）。
- **`ruff format --check` 现状说明（如实记录）[CODE]**：本机 ruff 0.17.3 下，
  被修改的既有文件（pages.py/platform_pages.py/appearance_panel.py/appearance.py/
  plugin_webui.py 等）**改动前（HEAD 版）本就不是 format-clean**（用
  `git show HEAD:<f>` 逐文件验证），仓内风格由更旧 ruff 生成。为遵守共享工作树
  「只提交本卡文件 / 最小侵入」纪律，未对既有代码做全量重排版；**本轮新增的两个
  文件 format-clean**，`ruff check .` 全仓零告警。

## 6. 未验证项 [UNKNOWN]

1. 真实浏览器视觉（本机无浏览器二进制，沿用 L0/B0b 同一未知项）：抽屉在
   768/1024px 断点下的折叠外观只由既有 `.group`/`details` 语义保证，未肉眼验收。
2. ja/en/zh-TW 新增 10 键译文为机器质量草译（已落 PO），未经母语者校对；
   P1-P3 语言 ui 命名空间无资源 → 选这些语言时抽屉文案回退宿主默认（设计如此，
   L5 翻译交付后归零）。
3. 「auto」时区实际生效值取部署本地时区（`datetime.now().astimezone().key`），
   无 zoneinfo key 的瘦部署显示 UTC —— 是近似，非用户locale推导（§5.3-3 不做
   语言标签推导时区）。
4. 并发隔离由 L1 的 contextvars 测试钉住；本卡未再加并发用例（复用 L1 覆盖）。
5. 时区选项可读子集为人工候选清单 ∩ `available_timezones()`（本机 598 区可用），
   「常用」口径未经最终用户确认。

## 7. L3 的最小下一步

1. 把 `pages._PAGES`（标题/eyebrow/描述）、`platform_nav` 导航文案、
   `panel.html` 剩余硬编码（品牌/跳过链接/页脚）与 `graphics.auth_art` 页面标题
   等字面量按 L0 §18.2 注入点逐 wave 迁到 `ctx.tr`（本轮只迁了抽屉链路键，
   返回页正文/导航/标题仍是硬编码简中——已按卡片要求不越界）。
2. 抽屉链路键迁移完成后，把 `hint`/`auto_hint` 等 PO 键补齐到 P1-P3 语言（或随 L5）。
3. 真实浏览器三端对照（390/768/1440px）与 RTL（ar）布局验收，补到 U1/U2 卡。
