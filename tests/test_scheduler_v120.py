from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest

import subtitle_finder as app
from rate_limiter import AdaptiveRateLimiter
from search_cache import (
    SEARCH_RULES_VERSION,
    STATUS_FOUND,
    STATUS_NOT_FOUND,
    Candidate,
    SearchCache,
)
from search_scheduler import (
    OUTCOME_CANCELLED,
    OUTCOME_ERROR,
    OUTCOME_FOUND,
    OUTCOME_NOT_FOUND,
    OUTCOME_PARTIAL,
    QueryOutcome,
    SearchScheduler,
)
from settings import SearchSettings


class RecordingClient:
    def __init__(self, handler=None, limiter=None, delay=0.0):
        self.handler = handler
        self.limiter = limiter
        self.delay = delay
        self.calls: list[str] = []
        self.started: list[str] = []
        self.lock = threading.Lock()

    def query(self, code, stop_check):
        with self.lock:
            self.calls.append(code)
            self.started.append(code)
        if self.delay:
            deadline = time.monotonic() + self.delay
            while time.monotonic() < deadline:
                if stop_check():
                    return QueryOutcome(OUTCOME_CANCELLED)
                time.sleep(0.005)
        if self.handler is not None:
            return self.handler(code, stop_check)
        return QueryOutcome(OUTCOME_FOUND, (Candidate(f"{code}.zh", f"https://p/{code}", f"https://p/{code}.srt"),))


class SchedulerTestCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.cache_path = self.folder / "data" / "cache.db"
        self.cache = SearchCache(self.cache_path)
        self.addCleanup(self.cache.close)
        self.now = time.time()
        self.settings = SearchSettings(max_concurrency=3)
        self.limiters = []

    def video(self, name: str, content: bytes = b"video") -> Path:
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def items(self, recursive=True):
        return app.scan_folder(self.folder, recursive)

    def limiter(self, max_concurrency=3, min_interval=0.0):
        limiter = AdaptiveRateLimiter(max_concurrency, min_interval=min_interval)
        self.limiters.append(limiter)
        return limiter

    def scheduler(self, client, settings=None, cache="default", rng=None, limiter=None):
        if cache == "default":
            cache = self.cache
        return SearchScheduler(
            cache, settings or self.settings, client,
            local_checker=app.local_skip_decision,
            limiter=limiter if limiter is not None else client.limiter,
            rng=rng,
        )

    def found(self, code):
        return QueryOutcome(OUTCOME_FOUND, (Candidate(f"{code}.zh", f"https://p/{code}", f"https://p/{code}.srt"),))


