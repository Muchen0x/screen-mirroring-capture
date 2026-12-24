"""Headless ffmpeg recording lifecycle service with non-blocking graceful stop."""

from __future__ import annotations

import logging
import subprocess
import threading
from collections import deque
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


class RecorderService:
    """Manages ffmpeg recording subprocess, stderr progress parsing, and race-safe teardown."""

    def __init__(self, *, mark_history_fn: Callable[[str, str], None] = _mark_history_record) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._recording: bool = False
        self._stop_requested: bool = False
        self._last_output_path: str = ""
        self._mark_history = mark_history_fn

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

        Raises OSError if the output parent directory cannot be created.
        """
        Path(output).parent.mkdir(parents=True, exist_ok=True)
        cmd = _build_record_cmd(ffmpeg, url, output, duration)
        log.info("开始录制: %s", " ".join(cmd))

        with self._lock:
            self._recording = True
            self._stop_requested = False
            self._last_output_path = output

        def worker() -> None:
            stderr_tail: deque[str] = deque(maxlen=200)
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
                on_finished(False, f"录制异常：{exc}", output)

        threading.Thread(target=worker, daemon=True).start()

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

    def stop_async(self, *, grace_timeout: float = 3.0) -> bool:
        """Request graceful stop without blocking the caller/UI thread."""
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None:
                return False
            self._stop_requested = True

        threading.Thread(
            target=self._send_graceful_stop,
            args=(proc, grace_timeout),
            daemon=True,
        ).start()
        return True

    def stop_and_wait(self, *, timeout: float = 1.5) -> None:
        """Synchronously stop active recording during application shutdown (race-safe)."""
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None:
                return
            self._stop_requested = True

        self._send_graceful_stop(proc, timeout)
