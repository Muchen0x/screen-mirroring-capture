"""Collapsible log panel with level-filter badges, session/history tabs, and disk persistence."""

from __future__ import annotations

import logging
import threading
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import TextIO

from PySide6.QtCore import QObject, QSize, Qt, Signal
from PySide6.QtGui import QColor, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPlainTextEdit, QVBoxLayout, QWidget

from ..storage import LOG_DIR, _clear_log_files, _load_recent_logs
from .controls import CardFrame, LogBadgeBar, RoundButton, SegmentedToggle, install_overlay_scrollbar
from .theme import (
    ACCENT,
    BG_SURFACE,
    ERROR,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    WARNING,
    mono_font,
    ui_font,
)


def _classify_level(msg: str, levelno: int | None = None) -> str:
    if levelno is not None:
        if levelno >= logging.ERROR:
            return "ERROR"
        if levelno >= logging.WARNING:
            return "WARNING"
        return "INFO"
    if "[ERROR]" in msg or "[CRITICAL]" in msg:
        return "ERROR"
    if "[WARNING]" in msg or "[WARN]" in msg:
        return "WARNING"
    return "INFO"


def _color_for_kind(kind: str, msg: str = "") -> QColor:
    if kind == "ERROR":
        return QColor(ERROR)
    if kind == "WARNING":
        return QColor(WARNING)
    if "[DEBUG]" in msg:
        return QColor(TEXT_SECONDARY)
    return QColor(TEXT_PRIMARY)


class _LogBridge(QObject):
    recordEmitted = Signal(str, str)  # (formatted_msg, kind)
    batchEmitted = Signal(list)       # list[tuple[str, str]]


class QtLogHandler(logging.Handler):
    """Thread-safe logging handler with persistent file handle and batched UI dispatch."""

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
        self._fh: TextIO | None = None
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self.log_file = LOG_DIR / f"session_{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}.log"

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
            self._append_file(msg)
            urgent = record.levelno >= logging.WARNING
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
        """Immediately dispatch any buffered UI log records as a single batch."""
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
        if self._fh is not None:
            try:
                self._fh.flush()
            except Exception:
                pass
            try:
                self._fh.close()
            except Exception:
                pass
            self._fh = None

    def rotate(self) -> Path:
        with self._file_lock:
            self._close_handle_locked()
            stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            current = self.log_file
            candidate = LOG_DIR / f"session_{stamp}.log"
            idx = 1
            while candidate.exists() or candidate == current:
                candidate = LOG_DIR / f"session_{stamp}_{idx}.log"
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

    def _append_file(self, msg: str) -> None:
        with self._file_lock:
            try:
                if self._fh is None or self._fh.closed:
                    self.log_file.parent.mkdir(parents=True, exist_ok=True)
                    self._fh = open(self.log_file, "a", encoding="utf-8")
                self._fh.write(msg + "\n")
                self._fh.flush()
            except Exception:
                self._close_handle_locked()


