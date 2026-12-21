"""Persistent interface preferences, separate from search settings and SQLite cache."""

from __future__ import annotations

from pathlib import Path
import json

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from settings import app_data_dir

from .theme_manager import DENSITIES


def preferences_path() -> Path:
    override = __import__("os").environ.get("SUBTITLEFINDER_UI_SETTINGS")
    if override:
        return Path(override)
    return app_data_dir() / "ui-v2.ini"


class UiPreferences:
    """Small typed wrapper over QSettings. Search settings stay in settings.json."""

    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path is not None else preferences_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.qs = QSettings(str(self.path), QSettings.Format.IniFormat)
        # The file sits below the local app data folder; Qt logical names are
        # unambiguous and avoid registry side-effects during portable use.
        self.qs.setFallbacksEnabled(False)

    def sync(self) -> None:
        self.qs.sync()

    def _get(self, key: str, default):
        value = self.qs.value(key, default)
        return value

    def get_str(self, key: str, default: str = "") -> str:
        value = self._get(key, default)
        return default if value is None else str(value)

    def get_bool(self, key: str, default: bool = False) -> bool:
        value = self._get(key, default)
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on")

    def get_int(self, key: str, default: int = 0) -> int:
        try:
            return int(self._get(key, default))
        except (TypeError, ValueError):
            return default

    def get_json(self, key: str, default):
        raw = self._get(key, "")
        if not raw:
            return default
        try:
            return json.loads(str(raw))
        except (TypeError, ValueError):
            return default

    def set(self, key: str, value) -> None:
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False)
        self.qs.setValue(key, value)

    # Named helpers keep callers readable and prevent typo-prone key drifting.
    def theme(self) -> str:
        value = self.get_str("appearance/theme", "dark")
        return value if value in ("dark", "light", "system") else "dark"

    def density(self) -> str:
        value = self.get_str("appearance/density", "standard")
        return value if value in DENSITIES else "standard"

    def view_mode_preference(self) -> str:
        """'' means automatic (compare on ultrawide, compact otherwise)."""

        value = self.get_str("layout/view_mode", "")
        return value if value in ("compact", "compare") else ""

    def window_geometry(self):
        return self._get("window/geometry", None)

    def window_state(self):
        return self._get("window/state", None)

    def last_folder(self) -> str:
        return self.get_str("folder/last", "")

    def recursive(self) -> bool:
        return self.get_bool("folder/recursive", False)

    def nav_collapsed(self) -> bool:
        return self.get_bool("layout/nav_collapsed", False)

    def inspector_collapsed(self) -> bool:
        return self.get_bool("layout/inspector_collapsed", False)

    def column_widths(self) -> dict:
        raw = self.get_json("table/column_widths", {})
        return raw if isinstance(raw, dict) else {}

    def sort_state(self) -> list:
        value = self.get_json("table/sort", [])
        return value if isinstance(value, list) and len(value) == 2 else []

    def flush_window(self, window) -> None:
        if hasattr(window, "saveGeometry"):
            self.set("window/geometry", window.saveGeometry())
        if hasattr(window, "saveState"):
            self.set("window/state", window.saveState())
