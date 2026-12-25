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
from ..services import PlayerService, ProbeService, RecorderService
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
from .dialogs import PortsDialog, RecordDialog, _PlayerEditDialog, ask_text, ask_yes_no, show_notice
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
    mpvExited = Signal(int)                    # generation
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
        self._recorder_service = RecorderService()
        self._probe_service = ProbeService()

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
        self._bridge.captureReady.connect(self._on_capture_ready)
        self._bridge.captureFailed.connect(self._on_capture_failed)
        self._bridge.captureStopped.connect(self._on_capture_stopped)
        self._bridge.streamInfoReady.connect(self._on_stream_info_ready)
        self._bridge.recordProgress.connect(self._on_record_progress)
        self._bridge.recordFinished.connect(self._on_record_finished)
        self._bridge.mpvExited.connect(self._on_mpv_exited)
        self._bridge.activateRequested.connect(self._bring_to_front)

        self._refresh_adapters_data()
        self._build_titlebar_actions()
        self._build_body()
        self._setup_tray()
        self._setup_logging()

        self._toast = ToastOverlay(self)
        self._sync_receiver_header()
        self._refresh_player_buttons()
        self._refresh_stream_list()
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
        self._btn_queue_toggle.rightClicked.connect(lambda: self._on_panel_button_right_click("queue"))
        self.title_bar.add_action_widget(self._btn_queue_toggle)

        self._btn_log_toggle = IconButton("log_off", size=26, icon_size=13, parent=self.title_bar)
        self._btn_log_toggle.setToolTip("收起底部日志面板")
        self._btn_log_toggle.clicked.connect(self._toggle_log_panel)
        self._btn_log_toggle.rightClicked.connect(lambda: self._on_panel_button_right_click("log"))
        self.title_bar.add_action_widget(self._btn_log_toggle)

        self._btn_record = IconButton("record", size=26, icon_size=13, parent=self.title_bar)
        self._btn_record.setToolTip("录制当前视频流")
        self._btn_record.clicked.connect(self._on_record_click)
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
        self._splitter.splitterMoved.connect(self._on_splitter_moved)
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
        self._queue_window.userHidden.connect(self._on_queue_window_user_hidden)
        self._queue_window.boundsCommitted.connect(self._on_queue_window_bounds_committed)
        self._queue_window.activated.connect(self._surface_main_behind_docked_queue_window)

        self._popup_slot_lay = QVBoxLayout(self._queue_window.host_widget)
        self._popup_slot_lay.setContentsMargins(0, 0, 0, 0)
        self._popup_slot_lay.setSpacing(0)

        self._stream_list = StreamListPanel(self._queue_window.host_widget)
        self._stream_list.itemSelected.connect(self._on_list_item_selected)
        self._stream_list.playItem.connect(self._on_list_item_play)
        self._stream_list.playItemWithPlayer.connect(lambda n, it: self._play_single_url(n, it.get("url", "")))
        self._stream_list.copyItem.connect(lambda it: self._copy_text(it.get("url", ""), "已复制链接"))
        self._stream_list.recordItem.connect(self._on_list_item_record)
        self._stream_list.remarkItem.connect(self._on_list_item_remark)
        self._stream_list.addToQueue.connect(self._on_history_add_to_queue)
        self._stream_list.deleteItem.connect(self._on_list_item_delete)
        self._stream_list.dedupeQueueRequested.connect(self._dedupe_queue)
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

        self._mount_panels_to_slots()
        self._sync_panel_buttons()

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
        self._btn_dev_name.clicked.connect(self._edit_device_name)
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
        self._btn_adapter.clicked.connect(self._open_adapter_menu)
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
            chip.clicked.connect(lambda _=False, p=proto: self._toggle_protocol(p))
            chip.rightClicked.connect(lambda _pos, p=proto: self._edit_single_port(p))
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
        self._start_btn.clicked.connect(self._toggle_capture)
        self._start_btn.rightClicked.connect(lambda _pos: self._toggle_continuous_mode())
        self._sync_start_btn_tooltip()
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
        self._lbl_stream_info.recordClicked.connect(self._on_record_click)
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
        self._players_area.heightChanged.connect(lambda _h: self._sync_splitter_top_floor(enforce_sizes=True))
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
        self._btn_stop_rec.clicked.connect(self._stop_recording)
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
        return "queue" if self._bottom_panel_kind == "log" else "log"

    @property
    def is_queue_window_visible(self) -> bool:
        return bool(self._queue_window.isVisible() and not self._queue_window.isMinimized())

    def _is_panel_visible(self, kind: str) -> bool:
        if kind == self._bottom_panel_kind:
            return self._bottom_visible
        return self.is_queue_window_visible

    def _mount_panels_to_slots(self) -> None:
        """Mount LogPanel and StreamListPanel into bottom slot & independent popup slot."""
        for lay in (self._bottom_slot_lay, self._popup_slot_lay):
            while lay.count():
                lay.takeAt(0)

        bottom_w = self._log_panel if self._bottom_panel_kind == "log" else self._stream_list
        popup_w = self._stream_list if self._bottom_panel_kind == "log" else self._log_panel

        self._log_panel.set_embedded_mode(self._bottom_panel_kind == "log")
        if self._bottom_panel_kind == "log":
            self._bottom_slot_lay.setContentsMargins(0, 0, 0, 0)
            self._queue_window.set_title("播放队列")
        else:
            self._bottom_slot_lay.setContentsMargins(5, 4, 5, 5)
            self._queue_window.set_title("日志")

        bottom_w.setParent(self._bottom_slot)
        self._bottom_slot_lay.addWidget(bottom_w, 1)
        bottom_w.show()

        popup_w.setParent(self._queue_window.host_widget)
        self._popup_slot_lay.addWidget(popup_w, 1)
        popup_w.show()

        self._queue_window.sync_minimum_size()
        self._sync_window_minimum_size()

    def _sync_panel_buttons(self) -> None:
        q_vis = self._is_panel_visible("queue")
        l_vis = self._is_panel_visible("log")
        self._log_visible = l_vis

        q_loc = "底部" if self._bottom_panel_kind == "queue" else "独立窗口"
        l_loc = "底部" if self._bottom_panel_kind == "log" else "独立窗口"
        swap_hint = "右键：交换队列与日志位置" if (q_vis and l_vis) else "右键：切换显示位置（底部 ↔ 独立窗口）"

        self._btn_queue_toggle.set_glyph("queue_off" if q_vis else "queue_on")
        self._btn_queue_toggle.setToolTip(
            f"左键：{'隐藏' if q_vis else '显示'}播放队列（当前：{q_loc}）\n{swap_hint}"
        )

        self._btn_log_toggle.set_glyph("log_off" if l_vis else "log_on")
        self._btn_log_toggle.setToolTip(
            f"左键：{'收起' if l_vis else '展开'}日志面板（当前：{l_loc}）\n{swap_hint}"
        )

    def _sync_queue_button_state(self) -> None:
        self._sync_panel_buttons()

    def _save_queue_window_state(self) -> None:
        self._config["bottom_panel"] = self._bottom_panel_kind
        self._config["queue_window_visible"] = self._saved_queue_visible
        b = self._saved_queue_bounds
        if not b.isEmpty():
            self._config["queue_window_bounds"] = [b.x(), b.y(), b.width(), b.height()]
        self._config["queue_dock_edge"] = self._queue_dock_edge.value
        self._config["queue_dock_offset"] = int(self._queue_dock_offset)
        _save_config(self._config)

    def _resolve_queue_popup_bounds(self) -> QRect:
        nb = self._queue_window.normal_bounds
        if not nb.isEmpty():
            want_size = nb.size()
        elif not self._saved_queue_bounds.isEmpty():
            want_size = self._saved_queue_bounds.size()
        else:
            want_size = QSize(QueueWindow.DEFAULT_WIDTH, QueueWindow.DEFAULT_HEIGHT)

        main_rect = QRect(self.frameGeometry())
        if self._queue_dock_edge != DockEdge.NONE and self.isVisible() and not self.isMinimized():
            docked = compute_docked_bounds(main_rect, want_size, self._queue_dock_edge, self._queue_dock_offset)
            if not docked.isEmpty():
                return docked

        saved = nb if not nb.isEmpty() else self._saved_queue_bounds
        resolved = resolve_initial_bounds(saved if not saved.isEmpty() else None, main_rect)
        if saved.isEmpty():
            edge, offset = detect_dock(resolved, main_rect)
            self._queue_dock_edge = edge
            self._queue_dock_offset = offset
        return resolved

    def _show_queue_window(self, *, activate: bool) -> None:
        if not self._queue_window.isVisible():
            bounds = self._resolve_queue_popup_bounds()
            self._queue_window.setGeometry(bounds)
            self._queue_window.show()
            if self._queue_dock_edge != DockEdge.NONE:
                self._sync_docked_queue_window()
            if not activate:
                self._surface_docked_queue_window()
        if activate:
            self._queue_window.raise_()
            self._queue_window.activateWindow()
        self._sync_queue_button_state()

    def _toggle_popup_slot(self) -> None:
        if self._queue_window.isVisible():
            self._saved_queue_visible = False
            self._queue_window.hide()
        else:
            self._saved_queue_visible = True
            self._show_queue_window(activate=True)
        self._sync_panel_buttons()
        self._save_queue_window_state()

    def _toggle_panel_visibility(self, kind: str) -> None:
        if kind == self._bottom_panel_kind:
            if self._bottom_visible:
                self._collapse_bottom_slot()
            else:
                self._expand_bottom_slot()
        else:
            self._toggle_popup_slot()

    def _toggle_queue_window(self) -> None:
        self._toggle_panel_visibility("queue")

    def _on_panel_button_right_click(self, _clicked_kind: str) -> None:
        log_vis = self._is_panel_visible("log")
        queue_vis = self._is_panel_visible("queue")

        if log_vis and queue_vis:
            self._bottom_panel_kind = self._popup_panel_kind
            self._mount_panels_to_slots()
            self._sync_panel_buttons()
            self._save_queue_window_state()
            self._toast.show_message("已交换队列与日志的显示位置")
            return

        if not log_vis and not queue_vis:
            self._bottom_panel_kind = self._popup_panel_kind
            self._mount_panels_to_slots()
            self._sync_panel_buttons()
            self._save_queue_window_state()
            self._toast.show_message("已交换队列与日志的默认显示位置")
            return

        # Exactly one panel is visible -> move that visible panel to the other slot
        active_kind = "log" if log_vis else "queue"
        label = "日志" if active_kind == "log" else "播放队列"
        if active_kind == self._bottom_panel_kind:
            self._collapse_bottom_slot()
            self._bottom_panel_kind = self._popup_panel_kind
            self._mount_panels_to_slots()
            self._saved_queue_visible = True
            self._show_queue_window(activate=True)
            self._sync_panel_buttons()
            self._save_queue_window_state()
            self._toast.show_message(f"已将{label}移至独立窗口")
        else:
            self._saved_queue_visible = False
            self._queue_window.hide()
            self._bottom_panel_kind = active_kind
            self._mount_panels_to_slots()
            self._expand_bottom_slot()
            self._sync_panel_buttons()
            self._save_queue_window_state()
            self._toast.show_message(f"已将{label}移至主窗口底部")

    def _on_queue_window_user_hidden(self) -> None:
        self._saved_queue_visible = False
        self._sync_queue_button_state()
        self._save_queue_window_state()

    def _on_queue_window_bounds_committed(self, rect: QRect) -> None:
        self._saved_queue_bounds = QRect(rect)
        if self.isVisible() and not self.isMinimized():
            m_phys = _win32_get_window_rect(int(self.winId())) if sys.platform == "win32" else None
            q_phys = (
                _win32_get_window_rect(int(self._queue_window.winId()))
                if sys.platform == "win32" and self._queue_window.isVisible()
                else None
            )
            if m_phys is not None and q_phys is not None:
                dpr = max(1.0, float(self.devicePixelRatioF()))
                tol_phys = max(2, round(2 * dpr))
                edge, offset_phys = detect_dock(q_phys, m_phys, tol=tol_phys)
                self._queue_dock_edge = edge
                if edge != DockEdge.NONE:
                    self._queue_dock_offset_phys = offset_phys
                    self._queue_dock_offset = round(offset_phys / dpr)
                    target_phys = compute_docked_bounds(m_phys, q_phys.size(), edge, offset_phys)
                    if not target_phys.isEmpty() and q_phys != target_phys:
                        self._queue_window.move_physical_without_activate(target_phys)
                        self._saved_queue_bounds = QRect(self._queue_window.frameGeometry())
                else:
                    self._queue_dock_offset_phys = None
                    self._queue_dock_offset = 0
            else:
                edge, offset = detect_dock(rect, QRect(self.frameGeometry()))
                self._queue_dock_edge = edge
                self._queue_dock_offset = offset
                self._queue_dock_offset_phys = None
        else:
            self._queue_dock_edge = DockEdge.NONE
            self._queue_dock_offset = 0
            self._queue_dock_offset_phys = None
        self._save_queue_window_state()

    def _sync_docked_queue_window(self) -> None:
        if not self._queue_window.isVisible():
            return
        if self._queue_dock_edge == DockEdge.NONE:
            return
        if not self.isVisible() or self.isMinimized() or self.isMaximized():
            return
        m_phys = _win32_get_window_rect(int(self.winId())) if sys.platform == "win32" else None
        q_phys = _win32_get_window_rect(int(self._queue_window.winId())) if sys.platform == "win32" else None
        if m_phys is not None and q_phys is not None:
            dpr = max(1.0, float(self.devicePixelRatioF()))
            offset_phys = (
                self._queue_dock_offset_phys
                if self._queue_dock_offset_phys is not None
                else round(self._queue_dock_offset * dpr)
            )
            target_phys = compute_docked_bounds(m_phys, q_phys.size(), self._queue_dock_edge, offset_phys)
            if not target_phys.isEmpty() and q_phys != target_phys:
                self._queue_window.move_physical_without_activate(target_phys)
            return
        target = compute_docked_bounds(
            QRect(self.frameGeometry()),
            self._queue_window.size(),
            self._queue_dock_edge,
            self._queue_dock_offset,
        )
        if not target.isEmpty() and self._queue_window.frameGeometry() != target:
            self._queue_window.move_without_activate(target)

    def _surface_docked_queue_window(self) -> None:
        if not self._queue_window.isVisible() or self._queue_dock_edge == DockEdge.NONE:
            return
        if not self.isVisible() or self.isMinimized():
            return
        try:
            self.rounded_shell.sync_z_order(self)
            self._queue_window.place_directly_behind(self.rounded_shell.bottom_hwnd(self))
        except Exception:
            pass

    def _surface_main_behind_docked_queue_window(self) -> None:
        if not self.isVisible() or self.isMinimized():
            return
        if not self._queue_window.isVisible() or self._queue_dock_edge == DockEdge.NONE:
            return
        if sys.platform != "win32":
            return
        try:
            self._queue_window.rounded_shell.sync_z_order(self._queue_window)
            anchor = self._queue_window.rounded_shell.bottom_hwnd(self._queue_window)
            hwnd = int(self.winId())
            if anchor and hwnd:
                _win32_set_window_pos(hwnd, anchor, 0, 0, 0, 0, 0x0010 | 0x0002 | 0x0001)
                self.rounded_shell.sync_z_order(self)
        except Exception:
            pass

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._first_show_done:
            self._first_show_done = True
            if self._saved_queue_visible and not self.isMinimized():
                self._show_queue_window(activate=False)
            self._sync_queue_button_state()
        self._sync_splitter_top_floor(enforce_sizes=True)

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        self._sync_docked_queue_window()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_splitter_top_floor(enforce_sizes=True)
        self._sync_docked_queue_window()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        et = event.type()
        if et == QEvent.ActivationChange and self.isActiveWindow():
            self._surface_docked_queue_window()
        elif et == QEvent.WindowStateChange:
            if self.isMinimized():
                self._queue_restore_on_minimize = self._queue_window.isVisible()
                if self._queue_window.isVisible():
                    self._queue_window.hide()
            elif self._queue_restore_on_minimize:
                self._queue_restore_on_minimize = False
                self._show_queue_window(activate=False)

    # ── System Tray & Single Instance ────────────────────────

    def _setup_tray(self) -> None:
        self._tray = QSystemTrayIcon(app_icon(), self)
        self._tray.setToolTip("投屏捕获 · 未监听")
        self._tray.activated.connect(self._on_tray_activated)

        menu = QMenu()
        self._tray_act_show = QAction("显示主窗口", menu)
        self._tray_act_show.triggered.connect(self._bring_to_front)
        self._tray_act_toggle = QAction("开始监听", menu)
        self._tray_act_toggle.triggered.connect(self._toggle_capture)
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
            self._show_queue_window(activate=False)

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

    def _top_pane_required_height(self) -> int:
        """Compute exact height needed by top_pane at the live window width so no component is squeezed."""
        bw = 0 if self.isMaximized() else 2
        pane_w = max(120, self.width() - bw) if self.width() > 20 else max(120, self._top_pane.width())
        inner_w = max(80, pane_w - 36)
        if self._meta_row_widget.isVisible() and self._lbl_stream_info.isVisible() and self._lbl_stream_info.text():
            h_lbl = max(24, self._lbl_stream_info.heightForWidth(inner_w))
            if self._lbl_stream_info.minimumHeight() != h_lbl or self._lbl_stream_info.maximumHeight() != h_lbl:
                self._lbl_stream_info.setFixedHeight(h_lbl)
                self._lbl_stream_info.updateGeometry()
            if self._meta_row_widget.minimumHeight() != h_lbl or self._meta_row_widget.maximumHeight() != h_lbl:
                self._meta_row_widget.setFixedHeight(h_lbl)
                self._meta_row_widget.updateGeometry()
        else:
            if self._lbl_stream_info.minimumHeight() != 0 or self._lbl_stream_info.maximumHeight() < 16777215:
                self._lbl_stream_info.setMinimumHeight(0)
                self._lbl_stream_info.setMaximumHeight(16777215)
                self._lbl_stream_info.updateGeometry()
            if self._meta_row_widget.minimumHeight() != 0 or self._meta_row_widget.maximumHeight() < 16777215:
                self._meta_row_widget.setMinimumHeight(0)
                self._meta_row_widget.setMaximumHeight(16777215)
                self._meta_row_widget.updateGeometry()

        self._players_area.sync_height(avail_w=inner_w, emit_signal=False)
        self._hero_card.layout().activate()
        self._hero_card.updateGeometry()
        lay = self._top_pane.layout()
        if lay is None:
            return 0
        lay.activate()
        req = lay.heightForWidth(pane_w) if lay.hasHeightForWidth() else -1
        if req <= 0:
            req = lay.sizeHint().height()
        return max(0, req)

    def dynamic_minimum_size(self) -> QSize:
        """Return exact minimum window size that keeps all visible components uncrushed."""
        bw = 0 if self.isMaximized() else 2
        title_h = self.title_bar.height() if self.title_bar.height() > 0 else self.title_bar.sizeHint().height()
        top_m = self._top_pane.layout().contentsMargins() if self._top_pane.layout() is not None else None
        top_h_pad = (top_m.left() + top_m.right()) if top_m is not None else 10

        w_title = self.title_bar.minimumSizeHint().width() + bw
        w_recv = self._receiver_card.minimumSizeHint().width() + top_h_pad + bw
        w_hero = self._hero_card.minimumSizeHint().width() + top_h_pad + bw
        min_w = max(240, w_title, w_recv, w_hero)

        top_req = self._top_pane_required_height()
        if self._bottom_visible:
            bm = self._bottom_slot_lay.contentsMargins()
            bottom_child = self._log_panel if self._bottom_panel_kind == "log" else self._stream_list
            b_min = bottom_child.content_minimum_size()
            min_w = max(min_w, b_min.width() + bm.left() + bm.right() + bw)
            min_h = bw + title_h + top_req + self._splitter.handleWidth() + b_min.height() + bm.top() + bm.bottom()
        else:
            min_h = bw + title_h + top_req
        return QSize(min_w, max(160, min_h))

    def _sync_window_minimum_size(self) -> QSize:
        if getattr(self, "_syncing_min_size", False):
            return self.minimumSize()
        self._syncing_min_size = True
        try:
            ms = self.dynamic_minimum_size()
            if self.minimumSize() != ms:
                self.setMinimumSize(ms)
            return ms
        finally:
            self._syncing_min_size = False

    def _sync_splitter_top_floor(self, *, enforce_sizes: bool = True) -> int:
        """Adaptively clamp the splitter upper bound and window minimum size so no component is squeezed."""
        req = self._top_pane_required_height()
        if not self._bottom_visible:
            self._top_pane.setMinimumHeight(0)
            self._sync_window_minimum_size()
            return req
        handle_h = self._splitter.handleWidth()
        avail = max(0, self._splitter.height() - handle_h)
        floor = min(req, avail) if avail > 0 else 0
        self._top_pane.setMinimumHeight(floor)
        if enforce_sizes and avail > 0:
            sizes = self._splitter.sizes()
            if len(sizes) == 2 and sizes[0] < floor:
                self._splitter.setSizes([floor, max(0, avail - floor)])
        self._sync_window_minimum_size()
        return req

    def _collapse_bottom_slot(self, *, record_height: bool = True) -> None:
        if not self._bottom_visible:
            return
        sizes = self._splitter.sizes()
        bottom_h = sizes[1] if len(sizes) == 2 else 0
        if record_height and bottom_h >= 40:
            self._saved_bottom_height = bottom_h
            self._saved_log_height = bottom_h
        handle_h = self._splitter.handleWidth()
        cut_h = (bottom_h + handle_h) if bottom_h > 0 else 0
        self._bottom_slot.hide()
        self._bottom_visible = False
        self._top_pane.setMinimumHeight(0)
        ms = self._sync_window_minimum_size()
        if not self.isMaximized() and cut_h > 0:
            self.resize(self.width(), max(ms.height(), self.height() - cut_h))
        self._sync_panel_buttons()

    def _expand_bottom_slot(self) -> None:
        if self._bottom_visible:
            return
        want_h = max(80, self._saved_bottom_height)
        handle_h = self._splitter.handleWidth()
        top_h = self._splitter.height()
        if not self.isMaximized() and self.isVisible():
            target_h = self.height() + want_h + handle_h
            screen = self.screen() or QApplication.primaryScreen()
            if screen is not None:
                avail = screen.availableGeometry()
                max_h = avail.bottom() - self.y() + 1
                if max_h > self.height():
                    target_h = min(target_h, max_h)
            self.resize(self.width(), max(self.height(), target_h))
        self._bottom_slot.show()
        self._bottom_visible = True
        self._sync_window_minimum_size()
        total = max(1, self._splitter.height() - handle_h)
        req_top = self._top_pane_required_height()
        min_top = min(req_top, total)
        if not self.isMaximized() and top_h >= 120 and total > top_h + 40:
            actual_top = max(min_top, top_h)
            actual_bottom = max(0, total - actual_top)
        else:
            actual_bottom = min(want_h, max(0, total - min_top))
            actual_top = max(min_top, total - actual_bottom)
        self._top_pane.setMinimumHeight(min_top)
        self._splitter.setSizes([actual_top, actual_bottom])
        self._sync_panel_buttons()

    def _toggle_log_panel(self) -> None:
        self._toggle_panel_visibility("log")

    def _on_splitter_moved(self, _pos: int, _index: int) -> None:
        sizes = self._splitter.sizes()
        if len(sizes) == 2:
            if sizes[1] <= 8 and self._bottom_visible:
                self._collapse_bottom_slot(record_height=False)
                return
            self._sync_splitter_top_floor(enforce_sizes=True)
            sizes = self._splitter.sizes()
            if len(sizes) == 2 and sizes[1] >= 40:
                self._saved_bottom_height = sizes[1]
                self._saved_log_height = sizes[1]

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
        labels = ["自动检测"]
        mapping: dict[str, str] = {"自动检测": ""}
        for ip, name in list_adapters():
            lbl = f"{ip} ({name})"
            labels.append(lbl)
            mapping[lbl] = ip
        self._adapter_labels = labels
        self._adapter_map = mapping
        if self._bind_ip and self._bind_ip not in mapping.values():
            log.warning("上次选择的网卡 %s 已不在本机，已切回自动检测", self._bind_ip)
            self._bind_ip = ""

    def _open_adapter_menu(self) -> None:
        if self._running:
            return
        if self._last_adapter_menu_close_ms and (time.monotonic() * 1000.0 - self._last_adapter_menu_close_ms < 350.0):
            self._last_adapter_menu_close_ms = 0.0
            return
        menu = QMenu(self)
        act_ref = menu.addAction("↻ 刷新网卡列表")
        act_ref.triggered.connect(self._on_refresh_adapters_click)
        menu.addSeparator()
        for lbl in self._adapter_labels:
            ip = self._adapter_map[lbl]
            act = menu.addAction(lbl)
            act.setCheckable(True)
            act.setChecked(ip == self._bind_ip)
            act.triggered.connect(lambda _=False, target_ip=ip: self._select_adapter(target_ip))

        def _on_menu_hide() -> None:
            if self._btn_adapter.rect().contains(self._btn_adapter.mapFromGlobal(QCursor.pos())):
                self._last_adapter_menu_close_ms = time.monotonic() * 1000.0
            else:
                self._last_adapter_menu_close_ms = 0.0

        menu.aboutToHide.connect(_on_menu_hide)
        menu.exec(self._btn_adapter.mapToGlobal(QPoint(0, self._btn_adapter.height() + 2)))

    def _on_refresh_adapters_click(self) -> None:
        self._refresh_adapters_data()
        self._sync_receiver_header()
        self._toast.show_message(f"已刷新网卡（共 {len(self._adapter_labels) - 1} 个可用接口）")

    def _select_adapter(self, ip: str) -> None:
        self._bind_ip = ip
        self._config["bind_ip"] = ip
        _save_config(self._config)
        self._sync_receiver_header()

    def _toggle_protocol(self, proto: str) -> None:
        if self._running:
            self._toast.show_message("监听运行中，请先停止再调整协议")
            return
        self._proto_enabled[proto] = not self._proto_enabled[proto]
        self._persist_protocols()
        self._sync_receiver_header()

    def _edit_single_port(self, proto: str) -> None:
        if self._running:
            self._toast.show_message("监听运行中，请先停止再修改端口")
            return
        raw = ask_text(
            self,
            f"修改 {proto.upper()} 端口",
            f"请输入 {proto.upper()} 监听端口（1–65535，默认 {_DEFAULT_PORTS[proto]}）：",
            str(self._proto_ports[proto]),
        )
        if raw is None:
            return
        port = _parse_port(raw)
        if port is None:
            show_notice(self, "提示", "端口号必须是 1–65535 之间的整数")
            return
        self._proto_ports[proto] = port
        self._persist_protocols()
        self._sync_receiver_header()
        self._toast.show_message(f"{proto.upper()} 端口已更新为 {port}")

    def _edit_ports_dialog(self) -> None:
        if self._running:
            return
        dlg = PortsDialog(self._proto_ports, self)
        if dlg.exec() == PortsDialog.Accepted and dlg.result_ports:
            self._proto_ports.update(dlg.result_ports)
            self._persist_protocols()
            self._sync_receiver_header()
            self._toast.show_message("协议端口已保存")

    def _edit_device_name(self) -> None:
        if self._running:
            self._toast.show_message("监听运行中，请先停止再修改设备名")
            return
        val = ask_text(self, "修改设备名称", "手机投屏列表中显示的接收器名称：", self._device_name)
        if val is None:
            return
        self._device_name = val or "screen-mirroring-capture"
        self._config["device_name"] = self._device_name
        _save_config(self._config)
        self._sync_receiver_header()

    def _toggle_continuous_mode(self) -> None:
        self._set_continuous(not self._continuous_event.is_set(), show_toast=True)

    def _set_continuous(self, val: bool, *, show_toast: bool = False) -> None:
        if val:
            self._continuous_event.set()
        else:
            self._continuous_event.clear()
        self._config["continuous"] = bool(val)
        _save_config(self._config)
        self._start_btn.set_continuous(bool(val))
        self._sync_start_btn_tooltip()
        mode_name = "持续捕获" if val else "单次捕获"
        if self._running:
            mode_txt = "持续监听中" if val else "等待投屏"
            bind_ip = self._active_bind_ip or self._bind_ip
            suffix = f" ({bind_ip})" if bind_ip else ""
            self._tray.setToolTip(f"投屏捕获 · {mode_txt}{suffix}")
            self._toast.show_message(f"已切换为{mode_name}模式（立即生效）")
        elif show_toast:
            self._toast.show_message(f"已切换为{mode_name}模式")

    def _sync_start_btn_tooltip(self) -> None:
        cont = self._continuous_event.is_set()
        mode_desc = "持续捕获" if cont else "单次捕获"
        next_desc = "单次捕获" if cont else "持续捕获"
        action = "停止投屏监听" if self._running else "开始投屏监听"
        self._start_btn.setToolTip(f"{action}（当前：{mode_desc}）\n右键切换为{next_desc}")

    def _persist_protocols(self) -> None:
        self._config["protocols"] = {
            p: {"enabled": self._proto_enabled[p], "port": self._proto_ports[p]}
            for p in PROTOCOLS
        }
        _save_config(self._config)

    def _sync_receiver_header(self) -> None:
        self._btn_dev_name.setText(self._device_name)
        if self._bind_ip:
            adapter_text = f"{self._bind_ip} ▾"
        elif self._running and self._active_bind_ip:
            adapter_text = f"{self._active_bind_ip} ▾"
        else:
            adapter_text = "自动检测 ▾"
        self._btn_adapter.setText(adapter_text)
        self._btn_adapter.setEnabled(not self._running)
        self._btn_dev_name.setEnabled(not self._running)

        audio_on = bool(self._config.get("audio_record", False)) and self._proto_enabled.get("airplay", False)
        for proto, chip in self._proto_chips.items():
            chip.set_active(self._proto_enabled[proto])
            chip.set_port(self._proto_ports[proto])
            chip.setEnabled(not self._running)
            if proto == "airplay":
                chip.set_show_mic(audio_on)
            tip = f"{proto.upper()} · 端口 {self._proto_ports[proto]}\n左键开关 · 右键修改端口"
            if proto == "airplay" and audio_on:
                tip += "\n🎙 已开启 AirPlay 音频同步录制"
            chip.setToolTip(tip)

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
        self._refresh_stream_list()
        self._toast.show_message("mpv IPC：" + ("排队追加" if mode == IPC_MODE_QUEUE else "立即替换"))

    def _toggle_ipc_mode(self) -> None:
        cur = _get_ipc_mode(self._config)
        nxt = IPC_MODE_REPLACE if cur == IPC_MODE_QUEUE else IPC_MODE_QUEUE
        self._set_ipc_mode(nxt)

    def _toggle_auto_dedupe(self) -> None:
        nxt = not bool(self._config.get("auto_dedupe", False))
        self._set_cfg("auto_dedupe", nxt)
        self._refresh_stream_list()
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
        self._sync_receiver_header()

    def _toggle_verbose(self, enabled: bool) -> None:
        self._set_cfg("verbose", bool(enabled))
        logging.getLogger().setLevel(logging.DEBUG if enabled else logging.INFO)

    # ── Capture Lifecycle ────────────────────────────────────

    def _toggle_capture(self) -> None:
        if self._running:
            self._stop_capture()
        else:
            self._start_capture()

    def _start_capture(self) -> None:
        protos = [p for p in PROTOCOLS if self._proto_enabled[p]]
        if not protos:
            show_notice(self, "提示", "请至少启用一个协议（DLNA / AirPlay / Cast）")
            return

        used: dict[int, str] = {}
        for p in protos:
            port = self._proto_ports[p]
            if port in used:
                show_notice(self, "端口冲突", f"{used[port].upper()} 与 {p.upper()} 端口冲突（均为 {port}），请修改")
                return
            used[port] = p

        audio_output = None
        if self._config.get("audio_record", False):
            if "airplay" not in protos:
                show_notice(self, "提示", "录制 AirPlay 音频需要启用 AirPlay 协议")
                return
            folder = (self._config.get("audio_output") or self._config.get("save_dir") or "").strip()
            if not folder:
                folder = str(Path.home() / "Videos" / "ScreenMirroringCapture")
            try:
                Path(folder).mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                show_notice(self, "提示", f"无法创建音频保存目录：{exc}")
                return
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            audio_output = str(Path(folder) / f"airplay_audio_{stamp}.aac")

        explicit_bind_ip = self._bind_ip or None
        log.info(
            "启动监听：设备=%s  IP=%s  协议=%s",
            self._device_name,
            explicit_bind_ip or "自动检测",
            ",".join(protos),
        )

        self._stop_event.clear()
        self._start_error = ""
        self._active_bind_ip = ""
        self._capture_count = 0
        self._running = True
        self._start_btn.set_mode("working")
        self._tray.setToolTip("投屏捕获 · 正在启动…")
        self._tray_act_toggle.setText("停止监听")
        self._sync_receiver_header()

        ports = dict(self._proto_ports)
        device_name = self._device_name
        dlna_port = ports.get("dlna", _DEFAULT_PORTS["dlna"])
        airplay_port = ports.get("airplay", _DEFAULT_PORTS["airplay"])
        cast_port = ports.get("cast", _DEFAULT_PORTS["cast"])

        def worker() -> None:
            try:
                def on_url(url: str) -> None:
                    self._bridge.urlCaptured.emit(url)

                def on_started(bound_ip: str, started_protos: list[str]) -> None:
                    log.info(
                        "监听已就绪：设备=%s  IP=%s  协议=%s",
                        device_name,
                        bound_ip,
                        ",".join(started_protos),
                    )
                    self._bridge.captureReady.emit(bound_ip)

                capture(
                    name=device_name,
                    port=dlna_port,
                    airplay_port=airplay_port,
                    cast_port=cast_port,
                    protocols=protos,
                    bind_ip=explicit_bind_ip,
                    stop_event=self._stop_event,
                    on_url=on_url,
                    on_started=on_started,
                    audio_output=audio_output,
                    continuous=self._continuous_event.is_set,
                )
            except Exception as exc:
                log.error("捕获服务启动/运行异常: %s", exc)
                self._bridge.captureFailed.emit(str(exc))
            finally:
                self._bridge.captureStopped.emit()

        self._capture_thread = threading.Thread(target=worker, daemon=True)
        self._capture_thread.start()

    def _stop_capture(self) -> None:
        self._stop_event.set()
        self._start_btn.set_mode("working")

    def _on_capture_ready(self, bind_ip: str) -> None:
        if not self._running:
            return
        self._active_bind_ip = bind_ip
        self._start_btn.set_mode("running")
        self._sync_start_btn_tooltip()
        mode_txt = "持续监听中" if self._continuous_event.is_set() else "等待投屏"
        self._tray.setToolTip(f"投屏捕获 · {mode_txt} ({bind_ip})")
        self._sync_receiver_header()

    def _on_capture_failed(self, err: str) -> None:
        self._start_error = err

    def _on_capture_stopped(self) -> None:
        self._running = False
        self._active_bind_ip = ""
        self._start_btn.set_mode("idle")
        self._sync_start_btn_tooltip()
        self._tray_act_toggle.setText("开始监听")
        if self._start_error:
            self._tray.setToolTip("投屏捕获 · 启动失败")
            self._toast.show_message(f"启动失败：{self._start_error}")
        else:
            self._tray.setToolTip("投屏捕获 · 未监听")
        self._sync_receiver_header()

    def _on_url_captured(self, url: str) -> None:
        self._capture_count += 1
        self._load_url_to_ui(url, record_history=True)
        self._toast.show_message("捕获到新的视频流")
        if self._effective_auto_play_player():
            self._try_auto_play(url)

    # ── Hero Stream Workbench & Probing ──────────────────────

    def _load_url_to_ui(self, url: str, *, record_history: bool, remark: str = "", selected_uid: str = "") -> None:
        self._current_url = url
        self._current_remark = remark
        self._selected_uid = selected_uid
        self._stream_duration = None
        self._url_edit.setText(url)
        self._url_edit.setToolTip(wrap_url_lines(url))

        if record_history:
            info = self._stream_info_cache.get(url, {})
            _add_history_record(url, info, remark=remark)
            self._history_records = _load_history()
            item = self._append_to_playlist(url, remark)
            if item is not None:
                self._selected_uid = str(item.get("uid", ""))

        self._sync_hero_state()
        if record_history:
            self._refresh_stream_list()
        else:
            self._stream_list.set_selected_url(url, uid=self._selected_uid)
        self._probe_url_async(url)

    def _sync_hero_state(self) -> None:
        has_url = bool(self._current_url)
        can_record = has_url and not self._recording
        self._btn_copy.setEnabled(has_url)
        self._btn_record.setEnabled(can_record)
        self._lbl_stream_info.set_record_enabled(can_record)
        self._meta_row_widget.setVisible(has_url)

        if has_url:
            cached = self._stream_info_cache.get(self._current_url)
            if cached:
                self._lbl_stream_info.setText(_format_stream_summary(cached))
                self._lbl_stream_info.setVisible(True)
            else:
                self._lbl_stream_info.setText("探测流信息…")
                self._lbl_stream_info.setVisible(True)
        self._sync_splitter_top_floor(enforce_sizes=True)

        can_play = has_url or bool(self._playlist_urls)
        for i in range(self._players_layout.count()):
            w = self._players_layout.itemAt(i).widget()
            if w is None:
                continue
            if isinstance(w, PlayerIconButton):
                w.setEnabled(True)
                w.set_playable(can_play)
            else:
                w.setEnabled(True if w.property("always_enabled") else can_play)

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
        if not url:
            return
        cached = self._probe_service.get_cached(url)
        if cached is not None:
            self._stream_duration = cached.get("duration_sec")
            self._sync_hero_state()
            return
        self._probe_service.probe_async(
            url,
            lambda u, info, seq: self._bridge.streamInfoReady.emit(u, info, seq),
        )

    def _on_stream_info_ready(self, url: str, info: dict, seq: int) -> None:
        is_current, cached_updated, has_error = self._probe_service.commit_result(url, info, seq)
        if cached_updated:
            # Sync metadata into playlist and history
            for entry in self._playlist_urls:
                if entry.get("url") == url:
                    for k in _META_FIELDS:
                        if info.get(k):
                            entry[k] = info[k]
            with _HISTORY_LOCK:
                records = _load_history()
                changed = False
                for rec in reversed(records):
                    if rec.get("url") == url:
                        for k in _META_FIELDS:
                            if info.get(k):
                                rec[k] = info[k]
                        changed = True
                        break
                if changed:
                    _save_history(records)
                    self._history_records = records
            self._refresh_stream_list()

        if is_current and url == self._current_url:
            if has_error:
                self._stream_duration = None
                self._lbl_stream_info.setText(_format_stream_summary(info))
            elif info:
                self._stream_duration = info.get("duration_sec")
                self._lbl_stream_info.setText(_format_stream_summary(info))
            else:
                self._stream_duration = None
                self._lbl_stream_info.setText("实时流 / 未知格式")
            self._sync_splitter_top_floor(enforce_sizes=True)

    # ── Remark Persistence ───────────────────────────────────

    def _update_remark_everywhere(self, url: str, remark: str, record_id: int | None = None) -> None:
        if url == self._current_url:
            self._current_remark = remark
        for entry in self._playlist_urls:
            if entry.get("url") == url:
                entry["remark"] = remark
        with _HISTORY_LOCK:
            records = _load_history()
            for rec in reversed(records):
                if (record_id is not None and rec.get("id") == record_id) or (record_id is None and rec.get("url") == url):
                    rec["remark"] = remark
                    break
            _save_history(records)
            self._history_records = records
        self._sync_hero_state()
        self._refresh_stream_list()

    # ── Stream List Callbacks ────────────────────────────────

    def _refresh_stream_list(self) -> None:
        self._stream_list.set_data(
            queue_items=self._playlist_urls,
            history_items=self._history_records,
            selected_url=self._current_url,
            selected_uid=self._selected_uid,
            player_names=list(self._config.get("players", {}).keys()),
            ipc_mode=_get_ipc_mode(self._config),
            auto_dedupe=bool(self._config.get("auto_dedupe", False)),
        )

    def _on_list_item_selected(self, item: dict, is_history: bool) -> None:
        url = item.get("url", "")
        if not url:
            return
        uid = _item_uid(item, is_history=is_history)
        self._load_url_to_ui(url, record_history=False, remark=item.get("remark", ""), selected_uid=uid)

    def _on_list_item_play(self, item: dict) -> None:
        url = item.get("url", "")
        if not url:
            return
        players = list(self._config.get("players", {}).keys())
        target = self._config.get("auto_play_player", "")
        if target not in players:
            target = players[0] if players else ""
        if not target:
            self._copy_text(url, "未配置播放器，已复制链接")
            return
        self._play_single_url(target, url)

    def _on_list_item_record(self, item: dict) -> None:
        url = item.get("url", "")
        if not url:
            return
        self._load_url_to_ui(url, record_history=False, remark=item.get("remark", ""))
        self._on_record_click()

    def _on_list_item_remark(self, item: dict, is_history: bool) -> None:
        val = ask_text(self, "修改备注", "请输入新的备注内容：", item.get("remark", ""))
        if val is None:
            return
        self._update_remark_everywhere(item.get("url", ""), val, record_id=item.get("id") if is_history else None)
        self._toast.show_message("备注已更新")

    def _on_history_add_to_queue(self, item: dict) -> None:
        self._append_to_playlist(item.get("url", ""), item.get("remark", ""))
        self._refresh_stream_list()
        self._sync_hero_state()
        self._toast.show_message("已加入本次队列")

    def _on_list_item_delete(self, item: dict, is_history: bool) -> None:
        label = (item.get("remark") or "").strip() or (item.get("url") or "").strip()
        if "://" in label:
            label = wrap_url_lines(label, width=48, max_lines=3)
        elif len(label) > 64:
            label = label[:42] + "…" + label[-18:]
        title = "删除历史记录" if is_history else "删除队列项"
        msg = (
            f"确定要删除这条捕获历史吗？\n{label}"
            if is_history
            else f"确定要从本次队列中移除这条链接吗？\n{label}"
        )
        if not ask_yes_no(self, title, msg, danger=True):
            return
        if is_history:
            rec_id = item.get("id")
            with _HISTORY_LOCK:
                if rec_id is not None:
                    records = [r for r in _load_history() if r.get("id") != rec_id]
                else:
                    uid = item.get("uid")
                    records = [r for r in _load_history() if (uid is None or r.get("uid") != uid)]
                _save_history(records)
                self._history_records = records
        else:
            uid = item.get("uid")
            if uid is not None and str(uid) != "":
                self._playlist_urls = [e for e in self._playlist_urls if e.get("uid") != uid]
            else:
                self._playlist_urls = [e for e in self._playlist_urls if e is not item]
            self._write_playlist()
        self._refresh_stream_list()
        self._sync_hero_state()

    def _dedupe_queue(self) -> None:
        seen: set[str] = set()
        out = []
        for e in self._playlist_urls:
            u = e.get("url", "")
            if u not in seen:
                seen.add(u)
                out.append(e)
        removed = len(self._playlist_urls) - len(out)
        if removed == 0:
            self._toast.show_message("队列中无重复项")
            return
        self._playlist_urls = out
        self._write_playlist()
        self._refresh_stream_list()
        self._toast.show_message(f"已移除 {removed} 条重复链接")

    def _clear_list(self, is_history: bool) -> None:
        if is_history:
            if not self._history_records:
                return
            if not ask_yes_no(self, "清空历史", "确定要清空全部捕获历史吗？", danger=True):
                return
            with _HISTORY_LOCK:
                _save_history([])
                self._history_records = []
            self._refresh_stream_list()
            self._toast.show_message("捕获历史已清空")
        else:
            if not self._playlist_urls:
                return
            if not ask_yes_no(
                self,
                "清空队列",
                f"确定要清空本次队列中的全部 {len(self._playlist_urls)} 条链接吗？",
                danger=True,
            ):
                return
            self._stop_player()
            self._playlist_urls.clear()
            self._refresh_stream_list()
            self._sync_hero_state()
            self._toast.show_message("本次队列已清空")

    # ── Players & mpv IPC ────────────────────────────────────

    def _resolve_player_icon(self, player_entry) -> QIcon:
        raw_path = _get_player_path(player_entry).strip()
        icon_path = _get_player_icon(player_entry).strip()
        key = (raw_path, icon_path)
        if key in self._player_icon_cache:
            return self._player_icon_cache[key]
        icon = resolve_player_icon(raw_path, icon_path, size=32)
        self._player_icon_cache[key] = icon
        return icon

    def _refresh_player_buttons(self) -> None:
        self._drag_player_btn = None
        self._drag_initial_order = []
        while self._players_layout.count():
            child = self._players_layout.takeAt(0)
            w = child.widget()
            if w is not None:
                w.deleteLater()

        players = self._config.get("players", {})
        auto_target = self._effective_auto_play_player()

        container = self._players_area.content_widget
        for name, entry in players.items():
            is_auto = name == auto_target
            btn = PlayerIconButton(
                self._resolve_player_icon(entry),
                size=34,
                active=is_auto,
                player_name=name,
                parent=container,
            )
            tip = (
                f"{name}（自动播放已开启）\n左键播放 · 长按拖动排序 · 右键取消自动播放/编辑/删除"
                if is_auto
                else f"{name}\n左键播放 · 长按拖动排序 · 右键设为自动播放/编辑/删除"
            )
            btn.setToolTip(tip)
            btn.clicked.connect(lambda _=False, n=name: self._on_player_btn_click(n))
            btn.rightClicked.connect(lambda pos, n=name: self._show_player_context_menu(n, pos))
            btn.dragStarted.connect(self._on_player_drag_started)
            btn.dragMoved.connect(self._on_player_drag_moved)
            btn.dragFinished.connect(self._on_player_drag_finished)
            self._players_layout.addWidget(btn)
            btn.show()

        if players:
            btn_add_icon = AddPlayerButton(size=34, parent=container)
            btn_add_icon.setToolTip("添加播放器")
            btn_add_icon.setProperty("always_enabled", True)
            btn_add_icon.clicked.connect(self._add_player_inline)
            self._players_layout.addWidget(btn_add_icon)
            btn_add_icon.show()
        else:
            btn_add = RoundButton("+ 添加播放器", variant="subtle", height=26, parent=container)
            btn_add.setIcon(make_vector_icon("player", size=14, color=TEXT_BUTTON))
            btn_add.setIconSize(QSize(14, 14))
            btn_add.setProperty("always_enabled", True)
            btn_add.clicked.connect(self._add_player_inline)
            self._players_layout.addWidget(btn_add)
            btn_add.show()

        self._players_area.sync_height()
        QTimer.singleShot(0, self._players_area.sync_height)
        self._sync_hero_state()

    def _current_player_button_names(self) -> list[str]:
        names: list[str] = []
        for i in range(self._players_layout.count()):
            w = self._players_layout.itemAt(i).widget()
            if isinstance(w, PlayerIconButton) and w.player_name:
                names.append(w.player_name)
        return names

    def _on_player_drag_started(self, btn: PlayerIconButton, _global_pos: QPointF) -> None:
        self._drag_player_btn = btn
        self._drag_initial_order = self._current_player_button_names()

    def _on_player_drag_moved(self, btn: PlayerIconButton, global_pos: QPointF) -> None:
        if btn is not self._drag_player_btn:
            return
        btns = [
            w
            for i in range(self._players_layout.count())
            if isinstance(w := self._players_layout.itemAt(i).widget(), PlayerIconButton)
        ]
        if btn not in btns or len(btns) < 2:
            return

        # Auto-scroll vertically if dragging near top/bottom edge with >2 rows
        vbar = self._players_area.verticalScrollBar()
        if vbar is not None and vbar.maximum() > 0:
            vp_pos = self._players_area.viewport().mapFromGlobal(global_pos.toPoint())
            vp_h = self._players_area.viewport().height()
            if vp_pos.y() < 12:
                vbar.setValue(vbar.value() - 10)
            elif vp_pos.y() > vp_h - 12:
                vbar.setValue(vbar.value() + 10)

        cur_idx = btns.index(btn)
        local_pos = self._players_area.content_widget.mapFromGlobal(global_pos.toPoint())
        lx, ly = local_pos.x(), local_pos.y()
        min_cy = min(w.geometry().center().y() for w in btns)
        max_cy = max(w.geometry().center().y() for w in btns)
        clamped_y = max(min_cy, min(max_cy, ly))

        target_idx = 0
        for w in btns:
            if w is btn:
                continue
            g = w.geometry()
            if g.bottom() + 2 < clamped_y:
                target_idx += 1
            elif g.top() - 3 <= clamped_y <= g.bottom() + 2 and g.center().x() < lx:
                target_idx += 1

        if target_idx != cur_idx:
            self._players_layout.moveWidget(btn, target_idx)
            self._players_area.sync_height()

    def _on_player_drag_finished(self, btn: PlayerIconButton, _global_pos: QPointF) -> None:
        if btn is not self._drag_player_btn:
            return
        self._drag_player_btn = None
        new_order = self._current_player_button_names()
        initial_order = self._drag_initial_order
        self._drag_initial_order = []
        if not new_order or new_order == initial_order:
            return
        players = self._config.get("players", {})
        ordered = {k: players[k] for k in new_order if k in players}
        for k, v in players.items():
            if k not in ordered:
                ordered[k] = v
        self._config["players"] = ordered
        _save_config(self._config)
        self._refresh_stream_list()
        self._toast.show_message("已保存播放器顺序")

    def _show_player_context_menu(self, player_name: str, global_pos: QPointF) -> None:
        players = self._config.get("players", {})
        if player_name not in players:
            return
        menu = QMenu(self)
        act_edit = menu.addAction("编辑播放器…")
        is_auto_target = self._effective_auto_play_player() == player_name
        act_auto = menu.addAction("取消自动播放" if is_auto_target else "设为自动播放目标")
        menu.addSeparator()
        act_del = menu.addAction("删除播放器")

        chosen = menu.exec(global_pos.toPoint())
        if chosen is act_edit:
            self._edit_player_inline(player_name)
        elif chosen is act_auto:
            self._set_auto_play_player("" if is_auto_target else player_name)
        elif chosen is act_del:
            self._delete_player_inline(player_name)

    def _add_player_inline(self) -> None:
        dlg = _PlayerEditDialog("添加播放器", parent=self)
        if dlg.exec() == _PlayerEditDialog.Accepted and dlg.result_data:
            name, path, ap, mp, icon_path = dlg.result_data
            entry = {"path": path, "protocol": ap, "manual_protocol": mp}
            if icon_path:
                entry["icon"] = icon_path
            players = self._config.setdefault("players", {})
            players[name] = entry
            _save_config(self._config)
            self._on_players_changed()
            self._toast.show_message(f"已添加播放器：{name}")

    def _edit_player_inline(self, old_name: str) -> None:
        players = self._config.setdefault("players", {})
        if old_name not in players:
            return
        entry = players[old_name]
        dlg = _PlayerEditDialog(
            "编辑播放器",
            name=old_name,
            path=_get_player_path(entry),
            auto_proto=_get_player_protocol(entry),
            manual_proto=_get_player_manual_protocol(entry),
            icon_path=_get_player_icon(entry),
            parent=self,
        )
        if dlg.exec() == _PlayerEditDialog.Accepted and dlg.result_data:
            new_name, path, ap, mp, icon_path = dlg.result_data
            updated = {"path": path, "protocol": ap, "manual_protocol": mp}
            if icon_path:
                updated["icon"] = icon_path
            new_dict = {}
            for k, v in players.items():
                if k == old_name:
                    new_dict[new_name] = updated
                elif k != new_name:
                    new_dict[k] = v
            players.clear()
            players.update(new_dict)
            if self._config.get("auto_play_player") == old_name:
                self._config["auto_play_player"] = new_name
            _save_config(self._config)
            self._on_players_changed()
            self._toast.show_message(f"已更新播放器：{new_name}")

    def _delete_player_inline(self, player_name: str) -> None:
        players = self._config.setdefault("players", {})
        if player_name not in players:
            return
        if not ask_yes_no(self, "删除播放器", f"确定要删除播放器「{player_name}」吗？", danger=True):
            return
        players.pop(player_name, None)
        if self._config.get("auto_play_player") == player_name:
            self._config["auto_play_player"] = ""
            self._config["auto_play"] = False
        _save_config(self._config)
        self._on_players_changed()
        self._toast.show_message(f"已删除播放器：{player_name}")

    def _on_players_changed(self) -> None:
        self._player_icon_cache.clear()
        self._refresh_player_buttons()
        self._refresh_stream_list()

    def _on_player_btn_click(self, player_name: str) -> None:
        if not self._player_service.allow_manual_click(self._config):
            return
        url = self._current_url or (self._playlist_urls[0]["url"] if self._playlist_urls else "")
        if not url:
            return
        if not self._launch_player(player_name, url, manual=True):
            show_notice(self, "启动失败", f"未能启动播放器 {player_name}，请检查路径配置", kind="error")

    def _try_auto_play(self, url: str) -> None:
        if not self._player_service.allow_auto_play(url):
            return
        player = self._effective_auto_play_player()
        if player:
            self._launch_player(player, url, manual=False)

    def _launch_player(self, player_name: str, url: str, *, manual: bool) -> bool:
        if not (self._config.get("auto_dedupe", False) and any(i["url"] == url for i in self._playlist_urls)):
            self._append_to_playlist(url)
            self._refresh_stream_list()
        return self._player_service.launch(
            self._config,
            player_name,
            url,
            self._playlist_urls,
            manual=manual,
        )

    def _play_single_url(self, player_name: str, url: str) -> bool:
        ok, reason = self._player_service.play_single(self._config, player_name, url)
        if not ok and reason == "executable_not_found":
            show_notice(self, "提示", f"未找到播放器 {player_name}，请检查路径")
        return ok

    def _on_mpv_exited(self, gen: int) -> None:
        self._player_service.on_mpv_exited(gen)

    def _stop_player(self) -> None:
        self._player_service.stop_all()

    def _append_to_playlist(self, url: str, remark: str = "") -> dict | None:
        if not url:
            return None
        cached = self._stream_info_cache.get(url)
        item = _make_playlist_item(url, remark=remark, info=cached)
        self._next_queue_uid += 1
        item["uid"] = f"q:{self._next_queue_uid}"
        self._playlist_urls.append(item)
        return item

    def _write_playlist(self) -> None:
        self._player_service.write_playlist(self._playlist_urls)

    # ── Recording ────────────────────────────────────────────

    def _on_record_click(self) -> None:
        if not self._current_url or self._recording:
            return
        ffmpeg = _find_tool("ffmpeg")
        if not ffmpeg:
            show_notice(self, "未找到 ffmpeg", "录制功能需要 ffmpeg，请将其放入 PATH 或播放器同目录", kind="error")
            return
        save_dir = self._config.get("save_dir", "") or str(Path.home() / "Videos")
        dlg = RecordDialog(self, self._current_url, save_dir, self._stream_duration)
        if dlg.exec() == RecordDialog.Accepted and dlg.result_tuple:
            rec_url, output, duration = dlg.result_tuple
            self._start_recording(rec_url, output, duration, ffmpeg)

    def _start_recording(self, url: str, output: str, duration: float | None, ffmpeg: str) -> None:
        self._btn_record.setEnabled(False)
        self._lbl_stream_info.set_record_enabled(False)
        self._btn_open_rec_dir.setVisible(False)
        self._btn_stop_rec.setVisible(True)
        self._rec_progress.setRange(0, 100 if (duration and duration > 0) else 0)
        self._rec_progress.setValue(0)
        self._lbl_rec_info.setStyleSheet(f"color: {TEXT_PRIMARY}; background: transparent;")
        self._lbl_rec_info.setText(f"正在录制 → {Path(output).name}")
        self._rec_strip.setVisible(True)
        self._sync_splitter_top_floor(enforce_sizes=True)

        try:
            self._recorder_service.start(
                url,
                output,
                duration,
                ffmpeg,
                on_progress=lambda text, pct: self._bridge.recordProgress.emit(text, pct),
                on_finished=lambda ok, msg, out: self._bridge.recordFinished.emit(ok, msg, out),
                popen_fn=subprocess.Popen,
            )
        except OSError as exc:
            self._btn_record.setEnabled(bool(self._current_url))
            self._lbl_stream_info.set_record_enabled(bool(self._current_url))
            self._rec_strip.setVisible(False)
            self._sync_splitter_top_floor(enforce_sizes=True)
            show_notice(self, "录制失败", f"无法创建输出目录：{exc}", kind="error")

    def _on_record_progress(self, text: str, pct: int) -> None:
        self._lbl_rec_info.setText(text)
        if pct >= 0:
            self._rec_progress.setRange(0, 100)
            self._rec_progress.setValue(pct)

    def _on_record_finished(self, ok: bool, msg: str, _output: str) -> None:
        self._btn_stop_rec.setVisible(False)
        self._btn_open_rec_dir.setVisible(ok)
        self._rec_progress.setRange(0, 100)
        self._rec_progress.setValue(100 if ok else 0)
        self._lbl_rec_info.setText(msg)
        self._lbl_rec_info.setStyleSheet(f"color: {SUCCESS if ok else ERROR}; background: transparent;")
        self._history_records = _load_history()
        self._refresh_stream_list()
        self._sync_hero_state()
        self._toast.show_message("录制已完成" if ok else "录制失败")

    def _stop_recording(self) -> None:
        if self._recorder_service.stop_async():
            self._lbl_rec_info.setText("正在停止录制并封装文件…")

    def _open_recorded_folder(self) -> None:
        last_path = self._recorder_service.last_output_path
        if not last_path:
            return
        p = Path(last_path)
        if sys.platform == "win32":
            if p.exists():
                subprocess.Popen(["explorer", "/select,", str(p)])
            elif p.parent.is_dir():
                os.startfile(str(p.parent))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            if p.exists():
                subprocess.Popen(["open", "-R", str(p)])
            elif p.parent.is_dir():
                subprocess.Popen(["open", str(p.parent)])
        else:
            target = p.parent if p.parent.is_dir() else (p if p.is_dir() else None)
            if target is not None:
                subprocess.Popen(["xdg-open", str(target)])

    # ── Clipboard & Shutdown ─────────────────────────────────

    def _copy_text(self, text: str, toast: str) -> None:
        if not text:
            return
        QApplication.clipboard().setText(text)
        self._toast.show_message(toast)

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
