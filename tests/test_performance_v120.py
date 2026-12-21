import unittest

import benchmark_v120


class PerformanceAcceptanceTests(unittest.TestCase):
    """Real wall-clock run with the production 0.5 s spacing and 3 workers.

    The transport is entirely local; no request reaches Subtitle Cat.  Its
    simulated latency is long enough for three HTTP requests to overlap.
    """

    def test_1000_video_incremental_cache_scenario_with_mock_network(self):
        result = benchmark_v120.run_benchmark()
        first = result["first_pass"]
        second = result["second_pass"]
        first_stats = first["stats"]
        second_stats = second["stats"]
        self.assertEqual(result["scenario"]["videos"], 1000)
        self.assertEqual(first_stats["total_videos"], 1000)
        self.assertEqual(first_stats["local_skipped"], 180)
        self.assertEqual(first_stats["existing_subtitles"], 100)
        self.assertEqual(first_stats["embedded_subtitles"], 80)
        self.assertEqual(first_stats["cache_hits"], 800)
        self.assertEqual(first_stats["network_tasks_total"], 20)
        self.assertEqual(first_stats["found"], 20)
        self.assertEqual(first["http_requests_this_pass"], 40)
        self.assertEqual(first["site_snapshot"]["search_requests"], 20)
        self.assertEqual(first["site_snapshot"]["detail_requests"], 20)
        self.assertEqual(first["site_snapshot"]["peak_active_http_requests"], 3)
        self.assertGreaterEqual(first["site_snapshot"]["min_start_gap_seconds"], 0.48)
        self.assertEqual(second_stats["cache_hits"], 820)
        self.assertEqual(second_stats["network_tasks_total"], 0)
        self.assertEqual(second["http_requests_this_pass"], 0)
        # These are actual perf_counter measurements, not estimated values.
        self.assertGreater(first["total_seconds"], 19.0)
        self.assertGreater(first["run_seconds"], first["scan_seconds"])
        self.assertLess(second["total_seconds"], 2.0)
        # Print once in verbose runs so a local acceptance log captures timing.
        print(
            "\nPERF_V120 "
            + repr({
                "first_total_s": round(first["total_seconds"], 4),
                "first_run_s": round(first["run_seconds"], 4),
                "first_scan_s": round(first["scan_seconds"], 4),
                "first_plan_s": round(first["plan_seconds"], 4),
                "first_http": first["http_requests_this_pass"],
                "second_total_s": round(second["total_seconds"], 4),
                "second_http": second["http_requests_this_pass"],
                "peak_http": first["site_snapshot"]["peak_active_http_requests"],
                "min_gap_s": round(first["site_snapshot"]["min_start_gap_seconds"], 5),
            })
        )


if __name__ == "__main__":
    unittest.main()
