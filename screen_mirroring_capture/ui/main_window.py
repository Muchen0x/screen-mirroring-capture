"""MainWindow: Media Stream Workbench UI for screen-mirroring-capture (PySide6)."""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QSize, Qt, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QLineEdit,
    QSizePolicy,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from .. import PROTOCOLS, capture
from ..log_system import LOG_DATE_FORMAT, LOG_FORMAT, configure_root_logging
from ..net import get_lan_ip  # noqa: F401 - exposed for test monkeypatching
from ..services import NetworkHealthMonitor, PlayerService, ProbeService, RecorderService
from ..single_instance import (
    EXIT_ALREADY_RUNNING,
    SingleInstance,
    find_window,
    force_foreground,
)
from ..storage import (
    _DEFAULT_PORTS,
    IPC_MODE_QUEUE,
    IPC_MODE_TOAST_LABELS,
    IPC_MODES,
    LOG_DIR,
    MAX_CONCURRENT_RECORDINGS_LIMIT,
    _archive_session_log,
    _cleanup_stale_files,
    _disable_crash_faulthandler,
    _enable_crash_faulthandler,
    _get_ipc_mode,
    _get_max_concurrent_recordings,
    _install_exception_hooks,
    _load_config,
    _load_history,
    _parse_port,
    _save_config,
    _uninstall_exception_hooks,
    default_videos_dir,
    flush_storage,
    suspend_crash_faulthandler,
)
from .controllers import CaptureController, DockManager, PlayerBarController, TrayController
from .controls import (
    CardFrame,
    IconButton,
    PlayerFlowArea,
    PlayerIconButton,
    ProtocolChip,
    RoundButton,
    SeamSplitter,
    StartButton,
    StreamInfoBar,
    ToastOverlay,
)
from .dialogs import (
    DiagnosticsDialog,
    _PlayerEditDialog,
    ask_yes_no,
    show_notice,
)
from .flyout import SettingsFlyout, _clamp_to_screen
from .frameless import FramelessWindow, GlobalInteractionFilter
from .log_panel import LogPanel, QtLogHandler
from .mini_window import MiniCaptureWindow
from .queue_window import (
    DockEdge,
    QueueWindow,
    get_win32_window_rect,
)
from .state import WorkbenchState
from .state import format_stream_summary as _format_stream_summary
from .stream_list import StreamListPanel
from .theme import (
    ACCENT,
    BG_SURFACE,
    RADIUS_SM,
    TEXT_PRIMARY,
    CompactToolTipStyle,
    build_app_stylesheet,
    build_light_palette,
    ui_font,
)

APP_TITLE = "投屏捕获"
log = logging.getLogger(__name__)


class _WorkerBridge(QObject):
    """Thread-safe signal bridge from background threads to the Qt UI thread."""

    urlCaptured = Signal(str)
    captureReady = Signal(str)
    captureFailed = Signal(str)
    captureStopped = Signal()
    streamInfoReady = Signal(str, dict, int)   # (url, info_dict, probe_seq)
    recordProgress = Signal(str, int)          # (status_text, pct 0..100 or -1)
    recordJobProgress = Signal(str, str, int)  # (output_path, status_text, pct 0..100 or -1)
    recordJobEvent = Signal(object)            # RecordJobEvent
    recordFinished = Signal(bool, str, str)    # (ok, message, output_path)
    recordQueueStarted = Signal(object)        # RecordTask
    mpvExited = Signal(int)                    # generation
    networkHealthEvent = Signal(object)        # NetworkChangeEvent
    activateRequested = Signal()


