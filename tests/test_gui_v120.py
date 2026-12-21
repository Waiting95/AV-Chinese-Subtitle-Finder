"""PySide6 equivalents of v1.2's GUI behavior tests.

Tk was retired in v2.0.0.  These tests exercise the same user-visible business
scenarios through native widgets, while the scheduler/cache/filesystem logic is
still the same code the original tests protected.
"""

from __future__ import annotations

from contextlib import ExitStack
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QMessageBox

try:
    from qt_helpers import (
        by_original, close_window, make_window, qwait, scan_through_ui, select_items,
        wait_idle, wait_until,
    )
except ModuleNotFoundError:
    from tests.qt_helpers import (
        by_original, close_window, make_window, qwait, scan_through_ui, select_items,
        wait_idle, wait_until,
    )

import subtitle_finder as app
from search_cache import STATUS_FOUND, STATUS_NOT_FOUND, Candidate, SearchCache
from search_scheduler import OUTCOME_CANCELLED, QueryOutcome
from settings import SearchSettings, SettingsStore, cache_path_for, settings_path_for

try:
    from v120_helpers import (
        BlockingNetwork, FakeNetwork, http_error, make_detail_page, make_search_page, response,
    )
except ModuleNotFoundError:
    from tests.v120_helpers import (
        BlockingNetwork, FakeNetwork, http_error, make_detail_page, make_search_page, response,
    )


class GuiTestBase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.rootdir = Path(directory.name)
        self.folder = self.rootdir / "videos"; self.folder.mkdir()
        self.other = self.rootdir / "other"; self.other.mkdir()
        self.data = self.rootdir / "data"
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(app, "MIN_REQUEST_INTERVAL", 0.0))
        self.stack.enter_context(patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok))
        self.stack.enter_context(patch.object(QMessageBox, "critical", return_value=QMessageBox.StandardButton.Ok))
        self.queue_question = self.stack.enter_context(
            patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No)
        )
        self._windows = []

    def tearDown(self):
        for window in reversed(self._windows):
            try:
                close_window(window)
            except Exception:
                pass

    def video(self, name: str, content: bytes = b"video") -> Path:
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def window(self, data=None, **kwargs):
        window = make_window(self.data if data is None else data, **kwargs)
        self._windows.append(window)
        return window

    def network(self, handler) -> FakeNetwork:
        net = FakeNetwork(handler)
        self.stack.enter_context(patch.object(app, "urlopen", net))
        return net

    def _site_handler(self, found=("GUI-001",)):
        found = set(found)

        def handler(url):
            parts = urlsplit(url)
            if parts.path.endswith("index.php"):
                code = parse_qs(parts.query).get("search", [""])[0]
                if code in found:
                    return response(make_search_page(code, [
                        (f"/subs/1/{code}.html", f"{code}.zh", "translated from Chinese"),
                    ]))
                return response(make_search_page(code))
            if parts.path.endswith(".html"):
                return response(make_detail_page(parts.path.rsplit("/", 1)[-1][:-5]))
            return response(b"not found", status=404)

        return handler

    def _detail_page_with_download(self, title: str, zh_name: str) -> bytes:
        page = make_detail_page(title)
        return page.replace(b"example-zh-CN.srt", zh_name.encode("ascii"))

    def scan(self, window, folder=None):
        self.assertTrue(scan_through_ui(window, folder or self.folder))
        wait_idle(window)


