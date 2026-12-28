"""Card containers, segmented/badge bars, splitters, overlays, scrollbars, and stream info bar."""

from __future__ import annotations

import math

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFontMetrics,
    QMouseEvent,
    QPainter,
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
    BG_SURFACE,
    BORDER_COLOR,
    ERROR,
    RADIUS,
    RADIUS_SM,
    TEXT_DISABLED,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    WARNING,
    draw_vector_icon,
    ui_font,
)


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
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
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
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(Qt.PenStyle.NoPen)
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
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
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
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if self._hovered:
            p.setPen(Qt.PenStyle.NoPen)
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
        p.drawText(QRectF(x0 + box + gap, 0, nw + 4, self.height()), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, num_txt)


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
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(QPen(QColor(BORDER_COLOR), 1.0))
        p.setBrush(QColor(BG_CARD))
        p.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0), RADIUS, RADIUS)


class _SeamHandle(QSplitterHandle):
    def __init__(self, orientation: Qt.Orientation, parent: QSplitter):
        super().__init__(orientation, parent)
        self._hovered = False
        self.setCursor(Qt.CursorShape.SplitVCursor if orientation == Qt.Orientation.Vertical else Qt.CursorShape.SplitHCursor)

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
        p.fillRect(self.rect(), QColor(BG_SURFACE))
        if self.orientation() == Qt.Orientation.Vertical:
            cy = self.height() / 2.0
            # Subtle 1.5px full-width seam line aligned with 8px outer margins
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#D5DAE2"))
            p.drawRoundedRect(QRectF(8.0, cy - 0.75, max(0.0, self.width() - 16.0), 1.5), 0.75, 0.75)
            # Prominent central pill thumb (~15% width)
            tw = max(36.0, min(72.0, self.width() * 0.15))
            tx = (self.width() - tw) / 2.0
            p.setBrush(QColor(ACCENT if self._hovered else "#9AA3B0"))
            p.drawRoundedRect(QRectF(tx, cy - 2.0, tw, 4.0), 2.0, 2.0)


class SeamSplitter(QSplitter):
    """audio-splitter style 6px seam splitter with 2px fine line + central pill thumb."""

    def __init__(self, orientation: Qt.Orientation = Qt.Orientation.Vertical, parent: QWidget | None = None):
        super().__init__(orientation, parent)
        self.setHandleWidth(8)
        self.setChildrenCollapsible(True)

    def createHandle(self) -> QSplitterHandle:
        return _SeamHandle(self.orientation(), self)


