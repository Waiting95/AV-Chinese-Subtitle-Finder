"""Background workers. Business objects mutate in place; Qt only receives signals."""

from __future__ import annotations

from dataclasses import replace
from http.client import HTTPException
import threading
import time

from PySide6.QtCore import QObject, Signal

from search_cache import Candidate
from search_scheduler import (
    OUTCOME_CANCELLED, OUTCOME_ERROR, OUTCOME_FOUND, OUTCOME_PARTIAL,
    QueryOutcome, SearchScheduler, SearchStats,
)
from subtitle_finder import (
    AccessRestrictedError, RequestCancelled, ResourceGoneError, download,
    find_refreshed_candidate, local_skip_decision, refresh_candidates_for_download,
    rename_video, scan_folder,
)


class _EmittingWorker(QObject):
    itemsChanged = Signal(object)

    def __init__(self, items=None):
        super().__init__()
        self._dirty: dict[int, object] = {}
        self._dirty_lock = threading.Lock()
        self._last_flush = 0.0
        self._worker_items = items

    def mark_dirty(self, item) -> None:
        with self._dirty_lock:
            self._dirty[id(item)] = item
            now = time.monotonic()
            if now - self._last_flush >= 0.08:
                self._last_flush = now
                self._flush_locked()

    def _flush_locked(self) -> None:
        if self._dirty:
            batch = list(self._dirty.values())
            self._dirty.clear()
            self.itemsChanged.emit(batch)

    def flush(self) -> None:
        with self._dirty_lock:
            self._flush_locked()


class ScanWorker(_EmittingWorker):
    scanned = Signal(object)
    finished = Signal(str)

    def __init__(self, folder, recursive: bool, stop_event: threading.Event):
        super().__init__()
        self.folder = folder
        self.recursive = recursive
        self.stop_event = stop_event

    def run(self) -> None:
        error = ""
        try:
            found = scan_folder(self.folder, self.recursive)
            if not self.stop_event.is_set():
                self.scanned.emit(found)
        except Exception as exc:
            error = str(exc) or type(exc).__name__
        self.finished.emit(error)


class RenameWorker(_EmittingWorker):
    progress = Signal(int, int, str)
    finished = Signal(int, object, bool, str)

    def __init__(self, targets: list, stop_event: threading.Event):
        super().__init__(targets)
        self.targets = list(targets)
        self.stop_event = stop_event
        self._failed: list[tuple[str, str]] = []

    def run(self) -> None:
        succeeded = 0
        cancelled = False
        error = ""
        try:
            for index, item in enumerate(self.targets, 1):
                if self.stop_event.is_set():
                    cancelled = True
                    break
                self.progress.emit(index, len(self.targets), item.code or item.video.name)
                try:
                    ok = rename_video(item)
                except Exception as exc:
                    # rename_video already converts normal OSError; keep the
                    # whole batch alive for anything unexpected as well.
                    item.can_rename = False
                    item.normalize_status = "重命名失败：" + (str(exc) or type(exc).__name__)
                    ok = False
                if ok:
                    succeeded += 1
                else:
                    self._failed.append((str(item.video), item.normalize_status))
                self.mark_dirty(item)
        except Exception as exc:
            error = str(exc) or type(exc).__name__
        self.flush()
        self.finished.emit(succeeded, self._failed, cancelled, error)


class SearchWorker(_EmittingWorker):
    planned = Signal(object)
    progress = Signal(str)
    finished = Signal(object, str)

    def __init__(self, scheduler: SearchScheduler, items: list, *, force_scope: str = "none",
                 selected_codes=None):
        super().__init__(items)
        self.scheduler = scheduler
        self.batch_items = list(items)
        self.force_scope = force_scope
        self.selected_codes = set(selected_codes or ())

    def run(self) -> None:
        error = ""
        try:
            self.scheduler.plan(self.batch_items, force_scope=self.force_scope, selected_codes=self.selected_codes)
            planned_stats = self.scheduler.snapshot()
            self.planned.emit(planned_stats)
            self.progress.emit("正在按唯一番号搜索…")
            self.scheduler.run(on_item_update=self.mark_dirty, on_item_started=self.mark_dirty)
            self.progress.emit("")
        except Exception as exc:
            error = str(exc) or type(exc).__name__
        finally:
            self.flush()
            try:
                final = self.scheduler.snapshot()
            except Exception as exc:
                final = SearchStats(cache_warning=f"无法读取搜索统计：{exc}")
            self.finished.emit(final, error)

    def cancel(self) -> None:
        self.scheduler.cancel()


