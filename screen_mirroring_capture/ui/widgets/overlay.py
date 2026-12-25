"""Card containers, segmented/badge bars, splitters, overlays, scrollbars, and stream info bar."""

from __future__ import annotations

import math

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QCursor,
    QFontMetrics,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QTextLayout,
    QTextOption,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractScrollArea,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QSplitterHandle,
    QWidget,
)

from ..theme import (
    ACCENT,
    ACCENT_SOFT,
    BG_CARD,
    BG_HOVER,
    BG_PRESSED,
    BG_SUBTLE,
    BG_SURFACE,
    BORDER_COLOR,
    ERROR,
    ERROR_SOFT,
    RADIUS,
    RADIUS_SM,
    TEXT_BUTTON,
    TEXT_DISABLED,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    WARNING,
    draw_vector_icon,
    ui_font,
)
from .buttons import _now_ms

class CardFrame(QFrame):
    """Pure-white 8px rounded card with 1px #CBD0D8 border."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("CardFrame")
        self.setProperty("card", True)
        self.setStyleSheet(
            f"QFrame[card=\"true\"] {{"
            f"  background-color: {BG_CARD};"
            f"  border: 1px solid {BORDER_COLOR};"
            f"  border-radius: {RADIUS}px;"
            f"}}"
        )


class SegmentedToggle(QWidget):
    """Compact rounded segmented switch (2 options)."""

    changed = Signal(str)

    def __init__(self, options: list[tuple[str, str]], *, height: int = 24, parent: QWidget | None = None):
        super().__init__(parent)
        self._options = options
        self._current = options[0][0] if options else ""
        self._buttons: dict[str, QPushButton] = {}
        self.setFixedHeight(height)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(2, 2, 2, 2)
        lay.setSpacing(2)

        for key, label in options:
            btn = QPushButton(label, self)
            btn.setFocusPolicy(Qt.NoFocus)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setFixedHeight(height - 4)
            btn.clicked.connect(lambda _=False, k=key: self.set_current(k, emit=True))
            lay.addWidget(btn)
            self._buttons[key] = btn

        self._refresh_styles()

    @property
    def current(self) -> str:
        return self._current

    def set_label(self, key: str, label: str) -> None:
        if key in self._buttons:
            self._buttons[key].setText(label)

    def set_current(self, key: str, *, emit: bool = False) -> None:
        if key == self._current or key not in self._buttons:
            return
        self._current = key
        self._refresh_styles()
        if emit:
            self.changed.emit(key)

    def _refresh_styles(self) -> None:
        for key, btn in self._buttons.items():
            if key == self._current:
                btn.setStyleSheet(
                    f"QPushButton {{"
                    f"  background-color: {BG_CARD}; color: {ACCENT};"
                    f"  border: 1px solid {BORDER_COLOR}; border-radius: {RADIUS_SM}px;"
                    f"  padding: 0 9px; font-weight: 600;"
                    f"}}"
                )
            else:
                btn.setStyleSheet(
                    f"QPushButton {{"
                    f"  background-color: transparent; color: {TEXT_SECONDARY};"
                    f"  border: 1px solid transparent; border-radius: {RADIUS_SM}px;"
                    f"  padding: 0 9px;"
                    f"}}"
                    f"QPushButton:hover {{ color: {TEXT_PRIMARY}; background-color: rgba(0,0,0,0.04); }}"
                )

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#E6E8EC"))
        p.drawRoundedRect(QRectF(0, 0, self.width(), self.height()), RADIUS, RADIUS)


class _BadgeSegment(QAbstractButton):
    def __init__(self, glyph: str, sel_color: str, tooltip: str, parent: QWidget | None = None):
        super().__init__(parent)
        self._glyph = glyph
        self._sel_color = QColor(sel_color)
        self._count = 0
        self._selected = False
        self._hovered = False
        self.setToolTip(tooltip)
        self.setFixedHeight(24)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.PointingHandCursor)
        self._recalc_width()

    def set_count(self, n: int) -> None:
        if self._count != n:
            self._count = n
            self._recalc_width()
            self.update()

    def set_selected(self, sel: bool) -> None:
        if self._selected != sel:
            self._selected = sel
            self.update()

    def _recalc_width(self) -> None:
        fm = QFontMetrics(ui_font(8.8))
        w = 13 + 3 + fm.horizontalAdvance(str(self._count)) + 10
        self.setFixedWidth(max(32, w))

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
        p.setRenderHint(QPainter.Antialiasing, True)
        if self._hovered:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 0, 0, 14))
            p.drawRoundedRect(QRectF(1, 1, self.width() - 2, self.height() - 2), RADIUS_SM, RADIUS_SM)

        col = self._sel_color if self._selected else (QColor("#3C3C3A") if self._hovered else QColor("#60605E"))
        p.setFont(ui_font(8.8, bold=self._selected))
        fm = p.fontMetrics()
        num_txt = str(self._count)
        nw = fm.horizontalAdvance(num_txt)
        box = 12.0
        gap = 3.0
        total = box + gap + nw
        x0 = (self.width() - total) / 2.0
        draw_vector_icon(p, self._glyph, QRectF(x0, (self.height() - box) / 2.0, box, box), col, pen_width=1.35)
        p.setPen(col)
        p.drawText(QRectF(x0 + box + gap, 0, nw + 4, self.height()), Qt.AlignVCenter | Qt.AlignLeft, num_txt)


class LogBadgeBar(QWidget):
    """Single white rounded shell hosting 3 log-level filter badges (Error / Warning / Info)."""

    filterChanged = Signal(object)  # str | None ("ERROR" | "WARNING" | "INFO" | None)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._active: str | None = None
        self.setFixedHeight(26)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(2, 1, 2, 1)
        lay.setSpacing(0)

        self._err = _BadgeSegment("err_badge", ERROR, "仅显示错误日志（再次点击取消）", self)
        self._warn = _BadgeSegment("warn_badge", WARNING, "仅显示警告日志（再次点击取消）", self)
        self._info = _BadgeSegment("info_badge", ACCENT, "仅显示信息日志（再次点击取消）", self)

        self._err.clicked.connect(lambda: self._toggle("ERROR"))
        self._warn.clicked.connect(lambda: self._toggle("WARNING"))
        self._info.clicked.connect(lambda: self._toggle("INFO"))

        lay.addWidget(self._err)
        lay.addWidget(self._warn)
        lay.addWidget(self._info)

    @property
    def active_filter(self) -> str | None:
        return self._active

    def set_counts(self, err: int, warn: int, info: int) -> None:
        self._err.set_count(err)
        self._warn.set_count(warn)
        self._info.set_count(info)

    def _toggle(self, kind: str) -> None:
        self._active = None if self._active == kind else kind
        self._err.set_selected(self._active == "ERROR")
        self._warn.set_selected(self._active == "WARNING")
        self._info.set_selected(self._active == "INFO")
        self.filterChanged.emit(self._active)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(QPen(QColor(BORDER_COLOR), 1.0))
        p.setBrush(QColor(BG_CARD))
        p.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0), RADIUS, RADIUS)


class _SeamHandle(QSplitterHandle):
    def __init__(self, orientation: Qt.Orientation, parent: QSplitter):
        super().__init__(orientation, parent)
        self._hovered = False
        self.setCursor(Qt.SplitVCursor if orientation == Qt.Vertical else Qt.SplitHCursor)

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
        p.setRenderHint(QPainter.Antialiasing, True)
        p.fillRect(self.rect(), QColor(BG_SURFACE))
        if self.orientation() == Qt.Vertical:
            cy = self.height() / 2.0
            # Subtle 1.5px full-width seam line aligned with 8px outer margins
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#D5DAE2"))
            p.drawRoundedRect(QRectF(8.0, cy - 0.75, max(0.0, self.width() - 16.0), 1.5), 0.75, 0.75)
            # Prominent central pill thumb (~15% width)
            tw = max(36.0, min(72.0, self.width() * 0.15))
            tx = (self.width() - tw) / 2.0
            p.setBrush(QColor(ACCENT if self._hovered else "#9AA3B0"))
            p.drawRoundedRect(QRectF(tx, cy - 2.0, tw, 4.0), 2.0, 2.0)


class SeamSplitter(QSplitter):
    """audio-splitter style 6px seam splitter with 2px fine line + central pill thumb."""

    def __init__(self, orientation: Qt.Orientation = Qt.Vertical, parent: QWidget | None = None):
        super().__init__(orientation, parent)
        self.setHandleWidth(8)
        self.setChildrenCollapsible(True)

    def createHandle(self) -> QSplitterHandle:
        return _SeamHandle(self.orientation(), self)


class ToastOverlay(QWidget):
    """Non-blocking rounded toast notification centered near the bottom of its host."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self._text = ""
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)
        self.hide()

    def show_message(self, text: str, duration_ms: int = 1800) -> None:
        self._text = text
        fm = QFontMetrics(ui_font(9.0))
        w = fm.horizontalAdvance(text) + 28
        h = 30
        self.resize(w, h)
        p = self.parentWidget()
        if p is not None:
            x = (p.width() - w) // 2
            y = max(44, p.height() - h - 22)
            self.move(x, y)
        self.raise_()
        self.show()
        self.update()
        self._timer.start(duration_ms)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(QPen(QColor(BORDER_COLOR), 1.0))
        p.setBrush(QColor(36, 36, 36, 232))
        p.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0), RADIUS, RADIUS)
        p.setFont(ui_font(9.0))
        p.setPen(QColor("#FFFFFF"))
        p.drawText(self.rect(), Qt.AlignCenter, self._text)


