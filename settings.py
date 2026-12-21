"""Persistent, validated search settings for SubtitleFinder.

The JSON file contains user preferences only. Search results live separately in
``cache.db`` so clearing search cache never touches preferences or media files.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import sys
import tempfile


SETTINGS_SCHEMA_VERSION = 1
APP_DIR_NAME = "SubtitleFinder"

NOT_FOUND_DAYS_RANGE = (1, 3650)
FOUND_HOURS_RANGE = (1, 8760)
CONCURRENCY_RANGE = (1, 5)


@dataclass(frozen=True)
class SearchSettings:
    """User-editable settings. Frozen so worker threads receive a stable copy."""

    cache_enabled: bool = True
    not_found_ttl_days: int = 7
    found_ttl_hours: int = 24
    max_concurrency: int = 3

    def errors(self) -> list[str]:
        problems: list[str] = []
        if type(self.cache_enabled) is not bool:
            problems.append("启用搜索缓存必须是开关值")
        if type(self.not_found_ttl_days) is not int:
            problems.append("未找到字幕有效期必须是整数天数")
        elif not (NOT_FOUND_DAYS_RANGE[0] <= self.not_found_ttl_days <= NOT_FOUND_DAYS_RANGE[1]):
            problems.append(
                f"未找到字幕有效期须为 {NOT_FOUND_DAYS_RANGE[0]}～{NOT_FOUND_DAYS_RANGE[1]} 天"
            )
        if type(self.found_ttl_hours) is not int:
            problems.append("已找到字幕有效期必须是整数小时")
        elif not (FOUND_HOURS_RANGE[0] <= self.found_ttl_hours <= FOUND_HOURS_RANGE[1]):
            problems.append(
                f"已找到字幕有效期须为 {FOUND_HOURS_RANGE[0]}～{FOUND_HOURS_RANGE[1]} 小时"
            )
        if type(self.max_concurrency) is not int:
            problems.append("最大并发数量必须是整数")
        elif not (CONCURRENCY_RANGE[0] <= self.max_concurrency <= CONCURRENCY_RANGE[1]):
            problems.append(
                f"最大并发数量须为 {CONCURRENCY_RANGE[0]}～{CONCURRENCY_RANGE[1]}"
            )
        return problems

    def validated(self) -> "SearchSettings":
        problems = self.errors()
        if problems:
            raise SettingsError("；".join(problems))
        return self


DEFAULT_SETTINGS = SearchSettings()


class SettingsError(ValueError):
    """The settings file or one of the form values is invalid."""


def app_data_dir() -> Path:
    """Return the user-local data directory without creating it.

    ``SUBTITLEFINDER_DATA_DIR`` is a test/portable override. The real default
    on Windows is exactly ``%LOCALAPPDATA%\\SubtitleFinder``.
    """

    override = os.environ.get("SUBTITLEFINDER_DATA_DIR")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        root = Path(base) if base else Path.home() / "AppData" / "Local"
        return root / APP_DIR_NAME
    # Source runs on macOS/Linux are convenient for development. Windows is the
    # supported release platform; keep equivalent XDG-style locations there.
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_DIR_NAME
    base = os.environ.get("XDG_DATA_HOME")
    root = Path(base) if base else Path.home() / ".local" / "share"
    return root / APP_DIR_NAME


def cache_path_for(data_dir: Path) -> Path:
    return Path(data_dir) / "cache.db"


def settings_path_for(data_dir: Path) -> Path:
    return Path(data_dir) / "settings.json"


def settings_from_mapping(raw: object) -> SearchSettings:
    if not isinstance(raw, dict):
        raise SettingsError("设置文件顶层必须是 JSON 对象")
    fields = ("cache_enabled", "not_found_ttl_days", "found_ttl_hours", "max_concurrency")
    values = {}
    for name in fields:
        if name in raw:
            values[name] = raw[name]
    # Schema versions newer than this build are left untouched; known fields
    # are still read when possible. Unrelated future fields are ignored.
    settings = SearchSettings(**values)
    return settings.validated()


def settings_to_mapping(settings: SearchSettings) -> dict[str, object]:
    settings.validated()
    result = {"schema_version": SETTINGS_SCHEMA_VERSION}
    result.update(asdict(settings))
    return result


class SettingsStore:
    """Small atomic JSON store. Corrupt files are reported, never overwritten."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.warning = ""

    def load(self) -> SearchSettings:
        self.warning = ""
        if not self.path.exists():
            return DEFAULT_SETTINGS
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
            return settings_from_mapping(raw)
        except (OSError, UnicodeError, json.JSONDecodeError, SettingsError) as exc:
            self.warning = f"设置文件无法读取，本次使用默认值（未改动原文件）：{exc}"
            return DEFAULT_SETTINGS

    def save(self, settings: SearchSettings) -> None:
        payload = settings_to_mapping(settings)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", newline="\n", dir=self.path.parent,
                prefix=self.path.name + ".", suffix=".tmp", delete=False,
            ) as stream:
                temporary = Path(stream.name)
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            temporary = None
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
        self.warning = ""


def parse_settings_fields(
    cache_enabled: bool,
    not_found_ttl_days: str | int,
    found_ttl_hours: str | int,
    max_concurrency: str | int,
) -> SearchSettings:
    """Parse UI text strictly and validate ranges.

    Integers only: ``3.5``, ``三天``, negative values and powers-of-ten tricks
    are rejected instead of being silently rounded or clamped.
    """

    def parse_int(value: str | int, label: str) -> int:
        if isinstance(value, bool):
            raise SettingsError(f"{label}必须是整数")
        if isinstance(value, int):
            return value
        text = str(value).strip()
        if not text or not text.isascii() or not text.isdigit():
            raise SettingsError(f"{label}必须是正整数")
        try:
            return int(text, 10)
        except ValueError as exc:  # absurdly long digit strings
            raise SettingsError(f"{label}必须是有效整数") from exc

    if type(cache_enabled) is not bool:
        raise SettingsError("启用搜索缓存必须是开关值")
    settings = SearchSettings(
        cache_enabled=cache_enabled,
        not_found_ttl_days=parse_int(not_found_ttl_days, "未找到字幕有效期"),
        found_ttl_hours=parse_int(found_ttl_hours, "已找到字幕有效期"),
        max_concurrency=parse_int(max_concurrency, "最大并发数量"),
    )
    return settings.validated()
