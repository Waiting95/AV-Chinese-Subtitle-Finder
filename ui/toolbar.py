"""Title header, folder path row and the compact Studio operation toolbar."""

from __future__ import annotations

from PySide6.QtCore import QSize, QTimer, Qt, Signal
from PySide6.QtGui import QAction, QActionGroup, QFont
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QLineEdit, QMenu, QPushButton, QSizePolicy,
    QToolButton, QVBoxLayout, QWidget,
)

from .icons import brand_pixmap, icon, pixmap
from . import __version__
from .models import FILTER_DEFS, ActionCounts
from .theme_manager import THEME_OPTIONS, ThemeManager
from .widgets import ToggleSwitch


def _make_menu_button(text: str, icon_name: str, theme: ThemeManager, *, primary: bool = False) -> QPushButton:
    button = QPushButton(text + " ▾")
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    if primary:
        button.setProperty("role", "primary")
    button.setIcon(icon(icon_name, theme.tokens["accent_ink"] if primary else theme.tokens["text2"], 16))
    button.setIconSize(QSize(16, 16))
    return button


class TopHeader(QWidget):
    themeModeRequested = Signal(str)
    settingsRequested = Signal()

    def __init__(self, theme: ThemeManager, parent=None):
        super().__init__(parent)
        self.theme = theme
        self.setObjectName("topHeader")
        self.layout = QHBoxLayout(self)
        self.layout.setContentsMargins(14, 5, 10, 5)
        self.layout.setSpacing(8)
        self.logo = QLabel()
        self.logo.setFixedSize(30, 30)
        self.logo.setAccessibleName("SubtitleFinder A1 标志")
        self.layout.addWidget(self.logo)
        self.title = QLabel("SubtitleFinder")
        self.title.setObjectName("appTitle")
        self.version = QLabel(f"v{__version__}")
        self.version.setObjectName("versionPill")
        self.layout.addWidget(self.title)
        self.layout.addWidget(self.version)
        self.layout.addStretch(1)
        self.theme_btn = QPushButton("主题")
        self.theme_btn.setProperty("role", "ghost")
        self.theme_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.theme_menu = QMenu(self)
        self.theme_group = QActionGroup(self)
        self.theme_group.setExclusive(True)
        self.theme_actions: dict[str, QAction] = {}
        for key, label in THEME_OPTIONS:
            act = QAction(label, self)
            act.setCheckable(True)
            act.triggered.connect(lambda checked=False, k=key: self.themeModeRequested.emit(k))
            self.theme_group.addAction(act)
            self.theme_menu.addAction(act)
            self.theme_actions[key] = act
        self.theme_btn.setMenu(self.theme_menu)
        self.settings_btn = QPushButton("设置")
        self.settings_btn.setProperty("role", "ghost")
        self.settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.settings_btn.clicked.connect(self.settingsRequested)
        self.layout.addWidget(self.theme_btn)
        self.layout.addWidget(self.settings_btn)
        self.theme.changed.connect(self._refresh)
        self._refresh()

    def _refresh(self) -> None:
        t = self.theme.tokens
        self.logo.setPixmap(brand_pixmap(self.theme.resolved, 30))
        self.theme_btn.setIcon(icon("sun" if self.theme.resolved == "light" else "moon", t["text2"], 16))
        self.settings_btn.setIcon(icon("sliders", t["text2"], 16))
        self.theme_btn.setIconSize(QSize(16, 16)); self.settings_btn.setIconSize(QSize(16, 16))
        self.theme_btn.setToolTip("切换主题：深色 / 浅色 / 跟随系统")
        for key, act in self.theme_actions.items():
            act.setChecked(key == self.theme.mode)


