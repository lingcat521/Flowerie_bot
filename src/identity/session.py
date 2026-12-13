"""会话键（SessionKey）：所有下游状态（上下文/冷却/记忆/人格绑定）的定位键。

契约源：docs/3.0/design.md §1。

设计要点：
- composite() 是唯一字典键：``f"{account_id}|{conversation_type}|{external_id}|{scope_extra}"``。
  account_id / conversation_type / external_id 三者由模型层保证不含 "|"，因此
  from_composite() 用 maxsplit=3 反解析可完整保留含 "|" 的 scope_extra。[CODE]
- conversation_type 是内部枚举语义，非法值在构造期直接拒绝（ValueError）：
  这是程序员错误而非外部输入；外部输入路径应先自行校验再构造。[INFERENCE]
"""
import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# 合法会话类型（[DOC] design.md §1）
CONVERSATION_TYPES = frozenset({"group", "private", "channel", "temp"})

_SEPARATOR = "|"


@dataclass(frozen=True)
class SessionKey:
    account_id: str
    conversation_type: str  # "group" | "private" | "channel" | "temp"
    external_id: str  # 不透明的外部会话 ID（群号/用户号/频道号）
    scope_extra: str = ""  # 可选 "tenant/channel/topic" 归一化串

    def __post_init__(self) -> None:
        for value in (self.account_id, self.external_id):
            if not isinstance(value, str) or not value or _SEPARATOR in value:
                raise ValueError("SessionKey identity components must be nonempty strings without separators")
        if not isinstance(self.scope_extra, str):
            raise ValueError("SessionKey scope_extra must be a string")
        if self.conversation_type not in CONVERSATION_TYPES:
            logger.error("SessionKey: 非法 conversation_type=%r（合法集合=%s）",
                         self.conversation_type, sorted(CONVERSATION_TYPES))
            raise ValueError(
                f"非法 conversation_type: {self.conversation_type!r}，"
                f"合法值 {sorted(CONVERSATION_TYPES)}"
            )

    def composite(self) -> str:
        """唯一字典键：f"{account_id}|{conversation_type}|{external_id}|{scope_extra}"。[CODE]"""
        return f"{self.account_id}{_SEPARATOR}{self.conversation_type}{_SEPARATOR}" \
               f"{self.external_id}{_SEPARATOR}{self.scope_extra}"

    @classmethod
    def from_composite(cls, composite: str) -> "SessionKey":
        """反解析 composite() 的输出；格式不符抛 ValueError（不静默吞错）。[CODE]"""
        parts = composite.split(_SEPARATOR, 3)
        if len(parts) != 4:
            raise ValueError(f"非法 SessionKey composite（期望 4 段，实际 {len(parts)}）: {composite!r}")
        account_id, conversation_type, external_id, scope_extra = parts
        return cls(
            account_id=account_id,
            conversation_type=conversation_type,
            external_id=external_id,
            scope_extra=scope_extra,
        )
