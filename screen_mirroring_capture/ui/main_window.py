"""MainWindow: Media Stream Workbench UI for screen-mirroring-capture (PySide6)."""

from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QCursor, QIcon
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QProgressBar,
    QSizePolicy,
    QSystemTrayIcon,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from .. import PROTOCOLS, capture
from ..media import _format_stream_info, _make_playlist_item
from ..net import get_lan_ip, list_adapters
from ..services import NetworkHealthMonitor, PlayerService, ProbeService, RecorderService
from ..single_instance import (
    EXIT_ALREADY_RUNNING,
    SingleInstance,
    find_window,
    force_foreground,
)
from ..storage import (
    IPC_MODE_QUEUE,
    IPC_MODE_REPLACE,
    LOG_DIR,
    _DEFAULT_PORTS,
    _HISTORY_LOCK,
    _META_FIELDS,
    _add_history_record,
    _cleanup_stale_files,
    _disable_crash_faulthandler,
    _enable_crash_faulthandler,
    _find_tool,
    _get_ipc_mode,
    _get_player_icon,
    _get_player_manual_protocol,
    _get_player_path,
    _get_player_protocol,
    _install_exception_hooks,
    _load_config,
    _load_history,
    _merge_session_to_history,
    _parse_port,
    _save_config,
    _save_history,
    _uninstall_exception_hooks,
    flush_storage,
    suspend_crash_faulthandler,
)
from .controls import (
    AddPlayerButton,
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
    PortsDialog,
    RecordDialog,
    _PlayerEditDialog,
    ask_text,
    ask_yes_no,
    show_notice,
)
from .flyout import SettingsFlyout, _clamp_to_screen
from .frameless import FramelessWindow, GlobalInteractionFilter
from .log_panel import LogPanel, QtLogHandler
from .queue_window import (
    DockEdge,
    QueueWindow,
    _win32_get_window_rect,
    _win32_set_window_pos,
    compute_docked_bounds,
    detect_dock,
    get_win32_window_rect,
    resolve_initial_bounds,
)
from .stream_list import StreamListPanel, _item_uid
from .controllers import CaptureController, DockManager, PlayerBarController
from .theme import (
    ACCENT,
    ACCENT_SOFT,
    BG_SUBTLE,
    BG_SURFACE,
    BORDER_COLOR,
    DIVIDER_COLOR,
    ERROR,
    RADIUS_SM,
    SUCCESS,
    TEXT_BUTTON,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    WARNING,
    CompactToolTipStyle,
    app_icon,
    build_app_stylesheet,
    build_light_palette,
    make_vector_icon,
    resolve_player_icon,
    ui_font,
    wrap_url_lines,
)

APP_TITLE = "投屏捕获 · screen-mirroring-capture"
log = logging.getLogger(__name__)

def _format_stream_summary(info: dict) -> str:
    """Format parsed stream info (or error dict) for adaptive single/multi-line display."""
    if not info:
        return "视频流"
    if "error" in info:
        return f"无法探测：{info['error']}"
    line1, line2 = _format_stream_info(info)
    parts = [p for p in (line1, line2) if p]
    return " · ".join(parts) if parts else "视频流"

