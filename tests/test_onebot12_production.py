"""OneBot 12 生产化测试（阶段一：解析器 ID 语义 + 段同形 + 动作序列化）。

状态：NOT_REAL_DEVICE_VALIDATED —— 全部断言基于 [DOC] 规范样本（botuniverse/onebot specs/），
没有任何实机交互。覆盖：
1. 外部 ID 不透明字符串（前导零 / 超长数字 / 非数字 ID，int 与 str 两种 JSON 形态都容忍）；
2. 规范样本事件解析（群/私聊消息、六种标准通知、请求信封、元事件）；
3. 段解析与 OB11 解析器输出同形对照（同一逻辑内容两种协议 → 关键字段相等）；
4. self_identity 提取（账号路由用）；
5. OneBot12ActionSerializer 动作帧 + normalize_response 回执归一化 + UNSUPPORTED_ACTIONS。
"""
from typing import Any, Dict

import pytest

from src.adapters.onebot12_actions import (
    EXTENSION_ACTIONS,
    STANDARD_ACTIONS,
    UNSUPPORTED_ACTIONS,
    OneBot12ActionSerializer,
    build_segments,
    normalize_response,
    unsupported_reason,
)
from src.adapters.onebot12_parser import (
    SELF_IDENTITY_ATTR,
    V12_ACTION_MAP,
    V12_STANDARD_NOTICE_DETAILS,
    V12_STANDARD_SEGMENTS,
    OneBot12EventParser,
    as_int,
    normalize_action_response,
)
from src.adapters.onebot_parser import OneBotEventParser
from src.adapters.proto import InternalEvent

BOT = "10001"
BOT_INT = 10001


def _parse(raw, bot_qq=BOT):
    return OneBot12EventParser(bot_qq=bot_qq).parse(raw)


def _v12(segments: Any, **extra) -> Dict[str, Any]:
    """OB12 群消息信封（[DOC] event.md + group/message-events.md 必备字段）。"""
    raw = {"id": "evt-1", "time": 1632847927.599013, "type": "message",
           "detail_type": "group", "sub_type": "", "self": {"platform": "qq", "user_id": BOT},
           "message_id": "6283", "group_id": "123456", "user_id": "456789",
           "message": segments}
    raw.update(extra)
    return raw


def _v11(segments: Any, **extra) -> Dict[str, Any]:
    """OB11 群消息信封（与 onebot_parser 事实参照一致）。"""
    raw = {"post_type": "message", "message_type": "group", "sub_type": "normal",
           "group_id": 123456, "user_id": 456789, "message_id": 6283, "time": 1632847927,
           "self_id": BOT_INT, "message": segments}
    raw.update(extra)
    return raw


def _pair(segments_v11: list, segments_v12: list):
    """同一段内容的两种协议形态 → 两个 InternalEvent。"""
    return (OneBotEventParser(bot_qq=BOT_INT).parse(_v11(segments_v11)),
            _parse(_v12(segments_v12)))


# ---------------------------------------------------------------- 1. ID 不透明字符串

def test_ids_keep_leading_zeros_huge_and_non_numeric():
    ev = _parse(_v12([{"type": "text", "data": {"text": "hi"}}],
                     group_id="00712345", user_id="999999999999999999999", message_id="abc-def"))
    assert ev.group_id == "00712345"
    assert ev.actor_id == "999999999999999999999"   # 超 int64 也不丢精度
    assert ev.message_id == "abc-def"               # 非数字 ID 原样保留
    assert isinstance(ev.group_id, str) and isinstance(ev.actor_id, str)


def test_numeric_json_ids_are_tolerated_as_strings():
    # [INFERENCE] 实现可能把 ID 写成 JSON 数字 —— str() 容错，但绝不再转回去做 int 语义
    ev = _parse(_v12([{"type": "text", "data": {"text": "hi"}}],
                     group_id=123456, user_id=456789, message_id=6283))
    assert ev.group_id == "123456" and ev.message_id == "6283"


