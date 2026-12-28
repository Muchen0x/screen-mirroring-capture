"""Headless ffmpeg recording lifecycle service with atomic queueing, segment pause/resume, and Job Object guard."""

from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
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
from .win_job import ProcessJobGuard, get_default_job_guard

log = logging.getLogger(__name__)
_POPEN_TYPE = subprocess.Popen

DEFAULT_RECORD_TEMPLATE = "recording_{datetime}"
RECORD_TEMPLATE_PRESETS: tuple[str, ...] = (
    DEFAULT_RECORD_TEMPLATE,
    "{date}_{remark}_{res}",
    "{datetime}_{proto}_{remark}",
    "{date}_{time}_{res}",
)

_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")
_SIZE_BYTES_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([a-zA-Z]+)\s*$")
_FFMPEG_DURATION_RE = re.compile(r"Duration:\s*(\d+:\d+:\d+(?:\.\d+)?)")
_ILLEGAL_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_TRAVERSAL_DOTS_RE = re.compile(r"\.{2,}")
_MULTI_SEP_RE = re.compile(r"[_-]{2,}")
_MULTI_SPACE_RE = re.compile(r"\s+")
_WIN_RESERVED_STEMS = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def _norm_path(path: str) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _parse_size_bytes(raw: str) -> int | None:
    """Parse an ffmpeg size token such as '9750kB' or '12MiB' into integer bytes."""
    m = _SIZE_BYTES_RE.match(str(raw or ""))
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2).lower().replace("i", "")
    if unit in ("b",):
        return int(val)
    if unit in ("kb", "k"):
        return int(val * 1024)
    if unit in ("mb", "m"):
        return int(val * 1024 * 1024)
    if unit in ("gb", "g"):
        return int(val * 1024 * 1024 * 1024)
    return None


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
    job_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])


@dataclass(frozen=True)
class RecordJobEvent:
    """Structured lifecycle event for a recording job."""

    job_id: str
    output: str
    state: str  # queued | started | progress | paused | resumed | finalizing | finished
    text: str = ""
    pct: int = -1
    ok: bool | None = None


@dataclass
class _ActiveJob:
    """Runtime tracking state for one active multi-segment recording job."""

    task: RecordTask
    proc: subprocess.Popen | None = None
    thread: threading.Thread | None = None
    state: str = "RUNNING"  # RUNNING | PAUSING | PAUSED | FINALIZING | FINISHED
    pause_requested: bool = False
    stop_requested: bool = False
    delete_on_stop: bool = False
    resume_or_stop_event: threading.Event = field(default_factory=threading.Event)
    parts: list[Path] = field(default_factory=list)
    accumulated_sec: float = 0.0
    accumulated_bytes: int = 0
    segment_idx: int = 0


def _segment_part_path(final_output: Path, job_id: str, index: int) -> Path:
    return final_output.parent / f".{final_output.stem}.smc_part_{job_id}_{index:03d}{final_output.suffix}"


def _escape_concat_path(path: Path) -> str:
    return str(path.resolve()).replace("\\", "/").replace("'", r"'\''")


def _default_concat_segments(ffmpeg: str, parts: list[Path], final_output: Path, job_id: str) -> tuple[bool, str]:
    """Losslessly concatenate finalized recording segments via ffmpeg concat demuxer."""
    list_file = final_output.parent / f".{final_output.stem}.smc_concat_{job_id}.txt"
    try:
        lines = [f"file '{_escape_concat_path(p)}'" for p in parts if p.is_file() and p.stat().st_size > 0]
        if not lines:
            return False, "没有可合并的有效分段文件"
        list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_file),
            "-c",
            "copy",
        ]
        if final_output.suffix.lower() in (".mp4", ".mov", ".m4v"):
            cmd += ["-movflags", "+faststart"]
        cmd += ["-y", str(final_output)]
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_NO_WINDOW,
        )
        if res.returncode == 0 and final_output.is_file() and final_output.stat().st_size > 0:
            return True, ""
        err_text = (res.stderr or "").strip().splitlines()
        return False, err_text[-1] if err_text else f"concat exit={res.returncode}"
    except Exception as exc:
        return False, str(exc)
    finally:
        try:
            list_file.unlink(missing_ok=True)
        except OSError:
            pass


