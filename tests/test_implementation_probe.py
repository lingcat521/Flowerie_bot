"""implementation_probe 的回放测试（[FIXTURE]，不触真网关）。

覆盖：NapCat 风格 / onebots 风格 / go-cqhttp 风格 OB11、OB12 风格、缺字段、
全部超时/异常、无传输注入、信封两种形态、detect_self_from_event 正反例。
所有断言口径见模块 docstring 的证据等级定义。
"""
import asyncio

import pytest

from src.adapters.implementation_probe import (
    EvidenceLevel,
    ImplementationReport,
    Quirk,
    detect_self_from_event,
    probe,
)


def _envelope(data):
    """OB11/12 原始信封 {status, retcode, data}。"""
    return {"status": "ok", "retcode": 0, "data": data}


def _ok(data):
    """TransportContract.request 归一化形态。"""
    return {"ok": True, "data": data, "error": None}


# ---------------------------------------------------------------- 回放夹具
def napcat_poster():
    """NapCat 风格：version_info 用 impl_name/version，login_info 正常。"""
    calls = []

    async def poster(endpoint, json=None, timeout=10.0):
        calls.append((endpoint, json))
        if endpoint == "get_version_info":
            return _envelope({"impl_name": "napcat", "version": "4.2.5"})
        if endpoint == "get_login_info":
            return _envelope({"user_id": 123456789, "nickname": "花璃测试号"})
        return {"status": "failed", "retcode": 404, "data": None}

    poster.calls = calls
    return poster


def onebots_poster():
    """onebots 风格：version_info 用 impl_name/impl_version，login_info 缺失。"""
    async def poster(endpoint, json=None, timeout=10.0):
        if endpoint == "get_version_info":
            return _envelope({"impl_name": "onebots", "impl_version": "0.3.2",
                              "protocol_version": "11"})
        # onebots 风格：get_login_info 回 failed
        return {"status": "failed", "retcode": 10003, "data": None, "msg": "action not found"}

    return poster


def gocqhttp_ws():
    """go-cqhttp 风格：version_info 用 app_name/app_version（OB11 规范字段），ws_request 返回归一化形态。"""
    async def ws_request(action, params=None, timeout=10.0):
        if action == "get_version_info":
            return _ok({"app_name": "go-cqhttp", "app_version": "1.5.0", "protocol_version": "11"})
        if action == "get_login_info":
            return _ok({"user_id": 998877665544332211, "nickname": "长ID账号"})
        return {"ok": False, "data": None, "error": "unsupported"}

    return ws_request


def ob12_ws():
    """OB12 风格：get_version/get_status/get_supported_actions 全通。"""
    calls = []

    async def ws_request(action, params=None, timeout=10.0):
        calls.append(action)
        if action == "get_version":
            return _ok({"name": "walle-q", "version": "0.1.0", "protocol_version": "12"})
        if action == "get_status":
            return _ok({"good": True, "online": True})
        if action == "get_supported_actions":
            return _ok({"actions": ["send_message", "get_message", "delete_message", "get_status"]})
        return {"ok": False, "data": None, "error": "unsupported"}

    ws_request.calls = calls
    return ws_request


# ---------------------------------------------------------------- OB11
async def test_ob11_napcat_verified():
    report = await probe("onebot11", http_post=napcat_poster())
    assert isinstance(report, ImplementationReport)
    assert report.impl_name == "napcat"
    assert report.impl_version == "4.2.5"
    assert report.protocol == "onebot11"
    assert report.evidence_level == EvidenceLevel.VERIFIED
    # 外部 ID 按字符串处理（保留超长数字）
    assert report.self_identity["user_id"] == "123456789"
    assert report.self_identity["nickname"] == "花璃测试号"
    # OB11 get_login_info 不含 platform → [UNKNOWN]，不猜
    assert report.self_identity["platform"] == "[UNKNOWN]"
    assert Quirk.NO_UNIFIED_EVENT_ID in report.quirks
    assert report.supported_actions == []
    assert report.probed_at > 0


async def test_ob11_only_query_actions_called():
    calls = []

    async def poster(endpoint, json=None, timeout=10.0):
        calls.append(endpoint)
        return _envelope({})

    await probe("onebot11", http_post=poster)
    assert sorted(calls) == ["get_login_info", "get_version_info"]


