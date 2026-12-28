"""Frameless unified-surface window & dialog chrome with Windows DWM rounding and resize."""

from __future__ import annotations

import ctypes
import sys

from PySide6.QtCore import QEvent, QObject, QPoint, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QContextMenuEvent,
    QEnterEvent,
    QGuiApplication,
    QMouseEvent,
    QPainter,
    QPen,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QScrollArea,
    QSizePolicy,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .rounded_shell import LayeredRoundedShell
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
    format_tooltip_urls,
    ui_font,
)
from .win32_compat import WIN32_MINMAXINFO as _WIN32_MINMAXINFO
from .win32_compat import WIN32_NCCALCSIZE_PARAMS as _WIN32_NCCALCSIZE_PARAMS
from .win32_compat import (
    create_round_rect_rgn,
    delete_gdi_object,
    dwm_set_window_attribute_int,
    get_monitor_info_for_window,
    get_window_long_ptr,
    get_window_rect,
    is_window_zoomed,
    set_window_long_ptr,
    set_window_pos,
    set_window_rgn,
)

# Win32 window message & hit-test constants
_WM_ERASEBKGND = 0x0014
_WM_GETMINMAXINFO = 0x0024
_WM_NCCALCSIZE = 0x0083
_WM_NCHITTEST = 0x0084
_MONITOR_DEFAULTTONEAREST = 0x00000002
_DWMWA_NCRENDERING_POLICY = 2
_DWMNCRP_DISABLED = 1
_DWMWA_WINDOW_CORNER_PREFERENCE = 33
_DWMWCP_DONOTROUND = 1
_DWMWCP_ROUND = 2
_GWL_STYLE = -16
_WS_THICKFRAME = 0x00040000
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_SWP_FRAMECHANGED = 0x0020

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
        if not hwnd:
            return
        dwm_set_window_attribute_int(
            hwnd,
            _DWMWA_WINDOW_CORNER_PREFERENCE,
            _DWMWCP_ROUND if rounded else _DWMWCP_DONOTROUND,
        )
    except Exception:
        pass


def disable_dwm_frame_and_rounding(widget: QWidget) -> None:
    """Disable Win11 DWM non-client drop shadow & system rounding (matches audio-splitter strategy)."""
    if sys.platform != "win32":
        return
    try:
        hwnd = int(widget.winId())
        if not hwnd:
            return
        dwm_set_window_attribute_int(hwnd, _DWMWA_NCRENDERING_POLICY, _DWMNCRP_DISABLED)
        dwm_set_window_attribute_int(hwnd, _DWMWA_WINDOW_CORNER_PREFERENCE, _DWMWCP_DONOTROUND)
        set_window_pos(
            hwnd,
            0,
            0,
            0,
            0,
            0,
            _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOZORDER | _SWP_NOACTIVATE | _SWP_FRAMECHANGED,
        )
    except Exception:
        pass


def apply_rounded_window_region(widget: QWidget, *, radius: int = RADIUS, rounded: bool = True) -> None:
    """Clip an opaque Win32 window to a rounded rectangle (or clear region when maximized) without resize flicker."""
    if sys.platform != "win32" or not widget.isVisible():
        return
    try:
        hwnd = int(widget.winId())
        if not hwnd:
            return
        if not rounded:
            if getattr(widget, "_last_rgn_key", None) != (hwnd, 0, 0, False):
                setattr(widget, "_last_rgn_key", (hwnd, 0, 0, False))
                set_window_rgn(hwnd, None, True)
            return
        rc = get_window_rect(hwnd)
        if rc is None:
            return
        w_px = rc[2] - rc[0]
        h_px = rc[3] - rc[1]
        if w_px <= 0 or h_px <= 0:
            return
        dpr = max(1.0, float(widget.devicePixelRatioF()))
        diam = max(2, int(round(radius * 2 * dpr)))
        key = (hwnd, w_px, h_px, diam)
        if getattr(widget, "_last_rgn_key", None) == key:
            return
        rgn = create_round_rect_rgn(0, 0, w_px + 1, h_px + 1, diam, diam)
        if rgn:
            setattr(widget, "_last_rgn_key", key)
            if not set_window_rgn(hwnd, rgn, True):
                delete_gdi_object(rgn)
    except Exception:
        pass


