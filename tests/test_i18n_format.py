"""L1 i18n 格式化与复数测试：CLDR 衍生表、DST/跨日、数字分组、复数规则。

覆盖计划书 §5.3-3/4 与 §5.4 要求：夏令时（America/New_York 3 月 DST 切换）、
跨日、负数、数字分组（en/de/hi）、20 语言表覆盖、复数（俄语 + 中英）。
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.services.i18n import (
    LOCALE_FORMATS,
    SUPPORTED_LOCALES,
    CatalogStore,
    MissingKeyRegistry,
    build_context,
    format_date,
    format_datetime,
    format_number,
    format_time,
    nplurals,
    plural_category,
    plural_index,
    resolve_timezone,
)

U = datetime  # UTC 时刻构造简写


def utc(month, day, hour=12, minute=0):
    return U(2026, month, day, hour=hour, minute=minute, tzinfo=timezone.utc)


# ---------- 复数规则表 ----------


class TestPluralRules:
    @pytest.mark.parametrize(
        "locale,n,expect",
        [
            ("zh-CN", 0, 0),
            ("zh-CN", 1, 0),
            ("zh-CN", 5, 0),
            ("zh-CN", 11, 0),
            ("zh-CN", 102, 0),
            ("en-US", 0, 1),
            ("en-US", 1, 0),
            ("en-US", 2, 1),
            ("en-US", 5, 1),
            ("en-US", 11, 1),
            ("en-US", 102, 1),
            ("ru-RU", 1, 0),
            ("ru-RU", 2, 1),
            ("ru-RU", 5, 2),
            ("ru-RU", 11, 2),
            ("ru-RU", 21, 0),
            ("ru-RU", 102, 1),
            ("ja-JP", 1, 0),
            ("ja-JP", 5, 0),
            ("ar", 0, 0),
            ("ar", 1, 1),
            ("ar", 2, 2),
            ("ar", 3, 3),
            ("ar", 11, 4),
            ("ar", 100, 5),
            ("pt-BR", 0, 0),
            ("pt-BR", 1, 0),
            ("pt-BR", 2, 1),
            ("pl-PL", 1, 0),
            ("pl-PL", 2, 1),
            ("pl-PL", 5, 2),
            ("pl-PL", 22, 1),
            ("uk-UA", 1, 0),
            ("uk-UA", 2, 1),
            ("uk-UA", 11, 2),
        ],
    )
    def test_plural_index(self, locale, n, expect):
        assert plural_index(locale, n) == expect

    def test_plural_categories_named(self):
        assert plural_category("ru-RU", 21) == "one"
        assert plural_category("ru-RU", 2) == "few"
        assert plural_category("ru-RU", 11) == "many"
        assert plural_category("en-US", 1) == "one"
        assert plural_category("zh-CN", 5) == "other"
        assert plural_category("ar", 0) == "zero"

    def test_nplurals_table(self):
        assert nplurals("zh-CN") == 1
        assert nplurals("en-US") == 2
        assert nplurals("ru-RU") == 3
        assert nplurals("ar") == 6

    def test_unknown_locale_falls_back_single(self):
        assert plural_index("klingon", 5) == 0

    def test_all_20_locales_have_rules(self):
        for locale in SUPPORTED_LOCALES:
            assert 1 <= nplurals(locale) <= 6


# ---------- tr_n 复数入口 ----------


PO_PLURAL = """\
msgid ""
msgstr ""
"X-Resource-Version: 1\\n"

msgid "{n} item"
msgid_plural "{n} items"
msgstr[0] "{n} элемент"
msgstr[1] "{n} элемента"
msgstr[2] "{n} элементов"

