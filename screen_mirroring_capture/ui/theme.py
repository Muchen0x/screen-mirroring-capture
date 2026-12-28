"""Design tokens, unified stylesheet, and crisp QPainter vector icon rendering.

Visual craft aligns with audio-splitter:
- Unified light-gray surface (#F0F0F0) across titlebar, canvas, and seams
- Pure-white cards/inputs/popups (#FFFFFF) with 1px #CBD0D8 borders
- Global 8px corner radius across windows, cards, buttons, menus, and tooltips
- Microsoft YaHei UI 9pt baseline typography, zero dotted focus rings
"""

from __future__ import annotations

import math
import os
import shutil
import sys
from pathlib import Path

from PySide6.QtCore import QFileInfo, QPointF, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QIcon, QPainter, QPainterPath, QPalette, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import QFileIconProvider, QProxyStyle, QStyle

# ── Design Tokens ────────────────────────────────────────────

BG_SURFACE = "#F0F0F0"
BG_CARD = "#FFFFFF"
BG_SUBTLE = "#F6F7F9"
BG_HOVER = "#EAECEF"
BG_PRESSED = "#DFE3E8"

BORDER_COLOR = "#CBD0D8"
BORDER_HOVER = "#AEB6C2"
DIVIDER_COLOR = "#E4E7EC"

ACCENT = "#0078D7"
ACCENT_HOVER = "#106EBE"
ACCENT_PRESSED = "#005A9E"
ACCENT_SOFT = "#E8F2FC"
ACCENT_BORDER = "#A7CCF0"

ERROR = "#C42B1C"
ERROR_SOFT = "#FCEAE8"
WARNING = "#C87A00"
WARNING_SOFT = "#FFF4E5"
SUCCESS = "#107C10"
SUCCESS_SOFT = "#EAF6EA"

TEXT_PRIMARY = "#242424"
TEXT_BUTTON = "#404040"
TEXT_SECONDARY = "#6E6E6E"
TEXT_MUTED = "#8A8F98"
TEXT_DISABLED = "#A0A0A0"

RADIUS = 8
RADIUS_SM = 6
TITLEBAR_HEIGHT = 32
RESIZE_BORDER = 8

FONT_FAMILY = "Microsoft YaHei UI"
FONT_SIZE_PT = 9

_APP_ICON_CACHE: QIcon | None = None


def ui_font(size_pt: float = FONT_SIZE_PT, bold: bool = False) -> QFont:
    font = QFont(FONT_FAMILY)
    font.setPointSizeF(size_pt)
    font.setBold(bold)
    return font


def mono_font(size_pt: float = 8.8) -> QFont:
    for family in ("Cascadia Mono", "Consolas", "Microsoft YaHei UI"):
        font = QFont(family)
        font.setPointSizeF(size_pt)
        return font
    return ui_font(size_pt)


def resolve_icon_path() -> Path | None:
    """Locate assets/icon.ico in both source and PyInstaller frozen layouts."""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "assets" / "icon.ico")
        candidates.append(Path(sys.executable).resolve().parent / "assets" / "icon.ico")
    candidates.append(Path(__file__).resolve().parent.parent.parent / "assets" / "icon.ico")
    for p in candidates:
        if p.is_file():
            return p
    return None


def app_icon() -> QIcon:
    global _APP_ICON_CACHE
    if _APP_ICON_CACHE is None:
        p = resolve_icon_path()
        _APP_ICON_CACHE = QIcon(str(p)) if p is not None else QIcon()
    return _APP_ICON_CACHE


