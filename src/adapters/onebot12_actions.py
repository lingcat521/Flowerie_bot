"""OneBot 12 动作序列化器 + 响应归一化（状态：NOT_REAL_DEVICE_VALIDATED —— 规格级映射，无实机联调）。

把 Flowerie 内部发送/查询动作序列化成 OB12 动作帧（``{"action", "params", "echo?", "self?"}``），
并把实现返回的响应信封归一化成 Flowerie 统一的 ``{"ok", "data", "error"}``。

证据（[DOC] 官方规范 botuniverse/onebot，specs/ 根目录，逐页核对）：
- connect/data-protocol/action-request.md：{action, params, echo?, self?}；动作名如 send_message；
  多账号共享连接时非元动作应带 self；未带 self 可返回 10101 Who Am I，self 不存在返回 10102 Unknown Self。
- connect/data-protocol/action-response.md：{status(ok|failed), retcode(int64), data, message, echo?}；
  retcode 分段：0 成功 / 1xxxx 请求错误 / 2xxxx 处理器错误 / 3xxxx 执行错误 / 4xxxx-5xxxx 保留。
- interface/message/actions.md：**只有** send_message 与 delete_message 两个动作。
- interface/user/actions.md：get_self_info / get_user_info / get_friend_list。
- interface/group/actions.md：get_group_info / get_group_list / get_group_member_info /
  get_group_member_list / set_group_name / leave_group。
- interface/file/actions.md：upload_file / upload_file_fragmented / get_file / get_file_fragmented。
- interface/meta/actions.md：get_latest_events / get_supported_actions / get_status / get_version。

## ID 全部字符串（§1）
所有动作参数里的 ID（group_id / user_id / message_id / file_id …）一律 str：保留前导零、
超长数字与非数字 ID。本模块**不提供** int 入参的隐式转换——调用方必须传不透明字符串。

## 标准动作 vs 扩展 vs 不支持（绝不 FAKE PASS）
- STANDARD_ACTIONS：规范逐页核实存在的动作（[DOC]），序列化器为每个提供方法。
- EXTENSION_ACTIONS：规范未定义、但 Flowerie 内部需要序列化的动作（[UNKNOWN]）。
  目前仅 get_message（读取单条消息）：标准**没有**该动作，发送前应先用 get_supported_actions
  探测实现是否扩展支持；本序列化器照常产出帧，但不得登记为 SUPPORTED。
- UNSUPPORTED_ACTIONS：OB11/Flowerie 既有端点中**规范明确不存在**的（[DOC]，附证据与原因），
  序列化器不提供对应方法；上层应据此给出「不支持」错误，而不是静默发一个实现必然 10002 的请求。
"""
from typing import Any, Dict, List, Optional

# 帧里 self 对象的键名（[DOC] basic-types：self = {platform, user_id}）
SELF_PLATFORM = "platform"
SELF_USER_ID = "user_id"

# 元动作（[DOC] action-request.md：元动作请求不需要 self）：interface/meta/actions.md 四个
_META_ACTIONS = frozenset({"get_latest_events", "get_supported_actions", "get_status", "get_version"})

