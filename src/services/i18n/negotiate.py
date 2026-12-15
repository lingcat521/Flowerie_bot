"""语言协商：Accept-Language 解析（q 值 / 排除项）、标签规范化、变体映射与回退链。

回退顺序（计划书 §5.3-2）：
1. 手动选择（preferred）——最高优先，能映射到受支持标签即采用；
2. Accept-Language 按 q 值降序（同 q 保持出现顺序）逐个匹配受支持标签；
3. 部署系统语言（system_lang 或 LANG/LC_ALL/LC_MESSAGES 环境变量）；
4. 最终 zh-CN。

硬约束：本模块**不设置任何进程级全局语言**——只做纯函数计算，
「当前语言」由请求级 I18nContext（context.py）承载。
"""

from __future__ import annotations

import os
import re
from typing import Dict, Iterable, List, Mapping, Optional, Tuple

__all__ = [
    "SUPPORTED_LOCALES",
    "DEFAULT_LOCALE",
    "DEFAULT_VARIANT_MAP",
    "normalize_tag",
    "parse_accept_language",
    "match_language",
    "system_language",
    "negotiate",
]

#: 计划书 §5.2 的 20 语言支持表（P0..P3）。
SUPPORTED_LOCALES: Tuple[str, ...] = (
    "zh-CN",
    "en-US",
    "ja-JP",
    "zh-TW",  # P0
    "es-ES",
    "ru-RU",
    "ko-KR",
    "pt-BR",
    "fr-FR",
    "de-DE",  # P1
    "ar",
    "id-ID",
    "vi-VN",
    "th-TH",
    "tr-TR",
    "hi-IN",  # P2
    "it-IT",
    "pl-PL",
    "uk-UA",
    "nl-NL",  # P3
)

#: 最终回退语言（宿主默认资源）。
DEFAULT_LOCALE = "zh-CN"

#: 变体映射（可配）：未被受支持表精确命中的标签 → 受支持标签。
#: 涵盖计划书要求的三条映射：en-GB→en-US、zh-Hant-HK→zh-TW、zh-Hans→zh-CN。
DEFAULT_VARIANT_MAP: Dict[str, str] = {
    # 英语变体 → en-US
    "en-GB": "en-US",
    "en-AU": "en-US",
    "en-CA": "en-US",
    "en-NZ": "en-US",
    "en-IE": "en-US",
    "en-ZA": "en-US",
    "en-IN": "en-US",
    "en": "en-US",
    # 繁体 → zh-TW
    "zh-TW": "zh-TW",
    "zh-HK": "zh-TW",
    "zh-MO": "zh-TW",
    "zh-Hant": "zh-TW",
    "zh-Hant-HK": "zh-TW",
    "zh-Hant-MO": "zh-TW",
    "zh-Hant-TW": "zh-TW",
    # 简体 → zh-CN
    "zh-CN": "zh-CN",
    "zh-Hans": "zh-CN",
    "zh-Hans-CN": "zh-CN",
    "zh-Hans-SG": "zh-CN",
    "zh-SG": "zh-CN",
    "zh": "zh-CN",
    # 语言基名 → 各自的默认区域变体
    "ja": "ja-JP",
    "ko": "ko-KR",
    "es": "es-ES",
    "ru": "ru-RU",
    "pt": "pt-BR",
    "fr": "fr-FR",
    "de": "de-DE",
    "id": "id-ID",
    "vi": "vi-VN",
    "th": "th-TH",
    "tr": "tr-TR",
    "hi": "hi-IN",
    "it": "it-IT",
    "pl": "pl-PL",
    "uk": "uk-UA",
    "nl": "nl-NL",
}

# 语言标签拆分用扁平正则（不使用「量词套量词」的可歧义形状，见 tests/test_code_scanning_redos）。
_TAG_LANG = re.compile(r"[a-z]{2,3}")
_TAG_SCRIPT = re.compile(r"[a-z]{4}")
_TAG_REGION = re.compile(r"[a-z]{2}|[0-9]{3}")
# q 值摊平交替分支：1/.0{1,3} 与 0/.\d{1,3} 各自独立，无嵌套量词。
_Q_VALUE = re.compile(r"^q=(1\.0{1,3}|1|0\.\d{1,3}|0)$", re.IGNORECASE)


