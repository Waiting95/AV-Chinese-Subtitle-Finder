#!/usr/bin/env python3
"""Reproducible offline benchmark for the v1.2.0 1000-video cache scenario.

No request is sent to Subtitle Cat.  A local fake transport returns normal
search/detail HTML after a configurable simulated response latency.  The real
SQLite cache, scheduler, validation, limiter and concurrency code are used.

Default launch uses the production spacing (0.5 s globally, concurrency 3)
and simulated latencies of 1.1 s for search pages and 0.8 s for candidate
detail pages.  Pass smaller numbers for a quick smoke run, or ``--output`` to
write the measured result as JSON.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

# Allow running as ``python benchmark_v120.py`` from the project directory.
ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import subtitle_finder as app
from rate_limiter import AdaptiveRateLimiter
from search_cache import STATUS_NOT_FOUND, SearchCache
from search_scheduler import SearchScheduler
from settings import SearchSettings


TOTAL_VIDEOS = 1000
LOCAL_SRT_COUNT = 100
EMBEDDED_COUNT = 80
CACHED_NEGATIVE_COUNT = 800
NEW_COUNT = 20


class SimulatedSite:
    """Thread-safe fake transport with wall-clock latency and call metrics."""

    def __init__(self, new_codes: set[str], search_delay: float, detail_delay: float):
        self.new_codes = new_codes
        self.search_delay = max(0.0, float(search_delay))
        self.detail_delay = max(0.0, float(detail_delay))
        self._lock = threading.Lock()
        self.calls: list[str] = []
        self.start_times: list[float] = []
        self.active = 0
        self.peak = 0
        self.search_requests = 0
        self.detail_requests = 0

    @property
    def total_requests(self) -> int:
        with self._lock:
            return len(self.calls)

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            starts = sorted(self.start_times)
            gaps = [b - a for a, b in zip(starts, starts[1:])]
            return {
                "total_requests": len(self.calls),
                "search_requests": self.search_requests,
                "detail_requests": self.detail_requests,
                "peak_active_http_requests": self.peak,
                "min_start_gap_seconds": min(gaps) if gaps else None,
            }

    def __call__(self, request, timeout=None):
        url = getattr(request, "full_url", str(request))
        parts = urlsplit(url)
        with self._lock:
            self.calls.append(url)
            self.start_times.append(time.monotonic())
            self.active += 1
            self.peak = max(self.peak, self.active)
            if parts.path.endswith("index.php"):
                self.search_requests += 1
                delay = self.search_delay
            else:
                self.detail_requests += 1
                delay = self.detail_delay
        try:
            if delay:
                time.sleep(delay)
            if parts.path.endswith("index.php"):
                code = parse_qs(parts.query).get("search", [""])[0]
                if code in self.new_codes:
                    return _fake_response(_make_search_page(code, found=True))
                return _fake_response(_make_search_page(code, found=False))
            return _fake_response(_make_detail_page())
        finally:
            with self._lock:
                self.active -= 1


def _fake_response(data: bytes):
    from tests.v120_helpers import FakeResponse

    return FakeResponse(data)


def _make_search_page(code: str, *, found: bool) -> bytes:
    from tests.v120_helpers import make_search_page

    if not found:
        return make_search_page(code, [])
    return make_search_page(code, [
        (f"/subs/1/{code}.html", f"{code}.zh", "translated from Chinese"),
    ])


def _make_detail_page() -> bytes:
    from tests.v120_helpers import make_detail_page

    return make_detail_page("benchmark detail")


def create_scenario(folder: Path) -> dict[str, list[str]]:
    """Create exactly the requested 100 video/srt/chinese/cache/new groups."""

    folder.mkdir(parents=True, exist_ok=True)
    local: list[str] = []
    embedded: list[str] = []
    cached: list[str] = []
    new: list[str] = []
    valid_srt = b"1\n00:00:01,000 --> 00:00:02,000\nbenchmark\n"
    for i in range(1, LOCAL_SRT_COUNT + 1):
        code = f"LOCAL-{i:04d}"
        video = folder / f"{code}.mp4"
        video.touch()
        video.with_suffix(".srt").write_bytes(valid_srt)
        local.append(code)
    for i in range(1, EMBEDDED_COUNT + 1):
        code = f"EMBED-{i:04d}"
        (folder / f"{code}-C.mp4").touch()
        embedded.append(code)
    for i in range(1, CACHED_NEGATIVE_COUNT + 1):
        code = f"CACHE-{i:04d}"
        (folder / f"{code}.mp4").touch()
        cached.append(code)
    for i in range(1, NEW_COUNT + 1):
        code = f"FRESH-{i:04d}"
        (folder / f"{code}.mp4").touch()
        new.append(code)
    return {"local_srt": local, "embedded": embedded, "cached_negative": cached, "new": new}


def _stats_dict(stats) -> dict[str, object]:
    fields = (
        "total_videos", "local_skipped", "existing_subtitles", "embedded_subtitles",
        "unrecognized", "merged_videos", "cache_hits", "cache_hit_codes",
        "expired_cache", "new_codes", "retry_codes", "forced_codes",
        "network_tasks_total", "completed", "found", "not_found", "failed",
        "cancelled", "blocked", "cache_warning", "elapsed_seconds", "eta_seconds",
    )
    return {name: getattr(stats, name) for name in fields}


def run_benchmark(
    *,
    search_delay: float = 1.1,
    detail_delay: float = 0.8,
    min_interval: float = 0.5,
    max_concurrency: int = 3,
) -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="subtitlefinder-benchmark-") as temporary:
        base = Path(temporary)
        folder = base / "videos"
        cache_file = base / "data" / "cache.db"
        groups = create_scenario(folder)
        new_codes = set(groups["new"])

        seed_started = time.perf_counter()
        cache = SearchCache(cache_file)
        try:
            seed_now = time.time()
            for code in groups["cached_negative"]:
                cache.store(code, STATUS_NOT_FOUND, ttl_seconds=7 * 86400, now=seed_now)
            seed_seconds = time.perf_counter() - seed_started

            settings = SearchSettings(max_concurrency=max_concurrency)
            limiter = AdaptiveRateLimiter(max_concurrency, min_interval=min_interval)
            site = SimulatedSite(new_codes, search_delay, detail_delay)
            client = app.SubtitleCatClient(limiter)

            def run_once(seed_http):
                before_http = site.total_requests
                started = time.perf_counter()
                items = app.scan_folder(folder)
                scan_seconds = time.perf_counter() - started
                plan_started = time.perf_counter()
                scheduler = SearchScheduler(
                    cache, settings, client, local_checker=app.local_skip_decision, limiter=limiter,
                )
                planned = scheduler.plan(items)
                plan_seconds = time.perf_counter() - plan_started
                run_started = time.perf_counter()
                with patch.object(app, "urlopen", site):
                    final = scheduler.run()
                run_seconds = time.perf_counter() - run_started
                total_seconds = time.perf_counter() - started
                return {
                    "items": items,
                    "planned": planned,
                    "stats": final,
                    "scan_seconds": scan_seconds,
                    "plan_seconds": plan_seconds,
                    "run_seconds": run_seconds,
                    "total_seconds": total_seconds,
                    "http_requests_this_pass": site.total_requests - before_http,
                    "site_snapshot": site.snapshot(),
                }

            first = run_once(seed_http=True)
            # Assertions make this script suitable as an acceptance check, not
            # merely an informative printout.
            expected_first = {
                "total_videos": 1000, "local_skipped": 180, "existing_subtitles": 100,
                "embedded_subtitles": 80, "unrecognized": 0, "cache_hits": 800,
                "new_codes": 20, "network_tasks_total": 20, "completed": 20,
                "found": 20, "not_found": 0, "failed": 0, "cancelled": 0,
                "http_requests_this_pass": 40,
            }
            actual_first = _stats_dict(first["stats"])
            actual_first["http_requests_this_pass"] = first["http_requests_this_pass"]
            for key, expected in expected_first.items():
                if actual_first[key] != expected:
                    raise AssertionError(f"first pass {key}: expected {expected}, got {actual_first[key]}")

            second = run_once(seed_http=False)
            expected_second = {
                "total_videos": 1000, "local_skipped": 180, "existing_subtitles": 100,
                "embedded_subtitles": 80, "unrecognized": 0, "cache_hits": 820,
                "new_codes": 0, "expired_cache": 0, "retry_codes": 0,
                "network_tasks_total": 0, "completed": 0, "found": 0, "not_found": 0,
                "failed": 0, "cancelled": 0, "http_requests_this_pass": 0,
            }
            actual_second = _stats_dict(second["stats"])
            actual_second["http_requests_this_pass"] = second["http_requests_this_pass"]
            for key, expected in expected_second.items():
                if actual_second[key] != expected:
                    raise AssertionError(f"second pass {key}: expected {expected}, got {actual_second[key]}")

            return {
                "scenario": {
                    "videos": TOTAL_VIDEOS,
                    "existing_same_name_srt": LOCAL_SRT_COUNT,
                    "embedded_chinese_marker": EMBEDDED_COUNT,
                    "valid_negative_cache": CACHED_NEGATIVE_COUNT,
                    "new_unique_codes": NEW_COUNT,
                },
                "parameters": {
                    "max_concurrency": max_concurrency,
                    "global_min_request_interval_seconds": min_interval,
                    "simulated_search_latency_seconds": search_delay,
                    "simulated_detail_latency_seconds": detail_delay,
                    "network": "local mock transport; zero real Subtitle Cat requests",
                    "sqlite_cache_seed_seconds_excluded_from_search_timing": seed_seconds,
                },
                "first_pass": {
                    **{k: v for k, v in first.items() if k not in ("items", "planned", "stats")},
                    "stats": actual_first,
                },
                "second_pass": {
                    **{k: v for k, v in second.items() if k not in ("items", "planned", "stats")},
                    "stats": actual_second,
                },
                "verification": {
                    "total_http_requests_first_and_second": site.total_requests,
                    "first_exact_http_requests": 40,
                    "second_exact_http_requests": 0,
                    "first_found_video_count": sum(
                        item.status.startswith("找到") for item in first["items"]
                    ),
                },
            }
        finally:
            cache.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--search-delay", type=float, default=1.1)
    parser.add_argument("--detail-delay", type=float, default=0.8)
    parser.add_argument("--min-interval", type=float, default=0.5)
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.concurrency != 3 and not (1 <= args.concurrency <= 5):
        parser.error("--concurrency must be 1..5")
    result = run_benchmark(
        search_delay=args.search_delay, detail_delay=args.detail_delay,
        min_interval=args.min_interval, max_concurrency=args.concurrency,
    )
    text = json.dumps(result, ensure_ascii=False, indent=2)
    print(text)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
