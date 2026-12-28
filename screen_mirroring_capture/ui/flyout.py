"""Compact rounded SettingsFlyout menu (☰ 更多) aligned with audio-splitter."""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QPoint, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..storage import default_videos_dir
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
        self.setCursor(Qt.CursorShape.PointingHandCursor if enabled else Qt.CursorShape.ArrowCursor)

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
        if event.button() == Qt.MouseButton.LeftButton and self.isEnabled():
            if self._toggle is not None:
                self._toggle.setChecked(not self._toggle.isChecked())
            self.clicked.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if self._hovered:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(BG_SUBTLE))
            p.drawRoundedRect(QRectF(2, 1, self.width() - 4, self.height() - 2), RADIUS_SM, RADIUS_SM)
        if self._chevron:
            col = QColor(TEXT_SECONDARY if self.isEnabled() else TEXT_DISABLED)
            draw_vector_icon(p, "chevron_right", QRectF(self.width() - 18, (self.height() - 10) / 2.0, 10, 10), col, 1.3)


class _FlyoutStepperRow(QWidget):
    """Compact label + (- value +) stepper row styled for SettingsFlyout."""

    valueChanged = Signal(int)

    def __init__(
        self,
        text: str,
        *,
        value: int = 1,
        minimum: int = 1,
        maximum: int = 6,
        tooltip: str = "",
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._min = int(minimum)
        self._max = int(maximum)
        self._value = max(self._min, min(self._max, int(value)))
        self.setFixedHeight(32)
        if tooltip:
            self.setToolTip(tooltip)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 0, 10, 0)
        lay.setSpacing(6)

        lbl = QLabel(text, self)
        lbl.setFont(ui_font(9.0))
        lbl.setStyleSheet(f"color: {TEXT_PRIMARY}; background: transparent;")
        lay.addWidget(lbl, 1)

        btn_style = (
            f"QPushButton {{"
            f"  background-color: {BG_SUBTLE};"
            f"  color: {TEXT_PRIMARY};"
            f"  border: 1px solid {BORDER_COLOR};"
            f"  border-radius: 4px;"
            f"  font-weight: bold;"
            f"  padding: 0;"
            f"}}"
            f"QPushButton:hover {{ border-color: {ACCENT}; color: {ACCENT}; }}"
            f"QPushButton:disabled {{ color: {TEXT_DISABLED}; border-color: {DIVIDER_COLOR}; }}"
        )

        self._btn_minus = QPushButton("−", self)
        self._btn_minus.setFixedSize(22, 22)
        self._btn_minus.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_minus.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._btn_minus.setStyleSheet(btn_style)
        self._btn_minus.clicked.connect(lambda: self.set_value(self._value - 1))
        lay.addWidget(self._btn_minus)

        self._lbl_value = QLabel(str(self._value), self)
        self._lbl_value.setFixedWidth(18)
        self._lbl_value.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._lbl_value.setFont(ui_font(9.0, bold=True))
        self._lbl_value.setStyleSheet(f"color: {TEXT_PRIMARY}; background: transparent;")
        lay.addWidget(self._lbl_value)

        self._btn_plus = QPushButton("+", self)
        self._btn_plus.setFixedSize(22, 22)
        self._btn_plus.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_plus.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._btn_plus.setStyleSheet(btn_style)
        self._btn_plus.clicked.connect(lambda: self.set_value(self._value + 1))
        lay.addWidget(self._btn_plus)

        self._sync_buttons()

    @property
    def value(self) -> int:
        return self._value

    def set_value(self, val: int) -> None:
        clamped = max(self._min, min(self._max, int(val)))
        if clamped == self._value:
            return
        self._value = clamped
        self._lbl_value.setText(str(clamped))
        self._sync_buttons()
        self.valueChanged.emit(clamped)

    def _sync_buttons(self) -> None:
        self._btn_minus.setEnabled(self._value > self._min)
        self._btn_plus.setEnabled(self._value < self._max)


