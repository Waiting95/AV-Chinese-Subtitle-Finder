#!/usr/bin/env python3
"""Normalize video filenames and batch find Chinese SRT subtitles on Subtitle Cat."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import errno
from html.parser import HTMLParser
from pathlib import Path
import os
import tempfile
from http.client import HTTPException
import queue
import re
import threading
import time
from urllib.parse import quote, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen
import webbrowser


VERSION = "1.1.2"
__version__ = VERSION
BASE = "https://www.subtitlecat.com/"
DOWNLOAD_WRITE_ATTEMPTS = 3
DOWNLOAD_RETRY_DELAY = 0.25
# CloudDrive/WinFsp-style mounts may reject a durability flush transiently.
# The buffered write already succeeded, so fsync is an optional durability hint.
FSYNC_BEST_EFFORT_ERRNOS = {errno.EBADF, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP}
VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".m4v", ".ts"}
CODE_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{2,8})[-_ ]?(\d{2,6})(?![A-Za-z0-9])")
RESTORED_RE = re.compile(r"(?<![A-Za-z])restored(?![A-Za-z])", re.I)
LTX_RE = re.compile(r"(?<![A-Za-z])LTX(?![A-Za-z])", re.I)
EXISTING_U_RE = re.compile(r"[-_](U)(?![A-Za-z0-9])", re.I)
CHINESE_MARKER_RE = re.compile(r"[-_](UC|C)(?![A-Za-z0-9])", re.I)
# Domain-looking tokens before the real code (for example hhd800.com@JUR-928)
# must not win the "first code-like string" contest.
COMMON_TLDS = {
    "com", "net", "org", "info", "biz", "tv", "cc", "la", "me", "io", "co",
    "xyz", "top", "vip", "club", "site", "online", "live", "app", "pro", "pw",
    "ws", "su", "ru", "cn", "hk", "tw", "jp", "kr", "de", "uk", "us", "ca",
    "in", "icu", "fun", "store", "shop", "website", "space", "link", "bar",
    "bid", "date", "download", "racing", "win", "mobi", "asia", "name", "today",
    "world", "life", "news", "tech", "one", "art", "bet", "cash", "fit", "ink",
    "men", "ml", "ga", "gq", "cf", "tk",
}
# Common camera/technical tokens are not release codes. These are only skipped
# when they appear as a complete code-like token, so real codes keep working.
NON_CODE_PREFIXES = {
    "AAC", "AVC", "BLURAY", "CAPTURE", "CLIP", "COVID", "DISC", "DIVX", "DSC",
    "DSCF", "EPISODE", "FHD", "FULLHD", "HDTV", "HEVC", "IMG", "MOV", "MOVIE",
    "MPEG", "MVIMG", "PART", "PHOTO", "PXL", "REC", "SAMPLE", "SCREEN", "SEASON", "UHD",
    "USB", "VID", "VIDEO", "WEBRIP", "WIFI", "XVID",
}
TIMEOUT = 18
HEADERS = {"User-Agent": f"Mozilla/5.0 (compatible; SubtitleFinder/{VERSION})", "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6"}


def _first_plausible_code(text: str, start: int = 0) -> re.Match[str] | None:
    for match in CODE_RE.finditer(text, start):
        prefix = match.group(1).upper()
        if prefix in NON_CODE_PREFIXES:
            continue
        tail = text[match.end():]
        domain = re.match(r"\.([A-Za-z]{2,10})(?![A-Za-z0-9])", tail)
        if domain and domain.group(1).lower() in COMMON_TLDS:
            continue
        return match
    return None


def _code_match(text: str) -> re.Match[str] | None:
    """Return the code match, preferring the part after the last @ site prefix."""
    at = text.rfind("@")
    if at >= 0:
        match = _first_plausible_code(text, at + 1)
        if match:
            return match
    return _first_plausible_code(text)


def extract_code(filename: str) -> str | None:
    m = _code_match(Path(filename).stem)
    return f"{m.group(1).upper()}-{m.group(2)}" if m else None


def _chinese_marker(suffix: str) -> str | None:
    match = CHINESE_MARKER_RE.search(suffix)
    return match.group(1).upper() if match else None


def normalize_video_name(path: Path) -> Path | None:
    """Return the canonical video path, or None when no code can be extracted.

    Only the basename changes: the parent directory and original extension are
    preserved. Existing files and subtitle sidecars are never touched here.
    """
    path = Path(path)
    if path.suffix.lower() not in VIDEO_EXTS:
        return None
    stem = path.stem
    match = _code_match(stem)
    if not match:
        return None
    code = f"{match.group(1).upper()}-{match.group(2)}"
    suffix = stem[match.end():]
    has_ltx = bool(LTX_RE.search(stem))
    has_u = bool(RESTORED_RE.search(stem)) or has_ltx or bool(EXISTING_U_RE.search(suffix))
    chinese = _chinese_marker(suffix)
    parts = [code]
    if chinese == "UC":
        # UC is one atomic marker and already contains the U. Keep it before
        # LTX and never add a second U: CODE-UC-LTX, not CODE-U-LTX-UC.
        parts.append("UC")
        if has_ltx:
            parts.append("LTX")
    else:
        if has_u:
            parts.append("U")
        if has_ltx:
            parts.append("LTX")
        if chinese:
            parts.append(chinese)
    return path.with_name("-".join(parts) + path.suffix)


def code_in_title(title: str, code: str) -> bool:
    prefix, number = code.split("-", 1)
    return bool(re.search(rf"(?<![A-Za-z0-9]){re.escape(prefix)}[-_ .]?{re.escape(number)}(?!\d)", title, re.I))


def fetch(url: str) -> bytes:
    req = Request(url, headers=HEADERS)
    with urlopen(req, timeout=TIMEOUT) as response:
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status}")
        data = response.read(2_000_001)
        if len(data) > 2_000_000:
            raise RuntimeError("响应超过 2 MB")
        return data


def absolute_url(href: str) -> str:
    url = urlsplit(urljoin(BASE, href))
    return urlunsplit((url.scheme, url.netloc, quote(url.path, safe="/%"), url.query, url.fragment))


class LinkParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str, str]] = []
        self.current: tuple[str, str] | None = None
        self.label: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            d = dict(attrs)
            self.current = (d.get("href", ""), d.get("id", ""))
            self.label = []

    def handle_data(self, data):
        if self.current is not None:
            self.label.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.current is not None:
            self.links.append((self.current[0], self.current[1], " ".join(" ".join(self.label).split())))
            self.current = None


def links(data: bytes) -> list[tuple[str, str, str]]:
    parser = LinkParser()
    parser.feed(data.decode("utf-8", errors="replace"))
    return parser.links


class SearchRowParser(HTMLParser):
    """Read result title and origin from the same search-result row."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: list[tuple[str, str, str]] = []
        self.in_row = False
        self.cell = 0
        self.cell_text: list[str] = []
        self.anchor_href: str | None = None
        self.anchor_text: list[str] | None = None
        self.title = ""
        self.href = ""

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.in_row = True
            self.cell = 0
            self.cell_text = []
            self.title = ""
            self.href = ""
        elif tag == "td" and self.in_row:
            self.cell += 1
        elif tag == "a" and self.in_row and self.cell == 1:
            self.anchor_href = dict(attrs).get("href", "")
            self.anchor_text = []

    def handle_data(self, data):
        if self.in_row and self.cell == 1:
            if self.anchor_text is not None:
                self.anchor_text.append(data)
            else:
                self.cell_text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.anchor_text is not None:
            self.href = self.anchor_href or ""
            self.title = " ".join(" ".join(self.anchor_text).split())
            self.anchor_href = None
            self.anchor_text = None
        elif tag == "tr" and self.in_row:
            origin = " ".join(" ".join(self.cell_text).split())
            if self.href and self.title:
                self.rows.append((self.href, self.title, origin))
            self.in_row = False


