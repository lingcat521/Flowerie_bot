"""implementation_registry 的登记台账测试（[CODE]/[FIXTURE]，不触真网关）。

覆盖验收条件 2 的清单机制落地：
- profile 增删改查（内存 + sqlite 持久化）；
- record_probe 把探测结果落表（证据级别正确、能力覆盖只来自动作清单）；
- **证据单调性**（FAKE PASS 禁令）：unknown 永不升 verified、verified 只能被更新的
  verified 覆盖、partial 不降级 verified、探测缺席的 capability 保持 unknown；
- export_table 行结构与 BLOCKED 标记列（未真机探测行标 BLOCKED + 「真机联调未做」）；
- known_descriptions 覆盖 §2 点名实现（NapCat/onebots/Lagrange/ComWeChat/Akasha-WeChat/
  reference-bridge）与证据性质（[DOC]/[CODE]）；
- sqlite 独立库只增自己的表、不碰既有库；单进程并发写安全。
"""
import json
import os
import sqlite3
import tempfile
import threading
import time

import pytest

from src.adapters.capabilities import Capability, CapState
from src.adapters.implementation_probe import EvidenceLevel, ImplementationReport
from src.adapters.implementation_registry import (
    BLOCKED_MARKER,
    NOT_PROBED_NOTE,
    ImplementationProfile,
    ImplementationRegistry,
    known_descriptions,
)

TEMPLATE_COLUMNS = ("software", "account_type", "protocol", "impl", "impl_version",
                    "transports", "inbound_text", "receipt", "note")

# §2 / 验收条件 2 点名的实现（known_descriptions 必须覆盖）
NAMED_IMPLS = ("napcat", "onebots", "lagrange.onebot", "com_wechat",
               "akashawe_chat", "reference-bridge")
# §2 表格里提到名字、尽量列的其余实现
EXTRA_NAMED_IMPLS = ("llbot", "weflow", "onebot_woap")


def _profile(impl_name="napcat", platform_target="qq", protocol="onebot11",
             evidence_level=EvidenceLevel.UNKNOWN, **kwargs):
    base = dict(impl_name=impl_name, platform_target=platform_target,
                protocol=protocol, transports=("reverse_ws",),
                evidence_level=evidence_level)
    base.update(kwargs)
    return ImplementationProfile(**base)


def _ob11_report(impl_name="napcat", impl_version="4.2.5",
                 evidence_level=EvidenceLevel.VERIFIED, supported_actions=(),
                 notes=(), probed_at=None):
    """构造探测报告（ImplementationReport 对象形态；字段口径同 implementation_probe）。"""
    return ImplementationReport(
        impl_name=impl_name, impl_version=impl_version, protocol="onebot11",
        protocol_version="11", self_identity={"user_id": "123456789"},
        supported_actions=list(supported_actions), quirks=[], evidence_level=evidence_level,
        notes=list(notes), probed_at=probed_at if probed_at is not None else time.time(),
    )


def _ob12_report_dict(impl_name="onebots", impl_version="0.3.2",
                      evidence_level=EvidenceLevel.PARTIAL, supported_actions=(),
                      probed_at=None):
    """构造探测报告（dict 形态，模拟 to_dict() 序列化后的报告）。"""
    return {
        "impl_name": impl_name, "impl_version": impl_version, "protocol": "onebot12",
        "protocol_version": "12", "self_identity": {},
        "supported_actions": list(supported_actions), "quirks": [],
        "evidence_level": evidence_level, "notes": [],
        "probed_at": probed_at if probed_at is not None else time.time(),
    }


@pytest.fixture()
def registry():
    """纯内存注册表（大多数用例用这个）。"""
    return ImplementationRegistry()


