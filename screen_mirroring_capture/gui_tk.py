"""tkinter GUI for screen-mirroring-capture.

Launch with::

    python -m screen_mirroring_capture --gui
    screen-mirroring-capture-gui
"""

from __future__ import annotations

import faulthandler
import json
import logging
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from collections import deque
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, ttk
from typing import Callable

from . import PROTOCOLS, capture
from .dialogs import HistoryDialog, PlaylistDialog, PlayerDialog, RecordDialog
from .media import (
    _EXT_MAP,
    _FORMAT_OPTIONS,
    _NO_WINDOW,
    _build_record_cmd,
    _detect_format,
    _format_duration,
    _format_size,
    _format_stream_info,
    _get_duration,
    _get_stream_info,
    _log_stderr,
    _make_playlist_item,
    _parse_ffmpeg_progress,
    _parse_stream_info,
    _parse_time_to_seconds,
)
from .net import get_lan_ip, list_adapters
from .single_instance import (
    EXIT_ALREADY_RUNNING,
    SingleInstance,
    find_window,
    force_foreground,
    window_handle,
)
from .storage import (
    BASE_DIR,
    CONFIG_DIR,
    CONFIG_FILE,
    HISTORY_FILE,
    IPC_MODES,
    IPC_MODE_QUEUE,
    IPC_MODE_REPLACE,
    LOG_DIR,
    MAX_HISTORY_LOG_SIZE,
    MAX_HISTORY_RECORDS,
    _DEFAULT_PORTS,
    _HISTORY_LOCK,
    _IPC_MODE_HINT,
    _META_FIELDS,
    _PROTOCOL_HELP,
    _add_history_record,
    _atomic_write_text,
    _cleanup_stale_files,
    _clear_log_files,
    _find_player_executable,
    _find_tool,
    _get_ipc_mode,
    _get_player_manual_protocol,
    _get_player_path,
    _get_player_protocol,
    _load_config,
    _load_history,
    _load_recent_logs,
    _mark_history_record,
    _merge_session_to_history,
    _parse_port,
    _save_config,
    _save_history,
    _seed_default_players,
)
from .widgets import (
    FlowFrame,
    PersistentTextHandler,
    ScrollableFrame,
    ToolTip,
    TreeviewToolTip,
    WheelSelector,
    _BUTTON_CLASSES,
    _DebouncedCall,
    _DialogToplevel,
    _RESIZE_SETTLE_MS,
    _apply_window_icon,
    _ask_yes_no,
    _bind_enter_commit,
    _bind_wheel_scroll,
    _combo_popdown_open,
    _drop_focus,
    _new_popup,
    _new_toplevel,
    _scroll_canvas_of,
    _show_error,
    _show_protocol_help,
    _show_toast,
    _show_warning,
    _tame_combobox,
)

#: Window title — also used to find the running instance when the activation
#: event is unavailable (e.g. the owner failed to create it).
APP_TITLE = "screen-mirroring-capture v1.7.0"

log = logging.getLogger(__name__)

# The capture card uses one button for start/stop.  Three labels keep the
# button width stable while telling the three states apart.
_RUN_BTN_TEXT = {
    "idle": "▶ 开始",
    "running": "⏹ 停止",
    "stopping": "⏳ 停止中",
}