def search_rows(data: bytes) -> list[tuple[str, str, str]]:
    parser = SearchRowParser()
    parser.feed(data.decode("utf-8", errors="replace"))
    return parser.rows


def title_score(title: str, code: str) -> int:
    t = title.lower()
    score = 0
    if re.search(r"(?:^|[^a-z])(?:zh[-_. ]?cn|zh[-_. ]?hans|chs|chn|cn)(?:$|[^a-z])", t):
        score += 40
    elif re.search(r"(?:^|[^a-z])(?:zh[-_. ]?tw|zh[-_. ]?hant|cht)(?:$|[^a-z])", t):
        score += 20
    elif re.search(r"(?:^|[^a-z])(?:zh|chinese)(?:$|[^a-z])", t):
        score += 30
    if t.upper() == code:
        score += 100
    if re.search(rf"^{re.escape(code.lower())}[-_](?:a|b)(?:$|[-_. ])", t):
        score -= 30
    if any(x in t for x in ("-ko", ".ko", "korean", "-en", ".en", "english")):
        score -= 10
    if "transcribed" in t or re.search(r"(?:^|[^a-z])(?:ja|japanese)(?:$|[^a-z])", t):
        score -= 10
    return score


@dataclass
class Candidate:
    title: str
    page_url: str
    zh_url: str | None = None
    tw_url: str | None = None