msgid "saved_count"
msgstr "保存了 {n} 条"
"""


class TestTrN:
    @pytest.mark.parametrize(
        "n,expect",
        [(1, "1 элемент"), (2, "2 элемента"), (5, "5 элементов"), (11, "11 элементов"), (102, "102 элемента")],
    )
    def test_russian_plural(self, tmp_path, n, expect):
        (tmp_path / "common" / "ru-RU.po").parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "common" / "ru-RU.po").write_text(PO_PLURAL, encoding="utf-8")
        ctx = build_context(locale="ru-RU", store=CatalogStore(tmp_path))
        assert ctx.tr_n("common.{n} item", n) == expect

    def test_english_plural(self):
        ctx = build_context(locale="en-US")
        assert ctx.tr_n("common.{n} item", 1) == "1 item"
        assert ctx.tr_n("common.{n} item", 0) == "0 items"
        assert ctx.tr_n("common.{n} item", 2) == "2 items"
        assert ctx.tr_n("common.{n} item", 102) == "102 items"

    def test_chinese_single_form(self):
        ctx = build_context(locale="zh-CN")
        assert ctx.tr_n("common.{n} item", 0) == "0 项"
        assert ctx.tr_n("common.{n} item", 1) == "1 项"
        assert ctx.tr_n("common.{n} item", 5) == "5 项"
        assert ctx.tr_n("common.{n} item", 11) == "11 项"
        assert ctx.tr_n("common.{n} item", 102) == "102 项"

    def test_params_merged_with_n(self, tmp_path):
        (tmp_path / "common" / "zh-CN.po").parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "common" / "zh-CN.po").write_text(PO_PLURAL, encoding="utf-8")
        ctx = build_context(locale="zh-CN", store=CatalogStore(tmp_path))
        assert ctx.tr_n("common.saved_count", 7) == "保存了 7 条"

    def test_no_plural_entry_degrades_and_records(self, tmp_path):
        (tmp_path / "common" / "zh-CN.po").parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "common" / "zh-CN.po").write_text(PO_PLURAL, encoding="utf-8")
        registry = MissingKeyRegistry()
        ctx = build_context(locale="zh-CN", store=CatalogStore(tmp_path), registry=registry)
        # saved_count 无复数形态：按单数渲染并记录 no-plural
        assert ctx.tr_n("common.saved_count", 3) == "保存了 3 条"
        assert any(r.reason == "no-plural" for r in registry.snapshot())

    def test_plural_missing_in_locale_falls_back_default(self, tmp_path):
        ns = tmp_path / "common"
        ns.mkdir(parents=True)
        # ru-RU 有资源但缺复数键；默认 zh-CN 只有单数形态
        (ns / "ru-RU.po").write_text(
            'msgid ""\nmsgstr ""\n"X-Resource-Version: 1\\n"\n\nmsgid "save"\nmsgstr "Сохранить"\n',
            encoding="utf-8",
        )
        (ns / "zh-CN.po").write_text(
            'msgid ""\nmsgstr ""\n"X-Resource-Version: 1\\n"\n\n'
            'msgid "{n} item"\nmsgid_plural "{n} items"\nmsgstr[0] "{n} 项"\n',
            encoding="utf-8",
        )
        registry = MissingKeyRegistry()
        ctx = build_context(locale="ru-RU", store=CatalogStore(tmp_path), registry=registry)
        # 同语言资源缺键 → 回退默认 zh-CN 复数渲染（按默认语言的复数规则）
        assert ctx.tr_n("common.{n} item", 2) == "2 项"
        assert any(r.key == "common.{n} item" and r.reason == "missing" for r in registry.snapshot())
        # 存在的键仍命中 ru-RU 自身资源
        assert ctx.tr("common.save") == "Сохранить"


# ---------- 数字格式化 ----------


class TestFormatNumber:
    @pytest.mark.parametrize(
        "locale,expect",
        [
            ("en-US", "123,456.789"),
            ("zh-CN", "123,456.789"),
            ("de-DE", "123.456,789"),
            # CLDR 俄/法/波/乌分组符为不换行空格（NBSP, U+00A0）
            ("ru-RU", "123\xa0456,789"),
            ("hi-IN", "1,23,456.789"),
        ],
    )
    def test_grouping_by_locale(self, locale, expect):
        assert format_number(123456.789, locale) == expect

    def test_negative_numbers(self):
        assert format_number(-1234.5, "en-US") == "-1,234.5"
        assert format_number(-1234.5, "de-DE") == "-1.234,5"
        assert format_number(-123456.789, "hi-IN") == "-1,23,456.789"

    def test_integers_no_decimal_separator(self):
        assert format_number(1234567, "en-US") == "1,234,567"
        assert format_number(1234567, "de-DE") == "1.234.567"
        assert format_number(0, "en-US") == "0"
        assert format_number(-42, "en-US") == "-42"

    def test_decimals_control(self):
        assert format_number(3.14159, "en-US", decimals=2) == "3.14"
        assert format_number(3.1, "de-DE", decimals=3) == "3,100"
        assert format_number(3.1, "en-US", decimals=0) == "3"

    def test_context_format_number(self):
        ctx = build_context(locale="de-DE")
        assert ctx.format_number(123456.789) == "123.456,789"

    def test_all_20_locales_have_number_format(self):
        for locale in SUPPORTED_LOCALES:
            fmt = LOCALE_FORMATS[locale]
            assert fmt.decimal and fmt.group
            assert len(fmt.group_sizes) == 2
            assert format_number(-1234567.89, locale)


# ---------- 日期 / 时间 / 时区 ----------


class TestFormatDateTime:
    def test_dst_transition_new_york(self):
        """2026-03-08（3 月第二个周日）起 DST：同一 UTC 时刻的本地时间差 1 小时。"""
        before = format_datetime(utc(3, 7), "en-US", "America/New_York")
        after = format_datetime(utc(3, 14), "en-US", "America/New_York")
        assert before == "March 7, 2026 7:00 AM"  # EST UTC-5
        assert after == "March 14, 2026 8:00 AM"  # EDT UTC-4

    def test_dst_same_wall_clock_different_offset(self):
        # 同一本地挂钟时间在 DST 前后对应不同 UTC 偏移
        est = utc(3, 6, 17, 0)  # DST 前
        edt = utc(3, 20, 17, 0)  # DST 后
        assert format_time(est, "en-US", "America/New_York") == "12:00 PM"
        assert format_time(edt, "en-US", "America/New_York") == "1:00 PM"

    def test_cross_day_in_shanghai(self):
        assert format_date(utc(6, 6, 23, 30), "zh-CN", "Asia/Shanghai") == "2026年6月7日"
        assert format_datetime(utc(6, 6, 23, 30), "zh-CN", "Asia/Shanghai") == "2026年6月7日 07:30"

    def test_date_order_by_locale(self):
        assert format_date(utc(3, 8), "en-US", "UTC") == "March 8, 2026"  # MDY
        assert format_date(utc(3, 8), "zh-CN", "UTC") == "2026年3月8日"  # YMD
        assert format_date(utc(3, 8), "ja-JP", "UTC") == "2026年3月8日"
        assert format_date(utc(3, 8), "de-DE", "UTC") == "8. März 2026"  # DMY
        assert format_date(utc(3, 8), "ru-RU", "UTC") == "8 марта 2026"

    def test_weekday_names(self):
        # 2026-03-08 是周日
        assert format_date(utc(3, 8), "en-US", "UTC", weekday=True) == "Sunday March 8, 2026"
        assert "星期日" in format_date(utc(3, 8), "zh-CN", "UTC", weekday=True)
        assert "日曜日" in format_date(utc(3, 8), "ja-JP", "UTC", weekday=True)

    def test_hour_cycle(self):
        # 12 时制（en-US / th-TH / ar） vs 24 时制
        assert format_time(utc(3, 8, 13, 45), "en-US", "UTC") == "1:45 PM"
        assert format_time(utc(3, 8, 13, 45), "zh-CN", "UTC") == "13:45"
        assert format_time(utc(3, 8, 13, 45), "ja-JP", "UTC") == "13:45"
        assert "PM" in format_time(utc(3, 8, 23, 45), "en-US", "UTC")
        assert format_time(utc(3, 8, 23, 45), "th-TH", "UTC").endswith("น.")

    def test_naive_datetime_treated_as_utc(self):
        naive = datetime(2026, 3, 8, 12, 0)
        assert format_datetime(naive, "zh-CN", "Asia/Shanghai") == "2026年3月8日 20:00"

    def test_invalid_timezone_falls_back(self):
        assert format_time(utc(3, 8, 12, 0), "zh-CN", "Mars/Phobos") == "12:00"  # → UTC
        assert format_time(utc(3, 8, 12, 0), "zh-CN", "Mars/Phobos", fallback_tz="Asia/Shanghai") == "20:00"

    def test_resolve_timezone_chain(self):
        assert resolve_timezone(None, "Asia/Shanghai").key == "Asia/Shanghai"
        assert resolve_timezone("Nope/Zone", "UTC").key == "UTC"
        assert resolve_timezone("Nope/Zone", "Also/Nope").key == "UTC"
        assert resolve_timezone("America/New_York").key == "America/New_York"

    def test_context_uses_context_timezone(self):
        ctx = build_context(locale="zh-CN", timezone="America/New_York")
        assert ctx.format_datetime(utc(3, 14)) == "2026年3月14日 08:00"
        ctx_sh = build_context(locale="zh-CN", timezone="Asia/Shanghai")
        assert ctx_sh.format_datetime(utc(3, 14)) == "2026年3月14日 20:00"

    def test_all_20_locales_have_format_table(self):
        for locale in SUPPORTED_LOCALES:
            fmt = LOCALE_FORMATS[locale]
            assert len(fmt.months) == 12
            assert len(fmt.weekdays) == 7
            assert fmt.date_order in ("YMD", "DMY", "MDY")
            assert fmt.hour_cycle in (12, 24)
            # 表里每个语言都能完整渲染，不缺数据
            assert format_date(utc(3, 8), locale, "UTC")
            assert format_time(utc(3, 8, 12, 0), locale, "UTC")

    def test_cldr_table_months_sample(self):
        assert LOCALE_FORMATS["en-US"].months[0] == "January"
        assert LOCALE_FORMATS["fr-FR"].months[3] == "avril"
        assert LOCALE_FORMATS["ru-RU"].months[2] == "марта"
        assert LOCALE_FORMATS["ko-KR"].months[0] == "1월"