class App(tk.Tk):
    """Main application window."""

    MIN_WIDTH = 400
    MIN_HEIGHT = 300

    def __init__(self) -> None:
        super().__init__()
        self.title(APP_TITLE)
        _apply_window_icon(self)
        self.minsize(self.MIN_WIDTH, self.MIN_HEIGHT)
        self.geometry("690x610")
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        style = ttk.Style()
        style.configure("TLabelframe.Label", font=("Microsoft YaHei", 11, "bold"))
        style.configure(".", focuscolor="")
        self.configure(bg="#e0e0e0")

        self._running = False
        self._recording = False
        self._record_stop_requested = False
        self._closing = False
        # Set when the capture worker dies before/while starting; keeps the
        # failure visible instead of being overwritten by "已停止".
        self._start_error = ""
        self._stop_event = threading.Event()
        self._capture_thread: threading.Thread | None = None
        self._record_proc: subprocess.Popen | None = None
        self._player_proc: subprocess.Popen | None = None
        self._mpv_generation: int = 0
        self._stream_duration: float | None = None
        self._config = _load_config()
        self._history_loaded = False
        self._current_log_file: Path | None = None
        self._continuous_var = tk.BooleanVar(value=False)
        self._capture_count = 0
        self._playlist_path: Path | None = None
        self._playlist_urls: list[dict] = []
        # url -> parsed stream info; filled by ffprobe outside the UI thread.
        self._stream_info_cache: dict[str, dict] = {}
        self._probe_pending: set[str] = set()
        self._probe_seq: int = 0
        self._last_player_name: str = ""
        self._ipc_pipe: str = ""
        self._last_manual_click_time: float = 0.0
        self._manual_player_procs: list[subprocess.Popen] = []
        self._manual_kill_prev_var = tk.BooleanVar(value=self._config.get("manual_kill_prev", False))
        self._force_direct_var = tk.BooleanVar(value=self._config.get("force_direct", False))
        self._log_tab: str = "current"
        self._ui_queue: queue.Queue[tuple] = queue.Queue()
        self._drain_job: str | None = None
        self._draining = False
        self._auto_play_last_url: str = ""
        self._auto_play_last_ts: float = 0.0
        self._layout_in_progress: bool = False

        self._build_ui()
        self._remove_focus_ring()
        self._setup_logging()
        self.after(50, self._drain_pending_calls)
        self.bind_all("<Button-1>", self._on_global_click, add="+")

    def _on_global_click(self, event) -> None:
        w = event.widget
        try:
            cls = w.winfo_class()
        except tk.TclError:
            return
        if cls in _BUTTON_CLASSES:
            # ttk hands keyboard focus to the clicked button, and the theme then
            # paints a dotted focus ring around it; give the focus back so the
            # ring disappears as soon as the click is over.
            _drop_focus(w)
            return
        if isinstance(w, (
            ttk.Entry, ttk.Combobox, tk.Text,
            ttk.Spinbox, tk.Listbox, ttk.Scrollbar, ttk.Progressbar,
        )):
            return
        try:
            if w.winfo_toplevel().overrideredirect():
                return
        except Exception:
            return
        w.after(0, w.focus_set)

    def _remove_focus_ring(self) -> None:
        """Remove dotted focus rectangles from all ttk widgets."""
        def _recursive(parent):
            for child in parent.winfo_children():
                if isinstance(child, (ttk.Entry, ttk.Button, ttk.Checkbutton, ttk.Combobox)):
                    try:
                        child.configure(takefocus=0)
                    except Exception:
                        pass
                _recursive(child)
        _recursive(self)

    def _bring_to_front(self) -> None:
        """Raise the window (and any open dialog) after a duplicate launch.

        Runs on the UI thread, marshalled from the single-instance listener.
        """
        top = self
        try:
            grabber = self.grab_current()
            if grabber is not None and grabber.winfo_exists():
                top = grabber.winfo_toplevel()
        except (tk.TclError, AttributeError):
            pass
        try:
            if self.state() == "iconic":
                self.deiconify()
            self.lift()
            if top is not self:
                top.lift()
            # A short topmost blip is the only reliable way to surface a window
            # that Windows considers "background"; it is dropped right after.
            self.attributes("-topmost", True)
            self.after(250, self._drop_topmost)
            self.focus_force()
        except tk.TclError:
            return
        force_foreground(window_handle(self))

    def _drop_topmost(self) -> None:
        try:
            self.attributes("-topmost", False)
        except tk.TclError:
            pass

    def _on_close(self) -> None:
        self._closing = True
        # Cancel the repeating UI-queue poll and any pending resize re-flow so
        # no callback fires after the widgets are gone ("invalid command name").
        for job in (self._drain_job, getattr(self._content_width_sync, "_job", None)):
            if job:
                try:
                    self.after_cancel(job)
                except tk.TclError:
                    pass
        self._drain_job = None

        # Signal active capture receivers to stop and send mDNS goodbye packets.
        self._stop_event.set()
        cap_thread = self._capture_thread
        if cap_thread is not None and cap_thread.is_alive():
            try:
                cap_thread.join(timeout=1.5)
            except Exception:
                pass
        self._capture_thread = None

        # Stop any active ffmpeg recording so no orphaned process keeps writing.
        rec_proc = self._record_proc
        if rec_proc is not None and rec_proc.poll() is None:
            try:
                if rec_proc.stdin:
                    rec_proc.stdin.write("q\n")
                    rec_proc.stdin.flush()
                    rec_proc.stdin.close()
                rec_proc.wait(timeout=1.5)
            except Exception:
                try:
                    rec_proc.terminate()
                    rec_proc.wait(timeout=1.0)
                except Exception:
                    try:
                        rec_proc.kill()
                    except Exception:
                        pass
            self._record_proc = None

        if self._playlist_path is not None:
            try:
                self._playlist_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._playlist_path = None

        try:
            faulthandler.cancel_dump_traceback_later()
        except Exception:
            pass
        _close_crash_dumps()
        try:
            self._prune_player_procs()
        except Exception:
            pass
        if self._current_log_file:
            _merge_session_to_history(self._current_log_file)
        self.destroy()

    def _build_ui(self) -> None:
        self._build_scrollable_panel()
        self._build_device_settings()
        self._build_capture_panel()
        self._build_recording_panel()
        self._build_log_panel()

    def _build_scrollable_panel(self) -> None:
        self._paned = tk.PanedWindow(self, orient="vertical", sashwidth=8, sashrelief="ridge", bg="#e0e0e0")
        self._paned.pack(fill="both", expand=True)

        top_frame = ttk.Frame(self._paned)
        self._content_canvas = tk.Canvas(top_frame, highlightthickness=0, bd=0)
        self._content_scrollbar = ttk.Scrollbar(top_frame, orient="vertical", command=self._content_canvas.yview)
        self._content_canvas.configure(yscrollcommand=self._content_scrollbar.set)
        self._content_frame = ttk.Frame(self._content_canvas)
        self._content_window = self._content_canvas.create_window((0, 0), window=self._content_frame, anchor="nw")

        def _on_content_configure(event):
            self._content_canvas.configure(scrollregion=self._content_canvas.bbox("all"))
        self._content_frame.bind("<Configure>", _on_content_configure)

        # Re-flowing the content frame is the expensive part of a resize (it
        # drags every child through the geometry manager), so the width is
        # applied once the drag settles. The first paint is applied
        # immediately to avoid a visible jump on startup.
        self._content_width = 0
        self._content_width_sync = _DebouncedCall(self, _RESIZE_SETTLE_MS,
                                                  self._apply_content_width)

        def _on_canvas_configure(event):
            if self._content_width <= 0:
                self._apply_content_width(event.width)
            else:
                self._content_width_sync(event.width)
        self._content_canvas.bind("<Configure>", _on_canvas_configure)

        def _on_mousewheel(event):
            if self.grab_current() is not None and self.grab_current() != self:
                return
            x, y = self.winfo_pointerxy()
            w = self.winfo_containing(x, y)
            if isinstance(w, (tk.Text, ttk.Spinbox, ttk.Combobox)):
                return
            cx = self._content_canvas.winfo_rootx()
            cy = self._content_canvas.winfo_rooty()
            cw = self._content_canvas.winfo_width()
            ch = self._content_canvas.winfo_height()
            if cx <= x <= cx + cw and cy <= y <= cy + ch:
                self._content_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
        self.bind_all("<MouseWheel>", _on_mousewheel)

        self._content_scrollbar.pack(side="right", fill="y")
        self._content_canvas.pack(side="left", fill="both", expand=True)
        self._content_canvas.bind("<Button-1>", lambda e: self.focus_set())
        self._content_frame.bind("<Button-1>", lambda e: self.focus_set())
        self._paned.add(top_frame, stretch="always")

    def _apply_content_width(self, width: int) -> None:
        """Match the scrollable content to the canvas width (coalesced)."""
        if width <= 1 or width == self._content_width:
            return
        self._content_width = width
        try:
            self._content_canvas.itemconfig(self._content_window, width=width)
        except tk.TclError:
            pass

    def _build_device_settings(self) -> None:
        pd = dict(padx=8, pady=4)
        dev_wrapper = tk.Frame(self._content_frame, highlightbackground="#888", highlightthickness=1, bd=0, bg="#e0e0e0")
        dev_wrapper.pack(fill="x", **pd)
        dev_wrapper.bind("<Button-1>", lambda e: self.focus_set())
        frm_dev = ttk.LabelFrame(dev_wrapper, text="设备设置", padding=8)
        frm_dev.pack(fill="x", expand=True)

        row1 = ttk.Frame(frm_dev)
        row1.pack(fill="x")
        row1.columnconfigure(1, weight=1)
        row1.columnconfigure(3, weight=1)
        ttk.Label(row1, text="设备名称:").grid(row=0, column=0, sticky="w")
        self._name_var = tk.StringVar(value=self._config.get("device_name", "screen-mirroring-capture"))
        self._name_entry = ttk.Entry(row1, textvariable=self._name_var)
        self._name_entry.grid(row=0, column=1, sticky="ew", padx=(4, 16))
        self._name_entry.bind("<FocusOut>", lambda e: self._save_device_settings())
        _bind_enter_commit(self._name_entry, self._commit_device_name)

        ttk.Label(row1, text="网络:").grid(row=0, column=2, sticky="w")
        self._bind_ip_var = tk.StringVar()
        adapter_options, self._adapter_map = self._collect_adapters()
        self._net_combo = ttk.Combobox(
            row1, textvariable=self._bind_ip_var, values=adapter_options,
            state="readonly",
        )
        saved_ip = self._config.get("bind_ip", "")
        self._bind_ip_var.set("自动检测")
        if saved_ip:
            for label, ip in self._adapter_map.items():
                if ip == saved_ip:
                    self._bind_ip_var.set(label)
                    break
        self._net_combo.grid(row=0, column=3, sticky="ew", padx=(4, 0))
        self._net_combo.bind("<<ComboboxSelected>>", lambda e: (self._save_device_settings(), self._net_tt.hide(), self.after(10, self.focus_set)))
        _tame_combobox(self._net_combo, self._content_canvas)
        self._net_tt = ToolTip(self._net_combo, lambda: self._bind_ip_var.get())
        self._net_combo.bind("<Button-1>", lambda e: self._net_tt.hide(), add="+")
        self._net_combo.bind("<FocusOut>", lambda e: self._net_tt.hide(), add="+")

        row_proto = FlowFrame(frm_dev)
        row_proto.pack(fill="x", pady=(6, 0))
        self._proto_vars: dict[str, tk.BooleanVar] = {}
        self._port_vars: dict[str, tk.StringVar] = {}
        self._proto_checkbuttons: dict[str, ttk.Checkbutton] = {}
        self._port_entries: dict[str, ttk.Entry] = {}
        saved_protos = self._config.get("protocols", {})
        for index, proto in enumerate(PROTOCOLS):
            proto_cfg = saved_protos.get(proto, {})
            enabled = proto_cfg.get("enabled", True)
            # Older configs may hold 0 or garbage; fall back to the default.
            port = _parse_port(proto_cfg.get("port", _DEFAULT_PORTS[proto])) or _DEFAULT_PORTS[proto]
            var = tk.BooleanVar(value=enabled)
            self._proto_vars[proto] = var
            cb = ttk.Checkbutton(row_proto, text=proto.upper(), variable=var, command=self._save_device_settings)
            row_proto.add(cb, padx=(0 if index == 0 else 8, 2))
            self._proto_checkbuttons[proto] = cb
            row_proto.add(ttk.Label(row_proto, text="端口:"), padx=(2, 0))
            port_var = tk.StringVar(value=str(port))
            self._port_vars[proto] = port_var
            pe = ttk.Entry(row_proto, textvariable=port_var, width=6)
            row_proto.add(pe, padx=(2, 6))
            pe.bind("<FocusOut>", lambda e: self._save_device_settings())
            _bind_enter_commit(pe, self._save_device_settings)
            self._port_entries[proto] = pe
        self._restore_btn = ttk.Button(row_proto, text="恢复默认", command=self._restore_defaults)
        row_proto.add(self._restore_btn, padx=(8, 0))

        self._verbose_var = tk.BooleanVar(value=self._config.get("verbose", False))

    def _build_capture_panel(self) -> None:
        pd = dict(padx=8, pady=4)
        capture_wrapper = tk.Frame(self._content_frame, highlightbackground="#888", highlightthickness=1, bd=0, bg="#e0e0e0")
        capture_wrapper.pack(fill="x", **pd)
        capture_wrapper.bind("<Button-1>", lambda e: self.focus_set())
        frm_capture = ttk.LabelFrame(capture_wrapper, text="捕获", padding=8)
        frm_capture.pack(fill="x", expand=True)

        row_ctrl = FlowFrame(frm_capture)
        row_ctrl.pack(fill="x")
        # Order asked for: state | start/stop | continuous | history | playlist.
        # The label auto-sizes to its text: a fixed slot kept the buttons from
        # shifting but left a visible hole between "● 已停止" and the button.
        self._status_var = tk.StringVar(value="● 已停止")
        self._status_label = ttk.Label(row_ctrl, textvariable=self._status_var, foreground="red")
        row_ctrl.add(self._status_label, padx=(0, 10))
        # The label grows/shrinks with its text, which changes the x offsets of
        # everything to its right.  The flow's own <Configure> only fires when
        # the frame itself resizes, so repack on the label's own resize.
        self._status_label.bind("<Configure>", lambda e: row_ctrl.relayout(force=True))
        self._run_btn = ttk.Button(row_ctrl, text=_RUN_BTN_TEXT["idle"],
                                   command=self._toggle_capture, width=10)
        row_ctrl.add(self._run_btn, padx=(0, 12))
        self._continuous_cb = ttk.Checkbutton(row_ctrl, text="持续捕获", variable=self._continuous_var)
        row_ctrl.add(self._continuous_cb, padx=(0, 16))
        row_ctrl.add(ttk.Button(row_ctrl, text="📋 捕获历史", command=self._show_history, width=10),
                     padx=(0, 4))
        row_ctrl.add(ttk.Button(row_ctrl, text="▶ 播放列表", command=self._open_playlist_dialog, width=11),
                     padx=(0, 4))
        row_url = ttk.Frame(frm_capture)
        row_url.pack(fill="x", pady=(8, 0))
        self._url_prefix_var = tk.StringVar(value="捕获URL:")
        self._url_prefix_label = tk.Label(row_url, textvariable=self._url_prefix_var, foreground="blue", bg="#e0e0e0")
        self._url_prefix_label.pack(side="left")
        self._url_var = tk.StringVar()
        self._url_entry = ttk.Entry(row_url, textvariable=self._url_var, state="readonly")
        self._url_entry.pack(side="left", fill="x", expand=True, padx=4)
        self._url_tip = ToolTip(self._url_entry, lambda: self._url_var.get())
        ttk.Button(row_url, text="📋 复制", command=self._copy_url).pack(side="left")

        frm_info = ttk.Frame(frm_capture)
        frm_info.pack(fill="x", pady=(4, 0))
        ttk.Label(frm_info, text="流信息:").pack(side="left")
        self._info_var = tk.StringVar(value="")
        ttk.Label(frm_info, textvariable=self._info_var, foreground="blue").pack(side="left", padx=(4, 0))

        row_remark = ttk.Frame(frm_capture)
        row_remark.pack(fill="x", pady=(4, 0))
        ttk.Label(row_remark, text="备注:").pack(side="left")
        self._remark_var = tk.StringVar(value="")
        self._remark_frame = ttk.Frame(row_remark)
        self._remark_frame.pack(side="left", padx=(4, 0))
        self._remark_btn = ttk.Button(row_remark, text="", command=self._edit_remark_dialog, width=10)
        self._remark_btn.pack(side="left", padx=(4, 0))
        self._update_remark_mode()

        self._player_buttons_frame = FlowFrame(frm_capture)
        self._player_buttons_frame.pack(fill="x", pady=(8, 0))
        self._player_buttons: dict[str, ttk.Button] = {}

        self._layout_player_buttons()

        row_auto = FlowFrame(frm_capture)
        row_auto.pack(fill="x", pady=(4, 0))
        self._auto_play_var = tk.BooleanVar(value=self._config.get("auto_play", False))
        row_auto.add(ttk.Checkbutton(row_auto, text="自动播放:", variable=self._auto_play_var,
                                     command=self._save_auto_play_settings))
        player_names = list(self._config.get("players", {}).keys())
        self._auto_play_player_var = tk.StringVar(value=self._config.get("auto_play_player", ""))
        self._auto_play_combo = ttk.Combobox(row_auto, textvariable=self._auto_play_player_var,
                                              values=player_names, width=20, state="readonly")
        row_auto.add(self._auto_play_combo, padx=(4, 0))
        _tame_combobox(self._auto_play_combo, self._content_canvas)
        row_auto.add(ttk.Checkbutton(row_auto, text="杀旧进程", variable=self._manual_kill_prev_var,
                                     command=self._save_manual_kill_settings), padx=(12, 0))
        row_auto.add(ttk.Checkbutton(row_auto, text="全局直连", variable=self._force_direct_var,
                                     command=self._save_force_direct_settings), padx=(12, 0))
        row_auto.add(ttk.Label(row_auto, text="防抖(秒):"), padx=(12, 2))
        self._debounce_var = tk.DoubleVar(value=self._config.get("manual_click_debounce", 2.0))
        debounce_spin = ttk.Spinbox(row_auto, from_=0.5, to=10.0, increment=0.5,
                                     textvariable=self._debounce_var, width=5)
        row_auto.add(debounce_spin, padx=(0, 4))
        _bind_wheel_scroll(debounce_spin, self._content_canvas)
        debounce_spin.bind("<FocusOut>", lambda e: self._save_debounce_settings())
        _bind_enter_commit(debounce_spin, self._save_debounce_settings)

    def _build_recording_panel(self) -> None:
        pd = dict(padx=8, pady=4)
        rec_wrapper = tk.Frame(self._content_frame, highlightbackground="#888", highlightthickness=1, bd=0, bg="#e0e0e0")
        rec_wrapper.pack(fill="x", **pd)
        rec_wrapper.bind("<Button-1>", lambda e: self.focus_set())
        frm_rec = ttk.LabelFrame(rec_wrapper, text="录制", padding=8)
        frm_rec.pack(fill="x", expand=True)

        row_rec = ttk.Frame(frm_rec)
        row_rec.pack(fill="x")
        ttk.Label(row_rec, text="默认保存目录:").pack(side="left")
        self._save_dir_var = tk.StringVar(value=self._config.get("save_dir", ""))
        self._save_dir_entry = ttk.Entry(row_rec, textvariable=self._save_dir_var, width=40)
        self._save_dir_entry.pack(side="left", padx=(4, 4), fill="x", expand=True)
        _bind_enter_commit(self._save_dir_entry, self._commit_save_dir)
        ttk.Button(row_rec, text="浏览", command=self._browse_dir).pack(side="left")

        row_audio = ttk.Frame(frm_rec)
        row_audio.pack(fill="x", pady=(6, 0))
        self._audio_rec_var = tk.BooleanVar(value=bool(self._config.get("audio_record", False)))
        ttk.Checkbutton(row_audio, text="录制 AirPlay 音频", variable=self._audio_rec_var,
                        command=self._save_audio_output).pack(side="left")
        self._audio_output_var = tk.StringVar(value=self._config.get("audio_output", ""))
        self._audio_output_entry = ttk.Entry(row_audio, textvariable=self._audio_output_var, width=30)
        self._audio_output_entry.pack(side="left", padx=(8, 0), fill="x", expand=True)
        _bind_enter_commit(self._audio_output_entry, self._commit_audio_output)
        ttk.Button(row_audio, text="浏览", command=self._browse_audio_dir).pack(side="left")

        self._progress_var = tk.StringVar(value="")
        self._progress_pct_var = tk.StringVar(value="")
        row_progress_title = ttk.Frame(frm_rec)
        row_progress_title.pack(fill="x", pady=(4, 0))
        ttk.Label(row_progress_title, text="录制进度:").pack(side="left")
        ttk.Label(row_progress_title, textvariable=self._progress_var, foreground="green").pack(side="left", padx=(8, 0))
        ttk.Label(row_progress_title, textvariable=self._progress_pct_var, foreground="green").pack(side="right")
        self._progress_bar = ttk.Progressbar(frm_rec, mode="determinate")
        self._progress_bar.pack(fill="x", pady=(2, 0))

        row_rec_ctrl = ttk.Frame(frm_rec)
        row_rec_ctrl.pack(fill="x", pady=(6, 0))
        self._rec_btn = ttk.Button(row_rec_ctrl, text="录制", command=self._on_record_click, width=8, state="disabled")
        self._rec_btn.pack(side="left", padx=4)
        self._stop_rec_btn = ttk.Button(row_rec_ctrl, text="停止录制", command=self._stop_recording, width=10, state="disabled")
        self._stop_rec_btn.pack(side="left", padx=4)
        self._rec_status_var = tk.StringVar(value="")
        ttk.Label(row_rec_ctrl, textvariable=self._rec_status_var, foreground="purple").pack(side="left", padx=16)

    def _build_log_panel(self) -> None:
        pd = dict(padx=8, pady=4)
        log_inner = ttk.Frame(self._paned)
        log_inner.pack_propagate(False)
        log_inner.configure(height=135)
        # stretch="always" lets the log share the extra height when the window
        # is enlarged; with "never" it stayed at 135 px and the log area never
        # adapted. Dragging the sash still sets a manual split.
        self._paned.add(log_inner, minsize=70, stretch="always")
        tk.Frame(log_inner, height=3, bg="#888").pack(fill="x", pady=(0, 4))

        row_bottom = ttk.Frame(log_inner)
        row_bottom.pack(side="bottom", fill="x", **pd)
        self._log_tab_var = tk.StringVar(value="current")
        self._log_current_rb = ttk.Radiobutton(row_bottom, text="当前日志",
                                                variable=self._log_tab_var, value="current",
                                                command=self._switch_log_tab, takefocus=0)
        self._log_current_rb.pack(side="left", padx=2)
        self._log_history_rb = ttk.Radiobutton(row_bottom, text="历史日志",
                                                variable=self._log_tab_var, value="history",
                                                command=self._switch_log_tab, takefocus=0)
        self._log_history_rb.pack(side="left", padx=2)
        self._verbose_cb = ttk.Checkbutton(row_bottom, text="启用调试日志",
                                            variable=self._verbose_var, command=self._on_verbose_change)
        self._verbose_cb.pack(side="left", padx=(12, 2))
        self._clear_btn = ttk.Button(row_bottom, text="清除当前日志", command=self._clear_log)
        self._clear_btn.pack(side="right", padx=2)

        log_wrapper = tk.Frame(log_inner, highlightbackground="#888", highlightthickness=1, bd=0, bg="#e0e0e0")
        log_wrapper.pack(fill="both", expand=True, **pd)
        frm_log = ttk.LabelFrame(log_wrapper, text="日志", padding=8)
        frm_log.pack(fill="both", expand=True)

        self._log_container = ttk.Frame(frm_log)
        self._log_container.pack(fill="both", expand=True)

        self._current_log_frame = ttk.Frame(self._log_container)
        self._log_text = tk.Text(self._current_log_frame, height=8, wrap="word",
                                 state="normal", relief="sunken", bd=1,
                                 bg="#fafafa",
                                 selectbackground="#3399FF", selectforeground="white")
        self._log_text.pack(fill="both", expand=True)
        self._log_text.tag_configure("sel", background="#3399FF", foreground="white")
        self._log_text.tag_raise("sel")
        self._log_text.bind("<Key>", self._block_log_edit_keys)
        self._add_log_copy_menu(self._log_text)

        self._history_log_frame = ttk.Frame(self._log_container)
        self._history_log_text = tk.Text(self._history_log_frame, height=8, wrap="word",
                                          state="normal", relief="sunken", bd=1,
                                          bg="#fafafa",
                                          selectbackground="#3399FF", selectforeground="white")
        self._history_log_text.pack(fill="both", expand=True)
        self._history_log_text.tag_configure("sel", background="#3399FF", foreground="white")
        self._history_log_text.tag_raise("sel")
        self._history_log_text.bind("<Key>", self._block_log_edit_keys)
        self._add_log_copy_menu(self._history_log_text)

        self._log_tab = "current"
        self._current_log_frame.pack(fill="both", expand=True)

    def _browse_dir(self) -> None:
        path = filedialog.askdirectory(title="选择保存目录", parent=self)
        if path:
            self._save_dir_var.set(path)
            self._save_dir_changed()

    def _save_dir_changed(self) -> None:
        self._config["save_dir"] = self._save_dir_var.get().strip()
        _save_config(self._config)

    def _commit_save_dir(self) -> None:
        """Trim the path shown in the entry, then persist it."""
        self._save_dir_var.set(self._save_dir_var.get().strip())
        self._save_dir_changed()

    def _browse_audio_dir(self) -> None:
        path = filedialog.askdirectory(title="选择音频保存目录", parent=self)
        if path:
            self._audio_output_var.set(path)
            self._save_audio_output()

    def _save_audio_output(self) -> None:
        self._config["audio_output"] = self._audio_output_var.get().strip()
        self._config["audio_record"] = self._audio_rec_var.get()
        _save_config(self._config)

    def _commit_audio_output(self) -> None:
        """Trim the path shown in the entry, then persist it."""
        self._audio_output_var.set(self._audio_output_var.get().strip())
        self._save_audio_output()

    def _commit_device_name(self) -> None:
        """Trim the name and keep the entry showing what was actually stored."""
        name = self._name_var.get().strip() or "screen-mirroring-capture"
        self._name_var.set(name)
        self._save_device_settings()

    def _restore_defaults(self) -> None:
        self._name_var.set("screen-mirroring-capture")
        self._bind_ip_var.set("自动检测")
        for proto in PROTOCOLS:
            self._proto_vars[proto].set(True)
            self._port_vars[proto].set(str(_DEFAULT_PORTS[proto]))
        self._save_device_settings()

    @staticmethod
    def _collect_adapters() -> tuple[list[str], dict[str, str]]:
        """Return (combobox labels, label → IP) for the current adapters."""
        labels = ["自动检测"]
        mapping: dict[str, str] = {"自动检测": ""}
        for ip, name in list_adapters():
            label = f"{ip} ({name})"
            labels.append(label)
            mapping[label] = ip
        return labels, mapping

    def _refresh_adapters(self) -> None:
        """Re-read the adapter list and drop a selection that no longer exists.

        The dropdown is filled when the window is built; an IP picked then can
        be gone by the time the user hits 开始 (Wi-Fi roamed to another network,
        VPN adapter removed, DHCP lease changed). Binding to it raises
        WSAEADDRNOTAVAIL and every protocol fails to start for no visible
        reason, so re-read before each run.
        """
        labels, mapping = self._collect_adapters()
        self._adapter_map = mapping
        try:
            self._net_combo.configure(values=labels)
        except tk.TclError:
            return
        current = self._bind_ip_var.get()
        if current not in mapping:
            log.warning("网卡 %s 已不在本机，已切换为自动检测", current)
            self._bind_ip_var.set("自动检测")

    def _save_device_settings(self) -> None:
        self._config["device_name"] = self._name_var.get().strip() or "screen-mirroring-capture"
        selected_label = self._bind_ip_var.get()
        self._config["bind_ip"] = self._adapter_map.get(selected_label, "")
        saved_protos = {}
        for proto in PROTOCOLS:
            default = _DEFAULT_PORTS[proto]
            port = _parse_port(self._port_vars[proto].get())
            if port is None:
                # Keep the stored value honest and show the user the real value
                # instead of letting an unparseable entry reach capture().
                port = default
                self._port_vars[proto].set(str(default))
            saved_protos[proto] = {
                "enabled": self._proto_vars[proto].get(),
                "port": port,
            }
        self._config["protocols"] = saved_protos
        _save_config(self._config)

    def _on_verbose_change(self) -> None:
        self._config["verbose"] = self._verbose_var.get()
        _save_config(self._config)
        level = logging.DEBUG if self._verbose_var.get() else logging.INFO
        logging.getLogger().setLevel(level)

    def _setup_logging(self) -> None:
        level = logging.DEBUG if self._config.get("verbose") else logging.INFO
        logging.getLogger().setLevel(level)
        self._text_handler = PersistentTextHandler(self._log_text, self)
        self._text_handler.setLevel(logging.DEBUG)
        formatter = logging.Formatter("%(asctime)s [%(levelname)s] [%(name)s.%(funcName)s] %(message)s", datefmt="%H:%M:%S")
        self._text_handler.setFormatter(formatter)
        logging.getLogger().addHandler(self._text_handler)
        self._current_log_file = self._text_handler.log_file

    def _show_history(self) -> None:
        HistoryDialog(self)

    def _start(self) -> None:
        # ── Validate everything up front ──────────────────────────────
        # Nothing here may touch the running state: an invalid entry must
        # leave the UI exactly as it was, not half-started.
        protos = [p for p in PROTOCOLS if self._proto_vars[p].get()]
        if not protos:
            _show_warning(self, "提示", "请至少启用一个协议（DLNA / AirPlay / Cast）")
            return

        ports: dict[str, int] = {}
        for proto in PROTOCOLS:
            port = _parse_port(self._port_vars[proto].get())
            if port is None:
                _show_warning(
                    self, "提示",
                    f"{proto.upper()} 端口无效，请填写 1-65535 之间的整数",
                )
                self._port_entries[proto].focus_set()
                return
            ports[proto] = port

        used: dict[int, str] = {}
        for proto in protos:
            other = used.get(ports[proto])
            if other is not None:
                _show_warning(
                    self, "提示",
                    f"{other.upper()} 与 {proto.upper()} 端口冲突（都是 {ports[proto]}），请修改",
                )
                return
            used[ports[proto]] = proto

        audio_output = None
        if self._audio_rec_var.get():
            if "airplay" not in protos:
                _show_warning(self, "提示", "录制 AirPlay 音频需要启用 AirPlay 协议")
                return
            folder = self._audio_output_var.get().strip()
            if not folder:
                _show_warning(self, "提示", "请选择 AirPlay 音频保存目录")
                return
            try:
                Path(folder).mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                _show_warning(self, "提示", f"无法创建音频保存目录：{exc}")
                return
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            audio_output = str(Path(folder) / f"airplay_audio_{stamp}.aac")

        # ── Commit ────────────────────────────────────────────────────
        # Re-read the NICs first: the list was built when the window opened,
        # and a stale address would make every protocol fail to bind.
        self._refresh_adapters()
        self._save_device_settings()
        self._stop_event.clear()
        self._capture_count = 0
        self._set_running(True)
        bind_ip = self._adapter_map.get(self._bind_ip_var.get(), "")
        if not bind_ip:
            # Auto mode: resolve for this run only. Writing the result back
            # into the combobox would pin the address, so a later network
            # change would leave every start binding a dead IP.
            bind_ip = get_lan_ip()
            log.info("自动检测网卡，本次绑定 %s", bind_ip)
        self._capture_thread = threading.Thread(
            target=self._capture_thread_fn,
            args=(self._config["device_name"], ports, protos, bind_ip, audio_output),
            # Read the Tk variable on this (UI) thread: the worker must not touch Tk.
            kwargs={"continuous": self._continuous_var.get()},
            daemon=True,
        )
        self._capture_thread.start()

    def _stop(self) -> None:
        # Calling this twice is harmless (the event is just re-set): the button
        # stays live while "停止中" so a stuck shutdown never locks the UI.
        self._stop_event.set()
        self._set_run_state("stopping")
        self._show_status("● 正在停止...", "orange")

    def _toggle_capture(self) -> None:
        """Single button: start when idle, stop when running."""
        if self._running:
            self._stop()
        else:
            self._start()

    def _set_run_state(self, mode: str) -> None:
        """Update the merged start/stop button (idle / running / stopping)."""
        if not hasattr(self, "_run_btn"):
            return
        text = _RUN_BTN_TEXT.get(mode, _RUN_BTN_TEXT["idle"])
        try:
            self._run_btn.configure(text=text)
        except tk.TclError:
            pass

    def _open_in_player(self, player_name: str, url: str | None = None) -> None:
        """Open captured URL in a specific player by name."""
        log.debug(">>> _open_in_player: player=%s url_in=%s", player_name, url[:60] if url else None)
        now = time.monotonic()
        debounce = self._config.get("manual_click_debounce", 2.0)
        elapsed = now - self._last_manual_click_time
        log.debug("    debounce: elapsed=%.3fs threshold=%.3fs", elapsed, debounce)
        if elapsed < debounce:
            log.debug("    <<< debounce blocked")
            return
        self._last_manual_click_time = now
        url = url or self._url_var.get()
        if not url and self._playlist_urls:
            url = self._playlist_urls[0]["url"]
        log.debug("    resolved url=%s playlist_len=%d", url[:60] if url else None, len(self._playlist_urls))
        if not url:
            log.debug("    <<< no URL, returning")
            return
        players = self._config.get("players", {})
        entry = players.get(player_name)
        if not entry:
            log.debug("    <<< player '%s' not configured", player_name)
            _show_warning(self, "提示", f"播放器 {player_name} 未配置")
            return
        path_or_cmd = _get_player_path(entry)
        player_path = _find_player_executable(path_or_cmd)
        log.debug("    _find_player_executable(%s) → %s", path_or_cmd, player_path)
        if not player_path:
            log.debug("    <<< player not found, showing warning")
            _show_warning(self, "提示", f"未找到 {player_name} ({path_or_cmd})，请检查路径或重新添加")
            return
        log.debug("    calling _launch_manual_player ...")
        result = self._launch_manual_player(player_name, url)
        log.debug("    _launch_manual_player returned %s", result)
        if not result:
            _show_error(self, "错误", f"启动播放器 {player_name} 失败")

    def _resolve_player_launch(self, player_name: str, *, manual: bool) -> tuple[str, str, bool] | None:
        """Resolve player executable, lowercase stem, and whether to use playlist mode."""
        entry = self._config.get("players", {}).get(player_name)
        if not entry:
            log.debug("    <<< entry not found")
            return None
        path_or_cmd = _get_player_path(entry)
        protocol = _get_player_manual_protocol(entry) if manual else _get_player_protocol(entry)
        if self._force_direct_var.get():
            protocol = "direct"
        player_path = _find_player_executable(path_or_cmd)
        log.debug("    path_or_cmd=%s  protocol=%s  player_path=%s", path_or_cmd, protocol, player_path)
        if not player_path:
            log.debug("    <<< player_path is None, returning False")
            return None

        stem = Path(player_path).stem.lower()
        if protocol == "auto":
            is_playlist = self._is_playlist_stem(stem)
            log.debug("    协议决策: auto → %s (stem=%s)", "playlist" if is_playlist else "direct", stem)
        elif protocol in ("playlist", "ipc"):
            is_playlist = True
            log.debug("    协议决策: %s → playlist", protocol)
        else:
            is_playlist = False
            log.debug("    协议决策: %s → direct", protocol)
        return player_path, stem, is_playlist

    def _launch_manual_player(self, player_name: str, url: str) -> bool:
        log.debug(">>> _launch_manual_player: player=%s url=%s", player_name, url[:60] if url else None)
        resolved = self._resolve_player_launch(player_name, manual=True)
        if not resolved:
            return False
        player_path, stem, is_playlist = resolved

        is_duplicate = self._config.get("auto_dedupe", False) and any(i["url"] == url for i in self._playlist_urls)
        if is_duplicate:
            log.debug("    列表去重：URL 已存在，不重复添加")
        else:
            self._append_to_playlist(url)

        # IPC 分支：复用已有 mpv 进程，追加不中断
        if is_playlist and "mpv" in stem and self._ipc_pipe and self._player_proc and self._player_proc.poll() is None:
            log.debug("    IPC 追加: pipe=%s url=%s", self._ipc_pipe, url[:60])
            self._write_playlist()
            if self._mpv_ipc_append(url, _get_ipc_mode(self._config)):
                log.debug("    IPC append 成功")
                return True
            log.debug("    IPC 追加失败，回退到新进程")

        # non-mpv 非 IPC 模式：manual_kill_prev 控制是否杀旧进程
        if not (is_playlist and "mpv" in stem):
            if self._manual_kill_prev_var.get():
                log.debug("    终止旧手动播放器进程 (kill_prev=True)")
                self._stop_player()
                for proc in self._manual_player_procs:
                    if proc.poll() is None:
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                self._manual_player_procs.clear()

        # mpv 非 IPC 模式：终止旧 mpv 进程再启动新的
        if is_playlist and "mpv" in stem and self._player_proc and self._player_proc.poll() is None:
            log.debug("    终止旧 mpv 进程")
            self._stop_player()

        try:
            if is_playlist:
                self._write_playlist()
                if "mpv" in stem:
                    if not self._ipc_pipe or not (self._player_proc and self._player_proc.poll() is None):
                        pipe_name = f"smc-mpv-{os.getpid()}"
                        self._ipc_pipe = pipe_name
                    cmd = [player_path, fr"--input-ipc-server=\\.\pipe\{self._ipc_pipe}", "--idle=yes", "--keep-open=yes", str(self._playlist_path)]
                    log.debug("    Popen(mpv playlist+IPC): %s", cmd)
                    self._player_proc = self._spawn_mpv(cmd, f"手动 {player_name}")
                else:
                    cmd = [player_path, str(self._playlist_path)]
                    if "ffplay" in stem:
                        cmd.insert(1, "-nostats")
                    log.debug("    Popen(playlist): %s", cmd)
                    proc = subprocess.Popen(cmd, stderr=subprocess.PIPE)
                    _log_stderr(proc, f"[手动 {player_name}] ")
                    self._track_player_proc(proc)
            else:
                cmd = [player_path, url]
                if "ffplay" in stem:
                    cmd.insert(1, "-nostats")
                log.debug("    Popen(direct): %s", cmd)
                proc = subprocess.Popen(cmd, stderr=subprocess.PIPE)
                _log_stderr(proc, f"[手动 {player_name}] ")
                self._track_player_proc(proc)

            log.debug("    <<< 成功, 返回 True")
            log.info("手动播放 %s: %s", player_name, url)
            return True
        except Exception as exc:
            log.debug("    <<< 异常: %s", exc)
            log.error("手动播放失败: %s", exc)
            return False

    def _play_single_url(self, player_name: str, url: str) -> bool:
        """Play a single URL without adding to playlist or affecting the queue."""
        log.debug(">>> _play_single_url: player=%s url=%s", player_name, url[:60] if url else None)
        players = self._config.get("players", {})
        entry = players.get(player_name)
        if not entry:
            log.debug("    <<< entry not found")
            return False

        path_or_cmd = _get_player_path(entry)
        player_path = _find_player_executable(path_or_cmd)
        if not player_path:
            log.debug("    <<< player not found")
            _show_warning(self, "提示", f"未找到 {player_name} ({path_or_cmd})，请检查路径")
            return False

        log.debug("    player_path=%s", player_path)

        try:
            cmd = [player_path, url]
            if "ffplay" in Path(player_path).stem.lower():
                cmd.insert(1, "-nostats")
            log.debug("    Popen: %s", cmd)
            proc = subprocess.Popen(cmd, stderr=subprocess.PIPE)
            _log_stderr(proc, f"[单次 {player_name}] ")
            self._track_player_proc(proc)
            log.info("单次播放 %s: %s", player_name, url)
            return True
        except Exception as exc:
            log.debug("    <<< 异常: %s", exc)
            log.error("单次播放失败: %s", exc)
            return False

    def _launch_auto_player(self, player_name: str, url: str) -> bool:
        log.debug(">>> _launch_auto_player: player=%s url=%s", player_name, url[:60] if url else None)
        resolved = self._resolve_player_launch(player_name, manual=False)
        if not resolved:
            return False
        player_path, stem, is_playlist = resolved

        if self._config.get("auto_dedupe", False) and any(i["url"] == url for i in self._playlist_urls):
            log.debug("    <<< 自动去重跳过重复 URL: %s", url[:60])
            return True

        self._append_to_playlist(url)
        log.debug("    队列长度=%d", len(self._playlist_urls))

        # IPC 分支：复用已有 mpv 进程，追加不中断
        if is_playlist and "mpv" in stem and self._ipc_pipe and self._player_proc and self._player_proc.poll() is None:
            log.debug("    IPC 追加尝试: pipe=%s gen=%d url=%s", self._ipc_pipe, getattr(self, "_mpv_generation", 0), url[:60])
            self._write_playlist()
            if self._mpv_ipc_append(url, _get_ipc_mode(self._config)):
                log.debug("    <<< IPC append 成功")
                return True
            log.debug("    IPC 追加失败，将重启进程")

        # 终止旧进程
        if self._player_proc and self._player_proc.poll() is None:
            log.debug("    终止旧 mpv (pid=%s)", self._player_proc.pid)
            self._stop_player()

        self._last_player_name = player_name

        try:
            if is_playlist:
                self._write_playlist()
                if "mpv" in stem:
                    pipe_name = f"smc-mpv-{os.getpid()}"
                    self._ipc_pipe = pipe_name
                    cmd = [player_path, fr"--input-ipc-server=\\.\pipe\{pipe_name}", "--idle=yes", "--keep-open=yes", str(self._playlist_path)]
                    log.debug("    Popen(mpv playlist+IPC): %s", cmd)
                    self._player_proc = self._spawn_mpv(cmd, f"自动 {player_name}")
                else:
                    cmd = [player_path, str(self._playlist_path)]
                    if "ffplay" in stem:
                        cmd.insert(1, "-nostats")
                    log.debug("    Popen(playlist): %s", cmd)
                    self._player_proc = subprocess.Popen(cmd, stderr=subprocess.PIPE)
                    _log_stderr(self._player_proc, f"[自动 {player_name}] ")
            else:
                cmd = [player_path, url]
                if "ffplay" in stem:
                    cmd.insert(1, "-nostats")
                log.debug("    Popen(direct): %s", cmd)
                self._player_proc = subprocess.Popen(cmd, stderr=subprocess.PIPE)
                _log_stderr(self._player_proc, f"[自动 {player_name}] ")

            log.debug("    <<< 成功, 返回 True")
            log.info("自动播放 %s: %s", player_name, url)
            return True
        except Exception as exc:
            log.debug("    <<< 异常: %s", exc)
            log.error("自动播放失败: %s", exc)
            return False

    @staticmethod
    def _is_playlist_stem(stem: str) -> bool:
        return any(x in stem for x in ("vlc", "mpc-hc", "mpc-be", "mpv"))

    def _append_to_playlist(self, url: str, remark: str = "") -> None:
        """Append *url* to the queue without blocking the UI thread.

        Metadata already known for the URL is reused immediately; anything
        missing is probed in the background and patched in afterwards.
        """
        self._playlist_urls.append(
            _make_playlist_item(url, self._stream_info_cache.get(url), remark)
        )
        self._write_playlist()
        self._update_player_button_states()
        if url not in self._stream_info_cache:
            self._probe_async(url)

    def _probe_async(self, url: str) -> None:
        """Probe *url* on a worker thread; never blocks Tk."""
        if not url or url in self._stream_info_cache or url in self._probe_pending:
            return
        self._probe_pending.add(url)
        threading.Thread(
            target=self._probe_worker, args=(url,), daemon=True
        ).start()

    def _probe_worker(self, url: str) -> None:
        try:
            data = _get_stream_info(url)
            info = _parse_stream_info(data) if data and not data.get("error") else {}
        except Exception:
            log.debug("probe worker failed for %s", url, exc_info=True)
            info = {}
        self._call_ui(self._apply_probe_result, url, info)

    def _apply_probe_result(self, url: str, info: dict) -> None:
        """Cache probe output and back-fill queue entries waiting for it."""
        self._probe_pending.discard(url)
        self._stream_info_cache[url] = info
        changed = False
        for item in self._playlist_urls:
            if item["url"] != url:
                continue
            if any(item.get(k) for k in _META_FIELDS):
                continue
            for key in _META_FIELDS:
                if info.get(key):
                    item[key] = info[key]
            changed = True
        if changed:
            self._write_playlist()

    def _write_playlist(self) -> None:
        if self._playlist_path is None:
            self._playlist_path = Path(tempfile.gettempdir()) / f"smc_playlist_{os.getpid()}.m3u"
        lines = ["#EXTM3U\n"]
        for item in self._playlist_urls:
            lines.append(f"{item['url']}\n")
        self._playlist_path.write_text("".join(lines), encoding="utf-8")

    def _mpv_ipc_append(self, url: str, mode: str = "append-play") -> bool:
        if not self._ipc_pipe:
            log.debug("IPC append 失败: _ipc_pipe 为空")
            return False
        pipe_path = f"\\\\.\\pipe\\{self._ipc_pipe}"
        try:
            import win32file
            import win32pipe
            import pywintypes
            try:
                handle = win32file.CreateFile(
                    pipe_path,
                    win32file.GENERIC_READ | win32file.GENERIC_WRITE,
                    0, None, win32file.OPEN_EXISTING, 0, None
                )
            except pywintypes.error as e:
                log.warning("IPC CreateFile 失败 pipe=%s: errno=%s msg=%s", self._ipc_pipe, e.args[0], e.args[1])
                return False
            data = json.dumps({"command": ["loadfile", url, mode]}) + "\n"
            try:
                win32file.WriteFile(handle, data.encode("utf-8"))
            except pywintypes.error as e:
                log.warning("IPC WriteFile 失败 pipe=%s url=%s: errno=%s msg=%s", self._ipc_pipe, url, e.args[0], e.args[1])
                win32file.CloseHandle(handle)
                return False
            # Read response to prevent pipe buffer from blocking mpv
            try:
                mode = win32pipe.PIPE_READMODE_MESSAGE | win32pipe.PIPE_NOWAIT
                win32pipe.SetNamedPipeHandleState(handle, mode, None, None)
                _, response = win32file.ReadFile(handle, 4096)
                log.debug("mpv IPC响应: %s", response.decode("utf-8", errors="replace").strip())
            except Exception:
                pass
            win32file.CloseHandle(handle)
            log.debug("IPC append 成功: pipe=%s url=%s", self._ipc_pipe, url)
            return True
        except Exception as e:
            log.warning("IPC append 异常: pipe=%s url=%s: %s", self._ipc_pipe, url, e)
            return False

    def _prune_player_procs(self) -> None:
        """Drop references to manual player processes that already exited.

        Without this the list only ever grew, leaking one Popen object per
        manual playback for the lifetime of the app.
        """
        if not self._manual_player_procs:
            return
        alive: list[subprocess.Popen] = []
        for proc in self._manual_player_procs:
            try:
                if proc.poll() is None:
                    alive.append(proc)
            except Exception:
                continue
        if len(alive) != len(self._manual_player_procs):
            self._manual_player_procs[:] = alive

    def _track_player_proc(self, proc: subprocess.Popen) -> None:
        """Remember a manual player process, pruning the ones already gone."""
        self._prune_player_procs()
        self._manual_player_procs.append(proc)

    def _stop_player(self) -> None:
        if self._player_proc and self._player_proc.poll() is None:
            try:
                self._player_proc.terminate()
                self._player_proc.wait(timeout=1)
            except Exception:
                try:
                    self._player_proc.kill()
                    self._player_proc.wait(timeout=1)
                except Exception:
                    pass
            log.info("自动播放进程已终止")
        self._player_proc = None
        self._mpv_generation = getattr(self, "_mpv_generation", 0) + 1

    def _reset_mpv_state(self) -> None:
        log.debug("_reset_mpv_state 被调用")
        self._playlist_urls.clear()
        self._ipc_pipe = ""
        self._playlist_path = None
        self._player_proc = None
        self._manual_player_procs.clear()
        log.info("mpv 共享状态已重置")

    def _clear_queue(self) -> None:
        if self._player_proc and self._player_proc.poll() is None:
            try:
                self._player_proc.terminate()
                self._player_proc.wait(timeout=1)
            except Exception:
                try:
                    self._player_proc.kill()
                except Exception:
                    pass
        for proc in self._manual_player_procs:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
        self._reset_mpv_state()
        _show_toast(self, "播放队列已清空")

    def _spawn_mpv(self, cmd: list[str], name: str) -> subprocess.Popen:
        self._mpv_generation = getattr(self, "_mpv_generation", 0) + 1
        gen = self._mpv_generation
        proc = subprocess.Popen(cmd, stderr=subprocess.PIPE)
        _log_stderr(proc, f"[{name} gen={gen}] ")

        def _watch():
            proc.wait()
            log.info("mpv gen=%d 进程退出 (pid=%d)，调度主线程检查", gen, proc.pid)
            self._call_ui(self._on_mpv_exit, gen)

        threading.Thread(target=_watch, daemon=True).start()
        return proc

    def _on_mpv_exit(self, gen: int) -> None:
        current = getattr(self, "_mpv_generation", 0)
        if current == gen:
            log.warning("mpv gen=%d 退出 (pid=%d), 队列长度=%d, 保留队列仅清管道引用",
                        gen, getattr(self, "_player_proc", None) and self._player_proc.pid or 0,
                        len(self._playlist_urls))
            self._player_proc = None
            self._ipc_pipe = ""
        else:
            log.debug("mpv 旧进程 gen=%d 退出，忽略（当前 gen=%d）", gen, current)

    def _save_auto_play_settings(self) -> None:
        self._config["auto_play"] = self._auto_play_var.get()
        self._config["auto_play_player"] = self._auto_play_player_var.get()
        _save_config(self._config)

    def _save_debounce_settings(self) -> None:
        try:
            val = self._debounce_var.get()
        except (tk.TclError, ValueError):
            # Unparseable text (e.g. the box was cleared): fall back to the
            # value that is actually in effect instead of leaving it on screen.
            val = self._config.get("manual_click_debounce", 2.0)
        val = max(0.5, min(10.0, val))
        self._debounce_var.set(val)
        self._config["manual_click_debounce"] = val
        _save_config(self._config)

    def _open_playlist_dialog(self) -> None:
        PlaylistDialog(self)

    def _save_manual_kill_settings(self) -> None:
        self._config["manual_kill_prev"] = self._manual_kill_prev_var.get()
        _save_config(self._config)

    def _save_force_direct_settings(self) -> None:
        self._config["force_direct"] = self._force_direct_var.get()
        _save_config(self._config)

    def _layout_player_buttons(self) -> None:
        """Create or re-flow the player buttons for the current width.

        Widgets are only (re)created when the player list actually changed;
        a plain resize just repositions the existing ones inside the FlowFrame.
        """
        if self._layout_in_progress:
            return
        self._layout_in_progress = True
        try:
            players = list(self._config.get("players", {}))
            if list(self._player_buttons) != players:
                self._create_player_buttons(players)
            self._player_buttons_frame.relayout()
        finally:
            self._layout_in_progress = False

    def _create_player_buttons(self, players: list[str]) -> None:
        frame = self._player_buttons_frame
        frame.clear()
        self._player_buttons.clear()
        frame.add(ttk.Label(frame, text="播放器:"))
        for name in players:
            btn = ttk.Button(frame, text=f"▶ {name}",
                             command=lambda n=name: self._open_in_player(n))
            frame.add(btn, padx=(4, 0))
            self._player_buttons[name] = btn
        self._edit_btn = ttk.Button(frame, text="编辑", command=self._open_player_dialog)
        frame.add(self._edit_btn, padx=(4, 0))
        self._update_player_button_states()

    def _rebuild_player_buttons(self) -> None:
        """Rebuild the player buttons in the capture card."""
        if not hasattr(self, "_player_buttons_frame"):
            return
        self._player_buttons.clear()
        self._layout_player_buttons()

    def _update_player_button_states(self) -> None:
        """Refresh player button enabled/disabled based on URL and playlist."""
        state = "normal" if (self._url_var.get() or self._playlist_urls) else "disabled"
        for name, btn in self._player_buttons.items():
            try:
                btn.configure(state=state)
            except tk.TclError:
                pass

    def _on_players_changed(self) -> None:
        self._rebuild_player_buttons()
        names = list(self._config.get("players", {}).keys())
        self._auto_play_combo.configure(values=names)
        if self._auto_play_player_var.get() not in names:
            self._auto_play_player_var.set("")
        self._reset_mpv_state()

    def _open_player_dialog(self) -> None:
        """Open the player management dialog."""
        players = self._config.get("players", {})
        PlayerDialog(self, players, self._on_players_changed)

    def _on_record_click(self) -> None:
        url = self._url_var.get()
        if not url:
            return
        save_dir = self._save_dir_var.get().strip()
        dialog = RecordDialog(self, url, save_dir, stream_duration=self._stream_duration)
        result = dialog.show()
        if result:
            rec_url, output, duration = result
            self._start_recording(rec_url, output, duration)

    def _capture_thread_fn(
        self, name: str, ports: dict[str, int], protocols: list[str],
        bind_ip: str = "",
        audio_output: str | None = None, audio_duration: float | None = None,
        continuous: bool = False,
    ) -> None:
        try:
            url = capture(
                name=name, port=ports.get("dlna", 9090),
                airplay_port=ports.get("airplay", 9091), cast_port=ports.get("cast", 8009),
                protocols=protocols, stop_event=self._stop_event,
                on_url=lambda u: self._call_ui(self._on_url, u),
                on_play=lambda: self._call_ui(self._on_auto_play),
                audio_output=audio_output, audio_duration=audio_duration,
                bind_ip=bind_ip or None,
                continuous=continuous,
            )
            if url is None:
                pass
        except Exception as exc:
            log.error("捕获失败: %s", exc)
            self._call_ui(self._on_start_failed, str(exc))
        finally:
            self._call_ui(self._set_running, False)

    def _on_start_failed(self, detail: str) -> None:
        """Report why capture could not start, and keep it on screen.

        Previously the error status was queued *before* ``_set_running(False)``
        and got overwritten by "● 已停止" a few milliseconds later, leaving the
        user with a silently idle window.
        """
        self._start_error = detail
        self._show_status("● 启动失败", "red")
        _show_warning(self, "启动失败", detail)

    def _on_url(self, url: str) -> None:
        self._load_url_to_ui(url)
        if self._continuous_var.get():
            self._capture_count += 1
            self._show_status(f"● 持续捕获中 ({self._capture_count})", "green")
        elif self._auto_play_var.get():
            player_name = self._auto_play_player_var.get()
            if player_name and url:
                self._schedule_auto_play(player_name, url)

    def _schedule_auto_play(self, player_name: str, url: str) -> None:
        def do_launch():
            try:
                now = time.time()
                if url == self._auto_play_last_url and now - self._auto_play_last_ts < 3.0:
                    return
                self._auto_play_last_url = url
                self._auto_play_last_ts = now
                self._launch_auto_player(player_name, url)
            except Exception as exc:
                log.error("自动播放失败: %s", exc)
        self.after(100, do_launch)

    def _on_auto_play(self) -> None:
        if not self._auto_play_var.get():
            return
        if not self._continuous_var.get():
            return
        player_name = self._auto_play_player_var.get()
        url = self._url_var.get()
        if not player_name or not url:
            return
        self._launch_auto_player(player_name, url)

    def _load_url_to_ui(self, url: str, record_history: bool = True, remark: str = "", from_history: bool = False) -> None:
        """Load a URL into the capture card UI."""
        self._url_var.set(url)
        self._update_player_button_states()
        self._info_var.set("获取流信息中...")
        self._remark_var.set(remark)
        self._update_remark_mode()
        if from_history:
            self._url_prefix_var.set("历史URL:")
            self._url_prefix_label.configure(foreground="green")
        else:
            self._url_prefix_var.set("捕获URL:")
            self._url_prefix_label.configure(foreground="blue")
            self._show_status("● 已捕获", "blue")
        self._rec_status_var.set("")
        self._rec_btn.configure(state="normal")
        for btn in self._player_buttons.values():
            btn.configure(state="normal")
        # Snapshot the remark and bump probe sequence on the Tk thread so an
        # older slow ffprobe never overwrites a newer captured URL's metadata.
        self._probe_seq += 1
        seq = self._probe_seq
        threading.Thread(
            target=self._fetch_stream_info,
            args=(url, record_history, self._remark_var.get(), seq),
            daemon=True,
        ).start()

    def _fetch_stream_info(
        self, url: str, record_history: bool = True, remark: str = "", seq: int = 0
    ) -> None:
        """Probe *url* for stream metadata (worker thread — no Tk access)."""
        data = _get_stream_info(url)
        if data.get("error"):
            log.warning("流信息解析不可用: %s", data["error"])
            self._call_ui(
                self._apply_stream_info,
                seq,
                url,
                None,
                "流信息: 解析失败（未找到 ffprobe，可在 config.json 配置 ffmpeg_dir，或安装 ffmpeg 到 PATH）",
                None,
            )
            if record_history:
                _add_history_record(url, {}, remark=remark)
            return
        info = _parse_stream_info(data)
        duration_val: float | None = None
        duration_str = info.get("duration", "未知")
        if duration_str not in ("未知", "直播中"):
            try:
                parts = duration_str.split(":")
                if len(parts) == 3:
                    duration_val = float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])
                elif len(parts) == 2:
                    duration_val = float(parts[0]) * 60 + float(parts[1])
            except (ValueError, IndexError):
                duration_val = None
        line1, line2 = _format_stream_info(info)
        combined = f"{line1}  {line2}" if line2 else line1
        self._call_ui(self._apply_stream_info, seq, url, duration_val, combined, info)

        # Save to history
        if record_history:
            _add_history_record(url, info, remark=remark)

    def _apply_stream_info(
        self,
        seq: int,
        url: str,
        duration_val: float | None,
        display_text: str,
        info: dict | None,
    ) -> None:
        """Apply probe results on the UI thread; drop stale UI updates."""
        if info is not None:
            self._apply_probe_result(url, info)
        if seq and seq != self._probe_seq:
            return
        self._stream_duration = duration_val
        self._info_var.set(display_text)

    def _update_remark_mode(self) -> None:
        for child in self._remark_frame.winfo_children():
            child.destroy()
        lbl = ttk.Label(self._remark_frame, textvariable=self._remark_var, foreground="blue")
        lbl.pack(fill="x")
        remark = self._remark_var.get()
        self._remark_btn.configure(text="编辑备注" if remark else "添加备注")

    def _edit_remark_dialog(self) -> None:
        url = self._url_var.get()
        if not url:
            _show_toast(self, "请先捕获 URL")
            return
        dialog = _new_toplevel(self)
        dialog.title("编辑备注")
        dialog.resizable(False, False)
        frm = ttk.Frame(dialog, padding=16)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text="备注:").pack(anchor="w")
        var = tk.StringVar(value=self._remark_var.get())
        entry = ttk.Entry(frm, textvariable=var, width=40)
        entry.pack(fill="x", pady=(4, 12))
        entry.focus_set()
        entry.selection_range(0, "end")
        btn_frm = ttk.Frame(frm)
        btn_frm.pack(fill="x")

        def on_save() -> None:
            remark = var.get().strip()
            self._remark_var.set(remark)
            if url:
                with _HISTORY_LOCK:
                    records = _load_history()
                    for record in reversed(records):
                        if record["url"] == url:
                            record["remark"] = remark
                            break
                    _save_history(records)
            self._update_remark_mode()
            dialog.destroy()

        def on_cancel() -> None:
            dialog.destroy()

        ttk.Button(btn_frm, text="取消", command=on_cancel, width=8).pack(side="right", padx=(4, 0))
        ttk.Button(btn_frm, text="保存", command=on_save, width=8).pack(side="right")
        entry.bind("<Return>", lambda e: on_save())

        dialog.update_idletasks()
        dw, dh = dialog.winfo_width(), dialog.winfo_height()
        x = self.winfo_rootx() + (self.winfo_width() - dw) // 2
        y = self.winfo_rooty() + (self.winfo_height() - dh) // 2
        dialog.geometry(f"+{x}+{y}")
        dialog.grab_set()
        dialog.wait_window()
        self.focus_set()

    def _start_recording(self, url: str, output: str, duration: float | None = None) -> None:
        ffmpeg = _find_tool("ffmpeg")
        if not ffmpeg:
            _show_error(self, "错误", "未找到 ffmpeg/ffprobe，请在 config.json 配置 ffmpeg_dir，或安装 ffmpeg 到 PATH")
            return
        cmd = _build_record_cmd(ffmpeg, url, output, duration)
        log.info("开始录制 → %s", output)
        self._recording = True
        self._record_stop_requested = False
        self._stop_rec_btn.configure(state="normal")
        self._rec_btn.configure(state="disabled")
        self._rec_status_var.set(f"● 录制中  {Path(output).name}")
        self._progress_var.set("进度: 准备中...")
        self._progress_pct_var.set("0%")
        self._progress_bar["value"] = 0

        def _run_record():
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.PIPE, universal_newlines=True, bufsize=1,
                                        creationflags=_NO_WINDOW)
                self._record_proc = proc
                stderr_lines: deque[str] = deque(maxlen=200)
                for line in proc.stderr:
                    stderr_lines.append(line.rstrip())
                    info = _parse_ffmpeg_progress(line)
                    if info:
                        self._call_ui(self._update_progress, info, duration)
                proc.wait()
                if proc.returncode == 0 or (proc.returncode == 255 and self._record_stop_requested):
                    self._call_ui(log.info, "录制完成 → %s", output)
                    self._call_ui(self._rec_status_var.set, f"● 录制完成  {Path(output).name}")
                    self._call_ui(lambda: self._progress_var.set(re.sub(
                        r' \| 速度: [\d.]+x', ' | 速度: 0x', self._progress_var.get()
                    )))
                    self._call_ui(lambda u=url, o=output: _mark_history_record(u, o))
                else:
                    for err_line in stderr_lines:
                        if not err_line.startswith(("frame=", "size=", "speed=", "Output", "Stream mapping", "Press", "  ")):
                            self._call_ui(log.warning, "  ffmpeg: %s", err_line)

                    self._call_ui(log.warning, "录制进程退出，返回码 %d (0x%08X)", proc.returncode, proc.returncode)
                    self._call_ui(lambda: self._rec_status_var.set(f"● 录制失败 {Path(output).name} (返回码 {proc.returncode})"))
            except Exception as exc:
                self._call_ui(log.error, "录制失败: %s", exc)
                self._call_ui(self._rec_status_var.set, "● 录制失败")
            finally:
                self._record_proc = None
                self._recording = False
                self._call_ui(lambda: self._stop_rec_btn.configure(state="disabled"))
                self._call_ui(lambda: self._rec_btn.configure(state="normal") if self._url_var.get() else None)

        threading.Thread(target=_run_record, daemon=True).start()

    def _update_progress(self, info: dict, total_duration: float | None) -> None:
        effective_total = total_duration or self._stream_duration
        if self._stream_duration and total_duration and total_duration > self._stream_duration:
            effective_total = self._stream_duration
        parts = []
        if "time" in info:
            parts.append(f"时间: {info['time']}")
            if effective_total:
                parts.append(f" / 总时长: {_format_duration(effective_total)}")
        if "size" in info:
            parts.append(f" | 大小: {_format_size(info['size'])}")
        if "speed" in info:
            parts.append(f" | 速度: {info['speed']}")
        self._progress_var.set("".join(parts))
        if effective_total and "time" in info:
            pct = min((_parse_time_to_seconds(info["time"]) / effective_total) * 100, 100)
            self._progress_bar["value"] = pct
            self._progress_pct_var.set(f"{pct:.0f}%")
        else:
            self._progress_pct_var.set("")

    def _stop_recording(self) -> None:
        proc = self._record_proc
        if proc and proc.poll() is None:
            self._record_stop_requested = True
            try:
                proc.stdin.write("q\n")
                proc.stdin.flush()
                proc.stdin.close()
            except Exception:
                pass
            log.info("正在停止录制...")

    def _set_running(self, running: bool) -> None:
        self._running = running
        if running:
            self._start_error = ""
            self._set_run_state("running")
            self._show_status("● 运行中...", "green")
            # Disable device settings
            self._name_entry.configure(state="disabled")
            self._net_combo.configure(state="disabled")
            for proto in PROTOCOLS:
                self._proto_checkbuttons[proto].configure(state="disabled")
                self._port_entries[proto].configure(state="disabled")
            self._restore_btn.configure(state="disabled")
            self._continuous_cb.configure(state="disabled")
        else:
            self._set_run_state("idle")
            # Enable device settings
            self._name_entry.configure(state="normal")
            self._net_combo.configure(state="readonly")
            for proto in PROTOCOLS:
                self._proto_checkbuttons[proto].configure(state="normal")
                self._port_entries[proto].configure(state="normal")
            self._restore_btn.configure(state="normal")
            self._continuous_cb.configure(state="normal")
            if self._start_error:
                self._show_status("● 启动失败", "red")
                return
            cnt = self._capture_count
            if cnt and self._continuous_var.get():
                self._show_status(f"● 已停止 (共捕获 {cnt} 个)", "red")
            else:
                self._show_status("● 已停止", "red")

    def _call_ui(self, fn: Callable, *args) -> None:
        self._ui_queue.put((fn, args))

    def _drain_pending_calls(self) -> None:
        if self._closing:
            return
        if self._draining:
            # A modal dialog opened from a callback re-enters the event loop;
            # without this guard every re-entry would add another timer chain.
            return
        self._draining = True
        try:
            while not self._closing:
                try:
                    fn, args = self._ui_queue.get_nowait()
                except queue.Empty:
                    break
                try:
                    fn(*args)
                except Exception:
                    pass
        finally:
            self._draining = False
        self._drain_job = self.after(50, self._drain_pending_calls)

    def _show_status(self, text: str, color: str) -> None:
        self._status_var.set(text)
        self._status_label.configure(foreground=color)

    def _copy_url(self) -> None:
        url = self._url_var.get()
        if url:
            self.clipboard_clear()
            self.clipboard_append(url)

    @staticmethod
    def _add_log_copy_menu(text_widget: tk.Text) -> None:
        """Add right-click context menu with Copy and Select All to a log text widget."""
        menu = tk.Menu(text_widget, tearoff=0)
        menu.add_command(label="复制", command=lambda: text_widget.event_generate("<<Copy>>"))
        menu.add_separator()
        menu.add_command(label="全选", command=lambda: text_widget.tag_add("sel", "1.0", "end"))
        def _show_menu(event):
            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                menu.grab_release()
        text_widget.bind("<Button-3>", _show_menu)

    @staticmethod
    def _block_log_edit_keys(event: tk.Event) -> str | None:
        """Block editing keys but allow copy, select-all, navigation."""
        if event.state & 0x4 and event.keysym.lower() == "c":
            return None
        if event.state & 0x4 and event.keysym.lower() == "a":
            event.widget.tag_add("sel", "1.0", "end")
            return "break"
        if event.keysym in ("Up", "Down", "Left", "Right", "Home", "End",
                           "Prior", "Next", "Tab", "Escape", "F5"):
            return None
        return "break"

    def _switch_log_tab(self) -> None:
        tab = self._log_tab_var.get()
        self._log_tab = tab
        if tab == "current":
            self._history_log_frame.pack_forget()
            self._current_log_frame.pack(fill="both", expand=True)
            self._clear_btn.configure(text="清除当前日志")
        else:
            self._current_log_frame.pack_forget()
            self._history_log_frame.pack(fill="both", expand=True)
            self._clear_btn.configure(text="清除历史日志")
            if not self._history_loaded:
                self._load_history_logs()
                self._history_loaded = True

    def _clear_log(self) -> None:
        """Clear the currently visible log view and log files."""
        if self._log_tab == "current":
            log_text = self._log_text
            msg = "确定要清除当前日志显示和本次运行的日志文件吗？"
            mode = "current"
        else:
            log_text = self._history_log_text
            msg = "确定要清除历史日志显示和历史日志文件吗？"
            mode = "history"

        if _ask_yes_no(self, "确认", msg):
            log_text.delete("1.0", "end")
            if mode == "current":
                self._text_handler.reset_counter()
            _clear_log_files(mode=mode, current_file=self._current_log_file)
            if mode == "current":
                # Continue logging into a brand new file, otherwise the next
                # record re-creates the file we just removed.
                self._current_log_file = self._text_handler.rotate()

    def _load_history_logs(self) -> None:
        """Load historical logs into history log text widget."""
        recent = _load_recent_logs(500)
        if recent:
            for idx, line in enumerate(recent):
                tag = "log_even" if idx % 2 == 0 else "log_odd"
                self._history_log_text.insert("end", line + "\n\n", tag)
            self._history_log_text.see("end")
        else:
            _show_toast(self, "没有找到历史日志")


