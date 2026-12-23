"""Independent adversarial tests for the editable rename plan / executor.

Only temporary directories and placeholder bytes are used; no network, no UI,
no real collection folders.  Run from the project root:

    .venv\\Scripts\\python.exe -X utf8 -m unittest tests.test_rename_editor_core -v

The tests deliberately exercise requirement-level behaviour from
DeepSeek-SubtitleFinder-Rename.md rather than only mirroring the current code:
version edits, segment protection, note preservation, exact same-name SRT
linkage, the conflict matrix, frozen targets, confirmation-time races, failure
rollback, directory pausing and group-boundary cancellation.
"""

from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import rename_plan as rp
import subtitle_finder as core


def _video_bytes(tag: str) -> bytes:
    """Distinct placeholder video bytes (NUL + non-UTF-8 included)."""

    return b"\x00VIDEO\xff\xfe:" + tag.encode("utf-8") + b"\x00END"


def _srt_bytes(tag: str) -> bytes:
    """Distinct placeholder SRT bytes; content must never be rewritten."""

    return (
        b"1\r\n00:00:01,000 --> 00:00:02,000\r\n"
        + tag.encode("utf-8")
        + b"\r\n\xd6\xd0\xce\xc4 sub\xff\r\n"
    )


def _key(directory: Path, name: str) -> str:
    return rp.path_key(directory / name)


class _SwitchProbe(rp.DirectoryProbe):
    """DirectoryProbe whose chosen directories fail while ``should_fail`` is true."""

    def __init__(self, failing_dirs, should_fail):
        super().__init__()
        self._failing_dirs = {rp.path_key(p) for p in failing_dirs}
        self._should_fail = should_fail

    def listing(self, directory):
        if self._should_fail() and rp.path_key(directory) in self._failing_dirs:
            return rp.DirListing(False, "模拟目录不可访问")
        return super().listing(directory)


class _AugmentedProbe(rp.DirectoryProbe):
    """Adds synthetic directory entries, to model case-sensitive variants that
    Windows cannot materialise as two real files with one case-folded name."""

    def __init__(self, extras):
        super().__init__()
        self._extras = {
            rp.path_key(directory): tuple(entries)
            for directory, entries in extras.items()
        }

    def listing(self, directory):
        base = super().listing(directory)
        extras = self._extras.get(rp.path_key(directory))
        if not extras or not base.ok:
            return base
        entries = list(base.entries)
        entries.extend(rp.FsEntry(name, is_file, is_dir) for name, is_file, is_dir in extras)
        entries.sort(key=lambda item: (item.name.casefold(), item.name))
        return rp.DirListing(True, "", tuple(entries))


class _EngineCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="sf-rename-core-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    # -- filesystem helpers -------------------------------------------------
    def makedir(self, *parts) -> Path:
        directory = self.root.joinpath(*parts)
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def write(self, directory, name: str, data: bytes) -> Path:
        path = Path(directory) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def video(self, directory, name: str, tag: str | None = None) -> Path:
        return self.write(directory, name, _video_bytes(name if tag is None else tag))

    def subtitle(self, directory, name: str, tag: str | None = None) -> Path:
        return self.write(directory, name, _srt_bytes(name if tag is None else tag))

    def add_pair(self, directory, video_name: str, tag: str = "pair"):
        video = self.video(directory, video_name, tag)
        srt_name = Path(video_name).with_suffix(".srt").name
        srt = self.subtitle(directory, srt_name, tag + "-srt")
        return video, srt

    # -- plan helpers -------------------------------------------------------
    def plan_for(
        self,
        directory,
        names,
        *,
        versions=None,
        checked=None,
        excluded=None,
        sync_subtitles=True,
        extra_source_keys=(),
        probe=None,
    ):
        directory = Path(directory)
        names = list(names)
        keymap = {name: _key(directory, name) for name in names}

        def keyed(mapping):
            return {keymap[name]: value for name, value in (mapping or {}).items()}

        items = tuple(rp.PlanItem(keymap[name], directory / name) for name in names)
        request = rp.PlanRequest(
            items=items,
            versions=keyed(versions),
            checked=keyed(checked),
            excluded=keyed(excluded),
            all_source_keys=frozenset(rp.path_key(path) for path in extra_source_keys),
            sync_subtitles=sync_subtitles,
        )
        return rp.build_rename_plan(request, probe=probe)

    def row_by_name(self, plan, name: str):
        for row in plan.rows:
            if row.original_name == name:
                return row
        self.fail(f"row not found: {name!r}")

    # -- assertion helpers --------------------------------------------------
    def snapshot(self, directory) -> dict:
        directory = Path(directory)
        return {
            path.relative_to(directory).as_posix(): path.read_bytes()
            for path in sorted(directory.rglob("*"))
            if path.is_file()
        }

    def assert_names(self, directory, expected):
        actual = sorted(path.name for path in Path(directory).iterdir() if path.is_file())
        self.assertEqual(actual, sorted(expected))

    def assert_bytes(self, path, expected: bytes):
        path = Path(path)
        self.assertTrue(path.is_file(), f"expected file to exist: {path}")
        self.assertEqual(path.read_bytes(), expected, f"content changed: {path}")

    def assert_exact_path(self, actual, expected):
        self.assertEqual(
            os.path.normpath(os.fspath(actual)),
            os.path.normpath(os.fspath(expected)),
        )

    def assert_same_snapshot(self, expected, actual):
        self.assertEqual(expected, actual)

    def row_text(self, row) -> str:
        return " | ".join((*row.blocked_messages, *row.conflict_messages, *row.warnings))

    def frozen_pair(self, directory, video_name="ABC-123-LTX.mp4", tag="pair", **plan_kwargs):
        video, srt = self.add_pair(directory, video_name, tag)
        plan = self.plan_for(directory, [video_name], **plan_kwargs)
        frozen = plan.freeze()
        return video, srt, plan, frozen


# ---------------------------------------------------------------------------
# Parsing, manual versions, segments, notes and Chinese markers
# ---------------------------------------------------------------------------


class ParsingAndVersionTests(_EngineCase):
    def test_auto_normalization_examples(self):
        cases = {
            "4k688.com@JUR-928-LTX.mp4": "JUR-928-U-LTX.mp4",
            "WWW.98T.LA@MEYD-911_restored.mp4": "MEYD-911-U.mp4",
            "489155.com@SNOS-419-UC.mp4": "SNOS-419-UC.mp4",
            "NDR-010_iris2〔LTX〕.mp4": "NDR-010-U-LTX.mp4",
            "www.98T.la@PPPD-819_restored.mp4": "PPPD-819-U.mp4",
            "MEYD-911_restored.mp4": "MEYD-911-U.mp4",
            "JUR-928_restored_LTX.mp4": "JUR-928-U-LTX.mp4",
            "JUR-928_restored_wm.mp4": "JUR-928-U-LTX.mp4",
            "JUR-928_restored_wm（说明）.mp4": "JUR-928-U-LTX（说明）.mp4",
            "JUR-928-restored_wm_C.mp4": "JUR-928-U-LTX-C.mp4",
            "JUR-928_LTX_UC.mp4": "JUR-928-UC-LTX.mp4",
            "JUR-928-U-LTX-UC.mp4": "JUR-928-UC-LTX.mp4",
            "JUR-928-UC-LTX.mp4": "JUR-928-UC-LTX.mp4",
            "JUR-928-U-LTX.mp4": "JUR-928-U-LTX.mp4",
            "JUR-928.mp4": "JUR-928.mp4",
            "JUR-819-UC（强逼儿媳）.mp4": "JUR-819-UC（强逼儿媳）.mp4",
            "MEYD-911_restored.MOV": "MEYD-911-U.MOV",
            "JUR-040-UCODE.mp4": "JUR-040.mp4",
            "JUR-040-CH.mp4": "JUR-040.mp4",
        }
        for original, expected in cases.items():
            with self.subTest(original=original):
                parsed = rp.parse_original(original)
                self.assertTrue(parsed.editable, parsed.problem)
                self.assertIsNotNone(parsed.auto_target)
                self.assertEqual(parsed.auto_target.name, expected)
                manual = rp.build_target_for_version(original, None)
                self.assertIsNotNone(manual)
                self.assertEqual(manual.name, expected)

    def test_all_supported_video_extensions_keep_their_spelling(self):
        for extension in sorted(core.VIDEO_EXTS):
            with self.subTest(extension=extension):
                original = f"4k688.com@JUR-928-LTX{extension}"
                self.assertEqual(
                    rp.parse_original(original).auto_target.name,
                    f"JUR-928-U-LTX{extension}",
                )
                self.assertEqual(
                    rp.build_target_for_version(original, "U-LTX").name,
                    f"JUR-928-U-LTX{extension}",
                )
        self.assertEqual(
            rp.parse_original("JUR-928.MKV").auto_target.name, "JUR-928.MKV"
        )

    def test_manual_version_choices_keep_note_and_extension_case(self):
        original = "ABC-123-U（收藏版）.MP4"
        expected = {
            None: "ABC-123-U（收藏版）.MP4",
            "": "ABC-123（收藏版）.MP4",
            "U": "ABC-123-U（收藏版）.MP4",
            "U-LTX": "ABC-123-U-LTX（收藏版）.MP4",
            "C": "ABC-123-C（收藏版）.MP4",
            "UC": "ABC-123-UC（收藏版）.MP4",
            "UC-LTX": "ABC-123-UC-LTX（收藏版）.MP4",
        }
        self.assertEqual(set(expected), {value for value, _ in rp.VERSION_CHOICES})
        parsed = rp.parse_original(original)
        self.assertEqual(parsed.code, "ABC-123")
        self.assertEqual(parsed.note, "（收藏版）")
        self.assertEqual(parsed.ext, ".MP4")
        self.assertEqual(parsed.auto_version, "U")
        for version, _label in rp.VERSION_CHOICES:
            with self.subTest(version=version):
                target = rp.build_target_for_version(original, version)
                self.assertIsNotNone(target)
                self.assertEqual(target.name, expected[version])
                self.assertEqual(target.suffix, ".MP4")
                self.assertTrue(target.name.endswith("（收藏版）.MP4"))

    def test_manual_version_choices_preserve_segment_leading_zero_and_note_order(self):
        original = "dv-939-01（收藏版）.mp4"
        expected = {
            None: "DV-939-01（收藏版）.mp4",
            "": "DV-939-01（收藏版）.mp4",
            "U": "DV-939-U-01（收藏版）.mp4",
            "U-LTX": "DV-939-U-LTX-01（收藏版）.mp4",
            "C": "DV-939-C-01（收藏版）.mp4",
            "UC": "DV-939-UC-01（收藏版）.mp4",
            "UC-LTX": "DV-939-UC-LTX-01（收藏版）.mp4",
        }
        parsed = rp.parse_original(original)
        self.assertEqual(parsed.code, "DV-939")
        self.assertEqual(parsed.segment, "01")
        self.assertEqual(parsed.note, "（收藏版）")
        for version, _label in rp.VERSION_CHOICES:
            with self.subTest(version=version):
                target = rp.build_target_for_version(original, version)
                self.assertIsNotNone(target)
                self.assertEqual(target.name, expected[version])
                # 番号 + 版本 + 分段 + 备注 + 原扩展名, never duplicated.
                self.assertEqual(target.name.count("-01"), 1)
                self.assertTrue(target.name.endswith("-01（收藏版）.mp4"))

    def test_explicit_segment_examples_keep_segment_for_every_version(self):
        cases = [
            ("DV-939-1.mp4", "DV-939", "1"),
            ("DV-939-2.mp4", "DV-939", "2"),
            ("DV-939-3.mp4", "DV-939", "3"),
            ("DV-939-4.mp4", "DV-939", "4"),
            ("DVAJ-058-1.mp4", "DVAJ-058", "1"),
            ("DVAJ-058-2.mp4", "DVAJ-058", "2"),
            ("DVAJ-058-3.mp4", "DVAJ-058", "3"),
            ("DV-939-01.mp4", "DV-939", "01"),
        ]
        for name, code, segment in cases:
            parsed = rp.parse_original(name)
            self.assertTrue(parsed.editable, parsed.problem)
            self.assertEqual(parsed.code, code)
            self.assertEqual(parsed.segment, segment)
            for version, label in rp.VERSION_CHOICES:
                with self.subTest(name=name, version=version):
                    target = rp.build_target_for_version(name, version)
                    self.assertIsNotNone(target)
                    expected = (
                        f"{code}-{segment}.mp4" if not version
                        else f"{code}-{version}-{segment}.mp4"
                    )
                    self.assertEqual(target.name, expected)
                    self.assertNotIn("-U-U", target.name)
                    self.assertNotIn("-UC-U", target.name)

    def test_tags_years_and_code_numbers_are_not_segments(self):
        cases = {
            "ABC-123-4K.mp4": ("", "ABC-123-U-LTX.mp4"),
            "ABC-123-1080P.mp4": ("", "ABC-123-U-LTX.mp4"),
            "ABC-123-2024.mp4": ("", "ABC-123-U-LTX.mp4"),
            "ABC-123-4K-01.mp4": ("01", "ABC-123-U-LTX-01.mp4"),
            "ABC-123-1080P-01.mp4": ("01", "ABC-123-U-LTX-01.mp4"),
            "ABC-123-2024-01.mp4": ("01", "ABC-123-U-LTX-01.mp4"),
            "ABC-2024.mp4": ("", "ABC-2024-U-LTX.mp4"),
            "ABC-123.mp4": ("", "ABC-123-U-LTX.mp4"),
        }
        for name, (segment, manual_target) in cases.items():
            with self.subTest(name=name):
                parsed = rp.parse_original(name)
                self.assertTrue(parsed.editable, parsed.problem)
                self.assertEqual(parsed.segment, segment)
                self.assertNotIn("-4K-4K", parsed.auto_target.name if parsed.auto_target else "")
                target = rp.build_target_for_version(name, "U-LTX")
                self.assertIsNotNone(target)
                self.assertEqual(target.name, manual_target)
                if segment:
                    self.assertEqual(target.name.count(f"-{segment}"), 1)

    def test_ambiguous_segments_keep_original_name_for_manual_review(self):
        ambiguous = ["DV-939-01-02.mp4", "DV-939-1-2.mp4", "ABC-123-01-draft.mp4"]
        work = self.makedir("ambiguous")
        for name in ambiguous:
            self.video(work, name, name)
            parsed = rp.parse_original(name)
            with self.subTest(name=name):
                self.assertFalse(parsed.editable)
                self.assertTrue(parsed.ambiguous)
                self.assertIsNone(parsed.auto_target)
                self.assertTrue(parsed.problem)
                self.assertIsNone(rp.build_target_for_version(name, None))
                self.assertIsNone(rp.build_target_for_version(name, "U-LTX"))
        before = self.snapshot(work)
        plan = self.plan_for(work, ambiguous)
        for row in plan.rows:
            with self.subTest(row=row.original_name):
                self.assertEqual(row.status_key, rp.STATUS_BLOCKED)
                self.assertIsNone(row.target_video)
                self.assertFalse(row.would_execute)
                self.assertFalse(row.checked)
                self.assertTrue(row.blocked_messages)
                self.assertIn("保留原名", self.row_text(row))
        self.assertEqual(plan.will_rename, 0)
        self.assertEqual(len(plan.freeze().tasks), 0)
        self.assert_same_snapshot(before, self.snapshot(work))

    def test_note_preservation_spacing_and_marker_text_inside_note(self):
        cases = {
            "ABC-123-U（收藏版）.MP4": (
                "（收藏版）", "ABC-123-U-LTX（收藏版）.MP4",
            ),
            "ABC-123-U (收藏版).MP4": (
                " (收藏版)", "ABC-123-U-LTX (收藏版).MP4",
            ),
            "ABC-123-U（收藏版） .MP4": (
                "（收藏版） ", "ABC-123-U-LTX（收藏版） .MP4",
            ),
            "ABC-123-U（收藏版） (无码).mp4": (
                "（收藏版） (无码)", "ABC-123-U-LTX（收藏版） (无码).mp4",
            ),
            "JUR-928（restored_LTX-UC）.mp4": (
                "（restored_LTX-UC）", "JUR-928-U-LTX（restored_LTX-UC）.mp4",
            ),
            "JUR-819-UC（说明）.mp4": (
                "（说明）", "JUR-819-U-LTX（说明）.mp4",
            ),
        }
        for name, (note, manual) in cases.items():
            with self.subTest(name=name):
                parsed = rp.parse_original(name)
                self.assertEqual(parsed.note, note)
                self.assertTrue(parsed.editable, parsed.problem)
                self.assertEqual(rp.build_target_for_version(name, None).name, name)
                self.assertEqual(rp.build_target_for_version(name, "U-LTX").name, manual)
        # Marker-looking text that only exists inside a trailing note is not a marker.
        noted = rp.parse_original("JUR-928（restored_LTX-UC）.mp4")
        self.assertEqual(noted.auto_version, "")
        self.assertFalse(noted.has_chinese_marker)
        # A code that exists only inside a trailing note is not a code.
        self.assertFalse(rp.parse_original("未知说明（ABC-123）.mp4").editable)

    def test_chinese_markers_and_auto_versions(self):
        cases = {
            "ABC-123-UC-LTX.mp4": ("UC-LTX", True),
            "ABC-123-UC.mp4": ("UC", True),
            "ABC-123-C.mp4": ("C", True),
            "ABC-123-U-LTX-C.mp4": ("U-LTX-C", True),
            "ABC-123-U-C.mp4": ("U-C", True),
            "JUR-819-UC（说明）.mp4": ("UC", True),
            "ABC-123-C（备注）.mp4": ("C", True),
            # Note before a segment is outside the documented trailing-note
            # scope, but C/UC detection must still not be lost.
            "ABC-123-UC（备注）-01.mp4": ("UC", True),
            "ABC-123-C（备注）-01.mp4": ("C", True),
            "ABC-123-LTX.mp4": ("U-LTX", False),
            "ABC-123-U-LTX.mp4": ("U-LTX", False),
            "ABC-123-UCODE.mp4": ("", False),
            "ABC-123（备注-UC）.mp4": ("", False),
        }
        for name, (version, has_chinese) in cases.items():
            with self.subTest(name=name):
                parsed = rp.parse_original(name)
                self.assertEqual(parsed.auto_version, version)
                self.assertEqual(parsed.has_chinese_marker, has_chinese)
        self.assertTrue(rp.has_chinese_version("C"))
        self.assertTrue(rp.has_chinese_version("UC"))
        self.assertTrue(rp.has_chinese_version("UC-LTX"))
        self.assertTrue(rp.has_chinese_version("U-LTX-C"))
        self.assertFalse(rp.has_chinese_version("U"))
        self.assertFalse(rp.has_chinese_version("U-LTX"))
        self.assertFalse(rp.has_chinese_version(""))

    def test_switching_versions_repeatedly_never_stacks_old_markers(self):
        sequences = {
            "www.98T.la@PPPD-819_restored.mp4": [
                (None, "PPPD-819-U.mp4"),
                ("U-LTX", "PPPD-819-U-LTX.mp4"),
                ("U", "PPPD-819-U.mp4"),
                ("UC-LTX", "PPPD-819-UC-LTX.mp4"),
                ("", "PPPD-819.mp4"),
                ("C", "PPPD-819-C.mp4"),
                (None, "PPPD-819-U.mp4"),
            ],
            "JUR-928_restored_UC_LTX.mp4": [
                (None, "JUR-928-UC-LTX.mp4"),
                ("U-LTX", "JUR-928-U-LTX.mp4"),
                ("UC-LTX", "JUR-928-UC-LTX.mp4"),
                ("C", "JUR-928-C.mp4"),
                ("U", "JUR-928-U.mp4"),
                ("", "JUR-928.mp4"),
                (None, "JUR-928-UC-LTX.mp4"),
            ],
            "dv-939-01.mp4": [
                (None, "DV-939-01.mp4"),
                ("U-LTX", "DV-939-U-LTX-01.mp4"),
                ("U", "DV-939-U-01.mp4"),
                ("UC-LTX", "DV-939-UC-LTX-01.mp4"),
                ("C", "DV-939-C-01.mp4"),
                ("", "DV-939-01.mp4"),
                (None, "DV-939-01.mp4"),
            ],
        }
        bad_fragments = ("-U-U", "-UC-U", "-U-UC", "-LTX-LTX", "-UC-UC", "-C-C")
        for source, sequence in sequences.items():
            for version, expected in sequence:
                with self.subTest(source=source, version=version):
                    target = rp.build_target_for_version(source, version)
                    self.assertIsNotNone(target)
                    self.assertEqual(target.name, expected)
                    for fragment in bad_fragments:
                        self.assertNotIn(fragment, target.name)
                    if "939" in source:
                        self.assertEqual(target.name.count("-01"), 1)

    def test_unrecognized_unsupported_or_bad_manual_version(self):
        for name in (
            "未知文件名.mp4", "123456.mp4", "2024-12-20.mp4", "IMG_123456.mp4",
            "VIDEO_2024.mp4", "ABC-123.srt", "ABC-123",
        ):
            with self.subTest(name=name):
                parsed = rp.parse_original(name)
                self.assertFalse(parsed.editable)
                self.assertIsNone(parsed.auto_target)
                self.assertTrue(parsed.problem)
                self.assertIsNone(rp.build_target_for_version(name, "U"))
        with self.assertRaises(ValueError):
            rp.build_target_for_version("ABC-123.mp4", "LTX")
        with self.assertRaises(ValueError):
            rp.build_target_for_version("ABC-123.mp4", "U-LTX-C")


