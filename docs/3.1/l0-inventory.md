# L0 文案盘点 — Flowerie v3.1.0（计划书 §5.4 卡 L0）

- 实际 HEAD：`aec3b867e7d12923144fe54d137d13bf3df5cef8`（分支 `feat/3.1.0`）
- 核对时间：2026-12-06（以该提交后的工作副本为准，[CODE]）
- 轮次性质：**只读盘点**。未改任何 `src/` 代码、未改 panel.css / 模板 / 渲染器、
  未推远端、未建 Issue。参照快照经服务端渲染抓取（fixture 数据，见 §19）。
- 证据等级：[CODE] = 读到的真实代码；[DOC] = 文档声明；[INFERENCE] = 推断；
  [UNKNOWN] = 未知，未猜。

## 0. 统计口径（grep -n 口径写清楚）

三套口径，统计范围 `src/services/webui_render/`（渲染层）+
`src/services/webui_panels/`（处理器 mixin）+`src/services/web_ui.py`（壳）+
`src/config_store/schema.py`（配置描述）：

| 口径 | 定义 | 数值 |
|---|---|---|
| A 总中文字符 | `grep -oP '[\x{4e00}-\x{9fff}]'` 逐字符计数（含注释/docstring） | webui_render 6,254 行源码内 20,708 字符（其中 app_pages 2070、platform_pages 1724） |
| B 字符串字面量中文字符 | Python `tokenize` 只计 `STRING` token 内中文字符（迁移相关口径） | webui_render 11,983 + webui_panels 3,641 + schema.py 2,890 = **18,514** |
| C 注释/docstring 中文字符 | 只计 `COMMENT` token + 模块/函数 docstring（不迁移） | webui_render 2,919 + webui_panels ≈1,100 + schema.py 少量 |

口径 B 明细（STRING token 内中文字符数，[CODE]，`python - <<EOF tokenize`）：

```
app_pages.py 1658   platform_pages.py 1191   app_router.py 1166
platform_router.py 760   persona.py 909      platform_nav.py 646
config_panel.py 475  plugins.py 585          platform_services.py 691
account.py 390      search_panel(webui_panels) 565  appearance.py 222
knowledge.py 250    profiles.py 281          nicknames.py 233
qzone.py 204        private_chat.py 171      admin.py 242
appearance_panel 308 account_panel 450       auth_panel 345
theme.py 348        background.py 113        pages.py 325
markdown_mini 138   category_constants 163   plugin_dsl 242(多为常量注释夹带)
```

HTML 模板中文字符（全量计入迁移）：panel.html 26、login.html 48、register.html 71、
register_closed.html 67、plugin.html 8，共 **220**。

> **占用总结**：需迁移的可见字符串字面量约 18,514 个中文字符，分布在
> webui_render 33 个文件 + webui_panels 18 个文件 + schema.py + 5 个 HTML 模板。

---

## 1. 壳层模板（templates/*.html + pages.py 壳层）

### 1.1 panel.html（新旧两壳共用，`render_template` 的 `{{key}}` 替换）

| 消息键 | 原文 | 位置 | 备注 |
|---|---|---|---|
| `shell.html.lang` | `zh-CN` | panel.html:2 | **机器标识**（lang 属性，L2 语言协商入口，见 §17） |
| `shell.title.suffix` | `· 花璃` | panel.html:6 | 组合 `{{page_title}} · 花璃` |
| `shell.brand.name` | `花璃` | panel.html:15,20 | 品牌名（两侧：侧栏 + 移动头） |
| `shell.brand.roman` | `FLOWERIE` | panel.html:15,20 | 品牌罗马字（装饰，建议不可翻译或按 locale 保留） |
| `shell.sidebar.aria` | `侧栏` | panel.html:14 | aria-label |
| `shell.skip_to_content` | `跳到正文` | panel.html:12 | 无障碍链接 |
| `shell.mobile_nav.label` | `导航` | panel.html:22 | summary 文本 |
| `shell.mobile_nav.current` | `当前：{{nav_current}}` | panel.html:22 | 占位符 `nav_current`（当前 tab/页名，已转义） |
| `shell.footer` | `花璃 · 管理后台 · 面板样式 #{{css_rev}}` | panel.html:39 | 占位符 `css_rev`（PANEL_ASSET_VER，**机器标识**：CSS 指纹，不翻译） |

模板占位变量全量 [CODE]：`page_title, css_rev, bg_rules, body_class, inline_style,
brand, navigation, mobile_navigation, nav_current, page_eyebrow, page_description,
page_art, page_icon, page_key, msg_html, body_html`。

### 1.2 login.html / register.html / register_closed.html（`pages._auth_page`）

| 消息键 | 原文 | 位置 |
|---|---|---|
| `auth.login.title` | `登录 · 花璃` | login.html:6 |
| `auth.login.brand_name` | `花璃 FLOWERIE` | login.html:13（三模板同构） |
| `auth.tagline` | `让每一次连接，都井然有序。` | login.html:14（三模板同构） |
| `auth.login.heading` | `登录管理后台` | login.html:17 |
| `auth.login.sub` | `使用管理员账号登录花璃。` | login.html:17 |
| `auth.field.username` | `用户名` | login.html:20 |
| `auth.field.password` | `密码` | login.html:21 |
| `auth.login.submit` | `登录` | login.html:22 |
| `auth.login.register_link` | `注册管理员账号` | login.html:24 |
| `auth.register.title` | `注册 · 花璃` | register.html:6 |
| `auth.register.heading` | `创建管理员账号` | register.html:17 |
| `auth.register.sub` | `注册仅在首次初始化时开放。创建账号后，公开注册将关闭。` | register.html:17 |
| `auth.register.username_label` | `新用户名（3~32 字符）` | register.html:20 |
| `auth.register.password_label` | `新密码（至少 6 位）` | register.html:21 |
| `auth.register.submit` | `注册首个管理员` | register.html:22 |
| `auth.login.back_link` | `返回登录` | register.html:24 / register_closed.html:19 |
| `auth.closed.title` | `注册已关闭 · 花璃` | register_closed.html:6 |
| `auth.closed.heading` | `注册已关闭` | register_closed.html:17 |
| `auth.closed.sub` | `系统已完成管理员账号初始化，公开注册已永久关闭。` | register_closed.html:17 |
| `auth.closed.hint` | `如需修改账号，请登录后打开「用户状态」。` | register_closed.html:18 |
| `shell.html.lang` | `zh-CN` | 三模板 :2（同 §1.1） |

### 1.3 plugin.html（插件 WebUI 外壳，`plugin_webui.render_plugin_webui_page`）

| 消息键 | 原文 | 位置 |
|---|---|---|
| `shell.html.lang` | `zh-CN` | plugin.html:2 |
| `plugin.breadcrumb.aria` | `当前位置` | plugin.html:12 |
| `plugin.breadcrumb.root` | `插件管理` | plugin.html:13 |
| `plugin.nav.aria` | `插件页面` | plugin_webui.py:28（`tabs` 串） |
| `plugin.doc_title` | `花璃 · {plugin_name} · {page_title}` | plugin_webui.py:24 | 参数：`plugin_name`、`page_title` |
| `plugin.hook_error` | `插件数据钩子异常：{hook_error}` | plugin_webui.py:21 | 参数：`hook_error`（**外部错误文本**，翻译壳前缀即可） |
| `plugin.crumbs.here` | `{plugin_name}` | plugin.html:15 | 参数：插件名（**用户内容**，见 §17） |

---

## 2. 旧壳导航与页面表（pages.py）

### 2.1 `_NAV_GROUPS`（:7-15）— 分组 label + tab label

| 消息键 | 原文 |
|---|---|
| `nav.group.run_config` | `运行配置` |
| `nav.group.chat_memory` | `对话与记忆` |
| `nav.group.qq_community` | `QQ 与社群` |
| `nav.group.tools_ext` | `工具与扩展` |
| `nav.group.panel_diag` | `面板与诊断` |
| `nav.tab.config` | `配置` |
| `nav.tab.persona` | `人格` |
| `nav.tab.knowledge` | `群聊知识` |
| `nav.tab.profiles` | `群友画像` |
| `nav.tab.private` | `私聊` |
| `nav.tab.admin` | `群管理` |
| `nav.tab.nicknames` | `群昵称` |
| `nav.tab.qzone` | `QQ空间` |
| `nav.tab.files` | `文件解析` |
| `nav.tab.search` | `网页搜索` |
| `nav.tab.automation` | `自动化` |
| `nav.tab.plugins` | `插件` |
| `nav.tab.appearance` | `外观` |
| `nav.tab.logs` | `日志` |
| `nav.tab.account` | `用户状态` |

### 2.2 `_PAGES`（:18-34）— 14 条（中文标题 + 英文 eyebrow + 中文描述）

| 消息键 | 中文标题 | 英文 eyebrow（装饰副标题） | 中文描述 |
|---|---|---|---|
| `page.config.title` / `.eyebrow` / `.description` | 配置管理 | Configuration | 管理模型、连接及功能参数。 |
| `page.persona.*` | 人格管理 | Persona Studio | 编辑人格、提示词与群聊发言规则。 |
| `page.knowledge.*` | 群聊知识管理 | Knowledge Library | 按群查阅、搜索和维护梗与黑话。 |
| `page.profiles.*` | 群友画像 | Member Atlas | 查看和维护各群成员的画像。 |
| `page.admin.*` | 群管理（Bot 管理员） | Group Guard | 向指定群或成员发起管理操作。 |
| `page.qzone.*` | QQ空间 | Qzone Gallery | 发表说说并查看本机发布历史。 |
| `page.private.*` | 私聊 | Private Conversations | 管理私聊允许名单与用户记忆。 |
| `page.nicknames.*` | 群特色昵称 | Nameplate Workshop | 按群与人格设置机器人的称呼。 |
| `page.plugins.*` | 插件管理 | Extension Bay | 安装、配置和管理插件与扩展权限。 |
| `page.files.*` | 文件解析 | File Parsing | 控制群文件处理，或上传文件预览提取结果。 |
| `page.search.*` | 网页搜索 | Search Observatory | 配置搜索服务并测试可用性。 |
| `page.automation.*` | 自动化 | Automation Flow | 配置 AI 自动化能力及其执行条件。 |
| `page.appearance.*` | 外观美化 | Appearance Lab | 选择主题，调整背景与面板材质。 |
| `page.logs.*` | 日志 | Event Stream | 查阅页面加载时的运行日志。 |
| `page.account.*` | 用户状态 | Account Identity | 管理管理员账号并查看加载时的服务状态。 |

（`page.<key>.title/eyebrow/description` 三键一组，共 14×3 = 42 键。）

### 2.3 `_navigation`（:37-60）及其余

| 消息键 | 原文 | 位置 |
|---|---|---|
| `nav.overview_link` | `总览与账号` | pages.py:43 |
| `nav.aria` | `管理导航` | pages.py:58 |
| `nav.logout` | `退出` | pages.py:59 |
| `common.message.ok` / `.err` | `render_message` 的图标 role（`status`/`alert`） | pages.py:63-68；文本本身来自 `msg` 参数（**动态**，见各处理器 §15） |

---

## 3. 平台导航（platform_nav.py，3.0 新壳）

### 3.1 内置软件元数据 `BUILTIN_PLATFORM_META`（:39-45）

| 消息键 | 原文 | 备注 |
|---|---|---|
| `platform.builtin.qq` | `QQ` | 品牌名（不可翻译，见 §17） |
| `platform.builtin.wechat` | `微信` | 软件品牌名 |
| `platform.builtin.instagram` / `.feishu` / `.x` | `Instagram` / `飞书` / `X / Twitter` | 同上 |
| `platform.custom.icon` | `🔌` | 兜底图标（非文本） |

### 3.2 导航分组与固定项

| 消息键 | 原文 | 位置 |
|---|---|---|
| `nav.platform.overview` | `总览` | :255 |
| `nav.platform.apps` | `插件应用` | :277 |
| `nav.platform.system` | `系统` | :278 |
| `nav.platform.section.workspace` | `工作台` | :416 |
| `nav.platform.section.platforms` | `软件与账号` | :417 |
| `nav.platform.section.other` | `其他软件` | :419 |
| `nav.platform.section.other_empty` | `尚未添加其他软件` | :420（empty_hint） |
| `nav.platform.section.tools` | `工具与扩展` | :422 |
| `nav.platform.section.panel_diag` | `面板与诊断` | :423 |
| `nav.platform.item.appearance` / `.logs` / `.account` | `外观` / `日志` / `用户状态` | :424-426 |
| `nav.platform.add_account` | `＋ 添加账号` | :350、:370、:393 |
| `nav.platform.account_and_connections` | `账号与连接` | :345 |
| `nav.platform.badge.online` | `在线` | :286、:336（`{n} 在线` 计数变体，参数 `n`） |
| `nav.platform.status.connecting` / `.degraded` / `.unclaimed` | `连接中` / `降级` / `待认领` | :287-289 |
| `nav.platform.pending_title` | `待处理事件/问题` | :292（badge title） |
| `nav.platform.aria` | `软件与账号导航` | :415 |
| `nav.platform.account_list_aria` | `{display_name}账号` | :359 | 参数：`display_name`（账号展示名，**用户内容**） |

### 3.3 `ACCOUNT_PAGES`（:56-80）— 账号工作区页名（20 条）

