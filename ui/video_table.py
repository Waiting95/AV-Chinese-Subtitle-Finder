"""QTableView subclass for D's keyboard-first, data-dense file table."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import QAbstractItemView, QHeaderView, QTableView

from .delegates import VideoItemDelegate
from .models import COL_ORIGINAL, COL_SPACER, VideoFilterProxyModel, VideoTableModel
from .theme_manager import ThemeManager


class VideoTableView(QTableView):
    viewportResized = Signal()
    copyRequested = Signal()
    viewRequested = Signal()
    locateRequested = Signal()

    def __init__(self, model: VideoTableModel, proxy: VideoFilterProxyModel, theme: ThemeManager, parent=None):
        super().__init__(parent)
        self.setObjectName("videoTable")
        self._model = model
        self._proxy = proxy
        self.theme = theme
        self.setModel(proxy)
        self.setItemDelegate(VideoItemDelegate(theme, self))
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setShowGrid(False)
        self.setAlternatingRowColors(False)
        self.setWordWrap(False)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCornerButtonEnabled(False)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.verticalHeader().hide()
        self.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        self.verticalHeader().setMinimumSectionSize(20)
        self.horizontalHeader().setSectionsClickable(True)
        self.horizontalHeader().setHighlightSections(False)
        self.horizontalHeader().setSectionsMovable(False)
        self.horizontalHeader().setStretchLastSection(False)
        self.horizontalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.horizontalHeader().setMinimumSectionSize(56)
        self.setMinimumHeight(160)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.viewportResized.emit()

    def keyPressEvent(self, event) -> None:
        if event.matches(QKeySequence.StandardKey.Copy) or event.matches(QKeySequence.StandardKey.SelectAll):
            if event.matches(QKeySequence.StandardKey.Copy):
                self.copyRequested.emit()
            else:
                self.selectAll()
            event.accept()
            return
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                self.locateRequested.emit()
            else:
                self.viewRequested.emit()
            event.accept(); return
        super().keyPressEvent(event)

    def refresh_row_heights(self) -> None:
        d = self.theme.density
        vh = self.verticalHeader()
        if self._model.display_mode != "compact":
            for row in range(self._proxy.rowCount()):
                if vh.sectionSize(row) != d.single_height:
                    self.setRowHeight(row, d.single_height)
            return
        proxy = self._proxy
        source = self._model
        for row in range(proxy.rowCount()):
            idx = proxy.index(row, COL_ORIGINAL)
            mapped = proxy.mapToSource(idx)
            item = source.items[mapped.row()]
            two = bool(item.normalized is not None and item.normalized.name != item.video.name)
            target = d.double_height if two else d.single_height
            if vh.sectionSize(row) != target:
                self.setRowHeight(row, target)
