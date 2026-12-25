"""Compact rounded SettingsFlyout menu (☰ 更多) aligned with audio-splitter."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from PySide6.QtCore import QPoint, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from .controls import ToggleSwitch
from .theme import (
    ACCENT,
    BG_CARD,
    BG_SUBTLE,
    BORDER_COLOR,
    DIVIDER_COLOR,
    RADIUS,
    RADIUS_SM,
    TEXT_DISABLED,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    draw_vector_icon,
    ui_font,
)


def _clamp_to_screen(
    pos: QPoint,
    size: QSize,
    anchor: QWidget | None = None,
    *,
    margin: int = 4,
    available_rect: QRect | None = None,
) -> QPoint:
    """Clamp a popup/submenu top-left position into the target screen's availableGeometry."""
    avail = available_rect
    if avail is None:
        screen = QGuiApplication.screenAt(pos)
        if screen is None and anchor is not None:
            screen = anchor.screen()
        if screen is None:
            screen = QGuiApplication.primaryScreen()
        if screen is None:
            return pos
        avail = screen.availableGeometry()

    min_x = avail.left() + margin
    max_x = avail.right() - size.width() - margin + 1
    if max_x < min_x:
        x = avail.left()
    else:
        x = max(min_x, min(pos.x(), max_x))

    min_y = avail.top() + margin
    max_y = avail.bottom() - size.height() - margin + 1
    if max_y < min_y:
        y = avail.top()
    else:
        y = max(min_y, min(pos.y(), max_y))
    return QPoint(x, y)


class _FlyoutRow(QWidget):
    """Single interactive row inside SettingsFlyout."""

    clicked = Signal()

    def __init__(
        self,
        title: str,
        *,
        value_text: str = "",
        toggle: bool = False,
        checked: bool = False,
        chevron: bool = False,
        tooltip: str = "",
        enabled: bool = True,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._hovered = False
        self._toggle: ToggleSwitch | None = None
        self._chevron = chevron
        self.setFixedHeight(30)
        self.setToolTip(tooltip)
        self.setCursor(Qt.PointingHandCursor if enabled else Qt.ArrowCursor)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 0, 10, 0)
        lay.setSpacing(6)

        self._lbl_title = QLabel(title, self)
        self._lbl_title.setFont(ui_font(9.0))
        self._lbl_title.setStyleSheet(
            f"color: {TEXT_PRIMARY if enabled else TEXT_DISABLED}; background: transparent;"
        )
        lay.addWidget(self._lbl_title)
        lay.addStretch(1)

        self._lbl_val: QLabel | None = None
        if value_text:
            self._lbl_val = QLabel(value_text, self)
            self._lbl_val.setFont(ui_font(8.5))
            self._lbl_val.setStyleSheet(
                f"color: {TEXT_SECONDARY if enabled else TEXT_DISABLED}; background: transparent;"
            )
            self._lbl_val.setMaximumWidth(148)
            lay.addWidget(self._lbl_val)

        if toggle:
            self._toggle = ToggleSwitch(checked=checked, parent=self)
            self._toggle.setEnabled(enabled)
            self._toggle.clicked.connect(lambda _=False: self.clicked.emit())
            lay.addWidget(self._toggle)

        if chevron:
            lay.addSpacing(12)

        self.setEnabled(enabled)

    @property
    def is_checked(self) -> bool:
        return self._toggle.isChecked() if self._toggle is not None else False

    def set_checked(self, val: bool) -> None:
        if self._toggle is not None:
            self._toggle.setChecked(val)

    def enterEvent(self, event) -> None:
        if self.isEnabled():
            self._hovered = True
            self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self.isEnabled():
            if self._toggle is not None:
                self._toggle.setChecked(not self._toggle.isChecked())
            self.clicked.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        if self._hovered:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(BG_SUBTLE))
            p.drawRoundedRect(QRectF(2, 1, self.width() - 4, self.height() - 2), RADIUS_SM, RADIUS_SM)
        if self._chevron:
            col = QColor(TEXT_SECONDARY if self.isEnabled() else TEXT_DISABLED)
            draw_vector_icon(p, "chevron_right", QRectF(self.width() - 18, (self.height() - 10) / 2.0, 10, 10), col, 1.3)


