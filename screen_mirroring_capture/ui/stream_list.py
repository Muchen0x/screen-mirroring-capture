"""Inline Media Stream List workbench (本次队列 | 捕获历史) with hover quick actions."""

from __future__ import annotations

from urllib.parse import urlsplit

from PySide6.QtCore import QEvent, QPoint, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPen
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..storage import IPC_MODE_QUEUE, IPC_MODE_REPLACE, _IPC_MODE_HINT
from .controls import CardFrame, IconButton, RoundButton, SegmentedToggle, install_overlay_scrollbar
from .theme import (
    ACCENT,
    ACCENT_SOFT,
    BG_CARD,
    BG_SUBTLE,
    BORDER_COLOR,
    DIVIDER_COLOR,
    ERROR,
    RADIUS_SM,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    ui_font,
    wrap_url_lines,
)


def _shorten_url(url: str, max_len: int = 54) -> str:
    if not url:
        return ""
    try:
        sp = urlsplit(url)
        host = sp.netloc or ""
        path = sp.path or ""
        compact = f"{host}{path}" if host else url
    except Exception:
        compact = url
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 18] + "…" + compact[-16:]


def _item_uid(item: dict, *, is_history: bool, fallback_idx: int = 0) -> str:
    """Return a stable unique row identifier so duplicate URLs can be distinguished."""
    raw_uid = item.get("uid")
    if raw_uid is not None and str(raw_uid) != "":
        return str(raw_uid)
    if is_history and item.get("id") is not None:
        return f"hist:{item['id']}"
    return f"row:{fallback_idx}:{item.get('url', '')}"


