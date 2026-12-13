"""Web UI 管理后台（aiohttp，无 JS 纯服务端渲染）。

安全设计：
- 默认 WEB_UI_ENABLED=true，但只监听 127.0.0.1（对外必须显式 WEB_UI_ALLOW_LAN=true）
- WEB_UI_PASSWORD 允许为空 = UNINITIALIZED：此时注册页是创建第一个管理员的唯一入口
- 认证：token（Bearer）或 Cookie 会话（fb_token，httponly + SameSite=Strict）
- 登录失败限速：同一 IP 连续 5 次失败锁 1 分钟
- Secret 脱敏：页面只返回掩码；提交时留空=不修改
- 端口：与反向 WS 端口（WS_PORT）错开由启动校验保证
- 所有管理接口必须管理员 token

架构：薄门面（认证/面板壳/生命周期）；功能域在 webui_panels/ 的 mixin，渲染在 webui_render/。
配置持久化：.env（原子）+ settings.db 双写（见 ConfigService）。
"""
import secrets
import time
from typing import Dict, Optional, Tuple

from aiohttp import web

from src.config import Settings
from src.services.config_service import ConfigService, verify_password
from src.services.file_parser import FileParser
from src.services.model_ping import ModelPingService
from src.services.web_ui_assets import (
    THEMES,
    background_rules,
    render_appearance,
    render_config_sections,
    render_login_page,
    render_panel_page,
    theme_body_class,
    theme_default_alpha,
    theme_default_bg,
)
from src.services.webui_panels import (
    AccountPanelMixin,
    AdminPanelMixin,
    AppearancePanelMixin,
    AuthPanelMixin,
    AutomationPanelMixin,
    ConfigPanelMixin,
    KnowledgePanelMixin,
    McpPanelMixin,
    NicknamePanelMixin,
    PersonaPanelMixin,
    PluginPanelMixin,
    PluginWebUIStaticMixin,
    PrivateChatPanelMixin,
    ProfilePanelMixin,
    PromptPanelMixin,
    QzonePanelMixin,
    SearchPanelMixin,
)

# 兼容导出：拆分后常量/辅助函数移入 webui_panels.appearance_panel
from src.services.webui_panels.appearance_panel import MAX_UPLOAD_BYTES, i18n_middleware  # noqa: F401
from src.services.webui_render import app_router, platform_router
from src.services.webui_render.background import adaptive_rules, saved_crops
from src.services.webui_render.file_parse import render_file_preview
from src.services.webui_render.i18n_runtime import language_drawer_state
from src.services.webui_render.logs import render_logs
from src.services.webui_render.pages import render_message
from src.services.webui_static import handle_panel_static, no_store_html
from src.transport.webui_lifecycle import WEBUI_SERVER_KEY, WebUILifecycleMixin
from src.utils.logging_setup import get_logger, get_recent_logs

logger = get_logger(__name__)

_LOGIN_FAIL_LIMIT = 5
_LOGIN_FAIL_WINDOW = 60


