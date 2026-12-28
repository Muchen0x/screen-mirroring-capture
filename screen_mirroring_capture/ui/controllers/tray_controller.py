"""TrayController: dynamic status-badged system tray icon, rich context menu, and notifications."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QAction, QActionGroup, QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from ...storage import (
    IPC_MODE_LABELS,
    IPC_MODES,
    _get_ipc_mode,
)
from ..theme import ACCENT, ERROR, SUCCESS, app_icon

if TYPE_CHECKING:
    from ..main_window import MainWindow


class TrayController:
    """Manages QSystemTrayIcon status badges, dynamic tooltip, context menu, and tray notifications."""

    _BADGE_COLORS: dict[str, str] = {
        "recording": ERROR,
        "unread": ACCENT,
        "running": SUCCESS,
    }
    _NOTIFY_COOLDOWN_SEC: float = 4.0

    def __init__(self, window: MainWindow) -> None:
        self._w = window
        self._icon_cache: dict[str, QIcon] = {}
        self._tray_hint_shown: bool = False
        self._unread_in_tray: bool = False
        self._last_capture_notify_ts: float = 0.0
        self._current_badge: str = "idle"

        self.tray = QSystemTrayIcon(app_icon(), window)
        self.tray.setToolTip("投屏捕获 · 未监听")
        self.tray.activated.connect(self.on_activated)
        self.tray.messageClicked.connect(self.bring_to_front)

        self.menu = QMenu()
        self.menu.aboutToShow.connect(self.refresh_menu)

        # 1. Status summary (non-clickable header)
        self._act_status = QAction("○ 未监听", self.menu)
        self._act_status.setEnabled(False)
        self.menu.addAction(self._act_status)
        self.menu.addSeparator()

        # 2. Window & view controls
        self.act_show = QAction("显示主窗口", self.menu)
        self.act_show.triggered.connect(self.toggle_window_visibility)
        self.menu.addAction(self.act_show)

        self._act_mini = QAction("切换到极简悬浮", self.menu)
        self._act_mini.triggered.connect(window.toggle_mini_mode)
        self.menu.addAction(self._act_mini)
        self.menu.addSeparator()

        # 3. Capture & playback controls
        self.act_toggle = QAction("开始监听", self.menu)
        self.act_toggle.triggered.connect(window._capture_ctrl.toggle_capture)
        self.menu.addAction(self.act_toggle)

        self._act_continuous = QAction("持续监听", self.menu)
        self._act_continuous.setCheckable(True)
        self._act_continuous.triggered.connect(
            lambda checked: window._set_continuous(bool(checked), show_toast=True)
        )
        self.menu.addAction(self._act_continuous)

        self._menu_autoplay = QMenu("自动播放", self.menu)
        self.menu.addMenu(self._menu_autoplay)

        self._menu_ipc = QMenu("mpv IPC", self.menu)
        self.menu.addMenu(self._menu_ipc)
        self.menu.addSeparator()

        # 4. Latest stream & recording shortcuts
        self._act_copy_url = QAction("复制最新链接", self.menu)
        self._act_copy_url.triggered.connect(
            lambda: window._copy_text(window._current_url, "链接已复制到剪贴板")
        )
        self.menu.addAction(self._act_copy_url)

        self._act_play_latest = QAction("播放最新链接", self.menu)
        self._act_play_latest.triggered.connect(self._play_latest)
        self.menu.addAction(self._act_play_latest)

        self._act_stop_rec = QAction("停止当前录制", self.menu)
        self._act_stop_rec.triggered.connect(lambda: window._player_bar_ctrl.stop_recording())
        self.menu.addAction(self._act_stop_rec)

        self._act_open_rec_dir = QAction("打开录制目录", self.menu)
        self._act_open_rec_dir.triggered.connect(window._open_recorded_folder)
        self.menu.addAction(self._act_open_rec_dir)
        self.menu.addSeparator()

        # 5. Diagnostics & quit
        self._act_diag = QAction("网络自检", self.menu)
        self._act_diag.triggered.connect(window._run_diagnostics_dialog)
        self.menu.addAction(self._act_diag)

        self.act_quit = QAction("退出", self.menu)
        self.act_quit.triggered.connect(window._force_quit)
        self.menu.addAction(self.act_quit)

        self.tray.setContextMenu(self.menu)
        self.tray.show()
        self.sync_status()

    # ── Status Icon & Tooltip ────────────────────────────────

    def _build_badged_icon(self, state: str) -> QIcon:
        cached = self._icon_cache.get(state)
        if cached is not None:
            return cached
        base = app_icon()
        color_hex = self._BADGE_COLORS.get(state)
        if not color_hex or base.isNull():
            self._icon_cache[state] = base
            return base
        size = 64
        pm = base.pixmap(size, size)
        if pm.isNull():
            pm = QPixmap(size, size)
            pm.fill(Qt.GlobalColor.transparent)
        else:
            pm = pm.scaled(
                size,
                size,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        canvas = QPixmap(size, size)
        canvas.fill(Qt.GlobalColor.transparent)
        p = QPainter(canvas)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.drawPixmap((size - pm.width()) // 2, (size - pm.height()) // 2, pm)
        # Draw status dot at bottom-right with crisp white halo
        r = 11.5
        cx = size - r - 3.0
        cy = size - r - 3.0
        p.setPen(QPen(QColor("#FFFFFF"), 3.2))
        p.setBrush(QColor(color_hex))
        p.drawEllipse(QRectF(cx - r, cy - r, r * 2.0, r * 2.0))
        p.end()
        icon = QIcon(canvas)
        self._icon_cache[state] = icon
        return icon

    def _compute_badge_state(self) -> str:
        w = self._w
        if w._recording:
            return "recording"
        if self._unread_in_tray:
            return "unread"
        if w._running:
            return "running"
        return "idle"

    def _build_tooltip(self) -> str:
        w = self._w
        if w._running:
            mode_txt = "持续监听" if w._continuous_event.is_set() else "监听中"
            ip_part = f" ({w._active_bind_ip})" if w._active_bind_ip else ""
            line1 = f"投屏捕获 · {mode_txt}{ip_part}"
        elif w._start_error:
            line1 = "投屏捕获 · 启动失败"
        else:
            line1 = "投屏捕获 · 未监听"

        parts: list[str] = []
        enabled = [p.upper() for p, on in w._proto_enabled.items() if on]
        if enabled:
            parts.append("/".join(enabled))
        if w._capture_count > 0:
            parts.append(f"已捕获 {w._capture_count} 条")
        if w._recording:
            active_n = max(1, w._recorder_service.active_count)
            parts.append(f"录制中 {active_n}")

        tip = f"{line1}\n{' · '.join(parts)}" if parts else line1
        # Windows NOTIFYICONDATA.szTip limit is 127 characters
        return tip[:120]

    def sync_status(self) -> None:
        """Refresh tray icon badge, tooltip, and primary toggle action text."""
        w = self._w
        badge = self._compute_badge_state()
        if badge != self._current_badge:
            self._current_badge = badge
            self.tray.setIcon(self._build_badged_icon(badge))
        self.tray.setToolTip(self._build_tooltip())
        self.act_toggle.setText("停止监听" if w._running else "开始监听")
        self._sync_show_action_text()

    # ── Menu Refresh & Actions ───────────────────────────────

    def _is_primary_window_visible(self) -> bool:
        w = self._w
        if w._mini_mode:
            return bool(w._mini_window is not None and w._mini_window.isVisible() and not w._mini_window.isMinimized())
        return bool(w.isVisible() and not w.isMinimized())

    def _sync_show_action_text(self) -> None:
        w = self._w
        if self._is_primary_window_visible():
            self.act_show.setText("隐藏到托盘")
        else:
            self.act_show.setText("显示悬浮窗" if w._mini_mode else "显示主窗口")

    def refresh_menu(self) -> None:
        """Rebuild dynamic checkmarks and submenus right before the tray menu opens."""
        w = self._w

        # Status summary header
        if w._running:
            ip_txt = f" · {w._active_bind_ip}" if w._active_bind_ip else ""
            rec_txt = " · 录制中" if w._recording else ""
            self._act_status.setText(f"● 监听中{ip_txt}{rec_txt}")
        else:
            rec_txt = " · 录制中" if w._recording else ""
            self._act_status.setText(f"○ 未监听{rec_txt}")

        self._sync_show_action_text()
        self._act_mini.setText("恢复标准窗口" if w._mini_mode else "切换到极简悬浮")
        self.act_toggle.setText("停止监听" if w._running else "开始监听")
        self._act_continuous.setChecked(w._continuous_event.is_set())

        # Auto-play submenu
        self._menu_autoplay.clear()
        cur_auto = w._effective_auto_play_player()
        ap_group = QActionGroup(self._menu_autoplay)
        ap_group.setExclusive(True)

        act_off = QAction("关闭", self._menu_autoplay)
        act_off.setCheckable(True)
        act_off.setChecked(not cur_auto)
        act_off.triggered.connect(lambda: w._set_auto_play_player(""))
        ap_group.addAction(act_off)
        self._menu_autoplay.addAction(act_off)

        players = w._config.get("players", {})
        if players:
            self._menu_autoplay.addSeparator()
            for name in players:
                act = QAction(str(name), self._menu_autoplay)
                act.setCheckable(True)
                act.setChecked(str(name) == cur_auto)
                act.triggered.connect(lambda _chk=False, n=str(name): w._set_auto_play_player(n))
                ap_group.addAction(act)
                self._menu_autoplay.addAction(act)

        # mpv IPC 3-state submenu
        self._menu_ipc.clear()
        cur_ipc = _get_ipc_mode(w._config)
        ipc_group = QActionGroup(self._menu_ipc)
        ipc_group.setExclusive(True)
        for mode in IPC_MODES:
            short = IPC_MODE_LABELS.get(mode, mode).replace("IPC:", "")
            act = QAction(short, self._menu_ipc)
            act.setCheckable(True)
            act.setChecked(mode == cur_ipc)
            act.triggered.connect(lambda _chk=False, m=mode: w._set_ipc_mode(m))
            ipc_group.addAction(act)
            self._menu_ipc.addAction(act)

        has_url = bool(w._current_url)
        self._act_copy_url.setEnabled(has_url)
        self._act_play_latest.setEnabled(has_url and bool(players))
        self._act_stop_rec.setVisible(bool(w._recording))

    def _play_latest(self) -> None:
        w = self._w
        if not w._current_url:
            return
        target = w._effective_auto_play_player()
        if not target:
            players = list(w._config.get("players", {}).keys())
            if not players:
                return
            target = str(players[0])
        w._player_bar_ctrl.on_player_btn_click(target)

    # ── Window Visibility & Notifications ────────────────────

    def on_activated(self, reason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.MiddleClick:
            self._w._capture_ctrl.toggle_capture()
            return
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            w = self._w
            if self._is_primary_window_visible():
                active_win = w._mini_window if w._mini_mode else w
                if active_win is not None and active_win.isActiveWindow():
                    self.hide_to_tray()
                    return
            self.bring_to_front()

    def toggle_window_visibility(self) -> None:
        if self._is_primary_window_visible():
            self.hide_to_tray()
        else:
            self.bring_to_front()

    def hide_to_tray(self) -> None:
        w = self._w
        if w._mini_mode and w._mini_window is not None and w._mini_window.isVisible():
            w._mini_window.hide()
        else:
            w._queue_restore_on_tray = w._queue_window.isVisible()
            if w._queue_window.isVisible():
                w._queue_window.hide()
            w._log_restore_on_tray = w._log_window.isVisible()
            if w._log_window.isVisible():
                w._log_window.hide()
            w.hide()
        if not self._tray_hint_shown:
            self._tray_hint_shown = True
            self.tray.showMessage(
                "投屏捕获",
                "已收进系统托盘，点击图标可随时恢复，中键可快速启停监听",
                app_icon(),
                2000,
            )
        self.sync_status()

    def bring_to_front(self) -> None:
        w = self._w
        self._unread_in_tray = False
        if w._mini_mode:
            mw = w._ensure_mini_window()
            if not mw.isVisible():
                mw.show()
            mw.reveal_from_edge()
            mw.raise_()
            mw.activateWindow()
            self.sync_status()
            return
        if not w.isVisible():
            w.show()
        if w.isMinimized():
            w.showNormal()
        w.raise_()
        w.activateWindow()
        if w._queue_restore_on_tray:
            w._queue_restore_on_tray = False
            w._dock_manager.show_popup_window("queue", activate=False)
        if w._log_restore_on_tray:
            w._log_restore_on_tray = False
            if bool(w._config.get("show_log_panel", False)):
                w._dock_manager.show_popup_window("log", activate=False)
        self.sync_status()

    def notify_url_captured(self, url: str) -> None:
        """Show a blue unread badge and throttled notification when a URL is captured while in tray."""
        if self._is_primary_window_visible():
            self.sync_status()
            return
        self._unread_in_tray = True
        self.sync_status()
        now = time.monotonic()
        if now - self._last_capture_notify_ts >= self._NOTIFY_COOLDOWN_SEC:
            self._last_capture_notify_ts = now
            short = url if len(url) <= 64 else url[:42] + "…" + url[-18:]
            self.tray.showMessage("捕获到新投屏链接", short, app_icon(), 2200)

    def cleanup(self) -> None:
        try:
            self.menu.close()
        except Exception:
            pass
        self.tray.hide()
