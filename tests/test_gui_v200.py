"""PySide6 v2.0.0 acceptance tests for the Studio workspace."""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QMenu, QMessageBox, QRadioButton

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
from search_cache import Candidate
from ui.models import (
    COL_CODE, COL_MODE, COL_NORMALIZED, COL_ORIGINAL, COL_RENAME, COL_STATUS,
    action_counts, all_counts, matches_filter,
)
from ui.theme_manager import DARK, LIGHT, contrast_ratio

try:
    from v120_helpers import FakeNetwork, make_detail_page, make_search_page, response
except ModuleNotFoundError:
    from tests.v120_helpers import FakeNetwork, make_detail_page, make_search_page, response


class StudioGuiTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.rootdir = Path(tmp.name); self.folder = self.rootdir / "videos"; self.folder.mkdir()
        self.data = self.rootdir / "data"; self.ui = self.rootdir / "ui.ini"
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(app, "MIN_REQUEST_INTERVAL", 0.0))
        self.stack.enter_context(patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok))
        self.stack.enter_context(patch.object(QMessageBox, "critical", return_value=QMessageBox.StandardButton.Ok))
        self.question = self.stack.enter_context(patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No))
        self._windows = []

    def tearDown(self):
        for w in reversed(self._windows):
            try: close_window(w)
            except Exception: pass

    def window(self, **kwargs):
        w = make_window(self.data, ui_path=self.ui, **kwargs); self._windows.append(w); return w

    def video(self, name):
        p = self.folder / name; p.write_bytes(b"video"); return p

    def scan(self, w, recursive=False):
        w.pathbar.recursive_check.blockSignals(True); w.pathbar.recursive_check.setChecked(recursive); w.pathbar.recursive_check.blockSignals(False)
        self.assertTrue(scan_through_ui(w, self.folder)); wait_idle(w); qwait(40)

    def click_row(self, w, row: int, modifier=Qt.KeyboardModifier.NoModifier):
        idx = w.proxy.index(row, COL_ORIGINAL)
        rect = w.table.visualRect(idx)
        QTest.mouseClick(w.table.viewport(), Qt.MouseButton.LeftButton, modifier, rect.center())
        qwait(80)

    def rows(self, w):
        return w.proxy.visible_items()

    def test_startup_defaults_and_widget_tree(self):
        w = self.window()
        self.assertEqual(w.windowTitle(), "SubtitleFinder v2.1.0")
        self.assertEqual(w.theme.mode, "dark"); self.assertEqual(w.theme.resolved, "dark")
        self.assertEqual(w.theme.density_key, "standard")
        self.assertEqual(w.theme.density.font_px, 14)
        self.assertEqual((w.theme.density.single_height, w.theme.density.double_height), (36, 50))
        self.assertEqual(QApplication.instance().font().pixelSize(), 14)
        self.assertFalse(w.busy)
        self.assertEqual(w.sidebar.task.state_label.text(), "未开始")
        self.assertEqual(w.sidebar.task.ring.percent, 0.0)
        self.assertIn("添加视频文件", w.empty_title.text())
        self.assertTrue(w.subtitle.isVisible())
        self.assertEqual(w.sidebar.width(), 200)
        self.assertEqual(w.subtitle.width(), 360)
        self.assertEqual(w.toolbar.view_buttons["compact"].isChecked(), True)
        self.assertEqual(w.status_state_label.text(), "● 就绪")
        self.assertGreaterEqual(w.sidebar.minimumWidth(), 180); self.assertLessEqual(w.sidebar.maximumWidth(), 220)
        self.assertEqual(w.subtitle.minimumWidth(), 300); self.assertEqual(w.subtitle.maximumWidth(), 480)

    def test_keyword_search_category_filter_and_clear(self):
        for name in ("AAA-001.mp4", "BBB-002.mp4", "CCC-003.mp4"):
            self.video(name)
        w = self.window(); self.scan(w)
        self.assertEqual(w.proxy.rowCount(), 3)
        w.toolbar.search_edit.setText("BBB")
        self.assertTrue(wait_until(lambda: w.query == "BBB" and w.proxy.rowCount() == 1, 2))
        qwait(80)
        self.assertEqual(self.rows(w)[0].code, "BBB-002")
        self.assertEqual(w.foot_hint.text()[:4], "筛选内 ")
        w.sidebar.buttons["pending"].click(); qwait(60)
        self.assertEqual(w.filter_key, "pending"); self.assertEqual(w.proxy.rowCount(), 1)
        w.sidebar.buttons["skipped"].click(); qwait(60)
        self.assertEqual(w.proxy.rowCount(), 0); self.assertEqual(w.table_stack.currentWidget(), w.empty_page)
        self.assertTrue(w.empty_title.text())
        w.clear_filters_and_query(); qwait(80)
        self.assertEqual(w.query, ""); self.assertEqual(w.filter_key, "all"); self.assertEqual(w.proxy.rowCount(), 3)
        self.assertEqual(w.toolbar.search_edit.text(), "")
        self.assertEqual(w.table_stack.currentWidget(), w.table)
        # category and keyword combine, and clearing from the toolbar menu works.
        w.toolbar.filter_actions["pending"].trigger(); qwait(50)
        w.toolbar.search_edit.setText("ccc"); qwait(180)
        self.assertEqual(w.filter_key, "pending"); self.assertEqual(w.proxy.rowCount(), 1)
        w.toolbar.act_clear_filters.trigger(); qwait(80)
        self.assertEqual(w.proxy.rowCount(), 3); self.assertFalse(w.toolbar.filter_actions["pending"].isChecked())

    def test_sort_preserves_item_selection_and_ctrl_a_selects_visible_only(self):
        for name in ("CCC-003.mp4", "AAA-001.mp4", "BBB-002.mp4"):
            self.video(name)
        w = self.window(); self.scan(w); qwait(80)
        self.assertEqual([i.code for i in self.rows(w)], ["AAA-001", "BBB-002", "CCC-003"])
        # default selection after scan is the first visually visible video.
        self.assertEqual([i.code for i in w._selected_items()], ["AAA-001"])
        w.table.sortByColumn(COL_CODE, Qt.SortOrder.DescendingOrder); qwait(100)
        self.assertEqual([i.code for i in self.rows(w)], ["CCC-003", "BBB-002", "AAA-001"])
        self.assertEqual([i.code for i in w._selected_items()], ["AAA-001"])
        selected = next(i for i in w.model.items if i.code == "BBB-002")
        select_items(w, [selected])
        w.table.sortByColumn(COL_CODE, Qt.SortOrder.AscendingOrder); qwait(100)
        self.assertEqual([i.code for i in w._selected_items()], ["BBB-002"])
        w.table.sortByColumn(COL_STATUS, Qt.SortOrder.AscendingOrder); qwait(80)
        self.assertEqual([i.code for i in w._selected_items()], ["BBB-002"])
        # Ctrl+A is handled by the table only while the table has focus.
        w.table.setFocus(); qwait(30)
        QTest.keyClick(w.table, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier); qwait(80)
        self.assertEqual(len(w._selected_items()), w.proxy.rowCount())
        self.assertTrue(w.toolbar.act_download_selected.text().endswith("（0）"))
        # With a keyword filter only visible rows can be selected by Ctrl+A.
        w.toolbar.search_edit.setText("AAA")
        self.assertTrue(wait_until(lambda: w.query == "AAA" and w.proxy.rowCount() == 1, 2))
        w.table.setFocus(); QTest.keyClick(w.table, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier); qwait(80)
        self.assertEqual([i.code for i in w._selected_items()], ["AAA-001"])

    def test_ctrl_and_shift_multiselect_use_qt_extended_selection(self):
        for i in range(1, 6):
            self.video(f"MULTI-{i:03d}.mp4")
        w = self.window(); self.scan(w); qwait(80)
        w.table.setFocus(); qwait(30)
        self.click_row(w, 0)
        self.assertEqual([i.code for i in w._selected_items()], ["MULTI-001"])
        self.click_row(w, 3, Qt.KeyboardModifier.ShiftModifier)
        self.assertEqual([i.code for i in w._selected_items()], ["MULTI-001", "MULTI-002", "MULTI-003", "MULTI-004"])
        self.assertEqual(w.toolbar.act_search_selected.text(), "搜索选中视频（4）")
        self.click_row(w, 1, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual([i.code for i in w._selected_items()], ["MULTI-001", "MULTI-003", "MULTI-004"])
        self.assertEqual(w.toolbar.act_search_selected.text(), "搜索选中视频（3）")
        self.assertIn("已选 3 个", w.foot_hint.text())
        self.click_row(w, 0, Qt.KeyboardModifier.ControlModifier)
        self.assertNotIn("MULTI-001.mp4", [i.video.name for i in w._selected_items()])
        self.assertFalse(w.busy)

    def test_switching_file_updates_inspector_candidates_and_keeps_choice(self):
        from subtitle_finder import Item
        w = self.window()
        va = self.video("AAA-001.mp4"); vb = self.video("BBB-002.mp4")
        ca = [Candidate("AAA-001.zh", "https://www.subtitlecat.com/subs/1/a.html", "https://www.subtitlecat.com/subs/1/a-zh.srt", "https://www.subtitlecat.com/subs/1/a-tw.srt"),
              Candidate("AAA-001.CN", "https://www.subtitlecat.com/subs/2/a.html", "https://www.subtitlecat.com/subs/2/a-zh.srt")]
        cb = [Candidate("BBB-002.zh", "https://www.subtitlecat.com/subs/3/b.html", "https://www.subtitlecat.com/subs/3/b-zh.srt")]
        ia = Item(va, "AAA-001", ca, "找到 2 个中文来源字幕", normalized=va, normalize_status="无需修改", query_mode="缓存命中")
        ib = Item(vb, "BBB-002", cb, "找到 1 个中文来源字幕", normalized=vb, normalize_status="无需修改", query_mode="新增番号")
        w.items = [ia, ib]; w.model.set_items(w.items)
        select_items(w, [ia]); qwait(60)
        self.assertEqual([i.code for i in w._selected_items()], ["AAA-001"])
        texts = [l.text() for l in w.subtitle.findChildren(QLabel)] + [b.text() for b in w.subtitle.findChildren(QRadioButton)]
        self.assertTrue(any("AAA-001.zh" in t for t in texts))
        self.assertFalse(any("BBB-002.zh" in t for t in texts))
        self.assertEqual(w.subtitle.candidate_list.count(), 2)
        self.assertEqual(w.subtitle.candidate_list.itemWidget(w.subtitle.candidate_list.item(0)).radio.isChecked(), True)
        w._on_candidate_selected(1); qwait(60)
        self.assertEqual(w._chosen_candidates[id(ia)], 1)
        card = w.subtitle.candidate_list.itemWidget(w.subtitle.candidate_list.item(1))
        self.assertTrue(card.radio.isChecked())
        texts = [l.text() for l in w.subtitle.findChildren(QLabel)] + [b.text() for b in w.subtitle.findChildren(QRadioButton)]
        self.assertTrue(any("AAA-001.srt" in t for t in texts))
        select_items(w, [ib]); qwait(60)
        texts = [l.text() for l in w.subtitle.findChildren(QLabel)] + [b.text() for b in w.subtitle.findChildren(QRadioButton)]
        self.assertTrue(any("BBB-002.zh" in t for t in texts))
        self.assertFalse(any("AAA-001.zh" in t for t in texts))
        self.assertTrue(any("BBB-002.srt" in t for t in texts))
        select_items(w, [ia]); qwait(60)
        card = w.subtitle.candidate_list.itemWidget(w.subtitle.candidate_list.item(1))
        self.assertTrue(card.radio.isChecked())
        # selecting the other candidate changes the chosen candidate and the
        # save target remains the exact same-name pure .srt.
        w._on_candidate_selected(0); qwait(50)
        self.assertEqual(w._chosen_candidates[id(ia)], 0)
        self.assertEqual(any("AAA-001.srt" in l.text() for l in w.subtitle.findChildren(QLabel)), True)

    def test_density_setting_exists_and_restores_across_runs(self):
        self.video("MEYD-911_restored.mp4"); self.video("SAFE-503.mp4")
        w = self.window(); self.scan(w); qwait(80)
        changed = next(i for i in w.model.items if i.code == "MEYD-911")
        single = next(i for i in w.model.items if i.code == "SAFE-503")
        def row_height(item):
            src = w.model.index(w.model.row_for_item(item), 0); return w.table.rowHeight(w.proxy.mapFromSource(src).row())
        self.assertEqual(row_height(changed), 50); self.assertEqual(row_height(single), 36)
        w.open_settings(); dlg = w._settings_dialog; qwait(40)
        self.assertEqual(dlg.density_combo.currentText(), "标准")
        dlg.density_combo.setCurrentIndex(dlg.density_combo.findData("compact")); qwait(160)
        self.assertEqual(w.theme.density_key, "compact")
        self.assertEqual(w.theme.density.font_px, 12)
        self.assertEqual(QApplication.instance().font().pixelSize(), 12)
        self.assertEqual(row_height(changed), 42); self.assertEqual(row_height(single), 28)
        dlg.density_combo.setCurrentIndex(dlg.density_combo.findData("comfortable")); qwait(160)
        self.assertEqual(w.theme.density_key, "comfortable")
        self.assertEqual(w.theme.density.font_px, 15)
        self.assertEqual(row_height(changed), 58); self.assertEqual(row_height(single), 42)
        dlg.reject(); qwait(40); close_window(w); self._windows.remove(w)
        w2 = self.window(); qwait(50)
        self.assertEqual(w2.theme.density_key, "comfortable")
        self.assertEqual(QApplication.instance().font().pixelSize(), 15)

    def test_theme_switching_persistence_and_contrast_floor(self):
        w = self.window(); self.video("THEME-001.mp4")
        w.header.theme_actions["light"].trigger(); qwait(120)
        self.assertEqual(w.theme.mode, "light"); self.assertEqual(w.theme.resolved, "light")
        self.assertIn(LIGHT["bg_window"], QApplication.instance().styleSheet())
        self.assertTrue(w.toolbar.act_search_all.text().startswith("批量搜索全部"))
        self.assertEqual(w.prefs.theme(), "light")
        w._on_theme_requested("dark"); qwait(100)
        self.assertEqual(w.theme.resolved, "dark")
        w._on_theme_requested("system"); qwait(80)
        self.assertEqual(w.theme.mode, "system"); self.assertIn(w.theme.resolved, ("dark", "light"))
        w._on_theme_requested("light"); qwait(80); close_window(w); self._windows.remove(w)
        w2 = self.window(); qwait(50)
        self.assertEqual(w2.theme.mode, "light")
        pairs = [("text", "bg_panel"), ("text2", "bg_panel"), ("text3", "bg_panel"), ("text3", "bg_nav"),
                 ("accent_text", "bg_panel"), ("accent_text", "accent_soft"), ("success", "bg_panel"),
                 ("warning", "bg_panel"), ("error", "bg_panel"), ("orange", "bg_panel"), ("info", "bg_panel"),
                 ("cyan", "bg_panel"), ("cache", "bg_panel"), ("accent_ink", "accent")]
        for theme in (DARK, LIGHT):
            for fg, bg in pairs:
                self.assertGreaterEqual(contrast_ratio(theme[fg], theme[bg]), 4.5, f"{fg} on {bg}")

    def test_ultrawide_auto_compare_respects_manual_choice_and_panel_limits(self):
        self.video("WIDE-001.mp4")
        w = self.window(size=(3440, 1440)); qwait(220)
        self.scan(w); qwait(120)
        self.assertEqual(w.width(), 3440)
        self.assertEqual(w._view_mode, "compare")
        self.assertFalse(w.table.isColumnHidden(COL_NORMALIZED))
        self.assertTrue(w.toolbar.view_buttons["compare"].isChecked())
        self.assertGreaterEqual(w.main_area.width(), 2800)
        self.assertEqual(w.sidebar.width(), 200)
        self.assertEqual(w.subtitle.width(), 360)
        self.assertLessEqual(w.sidebar.width(), 220); self.assertLessEqual(w.subtitle.width(), 480)
        self.assertLess(w.table.columnWidth(COL_RENAME), w.table.columnWidth(COL_ORIGINAL))
        self.assertLess(w.table.columnWidth(COL_MODE), w.table.columnWidth(COL_NORMALIZED))
        self.assertEqual(w.toolbar._compact, False)
        # Manual compact must win over the automatic ultrawide rule and persist.
        w.toolbar.view_buttons["compact"].click(); qwait(100)
        self.assertEqual(w._view_mode, "compact"); self.assertTrue(w.table.isColumnHidden(COL_NORMALIZED))
        self.assertEqual(w.prefs.view_mode_preference(), "compact")
        close_window(w); self._windows.remove(w)
        w2 = self.window(size=(2560, 1440)); qwait(160)
        self.assertEqual(w2._view_mode, "compact")
        w2.toolbar.view_buttons["compare"].click(); qwait(80)
        self.assertEqual(w2.prefs.view_mode_preference(), "compare")
        w2.resize(1600, 960); qwait(180)
        self.assertEqual(w2._view_mode, "compare")
        self.assertTrue(w2.table.isColumnHidden(COL_NORMALIZED) is False)
        # A very large manual drag cannot defeat the declared inspector limits.
        w2.splitter.setSizes([200, 1000, 480]); qwait(60); w2._on_splitter_moved(0, 1)
        self.assertLessEqual(w2.subtitle.width(), 480)
        self.assertGreaterEqual(w2.subtitle.width(), 300)

    def test_panel_collapse_width_and_folder_preferences_persist(self):
        self.video("PANEL-001.mp4")
        w = self.window(); self.scan(w)
        self.assertEqual((w.sidebar.width(), w.subtitle.width()), (200, 360))
        w.splitter.setSizes([219, 900, 430]); qwait(100); w._on_splitter_moved(0, 0); qwait(30)
        self.assertEqual(w.sidebar.width(), 219); self.assertEqual(w.subtitle.width(), 430)
        w.toggle_sidebar(); qwait(100)
        self.assertTrue(w.nav_collapsed); self.assertTrue(48 <= w.sidebar.width() <= 56)
        self.assertTrue(w.sidebar.buttons["all"].collapsed)
        self.assertEqual(w.sidebar.collapse_btn.toolTip(), "展开侧边栏")
        w.toggle_inspector(); qwait(100)
        self.assertTrue(w.inspector_collapsed); self.assertFalse(w.subtitle.isVisible())
        w.pathbar.recursive_check.setChecked(True); wait_idle(w); qwait(60)
        close_window(w); self._windows.remove(w)
        w2 = self.window(); qwait(200)
        self.assertTrue(w2.nav_collapsed); self.assertTrue(w2.inspector_collapsed)
        self.assertTrue(48 <= w2.sidebar.width() <= 56); self.assertFalse(w2.subtitle.isVisible())
        self.assertEqual(w2.pathbar.folder_edit.text(), str(self.folder))
        self.assertTrue(w2.pathbar.recursive_check.isChecked())
        self.assertEqual(w2.prefs.get_int("layout/nav_width_expanded", 0), 219)
        self.assertEqual(w2.prefs.get_int("layout/inspector_width", 0), 430)
        w2.toggle_sidebar(); w2.toggle_inspector(); qwait(180)
        self.assertFalse(w2.nav_collapsed); self.assertFalse(w2.inspector_collapsed)
        self.assertTrue(w2.subtitle.isVisible())
        self.assertLessEqual(w2.sidebar.width(), 220)
        self.assertGreaterEqual(w2.sidebar.width(), 210)
        self.assertGreaterEqual(w2.subtitle.width(), 420)

    def test_search_scopes_honor_selection_filter_and_all_confirm(self):
        for name in ("AAA-001.mp4", "BBB-002.mp4", "CCC-003.mp4", "DDD-004.mp4"):
            self.video(name)
        def handler(url):
            from urllib.parse import parse_qs, urlsplit
            p = urlsplit(url); code = parse_qs(p.query).get("search", [""])[0]
            return response(make_search_page(code))
        net = FakeNetwork(handler); self.stack.enter_context(patch.object(app, "urlopen", net))
        w = self.window(); self.scan(w); qwait(80)
        w.toolbar.search_edit.setText("BBB-002"); self.assertTrue(wait_until(lambda: w.proxy.rowCount() == 1, 2))
        w._refresh_derived(force=True)
        self.assertEqual(w.toolbar.act_search_filtered.text(), "搜索当前筛选结果（1）")
        self.assertIn("含当前未显示", w.toolbar.act_search_all.text())
        w.toolbar.act_search_filtered.trigger(); self.assertTrue(wait_idle(w))
        requested = [__import__("urllib.parse", fromlist=["parse_qs"]).parse_qs(__import__("urllib.parse", fromlist=["urlsplit"]).urlsplit(u).query).get("search", [""])[0] for u in net.calls]
        self.assertEqual(requested, ["BBB-002"])
        self.assertEqual(w.last_stats.network_tasks_total, 1)
        self.assertEqual(by_original(w)["AAA-001.mp4"].status, "待搜索")
        # Normal plain search of selected items does not touch hidden/unselected rows.
        w.clear_filters_and_query(); qwait(60)
        selection = [by_original(w)["AAA-001.mp4"], by_original(w)["CCC-003.mp4"]]
        select_items(w, selection); qwait(40)
        self.assertEqual(w.toolbar.act_search_selected.text(), "搜索选中视频（2）")
        before = len(net.calls)
        w.toolbar.act_search_selected.trigger(); self.assertTrue(wait_idle(w))
        new_codes = [u for u in net.calls[before:] if "index.php" in u]
        self.assertEqual(len(new_codes), 2)
        self.assertEqual(by_original(w)["DDD-004.mp4"].status, "待搜索")
        # With a filter active, searching ALL explicitly mentions hidden results and asks.
        w.toolbar.search_edit.setText("BBB-002"); self.assertTrue(wait_until(lambda: w.proxy.rowCount() == 1, 2))
        w._refresh_derived(force=True)
        self.assertEqual(self.question.call_count, 0)
        before = len(net.calls)
        w.toolbar.act_search_all.trigger(); qwait(80)
        self.assertEqual(self.question.call_count, 1)
        self.assertIn("未显示", self.question.call_args.args[2])
        self.assertEqual(len(net.calls), before)
        self.assertEqual(w.busy, False)
        self.question.return_value = QMessageBox.StandardButton.Yes
        w.toolbar.act_search_all.trigger(); self.assertTrue(wait_idle(w))
        self.assertGreater(len(net.calls), before)
        for item in w.model.items:
            self.assertIn("未搜索到", item.status)

    def test_download_scopes_current_selected_filtered_all(self):
        from subtitle_finder import Item
        srt = b"1\n00:00:01,000 --> 00:00:02,000\nhello\n"
        def handler(url):
            if url.endswith(".srt"):
                return response(srt)
            return response(b"not found", status=404)
        self.stack.enter_context(patch.object(app, "urlopen", FakeNetwork(handler)))
        w = self.window()
        items = []
        for i, code in enumerate(("AAA-001", "BBB-002", "CCC-003", "DDD-004", "EEE-005", "FFF-006")):
            p = self.folder / f"{code}.mp4"; p.write_bytes(b"v")
            cands = [Candidate(f"{code}.zh", f"https://www.subtitlecat.com/subs/{i}/p0.html", f"https://www.subtitlecat.com/subs/{i}/z0.srt"),
                     Candidate(f"{code}.CN", f"https://www.subtitlecat.com/subs/{i}/p1.html", f"https://www.subtitlecat.com/subs/{i}/z1.srt")]
            items.append(Item(p, code, cands, "找到 2 个中文来源字幕", normalized=p, normalize_status="无需修改", query_mode="新增番号"))
        w.items = items; w.model.set_items(w.items); qwait(80)
        select_items(w, [items[0]])
        w._refresh_derived(force=True)
        self.assertTrue(w.toolbar.act_download_current.isEnabled())
        self.assertEqual(w.toolbar.act_download_current.text(), "下载当前候选字幕（1）")
        w._on_candidate_selected(1); qwait(40)
        w._download_current(); self.assertTrue(wait_idle(w))
        self.assertEqual(items[0].status, "已下载 AAA-001.srt")
        self.assertTrue((self.folder / "AAA-001.srt").is_file())
        self.assertEqual((self.folder / "AAA-001.srt").read_bytes(), srt)
        self.assertEqual(w.status_state_label.text(), "✓ 下载完成：已保存 1 个，失败 0 个。")
        # Selected scope: only the two explicitly selected videos.
        select_items(w, [items[1], items[2]]); qwait(40)
        self.assertEqual(w.toolbar.act_download_selected.text(), "下载选中视频的最佳字幕（2）")
        w.toolbar.act_download_selected.trigger(); self.assertTrue(wait_idle(w))
        self.assertEqual(items[1].status, "已下载 BBB-002.srt"); self.assertEqual(items[2].status, "已下载 CCC-003.srt")
        self.assertIn("找到 2 个中文来源字幕", items[3].status)
        self.assertFalse((self.folder / "DDD-004.srt").exists())
        # Filtered scope: query narrows to one item while five remain downloadable overall.
        w.toolbar.search_edit.setText("DDD-004"); self.assertTrue(wait_until(lambda: w.proxy.rowCount() == 1, 2))
        w._refresh_derived(force=True)
        self.assertEqual(w.toolbar.act_download_filtered.text(), "下载当前筛选结果的最佳字幕（1）")
        self.assertEqual(w.toolbar.act_download_all.text(), "下载全部最佳字幕（3）（含当前未显示）")
        w.toolbar.act_download_filtered.trigger(); self.assertTrue(wait_idle(w))
        self.assertEqual(items[3].status, "已下载 DDD-004.srt")
        self.assertFalse((self.folder / "EEE-005.srt").exists())
        # All scope: explicit confirm mentions hidden records, then downloads the rest.
        self.assertEqual(w.toolbar.act_download_all.text(), "下载全部最佳字幕（2）（含当前未显示）")
        before = self.question.call_count
        w.toolbar.act_download_all.trigger(); qwait(100)
        self.assertEqual(self.question.call_count, before + 1)
        self.assertIn("未显示", self.question.call_args.args[2])
        self.assertEqual((self.folder / "EEE-005.srt").exists(), False)
        self.question.return_value = QMessageBox.StandardButton.Yes
        w.toolbar.act_download_all.trigger(); self.assertTrue(wait_idle(w))
        self.assertEqual(items[4].status, "已下载 EEE-005.srt"); self.assertEqual(items[5].status, "已下载 FFF-006.srt")
        self.assertFalse(w.toolbar.act_download_all.isEnabled())
        self.assertTrue((self.folder / "FFF-006.srt").is_file())

    def test_rename_scopes_selected_filtered_all_and_hidden_warning(self):
        for name in ("AAA-001_restored.mp4", "BBB-002_restored.mp4", "CCC-003_restored.mp4", "DDD-004_restored.mp4", "EEE-005.mp4"):
            self.video(name)
        w = self.window(); self.scan(w); qwait(80)
        by = by_original(w)
        select_items(w, [by["AAA-001_restored.mp4"]]); qwait(40)
        self.assertEqual(w.toolbar.act_rename_selected.text(), "重命名选中视频（1）")
        w.toolbar.act_rename_selected.trigger(); dlg = w._rename_dialog; qwait(60)
        self.assertTrue(wait_until(lambda: dlg.plan is not None and not dlg._computing, 5))
        qwait(20)
        self.assertIsNotNone(dlg); self.assertEqual([i.code for i in dlg.targets], ["AAA-001"])
        self.assertTrue(dlg._cancel.isDefault()); dlg.accept()
        self.assertTrue(wait_until(lambda: not w.busy and w._pending_rename_summary is None, 15)); wait_idle(w)
        self.assertTrue((self.folder / "AAA-001-U.mp4").exists()); self.assertTrue((self.folder / "BBB-002_restored.mp4").exists())
        # Filtered scope: only the visible BBB row is previewed and renamed.
        w.toolbar.search_edit.setText("BBB-002"); self.assertTrue(wait_until(lambda: w.proxy.rowCount() == 1, 2))
        w._refresh_derived(force=True)
        self.assertEqual(w.toolbar.act_rename_filtered.text(), "重命名当前筛选结果（1）")
        self.assertIn("含当前未显示", w.toolbar.act_rename_all.text())
        w.toolbar.act_rename_filtered.trigger(); dlg = w._rename_dialog; qwait(60)
        self.assertTrue(wait_until(lambda: dlg.plan is not None and not dlg._computing, 5))
        qwait(20)
        self.assertEqual([i.code for i in dlg.targets], ["BBB-002"]); dlg.accept()
        self.assertTrue(wait_until(lambda: not w.busy and w._pending_rename_summary is None, 15)); wait_idle(w)
        self.assertTrue((self.folder / "BBB-002-U.mp4").exists())
        self.assertTrue((self.folder / "CCC-003_restored.mp4").exists())
        # All-with-filter still previews hidden items and states that explicitly.
        w.toolbar.search_edit.setText("CCC-003"); self.assertTrue(wait_until(lambda: w.proxy.rowCount() == 1, 2))
        w._refresh_derived(force=True)
        # The editor now accepts every recognized row (including canonical
        # EEE-005), while the default checked targets remain the two pending
        # renames CCC-003 and DDD-004.
        self.assertEqual(w.toolbar.act_rename_all.text(), "重命名全部可处理视频（5）（含当前未显示）")
        w.toolbar.act_rename_all.trigger(); dlg = w._rename_dialog; qwait(60)
        self.assertTrue(wait_until(lambda: dlg.plan is not None and not dlg._computing, 5))
        qwait(20)
        self.assertEqual({i.code for i in dlg.targets}, {"CCC-003", "DDD-004"})
        labels = [l.text() for l in dlg.findChildren(QLabel)]
        self.assertTrue(any("包含当前未显示的" in t for t in labels), labels)
        self.assertTrue(dlg._cancel.isDefault())
        dlg.reject(); qwait(50)
        self.assertTrue((self.folder / "CCC-003_restored.mp4").exists())

    def test_command_palette_filter_enter_escape_and_busy_disabled(self):
        w = self.window(); qwait(60)
        w.open_command_palette(); qwait(80); p = w._palette
        self.assertIsNotNone(p); self.assertTrue(p.isVisible())
        self.assertEqual({c.group for c in p._commands}, {"操作", "结果", "视图", "设置", "外观"})
        p.input.setText("主题"); qwait(40)
        self.assertEqual([c.id for c in p._visible], ["theme"])
        QTest.keyClick(p.input, Qt.Key.Key_Return); qwait(180)
        self.assertFalse(p.isVisible()); self.assertEqual(w.theme.resolved, "light")
        w.open_command_palette(); qwait(60); p = w._palette
        p.input.setText("没有这样的命令"); qwait(40)
        self.assertEqual(p._visible, []); self.assertEqual(p.list.count(), 1)
        QTest.keyClick(p.input, Qt.Key.Key_Escape); qwait(60)
        self.assertFalse(p.isVisible())
        w.busy = True; w.operation = "search"
        cmds = {c.id: c for c in w._command_list()}
        self.assertFalse(cmds["settings"].enabled); self.assertFalse(cmds["rename-all"].enabled)
        self.assertTrue(cmds["cancel"].enabled); self.assertTrue(cmds["theme"].enabled)
        w.busy = False; w.operation = ""
        shortcuts = {s.key().toString() for s in w._shortcuts}
        self.assertTrue({"Ctrl+K", "Ctrl+F", "Ctrl+O", "Ctrl+,", "F5", "F2"}.issubset(shortcuts))

    def test_copy_shortcut_context_menu_and_escape_scope(self):
        self.video("CTX-001.mp4"); self.video("CTX-002.mp4")
        w = self.window(); self.scan(w); qwait(80)
        rows = self.rows(w); target = rows[0]
        select_items(w, [target]); qwait(30)
        w.table.setFocus(); QTest.keyClick(w.table, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier); qwait(60)
        self.assertEqual(QApplication.clipboard().text(), target.code)
        select_items(w, rows[:2]); w.table.setFocus()
        QTest.keyClick(w.table, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier); qwait(60)
        self.assertEqual(QApplication.clipboard().text(), "\n".join(i.code for i in rows[:2]))
        # Native context menu on the table exposes copy/reveal/search/download actions.
        point = w.table.visualRect(w.proxy.index(0, COL_CODE)).center()
        w._show_context_menu(point); qwait(80)
        menu = QApplication.activePopupWidget()
        self.assertIsInstance(menu, QMenu)
        labels = [a.text() for a in menu.actions() if not a.isSeparator()]
        for wanted in ("复制番号", "复制文件名", "复制规范文件名", "复制完整路径", "打开文件所在位置", "搜索选中视频", "强制重新搜索", "下载最佳候选"):
            self.assertIn(wanted, labels)
        menu.close(); qwait(20)


if __name__ == "__main__":
    unittest.main()