@pytest.fixture()
def populated(registry):
    """预置 §2 点名场景：QQ NapCat（已探测 verified）+ 微信 ComWeChat（文档级）+
    reference-bridge（本仓库参考实现，文档级）。"""
    registry.register(_profile(
        "napcat", "qq", "onebot11", evidence_level=EvidenceLevel.VERIFIED,
        introspection_version="4.2.5",
        capability_overrides={Capability.MESSAGE_SEND: CapState.SUPPORTED},
        evidence_notes=["OB11 get_version_info/get_login_info 均成功 [PROBE]"],
        probed_at=1800000000.0))
    registry.register(_profile("com_wechat", "wechat", "onebot12",
                               transports=("forward_ws",),
                               evidence_notes=["上游 README 所列桌面微信 3.7.0.30 [DOC]"]))
    registry.register(_profile("reference-bridge", "feishu", "onebot12",
                               transports=("forward_ws", "http_webhook"),
                               evidence_notes=["本仓库参考实现，仅 fixture 回环 [CODE]"]))
    return registry


# ---------------------------------------------------------------- 增删改查
class TestCrud:
    def test_register_and_get(self, registry):
        profile = _profile()
        assert registry.register(profile) is profile
        assert registry.get("napcat") == profile

    def test_get_missing_returns_none(self, registry):
        assert registry.get("nope") is None

    def test_register_upsert_replaces(self, registry):
        registry.register(_profile("napcat", "qq", "onebot11"))
        new = _profile("napcat", "qq", "onebot11", transports=("forward_ws",))
        registry.register(new)
        assert registry.get("napcat").transports == ("forward_ws",)
        assert len(registry.list_all()) == 1

    def test_unregister(self, registry):
        registry.register(_profile())
        assert registry.unregister("napcat") is True
        assert registry.get("napcat") is None
        assert registry.unregister("napcat") is False

    def test_list_by_platform(self, populated):
        assert [p.impl_name for p in populated.list_by_platform("wechat")] == ["com_wechat"]
        assert [p.impl_name for p in populated.list_by_platform("qq")] == ["napcat"]
        assert populated.list_by_platform("instagram") == []

    def test_list_by_protocol(self, populated):
        assert [p.impl_name for p in populated.list_by_protocol("onebot11")] == ["napcat"]
        assert sorted(p.impl_name for p in populated.list_by_protocol("onebot12")) == [
            "com_wechat", "reference-bridge"]
        assert populated.list_by_protocol("milky") == []

    def test_list_all_sorted_by_platform_then_impl(self, populated):
        # 排序键 = (platform_target, impl_name)：feishu < qq < wechat
        assert [p.impl_name for p in populated.list_all()] == [
            "reference-bridge", "napcat", "com_wechat"]

    def test_profile_rejects_invalid_fields(self):
        with pytest.raises(ValueError):
            _profile(protocol="smoke")
        with pytest.raises(ValueError):
            _profile(evidence_level="guessed")
        with pytest.raises(ValueError):
            _profile(capability_overrides={Capability.MESSAGE_SEND: "maybe"})
        with pytest.raises(ValueError):
            _profile(impl_name="")
        with pytest.raises(ValueError):
            _profile(probed_at=-1.0)


