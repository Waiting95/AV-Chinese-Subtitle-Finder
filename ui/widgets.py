"""Studio-native widgets: custom-painted navigation, task ring and cache summary."""

from __future__ import annotations

from PySide6.QtCore import QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractButton, QCheckBox, QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton,
    QScrollArea, QSizePolicy, QToolButton, QVBoxLayout, QWidget,
)

from .icons import icon, pixmap
from .models import FILTER_DEFS
from .theme_manager import ThemeManager


def clear_layout(layout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        child = item.layout()
        if widget is not None:
            widget.setParent(None)
            widget.deleteLater()
        elif child is not None:
            clear_layout(child)


def label(text: str = "", role: str | None = None, object_name: str | None = None, wrap: bool = False) -> QLabel:
    lab = QLabel(text)
    if role:
        lab.setProperty("role", role)
    if object_name:
        lab.setObjectName(object_name)
    lab.setWordWrap(wrap)
    lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse) if wrap else None
    return lab


class ToggleSwitch(QCheckBox):
    """A real QCheckBox with a labelled switch painted from theme tokens.

    It keeps the existing checked/toggled signals and accessibility role while
    making on/off state visible at a glance: violet track + right knob when on,
    grey track + left knob when off. The full area, including the label, is a
    click target; Tab and Space use QCheckBox's native keyboard behaviour.
    """

    TRACK_WIDTH = 34
    TRACK_HEIGHT = 20
    KNOB = 16
    LABEL_GAP = 9

    def __init__(self, text: str, theme: ThemeManager, parent=None):
        super().__init__(text, parent)
        self.theme = theme
        self.setObjectName("recursiveSwitch")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setAccessibleName(text)
        self.setAccessibleDescription("切换后扫描时是否包含子文件夹；空格可切换")
        self.setToolTip("开启后扫描会包含子文件夹；关闭时只扫描当前目录")
        self.theme.changed.connect(self._theme_changed)

    def _theme_changed(self) -> None:
        self.updateGeometry()
        self.update()

    def hitButton(self, pos) -> bool:
        return self.rect().contains(pos)

    def sizeHint(self) -> QSize:
        fm = QFontMetrics(self.theme.app.font())
        return QSize(self.TRACK_WIDTH + self.LABEL_GAP + fm.horizontalAdvance(self.text()) + 12, 36)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def enterEvent(self, event) -> None:
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:
        t = self.theme.tokens
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        h = self.height()
        top = (h - self.TRACK_HEIGHT) / 2
        track = QRectF(0.5, top, self.TRACK_WIDTH, self.TRACK_HEIGHT)
        enabled = self.isEnabled()
        checked = self.isChecked()
        if not enabled:
            track_color = t["muted_soft"]
            knob_color = t["disabled_text"]
            text_color = t["disabled_text"]
        else:
            if checked:
                track_color = t["accent_hover"] if self.underMouse() else t["accent"]
                knob_color = t["accent_ink"]
            else:
                track_color = t["switch_off_hover"] if self.underMouse() else t["switch_off"]
                knob_color = t["text"]
            text_color = t["text"] if checked else t["text2"]
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(track_color))
        p.drawRoundedRect(track, self.TRACK_HEIGHT / 2, self.TRACK_HEIGHT / 2)
        knob_top = top + (self.TRACK_HEIGHT - self.KNOB) / 2
        knob_left = (self.TRACK_WIDTH - self.KNOB - 2) if checked else 2
        p.setBrush(QColor(knob_color))
        p.drawEllipse(QRectF(knob_left, knob_top, self.KNOB, self.KNOB))
        font = QFont(self.theme.app.font())
        p.setFont(font)
        p.setPen(QColor(text_color))
        text_rect = self.rect().adjusted(self.TRACK_WIDTH + self.LABEL_GAP, 0, -2, 0)
        fm = QFontMetrics(font)
        p.drawText(text_rect, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                   fm.elidedText(self.text(), Qt.TextElideMode.ElideRight, text_rect.width()))
        if self.hasFocus() and enabled:
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(t["focus"]), 1.5))
            p.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 7, 7)
        p.end()