`nav.account_page.inbox`=`收件箱`、`.chats`=`会话`、`.private`=`私聊`、`.admin`=`群管理`、
`.qzone`=`QQ空间`、`.nicknames`=`群昵称`、`.persona`=`人格`、`.knowledge`=`知识`、
`.profiles`=`成员画像`、`.rules`=`回复规则`、`.connection`/`.connections`=`连接`、
`.diagnosis`/`.diagnostics`=`诊断`、`.apps`=`应用`、`.mentions`=`提及`、
`.drafts`=`草稿与已发`、`.dm`=`私信`、`.usage`=`API 使用量`、`.overview`=`总览`、
`.config`=`配置`。

> 注意：`ACCOUNT_PAGES` 是 platform_nav 的契约表，`account_workspace_url` 校验页名；
> platform_pages 另行用了 overview/connections/diagnostics/config 四页（见 §4）。

---

## 4. 3.0 工作区页面（platform_pages.py + workspace_style.py）

### 4.1 `WORKSPACE_PRESENTATION`（workspace_style.py:3-21）— 16 条英文 eyebrow

**与 `_PAGES` 是两套并行表**（旧壳 vs 3.0 壳），须分别迁移 [CODE]：

`workspace.eyebrow.overview`=`Workspace Overview`、`.platform`=`Platform Hub`、
`.account-overview`=`Account Overview`、`.account-picker`=`Account Switcher`、
`.account-new`=`Account Setup`、`.chats`=`Conversation Desk`、
`.connections`=`Connection Center`、`.connection-new`=`Connection Wizard`、
`.diagnostics`=`Connection Diagnostics`、`.config`=`Account Configuration`、
`.system`=`System Settings`、`.apps`=`Application Studio`、
`.app-detail`=`Application Details`、`.upgrade`=`Upgrade Planner`、
`.rollback`=`Revision Recovery`、`.scope`=`Deployment Scope`、
`.uninstall`=`Application Removal`。

### 4.2 壳层注入文案（platform_pages.py）

| 消息键 | 原文 | 位置 |
|---|---|---|
| `nav.platform.logout` | `退出` | :109（与 pages.py:59 重复定义，L1 须合并为同一键） |

### 4.3 状态标签 `_STATUS_LABEL`（:36-39）

`status.online`=`在线`、`status.connecting`=`连接中`、`status.degraded`=`降级`、
`status.offline`=`离线`、`status.disabled`=`已禁用`、`status.unclaimed`=`待认领`、
兜底 `status.unknown`=`未知`（:85）。
> 与 platform_nav `_STATUS_BADGE`（§3.2）语义重叠，L1 建议合一。

### 4.4 向导协议/传输选项（:51-59）

| 消息键 | 原文 |
|---|---|
| `wizard.protocol.onebot11` | `OneBot 11`（**协议标识**，建议不翻译） |
| `wizard.protocol.onebot12` | `OneBot 12`（同上） |
| `wizard.transport.forward_ws` | `正向 WS（Flowerie 连出网关）` |
| `wizard.transport.http_webhook` | `HTTP 回调（事件上报 + 动作 POST）` |
| `wizard.transport.reverse_ws` | `反向 WS（网关连入 Flowerie）` |
| `wizard.impl.placeholder` | `留空走标准协议；自定义实现可填 napcat / onebots 等`（:134，**必须是普通字符串常量**——见 :130-133 py314 tokenize 注释；L1 迁移时仍需保持常量形态，否则协议耦合扫描器误判 [CODE]） |

### 4.5 总览首页 `render_overview_home`（:139-195）

| 消息键 | 原文 | 位置 | 参数 |
|---|---|---|---|
| `overview.metrics.platforms` | `已接入软件` | :144 | 值为计数 |
| `overview.metrics.accounts` | `已连接账号` | :144 | 计数 |
| `overview.metrics.pending` | `待处理事件` | :145 | 计数 |
| `overview.metrics.problems` | `需要处理` | :145 | 计数 |
| `overview.metrics.aria` | `运行概况` | :146 | — |
| `overview.section.platforms` | `软件与账号` | :150 | — |
| `overview.section.hint` | `先选择软件，再进入账号工作区。各账号的连接和配置独立管理。` | :151 | — |
| `overview.empty.platforms` | `尚未添加任何软件。从左侧「＋ 添加账号」开始接入第一个账号。` | :154 | — |
| `overview.platform.online_badge` | `{n} 在线` | :161 | `n` |
| `overview.platform.enter` | `进入` | :162 | — |
| `overview.platform.meta` | `账号 {count} 个 · 内置/自定义` | :163-164 | `count`；`内置`/`自定义` 二分手前缀 |
| `overview.platform.builtin` / `.custom` | `内置` / `自定义` | :164 | — |
| `overview.add_account` | `＋ 添加账号` | :167 | — |
| `overview.section.pending` | `待处理事件` | :170 | — |
| `overview.pending.empty` | `暂无待处理事件` | :173 | — |
| `overview.pending.item` | `{count} 条待处理事件 · {platform_id}` | :181 | `count`、`platform_id`（**机器标识**） |
| `overview.section.problems` | `需要人工处理的问题` | :185 | — |
| `overview.problems.empty` | `暂无需要人工处理的问题` | :187 | — |
| `overview.problems.locate` | `定位` | :192 | — |

### 4.6 软件首页 `render_platform_home`（:201-225）

| 消息键 | 原文 | 位置 |
|---|---|---|
| `platform.home.hint` | `选择账号以查看会话、管理连接和调整账号配置。` | :205 |
| `platform.home.empty` | `该软件下还没有账号。` | :208 |
| `platform.home.pending_badge` | `{n} 待处理` | :212 | 参数 `n` |
| `platform.home.enter` | `进入工作区` | :218 |
| `platform.home.meta` | `{display_name} · 账号工作区` | :219 | `display_name`（用户内容） |
| `platform.home.add_account` | `＋ 添加账号` | :222-223 |

### 4.7 账号选择器 `render_account_selector`（:231-247）

| 消息键 | 原文 | 位置 |
|---|---|---|
| `selector.legend` | `选择账号 — {display_name}` | :235 | `display_name` |
| `selector.hint` | `旧书签定位到本软件，但存在多个候选账号。请选择要操作的那个账号。` | :236 | — |
| `selector.meta` | `account_id={account_id} · {platform_id}` | :244 | **机器标识**（acc_*、platform id） |

### 4.8 账号概览 `render_account_overview`（:253-288）

| 消息键 | 原文 | 位置 |
|---|---|---|
| `account.overview.legend` | `账号概览 — {display_name}` | :258 | `display_name` |
| `account.overview.meta` | `软件 {platform}（{platform_id}） · account_id={account_id} · 记录状态={status}` | :259-260 | 三个参数，后两者机器标识 |
| `account.overview.current_status` | `当前状态` | :261 |
| `account.overview.status_hint` | `状态由该账号已绑定连接的真实连接状态聚合得出` | :262 |
| `account.overview.recent_failures` | `最近失败收发` | :263 |
| `account.overview.failures.empty` | `暂无失败收发记录（收发审计流在阶段二装配后接入）` | :272 |
| `account.overview.action.connections` / `.diagnostics` / `.config` | `连接` / `诊断` / `配置覆盖` | :276-278 |
| `account.overview.chats.legend` | `会话` | :283 |
| `account.overview.chats.todo` | `[TODO] 会话列表（收件箱 / 群聊 / 私聊）属阶段二会话流接入后的实装内容。` | :284 |
| `account.overview.chats.open` | `打开会话页` | :285 |

### 4.9 会话占位页 `render_account_chats`（:291-300）

| 消息键 | 原文 |
|---|---|
| `chats.legend` | `会话 — {display_name}`（:294） |
| `chats.todo` | `[TODO] 本账号的会话（群聊 / 私聊 / 收件箱）在此列出。会话事件流由阶段二组合根装配注入，本阶段只提供路由与页面骨架。`（:295-296） |
| `chats.inbox` | `收件箱`（:297） |
| `chats.inbox.empty` | `暂无会话`（:298） |

### 4.10 连接页 `render_account_connections`（:325-351）+ `_connection_card`（:306-322）

| 消息键 | 原文 | 位置 |
|---|---|---|
| `connections.legend` | `连接 — {display_name}` | :330 |
| `connections.hint` | `连接参数（地址 / 端口 / 凭据引用）保存在配置库的连接作用域，界面永远不展示令牌明文，只显示凭据引用状态。` | :331-332 |
| `connections.empty` | `该账号还没有连接。` | :335 |
| `connections.card.missing` | `（引用缺失）` | :310 |
| `connections.card.missing_meta` | `role={role} · 绑定记录存在但连接已删除` | :311 | `role` |
| `connections.card.diag` | `诊断` | :318 |
| `connections.card.meta` | `transport={transport} · protocol={protocol} · impl_hint={impl_hint|未填写} · role={role}` | :319-320 | 全部**机器标识** + 回落值 `未填写` |
| `connections.card.identity` | `网关身份：{self_desc}` | :321 | `self_desc` 为 `platform=… user_id=…` 或回落 `未上报身份` |
| `connections.identity.unreported` | `未上报身份` | :314 |
| `connections.add` | `添加连接` | :340 |
| `connections.add_custom` | `添加连接 · 自定义实现` | :341 |
| `connections.rws.legend` | `反向 WS 多连接服务端` | :346 |
| `connections.rws.hint` | `反向 WS 服务端当前未运行（MultiAccountWSServer 尚未装配），连接向导中的「反向 WS」选项被禁用。design.md §4：多连接复用属阶段二装配，不假装可用。` | :347-348 |

### 4.11 连接向导 `render_connection_wizard`（:363-472）

| 消息键 | 原文 | 位置 |
|---|---|---|
| `wizard.legend` | `连接向导 — {display_name}` | :371-372 | `display_name` |
| `wizard.protocol.label` | `协议版本` | :387 |
| `wizard.impl.label` | `实现名` | :395 |
| `wizard.transport.label` | `传输方式` | :399 |
| `wizard.next` | `下一步：生成接入信息` | :402 |
| `wizard.access_info` | `本连接的接入信息` | :408 |
| `wizard.rws.addr` | `反向 WS 地址：<code>ws://{host}:{port}</code> · 网关连入时需携带下面的访问令牌（token 与连接绑定，一个令牌只用在一个连接上）` | :413-414 | `host`、`port` |
| `wizard.http.note` | `HTTP 回调：请把网关的事件上报地址指向本机对外可达入口；访问令牌用于校验上报来源。事件入站端点由阶段二装配启用。` | :418-419 |
| `wizard.ws.note` | `正向 WS：填写网关的服务地址，Flowerie 将主动连出。` | :423 |
| `wizard.label.label` | `连接标签` | :431 |
| `wizard.label.placeholder` | `如：公司反向 WS` | :434 |
| `wizard.gateway_url.label` / `.placeholder` | `网关 URL` / `ws://127.0.0.1:3001/onebot/v11` | :438-441 | placeholder 是**示例 URL**，机器标识 |
| `wizard.action_url.label` / `.placeholder` | `动作 API 地址` / `http://127.0.0.1:8080/onebot/v11` | :445-448 |
| `wizard.event_url.label` / `.placeholder` | `事件回调地址（本机对外可达）` / `http://<本机地址>:<端口>/ob/events` | :449-452 | placeholder 含可译短语 |
| `wizard.rws.bind_hint` | `绑定服务端 ws://{host}:{port}（由运行中的 MultiAccountWSServer 实际监听端口生成）` | :459-460 | `host`、`port` |
| `wizard.token.label` | `访问令牌` | :463 |
| `wizard.token.placeholder` | `留空则暂不配置（之后可经凭据引用轮换）` | :466 |
| `wizard.token.hint` | `令牌只进凭据库（CredentialService），配置库仅存引用 ref_id，不明文落表。` | :467 |
| `wizard.create` | `创建连接` | :468 |
| `wizard.transport.unavailable` | `（服务端未运行，暂不可用）` | :380 |

### 4.12 诊断页 `render_account_diagnostics`（:478-504）

| 消息键 | 原文 | 位置 |
|---|---|---|
| `diagnostics.legend` | `诊断 — {display_name}` | :483 |
| `diagnostics.hint` | `分别显示连接状态；在线测试只做只读探测（get_login_info / get_version），不在测试会话发消息。` | :484-485 |
| `diagnostics.empty` | `没有可诊断的连接` | :490 |
| `diagnostics.test` | `发送在线测试（只读探测）` | :493 |
| `diagnostics.result.legend` | `最近一次测试结果` | :500 |

### 4.13 配置覆盖页 `render_account_config`（:547-602）

| 消息键 | 原文 | 位置 |
|---|---|---|
| `config.legend` | `配置覆盖 — {display_name}` | :551 |
| `config.hint` | `取值优先级（design.md §2）：会话覆盖 &gt; <b>账号覆盖</b> &gt; 软件默认 &gt; 全局默认 &gt; 内置默认。下表列出每一级的真实取值与来源标注；提交只写入账号作用域。` | :552-553 |
| `config.env_managed` | `由启动环境管理` | :567 |
| `config.current_value` | `当前生效值：` | :572 |
| `config.type_note` | `（类型 {type} · 可继承/不可继承，仅本作用域）` | :573-574 | `type`；`可继承`/`不可继承` |
| `config.level.effective` / `.pending` / `.unset` | `生效` / `被覆盖` / `未设置` | :541-544 |
| `config.account_override` | `账号覆盖` | :587 |
| `config.save` | `保存到账号作用域` | :589 |
| `config.delete` | `删除账号覆盖（回落继承）` | :597 |