# ---------------------------------------------------------------- record_probe
class TestRecordProbe:
    def test_verified_probe_lands(self, registry):
        registry.register(_profile())
        probed_at = time.time()
        report = _ob11_report(impl_version="4.2.5", evidence_level=EvidenceLevel.VERIFIED,
                              probed_at=probed_at)
        updated = registry.record_probe("napcat", report)
        assert updated.evidence_level == EvidenceLevel.VERIFIED
        assert updated.introspection_version == "4.2.5"
        assert updated.probed_at == pytest.approx(probed_at)

    def test_ob12_supported_actions_derive_capability_overrides(self, registry):
        """OB12 动作清单 → 能力覆盖；清单里没有的能力保持 unknown。"""
        registry.register(_profile("onebots", "feishu", "onebot12"))
        report = _ob12_report_dict(supported_actions=["send_message", "delete_message", "get_status"])
        updated = registry.record_probe("onebots", report)
        assert updated.cap_state(Capability.MESSAGE_SEND) == CapState.SUPPORTED
        assert updated.cap_state(Capability.MESSAGE_RECALL) == CapState.SUPPORTED
        # 探测缺席的能力保持 unknown（Gate H：unknown ≠ unsupported）
        assert updated.cap_state(Capability.IMAGE_RECEIVE) == CapState.UNKNOWN
        assert updated.cap_state(Capability.FILE_SEND) == CapState.UNKNOWN

    def test_ob11_probe_leaves_capabilities_unknown(self, registry):
        """OB11 无 get_supported_actions 接口 → 不落任何能力覆盖（不编造）。"""
        registry.register(_profile())
        updated = registry.record_probe("napcat", _ob11_report())
        assert dict(updated.capability_overrides) == {}
        assert updated.cap_state(Capability.MESSAGE_SEND) == CapState.UNKNOWN

    def test_absent_action_does_not_downgrade_capability(self, registry):
        """动作清单里没有 upload_file，不把已登记的能力改写成 unsupported。"""
        registry.register(_profile("onebots", "feishu", "onebot12",
                                   capability_overrides={Capability.FILE_SEND: CapState.PARTIAL}))
        updated = registry.record_probe("onebots",
                                        _ob12_report_dict(supported_actions=["send_message"]))
        assert updated.cap_state(Capability.MESSAGE_SEND) == CapState.SUPPORTED
        assert updated.cap_state(Capability.FILE_SEND) == CapState.PARTIAL

    def test_dict_report_works_like_object(self, registry):
        registry.register(_profile("onebots", "feishu", "onebot12"))
        via_dict = registry.record_probe("onebots", _ob12_report_dict(
            supported_actions=["send_message"], evidence_level=EvidenceLevel.PARTIAL))
        assert via_dict.evidence_level == EvidenceLevel.PARTIAL
        assert via_dict.cap_state(Capability.MESSAGE_SEND) == CapState.SUPPORTED

    def test_unregistered_impl_raises_keyerror(self, registry):
        with pytest.raises(KeyError):
            registry.record_probe("ghost", _ob11_report())

    def test_probe_report_impl_name_mismatch_keeps_registered_name(self, registry):
        """探测自报实现名与登记名不一致：只追加备注，不改登记名（不猜名）。"""
        registry.register(_profile("onebots", "wechat", "onebot11"))
        updated = registry.record_probe("onebots", _ob11_report(impl_name="clawbot"))
        assert updated.impl_name == "onebots"
        assert any("clawbot" in n for n in updated.evidence_notes)

    def test_unknown_version_does_not_overwrite_known(self, registry):
        registry.register(_profile("napcat", "qq", "onebot11",
                                   introspection_version="4.2.5"))
        updated = registry.record_probe("napcat", _ob11_report(impl_version="[UNKNOWN]"))
        assert updated.introspection_version == "4.2.5"