class NavButton(QAbstractButton):
    def __init__(self, key: str, label_text: str, icon_name: str, theme: ThemeManager, parent=None):
        super().__init__(parent)
        self.key = key
        self.label_text = label_text
        self.icon_name = icon_name
        self.theme = theme
        self.count = 0
        self.collapsed = False
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(theme.density.nav_height)
        self.theme.changed.connect(self._theme_changed)

    def _theme_changed(self) -> None:
        self.setFixedHeight(self.theme.density.nav_height)
        self.updateGeometry()
        self.update()

    def set_count(self, count: int) -> None:
        self.count = int(count)
        text = f"{self.label_text}（{self.count}）"
        self.setToolTip(text)
        self.setAccessibleName(text)
        self.update()

    def set_collapsed(self, collapsed: bool) -> None:
        self.collapsed = collapsed
        self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:
        return QSize(164 if not self.collapsed else 40, self.theme.density.nav_height)

    def enterEvent(self, event) -> None:
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:
        t = self.theme.tokens
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        checked = self.isChecked()
        if checked:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(t["bg_selected"]))
            p.drawRoundedRect(r, 6, 6)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(t["accent"]))
            p.drawRoundedRect(QRectF(r.left(), r.top() + 7, 2.4, r.height() - 14), 1.2, 1.2)
        elif self.underMouse():
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(t["bg_hover"]))
            p.drawRoundedRect(r, 6, 6)
        size = 18
        color = t["accent_text"] if checked else t["text2"]
        ico = pixmap(self.icon_name, color, size)
        if self.collapsed:
            p.drawPixmap(int(self.width() / 2 - size / 2), int(self.height() / 2 - size / 2), ico)
        else:
            p.drawPixmap(12, int(self.height() / 2 - size / 2), ico)
            font = QFont(self.theme.app.font())
            font.setPixelSize(max(10, self.theme.density.font_px - 1))
            font.setWeight(QFont.Weight.DemiBold if checked else QFont.Weight.Normal)
            p.setFont(font)
            p.setPen(QColor(t["text"] if checked else t["text2"]))
            fm = QFontMetrics(font)
            count_text = str(self.count)
            count_font = QFont("Cascadia Mono")
            count_font.setPixelSize(self.theme.density.small_px)
            cfm = QFontMetrics(count_font)
            count_w = cfm.horizontalAdvance(count_text)
            label_right = self.width() - 12 - count_w - 8
            p.drawText(QRectF(35, 0, max(0, label_right - 35), self.height()), int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), fm.elidedText(self.label_text, Qt.TextElideMode.ElideRight, max(0, int(label_right - 35))))
            p.setFont(count_font)
            p.setPen(QColor(t["accent_text"] if checked else t["text3"]))
            p.drawText(QRectF(self.width() - 12 - count_w, 0, count_w + 1, self.height()), int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter), count_text)
        if self.hasFocus():
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(t["focus"]), 1))
            p.drawRoundedRect(r.adjusted(1.5, 1.5, -1.5, -1.5), 5, 5)
        p.end()


