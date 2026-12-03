"""Flowerie 消息边界抽象（Phase 3：只定义契约，不实现 OneBot 细节）。

- InternalEvent：主流程业务事件（领域语义；禁止包含 post_type/sub_type/message_type）
- EventParser：OneBot raw dict → InternalEvent（机械转换的唯一位置）
- MessageSender：发送/查询出口契约（与现有 Sender 签名逐一一致——鸭子类型，
  Sender 隐式满足，无需实现类）

约束：
- Python 3.9 兼容（typing 旧式写法）
- 冻结业务层（人格/记忆/AI/MCP/知识库）不得 import 本模块读取 raw_data
"""
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol, Tuple


def to_int(value: Any) -> Optional[int]:
    """容错整数转换（Gate K/§33）：脏数据（"abc" / None / 对象）返回 None，绝不抛异常。

    QQ 号、群号、消息号在真实事件里可能被实现方写成字符串（v12 规范就是字符串），
    也可能出现脏数据；解析器统一经此转换，避免 int() 抛 ValueError 打断整个事件处理。
    """
    if value is None:
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def as_event_dict(raw: Any) -> Dict[str, Any]:
    """把任意输入安全地当作事件字典（Gate K/§33：畸形输入不得抛异常）。

    - dict  -> 浅拷贝（避免解析器改到调用方对象）
    - 其它（None / str / int / list / 自定义对象）-> 空字典
      （字符串曾被 dict() 当成键值对序列而抛 ValueError，这是本函数要堵的坑）
    """
    if isinstance(raw, dict):
        return dict(raw)
    return {}


@dataclass
class InternalEvent:
    """领域事件（按 Flowerie 真实消费方设计，不复制 OneBot Event）。"""

    event_id: str = ""                 # 稳定标识：kind:scope:group:actor:message_id:time
    kind: str = "unknown"              # message | notice | request | lifecycle
    scope: str = ""                    # group | private | ""（会话范围）
    scene: str = ""                    # 会话类型（归一化）：group | friend | temp | stranger
    context_group_id: Optional[int] = None  # 非群会话的上下文群（如 QQ 临时会话的来源群）
    group_id: Optional[int] = None
    actor_id: Optional[int] = None     # 触发者 QQ
    message_id: Optional[int] = None
    timestamp: Optional[int] = None    # 平台事件时间（秒）
    # 内容（解析后结构化；等价于 file_parser.extract_mention_and_text / 段扫描）
    text: str = ""                     # 纯文本（at/text 段拼合后 strip）
    mentions: List[str] = field(default_factory=list)   # @ 的 QQ 列表（含 all）
    images: List[str] = field(default_factory=list)     # 图片 url 列表（url 优先，file 兜底——兼容视图）
    image_files: List[str] = field(default_factory=list)  # 图片本地 file 路径（OneBot 标准字段，识别优先）
    reply_id: Optional[int] = None     # 引用消息 id
    notice_kind: str = ""              # poke / group_increase / group_upload / ...
    request_kind: str = ""             # friend / group（申请类事件，粗粒度；插件/SDK 既有契约）
    request_scene: str = ""            # 细粒度：friend | group_join | group_invited_join | group_invitation
    request_id: str = ""               # 处理请求的标识（OneBot flag / Milky notification_seq；无则空）
    request_uid: str = ""              # Milky initiator_uid（同意好友请求所需）；OneBot 规范无此字段
    request_filtered: bool = False     # Milky is_filtered（风险账户过滤）；OneBot 无
    comment: str = ""                  # 验证信息 / 申请附言
    lifecycle_kind: str = ""           # enable / disable / connect（生命周期事件）
    operator_id: Optional[int] = None  # 操作者（群管变动等）；缺省=actor_id
    target_id: Optional[int] = None    # 目标（poke 的被戳者等在边界提取）
    # ---- 3.0 账号作用域：事件归属的本地账号与网关上报的账号身份 ----
    # account_id：组合根在分发前按连接绑定填入（事件来源账号）；空 = 尚未接入多账号装配
    # self_identity：OB12 事件里的 self{platform,user_id}（OB11 由 get_login_info/连接级绑定补齐）
    account_id: str = ""
    self_identity: Dict[str, Any] = field(default_factory=dict)
    notice_file: Dict[str, Any] = field(default_factory=dict)  # 上传/通知文件对象（边界提取）
    # 派生语义（router/策略层直接使用）
    is_mentioned: bool = False         # @bot_qq 或 @all
    is_reply_to_bot: bool = False
    has_reply_to_other: bool = False
    has_at_others: bool = False
    # ---- 归一化段载体（证据见 docs/reference/message-model.md §3；Core 只读这些语义字段）----
    faces: List[Dict[str, Any]] = field(default_factory=list)     # QQ 表情 / 商城表情（kind 区分）
    pokes: List[Dict[str, Any]] = field(default_factory=list)     # 消息段形态的戳一戳（含 shake）
    files: List[Dict[str, Any]] = field(default_factory=list)     # 文件段（file_id/name/size/url/path）
    json_cards: List[Dict[str, Any]] = field(default_factory=list)  # JSON/Ark 卡片：app + 是否合并转发
    forwards: List[Dict[str, Any]] = field(default_factory=list)  # 合并转发段（id / 是否内联）
    # 引用消息（G4）：Milky 把被引消息的段数组**内联**给出，OneBot 只给 id
    reply_ref: Dict[str, Any] = field(default_factory=dict)       # 引用元信息：id/sender_id/sender_name/time
    reply_segments: List[dict] = field(default_factory=list)      # 内联被引段（原样，供上层按需再解析）
    reply_text: str = ""                                          # 内联被引段的纯文本摘要（Milky 有；OneBot 空）
    records: List[Dict[str, Any]] = field(default_factory=list)   # 语音段（G3）
    videos: List[Dict[str, Any]] = field(default_factory=list)    # 视频段（G3）
    xmls: List[Dict[str, Any]] = field(default_factory=list)      # XML 段（G3：保真保存，不解析）
    # 高级段摘要（合并转发/卡片等）：(kind, data)；data 为平台释义 dict（解析期使用）
    segments_summary: List[Tuple[str, dict]] = field(default_factory=list)
    # 原始消息段（浅拷贝的段数组，供 GroupMessage.message_array 兼容组装；
    # 业务如需按段处理请用 segments_summary/语义字段——不要把 OneBot JSON 读进业务）
    message_segments: List[dict] = field(default_factory=list)
    # 隔离保留：仅供 EventParser 内部/调试；业务层禁止读取（审查红线）
    raw_data: Dict[str, Any] = field(default_factory=dict, repr=False)