### 4.14 添加账号 `render_add_account`（:608-641）

| 消息键 | 原文 | 位置 |
|---|---|---|
| `add_account.legend` | `添加账号` | :610 |
| `add_account.platform` | `选择软件` | :620 |
| `add_account.platform.custom` | `＋ 新软件（自定义）` | :623 |
| `add_account.new_platform_id` / `.placeholder` | `新软件 ID` / `小写字母数字_-，≤32，如 telegram` | :624-627 |
| `add_account.new_platform_name` / `.placeholder` | `新软件名称` / `如 Telegram` | :628-631 |
| `add_account.account_name` / `.placeholder` | `账号名称` / `如 工作微信` | :632-635 |
| `add_account.submit` | `创建账号并进入连接向导` | :636 |
| `add_account.hint` | `创建账号后跳转连接向导：选实现 → 选传输 → 生成连接专用接入信息。` | :638 |

### 4.15 骨架页 `render_skeleton`（:647-655）

| 消息键 | 原文 |
|---|---|
| `skeleton.card` | `骨架页 · 内容由后续阶段迁入`（:653） |

---

## 5. 路由层文案（platform_router.py / app_router.py）

### 5.1 platform_router.py

| 消息键 | 原文 | 位置 |
|---|---|---|
| `page.overview.title` / `.description` | `总览` / `各软件、已连接账号、待处理事件和需要人工处理的问题。` | :191-192 |
| `page.apps.title` / `.description` | `插件应用` / `插件的包、版本、依赖、升级、回滚与部署范围。软件内部的「应用」页只管理当前账号的授权。` | :200-201 |
| `page.system.title` / `.description` | `系统` / `管理通用配置、外观和运行日志。` | :210-212 |
| `page.system.legend` | `系统设置` | :210 |
| `system.section.config` | `配置 · 全局默认值` | :79 |
| `system.section.files` | `文件解析` | :79 |
| `system.section.search` | `搜索` | :79 |
| `system.section.automation` | `自动化` | :80 |
| `system.section.persona` | `人格 · 通用模板` | :80 |
| `system.section.appearance` | `外观` | :80 |
| `system.section.logs` | `日志 · 跨平台` | :81 |
| `system.section.users` | `用户状态 · 管理员` | :81 |
| `apps.section.install` | `安装` | :84 |
| `apps.section.versions` | `版本与依赖` | :84 |
| `apps.section.upgrade` | `升级与回滚` | :84 |
| `apps.section.scope` | `部署范围（软件 / 账号 / 会话）` | :84 |
| `page.add_account.title` / `.description` | `添加账号` / `选软件 → 建账号 → 进入连接向导。` | :230-231 |
| `page.platform_home.description` | `该软件下的账号与连接入口。` | :292 |
| `page.account_overview.title` | `{display_name} · 概览` | :332 | `display_name` |
| `page.account_chats.title` | `{display_name} · 会话` | :341 |
| `page.account_connections.title` | `{display_name} · 连接` | :352 |
| `page.account_diagnostics.title` | `{display_name} · 诊断` | :365 |
| `page.account_config.title` | `{display_name} · 配置覆盖` | :376 |
| `page.selector.title` | `选择账号 — {display_name}` | :310 |
| `wizard.errors.protocol` | `请选择协议版本（OneBot 11 / OneBot 12）` | :396 |
| `wizard.errors.transport` | `请选择传输方式` | :398 |
| `wizard.errors.rws` | `反向 WS 多连接服务端未运行，暂不可选（design.md §4：不假装可用）` | :400 |
| `wizard.errors.gateway_url` | `正向 WS 需要填写网关 URL（ws:// 或 wss:// 开头）` | :454 |
| `wizard.errors.action_url` | `HTTP 回调需要填写动作 API 地址（http:// 或 https:// 开头）` | :456 |
| `account_create.errors.name_empty` | `账号名称不能为空` | :242 |
| `account_create.errors.platform_id` | `新软件 ID 非法（小写字母数字 _ -，长度 1..32）` | :247 |
| `account_create.errors.platform_name` | `新软件名称不能为空` | :249 |
| `account_create.errors.duplicate_platform` | `软件 {platform_id} 已存在，请直接在列表中选择` | :251 | `platform_id` |
| `account_create.errors.unknown_platform` | `未知软件：{platform_id}` | :258 |
| `account_create.errors.no_platform` | `请选择软件` | :260 |
| `account_create.errors.duplicate_account` | `账号「{name}」在 {platform_id} 下已存在` | :262 | `name`、`platform_id` |
| `connection.created` | `连接已创建（状态：离线）。网关接入并上报身份后，状态与身份在连接页自动更新。` | :496 |
| `diag.test.no_bindings` | `没有可测试的连接` | :514 |
| `diag.test.rws_down` | `反向 WS 多连接服务端未运行，无法发送测试动作` | :519 |
| `diag.test.ok` | `探测成功：user_id={user_id} nickname={nickname}` | :525-526 | 机器值 |
| `diag.test.fail` | `探测失败：{error}` | :528 | `error` |
| `diag.test.transport_unsupported` | `传输 {transport} 的在线探测属阶段二装配（UniversalConnectionManager 未注入 WebUI），本页暂只展示连接状态` | :531-533 | `transport` |
| `config.msg.saved` | `已保存到账号作用域` | :588 |
| `config.msg.deleted` | `账号覆盖已删除，回落到继承取值` | :610 |
| `config.msg.conflict` | `{key} 已被他人修改（期望 revision {revision} 与当前不一致），请刷新后重试` | :582、:604 | `key`、`revision` |
| `error.404.account` | `账号或软件不存在` | :160 |
| `error.404.platform` | `软件不存在` | :286、:304 |
| `error.404.system_section` | `未知系统页面` | :218 |
| `error.404.apps` | `应用不存在`（app_router） | app_router.py:276 等 |

### 5.2 app_router.py（应用管理路由层文案）

| 消息键 | 原文 | 位置 |
|---|---|---|
| `page.apps_list.description` | `安装、版本、依赖、升级、回滚以及部署到哪些软件和账号。` | :243 |
| `page.app_detail.title` / `.description` | `应用详情 — {app_id}` / `当前组件和版本、上次升级失败原因、可恢复版本与操作记录。` | :278-279 |
| `page.app_upgrade.title` / `.description` | `升级 — {app_id}` / `上传新包，核对差异表后确认切换；需作决定的差异已置顶标色。` | :294-295 |
| `page.app_uninstall.title` / `.description` | `卸载 — {app_id}` / `默认卸载保留可恢复数据；删除数据为显式第二选项。` | :365-366 |
| `page.app_scope.title` / `.description` | `部署范围 — {app_id}` / `该应用激活修订的组件服务绑定与授权范围（只读）。` | :376-377 |
| `upload.errors.no_file` | `未选择离线包文件（仅接受 .zip 上传）` | :255 |
| `upload.errors.too_many_files` | `包内文件数超过上限（{n} 个）` | :154 | `n` |
| `upload.errors.illegal_path` | `包内含非法路径: {name}` | :159 | `name` |
| `upload.errors.drive_path` | `包内含盘符路径: {name}` | :161 |
| `upload.errors.symlink` | `包内含符号链接，拒绝解包: {name}` | :166 |
| `upload.errors.depth` | `包内目录深度超过上限（{n} 层）: {name}` | :168 |
| `upload.errors.size` | `解包后总大小超过上限（{n} 字节）` | :171 |
| `upload.errors.not_zip` | `离线包必须是 .zip 文件` | :189 |
| `upload.errors.too_big` | `上传文件超过大小上限（{n}MB）` | :192 |
| `upload.errors.no_app_root` | `压缩包内未找到应用目录（缺少 flowerie.app.json 或唯一顶层目录）` | :208 |
| `staging.errors.expired` | `预览已过期或不存在，请重新上传离线包` | :227 |
| `staging.errors.mismatch` | `暂存包的应用 ID 为 {staged}，与当前应用 {app_id} 不一致，已拒绝` | :230 |
| `upload.errors.id_mismatch` | `上传包的应用 ID 为 {staged}，与当前应用 {app_id} 不一致，已拒绝安装` | :264 |
| `upgrade.confirm.conflict` | `计划存在冲突，已拒绝执行（见下方冲突清单）` | :307 |
| `upgrade.confirm.checkbox` | `请勾选「我已核对上表差异」复选框后再提交` | :309 |
| `upgrade.confirm.failed` | `切换失败：{error}` | :319-321 | `error` |
| `upgrade.confirm.ok` | `已激活修订 r{revision}（操作编号 {op_id}）` | :322 | 机器值 |
| `rollback.ok` | `已回退到修订 r{revision}（操作编号 {op_id}）` | :343 |
| `rollback.failed` | `回退失败：{error}` | :339-341 |
| `rollback.default_reason` | `WebUI 管理页回退` | :331 |
| `uninstall.msg` | `「{action}」尚未就绪：DeploymentEngine 无卸载/清理 API，未执行任何操作（见 [TODO] 说明）。` | :362-363 | `action`=`「删除数据」`/`「卸载」` |
| `error.404.app` | `应用不存在` | :276、:357、:374 |
| `error.404.rollback` | `应用不存在或无活跃修订，无法回退` | :335 |

---

## 6. 应用管理页（app_pages.py）

### 6.1 状态徽标 `_status_badge`（:237-242）

`deploy.status.active`=`活跃`、`.failed`=`失败`、`.rolled_back`=`已回退`、
`.candidate`=`候选`。
ops 状态映射（:305）：`done`=`完成`、`failed`=`失败`、`pending`=`进行中`。

### 6.2 待办常量（:42-50，[TODO] 长文）

| 消息键 | 原文 |
|---|---|
| `apps.todo.uninstall` | `[TODO] DeploymentEngine 尚无卸载 API（生命周期缺卸载/清理入口）。§6.4 计划语义：默认「卸载」= 移除运行部署 + 撤销授权 + 保留可恢复数据；「删除数据」为显式第二选项。引擎提供该 API 前按钮保持禁用，不假装提交。` |
| `apps.todo.scope` | `[TODO] 应用部署的授权范围（软件 / 账号 / 会话）登记表属阶段五授权装配，apps.db 尚无 session_scope 表；此列保持为空，不以示例填充。` |

### 6.3 应用列表 `render_apps_list`（:245-288）

| 消息键 | 原文 | 位置 |
|---|---|---|
| `apps.list.legend` | `插件应用` | :247 |
| `apps.list.hint` | `安装、版本、依赖、升级、回滚以及部署到哪些软件和账号。软件内部的「应用」页只管理当前账号的授权。` | :248-249 |
| `apps.list.empty` | `暂无已安装应用。上传离线包开始安装第一个应用。` | :252 |
| `apps.list.revision` | `修订 r{revision}` | :258 | `revision` |
| `apps.list.data_version` | `数据 v{version}` | :259 |
| `apps.list.components` | `当前组件：{components}` | :261 |
| `apps.list.no_active` | `无活跃修订` | :264 |
| `apps.list.no_active_meta` | `{count} 条部署记录，均未激活` | :265 | `count` |
| `apps.list.last_failure` | `上次升级失败` | :268 |
| `apps.list.detail` / `.upgrade` | `详情` / `升级` | :271-272 |
| `apps.list.deploy_meta` | `部署记录 {deploy_count} 条 · 可回退版本 {restorable} 个 · 历史修订 r{min}–r{max}` | :274-275 |
| `apps.upload.label` | `上传安装离线包` | :280 |
| `apps.upload.hint` | `离线包为 ZIP，内含 flowerie.app.json 与组件目录（§6.5 flowerie app pack 产物）；上限 {n}MB。上传后先展示安装计划与差异表，再确认切换。` | :282-283 | `n` |
| `apps.upload.submit` | `上传并生成安装计划` | :285 |

### 6.4 操作记录表 `_render_ops_table`（:291-314）

表头：`编号 op_id`、`类型`、`修订`、`尝试`、`状态`、`原因 / 明细`、`时间`（:293-294）；
`ops.trace`=` · 跨插件 trace：`（:300，后接 `<code>` trace_id）、
`ops.outbound`=` · 已发消息 {n} 条（恢复时不自动重发）`（:303）。

### 6.5 应用详情 `render_app_detail`（:331-412）

