"""Flowerie i18n 基础设施（计划书 §5.4 卡 L1）。

纯 stdlib 实现（requirements 不允许新增依赖）：PO 资源源格式 + 最小解析器、
20 语言 CLDR 衍生格式/复数表、请求级协商与 contextvars 隔离、缺译回退与
构建检查。为后续业务卡（L2 WebUI 接线、L3 字符串迁移、L5 翻译交付）提供
唯一文案入口 ``tr`` / ``tr_n``。

装配契约（L2 起遵守）：每个请求 ``build_context(locale=..., timezone=...)``
+ ``bind_context(ctx)``；**禁止设置进程级当前语言**。
"""

from __future__ import annotations

from .catalog import RESOURCE_VERSION, Catalog, CatalogStore, Message, parse_po_text
from .check import CheckError, check_resources, summarize
from .context import (
    I18nContext,
    MissingKey,
    MissingKeyRegistry,
    Translator,
    bind_context,
    build_context,
    current,
    tr,
    tr_n,
)
from .format import LOCALE_FORMATS, format_date, format_datetime, format_number, format_time, resolve_timezone
from .negotiate import (
    DEFAULT_LOCALE,
    DEFAULT_VARIANT_MAP,
    SUPPORTED_LOCALES,
    match_language,
    negotiate,
    normalize_tag,
    parse_accept_language,
    system_language,
)
from .plural import nplurals, plural_category, plural_index

__all__ = [
    "Catalog",
    "CatalogStore",
    "CheckError",
    "DEFAULT_LOCALE",
    "DEFAULT_VARIANT_MAP",
    "I18nContext",
    "LOCALE_FORMATS",
    "Message",
    "MissingKey",
    "MissingKeyRegistry",
    "RESOURCE_VERSION",
    "SUPPORTED_LOCALES",
    "Translator",
    "bind_context",
    "build_context",
    "check_resources",
    "current",
    "format_date",
    "format_datetime",
    "format_number",
    "format_time",
    "match_language",
    "negotiate",
    "nplurals",
    "normalize_tag",
    "parse_accept_language",
    "parse_po_text",
    "plural_category",
    "plural_index",
    "resolve_timezone",
    "summarize",
    "system_language",
    "tr",
    "tr_n",
]
