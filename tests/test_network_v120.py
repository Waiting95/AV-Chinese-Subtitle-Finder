from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import URLError
from urllib.parse import parse_qs, quote, urlsplit

import subtitle_finder as app
from rate_limiter import AdaptiveRateLimiter
from search_cache import Candidate, SearchCache
from search_scheduler import QueryOutcome, SearchScheduler
from settings import SearchSettings
try:  # unittest discover -s tests puts tests/ itself on sys.path
    from v120_helpers import FakeNetwork, http_error, make_detail_page, make_search_page, response
except ModuleNotFoundError:  # python -m unittest tests.test_network_v120 from project root
    from tests.v120_helpers import FakeNetwork, http_error, make_detail_page, make_search_page, response


def search_url(code):
    return app.BASE + "index.php?search=" + quote(code)


class PageValidationTests(unittest.TestCase):
    def test_valid_search_page_rows_and_chinese_origin_filter(self):
        code = "ABC-123"
        page = make_search_page(code, [
            ("/subs/1/abc-other.html", "ABC-123 English", "translated from English"),
            ("/subs/2/abc.html", "ABC-123.zh", "translated from Chinese"),
            ("/subs/3/not-code.html", "OTHER-999", "translated from Chinese"),
        ])
        rows = app.validate_search_page(page, code)
        self.assertEqual(len(rows), 3)
        accepted = app.search_results_from_rows(rows, code)
        self.assertEqual([(c.title, c.page_url) for c in accepted], [("ABC-123.zh", app.BASE + "subs/2/abc.html")])
        self.assertEqual(len(app.validate_search_page(make_search_page(code), code)), 0)

    def test_detail_page_fills_only_chinese_anchors(self):
        original = Candidate("ABC-123", app.BASE + "subs/1/abc.html")
        result = app.parse_detail_page(make_detail_page("ABC-123"), original)
        self.assertIs(result, original)
        self.assertEqual(result.zh_url, app.BASE + "subs/1/example-zh-CN.srt")
        self.assertEqual(result.tw_url, app.BASE + "subs/1/example-zh-TW.srt")
        only_tw = app.parse_detail_page(make_detail_page("ABC-123", zh=False), Candidate("ABC-123", "p"))
        self.assertIsNone(only_tw.zh_url)
        self.assertTrue(only_tw.tw_url.endswith("-zh-TW.srt"))

    def test_http_200_abnormal_search_pages_are_errors_not_zero_results(self):
        code = "ABC-123"
        valid = make_search_page(code, [("/subs/1/a.html", "ABC-123", "translated from Chinese")])
        invalid_pages = {
            "empty": b"",
            "whitespace": b"   \r\n ",
            "plain html": b"<html><body>hello</body></html>",
            "homepage": b"<html><title>Subtitle Cat - Latest subtitles</title><h2>Latest subtitles</h2></html>",
            "unrelated": make_search_page("OTHER-999"),
            "declared count mismatch": valid.replace(b"1 subtitles found", b"2 subtitles found"),
            "missing heading": valid.replace(b"1 subtitles found", b"results"),
            "missing form": valid.replace(b"<form", b"<div").replace(b"</form>", b"</div>"),
            "wrong input query": valid.replace(b'value="ABC-123"', b'value="OTHER-999"'),
        }
        for label, data in invalid_pages.items():
            with self.subTest(label=label), self.assertRaises(app.PageFormatError):
                app.validate_search_page(data, code)
        for label, data in {
            "cloudflare": b"<html><title>Just a moment...</title><body>cf-chl-check</body></html>",
            "captcha": b"<html><title>Subtitle Cat</title><body>Please solve g-recaptcha verify you are human</body></html>",
            "access denied": b"<html><title>Access Denied</title></html>",
            "maintenance": b"<html><title>Site maintenance</title><body>under maintenance</body></html>",
        }.items():
            with self.subTest(label=label), self.assertRaises(app.AccessRestrictedError):
                app.validate_search_page(data, code)

    def test_detail_abnormal_pages_are_errors_and_candidate_without_chinese_is_normal(self):
        original = Candidate("ABC-123", app.BASE + "subs/1/abc.html")
        for data in (b"", b"<html>hello</html>", b"<title>Subtitle Cat</title><p>no downloads</p>"):
            with self.subTest(data=data), self.assertRaises(app.PageFormatError):
                app.parse_detail_page(data, Candidate("ABC-123", "p"))
        with self.assertRaises(app.AccessRestrictedError):
            app.parse_detail_page(b"<html><title>Just a moment...</title></html>", Candidate("x", "p"))
        normal_no_chinese = app.parse_detail_page(make_detail_page("ABC-123", zh=False, tw=False), original)
        self.assertIsNone(normal_no_chinese.zh_url)
        self.assertIsNone(normal_no_chinese.tw_url)