class DeduplicationAndFilesystemTests(SchedulerTestCase):
    def test_same_code_many_videos_queries_once_and_candidates_are_independent(self):
        self.video("SAME-001-U.mp4")
        self.video("SAME-001-U-LTX.mp4")
        self.video("SAME-001-U-LTX（备注）.mkv")
        items = self.items()
        client = RecordingClient(delay=0.01)
        scheduler = self.scheduler(client)
        planned = scheduler.plan(items)
        self.assertEqual((planned.merged_videos, planned.network_tasks_total, planned.new_codes), (2, 1, 1))
        self.assertTrue(all(item.query_mode == "新增番号" for item in items))
        stats = scheduler.run()
        self.assertEqual(client.calls, ["SAME-001"])
        self.assertEqual((stats.found, stats.completed, stats.not_found, stats.failed), (1, 1, 0, 0))
        self.assertTrue(all(len(item.candidates) == 1 for item in items))
        self.assertEqual(len({id(item.candidates) for item in items}), 3)
        self.assertEqual(len({id(item.candidates[0]) for item in items}), 3)
        items[0].candidates.clear()
        self.assertEqual(len(items[1].candidates), 1)
        items[1].candidates[0].title = "changed"
        self.assertNotEqual(items[2].candidates[0].title, "changed")

    def test_one_video_has_same_name_srt_does_not_affect_same_code_sibling(self):
        self.video("SAME-002-U.mp4")
        self.video("SAME-002-U-LTX.mp4")
        self.video("SAME-002-U-LTX.srt")
        items = self.items()
        skipped = next(item for item in items if item.video.name == "SAME-002-U-LTX.mp4")
        eligible = next(item for item in items if item.video.name == "SAME-002-U.mp4")
        client = RecordingClient()
        scheduler = self.scheduler(client)
        planned = scheduler.plan(items)
        self.assertEqual((planned.local_skipped, planned.existing_subtitles, planned.merged_videos), (1, 1, 0))
        scheduler.run()
        self.assertEqual(client.calls, ["SAME-002"])
        self.assertEqual(skipped.candidates, [])
        self.assertEqual(len(eligible.candidates), 1)
        self.assertIn("同名字幕已存在", skipped.status)
        self.assertIn("找到", eligible.status)

    def test_delete_same_name_srt_reuses_found_candidate_cache(self):
        first = self.video("SAME-003-U.mp4")
        second = self.video("SAME-003-U-LTX.mp4")
        srt = first.with_suffix(".srt")
        srt.write_text("existing", encoding="utf-8")
        client = RecordingClient()
        scheduler = self.scheduler(client)
        items = self.items()
        scheduler.plan(items)
        scheduler.run()
        self.assertEqual(client.calls, ["SAME-003"])
        srt.unlink()
        new_items = self.items()
        client2 = RecordingClient()
        scheduler2 = self.scheduler(client2)
        stats = scheduler2.plan(new_items)
        self.assertEqual((stats.cache_hits, stats.network_tasks_total, stats.local_skipped), (2, 0, 0))
        scheduler2.run()
        self.assertEqual(client2.calls, [])
        self.assertTrue(all(len(item.candidates) == 1 for item in new_items))
        self.assertTrue(all(item.query_mode == "缓存命中" for item in new_items))

    def test_rename_and_move_keep_cache_valid(self):
        old = self.video("OLD-004.mp4")
        client = RecordingClient(handler=lambda code, stop: QueryOutcome(OUTCOME_NOT_FOUND))
        scheduler = self.scheduler(client)
        items = self.items()
        scheduler.plan(items)
        scheduler.run()
        self.assertEqual(client.calls, ["OLD-004"])
        moved = self.folder / "deep" / "renamed folder" / "OLD-004_restored_LTX（备注）.mkv"
        moved.parent.mkdir(parents=True)
        old.rename(moved)
        new_items = self.items()
        client2 = RecordingClient()
        scheduler2 = self.scheduler(client2)
        stats = scheduler2.plan(new_items)
        self.assertEqual((stats.cache_hits, stats.network_tasks_total, stats.expired_cache), (1, 0, 0))
        self.assertIn("缓存，剩余", new_items[0].status)
        self.assertEqual(client2.calls, [])
        scheduler2.run()

    def test_valid_found_cache_survives_rename_and_reloads_download_urls(self):
        path = self.video("REN-005.mp4")
        client = RecordingClient()
        scheduler = self.scheduler(client)
        items = self.items()
        scheduler.plan(items)
        scheduler.run()
        moved = self.folder / "elsewhere" / "REN-005-U-LTX(remarked).mp4"
        moved.parent.mkdir()
        path.rename(moved)
        new_items = self.items()
        client2 = RecordingClient()
        scheduler2 = self.scheduler(client2)
        stats = scheduler2.plan(new_items)
        scheduler2.run()
        self.assertEqual((stats.cache_hits, stats.network_tasks_total), (1, 0))
        self.assertEqual(new_items[0].candidates[0].zh_url, "https://p/REN-005.srt")
        self.assertEqual(client2.calls, [])

    def test_cache_expiry_requeries_and_updates_same_key(self):
        self.video("EXP-006.mp4")
        old = time.time() - 10 * 86400
        self.cache.store("EXP-006", STATUS_NOT_FOUND, ttl_seconds=7 * 86400, now=old)
        client = RecordingClient()
        scheduler = self.scheduler(client)
        items = self.items()
        planned = scheduler.plan(items)
        self.assertEqual((planned.expired_cache, planned.network_tasks_total, planned.cache_hits), (1, 1, 0))
        self.assertEqual(items[0].query_mode, "缓存过期")
        scheduler.run()
        self.assertEqual(client.calls, ["EXP-006"])
        got = self.cache.lookup("EXP-006")
        self.assertEqual(got.status, STATUS_FOUND)
        self.assertGreater(got.expires_at, time.time())

    def test_new_code_without_cache_is_immediate_and_negative_cache_has_jitter_at_least_ttl(self):
        self.video("JIT-007.mp4")
        class Rng:
            def random(self):
                return 1.0
        client = RecordingClient(handler=lambda code, stop: QueryOutcome(OUTCOME_NOT_FOUND))
        settings = SearchSettings(not_found_ttl_days=7, found_ttl_hours=24, max_concurrency=3)
        scheduler = self.scheduler(client, settings=settings, rng=Rng())
        items = self.items()
        planned = scheduler.plan(items)
        self.assertEqual((planned.new_codes, planned.network_tasks_total), (1, 1))
        scheduler.run()
        record = self.cache.lookup("JIT-007")
        self.assertEqual(record.status, STATUS_NOT_FOUND)
        self.assertGreaterEqual(record.expires_at - record.checked_at, 7 * 86400)
        self.assertLessEqual(record.expires_at - record.checked_at, int(7 * 86400 * 1.10) + 1)

    def test_found_cache_ttl_is_exact_hours_and_no_jitter(self):
        self.video("TTL-008.mp4")
        class Rng:
            def random(self):
                return 1.0
        scheduler = self.scheduler(RecordingClient(), rng=Rng())
        items = self.items()
        scheduler.plan(items)
        scheduler.run()
        record = self.cache.lookup("TTL-008")
        self.assertEqual(record.status, STATUS_FOUND)
        # checked_at is whole seconds and expires_at rounds upward, so the
        # stored integer difference is 24 h or one rounding second more.
        self.assertIn(record.expires_at - record.checked_at, (24 * 3600, 24 * 3600 + 1))
        self.assertGreaterEqual(record.expires_at, self.now + 24 * 3600)

    def test_local_skips_and_cache_hits_never_wait_for_limiter_or_client(self):
        for i in range(40):
            code = f"LOC-{i:03d}"
            path = self.video(f"{code}.mp4")
            path.with_suffix(".srt").touch()
        code = "HIT-009"
        for i in range(30):
            self.video(f"{code}-U-{i:02d}.mp4")
        self.cache.store(code, STATUS_NOT_FOUND, ttl_seconds=7 * 86400)
        # A five-second network interval proves neither local work nor cache
        # hits are routed through the network rate limiter.
        limiter = self.limiter(max_concurrency=1, min_interval=5.0)
        client = RecordingClient(limiter=limiter)
        scheduler = self.scheduler(client, limiter=limiter)
        items = self.items()
        started = time.monotonic()
        planned = scheduler.plan(items)
        stats = scheduler.run()
        elapsed = time.monotonic() - started
        self.assertEqual(planned.local_skipped, 40)
        self.assertEqual((planned.cache_hits, planned.network_tasks_total, planned.merged_videos), (30, 0, 29))
        self.assertEqual(client.calls, [])
        self.assertEqual(stats.completed, 0)
        self.assertLess(elapsed, 0.5)


