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
import traceback
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator, TextIO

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

MAX_HISTORY_RECORDS = 1000
MAX_HISTORY_LOG_SIZE = 20 * 1024 * 1024  # 20 MB
MAX_CRASH_LOG_SIZE = 2 * 1024 * 1024     # 2 MB

# history.json is read-modify-written from both the Tk main thread and from
# ffprobe worker threads, so every mutation must hold this lock.
_HISTORY_LOCK = threading.RLock()

# Default port per protocol — single source of truth for the UI and validation.
_DEFAULT_PORTS: dict[str, int] = {"dlna": 9090, "airplay": 9091, "cast": 8009}

# Playlist metadata fields filled in by an asynchronous ffprobe pass.
_META_FIELDS = ("duration", "resolution", "video_codec", "audio_codec", "bitrate", "fps")

# How a URL is handed to an already-running mpv over the IPC pipe.
#   append-play: append to the queue, start only when nothing is playing
#   replace:     switch to the new URL immediately, dropping the current one
IPC_MODE_QUEUE = "append-play"
IPC_MODE_REPLACE = "replace"
IPC_MODES = (IPC_MODE_QUEUE, IPC_MODE_REPLACE)

_IPC_MODE_HINT = (
    "mpv 正在运行时的点播方式：\n\n"
    "▸ 排队（append-play）\n"
    "  新 URL 追加到 mpv 队列，当前内容播完后接着播，\n"
    "  不打断正在看的内容；空闲时自动开始播放\n\n"
    "▸ 立即切换（replace）\n"
    "  立刻用新 URL 替换当前正在播放的内容，不排队"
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
    if isinstance(path_or_cmd, dict):
        path_or_cmd = path_or_cmd.get("path", "")
    if not path_or_cmd:
        log.debug("_find_player_executable: empty input")
        return None
    p = Path(path_or_cmd)
    if p.is_absolute() and p.exists():
        log.debug("_find_player_executable: found at absolute path %s", p)
        return str(p)
    found = shutil.which(path_or_cmd)
    if found:
        log.debug("_find_player_executable: found via PATH → %s", found)
        return found
    if "vlc" in path_or_cmd.lower():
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
    elif "mpv" in path_or_cmd.lower():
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
        log.debug("_find_player_executable: %s not found anywhere", path_or_cmd)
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


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text via a same-directory temp file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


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
        self._dirty = False
        try:
            _atomic_write_text(target, payload)
            self._cached_sig = _stat_signature(target)
        except Exception:
            log.debug("Failed to save config", exc_info=True)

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
                    config.pop("default_player", None)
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

            config = {"players": _seed_default_players()}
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
        self._dirty = False
        try:
            _atomic_write_text(target, payload)
            self._cached_sig = _stat_signature(target)
        except Exception:
            log.debug("Failed to save history", exc_info=True)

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


def flush_storage() -> None:
    """Synchronously flush any debounced config and history writes to disk."""
    CONFIG_STORE.flush()
    HISTORY_STORE.flush()


atexit.register(flush_storage)


def _load_config() -> dict:
    """Load configuration from file, backing up corrupt JSON and preserving an explicit empty ``players`` dict."""
    return CONFIG_STORE.load()


def _save_config(config: dict) -> None:
    """Save configuration via the debounced in-memory ConfigStore."""
    CONFIG_STORE.save(config)


def _load_history() -> list:
    """Load capture history via the in-memory cached HistoryStore."""
    return HISTORY_STORE.load()


def _save_history(records: list) -> None:
    """Save capture history via the debounced in-memory HistoryStore."""
    HISTORY_STORE.save(records)


def _add_history_record(url: str, info: dict, remark: str = "") -> None:
    """Add a capture record to history."""
    with _HISTORY_LOCK:
        records = _load_history()
        # Derive the id from the highest existing id: using len(records) + 1
        # would collide with a surviving record after any deletion.
        next_id = max((r.get("id", 0) for r in records), default=0) + 1
        record = {
            "id": next_id,
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "url": url,
            "duration": info.get("duration", "未知"),
            "video_codec": info.get("video_codec", ""),
            "resolution": info.get("resolution", ""),
            "fps": info.get("fps", ""),
            "audio_codec": info.get("audio_codec", ""),
            "bitrate": info.get("bitrate", ""),
            "recorded": False,
            "output": None,
            "remark": remark,
        }
        records.append(record)
        if len(records) > MAX_HISTORY_RECORDS:
            records = records[-MAX_HISTORY_RECORDS:]
        _save_history(records)


def _mark_history_record(url: str, output_path: str) -> None:
    """Mark the most recent matching history record as recorded."""
    with _HISTORY_LOCK:
        records = _load_history()
        for record in reversed(records):
            if record["url"] == url and not record.get("recorded"):
                record["recorded"] = True
                record["output"] = output_path
                break
        _save_history(records)


def _load_recent_logs(max_lines: int = 200, *, _chunk_size: int = 8192) -> list[str]:
    """Load up to *max_lines* trailing log lines from history.log via reverse chunked seeks."""
    if max_lines <= 0:
        return []
    try:
        history_file = LOG_DIR / "history.log"
        if not history_file.exists():
            return []
        with open(history_file, "rb") as fh:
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
    except Exception:
        log.debug("Failed to load recent logs", exc_info=True)
    return []


def _merge_session_to_history(session_file: Path) -> None:
    """Append current session log to history.log and delete session file."""
    try:
        if not session_file.exists():
            return
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        history_file = LOG_DIR / "history.log"
        with open(history_file, "a", encoding="utf-8") as hf:
            hf.write(session_file.read_text(encoding="utf-8"))
            hf.write("\n")
        session_file.unlink()
        if history_file.exists() and history_file.stat().st_size > MAX_HISTORY_LOG_SIZE:
            lines = history_file.read_text(encoding="utf-8").splitlines()
            mid = len(lines) // 2
            _atomic_write_text(history_file, "\n".join(lines[mid:]) + "\n")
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
