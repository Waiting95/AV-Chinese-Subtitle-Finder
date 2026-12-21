"""v2.0.1 Studio readability, notification, detail and density acceptance tests."""

from __future__ import annotations

from contextlib import ExitStack
import hashlib
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QColor, QDesktopServices, QFontMetrics
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QCheckBox, QLabel, QPushButton

try:
    from qt_helpers import (
        close_window, make_window, qwait, scan_through_ui, select_items, wait_idle,
    )
except ModuleNotFoundError:
    from tests.qt_helpers import (
        close_window, make_window, qwait, scan_through_ui, select_items, wait_idle,
    )

import subtitle_finder as app
from search_cache import Candidate
from ui import __version__ as ui_version
from ui.icons import brand_pixmap
from ui.main_window import Toast
from ui.models import (
    COL_CODE, COL_MODE, COL_NORMALIZED, COL_ORIGINAL, COL_RENAME, COL_SPACER, COL_STATUS,
    ROLE_RAW_STATUS, file_processing_display, file_processing_tooltip, matches_filter,
    matches_query, query_display, query_tooltip, subtitle_display, subtitle_tooltip,
)
from ui.theme_manager import DARK, LIGHT, build_stylesheet, contrast_ratio
from ui.widgets import ToggleSwitch


class V201GuiTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.rootdir = Path(tmp.name); self.folder = self.rootdir / "videos"; self.folder.mkdir()
        self.data = self.rootdir / "data"; self.ui = self.rootdir / "ui.ini"
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(app, "MIN_REQUEST_INTERVAL", 0.0))
        self._windows = []

    def tearDown(self):
        for w in reversed(self._windows):
            try: close_window(w)
            except Exception: pass

    def window(self, **kwargs):
        w = make_window(self.data, ui_path=self.ui, **kwargs); self._windows.append(w); return w

    def video(self, name):
        p = self.folder / name; p.write_bytes(b"video"); return p

    def scan(self, w):
        self.assertTrue(scan_through_ui(w, self.folder)); wait_idle(w); qwait(40)

    @staticmethod
    def texts(widget):
        return "\n".join(lab.text() for lab in widget.findChildren(QLabel))

    # ------------------------------------------------------------------ brand/theme
    def test_version_single_source_and_original_a1_assets(self):
        self.assertEqual(app.VERSION, "2.0.1")
        self.assertEqual(ui_version, app.VERSION)
        repo = Path(app.__file__).resolve().parent
        src = repo / "resources" / "branding" / "A1"
        ico = repo / "resources" / "app.ico"; png = repo / "resources" / "app.png"
        self.assertEqual(ico.read_bytes(), (src / "SubtitleFinder-A1.ico").read_bytes())
        self.assertEqual(png.read_bytes(), (src / "SubtitleFinder-A1.png").read_bytes())
        from scripts.make_icon import REQUIRED_ICO_SIZES, ico_sizes
        self.assertEqual(ico_sizes(ico), tuple(REQUIRED_ICO_SIZES))
        self.assertEqual(ico_sizes(ico), (16, 20, 24, 32, 40, 48, 64, 96, 128, 256))

        w = self.window(); qwait(80)
        self.assertEqual(w.windowTitle(), "SubtitleFinder v2.0.1")
        self.assertEqual(w.header.version.text(), "v2.0.1")
        self.assertEqual(QApplication.instance().applicationDisplayName(), "SubtitleFinder v2.0.1")
        def center(pic):
            img = pic.toImage(); c = img.pixelColor(img.width() // 2, img.height() // 2)
            return (c.red(), c.green(), c.blue())
        def close_color(actual, expected, tolerance=2):
            return all(abs(a - b) <= tolerance for a, b in zip(actual, expected))
        self.assertTrue(close_color(center(w.header.logo.pixmap()), center(brand_pixmap("dark", 30))))
        self.assertFalse(w.header.logo.pixmap().isNull())
        w._on_theme_requested("light"); qwait(120)
        self.assertTrue(close_color(center(w.header.logo.pixmap()), center(brand_pixmap("light", 30))))
        self.assertNotEqual(center(brand_pixmap("dark", 30)), center(brand_pixmap("light", 30)))

        w.open_settings(); dlg = w._settings_dialog; qwait(130)
        dlg.nav.setCurrentRow(dlg._nav_index["about"]); qwait(100)
        self.assertTrue(close_color(center(dlg.about_logo.pixmap()), center(brand_pixmap("light", 96))))
        self.assertIn("2.0.1", self.texts(dlg))
        w._on_theme_requested("dark"); qwait(140)
        self.assertTrue(close_color(center(dlg.about_logo.pixmap()), center(brand_pixmap("dark", 96))))
        dlg.reject(); qwait(80)
        self.assertEqual(w.theme.resolved, "dark")

    def test_theme_tokens_controls_and_self_drawn_state_contrast(self):
        self.assertEqual(DARK["bg_window"], "#101114"); self.assertEqual(DARK["bg_panel"], "#17181c")
        self.assertEqual(DARK["bg_hover"], "#22242b"); self.assertEqual(DARK["bg_selected"], "#292d48")
        self.assertEqual(DARK["border"], "#2a2c33"); self.assertEqual(DARK["text"], "#e8e9ed")
        self.assertEqual(DARK["text2"], "#9ca3af"); self.assertEqual(DARK["accent"], "#8b93ff")
        self.assertEqual(DARK["success"], "#4ade80"); self.assertEqual(DARK["warning"], "#fbbf24")
        self.assertEqual(DARK["error"], "#f87171")
        self.assertEqual(set(DARK), set(LIGHT))
        text_pairs = [
            ("text", "bg_window"), ("text", "bg_panel"), ("text", "bg_nav"),
            ("text", "bg_hover"), ("text", "bg_selected"), ("text", "bg_row_hover"),
            ("text2", "bg_panel"), ("text2", "bg_hover"), ("text2", "bg_selected"),
            ("text3", "bg_panel"), ("text3", "bg_hover"), ("text3", "bg_selected"),
            ("accent_text", "bg_panel"), ("accent_text", "accent_soft"),
            ("accent_text", "accent_soft_hover"), ("success", "bg_panel"),
            ("success", "bg_selected"), ("warning", "bg_panel"), ("warning", "bg_selected"),
            ("error", "bg_panel"), ("error", "bg_selected"),
            ("success", "success_soft"), ("warning", "warning_soft"), ("error", "error_soft"),
            ("accent_ink", "accent"), ("accent_ink", "accent_hover"),
            ("error_ink", "error"), ("text", "selection"),
        ]
        boundary_pairs = [
            ("focus", "bg_panel"), ("focus", "bg_window"), ("focus", "bg_input"),
            ("control_border", "bg_panel"), ("control_border", "bg_input"), ("control_border", "bg_raised"),
            ("border_strong", "bg_panel"), ("border_strong", "bg_window"),
            ("accent_border", "accent_soft"), ("switch_off", "bg_main"),
            ("switch_off_hover", "bg_main"), ("scroll", "bg_panel"),
            ("success", "bg_panel"), ("warning", "bg_panel"), ("error", "bg_panel"),
            ("accent_text", "bg_selected"),
        ]
        for name, tokens in (("dark", DARK), ("light", LIGHT)):
            for fg, bg in text_pairs:
                self.assertGreaterEqual(contrast_ratio(tokens[fg], tokens[bg]), 4.5, f"{name}: {fg} on {bg}")
            for fg, bg in boundary_pairs:
                self.assertGreaterEqual(contrast_ratio(tokens[fg], tokens[bg]), 3.0, f"{name}: {fg} on {bg}")
            # Switch knob is a graphical object (3:1), on-state knob is text-like.
            self.assertGreaterEqual(contrast_ratio(tokens["text"], tokens["switch_off"]), 3.0, name)
            self.assertGreaterEqual(contrast_ratio(tokens["accent_ink"], tokens["accent"]), 4.5, name)
        qss = (Path(app.__file__).resolve().parent / "resources" / "themes" / "studio.qss").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", qss))
        from ui.theme_manager import DENSITIES
        for tokens in (DARK, LIGHT):
            styled = build_stylesheet(tokens, DENSITIES["standard"])
            self.assertIn(tokens["control_border"], styled); self.assertNotIn("@", styled)

    def test_keyboard_focus_reaches_toolbar_and_switch_with_visible_ring(self):
        w = self.window(); qwait(100)
        w.activateWindow(); w.raise_(); qwait(140)
        button = w.toolbar.filter_btn
        before = button.grab().toImage()
        button.setFocus(Qt.FocusReason.TabFocusReason); qwait(120)
        self.assertTrue(button.hasFocus())
        after = button.grab().toImage()
        changed = sum(before.pixel(x, y) != after.pixel(x, y)
                      for x in range(before.width()) for y in range(before.height()))
        self.assertGreater(changed, 20)
        switch = w.pathbar.recursive_check
        before_switch = switch.grab().toImage()
        switch.setFocus(Qt.FocusReason.TabFocusReason); qwait(120)
        self.assertTrue(switch.hasFocus())
        after_switch = switch.grab().toImage()
        switch_changed = sum(before_switch.pixel(x, y) != after_switch.pixel(x, y)
                             for x in range(before_switch.width()) for y in range(before_switch.height()))
        self.assertGreater(switch_changed, 20)
        QTest.keyClick(switch, Qt.Key.Key_Tab); qwait(80)
        self.assertFalse(switch.hasFocus())

    # ------------------------------------------------------------------ controls
    def test_toggle_switch_label_click_keyboard_persistence_and_busy_disable(self):
        w = self.window(); sw = w.pathbar.recursive_check
        self.assertIsInstance(sw, ToggleSwitch); self.assertIsInstance(sw, QCheckBox)
        self.assertEqual(sw.accessibleName(), "包含子文件夹")
        self.assertFalse(sw.isChecked())
        self.assertTrue(sw.hitButton(QPoint(sw.width() - 4, sw.height() // 2)))
        QTest.mouseClick(sw, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         QPoint(sw.width() - 8, sw.height() // 2)); qwait(30)
        self.assertTrue(sw.isChecked()); self.assertTrue(w.prefs.recursive())
        sw.setFocus(); qwait(20)
        QTest.keyClick(sw, Qt.Key.Key_Space); qwait(30)
        self.assertFalse(sw.isChecked()); self.assertFalse(w.prefs.recursive())
        QTest.keyClick(sw, Qt.Key.Key_Space); qwait(30)
        self.assertTrue(sw.isChecked())
        # Persist the folder too, but do not scan yet.
        w.pathbar.folder_edit.setText(str(self.folder)); w._save_ui_state()
        close_window(w); self._windows.remove(w)
        import ui.main_window as main_window_mod
        scan_calls = []
        RealScanWorker = main_window_mod.ScanWorker
        class SpyScanWorker(RealScanWorker):
            def __init__(self, *args, **kwargs):
                scan_calls.append(args); super().__init__(*args, **kwargs)
        with patch.object(main_window_mod, "ScanWorker", SpyScanWorker):
            w2 = self.window(); qwait(220)
        sw2 = w2.pathbar.recursive_check
        self.assertTrue(sw2.isChecked()); self.assertEqual(w2.pathbar.folder_edit.text(), str(self.folder))
        self.assertEqual(scan_calls, []); self.assertFalse(w2.busy); self.assertEqual(w2.model.items, [])

        w2._set_busy(True, "search"); qwait(30)
        self.assertFalse(sw2.isEnabled()); before = sw2.isChecked()
        QTest.mouseClick(sw2, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         QPoint(sw2.width() - 8, sw2.height() // 2)); qwait(30)
        self.assertEqual(sw2.isChecked(), before)
        w2._set_busy(False); qwait(40)
        self.assertTrue(sw2.isEnabled())

    def test_toast_is_measured_clickthrough_coalesced_and_error_dismissible(self):
        self.video("AAA-001.mp4")
        w = self.window(); self.scan(w)
        self.assertTrue(w.toast.isVisible())
        self.assertEqual(w.toast._text.text(), "扫描完成 · 1 个视频 · 可重命名 0 个 · 冲突 0 个")
        self.assertTrue(w.toast.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents))
        self.assertEqual(w.toast.focusPolicy(), Qt.FocusPolicy.NoFocus)
        anchor = w._toast_anchor_rect()
        self.assertEqual(anchor, QRect(w.table.viewport().mapTo(w, QPoint(0, 0)), w.table.viewport().size()))
        self.assertGreaterEqual(w.toast.geometry().left(), anchor.left())
        self.assertLessEqual(w.toast.geometry().right(), anchor.right())
        self.assertEqual(anchor.y() + anchor.height() - (w.toast.y() + w.toast.height()), 24)
        self.assertFalse(w.toast._text.wordWrap())
        self.assertEqual(len(w.findChildren(Toast)), 1)

        long = "扫描告一段落，请检查下面的完整说明：" + "这是一段需要完整换行的长通知文字，不能遮住滚动条或截断。" * 13
        w.toast.show_message(long, "info", "info", w.theme, 10000); qwait(80)
        anchor = w._toast_anchor_rect()
        self.assertTrue(w.toast._text.wordWrap())
        self.assertGreater(w.toast.height(), 42)
        self.assertLessEqual(w.toast.geometry().right(), anchor.right())
        self.assertEqual(anchor.y() + anchor.height() - (w.toast.y() + w.toast.height()), 24)
        fm = w.toast._text.fontMetrics()
        needed = fm.boundingRect(QRect(0, 0, w.toast._text.width(), 9000), Qt.TextFlag.TextWordWrap, long).height()
        self.assertLessEqual(needed, w.toast._text.height() + 1)
        self.assertEqual(abs((w.toast.x() + w.toast.width() // 2) - (anchor.x() + anchor.width() // 2)) <= 1, True)

        w.resize(1280, 800); qwait(430)
        anchor = w._toast_anchor_rect()
        self.assertLessEqual(w.toast.geometry().right(), anchor.right())
        self.assertGreaterEqual(w.toast.geometry().left(), anchor.left())
        self.assertEqual(anchor.y() + anchor.height() - (w.toast.y() + w.toast.height()), 24)
        w.toggle_sidebar(); qwait(300)
        anchor = w._toast_anchor_rect()
        self.assertEqual(anchor.y() + anchor.height() - (w.toast.y() + w.toast.height()), 24)
        self.assertLessEqual(w.toast.geometry().right(), anchor.right())
        self.assertTrue(abs((w.toast.x() + w.toast.width() // 2) - (anchor.x() + anchor.width() // 2)) <= 1)
        w.toggle_sidebar(); qwait(250)
        w.resize(1600, 960); qwait(350)

        w.show_toast("第一条普通通知", "info", "info")
        w.show_toast("第二条覆盖普通通知", "success", "checkCircle"); qwait(60)
        self.assertEqual(w.toast._text.text(), "第二条覆盖普通通知"); self.assertEqual(len(w.findChildren(Toast)), 1)
        self.assertTrue(w.toast.isVisible())

        w.show_toast("需要手动关闭的错误", "error", "alertTriangle"); qwait(70)
        self.assertEqual(w.toast._text.text(), "需要手动关闭的错误")
        self.assertFalse(w.toast._timer.isActive()); self.assertTrue(w.toast.close_button.isVisible())
        self.assertEqual(w.toast.close_button.focusPolicy(), Qt.FocusPolicy.NoFocus)
        w.show_toast("排在错误后的消息", "info", "info"); qwait(50)
        self.assertEqual(w.toast._text.text(), "需要手动关闭的错误")
        QTest.mouseClick(w.toast.close_button, Qt.MouseButton.LeftButton); qwait(80)
        self.assertEqual(w.toast._text.text(), "排在错误后的消息"); self.assertTrue(w.toast.isVisible())
        self.assertTrue(w.toast._timer.isActive())
        w.toast.clear(); w.toast.show_message("短暂消息", "info", "info", w.theme, 30); qwait(90)
        self.assertFalse(w.toast.isVisible())

    # ------------------------------------------------------------------ state display
    def test_display_only_status_mapping_tooltips_sort_and_business_predicates(self):
        v = self.folder
        found = [Candidate("候选", "https://www.subtitlecat.com/subs/1/a.html", "https://www.subtitlecat.com/subs/1/a-zh.srt")]
        rows = [
            app.Item(v/"AAA-001.mp4", "AAA-001", [], "待搜索", normalized=v/"AAA-001-U.mp4", normalize_status="可重命名", can_rename=True, query_mode="待搜索"),
            app.Item(v/"AAA-002.mp4", "AAA-002", [], "已跳过：同名字幕已存在", normalized=v/"AAA-002.mp4", normalize_status="无需修改", query_mode="本地跳过"),
            app.Item(v/"JUR-819-UC（备注）.mp4", "JUR-819", [], "已跳过：视频标记含中文字幕", normalized=v/"JUR-819-UC（备注）.mp4", normalize_status="视频自带中文字幕", query_mode="本地跳过"),
            app.Item(v/"4k688.com@JUR-819-UC（备注）.mp4", "JUR-819", [], "已跳过：视频标记含中文字幕", normalized=v/"JUR-819-UC（备注）.mp4", normalize_status="视频自带中文字幕", can_rename=True, query_mode="本地跳过"),
            app.Item(v/"AAA-003.mp4", "AAA-003", [], "未搜索到中文字幕（缓存，剩余 3 天）", normalized=v/"AAA-003.mp4", normalize_status="无需修改", query_mode="缓存命中"),
            app.Item(v/"AAA-004.mp4", "AAA-004", found, "找到 3 个中文来源字幕", normalized=v/"AAA-004.mp4", normalize_status="无需修改", query_mode="新增番号"),
            app.Item(v/"AAA-005.mp4", "AAA-005", [], "待搜索", normalized=v/"AAA-005-U.mp4", normalize_status="冲突：目标已存在", query_mode="待搜索"),
            app.Item(v/"AAA-006.mp4", "AAA-006", [], "待搜索", normalized=v/"AAA-006.mp4", normalize_status="冲突：规范名称重复", query_mode="待搜索"),
            app.Item(v/"AAA-007.mp4", "AAA-007", [], "查询失败，可重试", error="网络连接被重置", normalized=v/"AAA-007.mp4", normalize_status="无需修改", query_mode="联网查询"),
            app.Item(v/"AAA-008.mp4", "AAA-008", [], "下载失败：下载内容不是有效的 SRT 字幕", normalized=v/"AAA-008.mp4", normalize_status="无需修改", query_mode="缓存命中"),
            app.Item(v/"AAA-009.mp4", "AAA-009", found, "找到 1 个中文来源字幕（2 个候选查询失败，可重试）", normalized=v/"AAA-009.mp4", normalize_status="无需修改", query_mode="强制刷新"),
            app.Item(v/"AAA-010.mp4", "AAA-010", found, "强制刷新失败，沿用缓存：找到 2 个中文来源字幕", normalized=v/"AAA-010.mp4", normalize_status="无需修改", query_mode="强制刷新"),
            app.Item(v/"AAA-011.mp4", "AAA-011", [], "未识别番号，需要手动处理", normalized=None, normalize_status="需要手动处理", query_mode="本地跳过"),
        ]
        self.assertEqual(file_processing_display(rows[0])[:3], ("可重命名", "accent", "pencil"))
        self.assertEqual(query_display(rows[0])[:1], ("—",)); self.assertEqual(subtitle_display(rows[0])[:1], ("等待搜索",))
        self.assertEqual(file_processing_display(rows[1])[0], "无需修改"); self.assertEqual(subtitle_display(rows[1])[0], "已有同名字幕")
        self.assertEqual(query_display(rows[1])[0], "—")
        self.assertEqual(file_processing_display(rows[2])[0], "无需修改"); self.assertEqual(subtitle_display(rows[2])[0], "自带中文字幕")
        self.assertEqual(file_processing_display(rows[3])[0], "可重命名")
        self.assertEqual(file_processing_display(rows[4])[0], "已规范"); self.assertEqual(query_display(rows[4])[0], "缓存命中")
        self.assertEqual(subtitle_display(rows[4])[0], "未找到字幕"); self.assertEqual(subtitle_display(rows[4])[2], "minusCircle")
        self.assertEqual((file_processing_display(rows[5])[0], query_display(rows[5])[0], subtitle_display(rows[5])[0]), ("已规范", "在线查询", "找到 3 个候选"))
        self.assertEqual(subtitle_display(rows[5])[1], "success")
        self.assertEqual(file_processing_display(rows[6])[0], "目标已存在"); self.assertEqual(file_processing_display(rows[6])[1], "warning")
        self.assertEqual(file_processing_display(rows[7])[0], "名称重复")
        self.assertIn("冲突：目标已存在", file_processing_tooltip(rows[6]))
        self.assertEqual((file_processing_display(rows[8])[0], query_display(rows[8])[0], subtitle_display(rows[8])[1]), ("已规范", "在线查询", "error"))
        self.assertEqual(subtitle_display(rows[9])[0], "下载失败，可重试"); self.assertEqual(subtitle_display(rows[9])[1], "error")
        self.assertEqual(subtitle_display(rows[10])[0], "找到 1 个候选"); self.assertEqual(subtitle_display(rows[10])[1], "warning")
        self.assertEqual(subtitle_display(rows[11])[0], "沿用缓存 · 找到 2 个候选"); self.assertEqual(subtitle_display(rows[11])[1], "warning")
        self.assertEqual((file_processing_display(rows[12])[0], subtitle_display(rows[12])[0]), ("需要手动处理", "未识别番号"))
        self.assertIn("原始状态：未搜索到中文字幕（缓存，剩余 3 天）", subtitle_tooltip(rows[4]))
        self.assertIn("到期后下次搜索将重新查询", subtitle_tooltip(rows[4])); self.assertIn("不会在后台定时自动联网", subtitle_tooltip(rows[4]))
        self.assertIn("方式明细：新增番号", query_tooltip(rows[5])); self.assertIn("实际来源：在线查询", query_tooltip(rows[5]))
        self.assertIn("识别到内置中文字幕标记：-UC", file_processing_tooltip(rows[3]))
        self.assertIn("下载内容不是有效的 SRT", subtitle_tooltip(rows[9]))
        self.assertIn("网络连接被重置", subtitle_tooltip(rows[8]))
        # Display wording never mutates the business fields or predicates.
        self.assertEqual(rows[4].status, "未搜索到中文字幕（缓存，剩余 3 天）"); self.assertEqual(rows[4].query_mode, "缓存命中")
        self.assertTrue(matches_filter(rows[3], "renameable")); self.assertTrue(matches_filter(rows[3], "skipped"))
        self.assertTrue(matches_filter(rows[4], "notfound")); self.assertFalse(matches_filter(rows[4], "failed"))
        self.assertTrue(matches_filter(rows[8], "failed")); self.assertTrue(matches_filter(rows[9], "failed"))
        self.assertTrue(matches_filter(rows[6], "conflict")); self.assertTrue(matches_filter(rows[5], "candidates"))
        self.assertTrue(matches_filter(rows[0], "pending")); self.assertTrue(matches_filter(rows[1], "skipped"))
        self.assertTrue(matches_query(rows[5], "在线查询")); self.assertTrue(matches_query(rows[5], "新增番号"))
        self.assertTrue(matches_query(rows[4], "未找到字幕")); self.assertTrue(matches_query(rows[3], "可重命名"))

        w = self.window(); w.model.set_items(rows)
        for row, item in enumerate(rows):
            self.assertEqual(w.model.data(w.model.index(row, COL_RENAME)), file_processing_display(item)[0])
            self.assertEqual(w.model.data(w.model.index(row, COL_MODE)), query_display(item)[0])
            self.assertEqual(w.model.data(w.model.index(row, COL_STATUS)), subtitle_display(item)[0])
            if row == 4:
                self.assertEqual(w.model.data(w.model.index(row, COL_STATUS), ROLE_RAW_STATUS), item.status)
                self.assertIn("剩余 3 天", w.model.data(w.model.index(row, COL_STATUS), Qt.ItemDataRole.ToolTipRole))
        self.assertEqual(w.model.headerData(COL_RENAME, Qt.Orientation.Horizontal), "文件处理")
        self.assertEqual(w.model.sort_value(rows[4], COL_STATUS), "未找到字幕")
        self.assertEqual(w.model.sort_value(rows[5], COL_MODE), "在线查询")

    # ------------------------------------------------------------------ inspector
    def test_candidate_cards_use_only_real_tags_keep_recommendation_and_actual_footer(self):
        src = self.video("AAA-001_restored.mp4")
        c1 = Candidate("AAA-001.zh", "https://www.subtitlecat.com/subs/1/a.html", "https://www.subtitlecat.com/subs/1/a-zh.srt", "https://www.subtitlecat.com/subs/1/a-tw.srt")
        c2 = Candidate("AAA-001.CN", "https://www.subtitlecat.com/subs/2/a.html", "https://www.subtitlecat.com/subs/2/a-zh.srt")
        c3 = Candidate("AAA-001.TW", "https://www.subtitlecat.com/subs/3/a.html", None, "https://www.subtitlecat.com/subs/3/a-tw.srt")
        target = self.folder / "AAA-001-U.mp4"
        item = app.Item(src, "AAA-001", [c1, c2, c3], "找到 3 个中文来源字幕",
                        normalized=target, normalize_status="可重命名", can_rename=True, query_mode="新增番号")
        w = self.window(); w.model.set_items([item]); w._apply_view_mode(force=True); qwait(100)
        select_items(w, [item]); qwait(120)
        def card(i):
            return w.subtitle.candidate_list.itemWidget(w.subtitle.candidate_list.item(i))
        self.assertEqual(w.subtitle.candidate_list.count(), 3)
        header_texts = [l.text() for l in w.subtitle.findChildren(QLabel)]
        self.assertTrue(any("Subtitle Cat" == t for t in header_texts))
        self.assertTrue(any("仅中文来源" == t for t in header_texts))
        self.assertTrue(any("只接受标记为 translated from Chinese 的候选" in t for t in header_texts))
        self.assertEqual([t.text() for t in card(0).tags], ["简体中文", "繁体中文"])
        self.assertEqual([t.text() for t in card(1).tags], ["简体中文"])
        self.assertEqual([t.text() for t in card(2).tags], ["繁体中文"])
        all_card_text = "\n".join(t for i in range(3) for t in self.texts(card(i)).splitlines())
        self.assertNotIn("无简体中文", all_card_text); self.assertNotIn("无繁体中文", all_card_text)
        self.assertNotIn("Subtitle Cat", all_card_text); self.assertNotIn("中文来源", all_card_text)
        self.assertIn("推荐", self.texts(card(0))); self.assertNotIn("推荐", self.texts(card(1)))
        self.assertEqual(str(card(0).property("selected")), "true"); self.assertTrue(card(0).radio.isChecked())
        w._on_candidate_selected(1); qwait(70)
        self.assertEqual(w._chosen_candidates[id(item)], 1)
        self.assertTrue(card(1).radio.isChecked()); self.assertEqual(str(card(1).property("selected")), "true")
        self.assertFalse(card(0).radio.isChecked()); self.assertEqual(str(card(0).property("selected")), "false")
        self.assertIn("推荐", self.texts(card(0)))  # recommendation is distinct from current selection
        footer = self.texts(w.subtitle)
        self.assertIn("AAA-001_restored.srt", footer); self.assertNotIn("AAA-001-U.srt", footer)
        self.assertIn("每个视频仅一份 .srt", footer); self.assertTrue(any("当前文件名尚未规范" in t for t in footer.splitlines()))

        w._on_candidate_selected(0); qwait(60)
        with patch.object(QDesktopServices, "openUrl", return_value=True) as opened:
            QTest.mouseClick(card(1).open_btn, Qt.MouseButton.LeftButton); qwait(70)
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(w._chosen_candidates[id(item)], 0)
        self.assertFalse(card(1).radio.isChecked())
        self.assertEqual(item.status, "找到 3 个中文来源字幕")
        self.assertEqual([p.name for p in self.folder.iterdir()], ["AAA-001_restored.mp4"])

        succeeded, failed = app.rename_videos([item])
        self.assertEqual((succeeded, failed), (1, []))
        self.assertEqual(item.video, target); self.assertFalse(item.can_rename)
        w.model.refresh_item(item); w._refresh_inspector(force=True); qwait(100)
        footer = self.texts(w.subtitle)
        self.assertIn("AAA-001-U.srt", footer); self.assertNotIn("AAA-001_restored.srt", footer)
        self.assertFalse(any("当前文件名尚未规范" in t for t in footer.splitlines()))
        self.assertEqual(w._chosen_candidates[id(item)], 0)

    def _title(self, w):
        lab = w.subtitle.findChild(QLabel, "inspStateTitle")
        return lab.text() if lab is not None else ""

    def test_contextual_empty_selection_and_single_video_states(self):
        w = self.window(); qwait(70)
        self.assertEqual(w.empty_title.text(), "选择文件夹，开始扫描视频")
        self.assertEqual(w.empty_btn.text(), "选择文件夹")
        self.assertEqual(self._title(w), "选择一个视频查看字幕详情")
        self.assertNotIn("查看右侧文件夹范围", self.texts(w.subtitle))

        pending_path = self.folder / "NEW-001.mp4"; pending_path.write_bytes(b"v")
        pending = app.Item(pending_path, "NEW-001", [], "待搜索", normalized=self.folder / "NEW-001-U.mp4",
                           normalize_status="可重命名", can_rename=True, query_mode="待搜索")
        notfound_path = self.folder / "NF-001.mp4"; notfound_path.write_bytes(b"v")
        notfound = app.Item(notfound_path, "NF-001", [], "未搜索到中文字幕（缓存，剩余 3 天）",
                            normalized=notfound_path, normalize_status="无需修改", query_mode="缓存命中")
        uc_path = self.video("4k688.com@JUR-819-UC（备注）.mp4")
        uc = app.Item(uc_path, "JUR-819", [], "已跳过：视频标记含中文字幕",
                      normalized=self.folder / "JUR-819-UC（备注）.mp4", normalize_status="视频自带中文字幕",
                      can_rename=True, query_mode="本地跳过")
        c_path = self.video("JUR-820-C.mp4")
        c_marker = app.Item(c_path, "JUR-820", [], "已跳过：视频标记含中文字幕", normalized=c_path,
                            normalize_status="视频自带中文字幕", query_mode="本地跳过")
        local_path = self.video("LOCAL-001.mp4"); local_srt = local_path.with_suffix(".srt"); local_srt.write_bytes(b"1\n00:00:01,000 --> 00:00:02,000\nok\n")
        local = app.Item(local_path, "LOCAL-001", [], "已跳过：同名字幕已存在", normalized=local_path,
                         normalize_status="无需修改", query_mode="本地跳过")
        fail_path = self.video("ERR-001.mp4")
        fail = app.Item(fail_path, "ERR-001", [], "查询失败，可重试", error="网络连接被重置", normalized=fail_path,
                        normalize_status="无需修改", query_mode="联网查询")
        w.model.set_items([pending, notfound, uc, c_marker, local, fail]); w._apply_view_mode(force=True); qwait(140)

        select_items(w, [pending]); qwait(50)
        self.assertEqual(self._title(w), "尚未搜索该视频的中文字幕")
        self.assertIn("搜索此视频（普通）", [b.text() for b in w.subtitle.findChildren(QPushButton)])
        self.assertNotIn("查看右侧文件夹范围", self.texts(w.subtitle))

        select_items(w, [notfound]); qwait(50)
        self.assertEqual(self._title(w), "暂未找到原生中文字幕")
        body = w.subtitle.findChild(QLabel, "inspStateBody").text()
        self.assertIn("剩余 3 天", body); self.assertIn("到期后下次搜索将重新查询", body)
        self.assertIn("不会在后台自动联网", body)
        self.assertIn("强制重新搜索此视频", [b.text() for b in w.subtitle.findChildren(QPushButton)])

        select_items(w, [uc]); qwait(50)
        self.assertEqual(self._title(w), "视频自带中文字幕"); self.assertIn("-UC 标记", self.texts(w.subtitle))
        self.assertIn("可重命名", [l.text() for l in w.subtitle.findChildren(QLabel)])  # file processing and subtitle are independent
        select_items(w, [c_marker]); qwait(50)
        self.assertEqual(self._title(w), "视频自带中文字幕"); self.assertIn("-C 标记", self.texts(w.subtitle))
        w._on_theme_requested("light"); qwait(120); w._on_theme_requested("dark"); qwait(120)

        select_items(w, [local]); qwait(50)
        self.assertEqual(self._title(w), "已有同名字幕"); self.assertIn("LOCAL-001.srt", self.texts(w.subtitle))
        self.assertIn("打开所在目录", [b.text() for b in w.subtitle.findChildren(QPushButton)])

        select_items(w, [fail]); qwait(50)
        self.assertEqual(self._title(w), "查询失败，可重试")
        fail_text = self.texts(w.subtitle)
        self.assertIn("失败原因：网络连接被重置", fail_text)
        self.assertNotIn("暂未找到原生中文字幕", self._title(w))
        self.assertIn("强制重新搜索此视频", [b.text() for b in w.subtitle.findChildren(QPushButton)])
        self.assertNotIn("查看右侧文件夹范围", self.texts(w.subtitle))

    # ------------------------------------------------------------------ widths/layout
    def _width_items(self):
        rows = []
        for i in range(18):
            p = self.folder / f"JUR-{928 + i}.mp4"
            found = [Candidate("t", "https://www.subtitlecat.com/subs/1/a.html", "https://www.subtitlecat.com/subs/1/a-zh.srt")] if i < 10 else []
            status = "找到 1 个中文来源字幕" if found else ("未搜索到中文字幕（缓存，剩余 8 天）" if i < 14 else "查询失败，可重试")
            rows.append(app.Item(p, f"JUR-{928 + i}", found, status, error=("网站访问受限" if i >= 14 else ""),
                                 normalized=p, normalize_status="无需修改", query_mode="新增番号" if found else "缓存命中"))
        return rows

    def test_proportional_initial_columns_cap_short_fields_and_fill_file_names(self):
        w = self.window(size=(1600, 960)); qwait(100)
        w.model.set_items(self._width_items()); w._apply_view_mode(force=True); qwait(320)
        visible = [COL_CODE, COL_ORIGINAL, COL_RENAME, COL_MODE, COL_STATUS]
        self.assertTrue(w.table.isColumnHidden(COL_SPACER)); self.assertTrue(w.table.isColumnHidden(COL_NORMALIZED))
        vp = w.table.viewport().width(); usable = vp - 1
        widths = {c: w.table.columnWidth(c) for c in visible}
        self.assertFalse(w.table.horizontalScrollBar().isVisible()); self.assertEqual(sum(widths.values()), usable)
        for col, weight in ((COL_CODE, .10), (COL_ORIGINAL, .45), (COL_RENAME, .15), (COL_MODE, .12), (COL_STATUS, .18)):
            self.assertLess(abs(widths[col] / usable - weight), .025, (col, widths[col] / usable, weight))
        w.toolbar.view_buttons["compare"].click(); qwait(300)
        visible = [COL_CODE, COL_ORIGINAL, COL_NORMALIZED, COL_RENAME, COL_MODE, COL_STATUS]
        vp = w.table.viewport().width(); usable = vp - 1
        self.assertFalse(w.table.isColumnHidden(COL_NORMALIZED)); self.assertFalse(w.table.horizontalScrollBar().isVisible())
        widths = {c: w.table.columnWidth(c) for c in visible}
        self.assertEqual(sum(widths.values()), usable)
        weights = {COL_CODE: .10, COL_ORIGINAL: .26, COL_NORMALIZED: .26, COL_RENAME: .13, COL_MODE: .10, COL_STATUS: .17}
        total = sum(weights.values())
        for col, weight in weights.items():
            self.assertLess(abs(widths[col] / usable - weight / total), .02, (col, widths[col] / usable, weight / total))
        # Ultrawide: short fields are content-capped; file-name columns get the space.
        w.resize(3440, 1440); qwait(500)
        self.assertEqual(w._view_mode, "compare")
        vp = w.table.viewport().width(); wide = {c: w.table.columnWidth(c) for c in visible}
        self.assertFalse(w.table.horizontalScrollBar().isVisible())
        self.assertLess(wide[COL_STATUS], vp * .10); self.assertLess(wide[COL_MODE], 120)
        self.assertGreater(wide[COL_ORIGINAL], vp * .30); self.assertGreater(wide[COL_NORMALIZED], vp * .30)
        self.assertLess(abs(wide[COL_ORIGINAL] - wide[COL_NORMALIZED]), 2)
        w.resize(1280, 800); w.toolbar.view_buttons["compact"].click(); qwait(420)
        self.assertGreaterEqual(w.table.columnWidth(COL_CODE), 104)
        self.assertGreaterEqual(w.table.columnWidth(COL_MODE), 104)
        self.assertFalse(w.table.horizontalScrollBar().isVisible())

    def test_column_drag_autofit_reset_and_per_mode_persistence(self):
        w = self.window(size=(1600, 960)); qwait(100)
        w.model.set_items(self._width_items()); w._apply_view_mode(force=True); qwait(320)
        # Emulate the signal emitted by dragging a header boundary; it snapshots
        # this viewport's complete layout independently of compare mode.
        w.table.setColumnWidth(COL_ORIGINAL, 350); qwait(70)
        compact = {c: w.table.columnWidth(c) for c in w._visible_columns()}
        self.assertEqual(compact[COL_ORIGINAL], 350)
        w.toolbar.view_buttons["compare"].click(); qwait(280)
        compare_initial = [w.table.columnWidth(c) for c in w._visible_columns()]
        self.assertNotEqual(compare_initial[1], 350)
        auto_col = COL_STATUS
        expected_auto = w._content_width_for_column(auto_col, w.table.viewport().width() - 1)
        w.table.setColumnWidth(auto_col, 90); qwait(70)
        # This is what QHeaderView emits for a double-click on the boundary.
        w.table.horizontalHeader().sectionHandleDoubleClicked.emit(auto_col); qwait(110)
        after_auto = w.table.columnWidth(auto_col)
        self.assertEqual(after_auto, expected_auto)
        self.assertGreater(after_auto, 90)
        compare = {c: w.table.columnWidth(c) for c in w._visible_columns()}
        w.toolbar.view_buttons["compact"].click(); qwait(280)
        self.assertEqual({c: w.table.columnWidth(c) for c in w._visible_columns()}, compact)
        w.toolbar.view_buttons["compare"].click(); qwait(280)
        self.assertEqual({c: w.table.columnWidth(c) for c in w._visible_columns()}, compare)
        w._save_ui_state()
        saved = w.prefs.column_widths()
        self.assertEqual(set(saved), {"compact", "compare"})
        self.assertEqual(saved["compact"]["viewport"], w._mode_width_viewports["compact"])
        self.assertEqual(saved["compact"]["widths"]["1"], 350)

        # Shrinking reflows stale widths, with the filename columns protected.
        w.resize(1280, 800); qwait(420)
        name_sum = w.table.columnWidth(COL_ORIGINAL) + w.table.columnWidth(COL_NORMALIZED)
        self.assertGreater(name_sum, 0)
        self.assertGreaterEqual(w.table.columnWidth(COL_ORIGINAL), w._column_min_widths()[COL_ORIGINAL])
        self.assertGreaterEqual(w.table.columnWidth(COL_NORMALIZED), w._column_min_widths()[COL_NORMALIZED])
        self.assertLessEqual(w.table.columnWidth(COL_ORIGINAL), compare[COL_ORIGINAL])
        w.resize(1600, 960); qwait(420)
        self.assertEqual({c: w.table.columnWidth(c) for c in w._visible_columns()}, compare)
        close_window(w); self._windows.remove(w)

        # Restart: both per-mode snapshots survive the preference round trip.
        w2 = self.window(size=(1600, 960)); qwait(120)
        w2.model.set_items(self._width_items()); w2._apply_view_mode(force=True); qwait(320)
        self.assertEqual({c: w2.table.columnWidth(c) for c in w2._visible_columns()}, compare)
        w2.toolbar.view_buttons["compact"].click(); qwait(300)
        self.assertEqual({c: w2.table.columnWidth(c) for c in w2._visible_columns()}, compact)
        # Refreshing status/sort must not wipe the chosen widths.
        for item in w2.model.items:
            item.status = "已取消"; w2.model.refresh_item(item)
        qwait(180); w2._refresh_inspector(force=True); w2._on_sort_changed(COL_STATUS, Qt.SortOrder.AscendingOrder); qwait(160)
        self.assertEqual({c: w2.table.columnWidth(c) for c in w2._visible_columns()}, compact)
        w2._reset_column_widths(); qwait(160)
        self.assertEqual(w2._mode_widths["compact"], {})
        self.assertFalse(w2.table.horizontalScrollBar().isVisible())
        self.assertNotEqual(w2.table.columnWidth(COL_ORIGINAL), compact[COL_ORIGINAL])
        # Compare's snapshot remains independent after resetting only compact.
        w2.toolbar.view_buttons["compare"].click(); qwait(300)
        self.assertEqual({c: w2.table.columnWidth(c) for c in w2._visible_columns()}, compare)


if __name__ == "__main__":
    unittest.main()
