"""构建检查：check_resources() —— L6 CI 门禁的入口。

检查口径（§5.3-2 / §5.4）：
- ``missing-default``：某命名空间缺少默认语言（zh-CN）资源文件；
- ``missing-key``：某语言缺少默认语言已有的键（增量交付的漏项探测器）；
- ``empty-msgstr``：空译文——占位文件不能冒充已交付（§5.4 硬要求）；
- ``duplicate-key``：同一 PO 内重复 msgid（首个生效，其余记错）。

只报告不抛异常；调用方按错误码决定门禁策略。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Set, Tuple

from .catalog import CatalogStore
from .negotiate import DEFAULT_LOCALE

__all__ = ["CheckError", "check_resources"]

#: 错误码（稳定契约，L6 直接按码分类）。
CODE_MISSING_DEFAULT = "missing-default"
CODE_MISSING_KEY = "missing-key"
CODE_EMPTY_MSGSTR = "empty-msgstr"
CODE_DUPLICATE_KEY = "duplicate-key"


@dataclass(frozen=True)
class CheckError:
    code: str
    language: str
    namespace: str
    detail: str

    def __str__(self) -> str:
        return f"[{self.code}] {self.language}/{self.namespace}: {self.detail}"


def check_resources(
    base_dir: Optional[str | Path] = None,
    *,
    languages: Optional[Iterable[str]] = None,
    default_locale: str = DEFAULT_LOCALE,
    namespaces: Optional[Iterable[str]] = None,
) -> List[CheckError]:
    """扫描资源树，返回全部错误（顺序稳定：语言 → 命名空间 → 码）。

    - base_dir 缺省为包内 locales 目录；
    - languages 缺省为目录下出现的全部语言（P0..P3 占位也算，正是要抓空译文）；
    - 某语言在某命名空间**没有**文件不算错（增量交付），但已有文件里任何
      空译文 / 缺键 / 重复键都算错。
    """
    store = CatalogStore(base_dir)
    base = store.base_dir
    if not base.is_dir():
        return [CheckError(CODE_MISSING_DEFAULT, default_locale, "*", f"resource dir missing: {base}")]

    ns_names: Sequence[str]
    if namespaces is not None:
        ns_names = tuple(namespaces)
    else:
        ns_names = tuple(sorted(p.name for p in base.iterdir() if p.is_dir()))
    lang_filter: Optional[Set[str]] = set(languages) if languages is not None else None

    errors: List[CheckError] = []
    for namespace in ns_names:
        ns_dir = base / namespace
        po_files = sorted(ns_dir.glob("*.po"))
        default_file = ns_dir / f"{default_locale}.po"
        if not default_file.is_file():
            errors.append(CheckError(CODE_MISSING_DEFAULT, default_locale, namespace, "default resource file missing"))
            continue
        default_catalog = store.get(default_locale, namespace)
        default_keys = set(default_catalog.messages)
        seen_langs: Set[str] = set()
        for po in po_files:
            language = po.stem
            if lang_filter is not None and language not in lang_filter:
                continue
            seen_langs.add(language)
            catalog = store.get(language, namespace)
            for dup in catalog.duplicates:
                errors.append(CheckError(CODE_DUPLICATE_KEY, language, namespace, f"duplicate msgid: {dup!r}"))
            for msgid, message in catalog.messages.items():
                if not any(message.msgstrs):
                    errors.append(CheckError(CODE_EMPTY_MSGSTR, language, namespace, f"empty msgstr: {msgid!r}"))
                elif message.is_plural and any(not text for text in message.msgstrs):
                    errors.append(CheckError(CODE_EMPTY_MSGSTR, language, namespace, f"empty plural form: {msgid!r}"))
            missing = default_keys - set(catalog.messages)
            for msgid in sorted(missing):
                errors.append(CheckError(CODE_MISSING_KEY, language, namespace, f"key missing: {msgid!r}"))
    return errors


def summarize(errors: Sequence[CheckError]) -> str:
    """给 CI 输出的单行摘要。"""
    if not errors:
        return "i18n resources: OK"
    codes: Tuple[str, ...] = (CODE_MISSING_DEFAULT, CODE_MISSING_KEY, CODE_EMPTY_MSGSTR, CODE_DUPLICATE_KEY)
    parts = [
        f"{code}={sum(1 for e in errors if e.code == code)}" for code in codes if any(e.code == code for e in errors)
    ]
    return f"i18n resources: {len(errors)} error(s): " + ", ".join(parts)
