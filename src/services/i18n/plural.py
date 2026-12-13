"""复数规则：内嵌 20 语言 CLDR 衍生复数表（nplurals + 分类公式）。

数据口径：参照 Unicode CLDR plural rules（cardinal）手工内嵌为纯函数表，
ruff/py314 下无任何第三方依赖。CLDR 的分类名（zero/one/two/few/many/other）
映射为 PO 的 msgstr 下标：规则表给出 (nplurals, index(n))。

近似声明 [INFERENCE]：
- 日/韩/中/泰/越/印尼 CLDR 只有 other 分类，nplurals=1，与 gettext 一致。
- pt-BR / fr-FR / hi-IN 的 one 分类含 0（「0 项」单数），取 CLDR 现行口径。
- tr-TR 取 CLDR（one: n%10==1 且 n%100!=11）；旧 gettext 记 nplurals=1，
  本表按 CLDR 走，nplurals=2。
- 其余语言与 gettext/CLDR 一致，未做近似。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Dict

__all__ = ["PluralRule", "plural_index", "plural_category", "nplurals", "supported_locales"]


@dataclass(frozen=True)
class PluralRule:
    """单个语言的复数规则：nplurals 与 n→msgstr 下标的纯函数。"""

    nplurals: int
    index: Callable[[int], int]
    categories: tuple[str, ...]

    def category_of(self, n: int) -> str:
        return self.categories[self.index(n)]


def _one_other() -> PluralRule:
    return PluralRule(2, lambda n: 0 if n == 1 else 1, ("one", "other"))


def _single() -> PluralRule:
    return PluralRule(1, lambda n: 0, ("other",))


def _zero_one_other() -> PluralRule:
    return PluralRule(2, lambda n: 0 if n in (0, 1) else 1, ("one", "other"))


def _slavic() -> PluralRule:
    def index(n: int) -> int:
        mod10, mod100 = n % 10, n % 100
        if mod10 == 1 and mod100 != 11:
            return 0
        if 2 <= mod10 <= 4 and not (12 <= mod100 <= 14):
            return 1
        return 2

    return PluralRule(3, index, ("one", "few", "many"))


def _polish() -> PluralRule:
    def index(n: int) -> int:
        if n == 1:
            return 0
        mod10, mod100 = n % 10, n % 100
        if 2 <= mod10 <= 4 and not (12 <= mod100 <= 14):
            return 1
        return 2

    return PluralRule(3, index, ("one", "few", "many"))


def _arabic() -> PluralRule:
    def index(n: int) -> int:
        if n == 0:
            return 0
        if n == 1:
            return 1
        if n == 2:
            return 2
        if 3 <= n % 100 <= 10:
            return 3
        if 11 <= n % 100 <= 99:
            return 4
        return 5

    return PluralRule(6, index, ("zero", "one", "two", "few", "many", "other"))


def _turkish() -> PluralRule:
    return PluralRule(2, lambda n: 0 if (n % 10 == 1 and n % 100 != 11) else 1, ("one", "other"))


# 20 语言（计划书 §5.2）复数规则表。[CODE] CLDR 衍生，无外部依赖。
_RULES: Dict[str, PluralRule] = {
    # P0
    "zh-CN": _single(),
    "en-US": _one_other(),
    "ja-JP": _single(),
    "zh-TW": _single(),
    # P1
    "es-ES": _one_other(),
    "ru-RU": _slavic(),
    "ko-KR": _single(),
    "pt-BR": _zero_one_other(),
    "fr-FR": _zero_one_other(),
    "de-DE": _one_other(),
    # P2
    "ar": _arabic(),
    "id-ID": _single(),
    "vi-VN": _single(),
    "th-TH": _single(),
    "tr-TR": _turkish(),
    "hi-IN": _zero_one_other(),
    # P3
    "it-IT": _one_other(),
    "pl-PL": _polish(),
    "uk-UA": _slavic(),
    "nl-NL": _one_other(),
}

_DEFAULT = _single()


def supported_locales() -> tuple[str, ...]:
    """返回内嵌复数规则覆盖的语言标签（与 SUPPORTED_LOCALES 一致）。"""
    return tuple(_RULES)


def _rule(locale: str) -> PluralRule:
    return _RULES.get(locale) or _DEFAULT


def plural_index(locale: str, n: int) -> int:
    """返回某语言某数量对应的 msgstr 下标（越界由调用方兜底）。"""
    rule = _rule(locale)
    idx = rule.index(n)
    return idx if 0 <= idx < rule.nplurals else rule.nplurals - 1


def plural_category(locale: str, n: int) -> str:
    """返回 CLDR 分类名（one/few/many/other…），供日志与调试使用。"""
    return _rule(locale).category_of(n)


def nplurals(locale: str) -> int:
    """返回某语言的复数形态数（PO msgstr[N] 的 N 上界）。"""
    return _rule(locale).nplurals
