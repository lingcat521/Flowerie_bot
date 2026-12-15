"""Stable page identities for the 3.0 shell; independent of user-supplied titles."""

from src.services.webui_render.i18n_runtime import request_tr


class LocalizedEyebrow:
    """3.0 壳英文装饰 eyebrow 的可翻译包装（计划书 §4.2：简中沿用英文装饰文案）。

    ``WORKSPACE_PRESENTATION`` 的消费方（platform_pages）直接把表内元组塞进
    模板占位；翻译因此推迟到 ``str()`` 时按当前请求上下文（i18n_runtime）解析，
    无上下文回落英文原文——视觉与迁移前完全一致。键命名空间
    ``workspace.eyebrow.<page>``，与旧壳 ``page.<key>.eyebrow`` 分列两表。
    """

    __slots__ = ("_key", "_fallback")

    def __init__(self, key: str, fallback: str) -> None:
        self._key = key
        self._fallback = fallback

    def __str__(self) -> str:
        return request_tr(self._key, self._fallback)

    def __repr__(self) -> str:
        return f"LocalizedEyebrow({self._key!r}, {self._fallback!r})"


def _eyebrow(key: str, text: str) -> LocalizedEyebrow:
    return LocalizedEyebrow(f"workspace.eyebrow.{key}", text)


WORKSPACE_PRESENTATION = {
    "qq-business": ("qq", LocalizedEyebrow("social.qqTitle", "Group Questions")),
    "wechat-business": ("wechat", LocalizedEyebrow("social.wechatTitle", "WeChat Service")),
    "instagram-business": ("instagram", LocalizedEyebrow("social.instagramTitle", "Direct Messages")),
    "feishu-business": ("feishu", LocalizedEyebrow("social.feishuTitle", "Meeting Notes")),
    "x-studio": ("x", LocalizedEyebrow("xdesk.eyebrow", "X Studio")),
    "workflows": ("diagnostics", LocalizedEyebrow("desk.eyebrow", "Business Desk")),
    "overview": ("overview", _eyebrow("overview", "Workspace Overview")),
    "platform": ("platform", _eyebrow("platform", "Platform Hub")),
    "account-overview": ("account", _eyebrow("account-overview", "Account Overview")),
    "account-picker": ("profiles", _eyebrow("account-picker", "Account Switcher")),
    "account-new": ("account", _eyebrow("account-new", "Account Setup")),
    "chats": ("private", _eyebrow("chats", "Conversation Desk")),
    "connections": ("connections", _eyebrow("connections", "Connection Center")),
    "connection-new": ("connections", _eyebrow("connection-new", "Connection Wizard")),
    "diagnostics": ("diagnostics", _eyebrow("diagnostics", "Connection Diagnostics")),
    "config": ("config", _eyebrow("config", "Account Configuration")),
    "system": ("config", _eyebrow("system", "System Settings")),
    "apps": ("plugins", _eyebrow("apps", "Application Studio")),
    "app-detail": ("plugins", _eyebrow("app-detail", "Application Details")),
    "upgrade": ("upgrade", _eyebrow("upgrade", "Upgrade Planner")),
    "rollback": ("upgrade", _eyebrow("rollback", "Revision Recovery")),
    "scope": ("scope", _eyebrow("scope", "Deployment Scope")),
    "uninstall": ("uninstall", _eyebrow("uninstall", "Application Removal")),
}


def workspace_page_kind(path: str) -> str:
    """按固定路由段位识别页面类型（/panel/platforms/{pid} 的 pid 是用户数据，不参与关键字匹配）。"""
    parts = [part for part in str(path or "").strip("/").split("/") if part]
    if not parts:
        return "platform"
    last = parts[-1]
    if path == "/panel/x" or last == "studio":
        return "x-studio"
    if last == "workflows":
        return "workflows"
    if len(parts) >= 3 and parts[0] == "panel" and parts[1] == "platforms":
        pid = parts[2]
        if len(parts) == 3:
            return "account-new" if pid == "new" else "platform"
        if parts[3] != "accounts":
            return "platform"
        if len(parts) == 4:
            return "account-picker"
        if len(parts) == 5:
            return "account-new" if parts[4] == "new" else "account-overview"
        section = parts[5]
        if section == "connections" and len(parts) >= 7 and parts[6] == "new":
            return "connection-new"
        if section == "business":
            return f"{pid}-business" if pid in {"qq", "wechat", "instagram", "feishu"} else "platform"
        return {
            "overview": "account-overview",
            "chats": "chats",
            "connections": "connections",
            "diagnostics": "diagnostics",
            "config": "config",
        }.get(section, "account-overview")
    if len(parts) >= 2 and parts[0] == "panel" and parts[1] == "apps":
        if len(parts) == 2:
            return "apps"
        if len(parts) == 3:
            return "apps" if parts[2] == "install" else "app-detail"
        section = parts[3]
        return section if section in ("upgrade", "rollback", "scope", "uninstall") else "app-detail"
    if len(parts) >= 2 and parts[0] == "panel" and parts[1] == "system":
        return "system"
    if last == "new":
        return "account-new"
    if last == "overview":
        return "overview"
    return "platform"
