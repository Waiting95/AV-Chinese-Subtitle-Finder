"""Custom-painted table rows: no per-row QWidgets, proper DPI-aware text and icons."""

from __future__ import annotations

from PySide6.QtCore import QModelIndex, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QStyle, QStyleOptionViewItem, QStyledItemDelegate

from .theme_manager import ThemeManager
from .icons import pixmap
from .models import (
    COL_CODE, COL_MODE, COL_NORMALIZED, COL_ORIGINAL, COL_RENAME, COL_STATUS, COL_SPACER,
    file_processing_display, normalized_name, query_display, subtitle_display,
)


TONE_TOKEN = {
    "success": "success", "warning": "warning", "error": "error", "info": "info",
    "muted": "text2", "cyan": "cyan", "orange": "orange", "accent": "accent_text",
    "cache": "cache",
}


class VideoItemDelegate(QStyledItemDelegate):
    def __init__(self, theme: ThemeManager, parent=None):
        super().__init__(parent)
        self.theme = theme

    def _font(self, px: int, weight: int = 400, mono: bool = False) -> QFont:
        if mono:
            family = ""
            for candidate in ("Cascadia Mono", "Consolas", "Microsoft YaHei UI"):
                # Qt falls back automatically if the first family is absent.
                family = candidate
                break
            font = QFont(family)
        else:
            font = QFont(self.theme.app.font())
        font.setPixelSize(px)
        font.setWeight(QFont.Weight(weight))
        return font

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        d = self.theme.density
        return QSize(option.rect.width(), d.single_height)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        model = index.model()
        source = index
        if hasattr(model, "mapToSource"):
            source = model.mapToSource(index)
        table_model = source.model()
        item = table_model.items[source.row()]
        rect = option.rect
        t = self.theme.tokens
        d = self.theme.density
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hover = bool(option.state & QStyle.StateFlag.State_MouseOver)
        if selected:
            painter.fillRect(rect, QColor(t["bg_selected"]))
        elif hover:
            painter.fillRect(rect, QColor(t["bg_row_hover"]))
        else:
            painter.fillRect(rect, QColor(t["bg_panel"]))

        if selected and source.column() == COL_CODE:
            painter.fillRect(rect.left(), rect.top(), 2, rect.height(), QColor(t["accent"]))

        bottom = QColor(t["border_soft"])
        painter.setPen(QPen(bottom, 1))
        painter.drawLine(rect.left(), rect.bottom(), rect.right(), rect.bottom())
        col = source.column()
        left = rect.left() + 10
        top = rect.top()
        height = rect.height()
        clip = QRectF(left, top, max(0, rect.width() - 19), height)
        painter.setClipRect(clip)

        if col == COL_SPACER:
            if selected and source.column() == 0:
                pass
        elif col == COL_CODE:
            font = self._font(d.font_px, 500, mono=True)
            fm = QFontMetrics(font)
            text = item.code or "未识别"
            painter.setFont(font)
            painter.setPen(QColor(t["text"] if item.code else t["text3"]))
            painter.drawText(clip, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), fm.elidedText(text, Qt.TextElideMode.ElideMiddle, int(clip.width())))
        elif col in (COL_ORIGINAL, COL_NORMALIZED):
            self._paint_file(painter, clip, item, col, table_model.display_mode, t, d)
        elif col == COL_RENAME:
            text, tone, icon_name = file_processing_display(item)
            self._paint_icon_text(painter, clip, tone, icon_name, text, t, d, small=True)
        elif col == COL_MODE:
            text, tone, icon_name = query_display(item)
            self._paint_icon_text(painter, clip, tone, icon_name, text, t, d, small=True)
        elif col == COL_STATUS:
            text, tone, icon_name = subtitle_display(item)
            self._paint_icon_text(painter, clip, tone, icon_name, text, t, d, small=False)

        # Keyboard current-cell outline: unobtrusive but visible on both themes.
        if option.state & QStyle.StateFlag.State_HasFocus and source.column() not in (COL_SPACER,):
            painter.setClipping(False)
            painter.setPen(QPen(QColor(t["accent"]), 1))
            painter.drawRect(rect.adjusted(0, 0, -1, -1))
        painter.restore()

    def _paint_icon_text(self, painter, clip, tone, icon_name, text, t, d, small):
        color = t.get(TONE_TOKEN.get(tone, "text2"), t["text2"])
        text_left = clip.left()
        if icon_name:
            ico = pixmap(icon_name, color, 14)
            painter.drawPixmap(int(clip.left()), int(clip.center().y() - 7), ico)
            text_left = clip.left() + 20
        px = d.small_px if small else max(d.small_px, d.font_px - 1)
        font = self._font(px, 400)
        fm = QFontMetrics(font)
        painter.setFont(font)
        painter.setPen(QColor(color))
        text_rect = QRectF(text_left, clip.top(), max(0, clip.width() - (text_left - clip.left())), clip.height())
        elided = fm.elidedText(text, Qt.TextElideMode.ElideRight, int(text_rect.width()))
        painter.drawText(text_rect, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), elided)

    def _paint_file(self, painter, clip, item, col, display_mode, t, d):
        original = item.video.name
        norm = item.normalized.name if item.normalized is not None else None
        changed = bool(norm is not None and norm != original)
        conflict = (item.normalize_status or "").startswith("冲突")
        if display_mode == "compare" and col == COL_ORIGINAL:
            font = self._font(d.font_px - 1, 400)
            painter.setFont(font)
            painter.setPen(QColor(t["text2"] if changed else t["text"]))
            fm = QFontMetrics(font)
            painter.drawText(clip, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), fm.elidedText(original, Qt.TextElideMode.ElideMiddle, int(clip.width())))
            return
        if display_mode == "compare" and col == COL_NORMALIZED:
            font = self._font(d.font_px, 500 if changed else 400)
            painter.setFont(font)
            fm = QFontMetrics(font)
            if norm is None:
                painter.setPen(QColor(t["text3"]))
                text = "未识别"
            else:
                painter.setPen(QColor(t["orange"] if conflict and changed else (t["accent_text"] if changed else t["text"])))
                text = norm
            painter.drawText(clip, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), fm.elidedText(text, Qt.TextElideMode.ElideMiddle, int(clip.width())))
            return
        # Compact column. Old name -> target as two lines when normalization changes it.
        if changed:
            font_top = self._font(d.small_px, 400)
            fm_top = QFontMetrics(font_top)
            top_rect = QRectF(clip.left(), clip.top() + 3, clip.width(), (clip.height() - 2) / 2)
            painter.setFont(font_top)
            painter.setPen(QColor(t["text2"]))
            painter.drawText(top_rect, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), fm_top.elidedText(original, Qt.TextElideMode.ElideMiddle, int(clip.width())))
            bottom_rect = QRectF(clip.left(), clip.center().y() - 1, clip.width(), clip.height() / 2 - 2)
            font = self._font(d.font_px, 500)
            fm = QFontMetrics(font)
            painter.setFont(font)
            painter.setPen(QColor(t["orange"] if conflict else t["accent_text"]))
            arrow = pixmap("arrowRight", t["text3"], 12)
            painter.drawPixmap(int(clip.left()), int(bottom_rect.center().y() - 6), arrow)
            text_clip = bottom_rect.adjusted(16, 0, 0, 0)
            painter.drawText(text_clip, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), fm.elidedText(norm or "未识别", Qt.TextElideMode.ElideMiddle, int(text_clip.width())))
        else:
            font = self._font(d.font_px, 400)
            painter.setFont(font)
            painter.setPen(QColor(t["text"] if norm is not None else t["text3"]))
            fm = QFontMetrics(font)
            painter.drawText(clip, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), fm.elidedText(original, Qt.TextElideMode.ElideMiddle, int(clip.width())))