class DownloadWorker(_EmittingWorker):
    progress = Signal(str, int, int)
    finished = Signal(int, int, bool, str, bool)

    def __init__(self, session, targets: list[tuple[object, Candidate]], pool: list, stop_event: threading.Event):
        super().__init__(pool)
        self.session = session
        self.targets = [(item, Candidate(**chosen.to_dict())) for item, chosen in targets]
        self.pool = list(pool)
        self.stop_event = stop_event
        self._cancel_lock = threading.Lock()
        self.active_scheduler: SearchScheduler | None = None

    def cancel(self) -> None:
        self.stop_event.set()
        with self._cancel_lock:
            scheduler = self.active_scheduler
        if scheduler is not None:
            try:
                scheduler.cancel()
            except Exception:
                pass

    def _refresh_stale(self, item, chosen):
        """Re-query the code once, with the exact legacy exit semantics."""

        scheduler = refresh_candidates_for_download(item, self.session, self.pool, on_item_update=self.mark_dirty)
        # refresh_candidates_for_download runs synchronously; this branch only
        # exists to keep parity notes clear. The helper cannot be cancelled
        # mid-flight here, so use the scheduler returned by the direct path below.
        raise AssertionError("unreachable")

    def run(self) -> None:
        succeeded = failed = 0
        blocked = False
        error = ""
        try:
            for count, (item, chosen) in enumerate(self.targets, 1):
                if self.stop_event.is_set():
                    item.status = "已取消"
                    self.mark_dirty(item)
                    continue
                self.progress.emit(f"正在下载 {count}/{len(self.targets)}：{item.code or item.video.name}", count - 1, len(self.targets))
                try:
                    if not item.video.is_file():
                        item.status = "下载失败：原视频文件不存在"
                        failed += 1
                        self.mark_dirty(item)
                        continue
                    local = local_skip_decision(item)
                    if local is not None:
                        item.candidates.clear()
                        item.status = local.status
                        item.query_mode = "本地跳过"
                        self.mark_dirty(item)
                        continue
                    candidate = Candidate(**chosen.to_dict())
                    final_message = ""
                    for attempt in range(2):
                        if self.stop_event.is_set():
                            final_message = "已取消"
                            break
                        try:
                            path = download(item, candidate, fetcher=lambda url: self.session.client.fetch_for_download(url, self.stop_event.is_set))
                        except ResourceGoneError:
                            if attempt >= 1:
                                final_message = "下载失败：字幕下载地址已失效（重新查询后仍无法下载）"
                                break
                            self.progress.emit(f"{item.code} 的候选下载地址失效，正在重新搜索…", count - 1, len(self.targets))
                            try:
                                settings = self.session.settings
                                cache = self.session.cache_for_search() if settings.cache_enabled else None
                                warning = self.session.cache_warning if settings.cache_enabled and cache is None else ""
                                refresh = SearchScheduler(cache, settings, self.session.client,
                                                          local_checker=local_skip_decision, limiter=self.session.limiter,
                                                          initial_cache_warning=warning)
                                group = [other for other in self.pool if other is item or other.code == item.code]
                                if all(other is not item for other in group):
                                    group.append(item)
                                with self._cancel_lock:
                                    self.active_scheduler = refresh
                                if self.stop_event.is_set():
                                    refresh.cancel()
                                refresh.plan(group, force_scope="all")
                                refresh.run(on_item_update=self.mark_dirty)
                                outcome = refresh.outcomes.get(item.code)
                                if outcome is not None and outcome.access_restricted:
                                    final_message = "下载失败：网站访问受限，已停止后续下载"; blocked = True
                                elif outcome is not None and outcome.status in (OUTCOME_FOUND, OUTCOME_PARTIAL):
                                    matched = find_refreshed_candidate(candidate, item.candidates)
                                    if matched is not None:
                                        candidate = matched
                                        continue
                                    final_message = "下载失败：原候选已失效；重新搜索后未找到同一候选，请重新选择字幕"
                                elif outcome is not None and outcome.status == OUTCOME_NOT_FOUND:
                                    final_message = "下载失败：原候选已失效；重新搜索未找到中文字幕"
                                elif outcome is not None and outcome.status == OUTCOME_CANCELLED:
                                    final_message = "已取消"
                                else:
                                    final_message = "下载失败：原候选已失效，重新查询失败，请稍后重试"
                            except Exception as exc:
                                final_message = "下载失败：候选失效后重新查询出错：" + (str(exc) or type(exc).__name__)
                            finally:
                                with self._cancel_lock:
                                    self.active_scheduler = None
                            break
                        except RequestCancelled:
                            final_message = "已取消"; break
                        except AccessRestrictedError as exc:
                            final_message = f"下载失败：{exc}；已停止后续下载"; blocked = True; break
                        except (OSError, HTTPException, RuntimeError) as exc:
                            final_message = "下载失败：" + (str(exc) or type(exc).__name__); break
                        else:
                            item.status = "已下载 " + path.name
                            succeeded += 1
                            break
                    if final_message:
                        item.status = final_message
                        if final_message != "已取消":
                            failed += 1
                    self.mark_dirty(item)
                    if blocked or self.stop_event.is_set():
                        break
                except Exception as exc:
                    item.status = "下载失败：" + (str(exc) or type(exc).__name__)
                    failed += 1
                    self.mark_dirty(item)
                self.progress.emit(f"下载 {count}/{len(self.targets)} 完成", count, len(self.targets))
        except Exception as exc:
            error = str(exc) or type(exc).__name__
        finally:
            self.flush()
            self.finished.emit(succeeded, failed, blocked, error, self.stop_event.is_set())
