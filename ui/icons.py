"""Load the approved D line-icon set from resources as native coloured QIcons."""

from __future__ import annotations

from functools import lru_cache

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from .paths import resource_path


@lru_cache(maxsize=512)
def _render(name: str, color: str, size: int) -> QPixmap:
    path = resource_path("icons", f"{name}.svg")
    if not path.exists():
        path = resource_path("icons", "circle.svg")
    data = path.read_text(encoding="utf-8").replace("currentColor", color).encode("utf-8")
    renderer = QSvgRenderer(QByteArray(data))
    if not renderer.isValid():
        fallback = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><circle cx="12" cy="12" r="7" fill="none" stroke="{color}" stroke-width="2"/></svg>'
        renderer = QSvgRenderer(QByteArray(fallback.encode("utf-8")))
    ratio = 2.0
    pixmap = QPixmap(max(1, int(size * ratio)), max(1, int(size * ratio)))
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    renderer.render(painter, QRectF(0, 0, size * ratio, size * ratio))
    painter.end()
    pixmap.setDevicePixelRatio(ratio)
    return pixmap


def icon(name: str, color: str, size: int = 18) -> QIcon:
    return QIcon(_render(name, color, size))


def pixmap(name: str, color: str, size: int = 18) -> QPixmap:
    return _render(name, color, size)


@lru_cache(maxsize=32)
def brand_pixmap(mode: str, size: int = 30, fixed_ink: bool = False) -> QPixmap:
    """Render the approved A1 brand asset at native aspect ratio (never redraw it).

    Dark/light show the A1-dark/A1-light variant with the contrast subtitle;
    fixed_ink selects the universal A1 mark (dark lens + white subtitle).
    """

    name = "SubtitleFinder-A1.svg" if fixed_ink else f"A1-{'light' if mode == 'light' else 'dark'}.svg"
    path = resource_path("branding", "A1", name)
    renderer = QSvgRenderer(QByteArray(path.read_bytes()))
    if not renderer.isValid():
        return QPixmap()
    ratio = 2.0
    image = QPixmap(max(1, int(size * ratio)), max(1, int(size * ratio)))
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    renderer.render(painter, QRectF(0, 0, size * ratio, size * ratio))
    painter.end()
    image.setDevicePixelRatio(ratio)
    return image
