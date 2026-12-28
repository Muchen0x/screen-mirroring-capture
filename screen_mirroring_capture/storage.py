"""Configuration, history, log file management, and player/tool discovery."""

from __future__ import annotations

import atexit
import copy
import faulthandler
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
import traceback
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator, TextIO

from .history_db import HistoryRepository

log = logging.getLogger(__name__)

# ── Paths & constants ────────────────────────────────────────

if getattr(sys, "frozen", False):
    if "_MEI" in str(sys.executable):
        BASE_DIR = Path(sys.argv[0]).resolve().parent
    else:
        BASE_DIR = Path(sys.executable).parent
else:
    BASE_DIR = Path(__file__).resolve().parent.parent

CONFIG_DIR = BASE_DIR / "config"
LOG_DIR = BASE_DIR / "log"
CONFIG_FILE = CONFIG_DIR / "config.json"
HISTORY_FILE = CONFIG_DIR / "history.json"
CONFIG_SCHEMA_VERSION = 2
SESSIONS_SUBDIR = "sessions"

MAX_HISTORY_RECORDS = 1000
MAX_HISTORY_LOG_SIZE = 20 * 1024 * 1024  # 20 MB
MAX_CRASH_LOG_SIZE = 2 * 1024 * 1024     # 2 MB

# History storage is mutated from both the UI main thread and ffprobe/recorder
# worker threads, so every mutation must hold this lock.
_HISTORY_LOCK = threading.RLock()

# Default port per protocol — single source of truth for the UI and validation.
_DEFAULT_PORTS: dict[str, int] = {"dlna": 9090, "airplay": 9091, "cast": 8009}

# Playlist metadata fields filled in by an asynchronous ffprobe pass.
_META_FIELDS = ("duration", "resolution", "video_codec", "audio_codec", "bitrate", "fps")

# How a URL is handed to an already-running mpv over the IPC pipe.
#   append-play: append to the queue, start only when nothing is playing
#   replace:     switch to the new URL immediately, dropping the current one
IPC_MODE_QUEUE = "append-play"
IPC_MODE_SWITCH = "append-switch"
IPC_MODE_REPLACE = "replace"
IPC_MODES = (IPC_MODE_QUEUE, IPC_MODE_SWITCH, IPC_MODE_REPLACE)

IPC_MODE_LABELS: dict[str, str] = {
    IPC_MODE_QUEUE: "IPC:排队",
    IPC_MODE_SWITCH: "IPC:切播",
    IPC_MODE_REPLACE: "IPC:替换",
}

IPC_MODE_TOAST_LABELS: dict[str, str] = {
    IPC_MODE_QUEUE: "排队（追加不打断）",
    IPC_MODE_SWITCH: "切播（追加并立即切换，保留列表）",
    IPC_MODE_REPLACE: "替换（清空列表并播放）",
}

_IPC_MODE_HINT = (
    "mpv 正在运行时的点播方式（点击循环切换）：\n\n"
    "▸ 排队（append-play）\n"
    "  新 URL 追加到 mpv 列表末尾，不打断当前播放，播完自动接着播\n\n"
    "▸ 切播（append-switch）\n"
    "  新 URL 追加到 mpv 列表末尾并立刻切换播放，保留之前的列表\n\n"
    "▸ 替换（replace）\n"
    "  清空当前 mpv 列表并立刻播放新 URL"
)

_PROTOCOL_HELP = (
    "各协议选项含义：\n\n"
    "▸ auto（自动模式）— 推荐\n"
    "  根据 URL 扩展名自动选择播放方式：\n"
    "  · .m3u8 / .flv → URL 直接传递给播放器\n"
    "  · 其他格式 → 自动生成 .m3u 播放列表\n"
    "    文件后传递给播放器\n\n"
    "▸ direct（直连模式）\n"
    "  不做任何检测或预处理，直接用原始 URL\n"
    "  重启播放器进程\n\n"
    "▸ playlist（列表模式）\n"
    "  始终生成 .m3u 播放列表文件，再将文件\n"
    "  传递给播放器。适用于 VLC、MPC-HC、\n"
    "  MPC-BE、mpv 等\n\n"
    "▸ ipc（进程通信模式）— 仅 mpv\n"
    "  不启动新进程，通过 Windows 命名管道\n"
    "  向已有 mpv 发送 loadfile 指令。是排队\n"
    "  还是立即切换，可在播放列表窗口底部的\n"
    "  「播放方式」按钮里切换"
)


# ── Player / port helpers ────────────────────────────────────


DEFAULT_MAX_CONCURRENT_RECORDINGS = 1
MAX_CONCURRENT_RECORDINGS_LIMIT = 6
DEFAULT_RECORD_SUBDIR = "screen-mirroring-capture"