class CachePolicyAndFailureTests(SchedulerTestCase):
    def test_new_or_expired_rows_are_not_used_after_rules_version_changes(self):
        self.video("VER-010.mp4")
        self.cache.store("VER-010", STATUS_NOT_FOUND, ttl_seconds=7 * 86400, now=time.time())
        newer = SearchCache(self.cache_path, rules_version=SEARCH_RULES_VERSION + 1)
        self.addCleanup(newer.close)
        self.assertIsNone(newer.lookup("VER-010"))
        client = RecordingClient()
        scheduler = self.scheduler(client, cache=newer)
        items = self.items()
        planned = scheduler.plan(items)
        self.assertEqual((planned.cache_hits, planned.new_codes, planned.network_tasks_total), (0, 1, 1))
        scheduler.run()
        self.assertEqual(client.calls, ["VER-010"])
        self.assertEqual(newer.lookup("VER-010").status, STATUS_FOUND)
        # The previous rules version's row is untouched and remains readable.
        self.assertEqual(self.cache.lookup("VER-010").status, STATUS_NOT_FOUND)

    def test_network_failure_never_creates_negative_cache_and_next_run_retries(self):
        self.video("ERR-011.mp4")
        client = RecordingClient(handler=lambda code, stop: QueryOutcome(OUTCOME_ERROR, error="timeout"))
        scheduler = self.scheduler(client)
        items = self.items()
        planned = scheduler.plan(items)
        self.assertEqual(planned.new_codes, 1)
        stats = scheduler.run()
        self.assertEqual((stats.failed, stats.not_found, stats.found), (1, 0, 0))
        self.assertIsNone(self.cache.lookup("ERR-011"))
        self.assertEqual(self.cache.lookup_error("ERR-011"), "timeout")
        self.assertEqual(items[0].status, "查询失败，可重试")
        self.assertEqual(items[0].query_mode, "联网查询")
        self.assertEqual(items[0].error, "timeout")
        self.assertEqual(self.cache.stats().total, 0)

        client2 = RecordingClient(handler=lambda code, stop: QueryOutcome(OUTCOME_NOT_FOUND))
        scheduler2 = self.scheduler(client2)
        items2 = self.items()
        planned2 = scheduler2.plan(items2)
        self.assertEqual((planned2.retry_codes, planned2.new_codes), (1, 0))
        self.assertEqual(items2[0].query_mode, "联网查询")
        scheduler2.run()
        self.assertEqual(client2.calls, ["ERR-011"])
        self.assertEqual(self.cache.lookup("ERR-011").status, STATUS_NOT_FOUND)
        self.assertIsNone(self.cache.lookup_error("ERR-011"))

    def test_force_success_updates_cache_and_ignores_valid_entry(self):
        self.video("FOR-012.mp4")
        first = self.cache.store("FOR-012", STATUS_NOT_FOUND, ttl_seconds=7 * 86400, now=time.time() - 60)
        client = RecordingClient()
        scheduler = self.scheduler(client)
        items = self.items()
        planned = scheduler.plan(items, force_scope="all")
        self.assertEqual((planned.forced_codes, planned.cache_hits, planned.network_tasks_total), (1, 0, 1))
        self.assertEqual(items[0].query_mode, "强制刷新")
        scheduler.run()
        self.assertEqual(client.calls, ["FOR-012"])
        record = self.cache.lookup("FOR-012")
        self.assertEqual(record.status, STATUS_FOUND)
        self.assertNotEqual(record.expires_at, first.expires_at)
        self.assertIn("找到 1 个", items[0].status)

    def test_force_failure_preserves_old_valid_cache_and_download_urls_in_ui(self):
        self.video("KEEP-013-U.mp4")
        candidate = Candidate("KEEP-013.zh", "https://p/keep", "https://p/keep.srt")
        old = self.cache.store("KEEP-013", STATUS_FOUND, [candidate], ttl_seconds=24 * 3600, now=time.time() - 60)
        client = RecordingClient(handler=lambda code, stop: QueryOutcome(OUTCOME_ERROR, error="timeout"))
        scheduler = self.scheduler(client)
        items = self.items()
        scheduler.plan(items, force_scope="all")
        stats = scheduler.run()
        self.assertEqual((stats.failed, stats.found), (1, 0))
        got = self.cache.lookup("KEEP-013")
        self.assertEqual(got.status, old.status)
        self.assertEqual(got.candidates, old.candidates)
        self.assertEqual(got.checked_at, old.checked_at)
        self.assertEqual(got.expires_at, old.expires_at)
        self.assertEqual(got.last_error, "timeout")
        self.assertEqual(items[0].query_mode, "强制刷新")
        self.assertEqual(len(items[0].candidates), 1)
        self.assertIn("沿用缓存", items[0].status)
        self.assertEqual(items[0].error, "timeout")
        # A normal batch afterwards still uses the preserved cache with no network.
        client2 = RecordingClient()
        scheduler2 = self.scheduler(client2)
        items2 = self.items()
        plan2 = scheduler2.plan(items2)
        scheduler2.run()
        self.assertEqual((plan2.cache_hits, plan2.network_tasks_total), (1, 0))
        self.assertEqual(client2.calls, [])

    def test_force_failure_preserves_valid_negative_expiry(self):
        self.video("NEGF-014.mp4")
        old = self.cache.store("NEGF-014", STATUS_NOT_FOUND, ttl_seconds=7 * 86400, now=time.time() - 60)
        client = RecordingClient(handler=lambda code, stop: QueryOutcome(OUTCOME_ERROR, error="HTTP 500"))
        scheduler = self.scheduler(client)
        items = self.items()
        scheduler.plan(items, force_scope="selected", selected_codes={"NEGF-014"})
        scheduler.run()
        got = self.cache.lookup("NEGF-014")
        self.assertEqual((got.status, got.checked_at, got.expires_at), (STATUS_NOT_FOUND, old.checked_at, old.expires_at))
        self.assertIn("沿用缓存", items[0].status)
        self.assertIn("未搜索到", items[0].status)

    def test_force_selected_only_queries_selected_code_and_includes_all_its_versions(self):
        self.video("SEL-015-U.mp4")
        self.video("SEL-015-LTX.mp4")
        self.video("OUT-016.mp4")
        self.video("OUT-017.mp4")
        for code in ("SEL-015", "OUT-016", "OUT-017"):
            self.cache.store(code, STATUS_NOT_FOUND, ttl_seconds=7 * 86400)
        client = RecordingClient()
        scheduler = self.scheduler(client)
        items = self.items(recursive=False)
        items_before = {id(item): (item.status, item.query_mode) for item in items if item.code != "SEL-015"}
        planned = scheduler.plan(items, force_scope="selected", selected_codes=["SEL-015"])
        self.assertEqual((planned.forced_codes, planned.outside_scope_videos, planned.network_tasks_total), (1, 2, 1))
        self.assertEqual(client.calls, [])
        scheduler.run()
        self.assertEqual(client.calls, ["SEL-015"])
        selected = [item for item in items if item.code == "SEL-015"]
        self.assertTrue(all(len(item.candidates) == 1 for item in selected))
        self.assertTrue(all(item.query_mode == "强制刷新" for item in selected))
        for item in items:
            if item.code != "SEL-015":
                self.assertEqual((item.status, item.query_mode), items_before[id(item)])

    def test_cache_disabled_still_deduplicates_in_one_run_and_writes_nothing(self):
        self.video("OFF-018-U.mp4")
        self.video("OFF-018-U-LTX.mp4")
        old = self.cache.store("OFF-018", STATUS_NOT_FOUND, ttl_seconds=7 * 86400)
        settings = SearchSettings(cache_enabled=False, max_concurrency=3)
        client = RecordingClient()
        scheduler = self.scheduler(client, settings=settings)
        items = self.items()
        planned = scheduler.plan(items)
        self.assertEqual((planned.cache_hits, planned.new_codes, planned.network_tasks_total), (0, 1, 1))
        self.assertTrue(all(item.query_mode == "联网查询" for item in items))
        scheduler.run()
        self.assertEqual(client.calls, ["OFF-018"])
        got = self.cache.lookup("OFF-018")
        self.assertEqual(got.checked_at, old.checked_at)
        self.assertEqual(got.expires_at, old.expires_at)
        # Disabled cache also ignores previous failure diagnostics for scheduling.
        client2 = RecordingClient(handler=lambda code, stop: QueryOutcome(OUTCOME_NOT_FOUND))
        scheduler2 = self.scheduler(client2, settings=settings)
        scheduler2.plan(self.items())
        scheduler2.run()
        self.assertEqual(client2.calls, ["OFF-018"])

    def test_corrupt_candidate_row_degrades_to_network_not_not_found(self):
        self.video("BAD-019.mp4")
        self.cache.store("BAD-019", STATUS_FOUND, (Candidate("bad", "https://p/bad", "https://p/bad.srt"),), ttl_seconds=3600)
        self.cache.connection.execute("UPDATE search_cache SET candidates_json='{bad' WHERE code='BAD-019'")
        self.cache.connection.commit()
        client = RecordingClient(handler=lambda code, stop: QueryOutcome(OUTCOME_NOT_FOUND))
        scheduler = self.scheduler(client)
        items = self.items()
        planner = scheduler.plan(items)
        self.assertIn("降级", planner.cache_warning)
        self.assertEqual((planner.network_tasks_total, planner.cache_hits), (1, 0))
        stats = scheduler.run()
        self.assertEqual(client.calls, ["BAD-019"])
        self.assertEqual(stats.not_found, 1)
        self.assertIn("未搜索到", items[0].status)
        # Degraded batch never overwrites or deletes the bad row.
        self.cache.connection.execute("UPDATE search_cache SET candidates_json='{bad' WHERE code='BAD-019'")
        self.cache.connection.commit()
        self.assertIn("降级", stats.cache_warning)

    def test_partial_candidate_result_is_usable_but_never_cached_and_next_run_retries(self):
        self.video("PAR-020.mp4")
        accepted = Candidate("PAR-020.zh", "https://p/ok", "https://p/ok.srt")
        client = RecordingClient(handler=lambda code, stop: QueryOutcome(
            OUTCOME_PARTIAL, (accepted,), error="1 detail failed", failed_details=1
        ))
        scheduler = self.scheduler(client)
        items = self.items()
        scheduler.plan(items)
        stats = scheduler.run()
        self.assertEqual((stats.found, stats.not_found, stats.failed, stats.partial), (0, 0, 1, 1))
        self.assertEqual(len(items[0].candidates), 1)
        self.assertIn("候选查询失败", items[0].status)
        self.assertIsNone(self.cache.lookup("PAR-020"))
        self.assertIsNotNone(self.cache.lookup_error("PAR-020"))
        client2 = RecordingClient()
        scheduler2 = self.scheduler(client2)
        items2 = self.items()
        planned2 = scheduler2.plan(items2)
        self.assertEqual(planned2.retry_codes, 1)
        scheduler2.run()
        self.assertEqual(client2.calls, ["PAR-020"])
        self.assertEqual(self.cache.lookup("PAR-020").status, STATUS_FOUND)