NORMALIZE_RENAMEABLE = "可重命名"
NORMALIZE_UNCHANGED = "无需修改"
NORMALIZE_CHINESE = "视频自带中文字幕"
NORMALIZE_MANUAL = "需要手动处理"
NORMALIZE_TARGET_EXISTS = "冲突：目标已存在"
NORMALIZE_DUPLICATE = "冲突：规范名称重复"
NORMALIZE_FAILED_PREFIX = "重命名失败："


@dataclass
class Item:
    video: Path
    code: str | None
    candidates: list[Candidate] = field(default_factory=list)
    status: str = "待搜索"
    error: str = ""
    normalized: Path | None = None
    normalize_status: str = ""
    can_rename: bool = False


def search(code: str) -> list[Candidate]:
    url = BASE + "index.php?search=" + quote(code)
    found: list[Candidate] = []
    seen = set()
    for href, title, origin in search_rows(fetch(url)):
        if not re.search(r"\btranslated\s+from\s+Chinese\b", origin, re.I):
            continue
        if not re.match(r"^/?subs/\d+/.+\.html$", href, re.I) or not code_in_title(title, code):
            continue
        page = absolute_url(href)
        if page not in seen:
            seen.add(page)
            found.append(Candidate(title, page))
    found.sort(key=lambda x: title_score(x.title, code), reverse=True)
    return found


def inspect(candidate: Candidate) -> Candidate:
    for href, anchor_id, _ in links(fetch(candidate.page_url)):
        if not re.match(r"^/?subs/\d+/.+\.srt$", href, re.I):
            continue
        if anchor_id == "download_zh-CN":
            candidate.zh_url = absolute_url(href)
        elif anchor_id == "download_zh-TW":
            candidate.tw_url = absolute_url(href)
    return candidate


def find_for_item(item: Item) -> Item:
    item.candidates.clear()
    item.error = ""
    if skip_unneeded(item):
        return item
    errors = (OSError, HTTPException, RuntimeError)
    try:
        results = search(item.code)
    except errors as exc:
        item.status = "查询失败，可重试"
        item.error = str(exc)
        return item
    failed = 0
    for candidate in results:
        try:
            inspect(candidate)
        except errors as exc:
            failed += 1
            item.error = str(exc)
        else:
            if candidate.zh_url or candidate.tw_url:
                item.candidates.append(candidate)
        time.sleep(0.2)
    if item.candidates:
        item.status = f"找到 {len(item.candidates)} 个中文来源字幕"
        if failed:
            item.status += f"（{failed} 个候选查询失败，可重试）"
    else:
        item.status = "查询失败，可重试" if failed else "未搜索到中文字幕"
    return item


def srt_looks_valid(data: bytes) -> bool:
    sample = data[:2000].decode("utf-8-sig", errors="replace")
    return bool(re.search(r"\d{2}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[,.]\d{3}", sample))


def _write_subtitle_temp(temporary: Path, data: bytes) -> None:
    with temporary.open("wb") as stream:
        stream.write(data)
        stream.flush()
        try:
            os.fsync(stream.fileno())
        except OSError as exc:
            if exc.errno not in FSYNC_BEST_EFFORT_ERRNOS:
                raise