class RecorderService:
    """Manages ffmpeg recording subprocesses with atomic concurrency control, segment pause/resume, and Job Object guard."""

    def __init__(
        self,
        *,
        mark_history_fn: Callable[[str, str], None] = _mark_history_record,
        max_concurrent: int = 1,
        job_guard: ProcessJobGuard | None = None,
        concat_fn: Callable[[str, list[Path], Path, str], tuple[bool, str]] = _default_concat_segments,
    ) -> None:
        self._lock = threading.Lock()
        self._max_concurrent: int = max(1, int(max_concurrent))
        self._active_jobs: dict[str, _ActiveJob] = {}  # keyed by job_id
        self._reserved_paths: set[str] = set()  # normalized paths held by active + queued tasks
        self._legacy_proc: subprocess.Popen | None = None
        self._legacy_recording: bool = False
        self._last_output_path: str = ""
        self._mark_history = mark_history_fn
        self._job_guard: ProcessJobGuard = job_guard if job_guard is not None else get_default_job_guard()
        self._concat_fn = concat_fn

        self._queue: deque[RecordTask] = deque()
        self._queue_on_progress: Callable[[str, int], None] | None = None
        self._queue_on_job_progress: Callable[[str, str, int], None] | None = None
        self._queue_on_finished: Callable[[bool, str, str], None] | None = None
        self._queue_on_next_started: Callable[[RecordTask], None] | None = None
        self._queue_on_job_event: Callable[[RecordJobEvent], None] | None = None
        self._queue_popen_fn: Callable[..., subprocess.Popen] = subprocess.Popen

    def _emit_job_event(self, event: RecordJobEvent) -> None:
        cb = self._queue_on_job_event
        if cb is not None:
            try:
                cb(event)
            except Exception:
                log.debug("on_job_event 回调异常", exc_info=True)

    def _reserve_unique_output_locked(self, output: str) -> str:
        """Reserve a normalized output path atomically, avoiding collisions with active/queued jobs and existing files."""
        norm = _norm_path(output)
        if norm not in self._reserved_paths:
            self._reserved_paths.add(norm)
            return output
        p = Path(output)
        stem, suffix, parent = p.stem, p.suffix, p.parent
        idx = 1
        while True:
            cand = str(parent / f"{stem}_{idx}{suffix}")
            cand_norm = _norm_path(cand)
            if cand_norm not in self._reserved_paths and not Path(cand).exists():
                self._reserved_paths.add(cand_norm)
                return cand
            idx += 1

    def _release_path_locked(self, output: str) -> None:
        self._reserved_paths.discard(_norm_path(output))

    def _primary_job_locked(self) -> _ActiveJob | None:
        return next(iter(self._active_jobs.values()), None)

    def _resolve_job_locked(self, target: str | None) -> _ActiveJob | None:
        if not target:
            return self._primary_job_locked()
        if target in self._active_jobs:
            return self._active_jobs[target]
        norm = _norm_path(target)
        for job in self._active_jobs.values():
            if job.task.output == target or _norm_path(job.task.output) == norm:
                return job
        return None

    @property
    def max_concurrent(self) -> int:
        with self._lock:
            return self._max_concurrent

    def set_max_concurrent(self, limit: int) -> int:
        """Update max concurrent recordings (>= 1) and promote queued tasks if slots opened."""
        n = max(1, int(limit))
        with self._lock:
            self._max_concurrent = n
        self._start_next_if_queued()
        return n

    def active_jobs(self) -> list[RecordTask]:
        """Return a snapshot list of currently active recording tasks."""
        with self._lock:
            return [job.task for job in self._active_jobs.values()]

    @property
    def active_count(self) -> int:
        with self._lock:
            return len(self._active_jobs)

    @property
    def is_recording(self) -> bool:
        with self._lock:
            return bool(self._active_jobs) or self._legacy_recording

    @is_recording.setter
    def is_recording(self, value: bool) -> None:
        with self._lock:
            self._legacy_recording = bool(value)

    @property
    def proc(self) -> subprocess.Popen | None:
        with self._lock:
            primary = self._primary_job_locked()
            return primary.proc if primary is not None else self._legacy_proc

    @proc.setter
    def proc(self, value: subprocess.Popen | None) -> None:
        with self._lock:
            primary = self._primary_job_locked()
            if primary is not None:
                primary.proc = value
            else:
                self._legacy_proc = value

    @property
    def is_paused(self) -> bool:
        with self._lock:
            primary = self._primary_job_locked()
            return bool(primary is not None and primary.state in ("PAUSING", "PAUSED"))

    def is_job_paused(self, target: str | None = None) -> bool:
        with self._lock:
            job = self._resolve_job_locked(target)
            return bool(job is not None and job.state in ("PAUSING", "PAUSED"))

    def pause(self, output: str | None = None) -> bool:
        """Pause a running recording job cleanly by finalizing its current segment."""
        proc_to_stop: subprocess.Popen | None = None
        job_id = ""
        job_out = ""
        with self._lock:
            job = self._resolve_job_locked(output)
            if job is None or job.state != "RUNNING" or job.stop_requested:
                return False
            job.pause_requested = True
            job.state = "PAUSING"
            job.resume_or_stop_event.clear()
            proc_to_stop = job.proc
            job_id = job.task.job_id
            job_out = job.task.output

        self._emit_job_event(RecordJobEvent(job_id=job_id, output=job_out, state="paused"))
        if proc_to_stop is not None and proc_to_stop.poll() is None:
            threading.Thread(
                target=self._send_graceful_stop,
                args=(proc_to_stop, 3.0),
                daemon=True,
                name="smc-rec-pause",
            ).start()
        return True

    def resume(self, output: str | None = None) -> bool:
        """Resume a paused recording job by starting its next lossless segment."""
        with self._lock:
            job = self._resolve_job_locked(output)
            if job is None or job.state not in ("PAUSED", "PAUSING") or job.stop_requested:
                return False
            job.pause_requested = False
            job.state = "RUNNING"
            job.resume_or_stop_event.set()
            job_id = job.task.job_id
            job_out = job.task.output
        self._emit_job_event(RecordJobEvent(job_id=job_id, output=job_out, state="resumed"))
        return True

    def toggle_pause(self, output: str | None = None) -> bool | None:
        """Toggle pause state; returns new paused bool, or None if unavailable."""
        with self._lock:
            job = self._resolve_job_locked(output)
            if job is None or job.stop_requested:
                return None
            currently_paused = job.state in ("PAUSING", "PAUSED")
        if currently_paused:
            return False if self.resume(output) else None
        return True if self.pause(output) else None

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
        on_job_progress: Callable[[str, str, int], None] | None = None,
        on_finished: Callable[[bool, str, str], None] | None = None,
        on_next_started: Callable[[RecordTask], None] | None = None,
        on_job_event: Callable[[RecordJobEvent], None] | None = None,
        popen_fn: Callable[..., subprocess.Popen] | None = None,
    ) -> bool:
        """Atomically start *task* when below max_concurrent, or append it to the FIFO queue.

        Returns ``True`` if started immediately, ``False`` if queued behind active job(s).
        """
        with self._lock:
            if on_progress is not None:
                self._queue_on_progress = on_progress
            if on_job_progress is not None:
                self._queue_on_job_progress = on_job_progress
            if on_finished is not None:
                self._queue_on_finished = on_finished
            if on_next_started is not None:
                self._queue_on_next_started = on_next_started
            if on_job_event is not None:
                self._queue_on_job_event = on_job_event
            if popen_fn is not None:
                self._queue_popen_fn = popen_fn

            if len(self._active_jobs) >= self._max_concurrent or (
                self._max_concurrent <= 1 and self._legacy_recording
            ):
                unique_out = self._reserve_unique_output_locked(task.output)
                queued_task = (
                    task
                    if unique_out == task.output
                    else RecordTask(
                        url=task.url,
                        output=unique_out,
                        duration=task.duration,
                        ffmpeg=task.ffmpeg,
                        remark=task.remark,
                        job_id=task.job_id,
                    )
                )
                self._queue.append(queued_task)
                log.info("录制任务已入队（队列长度=%d）: %s", len(self._queue), queued_task.output)
                queued_ev = RecordJobEvent(job_id=queued_task.job_id, output=queued_task.output, state="queued")
                started_now = False
            else:
                # Validate URL before reserving slot so invalid URL raises synchronously.
                _ = _build_record_cmd(task.ffmpeg, task.url, task.output, task.duration)
                unique_out = self._reserve_unique_output_locked(task.output)
                active_task = (
                    task
                    if unique_out == task.output
                    else RecordTask(
                        url=task.url,
                        output=unique_out,
                        duration=task.duration,
                        ffmpeg=task.ffmpeg,
                        remark=task.remark,
                        job_id=task.job_id,
                    )
                )
                job = _ActiveJob(task=active_task)
                self._active_jobs[active_task.job_id] = job
                self._last_output_path = active_task.output
                prog_cb = self._queue_on_progress or (lambda _text, _pct: None)
                job_prog_cb = self._queue_on_job_progress
                fin_cb = self._queue_on_finished or (lambda _ok, _msg, _out: None)
                run_popen = self._queue_popen_fn
                started_now = True

        if not started_now:
            self._emit_job_event(queued_ev)
            return False

        self._launch_registered_job(
            job,
            on_progress=prog_cb,
            on_job_progress=job_prog_cb,
            on_finished=fin_cb,
            popen_fn=run_popen,
        )
        return True

    def cancel_pending(self, output: str) -> RecordTask | None:
        """Remove and return the first queued task whose job_id or output matches *output*."""
        target = str(output or "").strip()
        if not target:
            return None
        target_norm = _norm_path(target)
        with self._lock:
            items = list(self._queue)
            for idx, task in enumerate(items):
                if task.job_id == target or task.output == target or _norm_path(task.output) == target_norm:
                    removed = items.pop(idx)
                    self._queue = deque(items)
                    self._release_path_locked(removed.output)
                    return removed
        return None

    def cancel_queued(self, index: int | None = None) -> RecordTask | None:
        """Remove and return a queued task by index (defaults to the most recently queued)."""
        with self._lock:
            if not self._queue:
                return None
            if index is None:
                removed = self._queue.pop()
                self._release_path_locked(removed.output)
                return removed
            if index < 0:
                index += len(self._queue)
            if index < 0 or index >= len(self._queue):
                return None
            items = list(self._queue)
            removed = items.pop(index)
            self._queue = deque(items)
            self._release_path_locked(removed.output)
            return removed

    def clear_queue(self) -> int:
        """Clear all pending queued tasks and return how many were removed."""
        with self._lock:
            count = len(self._queue)
            for task in self._queue:
                self._release_path_locked(task.output)
            self._queue.clear()
            return count

    def _start_next_if_queued(self) -> None:
        """Pop and launch queued tasks atomically until active jobs reach max_concurrent or queue is empty."""
        while True:
            with self._lock:
                if len(self._active_jobs) >= self._max_concurrent or not self._queue:
                    return
                next_task = self._queue.popleft()
                # Path is already reserved in _reserved_paths when enqueued.
                job = _ActiveJob(task=next_task)
                self._active_jobs[next_task.job_id] = job
                self._last_output_path = next_task.output
                prog_cb = self._queue_on_progress or (lambda _text, _pct: None)
                job_prog_cb = self._queue_on_job_progress
                fin_cb = self._queue_on_finished or (lambda _ok, _msg, _out: None)
                started_cb = self._queue_on_next_started
                run_popen = self._queue_popen_fn

            if started_cb is not None:
                try:
                    started_cb(next_task)
                except Exception:
                    log.debug("on_next_started 回调异常", exc_info=True)
            try:
                self._launch_registered_job(
                    job,
                    on_progress=prog_cb,
                    on_job_progress=job_prog_cb,
                    on_finished=fin_cb,
                    popen_fn=run_popen,
                )
            except Exception as exc:
                fin_cb(False, f"录制异常：{exc}", next_task.output)
                continue

    def start(
        self,
        url: str,
        output: str,
        duration: float | None,
        ffmpeg: str,
        *,
        on_progress: Callable[[str, int], None],
        on_finished: Callable[[bool, str, str], None],
        on_job_progress: Callable[[str, str, int], None] | None = None,
        on_job_event: Callable[[RecordJobEvent], None] | None = None,
        popen_fn: Callable[..., subprocess.Popen] = subprocess.Popen,
        remark: str = "",
    ) -> str:
        """Start an ffmpeg recording job on a background daemon thread; returns its job_id."""
        _ = _build_record_cmd(ffmpeg, url, output, duration)

        with self._lock:
            unique_out = self._reserve_unique_output_locked(output)
            task = RecordTask(url=url, output=unique_out, duration=duration, ffmpeg=ffmpeg, remark=remark)
            job = _ActiveJob(task=task)
            self._active_jobs[task.job_id] = job
            self._last_output_path = task.output
            self._queue_on_progress = on_progress
            if on_job_progress is not None:
                self._queue_on_job_progress = on_job_progress
            if on_job_event is not None:
                self._queue_on_job_event = on_job_event
            self._queue_on_finished = on_finished
            self._queue_popen_fn = popen_fn

        self._launch_registered_job(
            job,
            on_progress=on_progress,
            on_job_progress=on_job_progress,
            on_finished=on_finished,
            popen_fn=popen_fn,
        )
        return task.job_id

    def _launch_registered_job(
        self,
        job: _ActiveJob,
        *,
        on_progress: Callable[[str, int], None],
        on_job_progress: Callable[[str, str, int], None] | None,
        on_finished: Callable[[bool, str, str], None],
        popen_fn: Callable[..., subprocess.Popen],
    ) -> None:
        task = job.task
        final_path = Path(task.output)
        try:
            final_path.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            with self._lock:
                self._active_jobs.pop(task.job_id, None)
                self._release_path_locked(task.output)
            raise

        log.info("开始录制：%s (job=%s)", final_path.name, task.job_id)
        self._emit_job_event(RecordJobEvent(job_id=task.job_id, output=task.output, state="started"))

        def worker() -> None:
            stderr_tail: deque[str] = deque(maxlen=200)
            stop_req = False
            delete_on_stop = False
            last_rc = 0
            eff_duration: float | None = task.duration
            try:
                while True:
                    with self._lock:
                        if job.stop_requested:
                            stop_req = True
                            delete_on_stop = job.delete_on_stop
                            break
                        seg_idx = job.segment_idx
                        rem_duration: float | None = None
                        if task.duration and task.duration > 0:
                            rem_duration = max(0.5, task.duration - job.accumulated_sec)
                        seg_path = (
                            final_path
                            if seg_idx == 0 and not job.parts
                            else _segment_part_path(final_path, task.job_id, seg_idx + 1)
                        )
                        job.state = "RUNNING"

                    cmd = _build_record_cmd(task.ffmpeg, task.url, str(seg_path), rem_duration)
                    log.debug("FFmpeg 录制命令 (seg=%d): %s", seg_idx, " ".join(cmd))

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
                    if isinstance(proc, _POPEN_TYPE) and proc.pid > 0:
                        self._job_guard.assign_pid(proc.pid)

                    with self._lock:
                        job.proc = proc
                        early_stop = job.stop_requested
                        early_pause = job.pause_requested

                    seg_sec = 0.0
                    seg_bytes = 0
                    if early_stop or early_pause:
                        self._send_graceful_stop(proc, 1.5)
                        last_rc = proc.wait()
                    else:
                        assert proc.stderr is not None
                        start_mono = time.monotonic()
                        last_mono: float | None = None
                        last_bytes: int | None = None
                        smoothed_bps: float | None = None
                        for raw in proc.stderr:
                            line = raw.strip()
                            if not line:
                                continue
                            stderr_tail.append(line)
                            if not (eff_duration and eff_duration > 0):
                                dm = _FFMPEG_DURATION_RE.search(line)
                                if dm:
                                    parsed_dur = _parse_time_to_seconds(dm.group(1))
                                    if parsed_dur > 0:
                                        eff_duration = parsed_dur
                            prog = _parse_ffmpeg_progress(line)
                            if prog:
                                time_str = prog.get("time", "")
                                cur_seg_sec = _parse_time_to_seconds(time_str) if time_str else 0.0
                                if cur_seg_sec > seg_sec:
                                    seg_sec = cur_seg_sec
                                total_sec = job.accumulated_sec + seg_sec
                                size_raw = prog.get("size", "")
                                parts_txt: list[str] = []
                                if eff_duration and eff_duration > 0:
                                    parts_txt.append(_format_duration(eff_duration))
                                if size_raw:
                                    cur_bytes = _parse_size_bytes(size_raw)
                                    if cur_bytes is not None and cur_bytes > seg_bytes:
                                        seg_bytes = cur_bytes
                                    total_bytes = (
                                        (job.accumulated_bytes + cur_bytes) if cur_bytes is not None else None
                                    )
                                    if (
                                        total_bytes is not None
                                        and total_bytes > 0
                                        and eff_duration
                                        and eff_duration > 0
                                        and total_sec > 0
                                    ):
                                        est_total_bytes = max(
                                            total_bytes, int(total_bytes * (eff_duration / total_sec))
                                        )
                                        parts_txt.append(
                                            f"{_format_size(total_bytes)} / {_format_size(est_total_bytes)}"
                                        )
                                    elif total_bytes is not None:
                                        parts_txt.append(_format_size(total_bytes))
                                    else:
                                        parts_txt.append(_format_size(size_raw))
                                    if cur_bytes is not None:
                                        now = time.monotonic()
                                        if last_mono is not None and last_bytes is not None:
                                            dt = now - last_mono
                                            if dt >= 0.25 and cur_bytes >= last_bytes:
                                                inst_bps = (cur_bytes - last_bytes) / dt
                                                smoothed_bps = (
                                                    inst_bps
                                                    if smoothed_bps is None
                                                    else (0.65 * smoothed_bps + 0.35 * inst_bps)
                                                )
                                                last_mono = now
                                                last_bytes = cur_bytes
                                        else:
                                            last_mono = now
                                            last_bytes = cur_bytes
                                            elapsed = now - start_mono
                                            if elapsed >= 0.1 and cur_bytes > 0:
                                                smoothed_bps = cur_bytes / elapsed
                                        if smoothed_bps is not None:
                                            parts_txt.append(f"{_format_size(smoothed_bps)}/s")
                                pct = -1
                                if eff_duration and eff_duration > 0 and total_sec > 0:
                                    pct = max(0, min(100, int(total_sec / eff_duration * 100)))
                                    parts_txt.append(f"{pct}%")
                                if parts_txt:
                                    msg = "录制中 · " + " · ".join(parts_txt)
                                    if on_job_progress is not None:
                                        on_job_progress(task.output, msg, pct)
                                    self._emit_job_event(
                                        RecordJobEvent(
                                            job_id=task.job_id,
                                            output=task.output,
                                            state="progress",
                                            text=msg,
                                            pct=pct,
                                        )
                                    )
                                    with self._lock:
                                        is_primary = job is self._primary_job_locked()
                                    if is_primary:
                                        on_progress(msg, pct)
                        last_rc = proc.wait()

                    with self._lock:
                        job.proc = None
                        pause_req = job.pause_requested and not job.stop_requested
                        stop_req = job.stop_requested
                        delete_on_stop = job.delete_on_stop

                    if seg_path.is_file() and seg_path.stat().st_size > 0:
                        job.accumulated_sec += seg_sec
                        job.accumulated_bytes += seg_path.stat().st_size
                        if pause_req or job.parts:
                            # Promote segment into numbered part file so subsequent segments can concat cleanly
                            if seg_path == final_path:
                                part1 = _segment_part_path(final_path, task.job_id, 1)
                                os.replace(final_path, part1)
                                job.parts.append(part1)
                            else:
                                job.parts.append(seg_path)
                    elif seg_path != final_path:
                        try:
                            seg_path.unlink(missing_ok=True)
                        except OSError:
                            pass

                    job.segment_idx += 1

                    if pause_req:
                        with self._lock:
                            if not job.stop_requested:
                                job.state = "PAUSED"
                        # Wait until resumed or stopped
                        job.resume_or_stop_event.wait()
                        with self._lock:
                            job.resume_or_stop_event.clear()
                            if job.stop_requested:
                                stop_req = True
                                delete_on_stop = job.delete_on_stop
                                break
                        continue

                    break

                # ── Finalize job ────────────────────────────────────
                with self._lock:
                    job.state = "FINALIZING"

                if stop_req and delete_on_stop:
                    self._cleanup_job_files(final_path, job.parts)
                    with self._lock:
                        job.state = "FINISHED"
                        self._active_jobs.pop(task.job_id, None)
                        self._release_path_locked(task.output)
                    fin_msg = f"已停止并删除 · {final_path.name}"
                    self._emit_job_event(
                        RecordJobEvent(job_id=task.job_id, output=task.output, state="finished", text=fin_msg, ok=True)
                    )
                    on_finished(True, fin_msg, task.output)
                    return

                concat_err = ""
                if len(job.parts) == 1:
                    os.replace(job.parts[0], final_path)
                    job.parts.clear()
                elif len(job.parts) >= 2:
                    self._emit_job_event(
                        RecordJobEvent(
                            job_id=task.job_id,
                            output=task.output,
                            state="finalizing",
                            text=f"正在合并 {len(job.parts)} 个录制分段…",
                        )
                    )
                    merged_ok, concat_err = self._concat_fn(task.ffmpeg, job.parts, final_path, task.job_id)
                    if merged_ok:
                        for p in job.parts:
                            try:
                                p.unlink(missing_ok=True)
                            except OSError:
                                pass
                        job.parts.clear()

                with self._lock:
                    job.state = "FINISHED"
                    self._active_jobs.pop(task.job_id, None)
                    self._release_path_locked(task.output)

                file_ready = final_path.is_file() and final_path.stat().st_size > 0
                ok = (not concat_err) and file_ready and (stop_req or last_rc == 0)
                if ok:
                    self._mark_history(task.url, task.output)
                    sz = _format_size(final_path.stat().st_size)
                    fin_msg = f"录制完成 · {final_path.name} ({sz})"
                    self._emit_job_event(
                        RecordJobEvent(job_id=task.job_id, output=task.output, state="finished", text=fin_msg, ok=True)
                    )
                    on_finished(True, fin_msg, task.output)
                else:
                    if concat_err:
                        tail = f"分段合并失败（已保留 {len(job.parts)} 个分段）：{concat_err}"
                    else:
                        tail = stderr_tail[-1] if stderr_tail else f"exit={last_rc}"
                    fin_msg = f"录制失败：{tail}"
                    self._emit_job_event(
                        RecordJobEvent(job_id=task.job_id, output=task.output, state="finished", text=fin_msg, ok=False)
                    )
                    on_finished(False, fin_msg, task.output)
            except Exception as exc:
                with self._lock:
                    job.state = "FINISHED"
                    self._active_jobs.pop(task.job_id, None)
                    self._release_path_locked(task.output)
                fin_msg = f"录制异常：{exc}"
                self._emit_job_event(
                    RecordJobEvent(job_id=task.job_id, output=task.output, state="finished", text=fin_msg, ok=False)
                )
                on_finished(False, fin_msg, task.output)
            finally:
                self._start_next_if_queued()

        thread = threading.Thread(target=worker, daemon=True, name=f"smc-rec-{task.job_id[:6]}")
        with self._lock:
            job.thread = thread
        thread.start()

    @staticmethod
    def _cleanup_job_files(final_path: Path, parts: list[Path]) -> None:
        for p in [final_path, *parts]:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                log.debug("停止录制后删除文件失败: %s", p, exc_info=True)
        parts.clear()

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

    def stop_async(
        self,
        *,
        grace_timeout: float = 3.0,
        clear_queue: bool = False,
        delete_file: bool = False,
        output: str | None = None,
    ) -> bool:
        """Request graceful stop without blocking the caller/UI thread."""
        proc: subprocess.Popen | None = None
        with self._lock:
            if clear_queue:
                for q_task in self._queue:
                    self._release_path_locked(q_task.output)
                self._queue.clear()
            job = self._resolve_job_locked(output)
            if job is not None:
                job.delete_on_stop = bool(delete_file)
                job.pause_requested = False
                job.stop_requested = True
                job.resume_or_stop_event.set()
                proc = job.proc
                if proc is None:
                    return True
                if proc.poll() is not None:
                    return job.state == "PAUSED"
            else:
                proc = self._legacy_proc
                if proc is None:
                    if not self._legacy_recording:
                        return False
                    self._legacy_recording = False
                    return True
                if proc.poll() is not None:
                    return False

        threading.Thread(
            target=self._send_graceful_stop,
            args=(proc, grace_timeout),
            daemon=True,
            name="smc-rec-stop",
        ).start()
        return True

    def stop_and_wait(self, *, timeout: float = 1.5) -> None:
        """Synchronously stop all active recordings and clear pending queue during shutdown."""
        to_stop: list[tuple[subprocess.Popen | None, threading.Thread | None]] = []
        with self._lock:
            for q_task in self._queue:
                self._release_path_locked(q_task.output)
            self._queue.clear()
            if self._active_jobs:
                for job in self._active_jobs.values():
                    job.pause_requested = False
                    job.stop_requested = True
                    job.resume_or_stop_event.set()
                    proc = job.proc
                    worker_thread = job.thread
                    if proc is not None and proc.poll() is None:
                        to_stop.append((proc, worker_thread))
                    else:
                        to_stop.append((None, worker_thread))
            elif self._legacy_proc is not None and self._legacy_proc.poll() is None:
                to_stop.append((self._legacy_proc, None))
                self._legacy_recording = False
            else:
                self._legacy_recording = False

        for proc, worker_thread in to_stop:
            if proc is not None:
                self._send_graceful_stop(proc, timeout)
            if worker_thread is not None and worker_thread is not threading.current_thread():
                worker_thread.join(timeout=timeout)
