"""Editable batch-rename preview dialog and its table model/delegate.

The dialog is intentionally a view over a pure ``rename_plan`` snapshot.  Disk
reads run on a short-lived background thread; edits only update draft state
and request a fresh plan.  Stale results are discarded by generation, and the
confirm button stays disabled while a plan is being calculated.
"""

from __future__ import annotations

from pathlib import Path
import queue
import threading
import unicodedata

from PySide6.QtCore import (
    QAbstractTableModel, QItemSelectionModel, QModelIndex, QPoint, QRect, QRectF,
    QSize, QSortFilterProxyModel, Qt, QTimer, QUrl, Signal,
)
from PySide6.QtGui import (
    QAction, QColor, QDesktopServices, QFont, QFontMetrics, QKeySequence, QPainter,
    QPainterPath, QPen,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QFrame, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QMenu, QPlainTextEdit, QPushButton, QStyle, QStyledItemDelegate,
    QTableView, QVBoxLayout, QWidget, QApplication,
)

from rename_plan import (
    OUTCOME_SUCCESS, STATUS_AUTO, STATUS_BLOCKED, STATUS_CONFLICT, STATUS_EXCLUDED,
    STATUS_MANUAL, STATUS_UNCHANGED, SUBTITLE_BLOCKED, SUBTITLE_KEEP, SUBTITLE_NONE,
    SUBTITLE_SYNC, VERSION_CHOICES, FrozenRenamePlan, PlanItem, PlanRequest,
    RenameExecutionReport, RenamePlan, RenameRow, build_rename_plan,
    build_target_for_version, format_execution_report, parse_original, path_key,
    same_spelling, version_label,
)
from .icons import icon, pixmap
from .theme_manager import ThemeManager
from .workers import RevealLocationWorker


COL_CHECK = 0
COL_ORIGINAL = 1
COL_VERSION = 2
COL_TARGET = 3
COL_SUBTITLE = 4
COL_STATUS = 5
COLUMN_COUNT = 6
COLUMN_TITLES = ("", "原始文件名", "版本", "最终文件名", "关联字幕", "状态")
ROLE_ROW_KEY = Qt.ItemDataRole.UserRole + 31
ROLE_SORT = Qt.ItemDataRole.UserRole + 32

STATUS_FILTERS = (
    ("", "全部状态"),
    (STATUS_AUTO, "自动"),
    (STATUS_MANUAL, "手动"),
    (STATUS_UNCHANGED, "无需修改"),
    (STATUS_EXCLUDED, "已排除"),
    (STATUS_CONFLICT, "冲突"),
    (STATUS_BLOCKED, "不可处理"),
)

_TONE_TOKEN = {
    "accent": "accent_text",
    "warning": "warning",
    "error": "error",
    "success": "success",
    "muted": "text3",
    "text": "text",
}


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").casefold()


def _tone_color(theme: ThemeManager, tone: str) -> str:
    return theme.tokens[_TONE_TOKEN.get(tone, "text")]


def _subtitle_summary(row: RenameRow) -> str:
    if row.subtitle_state == "found":
        if row.subtitle_action == SUBTITLE_SYNC:
            return "同名 .srt → 同步改名"
        if row.subtitle_action == SUBTITLE_KEEP:
            return "同名 .srt · 保持原名"
        if row.subtitle_action == SUBTITLE_BLOCKED:
            return "同名 .srt · 联动受阻"
        return "同名 .srt"
    if row.subtitle_state == "missing":
        return "无同名字幕"
    if row.subtitle_state == "ambiguous":
        return "同名字幕大小写歧义"
    if row.subtitle_state == "invalid":
        return "同名字幕不可用"
    if row.subtitle_state == "inaccessible":
        return "目录不可访问"
    return "—"


def _subtitle_tooltip(row: RenameRow) -> str:
    lines = [
        "原同名字幕：" + (str(row.source_subtitle) if row.source_subtitle is not None else "未找到（仅处理视频）"),
        "目标字幕：" + (str(row.target_subtitle) if row.target_subtitle is not None else "—"),
    ]
    action_text = {
        SUBTITLE_SYNC: "本次确认后，将随视频一起改为目标主文件名（只改同目录精确同名 .srt，支持 .SRT）",
        SUBTITLE_KEEP: "本次不重命名这份字幕，保留原名；可能导致视频无法自动加载字幕或与同名视频误关联",
        SUBTITLE_BLOCKED: "字幕联动受阻，本组不会执行；请查看状态列原因",
        SUBTITLE_NONE: "没有精确同名的 .srt；不会创建、下载、按番号猜测或处理 .zh-CN/.chs 等字幕",
    }.get(row.subtitle_action, "")
    if action_text:
        lines.append("动作：" + action_text)
    if row.warnings:
        lines.extend("提醒：" + warning for warning in row.warnings)
    return "\n".join(lines)


def _row_search_text(row: RenameRow) -> str:
    fields = [
        row.code or "", row.original_name,
        row.auto_target.name if row.auto_target is not None else "",
        row.target_name, row.status_text, row.manual_version or "", row.auto_version,
        row.source_subtitle.name if row.source_subtitle is not None else "",
        row.target_subtitle.name if row.target_subtitle is not None else "",
        str(row.source_video), str(row.target_video) if row.target_video is not None else "",
    ]
    return _norm(" ".join(fields))


