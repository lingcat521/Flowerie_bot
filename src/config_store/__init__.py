"""类型化配置库（design.md §2）：取代大部分 .env 编辑的配置存取底座。

对外 re-export：
- ConfigStore / ConfigConflictError / EnvManagedError：存储与写冲突、env_managed 保护
- ConfigKey / BUILTIN_KEYS / ENV_MANAGED_KEYS / validate_value / normalize_value：键注册与校验
- resolve / effective_report / scope_label：作用域继承解析
"""

from __future__ import annotations

from .resolution import effective_report, resolve, scope_label
from .schema import (
    ALL_REGISTERED_KEYS,
    BUILTIN_KEY_MAP,
    BUILTIN_KEYS,
    ENV_MANAGED_KEYS,
    MODE_IMMEDIATE,
    MODE_RECONNECT,
    MODE_RESTART,
    SCOPE_ACCOUNT,
    SCOPE_CONVERSATION,
    SCOPE_GLOBAL,
    SCOPE_PLATFORM,
    SOURCE_BUILTIN,
    SOURCE_ENV_MANAGED,
    ConfigKey,
    normalize_value,
    validate_value,
)
from .store import REDACTED, ConfigConflictError, ConfigStore, EnvManagedError

__all__ = [
    "ConfigStore",
    "ConfigConflictError",
    "EnvManagedError",
    "ConfigKey",
    "BUILTIN_KEYS",
    "ENV_MANAGED_KEYS",
    "ALL_REGISTERED_KEYS",
    "BUILTIN_KEY_MAP",
    "normalize_value",
    "validate_value",
    "resolve",
    "effective_report",
    "scope_label",
    "REDACTED",
    "SCOPE_GLOBAL",
    "SCOPE_PLATFORM",
    "SCOPE_ACCOUNT",
    "SCOPE_CONVERSATION",
    "SOURCE_BUILTIN",
    "SOURCE_ENV_MANAGED",
    "MODE_IMMEDIATE",
    "MODE_RECONNECT",
    "MODE_RESTART",
]
