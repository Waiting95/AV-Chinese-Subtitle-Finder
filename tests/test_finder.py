import errno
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

    def test_download_tolerates_transient_fsync_bad_descriptor(self):
        # CloudDrive2/WinFsp mounts can transiently reject FlushFileBuffers.
        error = OSError(errno.EBADF, "Bad file descriptor")
        with patch.object(app, "fetch", return_value=self.data), \
                patch.object(app.os, "fsync", side_effect=error):
            saved = app.download(self.item, self.candidate)
        self.assertEqual(saved, self.target)
        self.assertEqual(self.target.read_bytes(), self.data)
        self.assertFalse(list(self.folder.glob("*.part")))

    def test_download_retries_transient_bad_descriptor_while_writing(self):
        real_write = app._write_subtitle_temp
        error = OSError(errno.EBADF, "Bad file descriptor")
        calls = []

        def flaky_write(temporary, data):
            calls.append(1)
            if len(calls) == 1:
                raise error
            real_write(temporary, data)

        with patch.object(app, "fetch", return_value=self.data), \
                patch.object(app, "_write_subtitle_temp", side_effect=flaky_write) as writer, \
                patch.object(app.time, "sleep") as sleep:
            saved = app.download(self.item, self.candidate)
        self.assertEqual(writer.call_count, 2)
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(sleep.call_args.args[0], app.DOWNLOAD_RETRY_DELAY)
        self.assertEqual(saved, self.target)
        self.assertEqual(self.target.read_bytes(), self.data)
        self.assertFalse(list(self.folder.glob("*.part")))

    def test_download_gives_up_after_persistent_bad_descriptor_without_partial_srt(self):
        error = OSError(errno.EBADF, "Bad file descriptor")
        with patch.object(app, "fetch", return_value=self.data), \
                patch.object(app, "_write_subtitle_temp", side_effect=error) as writer, \
                patch.object(app.time, "sleep") as sleep:
            with self.assertRaises(OSError) as caught:
                app.download(self.item, self.candidate)
        self.assertEqual(caught.exception.errno, errno.EBADF)
        self.assertIn(f"已尝试 {app.DOWNLOAD_WRITE_ATTEMPTS} 次", str(caught.exception))
        self.assertEqual(writer.call_count, app.DOWNLOAD_WRITE_ATTEMPTS)
        self.assertEqual(sleep.call_count, app.DOWNLOAD_WRITE_ATTEMPTS - 1)
        self.assertFalse(self.target.exists())
        self.assertFalse(list(self.folder.glob("*.part")))
        self.assertEqual(list(self.folder.iterdir()), [self.item.video])

    def test_cleanup_failure_cannot_mask_successfully_saved_subtitle(self):
        error = OSError(errno.EBADF, "Bad file descriptor")
        with patch.object(app, "fetch", return_value=self.data), \
                patch.object(app, "_discard_subtitle_temp", side_effect=error):
            saved = app.download(self.item, self.candidate)
        self.assertEqual(saved, self.target)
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


class NormalizationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.srt_data = b"1\n00:00:01,000 --> 00:00:02,000\nhello\n"

    def make_video(self, relative: str, data: bytes | None = None) -> Path:
        path = self.folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(relative.encode("utf-8") if data is None else data)
        return path

    def by_name(self, items):
        return {item.video.name: item for item in items}

    def test_required_normalization_examples(self):
        cases = {
            "NDR-010_iris2〔LTX〕.mp4": "NDR-010-U-LTX.mp4",
            "4k688.com@JUR-928-LTX.mp4": "JUR-928-U-LTX.mp4",
            "WWW.98T.LA@MEYD-911_restored.mp4": "MEYD-911-U.mp4",
            "489155.com@SNOS-419-UC.mp4": "SNOS-419-UC.mp4",
            "JUR-928.mp4": "JUR-928.mp4",
            "JUR-819-UC（强逼儿媳）.mp4": "JUR-819-UC.mp4",
            "JUR-819-UC(说明).mp4": "JUR-819-UC.mp4",
        }
        for original, expected in cases.items():
            with self.subTest(original=original):
                normalized = app.normalize_video_name(Path(original))
                self.assertIsNotNone(normalized)
                self.assertEqual(normalized.name, expected)
                self.assertEqual(normalized, Path(expected))

    def test_markers_are_idempotent_and_never_duplicate_u(self):
        cases = {
            "MEYD-911_restored.mp4": "MEYD-911-U.mp4",
            "JUR-928_restored_LTX.mp4": "JUR-928-U-LTX.mp4",
            "JUR-928-restored-LTX-C.mp4": "JUR-928-U-LTX-C.mp4",
            "JUR-928_LTX_UC.mp4": "JUR-928-UC-LTX.mp4",
            "JUR-928_restored_UC.mp4": "JUR-928-UC.mp4",
            "JUR-928_restored_UC_LTX.mp4": "JUR-928-UC-LTX.mp4",
            "JUR-928-UC-LTX.mp4": "JUR-928-UC-LTX.mp4",
            "JUR-928-U-LTX-UC.mp4": "JUR-928-UC-LTX.mp4",
            "JUR-928-U-LTX.mp4": "JUR-928-U-LTX.mp4",
            "JUR-928-U.mp4": "JUR-928-U.mp4",
            "JUR-928-U-C.mp4": "JUR-928-U-C.mp4",
            "JUR-928-LTX.mp4": "JUR-928-U-LTX.mp4",
            "JUR-040-C.mp4": "JUR-040-C.mp4",
            "SNOS-419-UC.mp4": "SNOS-419-UC.mp4",
            "jur-928_restored_ltx.mkv": "JUR-928-U-LTX.mkv",
            "MEYD-911_restored.MOV": "MEYD-911-U.MOV",
        }
        for original, expected in cases.items():
            with self.subTest(original=original):
                normalized = app.normalize_video_name(Path(original))
                self.assertIsNotNone(normalized)
                self.assertEqual(normalized.name, expected)
                # Applying the rule again must leave the canonical name untouched.
                self.assertEqual(app.normalize_video_name(normalized), normalized)

    def test_uc_with_ltx_keeps_uc_before_ltx_and_never_duplicates_u(self):
        cases = {
            "EBWH-294-UC-LTX（儿媳被下药）.mkv": "EBWH-294-UC-LTX.mkv",
            "EBWH-294-UC-LTX（儿媳被下药） .mkv": "EBWH-294-UC-LTX.mkv",
            "EBWH-294-UC-LTX(说明).mp4": "EBWH-294-UC-LTX.mp4",
            "EBWH-294-UC_LTX.mp4": "EBWH-294-UC-LTX.mp4",
            "EBWH-294-LTX-UC.mp4": "EBWH-294-UC-LTX.mp4",
            "EBWH-294-restored-UC-LTX.mp4": "EBWH-294-UC-LTX.mp4",
            # Repair names already rewritten by the buggy v1.1.0 ordering.
            "EBWH-294-U-LTX-UC.mkv": "EBWH-294-UC-LTX.mkv",
            "EBWH-294-U-LTX-UC.mp4": "EBWH-294-UC-LTX.mp4",
        }
        for original, expected in cases.items():
            with self.subTest(original=original):
                normalized = app.normalize_video_name(Path(original))
                self.assertIsNotNone(normalized)
                self.assertEqual(normalized.name, expected)
                self.assertNotIn("U-LTX-UC", normalized.name)
                self.assertNotIn("-U-UC", normalized.name)
                self.assertEqual(app.normalize_video_name(normalized), normalized)

    def test_uc_ltx_rename_rescan_skips_and_repairs_v110_output(self):
        original = self.make_video("EBWH-294-UC-LTX（儿媳被下药）.mkv", b"original arrangement")
        legacy = self.make_video("EBWH-295-U-LTX-UC.mp4", b"wrongly normalized by v1.1.0")
        items = app.scan_folder(self.folder)
        preview = self.by_name(items)
        self.assertEqual(preview[original.name].normalized.name, "EBWH-294-UC-LTX.mkv")
        self.assertEqual(preview[original.name].normalize_status, app.NORMALIZE_CHINESE)
        self.assertTrue(preview[original.name].can_rename)
        self.assertEqual(preview[legacy.name].normalized.name, "EBWH-295-UC-LTX.mp4")
        self.assertTrue(preview[legacy.name].can_rename)

        succeeded, failed = app.rename_videos(items)
        self.assertEqual((succeeded, failed), (2, []))
        corrected = self.folder / "EBWH-294-UC-LTX.mkv"
        repaired = self.folder / "EBWH-295-UC-LTX.mp4"
        self.assertFalse(original.exists())
        self.assertFalse(legacy.exists())
        self.assertEqual(corrected.read_bytes(), b"original arrangement")
        self.assertEqual(repaired.read_bytes(), b"wrongly normalized by v1.1.0")
        self.assertEqual({path.name for path in self.folder.iterdir()}, {corrected.name, repaired.name})

        after = self.by_name(app.scan_folder(self.folder))
        for name in ("EBWH-294-UC-LTX.mkv", "EBWH-295-UC-LTX.mp4"):
            with self.subTest(name=name):
                self.assertEqual(after[name].normalize_status, app.NORMALIZE_CHINESE)
                self.assertEqual(after[name].status, "已跳过：视频标记含中文字幕")
                self.assertFalse(after[name].can_rename)
                self.assertEqual(app.normalize_video_name(after[name].video), after[name].video)

    def test_ucode_and_ch_are_not_chinese_marker_codes(self):
        cases = {
            "JUR-040-UCODE.mp4": "JUR-040.mp4",
            "JUR-040-CH.mp4": "JUR-040.mp4",
        }
        for original, expected in cases.items():
            with self.subTest(original=original):
                normalized = app.normalize_video_name(Path(original))
                self.assertEqual(normalized.name, expected)
                self.assertNotIn("-UC", normalized.name)
                self.assertNotIn("-C", normalized.name)
                item = app.Item(Path(original), app.extract_code(original))
                self.assertFalse(app.has_chinese_video_marker(item))

    def test_all_supported_extensions_keep_their_original_spelling(self):
        for extension in sorted(app.VIDEO_EXTS):
            with self.subTest(extension=extension):
                original = Path(f"4k688.com@JUR-928-LTX{extension}")
                expected = Path(f"JUR-928-U-LTX{extension}")
                self.assertEqual(app.normalize_video_name(original), expected)
        self.assertEqual(app.normalize_video_name(Path("JUR-928.MKV")).name, "JUR-928.MKV")
        for name in ("JUR-928.txt", "JUR-928.srt", "JUR-928", "JUR-928.mp4.part"):
            with self.subTest(unsupported=name):
                self.assertIsNone(app.normalize_video_name(Path(name)))

    def test_site_prefixes_and_plain_numbers(self):
        self.assertEqual(app.extract_code("4k688.com@JUR-928-LTX.mp4"), "JUR-928")
        self.assertEqual(app.extract_code("WWW.98T.LA@MEYD-911_restored.mp4"), "MEYD-911")
        self.assertEqual(app.extract_code("489155.com@SNOS-419-UC.mp4"), "SNOS-419")
        self.assertEqual(app.extract_code("hhd800.com@JUR-928-LTX.mp4"), "JUR-928")
        self.assertEqual(app.extract_code("HEVC-10bit JUR-928.mp4"), "JUR-928")
        self.assertEqual(
            app.normalize_video_name(Path("hhd800.com@JUR-928-LTX.mp4")).name,
            "JUR-928-U-LTX.mp4",
        )
        for name in ("123456.mp4", "2024-12-20.mp4", "IMG_123456.mp4", "VIDEO_2024.mp4", "未知文件名.mp4"):
            with self.subTest(name=name):
                self.assertIsNone(app.extract_code(name))
                self.assertIsNone(app.normalize_video_name(Path(name)))

    def test_existing_target_is_a_conflict_and_is_never_overwritten(self):
        source = self.make_video("4k688.com@JUR-928-LTX.mp4", b"incoming video")
        target = self.make_video("JUR-928-U-LTX.mp4", b"existing target")
        items = app.scan_folder(self.folder)
        item = next(i for i in items if i.video == source)
        self.assertEqual(item.normalized, target)
        self.assertEqual(item.normalize_status, app.NORMALIZE_TARGET_EXISTS)
        self.assertFalse(item.can_rename)

        self.assertEqual(app.rename_videos(items), (0, []))
        self.assertEqual(source.read_bytes(), b"incoming video")
        self.assertEqual(target.read_bytes(), b"existing target")
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), sorted([source.name, target.name]))

        # A target appearing after the preview must also be rejected at execution.
        source2 = self.make_video("489155.com@SNOS-419-UC.mp4", b"second incoming")
        items = app.scan_folder(self.folder)
        item2 = next(i for i in items if i.video == source2)
        target2 = self.folder / "SNOS-419-UC.mp4"
        self.assertTrue(item2.can_rename)
        target2.write_bytes(b"appeared later")
        self.assertFalse(app.rename_video(item2))
        self.assertEqual(item2.normalize_status, app.NORMALIZE_TARGET_EXISTS)
        self.assertTrue(source2.is_file())
        self.assertEqual(target2.read_bytes(), b"appeared later")

    def test_two_sources_with_same_normalized_target_are_both_conflicts(self):
        first = self.make_video("4k688.com@JUR-928-LTX.mp4", b"first")
        second = self.make_video("WWW.98T.LA@JUR-928_restored_LTX.mp4", b"second")
        items = app.scan_folder(self.folder)
        self.assertEqual(len(items), 2)
        for item in items:
            self.assertEqual(item.normalized.name, "JUR-928-U-LTX.mp4")
            self.assertEqual(item.normalize_status, app.NORMALIZE_DUPLICATE)
            self.assertFalse(item.can_rename)
        self.assertEqual(app.rename_videos(items), (0, []))
        self.assertTrue(first.is_file())
        self.assertTrue(second.is_file())
        self.assertFalse((self.folder / "JUR-928-U-LTX.mp4").exists())

    def test_unrecognized_videos_are_not_renamed(self):
        originals = [
            self.make_video("未知文件名.mp4"),
            self.make_video("123456.mkv"),
            self.make_video("IMG_123456.mp4"),
        ]
        items = app.scan_folder(self.folder)
        self.assertEqual(len(items), 3)
        for item in items:
            self.assertIsNone(item.code)
            self.assertIsNone(item.normalized)
            self.assertEqual(item.normalize_status, app.NORMALIZE_MANUAL)
            self.assertFalse(item.can_rename)
            self.assertEqual(item.status, "未识别番号，需要手动处理")
        self.assertEqual(app.rename_videos(items), (0, []))
        for path in originals:
            self.assertTrue(path.is_file())

    def test_batch_rename_recursive_rescan_and_subtitle_pipeline(self):
        top = self.make_video("4k688.com@JUR-928-LTX.mp4", b"ltx video")
        annotated_uc = self.make_video("JUR-819-UC（强逼儿媳）.mp4", b"uc video")
        nested = self.make_video("子目录/NDR-010_iris2〔LTX〕.mkv", b"mkv video")
        restored = self.make_video("子目录/WWW.98T.LA@MEYD-911_restored.mov", b"mov video")
        plain = self.make_video("JUR-040.mp4", b"plain video")
        existing_uc = self.make_video("SNOS-419-UC.avi", b"existing uc")
        unknown = self.make_video("未知文件名.mp4", b"mystery")

        nonrecursive = {item.video.name for item in app.scan_folder(self.folder)}
        self.assertNotIn(nested.name, nonrecursive)

        items = app.scan_folder(self.folder, recursive=True)
        preview = self.by_name(items)
        self.assertEqual(len(items), 7)
        self.assertEqual(preview[top.name].normalized.name, "JUR-928-U-LTX.mp4")
        self.assertEqual(preview[top.name].normalize_status, app.NORMALIZE_RENAMEABLE)
        self.assertTrue(preview[top.name].can_rename)
        self.assertEqual(preview[annotated_uc.name].normalized.name, "JUR-819-UC.mp4")
        self.assertEqual(preview[annotated_uc.name].normalize_status, app.NORMALIZE_CHINESE)
        self.assertTrue(preview[annotated_uc.name].can_rename)
        self.assertEqual(preview[nested.name].normalized.name, "NDR-010-U-LTX.mkv")
        self.assertEqual(preview[restored.name].normalized.name, "MEYD-911-U.mov")
        self.assertEqual(preview[plain.name].normalized, plain)
        self.assertEqual(preview[plain.name].normalize_status, app.NORMALIZE_UNCHANGED)
        self.assertFalse(preview[plain.name].can_rename)
        self.assertEqual(preview[existing_uc.name].normalize_status, app.NORMALIZE_CHINESE)
        self.assertFalse(preview[existing_uc.name].can_rename)
        self.assertTrue(preview[existing_uc.name].status.startswith("已跳过"))
        self.assertIsNone(preview[unknown.name].normalized)
        self.assertEqual(preview[unknown.name].normalize_status, app.NORMALIZE_MANUAL)

        succeeded, failed = app.rename_videos(items)
        self.assertEqual((succeeded, failed), (4, []))
        new_top = self.folder / "JUR-928-U-LTX.mp4"
        new_uc = self.folder / "JUR-819-UC.mp4"
        new_nested = self.folder / "子目录" / "NDR-010-U-LTX.mkv"
        new_restored = self.folder / "子目录" / "MEYD-911-U.mov"
        for old, new, data in (
            (top, new_top, b"ltx video"),
            (annotated_uc, new_uc, b"uc video"),
            (nested, new_nested, b"mkv video"),
            (restored, new_restored, b"mov video"),
        ):
            self.assertFalse(old.exists())
            self.assertEqual(new.read_bytes(), data)
        for untouched in (plain, existing_uc, unknown):
            self.assertTrue(untouched.is_file())

        refreshed = app.scan_folder(self.folder, recursive=True)
        after = self.by_name(refreshed)
        self.assertEqual(len(refreshed), 7)
        self.assertEqual(after[new_top.name].code, "JUR-928")
        self.assertEqual(after[new_top.name].normalize_status, app.NORMALIZE_UNCHANGED)
        self.assertEqual(after[new_top.name].status, "待搜索")
        self.assertEqual(after[new_uc.name].code, "JUR-819")
        self.assertEqual(after[new_uc.name].normalize_status, app.NORMALIZE_CHINESE)
        self.assertEqual(after[new_uc.name].status, "已跳过：视频标记含中文字幕")
        self.assertEqual(after[new_nested.name].code, "NDR-010")
        self.assertEqual(after[new_nested.name].normalize_status, app.NORMALIZE_UNCHANGED)
        self.assertEqual(after[new_restored.name].code, "MEYD-911")
        self.assertEqual(after[new_restored.name].normalize_status, app.NORMALIZE_UNCHANGED)
        self.assertTrue(after[existing_uc.name].status.startswith("已跳过"))
        self.assertEqual(after[unknown.name].normalize_status, app.NORMALIZE_MANUAL)
        self.assertEqual(after[unknown.name].status, "未识别番号，需要手动处理")

        # The renamed video keeps its full normalized stem for the downloaded SRT.
        target_item = after[new_top.name]
        self.assertFalse(app.skip_unneeded(target_item))
        candidate = app.Candidate("JUR-928", "page", zh_url="download")
        with patch.object(app, "fetch", return_value=self.srt_data):
            saved = app.download(target_item, candidate)
        self.assertEqual(saved, new_top.with_suffix(".srt"))
        self.assertEqual(saved.name, "JUR-928-U-LTX.srt")
        self.assertEqual(saved.read_bytes(), self.srt_data)
        final = self.by_name(app.scan_folder(self.folder, recursive=True))
        self.assertEqual(final[new_top.name].status, "已跳过：同名字幕已存在")

    def test_rename_never_changes_or_deletes_existing_srt(self):
        source = self.make_video("4k688.com@JUR-928-LTX.mp4", b"video one")
        old_srt = source.with_suffix(".srt")
        old_srt.write_bytes(b"existing paired subtitle")
        source2 = self.make_video("489155.com@JUR-040-LTX.mp4", b"video two")
        target_srt = self.folder / "JUR-040-U-LTX.srt"
        target_srt.write_bytes(b"existing target-side subtitle")

        items = app.scan_folder(self.folder)
        self.assertEqual(len(items), 2)
        self.assertTrue(all(item.can_rename for item in items))
        succeeded, failed = app.rename_videos(items)
        self.assertEqual((succeeded, failed), (2, []))
        self.assertEqual(old_srt.read_bytes(), b"existing paired subtitle")
        self.assertEqual(target_srt.read_bytes(), b"existing target-side subtitle")
        self.assertFalse((self.folder / "JUR-928-U-LTX.srt").exists())
        self.assertTrue((self.folder / "JUR-928-U-LTX.mp4").is_file())
        self.assertTrue((self.folder / "JUR-040-U-LTX.mp4").is_file())

        after = self.by_name(app.scan_folder(self.folder))
        self.assertEqual(after["JUR-928-U-LTX.mp4"].status, "待搜索")
        self.assertEqual(after["JUR-040-U-LTX.mp4"].status, "已跳过：同名字幕已存在")

    def test_failed_rename_keeps_source_and_reports_failure(self):
        source = self.make_video("489155.com@SNOS-419-LTX.mp4", b"video data")
        items = app.scan_folder(self.folder)
        item = items[0]
        self.assertTrue(item.can_rename)
        with patch.object(app, "_rename_no_overwrite", side_effect=PermissionError(13, "拒绝访问")):
            succeeded, failed = app.rename_videos(items)
        self.assertEqual(succeeded, 0)
        self.assertEqual(failed, [item])
        self.assertTrue(item.normalize_status.startswith(app.NORMALIZE_FAILED_PREFIX))
        self.assertFalse(item.can_rename)
        self.assertTrue(source.is_file())
        self.assertEqual(source.read_bytes(), b"video data")
        self.assertFalse((self.folder / "SNOS-419-U-LTX.mp4").exists())
        # A fresh scan still sees work to do; failure is never shown as success.
        again = app.scan_folder(self.folder)[0]
        self.assertEqual(again.normalize_status, app.NORMALIZE_RENAMEABLE)
        self.assertTrue(again.can_rename)

    def test_lowercase_legacy_names_are_renamed_to_canonical_uppercase(self):
        plain = self.make_video("jur-928.mp4", b"plain lower")
        restored = self.make_video("meyd-911_restored.mkv", b"restored lower")
        items = app.scan_folder(self.folder)
        preview = self.by_name(items)
        self.assertEqual(preview[plain.name].normalized.name, "JUR-928.mp4")
        self.assertEqual(preview[restored.name].normalized.name, "MEYD-911-U.mkv")
        self.assertTrue(preview[plain.name].can_rename)
        self.assertTrue(preview[restored.name].can_rename)

        succeeded, failed = app.rename_videos(items)
        self.assertEqual((succeeded, failed), (2, []))
        names = {path.name for path in self.folder.iterdir()}
        self.assertEqual(names, {"JUR-928.mp4", "MEYD-911-U.mkv"})
        self.assertEqual((self.folder / "JUR-928.mp4").read_bytes(), b"plain lower")
        self.assertEqual((self.folder / "MEYD-911-U.mkv").read_bytes(), b"restored lower")
        after = self.by_name(app.scan_folder(self.folder))
        self.assertEqual(after["JUR-928.mp4"].normalize_status, app.NORMALIZE_UNCHANGED)
        self.assertEqual(after["MEYD-911-U.mkv"].normalize_status, app.NORMALIZE_UNCHANGED)

    def test_gui_preview_confirm_cancel_and_refresh(self):
        renameable = self.make_video("4k688.com@JUR-928-LTX.mp4", b"ltx")
        annotated = self.make_video("JUR-819-UC（说明）.mp4", b"uc")
        conflict_source = self.make_video("WWW.98T.LA@MEYD-911_restored.mp4", b"incoming")
        existing = self.make_video("MEYD-911-U.mp4", b"keep")
        unknown = self.make_video("未知文件名.mp4", b"mystery")

        def interact(root):
            def descendants(widget):
                for child in widget.winfo_children():
                    yield child
                    yield from descendants(child)

            controls = list(descendants(root))
            choose = next(w for w in controls if isinstance(w, ttk.Button) and w["text"] == "选择文件夹")
            rename = next(w for w in controls if isinstance(w, ttk.Button) and w["text"] == "执行重命名")
            table = next(w for w in controls if isinstance(w, ttk.Treeview))

            def rows():
                return {table.set(iid, "video"): iid for iid in table.get_children()}

            def values(original):
                iid = rows()[original]
                return {column: table.set(iid, column) for column in ("code", "video", "normalized", "rename_status", "status")}

            try:
                choose.invoke()
                self.assertEqual(len(rows()), 5)
                row = values("4k688.com@JUR-928-LTX.mp4")
                self.assertEqual(row["code"], "JUR-928")
                self.assertEqual(row["normalized"], "JUR-928-U-LTX.mp4")
                self.assertEqual(row["rename_status"], app.NORMALIZE_RENAMEABLE)
                self.assertEqual(row["status"], "待搜索")
                row = values("JUR-819-UC（说明）.mp4")
                self.assertEqual(row["normalized"], "JUR-819-UC.mp4")
                self.assertEqual(row["rename_status"], app.NORMALIZE_CHINESE)
                row = values("WWW.98T.LA@MEYD-911_restored.mp4")
                self.assertEqual(row["normalized"], "MEYD-911-U.mp4")
                self.assertEqual(row["rename_status"], app.NORMALIZE_TARGET_EXISTS)
                row = values("未知文件名.mp4")
                self.assertEqual(row["code"], "未识别")
                self.assertEqual(row["normalized"], "未识别")
                self.assertEqual(row["rename_status"], app.NORMALIZE_MANUAL)

                # First confirmation is declined: nothing may move.
                rename.invoke()
                self.assertTrue(renameable.exists())
                self.assertTrue(annotated.exists())
                self.assertFalse((self.folder / "JUR-928-U-LTX.mp4").exists())

                # Second confirmation is accepted: safe rows are renamed and list refreshed.
                rename.invoke()
                self.assertFalse(renameable.exists())
                self.assertTrue((self.folder / "JUR-928-U-LTX.mp4").is_file())
                self.assertFalse(annotated.exists())
                self.assertTrue((self.folder / "JUR-819-UC.mp4").is_file())
                self.assertTrue(conflict_source.is_file())
                self.assertEqual(existing.read_bytes(), b"keep")
                self.assertTrue(unknown.is_file())

                updated = rows()
                self.assertIn("JUR-928-U-LTX.mp4", updated)
                self.assertIn("JUR-819-UC.mp4", updated)
                self.assertNotIn("4k688.com@JUR-928-LTX.mp4", updated)
                row = values("JUR-928-U-LTX.mp4")
                self.assertEqual(row["normalized"], "JUR-928-U-LTX.mp4")
                self.assertEqual(row["rename_status"], app.NORMALIZE_UNCHANGED)
                self.assertEqual(row["status"], "待搜索")
                row = values("JUR-819-UC.mp4")
                self.assertEqual(row["rename_status"], app.NORMALIZE_CHINESE)
                self.assertEqual(row["status"], "已跳过：视频标记含中文字幕")
                row = values("WWW.98T.LA@MEYD-911_restored.mp4")
                self.assertEqual(row["rename_status"], app.NORMALIZE_TARGET_EXISTS)
                row = values("未知文件名.mp4")
                self.assertEqual(row["rename_status"], app.NORMALIZE_MANUAL)
            finally:
                root.destroy()

        with patch("tkinter.filedialog.askdirectory", return_value=str(self.folder)), \
                patch("tkinter.messagebox.askyesno", side_effect=[False, True]) as confirm, \
                patch.object(tk.Tk, "mainloop", interact):
            app.run_gui()
        self.assertEqual(confirm.call_count, 2)
        preview = confirm.call_args_list[0].args[1]
        self.assertIn("4k688.com@JUR-928-LTX.mp4  →  JUR-928-U-LTX.mp4", preview)
        self.assertIn("不覆盖任何已有文件", preview)
        self.assertIn("不改动、不删除、不重命名已有 .srt 字幕", preview)

    def test_gui_failure_does_not_claim_success(self):
        source = self.make_video("4k688.com@JUR-928-LTX.mp4", b"video data")
        target = self.folder / "JUR-928-U-LTX.mp4"

        def interact(root):
            def descendants(widget):
                for child in widget.winfo_children():
                    yield child
                    yield from descendants(child)

            controls = list(descendants(root))
            choose = next(w for w in controls if isinstance(w, ttk.Button) and w["text"] == "选择文件夹")
            rename = next(w for w in controls if isinstance(w, ttk.Button) and w["text"] == "执行重命名")
            table = next(w for w in controls if isinstance(w, ttk.Treeview))
            try:
                choose.invoke()
                with patch.object(app, "_rename_no_overwrite", side_effect=PermissionError(13, "拒绝访问")):
                    rename.invoke()
                self.assertEqual(table.get_children(), ("0",))
                self.assertEqual(table.set("0", "video"), source.name)
                self.assertEqual(table.set("0", "normalized"), target.name)
                self.assertTrue(table.set("0", "rename_status").startswith(app.NORMALIZE_FAILED_PREFIX))
                self.assertIn("拒绝访问", table.set("0", "rename_status"))
                self.assertTrue(source.is_file())
                self.assertFalse(target.exists())
                labels = [w for w in controls if isinstance(w, ttk.Label) and str(w.cget("textvariable"))]
                status_texts = [str(root.getvar(str(w.cget("textvariable")))) for w in labels]
                self.assertTrue(any("成功 0 个，失败 1 个" in text for text in status_texts))
            finally:
                root.destroy()

        with patch("tkinter.filedialog.askdirectory", return_value=str(self.folder)), \
                patch("tkinter.messagebox.askyesno", return_value=True), \
                patch("tkinter.messagebox.showwarning") as warning, \
                patch.object(tk.Tk, "mainloop", interact):
            app.run_gui()
        self.assertEqual(warning.call_count, 1)
        self.assertEqual(warning.call_args.args[0], "部分重命名失败")
        self.assertIn("成功 0 个，失败 1 个", warning.call_args.args[1])
        self.assertIn("拒绝访问", warning.call_args.args[1])