class RenameTableModel(QAbstractTableModel):
    checkToggled = Signal(str, bool)

    def __init__(self, theme: ThemeManager, parent=None):
        super().__init__(parent)
        self.theme = theme
        self.rows: list[RenameRow] = []
        self._row_by_key: dict[str, int] = {}

    def set_rows(self, rows: list[RenameRow]) -> None:
        self.beginResetModel()
        self.rows = list(rows)
        self._row_by_key = {row.key: index for index, row in enumerate(self.rows)}
        self.endResetModel()

    def row_for_key(self, key: str) -> int:
        return self._row_by_key.get(key, -1)

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else COLUMN_COUNT

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation != Qt.Orientation.Horizontal:
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            return COLUMN_TITLES[section] if 0 <= section < COLUMN_COUNT else ""
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return int(Qt.AlignmentFlag.AlignCenter if section == COL_CHECK else
                       (Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter))
        if role == Qt.ItemDataRole.ToolTipRole and section == COL_CHECK:
            return "表头勾选只影响当前可见的可编辑行；筛选隐藏的行保持原状态。"
        if role == Qt.ItemDataRole.ToolTipRole and section == COL_VERSION:
            return "单击 U 或 U-LTX 快速设置；点击下拉可选择自动识别、无后缀、U、U-LTX、C、UC、UC-LTX。带 C/UC 标记的行只使用完整下拉。"
        return None

    def flags(self, index: QModelIndex):
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        row = self.rows[index.row()]
        if index.column() == COL_CHECK and row.editable:
            flags |= Qt.ItemFlag.ItemIsUserCheckable
        return flags

    def _state_color(self, tone: str) -> QColor:
        return QColor(_tone_color(self.theme, tone))

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        row = self.rows[index.row()]
        column = index.column()
        if role == ROLE_ROW_KEY:
            return row.key
        if role == ROLE_SORT:
            return self.sort_value(row, column)
        if role == Qt.ItemDataRole.DisplayRole:
            if column == COL_CHECK:
                return ""
            if column == COL_ORIGINAL:
                return row.original_name
            if column == COL_VERSION:
                return ""
            if column == COL_TARGET:
                return row.target_name if row.target_video is not None else "—"
            if column == COL_SUBTITLE:
                return _subtitle_summary(row)
            if column == COL_STATUS:
                return row.status_text
            return ""
        if role == Qt.ItemDataRole.CheckStateRole:
            if column != COL_CHECK or not row.editable:
                return None
            return Qt.CheckState.Checked if row.checked else Qt.CheckState.Unchecked
        if role == Qt.ItemDataRole.ToolTipRole:
            if column == COL_CHECK:
                if not row.editable:
                    return "该行不可处理，不能勾选执行；原因见状态列。"
                return "勾选表示纳入执行；行高亮（选中）仅表示批量编辑对象，两者互不替代。"
            if column == COL_ORIGINAL:
                return str(row.source_video)
            if column == COL_VERSION:
                return row.detail
            if column == COL_TARGET:
                if row.target_video is None:
                    return row.detail
                text = f"目标完整路径：{row.target_video}"
                if row.manual_version is not None and row.auto_target is not None:
                    text += f"\n自动建议对照：{row.auto_target}"
                return text
            if column == COL_SUBTITLE:
                return _subtitle_tooltip(row)
            if column == COL_STATUS:
                return row.detail
            return None
        if role == Qt.ItemDataRole.DecorationRole:
            if column == COL_SUBTITLE:
                if row.subtitle_state == "found":
                    if row.subtitle_action == SUBTITLE_SYNC:
                        return icon("captions", self.theme.tokens["accent_text"], 15)
                    if row.subtitle_action == SUBTITLE_BLOCKED:
                        return icon("captions", self.theme.tokens["warning"], 15)
                    return icon("captions", self.theme.tokens["text3"], 15)
                if row.subtitle_state in ("ambiguous", "invalid"):
                    return icon("alertTriangle", self.theme.tokens["warning"], 15)
                return None
            if column == COL_STATUS:
                return icon(row.status_icon, _tone_color(self.theme, row.status_tone), 15)
            return None
        if role == Qt.ItemDataRole.ForegroundRole:
            if column == COL_STATUS:
                if row.status_key in (STATUS_CONFLICT, STATUS_BLOCKED):
                    return self._state_color("warning")
                if row.status_tone == "accent":
                    return self._state_color("accent")
                return self._state_color("muted")
            if column == COL_SUBTITLE and row.subtitle_action == SUBTITLE_KEEP and row.subtitle_state == "found":
                return self._state_color("text2")
            return None
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return int(Qt.AlignmentFlag.AlignCenter if column == COL_CHECK else
                       (Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter))
        return None

    def setData(self, index: QModelIndex, value, role=Qt.ItemDataRole.EditRole) -> bool:
        if not index.isValid() or role != Qt.ItemDataRole.CheckStateRole:
            return False
        if index.column() != COL_CHECK:
            return False
        row = self.rows[index.row()]
        if not row.editable:
            return False
        checked = value in (Qt.CheckState.Checked, 2, True)
        if row.checked == checked and row.excluded_by_user == (not checked):
            return True
        row.checked = checked
        row.excluded_by_user = not checked
        self.dataChanged.emit(index, index, [Qt.ItemDataRole.CheckStateRole])
        self.checkToggled.emit(row.key, checked)
        return True

    def set_checked_immediate(self, mapping: dict[str, bool]) -> None:
        changed = False
        for row in self.rows:
            if row.key in mapping and row.editable:
                row.checked = bool(mapping[row.key])
                row.excluded_by_user = not row.checked
                changed = True
        if changed and self.rows:
            self.dataChanged.emit(
                self.index(0, COL_CHECK), self.index(len(self.rows) - 1, COL_CHECK),
                [Qt.ItemDataRole.CheckStateRole],
            )

    def refresh_all(self) -> None:
        if self.rows:
            self.dataChanged.emit(
                self.index(0, 0), self.index(len(self.rows) - 1, COLUMN_COUNT - 1)
            )

    def sort_value(self, row: RenameRow, column: int):
        if column == COL_CHECK:
            return (0 if row.checked else 1, row.key)
        if column == COL_ORIGINAL:
            return (row.original_name.casefold(), row.key)
        if column == COL_VERSION:
            label = version_label(row.manual_version) if row.manual_version is not None else (
                "自动·" + (row.auto_version or "无后缀")
            )
            return (label.casefold(), row.original_name.casefold(), row.key)
        if column == COL_TARGET:
            return ((row.target_name if row.target_video is not None else "").casefold(), row.key)
        if column == COL_SUBTITLE:
            return (_subtitle_summary(row).casefold(), row.original_name.casefold(), row.key)
        if column == COL_STATUS:
            return (row.status_text.casefold(), row.original_name.casefold(), row.key)
        return ("", row.key)


class RenameFilterProxyModel(QSortFilterProxyModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.query = ""
        self.status_key = ""
        self.setDynamicSortFilter(False)
        self.setSortRole(ROLE_SORT)
        self.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)

    def source_model(self) -> RenameTableModel:
        return self.sourceModel()  # type: ignore[return-value]

    def set_criteria(self, query: str, status_key: str) -> None:
        self.query = query
        self.status_key = status_key
        self.invalidateFilter()

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:
        model = self.source_model()
        if source_row < 0 or source_row >= len(model.rows):
            return False
        row = model.rows[source_row]
        if self.status_key and row.status_key != self.status_key:
            return False
        if self.query and _norm(self.query).strip() not in _row_search_text(row):
            return False
        return True

    def lessThan(self, left: QModelIndex, right: QModelIndex) -> bool:
        model = self.source_model()
        lrow = model.rows[left.row()]
        rrow = model.rows[right.row()]
        left_key = model.sort_value(lrow, left.column())
        right_key = model.sort_value(rrow, right.column())
        return left_key < right_key

    def visible_rows(self) -> list[RenameRow]:
        model = self.source_model()
        result: list[RenameRow] = []
        for view_row in range(self.rowCount()):
            source = self.mapToSource(self.index(view_row, 0))
            if source.isValid() and 0 <= source.row() < len(model.rows):
                result.append(model.rows[source.row()])
        return result


class RenameHeaderView(QHeaderView):
    toggleRequested = Signal()

    def __init__(self, theme: ThemeManager, parent=None):
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.theme = theme
        self._check_state = Qt.CheckState.Unchecked
        self.setObjectName("renameEditorHeader")
        self.setSectionsClickable(True)
        self.setHighlightSections(False)
        self.setSortIndicatorShown(True)
        self.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        self.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.setStretchLastSection(False)
        self.setMinimumSectionSize(34)
        self.setToolTip("表头勾选只影响当前可见的可编辑行；筛选隐藏的行保持原状态。")

    def set_check_state(self, state: Qt.CheckState) -> None:
        if state != self._check_state:
            self._check_state = state
            self.updateSection(COL_CHECK)

    def paintSection(self, painter: QPainter, rect: QRect, logical_index: int) -> None:
        if logical_index != COL_CHECK:
            super().paintSection(painter, rect, logical_index)
            return
        painter.save()
        painter.fillRect(rect, QColor(self.theme.tokens["bg_raised"]))
        painter.setPen(QPen(QColor(self.theme.tokens["border"]), 1))
        painter.drawLine(rect.bottomLeft(), rect.bottomRight())
        box = QRectF(rect.center().x() - 8, rect.center().y() - 8, 16, 16)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if self._check_state == Qt.CheckState.Checked:
            painter.setBrush(QColor(self.theme.tokens["accent"]))
            painter.setPen(QPen(QColor(self.theme.tokens["accent"]), 1.2))
        elif self._check_state == Qt.CheckState.PartiallyChecked:
            painter.setBrush(QColor(self.theme.tokens["accent_soft"]))
            painter.setPen(QPen(QColor(self.theme.tokens["accent_border"]), 1.2))
        else:
            painter.setBrush(QColor(self.theme.tokens["bg_input"]))
            painter.setPen(QPen(QColor(self.theme.tokens["control_border"]), 1.2))
        painter.drawRoundedRect(box, 3.2, 3.2)
        if self._check_state == Qt.CheckState.Checked:
            pen = QPen(QColor(self.theme.tokens["accent_ink"]), 1.8)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            path = QPainterPath()
            path.moveTo(box.left() + 3.7, box.center().y() + 0.2)
            path.lineTo(box.left() + 6.7, box.center().y() + 3.2)
            path.lineTo(box.right() - 3.2, box.top() + 5.0)
            painter.drawPath(path)
        elif self._check_state == Qt.CheckState.PartiallyChecked:
            pen = QPen(QColor(self.theme.tokens["accent"]), 1.8)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawLine(box.left() + 4, box.center().y(), box.right() - 4, box.center().y())
        painter.restore()

    def mousePressEvent(self, event) -> None:
        if self.logicalIndexAt(event.position().toPoint()) == COL_CHECK and self.isEnabled():
            self.toggleRequested.emit()
            event.accept()
            return
        super().mousePressEvent(event)


