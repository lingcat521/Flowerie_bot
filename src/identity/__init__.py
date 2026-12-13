"""身份模型（3.0 阶段一）：软件/账号/连接/绑定 + 会话键。

契约源：docs/3.0/design.md §1。
"""
from src.identity.models import (
    AccountBinding,
    AccountRecord,
    ConnectionRecord,
    PlatformRecord,
    as_int,
    new_account_id,
    new_binding_id,
    new_connection_id,
    validate_external_id,
)
from src.identity.session import CONVERSATION_TYPES, SessionKey

__all__ = [
    "AccountBinding",
    "AccountRecord",
    "ConnectionRecord",
    "PlatformRecord",
    "SessionKey",
    "CONVERSATION_TYPES",
    "as_int",
    "new_account_id",
    "new_binding_id",
    "new_connection_id",
    "validate_external_id",
]
