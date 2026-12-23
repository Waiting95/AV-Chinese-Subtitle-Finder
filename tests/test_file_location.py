"""Targeted tests for Explorer reveal / Ctrl+Enter (incremental feature)."""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
import os
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMenu

try:
    from qt_helpers import close_window, make_window, qwait, scan_through_ui, select_items, wait_idle, wait_until
except ModuleNotFoundError:
    from tests.qt_helpers import close_window, make_window, qwait, scan_through_ui, select_items, wait_idle, wait_until

import file_location as fl
from search_cache import Candidate
from ui.models import COL_ORIGINAL


class FileLocationCoreTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def video(self, rel: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"placeholder")
        return path

    def test_shell_locator_receives_actual_absolute_path_for_normal_and_special_names(self):
        names = [
            "普通视频.mp4",
            "日本語 動画（テスト）.mp4",
            "中文 视频 (第 1 集), 最终版 [ok].mp4",
        ]
        for i, name in enumerate(names):
            folder = self.root / f"目录（{i}）, 日文 テスト"
            path = self.video(f"{folder.name}/{name}")
            calls = []
            with self.subTest(name=name):
                def fake_locator(target):
                    calls.append(target)

                result = fl.reveal_in_explorer(path, shell_open=fake_locator)
                self.assertEqual(result.status, fl.STATUS_REVEALED)
                self.assertTrue(result.ok)
                self.assertEqual(calls, [path])
                self.assertTrue(os.path.isabs(calls[0]))
                self.assertEqual(result.target, path)

    def test_missing_moved_file_and_missing_parent_do_not_launch(self):
        folder = self.root / "gone-folder"; folder.mkdir()
        missing = folder / "已被移动 (测试).mp4"
        launched = []
        fallback = []
        result = fl.reveal_in_explorer(
            missing, shell_open=lambda target: launched.append(target),
            fallback_open=lambda parent: fallback.append(parent) or True,
        )
        self.assertEqual(result.status, fl.STATUS_MISSING)
        self.assertIn("文件不存在或已被移动", result.message)
        self.assertEqual(launched, [])
        self.assertEqual(fallback, [])

        orphan = self.root / "no-such-parent" / "孤儿.mp4"
        result2 = fl.reveal_in_explorer(orphan, shell_open=lambda target: launched.append(target))
        self.assertEqual(result2.status, fl.STATUS_MISSING)
        self.assertEqual(launched, [])

    def test_unavailable_directory_does_not_launch(self):
        path = self.video("locked-folder/文件.mp4")
        calls = []
        with patch.object(fl.os, "scandir", side_effect=PermissionError(13, "Access denied", str(path.parent))):
            result = fl.reveal_in_explorer(path, shell_open=lambda target: calls.append(target))
        self.assertEqual(result.status, fl.STATUS_UNAVAILABLE)
        self.assertIn("目录不可用", result.message)
        self.assertEqual(calls, [])

    def test_shell_failure_falls_back_to_parent_then_reports_failure(self):
        path = self.video("fallback/目标 (测试), 空格.mp4")
        fallback = []

        def boom(*args, **kwargs):
            raise OSError("explorer unavailable")

        result = fl.reveal_in_explorer(
            path, shell_open=boom, fallback_open=lambda parent: fallback.append(parent) or True
        )
        self.assertEqual(result.status, fl.STATUS_FALLBACK)
        self.assertTrue(result.fallback_used)
        self.assertEqual(fallback, [path.parent])
        self.assertIn("已打开所在目录", result.message)
        self.assertEqual(result.tone, "warning")

        failed = fl.reveal_in_explorer(path, shell_open=boom, fallback_open=lambda parent: False)
        self.assertEqual(failed.status, fl.STATUS_FAILED)
        self.assertEqual(failed.tone, "error")
        self.assertIn("无法打开所在目录", failed.message)

    def test_shell_locator_receives_path_as_is_without_normalized_preview_substitution(self):
        raw = self.video("raw/ABC-123-1080p.mp4")
        canonical = self.video("raw/XYZ-999.mp4")
        seen = []
        for path in (raw, canonical):
            result = fl.reveal_in_explorer(path, shell_open=lambda target: seen.append(target))
            self.assertEqual(result.status, fl.STATUS_REVEALED)
        self.assertEqual(seen, [raw, canonical])
        self.assertNotEqual(raw.name, "ABC-123.mp4")


class FileLocationGuiTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "本地 videos"; self.folder.mkdir()
        self.data = self.root / "data"
        self.ui = self.root / "ui.ini"
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        import subtitle_finder as app
        self.stack.enter_context(patch.object(app, "MIN_REQUEST_INTERVAL", 0.0))
        self._windows = []

    def tearDown(self):
        for w in reversed(self._windows):
            try: close_window(w)
            except Exception: pass

    def window(self):
        w = make_window(self.data, ui_path=self.ui); self._windows.append(w); return w

    def video(self, name, folder=None):
        p = (folder or self.folder) / name
        p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(b"placeholder")
        return p

    def scan(self, w, folder=None):
        self.assertTrue(scan_through_ui(w, folder or self.folder))
        self.assertTrue(wait_idle(w)); qwait(100)

    @staticmethod
    def popup_action(text):
        menu = QApplication.activePopupWidget()
        if not isinstance(menu, QMenu):
            raise AssertionError("context menu is not open")
        acts = [a for a in menu.actions() if a.text() == text]
        if len(acts) != 1:
            raise AssertionError([a.text() for a in menu.actions()])
        return menu, acts[0]

    def test_context_menu_action_shows_ctrl_enter_icon_and_locates_item_video(self):
        target_path = self.video("字幕 定位 (第1集), 日本語.mp4")
        w = self.window(); self.scan(w)
        target = next(i for i in w.items if i.video == target_path)
        select_items(w, [target]); qwait(70)
        self.assertTrue(all(sc.isEnabled() for sc in w._locate_shortcuts))
        result = fl.RevealResult(fl.STATUS_REVEALED, "已在资源管理器中定位并选中该视频", "success", "folderOpen")
        with patch("ui.workers.reveal_in_explorer", return_value=result) as mocked:
            row = w.model.row_for_item(target)
            point = w.table.visualRect(w.proxy.mapFromSource(w.model.index(row, COL_ORIGINAL))).center()
            w._show_context_menu(point); qwait(80)
            menu, action = self.popup_action("打开文件所在位置")
            try:
                self.assertTrue(action.isEnabled())
                self.assertFalse(action.icon().isNull())
                self.assertIn("Ctrl+Enter", action.shortcut().toString())
                self.assertEqual(action.shortcuts()[0].toString(), "Ctrl+Enter")
                self.assertTrue(action.isShortcutVisibleInContextMenu())
                action.trigger()
                self.assertTrue(wait_until(lambda: mocked.call_count == 1, 3)); qwait(60)
                self.assertEqual(mocked.call_count, 1)
                self.assertEqual(mocked.call_args.args[0], target.video)
                self.assertEqual(w.toast._text.text(), result.message)
            finally:
                if menu.isVisible(): menu.close()
                qwait(20)

    def test_ctrl_enter_locates_focus_row_in_multiselect_and_is_disabled_when_empty(self):
        for name in ("AAA-001.mp4", "BBB-002.mp4", "CCC-003.mp4"):
            self.video(name)
        w = self.window(); self.scan(w)
        w.table.clearSelection(); w._on_selection_changed(); qwait(60)
        self.assertFalse(any(sc.isEnabled() for sc in w._locate_shortcuts))
        result = fl.RevealResult(fl.STATUS_REVEALED, "已在资源管理器中定位并选中该视频", "success", "folderOpen")
        with patch("ui.workers.reveal_in_explorer", return_value=result) as mocked:
            w.table.setFocus(); qwait(30)
            QTest.keyClick(w.table, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier); qwait(70)
            self.assertEqual(mocked.call_count, 0)
            select_items(w, list(w.items)); qwait(60)
            focus = w.items[1]
            sm = w.table.selectionModel()
            idx = w.proxy.mapFromSource(w.model.index(w.model.row_for_item(focus), 0))
            sm.setCurrentIndex(idx, sm.SelectionFlag.NoUpdate)
            w.table.setFocus(); qwait(30)
            self.assertEqual(len(w._selected_items()), 3)
            self.assertTrue(all(sc.isEnabled() for sc in w._locate_shortcuts))
            QTest.keyClick(w.table, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
            self.assertTrue(wait_until(lambda: mocked.call_count == 1, 3)); qwait(40)
            self.assertEqual(mocked.call_count, 1)
            self.assertEqual(mocked.call_args.args[0], focus.video)
            QTest.keyClick(w.table, Qt.Key.Key_Enter, Qt.KeyboardModifier.ControlModifier)
            self.assertTrue(wait_until(lambda: mocked.call_count == 2, 3)); qwait(40)
            self.assertEqual(mocked.call_count, 2)
            self.assertEqual(mocked.call_args.args[0], focus.video)

    def test_ctrl_enter_bypasses_enter_candidate_focus_for_single_selected_item(self):
        self.video("SINGLE-001.mp4")
        w = self.window(); self.scan(w)
        item = w.items[0]
        item.candidates = [Candidate("SINGLE-001 候选", "https://example.invalid/page", "https://example.invalid/file.srt")]
        w.model.refresh_item(item); qwait(30); select_items(w, [item]); qwait(40)
        result = fl.RevealResult(fl.STATUS_REVEALED, "已在资源管理器中定位并选中该视频", "success", "folderOpen")
        with patch("ui.workers.reveal_in_explorer", return_value=result) as mocked, \
             patch.object(w.subtitle, "focus_first_candidate") as focused:
            w.table.setFocus(); qwait(30)
            QTest.keyClick(w.table, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
            self.assertTrue(wait_until(lambda: mocked.call_count == 1, 3)); qwait(40)
            self.assertEqual(mocked.call_count, 1)
            self.assertEqual(mocked.call_args.args[0], item.video)
            self.assertEqual(focused.call_count, 0)
            # Plain Enter keeps its old behavior (focus/submit candidate area).
            QTest.keyClick(w.table, Qt.Key.Key_Return); qwait(30)
            self.assertEqual(focused.call_count, 1)
            self.assertEqual(mocked.call_count, 1)

    def test_multi_selected_right_click_changes_focus_to_clicked_item_without_losing_selection(self):
        for name in ("ONE-001.mp4", "TWO-002.mp4", "THREE-003.mp4"):
            self.video(name)
        w = self.window(); self.scan(w)
        items = list(w.items); select_items(w, items); qwait(60)
        clicked = items[1]
        result = fl.RevealResult(fl.STATUS_REVEALED, "已在资源管理器中定位并选中该视频", "success", "folderOpen")
        with patch("ui.workers.reveal_in_explorer", return_value=result) as mocked:
            row = w.model.row_for_item(clicked)
            point = w.table.visualRect(w.proxy.mapFromSource(w.model.index(row, COL_ORIGINAL))).center()
            w._show_context_menu(point); qwait(80)
            menu, action = self.popup_action("打开文件所在位置")
            try:
                self.assertEqual(len(w._selected_items()), 3)
                self.assertEqual(w.model.row_for_item(w._focused_selected_item()), row)
                action.trigger()
                self.assertTrue(wait_until(lambda: mocked.call_count == 1, 3)); qwait(50)
                self.assertEqual(mocked.call_count, 1)
                self.assertEqual(mocked.call_args.args[0], clicked.video)
                self.assertEqual(len(w._selected_items()), 3)
            finally:
                if menu.isVisible(): menu.close()
                qwait(20)

    def test_raw_and_already_normalized_video_locates_actual_item_video_not_preview(self):
        import subtitle_finder as app

        raw = self.video("RAW-123-1080p.mp4")
        self.video("RAW-123-1080p.srt")  # old implementation preferred this; locate must still pass the video
        canonical = self.video("CAN-456.mp4")
        w = self.window(); self.scan(w)
        raw_item = next(i for i in w.items if i.video == raw)
        self.assertIsNotNone(raw_item.normalized)
        self.assertNotEqual(raw_item.normalized.name, raw_item.video.name)
        for item in (raw_item, next(i for i in w.items if i.video == canonical)):
            select_items(w, [item]); qwait(40)
            result = fl.RevealResult(fl.STATUS_REVEALED, "已在资源管理器中定位并选中该视频", "success", "folderOpen")
            with patch("ui.workers.reveal_in_explorer", return_value=result) as mocked:
                w._open_location_selected()
                self.assertTrue(wait_until(lambda: mocked.call_count == 1, 3)); qwait(40)
                self.assertEqual(mocked.call_args.args[0], item.video)
        # After an internal rename, item.video is the completed actual path.
        self.assertTrue(app.rename_video(raw_item))
        self.assertEqual(raw_item.video, raw_item.normalized)
        w.model.refresh_all(); select_items(w, [raw_item]); qwait(40)
        with patch("ui.workers.reveal_in_explorer", return_value=result) as mocked:
            w._open_location_selected()
            self.assertTrue(wait_until(lambda: mocked.call_count == 1, 3)); qwait(40)
            self.assertEqual(mocked.call_args.args[0], raw_item.video)
            self.assertNotEqual(raw_item.video, raw)

    def test_drag_import_across_directories_locates_each_real_video_path(self):
        first = self.video("第一 目录（中文）, 空 格/AAA-001 空格,（日本語）.mp4", self.root / "elsewhere1")
        second = self.video("第二 目录（日本語）, 括号/BBB-002 视频 (最終).mkv", self.root / "elsewhere2")
        w = self.window(); qwait(60)
        self.assertTrue(w._begin_drag_import([str(first), str(second)], append=False))
        self.assertTrue(wait_idle(w)); qwait(100)
        self.assertEqual({i.video for i in w.items}, {first, second})
        self.assertEqual(w.pathbar.folder_edit.text(), "已导入 2 个视频（来自 2 个目录）")
        result = fl.RevealResult(fl.STATUS_REVEALED, "已在资源管理器中定位并选中该视频", "success", "folderOpen")
        for item in w.items:
            select_items(w, [item]); qwait(40)
            with patch("ui.workers.reveal_in_explorer", return_value=result) as mocked:
                w._open_location_selected()
                self.assertTrue(wait_until(lambda: mocked.call_count == 1, 3)); qwait(40)
                self.assertEqual(mocked.call_args.args[0], item.video)
        self.assertEqual(len(w._selected_items()), 1)
        self.assertEqual({i.video for i in w.items}, {first, second})

    def test_gui_missing_file_uses_warning_toast_and_never_launches_shell(self):
        target_path = self.video("GONE-001.mp4")
        w = self.window(); self.scan(w)
        target_path.unlink()
        select_items(w, [w.items[0]]); qwait(40)
        with patch.object(fl, "_shell_open_folder_and_select", side_effect=AssertionError("must not launch")):
            w._open_location_selected()
            self.assertTrue(wait_until(lambda: not w._location_workers, 3)); qwait(60)
        self.assertEqual(w.toast._text.text(), "文件不存在或已被移动：GONE-001.mp4")
        self.assertEqual(w.toast.property("tone"), "warning")

    def test_gui_shell_failure_falls_back_to_open_parent_folder(self):
        target_path = self.video("FALL-001.mp4")
        w = self.window(); self.scan(w)
        select_items(w, [w.items[0]]); qwait(40)
        with patch.object(fl, "_shell_open_folder_and_select", side_effect=OSError("shell locator unavailable")), \
             patch.object(fl, "_default_open_directory", return_value=True) as opened:
            w._open_location_selected()
            self.assertTrue(wait_until(lambda: not w._location_workers, 3)); qwait(60)
            self.assertEqual(opened.call_count, 1)
            self.assertEqual(opened.call_args.args[0], self.folder)
        self.assertEqual(w.toast._text.text(), "定位文件失败，已打开所在目录")
        self.assertEqual(w.toast.property("tone"), "warning")

    def test_locate_runs_off_ui_thread_and_shows_no_selection_dialog(self):
        self.video("ASYNC-001.mp4")
        w = self.window(); self.scan(w)
        select_items(w, [w.items[0]]); qwait(40)
        entered = threading.Event(); release = threading.Event()
        result = fl.RevealResult(fl.STATUS_REVEALED, "已在资源管理器中定位并选中该视频", "success", "folderOpen")

        def slow_locator(path):
            entered.set()
            release.wait(3)
            return result

        with patch("ui.workers.reveal_in_explorer", side_effect=slow_locator):
            started = time.perf_counter()
            w._open_location_selected()
            elapsed = time.perf_counter() - started
            self.assertLess(elapsed, 0.5)
            self.assertFalse(w.busy)
            self.assertTrue(wait_until(entered.is_set, 2))
            qwait(40)
            release.set()
            self.assertTrue(wait_until(lambda: not w._location_workers, 3)); qwait(50)
        self.assertEqual(w.toast._text.text(), result.message)
        self.assertFalse(w.busy)


if __name__ == "__main__":
    unittest.main()
