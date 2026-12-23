#!/usr/bin/env python3
"""Normalize video filenames and batch find Chinese SRT subtitles on Subtitle Cat."""

from __future__ import annotations

import argparse
import codecs
from dataclasses import dataclass, field
import errno
import html
from html.parser import HTMLParser
import math
from pathlib import Path
import os
import random
import tempfile
from http.client import HTTPException
import queue
import re
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen
import webbrowser

from rate_limiter import AdaptiveRateLimiter, RequestCancelled, parse_retry_after
from search_cache import (
    Candidate,
    SearchCache,
)
from search_scheduler import (
    OUTCOME_CANCELLED,
    OUTCOME_ERROR,
    OUTCOME_FOUND,
    OUTCOME_NOT_FOUND,
    OUTCOME_PARTIAL,
    QueryOutcome,
    SearchScheduler,
    SearchStats,
    SkipDecision,
)
from settings import (
    DEFAULT_SETTINGS,
    SettingsError,
    SettingsStore,
    SearchSettings,
    app_data_dir,
    cache_path_for,
    parse_settings_fields,
    settings_path_for,
)

VERSION = "2.1.0"
__version__ = VERSION
BASE = "https://www.subtitlecat.com/"
DOWNLOAD_WRITE_ATTEMPTS = 3
DOWNLOAD_RETRY_DELAY = 0.25
# CloudDrive/115 can lose a newly written temporary item before os.rename
# publishes it (WinError 2 / ENOENT). Re-stage with a fresh temporary file for
# these transient filesystem errors, just as the existing code retries EBADF.
DOWNLOAD_RETRYABLE_ERRNOS = frozenset({errno.EBADF, errno.ENOENT})
# CloudDrive/WinFsp-style mounts may reject a durability flush transiently.
# The buffered write already succeeded, so fsync is an optional durability hint.
FSYNC_BEST_EFFORT_ERRNOS = {errno.EBADF, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP}
VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".m4v", ".ts"}
CODE_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{2,8})[-_ ]?(\d{2,6})(?![A-Za-z0-9])")
RESTORED_RE = re.compile(r"(?<![A-Za-z])restored(?![A-Za-z])", re.I)
RESTORED_WM_RE = re.compile(r"(?<![A-Za-z0-9])restored_wm(?![A-Za-z0-9])", re.I)
LTX_RE = re.compile(r"(?<![A-Za-z])LTX(?![A-Za-z])", re.I)
EXISTING_U_RE = re.compile(r"[-_](U)(?![A-Za-z0-9])", re.I)
CHINESE_MARKER_RE = re.compile(r"[-_](UC|C)(?![A-Za-z0-9])", re.I)
TRAILING_NOTE_RE = re.compile(r"(?:\s*(?:（[^（）]*）|\([^()]*\)|【[^【】]*】|\[[^\[\]]*\]))+\s*$")
# Explicit numeric parts such as DV-939-1 .. DV-939-4, DVAJ-058-1 or
# DV-939-01.  Only a standalone one/two digit token can be a part: 4K,
# 1080P and four-digit years never match this pattern.
SEGMENT_TOKEN_RE = re.compile(r"[-_](\d{1,2})(?![A-Za-z0-9])")
# A part is allowed to be followed only by existing release/version markers.
SEGMENT_TAIL_RE = re.compile(
    r"^(?:[-_ .]*(?:U|LTX|UC|C|restored(?:_wm)?))*[-_ .]*$", re.I
)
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
MIN_REQUEST_INTERVAL = 0.5
EXTRA_HTTP_RETRIES = 2
TRANSIENT_RETRY_BASE_DELAY = 1.0
MAX_HTTP_RESPONSE_BYTES = 2_000_000
HEADERS = {"User-Agent": f"Mozilla/5.0 (compatible; SubtitleFinder/{VERSION})", "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6"}


class AccessRestrictedError(RuntimeError):
    """The site returned a refusal, verification page or maintenance page."""


class PageFormatError(RuntimeError):
    """HTTP 200 did not contain the expected normal page structure."""


class ResourceGoneError(RuntimeError):
    """An explicit 404/410 response for a candidate download URL."""

    def __init__(self, status: int, url: str):
        self.status = status
        self.url = url
        super().__init__(f"HTTP {status}，下载地址已失效")


class ErrorPageSubtitle(ResourceGoneError):
    """A successful transfer containing an error page instead of subtitles."""

    def __init__(self, status: int, url: str, size: int):
        super().__init__(status, url)
        self.args = (f"下载的文件（{size} 字节）内容是 {status} 错误页，没有可用字幕",)


class _TransientHTTPError(RuntimeError):
    """A retryable timeout/network/5xx failure that is never a negative cache."""


class _RateLimitedResponse(RuntimeError):
    def __init__(self, status: int, retry_after: float | None):
        self.status = status
        self.retry_after = retry_after
        super().__init__(f"HTTP {status}（网站请求受限）")


class _PermanentHTTPError(RuntimeError):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"HTTP {status}")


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
    stem, _ = _split_trailing_notes(Path(filename).stem)
    m = _code_match(stem)
    return f"{m.group(1).upper()}-{m.group(2)}" if m else None