def build_light_palette() -> QPalette:
    """Return an explicit light QPalette so OS dark-mode / windows11 defaults never bleed in."""
    pal = QPalette()
    pal.setColor(QPalette.ColorRole.Window, QColor(BG_SURFACE))
    pal.setColor(QPalette.ColorRole.WindowText, QColor(TEXT_PRIMARY))
    pal.setColor(QPalette.ColorRole.Base, QColor(BG_CARD))
    pal.setColor(QPalette.ColorRole.AlternateBase, QColor(BG_SUBTLE))
    pal.setColor(QPalette.ColorRole.ToolTipBase, QColor(BG_CARD))
    pal.setColor(QPalette.ColorRole.ToolTipText, QColor(TEXT_PRIMARY))
    pal.setColor(QPalette.ColorRole.Text, QColor(TEXT_PRIMARY))
    pal.setColor(QPalette.ColorRole.Button, QColor(BG_CARD))
    pal.setColor(QPalette.ColorRole.ButtonText, QColor(TEXT_PRIMARY))
    pal.setColor(QPalette.ColorRole.Highlight, QColor(ACCENT))
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor("#FFFFFF"))
    pal.setColor(QPalette.ColorRole.PlaceholderText, QColor(TEXT_MUTED))
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, QColor(TEXT_DISABLED))
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, QColor(TEXT_DISABLED))
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, QColor(TEXT_DISABLED))
    return pal


class CompactToolTipStyle(QProxyStyle):
    """Remove Windows 11 style's oversized native QToolTip frame margin and make tooltips responsive."""

    def pixelMetric(self, metric, option=None, widget=None):
        if metric == QStyle.PixelMetric.PM_ToolTipLabelFrameWidth:
            return 0
        return super().pixelMetric(metric, option, widget)

    def styleHint(self, hint, option=None, widget=None, returnData=None):
        if hint == QStyle.StyleHint.SH_ToolTip_WakeUpDelay:
            return 250
        if hint == QStyle.StyleHint.SH_ToolTip_FallAsleepDelay:
            return 2500
        return super().styleHint(hint, option, widget, returnData)