# ---------- 标准动作登记（[DOC] 逐页核实） ----------
# action → {"params": 该动作的请求参数字段, "doc": 规范页}
STANDARD_ACTIONS: Dict[str, Dict[str, Any]] = {
    # 消息接口（interface/message/actions.md）
    "send_message": {"params": ("detail_type", "user_id", "group_id", "guild_id", "channel_id", "message"),
                     "doc": "interface/message/actions.md"},
    "delete_message": {"params": ("message_id",), "doc": "interface/message/actions.md"},
    # 用户接口（interface/user/actions.md）
    "get_self_info": {"params": (), "doc": "interface/user/actions.md"},
    "get_user_info": {"params": ("user_id",), "doc": "interface/user/actions.md"},
    "get_friend_list": {"params": (), "doc": "interface/user/actions.md"},
    # 群组接口（interface/group/actions.md）
    "get_group_info": {"params": ("group_id",), "doc": "interface/group/actions.md"},
    "get_group_list": {"params": (), "doc": "interface/group/actions.md"},
    "get_group_member_info": {"params": ("group_id", "user_id"), "doc": "interface/group/actions.md"},
    "get_group_member_list": {"params": ("group_id",), "doc": "interface/group/actions.md"},
    "set_group_name": {"params": ("group_id", "group_name"), "doc": "interface/group/actions.md"},
    "leave_group": {"params": ("group_id",), "doc": "interface/group/actions.md"},
    # 文件接口（interface/file/actions.md）
    "get_file": {"params": ("file_id", "type"), "doc": "interface/file/actions.md"},
    "upload_file": {"params": ("type", "name", "url", "headers", "path", "data", "sha256"),
                    "doc": "interface/file/actions.md"},
    # 元接口（interface/meta/actions.md）
    "get_latest_events": {"params": ("limit", "timeout"), "doc": "interface/meta/actions.md"},
    "get_supported_actions": {"params": (), "doc": "interface/meta/actions.md"},
    "get_status": {"params": (), "doc": "interface/meta/actions.md"},
    "get_version": {"params": (), "doc": "interface/meta/actions.md"},
}

# ---------- 扩展动作（[UNKNOWN]：规范未定义，序列化需如实标注） ----------
EXTENSION_ACTIONS: Dict[str, str] = {
    "get_message": "标准消息接口只定义 send_message/delete_message [DOC] message/actions.md；"
                   "读取单条消息无标准动作，实现可能自行扩展（用 get_supported_actions 探测）",
}

# ---------- 不支持清单（[DOC]：OB11/Flowerie 端点在 OB12 规范中不存在） ----------
# internal_action → 不支持原因（含规范证据）。序列化器**不**为这些提供方法。
UNSUPPORTED_ACTIONS: Dict[str, str] = {
    "get_msg": "标准无读取单条消息动作（见 EXTENSION_ACTIONS['get_message']）[DOC] message/actions.md",
    "get_group_msg_history": "无历史消息动作；get_latest_events 是元动作、语义为拉最新事件，不等价于群历史消息 "
                             "[DOC] message/actions.md + meta/actions.md",
    "set_group_ban": "群组动作只有 get_group_info/get_group_list/get_group_member_info/"
                     "get_group_member_list/set_group_name/leave_group —— 无禁言 [DOC] group/actions.md",
    "set_group_whole_ban": "同上：无全员禁言 [DOC] group/actions.md",
    "set_group_kick": "无踢人动作（leave_group 仅自身退群）[DOC] group/actions.md",
    "set_group_admin": "无设置管理员 [DOC] group/actions.md",
    "set_group_card": "无设置群名片 [DOC] group/actions.md",
    "set_group_special_title": "无设置群头衔 [DOC] group/actions.md",
    "send_group_notice": "无群公告动作 [DOC] group/actions.md",
    "get_group_notice": "无群公告动作 [DOC] group/actions.md",
    "set_friend_add_request": "无好友请求处理动作（规范亦未定义任何请求事件）[DOC] user/actions.md",
    "set_group_add_request": "无加群请求处理动作（规范亦未定义任何请求事件）[DOC] user/actions.md",
    "send_poke": "标准段集合（text/mention/mention_all/image/voice/audio/video/file/location/reply）"
                 "无 poke [DOC] message/segments.md",
    "set_react": "无表情回应段或动作 [DOC] message/segments.md + message/actions.md",
    "set_essence_msg": "无精华消息动作 [DOC] group/actions.md",
    "delete_essence_msg": "无精华消息动作 [DOC] group/actions.md",
    "get_group_root_files": "文件接口只有 upload_file/get_file（含分片）—— 无群文件树 [DOC] file/actions.md",
    "get_group_files_by_folder": "同上：无按目录列群文件 [DOC] file/actions.md",
    "get_group_file_url": "无群文件 URL 动作；get_file(type=url) 是其资源读取的规范替代 "
                          "[DOC] file/actions.md",
    "get_online_clients": "无在线设备动作 [DOC] user/actions.md + meta/actions.md",
    "get_cookies": "无 Cookies 动作 [DOC] user/actions.md + meta/actions.md",
    "get_csrf_token": "无 CSRF token 动作 [DOC] user/actions.md + meta/actions.md",
    "set_qq_profile": "无设置资料动作 [DOC] user/actions.md",
}


