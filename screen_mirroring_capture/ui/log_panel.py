"""Collapsible log panel with level-filter badges, session/history tabs, and disk persistence."""

from __future__ import annotations

import logging
import threading
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import TextIO

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QColor, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPlainTextEdit, QVBoxLayout, QWidget

from ..storage import LOG_DIR, _clear_log_files, _load_recent_logs
from .controls import CardFrame, LogBadgeBar, RoundButton, SegmentedToggle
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


class QtLogHandler(logging.Handler):
    """Thread-safe logging handler with persistent file handle and Qt signal bridge."""

    def __init__(self) -> None:
        super().__init__()
        self.bridge = _LogBridge()
        self._file_lock = threading.Lock()
        self._fh: TextIO | None = None
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self.log_file = LOG_DIR / f"session_{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}.log"

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            if "Using proactor:" in msg:
                return
            if len(msg) > 8192:
                msg = msg[:8192] + "\n...(日志过长已截断)"
            kind = _classify_level(msg, record.levelno)
            self._append_file(msg)
            self.bridge.recordEmitted.emit(msg, kind)
        except Exception:
            pass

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
        self.setStyleSheet(f"background-color: {BG_SURFACE};")
        self._tab = "current"
        self._history_loaded = False
        self._active_filter: str | None = None
        self._current_entries: deque[tuple[str, str]] = deque(maxlen=self.MAX_LINES)
        self._history_entries: list[tuple[str, str]] = []
        self._counts = {"ERROR": 0, "WARNING": 0, "INFO": 0}

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 4, 10, 8)
        root.setSpacing(6)

        # Header row
        header = QHBoxLayout()
        header.setContentsMargins(2, 0, 2, 0)
        header.setSpacing(8)

        lbl_title = QLabel("日志", self)
        lbl_title.setFont(ui_font(11.0, bold=False))
        header.addWidget(lbl_title)

        self._tab_toggle = SegmentedToggle([("current", "本次"), ("history", "历史")], height=24, parent=self)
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

        root.addLayout(header)

        # White rounded log shell
        shell = CardFrame(self)
        shell_lay = QVBoxLayout(shell)
        shell_lay.setContentsMargins(4, 4, 4, 4)
        shell_lay.setSpacing(0)

        self._text = QPlainTextEdit(shell)
        self._text.setReadOnly(True)
        self._text.setUndoRedoEnabled(False)
        self._text.setFont(mono_font(8.8))
        self._text.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        self._text.setMaximumBlockCount(self.MAX_LINES)
        shell_lay.addWidget(self._text)

        root.addWidget(shell, 1)

    @property
    def current_tab(self) -> str:
        return self._tab

    def append_current(self, msg: str, kind: str) -> None:
        if len(self._current_entries) == self._current_entries.maxlen:
            _, oldest_kind = self._current_entries[0]
            if oldest_kind in self._counts and self._counts[oldest_kind] > 0:
                self._counts[oldest_kind] -= 1
        self._current_entries.append((msg, kind))
        if kind in self._counts:
            self._counts[kind] += 1

        if self._tab == "current":
            self._badges.set_counts(self._counts["ERROR"], self._counts["WARNING"], self._counts["INFO"])
            if self._active_filter is None or self._active_filter == kind:
                self._append_line_to_view(msg, kind)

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
                    fmt = QTextCharFormat()
                    fmt.setForeground(_color_for_kind(kind, msg))
                    cursor.setCharFormat(fmt)
                    cursor.insertText(msg if first else "\n" + msg)
                    first = False
            cursor.endEditBlock()
        finally:
            self._text.setUpdatesEnabled(True)
        sb = self._text.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _append_line_to_view(self, msg: str, kind: str, *, scroll: bool = True) -> None:
        sb = self._text.verticalScrollBar()
        at_bottom = sb.value() >= sb.maximum() - 4
        cursor = self._text.textCursor()
        cursor.movePosition(QTextCursor.End)
        fmt = QTextCharFormat()
        fmt.setForeground(_color_for_kind(kind, msg))
        cursor.setCharFormat(fmt)
        if self._text.document().characterCount() > 1:
            cursor.insertText("\n" + msg)
        else:
            cursor.insertText(msg)
        if scroll and at_bottom:
            sb.setValue(sb.maximum())
