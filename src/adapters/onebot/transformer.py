"""下层：OneBotV11Transformer —— OneBot 原始事件 → 中层 BotEvent。

职责（机械转换，无业务逻辑）：
- DTO 瘦身取值（只用到的字段）
- CQ 段码 → 结构化 at_list / images（**中间层阉割**：插件永远看不到 CQ 码）
- 纯文本提取（text 段拼接）
"""
import re
from typing import Any, Dict, List

from src.adapters.onebot.dto import EventDTO
from src.adapters.proto import to_int
from src.sdk.event import BotEvent
from src.sdk.message import BotMessage

# [CQ:at,qq=123] / [CQ:at,qq=123,name=x]（qq 可能为 all）
# 正则只做「单一字符集重复」：嵌套量词（(?:,[^\[\]]*)*）或相邻重叠量词
# 都会给回溯留下歧义→指数/多项式回溯（CodeQL py/redos #84）。动作名/参数在代码里切分，
# 解析等价性由 tests/test_code_scanning_redos.py 的差分用例保证。
_CQ = re.compile(r"\[CQ:([^\[\]]+)\]")


def _cq_parts(m: Any) -> Any:
    """CQ 码 → (动作名, 参数串)；参数串保留前导逗号（_parse_params 依赖该格式）。"""
    action, _, params = m.group(1).partition(",")
    return action, ("," + params) if params else ""


def _unescape_text(value: str) -> str:
    return value.replace("&#91;", "[").replace("&#93;", "]").replace("&amp;", "&")


def decode_cq(text: str) -> List[dict]:
    """Decode only wire strings. Literal brackets in array text are already decoded."""
    segments = []
    pos = 0
    for match in _CQ.finditer(text):
        if match.start() > pos:
            segments.append({"type": "text", "data": {"text": _unescape_text(text[pos:match.start()])}})
        action, params = _cq_parts(match)
        segments.append({"type": action, "data": dict(_parse_params(params))})
        pos = match.end()
    if pos < len(text) or not segments:
        segments.append({"type": "text", "data": {"text": _unescape_text(text[pos:])}})
    return segments


def _segment_data(message, kind):
    segments = decode_cq(message) if isinstance(message, str) else message
    if isinstance(segments, list):
        for seg in segments:
            if isinstance(seg, dict) and seg.get("type") == kind and isinstance(seg.get("data"), dict):
                yield seg["data"]


def extract_text(message: Any) -> str:
    if not isinstance(message, (str, list)):
        return str(message or "")
    return "".join(str(data.get("text", "")) for data in _segment_data(message, "text"))


def extract_at_list(message: Any) -> List[str]:
    return [str(data["qq"]) for data in _segment_data(message, "at") if data.get("qq")]


def extract_images(message: Any) -> List[str]:
    return [str(url) for data in _segment_data(message, "image") if (url := data.get("url") or data.get("file"))]


def extract_reply_id(message: Any) -> Any:
    for data in _segment_data(message, "reply"):
        if data.get("id") is not None:
            return data["id"]
    return None


def _parse_params(param_str: str) -> List[tuple]:
    out = []
    for kv in param_str.strip(",").split(","):
        if not kv.strip():
            continue
        k, _, v = kv.partition("=")
        if k.strip():
            out.append((k.strip(), _unescape_text(v.replace("&#44;", ","))))
    return out


def to_bot_event(raw: Dict[str, Any]) -> BotEvent:
    """OneBot 原始事件 dict → 中层 BotEvent（唯一转换入口）。"""
    dto = EventDTO(raw)
    kind = dto.post_type
    message = dto.message or dto.raw_message
    if isinstance(message, str):
        message = decode_cq(message)
    text = extract_text(message)
    if kind == "message":
        kind_domain = "message"
    elif kind == "meta_event":
        kind_domain = "lifecycle"
    else:
        kind_domain = kind if kind in ("notice", "request") else "unknown"
    reply_id = extract_reply_id(message)
    data: Dict[str, Any] = {
        "kind": kind_domain,
        "scope": dto.message_type or ("group" if dto.group_id else ""),
        "notice_kind": dto.notice_type,
        "request_kind": dto.request_type,
        "lifecycle_kind": dto.meta_event_type,
        "user_id": dto.user_id,
        "group_id": dto.group_id,
        "operator_id": dto.operator_id,
        "message_id": dto.message_id,
        "time": dto.time,
        "text": text[:4000],
        "at_list": extract_at_list(message)[:20],
        "images": extract_images(message)[:10],
        "reply_id": reply_id if to_int(reply_id) is not None else None,
    }
    return BotEvent.from_dict(data)


def to_bot_message_payload(message: Any) -> Any:
    """中层向下一层发送转换：BotMessage/str → OneBot 段数组（下层唯一出站转换）。

    CQ 码在此由下层拼装：插件构造的领域消息结构（text/at/image/reply）→ 段数组。
    """
    if isinstance(message, BotMessage):
        segments: List[Dict[str, Any]] = []
        if message.reply_id is not None:
            segments.append({"type": "reply", "data": {"id": int(message.reply_id)}})
        if message.text:
            segments.append({"type": "text", "data": {"text": message.text}})
        for uid in message.at_list:
            segments.append({"type": "at", "data": {"qq": str(uid)}})
        for img in message.images:
            segments.append({"type": "image", "data": {"file": str(img)}})
        for v in message.videos:
            segments.append({"type": "video", "data": {"file": str(v)}})
        for v in message.voices:
            segments.append({"type": "record", "data": {"file": str(v)}})
        for f in message.files:
            seg: Dict[str, Any] = {"type": "file", "data": {"file": str(f)}}
            name = message._extra.get("file_names", {}).get(str(f))
            if name:
                seg["data"]["name"] = str(name)
            segments.append(seg)
        segments.extend(message.segments)   # 进阶/平台相关段（keyboard/json 等）
        return segments
    return message  # str/CQ 或段数组原样透传（由 OneBot 服务端解析）
