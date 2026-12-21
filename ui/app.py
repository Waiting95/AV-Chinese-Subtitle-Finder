"""Application entry helpers for the PySide6 Studio edition."""

from __future__ import annotations

import os
from pathlib import Path
import sys

from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QIcon

from .paths import resource_path
from . import __version__


def ensure_app(argv: list[str] | None = None) -> QApplication:
    """Create the single Qt application object with a stable native style."""

    app = QApplication.instance()
    if app is None:
        app = QApplication(list(argv or sys.argv[:1]))
    app.setApplicationName("SubtitleFinder")
    app.setApplicationDisplayName(f"SubtitleFinder v{__version__}")
    app.setOrganizationName("SubtitleFinder")
    try:
        app.setStyle("Fusion")
    except Exception:
        pass
    try:
        icon_file = resource_path("app.ico")
        if icon_file.is_file():
            app.setWindowIcon(QIcon(str(icon_file)))
    except Exception:
        pass
    return app


def run_gui(data_dir: Path | str | None = None) -> int:
    """Run SubtitleFinder's native workspace; returns the Qt event-loop code."""

    app = ensure_app(sys.argv[:1])
    from subtitle_finder import SearchSession
    from .main_window import MainWindow
    from .preferences import UiPreferences
    from .theme_manager import ThemeManager

    session = SearchSession(data_dir)
    prefs = UiPreferences(Path(data_dir) / "ui-v2.ini") if data_dir is not None else UiPreferences()
    theme = ThemeManager(app, prefs.theme(), prefs.density())
    window = MainWindow(session, prefs, theme)
    window.show()
    code = app.exec()
    return int(code)


def enable_windows_dark_titlebar(window) -> None:
    """Best-effort DWM dark-mode attribute; safe no-op off Windows/older systems."""

    if os.name != "nt":
        return
    try:
        import ctypes
        hwnd = int(window.winId())
        value = ctypes.c_int(1)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE pre/post 20H1
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(value), ctypes.sizeof(value))
    except Exception:
        pass
