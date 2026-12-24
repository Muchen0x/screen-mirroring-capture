"""Custom painted controls matching the audio-splitter visual craft."""

from __future__ import annotations

import math
import time

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFontMetrics,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QSplitterHandle,
    QWidget,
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
        self.setStyleSheet(
            f"QFrame#CardFrame {{"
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

    def __init__(self, size: int = 38, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFixedSize(size, size)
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

        ink = QColor(self._tint) if self.isEnabled() else QColor(TEXT_DISABLED)
        rect = QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0)

        # Hover/press rounded pad tinted subtly from current ink
        if self._hovered or self._pressed:
            pad = QColor(ink)
            pad.setAlpha(38 if self._pressed else 22)
            p.setPen(Qt.NoPen)
            p.setBrush(pad)
            p.drawRoundedRect(rect, RADIUS, RADIUS)

        cx = self.width() / 2.0
        cy = self.height() / 2.0 + (0.8 if self._pressed else 0.0)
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


class IconButton(QAbstractButton):
    """Frameless vector icon button with 8px hover pad and optional spin-once animation."""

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

    def _apply_style(self) -> None:
        pad_left = 18 if self._dot_color else 10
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

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if self._dot_color:
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing, True)
            p.setPen(Qt.NoPen)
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
        self.setFixedHeight(22)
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

        if self._active and self.isEnabled():
            bg = QColor("#DCEBFB") if self._hovered else QColor(ACCENT_SOFT)
            border = QColor(ACCENT_BORDER)
            fg = QColor(ACCENT)
        else:
            bg = QColor(BG_SUBTLE) if self._hovered else QColor(BG_CARD)
            border = QColor(BORDER_HOVER if self._hovered else BORDER_COLOR)
            fg = QColor(TEXT_DISABLED if not self.isEnabled() else TEXT_MUTED)

        p.setPen(QPen(border, 1.0))
        p.setBrush(bg)
        p.drawRoundedRect(rect, RADIUS_SM, RADIUS_SM)

        p.setFont(ui_font(8.3, bold=self._active))
        p.setPen(fg)
        text_rect = QRectF(0, 0, self.width() - (13 if self._show_mic else 0), self.height())
        p.drawText(text_rect, Qt.AlignCenter, self._label)

        if self._show_mic:
            mic_box = QRectF(self.width() - 15, (self.height() - 10) / 2.0, 10, 10)
            draw_vector_icon(p, "mic", mic_box, fg, pen_width=1.2)


class ModeChip(QAbstractButton):
    """Compact toggle pill (e.g. '∞ 持续', '自动')."""

    def __init__(self, text: str, *, checked: bool = False, height: int = 24, parent: QWidget | None = None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setChecked(checked)
        self._text = text
        self._hovered = False
        self.setFixedHeight(height)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.PointingHandCursor)
        fm = QFontMetrics(ui_font(8.5))
        self.setFixedWidth(fm.horizontalAdvance(text) + 18)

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
        if on:
            bg = QColor("#DCEBFB") if self._hovered else QColor(ACCENT_SOFT)
            border = QColor(ACCENT_BORDER)
            fg = QColor(ACCENT)
        else:
            bg = QColor(BG_SUBTLE) if self._hovered else QColor(BG_CARD)
            border = QColor(BORDER_HOVER if self._hovered else BORDER_COLOR)
            fg = QColor(TEXT_SECONDARY)
        if not self.isEnabled():
            fg = QColor(TEXT_DISABLED)
        p.setPen(QPen(border, 1.0))
        p.setBrush(bg)
        p.drawRoundedRect(rect, RADIUS_SM, RADIUS_SM)
        p.setFont(ui_font(8.5, bold=on))
        p.setPen(fg)
        p.drawText(rect, Qt.AlignCenter, self._text)


class ToggleSwitch(QAbstractButton):
    """Smooth 32x18 pill switch for SettingsFlyout rows."""

    def __init__(self, checked: bool = False, parent: QWidget | None = None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setChecked(checked)
        self.setFixedSize(32, 18)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.PointingHandCursor)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        on = self.isChecked()
        track = QColor(ACCENT if on else "#C5CBD4")
        if not self.isEnabled():
            track = QColor("#DCE0E6")
        p.setPen(Qt.NoPen)
        p.setBrush(track)
        p.drawRoundedRect(QRectF(0, 0, self.width(), self.height()), 9.0, 9.0)

        kx = self.width() - 15.0 if on else 3.0
        p.setBrush(QColor("#FFFFFF"))
        p.drawEllipse(QRectF(kx, 3.0, 12.0, 12.0))


