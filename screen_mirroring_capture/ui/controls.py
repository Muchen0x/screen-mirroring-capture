"""Custom painted controls matching the audio-splitter visual craft."""

from __future__ import annotations

import math
import time

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QCursor,
    QFontMetrics,
    QIcon,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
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
    QLayout,
    QLayoutItem,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QSplitterHandle,
    QWidget,
    QWidgetItem,
)

from .theme import (
    ACCENT,
    ACCENT_BORDER,
    ACCENT_HOVER,
    ACCENT_SOFT,
    BG_CARD,
    BG_HOVER,
    BG_PRESSED,
    BG_SUBTLE,
    BG_SURFACE,
    BORDER_COLOR,
    BORDER_HOVER,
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


def _now_ms() -> float:
    return time.monotonic() * 1000.0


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


class StartButton(QAbstractButton):
    """Animated vector start/stop button ported from audio-splitter's StartButton.

    Modes:
    - 'idle':    Blue play triangle + breathing triangle halo
    - 'working': 240-deg rotating arc (900ms/rev)
    - 'running': Red/coral stop square + 1400ms breathing halo
    """

    TINT_MS = 220.0
    SPIN_PERIOD_MS = 900.0
    PULSE_PERIOD_MS = 1400.0
    LOOP_IDLE_PERIOD_MS = 2600.0
    LOOP_RUN_PERIOD_MS = 1800.0

    modeChanged = Signal(str)
    rightClicked = Signal(QPointF)

    def __init__(
        self,
        size: int = 38,
        *,
        width: int | None = None,
        height: int | None = None,
        label_mode: bool = False,
        split_right: bool = False,
        continuous: bool = False,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._label_mode = label_mode
        self._split_right = split_right
        self._continuous = bool(continuous)
        self.setFixedSize(width or size, height or size)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.PointingHandCursor)

        self._mode = "idle"
        self._mode_start = _now_ms()
        self._tint = QColor(ACCENT)
        self._tint_from = QColor(ACCENT)
        self._tint_to = QColor(ACCENT)
        self._tint_start = 0.0
        self._tinting = False
        self._hovered = False
        self._pressed = False

        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._on_tick)
        self._timer.start()

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def continuous(self) -> bool:
        return self._continuous

    def set_continuous(self, continuous: bool) -> None:
        val = bool(continuous)
        if val == self._continuous:
            return
        self._continuous = val
        self.update()

    def set_mode(self, mode: str) -> None:
        if mode == self._mode:
            return
        self._mode = mode
        self._mode_start = _now_ms()
        if mode == "idle":
            self._begin_tint(QColor(ACCENT))
        elif mode == "working":
            self._begin_tint(QColor(WARNING))
        elif mode == "running":
            self._begin_tint(QColor(ERROR))
        self.modeChanged.emit(mode)
        self._sync_timer()
        self.update()

    def _begin_tint(self, target: QColor) -> None:
        if self._tinting and self._tint_to == target:
            return
        if not self._tinting and self._tint == target:
            return
        self._tint_from = QColor(self._tint)
        self._tint_to = QColor(target)
        self._tint_start = _now_ms()
        self._tinting = True
        self._sync_timer()

    def _sync_timer(self) -> None:
        win = self.window()
        visible = self.isVisible() and (win is None or (win.isVisible() and not win.isMinimized()))
        if visible and self.isEnabled():
            if not self._timer.isActive():
                self._timer.start()
        else:
            if self._timer.isActive():
                self._timer.stop()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync_timer()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self._timer.stop()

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
        if event.button() == Qt.RightButton:
            self.rightClicked.emit(event.globalPosition())
            event.accept()
            return
        if event.button() == Qt.LeftButton:
            self._pressed = True
            self.update()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._pressed = False
        self.update()
        super().mouseReleaseEvent(event)

    def _on_tick(self) -> None:
        win = self.window()
        if not self.isVisible() or (win is not None and (not win.isVisible() or win.isMinimized())):
            self._timer.stop()
            return
        if self._tinting:
            t = (_now_ms() - self._tint_start) / self.TINT_MS
            if t >= 1.0:
                self._tinting = False
                self._tint = QColor(self._tint_to)
            else:
                k = 1.0 - (1.0 - t) * (1.0 - t)
                self._tint = QColor(
                    round(self._tint_from.red() + (self._tint_to.red() - self._tint_from.red()) * k),
                    round(self._tint_from.green() + (self._tint_to.green() - self._tint_from.green()) * k),
                    round(self._tint_from.blue() + (self._tint_to.blue() - self._tint_from.blue()) * k),
                )
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)

        if self._label_mode:
            self._paint_label_button(p)
            return

        ink = QColor(self._tint) if self.isEnabled() else QColor(TEXT_DISABLED)
        rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)

        # Unified rounded-rectangle card button matching the micro-card language
        if self.isEnabled():
            if self._mode == "idle":
                pad = QColor("#D6E8FA" if self._pressed else ("#DFEEFC" if self._hovered else ACCENT_SOFT))
                border = QColor("#7FB5EA" if (self._hovered or self._pressed) else "#9EC5EE")
            elif self._mode == "running":
                pad = QColor("#F7D4D0" if self._pressed else ("#FADFD9" if self._hovered else "#FCEAE8"))
                border = QColor("#D98980" if (self._hovered or self._pressed) else "#E7ACA5")
            else:
                pad = QColor("#FBE4C2" if self._pressed else ("#FDECD2" if self._hovered else "#FFF4E5"))
                border = QColor("#DFA855" if (self._hovered or self._pressed) else "#EBC486")
        else:
            pad = QColor("#F4F5F7")
            border = QColor("#E5E9F0")
        p.setPen(QPen(border, 1.0))
        p.setBrush(pad)
        p.drawRoundedRect(rect, float(RADIUS), float(RADIUS))

        cx = self.width() / 2.0
        cy = self.height() / 2.0 + (0.6 if self._pressed else 0.0)
        elapsed = _now_ms() - self._mode_start

        if self._mode == "working":
            arc_r = self.width() * 0.28
            arc_rect = QRectF(cx - arc_r, cy - arc_r, arc_r * 2, arc_r * 2)
            angle = -((elapsed % self.SPIN_PERIOD_MS) / self.SPIN_PERIOD_MS) * 360.0
            pen = QPen(ink, 2.2, Qt.SolidLine, Qt.RoundCap)
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            p.drawArc(arc_rect, int(angle * 16), -240 * 16)
            return

        # Breathing phase [0..1]
        phase = 0.5 - 0.5 * math.cos(2.0 * math.pi * (elapsed % self.PULSE_PERIOD_MS) / self.PULSE_PERIOD_MS)

        if self._mode == "idle":
            r = self.width() * 0.24
            # Soft breathing triangle halo
            halo_scale = 1.0 + 0.34 * phase
            halo_alpha = int((1.0 - phase) * 90)
            if halo_alpha > 4 and self.isEnabled():
                hr = r * halo_scale
                halo_tri = QPolygonF([
                    QPointF(cx - hr * 0.62, cy - hr * 0.92),
                    QPointF(cx + hr * 1.02, cy),
                    QPointF(cx - hr * 0.62, cy + hr * 0.92),
                ])
                hc = QColor(ink)
                hc.setAlpha(halo_alpha)
                p.setPen(QPen(hc, 1.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                p.setBrush(Qt.NoBrush)
                p.drawPolygon(halo_tri)

            tri = QPolygonF([
                QPointF(cx - r * 0.58, cy - r * 0.88),
                QPointF(cx + r * 0.98, cy),
                QPointF(cx - r * 0.58, cy + r * 0.88),
            ])
            p.setPen(Qt.NoPen)
            p.setBrush(QBrush(ink))
            p.drawPolygon(tri)

        else:  # running
            r = self.width() * 0.21
            halo_scale = 1.0 + 0.42 * phase
            halo_alpha = int((1.0 - phase) * 110)
            if halo_alpha > 4 and self.isEnabled():
                hr = r * halo_scale
                hc = QColor(ink)
                hc.setAlpha(halo_alpha)
                p.setPen(QPen(hc, 1.6))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(QRectF(cx - hr, cy - hr, hr * 2, hr * 2), 4.0, 4.0)

            p.setPen(Qt.NoPen)
            p.setBrush(QBrush(ink))
            p.drawRoundedRect(QRectF(cx - r, cy - r, r * 2, r * 2), 3.0, 3.0)

    def _paint_label_button(self, p: QPainter) -> None:
        """Clean circular recessed-tray icon-only Start/Stop button matching the light card UI."""
        w = float(self.width())
        h = float(self.height())
        side = min(w, h)
        cx = w / 2.0
        cy = h / 2.0
        elapsed = _now_ms() - self._mode_start
        phase = 0.5 - 0.5 * math.cos(2.0 * math.pi * (elapsed % self.PULSE_PERIOD_MS) / self.PULSE_PERIOD_MS)

        # Outer recessed circular tray matching ProtocolTray / ContinuousTray (#F2F4F7 + #E2E6ED)
        outer_r = side / 2.0 - 0.5
        p.setPen(QPen(QColor("#E2E6ED"), 1.0))
        p.setBrush(QColor("#F2F4F7"))
        p.drawEllipse(QPointF(cx, cy), outer_r, outer_r)

        # Inner crisp circular keycap
        inner_r = outer_r - 3.0
        if not self.isEnabled():
            bg = QColor("#F5F6F8")
            border = QColor("#DFE3EA")
            icon_color = QColor(TEXT_DISABLED)
        elif self._mode == "running":
            bg = QColor("#FCEAE8" if self._pressed else ("#FFF0EE" if self._hovered else "#FFF6F5"))
            border = QColor("#D98980" if (self._hovered or self._pressed) else "#E5B4AF")
            icon_color = QColor(ERROR)
        elif self._mode == "working":
            bg = QColor("#FFF8EE")
            border = QColor("#EBC486")
            icon_color = QColor(WARNING)
        else:  # idle
            bg = QColor("#EEF6FF" if self._pressed else ("#F7FBFF" if self._hovered else BG_CARD))
            border = QColor("#7FB5EA" if self._pressed else ("#A7CCF0" if self._hovered else "#D4DBE4"))
            icon_color = QColor(ACCENT)

        p.setPen(QPen(border, 1.0))
        p.setBrush(bg)
        p.drawEllipse(QPointF(cx, cy), inner_r, inner_r)

        icy = cy + (0.5 if self._pressed else 0.0)

        if self._mode == "working":
            arc_r = inner_r * 0.44
            arc_rect = QRectF(cx - arc_r, icy - arc_r, arc_r * 2.0, arc_r * 2.0)
            angle = -((elapsed % self.SPIN_PERIOD_MS) / self.SPIN_PERIOD_MS) * 360.0
            p.setPen(QPen(icon_color, 2.0, Qt.SolidLine, Qt.RoundCap))
            p.setBrush(Qt.NoBrush)
            p.drawArc(arc_rect, int(angle * 16), -230 * 16)
        elif self._mode == "idle":
            if self._continuous:
                # Continuous-capture idle: gentle dual-arc orbital loop ring + compact play triangle
                loop_r = inner_r - 3.6
                loop_rect = QRectF(cx - loop_r, icy - loop_r, loop_r * 2.0, loop_r * 2.0)
                angle = -((elapsed % self.LOOP_IDLE_PERIOD_MS) / self.LOOP_IDLE_PERIOD_MS) * 360.0
                arc_color = QColor(icon_color)
                arc_color.setAlpha(155 if self.isEnabled() else 80)
                p.setPen(QPen(arc_color, 1.5, Qt.SolidLine, Qt.RoundCap))
                p.setBrush(Qt.NoBrush)
                p.drawArc(loop_rect, int(angle * 16), -115 * 16)
                p.drawArc(loop_rect, int((angle + 180.0) * 16), -115 * 16)
                # Subtle leading dots on the two orbital arcs
                if self.isEnabled():
                    dot_c = QColor(icon_color)
                    dot_c.setAlpha(200)
                    p.setPen(Qt.NoPen)
                    p.setBrush(dot_c)
                    for deg in (angle - 115.0, angle + 65.0):
                        rad = math.radians(deg)
                        dx = cx + loop_r * math.cos(rad)
                        dy = icy - loop_r * math.sin(rad)
                        p.drawEllipse(QPointF(dx, dy), 1.4, 1.4)
                r = inner_r * 0.33
            else:
                # Single-capture idle: calm hover ring + full play triangle
                if self._hovered and self.isEnabled():
                    ring = QColor(icon_color)
                    ring.setAlpha(45)
                    p.setPen(QPen(ring, 1.2))
                    p.setBrush(Qt.NoBrush)
                    p.drawEllipse(QPointF(cx, icy), inner_r - 2.5, inner_r - 2.5)
                r = inner_r * 0.39
            ox = cx + 1.3  # optical centering shift for right-pointing triangle
            tri = QPolygonF([
                QPointF(ox - r * 0.68, icy - r * 0.92),
                QPointF(ox + r * 0.92, icy),
                QPointF(ox - r * 0.68, icy + r * 0.92),
            ])
            p.setPen(QPen(icon_color, 1.4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.setBrush(icon_color)
            p.drawPolygon(tri)
        else:  # running
            if self._continuous:
                # Continuous-capture running: dual rotating tracking arcs + soft inner pulse + stop square
                if self.isEnabled():
                    loop_r = inner_r - 3.6
                    loop_rect = QRectF(cx - loop_r, icy - loop_r, loop_r * 2.0, loop_r * 2.0)
                    angle = -((elapsed % self.LOOP_RUN_PERIOD_MS) / self.LOOP_RUN_PERIOD_MS) * 360.0
                    arc_c = QColor(icon_color)
                    arc_c.setAlpha(175)
                    p.setPen(QPen(arc_c, 1.7, Qt.SolidLine, Qt.RoundCap))
                    p.setBrush(Qt.NoBrush)
                    p.drawArc(loop_rect, int(angle * 16), -110 * 16)
                    p.drawArc(loop_rect, int((angle + 180.0) * 16), -110 * 16)

                    # Soft subtle inner pulse
                    hr = inner_r * (0.42 + 0.14 * phase)
                    hc = QColor(icon_color)
                    hc.setAlpha(int((1.0 - phase) * 65))
                    p.setPen(QPen(hc, 1.2))
                    p.drawEllipse(QPointF(cx, icy), hr, hr)
                r = inner_r * 0.28
            else:
                # Single-capture running: restrained single breathing halo ring + crisp stop square
                if self.isEnabled():
                    hr = inner_r * (0.48 + 0.24 * phase)
                    hc = QColor(icon_color)
                    hc.setAlpha(int((1.0 - phase) * 90))
                    p.setPen(QPen(hc, 1.4))
                    p.setBrush(Qt.NoBrush)
                    p.drawEllipse(QPointF(cx, icy), hr, hr)
                r = inner_r * 0.31
            p.setPen(Qt.NoPen)
            p.setBrush(icon_color)
            p.drawRoundedRect(QRectF(cx - r, icy - r, r * 2.0, r * 2.0), 2.6, 2.6)


class ContinuousSegment(QAbstractButton):
    """Right-hand continuous-mode toggle fused seamlessly onto StartButton."""

    def __init__(
        self,
        checked: bool = False,
        *,
        width: int = 34,
        height: int = 36,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._tone_mode = "idle"
        self._hovered = False
        self._pressed = False
        self.setCheckable(True)
        self.setChecked(checked)
        self.setFixedSize(width, height)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.PointingHandCursor)
        self.toggled.connect(self._sync_tooltip)
        self._sync_tooltip(checked)

    def set_tone_mode(self, mode: str) -> None:
        if mode != self._tone_mode:
            self._tone_mode = mode
            self.update()

    def _sync_tooltip(self, checked: bool) -> None:
        if checked:
            self.setToolTip("持续捕获模式：已开启（抓到流后不自动停止监听，点击关闭）")
        else:
            self.setToolTip("持续捕获模式：已关闭（点击开启，适合连续投屏）")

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
        w = float(self.width())
        h = float(self.height())
        r_rad = 7.0
        on = self.isChecked()

        if self._tone_mode == "running":
            base = QColor(ERROR)
            soft = QColor(ERROR_SOFT)
        elif self._tone_mode == "working":
            base = QColor(WARNING)
            soft = QColor("#FFF4E5")
        else:
            base = QColor(ACCENT)
            soft = QColor(ACCENT_SOFT)

        border = base.darker(106)
        if not self.isEnabled():
            bg = QColor("#DCE2EA")
            border = QColor("#D0D7E0")
            fg = QColor("#FFFFFF")
        elif on:
            bg = soft.darker(108 if self._pressed else (104 if self._hovered else 100))
            fg = base
        else:
            bg = base.darker(124 if self._pressed else (118 if self._hovered else 112))
            fg = QColor(255, 255, 255, 245 if (self._hovered or self._pressed) else 190)

        fill_path = QPainterPath()
        fill_path.moveTo(0.0, 0.5)
        fill_path.lineTo(w - r_rad, 0.5)
        fill_path.quadTo(w - 0.5, 0.5, w - 0.5, r_rad)
        fill_path.lineTo(w - 0.5, h - r_rad)
        fill_path.quadTo(w - 0.5, h - 0.5, w - r_rad, h - 0.5)
        fill_path.lineTo(0.0, h - 0.5)
        fill_path.closeSubpath()

        p.setPen(Qt.NoPen)
        p.setBrush(bg)
        p.drawPath(fill_path)

        outline = QPainterPath()
        outline.moveTo(0.0, 0.5)
        outline.lineTo(w - r_rad, 0.5)
        outline.quadTo(w - 0.5, 0.5, w - 0.5, r_rad)
        outline.lineTo(w - 0.5, h - r_rad)
        outline.quadTo(w - 0.5, h - 0.5, w - r_rad, h - 0.5)
        outline.lineTo(0.0, h - 0.5)
        p.setPen(QPen(border, 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawPath(outline)

        # Crisp seam separator
        sep_color = border if on else QColor(255, 255, 255, 68)
        p.setPen(QPen(sep_color, 1.0))
        p.drawLine(QPointF(0.5, 1.0 if on else 7.0), QPointF(0.5, h - (1.0 if on else 7.0)))

        # Centered infinity glyph
        p.setFont(ui_font(12.5, bold=on))
        p.setPen(fg)
        dy = 0.5 if self._pressed else 0.0
        p.drawText(QRectF(0.5, dy - 0.5, w - 1.0, h), Qt.AlignCenter, "∞")


class IconButton(QAbstractButton):
    """Frameless vector icon button with 8px hover pad and optional spin-once animation."""

    rightClicked = Signal()

    def __init__(
        self,
        glyph: str,
        *,
        size: int = 26,
        icon_size: int = 14,
        color: str = TEXT_BUTTON,
        hover_color: str = TEXT_PRIMARY,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._glyph = glyph
        self._icon_size = icon_size
        self._color = QColor(color)
        self._hover_color = QColor(hover_color)
        self._hovered = False
        self._pressed = False
        self._badge_count = 0
        self._spin_angle = 0.0
        self._spin_start = 0.0
        self._spinning = False
        self._spin_timer = QTimer(self)
        self._spin_timer.setInterval(16)
        self._spin_timer.timeout.connect(self._on_spin_tick)

        self.setFixedSize(size, size)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.PointingHandCursor)

    def set_glyph(self, glyph: str) -> None:
        if self._glyph != glyph:
            self._glyph = glyph
            self.update()

    def set_badge(self, count: int) -> None:
        if self._badge_count != count:
            self._badge_count = max(0, count)
            self.update()

    def spin_once(self) -> None:
        self._spinning = True
        self._spin_start = _now_ms()
        self._spin_angle = 0.0
        self._spin_timer.start()

    def _on_spin_tick(self) -> None:
        t = (_now_ms() - self._spin_start) / 480.0
        if t >= 1.0:
            self._spinning = False
            self._spin_angle = 0.0
            self._spin_timer.stop()
        else:
            k = 1.0 - (1.0 - t) * (1.0 - t)
            self._spin_angle = 360.0 * k
        self.update()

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
        if event.button() == Qt.RightButton and self.isEnabled():
            if self.rect().contains(event.position().toPoint()):
                self.rightClicked.emit()
            event.accept()
            return
        self._pressed = False
        self.update()
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)

        if self.isEnabled() and (self._hovered or self._pressed):
            bg = QColor(0, 0, 0, 26 if self._pressed else 14)
            p.setPen(Qt.NoPen)
            p.setBrush(bg)
            p.drawRoundedRect(QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0), RADIUS - 2, RADIUS - 2)

        fg = QColor(TEXT_DISABLED) if not self.isEnabled() else (self._hover_color if self._hovered else self._color)
        s = float(self._icon_size)
        box = QRectF((self.width() - s) / 2.0, (self.height() - s) / 2.0 + (0.5 if self._pressed else 0.0), s, s)

        if self._spinning:
            p.save()
            p.translate(box.center())
            p.rotate(self._spin_angle)
            p.translate(-box.center())
            draw_vector_icon(p, self._glyph, box, fg, pen_width=1.45)
            p.restore()
        else:
            draw_vector_icon(p, self._glyph, box, fg, pen_width=1.45)

        if self._badge_count > 0:
            txt = "99+" if self._badge_count > 99 else str(self._badge_count)
            p.setFont(ui_font(6.8, bold=True))
            fm = p.fontMetrics()
            bw = max(12, fm.horizontalAdvance(txt) + 6)
            bh = 12
            brect = QRectF(self.width() - bw - 1, 1, bw, bh)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(ACCENT))
            p.drawRoundedRect(brect, bh / 2.0, bh / 2.0)
            p.setPen(QColor("#FFFFFF"))
            p.drawText(brect, Qt.AlignCenter, txt)


class RoundButton(QPushButton):
    """Unified 8px rounded outline/accent button."""

    rightClicked = Signal()

    def __init__(
        self,
        text: str = "",
        *,
        variant: str = "outline",  # outline | primary | danger | subtle
        height: int = 28,
        dot_color: str | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(text, parent)
        self._variant = variant
        self._dot_color = dot_color
        self.setFixedHeight(height)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.PointingHandCursor)
        self._apply_style()

    def set_variant(self, variant: str) -> None:
        if self._variant != variant:
            self._variant = variant
            self._apply_style()

    def set_dot_color(self, color: str | None) -> None:
        if self._dot_color != color:
            self._dot_color = color
            self._apply_style()
            self.update()

    def setIcon(self, icon: QIcon) -> None:  # noqa: N802
        super().setIcon(icon)
        self._apply_style()

    def _apply_style(self) -> None:
        has_icon = not self.icon().isNull()
        pad_left = 18 if self._dot_color else (8 if has_icon else 10)
        if self._variant == "primary":
            self.setStyleSheet(
                f"QPushButton {{"
                f"  background-color: {ACCENT}; color: #FFFFFF;"
                f"  border: 1px solid {ACCENT}; border-radius: {RADIUS}px;"
                f"  padding: 0 {10}px 0 {pad_left}px;"
                f"}}"
                f"QPushButton:hover {{ background-color: {ACCENT_HOVER}; border-color: {ACCENT_HOVER}; }}"
                f"QPushButton:pressed {{ background-color: #005A9E; }}"
                f"QPushButton:disabled {{ background-color: #DCE2EA; border-color: #DCE2EA; color: #FFFFFF; }}"
            )
        elif self._variant == "danger":
            self.setStyleSheet(
                f"QPushButton {{"
                f"  background-color: {ERROR_SOFT}; color: {ERROR};"
                f"  border: 1px solid #E5B4AF; border-radius: {RADIUS}px;"
                f"  padding: 0 10px 0 {pad_left}px;"
                f"}}"
                f"QPushButton:hover {{ background-color: #F9DCD9; border-color: {ERROR}; }}"
                f"QPushButton:pressed {{ background-color: #F3C8C3; }}"
                f"QPushButton:disabled {{ background-color: #F4F5F7; border-color: {BORDER_COLOR}; color: {TEXT_DISABLED}; }}"
            )
        elif self._variant == "subtle":
            self.setStyleSheet(
                f"QPushButton {{"
                f"  background-color: transparent; color: {TEXT_BUTTON};"
                f"  border: 1px solid transparent; border-radius: {RADIUS}px;"
                f"  padding: 0 8px 0 {pad_left}px;"
                f"}}"
                f"QPushButton:hover {{ background-color: {BG_HOVER}; }}"
                f"QPushButton:pressed {{ background-color: {BG_PRESSED}; }}"
                f"QPushButton:disabled {{ color: {TEXT_DISABLED}; }}"
            )
        else:
            self.setStyleSheet(
                f"QPushButton {{"
                f"  background-color: {BG_CARD}; color: {TEXT_BUTTON};"
                f"  border: 1px solid {BORDER_COLOR}; border-radius: {RADIUS}px;"
                f"  padding: 0 10px 0 {pad_left}px;"
                f"}}"
                f"QPushButton:hover {{ background-color: {BG_SUBTLE}; border-color: {BORDER_HOVER}; color: {TEXT_PRIMARY}; }}"
                f"QPushButton:pressed {{ background-color: {BG_HOVER}; }}"
                f"QPushButton:disabled {{ background-color: #F5F6F8; border-color: #DCE0E6; color: {TEXT_DISABLED}; }}"
            )

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.RightButton and self.isEnabled():
            if self.rect().contains(event.position().toPoint()):
                self.rightClicked.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if self._dot_color:
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing, True)
            p.setPen(Qt.NoPen)
            c = QColor(self._dot_color if self.isEnabled() else TEXT_DISABLED)
            p.setBrush(c)
            p.drawEllipse(QPointF(10.0, self.height() / 2.0), 3.0, 3.0)


class PlayerIconButton(QAbstractButton):
    """Borderless square player button supporting click-to-play, long-press drag reorder, and right-click menu."""

    rightClicked = Signal(QPointF)
    dragStarted = Signal(object, QPointF)
    dragMoved = Signal(object, QPointF)
    dragFinished = Signal(object, QPointF)

    LONG_PRESS_MS = 260
    _PRE_DRAG_CANCEL_PX = 6.0

    def __init__(
        self,
        icon: QIcon,
        *,
        size: int = 34,
        active: bool = False,
        player_name: str = "",
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._icon = icon
        self._size = int(size)
        self._active = active
        self._player_name = player_name
        self._playable = True
        self._hovered = False
        self._pressed = False
        self._dragging = False
        self._press_global_pos = QPointF()

        self._long_press_timer = QTimer(self)
        self._long_press_timer.setSingleShot(True)
        self._long_press_timer.setInterval(self.LONG_PRESS_MS)
        self._long_press_timer.timeout.connect(self._begin_drag)

        self.setFixedSize(self._size, self._size)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.PointingHandCursor)

    def sizeHint(self) -> QSize:
        return QSize(self._size, self._size)

    def minimumSizeHint(self) -> QSize:
        return QSize(self._size, self._size)

    @property
    def player_name(self) -> str:
        return self._player_name

    @property
    def is_playable(self) -> bool:
        return self._playable

    @property
    def is_dragging(self) -> bool:
        return self._dragging

    def set_playable(self, playable: bool) -> None:
        val = bool(playable)
        if self._playable != val:
            self._playable = val
            self.update()

    def set_icon(self, icon: QIcon) -> None:
        self._icon = icon
        self.update()

    def _begin_drag(self) -> None:
        if not self._pressed or self._dragging:
            return
        self._dragging = True
        self.setCursor(Qt.ClosedHandCursor)
        self.raise_()
        self.update()
        self.dragStarted.emit(self, QPointF(QCursor.pos()))

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        if not self._dragging:
            self._pressed = False
            self._long_press_timer.stop()
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.RightButton:
            self._long_press_timer.stop()
            self.rightClicked.emit(event.globalPosition())
            event.accept()
            return
        if event.button() == Qt.LeftButton:
            self._pressed = True
            self._dragging = False
            self._press_global_pos = event.globalPosition()
            self._long_press_timer.start()
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._dragging:
            self.dragMoved.emit(self, event.globalPosition())
            event.accept()
            return
        if self._pressed and self._long_press_timer.isActive():
            delta = event.globalPosition() - self._press_global_pos
            if math.hypot(delta.x(), delta.y()) > self._PRE_DRAG_CANCEL_PX:
                self._long_press_timer.stop()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            self._long_press_timer.stop()
            was_dragging = self._dragging
            was_pressed = self._pressed
            self._dragging = False
            self._pressed = False
            self.setCursor(Qt.PointingHandCursor)
            self.update()
            if was_dragging:
                self.dragFinished.emit(self, event.globalPosition())
                event.accept()
                return
            if was_pressed and self._playable and self.isEnabled() and self.rect().contains(event.position().toPoint()):
                self.clicked.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)

        w = float(self.width())
        h = float(self.height())
        rect = QRectF(0.0, 0.0, w, h)
        effective_playable = self._playable and self.isEnabled()

        # Borderless background: dragging ring, subtle hover/press pad, or soft active tint
        if self._dragging:
            p.setPen(QPen(QColor(ACCENT), 1.4))
            p.setBrush(QColor(ACCENT_SOFT))
            p.drawRoundedRect(rect.adjusted(0.8, 0.8, -0.8, -0.8), RADIUS, RADIUS)
        elif self._pressed and effective_playable:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 0, 0, 28))
            p.drawRoundedRect(rect, RADIUS, RADIUS)
        elif self._hovered:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 0, 0, 16 if effective_playable else 10))
            p.drawRoundedRect(rect, RADIUS, RADIUS)
        elif self._active:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(ACCENT_SOFT))
            p.drawRoundedRect(rect, RADIUS, RADIUS)

        # Full-bleed icon clipped cleanly to rounded square
        inset = 3.0 if self._dragging else 2.0
        icon_rect = QRectF(inset, inset, w - inset * 2.0, h - inset * 2.0)
        p.save()
        clip = QPainterPath()
        clip.addRoundedRect(icon_rect, RADIUS - 1.5, RADIUS - 1.5)
        p.setClipPath(clip)
        if not effective_playable and not self._dragging:
            p.setOpacity(0.56 if self._hovered else 0.42)
        dpr = self.devicePixelRatioF()
        px_size = max(1, round((w - inset * 2.0) * dpr))
        pm = self._icon.pixmap(QSize(px_size, px_size))
        if not pm.isNull():
            p.drawPixmap(icon_rect, pm, QRectF(0.0, 0.0, float(pm.width()), float(pm.height())))
        p.restore()

        if self._active:
            p.setPen(QPen(QColor("#FFFFFF"), 1.3))
            p.setBrush(QColor(ACCENT if effective_playable else TEXT_DISABLED))
            p.drawEllipse(QPointF(w - 5.5, 5.5), 3.0, 3.0)


