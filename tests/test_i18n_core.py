"""L1 i18n 基础设施核心测试：协商、目录解析/缓存、请求上下文、缺译回退、构建检查。

覆盖计划书 §5.3 全部接口约定与 §5.4 要求的测试用例：
简繁体命中、Accept-Language q 值排序、变体映射、未知标签回退、缺键回退与记录、
并发不同语言互不串扰（且进程语言不被设置）、缓存隔离、构建检查四类错误。
"""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from src.services.i18n import (
    SUPPORTED_LOCALES,
    CatalogStore,
    MissingKeyRegistry,
    bind_context,
    build_context,
    check_resources,
    current,
    negotiate,
    normalize_tag,
    parse_accept_language,
    parse_po_text,
    summarize,
    system_language,
    tr,
    tr_n,
)

PO_RU = """\
msgid ""
msgstr ""
"X-Resource-Version: 7\\n"

#. 复数键
msgid "{n} item"
msgid_plural "{n} items"
msgstr[0] "{n} элемент"
msgstr[1] "{n} элемента"
msgstr[2] "{n} элементов"

#. 参数键
msgid "greeting"
msgstr "Привет, {name}"

msgid "only_ru"
msgstr "только русский"
"""


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# ---------- 协商 ----------


class TestNegotiate:
    def test_q_values_order(self):
        assert negotiate("en-GB;q=0.9, ja-JP;q=1.0") == "ja-JP"
        assert negotiate("ja-JP;q=0.9, en-GB;q=1.0") == "en-US"

    def test_q_tie_keeps_header_order(self):
        assert negotiate("zh-CN, en-US") == "zh-CN"
        assert negotiate("en-US, zh-CN") == "en-US"

    def test_q_zero_excluded(self):
        assert negotiate("zh-CN;q=0, en-US") == "en-US"
        assert negotiate("zh-CN;q=0.0, en-US;q=0.8, ja-JP;q=1.0") == "ja-JP"

    def test_missing_q_means_one(self):
        assert negotiate("zh-CN;q=0.8, en-US") == "en-US"

    def test_malformed_entries_dropped(self):
        assert negotiate("en-US;q=abc, ja-JP") == "ja-JP"
        assert negotiate(";; , de-DE") == "de-DE"

    def test_variant_mapping(self):
        assert negotiate("en-GB") == "en-US"
        assert negotiate("zh-Hant-HK") == "zh-TW"
        assert negotiate("zh-Hans") == "zh-CN"
        assert negotiate("zh-HK") == "zh-TW"
        assert negotiate("zh-SG") == "zh-CN"
        assert negotiate("en-AU") == "en-US"

    def test_normalization(self):
        assert normalize_tag("zh_CN.UTF-8") == "zh-CN"
        assert normalize_tag("zh-hans") == "zh-Hans"
        assert normalize_tag("EN-us") == "en-US"
        assert normalize_tag("pt_BR@euro") == "pt-BR"
        assert normalize_tag("klingon") is None
        assert normalize_tag("*") is None
        assert normalize_tag("") is None

    def test_primary_language_fallback(self):
        assert negotiate("fr-CA") == "fr-FR"
        assert negotiate("ru-KZ") == "ru-RU"

    def test_unknown_tag_falls_to_system_then_default(self, monkeypatch):
        for key in ("LC_ALL", "LC_MESSAGES", "LANG"):
            monkeypatch.delenv(key, raising=False)
        assert negotiate("klingon;q=1.0") == "zh-CN"
        monkeypatch.setenv("LANG", "ru_RU.UTF-8")
        assert negotiate("klingon;q=1.0") == "ru-RU"
        # 显式 system_lang 参数优先于环境
        assert negotiate("klingon;q=1.0", system_lang="ja_JP") == "ja-JP"
        # 有可用请求语言时不看系统语言
        assert negotiate("zh-TW;q=0.8, klingon;q=1.0") == "zh-TW"

    def test_no_usable_request_language_uses_system(self, monkeypatch):
        monkeypatch.setenv("LANG", "de_DE.UTF-8")
        assert negotiate(None) == "de-DE"
        assert negotiate("") == "de-DE"

    def test_manual_preference_wins(self):
        assert negotiate("zh-CN", preferred="en-US") == "en-US"
        assert negotiate(None, preferred="zh-Hant") == "zh-TW"
        # 手动值不可映射时不阻塞后续协商
        assert negotiate("ja-JP", preferred="klingon") == "ja-JP"

    def test_custom_variant_map(self):
        custom = {"en-GB": "en-US"}
        assert negotiate("zh-Hans", variant_map=custom) == "zh-CN"
        assert negotiate("en-GB", variant_map=custom) == "en-US"

    def test_custom_supported_set(self):
        assert negotiate("zh-Hans", supported=("zh-CN", "en-US")) == "zh-CN"
        assert negotiate("en-GB", supported=("zh-CN",)) == "zh-CN"

    def test_system_language_reads_env(self, monkeypatch):
        monkeypatch.setenv("LC_ALL", "pt_BR.UTF-8")
        assert system_language() == "pt-BR"
        monkeypatch.setenv("LC_ALL", "klingon")
        assert system_language() is None

    def test_supported_table_is_20_locales(self):
        assert len(SUPPORTED_LOCALES) == 20
        assert {"zh-CN", "en-US", "ja-JP", "zh-TW"} <= set(SUPPORTED_LOCALES)

    def test_accept_language_parser_shape(self):
        assert parse_accept_language("en;q=0.5, de") == [("de", 1.0), ("en", 0.5)]
        assert parse_accept_language(None) == []
        assert parse_accept_language("zh;q=0") == []


