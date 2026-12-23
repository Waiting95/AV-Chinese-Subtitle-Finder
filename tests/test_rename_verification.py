"""Targeted tests for 115-mount style delayed / unstable rename verification.

Only temporary files and injected probe sequences are used.  No write is
retried: each test asserts the number and order of actual rename calls.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import unittest
from unittest.mock import patch

import rename_plan as rp

try:
    from tests.test_rename_editor_core import _EngineCase, _srt_bytes, _video_bytes
except ModuleNotFoundError:
    from test_rename_editor_core import _EngineCase, _srt_bytes, _video_bytes


class _StepProbe(rp.DirectoryProbe):
    """A fresh DirectoryProbe that may override one round's listing/marks."""

    def __init__(self, listing=None, marks=None):
        super().__init__()
        self._listing = listing
        self._marks = {
            name.casefold(): mark for name, mark in (marks or {}).items()
        }

    def listing(self, directory):
        if self._listing is not None:
            value = self._listing(directory) if callable(self._listing) else self._listing
            if value is not None:
                return value
        return super().listing(directory)

    def mark(self, path, listing):
        real = super().mark(path, listing)
        override = self._marks.get(path.name.casefold())
        if override is None:
            return real
        return override(real) if callable(override) else override


class _StepFactory:
    def __init__(self, steps=()):
        self.steps = list(steps)
        self.calls = 0

    def __call__(self):
        step = self.steps[self.calls] if self.calls < len(self.steps) else None
        self.calls += 1
        if step is None:
            return _StepProbe()
        return _StepProbe(step.get("listing"), step.get("marks"))


class _Sleeps:
    def __init__(self):
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def _before_listing(directory: Path):
    return rp.DirectoryProbe().listing(directory)


def _both_listing(directory: Path, old_name: str):
    current = rp.DirectoryProbe().listing(directory)
    entries = list(current.entries) + [rp.FsEntry(old_name, True, False)]
    entries.sort(key=lambda item: (item.name.casefold(), item.name))
    return rp.DirListing(True, "", tuple(entries))


def _forged_mark(real: rp.FileMark, *, ino_delta=0, size_delta=0, mtime_delta=0,
                 dev_delta=0, ctime_delta=0):
    sig = list(real.signature)
    sig[0] += dev_delta
    sig[1] += ino_delta
    sig[2] += size_delta
    sig[3] += mtime_delta
    sig[4] += ctime_delta
    return replace(real, signature=tuple(sig), identity=tuple(sig[:4]))


def _stat_error_mark(real: rp.FileMark):
    return rp.FileMark(
        real.path, exists=True, is_file=True, actual_name=real.actual_name,
        variants=real.variants, error="[WinError 5] 模拟临时 stat 失败",
    )


def _files(work: Path) -> list[str]:
    return sorted(path.name for path in work.iterdir() if path.is_file())


def _phase_records(outcome, phase):
    return [r for r in outcome.verification_records if r.phase == phase]


