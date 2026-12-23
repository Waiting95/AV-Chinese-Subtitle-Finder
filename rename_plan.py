"""Editable rename plan, same-name SRT linkage and conservative execution.

This module is deliberately independent from Qt.  The rename editor builds a
``RenamePlan`` off the UI thread from immutable snapshots, freezes the selected
rows into ``RenameTask`` objects, and the execution worker only follows those
confirmed targets.  It never recalculates a filename from the current UI.

Compatibility: the pre-existing ``subtitle_finder.rename_video`` /
``rename_videos`` entry points remain video-only.  Only the new plan executor
can move a same-name SRT, and only when the user explicitly confirmed the
linked plan.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import stat as stat_module
import threading
import time
from typing import Callable, Iterable, Mapping, Sequence

import subtitle_finder as core


VERSION_AUTO = None
VERSION_NONE = ""
VERSION_CHOICES: tuple[tuple[str | None, str], ...] = (
    (VERSION_AUTO, "自动识别"),
    (VERSION_NONE, "无后缀"),
    ("U", "U"),
    ("U-LTX", "U-LTX"),
    ("C", "C"),
    ("UC", "UC"),
    ("UC-LTX", "UC-LTX"),
)
VERSION_VALUES = frozenset(value for value, _label in VERSION_CHOICES if value is not None)

STATUS_AUTO = "auto"
STATUS_MANUAL = "manual"
STATUS_UNCHANGED = "unchanged"
STATUS_EXCLUDED = "excluded"
STATUS_CONFLICT = "conflict"
STATUS_BLOCKED = "blocked"
STATUS_LABELS = {
    STATUS_AUTO: "自动",
    STATUS_MANUAL: "手动",
    STATUS_UNCHANGED: "无需修改",
    STATUS_EXCLUDED: "已排除",
    STATUS_CONFLICT: "冲突",
    STATUS_BLOCKED: "不可处理",
}

SUBTITLE_NONE = "none"
SUBTITLE_SYNC = "sync"
SUBTITLE_KEEP = "keep"
SUBTITLE_BLOCKED = "blocked"

OUTCOME_SUCCESS = "success"
OUTCOME_FAILED_RESTORED = "failed_restored"
OUTCOME_FAILED_UNCHANGED = "failed_unchanged"
OUTCOME_MANUAL_REVIEW = "manual_review"
OUTCOME_CANCELLED = "cancelled"
OUTCOME_PAUSED = "paused_directory"

# Read-only verification after one committed write.  The first observation is
# immediate; only an incomplete/non-success observation enters this bounded
# delay sequence.  Total planned waiting is 2.6 seconds (0.3 + 0.8 + 1.5).
VERIFY_DELAYS: tuple[float, ...] = (0.3, 0.8, 1.5)
VERIFY_MAX_OBSERVATIONS = 4
PHASE_VIDEO = "video"
PHASE_SUBTITLE = "subtitle"
PHASE_ROLLBACK = "rollback"
_PHASE_LABELS = {PHASE_VIDEO: "视频", PHASE_SUBTITLE: "字幕", PHASE_ROLLBACK: "回滚"}


def path_key(path: str | os.PathLike[str]) -> str:
    """Windows full-path identity used for all duplicate/conflict grouping."""

    return os.path.normcase(os.path.abspath(os.path.normpath(os.fspath(path))))


def same_spelling(left: str | os.PathLike[str], right: str | os.PathLike[str]) -> bool:
    """Case-sensitive comparison of full path spellings (Windows Path == hides case)."""

    return os.path.normpath(os.path.abspath(os.fspath(left))) == os.path.normpath(
        os.path.abspath(os.fspath(right))
    )


def _same_file(left: Path, right: Path) -> bool:
    try:
        if path_key(left) == path_key(right):
            return True
        return os.path.samefile(left, right)
    except OSError:
        return False


def version_label(version: str | None) -> str:
    return "自动识别" if version is None else ("无后缀" if version == "" else version)


def has_chinese_version(version: str | None) -> bool:
    if not version:
        return False
    return any(token in {"C", "UC"} for token in version.split("-") if token)


@dataclass(frozen=True)
class ParsedOriginal:
    path: Path
    code: str | None
    auto_target: Path | None
    auto_version: str
    segment: str
    note: str
    ext: str
    has_chinese_marker: bool
    editable: bool
    ambiguous: bool
    problem: str


def _version_from_base(base: Path, code: str, note: str) -> str:
    # ``base`` may still contain a bracketed remark that was originally before
    # the numeric segment; split trailing remarks from the canonical result
    # instead of trusting the top-level ``note`` alone.
    stem, _base_note = core._split_trailing_notes(base.stem)
    if not stem.startswith(code):
        return ""
    return stem[len(code):].lstrip("-_")


def parse_original(path: str | os.PathLike[str]) -> ParsedOriginal:
    """Parse one original filename; never reads or writes the filesystem."""

    original = Path(path)
    extension = original.suffix
    empty = ParsedOriginal(
        original, None, None, "", "", "", extension, False, False, False,
        "未识别番号，无法可靠生成目标名",
    )
    if extension.lower() not in core.VIDEO_EXTS:
        return ParsedOriginal(
            original, None, None, "", "", "", extension, False, False, False,
            "不是支持的视频扩展名",
        )
    stem_without_note, note = core._split_trailing_notes(original.stem)
    code_match = core._code_match(stem_without_note)
    if code_match is None:
        return empty
    code = f"{code_match.group(1).upper()}-{code_match.group(2)}"
    segment, seg_start, seg_end, seg_problem = core._numeric_segment(
        stem_without_note, code_match
    )
    if seg_problem:
        return ParsedOriginal(
            original, code, None, "", "", note, extension, False, False, True,
            seg_problem + "，保留原名并要求人工核对",
        )
    base_stem = stem_without_note
    if segment:
        base_stem = stem_without_note[:seg_start] + stem_without_note[seg_end:]
    base_path = original.with_name(base_stem + note + extension)
    base_target = core.normalize_video_name(base_path)
    auto_target = core.normalize_video_name(original)
    if base_target is None or auto_target is None:
        return ParsedOriginal(
            original, code, None, "", segment, note, extension, False, False, True,
            "文件名结构无法可靠拆分，保留原名并要求人工核对",
        )
    auto_version = _version_from_base(base_target, code, note)
    raw_suffix = stem_without_note[code_match.end():]
    has_chinese = (
        has_chinese_version(auto_version)
        or core._chinese_marker(raw_suffix) is not None
    )
    return ParsedOriginal(
        original, code, auto_target, auto_version, segment, note, extension,
        has_chinese, True, False, "",
    )


def _target_from_parsed(parsed: ParsedOriginal, version: str | None) -> Path | None:
    if not parsed.editable or parsed.code is None or parsed.auto_target is None:
        return None
    if version is None:
        return parsed.auto_target
    if version not in VERSION_VALUES:
        raise ValueError(f"unsupported manual version: {version!r}")
    parts = [parsed.code]
    if version:
        parts.append(version)
    if parsed.segment:
        parts.append(parsed.segment)
    candidate = "-".join(parts) + parsed.note + parsed.ext
    try:
        return parsed.path.with_name(candidate)
    except (OSError, ValueError):
        return None


def build_target_for_version(path: str | os.PathLike[str], version: str | None) -> Path | None:
    """Compute a target from the original name for one manual version choice."""

    return _target_from_parsed(parse_original(path), version)


@dataclass(frozen=True)
class FsEntry:
    name: str
    is_file: bool
    is_dir: bool


@dataclass(frozen=True)
class DirListing:
    ok: bool
    error: str = ""
    entries: tuple[FsEntry, ...] = ()


class DirectoryProbe:
    """Per-pass directory listing cache, including errors (never treated absent)."""

    def __init__(self) -> None:
        self._cache: dict[str, DirListing] = {}

    def listing(self, directory: Path) -> DirListing:
        key = path_key(directory)
        if key in self._cache:
            return self._cache[key]
        try:
            with os.scandir(directory) as iterator:
                entries: list[FsEntry] = []
                for entry in iterator:
                    try:
                        is_file = entry.is_file()
                        is_dir = entry.is_dir()
                    except OSError:
                        is_file = False
                        is_dir = False
                    entries.append(FsEntry(entry.name, is_file, is_dir))
            entries.sort(key=lambda item: (item.name.casefold(), item.name))
            result = DirListing(True, "", tuple(entries))
        except OSError as exc:
            result = DirListing(False, str(exc.strerror or str(exc) or type(exc).__name__))
        self._cache[key] = result
        return result

    def mark(self, path: Path, listing: DirListing) -> "FileMark":
        """Read one path from a listing.  Test probes may provide scripted marks."""

        return _file_mark(path, listing)


@dataclass(frozen=True)
class FileMark:
    """Snapshot of one case-insensitive filename candidate and its metadata."""

    path: Path
    exists: bool = False
    is_file: bool = False
    is_dir: bool = False
    actual_name: str | None = None
    variants: tuple[str, ...] = ()
    signature: tuple[int, ...] | None = None
    identity: tuple[int, ...] | None = None
    error: str = ""


def _file_mark(path: Path, listing: DirListing) -> FileMark:
    if not listing.ok:
        return FileMark(path, error=listing.error)
    matches = [entry for entry in listing.entries if entry.name.casefold() == path.name.casefold()]
    variants = tuple(sorted(entry.name for entry in matches))
    if not matches:
        return FileMark(path)
    exact = [entry for entry in matches if entry.name == path.name]
    chosen = exact[0] if len(exact) == 1 else matches[0]
    actual = path.with_name(chosen.name)
    try:
        stat_result = os.stat(actual)
    except OSError as exc:
        return FileMark(
            actual, exists=True, is_file=chosen.is_file, is_dir=chosen.is_dir,
            actual_name=chosen.name, variants=variants,
            error=_exception_detail(exc),
        )
    is_file = stat_module.S_ISREG(stat_result.st_mode)
    is_dir = stat_module.S_ISDIR(stat_result.st_mode)
    signature = (
        int(stat_result.st_dev),
        int(stat_result.st_ino),
        int(stat_result.st_size),
        int(stat_result.st_mtime_ns),
        int(stat_result.st_ctime_ns),
    )
    return FileMark(
        actual, exists=True, is_file=is_file, is_dir=is_dir,
        actual_name=chosen.name, variants=variants, signature=signature,
        identity=signature[:4],
    )


def _subtitle_mark(video: Path, listing: DirListing) -> FileMark:
    return _file_mark(video.with_suffix(".srt"), listing)


def _video_siblings(
    listing: DirListing, parent: Path, stem: str, source: Path,
    also_exclude: Sequence[Path] = (),
) -> tuple[Path, ...]:
    found: list[Path] = []
    wanted = stem.casefold()
    excluded = (source, *also_exclude)
    for entry in listing.entries:
        if not entry.is_file:
            continue
        candidate = parent / entry.name
        try:
            if candidate.suffix.lower() not in core.VIDEO_EXTS:
                continue
            if candidate.stem.casefold() != wanted:
                continue
        except (TypeError, ValueError):
            continue
        if any(_same_file(candidate, path) for path in excluded):
            continue
        found.append(candidate)
    return tuple(sorted(found, key=lambda item: (item.name.casefold(), item.name)))


@dataclass(frozen=True)
class RowFacts:
    source_video: FileMark
    source_subtitle: FileMark
    target_video_variants: tuple[str, ...]
    target_video_alias: bool
    target_subtitle_variants: tuple[str, ...]
    target_subtitle_alias: bool


@dataclass
class RenameRow:
    key: str
    source_video: Path
    code: str | None
    original_name: str
    auto_target: Path | None
    auto_version: str
    target_video: Path | None
    manual_version: str | None
    checked: bool = False
    excluded_by_user: bool = False
    editable: bool = False
    original_has_chinese: bool = False
    removes_chinese: bool = False
    segment: str = ""
    note: str = ""
    source_subtitle: Path | None = None
    target_subtitle: Path | None = None
    subtitle_state: str = "missing"  # found | missing | ambiguous | invalid | inaccessible
    subtitle_action: str = SUBTITLE_NONE
    syncs_subtitle: bool = False
    would_execute: bool = False
    conflict_messages: tuple[str, ...] = ()
    blocked_messages: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    fatal_conflict: bool = False
    plan_conflict: bool = False
    status_key: str = STATUS_BLOCKED
    status_text: str = ""
    status_icon: str = "helpCircle"
    status_tone: str = "muted"
    detail: str = ""
    facts: RowFacts | None = field(default=None, repr=False, compare=False)

    @property
    def video(self) -> Path:
        """Compatibility name used by older preview tests/inspectors."""

        return self.source_video

    @property
    def normalized(self) -> Path | None:
        return self.target_video

    @property
    def auto_video(self) -> Path | None:
        return self.auto_target

    @property
    def target_name(self) -> str:
        return self.target_video.name if self.target_video is not None else "—"


@dataclass(frozen=True)
class PlanItem:
    key: str
    path: Path


@dataclass(frozen=True)
class PlanRequest:
    """Immutable snapshot sent to the background planner."""

    items: tuple[PlanItem, ...]
    versions: Mapping[str, str | None] = field(default_factory=dict)
    checked: Mapping[str, bool] = field(default_factory=dict)
    excluded: Mapping[str, bool] = field(default_factory=dict)
    all_source_keys: frozenset[str] = frozenset()
    sync_subtitles: bool = True


def _add_message(row: RenameRow, message: str, *, conflict: bool = True) -> None:
    if conflict:
        if message not in row.conflict_messages:
            row.conflict_messages = (*row.conflict_messages, message)
    else:
        if message not in row.blocked_messages:
            row.blocked_messages = (*row.blocked_messages, message)


def _analyze_row(
    key: str,
    source: Path,
    request: PlanRequest,
    all_source_keys: set[str],
    sync_enabled: bool,
    probe: DirectoryProbe,
) -> RenameRow:
    parsed = parse_original(source)
    manual = request.versions.get(key, None)
    if manual is not None and manual not in VERSION_VALUES:
        manual = None
    target = _target_from_parsed(parsed, manual) if parsed.editable else None
    row = RenameRow(
        key=key,
        source_video=source,
        code=parsed.code,
        original_name=source.name,
        auto_target=parsed.auto_target,
        auto_version=parsed.auto_version,
        target_video=target,
        manual_version=manual,
        editable=parsed.editable,
        original_has_chinese=parsed.has_chinese_marker,
        segment=parsed.segment,
        note=parsed.note,
    )
    if not parsed.editable:
        _add_message(
            row,
            parsed.problem or "未识别番号，无法可靠生成目标名",
            conflict=False,
        )
        return row
    if target is None:
        _add_message(row, "无法生成目标路径，保留原名并要求人工核对", conflict=False)
        return row
    effective_version = manual if manual is not None else parsed.auto_version
    row.removes_chinese = (
        manual is not None
        and parsed.has_chinese_marker
        and not has_chinese_version(effective_version)
    )
    if row.removes_chinese:
        row.warnings = (
            "手动移除了 C/UC 中文标记；目标视频将不再被识别为自带中文字幕，字幕归属可能改变，请核对。",
        )
    if same_spelling(target, source):
        return row

    row.target_subtitle = target.with_suffix(".srt")
    listing = probe.listing(source.parent)
    if not listing.ok:
        row.subtitle_state = "inaccessible"
        _add_message(row, f"无法访问视频所在目录：{listing.error}", conflict=False)
        return row

    source_mark = _file_mark(source, listing)
    if len(source_mark.variants) > 1:
        _add_message(row, "原视频存在多个大小写变体，无法确定操作对象", conflict=False)
    if source_mark.error:
        _add_message(row, f"无法读取源视频信息：{source_mark.error}", conflict=False)
    elif not source_mark.exists:
        _add_message(row, "源视频已不存在", conflict=False)
    elif not source_mark.is_file:
        _add_message(row, "源路径不是普通文件", conflict=False)
    if row.blocked_messages:
        return row

    source_key = path_key(source)
    target_key = path_key(target)
    target_mark = _file_mark(target, listing)
    target_alias = False
    if len(target_mark.variants) > 1:
        _add_message(row, "目标视频存在多个大小写变体，无法确定")
    elif target_mark.exists:
        if all(_same_file(source, target.parent / name) for name in target_mark.variants):
            target_alias = True
        else:
            _add_message(row, "目标视频已存在，不能覆盖")
    if target_key != source_key and target_key in all_source_keys:
        row.fatal_conflict = True
        _add_message(row, "目标当前是其他视频的源文件，不支持链式交换")
    if row.conflict_messages:
        row.fatal_conflict = True

    # Same-directory same-main-name subtitles only: never fuzzy, never language
    # suffixes, never another directory.
    source_srt_mark = _subtitle_mark(source, listing)
    if len(source_srt_mark.variants) > 1:
        row.subtitle_state = "ambiguous"
        row.fatal_conflict = True
        _add_message(row, "原同名字幕存在多个大小写变体，无法确定联动对象")
    elif source_srt_mark.exists:
        if source_srt_mark.error or not source_srt_mark.is_file:
            row.subtitle_state = "invalid"
            row.fatal_conflict = True
            _add_message(row, "原同名字幕路径被非文件占用或无法读取")
        else:
            row.subtitle_state = "found"
            row.source_subtitle = source_srt_mark.path
    else:
        row.subtitle_state = "missing"

    target_srt_mark = _subtitle_mark(target, listing)
    target_srt_alias = False
    if len(target_srt_mark.variants) > 1:
        row.fatal_conflict = True
        _add_message(row, "目标字幕存在多个大小写变体，无法确定")
    elif target_srt_mark.exists:
        if (
            row.subtitle_state == "found"
            and source_srt_mark.identity is not None
            and target_srt_mark.identity == source_srt_mark.identity
            and _same_file(target_srt_mark.path, source_srt_mark.path)
        ):
            target_srt_alias = True
        else:
            row.fatal_conflict = True
            _add_message(row, "目标字幕已存在，避免覆盖或误关联")

    source_siblings = _video_siblings(listing, source.parent, source.stem, source)
    target_siblings = _video_siblings(listing, target.parent, target.stem, source)
    if row.subtitle_state == "found" and source_siblings:
        if sync_enabled:
            row.fatal_conflict = True
            _add_message(row, "同目录其他同名视频也使用这份源字幕，无法确定归属（可关闭同步后仅改视频）")
        else:
            row.warnings = (
                *row.warnings,
                "同目录其他同名视频也使用这份源字幕；本次不同步字幕，改名后请核对。",
            )
    if target_siblings:
        if sync_enabled and row.subtitle_state == "found":
            row.fatal_conflict = True
            _add_message(row, "目标主文件名与同目录其他视频相同，无法安全联动（可关闭同步后仅改视频）")
        else:
            names = "、".join(item.name for item in target_siblings[:3])
            row.warnings = (
                *row.warnings,
                f"目标主文件名与同目录其他视频相同（{names}）；请核对字幕归属。",
            )

    row.facts = RowFacts(
        source_video=source_mark,
        source_subtitle=source_srt_mark,
        target_video_variants=target_mark.variants,
        target_video_alias=target_alias,
        target_subtitle_variants=target_srt_mark.variants,
        target_subtitle_alias=target_srt_alias,
    )
    return row


def _apply_plan_conflicts(rows: list[RenameRow], sync_enabled: bool) -> None:
    candidates = [
        row for row in rows
        if row.checked and row.target_video is not None
        and not same_spelling(row.target_video, row.source_video)
    ]

    def add(row: RenameRow, message: str) -> None:
        row.plan_conflict = True
        if message not in row.conflict_messages:
            row.conflict_messages = (*row.conflict_messages, message)

    by_target: dict[str, list[RenameRow]] = {}
    for row in candidates:
        by_target.setdefault(path_key(row.target_video), []).append(row)
    for group in by_target.values():
        if len(group) > 1:
            for row in group:
                add(row, "多个已勾选项目指向同一目标视频")

    by_stem: dict[tuple[str, str], list[RenameRow]] = {}
    for row in candidates:
        stem_key = (path_key(row.target_video.parent), row.target_video.stem.casefold())
        by_stem.setdefault(stem_key, []).append(row)
    for group in by_stem.values():
        if len(group) > 1 and len({path_key(row.target_video) for row in group}) > 1:
            for row in group:
                add(row, "多个已勾选项目将使用同一目标主文件名（字幕归属有歧义）")

    if sync_enabled:
        by_subtitle: dict[str, list[RenameRow]] = {}
        for row in candidates:
            if row.target_subtitle is None:
                continue
            by_subtitle.setdefault(path_key(row.target_subtitle), []).append(row)
        for group in by_subtitle.values():
            if len(group) > 1 and len({path_key(row.target_video) for row in group}) > 1:
                for row in group:
                    add(row, "多个已勾选项目将共用同一目标字幕")


def _finalize_row(row: RenameRow, sync_enabled: bool) -> None:
    blocked = bool(row.blocked_messages)
    conflicted = bool(row.conflict_messages)
    row.would_execute = bool(
        row.checked
        and row.editable
        and row.target_video is not None
        and not same_spelling(row.target_video, row.source_video)
        and not blocked
        and not conflicted
    )
    if row.subtitle_state == "found":
        if not sync_enabled:
            row.subtitle_action = SUBTITLE_KEEP
        elif blocked or conflicted:
            row.subtitle_action = SUBTITLE_BLOCKED
        elif row.would_execute:
            row.subtitle_action = SUBTITLE_SYNC
        else:
            row.subtitle_action = SUBTITLE_KEEP
    else:
        row.subtitle_action = SUBTITLE_NONE
    row.syncs_subtitle = row.would_execute and row.subtitle_action == SUBTITLE_SYNC

    if blocked:
        row.status_key = STATUS_BLOCKED
        blocked_text = row.blocked_messages[0]
        if "未识别番号" in blocked_text:
            blocked_text = "未识别番号"
        elif "无法可靠拆分" in blocked_text or "保留原名" in blocked_text:
            blocked_text = "分段无法可靠拆分"
        elif "已不存在" in blocked_text:
            blocked_text = "源视频不存在"
        elif "无法访问" in blocked_text:
            blocked_text = "目录不可访问"
        elif "无法读取" in blocked_text or "不可读取" in blocked_text:
            blocked_text = "无法读取源视频"
        elif "不是普通文件" in blocked_text:
            blocked_text = "源路径不是普通文件"
        row.status_text = "不可处理：" + blocked_text
        row.status_icon = "helpCircle"
        row.status_tone = "warning"
    elif conflicted:
        row.status_key = STATUS_CONFLICT
        preferred = next(
            (
                message for message in row.conflict_messages
                if "源文件" in message or "链式" in message
            ),
            row.conflict_messages[0],
        )
        short_conflict = preferred
        for fragment, short in (
            ("其他视频的源文件", "目标是其他视频源文件"),
            ("目标视频已存在", "目标视频已存在"),
            ("目标字幕已存在", "目标字幕已存在"),
            ("目标字幕存在多个大小写变体", "目标字幕大小写变体有歧义"),
            ("目标视频存在多个大小写变体", "目标视频大小写变体有歧义"),
            ("同目录其他同名视频也使用", "源字幕被同主名视频共享"),
            ("目标主文件名与同目录其他视频相同", "目标主文件名与同目录视频相同"),
            ("指向同一目标视频", "多个项目指向同一目标视频"),
            ("共用同一目标字幕", "多个项目共用同一目标字幕"),
            ("同一目标主文件名", "多个项目目标主文件名相同"),
            ("原同名字幕存在多个大小写变体", "源字幕大小写变体有歧义"),
        ):
            if fragment in preferred:
                short_conflict = short
                break
        row.status_text = "冲突：" + short_conflict
        row.status_icon = "alertTriangle"
        row.status_tone = "warning"
    elif row.target_video is not None and same_spelling(row.target_video, row.source_video):
        row.status_key = STATUS_UNCHANGED
        row.status_text = "无需修改"
        row.status_icon = "check"
        row.status_tone = "muted"
    elif row.target_video is None:
        row.status_key = STATUS_BLOCKED
        row.status_text = "不可处理：无法生成安全目标"
        row.status_icon = "helpCircle"
        row.status_tone = "warning"
    elif not row.checked:
        row.status_key = STATUS_EXCLUDED
        row.status_text = "已排除"
        row.status_icon = "minusCircle"
        row.status_tone = "muted"
    elif row.manual_version is not None:
        row.status_key = STATUS_MANUAL
        if row.removes_chinese:
            row.status_text = "手动 · 已移除中文标记"
            row.status_icon = "alertTriangle"
            row.status_tone = "warning"
        else:
            row.status_text = f"手动 · 自动 {version_label(row.auto_version)}"
            row.status_icon = "pencil"
            row.status_tone = "accent"
    else:
        row.status_key = STATUS_AUTO
        row.status_text = "自动"
        row.status_icon = "pencil"
        row.status_tone = "accent"

    lines = [
        f"原始文件：{row.source_video}",
        f"自动建议：{row.auto_target if row.auto_target is not None else '—'}",
        f"当前选择：{version_label(row.manual_version)}",
        f"最终目标：{row.target_video if row.target_video is not None else '—'}",
        f"状态：{row.status_text}",
    ]
    if row.manual_version is not None:
        lines.append(f"自动建议对照：{row.auto_target if row.auto_target is not None else '—'}")
    if row.source_subtitle is not None:
        lines.append(f"原同名字幕：{row.source_subtitle}")
        lines.append(f"目标字幕：{row.target_subtitle}")
    elif row.subtitle_state == "missing":
        lines.append("同名字幕：未找到，仅处理视频")
    if row.conflict_messages:
        lines.append("冲突：")
        lines.extend("  · " + message for message in row.conflict_messages)
    if row.blocked_messages:
        lines.append("不可处理：")
        lines.extend("  · " + message for message in row.blocked_messages)
    if row.warnings:
        lines.append("提醒：")
        lines.extend("  · " + warning for warning in row.warnings)
    row.detail = "\n".join(lines)


@dataclass(frozen=True)
class RenameTask:
    key: str
    source_video: Path
    target_video: Path
    source_subtitle: Path | None
    target_subtitle: Path | None
    sync_subtitles: bool
    expected_source_video: FileMark
    expected_source_subtitle: FileMark
    expected_target_video_variants: tuple[str, ...]
    expected_target_video_alias: bool
    expected_target_subtitle_variants: tuple[str, ...]
    expected_target_subtitle_alias: bool
    removes_chinese: bool = False

    @property
    def source_name(self) -> str:
        return self.source_video.name


@dataclass(frozen=True)
class FrozenRenamePlan:
    """The exact user-confirmed task snapshot handed to RenameWorker."""

    tasks: tuple[RenameTask, ...]
    sync_enabled: bool
    total_in_scope: int
    will_rename: int
    sync_subtitles: int
    conflict_skipped: int
    blocked_skipped: int
    excluded_skipped: int
    manual_count: int

    @property
    def source_keys(self) -> frozenset[str]:
        return frozenset(path_key(task.source_video) for task in self.tasks)


@dataclass(frozen=True)
class RenamePlan:
    rows: tuple[RenameRow, ...]
    sync_enabled: bool
    will_rename: int
    sync_subtitles: int
    manual_count: int
    conflict_count: int
    excluded_count: int
    blocked_count: int
    unchanged_count: int
    unsynced_affected: int

    def freeze(self) -> FrozenRenamePlan:
        tasks: list[RenameTask] = []
        for row in self.rows:
            if not row.would_execute or row.facts is None or row.target_video is None:
                continue
            tasks.append(
                RenameTask(
                    key=row.key,
                    source_video=row.source_video,
                    target_video=row.target_video,
                    source_subtitle=row.source_subtitle,
                    target_subtitle=row.target_subtitle,
                    sync_subtitles=row.syncs_subtitle,
                    expected_source_video=row.facts.source_video,
                    expected_source_subtitle=row.facts.source_subtitle,
                    expected_target_video_variants=row.facts.target_video_variants,
                    expected_target_video_alias=row.facts.target_video_alias,
                    expected_target_subtitle_variants=row.facts.target_subtitle_variants,
                    expected_target_subtitle_alias=row.facts.target_subtitle_alias,
                    removes_chinese=row.removes_chinese,
                )
            )
        return FrozenRenamePlan(
            tasks=tuple(tasks),
            sync_enabled=self.sync_enabled,
            total_in_scope=len(self.rows),
            will_rename=len(tasks),
            sync_subtitles=sum(task.sync_subtitles for task in tasks),
            conflict_skipped=self.conflict_count,
            blocked_skipped=self.blocked_count,
            excluded_skipped=self.excluded_count,
            manual_count=self.manual_count,
        )


def build_rename_plan(
    request: PlanRequest,
    probe: DirectoryProbe | None = None,
) -> RenamePlan:
    """Build one full preview.  All disk reads happen in this call."""

    probe = probe if probe is not None else DirectoryProbe()
    sync_enabled = bool(request.sync_subtitles)
    all_source_keys = set(request.all_source_keys)
    for item in request.items:
        all_source_keys.add(path_key(item.path))

    rows: list[RenameRow] = []
    seen: set[str] = set()
    for item in request.items:
        key = item.key or path_key(item.path)
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            _analyze_row(
                key, Path(item.path), request, all_source_keys, sync_enabled, probe
            )
        )

    for row in rows:
        if not row.editable:
            row.checked = False
            row.excluded_by_user = False
            continue
        excluded_state = bool(request.excluded.get(row.key, False))
        default_checked = bool(
            row.manual_version is None
            and row.target_video is not None
            and not same_spelling(row.target_video, row.source_video)
            and not row.fatal_conflict
            and not row.blocked_messages
        )
        # An explicit exclusion always wins, including when a caller omits the
        # checked map.  Otherwise the dialog's first manual edit may auto-check
        # it later through its own state, never through a silent plan default.
        row.checked = (
            False if excluded_state
            else bool(request.checked.get(row.key, default_checked))
        )
        row.excluded_by_user = excluded_state

    _apply_plan_conflicts(rows, sync_enabled)
    for row in rows:
        _finalize_row(row, sync_enabled)

    will_rename = sum(row.would_execute for row in rows)
    sync_subtitles = sum(row.syncs_subtitle for row in rows)
    unsynced_affected = 0
    if not sync_enabled:
        unsynced_affected = sum(
            1 for row in rows
            if row.would_execute and row.source_subtitle is not None
        )
    return RenamePlan(
        rows=tuple(rows),
        sync_enabled=sync_enabled,
        will_rename=will_rename,
        sync_subtitles=sync_subtitles,
        manual_count=sum(
            1 for row in rows
            if row.editable and row.manual_version is not None
            and row.target_video is not None
            and not same_spelling(row.target_video, row.source_video)
        ),
        conflict_count=sum(row.status_key == STATUS_CONFLICT for row in rows),
        excluded_count=sum(row.status_key == STATUS_EXCLUDED for row in rows),
        blocked_count=sum(row.status_key == STATUS_BLOCKED for row in rows),
        unchanged_count=sum(row.status_key == STATUS_UNCHANGED for row in rows),
        unsynced_affected=unsynced_affected,
    )


def freeze_legacy_items(items: Sequence[object], *, sync_subtitles: bool = False) -> FrozenRenamePlan:
    """Compatibility bridge for the old ``_start_rename([Item])`` test/caller.

    It still produces a frozen plan and runs through the new executor.  As the
    old callers promised, the bridge keeps subtitle linkage off by default.
    """

    active = [item for item in items if getattr(item, "video", None) is not None]
    plan_items = tuple(PlanItem(path_key(item.video), Path(item.video)) for item in active)
    request = PlanRequest(
        items=plan_items,
        all_source_keys=frozenset(path_key(item.video) for item in active),
        sync_subtitles=bool(sync_subtitles),
    )
    return build_rename_plan(request).freeze()


# ---------------------------------------------------------------------------
# Execution: frozen targets only, no-clobber rename, verification and rollback
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VerificationRecord:
    """One read-only observation in a video, subtitle or rollback review."""

    phase: str
    round: int
    delayed: bool
    wait_seconds: float
    listing_ok: bool
    summary: str
    error: str = ""


@dataclass(frozen=True)
class VideoEvidence:
    """Path visibility and identity evidence from one same-round observation."""

    listing_ok: bool = True
    error: str = ""
    same_key: bool = False
    source_visible: bool | None = None
    target_visible: bool | None = None
    source_variants: tuple[str, ...] = ()
    target_variants: tuple[str, ...] = ()
    source_is_file: bool | None = None
    target_is_file: bool | None = None
    source_error: str = ""
    target_error: str = ""
    source_identity_match: bool | None = None
    target_identity_match: bool | None = None
    source_identity_confirmed: bool = False
    target_identity_confirmed: bool = False
    target_size: int | None = None
    expected_size: int | None = None
    path_state: str = "unknown"  # source_only | target_only | both | neither | ambiguous | other_name | unavailable


@dataclass
class RenameOutcome:
    key: str
    source_video: Path
    target_video: Path
    source_subtitle: Path | None
    target_subtitle: Path | None
    sync_planned: bool
    outcome: str
    video_state: str = "unknown"  # source | target | unknown
    subtitle_state: str = "unknown"  # source | target | none | unknown
    steps: tuple[str, ...] = ()
    reason: str = ""
    subtitle_moved: bool = False
    directory_unavailable: bool = False
    # Bounded verification diagnostics (all local; no persisted paths/logs).
    verification_records: tuple[VerificationRecord, ...] = ()
    video_observations: int = 0
    video_delayed_rechecks: int = 0
    rename_call: str = ""
    video_evidence: VideoEvidence | None = None
    video_visibility: str = ""
    video_identity: str = ""
    attribute_diff: tuple[str, ...] = ()
    subtitle_note: str = ""
    next_action: str = ""


@dataclass
class RenameExecutionReport:
    frozen: FrozenRenamePlan
    outcomes: list[RenameOutcome]
    cancelled: bool = False
    error: str = ""

    @property
    def succeeded_videos(self) -> int:
        return sum(item.outcome == OUTCOME_SUCCESS for item in self.outcomes)

    @property
    def succeeded_subtitles(self) -> int:
        return sum(
            item.outcome == OUTCOME_SUCCESS and item.subtitle_moved
            for item in self.outcomes
        )

    @property
    def failed(self) -> int:
        return sum(
            item.outcome in (OUTCOME_FAILED_UNCHANGED, OUTCOME_FAILED_RESTORED, OUTCOME_PAUSED)
            for item in self.outcomes
        )

    @property
    def restored(self) -> int:
        return sum(item.outcome == OUTCOME_FAILED_RESTORED for item in self.outcomes)

    @property
    def manual_review(self) -> int:
        return sum(item.outcome == OUTCOME_MANUAL_REVIEW for item in self.outcomes)

    @property
    def paused(self) -> int:
        return sum(item.outcome == OUTCOME_PAUSED for item in self.outcomes)

    @property
    def cancelled_not_run(self) -> int:
        return sum(item.outcome == OUTCOME_CANCELLED for item in self.outcomes)

    @property
    def conflict_skipped(self) -> int:
        return self.frozen.conflict_skipped

    @property
    def blocked_skipped(self) -> int:
        return self.frozen.blocked_skipped

    @property
    def excluded_skipped(self) -> int:
        return self.frozen.excluded_skipped

    @property
    def first_reason(self) -> str:
        for outcome in self.outcomes:
            if outcome.outcome not in (OUTCOME_SUCCESS, OUTCOME_CANCELLED) and outcome.reason:
                return outcome.reason
        return ""

    @property
    def has_problems(self) -> bool:
        return bool(self.error or self.failed or self.manual_review)


@dataclass(frozen=True)
class _Observation:
    source_listing: DirListing
    target_listing: DirListing
    source_video: FileMark
    target_video: FileMark
    source_subtitle: FileMark
    target_subtitle: FileMark

    @property
    def listings_ok(self) -> bool:
        return self.source_listing.ok and self.target_listing.ok


def _observe(task: RenameTask, probe: DirectoryProbe) -> _Observation:
    source_listing = probe.listing(task.source_video.parent)
    target_listing = (source_listing if task.target_video.parent == task.source_video.parent
                      else probe.listing(task.target_video.parent))
    source_srt_path = (
        task.source_subtitle if task.source_subtitle is not None
        else task.source_video.with_suffix(".srt")
    )
    target_srt_path = (
        task.target_subtitle if task.target_subtitle is not None
        else task.target_video.with_suffix(".srt")
    )
    return _Observation(
        source_listing=source_listing,
        target_listing=target_listing,
        source_video=probe.mark(task.source_video, source_listing),
        target_video=probe.mark(task.target_video, target_listing),
        source_subtitle=probe.mark(source_srt_path, source_listing),
        target_subtitle=probe.mark(target_srt_path, target_listing),
    )


def _video_presence(obs: _Observation, task: RenameTask) -> tuple[bool, bool]:
    """(source_is_still_our_file, target_is_our_moved_file)."""

    expected_identity = task.expected_source_video.identity
    if expected_identity is None or not obs.listings_ok:
        return False, False
    source = obs.source_video
    target = obs.target_video
    source_ours = bool(
        source.exists and source.is_file and not source.error
        and source.identity == expected_identity
        and source.actual_name == task.source_video.name
        and len(source.variants) == 1
    )
    target_ours = bool(
        target.exists and target.is_file and not target.error
        and target.identity == expected_identity
        and target.actual_name == task.target_video.name
        and len(target.variants) == 1
    )
    return source_ours, target_ours


def _video_state(obs: _Observation, task: RenameTask) -> str:
    if not obs.listings_ok:
        return "unknown"
    source_ours, target_ours = _video_presence(obs, task)
    same_key = path_key(task.source_video) == path_key(task.target_video)
    if target_ours:
        if same_key or not source_ours:
            return "target"
        return "unknown"  # both old and new names appear to hold our file
    if source_ours:
        return "source"
    return "unknown"


def _subtitle_state(obs: _Observation, task: RenameTask) -> str:
    """Verify subtitle state without guessing when the directory is unreadable."""

    if not obs.listings_ok:
        return "unknown"
    expected = task.expected_source_subtitle
    source = obs.source_subtitle
    target = obs.target_subtitle
    if task.sync_subtitles and task.source_subtitle is not None and task.target_subtitle is not None:
        if expected.identity is None:
            return "unknown"
        source_ours = bool(
            source.exists and source.is_file and not source.error
            and source.identity == expected.identity
            and source.actual_name == task.source_subtitle.name
            and len(source.variants) == 1
        )
        target_ours = bool(
            target.exists and target.is_file and not target.error
            and target.identity == expected.identity
            and target.actual_name == task.target_subtitle.name
            and len(target.variants) == 1
        )
        same_key = path_key(task.source_subtitle) == path_key(task.target_subtitle)
        if target_ours:
            if same_key or not source.variants:
                return "target"
            return "unknown"
        if source_ours:
            return "source"
        return "unknown"

    # Link disabled (or no source subtitle): report whether the untouched
    # source subtitle is still exactly what was previewed.
    if task.source_subtitle is None:
        return "none" if (not source.exists and not target.exists) else "unknown"
    if (
        expected.identity is not None
        and source.exists and source.is_file and not source.error
        and source.identity == expected.identity
        and source.actual_name == task.source_subtitle.name
    ):
        return "source"
    return "unknown"


def _video_evidence(obs: _Observation, task: RenameTask) -> VideoEvidence:
    """Read path visibility and identity from one same-round observation.

    Visibility is about the exact old/new spellings.  Identity confirmation is
    deliberately stricter: only a unique regular target whose stored identity
    matches the pre-write preview counts as the original file.  A target that
    merely appeared, has the same size, or keeps the same values for several
    reads without matching the expected identity is *not* confirmed.
    """

    if not obs.listings_ok:
        error = obs.source_listing.error or obs.target_listing.error
        return VideoEvidence(listing_ok=False, error=error, path_state="unavailable")
    source = obs.source_video
    target = obs.target_video
    same_key = path_key(task.source_video) == path_key(task.target_video)
    source_visible = task.source_video.name in source.variants
    target_visible = task.target_video.name in target.variants
    expected = task.expected_source_video.identity
    source_match = (
        bool(source.identity == expected)
        if expected is not None and source.signature is not None and source.exists
        else None
    )
    target_match = (
        bool(target.identity == expected)
        if expected is not None and target.signature is not None and target.exists
        else None
    )
    source_confirmed = bool(
        source_visible and source.exists and source.is_file and not source.error
        and len(source.variants) == 1 and source.actual_name == task.source_video.name
        and expected is not None and source.identity == expected
    )
    target_confirmed = bool(
        target_visible and target.exists and target.is_file and not target.error
        and len(target.variants) == 1 and target.actual_name == task.target_video.name
        and expected is not None and target.identity == expected
    )
    # A different spelling at the old path is still an occupied path.
    if not same_key:
        source_visible = bool(source.variants)
        target_visible = bool(target.variants)
    if len(source.variants) > 1 or len(target.variants) > 1:
        path_state = "ambiguous"
    elif source_visible and target_visible:
        path_state = "both"
    elif source_visible:
        path_state = "source_only"
    elif target_visible:
        path_state = "target_only"
    elif source.variants or target.variants:
        path_state = "other_name"
    else:
        path_state = "neither"
    return VideoEvidence(
        listing_ok=True,
        error=source.error or target.error,
        same_key=same_key,
        source_visible=source_visible,
        target_visible=target_visible,
        source_variants=source.variants,
        target_variants=target.variants,
        source_is_file=bool(source.is_file) if source.exists else None,
        target_is_file=bool(target.is_file) if target.exists else None,
        source_error=source.error,
        target_error=target.error,
        source_identity_match=source_match,
        target_identity_match=target_match,
        source_identity_confirmed=source_confirmed,
        target_identity_confirmed=target_confirmed,
        target_size=target.signature[2] if target.signature and len(target.signature) >= 3 else None,
        expected_size=(
            task.expected_source_video.signature[2]
            if task.expected_source_video.signature
            and len(task.expected_source_video.signature) >= 3 else None
        ),
        path_state=path_state,
    )


def _video_status_text(ev: VideoEvidence) -> str:
    """Concise human summary separating path visibility from identity proof."""

    if not ev.listing_ok:
        return "目录不可访问，无法核实"
    if ev.path_state == "ambiguous":
        return "存在多个大小写名称变体，无法确定"
    if ev.path_state == "other_name":
        return "仅见非预期名称变体，无法确定"
    if ev.path_state == "both":
        return "旧名与新名同时存在"
    if ev.path_state == "neither":
        return "旧名与新名均不可见"
    if ev.path_state == "source_only":
        if ev.source_identity_confirmed:
            return "旧名仍在，新名未出现（旧名身份已确认）"
        return "旧名存在，但文件身份未确认"
    if ev.path_state == "target_only":
        if ev.target_is_file is False:
            return "目标存在，但不是普通文件"
        if ev.target_identity_confirmed:
            return "旧名消失，目标为原文件（身份已确认）"
        if ev.target_identity_match is False:
            if (
                ev.expected_size is not None and ev.target_size is not None
                and ev.expected_size != ev.target_size
            ):
                return "目标已出现，大小与预览不一致，文件身份未确认"
            return "目标已出现，文件身份未确认"
        if ev.target_error:
            return "目标已出现，但无法读取其属性，身份未确认"
        return "目标已出现，但文件身份未知"
    return "无法确认"


def _video_identity_code(ev: VideoEvidence) -> str:
    if ev.target_identity_confirmed or ev.source_identity_confirmed:
        return "confirmed"
    if ev.target_visible or ev.source_visible:
        return "unconfirmed"
    return "unknown"


def _attribute_diff(expected: FileMark, actual: FileMark | None) -> tuple[str, ...]:
    labels = ("设备号", "文件 ID ", "大小", "修改时间", "创建/变更时间")
    if actual is None:
        return ()
    if expected.signature is None or actual.signature is None:
        return tuple(f"{label}未知" for label in labels)
    parts: list[str] = []
    for index, label in enumerate(labels):
        expected_value = expected.signature[index] if index < len(expected.signature) else None
        actual_value = actual.signature[index] if index < len(actual.signature) else None
        if expected_value is None or actual_value is None:
            parts.append(f"{label}未知")
        elif expected_value == actual_value:
            parts.append(f"{label}一致")
        else:
            parts.append(f"{label}变化")
    return tuple(parts)


def _subtitle_state_label(state: str) -> str:
    return {
        "target": "已到目标路径",
        "source": "仍在原路径",
        "none": "无同名字幕",
        "unknown": "状态无法确认",
    }.get(state, state or "未知")


def _subtitle_note(task: RenameTask, obs: _Observation, subtitle_state: str) -> str:
    if not obs.listings_ok:
        return "目录不可访问，无法确认字幕状态"
    if task.source_subtitle is None:
        if subtitle_state == "none":
            return "无同名字幕，无需联动"
        return "预览时无同名字幕，但复核观察到字幕状态异常（未自动联动）"
    if not task.sync_subtitles:
        if subtitle_state == "source":
            return "字幕联动已关闭，源字幕按计划保持原路径"
        return "字幕联动已关闭，但源字幕状态与预览不一致"
    if subtitle_state == "target":
        return "字幕已移动到目标路径，身份已确认"
    if subtitle_state == "source":
        return "源字幕仍在原路径，身份已确认（未移动）"
    return "字幕状态无法确认"


def _exception_detail(exc: BaseException) -> str:
    bits = [type(exc).__name__]
    winerror = getattr(exc, "winerror", None)
    errno_value = getattr(exc, "errno", None)
    if winerror is not None:
        bits.append(f"WinError {winerror}")
    if errno_value is not None:
        bits.append(f"errno {errno_value}")
    detail = str(getattr(exc, "strerror", None) or str(exc) or "")
    return f"{'（' + '，'.join(bits[1:]) + '）' if len(bits) > 1 else ''}{type(exc).__name__}：{detail}".strip()


def _verification_summary(obs: _Observation, task: RenameTask) -> str:
    if not obs.listings_ok:
        error = obs.source_listing.error or obs.target_listing.error
        return f"目录不可访问：{error}"
    ev = _video_evidence(obs, task)
    subtitle_state = _subtitle_state(obs, task)
    errors = [f"{label} {mark.error}" for label, mark in (
        ("原视频", obs.source_video), ("目标视频", obs.target_video),
        ("原字幕", obs.source_subtitle), ("目标字幕", obs.target_subtitle),
    ) if mark.error]
    return "；".join([_video_status_text(ev), "字幕" + _subtitle_state_label(subtitle_state), *errors])


def _review_step(records: Sequence[VerificationRecord], phase: str) -> str:
    phase_records = [record for record in records if record.phase == phase]
    if len(phase_records) <= 1:
        return ""
    delayed = sum(1 for record in phase_records if record.delayed)
    return (
        f"只读复核（{_PHASE_LABELS.get(phase, phase)}）：共 {len(phase_records)} 次，"
        f"含 {delayed} 次延迟复核"
    )


def _decorate_outcome(
    outcome: RenameOutcome,
    ctx: "_ReadVerifier | None" = None,
    obs: _Observation | None = None,
    ev: VideoEvidence | None = None,
    *,
    next_action: str = "",
) -> RenameOutcome:
    """Attach same-round diagnostics and bounded-review counts to an outcome."""

    if ctx is not None:
        outcome.verification_records = tuple(ctx.records)
        video_records = [record for record in ctx.records if record.phase == PHASE_VIDEO]
        outcome.video_observations = len(video_records)
        outcome.video_delayed_rechecks = sum(1 for record in video_records if record.delayed)
    if ev is not None:
        outcome.video_evidence = ev
        outcome.video_visibility = _video_status_text(ev)
        outcome.video_identity = _video_identity_code(ev)
        if obs is not None:
            actual_mark = None
            if ev.target_visible:
                actual_mark = obs.target_video
            elif ev.source_visible:
                actual_mark = obs.source_video
            if actual_mark is not None and actual_mark.signature is not None:
                outcome.attribute_diff = _attribute_diff(
                    (ctx.task.expected_source_video if ctx is not None else _expected_mark(outcome)),
                    actual_mark,
                )
    if obs is not None and ctx is not None:
        outcome.subtitle_note = _subtitle_note(ctx.task, obs, outcome.subtitle_state)
    if next_action:
        outcome.next_action = next_action
    return outcome


def _expected_mark(outcome: RenameOutcome) -> FileMark:
    """Fallback empty expected mark; normally ctx provides the real preview mark."""

    return FileMark(outcome.source_video)


class _ReadVerifier:
    """Bounded, read-only post-write observations with injected waiting."""

    def __init__(
        self,
        task: RenameTask,
        probe_factory: Callable[[], DirectoryProbe],
        *,
        sleeper: Callable[[float], None],
        delays: Sequence[float],
        progress: Callable[[int, int, str], None] | None = None,
        group_index: int = 1,
        group_total: int = 1,
    ) -> None:
        self.task = task
        self.probe_factory = probe_factory
        self.sleeper = sleeper
        self.delays = tuple(float(delay) for delay in delays)
        self.max_observations = min(
            VERIFY_MAX_OBSERVATIONS, max(1, 1 + len(self.delays))
        )
        self.progress = progress
        self.group_index = group_index
        self.group_total = group_total
        self.records: list[VerificationRecord] = []

    def _emit(self, text: str) -> None:
        if self.progress is None:
            return
        try:
            self.progress(self.group_index, self.group_total, text)
        except Exception:
            pass

    def run(
        self,
        phase: str,
        is_complete: Callable[[_Observation], bool],
        stop_after_first: Callable[[_Observation], bool] | None = None,
    ) -> tuple[_Observation, bool]:
        """Read immediately once; wait/re-read only while incomplete.

        A fresh probe (and therefore a fresh directory listing cache) is used
        for every round.  Video and subtitle evidence always come from the same
        observation returned here.
        """

        obs: _Observation | None = None
        for round_number in range(1, self.max_observations + 1):
            delayed = round_number > 1
            wait_seconds = 0.0
            if delayed:
                wait_seconds = self.delays[min(round_number - 2, len(self.delays) - 1)]
                if wait_seconds > 0:
                    self.sleeper(wait_seconds)
                self._emit(f"正在核实改名结果 {round_number}/{self.max_observations}")
            obs = _observe(self.task, self.probe_factory())
            listing_error = (
                obs.source_listing.error or obs.target_listing.error
                if not obs.listings_ok else ""
            )
            self.records.append(
                VerificationRecord(
                    phase=phase,
                    round=round_number,
                    delayed=delayed,
                    wait_seconds=wait_seconds,
                    listing_ok=obs.listings_ok,
                    summary=_verification_summary(obs, self.task),
                    error=listing_error,
                )
            )
            if is_complete(obs):
                return obs, True
            if (
                round_number == 1
                and stop_after_first is not None
                and stop_after_first(obs)
            ):
                return obs, False
        assert obs is not None
        return obs, False


def _not_run_outcome(task: RenameTask, outcome: str, reason: str) -> RenameOutcome:
    subtitle_state = "none" if task.source_subtitle is None else "source"
    return RenameOutcome(
        key=task.key,
        source_video=task.source_video,
        target_video=task.target_video,
        source_subtitle=task.source_subtitle,
        target_subtitle=task.target_subtitle,
        sync_planned=task.sync_subtitles,
        outcome=outcome,
        video_state="source",
        subtitle_state=subtitle_state,
        steps=("未执行",),
        reason=reason,
    )


def _failure_from_obs(
    task: RenameTask,
    obs: _Observation,
    reason: str,
    *,
    steps: tuple[str, ...],
    directory_unavailable: bool = False,
) -> RenameOutcome:
    video_state = _video_state(obs, task)
    subtitle_state = _subtitle_state(obs, task)
    if directory_unavailable:
        # Directory loss was detected during the read-only precheck: no write
        # for this group was attempted, so it is a clean failure, not an
        # uncertain half-renamed state.  The item remains at its source path.
        outcome = OUTCOME_FAILED_UNCHANGED
        video_state = "source"
        subtitle_state = "none" if task.source_subtitle is None else "source"
    elif video_state == "unknown" and obs.listings_ok:
        # Never pretend a still-present source was definitely renamed.
        video_state = "source" if _video_presence(obs, task)[0] else "unknown"
    outcome = OUTCOME_MANUAL_REVIEW if video_state == "unknown" else OUTCOME_FAILED_UNCHANGED
    return RenameOutcome(
        key=task.key,
        source_video=task.source_video,
        target_video=task.target_video,
        source_subtitle=task.source_subtitle,
        target_subtitle=task.target_subtitle,
        sync_planned=task.sync_subtitles,
        outcome=outcome,
        video_state=video_state,
        subtitle_state=subtitle_state,
        steps=steps,
        reason=reason,
        directory_unavailable=directory_unavailable,
        rename_call="未发起：执行前预检未通过",
        next_action="未改动任何文件；请按提示刷新预览后重试。",
    )


def _precheck(task: RenameTask, probe: DirectoryProbe, other_source_keys: frozenset[str]) -> RenameOutcome | None:
    """Recheck every promise of the frozen preview immediately before writing."""

    obs = _observe(task, probe)
    if not obs.listings_ok:
        error = obs.source_listing.error or obs.target_listing.error
        return _failure_from_obs(
            task, obs, f"无法访问视频所在目录：{error}；已暂停该目录后续写入",
            steps=("执行前检查",), directory_unavailable=True,
        )

    source = obs.source_video
    expected_source = task.expected_source_video
    if not source.exists:
        return _failure_from_obs(
            task, obs, "源视频在确认后已不存在，请刷新预览后重试",
            steps=("执行前检查", "未改动任何文件"),
        )
    if source.error or not source.is_file:
        return _failure_from_obs(
            task, obs, "源视频已不可读取或不再是普通文件，请刷新预览后重试",
            steps=("执行前检查", "未改动任何文件"),
        )
    if source.variants != expected_source.variants or source.signature != expected_source.signature:
        return _failure_from_obs(
            task, obs, "源视频在预览后已被修改或路径状态变化，请刷新预览后重试",
            steps=("执行前检查", "未改动任何文件"),
        )

    target_key = path_key(task.target_video)
    source_key = path_key(task.source_video)
    if target_key != source_key and target_key in other_source_keys:
        return _failure_from_obs(
            task, obs, "目标当前是其他待处理视频的源文件，不支持链式交换",
            steps=("执行前检查", "未改动任何文件"),
        )

    target = obs.target_video
    if target.variants != task.expected_target_video_variants:
        return _failure_from_obs(
            task, obs, "目标视频占用状态在确认后发生变化，已停止，未覆盖",
            steps=("执行前检查", "未改动任何文件"),
        )
    if target.exists:
        if not task.expected_target_video_alias:
            return _failure_from_obs(
                task, obs, "目标视频在确认后被占用，已停止，未覆盖",
                steps=("执行前检查", "未改动任何文件"),
            )
        if (
            target.identity != expected_source.identity
            or not _same_file(target.path, task.source_video)
        ):
            return _failure_from_obs(
                task, obs, "目标视频在确认后被其他文件占用，已停止，未覆盖",
                steps=("执行前检查", "未改动任何文件"),
            )

    expected_source_subtitle = task.expected_source_subtitle
    source_subtitle = obs.source_subtitle
    if source_subtitle.variants != expected_source_subtitle.variants:
        return _failure_from_obs(
            task, obs, "同名字幕状态在确认后发生变化（新增、缺失或大小写变体改变），请刷新预览后重试",
            steps=("执行前检查", "未改动任何文件"),
        )
    if expected_source_subtitle.exists:
        if (
            not source_subtitle.exists or source_subtitle.error
            or not source_subtitle.is_file
            or source_subtitle.signature != expected_source_subtitle.signature
        ):
            return _failure_from_obs(
                task, obs, "同名字幕在确认后已被修改或缺失，请刷新预览后重试",
                steps=("执行前检查", "未改动任何文件"),
            )
    elif source_subtitle.exists:
        return _failure_from_obs(
            task, obs, "同名字幕在确认后新出现，不能临时加入未确认的联动，请刷新预览后重试",
            steps=("执行前检查", "未改动任何文件"),
        )

    target_subtitle = obs.target_subtitle
    if target_subtitle.variants != task.expected_target_subtitle_variants:
        return _failure_from_obs(
            task, obs, "目标字幕状态在确认后发生变化，已停止，未覆盖或误关联",
            steps=("执行前检查", "未改动任何文件"),
        )
    if target_subtitle.exists:
        if not task.expected_target_subtitle_alias:
            return _failure_from_obs(
                task, obs, "目标字幕在确认后被占用，已停止，未覆盖或误关联",
                steps=("执行前检查", "未改动任何文件"),
            )
        if (
            expected_source_subtitle.identity is None
            or target_subtitle.identity != expected_source_subtitle.identity
            or not source_subtitle.exists
            or not _same_file(target_subtitle.path, source_subtitle.path)
        ):
            return _failure_from_obs(
                task, obs, "目标字幕在确认后被其他文件占用，已停止，未覆盖或误关联",
                steps=("执行前检查", "未改动任何文件"),
            )

    if task.sync_subtitles and task.source_subtitle is not None:
        source_siblings = _video_siblings(
            obs.source_listing, task.source_video.parent, task.source_video.stem, task.source_video
        )
        target_siblings = _video_siblings(
            obs.target_listing, task.target_video.parent, task.target_video.stem, task.source_video
        )
        if source_siblings:
            return _failure_from_obs(
                task, obs, "同目录新出现同名视频共享源字幕，已停止自动联动，请核对后重试",
                steps=("执行前检查", "未改动任何文件"),
            )
        if target_siblings:
            return _failure_from_obs(
                task, obs, "目标主文件名已被同目录其他视频使用，已停止自动联动，请核对后重试",
                steps=("执行前检查", "未改动任何文件"),
            )
    return None


def _rename_error_text(exc: BaseException, *, what: str) -> str:
    detail = str(getattr(exc, "strerror", None) or str(exc) or type(exc).__name__)
    if isinstance(exc, FileExistsError):
        return f"{what}失败：目标已被占用，未覆盖（{detail}）"
    if isinstance(exc, PermissionError):
        return f"{what}失败：{detail}（文件可能正被播放器或其他程序占用；未强制关闭任何程序）"
    return f"{what}失败：{detail}"


def _sync_rollback_steps_prefix(task: RenameTask) -> tuple[str, ...]:
    return (f"视频已改名：{task.source_video.name} → {task.target_video.name}",)


def _video_state_from_evidence(ev: VideoEvidence) -> str:
    if ev.target_identity_confirmed and not ev.source_visible:
        return "target"
    if ev.source_identity_confirmed and not ev.target_visible:
        return "source"
    return "unknown"


def _rollback_is_confirmed(obs: _Observation, task: RenameTask) -> bool:
    """Expected rollback state from the same-round, read-only observation."""

    ev = _video_evidence(obs, task)
    return bool(ev.listing_ok and ev.source_identity_confirmed and not ev.target_visible)


def _attempt_rollback(
    task: RenameTask,
    obs: _Observation,
    ctx: _ReadVerifier,
    *,
    base_steps: tuple[str, ...],
    failure_reason: str,
    sync_planned: bool = True,
    rename_call: str = "",
) -> RenameOutcome:
    """Try one no-overwrite reverse rename after proving the old path is safe.

    The input observation was obtained after the failed subtitle/anomaly
    check.  One reverse write is followed by the same bounded read-only
    verification.  Nothing here re-enters this function or retries a write.
    """

    ev = _video_evidence(obs, task)
    subtitle_state = _subtitle_state(obs, task)

    def manual_before_write(step: str, reason_suffix: str, *, video_state: str,
                            next_action: str) -> RenameOutcome:
        outcome = RenameOutcome(
            key=task.key, source_video=task.source_video, target_video=task.target_video,
            source_subtitle=task.source_subtitle, target_subtitle=task.target_subtitle,
            sync_planned=sync_planned, outcome=OUTCOME_MANUAL_REVIEW,
            video_state=video_state, subtitle_state=subtitle_state,
            steps=(*base_steps, step),
            reason=failure_reason + reason_suffix, rename_call=rename_call,
        )
        return _decorate_outcome(outcome, ctx, obs, ev, next_action=next_action)

    if not ev.target_identity_confirmed:
        return manual_before_write(
            "回滚未执行：无法确认目标仍为本次视频文件",
            "；回滚未执行：无法确认目标仍为本次视频文件，需人工检查",
            video_state=(
                "source"
                if ev.source_identity_confirmed and not ev.target_visible
                else "unknown"
            ),
            next_action="未重复改名，未执行回滚。请按路径、身份差异与步骤人工核对。",
        )
    if ev.source_visible:
        return manual_before_write(
            "回滚未执行：原视频路径已被占用",
            "；回滚未执行：原视频路径已被占用，文件仍在目标路径，需人工检查",
            video_state="target",
            next_action="未覆盖原视频路径上的文件，未执行回滚。请核对占用来源后再处理。",
        )
    if sync_planned and subtitle_state != "source":
        return manual_before_write(
            "回滚未执行：字幕状态无法确认",
            "；回滚未执行：字幕状态无法确认，需人工检查",
            video_state=_video_state_from_evidence(ev),
            next_action="未重复改字幕，未执行回滚。请核对字幕路径与身份后人工处理。",
        )

    steps = (*base_steps, f"尝试无覆盖回滚：{task.target_video.name} → {task.source_video.name}")
    rollback_error = ""
    rollback_call = "正常返回"
    try:
        core._rename_no_overwrite(task.target_video, task.source_video)
    except Exception as exc:  # verify actual state below; never blindly retry
        rollback_error = str(getattr(exc, "strerror", None) or str(exc) or type(exc).__name__)
        rollback_call = "异常：" + _exception_detail(exc)
        steps = (*steps, f"回滚调用结果：{rollback_call}")
    fresh, rollback_ok = ctx.run(PHASE_ROLLBACK, lambda o: _rollback_is_confirmed(o, task))
    ev2 = _video_evidence(fresh, task)
    subtitle_state2 = _subtitle_state(fresh, task)
    if rollback_ok:
        step_list = list(steps)
        review = _review_step(ctx.records, PHASE_ROLLBACK)
        if review:
            step_list.append(review)
        step_list.append("回滚后核实：视频已恢复原路径")
        outcome = RenameOutcome(
            key=task.key, source_video=task.source_video, target_video=task.target_video,
            source_subtitle=task.source_subtitle, target_subtitle=task.target_subtitle,
            sync_planned=sync_planned, outcome=OUTCOME_FAILED_RESTORED,
            video_state="source", subtitle_state=subtitle_state2,
            steps=tuple(step_list),
            reason=failure_reason + "；视频已通过无覆盖回滚恢复原路径，字幕保持在原路径",
            rename_call=rename_call,
        )
        return _decorate_outcome(
            outcome, ctx, fresh, ev2,
            next_action="视频已回滚到原路径；字幕未移动。",
        )

    detail = f"（{rollback_error}）" if rollback_error else ""
    step_list = list(steps)
    review = _review_step(ctx.records, PHASE_ROLLBACK)
    if review:
        step_list.append(review)
    step_list.append("回滚后核实：无法确认已恢复原路径")
    outcome = RenameOutcome(
        key=task.key, source_video=task.source_video, target_video=task.target_video,
        source_subtitle=task.source_subtitle, target_subtitle=task.target_subtitle,
        sync_planned=sync_planned, outcome=OUTCOME_MANUAL_REVIEW,
        video_state=_video_state_from_evidence(ev2),
        subtitle_state=subtitle_state2,
        steps=tuple(step_list),
        reason=failure_reason + f"；回滚失败或无法核实{detail}，需人工检查",
        directory_unavailable=not fresh.listings_ok,
        rename_call=rename_call,
    )
    return _decorate_outcome(
        outcome, ctx, fresh, ev2,
        next_action="回滚仅尝试一次，未重复执行。请按路径、复核轨迹与步骤人工核对。",
    )


def _late_sibling_paths(obs: _Observation, task: RenameTask) -> tuple[Path, ...]:
    if not (task.sync_subtitles and task.source_subtitle is not None):
        return ()
    source_siblings = _video_siblings(
        obs.source_listing, task.source_video.parent, task.source_video.stem,
        task.target_video, also_exclude=(task.source_video,),
    )
    target_siblings = _video_siblings(
        obs.target_listing, task.target_video.parent, task.target_video.stem,
        task.target_video, also_exclude=(task.source_video,),
    )
    return (*source_siblings, *target_siblings)


def _is_115_volume(path: Path) -> bool:
    if os.name != "nt" or not path.anchor:
        return False
    import ctypes
    label = ctypes.create_unicode_buffer(261)
    ok = ctypes.windll.kernel32.GetVolumeInformationW(
        path.anchor, label, len(label), None, None, None, None, 0
    )
    return bool(ok and label.value == "115")


def _stable_mount_target(task, observations):
    # Only verify the visible path for a video-only operation. Never use
    # this weaker evidence to authorize a subtitle move or rollback.
    if task.sync_subtitles or task.source_subtitle is not None or len(observations) < 2:
        return False
    before = task.expected_source_video.signature
    after = observations[-1].target_video.signature
    if not before or not after or len(before) != 5 or before[2] <= 0:
        return False
    if before[1] == after[1] or before[:1] + before[2:] != after[:1] + after[2:]:
        return False
    for obs in observations[-2:]:
        ev = _video_evidence(obs, task)
        if (not ev.listing_ok or ev.error or ev.path_state != "target_only"
                or not ev.target_is_file or ev.target_variants != (task.target_video.name,)
                or obs.target_video.signature != after or _late_sibling_paths(obs, task)
                or obs.source_subtitle.error or obs.target_subtitle.error
                or obs.source_subtitle.variants or obs.target_subtitle.variants
                or _subtitle_state(obs, task) != "none"):
            return False
    return _is_115_volume(task.target_video)


def _after_video_complete(obs: _Observation, task: RenameTask) -> bool:
    """Expected same-round state just after the one video write."""

    ev = _video_evidence(obs, task)
    if not ev.listing_ok or not ev.target_identity_confirmed or ev.source_visible:
        return False
    expected_subtitle = "source" if task.source_subtitle is not None else "none"
    if _subtitle_state(obs, task) != expected_subtitle:
        return False
    if obs.target_subtitle.variants != task.expected_target_subtitle_variants:
        return False
    if _late_sibling_paths(obs, task):
        return False
    return True


def _after_subtitle_complete(obs: _Observation, task: RenameTask) -> bool:
    """Expected same-round state after the one linked subtitle write."""

    ev = _video_evidence(obs, task)
    return bool(
        ev.listing_ok and ev.target_identity_confirmed and not ev.source_visible
        and _subtitle_state(obs, task) == "target"
    )


def _append_review_steps(
    steps: tuple[str, ...], ctx: _ReadVerifier, phases: Sequence[str]
) -> tuple[str, ...]:
    out = list(steps)
    for phase in phases:
        text = _review_step(ctx.records, phase)
        if text:
            out.append(text)
    return tuple(out)


def _execute_group(
    task: RenameTask,
    probe_factory: Callable[[], DirectoryProbe],
    other_source_keys: frozenset[str],
    *,
    sleeper: Callable[[float], None],
    review_delays: Sequence[float],
    progress: Callable[[int, int, str], None] | None = None,
    group_index: int = 1,
    group_total: int = 1,
) -> RenameOutcome:
    # A read-only precheck failure is immediate: no write has happened and it
    # must not be turned into a multi-round post-write review.
    precheck = _precheck(task, probe_factory(), other_source_keys)
    if precheck is not None:
        return precheck

    ctx = _ReadVerifier(
        task, probe_factory, sleeper=sleeper, delays=review_delays,
        progress=progress, group_index=group_index, group_total=group_total,
    )
    video_error = ""
    video_call = "正常返回"
    try:
        core._rename_no_overwrite(task.source_video, task.target_video)
    except Exception as exc:
        video_error = _rename_error_text(exc, what="批量重命名视频")
        video_call = "异常：" + _exception_detail(exc)

    def confirmed_video_failure(obs: _Observation) -> bool:
        ev0 = _video_evidence(obs, task)
        return bool(
            video_error and ev0.listing_ok
            and ev0.source_identity_confirmed and not ev0.target_identity_confirmed
        )

    observations = []

    def observe_video(o):
        observations.append(o)
        return _after_video_complete(o, task)

    obs, video_ok = ctx.run(
        PHASE_VIDEO,
        observe_video,
        confirmed_video_failure,
    )
    ev = _video_evidence(obs, task)
    subtitle_state = _subtitle_state(obs, task)
    base_steps = _sync_rollback_steps_prefix(task)
    if video_error:
        base_steps = (*base_steps, f"视频改名调用：{video_call}")

    if not video_ok and not video_error and _stable_mount_target(task, observations):
        note = "115 挂载盘：仅文件 ID 变化，连续两次核实新路径和其他属性一致，未操作字幕"
        outcome = RenameOutcome(
            key=task.key, source_video=task.source_video, target_video=task.target_video,
            source_subtitle=None, target_subtitle=task.target_subtitle,
            sync_planned=False, outcome=OUTCOME_SUCCESS, video_state="target",
            subtitle_state="none", steps=(*base_steps, note), reason=note, rename_call=video_call,
        )
        _decorate_outcome(outcome, ctx, obs, ev)
        outcome.video_visibility = note
        return outcome

    if video_ok:
        if not task.sync_subtitles:
            steps = _append_review_steps(
                (*base_steps, "核实：目标视频为本次文件，原路径已释放；字幕按计划未改动"),
                ctx, (PHASE_VIDEO,),
            )
            outcome = RenameOutcome(
                key=task.key, source_video=task.source_video, target_video=task.target_video,
                source_subtitle=task.source_subtitle, target_subtitle=task.target_subtitle,
                sync_planned=False, outcome=OUTCOME_SUCCESS,
                video_state="target", subtitle_state=subtitle_state,
                steps=steps, reason="", subtitle_moved=False,
                rename_call=video_call,
            )
            return _decorate_outcome(outcome, ctx, obs, ev)

        # Video movement is confirmed from this round's evidence.  The same
        # round also verified source-subtitle identity, target-subtitle
        # absence/alias and no same-stem sibling, so one subtitle write may now
        # be committed.
        subtitle_error = ""
        subtitle_call = "正常返回"
        try:
            core._rename_no_overwrite(task.source_subtitle, task.target_subtitle)
        except Exception as exc:
            subtitle_error = _rename_error_text(exc, what="同步重命名字幕")
            subtitle_call = "异常：" + _exception_detail(exc)
        sub_obs, subtitle_ok = ctx.run(
            PHASE_SUBTITLE, lambda o: _after_subtitle_complete(o, task)
        )
        ev2 = _video_evidence(sub_obs, task)
        sub_state2 = _subtitle_state(sub_obs, task)
        subtitle_failure = (
            subtitle_error or "字幕重命名后核实失败：源字幕仍在原路径、目标未出现"
        )
        sub_base_steps = (
            *base_steps,
            f"尝试同步重命名字幕：{task.source_subtitle.name} → {task.target_subtitle.name}",
        )
        if subtitle_call != "正常返回":
            sub_base_steps = (*sub_base_steps, f"字幕改名调用：{subtitle_call}")

        if subtitle_ok:
            steps = _append_review_steps(
                (
                    *base_steps,
                    f"字幕已改名：{task.source_subtitle.name} → {task.target_subtitle.name}",
                    "核实：视频与字幕都在目标路径，内容标识一致",
                ),
                ctx, (PHASE_VIDEO, PHASE_SUBTITLE),
            )
            outcome = RenameOutcome(
                key=task.key, source_video=task.source_video, target_video=task.target_video,
                source_subtitle=task.source_subtitle, target_subtitle=task.target_subtitle,
                sync_planned=True, outcome=OUTCOME_SUCCESS,
                video_state="target", subtitle_state="target",
                steps=steps, reason="", subtitle_moved=True,
                rename_call=video_call,
            )
            return _decorate_outcome(outcome, ctx, sub_obs, ev2)

        if not sub_obs.listings_ok:
            steps = (
                *sub_base_steps,
                "核实字幕状态：目录不可访问，不确定，未执行回滚",
            )
            outcome = RenameOutcome(
                key=task.key, source_video=task.source_video, target_video=task.target_video,
                source_subtitle=task.source_subtitle, target_subtitle=task.target_subtitle,
                sync_planned=True, outcome=OUTCOME_MANUAL_REVIEW,
                video_state="target", subtitle_state="unknown",
                steps=steps,
                reason=subtitle_failure + "；字幕状态不确定，未盲目回滚或重试，需人工检查",
                directory_unavailable=True, rename_call=video_call,
            )
            return _decorate_outcome(
                outcome, ctx, sub_obs, ev2,
                next_action="视频改名已在先前复核确认；字幕状态无法读取，未盲目回滚，请恢复目录访问后核对。",
            )

        video_still_confirmed = bool(
            ev2.target_identity_confirmed and not ev2.source_visible
        )
        # A successful call and a stale source-only view are contradictory.
        # Never compensate a write which the mount may still be publishing.
        if (video_still_confirmed and sub_state2 == "source" and subtitle_error
                and sub_obs.target_subtitle.variants == task.expected_target_subtitle_variants):
            # The bounded review still shows the subtitle unmoved at its old
            # path; only now may the existing single no-overwrite rollback run.
            return _attempt_rollback(
                task, sub_obs, ctx,
                base_steps=(
                    *sub_base_steps,
                    f"字幕复核结果（{len([r for r in ctx.records if r.phase == PHASE_SUBTITLE])} 次）：{subtitle_failure}",
                ),
                failure_reason=subtitle_failure, sync_planned=True,
                rename_call=video_call,
            )
        if video_still_confirmed:
            steps = (
                *sub_base_steps,
                "核实字幕状态：不确定，未执行回滚",
            )
            outcome = RenameOutcome(
                key=task.key, source_video=task.source_video, target_video=task.target_video,
                source_subtitle=task.source_subtitle, target_subtitle=task.target_subtitle,
                sync_planned=True, outcome=OUTCOME_MANUAL_REVIEW,
                video_state="target", subtitle_state=sub_state2,
                steps=steps,
                reason=subtitle_failure + "；字幕状态不确定，未盲目回滚或重试，需人工检查",
                rename_call=video_call,
            )
            return _decorate_outcome(
                outcome, ctx, sub_obs, ev2,
                next_action="未重复改字幕，未回滚。请核对视频与字幕路径后人工处理。",
            )

        # Post-subtitle evidence itself no longer confirms the video target
        # (replaced/removed/ambiguous).  Do not roll back; report precisely.
        return _attempt_rollback(
            task, sub_obs, ctx,
            base_steps=(
                *sub_base_steps,
                f"字幕复核结果：{subtitle_failure}",
            ),
            failure_reason=subtitle_failure, sync_planned=True,
            rename_call=video_call,
        )

    # --- The video phase did not reach a complete same-round state. ---
    if not ev.listing_ok:
        steps = ["尝试重命名视频"]
        if video_error:
            steps.append(f"视频改名调用：{video_call}")
        steps.extend(("核实改名结果：目录不可访问",))
        review = _review_step(ctx.records, PHASE_VIDEO)
        if review:
            steps.append(review)
        outcome = RenameOutcome(
            key=task.key, source_video=task.source_video, target_video=task.target_video,
            source_subtitle=task.source_subtitle, target_subtitle=task.target_subtitle,
            sync_planned=task.sync_subtitles, outcome=OUTCOME_MANUAL_REVIEW,
            video_state="unknown", subtitle_state=subtitle_state,
            steps=tuple(steps),
            reason=(video_error or "视频改名后状态无法核实")
                   + "；不确定是否已在挂载盘生效，未盲目回滚或重试，需人工检查",
            directory_unavailable=True, rename_call=video_call,
        )
        return _decorate_outcome(
            outcome, ctx, obs, ev,
            next_action="未重复改名，未回滚。请恢复目录访问后刷新目录核对；确认前不要重复执行。",
        )

    if video_error and ev.source_identity_confirmed and not ev.target_identity_confirmed:
        target_still_there = bool(ev.target_visible or obs.target_video.exists)
        verification_step = (
            "核实：源视频仍在原路径，目标已被占用/存在，未覆盖；字幕保持原样"
            if target_still_there
            else "核实：源视频仍在原路径，未发生改名；字幕保持原样"
        )
        steps = ["尝试重命名视频", f"视频改名调用：{video_call}", verification_step]
        review = _review_step(ctx.records, PHASE_VIDEO)
        if review:
            steps.append(review)
        outcome = RenameOutcome(
            key=task.key, source_video=task.source_video, target_video=task.target_video,
            source_subtitle=task.source_subtitle, target_subtitle=task.target_subtitle,
            sync_planned=task.sync_subtitles, outcome=OUTCOME_FAILED_UNCHANGED,
            video_state="source", subtitle_state=subtitle_state,
            steps=tuple(steps), reason=video_error, rename_call=video_call,
        )
        return _decorate_outcome(
            outcome, ctx, obs, ev,
            next_action="视频未改名；请排除占用或权限问题后重试。",
        )

    video_confirmed = bool(ev.target_identity_confirmed and not ev.source_visible)
    if video_confirmed and not task.sync_subtitles:
        expected_source = task.expected_source_subtitle
        expected_state = "none" if task.source_subtitle is None else "source"
        source_is_unchanged = (
            (not expected_source.exists and not obs.source_subtitle.exists)
            or (expected_source.exists and subtitle_state == "source")
        )
        target_changed = obs.target_subtitle.variants != task.expected_target_subtitle_variants
        if target_changed and source_is_unchanged:
            return _attempt_rollback(
                task, obs, ctx,
                base_steps=(
                    *base_steps,
                    "复核字幕：目标同名 .srt 在视频改名期间出现或变化",
                ),
                failure_reason=(
                    "字幕联动关闭，视频改名期间目标同名 .srt 状态发生变化；"
                    "已尝试恢复原视频名以避免误关联"
                ),
                sync_planned=False, rename_call=video_call,
            )
        if target_changed or subtitle_state != expected_state:
            steps = _append_review_steps(
                (*base_steps, "复核字幕状态：与预览不一致"), ctx,
                (PHASE_VIDEO,),
            )
            outcome = RenameOutcome(
                key=task.key, source_video=task.source_video, target_video=task.target_video,
                source_subtitle=task.source_subtitle, target_subtitle=task.target_subtitle,
                sync_planned=False, outcome=OUTCOME_MANUAL_REVIEW,
                video_state="target", subtitle_state=subtitle_state,
                steps=steps,
                reason="视频已改名，但同名字幕状态在操作过程中发生变化，未自动处理，需人工核对",
                rename_call=video_call,
            )
            return _decorate_outcome(
                outcome, ctx, obs, ev,
                next_action="未回滚，未自动联动字幕。请核对同名字幕路径与归属后人工处理。",
            )
        # Defensive fallback for a sync-off state that should be a success.
        steps = _append_review_steps(
            (*base_steps, "核实：目标视频为本次文件，原路径已释放；字幕按计划未改动"),
            ctx, (PHASE_VIDEO,),
        )
        outcome = RenameOutcome(
            key=task.key, source_video=task.source_video, target_video=task.target_video,
            source_subtitle=task.source_subtitle, target_subtitle=task.target_subtitle,
            sync_planned=False, outcome=OUTCOME_SUCCESS,
            video_state="target", subtitle_state=subtitle_state,
            steps=steps, subtitle_moved=False, rename_call=video_call,
        )
        return _decorate_outcome(outcome, ctx, obs, ev)

    if video_confirmed:
        if subtitle_state == "target":
            steps = _append_review_steps(
                (*base_steps, "核实：字幕已位于目标路径"), ctx,
                (PHASE_VIDEO,),
            )
            outcome = RenameOutcome(
                key=task.key, source_video=task.source_video, target_video=task.target_video,
                source_subtitle=task.source_subtitle, target_subtitle=task.target_subtitle,
                sync_planned=True, outcome=OUTCOME_SUCCESS,
                video_state="target", subtitle_state="target",
                steps=steps, subtitle_moved=True, rename_call=video_call,
            )
            return _decorate_outcome(outcome, ctx, obs, ev)
        if subtitle_state == "source":
            siblings = _late_sibling_paths(obs, task)
            target_changed = (
                obs.target_subtitle.variants != task.expected_target_subtitle_variants
            )
            if siblings:
                names = "、".join(item.name for item in siblings[:3])
                return _attempt_rollback(
                    task, obs, ctx,
                    base_steps=(
                        *base_steps,
                        f"字幕联动前复核：同目录出现同主名其他视频（{names}），已停止自动联动",
                    ),
                    failure_reason="同目录出现同主名其他视频，字幕归属有歧义，未移动字幕",
                    sync_planned=True, rename_call=video_call,
                )
            if target_changed:
                return _attempt_rollback(
                    task, obs, ctx,
                    base_steps=(
                        *base_steps,
                        "字幕联动前复核：目标字幕在视频改名期间被占用，未移动字幕",
                    ),
                    failure_reason="字幕改名失败：目标字幕已被占用，未覆盖",
                    sync_planned=True, rename_call=video_call,
                )
            steps = _append_review_steps(
                (*base_steps, "核实视频已到目标路径，但关联字幕未达到阶段预期"), ctx,
                (PHASE_VIDEO,),
            )
            outcome = RenameOutcome(
                key=task.key, source_video=task.source_video, target_video=task.target_video,
                source_subtitle=task.source_subtitle, target_subtitle=task.target_subtitle,
                sync_planned=True, outcome=OUTCOME_MANUAL_REVIEW,
                video_state="target", subtitle_state=subtitle_state,
                steps=steps,
                reason="视频已改名，但关联字幕状态与阶段预期不一致，未自动联动或回滚，需人工核对",
                rename_call=video_call,
            )
            return _decorate_outcome(
                outcome, ctx, obs, ev,
                next_action="未重复改字幕，未回滚。请核对视频与字幕路径后人工处理。",
            )
        steps = _append_review_steps(
            (*base_steps, "字幕状态无法确认，未尝试改名或回滚"), ctx,
            (PHASE_VIDEO,),
        )
        outcome = RenameOutcome(
            key=task.key, source_video=task.source_video, target_video=task.target_video,
            source_subtitle=task.source_subtitle, target_subtitle=task.target_subtitle,
            sync_planned=task.sync_subtitles, outcome=OUTCOME_MANUAL_REVIEW,
            video_state="target", subtitle_state=subtitle_state,
            steps=steps,
            reason="视频已改名，但同名字幕状态无法确认（可能被外部改动），未盲目回滚，需人工检查",
            rename_call=video_call,
        )
        return _decorate_outcome(
            outcome, ctx, obs, ev,
            next_action="未重复改字幕，未回滚。请核对同名字幕状态后再人工处理。",
        )

    # --- Video target is not confirmed: path/identity observations below
    # explain exactly what is visible.  No further write is attempted. ---
    actual_mark = None
    if ev.target_visible:
        actual_mark = obs.target_video
    elif ev.source_visible:
        actual_mark = obs.source_video
    diff = _attribute_diff(task.expected_source_video, actual_mark)
    diff_text = " / ".join(diff) if diff else "属性不可用"
    steps = ["尝试重命名视频"]
    if video_error:
        steps.append(f"视频改名调用：{video_call}")
    steps.append(f"核实改名结果：{_video_status_text(ev)}")
    review = _review_step(ctx.records, PHASE_VIDEO)
    if review:
        steps.append(review)
    video_state = "source" if ev.source_identity_confirmed and not ev.target_visible else "unknown"
    if ev.path_state == "source_only" and ev.source_identity_confirmed and not video_error:
        reason = (
            "改名调用正常返回，但复核始终只看到旧名、新名不可见；"
            "未重复改名，未回滚，需人工检查"
        )
        next_action = "未重复改名，未回滚。请刷新目录核对；确认前不要重复执行改名。"
        steps.append("未重复改名，未回滚")
    elif ev.path_state == "target_only" and not ev.target_identity_confirmed:
        status_text = _video_status_text(ev)
        reason = f"{status_text}（{diff_text}）；未重复改名或回滚，需人工检查"
        next_action = "未重复改名，未回滚。请刷新目录核对新文件；确认前不要重复执行。"
        steps.extend((f"属性对比：{diff_text}", "未重复改名，未回滚"))
    elif ev.path_state == "both":
        reason = (
            "旧名与新名同时存在，无法确认改名结果；"
            "未覆盖、未重复改名、未回滚，需人工检查"
        )
        next_action = "未重复改名，未覆盖，未回滚。请刷新目录核对旧名与新名后人工处理。"
        steps.extend(("旧名与新名同时存在，未猜测、未执行字幕联动", "未重复改名，未回滚"))
    elif ev.path_state == "neither":
        reason = (
            "旧名与新名均不可见，无法确认改名结果；"
            "未重复改名、未回滚，需人工检查"
        )
        next_action = "未重复改名，未回滚。请刷新目录核对原文件与目标文件；确认前不要重复执行。"
        steps.extend(("旧名与新名均不可见", "未重复改名，未回滚"))
    else:
        status_text = _video_status_text(ev)
        reason = f"{status_text}（{diff_text}）；未重复改名或回滚，需人工检查"
        if video_error:
            reason = video_error + "；" + reason
        next_action = "未重复改名，未回滚。请核对路径与身份差异后再人工处理。"
        steps.extend((f"属性对比：{diff_text}", "未重复改名，未回滚"))
    outcome = RenameOutcome(
        key=task.key, source_video=task.source_video, target_video=task.target_video,
        source_subtitle=task.source_subtitle, target_subtitle=task.target_subtitle,
        sync_planned=task.sync_subtitles, outcome=OUTCOME_MANUAL_REVIEW,
        video_state=video_state, subtitle_state=subtitle_state,
        steps=tuple(steps), reason=reason, rename_call=video_call,
    )
    return _decorate_outcome(outcome, ctx, obs, ev, next_action=next_action)


def _frozen_safety_conflicts(tasks: Sequence[RenameTask]) -> dict[str, str]:
    """Defensive guard: a frozen plan must never let duplicate targets race."""

    problems: dict[str, str] = {}

    def mark(keys: Iterable[str], message: str) -> None:
        for key in keys:
            problems.setdefault(key, message)

    by_target: dict[str, list[RenameTask]] = {}
    by_stem: dict[tuple[str, str], list[RenameTask]] = {}
    by_subtitle: dict[str, list[RenameTask]] = {}
    for task in tasks:
        by_target.setdefault(path_key(task.target_video), []).append(task)
        by_stem.setdefault(
            (path_key(task.target_video.parent), task.target_video.stem.casefold()), []
        ).append(task)
        if task.sync_subtitles and task.target_subtitle is not None:
            by_subtitle.setdefault(path_key(task.target_subtitle), []).append(task)
    for group in by_target.values():
        if len(group) > 1:
            mark((task.key for task in group), "冻结计划中存在重复目标视频，整组均未执行")
    for group in by_stem.values():
        if len(group) > 1 and len({path_key(task.target_video) for task in group}) > 1:
            mark((task.key for task in group), "冻结计划中多个任务将使用同一目标主文件名，均未执行")
    for group in by_subtitle.values():
        if len(group) > 1 and len({path_key(task.target_video) for task in group}) > 1:
            mark((task.key for task in group), "冻结计划中多个任务将共用同一目标字幕，均未执行")
    source_owner: dict[str, list[str]] = {}
    for task in tasks:
        source_owner.setdefault(path_key(task.source_video), []).append(task.key)
    for task in tasks:
        owners = source_owner.get(path_key(task.target_video), [])
        if any(owner != task.key for owner in owners):
            problems.setdefault(task.key, "目标当前是其他待处理视频的源文件，不支持链式交换")
    return problems


def execute_frozen_plan(
    frozen: FrozenRenamePlan,
    *,
    stop_event: threading.Event | None = None,
    progress: Callable[[int, int, str], None] | None = None,
    probe_factory: Callable[[], DirectoryProbe] | None = None,
    sleep: Callable[[float], None] | None = None,
    review_delays: Sequence[float] | None = None,
) -> RenameExecutionReport:
    """Execute only the confirmed tasks.

    Cancellation is observed only between groups.  A group already started is
    completed or compensated before any later group is skipped.  A directory
    that becomes unreadable pauses every later write in that directory.

    Each committed write is followed by one immediate read-only observation.
    Only an incomplete/non-success observation enters the injected delay
    sequence (default 0.3, 0.8, 1.5 seconds; at most four observations total).
    Tests inject ``sleep`` and/or ``review_delays``; no write is ever retried.
    """

    stop_event = stop_event or threading.Event()
    factory = probe_factory or DirectoryProbe
    sleeper = sleep if sleep is not None else time.sleep
    delays = VERIFY_DELAYS if review_delays is None else tuple(review_delays)
    tasks = list(frozen.tasks)
    outcomes: list[RenameOutcome] = []
    safety = _frozen_safety_conflicts(tasks)
    paused_dirs: set[str] = set()
    cancelled = False
    error = ""
    current_index = -1

    try:
        for current_index, task in enumerate(tasks):
            if stop_event.is_set():
                cancelled = True
                for rest in tasks[current_index:]:
                    outcomes.append(_not_run_outcome(rest, OUTCOME_CANCELLED, "用户取消，本组未执行"))
                break
            directory_key = path_key(task.source_video.parent)
            if directory_key in paused_dirs:
                outcomes.append(
                    _not_run_outcome(task, OUTCOME_PAUSED, "该目录此前不可访问，已暂停后续写入，本组未执行")
                )
                continue
            if progress is not None:
                try:
                    progress(current_index + 1, len(tasks), task.source_name)
                except Exception:
                    pass
            if task.key in safety:
                outcomes.append(
                    RenameOutcome(
                        key=task.key, source_video=task.source_video, target_video=task.target_video,
                        source_subtitle=task.source_subtitle, target_subtitle=task.target_subtitle,
                        sync_planned=task.sync_subtitles, outcome=OUTCOME_FAILED_UNCHANGED,
                        video_state="source",
                        subtitle_state="source" if task.source_subtitle is not None else "none",
                        steps=("冻结计划安全检查", "未改动任何文件"),
                        reason=safety[task.key],
                    )
                )
                continue
            other_keys = frozenset(
                path_key(other.source_video) for other in tasks if other.key != task.key
            )
            outcome = _execute_group(
                task, factory, other_keys,
                sleeper=sleeper, review_delays=delays, progress=progress,
                group_index=current_index + 1, group_total=len(tasks),
            )
            outcomes.append(outcome)
            if outcome.directory_unavailable:
                paused_dirs.add(directory_key)
    except Exception as exc:
        # Anything unexpected is uncertainty, not success.  The in-flight group
        # was not verified by _execute_group, so explicitly flag it and pause
        # all later writes rather than continuing on a half-known filesystem.
        error = str(exc) or type(exc).__name__
        handled = {item.key for item in outcomes}
        if 0 <= current_index < len(tasks) and tasks[current_index].key not in handled:
            task = tasks[current_index]
            outcomes.append(
                RenameOutcome(
                    key=task.key, source_video=task.source_video, target_video=task.target_video,
                    source_subtitle=task.source_subtitle, target_subtitle=task.target_subtitle,
                    sync_planned=task.sync_subtitles, outcome=OUTCOME_MANUAL_REVIEW,
                    video_state="unknown", subtitle_state="unknown",
                    steps=("执行器发生未预期异常",), reason=f"执行器异常：{error}，状态需人工核对",
                )
            )
            handled.add(task.key)
        for task in tasks[current_index + 1:]:
            if task.key in handled:
                continue
            outcomes.append(
                _not_run_outcome(task, OUTCOME_MANUAL_REVIEW, f"执行器异常后未继续写入：{error}")
            )

    return RenameExecutionReport(
        frozen=frozen,
        outcomes=outcomes,
        cancelled=cancelled,
        error=error,
    )


def _short_video_state(state: str) -> str:
    return {"source": "原路径", "target": "目标路径", "none": "无", "unknown": "无法确认"}.get(state, state)


def _presence_text(ev: VideoEvidence, outcome: RenameOutcome, *, source: bool) -> str:
    if not ev.listing_ok:
        return "未知（目录不可访问）"
    visible = ev.source_visible if source else ev.target_visible
    variants = ev.source_variants if source else ev.target_variants
    is_file = ev.source_is_file if source else ev.target_is_file
    error = ev.source_error if source else ev.target_error
    if visible:
        if len(variants) > 1:
            return "存在多个大小写名称变体：" + "、".join(variants)
        if not is_file:
            return "存在，但不是普通文件"
        if error:
            return "存在，但无法读取其属性"
        return "存在，唯一普通文件"
    other_visible = ev.target_visible if source else ev.source_visible
    other_name = outcome.target_video.name if source else outcome.source_video.name
    if other_visible and set(variants) == {other_name}:
        return "不存在"
    if variants:
        return "预期名称不存在（观察到：" + "、".join(variants[:3]) + "）"
    return "不存在"


def _video_review_line(outcome: RenameOutcome) -> str:
    if outcome.video_observations <= 0:
        if outcome.verification_records:
            return "未进行视频写入后复核"
        return "未发起（执行前预检未通过）"
    return (
        f"共 {outcome.video_observations} 次，含 "
        f"{outcome.video_delayed_rechecks} 次延迟复核"
    )


def _record_line(record: VerificationRecord) -> str:
    prefix = (
        f"{_PHASE_LABELS.get(record.phase, record.phase)}第 {record.round} 次"
        + (f"（等待 {record.wait_seconds:g} 秒）" if record.delayed else "（立即读取）")
    )
    text = f"{prefix}：{record.summary}"
    if record.error:
        text += f"；错误：{record.error}"
    return text


def format_execution_report(report: RenameExecutionReport) -> str:
    """Plain-text, clipboard-ready report: paths, steps and failure reasons."""

    if report.error:
        headline = f"执行器异常：{report.error}"
    elif report.manual_review:
        headline = "部分文件状态不明，需要人工检查"
    elif report.failed:
        headline = "已完成可恢复的处理，部分组失败"
    elif report.cancelled:
        headline = "已按组取消，已开始的组完成或完成补偿"
    else:
        headline = "批量重命名完成"
    lines = [
        "SubtitleFinder 批量重命名明细",
        f"结论：{headline}",
        (
            f"成功视频 {report.succeeded_videos} 个 · 成功同步字幕 {report.succeeded_subtitles} 个 · "
            f"冲突跳过 {report.conflict_skipped} 个 · 不可处理跳过 {report.blocked_skipped} 个 · "
            f"未勾选/已排除 {report.excluded_skipped} 个"
        ),
        (
            f"失败 {report.failed} 个（其中已恢复 {report.restored} 个） · "
            f"需人工检查 {report.manual_review} 个 · 取消未执行 {report.cancelled_not_run} 个 · "
            f"目录暂停未执行 {report.paused} 个"
        ),
        "",
        "处理明细：",
    ]
    for index, outcome in enumerate(report.outcomes, 1):
        if outcome.outcome == OUTCOME_SUCCESS:
            subtitle = (
                f"；字幕已同步：{outcome.source_subtitle.name} → {outcome.target_subtitle.name}"
                if outcome.subtitle_moved else "；未联动字幕"
            )
            review = ""
            if outcome.video_delayed_rechecks:
                review = (
                    f"（只读复核 {outcome.video_observations} 次，"
                    f"含 {outcome.video_delayed_rechecks} 次延迟复核）"
                )
            lines.append(f"{index:02d}. [成功] {outcome.source_video.name} → {outcome.target_video.name}{subtitle}{review}")
            continue
        labels = {
            OUTCOME_FAILED_RESTORED: "失败，已恢复",
            OUTCOME_FAILED_UNCHANGED: "失败，未改动",
            OUTCOME_MANUAL_REVIEW: "需要人工检查",
            OUTCOME_CANCELLED: "已取消，未执行",
            OUTCOME_PAUSED: "目录暂停，未执行",
        }
        lines.extend([
            "",
            f"{index:02d}. [{labels.get(outcome.outcome, outcome.outcome)}]",
        ])
        if outcome.video_visibility:
            lines.append(f"    视频状态：{outcome.video_visibility}")
        if outcome.rename_call:
            lines.append(f"    改名调用：{outcome.rename_call}")
        if outcome.verification_records or outcome.rename_call:
            lines.append(f"    视频复核情况：{_video_review_line(outcome)}")
        if outcome.video_evidence is not None:
            lines.extend([
                f"    原视频：{_presence_text(outcome.video_evidence, outcome, source=True)}",
                f"    目标视频：{_presence_text(outcome.video_evidence, outcome, source=False)}",
            ])
            if outcome.attribute_diff:
                lines.append("    属性对比：" + " / ".join(outcome.attribute_diff))
        if outcome.subtitle_note:
            lines.append(f"    字幕状态：{outcome.subtitle_note}")
        if outcome.next_action:
            lines.append(f"    后续动作：{outcome.next_action}")
        lines.extend([
            f"    源视频：{outcome.source_video}",
            f"    目标视频：{outcome.target_video}",
            f"    源字幕：{outcome.source_subtitle if outcome.source_subtitle is not None else ('无同名字幕' if outcome.subtitle_state == 'none' else '无法确定')}",
            f"    目标字幕：{outcome.target_subtitle if outcome.target_subtitle is not None else '—'}",
            f"    已核实状态：视频（{_short_video_state(outcome.video_state)}），字幕（{_short_video_state(outcome.subtitle_state)}）",
            "    已完成步骤：",
        ])
        if outcome.steps:
            for step_index, step in enumerate(outcome.steps, 1):
                lines.append(f"      {step_index}. {step}")
        else:
            lines.append("      （无）")
        lines.append(f"    原因：{outcome.reason or '未提供'}")
        if outcome.verification_records:
            lines.append("    复核轨迹：")
            for record in outcome.verification_records:
                lines.append("      " + _record_line(record))
    if not report.outcomes:
        lines.append("（本次没有可执行的组）")
    lines.extend([
        "",
        "安全说明：所有改名均为同目录、无覆盖执行；不读取或修改视频/字幕内容；未强制关闭播放器；失败组按已核实状态更新，不虚报成功。",
    ])
    return "\n".join(lines)