class SettingsFlyout(QFrame):
    """Popup menu-style settings flyout anchored under the titlebar ☰ button."""

    closed = Signal()

    def __init__(self, callbacks: dict[str, Callable], state: dict, parent: QWidget | None = None):
        super().__init__(parent, Qt.Popup | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self._callbacks = callbacks
        self._state = state
        self._closed_emitted = False
        self.setFixedWidth(286)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)
        outer.setSpacing(2)

        def add_sep() -> None:
            line = QFrame(self)
            line.setFixedHeight(1)
            line.setStyleSheet(f"background-color: {DIVIDER_COLOR}; border: none;")
            outer.addWidget(line)

        # 1. Playback switches
        r_kill = _FlyoutRow(
            "手动播放时杀旧进程",
            toggle=True,
            checked=bool(state.get("manual_kill_prev", False)),
            tooltip="开启后，手动点击播放器播放新流时会先关闭之前启动的播放器进程",
            parent=self,
        )
        r_kill.clicked.connect(lambda: self._sync_toggle("manual_kill_prev", "toggle_manual_kill", r_kill.is_checked))
        outer.addWidget(r_kill)

        r_direct = _FlyoutRow(
            "全局直连",
            toggle=True,
            checked=bool(state.get("force_direct", False)),
            tooltip="开启后跳过 .m3u 播放列表，直接将单个视频链接传给播放器",
            parent=self,
        )
        r_direct.clicked.connect(lambda: self._sync_toggle("force_direct", "toggle_force_direct", r_direct.is_checked))
        outer.addWidget(r_direct)

        add_sep()

        # 2. Recording & AirPlay audio
        val_fm = QFontMetrics(ui_font(8.5))
        save_dir = (state.get("save_dir") or "").strip() or str(Path.home() / "Videos")
        display_dir = val_fm.elidedText(save_dir, Qt.ElideMiddle, 144)
        r_dir = _FlyoutRow(
            "默认录制目录",
            value_text=display_dir,
            chevron=True,
            tooltip=f"当前录制保存目录：{save_dir}\n点击更改",
            parent=self,
        )
        r_dir.clicked.connect(lambda: self._run_and_close("browse_save_dir"))
        outer.addWidget(r_dir)

        airplay_on = bool(state.get("airplay_enabled", True))
        r_audio = _FlyoutRow(
            "AirPlay 音频录制",
            toggle=True,
            checked=bool(state.get("audio_record", False)),
            tooltip=(
                "启动 AirPlay 捕获时同步录制无损 AAC 音频"
                if airplay_on
                else "需先启用 AirPlay 协议才可录制 AirPlay 音频"
            ),
            enabled=airplay_on and not state.get("running", False),
            parent=self,
        )
        r_audio.clicked.connect(lambda: self._sync_toggle("audio_record", "toggle_audio_record", r_audio.is_checked))
        outer.addWidget(r_audio)

        raw_audio_dir = (state.get("audio_output") or "").strip()
        effective_audio_dir = raw_audio_dir or save_dir
        display_adir = val_fm.elidedText(effective_audio_dir, Qt.ElideMiddle, 144)
        r_adir = _FlyoutRow(
            "音频保存目录",
            value_text=display_adir,
            chevron=True,
            tooltip=f"AirPlay 音频输出目录：{effective_audio_dir}\n点击更改",
            enabled=not state.get("running", False),
            parent=self,
        )
        r_adir.clicked.connect(lambda: self._run_and_close("browse_audio_dir"))
        outer.addWidget(r_adir)

        add_sep()

        # 4. App behavior
        r_verbose = _FlyoutRow(
            "详细日志 (Debug)",
            toggle=True,
            checked=bool(state.get("verbose", False)),
            tooltip="开启后输出调试级网络与播放器日志，便于排查问题",
            parent=self,
        )
        r_verbose.clicked.connect(lambda: self._sync_toggle("verbose", "toggle_verbose", r_verbose.is_checked))
        outer.addWidget(r_verbose)

        r_tray = _FlyoutRow(
            "关闭时最小化到托盘",
            toggle=True,
            checked=bool(state.get("minimize_to_tray", False)),
            tooltip="开启后点击标题栏 × 将隐藏到系统托盘并保持后台监听",
            parent=self,
        )
        r_tray.clicked.connect(lambda: self._sync_toggle("minimize_to_tray", "toggle_minimize_to_tray", r_tray.is_checked))
        outer.addWidget(r_tray)

        add_sep()

        # 5. Diagnostics & redacted export
        r_diag = _FlyoutRow(
            "运行网络自检",
            chevron=True,
            tooltip="检测 UDP 1900 / mDNS / 协议端口占用、VPN 虚拟网卡与 FFmpeg 环境",
            parent=self,
        )
        r_diag.clicked.connect(lambda: self._run_and_close("run_diagnostics"))
        outer.addWidget(r_diag)

        r_export = _FlyoutRow(
            "导出脱敏诊断包",
            chevron=True,
            tooltip="导出已抹除鉴权参数的自检报告、配置、历史与日志 (.zip)",
            parent=self,
        )
        r_export.clicked.connect(lambda: self._run_and_close("export_diagnostics"))
        outer.addWidget(r_export)

        r_restart = _FlyoutRow(
            "热重启监听",
            chevron=True,
            tooltip="切换网络或休眠唤醒后，重新绑定当前网卡并重启投屏监听",
            enabled=bool(state.get("running", False)),
            parent=self,
        )
        r_restart.clicked.connect(lambda: self._run_and_close("hot_restart"))
        outer.addWidget(r_restart)

        self.adjustSize()

    def _run_and_close(self, key: str) -> None:
        self.close()
        fn = self._callbacks.get(key)
        if fn:
            fn()

    def _sync_toggle(self, state_key: str, callback_key: str, value: bool) -> None:
        self._state[state_key] = bool(value)
        fn = self._callbacks.get(callback_key)
        if fn:
            fn(bool(value))

    def _sync_value(self, state_key: str, callback_key: str, value) -> None:
        self._state[state_key] = value
        fn = self._callbacks.get(callback_key)
        if fn:
            fn(value)

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        if not self._closed_emitted:
            self._closed_emitted = True
            self.closed.emit()
            self.deleteLater()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(QPen(QColor(BORDER_COLOR), 1.0))
        p.setBrush(QColor(BG_CARD))
        p.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0), RADIUS, RADIUS)
