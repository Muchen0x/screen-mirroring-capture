"""Compact rounded SettingsFlyout menu (☰ 更多) aligned with audio-splitter."""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QPoint, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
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
            self._lbl_val.setMaximumWidth(105)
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
        super().__init__(parent, Qt.Popup | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self._callbacks = callbacks
        self._state = state
        self._closed_emitted = False
        self.setFixedWidth(256)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)
        outer.setSpacing(2)

        def add_sep() -> None:
            line = QFrame(self)
            line.setFixedHeight(1)
            line.setStyleSheet(f"background-color: {DIVIDER_COLOR}; border: none;")
            outer.addWidget(line)

        # 1. Receiver settings
        dev_name = state.get("device_name", "screen-mirroring-capture")
        short_dev = dev_name if len(dev_name) <= 13 else dev_name[:12] + "…"
        r_dev = _FlyoutRow(
            "设备名称",
            value_text=short_dev,
            chevron=True,
            tooltip=f"当前投屏接收器名称：{dev_name}\n点击修改（手机投屏列表里显示的名字）",
            enabled=not state.get("running", False),
            parent=self,
        )
        r_dev.clicked.connect(lambda: self._run_and_close("edit_device_name"))
        outer.addWidget(r_dev)

        r_ports = _FlyoutRow(
            "协议端口与默认",
            chevron=True,
            tooltip="配置 DLNA / AirPlay / Cast 监听端口，或恢复默认设备设置",
            enabled=not state.get("running", False),
            parent=self,
        )
        r_ports.clicked.connect(lambda: self._run_and_close("edit_ports"))
        outer.addWidget(r_ports)

        add_sep()

        # 2. Playback policy
        auto_player = state.get("auto_play_player", "") or "未指定"
        r_auto_p = _FlyoutRow(
            "自动播放目标",
            value_text=auto_player,
            chevron=True,
            tooltip="选择开启「自动播放」后默认启动的播放器",
            parent=self,
        )
        r_auto_p.clicked.connect(lambda: self._open_auto_player_menu(r_auto_p))
        outer.addWidget(r_auto_p)

        r_policy = _FlyoutRow(
            "播放策略",
            chevron=True,
            tooltip="管理杀旧进程、全局直连、防抖秒数、自动去重与 mpv IPC 模式",
            parent=self,
        )
        r_policy.clicked.connect(lambda: self._open_policy_menu(r_policy))
        outer.addWidget(r_policy)

        add_sep()

        # 3. Recording & AirPlay audio
        save_dir = state.get("save_dir", "") or "默认"
        short_dir = save_dir.replace("\\", "/").rstrip("/").split("/")[-1] or save_dir
        r_dir = _FlyoutRow(
            "默认录制目录",
            value_text=short_dir,
            chevron=True,
            tooltip=f"当前录制保存目录：{save_dir or '未设置'}\n点击更改",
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

        audio_dir = state.get("audio_output", "") or "同录制目录"
        short_adir = audio_dir.replace("\\", "/").rstrip("/").split("/")[-1] or audio_dir
        r_adir = _FlyoutRow(
            "音频保存目录",
            value_text=short_adir,
            chevron=True,
            tooltip=f"AirPlay 音频输出目录：{audio_dir}\n未单独指定时默认使用录制目录",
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

    def _submenu_pos(self, anchor: QWidget, menu: QMenu) -> QPoint:
        menu_sz = menu.sizeHint()
        right_pos = anchor.mapToGlobal(QPoint(anchor.width(), 0))
        screen = QGuiApplication.screenAt(right_pos) or anchor.screen() or QGuiApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            if right_pos.x() + menu_sz.width() > avail.right() - 4:
                left_pos = anchor.mapToGlobal(QPoint(-menu_sz.width(), 0))
                return _clamp_to_screen(left_pos, menu_sz, anchor, available_rect=avail)
            return _clamp_to_screen(right_pos, menu_sz, anchor, available_rect=avail)
        return right_pos

    def _open_auto_player_menu(self, anchor: QWidget) -> None:
        menu = QMenu(self)
        players: list[str] = self._state.get("player_names", [])
        current = self._state.get("auto_play_player", "")
        if not players:
            act = menu.addAction("（暂无可用播放器）")
            act.setEnabled(False)
        else:
            for name in players:
                act = menu.addAction(name)
                act.setCheckable(True)
                act.setChecked(name == current)
                act.triggered.connect(lambda _=False, n=name: self._select_auto_player(n))
        menu.exec(self._submenu_pos(anchor, menu))

    def _select_auto_player(self, name: str) -> None:
        self._state["auto_play_player"] = name
        self._callbacks["set_auto_play_player"](name)
        self.close()

    def _open_policy_menu(self, anchor: QWidget) -> None:
        menu = QMenu(self)

        a_kill = menu.addAction("手动播放时杀旧进程")
        a_kill.setCheckable(True)
        a_kill.setChecked(bool(self._state.get("manual_kill_prev", False)))
        a_kill.triggered.connect(lambda checked: self._sync_toggle("manual_kill_prev", "toggle_manual_kill", checked))

        a_direct = menu.addAction("全局直连（跳过 .m3u 列表）")
        a_direct.setCheckable(True)
        a_direct.setChecked(bool(self._state.get("force_direct", False)))
        a_direct.triggered.connect(lambda checked: self._sync_toggle("force_direct", "toggle_force_direct", checked))

        a_dedupe = menu.addAction("队列自动去重")
        a_dedupe.setCheckable(True)
        a_dedupe.setChecked(bool(self._state.get("auto_dedupe", False)))
        a_dedupe.triggered.connect(lambda checked: self._sync_toggle("auto_dedupe", "toggle_auto_dedupe", checked))

        menu.addSeparator()

        ipc_mode = self._state.get("mpv_ipc_mode", "append-play")
        a_ipc_q = menu.addAction("mpv IPC：排队追加 (append-play)")
        a_ipc_q.setCheckable(True)
        a_ipc_q.setChecked(ipc_mode == "append-play")
        a_ipc_q.triggered.connect(lambda: self._sync_value("mpv_ipc_mode", "set_ipc_mode", "append-play"))

        a_ipc_r = menu.addAction("mpv IPC：立即替换 (replace)")
        a_ipc_r.setCheckable(True)
        a_ipc_r.setChecked(ipc_mode == "replace")
        a_ipc_r.triggered.connect(lambda: self._sync_value("mpv_ipc_mode", "set_ipc_mode", "replace"))

        menu.addSeparator()

        deb = self._state.get("manual_click_debounce", 2.0)
        a_deb = menu.addAction(f"手动点击防抖：{deb:.1f} 秒…")
        a_deb.triggered.connect(lambda: self._run_and_close("edit_debounce"))

        menu.exec(self._submenu_pos(anchor, menu))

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
