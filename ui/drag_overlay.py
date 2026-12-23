"""Drag-to-import overlay for the Studio workbench (v2.0.2)."""

from __future__ import annotations

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from import_sources import DragSummary
from .icons import pixmap
from .theme_manager import ThemeManager


class DragOverlay(QWidget):
    """Full-workspace, click-through drop preview.

    Only presentation lives here.  Counts are the top-level lexical summary;
    no directory scanning, stat call or network request happens on hover.
    """

    def __init__(self, parent: QWidget, theme: ThemeManager):
        super().__init__(parent)
        self.theme = theme
        self.setObjectName("dragOverlay")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._summary = DragSummary(0, 0, 0)
        self._append = False
        self.hide()

        self.content = QWidget(self)
        self.content.setObjectName("dropContent")
        self.content.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        layout = QVBoxLayout(self.content)
        layout.setContentsMargins(36, 30, 36, 30)
        layout.setSpacing(7)
        self.icon_well = QLabel()
        self.icon_well.setObjectName("dropIconWell")
        self.icon_well.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.icon_well.setFixedSize(80, 80)
        layout.addWidget(self.icon_well, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addSpacing(8)
        self.title_label = QLabel()
        self.title_label.setObjectName("dropTitle")
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.title_label)
        self.counts_label = QLabel()
        self.counts_label.setObjectName("dropCounts")
        self.counts_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.counts_label)
        layout.addSpacing(9)
        self.action_label = QLabel()
        self.action_label.setObjectName("dropAction")
        self.action_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.action_label)
        self.hint_label = QLabel()
        self.hint_label.setObjectName("dropHint")
        self.hint_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hint_label.setWordWrap(True)
        layout.addWidget(self.hint_label)
        layout.addStretch(1)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(28, 28, 28, 28)
        outer.addStretch(1)
        outer.addWidget(self.content, 0, Qt.AlignmentFlag.AlignHCenter)
        outer.addStretch(1)
        self._sync_geometry()
        self._refresh()

    @property
    def append_mode(self) -> bool:
        return self._append

    @property
    def summary(self) -> DragSummary:
        return self._summary

    def _sync_geometry(self) -> None:
        parent = self.parentWidget()
        if parent is not None:
            self.setGeometry(parent.rect())
        width = max(560, min(760, int(max(600, self.width()) * 0.48)))
        height = 372
        if self.height() and self.height() < height + 56:
            height = max(310, self.height() - 56)
        self.content.setFixedSize(width, height)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_geometry()

    def show_payload(self, summary: DragSummary, append: bool) -> None:
        self._summary = summary
        self._append = bool(append)
        self._sync_geometry()
        self._refresh()
        self.show()
        self.raise_()

    def set_append_mode(self, append: bool) -> None:
        append = bool(append)
        if append != self._append:
            self._append = append
            self._refresh()

    @staticmethod
    def _counts_text(summary: DragSummary) -> str:
        parts = []
        if summary.videos:
            parts.append(f"{summary.videos} 个视频")
        if summary.folders:
            parts.append(f"{summary.folders} 个文件夹")
        if summary.ignored:
            parts.append(f"忽略 {summary.ignored} 个")
        return " · ".join(parts) or "未找到可导入项目"

    def _refresh(self) -> None:
        tokens = self.theme.tokens
        if self._append:
            self.icon_well.setPixmap(pixmap("plus", tokens["accent_text"], 44))
            self.title_label.setText("松开以追加视频")
            self.action_label.setText("保留现有列表，自动去重")
            self.hint_label.setText("松开 Ctrl 将恢复为替换当前列表")
        else:
            self.icon_well.setPixmap(pixmap("arrowDown", tokens["accent_text"], 44))
            self.title_label.setText("松开以导入视频")
            self.action_label.setText("将替换当前工作列表")
            self.hint_label.setText("按住 Ctrl 可追加到当前列表")
        self.counts_label.setText(self._counts_text(self._summary))
        self.setAccessibleName(
            self.title_label.text() + "，" + self.counts_label.text() + "，" + self.action_label.text()
        )
        self.setAccessibleDescription(self.hint_label.text())
        self.update()

    def refresh_theme(self) -> None:
        self._refresh()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        tokens = self.theme.tokens
        dim = QColor(tokens["bg_window"])
        dim.setAlpha(236)
        painter.fillRect(self.rect(), dim)
        card = QRectF(self.content.geometry()).adjusted(1, 1, -1, -1)
        path = QPainterPath()
        path.addRoundedRect(card, 12, 12)
        fill = QColor(tokens["bg_panel"])
        fill.setAlpha(250)
        painter.fillPath(path, fill)
        pen = QPen(QColor(tokens["accent"]), 2.0, Qt.PenStyle.DashLine)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(card, 12, 12)
        painter.end()
