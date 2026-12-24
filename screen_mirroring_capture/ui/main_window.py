"""MainWindow: Media Stream Workbench UI for screen-mirroring-capture (PySide6)."""

from __future__ import annotations

import faulthandler
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, QPoint, QPointF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QProgressBar,
    QSizePolicy,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from .. import PROTOCOLS, capture
from ..media import (
    _NO_WINDOW,
    _build_record_cmd,
    _format_duration,
    _format_size,
    _format_stream_info,
    _get_stream_info,
    _log_stderr,
    _make_playlist_item,
    _parse_ffmpeg_progress,
    _parse_stream_info,
    _parse_time_to_seconds,
)
from ..net import get_lan_ip, list_adapters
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
    _find_player_executable,
    _find_tool,
    _get_ipc_mode,
    _get_player_manual_protocol,
    _get_player_path,
    _get_player_protocol,
    _load_config,
    _load_history,
    _mark_history_record,
    _merge_session_to_history,
    _parse_port,
    _save_config,
    _save_history,
)
from .controls import (
    CardFrame,
    IconButton,
    ModeChip,
    ProtocolChip,
    RoundButton,
    RunNoteLabel,
    SeamSplitter,
    StartButton,
    ToastOverlay,
)
from .dialogs import PlayerDialog, PortsDialog, RecordDialog, ask_text, ask_yes_no, show_notice
from .flyout import SettingsFlyout, _clamp_to_screen
from .frameless import FramelessWindow, GlobalInteractionFilter
from .log_panel import LogPanel, QtLogHandler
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
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    WARNING,
    app_icon,
    build_app_stylesheet,
    ui_font,
)

APP_TITLE = "投屏捕获 · screen-mirroring-capture"
log = logging.getLogger(__name__)

_PLAYLIST_STEMS = ("vlc", "mpv", "mpc-hc", "mpc-hc64", "mpc-be", "mpc-be64", "potplayer", "potplayermini64")
_WIDE_THRESHOLD = 820


