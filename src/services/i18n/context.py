"""请求级只读 i18n 上下文：translator + locale + timezone，contextvars 线程/任务隔离。

硬约束（§5.3-1）：**禁止给整个进程设置当前用户语言**。当前语言只存在于
bind_context 绑定出的请求上下文（contextvars，线程与 asyncio 任务各自独立）；
未绑定时 current() 返回 None、模块级 tr() 抛 LookupError——交付给 L2/L3 的
装配契约就是「每个请求 build_context + bind_context」。

缺译处理（§5.3-2）：缺译键先查同语言资源再查宿主默认 zh-CN；一律记录到
MissingKeyRegistry；默认资源也缺失时返回本地化通用提示（不含内部键、不抛
异常，绝不产生 500）。
"""

from __future__ import annotations

import contextvars
import html
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .catalog import CatalogStore
from .format import format_date, format_datetime, format_number, format_time
from .negotiate import DEFAULT_LOCALE
from .plural import plural_index

__all__ = [
    "MissingKey",
    "MissingKeyRegistry",
    "Translator",
    "I18nContext",
    "build_context",
    "bind_context",
    "current",
    "tr",
    "tr_n",
]

#: 键切分：``ui.appearance.language.apply`` → 命名空间 ``ui`` + 子键
#: ``appearance.language.apply``；无点的键归入 common 命名空间。
DEFAULT_NAMESPACE = "common"

#: 缺译通用提示键（common 命名空间，各语言自译；再缺则用兜底常量）。
MISSING_NOTICE_KEY = "i18n.missing_notice"
MISSING_NOTICE_FALLBACK = "（文案暂缺）"

#: 参数占位符：与 catalog._PARAM_RE 同口径，渲染时按上下文转义。
_PARAM_RE = re.compile(r"(?<!\{)\{([A-Za-z_][A-Za-z0-9_]*)\}(?!\})")


@dataclass(frozen=True)
class MissingKey:
    """一次缺译记录（去重键 = locale + namespace + key + reason）。"""

    locale: str
    namespace: str
    key: str
    reason: str  # missing | empty | no-plural | no-default


