"""PotPlayer-style independent magnetic-docking Queue/History window (ported from audio-splitter LogWindowForm)."""

from __future__ import annotations

import ctypes
import sys
from dataclasses import dataclass
from enum import Enum
from typing import Callable

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QApplication, QLayout, QVBoxLayout, QWidget

from .frameless import (
    CaptionButton,
    _apply_win32_resizable_style,
    _win32_erasebkgnd,
    _win32_getminmaxinfo,
    _win32_nccalcsize,
    disable_dwm_frame_and_rounding,
)
from .rounded_shell import LayeredRoundedShell
from .theme import BG_SURFACE, BORDER_COLOR, RADIUS, TEXT_PRIMARY, ui_font

# Win32 constants
_WM_NCCALCSIZE = 0x0083
_WM_NCHITTEST = 0x0084
_WM_NCLBUTTONDBLCLK = 0x00A3
_WM_SYSCOMMAND = 0x0112
_WM_SIZING = 0x0214
_WM_MOVING = 0x0216
_WM_ENTERSIZEMOVE = 0x0231
_WM_EXITSIZEMOVE = 0x0232

_SC_MAXIMIZE = 0xF030
_VK_MENU = 0x12

_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010

_HTCLIENT = 1
_HTCAPTION = 2
_HTLEFT = 10
_HTRIGHT = 11
_HTTOP = 12
_HTTOPLEFT = 13
_HTTOPRIGHT = 14
_HTBOTTOM = 15
_HTBOTTOMLEFT = 16
_HTBOTTOMRIGHT = 17

WMSZ_LEFT = 1
WMSZ_RIGHT = 2
WMSZ_TOP = 3
WMSZ_TOPLEFT = 4
WMSZ_TOPRIGHT = 5
WMSZ_BOTTOM = 6
WMSZ_BOTTOMLEFT = 7
WMSZ_BOTTOMRIGHT = 8


class _WIN32_RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _WIN32_POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class DockEdge(str, Enum):
    NONE = "none"
    LEFT = "left"
    RIGHT = "right"
    TOP = "top"
    BOTTOM = "bottom"


@dataclass
class SnapAxisState:
    locked: bool = False
    target: int = 0


def _edges(r: QRect) -> tuple[int, int, int, int]:
    """Return exclusive (left, top, right, bottom) matching Win32 RECT semantics."""
    return r.x(), r.y(), r.x() + r.width(), r.y() + r.height()


def _from_ltrb(left: int, top: int, right: int, bottom: int) -> QRect:
    return QRect(left, top, max(1, right - left), max(1, bottom - top))


def _win32_get_window_rect(hwnd: int) -> QRect | None:
    if sys.platform != "win32" or not hwnd:
        return None
    try:
        rc = _WIN32_RECT()
        if ctypes.windll.user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rc)):
            return _from_ltrb(rc.left, rc.top, rc.right, rc.bottom)
    except Exception:
        pass
    return None


def _win32_set_window_pos(
    hwnd: int,
    insert_after: int,
    x: int,
    y: int,
    w: int,
    h: int,
    flags: int,
) -> bool:
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        return bool(
            ctypes.windll.user32.SetWindowPos(
                ctypes.c_void_p(hwnd),
                ctypes.c_void_p(insert_after),
                ctypes.c_int(x),
                ctypes.c_int(y),
                ctypes.c_int(w),
                ctypes.c_int(h),
                ctypes.c_uint(flags),
            )
        )
    except Exception:
        return False


def get_win32_window_rect(widget: QWidget) -> QRect:
    """Return physical screen-pixel QRect (exclusive right/bottom) via GetWindowRect on Windows."""
    if sys.platform == "win32" and widget.isVisible():
        try:
            rc = _win32_get_window_rect(int(widget.winId()))
            if rc is not None:
                return rc
        except Exception:
            pass
    return QRect(widget.frameGeometry())


def _is_alt_pressed() -> bool:
    if sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.user32.GetAsyncKeyState(_VK_MENU) & 0x8000)
    except Exception:
        return False


