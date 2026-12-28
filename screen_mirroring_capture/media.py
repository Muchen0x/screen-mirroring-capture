"""Stream probing (ffprobe), recording command builder, and ffmpeg progress parsers."""

from __future__ import annotations

import json
import logging
import re
import subprocess
import threading
from datetime import datetime
from urllib.parse import urlsplit

from .media_types import (
    FFMPEG_LOCAL_PROTOCOL_WHITELIST,
    FFMPEG_REMOTE_PROTOCOL_WHITELIST,
    LocalMediaFile,
    RemoteStreamUrl,
    parse_media_target,
    parse_remote_stream_url,
)
from .storage import _find_tool

log = logging.getLogger(__name__)
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Format mapping: URL extension -> (default save extension, format name)
_EXT_MAP: dict[str, tuple[str, str]] = {
    ".m3u8": (".mp4", "MP4"),
    ".flv": (".flv", "FLV"),
    ".mpd": (".mp4", "MP4"),
    ".mp4": (".mp4", "MP4"),
    ".mkv": (".mkv", "MKV"),
    ".webm": (".webm", "WebM"),
    ".ts": (".ts", "TS"),
    ".avi": (".avi", "AVI"),
    ".mov": (".mov", "MOV"),
    ".wmv": (".wmv", "WMV"),
    ".mp3": (".mp3", "MP3"),
    ".aac": (".aac", "AAC"),
    ".wav": (".wav", "WAV"),
    ".ogg": (".ogg", "OGG"),
    ".flac": (".flac", "FLAC"),
}

# All available format options for the dropdown
_FORMAT_OPTIONS = [
    (".mp4", "MP4"),
    (".mkv", "MKV"),
    (".ts", "TS"),
    (".flv", "FLV"),
    (".webm", "WebM"),
    (".avi", "AVI"),
    (".mov", "MOV"),
    (".wmv", "WMV"),
    (".aac", "AAC"),
    (".mp3", "MP3"),
    (".wav", "WAV"),
    (".ogg", "OGG"),
    (".flac", "FLAC"),
]


def _log_stderr(proc: subprocess.Popen, prefix: str = "") -> None:
    _MAX_LINE = 4000
    stderr = proc.stderr
    if stderr is None:
        return

    def _reader() -> None:
        buf = b""
        while True:
            try:
                chunk = stderr.read(4096)
            except Exception:
                return
            if not chunk:
                break
            buf += chunk
            *lines, buf = re.split(rb"[\r\n]+", buf)
            for line in lines:
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                if len(text) > _MAX_LINE:
                    text = text[:_MAX_LINE] + f"...(截断 {len(text)} 字符)"
                log.debug("%sstderr: %s", prefix, text)
        if buf:
            text = buf.decode("utf-8", errors="replace").strip()
            if text:
                if len(text) > _MAX_LINE:
                    text = text[:_MAX_LINE] + f"...(截断 {len(text)} 字符)"
                log.debug("%sstderr: %s", prefix, text)

    threading.Thread(target=_reader, daemon=True).start()


def _detect_format(url: str) -> tuple[str, str]:
    """Detect format from URL. Returns (extension, format_name)."""
    url_lower = url.lower()
    for ext, (dext, name) in _EXT_MAP.items():
        if ext in url_lower:
            return dext, name
    return ".mp4", "MP4"


def _is_safe_media_url(
    url: str,
    *,
    allow_local: bool = False,
    allow_loopback: bool = True,
) -> bool:
    """Validate a media target via typed RemoteStreamUrl / LocalMediaFile trust boundary."""
    try:
        parse_media_target(url, allow_local=allow_local, allow_loopback=allow_loopback)
        return True
    except ValueError:
        return False


def _ffprobe_input_args(target: RemoteStreamUrl | LocalMediaFile) -> list[str]:
    if isinstance(target, LocalMediaFile):
        return ["-protocol_whitelist", FFMPEG_LOCAL_PROTOCOL_WHITELIST]
    return [
        "-protocol_whitelist",
        FFMPEG_REMOTE_PROTOCOL_WHITELIST,
        "-rw_timeout",
        "15000000",
        "-allowed_extensions",
        "ALL",
        "-extension_picky",
        "0",
    ]