async def test_ob11_onebots_style_login_missing_partial():
    report = await probe("onebot11", http_post=onebots_poster())
    assert report.impl_name == "onebots"
    assert report.impl_version == "0.3.2"
    assert report.protocol_version == "11"
    assert report.evidence_level == EvidenceLevel.PARTIAL
    assert Quirk.GET_LOGIN_INFO_UNAVAILABLE in report.quirks
    assert any("get_login_info" in note for note in report.notes)
    # login 拿不到 → user_id/nickname 缺失；platform 仍不猜
    assert "user_id" not in report.self_identity
    assert Quirk.NO_UNIFIED_EVENT_ID in report.quirks


async def test_ob11_gocqhttp_field_layout_via_ws():
    report = await probe("onebot11", ws_request=gocqhttp_ws())
    assert report.impl_name == "go-cqhttp"
    assert report.impl_version == "1.5.0"
    assert report.self_identity["user_id"] == "998877665544332211"
    assert report.evidence_level == EvidenceLevel.VERIFIED


async def test_ob11_missing_impl_name_field():
    async def poster(endpoint, json=None, timeout=10.0):
        if endpoint == "get_version_info":
            return _envelope({"version": "2.0.0"})  # 有 version 无实现名
        return _envelope({"user_id": 1, "nickname": "x"})

    report = await probe("onebot11", http_post=poster)
    assert report.impl_name == "[UNKNOWN]"
    assert report.impl_version == "2.0.0"
    assert Quirk.IMPL_NAME_NOT_REPORTED in report.quirks
    assert any("不猜测" in note for note in report.notes)
    # login 成功但实现名未知 → 仍 partial（身份没认全）
    assert report.evidence_level == EvidenceLevel.PARTIAL


async def test_ob11_all_action_failures_unknown():
    async def poster(endpoint, json=None, timeout=10.0):
        return {"status": "failed", "retcode": 1001, "data": None}

    report = await probe("onebot11", http_post=poster)
    assert report.evidence_level == EvidenceLevel.UNKNOWN
    assert report.impl_name == "[UNKNOWN]"
    assert Quirk.GET_VERSION_INFO_UNAVAILABLE in report.quirks
    assert Quirk.GET_LOGIN_INFO_UNAVAILABLE in report.quirks
    assert len(report.notes) >= 2


async def test_ob11_login_data_not_dict_does_not_crash():
    async def poster(endpoint, json=None, timeout=10.0):
        if endpoint == "get_login_info":
            return _envelope(["not", "a", "dict"])
        return _envelope({"impl_name": "napcat", "version": "1"})

    report = await probe("onebot11", http_post=poster)
    assert report.impl_name == "napcat"
    assert "user_id" not in report.self_identity


# ---------------------------------------------------------------- OB12
async def test_ob12_full_probe_partial_because_self_from_event():
    ws = ob12_ws()
    report = await probe("onebot12", ws_request=ws)
    assert report.impl_name == "walle-q"
    assert report.impl_version == "0.1.0"
    assert report.protocol_version == "12"
    assert sorted(ws.calls) == ["get_status", "get_supported_actions", "get_version"]
    assert report.supported_actions == ["delete_message", "get_message", "get_status", "send_message"]
    # OB12 self 只来自事件 → 探测时为空 + 证据封顶 partial
    assert report.self_identity == {}
    assert Quirk.SELF_REQUIRES_EVENT in report.quirks
    assert report.evidence_level == EvidenceLevel.PARTIAL
    assert Quirk.NO_UNIFIED_EVENT_ID not in report.quirks  # OB12 事件有统一 id


async def test_ob12_missing_fields_still_partial():
    async def ws_request(action, params=None, timeout=10.0):
        if action == "get_version":
            return _ok({"protocol_version": "12"})  # 无 name/version
        if action == "get_supported_actions":
            return _ok({})
        return _ok({"good": True})  # actions 列表缺失

    report = await probe("onebot12", ws_request=ws_request)
    assert report.impl_name == "[UNKNOWN]"
    assert report.impl_version == "[UNKNOWN]"
    assert report.protocol_version == "12"
    assert Quirk.IMPL_NAME_NOT_REPORTED in report.quirks
    assert Quirk.SUPPORTED_ACTIONS_UNAVAILABLE in report.quirks
    assert report.supported_actions == []
    # get_status 成功 → 有数据但 self 未知 → partial
    assert report.evidence_level == EvidenceLevel.PARTIAL


async def test_ob12_supported_actions_as_bare_list():
    async def ws_request(action, params=None, timeout=10.0):
        if action == "get_supported_actions":
            return _ok(["send_message", "get_message"])  # 少数实现直接回数组
        return _ok(None)

    report = await probe("onebot12", ws_request=ws_request)
    assert report.supported_actions == ["get_message", "send_message"]
    assert Quirk.SUPPORTED_ACTIONS_UNAVAILABLE not in report.quirks