def _win32_erasebkgnd(msg_ptr) -> tuple[bool, int]:
    """Swallow WM_ERASEBKGND to prevent white/black GDI flash during live window resize."""
    if sys.platform != "win32":
        return False, 0
    try:
        from ctypes import wintypes

        msg = wintypes.MSG.from_address(int(msg_ptr))
        if msg.message == _WM_ERASEBKGND:
            return True, 1
    except Exception:
        pass
    return False, 0


class CaptionButton(QAbstractButton):
    """Frameless window caption button (Minimize / Maximize / Restore / Close)."""

    def __init__(self, glyph: str, *, is_close: bool = False, neutral_close: bool = False, parent: QWidget | None = None):
        super().__init__(parent)
        self._glyph = glyph
        self._is_close = is_close
        self._neutral_close = neutral_close
        self._hovered = False
        self._pressed = False
        self.setFixedSize(36, 30)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.ArrowCursor)

    def set_glyph(self, glyph: str) -> None:
        if self._glyph != glyph:
            self._glyph = glyph
            self.update()

    def enterEvent(self, event: QEnterEvent) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self._hovered = False
        self._pressed = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            self.update()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._pressed = False
        self.update()
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(2.0, 2.0, self.width() - 4.0, self.height() - 4.0)

        fg = QColor(TEXT_PRIMARY)
        if self._hovered or self._pressed:
            if self._is_close and not self._neutral_close:
                bg = QColor("#B42318") if self._pressed else QColor(ERROR)
                fg = QColor("#FFFFFF")
            else:
                bg = QColor(0, 0, 0, 26 if self._pressed else 15)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(bg)
            p.drawRoundedRect(rect, RADIUS - 2, RADIUS - 2)

        icon_box = QRectF(
            (self.width() - 14) / 2.0,
            (self.height() - 14) / 2.0,
            14.0,
            14.0,
        )
        draw_vector_icon(p, self._glyph, icon_box, fg, pen_width=1.35)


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
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)

        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(8, 0, 6, 0)
        self._layout.setSpacing(2)

        self._icon_label: QLabel | None = None
        if show_icon:
            self._icon_label = QLabel(self)
            self._icon_label.setFixedSize(16, 16)
            self._icon_label.setStyleSheet("background: transparent;")
            ico = app_icon()
            if not ico.isNull():
                self._icon_label.setPixmap(ico.pixmap(QSize(16, 16)))
            self._layout.addWidget(self._icon_label)
            self._layout.addSpacing(6)

        self._title_label = QLabel(title, self)
        self._title_label.setFont(ui_font(9.2, bold=False))
        self._title_label.setStyleSheet(f"color: {TEXT_PRIMARY}; background: transparent;")
        self._title_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._title_label.setMinimumWidth(64)
        self._layout.addWidget(self._title_label, 1)

        # Container for custom tool icons placed left of caption controls
        self._actions_layout = QHBoxLayout()
        self._actions_layout.setContentsMargins(0, 0, 2, 0)
        self._actions_layout.setSpacing(2)
        self._layout.addLayout(self._actions_layout)

        # Crisp '|' vertical divider separating custom actions from window caption buttons
        self._actions_sep = QWidget(self)
        self._actions_sep.setFixedSize(9, 16)
        self._actions_sep.setStyleSheet("background: transparent;")
        sep_lay = QHBoxLayout(self._actions_sep)
        sep_lay.setContentsMargins(4, 1, 4, 1)
        sep_lay.setSpacing(0)
        sep_line = QWidget(self._actions_sep)
        sep_line.setFixedWidth(1)
        sep_line.setStyleSheet("background-color: #CBD5E1;")
        sep_lay.addWidget(sep_line)
        self._actions_sep.setVisible(False)
        self._layout.addWidget(self._actions_sep, 0, Qt.AlignmentFlag.AlignVCenter)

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
        self._actions_sep.setVisible(True)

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
        if event.button() == Qt.MouseButton.LeftButton and self.btn_max is not None:
            if not self.is_interactive_child_at(event.position().toPoint()):
                self.maximizeRequested.emit()
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and not self.is_interactive_child_at(event.position().toPoint()):
            win = self.window()
            if win and win.windowHandle() and win.windowHandle().startSystemMove():
                event.accept()
                return
            self._drag_pos = event.globalPosition().toPoint() - win.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_pos is not None and (event.buttons() & Qt.MouseButton.LeftButton):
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

        mon_info = get_monitor_info_for_window(int(msg.hWnd or 0))
        if mon_info is None:
            return False, 0
        rc_mon, rc_wrk = mon_info

        pos_x, pos_y, max_w, max_h = _compute_maximized_minmax(rc_mon, rc_wrk)
        mmi = _WIN32_MINMAXINFO.from_address(msg.lParam)
        mmi.ptMaxPosition.x = pos_x
        mmi.ptMaxPosition.y = pos_y
        mmi.ptMaxSize.x = max_w
        mmi.ptMaxSize.y = max_h

        dpr = widget.devicePixelRatioF() or 1.0
        dyn_fn = getattr(widget, "dynamic_minimum_size", None)
        dyn_sz = dyn_fn() if callable(dyn_fn) else None
        if dyn_sz is not None:
            min_w = dyn_sz.width()
            min_h = dyn_sz.height()
        else:
            min_w = widget.minimumWidth()
            min_h = widget.minimumHeight()
        mmi.ptMinTrackSize.x = max(1, int(round(min_w * dpr))) if min_w > 0 else 1
        mmi.ptMinTrackSize.y = max(1, int(round(min_h * dpr))) if min_h > 0 else 1
        return True, 0
    except Exception:
        pass
    return False, 0