def test_missing_ids_stay_none_not_string():
    # 缺字段 → None，绝不变成 "None" 字符串或 0
    ev = _parse({"id": "e", "time": 1.0, "type": "message", "detail_type": "group",
                 "sub_type": "", "self": {"platform": "qq", "user_id": BOT},
                 "message": [{"type": "text", "data": {"text": "hi"}}]})
    assert ev.group_id is None and ev.message_id is None and ev.actor_id is None
    assert ev.event_id  # 缺 ID 时仍有兜底 event_id
    ev2 = _parse({"id": "e", "time": 1.0, "type": "notice", "detail_type": "friend_increase",
                  "user_id": "42"})
    assert ev2.group_id is None and ev2.operator_id == "42"


def test_as_int_only_serves_qq_compatibility_view():
    assert as_int("00712345") == 712345          # 前导零在 int 视图里被吃掉（正是要保留原值的原因）
    assert as_int("999999999999999999999") == 999999999999999999999
    assert as_int("abc-def") is None and as_int(None) is None


# ---------------------------------------------------------------- 2. 规范样本事件

def test_spec_group_message_sample_parses():
    # [DOC] interface/group/message-events.md 示例逐字段
    ev = _parse({"id": "b6e65187-5ac0-489c-b431-53078e9d2bbb",
                 "self": {"platform": "qq", "user_id": "123234"}, "time": 1632847927.599013,
                 "type": "message", "detail_type": "group", "sub_type": "",
                 "message_id": "6283",
                 "message": [{"type": "text", "data": {"text": "OneBot is not a bot"}},
                             {"type": "image", "data": {"file_id": "e30f9684-3d54-4f65-b2da-db291a477f16"}}],
                 "alt_message": "OneBot is not a bot[图片]",
                 "group_id": "12345", "user_id": "123456788"})
    assert ev.kind == "message" and ev.scope == "group" and ev.scene == "group"
    assert ev.message_id == "6283" and ev.group_id == "12345" and ev.actor_id == "123456788"
    assert ev.text == "OneBot is not a bot"
    assert ev.images == ["file_id:e30f9684-3d54-4f65-b2da-db291a477f16"]


def test_spec_private_message_scene_mapping():
    ev = _parse({"id": "e", "time": 1.0, "type": "message", "detail_type": "private",
                 "sub_type": "", "self": {"platform": "qq", "user_id": BOT},
                 "message_id": "6283", "user_id": "456789",
                 "message": [{"type": "text", "data": {"text": "私聊"}}]})
    assert ev.scope == "private" and ev.scene == "friend" and ev.group_id is None
    ev_temp = _parse({"id": "e", "time": 1.0, "type": "message", "detail_type": "private",
                      "sub_type": "group", "self": {"platform": "qq", "user_id": BOT},
                      "user_id": "456789", "message": []})
    assert ev_temp.scene == "temp"   # sub_type=group → 群临时会话（沿用 OB11 兼容判定）


def test_spec_standard_notice_details_map_verbatim():
    # [DOC] notice-events.md 六种标准 detail_type：notice_kind 原样保留 + operator_id 提取
    ev = _parse({"id": "e", "time": 1.0, "type": "notice", "self": {"platform": "qq", "user_id": BOT},
                 "detail_type": "group_member_increase", "sub_type": "join",
                 "group_id": "87654321", "user_id": "123456788", "operator_id": "1234567"})
    assert ev.kind == "notice" and ev.notice_kind == "group_member_increase"
    assert ev.group_id == "87654321" and ev.actor_id == "123456788"
    assert ev.operator_id == "1234567"
    assert "group_member_increase" in V12_STANDARD_NOTICE_DETAILS
    ev2 = _parse({"id": "e", "time": 1.0, "type": "notice", "self": {"platform": "qq", "user_id": BOT},
                  "detail_type": "group_member_decrease", "sub_type": "kick",
                  "group_id": "87654321", "user_id": "123456788", "operator_id": "1234567"})
    assert ev2.notice_kind == "group_member_decrease"


def test_spec_message_delete_notice_keeps_message_id():
    ev = _parse({"id": "e", "time": 1.0, "type": "notice", "self": {"platform": "qq", "user_id": BOT},
                 "detail_type": "group_message_delete", "sub_type": "recall",
                 "group_id": "87654321", "message_id": "2847",
                 "user_id": "123456788", "operator_id": "1234567"})
    assert ev.notice_kind == "group_message_delete" and ev.message_id == "2847"


