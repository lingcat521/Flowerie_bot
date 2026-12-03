"""OneBot 12 事件解析（生产化，状态：NOT_REAL_DEVICE_VALIDATED —— 规格级映射，无实机联调）。

证据（[DOC] 官方规范 botuniverse/onebot，specs/ 根目录，逐页核对）：
- connect/data-protocol/event.md：事件必备 id(string) / time(float64 秒) / type(meta|message|notice|request)
  / detail_type / sub_type；非元事件必须有 self{platform,user_id}。缺任一字段即**不是有效事件**。
- connect/data-protocol/action-request.md：{action, params, echo?, self?}。
- connect/data-protocol/action-response.md：{status(ok|failed), retcode(int64), data, message, echo?}。
- interface/message/type.md：消息段 {type, data}；事件里必须是段数组，请求里可为字符串；另有 alt_message。
- interface/message/segments.md：**标准段只有** text / mention / mention_all / image / voice / audio /
  video / file / location / reply 十种（均以 file_id 引用资源，只有 text/mention/location 带语义字段）。
- interface/{group,user,meta}/*：消息/通知/元事件的 detail_type 与动作清单（动作清单见 onebot12_actions.py）。

## 外部 ID 全部保持字符串（§1 外部 ID 不透明字符串）
本解析器**不做任何 int() 转换**：message_id / group_id / user_id / operator_id 等 ID 原样保留，
刻意保留前导零（"00712345"）、超大数字（"999999999999999999999"，超出 int64 也不丢精度）与非数字
ID（"abc-def"）。实现把 ID 写成 JSON 数字时仅做 str() 容错。需要 int 视图的**只有** QQ 兼容视图，
用 ``as_int``（等价于 proto.to_int：能转才转，失败返回 None）。

注意：proto.InternalEvent 的 ID 字段当前标注 Optional[int]，是 2.x 的遗留类型标注；OB12 语义下
实际存储 str。集成阶段由负责人把正式字段（含 self_identity）加进 proto.py，本模块**不改 proto.py**。

## self_identity（账号路由用）
OB12 事件/动作里的 self{platform, user_id} 是网关上报的账号身份（一个连接可承载多账号）。
parse() 把它提取到事件的 ``self_identity`` 字段（dict: {"platform": str, "user_id": str}），
供 AccountRouter 按账号分发。proto.py 已有正式字段（3.0 账号作用域，由集成阶段补齐）。

## 未定义内容不编造（§0 绝不 FAKE PASS）
- 标准未定义的 notice detail_type（如 group_name_change / poke / group_upload 等）：notice_kind
  **原样保留 detail_type**，并在本模块标注其非标准（[UNKNOWN]），便于日志诊断。
- type=request：规范信封允许，但**整套规范没有定义任何具体请求事件**（interface 下无 request-events
  页）——只做信封级保留（request_kind=detail_type），不虚构 friend_request/group_join 语义。
- 非标准段（face / forward / xml / json / mface / poke …）：OB12 规范没有这些段，但实现常以
  OneBot 11 词汇扩展。本解析器按 OB11 同形载体收纳（faces/forwards/xmls/json_cards/pokes），
  证据等级标 [UNKNOWN]（扩展兼容，非规范 SUPPORTED），并照样进 segments_summary 保类型。
"""
from typing import Any, Dict, List, Optional

from src.adapters.onebot12_actions import normalize_response
from src.adapters.onebot_parser import (
    _json_app,
    _normalize_file_segment,
    _normalize_market_face,
    _normalize_record_segment,
    _normalize_video_segment,
    _normalize_xml_segment,
    _parse_json_payload,
)
from src.adapters.proto import InternalEvent, as_event_dict, to_int

# QQ 兼容视图专用：把不透明字符串 ID 尽量转成 int（不能转则 None）。
# 除 legacy_compat 等兼容层外，**任何路径都不得用它做语义判断**。
as_int = to_int

# 事件 self 字段提取后的属性名与键名（proto.py 正式字段前的稳定契约）。
SELF_IDENTITY_ATTR = "self_identity"
SELF_IDENTITY_PLATFORM = "platform"
SELF_IDENTITY_USER_ID = "user_id"