def build_app_stylesheet() -> str:
    """Return global QSS matching the unified surface + white card visual system."""
    return f"""
    * {{
        font-family: "{FONT_FAMILY}";
        font-size: {FONT_SIZE_PT}pt;
        outline: none;
    }}
    QWidget {{
        color: {TEXT_PRIMARY};
    }}
    QLabel {{
        background-color: transparent;
    }}
    QToolTip {{
        background-color: {BG_CARD};
        color: {TEXT_PRIMARY};
        border: 1px solid {BORDER_COLOR};
        border-radius: 0px;
        padding: 3px 6px;
        margin: 0px;
        font-family: "{FONT_FAMILY}";
        font-size: 9pt;
        font-weight: 400;
        font-style: normal;
    }}
    QLineEdit {{
        background-color: {BG_CARD};
        color: {TEXT_PRIMARY};
        border: 1px solid {BORDER_COLOR};
        border-radius: {RADIUS}px;
        padding: 4px 9px;
        selection-background-color: {ACCENT};
        selection-color: #FFFFFF;
    }}
    QLineEdit:hover {{
        border-color: {BORDER_HOVER};
    }}
    QLineEdit:focus {{
        border-color: {ACCENT};
    }}
    QLineEdit:read-only {{
        background-color: {BG_SUBTLE};
        color: {TEXT_PRIMARY};
    }}
    QLineEdit:disabled {{
        background-color: #F4F5F7;
        color: {TEXT_DISABLED};
    }}
    QPlainTextEdit, QTextEdit {{
        background-color: {BG_CARD};
        color: {TEXT_PRIMARY};
        border: none;
        selection-background-color: {ACCENT};
        selection-color: #FFFFFF;
    }}
    QComboBox {{
        background-color: {BG_CARD};
        color: {TEXT_PRIMARY};
        border: 1px solid {BORDER_COLOR};
        border-radius: {RADIUS}px;
        padding: 3px 26px 3px 9px;
        min-height: 22px;
    }}
    QComboBox:hover {{
        border-color: {BORDER_HOVER};
    }}
    QComboBox:focus {{
        border-color: {ACCENT};
    }}
    QComboBox:disabled {{
        background-color: #F4F5F7;
        color: {TEXT_DISABLED};
    }}
    QComboBox::drop-down {{
        subcontrol-origin: padding;
        subcontrol-position: top right;
        width: 22px;
        border: none;
    }}
    QComboBox QAbstractItemView {{
        background-color: {BG_CARD};
        color: {TEXT_PRIMARY};
        border: 1px solid {BORDER_COLOR};
        border-radius: {RADIUS}px;
        padding: 4px;
        selection-background-color: {ACCENT_SOFT};
        selection-color: {ACCENT};
        outline: none;
    }}
    QComboBox QAbstractItemView::item {{
        min-height: 24px;
        padding: 2px 8px;
        border-radius: 5px;
    }}
    QSpinBox, QDoubleSpinBox {{
        background-color: {BG_CARD};
        color: {TEXT_PRIMARY};
        border: 1px solid {BORDER_COLOR};
        border-radius: {RADIUS}px;
        padding: 2px 6px;
        min-height: 22px;
    }}
    QSpinBox:hover, QDoubleSpinBox:hover {{
        border-color: {BORDER_HOVER};
    }}
    QSpinBox:focus, QDoubleSpinBox:focus {{
        border-color: {ACCENT};
    }}
    QMenu {{
        background-color: {BG_CARD};
        color: {TEXT_PRIMARY};
        border: 1px solid {BORDER_COLOR};
        border-radius: {RADIUS}px;
        padding: 4px;
    }}
    QMenu::item {{
        padding: 5px 14px 5px 12px;
        border-radius: 5px;
    }}
    QMenu::item:selected {{
        background-color: {ACCENT_SOFT};
        color: {ACCENT};
    }}
    QMenu::item:disabled {{
        color: {TEXT_DISABLED};
    }}
    QMenu::separator {{
        height: 1px;
        background: {DIVIDER_COLOR};
        margin: 4px 8px;
    }}
    QProgressBar {{
        background-color: #E6E9EE;
        border: none;
        border-radius: 3px;
        max-height: 6px;
        min-height: 6px;
        text-align: center;
    }}
    QProgressBar::chunk {{
        background-color: {ACCENT};
        border-radius: 3px;
    }}
    QScrollBar:vertical {{
        background: transparent;
        border: none;
        width: 6px;
        margin: 4px 1px 4px 1px;
    }}
    QScrollBar::handle:vertical {{
        background: #C6CBD3;
        border: none;
        border-radius: 2px;
        min-height: 18px;
    }}
    QScrollBar::handle:vertical:hover,
    QScrollBar::handle:vertical:pressed {{
        background: #ACB2BC;
    }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
        background: transparent;
        border: none;
        height: 0px;
    }}
    QScrollBar:horizontal {{
        background: transparent;
        border: none;
        height: 6px;
        margin: 1px 4px 1px 4px;
    }}
    QScrollBar::handle:horizontal {{
        background: #C6CBD3;
        border: none;
        border-radius: 2px;
        min-width: 18px;
    }}
    QScrollBar::handle:horizontal:hover,
    QScrollBar::handle:horizontal:pressed {{
        background: #ACB2BC;
    }}
    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
    QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
        background: transparent;
        border: none;
        width: 0px;
    }}
    QAbstractScrollArea::corner {{
        background: transparent;
        border: none;
    }}
    """


