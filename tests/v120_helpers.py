"""Shared fixtures for v1.2.0 tests.  Everything here is local and offline."""

from __future__ import annotations

from email.message import Message
import html
import io
import threading
import time
from urllib.error import URLError, HTTPError

import subtitle_finder as app


def make_search_page(code: str, entries=()) -> bytes:
    """Build a valid-looking Subtitle Cat search page for mock transport."""

    entries = list(entries)
    rows = []
    for entry in entries:
        href, title, origin = entry[:3]
        rows.append(
            "<tr><td><a href=\"%s\">%s</a> (%s)</td><td></td></tr>"
            % (html.escape(href, quote=True), html.escape(title), html.escape(origin))
        )
    heading = "Nothing found" if not entries else ""
    page = f"""<!doctype html><html><head><title>{html.escape(code)} subtitles – Subtitle Cat</title></head>
<body><h2>{heading}</h2>
<h2>{len(entries)} subtitles found (we have 1 subtitles)</h2>
<form action="/./index.php" method="get">
<input type="text" name="search" id="search" value="{html.escape(code, quote=True)}">
</form><table class="table sub-table">{''.join(rows)}</table></body></html>"""
    return page.encode("utf-8")


def make_detail_page(title: str, *, zh=True, tw=True, other=True) -> bytes:
    links = []
    if other:
        links.append('<a id="download_en" href="/subs/1/example-en.srt">English</a>')
    if zh:
        links.append('<a id="download_zh-CN" href="/subs/1/example-zh-CN.srt">Download</a>')
    if tw:
        links.append('<a id="download_zh-TW" href="/subs/1/example-zh-TW.srt">Download</a>')
    page = f"""<!doctype html><html><head><title>{html.escape(title)} subtitles – Subtitle Cat</title></head>
<body><h1>All language subtitles for {html.escape(title)}</h1>{''.join(links)}</body></html>"""
    return page.encode("utf-8")


def response(data: bytes, status: int = 200, headers=None, url: str = "") -> "FakeResponse":
    return FakeResponse(data, status=status, headers=headers, url=url)


def http_error(url: str, status: int, headers=None) -> HTTPError:
    message = Message()
    for key, value in (headers or {}).items():
        message[key] = str(value)
    return HTTPError(url, status, f"HTTP {status}", message, io.BytesIO(b"error"))


class FakeResponse(io.BytesIO):
    def __init__(self, data: bytes, status: int = 200, headers=None, url: str = ""):
        super().__init__(data)
        self.status = status
        self.headers = headers or {}
        self._url = url or app.BASE

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


class FakeNetwork:
    """Thread-safe callable for patching ``subtitle_finder.urlopen``."""

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[str] = []
        self.call_times: list[float] = []
        self._lock = threading.Lock()

    @property
    def count(self) -> int:
        with self._lock:
            return len(self.calls)

    def __call__(self, request, timeout=None):
        url = getattr(request, "full_url", str(request))
        with self._lock:
            self.calls.append(url)
            self.call_times.append(time.monotonic())
        result = self.handler(url)
        if isinstance(result, BaseException):
            raise result
        if callable(result):
            result = result()
        return result


class BlockingNetwork:
    """A transport whose first call blocks until released or cancelled timeouts."""

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls: list[str] = []
        self._lock = threading.Lock()

    def __call__(self, request, timeout=None):
        url = getattr(request, "full_url", str(request))
        with self._lock:
            self.calls.append(url)
        self.started.set()
        self.release.wait(timeout=5)
        return response(make_search_page("TST-0001"))


def wait_until(predicate, timeout: float = 10.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def pump_tk(root, predicate, timeout: float = 10.0) -> bool:
    """Pump a Tk event loop manually while a patched mainloop isn't running."""

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        root.update()
        if predicate():
            root.update()
            return True
        time.sleep(0.01)
    root.update()
    return bool(predicate())