def _get_cursor_pos_phys() -> tuple[int, int]:
    pt = _WIN32_POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def apply_axis_detent(
    raw_value: int,
    candidates: list[int] | tuple[int, ...],
    snap_enter: int,
    snap_break: int,
    state: SnapAxisState,
) -> int:
    """Dual-threshold hysteresis detent (SnapEnter to lock, SnapBreak to release)."""
    if not candidates:
        state.locked = False
        state.target = 0
        return raw_value

    if state.locked:
        if state.target in candidates and abs(raw_value - state.target) < snap_break:
            return state.target
        state.locked = False
        state.target = 0

    best_dist = 1 << 30
    best_target = raw_value
    for cand in candidates:
        d = abs(raw_value - cand)
        if d <= snap_enter and d < best_dist:
            best_dist = d
            best_target = cand

    if best_dist <= snap_enter:
        state.locked = True
        state.target = best_target
        return best_target
    return raw_value


def detect_dock(win_rect: QRect, main_rect: QRect, tol: int = 2) -> tuple[DockEdge, int]:
    """Detect if *win_rect* is docked flush against one of *main_rect*'s 4 edges."""
    if win_rect.isEmpty() or main_rect.isEmpty():
        return DockEdge.NONE, 0
    wl, wt, wr, wb = _edges(win_rect)
    ml, mt, mr, mb = _edges(main_rect)

    overlap_y = wb > mt - tol and wt < mb + tol
    overlap_x = wr > ml - tol and wl < mr + tol

    if overlap_y and abs(wl - mr) <= tol:
        return DockEdge.RIGHT, wt - mt
    if overlap_y and abs(wr - ml) <= tol:
        return DockEdge.LEFT, wt - mt
    if overlap_x and abs(wt - mb) <= tol:
        return DockEdge.BOTTOM, wl - ml
    if overlap_x and abs(wb - mt) <= tol:
        return DockEdge.TOP, wl - ml
    return DockEdge.NONE, 0


def compute_docked_bounds(main_rect: QRect, win_size: QSize, edge: DockEdge, offset: int) -> QRect:
    """Compute target QRect for a docked window relative to *main_rect*."""
    if main_rect.isEmpty() or win_size.width() <= 0 or win_size.height() <= 0:
        return QRect()
    ml, mt, mr, mb = _edges(main_rect)
    w, h = win_size.width(), win_size.height()
    if edge == DockEdge.RIGHT:
        return QRect(mr, mt + offset, w, h)
    if edge == DockEdge.LEFT:
        return QRect(ml - w, mt + offset, w, h)
    if edge == DockEdge.BOTTOM:
        return QRect(ml + offset, mb, w, h)
    if edge == DockEdge.TOP:
        return QRect(ml + offset, mt - h, w, h)
    return QRect()


def snap_move(
    raw_rect: QRect,
    anchor: QRect,
    snap_enter: int,
    snap_break: int,
    axis_x: SnapAxisState,
    axis_y: SnapAxisState,
) -> QRect:
    """Magnetic move snapping with dual-threshold hysteresis detent."""
    if anchor.isEmpty() or snap_enter <= 0 or snap_break < snap_enter:
        axis_x.locked = False
        axis_x.target = 0
        axis_y.locked = False
        axis_y.target = 0
        return QRect(raw_rect)

    rl, rt, rr, rb = _edges(raw_rect)
    al, at, ar, ab = _edges(anchor)
    w, h = raw_rect.width(), raw_rect.height()

    near_y = rb >= at - snap_break and rt <= ab + snap_break
    near_x = rr >= al - snap_break and rl <= ar + snap_break

    cand_x = (ar, al - w, al, ar - w) if near_y else ()
    cand_y = (ab, at - h, at, ab - h) if near_x else ()

    x = apply_axis_detent(rl, cand_x, snap_enter, snap_break, axis_x)
    y = apply_axis_detent(rt, cand_y, snap_enter, snap_break, axis_y)
    return QRect(x, y, w, h)


