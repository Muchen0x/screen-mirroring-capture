"""Frameless unified-surface window & dialog chrome with Windows DWM rounding and resize."""

from __future__ import annotations

import ctypes
import sys

from PySide6.QtCore import QEvent, QObject, QPoint, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractSpinBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .theme import (
    BG_SURFACE,
    BORDER_COLOR,
    ERROR,
    RADIUS,
    RESIZE_BORDER,
    TEXT_PRIMARY,
    TITLEBAR_HEIGHT,
    app_icon,
    draw_vector_icon,
    ui_font,
)

# Win32 window message & hit-test constants
_WM_GETMINMAXINFO = 0x0024
_WM_NCHITTEST = 0x0084
_MONITOR_DEFAULTTONEAREST = 0x00000002
_DWMWA_WINDOW_CORNER_PREFERENCE = 33
_DWMWCP_DONOTROUND = 1
_DWMWCP_ROUND = 2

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


class _WIN32_POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _WIN32_RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _WIN32_MINMAXINFO(ctypes.Structure):
    _fields_ = [
        ("ptReserved", _WIN32_POINT),
        ("ptMaxSize", _WIN32_POINT),
        ("ptMaxPosition", _WIN32_POINT),
        ("ptMinTrackSize", _WIN32_POINT),
        ("ptMaxTrackSize", _WIN32_POINT),
    ]


class _WIN32_MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("rcMonitor", _WIN32_RECT),
        ("rcWork", _WIN32_RECT),
        ("dwFlags", ctypes.c_uint),
    ]


def _compute_maximized_minmax(
    rc_monitor: tuple[int, int, int, int],
    rc_work: tuple[int, int, int, int],
) -> tuple[int, int, int, int]:
    """Compute (ptMaxPosition.x, ptMaxPosition.y, ptMaxSize.x, ptMaxSize.y) relative to monitor."""
    mon_l, mon_t, _mon_r, _mon_b = rc_monitor
    wrk_l, wrk_t, wrk_r, wrk_b = rc_work
    return (wrk_l - mon_l, wrk_t - mon_t, wrk_r - wrk_l, wrk_b - wrk_t)


def apply_dwm_round_corners(widget: QWidget, *, rounded: bool = True) -> None:
    """Ask Windows 11 DWM to toggle native rounded corners (round when normal, square when maximized)."""
    if sys.platform != "win32":
        return
    try:
        hwnd = int(widget.winId())
        dwmapi = ctypes.windll.dwmapi
        pref = ctypes.c_int(_DWMWCP_ROUND if rounded else _DWMWCP_DONOTROUND)
        dwmapi.DwmSetWindowAttribute(
            hwnd, _DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(pref), ctypes.sizeof(pref)
        )
    except Exception:
        pass


class CaptionButton(QAbstractButton):
    """Frameless window caption button (Minimize / Maximize / Restore / Close)."""

    def __init__(self, glyph: str, *, is_close: bool = False, neutral_close: bool = False, parent: QWidget | None = None):
        super().__init__(parent)
        self._glyph = glyph
        self._is_close = is_close
        self._neutral_close = neutral_close
        self._hovered = False
        self._pressed = False
        self.setFixedSize(36, 26)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.ArrowCursor)

    def set_glyph(self, glyph: str) -> None:
        if self._glyph != glyph:
            self._glyph = glyph
            self.update()

    def enterEvent(self, event: QEvent) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self._hovered = False
        self._pressed = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            self._pressed = True
            self.update()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._pressed = False
        self.update()
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(2.0, 2.0, self.width() - 4.0, self.height() - 4.0)

        fg = QColor(TEXT_PRIMARY)
        if self._hovered or self._pressed:
            if self._is_close and not self._neutral_close:
                bg = QColor("#B42318") if self._pressed else QColor(ERROR)
                fg = QColor("#FFFFFF")
            else:
                bg = QColor(0, 0, 0, 26 if self._pressed else 15)
            p.setPen(Qt.NoPen)
            p.setBrush(bg)
            p.drawRoundedRect(rect, RADIUS - 2, RADIUS - 2)

        icon_box = QRectF(
            (self.width() - 12) / 2.0,
            (self.height() - 12) / 2.0,
            12.0,
            12.0,
        )
        draw_vector_icon(p, self._glyph, icon_box, fg, pen_width=1.25)


