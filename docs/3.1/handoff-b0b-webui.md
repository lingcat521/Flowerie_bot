# B0b 侦察交接 — Web UI 接线基线（§四）

侦察轮：只读。未改 `src/plugins/runtime.py`、`requirements*.txt`、`.github/workflows/*`，
未动 panel.css / 模板 / 渲染器代码，未提交 Issue，未推送远端。

- 实际 HEAD：`c4f73723125bd25589425ffff08c7031addc8eb6`（分支 `feat/3.1.0`，与预期 c4f7372 一致）
- 基稿落实方式：风格包以提交 `c4f7372`（`style: 采用 2.19.7 视觉回退基稿（v3.1.0 接线起点）`）
  落入本地分支，提交信息记载包 sha256 `f451c5f3…dce82`，基线 feat/3.0.0@1154192。
  **包 zip 文件本身不在设备上**，逐符号核对针对的是该提交后的工作副本（证据等级 [CODE]），
  无法与包内原始字节做 diff（[UNKNOWN]）。`git show --stat c4f7372` 显示包改动落点：
  docs/3.0/WEBUI_VISUAL_RESTORE.md（新增）、web_ui.py、app_router.py、graphics.py、
  pages.py、platform_nav.py、platform_pages.py、platform_router.py、panel.css、
  workspace_style.py（新增）、test_platform_nav.py。

## 1. 风格包符号核对（§4.1）

### 1.1 `platform_pages.py::render_platform_page` — 在 [CODE]
文件：`src/services/webui_render/platform_pages.py:102-124`
参数表（全部关键字参数）：
`body_html, nav: Sequence[Any], msg_html="", page_title, page_description="", page_key="platform", theme="default", appearance: Optional[Mapping]=None`。
外壳行为：`appearance.get("theme")` 覆盖 theme；从 `WORKSPACE_PRESENTATION` 按 `page_key`
取 `(art_key, eyebrow)`；`bg_rules` 缺省回落 `theme_default_bg(theme)`；`panel_bg_css`
经 `--panel-bg` 内联 style 注入；`glass` 追加 `body_class` 的 ` pglass`；导航走
`render_platform_nav_html`（桌面 + mobile 两份）。

### 1.2 `platform_nav.py::render_platform_nav_html` — 在 [CODE]
文件：`src/services/webui_render/platform_nav.py:403-430`
分组语义 SECTION_*（同文件 49-53）：`SECTION_OVERVIEW/platform/other/apps/system`。
渲染结构：`<nav class="tabs platform-nav" data-theme>` 内五节——
工作台 / 软件与账号 / 其他软件 / 工具与扩展（apps+system 合并）/ 面板与诊断
（外观/日志/用户状态三个 `PlatformNavItem`，指向 `/panel?tab=…`）。
桌面用 `.nav-group`+`.nav-label`；手机用原生 `<details class="nav-section">` 折叠
（`mobile=True`，默认展开 active 组）。全部复用 panel.css 既有类，零 JS。
相关数据结构：`AccountNavItem`(114)、`PlatformNavItem`(127)、
`build_platform_nav`(232-279)、`ACCOUNT_PAGES`(56-80)、`LEGACY_ROUTE_MAP`(88-104)、
`resolve_legacy_route`(436-452)。

### 1.3 `workspace_style.py::WORKSPACE_PRESENTATION` 与 `workspace_page_kind` — 在 [CODE]
文件：`src/services/webui_render/workspace_style.py`（全 47 行，包新增模块）
`WORKSPACE_PRESENTATION`(3-21)：16 个稳定页键 → `(art_key, 英文 eyebrow)`，
含 overview/platform/account-overview/account-picker/account-new/chats/connections/
connection-new/diagnostics/config/system/apps/app-detail/upgrade/rollback/scope/uninstall。
`workspace_page_kind(path)`(24-47)：按路径段分类，apps/system/accounts 分支 + 页名匹配。

