"""Shared HTTP helpers: a polite rate limiter for public APIs."""

from __future__ import annotations

import asyncio
import time


class RateLimiter:
    """Allow at most `rate` calls per second, across all callers."""

    def __init__(self, rate: float) -> None:
        self.interval = 1.0 / rate if rate > 0 else 0.0
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            if now < self._next:
                await asyncio.sleep(self._next - now)
                now = time.monotonic()
            self._next = now + self.interval