class TitleBar(QWidget):
    """Unified 32px frameless title bar matching the main surface."""

    minimizeRequested = Signal()
    maximizeRequested = Signal()
    closeRequested = Signal()

    def __init__(
        self,
        title: str,
        *,
        show_icon: bool = True,
        show_min: bool = True,
        show_max: bool = True,
        neutral_close: bool = False,
        height: int = TITLEBAR_HEIGHT,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setFixedHeight(height)
        self.setAttribute(Qt.WA_StyledBackground, False)

        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(10, 0, 4, 0)
        self._layout.setSpacing(2)

        self._icon_label: QLabel | None = None
        if show_icon:
            self._icon_label = QLabel(self)
            self._icon_label.setFixedSize(16, 16)
            ico = app_icon()
            if not ico.isNull():
                self._icon_label.setPixmap(ico.pixmap(QSize(16, 16)))
            self._layout.addWidget(self._icon_label)
            self._layout.addSpacing(6)

        self._title_label = QLabel(title, self)
        self._title_label.setFont(ui_font(9.2, bold=False))
        self._title_label.setStyleSheet(f"color: {TEXT_PRIMARY}; background: transparent;")
        self._layout.addWidget(self._title_label)
        self._layout.addStretch(1)

        # Container for custom tool icons placed left of caption controls
        self._actions_layout = QHBoxLayout()
        self._actions_layout.setContentsMargins(0, 0, 4, 0)
        self._actions_layout.setSpacing(2)
        self._layout.addLayout(self._actions_layout)

        self.btn_min: CaptionButton | None = None
        self.btn_max: CaptionButton | None = None
        if show_min:
            self.btn_min = CaptionButton("minimize", parent=self)
            self.btn_min.setToolTip("最小化")
            self.btn_min.clicked.connect(self.minimizeRequested.emit)
            self._layout.addWidget(self.btn_min)
        if show_max:
            self.btn_max = CaptionButton("maximize", parent=self)
            self.btn_max.setToolTip("最大化")
            self.btn_max.clicked.connect(self.maximizeRequested.emit)
            self._layout.addWidget(self.btn_max)

        self.btn_close = CaptionButton("close", is_close=True, neutral_close=neutral_close, parent=self)
        self.btn_close.setToolTip("关闭")
        self.btn_close.clicked.connect(self.closeRequested.emit)
        self._layout.addWidget(self.btn_close)

        self._drag_pos: QPoint | None = None

    def add_action_widget(self, widget: QWidget) -> None:
        self._actions_layout.addWidget(widget)

    def set_title(self, text: str) -> None:
        self._title_label.setText(text)

    def sync_maximized(self, is_max: bool) -> None:
        if self.btn_max is not None:
            self.btn_max.set_glyph("restore" if is_max else "maximize")
            self.btn_max.setToolTip("还原" if is_max else "最大化")

    def is_interactive_child_at(self, local_pos: QPoint) -> bool:
        child = self.childAt(local_pos)
        while child is not None and child is not self:
            if isinstance(child, QAbstractButton):
                return True
            child = child.parentWidget()
        return False

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton and self.btn_max is not None:
            if not self.is_interactive_child_at(event.position().toPoint()):
                self.maximizeRequested.emit()
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton and not self.is_interactive_child_at(event.position().toPoint()):
            win = self.window()
            if win and win.windowHandle() and win.windowHandle().startSystemMove():
                event.accept()
                return
            self._drag_pos = event.globalPosition().toPoint() - win.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_pos is not None and (event.buttons() & Qt.LeftButton):
            self.window().move(event.globalPosition().toPoint() - self._drag_pos)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._drag_pos = None
        super().mouseReleaseEvent(event)


def _win32_getminmaxinfo(widget: QWidget, msg_ptr) -> tuple[bool, int]:
    """Handle Win32 WM_GETMINMAXINFO so maximizing respects taskbar & secondary monitor work area."""
    if sys.platform != "win32":
        return False, 0
    try:
        from ctypes import wintypes

        msg = wintypes.MSG.from_address(int(msg_ptr))
        if msg.message != _WM_GETMINMAXINFO:
            return False, 0

        user32 = ctypes.windll.user32
        hmon = user32.MonitorFromWindow(msg.hWnd, _MONITOR_DEFAULTTONEAREST)
        if not hmon:
            return False, 0
        mi = _WIN32_MONITORINFO()
        mi.cbSize = ctypes.sizeof(_WIN32_MONITORINFO)
        if not user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            return False, 0

        pos_x, pos_y, max_w, max_h = _compute_maximized_minmax(
            (mi.rcMonitor.left, mi.rcMonitor.top, mi.rcMonitor.right, mi.rcMonitor.bottom),
            (mi.rcWork.left, mi.rcWork.top, mi.rcWork.right, mi.rcWork.bottom),
        )
        mmi = _WIN32_MINMAXINFO.from_address(msg.lParam)
        mmi.ptMaxPosition.x = pos_x
        mmi.ptMaxPosition.y = pos_y
        mmi.ptMaxSize.x = max_w
        mmi.ptMaxSize.y = max_h

        dpr = widget.devicePixelRatioF() or 1.0
        min_w = widget.minimumWidth()
        min_h = widget.minimumHeight()
        if min_w > 0:
            mmi.ptMinTrackSize.x = max(mmi.ptMinTrackSize.x, int(round(min_w * dpr)))
        if min_h > 0:
            mmi.ptMinTrackSize.y = max(mmi.ptMinTrackSize.y, int(round(min_h * dpr)))
        return True, 0
    except Exception:
        pass
    return False, 0


def _win32_nchittest(widget: QWidget, msg_ptr, titlebar: TitleBar | None, resizable: bool) -> tuple[bool, int]:
    """Handle Win32 WM_NCHITTEST using physical GetWindowRect coords for mixed-DPI multi-monitor safety."""
    if sys.platform != "win32":
        return False, 0
    try:
        from ctypes import wintypes

        msg = wintypes.MSG.from_address(int(msg_ptr))
        if msg.message != _WM_NCHITTEST:
            return False, 0

        # Extract signed 16-bit physical screen coords from lParam
        lp = msg.lParam
        gx = ctypes.c_short(lp & 0xFFFF).value
        gy = ctypes.c_short((lp >> 16) & 0xFFFF).value

        win_rect = _WIN32_RECT()
        if not ctypes.windll.user32.GetWindowRect(msg.hWnd, ctypes.byref(win_rect)):
            return False, 0

        rx = gx - win_rect.left
        ry = gy - win_rect.top
        rw = win_rect.right - win_rect.left
        rh = win_rect.bottom - win_rect.top
        dpr = widget.devicePixelRatioF() or 1.0
        b_px = max(4, int(round(RESIZE_BORDER * dpr)))

        if resizable and not widget.isMaximized():
            left = rx < b_px
            right = rx >= rw - b_px
            top = ry < b_px
            bottom = ry >= rh - b_px
            if top and left:
                return True, _HTTOPLEFT
            if top and right:
                return True, _HTTOPRIGHT
            if bottom and left:
                return True, _HTBOTTOMLEFT
            if bottom and right:
                return True, _HTBOTTOMRIGHT
            if left:
                return True, _HTLEFT
            if right:
                return True, _HTRIGHT
            if top:
                return True, _HTTOP
            if bottom:
                return True, _HTBOTTOM

        if titlebar is not None and titlebar.isVisible():
            local = QPoint(int(round(rx / dpr)), int(round(ry / dpr)))
            tb_pos = titlebar.mapFrom(widget, local)
            if titlebar.rect().contains(tb_pos) and not titlebar.is_interactive_child_at(tb_pos):
                return True, _HTCAPTION
    except Exception:
        pass
    return False, 0


class GlobalInteractionFilter(QObject):
    """App-wide interaction polish matching audio-splitter:
    1. Prevent ComboBox/SpinBox from hijacking mouse wheel; forward to scroll area.
    2. Clicking blank surface clears text-input focus.
    """

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        et = event.type()
        if et == QEvent.Wheel:
            if isinstance(obj, (QComboBox, QAbstractSpinBox)):
                # Only allow wheel on combo when its popup is open
                if isinstance(obj, QComboBox) and obj.view().isVisible():
                    return False
                # Forward wheel to nearest QScrollArea ancestor
                p = obj.parentWidget()
                while p is not None:
                    if isinstance(p, QScrollArea):
                        p.verticalScrollBar().event(event)
                        return True
                    p = p.parentWidget()
                return True
        elif et == QEvent.MouseButtonPress:
            if isinstance(obj, QWidget) and not isinstance(obj, (QLineEdit, QComboBox, QAbstractSpinBox)):
                win = obj.window()
                if win is not None:
                    fw = win.focusWidget()
                    if isinstance(fw, (QLineEdit, QAbstractSpinBox)):
                        fw.clearFocus()
        return False


class FramelessWindow(QWidget):
    """Top-level frameless window with unified #F0F0F0 surface, 1px border, and Win32 resize."""

    def __init__(self, title: str, *, show_min: bool = True, show_max: bool = True, resizable: bool = True, parent: QWidget | None = None):
        super().__init__(parent)
        self._resizable = resizable
        self.setWindowTitle(title)
        self.setWindowFlags(
            Qt.Window
            | Qt.FramelessWindowHint
            | Qt.WindowSystemMenuHint
            | (Qt.WindowMinimizeButtonHint if show_min else Qt.Widget)
            | (Qt.WindowMaximizeButtonHint if show_max else Qt.Widget)
        )
        ico = app_icon()
        if not ico.isNull():
            self.setWindowIcon(ico)

        self._outer_layout = QVBoxLayout(self)
        self._outer_layout.setContentsMargins(1, 1, 1, 1)
        self._outer_layout.setSpacing(0)

        self.title_bar = TitleBar(title, show_min=show_min, show_max=show_max, parent=self)
        self.title_bar.minimizeRequested.connect(self.showMinimized)
        self.title_bar.maximizeRequested.connect(self._toggle_maximize)
        self.title_bar.closeRequested.connect(self.close)
        self._outer_layout.addWidget(self.title_bar)

        self.body_widget = QWidget(self)
        self.body_widget.setStyleSheet("background: transparent;")
        self._outer_layout.addWidget(self.body_widget, 1)

    def _toggle_maximize(self) -> None:
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        apply_dwm_round_corners(self, rounded=not self.isMaximized())

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange:
            is_max = self.isMaximized()
            self.title_bar.sync_maximized(is_max)
            m = 0 if is_max else 1
            self._outer_layout.setContentsMargins(m, m, m, m)
            apply_dwm_round_corners(self, rounded=not is_max)
            self.update()

    def nativeEvent(self, event_type, message):
        if event_type in (b"windows_generic_MSG", "windows_generic_MSG"):
            handled, result = _win32_getminmaxinfo(self, message)
            if handled:
                return True, result
            handled, result = _win32_nchittest(self, message, self.title_bar, self._resizable)
            if handled:
                return True, result
        return super().nativeEvent(event_type, message)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        if self.isMaximized():
            p.fillRect(self.rect(), QColor(BG_SURFACE))
        else:
            p.setPen(QPen(QColor(BORDER_COLOR), 1.0))
            p.setBrush(QColor(BG_SURFACE))
            p.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0), RADIUS, RADIUS)