class EventParser(Protocol):
    """OneBot raw dict → InternalEvent（转换结果须与 message_router 现有行为等价）。"""

    def parse(self, raw: Dict[str, Any]) -> InternalEvent:
        ...


class MessageSender(Protocol):
    """发送/查询出口契约。

    签名、返回值与异常行为与 src/services/sender.Sender 保持完全一致
    （本 Protocol 仅为类型契约；Sender 无需任何修改即满足）。
    """

    async def send_group_message(self, group_id: int, message: str, retries: int = 2) -> bool: ...
    async def send_group_message_with_image(self, group_id: int, text: str, image_path: str,
                                            retries: int = 2) -> bool: ...
    async def send_private_message(self, user_id: int, message: str) -> bool: ...
    async def send_msg_raw(self, target: str, target_id: int, message,
                           reply_id=None, retries: int = 2) -> dict: ...
    async def delete_msg(self, message_id: int) -> bool: ...
    async def get_msg(self, message_id: int) -> dict: ...
    async def get_group_msg_history(self, group_id: int, count: int = 15) -> dict: ...
    async def get_group_member_info(self, group_id: int, user_id: int) -> dict: ...
    async def get_group_member_list(self, group_id: int) -> dict: ...
    async def set_group_ban(self, group_id: int, user_id: int, duration_seconds: int) -> bool: ...
    async def set_group_kick(self, group_id: int, user_id: int, reject_add: bool = False) -> bool: ...
    async def set_group_admin(self, group_id: int, user_id: int, enable: bool) -> bool: ...
    async def set_group_whole_ban(self, group_id: int, enable: bool) -> dict: ...
    async def set_group_name(self, group_id: int, name: str) -> dict: ...
    async def set_group_card(self, group_id: int, user_id: int, card: str) -> dict: ...
    async def set_group_special_title(self, group_id: int, user_id: int, title: str) -> dict: ...
    async def send_group_notice(self, group_id: int, content: str, image: str = "") -> dict: ...
    async def get_group_notice(self, group_id: int) -> dict: ...
    async def get_group_root_files(self, group_id: int) -> dict: ...
    async def get_group_files_by_folder(self, group_id: int, folder_id: str) -> dict: ...
    async def get_group_file_url(self, group_id: int, file_id: str, busid: int) -> dict: ...
    async def set_essence_msg(self, message_id: int) -> dict: ...
    async def delete_essence_msg(self, message_id: int) -> dict: ...
    async def set_friend_profile_like(self, user_id: int) -> dict: ...
    async def get_friend_list(self) -> dict: ...
    async def get_login_info(self) -> dict: ...
    async def get_online_clients(self) -> dict: ...
    async def set_qq_profile(self, nickname: str = "", signature: str = "") -> dict: ...
    async def get_group_config(self, group_id: int) -> dict: ...
    async def set_group_config(self, group_id: int, **kwargs) -> dict: ...
    async def get_group_res(self, group_id: int, res_type: str) -> dict: ...
    async def send_poke(self, group_id: int, user_id: int) -> dict: ...
    async def set_react(self, message_id: int, react_type: int) -> dict: ...
    async def set_friend_add_request(self, flag: str, approve: bool, remark: str = "") -> bool: ...
    async def set_group_add_request(self, flag: str, approve: bool, reason: str = "") -> bool: ...