# ---------------------------------------------------------------------------
# Plan preview: fields, manual edit selection, manual-only rows, notes/segments
# ---------------------------------------------------------------------------


class PlanPreviewTests(_EngineCase):
    def test_default_plan_fields_for_a_normal_linked_rename(self):
        work = self.makedir("default")
        video, srt = self.add_pair(work, "ABC-123-LTX.mp4", "default")
        plan = self.plan_for(work, ["ABC-123-LTX.mp4"])
        self.assertEqual(len(plan.rows), 1)
        row = plan.rows[0]
        self.assertEqual(row.key, rp.path_key(video))
        self.assert_exact_path(row.source_video, video)
        self.assertEqual(row.original_name, "ABC-123-LTX.mp4")
        self.assertEqual(row.code, "ABC-123")
        self.assertEqual(row.auto_version, "U-LTX")
        self.assertEqual(row.segment, "")
        self.assertEqual(row.note, "")
        self.assertTrue(row.editable)
        self.assertFalse(row.original_has_chinese)
        self.assertFalse(row.removes_chinese)
        self.assertIsNone(row.manual_version)
        self.assert_exact_path(row.auto_target, work / "ABC-123-U-LTX.mp4")
        self.assert_exact_path(row.target_video, work / "ABC-123-U-LTX.mp4")
        self.assert_exact_path(row.source_subtitle, srt)
        self.assert_exact_path(row.target_subtitle, work / "ABC-123-U-LTX.srt")
        self.assertEqual(row.subtitle_state, "found")
        self.assertEqual(row.subtitle_action, rp.SUBTITLE_SYNC)
        self.assertTrue(row.checked)
        self.assertTrue(row.would_execute)
        self.assertTrue(row.syncs_subtitle)
        self.assertEqual(row.status_key, rp.STATUS_AUTO)
        self.assertEqual(row.conflict_messages, ())
        self.assertEqual(row.blocked_messages, ())
        self.assertEqual(row.warnings, ())
        self.assertIsNotNone(row.facts)
        self.assertTrue(row.facts.source_video.exists)
        self.assertTrue(row.facts.source_subtitle.exists)
        self.assertFalse(row.facts.target_video_alias)
        self.assertFalse(row.facts.target_subtitle_alias)
        self.assertEqual(plan.will_rename, 1)
        self.assertEqual(plan.sync_subtitles, 1)
        self.assertEqual(plan.manual_count, 0)
        self.assertEqual(plan.conflict_count, 0)
        self.assertEqual(plan.excluded_count, 0)
        self.assertEqual(plan.blocked_count, 0)
        self.assertEqual(plan.unchanged_count, 0)
        self.assertEqual(plan.unsynced_affected, 0)

        frozen = plan.freeze()
        self.assertEqual(len(frozen.tasks), 1)
        task = frozen.tasks[0]
        self.assertEqual(task.key, row.key)
        self.assert_exact_path(task.source_video, video)
        self.assert_exact_path(task.target_video, work / "ABC-123-U-LTX.mp4")
        self.assert_exact_path(task.source_subtitle, srt)
        self.assert_exact_path(task.target_subtitle, work / "ABC-123-U-LTX.srt")
        self.assertTrue(task.sync_subtitles)
        self.assertFalse(task.removes_chinese)
        self.assertTrue(task.expected_source_video.exists)
        self.assertTrue(task.expected_source_subtitle.exists)
        self.assertEqual(task.expected_target_video_variants, ())
        self.assertEqual(task.expected_target_subtitle_variants, ())
        self.assertFalse(task.expected_target_video_alias)
        self.assertFalse(task.expected_target_subtitle_alias)
        self.assertEqual(frozen.total_in_scope, 1)
        self.assertEqual(frozen.will_rename, 1)
        self.assertEqual(frozen.sync_subtitles, 1)
        self.assertEqual(frozen.conflict_skipped, 0)
        self.assertEqual(frozen.blocked_skipped, 0)
        self.assertEqual(frozen.excluded_skipped, 0)
        self.assertEqual(frozen.source_keys, frozenset({row.key}))

    def test_manual_version_is_unchecked_by_default_and_keeps_preview(self):
        work = self.makedir("manual-default")
        video = self.video(work, "ABC-123-LTX.mp4", "manual")
        before = self.snapshot(work)
        plan = self.plan_for(
            work, ["ABC-123-LTX.mp4"], versions={"ABC-123-LTX.mp4": "U-LTX"},
        )
        row = plan.rows[0]
        self.assertEqual(row.manual_version, "U-LTX")
        self.assert_exact_path(row.target_video, work / "ABC-123-U-LTX.mp4")
        self.assertFalse(row.checked)
        self.assertFalse(row.would_execute)
        self.assertEqual(row.status_key, rp.STATUS_EXCLUDED)
        self.assertEqual(plan.will_rename, 0)
        self.assertEqual(plan.manual_count, 1)
        self.assertEqual(plan.excluded_count, 1)
        self.assertEqual(len(plan.freeze().tasks), 0)
        self.assert_same_snapshot(before, self.snapshot(work))

        checked_plan = self.plan_for(
            work, ["ABC-123-LTX.mp4"],
            versions={"ABC-123-LTX.mp4": "U-LTX"},
            checked={"ABC-123-LTX.mp4": True},
        )
        checked_row = checked_plan.rows[0]
        self.assertTrue(checked_row.checked)
        self.assertTrue(checked_row.would_execute)
        self.assertEqual(checked_row.status_key, rp.STATUS_MANUAL)
        self.assertEqual(checked_plan.will_rename, 1)
        self.assert_exact_path(checked_row.target_video, work / "ABC-123-U-LTX.mp4")
        self.assertTrue(video.is_file())

    def test_explicit_exclusion_always_wins_over_default_or_checked(self):
        work = self.makedir("excluded")
        self.video(work, "ABC-123-LTX.mp4", "excluded")
        before = self.snapshot(work)
        scenarios = [
            ("excluded_only", {"ABC-123-LTX.mp4": True}, None),
            ("excluded_beats_checked", {"ABC-123-LTX.mp4": True}, {"ABC-123-LTX.mp4": True}),
        ]
        for label, excluded, checked in scenarios:
            with self.subTest(label=label):
                plan = self.plan_for(
                    work, ["ABC-123-LTX.mp4"], excluded=excluded, checked=checked,
                )
                row = plan.rows[0]
                self.assertTrue(row.excluded_by_user)
                self.assertFalse(row.checked)
                self.assertFalse(row.would_execute)
                self.assertEqual(row.status_key, rp.STATUS_EXCLUDED)
                self.assertEqual(plan.will_rename, 0)
                self.assertEqual(plan.excluded_count, 1)
                self.assertEqual(len(plan.freeze().tasks), 0)
                self.assert_same_snapshot(before, self.snapshot(work))

    def test_restore_auto_and_manual_override_affects_only_its_row(self):
        work = self.makedir("one-row")
        names = [
            "ABC-123-LTX.mp4", "DEF-456-LTX.mp4", "GHI-789-LTX.mp4",
        ]
        for name in names:
            self.video(work, name, name)
        before = self.snapshot(work)

        plan = self.plan_for(
            work, names,
            versions={"DEF-456-LTX.mp4": "U"},
            checked={"DEF-456-LTX.mp4": True},
        )
        rows = {row.original_name: row for row in plan.rows}
        self.assertEqual(rows["ABC-123-LTX.mp4"].manual_version, None)
        self.assertEqual(rows["ABC-123-LTX.mp4"].target_video.name, "ABC-123-U-LTX.mp4")
        self.assertEqual(rows["ABC-123-LTX.mp4"].status_key, rp.STATUS_AUTO)
        self.assertEqual(rows["DEF-456-LTX.mp4"].manual_version, "U")
        self.assertEqual(rows["DEF-456-LTX.mp4"].target_video.name, "DEF-456-U.mp4")
        self.assertEqual(rows["DEF-456-LTX.mp4"].status_key, rp.STATUS_MANUAL)
        self.assertEqual(rows["GHI-789-LTX.mp4"].manual_version, None)
        self.assertEqual(rows["GHI-789-LTX.mp4"].target_video.name, "GHI-789-U-LTX.mp4")
        self.assertEqual(plan.manual_count, 1)
        self.assertEqual(plan.will_rename, 3)
        self.assertEqual(plan.sync_subtitles, 0)

        restored = self.plan_for(
            work, names,
            versions={"DEF-456-LTX.mp4": None},
            checked={"DEF-456-LTX.mp4": True},
        )
        restored_rows = {row.original_name: row for row in restored.rows}
        self.assertIsNone(restored_rows["DEF-456-LTX.mp4"].manual_version)
        self.assertEqual(
            restored_rows["DEF-456-LTX.mp4"].target_video.name, "DEF-456-U-LTX.mp4"
        )
        self.assertEqual(restored_rows["DEF-456-LTX.mp4"].status_key, rp.STATUS_AUTO)
        self.assertEqual(restored.manual_count, 0)
        self.assertEqual(restored.will_rename, 3)
        self.assert_same_snapshot(before, self.snapshot(work))

    def test_unchanged_unrecognized_and_ambiguous_rows_do_not_execute(self):
        work = self.makedir("mixed-blocked")
        self.video(work, "ABC-123-U.mp4", "same")
        self.video(work, "未知文件名.mp4", "unknown")
        self.video(work, "DV-939-01-02.mp4", "ambiguous")
        names = ["ABC-123-U.mp4", "未知文件名.mp4", "DV-939-01-02.mp4"]
        before = self.snapshot(work)
        plan = self.plan_for(work, names)
        rows = {row.original_name: row for row in plan.rows}
        self.assertEqual(rows["ABC-123-U.mp4"].status_key, rp.STATUS_UNCHANGED)
        self.assertFalse(rows["ABC-123-U.mp4"].would_execute)
        self.assertEqual(rows["未知文件名.mp4"].status_key, rp.STATUS_BLOCKED)
        self.assertTrue(rows["未知文件名.mp4"].blocked_messages)
        self.assertEqual(rows["DV-939-01-02.mp4"].status_key, rp.STATUS_BLOCKED)
        self.assertIn("人工核对", self.row_text(rows["DV-939-01-02.mp4"]))
        self.assertEqual(plan.will_rename, 0)
        self.assertEqual(plan.sync_subtitles, 0)
        self.assertEqual(plan.unchanged_count, 1)
        self.assertEqual(plan.blocked_count, 2)
        self.assertEqual(len(plan.freeze().tasks), 0)
        report = rp.execute_frozen_plan(plan.freeze())
        self.assertEqual(report.outcomes, [])
        self.assertEqual(report.error, "")
        self.assert_same_snapshot(before, self.snapshot(work))

    def test_manual_chinese_removal_warns_and_still_syncs_the_srt(self):
        work = self.makedir("remove-chinese")
        video, srt = self.add_pair(work, "ABC-123-UC-LTX.mp4", "remove-cn")
        plan = self.plan_for(
            work, ["ABC-123-UC-LTX.mp4"],
            versions={"ABC-123-UC-LTX.mp4": "U-LTX"},
            checked={"ABC-123-UC-LTX.mp4": True},
        )
        row = plan.rows[0]
        self.assertTrue(row.original_has_chinese)
        self.assertTrue(row.removes_chinese)
        self.assertEqual(row.manual_version, "U-LTX")
        self.assertEqual(row.target_video.name, "ABC-123-U-LTX.mp4")
        self.assertEqual(row.target_subtitle.name, "ABC-123-U-LTX.srt")
        self.assertEqual(row.status_key, rp.STATUS_MANUAL)
        self.assertEqual(row.status_tone, "warning")
        self.assertIn("已移除中文标记", row.status_text)
        self.assertTrue(row.warnings)
        self.assertIn("中文标记", self.row_text(row))
        self.assertEqual(row.subtitle_action, rp.SUBTITLE_SYNC)
        self.assertTrue(row.syncs_subtitle)
        self.assertEqual(plan.manual_count, 1)
        self.assertEqual(plan.sync_subtitles, 1)

        report = rp.execute_frozen_plan(plan.freeze())
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 1)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.outcome, rp.OUTCOME_SUCCESS)
        self.assertTrue(outcome.subtitle_moved)
        self.assert_names(work, ["ABC-123-U-LTX.mp4", "ABC-123-U-LTX.srt"])
        self.assertFalse((work / "ABC-123-U-LTX-C.mp4").exists())
        self.assertFalse((work / "ABC-123-UC-LTX.mp4").exists())
        self.assertFalse((work / "ABC-123-UC-LTX.srt").exists())
        self.assertEqual((work / "ABC-123-U-LTX.mp4").read_bytes(), _video_bytes("remove-cn"))
        self.assertEqual((work / "ABC-123-U-LTX.srt").read_bytes(), _srt_bytes("remove-cn-srt"))

    def test_uc_ltx_order_is_repaired_and_manual_selection_keeps_the_marker(self):
        work = self.makedir("uc-ltx-flow")
        self.video(work, "ABC-123-LTX-UC.mp4", "uc-ltx-v")
        self.subtitle(work, "ABC-123-LTX-UC.srt", "uc-ltx-s")
        plan = self.plan_for(
            work, ["ABC-123-LTX-UC.mp4"],
            versions={"ABC-123-LTX-UC.mp4": "UC-LTX"},
            checked={"ABC-123-LTX-UC.mp4": True},
        )
        row = plan.rows[0]
        self.assertEqual(row.auto_target.name, "ABC-123-UC-LTX.mp4")
        self.assertEqual(row.target_video.name, "ABC-123-UC-LTX.mp4")
        self.assertEqual(row.target_subtitle.name, "ABC-123-UC-LTX.srt")
        self.assertEqual(row.auto_version, "UC-LTX")
        self.assertTrue(row.original_has_chinese)
        self.assertFalse(row.removes_chinese)
        self.assertEqual(row.warnings, ())
        self.assertEqual(row.status_key, rp.STATUS_MANUAL)
        self.assertTrue(row.syncs_subtitle)
        report = rp.execute_frozen_plan(plan.freeze())
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 1)
        self.assert_names(work, ["ABC-123-UC-LTX.mp4", "ABC-123-UC-LTX.srt"])
        self.assert_bytes(work / "ABC-123-UC-LTX.mp4", _video_bytes("uc-ltx-v"))
        self.assert_bytes(work / "ABC-123-UC-LTX.srt", _srt_bytes("uc-ltx-s"))
        self.assertFalse((work / "ABC-123-U-LTX-UC.mp4").exists())
        self.assertFalse((work / "ABC-123-UC-U-LTX.mp4").exists())

    def test_chinese_removal_flag_matrix(self):
        cases = [
            ("ABC-123-UC-LTX.mp4", "U-LTX", "ABC-123-U-LTX.mp4", True, True),
            ("ABC-123-UC-LTX.mp4", "", "ABC-123.mp4", True, True),
            ("ABC-123-UC.mp4", "U", "ABC-123-U.mp4", True, True),
            ("ABC-123-UC.mp4", "C", "ABC-123-C.mp4", True, False),
            ("ABC-123-UC.mp4", "UC-LTX", "ABC-123-UC-LTX.mp4", True, False),
            ("ABC-123-LTX.mp4", "UC-LTX", "ABC-123-UC-LTX.mp4", False, False),
            ("ABC-123-C.mp4", "UC", "ABC-123-UC.mp4", True, False),
        ]
        for index, (source, version, expected, has_chinese, removes) in enumerate(cases):
            with self.subTest(source=source, version=version):
                work = self.makedir(f"cn-flag-{index}")
                self.video(work, source, f"cn-{index}")
                plan = self.plan_for(
                    work, [source], versions={source: version}, checked={source: True},
                )
                row = plan.rows[0]
                self.assertEqual(row.target_video.name, expected)
                self.assertEqual(row.original_has_chinese, has_chinese)
                self.assertEqual(row.removes_chinese, removes)
                self.assertEqual(bool(row.warnings), removes)
                self.assertEqual(row.status_key, rp.STATUS_MANUAL)
                if removes:
                    self.assertIn("已移除中文标记", row.status_text)

    def test_main_flow_restored_preview_u_then_manual_u_ltx(self):
        work = self.makedir("main-restored")
        video_name = "www.98T.la@PPPD-819_restored.mp4"
        srt_name = "www.98T.la@PPPD-819_restored.srt"
        video, srt = self.add_pair(work, video_name, "pppd")
        before = self.snapshot(work)

        auto_plan = self.plan_for(work, [video_name])
        auto_row = auto_plan.rows[0]
        self.assertEqual(auto_row.auto_target.name, "PPPD-819-U.mp4")
        self.assertEqual(auto_row.target_subtitle.name, "PPPD-819-U.srt")
        self.assertEqual(auto_row.auto_version, "U")
        self.assertEqual(auto_plan.will_rename, 1)
        self.assertEqual(auto_plan.sync_subtitles, 1)

        plan = self.plan_for(
            work, [video_name],
            versions={video_name: "U-LTX"},
            checked={video_name: True},
        )
        row = plan.rows[0]
        self.assertEqual(row.manual_version, "U-LTX")
        self.assertEqual(row.target_video.name, "PPPD-819-U-LTX.mp4")
        self.assertEqual(row.target_subtitle.name, "PPPD-819-U-LTX.srt")
        self.assertEqual(row.status_key, rp.STATUS_MANUAL)
        self.assertTrue(row.would_execute)
        self.assertTrue(row.syncs_subtitle)
        self.assertFalse(row.removes_chinese)
        self.assertEqual(plan.manual_count, 1)
        self.assertEqual(plan.will_rename, 1)
        self.assertEqual(plan.sync_subtitles, 1)
        # Preview must not touch the disk.
        self.assert_same_snapshot(before, self.snapshot(work))
        self.assertFalse((work / "PPPD-819-U-LTX.mp4").exists())
        self.assertFalse((work / "PPPD-819-U-LTX.srt").exists())

        report = rp.execute_frozen_plan(plan.freeze())
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 1)
        self.assert_names(work, ["PPPD-819-U-LTX.mp4", "PPPD-819-U-LTX.srt"])
        self.assert_bytes(work / "PPPD-819-U-LTX.mp4", _video_bytes("pppd"))
        self.assert_bytes(work / "PPPD-819-U-LTX.srt", _srt_bytes("pppd-srt"))
        self.assertFalse((work / "PPPD-819-U.mp4").exists())
        text = rp.format_execution_report(report)
        self.assertIn("PPPD-819-U-LTX.mp4", text)
        self.assertIn("PPPD-819-U-LTX.srt", text)
        self.assertIn("成功视频 1 个", text)

    def test_main_flow_canonical_u_to_u_ltx_and_reverse(self):
        work = self.makedir("main-canonical")
        self.video(work, "ABC-123-U.mp4", "canon")
        self.subtitle(work, "ABC-123-U.srt", "canon-srt")
        before = self.snapshot(work)

        auto_plan = self.plan_for(work, ["ABC-123-U.mp4"])
        auto_row = auto_plan.rows[0]
        self.assertEqual(auto_row.status_key, rp.STATUS_UNCHANGED)
        self.assertFalse(auto_row.would_execute)
        self.assertEqual(auto_plan.will_rename, 0)
        self.assertEqual(len(auto_plan.freeze().tasks), 0)
        self.assert_same_snapshot(before, self.snapshot(work))

        plan = self.plan_for(
            work, ["ABC-123-U.mp4"],
            versions={"ABC-123-U.mp4": "U-LTX"},
            checked={"ABC-123-U.mp4": True},
        )
        row = plan.rows[0]
        self.assertEqual(row.target_video.name, "ABC-123-U-LTX.mp4")
        self.assertEqual(row.target_subtitle.name, "ABC-123-U-LTX.srt")
        self.assertTrue(row.would_execute)
        self.assertTrue(row.syncs_subtitle)
        report = rp.execute_frozen_plan(plan.freeze())
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 1)
        self.assert_names(work, ["ABC-123-U-LTX.mp4", "ABC-123-U-LTX.srt"])
        self.assertEqual((work / "ABC-123-U-LTX.mp4").read_bytes(), _video_bytes("canon"))
        self.assertEqual((work / "ABC-123-U-LTX.srt").read_bytes(), _srt_bytes("canon-srt"))
        self.assertFalse((work / "ABC-123-U.mp4").exists())
        self.assertFalse((work / "ABC-123-U.srt").exists())

        # Reverse switch: U-LTX back to U; both video and linked SRT move back.
        reverse = self.plan_for(
            work, ["ABC-123-U-LTX.mp4"],
            versions={"ABC-123-U-LTX.mp4": "U"},
            checked={"ABC-123-U-LTX.mp4": True},
        )
        reverse_row = reverse.rows[0]
        self.assertEqual(reverse_row.target_video.name, "ABC-123-U.mp4")
        self.assertEqual(reverse_row.target_subtitle.name, "ABC-123-U.srt")
        self.assertEqual(reverse.manual_count, 1)
        reverse_report = rp.execute_frozen_plan(reverse.freeze())
        self.assertEqual(reverse_report.error, "")
        self.assertEqual(reverse_report.succeeded_videos, 1)
        self.assertEqual(reverse_report.succeeded_subtitles, 1)
        self.assert_names(work, ["ABC-123-U.mp4", "ABC-123-U.srt"])
        self.assertEqual((work / "ABC-123-U.mp4").read_bytes(), _video_bytes("canon"))
        self.assertEqual((work / "ABC-123-U.srt").read_bytes(), _srt_bytes("canon-srt"))
        self.assertFalse((work / "ABC-123-U-LTX.mp4").exists())
        self.assertFalse((work / "ABC-123-U-LTX.srt").exists())

    def test_note_spacing_extension_case_and_segment_examples_end_to_end(self):
        # Spaced note + uppercase extension stays intact through a manual change.
        with self.subTest("spaced-note-and-MP4"):
            work = self.makedir("note-case")
            source = "ABC-123-U (收藏版).MP4"
            srt_source = "ABC-123-U (收藏版).srt"
            self.video(work, source, "note-v")
            self.subtitle(work, srt_source, "note-s")
            plan = self.plan_for(
                work, [source], versions={source: "U-LTX"}, checked={source: True},
            )
            row = plan.rows[0]
            self.assertEqual(row.note, " (收藏版)")
            self.assertEqual(row.target_video.name, "ABC-123-U-LTX (收藏版).MP4")
            self.assertEqual(row.target_subtitle.name, "ABC-123-U-LTX (收藏版).srt")
            report = rp.execute_frozen_plan(plan.freeze())
            self.assertEqual(report.error, "")
            self.assertEqual(report.succeeded_subtitles, 1)
            self.assert_names(
                work, ["ABC-123-U-LTX (收藏版).MP4", "ABC-123-U-LTX (收藏版).srt"]
            )
            self.assert_bytes(work / "ABC-123-U-LTX (收藏版).MP4", _video_bytes("note-v"))
            self.assert_bytes(work / "ABC-123-U-LTX (收藏版).srt", _srt_bytes("note-s"))

        # Documented segment example: dv-939-01.mp4 -> DV-939-U-LTX-01.mp4.
        with self.subTest("dv-939-01"):
            work = self.makedir("segment-flow")
            self.video(work, "dv-939-01.mp4", "seg-v")
            self.subtitle(work, "dv-939-01.srt", "seg-s")
            plan = self.plan_for(
                work, ["dv-939-01.mp4"],
                versions={"dv-939-01.mp4": "U-LTX"},
                checked={"dv-939-01.mp4": True},
            )
            row = plan.rows[0]
            self.assertEqual(row.auto_target.name, "DV-939-01.mp4")
            self.assertEqual(row.segment, "01")
            self.assertEqual(row.target_video.name, "DV-939-U-LTX-01.mp4")
            self.assertEqual(row.target_subtitle.name, "DV-939-U-LTX-01.srt")
            report = rp.execute_frozen_plan(plan.freeze())
            self.assertEqual(report.error, "")
            self.assertEqual(report.succeeded_subtitles, 1)
            self.assert_names(
                work, ["DV-939-U-LTX-01.mp4", "DV-939-U-LTX-01.srt"]
            )
            self.assert_bytes(work / "DV-939-U-LTX-01.mp4", _video_bytes("seg-v"))
            self.assert_bytes(work / "DV-939-U-LTX-01.srt", _srt_bytes("seg-s"))
            self.assertFalse((work / "DV-939-01.mp4").exists())

    def test_target_subtitle_always_matches_the_final_video_name(self):
        work = self.makedir("subtitle-target-consistency")
        source = "ABC-123-LTX-01（收藏版）.mp4"
        self.video(work, source, "consistency")
        expected = {
            None: "ABC-123-U-LTX-01（收藏版）.mp4",
            "": "ABC-123-01（收藏版）.mp4",
            "U": "ABC-123-U-01（收藏版）.mp4",
            "U-LTX": "ABC-123-U-LTX-01（收藏版）.mp4",
            "C": "ABC-123-C-01（收藏版）.mp4",
            "UC": "ABC-123-UC-01（收藏版）.mp4",
            "UC-LTX": "ABC-123-UC-LTX-01（收藏版）.mp4",
        }
        for version, _label in rp.VERSION_CHOICES:
            with self.subTest(version=version):
                plan = self.plan_for(
                    work, [source], versions={source: version}, checked={source: True},
                )
                row = plan.rows[0]
                target = row.target_video
                self.assertEqual(target.name, expected[version])
                self.assertEqual(row.target_subtitle.name, target.with_suffix(".srt").name)
                self.assertEqual(row.target_subtitle.parent, target.parent)
                self.assertEqual(row.target_subtitle.stem, target.stem)
                self.assertEqual(row.segment, "01")
                self.assertEqual(row.note, "（收藏版）")
                self.assertEqual(row.subtitle_state, "missing")
                self.assertFalse(row.syncs_subtitle)


