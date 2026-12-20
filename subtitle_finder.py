#!/usr/bin/env python3
"""Batch find Chinese SRT subtitles on Subtitle Cat for local video files."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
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


BASE = "https://www.subtitlecat.com/"
VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".m4v", ".ts"}
CODE_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{2,8})[-_ ]?(\d{2,6})(?!\d)")
TIMEOUT = 18
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; SubtitleFinder/1.0)", "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6"}


def extract_code(filename: str) -> str | None:
    stem = Path(filename).stem
    m = CODE_RE.search(stem)
    return f"{m.group(1).upper()}-{m.group(2)}" if m else None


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


@dataclass
class Item:
    video: Path
    code: str
    candidates: list[Candidate] = field(default_factory=list)
    status: str = "待搜索"
    error: str = ""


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
        with temporary.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == "nt":
            temporary.rename(destination)  # Windows refuses an existing destination.
        else:
            os.link(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination


def subtitle_path(video: Path) -> Path:
    return video.with_suffix(".srt")


def has_chinese_video_marker(item: Item) -> bool:
    match = CODE_RE.search(item.video.stem)
    if not match:
        return False
    suffix = item.video.stem[match.end():]
    return bool(re.search(r"[-_](?:UC|C)(?![A-Za-z0-9])", suffix, re.I))


def skip_unneeded(item: Item) -> bool:
    if has_chinese_video_marker(item):
        item.candidates.clear()
        item.status = "已跳过：视频标记含中文字幕"
        return True
    if subtitle_path(item.video).is_file():
        item.candidates.clear()
        item.status = "已跳过：同名字幕已存在"
        return True
    return False


def scan_folder(folder: Path, recursive: bool = False) -> list[Item]:
    files = folder.rglob("*") if recursive else folder.iterdir()
    items = [Item(p, code) for p in sorted(files) if p.is_file() and p.suffix.lower() in VIDEO_EXTS if (code := extract_code(p.name))]
    for item in items:
        skip_unneeded(item)
    return items


def run_cli(folder: Path, recursive: bool, auto_download: bool):
    items = scan_folder(folder, recursive)
    print(f"识别到 {len(items)} 个视频")
    for item in items:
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
    root.title("中文字幕批量查找")
    root.geometry("940x600")
    folder_var = tk.StringVar()
    recursive_var = tk.BooleanVar(value=False)
    status_var = tk.StringVar(value="选择视频所在文件夹")
    events: queue.Queue = queue.Queue()
    items: list[Item] = []
    busy = False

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
    recursive_check = ttk.Checkbutton(top, text="包含子文件夹", variable=recursive_var, command=lambda: scan() if folder_var.get().strip() else None)
    recursive_check.pack(side="left")

    controls = ttk.Frame(root, padding=(10, 0, 10, 8))
    controls.pack(fill="x")
    video_tree = ttk.Treeview(root, columns=("code", "video", "status"), show="headings", height=11)
    for key, label, width in (("code", "番号", 100), ("video", "视频文件", 600), ("status", "状态", 190)):
        video_tree.heading(key, text=label)
        video_tree.column(key, width=width, anchor="w")
    video_tree.pack(fill="both", expand=True, padx=10)
    ttk.Label(root, text="仅显示来源标记为 translated from Chinese 的字幕；双击可查看网页", padding=(10, 8, 0, 3)).pack(anchor="w")
    candidate_tree = ttk.Treeview(root, columns=("title", "language", "url"), show="headings", height=7)
    for key, label, width in (("title", "字幕标题", 300), ("language", "可用语言", 100), ("url", "来源页面", 500)):
        candidate_tree.heading(key, text=label)
        candidate_tree.column(key, width=width, anchor="w")
    candidate_tree.pack(fill="both", expand=True, padx=10)
    ttk.Label(root, textvariable=status_var, padding=10).pack(anchor="w")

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
        for button in (scan_btn, search_btn, download_btn, all_btn, folder_entry, folder_button, recursive_check):
            button.configure(state="disabled" if value else "normal")

    def clear_results(*_):
        items.clear()
        video_tree.delete(*video_tree.get_children())
        candidate_tree.delete(*candidate_tree.get_children())
        status_var.set("请选择文件夹或扫描当前路径")

    folder_var.trace_add("write", clear_results)

    def scan():
        if busy:
            return
        clear_results()
        path = folder_var.get().strip()
        folder = Path(path)
        if not path or not folder.is_dir():
            messagebox.showerror("文件夹无效", "请先选择视频所在文件夹")
            return
        try:
            items.extend(scan_folder(folder, recursive_var.get()))
        except OSError as exc:
            messagebox.showerror("扫描失败", str(exc))
            return
        for i, item in enumerate(items):
            video_tree.insert("", "end", iid=str(i), values=(item.code, item.video.name, item.status))
        skipped = sum(item.status.startswith("已跳过") for item in items)
        status_var.set(f"识别到 {len(items)} 个带番号的视频，已跳过 {skipped} 个无需搜索的视频")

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
    search_btn = ttk.Button(controls, text="批量搜索", command=search_all)
    search_btn.pack(side="left", padx=8)
    download_btn = ttk.Button(controls, text="下载选中字幕", command=lambda: download_items(False))
    download_btn.pack(side="left")
    all_btn = ttk.Button(controls, text="下载全部最佳候选", command=lambda: download_items(True))
    all_btn.pack(side="left", padx=8)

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
                    status_var.set(f"{items[i].code}：{message}")
                    if video_tree.selection() == (str(i),):
                        refresh_candidates()
        except queue.Empty:
            pass
        root.after(150, process_events)

    root.after(150, process_events)
    root.mainloop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="按本地视频文件名中的番号搜索 Subtitle Cat 中文字幕")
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