def normalize_tag(raw: str) -> Optional[str]:
    """规范化语言标签：去空白、转连字符、去系统编码后缀（.UTF-8 等）、统一大小写。

    输入示例：``"zh_CN.UTF-8"`` → ``"zh-CN"``；``"zh-hans"`` → ``"zh-Hans"``；
    ``"EN-us"`` → ``"en-US"``。无法解析的标签返回 None（不猜）。
    """
    if raw is None:
        return None
    tag = str(raw).strip()
    if not tag or tag == "*":
        return None
    # 系统编码后缀：zh_CN.UTF-8 / en_US.utf8 / pt_BR@euro
    tag = re.split(r"[.@]", tag, maxsplit=1)[0]
    tag = tag.replace("_", "-").lower()
    parts = tag.split("-")
    if not _TAG_LANG.fullmatch(parts[0]):
        return None
    lang = parts[0]
    script = region = None
    rest = parts[1:]
    if len(rest) == 2:
        if _TAG_SCRIPT.fullmatch(rest[0]) and _TAG_REGION.fullmatch(rest[1]):
            script, region = rest[0], rest[1]
        else:
            return None
    elif len(rest) == 1:
        if _TAG_SCRIPT.fullmatch(rest[0]):
            script = rest[0]
        elif _TAG_REGION.fullmatch(rest[0]):
            region = rest[0]
        else:
            return None
    elif rest:
        return None
    out = lang
    if script:
        out += "-" + script.capitalize()
    if region:
        out += "-" + region.upper()
    return out


def _parse_accept_language_parts(
        header: Optional[str]) -> Tuple[List[Tuple[str, float]], List[str]]:
    """解析 Accept-Language，返回 (正 q 候选列表, q=0 排除标签集合)。"""
    if not header:
        return [], []
    items: List[Tuple[str, float, int]] = []
    excluded: List[str] = []
    for pos, chunk in enumerate(str(header).split(",")):
        chunk = chunk.strip()
        if not chunk:
            continue
        if ";" in chunk:
            tag_raw, _, q_raw = chunk.partition(";")
            q_raw = q_raw.strip()
            match = _Q_VALUE.match(q_raw)
            if match is None:
                continue  # q 非法 → 整条丢弃
            q = float(match.group(1))
        else:
            tag_raw, q = chunk, 1.0
        tag = tag_raw.strip()
        if not tag:
            continue
        if q > 0:
            items.append((tag, q, pos))
        elif tag == "*":
            excluded.append("*")
        else:
            norm = normalize_tag(tag)
            if norm is not None:
                excluded.append(norm)
    items.sort(key=lambda item: (-item[1], item[2]))
    return [(tag, q) for tag, q, _ in items], excluded


def parse_accept_language(header: Optional[str]) -> List[Tuple[str, float]]:
    """解析 Accept-Language：返回 (标签, q) 列表，按 q 降序、原序保持稳定。

    - 缺省 q 视为 1.0；``q=0`` 表示明确排除（RFC 4647），不进入结果
      （排除集合由 negotiate 内部读取，用于通配/系统/默认回退时跳过）；
    - ``*`` 通配单独保留（标签为 ``"*"``），由协商函数解释；
    - 畸形条目（无标签、q 非法）整条丢弃，不抛异常。
    """
    entries, _excluded = _parse_accept_language_parts(header)
    return entries


def _is_excluded(
    tag: Optional[str],
    excluded: Iterable[str],
    supported: Iterable[str] = SUPPORTED_LOCALES,
    variant_map: Mapping[str, str] = DEFAULT_VARIANT_MAP,
) -> bool:
    """标签是否被 q=0 排除：支持精确匹配、前缀匹配（en 排除 en-US）与变体映射结果。"""
    excluded_list = tuple(excluded)
    if not excluded_list:
        return False
    if "*" in excluded_list:
        return True
    norm = normalize_tag(tag)
    if norm is None:
        return False
    mapped = match_language(norm, supported, variant_map)
    for candidate in (norm, mapped):
        if not candidate:
            continue
        for ex in excluded_list:
            if candidate == ex or candidate.startswith(ex + "-"):
                return True
    return False


