"""Dropped-file/folder sources and background-safe local scanning for v2.0.2.

This module knows nothing about Qt or networking.  A drag import is a
replace/append scan at the level of a *source set*:

* direct file sources scan only that file, regardless of the recursive switch;
* directory sources scan that directory (recursively when requested);
* APPEND keeps existing Item objects and returns only newly discovered items;
* REPLACE returns a fresh item list and never mutates the active list.

The caller commits the returned data.  Cancellation and errors therefore leave
the visible workbench intact.
"""

from __future__ import annotations

from copy import copy
from dataclasses import dataclass, field
import os
from pathlib import Path
import stat as stat_module
from typing import Iterable, Mapping, Sequence

import subtitle_finder as core


SOURCE_FILE = "file"
SOURCE_DIRECTORY = "directory"
_SOURCE_TYPES = {SOURCE_FILE, SOURCE_DIRECTORY}
MODE_REPLACE = "replace"
MODE_APPEND = "append"
_MODES = {MODE_REPLACE, MODE_APPEND}


class ImportCancelled(RuntimeError):
    """The user cancelled before the scan result was committed."""


@dataclass(frozen=True)
class ImportSource:
    """One top-level item deliberately dragged in (or typed as a directory).

    ``recursive`` only affects directory sources.  A direct file source never
    expands to its parent directory, even when the switch is on.
    """

    path: Path
    source_type: str
    recursive: bool = False

    def __post_init__(self) -> None:
        if self.source_type not in _SOURCE_TYPES:
            raise ValueError(f"Unknown import source type: {self.source_type!r}")
        object.__setattr__(self, "path", normalize_source_path(self.path))
        object.__setattr__(self, "recursive", bool(self.recursive))

    @property
    def is_directory(self) -> bool:
        return self.source_type == SOURCE_DIRECTORY

    @property
    def is_file(self) -> bool:
        return self.source_type == SOURCE_FILE


@dataclass(frozen=True)
class ImportIssue:
    """A non-fatal problem encountered while resolving/scanning one path."""

    path: Path
    reason: str
    kind: str = "entry"  # "directory" | "file" | "entry"


@dataclass
class ImportResult:
    """Outcome returned by the background scanner.

    ``new_items`` (alias ``items``) are only the fresh items from this scan.
    In APPEND mode the caller keeps its existing objects and extends the model
    with these, preserving search results, candidates and selections.
    """

    sources: list[ImportSource] = field(default_factory=list)
    new_items: list[core.Item] = field(default_factory=list)
    added: int = 0
    duplicates: int = 0
    ignored: int = 0
    errors: list[ImportIssue] = field(default_factory=list)
    empty_directories: int = 0
    mode: str = MODE_REPLACE
    # APPEND only: computed target-name preview for the already-visible items.
    # The worker computes these on throwaway copies so cancellation cannot
    # mutate existing items before a result is committed.
    existing_normalization: list[tuple[Path | None, str, bool]] = field(default_factory=list)

    @property
    def items(self) -> list[core.Item]:
        return self.new_items

    @property
    def failed_directories(self) -> int:
        return sum(1 for issue in self.errors if issue.kind == "directory")

    @property
    def other_errors(self) -> int:
        return len(self.errors) - self.failed_directories


@dataclass(frozen=True)
class DragSummary:
    """Cheap, strictly lexical summary used while hovering (no filesystem I/O)."""

    videos: int
    folders: int
    ignored: int

    @property
    def total(self) -> int:
        return self.videos + self.folders + self.ignored

    @property
    def acceptable(self) -> int:
        return self.videos + self.folders


@dataclass(frozen=True)
class SourceDisplay:
    """Presentation-only text for the path bar and its full hover details."""

    text: str
    tooltip: str
    editable: bool
    caption: str


def normalize_source_path(path: str | os.PathLike[str]) -> Path:
    """Absolute, collapse ``.``/``..``/duplicate separators without resolving links."""

    return Path(os.path.abspath(os.path.normpath(os.fspath(path))))


def source_path_key(path: str | os.PathLike[str]) -> str:
    """Case/separator-normalised full-path key used for every dedup decision."""

    return os.path.normcase(os.path.abspath(os.path.normpath(os.fspath(path))))


