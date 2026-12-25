"""Virtualized Media Stream List workbench (本次队列 | 捕获历史) with hover quick actions."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

from PySide6.QtCore import (
    QAbstractListModel,
    QEvent,
    QModelIndex,
    QPoint,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QColor, QCursor, QFontMetrics, QMouseEvent, QPainter, QPen, QWheelEvent
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QStackedWidget,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from ..storage import IPC_MODE_QUEUE, _IPC_MODE_HINT
from .controls import CardFrame, RoundButton, SegmentedToggle, install_overlay_scrollbar
from .theme import (
    ACCENT,
    ACCENT_SOFT,
    DIVIDER_COLOR,
    ERROR,
    RADIUS,
    RADIUS_SM,
    TEXT_BUTTON,
    TEXT_MUTED,
    TEXT_PRIMARY,
    draw_vector_icon,
    ui_font,
    wrap_url_lines,
)

# Model roles
ITEM_ROLE = Qt.UserRole + 1
UID_ROLE = Qt.UserRole + 2
IS_HISTORY_ROLE = Qt.UserRole + 3
SELECTED_ROLE = Qt.UserRole + 4
DISPLAY_TITLE_ROLE = Qt.UserRole + 5
DISPLAY_SUB_ROLE = Qt.UserRole + 6
HAS_REMARK_ROLE = Qt.UserRole + 7

# Row geometry constants (matching original 50px card + 5px vertical spacing)
ROW_CARD_HEIGHT = 50
ROW_ITEM_HEIGHT = 55
ROW_H_INSET = 6
ROW_TOP_PAD = 2
ACTION_BTN_SIZE = 28
ACTION_ICON_SIZE = 16
ACTION_BTN_GAP = 3
ACTION_RIGHT_PAD = 8


@dataclass(frozen=True)
class _ActionSpec:
    key: str
    glyph: str
    tooltip: str
    color: str
    hover_color: str


_QUEUE_ACTIONS: tuple[_ActionSpec, ...] = (
    _ActionSpec("play", "play", "立即播放", ACCENT, ACCENT),
    _ActionSpec("copy", "copy", "复制链接", TEXT_BUTTON, TEXT_PRIMARY),
    _ActionSpec("record", "record", "录制此流", ERROR, ERROR),
    _ActionSpec("remark", "edit", "修改备注", TEXT_BUTTON, TEXT_PRIMARY),
    _ActionSpec("delete", "trash", "删除", TEXT_BUTTON, ERROR),
)

_HISTORY_ACTIONS: tuple[_ActionSpec, ...] = (
    _ActionSpec("play", "play", "立即播放", ACCENT, ACCENT),
    _ActionSpec("copy", "copy", "复制链接", TEXT_BUTTON, TEXT_PRIMARY),
    _ActionSpec("record", "record", "录制此流", ERROR, ERROR),
    _ActionSpec("remark", "edit", "修改备注", TEXT_BUTTON, TEXT_PRIMARY),
    _ActionSpec("add_to_queue", "plus", "加入本次队列", TEXT_BUTTON, TEXT_PRIMARY),
    _ActionSpec("delete", "trash", "删除", TEXT_BUTTON, ERROR),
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


def format_item_tooltip(item: dict) -> str:
    """Format multi-line tooltip with remark, wrapped URL, and timestamp."""
    url = item.get("url", "")
    remark = (item.get("remark") or "").strip()
    time_str = (item.get("time") or "").strip()
    tip_lines = [wrap_url_lines(url)]
    if remark:
        tip_lines.insert(0, f"备注：{remark}")
    if time_str:
        tip_lines.append(f"时间：{time_str}")
    return "\n".join(tip_lines)


def _format_row_display(item: dict) -> tuple[str, str, bool]:
    """Compute (title_text, sub_text, has_remark) lazily for visible rows."""
    url = item.get("url", "")
    remark = (item.get("remark") or "").strip()
    has_remark = bool(remark)
    time_str = (item.get("time") or "").strip()
    dur = (item.get("duration") or "").strip()
    res = (item.get("resolution") or "").strip()
    recorded = bool(item.get("recorded", False))

    title_text = remark if remark else _shorten_url(url, 52)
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
    sub_text = " · ".join(meta_parts) if meta_parts else url[:48]
    return title_text, sub_text, has_remark


class _StreamListModel(QAbstractListModel):
    """Lightweight virtualized list model with lazy per-row display/tooltip caches."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._items: list[dict] = []
        self._is_history: bool = False
        self._selected_url: str = ""
        self._selected_uid: str = ""
        self._display_cache: dict[int, tuple[str, str, bool]] = {}
        self._tooltip_cache: dict[int, str] = {}

    @property
    def is_history(self) -> bool:
        return self._is_history

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._items)

    def item_at(self, row: int) -> dict | None:
        if 0 <= row < len(self._items):
            return self._items[row]
        return None

    def uid_at(self, row: int) -> str:
        item = self.item_at(row)
        if item is None:
            return ""
        return _item_uid(item, is_history=self._is_history, fallback_idx=row)

    def is_row_selected(self, row: int) -> bool:
        item = self.item_at(row)
        if item is None:
            return False
        if self._selected_uid:
            return _item_uid(item, is_history=self._is_history, fallback_idx=row) == self._selected_uid
        return bool(self._selected_url and item.get("url", "") == self._selected_url)

    def set_items(
        self,
        items: list[dict],
        *,
        is_history: bool,
        selected_url: str,
        selected_uid: str,
    ) -> None:
        self.beginResetModel()
        self._items = items
        self._is_history = is_history
        self._selected_url = selected_url
        self._selected_uid = selected_uid
        self._display_cache.clear()
        self._tooltip_cache.clear()
        self.endResetModel()

    def set_selected(self, url: str, uid: str = "") -> None:
        if self._selected_url == url and self._selected_uid == uid:
            return
        self._selected_url = url
        self._selected_uid = uid
        count = len(self._items)
        if count > 0:
            self.dataChanged.emit(self.index(0), self.index(count - 1), [SELECTED_ROLE])

    def _get_display(self, row: int) -> tuple[str, str, bool]:
        cached = self._display_cache.get(row)
        if cached is not None:
            return cached
        meta = _format_row_display(self._items[row])
        self._display_cache[row] = meta
        return meta

    def _get_tooltip(self, row: int) -> str:
        cached = self._tooltip_cache.get(row)
        if cached is not None:
            return cached
        tip = format_item_tooltip(self._items[row])
        self._tooltip_cache[row] = tip
        return tip

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid():
            return None
        row = index.row()
        if not (0 <= row < len(self._items)):
            return None
        if role == ITEM_ROLE:
            return self._items[row]
        if role == UID_ROLE:
            return self.uid_at(row)
        if role == IS_HISTORY_ROLE:
            return self._is_history
        if role == SELECTED_ROLE:
            return self.is_row_selected(row)
        if role in (Qt.DisplayRole, DISPLAY_TITLE_ROLE):
            return self._get_display(row)[0]
        if role == DISPLAY_SUB_ROLE:
            return self._get_display(row)[1]
        if role == HAS_REMARK_ROLE:
            return self._get_display(row)[2]
        if role == Qt.ToolTipRole:
            return self._get_tooltip(row)
        return None