def _apply_win32_resizable_style(widget: QWidget) -> None:
    """Enable Win32 WS_THICKFRAME on frameless windows so native edge/corner resizing works."""
    if sys.platform != "win32":
        return
    try:
        hwnd = int(widget.winId())
        if not hwnd:
            return
        style = get_window_long_ptr(hwnd, _GWL_STYLE)
        if not (style & _WS_THICKFRAME):
            set_window_long_ptr(hwnd, _GWL_STYLE, style | _WS_THICKFRAME)
            set_window_pos(
                hwnd,
                0,
                0,
                0,
                0,
                0,
                _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOZORDER | _SWP_NOACTIVATE | _SWP_FRAMECHANGED,
            )
    except Exception:
        pass


def _win32_nccalcsize(msg_ptr) -> tuple[bool, int]:
    """Remove non-client frame margins added by WS_THICKFRAME while keeping maximized work-area fit."""
    if sys.platform != "win32":
        return False, 0
    try:
        from ctypes import wintypes

        msg = wintypes.MSG.from_address(int(msg_ptr))
        if msg.message != _WM_NCCALCSIZE:
            return False, 0
        if msg.wParam:
            hwnd = int(msg.hWnd or 0)
            if is_window_zoomed(hwnd):
                mon_info = get_monitor_info_for_window(hwnd)
                if mon_info is not None:
                    _rc_mon, rc_wrk = mon_info
                    params = _WIN32_NCCALCSIZE_PARAMS.from_address(msg.lParam)
                    rc = params.rgrc[0]
                    rc.left = max(rc.left, rc_wrk[0])
                    rc.top = max(rc.top, rc_wrk[1])
                    rc.right = min(rc.right, rc_wrk[2])
                    rc.bottom = min(rc.bottom, rc_wrk[3])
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

        win_rc = get_window_rect(int(msg.hWnd or 0))
        if win_rc is None:
            return False, 0

        rx = gx - win_rc[0]
        ry = gy - win_rc[1]
        rw = win_rc[2] - win_rc[0]
        rh = win_rc[3] - win_rc[1]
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

    _TIP_STYLESHEET = (
        'QLabel, QToolTip {'
        ' background-color: #FFFFFF;'
        ' color: #1F2328;'
        ' border: 1px solid #E2E6ED;'
        ' border-radius: 0px;'
        ' padding: 3px 6px;'
        ' margin: 0px;'
        ' font-family: "Microsoft YaHei UI";'
        ' font-size: 9pt;'
        ' font-weight: 400;'
        ' font-style: normal;'
        ' }'
    )

    def _enforce_tooltip_font(self, obj: QObject) -> None:
        if obj.property("_tip_enforcing"):
            return
        obj.setProperty("_tip_enforcing", True)
        try:
            target_font = ui_font(9, bold=False)
            cur_font = obj.font() if hasattr(obj, "font") else None
            if cur_font is None or cur_font.family() != target_font.family() or cur_font.pointSizeF() != target_font.pointSizeF() or cur_font.bold():
                set_font = getattr(obj, "setFont", None)
                if callable(set_font):
                    set_font(target_font)
            set_ss = getattr(obj, "setStyleSheet", None)
            get_ss = getattr(obj, "styleSheet", None)
            if callable(set_ss) and callable(get_ss) and get_ss() != self._TIP_STYLESHEET:
                set_ss(self._TIP_STYLESHEET)
            get_text = getattr(obj, "text", None)
            set_text = getattr(obj, "setText", None)
            if callable(get_text) and callable(set_text):
                cur_text = get_text()
                if isinstance(cur_text, str) and "://" in cur_text:
                    wrapped = format_tooltip_urls(cur_text)
                    if wrapped != cur_text:
                        set_text(wrapped)
            set_margin = getattr(obj, "setMargin", None)
            set_cm = getattr(obj, "setContentsMargins", None)
            if callable(set_margin):
                set_margin(0)
                if callable(set_cm):
                    set_cm(0, 0, 0, 0)
            adjust = getattr(obj, "adjustSize", None)
            if callable(adjust):
                adjust()
        finally:
            obj.setProperty("_tip_enforcing", False)

    @staticmethod
    def _show_chinese_text_context_menu(target: QWidget, global_pos: QPoint) -> bool:
        if not isinstance(target, (QLineEdit, QPlainTextEdit, QTextEdit)):
            return False
        if target.contextMenuPolicy() != Qt.ContextMenuPolicy.DefaultContextMenu:
            return False
        menu = QMenu(target)
        read_only = target.isReadOnly()
        if isinstance(target, QLineEdit):
            has_sel = target.hasSelectedText()
            has_text = bool(target.text())
            can_undo = target.isUndoAvailable()
            can_redo = target.isRedoAvailable()
        else:
            cursor = target.textCursor()
            has_sel = cursor.hasSelection()
            has_text = not target.document().isEmpty()
            can_undo = target.document().isUndoAvailable()
            can_redo = target.document().isRedoAvailable()

        if not read_only:
            act_undo = menu.addAction("撤销\tCtrl+Z")
            act_undo.setEnabled(can_undo)
            act_undo.triggered.connect(target.undo)

            act_redo = menu.addAction("重做\tCtrl+Y")
            act_redo.setEnabled(can_redo)
            act_redo.triggered.connect(target.redo)

            menu.addSeparator()

            act_cut = menu.addAction("剪切\tCtrl+X")
            act_cut.setEnabled(has_sel)
            act_cut.triggered.connect(target.cut)

        act_copy = menu.addAction("复制\tCtrl+C")
        act_copy.setEnabled(has_sel)
        act_copy.triggered.connect(target.copy)

        if not read_only:
            cb = QGuiApplication.clipboard()
            can_paste = bool(cb and cb.text())
            act_paste = menu.addAction("粘贴\tCtrl+V")
            act_paste.setEnabled(can_paste)
            act_paste.triggered.connect(target.paste)

            act_del = menu.addAction("删除")
            act_del.setEnabled(has_sel)
            if isinstance(target, QLineEdit):
                act_del.triggered.connect(target.del_)
            else:
                act_del.triggered.connect(lambda: target.textCursor().removeSelectedText())

        menu.addSeparator()

        act_all = menu.addAction("全选\tCtrl+A")
        act_all.setEnabled(has_text)
        act_all.triggered.connect(target.selectAll)

        menu.exec(global_pos)
        return True

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        et = event.type()
        if et == QEvent.Type.ContextMenu and isinstance(event, QContextMenuEvent):
            target: QWidget | None = None
            if isinstance(obj, (QLineEdit, QPlainTextEdit, QTextEdit)):
                target = obj
            elif isinstance(obj, QWidget):
                par = obj.parentWidget()
                if isinstance(par, (QPlainTextEdit, QTextEdit)):
                    target = par
            if target is not None and self._show_chinese_text_context_menu(target, event.globalPos()):
                event.accept()
                return True
        if (
            et in (QEvent.Type.Show, QEvent.Type.Polish, QEvent.Type.FontChange, QEvent.Type.StyleChange)
            and obj.metaObject().className() == "QTipLabel"
        ):
            self._enforce_tooltip_font(obj)
            return False
        if et == QEvent.Type.Show and isinstance(obj, QWidget) and obj.isWindow():
            if not obj.testAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips):
                obj.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
        if et == QEvent.Type.Wheel:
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
        elif et == QEvent.Type.MouseButtonPress:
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
        self._win32_resize_applied = False
        self.setWindowTitle(title)
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowSystemMenuHint
            | Qt.WindowType.NoDropShadowWindowHint
            | (Qt.WindowType.WindowMinimizeButtonHint if show_min else Qt.WindowType.Widget)
            | (Qt.WindowType.WindowMaximizeButtonHint if show_max else Qt.WindowType.Widget)
        )
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
        self._dwm_frame_disabled_hwnd = 0
        self.rounded_shell = LayeredRoundedShell()
        ico = app_icon()
        if not ico.isNull():
            self.setWindowIcon(ico)

        self._outer_layout = QVBoxLayout(self)
        self._outer_layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        self._outer_layout.setContentsMargins(1, 1, 1, 1)
        self._outer_layout.setSpacing(0)

        self.title_bar = TitleBar(title, show_min=show_min, show_max=show_max, parent=self)
        self.title_bar.minimizeRequested.connect(self.showMinimized)
        self.title_bar.maximizeRequested.connect(self._toggle_maximize)
        self.title_bar.closeRequested.connect(self.close)
        self._outer_layout.addWidget(self.title_bar)

        self.body_widget = QWidget(self)
        self.body_widget.setObjectName("FramelessBody")
        self.body_widget.setStyleSheet("QWidget#FramelessBody { background: transparent; }")
        self._outer_layout.addWidget(self.body_widget, 1)

    def _toggle_maximize(self) -> None:
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._resizable and not self._win32_resize_applied:
            self._win32_resize_applied = True
            _apply_win32_resizable_style(self)
        hwnd = int(self.winId()) if sys.platform == "win32" else 0
        if hwnd and self._dwm_frame_disabled_hwnd != hwnd:
            self._dwm_frame_disabled_hwnd = hwnd
            disable_dwm_frame_and_rounding(self)
        self.rounded_shell.sync(self, active=not self.isMaximized())

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.rounded_shell.sync(self, active=not self.isMaximized())

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        self.rounded_shell.sync(self, active=not self.isMaximized())

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self.rounded_shell.hide_shell()

    def closeEvent(self, event) -> None:
        super().closeEvent(event)
        if event.isAccepted():
            self.rounded_shell.dispose()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            is_max = self.isMaximized()
            self.title_bar.sync_maximized(is_max)
            m = 0 if is_max else 1
            self._outer_layout.setContentsMargins(m, m, m, m)
            self.rounded_shell.sync(self, active=not is_max)
            self.update()
        elif event.type() == QEvent.Type.ActivationChange and self.isActiveWindow():
            self.rounded_shell.sync_z_order(self)

    def nativeEvent(self, event_type, message):
        if event_type in (b"windows_generic_MSG", "windows_generic_MSG"):
            self.rounded_shell.sync_on_window_pos_changing(
                self, message, active=self.isVisible() and not self.isMaximized()
            )
            handled, result = _win32_erasebkgnd(message)
            if handled:
                return True, result
            if self._resizable:
                handled, result = _win32_nccalcsize(message)
                if handled:
                    return True, result
            handled, result = _win32_getminmaxinfo(self, message)
            if handled:
                return True, result
            handled, result = _win32_nchittest(self, message, self.title_bar, self._resizable)
            if handled:
                return True, result
        return super().nativeEvent(event_type, message)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.fillRect(self.rect(), QColor(BG_SURFACE))
        if not self.isMaximized() and not self.rounded_shell.is_shown:
            p.setPen(QPen(QColor(BORDER_COLOR), 1.0))
            p.setBrush(QColor(BG_SURFACE))
            p.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0), RADIUS, RADIUS)