class RenameTableView(QTableView):
    escapePressed = Signal()

    def mousePressEvent(self, event) -> None:
        # A checkbox changes execution membership; it must not silently change
        # the highlighted/batch-edit selection.  Handle the check column here
        # instead of letting QAbstractItemView's SelectRows press path run.
        if event.button() == Qt.MouseButton.LeftButton:
            index = self.indexAt(event.position().toPoint())
            if index.isValid() and index.column() == COL_CHECK:
                state = self.model().data(index, Qt.ItemDataRole.CheckStateRole)
                if state is not None:
                    next_state = (
                        Qt.CheckState.Unchecked
                        if state == Qt.CheckState.Checked
                        else Qt.CheckState.Checked
                    )
                    self.model().setData(index, next_state, Qt.ItemDataRole.CheckStateRole)
                event.accept()
                return
        super().mousePressEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.matches(QKeySequence.StandardKey.SelectAll):
            self.selectAll()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape:
            self.escapePressed.emit()
            event.accept()
            return
        super().keyPressEvent(event)


def _version_rects(cell: QRect, has_chinese: bool) -> dict[str, QRect]:
    inner = QRect(cell.left() + 7, cell.top() + 6, max(20, cell.width() - 14), max(18, cell.height() - 12))
    if has_chinese:
        return {"full": inner}
    available = inner.width()
    if available < 164:
        return {"full": inner}
    u_width = 40
    ltx_width = 60
    arrow_width = available - u_width - ltx_width
    u_rect = QRect(inner.left(), inner.top(), u_width, inner.height())
    ltx_rect = QRect(u_rect.right() + 1, inner.top(), ltx_width, inner.height())
    arrow_rect = QRect(ltx_rect.right() + 1, inner.top(), arrow_width, inner.height())
    return {"u": u_rect, "ltx": ltx_rect, "arrow": arrow_rect, "full": inner}


class RenameDelegate(QStyledItemDelegate):
    def __init__(self, dialog: "RenameDialog", theme: ThemeManager, parent=None):
        super().__init__(parent)
        self.dialog = dialog
        self.theme = theme

    def initStyleOption(self, option, index) -> None:
        super().initStyleOption(option, index)
        if index.column() != COL_VERSION:
            option.textElideMode = Qt.TextElideMode.ElideMiddle

    def paint(self, painter: QPainter, option, index) -> None:
        if index.column() != COL_VERSION:
            super().paint(painter, option, index)
            return
        self._paint_version(painter, option, index)

    def _paint_segment(
        self, painter: QPainter, rect: QRect, text: str, *,
        active: bool = False, warning: bool = False, muted: bool = False,
        chevron: bool = False,
    ) -> None:
        tokens = self.theme.tokens
        painter.save()
        if warning:
            fill = QColor(tokens["warning_soft"])
            border = QColor(tokens["warning_border"])
            text_color = QColor(tokens["warning"])
        elif active:
            fill = QColor(tokens["accent_soft"])
            border = QColor(tokens["accent_border"])
            text_color = QColor(tokens["accent_text"])
        else:
            fill = Qt.BrushStyle.NoBrush
            border = QColor(tokens["border"])
            text_color = QColor(tokens["text3"] if muted else tokens["text2"])
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if fill != Qt.BrushStyle.NoBrush:
            painter.setBrush(fill)
            painter.setPen(QPen(border, 1))
            painter.drawRoundedRect(QRectF(rect.adjusted(0, 0, 0, 0)), 5, 5)
        font = QFont(option_font := painter.font())
        font.setPixelSize(max(10, int(self.theme.density.small_px)))
        if active or warning:
            font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(font)
        painter.setPen(text_color)
        if chevron:
            text_rect = rect.adjusted(2, 0, -16, 0)
            painter.drawText(text_rect, int(Qt.AlignmentFlag.AlignCenter), text)
            cx = rect.right() - 11
            cy = rect.center().y() + 0.5
            path = QPainterPath()
            path.moveTo(cx - 3.4, cy - 1.7)
            path.lineTo(cx + 3.4, cy - 1.7)
            path.lineTo(cx, cy + 2.3)
            path.closeSubpath()
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(text_color)
            painter.drawPath(path)
        else:
            painter.drawText(rect, int(Qt.AlignmentFlag.AlignCenter), text)
        painter.restore()

    def _paint_version(self, painter: QPainter, option, index) -> None:
        row = self.dialog._row_for_view_index(index)
        tokens = self.theme.tokens
        painter.save()
        if option.state & QStyle.StateFlag.State_Selected:
            painter.fillRect(option.rect, QColor(tokens["bg_selected"]))
        if row is None or not row.editable:
            painter.setPen(QColor(tokens["text3"]))
            painter.drawText(
                option.rect.adjusted(10, 0, -8, 0),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                "—" if row is not None and row.status_key == STATUS_BLOCKED else "",
            )
            painter.restore()
            return
        rects = _version_rects(option.rect, row.original_has_chinese)
        full = rects["full"]
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if row.original_has_chinese or "u" not in rects:
            effective = row.manual_version if row.manual_version is not None else row.auto_version
            label = version_label(effective)
            painter.setBrush(QColor(tokens["bg_raised"]))
            painter.setPen(QPen(QColor(tokens["warning_border"] if row.removes_chinese else tokens["border"]), 1))
            painter.drawRoundedRect(QRectF(full), 5, 5)
            painter.setPen(QColor(tokens["warning"] if row.removes_chinese else tokens["text"]))
            font = QFont(painter.font())
            font.setPixelSize(max(10, int(self.theme.density.small_px)))
            painter.setFont(font)
            painter.setPen(QColor(tokens["warning"] if row.removes_chinese else tokens["text"]))
            painter.drawText(full.adjusted(4, 0, -18, 0), int(Qt.AlignmentFlag.AlignCenter), label)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(tokens["warning"] if row.removes_chinese else tokens["text2"]))
            cx = full.right() - 12
            cy = full.center().y() + 0.5
            path = QPainterPath()
            path.moveTo(cx - 3.4, cy - 1.7)
            path.lineTo(cx + 3.4, cy - 1.7)
            path.lineTo(cx, cy + 2.3)
            path.closeSubpath()
            painter.drawPath(path)
            painter.restore()
            return
        # Outer control body.
        painter.setBrush(QColor(tokens["bg_raised"]))
        painter.setPen(QPen(QColor(tokens["border"]), 1))
        painter.drawRoundedRect(QRectF(full), 6, 6)
        effective = row.manual_version if row.manual_version is not None else row.auto_version
        self._paint_segment(painter, rects["u"], "U", active=effective == "U")
        self._paint_segment(painter, rects["ltx"], "U-LTX", active=effective == "U-LTX")
        if row.manual_version is None:
            arrow_text = "自动"
            arrow_active = effective not in ("U", "U-LTX")
        elif row.manual_version in ("U", "U-LTX"):
            arrow_text = ""
            arrow_active = False
        elif row.manual_version == "":
            arrow_text = "无"
            arrow_active = True
        else:
            arrow_text = row.manual_version
            arrow_active = True
        # Separators between zones.
        for x in (rects["u"].right() + 1, rects["ltx"].right() + 1):
            painter.setPen(QPen(QColor(tokens["border"]), 1))
            painter.drawLine(x, full.top() + 4, x, full.bottom() - 4)
        self._paint_segment(
            painter, rects["arrow"], arrow_text, active=arrow_active,
            warning=row.removes_chinese, chevron=True,
        )
        painter.restore()

    def editorEvent(self, event, model, option, index) -> bool:
        if index.column() != COL_VERSION:
            return super().editorEvent(event, model, option, index)
        from PySide6.QtCore import QEvent
        if event.type() != QEvent.Type.MouseButtonRelease or event.button() != Qt.MouseButton.LeftButton:
            return False
        row = self.dialog._row_for_view_index(index)
        if row is None or not row.editable:
            return False
        rects = _version_rects(option.rect, row.original_has_chinese)
        pos = event.position().toPoint()
        if row.original_has_chinese or "u" not in rects:
            self.dialog._open_version_menu(
                row.key, self.dialog.table.viewport().mapToGlobal(option.rect.bottomLeft())
            )
            return True
        if rects["u"].contains(pos):
            self.dialog._quick_set_version(row.key, "U")
            return True
        if rects["ltx"].contains(pos):
            self.dialog._quick_set_version(row.key, "U-LTX")
            return True
        if rects["arrow"].contains(pos):
            self.dialog._open_version_menu(
                row.key, self.dialog.table.viewport().mapToGlobal(option.rect.bottomLeft())
            )
            return True
        return False

    def sizeHint(self, option, index) -> QSize:
        size = super().sizeHint(option, index)
        if index.column() == COL_VERSION:
            return QSize(196, size.height())
        return size


