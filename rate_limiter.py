"""Thread-safe concurrency and request-rate control for one subtitle source.

Concurrency and request frequency are deliberately separate controls:

* at most ``configured_limit`` HTTP requests may be active;
* request *starts* are separated by at least ``min_interval`` seconds;
* a 429/503 response pauses every worker for that source and reduces the
  adaptive concurrency one step at a time.

All waits poll with a short timeout so a user cancellation is observed while a
long Retry-After pause or a busy limiter is in progress.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
import random
import threading
import time
from typing import Callable


class RequestCancelled(RuntimeError):
    """The caller stopped while waiting for a request slot."""


@dataclass(frozen=True)
class LimiterSnapshot:
    configured_limit: int
    current_limit: int
    active: int
    min_interval: float
    paused_until: float
    pause_remaining: float
    throttle_count: int
    consecutive_success: int


def parse_retry_after(value: object, now: float | None = None) -> float | None:
    """Parse Retry-After delta seconds or HTTP-date.

    Returns non-negative seconds, or None when the header is absent/invalid.
    Invalid headers fall back to the limiter's exponential backoff.
    """

    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except (TypeError, ValueError):
        pass
    else:
        if seconds != seconds or seconds in (float("inf"), float("-inf")):
            return None
        return max(0.0, seconds)
    try:
        parsed = parsedate_to_datetime(text)
        if parsed is None:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        current = time.time() if now is None else float(now)
        return max(0.0, parsed.timestamp() - current)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


class AdaptiveRateLimiter:
    """Shared per-source limiter used by every network request."""

    def __init__(
        self,
        max_concurrency: int = 3,
        min_interval: float = 0.5,
        *,
        clock: Callable[[], float] = time.monotonic,
        random_func: Callable[[], float] = random.random,
        base_backoff: float = 1.0,
        max_backoff: float = 60.0,
        jitter_fraction: float = 0.25,
        recovery_successes: int = 3,
        wait_slice: float = 0.05,
    ) -> None:
        if type(max_concurrency) is not int or not (1 <= max_concurrency <= 5):
            raise ValueError("max_concurrency must be an integer from 1 to 5")
        if min_interval < 0:
            raise ValueError("min_interval must not be negative")
        if base_backoff <= 0 or max_backoff < base_backoff:
            raise ValueError("invalid backoff range")
        if recovery_successes < 1 or wait_slice <= 0:
            raise ValueError("invalid recovery or wait configuration")
        self._configured = max_concurrency
        self._limit = max_concurrency
        self._active = 0
        self._min_interval = float(min_interval)
        self._next_start = 0.0
        self._paused_until = 0.0
        self._throttle_count = 0
        self._throttle_streak = 0
        self._consecutive_success = 0
        self._recovery_successes = recovery_successes
        self._base_backoff = float(base_backoff)
        self._max_backoff = float(max_backoff)
        self._jitter_fraction = float(jitter_fraction)
        self._random = random_func
        self._clock = clock
        self._wait_slice = float(wait_slice)
        self._condition = threading.Condition(threading.RLock())

    def snapshot(self) -> LimiterSnapshot:
        with self._condition:
            now = self._clock()
            return LimiterSnapshot(
                configured_limit=self._configured,
                current_limit=self._limit,
                active=self._active,
                min_interval=self._min_interval,
                paused_until=self._paused_until,
                pause_remaining=max(0.0, self._paused_until - now),
                throttle_count=self._throttle_count,
                consecutive_success=self._consecutive_success,
            )

    def acquire(self, stop_check: Callable[[], bool] | None = None) -> "RequestPermit":
        """Wait for a request slot, then reserve it.

        One permit represents one HTTP attempt, including retries. Callers
        must release it even when the request fails or is cancelled.
        """

        with self._condition:
            while True:
                if stop_check is not None and stop_check():
                    raise RequestCancelled("搜索任务已取消")
                now = self._clock()
                pause_left = self._paused_until - now
                if pause_left > 0:
                    self._condition.wait(timeout=min(pause_left, self._wait_slice))
                    continue
                if self._active >= self._limit:
                    # A release or adaptive reduction notifies us. The timeout
                    # also lets a cancellation be noticed without a wake-up.
                    self._condition.wait(timeout=self._wait_slice)
                    continue
                spacing_left = self._next_start - now
                if spacing_left > 0:
                    self._condition.wait(timeout=min(spacing_left, self._wait_slice))
                    continue
                self._active += 1
                self._next_start = now + self._min_interval
                return RequestPermit(self)

    def _release(self) -> None:
        with self._condition:
            if self._active > 0:
                self._active -= 1
            self._condition.notify_all()

    def record_success(self) -> None:
        """Count one successful response and gradually restore concurrency."""

        with self._condition:
            self._consecutive_success += 1
            if self._consecutive_success >= self._recovery_successes:
                if self._limit < self._configured:
                    self._limit += 1
                    # A sustained recovery ends this throttle episode; a much
                    # later unrelated 429 starts again from the base backoff.
                    self._throttle_streak = 0
                self._consecutive_success = 0
            self._condition.notify_all()

    def on_rate_limited(self, retry_after: float | None = None) -> float:
        """Apply a 429/503/Retry-After response globally.

        Returns the pause (seconds) that was applied. Explicit Retry-After is
        honoured as-is. Without it, use exponential backoff with positive
        jitter; the first pause is ``base_backoff`` plus jitter.
        """

        with self._condition:
            now = self._clock()
            self._throttle_count += 1
            self._throttle_streak += 1
            self._consecutive_success = 0
            self._limit = max(1, self._limit - 1)
            if retry_after is not None:
                delay = max(0.0, float(retry_after))
            else:
                exponent = min(self._throttle_streak - 1, 20)
                delay = min(self._max_backoff, self._base_backoff * (2 ** exponent))
                delay *= 1.0 + self._jitter_fraction * max(0.0, self._random())
            until = now + delay
            if until > self._paused_until:
                self._paused_until = until
            if until > self._next_start:
                self._next_start = until
            self._condition.notify_all()
            return delay

    def set_max_concurrency(self, value: int) -> None:
        """Apply a new user-selected maximum while no request is active."""

        if type(value) is not int or not (1 <= value <= 5):
            raise ValueError("max_concurrency must be an integer from 1 to 5")
        with self._condition:
            self._configured = value
            self._limit = value
            self._consecutive_success = 0
            self._throttle_count = 0
            self._throttle_streak = 0
            self._condition.notify_all()

    def reset_adaptive(self) -> None:
        with self._condition:
            self._limit = self._configured
            self._consecutive_success = 0
            self._throttle_streak = 0
            self._condition.notify_all()


class RequestPermit:
    """One acquired HTTP request slot; always use as a context manager."""

    def __init__(self, limiter: AdaptiveRateLimiter) -> None:
        self._limiter = limiter
        self._released = False

    def succeeded(self) -> None:
        self._limiter.record_success()

    def rate_limited(self, retry_after: float | None = None) -> float:
        return self._limiter.on_rate_limited(retry_after)

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._limiter._release()

    def __enter__(self) -> "RequestPermit":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.release()