# ---------- 目录解析与缓存 ----------


class TestCatalog:
    def test_parse_plural_params_comments(self, tmp_path):
        po = tmp_path / "common" / "ru-RU.po"
        _write(po, PO_RU)
        catalog = CatalogStore(tmp_path).get("ru-RU", "common")
        assert catalog.version == "7"
        items = catalog.get("{n} item")
        assert items.is_plural
        assert items.msgstrs == ("{n} элемент", "{n} элемента", "{n} элементов")
        assert items.params == ("n",)
        assert catalog.get("greeting").params == ("name",)
        assert catalog.get("greeting").comments == ("参数键",)
        assert catalog.get("only_ru").comments == ()

    def test_parse_duplicates_and_empty(self, tmp_path):
        po = tmp_path / "common" / "zh-CN.po"
        _write(
            po,
            'msgid ""\nmsgstr ""\n"X-Resource-Version: 1\\n"\n\n'
            'msgid "dup"\nmsgstr "甲"\n\n'
            'msgid "dup"\nmsgstr "乙"\n\n'
            'msgid "blank"\nmsgstr ""\n\n'
            'msgid "multi"\nmsgstr "行一\\n"\n"行二"\n',
        )
        catalog = CatalogStore(tmp_path).get("zh-CN", "common")
        assert catalog.duplicates == ("dup",)
        # 重复键保留首个
        assert catalog.get("dup").str_for(0) == "甲"
        assert catalog.get("blank").str_for(0) is None
        # 续行拼接 + 转义
        assert catalog.get("multi").str_for(0) == "行一\n行二"

    def test_missing_file_yields_empty_catalog(self, tmp_path):
        catalog = CatalogStore(tmp_path).get("zh-CN", "nope")
        assert catalog.messages == {}
        assert catalog.keys() == ()

    def test_cache_isolation_by_language_namespace_version(self, tmp_path):
        po_cn = tmp_path / "common" / "zh-CN.po"
        po_en = tmp_path / "common" / "en-US.po"
        po_ui = tmp_path / "ui" / "zh-CN.po"
        _write(po_cn, 'msgid ""\nmsgstr ""\n"X-Resource-Version: 1\\n"\n\nmsgid "k"\nmsgstr "中"\n')
        _write(po_en, 'msgid ""\nmsgstr ""\n"X-Resource-Version: 1\\n"\n\nmsgid "k"\nmsgstr "EN"\n')
        _write(po_ui, 'msgid ""\nmsgstr ""\n"X-Resource-Version: 1\\n"\n\nmsgid "k"\nmsgstr "UI"\n')
        store = CatalogStore(tmp_path)
        cn = store.get("zh-CN", "common")
        # 同语言同命名空间：同一对象
        assert store.get("zh-CN", "common") is cn
        # 不同语言 / 不同命名空间：不同对象、不同内容
        assert store.get("en-US", "common") is not cn
        assert store.get("zh-CN", "ui") is not cn
        assert store.get("zh-CN", "common").get("k").str_for(0) == "中"
        assert store.get("en-US", "common").get("k").str_for(0) == "EN"
        assert store.get("zh-CN", "ui").get("k").str_for(0) == "UI"
        # 版本从头部读取，纳入缓存元数据
        assert store.versions() == {("zh-CN", "common"): "1", ("en-US", "common"): "1", ("zh-CN", "ui"): "1"}

    def test_cache_reload_on_file_change(self, tmp_path):
        po = tmp_path / "common" / "zh-CN.po"
        _write(po, 'msgid ""\nmsgstr ""\n"X-Resource-Version: 1\\n"\n\nmsgid "k"\nmsgstr "v1"\n')
        store = CatalogStore(tmp_path)
        first = store.get("zh-CN", "common")
        # 内容长度与 mtime 都变化（本机 FS mtime 节拍约 48ms，sleep 留足余量）
        _write(po, 'msgid ""\nmsgstr ""\n"X-Resource-Version: 1\\n"\n\nmsgid "k"\nmsgstr "v2-reloaded"\n')
        time.sleep(0.2)
        second = store.get("zh-CN", "common")
        assert second is not first
        assert second.get("k").str_for(0) == "v2-reloaded"

    def test_inline_parse_directly(self):
        catalog = parse_po_text('msgid "hi"\nmsgstr "嗨"\n', language="zh-CN", namespace="common")
        assert catalog.get("hi").str_for(0) == "嗨"
        assert catalog.version == "1"  # 缺省资源版本


