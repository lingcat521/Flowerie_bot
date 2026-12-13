"""X API v2 限流器（design.md §5）：按「账号 + 端点」记录剩余额度与重置时间，429 按响应窗口暂停。

- ``update(account_id, endpoint, headers)``：从响应头 ``x-rate-limit-remaining`` / ``x-rate-limit-reset``
  解析并记录；这两个头是 X 所有 v2 端点统一返回的配额描述。
- ``is_paused``：窗口内（或额度耗尽且未到 reset 时间）返回 True，调用方应停止打该端点。
- ``pause_on_429``：收到 429 时按响应头里的 ``x-rate-limit-reset``（epoch 秒）暂停到该时刻；
  缺失时退回一个保守的最小窗口（60s），绝不自作主张清零或绕过。
- ``snapshot()``：供 UI 面板展示用量（剩余 / 重置时间 / 是否暂停）。

纯内存、无外部依赖；时钟通过构造参数注入（测试可传可控时钟）。不做真网络。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from src.utils.logging_setup import get_logger

logger = get_logger(__name__)

#: 响应头里 X 统一返回的配额字段（httpx 头大小写不敏感，统一小写读取）。
HEADER_REMAINING = "x-rate-limit-remaining"
HEADER_RESET = "x-rate-limit-reset"

#: 429 响应缺 reset 头时的保守回退窗口（秒）。
DEFAULT_429_BACKOFF = 60.0

#: 解析不到头时的兜底值。
_UNKNOWN_REMAINING = -1


@dataclass
class RateEntry:
    """单个（账号, 端点）的配额视图。"""

    remaining: int = _UNKNOWN_REMAINING  # -1 = 未知
    reset_at: float = 0.0  # epoch 秒；0 = 未知
    paused_until: float = 0.0  # epoch 秒；0 = 未暂停

    def deadline(self) -> float:
        return max(self.paused_until, self.reset_at if self.remaining == 0 else 0.0)

    def to_view(self, now: float) -> dict[str, Any]:
        deadline = self.deadline()
        return {
            "remaining": self.remaining,
            "reset_at": self.reset_at,
            "paused": deadline > now,
            "paused_until": deadline if deadline > now else None,
        }


class XRateLimiter:
    """按账号 + 端点跟踪 X API 配额；``pause`` 是本地节制，不是对 X 的任何绕过。"""

    def __init__(self, *, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._entries: dict[tuple[str, str], RateEntry] = {}

    def _key(self, account_id: str, endpoint: str) -> tuple[str, str]:
        return (account_id, endpoint)

    def update(self, account_id: str, endpoint: str, headers: Any) -> None:
        """从响应头更新配额记录。``headers`` 是类映射（``httpx.Headers`` 或 dict）。"""
        if headers is None:
            return
        entry = self._entries.setdefault(self._key(account_id, endpoint), RateEntry())
        remaining = _parse_int(headers.get(HEADER_REMAINING))
        reset_at = _parse_reset(headers.get(HEADER_RESET))
        if remaining is not None:
            entry.remaining = remaining
        if reset_at is not None:
            entry.reset_at = reset_at

    def is_paused(self, account_id: str, endpoint: str) -> bool:
        """该账号的该端点当前是否应停止请求（暂停窗口未过，或额度为 0 且 reset 未到）。"""
        entry = self._entries.get(self._key(account_id, endpoint))
        return entry is not None and entry.deadline() > self._clock()

    def pause(self, account_id: str, endpoint: str, until: float) -> None:
        """显式暂停到 ``until``（epoch 秒）。早于当前时间的值会被钳到「现在 + 1s」，避免立即失效。"""
        now = self._clock()
        until = max(float(until), now + 1.0)
        entry = self._entries.setdefault(self._key(account_id, endpoint), RateEntry())
        entry.paused_until = max(entry.paused_until, until)
        logger.info("账号 %s 端点 %s 暂停至 %s", account_id, endpoint, entry.deadline())

    def pause_on_429(self, account_id: str, endpoint: str, headers: Any) -> float:
        """收到 429 时按响应头 ``x-rate-limit-reset``（epoch 秒）暂停；缺失头则回退到 60s。返回暂停到的时间。"""
        now = self._clock()
        reset_at = _parse_reset(headers.get(HEADER_RESET)) if headers is not None else None
        until = float(reset_at) if reset_at is not None and reset_at > now else now + DEFAULT_429_BACKOFF
        self.pause(account_id, endpoint, until)
        return self._entries[self._key(account_id, endpoint)].deadline()

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """供 UI 展示的用量快照：``{account_id|endpoint: {remaining, reset_at, paused, paused_until}}``。"""
        now = self._clock()
        return {f"{aid}|{endpoint}": entry.to_view(now) for (aid, endpoint), entry in self._entries.items()}


def _parse_int(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _parse_reset(value: Any) -> float | None:
    try:
        epoch = float(value)
        # Only accept timestamps that the clock and diagnostics can represent.
        datetime.fromtimestamp(epoch, timezone.utc)
        return epoch
    except (ValueError, TypeError, OverflowError, OSError):
        return None
