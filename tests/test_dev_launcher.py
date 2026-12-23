"""Targeted checks for the incremental development-source launcher."""

from __future__ import annotations

from pathlib import Path
import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

try:
    from qt_helpers import close_window, make_window, qwait
except ModuleNotFoundError:
    from tests.qt_helpers import close_window, make_window, qwait

import ui
from ui.app import ensure_app


class DevLauncherTests(unittest.TestCase):
    def test_dev_title_only_when_dev_environment_is_set(self):
        repo = Path(__file__).resolve().parents[1]
        with TemporaryDirectory() as td:
            root = Path(td)
            with patch.dict(os.environ, {ui.DEV_MODE_ENV: ""}):
                normal = make_window(root / "data-normal", ui_path=root / "normal.ini")
                try:
                    self.assertEqual(ui.window_title(), "SubtitleFinder v2.1.0")
                    self.assertEqual(normal.windowTitle(), "SubtitleFinder v2.1.0")
                    self.assertEqual(ensure_app([]).applicationDisplayName(), "SubtitleFinder v2.1.0")
                finally:
                    close_window(normal)
            with patch.dict(os.environ, {ui.DEV_MODE_ENV: "1"}):
                dev = make_window(root / "data-dev", ui_path=root / "dev.ini")
                try:
                    self.assertEqual(ui.window_title(), "SubtitleFinder v2.1.0 · 开发版")
                    self.assertEqual(dev.windowTitle(), "SubtitleFinder v2.1.0 · 开发版")
                    self.assertEqual(ensure_app([]).applicationDisplayName(), "SubtitleFinder v2.1.0 · 开发版")
                finally:
                    close_window(dev)
            # Restore the singleton display name for any later tests in this process.
            with patch.dict(os.environ, {ui.DEV_MODE_ENV: ""}):
                ensure_app([])
            qwait(20)

    def test_batch_and_helper_use_checkout_venv_source_and_hidden_error_handler(self):
        repo = Path(__file__).resolve().parents[1]
        batch = (repo / "启动开发版.bat").read_text(encoding="ascii")
        helper = (repo / "scripts" / "launch_dev.ps1").read_text(encoding="utf-8-sig")
        self.assertIn(r"%~dp0.venv\Scripts\python.exe", batch)
        self.assertIn(r"%~dp0subtitle_finder.py", batch)
        self.assertIn("scripts\\launch_dev.ps1", batch)
        self.assertNotIn("dist\\", batch.lower())
        self.assertNotIn("subtitlefinder.exe", batch.lower())
        self.assertIn('set "SUBTITLEFINDER_DEV_MODE=1"', batch)
        self.assertIn("$env:SUBTITLEFINDER_DEV_MODE = '1'", helper)
        self.assertIn("Start-Process -FilePath $python", helper)
        self.assertIn("-WindowStyle Hidden", helper)
        self.assertIn("WaitForExit()", helper)
        self.assertIn("Show-DevStartupError", helper)
        self.assertIn("System.Windows.Forms.MessageBox", helper)
        self.assertNotIn("dist\\", helper.lower())


if __name__ == "__main__":
    unittest.main()