# ---------------------------------------------------------------------------
# Conflict / association-protection matrix
# ---------------------------------------------------------------------------


class ConflictMatrixTests(_EngineCase):
    def test_target_video_occupied_blocks_group_without_overwrite(self):
        work = self.makedir("target-video")
        source = self.video(work, "ABC-123-LTX.mp4", "source-v")
        srt = self.subtitle(work, "ABC-123-LTX.srt", "source-s")
        foreign = self.video(work, "ABC-123-U-LTX.mp4", "foreign-target")
        before = self.snapshot(work)
        plan = self.plan_for(work, ["ABC-123-LTX.mp4"])
        row = plan.rows[0]
        self.assertEqual(row.status_key, rp.STATUS_CONFLICT)
        self.assertFalse(row.checked)
        self.assertFalse(row.would_execute)
        self.assertIn("目标视频已存在", self.row_text(row))
        self.assertEqual(plan.will_rename, 0)
        self.assertEqual(plan.conflict_count, 1)
        self.assertEqual(len(plan.freeze().tasks), 0)
        report = rp.execute_frozen_plan(plan.freeze())
        self.assertEqual(report.outcomes, [])
        self.assertEqual(report.error, "")
        self.assert_same_snapshot(before, self.snapshot(work))
        self.assert_bytes(foreign, _video_bytes("foreign-target"))
        self.assert_bytes(source, _video_bytes("source-v"))
        self.assert_bytes(srt, _srt_bytes("source-s"))

    def test_existing_target_srt_blocks_even_without_source_srt_or_linkage(self):
        scenarios = [
            ("no-source-srt-link-on", False, True),
            ("source-srt-link-off", True, False),
            ("no-source-srt-link-off", False, False),
        ]
        for label, with_source_srt, sync in scenarios:
            with self.subTest(label=label):
                work = self.makedir(f"target-srt-{label}")
                self.video(work, "ABC-123-LTX.mp4", label + "-v")
                if with_source_srt:
                    self.subtitle(work, "ABC-123-LTX.srt", label + "-s")
                foreign = self.subtitle(work, "ABC-123-U-LTX.srt", label + "-foreign")
                before = self.snapshot(work)
                plan = self.plan_for(
                    work, ["ABC-123-LTX.mp4"], sync_subtitles=sync,
                )
                row = plan.rows[0]
                self.assertEqual(row.status_key, rp.STATUS_CONFLICT)
                self.assertFalse(row.checked)
                self.assertFalse(row.would_execute)
                self.assertIn("目标字幕已存在", self.row_text(row))
                self.assertEqual(plan.will_rename, 0)
                self.assertEqual(len(plan.freeze().tasks), 0)
                report = rp.execute_frozen_plan(plan.freeze())
                self.assertEqual(report.error, "")
                self.assert_same_snapshot(before, self.snapshot(work))
                self.assert_bytes(foreign, _srt_bytes(label + "-foreign"))

    def test_target_occupancy_is_case_insensitive_but_distinguishes_different_files(self):
        # A foreign target video whose spelling differs only by case is a real
        # occupancy conflict, not the same-file case-only alias.
        with self.subTest("foreign-target-video-different-case"):
            work = self.makedir("case-target-video")
            self.video(work, "ABC-123-LTX.mp4", "source")
            foreign = self.video(work, "abc-123-u-ltx.mp4", "foreign-lower")
            before = self.snapshot(work)
            plan = self.plan_for(work, ["ABC-123-LTX.mp4"])
            row = plan.rows[0]
            self.assertEqual(row.status_key, rp.STATUS_CONFLICT)
            self.assertIn("目标视频已存在", self.row_text(row))
            self.assertFalse(row.would_execute)
            self.assertEqual(len(plan.freeze().tasks), 0)
            rp.execute_frozen_plan(plan.freeze())
            self.assert_same_snapshot(before, self.snapshot(work))
            self.assert_bytes(foreign, _video_bytes("foreign-lower"))

        # A target .SRT that only exists with another case is still an occupancy
        # conflict (Windows is case-insensitive for SRT linkage).
        with self.subTest("uppercase-target-SRT"):
            work = self.makedir("case-target-srt")
            self.video(work, "ABC-123-LTX.mp4", "source-v")
            self.subtitle(work, "ABC-123-LTX.srt", "source-s")
            foreign = self.subtitle(work, "ABC-123-U-LTX.SRT", "foreign-upper-srt")
            before = self.snapshot(work)
            plan = self.plan_for(work, ["ABC-123-LTX.mp4"])
            row = plan.rows[0]
            self.assertEqual(row.status_key, rp.STATUS_CONFLICT)
            self.assertIn("目标字幕已存在", self.row_text(row))
            self.assertFalse(row.would_execute)
            self.assertEqual(len(plan.freeze().tasks), 0)
            rp.execute_frozen_plan(plan.freeze())
            self.assert_same_snapshot(before, self.snapshot(work))
            self.assert_bytes(foreign, _srt_bytes("foreign-upper-srt"))

    def test_non_file_paths_are_blocked_and_never_treated_as_available(self):
        # A directory sitting at the target video path is an external occupant.
        with self.subTest("target-video-is-directory"):
            work = self.makedir("nonfile-target-video")
            source = self.video(work, "ABC-123-LTX.mp4", "nonfile-tv")
            blocker = self.makedir("nonfile-target-video", "ABC-123-U-LTX.mp4")
            plan = self.plan_for(work, ["ABC-123-LTX.mp4"])
            row = plan.rows[0]
            self.assertEqual(row.status_key, rp.STATUS_CONFLICT)
            self.assertIn("目标视频已存在", self.row_text(row))
            self.assertFalse(row.would_execute)
            self.assertEqual(len(plan.freeze().tasks), 0)
            rp.execute_frozen_plan(plan.freeze())
            self.assert_bytes(source, _video_bytes("nonfile-tv"))
            self.assertTrue(blocker.is_dir())
            self.assertFalse(blocker.is_file())

        # A directory at the target SRT path blocks linkage too.
        with self.subTest("target-srt-is-directory"):
            work = self.makedir("nonfile-target-srt")
            source = self.video(work, "ABC-123-LTX.mp4", "nonfile-ts")
            srt = self.subtitle(work, "ABC-123-LTX.srt", "nonfile-ts-srt")
            blocker = self.makedir("nonfile-target-srt", "ABC-123-U-LTX.srt")
            plan = self.plan_for(work, ["ABC-123-LTX.mp4"])
            row = plan.rows[0]
            self.assertEqual(row.status_key, rp.STATUS_CONFLICT)
            self.assertIn("目标字幕已存在", self.row_text(row))
            self.assertFalse(row.would_execute)
            self.assertEqual(len(plan.freeze().tasks), 0)
            rp.execute_frozen_plan(plan.freeze())
            self.assert_bytes(source, _video_bytes("nonfile-ts"))
            self.assert_bytes(srt, _srt_bytes("nonfile-ts-srt"))
            self.assertTrue(blocker.is_dir())

        # A directory at the source SRT path is invalid and blocks the group.
        with self.subTest("source-srt-is-directory"):
            work = self.makedir("nonfile-source-srt")
            source = self.video(work, "ABC-123-LTX.mp4", "nonfile-ss")
            blocker = self.makedir("nonfile-source-srt", "ABC-123-LTX.srt")
            plan = self.plan_for(work, ["ABC-123-LTX.mp4"])
            row = plan.rows[0]
            self.assertEqual(row.subtitle_state, "invalid")
            self.assertEqual(row.status_key, rp.STATUS_CONFLICT)
            self.assertIn("非文件占用", self.row_text(row))
            self.assertFalse(row.would_execute)
            self.assertEqual(len(plan.freeze().tasks), 0)
            rp.execute_frozen_plan(plan.freeze())
            self.assert_bytes(source, _video_bytes("nonfile-ss"))
            self.assertTrue(blocker.is_dir())

        # An item path that is itself a directory is blocked, not renamed.
        with self.subTest("source-video-is-directory"):
            work = self.makedir("nonfile-source-video")
            blocker = self.makedir("nonfile-source-video", "ABC-123-LTX.mp4")
            plan = self.plan_for(work, ["ABC-123-LTX.mp4"])
            row = plan.rows[0]
            self.assertEqual(row.status_key, rp.STATUS_BLOCKED)
            self.assertIn("源路径不是普通文件", self.row_text(row))
            self.assertFalse(row.would_execute)
            self.assertFalse(row.checked)
            self.assertEqual(len(plan.freeze().tasks), 0)
            rp.execute_frozen_plan(plan.freeze())
            self.assertTrue(blocker.is_dir())
            self.assertFalse((work / "ABC-123-U-LTX.mp4").exists())

    def test_only_exact_same_stem_srt_in_same_directory_is_linked(self):
        work = self.makedir("exact-only")
        self.video(work, "ABC-123-LTX.mp4", "exact-video")
        unrelated = {
            "ABC-123-LTX.zh-CN.srt": "zh",
            "ABC-123-LTX.chs.srt": "chs",
            "ABC-123-LTX.en.srt": "en",
            "ABC-123-LTX.ass": "ass",
            "ABC-123-LTX.vtt": "vtt",
            "ABC-123.srt": "by-code",
            "ABC-123-LTX（另一部）.srt": "other-note",
            "ABC-123-LTX.U.srt": "versionish-subtitle",
        }
        for name, tag in unrelated.items():
            self.subtitle(work, name, tag)
        other_dir = self.makedir("other-dir")
        other_srt = self.subtitle(other_dir, "ABC-123-LTX.srt", "other-dir-srt")
        before = self.snapshot(self.root)

        plan = self.plan_for(work, ["ABC-123-LTX.mp4"])
        row = plan.rows[0]
        self.assertEqual(row.subtitle_state, "missing")
        self.assertIsNone(row.source_subtitle)
        # The planned target subtitle path is still exposed even when no SRT
        # exists yet; no subtitle action may be planned for it.
        self.assertEqual(row.target_subtitle.name, "ABC-123-U-LTX.srt")
        self.assertEqual(row.subtitle_action, rp.SUBTITLE_NONE)
        self.assertFalse(row.syncs_subtitle)
        self.assertTrue(row.would_execute)
        self.assertEqual(row.conflict_messages, ())
        self.assertEqual(row.blocked_messages, ())
        report = rp.execute_frozen_plan(plan.freeze())
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 0)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.outcome, rp.OUTCOME_SUCCESS)
        self.assertFalse(outcome.subtitle_moved)
        self.assertEqual(outcome.subtitle_state, "none")

        self.assert_names(
            work,
            ["ABC-123-U-LTX.mp4", *[name for name in unrelated]],
        )
        self.assert_bytes(work / "ABC-123-U-LTX.mp4", _video_bytes("exact-video"))
        self.assertFalse((work / "ABC-123-U-LTX.srt").exists())
        for name, tag in unrelated.items():
            self.assert_bytes(work / name, _srt_bytes(tag))
        self.assert_bytes(other_srt, _srt_bytes("other-dir-srt"))
        self.assertTrue((other_dir / "ABC-123-LTX.srt").is_file())
        self.assertNotEqual(before, self.snapshot(self.root))

    def test_note_is_part_of_subtitle_identity(self):
        work = self.makedir("note-identity")
        source = "ABC-123-LTX（收藏版）.mp4"
        self.video(work, source, "note-source")
        other_note = self.subtitle(work, "ABC-123-LTX.srt", "other-note")
        exact = self.subtitle(work, "ABC-123-LTX（收藏版）.srt", "exact-note")
        plan = self.plan_for(work, [source])
        row = plan.rows[0]
        self.assertEqual(row.subtitle_state, "found")
        self.assertEqual(row.source_subtitle.name, "ABC-123-LTX（收藏版）.srt")
        self.assertEqual(row.target_video.name, "ABC-123-U-LTX（收藏版）.mp4")
        self.assertEqual(row.target_subtitle.name, "ABC-123-U-LTX（收藏版）.srt")
        report = rp.execute_frozen_plan(plan.freeze())
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_subtitles, 1)
        self.assert_names(
            work,
            ["ABC-123-U-LTX（收藏版）.mp4", "ABC-123-U-LTX（收藏版）.srt", "ABC-123-LTX.srt"],
        )
        self.assert_bytes(work / "ABC-123-U-LTX（收藏版）.mp4", _video_bytes("note-source"))
        self.assert_bytes(work / "ABC-123-U-LTX（收藏版）.srt", _srt_bytes("exact-note"))
        self.assert_bytes(other_note, _srt_bytes("other-note"))
        self.assertFalse((work / "ABC-123-LTX（收藏版）.srt").exists())

    def test_uppercase_source_srt_is_found_linked_and_moved(self):
        work = self.makedir("uppercase-srt")
        video = self.video(work, "ABC-123-LTX.mp4", "upper-v")
        srt = self.subtitle(work, "ABC-123-LTX.SRT", "upper-s")
        plan = self.plan_for(work, ["ABC-123-LTX.mp4"])
        row = plan.rows[0]
        self.assertEqual(row.subtitle_state, "found")
        self.assertEqual(row.source_subtitle.name, "ABC-123-LTX.SRT")
        self.assertEqual(row.target_subtitle.name, "ABC-123-U-LTX.srt")
        self.assertEqual(row.subtitle_action, rp.SUBTITLE_SYNC)
        self.assertTrue(row.syncs_subtitle)
        task = plan.freeze().tasks[0]
        self.assertEqual(task.source_subtitle.name, "ABC-123-LTX.SRT")
        report = rp.execute_frozen_plan(plan.freeze())
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 1)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.outcome, rp.OUTCOME_SUCCESS)
        self.assertTrue(outcome.subtitle_moved)
        self.assertEqual(outcome.subtitle_state, "target")
        self.assert_names(work, ["ABC-123-U-LTX.mp4", "ABC-123-U-LTX.srt"])
        self.assert_bytes(work / "ABC-123-U-LTX.mp4", _video_bytes("upper-v"))
        self.assert_bytes(work / "ABC-123-U-LTX.srt", _srt_bytes("upper-s"))
        self.assertFalse((work / "ABC-123-LTX.mp4").exists())
        self.assertFalse((work / "ABC-123-LTX.SRT").exists())

    def test_unimported_same_stem_source_sibling_blocks_linkage(self):
        work = self.makedir("shared-source")
        source = self.video(work, "ABC-123-LTX.mp4", "shared-source-v")
        srt = self.subtitle(work, "ABC-123-LTX.srt", "shared-source-s")
        sibling = self.video(work, "ABC-123-LTX.mkv", "shared-source-sibling")
        before = self.snapshot(work)
        # Only the .mp4 is imported; the .mkv sibling is discovered from disk.
        plan = self.plan_for(work, ["ABC-123-LTX.mp4"])
        row = plan.rows[0]
        self.assertEqual(row.subtitle_state, "found")
        self.assertEqual(row.status_key, rp.STATUS_CONFLICT)
        self.assertFalse(row.checked)
        self.assertFalse(row.would_execute)
        self.assertIn("同名视频", self.row_text(row))
        self.assertIn("源字幕", self.row_text(row))
        self.assertEqual(plan.will_rename, 0)
        self.assertEqual(plan.conflict_count, 1)
        self.assertEqual(len(plan.freeze().tasks), 0)
        report = rp.execute_frozen_plan(plan.freeze())
        self.assertEqual(report.error, "")
        self.assert_same_snapshot(before, self.snapshot(work))
        self.assert_bytes(source, _video_bytes("shared-source-v"))
        self.assert_bytes(srt, _srt_bytes("shared-source-s"))
        self.assert_bytes(sibling, _video_bytes("shared-source-sibling"))

    def test_link_off_with_shared_source_sibling_warns_and_renames_video_only(self):
        work = self.makedir("shared-source-off")
        source = self.video(work, "ABC-123-LTX.mp4", "shared-off-v")
        srt = self.subtitle(work, "ABC-123-LTX.srt", "shared-off-s")
        sibling = self.video(work, "ABC-123-LTX.mkv", "shared-off-sibling")
        plan = self.plan_for(work, ["ABC-123-LTX.mp4"], sync_subtitles=False)
        row = plan.rows[0]
        self.assertEqual(row.status_key, rp.STATUS_AUTO)
        self.assertTrue(row.checked)
        self.assertTrue(row.would_execute)
        self.assertFalse(row.syncs_subtitle)
        self.assertEqual(row.subtitle_action, rp.SUBTITLE_KEEP)
        self.assertEqual(row.conflict_messages, ())
        self.assertTrue(row.warnings)
        self.assertIn("同名视频", self.row_text(row))
        self.assertEqual(plan.will_rename, 1)
        self.assertEqual(plan.sync_subtitles, 0)
        self.assertEqual(plan.unsynced_affected, 1)

        report = rp.execute_frozen_plan(plan.freeze())
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 0)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.outcome, rp.OUTCOME_SUCCESS)
        self.assertFalse(outcome.subtitle_moved)
        self.assertEqual(outcome.subtitle_state, "source")
        self.assert_names(
            work, ["ABC-123-U-LTX.mp4", "ABC-123-LTX.srt", "ABC-123-LTX.mkv"]
        )
        self.assert_bytes(work / "ABC-123-U-LTX.mp4", _video_bytes("shared-off-v"))
        self.assert_bytes(srt, _srt_bytes("shared-off-s"))
        self.assert_bytes(sibling, _video_bytes("shared-off-sibling"))
        self.assertFalse((work / "ABC-123-U-LTX.srt").exists())

    def test_unimported_same_target_stem_sibling_blocks_linkage(self):
        work = self.makedir("target-sibling")
        self.video(work, "ABC-123-LTX.mp4", "target-sib-v")
        srt = self.subtitle(work, "ABC-123-LTX.srt", "target-sib-s")
        sibling = self.video(work, "ABC-123-U-LTX.mkv", "target-sib-foreign")
        before = self.snapshot(work)
        plan = self.plan_for(work, ["ABC-123-LTX.mp4"])
        row = plan.rows[0]
        self.assertEqual(row.status_key, rp.STATUS_CONFLICT)
        self.assertFalse(row.would_execute)
        self.assertIn("目标主文件名", self.row_text(row))
        self.assertEqual(plan.will_rename, 0)
        self.assertEqual(len(plan.freeze().tasks), 0)
        rp.execute_frozen_plan(plan.freeze())
        self.assert_same_snapshot(before, self.snapshot(work))
        self.assert_bytes(srt, _srt_bytes("target-sib-s"))
        self.assert_bytes(sibling, _video_bytes("target-sib-foreign"))

    def test_multiple_checked_rows_with_the_same_target_all_block(self):
        work = self.makedir("dup-target")
        first = self.video(work, "ABC-123-LTX.mp4", "dup-first")
        second = self.video(work, "ABC-123_restored_LTX.mp4", "dup-second")
        before = self.snapshot(work)
        plan = self.plan_for(
            work, ["ABC-123-LTX.mp4", "ABC-123_restored_LTX.mp4"],
        )
        self.assertEqual(len(plan.rows), 2)
        for row in plan.rows:
            with self.subTest(row=row.original_name):
                self.assertEqual(row.target_video.name, "ABC-123-U-LTX.mp4")
                self.assertEqual(row.status_key, rp.STATUS_CONFLICT)
                self.assertFalse(row.would_execute)
                self.assertIn("多个已勾选项目指向同一目标视频", self.row_text(row))
                self.assertEqual(row.fatal_conflict, False)
                self.assertTrue(row.plan_conflict)
        self.assertEqual(plan.will_rename, 0)
        self.assertEqual(plan.conflict_count, 2)
        self.assertEqual(len(plan.freeze().tasks), 0)
        report = rp.execute_frozen_plan(plan.freeze())
        self.assertEqual(report.outcomes, [])
        self.assert_same_snapshot(before, self.snapshot(work))
        self.assert_bytes(first, _video_bytes("dup-first"))
        self.assert_bytes(second, _video_bytes("dup-second"))
        self.assertFalse((work / "ABC-123-U-LTX-01.mp4").exists())

    def test_same_target_stem_with_different_extensions_blocks_both(self):
        work = self.makedir("same-stem-ext")
        self.video(work, "ABC-123-LTX.mp4", "stem-mp4")
        self.video(work, "ABC-123-LTX.mkv", "stem-mkv")
        before = self.snapshot(work)
        plan = self.plan_for(work, ["ABC-123-LTX.mp4", "ABC-123-LTX.mkv"])
        self.assertEqual(len(plan.rows), 2)
        for row in plan.rows:
            with self.subTest(row=row.original_name):
                self.assertEqual(row.status_key, rp.STATUS_CONFLICT)
                self.assertFalse(row.would_execute)
                text = self.row_text(row)
                self.assertIn("同一目标主文件名", text)
                self.assertIn("共用同一目标字幕", text)
        self.assertEqual(plan.will_rename, 0)
        self.assertEqual(len(plan.freeze().tasks), 0)
        rp.execute_frozen_plan(plan.freeze())
        self.assert_same_snapshot(before, self.snapshot(work))

    def test_unchecking_one_duplicate_row_releases_only_plan_conflict(self):
        work = self.makedir("dup-release")
        first = self.video(work, "ABC-123-LTX.mp4", "release-first")
        second = self.video(work, "ABC-123_restored_LTX.mp4", "release-second")

        both = self.plan_for(
            work, ["ABC-123-LTX.mp4", "ABC-123_restored_LTX.mp4"],
        )
        self.assertEqual(both.conflict_count, 2)
        self.assertEqual(both.will_rename, 0)

        plan = self.plan_for(
            work, ["ABC-123-LTX.mp4", "ABC-123_restored_LTX.mp4"],
            excluded={"ABC-123_restored_LTX.mp4": True},
            checked={"ABC-123_restored_LTX.mp4": False},
        )
        rows = {row.original_name: row for row in plan.rows}
        kept = rows["ABC-123-LTX.mp4"]
        dropped = rows["ABC-123_restored_LTX.mp4"]
        self.assertTrue(kept.checked)
        self.assertTrue(kept.would_execute)
        self.assertEqual(kept.status_key, rp.STATUS_AUTO)
        self.assertEqual(kept.conflict_messages, ())
        self.assertFalse(dropped.checked)
        self.assertFalse(dropped.would_execute)
        self.assertEqual(dropped.status_key, rp.STATUS_EXCLUDED)
        self.assertEqual(plan.will_rename, 1)
        self.assertEqual(plan.conflict_count, 0)
        self.assertEqual(plan.excluded_count, 1)
        frozen = plan.freeze()
        self.assertEqual([task.key for task in frozen.tasks], [kept.key])
        report = rp.execute_frozen_plan(frozen)
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.conflict_skipped, 0)
        self.assertEqual(report.excluded_skipped, 1)
        self.assert_names(work, ["ABC-123-U-LTX.mp4", "ABC-123_restored_LTX.mp4"])
        self.assert_bytes(work / "ABC-123-U-LTX.mp4", _video_bytes("release-first"))
        self.assert_bytes(second, _video_bytes("release-second"))
        self.assertFalse(first.exists())

    def test_real_disk_occupancy_cannot_be_released_by_unchecking(self):
        work = self.makedir("occupancy-stays")
        source = self.video(work, "ABC-123-LTX.mp4", "occupancy-source")
        occupier = self.video(work, "ABC-123-U-LTX.mp4", "occupancy-existing")
        before = self.snapshot(work)
        plan = self.plan_for(
            work, ["ABC-123-LTX.mp4", "ABC-123-U-LTX.mp4"],
            checked={"ABC-123-U-LTX.mp4": False},
            excluded={"ABC-123-U-LTX.mp4": True},
        )
        rows = {row.original_name: row for row in plan.rows}
        row = rows["ABC-123-LTX.mp4"]
        self.assertEqual(row.status_key, rp.STATUS_CONFLICT)
        self.assertFalse(row.would_execute)
        text = self.row_text(row)
        self.assertIn("目标视频已存在", text)
        self.assertIn("链式", text)
        self.assertFalse(rows["ABC-123-U-LTX.mp4"].would_execute)
        self.assertEqual(plan.will_rename, 0)
        self.assertEqual(len(plan.freeze().tasks), 0)
        rp.execute_frozen_plan(plan.freeze())
        self.assert_same_snapshot(before, self.snapshot(work))
        self.assert_bytes(source, _video_bytes("occupancy-source"))
        self.assert_bytes(occupier, _video_bytes("occupancy-existing"))

    def test_swap_a_to_b_and_b_to_a_is_blocked_without_any_move(self):
        work = self.makedir("swap")
        first = self.video(work, "ABC-123-U.mp4", "swap-a")
        second = self.video(work, "ABC-123-UC.mp4", "swap-b")
        before = self.snapshot(work)
        plan = self.plan_for(
            work, ["ABC-123-U.mp4", "ABC-123-UC.mp4"],
            versions={"ABC-123-U.mp4": "UC", "ABC-123-UC.mp4": "U"},
            checked={"ABC-123-U.mp4": True, "ABC-123-UC.mp4": True},
        )
        rows = {row.original_name: row for row in plan.rows}
        for name in rows:
            with self.subTest(name=name):
                row = rows[name]
                self.assertEqual(row.status_key, rp.STATUS_CONFLICT)
                self.assertFalse(row.would_execute)
                self.assertIn("链式", self.row_text(row))
                self.assertIn("目标视频已存在", self.row_text(row))
        self.assertEqual(plan.will_rename, 0)
        self.assertEqual(plan.conflict_count, 2)
        self.assertEqual(len(plan.freeze().tasks), 0)
        report = rp.execute_frozen_plan(plan.freeze())
        self.assertEqual(report.outcomes, [])
        self.assertEqual(report.error, "")
        self.assert_same_snapshot(before, self.snapshot(work))
        self.assert_bytes(first, _video_bytes("swap-a"))
        self.assert_bytes(second, _video_bytes("swap-b"))

    def test_chain_target_blocks_only_the_dependent_side(self):
        work = self.makedir("chain-fresh")
        a = self.video(work, "ABC-123-U.mp4", "chain-a")
        b = self.video(work, "ABC-123-UC.mp4", "chain-b")
        plan = self.plan_for(
            work, ["ABC-123-U.mp4", "ABC-123-UC.mp4"],
            versions={"ABC-123-U.mp4": "UC", "ABC-123-UC.mp4": "UC-LTX"},
            checked={"ABC-123-U.mp4": True, "ABC-123-UC.mp4": True},
        )
        rows = {row.original_name: row for row in plan.rows}
        self.assertEqual(rows["ABC-123-U.mp4"].status_key, rp.STATUS_CONFLICT)
        self.assertFalse(rows["ABC-123-U.mp4"].would_execute)
        self.assertIn("链式", self.row_text(rows["ABC-123-U.mp4"]))
        self.assertTrue(rows["ABC-123-UC.mp4"].would_execute)
        self.assertEqual(rows["ABC-123-UC.mp4"].target_video.name, "ABC-123-UC-LTX.mp4")
        self.assertEqual(plan.will_rename, 1)
        frozen = plan.freeze()
        self.assertEqual([task.key for task in frozen.tasks], [rows["ABC-123-UC.mp4"].key])
        report = rp.execute_frozen_plan(frozen)
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 1)
        self.assert_names(work, ["ABC-123-U.mp4", "ABC-123-UC-LTX.mp4"])
        self.assert_bytes(work / "ABC-123-U.mp4", _video_bytes("chain-a"))
        self.assert_bytes(work / "ABC-123-UC-LTX.mp4", _video_bytes("chain-b"))

    def test_different_versions_of_the_same_code_are_independent(self):
        work = self.makedir("different-versions")
        first = self.video(work, "ABC-123-LTX.mp4", "diff-v-ltx")
        second = self.video(work, "ABC-123_restored.mp4", "diff-v-restored")
        plan = self.plan_for(
            work, ["ABC-123-LTX.mp4", "ABC-123_restored.mp4"],
        )
        rows = {row.original_name: row for row in plan.rows}
        self.assertEqual(rows["ABC-123-LTX.mp4"].target_video.name, "ABC-123-U-LTX.mp4")
        self.assertEqual(rows["ABC-123_restored.mp4"].target_video.name, "ABC-123-U.mp4")
        for row in rows.values():
            with self.subTest(row=row.original_name):
                self.assertEqual(row.status_key, rp.STATUS_AUTO)
                self.assertTrue(row.would_execute)
                self.assertEqual(row.conflict_messages, ())
        self.assertEqual(plan.will_rename, 2)
        self.assertEqual(plan.conflict_count, 0)
        report = rp.execute_frozen_plan(plan.freeze())
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 2)
        self.assert_names(work, ["ABC-123-U-LTX.mp4", "ABC-123-U.mp4"])
        self.assert_bytes(work / "ABC-123-U-LTX.mp4", _video_bytes("diff-v-ltx"))
        self.assert_bytes(work / "ABC-123-U.mp4", _video_bytes("diff-v-restored"))
        self.assertFalse(first.exists())
        self.assertFalse(second.exists())

    def test_same_filename_in_two_directories_is_independent(self):
        d1 = self.makedir("dir-a")
        d2 = self.makedir("dir-b")
        self.add_pair(d1, "ABC-123-LTX.mp4", "dir-a-video")
        self.add_pair(d2, "ABC-123-LTX.mp4", "dir-b-video")
        names = ["dir-a/ABC-123-LTX.mp4", "dir-b/ABC-123-LTX.mp4"]
        plan = self.plan_for(self.root, names)
        self.assertEqual(len(plan.rows), 2)
        for row in plan.rows:
            with self.subTest(row=row.original_name):
                self.assertEqual(row.status_key, rp.STATUS_AUTO)
                self.assertTrue(row.would_execute)
                self.assertEqual(row.conflict_messages, ())
        self.assertEqual(plan.will_rename, 2)
        self.assertEqual(plan.sync_subtitles, 2)
        report = rp.execute_frozen_plan(plan.freeze())
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 2)
        self.assertEqual(report.succeeded_subtitles, 2)
        self.assert_names(d1, ["ABC-123-U-LTX.mp4", "ABC-123-U-LTX.srt"])
        self.assert_names(d2, ["ABC-123-U-LTX.mp4", "ABC-123-U-LTX.srt"])
        self.assert_bytes(d1 / "ABC-123-U-LTX.mp4", _video_bytes("dir-a-video"))
        self.assert_bytes(d1 / "ABC-123-U-LTX.srt", _srt_bytes("dir-a-video-srt"))
        self.assert_bytes(d2 / "ABC-123-U-LTX.mp4", _video_bytes("dir-b-video"))
        self.assert_bytes(d2 / "ABC-123-U-LTX.srt", _srt_bytes("dir-b-video-srt"))

    def test_plan_directory_inaccessible_blocks_not_treated_as_missing(self):
        d1 = self.makedir("inaccessible")
        d2 = self.makedir("readable")
        self.video(d1, "ABC-123-LTX.mp4", "inaccessible-video")
        self.video(d2, "GHI-789-LTX.mp4", "readable-video")
        names = ["inaccessible/ABC-123-LTX.mp4", "readable/GHI-789-LTX.mp4"]
        plan = self.plan_for(
            self.root, names, probe=_SwitchProbe([d1], lambda: True),
        )
        rows = {row.original_name: row for row in plan.rows}
        blocked = rows["ABC-123-LTX.mp4"]
        readable = rows["GHI-789-LTX.mp4"]
        self.assertEqual(blocked.status_key, rp.STATUS_BLOCKED)
        self.assertEqual(blocked.subtitle_state, "inaccessible")
        self.assertIn("无法访问视频所在目录", self.row_text(blocked))
        self.assertNotIn("源视频已不存在", self.row_text(blocked))
        self.assertFalse(blocked.would_execute)
        self.assertFalse(blocked.checked)
        self.assertEqual(readable.status_key, rp.STATUS_AUTO)
        self.assertTrue(readable.would_execute)
        self.assertEqual(plan.will_rename, 1)
        self.assertEqual(plan.blocked_count, 1)
        self.assertEqual(plan.conflict_count, 0)
        # The inaccessible row must not enter the frozen plan or be renamed.
        frozen = plan.freeze()
        self.assertEqual([task.key for task in frozen.tasks], [readable.key])
        report = rp.execute_frozen_plan(frozen)
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 1)
        self.assertTrue((d1 / "ABC-123-LTX.mp4").is_file())
        self.assertFalse((d1 / "ABC-123-U-LTX.mp4").exists())
        self.assert_bytes(d2 / "GHI-789-U-LTX.mp4", _video_bytes("readable-video"))


