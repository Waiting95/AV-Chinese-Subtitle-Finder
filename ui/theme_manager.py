"""Studio visual tokens, three display densities and one native Qt stylesheet."""

from __future__ import annotations

from dataclasses import dataclass
import re

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication
from PySide6.QtWidgets import QApplication

from .paths import resource_path


@dataclass(frozen=True)
class Density:
    key: str
    label: str
    font_px: int
    small_px: int
    micro_px: int
    single_height: int
    double_height: int
    button_height: int
    input_height: int
    nav_height: int
    cell_pad: int


DENSITIES = {
    "compact": Density("compact", "紧凑", 12, 11, 10, 28, 42, 30, 30, 28, 3),
    "standard": Density("standard", "标准", 14, 13, 12, 36, 50, 32, 34, 32, 4),
    "comfortable": Density("comfortable", "舒适", 15, 14, 13, 42, 58, 34, 39, 37, 5),
}


DARK = {
    # v2.0.1: neutral charcoal instead of navy; violet is reserved for action/focus.
    "bg_window": "#101114", "bg_titlebar": "#0d0e11", "bg_nav": "#121318",
    "bg_main": "#111216", "bg_panel": "#17181c", "bg_raised": "#1d1f25",
    "bg_input": "#121318", "bg_hover": "#22242b", "bg_selected": "#292d48",
    "bg_row_hover": "#1d2027", "bg_selected_soft": "#242840",
    "border": "#2a2c33", "border_soft": "#22242a", "border_strong": "#626979",
    "control_border": "#6c7280", "text": "#e8e9ed", "text2": "#9ca3af",
    "text3": "#9299a7", "accent": "#8b93ff", "accent_hover": "#a3aaff",
    "accent_text": "#b0b6ff", "accent_ink": "#111226", "accent_soft": "#292d48",
    "accent_soft_hover": "#323758", "accent_border": "#7c86bb",
    "success": "#4ade80", "success_soft": "#132a1d", "success_border": "#2a6b49",
    "warning": "#fbbf24", "warning_soft": "#2e2714", "warning_border": "#6b5420",
    "error": "#f87171", "error_soft": "#301d21", "error_border": "#783d47",
    "orange": "#fb923c", "orange_soft": "#2e2118", "orange_border": "#70492b",
    "info": "#60a5fa", "info_soft": "#182638", "info_border": "#365878",
    "cyan": "#2dd4bf", "cyan_soft": "#123231", "cyan_border": "#2a6460",
    "cache": "#b5bbff", "cache_soft": "#272b48", "cache_border": "#4b5485",
    "muted": "#9299a7", "muted_soft": "#1e2026", "muted_border": "#383c46",
    "focus": "#b8bdff", "selection": "#3f476e", "scroll": "#626979",
    "scroll_hover": "#828a9b", "disabled_text": "#7d8493",
    "tooltip_bg": "#22242b", "tooltip_text": "#f2f3f5",
    "shadow": "#000000", "overlay": "#050609",
    "append_bg": "#123023", "removed_bg": "#202127",
    "error_ink": "#111216", "switch_off": "#616877", "switch_off_hover": "#737b8c",
}

# Light palette retained from v2.0.0; control boundaries refined in v2.0.1.
LIGHT = {
    "bg_window": "#f3f5f8", "bg_titlebar": "#edf1f7", "bg_nav": "#f7f8fc",
    "bg_main": "#ffffff", "bg_panel": "#ffffff", "bg_raised": "#f4f6fa",
    "bg_input": "#ffffff", "bg_hover": "#eef2f8", "bg_selected": "#e6ecff",
    "bg_row_hover": "#f5f8ff", "bg_selected_soft": "#eef2ff",
    "border": "#d5dae4", "border_soft": "#e6eaf1", "border_strong": "#79879d",
    "control_border": "#77869d", "text": "#172033", "text2": "#526078",
    "text3": "#5b6980", "accent": "#4f46e5", "accent_hover": "#4338ca",
    "accent_text": "#4338ca", "accent_ink": "#ffffff", "accent_soft": "#e6ecff",
    "accent_soft_hover": "#dce4ff", "accent_border": "#6c82d3",
    "success": "#087a55", "success_soft": "#e4f5ee", "success_border": "#9ad1bc",
    "warning": "#995b05", "warning_soft": "#fbefd9", "warning_border": "#dabd84",
    "error": "#c52d3a", "error_soft": "#fce9ec", "error_border": "#e2b0b9",
    "orange": "#b45309", "orange_soft": "#fcefe3", "orange_border": "#e4b993",
    "info": "#1f5fc0", "info_soft": "#e7f0fd", "info_border": "#a9c7ec",
    "cyan": "#087882", "cyan_soft": "#e2f5f3", "cyan_border": "#9dd6d3",
    "cache": "#4351b8", "cache_soft": "#e7eafd", "cache_border": "#b3bdf3",
    "muted": "#5b6980", "muted_soft": "#eef1f7", "muted_border": "#c5d0e1",
    "focus": "#4f46e5", "selection": "#c7d4ff", "scroll": "#79879d",
    "scroll_hover": "#62728b", "disabled_text": "#7b879b",
    "tooltip_bg": "#172033", "tooltip_text": "#ffffff",
    "shadow": "#1d2a43", "overlay": "#0b1220",
    "append_bg": "#e1f5ed", "removed_bg": "#eef1f7", "error_ink": "#ffffff",
    "switch_off": "#748196", "switch_off_hover": "#627085",
}

