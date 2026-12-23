"""Background workers. Business objects mutate in place; Qt only receives signals."""

from __future__ import annotations

from dataclasses import replace
from http.client import HTTPException
import threading
import time

from PySide6.QtCore import QObject, Signal

from file_location import STATUS_FAILED, RevealResult, reveal_in_explorer
from import_sources import (
    ImportCancelled, MODE_APPEND, MODE_REPLACE, plan_append_normalization,
    scan_import, scan_import_sources,
)
from search_cache import Candidate
from search_scheduler import (
    OUTCOME_CANCELLED, OUTCOME_ERROR, OUTCOME_FOUND, OUTCOME_PARTIAL,
    QueryOutcome, SearchScheduler, SearchStats,
)
from subtitle_finder import (
    AccessRestrictedError, ErrorPageSubtitle, RequestCancelled, ResourceGoneError, download,
    find_refreshed_candidate, local_skip_decision, refresh_candidates_for_download,
    scan_folder,
)
from rename_plan import (
    OUTCOME_FAILED_RESTORED, OUTCOME_FAILED_UNCHANGED, OUTCOME_MANUAL_REVIEW,
    OUTCOME_PAUSED, OUTCOME_SUCCESS, FrozenRenamePlan, RenameExecutionReport,
    execute_frozen_plan, path_key,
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


class ImportWorker(QObject):
    """Resolve and locally scan dragged sources off the UI thread.

    The worker never mutates the current item list.  On success MainWindow
    decides whether to replace or append from the immutable-looking payload;
    on error/cancel no result is emitted for commit.
    """

    finished = Signal(object, str, bool)  # ImportResult | None, error, cancelled

    def __init__(self, *, paths=None, sources=None, recursive: bool = False, append: bool = False,
                 existing_items=None, stop_event: threading.Event | None = None):
        super().__init__()
        self.paths = list(paths) if paths is not None else None
        self.sources = list(sources) if sources is not None else None
        self.recursive = bool(recursive)
        self.append = bool(append)
        self.existing_items = list(existing_items or [])
        self.stop_event = stop_event or threading.Event()

    def run(self) -> None:
        result = None
        error = ""
        cancelled = False
        try:
            if self.paths is not None:
                result = scan_import(
                    self.paths, recursive=self.recursive, append=self.append,
                    existing_items=self.existing_items, stop_event=self.stop_event,
                )
            else:
                result = scan_import_sources(
                    self.sources or [], append=self.append, existing_items=self.existing_items,
                    stop_event=self.stop_event,
                )
                result.mode = MODE_APPEND if self.append else MODE_REPLACE
            if self.append and result is not None and result.added > 0 and self.existing_items:
                result.existing_normalization = plan_append_normalization(
                    self.existing_items, result.new_items, self.stop_event
                )
            if self.stop_event.is_set():
                cancelled = True
                result = None
        except ImportCancelled:
            cancelled = True
            result = None
        except Exception as exc:
            error = str(exc) or type(exc).__name__
            result = None
        self.finished.emit(result, error, cancelled)


class RevealLocationWorker(QObject):
    """Check/resolve the real path and call the Shell locator off the UI thread."""

    finished = Signal(object)

    def __init__(self, target):
        super().__init__()
        self.target = target

    def run(self) -> None:
        try:
            result = reveal_in_explorer(self.target)
        except Exception as exc:
            result = RevealResult(
                STATUS_FAILED, "定位文件失败，无法打开所在目录", "error", "alertTriangle",
                detail=str(exc) or type(exc).__name__,
            )
        self.finished.emit(result)


class RenameWorker(_EmittingWorker):
    progress = Signal(int, int, str)
    finished = Signal(object)

    def __init__(self, plan: FrozenRenamePlan, items: list | None = None,
                 stop_event: threading.Event | None = None):
        # RenameWorker receives the exact frozen user plan.  It never receives
        # the old "targets" list and never recomputes a user-edited filename.
        items = list(items or [])
        super().__init__(items)
        self.plan = plan
        self.targets = list(plan.tasks)
        self.stop_event = stop_event or threading.Event()
        self._items_by_key = {path_key(item.video): item for item in items}
        self.report: RenameExecutionReport | None = None

    def _apply_outcome(self, outcome) -> None:
        item = self._items_by_key.get(outcome.key)
        if item is None:
            return
        if outcome.outcome == OUTCOME_SUCCESS:
            item.video = outcome.target_video
            item.normalized = outcome.target_video
            item.can_rename = False
            from subtitle_finder import (
                NORMALIZE_CHINESE, NORMALIZE_UNCHANGED, has_chinese_video_marker,
                skip_unneeded, subtitle_path,
            )
            item.normalize_status = (
                NORMALIZE_CHINESE if has_chinese_video_marker(item) else NORMALIZE_UNCHANGED
            )
            # Keep the search-skip state faithful to the real final name.  A
            # linked SRT is now at the target stem; a missing one is no longer
            # a local skip reason.  The normal post-rename rescan confirms it.
            if has_chinese_video_marker(item):
                item.status = "已跳过：视频标记含中文字幕"
                item.query_mode = "本地跳过"
                item.candidates.clear()
            elif subtitle_path(item.video).is_file():
                item.status = "已跳过：同名字幕已存在"
                item.query_mode = "本地跳过"
                item.candidates.clear()
            elif (item.status or "").startswith("已跳过"):
                item.status = "待搜索"
                item.query_mode = "待搜索"
                item.candidates.clear()
            self.mark_dirty(item)
            return
        if outcome.outcome in (
            OUTCOME_FAILED_RESTORED, OUTCOME_FAILED_UNCHANGED, OUTCOME_PAUSED
        ):
            if outcome.video_state == "target":
                item.video = outcome.target_video
                item.normalized = outcome.target_video
            item.can_rename = False
            item.normalize_status = "重命名失败：" + (outcome.reason or "未执行")
            self.mark_dirty(item)
            return
        if outcome.outcome == OUTCOME_MANUAL_REVIEW:
            if outcome.video_state == "target":
                item.video = outcome.target_video
                item.normalized = outcome.target_video
            item.can_rename = False
            item.normalize_status = "需要人工检查：" + (outcome.reason or "状态不明")
            self.mark_dirty(item)

    def run(self) -> None:
        try:
            report = execute_frozen_plan(
                self.plan,
                stop_event=self.stop_event,
                progress=lambda index, total, name: self.progress.emit(index, total, name),
            )
        except Exception as exc:
            # _execute_group normally converts failures to explicit outcomes;
            # this is only a last-resort guard.  Never turn it into success.
            report = RenameExecutionReport(
                frozen=self.plan, outcomes=[], cancelled=self.stop_event.is_set(),
                error=str(exc) or type(exc).__name__,
            )
        self.report = report
        for outcome in report.outcomes:
            self._apply_outcome(outcome)
        self.flush()
        self.finished.emit(report)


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
                    if (item.normalize_status or "").startswith("需要人工检查"):
                        item.status = "下载失败：改名结果待核实，请核对文件后重新扫描"
                        failed += 1
                        self.mark_dirty(item)
                        continue
                    if not item.video.is_file():
                        item.status = "下载失败：原视频文件不存在，请重新扫描"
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
                        except ResourceGoneError as gone:
                            if attempt >= 1:
                                if isinstance(gone, ErrorPageSubtitle):
                                    final_message = f"下载失败：重查后{gone}，未保存"
                                else:
                                    final_message = f"下载失败：字幕下载地址已失效（重新查询后仍返回 {gone.status}），请换候选或稍后再查"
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