_FT_FILE = None


def _enable_crash_dumps():
    """Enable hard-crash stack dumps; returns the dump file or None."""
    global _FT_FILE
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        _cleanup_stale_files()
        path = LOG_DIR / f"faulthandler-{time.strftime('%Y%m%d-%H%M%S')}.txt"
        _FT_FILE = path.open("a")
        # Dump only when the process actually crashes. The previous call was
        # dump_traceback_later(45), which wrote a "Timeout (0:00:45)!" dump on
        # every healthy run and hid real signals in noise.
        faulthandler.enable(file=_FT_FILE, all_threads=True)
        return _FT_FILE
    except Exception:
        return None


def _close_crash_dumps() -> None:
    """Disable faulthandler, close the dump handle, and remove empty dump files."""
    global _FT_FILE
    fh = _FT_FILE
    _FT_FILE = None
    if fh is None:
        return
    path = Path(fh.name) if getattr(fh, "name", None) else None
    try:
        faulthandler.disable()
    except Exception:
        pass
    try:
        fh.close()
    except Exception:
        pass
    if path is not None:
        try:
            if path.exists() and path.stat().st_size == 0:
                path.unlink()
        except OSError:
            pass


def _start_hang_watchdog(app: App, ft_file, threshold: float = 90.0, interval: float = 5.0) -> None:
    """Dump all thread stacks when the Tk main loop stops responding.

    A heartbeat driven by ``after`` runs on the UI thread, so a growing gap
    means that thread is blocked. Only one dump is written per stall, and no
    Tk call is ever made from the watchdog thread (that would itself block).
    """
    state = {"beat": time.monotonic()}

    def _beat() -> None:
        state["beat"] = time.monotonic()
        try:
            app.after(int(interval * 1000), _beat)
        except (tk.TclError, RuntimeError):
            pass

    def _watch() -> None:
        while True:
            time.sleep(interval)
            if getattr(app, "_closing", False):
                return
            lag = time.monotonic() - state["beat"]
            if lag < threshold:
                continue
            try:
                log.warning("界面已无响应 %.0f 秒，转储全部线程栈到 %s", lag, ft_file.name)
                faulthandler.dump_traceback(file=ft_file, all_threads=True)
            except Exception:
                pass
            time.sleep(threshold)

    try:
        app.after(0, _beat)
    except (tk.TclError, RuntimeError):
        return
    threading.Thread(target=_watch, daemon=True).start()