def summarize_drop_paths(paths: Iterable[str | os.PathLike[str]]) -> DragSummary:
    """Count top-level items from Explorer URLs without touching disk or network.

    Directories normally have no suffix and videos use ``VIDEO_EXTS``.  A name
    with another suffix is treated as an unsupported file for this lightweight
    preview; the actual drop resolves the real type with a top-level stat and
    still supports directories containing dots in their names.
    """

    videos = folders = ignored = 0
    for raw in paths:
        text = str(raw)
        if not text:
            continue
        suffix = Path(text).suffix.casefold()
        if suffix in core.VIDEO_EXTS:
            videos += 1
        elif suffix:
            ignored += 1
        else:
            folders += 1
    return DragSummary(videos, folders, ignored)


def summarize_sources(sources: Sequence[ImportSource]) -> DragSummary:
    videos = sum(1 for source in sources if source.is_file)
    folders = sum(1 for source in sources if source.is_directory)
    return DragSummary(videos, folders, 0)


def _check_cancel(stop_event) -> None:
    if stop_event is not None and stop_event.is_set():
        raise ImportCancelled("import cancelled")


def _safe_reason(exc: BaseException) -> str:
    text = getattr(exc, "strerror", None) or str(exc) or type(exc).__name__
    return str(text)


def _is_link_like(entry: os.DirEntry) -> bool:
    """True for symlinks *and* Windows junctions (never recurse through them)."""

    try:
        if entry.is_symlink():
            return True
        checker = getattr(entry, "is_junction", None)
        return bool(checker()) if checker is not None else False
    except OSError:
        return True


def _directory_identity(path: Path, st: os.stat_result) -> tuple:
    if st.st_ino:
        return (int(st.st_dev), int(st.st_ino))
    return ("path", source_path_key(path))


def _walk_directory(
    root: Path,
    recursive: bool,
    stop_event,
    seen_directories: set,
    issues: list[ImportIssue],
) -> list[Path]:
    """Collect video files beneath one source, tolerating individual errors.

    The top-level directory itself may be a valid symlink/junction because the
    user explicitly chose it.  Descendants are never followed through links or
    junctions.  Successfully visited directory identities are shared across
    sources, which makes overlapping parent/child roots scan each directory at
    most once and protects against directory cycles.
    """

    _check_cancel(stop_event)
    try:
        root_st = os.stat(root)
    except OSError as exc:
        issues.append(ImportIssue(root, _safe_reason(exc), "directory"))
        return []
    if not stat_module.S_ISDIR(root_st.st_mode):
        issues.append(ImportIssue(root, "路径已不再是文件夹", "directory"))
        return []
    identity = _directory_identity(root, root_st)
    if identity in seen_directories:
        return []
    try:
        with os.scandir(root) as iterator:
            entries = sorted(list(iterator), key=lambda entry: entry.name.casefold())
    except OSError as exc:
        issues.append(ImportIssue(root, _safe_reason(exc), "directory"))
        return []
    seen_directories.add(identity)
    _check_cancel(stop_event)

    found: list[Path] = []
    subdirectories: list[Path] = []
    for entry in entries:
        _check_cancel(stop_event)
        try:
            if _is_link_like(entry):
                # Never include nested links in files or recursion.  This also
                # prevents Windows junction cycles and network shortcuts from
                # escaping the user's chosen source tree.
                continue
            if entry.is_dir(follow_symlinks=False):
                if recursive:
                    subdirectories.append(Path(entry.path))
                continue
            if not entry.is_file(follow_symlinks=False):
                continue
        except OSError as exc:
            issues.append(ImportIssue(Path(entry.path), _safe_reason(exc), "entry"))
            continue
        try:
            if Path(entry.path).suffix.casefold() in core.VIDEO_EXTS:
                found.append(Path(entry.path))
        except (TypeError, ValueError):
            # A malformed name should never abort a batch of otherwise valid
            # videos; it simply is not a supported video suffix.
            continue

    for child in reversed(subdirectories):
        found.extend(_walk_directory(child, recursive, stop_event, seen_directories, issues))
    return found


def _add_issue(issues: list[ImportIssue], seen_issues: set, issue: ImportIssue) -> None:
    key = (issue.kind, source_path_key(issue.path), issue.reason)
    if key in seen_issues:
        return
    seen_issues.add(key)
    issues.append(issue)


