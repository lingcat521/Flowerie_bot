"""应用冻结状态机与在途计数（§6.4 第 2 条「准备切换」的并发底座）。

> 「只暂停受影响应用的新请求，让在途调用结束或超时，随后冻结旧实例的宿主写入。」

冻结标记与在途计数由 ``AppFreezeState`` 持有，引擎与外部装配层共享同一实例：
``freeze_writes`` / ``unfreeze`` 由外部装配层在适当时机调用，``inflight`` /
``await_inflight`` 让在途调用可被等待。纯内存状态（进程级），重启后按已提交的
活动记录重新装配（§6.4 第 3 条）。
"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Callable, Iterator

__all__ = ["AppFreezeState"]


class AppFreezeState:
    """按 app_id 记录冻结标记与在途调用计数，线程安全。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._state: dict[str, dict] = {}

    def freeze(self, app_id: str) -> None:
        """冻结该应用的宿主写入。"""
        with self._cond:
            state = self._state.setdefault(app_id, {"frozen": False, "inflight": 0})
            state["frozen"] = True

    def unfreeze(self, app_id: str) -> None:
        """解除冻结并唤醒所有等待在途归零的调用方。"""
        with self._cond:
            state = self._state.get(app_id)
            if state is not None:
                state["frozen"] = False
            self._cond.notify_all()

    def is_frozen(self, app_id: str) -> bool:
        with self._lock:
            return bool(self._state.get(app_id, {}).get("frozen"))

    def count(self, app_id: str) -> int:
        with self._lock:
            return int(self._state.get(app_id, {}).get("inflight", 0))

    @contextmanager
    def inflight(self, app_id: str) -> Iterator[None]:
        """在途请求记账：宿主处理请求时进入，结束时退出。"""
        with self._cond:
            state = self._state.setdefault(app_id, {"frozen": False, "inflight": 0})
            state["inflight"] += 1
        try:
            yield
        finally:
            with self._cond:
                state = self._state.get(app_id)
                if state is not None:
                    state["inflight"] = max(0, state["inflight"] - 1)
                self._cond.notify_all()

    def await_inflight(self, app_id: str, timeout: float, clock: Callable[[], float]) -> bool:
        """等待在途调用结束（返回 True）或超时（返回 False）。"""
        deadline = clock() + timeout
        with self._cond:
            while True:
                if self.count(app_id) <= 0:
                    return True
                remaining = deadline - clock()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=remaining)