class OverlayScrollBar(QWidget):
    """Zero-layout-width overlay vertical scrollbar matching audio-splitter's 4px pill style.

    Floats flush along the right edge inside the container's symmetric padding so
    appearing/disappearing never shifts content or creates asymmetric margins.
    """

    BAR_W = 4
    EDGE_GAP = 2
    HIT_W = 8
    MIN_H = 18
    TRACK_MARGIN = 4
    COLOR_NORMAL = "#C6CBD3"
    COLOR_HOT = "#ACB2BC"

    def __init__(self, area: QAbstractScrollArea):
        super().__init__(area)
        self._area = area
        self._hovered = False
        self._dragging = False
        self._drag_grab_y = 0.0
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setCursor(Qt.ArrowCursor)
        self.hide()

        area.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        area.installEventFilter(self)
        vbar = area.verticalScrollBar()
        vbar.rangeChanged.connect(self._sync_state)
        vbar.valueChanged.connect(self._sync_state)
        self._sync_geometry()
        self._sync_state()

    def _thumb_geometry(self) -> tuple[float, float, float, float] | None:
        vbar = self._area.verticalScrollBar()
        vmin, vmax = vbar.minimum(), vbar.maximum()
        page = vbar.pageStep()
        if vmax <= vmin or page <= 0:
            return None
        track_top = float(self.TRACK_MARGIN)
        track_len = float(self.height()) - 2.0 * track_top
        if track_len < self.MIN_H:
            return None
        total = float((vmax - vmin) + page)
        th = max(float(self.MIN_H), track_len * float(page) / total)
        th = min(track_len, th)
        ratio = float(vbar.value() - vmin) / float(vmax - vmin)
        ty = track_top + (track_len - th) * ratio
        return track_top, track_len, ty, th

    def _sync_geometry(self) -> None:
        w = self._area.width()
        h = self._area.height()
        if w <= 0 or h <= 0:
            return
        self.setGeometry(max(0, w - self.HIT_W), 0, self.HIT_W, h)
        self.raise_()

    def _sync_state(self, *_args) -> None:
        vbar = self._area.verticalScrollBar()
        visible = vbar.maximum() > vbar.minimum()
        if visible:
            self._sync_geometry()
            if not self.isVisible():
                self.show()
            self.update()
        else:
            self._hovered = False
            self._dragging = False
            if self.isVisible():
                self.hide()

    def eventFilter(self, obj, event) -> bool:
        if obj is self._area and event.type() in (QEvent.Resize, QEvent.Show, QEvent.LayoutRequest):
            self._sync_geometry()
            self._sync_state()
        return super().eventFilter(obj, event)

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.LeftButton:
            return super().mousePressEvent(event)
        geom = self._thumb_geometry()
        if geom is None:
            return
        track_top, track_len, ty, th = geom
        y = event.position().y()
        if ty <= y <= ty + th:
            self._dragging = True
            self._drag_grab_y = y - ty
        else:
            vbar = self._area.verticalScrollBar()
            step = max(1, vbar.pageStep())
            vbar.setValue(vbar.value() - step if y < ty else vbar.value() + step)
        self.update()
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if not self._dragging:
            return super().mouseMoveEvent(event)
        geom = self._thumb_geometry()
        if geom is None:
            return
        track_top, track_len, _ty, th = geom
        usable = max(1.0, track_len - th)
        new_y = max(track_top, min(track_top + usable, event.position().y() - self._drag_grab_y))
        ratio = (new_y - track_top) / usable
        vbar = self._area.verticalScrollBar()
        vbar.setValue(vbar.minimum() + round(ratio * (vbar.maximum() - vbar.minimum())))
        event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._dragging and event.button() == Qt.LeftButton:
            self._dragging = False
            self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        vbar = self._area.verticalScrollBar()
        dy = event.angleDelta().y()
        if dy != 0:
            step = max(1, vbar.singleStep()) * (3 if abs(dy) >= 120 else 1)
            vbar.setValue(vbar.value() - (step if dy > 0 else -step))
        event.accept()

    def paintEvent(self, _event) -> None:
        geom = self._thumb_geometry()
        if geom is None:
            return
        _track_top, _track_len, ty, th = geom
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        bx = float(self.width() - self.BAR_W - self.EDGE_GAP)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(self.COLOR_HOT if (self._hovered or self._dragging) else self.COLOR_NORMAL))
        p.drawRoundedRect(QRectF(bx, ty, float(self.BAR_W), th), self.BAR_W / 2.0, self.BAR_W / 2.0)


