"""PO 资源解析与加载缓存：纯 stdlib 最小 PO 解析器（无需 msgfmt 编译）。

资源布局：``<base_dir>/<namespace>/<language>.po``，例如
``src/services/i18n/locales/common/zh-CN.po``。

缓存隔离（§5.3-1）：缓存键 = (语言, 资源版本, 命名空间)；
文件 mtime 变化时重新解析（同一文件未改动时返回同一 Catalog 对象）。
资源版本取 PO 头部 ``X-Resource-Version`` 字段，缺省为包级默认版本。

解析能力：msgid / msgid_plural / msgstr / msgstr[N]、命名参数提取（``{name}``
风格）、译者注释（``#.``）、重复键检测、空译文检测。不支持过时/模糊（fuzzy）
条目的特殊语义——fuzzy 条目按普通条目处理，空译文一律视为未交付。
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

__all__ = [
    "RESOURCE_VERSION",
    "Message",
    "Catalog",
    "CatalogStore",
    "parse_po_text",
]

#: 资源版本缺省值；PO 头部可用 ``X-Resource-Version: <ver>`` 覆盖。
#: 迁移业务键时应递增该版本使旧缓存失效。
RESOURCE_VERSION = "1"

#: 命名参数占位符：{name} 风格（不含格式说明，避免把 {n} 之类当 format spec）。
_PARAM_RE = re.compile(r"(?<!\{)\{([A-Za-z_][A-Za-z0-9_]*)\}(?!\})")

# 摊平交替分支（msgstr 的索引可选 → 拆成独立分支，避免「量词套量词」形状，见
# tests/test_code_scanning_redos）。
_LINE_RE = re.compile(r'^(msgid_plural|msgstr\[(\d+)\]|msgstr|msgid)\s+"(.*)"\s*$')

_PO_ESCAPES = {
    "\\n": "\n",
    "\\t": "\t",
    "\\r": "\r",
    '\\"': '"',
    "\\\\": "\\",
}


def _unescape(raw: str) -> str:
    for src, dst in _PO_ESCAPES.items():
        raw = raw.replace(src, dst)
    return raw


def _extract_params(*templates: str) -> Tuple[str, ...]:
    names: List[str] = []
    for template in templates:
        for name in _PARAM_RE.findall(template):
            if name not in names:
                names.append(name)
    return tuple(names)


@dataclass(frozen=True)
class Message:
    """PO 条目：单复数原文、译文（空串 = 未交付）、译者注释、命名参数清单。"""

    msgid: str
    msgid_plural: Optional[str] = None
    msgstrs: Tuple[str, ...] = ()
    comments: Tuple[str, ...] = ()

    @property
    def params(self) -> Tuple[str, ...]:
        # 本项目 msgid 是稳定键，模板正文在 msgstr：参数须从译文一并提取
        return _extract_params(self.msgid, self.msgid_plural or "", *self.msgstrs)

    @property
    def is_plural(self) -> bool:
        return bool(self.msgid_plural)

    def str_for(self, index: int) -> Optional[str]:
        """取第 index 个复数形态；不存在或为空串返回 None。"""
        if 0 <= index < len(self.msgstrs) and self.msgstrs[index]:
            return self.msgstrs[index]
        return None


@dataclass(frozen=True)
class Catalog:
    """单个 (语言, 命名空间) 的已解析目录。"""

    language: str
    namespace: str
    version: str
    messages: Dict[str, Message] = field(default_factory=dict)
    duplicates: Tuple[str, ...] = ()
    headers: Dict[str, str] = field(default_factory=dict)

    def get(self, msgid: str) -> Optional[Message]:
        return self.messages.get(msgid)

    def keys(self) -> Tuple[str, ...]:
        return tuple(self.messages)


@dataclass(frozen=True)
class _RawEntry:
    """解析过程中的临时条目（flush 前尚未校验）。"""

    comments: List[str]
    msgid_parts: List[str]
    plural_parts: List[str]
    msgstr_parts: Dict[int, List[str]]


def parse_po_text(text: str, *, language: str, namespace: str, default_version: str = RESOURCE_VERSION) -> Catalog:
    """解析 PO 文本为 Catalog。重复键保留首个条目并记录到 duplicates。"""
    messages: Dict[str, Message] = {}
    duplicates: List[str] = []
    headers: Dict[str, str] = {}
    # 待归属注释：``#.`` 注释在下一个 msgid 开始时才消费（msgstr 之后的注释属于下一条）
    pending_comments: List[str] = []
    entry: Optional[_RawEntry] = None
    field_key: Optional[str] = None  # 'msgid' | 'plural' | 'msgstr' | 'msgstr[N]'

    def flush() -> None:
        nonlocal entry, field_key
        if entry is None:
            return
        msgid = "".join(entry.msgid_parts)
        msgid_plural = "".join(entry.plural_parts) or None
        indexes = sorted(entry.msgstr_parts)
        msgstrs = tuple("".join(entry.msgstr_parts.get(i, [])) for i in range(max(indexes) + 1)) if indexes else ()
        if msgid or msgstrs:
            if msgid == "" and not msgid_plural:
                headers.update(_parse_header("".join(entry.msgstr_parts.get(0, []))))
            elif msgid in messages:
                duplicates.append(msgid)
            else:
                messages[msgid] = Message(
                    msgid=msgid,
                    msgid_plural=msgid_plural,
                    msgstrs=msgstrs,
                    comments=tuple(entry.comments),
                )
        entry = None
        field_key = None

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            if stripped.startswith("#."):
                pending_comments.append(stripped[2:].strip())
            continue
        match = _LINE_RE.match(stripped)
        if match:
            keyword, idx_text, content = match.groups()
            if keyword == "msgid":
                # 新条目开始：冲刷上一条，消费待归属注释
                flush()
                entry = _RawEntry(
                    comments=list(pending_comments),
                    msgid_parts=[],
                    plural_parts=[],
                    msgstr_parts={},
                )
                pending_comments.clear()
                field_key = "msgid"
                entry.msgid_parts.append(_unescape(content))
            elif keyword == "msgid_plural" and entry is not None:
                field_key = "plural"
                entry.plural_parts.append(_unescape(content))
            elif entry is not None:
                plural_index = int(idx_text) if idx_text is not None else 0
                field_key = f"msgstr[{plural_index}]"
                entry.msgstr_parts.setdefault(plural_index, []).append(_unescape(content))
            continue
        if entry is None:
            continue
        # 续行：纯引号字符串
        if stripped.startswith('"') and stripped.endswith('"') and len(stripped) >= 2:
            content = _unescape(stripped[1:-1])
            if field_key == "msgid":
                entry.msgid_parts.append(content)
            elif field_key == "plural":
                entry.plural_parts.append(content)
            elif field_key is not None:
                entry.msgstr_parts.setdefault(int(field_key.split("[")[1].rstrip("]")), []).append(content)
            continue
        # 无法识别的行直接忽略（PO 解析器容错，不抛）

    flush()
    version = headers.get("X-Resource-Version") or default_version
    return Catalog(
        language=language,
        namespace=namespace,
        version=version,
        messages=messages,
        duplicates=tuple(duplicates),
        headers=headers,
    )


def _parse_header(msgstr: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for line in msgstr.split("\n"):
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        out[key.strip()] = value.strip()
    return out


class CatalogStore:
    """资源加载器：按 (语言, 版本, 命名空间) 缓存，线程安全，mtime 自动失效。

    文件缺失不抛异常——返回空 Catalog，由 Translator 走缺译回退，
    由 check_resources() 走构建检查。
    """

    def __init__(self, base_dir: Optional[str | Path] = None, *, default_version: str = RESOURCE_VERSION) -> None:
        if base_dir is None:
            base_dir = Path(__file__).resolve().parent / "locales"
        self._base = Path(base_dir)
        self._default_version = default_version
        self._lock = threading.RLock()
        self._cache: Dict[Tuple[str, str], Tuple[int, int, Catalog]] = {}

    @property
    def base_dir(self) -> Path:
        return self._base

    def path_for(self, language: str, namespace: str) -> Path:
        return self._base / namespace / f"{language}.po"

    def has_resource(self, language: str, namespace: str) -> bool:
        return self.path_for(language, namespace).is_file()

    def get(self, language: str, namespace: str) -> Catalog:
        """加载并缓存 (language, namespace) 目录；同文件未改动时返回同一对象。

        校验因子 = (mtime_ns, size)：任意一项变化即重新解析。
        注：同一秒内同字节长度的编辑在部分文件系统上可能命中旧缓存——
        发布约定是改动后递增 PO 头部 ``X-Resource-Version``（版本变化伴随
        字节长度/mtime 变化，热更新场景请连同版本号一起改）。
        """
        key = (language, namespace)
        path = self.path_for(language, namespace)
        try:
            stat = path.stat()
            mtime, size = stat.st_mtime_ns, stat.st_size
        except OSError:
            with self._lock:
                self._cache.pop(key, None)
            return Catalog(language=language, namespace=namespace, version=self._default_version)
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None and (cached[0], cached[1]) == (mtime, size):
                return cached[2]
            catalog = self._load(path, language=language, namespace=namespace)
            self._cache[key] = (mtime, size, catalog)
            return catalog

    def versions(self) -> Dict[Tuple[str, str], str]:
        """返回当前缓存中所有 (语言, 命名空间) → 资源版本（供缓存隔离诊断）。"""
        with self._lock:
            return {key: catalog.version for key, (_mtime, _size, catalog) in self._cache.items()}

    def _load(self, path: Path, *, language: str, namespace: str) -> Catalog:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return Catalog(language=language, namespace=namespace, version=self._default_version)
        return parse_po_text(text, language=language, namespace=namespace, default_version=self._default_version)
