"""Twelve-locale coverage tests (v4.1 i18n P1/P2 batch).

The requirement is "the other eight languages at least cover navigation and
error prompts". This pins exactly that: nav + common resolve for all twelve,
values are non-empty and distinct from the missing-translation notice, and a
key added to zh-CN must not silently disappear from the other eleven.
"""

from __future__ import annotations

import re

import pytest

from src.services.i18n import build_context
from src.services.i18n.negotiate import DEFAULT_LOCALE, SUPPORTED_LOCALES

TWELVE = ("zh-CN", "zh-TW", "en-US", "ja-JP",
          "es-ES", "ru-RU", "ko-KR", "pt-BR", "fr-FR", "de-DE", "ar", "th-TH")

MISSING_HINTS = ("文案暂缺", "traducción pendiente", "перевод отсутствует",
                 "번역 준비 중", "tradução pendente", "traduction à venir",
                 "Übersetzung ausstehend", "الترجمة قيد الإعداد", "รอการแปล")


def _po_keys(locale: str, namespace: str) -> set:
    path = "src/services/i18n/locales/%s/%s.po" % (namespace, locale)
    text = open(path, encoding="utf-8").read()
    return {m for m in re.findall(r'msgid "([^"]+)"', text) if m}


def test_all_twelve_are_supported_locales():
    for locale in TWELVE:
        assert locale in SUPPORTED_LOCALES, locale


@pytest.mark.parametrize("locale", TWELVE)
def test_nav_and_common_resolve(locale):
    catalog = build_context(locale=locale)
    for key in ("nav.account_page.inbox", "nav.platform.overview", "common.save",
                "common.cancel", "common.retry"):
        value = catalog.tr(key)
        assert value
        assert not any(hint in value for hint in MISSING_HINTS), (locale, key, value)


@pytest.mark.parametrize("namespace", ("nav", "common"))
def test_every_key_present_in_all_twelve(namespace):
    base = _po_keys("zh-CN", namespace)
    assert base
    for locale in TWELVE:
        missing = base - _po_keys(locale, namespace)
        assert not missing, "%s 缺少 %s 的键: %s" % (locale, namespace, sorted(missing))


@pytest.mark.parametrize("locale", TWELVE)
def test_no_empty_translation(locale):
    for namespace in ("nav", "common"):
        path = "src/services/i18n/locales/%s/%s.po" % (namespace, locale)
        text = open(path, encoding="utf-8").read()
        for msgid, msgstr in re.findall(r'msgid "([^"]+)"\nmsgstr "([^"]*)"', text):
            assert msgstr.strip(), "%s %s 的 %s 翻译为空" % (locale, namespace, msgid)


def test_arabic_and_thai_are_not_latin_copies():
    ar = build_context(locale="ar").tr("nav.account_page.inbox")
    th = build_context(locale="th-TH").tr("nav.account_page.inbox")
    en = build_context(locale="en-US").tr("nav.account_page.inbox")
    assert ar != en and th != en
    assert re.search(r"[\u0600-\u06ff]", ar), ar
    assert re.search(r"[\u0e00-\u0e7f]", th), th


def test_default_locale_still_chinese():
    assert DEFAULT_LOCALE == "zh-CN"