class RenameDialog(QDialog):
    """Editable rename preview.  Confirm freezes the exact displayed plan."""

    def __init__(
        self,
        theme: ThemeManager,
        items: list,
        scope_label: str = "选中视频",
        *,
        hidden_count: int = 0,
        filter_active: bool = False,
        known_source_keys: tuple[str, ...] | list[str] | None = None,
        initial_focus_key: str | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.theme = theme
        self.scope_items = list(items)
        self.scope_label = scope_label
        self.hidden_count = max(0, int(hidden_count))
        self.main_filter_active = bool(filter_active)
        self._initial_focus_key = initial_focus_key
        self._plan_items = tuple(
            PlanItem(path_key(item.video), Path(item.video)) for item in self.scope_items
        )
        keys = {path_key(item.video) for item in self.scope_items}
        if known_source_keys is not None:
            keys |= {str(key) for key in known_source_keys}
        self._known_source_keys = frozenset(keys)

        self._versions: dict[str, str | None] = {}
        self._checked: dict[str, bool] = {}
        self._excluded: dict[str, bool] = {}
        self._sync_enabled = True
        self.plan: RenamePlan | None = None
        self.frozen_plan: FrozenRenamePlan | None = None
        self._generation = 0
        self._computing = False
        self._closed = False
        self._applying = False
        self._sort_column = -1
        self._sort_order = Qt.SortOrder.AscendingOrder
        self._compute_error = ""
        self._results: queue.Queue = queue.Queue()
        self._location_workers: set = set()
        self._restore_feedback_timer = QTimer(self)
        self._restore_feedback_timer.setSingleShot(True)
        self._restore_feedback_timer.setInterval(4500)
        self._restore_feedback_timer.timeout.connect(lambda: self.feedback_label.clear())

        self.setObjectName("renameDialog")
        self.setWindowTitle("批量重命名")
        self.setModal(True)
        self.resize(1280, 820)
        self.setMinimumSize(1060, 680)

        self._build_ui()
        self._wire_events()
        self._show_placeholder_rows()
        self._refresh_controls()

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(20)
        self._poll_timer.timeout.connect(self._poll_results)
        self._request_recompute()

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        theme = self.theme
        tokens = theme.tokens
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 17, 22, 14)
        root.setSpacing(9)

        head = QHBoxLayout()
        head.setSpacing(10)
        ico = QLabel()
        ico.setPixmap(pixmap("pencil", tokens["accent_text"], 22))
        head.addWidget(ico)
        titles = QVBoxLayout()
        titles.setSpacing(0)
        self.title_label = QLabel("批量重命名")
        self.title_label.setObjectName("dialogTitle")
        titles.addWidget(self.title_label)
        self.subtitle_label = QLabel("从原始文件名重新生成最终名称；确认前磁盘零改动，Esc 或取消不写入。")
        self.subtitle_label.setObjectName("dialogSubtitle")
        self.subtitle_label.setWordWrap(True)
        titles.addWidget(self.subtitle_label)
        head.addLayout(titles, 1)
        root.addLayout(head)

        self._metrics: dict[str, QLabel] = {}
        metric_specs = (
            ("will_rename", "将改名", "accent_text"),
            ("sync_subtitles", "同步字幕", "success"),
            ("manual_count", "手动指定", "accent_text"),
            ("conflict_count", "冲突", "warning"),
            ("excluded_count", "已排除", "text2"),
            ("blocked_count", "不可处理", "text2"),
        )
        stats = QHBoxLayout()
        stats.setSpacing(8)
        for key, caption, color in metric_specs:
            box = QFrame()
            box.setObjectName("cacheMetricBox")
            box_layout = QVBoxLayout(box)
            box_layout.setContentsMargins(11, 7, 11, 8)
            box_layout.setSpacing(0)
            cap = QLabel(caption)
            cap.setObjectName("cacheMetricLabel")
            val = QLabel("…")
            val.setObjectName("cacheBigValue")
            val.setStyleSheet(f"color: {theme.color(color)};")
            box_layout.addWidget(cap)
            box_layout.addWidget(val)
            self._metrics[key] = val
            stats.addWidget(box, 1)
        root.addLayout(stats)

        scope_text = f"范围：{self.scope_label} · {len(self.scope_items)} 个视频"
        if self.hidden_count > 0:
            scope_text += f" · 包含当前未显示的 {self.hidden_count} 个视频（已全部载入，可逐项核对）"
        self.scope_line = QLabel(scope_text)
        self.scope_line.setObjectName("settingsSummary")
        self.scope_line.setWordWrap(True)
        root.addWidget(self.scope_line)

        filters = QHBoxLayout()
        filters.setSpacing(8)
        self.search_edit = QLineEdit()
        self.search_edit.setObjectName("renameSearch")
        self.search_edit.setPlaceholderText("搜索番号或文件名")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setAccessibleName("搜索番号或文件名")
        self.search_edit.setMinimumWidth(190)
        filters.addWidget(self.search_edit, 1)
        self.status_combo = QComboBox()
        self.status_combo.setObjectName("renameStatusFilter")
        self.status_combo.setAccessibleName("按状态筛选")
        for key, label in STATUS_FILTERS:
            self.status_combo.addItem(label, key)
        self.status_combo.setMinimumWidth(124)
        filters.addWidget(self.status_combo)
        self.clear_filter_btn = QPushButton("清除筛选")
        self.clear_filter_btn.setProperty("role", "ghost")
        self.clear_filter_btn.setToolTip("显示当前范围的全部行，不会清除草稿或勾选")
        filters.addWidget(self.clear_filter_btn)
        filters.addSpacing(4)
        self.selected_label = QLabel("已选 0 行")
        self.selected_label.setObjectName("fieldLabel")
        filters.addWidget(self.selected_label)
        self.batch_combo = QComboBox()
        self.batch_combo.setObjectName("renameBatchVersion")
        self.batch_combo.setAccessibleName("批量设置版本")
        self.batch_combo.addItem("批量设置版本…", "__placeholder__")
        for value, label in VERSION_CHOICES:
            self.batch_combo.addItem(label, value)
        self.batch_combo.setMinimumWidth(142)
        self.batch_combo.setToolTip("只作用于当前明确选中的可见行；不会影响未选中、隐藏或未排序到的行")
        filters.addWidget(self.batch_combo)
        self.restore_btn = QPushButton("恢复自动识别")
        self.restore_btn.setProperty("role", "ghost")
        self.restore_btn.setToolTip("只重置选中行的版本草稿为自动识别，不改勾选、不改磁盘")
        filters.addWidget(self.restore_btn)
        self.clear_checked_btn = QPushButton("取消全选")
        self.clear_checked_btn.setProperty("role", "ghost")
        self.clear_checked_btn.setToolTip("一键取消全部勾选（含被筛选隐藏的行），保留所有手动版本草稿与预览")
        filters.addWidget(self.clear_checked_btn)
        root.addLayout(filters)

        self.model = RenameTableModel(theme, self)
        self.proxy = RenameFilterProxyModel(self)
        self.proxy.setSourceModel(self.model)
        self.table = RenameTableView()
        self.table.setObjectName("renameEditorTable")
        self.table.setModel(self.proxy)
        self.header = RenameHeaderView(theme, self.table)
        self.table.setHorizontalHeader(self.header)
        self.delegate = RenameDelegate(self, theme, self.table)
        self.table.setItemDelegate(self.delegate)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(False)
        self.table.setWordWrap(False)
        self.table.setMouseTracking(True)
        self.table.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.table.setCornerButtonEnabled(False)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(max(38, theme.density.single_height + 8))
        self.table.verticalHeader().setMinimumSectionSize(32)
        self.header.setSectionResizeMode(COL_CHECK, QHeaderView.ResizeMode.Fixed)
        self.header.resizeSection(COL_CHECK, 42)
        self.header.setSectionResizeMode(COL_ORIGINAL, QHeaderView.ResizeMode.Stretch)
        self.header.setSectionResizeMode(COL_VERSION, QHeaderView.ResizeMode.Fixed)
        self.header.resizeSection(COL_VERSION, 196)
        self.header.setSectionResizeMode(COL_TARGET, QHeaderView.ResizeMode.Stretch)
        self.header.setSectionResizeMode(COL_SUBTITLE, QHeaderView.ResizeMode.Interactive)
        self.header.resizeSection(COL_SUBTITLE, 210)
        self.header.setSectionResizeMode(COL_STATUS, QHeaderView.ResizeMode.Interactive)
        self.header.resizeSection(COL_STATUS, 270)
        root.addWidget(self.table, 1)

        self.warning_banner = QFrame()
        self.warning_banner.setObjectName("renameWarningBanner")
        banner_layout = QHBoxLayout(self.warning_banner)
        banner_layout.setContentsMargins(11, 8, 11, 8)
        self.warning_label = QLabel("")
        self.warning_label.setObjectName("renameWarningText")
        self.warning_label.setWordWrap(True)
        banner_layout.addWidget(self.warning_label)
        self.warning_banner.hide()
        root.addWidget(self.warning_banner)

        sync_row = QHBoxLayout()
        sync_row.setSpacing(10)
        self.sync_check = QCheckBox("同步重命名已有同名字幕")
        self.sync_check.setObjectName("renameSyncCheck")
        self.sync_check.setChecked(True)
        self.sync_check.setToolTip(
            "只在原视频所在目录精确查找“原主文件名 + .srt”（Windows 兼容 .SRT）；"
            "不处理语言后缀字幕、不同备注、其他目录或按番号猜测的字幕。"
        )
        sync_row.addWidget(self.sync_check)
        self.feedback_label = QLabel("")
        self.feedback_label.setObjectName("renameFeedback")
        self.feedback_label.setWordWrap(False)
        sync_row.addWidget(self.feedback_label, 1)
        self.compute_label = QLabel("")
        self.compute_label.setObjectName("renameComputing")
        sync_row.addWidget(self.compute_label)
        root.addLayout(sync_row)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self._cancel = QPushButton("取消，保持原样")
        self._cancel.setObjectName("renameCancel")
        self._cancel.setDefault(True)
        self._cancel.setAutoDefault(True)
        self._confirm = QPushButton("确认重命名")
        self._confirm.setObjectName("renameConfirm")
        self._confirm.setProperty("role", "primary")
        self._confirm.setDefault(False)
        self._confirm.setAutoDefault(False)
        buttons.addWidget(self._cancel)
        buttons.addWidget(self._confirm)
        root.addLayout(buttons)
        self.setTabOrder(self._cancel, self._confirm)

    def _wire_events(self) -> None:
        self.search_edit.textChanged.connect(self._on_filter_changed)
        self.status_combo.currentIndexChanged.connect(self._on_filter_changed)
        self.clear_filter_btn.clicked.connect(self._clear_filters)
        self.batch_combo.activated.connect(self._on_batch_version_activated)
        self.restore_btn.clicked.connect(self._restore_auto_for_selected)
        self.clear_checked_btn.clicked.connect(self._clear_all_checked)
        self.model.checkToggled.connect(self._on_check_toggled)
        self.table.selectionModel().selectionChanged.connect(self._on_selection_changed)
        self.table.customContextMenuRequested.connect(self._show_context_menu)
        self.table.escapePressed.connect(self.reject)
        self.header.toggleRequested.connect(self._toggle_header_checked)
        self.header.sectionClicked.connect(self._on_header_clicked)
        self._cancel.clicked.connect(self.reject)
        self._confirm.clicked.connect(self.accept)
        self.sync_check.toggled.connect(self._on_sync_toggled)
        self.theme.changed.connect(self._on_theme_changed)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._cancel.setFocus(Qt.FocusReason.OtherFocusReason)

    # ------------------------------------------------------------- plan state
    def _show_placeholder_rows(self) -> None:
        rows: list[RenameRow] = []
        for item in self.scope_items:
            path = Path(item.video)
            parsed = parse_original(path)
            row = RenameRow(
                key=path_key(path),
                source_video=path,
                code=parsed.code,
                original_name=path.name,
                auto_target=parsed.auto_target,
                auto_version=parsed.auto_version,
                target_video=None,
                manual_version=None,
                editable=False,
                original_has_chinese=parsed.has_chinese_marker,
                segment=parsed.segment,
                note=parsed.note,
            )
            row.status_key = "pending"
            row.status_text = "正在计算预览…"
            row.status_icon = "loader"
            row.status_tone = "accent"
            row.detail = "正在后台读取同目录字幕与目标占用情况，确认按钮在预览完成前保持禁用。"
            rows.append(row)
        self.model.set_rows(rows)
        self.header.set_check_state(Qt.CheckState.Unchecked)

    def _request_recompute(self) -> None:
        if self._closed:
            return
        self._generation += 1
        generation = self._generation
        self._computing = True
        self._compute_error = ""
        self._refresh_controls()
        request = PlanRequest(
            items=self._plan_items,
            versions=dict(self._versions),
            checked=dict(self._checked),
            excluded=dict(self._excluded),
            all_source_keys=self._known_source_keys,
            sync_subtitles=self._sync_enabled,
        )

        def worker() -> None:
            try:
                result: object = build_rename_plan(request)
            except Exception as exc:  # keep the dialog alive with a visible error
                result = exc
            self._results.put((generation, result))

        threading.Thread(target=worker, name="subtitle-rename-plan", daemon=True).start()
        self._poll_timer.start()

    def _poll_results(self) -> None:
        while True:
            try:
                generation, result = self._results.get_nowait()
            except queue.Empty:
                break
            if self._closed or generation != self._generation:
                continue  # discard a stale slow preview
            if isinstance(result, Exception):
                self._computing = False
                self.plan = None
                self._compute_error = str(result) or type(result).__name__
                self._refresh_controls()
            else:
                self._apply_plan(result)  # type: ignore[arg-type]
        if not self._computing:
            self._poll_timer.stop()

    def _apply_plan(self, plan: RenamePlan) -> None:
        if self._closed:
            return
        self._applying = True
        state = self._capture_view_state()
        self.plan = plan
        self._computing = False
        self._compute_error = ""
        for row in plan.rows:
            self._versions.setdefault(row.key, None)
            self._checked.setdefault(row.key, bool(row.checked))
            self._excluded.setdefault(row.key, bool(row.excluded_by_user))
        self.model.set_rows(list(plan.rows))
        self._apply_filter_and_sort()
        self._restore_view_state(state, use_focus=True)
        self._applying = False
        self._initial_focus_key = None
        self._refresh_controls()

    def _apply_filter_and_sort(self) -> None:
        self.proxy.set_criteria(
            self.search_edit.text().strip(), self.status_combo.currentData() or ""
        )
        if self._sort_column >= 0:
            self.proxy.sort(self._sort_column, self._sort_order)

    # ---------------------------------------------------------- view helpers
    def _visible_rows(self) -> list[RenameRow]:
        return self.proxy.visible_rows()

    def _row_for_view_index(self, index: QModelIndex) -> RenameRow | None:
        if not index.isValid():
            return None
        source = self.proxy.mapToSource(index)
        if not source.isValid() or not (0 <= source.row() < len(self.model.rows)):
            return None
        return self.model.rows[source.row()]

    def _row_by_key(self, key: str) -> RenameRow | None:
        row_index = self.model.row_for_key(key)
        if row_index < 0 or row_index >= len(self.model.rows):
            return None
        return self.model.rows[row_index]

    def _is_visible_key(self, key: str) -> bool:
        view_row = self.model.row_for_key(key)
        if view_row < 0:
            return False
        source_index = self.model.index(view_row, 0)
        proxy_index = self.proxy.mapFromSource(source_index)
        return proxy_index.isValid()

    def _selected_visible_keys(self) -> list[str]:
        selection_model = self.table.selectionModel()
        keys: list[str] = []
        for view_row, row in enumerate(self._visible_rows()):
            if selection_model.isRowSelected(view_row, QModelIndex()):
                keys.append(row.key)
        return keys

    def _current_key(self) -> str | None:
        index = self.table.currentIndex()
        if not index.isValid():
            return None
        row = self._row_for_view_index(index)
        return row.key if row is not None else None

    def _proxy_index_for_key(self, key: str) -> QModelIndex:
        source_row = self.model.row_for_key(key)
        if source_row < 0:
            return QModelIndex()
        return self.proxy.mapFromSource(self.model.index(source_row, 0))

    def _capture_view_state(self) -> dict:
        return {
            "selected": self._selected_visible_keys(),
            "current": self._current_key(),
            "v": self.table.verticalScrollBar().value(),
            "h": self.table.horizontalScrollBar().value(),
        }

    def _restore_view_state(self, state: dict, *, use_focus: bool = False) -> None:
        selection_model = self.table.selectionModel()
        selection_model.blockSignals(True)
        self.table.clearSelection()
        wanted = set(state.get("selected") or [])
        if use_focus and not wanted and self._initial_focus_key:
            wanted.add(self._initial_focus_key)
        first_index = QModelIndex()
        current_index = QModelIndex()
        for view_row, row in enumerate(self._visible_rows()):
            if row.key in wanted:
                index = self.proxy.index(view_row, 0)
                selection_model.select(
                    index,
                    QItemSelectionModel.SelectionFlag.Select
                    | QItemSelectionModel.SelectionFlag.Rows,
                )
                if not first_index.isValid():
                    first_index = index
                if row.key == state.get("current") or row.key == self._initial_focus_key:
                    current_index = index
        if current_index.isValid():
            selection_model.setCurrentIndex(current_index, QItemSelectionModel.SelectionFlag.NoUpdate)
        elif first_index.isValid():
            selection_model.setCurrentIndex(first_index, QItemSelectionModel.SelectionFlag.NoUpdate)
        selection_model.blockSignals(False)
        if first_index.isValid() and use_focus and self._initial_focus_key:
            self.table.scrollTo(first_index, QAbstractItemView.ScrollHint.PositionAtCenter)
        else:
            self.table.verticalScrollBar().setValue(int(state.get("v", 0)))
            self.table.horizontalScrollBar().setValue(int(state.get("h", 0)))
        self._on_selection_changed()

    def _apply_selection_keys(self, keys: set[str], current_key: str | None = None) -> None:
        selection_model = self.table.selectionModel()
        selection_model.blockSignals(True)
        self.table.clearSelection()
        first_index = QModelIndex()
        current_index = QModelIndex()
        for view_row, row in enumerate(self._visible_rows()):
            if row.key not in keys:
                continue
            index = self.proxy.index(view_row, 0)
            selection_model.select(
                index,
                QItemSelectionModel.SelectionFlag.Select
                | QItemSelectionModel.SelectionFlag.Rows,
            )
            if not first_index.isValid():
                first_index = index
            if current_key is not None and row.key == current_key:
                current_index = index
        if current_index.isValid():
            selection_model.setCurrentIndex(current_index, QItemSelectionModel.SelectionFlag.NoUpdate)
        elif first_index.isValid():
            selection_model.setCurrentIndex(first_index, QItemSelectionModel.SelectionFlag.NoUpdate)
        selection_model.blockSignals(False)
        self._on_selection_changed()

    def _selected_rows(self) -> list[RenameRow]:
        keys = set(self._selected_visible_keys())
        return [row for row in self._visible_rows() if row.key in keys]

    # ------------------------------------------------------------ view events
    def _on_selection_changed(self, *_args) -> None:
        if getattr(self, "_applying", False) or not hasattr(self, "selected_label"):
            return
        self._refresh_controls()

    def _on_filter_changed(self, *_args) -> None:
        if not hasattr(self, "proxy") or self.proxy is None:
            return
        state = self._capture_view_state()
        self._applying = True
        self._apply_filter_and_sort()
        visible_keys = {row.key for row in self._visible_rows()}
        kept = set(state.get("selected") or []) & visible_keys
        kept_current = state.get("current") if state.get("current") in kept else None
        self._apply_selection_keys(kept, kept_current)
        self._applying = False
        self._refresh_controls()

    def _clear_filters(self) -> None:
        self.search_edit.blockSignals(True)
        self.status_combo.blockSignals(True)
        self.search_edit.clear()
        self.status_combo.setCurrentIndex(0)
        self.search_edit.blockSignals(False)
        self.status_combo.blockSignals(False)
        self._on_filter_changed()

    def _on_header_clicked(self, column: int) -> None:
        if column == COL_CHECK:
            return
        if self._sort_column == column:
            order = (
                Qt.SortOrder.DescendingOrder
                if self._sort_order == Qt.SortOrder.AscendingOrder
                else Qt.SortOrder.AscendingOrder
            )
        else:
            column = column
            order = Qt.SortOrder.AscendingOrder
        state = self._capture_view_state()
        self._sort_column = column
        self._sort_order = order
        self.header.setSortIndicator(column, order)
        self._applying = True
        self.proxy.sort(column, order)
        self._apply_selection_keys(
            set(state.get("selected") or []),
            state.get("current"),
        )
        self._applying = False
        self._refresh_controls()

    def _on_theme_changed(self) -> None:
        self.model.refresh_all()
        self.header.update()
        self.update()

    # ---------------------------------------------------------- edit commands
    def _on_check_toggled(self, key: str, checked: bool) -> None:
        row = self._row_by_key(key)
        if row is None or not row.editable:
            return
        self._checked[key] = bool(checked)
        self._excluded[key] = not bool(checked)
        self._request_recompute()

    def _quick_set_version(self, key: str, version: str) -> None:
        row = self._row_by_key(key)
        if row is None or not row.editable:
            return
        if row.original_has_chinese:
            # C/UC rows intentionally use the full dropdown only.
            return
        self._set_manual_version(key, version)

    def _set_manual_version(self, key: str, version: str | None) -> None:
        row = self._row_by_key(key)
        if row is None or not row.editable or self._closed:
            return
        if version not in (None, *tuple(value for value, _ in VERSION_CHOICES)):
            return
        self._versions[key] = version
        if version is not None and not self._excluded.get(key, False):
            try:
                target = build_target_for_version(row.source_video, version)
            except Exception:
                target = None
            if target is not None and not same_spelling(target, row.source_video):
                self._checked[key] = True
                self._excluded[key] = False
        self._request_recompute()

    def _open_version_menu(self, key: str, global_pos: QPoint) -> None:
        row = self._row_by_key(key)
        if row is None or not row.editable or self._closed:
            return
        menu = QMenu(self)
        menu.setObjectName("renameVersionMenu")
        current = self._versions.get(key, None)
        for value, label in VERSION_CHOICES:
            action = QAction(label, menu)
            action.setCheckable(True)
            action.setChecked(current == value)
            action.triggered.connect(
                lambda checked=False, chosen=value: self._set_manual_version(key, chosen)
            )
            menu.addAction(action)
        menu.exec(global_pos)

    def _on_batch_version_activated(self, index: int) -> None:
        if self.batch_combo.itemData(index) == "__placeholder__":
            return
        value = self.batch_combo.itemData(index)
        if value not in tuple(item for item, _ in VERSION_CHOICES):
            return
        rows = [row for row in self._selected_rows() if row.editable]
        if not rows:
            return
        for row in rows:
            self._versions[row.key] = value
            if value is not None and not self._excluded.get(row.key, False):
                try:
                    target = build_target_for_version(row.source_video, value)
                except Exception:
                    target = None
                if target is not None and not same_spelling(target, row.source_video):
                    self._checked[row.key] = True
                    self._excluded[row.key] = False
        self.batch_combo.blockSignals(True)
        self.batch_combo.setCurrentIndex(0)
        self.batch_combo.blockSignals(False)
        self._request_recompute()

    def _restore_auto_for_selected(self) -> None:
        rows = [row for row in self._selected_rows() if row.editable]
        changed = False
        for row in rows:
            if self._versions.get(row.key, None) is not None:
                self._versions[row.key] = None
                changed = True
        if changed:
            self._request_recompute()

    def _clear_all_checked(self) -> None:
        keys = [row.key for row in self.model.rows if row.editable]
        for key in keys:
            self._checked[key] = False
            self._excluded[key] = True
        self.model.set_checked_immediate({key: False for key in keys})
        self._request_recompute()

    def _toggle_header_checked(self) -> None:
        rows = [row for row in self._visible_rows() if row.editable]
        if not rows:
            return
        states = {row.key: self._checked.get(row.key, row.checked) for row in rows}
        check = not all(states.values())
        mapping = {key: check for key in states}
        for row in rows:
            self._checked[row.key] = check
            self._excluded[row.key] = not check
        self.model.set_checked_immediate(mapping)
        self._request_recompute()

    def _on_sync_toggled(self, checked: bool) -> None:
        if not checked and self.plan is not None:
            # Rows that were unchecked only because automatic subtitle linking
            # was ambiguous become safe video-only actions now.  Include them
            # automatically unless the user explicitly excluded them; the
            # secondary confirmation makes the consequence visible.
            for row in self.plan.rows:
                if (
                    row.editable and not row.checked
                    and not self._excluded.get(row.key, False)
                    and row.target_video is not None
                    and not same_spelling(row.target_video, row.source_video)
                    and row.subtitle_state == "found"
                    and any(
                        ("联动" in message or "源字幕" in message or "目标主文件名" in message)
                        for message in row.conflict_messages
                    )
                ):
                    self._checked[row.key] = True
                    self._excluded[row.key] = False
        self._sync_enabled = bool(checked)
        if hasattr(self, "_poll_timer"):
            self._request_recompute()

    # -------------------------------------------------------------- controls
    def _visible_hidden_checked(self) -> tuple[int, int]:
        if self.plan is None:
            return 0, 0
        hidden_checked = 0
        hidden_executable = 0
        for row in self.plan.rows:
            if row.checked and not self._is_visible_key(row.key):
                hidden_checked += 1
                if row.would_execute:
                    hidden_executable += 1
        return hidden_checked, hidden_executable

    def _refresh_controls(self) -> None:
        plan = self.plan
        tokens = self.theme.tokens
        if plan is None:
            values = {key: ("…" if self._computing else "—") for key in self._metrics}
        else:
            values = {
                "will_rename": str(plan.will_rename),
                "sync_subtitles": str(plan.sync_subtitles),
                "manual_count": str(plan.manual_count),
                "conflict_count": str(plan.conflict_count),
                "excluded_count": str(plan.excluded_count),
                "blocked_count": str(plan.blocked_count),
            }
        for key, label in self._metrics.items():
            label.setText(values.get(key, "—"))

        selected = self._selected_rows()
        selected_editable = [row for row in selected if row.editable]
        self.selected_label.setText(f"已选 {len(selected)} 行")
        self.batch_combo.setEnabled(bool(selected_editable) and not self._closed)
        self.restore_btn.setEnabled(
            any(self._versions.get(row.key, None) is not None for row in selected_editable)
            and not self._closed
        )
        self.clear_checked_btn.setEnabled(
            any(row.checked for row in self.model.rows if row.editable) and not self._closed
        )
        self.clear_filter_btn.setEnabled(
            bool(self.search_edit.text().strip()) or self.status_combo.currentIndex() > 0
        )

        visible_editable = [row for row in self._visible_rows() if row.editable]
        states = [
            bool(self._checked.get(row.key, row.checked)) for row in visible_editable
        ]
        if not states or not any(states):
            header_state = Qt.CheckState.Unchecked
        elif all(states):
            header_state = Qt.CheckState.Checked
        else:
            header_state = Qt.CheckState.PartiallyChecked
        self.header.set_check_state(header_state)

        self._confirm.setEnabled(
            (not self._computing) and plan is not None and plan.will_rename > 0 and not self._closed
        )
        if self._computing:
            self._confirm.setText("正在计算预览…")
            self.compute_label.setText("正在计算预览…")
        elif self._compute_error:
            self._confirm.setText("确认重命名")
            self.compute_label.setText("预览计算失败")
        elif plan is not None:
            self._confirm.setText(f"确认重命名 {plan.will_rename} 个视频")
            self.compute_label.setText("预览已更新")
        else:
            self._confirm.setText("确认重命名")
            self.compute_label.setText("")

        parts: list[str] = []
        if self._compute_error:
            parts.append("预览计算失败：" + self._compute_error + "。可修改版本或筛选重试；当前无法确认执行。")
        if not self._sync_enabled:
            if plan is not None and plan.unsynced_affected > 0:
                parts.append(
                    f"已关闭同名 SRT 联动：{plan.unsynced_affected} 个将改名的视频存在同名字幕。"
                    "确认时需二次确认；字幕保留原名，可能导致视频无法自动加载字幕或与其他同名视频误关联。"
                )
            else:
                parts.append("已关闭同名 SRT 联动：本次不会重命名任何 .srt。")
        if plan is not None:
            removed = [row for row in plan.rows if row.editable and row.removes_chinese]
            if removed:
                parts.append(
                    f"已手动移除 {len(removed)} 项 C/UC 中文标记：这些视频将不再被识别为自带中文字幕，"
                    "请核对目标后缀与字幕归属。"
                )
            hidden_checked, hidden_executable = self._visible_hidden_checked()
            if hidden_checked > 0:
                parts.append(
                    f"另有 {hidden_checked} 个已勾选项目被当前筛选隐藏，其中 {hidden_executable} 个将实际执行（共 {plan.will_rename} 个视频）。"
                    "可点击“清除筛选”返回核对；确认时还会再次询问。"
                )
        self._apply_banner(parts)

    def _apply_banner(self, parts: list[str]) -> None:
        if parts:
            self.warning_label.setText("\n".join(parts))
            self.warning_banner.setStyleSheet(
                f"QFrame#renameWarningBanner {{ background: {self.theme.tokens['warning_soft']}; "
                f"border: 1px solid {self.theme.tokens['warning_border']}; border-radius: 6px; }}"
                f"QLabel#renameWarningText {{ color: {self.theme.tokens['text']}; font-size: {self.theme.density.small_px}px; }}"
            )
            self.warning_banner.show()
        else:
            self.warning_banner.hide()
            self.warning_label.clear()

    # ---------------------------------------------------------- footer actions
    def _unchecked_subtitle_keys(self) -> list[str]:
        if not self.plan:
            return []
        return [
            row.key for row in self.plan.rows
            if self._is_visible_key(row.key) and row.subtitle_state == "found"
            and row.target_video is not None
            and not same_spelling(row.target_video, row.source_video)
            and self._checked.get(row.key, row.checked)
        ]

    def accept(self) -> None:
        if self._closed or self._computing or self.plan is None:
            return
        if self.plan.will_rename <= 0:
            return
        hidden_checked, hidden_executable = self._visible_hidden_checked()
        if hidden_checked > 0:
            from PySide6.QtWidgets import QMessageBox
            answer = QMessageBox.question(
                self,
                "仍有已勾选的隐藏项",
                f"当前筛选隐藏了 {hidden_checked} 个已勾选项目，其中 {hidden_executable} 个将实际执行"
                f"（本次共重命名 {self.plan.will_rename} 个视频）。\n\n"
                "建议先点击“清除筛选”逐项核对。仍要连同这些隐藏项一起确认吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        if not self._sync_enabled and self.plan.unsynced_affected > 0:
            from PySide6.QtWidgets import QMessageBox
            answer = QMessageBox.warning(
                self,
                "确认仅改视频、不同步字幕",
                f"已关闭“同步重命名已有同名字幕”。\n\n"
                f"本次将改名的 {self.plan.will_rename} 个视频中，有 {self.plan.unsynced_affected} 个存在原同名字幕。\n"
                "这些字幕将保留原名，不会随视频改名；改名后的视频可能无法被播放器自动加载字幕，"
                "也可能与仍使用原文件名的其他视频误关联。\n\n"
                "确定只重命名视频、保留这些字幕吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        frozen = self.plan.freeze()
        if not frozen.tasks:
            return
        self.frozen_plan = frozen
        self._closed = True
        self._generation += 1
        self._poll_timer.stop()
        super().accept()

    def reject(self) -> None:
        self._closed = True
        self._generation += 1
        if hasattr(self, "_poll_timer"):
            self._poll_timer.stop()
        super().reject()

    def closeEvent(self, event) -> None:
        self._closed = True
        self._generation += 1
        if hasattr(self, "_poll_timer"):
            self._poll_timer.stop()
        super().closeEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.reject()
            event.accept()
            return
        super().keyPressEvent(event)

    # -------------------------------------------------------------- context menu
    def _show_context_menu(self, point: QPoint) -> None:
        index = self.table.indexAt(point)
        if not index.isValid():
            return
        row = self._row_for_view_index(index)
        if row is None:
            return
        selected_keys = set(self._selected_visible_keys())
        if row.key not in selected_keys:
            self._apply_selection_keys({row.key}, row.key)
            selected_keys = {row.key}
        else:
            current_proxy = self._proxy_index_for_key(row.key)
            if current_proxy.isValid():
                self.table.selectionModel().setCurrentIndex(
                    current_proxy, QItemSelectionModel.SelectionFlag.NoUpdate
                )
        menu = QMenu(self)
        open_action = QAction(icon("play", self.theme.tokens["text2"], 15), "用默认播放器打开", menu)
        open_action.triggered.connect(lambda: self._open_default_player(row))
        menu.addAction(open_action)
        reveal_action = QAction(icon("folderOpen", self.theme.tokens["text2"], 15), "打开文件所在位置", menu)
        reveal_action.triggered.connect(lambda: self._reveal_in_explorer(row))
        menu.addAction(reveal_action)
        menu.addSeparator()
        restore_action = QAction(icon("refresh", self.theme.tokens["text2"], 15), "恢复自动识别", menu)
        restore_action.setEnabled(any(
            self._versions.get(key, None) is not None for key in selected_keys
        ))
        restore_action.triggered.connect(self._restore_auto_for_selected)
        menu.addAction(restore_action)
        menu.popup(self.table.viewport().mapToGlobal(point))

    def _set_feedback(self, text: str) -> None:
        self.feedback_label.setText(text)
        self._restore_feedback_timer.start()

    def _open_default_player(self, row: RenameRow) -> None:
        # Always the real on-disk source path; never the not-yet-created target.
        if not row.source_video.is_file():
            self._set_feedback("原文件不存在，无法用默认播放器打开：" + row.source_video.name)
            return
        opened = QDesktopServices.openUrl(QUrl.fromLocalFile(str(row.source_video)))
        self._set_feedback("已请求用默认播放器打开原文件" if opened else "无法调用默认播放器")

    def _reveal_in_explorer(self, row: RenameRow) -> None:
        worker = RevealLocationWorker(row.source_video)
        self._location_workers.add(worker)
        worker.finished.connect(lambda result, w=worker: self._on_location_finished(w, result))
        threading.Thread(target=worker.run, name="subtitle-rename-reveal", daemon=True).start()
        self._set_feedback("正在资源管理器中定位原文件…")

    def _on_location_finished(self, worker, result) -> None:
        self._location_workers.discard(worker)
        if self._closed or result is None:
            return
        self._set_feedback(result.message)

    @property
    def targets(self) -> list[RenameRow]:
        """Compatibility view: the rows currently selected for execution."""

        if self.plan is None:
            return []
        return [row for row in self.plan.rows if row.would_execute]

    @property
    def rows(self) -> tuple[RenameRow, ...]:
        return self.plan.rows if self.plan is not None else tuple(self.model.rows)


class RenameReportDialog(QDialog):
    """Non-modal failure/manual-review report with a clipboard-ready copy button."""

    def __init__(self, theme: ThemeManager, report: RenameExecutionReport, parent=None):
        super().__init__(parent)
        self.theme = theme
        self.report = report
        self.setObjectName("renameReportDialog")
        self.setWindowTitle("重命名结果明细")
        self.setModal(False)
        self.resize(900, 650)
        self.setMinimumSize(720, 480)
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 14)
        root.setSpacing(9)
        head = QHBoxLayout()
        head.setSpacing(10)
        ico = QLabel()
        ico.setPixmap(pixmap("alertTriangle", theme.tokens["warning"] if report.manual_review else theme.tokens["error"], 22))
        head.addWidget(ico)
        titles = QVBoxLayout()
        titles.setSpacing(0)
        title = QLabel("重命名结果明细")
        title.setObjectName("dialogTitle")
        titles.addWidget(title)
        summary = QLabel(
            f"成功视频 {report.succeeded_videos} · 成功字幕 {report.succeeded_subtitles} · "
            f"冲突跳过 {report.conflict_skipped} · 失败 {report.failed} · 需人工检查 {report.manual_review}"
        )
        summary.setObjectName("dialogSubtitle")
        titles.addWidget(summary)
        head.addLayout(titles, 1)
        root.addLayout(head)
        note = QLabel(
            "请核对下列源/目标路径、已完成步骤与原因。状态不明的文件不要继续批量操作；"
            "可先确认路径或重新扫描。文本可直接选择，也可一键复制全部明细。"
        )
        note.setObjectName("settingsSummary")
        note.setWordWrap(True)
        root.addWidget(note)
        self.text = QPlainTextEdit()
        self.text.setObjectName("renameReportText")
        self.text.setReadOnly(True)
        self.text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.text.setPlainText(format_execution_report(report))
        root.addWidget(self.text, 1)
        footer = QHBoxLayout()
        self.feedback = QLabel("")
        self.feedback.setObjectName("inspMuted")
        footer.addWidget(self.feedback, 1)
        self.copy_button = QPushButton("复制全部明细")
        self.copy_button.clicked.connect(self._copy_all)
        self.close_button = QPushButton("关闭")
        self.close_button.clicked.connect(self.reject)
        self.close_button.setDefault(True)
        footer.addWidget(self.copy_button)
        footer.addWidget(self.close_button)
        root.addLayout(footer)

    def _copy_all(self) -> None:
        QApplication.clipboard().setText(self.text.toPlainText())
        self.feedback.setText("已复制全部明细（含路径、步骤和原因）")