def _chinese_marker(suffix: str) -> str | None:
    match = CHINESE_MARKER_RE.search(suffix)
    return match.group(1).upper() if match else None


def _split_trailing_notes(stem: str) -> tuple[str, str]:
    """Split trailing bracketed remarks so they are preserved, not treated as tags."""
    match = TRAILING_NOTE_RE.search(stem)
    if not match:
        return stem, ""
    return stem[:match.start()], stem[match.start():]


def _numeric_segment(stem: str, code_match: re.Match[str]) -> tuple[str, int, int, str]:
    """Locate one unambiguous explicit numeric part after the release code.

    Returns ``(digits, start, end, problem)`` where ``start:end`` covers the
    separator and digits in ``stem``.  With no part the first three values are
    empty/``-1``.  If the filename contains several possible part tokens, or a
    part followed by something that is not a known version marker, the result
    is deliberately ambiguous: callers must keep the original name for manual
    review instead of guessing and swallowing a suffix.
    """

    remainder = stem[code_match.end():]
    matches = list(SEGMENT_TOKEN_RE.finditer(remainder))
    if not matches:
        return "", -1, -1, ""
    if len(matches) > 1:
        return "", -1, -1, "文件名含多个数字分段候选，无法可靠拆分"
    match = matches[0]
    tail = remainder[match.end():]
    if not SEGMENT_TAIL_RE.fullmatch(tail):
        return "", -1, -1, "数字分段后存在无法识别的标记，无法可靠拆分"
    start = code_match.end() + match.start()
    end = code_match.end() + match.end()
    return match.group(1), start, end, ""


def normalize_video_name(path: Path) -> Path | None:
    """Return the canonical video path, or None when no code can be extracted.

    Only the basename changes: the parent directory, original extension and
    trailing bracketed remarks are preserved. An explicit numeric part such as
    ``-01`` is retained as ``CODE[-VERSION]-01``; ambiguous numeric parts make
    the result non-normalizable so callers do not silently drop a segment.
    Existing files and subtitle sidecars are never touched here.
    """
    path = Path(path)
    if path.suffix.lower() not in VIDEO_EXTS:
        return None
    stem, note = _split_trailing_notes(path.stem)
    match = _code_match(stem)
    if not match:
        return None
    segment, seg_start, seg_end, seg_problem = _numeric_segment(stem, match)
    if seg_problem:
        return None
    working = stem
    if segment:
        working = stem[:seg_start] + stem[seg_end:]
    code = f"{match.group(1).upper()}-{match.group(2)}"
    suffix = working[match.end():]
    # restored_wm is a watermark-release marker equivalent to LTX.
    has_ltx = bool(LTX_RE.search(working)) or bool(RESTORED_WM_RE.search(working))
    has_u = bool(RESTORED_RE.search(working)) or has_ltx or bool(EXISTING_U_RE.search(suffix))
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
    canonical = "-".join(parts)
    if segment:
        canonical += "-" + segment
    return path.with_name(canonical + note + path.suffix)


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
    # Human-readable provenance of the latest search result, shown in the
    # separate “查询方式” column (本地跳过 / 缓存命中 / 新增番号 / …).
    query_mode: str = "待搜索"


def search_results_from_rows(rows: list[tuple[str, str, str]], code: str) -> list[Candidate]:
    found: list[Candidate] = []
    seen = set()
    for href, title, origin in rows:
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


def search(code: str) -> list[Candidate]:
    """Legacy unfiltered-by-validation search used by v1.1.x callers/tests.

    The v1.2.0 client uses a separately validated page fetch/parser.  The
    ``translated from Chinese`` origin filter is identical in both paths.
    """

    url = BASE + "index.php?search=" + quote(code)
    return search_results_from_rows(search_rows(fetch(url)), code)


def _fill_detail_links(
    candidate: Candidate,
    page_links: list[tuple[str, str, str]],
) -> Candidate:
    for href, anchor_id, _ in page_links:
        if not re.match(r"^/?subs/\d+/.+\.srt$", href, re.I):
            continue
        if anchor_id == "download_zh-CN":
            candidate.zh_url = absolute_url(href)
        elif anchor_id == "download_zh-TW":
            candidate.tw_url = absolute_url(href)
    return candidate


def inspect(candidate: Candidate) -> Candidate:
    return _fill_detail_links(candidate, links(fetch(candidate.page_url)))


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
    if item.candidates:
        item.status = f"找到 {len(item.candidates)} 个中文来源字幕"
        if failed:
            item.status += f"（{failed} 个候选查询失败，可重试）"
    else:
        item.status = "查询失败，可重试" if failed else "未搜索到中文字幕"
    return item


