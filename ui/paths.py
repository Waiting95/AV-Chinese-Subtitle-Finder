"""Locations used by the source run and the PyInstaller one-file build."""

from __future__ import annotations

from pathlib import Path
import sys


def resource_root() -> Path:
    """Return the bundled read-only resources directory."""

    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / "resources"
    return Path(__file__).resolve().parent.parent / "resources"


def resource_path(*parts: str) -> Path:
    return resource_root().joinpath(*parts)
