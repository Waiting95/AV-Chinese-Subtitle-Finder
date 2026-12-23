"""Targeted GUI acceptance for the editable rename editor and same-name SRT sync."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from PySide6.QtCore import QPoint, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QMenu, QMessageBox

try:
    from qt_helpers import (
        close_window, make_window, qwait, scan_through_ui, select_items, wait_idle,
        wait_until,
    )
except ModuleNotFoundError:
    from tests.qt_helpers import (
        close_window, make_window, qwait, scan_through_ui, select_items, wait_idle,
        wait_until,
    )

import rename_plan
import subtitle_finder as app
import ui.rename_editor as editor
from file_location import STATUS_REVEALED, RevealResult
from rename_plan import VERSION_CHOICES
from ui.rename_editor import (
    COL_ORIGINAL, COL_STATUS, COL_TARGET, COL_VERSION, RenameReportDialog,
)


class RenameEditorGuiTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "videos"
        self.folder.mkdir()
        self.data = self.root / "data"
        self.ui = self.root / "ui.ini"
        self._windows = []

    def tearDown(self):
        for window in reversed(self._windows):
            try:
                close_window(window)
            except Exception:
                pass

    # --------------------------------------------------------------- helpers
    def video(self, name: str, content: bytes = b"video bytes") -> Path:
        path = self.folder / name
        path.write_bytes(content)
        return path

    def srt(self, name: str, content: bytes = b"subtitle bytes") -> Path:
        path = self.folder / name
        path.write_bytes(content)
        return path

    def window(self, **kwargs):
        window = make_window(self.data, ui_path=self.ui, **kwargs)
        self._windows.append(window)
        return window

    def open_editor(self, window, scope: str = "all", *, wait: bool = True):
        window._on_rename_requested(scope)
        dialog = window._rename_dialog
        self.assertIsNotNone(dialog)
        if wait:
            self.assertTrue(wait_until(lambda: dialog.plan is not None and not dialog._computing, 8))
            qwait(40)
        return dialog

    def wait_plan(self, dialog, timeout: float = 8.0):
        self.assertTrue(wait_until(lambda: dialog.plan is not None and not dialog._computing, timeout))
        qwait(40)
        return dialog.plan

    def wait_rename_done(self, window, timeout: float = 15.0):
        self.assertTrue(wait_until(
            lambda: not window.busy and window._pending_rename_summary is None,
            timeout,
        ))
        qwait(120)

    @staticmethod
    def row(dialog, name: str):
        return next(row for row in dialog.plan.rows if row.original_name == name)

    @staticmethod
    def click_row(dialog, key: str, column: int = COL_ORIGINAL):
        index = dialog._proxy_index_for_key(key).siblingAtColumn(column)
        rect = dialog.table.visualRect(index)
        QTest.mouseClick(dialog.table.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())
        qwait(70)

    # ------------------------------------------------------------ main flows
    def test_www_prefix_manual_u_ltx_previews_then_syncs_video_and_srt(self):
        source = self.video("www.98T.la@PPPD-819_restored.mp4", b"video A bytes")
        srt = self.srt("www.98T.la@PPPD-819_restored.srt", b"subtitle A bytes")
        window = self.window()
        self.assertTrue(scan_through_ui(window, self.folder))
        wait_idle(window)
        qwait(60)
        select_items(window, window.items[:1])
        self.assertEqual(window.toolbar.act_rename_selected.text(), "重命名选中视频（1）")
        self.assertTrue(window.toolbar.act_rename_selected.isEnabled())

        dialog = self.open_editor(window, "selected")
        row = self.row(dialog, source.name)
        self.assertEqual(row.auto_target.name, "PPPD-819-U.mp4")
        self.assertEqual(row.subtitle_action, "sync")
        self.assertEqual(dialog.plan.will_rename, 1)
        self.assertEqual(dialog.plan.sync_subtitles, 1)
        self.assertEqual(dialog._confirm.text(), "确认重命名 1 个视频")
        self.assertTrue(dialog._cancel.isDefault())

        # Clicking the middle U-LTX segment is the high-frequency manual edit.
        rect = dialog.table.visualRect(
            dialog._proxy_index_for_key(row.key).siblingAtColumn(COL_VERSION)
        )
        ltx_center = editor._version_rects(rect, row.original_has_chinese)["ltx"].center()
        QTest.mouseClick(dialog.table.viewport(), Qt.MouseButton.LeftButton, pos=ltx_center)
        self.assertTrue(wait_until(
            lambda: dialog.plan is not None and not dialog._computing
            and dialog.plan.rows[0].manual_version == "U-LTX", 5
        ))
        qwait(60)
        self.assertEqual(dialog.plan.rows[0].target_video.name, "PPPD-819-U-LTX.mp4")
        self.assertEqual(dialog.plan.rows[0].target_subtitle.name, "PPPD-819-U-LTX.srt")
        self.assertEqual(dialog.plan.rows[0].status_text, "手动 · 自动 U")
        self.assertEqual(dialog._confirm.text(), "确认重命名 1 个视频")
        # Preview is still read-only: disk and main item are untouched.
        self.assertTrue(source.is_file())
        self.assertEqual(source.read_bytes(), b"video A bytes")
        self.assertEqual(srt.read_bytes(), b"subtitle A bytes")
        self.assertEqual(window.items[0].video, source)

        dialog.accept()
        self.wait_rename_done(window)
        new_video = self.folder / "PPPD-819-U-LTX.mp4"
        new_srt = self.folder / "PPPD-819-U-LTX.srt"
        self.assertFalse(source.exists())
        self.assertFalse(srt.exists())
        self.assertEqual(new_video.read_bytes(), b"video A bytes")
        self.assertEqual(new_srt.read_bytes(), b"subtitle A bytes")
        self.assertEqual({p.name for p in self.folder.iterdir()}, {new_video.name, new_srt.name})
        self.assertIn("已重命名 1 个视频", window.toast._text.text())
        self.assertIn("同步字幕 1 个", window.toast._text.text())
        self.assertIn("冲突跳过 0 个", window.toast._text.text())
        self.assertIn("失败 0 个", window.toast._text.text())
        self.assertIn("需人工检查 0 个", window.toast._text.text())
        self.assertEqual([(i.video.name, i.status) for i in window.items],
                         [("PPPD-819-U-LTX.mp4", "已跳过：同名字幕已存在")])

    def test_canonical_skipped_row_enters_editor_and_roundtrips_u_ltx_u(self):
        video = self.video("ABC-123-U.mp4", b"base video")
        srt = self.srt("ABC-123-U.srt", b"base subtitle")
        window = self.window()
        self.assertTrue(scan_through_ui(window, self.folder))
        wait_idle(window)
        qwait(60)
        self.assertFalse(window.items[0].can_rename)
        self.assertEqual(window.items[0].normalize_status, app.NORMALIZE_UNCHANGED)
        self.assertEqual(window.items[0].status, "已跳过：同名字幕已存在")
        select_items(window, window.items[:1])
        self.assertTrue(window.toolbar.act_rename_selected.isEnabled())
        self.assertEqual(window.toolbar.act_rename_selected.text(), "重命名选中视频（1）")
        cmds = {cmd.id: cmd for cmd in window._command_list()}
        self.assertTrue(cmds["rename-selected"].enabled)

        dialog = self.open_editor(window, "selected")
        row = self.row(dialog, video.name)
        self.assertEqual(row.target_video, video)
        self.assertEqual(row.status_key, "unchanged")
        self.assertFalse(dialog._confirm.isEnabled())
        self.assertIn("0 个视频", dialog._confirm.text())
        dialog._quick_set_version(row.key, "U-LTX")
        self.wait_plan(dialog)
        self.assertEqual(dialog.plan.rows[0].target_video.name, "ABC-123-U-LTX.mp4")
        self.assertEqual(dialog.plan.rows[0].target_subtitle.name, "ABC-123-U-LTX.srt")
        self.assertEqual(dialog._confirm.text(), "确认重命名 1 个视频")
        dialog.accept()
        self.wait_rename_done(window)
        lt_video = self.folder / "ABC-123-U-LTX.mp4"
        lt_srt = self.folder / "ABC-123-U-LTX.srt"
        self.assertEqual(lt_video.read_bytes(), b"base video")
        self.assertEqual(lt_srt.read_bytes(), b"base subtitle")
        self.assertFalse(video.exists())
        self.assertFalse(srt.exists())
        self.assertEqual(window.items[0].status, "已跳过：同名字幕已存在")
        self.assertFalse(window.items[0].can_rename)

        # Reverse: canonical U-LTX (still skipped) -> manual U.
        select_items(window, window.items[:1])
        dialog = self.open_editor(window, "selected")
        row = self.row(dialog, lt_video.name)
        self.assertFalse(dialog._confirm.isEnabled())
        dialog._quick_set_version(row.key, "U")
        self.wait_plan(dialog)
        self.assertEqual(dialog.plan.rows[0].target_video.name, "ABC-123-U.mp4")
        self.assertEqual(dialog.plan.rows[0].target_subtitle.name, "ABC-123-U.srt")
        dialog.accept()
        self.wait_rename_done(window)
        self.assertFalse(lt_video.exists())
        self.assertFalse(lt_srt.exists())
        self.assertEqual(video.read_bytes(), b"base video")
        self.assertEqual(srt.read_bytes(), b"base subtitle")
        self.assertEqual(window.items[0].status, "已跳过：同名字幕已存在")
        self.assertEqual({p.name for p in self.folder.iterdir()}, {video.name, srt.name})

    def test_cancel_escape_leave_disk_and_main_items_untouched(self):
        video = self.video("ABC-123-U.mp4", b"immutable video")
        srt = self.srt("ABC-123-U.srt", b"immutable subtitle")
        window = self.window()
        self.assertTrue(scan_through_ui(window, self.folder))
        wait_idle(window)
        qwait(60)
        item = window.items[0]
        before = (
            item.video, item.normalized, item.normalize_status, item.can_rename,
            item.status, item.query_mode, tuple(item.candidates),
        )
        select_items(window, [item])
        dialog = self.open_editor(window, "selected")
        key = self.row(dialog, video.name).key
        dialog._quick_set_version(key, "U-LTX")
        self.wait_plan(dialog)
        self.assertEqual(dialog.plan.rows[0].target_video.name, "ABC-123-U-LTX.mp4")
        dialog.reject()
        qwait(120)
        self.assertFalse(dialog.isVisible())
        self.assertIsNone(window._rename_dialog)
        self.assertFalse(window.busy)
        self.assertTrue(video.is_file())
        self.assertEqual(video.read_bytes(), b"immutable video")
        self.assertEqual(srt.read_bytes(), b"immutable subtitle")
        self.assertEqual({p.name for p in self.folder.iterdir()}, {video.name, srt.name})
        after = (
            item.video, item.normalized, item.normalize_status, item.can_rename,
            item.status, item.query_mode, tuple(item.candidates),
        )
        self.assertEqual(before, after)

        # Esc is the same no-write cancel path.
        dialog = self.open_editor(window, "selected")
        key = self.row(dialog, video.name).key
        dialog._quick_set_version(key, "U-LTX")
        self.wait_plan(dialog)
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        qwait(120)
        self.assertFalse(dialog.isVisible())
        self.assertTrue(video.is_file())
        self.assertTrue(srt.is_file())
        self.assertEqual(video.read_bytes(), b"immutable video")
        self.assertEqual(srt.read_bytes(), b"immutable subtitle")
        self.assertFalse(window.busy)
        self.assertIsNone(window._pending_rename_summary)

    def test_link_off_warns_and_requires_secondary_confirmation(self):
        video = self.video("ABC-123-U.mp4", b"video only test")
        srt = self.srt("ABC-123-U.srt", b"srt stays")
        window = self.window()
        self.assertTrue(scan_through_ui(window, self.folder))
        wait_idle(window)
        qwait(60)
        select_items(window, window.items[:1])
        dialog = self.open_editor(window, "selected")
        key = self.row(dialog, video.name).key
        dialog._quick_set_version(key, "U-LTX")
        self.wait_plan(dialog)
        dialog.sync_check.setChecked(False)
        self.assertTrue(wait_until(
            lambda: dialog.plan is not None and not dialog._computing
            and not dialog.plan.sync_enabled, 5
        ))
        qwait(50)
        self.assertEqual(dialog.plan.rows[0].subtitle_action, "keep")
        self.assertEqual(dialog.plan.unsynced_affected, 1)
        self.assertEqual(dialog._confirm.text(), "确认重命名 1 个视频")
        self.assertIn("已关闭同名 SRT 联动：1 个将改名的视频存在同名字幕", dialog.warning_label.text())
        self.assertIn("二次确认", dialog.warning_label.text())
        self.assertIn("可能", dialog.warning_label.text())
        self.assertNotIn("已手动移除", dialog.warning_label.text())

        answers = iter((QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes))
        with patch.object(QMessageBox, "warning", side_effect=lambda *a, **k: next(answers)) as warning:
            dialog.accept()
            qwait(80)
            self.assertTrue(dialog.isVisible())
            self.assertFalse(window.busy)
            self.assertIn("确认仅改视频", warning.call_args.args[1])
            self.assertIn("1 个存在原同名字幕", warning.call_args.args[2])
            self.assertTrue(video.is_file())
            self.assertTrue(srt.is_file())
            dialog.accept()
        self.wait_rename_done(window)
        self.assertFalse(video.exists())
        self.assertTrue((self.folder / "ABC-123-U-LTX.mp4").is_file())
        self.assertTrue(srt.is_file())
        self.assertEqual(srt.read_bytes(), b"srt stays")
        self.assertEqual((self.folder / "ABC-123-U-LTX.mp4").read_bytes(), b"video only test")
        self.assertFalse((self.folder / "ABC-123-U-LTX.srt").exists())
        toast = window.toast._text.text()
        self.assertIn("已重命名 1 个视频", toast)
        self.assertIn("同步字幕 0 个", toast)
        self.assertIn("失败 0 个", toast)
        self.assertNotEqual(window.items[0].status, "已跳过：同名字幕已存在")

    def test_hidden_checked_items_are_counted_and_prompt_before_confirm(self):
        for name in ("AAA-001_restored.mp4", "BBB-002_restored.mp4", "CCC-003_restored.mp4"):
            self.video(name)
        window = self.window()
        self.assertTrue(scan_through_ui(window, self.folder))
        wait_idle(window)
        qwait(60)
        dialog = self.open_editor(window, "all")
        self.assertEqual(dialog.plan.will_rename, 3)
        dialog.search_edit.setText("AAA")
        qwait(120)
        self.assertEqual([r.original_name for r in dialog._visible_rows()], ["AAA-001_restored.mp4"])
        self.assertEqual(len(dialog._selected_visible_keys()), 0)
        self.assertIn("另有 2 个已勾选项目被当前筛选隐藏", dialog.warning_label.text())
        self.assertEqual(dialog._confirm.text(), "确认重命名 3 个视频")

        answers = iter((QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes))
        with patch.object(QMessageBox, "question", side_effect=lambda *a, **k: next(answers)) as question:
            dialog.accept()
            qwait(80)
            self.assertTrue(dialog.isVisible())
            self.assertEqual(question.call_count, 1)
            self.assertEqual(question.call_args.args[1], "仍有已勾选的隐藏项")
            self.assertIn("2 个已勾选项目", question.call_args.args[2])
            self.assertIn("3 个视频", question.call_args.args[2])
            self.assertTrue((self.folder / "AAA-001_restored.mp4").is_file())
            dialog.accept()
        self.wait_rename_done(window)
        self.assertEqual(
            {p.name for p in self.folder.iterdir()},
            {"AAA-001-U.mp4", "BBB-002-U.mp4", "CCC-003-U.mp4"},
        )
        self.assertIn("已重命名 3 个视频", window.toast._text.text())

    # -------------------------------------------------- selection / batching
    def test_batch_only_selected_visible_rows_survive_sort_and_filter(self):
        for name in (
            "AAA-001-U.mp4", "BBB-002_restored.mp4", "CCC-003_restored.mp4",
            "DDD-004_restored.mp4", "EEE-005.mp4",
        ):
            self.video(name)
        window = self.window()
        self.assertTrue(scan_through_ui(window, self.folder))
        wait_idle(window)
        qwait(60)
        dialog = self.open_editor(window, "all")
        self.assertEqual(dialog.plan.will_rename, 3)
        rows = {row.original_name: row for row in dialog.plan.rows}
        bbb, ccc, ddd = (rows[name] for name in (
            "BBB-002_restored.mp4", "CCC-003_restored.mp4", "DDD-004_restored.mp4",
        ))

        dialog._apply_selection_keys({bbb.key, ccc.key})
        qwait(50)
        self.assertEqual(dialog.selected_label.text(), "已选 2 行")
        self.assertTrue(dialog.batch_combo.isEnabled())
        u_ltx_index = next(
            i for i in range(dialog.batch_combo.count())
            if dialog.batch_combo.itemText(i) == "U-LTX"
        )
        dialog._on_batch_version_activated(u_ltx_index)
        self.wait_plan(dialog)
        self.assertEqual(
            [(r.original_name, r.manual_version, r.target_name) for r in dialog.plan.rows
             if r.manual_version is not None],
            [
                ("BBB-002_restored.mp4", "U-LTX", "BBB-002-U-LTX.mp4"),
                ("CCC-003_restored.mp4", "U-LTX", "CCC-003-U-LTX.mp4"),
            ],
        )
        self.assertEqual(dialog.plan.manual_count, 2)
        self.assertEqual([r.original_name for r in dialog._selected_rows()],
                         ["BBB-002_restored.mp4", "CCC-003_restored.mp4"])

        # A second explicit selection after sorting must map to the same source
        # paths, not to whichever rows happen to land at those row numbers.
        dialog._apply_selection_keys({bbb.key, ddd.key})
        dialog._on_header_clicked(COL_ORIGINAL)
        qwait(100)
        self.assertEqual([r.original_name for r in dialog._visible_rows()][:2],
                         ["AAA-001-U.mp4", "BBB-002_restored.mp4"])
        self.assertEqual(len(dialog._selected_visible_keys()), 2)
        self.assertIn("BBB-002_restored.mp4", [r.original_name for r in dialog._selected_rows()])
        self.assertIn("DDD-004_restored.mp4", [r.original_name for r in dialog._selected_rows()])
        dialog._on_header_clicked(COL_ORIGINAL)
        qwait(100)
        self.assertEqual([r.original_name for r in dialog._visible_rows()][:1],
                         ["EEE-005.mp4"])
        self.assertEqual({r.original_name for r in dialog._selected_rows()},
                         {"BBB-002_restored.mp4", "DDD-004_restored.mp4"})

        none_index = next(
            i for i in range(dialog.batch_combo.count())
            if dialog.batch_combo.itemText(i) == "无后缀"
        )
        dialog._on_batch_version_activated(none_index)
        self.wait_plan(dialog)
        by_name = {r.original_name: r for r in dialog.plan.rows}
        self.assertEqual(by_name[bbb.original_name].manual_version, "")
        self.assertEqual(by_name[ddd.original_name].manual_version, "")
        self.assertEqual(by_name[ccc.original_name].manual_version, "U-LTX")
        self.assertEqual(by_name["AAA-001-U.mp4"].manual_version, None)
        self.assertEqual(by_name["EEE-005.mp4"].manual_version, None)

        # Filtering only changes visibility; manual drafts on hidden rows stay.
        dialog.search_edit.setText("BBB")
        qwait(100)
        self.assertEqual([r.original_name for r in dialog._visible_rows()], ["BBB-002_restored.mp4"])
        self.assertEqual({r.original_name for r in dialog._selected_rows()},
                         {"BBB-002_restored.mp4"})
        dialog._clear_filters()
        qwait(100)
        by_name = {r.original_name: r for r in dialog.plan.rows}
        self.assertEqual(by_name[bbb.original_name].manual_version, "")
        self.assertEqual(by_name[ccc.original_name].manual_version, "U-LTX")
        # Restore-auto applies only to the selected visible rows.
        dialog._apply_selection_keys({bbb.key, ddd.key})
        dialog._restore_auto_for_selected()
        self.wait_plan(dialog)
        by_name = {r.original_name: r for r in dialog.plan.rows}
        self.assertEqual(by_name[bbb.original_name].manual_version, None)
        self.assertEqual(by_name[ddd.original_name].manual_version, None)
        self.assertEqual(by_name[ccc.original_name].manual_version, "U-LTX")
        self.assertEqual(by_name[ccc.original_name].target_name, "CCC-003-U-LTX.mp4")

    def test_header_checkbox_only_toggles_visible_editable_rows_and_keeps_selection(self):
        for name in ("AAA-001-U.mp4", "BBB-002_restored.mp4", "CCC-003_restored.mp4"):
            self.video(name)
        window = self.window()
        self.assertTrue(scan_through_ui(window, self.folder))
        wait_idle(window)
        qwait(60)
        dialog = self.open_editor(window, "all")
        # Initial defaults: BBB and CCC checked, canonical AAA unchecked.
        self.assertEqual({r.original_name: r.checked for r in dialog.plan.rows}, {
            "AAA-001-U.mp4": False, "BBB-002_restored.mp4": True, "CCC-003_restored.mp4": True,
        })
        # Highlight is independent from execution checkboxes.
        dialog._apply_selection_keys({self.row(dialog, "AAA-001-U.mp4").key})
        qwait(50)
        self.assertEqual([r.original_name for r in dialog._selected_rows()], ["AAA-001-U.mp4"])
        b_index = dialog._proxy_index_for_key(self.row(dialog, "BBB-002_restored.mp4").key)
        b_rect = dialog.table.visualRect(b_index)
        QTest.mouseClick(
            dialog.table.viewport(), Qt.MouseButton.LeftButton,
            pos=QPoint(b_rect.left() + 21, b_rect.center().y()),
        )
        self.wait_plan(dialog)
        self.assertEqual([r.original_name for r in dialog._selected_rows()], ["AAA-001-U.mp4"])
        self.assertFalse(self.row(dialog, "BBB-002_restored.mp4").checked)
        self.assertTrue(self.row(dialog, "CCC-003_restored.mp4").checked)
        self.assertFalse(self.row(dialog, "AAA-001-U.mp4").checked)

        # Filter to CCC; header affects only that visible editable row.
        dialog.search_edit.setText("CCC")
        qwait(100)
        self.assertEqual(dialog.header._check_state, Qt.CheckState.Checked)
        dialog._toggle_header_checked()
        self.wait_plan(dialog)
        by_name = {r.original_name: r for r in dialog.plan.rows}
        self.assertFalse(by_name["CCC-003_restored.mp4"].checked)
        self.assertTrue(by_name["CCC-003_restored.mp4"].excluded_by_user)
        self.assertFalse(by_name["BBB-002_restored.mp4"].checked)
        self.assertEqual([r.original_name for r in dialog._selected_rows()], [])
        # Hidden rows not changed by the header action.
        self.assertEqual(by_name["AAA-001-U.mp4"].checked, False)
        self.assertFalse(by_name["AAA-001-U.mp4"].excluded_by_user)
        # Header on one visible row is now unchecked; click again checks only CCC.
        dialog._toggle_header_checked()
        self.wait_plan(dialog)
        by_name = {r.original_name: r for r in dialog.plan.rows}
        self.assertTrue(by_name["CCC-003_restored.mp4"].checked)
        self.assertTrue(by_name["AAA-001-U.mp4"].checked is False)

        # Ctrl+A selects visible rows only and leaves execution checks alone.
        dialog._clear_filters()
        qwait(80)
        dialog.table.setFocus()
        QTest.keyClick(dialog.table, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
        qwait(80)
        self.assertEqual(len(dialog._selected_visible_keys()), 3)
        self.assertEqual(
            {r.original_name for r in dialog.plan.rows if r.checked},
            {"CCC-003_restored.mp4"},
        )

    def test_cancel_all_keeps_manual_preview_and_individual_check_executes_only_it(self):
        for name in ("AAA-001-U.mp4", "BBB-002_restored.mp4", "CCC-003_restored.mp4"):
            self.video(name)
        window = self.window()
        self.assertTrue(scan_through_ui(window, self.folder))
        wait_idle(window)
        qwait(60)
        dialog = self.open_editor(window, "all")
        bbb = self.row(dialog, "BBB-002_restored.mp4")
        dialog._quick_set_version(bbb.key, "U-LTX")
        self.wait_plan(dialog)
        self.assertTrue(dialog.clear_checked_btn.isEnabled())
        dialog.clear_checked_btn.click()
        self.wait_plan(dialog)
        by_name = {r.original_name: r for r in dialog.plan.rows}
        self.assertEqual(dialog.plan.will_rename, 0)
        self.assertEqual(by_name["BBB-002_restored.mp4"].manual_version, "U-LTX")
        self.assertEqual(by_name["BBB-002_restored.mp4"].target_name, "BBB-002-U-LTX.mp4")
        self.assertTrue(all(not r.checked for r in dialog.plan.rows))
        self.assertFalse(dialog._confirm.isEnabled())
        # Individual check now includes only that row; excluded rows are not
        # silently re-checked by a later plan refresh.
        bbb = self.row(dialog, "BBB-002_restored.mp4")
        dialog.model.setData(
            dialog.model.index(dialog.model.row_for_key(bbb.key), 0),
            Qt.CheckState.Checked, Qt.ItemDataRole.CheckStateRole,
        )
        self.wait_plan(dialog)
        self.assertEqual(dialog.plan.will_rename, 1)
        self.assertEqual(
            [(r.original_name, r.checked) for r in dialog.plan.rows if r.checked],
            [("BBB-002_restored.mp4", True)],
        )
        self.assertEqual(self.row(dialog, "CCC-003_restored.mp4").target_name, "CCC-003-U.mp4")
        self.assertEqual(dialog._confirm.text(), "确认重命名 1 个视频")
        self.assertTrue((self.folder / "AAA-001-U.mp4").is_file())
        dialog.accept()
        self.wait_rename_done(window)
        self.assertTrue((self.folder / "BBB-002-U-LTX.mp4").is_file())
        self.assertTrue((self.folder / "AAA-001-U.mp4").is_file())
        self.assertTrue((self.folder / "CCC-003_restored.mp4").is_file())
        self.assertFalse((self.folder / "AAA-001-U.mp4").with_name("AAA-001-U-x.mp4").exists())
        self.assertFalse((self.folder / "CCC-003-U.mp4").exists())

    # ------------------------------------------------------- marker behaviour
    def test_c_uc_rows_use_full_dropdown_and_removing_marker_is_visible(self):
        video = self.video("JUR-819-UC（说明）.mp4", b"uc video")
        srt = self.srt("JUR-819-UC（说明）.srt", b"uc subtitle")
        window = self.window()
        self.assertTrue(scan_through_ui(window, self.folder))
        wait_idle(window)
        qwait(60)
        dialog = self.open_editor(window, "all")
        row = self.row(dialog, video.name)
        self.assertTrue(row.original_has_chinese)
        self.assertEqual(row.auto_version, "UC")
        self.assertEqual(row.target_video, video)
        self.assertEqual([label for _value, label in VERSION_CHOICES], [
            "自动识别", "无后缀", "U", "U-LTX", "C", "UC", "UC-LTX",
        ])
        # Quick U/U-LTX controls deliberately do nothing on C/UC rows.
        dialog._quick_set_version(row.key, "U")
        qwait(80)
        self.assertIsNone(self.row(dialog, video.name).manual_version)
        self.assertTrue(dialog._confirm.isEnabled() is False)
        dialog._set_manual_version(row.key, "U")
        self.wait_plan(dialog)
        row = self.row(dialog, video.name)
        self.assertEqual(row.manual_version, "U")
        self.assertEqual(row.target_name, "JUR-819-U（说明）.mp4")
        self.assertEqual(row.target_subtitle.name, "JUR-819-U（说明）.srt")
        self.assertTrue(row.removes_chinese)
        self.assertEqual(row.status_key, "manual")
        self.assertIn("移除中文标记", row.status_text)
        self.assertIn("已手动移除 1 项 C/UC 中文标记", dialog.warning_label.text())
        self.assertEqual(row.target_name, row.target_video.name)
        # Restore auto only removes the manual override; disk is untouched.
        dialog._apply_selection_keys({row.key})
        dialog._restore_auto_for_selected()
        self.wait_plan(dialog)
        row = self.row(dialog, video.name)
        self.assertIsNone(row.manual_version)
        self.assertEqual(row.target_video, video)
        self.assertFalse(row.removes_chinese)
        self.assertTrue(video.is_file())
        self.assertTrue(srt.is_file())
        self.assertEqual(video.read_bytes(), b"uc video")
        dialog.reject()
        qwait(80)

    # ------------------------------------------------------ async / stale plan
    def test_preview_compute_runs_off_thread_disables_confirm_and_discards_stale_result(self):
        video = self.video("ABC-123-U.mp4", b"async video")
        window = self.window()
        self.assertTrue(scan_through_ui(window, self.folder))
        wait_idle(window)
        qwait(60)
        dialog = self.open_editor(window, "all")
        key = self.row(dialog, video.name).key
        real_build = editor.build_rename_plan
        first_entered = threading.Event()
        release_first = threading.Event()
        calls: list = []

        def controlled(request):
            calls.append(request)
            if len(calls) == 1:
                first_entered.set()
                release_first.wait(5)
            return real_build(request)

        with patch.object(editor, "build_rename_plan", side_effect=controlled):
            dialog._set_manual_version(key, "U")
            self.assertTrue(first_entered.wait(2))
            qwait(40)
            self.assertFalse(dialog._confirm.isEnabled())
            self.assertIn("正在计算预览", dialog.compute_label.text())
            self.assertEqual(dialog.plan.rows[0].manual_version, None)
            # A newer edit overtakes the deliberately delayed first result.
            dialog._set_manual_version(key, "U-LTX")
            self.assertTrue(wait_until(
                lambda: dialog.plan is not None and not dialog._computing
                and dialog.plan.rows[0].manual_version == "U-LTX", 5
            ))
            self.assertEqual(dialog.plan.rows[0].target_name, "ABC-123-U-LTX.mp4")
            self.assertTrue(dialog._confirm.isEnabled())
            release_first.set()
            qwait(250)
            # The stale U result arriving late must not overwrite U-LTX.
            self.assertEqual(dialog.plan.rows[0].manual_version, "U-LTX")
            self.assertEqual(dialog.plan.rows[0].target_name, "ABC-123-U-LTX.mp4")
            self.assertEqual(dialog._confirm.text(), "确认重命名 1 个视频")
        self.assertTrue(video.is_file())
        dialog.reject()
        qwait(80)

    # ------------------------------------------------------- context / report
    def test_editor_context_uses_source_path_for_player_and_locator(self):
        video = self.video("www.98T.la@PPPD-819_restored.mp4", b"ctx video")
        srt = self.srt("www.98T.la@PPPD-819_restored.srt", b"ctx srt")
        window = self.window()
        self.assertTrue(scan_through_ui(window, self.folder))
        wait_idle(window)
        qwait(60)
        dialog = self.open_editor(window, "all")
        row = self.row(dialog, video.name)

        opened: list[QUrl] = []
        with patch.object(QDesktopServices, "openUrl", side_effect=lambda url: opened.append(url) or True):
            dialog._open_default_player(row)
        self.assertEqual(len(opened), 1)
        self.assertEqual(Path(opened[0].toLocalFile()), video)
        self.assertNotEqual(Path(opened[0].toLocalFile()), row.target_video)
        self.assertEqual(dialog.feedback_label.text(), "已请求用默认播放器打开原文件")

        located: list[Path] = []

        def fake_reveal(path):
            located.append(Path(path))
            return RevealResult(
                STATUS_REVEALED, "已在资源管理器中定位并选中该视频", "success", "folderOpen",
                target=Path(path),
            )

        with patch("ui.workers.reveal_in_explorer", side_effect=fake_reveal):
            dialog._reveal_in_explorer(row)
            self.assertTrue(wait_until(lambda: bool(located), 3))
            qwait(80)
        self.assertEqual(located, [video])
        self.assertIn("已在资源管理器中定位并选中该视频", dialog.feedback_label.text())

        # Native context menu exposes the three required actions.
        point = dialog.table.visualRect(
            dialog._proxy_index_for_key(row.key).siblingAtColumn(COL_ORIGINAL)
        ).center()
        dialog._show_context_menu(point)
        qwait(100)
        menu = QApplication.activePopupWidget()
        self.assertIsInstance(menu, QMenu)
        labels = [a.text() for a in menu.actions() if not a.isSeparator()]
        for wanted in ("用默认播放器打开", "打开文件所在位置", "恢复自动识别"):
            self.assertIn(wanted, labels)
        menu.close()
        qwait(30)
        self.assertTrue(video.is_file())
        self.assertTrue(srt.is_file())
        dialog.reject()
        qwait(60)

    def test_mount_verification_updates_ui_only_after_confirmed_move(self):
        from dataclasses import replace
        for persistent in (False, True):
            with self.subTest(persistent=persistent):
                folder = self.folder / str(persistent)
                folder.mkdir()
                video = folder / "PPPD-406.mp4"
                video.write_bytes(b"fixture")
                target = folder / "PPPD-406-U-LTX.mp4"
                window = self.window()
                self.assertTrue(scan_through_ui(window, folder))
                select_items(window, window.items[:1])
                dialog = self.open_editor(window, "selected")
                dialog._quick_set_version(self.row(dialog, video.name).key, "U-LTX")
                self.wait_plan(dialog)
                mark = rename_plan.DirectoryProbe.mark
                observations = []

                def observe(probe, path, listing):
                    value = mark(probe, path, listing)
                    if path == target and value.exists:
                        observations.append(value)
                        if persistent or len(observations) == 1:
                            sig = list(value.signature)
                            sig[1] += 1
                            return replace(value, signature=tuple(sig), identity=tuple(sig[:4]))
                    return value

                with patch.object(rename_plan.DirectoryProbe, "mark", observe):
                    dialog.accept()
                    self.wait_rename_done(window)
                self.assertEqual(target.read_bytes(), b"fixture")
                self.assertFalse(video.exists())
                self.assertEqual(len(observations), 4 if persistent else 2)
                if persistent:
                    self.assertTrue(wait_until(lambda: window._rename_report_dialog is not None, 3))
                    report = window._rename_report_dialog
                    text = report.text.toPlainText()
                    self.assertIn("文件 ID 变化", text)
                    self.assertIn("无同名字幕，无需联动", text)
                    self.assertIn("3 次延迟复核", text)
                    self.assertNotEqual(window.items[0].video, target)
                    report.close()
                else:
                    self.assertIsNone(window._rename_report_dialog)
                    self.assertEqual(window.items[0].video, target)

    def test_failed_rename_keeps_sources_shows_report_and_copies_details(self):
        video = self.video("ABC-123-U.mp4", b"locked video")
        srt = self.srt("ABC-123-U.srt", b"locked srt")
        window = self.window()
        self.assertTrue(scan_through_ui(window, self.folder))
        wait_idle(window)
        qwait(60)
        select_items(window, window.items[:1])
        dialog = self.open_editor(window, "selected")
        key = self.row(dialog, video.name).key
        dialog._quick_set_version(key, "U-LTX")
        self.wait_plan(dialog)
        with patch.object(
            rename_plan.core, "_rename_no_overwrite",
            side_effect=PermissionError(13, "拒绝访问"),
        ):
            dialog.accept()
            self.wait_rename_done(window)
            self.assertTrue(wait_until(lambda: window._rename_report_dialog is not None, 3))
            qwait(80)
        self.assertTrue(video.is_file())
        self.assertTrue(srt.is_file())
        self.assertFalse((self.folder / "ABC-123-U-LTX.mp4").exists())
        self.assertFalse((self.folder / "ABC-123-U-LTX.srt").exists())
        toast = window.toast._text.text()
        self.assertIn("成功 0 个，失败 1 个", toast)
        self.assertIn("拒绝访问", toast)
        self.assertIn("需人工检查 0 个", toast)
        self.assertIn("同步字幕 0 个", toast)
        report_dialog = window._rename_report_dialog
        self.assertIsInstance(report_dialog, RenameReportDialog)
        text = report_dialog.text.toPlainText()
        self.assertIn("需人工检查", text)
        self.assertIn(str(video), text)
        self.assertIn(str(self.folder / "ABC-123-U-LTX.mp4"), text)
        self.assertIn("尝试重命名视频", text)
        self.assertIn("拒绝访问", text)
        self.assertIn("未强制关闭", text)
        report_dialog.copy_button.click()
        qwait(40)
        self.assertEqual(QApplication.clipboard().text(), text)
        self.assertIn("已复制全部明细", report_dialog.feedback.text())
        report_dialog.close()
        qwait(60)

    # --------------------------------------------------- imports / entrypoints
    def test_two_explicit_file_sources_keep_only_those_items_after_sync_rename(self):
        first_dir = self.root / "first"
        second_dir = self.root / "second"
        first_dir.mkdir(); second_dir.mkdir()
        first = first_dir / "AAA-001-U.mp4"; first.write_bytes(b"first video")
        second = second_dir / "BBB-002-U.mp4"; second.write_bytes(b"second video")
        # Unrelated siblings must never be pulled in by the follow-up rescan.
        (first_dir / "UNRELATED-999.mp4").write_bytes(b"unrelated first")
        (second_dir / "UNRELATED-888.mp4").write_bytes(b"unrelated second")
        window = self.window()
        self.assertTrue(window._begin_drag_import([str(first), str(second)], False))
        wait_idle(window)
        qwait(100)
        self.assertEqual([i.video.name for i in window.items], [first.name, second.name])
        self.assertEqual({s.source_type for s in window._import_sources}, {"file"})
        dialog = self.open_editor(window, "all")
        for row in list(dialog.plan.rows):
            dialog._set_manual_version(row.key, "U-LTX")
            self.wait_plan(dialog)
        self.assertEqual(dialog.plan.will_rename, 2)
        dialog.accept()
        self.wait_rename_done(window)
        self.assertEqual(
            [i.video.name for i in window.items],
            ["AAA-001-U-LTX.mp4", "BBB-002-U-LTX.mp4"],
        )
        self.assertEqual(
            [s.path for s in window._import_sources],
            [first.with_name("AAA-001-U-LTX.mp4"), second.with_name("BBB-002-U-LTX.mp4")],
        )
        self.assertEqual({s.source_type for s in window._import_sources}, {"file"})
        self.assertFalse(any(i.video.name.startswith("UNRELATED") for i in window.items))
        # Locating the selected item uses the real new path, not the old one.
        select_items(window, window.items[1:2])
        located: list[Path] = []
        with patch("ui.workers.reveal_in_explorer", side_effect=lambda path: located.append(Path(path)) or RevealResult(
            STATUS_REVEALED, "已在资源管理器中定位并选中该视频", "success", "folderOpen", target=Path(path)
        )):
            window._open_location_selected()
            self.assertTrue(wait_until(lambda: bool(located), 3))
            qwait(60)
        self.assertEqual(located, [second.with_name("BBB-002-U-LTX.mp4")])
        self.assertEqual(window._import_sources[1].path, located[0])

    def test_main_context_menu_edit_entry_uses_right_clicked_scope_and_keeps_multi_selection(self):
        first = self.video("AAA-001_restored.mp4")
        second = self.video("BBB-002_restored.mp4")
        window = self.window()
        self.assertTrue(scan_through_ui(window, self.folder))
        wait_idle(window)
        qwait(60)
        by_name = {item.video.name: item for item in window.items}

        def popup_for(item):
            source_index = window.model.index(window.model.row_for_item(item), COL_ORIGINAL)
            proxy_index = window.proxy.mapFromSource(source_index)
            point = window.table.visualRect(proxy_index).center()
            window._show_context_menu(point)
            qwait(100)
            menu = QApplication.activePopupWidget()
            self.assertIsInstance(menu, QMenu)
            return menu

        # Right-clicking outside a selection targets only that row.
        select_items(window, [by_name[second.name]])
        menu = popup_for(by_name[first.name])
        actions = {action.text(): action for action in menu.actions() if not action.isSeparator()}
        self.assertIn("修改版本…", actions)
        actions["修改版本…"].trigger()
        qwait(100)
        menu.close()
        dialog = window._rename_dialog
        self.assertIsNotNone(dialog)
        self.assertTrue(wait_until(lambda: dialog.plan is not None and not dialog._computing, 5))
        self.assertEqual([row.original_name for row in dialog.plan.rows], [first.name])
        dialog.reject()
        qwait(80)

        # Right-clicking inside a multi-selection keeps the whole scope.
        select_items(window, [by_name[first.name], by_name[second.name]])
        window._refresh_derived(force=True)
        menu = popup_for(by_name[second.name])
        actions = {action.text(): action for action in menu.actions() if not action.isSeparator()}
        actions["修改版本…"].trigger()
        qwait(100)
        menu.close()
        dialog = window._rename_dialog
        self.assertTrue(wait_until(lambda: dialog.plan is not None and not dialog._computing, 5))
        self.assertEqual(
            {row.original_name for row in dialog.plan.rows}, {first.name, second.name}
        )
        dialog.reject()
        qwait(80)


if __name__ == "__main__":
    unittest.main()
