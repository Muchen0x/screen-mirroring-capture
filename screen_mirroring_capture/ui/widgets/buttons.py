"""Custom painted button, chip, and toggle controls."""

from __future__ import annotations

import math
import time

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFontMetrics,
    QIcon,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
    QPolygonF,
)
from PySide6.QtWidgets import QAbstractButton, QPushButton, QWidget

from ..theme import (
    ACCENT,
    ACCENT_HOVER,
    ACCENT_SOFT,
    BG_CARD,
    BG_HOVER,
    BG_PRESSED,
    BG_SUBTLE,
    BORDER_COLOR,
    BORDER_HOVER,
    ERROR,
    ERROR_SOFT,
    RADIUS,
    RADIUS_SM,
    TEXT_BUTTON,
    TEXT_DISABLED,
    TEXT_PRIMARY,
    WARNING,
    draw_vector_icon,
    ui_font,
)


def _now_ms() -> float:
    return time.monotonic() * 1000.0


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
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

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
        if event.button() == Qt.MouseButton.RightButton:
            self.rightClicked.emit(event.globalPosition())
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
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
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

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
            pen = QPen(ink, 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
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
                p.setPen(QPen(hc, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawPolygon(halo_tri)

            tri = QPolygonF([
                QPointF(cx - r * 0.58, cy - r * 0.88),
                QPointF(cx + r * 0.98, cy),
                QPointF(cx - r * 0.58, cy + r * 0.88),
            ])
            p.setPen(Qt.PenStyle.NoPen)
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
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRoundedRect(QRectF(cx - hr, cy - hr, hr * 2, hr * 2), 4.0, 4.0)

            p.setPen(Qt.PenStyle.NoPen)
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
            p.setPen(QPen(icon_color, 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawArc(arc_rect, int(angle * 16), -230 * 16)
        elif self._mode == "idle":
            if self._continuous:
                # Continuous-capture idle: gentle dual-arc orbital loop ring + compact play triangle
                loop_r = inner_r - 3.6
                loop_rect = QRectF(cx - loop_r, icy - loop_r, loop_r * 2.0, loop_r * 2.0)
                angle = -((elapsed % self.LOOP_IDLE_PERIOD_MS) / self.LOOP_IDLE_PERIOD_MS) * 360.0
                arc_color = QColor(icon_color)
                arc_color.setAlpha(155 if self.isEnabled() else 80)
                p.setPen(QPen(arc_color, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawArc(loop_rect, int(angle * 16), -115 * 16)
                p.drawArc(loop_rect, int((angle + 180.0) * 16), -115 * 16)
                # Subtle leading dots on the two orbital arcs
                if self.isEnabled():
                    dot_c = QColor(icon_color)
                    dot_c.setAlpha(200)
                    p.setPen(Qt.PenStyle.NoPen)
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
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.drawEllipse(QPointF(cx, icy), inner_r - 2.5, inner_r - 2.5)
                r = inner_r * 0.39
            ox = cx + 1.3  # optical centering shift for right-pointing triangle
            tri = QPolygonF([
                QPointF(ox - r * 0.68, icy - r * 0.92),
                QPointF(ox + r * 0.92, icy),
                QPointF(ox - r * 0.68, icy + r * 0.92),
            ])
            p.setPen(QPen(icon_color, 1.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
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
                    p.setPen(QPen(arc_c, 1.7, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                    p.setBrush(Qt.BrushStyle.NoBrush)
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
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.drawEllipse(QPointF(cx, icy), hr, hr)
                r = inner_r * 0.31
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(icon_color)
            p.drawRoundedRect(QRectF(cx - r, icy - r, r * 2.0, r * 2.0), 2.6, 2.6)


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
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_glyph(self, glyph: str) -> None:
        if self._glyph != glyph:
            self._glyph = glyph
            self.update()

    def set_color(self, color: str | QColor) -> None:
        c = color if isinstance(color, QColor) else QColor(color)
        if self._color != c:
            self._color = c
            self.update()

    def set_hover_color(self, color: str | QColor) -> None:
        c = color if isinstance(color, QColor) else QColor(color)
        if self._hover_color != c:
            self._hover_color = c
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
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            self.update()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.RightButton and self.isEnabled():
            if self.rect().contains(event.position().toPoint()):
                self.rightClicked.emit()
            event.accept()
            return
        self._pressed = False
        self.update()
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        if self.isEnabled() and (self._hovered or self._pressed):
            bg = QColor(0, 0, 0, 26 if self._pressed else 14)
            p.setPen(Qt.PenStyle.NoPen)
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
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(ACCENT))
            p.drawRoundedRect(brect, bh / 2.0, bh / 2.0)
            p.setPen(QColor("#FFFFFF"))
            p.drawText(brect, Qt.AlignmentFlag.AlignCenter, txt)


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
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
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

    def setIcon(self, icon: QIcon | QPixmap) -> None:  # noqa: N802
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
        if event.button() == Qt.MouseButton.RightButton and self.isEnabled():
            if self.rect().contains(event.position().toPoint()):
                self.rightClicked.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if self._dot_color:
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setPen(Qt.PenStyle.NoPen)
            c = QColor(self._dot_color if self.isEnabled() else TEXT_DISABLED)
            p.setBrush(c)
            p.drawEllipse(QPointF(10.0, self.height() / 2.0), 3.0, 3.0)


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
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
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
        if event.button() == Qt.MouseButton.RightButton:
            self.rightClicked.emit(event.globalPosition())
            event.accept()
            return
        super().mousePressEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)

        if self._active:
            if self.isEnabled():
                bg = QColor("#F5FAFF") if self._hovered else QColor(BG_CARD)
                border = QColor("#8ABCEB" if self._hovered else "#C2D7EE")
                fg = QColor(ACCENT)
            else:
                bg = QColor("#DFECF9")
                border = QColor("#8EB4D8")
                fg = QColor("#356CA3")
            p.setPen(QPen(border, 1.0))
            p.setBrush(bg)
            p.drawRoundedRect(rect, 4.5, 4.5)
        else:
            if self._hovered and self.isEnabled():
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor("#E6EAF0"))
                p.drawRoundedRect(rect, 4.5, 4.5)
            fg = QColor("#A6AEBA" if not self.isEnabled() else "#646C79")

        p.setFont(ui_font(8.3, bold=self._active))
        p.setPen(fg)
        text_rect = QRectF(0, 0, self.width() - (13 if self._show_mic else 0), self.height())
        p.drawText(text_rect, Qt.AlignmentFlag.AlignCenter, self._label)

        if self._show_mic:
            mic_box = QRectF(self.width() - 15, (self.height() - 10) / 2.0, 10, 10)
            draw_vector_icon(p, "mic", mic_box, fg, pen_width=1.2)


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
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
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
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        on = self.isChecked()

        if self._label and self._hovered and self.isEnabled():
            p.setPen(Qt.PenStyle.NoPen)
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
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(track)
        p.drawRoundedRect(QRectF(tx, ty_track, self._track_w, self._track_h), radius, radius)

        knob_d = self._track_h - 4.0
        pad = 2.0
        kx = tx + self._track_w - knob_d - pad if on else tx + pad
        p.setBrush(QColor("#FFFFFF"))
        p.drawEllipse(QRectF(kx, ty_track + pad, knob_d, knob_d))