def test_spec_user_notices_have_no_group():
    ev = _parse({"id": "e", "time": 1.0, "type": "notice", "self": {"platform": "qq", "user_id": BOT},
                 "detail_type": "friend_increase", "sub_type": "", "user_id": "123456788"})
    assert ev.notice_kind == "friend_increase" and ev.group_id is None
    assert ev.actor_id == "123456788" and ev.operator_id == "123456788"


def test_nonstandard_notice_detail_is_preserved_and_flagged():
    # group_name_change / poke / group_upload 等不在标准六种里 → 原样保留 + 非标准标注（[UNKNOWN]）
    ev = _parse({"id": "e", "time": 1.0, "type": "notice", "self": {"platform": "qq", "user_id": BOT},
                 "detail_type": "group_name_change", "sub_type": "",
                 "group_id": "123456", "user_id": "456789", "operator_id": "456789"})
    assert ev.notice_kind == "group_name_change"
    assert getattr(ev, "notice_detail_nonstandard") == "group_name_change"
    assert "group_name_change" not in V12_STANDARD_NOTICE_DETAILS


def test_request_envelope_is_preserved_without_invented_semantics():
    # [UNKNOWN]：规范允许 type=request 但未定义任何具体请求事件 —— 只做信封级保留
    ev = _parse({"id": "e", "time": 1.0, "type": "request", "detail_type": "group",
                 "sub_type": "add", "self": {"platform": "qq", "user_id": BOT},
                 "user_id": "456789", "group_id": "123456", "comment": "加我"})
    assert ev.kind == "request" and ev.request_kind == "group"
    assert ev.comment == "加我" and ev.actor_id == "456789" and ev.group_id == "123456"


def test_meta_events_become_lifecycle():
    ev = _parse({"id": "e", "time": 1.0, "type": "meta", "detail_type": "heartbeat",
                 "sub_type": "", "interval": 5000})
    assert ev.kind == "lifecycle" and ev.lifecycle_kind == "heartbeat"
    ev2 = _parse({"id": "e", "time": 1.0, "type": "meta", "detail_type": "connect",
                  "version": {"impl": "go-onebot-qq", "version": "1.2.0", "onebot_version": "12"}})
    assert ev2.lifecycle_kind == "connect"


def test_malformed_inputs_return_event_without_exception():
    for bad in (None, {}, [], "string", 42, {"time": 1.0},
                {"time": 1.0, "type": "message", "message": "not-a-list"},
                {"time": 1.0, "type": "message", "message": [None, 1, {}]},
                {"time": 1.0, "type": "notice", "file": "not-a-dict"}):
        ev = _parse(bad)
        assert isinstance(ev, InternalEvent) and ev.kind


# ---------------------------------------------------------------- 3. 段同形对照（OB11 ↔ OB12）

def test_mention_and_text_parity():
    ev11, ev12 = _pair(
        [{"type": "at", "data": {"qq": BOT}},
         {"type": "text", "data": {"text": " 你好"}}],
        [{"type": "mention", "data": {"user_id": BOT}},
         {"type": "text", "data": {"text": " 你好"}}])
    assert ev11.text == ev12.text == "你好"
    assert ev11.mentions == ev12.mentions == [BOT]
    assert ev11.is_mentioned is ev12.is_mentioned is True
    assert ev11.has_at_others is ev12.has_at_others is False


def test_image_parity_url_first_and_file_fallback():
    ev11, ev12 = _pair(
        [{"type": "image", "data": {"file": "a.jpg", "url": "http://h/a.jpg"}}],
        [{"type": "image", "data": {"file_id": "fid-1", "url": "http://h/a.jpg"}}])
    assert ev11.images == ["http://h/a.jpg"]
    assert ev12.images[0] == "http://h/a.jpg"          # url 优先（与 OB11 同形）
    assert ev12.images[1] == "file_id:fid-1"           # OB12 标准资源引用额外保留
    ev11b, ev12b = _pair(
        [{"type": "image", "data": {"file": "a.jpg"}}],
        [{"type": "image", "data": {"file": "a.jpg"}}])  # 扩展实现带 file 字段
    assert ev11b.images == ev12b.images == ["a.jpg"]
    assert ev11b.image_files == ev12b.image_files == ["a.jpg"]