def unsupported_reason(action: str) -> Optional[str]:
    """查一个内部动作在 OB12 是否不支持；不支持则返回原因（含 [DOC] 证据），否则 None。"""
    return UNSUPPORTED_ACTIONS.get(action)


def normalize_response(frame: Any) -> Dict[str, Any]:
    """OB12 动作响应 → Flowerie 统一回执 ``{"ok": bool, "data": Any, "error": Optional[str]}``。

    [DOC] action-response.md：status 必须是 ok/failed，retcode 为 int64（0=成功），
    message 是失败时的人类可读信息；缺 status/retcode 即**不是有效响应**（按失败处理，不抛异常）。

    - 成功：status == "ok" 且 retcode == 0（容错：缺 retcode 的 ok 也算成功，规范非法但不误伤）
    - 失败：error 优先取 message；没有 message 则退回 retcode 描述；再没有则说明信封非法
    """
    if not isinstance(frame, dict):
        return {"ok": False, "data": None,
                "error": "invalid action response: not an object (got %r)" % type(frame).__name__}
    status = str(frame.get("status") or "")
    retcode = frame.get("retcode")
    if status == "ok" and (retcode == 0 or retcode is None):
        return {"ok": True, "data": frame.get("data"), "error": None}
    message = str(frame.get("message") or "").strip()
    if message:
        error = message
    elif retcode is not None:
        error = "retcode=%s" % retcode
    elif status:
        error = "invalid action response: status=%s without retcode" % status
    else:
        error = "invalid action response: missing status/retcode"
    return {"ok": False, "data": frame.get("data"), "error": error}


