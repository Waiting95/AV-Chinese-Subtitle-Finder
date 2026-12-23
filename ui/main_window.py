"""MainWindow for SubtitleFinder v2.1.0 · Studio (PySide6, native widgets)."""

from __future__ import annotations

from pathlib import Path
import threading
import time

from PySide6.QtCore import QEvent, QItemSelectionModel, QPoint, QRect, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QDesktopServices, QFont, QFontMetrics, QGuiApplication, QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QAbstractSpinBox, QApplication, QComboBox, QFileDialog, QFrame, QHBoxLayout,
    QLabel, QLineEdit, QMainWindow, QMessageBox, QPushButton, QSplitter,
    QStackedWidget, QToolButton, QVBoxLayout, QWidget,
)

from search_scheduler import SearchScheduler, SearchStats
from settings import DEFAULT_SETTINGS
from import_sources import (
    SOURCE_DIRECTORY, ImportSource, describe_import_sources, format_import_outcome,
    merge_import_sources, remap_file_sources, summarize_drop_paths,
    update_import_recursive,
)
import subtitle_finder as core
from rename_plan import (
    FrozenRenamePlan, OUTCOME_FAILED_RESTORED, OUTCOME_FAILED_UNCHANGED,
    OUTCOME_MANUAL_REVIEW, OUTCOME_PAUSED, OUTCOME_SUCCESS, RenameExecutionReport,
    freeze_legacy_items, path_key,
)
from subtitle_finder import (
    Item, SearchSession, format_duration, local_skip_decision, subtitle_path,
)

from .dialogs import Command, CommandPalette, ConfirmDialog, RenameDialog, SettingsDialog
from .rename_editor import RenameReportDialog
from . import window_title
from .drag_overlay import DragOverlay
from .icons import icon, pixmap
from .models import (
    COL_CODE, COL_MODE, COL_NORMALIZED, COL_ORIGINAL, COL_RENAME, COL_SPACER, COL_STATUS, COLUMN_COUNT,
    FILTER_DEFS, VideoFilterProxyModel, VideoTableModel, action_counts, all_counts,
    file_processing_display, has_candidates, is_downloaded, is_local_skip, matches_filter, matches_query,
    query_display, subtitle_display,
)
from .preferences import UiPreferences
from .subtitle_panel import SubtitlePanel
from .theme_manager import DENSITIES, THEME_OPTIONS, ThemeManager
from .toolbar import MainToolbar, PathBar, TopHeader
from .video_table import VideoTableView
from .widgets import Sidebar
from .workers import (
    DownloadWorker, ImportWorker, RenameWorker, RevealLocationWorker, ScanWorker, SearchWorker,
)


