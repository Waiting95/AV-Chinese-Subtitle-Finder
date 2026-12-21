from contextlib import redirect_stdout
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import subtitle_finder as app
from search_cache import SearchCache
from settings import cache_path_for
try:
    from v120_helpers import FakeNetwork, make_detail_page, make_search_page, response
except ModuleNotFoundError:
    from tests.v120_helpers import FakeNetwork, make_detail_page, make_search_page, response


class CliV120Tests(unittest.TestCase):
    def test_cli_uses_cache_across_sessions_and_force_bypasses_it(self):
        with TemporaryDirectory() as name:
            base = Path(name)
            folder = base / "videos"
            folder.mkdir()
            (folder / "CLI-001-U.mp4").touch()
            data = base / "data"
            network = FakeNetwork(self._handler_for({"CLI-001"}))
            with patch.object(app, "urlopen", network), patch.object(app, "MIN_REQUEST_INTERVAL", 0.0):
                out = io.StringIO()
                with redirect_stdout(out):
                    app.run_cli(folder, False, False, data_dir=data)
                first = out.getvalue()
                self.assertEqual(network.count, 2)
                self.assertIn("CLI-001 | 新增番号", first)
                self.assertIn("找到 1 个中文来源字幕", first)
                self.assertIn("找到 1，未找到 0", first)
                self.assertTrue(cache_path_for(data).is_file())

                out = io.StringIO()
                with redirect_stdout(out):
                    app.run_cli(folder, False, False, data_dir=data)
                second = out.getvalue()
                self.assertEqual(network.count, 2)  # no new HTTP requests
                self.assertIn("CLI-001 | 缓存命中", second)
                self.assertIn("搜索结束 | 已完成 0/0 个番号", second)

                out = io.StringIO()
                with redirect_stdout(out):
                    app.run_cli(folder, False, False, data_dir=data, force=True)
                forced = out.getvalue()
                self.assertEqual(network.count, 4)
                self.assertIn("CLI-001 | 强制刷新", forced)
                self.assertIn("找到 1 个中文来源字幕", forced)

            cache = SearchCache(cache_path_for(data))
            try:
                self.assertEqual(cache.stats().found, 1)
            finally:
                cache.close()

    def test_cli_downloads_best_candidate_with_same_name_and_uses_limiter(self):
        with TemporaryDirectory() as name:
            base = Path(name)
            folder = base / "videos"
            folder.mkdir()
            video = folder / "CLI-002-U.mp4"
            video.touch()
            data = base / "data"
            srt = b"1\n00:00:01,000 --> 00:00:02,000\nhello\n"
            network = FakeNetwork(self._handler_for({"CLI-002"}, srt=srt))
            with patch.object(app, "urlopen", network), patch.object(app, "MIN_REQUEST_INTERVAL", 0.0):
                out = io.StringIO()
                with redirect_stdout(out):
                    app.run_cli(folder, False, True, data_dir=data)
                self.assertEqual(network.count, 3)  # search, detail, download
                self.assertEqual(video.with_suffix(".srt").read_bytes(), srt)
                self.assertIn("已保存：", out.getvalue())

    @staticmethod
    def _handler_for(codes, srt=b"not a real srt"):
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
                return response(make_detail_page("detail"))
            if parts.path.endswith(".srt"):
                return response(srt)
            return response(b"", status=404)

        return handler


if __name__ == "__main__":
    unittest.main()