_BLOCKED_PAGE_PATTERNS = (
    (
        r"<title\b[^>]*>[^<]*(?:just a moment|attention required|access denied|"
        r"too many requests|checking your browser|ddos-guard|verify you are human)",
        "网站返回访问验证或拒绝页面",
    ),
    (
        r"cf-chl-|challenge-platform|__cf_chl|g-recaptcha|h-captcha|cf-turnstile|"
        r"checking your browser before accessing|verify (?:that )?you are human",
        "网站要求验证码或浏览器验证",
    ),
    (
        r"<title\b[^>]*>[^<]*(?:under maintenance|maintenance mode|site maintenance)",
        "网站正在维护",
    ),
    (
        r"site is under maintenance|currently under maintenance|down for maintenance|"
        r"网站维护中|系统维护中",
        "网站正在维护",
    ),
)


def _plain_fragment(fragment: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def _html_title(text: str) -> str:
    match = re.search(r"<title\b[^>]*>(.*?)</title>", text, re.I | re.S)
    return _plain_fragment(match.group(1)) if match else ""


def _blocked_page_reason(text: str) -> str:
    for pattern, reason in _BLOCKED_PAGE_PATTERNS:
        if re.search(pattern, text, re.I):
            return reason
    return ""


def _input_value(text: str, input_name: str) -> str | None:
    for tag in re.findall(r"<input\b[^>]*>", text, re.I | re.S):
        name_match = re.search(
            r"\bname\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))", tag, re.I
        )
        if not name_match:
            continue
        name = next(group for group in name_match.groups() if group is not None)
        if html.unescape(name).casefold() != input_name.casefold():
            continue
        value_match = re.search(
            r"\bvalue\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))", tag, re.I
        )
        if not value_match:
            return ""
        value = next((group for group in value_match.groups() if group is not None), "")
        return html.unescape(value)
    return None


def validate_search_page(data: bytes, code: str) -> list[tuple[str, str, str]]:
    """Validate HTTP-200 search HTML and return parsed result rows.

    This is intentionally stricter than the v1.1.x parser: a blank page, a
    homepage, an unrelated search, a challenge page, a changed title/template,
    or a result count that disagrees with the rows is an exception.  Only a
    normal page whose declared result count matches the parsed rows can become
    a complete (possibly zero-result) query conclusion.
    """

    if not data or not data.strip():
        raise PageFormatError("搜索页返回空白内容")
    text = data.decode("utf-8", errors="replace")
    blocked = _blocked_page_reason(text)
    if blocked:
        raise AccessRestrictedError(blocked)
    title = _html_title(text)
    title_folded = title.casefold()
    if "subtitle cat" not in title_folded or not title_folded.startswith(
        code.casefold() + " subtitles"
    ):
        raise PageFormatError("搜索页标题与查询番号不匹配，可能返回了首页、无关页面或网站结构已变化")
    if not re.search(
        r"<form\b[^>]*\baction\s*=\s*[\"'][^\"']*index\.php[^\"']*[\"']",
        text, re.I | re.S,
    ):
        raise PageFormatError("搜索页缺少正常搜索表单，网站结构可能已变化")
    form_value = _input_value(text, "search")
    if form_value is None or form_value.strip().casefold() != code.casefold():
        raise PageFormatError("搜索页搜索框与请求番号不一致，可能返回了无关页面")
    declared_counts: list[int] = []
    for heading in re.findall(r"<h2\b[^>]*>(.*?)</h2>", text, re.I | re.S):
        match = re.search(r"([0-9][0-9,]*)\s+subtitles?\s+found\b", _plain_fragment(heading), re.I)
        if match:
            declared_counts.append(int(match.group(1).replace(",", "")))
    if not declared_counts:
        raise PageFormatError("搜索页缺少正常结果数量标题，可能返回了异常或改版页面")
    rows = search_rows(data)
    declared = declared_counts[0]
    if declared != len(rows):
        raise PageFormatError(
            f"搜索页声明 {declared} 条结果，但只解析到 {len(rows)} 条，结构可能已变化"
        )
    return rows


def parse_detail_page(data: bytes, candidate: Candidate) -> Candidate:
    """Validate a normal detail page and fill its zh-CN / zh-TW links."""

    if not data or not data.strip():
        raise PageFormatError("字幕详情页返回空白内容")
    text = data.decode("utf-8", errors="replace")
    blocked = _blocked_page_reason(text)
    if blocked:
        raise AccessRestrictedError(blocked)
    title = _html_title(text).casefold()
    if "subtitle cat" not in title:
        raise PageFormatError("字幕详情页标题异常，可能返回了无关或改版页面")
    page_links = links(data)
    if not any(
        anchor_id.casefold().startswith("download_") for _, anchor_id, _ in page_links
    ):
        raise PageFormatError("字幕详情页缺少下载区域，网站结构可能已变化")
    return _fill_detail_links(candidate, page_links)


class SubtitleCatClient:
    """Validated Subtitle Cat network client using one shared rate limiter.

    Every search page, candidate detail page, download and automatic retry
    calls ``limiter.acquire``.  One retry is one HTTP attempt and therefore one
    permit; no per-video sleep is used.
    """

    def __init__(
        self,
        limiter: AdaptiveRateLimiter,
        *,
        extra_retries: int = EXTRA_HTTP_RETRIES,
        retry_base_delay: float = TRANSIENT_RETRY_BASE_DELAY,
        timeout: float = TIMEOUT,
        random_func=random.random,
        monotonic=time.monotonic,
        sleeper=time.sleep,
    ) -> None:
        if extra_retries < 0:
            raise ValueError("extra_retries must not be negative")
        self.limiter = limiter
        self.extra_retries = int(extra_retries)
        self.retry_base_delay = max(0.0, float(retry_base_delay))
        self.timeout = float(timeout)
        self._random = random_func
        self._monotonic = monotonic
        self._sleep = sleeper

    @staticmethod
    def _error_text(exc: BaseException) -> str:
        message = str(exc)
        return message or type(exc).__name__

    def _pause_after_failure(self, delay: float, stop_check) -> None:
        if delay <= 0:
            if stop_check():
                raise RequestCancelled("搜索任务已取消")
            return
        deadline = self._monotonic() + delay
        while True:
            if stop_check():
                raise RequestCancelled("搜索任务已取消")
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                return
            # Short slices make cancellation responsive even if an injected
            # sleeper is the real blocking function.
            self._sleep(min(remaining, 0.05))

    def _http_get(self, url: str, stop_check) -> bytes:
        """Perform one HTTP attempt under the global limiter."""

        with self.limiter.acquire(stop_check) as permit:
            request = Request(url, headers=HEADERS)
            try:
                response = urlopen(request, timeout=self.timeout)
            except HTTPError as exc:
                status = int(exc.code)
                headers = exc.headers
                try:
                    exc.close()
                except Exception:
                    pass
                value = headers.get("Retry-After") if headers is not None else None
                retry_after = parse_retry_after(value)
                if retry_after is not None:
                    # Honour Retry-After on any error response, not only the
                    # two status codes for which the site commonly sends it.
                    permit.rate_limited(retry_after)
                if status in (429, 503):
                    if retry_after is None:
                        permit.rate_limited(None)
                    raise _RateLimitedResponse(status, retry_after) from exc
                if status == 403:
                    raise AccessRestrictedError("网站返回 HTTP 403（访问受限）") from exc
                if status in (404, 410):
                    raise ResourceGoneError(status, url) from exc
                if status in (408, 425) or status >= 500:
                    raise _TransientHTTPError(f"HTTP {status}") from exc
                raise _PermanentHTTPError(status) from exc
            except (URLError, TimeoutError, HTTPException, OSError) as exc:
                raise _TransientHTTPError(self._error_text(exc)) from exc
            try:
                with response:
                    status = int(getattr(response, "status", 200))
                    if status != 200:
                        raise _PermanentHTTPError(status)
                    data = response.read(MAX_HTTP_RESPONSE_BYTES + 1)
            except (HTTPException, TimeoutError, OSError) as exc:
                raise _TransientHTTPError(self._error_text(exc)) from exc
            if len(data) > MAX_HTTP_RESPONSE_BYTES:
                raise RuntimeError("响应超过 2 MB")
            permit.succeeded()
            return data

    def _request_with_retries(self, url: str, stop_check) -> bytes:
        last_error = ""
        for attempt in range(self.extra_retries + 1):
            if stop_check():
                raise RequestCancelled("搜索任务已取消")
            try:
                return self._http_get(url, stop_check)
            except _RateLimitedResponse as exc:
                last_error = f"网站请求受限（HTTP {exc.status}）"
                if attempt >= self.extra_retries:
                    raise RuntimeError(
                        f"{last_error}，已重试 {self.extra_retries} 次"
                    ) from exc
                # The limiter already applied Retry-After or its own global
                # exponential pause. The next acquire waits for that pause.
                continue
            except _TransientHTTPError as exc:
                last_error = self._error_text(exc)
                if attempt >= self.extra_retries:
                    raise RuntimeError(
                        f"网络请求失败：{last_error}（已重试 {self.extra_retries} 次）"
                    ) from exc
                delay = self.retry_base_delay * (2 ** attempt) * (
                    0.75 + 0.5 * max(0.0, min(1.0, self._random()))
                )
                self._pause_after_failure(delay, stop_check)
            except (RequestCancelled, AccessRestrictedError, ResourceGoneError, _PermanentHTTPError):
                raise
        raise RuntimeError(last_error or "网络请求失败")

    def query(self, code: str, stop_check) -> QueryOutcome:
        try:
            search_url = BASE + "index.php?search=" + quote(code)
            data = self._request_with_retries(search_url, stop_check)
            rows = validate_search_page(data, code)
            candidates = search_results_from_rows(rows, code)
        except RequestCancelled:
            return QueryOutcome(OUTCOME_CANCELLED)
        except AccessRestrictedError as exc:
            return QueryOutcome(OUTCOME_ERROR, error=str(exc), access_restricted=True)
        except Exception as exc:
            return QueryOutcome(OUTCOME_ERROR, error=self._error_text(exc))

        if not candidates:
            return QueryOutcome(OUTCOME_NOT_FOUND)

        accepted: list[Candidate] = []
        failed_details = 0
        last_error = ""
        restricted = False
        for candidate in candidates:
            if stop_check():
                return QueryOutcome(OUTCOME_CANCELLED)
            try:
                detail_data = self._request_with_retries(candidate.page_url, stop_check)
                checked = parse_detail_page(detail_data, candidate)
            except RequestCancelled:
                return QueryOutcome(OUTCOME_CANCELLED)
            except AccessRestrictedError as exc:
                failed_details += 1
                last_error = str(exc)
                restricted = True
                break
            except Exception as exc:
                failed_details += 1
                last_error = self._error_text(exc)
            else:
                if checked.zh_url or checked.tw_url:
                    accepted.append(checked)

        if failed_details:
            if restricted:
                message = f"{last_error}（候选详情页未全部查询，未写入缓存）"
            else:
                message = (
                    f"{failed_details} 个候选详情页查询失败（未写入完整缓存）：{last_error}"
                )
            if accepted:
                return QueryOutcome(
                    OUTCOME_PARTIAL, tuple(accepted), error=message,
                    access_restricted=restricted, failed_details=failed_details,
                )
            return QueryOutcome(
                OUTCOME_ERROR, error=message, access_restricted=restricted,
                failed_details=failed_details,
            )
        if accepted:
            return QueryOutcome(OUTCOME_FOUND, tuple(accepted))
        return QueryOutcome(OUTCOME_NOT_FOUND)

    def fetch_for_download(self, url: str, stop_check) -> bytes:
        """Fetch subtitle bytes; 404/410 becomes ``ResourceGoneError``."""

        return self._request_with_retries(url, stop_check)


_SRT_TIMING_RE = re.compile(
    r"(?m)^[ \t]*\d{1,2}:\d{2}:\d{2}[,.]\d{3}[ \t]*-->[ \t]*\d{1,2}:\d{2}:\d{2}[,.]\d{3}"
)
_ASS_TIME_RE = re.compile(r"^\s*(\d+):(\d{2}):(\d{2})[.,](\d{1,3})\s*$")
_ASS_OVERRIDE_RE = re.compile(r"\{[^{}]*\}")
_ASS_DRAWING_RE = re.compile(r"\{[^{}]*\\p[1-9]\d*[^{}]*\}")


def _decode_subtitle_text(data: bytes) -> str | None:
    """Decode SRT/ASS payloads without rejecting common legacy encodings.

    Subtitle Cat occasionally serves UTF-8 files with a BOM, UTF-16 subtitle
    files, and even ASS payloads behind an ``.srt`` URL.  This helper only
    decodes; format-specific validation/conversion happens separately.
    """

    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    sample = data[:1024]
    if sample and len(sample) % 2 == 0 and sample.count(b"\x00") >= len(sample) // 4:
        for encoding in ("utf-16-le", "utf-16-be"):
            try:
                text = data.decode(encoding)
            except UnicodeDecodeError:
                continue
            if _SRT_TIMING_RE.search(text) and "\x00" not in text:
                return text
    # Some older Chinese subtitle files are GB18030/GBK rather than UTF-8.
    try:
        return data.decode("gb18030")
    except UnicodeDecodeError:
        return None


_HTML_START = re.compile(r"\s*(?:<!doctype\s+html|<html|<head|<body|<title|<h1)\b", re.I)
_HTML_GONE = re.compile(r"<(?:title|h1)\b[^>]*>\s*(404|410)\b", re.I)


def srt_looks_valid(data: bytes) -> bool:
    text = _decode_subtitle_text(data)
    return bool(text and not _HTML_START.match(text) and _SRT_TIMING_RE.search(text))


def _ass_time_to_ms(value: str) -> int | None:
    match = _ASS_TIME_RE.match(value)
    if not match:
        return None
    hours, minutes, seconds, fraction = match.groups()
    if int(minutes) > 59 or int(seconds) > 59:
        return None
    millis = int(fraction.ljust(3, "0")[:3])
    return ((int(hours) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + millis


def _format_srt_time(milliseconds: int) -> str:
    hours, remainder = divmod(max(0, milliseconds), 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def convert_ass_to_srt(data: bytes) -> bytes | None:
    """Convert an ASS/SSA ``Dialogue`` stream to UTF-8 SRT.

    Subtitle Cat sometimes serves a real Advanced SubStation Alpha payload
    from a URL ending in ``-zh-CN.srt`` (or ``-zh-TW.srt``).  The old check
    rejected it as "not valid SRT".  We now keep SRT payloads byte-for-byte
    where valid, and convert this known alternate payload into a real SRT
    with proper comma-decimal SRT timing.  Styling override blocks are
    removed and ASS line breaks become real newlines.  If the bytes are
    neither valid SRT nor a parseable ASS text, return ``None`` (the caller
    still rejects HTML/error pages and never publishes a partial file).
    """

    text = _decode_subtitle_text(data)
    if text is None:
        return None
    cues: list[tuple[int, int, str]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.lower().startswith("dialogue:"):
            continue
        fields = line.split(":", 1)[1].lstrip().split(",", 9)
        if len(fields) < 10:
            continue
        start = _ass_time_to_ms(fields[1])
        end = _ass_time_to_ms(fields[2])
        if start is None or end is None or end <= start:
            continue
        raw_text = fields[9]
        if _ASS_DRAWING_RE.search(raw_text):
            continue  # vector drawings are not readable subtitle text
        cleaned = _ASS_OVERRIDE_RE.sub("", raw_text)
        cleaned = cleaned.replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
        cleaned = cleaned.replace("\\{", "{").replace("\\}", "}")
        lines = [part.strip() for part in cleaned.splitlines() if part.strip()]
        if not lines:
            continue
        cues.append((start, end, "\n".join(lines)))
    if not cues:
        return None
    blocks = []
    for index, (start, end, text_out) in enumerate(cues, 1):
        blocks.append(f"{index}\n{_format_srt_time(start)} --> {_format_srt_time(end)}\n{text_out}")
    return ("\n\n".join(blocks) + "\n").encode("utf-8")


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


def _save_subtitle_atomically(destination: Path, data: bytes) -> Path:
    """Write a subtitle through a fresh temporary and publish without clobber.

    Some virtual mounts (notably CloudDrive2/115) can make a newly created
    ``.part`` item disappear between closing it and calling ``os.rename``.
    That surfaces as ``FileNotFoundError``/``WinError 2``. The original code
    retried only ``EBADF``, so this transient error failed immediately. Retry
    the *whole* staging transaction with a new temporary path, bounded by the
    existing attempt/delay constants. An existing destination is never
    retried or overwritten, and a persistent failure still leaves no ``.srt``.
    """

    for attempt in range(DOWNLOAD_WRITE_ATTEMPTS):
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=destination.parent, suffix=".part", delete=False
            ) as file:
                temporary = Path(file.name)
            _write_subtitle_temp(temporary, data)
            if os.name == "nt":
                os.rename(temporary, destination)  # Windows refuses an existing destination.
            else:
                os.link(temporary, destination)
            return destination
        except OSError as exc:
            # Clean the failed staging file before waiting so a retry cannot
            # accidentally reopen/truncate it or leave a stale .part behind.
            if temporary is not None:
                try:
                    _discard_subtitle_temp(temporary)
                except OSError:
                    pass
                temporary = None
            if exc.errno not in DOWNLOAD_RETRYABLE_ERRNOS:
                raise
            # A transient rename error must not hide a competing final file.
            # Treat that race like every other no-overwrite conflict.
            if destination.exists():
                raise FileExistsError(errno.EEXIST, f"已存在：{destination.name}") from exc
            if attempt + 1 >= DOWNLOAD_WRITE_ATTEMPTS:
                raise OSError(
                    exc.errno,
                    f"写入字幕文件失败（已尝试 {DOWNLOAD_WRITE_ATTEMPTS} 次）：{exc.strerror or exc}",
                ) from exc
            time.sleep(DOWNLOAD_RETRY_DELAY * (attempt + 1))
        finally:
            if temporary is not None:
                try:
                    _discard_subtitle_temp(temporary)
                except OSError:
                    # Best-effort cleanup must never hide a published final
                    # subtitle (or replace the original write exception).
                    pass
    raise OSError(errno.EIO, "写入字幕文件失败")


def download(item: Item, candidate: Candidate, *, fetcher=None) -> Path:
    url = candidate.zh_url or candidate.tw_url
    if not url:
        raise RuntimeError("没有中文下载链接")
    destination = subtitle_path(item.video)
    if destination.exists():
        raise FileExistsError(f"已存在：{destination.name}")
    data = (fetcher or fetch)(url)
    # Some missing files are served with HTTP 200 and an nginx error page.
    text = _decode_subtitle_text(data) or ""
    if _HTML_START.match(text):
        gone = _HTML_GONE.search(text)
        if gone:
            raise ErrorPageSubtitle(int(gone[1]), url, len(data))
        raise RuntimeError("网站返回了网页，不是有效的 SRT 字幕")
    if not _SRT_TIMING_RE.search(text):
        converted = convert_ass_to_srt(data)
        if converted is None:
            raise RuntimeError("下载内容不是有效的 SRT，也不是可转换的 ASS/SSA 字幕")
        data = converted
    return _save_subtitle_atomically(destination, data)


def subtitle_path(video: Path) -> Path:
    return video.with_suffix(".srt")


def chinese_video_marker(item: Item) -> str | None:
    """Return the effective embedded-Chinese marker ('C' or 'UC'), else None."""

    stem, _ = _split_trailing_notes(item.video.stem)
    match = _code_match(stem)
    if not match:
        return None
    suffix = stem[match.end():]
    return _chinese_marker(suffix)


def has_chinese_video_marker(item: Item) -> bool:
    return chinese_video_marker(item) is not None


def local_skip_decision(item: Item) -> SkipDecision | None:
    """Check the current filename/filesystem only; never consult search cache."""

    if not item.code:
        return SkipDecision("unrecognized", "未识别番号，需要手动处理")
    if has_chinese_video_marker(item):
        return SkipDecision("chinese", "已跳过：视频标记含中文字幕")
    if subtitle_path(item.video).is_file():
        return SkipDecision("subtitle", "已跳过：同名字幕已存在")
    return None


def skip_unneeded(item: Item) -> bool:
    decision = local_skip_decision(item)
    if decision is not None:
        item.candidates.clear()
        item.status = decision.status
        item.query_mode = "本地跳过"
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


class SearchSession:
    """GUI/CLI session state shared by scheduler batches and downloads.

    SQLite is opened lazily so merely previewing or renaming files never
    creates a database.  All network operations in the session share one
    adaptive limiter, including cache-refresh and download requests.
    """

    def __init__(self, data_dir: Path | str | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir is not None else app_data_dir()
        self.settings_store = SettingsStore(settings_path_for(self.data_dir))
        self.settings = self.settings_store.load()
        self.settings_warning = self.settings_store.warning
        self.cache: SearchCache | None = None
        self.cache_warning = ""
        self.limiter = AdaptiveRateLimiter(
            self.settings.max_concurrency, min_interval=MIN_REQUEST_INTERVAL
        )
        self.client = SubtitleCatClient(self.limiter)

    def open_cache(self) -> SearchCache | None:
        """Open/retry the cache without ever deleting or replacing a bad file."""

        if self.cache is not None:
            return self.cache
        self.cache_warning = ""
        try:
            self.cache = SearchCache(cache_path_for(self.data_dir))
        except Exception as exc:
            self.cache_warning = (
                "搜索缓存不可用，本次已降级为普通联网搜索（原数据库未删除）："
                f"{str(exc) or type(exc).__name__}"
            )
            return None
        return self.cache

    def cache_for_search(self) -> SearchCache | None:
        if not self.settings.cache_enabled:
            return None
        return self.open_cache()

    def save_settings(self, settings: SearchSettings) -> None:
        settings.validated()
        self.settings_store.save(settings)
        self.settings = settings
        self.settings_warning = ""
        self.limiter.set_max_concurrency(settings.max_concurrency)

    def close(self) -> None:
        if self.cache is not None:
            try:
                self.cache.close()
            except Exception:
                pass


def format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "正在估算"
    value = max(0, int(math.ceil(seconds - 1e-9)))
    hours, remainder = divmod(value, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def format_bytes(size: int) -> str:
    value = float(max(0, size))
    if value < 1024:
        return f"{int(value)} B"
    if value < 1024 * 1024:
        return f"{value / 1024:.1f} KB"
    return f"{value / (1024 * 1024):.1f} MB"


def format_search_stats(stats: SearchStats) -> dict[str, object]:
    """Pure formatting used by the Tk main thread and tests."""

    scan = (
        f"扫描视频：{stats.total_videos}    本地跳过：{stats.local_skipped}    "
        f"缓存命中：{stats.cache_hits}    待联网查询：{stats.network_tasks_total}"
    )
    cache_details = (
        f"同名字幕：{stats.existing_subtitles}    自带中文字幕：{stats.embedded_subtitles}    "
        f"无法识别：{stats.unrecognized}    同番号合并：{stats.merged_videos}    "
        f"缓存过期：{stats.expired_cache}    新增番号：{stats.new_codes}    "
        f"失败重试：{stats.retry_codes}    强制刷新：{stats.forced_codes}"
    )
    progress = f"已完成：{stats.completed} / {stats.network_tasks_total} 个番号"
    results = (
        f"找到字幕：{stats.found}    未找到：{stats.not_found}    "
        f"请求失败：{stats.failed}    已取消：{stats.cancelled}"
    )
    message_parts: list[str] = []
    if stats.cache_warning:
        message_parts.append(stats.cache_warning)
    if stats.pause_remaining > 0.01:
        seconds = int(math.ceil(stats.pause_remaining))
        message_parts.append(
            f"网站请求受限，正在等待 {seconds} 秒后恢复；"
            f"当前并发已调整为 {stats.adaptive_concurrency}"
        )
    eta = format_duration(stats.eta_seconds)
    live = (
        f"当前并发：{stats.active_requests}（自适应上限 {stats.adaptive_concurrency} / "
        f"设置 {stats.configured_concurrency}）    总耗时：{format_duration(stats.elapsed_seconds)}    "
        f"预计剩余时间：{eta}"
    )
    percent = 100.0 if stats.network_tasks_total == 0 else (
        100.0 * stats.completed / stats.network_tasks_total
    )
    return {
        "scan": scan,
        "cache_details": cache_details,
        "progress": progress,
        "results": results,
        "live": live,
        "message": " ".join(message_parts),
        "percent": min(100.0, max(0.0, percent)),
    }


def find_refreshed_candidate(
    original: Candidate, refreshed: list[Candidate]
) -> Candidate | None:
    """Prefer the same candidate page; otherwise fall back to an exact title."""

    for candidate in refreshed:
        if candidate.page_url == original.page_url:
            return candidate
    wanted_title = " ".join(original.title.casefold().split())
    for candidate in refreshed:
        if " ".join(candidate.title.casefold().split()) == wanted_title:
            return candidate
    return None


def refresh_candidates_for_download(
    target: Item,
    session: SearchSession,
    pool: list[Item],
    *,
    on_item_update=None,
) -> tuple[QueryOutcome | None, SearchScheduler]:
    """Ignore cache and requery the target code once after a stale download URL."""

    settings = session.settings
    cache = session.cache_for_search() if settings.cache_enabled else None
    warning = session.cache_warning if settings.cache_enabled and cache is None else ""
    scheduler = SearchScheduler(
        cache, settings, session.client,
        local_checker=local_skip_decision, limiter=session.limiter,
        initial_cache_warning=warning,
    )
    group = [item for item in pool if item is target or item.code == target.code]
    if all(item is not target for item in group):
        group.append(target)
    scheduler.plan(group, force_scope="all")
    scheduler.run(on_item_update=on_item_update)
    return scheduler.outcomes.get(target.code), scheduler


def run_cli(
    folder: Path,
    recursive: bool,
    auto_download: bool,
    *,
    data_dir: Path | str | None = None,
    force: bool = False,
):
    """Command-line entry point using the same scheduler/cache as the GUI."""

    session = SearchSession(data_dir)
    try:
        cache = session.cache_for_search()
        if session.settings_warning:
            print(f"提示：{session.settings_warning}")
        if session.cache_warning:
            print(f"提示：{session.cache_warning}")
        items = scan_folder(folder, recursive)
        recognized = sum(item.code is not None for item in items)
        print(f"扫描到 {len(items)} 个视频：{recognized} 个已识别番号，{len(items) - recognized} 个需要手动处理")
        print("命令行只搜索字幕，不自动重命名；如需规范化文件名，请使用图形界面的“扫描视频”→“执行重命名”。")
        warning = session.cache_warning if (session.settings.cache_enabled and cache is None) else ""
        scheduler = SearchScheduler(
            cache, session.settings, session.client,
            local_checker=local_skip_decision, limiter=session.limiter,
            initial_cache_warning=warning,
        )
        planned = scheduler.plan(items, force_scope="all" if force else "none")
        labels = format_search_stats(planned)
        print(f"搜索计划 | {labels['scan']}")
        print(f"分类统计 | {labels['cache_details']}")
        scheduler.run()
        stats = scheduler.snapshot()
        labels = format_search_stats(stats)
        print(
            f"搜索结束 | 已完成 {stats.completed}/{stats.network_tasks_total} 个番号；"
            f"找到 {stats.found}，未找到 {stats.not_found}，失败 {stats.failed}，已取消 {stats.cancelled}；"
            f"耗时 {format_duration(stats.elapsed_seconds)}"
        )
        if stats.cache_warning:
            print(f"提示：{stats.cache_warning}")
        for item in items:
            print(f"{item.code or '未识别'} | {item.query_mode} | {item.video.name} | {item.status}")
            if item.error:
                print(f"  错误：{item.error}")
            for candidate in item.candidates:
                print(f"  {candidate.title} | {candidate.page_url}")
            if auto_download and item.candidates and not skip_unneeded(item):
                candidate = item.candidates[0]
                for attempt in range(2):
                    try:
                        path = download(
                            item, candidate,
                            fetcher=lambda url: session.client.fetch_for_download(url, lambda: False),
                        )
                    except ResourceGoneError:
                        if attempt == 0:
                            print(f"  下载地址已失效，重新查询 {item.code} …")
                            outcome, _ = refresh_candidates_for_download(item, session, items)
                            if outcome is not None and outcome.status in (
                                OUTCOME_FOUND, OUTCOME_PARTIAL
                            ):
                                matched = find_refreshed_candidate(candidate, item.candidates)
                                if matched is not None:
                                    candidate = matched
                                    continue
                            print("  下载失败：原候选已失效，重新搜索后未找到同一候选")
                        else:
                            print("  下载失败：字幕下载地址已失效")
                        break
                    except (OSError, HTTPException, RuntimeError) as exc:
                        print(f"  下载失败：{exc}")
                        break
                    else:
                        item.status = "已下载 " + path.name
                        print(f"  已保存：{path}")
                        break
    finally:
        session.close()


def run_gui(data_dir: Path | str | None = None):
    """Launch the native PySide6 Studio workspace.

    The Tk interface from v1.2.x has been retired.  Command-line and GUI entry
    points still share this module's naming, download, cache, limiter and
    scheduler implementations.  ``data_dir`` is kept as an injectable test and
    portable-use seam, just like before the migration.
    """

    from ui.app import run_gui as run_studio_gui

    return run_studio_gui(data_dir)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="按本地视频文件名中的番号搜索 Subtitle Cat 中文字幕；图形界面还支持规范化视频文件名")
    parser.add_argument("folder", nargs="?", type=Path, help="视频文件夹；不填写则打开图形界面")
    parser.add_argument("--recursive", action="store_true", help="扫描子文件夹")
    parser.add_argument("--download", action="store_true", help="自动下载每个视频的最佳候选")
    parser.add_argument("--force", action="store_true", help="忽略已有搜索缓存（仍跳过本地已有字幕及无法识别项）")
    args = parser.parse_args()
    if args.folder:
        if not args.folder.is_dir():
            parser.error("文件夹不存在")
        run_cli(args.folder, args.recursive, args.download, force=args.force)
    else:
        run_gui()
