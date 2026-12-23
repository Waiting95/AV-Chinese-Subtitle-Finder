"""Qt table model, zero-copy filtering and Studio display semantics."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import unicodedata

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QSortFilterProxyModel, Qt
from PySide6.QtGui import QColor

from subtitle_finder import Item, chinese_video_marker, subtitle_path


COL_CODE = 0
COL_ORIGINAL = 1
COL_NORMALIZED = 2
COL_RENAME = 3
COL_MODE = 4
COL_STATUS = 5
COL_SPACER = 6
COLUMN_COUNT = 7

ROLE_SORT = Qt.ItemDataRole.UserRole + 1
ROLE_UID = Qt.ItemDataRole.UserRole + 2
ROLE_RAW_STATUS = Qt.ItemDataRole.UserRole + 3

FILTER_DEFS = (
    ("all", "全部视频", "fileVideo"),
    ("pending", "等待处理", "clock"),
    ("renameable", "可重命名", "pencil"),
    ("conflict", "文件冲突", "copy"),
    ("candidates", "有字幕候选", "captions"),
    ("downloaded", "已下载", "download"),
    ("notfound", "未找到字幕", "minusCircle"),
    ("failed", "查询失败", "xCircle"),
    ("skipped", "已跳过", "archive"),
)


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").casefold()


def normalized_name(item: Item) -> str:
    return item.normalized.name if item.normalized is not None else "未识别"


def is_downloaded(item: Item) -> bool:
    return bool(item.status.startswith("已下载"))


def has_candidates(item: Item) -> bool:
    return bool(item.candidates) and not is_downloaded(item)


def is_local_skip(item: Item) -> bool:
    return item.query_mode == "本地跳过"


def matches_filter(item: Item, key: str) -> bool:
    status = item.status or ""
    if key == "all":
        return True
    if key == "pending":
        return status in ("待搜索", "等待搜索", "正在搜索", "已取消")
    if key == "renameable":
        return bool(item.can_rename)
    if key == "conflict":
        return bool(item.normalize_status.startswith("冲突"))
    if key == "candidates":
        return has_candidates(item)
    if key == "downloaded":
        return is_downloaded(item)
    if key == "notfound":
        return not item.candidates and ("未搜索到中文字幕" in status or "未找到" in status)
    if key == "failed":
        return status.startswith("查询失败") or status.startswith("下载失败") or "查询失败，可重试" in status
    if key == "skipped":
        return is_local_skip(item) or is_downloaded(item)
    return True


def matches_query(item: Item, query: str) -> bool:
    q = _norm(query).strip()
    if not q:
        return True
    fields = (
        item.code or "", item.video.name, normalized_name(item),
        item.normalize_status or "", item.query_mode or "", item.status or "",
        item.error or "", str(item.video),
        # Display-only wording is added as a search convenience; business
        # filters below never read these labels.
        subtitle_display(item)[0], query_display(item)[0], file_processing_display(item)[0],
    )
    return any(q in _norm(value) for value in fields)


def filter_count(items: list[Item], key: str) -> int:
    return sum(1 for item in items if matches_filter(item, key))


def all_counts(items: list[Item]) -> dict[str, int]:
    return {key: filter_count(items, key) for key, _label, _icon in FILTER_DEFS}


def _has_query_history(item: Item) -> bool:
    return (item.query_mode or "") in ("缓存命中", "新增番号", "缓存过期", "强制刷新", "联网查询")


def file_processing_display(item: Item) -> tuple[str, str, str]:
    """Display-only mapping for the file-processing column.

    Business code still owns ``normalize_status``/``can_rename``. In
    particular a ``-C/-UC`` marker does not mean "not renameable": a filename
    can carry the embedded-subtitle marker and still be a rename candidate.
    """

    raw = item.normalize_status or "无需修改"
    if item.can_rename:
        return "可重命名", "accent", "pencil"
    if raw.startswith("冲突"):
        return ("名称重复" if "重复" in raw else "目标已存在"), "warning", "copy"
    if raw.startswith("重命名失败"):
        return "重命名失败", "error", "xCircle"
    if raw == "需要手动处理" or item.normalized is None:
        return "需要手动处理", "warning", "helpCircle"
    if raw in ("视频自带中文字幕", "无需修改"):
        if _has_query_history(item):
            return "已规范", "muted", "check"
        return "无需修改", "muted", "check"
    return raw, "muted", "circle"


def file_processing_tooltip(item: Item) -> str:
    raw = item.normalize_status or "—"
    lines = [f"文件处理：{raw}"]
    marker = chinese_video_marker(item)
    if marker:
        lines.append(f"识别到内置中文字幕标记：-{marker}")
    if item.can_rename:
        lines.append("可重命名；字幕搜索会独立按本地跳过规则判断。")
    if item.normalized is not None and item.normalized.name != item.video.name:
        lines.append(f"规范目标：{item.normalized.name}")
    return "\n".join(lines)


def query_display(item: Item) -> tuple[str, str, str]:
    """Display-only mapping for actual result provenance (details stay in tooltip)."""

    raw = item.query_mode or ""
    if raw == "缓存命中":
        return "缓存命中", "muted", "database"
    if raw in ("新增番号", "缓存过期", "强制刷新", "联网查询"):
        return "在线查询", "accent", "search"
    if raw in ("", "待搜索", "本地跳过"):
        return "—", "muted", ""
    return raw, "muted", "search"


def query_tooltip(item: Item) -> str:
    raw = item.query_mode or "尚未查询"
    if raw in ("新增番号", "缓存过期", "强制刷新", "联网查询"):
        lines = ["实际来源：在线查询", f"方式明细：{raw}"]
    elif raw == "缓存命中":
        lines = ["实际来源：缓存命中", "本次结果来自有效的 SQLite 搜索缓存。"]
    elif raw == "本地跳过":
        lines = ["本地跳过，没有联网查询。"]
    elif raw in ("", "待搜索"):
        lines = ["尚未查询，暂无查询来源。"]
    else:
        lines = [raw]
    if item.error:
        lines.append(f"错误详情：{item.error}")
    return "\n".join(lines)


def subtitle_display(item: Item) -> tuple[str, str, str]:
    """Display-only subtitle status. Raw status remains the business source."""

    raw = item.status or "待搜索"
    if raw.startswith("已下载"):
        return "已下载 .srt", "success", "checkCircle"
    if raw in ("待搜索", "等待搜索"):
        return "等待搜索", "muted", "clock"
    if raw == "正在搜索":
        return "正在搜索", "accent", "loader"
    if raw == "已取消":
        return "已取消", "muted", "minusCircle"
    if raw.startswith("查询失败"):
        return raw, "error", "xCircle"
    if raw.startswith("下载失败"):
        return "下载失败，可重试", "error", "xCircle"
    if raw.startswith("已跳过"):
        if "同名字幕" in raw:
            return "已有同名字幕", "muted", "fileCheck"
        if "中文字幕" in raw or "自带" in raw or "视频标记" in raw:
            return "自带中文字幕", "muted", "captions"
        if "未识别" in raw:
            return "未识别番号", "warning", "helpCircle"
        return raw, "muted", "minusCircle"
    if "未搜索到中文字幕" in raw:
        return "未找到字幕", "muted", "minusCircle"
    if raw.startswith("强制刷新失败，沿用缓存："):
        match = re.search(r"找到\s+(\d+)\s*个中文来源字幕", raw)
        if match or item.candidates:
            n = int(match.group(1)) if match else len(item.candidates)
            return f"沿用缓存 · 找到 {n} 个候选", "warning", "alertTriangle"
        return "沿用缓存 · 未找到字幕", "warning", "alertTriangle"
    if raw.startswith("找到 "):
        m = re.match(r"找到 (\d+) 个中文来源字幕(.*)", raw)
        if m:
            partial = "失败" in m.group(2) or "受限" in m.group(2)
            return f"找到 {m.group(1)} 个候选", ("warning" if partial else "success"), ("alertTriangle" if partial else "checkCircle")
    if "未识别" in raw or not item.code:
        return "未识别番号", "warning", "helpCircle"
    return raw, "muted", "circle"


def subtitle_tooltip(item: Item) -> str:
    raw = item.status or "待搜索"
    text, tone, icon = subtitle_display(item)
    lines = []
    if raw != text:
        lines.append(f"原始状态：{raw}")
    else:
        lines.append(raw)
    if item.error:
        lines.append(f"错误详情：{item.error}")
    if "未搜索到中文字幕" in raw:
        if "剩余" in raw:
            lines.append("到期后下次搜索将重新查询；不会在后台定时自动联网。")
        else:
            lines.append("本次没有找到符合条件的中文字幕，可强制重新搜索此视频。")
    if raw.startswith("下载失败") or raw.startswith("查询失败"):
        lines.append("可在右侧详情查看原因并重试。")
    if "失败" in raw and raw.startswith("找到 "):
        lines.append("部分候选详情查询失败；可在右侧查看或重试。")
    return "\n".join(lines)


def pretty_status(item: Item) -> str:
    """Short subtitle-status wording while Item.status stays canonical."""

    return subtitle_display(item)[0]


def status_tone_icon(item: Item) -> tuple[str, str]:
    _text, tone, icon_name = subtitle_display(item)
    return tone, icon_name


def item_to_clipboard_code(item: Item) -> str:
    return item.code or item.video.name


@dataclass
class ActionCounts:
    all_videos: int = 0
    filtered_videos: int = 0
    selected_videos: int = 0
    selected_codes: int = 0
    searchable_all: int = 0
    searchable_filtered: int = 0
    searchable_selected: int = 0
    renameable_all: int = 0
    renameable_filtered: int = 0
    renameable_selected: int = 0
    # Entries that may enter the editable rename preview.  Already-canonical,
    # subtitle-backed and C/UC rows are editable too; ``can_rename`` remains
    # the narrower "safe automatic rename" predicate used by the table filter.
    editable_all: int = 0
    editable_filtered: int = 0
    editable_selected: int = 0
    downloadable_all: int = 0
    downloadable_filtered: int = 0
    downloadable_selected: int = 0


def _searchable(item: Item) -> bool:
    return bool(item.code) and not is_local_skip(item)


def _downloadable(item: Item) -> bool:
    return bool(item.candidates) and not is_downloaded(item) and not is_local_skip(item)


def _editable(item: Item) -> bool:
    return bool(item.code)


def action_counts(items: list[Item], selected: list[Item], proxy_rows: list[Item]) -> ActionCounts:
    return ActionCounts(
        all_videos=len(items), filtered_videos=len(proxy_rows), selected_videos=len(selected),
        selected_codes=len({item.code for item in selected if item.code}),
        searchable_all=sum(_searchable(i) for i in items),
        searchable_filtered=sum(_searchable(i) for i in proxy_rows),
        searchable_selected=sum(_searchable(i) for i in selected),
        renameable_all=sum(i.can_rename for i in items),
        renameable_filtered=sum(i.can_rename for i in proxy_rows),
        renameable_selected=sum(i.can_rename for i in selected),
        editable_all=sum(_editable(i) for i in items),
        editable_filtered=sum(_editable(i) for i in proxy_rows),
        editable_selected=sum(_editable(i) for i in selected),
        downloadable_all=sum(_downloadable(i) for i in items),
        downloadable_filtered=sum(_downloadable(i) for i in proxy_rows),
        downloadable_selected=sum(_downloadable(i) for i in selected),
    )


class VideoTableModel(QAbstractTableModel):
    """One stable Item object = one row. Never index business items by view row."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.items: list[Item] = []
        self._row_by_uid: dict[int, int] = {}
        self.display_mode = "compact"

    def set_items(self, items: list[Item]) -> None:
        self.beginResetModel()
        self.items = list(items)
        self._row_by_uid = {id(item): row for row, item in enumerate(self.items)}
        self.endResetModel()

    def append_items(self, items: list[Item]) -> None:
        """Append new rows without resetting existing Item identities/selections."""

        items = list(items)
        if not items:
            return
        first = len(self.items)
        self.beginInsertRows(QModelIndex(), first, first + len(items) - 1)
        self.items.extend(items)
        self._row_by_uid = {id(item): row for row, item in enumerate(self.items)}
        self.endInsertRows()

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.items)

    def columnCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else COLUMN_COUNT

    def item_at(self, row: int) -> Item:
        return self.items[row]

    def row_for_item(self, item: Item) -> int:
        return self._row_by_uid.get(id(item), -1)

    def set_display_mode(self, mode: str) -> None:
        mode = "compare" if mode == "compare" else "compact"
        if mode == self.display_mode:
            return
        self.display_mode = mode
        self.headerDataChanged.emit(Qt.Orientation.Horizontal, COL_ORIGINAL, COL_NORMALIZED)

    def refresh_item(self, item: Item, roles=None) -> None:
        row = self.row_for_item(item)
        if row < 0:
            return
        left, right = self.index(row, 0), self.index(row, COLUMN_COUNT - 1)
        if roles is None:
            self.dataChanged.emit(left, right)
        else:
            self.dataChanged.emit(left, right, roles)

    def refresh_all(self) -> None:
        if not self.items:
            return
        self.dataChanged.emit(self.index(0, 0), self.index(len(self.items) - 1, COLUMN_COUNT - 1))

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation != Qt.Orientation.Horizontal:
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            if section == COL_CODE:
                return "番号"
            if section == COL_ORIGINAL:
                return "原始文件名" if self.display_mode == "compare" else "文件名"
            if section == COL_NORMALIZED:
                return "规范文件名"
            if section == COL_RENAME:
                return "文件处理"
            if section == COL_MODE:
                return "查询方式"
            if section == COL_STATUS:
                return "字幕状态"
            return ""
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        return None

    def sort_value(self, item: Item, column: int):
        if column == COL_CODE:
            return (item.code or "未识别").casefold()
        if column == COL_ORIGINAL:
            return item.video.name.casefold()
        if column == COL_NORMALIZED:
            return normalized_name(item).casefold()
        if column == COL_RENAME:
            return file_processing_display(item)[0].casefold()
        if column == COL_MODE:
            return query_display(item)[0].casefold()
        if column == COL_STATUS:
            return subtitle_display(item)[0].casefold()
        return ""

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        row, col = index.row(), index.column()
        if row < 0 or row >= len(self.items):
            return None
        item = self.items[row]
        if role == ROLE_UID:
            return id(item)
        if role == ROLE_SORT:
            return self.sort_value(item, col)
        if role == ROLE_RAW_STATUS:
            return item.status
        if role == Qt.ItemDataRole.DisplayRole:
            if col == COL_CODE:
                return item.code or "未识别"
            if col == COL_ORIGINAL:
                return item.video.name
            if col == COL_NORMALIZED:
                return normalized_name(item)
            if col == COL_RENAME:
                return file_processing_display(item)[0]
            if col == COL_MODE:
                return query_display(item)[0]
            if col == COL_STATUS:
                return subtitle_display(item)[0]
            return ""
        if role == Qt.ItemDataRole.ToolTipRole:
            if col == COL_STATUS:
                return subtitle_tooltip(item)
            if col == COL_MODE:
                return query_tooltip(item)
            if col == COL_RENAME:
                return file_processing_tooltip(item)
            if col in (COL_CODE, COL_ORIGINAL, COL_NORMALIZED):
                if col != COL_CODE:
                    original = str(item.video)
                    normalized = normalized_name(item)
                    if normalized != item.video.name:
                        return f"{original}\n规范目标：{normalized}"
                    return original
                return str(item.video)
            return None
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        if role == Qt.ItemDataRole.ForegroundRole:
            return None
        return None

    def flags(self, index: QModelIndex):
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable


class VideoFilterProxyModel(QSortFilterProxyModel):
    """Category + keyword + sort, operating on Item references, not view row numbers."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.filter_key = "all"
        self.query = ""
        self.setDynamicSortFilter(True)
        self.setSortRole(ROLE_SORT)
        self.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)

    def source(self) -> VideoTableModel:
        return self.sourceModel()  # type: ignore[return-value]

    def set_criteria(self, filter_key: str, query: str) -> None:
        if filter_key == self.filter_key and query == self.query:
            return
        self.filter_key = filter_key
        self.query = query
        self.invalidateFilter()

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:
        model = self.source()
        if source_row < 0 or source_row >= len(model.items):
            return False
        item = model.items[source_row]
        return matches_filter(item, self.filter_key) and matches_query(item, self.query)

    def lessThan(self, left: QModelIndex, right: QModelIndex) -> bool:
        m = self.source()
        li, ri = m.items[left.row()], m.items[right.row()]
        a, b = m.sort_value(li, left.column()), m.sort_value(ri, right.column())
        if left.column() == COL_CODE:
            # Unrecognized rows stay last in either direction by using a wrapper.
            ak = (li.code is None, a)
            bk = (ri.code is None, b)
            return ak < bk
        return a < b

    def visible_items(self) -> list[Item]:
        m = self.source()
        out: list[Item] = []
        for row in range(self.rowCount()):
            idx = self.index(row, 0)
            source = self.mapToSource(idx)
            if source.isValid():
                out.append(m.items[source.row()])
        return out

    def sort_now(self, column: int, order: Qt.SortOrder) -> None:
        self.sort(column, order)