def scan_import_sources(
    sources: Sequence[ImportSource],
    *,
    append: bool = False,
    existing_items: Sequence[core.Item] | None = None,
    stop_event=None,
) -> ImportResult:
    """Scan an already-resolved source set.  Never touches the network.

    The same path may occur more than once in ``sources`` (for example an
    Explorer selection repeated twice).  Such occurrences are naturally folded
    by normalized video-path keys and reported once in ``duplicates``.
    """

    mode = MODE_APPEND if append else MODE_REPLACE
    issues: list[ImportIssue] = []
    seen_issues: set = set()
    _initial_ignored = 0
    valid_sources: list[ImportSource] = []
    seen_source_dict: dict[tuple[str, str], int] = {}
    directories: list[ImportSource] = []
    direct_files: list[Path] = []

    for original in sources:
        _check_cancel(stop_event)
        try:
            source = ImportSource(original.path, original.source_type, original.recursive)
        except (TypeError, ValueError) as exc:
            _add_issue(issues, seen_issues, ImportIssue(Path(str(original.path)), str(exc), "entry"))
            continue
        try:
            st = os.stat(source.path)
        except OSError as exc:
            _add_issue(
                issues, seen_issues,
                ImportIssue(source.path, _safe_reason(exc), source.source_type),
            )
            continue
        if source.is_directory:
            if not stat_module.S_ISDIR(st.st_mode):
                _add_issue(issues, seen_issues, ImportIssue(source.path, "路径已不再是文件夹", "directory"))
                continue
        else:
            if not stat_module.S_ISREG(st.st_mode):
                _add_issue(issues, seen_issues, ImportIssue(source.path, "路径已不再是文件", "file"))
                continue
            if source.path.suffix.casefold() not in core.VIDEO_EXTS:
                _initial_ignored += 1
                continue

        key = (source.source_type, source_path_key(source.path))
        if key not in seen_source_dict:
            seen_source_dict[key] = len(valid_sources)
            valid_sources.append(source)
        # Keep every valid occurrence in the work lists.  Repeating a file is
        # counted by duplicate path keys; repeating a directory is skipped by
        # the shared directory-identity set without inflating any statistic.
        if source.is_directory:
            directories.append(source)
        else:
            direct_files.append(source.path)

    # Parents before children: a recursive parent consumes the child root and
    # the child occurrence then does zero repeated filesystem traversal.
    directories.sort(key=lambda s: (len(s.path.parts), os.fspath(s.path).casefold()))
    found: list[Path] = []
    seen_directories: set = set()
    empty_directories = 0
    for source in directories:
        _check_cancel(stop_event)
        issues_before = len(issues)
        try:
            root_st = os.stat(source.path)
        except OSError as exc:
            _add_issue(issues, seen_issues, ImportIssue(source.path, _safe_reason(exc), "directory"))
            continue
        identity = _directory_identity(source.path, root_st)
        if identity in seen_directories:
            continue
        found_here = _walk_directory(
            source.path, source.recursive, stop_event, seen_directories, issues
        )
        found.extend(found_here)
        # A directory is "empty" only when traversal was readable throughout
        # and yielded no supported videos.  Permission failures are anomalies,
        # not empty folders; link-only trees likewise are not misreported.
        if not found_here and len(issues) == issues_before:
            empty_directories += 1

    for path in direct_files:
        _check_cancel(stop_event)
        # Confirm each occurrence still exists as a regular file.  One vanished
        # file is recorded and skipped while the remaining direct files survive.
        try:
            st = os.stat(path)
        except OSError as exc:
            _add_issue(issues, seen_issues, ImportIssue(path, _safe_reason(exc), "file"))
            continue
        if not stat_module.S_ISREG(st.st_mode):
            _add_issue(issues, seen_issues, ImportIssue(path, "路径已不再是文件", "file"))
            continue
        found.append(path)

    existing_keys: set[str] = set()
    if append and existing_items:
        existing_keys = {source_path_key(item.video) for item in existing_items}
    # De-duplicate in encounter order, so the first spelling supplied by the
    # user wins (Windows accepts a different case, but the real Explorer name
    # must not be rewritten just because another spelling sorted first).
    ordered = list(found)
    seen: set[str] = set()
    duplicate_keys: set[str] = set()
    new_items: list[core.Item] = []
    for path in ordered:
        _check_cancel(stop_event)
        key = source_path_key(path)
        if key in seen or key in existing_keys:
            duplicate_keys.add(key)
            continue
        # A directory entry can disappear between os.scandir and commit (common
        # on CloudDrive/NAS).  Re-check regular-file existence per newly kept
        # path; one vanished item becomes a recorded error, never a crash or
        # an Item pointing at a nonexistent file.
        try:
            st = os.stat(path)
        except OSError as exc:
            _add_issue(issues, seen_issues, ImportIssue(path, _safe_reason(exc), "file"))
            continue
        if not stat_module.S_ISREG(st.st_mode):
            _add_issue(issues, seen_issues, ImportIssue(path, "路径已不再是文件", "file"))
            continue
        seen.add(key)
        new_items.append(core.Item(path, core.extract_code(path.name)))
    new_items.sort(key=lambda item: (os.fspath(item.video).casefold(), os.fspath(item.video)))

    # Only new items are touched.  Existing items are never re-created or
    # normalized here, so APPEND preserves their candidates, statuses and IDs.
    if new_items:
        core._refresh_normalization(new_items)
        for item in new_items:
            core.skip_unneeded(item)
    _check_cancel(stop_event)

    return ImportResult(
        sources=list(valid_sources),
        new_items=new_items,
        added=len(new_items),
        duplicates=len(duplicate_keys),
        ignored=_initial_ignored,
        errors=issues,
        empty_directories=empty_directories,
        mode=mode,
    )


