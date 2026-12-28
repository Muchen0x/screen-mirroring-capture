"""Centralized logging configuration, level classification, and beginner-friendly formatting."""

from __future__ import annotations

import logging
import logging.handlers
import queue
import re
import threading
import time
from pathlib import Path
from typing import TextIO

LOG_FORMAT = "%(asctime)s [%(levelname)s] [%(name)s] %(message)s"
LOG_DATE_FORMAT = "%H:%M:%S"

NOISY_THIRD_PARTY_LOGGERS: tuple[str, ...] = (
    "zeroconf",
    "urllib3",
    "asyncio",
    "PIL",
    "chardet",
    "charset_normalizer",
)

_LOG_LINE_RE = re.compile(
    r"^(?P<ts>\d{2}:\d{2}:\d{2})\s+\[(?P<lvl>[A-Z]+)\]\s+\[[^\]]+\]\s*(?P<body>.*)$",
    re.S,
)
_URL_RE = re.compile(r"https?://[^\s<>\"']+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

_SIMPLE_MODE_INFO_NOISE: tuple[str, ...] = (
    "using proactor",
    "m-search",
    "ssdp notify",
    "ssdp alive",
    "ssdp 服务广播",
    "advertised on",
    "zeroconf",
    "bonjour",
    "get /description",
    "get /scpd",
    "http/1.1",
    "event loop",
    "socket closed",
    "client disconnected",
)


def configure_root_logging(*, verbose: bool = False) -> None:
    """Apply consistent root and third-party logger levels across the application."""
    root_level = logging.DEBUG if verbose else logging.INFO
    logging.getLogger().setLevel(root_level)
    dep_level = logging.INFO if verbose else logging.WARNING
    for name in NOISY_THIRD_PARTY_LOGGERS:
        logging.getLogger(name).setLevel(dep_level)


class BufferedSessionFileHandler(logging.Handler):
    """Session file handler that batches flushes to avoid per-line synchronous fsync/flush stalls."""

    def __init__(self, log_file: Path, *, flush_interval_sec: float = 0.5) -> None:
        super().__init__()
        self.log_file = Path(log_file)
        self._flush_interval = max(0.05, float(flush_interval_sec))
        self._fh: TextIO | None = None
        self._last_flush = 0.0
        self._dirty_lines = 0

    @property
    def is_open(self) -> bool:
        return self._fh is not None and not self._fh.closed

    def emit(self, record: logging.LogRecord) -> None:
        barrier: threading.Event | None = getattr(record, "_smc_flush_barrier", None)
        if barrier is not None:
            self.flush()
            barrier.set()
            return
        try:
            msg = getattr(record, "_smc_prebuilt_msg", None)
            if not isinstance(msg, str):
                msg = self.format(record)
            if self._fh is None or self._fh.closed:
                self.log_file.parent.mkdir(parents=True, exist_ok=True)
                self._fh = open(self.log_file, "a", encoding="utf-8")
                self._last_flush = 0.0
            self._fh.write(msg + "\n")
            self._dirty_lines += 1
            now = time.monotonic()
            if (
                record.levelno >= logging.WARNING
                or self._last_flush == 0.0
                or (now - self._last_flush) >= self._flush_interval
                or self._dirty_lines >= 64
            ):
                self._fh.flush()
                self._last_flush = now
                self._dirty_lines = 0
        except Exception:
            pass

    def flush(self) -> None:
        if self._fh is not None and not self._fh.closed:
            try:
                self._fh.flush()
                self._dirty_lines = 0
                self._last_flush = time.monotonic()
            except Exception:
                pass

    def close(self) -> None:
        try:
            self.flush()
            if self._fh is not None and not self._fh.closed:
                self._fh.close()
        except Exception:
            pass
        self._fh = None
        super().close()


class AsyncSessionLogger:
    """Non-blocking QueueHandler + QueueListener pipeline for background session log writes."""

    def __init__(self, log_file: Path, *, flush_interval_sec: float = 0.5) -> None:
        self._queue: queue.SimpleQueue[logging.LogRecord] = queue.SimpleQueue()
        self.file_handler = BufferedSessionFileHandler(log_file, flush_interval_sec=flush_interval_sec)
        self.file_handler.setFormatter(logging.Formatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT))
        self.queue_handler = logging.handlers.QueueHandler(self._queue)
        self._listener = logging.handlers.QueueListener(
            self._queue,
            self.file_handler,
            respect_handler_level=True,
        )
        self._started = False

    def start(self) -> None:
        if not self._started:
            self._listener.start()
            self._started = True

    def enqueue_line(self, formatted_msg: str, *, levelno: int = logging.INFO) -> None:
        """Enqueue a pre-formatted line for asynchronous background disk writing."""
        if not self._started:
            self.start()
        rec = logging.LogRecord("smc.session", levelno, "", 0, formatted_msg, (), None)
        rec._smc_prebuilt_msg = formatted_msg
        self.queue_handler.emit(rec)

    def flush(self, timeout: float = 1.0) -> None:
        """Wait until all previously queued lines have been flushed by the background listener."""
        if not self._started:
            self.file_handler.flush()
            return
        barrier = threading.Event()
        rec = logging.LogRecord("smc.session", logging.INFO, "", 0, "", (), None)
        rec._smc_flush_barrier = barrier
        self.queue_handler.emit(rec)
        barrier.wait(timeout=max(0.05, float(timeout)))

    def stop(self) -> None:
        if self._started:
            self._listener.stop()
            self._started = False
        self.file_handler.close()