# ---------------------------------------------------------------------------
# Case-only canonicalisation and case-variant ambiguity
# ---------------------------------------------------------------------------


class CaseOnlyAndVariantTests(_EngineCase):
    def test_case_only_video_and_srt_are_renamed_without_false_conflict(self):
        cases = [
            ("abc-123.mp4", "abc-123.srt", "ABC-123.mp4", "ABC-123.srt"),
            ("ABC-123-uc.mp4", "ABC-123-uc.srt", "ABC-123-UC.mp4", "ABC-123-UC.srt"),
            ("ABC-123-u.MP4", "ABC-123-u.srt", "ABC-123-U.MP4", "ABC-123-U.srt"),
        ]
        for index, (video_name, srt_name, target_name, target_srt_name) in enumerate(cases):
            with self.subTest(video=video_name):
                work = self.makedir(f"case-only-{index}")
                self.video(work, video_name, f"case-v-{index}")
                self.subtitle(work, srt_name, f"case-s-{index}")
                before = self.snapshot(work)
                plan = self.plan_for(work, [video_name])
                row = plan.rows[0]
                self.assertEqual(row.code, "ABC-123")
                self.assertEqual(row.auto_target.name, target_name)
                self.assert_exact_path(row.target_video, work / target_name)
                self.assertEqual(row.target_subtitle.name, target_srt_name)
                self.assertEqual(row.subtitle_state, "found")
                self.assertEqual(row.subtitle_action, rp.SUBTITLE_SYNC)
                self.assertTrue(row.checked)
                self.assertTrue(row.would_execute)
                self.assertTrue(row.syncs_subtitle)
                self.assertEqual(row.conflict_messages, ())
                self.assertEqual(row.blocked_messages, ())
                self.assertEqual(row.status_key, rp.STATUS_AUTO)
                self.assertFalse(row.fatal_conflict)
                self.assertIsNotNone(row.facts)
                # The target is the same file under another spelling, not an
                # external occupant.
                self.assertTrue(row.facts.target_video_alias)
                self.assertTrue(row.facts.target_subtitle_alias)
                self.assertEqual(plan.will_rename, 1)
                self.assertEqual(plan.sync_subtitles, 1)
                self.assertEqual(plan.conflict_count, 0)

                frozen = plan.freeze()
                self.assertEqual(len(frozen.tasks), 1)
                task = frozen.tasks[0]
                self.assertTrue(task.expected_target_video_alias)
                self.assertTrue(task.expected_target_subtitle_alias)
                # Preview is read-only.
                self.assert_same_snapshot(before, self.snapshot(work))

                report = rp.execute_frozen_plan(frozen)
                self.assertEqual(report.error, "")
                self.assertEqual(report.succeeded_videos, 1)
                self.assertEqual(report.succeeded_subtitles, 1)
                outcome = report.outcomes[0]
                self.assertEqual(outcome.outcome, rp.OUTCOME_SUCCESS)
                self.assertTrue(outcome.subtitle_moved)
                self.assertEqual(outcome.video_state, "target")
                self.assertEqual(outcome.subtitle_state, "target")
                self.assert_names(work, [target_name, target_srt_name])
                self.assert_bytes(work / target_name, _video_bytes(f"case-v-{index}"))
                self.assert_bytes(work / target_srt_name, _srt_bytes(f"case-s-{index}"))

    def test_case_variant_ambiguity_blocks_source_and_target(self):
        # Source video has two case-folded variants in the directory listing.
        with self.subTest("source-video-variants"):
            work = self.makedir("variant-source-video")
            self.video(work, "ABC-123-LTX.mp4", "variant-src")
            probe = _AugmentedProbe({work: [("abc-123-ltx.mp4", True, False)]})
            plan = self.plan_for(work, ["ABC-123-LTX.mp4"], probe=probe)
            row = plan.rows[0]
            self.assertEqual(row.status_key, rp.STATUS_BLOCKED)
            self.assertIn("大小写变体", self.row_text(row))
            self.assertFalse(row.would_execute)
            self.assertFalse(row.checked)
            self.assertEqual(len(plan.freeze().tasks), 0)

        # Target video has two case-folded variants.
        with self.subTest("target-video-variants"):
            work = self.makedir("variant-target-video")
            self.video(work, "ABC-123-LTX.mp4", "variant-src")
            self.video(work, "ABC-123-U-LTX.mp4", "variant-foreign")
            probe = _AugmentedProbe({work: [("abc-123-u-ltx.mp4", True, False)]})
            plan = self.plan_for(work, ["ABC-123-LTX.mp4"], probe=probe)
            row = plan.rows[0]
            self.assertEqual(row.status_key, rp.STATUS_CONFLICT)
            self.assertIn("目标视频存在多个大小写变体", self.row_text(row))
            self.assertFalse(row.would_execute)
            self.assertEqual(len(plan.freeze().tasks), 0)

        # Source SRT has two case-folded variants.
        with self.subTest("source-srt-variants"):
            work = self.makedir("variant-source-srt")
            self.video(work, "ABC-123-LTX.mp4", "variant-src")
            self.subtitle(work, "ABC-123-LTX.srt", "variant-srt")
            probe = _AugmentedProbe({work: [("ABC-123-LTX.SRT", True, False)]})
            plan = self.plan_for(work, ["ABC-123-LTX.mp4"], probe=probe)
            row = plan.rows[0]
            self.assertEqual(row.status_key, rp.STATUS_CONFLICT)
            self.assertEqual(row.subtitle_state, "ambiguous")
            self.assertIn("大小写变体", self.row_text(row))
            self.assertFalse(row.would_execute)
            self.assertEqual(len(plan.freeze().tasks), 0)

        # Target SRT has two case-folded variants.
        with self.subTest("target-srt-variants"):
            work = self.makedir("variant-target-srt")
            self.video(work, "ABC-123-LTX.mp4", "variant-src")
            self.subtitle(work, "ABC-123-LTX.srt", "variant-srt")
            self.subtitle(work, "ABC-123-U-LTX.srt", "variant-foreign")
            probe = _AugmentedProbe({work: [("ABC-123-U-LTX.SRT", True, False)]})
            plan = self.plan_for(work, ["ABC-123-LTX.mp4"], probe=probe)
            row = plan.rows[0]
            self.assertEqual(row.status_key, rp.STATUS_CONFLICT)
            self.assertEqual(row.subtitle_state, "found")
            self.assertIn("目标字幕存在多个大小写变体", self.row_text(row))
            self.assertFalse(row.would_execute)
            self.assertEqual(len(plan.freeze().tasks), 0)

