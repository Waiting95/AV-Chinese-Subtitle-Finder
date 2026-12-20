import os
from pathlib import Path
from tempfile import TemporaryDirectory
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import patch

import subtitle_finder as app


class SubtitleTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.item = app.Item(self.folder / "DEMO-123.mp4", "DEMO-123")
        self.item.video.touch()
        self.candidate = app.Candidate("DEMO-123", "page", zh_url="download")
        self.data = b"1\n00:00:01,000 --> 00:00:02,000\nhello\n"
        self.target = self.item.video.with_suffix(".srt")

    def test_language_is_taken_from_origin(self):
        html = b"""<table>
        <tr><td><a href="subs/1/demo.html">DEMO-123</a> (translated from Chinese)</td></tr>
        <tr><td><a href="subs/2/demo.html">DEMO-123 translated from Chinese</a> (translated from English)</td></tr>
        </table>"""
        with patch.object(app, "fetch", return_value=html):
            self.assertEqual([c.page_url for c in app.search("DEMO-123")],
                             [app.BASE + "subs/1/demo.html"])

    def test_skip_rules(self):
        for suffix in ["-UC", "-C", "-UCODE", "-UC（说明）", "-UC(说明)", "-C【说明】"]:
            (self.folder / f"DEMO-234{suffix}.mp4").touch()
        self.target.touch()
        statuses = {i.video.stem: i.status for i in app.scan_folder(self.folder)}
        self.assertEqual(statuses["DEMO-234-UCODE"], "待搜索")
        for name in ["DEMO-123", "DEMO-234-C", "DEMO-234-UC"]:
            self.assertIn("已跳过", statuses[name])
        for name in ["DEMO-234-UC（说明）", "DEMO-234-UC(说明)", "DEMO-234-C【说明】"]:
            self.assertIn("已跳过", statuses[name])

    def test_ninth_candidate_and_retry_states(self):
        results = [app.Candidate("DEMO-123", str(i)) for i in range(9)]
        def inspect(candidate):
            if candidate is results[-1]:
                candidate.zh_url = "srt"
            elif candidate is results[0]:
                raise TimeoutError("timeout")
        with patch.object(app, "search", return_value=results) as search, patch.object(app, "inspect", side_effect=inspect) as detail, patch.object(app.time, "sleep"):
            app.find_for_item(self.item)
            self.assertEqual(self.item.candidates, results[-1:])
            self.assertIn("失败", self.item.status)
            detail.side_effect = TimeoutError("timeout")
            app.find_for_item(self.item)
            self.assertFalse(self.item.candidates)
            self.assertIn("可重试", self.item.status)
            search.return_value = []
            app.find_for_item(self.item)
            self.assertEqual(self.item.status, "未搜索到中文字幕")
            self.assertFalse(self.item.error)

    def test_interrupted_save_then_retry(self):
        with patch.object(app, "fetch", return_value=self.data):
            with patch.object(os, "fsync", side_effect=OSError("disk full")), self.assertRaises(OSError):
                app.download(self.item, self.candidate)
            self.assertEqual(list(self.folder.iterdir()), [self.item.video])
            app.download(self.item, self.candidate)
        self.assertEqual(self.target.read_bytes(), self.data)

    def test_concurrent_file_is_preserved(self):
        def fetch(url):
            self.target.write_bytes(b"another download")
            return self.data
        with patch.object(app, "fetch", side_effect=fetch), self.assertRaises(FileExistsError):
            app.download(self.item, self.candidate)
        self.assertEqual(self.target.read_bytes(), b"another download")
        self.assertFalse(list(self.folder.glob("*.part")))

    def test_switching_folder_in_gui(self):
        other = self.folder / "other"
        other.mkdir()
        (other / "DEMO-456.mp4").touch()
        def interact(root):
            def descendants(widget):
                for child in widget.winfo_children():
                    yield child
                    yield from descendants(child)
            controls = list(descendants(root))
            choose = next(w for w in controls if isinstance(w, ttk.Button) and w["text"] == "选择文件夹")
            table = next(w for w in controls if isinstance(w, ttk.Treeview))
            entry = next(w for w in controls if isinstance(w, ttk.Entry))
            try:
                for expected in ["DEMO-123", "DEMO-456"]:
                    choose.invoke()
                    self.assertEqual(table.get_children(), ("0",))
                    self.assertEqual(table.set("0", "code"), expected)
                entry.delete(0, "end")
                self.assertFalse(table.get_children())
            finally:
                root.destroy()
        with patch("tkinter.filedialog.askdirectory", side_effect=[str(self.folder), str(other)]), patch.object(tk.Tk, "mainloop", interact):
            app.run_gui()