def _format_stream_summary(info: dict) -> str:
    """Format parsed stream info (or error dict) into a single display line."""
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
        self.resize(560, 640)
        self.setMinimumSize(460, 420)

        self._config: dict = _load_config()
        self._running = False
        self._recording = False
        self._record_stop_requested = False
        self._closing = False
        self._quitting = False
        self._start_error = ""

        self._stop_event = threading.Event()
        self._capture_thread: threading.Thread | None = None
        self._record_proc: subprocess.Popen | None = None
        self._last_recorded_path: str = ""
        self._player_proc: subprocess.Popen | None = None
        self._manual_player_procs: list[subprocess.Popen] = []
        self._mpv_generation = 0
        self._ipc_pipe = ""
        self._last_manual_click_time = 0.0
        self._auto_play_last_url = ""
        self._auto_play_last_ts = 0.0

        self._current_url = ""
        self._current_remark = ""
        self._selected_uid = ""
        self._next_queue_uid = 0
        self._stream_duration: float | None = None
        self._stream_info_cache: dict[str, dict] = {}
        self._probe_pending: set[str] = set()
        self._probe_seq = 0
        self._capture_count = 0

        self._playlist_path: Path | None = None
        self._playlist_urls: list[dict] = []
        self._history_records: list[dict] = _load_history()

        self._adapter_map: dict[str, str] = {}
        self._adapter_labels: list[str] = []
        self._bind_ip: str = self._config.get("bind_ip", "")
        self._device_name: str = self._config.get("device_name", "screen-mirroring-capture")

        self._proto_enabled: dict[str, bool] = {}
        self._proto_ports: dict[str, int] = {}
        saved_protos = self._config.get("protocols", {})
        for proto in PROTOCOLS:
            pc = saved_protos.get(proto, {})
            self._proto_enabled[proto] = bool(pc.get("enabled", True))
            self._proto_ports[proto] = _parse_port(pc.get("port", _DEFAULT_PORTS[proto])) or _DEFAULT_PORTS[proto]

        self._is_wide_layout = False
        self._log_visible = True
        self._saved_log_height = 150
        self._flyout: SettingsFlyout | None = None
        self._last_flyout_close_ms = 0.0
        self._log_handler: QtLogHandler | None = None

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

        self._btn_log_toggle = IconButton("log_off", size=26, icon_size=13, parent=self.title_bar)
        self._btn_log_toggle.setToolTip("收起底部日志面板")
        self._btn_log_toggle.clicked.connect(self._toggle_log_panel)
        self.title_bar.add_action_widget(self._btn_log_toggle)

        self._btn_players = IconButton("settings_gear", size=26, icon_size=13, parent=self.title_bar)
        self._btn_players.setToolTip("播放器管理")
        self._btn_players.clicked.connect(self._open_player_dialog)
        self.title_bar.add_action_widget(self._btn_players)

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
        top_pane.setStyleSheet(f"background-color: {BG_SURFACE};")
        top_lay = QVBoxLayout(top_pane)
        top_lay.setContentsMargins(10, 4, 10, 6)
        top_lay.setSpacing(8)

        # 1) Receiver Control Header (tailored for screen-casting receiver)
        top_lay.addWidget(self._build_receiver_header(top_pane))

        # 2) Responsive Workbench Area (1-col vertical <820px, 2-col horizontal >=820px)
        self._workbench_host = QWidget(top_pane)
        self._workbench_host.setStyleSheet("background: transparent;")
        self._workbench_grid = QGridLayout(self._workbench_host)
        self._workbench_grid.setContentsMargins(0, 0, 0, 0)
        self._workbench_grid.setHorizontalSpacing(8)
        self._workbench_grid.setVerticalSpacing(8)

        self._hero_card = self._build_hero_card(self._workbench_host)
        self._stream_list = StreamListPanel(self._workbench_host)
        self._stream_list.itemSelected.connect(self._on_list_item_selected)
        self._stream_list.playItem.connect(self._on_list_item_play)
        self._stream_list.playItemWithPlayer.connect(lambda n, it: self._play_single_url(n, it.get("url", "")))
        self._stream_list.copyItem.connect(lambda it: self._copy_text(it.get("url", ""), "已复制链接"))
        self._stream_list.recordItem.connect(self._on_list_item_record)
        self._stream_list.remarkItem.connect(self._on_list_item_remark)
        self._stream_list.addToQueue.connect(self._on_history_add_to_queue)
        self._stream_list.deleteItem.connect(self._on_list_item_delete)
        self._stream_list.dedupeQueueRequested.connect(self._dedupe_queue)
        self._stream_list.toggleIpcModeRequested.connect(self._toggle_ipc_mode)
        self._stream_list.clearRequested.connect(self._clear_list)

        self._apply_workbench_layout(wide=False)
        top_lay.addWidget(self._workbench_host, 1)

        self._splitter.addWidget(top_pane)

        # 3) Bottom collapsible log panel
        self._log_panel = LogPanel(self._splitter)
        self._log_panel.clearRequested.connect(self._on_clear_log_requested)
        self._splitter.addWidget(self._log_panel)
        self._splitter.setStretchFactor(0, 4)
        self._splitter.setStretchFactor(1, 1)
        self._splitter.setSizes([460, self._saved_log_height])

    def _build_receiver_header(self, parent: QWidget) -> QWidget:
        box = QWidget(parent)
        box.setStyleSheet("background: transparent;")
        lay = QHBoxLayout(box)
        lay.setContentsMargins(2, 0, 2, 2)
        lay.setSpacing(10)

        self._start_btn = StartButton(size=38, parent=box)
        self._start_btn.setToolTip("开始/停止投屏监听")
        self._start_btn.clicked.connect(self._toggle_capture)
        lay.addWidget(self._start_btn)

        # Two compact receiver status lines
        info_col = QVBoxLayout()
        info_col.setContentsMargins(0, 0, 0, 0)
        info_col.setSpacing(3)

        # Line 1: dynamic status + clickable device name
        line1 = QHBoxLayout()
        line1.setContentsMargins(0, 0, 0, 0)
        line1.setSpacing(6)
        self._status_note = RunNoteLabel("已停止", TEXT_SECONDARY, box)
        line1.addWidget(self._status_note, 1)

        self._btn_dev_name = RoundButton(self._device_name, variant="subtle", height=20, parent=box)
        self._btn_dev_name.setToolTip("当前伪装设备名（点击修改）")
        self._btn_dev_name.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {TEXT_SECONDARY}; border: none; "
            f"border-radius: 5px; padding: 0 5px; font-size: 8.3pt; }}"
            f"QPushButton:hover {{ background-color: rgba(0,0,0,0.05); color: {TEXT_PRIMARY}; }}"
        )
        self._btn_dev_name.clicked.connect(self._edit_device_name)
        line1.addWidget(self._btn_dev_name)
        info_col.addLayout(line1)

        # Line 2: adapter selector pill + protocol chips
        line2 = QHBoxLayout()
        line2.setContentsMargins(0, 0, 0, 0)
        line2.setSpacing(5)

        self._btn_adapter = RoundButton("自动检测 ▾", variant="outline", height=22, parent=box)
        self._btn_adapter.setToolTip("点击切换监听网卡或刷新网络适配器")
        self._btn_adapter.setStyleSheet(
            f"QPushButton {{ background-color: #FFFFFF; color: {TEXT_SECONDARY}; "
            f"border: 1px solid {BORDER_COLOR}; border-radius: {RADIUS_SM}px; padding: 0 7px; font-size: 8.2pt; }}"
            f"QPushButton:hover {{ border-color: #AEB6C2; color: {TEXT_PRIMARY}; }}"
            f"QPushButton:disabled {{ background-color: #F4F5F7; color: #A0A0A0; }}"
        )
        self._btn_adapter.clicked.connect(self._open_adapter_menu)
        line2.addWidget(self._btn_adapter)

        self._proto_chips: dict[str, ProtocolChip] = {}
        labels = {"dlna": "DLNA", "airplay": "AirPlay", "cast": "Cast"}
        for proto in PROTOCOLS:
            chip = ProtocolChip(labels[proto], self._proto_ports[proto], active=self._proto_enabled[proto], parent=box)
            chip.clicked.connect(lambda _=False, p=proto: self._toggle_protocol(p))
            chip.rightClicked.connect(lambda _pos, p=proto: self._edit_single_port(p))
            line2.addWidget(chip)
            self._proto_chips[proto] = chip

        line2.addStretch(1)
        info_col.addLayout(line2)
        lay.addLayout(info_col, 1)

        # Right: persisted continuous capture mode pill
        self._continuous_chip = ModeChip(
            "∞ 持续",
            checked=bool(self._config.get("continuous", False)),
            height=26,
            parent=box,
        )
        self._continuous_chip.setToolTip("持续捕获模式：抓到流后不自动停止监听，适合连续投屏")
        self._continuous_chip.clicked.connect(self._on_continuous_toggled)
        lay.addWidget(self._continuous_chip)

        return box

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

        # Row 2: Stream metadata pills + inline editable remark (hidden when no URL)
        self._meta_row_widget = QWidget(card)
        self._meta_row_widget.setStyleSheet("background: transparent;")
        meta_lay = QHBoxLayout(self._meta_row_widget)
        meta_lay.setContentsMargins(0, 0, 0, 0)
        meta_lay.setSpacing(6)

        self._lbl_stream_info = QLabel("", self._meta_row_widget)
        self._lbl_stream_info.setFont(ui_font(8.3))
        self._lbl_stream_info.setStyleSheet(
            f"color: {ACCENT}; background-color: {ACCENT_SOFT}; "
            f"border-radius: 5px; padding: 2px 7px;"
        )
        self._lbl_stream_info.setVisible(False)
        meta_lay.addWidget(self._lbl_stream_info)

        meta_lay.addStretch(1)

        self._btn_remark = RoundButton("+ 备注", variant="subtle", height=22, parent=self._meta_row_widget)
        self._btn_remark.setToolTip("点击原地添加或修改备注")
        self._btn_remark.setStyleSheet(
            f"QPushButton {{ background-color: {BG_SUBTLE}; color: {TEXT_SECONDARY}; "
            f"border: 1px solid {DIVIDER_COLOR}; border-radius: 5px; padding: 0 7px; font-size: 8.2pt; }}"
            f"QPushButton:hover {{ color: {TEXT_PRIMARY}; border-color: {BORDER_COLOR}; }}"
        )
        self._btn_remark.clicked.connect(self._begin_inline_remark_edit)
        meta_lay.addWidget(self._btn_remark)

        self._remark_edit = QLineEdit(self._meta_row_widget)
        self._remark_edit.setPlaceholderText("输入备注，回车保存…")
        self._remark_edit.setFixedHeight(22)
        self._remark_edit.setMaximumWidth(180)
        self._remark_edit.setVisible(False)
        self._remark_edit.returnPressed.connect(self._commit_inline_remark)
        self._remark_edit.editingFinished.connect(self._commit_inline_remark)
        meta_lay.addWidget(self._remark_edit)

        v.addWidget(self._meta_row_widget)

        # Row 3: Action bar (Players + Auto-play toggle | Record button)
        row_act = QHBoxLayout()
        row_act.setContentsMargins(0, 0, 0, 0)
        row_act.setSpacing(6)

        self._players_layout = QHBoxLayout()
        self._players_layout.setContentsMargins(0, 0, 0, 0)
        self._players_layout.setSpacing(5)
        row_act.addLayout(self._players_layout)

        self._auto_play_chip = ModeChip(
            "自动",
            checked=bool(self._config.get("auto_play", False)),
            height=26,
            parent=card,
        )
        self._auto_play_chip.setToolTip("开启后捕获到链接立即使用默认播放器播放（在 ☰ 更多 中指定目标播放器）")
        self._auto_play_chip.clicked.connect(self._on_auto_play_toggled)
        row_act.addWidget(self._auto_play_chip)

        row_act.addStretch(1)

        self._btn_record = RoundButton("● 录制", variant="outline", height=26, parent=card)
        self._btn_record.setToolTip("录制当前视频流")
        self._btn_record.clicked.connect(self._on_record_click)
        row_act.addWidget(self._btn_record)

        v.addLayout(row_act)

        # Row 4: Conditional Recording Progress Strip (only visible while recording or right after)
        self._rec_strip = QWidget(card)
        self._rec_strip.setStyleSheet(
            f"background-color: {BG_SUBTLE}; border-radius: {RADIUS_SM}px;"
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

    def _apply_workbench_layout(self, *, wide: bool) -> None:
        self._is_wide_layout = wide
        self._workbench_grid.removeWidget(self._hero_card)
        self._workbench_grid.removeWidget(self._stream_list)
        if wide:
            self._workbench_grid.addWidget(self._hero_card, 0, 0, Qt.AlignTop)
            self._workbench_grid.addWidget(self._stream_list, 0, 1)
            self._workbench_grid.setColumnStretch(0, 10)
            self._workbench_grid.setColumnStretch(1, 11)
            self._workbench_grid.setRowStretch(0, 1)
            self._workbench_grid.setRowStretch(1, 0)
        else:
            self._workbench_grid.addWidget(self._hero_card, 0, 0)
            self._workbench_grid.addWidget(self._stream_list, 1, 0)
            self._workbench_grid.setColumnStretch(0, 1)
            self._workbench_grid.setColumnStretch(1, 0)
            self._workbench_grid.setRowStretch(0, 0)
            self._workbench_grid.setRowStretch(1, 1)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        want_wide = self.width() >= _WIDE_THRESHOLD
        if want_wide != self._is_wide_layout:
            self._apply_workbench_layout(wide=want_wide)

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
        self.hide()
        self._tray.showMessage("投屏捕获", "已最小化到系统托盘，点击图标可随时恢复", app_icon(), 1800)

    def _bring_to_front(self) -> None:
        if not self.isVisible():
            self.show()
        if self.isMinimized():
            self.showNormal()
        self.raise_()
        self.activateWindow()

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
        self._log_handler.bridge.recordEmitted.connect(self._log_panel.append_current)
        logging.getLogger().addHandler(self._log_handler)

    def _toggle_log_panel(self) -> None:
        if self._log_visible:
            sizes = self._splitter.sizes()
            if len(sizes) == 2 and sizes[1] >= 60:
                self._saved_log_height = sizes[1]
            self._log_panel.hide()
            self._log_visible = False
            self._btn_log_toggle.set_glyph("log_on")
            self._btn_log_toggle.setToolTip("展开底部日志面板")
        else:
            self._log_panel.show()
            self._log_visible = True
            total = max(300, self._splitter.height())
            h = min(self._saved_log_height, total // 2)
            self._splitter.setSizes([total - h, h])
            self._btn_log_toggle.set_glyph("log_off")
            self._btn_log_toggle.setToolTip("收起底部日志面板")

    def _on_splitter_moved(self, _pos: int, _index: int) -> None:
        sizes = self._splitter.sizes()
        if len(sizes) == 2:
            if sizes[1] <= 8 and self._log_visible:
                self._log_panel.hide()
                self._log_visible = False
                self._btn_log_toggle.set_glyph("log_on")
                self._btn_log_toggle.setToolTip("展开底部日志面板")
            elif sizes[1] >= 60:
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

    def _on_continuous_toggled(self) -> None:
        val = self._continuous_chip.isChecked()
        self._config["continuous"] = val
        _save_config(self._config)
        if self._running:
            self._toast.show_message("已保存，下次启动监听时生效")

    def _persist_protocols(self) -> None:
        self._config["protocols"] = {
            p: {"enabled": self._proto_enabled[p], "port": self._proto_ports[p]}
            for p in PROTOCOLS
        }
        _save_config(self._config)

    def _sync_receiver_header(self) -> None:
        self._btn_dev_name.setText(self._device_name)
        self._btn_adapter.setText(f"{self._bind_ip} ▾" if self._bind_ip else "自动检测 ▾")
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
            "device_name": self._device_name,
            "airplay_enabled": self._proto_enabled.get("airplay", True),
            "player_names": list(self._config.get("players", {}).keys()),
            "auto_play_player": self._config.get("auto_play_player", ""),
            "manual_kill_prev": self._config.get("manual_kill_prev", False),
            "force_direct": self._config.get("force_direct", False),
            "auto_dedupe": self._config.get("auto_dedupe", False),
            "mpv_ipc_mode": _get_ipc_mode(self._config),
            "manual_click_debounce": float(self._config.get("manual_click_debounce", 2.0)),
            "save_dir": self._config.get("save_dir", ""),
            "audio_record": bool(self._config.get("audio_record", False)),
            "audio_output": self._config.get("audio_output", ""),
            "verbose": bool(self._config.get("verbose", False)),
            "minimize_to_tray": bool(self._config.get("minimize_to_tray", False)),
        }
        callbacks = {
            "edit_device_name": self._edit_device_name,
            "edit_ports": self._edit_ports_dialog,
            "set_auto_play_player": self._set_auto_play_player,
            "toggle_manual_kill": lambda v: self._set_cfg("manual_kill_prev", bool(v)),
            "toggle_force_direct": lambda v: self._set_cfg("force_direct", bool(v)),
            "toggle_auto_dedupe": lambda v: self._set_cfg("auto_dedupe", bool(v)),
            "set_ipc_mode": self._set_ipc_mode,
            "edit_debounce": self._edit_debounce,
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

    def _set_auto_play_player(self, name: str) -> None:
        self._config["auto_play_player"] = name
        _save_config(self._config)
        self._refresh_player_buttons()
        self._toast.show_message(f"自动播放目标已设为 {name}")

    def _set_ipc_mode(self, mode: str) -> None:
        self._config["mpv_ipc_mode"] = mode
        _save_config(self._config)
        self._refresh_stream_list()
        self._toast.show_message("mpv IPC：" + ("排队追加" if mode == IPC_MODE_QUEUE else "立即替换"))

    def _toggle_ipc_mode(self) -> None:
        cur = _get_ipc_mode(self._config)
        nxt = IPC_MODE_REPLACE if cur == IPC_MODE_QUEUE else IPC_MODE_QUEUE
        self._set_ipc_mode(nxt)

    def _edit_debounce(self) -> None:
        cur = float(self._config.get("manual_click_debounce", 2.0))
        val = ask_text(self, "手动播放防抖", "连续点击播放器按钮的最小间隔秒数（0.5–10.0）：", f"{cur:.1f}")
        if val is None:
            return
        try:
            sec = max(0.5, min(10.0, float(val)))
        except ValueError:
            show_notice(self, "提示", "请输入有效数字")
            return
        self._set_cfg("manual_click_debounce", sec)
        self._toast.show_message(f"防抖间隔已设为 {sec:.1f} 秒")

    def _browse_save_dir(self) -> None:
        p = QFileDialog.getExistingDirectory(self, "选择默认录制保存目录", self._config.get("save_dir", ""))
        if p:
            self._set_cfg("save_dir", p)
            self._toast.show_message("默认录制目录已更新")

    def _browse_audio_dir(self) -> None:
        p = QFileDialog.getExistingDirectory(self, "选择 AirPlay 音频保存目录", self._config.get("audio_output", ""))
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

        self._refresh_adapters_data()
        bind_ip = self._bind_ip or get_lan_ip()
        log.info("启动监听：设备=%s  IP=%s  协议=%s", self._device_name, bind_ip, ",".join(protos))

        self._stop_event.clear()
        self._start_error = ""
        self._capture_count = 0
        self._running = True
        self._start_btn.set_mode("working")
        self._status_note.set_status("正在启动接收器…", WARNING)
        self._tray.setToolTip("投屏捕获 · 正在启动…")
        self._tray_act_toggle.setText("停止监听")
        self._sync_receiver_header()

        ports = dict(self._proto_ports)
        continuous = self._continuous_chip.isChecked()
        device_name = self._device_name
        explicit_bind_ip = self._bind_ip or None
        dlna_port = ports.get("dlna", _DEFAULT_PORTS["dlna"])
        airplay_port = ports.get("airplay", _DEFAULT_PORTS["airplay"])
        cast_port = ports.get("cast", _DEFAULT_PORTS["cast"])

        def worker() -> None:
            try:
                if continuous:
                    def on_url(url: str) -> None:
                        self._bridge.urlCaptured.emit(url)

                    self._bridge.captureReady.emit(bind_ip)
                    capture(
                        name=device_name,
                        port=dlna_port,
                        airplay_port=airplay_port,
                        cast_port=cast_port,
                        protocols=protos,
                        bind_ip=explicit_bind_ip,
                        stop_event=self._stop_event,
                        on_url=on_url,
                        audio_output=audio_output,
                        continuous=True,
                    )
                else:
                    self._bridge.captureReady.emit(bind_ip)
                    url = capture(
                        name=device_name,
                        port=dlna_port,
                        airplay_port=airplay_port,
                        cast_port=cast_port,
                        protocols=protos,
                        bind_ip=explicit_bind_ip,
                        stop_event=self._stop_event,
                        audio_output=audio_output,
                        continuous=False,
                    )
                    if url:
                        self._bridge.urlCaptured.emit(url)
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
        self._status_note.set_status("正在停止…", WARNING)

    def _on_capture_ready(self, bind_ip: str) -> None:
        if not self._running:
            return
        self._start_btn.set_mode("running")
        mode_txt = "持续监听中" if self._continuous_chip.isChecked() else "等待投屏"
        self._status_note.set_status(f"{mode_txt} · {bind_ip}", ACCENT)
        self._tray.setToolTip(f"投屏捕获 · {mode_txt} ({bind_ip})")

    def _on_capture_failed(self, err: str) -> None:
        self._start_error = err

    def _on_capture_stopped(self) -> None:
        self._running = False
        self._start_btn.set_mode("idle")
        self._tray_act_toggle.setText("开始监听")
        if self._start_error:
            self._status_note.set_status(f"启动失败：{self._start_error}", ERROR)
            self._tray.setToolTip("投屏捕获 · 启动失败")
        else:
            self._status_note.set_status("已停止", TEXT_SECONDARY)
            self._tray.setToolTip("投屏捕获 · 未监听")
        self._sync_receiver_header()

    def _on_url_captured(self, url: str) -> None:
        self._capture_count += 1
        if self._running and self._continuous_chip.isChecked():
            self._status_note.set_status(f"持续监听中 · 已捕获 {self._capture_count} 条", ACCENT)
        self._load_url_to_ui(url, record_history=True)
        self._toast.show_message("捕获到新的视频流")
        if self._config.get("auto_play", False):
            self._try_auto_play(url)

    # ── Hero Stream Workbench & Probing ──────────────────────

    def _load_url_to_ui(self, url: str, *, record_history: bool, remark: str = "", selected_uid: str = "") -> None:
        self._current_url = url
        self._current_remark = remark
        self._selected_uid = selected_uid
        self._stream_duration = None
        self._url_edit.setText(url)
        self._url_edit.setToolTip(url)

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
        self._btn_copy.setEnabled(has_url)
        self._btn_record.setEnabled(has_url and not self._recording)
        self._meta_row_widget.setVisible(has_url)

        if has_url:
            cached = self._stream_info_cache.get(self._current_url)
            if cached:
                self._lbl_stream_info.setText(_format_stream_summary(cached))
                self._lbl_stream_info.setVisible(True)
            else:
                self._lbl_stream_info.setText("探测流信息…")
                self._lbl_stream_info.setVisible(True)

            self._btn_remark.setText(f"🏷 {self._current_remark}" if self._current_remark else "+ 备注")

        can_play = has_url or bool(self._playlist_urls)
        for i in range(self._players_layout.count()):
            w = self._players_layout.itemAt(i).widget()
            if w is not None:
                w.setEnabled(True if w.property("always_enabled") else can_play)

    def _probe_url_async(self, url: str) -> None:
        if not url:
            return
        if url in self._stream_info_cache:
            info = self._stream_info_cache[url]
            self._stream_duration = info.get("duration_sec")
            self._sync_hero_state()
            return
        self._probe_seq += 1
        seq = self._probe_seq
        if url in self._probe_pending:
            return
        self._probe_pending.add(url)

        def worker() -> None:
            try:
                raw = _get_stream_info(url)
                parsed = _parse_stream_info(raw) if raw else {}
            except Exception:
                parsed = {}
            self._bridge.streamInfoReady.emit(url, parsed, seq)

        threading.Thread(target=worker, daemon=True).start()

    def _on_stream_info_ready(self, url: str, info: dict, seq: int) -> None:
        self._probe_pending.discard(url)
        has_error = isinstance(info, dict) and "error" in info
        if info and not has_error:
            self._stream_info_cache[url] = info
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

        if seq == self._probe_seq and url == self._current_url:
            if has_error:
                self._stream_duration = None
                self._lbl_stream_info.setText(_format_stream_summary(info))
            elif info:
                self._stream_duration = info.get("duration_sec")
                self._lbl_stream_info.setText(_format_stream_summary(info))
            else:
                self._stream_duration = None
                self._lbl_stream_info.setText("实时流 / 未知格式")

    # ── Inline Remark Editing ────────────────────────────────

    def _begin_inline_remark_edit(self) -> None:
        if not self._current_url:
            return
        self._btn_remark.setVisible(False)
        self._remark_edit.setText(self._current_remark)
        self._remark_edit.setVisible(True)
        self._remark_edit.selectAll()
        self._remark_edit.setFocus()

    def _commit_inline_remark(self) -> None:
        if not self._remark_edit.isVisible():
            return
        new_remark = self._remark_edit.text().strip()
        self._remark_edit.setVisible(False)
        self._btn_remark.setVisible(True)
        if new_remark != self._current_remark:
            self._update_remark_everywhere(self._current_url, new_remark)
            self._toast.show_message("备注已保存")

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
            self._stop_player()
            self._playlist_urls.clear()
            self._refresh_stream_list()
            self._sync_hero_state()
            self._toast.show_message("本次队列已清空")

    # ── Players & mpv IPC ────────────────────────────────────

    def _refresh_player_buttons(self) -> None:
        while self._players_layout.count():
            child = self._players_layout.takeAt(0)
            w = child.widget()
            if w is not None:
                w.deleteLater()

        players = self._config.get("players", {})
        auto_target = self._config.get("auto_play_player", "")
        auto_on = bool(self._config.get("auto_play", False))

        for name in players:
            dot = ACCENT if (auto_on and name == auto_target) else None
            btn = RoundButton(name, variant="outline", height=26, dot_color=dot, parent=self._hero_card)
            btn.setToolTip(f"使用 {name} 播放当前流")
            btn.clicked.connect(lambda _=False, n=name: self._on_player_btn_click(n))
            self._players_layout.addWidget(btn)

        if not players:
            btn_add = RoundButton("+ 添加播放器", variant="subtle", height=26, parent=self._hero_card)
            btn_add.setProperty("always_enabled", True)
            btn_add.clicked.connect(self._open_player_dialog)
            self._players_layout.addWidget(btn_add)

        self._sync_hero_state()

    def _open_player_dialog(self) -> None:
        dlg = PlayerDialog(self._config, self)
        dlg.playersChanged.connect(self._on_players_changed)
        dlg.exec()

    def _on_players_changed(self) -> None:
        self._refresh_player_buttons()
        self._refresh_stream_list()

    def _on_auto_play_toggled(self) -> None:
        on = self._auto_play_chip.isChecked()
        players = list(self._config.get("players", {}).keys())
        if on and not self._config.get("auto_play_player") and players:
            self._config["auto_play_player"] = players[0]
        self._config["auto_play"] = on
        _save_config(self._config)
        self._refresh_player_buttons()
        if on:
            target = self._config.get("auto_play_player", "")
            self._toast.show_message(f"自动播放已开启（{target or '请先添加播放器'}）")

    def _on_player_btn_click(self, player_name: str) -> None:
        now = time.monotonic()
        debounce = float(self._config.get("manual_click_debounce", 2.0))
        if now - self._last_manual_click_time < debounce:
            return
        self._last_manual_click_time = now
        url = self._current_url or (self._playlist_urls[0]["url"] if self._playlist_urls else "")
        if not url:
            return
        if not self._launch_player(player_name, url, manual=True):
            show_notice(self, "启动失败", f"未能启动播放器 {player_name}，请检查路径配置", kind="error")

    def _try_auto_play(self, url: str) -> None:
        now = time.monotonic()
        if url == self._auto_play_last_url and now - self._auto_play_last_ts < 2.0:
            return
        self._auto_play_last_url = url
        self._auto_play_last_ts = now
        player = self._config.get("auto_play_player", "")
        if not player:
            players = list(self._config.get("players", {}).keys())
            player = players[0] if players else ""
        if player:
            self._launch_player(player, url, manual=False)

    def _resolve_player_launch(self, player_name: str, *, manual: bool) -> tuple[str, str, bool] | None:
        entry = self._config.get("players", {}).get(player_name)
        if not entry:
            return None
        path_or_cmd = _get_player_path(entry)
        protocol = _get_player_manual_protocol(entry) if manual else _get_player_protocol(entry)
        if self._config.get("force_direct", False):
            protocol = "direct"
        player_path = _find_player_executable(path_or_cmd)
        if not player_path:
            return None
        stem = Path(player_path).stem.lower()
        if protocol == "auto":
            is_playlist = any(k in stem for k in _PLAYLIST_STEMS)
        elif protocol in ("playlist", "ipc"):
            is_playlist = True
        else:
            is_playlist = False
        return player_path, stem, is_playlist

    def _launch_player(self, player_name: str, url: str, *, manual: bool) -> bool:
        resolved = self._resolve_player_launch(player_name, manual=manual)
        if not resolved:
            return False
        player_path, stem, is_playlist = resolved

        if not (self._config.get("auto_dedupe", False) and any(i["url"] == url for i in self._playlist_urls)):
            self._append_to_playlist(url)
            self._refresh_stream_list()

        # mpv IPC reuse
        if is_playlist and "mpv" in stem and self._ipc_pipe and self._player_proc and self._player_proc.poll() is None:
            self._write_playlist()
            if self._mpv_ipc_append(url, _get_ipc_mode(self._config)):
                return True

        if manual and not (is_playlist and "mpv" in stem) and self._config.get("manual_kill_prev", False):
            self._stop_player()
        elif (not manual) or (is_playlist and "mpv" in stem):
            if self._player_proc and self._player_proc.poll() is None:
                self._stop_player()

        try:
            tag = "手动" if manual else "自动"
            if is_playlist:
                self._write_playlist()
                if "mpv" in stem:
                    self._ipc_pipe = f"smc-mpv-{os.getpid()}"
                    cmd = [
                        player_path,
                        fr"--input-ipc-server=\\.\pipe\{self._ipc_pipe}",
                        "--idle=yes",
                        "--keep-open=yes",
                        str(self._playlist_path),
                    ]
                    self._player_proc = self._spawn_mpv(cmd, f"{tag} {player_name}")
                else:
                    cmd = [player_path, str(self._playlist_path)]
                    if "ffplay" in stem:
                        cmd.insert(1, "-nostats")
                    proc = subprocess.Popen(cmd, stderr=subprocess.PIPE)
                    _log_stderr(proc, f"[{tag} {player_name}] ")
                    if manual:
                        self._manual_player_procs.append(proc)
                    else:
                        self._player_proc = proc
            else:
                cmd = [player_path, url]
                if "ffplay" in stem:
                    cmd.insert(1, "-nostats")
                proc = subprocess.Popen(cmd, stderr=subprocess.PIPE)
                _log_stderr(proc, f"[{tag} {player_name}] ")
                if manual:
                    self._manual_player_procs.append(proc)
                else:
                    self._player_proc = proc
            log.info("%s播放 %s: %s", tag, player_name, url)
            return True
        except Exception as exc:
            log.error("启动播放器失败: %s", exc)
            return False

    def _play_single_url(self, player_name: str, url: str) -> bool:
        entry = self._config.get("players", {}).get(player_name)
        if not entry:
            return False
        player_path = _find_player_executable(_get_player_path(entry))
        if not player_path:
            show_notice(self, "提示", f"未找到播放器 {player_name}，请检查路径")
            return False
        try:
            cmd = [player_path, url]
            if "ffplay" in Path(player_path).stem.lower():
                cmd.insert(1, "-nostats")
            proc = subprocess.Popen(cmd, stderr=subprocess.PIPE)
            _log_stderr(proc, f"[单次 {player_name}] ")
            self._manual_player_procs.append(proc)
            return True
        except Exception as exc:
            log.error("单次播放失败: %s", exc)
            return False

    def _spawn_mpv(self, cmd: list[str], name: str) -> subprocess.Popen:
        self._mpv_generation += 1
        gen = self._mpv_generation
        proc = subprocess.Popen(cmd, stderr=subprocess.PIPE)
        _log_stderr(proc, f"[{name}] ")

        def watch() -> None:
            proc.wait()
            self._bridge.mpvExited.emit(gen)

        threading.Thread(target=watch, daemon=True).start()
        return proc

    def _on_mpv_exited(self, gen: int) -> None:
        if gen == self._mpv_generation:
            self._ipc_pipe = ""
            self._player_proc = None

    def _mpv_ipc_append(self, url: str, mode: str) -> bool:
        if sys.platform != "win32" or not self._ipc_pipe:
            return False
        pipe_path = fr"\\.\pipe\{self._ipc_pipe}"
        payload = json.dumps({"command": ["loadfile", url, mode]}, ensure_ascii=False).encode("utf-8") + b"\n"
        try:
            with open(pipe_path, "r+b", buffering=0) as fh:
                fh.write(payload)
                fh.flush()
            return True
        except Exception:
            return False

    def _stop_player(self) -> None:
        for proc in [self._player_proc, *self._manual_player_procs]:
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
        self._player_proc = None
        self._manual_player_procs.clear()
        self._ipc_pipe = ""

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
        if not self._playlist_urls:
            return
        if self._playlist_path is None:
            fd, name = tempfile.mkstemp(prefix="smc_playlist_", suffix=".m3u")
            os.close(fd)
            self._playlist_path = Path(name)
        lines = ["#EXTM3U"]
        for entry in self._playlist_urls:
            title = entry.get("remark") or entry.get("url", "")
            lines.append(f"#EXTINF:-1,{title}")
            lines.append(entry["url"])
        try:
            self._playlist_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        except OSError:
            pass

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
        try:
            Path(output).parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            show_notice(self, "录制失败", f"无法创建输出目录：{exc}", kind="error")
            return

        self._recording = True
        self._record_stop_requested = False
        self._last_recorded_path = output
        self._btn_record.setEnabled(False)
        self._btn_open_rec_dir.setVisible(False)
        self._btn_stop_rec.setVisible(True)
        self._rec_progress.setRange(0, 100 if (duration and duration > 0) else 0)
        self._rec_progress.setValue(0)
        self._lbl_rec_info.setStyleSheet(f"color: {TEXT_PRIMARY}; background: transparent;")
        self._lbl_rec_info.setText(f"正在录制 → {Path(output).name}")
        self._rec_strip.setVisible(True)

        cmd = _build_record_cmd(ffmpeg, url, output, duration)
        log.info("开始录制: %s", " ".join(cmd))

        def worker() -> None:
            stderr_tail: deque[str] = deque(maxlen=200)
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=_NO_WINDOW,
                )
                self._record_proc = proc
                assert proc.stderr is not None
                for raw in proc.stderr:
                    line = raw.strip()
                    if not line:
                        continue
                    stderr_tail.append(line)
                    prog = _parse_ffmpeg_progress(line)
                    if prog:
                        time_str = prog.get("time", "")
                        sec = _parse_time_to_seconds(time_str) if time_str else 0.0
                        size_raw = prog.get("size", "")
                        speed = prog.get("speed", "")
                        parts: list[str] = []
                        if sec > 0:
                            parts.append(_format_duration(sec))
                        elif time_str:
                            parts.append(time_str)
                        if size_raw:
                            parts.append(_format_size(size_raw))
                        if speed:
                            parts.append(speed)
                        pct = -1
                        if duration and duration > 0 and sec > 0:
                            pct = max(0, min(100, int(sec / duration * 100)))
                            parts.append(f"{pct}%")
                        if parts:
                            self._bridge.recordProgress.emit("录制中 · " + " · ".join(parts), pct)
                rc = proc.wait()
                self._record_proc = None
                ok = rc == 0 or (self._record_stop_requested and rc in (0, 255))
                if ok and Path(output).is_file():
                    _mark_history_record(url, output)
                    sz = _format_size(Path(output).stat().st_size)
                    self._bridge.recordFinished.emit(True, f"录制完成 · {Path(output).name} ({sz})", output)
                else:
                    tail = stderr_tail[-1] if stderr_tail else f"exit={rc}"
                    self._bridge.recordFinished.emit(False, f"录制失败：{tail}", output)
            except Exception as exc:
                self._record_proc = None
                self._bridge.recordFinished.emit(False, f"录制异常：{exc}", output)

        threading.Thread(target=worker, daemon=True).start()

    def _on_record_progress(self, text: str, pct: int) -> None:
        self._lbl_rec_info.setText(text)
        if pct >= 0:
            self._rec_progress.setRange(0, 100)
            self._rec_progress.setValue(pct)

    def _on_record_finished(self, ok: bool, msg: str, _output: str) -> None:
        self._recording = False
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
        proc = self._record_proc
        if proc is None or proc.poll() is not None:
            return
        self._record_stop_requested = True
        self._lbl_rec_info.setText("正在停止录制并封装文件…")
        try:
            if proc.stdin:
                proc.stdin.write("q\n")
                proc.stdin.flush()
                proc.stdin.close()
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass

    def _open_recorded_folder(self) -> None:
        if not self._last_recorded_path:
            return
        p = Path(self._last_recorded_path)
        if sys.platform == "win32" and p.exists():
            subprocess.Popen(["explorer", "/select,", str(p)])
        elif p.parent.is_dir():
            os.startfile(str(p.parent))  # type: ignore[attr-defined]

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

        proc = self._record_proc
        if proc is not None and proc.poll() is None:
            self._stop_recording()
            try:
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

        if self._playlist_path is not None:
            try:
                self._playlist_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._playlist_path = None

        if self._log_handler is not None:
            logging.getLogger().removeHandler(self._log_handler)
            log_file = self._log_handler.log_file
            self._log_handler.close()
            _merge_session_to_history(log_file)
            self._log_handler = None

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

    app = QApplication.instance() or QApplication(sys.argv)
    app.setFont(ui_font())
    app.setStyleSheet(build_app_stylesheet())
    app.setQuitOnLastWindowClosed(False)

    interaction_filter = GlobalInteractionFilter(app)
    app.installEventFilter(interaction_filter)

    win = MainWindow()
    instance.listen(win.request_activate_from_thread)
    win.show()

    try:
        code = app.exec()
    finally:
        instance.release()
    sys.exit(code)
