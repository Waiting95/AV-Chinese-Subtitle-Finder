"""Native PySide6 interface for SubtitleFinder v2.1.0 Studio."""

import os
from subtitle_finder import VERSION as __version__


DEV_MODE_ENV = "SUBTITLEFINDER_DEV_MODE"


def is_dev_mode() -> bool:
    return os.environ.get(DEV_MODE_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def window_title() -> str:
    """Window title used by the real launcher; opt-in dev suffix only."""

    return f"SubtitleFinder v{__version__}" + (" · 开发版" if is_dev_mode() else "")
