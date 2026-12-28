"""Flow layout and draggable player icon bar controls."""

from __future__ import annotations

import math

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QCursor,
    QIcon,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QFrame,
    QLayout,
    QLayoutItem,
    QScrollArea,
    QSizePolicy,
    QWidget,
    QWidgetItem,
)

from ..theme import (
    ACCENT,
    ACCENT_SOFT,
    RADIUS,
    TEXT_DISABLED,
    TEXT_MUTED,
)
from .overlay import install_overlay_scrollbar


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
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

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
        self.setCursor(Qt.CursorShape.ClosedHandCursor)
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
        if event.button() == Qt.MouseButton.RightButton:
            self._long_press_timer.stop()
            self.rightClicked.emit(event.globalPosition())
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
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
        if event.button() == Qt.MouseButton.LeftButton:
            self._long_press_timer.stop()
            was_dragging = self._dragging
            was_pressed = self._pressed
            self._dragging = False
            self._pressed = False
            self.setCursor(Qt.CursorShape.PointingHandCursor)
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
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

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
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(0, 0, 0, 28))
            p.drawRoundedRect(rect, RADIUS, RADIUS)
        elif self._hovered:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(0, 0, 0, 16 if effective_playable else 10))
            p.drawRoundedRect(rect, RADIUS, RADIUS)
        elif self._active:
            p.setPen(Qt.PenStyle.NoPen)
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
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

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

        pen = QPen(border, 1.1, Qt.PenStyle.DashLine)
        pen.setDashPattern([3.0, 2.5])
        p.setPen(pen)
        p.setBrush(bg)
        p.drawRoundedRect(rect, RADIUS - 1.5, RADIUS - 1.5)

        cx = w / 2.0
        cy = h / 2.0
        arm = 5.0
        plus_pen = QPen(fg, 1.65, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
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

    def expandingDirections(self) -> Qt.Orientation:
        return Qt.Orientation(0)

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
            pw = self.parentWidget()
            if w is not None and w.isHidden() and pw is not None and pw.isVisible():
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

        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self.viewport().setStyleSheet("background: transparent;")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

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

