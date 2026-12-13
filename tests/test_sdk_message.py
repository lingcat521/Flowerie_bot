"""SDK 中层/下层测试：BotMessage · Transformer（CQ 阉割 · 出站段转换）。"""

from src.adapters.onebot.transformer import (
    extract_at_list,
    extract_images,
    extract_reply_id,
    extract_text,
    to_bot_event,
    to_bot_message_payload,
)
from src.sdk.message import BotMessage


# ---------- BotMessage（中层） ----------
def test_bot_message_builder():
    m = BotMessage().add_text("你好").at(123).image("http://a/b.png").reply(99)
    assert m.text == "你好"
    assert m.at_list == ["123"]
    assert m.images == ["http://a/b.png"]
    assert m.reply_id == 99
    assert m.has("at") and m.has("image") and m.has("reply") and m.has("text")
    assert not m.has("voice")
    kinds = list(m)
    assert kinds == [("text", "你好"), ("at", "123"), ("image", "http://a/b.png")]


def test_bot_message_iter_empty():
    assert list(BotMessage()) == [] and not BotMessage()


# ---------- Transformer（下层）CQ 阉割 ----------
def test_extract_text_cq_stripped():
    raw = "Hi [CQ:at,qq=10001] 世界 [CQ:image,url=http://x/i.png]"
    # 文本提取跳过段（其余由 at/images 结构化提供）
    assert "10001" not in extract_text(raw)
    assert extract_text([{"type": "text", "data": {"text": "abc"}},
                         {"type": "image", "data": {"file": "x.png"}}]) == "abc"


def test_extract_at_images_reply():
    raw = "[CQ:at,qq=10001] 来图 [CQ:image,url=http://x/i.png] [CQ:reply,id=777]"
    assert extract_at_list(raw) == ["10001"]
    assert extract_images(raw) == ["http://x/i.png"]
    assert extract_reply_id(raw) == "777"
    # 段数组形态
    arr = [{"type": "at", "data": {"qq": "10002"}},
           {"type": "reply", "data": {"id": "888"}},
           {"type": "image", "data": {"url": "u"}}]
    assert extract_at_list(arr) == ["10002"]
    assert extract_reply_id(arr) == "888"
    assert extract_images(arr) == ["u"]


# ---------- OneBot raw → 领域 BotEvent ----------
def test_to_bot_event_group_message():
    raw = {"post_type": "message", "message_type": "group", "group_id": 1, "user_id": 2,
           "message_id": 3, "time": 4, "message": "[CQ:at,qq=2] hello"}
    ev = to_bot_event(raw)
    assert ev.kind == "message" and ev.scope == "group"
    assert ev.is_group and not ev.is_private
    assert ev.user_id == 2 and ev.group_id == 1
    assert ev.text == " hello"   # at 段被阉割
    assert ev.at_list == ["2"]
    assert ev.message.text == " hello"


def test_to_bot_event_notice_request_lifecycle():
    assert to_bot_event({"post_type": "notice", "notice_type": "group_increase"}).kind == "notice"
    assert to_bot_event({"post_type": "request", "request_type": "friend"}).kind == "request"
    assert to_bot_event({"post_type": "meta_event", "meta_event_type": "heartbeat"}).kind == "lifecycle"


# ---------- 出站：BotMessage → OneBot 段数组（下层唯一出口） ----------
def test_to_bot_message_payload_outbound():
    m = BotMessage("hi").at(5).image("f.png").reply(77)
    segs = to_bot_message_payload(m)
    assert segs == [
        {"type": "reply", "data": {"id": 77}},
        {"type": "text", "data": {"text": "hi"}},
        {"type": "at", "data": {"qq": "5"}},
        {"type": "image", "data": {"file": "f.png"}},
    ]
    # str 透传（CQ 码由平台解析）
    assert to_bot_message_payload("plain") == "plain"


# ---------- 多媒体 BotMessage（v1.3 扩展） ----------
def test_bot_message_multimedia_builder():
    m = (BotMessage().add_text("好消息").at(1).image("http://a/i.png")
         .video("http://a/v.mp4").voice("file:///data/voice.amr")
         .file("http://a/doc.pdf", name="文档.pdf"))
    assert m.has("video") and m.has("voice") and m.has("file")
    assert m.videos == ["http://a/v.mp4"]
    assert m.voices == ["file:///data/voice.amr"]
    assert m.files == ["http://a/doc.pdf"]
    kinds = [k for k, _ in m]
    assert kinds == ["text", "at", "image", "video", "voice", "file"]
    m2 = BotMessage().add_text("a").merge(BotMessage().add_text("b").at(9))
    assert m2.text == "ab" and m2.at_list == ["9"]


def test_to_bot_message_payload_multimedia():
    m = (BotMessage("截图").image("http://a/i.png").video("http://a/v.mp4")
         .voice("file:///v.amr").file("http://a/f.pdf", name="报告.pdf")
         .add_segment("keyboard", {"buttons": [{"text": "确定"}]}))
    segs = to_bot_message_payload(m)
    types = [s["type"] for s in segs]
    assert types == ["text", "image", "video", "record", "file", "keyboard"]
    file_seg = segs[4]
    assert file_seg["data"]["file"] == "http://a/f.pdf"
    assert file_seg["data"]["name"] == "报告.pdf"


def test_core_merge_preserves_reply_and_file_name():
    fragment = BotMessage().reply(12).file("doc", name="报告")
    message = BotMessage("标题").merge(fragment)
    assert to_bot_message_payload(message) == [
        {"type": "reply", "data": {"id": 12}}, {"type": "text", "data": {"text": "标题"}},
        {"type": "file", "data": {"file": "doc", "name": "报告"}},
    ]
    assert BotMessage().reply(7).merge(fragment).reply_id == 7
