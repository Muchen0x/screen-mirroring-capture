"""MiniCaptureWindow: chromeless floating pill widget with overhanging StartButton, URL bar, max-size player row & drawer."""

from __future__ import annotations

import os
import time
from typing import Any
from urllib.parse import urlparse

from PySide6.QtCore import (
    QAbstractListModel,
    QEasingCurve,
    QItemSelectionModel,
    QModelIndex,
    QPersistentModelIndex,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRect,
    QRectF,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import QColor, QCursor, QFontMetrics, QIcon, QMouseEvent, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListView,
    QMenu,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..storage import _IPC_MODE_HINT, IPC_MODE_LABELS, IPC_MODE_QUEUE
from .controls import IconButton, StartButton, install_overlay_scrollbar
from .stream_list import format_item_tooltip
from .theme import (
    ACCENT,
    BG_CARD,
    DIVIDER_COLOR,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    app_icon,
    draw_vector_icon,
    ui_font,
    wrap_url_lines,
)

_SHADOW_PAD = 10
_OVERHANG = 10
_CARD_W = 324
_BAR_H = 68
_DRAWER_H = 228
_CARD_RADIUS = 14.0
_CIRCLE_SIZE = 60
_LOWER_BTN_SIZE = 35
_LOWER_BTN_GAP = 4
_COPY_BTN_SIZE = 26
_MAX_PLAYER_SLOTS = 5
_OVERFLOW_COLS = 5
_EDGE_NOTCH_ENTER = 10
_EDGE_NOTCH_BREAK = 18
_EDGE_NOTCH_DAMP = 0.20
_EDGE_DOCK_TOLERANCE = 6
_EDGE_PEEK = 6
_EDGE_HIDE_DELAY_MS = 320
_EDGE_BUBBLE_HOLD_MS = 2600
_EDGE_POLL_MS = 140
_EDGE_ANIM_MS = 160
_CAPTURE_FLASH_MS = 950


def _short_item_label(item: dict) -> str:
    """Return a concise single-line display title for a stream item."""
    remark = str(item.get("remark") or "").strip()
    if remark:
        return remark
    output = str(item.get("output") or "").strip()
    if output:
        return os.path.basename(output)
    url = str(item.get("url") or "").strip()
    if not url:
        return "（空条目）"
    try:
        parsed = urlparse(url)
        tail = os.path.basename(parsed.path.rstrip("/"))
        host = parsed.netloc
        if tail and host:
            return f"{tail} · {host}"
        if host:
            return host
    except Exception:
        pass
    return url[:48] + ("…" if len(url) > 48 else "")


def _item_meta_text(item: dict) -> str:
    """Return a short right-side meta tag (duration or HH:MM)."""
    dur = str(item.get("duration") or "").strip()
    if dur and dur != "未知":
        return dur
    ts = str(item.get("time") or "").strip()
    if len(ts) >= 16:
        return ts[11:16]
    return ""


class _MiniPlayButton(QAbstractButton):
    """Large square player button showing a player's icon (or overflow '+N' / fallback play glyph)."""

    rightClicked = Signal()

    def __init__(
        self,
        *,
        size: int = _LOWER_BTN_SIZE,
        player_name: str = "",
        overflow_label: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._player_name = player_name
        self._overflow_label = overflow_label
        self._player_icon: QIcon | None = None
        self._is_auto: bool = False
        self._hovered: bool = False
        self._pressed: bool = False
        self._playable: bool = True
        self.setFixedSize(size, size)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    @property
    def player_name(self) -> str:
        return self._player_name

    def set_player(
        self,
        icon: QIcon | None,
        *,
        player_name: str = "",
        overflow_label: str = "",
        is_auto: bool = False,
    ) -> None:
        self._player_icon = icon
        self._player_name = player_name
        self._overflow_label = overflow_label
        self._is_auto = bool(is_auto)
        self.update()

    def set_playable(self, playable: bool) -> None:
        flag = bool(playable)
        if self._playable != flag:
            self._playable = flag
            self.update()

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self._pressed = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.RightButton:
            self.rightClicked.emit()
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            self.update()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._pressed:
            self._pressed = False
            self.update()
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event: QPaintEvent) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        rect = QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0)
        if self._pressed:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#DCEBFA"))
            p.drawRoundedRect(rect, 8.0, 8.0)
        elif self._hovered:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#EEF3F8"))
            p.drawRoundedRect(rect, 8.0, 8.0)

        if self._overflow_label:
            p.setPen(QPen(QColor("#D0D8E4"), 1.0))
            p.setBrush(QColor("#F4F7FB") if not self._hovered else QColor("#EBF4FD"))
            p.drawRoundedRect(rect.adjusted(1.5, 1.5, -1.5, -1.5), 7.5, 7.5)
            p.setFont(ui_font(8.6, bold=True))
            p.setPen(QColor(ACCENT if self._hovered else TEXT_SECONDARY))
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, self._overflow_label)
        elif self._player_icon is not None and not self._player_icon.isNull():
            if not self._playable:
                p.setOpacity(0.45)
            ico_s = 22
            x = (self.width() - ico_s) // 2
            y = (self.height() - ico_s) // 2
            self._player_icon.paint(p, QRect(x, y, ico_s, ico_s))
            p.setOpacity(1.0)
        else:
            fg = QColor(ACCENT) if self._playable else QColor("#B0B7C3")
            box = QRectF((self.width() - 18) / 2.0, (self.height() - 18) / 2.0, 18.0, 18.0)
            draw_vector_icon(p, "play", box, fg, pen_width=1.6)

        if self._is_auto:
            p.setPen(QPen(QColor(BG_CARD), 1.3))
            p.setBrush(QColor(ACCENT))
            p.drawEllipse(QPointF(self.width() - 6.0, 6.0), 3.3, 3.3)