class PathBar(QWidget):
    chooseFolderRequested = Signal()
    recursiveChanged = Signal(bool)
    scanRequested = Signal()

    def __init__(self, theme: ThemeManager, parent=None):
        super().__init__(parent)
        self.theme = theme
        self.setObjectName("pathBar")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 5, 12, 5)
        layout.setSpacing(8)
        self.caption = QLabel("当前目录")
        self.caption.setProperty("role", "muted")
        layout.addWidget(self.caption)
        self.folder_edit = QLineEdit()
        self.folder_edit.setPlaceholderText("选择或输入视频所在文件夹…")
        self.folder_edit.setClearButtonEnabled(False)
        self.folder_edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.folder_edit.setAccessibleName("当前视频文件夹")
        layout.addWidget(self.folder_edit, 1)
        self.choose_btn = QPushButton("选择目录")
        self.choose_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.choose_btn.clicked.connect(self.chooseFolderRequested)
        self.recursive_check = ToggleSwitch("包含子文件夹", self.theme)
        self.recursive_check.toggled.connect(self.recursiveChanged)
        self.cache_pill = QLabel("缓存：—")
        self.cache_pill.setObjectName("cacheStatePill")
        self.cache_pill.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.choose_btn)
        layout.addWidget(self.recursive_check)
        layout.addSpacing(4)
        layout.addWidget(self.cache_pill)
        self.folder_edit.returnPressed.connect(self.scanRequested)
        self.theme.changed.connect(self._refresh)
        self._refresh()

    def _refresh(self) -> None:
        t = self.theme.tokens
        self.choose_btn.setIcon(icon("folderOpen", t["text2"], 16))
        self.choose_btn.setIconSize(QSize(16, 16))
        self.cache_pill.setStyleSheet("")

    def set_cache_status(self, text: str, enabled: bool) -> None:
        self.cache_pill.setText(text)
        self.cache_pill.setProperty("enabled", "true" if enabled else "false")
        self.cache_pill.style().unpolish(self.cache_pill); self.cache_pill.style().polish(self.cache_pill)

    def set_location(self, text: str, tooltip: str = "", *, editable: bool,
                     caption: str = "当前目录") -> None:
        """Show a real editable folder or a read-only multi-source summary."""

        self.caption.setText(caption)
        self.folder_edit.blockSignals(True)
        self.folder_edit.setText(text)
        self.folder_edit.setCursorPosition(0)
        self.folder_edit.setToolTip(tooltip)
        self.folder_edit.setReadOnly(not editable)
        self.folder_edit.setAccessibleName("当前视频文件夹" if editable else "本次导入来源（只读）")
        self.folder_edit.blockSignals(False)

    def set_editing_enabled(self, enabled: bool) -> None:
        self.folder_edit.setEnabled(enabled)
        self.choose_btn.setEnabled(enabled)
        self.recursive_check.setEnabled(enabled)


