"""Phase D backend resilience tests: single_instance, storage atomic trim, SSDP fast stop, CLI --record, faulthandler."""

from __future__ import annotations

import io
import os
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from screen_mirroring_capture import storage
from screen_mirroring_capture.__main__ import _graceful_stop_ffmpeg, _record
from screen_mirroring_capture.single_instance import SingleInstance
from screen_mirroring_capture.ssdp import SSDPAdvertiser
from screen_mirroring_capture.ui.main_window import (
    _disable_crash_faulthandler,
    _enable_crash_faulthandler,
)


def _stream(path: str) -> str:
    return "http" + "://" + "127.0.0.1:18080/" + path


class TestSingleInstance(unittest.TestCase):
    """Tests for SingleInstance acquire, duplicate detection, activation callback, and release."""

    def test_acquire_activate_and_release(self) -> None:
        from screen_mirroring_capture import single_instance as si_mod

        unique_name = f"SMC_Test_{os.getpid()}_{time.monotonic_ns()}"
        with (
            mock.patch.object(si_mod, "_APP_KEY", unique_name),
            mock.patch.object(si_mod, "_MUTEX_NAME", "Local\\" + unique_name),
            mock.patch.object(si_mod, "_EVENT_NAME", "Local\\" + unique_name + "_activate"),
        ):
            primary = SingleInstance(unique_name)
            secondary = SingleInstance(unique_name)
            activated = threading.Event()

            try:
                self.assertTrue(primary.acquire())
                self.assertFalse(secondary.acquire())

                primary.listen(activated.set)
                self.assertTrue(secondary.request_activate())
                self.assertTrue(activated.wait(timeout=2.0))
            finally:
                secondary.release()
                primary.release()

            # After primary releases, a fresh instance can acquire the same name again
            third = SingleInstance(unique_name)
            try:
                self.assertTrue(third.acquire())
            finally:
                third.release()


class TestStorageAtomicLogTrim(unittest.TestCase):
    """Tests for atomic history.log truncation and history record persistence."""

    def test_merge_session_to_history_truncates_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            session = log_dir / "session_2026-12-25_00-00-00.log"
            lines = [f"line-{i:03d}-" + ("x" * 20) for i in range(40)]
            session.write_text("\n".join(lines) + "\n", encoding="utf-8")

            with (
                mock.patch.object(storage, "LOG_DIR", log_dir),
                mock.patch.object(storage, "MAX_HISTORY_LOG_SIZE", 200),
                mock.patch.object(
                    storage, "_atomic_write_text", wraps=storage._atomic_write_text
                ) as spy_atomic,
            ):
                storage._merge_session_to_history(session)
                spy_atomic.assert_called_once()

            self.assertFalse(session.exists())
            history_file = log_dir / "history.log"
            self.assertTrue(history_file.is_file())
            kept = [ln for ln in history_file.read_text(encoding="utf-8").splitlines() if ln]
            # Kept second half and left no stray temp files
            self.assertGreater(len(kept), 0)
            self.assertLess(len(kept), len(lines))
            self.assertEqual(kept[-1], lines[-1])
            self.assertEqual([p.name for p in log_dir.iterdir()], ["history.log"])

    def test_add_and_mark_history_record_monotonic_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hist_file = Path(tmp) / "history.json"
            with mock.patch.object(storage, "HISTORY_FILE", hist_file):
                u1 = _stream("one.m3u8")
                u2 = _stream("two.m3u8")
                storage._add_history_record(u1, {"duration": "01:00"}, remark="r1")
                storage._add_history_record(u2, {"duration": "02:00"}, remark="r2")
                recs = storage._load_history()
                self.assertEqual([r["id"] for r in recs], [1, 2])

                storage._mark_history_record(u2, r"C:\rec\two.mp4")
                recs2 = storage._load_history()
                self.assertFalse(recs2[0]["recorded"])
                self.assertTrue(recs2[1]["recorded"])
                self.assertEqual(recs2[1]["output"], r"C:\rec\two.mp4")