class OneBot12ActionSerializer:
    """内部发送/查询动作 → OB12 动作帧（``{"action", "params", "echo?", "self?"}``）。

    - 构造参数 platform/user_id 是**本连接的机器人账号身份**：非元动作帧会带上 self
      ([DOC] action-request.md：多账号共享连接时必须带；未带可被 10101 Who Am I 拒绝）。
    - 所有 ID 参数一律 str；message 入参支持段数组或纯文本字符串（[DOC] message/type.md）。
    """

    def __init__(self, platform: str = "", user_id: str = ""):
        self._platform = str(platform or "")
        self._user_id = str(user_id or "")

    # ---------- 帧组装 ----------

    def frame(self, action: str, params: Dict[str, Any], echo: Optional[str] = None) -> Dict[str, Any]:
        """组装动作帧（params 只保留非 None 字段，避免发出 null 干扰实现）。"""
        if action not in STANDARD_ACTIONS and action not in EXTENSION_ACTIONS:
            # 序列化器只产出登记过的动作（未登记=未核对/不存在），不替调用方猜参数
            raise ValueError("unregistered OneBot 12 action: %r" % action)
        out: Dict[str, Any] = {"action": action, "params": {k: v for k, v in params.items() if v is not None}}
        if echo:
            out["echo"] = str(echo)
        # [DOC] action-request.md：元动作请求不需要 self（含了实现也可忽略）；
        # 其余动作在配置了身份时带上 self（多账号共享连接时必须）
        if (self._platform or self._user_id) and action not in _META_ACTIONS:
            out["self"] = {k: v for k, v in ((SELF_PLATFORM, self._platform), (SELF_USER_ID, self._user_id)) if v}
        return out

    # ---------- 消息接口（[DOC] interface/message/actions.md） ----------

    def send_message(self, detail_type: str, message: Any,
                     user_id: Optional[str] = None, group_id: Optional[str] = None,
                     guild_id: Optional[str] = None, channel_id: Optional[str] = None,
                     echo: Optional[str] = None) -> Dict[str, Any]:
        """发送消息（[DOC]：detail_type 与消息事件对应 —— private 配 user_id、group 配 group_id、
        channel 配 guild_id+channel_id；message 为段数组或字符串）。"""
        return self.frame("send_message", {
            "detail_type": str(detail_type or ""),
            "user_id": _id(user_id), "group_id": _id(group_id),
            "guild_id": _id(guild_id), "channel_id": _id(channel_id),
            "message": message,
        }, echo=echo)

    def send_group_message(self, group_id: str, message: Any, echo: Optional[str] = None) -> Dict[str, Any]:
        return self.send_message("group", message, group_id=group_id, echo=echo)

    def send_private_message(self, user_id: str, message: Any, echo: Optional[str] = None) -> Dict[str, Any]:
        return self.send_message("private", message, user_id=user_id, echo=echo)

    def delete_message(self, message_id: str, echo: Optional[str] = None) -> Dict[str, Any]:
        """撤回消息（[DOC]：参数只有 message_id，字符串）。"""
        return self.frame("delete_message", {"message_id": _id(message_id)}, echo=echo)

    def get_message(self, message_id: str, echo: Optional[str] = None) -> Dict[str, Any]:
        """读取单条消息（[UNKNOWN]：**标准未定义**，见 EXTENSION_ACTIONS；发给实现前应探测支持）。"""
        return self.frame("get_message", {"message_id": _id(message_id)}, echo=echo)

    # ---------- 群组接口（[DOC] interface/group/actions.md） ----------

    def get_group_info(self, group_id: str, echo: Optional[str] = None) -> Dict[str, Any]:
        return self.frame("get_group_info", {"group_id": _id(group_id)}, echo=echo)

    def get_group_list(self, echo: Optional[str] = None) -> Dict[str, Any]:
        return self.frame("get_group_list", {}, echo=echo)

    def get_group_member_info(self, group_id: str, user_id: str, echo: Optional[str] = None) -> Dict[str, Any]:
        return self.frame("get_group_member_info", {"group_id": _id(group_id), "user_id": _id(user_id)},
                          echo=echo)

    def get_group_member_list(self, group_id: str, echo: Optional[str] = None) -> Dict[str, Any]:
        return self.frame("get_group_member_list", {"group_id": _id(group_id)}, echo=echo)

    def set_group_name(self, group_id: str, group_name: str, echo: Optional[str] = None) -> Dict[str, Any]:
        return self.frame("set_group_name", {"group_id": _id(group_id), "group_name": str(group_name)},
                          echo=echo)

    def leave_group(self, group_id: str, echo: Optional[str] = None) -> Dict[str, Any]:
        return self.frame("leave_group", {"group_id": _id(group_id)}, echo=echo)

    # ---------- 用户接口（[DOC] interface/user/actions.md） ----------

    def get_self_info(self, echo: Optional[str] = None) -> Dict[str, Any]:
        return self.frame("get_self_info", {}, echo=echo)

    def get_user_info(self, user_id: str, echo: Optional[str] = None) -> Dict[str, Any]:
        return self.frame("get_user_info", {"user_id": _id(user_id)}, echo=echo)

    def get_friend_list(self, echo: Optional[str] = None) -> Dict[str, Any]:
        return self.frame("get_friend_list", {}, echo=echo)

    # ---------- 文件接口（[DOC] interface/file/actions.md：资源读取映射） ----------

    def get_file(self, file_id: str, obtain_type: str = "url", echo: Optional[str] = None) -> Dict[str, Any]:
        """获取文件（[DOC]：type ∈ url/path/data 或扩展方式；返回 name/url 或 path 或 data）。"""
        return self.frame("get_file", {"file_id": _id(file_id), "type": str(obtain_type or "url")},
                          echo=echo)

    def upload_file(self, name: str, *, url: Optional[str] = None, path: Optional[str] = None,
                    data: Optional[str] = None, headers: Optional[Dict[str, str]] = None,
                    sha256: Optional[str] = None, echo: Optional[str] = None) -> Dict[str, Any]:
        """上传文件（[DOC]：type ∈ url/path/data，name 必填；data 为 base64 字符串）。"""
        if url is not None:
            way, payload = "url", {"url": url}
        elif path is not None:
            way, payload = "path", {"path": path}
        elif data is not None:
            way, payload = "data", {"data": data}
        else:
            raise ValueError("upload_file 需要指定 url / path / data 之一 [DOC] file/actions.md")
        params: Dict[str, Any] = {"type": way, "name": str(name)}
        params.update(payload)
        if headers:
            params["headers"] = headers
        if sha256:
            params["sha256"] = str(sha256)
        return self.frame("upload_file", params, echo=echo)

    # ---------- 元接口（[DOC] interface/meta/actions.md） ----------

    def get_latest_events(self, limit: int = 0, timeout: int = 0,
                          echo: Optional[str] = None) -> Dict[str, Any]:
        return self.frame("get_latest_events", {"limit": int(limit), "timeout": int(timeout)}, echo=echo)

    def get_supported_actions(self, echo: Optional[str] = None) -> Dict[str, Any]:
        return self.frame("get_supported_actions", {}, echo=echo)

    def get_status(self, echo: Optional[str] = None) -> Dict[str, Any]:
        return self.frame("get_status", {}, echo=echo)

    def get_version(self, echo: Optional[str] = None) -> Dict[str, Any]:
        return self.frame("get_version", {}, echo=echo)

    # ---------- 段构建（发送侧：OB12 标准段） ----------