def test_reply_parity_string_ids():
    ev11, ev12 = _pair(
        [{"type": "reply", "data": {"id": "6000", "qq": "456789"}}],
        [{"type": "reply", "data": {"message_id": "6000", "user_id": "456789"}}])
    assert str(ev11.reply_id) == ev12.reply_id == "6000"
    assert ev11.has_reply_to_other is ev12.has_reply_to_other is True
    assert ev12.reply_ref == {"message_id": "6000", "user_id": "456789"}


def test_file_video_voice_parity():
    ev11, ev12 = _pair(
        [{"type": "file", "data": {"file_id": "fid-9", "file": "资料.zip", "file_size": 1024}},
         {"type": "video", "data": {"file_id": "vid", "url": "u"}},
         {"type": "record", "data": {"file": "x.wav", "url": "u"}}],
        [{"type": "file", "data": {"file_id": "fid-9", "file_name": "资料.zip", "file_size": 1024}},
         {"type": "video", "data": {"file_id": "vid", "url": "u"}},
         {"type": "voice", "data": {"file_id": "v1", "file": "x.wav", "url": "u"}}])
    assert ev11.files == ev12.files and ev11.files[0]["name"] == "资料.zip"
    assert ev11.videos == ev12.videos
    # OB12 无 record 段（拆成 voice/audio）；语音段归一化形状一致，kind 记原始段类型
    assert [r["kind"] for r in ev12.records] == ["voice"]
    assert ev12.records[0]["url"] == ev11.records[0]["url"] == "u"
    assert ("voice", {"file_id": "v1", "file": "x.wav", "url": "u"}) in ev12.segments_summary


def test_face_market_face_json_xml_forward_parity():
    ev11, ev12 = _pair(
        [{"type": "face", "data": {"id": "12"}},
         {"type": "mface", "data": {"emoji_id": "e1", "summary": "贴贴"}},
         {"type": "json", "data": {"data": '{"app":"com.tencent.multimsg"}'}},
         {"type": "xml", "data": {"data": "<xml>"}},
         {"type": "forward", "data": {"id": "fwd-1"}}],
        [{"type": "face", "data": {"id": "12"}},
         {"type": "mface", "data": {"emoji_id": "e1", "summary": "贴贴"}},
         {"type": "json", "data": {"data": '{"app":"com.tencent.multimsg"}'}},
         {"type": "xml", "data": {"data": "<xml>"}},
         {"type": "forward", "data": {"id": "fwd-1"}}])
    assert ev11.faces == ev12.faces
    assert ev11.json_cards == ev12.json_cards and ev12.json_cards[0]["is_forward_card"] is True
    assert ev11.xmls == ev12.xmls
    assert ev11.forwards == ev12.forwards
    # 这些段都不是 OB12 标准段（[UNKNOWN] 扩展兼容），但全部保类型进 segments_summary
    for seg_type in ("face", "mface", "json", "xml", "forward"):
        assert seg_type not in V12_STANDARD_SEGMENTS


def test_location_and_unknown_segment_preserved_only_in_summary():
    ev = _parse(_v12([{"type": "location", "data": {"latitude": 31.032315, "longitude": 121.447127}},
                     {"type": "future_segment", "data": {"foo": "bar"}}]))
    assert ("location", {"latitude": 31.032315, "longitude": 121.447127}) in ev.segments_summary
    assert ("future_segment", {"foo": "bar"}) in ev.segments_summary
    # 模型无载体 → 不编造结构
    assert not ev.faces and not ev.files and not ev.images


# ---------------------------------------------------------------- 4. self_identity

def test_self_identity_extracted_for_routing():
    ev = _parse(_v12([{"type": "text", "data": {"text": "hi"}}],
                     self={"platform": "wechat", "user_id": "wx-007"}))
    assert getattr(ev, SELF_IDENTITY_ATTR) == {"platform": "wechat", "user_id": "wx-007"}


def test_self_identity_without_self_is_empty_dict():
    ev = _parse({"id": "e", "time": 1.0, "type": "message", "detail_type": "group",
                 "message_id": "1", "group_id": "1", "user_id": "2",
                 "message": [{"type": "text", "data": {"text": "x"}}]})
    assert getattr(ev, SELF_IDENTITY_ATTR) == {}


