import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import subtitle_finder as app
from rate_limiter import AdaptiveRateLimiter
from search_cache import (
    BUSY_TIMEOUT_MS,
    CACHE_SCHEMA_VERSION,
    PROVIDER,
    SEARCH_RULES_VERSION,
    STATUS_FOUND,
    STATUS_NOT_FOUND,
    CacheDataError,
    CacheUnavailableError,
    Candidate,
    SearchCache,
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
    settings_to_mapping,
)


class CacheStorageTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.db = self.folder / "cache.db"
        self.now = [1_800_000_000.0]
        self.cache = SearchCache(self.db, clock=lambda: self.now[0])
        self.addCleanup(self.cache.close)
        self.candidates = (
            Candidate("ABC-123.zh", "https://example.test/p1", "https://example.test/1-zh-CN.srt", None),
            Candidate("ABC-123.tw", "https://example.test/p2", None, "https://example.test/2-zh-TW.srt"),
        )

    def test_first_run_creates_wal_database_with_expected_schema(self):
        self.assertTrue(self.db.is_file())
        conn = self.cache.connection
        self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
        self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], BUSY_TIMEOUT_MS)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], CACHE_SCHEMA_VERSION)
        columns = [row["name"] for row in conn.execute("PRAGMA table_info(search_cache)")]
        self.assertEqual(
            columns,
            ["code", "provider", "rules_version", "status", "candidates_json",
             "checked_at", "expires_at", "last_error", "updated_at"],
        )
        pk = [row["name"] for row in conn.execute("PRAGMA table_info(search_cache)") if row["pk"]]
        self.assertEqual(pk, ["code", "provider", "rules_version"])
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("search_cache", tables)
        self.assertIn("search_errors", tables)
        self.assertEqual(self.cache.stats().total, 0)

    def test_found_round_trip_and_order(self):
        record = self.cache.store("ABC-123", STATUS_FOUND, self.candidates, ttl_seconds=24 * 3600)
        got = self.cache.lookup("ABC-123")
        self.assertIsNotNone(got)
        self.assertEqual(got.status, STATUS_FOUND)
        self.assertEqual([c.to_dict() for c in got.candidates], [c.to_dict() for c in self.candidates])
        self.assertEqual(got.checked_at, int(self.now[0]))
        self.assertEqual(got.expires_at, record.expires_at)
        self.assertTrue(got.is_valid(self.now[0]))
        self.assertEqual((record.provider, record.rules_version), (PROVIDER, SEARCH_RULES_VERSION))
        stats = self.cache.stats()
        self.assertEqual((stats.total, stats.found, stats.not_found), (1, 1, 0))

    def test_not_found_round_trip_reopen_and_expiry_boundary(self):
        record = self.cache.store("NONE-001", STATUS_NOT_FOUND, ttl_seconds=7 * 86400)
        self.assertIsNone(self.cache.lookup("MISSING-001"))
        self.assertEqual(record.candidates, ())
        self.assertTrue(record.is_valid(record.expires_at - 1))
        self.assertFalse(record.is_valid(record.expires_at))
        self.cache.close()
        reopened = SearchCache(self.db, clock=lambda: self.now[0])
        try:
            got = reopened.lookup("NONE-001")
            self.assertEqual(got.status, STATUS_NOT_FOUND)
            self.assertEqual(got.expires_at, record.expires_at)
            self.assertEqual(reopened.stats().not_found, 1)
        finally:
            reopened.close()

    def test_update_replaces_conclusion_and_stats(self):
        self.cache.store("ABC-123", STATUS_FOUND, self.candidates, ttl_seconds=3600)
        self.cache.store("ABC-123", STATUS_NOT_FOUND, ttl_seconds=100)
        got = self.cache.lookup("ABC-123")
        self.assertEqual(got.status, STATUS_NOT_FOUND)
        self.assertEqual(got.candidates, ())
        self.assertEqual(self.cache.stats().total, 1)
        self.cache.store("ABC-123", STATUS_FOUND, self.candidates[:1], ttl_seconds=7200)
        got = self.cache.lookup("ABC-123")
        self.assertEqual(got.status, STATUS_FOUND)
        self.assertEqual([c.title for c in got.candidates], ["ABC-123.zh"])

    def test_error_does_not_change_successful_expiry_or_create_negative(self):
        original = self.cache.store("ABC-123", STATUS_FOUND, self.candidates, ttl_seconds=3600)
        self.now[0] += 50
        updated = self.cache.record_error("ABC-123", "timeout\nplease retry")
        self.assertEqual(updated, 1)
        got = self.cache.lookup("ABC-123")
        self.assertEqual((got.status, got.expires_at, got.checked_at), (STATUS_FOUND, original.expires_at, original.checked_at))
        self.assertEqual(got.candidates[0].zh_url, self.candidates[0].zh_url)
        self.assertEqual(got.last_error, "timeout please retry")
        self.assertEqual(got.updated_at, int(self.now[0]))
        self.assertIsNotNone(self.cache.lookup_error("ABC-123"))

        # No success row exists: a failure is recorded only in diagnostics.
        self.cache.record_error("FAIL-001", "network down")
        self.assertIsNone(self.cache.lookup("FAIL-001"))
        self.assertEqual(self.cache.lookup_error("FAIL-001"), "network down")
        self.assertEqual(self.cache.stats().total, 1)
        # A successful replacement clears diagnostics.
        self.cache.store("FAIL-001", STATUS_NOT_FOUND, ttl_seconds=10)
        self.assertIsNone(self.cache.lookup_error("FAIL-001"))

    def test_rules_version_and_provider_are_part_of_cache_key(self):
        self.cache.store("ABC-123", STATUS_FOUND, self.candidates, ttl_seconds=3600)
        self.assertIsNone(self.cache.lookup("ABC-123", rules_version=SEARCH_RULES_VERSION + 1))
        self.assertIsNone(self.cache.lookup("ABC-123", provider="another-site"))
        other_rules = SEARCH_RULES_VERSION + 1
        old_rules = self.cache.store("OLD-001", STATUS_NOT_FOUND, ttl_seconds=3600, rules_version=other_rules)
        self.assertIsNotNone(self.cache.lookup("OLD-001", rules_version=other_rules))
        self.assertEqual(old_rules.rules_version, other_rules)
        self.assertIsNone(self.cache.lookup("OLD-001", rules_version=other_rules + 1))
        # Only active rules/provider are counted in the user-facing statistics.
        stats = self.cache.stats()
        self.assertEqual(stats.total, 1)
        self.assertEqual(stats.found, 1)

    def test_clear_only_negative_then_all_and_does_not_remove_other_files(self):
        keep_file = self.folder / "video.mp4"
        keep_file.write_bytes(b"video")
        keep_srt = self.folder / "video.srt"
        keep_srt.write_bytes(b"subtitle")
        self.cache.store("KEEP-001", STATUS_FOUND, self.candidates, ttl_seconds=3600)
        self.cache.store("DROP-001", STATUS_NOT_FOUND, ttl_seconds=3600)
        self.cache.record_error("DROP-001", "old error")
        self.assertEqual(self.cache.clear_not_found(), 1)
        self.assertIsNotNone(self.cache.lookup("KEEP-001"))
        self.assertIsNone(self.cache.lookup("DROP-001"))
        self.assertEqual(self.cache.clear_all(), 1)
        self.assertEqual(self.cache.stats().total, 0)
        self.assertEqual(self.cache.clear_all(), 0)
        self.assertEqual(keep_file.read_bytes(), b"video")
        self.assertEqual(keep_srt.read_bytes(), b"subtitle")

    def test_invalid_payload_is_an_error_not_a_miss(self):
        self.cache.store("ABC-123", STATUS_FOUND, self.candidates, ttl_seconds=3600)
        self.cache.connection.execute(
            "UPDATE search_cache SET candidates_json = ? WHERE code = ?", ("{broken", "ABC-123")
        )
        self.cache.connection.commit()
        with self.assertRaises(CacheDataError):
            self.cache.lookup("ABC-123")
        with self.assertRaises(CacheDataError):
            self.cache.lookup("ABC-123")
        # Replacing with a valid result repairs only this key through the API.
        self.cache.store("ABC-123", STATUS_NOT_FOUND, ttl_seconds=10)
        self.assertEqual(self.cache.lookup("ABC-123").status, STATUS_NOT_FOUND)

    def test_corrupt_database_is_reported_and_never_deleted(self):
        bad_dir = self.folder / "bad"
        bad_dir.mkdir()
        bad_path = bad_dir / "cache.db"
        bad_path.write_bytes(b"this is not a sqlite database")
        before = bad_path.read_bytes()
        with self.assertRaises(CacheUnavailableError):
            SearchCache(bad_path)
        self.assertEqual(bad_path.read_bytes(), before)
        session = app.SearchSession(bad_dir)
        self.addCleanup(session.close)
        self.assertIsNone(session.open_cache())
        self.assertIn("降级", session.cache_warning)
        self.assertIsNone(session.open_cache())
        self.assertEqual(bad_path.read_bytes(), before)

    def test_future_database_version_is_not_downgraded(self):
        future_dir = self.folder / "future"
        future_dir.mkdir()
        future_path = future_dir / "cache.db"
        conn = sqlite3.connect(future_path)
        conn.execute("PRAGMA user_version = 999")
        conn.execute("CREATE TABLE note (value TEXT)")
        conn.commit()
        conn.close()
        before = future_path.read_bytes()
        with self.assertRaises(CacheUnavailableError):
            SearchCache(future_path)
        self.assertEqual(future_path.read_bytes(), before)

    def test_version_zero_database_is_migrated_without_deleting_data(self):
        legacy = self.folder / "legacy.db"
        conn = sqlite3.connect(legacy)
        conn.execute("CREATE TABLE unrelated (value TEXT)")
        conn.execute("INSERT INTO unrelated VALUES ('keep')")
        conn.commit()
        conn.close()
        migrated = SearchCache(legacy)
        try:
            self.assertEqual(migrated.connection.execute("PRAGMA user_version").fetchone()[0], CACHE_SCHEMA_VERSION)
            self.assertEqual(migrated.connection.execute("SELECT value FROM unrelated").fetchone()[0], "keep")
            self.assertEqual(migrated.stats().total, 0)
        finally:
            migrated.close()

    def test_only_complete_statuses_are_accepted(self):
        with self.assertRaises(ValueError):
            self.cache.store("ABC-123", "ERROR", ttl_seconds=60)
        with self.assertRaises(ValueError):
            self.cache.store("ABC-123", STATUS_FOUND, (), ttl_seconds=60)
        with self.assertRaises(ValueError):
            self.cache.store("ABC-123", STATUS_NOT_FOUND, ttl_seconds=0)


class SettingsTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.path = self.folder / "SubtitleFinder" / "settings.json"
        self.store = SettingsStore(self.path)

    def test_defaults_and_missing_file_do_not_create_anything(self):
        settings = self.store.load()
        self.assertEqual(settings, DEFAULT_SETTINGS)
        self.assertEqual(settings, SearchSettings(True, 7, 24, 3))
        self.assertFalse(self.path.parent.exists())
        self.assertEqual(self.store.warning, "")

    def test_save_load_atomic_json_and_schema_version(self):
        settings = SearchSettings(False, 10, 12, 5)
        self.store.save(settings)
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(raw["schema_version"], 1)
        self.assertEqual(raw["max_concurrency"], 5)
        self.assertEqual(self.store.load(), settings)
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["settings.json"])
        self.store.save(SearchSettings())
        self.assertEqual(self.store.load(), DEFAULT_SETTINGS)

    def test_corrupt_or_invalid_settings_fall_back_without_overwrite(self):
        self.path.parent.mkdir(parents=True)
        for content in (
            "{not json",
            json.dumps(["not", "an", "object"]),
            json.dumps({"not_found_ttl_days": 0}),
            json.dumps({"max_concurrency": True}),
            json.dumps({"found_ttl_hours": "24"}),
        ):
            with self.subTest(content=content):
                self.path.write_text(content, encoding="utf-8")
                self.assertEqual(self.store.load(), DEFAULT_SETTINGS)
                self.assertIn("默认值", self.store.warning)
                self.assertEqual(self.path.read_text(encoding="utf-8"), content)

    def test_future_unknown_fields_are_ignored(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({**settings_to_mapping(SearchSettings()), "future": 1}), encoding="utf-8")
        self.assertEqual(self.store.load(), SearchSettings())
        self.assertEqual(self.store.warning, "")

    def test_form_validation_and_strict_integer_parsing(self):
        self.assertEqual(parse_settings_fields(True, " 7 ", "24", "3"), DEFAULT_SETTINGS)
        cases = [
            (True, "0", "24", "3"),
            (True, "7", "0", "3"),
            (True, "7", "24", "0"),
            (True, "7", "24", "6"),
            (True, "-1", "24", "3"),
            (True, "7.5", "24", "3"),
            (True, "三天", "24", "3"),
            (True, "", "24", "3"),
            (True, "7", "24", "3.0"),
            ("yes", "7", "24", "3"),
        ]
        for values in cases:
            with self.subTest(values=values), self.assertRaises(SettingsError):
                parse_settings_fields(*values)

    def test_app_data_dir_uses_localappdata_subtitlefinder(self):
        base = self.folder / "LocalAppData"
        with patch.dict(os.environ, {"LOCALAPPDATA": str(base)}, clear=False):
            os.environ.pop("SUBTITLEFINDER_DATA_DIR", None)
            self.assertEqual(app_data_dir(), base / "SubtitleFinder")
            self.assertEqual(cache_path_for(base / "SubtitleFinder"), base / "SubtitleFinder" / "cache.db")
            self.assertEqual(settings_path_for(base / "SubtitleFinder"), base / "SubtitleFinder" / "settings.json")
        override = self.folder / "portable"
        with patch.dict(os.environ, {"SUBTITLEFINDER_DATA_DIR": str(override)}):
            self.assertEqual(app_data_dir(), override)

    def test_session_saves_settings_updates_limiter_and_survives_new_instance(self):
        session = app.SearchSession(self.folder)
        self.addCleanup(session.close)
        self.assertEqual(session.settings, DEFAULT_SETTINGS)
        changed = SearchSettings(cache_enabled=False, not_found_ttl_days=9, found_ttl_hours=6, max_concurrency=5)
        session.save_settings(changed)
        self.assertEqual(session.limiter.snapshot().configured_limit, 5)
        self.assertEqual(session.limiter.snapshot().current_limit, 5)
        self.assertIsNone(session.cache_for_search())
        second = app.SearchSession(self.folder)
        self.assertEqual(second.settings, changed)
        self.addCleanup(second.close)


if __name__ == "__main__":
    unittest.main()