class LogPanel(QWidget):
    """Bottom log drawer with 本次/历史 tabs, 3-in-1 filter badge shell, and clear button."""

    MAX_LINES = 2000
    clearRequested = Signal(str)  # "current" | "history"

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("LogPanel")
        self.setStyleSheet(f"QWidget#LogPanel {{ background-color: {BG_SURFACE}; }}")
        self._tab = "current"
        self._history_loaded = False
        self._active_filter: str | None = None
        self._current_entries: deque[tuple[str, str]] = deque(maxlen=self.MAX_LINES)
        self._history_entries: list[tuple[str, str]] = []
        self._counts = {"ERROR": 0, "WARNING": 0, "INFO": 0}
        self._formats: dict[str, QTextCharFormat] = {}
        for key, color_hex in (
            ("ERROR", ERROR),
            ("WARNING", WARNING),
            ("DEBUG", TEXT_SECONDARY),
            ("INFO", TEXT_PRIMARY),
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
        header.addWidget(self._badges)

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

        self._text = QPlainTextEdit(shell)
        self._text.setObjectName("LogText")
        self._text.setStyleSheet("QPlainTextEdit#LogText { background: transparent; border: none; }")
        self._text.viewport().setObjectName("LogTextViewport")
        self._text.viewport().setStyleSheet("QWidget#LogTextViewport { background: transparent; }")
        self._text.setReadOnly(True)
        self._text.setUndoRedoEnabled(False)
        self._text.setFont(mono_font(8.8))
        self._text.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        self._text.setMaximumBlockCount(self.MAX_LINES)
        self._text.setViewportMargins(8, 6, 8, 6)
        self._vbar_overlay = install_overlay_scrollbar(self._text)
        shell_lay.addWidget(self._text)

        self._root_layout.addWidget(shell, 1)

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
        for w in (self._lbl_title, self._tab_toggle, self._badges, self._btn_clear):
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
        return self._formats["INFO"]

    def append_current(self, msg: str, kind: str) -> None:
        self.append_batch([(msg, kind)])

    def append_batch(self, batch: list[tuple[str, str]]) -> None:
        if not batch:
            return
        visible: list[tuple[str, str]] = []
        for msg, kind in batch:
            if len(self._current_entries) == self._current_entries.maxlen:
                _, oldest_kind = self._current_entries[0]
                if oldest_kind in self._counts and self._counts[oldest_kind] > 0:
                    self._counts[oldest_kind] -= 1
            self._current_entries.append((msg, kind))
            if kind in self._counts:
                self._counts[kind] += 1
            if self._tab == "current" and (self._active_filter is None or self._active_filter == kind):
                visible.append((msg, kind))

        if self._tab == "current":
            self._badges.set_counts(self._counts["ERROR"], self._counts["WARNING"], self._counts["INFO"])
            if visible:
                self._append_lines_to_view(visible)

    def clear_active_view(self, current_log_file: Path | None) -> None:
        if self._tab == "current":
            self._current_entries.clear()
            self._counts = {"ERROR": 0, "WARNING": 0, "INFO": 0}
            self._badges.set_counts(0, 0, 0)
            self._text.clear()
            _clear_log_files(mode="current", current_file=current_log_file)
        else:
            self._history_entries.clear()
            self._history_loaded = True
            self._badges.set_counts(0, 0, 0)
            self._text.clear()
            _clear_log_files(mode="history", current_file=current_log_file)

    def _on_tab_changed(self, key: str) -> None:
        self._tab = key
        if key == "history" and not self._history_loaded:
            self._load_history()
        self._refill_view()

    def _on_filter_changed(self, kind: str | None) -> None:
        self._active_filter = kind
        self._refill_view()

    def _load_history(self) -> None:
        self._history_loaded = True
        lines = _load_recent_logs(max_lines=400)
        self._history_entries = [(ln, _classify_level(ln)) for ln in lines]

    def _refill_view(self) -> None:
        entries = list(self._current_entries) if self._tab == "current" else self._history_entries
        err = sum(1 for _, k in entries if k == "ERROR")
        warn = sum(1 for _, k in entries if k == "WARNING")
        info = sum(1 for _, k in entries if k == "INFO")
        self._badges.set_counts(err, warn, info)

        self._text.setUpdatesEnabled(False)
        try:
            self._text.clear()
            cursor = self._text.textCursor()
            cursor.movePosition(QTextCursor.End)
            cursor.beginEditBlock()
            first = True
            for msg, kind in entries:
                if self._active_filter is None or self._active_filter == kind:
                    cursor.setCharFormat(self._format_for(kind, msg))
                    cursor.insertText(msg if first else "\n" + msg)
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
        cursor.movePosition(QTextCursor.End)
        has_content = self._text.document().characterCount() > 1
        cursor.beginEditBlock()
        for msg, kind in lines:
            cursor.setCharFormat(self._format_for(kind, msg))
            cursor.insertText("\n" + msg if has_content else msg)
            has_content = True
        cursor.endEditBlock()
        if scroll and at_bottom:
            sb.setValue(sb.maximum())

    def _append_line_to_view(self, msg: str, kind: str, *, scroll: bool = True) -> None:
        self._append_lines_to_view([(msg, kind)], scroll=scroll)