| 消息键 | 原文 | 位置 |
|---|---|---|
| `detail.legend` | `应用详情 — {app_id}` | :336 |
| `detail.current` | `当前组件和版本` | :340 |
| `detail.deploy_meta` | `部署 {deployment_id} · 激活于 {at}` | :343 |
| `detail.no_components` | `暂无组件` | :346 |
| `detail.no_active_meta` | `该应用有部署记录但无已激活修订（全部候选/失败/已回退）。` | :350 |
| `detail.action.upgrade` / `.scope` / `.uninstall` | `升级` / `部署范围` / `卸载` | :353-355 |
| `detail.failures.legend` | `上次为什么升级失败` | :360 |
| `detail.failures.badge` | `失败` | :366 |
| `detail.failures.at` | `发生时间 {at}` | :368 |
| `detail.failures.empty` | `暂无升级失败记录` | :371 |
| `detail.restore.legend` | `可恢复到哪个版本` | :374 |
| `detail.restore.no_active` | `当前无活跃修订，无可回退目标` | :377 |
| `detail.restore.empty` | `暂无可恢复的旧修订（rolled_back / 旧 active 记录为空）` | :379 |
| `detail.restore.hint` | `按数据情况回退（§6.4 第 4 条）：引擎仅支持回退到上一修订；更早的快照需经显式快照恢复流程。` | :382-383 |
| `detail.restore.one_click` | `可一键回退` | :390 |
| `detail.restore.rollback_reason` | `WebUI 管理页回退到 r{revision}`（表单隐藏字段值，:393） | `revision` |
| `detail.restore.rollback` | `回退到此修订` | :394 |
| `detail.restore.older` | `更早快照：引擎尚不支持任意点恢复 [TODO]，需显式快照恢复流程。` | :401 |
| `detail.ops.legend` | `操作记录（op_id 编号 · 可关联跨插件 trace）` | :405 |
| `detail.ops.empty` | `暂无操作记录` | :410 |

### 6.6 升级页 `render_upgrade_page`（:448-521）

| 消息键 | 原文 | 位置 |
|---|---|---|
| `upgrade.legend` | `升级 — {app_id}` | :459 |
| `upgrade.no_active_hint` | `该应用尚无活跃修订：上传的包将作为首次安装激活。` | :472 |
| `upgrade.upload.label` | `上传新版本离线包` | :477 |
| `upgrade.upload.hint` | `上限 {n}MB；上传后展示差异表，确认后才切换。` | :479 |
| `upgrade.upload.submit` | `上传并生成升级计划` | :481 |
| `upgrade.plan.legend` | `升级计划预览 — {app_id}` | :488 |
| `upgrade.plan.summary` | `计划 {steps} 个步骤 · 差异 {rows} 行（其中 {decision} 项需管理员作决定，已置顶标色）。部署标识 <code>{deployment_id}</code>。` | :498-500 |
| `upgrade.plan.steps` | `计划步骤明细` | :503 |
| `upgrade.confirm.label` | `确认切换`（row-title）/ `二次确认，防误操作`（row-key） | :508 |
| `upgrade.confirm.text` | `我已核对上表差异，确认执行准备切换并激活新修订` | :510 |
| `upgrade.confirm.submit` | `确认切换` | :511 |
| `upgrade.conflict_hint` | `计划存在冲突，拒绝进入准备切换（§6.4 第 1 条）。修正包后重新上传；不会执行任何提交。` | :516-517 |
| `diff.header.category` / `.content` | `差异类别` / `内容` | :438 |
| `diff.decision` | `需作决定` | :440 |
| `diff.category.compatibility` / `.added` / `.replaced` / `.removed` / `.perm_added` / `.perm_removed` / `.binding` / `.scope` | `数据兼容性` / `新增组件` / `组件替换` / `移除组件` / `新增权限` / `移除权限` / `受影响绑定` / `受影响软件/账号/会话` | :174-224 |
| `diff.first_install` | `首次安装：暂无历史数据，不涉及数据迁移` | :174 |
| `diff.dv_same` | `data_version v{v} 与当前一致，旧修订可直接读取新数据` | :179 |
| `diff.dv_up` | `data_version v{old} → v{new}：升级后旧代码无法读取新格式数据，回退需显式确认数据降级` | :182-183 |
| `diff.dv_down` | `data_version v{old} → v{new}：数据格式降级，需确认旧代码兼容当前数据` | :186 |
| `diff.no_perms` | `无声明权限` | :190、:322 |
| `diff.perm_count` | `声明权限 {n} 项` | :325 |

### 6.7 部署范围 `render_app_scope`（:524-566）

表头：`调用别名`、`服务`、`提供方组件`、`消费方组件`、`主版本`（:537-538）；
`scope.hint`（:533-534）、`scope.no_bindings`（:549）、`scope.no_perms`（:559）、
`scope.bindings_title`=`声明权限快照`（:551）、`scope.scope_title`=`授权范围（软件 / 账号 / 会话）`（:562）、
`scope.empty`=`该应用无活跃修订，暂无部署范围可展示`（:529）。

### 6.8 卸载页 `render_app_uninstall`（:569-613）

`uninstall.legend`（:578）、`uninstall.no_active`（:581）、`uninstall.current`=`当前运行部署`（:584）、
`uninstall.default.title`=`默认「卸载」（保留可恢复数据）`（:589）、
`uninstall.default.body`（:590-591）、`uninstall.default.btn`=`卸载（移除部署 + 撤销授权 + 保留数据）`（:594）、
`uninstall.delete.title`=`「删除数据」（显式第二选项）`（:598）、
`uninstall.delete.body`（:599）、`uninstall.delete.confirm`=`再次确认`/`我确认要彻底删除该应用的可恢复数据`（:603-605）、
`uninstall.delete.btn`=`删除数据（不可恢复）`（:606）、
`uninstall.alternative`=`可用的替代操作：回退到上一修订（保留数据，见应用详情页）。`（:610）。

---

## 7. 配置页（config_panel.py + category_constants.py + schema.py）

### 7.1 分类常量（category_constants.py）

`CATEGORY_GROUPS`（:3-9）分组标题 5 条：`cat.group.access_model`=`接入与模型`、
`cat.group.reply`=`回复与互动`、`cat.group.content`=`内容处理`、
`cat.group.context_data`=`上下文与数据`、`cat.group.ops`=`权限与运行维护`；
`CATEGORY_LABELS`（:13-45）30 条（`cat.label.AI`=`AI / Provider 配置`、
`cat.label.Bot`=`基础配置`、`cat.label.Connection`=`QQ / OneBot 连接`、
`cat.label.Behavior`=`行为与回复`、`cat.label.Memory`=`记忆库`、
`cat.label.BlossomMemory`=`花语记忆（默认关闭）`、`cat.label.MCP`=`MCP 工具`、
`cat.label.Vision`=`识图与图片限制`、… 全 30 条见文件 :13-45）。
另有兜底分组 `cat.group.other`=`其他`（config_panel.py:359）。

### 7.2 配置页结构文案（config_panel.py）

| 消息键 | 原文 | 位置 |
|---|---|---|
| `cfg.index.common` | `常用配置` | :333-334 |
| `cfg.index.advanced` | `高级配置` | :336、:367 |
| `cfg.index.advanced_sub` | `互动、内容处理、记忆、权限与运行维护` | :336 |
| `cfg.index.features` | `功能专页` | :339 |
| `cfg.back.home` | `← 返回配置首页` | :346-347 |
| `cfg.back.advanced` | `← 返回高级配置` | :347 |
| `cfg.section.save` | `保存本组` | :85 |
| `cfg.blossom.off` | `总开关为 OFF：开启并保存后，这里会显示模型、密钥与参数配置。` | :81 |
| `cfg.badge.secret` | `密钥` | :377 |
| `cfg.badge.restart` | `需重启` | :379 |
| `cfg.badge.on` / `.off` | `{label} ON` / `{label} OFF` | :153 | `label` |
| `cfg.badge.switch_file_parse` / `.group_upload` | `解析总开关` / `群文件自动解析` | :151 |
| `cfg.row.secret_masked` | `当前：{value}（不显示明文）` | :405 | `value`（掩码） |
| `cfg.row.secret_unset` | `未设置` | :405 |
| `cfg.row.secret_hint` | `密钥不显示明文；留空提交不会覆盖现有值` | :427 |
| `cfg.row.secret_placeholder` | `留空 = 不修改` | :404 |
| `cfg.row.clear_search_key` | `清除专用 Key，复用聊天 Key` | :430 |
| `cfg.row.clear_key` | `清除已保存的密钥` | :433 |
| `cfg.row.restart_hint` | `已保存到 .env，部分配置将在服务器重启后生效` | :435 |
| `cfg.row.saved` | 见 §15 config_panel mixin |

`_FEATURE_PAGES`（:316-318）：`files`=`文件解析`、`search`=`网页搜索`、
`automation`=`自动化`、`plugins`=`插件`（与 `nav.tab.*` 同文，可复用）。

### 7.3 MCP 编辑器（config_panel.py:156-313）

| 消息键 | 原文 | 位置 |
|---|---|---|
| `mcp.auth.none` / `.bearer` / `.api_key` / `.header` / `.basic` | `无认证` / `Bearer Token` / `API Key（自定义 header 名）` / `自定义 Header` / `Basic Auth` | :157-163 |
| `mcp.auth.configured` | `{kind}（已配置）` | :177 | `kind` |
| `mcp.editor.edit` / `.add` | `编辑` / `添加` | :199-202（legend 前半） |
| `mcp.editor.legend` | `{title} MCP 服务器` | :294 | `title` |
| `mcp.field.name` / `.placeholder` | `名称` / `如 github` | :297-298 |
| `mcp.field.url` / `.placeholder` | `地址` / `https://mcp.example.com/mcp` | :299-300 |
| `mcp.field.tools` / `.placeholder` | `工具白名单` / `web_search, fetch_page（逗号分隔，留空=放行所有）` | :301-302 |
| `mcp.field.timeout` | `超时（秒）` | :303 |
| `mcp.field.enabled` | `启用` | :305 |
| `mcp.field.auth_type` | `认证方式` | :268 |
| `mcp.field.token` | `Token / 值` | :271 |
| `mcp.field.header` / `.placeholder` | `Header 名` / `X-API-Key（api_key）或自定义 header 名` | :274-276 |
| `mcp.field.username` / `.placeholder` | `Basic 用户名` / `basic 用户名（非密钥，可回显）` | :277-279 |
| `mcp.field.password` / `.placeholder` | `Basic 密码` / `basic 密码` / `********（留空保持原值）` | :280-282、:264-266 |
| `mcp.field.clear` | `清除密钥` | :283 |
| `mcp.field.clear_hint` | `勾选后保存将删除已保存的密钥` | :286 |
| `mcp.card.tools` | `{n} 个工具` / `全部工具` | :212-216 |
| `mcp.card.enabled` / `.disabled` | `已启用` / `已停用` | :219 |
| `mcp.card.toggle_on` / `.toggle_off` | `启用` / `停用` | :220 |
| `mcp.card.test` / `.edit` / `.delete` | `测试` / `编辑` / `删除` | :235-240 |
| `mcp.card.auth` | `认证：` | :224 |
| `mcp.form.hint` | `名称唯一；地址支持 http(s)/SSE；工具白名单逗号分隔（留空=放行所有工具）；超时秒。认证：先选方式再填对应字段；密钥框留空 = 保持原值，勾选「清除密钥」才会删除` | :288-289 |
| `mcp.form.save` / `.add_server` | `保存` / `添加服务器` | :292 |

### 7.4 schema.py 配置键描述（**动态注入的最大语料**）

`src/config_store/schema.py` 共 235 个 `_key(...)` 声明，其中 **241 条 STRING 含中文**
（2,890 字符）[CODE]，全部经 `c["description"]` 渲染到配置行 row-title（config_panel.py:438）。

**迁移口径建议**：键命名 `config.key.{KEY}.description`（如 `config.key.AI_ENABLED.description`），
 enum 选项（`options`）若含中文展示值另列 `config.key.{KEY}.option.{value}`。
 全量清单 = schema.py 内 `description=` 字符串，本轮不逐条展开（L1 建模时按
 `_key(...)` 注册表程序化生成键清单，避免手抄漏项）。
 [INFERENCE] enum options 目前多为英文协议值（如 `CONFIG_GROUP_UPLOAD_MODE` 等），需 L1 逐条核。

---

## 8. 人格页（persona.py）

