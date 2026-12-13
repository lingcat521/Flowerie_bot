"""WebUI 请求级 i18n 接线（§5.4 卡 L2）：协商 → build_context → bind_context。

本模块是 L1 基础设施与 WebUI 之间的**唯一装配层**：

- ``resolve_request_i18n``：登录后手动选择优先，未登录按 ``Accept-Language``
  经 ``negotiate()`` 协商 → ``build_context``（请求级，**不设进程语言**）。
- 用户偏好存储维度：``webui_prefs`` 的 subject 命名空间 ``subj::{subject}::{key}``
  （§5.1 最小侵入方案）；读取时旧全局键作为 fallback，外观键（bg_*/panel_*）
  仍走全局，语言/时区键随当前 Web UI 用户持久化。
- 语言/时区选项表（§5.2 语言本名 + IANA 可读子集，按 ``zoneinfo`` 可用集合过滤）。
- 壳层 ``<html lang>`` / ``dir`` 属性（ar 等 RTL 语言按 BCP47 主语言判断）。

刻意**不导入 aiohttp**（services 层 aiohttp 使用基线锁定，见
tests/test_architecture_gates.py Gate P）：请求对象按鸭子类型取
``headers.get("Accept-Language")`` / ``query.get(...)``，中间件由
``web_ui.py`` 用 ``web.middleware`` 装饰后注册。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional, Tuple

from src.services.i18n import (
    DEFAULT_LOCALE,
    SUPPORTED_LOCALES,
    I18nContext,
    bind_context,
    build_context,
    current,
    negotiate,
)

__all__ = [
    "AUTO_VALUE",
    "LANG_PREF",
    "TIMEZONE_PREF",
    "LANGUAGE_OPTIONS",
    "RTL_LANGUAGES",
    "bind_request_i18n",
    "html_lang_dir",
    "language_drawer_state",
    "native_label",
    "negotiate_display_locale",
    "request_subject",
    "request_tr",
    "resolve_request_i18n",
    "timezone_options",
    "valid_language",
    "valid_timezone",
]

#: 表单「自动」选项的机器值（存储与协商共用）。
AUTO_VALUE = "auto"

#: 用户级偏好键（写入 subject 命名空间；外观键不受影响）。
LANG_PREF = "lang"
TIMEZONE_PREF = "timezone"

#: §5.2 支持表：语言标签 → 本名。本名是专有名词（机器值），不参与翻译回退。
LANGUAGE_OPTIONS: Tuple[Tuple[str, str], ...] = (
    ("zh-CN", "简体中文"),
    ("en-US", "English"),
    ("ja-JP", "日本語"),
    ("zh-TW", "繁體中文"),
    ("es-ES", "Español"),
    ("ru-RU", "Русский"),
    ("ko-KR", "한국어"),
    ("pt-BR", "Português"),
    ("fr-FR", "Français"),
    ("de-DE", "Deutsch"),
    ("ar", "العربية"),
    ("id-ID", "Bahasa Indonesia"),
    ("vi-VN", "Tiếng Việt"),
    ("th-TH", "ภาษาไทย"),
    ("tr-TR", "Türkçe"),
    ("hi-IN", "हिन्दी"),
    ("it-IT", "Italiano"),
    ("pl-PL", "Polski"),
    ("uk-UA", "Українська"),
    ("nl-NL", "Nederlands"),
)

#: RTL 书写语言（BCP47 主语言子标签判断；p0 外语言按主标签智能处理）。
RTL_LANGUAGES = frozenset({"ar", "he", "fa", "ur"})

#: 常用 IANA 时区子集候选；运行时按 ``zoneinfo.available_timezones()`` 过滤，
#: **不硬编码全量列表**。无 tzdata 的瘦部署退回最小静态集。
_PREFERRED_TIMEZONES: Tuple[str, ...] = (
    "UTC",
    "Asia/Shanghai",
    "Asia/Hong_Kong",
    "Asia/Taipei",
    "Asia/Tokyo",
    "Asia/Seoul",
    "Asia/Singapore",
    "Asia/Bangkok",
    "Asia/Dubai",
    "Europe/London",
    "Europe/Paris",
    "Europe/Moscow",
    "America/New_York",
    "America/Los_Angeles",
    "America/Sao_Paulo",
    "Australia/Sydney",
    "Pacific/Auckland",
)
_FALLBACK_TIMEZONES: Tuple[str, ...] = ("UTC", "Asia/Shanghai")


def timezone_options() -> Tuple[str, ...]:
    """显示时区下拉的可读子集：候选 ∩ zoneinfo 可用集合（顺序保持候选优先级）。"""
    from zoneinfo import available_timezones

    try:
        available = available_timezones()
    except Exception:  # noqa: BLE001 - 无 tzdata 时退回静态最小集，不阻断渲染
        return _FALLBACK_TIMEZONES
    if not available:
        return _FALLBACK_TIMEZONES
    kept = [tz for tz in _PREFERRED_TIMEZONES if tz in available]
    return tuple(kept) if kept else ("UTC",)


def native_label(tag: str) -> str:
    """语言标签 → 本名（下拉与「当前生效」展示用）；未命中返回标签本身。"""
    for candidate, label in LANGUAGE_OPTIONS:
        if candidate == tag:
            return label
    return tag


def valid_language(value: str) -> bool:
    """POST 校验：auto 或受支持语言标签（§5.2 表）。"""
    return value == AUTO_VALUE or value in SUPPORTED_LOCALES


def valid_timezone(value: str) -> bool:
    """POST 校验：auto 或当前部署可用的 IANA 区域名。"""
    if value == AUTO_VALUE:
        return True
    from zoneinfo import available_timezones

    try:
        return value in available_timezones()
    except Exception:  # noqa: BLE001 - 无 tzdata 时只接受 auto
        return False


def local_timezone_name() -> Optional[str]:
    """部署本地时区名（auto 的实际生效值；取不到返回 None → 格式化落 UTC）。"""
    try:
        zone = datetime.now().astimezone().tzinfo
    except OSError, ValueError:
        return None
    return getattr(zone, "key", None)


def request_subject(server: Any, request: Any) -> Optional[str]:
    """当前 Web UI 用户标识：已登录（Bearer/Cookie 会话）= 管理员用户名；未登录 None。

    单管理员部署模型（B0b §5）下是单值；subject 维度让偏好存储天然支持
    多用户扩展。``_check_token`` 同一鉴权口径，未登录不读偏好。
    """
    if not server._check_token(request):
        return None
    try:
        return server._effective_credentials()[0] or None
    except Exception:  # noqa: BLE001 - 凭据读取失败不阻断协商（仍走 Accept-Language）
        return None


def _user_pref(server: Any, subject: Optional[str], key: str) -> str:
    """读用户级偏好：subject 命名空间优先，旧全局键作 fallback；缺失/空串 = auto。"""
    value = server._pref(key, AUTO_VALUE, subject=subject)
    return value if value else AUTO_VALUE


def resolve_request_i18n(server: Any, request: Any) -> I18nContext:
    """请求级上下文：手动选择（登录后）> Accept-Language 协商 > 系统语言 > zh-CN。"""
    subject = request_subject(server, request)
    preferred = _user_pref(server, subject, LANG_PREF)
    tz_value = _user_pref(server, subject, TIMEZONE_PREF)
    header = None
    headers = getattr(request, "headers", None)
    if headers is not None:
        header = headers.get("Accept-Language")
    locale = negotiate(header, preferred=preferred if preferred != AUTO_VALUE else None)
    timezone = tz_value if tz_value != AUTO_VALUE else local_timezone_name()
    return build_context(locale=locale, timezone=timezone)


def negotiate_display_locale(server: Any, request: Any, preferred: str) -> str:
    """POST 后按目标选择计算实际生效语言（auto → 按请求协商），用于成功提示渲染。"""
    header = None
    headers = getattr(request, "headers", None)
    if headers is not None:
        header = headers.get("Accept-Language")
    return negotiate(header, preferred=preferred if preferred != AUTO_VALUE else None)


def bind_request_i18n(server: Any, request: Any):
    """中间件用：绑定当前请求的 i18n 上下文（contextvars，请求结束自动还原）。"""
    return bind_context(resolve_request_i18n(server, request))


def language_drawer_state(server: Any, request: Optional[Any] = None) -> dict:
    """语言抽屉渲染状态：已保存偏好 + 校验失败的提交回显 + 展开标记。"""
    subject = request_subject(server, request) if request is not None else None
    saved_lang = _user_pref(server, subject, LANG_PREF)
    saved_tz = _user_pref(server, subject, TIMEZONE_PREF)
    query = getattr(request, "query", None)
    echo_lang = query.get("ui_lang") if query else None
    echo_tz = query.get("ui_timezone") if query else None
    return {
        "open": bool(query and query.get("lang_open") == "1"),
        "lang": echo_lang or saved_lang,
        "timezone": echo_tz or saved_tz,
        "saved_lang": saved_lang,
        "saved_timezone": saved_tz,
    }


def request_tr(key: str, fallback: str, **params: Any) -> str:
    """壳层渲染翻译入口（L3 注入点）：有请求上下文走 ``ctx.tr``，否则回落硬编码值。

    - 调用方把迁移前的字面量保留为 ``fallback`` 常量，无 i18n 装配（离线脚本、
      未绑定上下文的单元测试）时渲染结果与迁移前完全一致；
    - 缺键回退链由 ``Translator`` 负责（同语言 → 宿主默认 zh-CN → 通用提示），
      本函数**不**接管缺键，以免掩盖 missing-default 类资源缺口（由
      ``check_resources`` 钉住）。
    """
    ctx = current()
    if ctx is None:
        if params:
            try:
                return fallback.format(**params)
            except (KeyError, ValueError):
                return fallback
        return fallback
    return ctx.tr(key, **params)


def html_lang_dir() -> Tuple[str, str]:
    """壳层 ``<html lang>`` / ``dir``：取当前请求上下文；未绑定回落宿主默认。

    回落仅发生在无请求的直接渲染（离线脚本/单元测试），不是进程级语言——
    翻译器仍由请求上下文提供（L1 硬约束）。
    """
    ctx = current()
    locale = ctx.locale if ctx is not None else None
    lang = locale or DEFAULT_LOCALE
    base = lang.split("-")[0].lower()
    return lang, ("rtl" if base in RTL_LANGUAGES else "ltr")


def effective_timezone_name(ctx: Optional[I18nContext]) -> str:
    """当前实际生效时区名（auto → 部署本地时区；都取不到落 UTC）。"""
    if ctx is not None and ctx.timezone:
        return ctx.timezone
    return local_timezone_name() or "UTC"


def effective_locale_label(ctx: Optional[I18nContext]) -> str:
    """当前实际生效语言展示串：本名（标签）。"""
    tag = ctx.locale if ctx is not None else DEFAULT_LOCALE
    return f"{native_label(tag)}（{tag}）"