def match_language(
    tag: Optional[str],
    supported: Iterable[str] = SUPPORTED_LOCALES,
    variant_map: Mapping[str, str] = DEFAULT_VARIANT_MAP,
) -> Optional[str]:
    """把单个（已规范化或原始）标签映射到受支持标签；不可映射返回 None。

    匹配顺序：精确命中 → 变体映射表 → 主语言匹配（如 en-AU → en-US）。
    """
    if not tag:
        return None
    norm = normalize_tag(tag)
    if norm is None:
        return None
    candidates = tuple(filter(None, (normalize_tag(s) for s in supported)))
    parts = norm.split("-")
    # 从完整标签逐级回退，先保留文字系统，再按主语言兜底。
    for end in range(len(parts), 0, -1):
        prefix = "-".join(parts[:end])
        if prefix in candidates:
            return prefix
        mapped = normalize_tag(variant_map.get(prefix))
        if mapped in candidates:
            return mapped
        for candidate in candidates:
            if candidate.startswith(prefix + "-"):
                return candidate
    return None


def system_language(
    env: Optional[Mapping[str, str]] = None,
    supported: Iterable[str] = SUPPORTED_LOCALES,
    variant_map: Mapping[str, str] = DEFAULT_VARIANT_MAP,
) -> Optional[str]:
    """读取部署系统语言（LANG / LC_ALL / LC_MESSAGES），映射不到受支持表返回 None。"""
    env_map: Mapping[str, str] = env if env is not None else os.environ
    supported = tuple(supported)
    for key in ("LC_ALL", "LC_MESSAGES", "LANG"):
        value = env_map.get(key)
        if value:
            matched = match_language(value, supported, variant_map)
            if matched:
                return matched
    return None


def negotiate(
    header: Optional[str] = None,
    *,
    preferred: Optional[str] = None,
    system_lang: Optional[str] = None,
    supported: Iterable[str] = SUPPORTED_LOCALES,
    variant_map: Mapping[str, str] = DEFAULT_VARIANT_MAP,
) -> str:
    """请求级语言协商：手动优先 → Accept-Language q 值 → 系统语言 → zh-CN。"""
    supported = tuple(supported)
    # 1. 手动选择
    if preferred:
        matched = match_language(preferred, supported, variant_map)
        if matched:
            return matched
    # 2. Accept-Language
    entries, excluded = _parse_accept_language_parts(header)
    if entries:
        system_matched = None
        for tag, _q in entries:
            if tag == "*":
                # 通配：匹配系统语言（未配置则落到最终默认），但不能选中被 q=0 排除的标签
                system_matched = system_matched or (
                    match_language(system_lang, supported, variant_map)
                    if system_lang
                    else system_language(supported=supported, variant_map=variant_map)
                )
                if system_matched and not _is_excluded(
                        system_matched, excluded, supported, variant_map):
                    return system_matched
                continue
            if _is_excluded(tag, excluded, supported, variant_map):
                continue
            matched = match_language(tag, supported, variant_map)
            if matched and not _is_excluded(matched, excluded, supported, variant_map):
                return matched
    # 3. 系统语言（显式参数优先，再读环境）；被 q=0 排除时跳过
    if system_lang:
        matched = match_language(system_lang, supported, variant_map)
        if matched and not _is_excluded(matched, excluded, supported, variant_map):
            return matched
    matched = system_language(supported=supported, variant_map=variant_map)
    if matched and not _is_excluded(matched, excluded, supported, variant_map):
        return matched
    # 4. 最终回退：默认语言被排除时取第一个未被排除的受支持语言；
    #    若全部被排除则仍返回默认（协商结果必须是一个可用 locale）
    if not _is_excluded(DEFAULT_LOCALE, excluded, supported, variant_map):
        return DEFAULT_LOCALE
    for candidate in supported:
        norm = normalize_tag(candidate)
        if norm and not _is_excluded(norm, excluded, supported, variant_map):
            return norm
    return DEFAULT_LOCALE