def _discard_subtitle_temp(temporary: Path) -> None:
    try:
        temporary.unlink(missing_ok=True)
    except OSError:
        # A leftover uniquely named .part is harmless and must not hide a
        # successfully published final subtitle.
        pass


def download(item: Item, candidate: Candidate) -> Path:
    url = candidate.zh_url or candidate.tw_url
    if not url:
        raise RuntimeError("没有中文下载链接")
    destination = subtitle_path(item.video)
    if destination.exists():
        raise FileExistsError(f"已存在：{destination.name}")
    data = fetch(url)
    if not srt_looks_valid(data):
        raise RuntimeError("下载内容不是有效的 SRT 字幕")
    with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".part", delete=False) as file:
        temporary = Path(file.name)
    try:
        for attempt in range(DOWNLOAD_WRITE_ATTEMPTS):
            try:
                _write_subtitle_temp(temporary, data)
                if os.name == "nt":
                    os.rename(temporary, destination)  # Windows refuses an existing destination.
                else:
                    os.link(temporary, destination)
                break
            except OSError as exc:
                # Some virtual/cloud filesystems transiently return EBADF for
                # a valid handle while the mount is busy. Retry with backoff;
                # real conflicts and other errors are never retried.
                if exc.errno != errno.EBADF:
                    raise
                if attempt + 1 >= DOWNLOAD_WRITE_ATTEMPTS:
                    raise OSError(
                        exc.errno,
                        f"写入字幕文件失败（已尝试 {DOWNLOAD_WRITE_ATTEMPTS} 次）：{exc.strerror or exc}",
                    ) from exc
                time.sleep(DOWNLOAD_RETRY_DELAY * (attempt + 1))
    finally:
        try:
            _discard_subtitle_temp(temporary)
        except OSError:
            pass
    return destination


def subtitle_path(video: Path) -> Path:
    return video.with_suffix(".srt")


def has_chinese_video_marker(item: Item) -> bool:
    match = _code_match(item.video.stem)
    if not match:
        return False
    suffix = item.video.stem[match.end():]
    return _chinese_marker(suffix) is not None


def skip_unneeded(item: Item) -> bool:
    if not item.code:
        item.candidates.clear()
        item.status = "未识别番号，需要手动处理"
        return True
    if has_chinese_video_marker(item):
        item.candidates.clear()
        item.status = "已跳过：视频标记含中文字幕"
        return True
    if subtitle_path(item.video).is_file():
        item.candidates.clear()
        item.status = "已跳过：同名字幕已存在"
        return True
    return False


def _path_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _same_path(left: Path, right: Path) -> bool:
    # Keep case differences significant: on Windows a lower-case legacy name
    # can and should still be renamed to the canonical upper-case spelling.
    return os.path.normpath(os.path.abspath(os.fspath(left))) == os.path.normpath(os.path.abspath(os.fspath(right)))


def _is_case_only_alias(source: Path, target: Path) -> bool:
    """True when target exists only as the case-insensitive alias of source."""
    if _path_key(source) != _path_key(target):
        return False
    try:
        return os.path.samefile(source, target)
    except OSError:
        return False


def _refresh_normalization(items: list[Item]) -> None:
    """Recompute normalization preview, existing-target and batch conflicts."""
    target_groups: dict[str, list[Item]] = {}
    for item in items:
        item.can_rename = False
        if not item.code:
            item.normalized = None
            item.normalize_status = NORMALIZE_MANUAL
            continue
        target = normalize_video_name(item.video)
        item.normalized = target
        if target is None:
            item.normalize_status = NORMALIZE_MANUAL
            continue
        if _same_path(item.video, target):
            item.normalize_status = NORMALIZE_CHINESE if has_chinese_video_marker(item) else NORMALIZE_UNCHANGED
            continue
        if os.path.lexists(target) and not _is_case_only_alias(item.video, target):
            item.normalize_status = NORMALIZE_TARGET_EXISTS
            continue
        item.normalize_status = NORMALIZE_CHINESE if has_chinese_video_marker(item) else NORMALIZE_RENAMEABLE
        item.can_rename = True
        target_groups.setdefault(_path_key(target), []).append(item)
    for group in target_groups.values():
        if len(group) > 1:
            for item in group:
                item.can_rename = False
                item.normalize_status = NORMALIZE_DUPLICATE