def classify_log_level(msg: str, levelno: int | None = None) -> str:
    """Normalize a log record or formatted line into ERROR | WARNING | INFO."""
    if levelno is not None:
        if levelno >= logging.ERROR:
            return "ERROR"
        if levelno >= logging.WARNING:
            return "WARNING"
        return "INFO"
    if "[ERROR]" in msg or "[CRITICAL]" in msg:
        return "ERROR"
    if "[WARNING]" in msg or "[WARN]" in msg:
        return "WARNING"
    return "INFO"


def shorten_log_urls(text: str) -> str:
    """Shorten overly long URLs inside user-facing log text for readability."""

    def _repl(match: re.Match[str]) -> str:
        raw = match.group(0)
        return raw if len(raw) <= 56 else raw[:40] + "…" + raw[-12:]

    return _URL_RE.sub(_repl, text)


def format_friendly_log(raw_msg: str, kind: str) -> str | None:
    """Convert a technical log line into plain Chinese for everyday users when Debug mode is OFF.

    Returns ``None`` for debug records and low-level plumbing noise that should be hidden
    outside Debug mode. WARNING and ERROR records are always retained.
    """
    text = (raw_msg or "").strip()
    if not text:
        return None
    if "[DEBUG]" in text:
        return None

    m = _LOG_LINE_RE.match(text)
    ts = m.group("ts") if m else ""
    body = m.group("body").strip() if m else text
    if not body:
        return None

    low = body.lower()

    if kind == "INFO" and any(tok in low for tok in _SIMPLE_MODE_INFO_NOISE):
        return None

    friendly: str | None = None
    if body.startswith("启动监听："):
        detail = body[len("启动监听：") :].replace("协议=", "支持方式=").replace("IP=", "本机地址=")
        friendly = f"正在开启投屏接收…（{detail}）"
    elif body.startswith("监听已就绪："):
        detail = body[len("监听已就绪：") :].replace("协议=", "支持方式=").replace("IP=", "本机地址=")
        friendly = f"已准备就绪，手机现在可以搜索并投屏到此电脑（{detail}）"
    elif "停止监听" in body or ("已停止" in body and "监听" in body):
        friendly = "已停止等待手机投屏"
    elif body.startswith("捕获到视频链接："):
        url_part = shorten_log_urls(body[len("捕获到视频链接：") :].strip())
        friendly = f"收到手机投屏链接：{url_part}" if url_part else "已收到手机发来的视频链接"
    elif "捕获到" in body or "setavtransporturi" in low:
        friendly = "已收到手机发来的视频链接"
    elif "热重启" in body or "网络环境变化" in body or "休眠" in body:
        friendly = "检测到网络或系统状态变化，正在自动重新连接…"
    elif "收到重复启动请求" in body:
        friendly = "检测到重复打开程序，已将当前窗口置顶"
    elif "10048" in low or "address already in use" in low or "端口占用" in body:
        friendly = "端口被其他程序占用，请右键协议标签更换端口或关闭冲突软件"
    elif "10013" in low or "permissionerror" in low or "access is denied" in low:
        friendly = "网络权限受限，请检查系统防火墙是否放行本程序"
    elif "timed out" in low or "timeout" in low:
        friendly = "连接超时，请确认手机和电脑连接在同一个 Wi-Fi 下"
    elif "failed to start dlna" in low:
        friendly = "DLNA 投屏服务启动失败，请检查端口占用或防火墙设置"
    elif "failed to start airplay" in low:
        friendly = "AirPlay 投屏服务启动失败，请检查端口占用或防火墙设置"
    elif "failed to start cast" in low:
        friendly = "Cast 投屏服务启动失败，请检查端口占用或防火墙设置"
    elif "pair-setup" in low or "pair-verify" in low:
        friendly = "AirPlay 设备配对验证异常，请重新发起投屏"
    elif "audio capture" in low and ("failed" in low or "unavailable" in low):
        friendly = "AirPlay 音频录制未能启动，不影响视频链接捕获"
    elif ("ffprobe" in low or "ffmpeg" in low) and ("not found" in low or "找不到" in body or "失败" in body):
        friendly = "视频处理组件（FFmpeg）未就绪或探测失败，不影响直接播放"
    elif "mpv" in low and "ipc" in low:
        friendly = "已向正在运行的播放器发送播放指令（超时将自动重开播放器）"
    else:
        if kind == "INFO" and m is not None and not _CJK_RE.search(body):
            return None
        friendly = shorten_log_urls(body)

    if kind == "ERROR" and not friendly.startswith(("✖", "错误：")):
        friendly = f"错误：{friendly}"
    elif kind == "WARNING" and not friendly.startswith(("⚠", "警告：")):
        friendly = f"警告：{friendly}"

    return f"{ts}  {friendly}" if ts else friendly