class MainWindow(FramelessWindow):
    """Stream-centric workbench UI combining audio-splitter visual craft with native capture workflows."""

    def __init__(self) -> None:
        super().__init__(APP_TITLE, show_min=True, show_max=True, resizable=True)
        self.resize(540, 460)
        self.setMinimumSize(0, 0)

        self._config: dict = _load_config()
        self._state = WorkbenchState(
            running=False,
            continuous=bool(self._config.get("continuous", False)),
            bind_ip=str(self._config.get("bind_ip", "") or ""),
            history_records=_load_history(),
        )
        self._closing = False
        self._quitting = False
        self._start_error = ""

        self._stop_event = threading.Event()
        self._continuous_event = threading.Event()
        if self._state.continuous:
            self._continuous_event.set()
        self._capture_thread: threading.Thread | None = None

        self._player_service = PlayerService(on_mpv_exited=lambda gen: self._bridge.mpvExited.emit(gen))
        self._dock_manager = DockManager(self)
        self._capture_ctrl = CaptureController(self)
        self._player_bar_ctrl = PlayerBarController(self)
        self._recorder_service = RecorderService(
            max_concurrent=_get_max_concurrent_recordings(self._config)
        )
        self._probe_service = ProbeService()
        self._net_monitor = NetworkHealthMonitor(
            on_event=lambda ev: self._bridge.networkHealthEvent.emit(ev),
        )

        self._next_queue_uid = 0
        self._stream_duration: float | None = None

        self._adapter_map: dict[str, str] = {}
        self._adapter_labels: list[str] = []
        self._active_bind_ip: str = ""
        self._active_protocols: dict[str, int] = {}
        self._device_name: str = self._config.get("device_name", "screen-mirroring-capture")

        self._proto_enabled: dict[str, bool] = {}
        self._proto_ports: dict[str, int] = {}
        saved_protos = self._config.get("protocols", {})
        for proto in PROTOCOLS:
            pc = saved_protos.get(proto, {})
            self._proto_enabled[proto] = bool(pc.get("enabled", True))
            self._proto_ports[proto] = _parse_port(pc.get("port", _DEFAULT_PORTS[proto])) or _DEFAULT_PORTS[proto]

        self._bottom_panel_kind: str = "log" if self._config.get("bottom_panel") == "log" else "queue"
        raw_q_loc = str(self._config.get("queue_panel_location", "") or "")
        raw_l_loc = str(self._config.get("log_panel_location", "") or "")
        default_q_loc = "bottom" if self._bottom_panel_kind == "queue" else "popup"
        default_l_loc = "bottom" if self._bottom_panel_kind == "log" else "popup"
        self._panel_locations: dict[str, str] = {
            "queue": raw_q_loc if raw_q_loc in ("bottom", "popup") else default_q_loc,
            "log": raw_l_loc if raw_l_loc in ("bottom", "popup") else default_l_loc,
        }
        self._bottom_visible = self._panel_locations.get(self._bottom_panel_kind) == "bottom"
        self._log_visible = self._bottom_panel_kind == "log" and self._bottom_visible
        self._saved_bottom_height = 150
        self._saved_log_height = 150
        self._saved_queue_visible = bool(self._config.get("queue_window_visible", False))
        raw_qb = self._config.get("queue_window_bounds")
        self._saved_queue_bounds = (
            QRect(int(raw_qb[0]), int(raw_qb[1]), int(raw_qb[2]), int(raw_qb[3]))
            if isinstance(raw_qb, (list, tuple)) and len(raw_qb) == 4
            else QRect()
        )
        raw_edge = str(self._config.get("queue_dock_edge", DockEdge.RIGHT.value))
        try:
            self._queue_dock_edge = DockEdge(raw_edge)
        except ValueError:
            self._queue_dock_edge = DockEdge.RIGHT
        self._queue_dock_offset = int(self._config.get("queue_dock_offset", 0) or 0)
        self._queue_dock_offset_phys: int | None = None
        self._queue_restore_on_tray = False
        self._queue_restore_on_minimize = False

        self._saved_log_visible = bool(self._config.get("log_window_visible", False))
        raw_lb = self._config.get("log_window_bounds")
        self._saved_log_bounds = (
            QRect(int(raw_lb[0]), int(raw_lb[1]), int(raw_lb[2]), int(raw_lb[3]))
            if isinstance(raw_lb, (list, tuple)) and len(raw_lb) == 4
            else QRect()
        )
        raw_ledge = str(self._config.get("log_dock_edge", DockEdge.RIGHT.value))
        try:
            self._log_dock_edge = DockEdge(raw_ledge)
        except ValueError:
            self._log_dock_edge = DockEdge.RIGHT
        self._log_dock_offset = int(self._config.get("log_dock_offset", 0) or 0)
        self._log_dock_offset_phys: int | None = None
        self._log_restore_on_tray = False
        self._log_restore_on_minimize = False
        self._mini_mode = False
        self._mini_window: MiniCaptureWindow | None = None
        self._mini_restore_queue = False
        self._mini_restore_log = False
        self._first_show_done = False

        self._flyout: SettingsFlyout | None = None
        self._last_flyout_close_ms = 0.0
        self._last_adapter_menu_close_ms = 0.0
        self._log_handler: QtLogHandler | None = None
        self._player_icon_cache: dict[tuple[str, str], QIcon] = {}
        self._drag_player_btn: PlayerIconButton | None = None
        self._drag_initial_order: list[str] = []

        self._bridge = _WorkerBridge(self)
        self._bridge.urlCaptured.connect(self._on_url_captured)
        self._bridge.captureReady.connect(self._capture_ctrl.on_capture_ready)
        self._bridge.captureFailed.connect(self._capture_ctrl.on_capture_failed)
        self._bridge.captureStopped.connect(self._capture_ctrl.on_capture_stopped)
        self._bridge.streamInfoReady.connect(self._on_stream_info_ready)
        self._bridge.recordProgress.connect(self._on_record_progress)
        self._bridge.recordJobProgress.connect(self._player_bar_ctrl.on_record_job_progress)
        self._bridge.recordJobEvent.connect(self._player_bar_ctrl.on_record_job_event)
        self._bridge.recordFinished.connect(self._on_record_finished)
        self._bridge.recordQueueStarted.connect(self._player_bar_ctrl.on_record_queue_started)
        self._bridge.mpvExited.connect(self._player_bar_ctrl.on_mpv_exited)
        self._bridge.networkHealthEvent.connect(self._capture_ctrl.on_network_health_event)
        self._bridge.activateRequested.connect(self._bring_to_front)

        self._refresh_adapters_data()
        self._build_titlebar_actions()
        self._build_body()
        self._setup_tray()
        self._setup_logging()

        self._toast = ToastOverlay(self)
        self._capture_ctrl.sync_receiver_header()
        self._refresh_player_buttons()
        self._capture_ctrl.refresh_stream_list()
        self._sync_hero_state()

    # ── Centralized WorkbenchState Backing Properties ────────

    @property
    def state(self) -> WorkbenchState:
        return self._state

    @property
    def _running(self) -> bool:
        return self._state.running

    @_running.setter
    def _running(self, value: bool) -> None:
        self._state.running = bool(value)

    @property
    def _current_url(self) -> str:
        return self._state.current_url

    @_current_url.setter
    def _current_url(self, value: str) -> None:
        self._state.current_url = value

    @property
    def _current_remark(self) -> str:
        return self._state.current_remark

    @_current_remark.setter
    def _current_remark(self, value: str) -> None:
        self._state.current_remark = value

    @property
    def _selected_uid(self) -> str:
        return self._state.current_uid

    @_selected_uid.setter
    def _selected_uid(self, value: str) -> None:
        self._state.current_uid = value

    @property
    def _bind_ip(self) -> str:
        return self._state.bind_ip

    @_bind_ip.setter
    def _bind_ip(self, value: str) -> None:
        self._state.bind_ip = value

    @property
    def _capture_count(self) -> int:
        return self._state.captured_count

    @_capture_count.setter
    def _capture_count(self, value: int) -> None:
        self._state.captured_count = int(value)

    @property
    def _playlist_urls(self) -> list[dict]:
        return self._state.playlist_urls

    @_playlist_urls.setter
    def _playlist_urls(self, value: list[dict]) -> None:
        self._state.playlist_urls = value

    @property
    def _history_records(self) -> list[dict]:
        return self._state.history_records

    @_history_records.setter
    def _history_records(self, value: list[dict]) -> None:
        self._state.history_records = value

    # ── UI Construction ──────────────────────────────────────

    def _build_titlebar_actions(self) -> None:
        self._btn_tray = IconButton("tray", size=30, icon_size=16, parent=self.title_bar)
        self._btn_tray.setToolTip("收进系统托盘（保持后台监听）")
        self._btn_tray.clicked.connect(self._hide_to_tray)
        self.title_bar.add_action_widget(self._btn_tray)

        self._btn_mini_mode = IconButton("mini_mode", size=30, icon_size=16, parent=self.title_bar)
        self._btn_mini_mode.setToolTip("切换到极简悬浮模式")
        self._btn_mini_mode.clicked.connect(self.enter_mini_mode)
        self.title_bar.add_action_widget(self._btn_mini_mode)

        self._btn_log_toggle = IconButton("log_off", size=30, icon_size=16, parent=self.title_bar)
        self._btn_log_toggle.setToolTip("收起底部日志面板")
        self._btn_log_toggle.clicked.connect(self._toggle_log_panel)
        self._btn_log_toggle.rightClicked.connect(lambda: self._dock_manager.on_panel_button_right_click("log"))
        self.title_bar.add_action_widget(self._btn_log_toggle)

        self._btn_queue_toggle = IconButton("queue_on", size=30, icon_size=16, parent=self.title_bar)
        self._btn_queue_toggle.setToolTip("显示播放队列窗口")
        self._btn_queue_toggle.clicked.connect(self._toggle_queue_window)
        self._btn_queue_toggle.rightClicked.connect(lambda: self._dock_manager.on_panel_button_right_click("queue"))
        self.title_bar.add_action_widget(self._btn_queue_toggle)

        self._btn_more = IconButton("more", size=30, icon_size=16, parent=self.title_bar)
        self._btn_more.setToolTip("更多设置")
        self._btn_more.clicked.connect(self._open_settings_flyout)
        self.title_bar.add_action_widget(self._btn_more)

    def _build_body(self) -> None:
        root = QVBoxLayout(self.body_widget)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._splitter = SeamSplitter(Qt.Orientation.Vertical, self.body_widget)
        self._splitter.splitterMoved.connect(self._dock_manager.on_splitter_moved)
        root.addWidget(self._splitter, 1)

        # Top workspace container
        top_pane = QWidget(self._splitter)
        top_pane.setObjectName("TopPane")
        top_pane.setStyleSheet(f"QWidget#TopPane {{ background-color: {BG_SURFACE}; }}")
        self._top_pane = top_pane
        top_lay = QVBoxLayout(top_pane)
        top_lay.setContentsMargins(5, 0, 5, 5)
        top_lay.setSpacing(6)

        # 1) Receiver Control Header (tailored for screen-casting receiver)
        self._receiver_card = self._build_receiver_header(top_pane)
        top_lay.addWidget(self._receiver_card)

        # 2) Hero Stream Workbench Card (compact single-column main window)
        self._hero_card = self._build_hero_card(top_pane)
        top_lay.addWidget(self._hero_card)
        top_lay.addStretch(1)

        self._splitter.addWidget(top_pane)
        self._splitter.setCollapsible(0, False)

        # 3) Independent PotPlayer-style magnetic-docking Queue & Log windows (both can open simultaneously)
        self._queue_window = QueueWindow("播放队列")
        self._queue_window.anchor_bounds_provider = lambda: (
            QRect(self.frameGeometry()) if (self.isVisible() and not self.isMinimized()) else QRect()
        )
        self._queue_window.anchor_physical_bounds_provider = lambda: (
            get_win32_window_rect(self) if (self.isVisible() and not self.isMinimized()) else QRect()
        )
        self._queue_window.userHidden.connect(lambda: self._dock_manager.on_popup_window_user_hidden("queue"))
        self._queue_window.boundsCommitted.connect(
            lambda r: self._dock_manager.on_popup_window_bounds_committed("queue", r)
        )
        self._queue_window.activated.connect(
            lambda: self._dock_manager.surface_main_behind_docked_window("queue")
        )

        self._popup_slot_lay = QVBoxLayout(self._queue_window.host_widget)
        self._popup_slot_lay.setContentsMargins(0, 0, 0, 0)
        self._popup_slot_lay.setSpacing(0)

        self._log_window = QueueWindow("日志")
        self._log_window.anchor_bounds_provider = lambda: (
            QRect(self.frameGeometry()) if (self.isVisible() and not self.isMinimized()) else QRect()
        )
        self._log_window.anchor_physical_bounds_provider = lambda: (
            get_win32_window_rect(self) if (self.isVisible() and not self.isMinimized()) else QRect()
        )
        self._log_window.userHidden.connect(lambda: self._dock_manager.on_popup_window_user_hidden("log"))
        self._log_window.boundsCommitted.connect(
            lambda r: self._dock_manager.on_popup_window_bounds_committed("log", r)
        )
        self._log_window.activated.connect(
            lambda: self._dock_manager.surface_main_behind_docked_window("log")
        )

        self._log_popup_slot_lay = QVBoxLayout(self._log_window.host_widget)
        self._log_popup_slot_lay.setContentsMargins(0, 0, 0, 0)
        self._log_popup_slot_lay.setSpacing(0)

        self._stream_list = StreamListPanel(self._queue_window.host_widget)
        self._stream_list.itemSelected.connect(self._capture_ctrl.on_list_item_selected)
        self._stream_list.playItem.connect(self._capture_ctrl.on_list_item_play)
        self._stream_list.playItemWithPlayer.connect(self._capture_ctrl.on_list_item_play_with_player)
        self._stream_list.copyItem.connect(lambda it: self._copy_text(it.get("url", ""), "已复制链接"))
        self._stream_list.recordItem.connect(self._capture_ctrl.on_list_item_record)
        self._stream_list.openRecordedItem.connect(self._player_bar_ctrl.open_recorded_item)
        self._stream_list.remarkItem.connect(self._capture_ctrl.on_list_item_remark)
        self._stream_list.addToQueue.connect(self._capture_ctrl.on_history_add_to_queue)
        self._stream_list.deleteItem.connect(self._on_list_item_delete)
        self._stream_list.dedupeQueueRequested.connect(self._capture_ctrl.dedupe_queue)
        self._stream_list.toggleAutoDedupeRequested.connect(self._toggle_auto_dedupe)
        self._stream_list.toggleIpcModeRequested.connect(self._toggle_ipc_mode)
        self._stream_list.clearRequested.connect(self._clear_list)
        self._stream_list.clearRecordedRequested.connect(self._capture_ctrl.clear_recorded_history)
        self._stream_list.cancelPendingRequested.connect(self._player_bar_ctrl.cancel_pending_recording)
        self._stream_list.pauseActiveJobRequested.connect(
            lambda out: self._player_bar_ctrl.toggle_pause_recording(out)
        )
        self._stream_list.stopActiveJobRequested.connect(
            lambda out: self._player_bar_ctrl.stop_recording(out)
        )

        # Alias recording status/progress strip hosted inside the "录制" tab
        self._rec_strip = self._stream_list.rec_strip
        self._lbl_rec_name = self._stream_list.lbl_rec_name
        self._lbl_rec_info = self._stream_list.lbl_rec_info
        self._btn_open_rec_dir = self._stream_list.btn_open_rec_dir
        self._btn_pause_rec = self._stream_list.btn_pause_rec
        self._btn_stop_rec = self._stream_list.btn_stop_rec
        self._rec_progress = self._stream_list.rec_progress
        self._btn_open_rec_dir.clicked.connect(self._open_recorded_folder)
        self._btn_pause_rec.clicked.connect(self._player_bar_ctrl.toggle_pause_recording)
        self._btn_stop_rec.clicked.connect(self._player_bar_ctrl.stop_recording)

        # 4) Bottom collapsible slot (hosts either LogPanel or StreamListPanel)
        self._bottom_slot = QWidget(self._splitter)
        self._bottom_slot.setObjectName("BottomSlot")
        self._bottom_slot.setStyleSheet(f"QWidget#BottomSlot {{ background-color: {BG_SURFACE}; }}")
        self._bottom_slot_lay = QVBoxLayout(self._bottom_slot)
        self._bottom_slot_lay.setContentsMargins(0, 0, 0, 0)
        self._bottom_slot_lay.setSpacing(0)

        self._log_panel = LogPanel(self._bottom_slot)
        self._log_panel.clearRequested.connect(self._on_clear_log_requested)
        self._log_panel.verboseToggled.connect(self._toggle_verbose)
        self._log_panel.deleteHistorySessionRequested.connect(self._on_delete_history_log_session)
        self._splitter.addWidget(self._bottom_slot)
        self._splitter.setStretchFactor(0, 3)
        self._splitter.setStretchFactor(1, 1)
        self._splitter.setSizes([280, self._saved_bottom_height])

        self._dock_manager.mount_panels_to_slots()
        self._dock_manager.sync_panel_buttons()

    def _build_receiver_header(self, parent: QWidget) -> QWidget:
        card = CardFrame(parent)
        lay = QHBoxLayout(card)
        lay.setContentsMargins(12, 9, 12, 9)
        lay.setSpacing(12)

        # Left: clean 3-row hierarchy (device name / adapter / protocols + continuous)
        info_col = QVBoxLayout()
        info_col.setContentsMargins(0, 0, 0, 0)
        info_col.setSpacing(5)

        # Row 1: borderless bold device name
        row1 = QHBoxLayout()
        row1.setContentsMargins(0, 0, 0, 0)
        row1.setSpacing(6)

        self._btn_dev_name = RoundButton(self._device_name, variant="subtle", height=24, parent=card)
        self._btn_dev_name.setToolTip("当前伪装设备名（点击修改）")
        self._btn_dev_name.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self._btn_dev_name.setMinimumWidth(80)
        self._btn_dev_name.setMaximumWidth(260)
        self._btn_dev_name.setStyleSheet(
            f"QPushButton {{ background-color: transparent; color: {TEXT_PRIMARY}; "
            f"border: 1px solid transparent; border-radius: {RADIUS_SM}px; padding: 0 5px; "
            f"font-size: 9.8pt; font-weight: bold; text-align: left; }}"
            f"QPushButton:hover {{ background-color: #F1F5FA; color: {ACCENT}; }}"
            f"QPushButton:pressed {{ background-color: #E6EFFA; color: {ACCENT}; }}"
            f"QPushButton:disabled {{ background-color: transparent; color: #8A8F98; }}"
        )
        self._btn_dev_name.clicked.connect(self._capture_ctrl.edit_device_name)
        row1.addWidget(self._btn_dev_name)
        row1.addStretch(1)
        info_col.addLayout(row1)

        # Row 2: adapter selector on its own row
        row2 = QHBoxLayout()
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(6)

        self._btn_adapter = RoundButton("自动检测 ▾", variant="outline", height=24, parent=card)
        self._btn_adapter.setToolTip("点击切换监听网卡或刷新网络适配器")
        self._btn_adapter.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._btn_adapter.setStyleSheet(
            f"QPushButton {{ background-color: #F6F7F9; color: {TEXT_PRIMARY}; "
            f"border: 1px solid #E2E6ED; border-radius: {RADIUS_SM}px; padding: 0 8px; font-size: 8.2pt; }}"
            f"QPushButton:hover {{ background-color: #EEF3F9; border-color: #C5D4E6; color: {TEXT_PRIMARY}; }}"
            f"QPushButton:disabled {{ background-color: #F4F5F7; border-color: #E5E9F0; color: #6E7681; }}"
        )
        self._btn_adapter.clicked.connect(self._capture_ctrl.open_adapter_menu)
        row2.addWidget(self._btn_adapter)
        row2.addStretch(1)
        info_col.addLayout(row2)

        # Row 3: protocol segmented tray + continuous tray chip
        row3 = QHBoxLayout()
        row3.setContentsMargins(0, 0, 0, 0)
        row3.setSpacing(6)

        proto_tray = QWidget(card)
        proto_tray.setObjectName("ProtocolTray")
        proto_tray.setFixedHeight(24)
        proto_tray.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        proto_tray.setStyleSheet(
            f"QWidget#ProtocolTray {{ background-color: #F2F4F7; border: 1px solid #E2E6ED; border-radius: {RADIUS_SM}px; }}"
        )
        tray_lay = QHBoxLayout(proto_tray)
        tray_lay.setContentsMargins(2, 1, 2, 1)
        tray_lay.setSpacing(2)

        self._proto_chips: dict[str, ProtocolChip] = {}
        labels = {"dlna": "DLNA", "airplay": "AirPlay", "cast": "Cast"}
        for proto in PROTOCOLS:
            chip = ProtocolChip(labels[proto], self._proto_ports[proto], active=self._proto_enabled[proto], parent=proto_tray)
            chip.clicked.connect(lambda _=False, p=proto: self._capture_ctrl.toggle_protocol(p))
            chip.rightClicked.connect(lambda _pos, p=proto: self._capture_ctrl.edit_single_port(p))
            tray_lay.addWidget(chip)
            self._proto_chips[proto] = chip
        row3.addWidget(proto_tray)
        row3.addStretch(1)

        info_col.addLayout(row3)
        lay.addLayout(info_col, 1)

        # Right: icon-only circular recessed-tray Start/Stop button
        self._start_btn = StartButton(
            width=54,
            height=54,
            label_mode=True,
            continuous=bool(self._config.get("continuous", False)),
            parent=card,
        )
        self._start_btn.clicked.connect(self._capture_ctrl.toggle_capture)
        self._start_btn.rightClicked.connect(lambda _pos: self._capture_ctrl.toggle_continuous_mode())
        self._capture_ctrl.sync_start_btn_tooltip()
        lay.addWidget(self._start_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        return card

    def _build_hero_card(self, parent: QWidget) -> CardFrame:
        card = CardFrame(parent)
        v = QVBoxLayout(card)
        v.setContentsMargins(12, 10, 12, 10)
        v.setSpacing(8)

        # Row 1: URL display + copy button
        row_url = QHBoxLayout()
        row_url.setSpacing(6)
        self._url_edit = QLineEdit(card)
        self._url_edit.setReadOnly(True)
        self._url_edit.setPlaceholderText("等待设备投屏，捕获后自动填入视频流链接…")
        self._url_edit.setFixedHeight(30)
        row_url.addWidget(self._url_edit, 1)

        self._btn_copy = IconButton("copy", size=30, icon_size=14, parent=card)
        self._btn_copy.setToolTip("复制当前链接")
        self._btn_copy.clicked.connect(lambda: self._copy_text(self._current_url, "链接已复制到剪贴板"))
        row_url.addWidget(self._btn_copy)
        v.addLayout(row_url)

        # Row 2: Stream metadata pill (hidden when no URL; single-line when wide, wraps when narrow)
        self._meta_row_widget = QWidget(card)
        self._meta_row_widget.setObjectName("MetaRow")
        self._meta_row_widget.setStyleSheet("QWidget#MetaRow { background: transparent; }")
        meta_lay = QHBoxLayout(self._meta_row_widget)
        meta_lay.setContentsMargins(0, 0, 0, 0)
        meta_lay.setSpacing(0)

        self._lbl_stream_info = StreamInfoBar(self._meta_row_widget)
        self._lbl_stream_info.setFont(ui_font(8.3))
        self._lbl_stream_info.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._lbl_stream_info.recordClicked.connect(self._player_bar_ctrl.on_record_click)
        self._lbl_stream_info.setVisible(False)
        meta_lay.addWidget(self._lbl_stream_info, 1)

        v.addWidget(self._meta_row_widget)

        # Row 3: Full-width flowing player icons + '+' button (max 2 visible rows)
        self._players_area = PlayerFlowArea(
            max_rows=2,
            row_height=34,
            h_spacing=5,
            v_spacing=5,
            parent=card,
        )
        self._players_area.heightChanged.connect(lambda _h: self._dock_manager.sync_splitter_top_floor(enforce_sizes=True))
        self._players_layout = self._players_area.flow_layout
        v.addWidget(self._players_area)

        return card

    # ── Independent Popup & Swappable Bottom Slot (Log / Queue) ─

    @property
    def _popup_panel_kind(self) -> str:
        return self._dock_manager.popup_panel_kind

    @property
    def is_queue_window_visible(self) -> bool:
        return self._dock_manager.is_queue_window_visible

    def _toggle_queue_window(self) -> None:
        return self._dock_manager.toggle_queue_window()

    def _sync_docked_queue_window(self) -> None:
        return self._dock_manager.sync_docked_queue_window()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._first_show_done:
            self._first_show_done = True
            log_ui_on = bool(self._config.get("show_log_panel", False))
            if not self.isMinimized():
                if self._saved_queue_visible and self._dock_manager.panel_location("queue") == "popup":
                    self._dock_manager.show_popup_window("queue", activate=False)
                if log_ui_on and self._saved_log_visible and self._dock_manager.panel_location("log") == "popup":
                    self._dock_manager.show_popup_window("log", activate=False)
            if not self._bottom_visible:
                self._bottom_slot.hide()
            elif not log_ui_on and self._bottom_panel_kind == "log":
                self._dock_manager.collapse_bottom_slot(record_height=False)
            self._dock_manager.sync_queue_button_state()
        self._dock_manager.sync_splitter_top_floor(enforce_sizes=True)

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        self._sync_docked_queue_window()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._dock_manager.sync_splitter_top_floor(enforce_sizes=True)
        self._sync_docked_queue_window()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        et = event.type()
        if et == QEvent.Type.ActivationChange and self.isActiveWindow():
            self._dock_manager.surface_docked_queue_window()
        elif et == QEvent.Type.WindowStateChange:
            if self.isMinimized():
                self._queue_restore_on_minimize = self._queue_window.isVisible()
                if self._queue_window.isVisible():
                    self._queue_window.hide()
                self._log_restore_on_minimize = self._log_window.isVisible()
                if self._log_window.isVisible():
                    self._log_window.hide()
            else:
                if self._queue_restore_on_minimize:
                    self._queue_restore_on_minimize = False
                    self._dock_manager.show_popup_window("queue", activate=False)
                if self._log_restore_on_minimize:
                    self._log_restore_on_minimize = False
                    if bool(self._config.get("show_log_panel", False)):
                        self._dock_manager.show_popup_window("log", activate=False)

    # ── System Tray & Single Instance ────────────────────────

    def _setup_tray(self) -> None:
        self._tray_ctrl = TrayController(self)
        self._tray = self._tray_ctrl.tray
        self._tray_act_show = self._tray_ctrl.act_show
        self._tray_act_toggle = self._tray_ctrl.act_toggle
        self._tray_act_quit = self._tray_ctrl.act_quit

    def _on_tray_activated(self, reason) -> None:
        self._tray_ctrl.on_activated(reason)

    def _hide_to_tray(self) -> None:
        self._tray_ctrl.hide_to_tray()

    def _bring_to_front(self) -> None:
        self._tray_ctrl.bring_to_front()

    # ── Mini Floating Mode ───────────────────────────────────

    def _ensure_mini_window(self) -> MiniCaptureWindow:
        if self._mini_window is None:
            mw = MiniCaptureWindow(
                continuous=self._continuous_event.is_set(),
            )
            mw.toggleCaptureRequested.connect(self._capture_ctrl.toggle_capture)
            mw.toggleContinuousRequested.connect(self._capture_ctrl.toggle_continuous_mode)
            mw.playRequested.connect(self._on_mini_play_requested)
            mw.playerSelected.connect(self._on_mini_player_selected)
            mw.autoPlayToggleRequested.connect(self._on_mini_auto_play_toggle)
            mw.copyRequested.connect(lambda: self._copy_text(self._current_url, "链接已复制到剪贴板"))
            mw.restoreRequested.connect(self.exit_mini_mode)
            mw.exitRequested.connect(self._force_quit)
            mw.positionCommitted.connect(self._on_mini_pos_committed)
            mw.itemSelected.connect(lambda tab, it: self._capture_ctrl.on_list_item_selected(it, tab != "queue"))
            mw.itemPlayRequested.connect(lambda _tab, it: self._capture_ctrl.on_list_item_play(it))
            mw.itemCopyRequested.connect(lambda u: self._copy_text(u, "链接已复制到剪贴板"))
            mw.itemRemoveRequested.connect(lambda tab, it: self._capture_ctrl.on_list_item_delete(it, tab != "queue"))
            mw.toggleIpcModeRequested.connect(self._toggle_ipc_mode)
            mw.dedupeQueueRequested.connect(self._capture_ctrl.dedupe_queue)
            mw.toggleAutoDedupeRequested.connect(self._toggle_auto_dedupe)
            mw.clearListRequested.connect(self._clear_list)
            self._mini_window = mw
        return self._mini_window

    def _sync_mini_window(self) -> None:
        mw = self._mini_window
        if mw is None:
            return
        mode = getattr(self._start_btn, "_mode", "running" if self._running else "idle")
        cont = self._continuous_event.is_set()
        enabled_protos = [p.upper() for p in PROTOCOLS if self._proto_enabled.get(p, False)]
        ip_txt = self._active_bind_ip or self._bind_ip or "自动检测"
        mode_desc = "持续捕获" if cont else "单次捕获"
        action = "停止投屏监听" if self._running else "开始投屏监听"
        tip = f"{action}（{mode_desc}）\n设备：{self._device_name} · {ip_txt}\n协议：{', '.join(enabled_protos) or '无'}\n右键切换单次/持续"
        mw.sync_capture_state(mode=mode, continuous=cont, tooltip=tip)
        has_url = bool(self._current_url)
        can_play = has_url or bool(self._playlist_urls)
        cached_info = self._stream_info_cache.get(self._current_url) if has_url else None
        stream_info_text = _format_stream_summary(cached_info) if cached_info else ("探测流信息…" if has_url else "")
        mw.sync_url_state(url=self._current_url, stream_info_text=stream_info_text)
        players_cfg = self._config.get("players", {})
        player_items = [
            (name, self._player_bar_ctrl.resolve_player_icon(entry))
            for name, entry in players_cfg.items()
        ]
        mw.sync_action_state(
            has_url=has_url,
            can_play=can_play,
            player_items=player_items,
            selected_player=str(self._config.get("mini_selected_player", "") or ""),
            auto_play_player=self._effective_auto_play_player(),
        )
        mw.sync_list_data(
            queue_items=self._playlist_urls,
            history_items=self._history_records,
            selected_url=self._current_url,
            selected_uid=self._selected_uid,
            ipc_mode=_get_ipc_mode(self._config),
            auto_dedupe=bool(self._config.get("auto_dedupe", False)),
        )

    def _on_mini_play_requested(self, player_name: str) -> None:
        target = player_name or self._effective_auto_play_player()
        if not target:
            players = list(self._config.get("players", {}).keys())
            target = players[0] if players else ""
        if target:
            self._player_bar_ctrl.on_player_btn_click(target)

    def _on_mini_player_selected(self, player_name: str) -> None:
        self._set_cfg("mini_selected_player", player_name)
        self._sync_mini_window()

    def _on_mini_auto_play_toggle(self, player_name: str) -> None:
        cur = self._effective_auto_play_player()
        self._set_auto_play_player("" if cur == player_name else player_name)

    def _on_mini_pos_committed(self, pos: QPoint) -> None:
        self._set_cfg("mini_window_pos", [int(pos.x()), int(pos.y())])

    def _resolve_mini_initial_pos(self, mw: MiniCaptureWindow) -> QPoint:
        raw = self._config.get("mini_window_pos")
        if isinstance(raw, (list, tuple)) and len(raw) == 2:
            try:
                pt = QPoint(int(raw[0]), int(raw[1]))
                for scr in QApplication.screens():
                    if scr.availableGeometry().contains(pt + QPoint(40, 40)):
                        return pt
            except (TypeError, ValueError):
                pass
        if self.isVisible():
            g = self.frameGeometry()
            return QPoint(g.x() + max(0, (g.width() - mw.width()) // 2), g.y())
        scr = QApplication.primaryScreen()
        if scr is not None:
            ag = scr.availableGeometry()
            return QPoint(ag.right() - mw.width() - 28, ag.top() + 48)
        return QPoint(120, 120)

    def enter_mini_mode(self) -> None:
        mw = self._ensure_mini_window()
        if not self._mini_mode:
            self._mini_restore_queue = self._queue_window.isVisible()
            self._mini_restore_log = self._log_window.isVisible()
            pos = self._resolve_mini_initial_pos(mw)
            if self._queue_window.isVisible():
                self._queue_window.hide()
            if self._log_window.isVisible():
                self._log_window.hide()
            self.hide()
            self._mini_mode = True
            self._set_cfg("minimal_mode", True)
            mw.move(pos)
        self._sync_mini_window()
        mw.show()
        mw.reveal_from_edge()
        mw.raise_()
        mw.activateWindow()
        self._tray_ctrl.sync_status()

    def exit_mini_mode(self) -> None:
        self._mini_mode = False
        self._set_cfg("minimal_mode", False)
        if self._mini_window is not None and self._mini_window.isVisible():
            self._mini_window.hide()
        self.show()
        if self.isMinimized():
            self.showNormal()
        self.raise_()
        self.activateWindow()
        if self._mini_restore_queue:
            self._mini_restore_queue = False
            self._dock_manager.show_popup_window("queue", activate=False)
        if self._mini_restore_log:
            self._mini_restore_log = False
            if bool(self._config.get("show_log_panel", False)):
                self._dock_manager.show_popup_window("log", activate=False)
        self._tray_ctrl.sync_status()

    def toggle_mini_mode(self) -> None:
        if self._mini_mode:
            self.exit_mini_mode()
        else:
            self.enter_mini_mode()

    def _force_quit(self) -> None:
        self._quitting = True
        self.close()

    def request_activate_from_thread(self) -> None:
        self._bridge.activateRequested.emit()

    # ── Logging ──────────────────────────────────────────────

    def _setup_logging(self) -> None:
        verbose = bool(self._config.get("verbose", False))
        configure_root_logging(verbose=verbose)
        self._log_panel.set_verbose(verbose)
        root_logger = logging.getLogger()
        for existing in list(root_logger.handlers):
            if isinstance(existing, QtLogHandler):
                root_logger.removeHandler(existing)
                try:
                    existing.close()
                except Exception:
                    pass
        self._log_handler = QtLogHandler()
        self._log_handler.setLevel(logging.DEBUG)
        self._log_handler.setFormatter(logging.Formatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT))
        self._log_handler.bridge.batchEmitted.connect(self._log_panel.append_batch)
        root_logger.addHandler(self._log_handler)

    def dynamic_minimum_size(self) -> QSize:
        return self._dock_manager.dynamic_minimum_size()

    def _collapse_bottom_slot(self, *, record_height: bool = True) -> None:
        return self._dock_manager.collapse_bottom_slot(record_height=record_height)

    def _expand_bottom_slot(self) -> None:
        return self._dock_manager.expand_bottom_slot()

    def _toggle_log_panel(self) -> None:
        return self._dock_manager.toggle_log_panel()

    def _set_log_panel_visible(self, visible: bool) -> None:
        want = bool(visible)
        self._set_cfg("show_log_panel", want)
        if not want:
            # Hide every log-related UI surface (bottom slot or popup window + titlebar button)
            self._dock_manager.set_panel_visible("log", False)
        else:
            self._dock_manager.set_panel_visible("log", True)
        self._dock_manager.sync_panel_buttons()

    def _on_clear_log_requested(self, tab: str) -> None:
        if tab == "current":
            title, msg = "清除日志", "确定要清除本次日志显示与本次日志文件吗？"
        else:
            title, msg = "删除全部历史日志", "确定要删除全部历史日志吗？"
        host = self._log_panel.window() or self
        if not ask_yes_no(host, title, msg, danger=True):
            return
        cur_file = self._log_handler.log_file if self._log_handler else None
        if tab == "current" and self._log_handler:
            self._log_handler.rotate()
        self._log_panel.clear_active_view(cur_file)
        self._toast.show_message("日志已清除" if tab == "current" else "已删除全部历史日志")

    def _on_delete_history_log_session(self, idx: int) -> None:
        session_title = self._log_panel.history_session_title(idx)
        host = self._log_panel.window() or self
        if not ask_yes_no(host, "删除历史日志", f"确定要删除「{session_title}」的历史日志吗？", danger=True):
            return
        if self._log_panel.delete_history_session(idx):
            self._toast.show_message("已删除该条历史日志")

    # ── Receiver Header & Settings ───────────────────────────

    def _refresh_adapters_data(self) -> None:
        return self._capture_ctrl.refresh_adapters_data()

    def _set_continuous(self, val: bool, *, show_toast: bool = False) -> None:
        return self._capture_ctrl.set_continuous(val, show_toast=show_toast)

    # ── Settings Flyout (☰ 更多) ─────────────────────────────

    def _open_settings_flyout(self) -> None:
        if time.monotonic() * 1000.0 - self._last_flyout_close_ms < 220:
            return
        if self._flyout is not None and self._flyout.isVisible():
            self._flyout.close()
            return

        state = {
            "running": self._running,
            "airplay_enabled": self._proto_enabled.get("airplay", True),
            "manual_kill_prev": self._config.get("manual_kill_prev", False),
            "save_dir": self._effective_save_dir(),
            "max_concurrent_recordings": _get_max_concurrent_recordings(self._config),
            "max_concurrent_limit": MAX_CONCURRENT_RECORDINGS_LIMIT,
            "audio_record": bool(self._config.get("audio_record", False)),
            "audio_output": self._config.get("audio_output", ""),
            "show_log_panel": bool(self._config.get("show_log_panel", False)),
            "minimize_to_tray": bool(self._config.get("minimize_to_tray", False)),
            "start_in_mini_mode": bool(self._config.get("start_in_mini_mode", False)),
        }
        callbacks: dict[str, Callable[..., Any]] = {
            "toggle_manual_kill": lambda v: self._set_cfg("manual_kill_prev", bool(v)),
            "browse_save_dir": self._browse_save_dir,
            "set_max_concurrent": self._set_max_concurrent_recordings,
            "toggle_audio_record": self._toggle_audio_record,
            "browse_audio_dir": self._browse_audio_dir,
            "toggle_show_log": self._set_log_panel_visible,
            "toggle_minimize_to_tray": lambda v: self._set_cfg("minimize_to_tray", bool(v)),
            "toggle_start_in_mini_mode": lambda v: self._set_cfg("start_in_mini_mode", bool(v)),
            "run_diagnostics": self._run_diagnostics_dialog,
            "export_diagnostics": self._export_diagnostics_bundle,
            "hot_restart": lambda: self._capture_ctrl.hot_restart_capture("手动热重启"),
        }

        fly = SettingsFlyout(callbacks, state, self)
        fly.closed.connect(self._on_flyout_closed)
        anchor = self._btn_more.mapToGlobal(QPoint(self._btn_more.width() - fly.width(), self._btn_more.height() + 4))
        fly.move(_clamp_to_screen(anchor, fly.size(), self._btn_more))
        fly.show()
        self._flyout = fly

    # ── Controller Dependency Helpers (no sys.modules reflection) ──

    @staticmethod
    def ask_yes_no_dialog(parent: QWidget, title: str, message: str, *, danger: bool = False) -> bool:
        return ask_yes_no(parent, title, message, danger=danger)

    @staticmethod
    def capture_streams(**kwargs: Any) -> str | None:
        return capture(**kwargs)

    @staticmethod
    def player_edit_dialog_cls() -> type[_PlayerEditDialog]:
        return _PlayerEditDialog

    def _on_flyout_closed(self) -> None:
        self._last_flyout_close_ms = time.monotonic() * 1000.0
        self._flyout = None

    def _set_max_concurrent_recordings(self, count: int) -> None:
        clamped = max(1, min(MAX_CONCURRENT_RECORDINGS_LIMIT, int(count)))
        self._set_cfg("max_concurrent_recordings", clamped)
        self._recorder_service.set_max_concurrent(clamped)
        self._capture_ctrl.refresh_stream_list()
        self._toast.show_message(f"最大并发录制数已设为 {clamped}")

    def _run_diagnostics_dialog(self) -> None:
        from ..diagnostics import run_diagnostics

        active_ports = dict(self._active_protocols) if self._running else None
        effective_bind_ip = self._active_bind_ip or self._bind_ip
        report = run_diagnostics(
            self._config,
            bind_ip=effective_bind_ip,
            active_ports=active_ports,
        )
        dlg = DiagnosticsDialog(
            report,
            on_export=lambda: self._export_diagnostics_bundle(report=report),
            parent=self,
        )
        dlg.exec()

    def _export_diagnostics_bundle(self, *, report=None) -> None:
        from ..diagnostics import export_diagnostics_bundle

        default_name = f"diagnostics_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"
        default_path = str(LOG_DIR / default_name)
        with suspend_crash_faulthandler():
            chosen, _ = QFileDialog.getSaveFileName(
                self,
                "导出脱敏诊断包",
                default_path,
                "诊断压缩包 (*.zip)",
            )
        if not chosen:
            return
        try:
            flush_storage()
            active_ports = dict(self._active_protocols) if self._running else None
            effective_bind_ip = self._active_bind_ip or self._bind_ip
            out_path = export_diagnostics_bundle(
                chosen,
                config=self._config,
                history=self._history_records,
                report=report,
                bind_ip=effective_bind_ip,
                active_ports=active_ports,
            )
        except Exception as exc:
            log.warning("导出脱敏诊断包失败: %s", exc)
            show_notice(self, "导出失败", f"无法导出脱敏诊断包：{exc}", kind="error")
            return
        self._toast.show_message(f"已导出脱敏诊断包：{out_path.name}")

    def _set_cfg(self, key: str, value) -> None:
        self._config[key] = value
        _save_config(self._config)

    def _effective_auto_play_player(self) -> str:
        target = str(self._config.get("auto_play_player", "") or "").strip()
        if target and target in self._config.get("players", {}):
            return target
        return ""

    def _set_auto_play_player(self, name: str) -> None:
        target = str(name or "").strip()
        if target and target not in self._config.get("players", {}):
            return
        self._config["auto_play_player"] = target
        self._config["auto_play"] = bool(target)
        _save_config(self._config)
        self._refresh_player_buttons()
        if target:
            self._toast.show_message(f"已将「{target}」设为自动播放目标")
        else:
            self._toast.show_message("已取消自动播放")

    def _set_ipc_mode(self, mode: str) -> None:
        self._config["mpv_ipc_mode"] = mode
        _save_config(self._config)
        self._capture_ctrl.refresh_stream_list()
        label = IPC_MODE_TOAST_LABELS.get(mode, IPC_MODE_TOAST_LABELS[IPC_MODE_QUEUE])
        self._toast.show_message(f"mpv IPC：{label}")

    def _toggle_ipc_mode(self) -> None:
        cur = _get_ipc_mode(self._config)
        idx = IPC_MODES.index(cur) if cur in IPC_MODES else 0
        nxt = IPC_MODES[(idx + 1) % len(IPC_MODES)]
        self._set_ipc_mode(nxt)

    def _toggle_auto_dedupe(self) -> None:
        nxt = not bool(self._config.get("auto_dedupe", False))
        self._set_cfg("auto_dedupe", nxt)
        self._capture_ctrl.refresh_stream_list()
        self._toast.show_message("已开启队列自动去重" if nxt else "已关闭队列自动去重")

    def _effective_save_dir(self) -> str:
        return (self._config.get("save_dir") or "").strip() or default_videos_dir()

    def _browse_save_dir(self) -> None:
        cur = Path(self._effective_save_dir())
        start_dir = str(cur) if cur.is_dir() else str(cur.parent if cur.parent.is_dir() else Path.home())
        with suspend_crash_faulthandler():
            p = QFileDialog.getExistingDirectory(self, "选择默认录制保存目录", start_dir)
        if p:
            self._set_cfg("save_dir", p)
            self._toast.show_message("默认录制目录已更新")

    def _browse_audio_dir(self) -> None:
        with suspend_crash_faulthandler():
            p = QFileDialog.getExistingDirectory(
                self, "选择 AirPlay 音频保存目录", self._config.get("audio_output", "")
            )
        if p:
            self._set_cfg("audio_output", p)
            self._toast.show_message("音频保存目录已更新")

    def _toggle_audio_record(self, enabled: bool) -> None:
        self._set_cfg("audio_record", bool(enabled))
        self._capture_ctrl.sync_receiver_header()

    def _toggle_verbose(self, enabled: bool) -> None:
        flag = bool(enabled)
        self._set_cfg("verbose", flag)
        configure_root_logging(verbose=flag)
        self._log_panel.set_verbose(flag)

    # ── Capture Lifecycle ────────────────────────────────────

    def _start_capture(self) -> None:
        return self._capture_ctrl.start_capture()

    def _on_url_captured(self, url: str) -> None:
        return self._capture_ctrl.on_url_captured(url)

    # ── Hero Stream Workbench & Probing ──────────────────────

    def _sync_hero_state(self) -> None:
        return self._capture_ctrl.sync_hero_state()

    @property
    def _stream_info_cache(self) -> dict[str, dict]:
        return self._probe_service.cache

    @property
    def _probe_seq(self) -> int:
        return self._probe_service.seq

    @property
    def _recording(self) -> bool:
        return self._recorder_service.is_recording

    @_recording.setter
    def _recording(self, value: bool) -> None:
        self._recorder_service.is_recording = value

    @property
    def _record_proc(self) -> subprocess.Popen | None:
        return self._recorder_service.proc

    @_record_proc.setter
    def _record_proc(self, value: subprocess.Popen | None) -> None:
        self._recorder_service.proc = value

    def _probe_url_async(self, url: str) -> None:
        return self._capture_ctrl.probe_url_async(url)

    def _on_stream_info_ready(self, url: str, info: dict, seq: int) -> None:
        return self._capture_ctrl.on_stream_info_ready(url, info, seq)

    # ── Remark Persistence ───────────────────────────────────

    # ── Stream List Callbacks ────────────────────────────────

    def _on_list_item_delete(self, item: dict, is_history: bool) -> None:
        return self._capture_ctrl.on_list_item_delete(item, is_history)

    def _clear_list(self, is_history: bool) -> None:
        return self._capture_ctrl.clear_list(is_history)

    # ── Players & mpv IPC ────────────────────────────────────

    def _refresh_player_buttons(self) -> None:
        return self._player_bar_ctrl.refresh_player_buttons()

    def _on_player_drag_started(self, btn: PlayerIconButton, _global_pos: QPointF) -> None:
        return self._player_bar_ctrl.on_player_drag_started(btn, _global_pos)

    def _on_player_drag_moved(self, btn: PlayerIconButton, global_pos: QPointF) -> None:
        return self._player_bar_ctrl.on_player_drag_moved(btn, global_pos)

    def _on_player_drag_finished(self, btn: PlayerIconButton, _global_pos: QPointF) -> None:
        return self._player_bar_ctrl.on_player_drag_finished(btn, _global_pos)

    def _add_player_inline(self) -> None:
        return self._player_bar_ctrl.add_player_inline()

    def _edit_player_inline(self, old_name: str) -> None:
        return self._player_bar_ctrl.edit_player_inline(old_name)

    def _delete_player_inline(self, player_name: str) -> None:
        return self._player_bar_ctrl.delete_player_inline(player_name)

    # ── Recording ────────────────────────────────────────────

    def _start_recording(self, url: str, output: str, duration: float | None, ffmpeg: str) -> None:
        return self._player_bar_ctrl.start_recording(url, output, duration, ffmpeg)

    def _on_record_progress(self, text: str, pct: int) -> None:
        return self._player_bar_ctrl.on_record_progress(text, pct)

    def _on_record_finished(self, ok: bool, msg: str, _output: str) -> None:
        return self._player_bar_ctrl.on_record_finished(ok, msg, _output)

    def _open_recorded_folder(self) -> None:
        return self._player_bar_ctrl.open_recorded_folder()

    # ── Clipboard & Shutdown ─────────────────────────────────

    def _copy_text(self, text: str, toast: str) -> None:
        if not text:
            return
        QApplication.clipboard().setText(text)
        self._toast.show_message(toast)

    def nativeEvent(self, event_type, message):
        if sys.platform == "win32" and event_type in (b"windows_generic_MSG", "windows_generic_MSG"):
            handled, result = self._dock_manager.handle_main_native_event(message)
            if handled:
                return True, result
            try:
                from ctypes import wintypes

                msg = wintypes.MSG.from_address(int(message))
                # WM_POWERBROADCAST (0x0218): PBT_APMRESUMEAUTOMATIC (0x0012) / PBT_APMRESUMESUSPEND (0x0007)
                if msg.message == 0x0218 and msg.wParam in (0x0012, 0x0007):
                    self._net_monitor.notify_power_resume()
            except Exception:
                pass
        return super().nativeEvent(event_type, message)

    def closeEvent(self, event) -> None:
        if not self._quitting and self._config.get("minimize_to_tray", False):
            event.ignore()
            self._hide_to_tray()
            return

        if self._recording and not self._closing:
            ok = ask_yes_no(
                self,
                "正在录制",
                "当前正在录制视频流，关闭窗口将停止并尝试封装已录制内容，确定要退出吗？",
                danger=True,
            )
            if not ok:
                self._quitting = False
                event.ignore()
                return

        self._closing = True
        self._capture_ctrl.cancel_hot_restart()
        self._net_monitor.stop()
        self._stop_event.set()
        if self._capture_thread and self._capture_thread.is_alive():
            self._capture_thread.join(timeout=1.5)

        self._recorder_service.stop_and_wait(timeout=1.5)
        self._probe_service.shutdown(wait=False)
        self._player_service.cleanup_playlist()

        if self._log_handler is not None:
            logging.getLogger().removeHandler(self._log_handler)
            log_file = self._log_handler.log_file
            self._log_handler.close()
            _archive_session_log(log_file)
            self._log_handler = None

        flush_storage()
        if self._mini_window is not None:
            self._mini_window.close()
        self._queue_window.allow_close = True
        self._queue_window.close()
        self._log_window.allow_close = True
        self._log_window.close()
        self._tray_ctrl.cleanup()
        event.accept()
        QApplication.quit()

def run_app() -> None:
    """Launch the PySide6 desktop application with single-instance protection."""
    _cleanup_stale_files()
    instance = SingleInstance()
    if not instance.acquire():
        raised = instance.request_activate() or force_foreground(find_window(APP_TITLE))
        if raised:
            log.info("已有实例在运行，已将其调到前台，本次启动退出")
        else:
            log.warning("已有实例在运行，但未能将其调到前台，本次启动退出")
        sys.exit(EXIT_ALREADY_RUNNING)

    crash_fh = _enable_crash_faulthandler()
    _install_exception_hooks()
    try:
        inst = QApplication.instance()
        app = inst if isinstance(inst, QApplication) else QApplication(sys.argv)
        app.setStyle(CompactToolTipStyle(app.style().objectName()))
        app.setFont(ui_font())
        QToolTip.setFont(ui_font(9, bold=False))
        app.setPalette(build_light_palette())
        app.setStyleSheet(build_app_stylesheet())
        app.setQuitOnLastWindowClosed(False)

        interaction_filter = GlobalInteractionFilter(app)
        app.installEventFilter(interaction_filter)

        win = MainWindow()
        instance.listen(win.request_activate_from_thread)
        if bool(win._config.get("start_in_mini_mode", False)):
            win.enter_mini_mode()
        else:
            win.show()
        code = app.exec()
    finally:
        flush_storage()
        instance.release()
        _uninstall_exception_hooks()
        _disable_crash_faulthandler(crash_fh)
    sys.exit(code)


main = run_app