class ClientTests(unittest.TestCase):
    def client(self, *, max_concurrency=3, extra_retries=2, retry_delay=0.002):
        self.limiter = AdaptiveRateLimiter(
            max_concurrency, 0.0, base_backoff=0.002, max_backoff=0.008,
            random_func=lambda: 0.5, recovery_successes=3,
        )
        return app.SubtitleCatClient(
            self.limiter, extra_retries=extra_retries, retry_base_delay=retry_delay,
            random_func=lambda: 0.5,
        )

    @staticmethod
    def found_handler(codes=("ABC-123",)):
        codes = set(codes)

        def handler(url):
            parts = urlsplit(url)
            if parts.path.endswith("index.php"):
                code = parse_qs(parts.query).get("search", [""])[0]
                if code in codes:
                    return response(make_search_page(code, [
                        (f"/subs/1/{code}.html", f"{code}.zh", "translated from Chinese"),
                    ]))
                return response(make_search_page(code))
            if parts.path.endswith(".html"):
                return response(make_detail_page(parts.path.rsplit("/", 1)[-1][:-5]))
            return response(b"not found", status=404)

        return handler

    def test_found_filters_origin_and_returns_verified_links(self):
        code = "ABC-123"
        entries = [
            ("/subs/1/english.html", f"{code} English", "translated from English"),
            ("/subs/2/wrongcode.html", "OTHER-999", "translated from Chinese"),
            ("/subs/3/chinese-a.html", f"{code} A", "translated from Chinese"),
            ("/subs/4/chinese-b.html", f"{code} B", "translated from Chinese"),
        ]

        def handler(url):
            if "index.php" in url:
                return response(make_search_page(code, entries))
            name = urlsplit(url).path.rsplit("/", 1)[-1]
            return response(make_detail_page(name[:-5]))

        client = self.client()
        network = FakeNetwork(handler)
        with patch.object(app, "urlopen", network):
            outcome = client.query(code, lambda: False)
        self.assertEqual(outcome.status, "FOUND")
        self.assertEqual(outcome.failed_details, 0)
        self.assertEqual(len(outcome.candidates), 2)
        self.assertTrue(all(c.zh_url.endswith("-zh-CN.srt") for c in outcome.candidates))
        # Newest search page + only the two Chinese-origin candidates; origin
        # never gets widened just because another language has zh links.
        self.assertEqual(network.count, 3)
        self.assertTrue(all("english" not in url and "wrongcode" not in url for url in network.calls))

    def test_normal_zero_or_no_eligible_is_not_found_without_detail_requests(self):
        for entries in (
            [],
            [("/subs/1/e.html", "ABC-123", "translated from English")],
            [("/subs/2/e.html", "OTHER-999", "translated from Chinese")],
        ):
            with self.subTest(entries=entries):
                client = self.client()
                network = FakeNetwork(lambda url, entries=entries: response(make_search_page("ABC-123", entries)))
                with patch.object(app, "urlopen", network):
                    outcome = client.query("ABC-123", lambda: False)
                self.assertEqual(outcome.status, "NOT_FOUND")
                self.assertEqual(network.count, 1)

    def test_normal_detail_without_chinese_links_is_complete_not_found(self):
        def handler(url):
            if "index.php" in url:
                return response(make_search_page("ABC-123", [
                    ("/subs/1/e.html", "ABC-123.zh", "translated from Chinese"),
                ]))
            return response(make_detail_page("ABC-123.zh", zh=False, tw=False))

        client = self.client()
        network = FakeNetwork(handler)
        with patch.object(app, "urlopen", network):
            outcome = client.query("ABC-123", lambda: False)
        self.assertEqual(outcome.status, "NOT_FOUND")
        self.assertEqual(network.count, 2)

    def test_abnormal_http_200_returns_error_and_is_not_negative(self):
        normal_with_one_row = make_search_page("ABC-123", [
            ("/subs/1/e.html", "ABC-123", "translated from Chinese"),
        ])
        for data in (
            b"", b"<html><body>blank</body></html>",
            make_search_page("WRONG-999"),
            normal_with_one_row.replace(b"1 subtitles found", b"9 subtitles found"),
        ):
            with self.subTest(data=data[:50]):
                client = self.client()
                network = FakeNetwork(lambda url, data=data: response(data))
                with patch.object(app, "urlopen", network):
                    outcome = client.query("ABC-123", lambda: False)
                self.assertEqual(outcome.status, "ERROR", outcome)
                self.assertEqual(network.count, 1)  # parser errors are not retried as timeouts

    def test_partial_detail_failure_is_partial_and_all_detail_failure_is_error(self):
        def handler(url, fail_paths):
            if "index.php" in url:
                return response(make_search_page("ABC-123", [
                    ("/subs/1/good.html", "ABC-123 A", "translated from Chinese"),
                    ("/subs/2/bad.html", "ABC-123 B", "translated from Chinese"),
                ]))
            if any(path in url for path in fail_paths):
                return http_error(url, 500)
            return response(make_detail_page("ABC-123"))

        client = self.client(max_concurrency=3)
        network = FakeNetwork(lambda url: handler(url, {"/subs/2/bad.html"}))
        with patch.object(app, "urlopen", network):
            outcome = client.query("ABC-123", lambda: False)
        self.assertEqual(outcome.status, "PARTIAL")
        self.assertEqual(len(outcome.candidates), 1)
        self.assertEqual(outcome.failed_details, 1)
        self.assertIn("1 个候选详情页查询失败", outcome.error)
        # one search + one good detail + three attempts for the 500 detail
        self.assertEqual(network.count, 5)

        client2 = self.client(extra_retries=0)
        network2 = FakeNetwork(lambda url: handler(url, {"/subs/1/good.html", "/subs/2/bad.html"}))
        with patch.object(app, "urlopen", network2):
            outcome2 = client2.query("ABC-123", lambda: False)
        self.assertEqual(outcome2.status, "ERROR")
        self.assertEqual(outcome2.candidates, ())
        self.assertEqual(outcome2.failed_details, 2)
        self.assertIn("2 个候选详情页查询失败", outcome2.error)

    def test_http_403_is_access_restricted_and_not_retried(self):
        client = self.client()
        network = FakeNetwork(lambda url: http_error(url, 403))
        with patch.object(app, "urlopen", network):
            outcome = client.query("ABC-123", lambda: False)
        self.assertEqual(outcome.status, "ERROR")
        self.assertTrue(outcome.access_restricted)
        self.assertIn("403", outcome.error)
        self.assertEqual(network.count, 1)
        self.assertEqual(self.limiter.snapshot().current_limit, 3)

    def test_captcha_200_on_detail_is_access_restricted(self):
        def handler(url):
            if "index.php" in url:
                return response(make_search_page("ABC-123", [
                    ("/subs/1/e.html", "ABC-123.zh", "translated from Chinese"),
                ]))
            return response(b"<html><title>Just a moment...</title><body>cf-chl</body></html>")

        client = self.client()
        network = FakeNetwork(handler)
        with patch.object(app, "urlopen", network):
            outcome = client.query("ABC-123", lambda: False)
        self.assertEqual(outcome.status, "ERROR")
        self.assertTrue(outcome.access_restricted)
        self.assertEqual(network.count, 2)

    def test_429_honours_retry_after_and_lowers_concurrency(self):
        calls = [0]

        def handler(url):
            calls[0] += 1
            if calls[0] == 1:
                return http_error(url, 429, {"Retry-After": "0.08"})
            return response(make_search_page("ABC-123"))

        client = self.client()
        network = FakeNetwork(handler)
        started = time.monotonic()
        with patch.object(app, "urlopen", network):
            outcome = client.query("ABC-123", lambda: False)
        elapsed = time.monotonic() - started
        self.assertEqual(outcome.status, "NOT_FOUND")
        self.assertEqual(network.count, 2)
        self.assertGreaterEqual(elapsed, 0.065)
        snapshot = self.limiter.snapshot()
        self.assertEqual(snapshot.current_limit, 2)
        self.assertEqual(snapshot.throttle_count, 1)

    def test_503_exhausts_bounded_retries_and_steps_down_to_one(self):
        client = self.client()
        network = FakeNetwork(lambda url: http_error(url, 503, {"Retry-After": "0"}))
        with patch.object(app, "urlopen", network):
            outcome = client.query("ABC-123", lambda: False)
        self.assertEqual(outcome.status, "ERROR")
        self.assertFalse(outcome.access_restricted)
        self.assertIn("已重试 2 次", outcome.error)
        self.assertEqual(network.count, 3)
        snapshot = self.limiter.snapshot()
        self.assertEqual(snapshot.current_limit, 1)
        self.assertEqual(snapshot.throttle_count, 3)
        self.assertEqual(snapshot.active, 0)

    def test_transient_500_and_timeout_retry_at_most_extra_then_succeed_or_error(self):
        state = {"calls": 0}

        def handler(url):
            state["calls"] += 1
            if state["calls"] == 1:
                return http_error(url, 500)
            return response(make_search_page("ABC-123"))

        client = self.client()
        network = FakeNetwork(handler)
        with patch.object(app, "urlopen", network):
            outcome = client.query("ABC-123", lambda: False)
        self.assertEqual(outcome.status, "NOT_FOUND")
        self.assertEqual(network.count, 2)
        self.assertEqual(self.limiter.snapshot().current_limit, 3)

        client2 = self.client()
        network2 = FakeNetwork(lambda url: URLError("timed out"))
        with patch.object(app, "urlopen", network2):
            outcome2 = client2.query("ABC-123", lambda: False)
        self.assertEqual(outcome2.status, "ERROR")
        self.assertIn("已重试 2 次", outcome2.error)
        self.assertIn("timed out", outcome2.error)
        self.assertEqual(network2.count, 3)

    def test_retry_after_on_other_error_status_is_also_global(self):
        calls = [0]

        def handler(url):
            calls[0] += 1
            if calls[0] == 1:
                return http_error(url, 500, {"Retry-After": "0.07"})
            return response(make_search_page("ABC-123"))

        client = self.client()
        network = FakeNetwork(handler)
        started = time.monotonic()
        with patch.object(app, "urlopen", network):
            outcome = client.query("ABC-123", lambda: False)
        elapsed = time.monotonic() - started
        self.assertEqual(outcome.status, "NOT_FOUND")
        self.assertEqual(network.count, 2)
        self.assertGreaterEqual(elapsed, 0.06)
        self.assertEqual(self.limiter.snapshot().current_limit, 2)

    def test_retry_and_download_attempts_go_through_the_same_rate_limiter(self):
        limiter = AdaptiveRateLimiter(1, min_interval=0.035, base_backoff=0.001, max_backoff=0.002)
        client = app.SubtitleCatClient(limiter, extra_retries=2, retry_base_delay=0.0)
        state = {"calls": 0}

        def handler(url):
            state["calls"] += 1
            if state["calls"] == 1:
                return http_error(url, 503, {"Retry-After": "0"})
            if state["calls"] == 2:
                return response(make_search_page("ABC-123"))
            return response(b"1\n00:00:01,000 --> 00:00:02,000\nhello\n")

        network = FakeNetwork(handler)
        with patch.object(app, "urlopen", network):
            outcome = client.query("ABC-123", lambda: False)
            data = client.fetch_for_download("https://example.test/retry-test.srt", lambda: False)
        self.assertEqual(outcome.status, "NOT_FOUND")
        self.assertIn(b"00:00:01,000", data)
        self.assertEqual(network.count, 3)
        gaps = [b - a for a, b in zip(network.call_times, network.call_times[1:])]
        self.assertEqual(len(gaps), 2)
        self.assertGreaterEqual(min(gaps), 0.025, gaps)
        self.assertEqual(limiter.snapshot().active, 0)
        self.assertEqual(limiter.snapshot().current_limit, 1)

    def test_download_fetch_404_and_410_are_stale_resource_errors_without_retry(self):
        for status in (404, 410):
            with self.subTest(status=status):
                client = self.client()
                network = FakeNetwork(lambda url, status=status: http_error(url, status))
                with patch.object(app, "urlopen", network):
                    with self.assertRaises(app.ResourceGoneError) as caught:
                        client.fetch_for_download("https://example.test/sub.srt", lambda: False)
                self.assertEqual(caught.exception.status, status)
                self.assertEqual(network.count, 1)

    def test_cancel_interrupts_a_throttled_request_before_retry(self):
        stop = threading.Event()
        limiter = AdaptiveRateLimiter(3, 0.0)
        client = app.SubtitleCatClient(limiter)
        network = FakeNetwork(lambda url: http_error(url, 429, {"Retry-After": "5"}))
        outcome = []
        with patch.object(app, "urlopen", network):
            thread = threading.Thread(target=lambda: outcome.append(client.query("ABC-123", stop.is_set)))
            thread.start()
            time.sleep(0.08)
            stop.set()
            thread.join(1.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(outcome[0].status, "CANCELLED")
        self.assertEqual(network.count, 1)

    def test_network_failure_does_not_reach_cache_or_negative_result(self):
        with TemporaryDirectory() as name:
            folder = Path(name)
            (folder / "NET-030.mp4").touch()
            cache = SearchCache(Path(name) / "cache.db")
            try:
                self.client()
                network = FakeNetwork(lambda url: response(b"<html>broken page</html>"))
                with patch.object(app, "urlopen", network):
                    scheduler = SearchScheduler(
                        cache, SearchSettings(), self.client(), local_checker=app.local_skip_decision,
                    )
                    items = app.scan_folder(folder)
                    scheduler.plan(items)
                    stats = scheduler.run()
                self.assertEqual((stats.failed, stats.not_found), (1, 0))
                self.assertIsNone(cache.lookup("NET-030"))
                self.assertIn("查询失败", items[0].status)
                self.assertEqual(network.count, 1)
            finally:
                cache.close()


if __name__ == "__main__":
    unittest.main()
