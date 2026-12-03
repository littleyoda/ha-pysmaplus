"""Delay polling after rejected logins, shared by all entries of one device.

SMA devices answer a rejected token with a new login attempt inside read().
Without a delay every entry repeats that on every poll.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

import pysmaplus as pysma

INITIAL_DELAY = 30
MAX_DELAY = 900


class LoginBackoffActive(Exception):
    """The read was skipped because the login delay has not expired."""


class LoginBackoff:
    """Login failure state of one host and user.

    Entries which still work are not slowed down. Entries whose login failed
    wait for a common delay, after which they try one at a time.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._failures = 0
        self._retry_at = 0.0
        self._failing: set[str] = set()
        self._lock = asyncio.Lock()

    async def run(self, key: str, func: Callable[[], Awaitable[Any]]) -> Any:
        """Call func for the entry key, unless it has to wait."""
        if key not in self._failing:
            return await self._call(key, func)
        async with self._lock:
            # Another entry may have succeeded or failed while we were waiting
            wait = self._retry_at - self._clock()
            if key in self._failing and wait > 0:
                raise LoginBackoffActive(
                    f"Login failed, next attempt in {int(wait) + 1} s"
                )
            recovering = key in self._failing
            result = await self._call(key, func)
            if recovering:
                # A login which failed before works again
                self._failing.clear()
                self._failures = 0
                self._retry_at = 0.0
            return result

    async def _call(self, key: str, func: Callable[[], Awaitable[Any]]) -> Any:
        try:
            return await func()
        except pysma.exceptions.SmaAuthenticationException:
            self._failing.add(key)
            now = self._clock()
            # Requests which were already running count as the same failure
            if now >= self._retry_at:
                self._failures += 1
                delay = INITIAL_DELAY * 2 ** min(self._failures - 1, 10)
                self._retry_at = now + min(delay, MAX_DELAY)
            raise