def draw_vector_icon(
    painter: QPainter,
    name: str,
    rect: QRectF,
    color: QColor,
    pen_width: float = 1.5,
) -> None:
    """Draw a crisp anti-aliased vector glyph centered inside *rect*."""
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    cx = rect.center().x()
    cy = rect.center().y()
    s = min(rect.width(), rect.height())
    r = s * 0.42

    pen = QPen(color, pen_width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)

    if name == "minimize":
        painter.drawLine(QPointF(cx - r * 0.9, cy + 0.5), QPointF(cx + r * 0.9, cy + 0.5))

    elif name == "maximize":
        box = QRectF(cx - r * 0.85, cy - r * 0.85, r * 1.7, r * 1.7)
        painter.drawRoundedRect(box, 1.5, 1.5)

    elif name == "restore":
        d = r * 1.35
        front = QRectF(cx - r * 0.85, cy - r * 0.45, d, d)
        painter.drawRoundedRect(front, 1.2, 1.2)
        path = QPainterPath()
        path.moveTo(front.left() + d * 0.28, front.top())
        path.lineTo(front.left() + d * 0.28, front.top() - d * 0.28)
        path.lineTo(front.right() + d * 0.28, front.top() - d * 0.28)
        path.lineTo(front.right() + d * 0.28, front.bottom() - d * 0.28)
        path.lineTo(front.right(), front.bottom() - d * 0.28)
        painter.drawPath(path)

    elif name == "close":
        d = r * 0.82
        painter.drawLine(QPointF(cx - d, cy - d), QPointF(cx + d, cy + d))
        painter.drawLine(QPointF(cx + d, cy - d), QPointF(cx - d, cy + d))

    elif name == "more":
        d = r * 0.95
        dy = r * 0.62
        painter.drawLine(QPointF(cx - d, cy - dy), QPointF(cx + d, cy - dy))
        painter.drawLine(QPointF(cx - d, cy), QPointF(cx + d, cy))
        painter.drawLine(QPointF(cx - d, cy + dy), QPointF(cx + d, cy + dy))

    elif name == "tray":
        # Downward arrow into tray bracket
        painter.drawLine(QPointF(cx, cy - r * 0.85), QPointF(cx, cy + r * 0.35))
        painter.drawLine(QPointF(cx - r * 0.48, cy - r * 0.08), QPointF(cx, cy + r * 0.40))
        painter.drawLine(QPointF(cx + r * 0.48, cy - r * 0.08), QPointF(cx, cy + r * 0.40))
        path = QPainterPath()
        path.moveTo(cx - r * 0.9, cy + r * 0.35)
        path.lineTo(cx - r * 0.9, cy + r * 0.82)
        path.lineTo(cx + r * 0.9, cy + r * 0.82)
        path.lineTo(cx + r * 0.9, cy + r * 0.35)
        painter.drawPath(path)

    elif name in ("log_on", "log_off"):
        box = QRectF(cx - r * 0.9, cy - r * 0.82, r * 1.8, r * 1.64)
        painter.drawRoundedRect(box, 2.0, 2.0)
        painter.drawLine(QPointF(box.left() + r * 0.35, cy - r * 0.28), QPointF(box.right() - r * 0.35, cy - r * 0.28))
        painter.drawLine(QPointF(box.left() + r * 0.35, cy + r * 0.12), QPointF(box.right() - r * 0.55, cy + r * 0.12))
        painter.drawLine(QPointF(box.left() + r * 0.35, cy + r * 0.48), QPointF(box.right() - r * 0.35, cy + r * 0.48))
        if name == "log_off":
            painter.drawLine(QPointF(box.left() - 1.0, box.bottom() + 0.5), QPointF(box.right() + 1.0, box.top() - 0.5))

    elif name in ("queue_on", "queue_off"):
        # Clean playlist / queue icon (3 lines + small play triangle on bottom-right)
        painter.drawLine(QPointF(cx - r * 0.85, cy - r * 0.58), QPointF(cx + r * 0.85, cy - r * 0.58))
        painter.drawLine(QPointF(cx - r * 0.85, cy - r * 0.05), QPointF(cx + r * 0.85, cy - r * 0.05))
        painter.drawLine(QPointF(cx - r * 0.85, cy + r * 0.48), QPointF(cx + r * 0.05, cy + r * 0.48))
        tri = QPainterPath()
        tri.moveTo(cx + r * 0.32, cy + r * 0.20)
        tri.lineTo(cx + r * 0.88, cy + r * 0.50)
        tri.lineTo(cx + r * 0.32, cy + r * 0.80)
        tri.closeSubpath()
        painter.fillPath(tri, color)
        if name == "queue_off":
            painter.drawLine(QPointF(cx - r * 0.95, cy + r * 0.85), QPointF(cx + r * 0.95, cy - r * 0.85))

    elif name == "settings_gear":
        # Clean minimalist gear (outer ring + 6 teeth + inner hole)
        inner = r * 0.36
        mid = r * 0.68
        outer = r * 0.98
        painter.drawEllipse(QPointF(cx, cy), inner, inner)
        painter.drawEllipse(QPointF(cx, cy), mid, mid)
        for i in range(6):
            ang = math.radians(i * 60)
            p1 = QPointF(cx + math.cos(ang) * mid, cy + math.sin(ang) * mid)
            p2 = QPointF(cx + math.cos(ang) * outer, cy + math.sin(ang) * outer)
            painter.drawLine(p1, p2)

    elif name == "refresh":
        arc_r = r * 0.88
        arc_rect = QRectF(cx - arc_r, cy - arc_r, arc_r * 2, arc_r * 2)
        painter.drawArc(arc_rect, 45 * 16, 285 * 16)
        # Arrowhead near 45 deg
        ang = math.radians(-45)
        tip = QPointF(cx + math.cos(ang) * arc_r, cy + math.sin(ang) * arc_r)
        painter.drawLine(tip, QPointF(tip.x() - r * 0.42, tip.y() - r * 0.05))
        painter.drawLine(tip, QPointF(tip.x() - r * 0.02, tip.y() - r * 0.44))

    elif name == "copy":
        w = r * 1.15
        h = r * 1.32
        back = QRectF(cx - r * 0.72, cy - r * 0.78, w, h)
        front = QRectF(cx - r * 0.28, cy - r * 0.34, w, h)
        painter.drawRoundedRect(front, 1.8, 1.8)
        path = QPainterPath()
        path.moveTo(back.left(), front.top() + h * 0.25)
        path.lineTo(back.left(), back.top())
        path.lineTo(back.right(), back.top())
        path.lineTo(back.right(), front.top())
        painter.drawPath(path)

    elif name == "edit":
        d = r * 0.85
        painter.drawLine(QPointF(cx - d * 0.8, cy + d * 0.8), QPointF(cx + d * 0.7, cy - d * 0.7))
        painter.drawLine(QPointF(cx + d * 0.35, cy - d * 0.95), QPointF(cx + d * 0.95, cy - d * 0.35))
        painter.drawLine(QPointF(cx - d * 0.9, cy + d * 0.9), QPointF(cx - d * 0.35, cy + d * 0.9))

    elif name == "play":
        play_tri = QPolygonF([
            QPointF(cx - r * 0.55, cy - r * 0.78),
            QPointF(cx + r * 0.85, cy),
            QPointF(cx - r * 0.55, cy + r * 0.78),
        ])
        painter.setBrush(QBrush(color))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawPolygon(play_tri)

    elif name == "record":
        painter.drawEllipse(QPointF(cx, cy), r * 0.88, r * 0.88)
        painter.setBrush(QBrush(color))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(QPointF(cx, cy), r * 0.46, r * 0.46)

    elif name == "stop":
        box = QRectF(cx - r * 0.65, cy - r * 0.65, r * 1.3, r * 1.3)
        painter.setBrush(QBrush(color))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(box, 2.0, 2.0)

    elif name == "pause":
        painter.setBrush(QBrush(color))
        painter.setPen(Qt.PenStyle.NoPen)
        bw = r * 0.42
        bh = r * 1.44
        gap = r * 0.24
        painter.drawRoundedRect(QRectF(cx - gap - bw, cy - bh / 2, bw, bh), 1.2, 1.2)
        painter.drawRoundedRect(QRectF(cx + gap, cy - bh / 2, bw, bh), 1.2, 1.2)

    elif name == "plus":
        d = r * 0.78
        painter.drawLine(QPointF(cx - d, cy), QPointF(cx + d, cy))
        painter.drawLine(QPointF(cx, cy - d), QPointF(cx, cy + d))

    elif name == "trash":
        painter.drawLine(QPointF(cx - r * 0.85, cy - r * 0.55), QPointF(cx + r * 0.85, cy - r * 0.55))
        painter.drawLine(QPointF(cx - r * 0.35, cy - r * 0.85), QPointF(cx + r * 0.35, cy - r * 0.85))
        body = QRectF(cx - r * 0.62, cy - r * 0.52, r * 1.24, r * 1.38)
        painter.drawRoundedRect(body, 1.5, 1.5)
        painter.drawLine(QPointF(cx - r * 0.22, cy - r * 0.18), QPointF(cx - r * 0.22, cy + r * 0.52))
        painter.drawLine(QPointF(cx + r * 0.22, cy - r * 0.18), QPointF(cx + r * 0.22, cy + r * 0.52))

    elif name == "folder":
        path = QPainterPath()
        path.moveTo(cx - r * 0.9, cy - r * 0.68)
        path.lineTo(cx - r * 0.22, cy - r * 0.68)
        path.lineTo(cx + r * 0.02, cy - r * 0.42)
        path.lineTo(cx + r * 0.9, cy - r * 0.42)
        path.lineTo(cx + r * 0.9, cy + r * 0.72)
        path.lineTo(cx - r * 0.9, cy + r * 0.72)
        path.closeSubpath()
        painter.drawPath(path)

    elif name == "search":
        cr = r * 0.62
        cc = QPointF(cx - r * 0.18, cy - r * 0.18)
        painter.drawEllipse(cc, cr, cr)
        painter.drawLine(QPointF(cc.x() + cr * 0.72, cc.y() + cr * 0.72), QPointF(cx + r * 0.88, cy + r * 0.88))

    elif name == "chevron_down":
        painter.drawLine(QPointF(cx - r * 0.55, cy - r * 0.2), QPointF(cx, cy + r * 0.35))
        painter.drawLine(QPointF(cx, cy + r * 0.35), QPointF(cx + r * 0.55, cy - r * 0.2))

    elif name == "chevron_right":
        painter.drawLine(QPointF(cx - r * 0.2, cy - r * 0.55), QPointF(cx + r * 0.35, cy))
        painter.drawLine(QPointF(cx + r * 0.35, cy), QPointF(cx - r * 0.2, cy + r * 0.55))

    elif name == "check":
        painter.drawLine(QPointF(cx - r * 0.68, cy + r * 0.05), QPointF(cx - r * 0.15, cy + r * 0.58))
        painter.drawLine(QPointF(cx - r * 0.15, cy + r * 0.58), QPointF(cx + r * 0.72, cy - r * 0.52))

    elif name == "err_badge":
        painter.drawEllipse(QPointF(cx, cy), r * 0.92, r * 0.92)
        d = r * 0.45
        painter.drawLine(QPointF(cx - d, cy - d), QPointF(cx + d, cy + d))
        painter.drawLine(QPointF(cx + d, cy - d), QPointF(cx - d, cy + d))

    elif name == "mini_mode":
        # Picture-in-Picture / mini floating window icon
        outer_rect = QRectF(cx - r * 0.92, cy - r * 0.78, r * 1.84, r * 1.56)
        painter.drawRoundedRect(outer_rect, 2.0, 2.0)
        pip_rect = QRectF(cx + r * 0.02, cy + r * 0.02, r * 0.66, r * 0.52)
        painter.setBrush(QBrush(color))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(pip_rect, 1.2, 1.2)

    elif name == "pin":
        # Minimalist thumbtack pin tilted 45 degrees
        d = r * 0.85
        painter.drawLine(QPointF(cx - d * 0.15, cy - d * 0.75), QPointF(cx + d * 0.75, cy + d * 0.15))
        painter.drawLine(QPointF(cx - d * 0.48, cy + d * 0.15), QPointF(cx + d * 0.38, cy - d * 0.35))
        painter.drawLine(QPointF(cx - d * 0.15, cy + d * 0.48), QPointF(cx + d * 0.35, cy - d * 0.38))
        painter.drawLine(QPointF(cx - d * 0.52, cy + d * 0.12), QPointF(cx - d * 0.12, cy + d * 0.52))
        painter.drawLine(QPointF(cx - d * 0.32, cy + d * 0.32), QPointF(cx - d * 0.85, cy + d * 0.85))

    elif name == "warn_badge":
        rt = r * 1.05
        warn_tri = QPolygonF([
            QPointF(cx, cy - rt * 0.92),
            QPointF(cx + rt * 0.86, cy + rt * 0.62),
            QPointF(cx - rt * 0.86, cy + rt * 0.62),
        ])
        painter.drawPolygon(warn_tri)
        painter.drawLine(QPointF(cx, cy - rt * 0.32), QPointF(cx, cy + rt * 0.14))
        painter.setBrush(QBrush(color))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(QPointF(cx, cy + rt * 0.38), pen_width * 0.65, pen_width * 0.65)

    elif name == "info_badge":
        painter.drawEllipse(QPointF(cx, cy), r * 0.92, r * 0.92)
        painter.drawLine(QPointF(cx, cy - r * 0.06), QPointF(cx, cy + r * 0.52))
        painter.setBrush(QBrush(color))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(QPointF(cx, cy - r * 0.45), pen_width * 0.68, pen_width * 0.68)

    elif name == "mic":
        cap = QRectF(cx - r * 0.34, cy - r * 0.85, r * 0.68, r * 1.05)
        painter.drawRoundedRect(cap, r * 0.34, r * 0.34)
        arc_r = r * 0.64
        painter.drawArc(QRectF(cx - arc_r, cy - r * 0.58, arc_r * 2, arc_r * 2), 195 * 16, 150 * 16)
        painter.drawLine(QPointF(cx, cy + r * 0.60), QPointF(cx, cy + r * 0.92))
        painter.drawLine(QPointF(cx - r * 0.35, cy + r * 0.92), QPointF(cx + r * 0.35, cy + r * 0.92))

    elif name == "player":
        frame = QRectF(cx - r * 0.95, cy - r * 0.72, r * 1.90, r * 1.44)
        painter.drawRoundedRect(frame, 2.2, 2.2)
        player_tri = QPolygonF([
            QPointF(cx - r * 0.28, cy - r * 0.38),
            QPointF(cx + r * 0.42, cy),
            QPointF(cx - r * 0.28, cy + r * 0.38),
        ])
        painter.setBrush(QBrush(color))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawPolygon(player_tri)

    painter.restore()


