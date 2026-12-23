"""Fixed-width Studio subtitle inspector: candidates, state guidance and save footer."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QFont, QIcon
from PySide6.QtWidgets import (
    QFrame, QGridLayout, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QProgressBar, QPushButton, QRadioButton, QScrollArea, QSizePolicy,
    QToolButton, QVBoxLayout, QWidget,
)

import re

from subtitle_finder import Item, chinese_video_marker, has_chinese_video_marker, subtitle_path

from .icons import icon, pixmap
from .models import (
    file_processing_display, file_processing_tooltip, has_candidates, is_downloaded,
    is_local_skip, normalized_name, query_display, query_tooltip, subtitle_display,
    subtitle_tooltip,
)
from .theme_manager import ThemeManager
from .widgets import clear_layout


TONE_SOFT = {
    "success": "success_soft", "warning": "warning_soft", "error": "error_soft",
    "info": "info_soft", "muted": "muted_soft", "cyan": "cyan_soft",
    "orange": "orange_soft", "cache": "cache_soft", "accent": "accent_soft",
}


def _icon_label(theme: ThemeManager, name: str, tone: str, size: int = 20, box: bool = False) -> QLabel:
    lab = QLabel()
    t = theme.tokens
    color_key = {"success": "success", "warning": "warning", "error": "error", "info": "info",
                 "cyan": "cyan", "orange": "orange", "accent": "accent_text", "cache": "cache"}.get(tone, "text2")
    lab.setPixmap(pixmap(name, t[color_key], size))
    lab.setAlignment(Qt.AlignmentFlag.AlignCenter)
    if box:
        lab.setFixedSize(50, 50)
        soft = t[TONE_SOFT.get(tone, "muted_soft")]
        lab.setStyleSheet(f"background: {soft}; border: 1px solid {t['border']}; border-radius: 13px;")
    return lab


def _badge(text: str, tone: str) -> QLabel:
    lab = QLabel(text)
    lab.setProperty("badge", tone)
    lab.setWordWrap(False)
    lab.setToolTip(text)
    return lab


class CandidateCard(QFrame):
    selected = Signal(int)
    openRequested = Signal(int)

    def __init__(self, theme: ThemeManager, candidate, index: int, chosen: bool, parent=None):
        super().__init__(parent)
        self.theme = theme
        self.index = index
        self.setObjectName("candidateCard")
        self.setProperty("selected", "true" if chosen else "false")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(6)
        top = QHBoxLayout(); top.setContentsMargins(0, 0, 0, 0); top.setSpacing(5)
        self.radio = QRadioButton(candidate.title)
        self.radio.setObjectName("candidateRadio")
        self.radio.setChecked(chosen)
        self.radio.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.radio.setAccessibleName(f"候选 {index + 1}：{candidate.title}")
        self.radio.setToolTip(f"{candidate.title}\n{candidate.page_url}")
        self.radio.toggled.connect(self._radio_toggled)
        top.addWidget(self.radio, 1)
        if index == 0:
            rec = QLabel("推荐"); rec.setProperty("rec", "true")
            top.addWidget(rec, 0, Qt.AlignmentFlag.AlignTop)
        root.addLayout(top)
        # Only real, usable language links become tags.  Empty "无简体中文" /
        # "无繁体中文" pills were noise; the source name is shown once in the
        # candidate-section header instead of repeating on every card.
        self.tags: list[QLabel] = []
        langs = QHBoxLayout(); langs.setContentsMargins(22, 0, 0, 0); langs.setSpacing(5)
        for label_text, available in (("简体中文", bool(candidate.zh_url)), ("繁体中文", bool(candidate.tw_url))):
            if not available:
                continue
            tag = QLabel(label_text)
            tag.setProperty("role", "tag"); tag.setProperty("available", "true")
            tag.setToolTip(f"此候选提供{label_text}下载链接")
            self.tags.append(tag)
            langs.addWidget(tag)
        langs.addStretch(1)
        self.open_btn = QPushButton("打开来源")
        self.open_btn.setProperty("role", "cardButton")
        self.open_btn.setIcon(icon("external", theme.tokens["accent_text"], 16))
        self.open_btn.setIconSize(QSize(16, 16))
        self.open_btn.setToolTip(candidate.page_url)
        self.open_btn.setAccessibleName(f"打开 {candidate.title} 的来源网页")
        self.open_btn.clicked.connect(lambda: self.openRequested.emit(self.index))
        langs.addWidget(self.open_btn)
        root.addLayout(langs)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

    def _radio_toggled(self, checked: bool) -> None:
        if checked:
            self.selected.emit(self.index)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.radio.setChecked(True)
        super().mousePressEvent(event)

    def set_chosen(self, chosen: bool) -> None:
        if self.property("selected") == ("true" if chosen else "false"):
            return
        self.setProperty("selected", "true" if chosen else "false")
        self.radio.blockSignals(True); self.radio.setChecked(chosen); self.radio.blockSignals(False)
        self.style().unpolish(self); self.style().polish(self)
        self.update()


class SubtitlePanel(QWidget):
    closeRequested = Signal()
    candidateSelected = Signal(int)
    candidateOpenRequested = Signal(int)
    downloadCurrentRequested = Signal()
    downloadSelectedRequested = Signal()
    renameSelectedRequested = Signal()
    forceSearchSingleRequested = Signal()
    searchSingleRequested = Signal()
    openLocationRequested = Signal()

    def __init__(self, theme: ThemeManager, parent=None):
        super().__init__(parent)
        self.theme = theme
        self.setObjectName("subtitlePanel")
        self.setMinimumWidth(300)
        self.setMaximumWidth(480)
        self._context = ([], [], 0, False, "")
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0); root.setSpacing(0)
        self.header = QWidget(); self.header.setObjectName("inspectorHeader")
        head = QHBoxLayout(self.header); head.setContentsMargins(16, 8, 10, 8); head.setSpacing(6)
        self.title = QLabel("字幕详情"); self.title.setProperty("role", "panelHeading")
        self.close_btn = QToolButton(); self.close_btn.setProperty("role", "iconButton")
        self.close_btn.setFixedSize(28, 26); self.close_btn.clicked.connect(self.closeRequested)
        head.addWidget(self.title); head.addStretch(1); head.addWidget(self.close_btn)
        root.addWidget(self.header)
        self.body = QWidget(); self.body.setObjectName("inspectorBody")
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(0, 0, 0, 0); self.body_layout.setSpacing(0)
        root.addWidget(self.body, 1)
        self.theme.changed.connect(self._theme_changed)
        self._refresh_header()
        self.set_context([], [], 0, False, "")

    def _theme_changed(self) -> None:
        self._refresh_header()
        self.set_context(*self._context)

    def _refresh_header(self) -> None:
        t = self.theme.tokens
        self.close_btn.setIcon(icon("panelRightClose", t["text2"], 17))
        self.close_btn.setToolTip("折叠字幕详情"); self.close_btn.setAccessibleName("折叠字幕详情")

    def set_context(self, all_items: list[Item], selected: list[Item], chosen_index: int,
                    busy: bool, operation: str) -> None:
        self._context = (list(all_items), list(selected), chosen_index, busy, operation)
        clear_layout(self.body_layout)
        if not selected:
            page = self._state_page(
                "fileSearch", "muted", "选择一个视频查看字幕详情",
                "选中一行后，这里会显示它的字幕候选、来源和将要保存的同名 .srt。",
            )
            self._add_scroll_page(page)
            return
        if len(selected) > 1:
            self._add_scroll_page(self._multi_page(selected, busy))
            return
        item = selected[0]
        idx = max(0, min(chosen_index, max(0, len(item.candidates) - 1)))
        if (item.candidates and not is_downloaded(item) and not is_local_skip(item)
                and not has_chinese_video_marker(item) and not subtitle_path(item.video).is_file()):
            self._build_candidates(item, idx, busy)
            return
        self._add_scroll_page(self._single_state_page(item, busy))

    def _add_scroll_page(self, widget: QWidget) -> None:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(widget)
        self.body_layout.addWidget(scroll, 1)

    def _state_body(self, icon_name: str, tone: str, title: str, body: str, *, file_text: str = "",
                    hints: tuple[tuple[str, str], ...] = (), error: str = "") -> QWidget:
        widget = QWidget()
        widget.setObjectName("transparentBody")
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(18, 20, 18, 18); layout.setSpacing(10)
        icon_lab = _icon_label(self.theme, icon_name, tone, 26, box=True)
        layout.addWidget(icon_lab, 0, Qt.AlignmentFlag.AlignHCenter)
        title_lab = QLabel(title); title_lab.setObjectName("inspStateTitle")
        title_lab.setAlignment(Qt.AlignmentFlag.AlignHCenter); title_lab.setWordWrap(True)
        layout.addWidget(title_lab)
        body_lab = QLabel(body); body_lab.setObjectName("inspStateBody"); body_lab.setWordWrap(True)
        body_lab.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(body_lab)
        if file_text:
            file_lab = QLabel(file_text); file_lab.setObjectName("inspStateFile"); file_lab.setWordWrap(True)
            file_lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            layout.addWidget(file_lab)
        if error:
            err = QLabel(error); err.setWordWrap(True); err.setProperty("badge", "error")
            layout.addWidget(err)
        if hints:
            box = QWidget(); grid = QGridLayout(box); grid.setContentsMargins(0, 3, 0, 0); grid.setHorizontalSpacing(10); grid.setVerticalSpacing(4)
            for row, (k, v) in enumerate(hints):
                kl = QLabel(k); kl.setObjectName("inspMuted"); kl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
                vl = QLabel(v); vl.setObjectName("inspFieldValue"); vl.setWordWrap(True)
                grid.addWidget(kl, row, 0); grid.addWidget(vl, row, 1)
            grid.setColumnStretch(1, 1)
            layout.addWidget(box)
        layout.addStretch(1)
        return widget

    def _state_page(self, icon_name: str, tone: str, title: str, body: str, *, file_text: str = "",
                    hints: tuple[tuple[str, str], ...] = (), error: str = "", buttons: list | None = None) -> QWidget:
        widget = self._state_body(icon_name, tone, title, body, file_text=file_text, hints=hints, error=error)
        if buttons:
            # Insert buttons immediately after the state body, before the stretch.
            layout = widget.layout()
            stretch = layout.takeAt(layout.count() - 1)
            box = QWidget(); bl = QVBoxLayout(box); bl.setContentsMargins(0, 0, 0, 0); bl.setSpacing(7)
            for b in buttons:
                bl.addWidget(b)
            layout.addWidget(box)
            layout.addStretch(1)
            del stretch
        return widget

    def _action_button(self, text: str, icon_name: str, role: str = "", enabled: bool = True) -> QPushButton:
        b = QPushButton(text)
        if role:
            b.setProperty("role", role)
        b.setIcon(icon(icon_name, self.theme.tokens["accent_ink"] if role == "primary" else self.theme.tokens["text2"], 16))
        b.setIconSize(QSize(16, 16))
        b.setEnabled(enabled)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        return b

    def _single_state_page(self, item: Item, busy: bool) -> QWidget:
        status = item.status or "待搜索"
        status_path = subtitle_path(item.video)
        has_sub = status_path.is_file()
        marker = chinese_video_marker(item)

        if marker:
            p = self._state_body(
                "captions", "muted", "视频自带中文字幕",
                f"已从文件名识别到 -{marker} 标记，表示视频自带中文字幕，已跳过联网搜索。可以直接使用视频现有字幕。",
                file_text=item.video.name,
            )
            return self._with_summary_if_needed(item, p, "自带中文字幕")
        if has_sub:
            p = self._state_body(
                "fileCheck", "muted", "已有同名字幕",
                "已有与当前视频主文件名严格同名的 .srt，不会重复下载或覆盖已有字幕。",
                file_text=status_path.name,
            )
            btn = self._action_button("打开所在目录", "folderOpen")
            btn.clicked.connect(self.openLocationRequested)
            p = self._append_actions(p, [btn])
            return self._with_summary_if_needed(item, p, "已有同名字幕")
        if status.startswith("已下载"):
            return self._with_summary_if_needed(item, self._state_body(
                "fileSearch", "warning", "字幕文件未找到",
                "列表记录了已下载，但当前目录没有找到同名 .srt。可以重新扫描或重新搜索这个视频。",
            ), "字幕文件未找到")
        if not item.code:
            return self._with_summary_if_needed(item, self._state_body(
                "helpCircle", "warning", "未识别番号",
                "文件名里没有可识别的番号，因此不会自动改名或联网搜索。请手动重命名后重新扫描。",
                file_text=item.video.name,
            ), "需要手动处理")
        if status == "正在搜索":
            widget = self._state_body(
                "loader", "accent", "正在搜索",
                "正在读取搜索页与候选详情。结果会在整组检查完成后出现在这里。",
            )
            bar = QProgressBar(); bar.setRange(0, 0); bar.setTextVisible(False); bar.setFixedHeight(5)
            widget.layout().insertWidget(3, bar)
            return self._with_summary_if_needed(item, widget, "正在搜索")
        if status == "待搜索":
            btn = self._action_button("搜索此视频（普通）", "search", "primary")
            btn.clicked.connect(self.searchSingleRequested)
            widget = self._state_body(
                "clock", "muted", "尚未搜索该视频的中文字幕",
                "可以直接搜索当前视频；也可以使用顶部的“批量搜索”处理一个范围。搜索会遵守已有同名 .srt、内置中文字幕标记和有效缓存。",
            )
            widget = self._append_actions(widget, [btn])
            return self._with_summary_if_needed(item, widget, "尚未搜索")
        if status == "等待搜索":
            return self._with_summary_if_needed(item, self._state_body(
                "clock", "muted", "等待搜索",
                "这个番号已在当前搜索队列中，轮到时会自动开始。",
            ), "等待搜索")
        if status == "已取消":
            btn = self._action_button("重新搜索此视频", "refresh", "primary")
            btn.clicked.connect(self.forceSearchSingleRequested)
            widget = self._state_body(
                "minusCircle", "muted", "搜索已取消",
                "上次搜索已取消，这个视频没有得到查询结论。可以重新搜索这个视频。",
            )
            widget = self._append_actions(widget, [btn])
            return self._with_summary_if_needed(item, widget, "搜索已取消")
        if status.startswith("查询失败"):
            reason = item.error or (status.split("：", 1)[1] if "：" in status else "请求没有成功完成。")
            widget = self._state_body(
                "xCircle", "error", "查询失败，可重试",
                "网络请求没有成功完成。这次失败不会写入“未找到”缓存，下次搜索会自动重试。",
                error=("失败原因：" + reason),
            )
            btn = self._action_button("强制重新搜索此视频", "refresh")
            btn.clicked.connect(self.forceSearchSingleRequested)
            widget = self._append_actions(widget, [btn])
            return self._with_summary_if_needed(item, widget, "查询失败")
        if status.startswith("下载失败"):
            reason = status.split("：", 1)[1] if "：" in status else "下载或保存没有完成。"
            widget = self._state_body(
                "xCircle", "error", "下载失败，可重试",
                "这次下载没有完成，已有同名 .srt 没有被改写。处理失败原因后可以再次重试。",
                error=("失败原因：" + reason),
            )
            btn = self._action_button("重新搜索此视频", "refresh")
            btn.clicked.connect(self.forceSearchSingleRequested)
            widget = self._append_actions(widget, [btn])
            return self._with_summary_if_needed(item, widget, "下载失败")
        if "未搜索到中文字幕" in status:
            match = re.search(r"剩余\s*(\d+)\s*天", status)
            lead = "强制刷新未成功，当前沿用有效缓存。\n" if status.startswith("强制刷新失败") else ""
            if match:
                detail = f"阴性缓存仍在有效期内（约剩余 {match.group(1)} 天）。到期后下次搜索将重新查询，不会在后台自动联网。"
                forced = item.query_mode in ("强制刷新", "缓存命中") or status.startswith("强制刷新")
            else:
                detail = "本次查询没有找到符合中文来源与番号条件的原生中文字幕。"
                forced = False
            if not match and item.query_mode != "缓存命中":
                detail += "可以稍后强制重新搜索这个视频。"
            widget = self._state_body(
                "minusCircle", "muted", "暂未找到原生中文字幕", lead + detail,
            )
            btn = self._action_button("强制重新搜索此视频", "refresh")
            btn.clicked.connect(self.forceSearchSingleRequested)
            widget = self._append_actions(widget, [btn])
            return self._with_summary_if_needed(item, widget, "未找到字幕")
        return self._with_summary_if_needed(item, self._state_body(
            "fileSearch", "muted", "暂无候选字幕", "当前没有可下载的字幕候选。可以重新搜索这个视频。",
        ), "暂无候选")

    def _append_actions(self, widget: QWidget, buttons: list[QPushButton]) -> QWidget:
        layout = widget.layout()
        # Move the trailing stretch after newly inserted buttons.
        stretch = layout.takeAt(layout.count() - 1) if layout.count() else None
        for b in buttons:
            layout.addWidget(b)
        if stretch is not None:
            layout.addStretch(1)
        return widget

    def _with_summary_if_needed(self, item: Item, page: QWidget, title: str) -> QWidget:
        """Prefix the identity/facts block to guidance states for a consistent panel."""
        wrapper = QWidget(); wrapper.setObjectName("transparentBody")
        layout = QVBoxLayout(wrapper); layout.setContentsMargins(0, 0, 0, 0); layout.setSpacing(0)
        layout.addWidget(self._summary_widget(item))
        layout.addWidget(page, 1)
        return wrapper

    def _summary_widget(self, item: Item) -> QWidget:
        t = self.theme.tokens
        widget = QWidget(); widget.setObjectName("transparentBody")
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(16, 12, 16, 10); layout.setSpacing(5)
        row = QHBoxLayout(); row.setContentsMargins(0, 0, 0, 0); row.setSpacing(6)
        code = QLabel(item.code or "未识别番号"); code.setObjectName("inspCode")
        code.setToolTip(str(item.video))
        status_text, tone, _icon_name = subtitle_display(item)
        badge = _badge(status_text, tone if tone != "muted" else "neutral")
        badge.setToolTip(subtitle_tooltip(item))
        row.addWidget(code); row.addStretch(1); row.addWidget(badge, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(row)
        file_label = QLabel("文件名"); file_label.setObjectName("inspFileLabel")
        file_name = QLabel(item.video.name); file_name.setObjectName("inspFileName"); file_name.setWordWrap(True)
        file_name.setToolTip(str(item.video)); file_name.setAccessibleName("完整文件名：" + item.video.name)
        file_name.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(file_label); layout.addWidget(file_name)
        facts = QGridLayout(); facts.setContentsMargins(0, 6, 0, 0); facts.setHorizontalSpacing(12); facts.setVerticalSpacing(5)
        query_text = query_display(item)[0]
        file_text = file_processing_display(item)[0]
        vals = (
            ("查询方式", query_text, query_tooltip(item)), ("字幕来源", "Subtitle Cat" if item.code else "—", ""),
            ("候选数量", f"{len(item.candidates)} 个", "此视频当前保留的中文字幕候选数量"),
            ("文件处理", file_text, file_processing_tooltip(item)),
        )
        for i, (k, v, tip) in enumerate(vals):
            cell = QWidget(); cl = QVBoxLayout(cell); cl.setContentsMargins(0, 0, 0, 0); cl.setSpacing(0)
            kl = QLabel(k); kl.setObjectName("inspFieldLabel")
            vl = QLabel(v); vl.setObjectName("inspFieldValue"); vl.setToolTip(tip or v)
            cl.addWidget(kl); cl.addWidget(vl)
            facts.addWidget(cell, i // 2, i % 2)
        facts.setColumnStretch(0, 1); facts.setColumnStretch(1, 1)
        layout.addLayout(facts)
        return widget

    def _build_candidates(self, item: Item, chosen: int, busy: bool) -> None:
        # summary
        self.body_layout.addWidget(self._summary_widget(item))
        # section heading
        heading = QWidget(); hv = QVBoxLayout(heading); hv.setContentsMargins(16, 3, 16, 5); hv.setSpacing(4)
        h = QHBoxLayout(); h.setContentsMargins(0, 0, 0, 0); h.setSpacing(6)
        title = QLabel("字幕候选"); title.setObjectName("inspSectionLabel")
        count = QLabel(str(len(item.candidates))); count.setProperty("badge", "neutral")
        count.setAccessibleName(f"候选数量 {len(item.candidates)}")
        only = _badge("仅中文来源", "accent")
        source_title = QLabel("Subtitle Cat"); source_title.setObjectName("inspSourceName")
        h.addWidget(title); h.addWidget(count); h.addWidget(only); h.addStretch(1); h.addWidget(source_title)
        hv.addLayout(h)
        hint_text = "只接受标记为 translated from Chinese 的候选"
        if item.query_mode == "缓存命中":
            hint_text += " · 本次结果来自有效搜索缓存"
        hint = QLabel(hint_text); hint.setObjectName("inspMuted"); hint.setWordWrap(True)
        hv.addWidget(hint)
        self.body_layout.addWidget(heading)
        self.candidate_list = QListWidget()
        self.candidate_list.setObjectName("candidateList")
        self.candidate_list.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        self.candidate_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.candidate_list.setSpacing(5)
        self.candidate_list.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        for i, candidate in enumerate(item.candidates):
            card = CandidateCard(self.theme, candidate, i, i == chosen)
            card.selected.connect(self._candidate_clicked)
            card.openRequested.connect(self.candidateOpenRequested)
            li = QListWidgetItem()
            li.setFlags(Qt.ItemFlag.ItemIsEnabled)
            self.candidate_list.addItem(li)
            self.candidate_list.setItemWidget(li, card)
            card.adjustSize()
            li.setSizeHint(card.sizeHint())
        self.body_layout.addWidget(self.candidate_list, 1)
        # fixed footer
        footer = QWidget(); footer.setObjectName("inspectorFooter")
        fl = QVBoxLayout(footer); fl.setContentsMargins(16, 9, 16, 10); fl.setSpacing(5)
        cap = QLabel("将保存为"); cap.setObjectName("inspFileLabel"); fl.addWidget(cap)
        save_name = QLabel(subtitle_path(item.video).name); save_name.setObjectName("inspSaveName"); save_name.setWordWrap(True)
        fl.addWidget(save_name)
        rule_row = QWidget(); rr = QHBoxLayout(rule_row); rr.setContentsMargins(0, 0, 0, 0); rr.setSpacing(5)
        ri = QLabel(); ri.setPixmap(pixmap("shield", self.theme.tokens["text3"], 13)); rr.addWidget(ri)
        rule = QLabel("严格同名 · 不加语言或编号后缀 · 每个视频仅一份 .srt · 不覆盖已有字幕"); rule.setObjectName("inspSaveRule"); rule.setWordWrap(True)
        rr.addWidget(rule, 1); fl.addWidget(rule_row)
        btn = QPushButton("下载当前候选字幕"); btn.setProperty("role", "primary"); btn.setIcon(icon("download", self.theme.tokens["accent_ink"], 15))
        btn.setIconSize(QSize(15, 15)); btn.setEnabled(not busy); btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.clicked.connect(self.downloadCurrentRequested)
        btn.setToolTip("下载右侧当前选中的候选；不会覆盖已有的同名字幕")
        fl.addWidget(btn)
        warnings: list[str] = []
        if item.can_rename:
            warn = QLabel("当前文件名尚未规范；下载会按当前文件名保存，建议先执行重命名。"); warn.setObjectName("inspWarning"); warn.setWordWrap(True)
            warnings.append(warn)
        if (item.normalize_status or "").startswith("冲突"):
            warn = QLabel("重命名目标冲突未解决；下载仍按当前文件名保存。"); warn.setObjectName("inspWarning"); warn.setWordWrap(True)
            warnings.append(warn)
        if (item.status or "").startswith("下载失败"):
            reason = item.status.split("：", 1)[1] if "：" in item.status else "下载没有完成。"
            hint = "" if "重新扫描" in reason else "候选仍保留，可直接重试。"
            warn = QLabel(f"上次下载失败：{reason}。{hint}"); warn.setObjectName("inspWarning"); warn.setWordWrap(True)
            warnings.append(warn)
        for warn in warnings:
            fl.addWidget(warn)
        self.body_layout.addWidget(footer)

    def _candidate_clicked(self, index: int) -> None:
        self.candidateSelected.emit(index)

    def _multi_page(self, selected: list[Item], busy: bool) -> QWidget:
        with_candidates = [i for i in selected if i.candidates and not is_downloaded(i)]
        renameable = [i for i in selected if i.can_rename]
        widget = QWidget(); widget.setObjectName("transparentBody")
        layout = QVBoxLayout(widget); layout.setContentsMargins(18, 18, 18, 18); layout.setSpacing(10)
        count = QLabel(f"已选择 {len(selected)} 个视频"); count.setObjectName("multiCount")
        layout.addWidget(count)
        body = QLabel(f"其中 {len(with_candidates)} 个有字幕候选，{len(renameable)} 个可重命名。\n批量操作只作用于你明确选中的这些视频；不会包含未显示的项目。")
        body.setObjectName("inspStateBody"); body.setWordWrap(True); layout.addWidget(body)
        summary = QLabel(f"可下载 {len(with_candidates)}    ·    可重命名 {len(renameable)}"); summary.setProperty("badge", "accent")
        summary.setAlignment(Qt.AlignmentFlag.AlignCenter); layout.addWidget(summary)
        listbox = QListWidget(); listbox.setObjectName("candidateList"); listbox.setSelectionMode(QListWidget.SelectionMode.NoSelection); listbox.setFocusPolicy(Qt.FocusPolicy.NoFocus); listbox.setSpacing(4)
        for item in selected[:100]:
            row = QWidget(); hl = QHBoxLayout(row); hl.setContentsMargins(8, 4, 8, 4); hl.setSpacing(6)
            code = QLabel(item.code or "未识别"); code.setObjectName("inspFileName")
            st_text, st_tone, _st_icon = subtitle_display(item)
            status = _badge(st_text, st_tone if st_tone != "muted" else "neutral")
            hl.addWidget(code); hl.addStretch(1); hl.addWidget(status)
            li = QListWidgetItem(); li.setFlags(Qt.ItemFlag.ItemIsEnabled)
            listbox.addItem(li); listbox.setItemWidget(li, row); row.adjustSize(); li.setSizeHint(row.sizeHint())
        listbox.setMinimumHeight(130); listbox.setMaximumHeight(300)
        layout.addWidget(listbox)
        if len(selected) > 100:
            more = QLabel(f"另有 {len(selected)-100} 个选中项未在此全部列出。"); more.setObjectName("inspMuted"); layout.addWidget(more)
        if with_candidates:
            b = self._action_button(f"下载选中视频的最佳字幕（{len(with_candidates)}）", "download", "primary", not busy)
            b.clicked.connect(self.downloadSelectedRequested); layout.addWidget(b)
        if renameable:
            b = self._action_button(f"重命名选中视频（{len(renameable)}）", "pencil", "", not busy)
            b.clicked.connect(self.renameSelectedRequested); layout.addWidget(b)
        tip = QLabel("提示：多选时右侧不固定显示某一个视频的候选。要查看单个视频的候选，请只选中一个视频。"); tip.setObjectName("inspMuted"); tip.setWordWrap(True); layout.addWidget(tip)
        layout.addStretch(1)
        return widget

    def focus_first_candidate(self) -> None:
        if not hasattr(self, "candidate_list"):
            return
        for row in range(self.candidate_list.count()):
            widget = self.candidate_list.itemWidget(self.candidate_list.item(row))
            if widget is not None and widget.radio.isChecked():
                widget.radio.setFocus(Qt.FocusReason.OtherFocusReason); return
        if self.candidate_list.count():
            widget = self.candidate_list.itemWidget(self.candidate_list.item(0))
            if widget is not None: widget.radio.setFocus(Qt.FocusReason.OtherFocusReason)
