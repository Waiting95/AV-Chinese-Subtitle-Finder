"""Focused v2.0.1 bug-prevention checks for naming, markers, download and overwrite rules."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import subtitle_finder as app


class V201NamingAndDownloadRegression(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def make(self, folder: Path, name: str, payload: bytes = b"video") -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name; path.write_bytes(payload); return path

    def test_explicit_prefix_ltx_restored_wm_markers_and_no_extra_suffix(self):
        folder = self.root / "names"
        names = [
            "4k688.com@JUR-928-LTX.mp4", "ABC-123_restored_wm.mp4",
            "JUR-819-UC（备注）.mp4", "JUR-928.mp4", "JUR-820-C.mp4",
            "4k688.com@JUR-821-UC（备注）.mp4",
        ]
        for name in names:
            self.make(folder, name)
        rows = {i.video.name: i for i in app.scan_folder(folder)}
        ltx = rows["4k688.com@JUR-928-LTX.mp4"]
        self.assertEqual(ltx.normalized.name, "JUR-928-U-LTX.mp4")
        self.assertEqual(ltx.normalize_status, app.NORMALIZE_RENAMEABLE); self.assertTrue(ltx.can_rename)
        restored = rows["ABC-123_restored_wm.mp4"]
        self.assertEqual(restored.normalized.name, "ABC-123-U-LTX.mp4")
        self.assertEqual(restored.normalize_status, app.NORMALIZE_RENAMEABLE); self.assertTrue(restored.can_rename)
        uc_note = rows["JUR-819-UC（备注）.mp4"]
        self.assertEqual(uc_note.normalized.name, "JUR-819-UC（备注）.mp4")
        self.assertEqual(app.chinese_video_marker(uc_note), "UC")
        self.assertFalse(uc_note.can_rename); self.assertEqual(uc_note.normalize_status, app.NORMALIZE_CHINESE)
        self.assertIn("中文字幕", uc_note.status)
        canonical = rows["JUR-928.mp4"]
        self.assertEqual(canonical.normalized.name, "JUR-928.mp4")
        self.assertEqual(canonical.normalize_status, app.NORMALIZE_UNCHANGED)
        self.assertFalse(canonical.can_rename); self.assertFalse(app.has_chinese_video_marker(canonical))
        c_marker = rows["JUR-820-C.mp4"]
        self.assertEqual(app.chinese_video_marker(c_marker), "C"); self.assertFalse(c_marker.can_rename)
        # Ad-prefixed embedded subtitle: still a rename candidate, yet subtitle
        # search is independently skipped by the real core state.
        marker_rename = rows["4k688.com@JUR-821-UC（备注）.mp4"]
        self.assertEqual(marker_rename.normalized.name, "JUR-821-UC（备注）.mp4")
        self.assertEqual(marker_rename.normalize_status, app.NORMALIZE_CHINESE)
        self.assertTrue(marker_rename.can_rename)
        self.assertEqual(marker_rename.query_mode, "本地跳过")

    def test_rename_then_download_no_rename_download_and_conflict_never_overwrite(self):
        data = b"1\n00:00:01,000 --> 00:00:02,000\n\xe4\xb8\xad\xe6\x96\x87\n"
        candidate = app.Candidate("JUR-928.zh", "https://www.subtitlecat.com/subs/1/demo.html",
                                  "https://www.subtitlecat.com/subs/1/demo-zh.srt")

        # 1) Rename first: the subtitle follows the now-current normalized name.
        renamed_dir = self.root / "renamed_first"
        original = self.make(renamed_dir, "4k688.com@JUR-928-LTX.mp4", b"rename-then-download")
        item = app.scan_folder(renamed_dir)[0]
        self.assertTrue(item.can_rename)
        succeeded, failed = app.rename_videos([item])
        self.assertEqual((succeeded, failed), (1, []))
        target = renamed_dir / "JUR-928-U-LTX.mp4"
        self.assertFalse(original.exists()); self.assertEqual(target.read_bytes(), b"rename-then-download")
        after = app.scan_folder(renamed_dir)[0]
        self.assertEqual(after.video, target); self.assertEqual(after.normalize_status, app.NORMALIZE_UNCHANGED)
        saved = app.download(after, candidate, fetcher=lambda url: data)
        self.assertEqual(saved, target.with_suffix(".srt")); self.assertEqual(saved.name, "JUR-928-U-LTX.srt")
        self.assertEqual(saved.read_bytes(), data)
        self.assertEqual([p.name for p in renamed_dir.glob("*.srt")], ["JUR-928-U-LTX.srt"])
        # One video, one exact same-name subtitle; a retry never overwrites it.
        replacement = data.replace(b"\xe4\xb8\xad\xe6\x96\x87", b"changed-other")
        with self.assertRaises(FileExistsError):
            app.download(after, candidate, fetcher=lambda url: replacement)
        self.assertEqual(saved.read_bytes(), data)
        self.assertEqual([p.name for p in renamed_dir.glob("*.srt")], ["JUR-928-U-LTX.srt"])
        rescanned = app.scan_folder(renamed_dir)[0]
        self.assertEqual(rescanned.query_mode, "本地跳过"); self.assertIn("同名字幕", rescanned.status)

        # 2) No rename needed: download uses the current canonical JUR-928 name.
        plain_dir = self.root / "no_rename_needed"
        self.make(plain_dir, "JUR-928.mp4", b"download-without-rename")
        plain = app.scan_folder(plain_dir)[0]
        self.assertFalse(plain.can_rename); self.assertEqual(plain.normalize_status, app.NORMALIZE_UNCHANGED)
        self.assertEqual(plain.normalized.name, "JUR-928.mp4")
        plain_saved = app.download(plain, candidate, fetcher=lambda url: data)
        self.assertEqual(plain_saved.name, "JUR-928.srt"); self.assertTrue((plain_dir / "JUR-928.mp4").is_file())
        self.assertFalse((plain_dir / "JUR-928-U-LTX.srt").exists()); self.assertFalse((plain_dir / "JUR-928-u.srt").exists())
        self.assertEqual([p.name for p in plain_dir.glob("*.srt")], ["JUR-928.srt"])

        # 3) Existing normalized target is a conflict: neither bytes nor source move.
        conflict_dir = self.root / "conflict"
        source = self.make(conflict_dir, "4k688.com@JUR-928-LTX.mp4", b"incoming-source")
        existing = self.make(conflict_dir, "JUR-928-U-LTX.mp4", b"existing-target-must-survive")
        items = app.scan_folder(conflict_dir)
        source_item = next(i for i in items if i.video.name == source.name)
        existing_item = next(i for i in items if i.video.name == existing.name)
        self.assertEqual(source_item.normalize_status, app.NORMALIZE_TARGET_EXISTS)
        self.assertFalse(source_item.can_rename)
        self.assertEqual(existing_item.normalize_status, app.NORMALIZE_UNCHANGED)
        succeeded, failed = app.rename_videos(items)
        self.assertEqual((succeeded, failed), (0, []))
        self.assertEqual(existing.read_bytes(), b"existing-target-must-survive")
        self.assertEqual(source.read_bytes(), b"incoming-source")
        self.assertEqual({p.name for p in conflict_dir.glob("*.mp4")},
                         {"4k688.com@JUR-928-LTX.mp4", "JUR-928-U-LTX.mp4"})
        # The canonical existing video also owns the single same-name .srt.
        other = conflict_dir / "JUR-928-U-LTX.srt"; other.write_bytes(data)
        with self.assertRaises(FileExistsError):
            app.download(existing_item, candidate, fetcher=lambda url: data.replace(b"00:00:01,000", b"00:00:09,000"))
        self.assertEqual(other.read_bytes(), data)


if __name__ == "__main__":
    unittest.main()
