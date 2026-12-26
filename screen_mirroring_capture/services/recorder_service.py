"""Headless ffmpeg recording lifecycle service with naming templates and lightweight queueing."""

from __future__ import annotations

import logging
import re
import subprocess
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from ..media import (
    _NO_WINDOW,
    _build_record_cmd,
    _format_duration,
    _format_size,
    _parse_ffmpeg_progress,
    _parse_time_to_seconds,
)
from ..storage import _mark_history_record

log = logging.getLogger(__name__)

DEFAULT_RECORD_TEMPLATE = "recording_{datetime}"
RECORD_TEMPLATE_PRESETS: tuple[str, ...] = (
    DEFAULT_RECORD_TEMPLATE,
    "{date}_{remark}_{res}",
    "{datetime}_{proto}_{remark}",
    "{date}_{time}_{res}",
)

_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")
_ILLEGAL_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_TRAVERSAL_DOTS_RE = re.compile(r"\.{2,}")
_MULTI_SEP_RE = re.compile(r"[_-]{2,}")
_MULTI_SPACE_RE = re.compile(r"\s+")
_WIN_RESERVED_STEMS = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def _sanitize_token(value: str) -> str:
    """Sanitize a single placeholder replacement value against traversal and illegal chars."""
    text = str(value or "").strip()
    if not text:
        return ""
    text = _TRAVERSAL_DOTS_RE.sub("_", text)
    text = _ILLEGAL_FILENAME_CHARS_RE.sub("_", text)
    text = _MULTI_SPACE_RE.sub(" ", text)
    text = _MULTI_SEP_RE.sub("_", text)
    return text.strip(" _-.")


def render_record_filename(
    template: str,
    *,
    remark: str = "",
    resolution: str = "",
    proto: str = "",
    now: datetime | None = None,
    max_length: int = 120,
    fallback_prefix: str = "recording",
) -> str:
    """Render a safe base filename (without extension) from a user template.

    Supported placeholders: ``{date}``, ``{time}``, ``{datetime}``,
    ``{remark}``, ``{res}``, ``{proto}``. Unknown or missing placeholders
    degrade cleanly to empty strings without raising, and the rendered stem
    is sanitized against Windows illegal characters, reserved device names,
    and path-traversal segments.
    """
    ts = now if now is not None else datetime.now()
    date_str = ts.strftime("%Y%m%d")
    time_str = ts.strftime("%H%M%S")
    dt_str = f"{date_str}_{time_str}"

    values: dict[str, str] = {
        "date": date_str,
        "time": time_str,
        "datetime": dt_str,
        "remark": _sanitize_token(remark),
        "res": _sanitize_token(resolution),
        "proto": _sanitize_token(proto),
    }

    raw_template = (template or "").strip() or DEFAULT_RECORD_TEMPLATE
    rendered = _PLACEHOLDER_RE.sub(lambda m: values.get(m.group(1).lower(), ""), raw_template)
    # Remove any unclosed or stray braces, traversal dot-runs, and Windows illegal chars.
    rendered = rendered.replace("{", "").replace("}", "")
    rendered = _TRAVERSAL_DOTS_RE.sub("_", rendered)
    rendered = _ILLEGAL_FILENAME_CHARS_RE.sub("_", rendered)
    rendered = _MULTI_SPACE_RE.sub(" ", rendered)
    rendered = _MULTI_SEP_RE.sub("_", rendered)
    rendered = rendered.strip(" _-.")

    safe_limit = max(16, int(max_length))
    if len(rendered) > safe_limit:
        rendered = rendered[:safe_limit].rstrip(" _-.")

    prefix = _sanitize_token(fallback_prefix) or "recording"
    if not rendered:
        rendered = f"{prefix}_{dt_str}"[:safe_limit].rstrip(" _-.")

    stem_head = rendered.split(".", 1)[0].strip().upper()
    if stem_head in _WIN_RESERVED_STEMS:
        rendered = f"{prefix}_{rendered}"[:safe_limit].rstrip(" _-.")

    return rendered


@dataclass(frozen=True)
class RecordTask:
    """A queued or active recording job."""

    url: str
    output: str
    duration: float | None
    ffmpeg: str
    remark: str = ""