### 1.4 `templates/panel.html` — 在 [CODE]
文件：`src/services/webui_render/templates/panel.html`（全 44 行）
占位变量清单：`page_title, css_rev, bg_rules, body_class, inline_style, brand,
navigation, mobile_navigation, nav_current, page_eyebrow, page_description, page_art,
page_icon, page_key, msg_html, body_html`。
渲染器为 `assets.py::render_template`(51-60) 的 `{{key}}` 正则替换（零第三方依赖）。
硬编码可见字符串：`<html lang="zh-CN">`、`花璃 / FLOWERIE`、`导航 当前：{{nav_current}}`、
`跳到正文`、`花璃 · 管理后台 · 面板样式 #{{css_rev}}`。

### 1.5 `theme.py` — 在 [CODE]
文件：`src/services/webui_render/theme.py`
- `THEMES`(43-66)：default/dark/light/sakura/ocean/forest/amoled 共 7 主题，
  `_theme()`(29) 组 vars（含 `--panel-rgb/--panel-alpha/--panel-bg/--shadow`）。
- `theme_css_block()`(89-92)：生成全部 `body.theme-xxx{…}` CSS 变量块，注入
  `panel.css` 的 `{{THEME_VARS}}` 占位（`PANEL_CSS` 136）。
- `PANEL_ASSET_VER`(144-145)：`PANEL_CSS_REV`(CSS 内容 sha256 前 8 位) + `-` + `PANEL_ASSET_GEN="3"`
  （资源路由代际，改资源生成方式才 +1，强制浏览器重下）。
- `panel_asset_body()`(148-162)：panel.css 必须回注入主题变量后的 `PANEL_CSS`
  （文件里留有 `{{THEME_VARS}}`，直接回文件会让输入框变透明无边框——线上踩过的坑）；
  纵深防御只接受纯文件名 `.css`。
- 另有 `background_rules()`(106-134) `.bg-layer` 固定视口层 + 颜色遮罩合成。

### 1.6 `background.py` — 在 [CODE]
文件：`src/services/webui_render/background.py`（全 150 行）
外观参数传递链：`parse_crop`(19)/`saved_crops`(36 读 `bg_crop_profiles`，回落
`bg_size/bg_position`)/`ratio_limits`(49)/`choose_mode`(56)/`adaptive_rules`(89-104)
（按设备出 `@media (min-width:1024px)` / `(width < 1024px)` + `@container wallpaper`
宽高比规则，`--fit/--position/--halo`）/`render_crop_controls`(107-149)。
注意：`theme.background_rules` 与 `background.adaptive_rules` 二选一由
`web_ui.py:_panel_appearance`(368-370) 按是否算出 `image_ratio` 决定。

### 1.7 `graphics.py` — 在 [CODE]
文件：`src/services/webui_render/graphics.py`（全 155 行）
`flower()`(18)、`icon(name, css_class="nav-icon")`(45，`_ICONS` 22-42 + 104-112 扩
overview/platform/connections/diagnostics/upgrade/scope/uninstall)、
`heading_art(tab)`(132，`_HEADING_ART` 64-100 + 113-129 扩，`files`→`knowledge` 兼容)、
`auth_art(page)`(136-151，login/register/默认盾牌三款)、
`empty_state(tab, description)`(154-155)。
SVG 全部 `aria-hidden + focusable="false"`，类名 `art-*` 取主题 var。

### 1.8 `static/panel.css` 断点与 `.pglass` — 在 [CODE]
文件：`src/services/webui_render/static/panel.css`（全 481 行）
- **768px 标题装饰切换**（`@media (min-width:768px)`，320-346）：
  `.heading-icon{display:none}`(323)、`.heading-art{display:block;width:120px;height:60px}`(324)、
  `.page-title{font-size:30px}`(325)、`.row` 双列 grid(328)。
  移动端（`max-width:767px`，313-319）标题装饰默认 `display:none`(52)。
- **1024px 桌面侧栏**（347-368）：`.panel-shell{display:grid;grid-template-columns:224px …}`(349)、
  `.desktop-sidebar` 固定左侧栏(350-357)、`.mobile-header{display:none}`(360)、
  `.heading-art` 放大到 160×80(362)。
