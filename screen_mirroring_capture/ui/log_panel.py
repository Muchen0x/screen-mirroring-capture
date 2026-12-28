"""Collapsible log panel with level-filter badges, session/history tabs, and disk persistence."""

from __future__ import annotations

import logging
import threading
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import TextIO

from PySide6.QtCore import QModelIndex, QObject, QPersistentModelIndex, QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPen, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QAbstractButton,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPlainTextEdit,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from .. import storage as _storage
from ..log_system import AsyncSessionLogger, format_friendly_log
from ..log_system import classify_log_level as _classify_level
from ..storage import (
    LOG_DIR,
    _clear_log_files,
    _load_history_log_session_lines,
    _load_history_log_sessions,
    _load_recent_logs,
    _save_history_log_sessions,
)
from .controls import CardFrame, LogBadgeBar, RoundButton, SegmentedToggle, install_overlay_scrollbar
from .theme import (
    ACCENT,
    ACCENT_SOFT,
    BG_SURFACE,
    DIVIDER_COLOR,
    ERROR,
    RADIUS_SM,
    SUCCESS,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    WARNING,
    mono_font,
    ui_font,
)

_INITIAL_LOG_DIR = LOG_DIR


def _resolve_log_dir() -> Path:
    """Resolve active LOG_DIR, honoring patches on either log_panel.LOG_DIR or storage.LOG_DIR."""
    if LOG_DIR != _INITIAL_LOG_DIR:
        return LOG_DIR
    return _storage.LOG_DIR

_SUCCESS_LOG_KEYWORDS: tuple[str, ...] = (
    "已准备就绪",
    "监听已就绪",
    "收到手机投屏链接",
    "捕获到",
    "录制完成",
    "已保存",
)


def _color_for_kind(kind: str, msg: str = "") -> QColor:
    if kind == "ERROR":
        return QColor(ERROR)
    if kind == "WARNING":
        return QColor(WARNING)
    if "[DEBUG]" in msg:
        return QColor("#7A828E")
    if any(k in msg for k in _SUCCESS_LOG_KEYWORDS):
        return QColor(SUCCESS)
    return QColor("#1B5FA7")


class _LogBridge(QObject):
    recordEmitted = Signal(str, str)  # (formatted_msg, kind)
    batchEmitted = Signal(list)       # list[tuple[str, str]]


class QtLogHandler(logging.Handler):
    """Thread-safe logging handler with async QueueListener file writer and batched UI dispatch."""

    FLUSH_INTERVAL_MS = 200

    def __init__(self, *, flush_interval_ms: int = FLUSH_INTERVAL_MS) -> None:
        super().__init__()
        self.bridge = _LogBridge()
        self._flush_interval_sec = max(0.01, flush_interval_ms / 1000.0)
        self._file_lock = threading.Lock()
        self._buf_lock = threading.Lock()
        self._pending: list[tuple[str, str]] = []
        self._flush_timer: threading.Timer | None = None
        self._closed = False
        log_dir = _resolve_log_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        self.log_file = log_dir / f"session_{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}.log"
        self._async_logger: AsyncSessionLogger | None = None

    @property
    def _fh(self) -> TextIO | None:
        with self._file_lock:
            if self._async_logger is None:
                return None
            return self._async_logger.file_handler._fh

    def _cancel_timer_locked(self) -> None:
        if self._flush_timer is not None:
            self._flush_timer.cancel()
            self._flush_timer = None

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            if "Using proactor:" in msg:
                return
            if len(msg) > 8192:
                msg = msg[:8192] + "\n...(日志过长已截断)"
            kind = _classify_level(msg, record.levelno)
            urgent = record.levelno >= logging.WARNING
            self._append_file(msg, levelno=record.levelno)
            batch_to_emit: list[tuple[str, str]] | None = None
            with self._buf_lock:
                if self._closed:
                    return
                self._pending.append((msg, kind))
                if urgent:
                    self._cancel_timer_locked()
                    batch_to_emit = self._pending
                    self._pending = []
                elif self._flush_timer is None:
                    timer = threading.Timer(self._flush_interval_sec, self.flush_ui)
                    timer.daemon = True
                    self._flush_timer = timer
                    timer.start()
            if batch_to_emit:
                self.bridge.batchEmitted.emit(batch_to_emit)
        except Exception:
            pass

    def flush_ui(self) -> int:
        """Immediately dispatch any buffered UI log records as a single batch and flush async file writes."""
        logger_ref: AsyncSessionLogger | None
        with self._file_lock:
            logger_ref = self._async_logger
        if logger_ref is not None:
            try:
                logger_ref.flush(timeout=1.0)
            except Exception:
                pass
        with self._buf_lock:
            self._cancel_timer_locked()
            if not self._pending:
                return 0
            batch = self._pending
            self._pending = []
        try:
            self.bridge.batchEmitted.emit(batch)
        except Exception:
            pass
        return len(batch)

    def _close_handle_locked(self) -> None:
        if self._async_logger is not None:
            try:
                self._async_logger.stop()
            except Exception:
                pass
            self._async_logger = None

    def rotate(self) -> Path:
        with self._file_lock:
            self._close_handle_locked()
            stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            current = self.log_file
            log_dir = _resolve_log_dir()
            candidate = log_dir / f"session_{stamp}.log"
            idx = 1
            while candidate.exists() or candidate == current:
                candidate = log_dir / f"session_{stamp}_{idx}.log"
                idx += 1
            self.log_file = candidate
            return candidate

    def close(self) -> None:
        with self._buf_lock:
            self._closed = True
            self._cancel_timer_locked()
            self._pending.clear()
        with self._file_lock:
            self._close_handle_locked()
        super().close()

    def _append_file(self, msg: str, *, levelno: int = logging.INFO) -> None:
        first_open = False
        logger_ref: AsyncSessionLogger | None = None
        with self._file_lock:
            if self._closed:
                return
            try:
                if self._async_logger is None:
                    self._async_logger = AsyncSessionLogger(self.log_file, flush_interval_sec=0.5)
                    self._async_logger.start()
                    first_open = True
                logger_ref = self._async_logger
                logger_ref.enqueue_line(msg, levelno=levelno)
            except Exception:
                self._close_handle_locked()
                return
        if first_open and logger_ref is not None:
            try:
                logger_ref.flush(timeout=1.0)
            except Exception:
                pass


