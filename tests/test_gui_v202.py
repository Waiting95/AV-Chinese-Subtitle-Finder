"""v2.0.2 GUI acceptance: Explorer-style drag import, overlays, append and rescans."""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

from PySide6.QtCore import QEvent, QMimeData, QPoint, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDragLeaveEvent, QDragMoveEvent, QDropEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

try:
    from qt_helpers import (
        close_window, make_window, qwait, scan_through_ui, select_items, wait_idle, wait_until,
    )
except ModuleNotFoundError:
    from tests.qt_helpers import (
        close_window, make_window, qwait, scan_through_ui, select_items, wait_idle, wait_until,
    )

import import_sources as imp
import subtitle_finder as app
import ui.workers as workers_module
from import_sources import ImportCancelled
from search_cache import Candidate
from ui.models import COL_ORIGINAL


class V202GuiTests(unittest.TestCase):
    def setUp(self):
        from tempfile import TemporaryDirectory
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "videos"
        self.folder.mkdir()
        self.other = self.root / "other"
        self.other.mkdir()
        self.data = self.root / "data"
        self.ui = self.root / "ui.ini"
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(app, "MIN_REQUEST_INTERVAL", 0.0))
        self._windows = []

    def tearDown(self):
        for w in reversed(self._windows):
            try:
                close_window(w)
            except Exception:
                pass

    def window(self, **kwargs):
        w = make_window(self.data, ui_path=self.ui, **kwargs)
        self._windows.append(w)
        return w

    def video(self, name, folder=None, data=b"video placeholder"):
        folder = Path(folder) if folder is not None else self.folder
        folder.mkdir(parents=True, exist_ok=True)
        p = folder / name
        p.write_bytes(data)
        return p

    @staticmethod
    def mime_for(paths) -> QMimeData:
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(Path(p))) for p in paths])
        return mime

    @staticmethod
    def enter_event(paths, modifiers=Qt.KeyboardModifier.NoModifier, mime=None):
        mime = mime or V202GuiTests.mime_for(paths)
        event = QDragEnterEvent(
            QPoint(120, 120), Qt.DropAction.CopyAction, mime,
            Qt.MouseButton.LeftButton, modifiers,
        )
        event._keepalive_mime = mime  # QDrag*Event stores a non-owning pointer
        return event

    @staticmethod
    def move_event(paths, modifiers=Qt.KeyboardModifier.NoModifier):
        mime = V202GuiTests.mime_for(paths)
        event = QDragMoveEvent(
            QPoint(140, 140), Qt.DropAction.CopyAction, mime,
            Qt.MouseButton.LeftButton, modifiers,
        )
        event._keepalive_mime = mime
        return event

    @staticmethod
    def drop_event(paths, modifiers=Qt.KeyboardModifier.NoModifier):
        mime = V202GuiTests.mime_for(paths)
        event = QDropEvent(
            QPoint(140, 140), Qt.DropAction.CopyAction, mime,
            Qt.MouseButton.LeftButton, modifiers,
        )
        event._keepalive_mime = mime
        return event

    @staticmethod
    def drop(w, paths, modifiers=Qt.KeyboardModifier.NoModifier):
        enter = V202GuiTests.enter_event(paths, modifiers)
        QApplication.sendEvent(w, enter)
        ev = V202GuiTests.drop_event(paths, modifiers)
        QApplication.sendEvent(w, ev)
        return ev

    def initial_scan(self, w, folder=None):
        self.assertTrue(scan_through_ui(w, folder or self.folder))
        self.assertTrue(wait_idle(w))
        qwait(80)

    def import_paths(self, w, paths, modifiers=Qt.KeyboardModifier.NoModifier):
        ev = self.enter_event(paths, modifiers)
        QApplication.sendEvent(w, ev)
        drop = self.drop(w, paths, modifiers)
        self.assertTrue(wait_idle(w))
        qwait(120)
        return ev, drop

    # ---------------------------------------------------------------- empty state
    def test_empty_state_is_drag_invitation_with_folder_icon_and_added_hint(self):
        w = self.window(); qwait(100)
        self.assertEqual(w.empty_title.text(), "添加视频文件")
        self.assertEqual(w.empty_body.text(), "将视频或文件夹拖到这里\n或点击上方「选择目录」开始扫描")
        self.assertEqual(w.empty_btn.text(), "选择目录")
        self.assertTrue(w.empty_btn.property("role") == "primary")
        self.assertEqual(w.empty_hint.text(), "支持多文件及文件夹导入")
        self.assertIs(w.table_stack.currentWidget(), w.empty_page)
        self.assertFalse(w.empty_icon.pixmap().isNull())
        self.assertEqual(w.empty_icon.pixmap().deviceIndependentSize().toSize().width(), 48)
        # Order: folder icon → headline → drag instructions → primary button → support hint.
        widgets = [w.empty_icon, w.empty_title, w.empty_body, w.empty_btn, w.empty_hint]
        self.assertEqual([wid.y() for wid in widgets], sorted(wid.y() for wid in widgets))
        with patch("ui.main_window.QFileDialog.getExistingDirectory", return_value=""):
            QTest.mouseClick(w.empty_btn, Qt.MouseButton.LeftButton); qwait(30)
        # With no folder dialog response the primary action must not switch to a filter-clear action.
        self.assertEqual(w.empty_btn.text(), "选择目录")
        self.assertEqual(w.empty_hint.isVisible(), True)

    # ------------------------------------------------------------- overlay / events
    def test_drag_overlay_routes_through_child_filters_and_tracks_ctrl_without_scanning(self):
        folder = self.root / "drop-folder"
        video = self.video("MIX-001.mp4", self.other)
        note = self.root / "note.txt"
        note.write_text("ignored", encoding="utf-8")
        w = self.window(); qwait(80)
        paths = [folder, video, note]
        before_items = list(w.items)
        enter = self.enter_event(paths)
        # Route through a child text field; the application event filter must
        # intercept local-file drags there, not let QLineEdit swallow them.
        QApplication.sendEvent(w.toolbar.search_edit, enter); qwait(60)
        self.assertTrue(enter.isAccepted())
        self.assertEqual(enter.dropAction(), Qt.DropAction.CopyAction)
        ov = w.drag_overlay
        self.assertTrue(ov.isVisible())
        self.assertFalse(ov.append_mode)
        self.assertEqual(ov.title_label.text(), "松开以导入视频")
        self.assertEqual(ov.counts_label.text(), "1 个视频 · 1 个文件夹 · 忽略 1 个")
        self.assertEqual(ov.action_label.text(), "将替换当前工作列表")
        self.assertEqual(ov.hint_label.text(), "按住 Ctrl 可追加到当前列表")
        self.assertEqual(ov.geometry(), w.centralWidget().rect())
        self.assertTrue(ov.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents))
        self.assertEqual(ov.focusPolicy(), Qt.FocusPolicy.NoFocus)
        self.assertTrue(ov.content.rect().contains(ov.icon_well.geometry().center()))
        self.assertGreaterEqual(ov.content.height(), ov.icon_well.geometry().bottom() + 20)
        self.assertTrue(ov.content.geometry().contains(ov.title_label.mapTo(ov, ov.title_label.rect().center())))
        self.assertFalse(w.busy and w.operation == "import")
        self.assertIsNone(w._active_worker)
        self.assertEqual(w.items, before_items)

        # Ctrl while moving over the table flips copy to append, without disk work.
        move = self.move_event(paths, Qt.KeyboardModifier.ControlModifier)
        QApplication.sendEvent(w.table.viewport(), move); qwait(30)
        self.assertTrue(move.isAccepted())
        self.assertEqual(move.dropAction(), Qt.DropAction.CopyAction)
        self.assertTrue(ov.append_mode)
        self.assertEqual(ov.title_label.text(), "松开以追加视频")
        self.assertEqual(ov.action_label.text(), "保留现有列表，自动去重")
        self.assertEqual(ov.hint_label.text(), "松开 Ctrl 将恢复为替换当前列表")
        move2 = self.move_event(paths, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(w.table.viewport(), move2); qwait(20)
        self.assertFalse(ov.append_mode)
        self.assertEqual(ov.title_label.text(), "松开以导入视频")
        self.assertFalse(w.busy)
        self.assertIsNone(w._active_worker)

        # Leaving hides immediately, including through the app-level event filter.
        leave = QDragLeaveEvent()
        QApplication.sendEvent(w.toolbar.search_edit, leave); qwait(30)
        self.assertFalse(ov.isVisible())
        self.assertFalse(w._drag_active)
        self.assertEqual(w.items, before_items)

    def test_text_and_http_drags_are_not_import_or_intercepted(self):
        w = self.window(); qwait(80)
        text_mime = QMimeData(); text_mime.setText("https://example.invalid/not-a-file.mp4")
        ev = QDragEnterEvent(QPoint(30, 30), Qt.DropAction.CopyAction, text_mime,
                             Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(w.toolbar.search_edit, ev); qwait(20)
        self.assertFalse(w.drag_overlay.isVisible())
        self.assertFalse(w._drag_active)
        remote = QMimeData(); remote.setUrls([QUrl("https://example.invalid/video.mp4")])
        ev2 = QDragEnterEvent(QPoint(30, 30), Qt.DropAction.CopyAction, remote,
                              Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(w, ev2); qwait(20)
        self.assertFalse(w.drag_overlay.isVisible())
        self.assertFalse(w.busy)
        self.assertEqual(w.items, [])

    def test_unsupported_only_drop_is_accepted_without_overlay_and_explains_no_valid(self):
        w = self.window(); self.initial_scan(w)
        old = list(w.items); old_sources = list(w._import_sources); old_text = w.pathbar.folder_edit.text()
        note = self.root / "notes.txt"; note.write_text("nope", encoding="utf-8")
        ev = self.drop(w, [note], Qt.KeyboardModifier.ControlModifier)
        self.assertTrue(ev.isAccepted())
        self.assertFalse(w.drag_overlay.isVisible())
        self.assertTrue(w.busy and w.operation == "import")
        self.assertTrue(wait_idle(w)); qwait(100)
        self.assertEqual(w.toast._text.text(), "未发现支持的视频文件，已保留当前列表")
        self.assertEqual(w.items, old)
        self.assertEqual(w._import_sources, old_sources)
        self.assertEqual(w.pathbar.folder_edit.text(), old_text)
        self.assertEqual(w.model.rowCount(), len(old))

    def test_http_and_plain_text_drop_never_starts_import(self):
        w = self.window(); qwait(60)
        mime = QMimeData(); mime.setText("just some text")
        ev = QDropEvent(QPoint(10, 10), Qt.DropAction.CopyAction, mime,
                        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        w.dropEvent(ev)
        self.assertFalse(ev.isAccepted())
        self.assertFalse(w.busy)
        self.assertIsNone(w._active_worker)
        self.assertEqual(w.items, [])

    # ------------------------------------------------------------- load & replace
    def test_single_mp4_replace_imports_only_that_file_and_shows_single_video_summary(self):
        picked = self.video("SINGLE-001.mp4")
        self.video("SIBLING-002.mp4")
        nested = self.root / "nested"; self.video("NESTED-003.mp4", nested)
        w = self.window(); qwait(70)
        self.drop(w, [picked], Qt.KeyboardModifier.NoModifier)
        self.assertTrue(wait_idle(w)); qwait(120)
        self.assertEqual([item.video for item in w.items], [picked])
        self.assertEqual(w.model.rowCount(), 1)
        self.assertEqual(w.toast._text.text(), "导入完成 · 新增 1 个视频")
        self.assertEqual(w.pathbar.folder_edit.text(), f"视频文件 · {picked}")
        self.assertTrue(w.pathbar.folder_edit.isReadOnly())
        self.assertIn(str(picked), w.pathbar.folder_edit.toolTip())
        self.assertNotIn("SIBLING-002.mp4", w.pathbar.folder_edit.toolTip())
        self.assertEqual(w._import_sources, [imp.ImportSource(picked, imp.SOURCE_FILE)])
        self.assertTrue(picked.exists() and (self.folder / "SIBLING-002.mp4").exists())

    def test_multiple_folders_merge_and_produce_multi_folder_summary(self):
        one = self.root / "one"; two = self.root / "two"
        self.video("ONE-001.mp4", one); self.video("TWO-002.mkv", two)
        w = self.window(); qwait(70)
        self.drop(w, [one, two], Qt.KeyboardModifier.NoModifier)
        self.assertTrue(wait_idle(w)); qwait(120)
        self.assertEqual(set(i.video.name for i in w.items), {"ONE-001.mp4", "TWO-002.mkv"})
        self.assertEqual(w.model.rowCount(), 2)
        self.assertEqual(w.toast._text.text(), "导入完成 · 新增 2 个视频")
        self.assertEqual(w.pathbar.folder_edit.text(), "已导入 2 个文件夹")
        self.assertTrue(w.pathbar.folder_edit.isReadOnly())
        for folder in (one, two):
            self.assertIn(str(folder), w.pathbar.folder_edit.toolTip())
        self.assertEqual(len(w._import_sources), 2)
        self.assertTrue(all(s.is_directory for s in w._import_sources))
        self.assertEqual(w.pathbar.caption.text(), "导入来源")

    def test_replace_mixed_drop_counts_ignored_dupes_and_never_runs_network_or_rename(self):
        old = self.video("OLD-001.mp4")
        w = self.window(); self.initial_scan(w)
        old_item = w.items[0]
        incoming = self.root / "incoming"; incoming.mkdir()
        a = self.video("DROP-001.mp4", incoming)
        b = self.video("DROP-002.mkv", incoming)
        c = self.video("EXTRA-003.mp4", self.other)
        note = self.root / "ignore-me.txt"; note.write_text("ignore", encoding="utf-8")
        with patch.object(w.session.client, "query", side_effect=AssertionError("drag import must not network")):
            ev = self.drop(w, [incoming, c, note, a], Qt.KeyboardModifier.NoModifier)
            self.assertTrue(ev.isAccepted())
            self.assertTrue(w.busy and w.operation == "import")
            self.assertTrue(wait_idle(w)); qwait(150)
        self.assertEqual(w.toast._text.text(), "导入完成 · 新增 3 个视频 · 重复 1 个 · 忽略 1 个")
        self.assertNotIn(old_item, w.items)
        self.assertEqual(set(i.video.name for i in w.items), {"DROP-001.mp4", "DROP-002.mkv", "EXTRA-003.mp4"})
        self.assertEqual(w.model.rowCount(), 3)
        self.assertTrue(all(i.status == "待搜索" for i in w.items))
        self.assertEqual([p.name for p in (old, a, b, c) if p.exists()], [old.name, a.name, b.name, c.name])
        self.assertIsNone(w._search_scheduler)
        self.assertIsNone(w._active_worker)
        self.assertEqual(len(w._selected_items()), 1)
        self.assertIs(w.table_stack.currentWidget(), w.table)
        expected = imp.describe_import_sources(w._import_sources)
        self.assertEqual(w.pathbar.folder_edit.text(), expected.text)
        self.assertEqual(w.pathbar.folder_edit.text(), "混合来源 · 1 个文件夹、2 个视频")
        self.assertTrue(w.pathbar.folder_edit.isReadOnly())
        for path in (incoming, c, a):
            self.assertIn(str(path), w.pathbar.folder_edit.toolTip())
        self.assertEqual(w.pathbar.folder_edit.accessibleName(), "本次导入来源（只读）")

    def test_all_duplicate_ctrl_drop_keeps_objects_sources_and_exact_notice(self):
        p = self.video("DUP-001.mp4")
        w = self.window(); self.initial_scan(w)
        old_objects = list(w.model.items); old_sources = list(w._import_sources)
        old_text = w.pathbar.folder_edit.text()
        self.drop(w, [p], Qt.KeyboardModifier.ControlModifier)
        self.assertTrue(wait_idle(w)); qwait(100)
        self.assertEqual(w.toast._text.text(), "所选视频均已在当前列表中")
        self.assertEqual(len(w.model.items), 1)
        self.assertIs(w.model.items[0], old_objects[0])
        self.assertEqual(w._import_sources, old_sources)
        self.assertEqual(w.pathbar.folder_edit.text(), old_text)
        self.assertEqual(w.items, old_objects)

    def test_empty_folder_drop_keeps_existing_list_and_does_not_change_sources(self):
        self.video("KEEP-001.mp4")
        w = self.window(); self.initial_scan(w)
        old = list(w.items); old_sources = list(w._import_sources)
        empty = self.root / "empty-dir"; empty.mkdir()
        self.drop(w, [empty])
        self.assertTrue(wait_idle(w)); qwait(100)
        self.assertEqual(w.toast._text.text(), "未发现支持的视频文件，已保留当前列表")
        self.assertEqual(w.items, old)
        self.assertEqual(w._import_sources, old_sources)
        self.assertEqual(w.pathbar.folder_edit.text(), str(self.folder))

    # ------------------------------------------------------ rescan scope & toggle
    def test_explicit_files_rescan_only_those_files_and_stay_summary_readonly(self):
        a = self.video("PICK-001.mp4"); b = self.video("PICK-002.mkv")
        self.video("UNPICKED-003.mp4")
        w = self.window(); qwait(70)
        self.import_paths(w, [a, b])
        self.assertEqual(set(i.video.name for i in w.items), {"PICK-001.mp4", "PICK-002.mkv"})
        self.assertEqual(w.pathbar.folder_edit.text(), f"{self.folder} · 已选 2 个视频")
        self.assertTrue(w.pathbar.folder_edit.isReadOnly())
        # A new sibling in the same folder must NOT be discovered when F5 only
        # had two explicit file sources.
        new_sibling = self.video("NEW-004.mp4")
        self.assertNotIn("UNPICKED-003.mp4", [s.path.name for s in w._import_sources])
        self.assertTrue(w.scan()); self.assertTrue(wait_idle(w)); qwait(100)
        self.assertEqual(set(i.video.name for i in w.items), {"PICK-001.mp4", "PICK-002.mkv"})
        self.assertEqual(w.model.rowCount(), 2)
        self.assertEqual(w.pathbar.folder_edit.text(), f"{self.folder} · 已选 2 个视频")
        self.assertTrue(w.pathbar.folder_edit.isReadOnly())
        self.assertNotIn("NEW-004.mp4", [i.video.name for i in w.items])
        self.assertTrue(new_sibling.exists())
        # A direct file source still works when the recursive switch is toggled:
        # it must not suddenly start scanning its parent.
        w.pathbar.recursive_check.setChecked(True)
        self.assertTrue(wait_idle(w)); qwait(80)
        self.assertEqual(w.model.rowCount(), 2)
        self.assertEqual(w.pathbar.folder_edit.text(), f"{self.folder} · 已选 2 个视频")

    def test_folder_rescan_sees_new_files_and_toggle_follows_current_recursion(self):
        folder = self.root / "recursive"; folder.mkdir()
        nested = folder / "nested"; nested.mkdir()
        self.video("TOP-001.mp4", folder); self.video("IN-002.mp4", nested)
        w = self.window(); qwait(70)
        w.pathbar.recursive_check.setChecked(False)
        self.import_paths(w, [folder])
        self.assertEqual([i.video.name for i in w.items], ["TOP-001.mp4"])
        self.assertEqual(w.pathbar.folder_edit.text(), str(folder))
        self.assertFalse(w.pathbar.folder_edit.isReadOnly())
        self.video("TOP-003.mp4", folder); self.video("IN-004.mp4", nested)
        self.assertTrue(w.scan()); self.assertTrue(wait_idle(w)); qwait(100)
        self.assertEqual(set(i.video.name for i in w.items), {"TOP-001.mp4", "TOP-003.mp4"})
        self.assertIn("TOP-003.mp4", w.toast._text.text() + str([i.video.name for i in w.items]))
        # Toggling follows the live control: the imported folder source becomes
        # recursive and is rescanned without dropping user data.
        w.pathbar.recursive_check.setChecked(True)
        self.assertTrue(wait_idle(w)); qwait(80)
        self.assertEqual(set(i.video.name for i in w.items), {"TOP-001.mp4", "TOP-003.mp4", "IN-002.mp4", "IN-004.mp4"})
        self.assertEqual(w.pathbar.folder_edit.text(), str(folder))
        self.assertFalse(w.pathbar.folder_edit.isReadOnly())
        w.pathbar.recursive_check.setChecked(False)
        self.assertTrue(wait_idle(w)); qwait(80)
        self.assertEqual(set(i.video.name for i in w.items), {"TOP-001.mp4", "TOP-003.mp4"})
        self.assertEqual(w.toast._text.text().split(" · ")[0], "扫描完成")

    def test_choose_folder_after_multi_source_summary_returns_to_real_editable_path(self):
        a = self.video("ONE-001.mp4"); b = self.root / "second"; b.mkdir()
        video2 = self.video("TWO-002.mp4", b)
        w = self.window(); qwait(70)
        self.import_paths(w, [a, video2])
        self.assertTrue(w.pathbar.folder_edit.isReadOnly())
        self.assertEqual(w.pathbar.folder_edit.text(), "已导入 2 个视频（来自 2 个目录）")
        with patch("ui.main_window.QFileDialog.getExistingDirectory", return_value=str(b)):
            w.choose_folder()
            self.assertTrue(w.busy)
            self.assertTrue(wait_idle(w)); qwait(120)
        self.assertEqual([i.video.name for i in w.items], ["TWO-002.mp4"])
        self.assertEqual(w.pathbar.folder_edit.text(), str(b))
        self.assertFalse(w.pathbar.folder_edit.isReadOnly())
        self.assertEqual(w.pathbar.caption.text(), "当前目录")

    # ------------------------------------------------------ Ctrl append preservation
    def test_ctrl_append_preserves_existing_search_results_candidates_selection_and_state(self):
        paths = [self.video(name) for name in ("KEEP-001.mp4", "KEEP-002.mp4", "KEEP-003.mp4")]
        w = self.window(); self.initial_scan(w)
        existing = list(w.model.items)
        cand = Candidate("KEEP-002 中文", "https://example.invalid/k-page", "https://example.invalid/k.srt")
        existing[1].candidates = [cand]
        existing[1].status = "找到 1 个候选中文"
        existing[1].query_mode = "新增番号"
        existing[2].status = "查询失败：HTTP 503"
        w._chosen_candidates[id(existing[1])] = 0
        w.model.refresh_all(); qwait(30)
        select_items(w, [existing[1]])
        chosen_before = w._chosen_candidates.get(id(existing[1]))
        new = self.video("APPEND-004.mp4", self.other)
        self.stack.enter_context(patch.object(w.session.client, "query", side_effect=AssertionError("append must not network")))
        self.drop(w, [new], Qt.KeyboardModifier.ControlModifier)
        self.assertTrue(wait_idle(w)); qwait(120)
        self.assertEqual(len(w.model.items), 4)
        self.assertIs(w.model.items[0], existing[0])
        self.assertIs(w.model.items[1], existing[1])
        self.assertIs(w.model.items[2], existing[2])
        self.assertEqual(w.model.items[1].candidates, [cand])
        self.assertEqual(w.model.items[1].status, "找到 1 个候选中文")
        self.assertEqual(w.model.items[1].query_mode, "新增番号")
        self.assertEqual(w.model.items[2].status, "查询失败：HTTP 503")
        self.assertEqual(w._chosen_candidates.get(id(existing[1])), chosen_before)
        self.assertEqual(w._selected_items(), [existing[1]])
        self.assertEqual(w.model.items[-1].video.name, "APPEND-004.mp4")
        self.assertEqual(w.model.items[-1].status, "待搜索")
        self.assertIsNone(w._search_scheduler)
        self.assertEqual(w.toast._text.text(), "导入完成 · 新增 1 个视频")
        self.assertEqual(w.pathbar.folder_edit.text(), "混合来源 · 1 个文件夹、1 个视频")
        self.assertEqual(w.pathbar.folder_edit.toolTip().count("视频文件"), 1)

    def test_ctrl_append_with_sort_filter_and_scrolled_top_preserves_view_anchor(self):
        for n in range(1, 41):
            self.video(f"BULK-{n:03d}.mp4")
        w = self.window(size=(1600, 960)); self.initial_scan(w)
        w.toolbar.set_query_text("BULK"); qwait(80)
        w.table.sortByColumn(COL_ORIGINAL, Qt.SortOrder.DescendingOrder); qwait(120)
        self.assertEqual(w.query.strip(), "BULK")
        self.assertEqual(w.table.horizontalHeader().sortIndicatorSection(), COL_ORIGINAL)
        self.assertEqual(w.table.horizontalHeader().sortIndicatorOrder(), Qt.SortOrder.DescendingOrder)
        bar = w.table.verticalScrollBar()
        bar.setValue(max(1, bar.maximum() // 2)); qwait(80)
        self.assertGreater(bar.value(), 0)
        top_idx = w.table.indexAt(QPoint(0, 0))
        top_item = w.proxy.source().items[w.proxy.mapToSource(top_idx).row()]
        before_top_name = top_item.video.name
        selected = w._selected_items()
        new = self.video("BULK-999.mp4", self.other)
        self.drop(w, [new], Qt.KeyboardModifier.ControlModifier)
        self.assertTrue(wait_idle(w)); qwait(200)
        self.assertEqual(len(w.model.items), 41)
        self.assertEqual(w.query, "BULK")
        self.assertEqual(w.table.horizontalHeader().sortIndicatorSection(), COL_ORIGINAL)
        self.assertEqual(w.table.horizontalHeader().sortIndicatorOrder(), Qt.SortOrder.DescendingOrder)
        # New BULK-999 sorts above the old viewport.  The anchor restore must keep
        # the same old top row visible, not leave a scrolled pixel offset behind.
        top_idx2 = w.table.indexAt(QPoint(0, 0))
        top_item2 = w.proxy.source().items[w.proxy.mapToSource(top_idx2).row()]
        self.assertEqual(top_item2.video.name, before_top_name)
        self.assertNotEqual(top_item2.video.name, "BULK-999.mp4")
        self.assertEqual(w._selected_items(), selected)
        self.assertTrue(w.model.items[0] is w.items[0])
        self.assertEqual([i.video.name for i in w.items[-1:]], ["BULK-999.mp4"])
        self.assertGreater(bar.value(), 0)

    def test_append_recomputes_cross_list_rename_conflicts_without_touching_search_data(self):
        old = self.video("NAME-321-1080p.mp4", self.other)
        w = self.window(); qwait(60)
        self.import_paths(w, [old])
        old_item = w.items[0]
        assert old_item.can_rename is True
        candidate = Candidate("NAME-321 缓存", "https://example.invalid/page", "https://example.invalid/srt")
        old_item.candidates = [candidate]; old_item.status = "找到 1 个候选中文"
        name2 = self.video("NAME-321-720p.mp4", self.other)
        self.drop(w, [name2], Qt.KeyboardModifier.ControlModifier)
        self.assertTrue(wait_idle(w)); qwait(120)
        self.assertEqual(len(w.items), 2)
        self.assertIs(w.items[0], old_item)
        self.assertEqual(old_item.candidates, [candidate])
        self.assertEqual(old_item.status, "找到 1 个候选中文")
        self.assertEqual(old_item.normalize_status, app.NORMALIZE_DUPLICATE)
        self.assertEqual(w.items[1].normalize_status, app.NORMALIZE_DUPLICATE)
        self.assertFalse(old_item.can_rename or w.items[1].can_rename)
        self.assertFalse(old_item.video.name == w.items[1].video.name)

    # --------------------------------------------------------- busy / cancellation
    def test_busy_operations_reject_drops_with_exact_notice_and_no_new_worker(self):
        incoming = self.video("BLOCK-001.mp4", self.other)
        w = self.window(); qwait(60)
        for operation in ("scan", "rename", "search", "download", "import"):
            w._drag_busy_notified = False
            w._set_busy(True, operation)
            enter = self.enter_event([incoming])
            QApplication.sendEvent(w, enter); qwait(30)
            self.assertFalse(enter.isAccepted(), operation)
            self.assertFalse(w.drag_overlay.isVisible(), operation)
            self.assertTrue(w.busy, operation)
            self.assertEqual(w.operation, operation)
            self.assertEqual(w.toast._text.text(), "当前任务正在执行，完成后可继续导入")
            self.assertIsNone(w._active_worker)
            drop = self.drop_event([incoming])
            w.dropEvent(drop); qwait(25)
            self.assertFalse(drop.isAccepted())
            self.assertIsNone(w._active_worker)
            self.assertTrue(w.busy)
            self.assertEqual(w.items, [])
            w._set_busy(False); qwait(25)
        self.assertFalse(w.busy)

    def test_cancelling_import_keeps_old_list_objects_sources_and_ui_notice(self):
        self.video("STAY-001.mp4")
        w = self.window(); self.initial_scan(w)
        old_items = list(w.items); old_sources = list(w._import_sources); old_text = w.pathbar.folder_edit.text()
        new = self.video("LATE-002.mp4", self.other)
        started = threading.Event()

        def slow_cancel(*args, **kwargs):
            started.set()
            stop = kwargs.get("stop_event")
            while stop is not None and not stop.is_set():
                stop.wait(0.01)
            raise ImportCancelled("cancelled by test")

        with patch.object(workers_module, "scan_import", side_effect=slow_cancel):
            self.assertTrue(w._begin_drag_import([str(new)], False))
            self.assertTrue(wait_until(started.is_set, 3.0))
            self.assertTrue(w.busy and w.operation == "import")
            w.cancel_current()
            self.assertTrue(wait_idle(w)); qwait(100)
        self.assertEqual(w.toast._text.text(), "已取消导入，当前列表保持不变")
        self.assertFalse(w.busy)
        self.assertEqual(w.items, old_items)
        self.assertIs(w.model.items[0], old_items[0])
        self.assertEqual(w._import_sources, old_sources)
        self.assertEqual(w.pathbar.folder_edit.text(), old_text)
        self.assertEqual(w.model.rowCount(), len(old_items))

    def test_cancelled_or_failed_rescan_keeps_existing_sources_and_items(self):
        a = self.video("FIRM-001.mp4", self.other); b = self.video("FIRM-002.mp4", self.other)
        w = self.window(); qwait(60)
        self.import_paths(w, [a, b])
        old_items = list(w.items); old_sources = list(w._import_sources)
        # Force the multi-source rescan worker to fail before returning any result.
        with patch.object(workers_module, "scan_import_sources", side_effect=RuntimeError("simulated failure")):
            self.assertTrue(w.scan())
            self.assertTrue(wait_idle(w)); qwait(100)
        self.assertEqual(w.items, old_items)
        self.assertEqual(w._import_sources, old_sources)
        self.assertIn("扫描失败：simulated failure", w.toast._text.text())
        self.assertEqual(w.operation, "")
        # Error toasts stay until acknowledged; dismiss it before asserting the
        # following cancellation notice is actually shown rather than queued.
        w.toast._dismiss_error(); qwait(60)
        # A cancelled multi-source rescan also preserves both.
        started = threading.Event()
        def slow_cancel(*args, **kwargs):
            started.set()
            stop = kwargs.get("stop_event")
            while stop is not None and not stop.is_set():
                stop.wait(0.01)
            raise ImportCancelled("cancelled by test")
        with patch.object(workers_module, "scan_import_sources", side_effect=slow_cancel):
            self.assertTrue(w.scan())
            self.assertTrue(wait_until(started.is_set, 3.0))
            w.cancel_current()
            self.assertTrue(wait_idle(w)); qwait(100)
        self.assertEqual(w.items, old_items)
        self.assertEqual(w._import_sources, old_sources)
        self.assertEqual(w.toast._text.text(), "已取消扫描，当前列表保持不变")
        self.assertEqual(w.pathbar.folder_edit.text(), f"{self.other} · 已选 2 个视频")

    # ------------------------------------------------------------- rename remap
    def test_internal_rename_updates_explicit_file_source_and_rescan_keeps_renamed_video(self):
        old = self.video("abc-123.mp4", self.other)
        w = self.window(); qwait(60)
        self.import_paths(w, [old])
        self.assertEqual(w._import_sources[0].source_type, imp.SOURCE_FILE)
        item = w.items[0]
        self.assertTrue(item.can_rename)
        old_path = item.video
        w._start_rename([item])
        new_path = old_path.with_name("ABC-123.mp4")
        self.assertTrue(wait_until(
            lambda: not w.busy and new_path.exists() and w.model.items
                    and w.model.items[0].video.name == "ABC-123.mp4"
                    and w._import_sources and w._import_sources[0].path == new_path,
            timeout=15,
        ))
        qwait(80)
        # Windows Path.exists is case-insensitive, so inspect the real entry
        # spelling rather than asserting the old lowercase path is absent.
        self.assertNotIn("abc-123.mp4", [p.name for p in old_path.parent.iterdir()])
        self.assertTrue(new_path.exists())
        self.assertEqual(w._import_sources[0].path, new_path)
        self.assertEqual(w._import_sources[0].source_type, imp.SOURCE_FILE)
        self.assertEqual(w.pathbar.folder_edit.text(), f"视频文件 · {new_path}")
        self.assertIn(str(new_path), w.pathbar.folder_edit.toolTip())
        self.assertIn("重命名", w.toast._text.text())
        self.assertTrue(w.scan()); self.assertTrue(wait_idle(w)); qwait(100)
        self.assertEqual([i.video.name for i in w.items], ["ABC-123.mp4"])
        self.assertEqual(w._import_sources[0].path, new_path)

    # ------------------------------------------------------------------ layout QA
    def test_overlay_fits_minimum_and_ultrawide_sizes_in_both_themes(self):
        w = self.window(size=(1040, 720)); qwait(120)
        path = self.video("LAYOUT-001.mp4")
        for width, height in ((1040, 720), (1600, 960), (3440, 1440)):
            w.resize(width, height); qwait(100)
            for theme in ("dark", "light"):
                w._on_theme_requested(theme); qwait(75)
                ev = self.enter_event([path], Qt.KeyboardModifier.NoModifier)
                QApplication.sendEvent(w, ev); qwait(50)
                ov = w.drag_overlay
                self.assertTrue(ov.isVisible())
                self.assertEqual(ov.geometry(), w.centralWidget().rect())
                self.assertTrue(w.centralWidget().rect().contains(ov.content.geometry()))
                self.assertGreaterEqual(ov.content.geometry().left(), 28)
                self.assertLessEqual(ov.content.geometry().right(), ov.width() - 28)
                self.assertEqual(ov.title_label.font().pixelSize(), 24)
                self.assertGreaterEqual(ov.title_label.fontMetrics().horizontalAdvance(ov.title_label.text()), 100)
                self.assertIn("松开以导入视频", ov.accessibleName())
                self.assertIn("将替换当前工作列表", ov.accessibleName())
                self.assertFalse(ov.append_mode)
                # one small real theme state check for our overlay labels
                from ui.theme_manager import contrast_ratio
                tokens = w.theme.tokens
                self.assertGreaterEqual(contrast_ratio(tokens["text"], tokens["bg_panel"]), 4.5)
                self.assertGreaterEqual(contrast_ratio(tokens["accent_text"], tokens["bg_panel"]), 4.5)
                self.assertGreaterEqual(contrast_ratio(tokens["accent_text"], tokens["accent_soft"]), 4.5)
                QApplication.sendEvent(w, QDragLeaveEvent()); qwait(20)
        # Restore a normal in-memory state before close_window.
        w._on_theme_requested("dark"); qwait(30)


if __name__ == "__main__":
    unittest.main()
