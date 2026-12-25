"""Lightweight GUI entry point and backward-compatible helper re-exports.

Launches the modern PySide6 Media Stream Workbench by default without importing
``tkinter`` or legacy Tk modules. Set ``SMC_FORCE_TK=1`` (or run in an
environment without PySide6) to lazily load the legacy tkinter UI from
``screen_mirroring_capture.gui_tk``.

Launch with::

    python -m screen_mirroring_capture --gui
    screen-mirroring-capture-gui
"""

from __future__ import annotations

import logging
import os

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

log = logging.getLogger(__name__)


def _run_tk_legacy() -> None:
    """Lazily import and run the legacy tkinter GUI."""
    from .gui_tk import _run_tk_legacy as _legacy_entry

    _legacy_entry()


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


def __getattr__(name: str):
    """Lazily forward legacy Tk symbols (e.g. App, HistoryDialog) to gui_tk."""
    from . import gui_tk

    if hasattr(gui_tk, name):
        return getattr(gui_tk, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


if __name__ == "__main__":
    run()