def _rename_no_overwrite(source: Path, target: Path) -> None:
    """Rename without ever replacing an existing target."""
    if os.name == "nt":
        # Windows os.rename refuses an existing destination atomically.
        os.rename(source, target)
        return
    # POSIX rename() replaces the destination. A hard link is the available
    # atomic no-clobber operation on the same filesystem; then drop the old link.
    os.link(source, target)
    try:
        os.unlink(source)
    except OSError:
        try:
            os.unlink(target)
        except OSError:
            pass
        raise


def rename_video(item: Item) -> bool:
    """Safely rename one Item. Returns True only after the new file is verified."""
    target = normalize_video_name(item.video)
    item.normalized = target
    if target is None:
        item.can_rename = False
        item.normalize_status = NORMALIZE_MANUAL
        return False
    if _same_path(item.video, target):
        item.can_rename = False
        item.normalize_status = NORMALIZE_CHINESE if has_chinese_video_marker(item) else NORMALIZE_UNCHANGED
        return False
    if not item.video.is_file():
        item.can_rename = False
        item.normalize_status = NORMALIZE_FAILED_PREFIX + "原文件不存在"
        return False
    if os.path.lexists(target) and not _is_case_only_alias(item.video, target):
        item.can_rename = False
        item.normalize_status = NORMALIZE_TARGET_EXISTS
        return False
    try:
        _rename_no_overwrite(item.video, target)
    except FileExistsError:
        item.can_rename = False
        item.normalize_status = NORMALIZE_TARGET_EXISTS
        return False
    except OSError as exc:
        item.can_rename = False
        item.normalize_status = NORMALIZE_FAILED_PREFIX + (exc.strerror or str(exc))
        return False
    try:
        entry_names = {entry.name for entry in os.scandir(target.parent)}
    except OSError as exc:
        item.can_rename = False
        item.normalize_status = NORMALIZE_FAILED_PREFIX + (exc.strerror or str(exc))
        return False
    if not target.is_file() or target.name not in entry_names or item.video.name in entry_names:
        item.can_rename = False
        item.normalize_status = NORMALIZE_FAILED_PREFIX + "重命名后文件状态异常"
        return False
    item.video = target
    item.normalized = target
    item.can_rename = False
    item.normalize_status = NORMALIZE_CHINESE if has_chinese_video_marker(item) else NORMALIZE_UNCHANGED
    return True


def rename_videos(items: list[Item]) -> tuple[int, list[Item]]:
    """Rename items previously marked safe by scan_folder. The GUI confirms first."""
    succeeded = 0
    failed: list[Item] = []
    for item in items:
        if not item.can_rename:
            continue
        if rename_video(item):
            succeeded += 1
        else:
            failed.append(item)
    return succeeded, failed


def scan_folder(folder: Path, recursive: bool = False) -> list[Item]:
    files = folder.rglob("*") if recursive else folder.iterdir()
    items: list[Item] = []
    for path in sorted(files):
        if not path.is_file() or path.suffix.lower() not in VIDEO_EXTS:
            continue
        items.append(Item(path, extract_code(path.name)))
    _refresh_normalization(items)
    for item in items:
        skip_unneeded(item)
    return items


def run_cli(folder: Path, recursive: bool, auto_download: bool):
    items = scan_folder(folder, recursive)
    recognized = sum(item.code is not None for item in items)
    print(f"扫描到 {len(items)} 个视频：{recognized} 个已识别番号，{len(items) - recognized} 个需要手动处理")
    print("命令行只搜索字幕，不自动重命名；如需规范化文件名，请使用图形界面的“扫描视频”→“执行重命名”。")
    for item in items:
        if not item.code:
            print(f"未识别 | {item.video.name} | {item.status}")
            continue
        if not skip_unneeded(item):
            find_for_item(item)
        print(f"{item.code} | {item.video.name} | {item.status}")
        if item.error:
            print(f"  错误：{item.error}")
        for candidate in item.candidates:
            print(f"  {candidate.title} | {candidate.page_url}")
        if auto_download and item.candidates and not skip_unneeded(item):
            try:
                print(f"  已保存：{download(item, item.candidates[0])}")
            except (OSError, HTTPException, RuntimeError) as exc:
                print(f"  下载失败：{exc}")
        time.sleep(0.3)