class FramelessDialog(QDialog):
    """Unified frameless modal dialog with 32px titlebar, #F0F0F0 surface, and subtle border."""

    def __init__(self, title: str, parent: QWidget | None = None, *, resizable: bool = True):
        super().__init__(parent)
        self._resizable = resizable
        self.setWindowTitle(title)
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        ico = app_icon()
        if not ico.isNull():
            self.setWindowIcon(ico)

        self._outer_layout = QVBoxLayout(self)
        self._outer_layout.setContentsMargins(1, 1, 1, 1)
        self._outer_layout.setSpacing(0)

        self.title_bar = TitleBar(
            title,
            show_icon=False,
            show_min=False,
            show_max=False,
            neutral_close=True,
            parent=self,
        )
        self.title_bar.closeRequested.connect(self.reject)
        self._outer_layout.addWidget(self.title_bar)

        self.body_widget = QWidget(self)
        self.body_widget.setStyleSheet("background: transparent;")
        self._outer_layout.addWidget(self.body_widget, 1)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        apply_dwm_round_corners(self)

    def nativeEvent(self, event_type, message):
        if event_type in (b"windows_generic_MSG", "windows_generic_MSG"):
            handled, result = _win32_nchittest(self, message, self.title_bar, self._resizable)
            if handled:
                return True, result
        return super().nativeEvent(event_type, message)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.fillRect(self.rect(), QColor(BG_SURFACE))
        pen = QPen(QColor(BORDER_COLOR), 1.0)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        p.drawRect(QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0))
