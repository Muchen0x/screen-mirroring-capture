"""Configuration, history, log file management, and player/tool discovery."""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import tempfile
import threading
from datetime import datetime
from pathlib import Path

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


def _load_config() -> dict:
    """Load configuration from file."""
    try:
        if CONFIG_FILE.exists():
            config = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            config.pop("default_player", None)
            if "players" not in config or not config["players"]:
                config["players"] = _seed_default_players()
                _save_config(config)
            return config
    except Exception:
        log.debug("Failed to load config", exc_info=True)
    config = {"players": _seed_default_players()}
    _save_config(config)
    return config


def _save_config(config: dict) -> None:
    """Save configuration to file."""
    try:
        _atomic_write_text(CONFIG_FILE, json.dumps(config, ensure_ascii=False, indent=2))
    except Exception:
        log.debug("Failed to save config", exc_info=True)


def _load_history() -> list:
    """Load capture history from file."""
    try:
        if HISTORY_FILE.exists():
            return json.loads(HISTORY_FILE.read_text(encoding="utf-8")).get("records", [])
    except Exception:
        log.debug("Failed to load history", exc_info=True)
    return []


def _save_history(records: list) -> None:
    """Save capture history to file."""
    try:
        _atomic_write_text(
            HISTORY_FILE,
            json.dumps({"records": records}, ensure_ascii=False, indent=2),
        )
    except Exception:
        log.debug("Failed to save history", exc_info=True)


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


def _load_recent_logs(max_lines: int = 200) -> list[str]:
    """Load recent log lines from history.log file."""
    try:
        history_file = LOG_DIR / "history.log"
        if history_file.exists():
            lines = history_file.read_text(encoding="utf-8").splitlines()
            return lines[-max_lines:]
    except Exception:
        pass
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


def _cleanup_stale_files(days: int = 3) -> None:
    """Remove orphaned session logs and faulthandler dumps older than *days*."""
    try:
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
                else:
                    continue
                if ts < cutoff:
                    f.unlink()
            except Exception:
                pass
    except Exception:
        log.debug("Failed to cleanup stale files", exc_info=True)
