"""QQ 兼容视图：把 v1/v2 的数字 QQ 语义映射到 3.0 默认账号的作用域。

契约源：docs/3.0/design.md §1（会话键 / 外部 ID 不透明）+ §6（账号作用域运行时）。

用途（[DOC] design.md §1「插件如何感知平台」：外部 ID 一律不透明字符串，
``as_int()`` 兼容取值只服务 QQ 兼容视图）：
- 依赖**数字 QQ 号**（``int`` 群号 / 用户号）、**群禁言**、**QQ 空间**等 QQ 专属
  语义的旧插件，经此视图运行在 3.0 的「默认 QQ 账号」作用域上，无感迁移；
- 阶段二组合根为迁移产生的隐式默认 QQ 账号装配 AccountScope，旧插件路径
  （message_router 单账号链路）保持不变（[DOC] §0「增量式」）。

注意：本视图只做**键的换算**（数字 ID ↔ SessionKey.external_id 字符串），
不做任何协议行为翻译；OneBot 动作（群禁言等）由适配层一如既往处理。
"""
from typing import Optional

from src.identity.models import as_int
from src.identity.session import CONVERSATION_TYPES, SessionKey

QQ_COMPAT_PLATFORM = "qq"  # 内置软件名（[DOC] design.md §1 PlatformRecord：可禁用不可删）


def legacy_session_key(account_id: str, group_id: int | str, *,
                       conversation_type: str = "group") -> SessionKey:
    """数字群号/用户号 → 默认 QQ 账号作用域的 SessionKey。

    - ``group_id`` 为 int 或数字串：一律 ``external_id=str(group_id)``（不透明字符串，
      保留前导零语义由字符串侧承载，[DOC] design.md §1）；
    - ``conversation_type``：默认 "group"；私聊场景传 "private"（此时 group_id
      为对方 QQ 号）。非法值由 SessionKey 构造期拒绝（程序员错误，非外部输入）。
    """
    if conversation_type not in CONVERSATION_TYPES:
        raise ValueError(
            f"非法 conversation_type: {conversation_type!r}，合法值 {sorted(CONVERSATION_TYPES)}"
        )
    return SessionKey(
        account_id=account_id,
        conversation_type=conversation_type,
        external_id=str(group_id),
    )


def as_qq_int(value) -> Optional[int]:
    """能转 int 才转，否则 None（供 v1 数字 QQ 插件兼容视图的只读换算）。

    语义与 ``src.identity.models.as_int`` 完全一致（bool 一律拒绝，避免
    ``True`` 被当成 QQ 号 1）；外部 ID 的**存储语义不变**——仍是字符串，
    本函数只服务旧插件读侧（如 ``int`` 比较的兼容判断）。
    """
    return as_int(value)