| 消息键 | 原文 | 位置 |
|---|---|---|
| `persona.err.unset` | `人格系统未接入（persona_manager 未注入）` | :16 |
| `persona.err.empty` | `人格库为空（内置预设播种失败）` | :18 |
| `persona.default.legend` | `默认人格（Default Persona）` | :27 |
| `persona.default.label` | `兜底人格` | :29 |
| `persona.default.hint` | `没有设置全局人格、且该群没有群聊人格时，使用此兜底人格；保存后<strong>立即生效</strong>（热更新，无需重启），并写入 .env 的 PERSONA_DEFAULT` | :32-33 |
| `persona.default.save` | `保存默认人格` | :35 |
| `persona.config.legend` / `.save` | `人格配置` / `保存人格配置` | :44-47 |
| `persona.rules.legend` | `管理员补充发言规则（Admin Response Rules）` | :57 |
| `persona.rules.hint` | `每行一条，追加在所有生效人格的发言规则之后：示例：<br><pre>…</pre><b>不能覆盖安全策略</b>：运行时记忆校验 / 注入清洗 / 预算限制等不受此文本影响。` | :58-63 |
| `persona.rules.placeholder` | `每条规则占一行` | :65 |
| `persona.rules.save` | `保存发言规则` | :66 |
| `persona.rules.current` | `当前规则（{n} 条）：` | :68 | `n` |
| `persona.group_rules.legend` | `群专属发言规则（按群覆盖；留空＝回退全局）` | :80 |
| `persona.group_rules.hint` | `优先级：群专属 &gt; 管理员补充规则 &gt; 内置默认。` | :81 |
| `persona.group_rules.th_gid` / `.th_rules` | `群号` / `规则（多行）` | :83 |
| `persona.group_rules.save` | `保存` | :87 |
| `persona.explain.legend` | `自定义人格 与 自定义 Prompt 的区别` | :93 |
| `persona.explain.persona` | `自定义人格 = 换身份（我是谁）` | :95 |
| `persona.explain.persona_body` | `完整的独立人格资源：身份 / 背景 / 性格 / 说话风格 / 词库，整段替换，互相独立（花璃 / 亚托莉 / 雪风 / 任意设计）。在上方「人格列表」创建与命名，之后可在「默认人格」「全局人格」「群聊人格」中选用。` | :96-98 |
| `persona.explain.prompt` | `自定义 Prompt = 加补充（要注意什么）` | :101 |
| `persona.explain.prompt_body` | `一段附加文本，叠加在当前生效人格之上，不改身份：比如"本群聊游戏请带攻略""本群禁止剧透"。在下方「群聊自定义 Prompt」按群读写，与 /prompt 命令同一存储。` | :102-104 |
| `persona.explain.both` | `两者可同时生效` | :107 |
| `persona.explain.both_body` | `注入顺序：人格块（身份）→ 全局风格规则 → 记忆协议 → 自定义 Prompt（补充）→ 安全声明 → 群聊记录。…` | :108-110 |
| `persona.prompt.legend` | `群聊自定义 Prompt（按群读写）` | :121 |
| `persona.prompt.hint` | `自定义 Prompt 作为人格补充注入（优先级低于安全规则）；群 Prompt &gt; 全局 Prompt &gt; 人格自带设定。与 /prompt 命令同一存储，管理员可读写` | :122-123 |
| `persona.prompt.global_summary` | `全局自定义 Prompt（{n} 字）` / `（未设置）` | :125-126 | `n` |
| `persona.prompt.content` | `内容` | :129-131 |
| `persona.prompt.save_global` / `.reset_global` | `保存全局 Prompt` / `重置（恢复默认）` | :133-134 |
| `persona.prompt.group_summary` | `按群 Prompt（群 {gid}：{n} 字）` / `（输入群号后读写）` | :137-138 | `gid`、`n` |
| `persona.prompt.view` | `查看某群 Prompt` | :142-145 |
| `persona.prompt.view_btn` | `查看` | :146 |
| `persona.prompt.gid` | `群号` | :148 |
| `persona.prompt.group_hint` | `先在上方输入群号点「查看」载入该群当前 Prompt 再编辑；保存/重置只作用于填写的群，与其他群完全隔离` | :154-155 |
| `persona.prompt.save_group` / `.reset_group` | `保存本群 Prompt` / `重置本群` | :157-158 |
| `persona.global.legend` | `全局人格（Global Persona）` | :169 |
| `persona.global.label` | `当前全局人格` | :171 |
| `persona.global.hint` | `没有群聊特殊设置时，所有群使用全局人格；删除群绑定时自动回退到这里` | :174 |
| `persona.global.save` | `保存全局人格` | :176 |
| `persona.edit.legend_new` / `.legend_edit` | `新建人格` / `编辑人格：{name}` | :192 | `name` |
| `persona.edit.id` / `.id_hint` | `人格 ID` / `创建后不可修改` | :197、:188 |
| `persona.edit.name` / `.description` / `.system_prompt` / `.vocabulary` / `.behavior` / `.style` | `名称` / `简介` / `system_prompt（人格核心文本）` / `词库参考` / `行为规则` / `回复风格` | :200-217 |
| `persona.edit.vocab_hint` | `选填；非空且未被 system_prompt 包含时作为「【词库参考】」段注入` | :212 |
| `persona.edit.save` / `.cancel` | `保存人格` / `取消` | :219-220 |
| `persona.list.legend` | `人格列表（Persona 资源库）` | :259 |
| `persona.list.builtin` / `.global` / `.n_groups` | `内置` / `全局` / `{n} 个群` | :230-236 |
| `persona.list.edit` / `.set_global` / `.delete` / `.new` | `编辑` / `设为全局` / `删除` / `新建人格` | :243-261 |
| `persona.group.legend` | `群聊人格（Group Persona）` | :287 |
| `persona.group.bind` | `绑定人格到群` | :289 |
| `persona.group.bind_btn` | `绑定` | :295 |
| `persona.group.hint` | `优先级：本群人格 &gt; 全局人格 &gt; 内置默认；解除绑定自动回退` | :296 |
| `persona.group.current` | `当前绑定` | :298 |
| `persona.group.unbind` | `解除绑定（回退全局）` | :281 |
| `persona.group.empty` | `暂无群聊人格绑定` | :285 |

---

## 9. 知识 / 画像（knowledge.py / profiles.py）

### 9.1 knowledge.py

`knowledge.err`=`群聊知识系统未接入（meme_manager 未注入）`（:12）、
`knowledge.legend`=`群聊梗/黑话知识（Group Meme Knowledge）`（:15）、
`knowledge.view.label`=`查看指定群的知识`（:17）、
`knowledge.view.hint`=`知识按群完全隔离：查看/编辑/删除都只作用于输入的群，其他群的数据不可见`（:23）、
`knowledge.view.meta`=`当前群 {gid}：共 {count} 条（上限 {max}）`（:25）、
`knowledge.search.legend`=`搜索`（:33）、`knowledge.search.placeholder`=`按词条/含义搜索`（:38）、
`knowledge.search.btn`=`搜索`（:39）、`knowledge.search.all`=`全部`（:40）、
`knowledge.add.legend`=`新增知识（管理员手动）`（:46）、
字段：`词条`/`含义`/`例句`/`可信度`（:49-63）、
`knowledge.add.confidence_low/medium/high`=`低`/`中`/`高`（:61-63）、
`knowledge.add.hint`=`知识只是「群聊知识」不是绝对事实；高可信需群内长期使用/多来源验证`（:64）、
`knowledge.add.submit`=`添加知识`（:65）、
`knowledge.entry.confidence`=`可信度：{label}`（:90）、`knowledge.entry.disabled`=`停用`（:91）、
`knowledge.entry.meta`=`来源：{source} · 更新：{at}`（:93-94）、
`knowledge.entry.examples`=`例句：{examples}`（:96）、
`knowledge.entry.edit`=`编辑知识`（:97）、`knowledge.entry.save`=`保存`（:111）、
`knowledge.entry.delete`=`删除`（:116）、
`knowledge.status.active`/`.inactive`=`活跃`/`停用`（:85）、
`knowledge.list.legend`=`知识列表`（:123）、
`knowledge.list.empty_search`=`搜索「{q}」无结果。`（:120 | `q`）、
`knowledge.list.empty`=`该群暂无知识，可使用上方表单添加。`（:120）、
`knowledge.list.clear`=`清空本群全部知识`（:127）、
`knowledge.config.legend`=`群聊知识配置`（:135）、`knowledge.config.save`=`保存知识配置`（:139）。

### 9.2 profiles.py

`profiles.err`=`群友画像未开启（PROFILE_ENABLED=false）；开启后每日摘要会自动提炼画像`（:63）、
`profiles.legend`=`群友画像（Member Profile：性格/喜好/个人生活/特点）`（:65）、
`profiles.view.label`=`查看指定群的画像`（:67）、
`profiles.view.btn`=`查看`（:72）、
`profiles.view.hint`=`画像按群隔离，由每日摘要自动提炼，也可在此手工修正`（:73）、
`profiles.groups_meta`=`有画像的群：`（:76）、
`profiles.member_fallback`=`用户 {uid}`（:27 | `uid`）、
`profiles.member.empty`=`该群友暂无画像字段。`（:48）、
`profiles.member.save`=`保存`（:44）、`profiles.member.updated`=`上次更新 {ts}`（:45 | `ts`）、
`profiles.member.delete`=`删除该群友画像`（:54）、
`profiles.header`=`当前群 {gid}：已建档 {count} 位群友（注入对话的活跃成员上限见 PROFILE_MAX_MEMBERS）`（:105-106）、
`profiles.empty`=`该群暂无画像记录。`（:109）、
`profiles.clear.legend`=`清空本群画像`（:87）、
`profiles.clear.hint`=`删除本群全部画像（不可恢复）；单人删除请用卡片内的按钮`（:90）、
`profiles.clear.btn`=`清空本群画像`（:91）、
`profiles.config.legend`=`画像配置`（:98）、`profiles.config.save`=`保存配置`（:101）。

---

## 10. 私聊 / 群管理 / QQ空间 / 昵称

### 10.1 private_chat.py

`private.state_on`/`.off`=`已开启`/`未开启`（:14）、
`private.allow_empty`=`（空：仅 ADMIN_QQ_IDS 可私聊）`（:15）、
`private.admin_empty`=`（未配置管理员）`（:16）、
`private.table_th`=`QQ`/`记忆条数`/`操作`（:30）、
`private.clear_btn`=`清空私聊记忆`（:25）、
`private.empty`=`还没有私聊记录（只统计有记忆的用户）。`（:32）、
`private.title`=`私聊状态`（:36）、
`private.summary`=`开关：{state}　冷却：{n} 秒　上下文：{n} 条　记忆：{onoff}`（:37-42）、
`private.allow_label`=`允许私聊 QQ：`（:38）、`private.admin_label`=`管理员（自动允许）：`（:38）、
`private.hint`=`私聊与群聊完全隔离：每位 QQ 用独立的虚拟会话 key（负数）存上下文/记忆/预算，互不可见。开关与冷却等配置在 配置 · 私聊。`（:39-40，内含链接文案 `配置 · 私聊`）、
`private.allowlist_title`=`允许名单`（:43）、
`private.allowlist_hint`=`每行一个 QQ，或用逗号分隔；留空表示只允许 ADMIN_QQ_IDS。`（:44）、
`private.allowlist_save`=`保存允许名单`（:47）、
`private.users_title`=`私聊用户`（:48）。

### 10.2 admin.py

`admin.err.disabled`=`群管理控制台未开启（ADMIN_CONSOLE_ENABLED=false）`（:14）、
`admin.err.no_ops`=`当前网关未提供群管理能力（Adapter 未实现）`（:17）、
`admin.legend`=`群管理操作（Bot 管理员）`（:28）、
`admin.op.label`=`选择操作`（:30）、`admin.op.hint`=`操作清单与 NapCat OneBot11 群管动作一一对应`（:34）、
`admin.gid.label`/`.placeholder`=`群号`（:35-38）、
`admin.user.label`/`.placeholder`=`成员 QQ 号`/`成员 QQ 号（需要时填）`（:39-42）、
`admin.extra.label`=`额外参数`（:43）、
`admin.extra.duration`=`禁言秒数（0=解除）`（:46）、`admin.extra.card`=`群名片（空=清除）`（:47）、
`admin.extra.group_name`=`新群名称`（:48）、`admin.extra.title`=`头衔（空=清除）`（:49）、
`admin.extra.hint`=`禁言填秒数；名片/群名/头衔按需填写；其余操作留空即可`（:50）、
`admin.danger.legend`=`危险操作选项`（:51-52）、
`admin.danger.reject`=`踢人时拒绝再次加群`（:55）、`admin.danger.dismiss`=`群主身份时解散群`（:57）、
`admin.submit`=`执行操作`（:59）、
`admin.ops.legend`=`操作清单`（:63）、`admin.ops.need_user`=`（需要成员 QQ 号）`（:69）。
> 操作 label/desc 来自 `GroupAdminService.OPERATIONS`（动态数据源，见 §17）。

### 10.3 qzone.py

`qzone.err`=`QQ空间功能未开启（QZONE_ENABLED=false）`（:43）、
`qzone.last_tid`=`上一条说说 tid：`（:49）、
`qzone.legend`=`发表说说（QQ空间）`（:58）、
`qzone.content.label`/`.placeholder`=`说说正文`/`想说点什么…（最多 2000 字）`（:60-63）、
`qzone.images.label`/`.hint`=`图片（每行一个）`/`支持 本地绝对路径（自动转 file://）/ file:// / http(s):// / base64://；最多 9 张`（:64-69）、
`qzone.right.label`=`查看权限`（:71）、`qzone.right.hint`=`16/128 需在下方填写权限对象 QQ 号`（:74）、
`qzone.target.label`/`.placeholder`=`权限对象`/`QQ号，逗号分隔（权限 16/128 时必填）`（:75-78）、
`qzone.submit`=`发表说说`（:79）、
`qzone.history.legend`=`本机发布历史（{n} 条）`（:85 | `n`）、
`qzone.history.empty`=`暂无记录。此处显示通过本机面板发布的说说。`（:90）、
`qzone.entry.title`=`发布记录`（:28）、`qzone.entry.meta`=`权限 {r} · {n} 图`（:29）、
`qzone.entry.no_content`=`（无正文）`（:34）、`qzone.entry.delete`=`删除`（:32）。
> 权限选项 `rights` 的 label 来自 `QzoneService.UGC_RIGHTS`（动态数据源）。

### 10.4 nicknames.py

