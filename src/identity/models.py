"""身份模型：软件（Platform）/账号（Account）/连接（Connection）/绑定（Binding）。

契约源：docs/3.0/design.md §1（字段名与契约严格一致，不得擅自增删字段）。

设计要点：
- 外部 ID 一律**不透明字符串**：保留前导零、超长数字、非数字 ID（[DOC] design.md §1）。
  因此严禁用 int 存外部 ID；`as_int()` 仅服务 QQ 兼容视图的只读换算。
- 四类记录各自独立标识：account_id 全库唯一、永不复用（[DOC]）。
- 所有 dataclass 都是 frozen：记录是不可变值对象，变更走仓库换新实例。
- 非法输入容错：`validate_external_id` 返回 bool 并记日志，不抛异常打断主流程。
"""
import logging
import re
import secrets
from dataclasses import dataclass, field
from typing import Optional

logger = logging.getLogger(__name__)

# ID 前缀与生成（[DOC] design.md §1："acc_"/"conn_"/"bind_" + 8 位 hex，小写）
_ACCOUNT_ID_PREFIX = "acc_"
_CONNECTION_ID_PREFIX = "conn_"
_BINDING_ID_PREFIX = "bind_"
_ID_HEX_BYTES = 4  # token_hex(4) -> 8 位 hex

# 外部 ID 允许字符集（[DOC] design.md §1）：字母数字 + _ . - @ : +，长度 1..128
_EXTERNAL_ID_PATTERN = re.compile(r"[A-Za-z0-9_.\-@:+]{1,128}")


def new_account_id() -> str:
    """生成全库唯一的账号本地 ID："acc_" + 8 位 hex（secrets，小写）。[CODE]"""
    return f"{_ACCOUNT_ID_PREFIX}{secrets.token_hex(_ID_HEX_BYTES)}"


def new_connection_id() -> str:
    """生成连接 ID："conn_" + 8 位 hex（secrets，小写）。[CODE]"""
    return f"{_CONNECTION_ID_PREFIX}{secrets.token_hex(_ID_HEX_BYTES)}"


def new_binding_id() -> str:
    """生成绑定 ID："bind_" + 8 位 hex（secrets，小写）。[CODE]"""
    return f"{_BINDING_ID_PREFIX}{secrets.token_hex(_ID_HEX_BYTES)}"


def validate_external_id(value) -> bool:
    """校验外部 ID：允许 ``[A-Za-z0-9_.\\-@:+]{1,128}``，其余拒绝并记日志（不抛异常）。

    非字符串 / 空串 / 超长 / 含非法字符一律返回 False。[CODE]
    """
    if not isinstance(value, str):
        logger.warning("validate_external_id: 非字符串外部 ID（type=%s），拒绝", type(value).__name__)
        return False
    if len(value) <= 128 and _EXTERNAL_ID_PATTERN.fullmatch(value):
        return True
    logger.warning("validate_external_id: 非法外部 ID（长度=%s，前 16 字符=%r），拒绝",
                   len(value), value[:16])
    return False


def as_int(value) -> Optional[int]:
    """兼容取值：能转 int 才转，否则返回 None（仅服务 QQ 兼容视图的只读换算）。[CODE]

    保留前导零的超长数字 ID 在外部协议侧仍按字符串处理，此函数不改变存储语义。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


@dataclass(frozen=True)
class PlatformRecord:
    """软件记录（platform_id 为业务键，可被 upsert 覆盖展示信息）。"""

    platform_id: str  # "qq" | "wechat" | "instagram" | "feishu" | "x" | 自定义（小写字母数字_-，≤32）
    display_name: str  # "微信"
    icon: str = ""  # emoji 或图标名
    kind: str = "onebot"  # "onebot"（走 OneBot 协议族）| "x"（官方 API）| "custom"
    built_in: bool = False  # qq/wechat/instagram/feishu/x 为内置软件名，可被管理员禁用但不可删


@dataclass(frozen=True)
class AccountRecord:
    """账号记录：一个软件下的一个账号实例（account_id 为稳定本地 ID）。"""

    account_id: str  # "acc_" + 8 位 hex，全库唯一，永不复用
    platform_id: str
    display_name: str  # "工作微信"
    account_type: str = ""  # 软件内账号类型：wechat="personal"|"official"|"enterprise"；其余默认 ""
    status: str = "active"  # active | disabled | unclaimed（迁移中无法确定归属的数据归此账号）
    note: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0


@dataclass(frozen=True)
class ConnectionRecord:
    """连接记录：一个协议端接入通道（连接参数走 config_store，不在此列）。"""

    connection_id: str  # "conn_" + 8 位 hex
    transport: str  # "forward_ws" | "reverse_ws" | "http_webhook" | "http_poll"
    protocol: str  # "onebot11" | "onebot12" | "milky" | "x_api"
    impl_hint: str = ""  # 管理员手填或探测出的实现名（napcat/onebots/comwechat...）
    label: str = ""  # "公司反向 WS"
    status: str = "offline"  # offline | connecting | online | degraded | disabled
    created_at: float = 0.0
    updated_at: float = 0.0


@dataclass(frozen=True)
class AccountBinding:
    """账号绑定：把一个账号挂到一个连接上，并记录网关上报的账号身份。"""

    binding_id: str  # "bind_" + 8 位 hex
    account_id: str
    connection_id: str
    role: str = "both"  # "event"（只接事件）| "action"（只发动作）| "both"
    self_identity: dict = field(default_factory=dict)
    # 网关上报的账号身份：{"platform": "qq", "user_id": "12345"} 等；
    # 一个端点承载多账号时，按事件里的 self 显式映射到本地账号
    # （OB12 self.platform/self.user_id；OB11 get_login_info）。[DOC] design.md §1
