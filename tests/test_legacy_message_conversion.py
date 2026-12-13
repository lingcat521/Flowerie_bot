"""Exercise compatible message forms at the parser and SDK entry points."""
import pytest

from src.adapters.milky_parser import MilkyEventParser
from src.adapters.onebot.transformer import to_bot_event
from src.adapters.onebot_parser import OneBotEventParser


def onebot(message, **fields):
    return {"post_type": "message", "message_type": "group", "group_id": 2,
            "message": message, **fields}


def milky(segments):
    return MilkyEventParser(42).parse({"event_type": "message_receive", "data": {
        "message_scene": "group", "peer_id": 2, "sender_id": 7, "message_seq": 8,
        "segments": segments}})


def test_string_and_array_match_through_runtime_parser():
    encoded = ("&#91;示例&#93; &amp;#91;[CQ:at,qq=42][CQ:reply,id=-1,qq=42]"
               "[CQ:image,file==pic&#44;1&amp;2.png]")
    segments = [{"type": "text", "data": {"text": "[示例] &#91;"}},
                {"type": "at", "data": {"qq": "42"}},
                {"type": "reply", "data": {"id": "-1", "qq": "42"}},
                {"type": "image", "data": {"file": "=pic,1&2.png"}}]
    parser = OneBotEventParser(42)
    event = parser.parse(onebot(encoded))
    assert event.message_segments == segments
    assert event.is_mentioned and event.is_reply_to_bot
    assert event.text == parser.parse(onebot(segments)).text


def test_sdk_cq_text_and_parameter_roundtrip():
    ev = to_bot_event(onebot("&#91;CQ:at,qq=42&#93;[CQ:image,file==a&#44;b&amp;c]"))
    assert (ev.text, ev.at_list, ev.images) == ("[CQ:at,qq=42]", [], ["=a,b&c"])


@pytest.mark.parametrize("message", [None, [{"type": "image", "data": {"file": "a.png"}}]])
def test_sdk_media_only_raw_message(message):
    ev = to_bot_event(onebot(message, raw_message="[CQ:image,file=a.png]"))
    assert ev.text == "" and ev.images == ["a.png"]


def test_reply_without_identity_cannot_summon_bot():
    ev = OneBotEventParser().parse(onebot([{"type": "reply", "data": {"id": 1}},
                                          {"type": "at", "data": {}}]))
    assert ev.reply_id == 1
    assert not ev.is_reply_to_bot and not ev.is_mentioned and ev.mentions == []


@pytest.mark.parametrize(("sender", "flags"), [(42, (True, False)), (7, (False, True))])
def test_milky_quoted_sender_reaches_reply_policy(sender, flags):
    ev = milky([{"type": "reply", "data": {"message_seq": 1, "sender_id": sender}}])
    assert (ev.is_reply_to_bot, ev.has_reply_to_other) == flags


def test_private_sent_echo_retains_temporary_group():
    ev = OneBotEventParser().parse(onebot("ok", post_type="message_sent", message_type="private",
                                         sub_type="group", group_id=123))
    assert (ev.kind, ev.scene, ev.group_id, ev.context_group_id) == ("message_sent", "temp", None, 123)


@pytest.mark.parametrize("protocol", ["onebot", "milky"])
def test_numeric_face_zero_survives(protocol):
    field = "id" if protocol == "onebot" else "face_id"
    segments = [{"type": "face", "data": {field: 0}}]
    ev = OneBotEventParser().parse(onebot(segments)) if protocol == "onebot" else milky(segments)
    assert ev.faces[0]["face_id"] == "0"


def test_empty_file_size_is_known():
    ev = milky([{"type": "file", "data": {"file_name": "empty.txt", "file_size": 0}}])
    assert ev.files[0]["size"] == 0


def test_raw_only_event_keeps_media_after_text_limit():
    text = "a" * 4000
    raw = onebot(None, raw_message=text + "[CQ:image,file=end.png]")
    for event in (OneBotEventParser().parse(raw), to_bot_event(raw)):
        assert event.images == ["end.png"] and event.text == text


@pytest.mark.parametrize("protocol", ["onebot", "milky"])
def test_self_mention_uses_event_identity_without_configured_qq(protocol):
    if protocol == "onebot":
        parser = OneBotEventParser()
        def make(uid):
            return onebot([{"type": "at", "data": {"qq": 42}}], self_id=uid)
    else:
        parser = MilkyEventParser()
        def make(uid):
            return {"event_type": "message_receive", "self_id": uid, "data": {
                "message_scene": "group", "segments": [{"type": "mention", "data": {"user_id": 42}}]}}
    assert parser.parse(make(42)).is_mentioned
    assert not parser.parse(make(99)).is_mentioned