`nicknames.group_level`=`群级`（:41）、`nicknames.card.label`=`群昵称`（:45）、
`nicknames.card.placeholder`=`留空恢复默认`（:47）、`nicknames.gid_fallback`=`—`（:36）、
`nicknames.title`=`群特色昵称（× 人设隔离）`（:73）、
`nicknames.default`=`全局默认：`（:74）、
`nicknames.rule`=`群绑定人设后，唤名随当前人设联动（人设命中 → 群级 → 默认）`（:75）、
`nicknames.empty`=`还没有配置。可使用下方表单新增一条昵称。`（:51）、
`nicknames.save_all`=`保存全部修改`（:53）、
`nicknames.picker.title`=`新增 / 覆盖`（:61）、`nicknames.picker.hint`=`昵称留空＝删除该条目`（:62）、
`nicknames.picker.gid`/`.placeholder`=`群号`（:64）、`nicknames.picker.persona`/`.persona_none`=`人格`/`（群级）`（:57、:66）、
`nicknames.picker.nickname`/`.placeholder`=`昵称`/`昵称（留空删除）`（:67）、
`nicknames.picker.submit`=`添加 / 覆盖`（:68）、
`nicknames.footer_hint`=`昵称注入该群 AI 提示词的【本群专属称呼】段；≤20 字，自动剥离控制字符；留空＝恢复默认（删除该条目）。`（:80-81）、
`nicknames.refresh`=`刷新`（:81）、`nicknames.gid_prefix`=`群 `（:44）。

---

## 11. 插件页（plugins.py / plugin_dsl.py / plugin_webui.py）

### 11.1 plugins.py（插件管理 tab）

`plugin.webui_links.legend`=`Plugin WebUI`（:29，英文段保留）、
`plugin.help_hint`=`📖 新手文档（10 分钟上手） · 完整插件参考`（:38-39，两条链接文案）、
`plugin.protection.legend`=`插件保护措施（Plugin Protection）`（:42）、
`plugin.protection.normal`=`Normal（推荐：完整限制）`（:11）、
`plugin.protection.relaxed`=`Relaxed（放宽非必要限制）`（:12）、
`plugin.protection.unsafe`=`Unsafe（仅可信插件 · 作者概不负责）`（:13）、
`plugin.protection.note`（:45-49 长文，与 `_PROTECTION_WARN` :14-18 同文，
 L1 须合一）、`plugin.protection.save`=`保存保护级别`（:50）、
`plugin.list.legend`=`插件列表（Plugin Registry）`（:102）、
`plugin.list.hint`=`本地目录中放入插件后点「刷新扫描」即可发现；发现 ≠ 自动执行：新插件默认禁用，由管理员明确启用并批准权限。`（:103-104）、
`plugin.list.refresh`=`刷新扫描插件目录`（:106）、
`plugin.list.empty`=`暂无插件。可刷新目录或在下方导入。`（:108）、
`plugin.card.runtime`=`已启用 · {status}`/`禁用 · {status}`（:63-65 | `status` 动态）、
`plugin.card.manifest_invalid`=`manifest 无效`（:61）、
`plugin.card.perms`=`声明权限：… · 已批准：… · 来源：…`（:70-72 | 动态值）、
`plugin.card.no_perms`=`该插件未声明任何权限`（:79）、
`plugin.card.enable_title`=`批准权限后启用：`（:83）、`plugin.card.enable`=`启用插件`（:84）、
`plugin.card.disable`=`禁用插件`（:90）、`plugin.card.uninstall`=`卸载（删除文件与注册）`（:95）、
`plugin.import.legend`=`导入插件`（:113）、
`plugin.import.hint`=`支持：本地 ZIP 包（含 manifest.json）或单个 manifest.json（声明式 JSON 插件）。安装后默认禁用，需手动启用并批准权限。`（:114-115）、
`plugin.import.file_label`=`本地文件：`（:117）、`plugin.import.upload`=`上传并安装`（:119）、
`plugin.import.url_label`=`URL：`（:121）、`plugin.import.download`=`下载并安装`（:124）、
`plugin.import.ssrF_hint`=`下载受到 SSRF 防护（拒绝内网/回环/私网/重定向）、大小上限、超时与 Content-Type/扩展名检查。`（:125-126）、
`plugin.sysconfig.legend`=`插件系统配置`（:144）、`plugin.sysconfig.save`=`保存插件系统配置`（:146）、
`plugin.sysconfig.hint`=`PLUGIN_PROTECTION 由上方保护措施开关管理；插件目录为配置项 PLUGIN_DIR（默认 ./plugins，需重启生效）。`（:147-148）。

### 11.2 plugin_dsl.py（**宿主渲染的兜底文案**——插件页可见文本）

| 消息键 | 原文 | 位置 |
|---|---|---|
| `dsl.fallback.depth` | `组件嵌套过深` | :53 |
| `dsl.fallback.render` | `组件渲染失败` | :61 |
| `dsl.image.unsupported` | `图片地址不受支持` | :146 |
| `dsl.field.unknown` | `未知字段类型` | :264 |
| `dsl.form.submit_default` | `提交` | :276（按钮默认文本） |
| `dsl.node.fallback` | `<p class="hint">{str(dsl)}</p>` | :43（非 dict DSL 的安全降级，文本为**插件内容**） |

> DSL 的其余文本（heading/text/badge/table/stats/form label 等）全部来自插件返回的
> 结构化 dict，属**插件作者文案**，翻译层若做须走插件 locale，不能由宿主替换（见 §17）。

### 11.3 plugin_webui.py

`plugin.doc_title` / `plugin.hook_error` / `plugin.nav.aria` 见 §1.3。

---

## 12. 外观 / 背景 / 主题（appearance.py / background.py / theme.py）

### 12.1 theme.py `THEMES`（:43-66，7 主题 × label+desc）

| 消息键 | label | desc |
|---|---|---|
| `theme.default` | `默认` | `清爽的蓝灰配色` |
| `theme.dark` | `深色` | `夜航控制台 · 鸢尾紫` |
| `theme.light` | `浅色` | `冷灰底色与鸢尾紫` |
| `theme.sakura` | `Sakura` | `浅粉底色与玫瑰色` |
| `theme.ocean` | `Ocean` | `海蓝底色与深蓝色` |
| `theme.forest` | `Forest` | `浅绿底色与常青色` |
| `theme.amoled` | `AMOLED` | `纯黑背景与浅紫色` |

### 12.2 appearance.py

`appearance.theme.legend`=`主题`（:40）、`appearance.theme.hint`=`主题与背景在保存外观设置后生效。`（:42）、
`appearance.theme.current`=`当前生效`（:25）、
`appearance.panel_opacity.label`=`面板不透明度`（:43）、
`appearance.panel_opacity.saved`=`已保存：{n}%`（:47 | `n`）、
`appearance.panel_opacity.hint`=`适用于日志、配置和结果卡片。100% 为实底，调低数值会透出更多背景。`（:48）、
`appearance.panel_style.label`=`卡片效果`（:50）、
`appearance.panel_style.clear`=`纯透明（淡入淡出）`（:53）、
`appearance.panel_style.glass`=`液态玻璃（磨砂）`（:54）、
`appearance.bg_color.legend`=`背景颜色（跟主题绑定）`（:58）、
`appearance.bg_color.swatch_title`=`当前主题背景色`（:60）、
`appearance.bg_color.label`=`自定义颜色`（:61）、
`appearance.bg_color.placeholder`=`#RRGGBB 或 253,238,243，留空=用主题默认`（:62）、
`appearance.bg_color.title`=`留空=用当前主题默认背景；想自定义填入 #RRGGBB 或 R,G,B / rgb(r,g,b)`（:63）、
`appearance.bg_color.hint`（:64-65 长文）、
`appearance.bg_image.legend`=`背景图片`（:68）、`appearance.bg_image.label`=`上传背景图`（:70）、
`appearance.bg_image.hint`（:71-72）、`appearance.bg_image.alt`=`当前背景图`（:35）、
`appearance.bg_image.opacity_label`=`背景图不透明度`（:75）、
`appearance.bg_image.opacity_saved`=`已保存：{n}%`（:79 | `n`）、
`appearance.preview_crop`=`预览裁剪`（:83）、`appearance.save`=`保存外观设置`（:85）、
`appearance.delete_image`=`删除背景图片`（:89）、`appearance.restore`=`恢复默认主题`（:91）。

### 12.3 background.py

`bg.mode.auto`=`智能适配`、`bg.mode.cover`=`焦点铺满`、`bg.mode.contain`=`完整显示`、
`bg.mode.soft`=`完整显示＋柔化补边`（MODES :7）、
`bg.device.desktop`=`电脑`、`bg.device.mobile`=`手机`（DEVICES :8）、
`bg.crop.preview_draft`=`预览` / `.preview_saved`=`已保存的效果`（:126）、
`bg.crop.keep`=`铺满保留约 {percent}`（:126 | `percent`）、
`bg.crop.section_title`=`{device}背景`（:127 | `device`）、
`bg.crop.mode_label`=`显示模式`（:128）、
`bg.crop.focus_label`=`焦点 X, Y（%）`（:130）、
`bg.crop.protect_label`=`保护区域 左, 上, 右, 下（%，可留空）`（:132）、
`bg.crop.protect_placeholder`=`例如 25, 10, 75, 55`（:134）、
`bg.crop.hint`=`坐标从原图左上角算起。电脑以 16:9 预览，手机以 390×844 预览。实际裁切随窗口变化。先保存新图片，之后可预览未保存的裁剪设置。`（:137-138）、
`bg.error.mode`=`显示模式无效`（:13）、`bg.error.coords`=`坐标必须是 0～100 的百分比`（:17）、
`bg.error.rect`=`保护区的右下坐标必须大于左上坐标`（:20）。

---

## 13. 日志 / 用户状态 / 文件解析（logs.py / account.py / file_parse.py）

### 13.1 logs.py

`logs.count`=`最近 {n} 条`（:22 | `n`）、`logs.opacity.label`=`面板不透明度`（:25）、
`logs.opacity.apply`=`应用`（:29）、`logs.refresh`=`刷新`（:30）、
`logs.title`=`运行日志`（:31）、`logs.empty`=`暂无运行日志。`（:20）。

### 13.2 account.py（用户状态 tab）

`account.err`=`用户状态页未接入`（:11）、`account.badge_admin`=`当前管理员`（:17）、
`account.credential_source`=`凭据来源`（:18）、
`account.change.title`=`修改登录账号`（:20）、`account.change.username`/`.password`/`.current`=`新用户名`/`新密码`/`当前密码`（:25-32）、
`account.change.placeholders`（:26、:29、:32 三条）、`account.change.submit`=`修改账号`（:34）、
`account.change.hint`（:35-36 长文）、
`account.unregister.title`=`注销账号`（:38）、`account.unregister.placeholder`=`输入当前密码确认注销`（:44）、
`account.unregister.submit`=`注销账号`（:46）、
`account.unregister.hint`（:47-50 长文，含 `<code>WEB_UI_USERNAME</code>` 等机器标识）、
`account.sys.legend`=`服务器状态`（:57）、行标签 `平台`/`架构 / 主机`/`Python`/`内存占用`/`CPU 负载`（:58-68）、
`account.sys.memory_hint`=`MemTotal / MemAvailable（/proc/meminfo）`（:66）、
`account.sys.load_hint`=`/proc/loadavg 1 分钟`（:69）、
`account.mcp.legend`=`MCP 工具状态`（:84、:90）、`account.mcp.tools`=`{n} 个工具`（:79 | `n`）、
`account.mcp.breaker`=`熔断：{state}`（:80 | `state`）、
`account.mcp.on_hint`=`MCP 已启用；以上为各 server 已同步工具数与熔断状态`（:86）、
`account.mcp.off_hint`=`MCP 未启用（在「配置」页设置 MCP_ENABLED=true 并配置 server）`（:91-92）、
`account.api.legend`=`API 厂商连接状态（连通性测试）`（:98）、
`account.api.card.*` 8 个厂商卡：`DeepSeek（聊天主厂商）`/`视觉识图`/`引战检测（关键词预筛）`/`喜好提取`/`语义引战检测`/`向量模型（花语记忆）`/`重排模型（花语记忆）`/`DeepSeek 搜索（原生）`（:99-106）、
`account.api.hint`=`发送 ping 请求验证模型连通性。`（:107）、
`account.api.key_set`=`已配置 Key`（:124）、`account.api.loopback`=`本机回环 · 免密钥`（:127）、
`account.api.key_unset`=`未配置 Key`（:129）、`account.api.disabled`=`未启用`（:131）、
`account.api.test`=`连通性测试`（:138）、`account.api.url_model`=`地址：… · 模型：… · Key：…`（:142-144）。

> `api_status` 的 label/note 由 account_panel mixin 注入（§15），含 `回退 DeepSeek`、
> `仍是模板值，请填真实 Key` 等可译短语。

### 13.3 file_parse.py

`file_parse.formats.enabled`=`已启用`、`.disabled`=`已关闭`、`.missing`=`缺少依赖`（:9-11）、
`file_parse.result.title`=`提取结果 · {filename}`（:16 | `filename` **用户内容**）、
`file_parse.result.truncated`=`文本超过上限，已截断。`（:17）、
`file_parse.result.empty`=`文件中没有可提取的文本。`（:19）、
`file_parse.title`=`上传试解析`（:23）、`file_parse.formats.aria`=`格式状态`（:24）、
`file_parse.hint`=`使用已保存的设置。最多 {n} 字节。试解析只提取文本，不会发送给模型。`（:25-26 | `n`）、
`file_parse.file_label`=`选择文件`（:28）、`file_parse.submit`=`提取文本`（:30）。

