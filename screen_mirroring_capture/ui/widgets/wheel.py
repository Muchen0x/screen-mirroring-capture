"""Vertical wheel/drum numeric selector with click-to-type inline editing."""

from __future__ import annotations

import math

from PySide6.QtCore import QEvent, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPainterPath, QPen, QWheelEvent
from PySide6.QtWidgets import QLineEdit, QWidget

from ..theme import (
    ACCENT,
    ACCENT_SOFT,
    BG_CARD,
    BORDER_COLOR,
    RADIUS,
    RADIUS_SM,
    TEXT_DISABLED,
    TEXT_PRIMARY,
    ui_font,
)


class WheelSelector(QWidget):
    """Smooth anti-aliased QPainter numeric roller wheel for RecordDialog."""

    valueChanged = Signal(int)

    ITEM_H = 30
    VISIBLE = 5

    def __init__(
        self,
        min_val: int = 0,
        max_val: int = 59,
        parent: QWidget | None = None,
        *,
        item_h: int = ITEM_H,
        visible: int = VISIBLE,
        width: int = 64,
    ):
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
        self._item_h = max(18, int(item_h))
        self._visible = max(3, int(visible))

        self.setFixedSize(max(40, int(width)), self._item_h * self._visible)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.SizeVerCursor)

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
            if event.type() == QEvent.Type.Wheel:
                dy = event.angleDelta().y()
                self._finish_edit(apply=True)
                if dy > 0:
                    self._step(-1)
                elif dy < 0:
                    self._step(1)
                event.accept()
                return True
            if event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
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
        if event.button() == Qt.MouseButton.LeftButton:
            if self._edit is not None:
                self._finish_edit(apply=True)
            self._drag_y = event.position().y()
            self._drag_start_offset = self._offset
            self._drag_start_value = self._value
            event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_y is not None:
            raw = self._drag_start_offset + (event.position().y() - self._drag_y) / self._item_h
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
        cy = (self.height() - self._item_h) // 2
        ed = QLineEdit(f"{self._value:02d}", self)
        ed.setAlignment(Qt.AlignmentFlag.AlignCenter)
        ed.setGeometry(4, cy + 1, self.width() - 8, self._item_h - 2)
        ed.selectAll()
        ed.setFocus()
        ed.installEventFilter(self)
        self._edit = ed

        ed.returnPressed.connect(lambda: self._finish_edit(apply=True))
        ed.editingFinished.connect(lambda: self._finish_edit(apply=True))
        ed.show()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        outer = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        p.setPen(QPen(QColor(BORDER_COLOR), 1.0))
        p.setBrush(QColor(BG_CARD))
        p.drawRoundedRect(outer, RADIUS, RADIUS)

        clip_path = QPainterPath()
        clip_path.addRoundedRect(QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0), RADIUS - 1.0, RADIUS - 1.0)
        p.setClipPath(clip_path)

        cy = self.height() / 2.0
        sel_rect = QRectF(3.0, cy - self._item_h / 2.0, self.width() - 6.0, self._item_h)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(ACCENT_SOFT))
        p.drawRoundedRect(sel_rect, RADIUS_SM, RADIUS_SM)

        compact = self._item_h <= 24
        center_pt = 10.5 if compact else 12.0
        near_pt = 8.8 if compact else 10.0
        far_pt = 8.0 if compact else 9.0

        base_shift = math.floor(self._offset + 0.5)
        frac_offset = self._offset - base_shift
        center_idx = self._visible // 2
        for i in range(-center_idx - 1, center_idx + 2):
            y = cy + (i + frac_offset) * self._item_h
            if y < -self._item_h or y > self.height() + self._item_h:
                continue
            val = self._min + ((self._value + i - base_shift - self._min) % self._count)
            dist = abs(y - cy) / self._item_h
            if dist < 0.45:
                p.setFont(ui_font(center_pt, bold=True))
                p.setPen(QColor(ACCENT))
            elif dist < 1.45:
                p.setFont(ui_font(near_pt, bold=False))
                p.setPen(QColor(TEXT_PRIMARY))
            else:
                p.setFont(ui_font(far_pt, bold=False))
                p.setPen(QColor(TEXT_DISABLED))
            p.drawText(QRectF(0, y - self._item_h / 2.0, self.width(), self._item_h), Qt.AlignmentFlag.AlignCenter, f"{val:02d}")