# ---------- 请求上下文 / 缺译回退 ----------


class TestContextAndFallback:
    def test_zh_cn_and_zh_tw_hit_own_resources(self):
        """简繁体：zh-CN / zh-TW 各自命中自己的资源（宿主默认资源内置）。"""
        cn = build_context(locale="zh-CN")
        tw = build_context(locale="zh-TW")
        assert cn.tr("common.save") == "保存"
        assert tw.tr("common.save") == "儲存"
        assert cn.tr("common.delete") == "删除"
        assert tw.tr("common.delete") == "刪除"
        assert cn.tr("ui.appearance.language.apply") == "应用语言设置"
        assert tw.tr("ui.appearance.language.apply") == "套用語言設定"

    def test_missing_key_falls_back_to_default_and_is_recorded(self, tmp_path):
        _write(
            tmp_path / "common" / "en-US.po",
            'msgid ""\nmsgstr ""\n"X-Resource-Version: 1\\n"\n\nmsgid "save"\nmsgstr "Save"\n',
        )
        _write(
            tmp_path / "common" / "zh-CN.po",
            'msgid ""\nmsgstr ""\n"X-Resource-Version: 1\\n"\n\n'
            'msgid "save"\nmsgstr "保存"\n\n'
            'msgid "extra"\nmsgstr "额外"\n\n'
            'msgid "i18n.missing_notice"\nmsgstr "（文案暂缺）"\n',
        )
        store = CatalogStore(tmp_path)
        registry = MissingKeyRegistry()
        ctx = build_context(locale="en-US", store=store, registry=registry)
        # en-US 缺键 extra：回退到宿主默认 zh-CN 的值
        assert ctx.tr("common.save") == "Save"
        assert ctx.tr("common.extra") == "额外"
        # 缺译键被记录：一条 missing（语言缺键）
        records = registry.snapshot()
        assert {(r.locale, r.key, r.reason) for r in records} == {("en-US", "common.extra", "missing")}

    def test_missing_everywhere_returns_notice_never_key_never_500(self, tmp_path):
        _write(
            tmp_path / "common" / "zh-CN.po",
            'msgid ""\nmsgstr ""\n"X-Resource-Version: 1\\n"\n\nmsgid "i18n.missing_notice"\nmsgstr "（文案暂缺）"\n',
        )
        store = CatalogStore(tmp_path)
        ctx = build_context(locale="ja-JP", store=store)
        value = ctx.tr("nope.nada")
        assert value == "（文案暂缺）"
        assert "nope.nada" not in value
        assert current() is None  # 未绑定上下文时不产生任何全局状态

    def test_empty_msgstr_falls_back_and_records_empty(self, tmp_path):
        _write(
            tmp_path / "common" / "en-US.po",
            'msgid ""\nmsgstr ""\n"X-Resource-Version: 1\\n"\n\nmsgid "save"\nmsgstr ""\n',
        )
        _write(
            tmp_path / "common" / "zh-CN.po",
            'msgid ""\nmsgstr ""\n"X-Resource-Version: 1\\n"\n\nmsgid "save"\nmsgstr "保存"\n',
        )
        registry = MissingKeyRegistry()
        ctx = build_context(locale="en-US", store=CatalogStore(tmp_path), registry=registry)
        assert ctx.tr("common.save") == "保存"
        assert any(r.reason == "empty" and r.key == "common.save" for r in registry.snapshot())

    def test_params_escaped_per_context_and_missing_params_do_not_raise(self, tmp_path):
        _write(
            tmp_path / "common" / "zh-CN.po",
            'msgid ""\nmsgstr ""\n"X-Resource-Version: 1\\n"\n\nmsgid "greeting"\nmsgstr "你好，{name}"\n',
        )
        store = CatalogStore(tmp_path)
        plain = build_context(locale="zh-CN", store=store)
        html_safe = build_context(locale="zh-CN", store=store, escape="html")
        assert plain.tr("common.greeting", name="<b>花璃</b>") == "你好，<b>花璃</b>"
        assert html_safe.tr("common.greeting", name="<b>花璃</b>") == "你好，&lt;b&gt;花璃&lt;/b&gt;"
        # 缺参数：空串替代，不抛
        assert plain.tr("common.greeting") == "你好，"

    def test_malformed_template_does_not_raise(self, tmp_path):
        _write(
            tmp_path / "common" / "zh-CN.po",
            'msgid ""\nmsgstr ""\n"X-Resource-Version: 1\\n"\n\nmsgid "broken"\nmsgstr " stray { brace"\n',
        )
        ctx = build_context(locale="zh-CN", store=CatalogStore(tmp_path))
        assert ctx.tr("common.broken") == " stray { brace"

    def test_namespace_resolution(self, tmp_path):
        _write(
            tmp_path / "ui" / "zh-CN.po", 'msgid ""\nmsgstr ""\n"X-Resource-Version: 1\\n"\n\nmsgid "k"\nmsgstr "UI"\n'
        )
        _write(
            tmp_path / "common" / "zh-CN.po",
            'msgid ""\nmsgstr ""\n"X-Resource-Version: 1\\n"\n\nmsgid "k"\nmsgstr "通用"\n',
        )
        ctx = build_context(locale="zh-CN", store=CatalogStore(tmp_path))
        assert ctx.tr("ui.k") == "UI"
        assert ctx.tr("k") == "通用"  # 无命名分隔 → common

    def test_context_is_readonly(self):
        ctx = build_context(locale="zh-CN")
        with pytest.raises((AttributeError, TypeError)):
            ctx.locale = "en-US"  # type: ignore[misc]

    def test_module_level_tr_requires_binding_and_never_sets_process_locale(self):
        # 未绑定：模块级入口明确拒绝，而非悄悄回退「进程语言」
        assert current() is None
        with pytest.raises(LookupError):
            tr("common.save")
        with pytest.raises(LookupError):
            tr_n("common.{n} item", 1)
        ctx = build_context(locale="en-US")
        with bind_context(ctx):
            assert tr("common.save") == "Save"
            assert tr_n("common.{n} item", 1) == "1 item"
            assert current() is ctx
        # 退出绑定即还原：不存在进程级当前语言
        assert current() is None
        with pytest.raises(LookupError):
            tr("common.save")

    def test_concurrent_threads_do_not_cross_talk(self):
        """多线程不同语言互不串扰；跑完线程也不留下进程语言。"""
        contexts = {locale: build_context(locale=locale) for locale in ("zh-CN", "zh-TW", "en-US", "ja-JP")}
        expected = {"zh-CN": "保存", "zh-TW": "儲存", "en-US": "Save", "ja-JP": "保存"}
        results: dict[str, str] = {}
        errors: list[BaseException] = []

        def worker(locale: str) -> None:
            try:
                with bind_context(contexts[locale]):
                    # 反复读写，制造串扰机会
                    for _ in range(50):
                        got = tr("common.save")
                        assert got == expected[locale], f"{locale} got {got}"
                        assert current() is contexts[locale]
                        assert current().locale == locale
                    results[locale] = tr("common.save")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(locale,)) for locale in contexts]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == []
        assert results == expected
        # 主线程从未绑定，线程结束后仍无进程语言
        assert current() is None

    async def test_concurrent_tasks_do_not_cross_talk(self):
        """asyncio 任务级隔离：contextvars 让每个任务看到自己的语言。"""
        contexts = {locale: build_context(locale=locale) for locale in ("zh-CN", "en-US", "ja-JP")}
        expected = {"zh-CN": "保存", "en-US": "Save", "ja-JP": "保存"}

        async def worker(locale: str) -> str:
            with bind_context(contexts[locale]):
                await asyncio.sleep(0 if locale != "en-US" else 0.001)
                assert current().locale == locale
                return tr("common.save")

        got = await asyncio.gather(*(worker(locale) for locale in contexts))
        assert list(got) == [expected[locale] for locale in contexts]
        assert current() is None

    def test_thread_without_binding_sees_no_locale(self):
        seen: list[object] = []

        def bare() -> None:
            seen.append(current())

        thread = threading.Thread(target=bare)
        thread.start()
        thread.join()
        assert seen == [None]