class AddPlayerButton(QAbstractButton):
    """Compact square '+' icon button matching PlayerIconButton geometry for adding a player."""

    def __init__(self, *, size: int = 34, parent: QWidget | None = None):
        super().__init__(parent)
        self._size = int(size)
        self._hovered = False
        self._pressed = False
        self.setFixedSize(self._size, self._size)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.PointingHandCursor)

    def sizeHint(self) -> QSize:
        return QSize(self._size, self._size)

    def minimumSizeHint(self) -> QSize:
        return QSize(self._size, self._size)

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

        w = float(self.width())
        h = float(self.height())
        inset = 2.0
        rect = QRectF(inset + 0.5, inset + 0.5, w - inset * 2.0 - 1.0, h - inset * 2.0 - 1.0)

        if self._pressed:
            bg = QColor("#DCEBFB")
            border = QColor(ACCENT)
            fg = QColor(ACCENT)
        elif self._hovered:
            bg = QColor(ACCENT_SOFT)
            border = QColor(ACCENT)
            fg = QColor(ACCENT)
        else:
            bg = QColor("#F6F7F9")
            border = QColor("#CBD5E1")
            fg = QColor(TEXT_MUTED)

        pen = QPen(border, 1.1, Qt.DashLine)
        pen.setDashPattern([3.0, 2.5])
        p.setPen(pen)
        p.setBrush(bg)
        p.drawRoundedRect(rect, RADIUS - 1.5, RADIUS - 1.5)

        cx = w / 2.0
        cy = h / 2.0
        arm = 5.0
        plus_pen = QPen(fg, 1.65, Qt.SolidLine, Qt.RoundCap)
        p.setPen(plus_pen)
        p.drawLine(QPointF(cx - arm, cy), QPointF(cx + arm, cy))
        p.drawLine(QPointF(cx, cy - arm), QPointF(cx, cy + arm))


