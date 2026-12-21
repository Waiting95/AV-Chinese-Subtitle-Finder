"""Shared PySide6 test helpers (offscreen, deterministic, no real network)."""

from __future__ import annotations

import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path
import time

from PySide6.QtTest import QTest


def get_app():
    from ui.app import ensure_app
    return ensure_app([])


def qwait(ms: int = 30) -> None:
    QTest.qWait(ms)


def wait_until(predicate, timeout: float = 15.0, interval_ms: int = 20) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QTest.qWait(interval_ms)
        if predicate():
            return True
    QTest.qWait(interval_ms)
    return bool(predicate())


def wait_idle(window, timeout: float = 15.0) -> bool:
    ok = wait_until(lambda: not window.busy, timeout)
    QTest.qWait(80)
    # Flush the coalesced derived refresh so counters/buttons are settled.
    if hasattr(window, "_derived_timer") and window._derived_timer.isActive():
        window._derived_timer.stop()
        window._refresh_derived(force=False)
    QTest.qWait(20)
    return ok


def make_window(data_dir, ui_path=None, theme=None, density=None, size=(1600, 960), show=True):
    app = get_app()
    from ui.main_window import MainWindow
    from ui.preferences import UiPreferences
    from ui.theme_manager import ThemeManager
    from subtitle_finder import SearchSession

    data_dir = Path(data_dir)
    prefs = UiPreferences(ui_path or (data_dir / "ui-v2.ini"))
    if theme is None:
        theme = prefs.theme()
    if density is None:
        density = prefs.density()
    theme_manager = ThemeManager(app, theme, density)
    window = MainWindow(SearchSession(data_dir), prefs, theme_manager)
    window.resize(*size)
    if show:
        window.show()
        QTest.qWait(100)
        if not window._layout_ready:
            window._finish_startup_layout()
        QTest.qWait(60)
    return window


def close_window(window) -> None:
    if window is None:
        return
    if window.busy:
        window.cancel_current()
        wait_idle(window, 10)
    QTest.qWait(20)
    window.close()
    QTest.qWait(80)


def scan_through_ui(window, folder, recursive: bool | None = None) -> bool:
    if recursive is not None:
        window.pathbar.recursive_check.blockSignals(True)
        window.pathbar.recursive_check.setChecked(bool(recursive))
        window.pathbar.recursive_check.blockSignals(False)
    window.pathbar.folder_edit.setText(str(folder))
    started = window.scan()
    if started:
        wait_idle(window)
        QTest.qWait(60)
    return started


def select_items(window, items) -> None:
    items = list(items)
    window._restore_selection(items)
    window._on_selection_changed()
    window._refresh_inspector(force=True)
    window._refresh_derived(force=True)
    QTest.qWait(30)


def model_rows(window) -> list[dict[str, str]]:
    model = window.model
    out = []
    for row, item in enumerate(model.items):
        out.append({
            "code": model.data(model.index(row, 0)),
            "original": model.data(model.index(row, 1)),
            "normalized": model.data(model.index(row, 2)),
            "rename": model.data(model.index(row, 3)),
            "mode": model.data(model.index(row, 4)),
            "status": model.data(model.index(row, 5)),
        })
    return out


def by_original(window) -> dict:
    from ui.models import COL_ORIGINAL
    return {item.video.name: item for item in window.model.items}