def scan_import(
    paths: Sequence[str | os.PathLike[str]],
    *,
    recursive: bool = False,
    append: bool = False,
    existing_items: Sequence[core.Item] | None = None,
    stop_event=None,
) -> ImportResult:
    """Resolve top-level dropped paths, then scan in the background worker."""

    mode = MODE_APPEND if append else MODE_REPLACE
    issues: list[ImportIssue] = []
    seen_issues: set = set()
    sources: list[ImportSource] = []
    ignored = 0
    for raw in paths:
        _check_cancel(stop_event)
        text = os.fspath(raw) if isinstance(raw, os.PathLike) else str(raw or "")
        if not text:
            ignored += 1
            continue
        path = normalize_source_path(text)
        try:
            st = os.stat(path)
        except OSError as exc:
            kind = "file" if path.suffix.casefold() in core.VIDEO_EXTS else "entry"
            _add_issue(issues, seen_issues, ImportIssue(path, _safe_reason(exc), kind))
            continue
        if stat_module.S_ISDIR(st.st_mode):
            sources.append(ImportSource(path, SOURCE_DIRECTORY, recursive))
        elif stat_module.S_ISREG(st.st_mode):
            if path.suffix.casefold() not in core.VIDEO_EXTS:
                ignored += 1
                continue
            sources.append(ImportSource(path, SOURCE_FILE))
        else:
            ignored += 1

    result = scan_import_sources(
        sources, append=append, existing_items=existing_items, stop_event=stop_event
    )
    result.mode = mode
    result.ignored += ignored
    # Resolution and the deeper scan can both observe a path error (for
    # example a folder removed between stats); show that path once.
    for issue in result.errors:
        _add_issue(issues, seen_issues, issue)
    result.errors = issues
    return result


def plan_append_normalization(
    existing_items: Sequence[core.Item], new_items: Sequence[core.Item], stop_event=None
) -> list[tuple[Path | None, str, bool]]:
    """Recompute rename-target preview across old + new without mutating old.

    Called in the import worker.  ``_refresh_normalization`` performs filesystem
    existence checks, which must never run on the UI thread for a large list.
    New items may be updated in place (not visible yet); existing items are only
    read through shallow copies.  The GUI applies the returned states atomically
    after the worker finishes.
    """

    old_count = len(existing_items)
    copies = [copy(item) for item in existing_items]
    combined = copies + list(new_items)
    core._refresh_normalization(combined)
    _check_cancel(stop_event)
    return [
        (item.normalized, item.normalize_status, item.can_rename)
        for item in combined[:old_count]
    ]


def merge_import_sources(
    existing: Sequence[ImportSource], incoming: Sequence[ImportSource]
) -> list[ImportSource]:
    """Union of source lists, preserving order and refreshing newer settings."""

    out: list[ImportSource] = []
    index: dict[tuple[str, str], int] = {}
    for source in [*existing, *incoming]:
        normalized = ImportSource(source.path, source.source_type, source.recursive)
        key = (normalized.source_type, source_path_key(normalized.path))
        if key in index:
            out[index[key]] = normalized
        else:
            index[key] = len(out)
            out.append(normalized)
    return out