class ConcurrencyCancellationAndStatsTests(SchedulerTestCase):
    def test_never_more_than_max_concurrency_tasks_run_and_same_code_once(self):
        for i in range(12):
            self.video(f"CON-{i:03d}.mp4")
        active = 0
        peak = 0
        lock = threading.Lock()

        def handler(code, stop):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.045)
            with lock:
                active -= 1
            return QueryOutcome(OUTCOME_NOT_FOUND)

        client = RecordingClient(handler=handler)
        settings = SearchSettings(max_concurrency=3)
        scheduler = self.scheduler(client, settings=settings)
        items = self.items(recursive=False)
        scheduler.plan(items)
        stats = scheduler.run()
        self.assertLessEqual(peak, 3)
        self.assertGreaterEqual(peak, 2)
        self.assertEqual(stats.completed, 12)
        self.assertEqual(len(client.calls), 12)
        self.assertEqual(len(set(client.calls)), 12)

    def test_eta_is_estimating_until_samples_then_uses_elapsed_throughput(self):
        for i in range(3):
            self.video(f"ETA-{i:03d}.mp4")
        mono = [0.0]

        def clock():
            return mono[0]

        def handler(code, stop):
            mono[0] += 1.0
            return QueryOutcome(OUTCOME_NOT_FOUND)

        client = RecordingClient(handler=handler)
        scheduler = SearchScheduler(
            self.cache, SearchSettings(max_concurrency=1), client,
            local_checker=app.local_skip_decision, monotonic=clock,
        )
        items = self.items(recursive=False)
        planned = scheduler.plan(items)
        self.assertIsNone(planned.eta_seconds)
        seen = []

        def update(item):
            snap = scheduler.snapshot()
            seen.append((snap.completed, snap.eta_seconds, snap.elapsed_seconds))

        final = scheduler.run(on_item_update=update)
        self.assertEqual(seen[0][0], 1)
        self.assertIsNone(seen[0][1])
        self.assertEqual(seen[1][0], 2)
        self.assertAlmostEqual(seen[1][1], 1.0)  # one task left / one task per second
        self.assertEqual(seen[2][1], 0.0)
        self.assertEqual(final.eta_seconds, 0.0)
        self.assertEqual(final.elapsed_seconds, 3.0)

    def test_user_cancel_stops_new_work_and_retries_and_marks_remaining_cancelled(self):
        for i in range(6):
            self.video(f"CAN-{i:03d}.mp4")
        first_started = threading.Event()
        calls = []
        lock = threading.Lock()

        def handler(code, stop):
            with lock:
                calls.append(code)
            first_started.set()
            while not stop():
                time.sleep(0.005)
            return QueryOutcome(OUTCOME_CANCELLED)

        client = RecordingClient(handler=handler)
        scheduler = self.scheduler(client, settings=SearchSettings(max_concurrency=1))
        items = self.items(recursive=False)
        scheduler.plan(items)
        box = {}
        thread = threading.Thread(target=lambda: box.setdefault("stats", scheduler.run()))
        thread.start()
        self.assertTrue(first_started.wait(2))
        scheduler.cancel()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        stats = box["stats"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(stats.cancelled, 6)
        self.assertEqual(stats.completed, 6)
        self.assertTrue(all(item.status == "已取消" for item in items))
        self.assertEqual(self.cache.stats().total, 0)
        self.assertIsNone(self.cache.lookup(calls[0]))

    def test_inflight_success_may_finish_after_cancel_and_is_cached(self):
        self.video("FIN-021.mp4")
        self.video("FIN-022.mp4")
        started = threading.Event()

        def handler(code, stop):
            started.set()
            time.sleep(0.08)  # simulates an already-sent request finishing
            return self.found(code)

        client = RecordingClient(handler=handler)
        scheduler = self.scheduler(client, settings=SearchSettings(max_concurrency=1))
        items = self.items(recursive=False)
        scheduler.plan(items)
        box = {}
        thread = threading.Thread(target=lambda: box.setdefault("stats", scheduler.run()))
        thread.start()
        self.assertTrue(started.wait(2))
        scheduler.cancel()
        thread.join(3)
        stats = box["stats"]
        self.assertEqual(len(client.calls), 1)
        self.assertEqual((stats.found, stats.cancelled), (1, 1))
        code = client.calls[0]
        self.assertEqual(self.cache.lookup(code).status, STATUS_FOUND)
        statuses = {item.status for item in items}
        self.assertIn("找到 1 个中文来源字幕", statuses)
        self.assertIn("已取消", statuses)

    def test_cancel_before_run_sends_no_requests(self):
        self.video("PRE-023.mp4")
        client = RecordingClient()
        scheduler = self.scheduler(client)
        items = self.items()
        scheduler.plan(items)
        scheduler.cancel()
        stats = scheduler.run()
        self.assertEqual(client.calls, [])
        self.assertEqual(stats.cancelled, 1)
        self.assertEqual(items[0].status, "已取消")

    def test_single_task_exception_does_not_stop_other_tasks(self):
        for code in ("GOO-024", "BAD-025", "GOO-026"):
            self.video(f"{code}.mp4")

        def handler(code, stop):
            if code == "BAD-025":
                raise RuntimeError("unexpected client bug")
            return self.found(code)

        client = RecordingClient(handler=handler)
        scheduler = self.scheduler(client)
        items = self.items(recursive=False)
        scheduler.plan(items)
        stats = scheduler.run()
        self.assertEqual((stats.found, stats.failed, stats.completed), (2, 1, 3))
        bad = next(item for item in items if item.code == "BAD-025")
        self.assertEqual(bad.status, "查询失败，可重试")
        self.assertIn("unexpected client bug", bad.error)
        self.assertIsNone(self.cache.lookup("BAD-025"))
        self.assertIsNotNone(self.cache.lookup("GOO-024"))

    def test_access_restriction_aborts_all_pending_network_work(self):
        for i in range(4):
            self.video(f"BLK-{i:03d}.mp4")

        def handler(code, stop):
            if code == "BLK-000":
                return QueryOutcome(OUTCOME_ERROR, error="网站返回 HTTP 403（访问受限）", access_restricted=True)
            return QueryOutcome(OUTCOME_FOUND, (Candidate("should not run", "https://p/x", "https://p/x.srt"),))

        client = RecordingClient(handler=handler)
        scheduler = self.scheduler(client, settings=SearchSettings(max_concurrency=1))
        items = self.items(recursive=False)
        scheduler.plan(items)
        stats = scheduler.run()
        self.assertEqual(client.calls, ["BLK-000"])
        self.assertEqual((stats.failed, stats.blocked, stats.completed), (4, 4, 4))
        self.assertTrue(all("网站访问受限" in item.status for item in items))
        self.assertEqual(self.cache.stats().total, 0)

    def test_total_elapsed_and_final_eta_are_reported(self):
        self.video("ELP-027.mp4")
        client = RecordingClient(delay=0.04)
        scheduler = self.scheduler(client)
        items = self.items()
        scheduler.plan(items)
        stats = scheduler.run()
        self.assertGreaterEqual(stats.elapsed_seconds, 0.035)
        self.assertEqual(stats.eta_seconds, 0.0)
        self.assertEqual(stats.completed, 1)
        self.assertEqual(scheduler.snapshot().elapsed_seconds, stats.elapsed_seconds)

    def test_started_callback_reports_searching_before_worker_finishes(self):
        self.video("RUN-028.mp4")
        release = threading.Event()
        entered = threading.Event()

        def handler(code, stop):
            entered.set()
            release.wait(2)
            return self.found(code)

        client = RecordingClient(handler=handler)
        scheduler = self.scheduler(client, settings=SearchSettings(max_concurrency=1))
        items = self.items()
        scheduler.plan(items)
        started = []
        completed = []
        box = {}
        thread = threading.Thread(target=lambda: box.setdefault(
            "stats", scheduler.run(
                on_item_update=lambda item: completed.append(item.status),
                on_item_started=lambda item: started.append((item.code, item.status)),
            )
        ))
        thread.start()
        self.assertTrue(entered.wait(2))
        self.assertEqual(started, [("RUN-028", "正在搜索")])
        self.assertEqual(items[0].status, "正在搜索")
        release.set()
        thread.join(3)
        self.assertEqual(completed, ["找到 1 个中文来源字幕"])
        self.assertEqual(box["stats"].found, 1)

    def test_live_statistics_format_eta_small_samples_and_throttle_message(self):
        stats = app.SearchStats(
            total_videos=1000, local_skipped=180, cache_hits=800,
            network_tasks_total=4, completed=1, found=1, active_requests=3,
            adaptive_concurrency=1, configured_concurrency=3, pause_remaining=30.2,
            elapsed_seconds=5.0, eta_seconds=None,
        )
        labels = app.format_search_stats(stats)
        self.assertIn("扫描视频：1000", labels["scan"])
        self.assertIn("本地跳过：180", labels["scan"])
        self.assertIn("缓存命中：800", labels["scan"])
        self.assertIn("待联网查询：4", labels["scan"])
        self.assertIn("已完成：1 / 4 个番号", labels["progress"])
        self.assertIn("正在估算", labels["live"])
        self.assertIn("当前并发：3", labels["live"])
        self.assertIn("自适应上限 1 / 设置 3", labels["live"])
        self.assertIn("网站请求受限，正在等待 31 秒后恢复；当前并发已调整为 1", labels["message"])
        stats.eta_seconds = 5.0
        self.assertIn("预计剩余时间：00:00:05", app.format_search_stats(stats)["live"])


if __name__ == "__main__":
    unittest.main()
