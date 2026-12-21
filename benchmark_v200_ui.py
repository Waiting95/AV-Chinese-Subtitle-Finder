"""Synthetic 1k / 5k / 10k record UI benchmark for Studio v2.0.1.

No real media files are created: Item records point at fictional names below an
isolated temporary directory, so the run never touches a user library.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import gc
import json
import os
from pathlib import Path
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from subtitle_finder import Item, SearchSession  # noqa: E402
from ui.app import ensure_app  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402
from ui.models import COL_CODE, COL_ORIGINAL, COL_STATUS  # noqa: E402
from ui.preferences import UiPreferences  # noqa: E402
from ui.theme_manager import ThemeManager  # noqa: E402


class _PMC(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def working_set_mb() -> float:
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PMC), wintypes.DWORD]
        kernel32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
        counters = _PMC(); counters.cb = ctypes.sizeof(_PMC)
        if not kernel32.K32GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            return 0.0
        return round(counters.WorkingSetSize / 1024 / 1024, 1)
    except Exception:
        return 0.0


def make_items(n: int, root: Path) -> list[Item]:
    out: list[Item] = []
    for i in range(n):
        code = f"TST-{i:05d}"
        ext = ".mkv" if i % 7 == 0 else ".mp4"
        if i % 2:
            original = root / f"4k688.com@{code}-LTX{ext}"
            normalized = root / f"{code}-U-LTX{ext}"
            status, can = "可重命名", True
        else:
            original = root / f"{code}{ext}"
            normalized = original
            status, can = "无需修改", False
        out.append(Item(original, code, [], "待搜索", normalized=normalized, normalize_status=status,
                        can_rename=can, query_mode="待搜索"))
    return out


def measure_one(app, n: int) -> dict:
    with tempfile.TemporaryDirectory(prefix="sf-v2-ui-bench-") as td:
        tmp = Path(td); videos = tmp / "videos"; videos.mkdir()
        items = make_items(n, videos)
        before_mem = working_set_mb()
        w = MainWindow(SearchSession(tmp / "data"), UiPreferences(tmp / "ui.ini"), ThemeManager(app, "dark", "standard"))
        w.resize(1600, 960); w.show(); QTest.qWait(120)
        if not w._layout_ready:
            w._finish_startup_layout()
        gc.collect(); base_mem = working_set_mb()

        t0 = time.perf_counter()
        w.items = items
        w.model.set_items(items)
        w._refresh_rows_and_layout()
        w._refresh_derived(force=True)
        QApplication.processEvents()
        load_s = time.perf_counter() - t0

        t0 = time.perf_counter()
        w._on_query_changed("4k688.com")
        QApplication.processEvents()
        filtered_rows = w.proxy.rowCount()
        filter_s = time.perf_counter() - t0
        w._on_query_changed(""); QApplication.processEvents()

        t0 = time.perf_counter()
        w.proxy.sort(COL_CODE, __import__("PySide6.QtCore", fromlist=["Qt"]).Qt.SortOrder.AscendingOrder)
        QApplication.processEvents()
        w.table.refresh_row_heights()
        sort_s = time.perf_counter() - t0
        w.proxy.sort(-1); QApplication.processEvents()

        batch = items[: min(1000, n)]
        t0 = time.perf_counter()
        for item in batch:
            item.status = "未搜索到中文字幕"; item.query_mode = "联网查询"
            w.model.refresh_item(item)
        QApplication.processEvents()
        batch_s = time.perf_counter() - t0

        vbar = w.table.verticalScrollBar(); steps = 120
        latencies = []
        for j in range(steps):
            t0 = time.perf_counter()
            vbar.setValue(int(vbar.maximum() * (j + 1) / steps))
            QApplication.processEvents()
            latencies.append((time.perf_counter() - t0) * 1000)
        scroll_avg = sum(latencies) / len(latencies)
        scroll_p95 = sorted(latencies)[int(len(latencies) * 0.95) - 1]
        mem = working_set_mb()
        info = {
            "records": n, "load_s": round(load_s, 4), "keyword_filter_s": round(filter_s, 4),
            "filtered_rows": filtered_rows, "sort_s": round(sort_s, 4),
            "batch_update_1000_s": round(batch_s, 4),
            "scroll_steps": steps, "scroll_avg_ms": round(scroll_avg, 3), "scroll_p95_ms": round(scroll_p95, 3),
            "working_set_mb": round(mem - base_mem, 1), "process_working_set_mb": mem,
            "proxy_rows_after_sort": w.proxy.rowCount(),
            "columns": [w.table.columnWidth(i) for i in range(7)],
            "mode": w._view_mode, "density": w.theme.density_key,
        }
        w.close(); QTest.qWait(120)
        return info


def main() -> int:
    app = ensure_app([sys.argv[0]])
    app.setStyle("Fusion")
    results = []
    for n in (1000, 5000, 10000):
        info = measure_one(app, n); results.append(info)
        print(json.dumps(info, ensure_ascii=True))
        gc.collect()
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "evidence" / "v2-ui-performance.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"scope": "offscreen? no: native Windows QWidgets, 1600x960 logical, standard density, dark",
                               "method": "deterministic in-memory Item records rooted in TemporaryDirectory; synchronous model updates + event processing",
                               "cases": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    print("report:", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