def install_overlay_scrollbar(area: QAbstractScrollArea) -> OverlayScrollBar:
    """Attach a zero-width overlay scrollbar to *area* matching audio-splitter."""
    return OverlayScrollBar(area)


class _StreamRecordButton(QAbstractButton):
    """Compact rounded-square record button nested at the top-right notch of StreamInfoBar."""

    def __init__(self, size: int = 24, parent: QWidget | None = None):
        super().__init__(parent)
        self._hovered = False
        self._pressed = False
        self.setFixedSize(size, size)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("录制当前视频流")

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
        rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        if not self.isEnabled():
            bg = QColor("#F4F5F7")
            border = QColor("#E5E9F0")
            fg = QColor(TEXT_DISABLED)
        elif self._pressed:
            bg = QColor("#DCEBFA")
            border = QColor("#8ABCEB")
            fg = QColor(ACCENT)
        elif self._hovered:
            bg = QColor("#EBF4FF")
            border = QColor("#9EC5EE")
            fg = QColor(ACCENT)
        else:
            bg = QColor("#F6F8FB")
            border = QColor("#DCE2EA")
            fg = QColor(TEXT_BUTTON)
        p.setPen(QPen(border, 1.0))
        p.setBrush(bg)
        p.drawRoundedRect(rect, 5.0, 5.0)
        icon_sz = 12.5
        box = QRectF((self.width() - icon_sz) / 2.0, (self.height() - icon_sz) / 2.0, icon_sz, icon_sz)
        draw_vector_icon(p, "record", box, fg, pen_width=1.45)


