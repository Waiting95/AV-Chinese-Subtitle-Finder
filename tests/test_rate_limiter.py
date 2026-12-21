from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import threading
import time
import unittest

from rate_limiter import (
    AdaptiveRateLimiter,
    RequestCancelled,
    parse_retry_after,
)


class RateLimiterTests(unittest.TestCase):
    def test_maximum_concurrency_and_global_start_spacing(self):
        limiter = AdaptiveRateLimiter(3, min_interval=0.03)
        lock = threading.Lock()
        active = 0
        peak = 0
        starts: list[float] = []

        def worker():
            nonlocal active, peak
            with limiter.acquire():
                now = time.monotonic()
                with lock:
                    starts.append(now)
                    active += 1
                    peak = max(peak, active)
                time.sleep(0.08)
                with lock:
                    active -= 1

        with ThreadPoolExecutor(max_workers=10) as pool:
            list(pool.map(lambda _: worker(), range(8)))
        ordered = sorted(starts)
        self.assertEqual(peak, 3)
        self.assertEqual(len(ordered), 8)
        gaps = [b - a for a, b in zip(ordered, ordered[1:])]
        self.assertGreaterEqual(min(gaps), 0.024, gaps)
        self.assertEqual(limiter.snapshot().active, 0)

    def test_rate_limit_lowers_concurrency_and_success_gradually_restores(self):
        limiter = AdaptiveRateLimiter(
            3, min_interval=0.0, base_backoff=0.002, max_backoff=0.01,
            jitter_fraction=0.25, random_func=lambda: 0.0, recovery_successes=3,
        )
        self.assertEqual(limiter.snapshot().current_limit, 3)
        first_delay = limiter.on_rate_limited()
        self.assertAlmostEqual(first_delay, 0.002)
        self.assertEqual(limiter.snapshot().current_limit, 2)
        second_delay = limiter.on_rate_limited()
        self.assertAlmostEqual(second_delay, 0.004)
        self.assertEqual(limiter.snapshot().current_limit, 1)
        third_delay = limiter.on_rate_limited()
        self.assertAlmostEqual(third_delay, 0.008)
        self.assertEqual(limiter.snapshot().current_limit, 1)  # never below one
        self.assertEqual(limiter.snapshot().throttle_count, 3)

        # Three consecutive valid responses restore exactly one step each time.
        for _ in range(3):
            with limiter.acquire() as permit:
                permit.succeeded()
        self.assertEqual(limiter.snapshot().current_limit, 2)
        with limiter.acquire() as permit:
            permit.succeeded()
        self.assertEqual(limiter.snapshot().current_limit, 2)
        for _ in range(2):
            with limiter.acquire() as permit:
                permit.succeeded()
        self.assertEqual(limiter.snapshot().current_limit, 3)
        for _ in range(20):
            with limiter.acquire() as permit:
                permit.succeeded()
        self.assertEqual(limiter.snapshot().current_limit, 3)
        self.assertEqual(limiter.snapshot().configured_limit, 3)

    def test_explicit_retry_after_is_honoured_instead_of_backoff(self):
        limiter = AdaptiveRateLimiter(
            3, 0.0, base_backoff=0.001, max_backoff=0.01,
            jitter_fraction=0.25, random_func=lambda: 1.0,
        )
        started = time.monotonic()
        delay = limiter.on_rate_limited(0.07)
        self.assertEqual(delay, 0.07)
        self.assertGreater(limiter.snapshot().pause_remaining, 0.045)
        with limiter.acquire() as permit:
            permit.succeeded()
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 0.06)
        self.assertEqual(limiter.snapshot().current_limit, 2)

    def test_no_header_backoff_is_exponential_with_positive_jitter(self):
        limiter = AdaptiveRateLimiter(
            3, 0.0, base_backoff=0.01, max_backoff=0.03,
            jitter_fraction=0.25, random_func=lambda: 1.0,
        )
        delays = [limiter.on_rate_limited() for _ in range(3)]
        self.assertEqual(delays, [0.0125, 0.025, 0.0375])

    def test_cancel_interrupts_a_waiter_and_a_throttle_pause(self):
        limiter = AdaptiveRateLimiter(1, 0.0)
        stop = threading.Event()
        entered = threading.Event()

        def waiting():
            try:
                with limiter.acquire(stop.is_set):
                    pass
            except RequestCancelled:
                entered.set()

        with limiter.acquire():
            thread = threading.Thread(target=waiting)
            thread.start()
            time.sleep(0.04)
            self.assertFalse(entered.is_set())
            stop.set()
            thread.join(timeout=1.0)
        self.assertTrue(entered.is_set())

        limiter2 = AdaptiveRateLimiter(3, 0.0)
        stop2 = threading.Event()
        limiter2.on_rate_limited(5.0)
        outcome = []

        def waiting_during_pause():
            started = time.monotonic()
            try:
                with limiter2.acquire(stop2.is_set):
                    pass
            except RequestCancelled:
                outcome.append(time.monotonic() - started)

        thread = threading.Thread(target=waiting_during_pause)
        thread.start()
        time.sleep(0.06)
        stop2.set()
        thread.join(timeout=1.0)
        self.assertEqual(len(outcome), 1)
        self.assertLess(outcome[0], 0.5)

    def test_set_max_concurrency_resets_adaptive_limit_and_validates(self):
        limiter = AdaptiveRateLimiter(3, 0.0)
        limiter.on_rate_limited(0.0)
        limiter.on_rate_limited(0.0)
        self.assertEqual(limiter.snapshot().current_limit, 1)
        limiter.set_max_concurrency(5)
        self.assertEqual(limiter.snapshot().configured_limit, 5)
        self.assertEqual(limiter.snapshot().current_limit, 5)
        for invalid in (0, 6, True, 3.0):
            with self.assertRaises(ValueError):
                limiter.set_max_concurrency(invalid)

    def test_retry_after_parser(self):
        now = 1_800_000_000.0
        self.assertEqual(parse_retry_after("30"), 30.0)
        self.assertEqual(parse_retry_after(" 2.5 "), 2.5)
        self.assertEqual(parse_retry_after("0"), 0.0)
        self.assertEqual(parse_retry_after("-3"), 0.0)
        self.assertIsNone(parse_retry_after(""))
        self.assertIsNone(parse_retry_after(None))
        self.assertIsNone(parse_retry_after("nonsense"))
        self.assertIsNone(parse_retry_after("nan"))
        self.assertIsNone(parse_retry_after("inf"))
        date = datetime.fromtimestamp(now + 45, tz=timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
        self.assertAlmostEqual(parse_retry_after(date, now=now), 45.0)
        old = datetime.fromtimestamp(now - 45, tz=timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
        self.assertEqual(parse_retry_after(old, now=now), 0.0)


if __name__ == "__main__":
    unittest.main()
