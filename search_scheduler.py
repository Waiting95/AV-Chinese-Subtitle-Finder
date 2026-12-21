"""Batch planning, same-code deduplication and bounded concurrent searching.

This module is deliberately independent of Tk and of ``subtitle_finder.py``.
The GUI/CLI passes a ``client`` with ``query(code, stop_check)`` returning a
``QueryOutcome``, a cache object, settings, and a local filesystem skip policy.
All workers run one unique code end-to-end; no worker creates another pool.
"""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
import math
import random
import threading
import time
from typing import Any, Callable, Iterable


OUTCOME_FOUND = "FOUND"
OUTCOME_NOT_FOUND = "NOT_FOUND"
OUTCOME_PARTIAL = "PARTIAL"
OUTCOME_ERROR = "ERROR"
OUTCOME_CANCELLED = "CANCELLED"

STATUS_FOUND = "FOUND"
STATUS_NOT_FOUND = "NOT_FOUND"


@dataclass(frozen=True)
class SkipDecision:
    """Result of checking current local filesystem state for one video."""

    kind: str  # "unrecognized" | "chinese" | "subtitle"
    status: str


@dataclass(frozen=True)
class QueryOutcome:
    """The complete result for one unique code task."""

    status: str
    candidates: tuple[Any, ...] = ()
    error: str = ""
    access_restricted: bool = False
    failed_details: int = 0


@dataclass
class SearchStats:
    # Plan / filesystem counts (videos, not unique codes)
    total_videos: int = 0
    local_skipped: int = 0
    existing_subtitles: int = 0
    embedded_subtitles: int = 0
    unrecognized: int = 0
    merged_videos: int = 0
    outside_scope_videos: int = 0
    # Cache / plan counts.  cache_hits is videos; *_codes are unique codes.
    cache_hits: int = 0
    cache_hit_codes: int = 0
    expired_cache: int = 0
    new_codes: int = 0
    retry_codes: int = 0
    forced_codes: int = 0
    # Network task outcomes (unique codes)
    network_tasks_total: int = 0
    completed: int = 0
    found: int = 0
    not_found: int = 0
    failed: int = 0
    partial: int = 0
    cancelled: int = 0
    blocked: int = 0
    # Live limiter and timing fields
    active_requests: int = 0
    adaptive_concurrency: int = 0
    configured_concurrency: int = 0
    pause_remaining: float = 0.0
    throttle_count: int = 0
    cache_warning: str = ""
    elapsed_seconds: float = 0.0
    eta_seconds: float | None = None


@dataclass
class _SearchTask:
    code: str
    items: list[Any]
    origin: str
    fallback: Any | None = None
    applied: bool = False