class _MiniPlayerOverflowPopup(QWidget):
    """Temporary multi-row grid popup showing overflow player buttons (left=play, right=toggle auto-play)."""

    playRequested = Signal(str)
    autoPlayToggled = Signal(str)
    closed = Signal()

    def __init__(
        self,
        player_items: list[tuple[str, QIcon]],
        *,
        auto_play_player: str,
        playable: bool,
        cols: int = _OVERFLOW_COLS,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowFlags(Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint | Qt.WindowType.NoDropShadowWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        self._items = list(player_items)
        self._auto = auto_play_player
        self._playable = bool(playable)
        self._cols = max(1, int(cols))
        self._buttons: list[_MiniPlayButton] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)
        outer.setSpacing(0)

        self._card = QWidget(self)
        self._card.setObjectName("MiniPlayerOverflowCard")
        self._card.setStyleSheet(
            f"QWidget#MiniPlayerOverflowCard {{ background-color: {BG_CARD}; "
            f"border: 1px solid #D4DCE7; border-radius: 10px; }}"
        )
        self._grid = QGridLayout(self._card)
        self._grid.setContentsMargins(6, 6, 6, 6)
        self._grid.setHorizontalSpacing(_LOWER_BTN_GAP)
        self._grid.setVerticalSpacing(_LOWER_BTN_GAP)

        outer.addWidget(self._card)
        self._rebuild_grid()

    def _rebuild_grid(self) -> None:
        while self._grid.count():
            it = self._grid.takeAt(0)
            w = it.widget() if it is not None else None
            if w is not None:
                w.deleteLater()
        self._buttons.clear()
        for idx, (name, icon) in enumerate(self._items):
            is_auto = name == self._auto
            btn = _MiniPlayButton(size=_LOWER_BTN_SIZE, player_name=name, parent=self._card)
            btn.set_player(icon, player_name=name, is_auto=is_auto)
            btn.set_playable(self._playable)
            auto_hint = "（自动播放）" if is_auto else ""
            btn.setToolTip(
                f"{name}{auto_hint}\n左键：立即播放\n右键：{'取消自动播放' if is_auto else '设为自动播放'}"
            )
            btn.clicked.connect(lambda _=False, n=name: self._on_left(n))
            btn.rightClicked.connect(lambda n=name: self._on_right(n))
            row = idx // self._cols
            col = idx % self._cols
            self._grid.addWidget(btn, row, col)
            self._buttons.append(btn)
        self.adjustSize()

    def _on_left(self, name: str) -> None:
        if self._playable:
            self.playRequested.emit(name)
        self.close()

    def _on_right(self, name: str) -> None:
        self._auto = "" if self._auto == name else name
        self.autoPlayToggled.emit(name)
        self._rebuild_grid()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self.closed.emit()


class _MiniEdgeBubble(QWidget):
    """Compact floating pill bubble protruding from the docked edge on new capture."""

    clicked = Signal()

    def __init__(self, text: str = "新捕获", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        self._text = ""
        self._hovered = False
        self.set_text(text)

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide)

    def set_text(self, text: str) -> None:
        self._text = text
        fm = QFontMetrics(ui_font(8.2, bold=True))
        pill_w = max(78, fm.horizontalAdvance(self._text) + 32)
        self.setFixedSize(pill_w + 8, 34)
        self.update()

    def show_for(self, pos: QPoint, *, hold_ms: int = _EDGE_BUBBLE_HOLD_MS) -> None:
        self.move(pos)
        self.show()
        self.raise_()
        self._hide_timer.start(hold_ms)

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._hide_timer.stop()
            self.hide()
            self.clicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)

    def paintEvent(self, _event: QPaintEvent) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        r = QRectF(4.0, 4.0, self.width() - 8.0, self.height() - 8.0)
        radius = r.height() / 2.0

        # Soft shadow
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(15, 23, 42, 22))
        p.drawRoundedRect(r.adjusted(-1.0, 0.5, 1.0, 2.0), radius + 1.0, radius + 1.0)

        # Pill body with accent border
        p.setBrush(QColor("#F3F8FF" if self._hovered else BG_CARD))
        p.setPen(QPen(QColor(ACCENT), 1.3))
        p.drawRoundedRect(r, radius, radius)

        # Accent indicator dot
        dot_x = r.left() + 12.0
        dot_y = r.center().y()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(ACCENT))
        p.drawEllipse(QPointF(dot_x, dot_y), 3.6, 3.6)

        # Concise text
        p.setFont(ui_font(8.2, bold=True))
        p.setPen(QColor(TEXT_PRIMARY))
        text_rect = QRectF(dot_x + 8.0, r.top(), r.right() - (dot_x + 12.0), r.height())
        p.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self._text)


class _ElidedUrlLabel(QLabel):
    """Single-line elided URL label that passes mouse dragging to parent while showing hover tooltip."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._raw_text = ""
        self._placeholder = "等待投屏捕获…"
        self.setFont(ui_font(8.2))
        self.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
        self._update_display()

    def set_url_text(self, url: str, tooltip: str) -> None:
        self._raw_text = (url or "").strip()
        self.setToolTip(tooltip)
        self._update_display()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_display()

    def _update_display(self) -> None:
        avail = max(40, self.width() - 4)
        fm = QFontMetrics(self.font())
        if self._raw_text:
            self.setStyleSheet(f"color: {TEXT_PRIMARY}; background: transparent;")
            self.setText(fm.elidedText(self._raw_text, Qt.TextElideMode.ElideRight, avail))
        else:
            self.setStyleSheet(f"color: {TEXT_MUTED}; background: transparent;")
            self.setText(fm.elidedText(self._placeholder, Qt.TextElideMode.ElideRight, avail))


class _MiniTabButton(QLabel):
    """Lightweight flat tab/action label button inside the mini drawer header."""

    clicked = Signal()
    rightClicked = Signal()

    def __init__(self, text: str, *, is_tab: bool = True, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._is_tab = is_tab
        self._active = False
        self._dot_color: QColor | None = None
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setFixedHeight(22)
        self._apply_style()

    def set_active(self, active: bool) -> None:
        if self._active != active:
            self._active = active
            self._apply_style()

    def set_dot_color(self, color: str | None) -> None:
        self._dot_color = QColor(color) if color else None
        self.update()

    def _apply_style(self) -> None:
        if self._is_tab and self._active:
            self.setFont(ui_font(8.1, bold=True))
            self.setStyleSheet(
                f"QLabel {{ color: {ACCENT}; background-color: #EBF4FD; "
                f"border-radius: 5px; padding: 0 7px; }}"
            )
        else:
            self.setFont(ui_font(7.9 if not self._is_tab else 8.1))
            self.setStyleSheet(
                f"QLabel {{ color: {TEXT_SECONDARY}; background: transparent; "
                f"border-radius: 5px; padding: 0 5px; }}"
                f"QLabel:hover {{ color: {TEXT_PRIMARY}; background-color: #F2F4F7; }}"
            )

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
            event.accept()
            return
        if event.button() == Qt.MouseButton.RightButton:
            self.rightClicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        if self._dot_color is not None:
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(self._dot_color)
            p.drawEllipse(QPointF(self.width() - 3.5, 4.0), 2.5, 2.5)


class _MiniStreamModel(QAbstractListModel):
    """Virtualized O(1)-reset list model for MiniCaptureWindow drawer (zero eager item allocation)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._items: list[dict] = []
        self._text_cache: dict[int, str] = {}

    def set_items(self, items: list[dict]) -> None:
        self.beginResetModel()
        self._items = items
        self._text_cache.clear()
        self.endResetModel()

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._items)

    def item_at(self, row: int) -> dict | None:
        if 0 <= row < len(self._items):
            return self._items[row]
        return None

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = int(Qt.ItemDataRole.DisplayRole)):
        if not index.isValid():
            return None
        row = index.row()
        if not (0 <= row < len(self._items)):
            return None
        it = self._items[row]
        if role == int(Qt.ItemDataRole.DisplayRole):
            cached = self._text_cache.get(row)
            if cached is not None:
                return cached
            title = _short_item_label(it)
            meta = _item_meta_text(it)
            text = f"{title}   {meta}" if meta else title
            self._text_cache[row] = text
            return text
        if role == int(Qt.ItemDataRole.ToolTipRole):
            return format_item_tooltip(it, allow_disk_probe=False)
        if role == int(Qt.ItemDataRole.UserRole):
            return it
        return None