class RunNoteLabel(QWidget):
    """Status label that auto-scrolls smoothly when text overflows available width."""

    def __init__(self, text: str = "", color: str = TEXT_SECONDARY, parent: QWidget | None = None):
        super().__init__(parent)
        self._text = text
        self._color = QColor(color)
        self._offset = 0.0
        self._pause_ticks = 40
        self.setFixedHeight(20)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        self._timer = QTimer(self)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self._on_tick)

    def set_status(self, text: str, color: str = TEXT_SECONDARY) -> None:
        self._text = text
        self._color = QColor(color)
        self._offset = 0.0
        self._pause_ticks = 45
        self.setToolTip(text if len(text) > 20 else "")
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

    def _sync_scroll(self) -> None:
        fm = QFontMetrics(ui_font(8.8))
        if fm.horizontalAdvance(self._text) > self.width() - 4 and self._is_effectively_visible():
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._offset = 0.0
            self._timer.stop()

    def _on_tick(self) -> None:
        if not self._is_effectively_visible():
            self._timer.stop()
            return
        fm = QFontMetrics(ui_font(8.8))
        tw = fm.horizontalAdvance(self._text)
        gap = 36
        if tw <= self.width() - 4:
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

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setFont(ui_font(8.8))
        p.setPen(self._color)
        fm = p.fontMetrics()
        tw = fm.horizontalAdvance(self._text)
        y = (self.height() + fm.ascent() - fm.descent()) / 2.0
        if tw <= self.width() - 2:
            p.drawText(QPointF(0.0, y), self._text)
        else:
            gap = 36
            p.drawText(QPointF(-self._offset, y), self._text)
            p.drawText(QPointF(tw + gap - self._offset, y), self._text)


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
            # Subtle 1.5px full-width seam line
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#D5DAE2"))
            p.drawRoundedRect(QRectF(10.0, cy - 0.75, max(0.0, self.width() - 20.0), 1.5), 0.75, 0.75)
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

    def wheelEvent(self, event: QWheelEvent) -> None:
        dy = event.angleDelta().y()
        if dy > 0:
            self._step(-1)
        elif dy < 0:
            self._step(1)
        event.accept()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            self._drag_y = event.position().y()
            self._drag_start_offset = self._offset
            event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_y is not None:
            self._offset = self._drag_start_offset + (event.position().y() - self._drag_y) / self.ITEM_H
            self.update()
            event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._drag_y is not None:
            self._drag_y = None
            new_val = self._min + ((self._value - round(self._offset) - self._min) % self._count)
            self._value = new_val
            self._offset = 0.0
            self.update()
            self.valueChanged.emit(self._value)
            event.accept()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if self._edit is not None:
            return
        cy = (self.height() - self.ITEM_H) // 2
        ed = QLineEdit(f"{self._value:02d}", self)
        ed.setAlignment(Qt.AlignCenter)
        ed.setGeometry(4, cy + 1, self.width() - 8, self.ITEM_H - 2)
        ed.selectAll()
        ed.setFocus()
        self._edit = ed

        def commit() -> None:
            if self._edit is None:
                return
            txt = self._edit.text().strip()
            self._edit.deleteLater()
            self._edit = None
            try:
                self.setValue(int(txt))
                self.valueChanged.emit(self._value)
            except ValueError:
                pass

        ed.returnPressed.connect(commit)
        ed.editingFinished.connect(commit)
        ed.show()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(QPen(QColor(BORDER_COLOR), 1.0))
        p.setBrush(QColor(BG_CARD))
        p.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0), RADIUS, RADIUS)

        cy = self.height() / 2.0
        sel_rect = QRectF(4.0, cy - self.ITEM_H / 2.0, self.width() - 8.0, self.ITEM_H)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(ACCENT_SOFT))
        p.drawRoundedRect(sel_rect, RADIUS_SM, RADIUS_SM)

        center_idx = self.VISIBLE // 2
        for i in range(-center_idx - 1, center_idx + 2):
            y = cy + (i + self._offset) * self.ITEM_H
            if y < -self.ITEM_H or y > self.height() + self.ITEM_H:
                continue
            val = self._min + ((self._value + i - self._min) % self._count)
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