- **`.pglass` 玻璃规则**（69-71）：`@supports backdrop-filter` 下
  `.pglass :is(.group,.cfg-group,.plugin-card,.log-frame,.workspace-metric)`
  → `backdrop-filter:blur(14px) saturate(1.2)`。卡片底色由
  `.group,.plugin-card,.mcp-card,.cfg-group{background:var(--panel-bg,var(--ui-surface))}`(64-66)。
- 其他断点：480(307)、640(310)、1200(369)、1440(372)、`@container (min-width:1056px)`(375)、
  `prefers-reduced-motion`(387)、478 处 768 媒体查询。

## 2. §4.2 四部位接线要点

| 部位 | 接线点 | 要点 |
|---|---|---|
| 页面外壳 | `platform_pages.render_platform_page`(102) → `panel.html` | 3.0 新旧页面共用同一壳：`page_key`→`WORKSPACE_PRESENTATION` 定 (art_key,eyebrow)；旧壳 `pages.render_panel_page`(86-99) 走 `_PAGES` + `_navigation`，参数同名（theme_class/bg_rules/panel_bg_css/glass），L0/L1 迁移时两壳字段对齐即可 |
| 颜色/背景/玻璃 | `web_ui.py:_panel_appearance`(347-378) → `appearance` dict | 统一来源，新旧页面共享（docstring "Shared 2.19.7 appearance"）。键：`theme/theme_class/bg_rules/panel_bg_css/glass/prefs/crops/bg_color/image_url/image_ratio/panel_opacity/panel_style`。落点：`<style>{{bg_rules}}</style>`(panel.html:8)、`body_class` 加 `theme-xxx[ pglass]`(10)、`style="--panel-bg:…"`(10)。`bg_rules` 有图走 `adaptive_rules`（含裁剪），无图走 `background_rules` |
| 导航断点 | panel.css 320/347 媒体查询 + `render_platform_nav_html` mobile 参数 | 桌面 `.nav-group`/`.account-nav`；手机 `<details>` 折叠 + `summary`。导航数据全部来自 `build_platform_nav`（真实账号库），无硬编码账号 |
| 业务正文组件 | `.group`(64/67) `.row`(90) `.btn`(114-124) `.badge`(79-82) `.hint`(83) `.mcp-card`(144-148) | 全部在 panel.css 已有；3.0 新页（platform_pages.py 声明于文件头 9-10 行）**不引入新 CSS 文件**，只复用。`.mcp-card-head`(145)、`.mcp-card-meta`(146)、`.row-info/.row-control/.row-title`(93-95) 为行式表单骨架；`.actions-row`、`.msg.ok/.err`(74-75)、`.empty-state`(86-88)、`.theme-grid`、`.workspace-metrics/.workspace-grid` 亦在用 |

## 3. §4.3 参照页映射表

四个软件入口（账号会话 + 账号工作区四子页）的参照渲染函数，全部在
`src/services/webui_render/platform_pages.py`：

| 入口 | 渲染函数 | 行号 | appearance 接收方式 |
|---|---|---|---|
| 账号会话页 | `render_account_chats(account, platform)` | 291-300 | **不接收** appearance——返回 body_html；TODO 文案在第 295 行（含 296 行说明） |
| 账号工作区·总览 | `render_account_overview(account, platform, status, bindings, recent_failures)` | 253-288 | 同上；第 281-287 行另有会话 TODO 占位（`[TODO] 阶段二会话流接入后实装`，在 overview 页内嵌的「会话」fieldset） |
| ·连接 | `render_account_connections(account, platform, bindings, reverse_ws_endpoint)` | 325-351 | 同上 |
| ·诊断 | `render_account_diagnostics(account, platform, bindings, test_result)` | 478-504 | 同上 |
| ·配置覆盖 | `render_account_config(account, platform, store, keys)` | 547-602 | 同上；读写经 `ConfigStore` 五级作用域（effective_report，556） |