class FlowLayout(QLayout):
    """Left-to-right wrapping layout with live widget reordering support."""

    def __init__(self, parent: QWidget | None = None, *, h_spacing: int = 5, v_spacing: int = 5):
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._h_spacing = max(0, int(h_spacing))
        self._v_spacing = max(0, int(v_spacing))
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item: QLayoutItem) -> None:
        self._items.append(item)

    def insertWidget(self, index: int, widget: QWidget) -> None:
        self.addChildWidget(widget)
        idx = max(0, min(int(index), len(self._items)))
        self._items.insert(idx, QWidgetItem(widget))
        self.invalidate()

    def moveWidget(self, widget: QWidget, target_index: int) -> bool:
        cur_idx = -1
        for i, item in enumerate(self._items):
            if item.widget() is widget:
                cur_idx = i
                break
        if cur_idx < 0:
            return False
        item = self._items.pop(cur_idx)
        idx = max(0, min(int(target_index), len(self._items)))
        self._items.insert(idx, item)
        self.invalidate()
        self.activate()
        return idx != cur_idx

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._items):
            item = self._items.pop(index)
            self.invalidate()
            return item
        return None

    def expandingDirections(self) -> Qt.Orientations:
        return Qt.Orientations(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._do_layout(QRect(0, 0, max(1, width), 0), test_only=True)

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self) -> QSize:
        return self.minimumSize()

    def minimumSize(self) -> QSize:
        size = QSize(0, 0)
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        m = self.contentsMargins()
        size += QSize(m.left() + m.right(), m.top() + m.bottom())
        return size

    def _do_layout(self, rect: QRect, *, test_only: bool) -> int:
        m = self.contentsMargins()
        effective = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        x = effective.x()
        y = effective.y()
        line_height = 0

        for item in self._items:
            w = item.widget()
            if w is not None and w.isHidden() and self.parentWidget() is not None and self.parentWidget().isVisible():
                continue
            hint = item.sizeHint()
            if (not hint.isValid() or hint.width() <= 0 or hint.height() <= 0) and w is not None:
                hint = w.sizeHint().expandedTo(w.minimumSize())
            next_x = x + hint.width()
            if next_x > effective.right() + 1 and line_height > 0:
                x = effective.x()
                y = y + line_height + self._v_spacing
                next_x = x + hint.width()
                line_height = 0
            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x = next_x + self._h_spacing
            line_height = max(line_height, hint.height())

        return (y + line_height - rect.y()) + m.bottom()