class SettingsFlyout(QFrame):
    """Popup menu-style settings flyout anchored under the titlebar ☰ button."""

    closed = Signal()

    def __init__(self, callbacks: dict[str, Callable], state: dict, parent: QWidget | None = None):
        super().__init__(parent, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint | Qt.WindowType.NoDropShadowWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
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

        # 1. Recording & AirPlay audio
        val_fm = QFontMetrics(ui_font(8.5))
        save_dir = (state.get("save_dir") or "").strip() or default_videos_dir()
        display_dir = val_fm.elidedText(save_dir, Qt.TextElideMode.ElideMiddle, 144)
        r_dir = _FlyoutRow(
            "默认录制目录",
            value_text=display_dir,
            chevron=True,
            tooltip=f"当前录制保存目录：{save_dir}\n点击更改",
            parent=self,
        )
        r_dir.clicked.connect(lambda: self._run_and_close("browse_save_dir"))
        outer.addWidget(r_dir)

        raw_audio_dir = (state.get("audio_output") or "").strip()
        effective_audio_dir = raw_audio_dir or save_dir
        display_adir = val_fm.elidedText(effective_audio_dir, Qt.TextElideMode.ElideMiddle, 144)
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

        r_conc = _FlyoutStepperRow(
            "最大并发录制数",
            value=int(state.get("max_concurrent_recordings", 1) or 1),
            minimum=1,
            maximum=int(state.get("max_concurrent_limit", 6) or 6),
            tooltip="允许同时进行的视频录制任务数量（默认 1，调大后待录队列会自动并发启动）",
            parent=self,
        )
        r_conc.setObjectName("MaxConcurrentRow")
        r_conc.valueChanged.connect(
            lambda v: self._sync_value("max_concurrent_recordings", "set_max_concurrent", v)
        )
        self.max_concurrent_row = r_conc
        outer.addWidget(r_conc)

        add_sep()

        # 2. Playback & app switches
        r_kill = _FlyoutRow(
            "手动播放时杀旧进程",
            toggle=True,
            checked=bool(state.get("manual_kill_prev", False)),
            tooltip="开启后，手动点击播放器播放新流时会先关闭之前启动的播放器进程",
            parent=self,
        )
        r_kill.clicked.connect(lambda: self._sync_toggle("manual_kill_prev", "toggle_manual_kill", r_kill.is_checked))
        outer.addWidget(r_kill)

        r_show_log = _FlyoutRow(
            "显示日志面板",
            toggle=True,
            checked=bool(state.get("show_log_panel", False)),
            tooltip="关闭后将隐藏界面中所有日志相关组件（标题栏按钮、日志面板与独立窗口），不影响后台写入日志文件",
            parent=self,
        )
        r_show_log.setObjectName("ShowLogRow")
        r_show_log.clicked.connect(
            lambda: self._sync_toggle("show_log_panel", "toggle_show_log", r_show_log.is_checked)
        )
        self.show_log_row = r_show_log
        outer.addWidget(r_show_log)

        r_tray = _FlyoutRow(
            "关闭时最小化到托盘",
            toggle=True,
            checked=bool(state.get("minimize_to_tray", False)),
            tooltip="开启后点击标题栏 × 将隐藏到系统托盘并保持后台监听",
            parent=self,
        )
        r_tray.clicked.connect(lambda: self._sync_toggle("minimize_to_tray", "toggle_minimize_to_tray", r_tray.is_checked))
        outer.addWidget(r_tray)

        r_start_mini = _FlyoutRow(
            "以极简悬浮模式启动",
            toggle=True,
            checked=bool(state.get("start_in_mini_mode", False)),
            tooltip="开启后下次启动程序直接进入极简悬浮窗，不弹出主窗口",
            parent=self,
        )
        r_start_mini.setObjectName("StartInMiniModeRow")
        r_start_mini.clicked.connect(
            lambda: self._sync_toggle("start_in_mini_mode", "toggle_start_in_mini_mode", r_start_mini.is_checked)
        )
        self.start_in_mini_mode_row = r_start_mini
        outer.addWidget(r_start_mini)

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
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(QPen(QColor(BORDER_COLOR), 1.0))
        p.setBrush(QColor(BG_CARD))
        p.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0), RADIUS, RADIUS)