# ---------- 构建检查 ----------


class TestCheckResources:
    def test_clean_tree_has_no_errors(self, tmp_path):
        for lang in ("zh-CN", "en-US"):
            _write(
                tmp_path / "common" / f"{lang}.po",
                'msgid ""\nmsgstr ""\n"X-Resource-Version: 1\\n"\n\nmsgid "save"\nmsgstr "x"\n',
            )
        assert check_resources(tmp_path) == []

    def test_missing_default_resource(self, tmp_path):
        _write(tmp_path / "common" / "en-US.po", 'msgid ""\nmsgstr ""\n\nmsgid "save"\nmsgstr "Save"\n')
        errors = check_resources(tmp_path)
        assert [e.code for e in errors] == ["missing-default"]
        assert errors[0].language == "zh-CN"

    def test_missing_key(self, tmp_path):
        _write(
            tmp_path / "common" / "zh-CN.po",
            'msgid ""\nmsgstr ""\n\nmsgid "a"\nmsgstr "甲"\n\nmsgid "b"\nmsgstr "乙"\n',
        )
        _write(tmp_path / "common" / "en-US.po", 'msgid ""\nmsgstr ""\n\nmsgid "a"\nmsgstr "A"\n')
        errors = check_resources(tmp_path)
        assert [e.code for e in errors] == ["missing-key"]
        assert errors[0].detail == "key missing: 'b'"

    def test_empty_msgstr_caught(self, tmp_path):
        _write(tmp_path / "common" / "zh-CN.po", 'msgid ""\nmsgstr ""\n\nmsgid "a"\nmsgstr "甲"\n')
        _write(tmp_path / "common" / "en-US.po", 'msgid ""\nmsgstr ""\n\nmsgid "a"\nmsgstr ""\n')
        errors = check_resources(tmp_path)
        assert [e.code for e in errors] == ["empty-msgstr"]
        assert errors[0].language == "en-US"

    def test_empty_plural_form_caught(self, tmp_path):
        _write(
            tmp_path / "common" / "zh-CN.po",
            'msgid ""\nmsgstr ""\n\nmsgid "one"\nmsgid_plural "ones"\nmsgstr[0] "甲"\nmsgstr[1] "甲"\n',
        )
        _write(
            tmp_path / "common" / "en-US.po",
            'msgid ""\nmsgstr ""\n\nmsgid "one"\nmsgid_plural "ones"\nmsgstr[0] "one"\nmsgstr[1] ""\n',
        )
        errors = check_resources(tmp_path)
        assert [e.code for e in errors] == ["empty-msgstr"]

    def test_duplicate_key_caught(self, tmp_path):
        _write(
            tmp_path / "common" / "zh-CN.po",
            'msgid ""\nmsgstr ""\n\nmsgid "a"\nmsgstr "甲"\n\nmsgid "a"\nmsgstr "乙"\n',
        )
        errors = check_resources(tmp_path)
        assert [e.code for e in errors] == ["duplicate-key"]
        assert "duplicate msgid: 'a'" in errors[0].detail

    def test_missing_resource_dir(self, tmp_path):
        errors = check_resources(tmp_path / "nope")
        assert [e.code for e in errors] == ["missing-default"]

    def test_summarize(self, tmp_path):
        _write(tmp_path / "common" / "zh-CN.po", 'msgid ""\nmsgstr ""\n\nmsgid "a"\nmsgstr "甲"\n')
        _write(tmp_path / "common" / "en-US.po", 'msgid ""\nmsgstr ""\n\nmsgid "a"\nmsgstr ""\n')
        assert summarize(check_resources(tmp_path)) == "i18n resources: 1 error(s): empty-msgstr=1"
        assert summarize([]) == "i18n resources: OK"

    def test_shipped_p0_resources_pass_check(self):
        """宿主自带 P0 四语言资源（common + ui）必须通过构建检查。"""
        errors = check_resources(languages=["zh-CN", "en-US", "ja-JP", "zh-TW"])
        assert errors == [], [str(e) for e in errors]

    def test_shipped_p1_p3_placeholders_reported_as_empty(self):
        """占位（空译文）必须被构建检查报错——不得冒充已交付。

        4.1 起 nav/common 已为 12 语言交付；仍未交付的 8 个语言（hi-IN 等）
        与仍然空着的 inbox 命名空间继续如实报错。"""
        errors = check_resources(languages=["hi-IN", "pl-PL", "tr-TR"])
        codes = {e.code for e in errors}
        assert codes == {"empty-msgstr"}
        # 完全未交付的语言：common 21 + inbox 48 = 69 键全空
        assert len([e for e in errors if e.language == "hi-IN"]) == 69

    def test_partially_delivered_locales_do_not_report_nav_or_common(self):
        """已交付的 nav/common 不得再报空——否则等于把已做的工作标成缺。"""
        delivered = ["es-ES", "ru-RU", "ko-KR", "pt-BR",
                     "fr-FR", "de-DE", "ar", "th-TH"]
        errors = check_resources(languages=delivered)
        bad = [e for e in errors if e.namespace in ("nav", "common")]
        assert bad == [], [str(e) for e in bad]
        # inbox 仍未交付，继续报错（不掩盖）
        assert {e.namespace for e in errors} == {"inbox"}

    def test_shipped_gate_state_snapshot(self):
        """门禁现状（v4.1）：P0 干净；12 语言的 nav/common 已交付；
        其余 8 语言整包未交付；inbox 全部 16 个非 P0 语言未交付。

        936 = 8 语言 × (common 21 + inbox 48) + 8 语言 × inbox 48
        """
        errors = check_resources()
        assert all(e.code == "empty-msgstr" for e in errors)
        assert len(errors) == 936
        assert summarize(errors).startswith("i18n resources: 936 error(s)")
        # P0 四语言任何命名空间都不得报错
        assert not [e for e in errors if e.language in ("zh-CN", "en-US", "ja-JP", "zh-TW")]
        # 已交付的 nav/common 对 12 语言全干净
        assert not [e for e in errors if e.namespace in ("nav", "common")
                    and e.language in ("es-ES", "ru-RU", "ko-KR", "pt-BR",
                                       "fr-FR", "de-DE", "ar", "th-TH")]


def test_iterable_locales_survive_multiple_candidates():
    assert negotiate("eo,fr-CA;q=0.9", supported=iter(["ja-JP", "fr-FR"]), system_lang="ja-JP") == "fr-FR"


def test_explicit_script_is_kept_when_region_is_unknown():
    assert negotiate("zh-Hant-US", system_lang="en-US") == "zh-TW"


def test_numeric_region_matches_supported_base_language():
    assert negotiate("es-419", system_lang="en-US") == "es-ES"