def make_vector_icon(
    name: str,
    size: int = 16,
    color: str = TEXT_BUTTON,
    pen_width: float = 1.45,
) -> QIcon:
    """Render a crisp HiDPI QIcon from draw_vector_icon."""
    scale = 2
    pm = QPixmap(size * scale, size * scale)
    pm.fill(Qt.GlobalColor.transparent)
    pm.setDevicePixelRatio(float(scale))
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    draw_vector_icon(p, name, QRectF(0.0, 0.0, float(size), float(size)), QColor(color), pen_width=pen_width)
    p.end()
    return QIcon(pm)


_ICON_PROVIDER: QFileIconProvider | None = None


def resolve_player_icon(player_path: str, icon_path: str = "", *, size: int = 32) -> QIcon:
    """Resolve a player icon from custom icon_path, executable native icon, or vector fallback."""
    global _ICON_PROVIDER
    if _ICON_PROVIDER is None:
        _ICON_PROVIDER = QFileIconProvider()

    custom = (icon_path or "").strip()
    if custom and os.path.exists(custom):
        ext = os.path.splitext(custom)[1].lower()
        if ext in (".exe", ".dll", ".lnk"):
            ic = _ICON_PROVIDER.icon(QFileInfo(custom))
        else:
            ic = QIcon(custom)
        if not ic.isNull():
            return ic

    resolved = (player_path or "").strip()
    if resolved and not os.path.exists(resolved):
        found = shutil.which(resolved)
        if found:
            resolved = found
    if resolved and os.path.exists(resolved):
        ic = _ICON_PROVIDER.icon(QFileInfo(resolved))
        if not ic.isNull():
            return ic

    return make_vector_icon("player", size=size, color=TEXT_BUTTON)


def wrap_url_lines(url: str, *, width: int = 56, max_lines: int = 5) -> str:
    """Wrap a long URL into multiple fixed-width lines and cap excessive height."""
    s = (url or "").strip()
    if not s or len(s) <= width:
        return s
    max_chars = width * max(1, max_lines)
    if len(s) > max_chars:
        tail_len = max(12, width // 2)
        head_len = max(1, max_chars - tail_len - 1)
        s = s[:head_len] + "…" + s[-tail_len:]
    return "\n".join(s[i : i + width] for i in range(0, len(s), width))


def format_tooltip_urls(text: str, *, width: int = 56, max_lines: int = 5) -> str:
    """Wrap any overly long URL lines inside a tooltip string (idempotent)."""
    if not text:
        return text
    out_lines: list[str] = []
    for line in text.splitlines():
        if len(line) > width and "://" in line:
            out_lines.append(wrap_url_lines(line, width=width, max_lines=max_lines))
        else:
            out_lines.append(line)
    return "\n".join(out_lines)