# ---------------------------------------------------------------------------
# Confirmation-time precheck: stale plan must stop instead of acting on it
# ---------------------------------------------------------------------------


class PrecheckAfterConfirmationTests(_EngineCase):
    def test_target_video_appearing_after_confirmation_is_not_overwritten(self):
        work = self.makedir("precheck-target-video")
        video, srt, plan, frozen = self.frozen_pair(work, tag="precheck-tv")
        target = work / "ABC-123-U-LTX.mp4"
        foreign = self.video(work, "ABC-123-U-LTX.mp4", "foreign-after-preview")
        report = rp.execute_frozen_plan(frozen)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.outcome, rp.OUTCOME_FAILED_UNCHANGED)
        self.assertEqual(outcome.video_state, "source")
        self.assertEqual(outcome.subtitle_state, "source")
        self.assertFalse(outcome.subtitle_moved)
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(report.failed, 1)
        self.assertEqual(report.restored, 0)
        self.assertEqual(report.manual_review, 0)
        self.assertTrue(report.has_problems)
        self.assertTrue(report.first_reason)
        self.assertIn("目标视频", report.first_reason)
        self.assert_bytes(foreign, _video_bytes("foreign-after-preview"))
        self.assert_bytes(video, _video_bytes("precheck-tv"))
        self.assert_bytes(srt, _srt_bytes("precheck-tv-srt"))
        self.assert_names(
            work, ["ABC-123-LTX.mp4", "ABC-123-LTX.srt", "ABC-123-U-LTX.mp4"]
        )
        self.assertFalse((work / "ABC-123-U-LTX.srt").exists())

    def test_target_srt_appearing_after_confirmation_is_not_overwritten(self):
        work = self.makedir("precheck-target-srt")
        video, srt, plan, frozen = self.frozen_pair(work, tag="precheck-ts")
        target = work / "ABC-123-U-LTX.mp4"
        foreign = self.subtitle(work, "ABC-123-U-LTX.srt", "foreign-srt-after-preview")
        report = rp.execute_frozen_plan(frozen)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.outcome, rp.OUTCOME_FAILED_UNCHANGED)
        self.assertEqual(outcome.video_state, "source")
        self.assertEqual(outcome.subtitle_state, "source")
        self.assertFalse(outcome.subtitle_moved)
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(report.failed, 1)
        self.assertEqual(report.restored, 0)
        self.assertEqual(report.manual_review, 0)
        self.assertTrue(report.has_problems)
        self.assertIn("目标字幕", report.first_reason)
        self.assert_bytes(foreign, _srt_bytes("foreign-srt-after-preview"))
        self.assert_bytes(video, _video_bytes("precheck-ts"))
        self.assert_bytes(srt, _srt_bytes("precheck-ts-srt"))
        self.assertFalse(target.exists())
        self.assert_names(
            work, ["ABC-123-LTX.mp4", "ABC-123-LTX.srt", "ABC-123-U-LTX.srt"]
        )

    def test_source_srt_added_after_confirmation_is_not_linked_on_the_fly(self):
        work = self.makedir("precheck-source-added")
        video = self.video(work, "ABC-123-LTX.mp4", "precheck-add-v")
        plan = self.plan_for(work, ["ABC-123-LTX.mp4"])
        self.assertEqual(plan.rows[0].subtitle_state, "missing")
        frozen = plan.freeze()
        self.assertFalse(frozen.tasks[0].sync_subtitles)
        late_srt = self.subtitle(work, "ABC-123-LTX.srt", "late-srt-after-confirm")
        report = rp.execute_frozen_plan(frozen)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.outcome, rp.OUTCOME_FAILED_UNCHANGED)
        self.assertEqual(outcome.video_state, "source")
        self.assertEqual(outcome.subtitle_state, "unknown")
        self.assertFalse(outcome.subtitle_moved)
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(report.failed, 1)
        self.assertEqual(report.manual_review, 0)
        self.assertTrue(report.has_problems)
        self.assertIn("同名字幕", report.first_reason)
        self.assert_bytes(video, _video_bytes("precheck-add-v"))
        self.assert_bytes(late_srt, _srt_bytes("late-srt-after-confirm"))
        self.assertFalse((work / "ABC-123-U-LTX.mp4").exists())
        self.assertFalse((work / "ABC-123-U-LTX.srt").exists())
        self.assert_names(work, ["ABC-123-LTX.mp4", "ABC-123-LTX.srt"])

    def test_source_srt_removed_after_confirmation_blocks_the_whole_group(self):
        work = self.makedir("precheck-source-removed")
        video, srt, plan, frozen = self.frozen_pair(work, tag="precheck-rm")
        srt.unlink()
        report = rp.execute_frozen_plan(frozen)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.outcome, rp.OUTCOME_FAILED_UNCHANGED)
        self.assertEqual(outcome.video_state, "source")
        self.assertEqual(outcome.subtitle_state, "unknown")
        self.assertFalse(outcome.subtitle_moved)
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(report.failed, 1)
        self.assertEqual(report.manual_review, 0)
        self.assertTrue(report.has_problems)
        self.assertIn("同名字幕", report.first_reason)
        self.assert_bytes(video, _video_bytes("precheck-rm"))
        self.assert_names(work, ["ABC-123-LTX.mp4"])
        self.assertFalse((work / "ABC-123-U-LTX.mp4").exists())
        self.assertFalse((work / "ABC-123-U-LTX.srt").exists())

    def test_source_srt_modified_after_confirmation_blocks_the_whole_group(self):
        work = self.makedir("precheck-source-modified")
        video, srt, plan, frozen = self.frozen_pair(work, tag="precheck-mod")
        changed = _srt_bytes("changed-after-confirm")
        srt.write_bytes(changed)
        report = rp.execute_frozen_plan(frozen)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.outcome, rp.OUTCOME_FAILED_UNCHANGED)
        self.assertEqual(outcome.video_state, "source")
        self.assertEqual(outcome.subtitle_state, "unknown")
        self.assertFalse(outcome.subtitle_moved)
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(report.failed, 1)
        self.assertEqual(report.restored, 0)
        self.assertEqual(report.manual_review, 0)
        self.assertTrue(report.has_problems)
        self.assertIn("同名字幕", report.first_reason)
        self.assert_bytes(video, _video_bytes("precheck-mod"))
        self.assert_bytes(srt, changed)
        self.assert_names(work, ["ABC-123-LTX.mp4", "ABC-123-LTX.srt"])
        self.assertFalse((work / "ABC-123-U-LTX.mp4").exists())

    def test_source_srt_case_spelling_change_after_confirmation_blocks_group(self):
        work = self.makedir("precheck-source-case")
        video, srt, plan, frozen = self.frozen_pair(work, tag="precheck-case")
        renamed = work / "ABC-123-LTX.SRT"
        srt.rename(renamed)
        report = rp.execute_frozen_plan(frozen)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.outcome, rp.OUTCOME_FAILED_UNCHANGED)
        self.assertEqual(outcome.video_state, "source")
        self.assertEqual(outcome.subtitle_state, "unknown")
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(report.failed, 1)
        self.assertTrue(report.has_problems)
        self.assertIn("同名字幕", report.first_reason)
        self.assert_bytes(video, _video_bytes("precheck-case"))
        self.assert_bytes(renamed, _srt_bytes("precheck-case-srt"))
        self.assert_names(work, ["ABC-123-LTX.mp4", "ABC-123-LTX.SRT"])
        self.assertFalse((work / "ABC-123-U-LTX.mp4").exists())
        self.assertFalse((work / "ABC-123-U-LTX.srt").exists())

    def test_source_video_changed_missing_or_replaced_after_confirmation(self):
        scenarios = ["modified", "missing", "replaced"]
        for label in scenarios:
            with self.subTest(label=label):
                work = self.makedir(f"precheck-video-{label}")
                video, srt, plan, frozen = self.frozen_pair(work, tag="precheck-v-" + label)
                if label == "modified":
                    video.write_bytes(_video_bytes("modified-source-video"))
                    expected = _video_bytes("modified-source-video")
                elif label == "missing":
                    video.unlink()
                    expected = None
                else:
                    video.unlink()
                    video.write_bytes(_video_bytes("foreign-replacement"))
                    expected = _video_bytes("foreign-replacement")
                report = rp.execute_frozen_plan(frozen)
                outcome = report.outcomes[0]
                self.assertNotEqual(outcome.outcome, rp.OUTCOME_SUCCESS)
                self.assertIn(
                    outcome.outcome,
                    (rp.OUTCOME_FAILED_UNCHANGED, rp.OUTCOME_MANUAL_REVIEW),
                )
                self.assertIn(outcome.video_state, ("source", "unknown"))
                self.assertFalse(outcome.subtitle_moved)
                self.assertEqual(report.error, "")
                self.assertEqual(report.succeeded_videos, 0)
                self.assertTrue(report.has_problems)
                self.assertGreaterEqual(report.failed + report.manual_review, 1)
                if expected is None:
                    self.assertFalse(video.exists())
                else:
                    self.assert_bytes(video, expected)
                self.assert_bytes(srt, _srt_bytes("precheck-v-" + label + "-srt"))
                self.assertFalse((work / "ABC-123-U-LTX.mp4").exists())
                self.assertFalse((work / "ABC-123-U-LTX.srt").exists())

    def test_new_same_stem_sibling_after_confirmation_blocks_linkage(self):
        scenarios = [
            ("source", "ABC-123-LTX.mkv"),
            ("target", "ABC-123-U-LTX.mkv"),
        ]
        for label, sibling_name in scenarios:
            with self.subTest(label=label):
                work = self.makedir(f"precheck-sibling-{label}")
                video, srt, plan, frozen = self.frozen_pair(work, tag="precheck-sib-" + label)
                sibling = self.video(work, sibling_name, "late-sibling-" + label)
                report = rp.execute_frozen_plan(frozen)
                outcome = report.outcomes[0]
                self.assertEqual(outcome.outcome, rp.OUTCOME_FAILED_UNCHANGED)
                self.assertEqual(outcome.video_state, "source")
                self.assertFalse(outcome.subtitle_moved)
                self.assertEqual(report.error, "")
                self.assertEqual(report.succeeded_videos, 0)
                self.assertEqual(report.failed, 1)
                self.assertEqual(report.restored, 0)
                self.assertEqual(report.manual_review, 0)
                self.assertIn(
                    "同名视频" if label == "source" else "目标主文件名",
                    report.first_reason,
                )
                self.assert_bytes(video, _video_bytes("precheck-sib-" + label))
                self.assert_bytes(srt, _srt_bytes("precheck-sib-" + label + "-srt"))
                self.assert_bytes(sibling, _video_bytes("late-sibling-" + label))
                self.assertFalse((work / "ABC-123-U-LTX.mp4").exists())
                self.assertFalse((work / "ABC-123-U-LTX.srt").exists())


# ---------------------------------------------------------------------------
# Execution: normal paths and verified, no-overwrite, content-preserving moves
# ---------------------------------------------------------------------------


