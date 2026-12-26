"""Thread-safe sliding-window rate limiter with injectable clock and sleep."""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Callable


class SlidingWindowRateLimiter:
    """Enforces at most ``max_requests`` in any rolling ``window_seconds`` interval.

    Using a sliding window avoids the boundary-burst flaw of fixed windows
    (where 5 requests at t=0.99 and 5 at t=1.01 would send 10 requests in 0.02s).
    """

    def __init__(
        self,
        max_requests: int = 5,
        window_seconds: float = 1.05,
        *,
        clock: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        if max_requests <= 0:
            raise ValueError("max_requests must be positive")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")

        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._clock = clock or time.monotonic
        self._sleep = sleep_fn or time.sleep
        self._timestamps: deque[float] = deque()
        self._lock = threading.Lock()
        self.total_acquired = 0
        self.total_waits = 0
        self.total_wait_seconds = 0.0

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()

    def acquire(self) -> float:
        """Block until a request slot is available. Returns total seconds waited."""
        waited = 0.0
        while True:
            with self._lock:
                now = self._clock()
                self._prune(now)
                if len(self._timestamps) < self.max_requests:
                    self._timestamps.append(now)
                    self.total_acquired += 1
                    return waited
                oldest = self._timestamps[0]
                delay = max(0.0, (oldest + self.window_seconds) - now)
                # Ensure strictly positive sleep so monotonic clock advances past cutoff.
                if delay == 0.0:
                    delay = 0.001
                self.total_waits += 1
                self.total_wait_seconds += delay
            self._sleep(delay)
            waited += delay

    def penalize(self, delay_seconds: float) -> None:
        """Pause all callers for ``delay_seconds`` after a server 429 response."""
        if delay_seconds <= 0:
            return
        with self._lock:
            self.total_waits += 1
            self.total_wait_seconds += delay_seconds
        self._sleep(delay_seconds)

    def current_window_count(self) -> int:
        with self._lock:
            self._prune(self._clock())
            return len(self._timestamps)