def _ui_clock(seconds: float | None) -> str:
    if seconds is None:
        return "正在估算"
    value = max(0, int(seconds + 0.999))
    h, rem = divmod(value, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


class Toast(QWidget):
    """Measured, click-through notification over the main table viewport.

    Normal/success/warning messages coalesce (the newest replaces the visible
    one), disappear after about three seconds and never take mouse or keyboard
    focus. Errors stay until the small sibling close button is clicked; any
    message arriving meanwhile is queued and shown after it is dismissed.
    """

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("toast")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        # QWidget subclasses only paint QSS backgrounds with this attribute.
        # Without it the measured notification was just text over the rows.
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._icon = QLabel(); self._icon.setObjectName("toastIcon"); self._icon.setFixedSize(20, 20)
        self._text = QLabel(); self._text.setObjectName("toastText"); self._text.setWordWrap(True)
        self._text.setTextFormat(Qt.TextFormat.PlainText); self._text.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._layout = QHBoxLayout(self); self._layout.setContentsMargins(14, 9, 14, 9); self._layout.setSpacing(8)
        self._layout.addWidget(self._icon); self._layout.addWidget(self._text, 1)
        self._timer = QTimer(self); self._timer.setSingleShot(True); self._timer.setInterval(3200)
        self._timer.timeout.connect(self._on_timeout)
        self._anchor_provider = None
        self._current: tuple[str, str, str, ThemeManager | None, int] | None = None
        self._pending: tuple[str, str, str, ThemeManager | None, int] | None = None
        # A sibling (not child) so the transparent toast body passes every
        # click through while only this 24px error-dismiss button is hit-testable.
        self.close_button = QToolButton(parent)
        self.close_button.setObjectName("toastClose")
        self.close_button.setProperty("role", "iconButton")
        self.close_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_button.setFixedSize(24, 24)
        self.close_button.setToolTip("关闭通知")
        self.close_button.setAccessibleName("关闭错误通知")
        self.close_button.clicked.connect(self._dismiss_error)
        self.close_button.hide()
        self.hide()

    def set_anchor_provider(self, provider) -> None:
        self._anchor_provider = provider

    def _anchor_rect(self):
        if self._anchor_provider is not None:
            rect = self._anchor_provider()
            if rect is not None and not rect.isEmpty():
                return rect
        parent = self.parentWidget()
        from PySide6.QtCore import QRect
        return QRect(0, 0, parent.width() if parent else 800, parent.height() if parent else 600)

    def _close_geometry(self) -> None:
        if not self.isVisible() or self.close_button.isHidden():
            return
        self.close_button.move(self.x() + self.width() - 31, self.y() + max(7, (self.height() - 24) // 2))
        self.close_button.raise_()

    def _measure(self, available_width: int) -> tuple[int, int]:
        self.ensurePolished(); self._text.ensurePolished()
        metrics = self._text.fontMetrics()
        is_error = self._current is not None and self._current[1] == "error"
        left, right = 14, 40 if is_error else 14
        icon_w = self._icon.width(); spacing = self._layout.spacing()
        max_text = max(120, min(720, available_width - left - right - icon_w - spacing - 10))
        natural = metrics.horizontalAdvance(self._text.text())
        if natural <= max_text:
            text_w = min(max_text, natural + 2)
            self._text.setWordWrap(False)
            text_h = max(20, metrics.height())
        else:
            text_w = max_text
            self._text.setWordWrap(True)
            text_h = max(metrics.height(), self._text.heightForWidth(text_w))
        self._text.setFixedSize(text_w, text_h)
        self._layout.setContentsMargins(left, 9, right, 9)
        width = left + icon_w + spacing + text_w + right + 4
        height = max(42, text_h + 18 + 4)
        return width, height

    def show_message(self, text: str, tone: str = "info", icon_name: str = "info",
                     theme: ThemeManager | None = None, timeout: int = 3200):
        record = (text, tone, icon_name or "info", theme, 3200 if timeout is None else int(timeout))
        if self.isVisible() and self._current is not None and self._current[1] == "error":
            self._pending = record
            return
        self._show_record(record)

    def _show_record(self, record) -> None:
        text, tone, icon_name, theme, timeout = record
        self._current = record
        if theme is not None:
            color_key = {"success": "success", "warning": "warning", "error": "error"}.get(tone, "accent_text")
            self._icon.setPixmap(pixmap(icon_name, theme.color(color_key), 18))
        self._text.setText(text)
        self.setProperty("tone", tone)
        self.style().unpolish(self); self.style().polish(self)
        is_error = tone == "error"
        self.close_button.setVisible(is_error)
        if is_error and theme is not None:
            self.close_button.setIcon(icon("x", theme.color("error"), 14))
        self.reposition()
        self.show(); self.raise_()
        self._timer.stop()
        if not is_error and timeout > 0:
            self._timer.start(timeout)
        self._close_geometry()

    def reposition(self):
        parent = self.parentWidget()
        if parent is None:
            return
        anchor = self._anchor_rect()
        width, height = self._measure(max(240, anchor.width() - 48))
        self.setFixedSize(width, height)
        x = anchor.x() + max(0, (anchor.width() - width) // 2)
        y = anchor.y() + anchor.height() - height - 24
        if y < anchor.y() + 8:
            y = anchor.y() + 8
        self.move(x, y)
        self._close_geometry()

    def _on_timeout(self) -> None:
        if self._current is not None and self._current[1] == "error":
            return
        self._hide_current()

    def _hide_current(self) -> None:
        self._timer.stop(); self.hide(); self.close_button.hide(); self._current = None
        if self._pending is not None:
            record = self._pending; self._pending = None
            self._show_record(record)

    def _dismiss_error(self) -> None:
        if self._current is not None and self._current[1] == "error":
            self._hide_current()

    def refresh_theme(self, theme: ThemeManager) -> None:
        if self._current is None:
            return
        text, tone, icon_name, _old_theme, timeout = self._current
        self._current = (text, tone, icon_name, theme, timeout)
        color_key = {"success": "success", "warning": "warning", "error": "error"}.get(tone, "accent_text")
        self._icon.setPixmap(pixmap(icon_name, theme.color(color_key), 18))
        if tone == "error":
            self.close_button.setIcon(icon("x", theme.color("error"), 14))
        self.reposition()

    def clear(self) -> None:
        self._timer.stop(); self._pending = None; self._current = None
        self.close_button.hide(); self.hide()


class MainWindow(QMainWindow):
    def __init__(self, session: SearchSession | None = None, prefs: UiPreferences | None = None,
                 theme: ThemeManager | None = None, parent=None):
        super().__init__(parent)
        self.app = QApplication.instance()
        self.session = session or SearchSession()
        self.prefs = prefs or UiPreferences()
        self.theme = theme or ThemeManager(self.app, self.prefs.theme(), self.prefs.density())
        self.theme.apply()
        self.setWindowTitle(window_title())
        from .paths import resource_path
        from PySide6.QtGui import QIcon
        app_icon = QIcon(str(resource_path("app.ico")))
        self.setWindowIcon(app_icon if not app_icon.isNull() else icon("columns", self.theme.tokens["accent"], 48))
        self.setMinimumSize(1040, 720)
        self.resize(1600, 960)
        self.items: list[Item] = []
        self.current_folder: Path | None = None
        self.filter_key = "all"
        self.query = ""
        self.busy = False
        self.operation = ""
        self._closing = False
        self._session_closed = False
        self._phase = "startup"
        self._search_scheduler: SearchScheduler | None = None
        self._search_worker: SearchWorker | None = None
        self._active_worker = None
        self._active_thread: threading.Thread | None = None
        self._stop_event: threading.Event | None = None
        self._scan_folder: Path | None = None
        self._pending_rename_summary = None
        self._pending_rename_notes: dict[str, str] = {}
        self._rename_watch: list[tuple[Path, Item]] = []
        self._import_sources: list[ImportSource] = []
        self._location_text = ""
        self._scan_context: dict = {}
        self._location_workers: set = set()
        self._drag_active = False
        self._drag_paths: list[str] = []
        self._drag_summary = None
        self._drag_busy_notified = False
        self._idle_status_data: tuple[str, str, list[str]] | None = None
        self._search_planned = False
        self.last_stats = SearchStats()
        self._inspector_sig = None
        self._chosen_candidates: dict[int, int] = {}
        self._view_mode = "compact"
        self._mode_widths: dict[str, dict[int, int]] = {"compact": {}, "compare": {}}
        self._mode_width_viewports: dict[str, int] = {"compact": 0, "compare": 0}
        self._column_guard = False
        self._sort_guard = False
        self._splitter_guard = False
        self._layout_ready = False
        self._last_auto_width = 0
        self._pending_inspector_focus = False
        self._settings_dialog: SettingsDialog | None = None
        self._rename_dialog: RenameDialog | None = None
        self._rename_report_dialog: RenameReportDialog | None = None
        self._palette: CommandPalette | None = None
        self._popup: QWidget | None = None
        self._save_timer = QTimer(self); self._save_timer.setSingleShot(True); self._save_timer.setInterval(250)
        self._save_timer.timeout.connect(self._save_ui_state)
        # persisted UI layout state
        self.nav_user_set = self.prefs.get_bool("layout/nav_user_set", False)
        self.inspector_user_set = self.prefs.get_bool("layout/inspector_user_set", False)
        self.nav_width_expanded = self._clamp_int(self.prefs.get_int("layout/nav_width_expanded", 200), 180, 220, 200)
        self.nav_width_collapsed = self._clamp_int(self.prefs.get_int("layout/nav_width_collapsed", 52), 48, 56, 52)
        self.inspector_width = self._clamp_int(self.prefs.get_int("layout/inspector_width", 360), 300, 480, 360)
        self.nav_collapsed = (self.prefs.nav_collapsed() if self.nav_user_set else (self.width() < 1440))
        self.inspector_collapsed = (self.prefs.inspector_collapsed() if self.inspector_user_set else (self.width() < 1180))
        self._load_column_widths()
        self._build_ui()
        self._wire_events()
        self._setup_shortcuts()
        self._restore_window_safely()
        self._restore_basic_state()
        self._update_busy_controls()
        self._apply_view_mode(force=True)
        self._apply_sidebar_collapse_state()
        self._apply_inspector_visibility()
        self._refresh_cache_summary()
        self._show_idle_task()
        self._show_startup_status()
        self._refresh_derived(force=True)
        QTimer.singleShot(0, self._finish_startup_layout)
        QTimer.singleShot(0, self._announce_cache_warning)
        if self.prefs.get_bool("startup/auto_scan", False):
            folder = self.pathbar.folder_edit.text().strip()
            if folder and Path(folder).is_dir():
                QTimer.singleShot(120, self.scan)

    @staticmethod
    def _clamp_int(value: int, lo: int, hi: int, default: int) -> int:
        try:
            value = int(value)
        except (TypeError, ValueError):
            return default
        return max(lo, min(hi, value))

    def _load_column_widths(self) -> None:
        raw = self.prefs.column_widths()
        if not isinstance(raw, dict):
            return
        # v2.0.0 stored one flat dict. Preserve the user's old choice as the
        # starting width for both modes; v2.0.1 stores independent snapshots.
        nested = any(isinstance(raw.get(mode), dict) for mode in ("compact", "compare"))
        sources: dict[str, object] = ({mode: raw.get(mode, {}) for mode in ("compact", "compare")}
                                      if nested else {"compact": raw, "compare": raw})
        for mode, source in sources.items():
            if not isinstance(source, dict):
                continue
            fields = source
            if isinstance(source.get("widths"), dict):
                fields = source["widths"]
                try:
                    self._mode_width_viewports[mode] = max(0, int(source.get("viewport", 0)))
                except (TypeError, ValueError):
                    self._mode_width_viewports[mode] = 0
            parsed: dict[int, int] = {}
            for key, value in fields.items():
                try:
                    col, width = int(key), int(value)
                except (TypeError, ValueError):
                    continue
                if (0 <= col < COL_SPACER and 50 <= width <= 3000
                        and not (col == COL_NORMALIZED and mode == "compact")):
                    parsed[col] = width
            self._mode_widths[mode] = parsed

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        central = QWidget(); central.setObjectName("appRoot")
        self.setCentralWidget(central)
        self.setAcceptDrops(True)
        root = QVBoxLayout(central); root.setContentsMargins(0, 0, 0, 0); root.setSpacing(0)
        self.header = TopHeader(self.theme)
        self.pathbar = PathBar(self.theme)
        self.toolbar = MainToolbar(self.theme)
        root.addWidget(self.header); root.addWidget(self.pathbar); root.addWidget(self.toolbar)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setObjectName("workspaceSplitter"); self.splitter.setHandleWidth(4)
        self.splitter.setChildrenCollapsible(False)
        self.sidebar = Sidebar(self.theme)
        self.main_area = QWidget(); self.main_area.setObjectName("mainArea")
        main_layout = QVBoxLayout(self.main_area); main_layout.setContentsMargins(14, 10, 14, 8); main_layout.setSpacing(7)
        self.table_card = QFrame(); self.table_card.setObjectName("tableBorder")
        table_layout = QVBoxLayout(self.table_card); table_layout.setContentsMargins(0, 0, 0, 0); table_layout.setSpacing(0)
        self.model = VideoTableModel(self)
        self.proxy = VideoFilterProxyModel(self)
        self.proxy.setSourceModel(self.model)
        self.table = VideoTableView(self.model, self.proxy, self.theme)
        self.table_stack = QStackedWidget()
        self.table_stack.addWidget(self.table)
        self.empty_page = self._build_empty_page()
        self.table_stack.addWidget(self.empty_page)
        table_layout.addWidget(self.table_stack, 1)
        self.table_foot = QWidget(); self.table_foot.setObjectName("tableFoot")
        foot = QHBoxLayout(self.table_foot); foot.setContentsMargins(12, 3, 12, 3); foot.setSpacing(8)
        self.foot_hint = QLabel("")
        self.foot_hint.setObjectName("footerHint")
        self.foot_help = QLabel("右键更多操作 · Ctrl K 命令")
        self.foot_help.setObjectName("footerHint")
        foot.addWidget(self.foot_hint); foot.addStretch(1); foot.addWidget(self.foot_help)
        table_layout.addWidget(self.table_foot)
        main_layout.addWidget(self.table_card, 1)
        self.subtitle = SubtitlePanel(self.theme)
        self.splitter.addWidget(self.sidebar); self.splitter.addWidget(self.main_area); self.splitter.addWidget(self.subtitle)
        self.splitter.setStretchFactor(0, 0); self.splitter.setStretchFactor(1, 1); self.splitter.setStretchFactor(2, 0)
        self.splitter.setCollapsible(0, False); self.splitter.setCollapsible(1, False); self.splitter.setCollapsible(2, False)
        root.addWidget(self.splitter, 1)

        self.status_strip = QWidget(); self.status_strip.setObjectName("statusStrip")
        self.status_strip.setFixedHeight(26 if self.theme.density.key == "compact" else 28)
        sl = QHBoxLayout(self.status_strip); sl.setContentsMargins(14, 0, 14, 0); sl.setSpacing(14)
        self.status_state_label = QLabel("● 就绪"); self.status_state_label.setObjectName("statusState")
        self.status_fact_labels = [QLabel("") for _ in range(4)]
        for lab in self.status_fact_labels: lab.setObjectName("statusFact")
        sl.addWidget(self.status_state_label)
        sl.addStretch(1)
        for lab in self.status_fact_labels: sl.addWidget(lab)
        root.addWidget(self.status_strip)
        self.toast = Toast(self)
        self.toast.set_anchor_provider(self._toast_anchor_rect)
        self.drag_overlay = DragOverlay(central, self.theme)
        self.drag_overlay.setGeometry(central.rect())
        self.app.installEventFilter(self)
        self._table_empty_state()

    def _build_empty_page(self) -> QWidget:
        page = QWidget(); page.setObjectName("emptyHint")
        lay = QVBoxLayout(page); lay.setContentsMargins(28, 24, 28, 24); lay.setSpacing(8)
        lay.addStretch(1)
        self.empty_icon = QLabel(); self.empty_icon.setAlignment(Qt.AlignmentFlag.AlignCenter); lay.addWidget(self.empty_icon)
        self.empty_title = QLabel("添加视频文件"); self.empty_title.setObjectName("emptyTitle"); self.empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_body = QLabel("将视频或文件夹拖到这里\n或点击上方「选择目录」开始扫描"); self.empty_body.setObjectName("emptyBody"); self.empty_body.setAlignment(Qt.AlignmentFlag.AlignCenter); self.empty_body.setWordWrap(True)
        self.empty_btn = QPushButton("选择目录"); self.empty_btn.setProperty("role", "primary"); self.empty_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.empty_btn.clicked.connect(self._empty_primary_action)
        lay.addWidget(self.empty_icon); lay.addWidget(self.empty_title); lay.addWidget(self.empty_body)
        lay.addWidget(self.empty_btn, 0, Qt.AlignmentFlag.AlignHCenter)
        self.empty_hint = QLabel("支持多文件及文件夹导入"); self.empty_hint.setObjectName("emptySupport"); self.empty_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.empty_hint)
        lay.addStretch(2)
        return page

    def _wire_events(self) -> None:
        self.header.themeModeRequested.connect(self._on_theme_requested)
        self.header.settingsRequested.connect(self.open_settings)
        self.pathbar.chooseFolderRequested.connect(self.choose_folder)
        self.pathbar.recursiveChanged.connect(self._on_recursive_changed)
        self.pathbar.scanRequested.connect(self.scan)
        self.toolbar.queryChanged.connect(self._on_query_changed)
        self.toolbar.filterChanged.connect(self._on_toolbar_filter)
        self.toolbar.scanRequested.connect(self.scan)
        self.toolbar.renameRequested.connect(self._on_rename_requested)
        self.toolbar.searchRequested.connect(self._on_search_requested)
        self.toolbar.downloadRequested.connect(self._on_download_requested)
        self.toolbar.cancelRequested.connect(self.cancel_current)
        self.toolbar.inspectorToggleRequested.connect(self.toggle_inspector)
        self.toolbar.viewModeRequested.connect(self._on_view_mode_requested)
        self.sidebar.filterChanged.connect(self._on_sidebar_filter)
        self.sidebar.collapseRequested.connect(self.toggle_sidebar)
        self.sidebar.settingsRequested.connect(self.open_settings)
        self.sidebar.cache.manageRequested.connect(self.open_settings)
        self.subtitle.closeRequested.connect(self.toggle_inspector)
        self.subtitle.candidateSelected.connect(self._on_candidate_selected)
        self.subtitle.candidateOpenRequested.connect(self._open_candidate_url)
        self.subtitle.downloadCurrentRequested.connect(self._download_current)
        self.subtitle.downloadSelectedRequested.connect(lambda: self._on_download_requested("selected"))
        self.subtitle.renameSelectedRequested.connect(lambda: self._on_rename_requested("selected"))
        self.subtitle.forceSearchSingleRequested.connect(self._force_current_single)
        self.subtitle.searchSingleRequested.connect(self._search_current_plain)
        self.subtitle.openLocationRequested.connect(self._open_location_selected)
        self.model.dataChanged.connect(self._on_model_data_changed)
        self.model.modelReset.connect(self._on_model_reset)
        self.proxy.layoutChanged.connect(self._schedule_rows_update)
        self.proxy.rowsInserted.connect(lambda *_: self._schedule_rows_update())
        self.proxy.rowsRemoved.connect(lambda *_: self._schedule_rows_update())
        self.table.selectionModel().selectionChanged.connect(self._on_selection_changed)
        self.table.viewportResized.connect(self._on_table_resized)
        self.table.copyRequested.connect(self._copy_selected_codes)
        self.table.viewRequested.connect(self._view_current)
        self.table.locateRequested.connect(self._open_location_selected)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_context_menu)
        self.table.horizontalHeader().sortIndicatorChanged.connect(self._on_sort_changed)
        self.table.horizontalHeader().sectionResized.connect(self._on_section_resized)
        self.table.horizontalHeader().sectionHandleDoubleClicked.connect(self._on_header_auto_fit)
        self.table.horizontalHeader().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.horizontalHeader().customContextMenuRequested.connect(self._show_header_context_menu)
        self.splitter.splitterMoved.connect(self._on_splitter_moved)
        self._poll_timer = QTimer(self); self._poll_timer.setInterval(100); self._poll_timer.timeout.connect(self._poll_live_stats)
        self._derived_timer = QTimer(self); self._derived_timer.setSingleShot(True); self._derived_timer.setInterval(35)
        self._derived_timer.timeout.connect(lambda: self._refresh_derived(force=False))
        self._rows_timer = QTimer(self); self._rows_timer.setSingleShot(True); self._rows_timer.setInterval(0)
        self._rows_timer.timeout.connect(self._refresh_rows_and_layout)
        self.theme.changed.connect(self._on_theme_changed)

    def _setup_shortcuts(self) -> None:
        def shortcut(seq, handler, guarded=False):
            sc = QShortcut(QKeySequence(seq), self)
            sc.setContext(Qt.ShortcutContext.WindowShortcut)
            sc.activated.connect((lambda: self._guarded(handler)) if guarded else handler)
            return sc
        self._locate_shortcuts = [
            shortcut("Ctrl+Enter", self._open_location_selected),
            shortcut("Ctrl+Return", self._open_location_selected),
        ]
        for sc in self._locate_shortcuts:
            sc.setEnabled(False)
        self._shortcuts = [
            shortcut("Ctrl+K", self.open_command_palette),
            shortcut("Ctrl+F", self.focus_search),
            shortcut("Ctrl+O", self.choose_folder, guarded=True),
            shortcut("Ctrl+,", self.open_settings, guarded=True),
            shortcut("F5", self.scan, guarded=True),
            shortcut("F2", self._rename_default, guarded=True),
            *self._locate_shortcuts,
        ]

    def _is_text_focus(self) -> bool:
        w = QApplication.focusWidget()
        return isinstance(w, (QLineEdit, QAbstractSpinBox)) or (w is not None and w.inherits("QComboBox"))

    def _guarded(self, handler):
        if self._is_text_focus():
            return
        handler()

    # ---------------------------------------------------------- persistence
    def _restore_window_safely(self) -> None:
        geo = self.prefs.window_geometry()
        restored = False
        if geo is not None and not geo.isEmpty():
            from PySide6.QtCore import QRect
            if isinstance(geo, QRect) and not geo.isNull():
                for screen in QGuiApplication.screens():
                    inter = screen.availableGeometry().intersected(geo)
                    if inter.width() >= 160 and inter.height() >= 100:
                        restored = bool(self.restoreGeometry(geo)); break
        if not restored:
            self.resize(1600, 960)
            screen = QGuiApplication.primaryScreen()
            if screen is not None:
                avail = screen.availableGeometry()
                self.move(max(avail.left(), avail.center().x() - 800), max(avail.top(), avail.center().y() - 480))

    def _restore_basic_state(self) -> None:
        folder = self.prefs.last_folder()
        self.pathbar.recursive_check.blockSignals(True)
        self.pathbar.recursive_check.setChecked(self.prefs.recursive())
        self.pathbar.recursive_check.blockSignals(False)
        self.pathbar.folder_edit.setText(folder)
        if folder:
            p = Path(folder)
            if p.is_dir():
                self._scan_folder = p
        self.toolbar.set_query_text("")
        self.query = ""
        self.filter_key = "all"
        self.sidebar.set_current_filter("all"); self.toolbar.set_current_filter("all")
        self.proxy.set_criteria("all", "")
        saved_sort = self.prefs.sort_state()
        self.table.setSortingEnabled(False)
        if saved_sort:
            try:
                column, order = int(saved_sort[0]), int(saved_sort[1])
                if 0 <= column < COL_SPACER:
                    self._sort_guard = True
                    self.table.sortByColumn(column, Qt.SortOrder.AscendingOrder if order == 0 else Qt.SortOrder.DescendingOrder)
                    self.table.horizontalHeader().setSortIndicator(column, Qt.SortOrder.AscendingOrder if order == 0 else Qt.SortOrder.DescendingOrder)
                    self._sort_guard = False
            except (TypeError, ValueError):
                pass
        else:
            self.table.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        self.table.setSortingEnabled(True)
        if not saved_sort:
            self.proxy.sort(-1)
        self._sort_guard = True
        self.table.horizontalHeader().setSortIndicatorShown(True)
        self._sort_guard = False

    def _save_ui_state(self) -> None:
        if not hasattr(self, "splitter"):
            return
        self.prefs.set("window/geometry", self.saveGeometry())
        self.prefs.set("layout/nav_collapsed", bool(self.nav_collapsed))
        self.prefs.set("layout/inspector_collapsed", bool(self.inspector_collapsed))
        self.prefs.set("layout/nav_user_set", bool(self.nav_user_set))
        self.prefs.set("layout/inspector_user_set", bool(self.inspector_user_set))
        self.prefs.set("layout/nav_width_expanded", int(self.nav_width_expanded))
        self.prefs.set("layout/nav_width_collapsed", int(self.nav_width_collapsed))
        self.prefs.set("layout/inspector_width", int(self.inspector_width))
        self.prefs.set("folder/last", self._persisted_folder_value())
        self.prefs.set("folder/recursive", bool(self.pathbar.recursive_check.isChecked()))
        self.prefs.set("table/column_widths", {
            mode: {"viewport": int(self._mode_width_viewports.get(mode, 0)),
                   "widths": {str(col): int(width) for col, width in sorted(widths.items())}}
            for mode, widths in self._mode_widths.items()
        })
        header = self.table.horizontalHeader()
        if header.sortIndicatorSection() >= 0:
            self.prefs.set("table/sort", [int(header.sortIndicatorSection()), 0 if header.sortIndicatorOrder() == Qt.SortOrder.AscendingOrder else 1])
        else:
            self.prefs.set("table/sort", [])
        self.prefs.sync()

    # --------------------------------------------------------------- theme
    def _on_theme_requested(self, mode: str) -> None:
        if mode not in ("dark", "light", "system"):
            return
        self.prefs.set("appearance/theme", mode)
        self.theme.set_mode(mode)
        label = dict(THEME_OPTIONS).get(mode, mode)
        self.show_toast(f"主题已切换为：{label}（已自动记住）", "info", "sun" if self.theme.resolved == "light" else "moon")
        self._save_timer.start()

    def _on_theme_changed(self) -> None:
        if not hasattr(self, "table"):
            return
        self.table.viewport().update()
        self._table_empty_state()
        self.status_strip.setFixedHeight(26 if self.theme.density.key == "compact" else 28)
        self._schedule_rows_update()
        self._schedule_derived()
        self._refresh_toolbar_icons()
        self.toast.refresh_theme(self.theme)
        if self.toast.isVisible():
            self.toast.reposition()
        self.drag_overlay.refresh_theme()

    def _refresh_toolbar_icons(self) -> None:
        # Action icons are recoloured through the shared actions' menus.
        pass

    # ----------------------------------------------------------- status/toast
    def show_toast(self, text: str, tone: str = "info", icon_name: str = "info") -> None:
        self.toast.show_message(text, tone, icon_name, self.theme)

    def _reposition_toast(self) -> None:
        if self.toast.isVisible():
            self.toast.reposition()

    def _toast_anchor_rect(self) -> QRect:
        # Effective table content: viewport excludes header and scrollbars.  If
        # the empty page is current, use the same table area below its header.
        if self.table.isVisible():
            top_left = self.table.viewport().mapTo(self, QPoint(0, 0))
            return QRect(top_left, self.table.viewport().size())
        top_left = self.table_stack.mapTo(self, QPoint(0, 0))
        return QRect(top_left, self.table_stack.size())

    def _set_status(self, state_text: str, tone: str = "idle", facts: list[str] | None = None) -> None:
        self.status_state_label.setText(state_text)
        self.status_state_label.setProperty("tone", tone)
        self.status_state_label.style().unpolish(self.status_state_label); self.status_state_label.style().polish(self.status_state_label)
        facts = list(facts or [])
        for i, lab in enumerate(self.status_fact_labels):
            lab.setText(facts[i] if i < len(facts) else "")
        self._update_status_visibility()

    def _update_status_visibility(self) -> None:
        w = self.width()
        for i, lab in enumerate(self.status_fact_labels):
            if i == 3 and w < 1240:
                lab.hide()
            elif i == 2 and w < 1030:
                lab.hide()
            else:
                lab.show()

    def _show_startup_status(self) -> None:
        self._set_status("● 就绪", "idle", ["拖入视频或选择目录开始扫描", "", "", ""])

    # ----------------------------------------------------- import source state
    def _display_import_sources(self) -> None:
        display = describe_import_sources(self._import_sources)
        self.pathbar.set_location(
            display.text, display.tooltip, editable=display.editable, caption=display.caption
        )
        self._location_text = display.text

    def _active_import_sources(self) -> list[ImportSource] | None:
        """Only the explicit source list is authoritative, never a summary label."""

        if not self._import_sources or self.pathbar.folder_edit.text() != self._location_text:
            return None
        return update_import_recursive(self._import_sources, self.pathbar.recursive_check.isChecked())

    def _persisted_folder_value(self) -> str:
        """Persist a genuine single folder, never a multi-source summary."""

        if self._import_sources and self.pathbar.folder_edit.text() == self._location_text:
            if len(self._import_sources) == 1 and self._import_sources[0].is_directory:
                return str(self._import_sources[0].path)
            return ""
        text = self.pathbar.folder_edit.text().strip()
        return text if Path(text).is_dir() else ""

    # ------------------------------------------------------- empty/table foot
    def _table_empty_state(self) -> None:
        has_items = bool(self.model.items)
        filtered = self.proxy.rowCount()
        is_empty = filtered == 0
        self.table_stack.setCurrentWidget(self.empty_page if is_empty else self.table)
        if not is_empty:
            return
        if not has_items:
            self.empty_title.setText("添加视频文件")
            self.empty_body.setText("将视频或文件夹拖到这里\n或点击上方「选择目录」开始扫描")
            self.empty_btn.setText("选择目录"); self.empty_btn.setProperty("role", "primary")
            self.empty_icon.setPixmap(pixmap("folderOpen", self.theme.tokens["accent"], 48))
            self.empty_hint.setVisible(True)
        else:
            self.empty_title.setText("没有匹配的视频")
            self.empty_body.setText("调整筛选分类或搜索关键词；不会对当前未显示的项目执行操作。")
            self.empty_btn.setText("清除筛选与搜索"); self.empty_btn.setProperty("role", "secondary")
            self.empty_icon.setPixmap(pixmap("fileVideo", self.theme.tokens["text3"], 36))
            self.empty_hint.setVisible(False)
        self.empty_btn.style().unpolish(self.empty_btn); self.empty_btn.style().polish(self.empty_btn)

    def _empty_primary_action(self) -> None:
        if not self.model.items:
            self.choose_folder()
        else:
            self.clear_filters_and_query()

    # --------------------------------------------------------- selected model
    def _selected_items(self) -> list[Item]:
        sm = self.table.selectionModel()
        if sm is None:
            return []
        rows = sorted(index.row() for index in sm.selectedRows(0))
        out = []
        for row in rows:
            mapped = self.proxy.mapToSource(self.proxy.index(row, 0))
            if mapped.isValid() and 0 <= mapped.row() < len(self.model.items):
                out.append(self.model.items[mapped.row()])
        return out

    def _restore_selection(self, wanted: list[Item]) -> None:
        sm = self.table.selectionModel()
        if sm is None: return
        self._selection_guard = True
        sm.clearSelection()
        first = None
        for item in wanted:
            row = self.model.row_for_item(item)
            if row < 0: continue
            idx = self.proxy.index(0, 0)  # placeholder; replaced below
            proxy_idx = self.proxy.mapFromSource(self.model.index(row, 0))
            if proxy_idx.isValid():
                sm.select(proxy_idx, QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows)
                if first is None: first = proxy_idx
        if first is not None:
            sm.setCurrentIndex(first, QItemSelectionModel.SelectionFlag.NoUpdate)
        self._selection_guard = False

    def _select_only(self, item: Item) -> None:
        self._restore_selection([item])
        self._on_selection_changed()

    def _visible_item_count(self) -> int:
        return self.proxy.rowCount()

    def _selected_signature(self) -> tuple:
        selected = self._selected_items()
        parts = []
        for item in selected:
            titles = tuple(c.title for c in item.candidates[:4])
            parts.append((id(item), item.status, item.query_mode, item.normalize_status, bool(item.can_rename),
                          item.video.name, item.normalized.name if item.normalized else "", len(item.candidates), titles, item.error))
        return tuple(parts), self.busy, self.operation

    def _refresh_inspector(self, force: bool = False) -> None:
        selected = self._selected_items()
        sig = self._selected_signature()
        if not force and sig == self._inspector_sig:
            return
        self._inspector_sig = sig
        if len(selected) == 1:
            item = selected[0]
            if item.candidates:
                self._chosen_candidates[id(item)] = min(max(0, self._chosen_candidates.get(id(item), 0)), len(item.candidates) - 1)
            chosen = self._chosen_candidates.get(id(item), 0)
        else:
            chosen = 0
        self.subtitle.set_context(self.model.items, selected, chosen, self.busy, self.operation)

    def _on_selection_changed(self, *_args) -> None:
        if getattr(self, "_selection_guard", False):
            return
        self._update_location_shortcuts()
        self._schedule_derived()

    def _on_candidate_selected(self, index: int) -> None:
        selected = self._selected_items()
        if len(selected) != 1: return
        item = selected[0]
        if 0 <= index < len(item.candidates):
            self._chosen_candidates[id(item)] = index
            self._refresh_inspector(force=True)
            self._schedule_derived()

    def _can_download_current(self) -> bool:
        selected = self._selected_items()
        if len(selected) != 1 or self.busy or self._closing: return False
        item = selected[0]
        return bool(item.candidates) and not is_downloaded(item) and not is_local_skip(item) and not subtitle_path(item.video).is_file()

    # ----------------------------------------------------------- derived UI
    def _schedule_derived(self) -> None:
        if hasattr(self, "_derived_timer") and not self._derived_timer.isActive():
            self._derived_timer.start()

    def _on_model_data_changed(self, *_args) -> None:
        self._schedule_derived()

    def _on_model_reset(self, *_args) -> None:
        self._schedule_rows_update(); self._schedule_derived()

    def _schedule_rows_update(self, *_args) -> None:
        if hasattr(self, "_rows_timer") and not self._rows_timer.isActive():
            self._rows_timer.start()

    def _refresh_rows_and_layout(self) -> None:
        self.table.refresh_row_heights()
        self._apply_column_layout()
        self._table_empty_state()

    def _refresh_derived(self, force: bool = False) -> None:
        if not hasattr(self, "model"):
            return
        counts = all_counts(self.model.items)
        self.sidebar.set_counts(counts)
        self.toolbar.set_filter_counts(counts)
        selected = self._selected_items()
        visible = self.proxy.visible_items()
        ac = action_counts(self.model.items, selected, visible)
        self._current_action_counts = ac
        self._refresh_action_states(ac)
        self._table_empty_state()
        self._refresh_inspector(force=force)
        if self.filter_key != "all" or self.query.strip():
            self.foot_hint.setText(f"筛选内 {len(visible)} 个视频 · 已选 {len(selected)} 个 · 批量菜单已显示范围")
        else:
            self.foot_hint.setText(f"共 {len(self.model.items)} 个视频 · 已选 {len(selected)} 个 · 右键更多操作")
        if self._phase in ("idle", "startup") and not self.busy:
            if self._idle_status_data is not None:
                text, tone, facts = self._idle_status_data
                self._set_status(text, tone, facts)
            elif self.model.items:
                self._set_status("● 就绪", "idle", [f"{len(self.model.items)} 个视频", f"可重命名 {counts.get('renameable', 0)}", f"有字幕候选 {counts.get('candidates', 0)}", f"已选 {len(selected)} 项"])
            else:
                self._show_startup_status()
        self._update_status_visibility()
        if self.toast.isVisible(): self.toast.reposition()

    def _refresh_action_states(self, ac=None) -> None:
        if ac is None:
            ac = getattr(self, "_current_action_counts", None)
        if ac is None:
            ac = action_counts(self.model.items, self._selected_items(), self.proxy.visible_items())
        self._update_location_shortcuts()
        filter_active = self.filter_key != "all" or bool(self.query.strip())
        self.toolbar.update_actions(ac, busy=self.busy, operation=self.operation, can_download_current=self._can_download_current())
        self.toolbar.set_filter_active(filter_active)
        self.sidebar.settings_btn.setEnabled(not self.busy)
        self.sidebar.cache.manage_btn.setEnabled(not self.busy)
        self.header.settings_btn.setEnabled(not self.busy)
        self.header.theme_btn.setEnabled(True)
        self.pathbar.set_editing_enabled(not self.busy)

    def _update_busy_controls(self) -> None:
        self._refresh_action_states()
        if self.busy:
            self.table.setEditTriggers(self.table.EditTrigger.NoEditTriggers)
        self._update_status_visibility()

    # --------------------------------------------------------- view/layout
    def _clamp(self, v, lo, hi):
        return max(lo, min(hi, v))

    def _effective_view_mode(self) -> str:
        pref = self.prefs.view_mode_preference()
        if pref: return pref
        return "compare" if self.width() >= 2200 else "compact"

    def _apply_view_mode(self, force: bool = False) -> None:
        mode = self._effective_view_mode()
        changed = mode != self._view_mode or force
        previous_guard = self._column_guard
        self._column_guard = True
        try:
            self._view_mode = mode
            self.model.set_display_mode(mode)
            self.table.setColumnHidden(COL_NORMALIZED, mode != "compare")
            self.toolbar.set_view_mode(mode)
            self._apply_column_layout()
        finally:
            self._column_guard = previous_guard
        if changed:
            if hasattr(self, "_chosen_candidates"):
                pass
            self._schedule_rows_update()
            self._schedule_derived()

    def _on_view_mode_requested(self, mode: str) -> None:
        if mode not in ("compact", "compare"): return
        self.prefs.set("layout/view_mode", mode)
        self.prefs.sync()
        self._apply_view_mode(force=True)

    def _column_scale(self) -> float:
        return {"compact": 0.90, "standard": 1.0, "comfortable": 1.07}.get(self.theme.density_key, 1.0)

    def _column_weights(self, mode: str | None = None) -> dict[int, float]:
        if (mode or self._view_mode) == "compare":
            return {COL_CODE: 0.10, COL_ORIGINAL: 0.26, COL_NORMALIZED: 0.26,
                    COL_RENAME: 0.13, COL_MODE: 0.10, COL_STATUS: 0.17}
        return {COL_CODE: 0.10, COL_ORIGINAL: 0.45, COL_RENAME: 0.15,
                COL_MODE: 0.12, COL_STATUS: 0.18}

    def _visible_columns(self) -> list[int]:
        mode = self._view_mode
        return [c for c in self._column_weights(mode) if not (c == COL_NORMALIZED and mode != "compare")]

    def _column_min_widths(self) -> dict[int, int]:
        s = self._column_scale()
        return {COL_CODE: round(104 * s), COL_ORIGINAL: round(140 * s), COL_NORMALIZED: round(140 * s),
                COL_RENAME: round(112 * s), COL_MODE: round(104 * s), COL_STATUS: round(150 * s)}

    def _column_caps(self) -> dict[int, int]:
        """Short semantic columns stop growing; remaining width goes to filenames."""
        s = self._column_scale(); d = self.theme.density
        small = QFont(self.theme.app.font()); small.setPixelSize(d.small_px)
        main = QFont(self.theme.app.font()); main.setPixelSize(max(d.small_px, d.font_px - 1))
        mono = QFont("Cascadia Mono"); mono.setPixelSize(d.font_px)
        fms, fmm, fmn = QFontMetrics(small), QFontMetrics(main), QFontMetrics(mono)
        measured_code = fmn.horizontalAdvance("SAMPLE-000") + 36
        return {
            COL_CODE: max(round(104 * s), min(measured_code, round(132 * s))),
            COL_RENAME: max(round(172 * s), fms.horizontalAdvance("冲突：目标已存在") + 46,
                            fms.horizontalAdvance("需要手动处理") + 46),
            COL_MODE: max(round(112 * s), fms.horizontalAdvance("在线查询") + 46),
            COL_STATUS: max(round(244 * s), fmm.horizontalAdvance("找到 99 个候选") + 46,
                            fmm.horizontalAdvance("未找到字幕") + 46),
        }

    def _default_column_widths(self, viewport: int, mode: str | None = None) -> dict[int, int]:
        mode = mode or self._view_mode
        weights = self._column_weights(mode)
        total_weight = sum(weights.values()) or 1.0
        widths = {col: max(1, int(viewport * weight / total_weight)) for col, weight in weights.items()}
        mins = self._column_min_widths(); caps = self._column_caps()
        names = [c for c in widths if c in (COL_ORIGINAL, COL_NORMALIZED)]
        for col in widths:
            if col in names:
                widths[col] = max(widths[col], mins[col])
            else:
                widths[col] = max(mins[col], min(widths[col], caps[col]))
        # Caps and integer flooring leave slack: file-name columns get it first.
        self._constrain_column_widths(widths, viewport)
        return widths

    def _constrain_column_widths(self, widths: dict[int, int], viewport: int) -> None:
        visible = list(widths)
        names = [c for c in visible if c in (COL_ORIGINAL, COL_NORMALIZED)]
        mins = self._column_min_widths()
        total = sum(widths[c] for c in visible)
        if total > viewport:
            excess = total - viewport
            # Shrink the flexible file-name columns first, then obsolete short
            # custom widths; never let a stale ultrawide value hide other cols.
            for group in (names, [c for c in visible if c not in names]):
                for col in group:
                    if excess <= 0: break
                    room = max(0, widths[col] - mins.get(col, 50))
                    take = min(room, excess); widths[col] -= take; excess -= take
        elif total < viewport:
            slack = viewport - total
            if names:
                each, rem = divmod(slack, len(names))
                for i, col in enumerate(names):
                    widths[col] += each + (1 if i < rem else 0)

    def _remember_column_widths(self) -> None:
        visible = self._visible_columns()
        self._mode_widths[self._view_mode] = {c: int(self.table.columnWidth(c)) for c in visible if self.table.columnWidth(c) > 0}
        self._mode_width_viewports[self._view_mode] = max(160, self.table.viewport().width() - 1)
        self._save_timer.start()

    def _apply_column_layout(self) -> None:
        if not hasattr(self, "table") or self.table.viewport().width() < 60:
            return
        previous_guard = self._column_guard
        self._column_guard = True
        try:
            visible = self._visible_columns()
            viewport = max(160, self.table.viewport().width() - 1)
            widths = self._default_column_widths(viewport)
            saved = self._mode_widths.get(self._view_mode, {})
            for col in visible:
                if col in saved and int(saved[col]) >= 50:
                    widths[col] = int(saved[col])
            # A complete snapshot taken in this very viewport is the user's
            # explicit drag/auto-fit result: restore it exactly (including a
            # deliberate gap or horizontal scroll). Only reflow after a window
            # or panel geometry change, so stale ultrawide widths cannot hide
            # other columns.
            exact_snapshot = (len([c for c in visible if c in saved]) == len(visible)
                              and self._mode_width_viewports.get(self._view_mode, 0) == viewport)
            if not exact_snapshot:
                self._constrain_column_widths(widths, viewport)
            header = self.table.horizontalHeader()
            for col in range(COLUMN_COUNT):
                header.setSectionResizeMode(col, header.ResizeMode.Interactive)
            self.table.setColumnHidden(COL_SPACER, True)
            self.table.setColumnHidden(COL_NORMALIZED, self._view_mode != "compare")
            for col in visible:
                self.table.setColumnWidth(col, int(widths[col]))
        finally:
            self._column_guard = previous_guard

    def _on_table_resized(self) -> None:
        self._apply_column_layout()
        self._reposition_toast()

    def _on_section_resized(self, logical: int, old: int, new: int) -> None:
        if self._column_guard or logical >= COL_SPACER or new <= 0: return
        self._remember_column_widths()

    def _on_header_auto_fit(self, logical: int) -> None:
        if logical < 0 or logical >= COL_SPACER or logical not in self._visible_columns():
            return
        widths = {c: self.table.columnWidth(c) for c in self._visible_columns()}
        widths[logical] = self._content_width_for_column(logical, self.table.viewport().width() - 1)
        self._column_guard = True
        try:
            for col, width in widths.items():
                self.table.setColumnWidth(col, int(width))
        finally:
            self._column_guard = False
        self._remember_column_widths()

    def _content_width_for_column(self, col: int, viewport: int) -> int:
        """Measure on-demand for a header-boundary double-click; never per-frame."""
        d = self.theme.density; scale = self._column_scale()
        base = self.theme.app.font()
        fm_main = QFontMetrics(QFont(base)); fm_main_font = QFont(base); fm_main_font.setPixelSize(d.font_px)
        fm_main = QFontMetrics(fm_main_font)
        small = QFont(base); small.setPixelSize(d.small_px); fm_small = QFontMetrics(small)
        compare_original = QFont(base); compare_original.setPixelSize(max(d.small_px, d.font_px - 1))
        fm_compare_original = QFontMetrics(compare_original)
        bold = QFont(base); bold.setPixelSize(d.font_px); bold.setWeight(QFont.Weight(500)); fm_bold = QFontMetrics(bold)
        mono = QFont("Cascadia Mono"); mono.setPixelSize(d.font_px); fm_mono = QFontMetrics(mono)
        header_font = self.theme.app.font(); fm_header = QFontMetrics(header_font)
        best = fm_header.horizontalAdvance(str(self.model.headerData(col, Qt.Orientation.Horizontal, Qt.ItemDataRole.DisplayRole) or "")) + 26
        for item in self.proxy.visible_items():
            name = item.code or "未识别"; norm = item.normalized.name if item.normalized is not None else None
            if col == COL_CODE:
                need = fm_mono.horizontalAdvance(name) + 28
            elif col in (COL_ORIGINAL, COL_NORMALIZED):
                if self._view_mode == "compare":
                    text = item.video.name if col == COL_ORIGINAL else (norm or "未识别")
                    fm = fm_compare_original if col == COL_ORIGINAL else (fm_bold if norm != item.video.name else fm_main)
                    need = fm.horizontalAdvance(text) + 28
                elif col == COL_ORIGINAL:
                    if norm is not None and norm != item.video.name:
                        need = max(fm_small.horizontalAdvance(item.video.name), 17 + fm_bold.horizontalAdvance(norm)) + 28
                    else:
                        need = fm_main.horizontalAdvance(item.video.name) + 28
                else:
                    need = fm_bold.horizontalAdvance(norm or "未识别") + 28
            elif col == COL_RENAME:
                need = fm_small.horizontalAdvance(file_processing_display(item)[0]) + 58
            elif col == COL_MODE:
                text = query_display(item)[0]
                need = fm_small.horizontalAdvance(text) + (36 if text != "—" else 18)
            else:
                need = fm_main.horizontalAdvance(subtitle_display(item)[0]) + 48
            best = max(best, need)
        return max(60, min(int(best) + 4, max(120, viewport - 200)))

    def _reset_column_widths(self) -> None:
        self._mode_widths[self._view_mode] = {}
        self._mode_width_viewports[self._view_mode] = 0
        self._apply_column_layout()
        self._save_timer.start()
        self.show_toast(f"已恢复{'对比' if self._view_mode == 'compare' else '紧凑'}模式默认列宽", "info", "columns")

    def _show_header_context_menu(self, point) -> None:
        from PySide6.QtWidgets import QMenu
        header = self.table.horizontalHeader()
        logical = header.logicalIndexAt(point)
        menu = QMenu(self)
        if logical in self._visible_columns():
            text = self.model.headerData(logical, Qt.Orientation.Horizontal, Qt.ItemDataRole.DisplayRole) or "列"
            act = QAction(icon("columns", self.theme.tokens["text2"], 15), f"“{text}”列适应内容", menu)
            act.triggered.connect(lambda _checked=False, col=logical: self._on_header_auto_fit(col))
            menu.addAction(act)
        act = QAction(icon("refresh", self.theme.tokens["text2"], 15), "恢复当前显示模式的默认列宽", menu)
        act.triggered.connect(self._reset_column_widths)
        menu.addAction(act)
        menu.popup(header.viewport().mapToGlobal(point))

    def _on_sort_changed(self, column: int, order: Qt.SortOrder) -> None:
        if self._sort_guard: return
        if column < 0: return
        self.prefs.set("table/sort", [int(column), 0 if order == Qt.SortOrder.AscendingOrder else 1])
        self._schedule_rows_update()
        # Preserve the approximate reading position across the sort.
        value = self.table.verticalScrollBar().value()
        QTimer.singleShot(0, lambda v=value: self.table.verticalScrollBar().setValue(min(v, self.table.verticalScrollBar().maximum())))
        self._save_timer.start()

    def _finish_startup_layout(self) -> None:
        self._layout_ready = True
        # Re-evaluate automatic compact/compare once the final logical width
        # is known; transient native resize events during show must not leave
        # an ultrawide compare choice in a 1280/1536 logical window.
        self._apply_view_mode()
        self._apply_sidebar_collapse_state()
        self._apply_inspector_visibility()
        self._apply_column_layout()
        self._refresh_rows_and_layout()
        self._sync_toolbar_compact()

    def _sync_toolbar_compact(self) -> None:
        self.toolbar.set_compact(self.main_area.width() < 880 or self.width() < 1260)

    def _sidebar_limits(self) -> tuple[int, int]:
        return (48, 56) if self.nav_collapsed else (180, 220)

    def _apply_sidebar_collapse_state(self) -> None:
        self.sidebar.set_collapsed(self.nav_collapsed)
        lo, hi = self._sidebar_limits()
        self.sidebar.setMinimumWidth(lo); self.sidebar.setMaximumWidth(hi)
        if self.nav_collapsed:
            self.nav_width_collapsed = self._clamp(self.nav_width_collapsed, 48, 56)
        else:
            self.nav_width_expanded = self._clamp(self.nav_width_expanded, 180, 220)
        self._layout_splitter()
        self._schedule_derived()

    def _apply_inspector_visibility(self) -> None:
        visible = not self.inspector_collapsed
        self.subtitle.setVisible(visible)
        self.toolbar.set_inspector_visible(visible)
        self._layout_splitter()
        self._refresh_inspector(force=True)

    def _layout_splitter(self) -> None:
        if not self._layout_ready or not hasattr(self, "splitter"):
            return
        total = self.splitter.width()
        if total < 200: return
        self._splitter_guard = True
        try:
            nav = self.nav_width_collapsed if self.nav_collapsed else self.nav_width_expanded
            insp_visible = not self.inspector_collapsed
            insp = self._clamp(self.inspector_width, 300, 480) if insp_visible else 0
            handles = 4 * (2 if insp_visible else 1)
            main = max(260, total - nav - insp - handles)
            self.splitter.setSizes([nav, main, insp])
        finally:
            self._splitter_guard = False
        QTimer.singleShot(0, self._sync_toolbar_compact)
        QTimer.singleShot(0, self._reposition_toast)

    def _on_splitter_moved(self, pos: int, index: int) -> None:
        if self._splitter_guard or not self._layout_ready: return
        sizes = self.splitter.sizes()
        if len(sizes) < 3: return
        if sizes[0] >= 40:
            if self.nav_collapsed:
                self.nav_width_collapsed = self._clamp(sizes[0], 48, 56)
            else:
                self.nav_width_expanded = self._clamp(sizes[0], 180, 220)
        if not self.inspector_collapsed and sizes[2] >= 200:
            self.inspector_width = self._clamp(sizes[2], 300, 480)
        self._reposition_toast()
        self._save_timer.start()

    def toggle_sidebar(self) -> None:
        if self._layout_ready:
            sizes = self.splitter.sizes()
            if len(sizes) == 3:
                if not self.nav_collapsed:
                    self.nav_width_expanded = self._clamp(sizes[0], 180, 220)
                elif sizes[0] > 0:
                    self.nav_width_collapsed = self._clamp(sizes[0], 48, 56)
        self.nav_collapsed = not self.nav_collapsed
        self.nav_user_set = True
        self.prefs.set("layout/nav_collapsed", bool(self.nav_collapsed)); self.prefs.set("layout/nav_user_set", True)
        self._apply_sidebar_collapse_state()
        self._save_timer.start()

    def toggle_inspector(self) -> None:
        if self._layout_ready and not self.inspector_collapsed:
            sizes = self.splitter.sizes()
            if len(sizes) == 3 and sizes[2] > 0:
                self.inspector_width = self._clamp(sizes[2], 300, 480)
        self.inspector_collapsed = not self.inspector_collapsed
        self.inspector_user_set = True
        self.prefs.set("layout/inspector_collapsed", bool(self.inspector_collapsed)); self.prefs.set("layout/inspector_user_set", True)
        self._apply_inspector_visibility()
        self._save_timer.start()

    def _auto_collapse_for_size(self) -> None:
        w = self.width()
        changed = False
        if not self.nav_user_set:
            want = w < 1440
            if want != self.nav_collapsed:
                self.nav_collapsed = want; self._apply_sidebar_collapse_state(); changed = True
        if not self.inspector_user_set:
            want = w < 1180
            if want != self.inspector_collapsed:
                self.inspector_collapsed = want; self._apply_inspector_visibility(); changed = True
        if changed:
            self._save_timer.start()
        if not self.prefs.view_mode_preference():
            self._apply_view_mode()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if not hasattr(self, "toolbar"):
            return
        self._auto_collapse_for_size()
        if hasattr(self, "main_area"):
            self._sync_toolbar_compact()
        self._update_status_visibility()
        self._apply_column_layout()
        if getattr(self, "toast", None) is not None and self.toast.isVisible():
            self.toast.reposition()
        if getattr(self, "drag_overlay", None) is not None:
            self.drag_overlay.setGeometry(self.centralWidget().rect())
            self.drag_overlay._sync_geometry()
        self._schedule_derived()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._layout_ready:
            QTimer.singleShot(0, self._finish_startup_layout)

    # ------------------------------------------------------------- filters
    def _capture_scroll(self) -> int:
        return self.table.verticalScrollBar().value()

    def _restore_scroll(self, value: int) -> None:
        QTimer.singleShot(0, lambda v=value: self.table.verticalScrollBar().setValue(min(v, self.table.verticalScrollBar().maximum())))

    def _on_query_changed(self, text: str) -> None:
        if text == self.query:
            return
        scroll = self._capture_scroll()
        old = self._selected_items()
        self.query = text
        self.proxy.set_criteria(self.filter_key, self.query)
        self._restore_selection(old)
        self.toolbar.set_filter_active(self.filter_key != "all" or bool(text.strip()))
        self._restore_scroll(scroll)
        self._schedule_rows_update(); self._schedule_derived()

    def _on_toolbar_filter(self, key: str) -> None:
        if key == "__clear__":
            self.clear_filters_and_query(); return
        self._set_filter_key(key)

    def _on_sidebar_filter(self, key: str) -> None:
        self._set_filter_key(key)

    def _set_filter_key(self, key: str) -> None:
        if key not in {k for k, _, _ in FILTER_DEFS}:
            return
        scroll = self._capture_scroll()
        old = self._selected_items()
        self.filter_key = key
        self.proxy.set_criteria(self.filter_key, self.query)
        self.sidebar.set_current_filter(key)
        self.toolbar.set_current_filter(key)
        self.toolbar.set_filter_active(key != "all" or bool(self.query.strip()))
        self._restore_selection(old)
        self._restore_scroll(scroll)
        self._schedule_rows_update(); self._schedule_derived()

    def clear_filters_and_query(self) -> None:
        self.filter_key = "all"; self.query = ""
        self.toolbar.set_query_text("")
        self.proxy.set_criteria("all", "")
        self.sidebar.set_current_filter("all")
        self.toolbar.set_current_filter("all")
        self.toolbar.set_filter_active(False)
        self._schedule_rows_update(); self._schedule_derived()

    # ------------------------------------------------------------- scanning
    def _read_folder(self) -> Path | None:
        text = self.pathbar.folder_edit.text().strip()
        if not text:
            return None
        p = Path(text)
        return p if p.is_dir() else None

    def on_folder_edit_changed(self, text: str) -> None:
        # Called by tests/UI owners; scanning stays explicit unless Enter/F5.
        self._save_timer.start()

    def choose_folder(self) -> None:
        if self.busy or self._closing: return
        start = self._persisted_folder_value() or self.prefs.last_folder() or str(Path.home())
        folder = QFileDialog.getExistingDirectory(self, "选择视频所在文件夹", start)
        if folder:
            self.pathbar.folder_edit.setReadOnly(False)
            self.pathbar.folder_edit.setText(folder)
            self.scan()

    def _on_recursive_changed(self, checked: bool) -> None:
        self.prefs.set("folder/recursive", bool(checked))
        self._save_timer.start()
        direct = self._import_sources and self.pathbar.folder_edit.text() == self._location_text
        if direct:
            self._import_sources = update_import_recursive(self._import_sources, checked)
            self._display_import_sources()
        if not self.busy and (direct or self._read_folder() is not None):
            self.scan()

    def scan(self, from_rename: bool = False) -> bool:
        if self.busy or self._closing:
            return False
        sources = self._active_import_sources()
        if sources:
            self._scan_context = {"sources": list(sources), "origin": "rescan"}
            if len(sources) == 1 and sources[0].is_directory:
                return self._start_legacy_directory_scan(sources[0].path, from_rename)
            return self._start_source_rescan(sources)
        folder = self._read_folder()
        if folder is None:
            if not from_rename:
                QMessageBox.warning(self, "文件夹无效", "请先选择视频所在文件夹")
                self.show_toast("请先选择一个存在的视频文件夹", "warning", "folderOpen")
            return False
        source = ImportSource(folder, SOURCE_DIRECTORY, self.pathbar.recursive_check.isChecked())
        self._scan_context = {"sources": [source], "origin": "manual"}
        return self._start_legacy_directory_scan(folder, from_rename)

    def _start_legacy_directory_scan(self, folder: Path, from_rename: bool) -> bool:
        self._scan_folder = folder
        self._stop_event = threading.Event()
        worker = ScanWorker(folder, self.pathbar.recursive_check.isChecked(), self._stop_event)
        worker.scanned.connect(self._on_scanned)
        worker.finished.connect(self._on_scan_finished)
        self._active_worker = worker
        self._set_busy(True, "scan")
        self._phase = "scanning"
        self._idle_status_data = None
        self._set_status("● 正在扫描当前目录…", "active", [folder.name, "后台扫描中", "", ""])
        self._start_thread(worker.run, "subtitle-scan")
        return True

    def _start_source_rescan(self, sources: list[ImportSource]) -> bool:
        self._stop_event = threading.Event()
        worker = ImportWorker(sources=sources, append=False, stop_event=self._stop_event)
        worker.finished.connect(self._on_source_rescan_finished)
        self._active_worker = worker
        self._set_busy(True, "scan")
        self._phase = "scanning"
        self._idle_status_data = None
        label = f"{len(sources)} 项导入来源" if len(sources) > 1 else "导入的视频文件"
        self._set_status("● 正在重新扫描导入来源…", "active", [label, "后台扫描中", "", ""])
        self._start_thread(worker.run, "subtitle-source-scan")
        return True

    def _on_source_rescan_finished(self, result, error: str, cancelled: bool) -> None:
        if self._closing:
            self._set_busy(False)
            QTimer.singleShot(0, self.close)
            return
        if error:
            self._on_scan_finished(error)
            return
        if cancelled or result is None or (self._stop_event is not None and self._stop_event.is_set()):
            # Keep the old list/sources on cancel.  _on_scan_finished notices
            # the stop flag before _set_busy clears it and shows the notice.
            self._on_scan_finished("")
            return
        self._scan_context["sources"] = list(result.sources)
        self._on_scanned(result.new_items)
        self._on_scan_finished("")

    def _start_thread(self, target, name: str) -> None:
        t = threading.Thread(target=target, name=name, daemon=True)
        self._active_thread = t
        t.start()

    def _on_scanned(self, found: list[Item]) -> None:
        if self._closing or (self._stop_event is not None and self._stop_event.is_set()):
            return
        self.items = list(found)
        context_sources = list(self._scan_context.get("sources") or [])
        if not context_sources and self._scan_folder is not None:
            # Compatibility for direct callers that only set _scan_folder.
            context_sources = [ImportSource(
                self._scan_folder, SOURCE_DIRECTORY, self.pathbar.recursive_check.isChecked()
            )]
        self._import_sources = context_sources
        if len(context_sources) == 1 and context_sources[0].is_directory:
            self.current_folder = context_sources[0].path
        else:
            self.current_folder = None
        if context_sources:
            self._display_import_sources()
        self._chosen_candidates.clear()
        self.model.set_items(self.items)
        self._reset_last_stats_after_scan()
        self._search_planned = False
        self._show_idle_task()
        self._refresh_cache_summary()
        # select the first visible row for immediate inspection, just like D's default state
        QTimer.singleShot(0, self._select_first_visible_if_any)
        self._schedule_rows_update(); self._schedule_derived()

    def _select_first_visible_if_any(self) -> None:
        if self.proxy.rowCount() > 0:
            mapped = self.proxy.mapToSource(self.proxy.index(0, 0))
            if mapped.isValid():
                self._select_only(self.model.items[mapped.row()])
        self._refresh_inspector(force=True)
        self._refresh_rows_and_layout()

    def _reset_last_stats_after_scan(self) -> None:
        local = sum(1 for i in self.items if is_local_skip(i))
        existing = sum(1 for i in self.items if (i.status or "") == "已跳过：同名字幕已存在")
        embedded = sum(1 for i in self.items if i.status == "已跳过：视频标记含中文字幕")
        unrecognized = sum(1 for i in self.items if not i.code)
        self.last_stats = SearchStats(total_videos=len(self.items), local_skipped=local,
                                      existing_subtitles=existing, embedded_subtitles=embedded, unrecognized=unrecognized)

    def _on_scan_finished(self, error: str) -> None:
        was_cancelled = bool(self._stop_event is not None and self._stop_event.is_set())
        self._set_busy(False)
        if self._closing:
            QTimer.singleShot(0, self.close); return
        if error:
            self._phase = "failed"
            self._set_status("⚠ 扫描失败：" + error, "error", ["请检查文件夹权限或路径", "", "", ""])
            self.show_toast("扫描失败：" + error, "error", "alertTriangle")
            report = self._pending_rename_summary
            if isinstance(report, RenameExecutionReport):
                # The rename itself already finished; do not lose its report
                # just because the automatic follow-up scan could not run.
                self._pending_rename_summary = None
                self._pending_rename_notes.clear()
                self._show_rename_report(report)
                msg, _tone, _icon = self._rename_summary_message(report)
                self.show_toast("重命名后的自动扫描失败：" + error + "。请按 F5 重试。" + msg, "error", "alertTriangle")
            return
        if was_cancelled:
            self._phase = "idle"
            self._idle_status_data = None
            counts = all_counts(self.items)
            self._set_status("● 已取消扫描，当前列表保持不变", "idle",
                             [f"{len(self.items)} 个视频", f"可重命名 {counts.get('renameable', 0)}", "", ""])
            self.show_toast("已取消扫描，当前列表保持不变", "info", "minusCircle")
            report = self._pending_rename_summary
            if isinstance(report, RenameExecutionReport):
                # Do not let an old rename result leak into a later scan.
                self._pending_rename_summary = None
                self._pending_rename_notes.clear()
                self._show_rename_report(report)
            self._refresh_inspector(force=True)
            self._refresh_derived(force=True)
            return
        # Apply failure notes from the just-finished rename after rescanning.
        failed_note_text = ""
        if self._pending_rename_notes:
            notes = dict(self._pending_rename_notes); self._pending_rename_notes.clear()
            failed_note_text = next((note for note in notes.values() if note), "")
            notes_by_key = {path_key(path): note for path, note in notes.items()}
            for item in self.items:
                note = notes_by_key.get(path_key(item.video))
                if note:
                    item.normalize_status = note
                    self.model.refresh_item(item)
        self._apply_sidebar_collapse_state()
        self._refresh_cache_summary()
        self._schedule_rows_update(); self._schedule_derived()
        counts = all_counts(self.items)
        summary = self._pending_rename_summary
        self._pending_rename_summary = None
        if isinstance(summary, RenameExecutionReport):
            msg, tone, icon_name = self._rename_summary_message(summary)
            self._phase = "idle"
            facts = [f"{len(self.items)} 个视频", f"可重命名 {counts.get('renameable', 0)}", f"有字幕候选 {counts.get('candidates', 0)}", f"已选 {len(self._selected_items())} 项"]
            self._idle_status_data = None
            self._set_status("● 就绪", "idle", facts)
            self.show_toast(msg, tone, icon_name)
            self._show_rename_report(summary)
        else:
            self._phase = "idle"
            renameable = counts.get("renameable", 0); conflicts = counts.get("conflict", 0)
            msg = f"扫描完成 · {len(self.items)} 个视频 · 可重命名 {renameable} 个 · 冲突 {conflicts} 个"
            facts = [f"{len(self.items)} 个视频", f"可重命名 {renameable}", f"有字幕候选 {counts.get('candidates', 0)}", f"已选 {len(self._selected_items())} 项"]
            self._idle_status_data = None
            self._set_status("● 就绪", "idle", facts)
            self.show_toast(msg, "success", "checkCircle")
        self.prefs.set("folder/last", self._persisted_folder_value()); self._save_timer.start()
        self._refresh_inspector(force=True)
        self._refresh_derived(force=True)

    # ------------------------------------------------------- drag import
    @staticmethod
    def _local_paths_from_event(event) -> list[str]:
        mime = event.mimeData()
        if mime is None or not mime.hasUrls():
            return []
        paths: list[str] = []
        for url in mime.urls():
            if url.isLocalFile():
                local = url.toLocalFile()
                if local:
                    paths.append(local)
        return paths

    def _show_import_busy_notice(self) -> None:
        if self._drag_busy_notified:
            return
        self._drag_busy_notified = True
        self.show_toast("当前任务正在执行，完成后可继续导入", "warning", "info")

    def _cancel_drag_preview(self) -> None:
        self._drag_active = False
        self._drag_paths = []
        self._drag_summary = None
        self.drag_overlay.hide()

    def _prepare_drag_preview(self, event) -> bool:
        paths = self._local_paths_from_event(event)
        if not paths:
            return False
        summary = summarize_drop_paths(paths)
        if self.busy:
            self._show_import_busy_notice()
            return False
        if self._closing or self.busy_settings:
            return False
        self._drag_paths = paths
        self._drag_summary = summary
        self._drag_active = True
        append = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        if summary.acceptable > 0:
            self.drag_overlay.show_payload(summary, append)
        else:
            # Unsupported-only drops are still accepted and counted by the
            # worker, but an inviting "drop here" overlay would be misleading.
            self.drag_overlay.hide()
        return True

    def dragEnterEvent(self, event) -> None:
        self._cancel_drag_preview()
        self._drag_busy_notified = False
        if not self._prepare_drag_preview(event):
            event.ignore()
            return
        # Explorer defaults to a Move action for local folders.  We only read
        # paths: explicitly advertise Copy so accepted drops can never move or
        # delete the source files.
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()

    def dragMoveEvent(self, event) -> None:
        if self.busy:
            self._show_import_busy_notice()
            self._cancel_drag_preview()
            event.ignore()
            return
        if not self._drag_active:
            if not self._prepare_drag_preview(event):
                event.ignore()
                return
        append = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        self.drag_overlay.set_append_mode(append)
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()

    def dragLeaveEvent(self, event) -> None:
        self._cancel_drag_preview()
        event.accept()

    def dropEvent(self, event) -> None:
        paths = self._local_paths_from_event(event)
        append = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        self._cancel_drag_preview()
        if not paths:
            event.ignore()
            return
        if self.busy:
            self._show_import_busy_notice()
            event.ignore()
            return
        if self._closing or self.busy_settings:
            event.ignore()
            return
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        self._begin_drag_import(paths, append)

    def eventFilter(self, watched, event) -> bool:
        """Catch local-file drags over every child so crossing controls never flickers.

        Plain text/internal drags are left completely alone.  The overlay and
        all of its labels are mouse-transparent and never take focus.
        """

        drag_types = (
            QEvent.Type.DragEnter, QEvent.Type.DragMove,
            QEvent.Type.DragLeave, QEvent.Type.Drop,
        )
        if event.type() in drag_types and isinstance(watched, QWidget):
            try:
                belongs = watched is self or (watched.window() is self and self.isAncestorOf(watched))
            except RuntimeError:
                return False
            if belongs:
                if event.type() == QEvent.Type.DragLeave:
                    if watched is self:
                        self.dragLeaveEvent(event)
                    elif self._drag_active:
                        # Qt may emit Leave/Enter pairs while crossing children.
                        # Defer one event-loop tick so a following Move cancels it.
                        self._drag_active = False
                        QTimer.singleShot(0, self._hide_overlay_if_inactive)
                    return True
                mime = event.mimeData()
                if mime is not None and mime.hasUrls():
                    if any(url.isLocalFile() for url in mime.urls()):
                        if event.type() == QEvent.Type.DragEnter:
                            self.dragEnterEvent(event)
                        elif event.type() == QEvent.Type.DragMove:
                            self.dragMoveEvent(event)
                        else:
                            self.dropEvent(event)
                        return True
        return super().eventFilter(watched, event)

    def _hide_overlay_if_inactive(self) -> None:
        if not self._drag_active:
            self.drag_overlay.hide()

    def _begin_drag_import(self, paths: list[str], append: bool) -> bool:
        if self.busy or self._closing:
            if self.busy:
                self._show_import_busy_notice()
            return False
        existing = list(self.items) if append else []
        stop = threading.Event()
        self._stop_event = stop
        worker = ImportWorker(
            paths=list(paths), recursive=self.pathbar.recursive_check.isChecked(),
            append=append, existing_items=existing, stop_event=stop,
        )
        worker.finished.connect(self._on_import_finished)
        self._active_worker = worker
        self._set_busy(True, "import")
        self._phase = "importing"
        self._idle_status_data = None
        action = "追加到当前列表" if append else "替换当前列表"
        self._set_status("● 正在导入拖入的视频…", "active",
                         [f"{len(paths)} 个顶层项目", "后台扫描中", action, "不会自动搜索或重命名"])
        self._start_thread(worker.run, "subtitle-drag-import")
        return True

    def _on_import_finished(self, result, error: str, cancelled: bool) -> None:
        was_stopped = bool(cancelled or (self._stop_event is not None and self._stop_event.is_set()))
        self._set_busy(False)
        if self._closing:
            QTimer.singleShot(0, self.close)
            return
        if error:
            self._phase = "failed"
            self._idle_status_data = None
            self._set_status("⚠ 导入失败：" + error, "error", ["当前列表保持不变", "", "", ""])
            self.show_toast("导入失败：" + error, "error", "alertTriangle")
            self._refresh_derived(force=True)
            return
        if was_stopped or result is None:
            self._phase = "idle"
            self._idle_status_data = None
            counts = all_counts(self.items)
            self._set_status("● 已取消导入，当前列表保持不变", "idle",
                             [f"{len(self.items)} 个视频", f"可重命名 {counts.get('renameable', 0)}", "", ""])
            self.show_toast("已取消导入，当前列表保持不变", "info", "minusCircle")
            self._refresh_derived(force=True)
            return
        self._apply_import_result(result)

    def _apply_import_result(self, result) -> None:
        text, tone, icon_name = format_import_outcome(result)
        append = result.mode == "append" and bool(self.items)
        if result.added <= 0:
            # No valid files (or all duplicates): leave both the visible list
            # and the last valid source set exactly as they were.
            self._phase = "idle"; self._idle_status_data = None
            counts = all_counts(self.items)
            self._set_status("● 就绪", "idle",
                             [f"{len(self.items)} 个视频", f"可重命名 {counts.get('renameable', 0)}",
                              f"有字幕候选 {counts.get('candidates', 0)}", f"已选 {len(self._selected_items())} 项"])
            self.show_toast(text, tone, icon_name)
            self._refresh_derived(force=True)
            return

        if append:
            selected = self._selected_items()
            top_index = self.table.indexAt(QPoint(0, 0))
            top_item = None
            if top_index.isValid():
                mapped = self.proxy.mapToSource(top_index)
                if mapped.isValid() and 0 <= mapped.row() < len(self.items):
                    top_item = self.items[mapped.row()]
            scroll_v = self.table.verticalScrollBar().value()
            scroll_h = self.table.horizontalScrollBar().value()
            self.items.extend(result.new_items)
            self.model.append_items(result.new_items)
            # Adding files can create new target-name conflicts with existing
            # pending renames.  The worker computed that preview off-thread on
            # copies; apply it here and leave search candidates/statuses alone.
            if result.existing_normalization:
                for item, state in zip(self.items[: len(result.existing_normalization)],
                                       result.existing_normalization):
                    item.normalized, item.normalize_status, item.can_rename = state
                self.model.refresh_all()
            self._import_sources = merge_import_sources(self._import_sources, result.sources)
            self._display_import_sources()
            self._restore_selection(selected)
            QTimer.singleShot(0, lambda: self._restore_import_view(top_item, scroll_v, scroll_h))
            # Existing search results/candidates/statuses stay on the same
            # objects; no model reset and no search/scheduler is started.
            self._phase = "idle"; self._idle_status_data = None
            counts = all_counts(self.items)
            self._set_status("● 就绪", "idle",
                             [f"{len(self.items)} 个视频", f"可重命名 {counts.get('renameable', 0)}",
                              f"有字幕候选 {counts.get('candidates', 0)}", f"已选 {len(self._selected_items())} 项"])
            self.show_toast(text, tone, icon_name)
            self._schedule_rows_update(); self._schedule_derived()
            self._refresh_derived(force=True)
            return

        self.items = list(result.new_items)
        self._import_sources = list(result.sources)
        if len(self._import_sources) == 1 and self._import_sources[0].is_directory:
            self.current_folder = self._import_sources[0].path
        else:
            self.current_folder = None
        if self._import_sources:
            self._display_import_sources()
        self._chosen_candidates.clear()
        self.model.set_items(self.items)
        self._reset_last_stats_after_scan()
        self._search_planned = False
        self._show_idle_task()
        self._refresh_cache_summary()
        self._phase = "idle"; self._idle_status_data = None
        counts = all_counts(self.items)
        self._set_status("● 就绪", "idle",
                         [f"{len(self.items)} 个视频", f"可重命名 {counts.get('renameable', 0)}",
                          f"有字幕候选 {counts.get('candidates', 0)}", f"已选 {len(self._selected_items())} 项"])
        self.show_toast(text, tone, icon_name)
        QTimer.singleShot(0, self._select_first_visible_if_any)
        self._schedule_rows_update(); self._schedule_derived()
        self._refresh_derived(force=True)

    def _restore_import_view(self, top_item, scroll_v: int, scroll_h: int) -> None:
        """Keep the same top row when possible; otherwise restore scroll pixels."""

        self.table.horizontalScrollBar().setValue(scroll_h)
        if top_item is not None:
            row = self.model.row_for_item(top_item)
            if row >= 0:
                proxy_index = self.proxy.mapFromSource(self.model.index(row, 0))
                if proxy_index.isValid():
                    self.table.scrollTo(proxy_index, QAbstractItemView.ScrollHint.PositionAtTop)
                    return
        self.table.verticalScrollBar().setValue(scroll_v)

    def _set_busy(self, busy: bool, operation: str = "") -> None:
        self.busy = bool(busy)
        if not busy:
            self.operation = ""
            self._active_worker = None
            self._active_thread = None
            self._stop_event = None
        else:
            self.operation = operation
        self._update_busy_controls()
        self._refresh_inspector(force=True)
        self._schedule_derived()

    def _update_location_shortcuts(self) -> None:
        enabled = hasattr(self, "table") and bool(self._selected_items())
        for shortcut in getattr(self, "_locate_shortcuts", []):
            shortcut.setEnabled(enabled)

    # ----------------------------------------------------------- search flow
    def _active_code(self) -> str:
        for item in self.items:
            if item.status == "正在搜索" and item.code:
                return item.code
        return ""

    def _show_search_stats(self, stats: SearchStats, phase: str) -> None:
        total = stats.network_tasks_total
        completed = stats.completed
        percent = 100.0 if total == 0 else (100.0 * completed / total)
        configured = stats.configured_concurrency or self.session.settings.max_concurrency
        active = stats.active_requests
        quick = [
            ("已完成", f"{completed}/{total}"),
            ("正在请求", f"{active}/{configured}"),
            ("预计剩余", _ui_clock(stats.eta_seconds) if total > 0 and phase not in ("complete", "cancelled", "blocked") else ("00:00" if phase == "complete" else "—")),
        ]
        tally = [("查询成功", str(stats.found)), ("未找到", str(stats.not_found)), ("查询失败", str(stats.failed))]
        state_label = {"searching": "搜索中", "throttled": "限流等待", "complete": "已完成", "cancelled": "已取消", "blocked": "提前停止"}.get(phase, "未开始")
        state_key = {"searching": "search", "throttled": "throttled", "complete": "complete", "cancelled": "cancelled", "blocked": "blocked"}.get(phase, "idle")
        warning = ""
        if stats.pause_remaining > 0.01:
            warning = f"网站请求受限 · {int(stats.pause_remaining + 0.999)} 秒后恢复；当前并发已调整为 {stats.adaptive_concurrency}"
        elif stats.cache_warning:
            warning = stats.cache_warning
        if stats.cache_hit_codes or stats.cache_hits:
            note = f"缓存命中 {stats.cache_hit_codes} 个番号 · {stats.cache_hits} 个视频（不计入网络进度）"
        else:
            note = "本轮尚未使用搜索缓存" if phase != "idle" else "开始后即时复用有效缓存"
        self.sidebar.task.set_data(state_label, state_key, percent, quick, tally, note=note, warning=warning)
        self._task_stats = stats

    def _show_idle_task(self) -> None:
        count = len(self.model.items)
        pending = sum(1 for i in self.model.items if i.status in ("待搜索", "等待搜索", "正在搜索", "已取消"))
        self.sidebar.task.set_data("未开始", "idle", 0, [("已完成", "0/0"), ("正在请求", "0/0"), ("预计剩余", "—")],
                                   [("查询成功", "0"), ("未找到", "0"), ("查询失败", "0")],
                                   note=f"待处理 {pending} 个视频" if count else "缓存命中与联网查询会分别统计",
                                   warning=self.session.cache_warning if self.session.settings.cache_enabled else "")
        self._task_stats = None

    def _announce_cache_warning(self) -> None:
        warning = self.session.cache_warning
        if warning and getattr(self, "_last_announced_cache_warning", "") != warning and not self._closing:
            self._last_announced_cache_warning = warning
            self.show_toast(warning, "warning", "alertTriangle", )

    def _poll_live_stats(self) -> None:
        if not self.busy or self.operation != "search" or self._search_scheduler is None:
            return
        try:
            stats = self._search_scheduler.snapshot()
        except Exception:
            return
        self.last_stats = stats
        throttled = stats.pause_remaining > 0.01
        phase = "throttled" if throttled else "searching"
        self._phase = phase
        self._show_search_stats(stats, phase)
        configured = stats.configured_concurrency or self.session.settings.max_concurrency
        if throttled:
            wait = int(stats.pause_remaining + 0.999)
            self._set_status(f"⚠ 网站请求受限 · {wait} 秒后恢复", "warning",
                             [f"当前并发 {stats.active_requests} / {configured}", f"自适应上限 {stats.adaptive_concurrency}", f"已完成 {stats.completed} / {stats.network_tasks_total}", ""])
        else:
            code = self._active_code()
            self._set_status(f"● 正在搜索 {code}".rstrip(), "active",
                             [f"已完成 {stats.completed} / {stats.network_tasks_total}", f"并发 {stats.active_requests} / {configured}", f"剩余 {_ui_clock(stats.eta_seconds) if stats.completed >= 2 else '正在估算'}", ""])
        self._refresh_cache_summary(stats)

    def _refresh_cache_summary(self, stats: SearchStats | None = None) -> None:
        cache = self.session.open_cache() if self.session.settings.cache_enabled else None
        total = None
        if cache is not None:
            try:
                total = cache.stats().total
            except Exception:
                total = None
        elif not self.session.settings.cache_enabled:
            total = None
        stats = stats or self.last_stats
        hit_codes = stats.cache_hit_codes if stats else 0
        denom = hit_codes + stats.network_tasks_total if stats else 0
        hit_rate = (hit_codes / denom) if denom else None
        if not self.session.settings.cache_enabled:
            self.sidebar.cache.set_data(None, 0, None, "搜索缓存已停用")
        else:
            self.sidebar.cache.set_data(total, hit_codes, hit_rate, self.session.cache_warning)
        self._cache_total_for_pill = total
        self._update_cache_pill()

    def _update_cache_pill(self) -> None:
        if not self.session.settings.cache_enabled:
            self.pathbar.set_cache_status("缓存已停用", False)
        elif self.session.cache is None:
            self.pathbar.set_cache_status("缓存不可用", False)
        else:
            total = getattr(self, "_cache_total_for_pill", 0) or 0
            self.pathbar.set_cache_status(f"缓存已启用 · {total:,} 条", True)

    def _on_search_requested(self, scope: str) -> None:
        self._start_search(scope)

    def _start_search(self, scope: str) -> bool:
        if self.busy or self._closing or self._settings_dialog is not None:
            return False
        if not self.items:
            self.show_toast("请先选择文件夹并扫描视频", "warning", "folderOpen")
            return False
        selected = self._selected_items()
        visible = self.proxy.visible_items()
        filter_active = self.filter_key != "all" or bool(self.query.strip())
        force_scope = "none"
        selected_codes: set[str] = set()
        if scope == "filtered":
            batch = visible
            if not batch:
                self.show_toast("当前筛选结果为空，没有可搜索的视频", "info", "info"); return False
        elif scope == "selected_plain":
            batch = selected
            if not batch:
                self.show_toast("请先在列表中选中要搜索的视频", "info", "info"); return False
        elif scope == "selected":
            selected_codes = {i.code for i in selected if i.code}
            if not selected_codes:
                self.show_toast("请先选择至少一个已识别番号的视频", "info", "info"); return False
            batch = list(self.items); force_scope = "selected"
        elif scope == "all_forced":
            batch = list(self.items); force_scope = "all"
        else:
            batch = list(self.items); scope = "all"
        if scope in ("all", "all_forced") and filter_active and len(visible) < len(self.items):
            hidden = len(self.items) - len(visible)
            title = "确认搜索全部已扫描视频？"
            body = (f"当前筛选只显示 {len(visible)} 个视频。\n\n本次操作将覆盖全部 {len(self.items)} 个已扫描视频，"
                    f"包含 {hidden} 个当前未显示的项目。\n\n确认继续吗？")
            ans = QMessageBox.question(self, title, body, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
            if ans != QMessageBox.StandardButton.Yes:
                self.show_toast("已取消搜索，没有提交任务", "info", "minusCircle"); return False
        settings = self.session.settings
        try:
            cache = self.session.cache_for_search() if settings.cache_enabled else None
        except Exception:
            cache = None
        warning = self.session.cache_warning if settings.cache_enabled and cache is None else ""
        try:
            scheduler = SearchScheduler(cache, settings, self.session.client, local_checker=local_skip_decision,
                                        limiter=self.session.limiter, initial_cache_warning=warning)
        except Exception as exc:
            self.show_toast("无法开始搜索：" + (str(exc) or type(exc).__name__), "error", "alertTriangle"); return False
        self._search_scheduler = scheduler
        self._search_planned = False
        worker = SearchWorker(scheduler, batch, force_scope=force_scope, selected_codes=selected_codes)
        worker.planned.connect(self._on_search_planned)
        worker.itemsChanged.connect(self._on_items_changed)
        worker.finished.connect(self._on_search_finished)
        self._search_worker = worker
        self._set_busy(True, "search")
        self._idle_status_data = None
        self.last_stats = SearchStats(total_videos=len(self.items), configured_concurrency=settings.max_concurrency, adaptive_concurrency=settings.max_concurrency)
        self._phase = "searching"
        self._show_search_stats(self.last_stats, "searching")
        self._set_status("● 正在准备搜索…", "active", ["读取缓存与去重计划", "", "", ""])
        self._poll_timer.start()
        self._start_thread(worker.run, "subtitle-studio-search")
        return True

    def _on_search_planned(self, stats: SearchStats) -> None:
        if self._closing: return
        self._search_planned = True
        self.last_stats = stats
        self._show_search_stats(stats, "throttled" if stats.pause_remaining > 0.01 else "searching")
        self._refresh_cache_summary(stats)
        self._schedule_derived()

    def _on_items_changed(self, batch) -> None:
        if self._closing: return
        for item in batch:
            self.model.refresh_item(item)
        self._schedule_derived()

    def _on_search_finished(self, stats: SearchStats, error: str) -> None:
        self._poll_timer.stop()
        self.last_stats = stats
        self._search_planned = False
        self._search_worker = None
        self._search_scheduler = None
        self._set_busy(False)
        if self._closing:
            QTimer.singleShot(0, self.close); return
        if error:
            self._phase = "failed"
            self._show_search_stats(stats, "blocked")
            self._set_status("⚠ 搜索任务异常结束：" + error, "error", ["未写入错误缓存", "", "", ""])
            self.show_toast("搜索任务异常结束：" + error, "error", "alertTriangle")
        else:
            phase = "cancelled" if stats.cancelled else ("blocked" if stats.blocked else "complete")
            self._phase = phase
            self._show_search_stats(stats, phase)
            if phase == "cancelled":
                self._set_status(f"● 搜索已取消 · 已处理 {stats.completed} / {stats.network_tasks_total} 个番号", "idle",
                                 [f"已取消 {stats.cancelled}", f"找到 {stats.found}", f"未找到 {stats.not_found}", f"失败 {stats.failed}"])
                self.show_toast(f"搜索已取消：已完成 {stats.completed} / {stats.network_tasks_total} 个番号；已完成的有效缓存已保留。", "info", "minusCircle")
            elif phase == "blocked":
                self._set_status(f"⚠ 网站请求受限提前停止 · 已完成 {stats.completed} / {stats.network_tasks_total}", "warning",
                                 [f"找到 {stats.found}", f"未找到 {stats.not_found}", f"失败 {stats.failed}", "未写入错误缓存"])
                self.show_toast(f"搜索因网站访问受限提前停止：已完成 {stats.completed} / {stats.network_tasks_total} 个番号；请稍后再试。", "warning", "alertTriangle")
            else:
                if stats.network_tasks_total == 0:
                    msg = f"搜索完成：无需联网查询；本地跳过 {stats.local_skipped} 个，有效缓存命中 {stats.cache_hits} 个视频（{stats.cache_hit_codes} 个番号）。"
                else:
                    msg = f"搜索完成：查询 {stats.network_tasks_total} 个唯一番号，找到 {stats.found}，未找到 {stats.not_found}，失败 {stats.failed}；耗时 {_ui_clock(stats.elapsed_seconds)}。"
                self._set_status("✓ 搜索完成", "success",
                                 [f"找到 {stats.found}", f"未找到 {stats.not_found}", f"失败 {stats.failed}", f"耗时 {_ui_clock(stats.elapsed_seconds)}"])
                self.show_toast(msg, "success", "checkCircle")
                if stats.cache_warning:
                    self.show_toast(stats.cache_warning, "warning", "alertTriangle")
        self._refresh_cache_summary(stats)
        self._refresh_derived(force=True)
        self._schedule_rows_update()

    def _search_current_plain(self) -> None:
        self._start_search("selected_plain")

    def _force_current_single(self) -> None:
        selected = self._selected_items()
        if len(selected) != 1 or not selected[0].code:
            self.show_toast("请先选择一个已识别番号的视频", "info", "info"); return
        self._start_search("selected")

    def cancel_current(self) -> None:
        if not self.busy:
            return
        if self.operation == "search" and self._search_worker is not None:
            self._search_worker.cancel()
            self._set_status("● 正在取消搜索：停止调度新番号、详情页请求和自动重试…", "warning",
                             [f"已完成 {self.last_stats.completed} / {self.last_stats.network_tasks_total}", "", "", ""])
            try: self.toolbar.cancel_btn.setEnabled(False)
            except Exception: pass
        elif self.operation == "download" and isinstance(self._active_worker, DownloadWorker):
            self._active_worker.cancel()
            self._set_status("● 正在取消下载：已开始的请求结束后停止后续项目…", "warning", ["", "", "", ""])
            try: self.toolbar.cancel_btn.setEnabled(False)
            except Exception: pass
        elif self.operation in ("scan", "rename", "import") and self._stop_event is not None:
            self._stop_event.set()
            self._set_status("● 正在取消当前操作…", "warning", ["", "", "", ""])

    # ------------------------------------------------------------ downloads
    def _download_candidate(self, item: Item, index: int | None = None):
        if not item.candidates or is_downloaded(item) or is_local_skip(item): return None
        if index is None: index = 0
        if not (0 <= index < len(item.candidates)): return None
        return item, item.candidates[index]

    def _download_current(self) -> None:
        if self.busy or self._closing: return
        selected = self._selected_items()
        if len(selected) != 1:
            self.show_toast("下载当前候选字幕需要只选中一个视频", "info", "info"); return
        item = selected[0]
        self._download_targets([item], "current")

    def _on_download_requested(self, scope: str) -> None:
        if self.busy or self._closing: return
        if scope == "current":
            self._download_current(); return
        if scope == "selected":
            items = self._selected_items()
        elif scope == "filtered":
            items = self.proxy.visible_items()
        else:
            items = list(self.items)
        filter_active = self.filter_key != "all" or bool(self.query.strip())
        if scope == "all" and filter_active and self.proxy.rowCount() < len(self.items):
            hidden = len(self.items) - self.proxy.rowCount()
            ans = QMessageBox.question(self, "确认下载全部最佳字幕？",
                                       f"当前筛选只显示 {self.proxy.rowCount()} 个视频。\n\n本次操作将覆盖全部 {len(self.items)} 个已扫描视频，其中包含 {hidden} 个当前未显示的项目；仅下载有候选且尚无同名字幕的视频。\n\n确认继续吗？",
                                       QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
            if ans != QMessageBox.StandardButton.Yes:
                self.show_toast("已取消下载，没有保存任何字幕", "info", "minusCircle"); return
        self._download_targets(items, scope)

    def _download_targets(self, candidate_items: list[Item], scope: str) -> None:
        choices = []
        for item in candidate_items:
            chosen = self._download_candidate(item, self._chosen_candidates.get(id(item), 0) if scope == "current" else 0)
            if chosen is not None: choices.append(chosen)
        if not choices:
            self.show_toast("没有可下载的候选字幕（请确认已搜索到候选且尚无同名字幕）", "info", "info")
            return
        labels = {"current": "当前候选字幕", "selected": "选中视频的最佳字幕", "filtered": "当前筛选结果的最佳字幕", "all": "全部最佳字幕"}
        self._download_label = labels.get(scope, "字幕")
        stop = threading.Event(); self._stop_event = stop
        worker = DownloadWorker(self.session, choices, self.items, stop)
        worker.progress.connect(self._on_download_progress)
        worker.itemsChanged.connect(self._on_items_changed)
        worker.finished.connect(self._on_download_finished)
        self._active_worker = worker
        self._set_busy(True, "download")
        self._phase = "downloading"
        self._set_status(f"● 正在下载 {len(choices)} 份字幕…", "active", [f"范围：{self._download_label}", f"下载 {len(choices)} 份", "串行下载", ""])
        self._start_thread(worker.run, "subtitle-studio-download")

    def _on_download_progress(self, text: str, done: int, total: int) -> None:
        if self._closing: return
        self._set_status("● " + text, "active", [f"下载 {done} / {total}", f"范围：{getattr(self, '_download_label', '字幕')}", "与搜索共用限速", ""])

    def _on_download_finished(self, succeeded: int, failed: int, blocked: bool, error: str, cancelled: bool) -> None:
        self._active_worker = None
        self._set_busy(False)
        if self._closing:
            QTimer.singleShot(0, self.close); return
        if error:
            msg = "下载任务异常结束：" + error; tone = "error"; icon_name = "alertTriangle"
        elif cancelled:
            msg = f"下载已取消：已保存 {succeeded} 个，失败 {failed} 个。"; tone = "info"; icon_name = "minusCircle"
        elif blocked:
            msg = f"下载因网站访问受限提前停止：已保存 {succeeded} 个，失败 {failed} 个。"; tone = "warning"; icon_name = "alertTriangle"
        else:
            msg = f"下载完成：已保存 {succeeded} 个，失败 {failed} 个。"; tone = "success" if failed == 0 else "warning"; icon_name = "checkCircle" if failed == 0 else "alertTriangle"
        self._phase = "download_complete" if not error else "failed"
        self._set_status(("✓ " if tone == "success" else "● ") + msg, tone, [f"范围：{getattr(self, '_download_label', '字幕')}", f"成功 {succeeded}", f"失败 {failed}", ""])
        self.show_toast(msg, tone, icon_name)
        self._refresh_cache_summary()
        self._refresh_derived(force=True)
        self._schedule_rows_update()

    # --------------------------------------------------------------- rename
    def _rename_default(self) -> None:
        if self.busy: return
        selected = self._selected_items()
        # Any recognized row can enter the editor, including already-canonical,
        # subtitle-backed and skipped rows.  Unrecognized rows remain read-only.
        if selected: self._on_rename_requested("selected", force=True)
        elif self.filter_key != "all" or self.query.strip(): self._on_rename_requested("filtered")
        else: self._on_rename_requested("all")

    def _on_rename_requested(self, scope: str, *, force: bool = False,
                             initial_focus_key: str | None = None) -> None:
        if self.busy or self._closing: return
        # Opening the editor is read-only: no normalization, main-table item,
        # settings, cache or disk mutation happens until explicit confirmation.
        visible = self.proxy.visible_items()
        if scope == "selected":
            considered = self._selected_items(); label = "选中视频"
            hidden_all = 0
        elif scope == "filtered":
            considered = visible; label = "当前筛选结果"
            hidden_all = 0
        else:
            considered = list(self.items); label = "全部扫描结果"
            hidden_all = max(0, len(self.items) - len(visible))
        if not considered:
            msg = "当前范围内没有视频；请先选择、筛选或扫描视频。"
            self.show_toast(msg, "info", "info")
            self._set_status("● " + msg, "idle", [f"范围：{label}", "可编辑 0", "", ""])
            return
        editable_count = sum(1 for i in considered if i.code)
        if editable_count == 0 and not force:
            msg = "当前范围内没有已识别番号、可进入版本编辑的视频；无可靠番号的行只读并保留原名。"
            self.show_toast(msg, "info", "info")
            self._set_status("● " + msg, "idle", [f"范围：{label}", "可编辑 0", "", ""])
            return
        known_keys = tuple(path_key(i.video) for i in self.items)
        dlg = RenameDialog(
            self.theme, considered, label,
            hidden_count=hidden_all,
            filter_active=self.filter_key != "all" or bool(self.query.strip()),
            known_source_keys=known_keys,
            initial_focus_key=initial_focus_key,
            parent=self,
        )
        self._rename_dialog = dlg
        dlg.accepted.connect(lambda d=dlg: self._start_rename(d.frozen_plan))
        dlg.finished.connect(lambda _result, d=dlg: self._rename_dialog_finished(d))
        dlg.open()

    def _rename_dialog_finished(self, dialog: RenameDialog) -> None:
        if self._rename_dialog is dialog:
            self._rename_dialog = None

    def _start_rename(self, plan_or_items) -> None:
        if self.busy or self._closing: return
        if isinstance(plan_or_items, FrozenRenamePlan):
            frozen = plan_or_items
        else:
            # Compatibility path for the original internal [Item] callers.
            # It still becomes a frozen plan and deliberately leaves SRT
            # linkage off, matching the old video-only entry point contract.
            frozen = freeze_legacy_items(list(plan_or_items or []), sync_subtitles=False)
        if not frozen.tasks:
            self.show_toast("没有可执行的重命名目标，未改动任何文件。", "info", "info")
            return
        items_by_key = {path_key(item.video): item for item in self.items}
        self._rename_watch = [
            (task.source_video, items_by_key.get(task.key)) for task in frozen.tasks
        ]
        item_refs = [item for _old, item in self._rename_watch if item is not None]
        self._rename_plan = frozen
        stop = threading.Event(); self._stop_event = stop
        worker = RenameWorker(frozen, item_refs, stop)
        worker.itemsChanged.connect(self._on_items_changed)
        worker.progress.connect(self._on_rename_progress)
        worker.finished.connect(self._on_rename_finished)
        self._active_worker = worker
        self._set_busy(True, "rename")
        self._phase = "renaming"
        self._set_status(
            f"● 正在重命名 1 / {len(frozen.tasks)}…", "active",
            ["按已确认计划执行", f"共 {len(frozen.tasks)} 个视频 · 同步 {frozen.sync_subtitles} 个字幕",
             "取消只在组间生效", ""],
        )
        self._start_thread(worker.run, "subtitle-studio-rename")

    def _on_rename_progress(self, index: int, total: int, name: str) -> None:
        if self._closing: return
        sync_count = getattr(getattr(self, "_rename_plan", None), "sync_subtitles", 0)
        self._set_status(
            f"● 正在重命名 {index} / {total}：{name}", "active",
            ["按已确认计划执行", f"共 {total} 个视频 · 同步 {sync_count} 个字幕", "取消只在组间生效", ""],
        )

    def _on_rename_finished(self, report: RenameExecutionReport) -> None:
        self._active_worker = None
        self._set_busy(False)
        # Map explicit file import sources from each verified outcome, not from
        # an assumed old/new comparison: Windows case-only rename paths compare
        # equal and a manual-review group may still point at its source.
        old_by_key = {path_key(old): old for old, _item in self._rename_watch}
        remap: dict[Path, Path] = {}
        for outcome in report.outcomes:
            old = old_by_key.get(outcome.key, outcome.source_video)
            if outcome.video_state == "target":
                remap[old] = outcome.target_video
        self._rename_watch = []
        self._rename_plan = None
        if self._import_sources:
            self._import_sources = remap_file_sources(self._import_sources, remap)
            self._display_import_sources()
        self._pending_rename_notes = {
            str(outcome.source_video): "重命名失败：" + outcome.reason
            for outcome in report.outcomes
            if outcome.outcome in (OUTCOME_FAILED_RESTORED, OUTCOME_FAILED_UNCHANGED, OUTCOME_PAUSED)
            and outcome.video_state != "target"
        }
        self._pending_rename_summary = report
        if self._closing:
            QTimer.singleShot(0, self.close); return
        if report.manual_review > 0 or report.error:
            # Unknown on-disk paths must not be overwritten by an automatic
            # rescan that could drop an item or imply a state we did not verify.
            self._apply_rename_report_in_place(report)
            return
        self.scan(from_rename=True)
        self._set_status(
            "● 正在重新扫描重命名后的来源…", "active",
            [f"成功 {report.succeeded_videos} 个视频", f"失败 {report.failed} 个",
             f"需人工检查 {report.manual_review} 个", ""],
        )

    def _rename_summary_message(self, report: RenameExecutionReport) -> tuple[str, str, str]:
        succeeded = report.succeeded_videos
        subtitles = report.succeeded_subtitles
        conflicts = report.conflict_skipped
        failed = report.failed
        manual = report.manual_review
        if report.error:
            msg = (
                f"重命名任务异常结束：{report.error}；成功 {succeeded} 个视频，同步字幕 {subtitles} 个；"
                f"冲突跳过 {conflicts} 个，失败 {failed} 个，需人工检查 {manual} 个。"
            )
            return msg, "error", "alertTriangle"
        base = (
            f"成功 {succeeded} 个，失败 {failed} 个；同步字幕 {subtitles} 个，"
            f"冲突跳过 {conflicts} 个，需人工检查 {manual} 个"
        )
        if manual:
            msg = (
                "重命名结束：" + base + "。存在状态不明的文件，已保留当前列表并停止自动重扫；"
                "请查看结果明细后人工核对。"
            )
            return msg, "error", "alertTriangle"
        if failed:
            reason = f"（{report.first_reason}）" if report.first_reason else ""
            extra = f"其余 {report.cancelled_not_run} 组因取消未执行。" if report.cancelled else ""
            msg = "重命名结束：" + base + "。" + extra + reason
            return msg, "warning", "alertTriangle"
        if report.cancelled:
            msg = (
                f"重命名已取消：成功 {succeeded} 个，失败 {failed} 个；同步字幕 {subtitles} 个，"
                f"冲突跳过 {conflicts} 个，需人工检查 {manual} 个；"
                f"其余 {report.cancelled_not_run} 组未执行。"
            )
            return msg, "info", "minusCircle"
        msg = (
            f"已重命名 {succeeded} 个视频，同步字幕 {subtitles} 个；"
            f"冲突跳过 {conflicts} 个，失败 0 个，需人工检查 0 个。"
        )
        return msg, "success", "checkCircle"

    def _show_rename_report(self, report: RenameExecutionReport) -> None:
        if self._closing or not report.has_problems:
            return
        if self._rename_report_dialog is not None:
            try:
                self._rename_report_dialog.close()
            except RuntimeError:
                pass
        dlg = RenameReportDialog(self.theme, report, self)
        self._rename_report_dialog = dlg
        dlg.finished.connect(lambda _result, d=dlg: self._rename_report_finished(d))
        dlg.show()
        dlg.raise_()

    def _rename_report_finished(self, dialog: RenameReportDialog) -> None:
        if self._rename_report_dialog is dialog:
            self._rename_report_dialog = None

    def _apply_rename_report_in_place(self, report: RenameExecutionReport) -> None:
        """Update rows from verified paths when auto-rescan would be unsafe."""

        self._pending_rename_summary = None
        self._pending_rename_notes.clear()
        self._reset_last_stats_after_scan()
        self._refresh_cache_summary()
        self._show_idle_task()
        self._schedule_rows_update(); self._schedule_derived()
        self.model.refresh_all()
        self._phase = "idle"
        self._idle_status_data = None
        counts = all_counts(self.items)
        self._set_status(
            "● 就绪", "idle",
            [f"{len(self.items)} 个视频", f"可重命名 {counts.get('renameable', 0)}",
             f"有字幕候选 {counts.get('candidates', 0)}", f"已选 {len(self._selected_items())} 项"],
        )
        msg, tone, icon_name = self._rename_summary_message(report)
        self.show_toast(msg, tone, icon_name)
        self._show_rename_report(report)
        self._refresh_inspector(force=True)
        self._refresh_derived(force=True)

    # ------------------------------------------------------ context/keyboard
    def _copy_text(self, text: str, label: str) -> None:
        QApplication.clipboard().setText(text)
        self.show_toast(f"已复制{label}：{text}", "success", "copy")

    def _copy_selected_codes(self) -> None:
        selected = self._selected_items()
        if not selected:
            self.show_toast("请先选择至少一个视频", "info", "info"); return
        codes = [i.code or i.video.name for i in selected]
        self._copy_text("\n".join(codes), "选中项")

    def _focused_selected_item(self) -> Item | None:
        """Return the current focus row when it is selected, else a selected row."""

        selected = self._selected_items()
        if not selected:
            return None
        current = self.table.currentIndex()
        if current.isValid():
            mapped = self.proxy.mapToSource(current)
            if mapped.isValid() and 0 <= mapped.row() < len(self.model.items):
                item = self.model.items[mapped.row()]
                if any(item is chosen for chosen in selected):
                    return item
        return selected[0]

    def _open_location_selected(self) -> None:
        item = self._focused_selected_item()
        if item is None:
            return
        worker = RevealLocationWorker(item.video)
        worker.finished.connect(self._on_location_finished)
        self._location_workers.add(worker)
        threading.Thread(
            target=worker.run, name="subtitle-reveal-location", daemon=True
        ).start()

    def _on_location_finished(self, result) -> None:
        worker = self.sender()
        if worker is not None:
            self._location_workers.discard(worker)
        if self._closing or result is None:
            return
        self.show_toast(result.message, result.tone, result.icon)

    def _show_context_menu(self, point):
        idx = self.table.indexAt(point)
        if not idx.isValid(): return
        mapped = self.proxy.mapToSource(idx)
        if not mapped.isValid(): return
        item = self.model.items[mapped.row()]
        if item not in self._selected_items():
            self._select_only(item)
        from PySide6.QtWidgets import QMenu
        menu = QMenu(self)
        t = self.theme.tokens
        def add(text, ico, callback, enabled=True):
            act = QAction(icon(ico, t["text2"] if enabled else t["disabled_text"], 15), text, menu)
            act.setEnabled(enabled); act.triggered.connect(callback); menu.addAction(act)
            return act
        add("复制番号", "copy", lambda: self._copy_text(item.code or item.video.name, "番号"), bool(item.code))
        add("复制文件名", "copy", lambda: self._copy_text(item.video.name, "文件名"))
        add("复制规范文件名", "copy", lambda: self._copy_text(item.normalized.name if item.normalized else "未识别", "规范文件名"), bool(item.normalized))
        add("复制完整路径", "clipboard", lambda: self._copy_text(str(item.video), "完整路径"))
        if item in self._selected_items():
            # Right-clicking a row inside a multi-selection makes that row the
            # focus target without discarding the other selected rows.
            source_row = self.model.row_for_item(item)
            proxy_index = self.proxy.mapFromSource(self.model.index(source_row, 0))
            if proxy_index.isValid():
                self.table.selectionModel().setCurrentIndex(
                    proxy_index, QItemSelectionModel.SelectionFlag.NoUpdate
                )
        locate_action = add(
            "打开文件所在位置", "folderOpen", self._open_location_selected,
            bool(self._selected_items()),
        )
        locate_action.setShortcuts([QKeySequence("Ctrl+Enter"), QKeySequence("Ctrl+Return")])
        locate_action.setShortcutVisibleInContextMenu(True)
        add(
            "修改版本…", "pencil",
            lambda: self._on_rename_requested(
                "selected", force=True, initial_focus_key=path_key(item.video)
            ),
            not self.busy,
        )
        menu.addSeparator()
        add("搜索选中视频", "search", self._search_current_plain, not self.busy and bool(self._selected_items()))
        add("强制重新搜索", "refresh", self._force_current_single, not self.busy and bool(item.code))
        add("下载最佳候选", "download", lambda: self._download_targets([item], "current_best"), not self.busy and bool(item.candidates) and not is_downloaded(item))
        menu.addSeparator()
        add("恢复当前显示模式的默认列宽", "columns", self._reset_column_widths)
        menu.popup(self.table.viewport().mapToGlobal(point))

    def _view_current(self) -> None:
        if self._can_download_current() or (len(self._selected_items()) == 1 and self._selected_items()[0].candidates):
            self.subtitle.focus_first_candidate()
        else:
            self._open_location_selected()

    def focus_search(self) -> None:
        self.toolbar.focus_search()

    def _open_candidate_url(self, index: int) -> None:
        selected = self._selected_items()
        if len(selected) != 1: return
        item = selected[0]
        if 0 <= index < len(item.candidates):
            QDesktopServices.openUrl(QUrl(item.candidates[index].page_url))
            self.show_toast("已在默认浏览器打开来源页面", "info", "external")

    # --------------------------------------------------------- command palette
    def _command_list(self) -> list[Command]:
        ac = action_counts(self.model.items, self._selected_items(), self.proxy.visible_items())
        busy = self.busy
        selected = self._selected_items()
        filter_active = self.filter_key != "all" or bool(self.query.strip())
        single = selected[0] if len(selected) == 1 else None
        hidden = "（含未显示）" if filter_active else ""
        cmds = [
            Command("choose-folder", "操作", "选择文件夹", "切换视频所在目录，也可把视频或文件夹直接拖入窗口（Ctrl+O）", "folderOpen", self.choose_folder, not busy),
            Command("scan", "操作", "重新扫描", "重新读取当前导入来源并刷新规范名预览（F5）", "refresh", self.scan, not busy),
            Command("rename-selected", "操作", f"重命名选中视频（{ac.editable_selected}）", "打开批量重命名编辑器，可改版本并联动同名 SRT，确认后才执行", "pencil", lambda: self._on_rename_requested("selected"), not busy and ac.editable_selected > 0),
            Command("rename-filtered", "操作", f"重命名当前筛选结果（{ac.editable_filtered}）", "当前视图内已识别番号的视频；已规范、已有字幕行也可进入编辑", "pencil", lambda: self._on_rename_requested("filtered"), not busy and ac.editable_filtered > 0),
            Command("rename-all", "操作", f"重命名全部可处理视频（{ac.editable_all}）", "含当前未显示的记录" if filter_active else "所有已识别番号的视频，包括已规范与已跳过", "pencil", lambda: self._on_rename_requested("all"), not busy and ac.editable_all > 0),
            Command("search-filtered", "操作", f"搜索当前筛选结果（{ac.searchable_filtered}）", "普通搜索，遵守有效缓存与本地跳过", "search", lambda: self._start_search("filtered"), not busy and ac.searchable_filtered > 0),
            Command("search-selected", "操作", f"搜索选中视频（{ac.searchable_selected}）", "普通搜索选中的已识别视频", "search", lambda: self._start_search("selected_plain"), not busy and ac.searchable_selected > 0),
            Command("search-all", "操作", f"批量搜索全部（{ac.searchable_all}）", "全部已扫描结果" + hidden, "search", lambda: self._start_search("all"), not busy and ac.searchable_all > 0),
            Command("force-selected", "操作", f"强制搜索选中项（{ac.selected_codes} 个番号）", "忽略所选番号的有效缓存；同番号视频共用任务", "refresh", lambda: self._start_search("selected"), not busy and ac.selected_codes > 0),
            Command("force-all", "操作", f"强制搜索全部（{ac.searchable_all}）", "忽略全部有效缓存" + hidden, "history", lambda: self._start_search("all_forced"), not busy and ac.searchable_all > 0),
            Command("cancel", "操作", "取消当前任务", "停止调度新番号、详情页请求与自动重试", "stop", self.cancel_current, busy),
            Command("download-current", "结果", f"下载当前候选字幕（{1 if self._can_download_current() else 0}）", "右侧面板当前选中的候选", "download", self._download_current, self._can_download_current()),
            Command("download-selected", "结果", f"下载选中视频的最佳字幕（{ac.downloadable_selected}）", "只作用于明确多选的视频", "download", lambda: self._on_download_requested("selected"), not busy and ac.downloadable_selected > 0),
            Command("download-filtered", "结果", f"下载当前筛选结果的最佳字幕（{ac.downloadable_filtered}）", "只作用于当前筛选范围内", "downloadAll", lambda: self._on_download_requested("filtered"), not busy and ac.downloadable_filtered > 0),
            Command("download-all", "结果", f"下载全部最佳字幕（{ac.downloadable_all}）", "全部扫描结果" + hidden, "downloadAll", lambda: self._on_download_requested("all"), not busy and ac.downloadable_all > 0),
            Command("clear-view", "视图", "清除筛选与搜索", "回到全部视频", "listFilter", self.clear_filters_and_query, filter_active),
            Command("view-mode", "视图", "切换到紧凑模式" if self._view_mode == "compare" else "切换到重命名对比模式", "文件名合并一列 / 原始与规范并排双列", "list" if self._view_mode == "compare" else "columns", lambda: self._on_view_mode_requested("compact" if self._view_mode == "compare" else "compare"), True),
            Command("reset-columns", "视图", "恢复默认列宽", "只重置当前显示模式（紧凑/对比各自记忆）", "columns", self._reset_column_widths, True),
            Command("nav", "视图", "展开侧边栏" if self.nav_collapsed else "折叠侧边栏", "释放或显示工作空间侧栏", "panelLeftOpen" if self.nav_collapsed else "panelLeftClose", self.toggle_sidebar, True),
            Command("inspector", "视图", "显示字幕详情" if self.inspector_collapsed else "隐藏字幕详情", "固定右侧字幕候选面板", "panelRightOpen" if self.inspector_collapsed else "panelRightClose", self.toggle_inspector, True),
            Command("settings", "设置", "打开设置", "外观与显示、搜索与并发、缓存管理（Ctrl+,）", "sliders", self.open_settings, not busy),
            Command("theme", "外观", "切换为浅色主题" if self.theme.resolved == "dark" else "切换为深色主题", "深色 / 浅色 / 跟随系统", "sun" if self.theme.resolved == "dark" else "moon", self._toggle_theme_quick, True),
        ]
        return cmds

    def _toggle_theme_quick(self) -> None:
        self._on_theme_requested("light" if self.theme.resolved == "dark" else "dark")

    def open_command_palette(self) -> None:
        if self.busy_settings or self._closing:
            return
        modal = QApplication.activeModalWidget()
        # Ignore a hidden/stale top-level modal left by a closed test window.
        # Only a modal owned by this window should block its command palette.
        if modal is not None and modal.isVisible() and modal.parentWidget() is self:
            return
        if self._palette is None:
            self._palette = CommandPalette(self.theme, self)
        self._palette.open_with(self._command_list())

    @property
    def busy_settings(self) -> bool:
        return self._settings_dialog is not None or self._rename_dialog is not None

    # --------------------------------------------------------------- settings
    def open_settings(self) -> None:
        if self.busy or self._closing or self._settings_dialog is not None:
            return
        dlg = SettingsDialog(self.session, self.theme, self.prefs, self)
        self._settings_dialog = dlg
        dlg.toastRequested.connect(lambda text, tone: self.show_toast(text, tone, "info"))
        dlg.viewModeChanged.connect(lambda: (self._apply_view_mode(force=True), self._schedule_derived()))
        def finish(result):
            self._settings_dialog = None
            if result == SettingsDialog.DialogCode.Accepted:
                s = self.session.settings
                self.show_toast(f"设置已保存：缓存{'启用' if s.cache_enabled else '停用'}，未找到 {s.not_found_ttl_days} 天，已找到 {s.found_ttl_hours} 小时，最大并发 {s.max_concurrency}。", "success", "checkCircle")
            self._refresh_cache_summary()
            self._schedule_derived()
        dlg.finished.connect(finish)
        dlg.open()

    # -------------------------------------------------------------- shutdown
    def closeEvent(self, event) -> None:
        if self.busy and not self._closing:
            self._closing = True
            self.cancel_current()
            self._set_status("● 正在取消并等待进行中的请求结束，随后关闭窗口…", "warning", ["", "", "", ""])
            self.toolbar.setEnabled(False)
            event.ignore()
            return
        if self.busy and self._closing:
            event.ignore(); return
        self._save_ui_state()
        if self._poll_timer is not None: self._poll_timer.stop()
        if not self._session_closed:
            self._session_closed = True
            try: self.session.close()
            except Exception: pass
        self._cancel_drag_preview()
        try: self.app.removeEventFilter(self)
        except Exception: pass
        event.accept()