_HIST_TITLE_ROLE = Qt.ItemDataRole.UserRole + 1
_HIST_SUB_ROLE = Qt.ItemDataRole.UserRole + 2
_HIST_COUNT_ROLE = Qt.ItemDataRole.UserRole + 3
_HIST_ERR_COUNT_ROLE = Qt.ItemDataRole.UserRole + 4
_HIST_WARN_COUNT_ROLE = Qt.ItemDataRole.UserRole + 5
_HIST_INFO_COUNT_ROLE = Qt.ItemDataRole.UserRole + 6

_HIST_CARD_HEIGHT = 50
_HIST_ITEM_HEIGHT = 55
_HIST_H_INSET = 6
_HIST_TOP_PAD = 2


class _DebugChip(QAbstractButton):
    """ProtocolChip-style soft-blue toggle pill for Debug mode inside a subtle tray."""

    def __init__(self, text: str = "Debug", *, active: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._label = text
        self._active = bool(active)
        self._hovered = False
        self.setText(text)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(22)
        fm = QFontMetrics(ui_font(8.3, bold=True))
        self.setFixedWidth(fm.horizontalAdvance(text) + 16)

    @property
    def active(self) -> bool:
        return self._active

    def set_active(self, active: bool) -> None:
        flag = bool(active)
        if self._active != flag:
            self._active = flag
            self.update()

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)

        if self._active:
            bg = QColor("#D5E7FA") if self._hovered else QColor("#DFECF9")
            border = QColor("#74A9DF") if self._hovered else QColor("#8EB4D8")
            fg = QColor("#2162A6")
            p.setPen(QPen(border, 1.0))
            p.setBrush(bg)
            p.drawRoundedRect(rect, 4.5, 4.5)
        else:
            if self._hovered:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor("#E6EAF0"))
                p.drawRoundedRect(rect, 4.5, 4.5)
            fg = QColor("#646C79")

        p.setFont(ui_font(8.3, bold=self._active))
        p.setPen(fg)
        p.drawText(QRectF(0, 0, self.width(), self.height()), Qt.AlignmentFlag.AlignCenter, self._label)