class GuiTests(GuiTestBase):
    def test_gui_search_cache_statistics_force_buttons_and_second_scan_zero_network(self):
        self.video("GUI-001-U.mp4"); self.video("GUI-001-U-LTX.mp4"); self.video("NONE-002.mp4")
        local_srt = self.video("LOCAL-003.mp4"); local_srt.with_suffix(".srt").touch()
        self.video("EMBED-004-C.mp4"); self.video("未知文件名.mp4")
        net = self.network(self._site_handler())
        w = self.window()
        with patch("ui.main_window.QFileDialog.getExistingDirectory", return_value=str(self.folder)):
            w.choose_folder()
        self.assertTrue(wait_idle(w))
        self.assertEqual(len(w.model.items), 6)
        rows = by_original(w)
        self.assertEqual(w.toolbar.filter_actions["all"].text(), "全部视频（6）")
        self.assertTrue(w.toolbar.act_rename_all.text().startswith("重命名全部可处理视频（"))
        self.assertEqual(w.sidebar.task.state_label.text(), "未开始")
        self.assertEqual(w.sidebar.buttons["pending"].count, 3)
        self.assertEqual(w.sidebar.buttons["skipped"].count, 3)

        w.toolbar.act_search_all.trigger()
        self.assertTrue(wait_idle(w))
        stats = w.last_stats
        self.assertEqual((stats.network_tasks_total, stats.completed, stats.found, stats.not_found, stats.failed), (2, 2, 1, 1, 0))
        self.assertEqual((stats.cache_hits, stats.cache_hit_codes), (0, 0))
        self.assertEqual(len(net.calls), 3)
        self.assertEqual(rows["GUI-001-U.mp4"].query_mode, "新增番号")
        self.assertEqual(rows["GUI-001-U.mp4"].status, "找到 1 个中文来源字幕")
        self.assertEqual(rows["GUI-001-U-LTX.mp4"].status, "找到 1 个中文来源字幕")
        self.assertEqual(rows["NONE-002.mp4"].status, "未搜索到中文字幕")
        self.assertEqual(rows["LOCAL-003.mp4"].query_mode, "本地跳过")
        self.assertIn("同名字幕已存在", rows["LOCAL-003.mp4"].status)
        self.assertIn("视频标记含中文字幕", rows["EMBED-004-C.mp4"].status)
        self.assertIn("未识别", rows["未知文件名.mp4"].status)
        self.assertEqual(w.sidebar.buttons["candidates"].count, 2)
        self.assertEqual(w.sidebar.buttons["notfound"].count, 1)
        self.assertEqual(w.status_state_label.text(), "✓ 搜索完成")
        self.assertEqual([x.text() for x in w.status_fact_labels[:3]], ["找到 1", "未找到 1", "失败 0"])
        self.assertRegex(w.status_fact_labels[3].text(), r"^耗时 00:0[01]$")
        task = w.sidebar.task
        self.assertEqual(task.state_label.text(), "已完成")
        self.assertEqual(task.quick_values[0][1].text(), "2/2")
        self.assertEqual(task.tally_values[0][1].text(), "1")
        self.assertEqual(task.tally_values[1][1].text(), "1")
        self.assertEqual(task.ring.percent, 100.0)
        cache = w.session.cache
        self.assertEqual((cache.stats().total, cache.lookup("GUI-001").status, cache.lookup("NONE-002").status),
                         (2, STATUS_FOUND, STATUS_NOT_FOUND))

        # The very next scan/batch uses the cache: no network and zero network tasks.
        w.toolbar.act_search_all.trigger()
        self.assertTrue(wait_idle(w))
        second = w.last_stats
        self.assertEqual((second.network_tasks_total, second.cache_hits, second.cache_hit_codes), (0, 3, 2))
        self.assertEqual(len(net.calls), 3)
        rows = by_original(w)
        for name in ("GUI-001-U.mp4", "GUI-001-U-LTX.mp4", "NONE-002.mp4"):
            self.assertEqual(rows[name].query_mode, "缓存命中")
        self.assertIn("缓存，剩余", rows["NONE-002.mp4"].status)
        self.assertEqual(w.sidebar.buttons["candidates"].count, 2)
        self.assertIn("缓存命中 2 个番号 · 3 个视频", w.sidebar.task.note.text())
        self.assertEqual(w.status_state_label.text(), "✓ 搜索完成")

        # Force selected ignores cache for both videos sharing GUI-001.
        select_items(w, [rows["GUI-001-U-LTX.mp4"]])
        self.assertTrue(w.toolbar.act_force_selected.isEnabled())
        before = len(net.calls)
        w.toolbar.act_force_selected.trigger()
        self.assertTrue(wait_idle(w))
        self.assertEqual(len(net.calls) - before, 2)
        requested = [parse_qs(urlsplit(u).query).get("search", [""])[0] for u in net.calls[before:] if "index.php" in u]
        self.assertEqual(requested, ["GUI-001"])
        rows = by_original(w)
        self.assertEqual(rows["GUI-001-U-LTX.mp4"].query_mode, "强制刷新")
        self.assertEqual(rows["GUI-001-U.mp4"].query_mode, "强制刷新")
        self.assertEqual(rows["NONE-002.mp4"].query_mode, "缓存命中")

        # Force all bypasses all valid entries, but still deduplicates one code per group.
        before = len(net.calls)
        w.toolbar.act_force_all.trigger()
        self.assertTrue(wait_idle(w))
        requested = [parse_qs(urlsplit(u).query).get("search", [""])[0] for u in net.calls[before:] if "index.php" in u]
        self.assertEqual(set(requested), {"GUI-001", "NONE-002"})
        self.assertEqual(len(net.calls), 8)
        self.assertEqual(w._phase, "complete")
        self.assertEqual(w.toolbar.search_btn.isEnabled(), True)

    def test_gui_settings_validation_restore_defaults_save_and_cross_run_persistence(self):
        w = self.window()
        w.open_settings(); dlg = w._settings_dialog
        self.assertIsNotNone(dlg); qwait(40)
        self.assertEqual([dlg.fields[k].text() for k in ("days", "hours", "concurrency")], ["7", "24", "3"])
        self.assertTrue(dlg.cache_enabled.isChecked())
        self.assertEqual(dlg.cache_labels["total"].text(), "0 条")
        self.assertFalse(settings_path_for(self.data).exists())
        dlg.fields["days"].setText("0")
        dlg.save_btn.click(); qwait(30)
        self.assertTrue(dlg.field_error.isVisible())
        self.assertTrue(dlg.isVisible())
        self.assertFalse(settings_path_for(self.data).exists())
        self.assertEqual(dlg.fields["days"].property("invalid"), "true")
        dlg.restore_btn.click(); qwait(20)
        self.assertEqual([dlg.fields[k].text() for k in ("days", "hours", "concurrency")], ["7", "24", "3"])
        self.assertFalse(settings_path_for(self.data).exists())
        dlg.cache_enabled.setChecked(False)
        for key, value in (("days", "9"), ("hours", "12"), ("concurrency", "5")):
            dlg.fields[key].setText(value)
        self.assertFalse(dlg.fields["days"].isEnabled())
        dlg.save_btn.click(); qwait(80)
        self.assertFalse(dlg.isVisible())
        saved = SettingsStore(settings_path_for(self.data)).load()
        self.assertEqual(saved, SearchSettings(False, 9, 12, 5))
        raw = json.loads(settings_path_for(self.data).read_text(encoding="utf-8"))
        self.assertEqual(raw["schema_version"], 1)
        self.assertTrue(cache_path_for(self.data).is_file())
        before = settings_path_for(self.data).read_bytes()

        w2 = self.window()
        w2.open_settings(); dlg2 = w2._settings_dialog; qwait(30)
        self.assertEqual([dlg2.fields[k].text() for k in ("days", "hours", "concurrency")], ["9", "12", "5"])
        self.assertFalse(dlg2.cache_enabled.isChecked())
        dlg2.restore_btn.click(); qwait(20)
        self.assertEqual([dlg2.fields[k].text() for k in ("days", "hours", "concurrency")], ["7", "24", "3"])
        self.assertEqual(settings_path_for(self.data).read_bytes(), before)
        dlg2.reject(); qwait(40)
        self.assertIsNone(w2._settings_dialog)
        self.assertEqual(settings_path_for(self.data).read_bytes(), before)

    def test_gui_clear_cache_requires_confirmation_and_never_touches_files(self):
        video = self.video("SAFE-001.mp4", b"video bytes")
        srt = video.with_suffix(".srt"); srt.write_bytes(b"subtitle bytes")
        cache = SearchCache(cache_path_for(self.data))
        cache.store("SAFE-001", STATUS_FOUND, [Candidate("SAFE-001.zh", "https://p/a", "https://p/a.srt")], ttl_seconds=3600)
        cache.store("SAFE-002", STATUS_NOT_FOUND, ttl_seconds=3600)
        cache.record_error("SAFE-002", "diagnostic error")
        cache.close()
        w = self.window(); w.open_settings(); dlg = w._settings_dialog; qwait(40)
        dlg.nav.setCurrentRow(3); qwait(30)
        self.assertEqual(dlg.cache_labels["total"].text(), "2 条")
        self.assertEqual(dlg.cache_labels["found"].text(), "1 条")
        self.assertEqual(dlg.cache_labels["not_found"].text(), "1 条")
        from ui.dialogs import ConfirmDialog
        denied, accepted = QDialog.DialogCode.Rejected, QDialog.DialogCode.Accepted
        with patch.object(ConfirmDialog, "exec", side_effect=[denied, accepted, denied]) as confirm:
            dlg._clear_cache("not_found"); qwait(10)
            stats = w.session.cache.stats()
            self.assertEqual((stats.total, stats.not_found), (2, 1))
            dlg._clear_cache("not_found"); qwait(20)
            stats = w.session.cache.stats()
            self.assertEqual((stats.total, stats.found, stats.not_found), (1, 1, 0))
            self.assertEqual(dlg.cache_labels["total"].text(), "1 条")
            self.assertEqual(dlg.cache_labels["found"].text(), "1 条")
            self.assertEqual(dlg.cache_labels["not_found"].text(), "0 条")
            self.assertIsNotNone(w.session.cache.lookup_error("SAFE-002"))
            dlg._clear_cache("all"); qwait(10)
            self.assertEqual(w.session.cache.stats().total, 1)
        self.assertEqual(confirm.call_count, 3)
        self.assertEqual(video.read_bytes(), b"video bytes")
        self.assertEqual(srt.read_bytes(), b"subtitle bytes")
        # A fresh cache handle sees the same result and the original files survived.
        check = SearchCache(cache_path_for(self.data)); stats = check.stats(); check.close()
        self.assertEqual((stats.total, stats.found, stats.not_found), (1, 1, 0))

    def test_gui_cancel_search_stops_new_work_marks_cancelled_and_restores_controls(self):
        for i in range(5):
            self.video(f"CANCEL-{i:03d}.mp4")
        started = threading.Event(); calls = []; lock = threading.Lock()

        def fake_query(client, code, stop_check):
            with lock:
                calls.append(code)
            started.set()
            while not stop_check():
                time.sleep(0.01)
            return QueryOutcome(OUTCOME_CANCELLED)

        w = self.window()
        self.stack.enter_context(patch.object(app.SubtitleCatClient, "query", fake_query))
        self.scan(w)
        w.toolbar.act_search_all.trigger()
        self.assertTrue(wait_until(started.is_set, 4))
        self.assertTrue(wait_until(lambda: len(calls) >= 3, 4))
        self.assertTrue(w.busy); self.assertEqual(w.operation, "search")
        self.assertFalse(w.toolbar.search_btn.isEnabled())
        self.assertFalse(w.toolbar.act_force_all.isEnabled())
        self.assertFalse(w.toolbar.act_download_all.isEnabled())
        self.assertFalse(w.header.settings_btn.isEnabled())
        self.assertTrue(w.toolbar.cancel_btn.isVisible()); self.assertTrue(w.toolbar.cancel_btn.isEnabled())
        w.toolbar.cancel_btn.click()
        self.assertTrue(wait_idle(w))
        stats = w.last_stats
        self.assertEqual((stats.network_tasks_total, stats.completed, stats.cancelled), (5, 5, 5))
        self.assertEqual(len(calls), 3); self.assertEqual(len(set(calls)), 3)
        self.assertTrue(all(i.status == "已取消" for i in w.model.items))
        self.assertEqual(w.sidebar.task.state_label.text(), "已取消")
        self.assertIn("搜索已取消", w.status_state_label.text())
        self.assertFalse(w.toolbar.cancel_btn.isVisible())
        self.assertTrue(w.toolbar.search_btn.isEnabled())
        self.assertTrue(w.header.settings_btn.isEnabled())
        self.assertFalse(w.busy)
        self.assertEqual(w.session.cache.stats().total, 0)

    def test_gui_old_search_events_do_not_overwrite_a_newly_cleared_scan(self):
        self.video("OLD-001.mp4")
        (self.other / "NEW-002.mp4").write_bytes(b"new")
        started = threading.Event(); release = threading.Event()

        def fake_query(client, code, stop_check):
            started.set()
            release.wait(3)
            if stop_check():
                return QueryOutcome(OUTCOME_CANCELLED)
            return QueryOutcome(OUTCOME_FOUND, (Candidate("OLD-001.zh", "https://p/old", "https://p/old.srt"),))

        w = self.window()
        self.stack.enter_context(patch.object(app.SubtitleCatClient, "query", fake_query))
        self.scan(w)
        w.toolbar.act_search_all.trigger()
        self.assertTrue(wait_until(started.is_set, 4))
        # A new folder scan cannot start while the old worker is active; no overlap.
        self.assertFalse(w.scan())
        w.cancel_current(); release.set()
        self.assertTrue(wait_idle(w))
        w.pathbar.folder_edit.setText(str(self.other)); self.assertTrue(w.scan())
        self.assertTrue(wait_idle(w))
        self.assertEqual([i.video.name for i in w.model.items], ["NEW-002.mp4"])
        self.assertEqual(w.model.items[0].code, "NEW-002")
        self.assertEqual(w.model.items[0].candidates, [])
        self.assertEqual(w._selected_items()[0].video.name if w._selected_items() else None, "NEW-002.mp4")
        self.assertEqual(w.status_state_label.text(), "● 就绪")

    def test_gui_stale_cached_download_link_requeries_once_rematches_and_downloads(self):
        video = self.video("DL-001.mp4")
        srt_data = b"1\n00:00:01,000 --> 00:00:02,000\nhello\n"
        state = {"phase": False, "search": 0, "detail": 0, "old_download": 0, "new_download": 0}

        def handler(url):
            parts = urlsplit(url)
            if parts.path.endswith("index.php"):
                state["search"] += 1
                return response(make_search_page("DL-001", [("/subs/1/dl.html", "DL-001.zh", "translated from Chinese")]))
            if parts.path.endswith("/dl.html"):
                state["detail"] += 1
                return response(self._detail_page_with_download("DL-001.zh", "dl-new.srt" if state["phase"] else "dl-old.srt"))
            if parts.path.endswith("/dl-old.srt"):
                state["old_download"] += 1; state["phase"] = True
                return http_error(url, 410)
            if parts.path.endswith("/dl-new.srt"):
                state["new_download"] += 1
                return response(srt_data)
            return response(b"not found", status=404)

        net = self.network(handler); w = self.window(); self.scan(w)
        w.toolbar.act_search_all.trigger(); self.assertTrue(wait_idle(w))
        self.assertEqual(state["detail"], 1)
        select_items(w, [w.model.items[0]])
        self.assertTrue(w._can_download_current())
        w._download_current(); self.assertTrue(wait_idle(w))
        self.assertEqual(w.status_state_label.text(), "✓ 下载完成：已保存 1 个，失败 0 个。")
        self.assertIn("已下载 DL-001.srt", w.model.items[0].status)
        self.assertEqual(video.with_suffix(".srt").read_bytes(), srt_data)
        self.assertEqual(state, {"phase": True, "search": 2, "detail": 2, "old_download": 1, "new_download": 1})
        candidate = w.session.cache.lookup("DL-001").candidates[0]
        self.assertTrue(candidate.zh_url.endswith("/dl-new.srt"))

    def test_gui_stale_link_without_same_candidate_prompts_reselect_and_does_not_download_other(self):
        video = self.video("DL-002.mp4")
        state = {"phase": False, "new_download": 0, "search": 0}

        def handler(url):
            parts = urlsplit(url)
            if parts.path.endswith("index.php"):
                state["search"] += 1
                if state["phase"]:
                    return response(make_search_page("DL-002", [("/subs/2/completely-new.html", "DL-002 new candidate", "translated from Chinese")]))
                return response(make_search_page("DL-002", [("/subs/1/original.html", "DL-002 original candidate", "translated from Chinese")]))
            if parts.path.endswith("/original.html"):
                return response(self._detail_page_with_download("DL-002 original", "old-dead.srt"))
            if parts.path.endswith("/completely-new.html"):
                return response(self._detail_page_with_download("DL-002 new", "new-other.srt"))
            if parts.path.endswith("/old-dead.srt"):
                state["phase"] = True
                return http_error(url, 404)
            if parts.path.endswith("/new-other.srt"):
                state["new_download"] += 1
                return response(b"1\n00:00:01,000 --> 00:00:02,000\nother\n")
            return response(b"not found", status=404)

        self.network(handler); w = self.window(); self.scan(w)
        w.toolbar.act_search_all.trigger(); self.assertTrue(wait_idle(w))
        item = w.model.items[0]; select_items(w, [item])
        old_page = item.candidates[0].page_url
        w._download_current(); self.assertTrue(wait_idle(w))
        self.assertIn("请重新选择字幕", item.status)
        self.assertIn("下载完成：已保存 0 个，失败 1 个", w.status_state_label.text())
        self.assertFalse(video.with_suffix(".srt").exists())
        self.assertEqual(state["new_download"], 0)
        self.assertEqual(state["search"], 2)
        self.assertIn("/subs/1/original.html", old_page)
        self.assertIn("/subs/2/completely-new.html", item.candidates[0].page_url)
        self.assertNotEqual(old_page, item.candidates[0].page_url)