class MainToolbar(QWidget):
    queryChanged = Signal(str)
    filterChanged = Signal(str)
    scanRequested = Signal()
    renameRequested = Signal(str)
    searchRequested = Signal(str)
    downloadRequested = Signal(str)
    cancelRequested = Signal()
    inspectorToggleRequested = Signal()
    viewModeRequested = Signal(str)

    def __init__(self, theme: ThemeManager, parent=None):
        super().__init__(parent)
        self.theme = theme
        self.setObjectName("mainToolbar")
        self._compact = False
        self._busy = False
        self._operation = ""
        self._counts: ActionCounts | None = None
        self._filter_active = False
        self._can_download_current = False
        self._inspector_visible = True
        self._build_actions()
        self._build_ui()

    # Actions are shared between the visible menus and the overflow menu, so
    # scope labels and enabled states can never diverge between entry points.
    def _action(self, text: str, icon_name: str = "") -> QAction:
        act = QAction(text, self)
        if icon_name:
            act.setIcon(icon(icon_name, self.theme.tokens["text2"], 15))
        return act

    def _build_actions(self) -> None:
        self.act_scan = self._action("重新扫描（F5）", "refresh")
        self.act_search_filtered = self._action("搜索当前筛选结果", "search")
        self.act_search_selected = self._action("搜索选中视频", "search")
        self.act_search_all = self._action("批量搜索全部", "search")
        self.act_force_selected = self._action("强制搜索选中项", "refresh")
        self.act_force_all = self._action("强制搜索全部", "history")
        self.act_rename_selected = self._action("重命名选中视频", "pencil")
        self.act_rename_filtered = self._action("重命名当前筛选结果", "pencil")
        self.act_rename_all = self._action("重命名全部可处理视频", "pencil")
        self.act_download_current = self._action("下载当前候选字幕", "download")
        self.act_download_selected = self._action("下载选中视频的最佳字幕", "download")
        self.act_download_filtered = self._action("下载当前筛选结果的最佳字幕", "downloadAll")
        self.act_download_all = self._action("下载全部最佳字幕", "downloadAll")
        self.act_scan.triggered.connect(self.scanRequested)
        self.act_search_filtered.triggered.connect(lambda: self.searchRequested.emit("filtered"))
        self.act_search_selected.triggered.connect(lambda: self.searchRequested.emit("selected_plain"))
        self.act_search_all.triggered.connect(lambda: self.searchRequested.emit("all"))
        self.act_force_selected.triggered.connect(lambda: self.searchRequested.emit("selected"))
        self.act_force_all.triggered.connect(lambda: self.searchRequested.emit("all_forced"))
        self.act_rename_selected.triggered.connect(lambda: self.renameRequested.emit("selected"))
        self.act_rename_filtered.triggered.connect(lambda: self.renameRequested.emit("filtered"))
        self.act_rename_all.triggered.connect(lambda: self.renameRequested.emit("all"))
        self.act_download_current.triggered.connect(lambda: self.downloadRequested.emit("current"))
        self.act_download_selected.triggered.connect(lambda: self.downloadRequested.emit("selected"))
        self.act_download_filtered.triggered.connect(lambda: self.downloadRequested.emit("filtered"))
        self.act_download_all.triggered.connect(lambda: self.downloadRequested.emit("all"))

    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(14, 7, 14, 7)
        root.setSpacing(8)
        # Search box with a real leading SVG icon inside QLineEdit.
        self.search_edit = QLineEdit()
        self.search_edit.setObjectName("searchEdit")
        self.search_edit.setPlaceholderText("搜索番号、文件名或状态…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setAccessibleName("搜索文件名或番号")
        self.search_edit.setMinimumWidth(155)
        self.search_edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.search_leading = self.search_edit.addAction(icon("search", self.theme.tokens["text3"], 16), QLineEdit.ActionPosition.LeadingPosition)
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(110)
        self._search_timer.timeout.connect(lambda: self.queryChanged.emit(self.search_edit.text()))
        self.search_edit.textChanged.connect(lambda _text: self._search_timer.start())
        self.search_edit.returnPressed.connect(lambda: self._search_timer.stop() or self.queryChanged.emit(self.search_edit.text()))
        root.addWidget(self.search_edit, 1)

        self.filter_btn = QPushButton("筛选 ▾")
        self.filter_btn.setIcon(icon("filter", self.theme.tokens["text2"], 16))
        self.filter_btn.setIconSize(QSize(16, 16))
        self.filter_menu = QMenu(self)
        self.filter_group = QActionGroup(self)
        self.filter_group.setExclusive(True)
        self.filter_actions: dict[str, QAction] = {}
        for key, text, _ico in FILTER_DEFS:
            act = QAction(text, self)
            act.setCheckable(True)
            act.triggered.connect(lambda checked=False, k=key: self.filterChanged.emit(k))
            self.filter_group.addAction(act); self.filter_menu.addAction(act)
            self.filter_actions[key] = act
        self.filter_menu.addSeparator()
        self.act_clear_filters = QAction("清除筛选与搜索", self)
        self.act_clear_filters.triggered.connect(lambda: self.filterChanged.emit("__clear__"))
        self.filter_menu.addAction(self.act_clear_filters)
        self.filter_btn.setMenu(self.filter_menu)
        root.addWidget(self.filter_btn)

        self.view_buttons: dict[str, QPushButton] = {}
        for key, text, ico_name in (("compact", "紧凑", "list"), ("compare", "对比", "columns")):
            b = QPushButton(text)
            b.setProperty("role", "segment")
            b.setCheckable(True)
            b.setIcon(icon(ico_name, self.theme.tokens["text2"], 16))
            b.setIconSize(QSize(16, 16))
            b.setToolTip("文件名紧凑显示：需要重命名的行以双行显示原始 → 规范" if key == "compact" else "原始文件名 / 规范文件名并排双列对比")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda checked=False, k=key: self.viewModeRequested.emit(k))
            self.view_buttons[key] = b
            root.addWidget(b)
        self.view_group = QActionGroup(self); self.view_group.setExclusive(True)

        self.scan_btn = QPushButton("扫描"); self.scan_btn.setIcon(icon("refresh", self.theme.tokens["text2"], 16))
        self.scan_btn.setIconSize(QSize(16, 16)); self.scan_btn.setMenu(self._menu([self.act_scan]))
        root.addWidget(self.scan_btn)

        self.rename_btn = _make_menu_button("重命名", "pencil", self.theme)
        self.rename_btn.setMenu(self._menu([self.act_rename_selected, self.act_rename_filtered, self.act_rename_all]))
        root.addWidget(self.rename_btn)

        self.search_btn = _make_menu_button("批量搜索", "search", self.theme, primary=True)
        self.search_btn.setToolTip("选择搜索范围；缓存、去重与全局限速沿用 v1.2.1")
        self.search_btn.setMenu(self._menu([
            self.act_search_filtered, self.act_search_selected, self.act_search_all,
            None, self.act_force_selected, self.act_force_all,
        ]))
        root.addWidget(self.search_btn)

        self.download_btn = _make_menu_button("下载", "download", self.theme)
        self.download_btn.setMenu(self._menu([
            self.act_download_current, self.act_download_selected, self.act_download_filtered, self.act_download_all,
        ]))
        root.addWidget(self.download_btn)

        self.more_btn = QPushButton("更多 ▾")
        self.more_btn.setIconSize(QSize(16, 16))
        self.more_btn.setMenu(self._build_more_menu())
        root.addWidget(self.more_btn)

        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.setProperty("role", "dangerOutline")
        self.cancel_btn.setIcon(icon("stop", self.theme.tokens["error"], 16))
        self.cancel_btn.setIconSize(QSize(16, 16))
        self.cancel_btn.clicked.connect(self.cancelRequested)
        self.cancel_btn.hide()
        root.addWidget(self.cancel_btn)

        self.inspector_btn = QToolButton()
        self.inspector_btn.setProperty("role", "iconButton")
        self.inspector_btn.setToolTip("显示或隐藏字幕详情")
        self.inspector_btn.setAccessibleName("显示或隐藏字幕详情")
        self.inspector_btn.setIconSize(QSize(16, 16))
        self.inspector_btn.setFixedSize(36, 34)
        self.inspector_btn.clicked.connect(self.inspectorToggleRequested)
        root.addWidget(self.inspector_btn)
        self.theme.changed.connect(self._refresh_icons)
        self._refresh_icons()
        self._apply_compact_visibility()

    def _menu(self, actions: list[QAction | None]) -> QMenu:
        menu = QMenu(self)
        for act in actions:
            if act is None:
                menu.addSeparator()
            else:
                menu.addAction(act)
        return menu

    def _build_more_menu(self) -> QMenu:
        menu = QMenu(self)
        menu.addAction(self.act_scan)
        menu.addSeparator()
        for act in (self.act_rename_selected, self.act_rename_filtered, self.act_rename_all):
            menu.addAction(act)
        menu.addSeparator()
        for act in (self.act_search_filtered, self.act_search_selected, self.act_search_all,
                    self.act_force_selected, self.act_force_all):
            menu.addAction(act)
        menu.addSeparator()
        for act in (self.act_download_current, self.act_download_selected,
                    self.act_download_filtered, self.act_download_all):
            menu.addAction(act)
        return menu

    def _refresh_icons(self) -> None:
        t = self.theme.tokens
        self.search_leading.setIcon(icon("search", t["text3"], 16))
        self.filter_btn.setIcon(icon("filter", t["text2"], 16))
        self.scan_btn.setIcon(icon("refresh", t["text2"], 16))
        self.rename_btn.setIcon(icon("pencil", t["text2"], 16))
        self.search_btn.setIcon(icon("search", t["accent_ink"], 16))
        self.download_btn.setIcon(icon("download", t["text2"], 16))
        self.more_btn.setIcon(icon("more", t["text2"], 16))
        self.cancel_btn.setIcon(icon("stop", t["error"], 16))
        self.inspector_btn.setIcon(icon("panelRightClose" if self._inspector_visible else "panelRightOpen", t["text2"], 16))
        for key, ico_name in (("compact", "list"), ("compare", "columns")):
            b = self.view_buttons[key]
            b.setIcon(icon(ico_name, t["accent_text"] if b.isChecked() else t["text2"], 16))
        action_icons = {
            self.act_scan: "refresh", self.act_search_filtered: "search", self.act_search_selected: "search",
            self.act_search_all: "search", self.act_force_selected: "refresh", self.act_force_all: "history",
            self.act_rename_selected: "pencil", self.act_rename_filtered: "pencil", self.act_rename_all: "pencil",
            self.act_download_current: "download", self.act_download_selected: "download",
            self.act_download_filtered: "downloadAll", self.act_download_all: "downloadAll",
        }
        for act, name in action_icons.items():
            act.setIcon(icon(name, t["text2"] if act.isEnabled() else t["disabled_text"], 15))
        self._update_filter_actions()
        self._update_action_states()

    def _update_filter_actions(self) -> None:
        self._update_filter_labels_only()

    def _update_filter_labels_only(self) -> None:
        # counts may be absent before the first scan; keep useful labels.
        if not hasattr(self, "_filter_counts"):
            self._filter_counts = {}
        for key, text, _ico in FILTER_DEFS:
            count = self._filter_counts.get(key)
            self.filter_actions[key].setText(text if count is None else f"{text}（{count}）")

    def set_filter_counts(self, counts: dict[str, int]) -> None:
        self._filter_counts = dict(counts)
        self._update_filter_labels_only()

    def set_current_filter(self, key: str) -> None:
        for k, act in self.filter_actions.items():
            act.setChecked(k == key)
        self._filter_active = key != "all"
        self._update_action_states()

    def set_view_mode(self, mode: str) -> None:
        for key, button in self.view_buttons.items():
            button.blockSignals(True); button.setChecked(key == mode); button.blockSignals(False)
        for key, ico_name in (("compact", "list"), ("compare", "columns")):
            b = self.view_buttons[key]
            b.setIcon(icon(ico_name, self.theme.tokens["accent_text"] if b.isChecked() else self.theme.tokens["text2"], 16))

    def set_filter_active(self, active: bool) -> None:
        self._filter_active = active
        self._update_action_states()

    def _set_enabled(self, act: QAction, enabled: bool) -> None:
        act.setEnabled(bool(enabled))

    def update_actions(self, counts: ActionCounts, *, busy: bool, operation: str, can_download_current: bool) -> None:
        self._counts = counts
        self._busy = busy
        self._operation = operation
        self._can_download_current = can_download_current
        self._update_action_states()

    def _update_action_states(self) -> None:
        c = self._counts
        if c is None:
            return
        busy = self._busy
        fa = self._filter_active
        hidden = "（含当前未显示）" if fa else ""
        self.act_search_filtered.setText(f"搜索当前筛选结果（{c.searchable_filtered}）")
        self.act_search_selected.setText(f"搜索选中视频（{c.searchable_selected}）")
        self.act_search_all.setText(f"批量搜索全部（{c.searchable_all}）{hidden}")
        self.act_force_selected.setText(f"强制搜索选中项（{c.selected_codes} 个番号）")
        self.act_force_all.setText(f"强制搜索全部（{c.searchable_all}）{hidden}")
        self.act_rename_selected.setText(f"重命名选中视频（{c.editable_selected}）")
        self.act_rename_filtered.setText(f"重命名当前筛选结果（{c.editable_filtered}）")
        self.act_rename_all.setText(f"重命名全部可处理视频（{c.editable_all}）{hidden}")
        self.act_download_current.setText(f"下载当前候选字幕（{1 if self._can_download_current else 0}）")
        self.act_download_selected.setText(f"下载选中视频的最佳字幕（{c.downloadable_selected}）")
        self.act_download_filtered.setText(f"下载当前筛选结果的最佳字幕（{c.downloadable_filtered}）")
        self.act_download_all.setText(f"下载全部最佳字幕（{c.downloadable_all}）{hidden}")
        self._set_enabled(self.act_scan, not busy)
        self._set_enabled(self.act_search_filtered, not busy and c.searchable_filtered > 0)
        self._set_enabled(self.act_search_selected, not busy and c.searchable_selected > 0)
        self._set_enabled(self.act_search_all, not busy and c.searchable_all > 0)
        self._set_enabled(self.act_force_selected, not busy and c.selected_codes > 0 and c.searchable_selected > 0)
        self._set_enabled(self.act_force_all, not busy and c.searchable_all > 0)
        self._set_enabled(self.act_rename_selected, not busy and c.editable_selected > 0)
        self._set_enabled(self.act_rename_filtered, not busy and c.editable_filtered > 0)
        self._set_enabled(self.act_rename_all, not busy and c.editable_all > 0)
        self._set_enabled(self.act_download_current, not busy and self._can_download_current)
        self._set_enabled(self.act_download_selected, not busy and c.downloadable_selected > 0)
        self._set_enabled(self.act_download_filtered, not busy and c.downloadable_filtered > 0)
        self._set_enabled(self.act_download_all, not busy and c.downloadable_all > 0)
        self.search_btn.setEnabled(not busy)
        self.rename_btn.setEnabled(not busy)
        self.download_btn.setEnabled(not busy)
        self.scan_btn.setEnabled(not busy)
        self.more_btn.setEnabled(True)
        self.filter_btn.setEnabled(True)
        self.cancel_btn.setVisible(bool(busy))
        self.cancel_btn.setEnabled(bool(busy))
        self.cancel_btn.setToolTip({"search": "取消搜索：停止调度、详情页请求和自动重试",
                                    "download": "下载完成后取消后续项目",
                                    "rename": "在下一个文件前停止重命名",
                                    "scan": "忽略本次扫描结果（进行中的目录调用结束后）",
                                    "import": "取消导入：保留当前列表和原有结果",
                                    "refresh": "取消当前搜索"}.get(self._operation, "取消当前任务"))
        if busy:
            self.search_btn.setToolTip("任务运行中，搜索操作暂停")
            self.rename_btn.setToolTip("任务运行中，重命名暂不可用")
            self.download_btn.setToolTip("任务运行中，下载暂不可用")
            self.scan_btn.setToolTip("任务运行中，扫描暂不可用")
        else:
            self.search_btn.setToolTip("选择搜索范围；缓存、去重与全局限速沿用 v1.2.1")
            self.rename_btn.setToolTip("选择范围并预览新名称；确认前不会改动文件")
            self.download_btn.setToolTip("选择下载范围；不会覆盖已有同名字幕")
            self.scan_btn.setToolTip("重新扫描当前文件夹（F5）")
        self.act_clear_filters.setEnabled(True)

    def set_compact(self, compact: bool) -> None:
        if self._compact == bool(compact):
            return
        self._compact = bool(compact)
        self._apply_compact_visibility()

    def _apply_compact_visibility(self) -> None:
        # On narrow layouts secondary actions live in the overflow menu; search,
        # filter, the primary batch search and cancel remain one click away.
        for button in (self.scan_btn, self.rename_btn, self.download_btn):
            button.setVisible(not self._compact)
        self.more_btn.setVisible(self._compact)

    def set_inspector_visible(self, visible: bool) -> None:
        self._inspector_visible = bool(visible)
        self.inspector_btn.setIcon(icon("panelRightClose" if visible else "panelRightOpen", self.theme.tokens["text2"], 16))
        self.inspector_btn.setToolTip("隐藏字幕详情" if visible else "显示字幕详情")
        self.inspector_btn.setAccessibleName("隐藏字幕详情" if visible else "显示字幕详情")

    def focus_search(self) -> None:
        self.search_edit.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.search_edit.selectAll()

    def set_query_text(self, text: str) -> None:
        if self.search_edit.text() == text:
            return
        self.search_edit.blockSignals(True)
        self.search_edit.setText(text)
        self.search_edit.blockSignals(False)
        self._search_timer.stop()
        self.queryChanged.emit(text)

    def clear_filters(self) -> None:
        self._filter_active = False
        self.filter_actions["all"].setChecked(True)
        self._update_action_states()