THEME_OPTIONS = (("dark", "深色"), ("light", "浅色"), ("system", "跟随系统"))


def applicable_theme(mode: str) -> str:
    if mode == "light":
        return "light"
    if mode == "dark":
        return "dark"
    hints = QGuiApplication.styleHints()
    try:
        scheme = hints.colorScheme()
        if scheme == Qt.ColorScheme.Light:
            return "light"
    except (AttributeError, TypeError):
        pass
    return "dark"


def _hex_to_rgb(value: str) -> tuple[int, int, int]:
    c = QColor(value)
    return c.red(), c.green(), c.blue()


def contrast_ratio(fg: str, bg: str) -> float:
    """WCAG relative contrast, kept public for QA tests and future theme edits."""

    def lum(rgb: tuple[int, int, int]) -> float:
        channels = []
        for raw in rgb:
            x = raw / 255.0
            channels.append(x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4)
        return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]

    a, b = lum(_hex_to_rgb(fg)), lum(_hex_to_rgb(bg))
    lighter, darker = max(a, b), min(a, b)
    return (lighter + 0.05) / (darker + 0.05)


TOKEN_RE = re.compile(r"@([a-z][a-z0-9_]*)")
_stylesheet_cache: dict[tuple[str, str], str] = {}


def build_stylesheet(tokens: dict[str, str], density: Density) -> str:
    key = (tokens["bg_window"] + tokens["text"] + tokens["accent"], density.key)
    if key in _stylesheet_cache:
        return _stylesheet_cache[key]
    template = resource_path("themes", "studio.qss").read_text(encoding="utf-8")
    values = dict(tokens)
    values.update(
        font_ui='"Segoe UI Variable", "Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI", sans-serif',
        font_data='"Cascadia Mono", "Consolas", "Microsoft YaHei UI", monospace',
        font_size=f"{density.font_px}px", font_small=f"{density.small_px}px",
        font_micro=f"{density.micro_px}px", single_height=f"{density.single_height}px",
        double_height=f"{density.double_height}px", button_height=f"{density.button_height}px",
        input_height=f"{density.input_height}px", nav_height=f"{density.nav_height}px",
        cell_pad=f"{density.cell_pad}px", font_title=f"{density.font_px + 1}px",
        font_metric=f"{density.font_px + 8}px", font_h2=f"{density.font_px + 3}px",
    )

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in values:
            raise KeyError(f"Unknown stylesheet token @{name}")
        return values[name]

    rendered = TOKEN_RE.sub(replace, template)
    _stylesheet_cache[key] = rendered
    return rendered


class ThemeManager(QObject):
    """Owns the user's theme preference and the currently resolved palette."""

    changed = Signal()

    def __init__(self, app: QApplication, mode: str = "dark", density: str = "standard"):
        super().__init__()
        self.app = app
        self.mode = mode if mode in ("dark", "light", "system") else "dark"
        self.density_key = density if density in DENSITIES else "standard"
        self.resolved = "dark"
        self.tokens: dict[str, str] = dict(DARK)
        self._system_scheme_connected = False
        try:
            self.app.styleHints().colorSchemeChanged.connect(self._system_colour_changed)
            self._system_scheme_connected = True
        except (AttributeError, TypeError):
            pass

    @property
    def density(self) -> Density:
        return DENSITIES[self.density_key]

    def apply(self) -> None:
        self.resolved = applicable_theme(self.mode)
        self.tokens = dict(DARK if self.resolved == "dark" else LIGHT)
        font = QFont("Microsoft YaHei UI")
        font.setPixelSize(self.density.font_px)
        self.app.setFont(font)
        self.app.setStyleSheet(build_stylesheet(self.tokens, self.density))
        self.changed.emit()

    def set_mode(self, mode: str) -> None:
        if mode not in ("dark", "light", "system"):
            raise ValueError("unknown theme mode")
        self.mode = mode
        self.apply()

    def set_density(self, key: str) -> None:
        if key not in DENSITIES:
            raise ValueError("unknown display density")
        self.density_key = key
        self.apply()

    def _system_colour_changed(self, *_args) -> None:
        if self.mode == "system":
            self.apply()

    def color(self, name: str) -> str:
        return self.tokens[name]