def test_mention_of_self_user_id_counts_even_without_bot_qq():
    # bot_qq 未配置时，self.user_id 仍能识别 @机器人（多账号路由场景）
    ev = _parse(_v12([{"type": "mention", "data": {"user_id": "999"}}],
                     self={"platform": "qq", "user_id": "999"}), bot_qq=None)
    assert ev.is_mentioned is True and ev.has_at_others is False


# ---------------------------------------------------------------- 5. 动作序列化 + 回执归一化

def _ser(platform="", user_id=""):
    return OneBot12ActionSerializer(platform=platform, user_id=user_id)


def test_send_group_message_frame_shape():
    f = _ser("qq", "10001").send_group_message("123456", build_segments(text="你好"), echo="e1")
    assert f == {
        "action": "send_message",
        "params": {"detail_type": "group", "group_id": "123456",
                   "message": [{"type": "text", "data": {"text": "你好"}}]},
        "echo": "e1",
        "self": {"platform": "qq", "user_id": "10001"},
    }


def test_send_private_message_accepts_string_message():
    # [DOC] message/type.md：请求里 message 可以为字符串
    f = _ser().send_private_message("456789", "嗨～")
    assert f["action"] == "send_message"
    assert f["params"] == {"detail_type": "private", "user_id": "456789", "message": "嗨～"}
    assert "self" not in f   # 未配置身份时不带 self（由实现决定行为，可被 10101 拒绝）


def test_send_message_with_reply_and_mention_segments():
    segs = build_segments(text="回复内容", mentions=["456789"], reply_message_id="6000",
                          image_file_ids=["img-1"])
    assert segs == [{"type": "reply", "data": {"message_id": "6000"}},
                    {"type": "mention", "data": {"user_id": "456789"}},
                    {"type": "text", "data": {"text": "回复内容"}},
                    {"type": "image", "data": {"file_id": "img-1"}}]
    f = _ser().send_message("group", segs, group_id="00712345")
    assert f["params"]["group_id"] == "00712345"   # 前导零保留


def test_delete_message_keeps_opaque_id():
    assert _ser().delete_message("abc-def")["params"] == {"message_id": "abc-def"}


def test_query_and_group_action_frames():
    ser = _ser()
    assert ser.get_group_member_list("123456")["params"] == {"group_id": "123456"}
    assert ser.get_group_member_info("123456", "456789")["params"] == {
        "group_id": "123456", "user_id": "456789"}
    assert ser.set_group_name("123456", "新群名")["params"] == {
        "group_id": "123456", "group_name": "新群名"}
    assert ser.leave_group("123456")["params"] == {"group_id": "123456"}
    assert ser.get_self_info() == {"action": "get_self_info", "params": {}}
    assert ser.get_group_info("123456")["params"] == {"group_id": "123456"}
    assert ser.get_user_info("456789")["params"] == {"user_id": "456789"}
    assert ser.get_status()["action"] == "get_status"
    assert ser.get_version()["action"] == "get_version"


def test_meta_actions_carry_no_self():
    # [DOC] action-request.md：元动作请求不需要 self；业务动作带 self
    ser = OneBot12ActionSerializer(platform="qq", user_id="10001")
    assert "self" not in ser.get_status()
    assert "self" not in ser.get_version()
    assert "self" not in ser.get_supported_actions()
    assert "self" not in ser.get_latest_events(100)
    assert ser.send_group_message("123456", "hi")["self"] == {"platform": "qq", "user_id": "10001"}


def test_file_actions():
    ser = _ser()
    assert ser.get_file("fid-1")["params"] == {"file_id": "fid-1", "type": "url"}
    assert ser.get_file("fid-1", "path")["params"] == {"file_id": "fid-1", "type": "path"}
    up = ser.upload_file("a.jpg", url="https://x/a.jpg", headers={"Referer": "https://x"})
    assert up["params"]["type"] == "url" and up["params"]["headers"] == {"Referer": "https://x"}
    assert ser.upload_file("a.zip", path="/tmp/a.zip")["params"]["type"] == "path"
    assert ser.upload_file("a.bin", data="QUJD=")["params"]["type"] == "data"
    with pytest.raises(ValueError):
        ser.upload_file("a.jpg")


