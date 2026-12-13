"""Web UI HTTP listener lifecycle and cleanup of partially started aiohttp runners."""

from typing import TYPE_CHECKING

from aiohttp import web

from src.utils.logging_setup import get_logger

if TYPE_CHECKING:
    from src.plugins.app_deploy import DeploymentEngine
    from src.services.web_ui import WebUIServer
    from src.services.webui_render.platform_services import BusinessServices, PlatformServices

logger = get_logger(__name__)
WEBUI_SERVER_KEY: web.AppKey["WebUIServer"] = web.AppKey("webui_server")
PLATFORM_SERVICES_KEY: web.AppKey["PlatformServices"] = web.AppKey("platform_services")
BUSINESS_SERVICES_KEY: web.AppKey["BusinessServices"] = web.AppKey("business_services")
APP_DEPLOY_ENGINE_KEY: web.AppKey["DeploymentEngine"] = web.AppKey("app_deploy_engine")


async def read_upload_form(request: web.Request, field: str, limit: int):
    """Apply the route's multipart allowance only after authentication."""
    if isinstance(request, web.Request) and request.content_type == "multipart/form-data":
        request = request.clone(client_max_size=limit + 1024 * 1024)
    form = await request.post()
    try:
        upload = form.get(field)
        if not getattr(upload, "filename", ""):
            return form, "", None
        return form, upload.filename, upload.file.read(limit + 1)
    finally:
        # aiohttp cleans up the original request, not a cloned request.
        for part in form.values():
            if isinstance(part, web.FileField):
                part.file.close()


class WebUILifecycleMixin:
    @staticmethod
    def effective_host(config) -> str:
        """实际监听地址：WEB_UI_ALLOW_LAN=true 时强制 0.0.0.0（局域网/公网可访问），否则用 WEB_UI_HOST。

        显式开关设计：默认只监听本机回环；想从其他设备访问必须显式开 WEB_UI_ALLOW_LAN，
        避免误配 WEB_UI_HOST 导致后台意外暴露。
        """
        if getattr(config, "WEB_UI_ALLOW_LAN", False):
            return "0.0.0.0"
        return str(getattr(config, "WEB_UI_HOST", "127.0.0.1") or "127.0.0.1")

    async def start(self) -> None:
        if self._runner is not None:
            return
        app = self.build_app()
        # OAuth callbacks carry a one-use authorization code. Never log request targets.
        self._runner = web.AppRunner(app, access_log_format="%a %t %s %b %Tf")
        try:
            await self._runner.setup()
            host = self.effective_host(self.config)
            self._site = web.TCPSite(self._runner, host, self.config.WEB_UI_PORT)
            await self._site.start()
        except BaseException:
            try:
                await self.stop()
            except Exception:
                logger.exception("web_ui_start_cleanup_failed")
            raise
        if host in ("0.0.0.0", "::"):
            logger.warning(
                "web_ui bound to %s（WEB_UI_ALLOW_LAN=true）：管理后台对网络内所有设备可见。"
                "请确认 WEB_UI_PASSWORD 已设置强密码，且仅通过可信渠道（内网穿透/防火墙白名单）暴露公网",
                host, extra={"event": "config_reload"})
        logger.info("Web UI started on %s:%s", host, self.config.WEB_UI_PORT,
                    extra={"event": "config_reload"})

    async def stop(self) -> None:
        runner, self._runner = self._runner, None
        self._site = None
        try:
            # AppRunner also stops any site that was created before startup failed.
            if runner is not None:
                await runner.cleanup()
        finally:
            self._tokens.clear()
        logger.info("Web UI stopped", extra={"event": "config_reload"})
