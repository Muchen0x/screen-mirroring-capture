"""Virtualized Media Stream List workbench (本次 | 历史 | 录制) with hover quick actions."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable
from urllib.parse import urlsplit

from PySide6.QtCore import (
    QAbstractListModel,
    QEvent,
    QFileSystemWatcher,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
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
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QProgressBar,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from ..storage import _IPC_MODE_HINT, IPC_MODE_LABELS, IPC_MODE_QUEUE
from .controls import CardFrame, IconButton, RoundButton, SegmentedToggle, install_overlay_scrollbar
from .theme import (
    ACCENT,
    ACCENT_SOFT,
    DIVIDER_COLOR,
    ERROR,
    RADIUS,
    RADIUS_SM,
    SUCCESS,
    TEXT_BUTTON,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    WARNING,
    draw_vector_icon,
    ui_font,
    wrap_url_lines,
)

# Model roles
ITEM_ROLE = Qt.ItemDataRole.UserRole + 1
UID_ROLE = Qt.ItemDataRole.UserRole + 2
IS_HISTORY_ROLE = Qt.ItemDataRole.UserRole + 3
SELECTED_ROLE = Qt.ItemDataRole.UserRole + 4
DISPLAY_TITLE_ROLE = Qt.ItemDataRole.UserRole + 5
DISPLAY_SUB_ROLE = Qt.ItemDataRole.UserRole + 6
HAS_REMARK_ROLE = Qt.ItemDataRole.UserRole + 7
TAB_ROLE = Qt.ItemDataRole.UserRole + 8
FILE_MISSING_ROLE = Qt.ItemDataRole.UserRole + 9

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

_RECORDED_ACTIONS: tuple[_ActionSpec, ...] = (
    _ActionSpec("open_folder", "folder", "打开文件所在目录", ACCENT, ACCENT),
    _ActionSpec("play", "play", "立即播放", ACCENT, ACCENT),
    _ActionSpec("copy", "copy", "复制链接", TEXT_BUTTON, TEXT_PRIMARY),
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


_FILE_STATUS_LOCK = threading.Lock()
_SHARED_FILE_EXISTS: dict[str, bool] = {}


def _probe_file_exists_and_cache(out_path: str) -> bool:
    try:
        exists = Path(out_path).is_file()
    except OSError:
        exists = False
    with _FILE_STATUS_LOCK:
        _SHARED_FILE_EXISTS[out_path] = exists
    return exists


def _cached_file_exists(out_path: str) -> bool | None:
    with _FILE_STATUS_LOCK:
        return _SHARED_FILE_EXISTS.get(out_path)


def _recorded_file_status(item: dict, *, allow_disk_probe: bool = True) -> tuple[str, bool]:
    """Return (output_path, exists) for a recorded item.

    When *allow_disk_probe* is False (model paint / data fast path), reads purely
    from the in-memory cache so the Qt UI thread executes zero synchronous stat() calls.
    """
    if not item.get("recorded"):
        return "", True
    out_path = str(item.get("output") or "").strip()
    if not out_path:
        return "", False
    if not allow_disk_probe:
        cached = _cached_file_exists(out_path)
        return out_path, (True if cached is None else cached)
    return out_path, _probe_file_exists_and_cache(out_path)


class RecordingFileStatusCache(QObject):
    """Background file-existence watcher for recorded stream cards (zero UI-thread stat() on paint)."""

    statusChanged = Signal(object)  # emits set[str] of paths whose status changed
    _batchReady = Signal(object)  # internal cross-thread bridge: dict[str, bool]

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._watched_paths: set[str] = set()
        self._watched_dirs: set[str] = set()
        self._watcher = QFileSystemWatcher(self)
        self._watcher.directoryChanged.connect(self._on_dir_changed)
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(200)
        self._debounce.timeout.connect(self._recheck_watched)
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="smc-file-stat")
        self._closed = False
        self._batchReady.connect(self._apply_batch_results)

    def watch_paths(self, paths: Iterable[str]) -> None:
        clean = {str(p).strip() for p in paths if str(p or "").strip()}
        self._watched_paths = clean
        new_dirs = {str(Path(p).parent) for p in clean if Path(p).parent.is_dir()}
        to_remove = self._watched_dirs - new_dirs
        to_add = new_dirs - self._watched_dirs
        if to_remove:
            self._watcher.removePaths(list(to_remove))
            self._watched_dirs -= to_remove
        if to_add:
            added = self._watcher.addPaths(list(to_add))
            self._watched_dirs |= (to_add - set(added))
        if clean:
            self._submit_probe(list(clean))

    def _on_dir_changed(self, _dir_path: str) -> None:
        if not self._closed and self._watched_paths:
            self._debounce.start()

    def _recheck_watched(self) -> None:
        if not self._closed and self._watched_paths:
            self._submit_probe(list(self._watched_paths))

    def _submit_probe(self, paths: list[str]) -> None:
        if self._closed or not paths:
            return

        def _worker() -> None:
            results: dict[str, bool] = {}
            for p in paths:
                if self._closed:
                    return
                try:
                    results[p] = Path(p).is_file()
                except OSError:
                    results[p] = False
            if not self._closed:
                try:
                    self._batchReady.emit(results)
                except RuntimeError:
                    pass

        try:
            self._pool.submit(_worker)
        except RuntimeError:
            pass

    def _apply_batch_results(self, results: dict[str, bool]) -> None:
        changed: set[str] = set()
        with _FILE_STATUS_LOCK:
            for p, exists in results.items():
                prev = _SHARED_FILE_EXISTS.get(p)
                _SHARED_FILE_EXISTS[p] = exists
                if prev is None or prev != exists:
                    changed.add(p)
        if changed:
            self.statusChanged.emit(changed)

    def shutdown(self) -> None:
        self._closed = True
        self._debounce.stop()
        self._pool.shutdown(wait=False, cancel_futures=True)


def _format_stream_info_summary(item: dict) -> str:
    """Build a compact stream metadata summary line for tooltips."""
    parts: list[str] = []
    res = str(item.get("resolution") or "").strip()
    dur = str(item.get("duration") or "").strip()
    fmt = str(item.get("format") or "").strip()
    codec = str(item.get("codec") or item.get("vcodec") or "").strip()
    fps = str(item.get("fps") or "").strip()
    bitrate = str(item.get("bitrate") or "").strip()
    if res and res != "未知":
        parts.append(res)
    if dur and dur != "未知":
        parts.append(dur)
    if codec and codec != "未知":
        parts.append(codec)
    if fps and fps != "未知":
        parts.append(fps if fps.lower().endswith("fps") else f"{fps}fps")
    if bitrate and bitrate != "未知":
        parts.append(bitrate)
    if fmt and fmt != "未知":
        parts.append(fmt)
    return " · ".join(parts)


def format_item_tooltip(item: dict, *, allow_disk_probe: bool = True) -> str:
    """Format multi-line tooltip with remark, local path/status, stream info, timestamp, and URL last."""
    url = item.get("url", "")
    remark = (item.get("remark") or "").strip()
    time_str = (item.get("time") or "").strip()
    is_pending = bool(item.get("pending", False))
    tip_lines: list[str] = []
    if remark:
        tip_lines.append(f"备注：{remark}")
    if is_pending:
        tip_lines.append("状态：待录制")
        out_path = str(item.get("output") or "").strip()
        if out_path:
            tip_lines.append(f"本地：{out_path}")
    elif item.get("recorded"):
        out_path, exists = _recorded_file_status(item, allow_disk_probe=allow_disk_probe)
        if out_path:
            status_suffix = "" if exists else "（文件不存在或已移动）"
            tip_lines.append(f"本地：{out_path}{status_suffix}")
        else:
            tip_lines.append("本地：未记录文件路径")
    stream_info = _format_stream_info_summary(item)
    if stream_info:
        tip_lines.append(f"流信息：{stream_info}")
    if time_str:
        tip_lines.append(f"时间：{time_str}")
    if url:
        tip_lines.append(wrap_url_lines(url))
    return "\n".join(tip_lines)


def _format_row_display(
    item: dict,
    *,
    tab_key: str = "recorded",
    allow_disk_probe: bool = False,
) -> tuple[str, str, bool]:
    """Compute (title_text, sub_text, has_remark) lazily for visible rows without UI-thread stat()."""
    url = item.get("url", "")
    remark = (item.get("remark") or "").strip()
    has_remark = bool(remark)
    time_str = (item.get("time") or "").strip()
    dur = (item.get("duration") or "").strip()
    res = (item.get("resolution") or "").strip()
    recorded = bool(item.get("recorded", False))
    is_pending = bool(item.get("pending", False))

    if is_pending:
        out_path = str(item.get("output") or "").strip()
        file_name = Path(out_path).name if out_path else ""
        title_text = file_name or remark or _shorten_url(url, 52)
        meta_parts: list[str] = ["待录制"]
        if remark and file_name:
            meta_parts.append(remark)
        if dur and dur != "未知":
            meta_parts.append(dur)
        return title_text, " · ".join(meta_parts), bool(file_name or has_remark)

    if recorded and tab_key == "recorded":
        out_path, exists = _recorded_file_status(item, allow_disk_probe=allow_disk_probe)
        file_name = Path(out_path).name if out_path else ""
        title_text = file_name or remark or _shorten_url(url, 52)
        meta_parts = []
        if not exists:
            meta_parts.append("文件缺失")
        if remark and file_name:
            meta_parts.append(remark)
        if time_str:
            meta_parts.append(time_str)
        if res:
            meta_parts.append(res)
        if dur and dur != "未知":
            meta_parts.append(dur)
        if not meta_parts and url:
            meta_parts.append(_shorten_url(url, 38))
        return title_text, " · ".join(meta_parts), bool(file_name or has_remark)

    title_text = remark if remark else _shorten_url(url, 52)
    meta_parts = []
    if time_str:
        meta_parts.append(time_str)
    if res:
        meta_parts.append(res)
    if dur and dur != "未知":
        meta_parts.append(dur)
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
        self._tab_key: str = "queue"
        self._selected_url: str = ""
        self._selected_uid: str = ""
        self._display_cache: dict[int, tuple[bool, tuple[str, str, bool]]] = {}
        self._tooltip_cache: dict[int, tuple[bool, str]] = {}
        self._file_status_cache = RecordingFileStatusCache(self)
        self._file_status_cache.statusChanged.connect(self._on_file_status_changed)

    def _on_file_status_changed(self, changed_paths: set[str]) -> None:
        if not self._items or not changed_paths:
            return
        affected: list[int] = []
        for row, it in enumerate(self._items):
            if it.get("recorded") and str(it.get("output") or "").strip() in changed_paths:
                self._display_cache.pop(row, None)
                self._tooltip_cache.pop(row, None)
                affected.append(row)
        if affected:
            self.dataChanged.emit(
                self.index(min(affected)),
                self.index(max(affected)),
                [DISPLAY_TITLE_ROLE, DISPLAY_SUB_ROLE, HAS_REMARK_ROLE, FILE_MISSING_ROLE, Qt.ItemDataRole.ToolTipRole],
            )

    @property
    def is_history(self) -> bool:
        return self._is_history

    @property
    def tab_key(self) -> str:
        return self._tab_key

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:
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

    def _first_url_match_row(self) -> int:
        if not self._selected_url:
            return -1
        for idx, it in enumerate(self._items):
            if it.get("url", "") == self._selected_url:
                return idx
        return -1

    def is_row_selected(self, row: int) -> bool:
        item = self.item_at(row)
        if item is None:
            return False
        if self._selected_uid:
            return _item_uid(item, is_history=self._is_history, fallback_idx=row) == self._selected_uid
        if not self._selected_url or item.get("url", "") != self._selected_url:
            return False
        return row == self._first_url_match_row()

    def set_items(
        self,
        items: list[dict],
        *,
        is_history: bool,
        selected_url: str,
        selected_uid: str,
        tab_key: str = "",
    ) -> None:
        self.beginResetModel()
        self._items = items
        self._is_history = is_history
        self._tab_key = tab_key or ("history" if is_history else "queue")
        self._selected_url = selected_url
        self._selected_uid = selected_uid
        self._display_cache.clear()
        self._tooltip_cache.clear()
        self.endResetModel()
        rec_paths = [
            str(it.get("output") or "").strip()
            for it in items
            if it.get("recorded") and str(it.get("output") or "").strip()
        ]
        self._file_status_cache.watch_paths(rec_paths)

    def set_selected(self, url: str, uid: str = "") -> None:
        if self._selected_url == url and self._selected_uid == uid:
            return
        self._selected_url = url
        self._selected_uid = uid
        count = len(self._items)
        if count > 0:
            self.dataChanged.emit(self.index(0), self.index(count - 1), [SELECTED_ROLE])

    def _row_exists_flag(self, item: dict) -> bool:
        if not item.get("recorded"):
            return True
        _, exists = _recorded_file_status(item, allow_disk_probe=False)
        return exists

    def _get_display(self, row: int) -> tuple[str, str, bool]:
        item = self._items[row]
        if item.get("pending"):
            return _format_row_display(item, tab_key=self._tab_key, allow_disk_probe=False)
        exists_flag = self._row_exists_flag(item)
        cached = self._display_cache.get(row)
        if cached is not None and cached[0] == exists_flag:
            return cached[1]
        meta = _format_row_display(item, tab_key=self._tab_key, allow_disk_probe=False)
        self._display_cache[row] = (exists_flag, meta)
        return meta

    def _get_tooltip(self, row: int) -> str:
        item = self._items[row]
        if item.get("pending"):
            return format_item_tooltip(item, allow_disk_probe=False)
        exists_flag = self._row_exists_flag(item)
        cached = self._tooltip_cache.get(row)
        if cached is not None and cached[0] == exists_flag:
            return cached[1]
        tip = format_item_tooltip(item, allow_disk_probe=False)
        self._tooltip_cache[row] = (exists_flag, tip)
        return tip

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = int(Qt.ItemDataRole.DisplayRole)):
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
        if role in (Qt.ItemDataRole.DisplayRole, DISPLAY_TITLE_ROLE):
            return self._get_display(row)[0]
        if role == DISPLAY_SUB_ROLE:
            return self._get_display(row)[1]
        if role == HAS_REMARK_ROLE:
            return self._get_display(row)[2]
        if role == TAB_ROLE:
            return self._tab_key
        if role == FILE_MISSING_ROLE:
            item = self._items[row]
            if not item.get("recorded"):
                return False
            return not self._row_exists_flag(item)
        if role == Qt.ItemDataRole.ToolTipRole:
            return self._get_tooltip(row)
        return None


class _StreamItemDelegate(QStyledItemDelegate):
    """Custom virtualized row painter with hover-revealed vector action buttons."""

    def __init__(self, view: _StreamListView):
        super().__init__(view)
        self._view = view
        self._recording_active: bool = False
        self._font_title = ui_font(9.0, bold=False)
        self._font_title_bold = ui_font(9.0, bold=True)
        self._font_sub = ui_font(8.0)

        # Pre-allocated colors & pens to avoid per-paint allocations
        self._col_accent = QColor(ACCENT)
        self._col_text_primary = QColor(TEXT_PRIMARY)
        self._col_text_sub = QColor("#78808C")
        self._col_text_warning = QColor(WARNING)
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
            for spec in (*_QUEUE_ACTIONS, *_HISTORY_ACTIONS, *_RECORDED_ACTIONS)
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
    def action_rects(
        cls,
        item_rect: QRect,
        is_history: bool,
        tab_key: str = "",
        *,
        hide_record: bool = False,
    ) -> list[tuple[_ActionSpec, QRect]]:
        if tab_key == "recorded":
            specs = _RECORDED_ACTIONS
        else:
            specs = _HISTORY_ACTIONS if is_history else _QUEUE_ACTIONS
        if hide_record and tab_key == "recorded":
            specs = tuple(s for s in specs if s.key != "record")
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

    def hit_action(self, item_rect: QRect, pos: QPoint, is_history: bool, tab_key: str = "") -> _ActionSpec | None:
        for spec, rect in self.action_rects(
            item_rect,
            is_history,
            tab_key,
            hide_record=self._recording_active,
        ):
            if rect.contains(pos):
                return spec
        return None

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> QSize:
        return QSize(max(100, option.rect.width()), ROW_ITEM_HEIGHT)

    def helpEvent(self, event, view, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> bool:
        if event is not None and event.type() == QEvent.Type.ToolTip and index.isValid():
            is_history = bool(index.data(IS_HISTORY_ROLE))
            tab_key = str(index.data(TAB_ROLE) or "")
            if index.row() == self._view.hover_row:
                spec = self.hit_action(option.rect, event.pos(), is_history, tab_key)
                if spec is not None:
                    QToolTip.showText(event.globalPos(), spec.tooltip, view, option.rect)
                    return True
            tip = index.data(Qt.ItemDataRole.ToolTipRole)
            if tip:
                QToolTip.showText(event.globalPos(), str(tip), view, option.rect)
                return True
        return super().helpEvent(event, view, option, index)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> None:
        if not index.isValid():
            return
        row = index.row()
        is_selected = bool(index.data(SELECTED_ROLE))
        is_hovered = row == self._view.hover_row
        is_history = bool(index.data(IS_HISTORY_ROLE))
        tab_key = str(index.data(TAB_ROLE) or "")
        title_text = index.data(DISPLAY_TITLE_ROLE) or ""
        sub_text = index.data(DISPLAY_SUB_ROLE) or ""
        has_remark = bool(index.data(HAS_REMARK_ROLE))

        card = self.card_rect(option.rect)
        if card.width() <= 4 or card.height() <= 4:
            return

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # Card background & border
        card_f = QRectF(card.left() + 0.5, card.top() + 0.5, card.width() - 1.0, card.height() - 1.0)
        if is_selected:
            bg = self._col_sel_hover_bg if is_hovered else self._col_sel_bg
            border = self._col_sel_hover_border if is_hovered else self._col_sel_border
            painter.setPen(QPen(border, 1.0))
            painter.setBrush(bg)
            painter.drawRoundedRect(card_f, RADIUS_SM, RADIUS_SM)
            # Crisp left accent indicator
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

        # Hover action buttons
        text_right = card.right() - 8
        if is_hovered:
            actions = self.action_rects(
                option.rect,
                is_history,
                tab_key,
                hide_record=self._recording_active,
            )
            if actions:
                text_right = min(text_right, actions[0][1].left() - 6)
            hover_act = self._view.hover_action
            press_act = self._view.pressed_action if self._view.pressed_row == row else ""
            for spec, btn_rect in actions:
                btn_hovered = hover_act == spec.key
                btn_pressed = press_act == spec.key
                if btn_hovered or btn_pressed:
                    painter.setPen(Qt.PenStyle.NoPen)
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
            elided_title = fm_title.elidedText(title_text, Qt.TextElideMode.ElideRight, text_w)
            title_rect = QRect(text_left, card.top() + 6, text_w, 20)
            painter.drawText(title_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextSingleLine, elided_title)

            painter.setFont(self._font_sub)
            is_missing = bool(index.data(FILE_MISSING_ROLE))
            painter.setPen(self._col_text_warning if is_missing else self._col_text_sub)
            fm_sub = QFontMetrics(self._font_sub)
            elided_sub = fm_sub.elidedText(sub_text, Qt.TextElideMode.ElideRight, text_w)
            sub_rect = QRect(text_left, card.top() + 26, text_w, 18)
            painter.drawText(sub_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextSingleLine, elided_sub)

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
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.setSelectionMode(QListView.SelectionMode.NoSelection)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setMouseTracking(True)
        self.setSpacing(0)
        self.setViewportMargins(0, 2, 0, 2)
        self.setStyleSheet("QListView#StreamListView { background: transparent; border: none; outline: none; }")
        self.viewport().setObjectName("StreamViewport")
        self.viewport().setStyleSheet("QWidget#StreamViewport { background: transparent; }")
        self.viewport().setMouseTracking(True)
        self.viewport().setAttribute(Qt.WidgetAttribute.WA_Hover, True)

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
            tab_key = str(idx.data(TAB_ROLE) or "")
            spec = self._delegate.hit_action(self.visualRect(idx), pos, is_hist, tab_key)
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

        self.viewport().setCursor(Qt.CursorShape.PointingHandCursor if new_row >= 0 else Qt.CursorShape.ArrowCursor)

        if old_row >= 0 and old_row != new_row:
            self._repaint_row(old_row)
        if new_row >= 0:
            self._repaint_row(new_row)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        self._update_hover_at(event.position().toPoint())
        super().mouseMoveEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self.clear_hover_state()
        self.viewport().setCursor(Qt.CursorShape.ArrowCursor)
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
        tab_key = str(idx.data(TAB_ROLE) or "")

        if event.button() == Qt.MouseButton.LeftButton:
            # Ensure hover is synchronized even on programmatic/touch clicks
            if self._hover_row != row:
                self._update_hover_at(pos)
            spec = self._delegate.hit_action(self.visualRect(idx), pos, is_hist, tab_key)
            if spec is not None:
                self._pressed_row = row
                self._pressed_action = spec.key
                self._repaint_row(row)
                event.accept()
                return
            self.rowClicked.emit(row)
            event.accept()
            return

        if event.button() == Qt.MouseButton.RightButton:
            self.rowClicked.emit(row)
            self.rowContextMenuRequested.emit(row, event.globalPosition().toPoint())
            event.accept()
            return

        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._pressed_row >= 0 and self._pressed_action:
            pressed_row = self._pressed_row
            pressed_action = self._pressed_action
            self._pressed_row = -1
            self._pressed_action = ""
            self._repaint_row(pressed_row)

            pos = event.position().toPoint()
            idx = self.indexAt(pos)
            if idx.isValid() and idx.row() == pressed_row:
                is_hist = bool(idx.data(IS_HISTORY_ROLE))
                tab_key = str(idx.data(TAB_ROLE) or "")
                spec = self._delegate.hit_action(self.visualRect(idx), pos, is_hist, tab_key)
                if spec is not None and spec.key == pressed_action:
                    self.actionTriggered.emit(pressed_row, pressed_action)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint()
            idx = self.indexAt(pos)
            if idx.isValid():
                is_hist = bool(idx.data(IS_HISTORY_ROLE))
                tab_key = str(idx.data(TAB_ROLE) or "")
                spec = self._delegate.hit_action(self.visualRect(idx), pos, is_hist, tab_key)
                if spec is None:
                    self.rowDoubleClicked.emit(idx.row())
                event.accept()
                return
        super().mouseDoubleClickEvent(event)


class _SmoothProgressBar(QProgressBar):
    """Crisp rounded progress bar with a single sliding pill in indeterminate mode.

    Avoids Qt's Windows QSS marquee wrap-around glitch where an indeterminate
    4px bar renders split blue chunks on both left and right edges simultaneously.
    """

    def __init__(self, parent: QWidget | None = None, *, chunk_color: str = ACCENT) -> None:
        super().__init__(parent)
        self._chunk_color = QColor(chunk_color)
        self._track_color = QColor("#E4E7EC")
        self._phase: float = 0.0
        self._dir: float = 1.0
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(30)
        self._anim_timer.timeout.connect(self._tick)
        self.setTextVisible(False)

    def set_chunk_color(self, color: str) -> None:
        self._chunk_color = QColor(color)
        self.update()

    def _is_indeterminate(self) -> bool:
        return self.minimum() == 0 and self.maximum() == 0

    def _sync_timer(self) -> None:
        want = self._is_indeterminate() and self.isVisible()
        if want and not self._anim_timer.isActive():
            self._anim_timer.start()
        elif not want and self._anim_timer.isActive():
            self._anim_timer.stop()

    def _tick(self) -> None:
        self._phase += 0.025 * self._dir
        if self._phase >= 1.0:
            self._phase = 1.0
            self._dir = -1.0
        elif self._phase <= 0.0:
            self._phase = 0.0
            self._dir = 1.0
        self.update()

    def setRange(self, minimum: int, maximum: int) -> None:
        super().setRange(minimum, maximum)
        self._sync_timer()
        self.update()

    def setValue(self, value: int) -> None:
        super().setValue(value)
        self.update()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync_timer()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self._sync_timer()

    def paintEvent(self, _event) -> None:
        w = float(self.width())
        h = float(self.height())
        if w <= 0 or h <= 0:
            return
        r = min(h / 2.0, 2.0)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self._track_color)
        p.drawRoundedRect(QRectF(0.0, 0.0, w, h), r, r)

        p.setBrush(self._chunk_color)
        if self._is_indeterminate():
            pill_w = max(12.0, w * 0.30)
            span = max(0.0, w - pill_w)
            x = span * self._phase
            p.drawRoundedRect(QRectF(x, 0.0, pill_w, h), r, r)
        else:
            denom = self.maximum() - self.minimum()
            ratio = 0.0 if denom <= 0 else max(0.0, min(1.0, (self.value() - self.minimum()) / denom))
            if ratio > 0.0:
                fill_w = max(h, w * ratio) if ratio > 0.01 else w * ratio
                fill_w = min(w, fill_w)
                p.drawRoundedRect(QRectF(0.0, 0.0, fill_w, h), r, r)
        p.end()


class StreamListPanel(CardFrame):
    """Inline stream list card switching seamlessly between 本次, 历史, and 录制."""

    itemSelected = Signal(dict, bool)       # (item, is_history)
    playItem = Signal(dict)
    playItemWithPlayer = Signal(str, dict)  # (player_name, item)
    copyItem = Signal(dict)
    recordItem = Signal(dict)
    openRecordedItem = Signal(dict)
    remarkItem = Signal(dict, bool)         # (item, is_history)
    addToQueue = Signal(dict)
    deleteItem = Signal(dict, bool)         # (item, is_history)
    dedupeQueueRequested = Signal()
    toggleAutoDedupeRequested = Signal()
    toggleIpcModeRequested = Signal()
    clearRequested = Signal(bool)           # is_history
    clearRecordedRequested = Signal()
    cancelPendingRequested = Signal(str)    # output path
    pauseActiveJobRequested = Signal(str)   # output path (extra concurrent jobs)
    stopActiveJobRequested = Signal(str)    # output path (extra concurrent jobs)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._tab = "queue"  # "queue" | "history" | "recorded"
        self._queue_items: list[dict] = []
        self._history_items: list[dict] = []
        self._pending_recordings: list[dict] = []
        self._recording_active: bool = False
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

        self._tabs = SegmentedToggle(
            [("queue", "本次 (0)"), ("history", "历史 (0)"), ("recorded", "录制 (0)")],
            height=26,
            parent=self,
        )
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
        self._btn_clear.clicked.connect(self._on_clear_clicked)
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

        # Unified scrollable host for active/pending recording cards + list stack.
        # In the "录制" tab all sections share this single scrollbar so cards are never clipped.
        # In "本次" / "历史" tabs this outer scroll is disabled so QListView keeps virtualized scrolling.
        self._rec_cards_scroll = QScrollArea(self)
        self._rec_cards_scroll.setObjectName("RecCardsScroll")
        self._rec_cards_scroll.setWidgetResizable(True)
        self._rec_cards_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._rec_cards_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._rec_cards_scroll.setStyleSheet(
            "QScrollArea#RecCardsScroll { background: transparent; border: none; }"
            "QScrollArea#RecCardsScroll > QWidget > QWidget { background: transparent; }"
        )
        self._rec_cards_host = QWidget(self._rec_cards_scroll)
        self._rec_cards_host.setStyleSheet("background: transparent;")
        cards_host_lay = QVBoxLayout(self._rec_cards_host)
        cards_host_lay.setContentsMargins(0, 0, 0, 0)
        cards_host_lay.setSpacing(6)
        cards_host_lay.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._rec_cards_scroll.setWidget(self._rec_cards_host)
        self._cards_scroll_overlay = install_overlay_scrollbar(self._rec_cards_scroll)
        root.addWidget(self._rec_cards_scroll, 1)

        # Conditional recording status/progress card inside the "录制" tab
        self._rec_strip_active: bool = False
        self._rec_strip_row = QWidget(self._rec_cards_host)
        self._rec_strip_row.setStyleSheet("background: transparent;")
        self._rec_strip_row.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        rec_row_lay = QHBoxLayout(self._rec_strip_row)
        rec_row_lay.setContentsMargins(6, 0, 6, 0)
        rec_row_lay.setSpacing(0)

        self.rec_strip = QWidget(self._rec_strip_row)
        self.rec_strip.setObjectName("RecStrip")
        self.rec_strip.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.rec_strip.setStyleSheet(
            f"QWidget#RecStrip {{"
            f"  background-color: #F8F9FB;"
            f"  border: 1px solid #E5E9F0;"
            f"  border-radius: {RADIUS_SM}px;"
            f"}}"
        )
        rec_lay = QVBoxLayout(self.rec_strip)
        rec_lay.setContentsMargins(10, 7, 8, 7)
        rec_lay.setSpacing(4)

        self.lbl_rec_name = QLabel("", self.rec_strip)
        self.lbl_rec_name.setFont(ui_font(9.0, bold=True))
        self.lbl_rec_name.setMinimumWidth(0)
        self.lbl_rec_name.setStyleSheet(f"color: {TEXT_PRIMARY}; background: transparent;")
        rec_lay.addWidget(self.lbl_rec_name)

        rec_top = QHBoxLayout()
        rec_top.setSpacing(4)
        self.lbl_rec_info = QLabel("录制中…", self.rec_strip)
        self.lbl_rec_info.setFont(ui_font(8.5))
        self.lbl_rec_info.setWordWrap(True)
        self.lbl_rec_info.setMinimumWidth(0)
        self.lbl_rec_info.setStyleSheet(f"color: {TEXT_PRIMARY}; background: transparent;")
        rec_top.addWidget(self.lbl_rec_info, 1)

        self.btn_open_rec_dir = RoundButton("打开目录", variant="subtle", height=22, parent=self.rec_strip)
        self.btn_open_rec_dir.setVisible(False)
        rec_top.addWidget(self.btn_open_rec_dir)

        self.btn_pause_rec = IconButton(
            "pause",
            size=26,
            icon_size=16,
            color=TEXT_BUTTON,
            hover_color=ACCENT,
            parent=self.rec_strip,
        )
        self.btn_pause_rec.setToolTip("暂停录制")
        rec_top.addWidget(self.btn_pause_rec)

        self.btn_stop_rec = IconButton(
            "stop",
            size=26,
            icon_size=16,
            color=ERROR,
            hover_color="#B41E22",
            parent=self.rec_strip,
        )
        self.btn_stop_rec.setToolTip("停止录制")
        rec_top.addWidget(self.btn_stop_rec)

        self.btn_dismiss_rec = IconButton("close", size=20, icon_size=11, parent=self.rec_strip)
        self.btn_dismiss_rec.setToolTip("关闭状态提示")
        self.btn_dismiss_rec.setVisible(False)
        self.btn_dismiss_rec.clicked.connect(lambda: self.set_rec_strip_active(False))
        rec_top.addWidget(self.btn_dismiss_rec)

        rec_lay.addLayout(rec_top)

        self.rec_progress = _SmoothProgressBar(self.rec_strip, chunk_color=ACCENT)
        self.rec_progress.setRange(0, 100)
        self.rec_progress.setValue(0)
        self.rec_progress.setTextVisible(False)
        self.rec_progress.setFixedHeight(4)
        self.set_rec_status_style("active")
        rec_lay.addWidget(self.rec_progress)

        rec_row_lay.addWidget(self.rec_strip)
        self.rec_strip.setVisible(False)
        self._rec_strip_row.setVisible(False)
        cards_host_lay.addWidget(self._rec_strip_row)

        # Extra concurrent active recording cards (shown when max_concurrent > 1)
        self._extra_rec_widgets: dict[str, dict] = {}
        self._extra_rec_row = QWidget(self._rec_cards_host)
        self._extra_rec_row.setStyleSheet("background: transparent;")
        self._extra_rec_row.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._extra_rec_lay = QVBoxLayout(self._extra_rec_row)
        self._extra_rec_lay.setContentsMargins(6, 0, 6, 0)
        self._extra_rec_lay.setSpacing(6)
        self._extra_rec_row.setVisible(False)
        cards_host_lay.addWidget(self._extra_rec_row)

        # Dedicated area for pending (queued) recordings inside the "录制" tab
        self._pending_strip_row = QWidget(self._rec_cards_host)
        self._pending_strip_row.setStyleSheet("background: transparent;")
        self._pending_strip_row.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        pending_row_lay = QHBoxLayout(self._pending_strip_row)
        pending_row_lay.setContentsMargins(6, 0, 6, 0)
        pending_row_lay.setSpacing(0)

        self.pending_strip = QWidget(self._pending_strip_row)
        self.pending_strip.setObjectName("PendingRecStrip")
        self.pending_strip.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.pending_strip.setStyleSheet("QWidget#PendingRecStrip { background: transparent; border: none; }")
        self._pending_lay = QVBoxLayout(self.pending_strip)
        self._pending_lay.setContentsMargins(0, 0, 0, 0)
        self._pending_lay.setSpacing(6)

        self._lbl_pending_header = QLabel("待录制 (0)", self.pending_strip)
        self._lbl_pending_header.setFont(ui_font(8.0, bold=True))
        self._lbl_pending_header.setStyleSheet(f"color: {TEXT_MUTED}; background: transparent; padding-left: 2px;")
        self._pending_lay.addWidget(self._lbl_pending_header)

        self._pending_items_lay = QVBoxLayout()
        self._pending_items_lay.setContentsMargins(0, 0, 0, 0)
        self._pending_items_lay.setSpacing(6)
        self._pending_lay.addLayout(self._pending_items_lay)

        pending_row_lay.addWidget(self.pending_strip)
        self.pending_strip.setVisible(False)
        self._pending_strip_row.setVisible(False)
        cards_host_lay.addWidget(self._pending_strip_row)

        # Stacked content: empty-state hint (index 0) vs virtualized list view (index 1)
        self._stack = QStackedWidget(self._rec_cards_host)
        self._stack.setObjectName("StreamStack")
        self._stack.setStyleSheet("QStackedWidget#StreamStack { background: transparent; }")

        self._empty_label = QLabel(self._stack)
        self._empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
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

        cards_host_lay.addWidget(self._stack, 1)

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
        pending_recordings: list[dict] | None = None,
    ) -> None:
        self._queue_items = list(queue_items)
        self._history_items = list(history_items)
        self._pending_recordings = list(pending_recordings or [])
        self._selected_url = selected_url
        self._selected_uid = selected_uid
        self._player_names = list(player_names)
        self._ipc_mode = ipc_mode
        self._auto_dedupe = bool(auto_dedupe)
        recorded_count = len(self._pending_recordings) + sum(1 for it in self._history_items if it.get("recorded"))
        self._tabs.set_label("queue", f"本次 ({len(self._queue_items)})")
        self._tabs.set_label("history", f"历史 ({len(self._history_items)})")
        self._tabs.set_label("recorded", f"录制 ({recorded_count})")
        self._btn_ipc.setText(IPC_MODE_LABELS.get(ipc_mode, IPC_MODE_LABELS[IPC_MODE_QUEUE]))
        self._sync_dedupe_button()
        self._rebuild_rows()

    def set_selected_url(self, url: str, *, uid: str = "") -> None:
        """Update selected row highlight in place without resetting the list model."""
        if self._selected_url == url and self._selected_uid == uid:
            return
        self._selected_url = url
        self._selected_uid = uid
        self._model.set_selected(url, uid)

    def _on_clear_clicked(self) -> None:
        if self._tab == "recorded":
            self.clearRecordedRequested.emit()
        else:
            self.clearRequested.emit(self._tab == "history")

    def _on_search_text_changed(self, _text: str) -> None:
        self._search_timer.start()

    @staticmethod
    def _progress_bar_qss(chunk_color: str) -> str:
        return (
            f"QProgressBar {{"
            f"  background-color: #E4E7EC;"
            f"  border: none;"
            f"  border-radius: 2px;"
            f"}}"
            f"QProgressBar::chunk {{"
            f"  background-color: {chunk_color};"
            f"  border-radius: 2px;"
            f"}}"
        )

    def set_rec_status_style(self, mode: str) -> None:
        """Apply semantic color styling to the embedded recording progress bar."""
        if mode == "ok":
            chunk_color = SUCCESS
        elif mode == "error":
            chunk_color = ERROR
        elif mode == "paused":
            chunk_color = WARNING
        else:
            chunk_color = ACCENT
        self.rec_progress.set_chunk_color(chunk_color)
        self.rec_progress.setStyleSheet(self._progress_bar_qss(chunk_color))

    def upsert_extra_active_job(self, output: str, duration: float | None = None) -> None:
        """Create or reset a standalone active recording card for a concurrent job."""
        if output in self._extra_rec_widgets:
            info = self._extra_rec_widgets[output]
            info["bar"].setRange(0, 100 if (duration and duration > 0) else 0)
            info["bar"].setValue(0)
            info["bar"].set_chunk_color(ACCENT)
            info["bar"].setStyleSheet(self._progress_bar_qss(ACCENT))
            info["info"].setText("准备录制…")
            info["info"].setStyleSheet(f"color: {TEXT_PRIMARY}; background: transparent;")
            info["pause"].set_glyph("pause")
            info["pause"].setToolTip("暂停录制")
            self._sync_rec_strip_visibility()
            return

        card = QWidget(self._extra_rec_row)
        card.setObjectName("RecStrip")
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        card.setStyleSheet(
            f"QWidget#RecStrip {{"
            f"  background-color: #F8F9FB;"
            f"  border: 1px solid #E5E9F0;"
            f"  border-radius: {RADIUS_SM}px;"
            f"}}"
        )
        lay = QVBoxLayout(card)
        lay.setContentsMargins(10, 7, 8, 7)
        lay.setSpacing(4)

        lbl_name = QLabel(Path(output).name, card)
        lbl_name.setFont(ui_font(9.0, bold=True))
        lbl_name.setMinimumWidth(0)
        lbl_name.setStyleSheet(f"color: {TEXT_PRIMARY}; background: transparent;")
        lbl_name.setToolTip(str(output))
        lay.addWidget(lbl_name)

        top = QHBoxLayout()
        top.setSpacing(4)
        lbl_info = QLabel("准备录制…", card)
        lbl_info.setFont(ui_font(8.5))
        lbl_info.setWordWrap(True)
        lbl_info.setMinimumWidth(0)
        lbl_info.setStyleSheet(f"color: {TEXT_PRIMARY}; background: transparent;")
        lbl_info.setToolTip(str(output))
        top.addWidget(lbl_info, 1)

        btn_pause = IconButton(
            "pause",
            size=26,
            icon_size=16,
            color=TEXT_BUTTON,
            hover_color=ACCENT,
            parent=card,
        )
        btn_pause.setToolTip("暂停录制")
        btn_pause.clicked.connect(lambda _=False, out=output: self.pauseActiveJobRequested.emit(out))
        top.addWidget(btn_pause)

        btn_stop = IconButton(
            "stop",
            size=26,
            icon_size=16,
            color=ERROR,
            hover_color="#B41E22",
            parent=card,
        )
        btn_stop.setToolTip("停止录制")
        btn_stop.clicked.connect(lambda _=False, out=output: self.stopActiveJobRequested.emit(out))
        top.addWidget(btn_stop)
        lay.addLayout(top)

        bar = _SmoothProgressBar(card, chunk_color=ACCENT)
        bar.setRange(0, 100 if (duration and duration > 0) else 0)
        bar.setValue(0)
        bar.setTextVisible(False)
        bar.setFixedHeight(4)
        bar.setStyleSheet(self._progress_bar_qss(ACCENT))
        lay.addWidget(bar)

        self._extra_rec_lay.addWidget(card)
        self._extra_rec_widgets[output] = {
            "card": card,
            "name": lbl_name,
            "info": lbl_info,
            "pause": btn_pause,
            "stop": btn_stop,
            "bar": bar,
        }
        self._sync_rec_strip_visibility()

    def update_extra_active_progress(self, output: str, text: str, pct: int) -> bool:
        entry = self._extra_rec_widgets.get(output)
        if entry is None:
            return False
        entry["info"].setText(text)
        if pct >= 0:
            entry["bar"].setRange(0, 100)
            entry["bar"].setValue(pct)
        return True

    def set_extra_active_paused(self, output: str, paused: bool) -> bool:
        entry = self._extra_rec_widgets.get(output)
        if entry is None:
            return False
        btn_pause = entry["pause"]
        lbl_info = entry["info"]
        bar = entry["bar"]
        if paused:
            btn_pause.set_glyph("play")
            btn_pause.setToolTip("继续录制")
            bar.set_chunk_color(WARNING)
            bar.setStyleSheet(self._progress_bar_qss(WARNING))
            cur = lbl_info.text()
            if cur.startswith("录制中"):
                lbl_info.setText("已暂停" + cur[len("录制中") :])
            elif not cur.startswith("已暂停"):
                lbl_info.setText(f"已暂停 · {cur}" if cur else "已暂停")
        else:
            btn_pause.set_glyph("pause")
            btn_pause.setToolTip("暂停录制")
            bar.set_chunk_color(ACCENT)
            bar.setStyleSheet(self._progress_bar_qss(ACCENT))
            cur = lbl_info.text()
            if cur.startswith("已暂停"):
                lbl_info.setText("录制中" + cur[len("已暂停") :])
        return True

    def set_extra_active_info(self, output: str, text: str) -> bool:
        entry = self._extra_rec_widgets.get(output)
        if entry is None:
            return False
        entry["info"].setText(text)
        return True

    def has_extra_active_job(self, output: str) -> bool:
        return output in self._extra_rec_widgets

    def remove_extra_active_job(self, output: str) -> bool:
        entry = self._extra_rec_widgets.pop(output, None)
        if entry is None:
            return False
        card = entry["card"]
        self._extra_rec_lay.removeWidget(card)
        card.deleteLater()
        self._sync_rec_strip_visibility()
        return True

    def clear_extra_active_jobs(self) -> None:
        for output in list(self._extra_rec_widgets.keys()):
            entry = self._extra_rec_widgets.pop(output)
            card = entry["card"]
            self._extra_rec_lay.removeWidget(card)
            card.deleteLater()
        self._sync_rec_strip_visibility()

    def _rebuild_pending_strip(self) -> None:
        while self._pending_items_lay.count():
            child = self._pending_items_lay.takeAt(0)
            w = child.widget() if child is not None else None
            if w is not None:
                w.deleteLater()
        count = len(self._pending_recordings)
        self._lbl_pending_header.setText(f"待录制 ({count})")
        for it in self._pending_recordings:
            out_path = str(it.get("output") or "").strip()
            name = Path(out_path).name if out_path else _shorten_url(str(it.get("url") or ""), 44)
            meta_parts: list[str] = ["等待录制"]
            dur = str(it.get("duration") or "").strip()
            remark = str(it.get("remark") or "").strip()
            if dur and dur != "未知":
                meta_parts.append(dur)
            if remark:
                meta_parts.append(remark)
            status_text = " · ".join(meta_parts)

            card = QWidget(self.pending_strip)
            card.setObjectName("PendingRecCard")
            card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            card.setStyleSheet(
                f"QWidget#PendingRecCard {{"
                f"  background-color: #F8F9FB;"
                f"  border: 1px solid #E5E9F0;"
                f"  border-radius: {RADIUS_SM}px;"
                f"}}"
            )
            card.setToolTip(format_item_tooltip(it))
            c_lay = QVBoxLayout(card)
            c_lay.setContentsMargins(10, 7, 8, 7)
            c_lay.setSpacing(4)

            lbl_name = QLabel(name, card)
            lbl_name.setFont(ui_font(9.0, bold=True))
            lbl_name.setMinimumWidth(0)
            lbl_name.setStyleSheet(f"color: {TEXT_PRIMARY}; background: transparent;")
            c_lay.addWidget(lbl_name)

            mid = QHBoxLayout()
            mid.setSpacing(4)
            lbl_status = QLabel(status_text, card)
            lbl_status.setFont(ui_font(8.5))
            lbl_status.setWordWrap(True)
            lbl_status.setMinimumWidth(0)
            lbl_status.setStyleSheet(f"color: {TEXT_SECONDARY}; background: transparent;")
            mid.addWidget(lbl_status, 1)

            btn_cancel = IconButton(
                "close",
                size=24,
                icon_size=14,
                color=TEXT_BUTTON,
                hover_color=ERROR,
                parent=card,
            )
            btn_cancel.setToolTip("取消此待录任务")
            btn_cancel.clicked.connect(
                lambda _=False, out=out_path: self.cancelPendingRequested.emit(out)
            )
            mid.addWidget(btn_cancel)
            c_lay.addLayout(mid)

            bar = QProgressBar(card)
            bar.setRange(0, 100)
            bar.setValue(0)
            bar.setTextVisible(False)
            bar.setFixedHeight(4)
            bar.setStyleSheet(self._progress_bar_qss("#CBD5E1"))
            c_lay.addWidget(bar)

            self._pending_items_lay.addWidget(card)
        self._sync_rec_strip_visibility()

    def _sync_list_scroll_mode(self) -> None:
        """Use one unified scrollbar on the '录制' tab, and virtualized scrolling on other tabs."""
        is_recorded = self._tab == "recorded"
        if is_recorded:
            self._rec_cards_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            self._list_view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            row_count = self._model.rowCount()
            if row_count > 0:
                row_h = self._list_view.sizeHintForRow(0)
                if row_h <= 0:
                    row_h = ROW_ITEM_HEIGHT
                content_h = row_count * row_h + 6
                self._list_view.setMinimumHeight(content_h)
                self._list_view.setMaximumHeight(content_h)
                self._stack.setMinimumHeight(content_h)
                self._stack.setMaximumHeight(content_h)
            else:
                self._list_view.setMinimumHeight(0)
                self._list_view.setMaximumHeight(16777215)
                self._stack.setMinimumHeight(0)
                self._stack.setMaximumHeight(16777215)
        else:
            self._rec_cards_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self._list_view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            self._list_view.setMinimumHeight(0)
            self._list_view.setMaximumHeight(16777215)
            self._stack.setMinimumHeight(0)
            self._stack.setMaximumHeight(16777215)

    def _sync_rec_strip_visibility(self) -> None:
        show_rec = self._rec_strip_active and self._tab == "recorded"
        self.rec_strip.setVisible(show_rec)
        self._rec_strip_row.setVisible(show_rec)
        show_extra = bool(self._extra_rec_widgets) and self._tab == "recorded"
        self._extra_rec_row.setVisible(show_extra)
        show_pending = bool(self._pending_recordings) and self._tab == "recorded"
        self.pending_strip.setVisible(show_pending)
        self._pending_strip_row.setVisible(show_pending)
        self._sync_list_scroll_mode()

    def set_rec_strip_active(self, active: bool) -> None:
        """Show/hide the recording banner inside the '录制' tab."""
        self._rec_strip_active = bool(active)
        self._sync_rec_strip_visibility()

    def set_recording_active(self, active: bool) -> None:
        """Toggle whether a recording is currently active (hides per-row record actions)."""
        flag = bool(active)
        if self._recording_active != flag:
            self._recording_active = flag
            self._list_view._delegate._recording_active = flag
            self._list_view.viewport().update()

    def switch_to_tab(self, key: str) -> None:
        """Programmatically switch the active segment tab and refresh visibility."""
        if self._tab == key:
            self._sync_rec_strip_visibility()
            return
        self._tabs.set_current(key, emit=True)

    def _on_tab_changed(self, key: str) -> None:
        self._tab = key
        is_queue = key == "queue"
        self._btn_ipc.setVisible(is_queue)
        self._btn_dedupe.setVisible(is_queue)
        self._search.setVisible(not is_queue)
        self._search_timer.stop()
        self._sync_rec_strip_visibility()
        self._rebuild_rows()

    def _rebuild_rows(self) -> None:
        self._rebuild_pending_strip()
        is_hist = self._tab in ("history", "recorded")
        is_recorded = self._tab == "recorded"
        if is_recorded:
            items = [it for it in self._history_items[::-1] if it.get("recorded")]
        elif self._tab == "history":
            items = self._history_items[::-1]
        else:
            items = list(self._queue_items)

        if is_hist:
            kw = self._search.text().strip().lower()
            if kw:
                items = [
                    it
                    for it in items
                    if kw in (it.get("url") or "").lower()
                    or kw in (it.get("remark") or "").lower()
                    or (is_recorded and kw in (it.get("output") or "").lower())
                ]

        self._list_view.clear_hover_state()
        self._model.set_items(
            items,
            is_history=is_hist,
            selected_url=self._selected_url,
            selected_uid=self._selected_uid,
            tab_key=self._tab,
        )

        if not items:
            if is_recorded:
                empty_msg = (
                    "暂无匹配的录制记录"
                    if self._search.text().strip()
                    else "暂无录制记录，录制视频流后会自动保存在这里"
                )
            elif is_hist:
                empty_msg = (
                    "暂无匹配的捕获历史"
                    if self._search.text().strip()
                    else "暂无历史记录，捕获到流后会自动保存在这里"
                )
            else:
                empty_msg = "本次队列为空 · 点击左上角 ▶ 开始监听，在手机上投屏即可捕获"
            self._empty_label.setText(empty_msg)
            self._stack.setCurrentIndex(0)
        else:
            self._stack.setCurrentIndex(1)
        self._sync_list_scroll_mode()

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
        if action_key == "open_folder":
            self.openRecordedItem.emit(item)
        elif action_key == "play":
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
        if item.get("recorded") and (item.get("output") or "").strip():
            menu.addAction("打开文件所在目录", lambda: self.openRecordedItem.emit(item))
        menu.addAction("复制 URL", lambda: self.copyItem.emit(item))
        menu.addAction("修改备注", lambda: self.remarkItem.emit(item, is_history))
        if self._tab != "recorded":
            menu.addAction("录制此流", lambda: self.recordItem.emit(item))
        if is_history:
            menu.addAction("加入本次队列", lambda: self.addToQueue.emit(item))
        if self._player_names:
            sub = menu.addMenu("使用播放器播放")
            for name in self._player_names:
                act = sub.addAction(name)
                act.triggered.connect(lambda _checked=False, n=name: self.playItemWithPlayer.emit(n, item))
        menu.addSeparator()
        menu.addAction("删除", lambda: self.deleteItem.emit(item, is_history))
        menu.exec(pos)