class SearchScheduler:
    """Plan one batch and execute its unique-code tasks.

    A scheduler instance is used for one batch.  The SQLite cache, adaptive
    limiter and HTTP client are shared by the GUI/CLI session across batches.
    """

    def __init__(
        self,
        cache: Any | None,
        settings: Any,
        client: Any,
        *,
        local_checker: Callable[[Any], SkipDecision | None],
        limiter: Any | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
        negative_jitter: float = 0.10,
        min_eta_samples: int = 2,
        initial_cache_warning: str = "",
    ) -> None:
        problems = settings.errors()
        if problems:
            raise ValueError("；".join(problems))
        self._cache = cache
        self.settings = settings
        self._client = client
        self._local_checker = local_checker
        self._limiter = limiter if limiter is not None else getattr(client, "limiter", None)
        self._clock = clock
        self._monotonic = monotonic
        self._rng = rng if rng is not None else random.Random()
        self._negative_jitter = max(0.0, float(negative_jitter))
        self._min_eta_samples = max(1, int(min_eta_samples))
        self._lock = threading.RLock()
        self._cancel_event = threading.Event()
        self._abort_event = threading.Event()
        self._abort_reason = ""
        self._stats = SearchStats(
            cache_warning=initial_cache_warning,
            configured_concurrency=getattr(settings, "max_concurrency", 0),
            adaptive_concurrency=getattr(settings, "max_concurrency", 0),
        )
        if self._limiter is not None:
            limiter_snapshot = self._limiter.snapshot()
            self._stats.configured_concurrency = limiter_snapshot.configured_limit
            self._stats.adaptive_concurrency = limiter_snapshot.current_limit
        self._cache_usable = cache is not None and bool(settings.cache_enabled)
        self._tasks: list[_SearchTask] = []
        self._planned = False
        self._running = False
        self._started: float | None = None
        self._finished: float | None = None
        self._outcomes: dict[str, QueryOutcome] = {}

    # ------------------------------------------------------------------ plan
    def plan(
        self,
        items: Iterable[Any],
        *,
        force_scope: str = "none",
        selected_codes: Iterable[str] | None = None,
    ) -> SearchStats:
        """Classify videos, apply valid cache hits, and build unique-code tasks.

        The caller runs this before ``run``.  Local skip decisions are made
        again from the current filesystem and are never stored in SQLite.
        """

        if force_scope not in ("none", "all", "selected"):
            raise ValueError("force_scope must be 'none', 'all', or 'selected'")
        with self._lock:
            if self._planned:
                raise RuntimeError("a SearchScheduler may only be planned once")
            self._planned = True
        item_list = list(items)
        selected = {str(code).strip().upper() for code in (selected_codes or ()) if code}
        now_wall = self._clock()
        now_mono = self._monotonic()
        del now_mono
        groups: dict[str, list[Any]] = {}
        tasks: list[_SearchTask] = []
        local_skipped = existing = embedded = unrecognized = 0

        for item in item_list:
            decision = self._local_checker(item)
            if decision is not None:
                self._apply_local_skip(item, decision)
                local_skipped += 1
                if decision.kind == "subtitle":
                    existing += 1
                elif decision.kind == "chinese":
                    embedded += 1
                elif decision.kind == "unrecognized":
                    unrecognized += 1
            else:
                groups.setdefault(item.code, []).append(item)

        merged = outside = cache_hits = cache_hit_codes = 0
        expired = new_codes = retry_codes = forced = 0
        process_groups: list[tuple[str, list[Any]]] = []
        for code, group in groups.items():
            if force_scope == "selected" and code not in selected:
                outside += len(group)
            else:
                process_groups.append((code, group))

        for code, group in process_groups:
            merged += len(group) - 1
            record = None
            if self._cache_usable:
                try:
                    record = self._cache.lookup(code, now=now_wall)
                except Exception as exc:
                    self._degrade_cache(exc)
                    record = None
            valid = record is not None and record.expires_at > now_wall
            is_forced = force_scope == "all" or (force_scope == "selected" and code in selected)

            if valid and not is_forced and self._cache_usable:
                self._apply_cache_hit(group, record, now_wall)
                cache_hits += len(group)
                cache_hit_codes += 1
                continue

            prior_error = None
            if self._cache_usable and not valid:
                try:
                    prior_error = self._cache.lookup_error(code)
                except Exception as exc:
                    self._degrade_cache(exc)
                    prior_error = None
            if is_forced:
                forced += 1
                origin = "强制刷新"
            elif self._cache_usable and prior_error is not None:
                retry_codes += 1
                origin = "联网查询"
            elif self._cache_usable and record is not None and not valid:
                expired += 1
                origin = "缓存过期"
            else:
                new_codes += 1
                origin = "联网查询" if (not self._cache_usable or not self.settings.cache_enabled) else "新增番号"
                if self._cache_usable and record is None:
                    origin = "新增番号"

            fallback = record if (is_forced and valid and record is not None) else None
            for item in group:
                item.candidates.clear()
                item.error = ""
                item.query_mode = origin
                item.status = "等待搜索"
            tasks.append(_SearchTask(code=code, items=group, origin=origin, fallback=fallback))

        with self._lock:
            self._tasks = tasks
            self._stats = SearchStats(
                total_videos=len(item_list),
                local_skipped=local_skipped,
                existing_subtitles=existing,
                embedded_subtitles=embedded,
                unrecognized=unrecognized,
                merged_videos=merged,
                outside_scope_videos=outside,
                cache_hits=cache_hits,
                cache_hit_codes=cache_hit_codes,
                expired_cache=expired,
                new_codes=new_codes,
                retry_codes=retry_codes,
                forced_codes=forced,
                network_tasks_total=len(tasks),
                cache_warning=self._stats.cache_warning,
                configured_concurrency=getattr(self.settings, "max_concurrency", 0),
                adaptive_concurrency=getattr(self.settings, "max_concurrency", 0),
                eta_seconds=0.0 if not tasks else None,
            )
        return self.snapshot()

    def _apply_local_skip(self, item: Any, decision: SkipDecision) -> None:
        item.candidates.clear()
        item.error = ""
        item.status = decision.status
        item.query_mode = "本地跳过"

    @staticmethod
    def _clone_candidates(candidates: Iterable[Any]) -> list[Any]:
        # Every video gets its own Candidate instances.  Clearing one list or
        # editing a candidate for one video cannot clear another same-code one.
        return [
            type(c)(title=c.title, page_url=c.page_url, zh_url=c.zh_url, tw_url=c.tw_url)
            for c in candidates
        ]

    def _apply_cache_hit(self, group: list[Any], record: Any, now: float) -> None:
        for item in group:
            item.error = ""
            item.query_mode = "缓存命中"
            if record.status == STATUS_FOUND:
                item.candidates = self._clone_candidates(record.candidates)
                item.status = f"找到 {len(item.candidates)} 个中文来源字幕"
            else:
                item.candidates = []
                remaining_days = max(1, math.ceil((record.expires_at - now) / 86400))
                item.status = f"未搜索到中文字幕（缓存，剩余 {remaining_days} 天）"

    # ------------------------------------------------------------------ run
    def cancel(self) -> None:
        """Stop scheduling, retries and detail-page requests for this batch."""

        self._cancel_event.set()

    @property
    def cancelling(self) -> bool:
        return self._cancel_event.is_set()

    @property
    def outcomes(self) -> dict[str, QueryOutcome]:
        with self._lock:
            return dict(self._outcomes)

    def _should_stop(self) -> bool:
        return self._cancel_event.is_set() or self._abort_event.is_set()

    def _execute_task(self, task: _SearchTask) -> QueryOutcome:
        if self._cancel_event.is_set():
            return QueryOutcome(OUTCOME_CANCELLED)
        if self._abort_event.is_set():
            return QueryOutcome(
                OUTCOME_ERROR, error=self._abort_reason or "网站访问受限，已停止后续搜索",
                access_restricted=True,
            )
        try:
            outcome = self._client.query(task.code, self._should_stop)
        except Exception as exc:
            if self._cancel_event.is_set():
                return QueryOutcome(OUTCOME_CANCELLED)
            if self._abort_event.is_set():
                return QueryOutcome(
                    OUTCOME_ERROR, error=self._abort_reason or "网站访问受限，已停止后续搜索",
                    access_restricted=True,
                )
            return QueryOutcome(OUTCOME_ERROR, error=str(exc) or type(exc).__name__)
        if not isinstance(outcome, QueryOutcome):
            return QueryOutcome(OUTCOME_ERROR, error="搜索客户端返回了无效结果")
        if self._cancel_event.is_set() and outcome.status == OUTCOME_CANCELLED:
            return outcome
        if self._abort_event.is_set() and outcome.status not in (OUTCOME_FOUND, OUTCOME_NOT_FOUND):
            if outcome.status == OUTCOME_PARTIAL and outcome.candidates:
                return replace(
                    outcome, access_restricted=True,
                    error=outcome.error or self._abort_reason,
                )
            return QueryOutcome(
                OUTCOME_ERROR, error=self._abort_reason or "网站访问受限，已停止后续搜索",
                access_restricted=True,
            )
        return outcome

    def run(
        self,
        on_item_update: Callable[[Any], None] | None = None,
        on_item_started: Callable[[Any], None] | None = None,
    ) -> SearchStats:
        """Run all unique-code tasks with a bounded sliding submission window."""

        with self._lock:
            if not self._planned:
                raise RuntimeError("call plan() before run()")
            if self._running or self._finished is not None:
                raise RuntimeError("this SearchScheduler has already been run")
            self._running = True
            self._started = self._monotonic()
        tasks = list(self._tasks)
        if not tasks:
            with self._lock:
                self._finished = self._monotonic()
                self._running = False
            return self.snapshot()

        workers = int(self.settings.max_concurrency)
        executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="subtitle-search")
        futures: dict[Future[QueryOutcome], _SearchTask] = {}
        next_index = 0
        try:
            while True:
                # Never submit the whole list at once.  At most one task per
                # worker is outstanding; completed slots are replenished in
                # original scan order.  While stopped, no new work is submitted.
                while (
                    next_index < len(tasks)
                    and len(futures) < workers
                    and not self._cancel_event.is_set()
                    and not self._abort_event.is_set()
                ):
                    task = tasks[next_index]
                    next_index += 1
                    for item in task.items:
                        item.status = "正在搜索"
                    if on_item_started is not None:
                        for item in task.items:
                            try:
                                on_item_started(item)
                            except Exception:
                                pass
                    futures[executor.submit(self._execute_task, task)] = task
                if not futures:
                    break
                done, _ = wait(list(futures), return_when=FIRST_COMPLETED)
                for future in done:
                    task = futures.pop(future)
                    try:
                        outcome = future.result()
                    except Exception as exc:  # defensive: _execute_task already catches
                        outcome = QueryOutcome(OUTCOME_ERROR, error=str(exc) or type(exc).__name__)
                    if outcome.access_restricted and not self._abort_reason:
                        self._abort_reason = outcome.error or "网站访问受限"
                        self._abort_event.set()
                    try:
                        self._complete_task(task, outcome, on_item_update)
                    except Exception as exc:
                        # A reporting/cache bug must not strand the batch or
                        # corrupt success into an unhandled coordinator crash.
                        try:
                            self._complete_task(
                                task, QueryOutcome(OUTCOME_ERROR, error=f"内部错误：{exc}"), None
                            )
                        except Exception:
                            pass
            # Tasks that were never submitted because of user cancellation or
            # a source-wide access restriction never touch the network.
            for task in tasks[next_index:]:
                if self._cancel_event.is_set():
                    outcome = QueryOutcome(OUTCOME_CANCELLED)
                elif self._abort_event.is_set():
                    outcome = QueryOutcome(
                        OUTCOME_ERROR, error=self._abort_reason or "网站访问受限，已停止后续搜索",
                        access_restricted=True,
                    )
                else:
                    outcome = QueryOutcome(OUTCOME_ERROR, error="任务未能调度")
                self._complete_task(task, outcome, on_item_update)
        except BaseException:
            # Ctrl+C/KeyboardInterrupt in the CLI coordinator: make every
            # in-flight worker stop at its next safe check before waiting for
            # the executor to shut down. Completed cache rows remain committed.
            self._cancel_event.set()
            raise
        finally:
            executor.shutdown(wait=True, cancel_futures=True)
            with self._lock:
                self._finished = self._monotonic()
                self._running = False
        return self.snapshot()

    def _complete_task(
        self,
        task: _SearchTask,
        outcome: QueryOutcome,
        on_item_update: Callable[[Any], None] | None,
    ) -> None:
        if task.applied:
            return
        task.applied = True
        status = outcome.status
        if status not in (
            OUTCOME_FOUND, OUTCOME_NOT_FOUND, OUTCOME_PARTIAL, OUTCOME_ERROR, OUTCOME_CANCELLED
        ):
            outcome = QueryOutcome(OUTCOME_ERROR, error=f"未知查询状态：{status}")
            status = OUTCOME_ERROR
        valid_candidates = tuple(outcome.candidates)
        if status == OUTCOME_FOUND and not valid_candidates:
            outcome = QueryOutcome(OUTCOME_ERROR, error="搜索客户端返回 FOUND 但没有候选")
            status = OUTCOME_ERROR
        now_wall = self._clock()

        # Commit only complete conclusions, one short transaction per code.
        if status == OUTCOME_FOUND:
            ttl = float(self.settings.found_ttl_hours) * 3600.0
            self._cache_store(task.code, STATUS_FOUND, valid_candidates, ttl, now_wall)
        elif status == OUTCOME_NOT_FOUND:
            ttl = float(self.settings.not_found_ttl_days) * 86400.0
            # Positive-only jitter guarantees at least the configured period.
            ttl *= 1.0 + self._negative_jitter * max(0.0, min(1.0, self._rng.random()))
            self._cache_store(task.code, STATUS_NOT_FOUND, (), ttl, now_wall)
        elif status == OUTCOME_PARTIAL:
            self._cache_record_error(task.code, outcome.error or "部分候选详情页查询失败", now_wall)
        elif status == OUTCOME_ERROR:
            self._cache_record_error(task.code, outcome.error or "查询失败", now_wall)

        if status == OUTCOME_FOUND:
            for item in task.items:
                item.candidates = self._clone_candidates(valid_candidates)
                item.status = f"找到 {len(valid_candidates)} 个中文来源字幕"
                item.error = ""
        elif status == OUTCOME_NOT_FOUND:
            for item in task.items:
                item.candidates = []
                item.status = "未搜索到中文字幕"
                item.error = ""
        elif status == OUTCOME_PARTIAL:
            for item in task.items:
                item.candidates = self._clone_candidates(valid_candidates)
                if outcome.access_restricted:
                    suffix = "；网站访问受限，后续搜索已停止"
                elif outcome.failed_details:
                    suffix = f"{outcome.failed_details} 个候选查询失败，可重试"
                else:
                    suffix = "部分候选查询失败，可重试"
                item.status = f"找到 {len(valid_candidates)} 个中文来源字幕（{suffix}）"
                item.error = outcome.error
        elif status == OUTCOME_CANCELLED:
            for item in task.items:
                item.candidates = []
                item.status = "已取消"
                item.error = ""
        else:  # ERROR
            fallback = task.fallback
            fallback_valid = fallback is not None and fallback.is_valid(now_wall)
            for item in task.items:
                item.error = outcome.error
                if task.origin in ("新增番号", "缓存过期", "联网查询"):
                    # The user-visible query method reflects that this code
                    # has now attempted the network and failed, rather than
                    # still looking like an untouched/new cache miss.
                    item.query_mode = "联网查询"
                if fallback_valid:
                    if fallback.status == STATUS_FOUND:
                        item.candidates = self._clone_candidates(fallback.candidates)
                        item.status = (
                            f"强制刷新失败，沿用缓存：找到 {len(item.candidates)} 个中文来源字幕"
                        )
                    else:
                        item.candidates = []
                        remaining_days = max(1, math.ceil((fallback.expires_at - now_wall) / 86400))
                        item.status = (
                            "强制刷新失败，沿用缓存：未搜索到中文字幕"
                            f"（剩余 {remaining_days} 天）"
                        )
                else:
                    item.candidates = []
                    if outcome.access_restricted:
                        item.status = "查询失败：网站访问受限"
                    else:
                        item.status = "查询失败，可重试"
        with self._lock:
            stats = self._stats
            stats.completed += 1
            if status == OUTCOME_FOUND:
                stats.found += 1
            elif status == OUTCOME_NOT_FOUND:
                stats.not_found += 1
            elif status == OUTCOME_CANCELLED:
                stats.cancelled += 1
            else:
                stats.failed += 1
                if status == OUTCOME_PARTIAL:
                    stats.partial += 1
                if outcome.access_restricted:
                    stats.blocked += 1
            self._outcomes[task.code] = outcome

        if on_item_update is not None:
            for item in task.items:
                try:
                    on_item_update(item)
                except Exception:
                    # UI reporting must never break the remaining work.
                    pass

    # ------------------------------------------------------------ cache glue
    def _degrade_cache(self, exc: Exception) -> None:
        with self._lock:
            if self._stats.cache_warning:
                self._cache_usable = False
                return
            self._stats.cache_warning = (
                "搜索缓存异常，本次已降级为联网搜索（原数据库未删除）："
                f"{str(exc) or type(exc).__name__}"
            )
            self._cache_usable = False

    def _cache_store(
        self, code: str, status: str, candidates: Iterable[Any], ttl: float, now: float
    ) -> None:
        if not self._cache_usable:
            return
        try:
            self._cache.store(code, status, candidates, ttl_seconds=ttl, now=now)
        except Exception as exc:
            self._degrade_cache(exc)

    def _cache_record_error(self, code: str, error: str, now: float) -> None:
        if not self._cache_usable:
            return
        try:
            self._cache.record_error(code, error, now=now)
        except Exception as exc:
            self._degrade_cache(exc)

    # -------------------------------------------------------------- snapshots
    def snapshot(self) -> SearchStats:
        with self._lock:
            stats = replace(self._stats)
            started = self._started
            finished = self._finished
        limiter_snapshot = None
        if self._limiter is not None:
            try:
                limiter_snapshot = self._limiter.snapshot()
            except Exception:
                limiter_snapshot = None
        if limiter_snapshot is not None:
            stats.active_requests = limiter_snapshot.active
            stats.adaptive_concurrency = limiter_snapshot.current_limit
            stats.configured_concurrency = limiter_snapshot.configured_limit
            stats.pause_remaining = limiter_snapshot.pause_remaining
            stats.throttle_count = limiter_snapshot.throttle_count
        now = self._monotonic()
        if started is not None:
            end = finished if finished is not None else now
            stats.elapsed_seconds = max(0.0, end - started)
            total = stats.network_tasks_total
            if total == 0 or stats.completed >= total or finished is not None:
                stats.eta_seconds = 0.0
            elif stats.completed < self._min_eta_samples or stats.elapsed_seconds <= 0:
                stats.eta_seconds = None
            else:
                throughput = stats.completed / stats.elapsed_seconds
                stats.eta_seconds = (
                    max(0.0, (total - stats.completed) / throughput) if throughput > 0 else None
                )
        return stats