# ---------------------------------------------------------------- 证据单调性
class TestEvidenceMonotonicity:
    """保守单调（FAKE PASS 禁令）：
    - unknown 永不升 verified、也不降级已有等级；
    - verified 只能被更新的 verified 覆盖（partial/unknown 都不够）；
    - partial 可以把 unknown 升级（探测到的证据，非文档升级）。
    """

    def test_unknown_probe_does_not_overwrite_verified(self, populated):
        before = populated.get("napcat")
        updated = populated.record_probe(
            "napcat", _ob11_report(evidence_level=EvidenceLevel.UNKNOWN,
                                   notes=["get_version_info 失败：TimeoutError [UNKNOWN]"]))
        assert updated.evidence_level == EvidenceLevel.VERIFIED
        assert any(NOT_PROBED_NOTE in note for note in updated.evidence_notes)
        # 版本与能力也保持（探测没拿到新数据）
        assert updated.introspection_version == before.introspection_version
        assert dict(updated.capability_overrides) == dict(before.capability_overrides)

    def test_partial_probe_does_not_downgrade_verified(self, populated):
        updated = populated.record_probe("napcat", _ob11_report(
            evidence_level=EvidenceLevel.PARTIAL, impl_version="4.3.0"))
        assert updated.evidence_level == EvidenceLevel.VERIFIED
        assert any("保守单调" in n for n in updated.evidence_notes)
        # 版本是探测到的具体值，可以更新
        assert updated.introspection_version == "4.3.0"

    def test_unknown_probe_keeps_unknown_level(self, registry):
        registry.register(_profile())
        updated = registry.record_probe("napcat", _ob11_report(evidence_level=EvidenceLevel.UNKNOWN))
        assert updated.evidence_level == EvidenceLevel.UNKNOWN
        assert any(NOT_PROBED_NOTE in note for note in updated.evidence_notes)

    def test_partial_probe_upgrades_unknown(self, registry):
        """OB12 的 self 只能从事件来 → 探测封顶 partial；partial 仍是探测证据，可升级 unknown。"""
        registry.register(_profile("onebots", "feishu", "onebot12"))
        updated = registry.record_probe("onebots", _ob12_report_dict(
            evidence_level=EvidenceLevel.PARTIAL, supported_actions=["send_message"]))
        assert updated.evidence_level == EvidenceLevel.PARTIAL

    def test_verified_can_be_refreshed_by_newer_verified(self, registry):
        registry.register(_profile())
        first = registry.record_probe("napcat", _ob11_report(
            impl_version="4.2.5", evidence_level=EvidenceLevel.VERIFIED, probed_at=1000.0))
        second = registry.record_probe("napcat", _ob11_report(
            impl_version="4.2.6", evidence_level=EvidenceLevel.VERIFIED, probed_at=2000.0))
        assert second.evidence_level == EvidenceLevel.VERIFIED
        assert second.introspection_version == "4.2.6"
        assert second.probed_at == pytest.approx(2000.0)
        assert first.probed_at == pytest.approx(1000.0)


# ---------------------------------------------------------------- export_table
class TestExportTable:
    def test_row_columns_cover_acceptance_template(self, populated):
        rows = populated.export_table()
        assert len(rows) == 3
        for row in rows:
            for column in TEMPLATE_COLUMNS:
                assert column in row, "台账模板列缺失：%s" % column
            for column in ("platform", "evidence_level", "blocked"):
                assert column in row

    def test_blocked_marker_on_unprobed_rows(self, populated):
        rows = {r["impl"]: r for r in populated.export_table()}
        # 微信 ComWeChat：文档级（unknown）→ BLOCKED + 真机联调未做
        wechat = rows["com_wechat"]
        assert wechat["blocked"] == BLOCKED_MARKER
        assert NOT_PROBED_NOTE in wechat["note"]
        assert wechat["evidence_level"] == EvidenceLevel.UNKNOWN
        assert wechat["software"] == "微信"
        assert wechat["protocol"] == "onebot12"
        # reference-bridge 同样未真机探测 → BLOCKED
        assert rows["reference-bridge"]["blocked"] == BLOCKED_MARKER
        # 已探测 verified 的 NapCat 不带 BLOCKED
        assert rows["napcat"]["blocked"] == ""
        assert rows["napcat"]["evidence_level"] == EvidenceLevel.VERIFIED

    def test_capability_states_map_to_display_text(self, populated):
        rows = {r["impl"]: r for r in populated.export_table()}
        # napcat 登记了 MESSAGE_SEND=SUPPORTED → 回执列显示「支持」
        assert rows["napcat"]["receipt"] == "支持"
        # 未登记 MESSAGE_RECEIVE → 「未知」（不是「不支持」）
        assert rows["napcat"]["inbound_text"] == "未知"
        # 无传输登记时显示「待定」
        assert rows["napcat"]["transports"] == "reverse_ws"

    def test_export_three_example_rows_shape(self, populated):
        """导出示例 3 行（reference-bridge + 一个 BLOCKED 微信实现 + 已探测 NapCat）。"""
        rows = populated.export_table()
        by_impl = {r["impl"]: r for r in rows}
        assert by_impl["napcat"]["impl_version"] == "4.2.5"
        assert by_impl["com_wechat"]["note"]
        assert by_impl["reference-bridge"]["blocked"] == BLOCKED_MARKER
        for row in rows:
            assert set(row) == {
                "software", "platform", "account_type", "protocol", "impl", "impl_version",
                "transports", "inbound_text", "receipt", "evidence_level", "blocked", "note"}


