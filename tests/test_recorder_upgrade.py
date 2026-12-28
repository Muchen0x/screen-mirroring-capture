"""Milestone B regression tests: atomic enqueue, segment pause/resume, fMP4, stop exit codes, Win32 Job Object."""

from __future__ import annotations

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from screen_mirroring_capture.media import _build_record_cmd
from screen_mirroring_capture.services import (
    ProcessJobGuard,
    RecorderService,
    RecordJobEvent,
    RecordTask,
)


def _stream(name: str) -> str:
    return f"https://cdn.example.test/{name}"


class _SegmentFakeProc:
    """Controllable fake ffmpeg process supporting stdin 'q\\n' stop and custom exit codes."""

    def __init__(
        self,
        output_path: str,
        *,
        payload: bytes = b"segment-data",
        stop_rc: int = 0,
        block_until_stop: bool = True,
    ) -> None:
        self._output_path = Path(output_path)
        self._payload = payload
        self._stop_rc = stop_rc
        self._block = block_until_stop
        self._stopped = threading.Event()
        self._done = False
        self.stdin_writes: list[str] = []
        self.stdin = self
        self.stderr = self._iter_stderr()

    def write(self, data: str) -> int:
        self.stdin_writes.append(data)
        if "q" in data:
            self._stopped.set()
        return len(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass

    def _iter_stderr(self):
        yield "frame=  30 fps= 30 q=-1.0 size=     256kB time=00:00:05.00 bitrate= 410.0kbits/s speed=1.0x\n"
        if self._block:
            self._stopped.wait(timeout=5.0)
        self._output_path.parent.mkdir(parents=True, exist_ok=True)
        self._output_path.write_bytes(self._payload)

    def poll(self) -> int | None:
        return self._stop_rc if self._done else None

    def wait(self, timeout: float | None = None) -> int:
        if self._block:
            self._stopped.wait(timeout=timeout or 5.0)
        self._done = True
        return self._stop_rc

    def terminate(self) -> None:
        self._stopped.set()

    def kill(self) -> None:
        self._stopped.set()


class TestRecorderMilestoneB(unittest.TestCase):
    def test_build_record_cmd_adds_crash_safe_fmp4_movflags(self) -> None:
        cmd_mp4 = _build_record_cmd("ffmpeg", _stream("live.m3u8"), "clip.mp4")
        self.assertIn("-movflags", cmd_mp4)
        idx = cmd_mp4.index("-movflags")
        self.assertIn("frag_keyframe", cmd_mp4[idx + 1])
        self.assertIn("empty_moov", cmd_mp4[idx + 1])

        cmd_ts = _build_record_cmd("ffmpeg", _stream("live.m3u8"), "clip.ts")
        self.assertNotIn("-movflags", cmd_ts)

    def test_concurrent_enqueue_prevents_toctou_and_path_clobbering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Pre-create dup_1.mp4 on disk to verify disk collision avoidance too
            (Path(tmp) / "dup_1.mp4").write_bytes(b"existing-file")
            target = str(Path(tmp) / "dup.mp4")

            active_lock = threading.Lock()
            active = 0
            peak = 0
            finished_outputs: list[str] = []
            all_done = threading.Event()
            barrier = threading.Barrier(4)
            started_flags: list[bool] = []

            def fake_popen(cmd, **_kw):
                nonlocal active, peak
                out = cmd[-1]
                with active_lock:
                    active += 1
                    peak = max(peak, active)

                class QuickProc(_SegmentFakeProc):
                    def _iter_stderr(self_inner):
                        time.sleep(0.05)
                        yield "frame=1 size=64kB time=00:00:01.00 speed=1.0x\n"
                        Path(out).write_bytes(b"ok-bytes")

                    def wait(self_inner, timeout=None):
                        nonlocal active
                        with active_lock:
                            active -= 1
                        self_inner._done = True
                        return 0

                return QuickProc(out, block_until_stop=False)

            def on_finished(ok: bool, _msg: str, out: str) -> None:
                self.assertTrue(ok)
                with active_lock:
                    finished_outputs.append(out)
                    if len(finished_outputs) == 4:
                        all_done.set()

            svc = RecorderService(mark_history_fn=lambda _u, _o: None, max_concurrent=1)

            def racer(i: int) -> None:
                barrier.wait()
                started = svc.enqueue(
                    RecordTask(_stream(f"s{i}.m3u8"), target, None, "ffmpeg", f"r{i}"),
                    on_progress=lambda _t, _p: None,
                    on_finished=on_finished,
                    popen_fn=fake_popen,
                )
                with active_lock:
                    started_flags.append(started)

            threads = [threading.Thread(target=racer, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)

            self.assertTrue(all_done.wait(timeout=8.0), "Not all concurrent tasks finished")
            self.assertEqual(peak, 1, "max_concurrent=1 was breached!")
            self.assertEqual(started_flags.count(True), 1)
            self.assertEqual(started_flags.count(False), 3)
            # All 4 outputs must be distinct and existing dup_1.mp4 must stay untouched
            self.assertEqual(len(set(finished_outputs)), 4)
            self.assertEqual((Path(tmp) / "dup_1.mp4").read_bytes(), b"existing-file")

    def test_segment_pause_resume_and_lossless_concat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "segmented.mp4"
            spawned_cmds: list[list[str]] = []
            events: list[RecordJobEvent] = []
            concat_calls: list[list[Path]] = []
            finished_ev = threading.Event()
            finished_res: list[tuple[bool, str, str]] = []
            seg_started = [threading.Event(), threading.Event()]

            def fake_popen(cmd, **_kw):
                idx = len(spawned_cmds)
                spawned_cmds.append(list(cmd))
                if idx < len(seg_started):
                    seg_started[idx].set()
                return _SegmentFakeProc(
                    cmd[-1],
                    payload=f"part-{idx + 1}".encode("utf-8"),
                    stop_rc=0,
                    block_until_stop=True,
                )

            def fake_concat(_ffmpeg: str, parts: list[Path], final_output: Path, _job_id: str) -> tuple[bool, str]:
                concat_calls.append(list(parts))
                merged = b"".join(p.read_bytes() for p in parts)
                final_output.write_bytes(merged)
                return True, ""

            svc = RecorderService(
                mark_history_fn=lambda _u, _o: None,
                concat_fn=fake_concat,
            )
            job_id = svc.start(
                _stream("live.m3u8"),
                str(out_file),
                None,
                "ffmpeg",
                on_progress=lambda _t, _p: None,
                on_finished=lambda ok, m, o: (finished_res.append((ok, m, o)), finished_ev.set()),
                on_job_event=events.append,
                popen_fn=fake_popen,
            )

            self.assertTrue(seg_started[0].wait(timeout=3.0))
            # Wait briefly for proc registration
            deadline = time.monotonic() + 2.0
            while svc.proc is None and time.monotonic() < deadline:
                time.sleep(0.01)

            # Pause segment 1
            self.assertTrue(svc.pause(job_id))
            self.assertTrue(svc.is_paused)
            # Wait until job enters PAUSED state (segment 1 finalized)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if svc._active_jobs.get(job_id) and svc._active_jobs[job_id].state == "PAUSED":
                    break
                time.sleep(0.02)
            self.assertEqual(svc._active_jobs[job_id].state, "PAUSED")
            self.assertEqual(len(svc._active_jobs[job_id].parts), 1)

            # Resume -> segment 2 starts
            self.assertTrue(svc.resume(job_id))
            self.assertFalse(svc.is_paused)
            self.assertTrue(seg_started[1].wait(timeout=3.0))

            # Wait briefly for seg 2 proc registration then stop
            deadline = time.monotonic() + 2.0
            while svc.proc is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(svc.stop_async(output=job_id))
            self.assertTrue(finished_ev.wait(timeout=5.0))

            self.assertEqual(len(spawned_cmds), 2)
            self.assertEqual(len(concat_calls), 1)
            self.assertEqual(len(concat_calls[0]), 2)
            self.assertTrue(finished_res[0][0], f"Expected success, got {finished_res[0]}")
            self.assertEqual(out_file.read_bytes(), b"part-1part-2")
            # Temp part files must be cleaned up after merge
            leftovers = [p.name for p in Path(tmp).iterdir()]
            self.assertEqual(leftovers, ["segmented.mp4"])
            states = [e.state for e in events]
            for expected in ("started", "paused", "resumed", "finalizing", "finished"):
                self.assertIn(expected, states)

    def test_stop_while_paused_promotes_single_segment_without_concat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "paused_stop.mp4"
            concat_called = False
            finished_ev = threading.Event()
            finished_res: list[tuple[bool, str, str]] = []

            def fake_concat(*_a):
                nonlocal concat_called
                concat_called = True
                return True, ""

            svc = RecorderService(mark_history_fn=lambda _u, _o: None, concat_fn=fake_concat)
            job_id = svc.start(
                _stream("live.m3u8"),
                str(out_file),
                None,
                "ffmpeg",
                on_progress=lambda _t, _p: None,
                on_finished=lambda ok, m, o: (finished_res.append((ok, m, o)), finished_ev.set()),
                popen_fn=lambda cmd, **_kw: _SegmentFakeProc(cmd[-1], payload=b"only-seg-1"),
            )
            deadline = time.monotonic() + 2.0
            while svc.proc is None and time.monotonic() < deadline:
                time.sleep(0.01)

            self.assertTrue(svc.pause(job_id))
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if svc._active_jobs.get(job_id) and svc._active_jobs[job_id].state == "PAUSED":
                    break
                time.sleep(0.02)

            self.assertTrue(svc.stop_async(output=job_id))
            self.assertTrue(finished_ev.wait(timeout=5.0))
            self.assertFalse(concat_called)
            self.assertTrue(finished_res[0][0])
            self.assertEqual(out_file.read_bytes(), b"only-seg-1")

    def test_forced_stop_exit_code_1_with_valid_file_reports_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "forced_stop.mp4"
            finished_ev = threading.Event()
            finished_res: list[tuple[bool, str, str]] = []

            svc = RecorderService(mark_history_fn=lambda _u, _o: None)
            svc.start(
                _stream("live.m3u8"),
                str(out_file),
                None,
                "ffmpeg",
                on_progress=lambda _t, _p: None,
                on_finished=lambda ok, m, o: (finished_res.append((ok, m, o)), finished_ev.set()),
                popen_fn=lambda cmd, **_kw: _SegmentFakeProc(cmd[-1], payload=b"valid-fmp4", stop_rc=1),
            )
            deadline = time.monotonic() + 2.0
            while svc.proc is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(svc.stop_async())
            self.assertTrue(finished_ev.wait(timeout=5.0))
            self.assertTrue(finished_res[0][0], f"Expected forced stop rc=1 to succeed: {finished_res[0]}")
            self.assertTrue(out_file.is_file())

    def test_win32_process_job_guard_lifecycle(self) -> None:
        guard = ProcessJobGuard()
        try:
            if sys.platform == "win32":
                self.assertTrue(guard.active)
                self.assertFalse(guard.assign_pid(0))
                self.assertFalse(guard.assign_pid(-1))
        finally:
            guard.close()
            self.assertFalse(guard.active)


if __name__ == "__main__":
    unittest.main()