class TestSSDPFastStop(unittest.TestCase):
    """Tests that SSDPAdvertiser.stop() closes the blocked socket for immediate exit."""

    def test_stop_unblocks_recvfrom_immediately(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.bind(("127.0.0.1", 0))
        sock.settimeout(5.0)

        adv = SSDPAdvertiser("uuid:test-fast-stop", _stream("desc.xml"), "127.0.0.1")
        with (
            mock.patch.object(adv, "_open_listen_socket", return_value=sock),
            mock.patch.object(adv, "_notify"),
        ):
            adv.start()
            # Allow loop thread to enter blocking sock.recvfrom(4096)
            time.sleep(0.05)
            t0 = time.monotonic()
            adv.stop()
            assert adv._thread is not None
            adv._thread.join(timeout=1.0)
            elapsed = time.monotonic() - t0

        self.assertFalse(adv._thread.is_alive())
        # Must wake far faster than the 5.0s socket timeout
        self.assertLess(elapsed, 0.8)


class TestCLIRecord(unittest.TestCase):
    """Tests for CLI _record() command unification and graceful Ctrl+C stop."""

    def test_record_reuses_build_record_cmd_and_gracefully_stops_on_ctrl_c(self) -> None:
        captured_cmd: list[str] = []
        stdin_buf = io.StringIO()
        wait_calls = 0

        class FakeProc:
            def __init__(self) -> None:
                self.stdin = stdin_buf
                self.terminated = False

            def wait(self, timeout=None) -> int:
                nonlocal wait_calls
                wait_calls += 1
                if wait_calls == 1:
                    raise KeyboardInterrupt()
                return 0

            def terminate(self) -> None:
                self.terminated = True

            def kill(self) -> None:
                pass

        def fake_popen(cmd, **_kwargs):
            captured_cmd.extend(cmd)
            return FakeProc()

        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "sub" / "live.mp4"
            with (
                mock.patch("screen_mirroring_capture.__main__._find_tool", return_value="ffmpeg"),
                mock.patch("screen_mirroring_capture.__main__.subprocess.Popen", side_effect=fake_popen),
            ):
                _record(_stream("chan/live.m3u8?token=abc"), str(out_file), "01:30")

            # Reused _build_record_cmd -> HLS reconnect + parsed duration seconds (90.0)
            self.assertIn("-reconnect", captured_cmd)
            self.assertIn("-t", captured_cmd)
            self.assertIn("90.0", captured_cmd)
            # Graceful stop wrote 'q\n' to stdin before closing it
            self.assertTrue(stdin_buf.closed)
            self.assertGreaterEqual(wait_calls, 2)

    def test_graceful_stop_ffmpeg_falls_back_to_terminate_and_kill(self) -> None:
        class StubbornProc:
            def __init__(self) -> None:
                self.stdin = io.StringIO()
                self.terminated = False
                self.killed = False

            def wait(self, timeout=None) -> int:
                if not self.killed:
                    raise subprocess.TimeoutExpired("ffmpeg", timeout or 0.05)
                return -9

            def terminate(self) -> None:
                self.terminated = True

            def kill(self) -> None:
                self.killed = True

        proc = StubbornProc()
        _graceful_stop_ffmpeg(proc, grace_timeout=0.02)
        self.assertTrue(proc.terminated)
        self.assertTrue(proc.killed)


class TestCrashFaulthandler(unittest.TestCase):
    """Tests for crash.log faulthandler enable/disable lifecycle."""

    def test_enable_and_disable_crash_faulthandler(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "logs"
            fh = _enable_crash_faulthandler(log_dir)
            self.assertIsNotNone(fh)
            assert fh is not None
            self.assertFalse(fh.closed)
            crash_file = log_dir / "crash.log"
            self.assertTrue(crash_file.is_file())

            _disable_crash_faulthandler(fh)
            self.assertTrue(fh.closed)
            # File handle is released so Windows allows unlinking cleanly
            crash_file.unlink()
            self.assertFalse(crash_file.exists())


if __name__ == "__main__":
    unittest.main()