# ---------------------------------------------------------------- sqlite 持久化
class TestSqlitePersistence:
    def test_roundtrip_across_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "data", "impl_registry.db")
            reg = ImplementationRegistry(path)
            reg.register(_profile("napcat", "qq", "onebot11",
                                  evidence_level=EvidenceLevel.VERIFIED,
                                  introspection_version="4.2.5",
                                  capability_overrides={Capability.MESSAGE_SEND: CapState.SUPPORTED},
                                  evidence_notes=["probe ok [PROBE]"], probed_at=123.5))
            reg.close()
            # 重新打开：数据都在
            with ImplementationRegistry(path) as reopened:
                profile = reopened.get("napcat")
                assert profile is not None
                assert profile.platform_target == "qq"
                assert profile.evidence_level == EvidenceLevel.VERIFIED
                assert profile.introspection_version == "4.2.5"
                assert profile.cap_state(Capability.MESSAGE_SEND) == CapState.SUPPORTED
                assert profile.evidence_notes == ("probe ok [PROBE]",)
                assert profile.probed_at == 123.5

    def test_record_probe_survives_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "impl_registry.db")
            reg = ImplementationRegistry(path)
            reg.register(_profile("onebots", "feishu", "onebot12"))
            reg.record_probe("onebots", _ob12_report_dict(supported_actions=["send_message"]))
            reg.close()
            with ImplementationRegistry(path) as reopened:
                profile = reopened.get("onebots")
                assert profile.cap_state(Capability.MESSAGE_SEND) == CapState.SUPPORTED
                assert profile.probed_at is not None

    def test_separate_db_does_not_touch_existing_db(self):
        """独立库：只建自己的表；旁边的既有库（如 settings.db）内容不变。"""
        with tempfile.TemporaryDirectory() as tmp:
            existing = os.path.join(tmp, "settings.db")
            conn = sqlite3.connect(existing)
            conn.execute("CREATE TABLE legacy (k TEXT PRIMARY KEY, v TEXT)")
            conn.execute("INSERT INTO legacy VALUES ('BOT_QQ', '10001')")
            conn.commit()
            conn.close()

            reg = ImplementationRegistry(os.path.join(tmp, "data", "impl_registry.db"))
            reg.register(_profile())
            reg.close()

            check = sqlite3.connect(existing)
            tables = {r[0] for r in check.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            rows = list(check.execute("SELECT k, v FROM legacy"))
            check.close()
            assert tables == {"legacy"}
            assert rows == [("BOT_QQ", "10001")]

    def test_registry_db_schema_is_own_tables_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "impl_registry.db")
            reg = ImplementationRegistry(path)
            reg.register(_profile())
            reg.close()
            check = sqlite3.connect(path)
            tables = {r[0] for r in check.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            check.close()
            assert tables == {"implementation_profiles"}

    def test_json_columns_roundtrip(self):
        """transports/overrides/notes 经 JSON 序列化后逐字还原。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "impl_registry.db")
            reg = ImplementationRegistry(path)
            reg.register(_profile("onebots", "wechat", "onebot11",
                                  transports=("forward_ws", "http_webhook"),
                                  evidence_notes=["a；b", "c"]))
            reg.close()
            raw = sqlite3.connect(path)
            row = raw.execute(
                "SELECT transports, evidence_notes FROM implementation_profiles "
                "WHERE impl_name = ?", ("onebots",)).fetchone()
            raw.close()
            assert json.loads(row[0]) == ["forward_ws", "http_webhook"]
            assert json.loads(row[1]) == ["a；b", "c"]


# ---------------------------------------------------------------- 并发写
class TestConcurrency:
    def test_concurrent_registers_all_visible(self, registry):
        """单进程多线程写：RLock 保护下 20 个条目全部落表、无损坏。"""
        threads = []

        def worker(index):
            registry.register(_profile("impl-%02d" % index, "qq" if index % 2 else "wechat",
                                        "onebot11"))

        for index in range(20):
            threads.append(threading.Thread(target=worker, args=(index,)))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert len(registry.list_all()) == 20
        assert len(registry.list_by_platform("qq")) == 10

    def test_concurrent_record_probe_keeps_monotonic(self, populated):
        """并发对同一 verified 条目反复 record_probe（unknown/partial 混合）：等级不降级。"""
        barrier = threading.Barrier(8)
        results = []
        lock = threading.Lock()

        def worker(index):
            level = levels[index % len(levels)]
            barrier.wait()
            profile = populated.record_probe(
                "napcat", _ob11_report(evidence_level=level, impl_version="4.9.%d" % index))

            with lock:
                results.append(profile.evidence_level)

        levels = [EvidenceLevel.UNKNOWN, EvidenceLevel.PARTIAL] * 4
        threads = [threading.Thread(target=worker, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert all(level == EvidenceLevel.VERIFIED for level in results)
        assert populated.get("napcat").evidence_level == EvidenceLevel.VERIFIED


# ---------------------------------------------------------------- 描述清单
class TestKnownDescriptions:
    def test_covers_named_impls_from_section_2(self):
        descriptions = known_descriptions()
        for impl in NAMED_IMPLS + EXTRA_NAMED_IMPLS:
            assert impl in descriptions, "§2/验收条件 2 点名实现未登记描述：%s" % impl
            desc = descriptions[impl]
            assert desc.summary and desc.source
            assert desc.evidence_tag in ("[DOC]", "[CODE]")

    def test_only_reference_bridge_is_code_evidence(self):
        descriptions = known_descriptions()
        code_tagged = {name for name, desc in descriptions.items() if desc.evidence_tag == "[CODE]"}
        assert code_tagged == {"reference-bridge"}
        for name, desc in descriptions.items():
            if name != "reference-bridge":
                assert desc.evidence_tag == "[DOC]", "%s 应标 [DOC]（上游文档性质）" % name

    def test_reference_bridge_described_as_in_repo_fixture(self):
        desc = known_descriptions()["reference-bridge"]
        assert "reference_gateway" in desc.source
        assert any("不是真机" in limit or "不是" in limit for limit in desc.known_limits)

    def test_napcat_and_onebots_carry_upstream_doc_source(self):
        descriptions = known_descriptions()
        assert "NapCatQQ" in descriptions["napcat"].source
        assert "onebots" in descriptions["onebots"].source
        assert descriptions["napcat"].known_limits
        assert descriptions["onebots"].known_limits

    def test_platforms_of_section_2_table_represented(self):
        """§2 表逐行点名：QQ(NapCat/LLBot)、微信个人(Akasha/WeFlow/ComWeChat/onebots)、
        公众号(onebots/onebot-woap)、IG(onebots)、飞书(onebots)。"""
        names = set(known_descriptions())
        assert {"napcat", "llbot", "lagrange.onebot"} <= names          # QQ
        assert {"akashawe_chat", "weflow", "com_wechat", "onebots"} <= names  # 微信
        assert {"onebot_woap"} <= names                                 # 公众号
        # IG/飞书由 onebots 的多平台适配器覆盖（描述里须能搜到 instagram/feishu）
        onebots = known_descriptions()["onebots"]
        text = onebots.summary + onebots.source
        assert "Instagram" in text and "飞书" in text