async def test_ob12_http_post_channel():
    async def poster(endpoint, json=None, timeout=10.0):
        if endpoint == "get_supported_actions":
            return _envelope({"actions": ["send_message"]})
        if endpoint == "get_version":
            return _envelope({"name": "satori", "version": "1.0", "protocol_version": "12"})
        return _envelope({"good": True})

    report = await probe("onebot12", http_post=poster)
    assert report.impl_name == "satori"
    assert report.evidence_level == EvidenceLevel.PARTIAL


# ---------------------------------------------------------------- 异常与超时
async def test_all_timeouts_unknown_and_never_raises():
    async def slow(endpoint=None, json=None, action=None, params=None, timeout=10.0):
        await asyncio.sleep(30)

    # timeout 故意给很小：探测侧 wait_for 必须先于测试自身超时
    report = await probe("onebot11", http_post=slow, timeout=0.05)
    assert report.evidence_level == EvidenceLevel.UNKNOWN
    assert any("超时" in note for note in report.notes)


async def test_injected_fn_raises_unknown_and_never_raises():
    async def boom(endpoint=None, json=None, action=None, params=None, timeout=10.0):
        raise RuntimeError("gateway exploded")

    for protocol in ("onebot11", "onebot12"):
        report = await probe(protocol, ws_request=boom, http_post=boom)
        assert report.evidence_level == EvidenceLevel.UNKNOWN
        assert any("RuntimeError" in note for note in report.notes)


async def test_sync_injected_fn_supported():
    def poster(endpoint, json=None, timeout=10.0):  # 同步函数也兼容
        if endpoint == "get_version_info":
            return _envelope({"impl_name": "napcat", "version": "1.0"})
        return _envelope({"user_id": 42, "nickname": "sync"})

    report = await probe("onebot11", http_post=poster)
    assert report.evidence_level == EvidenceLevel.VERIFIED


async def test_non_dict_response_unknown():
    async def poster(endpoint, json=None, timeout=10.0):
        return "HTTP 502 from upstream proxy"

    report = await probe("onebot11", http_post=poster)
    assert report.evidence_level == EvidenceLevel.UNKNOWN
    assert any("响应不是 dict" in note for note in report.notes)


async def test_no_transport_injected_unknown():
    report = await probe("onebot11")
    assert report.evidence_level == EvidenceLevel.UNKNOWN
    assert any("未注入任何传输" in note for note in report.notes)


def test_invalid_protocol_raises():
    async def runner():
        return await probe("milky")

    with pytest.raises(ValueError):
        asyncio.run(runner())


def test_protocol_alias_normalization():
    async def poster(endpoint, json=None, timeout=10.0):
        return _envelope({"impl_name": "x", "version": "1"})

    for alias in ("11", "ob11", "OneBot11"):
        report = asyncio.run(probe(alias, http_post=poster))
        assert report.protocol == "onebot11"


# ---------------------------------------------------------------- detect_self_from_event
def test_detect_self_ob12_event():
    event = {
        "id": "evt-1", "type": "message", "detail_type": "private",
        "self": {"platform": "qq", "user_id": "123456789012345"},
    }
    assert detect_self_from_event(event) == {"platform": "qq", "user_id": "123456789012345"}


def test_detect_self_ob12_partial_self():
    event = {"self": {"platform": "slack"}}
    assert detect_self_from_event(event) == {"platform": "slack"}


def test_detect_self_ob11_event_is_none():
    # OB11 事件没有 self 段（[DOC]）：身份靠 get_login_info 或连接级绑定
    event = {"post_type": "message", "message_type": "private", "user_id": 123,
             "self_id": 123, "message_id": "abc"}
    assert detect_self_from_event(event) is None


def test_detect_self_empty_self_is_none():
    assert detect_self_from_event({"self": {}}) is None
    assert detect_self_from_event({}) is None
    assert detect_self_from_event("not a dict") is None
    assert detect_self_from_event(None) is None


# ---------------------------------------------------------------- to_dict
async def test_to_dict_roundtrip():
    report = await probe("onebot12", ws_request=ob12_ws())
    as_dict = report.to_dict()
    assert as_dict["impl_name"] == "walle-q"
    assert as_dict["protocol"] == "onebot12"
    assert as_dict["evidence_level"] == EvidenceLevel.PARTIAL
    assert as_dict["supported_actions"] == report.supported_actions
    assert as_dict["self_identity"] == {}
    assert set(as_dict) == {
        "impl_name", "impl_version", "protocol", "protocol_version", "self_identity",
        "supported_actions", "quirks", "evidence_level", "notes", "probed_at",
    }