def snap_resize(
    raw_rect: QRect,
    sizing_edge: int,
    anchor: QRect,
    snap_enter: int,
    snap_break: int,
    axis_x: SnapAxisState,
    axis_y: SnapAxisState,
) -> QRect:
    """Magnetic collinear edge snapping during single-edge or corner resize."""
    if anchor.isEmpty() or snap_enter <= 0 or snap_break < snap_enter:
        axis_x.locked = False
        axis_x.target = 0
        axis_y.locked = False
        axis_y.target = 0
        return QRect(raw_rect)

    left, top, right, bottom = _edges(raw_rect)
    al, at, ar, ab = _edges(anchor)

    drag_left = sizing_edge in (WMSZ_LEFT, WMSZ_TOPLEFT, WMSZ_BOTTOMLEFT)
    drag_right = sizing_edge in (WMSZ_RIGHT, WMSZ_TOPRIGHT, WMSZ_BOTTOMRIGHT)
    drag_top = sizing_edge in (WMSZ_TOP, WMSZ_TOPLEFT, WMSZ_TOPRIGHT)
    drag_bottom = sizing_edge in (WMSZ_BOTTOM, WMSZ_BOTTOMLEFT, WMSZ_BOTTOMRIGHT)

    cand_x = (al, ar)
    cand_y = (at, ab)

    if drag_left:
        snapped = apply_axis_detent(left, cand_x, snap_enter, snap_break, axis_x)
        if snapped <= right - 1:
            left = snapped
    elif drag_right:
        snapped = apply_axis_detent(right, cand_x, snap_enter, snap_break, axis_x)
        if snapped >= left + 1:
            right = snapped
    else:
        axis_x.locked = False
        axis_x.target = 0

    if drag_top:
        snapped = apply_axis_detent(top, cand_y, snap_enter, snap_break, axis_y)
        if snapped <= bottom - 1:
            top = snapped
    elif drag_bottom:
        snapped = apply_axis_detent(bottom, cand_y, snap_enter, snap_break, axis_y)
        if snapped >= top + 1:
            bottom = snapped
    else:
        axis_y.locked = False
        axis_y.target = 0

    return _from_ltrb(left, top, max(left + 1, right), max(top + 1, bottom))


def _is_rect_reachable(r: QRect, areas: list[QRect]) -> bool:
    title_h = min(r.height(), QueueWindow.TITLEBAR_HEIGHT)
    title_band = QRect(r.x(), r.y(), r.width(), max(1, title_h))
    min_w = min(r.width(), QueueWindow.REACHABLE_MIN_WIDTH)
    min_h = min(title_band.height(), QueueWindow.REACHABLE_MIN_HEIGHT)
    for area in areas:
        inter = title_band.intersected(area)
        if inter.width() >= min_w and inter.height() >= min_h:
            return True
    return False


def _pick_host_working_area(main_rect: QRect, areas: list[QRect]) -> QRect:
    cx = main_rect.x() + main_rect.width() // 2
    cy = main_rect.y() + main_rect.height() // 2
    pt = QPoint(cx, cy)
    for area in areas:
        if area.contains(pt):
            return area
    best_area = -1
    best = areas[0]
    for area in areas:
        inter = main_rect.intersected(area)
        a = inter.width() * inter.height() if not inter.isEmpty() else 0
        if a > best_area:
            best_area = a
            best = area
    return best


def resolve_initial_bounds(
    saved: QRect | None,
    main_rect: QRect,
    working_areas: list[QRect] | None = None,
) -> QRect:
    """Resolve initial queue window bounds: saved if reachable, else flush right (or left) of main window."""
    areas = list(working_areas) if working_areas else []
    if not areas:
        app = QApplication.instance()
        if app is not None:
            areas = [s.availableGeometry() for s in app.screens()]
    if not areas:
        areas = [QRect(0, 0, 1920, 1080)]

    if saved is not None and not saved.isEmpty() and _is_rect_reachable(saved, areas):
        return QRect(saved)

    def_w = QueueWindow.DEFAULT_WIDTH
    def_h = QueueWindow.DEFAULT_HEIGHT
    wa = _pick_host_working_area(main_rect, areas)
    wl, wt, wr, wb = _edges(wa)
    ml, mt, mr, _mb = _edges(main_rect)

    x = mr
    y = mt
    if x + def_w > wr:
        left_x = ml - def_w
        x = left_x if left_x >= wl else max(wl, wr - def_w)
    if y + def_h > wb:
        y = max(wt, wb - def_h)
    if y < wt:
        y = wt
    if x < wl:
        x = wl
    return QRect(x, y, def_w, def_h)