**关键结论 [CODE]**：业务正文渲染器**全部 appearance-盲**——外观参数只在壳层注入：
`platform_router._page()`(111-135) 统一调
`render_platform_page(…, appearance=app_get(request,"webui_server")._panel_appearance())`。
body_html 与外观完全解耦，L1 业务卡接线不需要改任何正文渲染器的签名。
路由句柄：`platform_router.py:650-661`（`account_base` + overview/chats/connections/
diagnostics/config 及其 new/create/test/save/delete POST）。
附带参照：`render_account_selector`(231)、`render_connection_wizard`(363-472)、
`render_add_account`(608)、`render_skeleton`(647)、`render_overview_home`(139)、
`render_platform_home`(201)。

## 4. 登录前/后外壳与认证会话（L2 准备）

- 登录前：`pages.render_login_page(msg)`(78)、`render_register_page(msg, ok, closed)`(82)，
  经 `_auth_page`(71-75) 套 `login.html` / `register.html` / `register_closed.html`
  （模板硬编码 `lang="zh-CN"`），装饰用 `graphics.auth_art`。
- 登录后：`pages.render_panel_page(86-99)`（旧 `/panel?tab=` 页）与
  `platform_router`/`app_router` 全部路由。
- 认证会话机制 [CODE]：
  - `web_ui.py:_check_token`(125-135)：`Authorization: Bearer` 或 Cookie `fb_token`
    （httponly + SameSite=Strict，`auth_panel.py:152`）；token 为内存 dict
    `self._tokens`（`_issue_token` 116-123，上限 512，TTL `WEB_UI_TOKEN_TTL_SECONDS` 默认 3600）。
  - `platform_router._require_auth`(138-150)：未登录一律 302 → `/panel`（登录页）。
  - 登出：`/panel/logout`（`auth_panel.py:185-189`，删 cookie + 撤 token）。
  - Bootstrap Lock：未注册时拒绝一切登录，注册页唯一入口（`_verify_admin` 162-164）。
- **语言协商现状 [CODE]**：全仓无 `Accept-Language` 处理，无任何 i18n 抽象层；
  所有可见中文字符串硬编码在渲染器/模板。L2 登录前语言协商需新建机制
  （登录页是无会话页面，偏好读取须在 cookie/请求头层面解决，`_get_prefs` 是登录后才能用的全局通道）。

## 5. 外观偏好作用域结论（§5.1 依据）

**结论：现有外观配置是进程级全局单份，无任何用户/会话作用域。** [CODE]

证据链：
1. `web_ui.py:_get_prefs`(282-298) 读 `_pref(key)` → `config_service.repository.get_pref(key)`。
2. `settings_repository.py:get_pref/set_pref/list_prefs`(206-228) 读写表 `webui_prefs`
   (58-62)：`key TEXT PRIMARY KEY, value, updated_at`——**没有 user/subject 列**。
3. 键名按主题隔离（`bg_color__{theme}`，291；`bg_crop_profiles`、`bg_size`、
   `bg_position`、`panel_opacity`、`panel_style`、`bg_image`、`bg_image_opacity`、`theme`），
   但隔离维度是「主题」，不是「用户」。
4. 写入侧 `appearance_panel.py:_handle_panel_appearance_save`(118) 同样走全局 `set_pref`；
   保存 POST `/panel/appearance` 无任何账号参数。
5. 对照：`ConfigStore`（`render_account_config` 使用）有 builtin/global/platform/account/session
   五级作用域，但 webui_prefs **不在** ConfigStore 体系内，是独立的单值 K-V 表。
6. 认证也只有单一管理员账号（`_effective_credentials` 147-154），即当前部署模型本身是单用户。

→ §5.1「用户偏好独立存储」需要：webui_prefs 加 subject 维度或新建按用户隔离的存储，
并改造 `_get_prefs/_set_pref/_panel_appearance` 三处入口的取键逻辑。当前全局表现为
所有登录会话共享同一份外观。

## 6. L0 首批可见字符串位置（只列位置与样例，不翻译）

路由→字符串路径：`platform_router.register`(626-665) 注册路由 →
`_page()`(111) 注入 `page_title`/`page_description` → 旧页经 `/panel?tab=` 落到
`pages._PAGES`。首批需迁移的可见字符串：