# Kept at module level so the mutex/event handles live as long as the process.
_instance_guard: SingleInstance | None = None


def _run_tk_legacy() -> None:
    """Legacy tkinter GUI entry point (fallback when PySide6 is unavailable)."""
    global _instance_guard
    guard = SingleInstance()
    _instance_guard = guard
    if not guard.acquire():
        raised = guard.request_activate() or force_foreground(find_window(APP_TITLE))
        if raised:
            log.info("已有实例在运行，已把它调到前台，本次启动退出")
        else:
            log.warning("已有实例在运行，但未能把它调到前台，本次启动退出")
        raise SystemExit(EXIT_ALREADY_RUNNING)

    ft_file = _enable_crash_dumps()
    app = App()
    guard.listen(lambda: app._call_ui(app._bring_to_front))
    if ft_file is not None:
        _start_hang_watchdog(app, ft_file)
    try:
        app.mainloop()
    finally:
        guard.release()


def run() -> None:
    """Entry point for the GUI.

    Launches the modern PySide6 Media Stream Workbench by default, falling back
    to the legacy tkinter interface only when PySide6 is unavailable or
    ``SMC_FORCE_TK=1`` is set.
    """
    if os.environ.get("SMC_FORCE_TK") != "1":
        try:
            from .ui.main_window import run_app
        except ImportError:
            log.warning("未检测到 PySide6，回退到旧版 tkinter 界面")
        else:
            run_app()
            return
    _run_tk_legacy()


if __name__ == "__main__":
    run()