def _get_duration(url: str) -> tuple[float | None, str]:
    """Get duration of a URL or local media file using ffprobe."""
    try:
        target = parse_media_target(url, allow_local=True, allow_loopback=True)
    except ValueError:
        log.debug("ffprobe _get_duration rejected unsafe url: %r", url)
        return None, "未知"
    try:
        ffprobe = _find_tool("ffprobe")
        if not ffprobe:
            return None, "未知"
        cmd = [
            ffprobe,
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            *_ffprobe_input_args(target),
            "-i",
            target.raw,
        ]
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=15, creationflags=_NO_WINDOW
        )
        if result.returncode == 0:
            data = json.loads(result.stdout)
            duration = float(data["format"]["duration"])
            if duration > 0:
                return duration, _format_duration(duration)
            return None, "直播中"
    except Exception:
        log.debug("ffprobe _get_duration failed for %s", url, exc_info=True)
    return None, "未知"


def _format_duration(seconds: float | None) -> str:
    """Format duration seconds to HH:MM:SS string."""
    if seconds is None or seconds <= 0:
        return "未知"
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}" if hours > 0 else f"{minutes:02d}:{secs:02d}"


def _parse_time_to_seconds(time_str: str) -> float:
    """Parse HH:MM:SS.xx time string to seconds."""
    try:
        parts = time_str.split(":")
        if len(parts) == 3:
            return float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])
    except (ValueError, IndexError):
        pass
    return 0.0


def _format_size(raw: str | int | float) -> str:
    """Convert a byte count or ffmpeg size string (e.g. 12345kB) to human-readable format."""
    if isinstance(raw, (int, float)):
        val = max(0.0, float(raw))
        if val >= 1024 ** 3:
            return f"{val / (1024 ** 3):.2f} GB"
        if val >= 1024 ** 2:
            return f"{val / (1024 ** 2):.2f} MB"
        if val >= 1024:
            return f"{val / 1024:.0f} KB"
        return f"{int(val)} B"
    m = re.match(r"(\d+)(\w+)", raw.strip())
    if not m:
        return raw
    value = float(m.group(1))
    unit = m.group(2).lower().replace("i", "")
    if unit in ("kb", "k"):
        if value >= 1024 * 1024:
            return f"{value / (1024 * 1024):.2f} GB"
        if value >= 1024:
            return f"{value / 1024:.2f} MB"
        return f"{value:.0f} KB"
    if unit in ("mb", "m"):
        if value >= 1024:
            return f"{value / 1024:.2f} GB"
        return f"{value:.2f} MB"
    if unit in ("gb", "g"):
        return f"{value:.2f} GB"
    return raw


def _get_stream_info(url: str) -> dict:
    """Get detailed stream information using ffprobe.

    Returns {} on parse failure, or {"error": msg} when ffprobe is unavailable.
    """
    try:
        target = parse_media_target(url, allow_local=True, allow_loopback=True)
    except ValueError:
        log.debug("ffprobe _get_stream_info rejected unsafe url: %r", url)
        return {}
    try:
        ffprobe = _find_tool("ffprobe")
        if not ffprobe:
            return {"error": "未找到 ffprobe"}
        cmd = [
            ffprobe,
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            *_ffprobe_input_args(target),
            "-i",
            target.raw,
        ]
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=15, creationflags=_NO_WINDOW
        )
        if result.returncode == 0:
            return json.loads(result.stdout)
    except Exception:
        log.debug("ffprobe _get_stream_info failed for %s", url, exc_info=True)
    return {}


def _parse_stream_info(data: dict) -> dict:
    """Parse stream information from ffprobe output."""
    if not isinstance(data, dict):
        return {}
    if "error" in data:
        return {"error": str(data["error"])}
    info: dict = {}
    if "format" in data:
        duration = float(data["format"].get("duration", 0))
        info["duration"] = _format_duration(duration) if duration > 0 else "直播中"
        if duration > 0:
            info["duration_sec"] = duration
        bitrate = int(data["format"].get("bit_rate", 0))
        if bitrate > 0:
            info["bitrate"] = f"{bitrate // 1000} kbps"
    for stream in data.get("streams", []):
        if stream.get("codec_type") == "video" and "video_codec" not in info:
            codec = stream.get("codec_name", "").upper()
            profile = stream.get("profile", "")
            info["video_codec"] = f"{codec} ({profile})" if profile else codec
            w, h = stream.get("width", 0), stream.get("height", 0)
            if w and h:
                info["resolution"] = f"{w}x{h}"
            try:
                num, den = stream.get("r_frame_rate", "0/1").split("/")
                fps = float(num) / float(den)
                if fps > 0:
                    info["fps"] = f"{fps:.2f} fps"
            except (ValueError, ZeroDivisionError):
                pass
        elif stream.get("codec_type") == "audio" and "audio_codec" not in info:
            info["audio_codec"] = stream.get("codec_name", "").upper()
            sr = stream.get("sample_rate", "")
            if sr:
                info["sample_rate"] = f"{sr} Hz"
    return info


