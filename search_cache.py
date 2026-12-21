"""SQLite-backed search cache for SubtitleFinder.

Only network search conclusions are stored here:

* ``FOUND``   — a complete search plus all candidate details succeeded;
* ``NOT_FOUND`` — a complete, structurally valid search yielded no eligible
  Chinese-origin subtitle.

Transient errors, partial detail failures, blocked pages and cancellations are
never written as ``NOT_FOUND``.  Video files, same-name subtitles, paths and
drives are intentionally absent from this database; those remain authoritative
on the filesystem and are checked afresh for every scan.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Iterable


CACHE_SCHEMA_VERSION = 1
SEARCH_RULES_VERSION = 1
PROVIDER = "subtitlecat"
STATUS_FOUND = "FOUND"
STATUS_NOT_FOUND = "NOT_FOUND"
STATUS_VALUES = (STATUS_FOUND, STATUS_NOT_FOUND)
BUSY_TIMEOUT_MS = 5000


class CacheError(RuntimeError):
    """Base class for cache-layer failures."""


class CacheUnavailableError(CacheError):
    """The database cannot be opened, migrated, or was corrupted."""


class CacheDataError(CacheError):
    """A row exists but its cached candidate payload is malformed."""


@dataclass
class Candidate:
    """A subtitle candidate. Kept mutable for compatibility with v1.1.x."""

    title: str
    page_url: str
    zh_url: str | None = None
    tw_url: str | None = None

    def to_dict(self) -> dict[str, str | None]:
        return {
            "title": self.title,
            "page_url": self.page_url,
            "zh_url": self.zh_url,
            "tw_url": self.tw_url,
        }

    @classmethod
    def from_dict(cls, raw: object) -> "Candidate":
        if not isinstance(raw, dict):
            raise CacheDataError("缓存候选不是对象")
        title = raw.get("title")
        page_url = raw.get("page_url")
        zh_url = raw.get("zh_url")
        tw_url = raw.get("tw_url")
        if not isinstance(title, str) or not isinstance(page_url, str):
            raise CacheDataError("缓存候选缺少标题或来源页面")
        for value in (zh_url, tw_url):
            if value is not None and not isinstance(value, str):
                raise CacheDataError("缓存候选下载地址格式异常")
        return cls(title=title, page_url=page_url, zh_url=zh_url, tw_url=tw_url)


@dataclass(frozen=True)
class CacheRecord:
    code: str
    provider: str
    rules_version: int
    status: str
    candidates: tuple[Candidate, ...]
    checked_at: int
    expires_at: int
    last_error: str
    updated_at: int

    def is_valid(self, now: float) -> bool:
        return self.expires_at > now


@dataclass(frozen=True)
class CacheStats:
    total: int = 0
    found: int = 0
    not_found: int = 0
    size_bytes: int = 0


class SearchCache:
    """One process-wide, lock-serialised SQLite cache connection.

    SQLite's WAL mode allows readers during a write.  A re-entrant lock plus
    short transactions keep all writes serialised even when coordinator and
    download threads call cache methods at the same time.  Network requests
    are never performed while the lock or a write transaction is held.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        clock=time.time,
        rules_version: int = SEARCH_RULES_VERSION,
    ) -> None:
        self.path = Path(path)
        self._clock = clock
        if type(rules_version) is not int or rules_version < 1:
            raise ValueError("rules_version must be a positive integer")
        self.rules_version = rules_version
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        try:
            if os.fspath(path) != ":memory:":
                self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                os.fspath(path), timeout=BUSY_TIMEOUT_MS / 1000.0,
                check_same_thread=False,
            )
            self._conn = conn
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version > CACHE_SCHEMA_VERSION:
                # Check before journal_mode/WAL or any schema write so a file
                # created by a newer SubtitleFinder stays byte-for-byte intact.
                raise CacheUnavailableError(
                    f"缓存数据库版本 {version} 高于当前程序支持的 {CACHE_SCHEMA_VERSION}，"
                    "请升级 SubtitleFinder；原数据库未被修改"
                )
            if os.fspath(path) != ":memory:":
                mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
                if str(mode).lower() != "wal":
                    raise CacheUnavailableError(f"无法开启 SQLite WAL 模式（得到 {mode!r}）")
                conn.execute("PRAGMA synchronous = NORMAL")
            self._migrate()
        except Exception as exc:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None
            if isinstance(exc, CacheError):
                raise
            raise CacheUnavailableError(
                f"无法打开搜索缓存数据库：{exc}"
            ) from exc

    @property
    def connection(self) -> sqlite3.Connection:
        if self._conn is None:
            raise CacheUnavailableError("搜索缓存数据库已关闭")
        return self._conn

    def _migrate(self) -> None:
        """Apply ordered schema migrations using SQLite's user_version.

        Version 1 is the first public schema.  Future versions add one
        function/branch per step; existing rows are never dropped here.
        """

        with self._lock:
            conn = self.connection
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version > CACHE_SCHEMA_VERSION:
                raise CacheUnavailableError(
                    f"缓存数据库版本 {version} 高于当前程序支持的 {CACHE_SCHEMA_VERSION}，"
                    "请升级 SubtitleFinder；原数据库未被修改"
                )
            if version < 1:
                with conn:
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS search_cache (
                            code TEXT NOT NULL,
                            provider TEXT NOT NULL,
                            rules_version INTEGER NOT NULL CHECK (rules_version >= 1),
                            status TEXT NOT NULL CHECK (status IN ('FOUND', 'NOT_FOUND')),
                            candidates_json TEXT NOT NULL DEFAULT '[]',
                            checked_at INTEGER NOT NULL,
                            expires_at INTEGER NOT NULL,
                            last_error TEXT NOT NULL DEFAULT '',
                            updated_at INTEGER NOT NULL,
                            PRIMARY KEY (code, provider, rules_version)
                        )
                        """
                    )
                    conn.execute(
                        """
                        CREATE INDEX IF NOT EXISTS idx_search_cache_status_expiry
                        ON search_cache (provider, rules_version, status, expires_at)
                        """
                    )
                    # Failures are diagnostics only.  They are deliberately
                    # kept outside search_cache so they can never be mistaken
                    # for NOT_FOUND or change a prior successful expiry.
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS search_errors (
                            code TEXT NOT NULL,
                            provider TEXT NOT NULL,
                            rules_version INTEGER NOT NULL,
                            last_error TEXT NOT NULL,
                            attempted_at INTEGER NOT NULL,
                            PRIMARY KEY (code, provider, rules_version)
                        )
                        """
                    )
                    conn.execute(f"PRAGMA user_version = {CACHE_SCHEMA_VERSION}")
                version = CACHE_SCHEMA_VERSION
            # Future: while version < CACHE_SCHEMA_VERSION: _migrate_one(version).
            if version != CACHE_SCHEMA_VERSION:
                raise CacheUnavailableError("缓存数据库迁移未完成")

    def lookup(
        self,
        code: str,
        *,
        now: float | None = None,
        provider: str = PROVIDER,
        rules_version: int | None = None,
    ) -> CacheRecord | None:
        """Return a row (possibly expired) or None when this key has no row.

        An absent row is a cache miss.  A SQLite or payload error raises and is
        never reported as NOT_FOUND or as an ordinary miss by callers.
        """

        active_rules = self.rules_version if rules_version is None else rules_version
        with self._lock:
            row = self.connection.execute(
                """
                SELECT code, provider, rules_version, status, candidates_json,
                       checked_at, expires_at, last_error, updated_at
                FROM search_cache
                WHERE code = ? AND provider = ? AND rules_version = ?
                """,
                (code, provider, active_rules),
            ).fetchone()
        if row is None:
            return None
        candidates: list[Candidate] = []
        if row["status"] == STATUS_FOUND:
            try:
                raw = json.loads(row["candidates_json"])
                if not isinstance(raw, list) or not raw:
                    raise CacheDataError("FOUND 缓存缺少候选列表")
                candidates = [Candidate.from_dict(item) for item in raw]
                if any(not (c.zh_url or c.tw_url) for c in candidates):
                    raise CacheDataError("缓存候选缺少中文下载地址")
            except (json.JSONDecodeError, TypeError, CacheDataError) as exc:
                raise CacheDataError(f"番号 {code} 的缓存候选数据损坏：{exc}") from exc
        elif row["status"] != STATUS_NOT_FOUND:
            raise CacheDataError(f"未知缓存状态：{row['status']!r}")
        return CacheRecord(
            code=row["code"],
            provider=row["provider"],
            rules_version=row["rules_version"],
            status=row["status"],
            candidates=tuple(candidates),
            checked_at=int(row["checked_at"]),
            expires_at=int(row["expires_at"]),
            last_error=row["last_error"] or "",
            updated_at=int(row["updated_at"]),
        )

    def store(
        self,
        code: str,
        status: str,
        candidates: Iterable[Candidate] = (),
        *,
        ttl_seconds: float,
        now: float | None = None,
        provider: str = PROVIDER,
        rules_version: int | None = None,
    ) -> CacheRecord:
        """Commit one complete query conclusion immediately."""

        if status not in STATUS_VALUES:
            raise ValueError("only complete FOUND / NOT_FOUND results may be cached")
        active_rules = self.rules_version if rules_version is None else rules_version
        if not code or not provider or active_rules < 1:
            raise ValueError("invalid cache key")
        if not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError("cache ttl must be positive")
        current = self._clock() if now is None else float(now)
        candidate_list = [Candidate.from_dict(c.to_dict()) for c in candidates]
        if status == STATUS_FOUND:
            if not candidate_list or any(not (c.zh_url or c.tw_url) for c in candidate_list):
                raise ValueError("FOUND requires at least one downloadable candidate")
            payload = json.dumps(
                [c.to_dict() for c in candidate_list], ensure_ascii=False, separators=(",", ":")
            )
        else:
            candidate_list = []
            payload = "[]"
        checked = int(current)
        expires = int(math.ceil(current + ttl_seconds))
        updated = int(current)
        with self._lock:
            with self.connection:
                self.connection.execute(
                    """
                    INSERT INTO search_cache (
                        code, provider, rules_version, status, candidates_json,
                        checked_at, expires_at, last_error, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, '', ?)
                    ON CONFLICT(code, provider, rules_version) DO UPDATE SET
                        status = excluded.status,
                        candidates_json = excluded.candidates_json,
                        checked_at = excluded.checked_at,
                        expires_at = excluded.expires_at,
                        last_error = '',
                        updated_at = excluded.updated_at
                    """,
                    (code, provider, active_rules, status, payload, checked, expires, updated),
                )
                self.connection.execute(
                    """
                    DELETE FROM search_errors
                    WHERE code = ? AND provider = ? AND rules_version = ?
                    """,
                    (code, provider, active_rules),
                )
        return CacheRecord(
            code=code, provider=provider, rules_version=active_rules, status=status,
            candidates=tuple(candidate_list), checked_at=checked, expires_at=expires,
            last_error="", updated_at=updated,
        )

    def record_error(
        self,
        code: str,
        error: str,
        *,
        now: float | None = None,
        provider: str = PROVIDER,
        rules_version: int | None = None,
    ) -> int:
        """Record diagnostic text without changing any successful conclusion.

        In particular, checked_at, expires_at, status and candidates are left
        untouched.  A separate diagnostics row is recorded even when there is
        no search_cache row: failures are never a negative cache entry and
        never make a code "not found".
        """

        current = self._clock() if now is None else float(now)
        active_rules = self.rules_version if rules_version is None else rules_version
        message = " ".join(str(error).split())[:1000]
        with self._lock:
            with self.connection:
                cursor = self.connection.execute(
                    """
                    UPDATE search_cache
                    SET last_error = ?, updated_at = ?
                    WHERE code = ? AND provider = ? AND rules_version = ?
                    """,
                    (message, int(current), code, provider, active_rules),
                )
                self.connection.execute(
                    """
                    INSERT INTO search_errors (
                        code, provider, rules_version, last_error, attempted_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(code, provider, rules_version) DO UPDATE SET
                        last_error = excluded.last_error,
                        attempted_at = excluded.attempted_at
                    """,
                    (code, provider, active_rules, message, int(current)),
                )
                return cursor.rowcount

    def lookup_error(
        self,
        code: str,
        *,
        provider: str = PROVIDER,
        rules_version: int | None = None,
    ) -> str | None:
        """Return the latest failure diagnostic, if any (never a cache hit)."""

        active_rules = self.rules_version if rules_version is None else rules_version
        with self._lock:
            row = self.connection.execute(
                """
                SELECT last_error FROM search_errors
                WHERE code = ? AND provider = ? AND rules_version = ?
                """,
                (code, provider, active_rules),
            ).fetchone()
        return None if row is None else str(row["last_error"])

    def clear_not_found(self) -> int:
        with self._lock:
            with self.connection:
                cursor = self.connection.execute(
                    "DELETE FROM search_cache WHERE status = ?", (STATUS_NOT_FOUND,)
                )
            self._checkpoint_best_effort()
            return cursor.rowcount

    def clear_all(self) -> int:
        with self._lock:
            with self.connection:
                cursor = self.connection.execute("DELETE FROM search_cache")
                self.connection.execute("DELETE FROM search_errors")
            self._checkpoint_best_effort()
            return cursor.rowcount

    def _checkpoint_best_effort(self) -> None:
        # Reclaim the WAL after an explicit cache clear. Never let a busy
        # checkpoint turn a successful logical clear into an error.
        try:
            self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        except sqlite3.Error:
            pass

    def stats(self) -> CacheStats:
        with self._lock:
            rows = self.connection.execute(
                """
                SELECT status, COUNT(*) AS n FROM search_cache
                WHERE provider = ? AND rules_version = ?
                GROUP BY status
                """,
                (PROVIDER, self.rules_version),
            ).fetchall()
            counts = {row["status"]: int(row["n"]) for row in rows}
        size = 0
        if os.fspath(self.path) != ":memory:":
            for suffix in ("", "-wal", "-shm"):
                try:
                    size += os.stat(os.fspath(self.path) + suffix).st_size
                except OSError:
                    pass
        found = counts.get(STATUS_FOUND, 0)
        not_found = counts.get(STATUS_NOT_FOUND, 0)
        return CacheStats(total=found + not_found, found=found, not_found=not_found, size_bytes=size)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    def __enter__(self) -> "SearchCache":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()