class ExecutionSuccessTests(_EngineCase):
    def test_sync_success_preserves_bytes_and_reports_verified_success(self):
        work = self.makedir("exec-success")
        video, srt = self.add_pair(work, "ABC-123-LTX.mp4", "success")
        plan = self.plan_for(work, ["ABC-123-LTX.mp4"])
        target = work / "ABC-123-U-LTX.mp4"
        target_srt = work / "ABC-123-U-LTX.srt"
        before = self.snapshot(work)
        report = rp.execute_frozen_plan(plan.freeze())
        self.assertEqual(report.error, "")
        self.assertFalse(report.cancelled)
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 1)
        self.assertEqual(report.failed, 0)
        self.assertEqual(report.restored, 0)
        self.assertEqual(report.manual_review, 0)
        self.assertEqual(report.cancelled_not_run, 0)
        self.assertEqual(report.paused, 0)
        self.assertFalse(report.has_problems)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.outcome, rp.OUTCOME_SUCCESS)
        self.assertEqual(outcome.video_state, "target")
        self.assertEqual(outcome.subtitle_state, "target")
        self.assertTrue(outcome.subtitle_moved)
        self.assertEqual(outcome.reason, "")
        self.assertTrue(outcome.steps)
        self.assert_bytes(target, _video_bytes("success"))
        self.assert_bytes(target_srt, _srt_bytes("success-srt"))
        self.assertFalse(video.exists())
        self.assertFalse(srt.exists())
        self.assert_names(work, ["ABC-123-U-LTX.mp4", "ABC-123-U-LTX.srt"])
        self.assertNotEqual(before, self.snapshot(work))
        text = rp.format_execution_report(report)
        self.assertIn("结论：批量重命名完成", text)
        self.assertIn("成功视频 1 个", text)
        self.assertIn("成功同步字幕 1 个", text)
        self.assertIn("ABC-123-LTX.mp4 → ABC-123-U-LTX.mp4", text)
        self.assertIn("ABC-123-LTX.srt → ABC-123-U-LTX.srt", text)

    def test_success_path_never_calls_replace_apis(self):
        work = self.makedir("no-replace")
        self.add_pair(work, "ABC-123-LTX.mp4", "no-replace")
        plan = self.plan_for(work, ["ABC-123-LTX.mp4"])
        with patch.object(os, "replace", side_effect=AssertionError("os.replace must not be used")):
            with patch.object(Path, "replace", side_effect=AssertionError("Path.replace must not be used")):
                report = rp.execute_frozen_plan(plan.freeze())
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 1)
        self.assert_names(work, ["ABC-123-U-LTX.mp4", "ABC-123-U-LTX.srt"])
        self.assert_bytes(work / "ABC-123-U-LTX.mp4", _video_bytes("no-replace"))
        self.assert_bytes(work / "ABC-123-U-LTX.srt", _srt_bytes("no-replace-srt"))

    def test_missing_subtitle_only_renames_video_and_creates_nothing(self):
        work = self.makedir("no-subtitle")
        self.video(work, "ABC-123-LTX.mp4", "no-subtitle")
        plan = self.plan_for(work, ["ABC-123-LTX.mp4"])
        row = plan.rows[0]
        self.assertEqual(row.subtitle_state, "missing")
        self.assertEqual(row.subtitle_action, rp.SUBTITLE_NONE)
        self.assertFalse(row.syncs_subtitle)
        self.assertEqual(plan.sync_subtitles, 0)
        report = rp.execute_frozen_plan(plan.freeze())
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 0)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.outcome, rp.OUTCOME_SUCCESS)
        self.assertFalse(outcome.subtitle_moved)
        self.assertEqual(outcome.subtitle_state, "none")
        self.assert_names(work, ["ABC-123-U-LTX.mp4"])
        self.assert_bytes(work / "ABC-123-U-LTX.mp4", _video_bytes("no-subtitle"))
        self.assertFalse((work / "ABC-123-U-LTX.srt").exists())
        self.assertIn("未联动字幕", rp.format_execution_report(report))

    def test_link_off_renames_only_video_and_keeps_every_subtitle(self):
        work = self.makedir("link-off")
        video, srt = self.add_pair(work, "ABC-123-LTX.mp4", "link-off")
        plan = self.plan_for(work, ["ABC-123-LTX.mp4"], sync_subtitles=False)
        row = plan.rows[0]
        self.assertEqual(row.subtitle_state, "found")
        self.assertEqual(row.subtitle_action, rp.SUBTITLE_KEEP)
        self.assertFalse(row.syncs_subtitle)
        self.assertTrue(row.would_execute)
        self.assertEqual(plan.sync_subtitles, 0)
        self.assertEqual(plan.unsynced_affected, 1)
        report = rp.execute_frozen_plan(plan.freeze())
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 0)
        self.assertFalse(report.has_problems)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.outcome, rp.OUTCOME_SUCCESS)
        self.assertFalse(outcome.subtitle_moved)
        self.assertEqual(outcome.subtitle_state, "source")
        self.assert_names(work, ["ABC-123-U-LTX.mp4", "ABC-123-LTX.srt"])
        self.assert_bytes(work / "ABC-123-U-LTX.mp4", _video_bytes("link-off"))
        self.assert_bytes(srt, _srt_bytes("link-off-srt"))
        self.assertFalse((work / "ABC-123-U-LTX.srt").exists())
        self.assertIn("未联动字幕", rp.format_execution_report(report))


# ---------------------------------------------------------------------------
# Video failure, subtitle failure, rollback, occupied rollback and manual review
# ---------------------------------------------------------------------------


class ExecutionFailureAndRollbackTests(_EngineCase):
    def test_video_failure_keeps_source_and_subtitle_and_is_not_success(self):
        work = self.makedir("video-fail")
        video, srt, plan, frozen = self.frozen_pair(work, tag="video-fail")
        target = work / "ABC-123-U-LTX.mp4"
        target_srt = work / "ABC-123-U-LTX.srt"
        real = rp.core._rename_no_overwrite
        calls = []

        def fake(src, dst):
            calls.append((Path(src), Path(dst)))
            if Path(src) == video:
                raise PermissionError(13, "locked by player")
            real(src, dst)

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=fake):
            report = rp.execute_frozen_plan(frozen)
        self.assertEqual(calls, [(video, target)])
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(report.succeeded_subtitles, 0)
        self.assertEqual(report.failed, 1)
        self.assertEqual(report.restored, 0)
        self.assertEqual(report.manual_review, 0)
        self.assertTrue(report.has_problems)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.outcome, rp.OUTCOME_FAILED_UNCHANGED)
        self.assertEqual(outcome.video_state, "source")
        self.assertEqual(outcome.subtitle_state, "source")
        self.assertFalse(outcome.subtitle_moved)
        self.assertIn("locked by player", outcome.reason)
        self.assertIn("未强制关闭", outcome.reason)
        self.assert_bytes(video, _video_bytes("video-fail"))
        self.assert_bytes(srt, _srt_bytes("video-fail-srt"))
        self.assertFalse(target.exists())
        self.assertFalse(target_srt.exists())
        self.assert_names(work, ["ABC-123-LTX.mp4", "ABC-123-LTX.srt"])
        text = rp.format_execution_report(report)
        self.assertIn("失败，未改动", text)
        self.assertIn("locked by player", text)

    def test_video_rename_silent_noop_is_not_reported_as_success(self):
        work = self.makedir("video-noop")
        video, srt, plan, frozen = self.frozen_pair(work, tag="video-noop")
        target = work / "ABC-123-U-LTX.mp4"
        calls = []

        def fake(src, dst):
            calls.append((Path(src), Path(dst)))
            return None

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=fake):
            report = rp.execute_frozen_plan(frozen, sleep=lambda _: None)
        self.assertEqual(calls, [(video, target)])
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(report.succeeded_subtitles, 0)
        self.assertEqual(report.failed, 0)
        self.assertEqual(report.restored, 0)
        self.assertEqual(report.manual_review, 1)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.outcome, rp.OUTCOME_MANUAL_REVIEW)
        self.assertEqual(outcome.video_state, "source")
        self.assertEqual(outcome.subtitle_state, "source")
        self.assertNotEqual(outcome.reason, "")
        self.assert_bytes(video, _video_bytes("video-noop"))
        self.assert_bytes(srt, _srt_bytes("video-noop-srt"))
        self.assertFalse(target.exists())
        self.assertFalse((work / "ABC-123-U-LTX.srt").exists())

    def test_target_appearing_at_rename_time_is_not_overwritten_and_step_is_truthful(self):
        work = self.makedir("video-target-race")
        video, srt, plan, frozen = self.frozen_pair(work, tag="video-race")
        target = work / "ABC-123-U-LTX.mp4"
        real = rp.core._rename_no_overwrite
        calls = []

        def fake(src, dst):
            calls.append((Path(src), Path(dst)))
            if Path(src) == video:
                target.write_bytes(_video_bytes("foreign-at-rename"))
            real(src, dst)

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=fake):
            report = rp.execute_frozen_plan(frozen)
        self.assertEqual(calls, [(video, target)])
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(report.failed, 1)
        self.assertEqual(report.restored, 0)
        self.assertEqual(report.manual_review, 0)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.outcome, rp.OUTCOME_FAILED_UNCHANGED)
        self.assertEqual(outcome.video_state, "source")
        self.assertFalse(outcome.subtitle_moved)
        self.assert_bytes(target, _video_bytes("foreign-at-rename"))
        self.assert_bytes(video, _video_bytes("video-race"))
        self.assert_bytes(srt, _srt_bytes("video-race-srt"))
        self.assertIn("目标", outcome.reason)
        joined_steps = " | ".join(outcome.steps)
        self.assertNotIn("目标未出现", joined_steps)
        self.assertIn("目标", joined_steps)
        self.assertEqual(report.first_reason, outcome.reason)

    def test_video_failure_does_not_block_a_later_independent_group(self):
        d1 = self.makedir("video-fail-d1")
        d2 = self.makedir("video-fail-d2")
        a, a_srt = self.add_pair(d1, "ABC-123-LTX.mp4", "vf-a")
        b, b_srt = self.add_pair(d2, "DEF-456-LTX.mp4", "vf-b")
        plan = self.plan_for(
            self.root, ["video-fail-d1/ABC-123-LTX.mp4", "video-fail-d2/DEF-456-LTX.mp4"],
        )
        frozen = plan.freeze()
        real = rp.core._rename_no_overwrite
        calls = []

        def fake(src, dst):
            calls.append((Path(src), Path(dst)))
            if Path(src) == a:
                raise PermissionError(13, "first group locked")
            real(src, dst)

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=fake):
            report = rp.execute_frozen_plan(frozen)
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 1)
        self.assertEqual(report.failed, 1)
        self.assertEqual(report.restored, 0)
        self.assertEqual(report.manual_review, 0)
        self.assertEqual(len(report.outcomes), 2)
        first, second = report.outcomes
        self.assertEqual(first.outcome, rp.OUTCOME_FAILED_UNCHANGED)
        self.assertEqual(second.outcome, rp.OUTCOME_SUCCESS)
        self.assertTrue(second.subtitle_moved)
        self.assert_bytes(a, _video_bytes("vf-a"))
        self.assert_bytes(a_srt, _srt_bytes("vf-a-srt"))
        self.assertFalse((d1 / "ABC-123-U-LTX.mp4").exists())
        self.assert_bytes(d2 / "DEF-456-U-LTX.mp4", _video_bytes("vf-b"))
        self.assert_bytes(d2 / "DEF-456-U-LTX.srt", _srt_bytes("vf-b-srt"))
        self.assertFalse(b.exists())
        self.assertFalse(b_srt.exists())
        self.assertEqual(len(calls), 3)  # fail A video, then B video + B srt

    def test_subtitle_failure_rolls_back_video_and_later_group_continues(self):
        d1 = self.makedir("srt-fail-d1")
        d2 = self.makedir("srt-fail-d2")
        a, a_srt = self.add_pair(d1, "ABC-123-LTX.mp4", "sf-a")
        b, b_srt = self.add_pair(d2, "DEF-456-LTX.mp4", "sf-b")
        plan = self.plan_for(
            self.root, ["srt-fail-d1/ABC-123-LTX.mp4", "srt-fail-d2/DEF-456-LTX.mp4"],
        )
        frozen = plan.freeze()
        real = rp.core._rename_no_overwrite
        calls = []

        def fake(src, dst):
            calls.append((Path(src), Path(dst)))
            if Path(src) == a_srt:
                raise PermissionError(13, "subtitle locked")
            real(src, dst)

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=fake):
            report = rp.execute_frozen_plan(frozen)
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 1)
        self.assertEqual(report.failed, 1)
        self.assertEqual(report.restored, 1)
        self.assertEqual(report.manual_review, 0)
        first, second = report.outcomes
        self.assertEqual(first.outcome, rp.OUTCOME_FAILED_RESTORED)
        self.assertEqual(first.video_state, "source")
        self.assertEqual(first.subtitle_state, "source")
        self.assertFalse(first.subtitle_moved)
        self.assertIn("回滚", " | ".join(first.steps))
        self.assertEqual(second.outcome, rp.OUTCOME_SUCCESS)
        self.assertTrue(second.subtitle_moved)
        self.assert_bytes(a, _video_bytes("sf-a"))
        self.assert_bytes(a_srt, _srt_bytes("sf-a-srt"))
        self.assertFalse((d1 / "ABC-123-U-LTX.mp4").exists())
        self.assertFalse((d1 / "ABC-123-U-LTX.srt").exists())
        self.assert_bytes(d2 / "DEF-456-U-LTX.mp4", _video_bytes("sf-b"))
        self.assert_bytes(d2 / "DEF-456-U-LTX.srt", _srt_bytes("sf-b-srt"))
        self.assertFalse(b.exists())
        self.assertFalse(b_srt.exists())
        self.assertEqual(
            calls,
            [
                (a, d1 / "ABC-123-U-LTX.mp4"),
                (a_srt, d1 / "ABC-123-U-LTX.srt"),
                (d1 / "ABC-123-U-LTX.mp4", a),
                (b, d2 / "DEF-456-U-LTX.mp4"),
                (b_srt, d2 / "DEF-456-U-LTX.srt"),
            ],
        )
        text = rp.format_execution_report(report)
        self.assertIn("失败，已恢复", text)
        self.assertIn("成功视频 1 个", text)
        self.assertIn("成功同步字幕 1 个", text)

    def test_subtitle_failure_silent_noop_requires_review_without_rollback(self):
        work = self.makedir("srt-noop")
        video, srt, plan, frozen = self.frozen_pair(work, tag="srt-noop")
        target = work / "ABC-123-U-LTX.mp4"
        target_srt = work / "ABC-123-U-LTX.srt"
        real = rp.core._rename_no_overwrite
        calls = []

        def fake(src, dst):
            calls.append((Path(src), Path(dst)))
            if Path(src) == srt:
                return None  # pretend success without moving the subtitle
            real(src, dst)

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=fake):
            report = rp.execute_frozen_plan(frozen, sleep=lambda _: None)
        self.assertEqual(calls, [(video, target), (srt, target_srt)])
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(report.failed, 0)
        self.assertEqual(report.restored, 0)
        self.assertEqual(report.manual_review, 1)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.outcome, rp.OUTCOME_MANUAL_REVIEW)
        self.assertEqual(outcome.video_state, "target")
        self.assertEqual(outcome.subtitle_state, "source")
        self.assertIn("核实失败", outcome.reason)
        self.assert_bytes(target, _video_bytes("srt-noop"))
        self.assert_bytes(srt, _srt_bytes("srt-noop-srt"))
        self.assertFalse(video.exists())
        self.assertFalse(target_srt.exists())

    def test_subtitle_real_then_raise_is_verified_as_success(self):
        work = self.makedir("srt-real-raise")
        video, srt, plan, frozen = self.frozen_pair(work, tag="srt-real-raise")
        target = work / "ABC-123-U-LTX.mp4"
        target_srt = work / "ABC-123-U-LTX.srt"
        real = rp.core._rename_no_overwrite
        calls = []

        def fake(src, dst):
            calls.append((Path(src), Path(dst)))
            real(src, dst)
            if Path(src) == srt:
                raise PermissionError(13, "exception after the subtitle move")

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=fake):
            report = rp.execute_frozen_plan(frozen)
        self.assertEqual(calls, [(video, target), (srt, target_srt)])
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 1)
        self.assertEqual(report.failed, 0)
        self.assertEqual(report.restored, 0)
        self.assertEqual(report.manual_review, 0)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.outcome, rp.OUTCOME_SUCCESS)
        self.assertTrue(outcome.subtitle_moved)
        self.assert_bytes(target, _video_bytes("srt-real-raise"))
        self.assert_bytes(target_srt, _srt_bytes("srt-real-raise-srt"))
        self.assertFalse(video.exists())
        self.assertFalse(srt.exists())

    def test_manual_review_group_does_not_block_a_later_independent_group(self):
        d1 = self.makedir("manual-continue-d1")
        d2 = self.makedir("manual-continue-d2")
        a, a_srt = self.add_pair(d1, "ABC-123-LTX.mp4", "mc-a")
        b, b_srt = self.add_pair(d2, "DEF-456-LTX.mp4", "mc-b")
        frozen = self.plan_for(
            self.root,
            ["manual-continue-d1/ABC-123-LTX.mp4", "manual-continue-d2/DEF-456-LTX.mp4"],
        ).freeze()
        a_target = d1 / "ABC-123-U-LTX.mp4"
        a_target_srt = d1 / "ABC-123-U-LTX.srt"
        real = rp.core._rename_no_overwrite
        calls = []

        def fake(src, dst):
            calls.append((Path(src), Path(dst)))
            if Path(src) == a_srt:
                # Occupy the original video path so rollback must not run.
                a.write_bytes(_video_bytes("manual-intruder"))
                raise PermissionError(13, "subtitle locked")
            real(src, dst)

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=fake):
            report = rp.execute_frozen_plan(frozen)
        self.assertEqual(
            calls,
            [
                (a, a_target),
                (a_srt, a_target_srt),
                (b, d2 / "DEF-456-U-LTX.mp4"),
                (b_srt, d2 / "DEF-456-U-LTX.srt"),
            ],
        )
        self.assertEqual(report.error, "")
        first, second = report.outcomes
        self.assertEqual(first.outcome, rp.OUTCOME_MANUAL_REVIEW)
        self.assertEqual(first.video_state, "target")
        self.assertEqual(second.outcome, rp.OUTCOME_SUCCESS)
        self.assertTrue(second.subtitle_moved)
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 1)
        self.assertEqual(report.failed, 0)
        self.assertEqual(report.restored, 0)
        self.assertEqual(report.manual_review, 1)
        self.assertTrue(report.has_problems)
        self.assert_bytes(a, _video_bytes("manual-intruder"))
        self.assert_bytes(a_srt, _srt_bytes("mc-a-srt"))
        self.assert_bytes(a_target, _video_bytes("mc-a"))
        self.assertFalse(a_target_srt.exists())
        self.assert_bytes(d2 / "DEF-456-U-LTX.mp4", _video_bytes("mc-b"))
        self.assert_bytes(d2 / "DEF-456-U-LTX.srt", _srt_bytes("mc-b-srt"))
        self.assertFalse(b.exists())
        self.assertFalse(b_srt.exists())

    def test_rollback_is_not_attempted_when_original_video_path_is_occupied(self):
        work = self.makedir("rollback-occupied")
        video, srt, plan, frozen = self.frozen_pair(work, tag="rb-occ")
        target = work / "ABC-123-U-LTX.mp4"
        target_srt = work / "ABC-123-U-LTX.srt"
        real = rp.core._rename_no_overwrite
        calls = []

        def fake(src, dst):
            calls.append((Path(src), Path(dst)))
            if Path(src) == srt:
                video.write_bytes(_video_bytes("intruder-at-source"))
                raise PermissionError(13, "subtitle locked")
            real(src, dst)

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=fake):
            report = rp.execute_frozen_plan(frozen)
        self.assertEqual(calls, [(video, target), (srt, target_srt)])
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(report.failed, 0)
        self.assertEqual(report.restored, 0)
        self.assertEqual(report.manual_review, 1)
        self.assertTrue(report.has_problems)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.outcome, rp.OUTCOME_MANUAL_REVIEW)
        self.assertEqual(outcome.video_state, "target")
        self.assertEqual(outcome.subtitle_state, "source")
        self.assertFalse(outcome.subtitle_moved)
        self.assertIn("原视频路径已被占用", outcome.reason)
        self.assertIn("回滚未执行", " | ".join(outcome.steps))
        self.assert_bytes(video, _video_bytes("intruder-at-source"))
        self.assert_bytes(srt, _srt_bytes("rb-occ-srt"))
        self.assert_bytes(target, _video_bytes("rb-occ"))
        self.assertFalse(target_srt.exists())
        text = rp.format_execution_report(report)
        self.assertIn("需要人工检查", text)
        for path in (video, target, srt, target_srt):
            self.assertIn(str(path), text)
        self.assertIn("原视频路径已被占用", text)
        self.assertIn("回滚未执行", text)

    def test_rollback_is_not_attempted_when_target_is_no_longer_ours(self):
        work = self.makedir("rollback-target-changed")
        video, srt, plan, frozen = self.frozen_pair(work, tag="rb-target")
        target = work / "ABC-123-U-LTX.mp4"
        target_srt = work / "ABC-123-U-LTX.srt"
        real = rp.core._rename_no_overwrite
        calls = []

        def fake(src, dst):
            calls.append((Path(src), Path(dst)))
            if Path(src) == srt:
                target.unlink()
                target.write_bytes(_video_bytes("replacement-at-target"))
                raise PermissionError(13, "subtitle locked")
            real(src, dst)

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=fake):
            report = rp.execute_frozen_plan(frozen)
        self.assertEqual(calls, [(video, target), (srt, target_srt)])
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(report.failed, 0)
        self.assertEqual(report.restored, 0)
        self.assertEqual(report.manual_review, 1)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.outcome, rp.OUTCOME_MANUAL_REVIEW)
        self.assertEqual(outcome.video_state, "unknown")
        self.assertEqual(outcome.subtitle_state, "source")
        self.assertIn("无法确认目标仍为本次视频文件", outcome.reason)
        self.assertIn("回滚未执行", " | ".join(outcome.steps))
        self.assertFalse(video.exists())
        self.assert_bytes(srt, _srt_bytes("rb-target-srt"))
        self.assert_bytes(target, _video_bytes("replacement-at-target"))
        self.assertFalse(target_srt.exists())

    def test_rollback_failure_marks_manual_review_and_keeps_target_video(self):
        work = self.makedir("rollback-failure")
        video, srt, plan, frozen = self.frozen_pair(work, tag="rb-fail")
        target = work / "ABC-123-U-LTX.mp4"
        target_srt = work / "ABC-123-U-LTX.srt"
        real = rp.core._rename_no_overwrite
        calls = []

        def fake(src, dst):
            calls.append((Path(src), Path(dst)))
            if Path(src) == srt:
                raise PermissionError(13, "subtitle locked")
            if Path(src) == target:
                raise PermissionError(13, "rollback denied")
            real(src, dst)

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=fake):
            report = rp.execute_frozen_plan(frozen)
        self.assertEqual(calls, [(video, target), (srt, target_srt), (target, video)])
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(report.failed, 0)
        self.assertEqual(report.restored, 0)
        self.assertEqual(report.manual_review, 1)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.outcome, rp.OUTCOME_MANUAL_REVIEW)
        self.assertEqual(outcome.video_state, "target")
        self.assertEqual(outcome.subtitle_state, "source")
        self.assertIn("回滚失败或无法核实", outcome.reason)
        self.assertIn("回滚后核实：无法确认已恢复原路径", " | ".join(outcome.steps))
        self.assertFalse(video.exists())
        self.assert_bytes(srt, _srt_bytes("rb-fail-srt"))
        self.assert_bytes(target, _video_bytes("rb-fail"))
        self.assertFalse(target_srt.exists())
        text = rp.format_execution_report(report)
        self.assertIn("需要人工检查", text)
        self.assertIn("回滚失败或无法核实", text)
        self.assertIn(str(target), text)

    def test_rollback_verification_uncertain_needs_manual_review_no_retry(self):
        work = self.makedir("rollback-uncertain")
        video, srt, plan, frozen = self.frozen_pair(work, tag="rb-uncertain")
        target = work / "ABC-123-U-LTX.mp4"
        target_srt = work / "ABC-123-U-LTX.srt"
        real = rp.core._rename_no_overwrite
        state = {"fail_probe": False}
        calls = []

        def fake(src, dst):
            calls.append((Path(src), Path(dst)))
            if Path(src) == srt:
                raise PermissionError(13, "subtitle locked")
            real(src, dst)
            if Path(src) == target:  # rollback actually succeeded, then disk vanishes
                state["fail_probe"] = True

        factory = lambda: _SwitchProbe([work], lambda: state["fail_probe"])
        with patch.object(rp.core, "_rename_no_overwrite", side_effect=fake):
            report = rp.execute_frozen_plan(frozen, probe_factory=factory)
        self.assertEqual(calls, [(video, target), (srt, target_srt), (target, video)])
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(report.failed, 0)
        self.assertEqual(report.restored, 0)
        self.assertEqual(report.manual_review, 1)
        self.assertTrue(report.has_problems)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.outcome, rp.OUTCOME_MANUAL_REVIEW)
        self.assertEqual(outcome.video_state, "unknown")
        self.assertEqual(outcome.subtitle_state, "unknown")
        self.assertTrue(outcome.directory_unavailable)
        self.assertIn("回滚后核实：无法确认已恢复原路径", " | ".join(outcome.steps))
        # The rollback really happened; no blind second rollback/retry was made.
        self.assert_bytes(video, _video_bytes("rb-uncertain"))
        self.assert_bytes(srt, _srt_bytes("rb-uncertain-srt"))
        self.assertFalse(target.exists())
        self.assertFalse(target_srt.exists())

    def test_target_srt_appearing_during_video_rename_rolls_back_and_continues(self):
        d1 = self.makedir("late-target-srt-d1")
        d2 = self.makedir("late-target-srt-d2")
        a, a_srt = self.add_pair(d1, "ABC-123-LTX.mp4", "late-srt-a")
        b, b_srt = self.add_pair(d2, "DEF-456-LTX.mp4", "late-srt-b")
        plan = self.plan_for(
            self.root,
            ["late-target-srt-d1/ABC-123-LTX.mp4", "late-target-srt-d2/DEF-456-LTX.mp4"],
        )
        frozen = plan.freeze()
        late_srt = d1 / "ABC-123-U-LTX.srt"
        real = rp.core._rename_no_overwrite
        calls = []

        def fake(src, dst):
            calls.append((Path(src), Path(dst)))
            real(src, dst)
            if Path(src) == a:  # another process creates the target SRT mid-group
                late_srt.write_bytes(_srt_bytes("foreign-late-target-srt"))

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=fake):
            report = rp.execute_frozen_plan(frozen)
        a_target = d1 / "ABC-123-U-LTX.mp4"
        self.assertEqual(
            calls,
            [
                (a, a_target),
                (a_target, a),
                (b, d2 / "DEF-456-U-LTX.mp4"),
                (b_srt, d2 / "DEF-456-U-LTX.srt"),
            ],
        )
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 1)
        self.assertEqual(report.failed, 1)
        self.assertEqual(report.restored, 1)
        self.assertEqual(report.manual_review, 0)
        first, second = report.outcomes
        self.assertEqual(first.outcome, rp.OUTCOME_FAILED_RESTORED)
        self.assertEqual(first.video_state, "source")
        self.assertEqual(first.subtitle_state, "source")
        self.assertFalse(first.subtitle_moved)
        self.assertIn("回滚", " | ".join(first.steps))
        self.assertEqual(second.outcome, rp.OUTCOME_SUCCESS)
        self.assert_bytes(a, _video_bytes("late-srt-a"))
        self.assert_bytes(a_srt, _srt_bytes("late-srt-a-srt"))
        self.assertFalse(a_target.exists())
        self.assert_bytes(late_srt, _srt_bytes("foreign-late-target-srt"))
        self.assert_bytes(d2 / "DEF-456-U-LTX.mp4", _video_bytes("late-srt-b"))
        self.assert_bytes(d2 / "DEF-456-U-LTX.srt", _srt_bytes("late-srt-b-srt"))
        self.assertFalse(b.exists())
        self.assertFalse(b_srt.exists())

    def test_same_stem_sibling_appearing_during_video_rename_blocks_linkage(self):
        scenarios = ["target-sibling", "source-sibling"]
        for label in scenarios:
            with self.subTest(label=label):
                work = self.makedir(f"late-sibling-{label}")
                video, srt, plan, frozen = self.frozen_pair(work, tag="late-sib-" + label)
                target = work / "ABC-123-U-LTX.mp4"
                target_srt = work / "ABC-123-U-LTX.srt"
                sibling = work / (
                    "ABC-123-U-LTX.mkv" if label == "target-sibling" else "ABC-123-LTX.mkv"
                )
                real = rp.core._rename_no_overwrite
                calls = []

                def fake(src, dst, sibling=sibling):
                    calls.append((Path(src), Path(dst)))
                    real(src, dst)
                    if Path(src) == video:  # sibling appears mid-operation
                        sibling.write_bytes(_video_bytes("late-" + label))

                with patch.object(rp.core, "_rename_no_overwrite", side_effect=fake):
                    report = rp.execute_frozen_plan(frozen)
                self.assertEqual(calls, [(video, target), (target, video)])
                self.assertEqual(report.error, "")
                self.assertEqual(report.succeeded_videos, 0)
                self.assertEqual(report.succeeded_subtitles, 0)
                self.assertEqual(report.failed, 1)
                self.assertEqual(report.restored, 1)
                self.assertEqual(report.manual_review, 0)
                outcome = report.outcomes[0]
                self.assertEqual(outcome.outcome, rp.OUTCOME_FAILED_RESTORED)
                self.assertEqual(outcome.video_state, "source")
                self.assertEqual(outcome.subtitle_state, "source")
                self.assertFalse(outcome.subtitle_moved)
                self.assertIn("同主名", outcome.reason)
                self.assertIn("未移动字幕", outcome.reason)
                self.assertIn("回滚", " | ".join(outcome.steps))
                # The subtitle must not be linked to a stem shared by a sibling.
                self.assertFalse(target_srt.exists())
                self.assertFalse(target.exists())
                self.assert_bytes(video, _video_bytes("late-sib-" + label))
                self.assert_bytes(srt, _srt_bytes("late-sib-" + label + "-srt"))
                self.assert_bytes(sibling, _video_bytes("late-" + label))
                self.assert_names(work, [video.name, srt.name, sibling.name])

    def test_link_off_target_srt_appearing_during_video_rename_rolls_back(self):
        scenarios = [("with-source-srt", True), ("without-source-srt", False)]
        for label, with_source_srt in scenarios:
            with self.subTest(label=label):
                work = self.makedir(f"link-off-late-srt-{label}")
                video = self.video(work, "ABC-123-LTX.mp4", "lo-" + label)
                srt = self.subtitle(work, "ABC-123-LTX.srt", "lo-s-" + label) if with_source_srt else None
                plan = self.plan_for(work, ["ABC-123-LTX.mp4"], sync_subtitles=False)
                frozen = plan.freeze()
                target = work / "ABC-123-U-LTX.mp4"
                late_srt = work / "ABC-123-U-LTX.srt"
                real = rp.core._rename_no_overwrite
                calls = []

                def fake(src, dst):
                    calls.append((Path(src), Path(dst)))
                    real(src, dst)
                    if Path(src) == video:
                        late_srt.write_bytes(_srt_bytes("foreign-late-srt-" + label))

                with patch.object(rp.core, "_rename_no_overwrite", side_effect=fake):
                    report = rp.execute_frozen_plan(frozen)
                self.assertEqual(calls, [(video, target), (target, video)])
                self.assertEqual(report.error, "")
                self.assertEqual(report.succeeded_videos, 0)
                self.assertEqual(report.succeeded_subtitles, 0)
                self.assertEqual(report.failed, 1)
                self.assertEqual(report.restored, 1)
                self.assertEqual(report.manual_review, 0)
                outcome = report.outcomes[0]
                self.assertEqual(outcome.outcome, rp.OUTCOME_FAILED_RESTORED)
                self.assertFalse(outcome.sync_planned)
                self.assertEqual(outcome.video_state, "source")
                self.assertFalse(outcome.subtitle_moved)
                self.assert_bytes(video, _video_bytes("lo-" + label))
                self.assertFalse(target.exists())
                self.assert_bytes(late_srt, _srt_bytes("foreign-late-srt-" + label))
                if srt is not None:
                    self.assert_bytes(srt, _srt_bytes("lo-s-" + label))
                else:
                    self.assertFalse((work / "ABC-123-LTX.srt").exists())

    def test_source_srt_changes_during_video_rename_need_manual_review(self):
        scenarios = ["modified", "removed"]
        for label in scenarios:
            with self.subTest(label=label):
                work = self.makedir(f"mid-srt-change-{label}")
                video, srt, plan, frozen = self.frozen_pair(work, tag="mid-" + label)
                target = work / "ABC-123-U-LTX.mp4"
                target_srt = work / "ABC-123-U-LTX.srt"
                real = rp.core._rename_no_overwrite
                calls = []
                changed = _srt_bytes("changed-during-video-rename")

                def fake(src, dst, label=label, srt=srt):
                    calls.append((Path(src), Path(dst)))
                    real(src, dst)
                    if Path(src) == video:
                        if label == "modified":
                            srt.write_bytes(changed)
                        else:
                            srt.unlink()

                with patch.object(rp.core, "_rename_no_overwrite", side_effect=fake):
                    report = rp.execute_frozen_plan(frozen)
                self.assertEqual(calls, [(video, target)])
                self.assertEqual(report.error, "")
                self.assertEqual(report.succeeded_videos, 0)
                self.assertEqual(report.succeeded_subtitles, 0)
                self.assertEqual(report.failed, 0)
                self.assertEqual(report.restored, 0)
                self.assertEqual(report.manual_review, 1)
                outcome = report.outcomes[0]
                self.assertEqual(outcome.outcome, rp.OUTCOME_MANUAL_REVIEW)
                self.assertEqual(outcome.video_state, "target")
                self.assertEqual(outcome.subtitle_state, "unknown")
                self.assertFalse(outcome.subtitle_moved)
                self.assertIn("未盲目回滚", outcome.reason)
                self.assert_bytes(target, _video_bytes("mid-" + label))
                self.assertFalse(video.exists())
                self.assertFalse(target_srt.exists())
                if label == "modified":
                    self.assert_bytes(srt, changed)
                else:
                    self.assertFalse(srt.exists())