class WebUIServer(WebUILifecycleMixin, AccountPanelMixin, AuthPanelMixin, ConfigPanelMixin, AppearancePanelMixin,
                  McpPanelMixin, PromptPanelMixin, PersonaPanelMixin, AdminPanelMixin,
                  QzonePanelMixin, KnowledgePanelMixin, PluginPanelMixin, PluginWebUIStaticMixin,
                  NicknamePanelMixin, ProfilePanelMixin, PrivateChatPanelMixin,
                  SearchPanelMixin, AutomationPanelMixin):

    def __init__(self, config: Settings, config_service: ConfigService, status_provider=None,
                 data_dir: str = "./data/webui", tool_manager=None,
                 persona_manager=None, meme_manager=None, prompt_manager=None,
                 plugin_manager=None, group_nicknames=None, group_style_rules=None,
                 profile_service=None, admin_service=None, qzone_service=None,
                 memory_manager=None, search_service=None, file_parser=None,
                 model_pings: Optional[ModelPingService] = None):
        self.config = config
        self._model_pings = model_pings if model_pings is not None else ModelPingService(config)
        self._file_parser = file_parser if file_parser is not None else FileParser(config)
        self.group_nicknames = group_nicknames
        # 群专属发言规则 store（与 MessageRouter 共享同一实例；按 群+人设 解析）
        self.group_style_rules = group_style_rules
        self.config_service = config_service
        self.workflows = None
        # status_provider: 可调用，返回状态 dict（ws_connected/uptime 等），由 main 注入
        self._status_provider = status_provider
        self._tokens: Dict[str, float] = {}  # token -> expire_at
        self._login_fails: Dict[str, list] = {}  # ip -> [timestamps]
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None
        self._started_at: float = time.time()
        self._data_dir = str(data_dir)
        # 运行中 MCP 工具管理器（读取各 server 已同步工具数，用于卡片显示真实数量）
        self._tool_manager = tool_manager
        # 网页搜索服务（v2.15.0；main 注入，与 AI 工具层共享同一实例）
        self._search_service_ref = search_service
        # 人格系统 / 群聊知识 / 自定义 Prompt（Web UI 管理页数据源；未注入时对应区块提示不可用）
        self._persona_manager = persona_manager
        self._meme_manager = meme_manager
        self._prompt_manager = prompt_manager
        # 插件系统（受控插件运行时；未注入时插件页提示不可用）
        self._plugin_manager = plugin_manager
        self._profile_service = profile_service
        self._admin_service = admin_service
        self._qzone_service = qzone_service
        self._memory_manager = memory_manager

    def _issue_token(self) -> str:
        now = time.time()
        # 周期性清理：只保留未过期 token；再设上限（防无界内存增长）
        if len(self._tokens) >= 512:
            self._tokens = {t: exp for t, exp in self._tokens.items() if exp > now}
        token = secrets.token_hex(24)
        self._tokens[token] = now + max(60, getattr(self.config, "WEB_UI_TOKEN_TTL_SECONDS", 3600))
        return token

    def _check_token(self, request: web.Request) -> bool:
        auth = request.headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else ""
        if not token:
            # 无 JS 面板走 Cookie 会话
            token = request.cookies.get("fb_token", "")
        expire = self._tokens.get(token, 0)
        if expire > time.time():
            return True
        self._tokens.pop(token, None)
        return False

    def _login_blocked(self, ip: str) -> bool:
        fails = [t for t in self._login_fails.get(ip, []) if time.time() - t < _LOGIN_FAIL_WINDOW]
        self._login_fails[ip] = fails
        return len(fails) >= _LOGIN_FAIL_LIMIT

    def _record_login_fail(self, ip: str) -> None:
        if len(self._login_fails) >= 512:  # 防无界内存：超过后重置统计（保留最近失败窗口语义）
            self._login_fails.clear()
        self._login_fails.setdefault(ip, []).append(time.time())

    def _effective_credentials(self) -> Tuple[str, str]:
        """实际生效的管理账号：优先使用注册/修改后存于 settings.db 的账号，
        未注册时回退 .env 的 WEB_UI_USERNAME / WEB_UI_PASSWORD。"""
        repo_user = self.config_service.repository.get_config("WEB_UI_USERNAME")
        repo_pass = self.config_service.repository.get_config("WEB_UI_PASSWORD")
        user = repo_user if repo_user is not None else str(getattr(self.config, "WEB_UI_USERNAME", "admin"))
        pwd = repo_pass if repo_pass is not None else str(getattr(self.config, "WEB_UI_PASSWORD", "") or "")
        return user, pwd

    def _verify_admin(self, username: str, password: str) -> bool:
        """安全校验管理员凭据：scrypt 哈希校验或旧明文兼容比较（恒定时间），
        登录成功且为旧明文时自动迁移为哈希（DB 不再保留明文）。"""
        eff_user, eff_pass = self._effective_credentials()
        if username != eff_user:
            return False
        # 未初始化（无凭据）时拒绝一切登录：注册页是唯一入口（Bootstrap Lock）
        if not eff_pass:
            return False
        if not verify_password(password, eff_pass):
            return False
        try:
            self.config_service.migrate_plaintext_password(eff_user, password)
        except Exception:  # noqa: BLE001 - 迁移失败不阻断登录
            pass
        return True

    def build_app(self) -> web.Application:
        app = web.Application(middlewares=[no_store_html, i18n_middleware])
        app[WEBUI_SERVER_KEY] = self
        app.router.add_get("/", self._handle_root_redirect)
        app.router.add_get("/webui", self._handle_root_redirect)  # 旧 JS 版入口 → /panel
        app.router.add_get("/panel", self._handle_panel)
        app.router.add_get("/panel/docs/quick-start", self._handle_doc_quickstart)
        app.router.add_post("/panel/login", self._handle_panel_login)
        app.router.add_get("/panel/register", self._handle_panel_register_page)
        app.router.add_post("/panel/register", self._handle_panel_register)
        app.router.add_post("/panel/save", self._handle_panel_save)
        app.router.add_post("/panel/files/preview", self._handle_panel_file_preview)
        app.router.add_get("/api/files/status", self._handle_api_file_parse_status)
        app.router.add_post("/api/files/parse", self._handle_api_file_parse)
        app.router.add_post("/panel/test/model", self._handle_panel_model_test)
        # 静态资源与页面是两条独立通道：静态路由必须**先**注册（否则会被 {page} 吃掉）
        app.router.add_get("/panel/plugins/webui/{pid}/static/{path:.*}",
                           self._handle_panel_plugin_webui_static)
        app.router.add_get("/panel/plugins/webui/{pid}/asset/{path:.*}",
                           self._handle_panel_plugin_webui_asset)
        app.router.add_get("/panel/plugins/webui/{pid}/{page}", self._handle_panel_plugin_webui)
        app.router.add_post("/panel/plugins/webui/{pid}/{page}", self._handle_panel_plugin_webui)
        app.router.add_post("/panel/plugins/webui/upload/{pid}/{page}", self._handle_panel_webui_upload)
        app.router.add_get("/panel/plugins/webui/files/{pid}/{name}", self._handle_panel_webui_download)
        app.router.add_get("/panel/logout", self._handle_panel_logout)
        # 注销管理员账号（需当前密码验证；只清账号密码，其他配置不动）
        app.router.add_post("/panel/account/unregister", self._handle_panel_unregister)
        # 修改登录账号（登录态；Bootstrap Lock 下唯一的改密入口）
        app.router.add_post("/panel/account/credentials", self._handle_panel_change_credentials)
        app.router.add_post("/panel/appearance", self._handle_panel_appearance_save)
        app.router.add_post("/panel/appearance/language", self._handle_panel_language_save)
        app.router.add_post("/panel/appearance/log-opacity", self._handle_log_opacity_save)
        app.router.add_post("/panel/appearance/restore", self._handle_panel_appearance_restore)
        app.router.add_post("/panel/appearance/delete-image", self._handle_panel_appearance_delete_image)
        app.router.add_get("/panel/background", self._handle_panel_background)
        app.router.add_get("/panel/static/{name}", handle_panel_static)
        # MCP server 结构化编辑（添加/编辑/删除，零 JS 表单）
        app.router.add_post("/panel/mcp/edit", self._handle_panel_mcp_edit)
        # 网页搜索（试搜 / 引擎自检；零 JS 表单）
        app.router.add_post("/panel/search/probe", self._handle_panel_search_probe)
        app.router.add_post("/panel/automation/save", self._handle_panel_automation_save)
        app.router.add_post("/panel/search/test", self._handle_panel_search_test)
        # 人格管理（零 JS 表单：默认 / 全局 / 列表 CRUD / 群绑定）
        app.router.add_post("/panel/persona/config", self._handle_panel_persona_config)
        app.router.add_post("/panel/persona/default", self._handle_panel_persona_default)
        app.router.add_post("/panel/persona/global", self._handle_panel_persona_global)
        app.router.add_post("/panel/persona/save", self._handle_panel_persona_save)
        app.router.add_post("/panel/persona/delete", self._handle_panel_persona_delete)
        app.router.add_post("/panel/persona/group", self._handle_panel_persona_group)
        app.router.add_post("/panel/persona/admin-rules", self._handle_panel_persona_admin_rules)
        app.router.add_post("/panel/persona/grouprules", self._handle_panel_persona_grouprules)

        # 群昵称（GET 供页面内「刷新」链接；POST 保存；两者都过 _check_token）
        app.router.add_get("/panel/nicknames", self._handle_panel_nicknames)
        app.router.add_post("/panel/nicknames", self._handle_panel_nicknames_save)
        # 群聊自定义 Prompt 管理（零 JS 表单：全局 / 按群读写，按群隔离）
        app.router.add_post("/panel/prompt/global", self._handle_panel_prompt_global)
        app.router.add_post("/panel/prompt/group", self._handle_panel_prompt_group)
        # 群聊知识管理（零 JS 表单：查看 / 新增 / 编辑 / 删除，严格按群隔离）
        app.router.add_post("/panel/knowledge/view", self._handle_panel_knowledge_view)
        app.router.add_post("/panel/knowledge/add", self._handle_panel_knowledge_add)
        app.router.add_post("/panel/knowledge/save", self._handle_panel_knowledge_save)
        app.router.add_post("/panel/knowledge/delete", self._handle_panel_knowledge_delete)
        app.router.add_post("/panel/knowledge/clear", self._handle_panel_knowledge_clear)
        app.router.add_post("/panel/knowledge/config", self._handle_panel_knowledge_config)
        # 群友画像管理（零 JS 表单：按群查看 / 手工修正 / 删除 / 清空）
        app.router.add_post("/panel/profile/view", self._handle_panel_profile_view)
        app.router.add_post("/panel/profile/save", self._handle_panel_profile_save)
        app.router.add_post("/panel/profile/delete", self._handle_panel_profile_delete)
        app.router.add_post("/panel/profile/clear", self._handle_panel_profile_clear)
        # 群管理控制台（零 JS 表单：执行单个群管操作，结果回显）
        app.router.add_post("/panel/admin/run", self._handle_panel_admin_run)
        # QQ空间（零 JS 表单：发说说 / 删除说说）
        app.router.add_post("/panel/qzone/publish", self._handle_panel_qzone_publish)
        app.router.add_post("/panel/qzone/delete", self._handle_panel_qzone_delete)
        app.router.add_post("/panel/private/allowlist", self._handle_panel_private_allowlist)
        app.router.add_post("/panel/private/clear", self._handle_panel_private_clear)
        # 插件管理（零 JS 表单：保护级别 / 扫描 / 上传 / URL / 启用 / 禁用 / 卸载）
        app.router.add_post("/panel/plugins/refresh", self._handle_panel_plugins_refresh)
        app.router.add_post("/panel/plugins/upload", self._handle_panel_plugins_upload)
        app.router.add_post("/panel/plugins/install-url", self._handle_panel_plugins_install_url)
        app.router.add_post("/panel/plugins/enable", self._handle_panel_plugins_enable)
        app.router.add_post("/panel/plugins/disable", self._handle_panel_plugins_disable)
        app.router.add_post("/panel/plugins/uninstall", self._handle_panel_plugins_uninstall)
        app.router.add_post("/panel/plugins/protection", self._handle_panel_plugins_protection)
        app.router.add_post("/panel/plugins/config", self._handle_panel_plugins_config)
        # JSON API（保留，供脚本/自动化使用）
        app.router.add_post("/api/login", self._handle_login)
        app.router.add_post("/api/register", self._handle_register)
        app.router.add_post("/api/logout", self._handle_logout)
        app.router.add_get("/api/config", self._handle_get_config)
        app.router.add_put("/api/config", self._handle_update_config)
        app.router.add_get("/api/config/message-analysis", self._handle_get_message_analysis)
        app.router.add_patch("/api/config/message-analysis", self._handle_update_message_analysis)
        app.router.add_post("/api/models/ping", self._handle_api_model_ping)
        app.router.add_get("/api/status", self._handle_status)
        app.router.add_get("/api/logs", self._handle_logs)
        # 3.0 平台化工作区（软件首页 / 账号工作区 / 连接向导 / 旧入口重定向；零 JS）
        platform_router.register(app, self)
        # 插件应用管理（§6.5 管理页 + §4「插件应用」一级入口；零 JS）
        app_router.register(app, self)
        return app

    def _pref(self, key: str, default: str = "", subject: Optional[str] = None) -> str:
        """读偏好：subject 命名空间（subj::{subject}::{key}）优先，旧全局键 fallback。"""
        if subject:
            value = self.config_service.repository.get_pref(f"subj::{subject}::{key}")
            if value is not None:
                return value
        value = self.config_service.repository.get_pref(key)
        return value if value is not None else default

    def _set_pref(self, key: str, value: str, subject: Optional[str] = None) -> None:
        """写偏好：给 subject 时写入用户命名空间（外观键仍走全局，互不污染）。"""
        if subject:
            key = f"subj::{subject}::{key}"
        self.config_service.repository.set_pref(key, value)

    def _get_prefs(self, subject: Optional[str] = None) -> Dict[str, object]:
        try:
            opacity = int(self._pref("bg_image_opacity", "100", subject=subject) or 100)
        except ValueError:
            opacity = 100
        theme = self._pref("theme", "default", subject=subject)
        return {
            "theme": theme,
            # 背景颜色按主题隔离：bg_color__<theme>，各主题互不污染
            "bg_color": self._pref(f"bg_color__{theme}", "", subject=subject),
            "bg_image": self._pref("bg_image", "", subject=subject),
            "opacity": max(0, min(100, opacity)),
            "panel_opacity": self._pref("panel_opacity", "", subject=subject),
            "panel_style": self._pref("panel_style", "clear", subject=subject),
            "size": self._pref("bg_size", "cover", subject=subject),
            "position": self._pref("bg_position", "center", subject=subject),
        }

    async def _handle_doc_quickstart(self, request: web.Request) -> web.Response:
        """新手文档（docs/guides/quick-start.md 本地渲染；零 JS；鉴权同面板）。"""
        if not self._check_token(request):
            return web.HTTPFound("/panel")
        from src.services.webui_render.markdown_mini import render_doc
        body = '<div class="page">' + render_doc("quick-start.md") + '</div>'
        return web.Response(text=body, content_type="text/html", charset="utf-8")

    async def _handle_panel(self, request: web.Request) -> web.Response:
        if not self._check_token(request):
            return web.Response(text=render_login_page(), content_type="text/html", charset="utf-8")
        msg = request.query.get("msg", "")
        err = request.query.get("err", "") == "1"
        tab = request.query.get("tab", "")
        if tab not in ("appearance", "logs", "persona", "knowledge", "account", "plugins",
                       "nicknames", "profiles", "admin", "qzone", "private", "search",
                       "automation", "files"):
            tab = "config"
        cat = request.query.get("cat", "") or "all"
        if cat not in ("all", "advanced", "FileParse") and cat not in ConfigService.CATEGORY_ORDER:
            cat = "all"
        if tab == "config" and cat in ("FileParse", "Search"):
            tab = "files" if cat == "FileParse" else "search"
        try:
            mcp_edit = int(request.query.get("edit", ""))
        except (TypeError, ValueError):
            mcp_edit = None
        # 人格编辑目标 / 新建标记 / 知识页群号与搜索
        edit_id = request.query.get("edit", "") if tab == "persona" else ""
        new_persona = request.query.get("new", "") == "1"
        gid_raw = request.query.get("gid", "")
        gid: Optional[int] = None
        if gid_raw.isdigit():
            gid = int(gid_raw)
        q = request.query.get("q", "")
        # 群聊 Prompt 管理：prompt_gid 参数指定要读写哪个群的 Prompt（仅数字）
        prompt_gid_raw = request.query.get("prompt_gid", "")
        prompt_gid: Optional[int] = None
        if prompt_gid_raw.isdigit():
            prompt_gid = int(prompt_gid_raw)
        return web.Response(
            text=self._panel_page(msg, err, tab, cat, mcp_edit, edit_id=edit_id,
                                  new_persona=new_persona, gid=gid, search=q,
                                  prompt_gid=prompt_gid, request=request),
            content_type="text/html", charset="utf-8",
        )

    def _panel_appearance(self, subject: Optional[str] = None) -> dict:
        """Shared 2.19.7 appearance for legacy panels and 3.0 workspaces."""
        prefs = self._get_prefs(subject=subject)
        theme = str(prefs["theme"])
        if theme not in THEMES:
            theme = "default"
        bg_color = str(prefs["bg_color"]) or theme_default_bg(theme)
        image_url, image_ratio = self._background_composition()
        crops = saved_crops(self._pref)
        # 主题面板透明度：用户显式设置则用其值（覆盖所有主题的默认 alpha），否则用各主题默认。
        # 卡片背景由服务端算成**具体 rgba(r,g,b,a)** 注入 body（杜绝 rgba(var(),var()) 在部分
        # 浏览器失效导致卡片颜色错误），保证深色主题卡片也是深色。
        theme_vars = THEMES.get(theme, THEMES["default"])["vars"]
        theme_rgb = str(theme_vars.get("--panel-rgb", "255,255,255"))
        panel_opacity = int(round(theme_default_alpha(theme) * 100))
        if prefs["panel_opacity"]:
            try:
                panel_opacity = max(0, min(100, int(prefs["panel_opacity"])))
            except ValueError:
                panel_opacity = int(round(theme_default_alpha(theme) * 100))
        panel_bg_css = "rgba(%s,%.2f)" % (theme_rgb, panel_opacity / 100.0)
        bg_rules = (adaptive_rules(bg_color, image_url, int(prefs["opacity"]), image_ratio, crops)
                    if image_ratio else background_rules(bg_color, image_url, int(prefs["opacity"]),
                                                         str(prefs["size"]), str(prefs["position"])))
        panel_style = "glass" if str(prefs.get("panel_style", "")) == "glass" else "clear"
        return {
            "theme": theme, "theme_class": theme_body_class(theme), "bg_rules": bg_rules,
            "panel_bg_css": panel_bg_css, "glass": panel_style == "glass",
            "prefs": prefs, "crops": crops, "bg_color": bg_color,
            "image_url": image_url, "image_ratio": image_ratio,
            "panel_opacity": panel_opacity, "panel_style": panel_style,
        }

    def _panel_page(self, msg: str = "", err: bool = False, tab: str = "config", cat: str = "",
                    mcp_edit=None, edit_id: str = "", new_persona: bool = False,
                    gid: Optional[int] = None, search: str = "",
                    prompt_gid: Optional[int] = None, file_result=None, crop_draft=None,
                    request: Optional[web.Request] = None) -> str:
        appearance = self._panel_appearance()
        prefs, crops = appearance["prefs"], appearance["crops"]
        theme, bg_color = appearance["theme"], appearance["bg_color"]
        image_url, image_ratio = appearance["image_url"], appearance["image_ratio"]
        panel_opacity, panel_style = appearance["panel_opacity"], appearance["panel_style"]
        msg_html = render_message(msg, not err)
        if tab == "files":
            body_html = render_config_sections(self.config_service.list_configs(), active_cat="FileParse",
                                               show_nav=False)
            body_html += render_file_preview(self._file_parser.status(), file_result)
        elif tab == "appearance":
            draft_crops, draft_theme, draft_color, draft_opacity, draft_alpha, draft_style = crop_draft or (
                crops, theme, bg_color, prefs["opacity"], panel_opacity, panel_style)
            draft_theme = draft_theme or theme
            body_html = render_appearance(
                draft_theme, draft_color or theme_default_bg(draft_theme), int(draft_opacity),
                bool(image_url), image_url,
                panel_opacity=draft_alpha, panel_style=draft_style, crops=draft_crops, image_ratio=image_ratio,
                draft=bool(crop_draft), color_input=draft_color if crop_draft else "",
                language=language_drawer_state(self, request),
            )
        elif tab == "logs":
            limit = 200
            body_html = render_logs(get_recent_logs(limit), limit, panel_opacity)
        elif tab == "account":
            body_html = self._render_account_page(msg=msg, err=err)
        elif tab == "persona":
            body_html = self._render_persona_page(edit_id, new_persona, prompt_gid)
        elif tab == "nicknames":
            body_html = self._render_nicknames_page()
        elif tab == "knowledge":
            body_html = self._render_knowledge_page(gid, search)
        elif tab == "profiles":
            body_html = self._render_profile_page(gid)
        elif tab == "admin":
            body_html = self._render_admin_page(msg=msg, err=err)
        elif tab == "qzone":
            body_html = self._render_qzone_page(msg=msg, err=err)
        elif tab == "private":
            body_html = self._render_private_page(msg=msg, err=err)
        elif tab == "plugins":
            body_html = self._render_plugin_page()
        elif tab == "automation":
            body_html = self._render_automation_page(msg=msg, err=err)
        elif tab == "search":
            body_html = self._render_search_page(msg=msg, err=err,
                                                 probe=getattr(self, "_search_probe_cache", None))
            body_html += render_config_sections(self.config_service.list_configs(), active_cat="Search",
                                                show_nav=False)
        else:
            body_html = render_config_sections(self.config_service.list_configs(), active_cat=cat,
                                               mcp_edit=mcp_edit, mcp_test_status=self._get_mcp_test_status(),
                                               mcp_tool_counts=self._mcp_tool_counts())
        return render_panel_page(
            theme_class=theme_body_class(theme),
            bg_rules=appearance["bg_rules"],
            msg_html=msg_html,
            body_html=body_html,
            active_tab=tab,
            panel_bg_css=appearance["panel_bg_css"],
            glass=(panel_style == "glass"),
        )
