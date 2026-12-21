"""Native dialogs: safe rename preview, settings, confirmations and Ctrl K."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sys

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QKeySequence
from PySide6.QtWidgets import (
    QButtonGroup, QCheckBox, QComboBox, QDialog, QFrame, QGridLayout, QHBoxLayout,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QPushButton, QRadioButton,
    QProgressBar, QScrollArea, QSizePolicy, QSpinBox, QStackedWidget, QToolButton, QVBoxLayout,
    QWidget,
)

from settings import DEFAULT_SETTINGS, SearchSettings, SettingsError, parse_settings_fields
from subtitle_finder import format_bytes

from .icons import brand_pixmap, icon, pixmap
from . import __version__
from .theme_manager import DENSITIES, THEME_OPTIONS, ThemeManager
from .widgets import clear_layout


class PaletteInput(QLineEdit):
    moveUp = Signal(); moveDown = Signal(); activate = Signal(); escape = Signal()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Down:
            self.moveDown.emit(); event.accept(); return
        if event.key() == Qt.Key.Key_Up:
            self.moveUp.emit(); event.accept(); return
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.activate.emit(); event.accept(); return
        if event.key() == Qt.Key.Key_Escape:
            self.escape.emit(); event.accept(); return
        super().keyPressEvent(event)


@dataclass
class Command:
    id: str
    group: str
    title: str
    description: str
    icon_name: str
    callback: object
    enabled: bool = True


class CommandPalette(QDialog):
    """Ctrl K command palette; commands and enablement are supplied by the window."""

    def __init__(self, theme: ThemeManager, parent=None):
        super().__init__(parent)
        self.theme = theme
        self._commands: list[Command] = []
        self._visible: list[Command] = []
        self._selected = -1
        self.setObjectName("commandPalette")
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setModal(True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedWidth(680)
        outer = QVBoxLayout(self); outer.setContentsMargins(10, 10, 10, 10)
        self.card = QFrame(); self.card.setObjectName("paletteCard")
        outer.addWidget(self.card)
        root = QVBoxLayout(self.card); root.setContentsMargins(0, 0, 0, 0); root.setSpacing(0)
        top = QWidget(); hl = QHBoxLayout(top); hl.setContentsMargins(14, 0, 14, 0); hl.setSpacing(8)
        self.search_icon = QLabel(); self.search_icon.setPixmap(pixmap("search", theme.tokens["text3"], 19))
        self.input = PaletteInput(); self.input.setObjectName("paletteInput"); self.input.setPlaceholderText("搜索操作命令…")
        self.input.setAccessibleName("搜索操作命令")
        self.esc_hint = QLabel("Esc"); self.esc_hint.setObjectName("paletteShortcut")
        self.esc_hint.setStyleSheet(f"border: 1px solid {theme.tokens['border']}; border-radius: 4px; padding: 3px 5px;")
        hl.addWidget(self.search_icon); hl.addWidget(self.input, 1); hl.addWidget(self.esc_hint)
        root.addWidget(top)
        self.list = QListWidget(); self.list.setObjectName("paletteList"); self.list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.list.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.list.setFixedHeight(360)
        root.addWidget(self.list)
        self.footer = QLabel("↑ ↓ 选择 · Enter 运行 · Esc 关闭        Studio · Ctrl K")
        self.footer.setObjectName("paletteFooter"); root.addWidget(self.footer)
        self.input.textChanged.connect(self._filter)
        self.input.moveUp.connect(lambda: self._move(-1)); self.input.moveDown.connect(lambda: self._move(1))
        self.input.activate.connect(self._activate); self.input.escape.connect(self.reject)
        self.list.itemClicked.connect(self._clicked_item)
        self.theme.changed.connect(self._theme_changed)

    def _theme_changed(self) -> None:
        self.search_icon.setPixmap(pixmap("search", self.theme.tokens["text3"], 19))
        self.esc_hint.setStyleSheet(f"border: 1px solid {self.theme.tokens['border']}; border-radius: 4px; padding: 3px 5px;")
        self._render()

    def open_with(self, commands: list[Command]) -> None:
        self._commands = commands
        self.input.blockSignals(True); self.input.clear(); self.input.blockSignals(False)
        self._visible = []
        self._selected = -1
        self._filter("")
        parent = self.parentWidget()
        self.adjustSize()
        if parent is not None:
            center = parent.geometry().center()
            self.move(center.x() - self.width() // 2, max(parent.frameGeometry().top() + 72, center.y() - self.height() // 2))
        self.show(); self.raise_(); self.activateWindow()
        self.input.setFocus(Qt.FocusReason.ShortcutFocusReason)

    def _filter(self, text: str) -> None:
        q = text.strip().casefold()
        self._visible = [c for c in self._commands if not q or q in f"{c.title} {c.description} {c.group}".casefold()]
        self._render()

    def _render(self) -> None:
        self.list.clear()
        last_group = ""
        first_enabled = -1
        for i, cmd in enumerate(self._visible):
            if cmd.group != last_group:
                head = QListWidgetItem()
                head.setFlags(Qt.ItemFlag.NoItemFlags)
                lab = QLabel(cmd.group); lab.setObjectName("paletteGroup")
                lab.ensurePolished()
                self.list.addItem(head); self.list.setItemWidget(head, lab)
                # QListWidget::item padding consumes part of the item geometry;
                # leave enough room for the styled group caption above its rows.
                head.setSizeHint(QSize(100, max(42, lab.sizeHint().height() + 16)))
                last_group = cmd.group
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, i)
            item.setFlags(Qt.ItemFlag.ItemIsEnabled | (Qt.ItemFlag.ItemIsSelectable if cmd.enabled else Qt.ItemFlag.NoItemFlags))
            row = QWidget(); hl = QHBoxLayout(row); hl.setContentsMargins(10, 5, 10, 5); hl.setSpacing(10)
            ico = QLabel(); ico.setPixmap(pixmap(cmd.icon_name, self.theme.tokens["accent_text"] if cmd.enabled else self.theme.tokens["disabled_text"], 17))
            ico.setFixedWidth(20)
            copy = QVBoxLayout(); copy.setContentsMargins(0, 0, 0, 0); copy.setSpacing(0)
            title = QLabel(cmd.title); title.setStyleSheet(f"color: {self.theme.tokens['text'] if cmd.enabled else self.theme.tokens['disabled_text']}; font-weight: 600;")
            desc = QLabel(cmd.description); desc.setObjectName("inspMuted"); desc.setWordWrap(False)
            copy.addWidget(title); copy.addWidget(desc)
            shortcut = QLabel("↵" if cmd.enabled else "不可用"); shortcut.setObjectName("paletteShortcut")
            hl.addWidget(ico); hl.addLayout(copy, 1); hl.addWidget(shortcut)
            for label in (title, desc, shortcut):
                label.ensurePolished()
            row.ensurePolished()
            row.setMinimumHeight(max(54, title.sizeHint().height() + desc.sizeHint().height() + 16))
            row.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self.list.addItem(item); self.list.setItemWidget(item, row); row.adjustSize()
            item.setSizeHint(QSize(100, row.minimumHeight()))
            if cmd.enabled and first_enabled < 0:
                first_enabled = self.list.count() - 1
        if not self._visible:
            item = QListWidgetItem("没有找到匹配的命令。试试“搜索”“下载”“主题”或“折叠”。")
            item.setFlags(Qt.ItemFlag.NoItemFlags); self.list.addItem(item)
        rows_height = sum(self.list.sizeHintForRow(i) for i in range(self.list.count()))
        self.list.setFixedHeight(max(160, min(380, rows_height + 4)))
        self._selected = first_enabled
        if first_enabled >= 0:
            self.list.setCurrentRow(first_enabled)
        self.adjustSize()

    def _command_row(self, list_row: int) -> Command | None:
        item = self.list.item(list_row)
        if item is None:
            return None
        idx = item.data(Qt.ItemDataRole.UserRole)
        if idx is None or not (0 <= idx < len(self._visible)):
            return None
        return self._visible[int(idx)]

    def _enabled_rows(self) -> list[int]:
        rows = []
        for row in range(self.list.count()):
            cmd = self._command_row(row)
            if cmd is not None and cmd.enabled:
                rows.append(row)
        return rows

    def _move(self, step: int) -> None:
        rows = self._enabled_rows()
        if not rows:
            return
        try:
            i = rows.index(self.list.currentRow())
        except ValueError:
            i = -1
        i = (i + step) % len(rows)
        self.list.setCurrentRow(rows[i]); self._selected = rows[i]
        self.list.scrollToItem(self.list.item(rows[i]))

    def _activate(self) -> None:
        cmd = self._command_row(self.list.currentRow())
        if cmd is not None and cmd.enabled:
            self.accept(); self._run(cmd)

    def _clicked_item(self, item: QListWidgetItem) -> None:
        cmd = self._command_row(self.list.row(item))
        if cmd is not None and cmd.enabled:
            self.accept(); self._run(cmd)

    def _run(self, cmd: Command) -> None:
        # Execute after the dialog has closed and control returned to the window.
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, cmd.callback)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.reject(); return
        super().keyPressEvent(event)


class ConfirmDialog(QDialog):
    """Danger confirmation; safe default focus on Cancel."""

    def __init__(self, theme: ThemeManager, title: str, lead: str, confirm_text: str, detail: str = "", parent=None):
        super().__init__(parent)
        self.theme = theme
        self.setObjectName("confirmDialog")
        self.setWindowTitle("确认操作")
        self.setModal(True)
        self.setMinimumWidth(480)
        root = QVBoxLayout(self); root.setContentsMargins(20, 18, 20, 16); root.setSpacing(10)
        head = QHBoxLayout(); head.setSpacing(10)
        ico = QLabel(); ico.setPixmap(pixmap("alertTriangle", theme.tokens["error"], 22)); head.addWidget(ico)
        title_lab = QLabel(title); title_lab.setObjectName("dialogTitle"); head.addWidget(title_lab, 1)
        root.addLayout(head)
        lead_lab = QLabel(lead); lead_lab.setObjectName("dialogSubtitle"); lead_lab.setWordWrap(True); root.addWidget(lead_lab)
        if detail:
            detail_lab = QLabel(detail); detail_lab.setObjectName("settingsSummary"); detail_lab.setWordWrap(True); root.addWidget(detail_lab)
        note = QLabel("只影响搜索缓存，不会删除或修改任何视频、字幕、设置或用户文件。"); note.setObjectName("inspMuted"); note.setWordWrap(True); root.addWidget(note)
        buttons = QHBoxLayout(); buttons.addStretch(1)
        cancel = QPushButton("取消，不清除"); cancel.clicked.connect(self.reject); cancel.setDefault(True); cancel.setAutoDefault(True)
        ok = QPushButton(confirm_text); ok.setProperty("role", "dangerOutline"); ok.clicked.connect(self.accept); ok.setAutoDefault(False)
        buttons.addWidget(cancel); buttons.addWidget(ok); root.addLayout(buttons)
        self._cancel = cancel
        self.setTabOrder(cancel, ok)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._cancel.setFocus(Qt.FocusReason.OtherFocusReason)


class RenameDialog(QDialog):
    """Preview every pending basename change; Cancel is the default button."""

    def __init__(self, theme: ThemeManager, targets: list, considered: list, scope_label: str,
                 filter_active: bool, hidden_all: int = 0, parent=None):
        super().__init__(parent)
        self.theme = theme
        self.targets = list(targets)
        self.setObjectName("renameDialog")
        self.setWindowTitle("确认重命名")
        self.setModal(True)
        self.resize(900, 660)
        root = QVBoxLayout(self); root.setContentsMargins(22, 17, 22, 14); root.setSpacing(9)
        head = QHBoxLayout(); head.setSpacing(10)
        ico = QLabel(); ico.setPixmap(pixmap("pencil", theme.tokens["accent_text"], 22)); head.addWidget(ico)
        titles = QVBoxLayout(); titles.setSpacing(0)
        t = QLabel(f"确认重命名 {len(self.targets)} 个视频？"); t.setObjectName("dialogTitle"); titles.addWidget(t)
        st = QLabel("请逐项核对原始文件名与规范文件名；只有明确确认后才会执行。"); st.setObjectName("dialogSubtitle"); st.setWordWrap(True); titles.addWidget(st)
        head.addLayout(titles, 1); root.addLayout(head)
        conflicts = sum(1 for i in considered if (i.normalize_status or "").startswith("冲突"))
        skipped = max(0, len(considered) - len(self.targets))
        stats = QHBoxLayout(); stats.setSpacing(8)
        for caption, value, color in (("将重命名", str(len(self.targets)), "accent_text"), ("冲突，保持原样", str(conflicts), "warning"), ("此范围不处理", str(skipped), "text2")):
            box = QFrame(); box.setObjectName("cacheMetricBox"); bl = QVBoxLayout(box); bl.setContentsMargins(11, 7, 11, 8); bl.setSpacing(0)
            cap = QLabel(caption); cap.setObjectName("cacheMetricLabel"); val = QLabel(value); val.setObjectName("cacheBigValue"); val.setStyleSheet(f"color: {theme.color(color)};")
            bl.addWidget(cap); bl.addWidget(val); stats.addWidget(box, 1)
        root.addLayout(stats)
        scope_text = f"操作范围：{scope_label}（{len(considered)} 个视频）"
        if filter_active and scope_label.startswith("全部"):
            scope_text += f" · 包含当前未显示的 {hidden_all} 个视频"
        scope = QLabel(scope_text); scope.setObjectName("inspMuted"); scope.setWordWrap(True); root.addWidget(scope)
        table = QListWidget(); table.setObjectName("renameList"); table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        table.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        show = self.targets[:500]
        for i, item in enumerate(show, 1):
            text = f"{i:02d}    原始：{item.video.name}    →    规范：{item.normalized.name if item.normalized else '?'}"
            li = QListWidgetItem(text); li.setToolTip(f"{item.video}\n→ {item.normalized}")
            table.addItem(li)
        table.setMinimumHeight(190)
        root.addWidget(table, 1)
        if len(self.targets) > len(show):
            more = QLabel(f"共 {len(self.targets)} 项，这里预览前 {len(show)} 项；确认后全部 {len(self.targets)} 项都会处理。"); more.setObjectName("inspMuted"); root.addWidget(more)
        notes = QLabel("安全保证：只重命名状态为“可重命名”的视频；不覆盖任何已有文件；不改动、不删除、不重命名已有 .srt；冲突和未识别项保持原样。完成后自动重新扫描列表。")
        notes.setObjectName("settingsSummary"); notes.setWordWrap(True); root.addWidget(notes)
        buttons = QHBoxLayout(); buttons.addStretch(1)
        btn_cancel = QPushButton("取消，保持原样"); btn_cancel.clicked.connect(self.reject); btn_cancel.setDefault(True); btn_cancel.setAutoDefault(True)
        btn_ok = QPushButton(f"重命名 {len(self.targets)} 个视频"); btn_ok.setProperty("role", "primary"); btn_ok.clicked.connect(self.accept); btn_ok.setAutoDefault(False)
        buttons.addWidget(btn_cancel); buttons.addWidget(btn_ok); root.addLayout(buttons)
        self._cancel = btn_cancel
        self.setTabOrder(btn_cancel, btn_ok)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._cancel.setFocus(Qt.FocusReason.OtherFocusReason)


def _section_title(title: str, subtitle: str) -> tuple[QWidget, QVBoxLayout]:
    box = QWidget(); layout = QVBoxLayout(box); layout.setContentsMargins(0, 0, 0, 4); layout.setSpacing(3)
    t = QLabel(title); t.setObjectName("dialogTitle"); s = QLabel(subtitle); s.setObjectName("dialogSubtitle"); s.setWordWrap(True)
    layout.addWidget(t); layout.addWidget(s)
    return box, layout


class SettingsDialog(QDialog):
    """Theme + density (live, remembered) and search/cache settings (saved on Save)."""

    viewModeChanged = Signal()
    toastRequested = Signal(str, str)

    def __init__(self, session, theme: ThemeManager, prefs, parent=None):
        super().__init__(parent)
        self.session = session
        self.theme = theme
        self.prefs = prefs
        self.setObjectName("settingsDialog")
        self.setWindowTitle("设置")
        self.setModal(True)
        self.resize(860, 610)
        root = QVBoxLayout(self); root.setContentsMargins(18, 14, 18, 14); root.setSpacing(10)
        body = QHBoxLayout(); body.setSpacing(14)
        self.nav = QListWidget(); self.nav.setObjectName("settingsNav"); self.nav.setFixedWidth(154)
        self.nav.setFocusPolicy(Qt.FocusPolicy.NoFocus); self.nav.setStyleSheet("QListWidget#settingsNav { background: transparent; border: 0; outline: 0; } QListWidget#settingsNav::item { padding: 9px 10px; border-radius: 6px; color: " + theme.tokens["text2"] + "; } QListWidget#settingsNav::item:selected { background: " + theme.tokens["bg_selected"] + "; color: " + theme.tokens["text"] + "; }")
        self.stack = QStackedWidget(); self.stack.setObjectName("settingsStack")
        self._nav_index: dict[str, int] = {}
        self._build_pages()
        body.addWidget(self.nav); body.addWidget(self.stack, 1)
        root.addLayout(body, 1)
        footer = QHBoxLayout(); footer.setSpacing(8)
        self.restore_btn = QPushButton("恢复默认设置"); self.restore_btn.clicked.connect(self._restore_search_defaults)
        self.restore_btn.setToolTip("恢复搜索与缓存字段的默认值；外观设置在“外观与显示”中单独选择")
        footer.addWidget(self.restore_btn); footer.addStretch(1)
        cancel = QPushButton("取消"); cancel.clicked.connect(self.reject); cancel.setObjectName("settingsCancel")
        self.save_btn = QPushButton("保存"); self.save_btn.setProperty("role", "primary"); self.save_btn.clicked.connect(self._save)
        footer.addWidget(cancel); footer.addWidget(self.save_btn); root.addLayout(footer)
        self.nav.currentRowChanged.connect(self.stack.setCurrentIndex)
        self.nav.setCurrentRow(0)
        self._load_search_fields()
        self._refresh_cache()
        self.theme.changed.connect(self._theme_refresh_inline)

    def _theme_refresh_inline(self) -> None:
        t = self.theme.tokens
        self.nav.setStyleSheet("QListWidget#settingsNav { background: transparent; border: 0; outline: 0; } QListWidget#settingsNav::item { padding: 9px 10px; border-radius: 6px; color: " + t["text2"] + "; } QListWidget#settingsNav::item:selected { background: " + t["bg_selected"] + "; color: " + t["text"] + "; }")
        if hasattr(self, "about_logo"):
            self.about_logo.setPixmap(brand_pixmap(self.theme.resolved, 96))

    def _page(self, title: str, subtitle: str) -> tuple[QWidget, QVBoxLayout]:
        page = QWidget(); lay = QVBoxLayout(page); lay.setContentsMargins(8, 0, 4, 0); lay.setSpacing(10)
        head, h = _section_title(title, subtitle); lay.addWidget(head)
        return page, lay

    def _build_pages(self) -> None:
        t = self.theme.tokens
        # 0 General
        page, lay = self._page("常规设置", "界面偏好与搜索业务设置分开保存；升级不会破坏已有缓存或 settings.json。")
        self.autoscan = QCheckBox("启动时自动扫描上次文件夹")
        self.autoscan.setChecked(self.prefs.get_bool("startup/auto_scan", False))
        self.autoscan.toggled.connect(lambda checked: self.prefs.set("startup/auto_scan", bool(checked)))
        lay.addWidget(self.autoscan)
        info = QLabel("软件会记住上次扫描的文件夹与“包含子文件夹”。主题、显示密度、面板宽度、窗口位置和列宽保存在单独的 ui-v2.ini 中；搜索缓存设置仍由原来的 settings.json 与 cache.db 管理。")
        info.setObjectName("settingsSummary"); info.setWordWrap(True); lay.addWidget(info)
        general_btns = QHBoxLayout()
        btn_reset_ui = QPushButton("恢复界面偏好默认值")
        btn_reset_ui.clicked.connect(self._restore_ui_defaults); general_btns.addWidget(btn_reset_ui); general_btns.addStretch(1); lay.addLayout(general_btns)
        lay.addStretch(1); self._add_page("常规设置", page, "info")
        # 1 Appearance
        page, lay = self._page("外观与显示", "主题与显示密度更改后立即生效并自动记住；默认使用深色与标准密度。")
        grid = QGridLayout(); grid.setHorizontalSpacing(12); grid.setVerticalSpacing(10)
        grid.addWidget(self._form_label("主题"), 0, 0)
        self.theme_combo = QComboBox()
        for key, label in THEME_OPTIONS:
            self.theme_combo.addItem(label, key)
        self._select_data(self.theme_combo, self.theme.mode)
        grid.addWidget(self.theme_combo, 0, 1)
        grid.addWidget(self._form_label("显示密度"), 1, 0)
        self.density_combo = QComboBox()
        for key, spec in DENSITIES.items():
            self.density_combo.addItem(spec.label, key)
        self._select_data(self.density_combo, self.theme.density_key)
        grid.addWidget(self.density_combo, 1, 1)
        self.density_hint = QLabel(); self.density_hint.setObjectName("inspMuted"); self.density_hint.setWordWrap(True); grid.addWidget(self.density_hint, 1, 2)
        grid.addWidget(self._form_label("文件列表显示模式"), 2, 0)
        mode_box = QWidget(); ml = QHBoxLayout(mode_box); ml.setContentsMargins(0, 0, 0, 0); ml.setSpacing(12)
        self.mode_group = QButtonGroup(self); self.mode_buttons = {}
        for key, label in (("", "自动（窄屏紧凑 · 超宽屏双列）"), ("compact", "总是紧凑"), ("compare", "总是双列对比")):
            rb = QRadioButton(label); self.mode_group.addButton(rb); self.mode_buttons[key] = rb; ml.addWidget(rb)
        ml.addStretch(1); grid.addWidget(mode_box, 2, 1, 1, 2)
        self._select_mode_button(self.prefs.view_mode_preference())
        lay.addLayout(grid)
        appearance_note = QLabel("字号示例：修改后在主窗口、列表和详情面板即时生效；高 DPI 缩放由 Qt 自动处理，不进行二次手动缩放。")
        appearance_note.setObjectName("inspMuted"); appearance_note.setWordWrap(True); lay.addWidget(appearance_note)
        lay.addStretch(1); self._add_page("外观与显示", page, "appearance")
        self._update_density_hint()
        self.theme_combo.currentIndexChanged.connect(self._apply_appearance)
        self.density_combo.currentIndexChanged.connect(self._apply_appearance)
        for key, rb in self.mode_buttons.items():
            rb.clicked.connect(lambda checked=False, k=key: self._view_mode_clicked(k))
        # 2 Search & concurrency
        page, lay = self._page("搜索与并发", "沿用 v1.2.1 的缓存规则：找到结果默认 24 小时，未找到结果默认 7 天，最大并发 1–5。")
        self.cache_enabled = QCheckBox("启用搜索缓存"); self.cache_enabled.toggled.connect(self._cache_enabled_toggled)
        lay.addWidget(self.cache_enabled)
        self.fields: dict[str, QLineEdit] = {}
        form = QGridLayout(); form.setHorizontalSpacing(10); form.setVerticalSpacing(8)
        specs = (("days", "未找到字幕有效期", "1–3650 天"), ("hours", "已找到字幕有效期", "1–8760 小时"), ("concurrency", "最大并发数量", "1–5 路"))
        for row, (key, label, hint) in enumerate(specs):
            form.addWidget(self._form_label(label), row, 0)
            edit = QLineEdit(); edit.setFixedWidth(92); edit.setAlignment(Qt.AlignmentFlag.AlignRight); edit.setObjectName("searchField_" + key)
            edit.textChanged.connect(self._clear_field_error)
            self.fields[key] = edit; form.addWidget(edit, row, 1)
            h = QLabel(hint); h.setObjectName("fieldHint"); form.addWidget(h, row, 2)
        form.setColumnStretch(2, 1); lay.addLayout(form)
        self.field_error = QLabel(""); self.field_error.setObjectName("fieldError"); self.field_error.setWordWrap(True); self.field_error.hide(); lay.addWidget(self.field_error)
        hint2 = QLabel("有效期与并发范围是业务约束，不会自动四舍五入；不符合范围的值会在保存时被拒绝。"); hint2.setObjectName("inspMuted"); hint2.setWordWrap(True); lay.addWidget(hint2)
        lay.addStretch(1); self._add_page("搜索与并发", page, "search")
        # 3 Cache
        page, lay = self._page("缓存管理", "缓存仅保存联网搜索结论，不包含视频路径或字幕文件。清理缓存不会删除任何视频、字幕或设置文件。")
        self.cache_warning = QLabel(""); self.cache_warning.setObjectName("inspWarning"); self.cache_warning.setWordWrap(True); self.cache_warning.hide(); lay.addWidget(self.cache_warning)
        box = QFrame(); box.setObjectName("settingsCacheBox"); bl = QVBoxLayout(box); bl.setContentsMargins(14, 12, 14, 12); bl.setSpacing(9)
        stats = QHBoxLayout(); stats.setSpacing(8); self.cache_labels = {}
        for key, label in (("total", "缓存记录"), ("found", "已找到"), ("not_found", "未找到"), ("size", "数据库占用")):
            cell = QFrame(); cell.setObjectName("cacheMetricBox"); cl = QVBoxLayout(cell); cl.setContentsMargins(10, 7, 10, 8); cl.setSpacing(0)
            cap = QLabel(label); cap.setObjectName("cacheMetricLabel"); val = QLabel("—"); val.setObjectName("cacheBigValue")
            self.cache_labels[key] = val; cl.addWidget(cap); cl.addWidget(val); stats.addWidget(cell, 1)
        bl.addLayout(stats)
        self.cache_bar = QProgressBar(); self.cache_bar.setObjectName("cacheMeter"); self.cache_bar.setRange(0, 1000); self.cache_bar.setTextVisible(False); self.cache_bar.setFixedHeight(5); bl.addWidget(self.cache_bar)
        self.cache_detail = QLabel("provider · subtitlecat　搜索规则 v1"); self.cache_detail.setObjectName("cacheMetricLabel"); bl.addWidget(self.cache_detail)
        clear_row = QHBoxLayout(); self.clear_notfound_btn = QPushButton("清除未找到的缓存"); self.clear_notfound_btn.clicked.connect(lambda: self._clear_cache("not_found")); self.clear_all_btn = QPushButton("清除全部缓存"); self.clear_all_btn.clicked.connect(lambda: self._clear_cache("all"))
        clear_row.addWidget(self.clear_notfound_btn); clear_row.addWidget(self.clear_all_btn); clear_row.addStretch(1); bl.addLayout(clear_row)
        lay.addWidget(box)
        self.cache_status = QLabel(""); self.cache_status.setObjectName("settingsSummary"); self.cache_status.setWordWrap(True); lay.addWidget(self.cache_status)
        lay.addStretch(1); self._add_page("缓存管理", page, "cache")
        # 4 About
        page, lay = self._page("关于软件", f"SubtitleFinder v{__version__} · Studio 工作台")
        self.about_logo = QLabel()
        self.about_logo.setObjectName("aboutLogo")
        self.about_logo.setAccessibleName("SubtitleFinder A1 标志")
        self.about_logo.setFixedSize(96, 96)
        self.about_logo.setPixmap(brand_pixmap(self.theme.resolved, 96))
        self.about_logo.setToolTip("SubtitleFinder A1 · 深色/浅色主题使用对应字幕色版本")
        lay.addWidget(self.about_logo, 0, Qt.AlignmentFlag.AlignHCenter)
        about = QLabel(
            "一个本地运行的中文字幕批量查找工具。视频命名规范化、Subtitle Cat 搜索、SQLite 缓存、自适应限速和安全的同名 SRT 下载都保留自 v1.2.1。\n\n"
            "界面：PySide6（Qt 6）原生控件，非内嵌浏览器。\n"
            f"Python：{sys.version.split()[0]}\n"
            "数据位置：%LOCALAPPDATA%\\SubtitleFinder（可用 SUBTITLEFINDER_DATA_DIR 覆盖）。\n\n"
            "仅本地使用，不上传文件清单，不推送 GitHub。"
        )
        about.setObjectName("settingsSummary"); about.setWordWrap(True); lay.addWidget(about)
        ver = QLabel(f"SubtitleFinder {__version__}    ·    Studio fusion edition"); ver.setObjectName("dialogSubtitle"); lay.addWidget(ver)
        lay.addStretch(1); self._add_page("关于软件", page, "about")

    def _add_page(self, name: str, page: QWidget, key: str) -> None:
        self._nav_index[key] = self.stack.count()
        self.nav.addItem(name); self.stack.addWidget(page)
        # Store semantic keys in UserRole for stable navigation in tests.
        self.nav.item(self.nav.count() - 1).setData(Qt.ItemDataRole.UserRole, key)

    def _form_label(self, text: str) -> QLabel:
        lab = QLabel(text); lab.setObjectName("fieldLabel"); return lab

    @staticmethod
    def _select_data(combo: QComboBox, value: str) -> None:
        for i in range(combo.count()):
            if combo.itemData(i) == value:
                combo.blockSignals(True); combo.setCurrentIndex(i); combo.blockSignals(False); return

    def _select_mode_button(self, value: str) -> None:
        self.mode_buttons[value].setChecked(True)

    def _selected_mode(self) -> str:
        for key, rb in self.mode_buttons.items():
            if rb.isChecked(): return key
        return ""

    def _update_density_hint(self) -> None:
        d = DENSITIES[self.density_combo.currentData()]
        self.density_hint.setText(f"主字号 {d.font_px}px\n单行 {d.single_height}px · 双行 {d.double_height}px")

    def _apply_appearance(self, *_):
        mode = self.theme_combo.currentData(); density = self.density_combo.currentData()
        self.prefs.set("appearance/theme", mode); self.prefs.set("appearance/density", density)
        self.theme.mode = mode; self.theme.density_key = density
        self.theme.apply()
        self._update_density_hint()

    def _view_mode_clicked(self, key: str) -> None:
        self.prefs.set("layout/view_mode", key)
        self.viewModeChanged.emit()

    def _restore_ui_defaults(self) -> None:
        self.theme_combo.blockSignals(True); self.density_combo.blockSignals(True)
        self._select_data(self.theme_combo, "dark"); self._select_data(self.density_combo, "standard")
        self.theme_combo.blockSignals(False); self.density_combo.blockSignals(False)
        self.mode_buttons[""].setChecked(True)
        self.prefs.set("appearance/theme", "dark"); self.prefs.set("appearance/density", "standard"); self.prefs.set("layout/view_mode", "")
        self.theme.mode = "dark"; self.theme.density_key = "standard"; self.theme.apply()
        self._update_density_hint(); self.viewModeChanged.emit(); self.toastRequested.emit("界面偏好已恢复默认（深色 · 标准密度 · 自动显示模式）。", "info")

    def _load_search_fields(self) -> None:
        s = self.session.settings
        self.cache_enabled.blockSignals(True); self.cache_enabled.setChecked(s.cache_enabled); self.cache_enabled.blockSignals(False)
        self.fields["days"].setText(str(s.not_found_ttl_days)); self.fields["hours"].setText(str(s.found_ttl_hours)); self.fields["concurrency"].setText(str(s.max_concurrency))
        self._cache_enabled_toggled(s.cache_enabled)

    def _cache_enabled_toggled(self, enabled: bool) -> None:
        for key in ("days", "hours"):
            self.fields[key].setEnabled(bool(enabled))
        self._clear_field_error()

    def _clear_field_error(self, *_):
        self.field_error.hide()
        for e in self.fields.values():
            if e.property("invalid") == "true" or e.property("invalid") is True:
                e.setProperty("invalid", "false"); e.style().unpolish(e); e.style().polish(e)

    def _restore_search_defaults(self) -> None:
        self._load_search_fields_to(DEFAULT_SETTINGS)
        self.toastRequested.emit("已填入搜索与缓存默认值，点击“保存”后生效；现有缓存不会被删除。", "info")

    def _load_search_fields_to(self, s: SearchSettings) -> None:
        self.cache_enabled.blockSignals(True); self.cache_enabled.setChecked(s.cache_enabled); self.cache_enabled.blockSignals(False)
        self.fields["days"].setText(str(s.not_found_ttl_days)); self.fields["hours"].setText(str(s.found_ttl_hours)); self.fields["concurrency"].setText(str(s.max_concurrency))
        self._cache_enabled_toggled(s.cache_enabled)
        self.field_error.hide()

    def _mark_invalid(self) -> None:
        for key, edit in self.fields.items():
            text = edit.text().strip()
            bad = (not text.isascii() or not text.isdigit())
            if not bad:
                val = int(text)
                limits = {"days": (1, 3650), "hours": (1, 8760), "concurrency": (1, 5)}[key]
                bad = not (limits[0] <= val <= limits[1])
            edit.setProperty("invalid", "true" if bad else "false")
            edit.style().unpolish(edit); edit.style().polish(edit)
        first = next((e for e in self.fields.values() if e.property("invalid") == "true"), None)
        if first: first.setFocus(Qt.FocusReason.OtherFocusReason); first.selectAll()

    def _save(self) -> None:
        try:
            settings = parse_settings_fields(self.cache_enabled.isChecked(), self.fields["days"].text(), self.fields["hours"].text(), self.fields["concurrency"].text())
        except SettingsError as exc:
            if "search" in self._nav_index:
                self.nav.setCurrentRow(self._nav_index["search"])
            self._mark_invalid()
            self.field_error.setText(str(exc) + "，请修改后再保存。"); self.field_error.show()
            return
        try:
            self.session.save_settings(settings)
        except Exception as exc:
            self.field_error.setText("保存设置失败：" + (str(exc) or type(exc).__name__)); self.field_error.show(); return
        self.accept()

    def _refresh_cache(self) -> None:
        cache = self.session.open_cache()
        self.cache_warning.hide()
        if cache is None:
            self.cache_status.setText(self.session.cache_warning or "缓存不可用。")
            self.cache_warning.setText(self.session.cache_warning or "缓存不可用"); self.cache_warning.show()
            for val in self.cache_labels.values(): val.setText("—")
            self.cache_bar.setValue(0); self.clear_notfound_btn.setEnabled(False); self.clear_all_btn.setEnabled(False); return
        try:
            stats = cache.stats()
        except Exception as exc:
            self.cache_warning.setText(f"缓存统计读取失败：{exc}"); self.cache_warning.show()
            self.clear_notfound_btn.setEnabled(False); self.clear_all_btn.setEnabled(False); return
        self.cache_labels["total"].setText(f"{stats.total:,} 条")
        self.cache_labels["found"].setText(f"{stats.found:,} 条")
        self.cache_labels["not_found"].setText(f"{stats.not_found:,} 条")
        self.cache_labels["size"].setText(format_bytes(stats.size_bytes))
        self.cache_bar.setValue(int(round((stats.found / stats.total) * 1000)) if stats.total else 0)
        self.clear_notfound_btn.setEnabled(stats.not_found > 0); self.clear_all_btn.setEnabled(stats.total > 0)
        self.cache_status.setText(f"有效已找到 {stats.found:,} 条 · 未找到 {stats.not_found:,} 条 · 清除后只影响 SQLite 搜索缓存。")

    def _clear_cache(self, kind: str) -> None:
        cache = self.session.open_cache()
        if cache is None:
            self.cache_warning.setText(self.session.cache_warning or "缓存不可用"); self.cache_warning.show(); return
        try:
            stats = cache.stats()
        except Exception as exc:
            self.cache_warning.setText(f"缓存统计读取失败：{exc}"); self.cache_warning.show(); return
        count = stats.not_found if kind == "not_found" else stats.total
        if not count: return
        if kind == "not_found":
            title, lead, confirm_text = "确认清除未找到缓存", f"将清除 {count:,} 条状态为“未找到”的记录；已找到候选的缓存会保留。", f"清除 {count:,} 条记录"
        else:
            title, lead, confirm_text = "确认清除全部缓存", f"将清除全部 {count:,} 条搜索缓存记录。", f"清除全部 {count:,} 条"
        dlg = ConfirmDialog(self.theme, title, lead, confirm_text, "只删除 SQLite 搜索缓存；绝不会删除或修改任何视频、字幕或设置文件。", self)
        if dlg.exec() != QDialog.DialogCode.Accepted: return
        try:
            removed = cache.clear_not_found() if kind == "not_found" else cache.clear_all()
        except Exception as exc:
            self.cache_warning.setText(f"清除缓存失败：{exc}"); self.cache_warning.show(); self._refresh_cache(); return
        self._refresh_cache()
        self.cache_status.setText(f"已清除 {removed:,} 条搜索缓存记录；没有改动任何视频或字幕文件。")

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._refresh_cache()