# ---------------------------------------------------------------------------
# Directory loss pauses the directory; cancellation works only between groups
# ---------------------------------------------------------------------------


class PauseAndCancellationTests(_EngineCase):
    def test_inaccessible_precheck_fails_unchanged_and_pauses_same_directory(self):
        d1 = self.makedir("pause-precheck-d1")
        d2 = self.makedir("pause-precheck-d2")
        a, a_srt = self.add_pair(d1, "ABC-123-LTX.mp4", "pause-a")
        c, c_srt = self.add_pair(d2, "GHI-789-LTX.mp4", "pause-c")
        b, b_srt = self.add_pair(d1, "DEF-456-LTX.mp4", "pause-b")
        names = [
            "pause-precheck-d1/ABC-123-LTX.mp4",
            "pause-precheck-d2/GHI-789-LTX.mp4",
            "pause-precheck-d1/DEF-456-LTX.mp4",
        ]
        plan = self.plan_for(self.root, names)
        frozen = plan.freeze()
        self.assertEqual(len(frozen.tasks), 3)
        before_d1 = self.snapshot(d1)
        report = rp.execute_frozen_plan(
            frozen, probe_factory=lambda: _SwitchProbe([d1], lambda: True),
        )
        self.assertEqual(report.error, "")
        self.assertFalse(report.cancelled)
        self.assertEqual(len(report.outcomes), 3)
        first, second, third = report.outcomes
        self.assertEqual(first.outcome, rp.OUTCOME_FAILED_UNCHANGED)
        self.assertEqual(first.video_state, "source")
        self.assertEqual(first.subtitle_state, "source")
        self.assertTrue(first.directory_unavailable)
        self.assertIn("无法访问视频所在目录", first.reason)
        self.assertIn("已暂停该目录后续写入", first.reason)
        self.assertEqual(second.outcome, rp.OUTCOME_SUCCESS)
        self.assertTrue(second.subtitle_moved)
        self.assertEqual(third.outcome, rp.OUTCOME_PAUSED)
        self.assertEqual(third.video_state, "source")
        self.assertEqual(third.subtitle_state, "source")
        self.assertFalse(third.directory_unavailable)
        self.assertIn("暂停", third.reason)
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 1)
        self.assertEqual(report.failed, 2)  # failed-unchanged + paused
        self.assertEqual(report.restored, 0)
        self.assertEqual(report.manual_review, 0)
        self.assertEqual(report.paused, 1)
        self.assertEqual(report.cancelled_not_run, 0)
        self.assertTrue(report.has_problems)
        # Directory 1 was never touched; directory 2 completed independently.
        self.assert_same_snapshot(before_d1, self.snapshot(d1))
        self.assert_bytes(d2 / "GHI-789-U-LTX.mp4", _video_bytes("pause-c"))
        self.assert_bytes(d2 / "GHI-789-U-LTX.srt", _srt_bytes("pause-c-srt"))
        text = rp.format_execution_report(report)
        self.assertIn("目录暂停未执行 1 个", text)
        self.assertIn("无法访问视频所在目录", text)
        self.assertIn("目录暂停，未执行", text)
        self.assertTrue(a.is_file() and a_srt.is_file() and b.is_file() and b_srt.is_file())
        self.assertFalse((d2 / "GHI-789-LTX.mp4").exists())
        self.assertFalse((d2 / "GHI-789-LTX.srt").exists())

    def test_directory_loss_after_video_rename_needs_review_and_pauses_directory(self):
        d1 = self.makedir("pause-video-d1")
        d2 = self.makedir("pause-video-d2")
        a, a_srt = self.add_pair(d1, "ABC-123-LTX.mp4", "pause-v-a")
        b, b_srt = self.add_pair(d1, "DEF-456-LTX.mp4", "pause-v-b")
        c, c_srt = self.add_pair(d2, "GHI-789-LTX.mp4", "pause-v-c")
        names = [
            "pause-video-d1/ABC-123-LTX.mp4",
            "pause-video-d2/GHI-789-LTX.mp4",
            "pause-video-d1/DEF-456-LTX.mp4",
        ]
        frozen = self.plan_for(self.root, names).freeze()
        target_a = d1 / "ABC-123-U-LTX.mp4"
        real = rp.core._rename_no_overwrite
        state = {"fail": False}
        calls = []

        def fake(src, dst):
            calls.append((Path(src), Path(dst)))
            real(src, dst)
            if Path(src) == a:
                state["fail"] = True

        factory = lambda: _SwitchProbe([d1], lambda: state["fail"])
        with patch.object(rp.core, "_rename_no_overwrite", side_effect=fake):
            report = rp.execute_frozen_plan(frozen, probe_factory=factory)
        self.assertEqual(
            calls,
            [
                (a, target_a),
                (c, d2 / "GHI-789-U-LTX.mp4"),
                (c_srt, d2 / "GHI-789-U-LTX.srt"),
            ],
        )
        self.assertEqual(report.error, "")
        self.assertFalse(report.cancelled)
        first, second, third = report.outcomes
        self.assertEqual(first.outcome, rp.OUTCOME_MANUAL_REVIEW)
        self.assertEqual(first.video_state, "unknown")
        self.assertEqual(first.subtitle_state, "unknown")
        self.assertTrue(first.directory_unavailable)
        self.assertIn("无法核实", first.reason)
        self.assertIn("未盲目回滚", first.reason)
        self.assertEqual(second.outcome, rp.OUTCOME_SUCCESS)
        self.assertEqual(third.outcome, rp.OUTCOME_PAUSED)
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 1)
        self.assertEqual(report.failed, 1)  # the paused row
        self.assertEqual(report.restored, 0)
        self.assertEqual(report.manual_review, 1)
        self.assertEqual(report.paused, 1)
        self.assertTrue(report.has_problems)
        # First video really moved; its SRT was left untouched; no blind rollback.
        self.assert_bytes(target_a, _video_bytes("pause-v-a"))
        self.assertFalse(a.exists())
        self.assert_bytes(a_srt, _srt_bytes("pause-v-a-srt"))
        self.assertFalse((d1 / "ABC-123-U-LTX.srt").exists())
        self.assert_bytes(b, _video_bytes("pause-v-b"))
        self.assert_bytes(b_srt, _srt_bytes("pause-v-b-srt"))
        self.assertFalse((d1 / "DEF-456-U-LTX.mp4").exists())
        self.assert_bytes(d2 / "GHI-789-U-LTX.mp4", _video_bytes("pause-v-c"))
        self.assert_bytes(d2 / "GHI-789-U-LTX.srt", _srt_bytes("pause-v-c-srt"))
        text = rp.format_execution_report(report)
        self.assertIn("需人工检查 1 个", text)
        self.assertIn("目录暂停未执行 1 个", text)

    def test_directory_loss_after_subtitle_rename_needs_review_and_pauses(self):
        d1 = self.makedir("pause-srt-d1")
        d2 = self.makedir("pause-srt-d2")
        a, a_srt = self.add_pair(d1, "ABC-123-LTX.mp4", "pause-s-a")
        b, b_srt = self.add_pair(d1, "DEF-456-LTX.mp4", "pause-s-b")
        c, c_srt = self.add_pair(d2, "GHI-789-LTX.mp4", "pause-s-c")
        names = [
            "pause-srt-d1/ABC-123-LTX.mp4",
            "pause-srt-d2/GHI-789-LTX.mp4",
            "pause-srt-d1/DEF-456-LTX.mp4",
        ]
        frozen = self.plan_for(self.root, names).freeze()
        real = rp.core._rename_no_overwrite
        state = {"fail": False}
        calls = []

        def fake(src, dst):
            calls.append((Path(src), Path(dst)))
            real(src, dst)
            if Path(src) == a_srt:
                state["fail"] = True

        factory = lambda: _SwitchProbe([d1], lambda: state["fail"])
        with patch.object(rp.core, "_rename_no_overwrite", side_effect=fake):
            report = rp.execute_frozen_plan(frozen, probe_factory=factory)
        self.assertEqual(len(calls), 4)
        first, second, third = report.outcomes
        self.assertEqual(first.outcome, rp.OUTCOME_MANUAL_REVIEW)
        self.assertEqual(first.video_state, "target")
        self.assertEqual(first.subtitle_state, "unknown")
        self.assertTrue(first.directory_unavailable)
        self.assertFalse(first.subtitle_moved)
        self.assertIn("不确定", " | ".join(first.steps))
        self.assertEqual(second.outcome, rp.OUTCOME_SUCCESS)
        self.assertEqual(third.outcome, rp.OUTCOME_PAUSED)
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 1)
        self.assertEqual(report.failed, 1)
        self.assertEqual(report.manual_review, 1)
        self.assertEqual(report.paused, 1)
        # Both files actually reached the target before the directory vanished;
        # the report still says "unknown" rather than claiming verified success.
        self.assert_bytes(d1 / "ABC-123-U-LTX.mp4", _video_bytes("pause-s-a"))
        self.assert_bytes(d1 / "ABC-123-U-LTX.srt", _srt_bytes("pause-s-a-srt"))
        self.assertFalse(a.exists())
        self.assertFalse(a_srt.exists())
        self.assertTrue(b.is_file() and b_srt.is_file())
        self.assertFalse((d1 / "DEF-456-U-LTX.mp4").exists())
        self.assert_bytes(d2 / "GHI-789-U-LTX.mp4", _video_bytes("pause-s-c"))
        self.assert_bytes(d2 / "GHI-789-U-LTX.srt", _srt_bytes("pause-s-c-srt"))

    def test_cancel_before_first_group_writes_nothing(self):
        work = self.makedir("cancel-before")
        a, a_srt = self.add_pair(work, "ABC-123-LTX.mp4", "cancel-before-a")
        b, b_srt = self.add_pair(work, "DEF-456-LTX.mp4", "cancel-before-b")
        frozen = self.plan_for(work, ["ABC-123-LTX.mp4", "DEF-456-LTX.mp4"]).freeze()
        self.assertEqual(len(frozen.tasks), 2)
        before = self.snapshot(work)
        stop = threading.Event()
        stop.set()
        report = rp.execute_frozen_plan(frozen, stop_event=stop)
        self.assertEqual(report.error, "")
        self.assertTrue(report.cancelled)
        self.assertEqual(len(report.outcomes), 2)
        for outcome in report.outcomes:
            with self.subTest(key=outcome.key):
                self.assertEqual(outcome.outcome, rp.OUTCOME_CANCELLED)
                self.assertEqual(outcome.video_state, "source")
                self.assertEqual(outcome.subtitle_state, "source")
                self.assertEqual(outcome.steps, ("未执行",))
                self.assertIn("用户取消", outcome.reason)
        self.assertEqual(report.cancelled_not_run, 2)
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(report.failed, 0)
        self.assertEqual(report.manual_review, 0)
        self.assertEqual(report.paused, 0)
        self.assertFalse(report.has_problems)
        self.assert_same_snapshot(before, self.snapshot(work))
        text = rp.format_execution_report(report)
        self.assertIn("已按组取消", text)
        self.assertIn("取消未执行 2 个", text)

    def test_cancel_during_group_lets_it_finish_then_stops_before_next_group(self):
        work = self.makedir("cancel-between")
        a, a_srt = self.add_pair(work, "ABC-123-LTX.mp4", "cancel-a")
        b, b_srt = self.add_pair(work, "DEF-456-LTX.mp4", "cancel-b")
        frozen = self.plan_for(work, ["ABC-123-LTX.mp4", "DEF-456-LTX.mp4"]).freeze()
        stop = threading.Event()
        real = rp.core._rename_no_overwrite
        calls = []

        def fake(src, dst):
            calls.append((Path(src), Path(dst)))
            real(src, dst)
            if Path(src) == a:
                stop.set()

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=fake):
            report = rp.execute_frozen_plan(frozen, stop_event=stop)
        a_target = work / "ABC-123-U-LTX.mp4"
        self.assertEqual(
            calls,
            [(a, a_target), (a_srt, work / "ABC-123-U-LTX.srt")],
        )
        self.assertEqual(report.error, "")
        self.assertTrue(report.cancelled)
        first, second = report.outcomes
        self.assertEqual(first.outcome, rp.OUTCOME_SUCCESS)
        self.assertTrue(first.subtitle_moved)
        self.assertEqual(second.outcome, rp.OUTCOME_CANCELLED)
        self.assertEqual(second.video_state, "source")
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 1)
        self.assertEqual(report.failed, 0)
        self.assertEqual(report.restored, 0)
        self.assertEqual(report.manual_review, 0)
        self.assertEqual(report.cancelled_not_run, 1)
        # The in-flight group is complete; the next group was not started.
        self.assert_names(work, ["ABC-123-U-LTX.mp4", "ABC-123-U-LTX.srt", "DEF-456-LTX.mp4", "DEF-456-LTX.srt"])
        self.assert_bytes(a_target, _video_bytes("cancel-a"))
        self.assert_bytes(work / "ABC-123-U-LTX.srt", _srt_bytes("cancel-a-srt"))
        self.assert_bytes(b, _video_bytes("cancel-b"))
        self.assert_bytes(b_srt, _srt_bytes("cancel-b-srt"))
        self.assertFalse((work / "DEF-456-U-LTX.mp4").exists())
        text = rp.format_execution_report(report)
        self.assertIn("已按组取消", text)

    def test_cancel_during_failing_group_completes_compensation_then_stops(self):
        work = self.makedir("cancel-compensate")
        a, a_srt = self.add_pair(work, "ABC-123-LTX.mp4", "cancel-comp-a")
        b, b_srt = self.add_pair(work, "DEF-456-LTX.mp4", "cancel-comp-b")
        frozen = self.plan_for(work, ["ABC-123-LTX.mp4", "DEF-456-LTX.mp4"]).freeze()
        stop = threading.Event()
        a_target = work / "ABC-123-U-LTX.mp4"
        a_target_srt = work / "ABC-123-U-LTX.srt"
        real = rp.core._rename_no_overwrite
        calls = []

        def fake(src, dst):
            calls.append((Path(src), Path(dst)))
            if Path(src) == a:
                real(src, dst)
                stop.set()
                return
            if Path(src) == a_srt:
                raise PermissionError(13, "subtitle locked")
            real(src, dst)

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=fake):
            report = rp.execute_frozen_plan(frozen, stop_event=stop)
        self.assertEqual(
            calls, [(a, a_target), (a_srt, a_target_srt), (a_target, a)]
        )
        self.assertEqual(report.error, "")
        self.assertTrue(report.cancelled)
        first, second = report.outcomes
        self.assertEqual(first.outcome, rp.OUTCOME_FAILED_RESTORED)
        self.assertEqual(first.video_state, "source")
        self.assertEqual(first.subtitle_state, "source")
        self.assertFalse(first.subtitle_moved)
        self.assertEqual(second.outcome, rp.OUTCOME_CANCELLED)
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(report.failed, 1)
        self.assertEqual(report.restored, 1)
        self.assertEqual(report.manual_review, 0)
        self.assertEqual(report.cancelled_not_run, 1)
        self.assert_bytes(a, _video_bytes("cancel-comp-a"))
        self.assert_bytes(a_srt, _srt_bytes("cancel-comp-a-srt"))
        self.assertFalse(a_target.exists())
        self.assertFalse(a_target_srt.exists())
        self.assert_bytes(b, _video_bytes("cancel-comp-b"))
        self.assert_bytes(b_srt, _srt_bytes("cancel-comp-b-srt"))
        self.assertFalse((work / "DEF-456-U-LTX.mp4").exists())
        text = rp.format_execution_report(report)
        self.assertIn("失败，已恢复", text)
        self.assertIn("取消未执行 1 个", text)