class PlayerFlowArea(QScrollArea):
    """Auto-wrapping player icon container capped at max_rows with overlay vertical scroll."""

    heightChanged = Signal(int)

    def __init__(
        self,
        *,
        max_rows: int = 2,
        row_height: int = 34,
        h_spacing: int = 5,
        v_spacing: int = 5,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._max_rows = max(1, int(max_rows))
        self._row_height = max(24, int(row_height))
        self._v_spacing = max(0, int(v_spacing))
        self._target_height = self._row_height

        self.setFrameShape(QFrame.NoFrame)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self.viewport().setStyleSheet("background: transparent;")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        self._content = QWidget(self)
        self._content.setStyleSheet("background: transparent;")
        self._flow = FlowLayout(self._content, h_spacing=h_spacing, v_spacing=v_spacing)
        self.setWidget(self._content)
        self._vbar_overlay = install_overlay_scrollbar(self)

        self._sync_timer = QTimer(self)
        self._sync_timer.setSingleShot(True)
        self._sync_timer.setInterval(0)
        self._sync_timer.timeout.connect(self.sync_height)

        self.setFixedHeight(self._row_height)

    @property
    def flow_layout(self) -> FlowLayout:
        return self._flow

    @property
    def content_widget(self) -> QWidget:
        return self._content

    @property
    def max_visible_height(self) -> int:
        return self._row_height * self._max_rows + self._v_spacing * (self._max_rows - 1)

    def sizeHint(self) -> QSize:
        return QSize(max(super().sizeHint().width(), self._row_height), self._target_height)

    def minimumSizeHint(self) -> QSize:
        return QSize(self._row_height, self._target_height)

    def sync_height(self, avail_w: int | None = None, *, emit_signal: bool = True) -> None:
        if avail_w is None or avail_w <= 1:
            avail_w = self.viewport().width()
            if avail_w <= 1:
                avail_w = max(self.width(), self._row_height)
        content_h = self._flow.heightForWidth(avail_w)
        if content_h <= 0:
            content_h = self._row_height
        target_h = min(max(content_h, 26), self.max_visible_height)
        changed = target_h != self._target_height
        self._target_height = target_h
        if self._content.minimumHeight() != content_h or self._content.maximumHeight() != content_h:
            self._content.setFixedHeight(content_h)
        if self.minimumHeight() != target_h or self.maximumHeight() != target_h:
            self.setFixedHeight(target_h)
            self.updateGeometry()
            changed = True
        self._flow.activate()
        if changed and emit_signal:
            self.heightChanged.emit(target_h)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync_timer.start()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_timer.start()

    def wheelEvent(self, event: QWheelEvent) -> None:
        vbar = self.verticalScrollBar()
        if vbar is not None and vbar.maximum() > 0:
            delta = event.angleDelta().y()
            if delta != 0:
                step = self._row_height + self._v_spacing
                vbar.setValue(vbar.value() - (step if delta > 0 else -step))
                event.accept()
                return
        event.ignore()


class ProtocolChip(QAbstractButton):
    """Compact clickable protocol badge (DLNA / AirPlay / Cast) with optional mic indicator."""

    rightClicked = Signal(QPointF)

    def __init__(self, label: str, port: int, *, active: bool = True, parent: QWidget | None = None):
        super().__init__(parent)
        self._label = label
        self._port = port
        self._active = active
        self._show_mic = False
        self._hovered = False
        self.setFixedHeight(20)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.PointingHandCursor)
        self._recalc_width()

    @property
    def active(self) -> bool:
        return self._active

    def set_active(self, active: bool) -> None:
        if self._active != active:
            self._active = active
            self.update()

    def set_port(self, port: int) -> None:
        if self._port != port:
            self._port = port
            self.update()

    def set_show_mic(self, show: bool) -> None:
        if self._show_mic != show:
            self._show_mic = show
            self._recalc_width()
            self.update()

    def _recalc_width(self) -> None:
        fm = QFontMetrics(ui_font(8.3, bold=False))
        w = fm.horizontalAdvance(self._label) + 16 + (13 if self._show_mic else 0)
        self.setFixedWidth(w)

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.RightButton:
            self.rightClicked.emit(event.globalPosition())
            event.accept()
            return
        super().mousePressEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)

        if self._active:
            if self.isEnabled():
                bg = QColor("#F5FAFF") if self._hovered else QColor(BG_CARD)
                border = QColor("#8ABCEB" if self._hovered else "#C2D7EE")
                fg = QColor(ACCENT)
            else:
                bg = QColor("#F4F6F9")
                border = QColor("#DCE2EA")
                fg = QColor(TEXT_DISABLED)
            p.setPen(QPen(border, 1.0))
            p.setBrush(bg)
            p.drawRoundedRect(rect, 4.5, 4.5)
        else:
            if self._hovered and self.isEnabled():
                p.setPen(Qt.NoPen)
                p.setBrush(QColor("#E6EAF0"))
                p.drawRoundedRect(rect, 4.5, 4.5)
            fg = QColor(TEXT_DISABLED if not self.isEnabled() else "#646C79")

        p.setFont(ui_font(8.3, bold=self._active))
        p.setPen(fg)
        text_rect = QRectF(0, 0, self.width() - (13 if self._show_mic else 0), self.height())
        p.drawText(text_rect, Qt.AlignCenter, self._label)

        if self._show_mic:
            mic_box = QRectF(self.width() - 15, (self.height() - 10) / 2.0, 10, 10)
            draw_vector_icon(p, "mic", mic_box, fg, pen_width=1.2)