---

## 14. 搜索 / 自动化（search_panel.py / automation_panel.py / web_search.py）

### 14.1 web_search.py ENGINE_LABELS（:46-52，5 条）

`engine.ddg`=`DuckDuckGo · HTML`、`engine.ddg-lite`=`DuckDuckGo · Lite`、`engine.bing`=`Bing`、
`engine.searxng`=`SearXNG · 元搜索（公共实例）`、`engine.deepseek-native`=`DeepSeek · 原生搜索（服务端工具）`。

### 14.2 search_panel.py（网页搜索 tab）

`search.err`=`搜索服务未接入。`（:35）、
`search.hint.on`=`AI 搜索已开启，模型可自主调用 web_search / web_fetch。`（:37）、
`search.hint.off`=`AI 搜索未开启，可在「自动化」页打开 AI_SEARCH_ENABLED。`（:39）、
`search.probe.empty`=`无结果，可尝试其他关键词。`（:54）、
`search.probe.legend`=`试搜结果（实际命中引擎 {engine}，{n} 条{，缓存}）`（:58-61 | `engine`、`n`、缓存标记）、
`search.probe.failed`=`试搜失败`（:64）、
`search.test.legend`=`引擎自检结果`（:85）、
`search.test.badge_ok`=`通过`、`.badge_fail`=`失败`（:72）、
`search.test.detail`=`{n} 条结果`（:73）、
`search.test.budget`=` · 本次耗时 {s} 秒 · 预算 {b} 秒`（:75）、
`search.test.native_note`=`（完整模型回合，使用较长预算）`（:77）、
`search.panel.legend`=`试搜 / 自检`（:90）、
`search.query.label`=`试搜关键词`（:92）、`search.engine.label`=`优先引擎`（:94）、
`search.engine.auto`=`自动（按当前顺序）`（:96）、`search.probe.submit`=`试搜`（:97）、
`search.probe.hint`=`指定引擎失败时会按当前顺序回退。`（:98）、
`search.test.title`=`逐引擎自检`（:100）、`search.test.hint`=`逐个试搜当前顺序中的引擎。DeepSeek 原生搜索会产生费用。`（:101）、
`search.test.submit`=`开始自检`（:102）、
`search.overview.order`=`当前执行顺序`（:213）、
`search.overview.source_literal`=`字面配置` / `.source_auto`=`自动编排`（:175）、
`search.overview.reason_*`（:177-185 五条：`付费搜索已关闭，执行链只使用免费引擎。` 等）、
`search.paid.title`=`付费搜索`（:216）、`search.paid.on`/`.off`=`已启用`/`已关闭`（:217）、
`search.paid.hint_*`（:218 两条）、`search.paid.toggle_off`/`.toggle_on`=`关闭`/`启用`（:223 + `付费搜索` 组合）、
`search.engine.status.*`=`可用`/`冷却中`/`上次失败`（:195-200）、
`search.engine.in_chain`=`✓ 在执行链中`/`未加入执行链`（:203）、
`search.engine.cost`=`每次搜索消耗一个模型回合（按 token 计费）`（:202）、
`search.engine.legend`=`引擎状态`（:225）、
搜索结果卡的 title/url/snippet 为**动态外部内容**（不翻译本体，`_t` 转义）。

### 14.3 automation_panel.py（自动化 tab）

`automation.hint`=`AI 内置工具默认全部关闭——打开对应开关后，模型才能在对话中自主调用 QQ空间 / 群管理 / 记忆 / 搜索工具。保存即刻生效（写入 .env）。`（:35-36）、
`automation.title`=`自动化（AI 内置工具层）`（:38）、
`automation.legend.ai`=`AI 工具与执行条件`（:41）、`automation.legend.qzone`=`QQ空间参数`（:41）、
`automation.save`=`保存自动化配置`（:44）。

---

## 15. 处理器层消息（webui_panels/*，msg 回显 / JSON error）

> 这些字符串经 `?msg=`/`err=` 查询参数或 JSON body 回显到 `render_message` /
> 页面 msg 区，**是可见文本**，全部需迁移。命名空间 `api.*` / `toast.*`。

### 15.1 auth_panel.py

`auth.err.rate_limit`=`登录尝试过多，请稍后再试`（:23）、`auth.err.bad_request`=`请求格式错误`（:27）、
`auth.err.invalid`=`用户名或密码错误`（:35、:157）、`auth.err.unauthorized`=`未认证`（:66-130 多处）、
`register.closed`=`系统已完成初始化，公开注册已关闭（攻击者无法再自建管理员账号）`（:47）、
`register.closed_html`=`系统已完成初始化，公开注册已关闭。修改账号请用现有账号登录后，到「用户状态」页操作。`（:163-164）、
`register.closed_short`=`系统已完成初始化，公开注册已关闭。`（:172）、
`register.err.name`/`.password` 等（register_user 返回消息，ConfigService 层）。

### 15.2 account_panel.py

`account.cred.db`=`settings.db 注册账号`、`account.cred.env`=`.env 初始配置`（:46-47）、
`account.cred.loopback`=`本机回环模型（免密钥）`、`.third_party`=`第三方厂商（聊天主厂商）`（:80）、
`account.cred.fallback`=`回退 DeepSeek`（:84-92）、`account.cred.vision`=`视觉识图`（:88）、
`account.cred.toxic`=`引战检测（关键词预筛）`（:95）、`account.cred.pref`=`喜好提取`、
`account.cred.semantic_toxic`=`语义引战检测`、`account.cred.embedding`=`向量模型（花语记忆）`、
`account.cred.reranker`=`重排模型（花语记忆）`、`account.cred.search`=`DeepSeek 搜索（原生）`、
`account.cred.search_off`=`已禁用（付费搜索关闭）`、`account.cred.search_auto`=`未配置（自动使用免费引擎）`、
`account.cred.template`=`仍是模板值，请填真实 Key`、`account.cred.set`=`已配置`、
`account.cred.reuse`=`复用聊天 Key`、`account.cred.missing_url`=`缺少接口地址或模型名`、
`account.cred.disabled`=`未启用`（:105-141）、
`account.unregister.bad_password`=`当前密码不正确，无法注销`（:159）。

### 15.3 config_panel.py（mixin）

`config.test.paid_note`=`。付费搜索当前已关闭，此测试仅验证连接。`（:50）、
`files.err.disabled`=`文件解析已关闭`（:132）、`files.err.no_file`=`请选择文件`（:139）、
`files.err.content_type`=`请以 application/octet-stream 提交文件`（:145）、
`files.err.no_filename`=`缺少 filename`（:148）、`files.err.bad_upload`=`上传格式错误或文件不完整`（:153）。

### 15.4 mcp_panel.py

`mcp.err.name`=`名称必填`、`mcp.err.name_chars`=`名称只能含字母/数字/点/横线/下划线`、
`mcp.err.url`=`地址必填`、`mcp.err.url_scheme`=`地址需以 http:// https:// 或 sse:// 开头`（:60-66、:75）、
`mcp.err.not_found`=`未找到该服务器`（:148）、`mcp.err.duplicate`=`名称已存在：`（:173）、
`mcp.toggled_on`=`已启用`/`mcp.toggled_off`=`已停用`（:139）。

### 15.5 appearance_panel.py

`appearance.err.opacity`=`面板不透明度必须是 0~100 的整数`（:114）、
`appearance.err.file_size`=`文件过大（最大 5MB）`（:124、:291）、
`appearance.err.form`=`表单解析失败`（:128）、`appearance.err.theme`=`主题无效`（:133）、
`appearance.err.color`=`背景颜色格式无效（支持 #RRGGBB 或 R,G,B 或 rgb(r,g,b)）`（:142）、
`appearance.err.image_opacity`=`图片透明度必须是 0~100 的整数`（:152）、
`appearance.err.panel_opacity`=`主题面板透明度必须是 0~100 的整数`（:160）、
`appearance.err.size`=`图片显示方式无效`（:164）、`appearance.err.position`=`图片位置无效`（:168）、
`appearance.err.preview_order`=`请先保存新上传的图片，再预览裁剪`（:186）、
`appearance.err.read`=`读取上传文件失败`（:200）、`appearance.err.unsaved_prefix`=`未保存：`（:203）、
`appearance.ok.image_updated`=`背景图片已更新`（:224、:311）、
`appearance.ok.saved`=`外观设置已保存`（:224）、
`appearance.ok.restored`=`已恢复默认主题与背景样式`（:243）、
`appearance.ok.image_deleted`=`背景图片已删除`（:250）、
`appearance.err.ext`=`文件扩展名不合法（仅允许 png/jpg/jpeg/webp/gif）`（:294）、
`appearance.err.not_image`=`文件内容不是合法图片（PNG/JPEG/WEBP/GIF）`（:297）。

### 15.6 其余 mixin（persona / knowledge / profile / qzone / private / plugin / search / admin / nickname / prompt）

精选（全量见各文件，均为可见 msg）：
`persona.err.unset`=`人格系统未启用`、`persona.err.not_found`=`人格不存在：`、
`persona.ok.default_set`=`默认人格已设为「{name}」，立即生效（无需重启）`、
`persona.err.uninitialized`=`未初始化（重启后重试）`、`common.no_change`=`无变更`、
`knowledge.err.gid`=`群号必须是数字`、`knowledge.err.disabled`=`群聊知识系统未启用`、
`knowledge.err.params`=`参数非法`、
`profile.err.gid`=`群号必须是数字`、`profile.err.disabled`=`群友画像未启用`、
`profile.ok.deleted`=`已删除该群友画像`、
`qzone.err.unset`=`QQ空间服务未接入`、`qzone.err.target_uins`=`权限对象里存在非法 QQ 号`、
`qzone.ok.published`=`已发表说说 tid=`、`qzone.ok.deleted`=`已删除说说 tid=`、
`qzone.err.publish`=`发表失败`、`qzone.err.delete`=`删除失败`、
`private.err.invalid_qq`=`允许名单里有非法 QQ 号`、`private.err.save`=`保存失败：`、
`private.ok.saved`=`允许名单已更新（{n} 个 QQ）`、`private.ok.cleared`=`已清空 {qq} 的记忆（{n} 条）`、
`private.err.params`=`参数不合法或记忆服务未接入`、
`plugin.err.illegal`=`非法插件`、`plugin.err.no_files_perm`=`插件未批准 web_ui.files 权限`、
`plugin.err.bad_page_params`=`非法页面参数`、`plugin.err.unset`=`插件系统未启用（未注入 PluginManager）`、
`plugin.err.get_reserved`=`get 为保留动作`、`plugin.ok.scan_nochange`=`扫描完成：无变化（新插件默认禁用，需手动启用）`、
`plugin.err.no_file`=`未选择文件`、`plugin.err.url_empty`=`URL 为空`、
`search.err.unset`=`搜索服务未注入（需重启）`、`search.err.engine`=`不支持的搜索引擎`、
`search.ok.probe`=`试搜完成`、`search.err.probe`=`试搜失败：`、`search.ok.selftest`=`自检完成`、
`search.err.no_results`=`未返回搜索结果`、`search.err.budget`=`超过该引擎的自检预算`、
`admin.err.unset`=`群管理服务未接入`、`admin.ok`=`操作成功`、`admin.err`=`操作失败`、
`admin.affected`=`，{n} 人`（:68-72）、
`prompt.err.unset`=`自定义 Prompt 功能未启用`、`prompt.ok.global_reset`=`全局 Prompt 已重置（回退到内置人格）`、
`prompt.ok.global_saved`=`全局 Prompt 已保存，立即生效`、
`nickname.default_nickname`=`花璃`（:50，**默认昵称值**，用户内容边界，见 §17）。

---

## 16. 帮助长文（需按清单索引的 Markdown）

| 入口 | 渲染路径 | 文件 | 说明 |
|---|---|---|---|
| 面板内新手文档 | `/panel/docs/quick-start` → `markdown_mini.render_doc("quick-start.md")` | `docs/guides/quick-start.md` | **唯一有路由的帮助长文**；含大量中文教程文本（L1 须整体建消息键或按段落索引）。[CODE] |
| 插件页外链 | plugins.py:38-39 | GitHub `docs/plugins/plugin-developer-guide.md` | 外部 URL，非宿主渲染；`plugin.help_hint` 两条链接文案在 §11.1 |
| markdown_mini | `src/services/webui_render/markdown_mini.py` | — | 受限 MD 渲染器，无自身可见文案（138 字符多为注释/docstring）[CODE]；**注意**：render_doc 的 `文档不存在`（:135）是唯一可见兜底文案 |

> [UNKNOWN] docs/ 下其余 md（features/、reference/ 等）当前无 WebUI 路由指向；
> 是否需要纳入 L1 翻译索引取决于产品决定，本轮不建议纳入。

---

## 17. 不可翻译清单（迁移时不得动）