class RecorderService:
    """Manages ffmpeg recording subprocess, stderr progress parsing, lightweight queue, and race-safe teardown."""

    def __init__(self, *, mark_history_fn: Callable[[str, str], None] = _mark_history_record) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._worker_thread: threading.Thread | None = None
        self._recording: bool = False
        self._stop_requested: bool = False
        self._last_output_path: str = ""
        self._mark_history = mark_history_fn
        self._queue: deque[RecordTask] = deque()
        self._queue_on_progress: Callable[[str, int], None] | None = None
        self._queue_on_finished: Callable[[bool, str, str], None] | None = None
        self._queue_on_next_started: Callable[[RecordTask], None] | None = None
        self._queue_popen_fn: Callable[..., subprocess.Popen] = subprocess.Popen

    @property
    def is_recording(self) -> bool:
        with self._lock:
            return self._recording

    @is_recording.setter
    def is_recording(self, value: bool) -> None:
        with self._lock:
            self._recording = bool(value)

    @property
    def proc(self) -> subprocess.Popen | None:
        with self._lock:
            return self._proc

    @proc.setter
    def proc(self, value: subprocess.Popen | None) -> None:
        with self._lock:
            self._proc = value

    @property
    def last_output_path(self) -> str:
        with self._lock:
            return self._last_output_path

    @property
    def queue_size(self) -> int:
        with self._lock:
            return len(self._queue)

    def pending_tasks(self) -> list[RecordTask]:
        """Return a snapshot list of pending recording tasks in FIFO order."""
        with self._lock:
            return list(self._queue)

    def enqueue(
        self,
        task: RecordTask,
        *,
        on_progress: Callable[[str, int], None] | None = None,
        on_finished: Callable[[bool, str, str], None] | None = None,
        on_next_started: Callable[[RecordTask], None] | None = None,
        popen_fn: Callable[..., subprocess.Popen] | None = None,
    ) -> bool:
        """Start *task* immediately when idle, or append it to the FIFO recording queue.

        Returns ``True`` if started immediately, ``False`` if queued behind an active job.
        """
        with self._lock:
            if on_progress is not None:
                self._queue_on_progress = on_progress
            if on_finished is not None:
                self._queue_on_finished = on_finished
            if on_next_started is not None:
                self._queue_on_next_started = on_next_started
            if popen_fn is not None:
                self._queue_popen_fn = popen_fn

            if self._recording:
                self._queue.append(task)
                log.info("录制任务已入队（队列长度=%d）: %s", len(self._queue), task.output)
                return False

            prog_cb = self._queue_on_progress or (lambda _text, _pct: None)
            fin_cb = self._queue_on_finished or (lambda _ok, _msg, _out: None)
            run_popen = self._queue_popen_fn

        self.start(
            task.url,
            task.output,
            task.duration,
            task.ffmpeg,
            on_progress=prog_cb,
            on_finished=fin_cb,
            popen_fn=run_popen,
        )
        return True

    def cancel_queued(self, index: int | None = None) -> RecordTask | None:
        """Remove and return a queued task by index (defaults to the most recently queued)."""
        with self._lock:
            if not self._queue:
                return None
            if index is None:
                return self._queue.pop()
            if index < 0:
                index += len(self._queue)
            if index < 0 or index >= len(self._queue):
                return None
            items = list(self._queue)
            removed = items.pop(index)
            self._queue = deque(items)
            return removed

    def clear_queue(self) -> int:
        """Clear all pending queued tasks and return how many were removed."""
        with self._lock:
            count = len(self._queue)
            self._queue.clear()
            return count

    def _start_next_if_queued(self) -> None:
        """Pop and launch the next queued task if idle and queue is non-empty."""
        with self._lock:
            if self._recording or not self._queue:
                return
            next_task = self._queue.popleft()
            prog_cb = self._queue_on_progress or (lambda _text, _pct: None)
            fin_cb = self._queue_on_finished or (lambda _ok, _msg, _out: None)
            started_cb = self._queue_on_next_started
            run_popen = self._queue_popen_fn

        if started_cb is not None:
            try:
                started_cb(next_task)
            except Exception:
                log.debug("on_next_started 回调异常", exc_info=True)
        try:
            self.start(
                next_task.url,
                next_task.output,
                next_task.duration,
                next_task.ffmpeg,
                on_progress=prog_cb,
                on_finished=fin_cb,
                popen_fn=run_popen,
            )
        except Exception as exc:
            fin_cb(False, f"录制异常：{exc}", next_task.output)
            self._start_next_if_queued()

    def start(
        self,
        url: str,
        output: str,
        duration: float | None,
        ffmpeg: str,
        *,
        on_progress: Callable[[str, int], None],
        on_finished: Callable[[bool, str, str], None],
        popen_fn: Callable[..., subprocess.Popen] = subprocess.Popen,
    ) -> None:
        """Start an ffmpeg recording job on a background daemon thread.

        Raises ValueError if *url* is unsafe, or OSError if the output parent
        directory cannot be created.
        """
        cmd = _build_record_cmd(ffmpeg, url, output, duration)
        Path(output).parent.mkdir(parents=True, exist_ok=True)
        log.info("开始录制: %s", " ".join(cmd))

        with self._lock:
            self._recording = True
            self._stop_requested = False
            self._last_output_path = output
            self._queue_on_progress = on_progress
            self._queue_on_finished = on_finished
            self._queue_popen_fn = popen_fn

        def worker() -> None:
            stderr_tail: deque[str] = deque(maxlen=200)
            stop_req = False
            try:
                proc = popen_fn(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=_NO_WINDOW,
                )
                with self._lock:
                    self._proc = proc
                    early_stop = self._stop_requested
                if early_stop:
                    self._send_graceful_stop(proc, 1.5)
                    rc = proc.wait()
                else:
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
                                on_progress("录制中 · " + " · ".join(parts), pct)
                    rc = proc.wait()
                with self._lock:
                    self._proc = None
                    self._recording = False
                    self._worker_thread = None
                    stop_req = self._stop_requested
                ok = rc == 0 or (stop_req and rc in (0, 255))
                if ok and Path(output).is_file():
                    self._mark_history(url, output)
                    sz = _format_size(Path(output).stat().st_size)
                    on_finished(True, f"录制完成 · {Path(output).name} ({sz})", output)
                else:
                    tail = stderr_tail[-1] if stderr_tail else f"exit={rc}"
                    on_finished(False, f"录制失败：{tail}", output)
            except Exception as exc:
                with self._lock:
                    self._proc = None
                    self._recording = False
                    self._worker_thread = None
                    stop_req = self._stop_requested
                on_finished(False, f"录制异常：{exc}", output)
            finally:
                if not stop_req:
                    self._start_next_if_queued()

        thread = threading.Thread(target=worker, daemon=True)
        with self._lock:
            self._worker_thread = thread
        thread.start()

    @staticmethod
    def _send_graceful_stop(proc: subprocess.Popen, grace_timeout: float) -> None:
        """Send 'q\\n' to ffmpeg stdin, falling back to terminate/kill after grace_timeout."""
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
        try:
            proc.wait(timeout=grace_timeout)
            return
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=1.0)
            return
        except Exception:
            pass
        try:
            proc.kill()
        except Exception:
            pass

    def stop_async(self, *, grace_timeout: float = 3.0, clear_queue: bool = False) -> bool:
        """Request graceful stop without blocking the caller/UI thread."""
        with self._lock:
            if clear_queue:
                self._queue.clear()
            proc = self._proc
            if proc is None:
                if not self._recording:
                    return False
                self._stop_requested = True
                return True
            if proc.poll() is not None:
                return False
            self._stop_requested = True

        threading.Thread(
            target=self._send_graceful_stop,
            args=(proc, grace_timeout),
            daemon=True,
        ).start()
        return True

    def stop_and_wait(self, *, timeout: float = 1.5) -> None:
        """Synchronously stop active recording and clear pending queue during shutdown."""
        with self._lock:
            self._queue.clear()
            proc = self._proc
            worker_thread = self._worker_thread
            if proc is None:
                if not self._recording:
                    return
                self._stop_requested = True
            elif proc.poll() is not None:
                return
            else:
                self._stop_requested = True

        if proc is not None:
            self._send_graceful_stop(proc, timeout)
        elif worker_thread is not None and worker_thread is not threading.current_thread():
            worker_thread.join(timeout=timeout)