class MissingKeyRegistry:
    """线程安全的缺译键登记器：供构建检查与运维排查（运行期只记录，不抛）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._entries: Dict[Tuple[str, str, str, str], MissingKey] = {}

    def record(self, locale: str, namespace: str, key: str, reason: str) -> None:
        with self._lock:
            self._entries[(locale, namespace, key, reason)] = MissingKey(locale, namespace, key, reason)

    def snapshot(self) -> List[MissingKey]:
        with self._lock:
            return list(self._entries.values())

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


class _SafeParams(dict):
    """format_map 的容错字典：缺参返回空串、非法模板不抛（不产生 500）。"""

    def __missing__(self, key: str) -> str:  # type: ignore[override]
        return ""


def _escape_value(value: Any, escape: str) -> Any:
    text = "" if value is None else str(value)
    if escape == "html":
        return html.escape(text)
    return text


def _render(template: str, params: Mapping[str, Any], escape: str) -> str:
    safe = {name: _escape_value(value, escape) for name, value in params.items()}
    try:
        return template.format_map(_SafeParams(safe))
    except (KeyError, IndexError, ValueError, AttributeError, TypeError):
        # 模板畸形（单侧花括号、{name.attr} 属性访问等）：降级为原文，不抛
        return template


def split_key(key: str, default_namespace: str = DEFAULT_NAMESPACE) -> Tuple[str, str]:
    """``ns.sub.key`` → (ns, sub.key)；无命名分隔时整体作为子键。"""
    if "." in key:
        namespace, _, subkey = key.partition(".")
        if namespace and subkey:
            return namespace, subkey
    return default_namespace, key


class Translator:
    """绑定单一语言的翻译器：tr / tr_n，缺译回退到宿主默认语言。"""

    def __init__(
        self,
        store: CatalogStore,
        locale: str,
        *,
        default_locale: str = DEFAULT_LOCALE,
        registry: Optional[MissingKeyRegistry] = None,
        escape: str = "text",
    ) -> None:
        self._store = store
        self._locale = locale
        self._default_locale = default_locale
        self._registry = registry if registry is not None else MissingKeyRegistry()
        self._escape = escape

    @property
    def locale(self) -> str:
        return self._locale

    @property
    def registry(self) -> MissingKeyRegistry:
        return self._registry

    @property
    def escape(self) -> str:
        return self._escape

    def _notice(self) -> str:
        """缺键且默认也缺时的本地化通用提示（绝不返回内部键）。"""
        catalog = self._store.get(self._locale, DEFAULT_NAMESPACE)
        message = catalog.get(MISSING_NOTICE_KEY)
        if message is not None:
            text = message.str_for(0)
            if text:
                return text
        catalog = self._store.get(self._default_locale, DEFAULT_NAMESPACE)
        message = catalog.get(MISSING_NOTICE_KEY)
        if message is not None:
            text = message.str_for(0)
            if text:
                return text
        return MISSING_NOTICE_FALLBACK

    def _resolve(self, key: str) -> Tuple[str, str]:
        return split_key(key)

    def tr(self, key: str, **params: Any) -> str:
        """唯一文案入口（单数）：查同语言 → 缺译回退默认 → 通用提示。"""
        namespace, subkey = self._resolve(key)
        catalog = self._store.get(self._locale, namespace)
        message = catalog.get(subkey)
        if message is not None:
            text = message.str_for(0)
            if text:
                return _render(text, params, self._escape)
            self._registry.record(self._locale, namespace, key, "empty")
        else:
            self._registry.record(self._locale, namespace, key, "missing")
        # 默认语言回退
        if self._locale != self._default_locale:
            default_catalog = self._store.get(self._default_locale, namespace)
            default_message = default_catalog.get(subkey)
            if default_message is not None:
                text = default_message.str_for(0)
                if text:
                    return _render(text, params, self._escape)
            self._registry.record(self._default_locale, namespace, key, "no-default")
        return self._notice()

    def tr_n(self, key: str, n: int, **params: Any) -> str:
        """复数入口：按语言的 CLDR 复数规则选 msgstr，回退链与 tr 一致。"""
        namespace, subkey = self._resolve(key)
        merged: Dict[str, Any] = {"n": n, **params}
        catalog = self._store.get(self._locale, namespace)
        message = catalog.get(subkey)
        if message is not None:
            if not message.is_plural:
                self._registry.record(self._locale, namespace, key, "no-plural")
                text = message.str_for(0)
                if text:
                    return _render(text, merged, self._escape)
            else:
                index = plural_index(self._locale, n)
                text = message.str_for(index)
                if text:
                    return _render(text, merged, self._escape)
                self._registry.record(self._locale, namespace, key, "empty")
        else:
            self._registry.record(self._locale, namespace, key, "missing")
        # 默认语言回退（复数按默认语言的规则重选下标）
        if self._locale != self._default_locale:
            default_catalog = self._store.get(self._default_locale, namespace)
            default_message = default_catalog.get(subkey)
            if default_message is not None:
                if default_message.is_plural:
                    index = plural_index(self._default_locale, n)
                    text = default_message.str_for(index)
                else:
                    text = default_message.str_for(0)
                if text:
                    return _render(text, merged, self._escape)
            self._registry.record(self._default_locale, namespace, key, "no-default")
        return self._notice()


@dataclass(frozen=True)
class I18nContext:
    """请求级只读上下文：语言 + 时区 + 翻译器（不可变，跨线程共享安全）。"""

    locale: str
    timezone: Optional[str] = None
    translator: Optional[Translator] = None
    escape: str = "text"
    store: Optional[CatalogStore] = field(default=None, repr=False)

    def tr(self, key: str, **params: Any) -> str:
        translator = self.translator
        if translator is None:
            raise LookupError("i18n context without translator")
        return translator.tr(key, **params)

    def tr_n(self, key: str, n: int, **params: Any) -> str:
        translator = self.translator
        if translator is None:
            raise LookupError("i18n context without translator")
        return translator.tr_n(key, n, **params)

    def format_number(self, value: int | float, *, decimals: Optional[int] = None) -> str:
        return format_number(value, self.locale, decimals=decimals)

    def format_date(self, dt: datetime, *, weekday: bool = False) -> str:
        return format_date(dt, self.locale, self.timezone, fallback_tz="UTC", weekday=weekday)

    def format_time(self, dt: datetime, *, seconds: bool = False) -> str:
        return format_time(dt, self.locale, self.timezone, fallback_tz="UTC", seconds=seconds)

    def format_datetime(self, dt: datetime, *, seconds: bool = False) -> str:
        return format_datetime(dt, self.locale, self.timezone, fallback_tz="UTC", seconds=seconds)


_CURRENT: contextvars.ContextVar[Optional[I18nContext]] = contextvars.ContextVar("flowerie_i18n_context", default=None)


def build_context(
    *,
    locale: str,
    timezone: Optional[str] = None,
    store: Optional[CatalogStore] = None,
    registry: Optional[MissingKeyRegistry] = None,
    escape: str = "text",
    default_locale: str = DEFAULT_LOCALE,
) -> I18nContext:
    """构造请求上下文（不绑定：绑定用 bind_context）。store 缺省指向包内 locales。"""
    if store is None:
        store = CatalogStore()
    translator = Translator(store, locale, default_locale=default_locale, registry=registry, escape=escape)
    return I18nContext(locale=locale, timezone=timezone, translator=translator, escape=escape, store=store)


@contextmanager
def bind_context(ctx: I18nContext):
    """把 ctx 绑定到当前线程/任务（contextvars token，退出即还原）。

    用法::

        with bind_context(ctx):
            ctx.tr("common.save")
    """
    token = _CURRENT.set(ctx)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def current() -> Optional[I18nContext]:
    """当前线程/任务的请求上下文；未绑定返回 None（从不回退到进程级默认）。"""
    return _CURRENT.get()


def tr(key: str, **params: Any) -> str:
    """模块级便捷入口：要求当前请求已绑定上下文，否则抛 LookupError。

    刻意不回退全局语言——「进程当前语言」不存在（§5.3-1）。
    """
    ctx = _CURRENT.get()
    if ctx is None:
        raise LookupError("no i18n context bound for this request; use build_context/bind_context")
    return ctx.tr(key, **params)


def tr_n(key: str, n: int, **params: Any) -> str:
    """模块级复数便捷入口（绑定校验同 tr）。"""
    ctx = _CURRENT.get()
    if ctx is None:
        raise LookupError("no i18n context bound for this request; use build_context/bind_context")
    return ctx.tr_n(key, n, **params)