class _WorkerBridge(QObject):
    """Thread-safe signal bridge from background threads to the Qt UI thread."""

    urlCaptured = Signal(str)
    captureReady = Signal(str)
    captureFailed = Signal(str)
    captureStopped = Signal()
    streamInfoReady = Signal(str, dict, int)   # (url, info_dict, probe_seq)
    recordProgress = Signal(str, int)          # (status_text, pct 0..100 or -1)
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
        self._running = False
        self._closing = False
        self._quitting = False
        self._start_error = ""

        self._stop_event = threading.Event()
        self._continuous_event = threading.Event()
        if bool(self._config.get("continuous", False)):
            self._continuous_event.set()
        self._capture_thread: threading.Thread | None = None

        self._player_service = PlayerService(on_mpv_exited=lambda gen: self._bridge.mpvExited.emit(gen))
        self._dock_manager = DockManager(self)
        self._capture_ctrl = CaptureController(self)
        self._player_bar_ctrl = PlayerBarController(self)
        self._recorder_service = RecorderService()
        self._probe_service = ProbeService()
        self._net_monitor = NetworkHealthMonitor(
            on_event=lambda ev: self._bridge.networkHealthEvent.emit(ev),
        )

        self._current_url = ""
        self._current_remark = ""
        self._selected_uid = ""
        self._next_queue_uid = 0
        self._stream_duration: float | None = None
        self._capture_count = 0

        self._playlist_urls: list[dict] = []
        self._history_records: list[dict] = _load_history()

        self._adapter_map: dict[str, str] = {}
        self._adapter_labels: list[str] = []
        self._bind_ip: str = self._config.get("bind_ip", "")
        self._active_bind_ip: str = ""
        self._device_name: str = self._config.get("device_name", "screen-mirroring-capture")

        self._proto_enabled: dict[str, bool] = {}
        self._proto_ports: dict[str, int] = {}
        saved_protos = self._config.get("protocols", {})
        for proto in PROTOCOLS:
            pc = saved_protos.get(proto, {})
            self._proto_enabled[proto] = bool(pc.get("enabled", True))
            self._proto_ports[proto] = _parse_port(pc.get("port", _DEFAULT_PORTS[proto])) or _DEFAULT_PORTS[proto]

        self._bottom_panel_kind: str = "queue" if self._config.get("bottom_panel") == "queue" else "log"
        self._bottom_visible = True
        self._log_visible = self._bottom_panel_kind == "log"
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

    # ── UI Construction ──────────────────────────────────────

    def _build_titlebar_actions(self) -> None:
        self._btn_tray = IconButton("tray", size=26, icon_size=13, parent=self.title_bar)
        self._btn_tray.setToolTip("收进系统托盘（保持后台监听）")
        self._btn_tray.clicked.connect(self._hide_to_tray)
        self.title_bar.add_action_widget(self._btn_tray)

        self._btn_queue_toggle = IconButton("queue_on", size=26, icon_size=13, parent=self.title_bar)
        self._btn_queue_toggle.setToolTip("显示播放队列窗口")
        self._btn_queue_toggle.clicked.connect(self._toggle_queue_window)
        self._btn_queue_toggle.rightClicked.connect(lambda: self._dock_manager.on_panel_button_right_click("queue"))
        self.title_bar.add_action_widget(self._btn_queue_toggle)

        self._btn_log_toggle = IconButton("log_off", size=26, icon_size=13, parent=self.title_bar)
        self._btn_log_toggle.setToolTip("收起底部日志面板")
        self._btn_log_toggle.clicked.connect(self._toggle_log_panel)
        self._btn_log_toggle.rightClicked.connect(lambda: self._dock_manager.on_panel_button_right_click("log"))
        self.title_bar.add_action_widget(self._btn_log_toggle)

        self._btn_record = IconButton("record", size=26, icon_size=13, parent=self.title_bar)
        self._btn_record.setToolTip("录制当前视频流")
        self._btn_record.clicked.connect(self._player_bar_ctrl.on_record_click)
        self.title_bar.add_action_widget(self._btn_record)

        self._btn_more = IconButton("more", size=26, icon_size=13, parent=self.title_bar)
        self._btn_more.setToolTip("更多设置")
        self._btn_more.clicked.connect(self._open_settings_flyout)
        self.title_bar.add_action_widget(self._btn_more)

    def _build_body(self) -> None:
        root = QVBoxLayout(self.body_widget)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._splitter = SeamSplitter(Qt.Vertical, self.body_widget)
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

        # 3) Independent PotPlayer-style magnetic-docking Queue/History window
        self._queue_window = QueueWindow("播放队列")
        self._queue_window.anchor_bounds_provider = lambda: (
            QRect(self.frameGeometry()) if (self.isVisible() and not self.isMinimized()) else QRect()
        )
        self._queue_window.anchor_physical_bounds_provider = lambda: (
            get_win32_window_rect(self) if (self.isVisible() and not self.isMinimized()) else QRect()
        )
        self._queue_window.userHidden.connect(self._dock_manager.on_queue_window_user_hidden)
        self._queue_window.boundsCommitted.connect(self._dock_manager.on_queue_window_bounds_committed)
        self._queue_window.activated.connect(self._dock_manager.surface_main_behind_docked_queue_window)

        self._popup_slot_lay = QVBoxLayout(self._queue_window.host_widget)
        self._popup_slot_lay.setContentsMargins(0, 0, 0, 0)
        self._popup_slot_lay.setSpacing(0)

        self._stream_list = StreamListPanel(self._queue_window.host_widget)
        self._stream_list.itemSelected.connect(self._capture_ctrl.on_list_item_selected)
        self._stream_list.playItem.connect(self._capture_ctrl.on_list_item_play)
        self._stream_list.playItemWithPlayer.connect(lambda n, it: self._player_bar_ctrl.play_single_url(n, it.get("url", "")))
        self._stream_list.copyItem.connect(lambda it: self._copy_text(it.get("url", ""), "已复制链接"))
        self._stream_list.recordItem.connect(self._capture_ctrl.on_list_item_record)
        self._stream_list.remarkItem.connect(self._capture_ctrl.on_list_item_remark)
        self._stream_list.addToQueue.connect(self._capture_ctrl.on_history_add_to_queue)
        self._stream_list.deleteItem.connect(self._on_list_item_delete)
        self._stream_list.dedupeQueueRequested.connect(self._capture_ctrl.dedupe_queue)
        self._stream_list.toggleAutoDedupeRequested.connect(self._toggle_auto_dedupe)
        self._stream_list.toggleIpcModeRequested.connect(self._toggle_ipc_mode)
        self._stream_list.clearRequested.connect(self._clear_list)

        # 4) Bottom collapsible slot (hosts either LogPanel or StreamListPanel)
        self._bottom_slot = QWidget(self._splitter)
        self._bottom_slot.setObjectName("BottomSlot")
        self._bottom_slot.setStyleSheet(f"QWidget#BottomSlot {{ background-color: {BG_SURFACE}; }}")
        self._bottom_slot_lay = QVBoxLayout(self._bottom_slot)
        self._bottom_slot_lay.setContentsMargins(0, 0, 0, 0)
        self._bottom_slot_lay.setSpacing(0)

        self._log_panel = LogPanel(self._bottom_slot)
        self._log_panel.clearRequested.connect(self._on_clear_log_requested)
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
        self._btn_dev_name.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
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
        self._btn_adapter.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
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
        proto_tray.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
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
        lay.addWidget(self._start_btn, 0, Qt.AlignVCenter)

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
        self._lbl_stream_info.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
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

        # Row 4: Conditional Recording Progress Strip (only visible while recording or right after)
        self._rec_strip = QWidget(card)
        self._rec_strip.setObjectName("RecStrip")
        self._rec_strip.setStyleSheet(
            f"QWidget#RecStrip {{ background-color: {BG_SUBTLE}; border-radius: {RADIUS_SM}px; }}"
        )
        rec_lay = QVBoxLayout(self._rec_strip)
        rec_lay.setContentsMargins(8, 6, 8, 6)
        rec_lay.setSpacing(4)

        rec_top = QHBoxLayout()
        rec_top.setSpacing(6)
        self._lbl_rec_info = QLabel("录制中…", self._rec_strip)
        self._lbl_rec_info.setFont(ui_font(8.3))
        self._lbl_rec_info.setStyleSheet(f"color: {TEXT_PRIMARY}; background: transparent;")
        rec_top.addWidget(self._lbl_rec_info, 1)

        self._btn_open_rec_dir = RoundButton("打开目录", variant="subtle", height=22, parent=self._rec_strip)
        self._btn_open_rec_dir.clicked.connect(self._open_recorded_folder)
        self._btn_open_rec_dir.setVisible(False)
        rec_top.addWidget(self._btn_open_rec_dir)

        self._btn_stop_rec = RoundButton("停止录制", variant="danger", height=22, parent=self._rec_strip)
        self._btn_stop_rec.clicked.connect(self._player_bar_ctrl.stop_recording)
        rec_top.addWidget(self._btn_stop_rec)

        rec_lay.addLayout(rec_top)

        self._rec_progress = QProgressBar(self._rec_strip)
        self._rec_progress.setRange(0, 100)
        self._rec_progress.setValue(0)
        self._rec_progress.setTextVisible(False)
        rec_lay.addWidget(self._rec_progress)

        self._rec_strip.setVisible(False)
        v.addWidget(self._rec_strip)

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
            if self._saved_queue_visible and not self.isMinimized():
                self._dock_manager.show_queue_window(activate=False)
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
        if et == QEvent.ActivationChange and self.isActiveWindow():
            self._dock_manager.surface_docked_queue_window()
        elif et == QEvent.WindowStateChange:
            if self.isMinimized():
                self._queue_restore_on_minimize = self._queue_window.isVisible()
                if self._queue_window.isVisible():
                    self._queue_window.hide()
            elif self._queue_restore_on_minimize:
                self._queue_restore_on_minimize = False
                self._dock_manager.show_queue_window(activate=False)

    # ── System Tray & Single Instance ────────────────────────

    def _setup_tray(self) -> None:
        self._tray = QSystemTrayIcon(app_icon(), self)
        self._tray.setToolTip("投屏捕获 · 未监听")
        self._tray.activated.connect(self._on_tray_activated)

        menu = QMenu()
        self._tray_act_show = QAction("显示主窗口", menu)
        self._tray_act_show.triggered.connect(self._bring_to_front)
        self._tray_act_toggle = QAction("开始监听", menu)
        self._tray_act_toggle.triggered.connect(self._capture_ctrl.toggle_capture)
        self._tray_act_quit = QAction("退出", menu)
        self._tray_act_quit.triggered.connect(self._force_quit)
        menu.addAction(self._tray_act_show)
        menu.addAction(self._tray_act_toggle)
        menu.addSeparator()
        menu.addAction(self._tray_act_quit)
        self._tray.setContextMenu(menu)
        self._tray.show()

    def _on_tray_activated(self, reason) -> None:
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self._bring_to_front()

    def _hide_to_tray(self) -> None:
        self._queue_restore_on_tray = self._queue_window.isVisible()
        if self._queue_window.isVisible():
            self._queue_window.hide()
        self.hide()
        self._tray.showMessage("投屏捕获", "已最小化到系统托盘，点击图标可随时恢复", app_icon(), 1800)

    def _bring_to_front(self) -> None:
        if not self.isVisible():
            self.show()
        if self.isMinimized():
            self.showNormal()
        self.raise_()
        self.activateWindow()
        if self._queue_restore_on_tray:
            self._queue_restore_on_tray = False
            self._dock_manager.show_queue_window(activate=False)

    def _force_quit(self) -> None:
        self._quitting = True
        self.close()

    def request_activate_from_thread(self) -> None:
        self._bridge.activateRequested.emit()

    # ── Logging ──────────────────────────────────────────────

    def _setup_logging(self) -> None:
        level = logging.DEBUG if self._config.get("verbose") else logging.INFO
        logging.getLogger().setLevel(level)
        self._log_handler = QtLogHandler()
        self._log_handler.setLevel(logging.DEBUG)
        self._log_handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] [%(name)s] %(message)s", datefmt="%H:%M:%S")
        )
        self._log_handler.bridge.batchEmitted.connect(self._log_panel.append_batch)
        logging.getLogger().addHandler(self._log_handler)

    def dynamic_minimum_size(self) -> QSize:
        return self._dock_manager.dynamic_minimum_size()

    def _collapse_bottom_slot(self, *, record_height: bool = True) -> None:
        return self._dock_manager.collapse_bottom_slot(record_height=record_height)

    def _expand_bottom_slot(self) -> None:
        return self._dock_manager.expand_bottom_slot()

    def _toggle_log_panel(self) -> None:
        return self._dock_manager.toggle_log_panel()

    def _on_clear_log_requested(self, tab: str) -> None:
        msg = "确定要清除本次日志显示与本次日志文件吗？" if tab == "current" else "确定要清除历史日志显示与历史日志文件吗？"
        if not ask_yes_no(self, "清除日志", msg, danger=True):
            return
        cur_file = self._log_handler.log_file if self._log_handler else None
        if tab == "current" and self._log_handler:
            self._log_handler.rotate()
        self._log_panel.clear_active_view(cur_file)
        self._toast.show_message("日志已清除")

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
            "force_direct": self._config.get("force_direct", False),
            "save_dir": self._effective_save_dir(),
            "audio_record": bool(self._config.get("audio_record", False)),
            "audio_output": self._config.get("audio_output", ""),
            "verbose": bool(self._config.get("verbose", False)),
            "minimize_to_tray": bool(self._config.get("minimize_to_tray", False)),
        }
        callbacks = {
            "toggle_manual_kill": lambda v: self._set_cfg("manual_kill_prev", bool(v)),
            "toggle_force_direct": lambda v: self._set_cfg("force_direct", bool(v)),
            "browse_save_dir": self._browse_save_dir,
            "toggle_audio_record": self._toggle_audio_record,
            "browse_audio_dir": self._browse_audio_dir,
            "toggle_verbose": self._toggle_verbose,
            "toggle_minimize_to_tray": lambda v: self._set_cfg("minimize_to_tray", bool(v)),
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

    def _on_flyout_closed(self) -> None:
        self._last_flyout_close_ms = time.monotonic() * 1000.0
        self._flyout = None

    def _run_diagnostics_dialog(self) -> None:
        from ..diagnostics import run_diagnostics

        report = run_diagnostics(self._config, bind_ip=self._bind_ip)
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
            out_path = export_diagnostics_bundle(
                chosen,
                config=self._config,
                history=self._history_records,
                report=report,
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
        self._toast.show_message("mpv IPC：" + ("排队追加" if mode == IPC_MODE_QUEUE else "立即替换"))

    def _toggle_ipc_mode(self) -> None:
        cur = _get_ipc_mode(self._config)
        nxt = IPC_MODE_REPLACE if cur == IPC_MODE_QUEUE else IPC_MODE_QUEUE
        self._set_ipc_mode(nxt)

    def _toggle_auto_dedupe(self) -> None:
        nxt = not bool(self._config.get("auto_dedupe", False))
        self._set_cfg("auto_dedupe", nxt)
        self._capture_ctrl.refresh_stream_list()
        self._toast.show_message("已开启队列自动去重" if nxt else "已关闭队列自动去重")

    def _effective_save_dir(self) -> str:
        return (self._config.get("save_dir") or "").strip() or str(Path.home() / "Videos")

    def _browse_save_dir(self) -> None:
        with suspend_crash_faulthandler():
            p = QFileDialog.getExistingDirectory(self, "选择默认录制保存目录", self._effective_save_dir())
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
        self._set_cfg("verbose", bool(enabled))
        logging.getLogger().setLevel(logging.DEBUG if enabled else logging.INFO)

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
            _merge_session_to_history(log_file)
            self._log_handler = None

        flush_storage()
        self._queue_window.allow_close = True
        self._queue_window.close()
        self._tray.hide()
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
        app = QApplication.instance() or QApplication(sys.argv)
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
        win.show()
        code = app.exec()
    finally:
        flush_storage()
        instance.release()
        _uninstall_exception_hooks()
        _disable_crash_faulthandler(crash_fh)
    sys.exit(code)


main = run_app
