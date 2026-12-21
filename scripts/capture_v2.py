r"""Capture the real PySide6 Studio window at several verified states.

Run from the repository root:

    .venv\Scripts\python.exe scripts\capture_v2.py all

Normal captures are 1x logical = physical (QT_SCALE_FACTOR=0.8 neutralises the
host's 125% scale).  The two HiDPI captures are rendered by separate processes
at 1.25x and 1.5x.  All data lives in a temporary folder below ``evidence``;
nothing in the user's real library or application data is read or changed.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))
OUT = ROOT / "screenshots" / "v2.0.1"
TOTAL = 268


@dataclass
class Capture:
    name: str
    logical: tuple[int, int] | None
    physical: tuple[int, int] | None
    dpr: float
    state: str


def _touch(path: Path) -> None:
    path.write_bytes(b"")


def make_demo_dataset(folder: Path, total: int = TOTAL) -> None:
    """Build a deterministic, fictional 268-video library in a temp folder."""

    marker = folder / ".v2-capture-fixture"
    if marker.exists():
        return
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)
    created = 0
    used_codes: set[str] = set()

    def add_video(name: str, *, code: str | None = None, subtitle: bool = False) -> None:
        nonlocal created
        p = folder / name
        _touch(p)
        if subtitle:
            _touch(p.with_suffix(".srt"))
        if code:
            used_codes.add(code)
        created += 1

    # A hand-written cast: renameable, embedded, conflict, existing-srt and manual.
    explicit = [
        ("4k688.com@JUR-928-LTX.mp4", "JUR-928", False),
        ("4k688.com@SAFE-503-LTX.mp4", "SAFE-503", False),
        ("MEYD-911_restored.mp4", "MEYD-911", False),
        ("NDR-010_iris2〔LTX〕.mp4", "NDR-010", False),
        ("SNOS-419-UC.mp4", "SNOS-419", False),
        ("SNOS-420-C.mp4", "SNOS-420", False),
        ("WWW.98T.LA@CONF-208_restored.mp4", "CONF-208", False),
        ("CONF-208-U.mp4", "CONF-208", False),
        ("LOCAL-221.mp4", "LOCAL-221", True),
        ("LOCAL-222-U-LTX.mp4", "LOCAL-222", True),
        ("这是一个特别长的原始文件名_4k688.com@LONG-998_restored_wm_带备注（特别加长版）.mp4", "LONG-998", False),
    ]
    for name, code, sub in explicit:
        add_video(name, code=code, subtitle=sub)
    for name in (
        "旅行记录_2025_11.mp4", "家庭录像_最终版.mp4", "未命名剪辑_01.mp4", "sample_clip_final.mkv",
        "微信视频2025-11-02.mp4", "生日聚会_剪辑版.mp4", "手机录像_未整理.mp4", "旅行vlog_粗剪.mp4",
    ):
        add_video(name)

    prefixes = ("IPX", "SSIS", "CAWD", "FSDSS", "ATID", "ROYD", "MIDE", "DASS", "PRED", "ONEZ", "HHD", "START")
    idx = 0
    n = 100
    while created < total:
        code = f"{prefixes[idx % len(prefixes)]}-{n:03d}"
        idx += 1
        n += 1
        if code in used_codes:
            continue
        if idx % 18 == 0:
            name = f"{code}-C.mp4"
        elif idx % 13 == 0:
            name = f"{code}_restored.mp4"
        elif idx % 7 == 0:
            name = f"4k688.com@{code}-LTX.mp4"
        elif idx % 11 == 0:
            name = f"{code}〔LTX〕.mp4"
        elif idx % 29 == 0:
            add_video(f"{code}.mp4", code=code, subtitle=True)
            continue
        else:
            name = f"{code}.mp4"
        add_video(name, code=code)
    marker.write_text("SubtitleFinder v2.0.1 screenshot fixture (fictional temp files)", encoding="utf-8")


def candidate_plan(code: str) -> int:
    if code in ("JUR-928", "SAFE-503"):
        return 3
    try:
        number = int(code.rsplit("-", 1)[1])
    except (LookupError, ValueError):
        return 0
    if number % 9 == 0:
        return 0
    if number % 5 == 0:
        return 3
    if number % 2 == 0:
        return 2
    return 1


def make_handler():
    from v120_helpers import make_detail_page, make_search_page, response

    def handler(url: str):
        parts = urlsplit(url)
        if parts.path.endswith("index.php"):
            code = parse_qs(parts.query).get("search", [""])[0]
            count = candidate_plan(code)
            entries = []
            for i in range(count):
                label = ("zh", "CN", "TW")[i]
                entries.append((f"/subs/{i}/{code}-{i}.html", f"{code}.{label}", "translated from Chinese"))
            return response(make_search_page(code, entries))
        if parts.path.endswith(".html") and "/subs/" in parts.path:
            stem = parts.path.rsplit("/", 1)[-1][:-5]
            code, _, index_text = stem.rpartition("-")
            try:
                index = int(index_text)
            except ValueError:
                index = 0
            return response(make_detail_page(f"{code} candidate {index + 1}", zh=index != 2, tw=index != 1, other=False))
        return response(b"not found", status=404)

    return handler


def install_fake_network(delay: float):
    import subtitle_finder as app

    handler = make_handler()
    calls = 0

    def fake_urlopen(request, timeout=None):
        nonlocal calls
        calls += 1
        if delay:
            time.sleep(delay)
        url = getattr(request, "full_url", str(request))
        result = handler(url)
        if isinstance(result, BaseException):
            raise result
        return result

    app.urlopen = fake_urlopen
    return lambda: calls


def qwait(ms: int) -> None:
    from PySide6.QtTest import QTest
    QTest.qWait(ms)


def wait_until(predicate, timeout: float = 30.0, interval: int = 25) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qwait(interval)
        if predicate():
            return True
    qwait(interval)
    return bool(predicate())


def wait_idle(window, timeout: float = 120.0) -> bool:
    ok = wait_until(lambda: not window.busy, timeout, 30)
    qwait(180)
    return ok


def _image_meta(pm) -> tuple[int, int, float]:
    return pm.width(), pm.height(), float(pm.devicePixelRatio())


class Recorder:
    def __init__(self, tag: str, run_dir: Path, out: Path):
        self.tag = tag
        self.run_dir = run_dir
        self.out = out
        self.captures: list[Capture] = []

    def save_widget(self, window, name: str, state: str) -> None:
        pm = window.grab()
        path = self.out / name
        pm.save(str(path), "PNG")
        w, h, dpr = _image_meta(pm)
        self.captures.append(Capture(name, (window.width(), window.height()), (w, h), dpr, state))
        print(f"captured {name} {w}x{h} dpr={dpr} logical={window.width()}x{window.height()}", flush=True)

    def save_with_dialog(self, window, dialog, name: str, state: str) -> None:
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtGui import QColor, QPainter
        base = window.grab().toImage()
        painter = QPainter(base)
        overlay = QColor(window.theme.tokens["overlay"]); overlay.setAlpha(148)
        painter.fillRect(base.rect(), overlay)
        off = dialog.mapToGlobal(QPoint(0, 0)) - window.mapToGlobal(QPoint(0, 0))
        shot = dialog.grab().toImage()
        painter.drawImage(off.x(), off.y(), shot)
        painter.end()
        path = self.out / name
        base.save(str(path), "PNG")
        w, h, dpr = base.width(), base.height(), float(base.devicePixelRatio())
        self.captures.append(Capture(name, (window.width(), window.height()), (w, h), dpr, state))
        print(f"captured {name} {w}x{h} dpr={dpr} with {type(dialog).__name__}", flush=True)

    def write_manifest(self) -> None:
        payload = [dict(name=c.name, logical=list(c.logical or ()), physical=list(c.physical or ()),
                        dpr=c.dpr, state=c.state) for c in self.captures]
        path = self.run_dir / f"manifest-{self.tag}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def create_window(run_dir: Path, tag: str, width: int, height: int, delay: float):
    import subtitle_finder as app
    from subtitle_finder import SearchSession
    from ui.app import ensure_app
    from ui.main_window import MainWindow
    from ui.preferences import UiPreferences
    from ui.theme_manager import ThemeManager

    qt_app = ensure_app([sys.argv[0]])
    qt_app.setStyle("Fusion")
    data = run_dir / f"data-{tag}"
    ui_path = run_dir / f"ui-{tag}.ini"
    if data.exists():
        shutil.rmtree(data)
    if ui_path.exists():
        ui_path.unlink()
    prefs = UiPreferences(ui_path)
    theme = ThemeManager(qt_app, "dark", "standard")
    window = MainWindow(SearchSession(data), prefs, theme)
    window.resize(width, height)
    window.move(20, 20)
    window.show()
    qwait(180)
    if not window._layout_ready:
        window._finish_startup_layout()
    qwait(80)
    return window


def scan_window(window, folder: Path) -> None:
    window.pathbar.folder_edit.setText(str(folder))
    assert window.scan(), "scan did not start"
    assert wait_idle(window), "scan did not finish"
    qwait(120)


def select_one(window, item):
    window._select_only(item)
    from PySide6.QtWidgets import QAbstractItemView
    source_row = window.model.row_for_item(item)
    proxy_idx = window.proxy.mapFromSource(window.model.index(source_row, 0))
    if proxy_idx.isValid():
        window.table.scrollTo(proxy_idx, QAbstractItemView.ScrollHint.PositionAtTop)
    window._refresh_inspector(force=True)
    window._refresh_derived(force=True)
    window.toast.clear()
    qwait(120)
    return item


def select_jur(window):
    return select_one(window, next(i for i in window.model.items if i.code == "JUR-928"))


def start_search(window) -> None:
    # The scan worker may flip busy=False one event-loop turn before the
    # coalesced action-state refresh enables the menu actions.
    assert wait_until(lambda: window.toolbar.act_search_all.isEnabled(), 30), "search-all action did not become enabled"
    window.toolbar.act_search_all.trigger()
    assert wait_until(lambda: window.busy and window._search_planned, 60), "search did not plan"


def worker_normal(run_dir: Path) -> None:
    from subtitle_finder import SearchSession
    from ui.app import ensure_app
    from ui.main_window import MainWindow
    from ui.preferences import UiPreferences
    from ui.theme_manager import ThemeManager

    # Replace the module-level network entry point before the SearchSession is
    # constructed (it captures MIN_REQUEST_INTERVAL into its limiter at init).
    import subtitle_finder as app
    old_interval = app.MIN_REQUEST_INTERVAL
    app.MIN_REQUEST_INTERVAL = 0.0
    calls = install_fake_network(0.075)
    try:
        folder = run_dir / "videos"; make_demo_dataset(folder)
        rec = Recorder("normal", run_dir, OUT)
        window = create_window(run_dir, "normal", 1600, 960, 0.075)
        assert window.empty_title.text() == "选择文件夹，开始扫描视频"
        rec.save_widget(window, "v2-empty.png", "1600×960 · 未选目录：选择文件夹，开始扫描视频")
        scan_window(window, folder)
        if not window.model.items:
            # A transient filesystem/worker race was observed once on a fresh
            # temporary directory; one explicit retry still tests the real
            # ScanWorker and real files rather than faking any rows.
            print("empty scan on fresh fixture; retrying once", flush=True)
            qwait(300); scan_window(window, folder)
        assert len(window.model.items) == 268, len(window.model.items)
        print("after scan", len(window.model.items), "calls", calls(), flush=True)
        assert window.toast.isVisible() and window.toast._text.text().startswith("扫描完成 · 268 个视频")
        rec.save_widget(window, "v2-scan-toast.png", "1600×960 · 主表格视口内居中的扫描完成通知：实测单行、避开滚动条")
        select_jur(window)
        rec.save_widget(window, "v2-pending.png", "1600×960 · 已扫描未查询：等待搜索与尚未搜索该视频的中文字幕")
        start_search(window)
        total = window.last_stats.network_tasks_total
        assert total > 0
        assert wait_until(lambda: window.last_stats.completed >= max(12, int(total * 0.16)) and any(i.candidates for i in window.model.items), 90), "no mid-search window"
        print("mid", window.last_stats.completed, "/", total, "calls", calls(), flush=True)
        select_jur(window)
        rec.save_widget(window, "v2-dark.png", "默认深色 · 搜索中（真实调度器/离线模拟站点） · 标准密度")

        window._on_theme_requested("light"); qwait(250); select_jur(window)
        rec.save_widget(window, "v2-light.png", "浅色主题 · 同一只读实时状态 · 标准密度")
        window._on_theme_requested("dark"); qwait(180); select_jur(window)

        window.resize(1920, 1080); qwait(300); select_jur(window)
        rec.save_widget(window, "v2-searching.png", "1920×1080 · 后台搜索进行中、任务环/取消按钮为真实状态")
        window.resize(1600, 960); qwait(300)

        assert wait_idle(window, 180), "search did not finish"
        assert not window.busy and window._phase == "complete", window._phase
        select_jur(window)
        rec.save_widget(window, "v2-complete.png", "搜索完成 · 成功/未找到/缓存统计和状态条")
        window._on_candidate_selected(1); qwait(140)
        rec.save_widget(window, "v2-candidate-details.png", "字幕详情 · 当前选中非首候选（推荐标记与选中态分离）、真实语言标签与实际保存名")
        window._on_candidate_selected(0); qwait(100)
        window.table.clearSelection(); window._on_selection_changed(); qwait(150)
        rec.save_widget(window, "v2-no-selection.png", "1600×960 · 未选择行：选择一个视频查看字幕详情")
        select_jur(window)
        miss = next(i for i in window.model.items
                    if i.code and not i.candidates and not i.query_mode == "本地跳过"
                    and i.status.startswith("未搜索到中文字幕"))
        select_one(window, miss)
        rec.save_widget(window, "v2-notfound.png", "未找到状态 · 暂未找到原生中文字幕与单项强制重查入口")
        select_jur(window)

        # Compare is a manual one-click view choice at 1600.
        window.toolbar.view_buttons["compare"].click(); qwait(220); select_jur(window)
        assert window._view_mode == "compare"
        rec.save_widget(window, "v2-compare.png", "1600×960 · 对比双列（手动选择）")
        long_item = next(i for i in window.model.items if i.code == "LONG-998")
        select_one(window, long_item)
        rec.save_widget(window, "v2-long-name-compare.png", "1600×960 · 对比双列的长原始名/规范名：均衡文件列、双列可读")
        select_jur(window)

        # Back to automatic: ultrawide first entry chooses compare by itself.
        window.prefs.set("layout/view_mode", ""); window.prefs.sync()
        window._apply_view_mode(force=True); qwait(120)
        window.resize(3440, 1440); qwait(500)
        assert window.width() == 3440 and window._view_mode == "compare", (window.width(), window._view_mode)
        assert window.subtitle.width() <= 480 and window.sidebar.width() <= 220
        select_jur(window)
        rec.save_widget(window, "v2-ultrawide.png", "3440×1440 · 首次进入自动双列，导航200/字幕360，列表获主要宽度")
        window.resize(2560, 1440); qwait(500)
        assert window.width() == 2560 and window._view_mode == "compare"
        select_jur(window)
        rec.save_widget(window, "v2-2560x1440.png", "2560×1440 · 对比双列：短字段限宽，剩余空间交还文件名列")
        window.resize(1600, 960); qwait(350)

        # Compact workspace: small window (auto-collapsed navigation + compact
        # toolbar) and the compact display density selected together.
        window.resize(1280, 800); qwait(350)
        window.theme.set_density("compact"); window.prefs.set("appearance/density", "compact"); window.prefs.sync(); qwait(300)
        assert window.nav_collapsed and window._view_mode == "compact"
        select_jur(window)
        rec.save_widget(window, "v2-compact.png", "1280×800 · 自动折叠导航、工具栏次要操作收进“更多”、紧凑密度 12/28/42")
        # Extra proof for the third density without changing required captures.
        window.theme.set_density("comfortable"); window.prefs.set("appearance/density", "comfortable"); window.prefs.sync(); qwait(280)
        select_jur(window)
        rec.save_widget(window, "v2-comfortable.png", "1280×800 · 舒适密度 15/42/58（补充）")
        window.theme.set_density("standard"); window.prefs.set("appearance/density", "standard"); window.prefs.sync(); qwait(220)
        window.resize(1600, 960); qwait(350)

        select_jur(window)
        # Settings dialog, appearance page.
        window.open_settings(); dlg = window._settings_dialog; qwait(300)
        assert dlg is not None and dlg.isVisible()
        dlg.nav.setCurrentRow(1); qwait(200)
        rec.save_with_dialog(window, dlg, "v2-settings.png", "设置 · 外观（主题/密度/显示模式），改动立即生效并记忆")
        dlg.nav.setCurrentRow(dlg._nav_index["about"]); qwait(150)
        rec.save_with_dialog(window, dlg, "v2-about.png", "关于软件 · 深色主题 A1-dark 品牌标志与 v2.0.1")
        window._on_theme_requested("light"); qwait(320)
        rec.save_with_dialog(window, dlg, "v2-about-light.png", "关于软件 · 浅色主题 A1-light 品牌标志随主题即时切换")
        window._on_theme_requested("dark"); qwait(280)
        dlg.reject(); qwait(250)

        # Rename confirmation: Cancel is default, preview is scrollable.
        window._on_rename_requested("all"); dlg = window._rename_dialog; qwait(300)
        assert dlg is not None and dlg.isVisible()
        rec.save_with_dialog(window, dlg, "v2-rename.png", "重命名确认 · 含范围统计、预览、安全说明、默认取消/ESC")
        dlg.reject(); qwait(250)

        # Command palette.
        window.open_command_palette(); palette = window._palette; qwait(300)
        assert palette is not None and palette.isVisible()
        rec.save_with_dialog(window, palette, "v2-command.png", "Ctrl+K 命令面板 · 内部命令、实时筛选、分组与禁用态")
        palette.reject(); qwait(200)

        rec.write_manifest()
        window.close(); qwait(250)
    finally:
        app.MIN_REQUEST_INTERVAL = old_interval


def worker_hidpi(run_dir: Path, tag: str, width: int, height: int) -> None:
    folder = run_dir / "videos"
    assert folder.exists(), "normal worker must create the fixture first"
    import subtitle_finder as app
    old_interval = app.MIN_REQUEST_INTERVAL
    app.MIN_REQUEST_INTERVAL = 0.0
    install_fake_network(0.0)
    try:
        rec = Recorder(tag, run_dir, OUT)
        window = create_window(run_dir, tag, width, height, 0.0)
        scan_window(window, folder)
        start_search(window)
        assert wait_idle(window, 180), f"{tag}: search did not finish"
        assert window._phase == "complete"
        select_jur(window)
        rec.save_widget(window, f"v2-{tag}.png", f"{tag} HiDPI · logical {width}×{height} · 实际后台搜索完成")
        rec.write_manifest()
        window.close(); qwait(250)
    finally:
        app.MIN_REQUEST_INTERVAL = old_interval


def aggregate(run_dir: Path) -> None:
    all_caps = []
    for tag in ("normal", "hidpi125", "hidpi150"):
        path = run_dir / f"manifest-{tag}.json"
        if path.exists():
            all_caps.extend(json.loads(path.read_text(encoding="utf-8")))
    for c in all_caps:
        p = OUT / c["name"]
        c["bytes"] = p.stat().st_size
        c["sha256"] = hashlib.sha256(p.read_bytes()).hexdigest()
    data = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "application": f"SubtitleFinder v2.0.1 (PySide6 6.12.1, Qt 6.12.1)",
        "fixture": "268 fictional video files in an isolated temporary directory; no real library or app-data access",
        "network": "local fake urlopen transport injected by the capture harness; production SearchScheduler/cache/workers ran",
        "normal_process": "QT_SCALE_FACTOR=0.8 neutralised the host's 125% scale -> DPR 1.0",
        "hidpi125": "QT_SCALE_FACTOR=1.0 -> DPR 1.25, logical 1536×864 -> physical 1920×1080",
        "hidpi150": "QT_SCALE_FACTOR=1.2 -> DPR 1.5, logical 1280×720 -> physical 1920×1080",
        "native_window_method": "QWidget.grab() for full-window captures; for modal captures the dialog was grabbed after show and composited over the same window grab at its actual relative position",
        "screenshots": all_caps,
    }
    (OUT / "manifest.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps([(c["name"], c.get("physical"), c.get("dpr")) for c in all_caps], ensure_ascii=False))
    print("manifest written", OUT / "manifest.json")


def main() -> int:
    if "--worker" in sys.argv:
        i = sys.argv.index("--worker")
        tag = sys.argv[i + 1]
        run_dir = Path(sys.argv[sys.argv.index("--run-dir") + 1])
        if tag == "normal":
            worker_normal(run_dir)
        elif tag == "hidpi125":
            worker_hidpi(run_dir, tag, 1536, 864)
        elif tag == "hidpi150":
            worker_hidpi(run_dir, tag, 1280, 720)
        else:
            raise SystemExit(f"unknown worker tag {tag}")
        return 0

    OUT.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="v2-capture-", dir=str(ROOT / "evidence")))
    env0 = os.environ.copy()
    env0.pop("QT_QPA_PLATFORM", None)
    env0["PYTHONIOENCODING"] = "utf-8"
    failed = False
    try:
        for tag, scale in (("normal", "0.8"), ("hidpi125", "1.0"), ("hidpi150", "1.2")):
            env = env0.copy(); env["QT_SCALE_FACTOR"] = scale
            print(f"=== {tag} (QT_SCALE_FACTOR={scale}) ===", flush=True)
            cp = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--worker", tag, "--run-dir", str(run_dir)],
                                env=env, cwd=str(ROOT), text=True, encoding="utf-8", errors="replace", capture_output=True)
            print(cp.stdout)
            if cp.stderr:
                # Qt offscreen/font notices are useful diagnostics; do not hide them.
                print(cp.stderr, file=sys.stderr)
            if cp.returncode:
                print(f"worker {tag} failed rc={cp.returncode}", file=sys.stderr)
                failed = True
                break
        aggregate(run_dir)
    finally:
        if not failed:
            shutil.rmtree(run_dir, ignore_errors=True)
        else:
            print("run dir kept for diagnosis:", run_dir)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