# ---------------------------------------------------------------------------
# Reports, frozen-plan invariants, and legacy compatibility entry points
# ---------------------------------------------------------------------------


class ReportFrozenAndCompatibilityTests(_EngineCase):
    def test_mixed_plan_counts_and_report_match_actual_execution(self):
        work = self.makedir("mixed-report")
        self.add_pair(work, "ABC-123-LTX.mp4", "mixed-a")
        self.video(work, "DEF-456-LTX.mp4", "mixed-b")
        self.video(work, "GHI-789-LTX.mp4", "mixed-c")
        self.video(work, "GHI-789-U-LTX.mp4", "mixed-c-foreign")
        self.video(work, "JKL-012-LTX.mp4", "mixed-d")
        names = [
            "ABC-123-LTX.mp4", "DEF-456-LTX.mp4", "GHI-789-LTX.mp4", "JKL-012-LTX.mp4",
        ]
        before = self.snapshot(work)
        plan = self.plan_for(
            work, names, checked={"JKL-012-LTX.mp4": False},
            excluded={"JKL-012-LTX.mp4": True},
        )
        self.assertEqual(plan.will_rename, 2)
        self.assertEqual(plan.sync_subtitles, 1)
        self.assertEqual(plan.manual_count, 0)
        self.assertEqual(plan.conflict_count, 1)
        self.assertEqual(plan.excluded_count, 1)
        self.assertEqual(plan.blocked_count, 0)
        self.assertEqual(plan.unchanged_count, 0)
        self.assertEqual(plan.unsynced_affected, 0)
        rows = {row.original_name: row for row in plan.rows}
        self.assertEqual(rows["GHI-789-LTX.mp4"].status_key, rp.STATUS_CONFLICT)
        self.assertEqual(rows["JKL-012-LTX.mp4"].status_key, rp.STATUS_EXCLUDED)

        frozen = plan.freeze()
        self.assertEqual(len(frozen.tasks), 2)
        self.assertEqual(frozen.will_rename, 2)
        self.assertEqual(frozen.sync_subtitles, 1)
        self.assertEqual(frozen.conflict_skipped, 1)
        self.assertEqual(frozen.blocked_skipped, 0)
        self.assertEqual(frozen.excluded_skipped, 1)
        self.assertEqual(frozen.total_in_scope, 4)
        self.assertEqual(frozen.manual_count, 0)

        report = rp.execute_frozen_plan(frozen)
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 2)
        self.assertEqual(report.succeeded_subtitles, 1)
        self.assertEqual(report.failed, 0)
        self.assertEqual(report.restored, 0)
        self.assertEqual(report.manual_review, 0)
        self.assertEqual(report.paused, 0)
        self.assertEqual(report.cancelled_not_run, 0)
        self.assertFalse(report.cancelled)
        self.assertFalse(report.has_problems)
        self.assertEqual(report.first_reason, "")
        self.assertEqual(report.conflict_skipped, 1)
        self.assertEqual(report.excluded_skipped, 1)
        self.assertEqual(report.blocked_skipped, 0)
        self.assert_bytes(work / "ABC-123-U-LTX.mp4", _video_bytes("mixed-a"))
        self.assert_bytes(work / "ABC-123-U-LTX.srt", _srt_bytes("mixed-a-srt"))
        self.assert_bytes(work / "DEF-456-U-LTX.mp4", _video_bytes("mixed-b"))
        self.assertFalse((work / "DEF-456-U-LTX.srt").exists())
        self.assert_bytes(work / "GHI-789-LTX.mp4", _video_bytes("mixed-c"))
        self.assert_bytes(work / "GHI-789-U-LTX.mp4", _video_bytes("mixed-c-foreign"))
        self.assert_bytes(work / "JKL-012-LTX.mp4", _video_bytes("mixed-d"))
        self.assertFalse((work / "JKL-012-U-LTX.mp4").exists())
        self.assertNotEqual(before, self.snapshot(work))

        text = rp.format_execution_report(report)
        self.assertIn("成功视频 2 个", text)
        self.assertIn("成功同步字幕 1 个", text)
        self.assertIn("冲突跳过 1 个", text)
        self.assertIn("不可处理跳过 0 个", text)
        self.assertIn("未勾选/已排除 1 个", text)
        self.assertIn("失败 0 个", text)
        self.assertIn("需人工检查 0 个", text)
        self.assertIn("DEF-456-LTX.mp4 → DEF-456-U-LTX.mp4；未联动字幕", text)
        self.assertEqual(report.outcomes[1].subtitle_state, "none")

    def test_frozen_targets_are_not_recomputed_from_later_preview_choices(self):
        work = self.makedir("frozen-targets")
        video, srt, plan, frozen = self.frozen_pair(work, tag="frozen")
        auto_target = work / "ABC-123-U-LTX.mp4"
        auto_target_srt = work / "ABC-123-U-LTX.srt"
        self.assertEqual(frozen.tasks[0].target_video.name, "ABC-123-U-LTX.mp4")
        before = self.snapshot(work)

        alternative = self.plan_for(
            work, ["ABC-123-LTX.mp4"],
            versions={"ABC-123-LTX.mp4": "C"},
            checked={"ABC-123-LTX.mp4": True},
        )
        alt_row = alternative.rows[0]
        self.assertEqual(alt_row.target_video.name, "ABC-123-C.mp4")
        self.assertEqual(alt_row.target_subtitle.name, "ABC-123-C.srt")
        self.assertEqual(alt_row.status_key, rp.STATUS_MANUAL)
        self.assert_same_snapshot(before, self.snapshot(work))

        # Executing the frozen plan must follow the originally confirmed targets.
        report = rp.execute_frozen_plan(frozen)
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 1)
        self.assert_bytes(auto_target, _video_bytes("frozen"))
        self.assert_bytes(auto_target_srt, _srt_bytes("frozen-srt"))
        self.assertFalse((work / "ABC-123-C.mp4").exists())
        self.assertFalse((work / "ABC-123-C.srt").exists())
        self.assertFalse(video.exists())
        self.assertFalse(srt.exists())
        self.assert_names(work, ["ABC-123-U-LTX.mp4", "ABC-123-U-LTX.srt"])

    def test_frozen_plan_safety_guard_rejects_duplicate_targets_before_any_write(self):
        work = self.makedir("frozen-dup")
        a = self.video(work, "ABC-123-LTX.mp4", "frozen-dup-a")
        b = self.video(work, "DEF-456-LTX.mp4", "frozen-dup-b")
        frozen = self.plan_for(work, ["ABC-123-LTX.mp4", "DEF-456-LTX.mp4"]).freeze()
        self.assertEqual(len(frozen.tasks), 2)
        first, second = frozen.tasks
        bad_second = replace(
            second,
            target_video=first.target_video,
            target_subtitle=first.target_subtitle,
            sync_subtitles=False,
            source_subtitle=None,
        )
        bad = replace(frozen, tasks=(first, bad_second), will_rename=2, sync_subtitles=1)
        before = self.snapshot(work)
        report = rp.execute_frozen_plan(bad)
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(report.failed, 2)
        self.assertEqual(report.manual_review, 0)
        self.assertEqual(len(report.outcomes), 2)
        for outcome in report.outcomes:
            with self.subTest(key=outcome.key):
                self.assertEqual(outcome.outcome, rp.OUTCOME_FAILED_UNCHANGED)
                self.assertEqual(outcome.video_state, "source")
                self.assertIn("冻结计划", outcome.reason)
                self.assertIn("冻结计划安全检查", " | ".join(outcome.steps))
        self.assert_same_snapshot(before, self.snapshot(work))
        self.assert_bytes(a, _video_bytes("frozen-dup-a"))
        self.assert_bytes(b, _video_bytes("frozen-dup-b"))
        self.assertFalse((work / "ABC-123-U-LTX.mp4").exists())
        self.assertFalse((work / "DEF-456-U-LTX.mp4").exists())

    def test_legacy_freeze_keeps_srt_linkage_off_by_default(self):
        work = self.makedir("legacy-default")
        video, srt = self.add_pair(work, "ABC-123-LTX.mp4", "legacy-default")
        items = core.scan_folder(work)
        self.assertEqual(len(items), 1)
        frozen = rp.freeze_legacy_items(items)
        self.assertFalse(frozen.sync_enabled)
        self.assertEqual(len(frozen.tasks), 1)
        task = frozen.tasks[0]
        self.assertFalse(task.sync_subtitles)
        self.assert_exact_path(task.target_video, work / "ABC-123-U-LTX.mp4")
        # Calling the compatibility bridge must not mutate the legacy Items.
        self.assert_exact_path(items[0].video, video)
        report = rp.execute_frozen_plan(frozen)
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 0)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.outcome, rp.OUTCOME_SUCCESS)
        self.assertFalse(outcome.subtitle_moved)
        self.assert_names(work, ["ABC-123-U-LTX.mp4", "ABC-123-LTX.srt"])
        self.assert_bytes(work / "ABC-123-U-LTX.mp4", _video_bytes("legacy-default"))
        self.assert_bytes(srt, _srt_bytes("legacy-default-srt"))
        self.assertFalse((work / "ABC-123-U-LTX.srt").exists())

    def test_legacy_freeze_can_opt_into_subtitle_linkage(self):
        work = self.makedir("legacy-sync")
        video, srt = self.add_pair(work, "ABC-123-LTX.mp4", "legacy-sync")
        items = core.scan_folder(work)
        frozen = rp.freeze_legacy_items(items, sync_subtitles=True)
        self.assertTrue(frozen.sync_enabled)
        self.assertEqual(frozen.sync_subtitles, 1)
        self.assertTrue(frozen.tasks[0].sync_subtitles)
        report = rp.execute_frozen_plan(frozen)
        self.assertEqual(report.error, "")
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 1)
        self.assert_names(work, ["ABC-123-U-LTX.mp4", "ABC-123-U-LTX.srt"])
        self.assert_bytes(work / "ABC-123-U-LTX.mp4", _video_bytes("legacy-sync"))
        self.assert_bytes(work / "ABC-123-U-LTX.srt", _srt_bytes("legacy-sync-srt"))

    def test_legacy_rename_videos_api_stays_video_only(self):
        work = self.makedir("legacy-api")
        video, srt = self.add_pair(work, "ABC-123-LTX.mp4", "legacy-api")
        items = core.scan_folder(work)
        self.assertEqual(len(items), 1)
        succeeded, failed = core.rename_videos(items)
        self.assertEqual((succeeded, failed), (1, []))
        self.assert_names(work, ["ABC-123-U-LTX.mp4", "ABC-123-LTX.srt"])
        self.assert_bytes(work / "ABC-123-U-LTX.mp4", _video_bytes("legacy-api"))
        self.assert_bytes(srt, _srt_bytes("legacy-api-srt"))
        self.assertFalse((work / "ABC-123-U-LTX.srt").exists())


if __name__ == "__main__":
    unittest.main()