class RingProgress(QWidget):
    def __init__(self, theme: ThemeManager, parent=None):
        super().__init__(parent)
        self.theme = theme
        self.percent = 0.0
        self.tone = "accent"
        self.compact = False
        self._diameter = 50
        self._expanded_diameter = 50
        self.setFixedSize(self._diameter, self._diameter)
        self.setAccessibleName("当前任务进度")

    def set_compact(self, compact: bool) -> None:
        self.compact = compact
        self._diameter = 42 if compact else self._expanded_diameter
        self.setFixedSize(self._diameter, self._diameter)
        self.update()

    def set_expanded_diameter(self, diameter: int) -> None:
        self._expanded_diameter = int(diameter)
        if not self.compact:
            self._diameter = self._expanded_diameter
            self.setFixedSize(self._diameter, self._diameter)
            self.update()

    def set_progress(self, percent: float, tone: str) -> None:
        self.percent = max(0.0, min(100.0, float(percent)))
        self.tone = tone
        self.setAccessibleName(f"当前任务进度 {round(self.percent)}%")
        self.update()

    def paintEvent(self, event) -> None:
        t = self.theme.tokens
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        width = 6.0 if not self.compact else 4.5
        rect = QRectF(width / 2 + 0.5, width / 2 + 0.5, self.width() - width - 1, self.height() - width - 1)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(t["accent_soft"]), width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawEllipse(rect)
        color = {
            "success": t["success"], "warning": t["warning"], "error": t["error"],
            "muted": t["muted"], "accent": t["accent"], "cyan": t["cyan"],
        }.get(self.tone, t["accent"])
        if self.percent > 0:
            p.setPen(QPen(QColor(color), width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawArc(rect, 90 * 16, int(-self.percent * 3.6 * 16))
        if not self.compact:
            font = QFont(self.theme.app.font())
            px = max(11, min(self.theme.density.font_px + 9, self._diameter - 17))
            font.setPixelSize(px)
            font.setWeight(QFont.Weight.DemiBold)
            metrics = QFontMetrics(font)
            while px > 10 and metrics.horizontalAdvance("100%") > self._diameter - 10:
                px -= 1
                font.setPixelSize(px)
                metrics = QFontMetrics(font)
            p.setFont(font)
            p.setPen(QColor(t["text"]))
            if self._diameter >= 64:
                p.drawText(self.rect().adjusted(0, -7, 0, -7), int(Qt.AlignmentFlag.AlignCenter), f"{round(self.percent)}%")
                small = QFont(self.theme.app.font())
                small.setPixelSize(max(9, self.theme.density.micro_px))
                p.setFont(small)
                p.setPen(QColor(t["text3"]))
                p.drawText(self.rect().adjusted(0, 22, 0, 22), int(Qt.AlignmentFlag.AlignCenter), "已完成")
            else:
                p.drawText(self.rect(), int(Qt.AlignmentFlag.AlignCenter), f"{round(self.percent)}%")
        p.end()


class TaskPanel(QFrame):
    def __init__(self, theme: ThemeManager, parent=None):
        super().__init__(parent)
        self.theme = theme
        self.compact = False
        self.setObjectName("taskPanel")
        self.root = QVBoxLayout(self)
        self.root.setContentsMargins(7, 8, 7, 9)
        self.root.setSpacing(6)

        self.header = QWidget()
        self.head_layout = QHBoxLayout(self.header)
        self.head_layout.setContentsMargins(0, 0, 0, 0)
        self.head_layout.setSpacing(6)
        self.title = QLabel("当前任务")
        self.title.setProperty("role", "secondary")
        f = self.theme.app.font()
        f.setPixelSize(theme.density.small_px)
        f.setWeight(QFont.Weight.DemiBold)
        self.title.setFont(f)
        self.state_label = QLabel("未开始")
        self.state_label.setObjectName("taskStateLabel")
        self.state_label.setProperty("state", "idle")
        self.head_layout.addWidget(self.title)
        self.head_layout.addStretch(1)
        self.head_layout.addWidget(self.state_label)
        self.root.addWidget(self.header)

        self.progress_row = QWidget()
        self.progress_layout = QHBoxLayout(self.progress_row)
        self.progress_layout.setContentsMargins(0, 1, 0, 1)
        self.progress_layout.setSpacing(6)
        self.ring = RingProgress(theme)
        self.progress_layout.addWidget(self.ring, 0, Qt.AlignmentFlag.AlignVCenter)
        self.quick = QWidget()
        self.quick_layout = QGridLayout(self.quick)
        self.quick_layout.setContentsMargins(0, 0, 0, 0)
        self.quick_layout.setHorizontalSpacing(2)
        self.quick_layout.setVerticalSpacing(5)
        self.quick_values: list[tuple[QLabel, QLabel]] = []
        for row, (caption, value) in enumerate((("已完成", "0 / 0"), ("正在请求", "0 / 0"), ("预计剩余", "—"))):
            cap = QLabel(caption); cap.setObjectName("taskCaption")
            val = QLabel(value); val.setObjectName("taskValue"); val.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.quick_values.append((cap, val))
            self.quick_layout.addWidget(cap, row, 0)
            self.quick_layout.addWidget(val, row, 1)
        self.progress_layout.addWidget(self.quick, 1)
        self.root.addWidget(self.progress_row)

        self.tally = QWidget()
        self.tally_layout = QHBoxLayout(self.tally)
        self.tally_layout.setContentsMargins(0, 0, 0, 0)
        self.tally_layout.setSpacing(8)
        self.tally_values: list[tuple[QLabel, QLabel]] = []
        for caption, value in (("查询成功", "0"), ("未找到", "0"), ("查询失败", "0")):
            cell = QWidget()
            cell_layout = QVBoxLayout(cell)
            cell_layout.setContentsMargins(0, 0, 0, 0)
            cell_layout.setSpacing(1)
            val = QLabel(value); val.setObjectName("taskTallyValue")
            cap = QLabel(caption); cap.setObjectName("taskCaption")
            self.tally_values.append((cap, val))
            cell_layout.addWidget(val)
            cell_layout.addWidget(cap)
            self.tally_layout.addWidget(cell, 1)
        self.root.addWidget(self.tally)

        self.note = QLabel("")
        self.note.setObjectName("taskNote")
        self.note.setWordWrap(True)
        self.root.addWidget(self.note)
        self.warning = QLabel("")
        self.warning.setObjectName("taskWarning")
        self.warning.setWordWrap(True)
        self.warning.hide()
        self.root.addWidget(self.warning)
        self.theme.changed.connect(self._apply_density)

    def _apply_density(self) -> None:
        f = self.theme.app.font(); f.setPixelSize(self.theme.density.small_px); f.setWeight(QFont.Weight.DemiBold)
        self.title.setFont(f)
        self.set_compact(self.compact)
        self.ring.set_expanded_diameter({"compact": 56, "standard": 50, "comfortable": 46}.get(self.theme.density_key, 50))
        self._fit_quick_values()
        self.update()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit_quick_values()

    def _fit_quick_values(self) -> None:
        """Keep numeric progress legible even for five-digit totals."""
        if self.compact:
            return
        base = max(9, self.theme.density.micro_px)
        max_caption = max(cap.sizeHint().width() for cap, _ in self.quick_values)
        available = self.quick.width() - max_caption - 2 if self.quick.width() > 0 else 0
        for px in range(base, 7, -1):
            for _, value in self.quick_values:
                font = value.font(); font.setPixelSize(px); value.setFont(font)
            if available <= 0:
                break
            widest = max(value.fontMetrics().horizontalAdvance(value.text()) for _, value in self.quick_values)
            if widest <= available:
                break

    def set_compact(self, compact: bool) -> None:
        self.compact = compact
        self.header.setVisible(not compact)
        self.quick.setVisible(not compact)
        self.tally.setVisible(not compact)
        self.note.setVisible(not compact and bool(self.note.text()))
        self.warning.setVisible(not compact and bool(self.warning.text()))
        self.ring.set_compact(compact)
        self.root.setContentsMargins(*( (0, 4, 0, 4) if compact else (7, 8, 7, 9) ))
        self.setProperty("compact", "true" if compact else "false")
        self.style().unpolish(self); self.style().polish(self)
        self.updateGeometry()

    def set_data(self, state_label: str, state_key: str, percent: float, quick: list[tuple[str, str]],
                 tally: list[tuple[str, str]], note: str = "", warning: str = "") -> None:
        t = self.theme.tokens
        self.state_label.setText(state_label)
        self.state_label.setProperty("state", state_key)
        self.state_label.setToolTip(state_label)
        self.state_label.setStyleSheet("")
        self.style().unpolish(self.state_label); self.style().polish(self.state_label)
        self.ring.set_progress(percent, {"search": "accent", "throttled": "warning", "complete": "success", "blocked": "error", "failed": "error", "cancelled": "muted", "idle": "muted", "scan": "cyan", "download": "cyan"}.get(state_key, "accent"))
        for (cap, val), (c, v) in zip(self.quick_values, quick):
            cap.setText(c); val.setText(v)
        for (cap, val), (c, v) in zip(self.tally_values, tally):
            cap.setText(c); val.setText(v)
        self.note.setText(note); self.note.setVisible(bool(note) and not self.compact)
        self.warning.setText(warning); self.warning.setVisible(bool(warning) and not self.compact)
        self._fit_quick_values()


class CachePanel(QFrame):
    manageRequested = Signal()

    def __init__(self, theme: ThemeManager, parent=None):
        super().__init__(parent)
        self.theme = theme
        self.compact = False
        self.setObjectName("cachePanel")
        self.root = QVBoxLayout(self)
        self.root.setContentsMargins(10, 8, 10, 9)
        self.root.setSpacing(4)
        self.heading_row = QWidget()
        hr = QHBoxLayout(self.heading_row); hr.setContentsMargins(0, 0, 0, 0); hr.setSpacing(4)
        self.heading = QLabel("搜索缓存"); self.heading.setObjectName("cacheHeading")
        self.manage_btn = QPushButton("管理 ›"); self.manage_btn.setProperty("role", "link"); self.manage_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.manage_btn.setToolTip("打开搜索与缓存设置")
        self.manage_btn.clicked.connect(self.manageRequested)
        hr.addWidget(self.heading); hr.addStretch(1); hr.addWidget(self.manage_btn)
        self.root.addWidget(self.heading_row)
        self.metrics = QWidget()
        gl = QGridLayout(self.metrics); gl.setContentsMargins(0, 1, 0, 0); gl.setHorizontalSpacing(6); gl.setVerticalSpacing(3)
        self.total_value = QLabel("—"); self.total_value.setObjectName("cacheValue")
        self.hit_value = QLabel("0 个番号"); self.hit_value.setObjectName("cacheValue")
        self.rate_value = QLabel("—"); self.rate_value.setObjectName("cacheValue")
        for row, (cap, val) in enumerate((("缓存记录", self.total_value), ("本次命中", self.hit_value), ("命中率", self.rate_value))):
            cl = QLabel(cap); cl.setObjectName("cacheLabel")
            gl.addWidget(cl, row, 0); gl.addWidget(val, row, 1)
        gl.setColumnStretch(1, 1)
        self.root.addWidget(self.metrics)
        self.theme.changed.connect(self._refresh_style)

    def _refresh_style(self) -> None:
        self.set_compact(self.compact)
        self.update()

    def set_compact(self, compact: bool) -> None:
        self.compact = bool(compact)
        self.setProperty("compact", "true" if compact else "false")
        self.root.setContentsMargins(*( (0, 5, 0, 5) if compact else (10, 8, 10, 9) ))
        self.heading.setVisible(not compact)
        self.metrics.setVisible(not compact)
        self.manage_btn.setText("" if compact else "管理 ›")
        self.manage_btn.setIcon(icon("database", self.theme.color("text2"), 20) if compact else icon("database", "transparent", 1))
        self.manage_btn.setFixedSize(42 if compact else 53, 34 if compact else 24)
        self.manage_btn.setStyleSheet("" if not compact else "background: transparent; border: 0;")
        self.manage_btn.setToolTip("搜索缓存管理")
        self.manage_btn.setAccessibleName("搜索缓存管理")
        self.style().unpolish(self); self.style().polish(self)

    def set_data(self, total: int | None, hit_codes: int, hit_rate: float | None, warning: str = "") -> None:
        self.total_value.setText("不可用" if total is None else f"{total:,} 条")
        self.hit_value.setText(f"{hit_codes} 个番号")
        self.rate_value.setText("—" if hit_rate is None else f"{round(hit_rate * 100)}%")
        tip = warning or "命中率 = 本次缓存命中的唯一番号数 ÷（命中唯一番号数 + 网络查询任务数）"
        for widget in (self.total_value, self.hit_value, self.rate_value, self.metrics):
            widget.setToolTip(tip)


class Sidebar(QFrame):
    filterChanged = Signal(str)
    collapseRequested = Signal()
    settingsRequested = Signal()

    def __init__(self, theme: ThemeManager, parent=None):
        super().__init__(parent)
        self.theme = theme
        self.collapsed = False
        self.setObjectName("sidebar")
        self.setMinimumWidth(180)
        self.setMaximumWidth(220)
        self.outer = QVBoxLayout(self)
        self.outer.setContentsMargins(0, 0, 0, 0)
        self.outer.setSpacing(0)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self.body = QWidget()
        self.body.setObjectName("transparentBody")
        self.root = QVBoxLayout(self.body)
        self.root.setContentsMargins(9, 9, 8, 8)
        self.root.setSpacing(7)
        self.scroll.setWidget(self.body)
        self.outer.addWidget(self.scroll)

        self.top = QWidget()
        top = QHBoxLayout(self.top); top.setContentsMargins(4, 0, 2, 0); top.setSpacing(4)
        self.heading = QLabel("工作空间"); self.heading.setObjectName("sectionCaption")
        self.collapse_btn = QToolButton()
        self.collapse_btn.setProperty("role", "iconButton")
        self.collapse_btn.setIcon(icon("panelLeftClose", theme.color("text2"), 17))
        self.collapse_btn.setToolTip("折叠侧边栏")
        self.collapse_btn.setAccessibleName("折叠侧边栏")
        self.collapse_btn.setFixedSize(26, 26)
        self.collapse_btn.clicked.connect(self.collapseRequested)
        top.addWidget(self.heading); top.addStretch(1); top.addWidget(self.collapse_btn)
        self.root.addWidget(self.top)

        self.subtitle = QLabel("文件视图"); self.subtitle.setObjectName("sectionCaption")
        self.root.addWidget(self.subtitle)
        self.buttons: dict[str, NavButton] = {}
        self.nav_box = QWidget(); nav = QVBoxLayout(self.nav_box); nav.setContentsMargins(0, 0, 0, 0); nav.setSpacing(2)
        for key, text, ico in FILTER_DEFS:
            button = NavButton(key, text, ico, theme)
            button.setAccessibleName(text)
            self.buttons[key] = button
            button.clicked.connect(lambda checked=False, k=key: self.filterChanged.emit(k))
            nav.addWidget(button)
        self.root.addWidget(self.nav_box)

        self.task = TaskPanel(theme)
        self.root.addWidget(self.task)
        self.root.addStretch(1)
        self.cache = CachePanel(theme)
        self.root.addWidget(self.cache)
        self.settings_btn = QPushButton("搜索与缓存设置")
        self.settings_btn.setProperty("role", "ghost")
        self.settings_btn.setIcon(icon("sliders", theme.color("text2"), 17))
        self.settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.settings_btn.clicked.connect(self.settingsRequested)
        self.root.addWidget(self.settings_btn)
        self.theme.changed.connect(self._theme_changed)
        self.set_current_filter("all")

    def _theme_changed(self) -> None:
        self._sync_collapse_text()
        self.update()

    def set_collapsed(self, collapsed: bool) -> None:
        self.collapsed = bool(collapsed)
        self.heading.setVisible(not self.collapsed)
        self.subtitle.setVisible(not self.collapsed)
        self.settings_btn.setText("" if self.collapsed else "搜索与缓存设置")
        self.settings_btn.setIcon(icon("sliders", self.theme.color("text2"), 18))
        self.settings_btn.setToolTip("搜索与缓存设置" if self.collapsed else "")
        if self.collapsed:
            self.settings_btn.setFixedWidth(44)
        else:
            self.settings_btn.setMinimumWidth(0)
            self.settings_btn.setMaximumWidth(16777215)
        self.root.setContentsMargins(*( (4, 7, 4, 6) if self.collapsed else (9, 9, 8, 8) ))
        self.outer.setContentsMargins(0, 0, 0, 0)
        for button in self.buttons.values():
            button.set_collapsed(self.collapsed)
        self.task.set_compact(self.collapsed)
        self.cache.set_compact(self.collapsed)
        self._sync_collapse_text()

    def _sync_collapse_text(self) -> None:
        name = "panelLeftOpen" if self.collapsed else "panelLeftClose"
        self.collapse_btn.setIcon(icon(name, self.theme.color("text2"), 17))
        tip = "展开侧边栏" if self.collapsed else "折叠侧边栏"
        self.collapse_btn.setToolTip(tip); self.collapse_btn.setAccessibleName(tip)
        self.collapse_btn.setFixedSize(26, 26)

    def set_counts(self, counts: dict[str, int]) -> None:
        for key, button in self.buttons.items():
            button.set_count(counts.get(key, 0))

    def set_current_filter(self, key: str) -> None:
        for k, button in self.buttons.items():
            button.setChecked(k == key)