class MiniCaptureWindow(QWidget):
    """Chromeless floating mini-widget with overhanging StartButton, URL bar, max-size player row & drawer."""

    toggleCaptureRequested = Signal()
    toggleContinuousRequested = Signal()
    playRequested = Signal(str)               # player_name
    playerSelected = Signal(str)              # player_name
    autoPlayToggleRequested = Signal(str)     # player_name
    copyRequested = Signal()
    restoreRequested = Signal()
    exitRequested = Signal()
    positionCommitted = Signal(QPoint)

    toggleIpcModeRequested = Signal()
    dedupeQueueRequested = Signal()
    toggleAutoDedupeRequested = Signal()
    clearListRequested = Signal(bool)         # is_history

    itemSelected = Signal(str, dict)          # (tab, item)
    itemPlayRequested = Signal(str, dict)     # (tab, item)
    itemCopyRequested = Signal(str)           # url
    itemRemoveRequested = Signal(str, dict)   # (tab, item)

    def __init__(
        self,
        *,
        continuous: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._drawer_expanded = False
        self._dragging = False
        self._drag_offset = QPoint()

        # Edge auto-hide & magnetic detent state
        self._docked_edge: str | None = None
        self._drag_snapped_edge: str | None = None
        self._edge_hidden: bool = False
        self._edge_shown_pos: QPoint | None = None
        self._context_menu_open: bool = False
        self._edge_hide_timer = QTimer(self)
        self._edge_hide_timer.setSingleShot(True)
        self._edge_hide_timer.timeout.connect(self._hide_to_edge)
        self._edge_poll_timer = QTimer(self)
        self._edge_poll_timer.setInterval(_EDGE_POLL_MS)
        self._edge_poll_timer.timeout.connect(self._poll_edge_reveal)
        self._slide_anim = QPropertyAnimation(self, b"pos", self)
        self._slide_anim.setDuration(_EDGE_ANIM_MS)
        self._slide_anim.setEasingCurve(QEasingCurve.Type.OutCubic)

        # New-capture highlight pulse & edge-hidden bubble
        self._capture_flash_alpha: float = 0.0
        self._capture_flash_anim = QVariantAnimation(self)
        self._capture_flash_anim.setDuration(_CAPTURE_FLASH_MS)
        self._capture_flash_anim.setStartValue(1.0)
        self._capture_flash_anim.setEndValue(0.0)
        self._capture_flash_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._capture_flash_anim.valueChanged.connect(self._on_capture_flash_step)
        self._edge_bubble: _MiniEdgeBubble | None = None

        self._tab = "queue"
        self._queue_items: list[dict] = []
        self._history_items: list[dict] = []
        self._player_items: list[tuple[str, QIcon]] = []
        self._player_buttons: list[_MiniPlayButton] = []
        self._player_sig: tuple | None = None
        self._selected_player: str = ""
        self._auto_play_player: str = ""
        self._can_play: bool = False
        self._selected_url: str = ""
        self._selected_uid: str = ""
        self._ipc_mode: str = IPC_MODE_QUEUE
        self._auto_dedupe: bool = False
        self._overflow_popup: _MiniPlayerOverflowPopup | None = None
        self._overflow_closed_at: float = 0.0

        self.setWindowTitle("投屏捕获 · 极简模式")
        self.setWindowIcon(app_icon())
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool | Qt.WindowType.WindowStaysOnTopHint)

        self._build_ui(continuous=continuous)
        self._sync_window_size()

    def _build_ui(self, *, continuous: bool) -> None:
        # Left overhanging circular StartButton
        self._start_btn = StartButton(
            width=_CIRCLE_SIZE,
            height=_CIRCLE_SIZE,
            label_mode=True,
            continuous=continuous,
            parent=self,
        )
        self._start_btn.clicked.connect(self.toggleCaptureRequested.emit)
        self._start_btn.rightClicked.connect(lambda _pos: self.toggleContinuousRequested.emit())

        # Upper row: captured URL + Copy button right behind URL
        self._lbl_url = _ElidedUrlLabel(self)

        self._btn_copy = IconButton(
            "copy",
            size=_COPY_BTN_SIZE,
            icon_size=16,
            parent=self,
        )
        self._btn_copy.setToolTip("复制当前链接")
        self._btn_copy.clicked.connect(self.copyRequested.emit)

        # Lower row: player buttons container (left) + max-size list button with badge (right)
        self._players_host = QWidget(self)
        self._players_host.setStyleSheet("background: transparent;")
        self._players_lay = QHBoxLayout(self._players_host)
        self._players_lay.setContentsMargins(0, 0, 0, 0)
        self._players_lay.setSpacing(_LOWER_BTN_GAP)
        self._players_lay.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        self._btn_list = IconButton(
            "queue_on",
            size=_LOWER_BTN_SIZE,
            icon_size=18,
            hover_color=ACCENT,
            parent=self,
        )
        self._btn_list.setToolTip("展开列表")
        self._btn_list.clicked.connect(self.toggle_drawer)

        # Inline accordion list drawer (本次 + 历史)
        self._drawer = QWidget(self)
        self._drawer.setObjectName("MiniDrawer")
        self._drawer.setStyleSheet("QWidget#MiniDrawer { background: transparent; }")
        d_lay = QVBoxLayout(self._drawer)
        d_lay.setContentsMargins(10, 6, 10, 8)
        d_lay.setSpacing(6)

        tab_row = QHBoxLayout()
        tab_row.setContentsMargins(0, 0, 0, 0)
        tab_row.setSpacing(3)
        self._tab_btns: dict[str, _MiniTabButton] = {}
        for key, label in (("queue", "本次 (0)"), ("history", "历史 (0)")):
            tb = _MiniTabButton(label, is_tab=True, parent=self._drawer)
            tb.clicked.connect(lambda k=key: self._switch_tab(k))
            tab_row.addWidget(tb)
            self._tab_btns[key] = tb
        tab_row.addStretch(1)

        self._btn_ipc = _MiniTabButton("IPC:排队", is_tab=False, parent=self._drawer)
        self._btn_ipc.setToolTip(_IPC_MODE_HINT)
        self._btn_ipc.clicked.connect(self.toggleIpcModeRequested.emit)
        tab_row.addWidget(self._btn_ipc)

        self._btn_dedupe = _MiniTabButton("去重", is_tab=False, parent=self._drawer)
        self._btn_dedupe.clicked.connect(self.dedupeQueueRequested.emit)
        self._btn_dedupe.rightClicked.connect(self.toggleAutoDedupeRequested.emit)
        tab_row.addWidget(self._btn_dedupe)

        self._btn_clear = _MiniTabButton("清空", is_tab=False, parent=self._drawer)
        self._btn_clear.setToolTip("清空当前列表")
        self._btn_clear.clicked.connect(lambda: self.clearListRequested.emit(self._tab == "history"))
        tab_row.addWidget(self._btn_clear)

        self._tab_btns["queue"].set_active(True)
        d_lay.addLayout(tab_row)

        self._drawer_stack = QStackedWidget(self._drawer)
        self._drawer_stack.setStyleSheet("QStackedWidget { background: transparent; }")

        self._empty_label = QLabel("等待投屏捕获…", self._drawer_stack)
        self._empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_label.setFont(ui_font(8.4))
        self._empty_label.setStyleSheet(f"color: {TEXT_MUTED}; background: transparent;")
        self._drawer_stack.addWidget(self._empty_label)

        self._list_model = _MiniStreamModel(self._drawer_stack)
        self._list_widget = QListView(self._drawer_stack)
        self._list_widget.setModel(self._list_model)
        self._list_widget.setUniformItemSizes(True)
        self._list_widget.setFrameShape(QFrame.Shape.NoFrame)
        self._list_widget.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._list_widget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._list_widget.setStyleSheet(
            f"QListView {{ background: transparent; border: none; outline: none; }}"
            f"QListView::item {{ color: {TEXT_PRIMARY}; border-radius: 6px; padding: 5px 8px; margin: 1px 0; }}"
            f"QListView::item:hover {{ background-color: #F3F6FA; }}"
            f"QListView::item:selected {{ background-color: #EBF4FD; color: {ACCENT}; }}"
        )
        self._list_widget.setFont(ui_font(8.5))
        self._list_widget.clicked.connect(self._on_list_item_clicked)
        self._list_widget.doubleClicked.connect(self._on_list_item_double_clicked)
        self._list_widget.customContextMenuRequested.connect(self._on_list_context_menu)
        self._list_overlay = install_overlay_scrollbar(self._list_widget)
        self._drawer_stack.addWidget(self._list_widget)

        d_lay.addWidget(self._drawer_stack, 1)
        self._drawer.setVisible(False)
        self._sync_drawer_header_actions()
        self._layout_controls()

    def _layout_controls(self) -> None:
        card_left = _SHADOW_PAD
        card_top = _SHADOW_PAD + _OVERHANG

        # Overhanging StartButton on the top-left
        self._start_btn.move(card_left + 12, _SHADOW_PAD + 2)

        # Upper row: URL label + maximized Copy button aligned flush with right edge of lower list button
        copy_x = card_left + _CARD_W - 6 - _COPY_BTN_SIZE
        self._btn_copy.move(copy_x, card_top + 2)
        url_x = card_left + 80
        self._lbl_url.setGeometry(
            url_x,
            card_top + 5,
            max(40, copy_x - url_x - 4),
            20,
        )

        # Lower row: max-size 35x35 player buttons (left) + list button pinned right
        lower_y = card_top + _BAR_H - _LOWER_BTN_SIZE - 4
        list_x = card_left + _CARD_W - 6 - _LOWER_BTN_SIZE
        self._btn_list.move(list_x, lower_y)
        self._players_host.setGeometry(
            card_left + 80,
            lower_y,
            max(40, list_x - (card_left + 80) - 6),
            _LOWER_BTN_SIZE,
        )

        # Drawer area below the top bar inside the card
        self._drawer.setGeometry(
            card_left + 1,
            card_top + _BAR_H + 1,
            _CARD_W - 2,
            _DRAWER_H - 2,
        )

    def _sync_window_size(self) -> None:
        total_w = _CARD_W + _SHADOW_PAD * 2
        total_h = _SHADOW_PAD + _OVERHANG + _BAR_H + (_DRAWER_H if self._drawer_expanded else 0) + _SHADOW_PAD
        self.setFixedSize(total_w, total_h)
        self._layout_controls()
        self.update()

    # ── Public API ───────────────────────────────────────────

    @property
    def is_drawer_expanded(self) -> bool:
        return self._drawer_expanded

    @property
    def docked_edge(self) -> str | None:
        return self._docked_edge

    @property
    def is_edge_hidden(self) -> bool:
        return self._edge_hidden

    def toggle_drawer(self) -> None:
        self.set_drawer_expanded(not self._drawer_expanded)

    def set_drawer_expanded(self, expanded: bool) -> None:
        want = bool(expanded)
        if self._drawer_expanded == want:
            return
        if want:
            self._edge_hide_timer.stop()
            self._reveal_from_edge()
        self._drawer_expanded = want
        self._drawer.setVisible(want)
        self._btn_list.set_glyph("queue_off" if want else "queue_on")
        self._btn_list.setToolTip("收起列表" if want else "展开列表")
        self._btn_list.set_color(ACCENT if want else TEXT_PRIMARY)
        self._sync_window_size()
        if want:
            self._rebuild_list()
        elif self._can_edge_hide() and not self.frameGeometry().contains(QCursor.pos()):
            self._schedule_edge_hide()

    def sync_capture_state(
        self,
        *,
        mode: str,
        continuous: bool,
        tooltip: str,
    ) -> None:
        self._start_btn.set_mode(mode)
        self._start_btn.set_continuous(continuous)
        self._start_btn.setToolTip(tooltip)

    def sync_url_state(self, *, url: str, stream_info_text: str) -> None:
        clean_url = (url or "").strip()
        if clean_url:
            parts: list[str] = []
            if stream_info_text:
                parts.append(stream_info_text)
            parts.append(wrap_url_lines(clean_url))
            tip = "\n".join(parts)
        else:
            tip = "等待投屏捕获视频流"
        self._lbl_url.set_url_text(clean_url, tip)

    def notify_new_capture(self) -> None:
        """React to a newly captured stream: protrude a compact bubble if edge-hidden, else pulse border."""
        if self._edge_hidden and self._docked_edge is not None and self.isVisible():
            self._show_edge_capture_bubble()
            return
        self._capture_flash_anim.stop()
        self._capture_flash_alpha = 1.0
        self.update()
        self._capture_flash_anim.start()

    def _show_edge_capture_bubble(self) -> None:
        if self._docked_edge is None:
            return
        count = len(self._queue_items)
        label = f"新捕获 ({count})" if count > 0 else "新捕获"
        if self._edge_bubble is None:
            self._edge_bubble = _MiniEdgeBubble(label, parent=self)
            self._edge_bubble.clicked.connect(self._reveal_from_edge)
        else:
            self._edge_bubble.set_text(label)
        bubble = self._edge_bubble
        avail = self._screen_avail_rect()
        edge = self._docked_edge
        bw, bh = bubble.width(), bubble.height()
        card_center_y = self.y() + _SHADOW_PAD + _OVERHANG + _BAR_H // 2
        card_center_x = self.x() + _SHADOW_PAD + _CARD_W // 2
        if edge == "left":
            bx = avail.left() + _EDGE_PEEK + 4
            by = card_center_y - bh // 2
        elif edge == "right":
            bx = avail.right() - _EDGE_PEEK - bw - 4
            by = card_center_y - bh // 2
        else:  # top
            bx = card_center_x - bw // 2
            by = avail.top() + _EDGE_PEEK + 4
        bx = max(avail.left() + 2, min(bx, avail.right() - bw - 2))
        by = max(avail.top() + 2, min(by, avail.bottom() - bh - 2))
        bubble.show_for(QPoint(bx, by), hold_ms=_EDGE_BUBBLE_HOLD_MS)

    def _dismiss_edge_bubble(self) -> None:
        if self._edge_bubble is not None and self._edge_bubble.isVisible():
            self._edge_bubble._hide_timer.stop()
            self._edge_bubble.hide()

    def _on_capture_flash_step(self, value: Any) -> None:
        try:
            self._capture_flash_alpha = max(0.0, min(1.0, float(value)))
        except (TypeError, ValueError):
            self._capture_flash_alpha = 0.0
        self.update()

    def sync_action_state(
        self,
        *,
        has_url: bool,
        can_play: bool,
        player_items: list[tuple[str, QIcon]],
        selected_player: str = "",
        auto_play_player: str = "",
    ) -> None:
        self._player_items = list(player_items)
        self._auto_play_player = auto_play_player
        self._can_play = bool(can_play)
        names = [n for n, _ in self._player_items]
        if selected_player and selected_player in names:
            self._selected_player = selected_player
        elif self._selected_player not in names:
            if auto_play_player and auto_play_player in names:
                self._selected_player = auto_play_player
            else:
                self._selected_player = names[0] if names else ""

        self._btn_copy.setEnabled(bool(has_url))

        sig = (
            tuple((n, ic.cacheKey()) for n, ic in self._player_items),
            self._selected_player,
            self._auto_play_player,
        )
        if sig != self._player_sig:
            self._player_sig = sig
            self._rebuild_player_buttons()
        else:
            for btn in self._player_buttons:
                btn.set_playable(self._can_play)

    def _rebuild_player_buttons(self) -> None:
        while self._players_lay.count():
            it = self._players_lay.takeAt(0)
            w = it.widget() if it is not None else None
            if w is not None:
                w.deleteLater()
        self._player_buttons.clear()

        if not self._player_items:
            btn = _MiniPlayButton(size=_LOWER_BTN_SIZE, parent=self._players_host)
            btn.set_playable(self._can_play)
            btn.setToolTip("未配置播放器")
            btn.clicked.connect(lambda: self._on_player_btn_left(""))
            self._players_lay.addWidget(btn)
            self._player_buttons.append(btn)
            return

        total = len(self._player_items)
        if total <= _MAX_PLAYER_SLOTS:
            visible_items = self._player_items
            overflow_items: list[tuple[str, QIcon]] = []
        else:
            visible_items = self._player_items[: _MAX_PLAYER_SLOTS - 1]
            overflow_items = self._player_items[_MAX_PLAYER_SLOTS - 1 :]

        for name, icon in visible_items:
            is_auto = name == self._auto_play_player
            btn = _MiniPlayButton(size=_LOWER_BTN_SIZE, player_name=name, parent=self._players_host)
            btn.set_player(icon, player_name=name, is_auto=is_auto)
            btn.set_playable(self._can_play)
            auto_hint = "（自动播放）" if is_auto else ""
            btn.setToolTip(
                f"{name}{auto_hint}\n左键：立即播放\n右键：{'取消自动播放' if is_auto else '设为自动播放'}"
            )
            btn.clicked.connect(lambda _=False, n=name: self._on_player_btn_left(n))
            btn.rightClicked.connect(lambda n=name: self._on_player_btn_right(n))
            self._players_lay.addWidget(btn)
            self._player_buttons.append(btn)

        if overflow_items:
            overflow_count = len(overflow_items)
            overflow_has_auto = any(n == self._auto_play_player for n, _ in overflow_items)
            btn_more = _MiniPlayButton(
                size=_LOWER_BTN_SIZE,
                overflow_label=f"+{overflow_count}",
                parent=self._players_host,
            )
            btn_more.set_player(None, overflow_label=f"+{overflow_count}", is_auto=overflow_has_auto)
            btn_more.setToolTip(f"展开其余 {overflow_count} 个播放器（左键播放 · 右键设为自动播放）")
            btn_more.clicked.connect(self._on_overflow_btn_clicked)
            btn_more.rightClicked.connect(self._on_overflow_btn_clicked)
            self._players_lay.addWidget(btn_more)
            self._player_buttons.append(btn_more)

    def sync_list_data(
        self,
        *,
        queue_items: list[dict],
        history_items: list[dict],
        selected_url: str = "",
        selected_uid: str = "",
        ipc_mode: str = IPC_MODE_QUEUE,
        auto_dedupe: bool = False,
    ) -> None:
        self._queue_items = list(queue_items)
        self._history_items = list(history_items)
        self._selected_url = selected_url
        self._selected_uid = selected_uid
        self._ipc_mode = ipc_mode
        self._auto_dedupe = bool(auto_dedupe)

        self._btn_list.set_badge(len(self._queue_items))
        self._tab_btns["queue"].setText(f"本次 ({len(self._queue_items)})")
        self._tab_btns["history"].setText(f"历史 ({len(self._history_items)})")

        ipc_label = IPC_MODE_LABELS.get(self._ipc_mode, IPC_MODE_LABELS[IPC_MODE_QUEUE])
        self._btn_ipc.setText(ipc_label)
        self._btn_dedupe.set_dot_color(ACCENT if self._auto_dedupe else None)
        state_hint = "关闭自动去重（当前已开启）" if self._auto_dedupe else "开启自动去重（当前已关闭）"
        self._btn_dedupe.setToolTip(f"左键：立即去重\n右键：{state_hint}")

        if self._drawer_expanded:
            self._rebuild_list()

    # ── Internal handlers ────────────────────────────────────

    def _overflow_recently_closed(self) -> bool:
        return (time.monotonic() - self._overflow_closed_at) < 0.25

    def _on_player_btn_left(self, player_name: str) -> None:
        if self._overflow_popup is not None and self._overflow_popup.isVisible():
            self._overflow_popup.close()
            return
        if not self._can_play:
            return
        self.playRequested.emit(player_name or self._selected_player)

    def _on_player_btn_right(self, player_name: str) -> None:
        if self._overflow_popup is not None and self._overflow_popup.isVisible():
            self._overflow_popup.close()
            return
        if player_name:
            self.autoPlayToggleRequested.emit(player_name)

    def _on_overflow_btn_clicked(self) -> None:
        if self._overflow_popup is not None and self._overflow_popup.isVisible():
            self._overflow_popup.close()
            return
        if self._overflow_recently_closed():
            return
        overflow_items = self._player_items[_MAX_PLAYER_SLOTS - 1 :]
        if not overflow_items:
            return
        popup = _MiniPlayerOverflowPopup(
            overflow_items,
            auto_play_player=self._auto_play_player,
            playable=self._can_play,
            cols=_OVERFLOW_COLS,
            parent=self,
        )
        popup.playRequested.connect(self.playRequested.emit)
        popup.autoPlayToggled.connect(self.autoPlayToggleRequested.emit)
        popup.closed.connect(self._on_overflow_closed)
        self._overflow_popup = popup

        anchor_below = self._players_host.mapToGlobal(QPoint(-6, self._players_host.height() + 2))
        pos = anchor_below
        scr = QApplication.screenAt(anchor_below) or QApplication.primaryScreen()
        if scr is not None:
            avail = scr.availableGeometry()
            if pos.y() + popup.height() > avail.bottom():
                pos = self._players_host.mapToGlobal(QPoint(-6, -popup.height() - 2))
            pos.setX(max(avail.left(), min(pos.x(), avail.right() - popup.width())))
        popup.move(pos)
        popup.show()

    def _on_overflow_closed(self) -> None:
        self._overflow_closed_at = time.monotonic()
        if self._can_edge_hide() and not self.frameGeometry().contains(QCursor.pos()):
            self._schedule_edge_hide()

    # ── Edge Auto-Hide ───────────────────────────────────────

    def _screen_avail_rect(self, ref_point: QPoint | None = None) -> QRect:
        pt = ref_point if ref_point is not None else self.frameGeometry().center()
        scr = QApplication.screenAt(pt) or QApplication.primaryScreen()
        if scr is not None:
            return scr.availableGeometry()
        return QRect(0, 0, 1920, 1080)

    def _detect_docked_edge(self, pos: QPoint | None = None) -> str | None:
        """Return docked edge when flush with OR pushed past a screen edge."""
        p = pos if pos is not None else self.pos()
        avail = self._screen_avail_rect(p + QPoint(self.width() // 2, self.height() // 2))
        left_x = avail.left() - _SHADOW_PAD
        right_x = avail.right() - (_SHADOW_PAD + _CARD_W) + 1
        top_y = avail.top() - _SHADOW_PAD
        if p.x() <= left_x + _EDGE_DOCK_TOLERANCE:
            return "left"
        if p.x() >= right_x - _EDGE_DOCK_TOLERANCE:
            return "right"
        if p.y() <= top_y + _EDGE_DOCK_TOLERANCE:
            return "top"
        return None

    def _apply_drag_edge_detent(self, raw_pos: QPoint) -> QPoint:
        """Apply a damped notch detent (顿挫感) right at screen edges without hard-stopping."""
        avail = self._screen_avail_rect(raw_pos + QPoint(self.width() // 2, self.height() // 2))
        left_x = avail.left() - _SHADOW_PAD
        right_x = avail.right() - (_SHADOW_PAD + _CARD_W) + 1
        top_y = avail.top() - _SHADOW_PAD
        x, y = raw_pos.x(), raw_pos.y()

        # While inside a notch, damp movement (20% speed) around the exact edge;
        # pulling inward OR pushing past the edge beyond _EDGE_NOTCH_BREAK releases smoothly.
        if self._drag_snapped_edge == "left":
            delta = x - left_x
            if abs(delta) <= _EDGE_NOTCH_BREAK:
                return QPoint(left_x + round(delta * _EDGE_NOTCH_DAMP), y)
            self._drag_snapped_edge = None
        elif self._drag_snapped_edge == "right":
            delta = x - right_x
            if abs(delta) <= _EDGE_NOTCH_BREAK:
                return QPoint(right_x + round(delta * _EDGE_NOTCH_DAMP), y)
            self._drag_snapped_edge = None
        elif self._drag_snapped_edge == "top":
            delta = y - top_y
            if abs(delta) <= _EDGE_NOTCH_BREAK:
                return QPoint(x, top_y + round(delta * _EDGE_NOTCH_DAMP))
            self._drag_snapped_edge = None

        # Catch the notch only when crossing within _EDGE_NOTCH_ENTER of the exact edge
        if abs(x - left_x) <= _EDGE_NOTCH_ENTER:
            self._drag_snapped_edge = "left"
            return QPoint(left_x + round((x - left_x) * _EDGE_NOTCH_DAMP), y)
        if abs(x - right_x) <= _EDGE_NOTCH_ENTER:
            self._drag_snapped_edge = "right"
            return QPoint(right_x + round((x - right_x) * _EDGE_NOTCH_DAMP), y)
        if abs(y - top_y) <= _EDGE_NOTCH_ENTER:
            self._drag_snapped_edge = "top"
            return QPoint(x, top_y + round((y - top_y) * _EDGE_NOTCH_DAMP))
        return raw_pos

    def _docked_shown_pos(self, edge: str) -> QPoint:
        avail = self._screen_avail_rect()
        min_x = avail.left() - _SHADOW_PAD
        max_x = avail.right() - (_SHADOW_PAD + _CARD_W) + 1
        min_y = avail.top() - _SHADOW_PAD
        max_y = avail.bottom() - (_SHADOW_PAD + _OVERHANG + _BAR_H) + 1
        clamped_x = max(min_x, min(self.x(), max_x))
        clamped_y = max(min_y, min(self.y(), max_y))
        if edge == "left":
            return QPoint(min_x, clamped_y)
        if edge == "right":
            return QPoint(max_x, clamped_y)
        return QPoint(clamped_x, min_y)

    def _docked_hidden_pos(self, edge: str, shown: QPoint) -> QPoint:
        avail = self._screen_avail_rect()
        if edge == "left":
            return QPoint(avail.left() - (_SHADOW_PAD + _CARD_W) + _EDGE_PEEK, shown.y())
        if edge == "right":
            return QPoint(avail.right() - _SHADOW_PAD - _EDGE_PEEK + 1, shown.y())
        return QPoint(shown.x(), avail.top() - (_SHADOW_PAD + _OVERHANG + _BAR_H) + _EDGE_PEEK)

    def _animate_to(self, target: QPoint) -> None:
        self._slide_anim.stop()
        if not self.isVisible() or self.pos() == target:
            self.move(target)
            return
        self._slide_anim.setStartValue(self.pos())
        self._slide_anim.setEndValue(target)
        self._slide_anim.start()

    def _can_edge_hide(self) -> bool:
        if self._docked_edge is None:
            return False
        if self._dragging or self._drawer_expanded or self._context_menu_open:
            return False
        if self._overflow_popup is not None and self._overflow_popup.isVisible():
            return False
        return self.isVisible()

    def _schedule_edge_hide(self) -> None:
        if self._can_edge_hide():
            self._edge_hide_timer.start(_EDGE_HIDE_DELAY_MS)

    def _hide_to_edge(self) -> None:
        if not self._can_edge_hide() or self._docked_edge is None:
            return
        if self.frameGeometry().contains(QCursor.pos()):
            return
        shown = self._docked_shown_pos(self._docked_edge)
        self._edge_shown_pos = shown
        self._edge_hidden = True
        self._animate_to(self._docked_hidden_pos(self._docked_edge, shown))
        self._edge_poll_timer.start()

    def reveal_from_edge(self) -> None:
        """Public helper to slide the docked mini window back out when activated."""
        self._reveal_from_edge()

    def _reveal_from_edge(self) -> None:
        self._edge_hide_timer.stop()
        self._edge_poll_timer.stop()
        self._dismiss_edge_bubble()
        if not self._edge_hidden:
            return
        self._edge_hidden = False
        if self._docked_edge is not None:
            target = self._edge_shown_pos or self._docked_shown_pos(self._docked_edge)
            self._animate_to(target)

    def _poll_edge_reveal(self) -> None:
        if not self._edge_hidden or not self.isVisible() or self._docked_edge is None:
            self._edge_poll_timer.stop()
            return
        cur = QCursor.pos()
        hit = self.frameGeometry().adjusted(-4, -4, 4, 4)
        if hit.contains(cur):
            self._reveal_from_edge()

    def _sync_drawer_header_actions(self) -> None:
        is_queue = self._tab == "queue"
        self._btn_ipc.setVisible(is_queue)
        self._btn_dedupe.setVisible(is_queue)
        self._btn_clear.setVisible(True)
        self._btn_clear.setToolTip("清空本次播放队列" if is_queue else "清空历史记录")

    def _switch_tab(self, key: str) -> None:
        if self._tab == key:
            return
        self._tab = key
        for k, tb in self._tab_btns.items():
            tb.set_active(k == key)
        self._sync_drawer_header_actions()
        self._rebuild_list()

    def _current_items(self) -> list[dict]:
        if self._tab == "queue":
            return self._queue_items
        return list(reversed(self._history_items))

    def _rebuild_list(self) -> None:
        items = self._current_items()
        self._list_model.set_items(items)
        if not items:
            self._empty_label.setText("本次暂无捕获记录" if self._tab == "queue" else "暂无历史记录")
            self._drawer_stack.setCurrentIndex(0)
            return

        self._drawer_stack.setCurrentIndex(1)
        sel_model = self._list_widget.selectionModel()
        if sel_model is not None:
            sel_model.clearSelection()
            for row, it in enumerate(items):
                uid = str(it.get("uid", ""))
                url = str(it.get("url", ""))
                if (self._selected_uid and uid and uid == self._selected_uid) or (
                    not self._selected_uid and self._selected_url and url == self._selected_url
                ):
                    sel_model.select(
                        self._list_model.index(row, 0),
                        QItemSelectionModel.SelectionFlag.ClearAndSelect,
                    )
                    break

    def _on_list_item_clicked(self, index: QModelIndex) -> None:
        item = self._list_model.item_at(index.row()) if index.isValid() else None
        if isinstance(item, dict):
            self.itemSelected.emit(self._tab, item)

    def _on_list_item_double_clicked(self, index: QModelIndex) -> None:
        item = self._list_model.item_at(index.row()) if index.isValid() else None
        if isinstance(item, dict):
            self.itemPlayRequested.emit(self._tab, item)

    def _on_list_context_menu(self, pos: QPoint) -> None:
        index = self._list_widget.indexAt(pos)
        if not index.isValid():
            return
        item = self._list_model.item_at(index.row())
        if not isinstance(item, dict):
            return
        url = str(item.get("url") or "")
        menu = QMenu(self)
        act_play = menu.addAction("播放")
        act_play.triggered.connect(lambda: self.itemPlayRequested.emit(self._tab, item))
        if url:
            act_copy = menu.addAction("复制链接")
            act_copy.triggered.connect(lambda: self.itemCopyRequested.emit(url))
        menu.addSeparator()
        act_del = menu.addAction("移出列表" if self._tab == "queue" else "删除记录")
        act_del.triggered.connect(lambda: self.itemRemoveRequested.emit(self._tab, item))
        menu.exec(self._list_widget.viewport().mapToGlobal(pos))

    # ── Painting & Dragging ──────────────────────────────────

    def paintEvent(self, _event: QPaintEvent) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        card_x = float(_SHADOW_PAD)
        card_y = float(_SHADOW_PAD + _OVERHANG)
        card_w = float(_CARD_W)
        card_h = float(_BAR_H + (_DRAWER_H if self._drawer_expanded else 0))
        card_rect = QRectF(card_x, card_y, card_w, card_h)

        # Layered soft shadow
        p.setPen(Qt.PenStyle.NoPen)
        for spread, alpha in ((6.0, 6), (4.0, 10), (2.5, 14), (1.0, 18)):
            sr = card_rect.adjusted(-spread, -spread + 1.5, spread, spread + 2.0)
            p.setBrush(QColor(15, 23, 42, alpha))
            p.drawRoundedRect(sr, _CARD_RADIUS + spread * 0.5, _CARD_RADIUS + spread * 0.5)

        # Main rounded floating card
        p.setBrush(QColor(BG_CARD))
        if self._capture_flash_alpha > 0.01:
            glow_c = QColor(ACCENT)
            glow_c.setAlphaF(0.28 * self._capture_flash_alpha)
            p.setPen(QPen(glow_c, 3.0))
            p.drawRoundedRect(card_rect.adjusted(-0.5, -0.5, 0.5, 0.5), _CARD_RADIUS + 0.5, _CARD_RADIUS + 0.5)
            border_c = QColor(ACCENT)
            border_c.setAlphaF(0.45 + 0.55 * self._capture_flash_alpha)
            p.setPen(QPen(border_c, 1.4))
        else:
            p.setPen(QPen(QColor("#D4DCE7"), 1.0))
        p.drawRoundedRect(card_rect.adjusted(0.5, 0.5, -0.5, -0.5), _CARD_RADIUS, _CARD_RADIUS)

        # Subtle hairline divider above drawer when expanded
        if self._drawer_expanded:
            div_y = card_y + _BAR_H
            p.setPen(QPen(QColor(DIVIDER_COLOR), 1.0))
            p.drawLine(
                QPointF(card_x + 12.0, div_y),
                QPointF(card_x + card_w - 12.0, div_y),
            )

        # Crisp white halo ring behind the overhanging StartButton
        btn_geo = self._start_btn.geometry()
        halo_r = (_CIRCLE_SIZE / 2.0) + 2.5
        halo_center = QPointF(btn_geo.center().x() + 0.5, btn_geo.center().y() + 0.5)
        p.setBrush(QColor(BG_CARD))
        p.setPen(QPen(QColor("#D4DCE7"), 1.0))
        p.drawEllipse(halo_center, halo_r, halo_r)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._edge_hidden = False
        self._edge_hide_timer.stop()
        self._edge_poll_timer.stop()
        self._docked_edge = self._detect_docked_edge()
        if self._docked_edge is not None:
            self._edge_shown_pos = self._docked_shown_pos(self._docked_edge)

    def hideEvent(self, event) -> None:
        self._edge_hide_timer.stop()
        self._edge_poll_timer.stop()
        self._slide_anim.stop()
        self._dismiss_edge_bubble()
        self._edge_hidden = False
        super().hideEvent(event)

    def enterEvent(self, event) -> None:
        self._edge_hide_timer.stop()
        if self._edge_hidden:
            self._reveal_from_edge()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        if self._can_edge_hide() and not self._edge_hidden:
            self._schedule_edge_hide()
        super().leaveEvent(event)

    def _show_blank_context_menu(self, global_pos: QPoint) -> None:
        self._edge_hide_timer.stop()
        if self._edge_hidden:
            self._reveal_from_edge()
        menu = QMenu(self)
        act_restore = menu.addAction("返回标准模式")
        act_restore.triggered.connect(self.restoreRequested.emit)
        menu.addSeparator()
        act_exit = menu.addAction("退出")
        act_exit.triggered.connect(self.exitRequested.emit)
        self._context_menu_open = True
        try:
            menu.exec(global_pos)
        finally:
            self._context_menu_open = False
            if self._can_edge_hide() and not self.frameGeometry().contains(QCursor.pos()):
                self._schedule_edge_hide()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.RightButton:
            self._show_blank_context_menu(event.globalPosition().toPoint())
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._edge_hide_timer.stop()
            self._slide_anim.stop()
            if self._edge_hidden:
                self._reveal_from_edge()
            self._dragging = True
            self._drag_snapped_edge = self._docked_edge
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._dragging and (event.buttons() & Qt.MouseButton.LeftButton):
            raw_pos = event.globalPosition().toPoint() - self._drag_offset
            snapped = self._apply_drag_edge_detent(raw_pos)
            self.move(snapped)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._dragging and event.button() == Qt.MouseButton.LeftButton:
            self._dragging = False
            edge = self._drag_snapped_edge or self._detect_docked_edge()
            self._drag_snapped_edge = None
            self._docked_edge = edge
            if edge is not None:
                shown = self._docked_shown_pos(edge)
                self._edge_shown_pos = shown
                self._animate_to(shown)
                self.positionCommitted.emit(shown)
                if not QRect(shown, self.size()).contains(QCursor.pos()):
                    self._schedule_edge_hide()
            else:
                self._edge_hidden = False
                self._edge_shown_pos = None
                self._edge_hide_timer.stop()
                self._edge_poll_timer.stop()
                self.positionCommitted.emit(self.pos())
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.restoreRequested.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)