class StreamInfoBar(QWidget):
    """Stream metadata pill with top-right rounded-square record button; line 2+ wraps full width."""

    recordClicked = Signal()

    BTN_SIZE = 24
    H_GAP = 5
    V_GAP = 3
    PAD_X = 8
    PAD_Y = 4
    CORNER_R = 5.0

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._text = ""
        self.setFont(ui_font(8.3))
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)

        self.record_button = _StreamRecordButton(size=self.BTN_SIZE, parent=self)
        self.record_button.clicked.connect(self.recordClicked.emit)
        self._position_button()

    def text(self) -> str:
        return self._text

    def setText(self, text: str) -> None:
        new_text = str(text or "")
        if self._text == new_text:
            return
        self._text = new_text
        self.updateGeometry()
        self.update()

    def set_record_enabled(self, enabled: bool) -> None:
        self.record_button.setEnabled(bool(enabled))

    def _position_button(self) -> None:
        self.record_button.move(max(0, self.width() - self.BTN_SIZE), 0)
        self.record_button.raise_()

    def _build_layout(self, total_w: int) -> tuple[QTextLayout, int, int]:
        w = max(80, int(total_w))
        nw = self.BTN_SIZE + self.H_GAP
        nh = self.BTN_SIZE + self.V_GAP
        line0_w = max(40.0, float(w - nw - self.PAD_X * 2))
        full_w = max(40.0, float(w - self.PAD_X * 2))

        layout = QTextLayout(self._text, self.font())
        opt = QTextOption()
        opt.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(opt)

        layout.beginLayout()
        line_idx = 0
        y = float(self.PAD_Y)
        last_bottom = float(self.BTN_SIZE)
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            if line_idx == 0:
                line.setLineWidth(line0_w)
                y0 = max(float(self.PAD_Y), (self.BTN_SIZE - line.height()) / 2.0)
                line.setPosition(QPointF(float(self.PAD_X), y0))
                last_bottom = y0 + line.height()
                y = max(last_bottom + 2.0, float(nh + 2))
            else:
                line.setLineWidth(full_w)
                line.setPosition(QPointF(float(self.PAD_X), y))
                last_bottom = y + line.height()
                y = last_bottom + 1.0
            line_idx += 1
        layout.endLayout()

        if line_idx <= 1:
            req_h = max(self.BTN_SIZE, int(math.ceil(last_bottom + self.PAD_Y)))
        else:
            req_h = max(nh + 16, int(math.ceil(last_bottom + self.PAD_Y + 1.0)))
        return layout, line_idx, req_h

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        _, _, h = self._build_layout(width)
        return h

    def sizeHint(self) -> QSize:
        w = self.width() if self.width() > 40 else 260
        return QSize(max(120, w), self.heightForWidth(max(120, w)))

    def minimumSizeHint(self) -> QSize:
        return QSize(120, self.BTN_SIZE)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._position_button()

    def paintEvent(self, _event) -> None:
        w = float(self.width())
        h = float(self.height())
        if w <= 1.0 or h <= 1.0:
            return
        layout, line_count, _ = self._build_layout(self.width())
        nw = float(self.BTN_SIZE + self.H_GAP)
        nh = float(self.BTN_SIZE + self.V_GAP)
        r = self.CORNER_R

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(ACCENT_SOFT))

        if line_count <= 1 or h < nh + 2.0 * r or w <= nw + 2.0 * r:
            p.drawRoundedRect(QRectF(0.0, 0.0, max(0.0, w - nw), h), r, r)
        else:
            x_cut = w - nw
            y_cut = nh
            cr = min(r, x_cut / 2.0, y_cut / 2.0, (h - y_cut) / 2.0)
            path = QPainterPath()
            path.moveTo(0.0, cr)
            path.arcTo(0.0, 0.0, 2.0 * cr, 2.0 * cr, 180.0, -90.0)
            path.lineTo(x_cut - cr, 0.0)
            path.arcTo(x_cut - 2.0 * cr, 0.0, 2.0 * cr, 2.0 * cr, 90.0, -90.0)
            path.lineTo(x_cut, y_cut - cr)
            path.arcTo(x_cut, y_cut - 2.0 * cr, 2.0 * cr, 2.0 * cr, 180.0, 90.0)
            path.lineTo(w - cr, y_cut)
            path.arcTo(w - 2.0 * cr, y_cut, 2.0 * cr, 2.0 * cr, 90.0, -90.0)
            path.lineTo(w, h - cr)
            path.arcTo(w - 2.0 * cr, h - 2.0 * cr, 2.0 * cr, 2.0 * cr, 0.0, -90.0)
            path.lineTo(cr, h)
            path.arcTo(0.0, h - 2.0 * cr, 2.0 * cr, 2.0 * cr, 270.0, -90.0)
            path.closeSubpath()
            p.drawPath(path)

        p.setPen(QColor(ACCENT))
        layout.draw(p, QPointF(0.0, 0.0))