class ModeChip(QAbstractButton):
    """Compact toggle pill (e.g. '持续', '自动'), optionally matching ProtocolChip tray style."""

    def __init__(
        self,
        text: str,
        *,
        checked: bool = False,
        height: int = 24,
        tray_style: bool = False,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setCheckable(True)
        self.setChecked(checked)
        self._text = text
        self._tray_style = tray_style
        self._hovered = False
        self.setFixedHeight(height)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.PointingHandCursor)
        fm = QFontMetrics(ui_font(8.3 if tray_style else 8.5))
        self.setFixedWidth(fm.horizontalAdvance(text) + (16 if tray_style else 18))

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
        rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        on = self.isChecked()
        if self._tray_style:
            if on:
                if self.isEnabled():
                    bg = QColor("#F5FAFF") if self._hovered else QColor(BG_CARD)
                    border = QColor("#8ABCEB" if self._hovered else "#C2D7EE")
                    fg = QColor(ACCENT)
                else:
                    bg = QColor("#F4F6F9")
                    border = QColor("#DCE2EA")
                    fg = QColor(TEXT_DISABLED)
                p.setPen(QPen(border, 1.0))
                p.setBrush(bg)
                p.drawRoundedRect(rect, 4.5, 4.5)
            else:
                if self._hovered and self.isEnabled():
                    p.setPen(Qt.NoPen)
                    p.setBrush(QColor("#E6EAF0"))
                    p.drawRoundedRect(rect, 4.5, 4.5)
                fg = QColor(TEXT_DISABLED if not self.isEnabled() else "#646C79")
            p.setFont(ui_font(8.3, bold=on))
            p.setPen(fg)
            p.drawText(QRectF(0.0, 0.0, float(self.width()), float(self.height())), Qt.AlignCenter, self._text)
            return

        if on:
            bg = QColor("#DFEEFC") if self._hovered else QColor(ACCENT_SOFT)
            border = QColor("#7FB5EA" if self._hovered else "#9EC5EE")
            fg = QColor(ACCENT)
        else:
            bg = QColor("#F1F5FA") if self._hovered else QColor("#F8F9FB")
            border = QColor("#C8D6E8" if self._hovered else "#E5E9F0")
            fg = QColor(TEXT_PRIMARY if self._hovered else TEXT_SECONDARY)
        if not self.isEnabled():
            fg = QColor(TEXT_DISABLED)
        p.setPen(QPen(border, 1.0))
        p.setBrush(bg)
        p.drawRoundedRect(rect, RADIUS_SM, RADIUS_SM)
        p.setFont(ui_font(8.5, bold=on))
        p.setPen(fg)
        p.drawText(rect, Qt.AlignCenter, self._text)