class GuiLifecycleTests(GuiTestBase):
    def test_closing_window_during_search_cancels_scheduler_and_restores_no_requests(self):
        for i in range(4):
            self.video(f"CLOSE-{i:03d}.mp4")
        started = threading.Event(); calls = []; lock = threading.Lock()

        def fake_query(client, code, stop_check):
            with lock:
                calls.append(code)
            started.set()
            while not stop_check():
                time.sleep(0.01)
            return QueryOutcome(OUTCOME_CANCELLED)

        w = self.window()
        self.stack.enter_context(patch.object(app.SubtitleCatClient, "query", fake_query))
        self.scan(w)
        w.toolbar.act_search_all.trigger()
        self.assertTrue(wait_until(started.is_set, 4))
        w.close()  # ignored until the in-flight worker acknowledges cancellation
        self.assertTrue(w._closing)
        self.assertTrue(wait_until(lambda: not w.isVisible(), timeout=8))
        self.assertFalse(w.busy)
        self.assertEqual(len(calls), 3); self.assertEqual(len(set(calls)), 3)
        self.assertTrue(w._session_closed)
        qwait(150)
        self.assertEqual(len(calls), 3)

    def test_corrupt_database_starts_degraded_warns_and_still_searches_online(self):
        (self.folder / "BAD-001.mp4").touch()
        self.data.mkdir(); corrupt = self.data / "cache.db"; corrupt.write_bytes(b"corrupt database must survive")
        before = corrupt.read_bytes()

        def handler(url):
            parts = urlsplit(url)
            if parts.path.endswith("index.php"):
                code = parse_qs(parts.query).get("search", [""])[0]
                return response(make_search_page(code, [(f"/subs/1/{code}.html", f"{code}.zh", "translated from Chinese")]))
            return response(make_detail_page("BAD-001.zh"))

        self.network(handler); w = self.window()
        self.assertTrue(wait_until(w.toast.isVisible, 2))
        self.assertEqual(w.session.cache, None)
        self.assertIn("缓存", w.session.cache_warning)
        self.assertIn("搜索缓存", w.sidebar.task.warning.text() + w.session.cache_warning)
        self.scan(w)
        w.toolbar.act_search_all.trigger(); self.assertTrue(wait_idle(w))
        self.assertEqual(w.status_state_label.text(), "✓ 搜索完成")
        self.assertEqual(w.last_stats.found, 1)
        self.assertEqual(w.last_stats.cache_hits, 0)
        self.assertIn("找到 1 个中文来源字幕", w.model.items[0].status)
        self.assertEqual(corrupt.read_bytes(), before)
        self.assertFalse(corrupt.with_name("cache.db-wal").exists())
        self.assertEqual(w.status_state_label.text(), "✓ 搜索完成")


if __name__ == "__main__":
    unittest.main()
