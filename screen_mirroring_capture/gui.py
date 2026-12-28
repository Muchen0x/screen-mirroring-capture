"""Lightweight PySide6 GUI entry point and backward-compatible helper re-exports.

Launches the modern PySide6 Media Stream Workbench directly via
``screen_mirroring_capture.ui.main_window``.

Launch with::

    python -m screen_mirroring_capture --gui
    screen-mirroring-capture-gui
"""

from __future__ import annotations

from . import PROTOCOLS, capture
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
    _DEFAULT_PORTS,
    _HISTORY_LOCK,
    _IPC_MODE_HINT,
    _META_FIELDS,
    _PROTOCOL_HELP,
    BASE_DIR,
    CONFIG_DIR,
    CONFIG_FILE,
    HISTORY_FILE,
    IPC_MODE_QUEUE,
    IPC_MODE_REPLACE,
    IPC_MODE_SWITCH,
    IPC_MODES,
    LOG_DIR,
    MAX_HISTORY_LOG_SIZE,
    MAX_HISTORY_RECORDS,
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


def run() -> None:
    """Entry point for the PySide6 Media Stream Workbench GUI."""
    from .ui.main_window import main as _main

    _main()


main = run

__all__ = [
    "BASE_DIR",
    "CONFIG_DIR",
    "CONFIG_FILE",
    "EXIT_ALREADY_RUNNING",
    "HISTORY_FILE",
    "IPC_MODES",
    "IPC_MODE_QUEUE",
    "IPC_MODE_REPLACE",
    "IPC_MODE_SWITCH",
    "LOG_DIR",
    "MAX_HISTORY_LOG_SIZE",
    "MAX_HISTORY_RECORDS",
    "PROTOCOLS",
    "SingleInstance",
    "_DEFAULT_PORTS",
    "_EXT_MAP",
    "_FORMAT_OPTIONS",
    "_HISTORY_LOCK",
    "_IPC_MODE_HINT",
    "_META_FIELDS",
    "_NO_WINDOW",
    "_PROTOCOL_HELP",
    "_add_history_record",
    "_atomic_write_text",
    "_build_record_cmd",
    "_cleanup_stale_files",
    "_clear_log_files",
    "_detect_format",
    "_find_player_executable",
    "_find_tool",
    "_format_duration",
    "_format_size",
    "_format_stream_info",
    "_get_duration",
    "_get_ipc_mode",
    "_get_player_manual_protocol",
    "_get_player_path",
    "_get_player_protocol",
    "_get_stream_info",
    "_load_config",
    "_load_history",
    "_load_recent_logs",
    "_log_stderr",
    "_make_playlist_item",
    "_mark_history_record",
    "_merge_session_to_history",
    "_parse_ffmpeg_progress",
    "_parse_port",
    "_parse_stream_info",
    "_parse_time_to_seconds",
    "_save_config",
    "_save_history",
    "_seed_default_players",
    "capture",
    "find_window",
    "force_foreground",
    "get_lan_ip",
    "list_adapters",
    "main",
    "run",
    "window_handle",
]


if __name__ == "__main__":
    main()