def build_segments(text: str = "", mentions: Optional[List[str]] = None,
                   reply_message_id: Optional[str] = None,
                   image_file_ids: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """从内部发送意图构建 OB12 段数组（只产标准段 [DOC] segments.md）。

    - reply/mention 段在 text 之前（与 OneBot 11 发送习惯一致；[DOC] segments.md 的 reply
      提示里也建议把回复触发的提及合并进 reply 段）；
    - image 只能用 file_id（标准段无 url 字段：先 upload_file 拿 file_id，或实现自行扩展）；
    - voice/audio/video/file 段的发送不在本助手覆盖范围（按需用同名的段构建函数）。
    """
    segments: List[Dict[str, Any]] = []
    if reply_message_id:
        segments.append(reply_segment(reply_message_id))
    for uid in mentions or []:
        segments.append(mention_segment(uid))
    if text:
        segments.append(text_segment(text))
    for fid in image_file_ids or []:
        segments.append(image_segment(fid))
    return segments


def text_segment(text: str) -> Dict[str, Any]:
    """标准文本段 [DOC] segments.md。"""
    return {"type": "text", "data": {"text": str(text)}}


def mention_segment(user_id: str) -> Dict[str, Any]:
    """标准提及段 [DOC] segments.md（v11 的 at{qq} → mention{user_id}）。"""
    return {"type": "mention", "data": {"user_id": _id(user_id)}}


def reply_segment(message_id: str) -> Dict[str, Any]:
    """标准回复段 [DOC] segments.md（只有 message_id；user_id 发送时可省略）。"""
    return {"type": "reply", "data": {"message_id": _id(message_id)}}


def image_segment(file_id: str) -> Dict[str, Any]:
    """标准图片段 [DOC] segments.md（以 file_id 引用资源）。"""
    return {"type": "image", "data": {"file_id": _id(file_id)}}


def voice_segment(file_id: str) -> Dict[str, Any]:
    """标准语音段 [DOC] segments.md（以 file_id 引用资源）。"""
    return {"type": "voice", "data": {"file_id": _id(file_id)}}


def _id(value: Any) -> Optional[str]:
    """动作参数 ID 取值：str 原样（前导零/超长/非数字 ID 一律保留）；None 保持 None（参数被过滤）。"""
    if value is None:
        return None
    return value if isinstance(value, str) else str(value)