| 位置 | 行号 | 样例 |
|---|---|---|
| `pages.py::_PAGES` | 18-34 | `("配置管理","Configuration","管理模型、连接及功能参数。")` 等 14 条（中文标题 + 英文 eyebrow + 中文描述） |
| `pages.py::_NAV_GROUPS` | 7-15 | "运行配置"、"对话与记忆"、"面板与诊断" 及各 tab 中文 label |
| `workspace_style.py::WORKSPACE_PRESENTATION` | 3-21 | "Workspace Overview"、"Connection Center"、"Account Configuration"（英文 eyebrow，16 条） |
| `platform_nav.py` | 255/277-278/416-427 | "总览"、"插件应用"、"系统"、"工作台"、"软件与账号"、"其他软件"、"工具与扩展"、"面板与诊断"、"外观/日志/用户状态" |
| `platform_nav.py` | 39-45/56-80/285-292 | BUILTIN_PLATFORM_META（"QQ"/"微信"…）、ACCOUNT_PAGES 中文页名、`_STATUS_BADGE`（"在线"/"连接中"…） |
| `platform_router.py` | 78-84/191-192 | `_SYSTEM_SECTIONS`（"配置 · 全局默认值"…）、`_APPS_SECTIONS`、总览页标题描述 |
| `platform_pages.py` | 36-39/134 | `_STATUS_LABEL`（"在线"/"降级"…）、`_WIZARD_IMPL_PLACEHOLDER`（占位提示常量，改前请读 130-133 的 py314 tokenize 注释） |
| `templates/panel.html` | 2/6/12/15/20/22/39 | "zh-CN"、"花璃"、"跳到正文"、"FLOWERIE"、"导航 当前："、"管理后台" |
| `templates/login.html` / `register.html` | 2 | `<html lang="zh-CN">`（L2 语言协商的壳层入口） |
| `graphics.py` 纹理文字 | 无 | 纯 SVG 图形，无文字 |

注：`_PAGES` 的英文 eyebrow 与 `WORKSPACE_PRESENTATION` 的英文 eyebrow 是两套并行表
（旧壳 vs 3.0 壳），L0 迁移须分别处理，不能只改一处。

## 7. 基线测试真实输出

命令（工作副本根目录，Python 3.12.16，串行跑）：

```
python -m pytest -q tests/test_webui_assets.py tests/test_webui_blossom.py \
  tests/test_webui_platform.py tests/test_platform_nav.py
```

真实输出（末尾）：

```
120 passed, 115 warnings in 12.84s
```

警告全部来自 `test_webui_platform.py` 的 aiohttp `DeprecationWarning`
（Changing state of started application / NotAppKeyWarning），与外观/接线无关。
与提交 c4f7372 声明的「120 passed」一致。内存约束：本机可用 ~2.2GB，
按长期记忆约束未开 `-n`（-n 4 会被系统 kill）。

## 8. 未知项

1. [UNKNOWN] 风格包 zip（sha256 f451c5f3…dce82）不在设备上，无法对包内原始文件做字节级
   diff；本报告逐符号核对的是 c4f7372 提交后的工作副本，提交信息与
   `docs/3.0/WEBUI_VISUAL_RESTORE.md` 声明内容一致 [DOC]。
2. [UNKNOWN] 真实浏览器视觉未验：包内文档声明「Chromium 启动器缺二进制，备用下载 403，
   未完成真实浏览器截图与手机布局验证」——768/1024 断点与 `.pglass` 只有测试断言覆盖，
   无肉眼/像素级证据。
3. [UNKNOWN] `auth_panel.py` 的 `from src.services.webui_assets import …` 与磁盘文件名
   `web_ui_assets.py` 不一致但可正常 import（实测 `render_login_page.__module__`
   = `src.services.webui_render.pages`）；疑似有模块别名/`__init__` 重导出，
   未追查实现细节，不影响接线，但 L2 改登录页导入路径时需注意。
4. [INFERENCE] `_panel_appearance` 同时服务新旧两壳（docstring 明示），若 §5.1 改为
   按用户取偏好，两壳的调用方（`app_router.py` 与 `platform_router.py:132`）须同步改。