class FastAndTransientVideoTests(_EngineCase):
    def manual_plan(self, work, *names):
        # These filenames are already canonical; reproduce the editor selection.
        plan = self.plan_for(
            work, names, versions=dict.fromkeys(names, "U-LTX"),
            checked=dict.fromkeys(names, True),
        )
        self.assertEqual(len(plan.freeze().tasks), len(names))
        return plan

    def test_local_fast_success_does_not_sleep_or_add_observations(self):
        scenarios = (
            ("no-srt", False, ["PPPD-406-U-LTX.mp4"]),
            ("with-srt", True, ["PPPD-406-U-LTX.mp4", "PPPD-406-U-LTX.srt"]),
        )
        for label, with_srt, expected_files in scenarios:
            with self.subTest(label=label):
                work = self.makedir("fast-" + label)
                video = self.video(work, "PPPD-406.mp4", "fast-" + label)
                srt = self.subtitle(work, "PPPD-406.srt", "fast-srt-" + label) if with_srt else None
                plan = self.manual_plan(work, "PPPD-406.mp4")
                sleeps = _Sleeps()
                calls = []
                real = rp.core._rename_no_overwrite

                def rename(src, dst):
                    calls.append((Path(src), Path(dst)))
                    return real(src, dst)

                factory = _StepFactory()
                with patch.object(rp.core, "_rename_no_overwrite", side_effect=rename):
                    report = rp.execute_frozen_plan(
                        plan.freeze(), probe_factory=factory, sleep=sleeps,
                        review_delays=(0.3, 0.8, 1.5),
                    )
                self.assertEqual(report.error, "")
                self.assertEqual(report.succeeded_videos, 1)
                self.assertEqual(report.succeeded_subtitles, 1 if with_srt else 0)
                self.assertEqual(report.manual_review, 0)
                self.assertEqual(report.failed, 0)
                self.assertEqual(sleeps.calls, [])
                self.assertEqual(calls, [(video, work / "PPPD-406-U-LTX.mp4")]
                                 + ([(srt, work / "PPPD-406-U-LTX.srt")] if with_srt else []))
                self.assertEqual(_files(work), expected_files)
                outcome = report.outcomes[0]
                self.assertEqual(outcome.video_observations, 1)
                self.assertEqual(outcome.video_delayed_rechecks, 0)
                self.assertEqual(len(_phase_records(outcome, rp.PHASE_VIDEO)), 1)
                if with_srt:
                    self.assertEqual(len(_phase_records(outcome, rp.PHASE_SUBTITLE)), 1)
                else:
                    self.assertEqual(outcome.subtitle_state, "none")
                    self.assertEqual(outcome.subtitle_note, "无同名字幕，无需联动")

    def test_pppd_no_srt_transient_visibility_and_stat_states_recover(self):
        # Each subcase reproduces a different 115/mount visibility lag.  The
        # final current-state read must be accepted without any second write.
        scenarios = (
            ("old-only-round1", "old", 1),
            ("both-round1", "both", 1),
            ("neither-round2", "neither", 2),
            ("stat-error-round3", "stat", 3),
        )
        for label, kind, anomaly_rounds in scenarios:
            with self.subTest(label=label):
                work = self.makedir("pppd-lag-" + label)
                video = self.video(work, "PPPD-406.mp4", "pppd-lag-" + label)
                plan = self.manual_plan(work, "PPPD-406.mp4")
                frozen = plan.freeze()
                target = work / "PPPD-406-U-LTX.mp4"
                old_listing = _before_listing(work)
                sleeps = _Sleeps()
                calls = []
                real = rp.core._rename_no_overwrite

                def rename(src, dst, real=real):
                    calls.append((Path(src), Path(dst)))
                    return real(src, dst)

                steps = [None]  # precheck uses a normal probe
                for round_index in range(anomaly_rounds):
                    if kind == "old":
                        steps.append({"listing": old_listing})
                    elif kind == "both":
                        steps.append({"listing": lambda d: _both_listing(d, "PPPD-406.mp4")})
                    elif kind == "neither":
                        steps.append({"listing": rp.DirListing(True, "", ())})
                    else:
                        steps.append({
                            "marks": {"PPPD-406-U-LTX.mp4": _stat_error_mark},
                        })
                factory = _StepFactory(steps)
                with patch.object(rp.core, "_rename_no_overwrite", side_effect=rename):
                    report = rp.execute_frozen_plan(
                        frozen, probe_factory=factory, sleep=sleeps,
                        review_delays=(0.3, 0.8, 1.5),
                    )
                self.assertEqual(report.error, "")
                self.assertEqual(report.succeeded_videos, 1)
                self.assertEqual(report.succeeded_subtitles, 0)
                self.assertEqual(report.failed, 0)
                self.assertEqual(report.manual_review, 0)
                self.assertEqual(calls, [(video, target)])
                self.assertEqual(_files(work), ["PPPD-406-U-LTX.mp4"])
                outcome = report.outcomes[0]
                self.assertEqual(outcome.outcome, rp.OUTCOME_SUCCESS)
                self.assertEqual(outcome.video_state, "target")
                self.assertEqual(outcome.subtitle_state, "none")
                self.assertEqual(outcome.subtitle_note, "无同名字幕，无需联动")
                self.assertEqual(outcome.video_observations, anomaly_rounds + 1)
                self.assertEqual(outcome.video_delayed_rechecks, anomaly_rounds)
                self.assertEqual(sleeps.calls, [0.3, 0.8, 1.5][:anomaly_rounds])
                self.assertEqual(
                    [r.round for r in _phase_records(outcome, rp.PHASE_VIDEO)],
                    list(range(1, anomaly_rounds + 2)),
                )

    def test_transient_identity_changes_then_recovers_are_success(self):
        for label, forge in (
            ("file-id", {"ino_delta": 17}),
            ("mtime", {"mtime_delta": 123456789}),
            ("size-and-id", {"ino_delta": 1, "size_delta": 4}),
        ):
            with self.subTest(label=label):
                work = self.makedir("id-recover-" + label)
                video = self.video(work, "PPPD-406.mp4", "id-recover-" + label)
                plan = self.manual_plan(work, "PPPD-406.mp4")
                target_name = "PPPD-406-U-LTX.mp4"
                steps = [None, {
                    "marks": {target_name: lambda real, f=forge: _forged_mark(real, **f)}
                }, {
                    "marks": {target_name: lambda real, f=forge: _forged_mark(real, **f)}
                }]
                sleeps = _Sleeps()
                calls = []
                real = rp.core._rename_no_overwrite

                def rename(src, dst):
                    calls.append((Path(src), Path(dst)))
                    return real(src, dst)

                with patch.object(rp.core, "_rename_no_overwrite", side_effect=rename):
                    report = rp.execute_frozen_plan(
                        plan.freeze(), probe_factory=_StepFactory(steps), sleep=sleeps,
                        review_delays=(0.3, 0.8, 1.5),
                    )
                outcome = report.outcomes[0]
                self.assertEqual(calls, [(video, work / target_name)])
                self.assertEqual(report.succeeded_videos, 1)
                self.assertEqual(report.manual_review, 0)
                self.assertEqual(outcome.video_observations, 3)
                self.assertEqual(outcome.video_delayed_rechecks, 2)
                self.assertEqual(sleeps.calls, [0.3, 0.8])
                self.assertEqual(outcome.video_state, "target")
                self.assertEqual(_files(work), [target_name])

    def test_silent_successful_call_with_only_old_name_is_uncertain_not_failed(self):
        work = self.makedir("silent-noop")
        video = self.video(work, "PPPD-406.mp4", "silent")
        plan = self.manual_plan(work, "PPPD-406.mp4")
        sleeps = _Sleeps()
        calls = []

        def silent(src, dst):
            calls.append((Path(src), Path(dst)))
            return None

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=silent):
            report = rp.execute_frozen_plan(
                plan.freeze(), probe_factory=_StepFactory([None, None, None, None, None]),
                sleep=sleeps, review_delays=(0.3, 0.8, 1.5),
            )
        outcome = report.outcomes[0]
        self.assertEqual(calls, [(video, work / "PPPD-406-U-LTX.mp4")])
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(report.failed, 0)
        self.assertEqual(report.manual_review, 1)
        self.assertEqual(outcome.outcome, rp.OUTCOME_MANUAL_REVIEW)
        self.assertEqual(outcome.video_state, "source")
        self.assertEqual(outcome.video_observations, 4)
        self.assertEqual(outcome.video_delayed_rechecks, 3)
        self.assertEqual(sleeps.calls, [0.3, 0.8, 1.5])
        self.assertIn("正常返回", outcome.rename_call)
        self.assertIn("只看到旧名", outcome.reason)
        self.assertIn("未重复改名", outcome.reason)
        self.assertIn("未重复改名", outcome.next_action)
        self.assertEqual(_files(work), ["PPPD-406.mp4"])

    def test_mount_video_only_stable_target(self):
        for index, delta in enumerate((0, 1)):
            work = self.makedir(f"mount-target-{index}")
            self.video(work, "PPPD-406.mp4", "persistent-id")
            plan = self.manual_plan(work, "PPPD-406.mp4")
            target = "PPPD-406-U-LTX.mp4"
            steps = [None] + [{"marks": {target: lambda real: _forged_mark(
                real, ino_delta=99, size_delta=delta)}}] * 4
            with patch.object(rp, "_is_115_volume", return_value=True):
                report = rp.execute_frozen_plan(plan.freeze(), probe_factory=_StepFactory(steps),
                    sleep=_Sleeps(), review_delays=(0.3, 0.8, 1.5))
            self.assertEqual(report.manual_review, delta)
            self.assertEqual(report.succeeded_videos, 1 - delta)
            if not delta:
                self.assertEqual(report.outcomes[0].video_state, "target")

    def test_persistent_file_id_mismatch_is_manual_with_precise_attributes(self):
        work = self.makedir("persistent-id")
        video = self.video(work, "PPPD-406.mp4", "persistent-id")
        plan = self.manual_plan(work, "PPPD-406.mp4")
        target_name = "PPPD-406-U-LTX.mp4"
        steps = [None] + [{
            "marks": {target_name: lambda real: _forged_mark(real, ino_delta=99)}
        }] * 4
        sleeps = _Sleeps()
        calls = []
        real = rp.core._rename_no_overwrite

        def rename(src, dst):
            calls.append((Path(src), Path(dst)))
            return real(src, dst)

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=rename):
            report = rp.execute_frozen_plan(
                plan.freeze(), probe_factory=_StepFactory(steps), sleep=sleeps,
                review_delays=(0.3, 0.8, 1.5),
            )
        outcome = report.outcomes[0]
        self.assertEqual(calls, [(video, work / target_name)])
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(report.failed, 0)
        self.assertEqual(report.manual_review, 1)
        self.assertEqual(outcome.outcome, rp.OUTCOME_MANUAL_REVIEW)
        self.assertEqual(outcome.video_state, "unknown")
        self.assertEqual(outcome.video_observations, 4)
        self.assertEqual(outcome.video_delayed_rechecks, 3)
        self.assertEqual(sleeps.calls, [0.3, 0.8, 1.5])
        self.assertEqual(outcome.video_visibility, "目标已出现，文件身份未确认")
        self.assertEqual(outcome.video_identity, "unconfirmed")
        self.assertIn("设备号一致", outcome.attribute_diff)
        self.assertIn("文件 ID 变化", outcome.attribute_diff)
        self.assertIn("大小一致", outcome.attribute_diff)
        self.assertIn("修改时间一致", outcome.attribute_diff)
        self.assertIn("文件身份未确认", outcome.reason)
        self.assertIn("未重复改名", outcome.next_action)
        self.assertIn("未回滚", outcome.next_action)
        text = rp.format_execution_report(report)
        self.assertIn("视频状态：目标已出现，文件身份未确认", text)
        self.assertIn("改名调用：正常返回", text)
        self.assertIn("复核情况：共 4 次，含 3 次延迟复核", text)
        self.assertIn("原视频：不存在", text)
        self.assertIn("目标视频：存在，唯一普通文件", text)
        self.assertIn("文件 ID 变化", text)
        self.assertIn("字幕状态：无同名字幕，无需联动", text)
        self.assertIn("后续动作：未重复改名，未回滚", text)
        self.assertEqual(_files(work), [target_name])
        self.assertFalse(video.exists())

    def test_persistent_size_difference_is_blocked_and_not_called_success(self):
        work = self.makedir("size-diff")
        self.video(work, "PPPD-406.mp4", "size-diff")
        plan = self.manual_plan(work, "PPPD-406.mp4")
        target_name = "PPPD-406-U-LTX.mp4"
        steps = [None] + [{
            "marks": {target_name: lambda real: _forged_mark(real, size_delta=8, ino_delta=5)}
        }] * 4
        sleeps = _Sleeps()
        with patch.object(rp.core, "_rename_no_overwrite", side_effect=rp.core._rename_no_overwrite):
            report = rp.execute_frozen_plan(
                plan.freeze(), probe_factory=_StepFactory(steps), sleep=sleeps,
                review_delays=(0.3, 0.8, 1.5),
            )
        outcome = report.outcomes[0]
        self.assertEqual(report.manual_review, 1)
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(outcome.video_observations, 4)
        self.assertEqual(outcome.video_visibility, "目标已出现，大小与预览不一致，文件身份未确认")
        self.assertIn("大小变化", outcome.attribute_diff)
        self.assertEqual(outcome.next_action, "未重复改名，未回滚。请刷新目录核对新文件；确认前不要重复执行。")

    def test_target_replaced_by_same_size_file_is_not_success(self):
        work = self.makedir("replaced-target")
        self.video(work, "PPPD-406.mp4", "replaced")
        plan = self.manual_plan(work, "PPPD-406.mp4")
        target = work / "PPPD-406-U-LTX.mp4"
        sleeps = _Sleeps()
        real = rp.core._rename_no_overwrite

        def replace_after_rename(src, dst):
            if Path(src) == work / "PPPD-406.mp4":
                real(src, dst)
                replacement = work / "replacement.tmp"
                replacement.write_bytes(b"X" * target.stat().st_size)
                replacement.replace(target)
                return None
            return real(src, dst)

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=replace_after_rename):
            report = rp.execute_frozen_plan(
                plan.freeze(), probe_factory=_StepFactory(), sleep=sleeps,
                review_delays=(0.3, 0.8, 1.5),
            )
        outcome = report.outcomes[0]
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(report.manual_review, 1)
        self.assertEqual(outcome.outcome, rp.OUTCOME_MANUAL_REVIEW)
        self.assertEqual(outcome.video_state, "unknown")
        self.assertEqual(outcome.video_visibility, "目标已出现，文件身份未确认")
        self.assertIn("大小一致", outcome.attribute_diff)
        self.assertTrue(any("文件 ID 变化" in part for part in outcome.attribute_diff))
        self.assertEqual(sleeps.calls, [0.3, 0.8, 1.5])

    def test_directory_offline_after_video_is_bounded_manual_and_pauses_directory(self):
        work = self.makedir("offline-after-video")
        first = self.video(work, "PPP-406.mp4", "offline-first")
        second = self.video(work, "QQQ-407.mp4", "offline-second")
        plan = self.manual_plan(work, "PPP-406.mp4", "QQQ-407.mp4")
        target = work / "PPP-406-U-LTX.mp4"
        calls = []
        sleeps = _Sleeps()
        fail = rp.DirListing(False, "模拟 115 目录暂时离线")
        factory = _StepFactory([None, {"listing": fail}, {"listing": fail},
                                {"listing": fail}, {"listing": fail}])
        real = rp.core._rename_no_overwrite

        def rename(src, dst):
            calls.append((Path(src), Path(dst)))
            return real(src, dst)

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=rename):
            report = rp.execute_frozen_plan(
                plan.freeze(), probe_factory=factory, sleep=sleeps,
                review_delays=(0.3, 0.8, 1.5),
            )
        first_outcome, second_outcome = report.outcomes
        self.assertEqual(calls, [(first, target)])
        self.assertEqual(first_outcome.outcome, rp.OUTCOME_MANUAL_REVIEW)
        self.assertTrue(first_outcome.directory_unavailable)
        self.assertEqual(first_outcome.video_state, "unknown")
        self.assertEqual(first_outcome.video_observations, 4)
        self.assertEqual(first_outcome.video_delayed_rechecks, 3)
        self.assertEqual(sleeps.calls, [0.3, 0.8, 1.5])
        self.assertEqual(second_outcome.outcome, rp.OUTCOME_PAUSED)
        self.assertIn("暂停", second_outcome.reason)
        self.assertEqual(report.manual_review, 1)
        self.assertTrue(second.is_file())
        self.assertFalse((work / "QQQ-407-U-LTX.mp4").exists())
        self.assertTrue(first.exists() is False)
        self.assertTrue(target.is_file())

    def test_permission_denied_is_confirmed_failure_without_delayed_rechecks(self):
        work = self.makedir("permission-fail")
        first = self.video(work, "PPP-406.mp4", "perm-first")
        second, _ = self.add_pair(work, "QQQ-407.mp4", "perm-second")
        plan = self.manual_plan(work, "PPP-406.mp4", "QQQ-407.mp4")
        calls = []
        sleeps = _Sleeps()
        real = rp.core._rename_no_overwrite

        def rename(src, dst):
            calls.append((Path(src), Path(dst)))
            if Path(src) == first:
                raise PermissionError(13, "模拟播放器占用")
            return real(src, dst)

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=rename):
            report = rp.execute_frozen_plan(
                plan.freeze(), probe_factory=_StepFactory(), sleep=sleeps,
                review_delays=(0.3, 0.8, 1.5),
            )
        first_outcome, second_outcome = report.outcomes
        self.assertEqual(first_outcome.outcome, rp.OUTCOME_FAILED_UNCHANGED)
        self.assertEqual(first_outcome.video_observations, 1)
        self.assertEqual(sleeps.calls, [])
        self.assertEqual(first_outcome.video_state, "source")
        self.assertIn("模拟播放器占用", first_outcome.reason)
        self.assertEqual(second_outcome.outcome, rp.OUTCOME_SUCCESS)
        self.assertEqual(calls[0], (first, work / "PPP-406-U-LTX.mp4"))
        self.assertEqual(calls[1], (second, work / "QQQ-407-U-LTX.mp4"))
        self.assertEqual(calls[2], (work / "QQQ-407.srt", work / "QQQ-407-U-LTX.srt"))
        self.assertEqual(report.failed, 1)
        self.assertEqual(report.succeeded_videos, 1)

    def test_old_source_name_reused_after_video_rename_never_links_or_rolls_back(self):
        work = self.makedir("old-reused")
        video, srt = self.add_pair(work, "PPP-406.mp4", "old-reused")
        plan = self.manual_plan(work, "PPP-406.mp4")
        target = work / "PPP-406-U-LTX.mp4"
        calls = []
        sleeps = _Sleeps()
        real = rp.core._rename_no_overwrite

        def rename(src, dst):
            calls.append((Path(src), Path(dst)))
            result = real(src, dst)
            if Path(src) == video:
                video.write_bytes(_video_bytes("foreign-reused-old-name"))
            return result

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=rename):
            report = rp.execute_frozen_plan(
                plan.freeze(), probe_factory=_StepFactory(), sleep=sleeps,
                review_delays=(0.3, 0.8, 1.5),
            )
        outcome = report.outcomes[0]
        self.assertEqual(calls, [(video, target)])
        self.assertEqual(outcome.outcome, rp.OUTCOME_MANUAL_REVIEW)
        self.assertEqual(outcome.video_state, "unknown")
        self.assertEqual(outcome.video_visibility, "旧名与新名同时存在")
        self.assertEqual(outcome.video_observations, 4)
        self.assertEqual(outcome.subtitle_state, "source")
        self.assertEqual(outcome.subtitle_moved, False)
        self.assertEqual(sleeps.calls, [0.3, 0.8, 1.5])
        self.assertFalse((work / "PPP-406-U-LTX.srt").exists())
        self.assertTrue(srt.is_file())
        self.assertTrue(target.is_file())
        self.assertEqual(video.read_bytes(), _video_bytes("foreign-reused-old-name"))
        self.assertIn("同时存在", outcome.reason)
        self.assertIn("未回滚", outcome.reason)


