"""Win32 UpdateLayeredWindow 32-bit antialiased rounded backing shell (ported from audio-splitter LayeredRoundedShell).

Windows 11 couples native DWM rounded corners with the DWM drop shadow (impossible to disable shadow
while keeping DWM rounding), whereas a standalone 1-bit SetWindowRgn has jagged corners at 100%-125% DPI,
and WA_TranslucentBackground on a WS_THICKFRAME host flickers during resize.

This module maintains a click-through, non-activating WS_EX_LAYERED backing window positioned directly
behind an opaque host window in Z-order:
- The backing shell renders silky-smooth 32-bit premultiplied antialiased rounded background + 1px border.
- The opaque host window is clipped with a 1.5px-inset rounded region whose 1-bit edge falls completely
  inside the shell's opaque same-color interior (100% invisible), giving flicker-free resizing + smooth
  Win11-grade rounded corners with zero drop shadow.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QWidget

from .theme import BG_SURFACE, BORDER_COLOR, RADIUS

_WM_WINDOWPOSCHANGING = 0x0046
_WM_WINDOWPOSCHANGED = 0x0047

_WS_POPUP = 0x80000000
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_LAYERED = 0x00080000
_WS_EX_NOACTIVATE = 0x08000000

_SW_HIDE = 0
_SW_SHOWNOACTIVATE = 4
_GW_HWNDNEXT = 2

_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_SWP_SHOWWINDOW = 0x0040
_SWP_HIDEWINDOW = 0x0080

_BI_RGB = 0
_DIB_RGB_COLORS = 0
_AC_SRC_OVER = 0x00
_AC_SRC_ALPHA = 0x01
_ULW_ALPHA = 0x02

_REGION_INSET_PX = 1.5

_CLASS_NAME = "SMC_LayeredRoundedShell"
_CLASS_REGISTERED = False
_WNDPROC_REF = None


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _SIZE(ctypes.Structure):
    _fields_ = [("cx", ctypes.c_long), ("cy", ctypes.c_long)]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _WINDOWPOS(ctypes.Structure):
    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("hwndInsertAfter", ctypes.c_void_p),
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("cx", ctypes.c_int),
        ("cy", ctypes.c_int),
        ("flags", ctypes.c_uint),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_int32),
        ("biHeight", ctypes.c_int32),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_int32),
        ("biYPelsPerMeter", ctypes.c_int32),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


class _BLENDFUNCTION(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


if sys.platform == "win32":
    _WNDPROCTYPE = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t,
        ctypes.c_void_p,
        ctypes.c_uint,
        ctypes.c_size_t,
        ctypes.c_ssize_t,
    )

    class _WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_uint),
            ("style", ctypes.c_uint),
            ("lpfnWndProc", _WNDPROCTYPE),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", ctypes.c_void_p),
            ("hIcon", ctypes.c_void_p),
            ("hCursor", ctypes.c_void_p),
            ("hbrBackground", ctypes.c_void_p),
            ("lpszMenuName", ctypes.c_wchar_p),
            ("lpszClassName", ctypes.c_wchar_p),
            ("hIconSm", ctypes.c_void_p),
        ]

    # Use isolated WinDLL instances so custom argtypes (e.g. POINTER(_RECT)) never
    # collide with global ctypes.windll.user32/gdi32/kernel32 used by other modules.
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _user32.DefWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
    _user32.DefWindowProcW.restype = ctypes.c_ssize_t

    _user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
    _user32.RegisterClassExW.restype = ctypes.c_uint16

    _user32.CreateWindowExW.argtypes = [
        ctypes.c_uint32, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    _user32.CreateWindowExW.restype = ctypes.c_void_p

    _user32.DestroyWindow.argtypes = [ctypes.c_void_p]
    _user32.DestroyWindow.restype = ctypes.c_bool

    _user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _user32.ShowWindow.restype = ctypes.c_bool

    _user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    _user32.IsWindowVisible.restype = ctypes.c_bool

    _user32.IsIconic.argtypes = [ctypes.c_void_p]
    _user32.IsIconic.restype = ctypes.c_bool

    _user32.IsZoomed.argtypes = [ctypes.c_void_p]
    _user32.IsZoomed.restype = ctypes.c_bool

    _user32.GetWindow.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    _user32.GetWindow.restype = ctypes.c_void_p

    _user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(_RECT)]
    _user32.GetWindowRect.restype = ctypes.c_bool

    _user32.SetWindowPos.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint
    ]
    _user32.SetWindowPos.restype = ctypes.c_bool

    _user32.SetWindowRgn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool]
    _user32.SetWindowRgn.restype = ctypes.c_int

    _user32.GetDC.argtypes = [ctypes.c_void_p]
    _user32.GetDC.restype = ctypes.c_void_p

    _user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _user32.ReleaseDC.restype = ctypes.c_int

    _user32.UpdateLayeredWindow.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(_POINT), ctypes.POINTER(_SIZE),
        ctypes.c_void_p, ctypes.POINTER(_POINT), ctypes.c_uint32, ctypes.POINTER(_BLENDFUNCTION), ctypes.c_uint32,
    ]
    _user32.UpdateLayeredWindow.restype = ctypes.c_bool

    _gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    _gdi32.CreateCompatibleDC.restype = ctypes.c_void_p

    _gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
    _gdi32.DeleteDC.restype = ctypes.c_bool

    _gdi32.CreateDIBSection.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_BITMAPINFOHEADER), ctypes.c_uint,
        ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, ctypes.c_uint32,
    ]
    _gdi32.CreateDIBSection.restype = ctypes.c_void_p

    _gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _gdi32.SelectObject.restype = ctypes.c_void_p

    _gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    _gdi32.DeleteObject.restype = ctypes.c_bool

    _gdi32.CreateRoundRectRgn.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int
    ]
    _gdi32.CreateRoundRectRgn.restype = ctypes.c_void_p

    _kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
    _kernel32.GetModuleHandleW.restype = ctypes.c_void_p


def _ensure_shell_class() -> bool:
    global _CLASS_REGISTERED, _WNDPROC_REF
    if sys.platform != "win32":
        return False
    if _CLASS_REGISTERED:
        return True
    try:
        def _wndproc(hwnd, msg, wparam, lparam):
            return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        _WNDPROC_REF = _WNDPROCTYPE(_wndproc)
        hinst = _kernel32.GetModuleHandleW(None)
        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc.lpfnWndProc = _WNDPROC_REF
        wc.hInstance = hinst
        wc.lpszClassName = _CLASS_NAME
        _user32.RegisterClassExW(ctypes.byref(wc))
        _CLASS_REGISTERED = True
        return True
    except Exception:
        return False


class LayeredRoundedShell:
    """Win32 UpdateLayeredWindow 32-bit antialiased rounded backing shell (matches audio-splitter)."""

    def __init__(self, fill_hex: str = BG_SURFACE, border_hex: str = BORDER_COLOR, radius: int = RADIUS) -> None:
        self._fill_hex = fill_hex
        self._border_hex = border_hex
        self._radius = radius
        self._hwnd: int = 0
        self._disposed = False
        self._shown = False
        self._last_w = 0
        self._last_h = 0
        self._last_x = -(1 << 30)
        self._last_y = -(1 << 30)
        self._last_radius = -1.0
        self._has_host_region = False
        self._last_region_w = 0
        self._last_region_h = 0
        self._last_region_radius = -1.0

    @property
    def is_shown(self) -> bool:
        return self._shown and not self._disposed and bool(self._hwnd)

    def bottom_hwnd(self, host: QWidget) -> int:
        """Return the bottom-most HWND to use as Z-order anchor (shell if visible, else host)."""
        if self.is_shown:
            return self._hwnd
        if host is not None:
            try:
                return int(host.winId())
            except Exception:
                return 0
        return 0

    def _ensure_handle(self) -> int:
        if self._disposed or sys.platform != "win32":
            return 0
        if self._hwnd:
            return self._hwnd
        if not _ensure_shell_class():
            return 0
        try:
            hinst = _kernel32.GetModuleHandleW(None)
            ex_style = _WS_EX_LAYERED | _WS_EX_TRANSPARENT | _WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE
            hwnd = _user32.CreateWindowExW(
                ex_style,
                _CLASS_NAME,
                "",
                _WS_POPUP,
                0,
                0,
                1,
                1,
                None,
                None,
                hinst,
                None,
            )
            self._hwnd = int(hwnd) if hwnd else 0
            return self._hwnd
        except Exception:
            return 0

    def hide_shell(self) -> None:
        if not self._shown or not self._hwnd or sys.platform != "win32":
            return
        try:
            _user32.ShowWindow(ctypes.c_void_p(self._hwnd), _SW_HIDE)
        except Exception:
            pass
        self._shown = False

    def clear_host_region(self, host: QWidget) -> None:
        if self._has_host_region and sys.platform == "win32" and host is not None:
            try:
                hwnd = int(host.winId())
                if hwnd:
                    _user32.SetWindowRgn(ctypes.c_void_p(hwnd), None, True)
            except Exception:
                pass
        self._has_host_region = False
        self._last_region_w = 0
        self._last_region_h = 0
        self._last_region_radius = -1.0

    def _get_host_rect(self, host_hwnd: int) -> tuple[int, int, int, int] | None:
        rc = _RECT()
        if not _user32.GetWindowRect(ctypes.c_void_p(host_hwnd), ctypes.byref(rc)):
            return None
        return rc.left, rc.top, rc.right - rc.left, rc.bottom - rc.top

    def _apply_host_inset_region(self, host_hwnd: int, w: int, h: int, radius: float) -> None:
        if (
            self._has_host_region
            and w == self._last_region_w
            and h == self._last_region_h
            and abs(radius - self._last_region_radius) < 0.01
        ):
            return
        inset = int(round(_REGION_INSET_PX))
        if w - inset * 2 <= 2 or h - inset * 2 <= 2:
            if self._has_host_region:
                _user32.SetWindowRgn(ctypes.c_void_p(host_hwnd), None, False)
                self._has_host_region = False
            return
        inner_r = max(1.0, radius - _REGION_INSET_PX)
        diam = max(2, int(round(inner_r * 2.0)))
        rgn = _gdi32.CreateRoundRectRgn(inset, inset, w - inset + 1, h - inset + 1, diam, diam)
        if rgn:
            if _user32.SetWindowRgn(ctypes.c_void_p(host_hwnd), rgn, False):
                self._has_host_region = True
                self._last_region_w = w
                self._last_region_h = h
                self._last_region_radius = radius
            else:
                _gdi32.DeleteObject(ctypes.c_void_p(rgn))

    def _render_layered_bitmap(self, x: int, y: int, w: int, h: int, radius: float) -> None:
        if not self._hwnd or w <= 0 or h <= 0:
            return
        img = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)
        p = QPainter(img)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        path = QPainterPath()
        path.addRoundedRect(QRectF(0.5, 0.5, w - 1.0, h - 1.0), radius, radius)
        p.fillPath(path, QColor(self._fill_hex))
        p.setPen(QPen(QColor(self._border_hex), 1.0))
        p.drawPath(path)
        p.end()

        screen_dc = _user32.GetDC(None)
        mem_dc = None
        h_bitmap = None
        old_bitmap = None
        try:
            mem_dc = _gdi32.CreateCompatibleDC(screen_dc)
            bmi = _BITMAPINFOHEADER()
            bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.biWidth = w
            bmi.biHeight = -h  # top-down 32bpp matching QImage scanline order
            bmi.biPlanes = 1
            bmi.biBitCount = 32
            bmi.biCompression = _BI_RGB
            p_bits = ctypes.c_void_p()
            h_bitmap = _gdi32.CreateDIBSection(
                mem_dc, ctypes.byref(bmi), _DIB_RGB_COLORS, ctypes.byref(p_bits), None, 0
            )
            if not h_bitmap or not p_bits.value:
                return
            buf = img.bits()
            src = (ctypes.c_ubyte * (w * h * 4)).from_buffer(buf)
            ctypes.memmove(p_bits.value, src, w * h * 4)

            old_bitmap = _gdi32.SelectObject(mem_dc, h_bitmap)
            sz = _SIZE(w, h)
            pt_src = _POINT(0, 0)
            pt_dst = _POINT(x, y)
            blend = _BLENDFUNCTION(_AC_SRC_OVER, 0, 255, _AC_SRC_ALPHA)
            _user32.UpdateLayeredWindow(
                ctypes.c_void_p(self._hwnd),
                screen_dc,
                ctypes.byref(pt_dst),
                ctypes.byref(sz),
                mem_dc,
                ctypes.byref(pt_src),
                0,
                ctypes.byref(blend),
                _ULW_ALPHA,
            )
        finally:
            if old_bitmap and mem_dc:
                _gdi32.SelectObject(mem_dc, old_bitmap)
            if h_bitmap:
                _gdi32.DeleteObject(h_bitmap)
            if mem_dc:
                _gdi32.DeleteDC(mem_dc)
            if screen_dc:
                _user32.ReleaseDC(None, screen_dc)

    def _ensure_visible_and_z_order(self, host_hwnd: int) -> None:
        if not self._hwnd:
            return
        if not self._shown:
            _user32.ShowWindow(ctypes.c_void_p(self._hwnd), _SW_SHOWNOACTIVATE)
            self._shown = True
        nxt = _user32.GetWindow(ctypes.c_void_p(host_hwnd), _GW_HWNDNEXT)
        if int(nxt or 0) != self._hwnd:
            _user32.SetWindowPos(
                ctypes.c_void_p(self._hwnd),
                ctypes.c_void_p(host_hwnd),
                0,
                0,
                0,
                0,
                _SWP_NOACTIVATE | _SWP_NOMOVE | _SWP_NOSIZE,
            )

    def _update_surface(self, host_hwnd: int, x: int, y: int, w: int, h: int, radius: float) -> None:
        need_redraw = w != self._last_w or h != self._last_h or abs(radius - self._last_radius) > 0.01
        if need_redraw:
            self._render_layered_bitmap(x, y, w, h, radius)
            self._last_w = w
            self._last_h = h
            self._last_x = x
            self._last_y = y
            self._last_radius = radius
        elif x != self._last_x or y != self._last_y:
            _user32.SetWindowPos(
                ctypes.c_void_p(self._hwnd),
                ctypes.c_void_p(host_hwnd),
                x,
                y,
                0,
                0,
                _SWP_NOACTIVATE | _SWP_NOSIZE,
            )
            self._last_x = x
            self._last_y = y
        self._ensure_visible_and_z_order(host_hwnd)

    def sync(self, host: QWidget, *, active: bool) -> None:
        """Sync shell geometry, antialiased bitmap, Z-order, and host inset region."""
        if self._disposed or sys.platform != "win32" or host is None:
            return
        try:
            host_hwnd = int(host.winId())
        except Exception:
            return
        if not host_hwnd:
            return

        rect = self._get_host_rect(host_hwnd)
        if rect is None:
            # Offscreen / non-Win32-backed widget
            return
        x, y, w, h = rect

        iconic = bool(_user32.IsIconic(ctypes.c_void_p(host_hwnd)))
        zoomed = bool(_user32.IsZoomed(ctypes.c_void_p(host_hwnd)))
        can_show = active and host.isVisible() and not host.isMaximized() and not iconic and not zoomed and w > 6 and h > 6

        if not can_show:
            self.hide_shell()
            if not active or host.isMaximized() or zoomed:
                self.clear_host_region(host)
            return

        if not self._ensure_handle():
            return

        dpr = max(1.0, float(host.devicePixelRatioF()))
        radius = max(1.0, min(float(self._radius) * dpr, min(w, h) / 2.0 - 1.0))
        shrinking = (self._last_region_w > 0 and w < self._last_region_w) or (
            self._last_region_h > 0 and h < self._last_region_h
        )
        if shrinking:
            self._apply_host_inset_region(host_hwnd, w, h, radius)
        self._update_surface(host_hwnd, x, y, w, h, radius)
        if not shrinking:
            self._apply_host_inset_region(host_hwnd, w, h, radius)

    def sync_on_window_pos_changing(self, host: QWidget, msg_ptr, *, active: bool) -> None:
        """Synchronously track shell before SetWindowPos commits host geometry (prevents resize lag/flicker)."""
        if self._disposed or sys.platform != "win32" or host is None:
            return
        try:
            msg = wintypes.MSG.from_address(int(msg_ptr))
            if msg.message == _WM_WINDOWPOSCHANGED and msg.lParam:
                wp = _WINDOWPOS.from_address(int(msg.lParam))
                if wp.flags & _SWP_SHOWWINDOW:
                    self.sync(host, active=active)
                elif self.is_shown and not (wp.flags & _SWP_NOZORDER):
                    self.sync_z_order(host)
                return
            if msg.message != _WM_WINDOWPOSCHANGING or not msg.lParam:
                return
            wp = _WINDOWPOS.from_address(int(msg.lParam))
            if wp.flags & _SWP_HIDEWINDOW:
                self.hide_shell()
                return
            no_move = bool(wp.flags & _SWP_NOMOVE)
            no_size = bool(wp.flags & _SWP_NOSIZE)
            if no_move and no_size:
                return
            host_hwnd = int(msg.hWnd or 0)
            if not host_hwnd:
                return
            is_showing = bool(wp.flags & _SWP_SHOWWINDOW)
            if (
                not active
                or (not is_showing and not _user32.IsWindowVisible(ctypes.c_void_p(host_hwnd)))
                or _user32.IsIconic(ctypes.c_void_p(host_hwnd))
                or _user32.IsZoomed(ctypes.c_void_p(host_hwnd))
                or host.isMaximized()
            ):
                return
            cur = self._get_host_rect(host_hwnd)
            if cur is None:
                return
            x = cur[0] if no_move else int(wp.x)
            y = cur[1] if no_move else int(wp.y)
            w = cur[2] if no_size else int(wp.cx)
            h = cur[3] if no_size else int(wp.cy)
            if w <= 6 or h <= 6:
                return
            if not self._ensure_handle():
                return
            dpr = max(1.0, float(host.devicePixelRatioF()))
            radius = max(1.0, min(float(self._radius) * dpr, min(w, h) / 2.0 - 1.0))
            shrinking = (self._last_w > 0 and w < self._last_w) or (self._last_h > 0 and h < self._last_h)
            growing = (self._last_w > 0 and w > self._last_w) or (self._last_h > 0 and h > self._last_h)
            if shrinking and not growing:
                self._apply_host_inset_region(host_hwnd, w, h, radius)
            self._update_surface(host_hwnd, x, y, w, h, radius)
        except Exception:
            pass

    def sync_z_order(self, host: QWidget) -> None:
        """Keep shell directly behind host in Z-order without activating."""
        if not self.is_shown or sys.platform != "win32" or host is None:
            return
        try:
            host_hwnd = int(host.winId())
            if host_hwnd:
                self._ensure_visible_and_z_order(host_hwnd)
        except Exception:
            pass

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        self._shown = False
        if self._hwnd and sys.platform == "win32":
            try:
                _user32.DestroyWindow(ctypes.c_void_p(self._hwnd))
            except Exception:
                pass
        self._hwnd = 0
