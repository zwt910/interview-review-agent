"""按限流反馈动态收紧并可逐步恢复的异步并发闸门。"""

from __future__ import annotations

import asyncio
import time


class AdaptiveConcurrencyGate:
    """限制同时运行的任务数；执行中可降低或恢复上限。"""

    def __init__(
        self,
        limit: int,
        *,
        recovery_successes: int = 5,
        recovery_cooldown_seconds: float = 10.0,
        reduction_debounce_seconds: float = 3.0,
    ):
        self._limit = max(1, int(limit))
        self._max_limit = self._limit
        self._active = 0
        self._success_streak = 0
        self._last_reduced_at = 0.0
        self._recovery_successes = max(1, int(recovery_successes))
        self._recovery_cooldown_seconds = max(0.0, float(recovery_cooldown_seconds))
        self._reduction_debounce_seconds = max(0.0, float(reduction_debounce_seconds))
        self._condition = asyncio.Condition()

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def max_limit(self) -> int:
        return self._max_limit

    async def acquire(self) -> None:
        async with self._condition:
            await self._condition.wait_for(lambda: self._active < self._limit)
            self._active += 1

    async def release(self) -> None:
        async with self._condition:
            self._active = max(0, self._active - 1)
            self._condition.notify_all()

    async def reduce_limit(self) -> int:
        """将上限降低一格；正在执行的请求完成后才应用新上限。"""
        async with self._condition:
            now = time.monotonic()
            if (
                self._last_reduced_at
                and now - self._last_reduced_at < self._reduction_debounce_seconds
            ):
                return self._limit
            self._limit = max(1, self._limit - 1)
            self._success_streak = 0
            self._last_reduced_at = now
            self._condition.notify_all()
            return self._limit

    async def note_success(self) -> int:
        """连续稳定成功后，每个冷却周期恢复一格，最高回到初始上限。"""
        async with self._condition:
            if self._limit >= self._max_limit:
                self._success_streak = 0
                return self._limit
            self._success_streak += 1
            if (
                self._success_streak >= self._recovery_successes
                and time.monotonic() - self._last_reduced_at >= self._recovery_cooldown_seconds
            ):
                self._limit += 1
                self._success_streak = 0
                self._last_reduced_at = time.monotonic()
                self._condition.notify_all()
            return self._limit

    async def __aenter__(self) -> "AdaptiveConcurrencyGate":
        await self.acquire()
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        await self.release()