def _make_playlist_item(url: str, info: dict | None = None, remark: str = "") -> dict:
    """Build a playlist item from already-known metadata.

    This performs *no* I/O: it must stay cheap because it is called from UI
    callbacks. Missing metadata is filled in later by an async ffprobe pass.
    """
    info = info or {}
    return {
        "url": url,
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "duration": info.get("duration", ""),
        "resolution": info.get("resolution", ""),
        "video_codec": info.get("video_codec", ""),
        "audio_codec": info.get("audio_codec", ""),
        "bitrate": info.get("bitrate", ""),
        "fps": info.get("fps", ""),
        "remark": remark,
    }


def _format_stream_info(info: dict) -> tuple[str, str]:
    """Format stream info into two display lines."""
    parts1 = []
    if "duration" in info:
        parts1.append(f"时长: {info['duration']}")
    if "video_codec" in info:
        parts1.append(f"编码: {info['video_codec']}")
    if "resolution" in info:
        parts1.append(f"分辨率: {info['resolution']}")
    parts2 = []
    if "fps" in info:
        parts2.append(f"帧率: {info['fps']}")
    if "audio_codec" in info:
        audio = info["audio_codec"]
        if "sample_rate" in info:
            audio += f" {info['sample_rate']}"
        parts2.append(f"音频: {audio}")
    if "bitrate" in info:
        parts2.append(f"码率: {info['bitrate']}")
    return "  ".join(parts1), "  ".join(parts2)


def _parse_ffmpeg_progress(line: str) -> dict | None:
    """Parse ffmpeg progress output line."""
    info = {}
    time_match = re.search(r"time=(\d{2}:\d{2}:\d{2}\.\d{2})", line)
    if time_match:
        info["time"] = time_match.group(1)
    size_match = re.search(r"size=\s*(\d+)(\w+)", line)
    if size_match:
        info["size"] = f"{size_match.group(1)}{size_match.group(2)}"
    speed_match = re.search(r"speed=\s*([\d.]+)x", line)
    if speed_match:
        info["speed"] = f"{speed_match.group(1)}x"
    return info if info else None


def _build_record_cmd(
    ffmpeg: str, url: str, output: str, duration: float | None = None
) -> list[str]:
    """Build the ffmpeg command line for recording a remote stream.

    `-fflags nobuffer` is intentionally not used: recent ffmpeg builds (e.g.
    2026-07 nightly) make `-c copy` recordings empty or truncated with it
    (0 packets muxed even though input demuxes fine).
    """
    try:
        target = parse_remote_stream_url(url, allow_loopback=True)
    except ValueError as exc:
        raise ValueError(f"不安全的流地址：{url!r} ({exc})") from exc
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "info",
        "-stats",
        "-protocol_whitelist",
        FFMPEG_REMOTE_PROTOCOL_WHITELIST,
        "-rw_timeout",
        "15000000",
        "-thread_queue_size",
        "512",
        "-i",
        target.raw,
        "-c",
        "copy",
    ]
    if urlsplit(target.raw).path.lower().endswith((".m3u8", ".m3u")):
        cmd[1:1] = [
            "-allowed_extensions",
            "ALL",
            "-allowed_segment_extensions",
            "ALL",
            "-extension_picky",
            "0",
            "-reconnect",
            "1",
            "-reconnect_streamed",
            "1",
            "-reconnect_delay_max",
            "2",
            "-reconnect_max_retries",
            "5",
            "-http_persistent",
            "0",
        ]
    if duration:
        cmd += ["-t", str(duration)]
    # Crash-safe fragmented MP4/MOV so killed/interrupted recordings remain playable.
    if output.lower().endswith((".mp4", ".mov", ".m4v")):
        cmd += ["-movflags", "+frag_keyframe+empty_moov+default_base_moof"]
    cmd += ["-y", output]
    return cmd
