"""Phase D backend resilience tests: single_instance, storage atomic trim, SSDP fast stop, CLI --record, faulthandler."""

from __future__ import annotations

import faulthandler
import io
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import screen_mirroring_capture as smc
from screen_mirroring_capture import media, storage
from screen_mirroring_capture.__main__ import _graceful_stop_ffmpeg, _record
from screen_mirroring_capture.single_instance import SingleInstance
from screen_mirroring_capture.ssdp import SSDPAdvertiser
from screen_mirroring_capture.ui.main_window import (
    _disable_crash_faulthandler,
    _enable_crash_faulthandler,
    _install_exception_hooks,
    _uninstall_exception_hooks,
    suspend_crash_faulthandler,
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

    def test_mark_history_record_appends_new_entry_when_rerecording(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hist_file = Path(tmp) / "history.json"
            with mock.patch.object(storage, "HISTORY_FILE", hist_file):
                u1 = _stream("repeat.m3u8")
                storage._add_history_record(u1, {"duration": "02:04", "resolution": "720x1280"}, remark="1111")
                storage._mark_history_record(u1, r"C:\rec\first.mp4")
                storage._mark_history_record(u1, r"C:\rec\second.mp4")

                recs = storage._load_history()
                self.assertEqual(len(recs), 2)
                self.assertTrue(recs[0]["recorded"])
                self.assertTrue(recs[1]["recorded"])
                self.assertEqual(recs[0]["output"], r"C:\rec\first.mp4")
                self.assertEqual(recs[1]["output"], r"C:\rec\second.mp4")
                self.assertEqual(recs[1]["remark"], "1111")
                self.assertEqual(recs[1]["resolution"], "720x1280")
                self.assertEqual(recs[1]["duration"], "02:04")
                self.assertEqual([r["id"] for r in recs], [1, 2])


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

    def test_crash_log_rotates_over_limit_and_stale_cleanup_prunes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            crash_file = log_dir / "crash.log"
            crash_file.write_text("X" * 256, encoding="utf-8")

            with mock.patch.object(storage, "MAX_CRASH_LOG_SIZE", 128):
                fh = _enable_crash_faulthandler(log_dir)
                try:
                    rotated = list(log_dir.glob("crash.*.log"))
                    self.assertEqual(len(rotated), 1)
                    self.assertEqual(rotated[0].read_text(encoding="utf-8"), "X" * 256)
                    self.assertEqual(crash_file.stat().st_size, 0)
                finally:
                    _disable_crash_faulthandler(fh)

            # Seed an old rotated crash log and an old crash.log to test _cleanup_stale_files
            old_rotated = log_dir / "crash.20200101-000000.log"
            old_rotated.write_text("old", encoding="utf-8")
            old_ts = time.time() - 10 * 86400
            os.utime(crash_file, (old_ts, old_ts))

            with mock.patch.object(storage, "LOG_DIR", log_dir):
                storage._cleanup_stale_files(days=3)

            self.assertFalse(old_rotated.exists())
            self.assertFalse(crash_file.exists())
            # Fresh rotated file from today is preserved
            self.assertEqual(len(list(log_dir.glob("crash.*.log"))), 1)

    def test_suspend_crash_faulthandler_nesting_and_exception_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "logs"
            fh = _enable_crash_faulthandler(log_dir)
            self.assertIsNotNone(fh)
            try:
                with (
                    mock.patch.object(faulthandler, "disable", wraps=faulthandler.disable) as spy_disable,
                    mock.patch.object(faulthandler, "enable", wraps=faulthandler.enable) as spy_enable,
                ):
                    with self.assertRaises(RuntimeError):
                        with suspend_crash_faulthandler():
                            self.assertEqual(spy_disable.call_count, 1)
                            self.assertEqual(spy_enable.call_count, 0)
                            with suspend_crash_faulthandler():
                                self.assertEqual(spy_disable.call_count, 1)
                            # Inner exit must not re-enable yet
                            self.assertEqual(spy_enable.call_count, 0)
                            raise RuntimeError("dialog boom")

                    # Outermost exit must re-enable even after exception
                    self.assertEqual(spy_enable.call_count, 1)
                    spy_enable.assert_called_with(file=fh, all_threads=True)
                    self.assertEqual(storage._CRASH_SUSPEND_DEPTH, 0)
            finally:
                _disable_crash_faulthandler(fh)

    def test_exception_hooks_write_to_crash_log_and_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "logs"
            fh = _enable_crash_faulthandler(log_dir)
            orig_sys = sys.excepthook
            orig_thread = threading.excepthook
            forwarded_sys: list[str] = []
            forwarded_thread: list[str] = []

            def fake_prev_sys(exc_type, exc_value, exc_tb) -> None:
                forwarded_sys.append(str(exc_value))

            def fake_prev_thread(args) -> None:
                forwarded_thread.append(str(args.exc_value))

            try:
                sys.excepthook = fake_prev_sys
                threading.excepthook = fake_prev_thread
                _install_exception_hooks()

                try:
                    raise ValueError("boom-main")
                except ValueError:
                    exc_type, exc_value, exc_tb = sys.exc_info()
                    sys.excepthook(exc_type, exc_value, exc_tb)

                try:
                    raise KeyError("boom-worker")
                except KeyError:
                    exc_type, exc_value, exc_tb = sys.exc_info()
                    threading.excepthook(
                        SimpleNamespace(
                            exc_type=exc_type,
                            exc_value=exc_value,
                            exc_traceback=exc_tb,
                            thread=SimpleNamespace(name="Worker-1"),
                        )
                    )

                _uninstall_exception_hooks()
                self.assertIs(sys.excepthook, fake_prev_sys)
                self.assertIs(threading.excepthook, fake_prev_thread)
                self.assertEqual(forwarded_sys, ["boom-main"])
                self.assertEqual(forwarded_thread, ["'boom-worker'"])
            finally:
                _uninstall_exception_hooks()
                sys.excepthook = orig_sys
                threading.excepthook = orig_thread
                _disable_crash_faulthandler(fh)

            content = (log_dir / "crash.log").read_text(encoding="utf-8")
            self.assertIn("Uncaught exception", content)
            self.assertIn("boom-main", content)
            self.assertIn("Uncaught thread exception (Worker-1)", content)
            self.assertIn("boom-worker", content)


class TestConfigResilience(unittest.TestCase):
    """Tests for corrupt config backup and explicit empty players preservation."""

    def test_load_config_backs_up_corrupt_json_before_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.json"
            raw_corrupt = "{broken json!!!"
            cfg_file.write_text(raw_corrupt, encoding="utf-8")

            with mock.patch.object(storage, "CONFIG_FILE", cfg_file):
                cfg = storage._load_config()

            backups = list(Path(tmp).glob("config.json.corrupt.*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(encoding="utf-8"), raw_corrupt)
            self.assertIsInstance(cfg.get("players"), dict)
            self.assertGreater(len(cfg["players"]), 0)

    def test_load_config_preserves_explicit_empty_players_vs_missing_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.json"

            # Explicit empty players dict -> preserve {}
            cfg_file.write_text(json.dumps({"players": {}, "save_dir": "/tmp/v"}), encoding="utf-8")
            with mock.patch.object(storage, "CONFIG_FILE", cfg_file):
                cfg_empty = storage._load_config()
            self.assertEqual(cfg_empty["players"], {})
            self.assertEqual(cfg_empty["save_dir"], "/tmp/v")

            # Missing players key -> seed defaults
            cfg_file.write_text(json.dumps({"save_dir": "/tmp/v"}), encoding="utf-8")
            with mock.patch.object(storage, "CONFIG_FILE", cfg_file):
                cfg_missing = storage._load_config()
            self.assertIsInstance(cfg_missing["players"], dict)
            self.assertGreater(len(cfg_missing["players"]), 0)


class TestStage14To16Resilience(unittest.TestCase):
    """Tests for capture on_started, lazy Tk decoupling, chunked tail logs, and media debug logging."""

    def test_capture_on_started_fires_only_on_bind_success(self) -> None:
        started_events: list[tuple[str, list[str]]] = []
        stop_ev = threading.Event()

        def on_started(ip: str, protos: list[str]) -> None:
            started_events.append((ip, protos))
            stop_ev.set()

        # Pick an ephemeral free TCP port for DLNA
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            free_port = s.getsockname()[1]

        with mock.patch.object(smc, "SSDPAdvertiser") as mock_ssdp:
            mock_ssdp.return_value.error = None
            smc.capture(
                name="UnitTestTV",
                port=free_port,
                protocols=["dlna"],
                bind_ip="127.0.0.1",
                stop_event=stop_ev,
                on_started=on_started,
            )

        self.assertEqual(started_events, [("127.0.0.1", ["dlna"])])

        # When all protocols fail to bind, RuntimeError is raised and on_started must NOT be called
        failed_events: list[tuple[str, list[str]]] = []
        with mock.patch.object(smc, "ReceiverHTTPServer", side_effect=OSError(10048, "in use")):
            with self.assertRaises(RuntimeError):
                smc.capture(
                    name="UnitTestTV",
                    port=free_port,
                    protocols=["dlna"],
                    bind_ip="127.0.0.1",
                    stop_event=threading.Event(),
                    on_started=lambda ip, p: failed_events.append((ip, p)),
                )
        self.assertEqual(failed_events, [])

    def test_gui_default_import_does_not_load_tkinter(self) -> None:
        code = (
            "import sys\n"
            "import screen_mirroring_capture.gui as g\n"
            "assert callable(g.run)\n"
            "assert g.main is g.run\n"
            "assert callable(g._parse_port)\n"
            "forbidden = ('tkinter', 'screen_mirroring_capture.gui_tk', "
            "'screen_mirroring_capture.dialogs', 'screen_mirroring_capture.widgets')\n"
            "loaded = [m for m in forbidden if m in sys.modules]\n"
            "assert not loaded, f'unexpected legacy modules loaded: {loaded}'\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

    def test_legacy_tkinter_stack_retired_and_gui_routes_to_pyside6(self) -> None:
        import ast

        import screen_mirroring_capture
        import screen_mirroring_capture.gui as gui_mod
        from screen_mirroring_capture.ui import main_window as mw_mod

        pkg_dir = Path(screen_mirroring_capture.__file__).resolve().parent
        # Top-level legacy Tk files must be removed
        for legacy in ("gui_tk.py", "dialogs.py", "widgets.py"):
            self.assertFalse((pkg_dir / legacy).exists(), f"legacy Tk file still exists: {legacy}")

        # PySide6 ui/dialogs.py and ui/widgets/ must remain intact
        self.assertTrue((pkg_dir / "ui" / "dialogs.py").is_file())
        self.assertTrue((pkg_dir / "ui" / "widgets" / "__init__.py").is_file())

        # Zero executable tkinter imports and zero SMC_FORCE_TK references across package
        for py_file in pkg_dir.rglob("*.py"):
            src = py_file.read_text(encoding="utf-8")
            self.assertNotIn("SMC_FORCE_TK", src, f"SMC_FORCE_TK residue found in {py_file}")
            tree = ast.parse(src, filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(
                            alias.name == "tkinter" or alias.name.startswith("tkinter."),
                            f"tkinter import found at {py_file}:{node.lineno}",
                        )
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    self.assertFalse(
                        mod == "tkinter" or mod.startswith("tkinter."),
                        f"tkinter from-import found at {py_file}:{node.lineno}",
                    )

        # gui.main / gui.run directly invoke ui.main_window.main
        self.assertIs(gui_mod.main, gui_mod.run)
        self.assertIs(mw_mod.main, mw_mod.run_app)
        with mock.patch.object(mw_mod, "main") as mock_main:
            gui_mod.main()
            mock_main.assert_called_once_with()

    def test_load_recent_logs_chunked_tail_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            history_file = log_dir / "history.log"

            # Empty file
            history_file.write_bytes(b"")
            with mock.patch.object(storage, "LOG_DIR", log_dir):
                self.assertEqual(storage._load_recent_logs(10, _chunk_size=64), [])

            # Multi-chunk UTF-8 file with Chinese text and CRLF line endings
            all_lines = [f"2026-12-26 日志行-{i:04d} 中文内容验证" for i in range(400)]
            history_file.write_bytes(("\r\n".join(all_lines) + "\r\n").encode("utf-8"))

            with mock.patch.object(storage, "LOG_DIR", log_dir):
                tail10 = storage._load_recent_logs(10, _chunk_size=128)
                self.assertEqual(tail10, all_lines[-10:])
                # Requesting more lines than exist returns all lines cleanly
                all_read = storage._load_recent_logs(500, _chunk_size=256)
                self.assertEqual(all_read, all_lines)

    def test_media_probe_logs_debug_on_exception(self) -> None:
        with (
            mock.patch.object(media, "_find_tool", return_value="ffprobe"),
            mock.patch.object(media.subprocess, "run", side_effect=RuntimeError("probe crash")),
            self.assertLogs(media.log, level=logging.DEBUG) as cm,
        ):
            self.assertEqual(media._get_duration(_stream("a.m3u8")), (None, "未知"))
            self.assertEqual(media._get_stream_info(_stream("a.m3u8")), {})
        joined = "\n".join(cm.output)
        self.assertIn("_get_duration failed", joined)
        self.assertIn("_get_stream_info failed", joined)


class TestVersionFileGenerator(unittest.TestCase):
    """Tests for scripts/generate_version_file.py single-source-of-truth version sync."""

    def test_generate_and_check_version_file_from_pyproject(self) -> None:
        import ast
        import importlib.util

        repo_root = Path(__file__).resolve().parent.parent
        script_path = repo_root / "scripts" / "generate_version_file.py"
        spec = importlib.util.spec_from_file_location("generate_version_file", script_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # 1) Parsing & rendering against a temp pyproject.toml
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            pyproj = tmp_dir / "pyproject.toml"
            out_ver = tmp_dir / "version.txt"
            pyproj.write_text(
                '[project]\nname = "demo"\nversion = "2.3.4-rc1"\n',
                encoding="utf-8",
            )
            self.assertEqual(mod.read_pyproject_version(pyproj), "2.3.4-rc1")
            self.assertEqual(mod.parse_version_tuple("2.3.4-rc1"), (2, 3, 4, 0))

            ver, ok = mod.generate_version_file(pyproj, out_ver)
            self.assertEqual(ver, "2.3.4-rc1")
            self.assertTrue(ok)
            rendered = out_ver.read_text(encoding="utf-8")
            # Must be valid Python syntax for PyInstaller VSVersionInfo evaluation
            ast.parse(rendered)
            self.assertIn("filevers=(2,3,4,0)", rendered)
            self.assertIn("StringStruct(u'FileVersion', u'2.3.4-rc1')", rendered)
            self.assertIn("StringStruct(u'ProductVersion', u'2.3.4-rc1')", rendered)

            # --check passes when up to date and fails when stale
            self.assertEqual(mod.main(["--pyproject", str(pyproj), "--output", str(out_ver), "--check"]), 0)
            out_ver.write_text("stale", encoding="utf-8")
            self.assertEqual(mod.main(["--pyproject", str(pyproj), "--output", str(out_ver), "--check"]), 1)

        # 2) Repository's own version.txt must stay in sync with pyproject.toml (1.8.0)
        repo_ver, synced = mod.generate_version_file(check_only=True)
        self.assertEqual(repo_ver, "2.0.0")
        self.assertTrue(synced)


class TestDebouncedStorage(unittest.TestCase):
    """Tests for ConfigStore and HistoryStore in-memory caching, 300ms debounce coalescing, and flush()."""

    def test_config_store_coalesces_burst_writes_and_flushes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.json"
            store = storage.ConfigStore(lambda: cfg_file, debounce_sec=0.25)
            with mock.patch.object(storage, "_atomic_write_text", wraps=storage._atomic_write_text) as spy_write:
                for i in range(20):
                    store.save({"players": {}, "seq": i})
                # Burst writes coalesced in memory; zero disk writes before debounce/flush
                self.assertEqual(spy_write.call_count, 0)
                self.assertEqual(store.load()["seq"], 19)

                # Explicit flush persists latest state in a single atomic write
                store.flush()
                self.assertEqual(spy_write.call_count, 1)
                on_disk = json.loads(cfg_file.read_text(encoding="utf-8"))
                self.assertEqual(on_disk["seq"], 19)
                self.assertEqual(on_disk["players"], {})

            # Automatic timer flush works after debounce window
            fast_store = storage.ConfigStore(lambda: cfg_file, debounce_sec=0.05)
            fast_store.save({"players": {}, "seq": 99})
            time.sleep(0.15)
            self.assertEqual(json.loads(cfg_file.read_text(encoding="utf-8"))["seq"], 99)

    def test_history_store_coalesces_burst_writes_and_flushes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hist_file = Path(tmp) / "history.json"
            store = storage.HistoryStore(lambda: hist_file, debounce_sec=0.25)
            with mock.patch.object(storage, "_atomic_write_text", wraps=storage._atomic_write_text) as spy_write:
                for i in range(15):
                    store.save([{"id": i + 1, "url": _stream(f"v{i}.m3u8")}])
                self.assertEqual(spy_write.call_count, 0)
                self.assertEqual(store.load()[0]["id"], 15)

                store.flush()
                self.assertEqual(spy_write.call_count, 1)
                on_disk = json.loads(hist_file.read_text(encoding="utf-8"))["records"]
                self.assertEqual(len(on_disk), 1)
                self.assertEqual(on_disk[0]["id"], 15)


if __name__ == "__main__":
    unittest.main()