class QueueWindow(QWidget):
    """PotPlayer-style independent magnetic-docking popup hosting StreamListPanel.

    Matches audio-splitter's LogWindowForm:
    - No taskbar icon, no Owner lock (equal Z-order with MainWindow)
    - 22px compact titlebar (no app icon, title text + close button only), double-click maximize disabled
    - Magnetic 4-edge docking & collinear resize snapping with SnapEnter/SnapBreak hysteresis (Alt bypasses)
    - Default 400x400 flush against MainWindow right edge (or left if constrained)
    """

    TITLEBAR_HEIGHT = 22
    RESIZE_BORDER = 6
    TITLE_LEFT_PAD = 10
    CLOSE_BTN_WIDTH = 32
    MIN_VISIBLE_CLOSE_WIDTH = 24
    REACHABLE_MIN_WIDTH = 48
    REACHABLE_MIN_HEIGHT = 16
    DEFAULT_WIDTH = 400
    DEFAULT_HEIGHT = 400
    SNAP_ENTER = 10
    SNAP_BREAK = 22

    userHidden = Signal()
    boundsCommitted = Signal(QRect)
    activated = Signal()

    def __init__(self, title: str = "播放队列") -> None:
        super().__init__(None)
        self._title = title
        self._win32_resize_applied = False
        self._dwm_frame_disabled_hwnd = 0
        self.rounded_shell = LayeredRoundedShell()
        self.allow_close = False
        self.anchor_bounds_provider: Callable[[], QRect] | None = None
        self.anchor_physical_bounds_provider: Callable[[], QRect] | None = None

        self._normal_bounds = QRect()
        self._tracking_drag = False
        self._drag_start_rect = QRect()
        self._drag_start_cursor = (0, 0)
        self._snap_x = SnapAxisState()
        self._snap_y = SnapAxisState()

        self.setWindowTitle(title)
        self.setWindowFlags(Qt.Window | Qt.FramelessWindowHint | Qt.Tool | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self.setMinimumSize(0, 0)
        self.resize(self.DEFAULT_WIDTH, self.DEFAULT_HEIGHT)

        self._btn_close = CaptionButton("close", neutral_close=True, parent=self)
        self._btn_close.setToolTip("关闭（隐藏播放队列窗口）")
        self._btn_close.clicked.connect(self.close)

        self.host_widget = QWidget(self)
        self.host_widget.setObjectName("QueueWindowHost")
        self.host_widget.setStyleSheet("QWidget#QueueWindowHost { background: transparent; }")

        outer = QVBoxLayout(self)
        outer.setSizeConstraint(QLayout.SetNoConstraint)
        outer.setContentsMargins(self.RESIZE_BORDER, self.TITLEBAR_HEIGHT, self.RESIZE_BORDER, self.RESIZE_BORDER)
        outer.setSpacing(0)
        outer.addWidget(self.host_widget, 1)

        self._layout_caption()

    @property
    def normal_bounds(self) -> QRect:
        return QRect(self._normal_bounds)

    def set_title(self, title: str) -> None:
        if self._title == title:
            return
        self._title = title
        self.setWindowTitle(title)
        self._btn_close.setToolTip(f"关闭（隐藏{title}窗口）")
        self.update()

    def dynamic_minimum_size(self) -> QSize:
        """Return exact minimum size that keeps the hosted panel's controls uncrushed."""
        child_w, child_h = 148, 82
        lay = self.host_widget.layout()
        if lay is not None:
            for i in range(lay.count()):
                w = lay.itemAt(i).widget()
                if w is not None and not w.isHidden():
                    fn = getattr(w, "content_minimum_size", None)
                    sz = fn() if callable(fn) else w.minimumSizeHint()
                    child_w = max(child_w, sz.width())
                    child_h = max(child_h, sz.height())
        return QSize(
            max(160, child_w + self.RESIZE_BORDER * 2),
            max(110, child_h + self.TITLEBAR_HEIGHT + self.RESIZE_BORDER),
        )

    def sync_minimum_size(self) -> None:
        ms = self.dynamic_minimum_size()
        if self.minimumSize() != ms:
            self.setMinimumSize(ms)

    def _record_normal_bounds(self) -> None:
        if not self.isMinimized() and not self.isMaximized() and self.width() > 0 and self.height() > 0:
            self._normal_bounds = QRect(self.frameGeometry())

    def _layout_caption(self) -> None:
        w = self.width()
        h = self.TITLEBAR_HEIGHT
        bw = min(self.CLOSE_BTN_WIDTH, max(0, w - 1))
        self._btn_close.setGeometry(max(1, w - bw - 1), 1, max(0, bw), max(1, h - 1))
        self._btn_close.setVisible(w >= self.MIN_VISIBLE_CLOSE_WIDTH)
        self._btn_close.raise_()

    def move_without_activate(self, target: QRect) -> None:
        """Move (or reposition) without stealing focus or altering Z-order."""
        if target.isEmpty():
            return
        if sys.platform == "win32" and self.isVisible():
            try:
                hwnd = int(self.winId())
                if hwnd:
                    dpr = max(1.0, float(self.devicePixelRatioF()))
                    x = round(target.x() * dpr)
                    y = round(target.y() * dpr)
                    w = round(target.width() * dpr)
                    h = round(target.height() * dpr)
                    flags = _SWP_NOACTIVATE | _SWP_NOZORDER
                    if target.size() == self.size():
                        flags |= _SWP_NOSIZE
                    if _win32_set_window_pos(hwnd, 0, x, y, w, h, flags):
                        self._normal_bounds = QRect(target)
                        return
            except Exception:
                pass
        self.setGeometry(target)
        self._normal_bounds = QRect(target)

    def move_physical_without_activate(self, target_phys: QRect) -> None:
        """Move using exact physical screen coordinates (0px drift across DPI scales)."""
        if target_phys.isEmpty() or sys.platform != "win32" or not self.isVisible():
            return
        try:
            hwnd = int(self.winId())
            if hwnd:
                flags = _SWP_NOACTIVATE | _SWP_NOZORDER | _SWP_NOSIZE
                if _win32_set_window_pos(
                    hwnd, 0, target_phys.x(), target_phys.y(), target_phys.width(), target_phys.height(), flags
                ):
                    self._record_normal_bounds()
        except Exception:
            pass

    def place_directly_behind(self, anchor_hwnd: int) -> None:
        """Place directly behind *anchor_hwnd* in Z-order without activating."""
        if sys.platform != "win32" or not self.isVisible() or not anchor_hwnd:
            return
        try:
            hwnd = int(self.winId())
            if hwnd:
                _win32_set_window_pos(
                    hwnd, anchor_hwnd, 0, 0, 0, 0,
                    _SWP_NOACTIVATE | _SWP_NOMOVE | _SWP_NOSIZE,
                )
                self.rounded_shell.sync_z_order(self)
        except Exception:
            pass

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._win32_resize_applied:
            self._win32_resize_applied = True
            _apply_win32_resizable_style(self)
        hwnd = int(self.winId()) if sys.platform == "win32" else 0
        if hwnd and self._dwm_frame_disabled_hwnd != hwnd:
            self._dwm_frame_disabled_hwnd = hwnd
            disable_dwm_frame_and_rounding(self)
        self.sync_minimum_size()
        self.rounded_shell.sync(self, active=True)
        self._layout_caption()
        self._record_normal_bounds()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.rounded_shell.sync(self, active=self.isVisible())
        self._layout_caption()
        self._record_normal_bounds()
        self.update()

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        self.rounded_shell.sync(self, active=self.isVisible())
        self._record_normal_bounds()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self.rounded_shell.hide_shell()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.ActivationChange and self.isActiveWindow():
            self.rounded_shell.sync_z_order(self)
            self.activated.emit()

    def closeEvent(self, event) -> None:
        if not self.allow_close:
            event.ignore()
            self._record_normal_bounds()
            self.rounded_shell.hide_shell()
            self.hide()
            self.userHidden.emit()
            return
        self.rounded_shell.dispose()
        super().closeEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())
        p.fillRect(self.rect(), QColor(BG_SURFACE))
        if not self.rounded_shell.is_shown:
            p.setPen(QPen(QColor(BORDER_COLOR), 1.0))
            p.setBrush(QColor(BG_SURFACE))
            p.drawRoundedRect(QRectF(0.5, 0.5, w - 1.0, h - 1.0), RADIUS, RADIUS)

        # Compact 22px title text (no app icon)
        right_limit = (
            self._btn_close.x() - 6 if self._btn_close.isVisible() else self.width() - 8
        )
        if right_limit > self.TITLE_LEFT_PAD + 12:
            p.setFont(ui_font(9.0))
            p.setPen(QColor(TEXT_PRIMARY))
            title_rect = QRectF(self.TITLE_LEFT_PAD, 0.0, right_limit - self.TITLE_LEFT_PAD, float(self.TITLEBAR_HEIGHT))
            p.drawText(title_rect, Qt.AlignLeft | Qt.AlignVCenter, self._title)

    # ── Win32 native magnetic move/resize & caption hit-test ─

    def _begin_drag_tracking(self) -> None:
        self._tracking_drag = True
        self._drag_start_rect = get_win32_window_rect(self)
        self._drag_start_cursor = _get_cursor_pos_phys()
        self._snap_x = SnapAxisState()
        self._snap_y = SnapAxisState()

    def _end_drag_tracking(self) -> None:
        self._tracking_drag = False
        self._snap_x = SnapAxisState()
        self._snap_y = SnapAxisState()

    def _get_anchor_phys(self) -> QRect:
        if self.anchor_physical_bounds_provider is not None:
            return self.anchor_physical_bounds_provider()
        if self.anchor_bounds_provider is not None:
            return self.anchor_bounds_provider()
        return QRect()

    def _handle_moving_snap(self, lparam: int) -> None:
        cur_x, cur_y = _get_cursor_pos_phys()
        dx = cur_x - self._drag_start_cursor[0]
        dy = cur_y - self._drag_start_cursor[1]
        raw = QRect(
            self._drag_start_rect.x() + dx,
            self._drag_start_rect.y() + dy,
            self._drag_start_rect.width(),
            self._drag_start_rect.height(),
        )
        if _is_alt_pressed():
            self._snap_x = SnapAxisState()
            self._snap_y = SnapAxisState()
            res = raw
        else:
            dpr = max(1.0, float(self.devicePixelRatioF()))
            anchor = self._get_anchor_phys()
            res = snap_move(
                raw,
                anchor,
                round(self.SNAP_ENTER * dpr),
                round(self.SNAP_BREAK * dpr),
                self._snap_x,
                self._snap_y,
            )
        rc_ptr = ctypes.cast(lparam, ctypes.POINTER(_WIN32_RECT))
        rl, rt, rr, rb = _edges(res)
        rc_ptr.contents.left = rl
        rc_ptr.contents.top = rt
        rc_ptr.contents.right = rr
        rc_ptr.contents.bottom = rb

    def _handle_sizing_snap(self, edge: int, lparam: int) -> None:
        cur_x, cur_y = _get_cursor_pos_phys()
        dx = cur_x - self._drag_start_cursor[0]
        dy = cur_y - self._drag_start_cursor[1]
        sl, st, sr, sb = _edges(self._drag_start_rect)
        left, top, right, bottom = sl, st, sr, sb

        dpr = max(1.0, float(self.devicePixelRatioF()))
        min_sz = self.dynamic_minimum_size()
        min_w_px = max(1, int(round(min_sz.width() * dpr)))
        min_h_px = max(1, int(round(min_sz.height() * dpr)))

        if edge in (WMSZ_LEFT, WMSZ_TOPLEFT, WMSZ_BOTTOMLEFT):
            left = min(right - min_w_px, sl + dx)
        elif edge in (WMSZ_RIGHT, WMSZ_TOPRIGHT, WMSZ_BOTTOMRIGHT):
            right = max(left + min_w_px, sr + dx)
        if edge in (WMSZ_TOP, WMSZ_TOPLEFT, WMSZ_TOPRIGHT):
            top = min(bottom - min_h_px, st + dy)
        elif edge in (WMSZ_BOTTOM, WMSZ_BOTTOMLEFT, WMSZ_BOTTOMRIGHT):
            bottom = max(top + min_h_px, sb + dy)

        raw = _from_ltrb(left, top, right, bottom)
        if _is_alt_pressed():
            self._snap_x = SnapAxisState()
            self._snap_y = SnapAxisState()
            res = raw
        else:
            anchor = self._get_anchor_phys()
            res = snap_resize(
                raw,
                edge,
                anchor,
                round(self.SNAP_ENTER * dpr),
                round(self.SNAP_BREAK * dpr),
                self._snap_x,
                self._snap_y,
            )
        rl, rt, rr, rb = _edges(res)
        if rr - rl < min_w_px:
            if edge in (WMSZ_LEFT, WMSZ_TOPLEFT, WMSZ_BOTTOMLEFT):
                rl = rr - min_w_px
            else:
                rr = rl + min_w_px
        if rb - rt < min_h_px:
            if edge in (WMSZ_TOP, WMSZ_TOPLEFT, WMSZ_TOPRIGHT):
                rt = rb - min_h_px
            else:
                rb = rt + min_h_px
        rc_ptr = ctypes.cast(lparam, ctypes.POINTER(_WIN32_RECT))
        rc_ptr.contents.left = rl
        rc_ptr.contents.top = rt
        rc_ptr.contents.right = rr
        rc_ptr.contents.bottom = rb

    def _hit_test_point(self, p: QPoint) -> int:
        w = self.width()
        h = self.height()
        g = self.RESIZE_BORDER
        left = p.x() < g
        right = p.x() >= w - g
        top = p.y() < g
        bottom = p.y() >= h - g

        if top and left:
            return _HTTOPLEFT
        if top and right:
            return _HTTOPRIGHT
        if bottom and left:
            return _HTBOTTOMLEFT
        if bottom and right:
            return _HTBOTTOMRIGHT
        if left:
            return _HTLEFT
        if right:
            return _HTRIGHT
        if top:
            return _HTTOP
        if bottom:
            return _HTBOTTOM
        if p.y() < self.TITLEBAR_HEIGHT:
            if self._btn_close.isVisible() and self._btn_close.geometry().contains(p):
                return _HTCLIENT
            return _HTCAPTION
        return _HTCLIENT

    def nativeEvent(self, event_type, message):
        if sys.platform == "win32" and event_type in (b"windows_generic_MSG", "windows_generic_MSG"):
            self.rounded_shell.sync_on_window_pos_changing(self, message, active=self.isVisible())
            handled, result = _win32_erasebkgnd(message)
            if handled:
                return True, result
            handled, result = _win32_nccalcsize(message)
            if handled:
                return True, result
            handled, result = _win32_getminmaxinfo(self, message)
            if handled:
                return True, result
            try:
                from ctypes import wintypes

                msg = wintypes.MSG.from_address(int(message))
                m = msg.message
                if m == _WM_NCLBUTTONDBLCLK and int(msg.wParam) == _HTCAPTION:
                    return True, 0
                if m == _WM_SYSCOMMAND and (int(msg.wParam) & 0xFFF0) == _SC_MAXIMIZE:
                    return True, 0
                if m == _WM_ENTERSIZEMOVE:
                    self._begin_drag_tracking()
                elif m == _WM_MOVING and self._tracking_drag and msg.lParam:
                    self._handle_moving_snap(int(msg.lParam))
                    return True, 1
                elif m == _WM_SIZING and self._tracking_drag and msg.lParam:
                    self._handle_sizing_snap(int(msg.wParam), int(msg.lParam))
                    return True, 1
                elif m == _WM_EXITSIZEMOVE:
                    self._end_drag_tracking()
                    self._record_normal_bounds()
                    if not self._normal_bounds.isEmpty():
                        self.boundsCommitted.emit(QRect(self._normal_bounds))
                elif m == _WM_NCHITTEST:
                    lp = int(msg.lParam)
                    x = ctypes.c_short(lp & 0xFFFF).value
                    y = ctypes.c_short((lp >> 16) & 0xFFFF).value
                    dpr = max(1.0, float(self.devicePixelRatioF()))
                    local = self.mapFromGlobal(QPoint(round(x / dpr), round(y / dpr)))
                    ht = self._hit_test_point(local)
                    if ht != _HTCLIENT:
                        return True, ht
            except Exception:
                pass
        return super().nativeEvent(event_type, message)
