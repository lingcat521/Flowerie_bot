"""运行时组合根助手（3.0 阶段二）。

按账号装配运行时（``AccountRuntimeAssembler``）的入口包：把身份仓库、配置库、
凭据库、统一连接管理与账号作用域运行时（design.md §6）接线成「每账号一份」的
``AccountRuntime``，供 ``main.py`` 组合根以极少调用驱动多账号分流（design.md §9）。

本包**只提供装配模块**，不改任何既有文件；QQ 单账号既有链路保持不变（§0 增量式）。
"""
from src.runtime.account_assembly import (
    STATUS_ASSEMBLED,
    STATUS_FAILED,
    STATUS_SKIPPED_REVERSE_WS,
    STATUS_SKIPPED_UNSUPPORTED,
    AccountRuntime,
    AccountRuntimeAssembler,
    AccountScopeSender,
    make_account_parser,
    router_event_handler,
    stringify_event_ids,
)

__all__ = [
    "STATUS_ASSEMBLED",
    "STATUS_FAILED",
    "STATUS_SKIPPED_REVERSE_WS",
    "STATUS_SKIPPED_UNSUPPORTED",
    "AccountRuntime",
    "AccountRuntimeAssembler",
    "AccountScopeSender",
    "make_account_parser",
    "router_event_handler",
    "stringify_event_ids",
]