class ToggleSwitch(QAbstractButton):
    """Smooth pill switch, with optional inline label for compact toolbar rows."""

    def __init__(
        self,
        checked: bool = False,
        *,
        label: str = "",
        height: int = 24,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._label = label
        self._hovered = False
        self.setCheckable(True)
        self.setChecked(checked)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.PointingHandCursor)
        if label:
            fm = QFontMetrics(ui_font(8.3, bold=True))
            tw = fm.horizontalAdvance(label)
            self._track_w = 30.0
            self._track_h = 16.0
            self.setFixedSize(tw + 6 + int(self._track_w) + 6, height)
        else:
            self._track_w = 32.0
            self._track_h = 18.0
            self.setFixedSize(32, 18)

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
        on = self.isChecked()

        if self._label and self._hovered and self.isEnabled():
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#F1F5FA"))
            p.drawRoundedRect(QRectF(0.0, 0.0, self.width(), self.height()), RADIUS_SM, RADIUS_SM)

        if self._label:
            fg = QColor(TEXT_DISABLED) if not self.isEnabled() else (
                QColor(ACCENT) if on else QColor(TEXT_PRIMARY if self._hovered else "#5A6270")
            )
            p.setFont(ui_font(8.3, bold=on))
            p.setPen(fg)
            fm = p.fontMetrics()
            ty = (self.height() + fm.ascent() - fm.descent()) / 2.0
            p.drawText(QPointF(4.0, ty), self._label)
            tx = self.width() - self._track_w - 2.0
            ty_track = (self.height() - self._track_h) / 2.0
        else:
            tx = 0.0
            ty_track = 0.0

        if not self.isEnabled():
            track = QColor("#DCE0E6")
        elif on:
            track = QColor(ACCENT_HOVER if self._hovered else ACCENT)
        else:
            track = QColor("#B4BCC8" if self._hovered else "#C5CBD4")

        radius = self._track_h / 2.0
        p.setPen(Qt.NoPen)
        p.setBrush(track)
        p.drawRoundedRect(QRectF(tx, ty_track, self._track_w, self._track_h), radius, radius)

        knob_d = self._track_h - 4.0
        pad = 2.0
        kx = tx + self._track_w - knob_d - pad if on else tx + pad
        p.setBrush(QColor("#FFFFFF"))
        p.drawEllipse(QRectF(kx, ty_track + pad, knob_d, knob_d))