| 类别 | 具体项 | 位置 | 标记 |
|---|---|---|---|
| 机器标识 | `lang="zh-CN"`（5 模板 :2） | L2 语言协商的壳层入口，值由 locale 决定，不是文案 | lang 属性机器值 |
| 机器标识 | `{{css_rev}}`（PANEL_ASSET_VER = sha256[:8]+"-3"） | panel.html:39 | CSS 指纹 |
| 机器标识 | account_id（`acc_xxxxxxxx`）、platform_id、connection_id、deployment_id、op_id、trace_id、revision、data_version | platform_pages / app_pages 全处 | 外部 ID |
| 机器标识 | 协议/传输字面量 `onebot11`/`onebot12`/`forward_ws`/`http_webhook`/`reverse_ws`、引擎 id `ddg`/`bing`… | 向导选项 value、search panel | 协议标识（**option 的 value 不翻译，label 翻译**） |
| 机器标识 | CSS 类名（`.group`/`.row`/`.btn`/`.mcp-card`/`.badge`…）、HTML `name`/`id`（`wizard-protocol` 等） | 全渲染器 | 结构属性 |
| 机器标识 | 配置键名（`MCP_ENABLED`、`PERSONA_DEFAULT`…）row-key 展示值 | config_panel:447 | 键名（`row-key` 段是给管理员看的协议字面量，建议保留原文） |
| 机器标识 | 方法/类名回显：`get_login_info / get_version`、`MultiAccountWSServer`、`CredentialService`、`PermissionManager`、`DeploymentEngine`、`UniversalConnectionManager` | 诊断 hint、token hint、插件保护说明 | 代码引用 |
| 机器标识 | 版本号：`v3.0.0`、`§6.4`、`design.md §2/§4/§9`、`3.0.0.txt §4` 等文档引用 | platform_pages/app_pages hints | 文档锚点 |
| 用户内容 | 账号展示名 `{display_name}`、软件展示名、人格 name/description、知识词条/含义、说说正文、画像字段、私聊 QQ、群号、昵称值、Markdown 文档正文 | 各渲染器插值 | 用户/作者内容 |
| 用户内容 | 插件 DSL 返回的全部文本（badge/text/table/form label…） | plugin_dsl.py | 插件作者文案（宿主不翻译本体，兜底文案才翻译，见 §11.2） |
| 用户内容 | BOT 昵称默认值 `花璃`（nickname_panel.py:50） | 全局默认昵称 | 用户可改，迁移时只动提示不动值 |
| 用户内容 | 日志条目（`records`）、搜索结果 title/url/snippet、ops reason/detail | logs/search/app_pages | 数据 |
| 品牌名 | `花璃` / `FLOWERIE` | panel/login/register/plugin | 品牌名；建议 zh 保持、其他 locale 保留原文（产品决定） |
| 装饰英文 | `_PAGES` 英文 eyebrow（14 条）、`WORKSPACE_PRESENTATION` 英文 eyebrow（16 条） | pages.py/workspace_style.py | **装饰副标题**：zh-CN 下展示英文是既有设计；L1 须显式决定 zh 是否改用中文 eyebrow（建议保留为可覆盖键） |
| 日志原文 | python logging 输出（`logger.info("web_ui login success"…)`） | auth_panel 等 | 日志原文不翻译 |

---

## 18. L1 最小侵入翻译注入点建议（只做建议，不写代码）

### 18.1 现状

所有渲染都是 Python f-string / `%` 拼接 HTML（`render_template` 只做 `{{key}}`
正则替换），**无任何 i18n 抽象层**（B0b §7 已证：无 Accept-Language 处理）。
消息来源四层：① 模板静态文本；② 渲染器字面量（webui_render）；③ 处理器 msg
（webui_panels）；④ schema.py 配置描述。

### 18.2 建议的注入点（按改动成本从低到高）

1. **壳层模板先行（最小一步）**：在 `assets.render_template` 内把已知模板占位
   （`page_title`/`nav_current`/`css_rev` 之外的**静态模板文本**）走 `tr(...)`。
   实际做法：把 panel.html/login.html 等 5 个模板里的中文硬编码改为
   `{{tr.shell.footer}}` 形式的占位（渲染器已有 `{{key}}` 替换机制，零新依赖），
   `render_template` 增加一个 `tr` 映射参数。**改动文件：5 个模板 + assets.py**。
2. **render_platform_page / render_panel_page 两壳统一注入**：两壳是所有页面的
   汇聚点（platform_pages.py:102、pages.py:86），在此注入翻译器后，`page_title/
   page_description/eyebrow` 与导航串（`_navigation`/`render_platform_nav_html`）
   可统一走 `tr`。**改动文件：pages.py、platform_pages.py、platform_nav.py**。
3. **各正文渲染器改走 `tr(...)`**：这是大头（§0 口径 B 的 18,514 字符）。建议
   L1 按页面分 wave 迁移，顺序：platform_pages → app_pages → config_panel +
   schema 描述 → persona → 其余功能页 → webui_panels 消息。每个渲染器只把
   字面量替换为 `tr("ns.key", **params)`，不动 HTML 结构与 CSS 类名。
4. **webui_panels 的 msg 字符串**：改为返回消息键 + 参数，由 `_page`/重定向处
   统一 `tr` 后再 URL 编码（注意 `?msg=` 查询参数当前直接装中文，L1 需保持
   quote 行为不变）。
5. **schema.py 描述**：改 `description` 为键引用（如 `desc_key="config.key.AI_ENABLED.description"`），
   或保留中文原文 + 新增 `description_en` 字段由翻译层挑选——前者干净，后者
   改动更小。[INFERENCE] 建议前者，与 `_key` 注册表程序化生成键清单配合。

### 18.3 中文字面量分布（迁移工作量排序，口径见 §0-B）

| 文件 | 中文字符（字面量） | 迁移备注 |
|---|---|---|
| app_pages.py | 1658 | 应用管理，含 [TODO] 长文常量 2 条 |
| platform_pages.py | 1191 | 账号工作区五页 |
| app_router.py | 1166 | 路由层 msg（上传/回退/卸载） |
| persona.py | 909 | 人格页（长说明文多） |
| platform_router.py | 760 | 路由层 msg |
| platform_nav.py | 646 | 导航 + ACCOUNT_PAGES 20 条 |
| platform_services.py | 691 | **collect_problems 的动态问题文**（含账号名插值，属"模板句"需迁移） |
| config_panel.py | 475 | 含 MCP 编辑器 |
| plugins.py | 585 | 插件管理 |
| account.py（webui_render） | 390 | 用户状态页 |
| account_panel.py（mixin） | 450 | API 厂商状态标签集 |
| search_panel.py（mixin） | 565 | 搜索页 |
| schema.py | 2890 | **最大单一语料**（241 条描述），程序化建模 |
| 其余 | ≈3,000 | 见 §0 明细 |
| HTML 模板 5 个 | 220 | §18.2-1 最小一步 |

### 18.4 键命名约定（本盘点已遵循）

- `page.<page>.title|eyebrow|description`；`nav.group.<x>`/`nav.tab.<x>`/`nav.account_page.<x>`
- `workspace.eyebrow.<page_key>`（3.0 壳专用，与 `page.*.eyebrow` 分开）
- `<feature>.<区域>.<元素>`（如 `wizard.transport.forward_ws`、`apps.list.empty`）
- `status.<state>`、`diff.category.<x>`、`deploy.status.<x>`（跨页复用状态词）
- `config.key.<KEY>.description`、`cat.label.<CATEGORY>`、`theme.<name>`
- 复用词建议建 `common.*`：`common.save`/`common.delete`/`common.view`/`common.refresh`/
  `common.empty`/`common.unknown`/`common.cancel`——当前 `保存`/`删除`/`查看` 在
  10+ 文件各自重复定义，L1 必须合并，否则一键多译。

---

## 19. 简中参照快照索引

本机无浏览器二进制（Chromium 缺失，B0b §8-2 [UNKNOWN]），**无法截图**。
替代做法 [CODE]：aiohttp `TestClient` + `TestServer` 抓服务端渲染 HTML，
fixture 数据（SQLite 临时库 + `DEEPSEEK_API_KEY="fixture-key-not-real"`），
保存于 `docs/3.1/snapshots/`，文件名 = `日期_路由.html`：

| 快照 | 路由 | 大小 | 备注 |
|---|---|---|---|
| 2026-12-06_panel-login.html | GET /panel（未登录） | 2.4KB | 登录页 |
| 2026-12-06_panel-register.html | GET /panel/register（未初始化） | 2.0KB | 注册表单 |
| 2026-12-06_panel-register-closed.html | GET /panel/register（已初始化） | 2.0KB | 注册已关闭 |
| 2026-12-06_panel-tab-config.html | /panel（配置首页） | 110KB | 含全配置分组 |
| 2026-12-06_panel-tab-appearance.html | /panel?tab=appearance | 24KB | 主题/背景 |
| 2026-12-06_panel-tab-logs.html | /panel?tab=logs | 18KB | 日志工具条 |
| 2026-12-06_panel-tab-account.html | /panel?tab=account | 24KB | 用户状态/API 卡（Key 掩码 `fixt****real`） |
| 2026-12-06_panel-tab-plugins.html | /panel?tab=plugins | 20KB | 插件页 |
| 2026-12-06_panel-overview.html | /panel/overview | 11KB | 3.0 总览 |
| 2026-12-06_panel-platforms-qq.html | /panel/platforms/qq | 10KB | QQ 软件首页 |
| 2026-12-06_platforms-new.html | /panel/platforms/new | 11KB | 添加账号 |
| 2026-12-06_panel-account-overview.html | …/accounts/acc_00000001/overview | 11KB | 账号概览 |
| 2026-12-06_panel-account-chats.html | …/chats | 10KB | 会话占位 |
| 2026-12-06_panel-account-connections.html | …/connections | 11KB | 连接页 |
| 2026-12-06_panel-account-diagnostics.html | …/diagnostics | 10KB | 诊断页 |
| 2026-12-06_panel-account-config.html | …/config | 303KB | 配置覆盖（五级继承全量） |
| 2026-12-06_panel-apps.html | /panel/apps | 10KB | 应用管理列表 |

**声明**：这些快照是**服务端渲染 HTML 的文本存档**，用于 L1 对照键与原文。
真实浏览器视觉（768/1024 断点、`.pglass`、`heading-art` 装饰）**待验**，
不以此冒充截图验收。[UNKNOWN] 视觉验收仍需可用 Chromium 后补。

---

## 20. 未知项（未猜）

1. [UNKNOWN] 风格包 zip 不在设备上（B0b §8-1 同一未知项），本盘点对齐的是
   `aec3b86` 工作副本。
2. [UNKNOWN] 真实浏览器视觉未验（§19 声明）。
3. [UNKNOWN] `schema.py` 的 241 条描述中 enum options 的中文展示值占比未逐条核对；
   L1 建模时须程序化扫描 `_key(..., options=[...])`。
4. [UNKNOWN] `GroupAdminService.OPERATIONS` 与 `QzoneService.UGC_RIGHTS` 的
   label/desc 定义位于服务层（admin/qzone 渲染的动态来源），本轮未展开读取——
   **L1 迁移 admin/qzone 页前必须先读这两处**，否则会漏掉操作清单文案。
5. [INFERENCE] `_page.title` 的 `{display_name} · 概览` 拼接形式（:332）在
   台北/英文 locale 下分隔符可能需换 `·` 之外的写法，由 L1 locale 决定。
6. [UNKNOWN] `persona.py` 示例文本中的内置人格名（`花璃 / 亚托莉 / 雪风`）是否
   属产品专有名词，由产品决定是否翻译。

---

## 21. 基线测试真实结果

命令（工作副本根目录，Python 3.12.16，串行，按长期记忆内存约束未开 `-n`）：

```
python -m pytest -q tests/test_webui_assets.py tests/test_webui_blossom.py \
  tests/test_webui_platform.py tests/test_platform_nav.py
```

真实输出（2026-12-06 00:35，本盘点收尾时实跑）：

```
120 passed, 115 warnings in 12.74s
```

与 B0b 交接（c4f7372 时点「120 passed」）一致；警告全部来自
`test_webui_platform.py` 的 aiohttp `DeprecationWarning`，与文案无关。
本轮快照与盘点未改任何 src/，测试基线与 `aec3b86` 一致。快照生成脚本为
一次性临时文件（位于 `$TMPDIR`，未加入仓库）；如需复现快照，按
tests/test_webui_platform.py 的 `platform` fixture 同构即可（本盘点 §19
的 fixture 与其同源）。

---

## 键总数

按本盘点逐条提出的消息键（不含 schema.py 241 条描述键与
CATEGORY_LABELS 30 条中重复计数部分）：

- 壳层模板：34（§1）
- 旧壳导航 + `_PAGES`（14×3）：68（§2）
- 平台导航（含 ACCOUNT_PAGES 20 条）：45（§3）
- workspace eyebrow 16 + platform_pages 正文：约 150（§4-5）
- app_pages：约 90（§6）
- 配置页 + MCP + 分类：约 60 + CATEGORY_LABELS 30（§7）
- persona：约 60（§8）
- knowledge / profiles：约 45（§9）
- private / admin / qzone / nicknames：约 60（§10）
- plugins / plugin_dsl：约 45（§11）
- appearance / background / theme：约 45（§12）
- logs / account / file_parse：约 55（§13）
- search / automation / ENGINE_LABELS：约 45（§14）
- webui_panels 消息：约 70（§15）

**合计约 870 个消息键**（去重前；`common.*` 合并后预计可压到 ~750），
另有 schema.py 241 条 `config.key.*.description` 与 5 个模板的静态文本。