def test_frame_rejects_unregistered_action():
    with pytest.raises(ValueError):
        _ser().frame("group_ban", {"group_id": "1", "user_id": "2"})


def test_registered_actions_all_have_serializer_methods():
    # 不变量：标准动作 + 扩展动作都能在序列化器上按动作名直接调用
    ser = _ser()
    for action in list(STANDARD_ACTIONS) + list(EXTENSION_ACTIONS):
        assert callable(getattr(ser, action)), action


def test_get_message_is_extension_not_standard():
    ser = _ser()
    f = ser.get_message("6283")
    assert f == {"action": "get_message", "params": {"message_id": "6283"}}
    assert "get_message" not in STANDARD_ACTIONS
    assert "[DOC]" in EXTENSION_ACTIONS["get_message"]   # [UNKNOWN]：未登记为 SUPPORTED


def test_unsupported_actions_registry():
    # [DOC] 证据齐全 + 序列化器不提供方法
    for action, reason in UNSUPPORTED_ACTIONS.items():
        assert "[DOC]" in reason, action
        assert not hasattr(OneBot12ActionSerializer, action), action
    for must in ("set_group_ban", "set_group_kick", "set_group_whole_ban", "send_poke",
                 "get_group_msg_history", "set_friend_add_request"):
        assert must in UNSUPPORTED_ACTIONS, must
    assert unsupported_reason("get_group_file_url") is not None
    assert "upload_file" not in UNSUPPORTED_ACTIONS   # 存在的标准动作不在清单里


def test_v12_action_map_entries_are_all_standard():
    # 解析器侧的 v11→v12 映射表只含已核对的标准动作（旧的不等价映射已移除）
    for v12_action in V12_ACTION_MAP.values():
        assert v12_action in STANDARD_ACTIONS, v12_action
    assert V12_ACTION_MAP["get_login_info"] == "get_self_info"
    assert V12_ACTION_MAP["group_leave"] == "leave_group"


def test_normalize_response_branches():
    ok = {"status": "ok", "retcode": 0, "data": {"message_id": "2452352435", "time": 1632847927.599},
          "message": "", "echo": "1234"}
    r = normalize_response(ok)
    assert r == {"ok": True, "data": {"message_id": "2452352435", "time": 1632847927.599},
                 "error": None}
    failed = {"status": "failed", "retcode": 10101, "data": None, "message": "Who Am I"}
    r = normalize_response(failed)
    assert r["ok"] is False and r["error"] == "Who Am I" and r["data"] is None
    # retcode 分段（[DOC]）：3xxxx 执行错误也算失败
    r = normalize_response({"status": "failed", "retcode": 34001, "data": None, "message": ""})
    assert r["ok"] is False and r["error"] == "retcode=34001"
    # 异常信封（缺字段 / 非对象）
    assert normalize_response({})["ok"] is False
    assert "not an object" in normalize_response(None)["error"]
    assert normalize_response("ok")["ok"] is False
    # ok 但缺 retcode：规范非法，但容错算成功（不误伤）
    assert normalize_response({"status": "ok", "data": {"a": 1}})["ok"] is True
    # status=ok 但 retcode 非零 → 失败
    assert normalize_response({"status": "ok", "retcode": 10002, "message": ""})["ok"] is False


def test_normalize_action_response_compat_keeps_retcode_and_echo():
    r = normalize_action_response({"status": "ok", "retcode": 0, "data": {"message_id": "1"},
                                   "message": "", "echo": "e1"})
    assert r["ok"] is True and r["data"] == {"message_id": "1"} and r["echo"] == "e1"
    assert r["retcode"] == 0 and r["error"] is None


def test_send_message_roundtrip_with_response():
    # 序列化 → （假实现回执）→ 归一化：完整 round-trip
    ser = OneBot12ActionSerializer(platform="qq", user_id="10001")
    frame = ser.send_group_message("123456", build_segments(text="hi"), echo="42")
    raw_resp = {"status": "ok", "retcode": 0, "data": {"message_id": "6283", "time": 1632847927.5},
                "message": "", "echo": "42"}
    assert frame["echo"] == raw_resp["echo"]
    r = normalize_response(raw_resp)
    assert r["ok"] is True and r["data"]["message_id"] == "6283"