def default_videos_dir() -> str:
    """Return the default recording directory under the user's Videos folder.

    On Windows, queries ``SHGetKnownFolderPath(FOLDERID_Videos)`` so folders moved
    via Explorer (Properties -> Location) to another drive or OneDrive are detected,
    then appends ``screen-mirroring-capture``. Falls back to
    ``Path.home() / "Videos" / "screen-mirroring-capture"`` on other platforms or
    on API failure.
    """
    base = str(Path.home() / "Videos")
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class _GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", wintypes.DWORD),
                    ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD),
                    ("Data4", ctypes.c_ubyte * 8),
                ]

            # FOLDERID_Videos: {18989B1D-99B5-455B-841C-AB7C74E4DDFC}
            folder_id = _GUID(
                0x18989B1D,
                0x99B5,
                0x455B,
                (ctypes.c_ubyte * 8)(0x84, 0x1C, 0xAB, 0x7C, 0x74, 0xE4, 0xDD, 0xFC),
            )
            ptr = ctypes.c_void_p()
            shell32 = ctypes.windll.shell32
            ole32 = ctypes.windll.ole32
            shell32.SHGetKnownFolderPath.argtypes = [
                ctypes.POINTER(_GUID),
                wintypes.DWORD,
                wintypes.HANDLE,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            shell32.SHGetKnownFolderPath.restype = ctypes.c_long
            ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
            ole32.CoTaskMemFree.restype = None

            hr = shell32.SHGetKnownFolderPath(ctypes.byref(folder_id), 0, None, ctypes.byref(ptr))
            try:
                if hr == 0 and ptr.value:
                    resolved = ctypes.wstring_at(ptr.value).strip()
                    if resolved:
                        base = os.path.normpath(resolved)
            finally:
                if ptr.value:
                    ole32.CoTaskMemFree(ptr)
        except Exception:
            pass
    return os.path.normpath(os.path.join(base, DEFAULT_RECORD_SUBDIR))


def _get_max_concurrent_recordings(config: dict) -> int:
    """Return clamped max concurrent recording count (1..MAX_CONCURRENT_RECORDINGS_LIMIT)."""
    raw = config.get("max_concurrent_recordings", DEFAULT_MAX_CONCURRENT_RECORDINGS)
    try:
        val = int(raw)
    except (TypeError, ValueError):
        val = DEFAULT_MAX_CONCURRENT_RECORDINGS
    return max(1, min(MAX_CONCURRENT_RECORDINGS_LIMIT, val))


def _get_ipc_mode(config: dict) -> str:
    """Return the configured IPC loadfile mode, falling back to queueing."""
    mode = config.get("mpv_ipc_mode", IPC_MODE_QUEUE)
    return mode if mode in IPC_MODES else IPC_MODE_QUEUE


def _get_player_path(entry: str | dict) -> str:
    if isinstance(entry, dict):
        return entry.get("path", "")
    return entry


def _get_player_protocol(entry: str | dict) -> str:
    if isinstance(entry, dict):
        return entry.get("protocol", "auto")
    return "auto"


def _get_player_manual_protocol(entry: str | dict) -> str:
    if isinstance(entry, dict):
        return entry.get("manual_protocol", "auto")
    return "auto"


def _get_player_icon(entry: str | dict) -> str:
    if isinstance(entry, dict):
        return str(entry.get("icon", "") or "")
    return ""


def _parse_port(raw: object) -> int | None:
    """Parse a port entry.

    Returns:
        The port number, or ``None`` when *raw* is not an integer in 1-65535.
    """
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if 1 <= value <= 65535 else None


def _find_player_executable(path_or_cmd: str | dict) -> str | None:
    raw_path = str(path_or_cmd.get("path", "") or "") if isinstance(path_or_cmd, dict) else path_or_cmd
    if not raw_path:
        log.debug("_find_player_executable: empty input")
        return None
    p = Path(raw_path)
    if p.is_absolute() and p.exists():
        log.debug("_find_player_executable: found at absolute path %s", p)
        return str(p)
    found = shutil.which(raw_path)
    if found:
        log.debug("_find_player_executable: found via PATH → %s", found)
        return found
    if "vlc" in raw_path.lower():
        common = [
            Path("C:/Program Files/VideoLAN/VLC/vlc.exe"),
            Path("C:/Program Files (x86)/VideoLAN/VLC/vlc.exe"),
            Path.home() / "AppData/Local/Programs/VLC/vlc.exe",
        ]
        for fp in common:
            if fp.exists():
                log.debug("_find_player_executable: found VLC at fallback %s", fp)
                return str(fp)
        log.debug("_find_player_executable: VLC fallback paths all missing")
    elif "mpv" in raw_path.lower():
        common = [
            Path("C:/mpv/mpv.exe"),
            Path.home() / "scoop/apps/mpv/current/mpv.exe",
        ]
        for fp in common:
            if fp.exists():
                log.debug("_find_player_executable: found mpv at fallback %s", fp)
                return str(fp)
        log.debug("_find_player_executable: mpv fallback paths all missing")
    else:
        log.debug("_find_player_executable: %s not found anywhere", raw_path)
    return None


def _find_tool(name: str) -> str | None:
    """Locate an ffmpeg-family tool (ffmpeg/ffprobe/ffplay).

    Search order:
      1. config.json optional "ffmpeg_dir" directory
      2. same directory as any configured player executable
      3. PATH via shutil.which
      4. common install locations
    """
    exe_name = f"{name}.exe" if sys.platform == "win32" else name
    try:
        cfg = _load_config()
        ffmpeg_dir = cfg.get("ffmpeg_dir", "")
        if ffmpeg_dir:
            fp = Path(ffmpeg_dir) / exe_name
            if fp.is_file():
                log.debug("_find_tool: %s found via config ffmpeg_dir → %s", name, fp)
                return str(fp)
            log.debug("_find_tool: config ffmpeg_dir %s has no %s", ffmpeg_dir, exe_name)
        for player in (cfg.get("players") or {}).values():
            path = player.get("path", "") if isinstance(player, dict) else player
            if not path:
                continue
            p = Path(path)
            if not (p.is_absolute() and p.parent.is_dir()):
                continue
            fp = p.parent / exe_name
            if fp.is_file():
                log.debug("_find_tool: %s found next to player %s → %s", name, p.name, fp)
                return str(fp)
    except Exception:
        log.debug("_find_tool: config lookup failed", exc_info=True)
    found = shutil.which(name)
    if found:
        log.debug("_find_tool: %s found via PATH → %s", name, found)
        return found
    common = [
        Path(os.environ.get("SystemDrive", "C:")) / "ffmpeg" / "bin",
        Path("C:/Program Files/ffmpeg/bin"),
        Path("C:/Program Files (x86)/ffmpeg/bin"),
        Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local"))) / "ffmpeg" / "bin",
        Path.home() / "scoop" / "apps" / "ffmpeg" / "current" / "bin",
    ]
    for fp in common:
        cand = fp / exe_name
        if cand.is_file():
            log.debug("_find_tool: %s found at common location %s", name, cand)
            return str(cand)
    log.debug("_find_tool: %s not found anywhere", name)
    return None


def _seed_default_players() -> dict[str, str]:
    """Detect common media players on the system."""
    known = {
        "vlc": ("VLC", "VLC media player"),
        "mpv": ("mpv", "mpv media player"),
        "ffplay": ("ffplay", "ffplay (FFmpeg)"),
    }
    result = {}
    for cmd, (name, _) in known.items():
        exe = _find_player_executable(cmd)
        if exe:
            result[name] = exe
    return result


# ── Config / history / log persistence ───────────────────────


def _atomic_write_text(path: Path, text: str, *, max_retries: int = 5) -> None:
    """Atomically write UTF-8 text via a same-directory temp file and os.replace with Windows lock retry."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        delay = 0.02
        for attempt in range(max(1, int(max_retries))):
            try:
                os.replace(tmp_name, path)
                return
            except PermissionError:
                if attempt + 1 >= max_retries:
                    raise
                time.sleep(delay)
                delay *= 2.0
            except OSError as exc:
                winerr = getattr(exc, "winerror", None)
                if winerr in (5, 32) and attempt + 1 < max_retries:
                    time.sleep(delay)
                    delay *= 2.0
                    continue
                raise
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def normalize_config(raw: dict) -> dict:
    """Normalize and schema-tag loaded config while preserving unknown user extension fields."""
    cfg = copy.deepcopy(raw) if isinstance(raw, dict) else {}
    cfg.pop("default_player", None)
    cfg.setdefault("schema_version", CONFIG_SCHEMA_VERSION)
    if not isinstance(cfg.get("schema_version"), int) or cfg["schema_version"] < CONFIG_SCHEMA_VERSION:
        cfg["schema_version"] = CONFIG_SCHEMA_VERSION
    if "max_concurrent_recordings" in cfg:
        cfg["max_concurrent_recordings"] = _get_max_concurrent_recordings(cfg)
    if "mpv_ipc_mode" in cfg:
        cfg["mpv_ipc_mode"] = _get_ipc_mode(cfg)
    return cfg


def _backup_corrupt_config(path: Path) -> Path | None:
    """Copy a corrupt config file aside as ``config.json.corrupt.<timestamp>`` before resetting."""
    try:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = path.with_name(f"{path.name}.corrupt.{stamp}")
        idx = 1
        while backup.exists():
            backup = path.with_name(f"{path.name}.corrupt.{stamp}_{idx}")
            idx += 1
        shutil.copy2(path, backup)
        return backup
    except Exception:
        log.debug("Failed to backup corrupt config %s", path, exc_info=True)
        return None


STORAGE_DEBOUNCE_SEC = 0.3


def _stat_signature(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


class ConfigStore:
    """Thread-safe in-memory cached config store with debounced atomic disk persistence."""

    def __init__(self, path_getter: Callable[[], Path], *, debounce_sec: float = STORAGE_DEBOUNCE_SEC) -> None:
        self._path_getter = path_getter
        self._debounce_sec = max(0.0, float(debounce_sec))
        self._lock = threading.RLock()
        self._cache: dict | None = None
        self._cached_path: Path | None = None
        self._cached_sig: tuple[int, int] | None = None
        self._pending_path: Path | None = None
        self._dirty = False
        self._timer: threading.Timer | None = None

    def _cancel_timer_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _flush_locked(self) -> None:
        self._cancel_timer_locked()
        if not self._dirty or self._cache is None or self._pending_path is None:
            return
        target = self._pending_path
        payload = json.dumps(self._cache, ensure_ascii=False, indent=2)
        try:
            _atomic_write_text(target, payload)
            self._dirty = False
            self._cached_sig = _stat_signature(target)
        except Exception:
            # Retain _dirty = True so subsequent flush() / save() retries instead of losing state.
            log.warning("Failed to save config to %s; keeping dirty flag for retry", target, exc_info=True)

    def load(self) -> dict:
        with self._lock:
            path = self._path_getter()
            if self._cache is not None and self._cached_path == path:
                if self._dirty:
                    return copy.deepcopy(self._cache)
                sig = _stat_signature(path)
                if sig is not None and sig == self._cached_sig:
                    return copy.deepcopy(self._cache)
            elif self._dirty and self._pending_path is not None and self._pending_path != path:
                self._flush_locked()

            if path.exists():
                try:
                    config = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(config, dict):
                        raise ValueError("config root must be a JSON object")
                    config = normalize_config(config)
                    needs_save = False
                    if "players" not in config or not isinstance(config["players"], dict):
                        config["players"] = _seed_default_players()
                        needs_save = True
                    self._cache = copy.deepcopy(config)
                    self._cached_path = path
                    if needs_save:
                        self._pending_path = path
                        self._dirty = True
                        self._flush_locked()
                    else:
                        self._cached_sig = _stat_signature(path)
                    return copy.deepcopy(self._cache)
                except Exception as exc:
                    backup = _backup_corrupt_config(path)
                    log.warning(
                        "配置文件解析失败 (%s)，已备份至 %s 并回退默认配置",
                        exc,
                        backup if backup is not None else "（备份失败）",
                    )

            config = normalize_config({"players": _seed_default_players()})
            self._cache = copy.deepcopy(config)
            self._cached_path = path
            self._pending_path = path
            self._dirty = True
            self._flush_locked()
            return copy.deepcopy(self._cache)

    def save(self, config: dict, *, immediate: bool = False) -> None:
        with self._lock:
            path = self._path_getter()
            if self._dirty and self._pending_path is not None and self._pending_path != path:
                self._flush_locked()
            self._cache = copy.deepcopy(config)
            self._cached_path = path
            self._pending_path = path
            self._dirty = True
            if immediate or self._debounce_sec <= 0:
                self._flush_locked()
                return
            self._cancel_timer_locked()
            timer = threading.Timer(self._debounce_sec, self.flush)
            timer.daemon = True
            self._timer = timer
            timer.start()

    def flush(self) -> None:
        with self._lock:
            self._flush_locked()


class HistoryStore:
    """Thread-safe in-memory cached history store with debounced atomic disk persistence."""

    def __init__(self, path_getter: Callable[[], Path], *, debounce_sec: float = STORAGE_DEBOUNCE_SEC) -> None:
        self._path_getter = path_getter
        self._debounce_sec = max(0.0, float(debounce_sec))
        self._lock = threading.RLock()
        self._cache: list[dict] | None = None
        self._cached_path: Path | None = None
        self._cached_sig: tuple[int, int] | None = None
        self._pending_path: Path | None = None
        self._dirty = False
        self._timer: threading.Timer | None = None

    def _cancel_timer_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _flush_locked(self) -> None:
        self._cancel_timer_locked()
        if not self._dirty or self._cache is None or self._pending_path is None:
            return
        target = self._pending_path
        payload = json.dumps({"records": self._cache}, ensure_ascii=False, indent=2)
        try:
            _atomic_write_text(target, payload)
            self._dirty = False
            self._cached_sig = _stat_signature(target)
        except Exception:
            log.warning("Failed to save history to %s; keeping dirty flag for retry", target, exc_info=True)

    def load(self) -> list[dict]:
        with self._lock:
            path = self._path_getter()
            if self._cache is not None and self._cached_path == path:
                if self._dirty:
                    return copy.deepcopy(self._cache)
                sig = _stat_signature(path)
                if sig is not None and sig == self._cached_sig:
                    return copy.deepcopy(self._cache)
            elif self._dirty and self._pending_path is not None and self._pending_path != path:
                self._flush_locked()

            records: list[dict] = []
            try:
                if path.exists():
                    loaded = json.loads(path.read_text(encoding="utf-8")).get("records", [])
                    if isinstance(loaded, list):
                        records = loaded
            except Exception:
                log.debug("Failed to load history", exc_info=True)
            self._cache = copy.deepcopy(records)
            self._cached_path = path
            self._cached_sig = _stat_signature(path)
            return copy.deepcopy(self._cache)

    def save(self, records: list[dict], *, immediate: bool = False) -> None:
        with self._lock:
            path = self._path_getter()
            if self._dirty and self._pending_path is not None and self._pending_path != path:
                self._flush_locked()
            self._cache = copy.deepcopy(records)
            self._cached_path = path
            self._pending_path = path
            self._dirty = True
            if immediate or self._debounce_sec <= 0:
                self._flush_locked()
                return
            self._cancel_timer_locked()
            timer = threading.Timer(self._debounce_sec, self.flush)
            timer.daemon = True
            self._timer = timer
            timer.start()

    def flush(self) -> None:
        with self._lock:
            self._flush_locked()


CONFIG_STORE = ConfigStore(lambda: CONFIG_FILE, debounce_sec=STORAGE_DEBOUNCE_SEC)
HISTORY_STORE = HistoryStore(lambda: HISTORY_FILE, debounce_sec=STORAGE_DEBOUNCE_SEC)

_HISTORY_REPO_LOCK = threading.RLock()
_HISTORY_REPO: HistoryRepository | None = None
_HISTORY_REPO_PATH: Path | None = None


def _get_history_repo() -> HistoryRepository:
    """Return the active SQLite WAL HistoryRepository matching current HISTORY_FILE directory."""
    global _HISTORY_REPO, _HISTORY_REPO_PATH
    with _HISTORY_REPO_LOCK:
        json_path = Path(HISTORY_FILE)
        db_path = json_path.with_suffix(".db")
        if _HISTORY_REPO is None or _HISTORY_REPO_PATH != db_path:
            if _HISTORY_REPO is not None:
                _HISTORY_REPO.close()
            repo = HistoryRepository(db_path, max_records=MAX_HISTORY_RECORDS)
            if json_path.is_file():
                repo.migrate_from_json(json_path)
            _HISTORY_REPO = repo
            _HISTORY_REPO_PATH = db_path
        elif json_path.is_file():
            _HISTORY_REPO.migrate_from_json(json_path)
        return _HISTORY_REPO


def close_history_db() -> None:
    """Close the active SQLite history connection cleanly."""
    global _HISTORY_REPO, _HISTORY_REPO_PATH
    with _HISTORY_REPO_LOCK:
        if _HISTORY_REPO is not None:
            _HISTORY_REPO.close()
            _HISTORY_REPO = None
            _HISTORY_REPO_PATH = None


def flush_storage() -> None:
    """Synchronously flush any debounced config and history writes to disk."""
    CONFIG_STORE.flush()
    HISTORY_STORE.flush()


atexit.register(flush_storage)
atexit.register(close_history_db)


def _load_config() -> dict:
    """Load configuration from file, backing up corrupt JSON and preserving an explicit empty ``players`` dict."""
    return CONFIG_STORE.load()


def _save_config(config: dict) -> None:
    """Save configuration via the debounced in-memory ConfigStore."""
    CONFIG_STORE.save(config)


def _load_history() -> list:
    """Load capture history from SQLite WAL repository (auto-migrating legacy history.json)."""
    with _HISTORY_LOCK:
        return _get_history_repo().list_records()


def _save_history(records: list) -> None:
    """Persist full capture history list atomically into SQLite WAL repository."""
    with _HISTORY_LOCK:
        _get_history_repo().replace_all(records)


def _add_history_record(url: str, info: dict, remark: str = "") -> None:
    """Add a capture record directly into SQLite WAL repository in O(1)."""
    with _HISTORY_LOCK:
        _get_history_repo().add_record(url, info, remark=remark)


def _mark_history_record(url: str, output_path: str) -> None:
    """Mark the most recent unrecorded matching record as recorded in SQLite (or append re-recording)."""
    with _HISTORY_LOCK:
        _get_history_repo().mark_recorded(url, output_path)


def _tail_file_lines(path: Path, max_lines: int, *, _chunk_size: int = 8192) -> list[str]:
    if max_lines <= 0 or not path.is_file():
        return []
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        pos = fh.tell()
        if pos == 0:
            return []
        chunks: list[bytes] = []
        newline_count = 0
        target_newlines = max_lines + 1
        while pos > 0 and newline_count < target_newlines:
            read_size = min(_chunk_size, pos)
            pos -= read_size
            fh.seek(pos)
            data = fh.read(read_size)
            chunks.append(data)
            newline_count += data.count(b"\n")
        tail_bytes = b"".join(reversed(chunks))
    text = tail_bytes.decode("utf-8", errors="replace")
    return text.splitlines()[-max_lines:]


def _load_recent_logs(
    max_lines: int = 200,
    *,
    log_dir: Path | None = None,
    include_active_sessions: bool = False,
    _chunk_size: int = 8192,
) -> list[str]:
    """Load up to *max_lines* trailing log lines across active session logs, archived sessions, and legacy history.log."""
    if max_lines <= 0:
        return []
    base_dir = Path(log_dir) if log_dir is not None else LOG_DIR
    try:
        candidates: list[Path] = []
        if include_active_sessions and base_dir.is_dir():
            active = sorted(
                (p for p in base_dir.glob("session_*.log") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            candidates.extend(active)
        sessions_dir = base_dir / SESSIONS_SUBDIR
        if sessions_dir.is_dir():
            archived = sorted(
                (p for p in sessions_dir.glob("session_*.log") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            candidates.extend(archived)
        history_file = base_dir / "history.log"
        if history_file.is_file():
            candidates.append(history_file)

        if not candidates:
            return []
        collected: list[str] = []
        remaining = max_lines
        for fp in candidates:
            if remaining <= 0:
                break
            lines = _tail_file_lines(fp, remaining, _chunk_size=_chunk_size)
            if lines:
                collected = lines + collected
                remaining = max_lines - len(collected)
        return collected[-max_lines:]
    except Exception:
        log.debug("Failed to load recent logs", exc_info=True)
    return []


_SESSION_HEADER_PREFIX = "=== 会话 "


def _parse_session_stamp_from_filename(session_file: Path) -> str:
    name = session_file.name
    if name.startswith("session_") and name.endswith(".log"):
        raw = name[len("session_") : -len(".log")]
        parts = raw.split("_")
        if len(parts) >= 2:
            return f"{parts[0]} {parts[1].replace('-', ':')}"
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _build_session_dict(title: str, lines: list[str], *, source_file: str = "") -> dict:
    err_n = sum(1 for ln in lines if "[ERROR]" in ln or "[CRITICAL]" in ln)
    warn_n = sum(1 for ln in lines if "[WARNING]" in ln or "[WARN]" in ln)
    d: dict = {
        "title": title,
        "lines": list(lines),
        "count": len(lines),
        "errors": err_n,
        "warnings": warn_n,
    }
    if source_file:
        d["source_file"] = source_file
    return d


def _load_legacy_history_log_sessions(history_file: Path) -> list[dict]:
    """Parse legacy concatenated history.log strictly on session headers (never splitting on blank lines)."""
    if not history_file.is_file():
        return []
    raw_lines = history_file.read_text(encoding="utf-8", errors="replace").splitlines()
    sessions: list[dict] = []
    cur_title = ""
    cur_lines: list[str] = []

    def flush_session() -> None:
        nonlocal cur_title, cur_lines
        trimmed = [ln for ln in cur_lines if ln.strip()]
        if not trimmed:
            cur_title = ""
            cur_lines = []
            return
        title = cur_title
        if not title:
            first = trimmed[0].strip()
            ts = first[:8] if len(first) >= 8 and first[2:3] == ":" and first[5:6] == ":" else ""
            title = f"历史会话（{ts}）" if ts else f"历史会话 #{len(sessions) + 1}"
        sessions.append(_build_session_dict(title, trimmed))
        cur_title = ""
        cur_lines = []

    for ln in raw_lines:
        stripped = ln.strip()
        if stripped.startswith(_SESSION_HEADER_PREFIX) and stripped.endswith(" ==="):
            flush_session()
            cur_title = stripped[len(_SESSION_HEADER_PREFIX) : -len(" ===")].strip()
            continue
        # Preserve blank lines inside a session instead of splitting a traceback into two sessions.
        if stripped or cur_lines:
            cur_lines.append(ln)
    flush_session()
    sessions.reverse()
    return sessions


MAX_LAZY_SESSION_BYTES = 2 * 1024 * 1024  # 2 MB per session read cap


def _load_history_log_session_lines(
    source_file: str | Path,
    *,
    max_bytes: int = MAX_LAZY_SESSION_BYTES,
) -> list[str]:
    """Lazily read a single archived session log file (capped to trailing *max_bytes*)."""
    fp = Path(source_file)
    if not fp.is_file():
        return []
    limit = max(4096, int(max_bytes))
    try:
        size = fp.stat().st_size
        if size <= limit:
            raw = fp.read_text(encoding="utf-8", errors="replace").splitlines()
        else:
            with open(fp, "rb") as fh:
                fh.seek(-limit, os.SEEK_END)
                chunk = fh.read()
            lines = chunk.decode("utf-8", errors="replace").splitlines()
            # Drop potentially truncated leading partial line
            raw = lines[1:] if len(lines) > 1 else lines
        return [ln for ln in raw if ln.strip()]
    except OSError:
        return []


def _load_history_log_sessions(max_sessions: int = 40, *, lazy: bool = False) -> list[dict]:
    """Load archived per-session log files (newest first) plus any legacy history.log sessions.

    When *lazy* is True, archived per-session files only read stat metadata (size/timestamp)
    and defer reading file contents until ``_load_history_log_session_lines()`` is invoked.
    """
    limit = max(1, int(max_sessions))
    sessions: list[dict] = []
    try:
        sessions_dir = LOG_DIR / SESSIONS_SUBDIR
        if sessions_dir.is_dir():
            files = sorted(
                (p for p in sessions_dir.glob("session_*.log") if p.is_file()),
                key=lambda p: (p.stat().st_mtime, p.name),
                reverse=True,
            )
            for fp in files[:limit]:
                try:
                    st = fp.stat()
                    if st.st_size <= 0:
                        continue
                    title = _parse_session_stamp_from_filename(fp)
                    if lazy:
                        sessions.append(
                            {
                                "title": title,
                                "lines": [],
                                "loaded": False,
                                "size_bytes": int(st.st_size),
                                "count": 0,
                                "errors": 0,
                                "warnings": 0,
                                "source_file": str(fp),
                            }
                        )
                        continue
                    non_empty = _load_history_log_session_lines(fp)
                    if not non_empty:
                        continue
                    entry = _build_session_dict(title, non_empty, source_file=str(fp))
                    entry["loaded"] = True
                    entry["size_bytes"] = int(st.st_size)
                    sessions.append(entry)
                except OSError:
                    continue

        if len(sessions) < limit:
            legacy_file = LOG_DIR / "history.log"
            if legacy_file.is_file():
                for sess in _load_legacy_history_log_sessions(legacy_file):
                    sess["loaded"] = True
                    sessions.append(sess)
    except Exception:
        log.debug("Failed to load history log sessions", exc_info=True)
    return sessions[:limit]


def _save_history_log_sessions(sessions: list[dict]) -> None:
    """Persist session deletions: O(1) unlink removed per-session files and update legacy history.log if needed."""
    try:
        keep_files = {
            os.path.normcase(os.path.abspath(str(s["source_file"])))
            for s in sessions
            if s.get("source_file")
        }
        sessions_dir = LOG_DIR / SESSIONS_SUBDIR
        if sessions_dir.is_dir():
            for fp in sessions_dir.glob("session_*.log"):
                if fp.is_file() and os.path.normcase(os.path.abspath(str(fp))) not in keep_files:
                    try:
                        fp.unlink()
                    except OSError:
                        pass

        legacy_sessions = [s for s in sessions if not s.get("source_file")]
        history_file = LOG_DIR / "history.log"
        if not legacy_sessions:
            if history_file.exists():
                history_file.unlink()
            return
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        chunks: list[str] = []
        for sess in reversed(legacy_sessions):
            lines = [str(ln) for ln in (sess.get("lines") or []) if str(ln).strip()]
            if not lines:
                continue
            title = str(sess.get("title") or "").strip() or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            chunks.append(f"{_SESSION_HEADER_PREFIX}{title} ===\n" + "\n".join(lines))
        if not chunks:
            if history_file.exists():
                history_file.unlink()
            return
        _atomic_write_text(history_file, "\n\n".join(chunks) + "\n\n")
    except Exception:
        log.debug("Failed to save history log sessions", exc_info=True)


def _prune_session_archive(sessions_dir: Path, *, max_total_bytes: int | None = None, max_files: int = 60) -> int:
    """Evict oldest complete session files when archive exceeds quota (never slicing mid-session)."""
    if not sessions_dir.is_dir():
        return 0
    limit_bytes = MAX_HISTORY_LOG_SIZE if max_total_bytes is None else max(1024, int(max_total_bytes))
    files = sorted(
        (p for p in sessions_dir.glob("session_*.log") if p.is_file()),
        key=lambda p: (p.stat().st_mtime, p.name),
    )
    total = sum(p.stat().st_size for p in files)
    removed = 0
    while len(files) > 1 and (len(files) > max_files or total > limit_bytes):
        oldest = files.pop(0)
        try:
            sz = oldest.stat().st_size
            oldest.unlink()
            total -= sz
            removed += 1
        except OSError:
            pass
    return removed


def _archive_session_log(
    session_file: Path,
    *,
    max_total_bytes: int | None = None,
    max_files: int = 60,
) -> Path | None:
    """Move a finished non-empty session log into LOG_DIR/sessions in O(1) and enforce whole-file quota."""
    try:
        if not session_file.is_file():
            return None
        if session_file.stat().st_size == 0 or not session_file.read_text(encoding="utf-8", errors="replace").strip():
            session_file.unlink(missing_ok=True)
            return None
        sessions_dir = LOG_DIR / SESSIONS_SUBDIR
        sessions_dir.mkdir(parents=True, exist_ok=True)
        dest = sessions_dir / session_file.name
        idx = 1
        while dest.exists():
            dest = sessions_dir / f"{session_file.stem}_{idx}{session_file.suffix}"
            idx += 1
        try:
            os.replace(session_file, dest)
        except OSError:
            shutil.move(str(session_file), str(dest))
        _prune_session_archive(sessions_dir, max_total_bytes=max_total_bytes, max_files=max_files)
        return dest
    except Exception:
        log.debug("Failed to archive session log %s", session_file, exc_info=True)
        return None


def _merge_session_to_history(session_file: Path) -> None:
    """Legacy compatibility: append session log to history.log and trim cleanly at session boundaries."""
    try:
        if not session_file.exists():
            return
        content = session_file.read_text(encoding="utf-8").strip()
        if not content:
            session_file.unlink()
            return
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        history_file = LOG_DIR / "history.log"
        stamp = _parse_session_stamp_from_filename(session_file)
        with open(history_file, "a", encoding="utf-8") as hf:
            hf.write(f"{_SESSION_HEADER_PREFIX}{stamp} ===\n")
            hf.write(content)
            hf.write("\n\n")
        session_file.unlink()
        if history_file.exists() and history_file.stat().st_size > MAX_HISTORY_LOG_SIZE:
            lines = history_file.read_text(encoding="utf-8").splitlines()
            mid = len(lines) // 2
            # Prefer trimming at a complete session boundary >= mid when multiple sessions exist.
            cut = next(
                (i for i in range(mid, len(lines)) if lines[i].startswith(_SESSION_HEADER_PREFIX)),
                mid,
            )
            if cut == len(lines):
                cut = mid
            _atomic_write_text(history_file, "\n".join(lines[cut:]) + "\n")
    except Exception:
        log.debug("Failed to merge session to history", exc_info=True)


def _clear_log_files(mode: str = "history", current_file: Path | None = None) -> None:
    """Delete log files based on mode."""
    try:
        if mode == "current":
            if current_file and current_file.exists():
                current_file.unlink()
        elif mode == "history":
            history_file = LOG_DIR / "history.log"
            if history_file.exists():
                history_file.unlink()
            sessions_dir = LOG_DIR / SESSIONS_SUBDIR
            if sessions_dir.is_dir():
                for fp in sessions_dir.glob("session_*.log"):
                    try:
                        fp.unlink()
                    except OSError:
                        pass
    except Exception:
        log.debug("Failed to clear log files", exc_info=True)


def _rotate_crash_log(target_dir: Path | None = None, *, max_bytes: int | None = None) -> Path | None:
    """Rotate ``crash.log`` when its size exceeds *max_bytes*."""
    base_dir = target_dir if target_dir is not None else LOG_DIR
    limit = MAX_CRASH_LOG_SIZE if max_bytes is None else max_bytes
    crash_file = base_dir / "crash.log"
    try:
        if not crash_file.exists() or crash_file.stat().st_size <= limit:
            return None
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        rotated = base_dir / f"crash.{stamp}.log"
        idx = 1
        while rotated.exists():
            rotated = base_dir / f"crash.{stamp}_{idx}.log"
            idx += 1
        try:
            os.replace(crash_file, rotated)
            return rotated
        except OSError:
            # Fallback when another handle holds crash.log: truncate in place.
            with open(crash_file, "w", encoding="utf-8"):
                pass
            return None
    except Exception:
        log.debug("Failed to rotate crash.log", exc_info=True)
        return None


def _cleanup_stale_files(days: int = 3) -> None:
    """Remove orphaned session logs, faulthandler dumps, and stale/oversized crash logs."""
    try:
        if not LOG_DIR.exists():
            return
        _rotate_crash_log(LOG_DIR)
        cutoff = datetime.now().timestamp() - days * 86400
        for f in LOG_DIR.iterdir():
            if not f.is_file():
                continue
            name = f.name
            try:
                if name.startswith("session_") and name.endswith(".log"):
                    ts_str = name[len("session_") : -len(".log")]
                    ts = datetime.strptime(ts_str, "%Y-%m-%d_%H-%M-%S").timestamp()
                elif name.startswith("faulthandler-") and name.endswith(".txt"):
                    ts_str = name[len("faulthandler-") : -len(".txt")]
                    ts = datetime.strptime(ts_str, "%Y%m%d-%H%M%S").timestamp()
                elif name.startswith("crash.") and name.endswith(".log"):
                    ts_str = name[len("crash.") : -len(".log")].split("_", 1)[0]
                    try:
                        ts = datetime.strptime(ts_str, "%Y%m%d-%H%M%S").timestamp()
                    except ValueError:
                        ts = f.stat().st_mtime
                elif name == "crash.log":
                    ts = f.stat().st_mtime
                else:
                    continue
                if ts < cutoff:
                    f.unlink()
            except Exception:
                pass
    except Exception:
        log.debug("Failed to cleanup stale files", exc_info=True)


# ── Native crash faulthandler & Python exception hooks ───────

_CRASH_LOCK = threading.RLock()
_CRASH_FH: TextIO | None = None
_CRASH_SUSPEND_DEPTH = 0
_PREV_SYS_EXCEPTHOOK = None
_PREV_THREADING_EXCEPTHOOK = None
_HOOKS_INSTALLED = False


def _enable_crash_faulthandler(log_dir: Path | None = None) -> TextIO | None:
    """Enable faulthandler writing native crash tracebacks to LOG_DIR/crash.log (with >2MB rotation)."""
    global _CRASH_FH, _CRASH_SUSPEND_DEPTH
    target_dir = log_dir if log_dir is not None else LOG_DIR
    with _CRASH_LOCK:
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            _rotate_crash_log(target_dir)
            fh = open(target_dir / "crash.log", "a", encoding="utf-8")
            faulthandler.enable(file=fh, all_threads=True)
            _CRASH_FH = fh
            _CRASH_SUSPEND_DEPTH = 0
            return fh
        except Exception:
            return None


def _disable_crash_faulthandler(fh: TextIO | None = None) -> None:
    """Disable faulthandler and safely flush/close the crash log handle."""
    global _CRASH_FH, _CRASH_SUSPEND_DEPTH
    with _CRASH_LOCK:
        target_fh = fh if fh is not None else _CRASH_FH
        if target_fh is None:
            return
        try:
            faulthandler.disable()
        except Exception:
            pass
        try:
            target_fh.flush()
        except Exception:
            pass
        try:
            target_fh.close()
        except Exception:
            pass
        if target_fh is _CRASH_FH:
            _CRASH_FH = None
            _CRASH_SUSPEND_DEPTH = 0


@contextmanager
def suspend_crash_faulthandler() -> Iterator[None]:
    """Temporarily pause faulthandler around native Windows file dialogs to avoid COM 0x8001010e spam."""
    global _CRASH_SUSPEND_DEPTH
    suspended = False
    with _CRASH_LOCK:
        if _CRASH_FH is not None and not _CRASH_FH.closed:
            if _CRASH_SUSPEND_DEPTH == 0:
                try:
                    faulthandler.disable()
                except Exception:
                    pass
            _CRASH_SUSPEND_DEPTH += 1
            suspended = True
    try:
        yield
    finally:
        if suspended:
            with _CRASH_LOCK:
                _CRASH_SUSPEND_DEPTH = max(0, _CRASH_SUSPEND_DEPTH - 1)
                if _CRASH_SUSPEND_DEPTH == 0 and _CRASH_FH is not None and not _CRASH_FH.closed:
                    try:
                        faulthandler.enable(file=_CRASH_FH, all_threads=True)
                    except Exception:
                        pass


def _write_crash_exception(header: str, exc_type, exc_value, exc_tb) -> None:
    """Log an uncaught Python exception and append it to crash.log."""
    formatted = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    entry = f"\n[{stamp}] {header}\n{formatted}"
    try:
        log.critical("%s\n%s", header, formatted.rstrip())
    except Exception:
        pass
    with _CRASH_LOCK:
        try:
            if _CRASH_FH is not None and not _CRASH_FH.closed:
                _CRASH_FH.write(entry)
                _CRASH_FH.flush()
            else:
                LOG_DIR.mkdir(parents=True, exist_ok=True)
                with open(LOG_DIR / "crash.log", "a", encoding="utf-8") as fh:
                    fh.write(entry)
                    fh.flush()
        except Exception:
            pass


def _install_exception_hooks() -> None:
    """Install sys.excepthook and threading.excepthook to capture uncaught Python exceptions."""
    global _PREV_SYS_EXCEPTHOOK, _PREV_THREADING_EXCEPTHOOK, _HOOKS_INSTALLED
    with _CRASH_LOCK:
        if _HOOKS_INSTALLED:
            return
        _PREV_SYS_EXCEPTHOOK = sys.excepthook
        _PREV_THREADING_EXCEPTHOOK = getattr(threading, "excepthook", None)

        def _sys_hook(exc_type, exc_value, exc_tb) -> None:
            if not issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
                _write_crash_exception("Uncaught exception", exc_type, exc_value, exc_tb)
            if callable(_PREV_SYS_EXCEPTHOOK):
                _PREV_SYS_EXCEPTHOOK(exc_type, exc_value, exc_tb)

        def _thread_hook(args) -> None:
            exc_type = getattr(args, "exc_type", Exception)
            if not issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
                tname = getattr(getattr(args, "thread", None), "name", "unknown")
                _write_crash_exception(
                    f"Uncaught thread exception ({tname})",
                    exc_type,
                    getattr(args, "exc_value", None),
                    getattr(args, "exc_traceback", None),
                )
            if callable(_PREV_THREADING_EXCEPTHOOK):
                _PREV_THREADING_EXCEPTHOOK(args)

        sys.excepthook = _sys_hook
        if hasattr(threading, "excepthook"):
            threading.excepthook = _thread_hook
        _HOOKS_INSTALLED = True


def _uninstall_exception_hooks() -> None:
    """Restore previous sys.excepthook and threading.excepthook."""
    global _PREV_SYS_EXCEPTHOOK, _PREV_THREADING_EXCEPTHOOK, _HOOKS_INSTALLED
    with _CRASH_LOCK:
        if not _HOOKS_INSTALLED:
            return
        if _PREV_SYS_EXCEPTHOOK is not None:
            sys.excepthook = _PREV_SYS_EXCEPTHOOK
        if _PREV_THREADING_EXCEPTHOOK is not None and hasattr(threading, "excepthook"):
            threading.excepthook = _PREV_THREADING_EXCEPTHOOK
        _PREV_SYS_EXCEPTHOOK = None
        _PREV_THREADING_EXCEPTHOOK = None
        _HOOKS_INSTALLED = False