class SubtitleAndRollbackVerificationTests(_EngineCase):
    def test_video_delayed_then_success_still_links_subtitle_once(self):
        work = self.makedir("video-delay-link")
        video, srt = self.add_pair(work, "ABC-123-LTX.mp4", "video-delay")
        plan = self.plan_for(work, ["ABC-123-LTX.mp4"], sync_subtitles=True)
        target = work / "ABC-123-U-LTX.mp4"
        target_srt = work / "ABC-123-U-LTX.srt"
        old_listing = _before_listing(work)
        steps = [None, {"listing": old_listing}]
        sleeps = _Sleeps()
        calls = []
        real = rp.core._rename_no_overwrite

        def rename(src, dst):
            calls.append((Path(src), Path(dst)))
            return real(src, dst)

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=rename):
            report = rp.execute_frozen_plan(
                plan.freeze(), probe_factory=_StepFactory(steps), sleep=sleeps,
                review_delays=(0.3, 0.8, 1.5),
            )
        outcome = report.outcomes[0]
        self.assertEqual(calls, [(video, target), (srt, target_srt)])
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 1)
        self.assertEqual(report.manual_review, 0)
        self.assertTrue(outcome.subtitle_moved)
        self.assertEqual(outcome.video_state, "target")
        self.assertEqual(outcome.subtitle_state, "target")
        self.assertEqual(outcome.video_observations, 2)
        self.assertEqual(outcome.video_delayed_rechecks, 1)
        self.assertEqual(len(_phase_records(outcome, rp.PHASE_SUBTITLE)), 1)
        self.assertEqual(sleeps.calls, [0.3])
        self.assertEqual(_files(work), ["ABC-123-U-LTX.mp4", "ABC-123-U-LTX.srt"])
        self.assertEqual(target.read_bytes(), _video_bytes("video-delay"))
        self.assertEqual(target_srt.read_bytes(), _srt_bytes("video-delay-srt"))
        self.assertIn("只读复核 2 次", rp.format_execution_report(report))

    def test_persistent_video_identity_mismatch_never_writes_subtitle(self):
        work = self.makedir("video-id-link")
        video, srt = self.add_pair(work, "ABC-123-LTX.mp4", "video-id-link")
        plan = self.plan_for(work, ["ABC-123-LTX.mp4"], sync_subtitles=True)
        target_name = "ABC-123-U-LTX.mp4"
        steps = [None] + [{
            "marks": {target_name: lambda real: _forged_mark(real, ino_delta=7)}
        }] * 4
        sleeps = _Sleeps()
        calls = []
        real = rp.core._rename_no_overwrite

        def rename(src, dst):
            calls.append((Path(src), Path(dst)))
            return real(src, dst)

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=rename):
            report = rp.execute_frozen_plan(
                plan.freeze(), probe_factory=_StepFactory(steps), sleep=sleeps,
                review_delays=(0.3, 0.8, 1.5),
            )
        outcome = report.outcomes[0]
        self.assertEqual(calls, [(video, work / target_name)])
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(report.succeeded_subtitles, 0)
        self.assertEqual(report.manual_review, 1)
        self.assertEqual(outcome.outcome, rp.OUTCOME_MANUAL_REVIEW)
        self.assertFalse(outcome.subtitle_moved)
        self.assertEqual(outcome.subtitle_state, "source")
        self.assertEqual(outcome.video_observations, 4)
        self.assertEqual(sleeps.calls, [0.3, 0.8, 1.5])
        self.assertTrue(srt.is_file())
        self.assertFalse((work / "ABC-123-U-LTX.srt").exists())
        self.assertEqual(_files(work), ["ABC-123-LTX.srt", "ABC-123-U-LTX.mp4"])

    def test_subtitle_stale_snapshot_does_not_cause_early_rollback(self):
        work = self.makedir("stale-subtitle")
        video, srt = self.add_pair(work, "ABC-123-LTX.mp4", "stale-subtitle")
        plan = self.plan_for(work, ["ABC-123-LTX.mp4"], sync_subtitles=True)
        frozen = plan.freeze()
        target = work / "ABC-123-U-LTX.mp4"
        target_srt = work / "ABC-123-U-LTX.srt"
        expected_srt = frozen.tasks[0].expected_source_subtitle
        holder = {}
        calls = []
        sleeps = _Sleeps()
        real = rp.core._rename_no_overwrite

        def rename(src, dst):
            calls.append((Path(src), Path(dst)))
            if Path(src) == srt and "pre_sub" not in holder:
                holder["pre_sub"] = rp.DirectoryProbe().listing(work)
            return real(src, dst)

        def stale_subtitle_round(directory):
            return holder.get("pre_sub")

        # precheck; after-video (immediate success); first after-subtitle read
        # replays the old listing and old subtitle FileMark (still looks at the
        # source path with the expected identity); next read is current.
        steps = [
            None,
            None,
            {
                "listing": stale_subtitle_round,
                "marks": {srt.name: expected_srt},
            },
        ]
        with patch.object(rp.core, "_rename_no_overwrite", side_effect=rename):
            report = rp.execute_frozen_plan(
                frozen, probe_factory=_StepFactory(steps), sleep=sleeps,
                review_delays=(0.3, 0.8, 1.5),
            )
        outcome = report.outcomes[0]
        self.assertEqual(calls, [(video, target), (srt, target_srt)])
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 1)
        self.assertEqual(report.manual_review, 0)
        self.assertEqual(report.failed, 0)
        self.assertEqual(outcome.outcome, rp.OUTCOME_SUCCESS)
        self.assertTrue(outcome.subtitle_moved)
        self.assertEqual(len(_phase_records(outcome, rp.PHASE_SUBTITLE)), 2)
        self.assertEqual(sum(r.delayed for r in _phase_records(outcome, rp.PHASE_SUBTITLE)), 1)
        self.assertEqual(sleeps.calls, [0.3])
        self.assertEqual(_files(work), ["ABC-123-U-LTX.mp4", "ABC-123-U-LTX.srt"])
        self.assertEqual(target.read_bytes(), _video_bytes("stale-subtitle"))
        self.assertEqual(target_srt.read_bytes(), _srt_bytes("stale-subtitle-srt"))

    def test_subtitle_explicit_failure_is_rechecked_then_rolls_back_only_once(self):
        work = self.makedir("subtitle-fail-review")
        video, srt = self.add_pair(work, "ABC-123-LTX.mp4", "sub-title-fail")
        plan = self.plan_for(work, ["ABC-123-LTX.mp4"], sync_subtitles=True)
        target = work / "ABC-123-U-LTX.mp4"
        target_srt = work / "ABC-123-U-LTX.srt"
        calls = []
        sleeps = _Sleeps()
        real = rp.core._rename_no_overwrite

        def rename(src, dst):
            calls.append((Path(src), Path(dst)))
            if Path(src) == srt:
                raise PermissionError(13, "模拟字幕被占用")
            return real(src, dst)

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=rename):
            report = rp.execute_frozen_plan(
                plan.freeze(), probe_factory=_StepFactory(), sleep=sleeps,
                review_delays=(0.3, 0.8, 1.5),
            )
        outcome = report.outcomes[0]
        self.assertEqual(calls, [
            (video, target), (srt, target_srt), (target, video),
        ])
        self.assertEqual(report.outcome if False else outcome.outcome, rp.OUTCOME_FAILED_RESTORED)
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(report.succeeded_subtitles, 0)
        self.assertEqual(report.failed, 1)
        self.assertEqual(report.restored, 1)
        self.assertEqual(report.manual_review, 0)
        self.assertEqual(outcome.video_state, "source")
        self.assertEqual(outcome.subtitle_state, "source")
        self.assertEqual(len(_phase_records(outcome, rp.PHASE_SUBTITLE)), 4)
        self.assertEqual(sum(r.delayed for r in _phase_records(outcome, rp.PHASE_SUBTITLE)), 3)
        self.assertEqual(len(_phase_records(outcome, rp.PHASE_ROLLBACK)), 1)
        self.assertEqual(sleeps.calls, [0.3, 0.8, 1.5])
        self.assertEqual(_files(work), ["ABC-123-LTX.mp4", "ABC-123-LTX.srt"])
        self.assertIn("模拟字幕被占用", outcome.reason)
        self.assertIn("回滚", " | ".join(outcome.steps))

    def test_delayed_rollback_observation_succeeds_without_sleep_inside_success(self):
        work = self.makedir("rollback-delay")
        video, srt = self.add_pair(work, "ABC-123-LTX.mp4", "rollback-delay")
        plan = self.plan_for(work, ["ABC-123-LTX.mp4"], sync_subtitles=True)
        target = work / "ABC-123-U-LTX.mp4"
        target_srt = work / "ABC-123-U-LTX.srt"
        holder = {}
        calls = []
        sleeps = _Sleeps()
        real = rp.core._rename_no_overwrite

        def rename(src, dst):
            calls.append((Path(src), Path(dst)))
            if Path(src) == srt:
                raise PermissionError(13, "simulate subtitle lock")
            if Path(src) == target and "pre_rollback" not in holder:
                holder["pre_rollback"] = rp.DirectoryProbe().listing(work)
            return real(src, dst)

        def stale_rollback_round(directory):
            return holder.get("pre_rollback")

        # precheck; video immediate; 4 subtitle source rounds; rollback call;
        # then first rollback read is stale target-only, second is restored.
        steps = [None, None, None, None, None, None, {"listing": stale_rollback_round}]
        with patch.object(rp.core, "_rename_no_overwrite", side_effect=rename):
            report = rp.execute_frozen_plan(
                plan.freeze(), probe_factory=_StepFactory(steps), sleep=sleeps,
                review_delays=(0.3, 0.8, 1.5),
            )
        outcome = report.outcomes[0]
        self.assertEqual(calls, [(video, target), (srt, target_srt), (target, video)])
        self.assertEqual(outcome.outcome, rp.OUTCOME_FAILED_RESTORED)
        self.assertEqual(report.failed, 1)
        self.assertEqual(report.restored, 1)
        self.assertEqual(report.manual_review, 0)
        self.assertEqual(outcome.video_state, "source")
        rollback_records = _phase_records(outcome, rp.PHASE_ROLLBACK)
        self.assertEqual(len(rollback_records), 2)
        self.assertTrue(rollback_records[1].delayed)
        self.assertEqual(sleeps.calls, [0.3, 0.8, 1.5, 0.3])
        self.assertIn("回滚后核实：视频已恢复原路径", " | ".join(outcome.steps))
        self.assertEqual(_files(work), ["ABC-123-LTX.mp4", "ABC-123-LTX.srt"])

    def test_rollback_offline_after_write_reports_manual_and_never_retries_write(self):
        work = self.makedir("rollback-offline")
        video, srt = self.add_pair(work, "ABC-123-LTX.mp4", "rollback-offline")
        plan = self.plan_for(work, ["ABC-123-LTX.mp4"], sync_subtitles=True)
        target = work / "ABC-123-U-LTX.mp4"
        target_srt = work / "ABC-123-U-LTX.srt"
        holder = {"offline": False}
        calls = []
        sleeps = _Sleeps()
        real = rp.core._rename_no_overwrite

        def rename(src, dst):
            calls.append((Path(src), Path(dst)))
            if Path(src) == srt:
                raise PermissionError(13, "subtitle lock")
            result = real(src, dst)
            if Path(src) == target:
                holder["offline"] = True
            return result

        def listing(directory):
            if holder["offline"]:
                return rp.DirListing(False, "模拟回滚后目录失联")
            return None

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=rename):
            report = rp.execute_frozen_plan(
                plan.freeze(),
                probe_factory=lambda: _StepProbe(listing),
                sleep=sleeps, review_delays=(0.3, 0.8, 1.5),
            )
        outcome = report.outcomes[0]
        self.assertEqual(calls, [(video, target), (srt, target_srt), (target, video)])
        self.assertEqual(report.succeeded_videos, 0)
        self.assertEqual(report.failed, 0)
        self.assertEqual(report.manual_review, 1)
        self.assertEqual(outcome.outcome, rp.OUTCOME_MANUAL_REVIEW)
        self.assertTrue(outcome.directory_unavailable)
        self.assertEqual(outcome.video_state, "unknown")
        self.assertEqual(outcome.subtitle_state, "unknown")
        self.assertEqual(len(_phase_records(outcome, rp.PHASE_ROLLBACK)), 4)
        self.assertEqual(sleeps.calls, [0.3, 0.8, 1.5, 0.3, 0.8, 1.5])
        self.assertIn("回滚失败或无法核实", outcome.reason)
        self.assertIn("回滚仅尝试一次", outcome.next_action)
        # Actual last write happened before the simulated offline read.
        self.assertEqual(_files(work), ["ABC-123-LTX.mp4", "ABC-123-LTX.srt"])

    def test_only_case_changes_with_one_delayed_observation_become_success(self):
        work = self.makedir("case-delay")
        video = self.video(work, "abc-123-u.mp4", "case-delay")
        srt = self.subtitle(work, "abc-123-u.srt", "case-delay-srt")
        plan = self.plan_for(work, ["abc-123-u.mp4"], sync_subtitles=True)
        target = work / "ABC-123-U.mp4"
        target_srt = work / "ABC-123-U.srt"
        old_listing = _before_listing(work)
        sleeps = _Sleeps()
        calls = []
        real = rp.core._rename_no_overwrite

        def rename(src, dst):
            calls.append((Path(src), Path(dst)))
            return real(src, dst)

        steps = [None, {"listing": old_listing}]
        with patch.object(rp.core, "_rename_no_overwrite", side_effect=rename):
            report = rp.execute_frozen_plan(
                plan.freeze(), probe_factory=_StepFactory(steps), sleep=sleeps,
                review_delays=(0.3, 0.8, 1.5),
            )
        outcome = report.outcomes[0]
        self.assertEqual(calls, [(video, target), (srt, target_srt)])
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 1)
        self.assertEqual(report.manual_review, 0)
        self.assertEqual(outcome.video_observations, 2)
        self.assertEqual(sleeps.calls, [0.3])
        self.assertEqual(sorted(p.name for p in work.iterdir()), ["ABC-123-U.mp4", "ABC-123-U.srt"])
        self.assertEqual(target.read_bytes(), _video_bytes("case-delay"))
        self.assertEqual(target_srt.read_bytes(), _srt_bytes("case-delay-srt"))

    def test_link_off_delayed_video_success_keeps_srt_untouched(self):
        work = self.makedir("link-off-delay")
        video, srt = self.add_pair(work, "ABC-123-LTX.mp4", "link-off-delay")
        plan = self.plan_for(work, ["ABC-123-LTX.mp4"], sync_subtitles=False)
        self.assertFalse(plan.freeze().tasks[0].sync_subtitles)
        old_listing = _before_listing(work)
        sleeps = _Sleeps()
        calls = []
        real = rp.core._rename_no_overwrite

        def rename(src, dst):
            calls.append((Path(src), Path(dst)))
            return real(src, dst)

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=rename):
            report = rp.execute_frozen_plan(
                plan.freeze(),
                probe_factory=_StepFactory([None, {"listing": old_listing}]),
                sleep=sleeps, review_delays=(0.3, 0.8, 1.5),
            )
        outcome = report.outcomes[0]
        self.assertEqual(calls, [(video, work / "ABC-123-U-LTX.mp4")])
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 0)
        self.assertEqual(report.manual_review, 0)
        self.assertEqual(outcome.subtitle_state, "source")
        self.assertFalse(outcome.subtitle_moved)
        self.assertEqual(sleeps.calls, [0.3])
        self.assertTrue(srt.is_file())
        self.assertEqual(srt.read_bytes(), _srt_bytes("link-off-delay-srt"))

    def test_cancel_during_verification_finishes_group_then_stops_next(self):
        d1 = self.makedir("cancel-verify-d1")
        d2 = self.makedir("cancel-verify-d2")
        a, a_srt = self.add_pair(d1, "AAA-001-LTX.mp4", "cancel-verify-a")
        b, b_srt = self.add_pair(d2, "BBB-002-LTX.mp4", "cancel-verify-b")
        plan = self.plan_for(self.root, ["cancel-verify-d1/AAA-001-LTX.mp4",
                                         "cancel-verify-d2/BBB-002-LTX.mp4"])
        frozen = plan.freeze()
        a_target = d1 / "AAA-001-U-LTX.mp4"
        old_listing = _before_listing(d1)
        import threading
        stop = threading.Event()
        calls = []
        sleeps = _Sleeps()
        real = rp.core._rename_no_overwrite

        def rename(src, dst):
            calls.append((Path(src), Path(dst)))
            result = real(src, dst)
            if Path(src) == a:
                stop.set()
            return result

        steps = [None, {"listing": old_listing}]
        with patch.object(rp.core, "_rename_no_overwrite", side_effect=rename):
            report = rp.execute_frozen_plan(
                frozen, stop_event=stop,
                probe_factory=_StepFactory(steps), sleep=sleeps,
                review_delays=(0.3, 0.8, 1.5),
            )
        first, second = report.outcomes
        self.assertEqual(calls, [(a, a_target), (a_srt, d1 / "AAA-001-U-LTX.srt")])
        self.assertTrue(report.cancelled)
        self.assertEqual(report.succeeded_videos, 1)
        self.assertEqual(report.succeeded_subtitles, 1)
        self.assertEqual(first.outcome, rp.OUTCOME_SUCCESS)
        self.assertEqual(first.video_observations, 2)
        self.assertEqual(sleeps.calls, [0.3])
        self.assertEqual(second.outcome, rp.OUTCOME_CANCELLED)
        self.assertEqual(report.cancelled_not_run, 1)
        self.assertTrue(b.is_file() and b_srt.is_file())
        self.assertFalse((d2 / "BBB-002-U-LTX.mp4").exists())

    def test_target_srt_appears_after_confirmation_is_immediate_failure_no_wait(self):
        work = self.makedir("precheck-late-srt")
        video, srt = self.add_pair(work, "ABC-123-LTX.mp4", "precheck-late-srt")
        plan = self.plan_for(work, ["ABC-123-LTX.mp4"], sync_subtitles=True)
        foreign = self.subtitle(work, "ABC-123-U-LTX.srt", "foreign")
        sleeps = _Sleeps()
        calls = []
        real = rp.core._rename_no_overwrite

        def rename(src, dst):
            calls.append((Path(src), Path(dst)))
            return real(src, dst)

        with patch.object(rp.core, "_rename_no_overwrite", side_effect=rename):
            report = rp.execute_frozen_plan(
                plan.freeze(), probe_factory=_StepFactory(), sleep=sleeps,
                review_delays=(0.3, 0.8, 1.5),
            )
        outcome = report.outcomes[0]
        self.assertEqual(calls, [])
        self.assertEqual(sleeps.calls, [])
        self.assertEqual(outcome.outcome, rp.OUTCOME_FAILED_UNCHANGED)
        self.assertEqual(outcome.video_observations, 0)
        self.assertEqual(outcome.verification_records, ())
        self.assertIn("目标字幕", outcome.reason)
        self.assertEqual(foreign.read_bytes(), _srt_bytes("foreign"))


if __name__ == "__main__":
    unittest.main()