class RunNoteLabel(QWidget):
    """Status indicator with leading dot, optional pill badge, and smooth marquee scroll on overflow."""

    _DOT_OFFSET = 14

    def __init__(
        self,
        text: str = "",
        color: str = TEXT_SECONDARY,
        parent: QWidget | None = None,
        *,
        badge: bool = False,
    ):
        super().__init__(parent)
        self._text = text
        self._color = QColor(color)
        self._badge = badge
        self._offset = 0.0
        self._pause_ticks = 40
        self.setFixedHeight(22 if badge else 20)
        self.setSizePolicy(
            QSizePolicy.Maximum if badge else QSizePolicy.Expanding,
            QSizePolicy.Fixed,
        )

        self._timer = QTimer(self)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self._on_tick)

    def _font(self):
        return ui_font(8.2 if self._badge else 8.6, bold=(self._color != QColor(TEXT_SECONDARY)))

    def _text_left(self) -> int:
        return 17 if self._badge else self._DOT_OFFSET

    def _text_right_pad(self) -> int:
        return 8 if self._badge else 4

    def sizeHint(self) -> QSize:
        if not self._badge:
            return super().sizeHint()
        fm = QFontMetrics(self._font())
        tw = fm.horizontalAdvance(self._text)
        return QSize(max(54, tw + self._text_left() + self._text_right_pad()), self.height())

    def minimumSizeHint(self) -> QSize:
        if not self._badge:
            return super().minimumSizeHint()
        return QSize(48, self.height())

    def set_status(self, text: str, color: str = TEXT_SECONDARY) -> None:
        self._text = text
        self._color = QColor(color)
        self._offset = 0.0
        self._pause_ticks = 45
        self.setToolTip(text if len(text) > 16 else "")
        self.updateGeometry()
        self._sync_scroll()
        self.update()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync_scroll()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self._timer.stop()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_scroll()

    def _is_effectively_visible(self) -> bool:
        if not self.isVisible():
            return False
        win = self.window()
        return win is None or (win.isVisible() and not win.isMinimized())

    def _avail_text_width(self) -> int:
        return max(1, self.width() - self._text_left() - self._text_right_pad())

    def _sync_scroll(self) -> None:
        fm = QFontMetrics(self._font())
        if fm.horizontalAdvance(self._text) > self._avail_text_width() and self._is_effectively_visible():
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._offset = 0.0
            self._timer.stop()

    def _on_tick(self) -> None:
        if not self._is_effectively_visible():
            self._timer.stop()
            return
        fm = QFontMetrics(self._font())
        tw = fm.horizontalAdvance(self._text)
        gap = 36
        if tw <= self._avail_text_width():
            self._offset = 0.0
            self._timer.stop()
            self.update()
            return
        if self._pause_ticks > 0:
            self._pause_ticks -= 1
            return
        self._offset += 0.9
        if self._offset >= tw + gap:
            self._offset = 0.0
            self._pause_ticks = 45
        self.update()

    def _badge_fill(self) -> QColor:
        if self._color == QColor(ACCENT):
            return QColor(ACCENT_SOFT)
        if self._color == QColor(ERROR):
            return QColor(ERROR_SOFT)
        if self._color == QColor(WARNING):
            return QColor("#FFF4E5")
        return QColor("#F2F4F7")

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)

        if self._badge:
            p.setPen(Qt.NoPen)
            p.setBrush(self._badge_fill())
            p.drawRoundedRect(QRectF(0.0, 0.0, self.width(), self.height()), 6.0, 6.0)

        dot_color = QColor("#9AA2AF") if self._color == QColor(TEXT_SECONDARY) else self._color
        dot_x = 9.5 if self._badge else 4.0
        dot_r = 2.9 if self._badge else 3.2
        p.setPen(Qt.NoPen)
        p.setBrush(dot_color)
        p.drawEllipse(QPointF(dot_x, self.height() / 2.0), dot_r, dot_r)

        text_color = QColor("#5A6270") if self._color == QColor(TEXT_SECONDARY) else self._color
        p.setFont(self._font())
        p.setPen(text_color)
        fm = p.fontMetrics()
        tw = fm.horizontalAdvance(self._text)
        y = (self.height() + fm.ascent() - fm.descent()) / 2.0
        left = float(self._text_left())
        clip_w = float(max(1, self.width() - self._text_left() - self._text_right_pad()))
        p.save()
        p.setClipRect(QRectF(left, 0.0, clip_w, float(self.height())))
        if tw <= self._avail_text_width():
            p.drawText(QPointF(left, y), self._text)
        else:
            gap = 36
            p.drawText(QPointF(left - self._offset, y), self._text)
            p.drawText(QPointF(left + tw + gap - self._offset, y), self._text)
        p.restore()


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


