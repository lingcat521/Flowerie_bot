"""Web UI 插件域处理器（Plugin Panel）。

从 WebUIServer 拆分（防上帝类）：数据源为注入的 plugin_manager。
全部处理器先过 _check_token（管理员认证）；未认证一律重定向回 /panel。
"""
import re
from urllib.parse import quote

from aiohttp import web

from src.plugins.permissions import webui_permission_granted
from src.plugins.webui_host import WEBUI_MAX_UPLOAD
from src.services.web_ui_assets import render_plugin_tab
from src.transport.webui_lifecycle import read_upload_form
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)

_MAX_UPLOAD_READ = 6 * 1024 * 1024  # 上传读取兜底上限（安装器内另有 ZIP 大小校验）
_UPLOAD_CHUNK = 64 * 1024


async def _read_part_bounded(part, limit: int):
    """按块读取 multipart 片段；超过 limit 立即返回 None（不把整块读进内存）。"""
    chunks = []
    total = 0
    while True:
        chunk = await part.read_chunk(_UPLOAD_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


class PluginPanelMixin:

    def _render_plugin_page(self) -> str:
        if self._plugin_manager is None:
            return render_plugin_tab([], protection="normal", plugin_configs=[])
        try:
            plugins = self._plugin_manager.list_plugins()
        except Exception as e:  # noqa: BLE001 - 页面不因插件系统异常崩溃
            logger.error("plugin_page_list_failed reason=%s", e)
            plugins = []
        protection = self._plugin_manager._protection_level() if hasattr(
            self._plugin_manager, "_protection_level") else "normal"
        plugin_configs = [c for c in self.config_service.list_configs()
                          if c["key"].startswith("PLUGIN_")]
        webui_links = []
        try:
            for prow in self._plugin_manager.list_plugins():
                if not prow.get("enabled"):
                    continue
                if not webui_permission_granted(prow.get("approved_permissions") or [], "webui.view"):
                    continue
                try:
                    pm = self._plugin_manager._manifest_of(prow)
                except Exception:  # noqa: BLE001
                    pm = None
                if pm and pm.web_ui and pm.web_ui.get("pages"):
                    first = pm.web_ui["pages"][0]["id"]
                    webui_links.append(
                        (prow.get("name") or prow["id"],
                         f"/panel/plugins/webui/{prow['id']}/{first}"))
        except Exception:  # noqa: BLE001
            webui_links = []
        return render_plugin_tab(plugins, protection=protection,
                                 plugin_configs=plugin_configs, protection_warning=protection == "unsafe",
                                 webui_links=webui_links)

    def _webui_files_approved(self, pid: str) -> bool:
        row = self._plugin_manager.get_plugin(pid) if self._plugin_manager else None
        return bool(row and row.get("enabled")
                    and "web_ui.files" in (row.get("approved_permissions") or []))

    async def _handle_panel_webui_upload(self, request: web.Request) -> web.Response:
        """插件 WebUI 文件上传（multipart→插件空间；扩展名+魔数+大小+固定名）。"""
        if not self._check_token(request):
            return web.HTTPFound("/panel")
        pid = str(request.match_info.get("pid", ""))[:64]
        page = str(request.match_info.get("page", ""))[:64]
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", pid):
            return web.HTTPFound("/panel?tab=plugins&err=1&msg=" + quote("非法插件"))
        if not self._webui_files_approved(pid):
            return web.HTTPFound("/panel?tab=plugins&err=1&msg="
                                 + quote("插件未批准 web_ui.files 权限"))
        if request.content_length and request.content_length > WEBUI_MAX_UPLOAD + 1024 * 1024:
            return web.HTTPFound(
                f"/panel/plugins/webui/{pid}/{page}?err=1&msg=" + quote("上传拒绝: 文件超过 10MB 上限"))
        reader = await request.multipart()
        saved = []
        try:
            while True:
                part = await reader.next()
                if part is None:
                    break
                if part.name != "file":
                    await _read_part_bounded(part, 64 * 1024)
                    continue
                fname = part.filename or ""
                blob = await _read_part_bounded(part, WEBUI_MAX_UPLOAD)
                if blob is None:
                    return web.HTTPFound(
                        f"/panel/plugins/webui/{pid}/{page}?err=1&msg="
                        + quote("上传拒绝: 文件超过 10MB 上限"))
                try:
                    name, size = self._plugin_manager.webui_save_upload(pid, fname, blob)
                    saved.append(name)
                except ValueError as e:
                    return web.HTTPFound(
                        f"/panel/plugins/webui/{pid}/{page}?err=1&msg=" + quote(f"上传拒绝: {e}"))
        except Exception as e:  # noqa: BLE001
            return web.HTTPFound(f"/panel/plugins/webui/{pid}/{page}?err=1&msg="
                                 + quote(f"上传失败: {type(e).__name__}"))
        return web.HTTPFound(f"/panel/plugins/webui/{pid}/{page}?msg="
                             + quote(f"已上传 {len(saved)} 个文件") + ("&files=" + quote(",".join(saved)) if saved else ""))

    async def _handle_panel_webui_download(self, request: web.Request) -> web.Response:
        """插件 WebUI 文件下载（仅插件空间 + 白名单名 + 大小上限）。"""
        if not self._check_token(request):
            return web.HTTPFound("/panel")
        pid = str(request.match_info.get("pid", ""))[:64]
        name = str(request.match_info.get("name", ""))[:80]
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", pid):
            return web.HTTPFound("/panel?tab=plugins&err=1&msg=" + quote("非法插件"))
        if not self._webui_files_approved(pid):
            return web.HTTPFound("/panel?tab=plugins&err=1&msg="
                                 + quote("插件未批准 web_ui.files 权限"))
        try:
            blob, safe_name, ext = self._plugin_manager.webui_read_file(pid, name)
        except ValueError as e:
            return web.HTTPFound("/panel?tab=plugins&err=1&msg=" + quote(str(e)))
        return web.Response(
            body=blob, content_type="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{safe_name}"'})

    async def _handle_panel_plugin_webui(self, request: web.Request) -> web.Response:
        """Plugin WebUI 页面：GET=渲染（params 从 query），POST=form 提交（动态重渲染）。

        零 JS：通过 GET 渲染页面，POST 提交表单后由宿主再次渲染。
        """
        if not self._check_token(request):
            return web.HTTPFound("/panel")
        pid = str(request.match_info.get("pid", ""))[:64]
        page = str(request.match_info.get("page", ""))[:64]
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", pid) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", page):
            return web.HTTPFound("/panel?tab=plugins&err=1&msg=" + quote("非法页面参数"))
        if self._plugin_manager is None:
            return web.HTTPFound("/panel?tab=plugins&err=1&msg="
                                 + quote("插件系统未启用（未注入 PluginManager）"))
        if request.method == "POST":
            form = await request.post()
            action = str(form.get("plugin_action", "") or "")[:64] or "submit"
            if action == "get":
                return web.Response(status=400, text="get 为保留动作")
            values = {str(k): str(v) for k, v in form.items() if not str(k).startswith("plugin_")}
        else:
            action, values = "get", {}
        params = {str(k): str(v) for k, v in request.query.items()}
        # 统一入口：HTML 页面（manifest 声明 file）走新路径，未声明则回落旧 DSL 兼容层
        result, err = await self._plugin_manager.plugin_webui_render(pid, page, action, params, values)
        plugin_row = self._plugin_manager.get_plugin(pid) or {}
        pname = str(plugin_row.get("name") or pid)
        page_meta = result.get("page", {"title": page, "description": ""}) if isinstance(result, dict) else {}
        mode = str(result.get("mode") or "dsl") if isinstance(result, dict) else "dsl"
        hook_error = str(result.get("hook_error") or "") if isinstance(result, dict) else ""
        if isinstance(result, dict) and result.get("warnings"):
            # webui.config.write / webui.storage.write 被拒或写失败 —— 如实显示给管理员
            warned = " | ".join(str(w) for w in result["warnings"])
            hook_error = ("%s | %s" % (hook_error, warned)) if hook_error else warned
        content_html = ""
        if not err and isinstance(result, dict):
            if mode == "html":
                content_html = str(result.get("html") or "")     # 宿主已净化 HTML 或转义组件内容
            else:
                from src.services.webui_render.plugin_dsl import render_plugin_dsl
                content_html = render_plugin_dsl(
                    result.get("dsl"),
                    default_action="/panel/plugins/webui/%s/%s" % (pid, page),
                    action_prefix="/panel/plugins/webui/%s/" % pid)
        tabs = []
        try:
            manifest = self._plugin_manager._manifest_of(plugin_row)
            if manifest and manifest.web_ui:
                tabs = [{"id": p["id"], "title": p["title"], "active": p["id"] == page}
                        for p in manifest.web_ui["pages"]]
        except Exception:  # noqa: BLE001
            tabs = []
        from src.services.webui_render.plugin_webui import render_plugin_webui_page
        html = render_plugin_webui_page(
            pname, str(page_meta.get("title") or page),
            str(page_meta.get("description") or ""), content_html,
            error=err, plugin_id=pid, plugin_tabs=tabs, hook_error=hook_error,
            theme=self._pref("theme", "default"))
        # 插件页面响应加一层浏览器侧防线（任务书 §8/§9）：
        # default-src none 彻底禁脚本；样式/图片只允许同源；表单只能提交回本站。
        # 即便净化器漏掉某个构造，浏览器也不会执行它（纵深防御）。
        csp = ("default-src 'none'; style-src 'self' 'unsafe-inline'; "
               "img-src 'self' data:; font-src 'self'; "
               "form-action /panel/plugins/webui/%s/; base-uri 'none'; frame-ancestors 'none'"
               % pid)
        return web.Response(text=html, content_type="text/html", charset="utf-8",
                            headers={"Content-Security-Policy": csp,
                                     "X-Content-Type-Options": "nosniff",
                                     "Referrer-Policy": "no-referrer"})

    async def _handle_panel_plugins_refresh(self, request: web.Request) -> web.Response:
        if not self._check_token(request):
            return web.HTTPFound("/panel")
        if self._plugin_manager is None:
            return web.HTTPFound("/panel?tab=plugins&err=1&msg="
                                 + quote("插件系统未启用（未注入 PluginManager）"))
        discovered, changed = self._plugin_manager.refresh()
        msg = f"扫描完成：新发现 {len(discovered)} 个插件，更新 {len(changed)} 个" \
              if (discovered or changed) else "扫描完成：无变化（新插件默认禁用，需手动启用）"
        return web.HTTPFound(f"/panel?tab=plugins&msg={quote(msg)}")

    async def _handle_panel_plugins_upload(self, request: web.Request) -> web.Response:
        if not self._check_token(request):
            return web.HTTPFound("/panel")
        if self._plugin_manager is None:
            return web.HTTPFound("/panel?tab=plugins&err=1&msg=" + quote("插件系统未启用"))
        try:
            _, filename, data = await read_upload_form(request, "plugin_file", _MAX_UPLOAD_READ)
        except web.HTTPRequestEntityTooLarge:
            return web.HTTPFound("/panel?tab=plugins&err=1&msg=" + quote("插件文件过大"))
        if data is None:
            return web.HTTPFound("/panel?tab=plugins&err=1&msg=" + quote("未选择文件"))
        if len(data) > _MAX_UPLOAD_READ:
            return web.HTTPFound("/panel?tab=plugins&err=1&msg="
                                 + quote(f"文件超过大小上限（{_MAX_UPLOAD_READ} 字节）"))
        ok, message = self._plugin_manager.install_upload(data, filename=filename)
        return web.HTTPFound(f"/panel?tab=plugins&msg={quote(message)}&err={'1' if not ok else ''}")

    async def _handle_panel_plugins_install_url(self, request: web.Request) -> web.Response:
        if not self._check_token(request):
            return web.HTTPFound("/panel")
        if self._plugin_manager is None:
            return web.HTTPFound("/panel?tab=plugins&err=1&msg=" + quote("插件系统未启用"))
        form = await request.post()
        url = str(form.get("url", ""))
        if not url:
            return web.HTTPFound("/panel?tab=plugins&err=1&msg=" + quote("URL 为空"))
        ok, message = await self._plugin_manager.install_url_async(url)
        return web.HTTPFound(f"/panel?tab=plugins&msg={quote(message)}&err={'1' if not ok else ''}")

    async def _handle_panel_plugins_enable(self, request: web.Request) -> web.Response:
        if not self._check_token(request):
            return web.HTTPFound("/panel")
        if self._plugin_manager is None:
            return web.HTTPFound("/panel?tab=plugins&err=1&msg=" + quote("插件系统未启用"))
        form = await request.post()
        plugin_id = str(form.get("id", ""))
        # MultiDict（真 aiohttp）用 getall；简易 dict（测试桩）兼容取单值/列表
        if "perm" in form and hasattr(form, "getall"):
            perms = [str(p) for p in form.getall("perm")]
        else:
            raw = form.get("perm")
            perms = [str(p) for p in (raw if isinstance(raw, (list, tuple)) else [raw]) if p]
        ok, message = await self._plugin_manager.enable(plugin_id, approved_permissions=perms)
        return web.HTTPFound(f"/panel?tab=plugins&msg={quote(message)}&err={'1' if not ok else ''}")

    async def _handle_panel_plugins_disable(self, request: web.Request) -> web.Response:
        if not self._check_token(request):
            return web.HTTPFound("/panel")
        if self._plugin_manager is None:
            return web.HTTPFound("/panel?tab=plugins&err=1&msg=" + quote("插件系统未启用"))
        form = await request.post()
        ok, message = self._plugin_manager.disable(str(form.get("id", "")))
        return web.HTTPFound(f"/panel?tab=plugins&msg={quote(message)}&err={'1' if not ok else ''}")

    async def _handle_panel_plugins_uninstall(self, request: web.Request) -> web.Response:
        if not self._check_token(request):
            return web.HTTPFound("/panel")
        if self._plugin_manager is None:
            return web.HTTPFound("/panel?tab=plugins&err=1&msg=" + quote("插件系统未启用"))
        form = await request.post()
        ok, message = self._plugin_manager.uninstall(str(form.get("id", "")))
        return web.HTTPFound(f"/panel?tab=plugins&msg={quote(message)}&err={'1' if not ok else ''}")

    async def _handle_panel_plugins_protection(self, request: web.Request) -> web.Response:
        if not self._check_token(request):
            return web.HTTPFound("/panel")
        form = await request.post()
        level = str(form.get("protection", "")).lower()
        # 双写：ConfigService（.env + settings.db + 热更新）→ Manager 运行态
        ok, message = self.config_service.update("PLUGIN_PROTECTION", level)
        if ok and self._plugin_manager is not None:
            _ok2, msg2 = self._plugin_manager.set_protection(level)
            message = (message + "；" + msg2) if _ok2 else (msg2 or message)
        return web.HTTPFound(f"/panel?tab=plugins&msg={quote(message)}&err={'1' if not ok else ''}")

    async def _handle_panel_plugins_config(self, request: web.Request) -> web.Response:
        if not self._check_token(request):
            return web.HTTPFound("/panel")
        form = await request.post()
        updates = {k: str(v) for k, v in form.items()
                   if k in ("PLUGIN_MAX_COUNT", "PLUGIN_URL_MAX_BYTES", "PLUGIN_URL_TIMEOUT",
                            "PLUGIN_ZIP_MAX_UNZIPPED_BYTES", "PLUGIN_ZIP_MAX_FILES",
                            "PLUGIN_LEGACY_CALL_TIMEOUT", "PLUGIN_LEGACY_CALL_TIMEOUT_MAX")}
        ok, message = self.config_service.update_many(updates)
        return web.HTTPFound(f"/panel?tab=plugins&msg={quote(message)}&err={'1' if not ok else ''}")