# v12 事件 type → 领域 kind（[DOC] event.md：必须是 meta/message/notice/request 之一）
_V12_KIND = {"message": "message", "notice": "notice", "request": "request", "meta": "lifecycle"}

# OB12 标准段（[DOC] interface/message/segments.md 逐页核实，共十种）。
V12_STANDARD_SEGMENTS = frozenset({
    "text", "mention", "mention_all", "image", "voice", "audio", "video",
    "file", "location", "reply",
})

# OB12 标准通知事件 detail_type（[DOC] interface/{group,user}/notice-events.md：
# 群三种 group_member_increase / group_member_decrease / group_message_delete，
# 用户三种 friend_increase / friend_decrease / private_message_delete）。
V12_STANDARD_NOTICE_DETAILS = frozenset({
    "group_member_increase", "group_member_decrease", "group_message_delete",
    "friend_increase", "friend_decrease", "private_message_delete",
})

# 消息删除类通知：事件里有 message_id（[DOC] notice-events.md）。
_MESSAGE_DELETE_DETAILS = frozenset({"group_message_delete", "private_message_delete"})

# v11（Flowerie 既有端点）→ v12 动作名。只登记逐页核对过的映射（[DOC]）；
# 未列出 = 未核对/不存在，保持 [UNKNOWN]，绝不猜想（语义不等价的旧映射已移除，见 onebot12_actions.py）。
V12_ACTION_MAP = {
    "send_msg": "send_message",                 # [DOC] message/actions.md
    "send_group_msg": "send_message",           # [DOC] message/actions.md
    "send_private_msg": "send_message",         # [DOC] message/actions.md
    "delete_msg": "delete_message",             # [DOC] message/actions.md
    "get_group_info": "get_group_info",         # [DOC] group/actions.md
    "get_group_list": "get_group_list",         # [DOC] group/actions.md
    "get_group_member_info": "get_group_member_info",   # [DOC] group/actions.md
    "get_group_member_list": "get_group_member_list",   # [DOC] group/actions.md
    "set_group_name": "set_group_name",         # [DOC] group/actions.md
    "group_leave": "leave_group",               # [DOC] group/actions.md
    "get_friend_list": "get_friend_list",       # [DOC] user/actions.md
    "get_login_info": "get_self_info",          # [DOC] user/actions.md
    "get_user_info": "get_user_info",           # [DOC] user/actions.md
    "get_status": "get_status",                 # [DOC] meta/actions.md
    "get_version_info": "get_version",          # [DOC] meta/actions.md
}


def _as_id(value: Any) -> Optional[str]:
    """外部 ID 取值：一律字符串、绝不转 int（前导零 / 超长数字 / 非数字 ID 原样保留）。

    - None → None（字段缺失时保持空，不变成 "None" 字符串）
    - str → 原样（连 strip 都不做：ID 里理论上可含空白，规范未禁止就不清洗）
    - 其它（实现把 ID 写成 JSON 数字等）→ str() 容错
    """
    if value is None:
        return None
    return value if isinstance(value, str) else str(value)


def _attach_self_identity(ev: InternalEvent, raw: Dict[str, Any]) -> Dict[str, str]:
    """提取 self{platform,user_id} 并挂到事件上（账号路由用，见模块 docstring）。"""
    ident: Dict[str, str] = {}
    self_obj = raw.get("self")
    if isinstance(self_obj, dict):
        platform = _as_id(self_obj.get(SELF_IDENTITY_PLATFORM))
        user_id = _as_id(self_obj.get(SELF_IDENTITY_USER_ID))
        if platform is not None:
            ident[SELF_IDENTITY_PLATFORM] = platform
        if user_id is not None:
            ident[SELF_IDENTITY_USER_ID] = user_id
    ev.self_identity = ident
    return ident


def _add_text(text_parts: List[str], content: Any) -> None:
    if isinstance(content, str):
        text_parts.append(content)