def run_gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title(f"中文字幕批量查找 v{VERSION}")
    root.geometry("1180x760")
    root.minsize(940, 620)
    folder_var = tk.StringVar()
    recursive_var = tk.BooleanVar(value=False)
    status_var = tk.StringVar(value="选择视频所在文件夹，先扫描预览规范文件名")
    events: queue.Queue = queue.Queue()
    items: list[Item] = []
    busy = False
    current_folder: Path | None = None

    top = ttk.Frame(root, padding=10)
    top.pack(fill="x")
    folder_entry = ttk.Entry(top, textvariable=folder_var)
    folder_entry.pack(side="left", fill="x", expand=True)

    def choose_folder():
        folder = filedialog.askdirectory()
        if folder:
            folder_var.set(folder)
            scan()

    folder_button = ttk.Button(top, text="选择文件夹", command=choose_folder)
    folder_button.pack(side="left", padx=6)
    recursive_check = ttk.Checkbutton(
        top, text="包含子文件夹", variable=recursive_var,
        command=lambda: scan() if folder_var.get().strip() else None,
    )
    recursive_check.pack(side="left")

    controls = ttk.Frame(root, padding=(10, 0, 10, 8))
    controls.pack(fill="x")
    video_tree = ttk.Treeview(
        root, columns=("code", "video", "normalized", "rename_status", "status"),
        show="headings", height=11,
    )
    for key, label, width in (
        ("code", "番号", 85),
        ("video", "原始文件名", 300),
        ("normalized", "规范文件名", 240),
        ("rename_status", "处理状态", 190),
        ("status", "字幕状态", 210),
    ):
        video_tree.heading(key, text=label)
        video_tree.column(key, width=width, minwidth=70, anchor="w")
    video_tree.pack(fill="both", expand=True, padx=10)
    ttk.Label(
        root,
        text="流程：扫描预览 →“执行重命名”并确认 → 自动重新扫描 → 批量搜索。仅重命名视频，不改动已有 .srt。",
        padding=(10, 8, 0, 3),
    ).pack(anchor="w")
    candidate_tree = ttk.Treeview(root, columns=("title", "language", "url"), show="headings", height=7)
    for key, label, width in (("title", "字幕标题", 300), ("language", "可用语言", 100), ("url", "来源页面", 500)):
        candidate_tree.heading(key, text=label)
        candidate_tree.column(key, width=width, anchor="w")
    candidate_tree.pack(fill="both", expand=True, padx=10)
    ttk.Label(
        root,
        text="仅接受来源标记为 translated from Chinese 的字幕；双击候选可打开来源网页",
        padding=(10, 6, 0, 0),
    ).pack(anchor="w")
    ttk.Label(root, textvariable=status_var, padding=10).pack(anchor="w")

    def display_name(item: Item) -> str:
        if current_folder is not None:
            try:
                return str(item.video.relative_to(current_folder))
            except ValueError:
                pass
        return item.video.name

    def normalized_text(item: Item) -> str:
        return item.normalized.name if item.normalized is not None else "未识别"

    def selected_item() -> Item | None:
        selection = video_tree.selection()
        return items[int(selection[0])] if selection else None

    def refresh_candidates(_=None):
        candidate_tree.delete(*candidate_tree.get_children())
        item = selected_item()
        if item:
            for i, candidate in enumerate(item.candidates):
                langs = ", ".join(x for x, ok in (("简体", candidate.zh_url), ("繁体", candidate.tw_url)) if ok)
                candidate_tree.insert("", "end", iid=str(i), values=(candidate.title, langs, candidate.page_url))

    video_tree.bind("<<TreeviewSelect>>", refresh_candidates)

    def open_page(_=None):
        item = selected_item()
        selection = candidate_tree.selection()
        if item and selection:
            webbrowser.open(item.candidates[int(selection[0])].page_url)

    candidate_tree.bind("<Double-1>", open_page)

    def set_busy(value: bool):
        nonlocal busy
        busy = value
        for button in (scan_btn, rename_btn, search_btn, download_btn, all_btn, folder_entry, folder_button, recursive_check):
            button.configure(state="disabled" if value else "normal")

    def clear_results(*_):
        nonlocal current_folder
        items.clear()
        current_folder = None
        video_tree.delete(*video_tree.get_children())
        candidate_tree.delete(*candidate_tree.get_children())
        status_var.set("请选择文件夹或扫描当前路径")

    folder_var.trace_add("write", clear_results)

    def scan() -> bool:
        nonlocal current_folder
        if busy:
            return False
        clear_results()
        path = folder_var.get().strip()
        folder = Path(path)
        if not path or not folder.is_dir():
            messagebox.showerror("文件夹无效", "请先选择视频所在文件夹")
            return False
        try:
            items.extend(scan_folder(folder, recursive_var.get()))
        except OSError as exc:
            messagebox.showerror("扫描失败", str(exc))
            return False
        current_folder = folder
        for i, item in enumerate(items):
            video_tree.insert(
                "", "end", iid=str(i),
                values=(item.code or "未识别", display_name(item), normalized_text(item), item.normalize_status, item.status),
            )
        recognized = sum(item.code is not None for item in items)
        renameable = sum(item.can_rename for item in items)
        conflicts = sum(item.normalize_status.startswith("冲突") for item in items)
        status_var.set(
            f"扫描到 {len(items)} 个视频：{recognized} 个已识别番号，{len(items) - recognized} 个需要手动处理；"
            f"可重命名 {renameable} 个，冲突 {conflicts} 个"
        )
        return True

    def rename_now():
        if busy:
            return
        if not items:
            messagebox.showinfo("没有视频", "请先选择文件夹并扫描视频")
            return
        _refresh_normalization(items)
        for i, item in enumerate(items):
            video_tree.set(str(i), "normalized", normalized_text(item))
            video_tree.set(str(i), "rename_status", item.normalize_status)
        targets = [item for item in items if item.can_rename]
        if not targets:
            status_var.set(f"没有可安全重命名的视频；{len(items)} 个视频保持原样")
            messagebox.showinfo("没有可重命名的视频", "当前没有可安全重命名的视频。请查看“处理状态”列中的“冲突”或“需要手动处理”提示。")
            return
        lines = [f"{display_name(item)}  →  {item.normalized.name if item.normalized else '?'}" for item in targets]
        preview = "\n".join(lines[:12])
        if len(lines) > 12:
            preview += f"\n……另有 {len(lines) - 12} 个"
        message = (
            f"将重命名 {len(targets)} 个视频：\n\n{preview}\n\n"
            "安全说明：\n"
            "• 只重命名“可重命名”的视频，不覆盖任何已有文件\n"
            "• 目标冲突或无法识别番号的视频保持不变\n"
            "• 只改视频文件名，不改动、不删除、不重命名已有 .srt 字幕\n\n"
            "确认执行重命名吗？"
        )
        if not messagebox.askyesno("确认重命名", message, icon="warning", default=messagebox.NO):
            status_var.set("已取消重命名，没有文件被修改")
            return
        succeeded = 0
        failed: list[Item] = []
        failure_notes: dict[str, str] = {}
        for item in targets:
            if rename_video(item):
                succeeded += 1
            else:
                failed.append(item)
                failure_notes[_path_key(item.video)] = item.normalize_status
        failure_details = [f"{item.video.name}（{item.normalize_status}）" for item in failed]
        refreshed = scan()
        if refreshed:
            for i, item in enumerate(items):
                note = failure_notes.get(_path_key(item.video))
                if note:
                    item.normalize_status = note
                    video_tree.set(str(i), "rename_status", note)
        if failed:
            detail = "；".join(failure_details[:5])
            if len(failure_details) > 5:
                detail += f"；……另有 {len(failure_details) - 5} 个"
            summary = f"重命名结束：成功 {succeeded} 个，失败 {len(failed)} 个。{detail}"
            status_var.set(summary)
            if refreshed:
                messagebox.showwarning("部分重命名失败", summary + "\n\n失败项保留原文件名，可查看列表或重试。")
        else:
            status_var.set(
                f"已重命名 {succeeded} 个视频并刷新列表。接下来可点“批量搜索”；"
                "已有同名 .srt 或带 -C/-UC 的视频会自动跳过。"
            )

    def search_all():
        if busy:
            return
        if not items:
            scan()
        if not items:
            return
        set_busy(True)

        def worker():
            try:
                for i, item in enumerate(items):
                    if not skip_unneeded(item):
                        events.put(("progress", f"正在搜索 {i + 1}/{len(items)}：{item.code}"))
                        try:
                            find_for_item(item)
                        except Exception as exc:
                            item.status = "搜索失败"
                            item.error = str(exc)
                    events.put(("search", i, item.status))
                    time.sleep(0.3)
            finally:
                events.put(("done",))

        threading.Thread(target=worker, daemon=True).start()

    def download_items(all_found: bool):
        if busy:
            return
        targets = [i for i, item in enumerate(items) if item.candidates] if all_found else ([int(video_tree.selection()[0])] if video_tree.selection() else [])
        for i in targets:
            if skip_unneeded(items[i]):
                video_tree.set(str(i), "status", items[i].status)
        targets = [i for i in targets if items[i].candidates]
        if not targets:
            messagebox.showinfo("没有待下载字幕", "请先搜索并选择有候选字幕、且尚无同名字幕的视频")
            return
        selected_video = video_tree.selection()
        selected_candidate = candidate_tree.selection()
        choices = [(i, items[i].candidates[int(selected_candidate[0])] if not all_found and selected_video == (str(i),) and selected_candidate else items[i].candidates[0]) for i in targets]
        set_busy(True)

        def worker():
            try:
                for count, (i, candidate) in enumerate(choices, 1):
                    item = items[i]
                    events.put(("progress", f"正在下载 {count}/{len(choices)}：{item.code}"))
                    try:
                        path = download(item, candidate)
                        item.status = "已下载 " + path.name
                    except Exception as exc:
                        item.status = "下载失败：" + str(exc)
                    events.put(("download", i, item.status))
                    time.sleep(0.3)
            finally:
                events.put(("done",))

        threading.Thread(target=worker, daemon=True).start()

    scan_btn = ttk.Button(controls, text="扫描视频", command=scan)
    scan_btn.pack(side="left")
    rename_btn = ttk.Button(controls, text="执行重命名", command=rename_now)
    rename_btn.pack(side="left", padx=8)
    search_btn = ttk.Button(controls, text="批量搜索", command=search_all)
    search_btn.pack(side="left")
    download_btn = ttk.Button(controls, text="下载选中字幕", command=lambda: download_items(False))
    download_btn.pack(side="left", padx=8)
    all_btn = ttk.Button(controls, text="下载全部最佳候选", command=lambda: download_items(True))
    all_btn.pack(side="left")

    def process_events():
        try:
            while True:
                event = events.get_nowait()
                if event[0] == "done":
                    set_busy(False)
                    status_var.set("操作完成")
                elif event[0] == "progress":
                    status_var.set(event[1])
                else:
                    _, i, message = event
                    video_tree.set(str(i), "status", message)
                    status_var.set(f"{items[i].code or '未识别'}：{message}")
                    if video_tree.selection() == (str(i),):
                        refresh_candidates()
        except queue.Empty:
            pass
        root.after(150, process_events)

    root.after(150, process_events)
    root.mainloop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="按本地视频文件名中的番号搜索 Subtitle Cat 中文字幕；图形界面还支持规范化视频文件名")
    parser.add_argument("folder", nargs="?", type=Path, help="视频文件夹；不填写则打开图形界面")
    parser.add_argument("--recursive", action="store_true", help="扫描子文件夹")
    parser.add_argument("--download", action="store_true", help="自动下载每个视频的最佳候选")
    args = parser.parse_args()
    if args.folder:
        if not args.folder.is_dir():
            parser.error("文件夹不存在")
        run_cli(args.folder, args.recursive, args.download)
    else:
        run_gui()