class _StreamItemDelegate(QStyledItemDelegate):
    """Custom virtualized row painter with hover-revealed vector action buttons."""

    def __init__(self, view: _StreamListView):
        super().__init__(view)
        self._view = view
        self._font_title = ui_font(9.0, bold=False)
        self._font_title_bold = ui_font(9.0, bold=True)
        self._font_sub = ui_font(8.0)

        # Pre-allocated colors & pens to avoid per-paint allocations
        self._col_accent = QColor(ACCENT)
        self._col_text_primary = QColor(TEXT_PRIMARY)
        self._col_text_sub = QColor("#78808C")
        self._col_sel_bg = QColor(ACCENT_SOFT)
        self._col_sel_hover_bg = QColor("#DFEEFC")
        self._col_sel_border = QColor("#9EC5EE")
        self._col_sel_hover_border = QColor("#7FB5EA")
        self._col_hover_bg = QColor("#F1F5FA")
        self._col_hover_border = QColor("#C8D6E8")
        self._col_idle_bg = QColor("#F8F9FB")
        self._col_idle_border = QColor("#E5E9F0")
        self._col_btn_hover_bg = QColor(0, 0, 0, 14)
        self._col_btn_press_bg = QColor(0, 0, 0, 26)
        self._action_colors: dict[str, tuple[QColor, QColor]] = {
            spec.key: (QColor(spec.color), QColor(spec.hover_color))
            for spec in (*_QUEUE_ACTIONS, *_HISTORY_ACTIONS)
        }

    @staticmethod
    def card_rect(item_rect: QRect) -> QRect:
        return QRect(
            item_rect.left() + ROW_H_INSET,
            item_rect.top() + ROW_TOP_PAD,
            max(0, item_rect.width() - ROW_H_INSET * 2),
            ROW_CARD_HEIGHT,
        )

    @classmethod
    def action_rects(cls, item_rect: QRect, is_history: bool) -> list[tuple[_ActionSpec, QRect]]:
        specs = _HISTORY_ACTIONS if is_history else _QUEUE_ACTIONS
        card = cls.card_rect(item_rect)
        y = card.top() + (card.height() - ACTION_BTN_SIZE) // 2
        right = card.right() - ACTION_RIGHT_PAD
        rects: list[tuple[_ActionSpec, QRect]] = []
        for spec in reversed(specs):
            x = right - ACTION_BTN_SIZE + 1
            rects.append((spec, QRect(x, y, ACTION_BTN_SIZE, ACTION_BTN_SIZE)))
            right = x - ACTION_BTN_GAP - 1
        rects.reverse()
        return rects

    def hit_action(self, item_rect: QRect, pos: QPoint, is_history: bool) -> _ActionSpec | None:
        for spec, rect in self.action_rects(item_rect, is_history):
            if rect.contains(pos):
                return spec
        return None

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        return QSize(max(100, option.rect.width()), ROW_ITEM_HEIGHT)

    def helpEvent(self, event, view, option: QStyleOptionViewItem, index: QModelIndex) -> bool:
        if event is not None and event.type() == QEvent.ToolTip and index.isValid():
            is_history = bool(index.data(IS_HISTORY_ROLE))
            if index.row() == self._view.hover_row:
                spec = self.hit_action(option.rect, event.pos(), is_history)
                if spec is not None:
                    QToolTip.showText(event.globalPos(), spec.tooltip, view, option.rect)
                    return True
            tip = index.data(Qt.ToolTipRole)
            if tip:
                QToolTip.showText(event.globalPos(), str(tip), view, option.rect)
                return True
        return super().helpEvent(event, view, option, index)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        if not index.isValid():
            return
        row = index.row()
        is_selected = bool(index.data(SELECTED_ROLE))
        is_hovered = row == self._view.hover_row
        is_history = bool(index.data(IS_HISTORY_ROLE))
        title_text = index.data(DISPLAY_TITLE_ROLE) or ""
        sub_text = index.data(DISPLAY_SUB_ROLE) or ""
        has_remark = bool(index.data(HAS_REMARK_ROLE))

        card = self.card_rect(option.rect)
        if card.width() <= 4 or card.height() <= 4:
            return

        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)

        # Card background & border
        card_f = QRectF(card.left() + 0.5, card.top() + 0.5, card.width() - 1.0, card.height() - 1.0)
        if is_selected:
            bg = self._col_sel_hover_bg if is_hovered else self._col_sel_bg
            border = self._col_sel_hover_border if is_hovered else self._col_sel_border
            painter.setPen(QPen(border, 1.0))
            painter.setBrush(bg)
            painter.drawRoundedRect(card_f, RADIUS_SM, RADIUS_SM)
            # Crisp left accent indicator
            painter.setPen(Qt.NoPen)
            painter.setBrush(self._col_accent)
            painter.drawRoundedRect(
                QRectF(card.left() + 4.0, card.top() + 9.0, 3.0, card.height() - 18.0),
                1.5,
                1.5,
            )
        elif is_hovered:
            painter.setPen(QPen(self._col_hover_border, 1.0))
            painter.setBrush(self._col_hover_bg)
            painter.drawRoundedRect(card_f, RADIUS_SM, RADIUS_SM)
        else:
            painter.setPen(QPen(self._col_idle_border, 1.0))
            painter.setBrush(self._col_idle_bg)
            painter.drawRoundedRect(card_f, RADIUS_SM, RADIUS_SM)

        # Hover action buttons
        text_right = card.right() - 8
        if is_hovered:
            actions = self.action_rects(option.rect, is_history)
            if actions:
                text_right = min(text_right, actions[0][1].left() - 6)
            hover_act = self._view.hover_action
            press_act = self._view.pressed_action if self._view.pressed_row == row else ""
            for spec, btn_rect in actions:
                btn_hovered = hover_act == spec.key
                btn_pressed = press_act == spec.key
                if btn_hovered or btn_pressed:
                    painter.setPen(Qt.NoPen)
                    painter.setBrush(self._col_btn_press_bg if btn_pressed else self._col_btn_hover_bg)
                    painter.drawRoundedRect(
                        QRectF(btn_rect.left() + 1.0, btn_rect.top() + 1.0, btn_rect.width() - 2.0, btn_rect.height() - 2.0),
                        RADIUS - 2,
                        RADIUS - 2,
                    )
                base_col, hov_col = self._action_colors[spec.key]
                fg = hov_col if (btn_hovered or btn_pressed) else base_col
                s = float(ACTION_ICON_SIZE)
                icon_box = QRectF(
                    btn_rect.left() + (btn_rect.width() - s) / 2.0,
                    btn_rect.top() + (btn_rect.height() - s) / 2.0 + (0.5 if btn_pressed else 0.0),
                    s,
                    s,
                )
                draw_vector_icon(painter, spec.glyph, icon_box, fg, pen_width=1.45)

        # Two-line text column
        text_left = card.left() + 12
        text_w = max(0, text_right - text_left)
        if text_w > 4:
            title_font = self._font_title_bold if (has_remark or is_selected) else self._font_title
            painter.setFont(title_font)
            painter.setPen(self._col_accent if is_selected else self._col_text_primary)
            fm_title = QFontMetrics(title_font)
            elided_title = fm_title.elidedText(title_text, Qt.ElideRight, text_w)
            title_rect = QRect(text_left, card.top() + 6, text_w, 20)
            painter.drawText(title_rect, Qt.AlignVCenter | Qt.AlignLeft | Qt.TextSingleLine, elided_title)

            painter.setFont(self._font_sub)
            painter.setPen(self._col_text_sub)
            fm_sub = QFontMetrics(self._font_sub)
            elided_sub = fm_sub.elidedText(sub_text, Qt.ElideRight, text_w)
            sub_rect = QRect(text_left, card.top() + 26, text_w, 18)
            painter.drawText(sub_rect, Qt.AlignVCenter | Qt.AlignLeft | Qt.TextSingleLine, elided_sub)

        painter.restore()