class FramelessDialog(QDialog):
    """Unified frameless modal dialog with 32px titlebar, #F0F0F0 surface, and subtle border."""

    def __init__(self, title: str, parent: QWidget | None = None, *, resizable: bool = True):
        super().__init__(parent)
        self._resizable = resizable
        self._win32_resize_applied = False
        self._centered_once = False
        self.setWindowTitle(title)
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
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
        self.body_widget.setObjectName("FramelessBody")
        self.body_widget.setStyleSheet("QWidget#FramelessBody { background: transparent; }")
        self._outer_layout.addWidget(self.body_widget, 1)

    def _resolve_center_anchor(self) -> QWidget | None:
        """Resolve the visible operating window to center this dialog on."""
        def _usable(win: QWidget | None) -> bool:
            if win is None or win is self:
                return False
            if (win.windowFlags() & Qt.WindowType.WindowType_Mask) == Qt.WindowType.Popup:
                return False
            return bool(win.isVisible() and not win.isMinimized() and not win.frameGeometry().isEmpty())

        parent_w = self.parentWidget()
        parent_win = parent_w.window() if parent_w is not None else None
        active = QApplication.activeWindow()

        if isinstance(parent_win, QDialog) and _usable(parent_win):
            return parent_win

        if parent_win is not None and _usable(parent_win):
            if (
                active is not None
                and active is not parent_win
                and _usable(active)
                and type(parent_win).__name__ == "MainWindow"
            ):
                return active
            return parent_win

        if _usable(active):
            return active
        return None

    def _center_on_host(self) -> None:
        self.ensurePolished()
        lay = self.layout()
        if lay is not None:
            lay.activate()
        w = self.width() if self.width() > 0 else max(self.sizeHint().width(), 1)
        h = self.height() if self.height() > 0 else max(self.sizeHint().height(), 1)

        anchor = self._resolve_center_anchor()
        if anchor is not None:
            ar = anchor.frameGeometry()
            x = ar.x() + (ar.width() - w) // 2
            y = ar.y() + (ar.height() - h) // 2
            screen = anchor.screen() or QApplication.screenAt(ar.center()) or QApplication.primaryScreen()
        else:
            screen = self.screen() or QApplication.primaryScreen()
            if screen is None:
                return
            sr = screen.availableGeometry()
            x = sr.x() + (sr.width() - w) // 2
            y = sr.y() + (sr.height() - h) // 2

        if screen is not None:
            avail = screen.availableGeometry()
            if w <= avail.width():
                x = max(avail.left(), min(x, avail.right() - w + 1))
            else:
                x = avail.left()
            if h <= avail.height():
                y = max(avail.top(), min(y, avail.bottom() - h + 1))
            else:
                y = avail.top()
        self.move(x, y)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._centered_once:
            self._centered_once = True
            self._center_on_host()
        if self._resizable and not self._win32_resize_applied:
            self._win32_resize_applied = True
            _apply_win32_resizable_style(self)
        apply_dwm_round_corners(self)

    def nativeEvent(self, event_type, message):
        if event_type in (b"windows_generic_MSG", "windows_generic_MSG"):
            if self._resizable:
                handled, result = _win32_nccalcsize(message)
                if handled:
                    return True, result
            handled, result = _win32_nchittest(self, message, self.title_bar, self._resizable)
            if handled:
                return True, result
        return super().nativeEvent(event_type, message)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.fillRect(self.rect(), QColor(BG_SURFACE))
        pen = QPen(QColor(BORDER_COLOR), 1.0)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0))