class OneBot12EventParser:
    """OneBot 12 raw dict → InternalEvent（规格级映射，未实机验证）。

    ID 语义：**全部字符串**。self_identity 提取到正式字段。
    """

    def __init__(self, bot_qq: Optional[Any] = None, note: str = ""):
        self._bot_qq = str(bot_qq) if bot_qq is not None else ""
        self._note = note

    def parse(self, raw: Dict[str, Any]) -> InternalEvent:
        raw = as_event_dict(raw)
        ev = InternalEvent(raw_data=raw)
        ident = _attach_self_identity(ev, raw)
        self_id = ident.get(SELF_IDENTITY_USER_ID, "")
        # @机器人 / 回复机器人的判定：构造参数 bot_qq 与事件 self.user_id 都算自身
        self._self_ids = {sid for sid in (self._bot_qq, self_id) if sid}
        ev.event_id = _as_id(raw.get("id")) or ""
        if isinstance(raw.get("time"), (int, float)):
            try:
                ev.timestamp = int(float(raw["time"]))
            except (TypeError, ValueError):
                ev.timestamp = None
        vtype = str(raw.get("type") or "")
        ev.kind = _V12_KIND.get(vtype, vtype or "unknown")
        detail = str(raw.get("detail_type") or "")
        sub = str(raw.get("sub_type") or "")
        if ev.kind == "message":
            self._fill_message(ev, raw, detail, sub)
        elif ev.kind == "notice":
            self._fill_notice(ev, raw, detail, sub)
        elif ev.kind == "request":
            self._fill_request(ev, raw, detail, sub)
        elif ev.kind == "lifecycle":
            self._fill_meta(ev, raw, detail, sub)
        if not ev.event_id:
            ev.event_id = "v12:%s:%s:%s:%s" % (ev.kind, ev.scope, ev.group_id, ev.actor_id)
        return ev

    # ---------- 各类型 ----------

    def _fill_message(self, ev: InternalEvent, raw: Dict[str, Any], detail: str, sub: str) -> None:
        """[DOC] interface/{group,user}/message-events.md：群消息带 group_id，私聊只有 user_id。"""
        if detail == "private":
            ev.scope = "private"
            # 私聊 sub_type 规范为空或扩展值；沿用 OB11 兼容判定（group=群临时会话，other=陌生人）
            ev.scene = "temp" if sub == "group" else ("stranger" if sub == "other" else "friend")
            ev.actor_id = _as_id(raw.get("user_id"))
        elif detail == "group":
            ev.scope = "group"
            ev.scene = "group"
            ev.group_id = _as_id(raw.get("group_id"))
            ev.actor_id = _as_id(raw.get("user_id"))
        else:
            # 扩展 detail_type（如 qq.discuss）：scope 原样保留，ID 按 xxx_id 约定不猜
            ev.scope = detail
            ev.actor_id = _as_id(raw.get("user_id"))
            ev.group_id = _as_id(raw.get("group_id"))
        ev.message_id = _as_id(raw.get("message_id"))
        self._scan_segments(ev, raw.get("message"))
        alt = raw.get("alt_message")
        if isinstance(alt, str) and not ev.text:
            ev.text = alt.strip()

    def _fill_notice(self, ev: InternalEvent, raw: Dict[str, Any], detail: str, sub: str) -> None:
        """通知事件（[DOC] interface/{group,user}/notice-events.md 共六种标准 detail_type）。

        非标准 detail_type（group_upload / poke / group_name_change 等）：notice_kind 原样保留，
        证据等级 [UNKNOWN]（可能来自实现扩展），字段提取规则不变。
        """
        ev.notice_kind = detail or sub
        ev.scope = "group" if raw.get("group_id") is not None else ""
        ev.group_id = _as_id(raw.get("group_id"))
        ev.actor_id = _as_id(raw.get("user_id"))
        ev.operator_id = _as_id(raw.get("operator_id")) or ev.actor_id
        if detail in _MESSAGE_DELETE_DETAILS:
            # [DOC] 消息删除通知带 message_id；user_id 是被删消息的发送者
            ev.message_id = _as_id(raw.get("message_id"))
        # 标准性标注（仅供日志/诊断，不参与语义）：非标准 detail_type 记到 note 风格的动态属性
        if detail and detail not in V12_STANDARD_NOTICE_DETAILS:
            setattr(ev, "notice_detail_nonstandard", detail)

    def _fill_request(self, ev: InternalEvent, raw: Dict[str, Any], detail: str, sub: str) -> None:
        """请求事件（[UNKNOWN]：规范信封允许 type=request，但**未定义任何具体请求事件**）。

        只做信封级保留：request_kind/request_scene 记 detail_type 原值，comment/user_id/group_id
        照常提取；OB12 无 flag 字段，request_id 保持空（不借用其它协议的标识语义）。
        """
        ev.request_kind = detail
        ev.request_scene = detail
        ev.actor_id = _as_id(raw.get("user_id"))
        ev.group_id = _as_id(raw.get("group_id"))
        ev.comment = str(raw.get("comment") or "")
        ev.text = ev.comment[:500]

    def _fill_meta(self, ev: InternalEvent, raw: Dict[str, Any], detail: str, sub: str) -> None:
        """元事件（[DOC] interface/meta/events.md：connect / heartbeat / status_update）。

        生命周期 detail_type 记入 lifecycle_kind；version/status 等 [DOC] 载体留在 raw_data，
        归一化层不消费（上层需要时自行读 raw_data 并标注证据）。
        """
        ev.lifecycle_kind = detail or sub
        ev.notice_kind = ev.lifecycle_kind  # 与 OB11 lifecycle 行为对齐
        ev.scope = ""

    # ---------- 段扫描（与 OB11 解析器输出同形） ----------

    def _scan_segments(self, ev: InternalEvent, segments: Any) -> None:
        """段解析：OB12 标准段（[DOC]）+ OB11 词汇的扩展段（[UNKNOWN]，同形收纳用于诊断）。

        与 onebot_parser.OneBotEventParser._fill_message 的输出形状保持一致：
        text/mentions/images/image_files/reply_ref/faces/records/videos/xmls/files/
        json_cards/forwards/pokes/segments_summary 同名同结构，差异点：
        - mention 段（v11 的 at）+ reply 段只有 message_id/user_id，无 qq/id 字段；
        - 语音有 voice/audio 两种（records 用 kind 区分），OB12 无 record 段（收到时按扩展处理）；
        - 标准资源段（image/voice/audio/video/file）用 file_id 引用，url 是扩展字段。
        """
        if isinstance(segments, str):
            segments = [{"type": "text", "data": {"text": segments}}]
        if not isinstance(segments, list):
            return
        ev.message_segments = [dict(s) for s in segments if isinstance(s, dict)]
        text_parts: List[str] = []
        mentions: List[str] = []
        images: List[str] = []
        image_files: List[str] = []
        records: List[Dict[str, Any]] = []
        videos: List[Dict[str, Any]] = []
        files: List[Dict[str, Any]] = []
        faces: List[Dict[str, Any]] = []
        pokes: List[Dict[str, Any]] = []
        xmls: List[Dict[str, Any]] = []
        json_cards: List[Dict[str, Any]] = []
        forwards: List[Dict[str, Any]] = []
        is_reply_to_bot = has_reply_to_other = has_at_others = False
        summary: List[tuple] = []
        for seg in ev.message_segments:
            stype = str(seg.get("type") or "")
            data = seg.get("data") if isinstance(seg.get("data"), dict) else {}
            if stype == "text":                                     # [DOC] 标准段
                _add_text(text_parts, data.get("text"))
            elif stype == "mention":                                # [DOC] 标准段
                uid = str(data.get("user_id") or "")
                if uid:
                    mentions.append(uid)
                    if uid in self._self_ids:
                        ev.is_mentioned = True
                    else:
                        has_at_others = True
            elif stype == "mention_all":                            # [DOC] 标准段
                mentions.append("all")
            elif stype == "image":                                  # [DOC] 标准段
                url = str(data.get("url") or "")
                file = str(data.get("file") or "")
                src = url or file                                   # 与 OB11 同形：url 优先、file 兜底
                if src:
                    images.append(src)
                if file:
                    fp = file[len("file://"):] if file.startswith("file://") else file
                    if fp:
                        image_files.append(fp)
                fid = str(data.get("file_id") or "")
                if fid:
                    images.append("file_id:" + fid)                 # OB12 标准资源引用
                summary.append((stype, dict(data)))
            elif stype in ("voice", "audio"):                       # [DOC] 标准段（两种语音类段）
                rec = _normalize_record_segment(data)
                rec["kind"] = stype
                records.append(rec)
                summary.append((stype, dict(data)))
            elif stype == "video":                                  # [DOC] 标准段
                videos.append(_normalize_video_segment(data))
                summary.append((stype, dict(data)))
            elif stype == "file":                                   # [DOC] 标准段
                files.append(_normalize_file_segment(data))
                summary.append((stype, dict(data)))
            elif stype == "reply":                                  # [DOC] 标准段（只有 message_id/user_id）
                ev.reply_id = _as_id(data.get("message_id"))
                ev.reply_ref = {"message_id": str(data.get("message_id") or ""),
                                "user_id": str(data.get("user_id") or "")}
                replied = str(data.get("user_id") or "")
                if replied and replied in self._self_ids:
                    is_reply_to_bot = True
                elif replied:
                    has_reply_to_other = True
                summary.append((stype, dict(data)))
            # ---- 以下均为 OB12 规范未定义的段（[UNKNOWN]：实现以 OB11 词汇扩展，同形收纳不丢失） ----
            elif stype == "record":
                rec = _normalize_record_segment(data)
                rec["kind"] = "record"                              # OB11 语音段；OB12 拆成 voice/audio
                records.append(rec)
                summary.append((stype, dict(data)))
            elif stype == "face":
                faces.append({"kind": "face", "face_id": str(data.get("id") or ""),
                              "result_id": str(data.get("resultId") or ""),
                              "chain_count": data.get("chainCount")})
                summary.append((stype, dict(data)))
            elif stype == "mface":
                faces.append(_normalize_market_face(data))
                summary.append((stype, dict(data)))
            elif stype in ("poke", "shake"):
                pokes.append({"poke_type": "shake" if stype == "shake" else str(data.get("type") or ""),
                              "poke_id": str(data.get("id") or ""), "target": None})
                summary.append((stype, dict(data)))
            elif stype == "xml":
                xmls.append(_normalize_xml_segment(data))
                summary.append((stype, dict(data)))
            elif stype in ("json", "miniapp"):
                payload = _parse_json_payload(data)
                app = _json_app(payload)
                json_cards.append({
                    "app": app,
                    "is_forward_card": app == "com.tencent.multimsg",
                    "payload": payload if isinstance(payload, (dict, str)) else str(payload),
                })
                summary.append((stype, dict(data)))
            elif stype in ("forward", "node"):
                # OB11 forward 只有 id；node 是合并转发节点（带 title/内联内容）
                fwd = {"id": str(data.get("id") or ""),
                       "inline": bool(data.get("messages") or data.get("content"))}
                if stype == "node":
                    fwd["title"] = str(data.get("nickname") or "")
                forwards.append(fwd)
                summary.append((stype, dict(data)))
            elif stype == "markdown":
                # OB11 侧行为对齐：markdown 是文本，并入 text 避免丢用户可见内容
                _add_text(text_parts, data.get("content"))
                summary.append((stype, dict(data)))
            elif stype:
                # 标准未定义且无同形载体（含标准段 location：Flowerie 模型无载体，见 research §5）
                summary.append((stype, dict(data)))
        ev.text = "".join(text_parts).strip()
        ev.mentions = mentions
        ev.images = images
        ev.image_files = image_files
        ev.is_reply_to_bot = is_reply_to_bot
        ev.has_reply_to_other = has_reply_to_other
        ev.has_at_others = has_at_others
        ev.faces = faces
        ev.records = records
        ev.videos = videos
        ev.files = files
        ev.pokes = pokes
        ev.xmls = xmls
        ev.json_cards = json_cards
        ev.forwards = forwards
        ev.segments_summary = summary


def normalize_action_response(raw: Dict[str, Any]) -> Dict[str, Any]:
    """v12 动作响应 → Flowerie 统一 ok/data/error（兼容本模块历史 API）。

    实现在 src/adapters/onebot12_actions.py::normalize_response（返回精简三键）；
    本函数在其上补 retcode/echo，保持旧调用方（tests/contract）不破坏。

    [DOC] action-response.md：{status(ok|failed), retcode, data, message, echo?}；
    retcode 0 成功，1xxxx/2xxxx/3xxxx 分别为请求/处理器/执行错误。
    """
    base = normalize_response(raw)
    raw = dict(raw) if isinstance(raw, dict) else {}
    base["retcode"] = raw.get("retcode")
    base["echo"] = raw.get("echo")
    return base