class _StreamListView(QListView):
    """Virtualized QListView handling hover action hit-testing, clicks, and context menu."""

    rowClicked = Signal(int)
    rowDoubleClicked = Signal(int)
    actionTriggered = Signal(int, str)
    rowContextMenuRequested = Signal(int, QPoint)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._hover_row: int = -1
        self._hover_action: str = ""
        self._pressed_row: int = -1
        self._pressed_action: str = ""

        self.setObjectName("StreamListView")
        self.setUniformItemSizes(True)
        self.setFrameShape(QListView.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QListView.ScrollPerPixel)
        self.setSelectionMode(QListView.NoSelection)
        self.setFocusPolicy(Qt.NoFocus)
        self.setMouseTracking(True)
        self.setSpacing(0)
        self.setViewportMargins(0, 2, 0, 2)
        self.setStyleSheet("QListView#StreamListView { background: transparent; border: none; outline: none; }")
        self.viewport().setObjectName("StreamViewport")
        self.viewport().setStyleSheet("QWidget#StreamViewport { background: transparent; }")
        self.viewport().setMouseTracking(True)
        self.viewport().setAttribute(Qt.WA_Hover, True)

        self._delegate = _StreamItemDelegate(self)
        self.setItemDelegate(self._delegate)

    @property
    def hover_row(self) -> int:
        return self._hover_row

    @property
    def hover_action(self) -> str:
        return self._hover_action

    @property
    def pressed_row(self) -> int:
        return self._pressed_row

    @property
    def pressed_action(self) -> str:
        return self._pressed_action

    def clear_hover_state(self) -> None:
        old_row = self._hover_row
        self._hover_row = -1
        self._hover_action = ""
        self._pressed_row = -1
        self._pressed_action = ""
        if old_row >= 0:
            self._repaint_row(old_row)

    def _repaint_row(self, row: int) -> None:
        model = self.model()
        if model is None or row < 0 or row >= model.rowCount():
            return
        rect = self.visualRect(model.index(row, 0))
        if rect.isValid():
            self.viewport().update(rect)

    def _update_hover_at(self, pos: QPoint) -> None:
        idx = self.indexAt(pos)
        new_row = idx.row() if idx.isValid() else -1
        new_action = ""
        if idx.isValid():
            is_hist = bool(idx.data(IS_HISTORY_ROLE))
            spec = self._delegate.hit_action(self.visualRect(idx), pos, is_hist)
            if spec is not None:
                new_action = spec.key

        if new_row == self._hover_row and new_action == self._hover_action:
            return

        old_row = self._hover_row
        old_action = self._hover_action
        self._hover_row = new_row
        self._hover_action = new_action

        if old_action != new_action:
            QToolTip.hideText()

        self.viewport().setCursor(Qt.PointingHandCursor if new_row >= 0 else Qt.ArrowCursor)

        if old_row >= 0 and old_row != new_row:
            self._repaint_row(old_row)
        if new_row >= 0:
            self._repaint_row(new_row)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        self._update_hover_at(event.position().toPoint())
        super().mouseMoveEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self.clear_hover_state()
        self.viewport().setCursor(Qt.ArrowCursor)
        super().leaveEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        super().wheelEvent(event)
        pos = self.viewport().mapFromGlobal(QCursor.pos())
        if self.viewport().rect().contains(pos):
            self._update_hover_at(pos)
        else:
            self.clear_hover_state()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        pos = event.position().toPoint()
        idx = self.indexAt(pos)
        if not idx.isValid():
            super().mousePressEvent(event)
            return

        row = idx.row()
        is_hist = bool(idx.data(IS_HISTORY_ROLE))

        if event.button() == Qt.LeftButton:
            # Ensure hover is synchronized even on programmatic/touch clicks
            if self._hover_row != row:
                self._update_hover_at(pos)
            spec = self._delegate.hit_action(self.visualRect(idx), pos, is_hist)
            if spec is not None:
                self._pressed_row = row
                self._pressed_action = spec.key
                self._repaint_row(row)
                event.accept()
                return
            self.rowClicked.emit(row)
            event.accept()
            return

        if event.button() == Qt.RightButton:
            self.rowClicked.emit(row)
            self.rowContextMenuRequested.emit(row, event.globalPosition().toPoint())
            event.accept()
            return

        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton and self._pressed_row >= 0 and self._pressed_action:
            pressed_row = self._pressed_row
            pressed_action = self._pressed_action
            self._pressed_row = -1
            self._pressed_action = ""
            self._repaint_row(pressed_row)

            pos = event.position().toPoint()
            idx = self.indexAt(pos)
            if idx.isValid() and idx.row() == pressed_row:
                is_hist = bool(idx.data(IS_HISTORY_ROLE))
                spec = self._delegate.hit_action(self.visualRect(idx), pos, is_hist)
                if spec is not None and spec.key == pressed_action:
                    self.actionTriggered.emit(pressed_row, pressed_action)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            pos = event.position().toPoint()
            idx = self.indexAt(pos)
            if idx.isValid():
                is_hist = bool(idx.data(IS_HISTORY_ROLE))
                spec = self._delegate.hit_action(self.visualRect(idx), pos, is_hist)
                if spec is None:
                    self.rowDoubleClicked.emit(idx.row())
                event.accept()
                return
        super().mouseDoubleClickEvent(event)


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

        # Stacked content: empty-state hint (index 0) vs virtualized list view (index 1)
        self._stack = QStackedWidget(self)
        self._stack.setObjectName("StreamStack")
        self._stack.setStyleSheet("QStackedWidget#StreamStack { background: transparent; }")

        self._empty_label = QLabel(self._stack)
        self._empty_label.setAlignment(Qt.AlignCenter)
        self._empty_label.setWordWrap(True)
        self._empty_label.setStyleSheet(f"color: {TEXT_MUTED}; background: transparent; padding: 28px 12px;")
        self._stack.addWidget(self._empty_label)

        self._model = _StreamListModel(self)
        self._list_view = _StreamListView(self._stack)
        self._list_view.setModel(self._model)
        self._list_view.rowClicked.connect(self._on_row_clicked)
        self._list_view.rowDoubleClicked.connect(self._on_row_double_clicked)
        self._list_view.actionTriggered.connect(self._on_action_triggered)
        self._list_view.rowContextMenuRequested.connect(self._on_row_context_menu)
        self._vbar_overlay = install_overlay_scrollbar(self._list_view)
        self._stack.addWidget(self._list_view)

        root.addWidget(self._stack, 1)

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

    def visible_count(self) -> int:
        """Return number of items currently exposed by the virtualized list model."""
        return self._model.rowCount()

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
        """Update selected row highlight in place without resetting the list model."""
        if self._selected_url == url and self._selected_uid == uid:
            return
        self._selected_url = url
        self._selected_uid = uid
        self._model.set_selected(url, uid)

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
        is_hist = self._tab == "history"
        items = self._history_items[::-1] if is_hist else list(self._queue_items)

        if is_hist:
            kw = self._search.text().strip().lower()
            if kw:
                items = [
                    it
                    for it in items
                    if kw in (it.get("url") or "").lower() or kw in (it.get("remark") or "").lower()
                ]

        self._list_view.clear_hover_state()
        self._model.set_items(
            items,
            is_history=is_hist,
            selected_url=self._selected_url,
            selected_uid=self._selected_uid,
        )

        if not items:
            self._empty_label.setText(
                "暂无匹配的捕获历史"
                if (is_hist and self._search.text().strip())
                else (
                    "暂无历史记录，捕获到流后会自动保存在这里"
                    if is_hist
                    else "本次队列为空 · 点击左上角 ▶ 开始监听，在手机上投屏即可捕获"
                )
            )
            self._stack.setCurrentIndex(0)
        else:
            self._stack.setCurrentIndex(1)

    def _on_row_clicked(self, row: int) -> None:
        item = self._model.item_at(row)
        if item is not None:
            self.itemSelected.emit(item, self._model.is_history)

    def _on_row_double_clicked(self, row: int) -> None:
        item = self._model.item_at(row)
        if item is not None:
            self.playItem.emit(item)

    def _on_action_triggered(self, row: int, action_key: str) -> None:
        item = self._model.item_at(row)
        if item is None:
            return
        is_hist = self._model.is_history
        if action_key == "play":
            self.playItem.emit(item)
        elif action_key == "copy":
            self.copyItem.emit(item)
        elif action_key == "record":
            self.recordItem.emit(item)
        elif action_key == "remark":
            self.remarkItem.emit(item, is_hist)
        elif action_key == "add_to_queue":
            self.addToQueue.emit(item)
        elif action_key == "delete":
            self.deleteItem.emit(item, is_hist)

    def _on_row_context_menu(self, row: int, pos: QPoint) -> None:
        item = self._model.item_at(row)
        if item is not None:
            self._show_context_menu(item, pos, self._model.is_history)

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
