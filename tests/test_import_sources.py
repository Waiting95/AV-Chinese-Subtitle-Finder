"""v2.0.2 durable import-source scanning, dedup, cancellation and copy tests."""

from __future__ import annotations

from pathlib import Path
import os
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

import import_sources as imp
import subtitle_finder as app
from search_cache import Candidate


class ImportSourcesTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "data"
        self.data.mkdir()

    def video(self, name, folder=None, data=b"video placeholder"):
        folder = folder or self.data
        folder.mkdir(parents=True, exist_ok=True)
        p = folder / name
        p.write_bytes(data)
        return p

    @staticmethod
    def names(result):
        items = result.new_items if hasattr(result, "new_items") else result
        return [item.video.name for item in items]

    def test_hover_summary_is_top_level_and_strictly_lexical(self):
        paths = [self.data / "ABC-123.MP4", self.data / "folder", self.data / "note.txt"]
        with patch.object(imp.os, "stat", side_effect=AssertionError("hover must not stat")), \
             patch.object(imp.os, "scandir", side_effect=AssertionError("hover must not scandir")):
            summary = imp.summarize_drop_paths(paths)
        self.assertEqual((summary.videos, summary.folders, summary.ignored, summary.total), (1, 1, 1, 3))
        self.assertEqual(summary.acceptable, 2)
        self.assertEqual(imp.summarize_drop_paths([self.data / "only.mp4"]).acceptable, 1)
        self.assertEqual(imp.summarize_drop_paths([self.data / "only.txt"]).acceptable, 0)
        self.assertEqual(imp.summarize_drop_paths([]).total, 0)

    def test_video_exts_are_reused_not_duplicated(self):
        folder = self.root / "exts"
        mp4 = self.video("UPPER-001.MP4", folder)
        odd = self.video("ODD-002.webm", folder)
        self.assertEqual(self.names(app.scan_folder(folder)), ["UPPER-001.MP4"])
        try:
            app.VIDEO_EXTS.add(".webm")
            self.assertIn(".webm", app.VIDEO_EXTS)
            self.assertEqual(imp.summarize_drop_paths([odd]).videos, 1)
            result = imp.scan_import([folder], recursive=False)
            self.assertEqual(set(self.names(result)), {"UPPER-001.MP4", "ODD-002.webm"})
            self.assertEqual(result.added, 2)
        finally:
            app.VIDEO_EXTS.discard(".webm")
        self.assertNotIn(".webm", imp.core.VIDEO_EXTS)

    def test_windows_path_spellings_dedup_but_same_code_versions_survive(self):
        a = self.video("ABC-123.mp4")
        variant = self.video("ABC-123-U-LTX.mp4")
        spellings = [a, a.as_posix(), str(a.parent / "." / a.name)]
        if os.name == "nt":
            # Case-insensitive Windows path, mixed separators and redundant slashes.
            spellings += [
                Path(str(a).upper()),
                str(a).replace("\\", "/").replace("/", "\\\\"),
            ]
        result = imp.scan_import(spellings)
        self.assertEqual(self.names(result), ["ABC-123.mp4"])
        self.assertEqual(result.added, 1)
        self.assertEqual(result.duplicates, 1)
        self.assertEqual(len(result.sources), 1)

        both = imp.scan_import([a, variant])
        self.assertEqual(set(self.names(both)), {"ABC-123.mp4", "ABC-123-U-LTX.mp4"})
        self.assertEqual(both.added, 2)
        self.assertEqual(both.duplicates, 0)
        self.assertEqual(imp.scan_import([a, a]).duplicates, 1)

    def test_recursive_switch_applies_to_folders_only_not_direct_files(self):
        folder = self.root / "tree"
        top = self.video("TOP-001.mp4", folder)
        child = self.video("CHILD-002.mp4", folder / "child")
        deep = self.video("DEEP-003.mp4", folder / "child" / "grand")
        direct = imp.scan_import([top], recursive=True)
        self.assertEqual(self.names(direct), ["TOP-001.mp4"])
        no = imp.scan_import([folder], recursive=False)
        self.assertEqual(self.names(no), ["TOP-001.mp4"])
        yes = imp.scan_import([folder], recursive=True)
        self.assertEqual(set(self.names(yes)), {"TOP-001.mp4", "CHILD-002.mp4", "DEEP-003.mp4"})
        self.assertNotEqual(direct.added, 3)
        self.assertTrue(top.exists() and child.exists() and deep.exists())

    def test_parent_and_child_roots_are_scanned_once_and_explicit_file_dedups(self):
        folder = self.root / "overlap"
        top = self.video("TOP-001.mp4", folder)
        child_dir = folder / "child"
        self.video("CHILD-002.mp4", child_dir)
        original_scandir = os.scandir
        calls = []

        def recording_scandir(path):
            calls.append(Path(path))
            return original_scandir(path)

        with patch.object(imp.os, "scandir", side_effect=recording_scandir):
            result = imp.scan_import([child_dir, folder, top, top], recursive=True)
        self.assertEqual(set(self.names(result)), {"TOP-001.mp4", "CHILD-002.mp4"})
        self.assertEqual(result.added, 2)
        # The explicit file is one duplicated path key; repeating it does not
        # inflate duplicates twice.  The child root was not opened twice.
        self.assertEqual(result.duplicates, 1)
        self.assertEqual(sum(1 for p in calls if os.path.normcase(str(p)) == os.path.normcase(str(child_dir))), 1)
        self.assertEqual(sum(1 for p in calls if os.path.normcase(str(p)) == os.path.normcase(str(folder))), 1)
        self.assertEqual(len(result.sources), 3)

    @unittest.skipUnless(os.name == "nt", "Windows junction coverage")
    def test_windows_junction_cycle_is_not_followed(self):
        import _winapi

        folder = self.root / "junction-tree"
        self.video("ONLY-001.mp4", folder)
        junction = folder / "loop"
        _winapi.CreateJunction(str(folder), str(junction))
        try:
            result = imp.scan_import([folder], recursive=True)
            self.assertEqual(self.names(result), ["ONLY-001.mp4"])
            self.assertEqual(result.added, 1)
            self.assertEqual(result.errors, [])
            # Even when the junction is the explicit top-level root, the
            # identity guard prevents revisiting it through its own child.
            via_link = imp.scan_import([junction], recursive=True)
            self.assertEqual(self.names(via_link), ["ONLY-001.mp4"])
            self.assertEqual(via_link.errors, [])
        finally:
            # Remove the junction itself before TemporaryDirectory recursively
            # cleans the real directory tree.
            try:
                os.rmdir(junction)
            except OSError:
                pass

    def test_unreadable_child_and_missing_paths_do_not_abort_batch(self):
        folder = self.root / "mixed"
        self.video("GOOD-001.mp4", folder)
        bad = folder / "bad"
        self.video("LOCKED-002.mp4", bad)
        self.video("GOOD-003.mp4", folder)
        original = os.scandir

        def guarded(path):
            if os.path.normcase(str(path)) == os.path.normcase(str(bad)):
                raise PermissionError(13, "Access denied", str(path))
            return original(path)

        missing = self.root / "does-not-exist"
        with patch.object(imp.os, "scandir", side_effect=guarded):
            result = imp.scan_import([folder, missing], recursive=True)
        self.assertEqual(set(self.names(result)), {"GOOD-001.mp4", "GOOD-003.mp4"})
        self.assertEqual(result.added, 2)
        self.assertEqual(result.failed_directories, 1)
        self.assertEqual(result.other_errors, 1)
        self.assertTrue(any(issue.path == bad for issue in result.errors))
        self.assertTrue(any(issue.path == missing for issue in result.errors))
        self.assertIn("1 个目录无法访问", imp.format_import_outcome(result)[0])

    def test_disappearing_directory_file_is_skipped_as_nonfatal_error(self):
        folder = self.root / "vanish"
        good = self.video("GOOD-001.mp4", folder)
        gone = self.video("GONE-002.mp4", folder)
        original_stat = os.stat

        def flaky_stat(path, *args, **kwargs):
            if os.path.normcase(str(path)) == os.path.normcase(str(gone)):
                raise FileNotFoundError(2, "The file vanished during scan", str(path))
            return original_stat(path, *args, **kwargs)

        with patch.object(imp.os, "stat", side_effect=flaky_stat):
            result = imp.scan_import([folder], recursive=True)
        self.assertEqual(self.names(result), ["GOOD-001.mp4"])
        self.assertEqual(result.added, 1)
        self.assertTrue(any(issue.path == gone for issue in result.errors))
        self.assertTrue(good.exists())

    def test_empty_folder_unsupported_and_missing_messages_keep_counts_honest(self):
        empty = self.root / "empty"
        empty.mkdir()
        note = self.root / "readme.txt"
        note.write_text("not a video", encoding="utf-8")
        missing = self.root / "absent"
        result = imp.scan_import([empty, note, missing])
        self.assertEqual(result.added, 0)
        self.assertEqual(result.ignored, 1)
        self.assertEqual(result.empty_directories, 1)
        self.assertEqual(result.other_errors, 1)
        self.assertEqual(imp.format_import_outcome(result)[0],
                         "导入完成 · 新增 0 个视频 · 忽略 1 个 · 1 个路径不可用")
        # Pure empty/unsupported without errors has the exact no-valid message.
        pure = imp.scan_import([empty, note])
        self.assertEqual(imp.format_import_outcome(pure), ("未发现支持的视频文件，已保留当前列表", "info", "info"))
        # Missing alone is an anomaly with a warning rather than being called empty.
        failed = imp.scan_import([missing])
        self.assertEqual(failed.added, 0)
        self.assertEqual(failed.other_errors, 1)
        self.assertEqual(imp.format_import_outcome(failed)[1], "warning")

    def test_append_keeps_existing_item_objects_and_reports_only_new_work(self):
        old_path = self.video("OLD-001.mp4")
        old = app.Item(old_path, "OLD-001", status="找到 1 个候选",
                       candidates=[Candidate("OLD-001 中文", "https://example.invalid/i", "https://example.invalid/s")],
                       query_mode="新增番号")
        old.can_rename = True
        new = self.video("NEW-002.mp4")
        result = imp.scan_import([old_path, new], append=True, existing_items=[old])
        self.assertEqual(self.names(result), ["NEW-002.mp4"])
        self.assertEqual((result.added, result.duplicates), (1, 1))
        self.assertEqual(result.mode, imp.MODE_APPEND)
        self.assertEqual(result.new_items[0].status, "待搜索")
        self.assertIsNot(old, result.new_items[0])
        self.assertEqual(old.video, old_path)
        self.assertEqual(old.status, "找到 1 个候选")
        self.assertEqual(old.query_mode, "新增番号")
        self.assertEqual(len(old.candidates), 1)
        self.assertTrue(old.can_rename)

        all_dup = imp.scan_import([old_path], append=True, existing_items=[old])
        self.assertEqual((all_dup.added, all_dup.duplicates), (0, 1))
        self.assertEqual(imp.format_import_outcome(all_dup), ("所选视频均已在当前列表中", "info", "info"))

    def test_cancel_before_and_during_scan_leaves_no_partial_result(self):
        folder = self.root / "cancel"
        self.video("ONE-001.mp4", folder)
        self.video("TWO-002.mp4", folder)
        before = threading.Event(); before.set()
        with self.assertRaises(imp.ImportCancelled):
            imp.scan_import([folder], recursive=True, stop_event=before)
        mid = threading.Event()
        original = os.scandir

        def first_pass(path):
            mid.set()
            return original(path)

        with patch.object(imp.os, "scandir", side_effect=first_pass):
            with self.assertRaises(imp.ImportCancelled):
                imp.scan_import([folder], recursive=True, stop_event=mid)
        # Cancellation after collection but before item creation is also safe.
        stop = threading.Event()
        original_refresh = app._refresh_normalization

        def stop_before_normalize(items):
            stop.set()
            return original_refresh(items)

        # A fresh unset event gets set only after the scanner already found files;
        # the final commit loop checks it again and cancels.
        with patch.object(app, "_refresh_normalization", side_effect=stop_before_normalize):
            with self.assertRaises(imp.ImportCancelled):
                imp.scan_import([folder], recursive=True, stop_event=stop)

    def test_append_does_not_modify_existing_candidates_on_normalization(self):
        old_path = self.video("ABC-123-1080p.mp4")
        old = app.Item(old_path, "ABC-123", status="待搜索", normalize_status="待检查", can_rename=True)
        new = self.video("ABC-123-720p.mp4")
        # The authoritative combined preview is rebuilt by the GUI after append;
        # the pure append scan itself must not mutate the old object.
        result = imp.scan_import([new], append=True, existing_items=[old])
        self.assertEqual(result.added, 1)
        self.assertEqual(old.normalize_status, "待检查")
        planned = imp.plan_append_normalization([old], result.new_items)
        # Worker-side planning cannot mutate existing objects on cancellation.
        self.assertEqual(old.normalize_status, "待检查")
        self.assertEqual(old.can_rename, True)
        self.assertEqual(len(planned), 1)
        old.normalized, old.normalize_status, old.can_rename = planned[0]
        self.assertEqual(old.can_rename, False)
        self.assertEqual(result.new_items[0].can_rename, False)
        self.assertIn("冲突：规范名称重复", old.normalize_status)

    def test_multiple_folders_keep_same_filename_and_apply_local_skip_states(self):
        one = self.root / "one"; two = self.root / "two"
        p1 = self.video("SAME-001.mp4", one)
        self.video("SAME-001.srt", one, data=b"existing subtitle")
        marked_c = self.video("CHIC-002-C.mp4", one)
        marked_uc = self.video("CHIU-003-UC.mp4", one)
        p2 = self.video("SAME-001.mp4", two)
        result = imp.scan_import([one, two], recursive=False)
        self.assertEqual(result.added, 4)
        self.assertEqual(result.duplicates, 0)
        by_path = {item.video: item for item in result.new_items}
        self.assertEqual(set(by_path), {p1, p2, marked_c, marked_uc})
        self.assertEqual(by_path[p1].status, "已跳过：同名字幕已存在")
        self.assertEqual(by_path[marked_c].status, "已跳过：视频标记含中文字幕")
        self.assertEqual(by_path[marked_uc].status, "已跳过：视频标记含中文字幕")
        self.assertEqual(by_path[p2].status, "待搜索")
        self.assertEqual(by_path[p2].code, "SAME-001")
        self.assertNotEqual(by_path[p1], by_path[p2])

    def test_single_mp4_import_does_not_expand_to_its_folder(self):
        picked = self.video("PICK-001.mp4")
        self.video("SIBLING-002.mp4")
        child = self.root / "child"; self.video("NESTED-003.mp4", child)
        result = imp.scan_import([picked], recursive=True)
        self.assertEqual(self.names(result), ["PICK-001.mp4"])
        self.assertEqual(result.added, 1)
        self.assertEqual(result.ignored, 0)
        self.assertEqual(result.duplicates, 0)
        self.assertEqual(len(result.sources), 1)
        self.assertEqual(result.sources[0].source_type, imp.SOURCE_FILE)

    def test_source_display_and_tooltip_cover_all_top_level_combinations(self):
        v1 = self.video("AAA-001.mp4")
        v2 = self.video("BBB-002.mp4")
        v3 = self.video("CCC-003.mp4", self.root / "other")
        d1 = imp.ImportSource(self.root, imp.SOURCE_DIRECTORY, True)
        d2 = imp.ImportSource(self.root / "other", imp.SOURCE_DIRECTORY, False)
        f1 = imp.ImportSource(v1, imp.SOURCE_FILE)
        f2 = imp.ImportSource(v2, imp.SOURCE_FILE)
        f3 = imp.ImportSource(v3, imp.SOURCE_FILE)

        single_dir = imp.describe_import_sources([d1])
        self.assertEqual(single_dir.text, os.fspath(self.root))
        self.assertTrue(single_dir.editable)
        self.assertEqual(single_dir.caption, "当前目录")
        self.assertIn("包含子文件夹", single_dir.tooltip)
        self.assertIn(os.fspath(self.root), single_dir.tooltip)

        single_file = imp.describe_import_sources([f1])
        self.assertIn("视频文件", single_file.text)
        self.assertIn(v1.name, single_file.text)
        self.assertFalse(single_file.editable)
        self.assertIn(os.fspath(v1), single_file.tooltip)

        same_parent = imp.describe_import_sources([f1, f2])
        self.assertEqual(same_parent.text, f"{os.fspath(self.data)} · 已选 2 个视频")
        self.assertIn(os.fspath(v2), same_parent.tooltip)
        cross = imp.describe_import_sources([f1, f2, f3])
        self.assertEqual(cross.text, "已导入 3 个视频（来自 2 个目录）")
        self.assertIn(os.fspath(v3), cross.tooltip)
        self.assertEqual(imp.describe_import_sources([d1, d2]).text, "已导入 2 个文件夹")
        self.assertEqual(imp.describe_import_sources([d1, d2, f1, f2]).text, "混合来源 · 2 个文件夹、2 个视频")
        self.assertIn("仅当前文件夹", imp.describe_import_sources([d2]).tooltip)
        self.assertEqual(imp.describe_import_sources([]).text, "")

    def test_merge_update_recursion_and_remap_after_rename(self):
        old_path = self.video("abc-123.mp4")
        new_path = old_path.with_name("ABC-123.mp4")
        d = imp.ImportSource(self.root, imp.SOURCE_DIRECTORY, False)
        f = imp.ImportSource(old_path, imp.SOURCE_FILE)
        merged = imp.merge_import_sources([d, f], [imp.ImportSource(self.root, imp.SOURCE_DIRECTORY, True),
                                                   imp.ImportSource(old_path, imp.SOURCE_FILE)])
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0].recursive, True)
        self.assertEqual(merged[1].path, old_path)
        updated = imp.update_import_recursive(merged, False)
        self.assertTrue(all(not s.recursive for s in updated))
        os.rename(old_path, new_path)
        remapped = imp.remap_file_sources(updated, {old_path: new_path})
        self.assertEqual(remapped[0].path, self.root)  # directory is untouched
        self.assertEqual(remapped[1].path, new_path)

    def test_import_and_scan_outcome_messages_exact(self):
        ok = imp.ImportResult(added=18, duplicates=3, ignored=2)
        self.assertEqual(imp.format_import_outcome(ok),
                         ("导入完成 · 新增 18 个视频 · 重复 3 个 · 忽略 2 个", "success", "checkCircle"))
        warn = imp.ImportResult(added=18, errors=[imp.ImportIssue(self.root / "x", "denied", "directory")] * 2)
        self.assertEqual(imp.format_import_outcome(warn)[0], "导入完成 · 新增 18 个视频 · 2 个目录无法访问")
        self.assertEqual(imp.format_import_outcome(warn)[1:], ("warning", "alertTriangle"))
        dup = imp.ImportResult(duplicates=3)
        self.assertEqual(imp.format_import_outcome(dup), ("所选视频均已在当前列表中", "info", "info"))
        none = imp.ImportResult(ignored=2, empty_directories=1)
        self.assertEqual(imp.format_import_outcome(none), ("未发现支持的视频文件，已保留当前列表", "info", "info"))
        with_empty_note = imp.ImportResult(added=2, empty_directories=1)
        self.assertEqual(imp.format_import_outcome(with_empty_note)[0], "导入完成 · 新增 2 个视频 · 1 个文件夹无视频")
        no_add_errors = imp.ImportResult(errors=[imp.ImportIssue(self.root / "missing", "missing", "directory")])
        self.assertEqual(imp.format_import_outcome(no_add_errors)[0], "导入完成 · 新增 0 个视频 · 1 个目录无法访问")
        self.assertEqual(imp.format_import_outcome(no_add_errors)[1], "warning")


if __name__ == "__main__":
    unittest.main()