class _StreamRow(QWidget):
    """Compact stream item row with left accent bar and hover-revealed action icons."""

    selected = Signal(dict)
    playRequested = Signal(dict)
    copyRequested = Signal(dict)
    recordRequested = Signal(dict)
    remarkRequested = Signal(dict)
    addToQueueRequested = Signal(dict)
    deleteRequested = Signal(dict)
    contextMenuRequested = Signal(dict, QPoint)

    def __init__(
        self,
        item: dict,
        *,
        uid: str,
        is_history: bool,
        is_selected: bool = False,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._item = item
        self._uid = uid
        self._is_history = is_history
        self._selected = is_selected
        self._hovered = False
        self.setFixedHeight(50)
        self.setCursor(Qt.PointingHandCursor)
        self.setAttribute(Qt.WA_Hover, True)

        url = item.get("url", "")
        remark = (item.get("remark") or "").strip()
        self._has_remark = bool(remark)
        time_str = (item.get("time") or "").strip()
        dur = (item.get("duration") or "").strip()
        res = (item.get("resolution") or "").strip()
        recorded = bool(item.get("recorded", False))

        tip_lines = [wrap_url_lines(url)]
        if remark:
            tip_lines.insert(0, f"备注：{remark}")
        if time_str:
            tip_lines.append(f"时间：{time_str}")
        self.setToolTip("\n".join(tip_lines))

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 6, 8, 6)
        lay.setSpacing(6)

        # Left text column (2 compact lines)
        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(1)

        title_text = remark if remark else _shorten_url(url, 52)
        self._lbl_top = QLabel(title_text, self)
        self._lbl_top.setFont(ui_font(9.0, bold=bool(remark or is_selected)))
        self._lbl_top.setStyleSheet(f"color: {ACCENT if is_selected else TEXT_PRIMARY}; background: transparent;")
        self._lbl_top.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        text_col.addWidget(self._lbl_top)

        meta_parts: list[str] = []
        if time_str:
            meta_parts.append(time_str)
        if res:
            meta_parts.append(res)
        if dur and dur != "未知":
            meta_parts.append(dur)
        if recorded:
            meta_parts.append("已录制")
        if remark:
            meta_parts.append(_shorten_url(url, 38))
        lbl_sub = QLabel(" · ".join(meta_parts) if meta_parts else url[:48], self)
        lbl_sub.setFont(ui_font(8.0))
        lbl_sub.setStyleSheet("color: #78808C; background: transparent;")
        lbl_sub.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        text_col.addWidget(lbl_sub)

        lay.addLayout(text_col, 1)

        # Hover action buttons (hidden until hover)
        self._actions_box = QWidget(self)
        self._actions_box.setObjectName("RowActions")
        self._actions_box.setStyleSheet("QWidget#RowActions { background: transparent; }")
        act_lay = QHBoxLayout(self._actions_box)
        act_lay.setContentsMargins(0, 0, 0, 0)
        act_lay.setSpacing(3)

        btn_play = IconButton("play", size=28, icon_size=16, color=ACCENT, hover_color=ACCENT, parent=self._actions_box)
        btn_play.setToolTip("立即播放")
        btn_play.clicked.connect(lambda: self.playRequested.emit(self._item))
        act_lay.addWidget(btn_play)

        btn_copy = IconButton("copy", size=28, icon_size=16, parent=self._actions_box)
        btn_copy.setToolTip("复制链接")
        btn_copy.clicked.connect(lambda: self.copyRequested.emit(self._item))
        act_lay.addWidget(btn_copy)

        btn_rec = IconButton("record", size=28, icon_size=16, color=ERROR, hover_color=ERROR, parent=self._actions_box)
        btn_rec.setToolTip("录制此流")
        btn_rec.clicked.connect(lambda: self.recordRequested.emit(self._item))
        act_lay.addWidget(btn_rec)

        btn_rem = IconButton("edit", size=28, icon_size=16, parent=self._actions_box)
        btn_rem.setToolTip("修改备注")
        btn_rem.clicked.connect(lambda: self.remarkRequested.emit(self._item))
        act_lay.addWidget(btn_rem)

        if is_history:
            btn_add = IconButton("plus", size=28, icon_size=16, parent=self._actions_box)
            btn_add.setToolTip("加入本次队列")
            btn_add.clicked.connect(lambda: self.addToQueueRequested.emit(self._item))
            act_lay.addWidget(btn_add)

        btn_del = IconButton("trash", size=28, icon_size=16, hover_color=ERROR, parent=self._actions_box)
        btn_del.setToolTip("删除")
        btn_del.clicked.connect(lambda: self.deleteRequested.emit(self._item))
        act_lay.addWidget(btn_del)

        self._actions_box.setVisible(False)
        lay.addWidget(self._actions_box)

    @property
    def uid(self) -> str:
        return self._uid

    @property
    def item_url(self) -> str:
        return self._item.get("url", "")

    def set_selected(self, selected: bool) -> None:
        if self._selected == selected:
            return
        self._selected = selected
        self._lbl_top.setFont(ui_font(9.0, bold=bool(self._has_remark or selected)))
        self._lbl_top.setStyleSheet(f"color: {ACCENT if selected else TEXT_PRIMARY}; background: transparent;")
        self.update()

    def enterEvent(self, event: QEvent) -> None:
        self._hovered = True
        self._actions_box.setVisible(True)
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self._hovered = False
        self._actions_box.setVisible(False)
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            self.selected.emit(self._item)
            event.accept()
            return
        if event.button() == Qt.RightButton:
            self.selected.emit(self._item)
            self.contextMenuRequested.emit(self._item, event.globalPosition().toPoint())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            self.playRequested.emit(self._item)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        if self._selected:
            bg = QColor("#DFEEFC" if self._hovered else ACCENT_SOFT)
            border = QColor("#7FB5EA" if self._hovered else "#9EC5EE")
            p.setPen(QPen(border, 1.0))
            p.setBrush(bg)
            p.drawRoundedRect(rect, RADIUS_SM, RADIUS_SM)
            # Crisp left accent indicator
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(ACCENT))
            p.drawRoundedRect(QRectF(4.0, 9.0, 3.0, self.height() - 18.0), 1.5, 1.5)
        elif self._hovered:
            p.setPen(QPen(QColor("#C8D6E8"), 1.0))
            p.setBrush(QColor("#F1F5FA"))
            p.drawRoundedRect(rect, RADIUS_SM, RADIUS_SM)
        else:
            p.setPen(QPen(QColor("#E5E9F0"), 1.0))
            p.setBrush(QColor("#F8F9FB"))
            p.drawRoundedRect(rect, RADIUS_SM, RADIUS_SM)