class _HistorySessionDelegate(QStyledItemDelegate):
    """Card row painter matching StreamListPanel's _StreamItemDelegate visual language."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._font_title = ui_font(9.0, bold=True)
        self._font_sub = ui_font(8.0)
        self._col_accent = QColor(ACCENT)
        self._col_text_primary = QColor(TEXT_PRIMARY)
        self._col_text_sub = QColor("#78808C")
        self._col_text_error = QColor(ERROR)
        self._col_text_warning = QColor(WARNING)
        self._col_chevron = QColor("#9AA3B0")
        self._col_sel_bg = QColor(ACCENT_SOFT)
        self._col_sel_hover_bg = QColor("#DFEEFC")
        self._col_sel_border = QColor("#9EC5EE")
        self._col_sel_hover_border = QColor("#7FB5EA")
        self._col_hover_bg = QColor("#F1F5FA")
        self._col_hover_border = QColor("#C8D6E8")
        self._col_idle_bg = QColor("#F8F9FB")
        self._col_idle_border = QColor("#E5E9F0")

    @staticmethod
    def _card_rect(item_rect: QRect) -> QRect:
        return QRect(
            item_rect.left() + _HIST_H_INSET,
            item_rect.top() + _HIST_TOP_PAD,
            max(0, item_rect.width() - _HIST_H_INSET * 2),
            _HIST_CARD_HEIGHT,
        )

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> QSize:
        return QSize(max(100, option.rect.width()), _HIST_ITEM_HEIGHT)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> None:
        if not index.isValid():
            return
        card = self._card_rect(option.rect)
        if card.width() <= 4 or card.height() <= 4:
            return

        is_hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        is_selected = bool(option.state & QStyle.StateFlag.State_Selected)
        title_text = str(index.data(_HIST_TITLE_ROLE) or index.data(Qt.ItemDataRole.DisplayRole) or "")
        count = int(index.data(_HIST_COUNT_ROLE) or 0)
        errs = int(index.data(_HIST_ERR_COUNT_ROLE) or 0)
        warns = int(index.data(_HIST_WARN_COUNT_ROLE) or 0)
        infos = int(index.data(_HIST_INFO_COUNT_ROLE) or 0)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        card_f = QRectF(card.left() + 0.5, card.top() + 0.5, card.width() - 1.0, card.height() - 1.0)
        if is_selected:
            bg = self._col_sel_hover_bg if is_hovered else self._col_sel_bg
            border = self._col_sel_hover_border if is_hovered else self._col_sel_border
            painter.setPen(QPen(border, 1.0))
            painter.setBrush(bg)
            painter.drawRoundedRect(card_f, RADIUS_SM, RADIUS_SM)
            painter.setPen(Qt.PenStyle.NoPen)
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

        # Right-side chevron indicator
        chev_x = card.right() - 14.0
        chev_cy = card.top() + card.height() / 2.0
        chev_col = self._col_accent if (is_hovered or is_selected) else self._col_chevron
        painter.setPen(QPen(chev_col, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        painter.drawLine(QPointF(chev_x - 2.5, chev_cy - 4.0), QPointF(chev_x + 2.0, chev_cy))
        painter.drawLine(QPointF(chev_x + 2.0, chev_cy), QPointF(chev_x - 2.5, chev_cy + 4.0))

        # Two-line text column (exact metrics matching _StreamItemDelegate)
        text_left = card.left() + 12
        text_right = card.right() - 26
        text_w = max(0, text_right - text_left)
        if text_w > 4:
            painter.setFont(self._font_title)
            painter.setPen(self._col_accent if is_selected else self._col_text_primary)
            fm_title = QFontMetrics(self._font_title)
            elided_title = fm_title.elidedText(title_text, Qt.TextElideMode.ElideRight, text_w)
            painter.drawText(
                QRect(text_left, card.top() + 6, text_w, 20),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextSingleLine,
                elided_title,
            )

            # Segmented colored subtitle: count (neutral) · E 错误 (red) · W 警告 (orange) · I 提示 (blue)
            painter.setFont(self._font_sub)
            fm_sub = QFontMetrics(self._font_sub)
            segments: list[tuple[str, QColor]] = [(f"{count} 条日志", self._col_text_sub)]
            if errs > 0:
                segments.append((" · ", self._col_text_sub))
                segments.append((f"{errs} 错误", self._col_text_error))
            if warns > 0:
                segments.append((" · ", self._col_text_sub))
                segments.append((f"{warns} 警告", self._col_text_warning))
            if infos > 0:
                segments.append((" · ", self._col_text_sub))
                segments.append((f"{infos} 提示", self._col_accent))

            x = text_left
            sub_y = card.top() + 26
            for seg_text, seg_col in segments:
                rem = text_right - x
                if rem <= 2:
                    break
                drawn = fm_sub.elidedText(seg_text, Qt.TextElideMode.ElideRight, rem)
                w = fm_sub.horizontalAdvance(drawn)
                painter.setPen(seg_col)
                painter.drawText(
                    QRect(x, sub_y, min(w + 2, rem), 18),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextSingleLine,
                    drawn,
                )
                x += w

        painter.restore()


class LogPanel(QWidget):
    """Bottom log drawer with 本次/历史 tabs, 3-in-1 filter badge shell, Debug toggle, and clear button."""

    MAX_LINES = 2000
    clearRequested = Signal(str)  # "current" | "history"
    verboseToggled = Signal(bool)
    deleteHistorySessionRequested = Signal(int)

    def __init__(self, parent: QWidget | None = None, *, verbose: bool = False):
        super().__init__(parent)
        self.setObjectName("LogPanel")
        self.setStyleSheet(f"QWidget#LogPanel {{ background-color: {BG_SURFACE}; }}")
        self._tab = "current"
        self._verbose = bool(verbose)
        self._history_loaded = False
        self._history_sessions: list[dict] = []
        self._selected_history_idx: int | None = None
        self._active_filter: str | None = None
        self._current_entries: deque[tuple[str, str]] = deque(maxlen=self.MAX_LINES)
        self._current_visible_kinds: deque[str | None] = deque(maxlen=self.MAX_LINES)
        self._history_entries: list[tuple[str, str]] = []
        self._counts = {"ERROR": 0, "WARNING": 0, "INFO": 0}
        self._formats: dict[str, QTextCharFormat] = {}
        for key, color_hex in (
            ("ERROR", ERROR),
            ("WARNING", WARNING),
            ("SUCCESS", SUCCESS),
            ("INFO", "#1B5FA7"),
            ("DEBUG", "#7A828E"),
        ):
            fmt = QTextCharFormat()
            fmt.setForeground(QColor(color_hex))
            self._formats[key] = fmt

        self._root_layout = QVBoxLayout(self)
        self._root_layout.setContentsMargins(5, 4, 5, 5)
        self._root_layout.setSpacing(6)

        # Header row
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(8)

        self._lbl_title = QLabel("日志", self)
        self._lbl_title.setFont(ui_font(10.0, bold=True))
        self._lbl_title.setStyleSheet(f"color: {TEXT_PRIMARY}; background: transparent;")
        header.addWidget(self._lbl_title)

        self._tab_toggle = SegmentedToggle([("current", "本次"), ("history", "历史")], height=26, parent=self)
        self._tab_toggle.changed.connect(self._on_tab_changed)
        header.addWidget(self._tab_toggle)

        header.addStretch(1)

        self._badges = LogBadgeBar(self)
        self._badges.filterChanged.connect(self._on_filter_changed)
        self._badges.setVisible(self._verbose)
        header.addWidget(self._badges)

        self._debug_tray = QWidget(self)
        self._debug_tray.setObjectName("DebugChipTray")
        self._debug_tray.setFixedHeight(26)
        self._debug_tray.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._debug_tray.setStyleSheet(
            f"QWidget#DebugChipTray {{ background-color: #F2F4F7; border: 1px solid #E2E6ED; border-radius: {RADIUS_SM}px; }}"
        )
        debug_tray_lay = QHBoxLayout(self._debug_tray)
        debug_tray_lay.setContentsMargins(2, 1, 2, 1)
        debug_tray_lay.setSpacing(0)
        self._btn_debug = _DebugChip("Debug", active=self._verbose, parent=self._debug_tray)
        self._btn_debug.setToolTip("开启后显示原始技术与调试日志（Debug），关闭时仅显示通俗易懂的运行记录")
        self._btn_debug.clicked.connect(self._on_debug_clicked)
        debug_tray_lay.addWidget(self._btn_debug)
        header.addWidget(self._debug_tray)

        self._btn_clear = RoundButton("清除", height=26, parent=self)
        self._btn_clear.setToolTip("清除当前视图的日志显示与日志文件")
        self._btn_clear.clicked.connect(lambda: self.clearRequested.emit(self._tab))
        header.addWidget(self._btn_clear)

        self._root_layout.addLayout(header)

        # White rounded log shell (1px inset preserves 8px CardFrame border; overlay scrollbar occupies 0px)
        shell = CardFrame(self)
        shell_lay = QVBoxLayout(shell)
        shell_lay.setContentsMargins(1, 1, 1, 1)
        shell_lay.setSpacing(0)

        # Sub-bar shown only when inspecting a selected history session
        self._history_nav = QWidget(shell)
        self._history_nav.setStyleSheet(
            f"background-color: #F8FAFC; border-bottom: 1px solid {DIVIDER_COLOR};"
        )
        nav_lay = QHBoxLayout(self._history_nav)
        nav_lay.setContentsMargins(8, 4, 8, 4)
        nav_lay.setSpacing(8)
        self._btn_history_back = RoundButton("← 返回列表", height=22, parent=self._history_nav)
        self._btn_history_back.clicked.connect(self._back_to_history_list)
        nav_lay.addWidget(self._btn_history_back)
        self._lbl_history_session = QLabel("", self._history_nav)
        self._lbl_history_session.setFont(ui_font(8.4, bold=True))
        self._lbl_history_session.setStyleSheet(f"color: {TEXT_SECONDARY}; background: transparent; border: none;")
        nav_lay.addWidget(self._lbl_history_session, 1)
        self._history_nav.setVisible(False)
        shell_lay.addWidget(self._history_nav)

        self._view_stack = QStackedWidget(shell)
        self._view_stack.setStyleSheet("QStackedWidget { background: transparent; }")

        # Page 0: Log text view (current session or selected history session)
        self._text = QPlainTextEdit(self._view_stack)
        self._text.setObjectName("LogText")
        self._text.setStyleSheet("QPlainTextEdit#LogText { background: transparent; border: none; }")
        self._text.viewport().setObjectName("LogTextViewport")
        self._text.viewport().setStyleSheet("QWidget#LogTextViewport { background: transparent; }")
        self._text.setReadOnly(True)
        self._text.setUndoRedoEnabled(False)
        self._text.setFont(mono_font(8.8) if self._verbose else ui_font(8.8))
        self._text.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self._text.setMaximumBlockCount(self.MAX_LINES * 2)
        self._text.setViewportMargins(8, 6, 8, 6)
        self._vbar_overlay = install_overlay_scrollbar(self._text)
        self._view_stack.addWidget(self._text)

        # Page 1: History sessions list (matches StreamListPanel card list styling)
        self._history_list = QListWidget(self._view_stack)
        self._history_list.setObjectName("HistoryLogList")
        self._history_list.setUniformItemSizes(True)
        self._history_list.setFrameShape(QFrame.Shape.NoFrame)
        self._history_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._history_list.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self._history_list.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        self._history_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._history_list.setMouseTracking(True)
        self._history_list.setSpacing(0)
        self._history_list.setViewportMargins(0, 2, 0, 2)
        self._history_list.setStyleSheet(
            "QListWidget#HistoryLogList { background: transparent; border: none; outline: none; }"
        )
        self._history_list.viewport().setObjectName("HistoryLogViewport")
        self._history_list.viewport().setStyleSheet(
            "QWidget#HistoryLogViewport { background: transparent; }"
        )
        self._history_list.viewport().setMouseTracking(True)
        self._history_list.viewport().setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self._history_list.viewport().setCursor(Qt.CursorShape.PointingHandCursor)
        self._history_delegate = _HistorySessionDelegate(self._history_list)
        self._history_list.setItemDelegate(self._history_delegate)
        self._history_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._history_list.customContextMenuRequested.connect(self._on_history_list_context_menu)
        self._history_list.itemClicked.connect(self._on_history_session_clicked)
        self._history_list_overlay = install_overlay_scrollbar(self._history_list)
        self._view_stack.addWidget(self._history_list)

        # Page 2: Empty history placeholder
        self._history_empty = QLabel("暂无历史日志记录", self._view_stack)
        self._history_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._history_empty.setFont(ui_font(8.8))
        self._history_empty.setStyleSheet(f"color: {TEXT_MUTED}; background: transparent;")
        self._view_stack.addWidget(self._history_empty)

        shell_lay.addWidget(self._view_stack, 1)
        self._root_layout.addWidget(shell, 1)

    def _on_debug_clicked(self) -> None:
        new_flag = not self._verbose
        self.set_verbose(new_flag)
        self.verboseToggled.emit(new_flag)

    def set_verbose(self, verbose: bool) -> None:
        """Toggle between user-friendly plain Chinese logs and full technical debug logs."""
        flag = bool(verbose)
        self._btn_debug.set_active(flag)
        if not flag and self._active_filter is not None:
            self._active_filter = None
            if hasattr(self._badges, "clear_filter"):
                self._badges.clear_filter()
        if self._verbose == flag:
            in_history_list = self._tab == "history" and self._selected_history_idx is None
            self._badges.setVisible(flag and not in_history_list)
            return
        self._verbose = flag
        self._rebuild_current_visible_counts()
        self._text.setFont(mono_font(8.8) if flag else ui_font(8.8))
        if self._tab == "history":
            self._rebuild_history_list()
        self._refill_view()

    def _rebuild_current_visible_counts(self) -> None:
        self._current_visible_kinds.clear()
        err = warn = info = 0
        for msg, kind in self._current_entries:
            if self._display_entry(msg, kind) is None:
                self._current_visible_kinds.append(None)
                continue
            bucket = kind if kind in ("ERROR", "WARNING") else "INFO"
            self._current_visible_kinds.append(bucket)
            if bucket == "ERROR":
                err += 1
            elif bucket == "WARNING":
                warn += 1
            else:
                info += 1
        self._counts = {"ERROR": err, "WARNING": warn, "INFO": info}

    def _display_entry(self, msg: str, kind: str) -> str | None:
        if self._verbose:
            return msg
        return format_friendly_log(msg, kind)

    def set_embedded_mode(self, embedded: bool) -> None:
        """Adjust outer margins and inline title depending on bottom-slot vs popup hosting."""
        if embedded:
            self._root_layout.setContentsMargins(5, 4, 5, 5)
            self._lbl_title.setVisible(True)
        else:
            self._root_layout.setContentsMargins(0, 0, 0, 0)
            self._lbl_title.setVisible(False)

    def content_minimum_size(self) -> QSize:
        """Return exact minimum size that keeps header controls and log viewport uncrushed."""
        m = self._root_layout.contentsMargins()
        parts: list[int] = []
        for w in (self._lbl_title, self._tab_toggle, self._badges, self._debug_tray, self._btn_clear):
            if not w.isHidden():
                parts.append(w.sizeHint().width())
        min_w = m.left() + m.right() + sum(parts) + max(0, len(parts) - 1) * 8 + 8
        min_h = m.top() + m.bottom() + 26 + 6 + 56
        return QSize(max(220, min_w), max(88, min_h))

    @property
    def current_tab(self) -> str:
        return self._tab

    def _format_for(self, kind: str, msg: str = "") -> QTextCharFormat:
        if kind == "ERROR":
            return self._formats["ERROR"]
        if kind == "WARNING":
            return self._formats["WARNING"]
        if "[DEBUG]" in msg:
            return self._formats["DEBUG"]
        if any(k in msg for k in _SUCCESS_LOG_KEYWORDS):
            return self._formats["SUCCESS"]
        return self._formats["INFO"]

    def append_current(self, msg: str, kind: str) -> None:
        self.append_batch([(msg, kind)])

    def append_batch(self, batch: list[tuple[str, str]]) -> None:
        if not batch:
            return
        visible: list[tuple[str, str]] = []
        maxlen = self._current_entries.maxlen or self.MAX_LINES
        for msg, kind in batch:
            if len(self._current_entries) >= maxlen and self._current_visible_kinds:
                evicted = self._current_visible_kinds[0]
                if evicted is not None:
                    self._counts[evicted] = max(0, self._counts.get(evicted, 0) - 1)
            self._current_entries.append((msg, kind))
            shown = self._display_entry(msg, kind)
            if shown is not None:
                bucket = kind if kind in ("ERROR", "WARNING") else "INFO"
                self._current_visible_kinds.append(bucket)
                self._counts[bucket] = self._counts.get(bucket, 0) + 1
                if self._tab == "current" and (self._active_filter is None or self._active_filter == kind):
                    visible.append((shown, kind))
            else:
                self._current_visible_kinds.append(None)

        if self._tab == "current":
            self._badges.set_counts(
                self._counts.get("ERROR", 0),
                self._counts.get("WARNING", 0),
                self._counts.get("INFO", 0),
            )
            if visible:
                self._append_lines_to_view(visible)

    def _sync_counts_for_entries(self, entries: list[tuple[str, str]]) -> None:
        err = warn = info = 0
        for msg, kind in entries:
            if self._display_entry(msg, kind) is None:
                continue
            if kind == "ERROR":
                err += 1
            elif kind == "WARNING":
                warn += 1
            else:
                info += 1
        self._counts = {"ERROR": err, "WARNING": warn, "INFO": info}
        self._badges.set_counts(err, warn, info)

    def clear_active_view(self, current_log_file: Path | None) -> None:
        if self._tab == "current":
            self._current_entries.clear()
            self._current_visible_kinds.clear()
            self._counts = {"ERROR": 0, "WARNING": 0, "INFO": 0}
            self._badges.set_counts(0, 0, 0)
            self._text.clear()
            _clear_log_files(mode="current", current_file=current_log_file)
        else:
            self._history_entries.clear()
            self._history_sessions.clear()
            self._selected_history_idx = None
            self._history_loaded = True
            self._badges.set_counts(0, 0, 0)
            self._text.clear()
            self._rebuild_history_list()
            self._refill_view()
            _clear_log_files(mode="history", current_file=current_log_file)

    def _on_tab_changed(self, key: str) -> None:
        self._tab = key
        if key == "history":
            self._selected_history_idx = None
            if not self._history_loaded:
                self._load_history()
            self._rebuild_history_list()
        self._refill_view()

    def _on_filter_changed(self, kind: str | None) -> None:
        self._active_filter = kind
        self._refill_view()

    def _load_history(self) -> None:
        self._history_loaded = True
        self._history_sessions = _load_history_log_sessions(max_sessions=40, lazy=True)
        if not self._history_sessions:
            lines = _load_recent_logs(max_lines=400)
            if lines:
                self._history_sessions = [
                    {
                        "title": "历史日志",
                        "lines": lines,
                        "loaded": True,
                        "count": len(lines),
                        "errors": sum(1 for ln in lines if _classify_level(ln) == "ERROR"),
                        "warnings": sum(1 for ln in lines if _classify_level(ln) == "WARNING"),
                    }
                ]

    @staticmethod
    def _format_bytes_brief(size_bytes: int) -> str:
        val = max(0, int(size_bytes))
        if val >= 1024 * 1024:
            return f"{val / (1024 * 1024):.1f} MB"
        if val >= 1024:
            return f"{val / 1024:.1f} KB"
        return f"{val} B"

    def _ensure_session_loaded(self, sess: dict) -> list[str]:
        if sess.get("loaded", True):
            return list(sess.get("lines") or [])
        src = str(sess.get("source_file") or "").strip()
        lines = _load_history_log_session_lines(src) if src else []
        sess["lines"] = lines
        sess["count"] = len(lines)
        sess["errors"] = sum(1 for ln in lines if _classify_level(ln) == "ERROR")
        sess["warnings"] = sum(1 for ln in lines if _classify_level(ln) == "WARNING")
        sess["loaded"] = True
        return lines

    def _session_display_counts(self, sess: dict) -> tuple[int, int, int, int]:
        if not sess.get("loaded", True):
            return 0, 0, 0, 0
        lines = sess.get("lines") or []
        if not lines:
            c = int(sess.get("count", 0))
            e = int(sess.get("errors", 0))
            w = int(sess.get("warnings", 0))
            return c, e, w, max(0, c - e - w)
        errs = warns = infos = 0
        for ln in lines:
            kind = _classify_level(str(ln))
            if self._display_entry(str(ln), kind) is None:
                continue
            if kind == "ERROR":
                errs += 1
            elif kind == "WARNING":
                warns += 1
            else:
                infos += 1
        return errs + warns + infos, errs, warns, infos

    def _rebuild_history_list(self) -> None:
        self._history_list.clear()
        for idx, sess in enumerate(self._history_sessions):
            title = str(sess.get("title") or f"历史会话 #{idx + 1}")
            if not sess.get("loaded", True):
                sz = self._format_bytes_brief(int(sess.get("size_bytes", 0)))
                sub_text = f"{sz} · 点击加载详情"
                count = errs = warns = infos = 0
            else:
                count, errs, warns, infos = self._session_display_counts(sess)
                meta_parts = [f"{count} 条日志"]
                if errs:
                    meta_parts.append(f"{errs} 错误")
                if warns:
                    meta_parts.append(f"{warns} 警告")
                if infos:
                    meta_parts.append(f"{infos} 提示")
                sub_text = " · ".join(meta_parts)
            li = QListWidgetItem(f"{title} · {sub_text}")
            li.setData(Qt.ItemDataRole.UserRole, idx)
            li.setData(_HIST_TITLE_ROLE, title)
            li.setData(_HIST_SUB_ROLE, sub_text)
            li.setData(_HIST_COUNT_ROLE, count)
            li.setData(_HIST_ERR_COUNT_ROLE, errs)
            li.setData(_HIST_WARN_COUNT_ROLE, warns)
            li.setData(_HIST_INFO_COUNT_ROLE, infos)
            li.setToolTip(f"{title}\n{sub_text}\n点击查看日志详情，右键可删除")
            self._history_list.addItem(li)

    def _on_history_list_context_menu(self, pos) -> None:
        item = self._history_list.itemAt(pos)
        if item is None:
            return
        idx = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(idx, int) or idx < 0 or idx >= len(self._history_sessions):
            return
        menu = QMenu(self)
        act_del = menu.addAction("删除")
        chosen = menu.exec(self._history_list.viewport().mapToGlobal(pos))
        if chosen is act_del:
            self.deleteHistorySessionRequested.emit(idx)

    def history_session_title(self, idx: int) -> str:
        if 0 <= idx < len(self._history_sessions):
            return str(self._history_sessions[idx].get("title") or f"历史会话 #{idx + 1}")
        return f"历史会话 #{idx + 1}"

    def delete_history_session(self, idx: int) -> bool:
        if not (0 <= idx < len(self._history_sessions)):
            return False
        self._history_sessions.pop(idx)
        if self._selected_history_idx == idx:
            self._selected_history_idx = None
        elif self._selected_history_idx is not None and self._selected_history_idx > idx:
            self._selected_history_idx -= 1
        _save_history_log_sessions(self._history_sessions)
        self._rebuild_history_list()
        self._refill_view()
        return True

    def _on_history_session_clicked(self, item: QListWidgetItem) -> None:
        idx = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(idx, int) or idx < 0 or idx >= len(self._history_sessions):
            return
        self._selected_history_idx = idx
        sess = self._history_sessions[idx]
        was_lazy = not sess.get("loaded", True)
        lines = self._ensure_session_loaded(sess)
        if was_lazy:
            self._rebuild_history_list()
        self._history_entries = [(ln, _classify_level(ln)) for ln in lines]
        self._lbl_history_session.setText(f"{sess.get('title', '历史会话')}（{len(lines)} 条）")
        self._refill_view()

    def _back_to_history_list(self) -> None:
        self._selected_history_idx = None
        self._refill_view()

    def _refill_view(self) -> None:
        if self._tab == "history" and self._selected_history_idx is None:
            self._history_nav.setVisible(False)
            self._badges.setVisible(False)
            self._btn_clear.setText("删除全部")
            self._btn_clear.setToolTip("删除全部历史日志")
            self._view_stack.setCurrentIndex(1 if self._history_sessions else 2)
            return

        self._badges.setVisible(self._verbose)
        self._btn_clear.setText("清除")
        self._btn_clear.setToolTip("清除当前视图的日志显示与日志文件")
        self._history_nav.setVisible(self._tab == "history" and self._selected_history_idx is not None)
        self._view_stack.setCurrentIndex(0)

        entries = list(self._current_entries) if self._tab == "current" else self._history_entries
        self._sync_counts_for_entries(entries)

        self._text.setUpdatesEnabled(False)
        try:
            self._text.clear()
            cursor = self._text.textCursor()
            cursor.movePosition(QTextCursor.MoveOperation.End)
            cursor.beginEditBlock()
            first = True
            for msg, kind in entries:
                if self._active_filter is not None and self._active_filter != kind:
                    continue
                shown = self._display_entry(msg, kind)
                if shown is None:
                    continue
                cursor.setCharFormat(self._format_for(kind, msg))
                cursor.insertText(shown if first else "\n\n" + shown)
                first = False
            cursor.endEditBlock()
        finally:
            self._text.setUpdatesEnabled(True)
        sb = self._text.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _append_lines_to_view(self, lines: list[tuple[str, str]], *, scroll: bool = True) -> None:
        sb = self._text.verticalScrollBar()
        at_bottom = sb.value() >= sb.maximum() - 4
        cursor = self._text.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        has_content = self._text.document().characterCount() > 1
        cursor.beginEditBlock()
        for msg, kind in lines:
            cursor.setCharFormat(self._format_for(kind, msg))
            cursor.insertText("\n\n" + msg if has_content else msg)
            has_content = True
        cursor.endEditBlock()
        if scroll and at_bottom:
            sb.setValue(sb.maximum())

    def _append_line_to_view(self, msg: str, kind: str, *, scroll: bool = True) -> None:
        self._append_lines_to_view([(msg, kind)], scroll=scroll)