class WheelSelector(QWidget):
    """Smooth anti-aliased QPainter numeric roller wheel for RecordDialog."""

    valueChanged = Signal(int)

    ITEM_H = 30
    VISIBLE = 5

    def __init__(self, min_val: int = 0, max_val: int = 59, parent: QWidget | None = None):
        super().__init__(parent)
        self._min = min_val
        self._max = max_val
        self._count = max_val - min_val + 1
        self._value = min_val
        self._offset = 0.0
        self._drag_y: float | None = None
        self._drag_start_offset = 0.0
        self._drag_start_value = min_val
        self._edit: QLineEdit | None = None

        self.setFixedSize(64, self.ITEM_H * self.VISIBLE)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.SizeVerCursor)

    def value(self) -> int:
        return self._value

    def setValue(self, val: int) -> None:
        clamped = max(self._min, min(self._max, int(val)))
        if clamped != self._value or self._offset != 0.0:
            self._value = clamped
            self._offset = 0.0
            self.update()

    def _step(self, delta: int) -> None:
        self._value = self._min + ((self._value + delta - self._min) % self._count)
        self._offset = 0.0
        self.update()
        self.valueChanged.emit(self._value)

    def _finish_edit(self, *, apply: bool = True) -> None:
        ed = self._edit
        if ed is None:
            return
        self._edit = None
        txt = ed.text().strip()
        ed.removeEventFilter(self)
        try:
            ed.returnPressed.disconnect()
        except RuntimeError:
            pass
        try:
            ed.editingFinished.disconnect()
        except RuntimeError:
            pass
        ed.hide()
        ed.deleteLater()
        if apply:
            try:
                prev = self._value
                self.setValue(int(txt))
                if self._value != prev:
                    self.valueChanged.emit(self._value)
            except ValueError:
                pass
        self.update()

    def eventFilter(self, obj, event) -> bool:
        if obj is self._edit:
            if event.type() == QEvent.Wheel:
                dy = event.angleDelta().y()
                self._finish_edit(apply=True)
                if dy > 0:
                    self._step(-1)
                elif dy < 0:
                    self._step(1)
                event.accept()
                return True
            if event.type() == QEvent.KeyPress and event.key() == Qt.Key_Escape:
                self._finish_edit(apply=False)
                event.accept()
                return True
        return super().eventFilter(obj, event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        if self._edit is not None:
            self._finish_edit(apply=True)
        dy = event.angleDelta().y()
        if dy > 0:
            self._step(-1)
        elif dy < 0:
            self._step(1)
        event.accept()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            if self._edit is not None:
                self._finish_edit(apply=True)
            self._drag_y = event.position().y()
            self._drag_start_offset = self._offset
            self._drag_start_value = self._value
            event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_y is not None:
            raw = self._drag_start_offset + (event.position().y() - self._drag_y) / self.ITEM_H
            steps = math.floor(raw + 0.5)
            self._offset = raw - steps
            new_val = self._min + ((self._drag_start_value - steps - self._min) % self._count)
            if new_val != self._value:
                self._value = new_val
                self.valueChanged.emit(self._value)
            self.update()
            event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._drag_y is not None:
            self._drag_y = None
            self._offset = 0.0
            self.update()
            event.accept()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if self._edit is not None:
            return
        self._drag_y = None
        self._offset = 0.0
        cy = (self.height() - self.ITEM_H) // 2
        ed = QLineEdit(f"{self._value:02d}", self)
        ed.setAlignment(Qt.AlignCenter)
        ed.setGeometry(4, cy + 1, self.width() - 8, self.ITEM_H - 2)
        ed.selectAll()
        ed.setFocus()
        ed.installEventFilter(self)
        self._edit = ed

        ed.returnPressed.connect(lambda: self._finish_edit(apply=True))
        ed.editingFinished.connect(lambda: self._finish_edit(apply=True))
        ed.show()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        outer = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        p.setPen(QPen(QColor(BORDER_COLOR), 1.0))
        p.setBrush(QColor(BG_CARD))
        p.drawRoundedRect(outer, RADIUS, RADIUS)

        clip_path = QPainterPath()
        clip_path.addRoundedRect(QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0), RADIUS - 1.0, RADIUS - 1.0)
        p.setClipPath(clip_path)

        cy = self.height() / 2.0
        sel_rect = QRectF(4.0, cy - self.ITEM_H / 2.0, self.width() - 8.0, self.ITEM_H)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(ACCENT_SOFT))
        p.drawRoundedRect(sel_rect, RADIUS_SM, RADIUS_SM)

        base_shift = math.floor(self._offset + 0.5)
        frac_offset = self._offset - base_shift
        center_idx = self.VISIBLE // 2
        for i in range(-center_idx - 1, center_idx + 2):
            y = cy + (i + frac_offset) * self.ITEM_H
            if y < -self.ITEM_H or y > self.height() + self.ITEM_H:
                continue
            val = self._min + ((self._value + i - base_shift - self._min) % self._count)
            dist = abs(y - cy) / self.ITEM_H
            if dist < 0.45:
                p.setFont(ui_font(12.0, bold=True))
                p.setPen(QColor(ACCENT))
            elif dist < 1.45:
                p.setFont(ui_font(10.0, bold=False))
                p.setPen(QColor(TEXT_PRIMARY))
            else:
                p.setFont(ui_font(9.0, bold=False))
                p.setPen(QColor(TEXT_DISABLED))
            p.drawText(QRectF(0, y - self.ITEM_H / 2.0, self.width(), self.ITEM_H), Qt.AlignCenter, f"{val:02d}")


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