class StreamListPanel(CardFrame):
    """Inline stream list card switching seamlessly between 本次队列 and 捕获历史."""

    itemSelected = Signal(dict, bool)       # (item, is_history)
    playItem = Signal(dict)
    playItemWithPlayer = Signal(str, dict)  # (player_name, item)
    copyItem = Signal(dict)
    recordItem = Signal(dict)
    remarkItem = Signal(dict, bool)         # (item, is_history)
    addToQueue = Signal(dict)
    deleteItem = Signal(dict, bool)         # (item, is_history)
    dedupeQueueRequested = Signal()
    toggleAutoDedupeRequested = Signal()
    toggleIpcModeRequested = Signal()
    clearRequested = Signal(bool)           # is_history

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._tab = "queue"  # "queue" | "history"
        self._queue_items: list[dict] = []
        self._history_items: list[dict] = []
        self._selected_url: str = ""
        self._selected_uid: str = ""
        self._row_widgets: list[_StreamRow] = []
        self._player_names: list[str] = []
        self._ipc_mode: str = IPC_MODE_QUEUE
        self._auto_dedupe: bool = False
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(150)
        self._search_timer.timeout.connect(self._rebuild_rows)

        root = QVBoxLayout(self)
        root.setContentsMargins(1, 8, 1, 6)
        root.setSpacing(8)

        # Toolbar row
        bar = QHBoxLayout()
        bar.setContentsMargins(8, 0, 8, 0)
        bar.setSpacing(6)

        self._tabs = SegmentedToggle([("queue", "本次队列 (0)"), ("history", "捕获历史 (0)")], height=26, parent=self)
        self._tabs.changed.connect(self._on_tab_changed)
        bar.addWidget(self._tabs)

        bar.addStretch(1)

        # Queue-only controls
        self._btn_ipc = RoundButton("排队", variant="subtle", height=26, parent=self)
        self._btn_ipc.setToolTip(_IPC_MODE_HINT)
        self._btn_ipc.clicked.connect(self.toggleIpcModeRequested.emit)
        bar.addWidget(self._btn_ipc)

        self._btn_dedupe = RoundButton("去重", variant="subtle", height=26, parent=self)
        self._btn_dedupe.clicked.connect(self.dedupeQueueRequested.emit)
        self._btn_dedupe.rightClicked.connect(self.toggleAutoDedupeRequested.emit)
        self._sync_dedupe_button()
        bar.addWidget(self._btn_dedupe)

        # History-only search
        self._search = QLineEdit(self)
        self._search.setPlaceholderText("搜索备注或链接…")
        self._search.setFixedHeight(26)
        self._search.setMaximumWidth(160)
        self._search.setClearButtonEnabled(True)
        self._search.textChanged.connect(self._on_search_text_changed)
        self._search.setVisible(False)
        bar.addWidget(self._search)

        self._btn_clear = RoundButton("清空", variant="subtle", height=26, parent=self)
        self._btn_clear.setToolTip("清空当前列表")
        self._btn_clear.clicked.connect(lambda: self.clearRequested.emit(self._tab == "history"))
        bar.addWidget(self._btn_clear)

        root.addLayout(bar)

        # Subtle hairline divider
        sep_row = QHBoxLayout()
        sep_row.setContentsMargins(8, 0, 8, 0)
        sep = QWidget(self)
        sep.setObjectName("ListDivider")
        sep.setFixedHeight(1)
        sep.setStyleSheet(f"QWidget#ListDivider {{ background-color: {DIVIDER_COLOR}; }}")
        sep_row.addWidget(sep)
        root.addLayout(sep_row)

        # Scrollable rows container (scrollbar sits flush in right card padding)
        self._scroll = QScrollArea(self)
        self._scroll.setObjectName("StreamScroll")
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QScrollArea.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setStyleSheet("QScrollArea#StreamScroll { background: transparent; border: none; }")
        self._scroll.viewport().setObjectName("StreamViewport")
        self._scroll.viewport().setStyleSheet("QWidget#StreamViewport { background: transparent; }")

        self._rows_host = QWidget()
        self._rows_host.setObjectName("StreamRowsHost")
        self._rows_host.setStyleSheet("QWidget#StreamRowsHost { background: transparent; }")
        self._rows_lay = QVBoxLayout(self._rows_host)
        self._rows_lay.setContentsMargins(6, 4, 6, 4)
        self._rows_lay.setSpacing(5)
        self._rows_lay.addStretch(1)
        self._scroll.setWidget(self._rows_host)
        self._vbar_overlay = install_overlay_scrollbar(self._scroll)
        root.addWidget(self._scroll, 1)

        self._rebuild_rows()

    def content_minimum_size(self) -> QSize:
        """Return exact minimum size that keeps toolbar controls and at least one row uncrushed."""
        tabs_w = self._tabs.sizeHint().width()
        ipc_w = self._btn_ipc.sizeHint().width()
        dedupe_w = self._btn_dedupe.sizeHint().width()
        clear_w = self._btn_clear.sizeHint().width()
        queue_right_w = ipc_w + dedupe_w + clear_w + 12  # 2 * 6px spacing
        hist_right_w = 76 + clear_w + 6  # usable search box + clear button
        # 16px bar margins + 2px card border + 8px gap between tabs and right controls
        min_w = tabs_w + max(queue_right_w, hist_right_w) + 26
        # 26px toolbar + margins/divider/spacing (31px) + 1 visible row (58px)
        min_h = 115
        return QSize(max(260, min_w), min_h)

    def _sync_dedupe_button(self) -> None:
        self._btn_dedupe.set_dot_color(ACCENT if self._auto_dedupe else None)
        state_hint = "关闭自动去重（当前已开启）" if self._auto_dedupe else "开启自动去重（当前已关闭）"
        self._btn_dedupe.setToolTip(f"左键：立即移除本次队列中的重复链接\n右键：{state_hint}")

    def set_data(
        self,
        *,
        queue_items: list[dict],
        history_items: list[dict],
        selected_url: str,
        player_names: list[str],
        ipc_mode: str,
        selected_uid: str = "",
        auto_dedupe: bool = False,
    ) -> None:
        self._queue_items = list(queue_items)
        self._history_items = list(history_items)
        self._selected_url = selected_url
        self._selected_uid = selected_uid
        self._player_names = list(player_names)
        self._ipc_mode = ipc_mode
        self._auto_dedupe = bool(auto_dedupe)
        self._tabs.set_label("queue", f"本次队列 ({len(self._queue_items)})")
        self._tabs.set_label("history", f"捕获历史 ({len(self._history_items)})")
        self._btn_ipc.setText("IPC:排队" if ipc_mode == IPC_MODE_QUEUE else "IPC:替换")
        self._sync_dedupe_button()
        self._rebuild_rows()

    def set_selected_url(self, url: str, *, uid: str = "") -> None:
        """Update selected row highlight in place without rebuilding row widgets."""
        if self._selected_url == url and self._selected_uid == uid:
            return
        self._selected_url = url
        self._selected_uid = uid
        for row in self._row_widgets:
            is_sel = self._is_row_selected(row.uid, row.item_url)
            row.set_selected(is_sel)

    def _is_row_selected(self, uid: str, url: str) -> bool:
        if self._selected_uid:
            return uid == self._selected_uid
        return bool(self._selected_url and url == self._selected_url)

    def _on_search_text_changed(self, _text: str) -> None:
        self._search_timer.start()

    def _on_tab_changed(self, key: str) -> None:
        self._tab = key
        is_hist = key == "history"
        self._btn_ipc.setVisible(not is_hist)
        self._btn_dedupe.setVisible(not is_hist)
        self._search.setVisible(is_hist)
        self._search_timer.stop()
        self._rebuild_rows()

    def _rebuild_rows(self) -> None:
        self._row_widgets.clear()
        while self._rows_lay.count():
            child = self._rows_lay.takeAt(0)
            w = child.widget()
            if w is not None:
                w.deleteLater()

        is_hist = self._tab == "history"
        items = list(reversed(self._history_items)) if is_hist else list(self._queue_items)

        if is_hist:
            kw = self._search.text().strip().lower()
            if kw:
                items = [
                    it for it in items
                    if kw in (it.get("url") or "").lower() or kw in (it.get("remark") or "").lower()
                ]

        if not items:
            empty = QLabel(
                "暂无匹配的捕获历史" if (is_hist and self._search.text().strip())
                else ("暂无历史记录，捕获到流后会自动保存在这里" if is_hist
                      else "本次队列为空 · 点击左上角 ▶ 开始监听，在手机上投屏即可捕获"),
                self._rows_host,
            )
            empty.setAlignment(Qt.AlignCenter)
            empty.setStyleSheet(f"color: {TEXT_MUTED}; background: transparent; padding: 28px 12px;")
            self._rows_lay.addWidget(empty)
            self._rows_lay.addStretch(1)
            return

        # Cap rendered history rows to 150 for snappy scrolling (search filters full history)
        for idx, it in enumerate(items[:150]):
            uid = _item_uid(it, is_history=is_hist, fallback_idx=idx)
            row = _StreamRow(
                it,
                uid=uid,
                is_history=is_hist,
                is_selected=self._is_row_selected(uid, it.get("url", "")),
                parent=self._rows_host,
            )
            row.selected.connect(lambda d, h=is_hist: self.itemSelected.emit(d, h))
            row.playRequested.connect(self.playItem.emit)
            row.copyRequested.connect(self.copyItem.emit)
            row.recordRequested.connect(self.recordItem.emit)
            row.remarkRequested.connect(lambda d, h=is_hist: self.remarkItem.emit(d, h))
            row.addToQueueRequested.connect(self.addToQueue.emit)
            row.deleteRequested.connect(lambda d, h=is_hist: self.deleteItem.emit(d, h))
            row.contextMenuRequested.connect(lambda d, pos, h=is_hist: self._show_context_menu(d, pos, h))
            self._rows_lay.addWidget(row)
            self._row_widgets.append(row)

        self._rows_lay.addStretch(1)

    def _show_context_menu(self, item: dict, pos: QPoint, is_history: bool) -> None:
        menu = QMenu(self)
        menu.addAction("复制 URL", lambda: self.copyItem.emit(item))
        menu.addAction("修改备注", lambda: self.remarkItem.emit(item, is_history))
        menu.addAction("录制此流", lambda: self.recordItem.emit(item))
        if is_history:
            menu.addAction("加入本次队列", lambda: self.addToQueue.emit(item))
        if self._player_names:
            sub = menu.addMenu("使用播放器播放")
            for name in self._player_names:
                sub.addAction(name, lambda n=name: self.playItemWithPlayer.emit(n, item))
        menu.addSeparator()
        menu.addAction("删除", lambda: self.deleteItem.emit(item, is_history))
        menu.exec(pos)
