"""格式化：内嵌 20 语言 CLDR 衍生数据表 + 日期/时间/数字格式化。

数据口径（哪些来自 CLDR、哪些是近似）：
- 月名 / 星期名：CLDR ``months/days`` 完整名；日期渲染语境取 CLDR format
  形态——俄/乌/波等屈折语言取属格（``8 марта 2026``），其余取通格；
  （属格选择为 CLDR 衍生，非独立猜测）
- 日期字段顺序（YMD / DMY / MDY）：CLDR ``dateFormats`` 的 typical 模式归纳；
  具体分隔符与年/日后缀（「年」「日」「일」）为 CLDR 模式的等价手写，属近似；
- 12/24 时制：CLDR ``timeFormats`` 默认形态（en-US / th-TH / ar 取 12 时制，
  其余取 24 时制）；AM/PM 标记取 CLDR ``dayPeriods``；
- 小数点 / 分组符 / 分组大小：CLDR ``decimalFormats``（hi-IN 取印度分组
  3-2-2…，其余 3-3）；阿拉伯语保留 ASCII 数字与西洋标点（近似，未做
  Arabic-Indic 数字转换）；
- 负号：一律 ASCII ``-``（CLDR 部分语言用 U+2212，属近似省略）。

时区：IANA 经 stdlib ``zoneinfo``；无效时区 → 部署回退时区 → UTC。
语言标签不推导时区（§5.3-3）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = [
    "LOCALE_FORMATS",
    "resolve_timezone",
    "format_number",
    "format_date",
    "format_time",
    "format_datetime",
    "utc_now",
    "ensure_utc",
]

_MONTHS: Dict[str, Tuple[str, ...]] = {
    "zh-CN": ("1月", "2月", "3月", "4月", "5月", "6月", "7月", "8月", "9月", "10月", "11月", "12月"),
    "zh-TW": ("1月", "2月", "3月", "4月", "5月", "6月", "7月", "8月", "9月", "10月", "11月", "12月"),
    "ja-JP": ("1月", "2月", "3月", "4月", "5月", "6月", "7月", "8月", "9月", "10月", "11月", "12月"),
    "ko-KR": ("1월", "2월", "3월", "4월", "5월", "6월", "7월", "8월", "9월", "10월", "11월", "12월"),
    "en-US": (
        "January",
        "February",
        "March",
        "April",
        "May",
        "June",
        "July",
        "August",
        "September",
        "October",
        "November",
        "December",
    ),
    "es-ES": (
        "enero",
        "febrero",
        "marzo",
        "abril",
        "mayo",
        "junio",
        "julio",
        "agosto",
        "septiembre",
        "octubre",
        "noviembre",
        "diciembre",
    ),
    "ru-RU": (
        "января",
        "февраля",
        "марта",
        "апреля",
        "мая",
        "июня",
        "июля",
        "августа",
        "сентября",
        "октября",
        "ноября",
        "декабря",
    ),
    "pt-BR": (
        "janeiro",
        "fevereiro",
        "março",
        "abril",
        "maio",
        "junho",
        "julho",
        "agosto",
        "setembro",
        "outubro",
        "novembro",
        "dezembro",
    ),
    "fr-FR": (
        "janvier",
        "février",
        "mars",
        "avril",
        "mai",
        "juin",
        "juillet",
        "août",
        "septembre",
        "octobre",
        "novembre",
        "décembre",
    ),
    "de-DE": (
        "Januar",
        "Februar",
        "März",
        "April",
        "Mai",
        "Juni",
        "Juli",
        "August",
        "September",
        "Oktober",
        "November",
        "Dezember",
    ),
    "ar": (
        "يناير",
        "فبراير",
        "مارس",
        "أبريل",
        "مايو",
        "يونيو",
        "يوليو",
        "أغسطس",
        "سبتمبر",
        "أكتوبر",
        "نوفمبر",
        "ديسمبر",
    ),
    "id-ID": (
        "Januari",
        "Februari",
        "Maret",
        "April",
        "Mei",
        "Juni",
        "Juli",
        "Agustus",
        "September",
        "Oktober",
        "November",
        "Desember",
    ),
    "vi-VN": (
        "tháng 1",
        "tháng 2",
        "tháng 3",
        "tháng 4",
        "tháng 5",
        "tháng 6",
        "tháng 7",
        "tháng 8",
        "tháng 9",
        "tháng 10",
        "tháng 11",
        "tháng 12",
    ),
    "th-TH": (
        "มกราคม",
        "กุมภาพันธ์",
        "มีนาคม",
        "เมษายน",
        "พฤษภาคม",
        "มิถุนายน",
        "กรกฎาคม",
        "สิงหาคม",
        "กันยายน",
        "ตุลาคม",
        "พฤศจิกายน",
        "ธันวาคม",
    ),
    "tr-TR": (
        "Ocak",
        "Şubat",
        "Mart",
        "Nisan",
        "Mayıs",
        "Haziran",
        "Temmuz",
        "Ağustos",
        "Eylül",
        "Ekim",
        "Kasım",
        "Aralık",
    ),
    "hi-IN": ("जनवरी", "फ़रवरी", "मार्च", "अप्रैल", "मई", "जून", "जुलाई", "अगस्त", "सितंबर", "अक्टूबर", "नवंबर", "दिसंबर"),
    "it-IT": (
        "gennaio",
        "febbraio",
        "marzo",
        "aprile",
        "maggio",
        "giugno",
        "luglio",
        "agosto",
        "settembre",
        "ottobre",
        "novembre",
        "dicembre",
    ),
    "pl-PL": (
        "stycznia",
        "lutego",
        "marca",
        "kwietnia",
        "maja",
        "czerwca",
        "lipca",
        "sierpnia",
        "września",
        "października",
        "listopada",
        "grudnia",
    ),
    "uk-UA": (
        "січня",
        "лютого",
        "березня",
        "квітня",
        "травня",
        "червня",
        "липня",
        "серпня",
        "вересня",
        "жовтня",
        "листопада",
        "грудня",
    ),
    "nl-NL": (
        "januari",
        "februari",
        "maart",
        "april",
        "mei",
        "juni",
        "juli",
        "augustus",
        "september",
        "oktober",
        "november",
        "december",
    ),
}

# 星期：周一为首。
_WEEKDAYS: Dict[str, Tuple[str, ...]] = {
    "zh-CN": ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"),
    "zh-TW": ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"),
    "ja-JP": ("月曜日", "火曜日", "水曜日", "木曜日", "金曜日", "土曜日", "日曜日"),
    "ko-KR": ("월요일", "화요일", "수요일", "목요일", "금요일", "토요일", "일요일"),
    "en-US": ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"),
    "es-ES": ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"),
    "ru-RU": ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"),
    "pt-BR": ("segunda-feira", "terça-feira", "quarta-feira", "quinta-feira", "sexta-feira", "sábado", "domingo"),
    "fr-FR": ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"),
    "de-DE": ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"),
    "ar": ("الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"),
    "id-ID": ("Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu"),
    "vi-VN": ("Thứ Hai", "Thứ Ba", "Thứ Tư", "Thứ Năm", "Thứ Sáu", "Thứ Bảy", "Chủ Nhật"),
    "th-TH": ("วันจันทร์", "วันอังคาร", "วันพุธ", "วันพฤหัสบดี", "วันศุกร์", "วันเสาร์", "วันอาทิตย์"),
    "tr-TR": ("Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar"),
    "hi-IN": ("सोमवार", "मंगलवार", "बुधवार", "गुरुवार", "शुक्रवार", "शनिवार", "रविवार"),
    "it-IT": ("lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"),
    "pl-PL": ("poniedziałek", "wtorek", "środa", "czwartek", "piątek", "sobota", "niedziela"),
    "uk-UA": ("понеділок", "вівторок", "середа", "четвер", "п'ятниця", "субота", "неділя"),
    "nl-NL": ("maandag", "dinsdag", "woensdag", "donderdag", "vrijdag", "zaterdag", "zondag"),
}

_AM_PM: Dict[str, Tuple[str, str]] = {
    "en-US": ("AM", "PM"),
    "th-TH": ("น.", "น."),
    "ar": ("ص", "م"),
}


@dataclass(frozen=True)
class LocaleFormat:
    """单语言的 CLDR 衍生格式化参数。"""

    months: Tuple[str, ...]
    weekdays: Tuple[str, ...]
    date_order: str = "DMY"  # YMD | DMY | MDY
    year_suffix: str = ""  # CJK「年」
    day_prefix: str = ""
    day_suffix: str = ""  # CJK「日」/ 韩语「일」
    date_sep: str = " "  # DMY/MDY 字段分隔符
    hour_cycle: int = 24
    am_pm: Tuple[str, str] = ("AM", "PM")
    decimal: str = "."
    group: str = ","
    # 分组大小：(首组, 其余组)；印度 3-2，其余 3-3
    group_sizes: Tuple[int, int] = (3, 3)
    minus: str = "-"


def _build() -> Dict[str, LocaleFormat]:
    table: Dict[str, Dict] = {
        "zh-CN": dict(date_order="YMD", year_suffix="年", day_suffix="日", decimal=".", group=","),
        "zh-TW": dict(date_order="YMD", year_suffix="年", day_suffix="日", decimal=".", group=","),
        "ja-JP": dict(date_order="YMD", year_suffix="年", day_suffix="日", decimal=".", group=","),
        "ko-KR": dict(date_order="YMD", year_suffix="년", day_suffix="일", decimal=".", group=","),
        "en-US": dict(date_order="MDY", decimal=".", group=",", hour_cycle=12, am_pm=_AM_PM["en-US"]),
        "es-ES": dict(date_order="DMY", decimal=",", group="."),
        "ru-RU": dict(date_order="DMY", decimal=",", group=" "),
        "pt-BR": dict(date_order="DMY", decimal=",", group="."),
        "fr-FR": dict(date_order="DMY", decimal=",", group=" "),
        "de-DE": dict(date_order="DMY", date_sep=".", decimal=",", group="."),
        "ar": dict(date_order="DMY", decimal=".", group=",", hour_cycle=12, am_pm=_AM_PM["ar"]),
        "id-ID": dict(date_order="DMY", decimal=",", group="."),
        "vi-VN": dict(date_order="DMY", decimal=",", group="."),
        "th-TH": dict(date_order="DMY", decimal=".", group=",", hour_cycle=12, am_pm=_AM_PM["th-TH"]),
        "tr-TR": dict(date_order="DMY", decimal=",", group="."),
        "hi-IN": dict(date_order="DMY", decimal=".", group=",", group_sizes=(3, 2)),
        "it-IT": dict(date_order="DMY", decimal=",", group="."),
        "pl-PL": dict(date_order="DMY", decimal=",", group=" "),
        "uk-UA": dict(date_order="DMY", decimal=",", group=" "),
        "nl-NL": dict(date_order="DMY", decimal=",", group="."),
    }
    out: Dict[str, LocaleFormat] = {}
    for lang, kw in table.items():
        out[lang] = LocaleFormat(months=_MONTHS[lang], weekdays=_WEEKDAYS[lang], **kw)
    return out


#: 20 语言 CLDR 衍生格式表。
LOCALE_FORMATS: Dict[str, LocaleFormat] = _build()

_FALLBACK = LocaleFormat(
    months=_MONTHS["en-US"], weekdays=_WEEKDAYS["en-US"], date_order="MDY", hour_cycle=12, am_pm=_AM_PM["en-US"]
)

_UTC = timezone.utc


def utc_now() -> datetime:
    return datetime.now(tz=_UTC)


def ensure_utc(dt: datetime) -> datetime:
    """naive 视为存储 UTC 时刻（§5.3-3）；aware 统一转 UTC。"""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=_UTC)
    return dt.astimezone(_UTC)


def resolve_timezone(name: Optional[str], fallback: Optional[str] = None) -> ZoneInfo:
    """IANA 时区解析：无效 → 部署回退时区 → UTC。"""
    for candidate in (name, fallback):
        if not candidate:
            continue
        try:
            return ZoneInfo(candidate)
        except ZoneInfoNotFoundError, ValueError, OSError:
            continue
    return ZoneInfo("UTC")


def _fmt(lang: Optional[str]) -> LocaleFormat:
    return LOCALE_FORMATS.get(lang or "") or _FALLBACK


def format_number(
    value: int | float,
    locale: Optional[str] = None,
    *,
    decimals: Optional[int] = None,
) -> str:
    """按语言格式化数字：分组、小数点、负号。跨语言分组差异（en/de/hi）由此体现。"""
    fmt = _fmt(locale)
    magnitude = abs(value)
    if decimals is not None:
        # 定点格式化统一处理 int/float（int 也补足小数位）；负数四舍五入到 0 不留负号
        decimals = max(0, int(decimals))
        magnitude = round(magnitude, decimals)
        text = f"{magnitude:.{decimals}f}"
    elif isinstance(magnitude, float) and magnitude.is_integer():
        text = str(int(magnitude))
    elif isinstance(magnitude, int):
        text = str(magnitude)
    else:
        text = f"{magnitude:.10f}".rstrip("0").rstrip(".")
    if "." in text:
        int_part, frac_part = text.split(".", 1)
    else:
        int_part, frac_part = text, ""
    nonzero = bool(int_part.lstrip("0")) or bool(frac_part.strip("0"))
    sign = fmt.minus if (value < 0 and nonzero) else ""
    first, rest = fmt.group_sizes
    grouped = _group_digits(int_part, first, rest, fmt.group)
    if frac_part:
        return f"{sign}{grouped}{fmt.decimal}{frac_part}"
    return f"{sign}{grouped}"


def _group_digits(digits: str, first: int, rest: int, sep: str) -> str:
    if len(digits) <= first:
        return digits
    out: list[str] = []
    idx = len(digits)
    size = first
    while idx > 0:
        start = max(0, idx - size)
        out.append(digits[start:idx])
        idx = start
        if size != rest:
            size = rest
    return sep.join(reversed(out))


def _in_zone(dt: datetime, tz_name: Optional[str], fallback_tz: Optional[str]) -> datetime:
    return ensure_utc(dt).astimezone(resolve_timezone(tz_name, fallback_tz))


def format_date(
    dt: datetime,
    locale: Optional[str] = None,
    timezone: Optional[str] = None,
    *,
    fallback_tz: Optional[str] = None,
    weekday: bool = False,
) -> str:
    """日期：按 IANA 时区换算后，按语言的字段顺序与月名渲染。"""
    fmt = _fmt(locale)
    local = _in_zone(dt, timezone, fallback_tz)
    year, month, day = local.year, local.month, local.day
    month_name = fmt.months[month - 1] if 1 <= month <= 12 else str(month)
    if fmt.date_order == "YMD":
        out = f"{year}{fmt.year_suffix}{month_name}{fmt.day_prefix}{day}{fmt.day_suffix}".rstrip()
    elif fmt.date_order == "MDY":
        out = f"{month_name} {day}, {year}"
    elif fmt.date_sep == ".":
        # 德语式点号分隔：8. März 2026
        out = f"{day}. {month_name} {year}"
    else:
        out = f"{day}{fmt.day_suffix}{fmt.date_sep}{month_name}{fmt.date_sep}{year}".rstrip()
    if weekday:
        wd = local.weekday()
        wd_name = fmt.weekdays[wd] if 0 <= wd < 7 else str(wd)
        out = f"{fmt.weekdays[wd]} {out}" if fmt.date_order == "YMD" else f"{wd_name} {out}"
    return out


def format_time(
    dt: datetime,
    locale: Optional[str] = None,
    timezone: Optional[str] = None,
    *,
    fallback_tz: Optional[str] = None,
    seconds: bool = False,
) -> str:
    """时间：按语言时制（12/24）渲染，含 AM/PM 标记。"""
    fmt = _fmt(locale)
    local = _in_zone(dt, timezone, fallback_tz)
    hour, minute = local.hour, local.minute
    if fmt.hour_cycle == 12:
        marker = fmt.am_pm[0 if hour < 12 else 1]
        hour12 = hour % 12 or 12
        out = f"{hour12}:{minute:02d}"
        if seconds:
            out += f":{local.second:02d}"
        return f"{out} {marker}"
    out = f"{hour:02d}:{minute:02d}"
    if seconds:
        out += f":{local.second:02d}"
    return out


def format_datetime(
    dt: datetime,
    locale: Optional[str] = None,
    timezone: Optional[str] = None,
    *,
    fallback_tz: Optional[str] = None,
    seconds: bool = False,
) -> str:
    """日期 + 时间组合：先换算时区，再按语言渲染（跨日由时区换算体现）。"""
    date_text = format_date(dt, locale, timezone, fallback_tz=fallback_tz)
    time_text = format_time(dt, locale, timezone, fallback_tz=fallback_tz, seconds=seconds)
    return f"{date_text} {time_text}"
