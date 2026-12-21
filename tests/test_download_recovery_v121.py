import errno
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import subtitle_finder as app


class CloudDriveTempDisappearsTests(unittest.TestCase):
    """Regression tests for WinError 2 after a .part file was written on 115."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.video_path = self.folder / "SSIS-335-U.mp4"
        self.video_path.write_bytes(b"video")
        self.item = app.Item(self.video_path, "SSIS-335")
        self.candidate = app.Candidate(
            "SSIS-335.zh", "https://example.test/page", zh_url="https://example.test/sub.srt"
        )
        self.target = self.video_path.with_suffix(".srt")
        self.data = b"1\n00:00:01,000 --> 00:00:02,000\ncloud drive regression\n"

    @staticmethod
    def winerror2(source, destination) -> FileNotFoundError:
        return FileNotFoundError(
            errno.ENOENT, "系统找不到指定的文件。", str(source), None, str(destination)
        )

    def assert_only_video_or_target(self, *extra):
        expected = {self.video_path.name, *(path.name for path in extra)}
        self.assertEqual({path.name for path in self.folder.iterdir()}, expected)

    def test_rename_winerror2_recreates_fresh_part_and_publishes_without_redownload(self):
        real_rename = os.rename
        sources = []
        destinations = []

        def vanish_first_temporary(source, destination):
            sources.append(Path(source))
            destinations.append(Path(destination))
            if len(sources) == 1:
                # Model the observed CloudDrive/115 behavior: the .part exists
                # after flush/close, then is gone when the rename is issued.
                Path(source).unlink()
                raise self.winerror2(source, destination)
            real_rename(source, destination)

        with patch.object(app, "fetch", return_value=self.data) as fetch, \
                patch.object(app.os, "rename", side_effect=vanish_first_temporary) as rename, \
                patch.object(app.time, "sleep") as sleep:
            saved = app.download(self.item, self.candidate)

        self.assertEqual(saved, self.target)
        self.assertEqual(self.target.read_bytes(), self.data)
        self.assertEqual(fetch.call_count, 1)  # a local staging retry never refetches
        self.assertEqual(rename.call_count, 2)
        self.assertEqual(len(sources), 2)
        self.assertNotEqual(sources[0], sources[1])  # fresh .part, not the vanished path
        self.assertEqual(sources[0].suffix, ".part")
        self.assertTrue(all(destination == self.target for destination in destinations))
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(sleep.call_args.args[0], app.DOWNLOAD_RETRY_DELAY)
        self.assertFalse(list(self.folder.glob("*.part")))
        self.assert_only_video_or_target(self.target)

    def test_winerror2_during_write_staging_is_also_retried_with_a_fresh_part(self):
        real_write = app._write_subtitle_temp
        staging_paths = []

        def vanish_then_write(temporary, data):
            staging_paths.append(Path(temporary))
            if len(staging_paths) == 1:
                Path(temporary).unlink()
                raise self.winerror2(temporary, self.target)
            real_write(temporary, data)

        with patch.object(app, "fetch", return_value=self.data), \
                patch.object(app, "_write_subtitle_temp", side_effect=vanish_then_write), \
                patch.object(app.time, "sleep") as sleep:
            saved = app.download(self.item, self.candidate)

        self.assertEqual(saved, self.target)
        self.assertEqual(self.target.read_bytes(), self.data)
        self.assertEqual(len(staging_paths), 2)
        self.assertNotEqual(staging_paths[0], staging_paths[1])
        self.assertEqual(sleep.call_count, 1)
        self.assertFalse(list(self.folder.glob("*.part")))
        self.assert_only_video_or_target(self.target)

    def test_persistent_winerror2_is_bounded_reported_and_leaves_no_srt_or_part(self):
        sources = []

        def always_vanish(source, destination):
            sources.append(Path(source))
            Path(source).unlink()
            raise self.winerror2(source, destination)

        with patch.object(app, "fetch", return_value=self.data) as fetch, \
                patch.object(app.os, "rename", side_effect=always_vanish), \
                patch.object(app.time, "sleep") as sleep:
            with self.assertRaises(OSError) as caught:
                app.download(self.item, self.candidate)

        self.assertIsInstance(caught.exception, FileNotFoundError)
        self.assertEqual(caught.exception.errno, errno.ENOENT)
        self.assertIn(f"写入字幕文件失败（已尝试 {app.DOWNLOAD_WRITE_ATTEMPTS} 次）", str(caught.exception))
        self.assertEqual(len(sources), app.DOWNLOAD_WRITE_ATTEMPTS)
        self.assertEqual(len(set(sources)), app.DOWNLOAD_WRITE_ATTEMPTS)  # never reuses stale temp
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.25, 0.5])
        self.assertFalse(self.target.exists())
        self.assertFalse(list(self.folder.glob("*.part")))
        self.assert_only_video_or_target()

    def test_transient_rename_error_does_not_overwrite_target_that_appeared(self):
        calls = []

        def racing_rename(source, destination):
            calls.append(Path(source))
            Path(source).unlink()
            Path(destination).write_bytes(b"another program's subtitle")
            raise self.winerror2(source, destination)

        with patch.object(app, "fetch", return_value=self.data) as fetch, \
                patch.object(app.os, "rename", side_effect=racing_rename), \
                patch.object(app.time, "sleep") as sleep:
            with self.assertRaises(FileExistsError):
                app.download(self.item, self.candidate)

        self.assertEqual(len(calls), 1)
        self.assertEqual(fetch.call_count, 1)
        self.assertFalse(sleep.called)  # no retry once a final target is present
        self.assertEqual(self.target.read_bytes(), b"another program's subtitle")
        self.assertFalse(list(self.folder.glob("*.part")))
        self.assert_only_video_or_target(self.target)

    def test_non_transient_rename_error_is_not_retried(self):
        def denied(source, destination):
            raise PermissionError(errno.EACCES, "拒绝访问", str(source))

        with patch.object(app, "fetch", return_value=self.data), \
                patch.object(app.os, "rename", side_effect=denied) as rename, \
                patch.object(app.time, "sleep") as sleep:
            with self.assertRaises(PermissionError):
                app.download(self.item, self.candidate)

        self.assertEqual(rename.call_count, 1)
        self.assertFalse(sleep.called)
        self.assertFalse(self.target.exists())
        self.assertFalse(list(self.folder.glob("*.part")))
        self.assert_only_video_or_target()


if __name__ == "__main__":
    unittest.main()