def update_import_recursive(sources: Sequence[ImportSource], recursive: bool) -> list[ImportSource]:
    """Apply the live top-bar switch to directory sources; direct files ignore it."""

    return [
        ImportSource(s.path, s.source_type, bool(recursive) if s.is_directory else False)
        for s in sources
    ]


def remap_file_sources(
    sources: Sequence[ImportSource], old_to_new: Mapping[str | os.PathLike[str], str | os.PathLike[str]]
) -> list[ImportSource]:
    """Carry explicitly imported file sources across an internal rename.

    ``old_to_new`` is keyed by any spelling of the old path.  Directory sources
    need no remap: a later directory rescan naturally sees the new filename.
    """

    remapped: dict[str, Path] = {
        source_path_key(old): normalize_source_path(new) for old, new in old_to_new.items()
    }
    out: list[ImportSource] = []
    seen: set[tuple[str, str]] = set()
    for source in sources:
        path = source.path
        if source.is_file:
            path = remapped.get(source_path_key(path), path)
        normalized = ImportSource(path, source.source_type, source.recursive)
        key = (normalized.source_type, source_path_key(normalized.path))
        if key not in seen:
            seen.add(key)
            out.append(normalized)
    return out


def describe_import_sources(sources: Sequence[ImportSource]) -> SourceDisplay:
    """Path-bar summary and full tooltip.  Never return a label as a filesystem path."""

    items = list({(s.source_type, source_path_key(s.path)): s for s in sources}.values())
    if not items:
        return SourceDisplay("", "", False, "当前目录")
    directories = [s for s in items if s.is_directory]
    files = [s for s in items if s.is_file]
    text = ""
    editable = False
    caption = "导入来源"
    if len(items) == 1 and directories:
        only = directories[0]
        text = os.fspath(only.path)
        editable = True
        caption = "当前目录"
    elif len(items) == 1 and files:
        only_file = files[0]
        text = f"视频文件 · {os.fspath(only_file.path)}"
    elif not directories and files:
        parents = {source_path_key(s.path.parent) for s in files}
        if len(parents) == 1:
            text = f"{os.fspath(files[0].path.parent)} · 已选 {len(files)} 个视频"
        else:
            text = f"已导入 {len(files)} 个视频（来自 {len(parents)} 个目录）"
    elif directories and not files:
        if len(items) == len(directories):
            text = f"已导入 {len(directories)} 个文件夹"
    else:
        text = f"混合来源 · {len(directories)} 个文件夹、{len(files)} 个视频"
    if not text:  # defensive fallback, should never be visible as a real path
        text = "导入来源"

    lines = [f"导入来源：{len(directories)} 个文件夹，{len(files)} 个视频"]
    for i, source in enumerate(items, 1):
        if source.is_directory:
            state = "包含子文件夹" if source.recursive else "仅当前文件夹"
            lines.append(f"{i}. 文件夹（{state}）\n   {os.fspath(source.path)}")
        else:
            lines.append(f"{i}. 视频文件\n   {os.fspath(source.path)}")
    return SourceDisplay(text, "\n".join(lines), editable, caption)


def format_import_outcome(result: ImportResult) -> tuple[str, str, str]:
    """Return (toast text, tone, icon name) for the GUI without losing counts."""

    error_parts: list[str] = []
    if result.failed_directories:
        error_parts.append(f"{result.failed_directories} 个目录无法访问")
    if result.other_errors:
        error_parts.append(f"{result.other_errors} 个路径不可用")

    if result.added == 0:
        if result.duplicates > 0 and not error_parts:
            return ("所选视频均已在当前列表中", "info", "info")
        if not error_parts:
            return ("未发现支持的视频文件，已保留当前列表", "info", "info")
        parts = ["导入完成", "新增 0 个视频"]
        if result.duplicates:
            parts.append(f"重复 {result.duplicates} 个")
        if result.ignored:
            parts.append(f"忽略 {result.ignored} 个")
        parts.extend(error_parts)
        return (" · ".join(parts), "warning", "alertTriangle")

    parts = ["导入完成", f"新增 {result.added} 个视频"]
    if result.duplicates:
        parts.append(f"重复 {result.duplicates} 个")
    if result.ignored:
        parts.append(f"忽略 {result.ignored} 个")
    if result.empty_directories:
        parts.append(f"{result.empty_directories} 个文件夹无视频")
    parts.extend(error_parts)
    if error_parts:
        return (" · ".join(parts), "warning", "alertTriangle")
    return (" · ".join(parts), "success", "checkCircle")
