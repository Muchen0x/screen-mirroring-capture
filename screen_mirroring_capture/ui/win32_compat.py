"""Isolated Win32 ctypes structures and WinDLL wrappers for UI modules.

Uses private ``ctypes.WinDLL`` instances instead of global ``ctypes.windll`` so
``argtypes`` / ``restype`` assignments never collide across modules or third-party
packages. All helpers degrade safely to no-ops on non-Windows platforms.
"""

from __future__ import annotations

import ctypes
import sys

MONITOR_DEFAULTTONEAREST = 2


class WIN32_POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class WIN32_RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class WIN32_NCCALCSIZE_PARAMS(ctypes.Structure):
    _fields_ = [
        ("rgrc", WIN32_RECT * 3),
        ("lppos", ctypes.c_void_p),
    ]


class WIN32_MINMAXINFO(ctypes.Structure):
    _fields_ = [
        ("ptReserved", WIN32_POINT),
        ("ptMaxSize", WIN32_POINT),
        ("ptMaxPosition", WIN32_POINT),
        ("ptMinTrackSize", WIN32_POINT),
        ("ptMaxTrackSize", WIN32_POINT),
    ]


class WIN32_MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("rcMonitor", WIN32_RECT),
        ("rcWork", WIN32_RECT),
        ("dwFlags", ctypes.c_uint),
    ]


_user32: ctypes.WinDLL | None = None
_gdi32: ctypes.WinDLL | None = None
_dwmapi: ctypes.WinDLL | None = None
_get_window_long_fn = None
_set_window_long_fn = None

if sys.platform == "win32":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    try:
        _dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        _dwmapi.DwmSetWindowAttribute.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_uint,
        ]
        _dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
    except OSError:
        _dwmapi = None

    _user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(WIN32_RECT)]
    _user32.GetWindowRect.restype = ctypes.c_bool

    _user32.SetWindowPos.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint,
    ]
    _user32.SetWindowPos.restype = ctypes.c_bool

    _user32.SetWindowRgn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool]
    _user32.SetWindowRgn.restype = ctypes.c_int

    _user32.MonitorFromWindow.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    _user32.MonitorFromWindow.restype = ctypes.c_void_p

    _user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(WIN32_MONITORINFO)]
    _user32.GetMonitorInfoW.restype = ctypes.c_bool

    _user32.IsZoomed.argtypes = [ctypes.c_void_p]
    _user32.IsZoomed.restype = ctypes.c_bool

    _user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    _user32.GetAsyncKeyState.restype = ctypes.c_short

    _user32.GetCursorPos.argtypes = [ctypes.POINTER(WIN32_POINT)]
    _user32.GetCursorPos.restype = ctypes.c_bool

    _get_window_long_fn = getattr(_user32, "GetWindowLongPtrW", _user32.GetWindowLongW)
    _set_window_long_fn = getattr(_user32, "SetWindowLongPtrW", _user32.SetWindowLongW)
    _get_window_long_fn.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _get_window_long_fn.restype = ctypes.c_ssize_t
    _set_window_long_fn.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
    _set_window_long_fn.restype = ctypes.c_ssize_t

    _gdi32.CreateRoundRectRgn.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
    ]
    _gdi32.CreateRoundRectRgn.restype = ctypes.c_void_p

    _gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    _gdi32.DeleteObject.restype = ctypes.c_bool


def get_window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    """Return ``(left, top, right, bottom)`` in physical screen pixels, or None."""
    if _user32 is None or not hwnd:
        return None
    rc = WIN32_RECT()
    if _user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rc)):
        return int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)
    return None


def set_window_pos(
    hwnd: int,
    insert_after: int,
    x: int,
    y: int,
    w: int,
    h: int,
    flags: int,
) -> bool:
    if _user32 is None or not hwnd:
        return False
    return bool(
        _user32.SetWindowPos(
            ctypes.c_void_p(hwnd),
            ctypes.c_void_p(insert_after),
            int(x),
            int(y),
            int(w),
            int(h),
            int(flags),
        )
    )


def set_window_rgn(hwnd: int, rgn: int | None, redraw: bool = True) -> bool:
    if _user32 is None or not hwnd:
        return False
    rgn_ptr = ctypes.c_void_p(rgn) if rgn else None
    return bool(_user32.SetWindowRgn(ctypes.c_void_p(hwnd), rgn_ptr, bool(redraw)))


def create_round_rect_rgn(x1: int, y1: int, x2: int, y2: int, w_ellipse: int, h_ellipse: int) -> int | None:
    if _gdi32 is None:
        return None
    rgn = _gdi32.CreateRoundRectRgn(int(x1), int(y1), int(x2), int(y2), int(w_ellipse), int(h_ellipse))
    return int(rgn) if rgn else None


def delete_gdi_object(handle: int) -> bool:
    if _gdi32 is None or not handle:
        return False
    return bool(_gdi32.DeleteObject(ctypes.c_void_p(handle)))


def dwm_set_window_attribute_int(hwnd: int, attr: int, value: int) -> bool:
    if _dwmapi is None or not hwnd:
        return False
    val = ctypes.c_int(int(value))
    hr = _dwmapi.DwmSetWindowAttribute(
        ctypes.c_void_p(hwnd),
        int(attr),
        ctypes.byref(val),
        ctypes.sizeof(val),
    )
    return hr == 0


def get_monitor_info_for_window(
    hwnd: int,
) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]] | None:
    """Return ``((mon_l, mon_t, mon_r, mon_b), (wrk_l, wrk_t, wrk_r, wrk_b))``."""
    if _user32 is None or not hwnd:
        return None
    hmon = _user32.MonitorFromWindow(ctypes.c_void_p(hwnd), MONITOR_DEFAULTTONEAREST)
    if not hmon:
        return None
    mi = WIN32_MONITORINFO()
    mi.cbSize = ctypes.sizeof(WIN32_MONITORINFO)
    if not _user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
        return None
    rc_mon = (int(mi.rcMonitor.left), int(mi.rcMonitor.top), int(mi.rcMonitor.right), int(mi.rcMonitor.bottom))
    rc_wrk = (int(mi.rcWork.left), int(mi.rcWork.top), int(mi.rcWork.right), int(mi.rcWork.bottom))
    return rc_mon, rc_wrk


def is_window_zoomed(hwnd: int) -> bool:
    if _user32 is None or not hwnd:
        return False
    return bool(_user32.IsZoomed(ctypes.c_void_p(hwnd)))


def get_window_long_ptr(hwnd: int, index: int) -> int:
    if _get_window_long_fn is None or not hwnd:
        return 0
    return int(_get_window_long_fn(ctypes.c_void_p(hwnd), int(index)))


def set_window_long_ptr(hwnd: int, index: int, value: int) -> int:
    if _set_window_long_fn is None or not hwnd:
        return 0
    return int(_set_window_long_fn(ctypes.c_void_p(hwnd), int(index), int(value)))


def is_key_down(vk_code: int) -> bool:
    if _user32 is None:
        return False
    return bool(_user32.GetAsyncKeyState(int(vk_code)) & 0x8000)


def get_cursor_pos() -> tuple[int, int]:
    if _user32 is None:
        return (0, 0)
    pt = WIN32_POINT()
    if _user32.GetCursorPos(ctypes.byref(pt)):
        return int(pt.x), int(pt.y)
    return (0, 0)