class ToastOverlay(QWidget):
    """Non-blocking rounded toast notification centered near the bottom of its host."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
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
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(QPen(QColor(BORDER_COLOR), 1.0))
        p.setBrush(QColor(36, 36, 36, 232))
        p.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0), RADIUS, RADIUS)
        p.setFont(ui_font(9.0))
        p.setPen(QColor("#FFFFFF"))
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self._text)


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
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.hide()

        area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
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
        if obj is self._area and event.type() in (QEvent.Type.Resize, QEvent.Type.Show, QEvent.Type.LayoutRequest):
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
        if event.button() != Qt.MouseButton.LeftButton:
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
        if self._dragging and event.button() == Qt.MouseButton.LeftButton:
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
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        bx = float(self.width() - self.BAR_W - self.EDGE_GAP)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(self.COLOR_HOT if (self._hovered or self._dragging) else self.COLOR_NORMAL))
        p.drawRoundedRect(QRectF(bx, ty, float(self.BAR_W), th), self.BAR_W / 2.0, self.BAR_W / 2.0)


def install_overlay_scrollbar(area: QAbstractScrollArea) -> OverlayScrollBar:
    """Attach a zero-width overlay scrollbar to *area* matching audio-splitter."""
    return OverlayScrollBar(area)


class _StreamRecordButton(QAbstractButton):
    """Compact borderless record button embedded inside StreamInfoBar."""

    def __init__(self, size: int = 20, parent: QWidget | None = None):
        super().__init__(parent)
        self._hovered = False
        self._pressed = False
        self.setFixedSize(size, size)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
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
        p.setPen(Qt.PenStyle.NoPen)
        bg: QColor | None = None
        icon_sz = 21.0
        pen_w = 1.6
        if not self.isEnabled():
            fg = QColor(TEXT_DISABLED)
        elif self._pressed:
            bg = QColor("#EEAEB5")
            fg = QColor("#8F1418")
            icon_sz = 20.5
            pen_w = 1.7
        elif self._hovered:
            bg = QColor("#F6C9CE")
            fg = QColor("#B41E22")
            icon_sz = 22.5
            pen_w = 1.75
        else:
            fg = QColor("#D13438")
        if bg is not None:
            p.setBrush(bg)
            p.drawEllipse(QRectF(0.0, 0.0, float(self.width()), float(self.height())))
        box = QRectF((self.width() - icon_sz) / 2.0, (self.height() - icon_sz) / 2.0, icon_sz, icon_sz)
        draw_vector_icon(p, "record", box, fg, pen_width=pen_w)


class StreamInfoBar(QWidget):
    """Stream metadata pill with borderless record button: far right on 1 line, end of last line when wrapped."""

    recordClicked = Signal()

    BTN_SIZE = 20
    MIN_HEIGHT = 24
    H_GAP = 6
    PAD_X = 8
    BTN_PAD_R = 4
    PAD_Y = 4
    LINE_SPACING = 2.0
    CORNER_R = 5.0

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._text = ""
        self.record_button = _StreamRecordButton(size=self.BTN_SIZE, parent=self)
        self.record_button.clicked.connect(self.recordClicked.emit)
        self.setFont(ui_font(8.3))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._position_button()

    def text(self) -> str:
        return self._text

    def setText(self, text: str) -> None:
        new_text = str(text or "")
        if self._text == new_text:
            return
        self._text = new_text
        self._position_button()
        self.updateGeometry()
        self.update()

    def set_record_enabled(self, enabled: bool) -> None:
        self.record_button.setEnabled(bool(enabled))

    def _position_button(self) -> None:
        if not hasattr(self, "record_button"):
            return
        _, _, _, btn_pos = self._build_layout(self.width(), actual_h=self.height())
        self.record_button.move(btn_pos)
        self.record_button.raise_()

    def _build_layout(
        self,
        total_w: int,
        actual_h: int | None = None,
    ) -> tuple[QTextLayout, int, int, QPoint]:
        w = max(80, int(total_w))
        full_w = max(40.0, float(w - self.PAD_X * 2))
        max_btn_x = max(0, w - self.BTN_PAD_R - self.BTN_SIZE)
        single_line_max_w = max(40.0, float(max_btn_x - self.PAD_X - self.H_GAP))

        layout = QTextLayout(self._text, self.font())
        opt = QTextOption()
        opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(opt)

        layout.beginLayout()
        y = float(self.PAD_Y)
        lines = []
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(full_w)
            line.setPosition(QPointF(float(self.PAD_X), y))
            lines.append(line)
            y += line.height() + self.LINE_SPACING
        layout.endLayout()

        line_count = len(lines)
        if line_count == 0:
            req_h = self.MIN_HEIGHT
            eff_h = max(req_h, int(actual_h)) if actual_h and actual_h > 0 else req_h
            btn_y = max(0, int(round((eff_h - self.BTN_SIZE) / 2.0)))
            return layout, 0, req_h, QPoint(max_btn_x, btn_y)

        if line_count == 1 and lines[0].naturalTextWidth() <= single_line_max_w:
            line0 = lines[0]
            req_h = max(self.MIN_HEIGHT, int(math.ceil(line0.height() + self.PAD_Y * 2)))
            eff_h = max(req_h, int(actual_h)) if actual_h and actual_h > 0 else req_h
            y0 = max(float(self.PAD_Y), (eff_h - line0.height()) / 2.0)
            line0.setPosition(QPointF(float(self.PAD_X), y0))
            btn_y = max(0, int(round((eff_h - self.BTN_SIZE) / 2.0)))
            return layout, 1, req_h, QPoint(max_btn_x, btn_y)

        last_line = lines[-1]
        last_y = last_line.position().y()
        last_h = last_line.height()
        last_w = last_line.naturalTextWidth()
        inline_x = int(math.ceil(self.PAD_X + last_w + self.H_GAP))

        btn_x = max_btn_x
        if inline_x <= max_btn_x:
            btn_y = max(0, int(round(last_y + (last_h - self.BTN_SIZE) / 2.0)))
            req_h = max(
                self.MIN_HEIGHT,
                int(math.ceil(last_y + last_h + self.PAD_Y)),
                btn_y + self.BTN_SIZE + 2,
            )
        else:
            btn_y = int(math.ceil(last_y + last_h + self.LINE_SPACING))
            req_h = max(self.MIN_HEIGHT, btn_y + self.BTN_SIZE + self.PAD_Y)

        return layout, line_count, req_h, QPoint(btn_x, btn_y)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        _, _, h, _ = self._build_layout(width)
        return h

    def sizeHint(self) -> QSize:
        w = self.width() if self.width() > 40 else 260
        return QSize(max(120, w), self.heightForWidth(max(120, w)))

    def minimumSizeHint(self) -> QSize:
        return QSize(120, self.MIN_HEIGHT)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._position_button()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._position_button()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange:
            self._position_button()
            self.updateGeometry()
            self.update()

    def paintEvent(self, _event) -> None:
        w = float(self.width())
        h = float(self.height())
        if w <= 1.0 or h <= 1.0:
            return
        layout, _, _, _ = self._build_layout(self.width(), actual_h=self.height())
        r = self.CORNER_R

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(ACCENT_SOFT))
        p.drawRoundedRect(QRectF(0.0, 0.0, w, h), r, r)

        p.setPen(QColor(ACCENT))
        layout.draw(p, QPointF(0.0, 0.0))

