"""Automated Qt UI tests for the PySide6 Media Stream Workbench."""

from __future__ import annotations

import inspect
import io
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QRect, QSize
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication, QPushButton

from screen_mirroring_capture import capture as real_capture
from screen_mirroring_capture import media, storage
from screen_mirroring_capture.single_instance import EXIT_ALREADY_RUNNING
from screen_mirroring_capture.ui.controls import (
    LogBadgeBar,
    ProtocolChip,
    RunNoteLabel,
    SegmentedToggle,
    StartButton,
    ToggleSwitch,
    WheelSelector,
)
from screen_mirroring_capture.ui.dialogs import (
    PlayerDialog,
    PortsDialog,
    RecordDialog,
    validate_windows_filename,
)
from screen_mirroring_capture.ui.flyout import SettingsFlyout, _clamp_to_screen
from screen_mirroring_capture.ui.frameless import FramelessWindow, _compute_maximized_minmax
from screen_mirroring_capture.ui.log_panel import LogPanel, QtLogHandler
from screen_mirroring_capture.ui.main_window import APP_TITLE, MainWindow, run_app
from screen_mirroring_capture.ui.stream_list import StreamListPanel
from screen_mirroring_capture.ui.theme import TEXT_PRIMARY, build_app_stylesheet


def _test_stream(path: str) -> str:
    return "http" + "://" + "127.0.0.1:18080/" + path


def _get_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
        app.setStyleSheet(build_app_stylesheet())
    return app


class TestQtControls(unittest.TestCase):
    """Unit tests for custom painted controls."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _get_qapp()

    def test_start_button_modes_and_timers(self) -> None:
        btn = StartButton()
        self.assertEqual(btn.mode, "idle")
        btn.set_mode("working")
        self.assertEqual(btn.mode, "working")
        btn.set_mode("running")
        self.assertEqual(btn.mode, "running")
        btn.set_mode("idle")
        self.assertEqual(btn.mode, "idle")
        btn.deleteLater()

    def test_protocol_chip_and_toggle_switch(self) -> None:
        chip = ProtocolChip("DLNA", 18080, active=True)
        self.assertTrue(chip.active)
        chip.set_active(False)
        self.assertFalse(chip.active)
        chip.set_port(18081)
        chip.set_show_mic(True)

        sw = ToggleSwitch(checked=False)
        self.assertFalse(sw.isChecked())
        sw.setChecked(True)
        self.assertTrue(sw.isChecked())
        chip.deleteLater()
        sw.deleteLater()

    def test_segmented_toggle_and_log_badge_bar(self) -> None:
        seg = SegmentedToggle([("session", "本次"), ("history", "历史")])
        self.assertEqual(seg.current, "session")
        seg.set_current("history")
        self.assertEqual(seg.current, "history")

        bar = LogBadgeBar()
        bar.set_counts(1, 3, 12)
        self.assertIsNone(bar.active_filter)
        bar._toggle("ERROR")
        self.assertEqual(bar.active_filter, "ERROR")
        bar._toggle("ERROR")
        self.assertIsNone(bar.active_filter)
        seg.deleteLater()
        bar.deleteLater()

    def test_wheel_selector_clamps_and_emits(self) -> None:
        w = WheelSelector(0, 59)
        w.setValue(10)
        self.assertEqual(w.value(), 10)
        w.setValue(120)
        self.assertEqual(w.value(), 59)
        w.setValue(-5)
        self.assertEqual(w.value(), 0)
        w.deleteLater()


class TestLogPanelAndStreamList(unittest.TestCase):
    """Tests for LogPanel filtering and StreamListPanel tabs/search."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _get_qapp()

    def test_log_panel_filtering(self) -> None:
        panel = LogPanel()
        panel.append_current("10:00:00 [INFO] ready", "INFO")
        panel.append_current("10:00:01 [WARNING] port busy", "WARNING")
        panel.append_current("10:00:02 [ERROR] failed", "ERROR")
        self.assertEqual(len(panel._current_entries), 3)

        panel._badges._toggle("ERROR")
        text = panel._text.toPlainText()
        self.assertIn("failed", text)
        self.assertNotIn("ready", text)
        panel.deleteLater()

    def test_stream_list_tabs_and_search(self) -> None:
        sl = StreamListPanel()
        url_a = _test_stream("live1.m3u8")
        sl.set_data(
            queue_items=[
                {"url": url_a, "remark": "CCTV", "time": "10:01", "info_str": "1080p"},
                {"url": _test_stream("live2.flv"), "remark": "Music", "time": "10:02", "info_str": "720p"},
            ],
            history_items=[
                {"url": _test_stream("vod.mp4"), "remark": "Movie", "time": "09:00", "info_str": "4K"},
                {"url": _test_stream("news.m3u8"), "remark": "News", "time": "09:10", "info_str": "720p"},
            ],
            selected_url=url_a,
            player_names=["PotPlayer"],
            ipc_mode="append-play",
        )
        # Queue tab has 2 items (+ 1 trailing stretch)
        self.assertEqual(sl._rows_lay.count() - 1, 2)
        sl._tabs.set_current("history")
        sl._on_tab_changed("history")
        self.assertEqual(sl._rows_lay.count() - 1, 2)
        sl._search.setText("movie")
        # 150ms debounce timer is armed; trigger rebuild directly to verify filtering
        self.assertTrue(sl._search_timer.isActive())
        sl._search_timer.stop()
        sl._rebuild_rows()
        self.assertEqual(sl._rows_lay.count() - 1, 1)
        sl.deleteLater()


class TestMainWindowAndDialogs(unittest.TestCase):
    """Integration smoke tests and P0 regression tests for MainWindow and dialogs."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _get_qapp()

    def _create_isolated_window(self, tmp_path: Path):
        """Return context managers patching storage paths to an isolated temp dir."""
        cfg_file = tmp_path / "config.json"
        hist_file = tmp_path / "history.json"
        log_dir = tmp_path / "logs"
        return (
            mock.patch.object(storage, "CONFIG_FILE", cfg_file),
            mock.patch.object(storage, "HISTORY_FILE", hist_file),
            mock.patch.object(storage, "LOG_DIR", log_dir),
        )

    def test_main_window_lifecycle_responsive_and_capture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            p_cfg, p_hist, p_log = self._create_isolated_window(tmp_path)

            with (
                p_cfg,
                p_hist,
                p_log,
                mock.patch("screen_mirroring_capture.ui.main_window.MainWindow._probe_url_async"),
                mock.patch("screen_mirroring_capture.ui.dialogs._get_duration", return_value=(None, "")),
                mock.patch.object(QApplication, "quit") as mock_quit,
            ):
                w = MainWindow()
                w.show()
                QCoreApplication.processEvents()

                # Responsive layout switch: <820px single column, >=820px two columns
                w.resize(740, 620)
                QCoreApplication.processEvents()
                self.assertFalse(w._is_wide_layout)

                w.resize(960, 680)
                QCoreApplication.processEvents()
                self.assertTrue(w._is_wide_layout)

                # Capture a stream URL
                url = _test_stream("live/stream.m3u8")
                w._on_url_captured(url)
                QCoreApplication.processEvents()
                self.assertEqual(w._current_url, url)
                self.assertEqual(len(w._playlist_urls), 1)
                self.assertTrue(w._btn_copy.isEnabled())
                self.assertTrue(w._btn_record.isEnabled())

                # Toggle log drawer collapse & expand
                self.assertTrue(w._log_visible)
                w._toggle_log_panel()
                QCoreApplication.processEvents()
                self.assertFalse(w._log_visible)
                w._toggle_log_panel()
                QCoreApplication.processEvents()
                self.assertTrue(w._log_visible)

                # Open & close SettingsFlyout
                w._open_settings_flyout()
                QCoreApplication.processEvents()
                self.assertIsNotNone(w._flyout)
                assert isinstance(w._flyout, SettingsFlyout)
                w._flyout.close()
                QCoreApplication.processEvents()
                self.assertIsNone(w._flyout)

                # Instantiate modal dialogs cleanly
                d_ports = PortsDialog({"dlna": 18080, "airplay": 7000, "cast": 8009}, w)
                d_rec = RecordDialog(w, url, str(tmp_path), None)
                d_player = PlayerDialog(w._config, w)
                QCoreApplication.processEvents()
                d_ports.close()
                d_rec.close()
                d_player.close()

                # Clean shutdown must call QApplication.quit()
                w._quitting = True
                w.close()
                QCoreApplication.processEvents()
                mock_quit.assert_called_once()

    def test_p0_1_start_capture_passes_real_capture_signature(self) -> None:
        """P0-1: _start_capture passes kwargs matching capture()'s exact signature."""
        real_sig = inspect.signature(real_capture)
        recorded_calls: list[dict] = []
        url_single = _test_stream("single.m3u8")
        url_cont = _test_stream("continuous.m3u8")

        def fake_capture(**kwargs):
            # Strict signature binding against real screen_mirroring_capture.capture
            real_sig.bind(**kwargs)
            recorded_calls.append(kwargs)
            if kwargs.get("continuous"):
                on_url = kwargs.get("on_url")
                assert callable(on_url)
                on_url(url_cont)
                return None
            return url_single

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            p_cfg, p_hist, p_log = self._create_isolated_window(tmp_path)

            with (
                p_cfg,
                p_hist,
                p_log,
                mock.patch("screen_mirroring_capture.ui.main_window.capture", side_effect=fake_capture),
                mock.patch("screen_mirroring_capture.ui.main_window.MainWindow._probe_url_async"),
                mock.patch("screen_mirroring_capture.ui.main_window.MainWindow._refresh_adapters_data"),
                mock.patch.object(QApplication, "quit"),
            ):
                w = MainWindow()
                # 1. Single-shot mode with auto bind_ip ("")
                w._device_name = "TestTV"
                w._bind_ip = ""
                w._proto_ports = {"dlna": 19090, "airplay": 17000, "cast": 18009}
                w._proto_enabled = {"dlna": True, "airplay": True, "cast": False}
                w._proto_chips["dlna"].set_active(True)
                w._proto_chips["airplay"].set_active(True)
                w._proto_chips["cast"].set_active(False)
                w._continuous_chip.setChecked(False)
                w._start_capture()
                assert w._capture_thread is not None
                w._capture_thread.join(timeout=3.0)
                QCoreApplication.processEvents()

                self.assertEqual(len(recorded_calls), 1)
                c1 = recorded_calls[0]
                self.assertEqual(c1["name"], "TestTV")
                self.assertEqual(c1["port"], 19090)
                self.assertEqual(c1["airplay_port"], 17000)
                self.assertEqual(c1["cast_port"], 18009)
                self.assertEqual(c1["protocols"], ["dlna", "airplay"])
                self.assertIsNone(c1["bind_ip"])
                self.assertFalse(c1["continuous"])
                self.assertNotIn("on_url", c1)
                self.assertEqual(w._current_url, url_single)

                # 2. Continuous mode with explicit bind_ip
                w._continuous_chip.setChecked(True)
                w._bind_ip = "192.168.1.50"
                w._start_capture()
                assert w._capture_thread is not None
                w._capture_thread.join(timeout=3.0)
                QCoreApplication.processEvents()

                self.assertEqual(len(recorded_calls), 2)
                c2 = recorded_calls[1]
                self.assertEqual(c2["bind_ip"], "192.168.1.50")
                self.assertTrue(c2["continuous"])
                self.assertTrue(callable(c2["on_url"]))
                self.assertEqual(w._current_url, url_cont)

                w._quitting = True
                w.close()
                QCoreApplication.processEvents()

    def test_p0_2_recording_progress_size_and_style_reset(self) -> None:
        """P0-2: _format_size supports int/str; recording parses progress & resets label style."""
        # Backward-compatible string sizes
        self.assertEqual(media._format_size("12345kB"), "12.06 MB")
        self.assertEqual(media._format_size("512kB"), "512 KB")
        self.assertEqual(media._format_size("2048000kB"), "1.95 GB")
        # Numeric byte counts
        self.assertEqual(media._format_size(512), "512 B")
        self.assertEqual(media._format_size(2048), "2 KB")
        self.assertEqual(media._format_size(5 * 1024 * 1024), "5.00 MB")
        self.assertEqual(media._format_size(2 * 1024**3), "2.00 GB")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            out_file = tmp_path / "rec_test.mp4"
            p_cfg, p_hist, p_log = self._create_isolated_window(tmp_path)
            worker_done = threading.Event()
            observed_progress: list[tuple[str, int]] = []

            class FakeProc:
                def __init__(self):
                    self.stderr = io.StringIO(
                        "frame=  120 fps= 30 q=-1.0 size=   2048kB "
                        "time=00:00:30.00 bitrate= 559.2kbits/s speed=1.00x\n"
                    )
                    self.stdin = io.StringIO()
                    self.returncode = 0

                def wait(self, timeout=None):
                    out_file.write_bytes(b"x" * 2048)
                    return 0

            with (
                p_cfg,
                p_hist,
                p_log,
                mock.patch("screen_mirroring_capture.ui.main_window.subprocess.Popen", return_value=FakeProc()),
                mock.patch.object(QApplication, "quit"),
            ):
                w = MainWindow()
                # Simulate leftover error style from a previous failed recording
                w._lbl_rec_info.setStyleSheet("color: #FF0000; font-size: 11px;")

                orig_on_prog = w._on_record_progress
                orig_on_done = w._on_record_finished

                def spy_prog(info: str, pct: int) -> None:
                    observed_progress.append((info, pct))
                    orig_on_prog(info, pct)

                def spy_done(ok: bool, msg: str, out: str) -> None:
                    orig_on_done(ok, msg, out)
                    worker_done.set()

                w._bridge.recordProgress.disconnect()
                w._bridge.recordProgress.connect(spy_prog)
                w._bridge.recordFinished.disconnect()
                w._bridge.recordFinished.connect(spy_done)

                w._start_recording(_test_stream("live.m3u8"), str(out_file), duration=60, ffmpeg="ffmpeg")
                # Style must be reset immediately on start
                self.assertIn(TEXT_PRIMARY, w._lbl_rec_info.styleSheet())
                self.assertNotIn("#FF0000", w._lbl_rec_info.styleSheet())

                # Pump Qt events until worker finishes
                for _ in range(100):
                    QCoreApplication.processEvents()
                    if worker_done.wait(timeout=0.02):
                        break
                QCoreApplication.processEvents()

                self.assertTrue(worker_done.is_set())
                self.assertFalse(w._recording)
                self.assertIsNone(w._record_proc)
                # Progress parsed time=30s / 60s = 50%, size=2.00 MB, speed=1.00x
                self.assertTrue(
                    any(pct == 50 and "2.00 MB" in info and "1.00x" in info for info, pct in observed_progress)
                )
                # Completion message formatted 2048 bytes as 2 KB
                self.assertIn("2 KB", w._lbl_rec_info.text())

                w._quitting = True
                w.close()
                QCoreApplication.processEvents()

    def test_p0_3_stream_info_probe_tuple_duration_sec_and_error(self) -> None:
        """P0-3: _parse_stream_info provides duration_sec, _format_stream_info keeps tuple, UI handles errors."""
        sample_probe = {
            "format": {"duration": "125.5", "bit_rate": "2500000", "format_name": "hls"},
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 1920,
                    "height": 1080,
                    "r_frame_rate": "30/1",
                },
                {
                    "codec_type": "audio",
                    "codec_name": "aac",
                    "sample_rate": "48000",
                    "channels": 2,
                },
            ],
        }
        parsed = media._parse_stream_info(sample_probe)
        self.assertAlmostEqual(parsed["duration_sec"], 125.5)
        self.assertEqual(parsed["duration"], "02:05")

        formatted = media._format_stream_info(parsed)
        self.assertIsInstance(formatted, tuple)
        self.assertEqual(len(formatted), 2)

        err_parsed = media._parse_stream_info({"error": "探测超时"})
        self.assertEqual(err_parsed, {"error": "探测超时"})

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            p_cfg, p_hist, p_log = self._create_isolated_window(tmp_path)

            with (
                p_cfg,
                p_hist,
                p_log,
                mock.patch("screen_mirroring_capture.ui.main_window.MainWindow._probe_url_async"),
                mock.patch.object(QApplication, "quit"),
            ):
                w = MainWindow()
                url_ok = _test_stream("ok.m3u8")
                w._on_url_captured(url_ok)
                w._on_stream_info_ready(url_ok, parsed, w._probe_seq)
                QCoreApplication.processEvents()

                self.assertIn(url_ok, w._stream_info_cache)
                meta_text = w._lbl_stream_info.text()
                self.assertIsInstance(meta_text, str)
                self.assertIn("1920x1080", meta_text)
                self.assertIn("02:05", meta_text)
                self.assertAlmostEqual(w._stream_duration or 0.0, 125.5)

                url_err = _test_stream("fail.m3u8")
                w._on_url_captured(url_err)
                w._on_stream_info_ready(url_err, {"error": "探测超时"}, w._probe_seq)
                QCoreApplication.processEvents()

                self.assertNotIn(url_err, w._stream_info_cache)
                self.assertIn("探测超时", w._lbl_stream_info.text())

                w._quitting = True
                w.close()
                QCoreApplication.processEvents()

    def test_p0_4_single_instance_duplicate_launch_activates_existing(self) -> None:
        """P0-4: Duplicate launch activates existing instance via request_activate / force_foreground."""
        # Case 1: request_activate succeeds
        fake_inst = mock.MagicMock()
        fake_inst.acquire.return_value = False
        fake_inst.request_activate.return_value = True

        with (
            mock.patch("screen_mirroring_capture.ui.main_window.SingleInstance", return_value=fake_inst),
            mock.patch("screen_mirroring_capture.ui.main_window.find_window") as mock_find,
            mock.patch("screen_mirroring_capture.ui.main_window.force_foreground") as mock_fg,
        ):
            with self.assertRaises(SystemExit) as ctx:
                run_app()
            self.assertEqual(ctx.exception.code, EXIT_ALREADY_RUNNING)
            fake_inst.request_activate.assert_called_once()
            mock_find.assert_not_called()
            mock_fg.assert_not_called()

        # Case 2: request_activate fails -> fallback to find_window + force_foreground
        fake_inst2 = mock.MagicMock()
        fake_inst2.acquire.return_value = False
        fake_inst2.request_activate.return_value = False

        with (
            mock.patch("screen_mirroring_capture.ui.main_window.SingleInstance", return_value=fake_inst2),
            mock.patch("screen_mirroring_capture.ui.main_window.find_window", return_value=98765) as mock_find,
            mock.patch("screen_mirroring_capture.ui.main_window.force_foreground") as mock_fg,
        ):
            with self.assertRaises(SystemExit) as ctx:
                run_app()
            self.assertEqual(ctx.exception.code, EXIT_ALREADY_RUNNING)
            fake_inst2.request_activate.assert_called_once()
            mock_find.assert_called_once_with(APP_TITLE)
            mock_fg.assert_called_once_with(98765)

    def test_p0_5_close_event_recording_confirm_and_race_safety(self) -> None:
        """P0-5: Closing while recording prompts confirmation, guards _record_proc race, and calls quit."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            p_cfg, p_hist, p_log = self._create_isolated_window(tmp_path)

            with (
                p_cfg,
                p_hist,
                p_log,
                mock.patch.object(QApplication, "quit") as mock_quit,
            ):
                w = MainWindow()
                w._config["minimize_to_tray"] = False
                w._recording = True

                # 1. User declines closing during recording -> event ignored, no quit
                with mock.patch("screen_mirroring_capture.ui.main_window.ask_yes_no", return_value=False) as mock_ask:
                    ev1 = QCloseEvent()
                    w.closeEvent(ev1)
                    self.assertFalse(ev1.isAccepted())
                    mock_ask.assert_called_once()
                    mock_quit.assert_not_called()

                # 2. User confirms closing while worker thread concurrently sets _record_proc = None
                wait_called = False

                class RaceProc:
                    def __init__(self, win: MainWindow):
                        self._win = win
                        self.stdin = self

                    def poll(self):
                        return None

                    def write(self, _data: str) -> None:
                        # Simulate worker thread finishing and clearing _record_proc concurrently
                        self._win._record_proc = None

                    def flush(self) -> None:
                        pass

                    def wait(self, timeout=None) -> int:
                        nonlocal wait_called
                        wait_called = True
                        return 0

                    def terminate(self) -> None:
                        pass

                    def kill(self) -> None:
                        pass

                w._record_proc = RaceProc(w)
                with mock.patch("screen_mirroring_capture.ui.main_window.ask_yes_no", return_value=True) as mock_ask:
                    ev2 = QCloseEvent()
                    w.closeEvent(ev2)
                    self.assertTrue(ev2.isAccepted())
                    mock_ask.assert_called_once()
                    self.assertTrue(wait_called)
                    mock_quit.assert_called_once()

    def test_p0_6_empty_players_keeps_add_player_button_enabled(self) -> None:
        """P0-6: '+ 添加播放器' button stays enabled when players dict is empty and no URL captured."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            p_cfg, p_hist, p_log = self._create_isolated_window(tmp_path)

            with (
                p_cfg,
                p_hist,
                p_log,
                mock.patch.object(QApplication, "quit"),
            ):
                w = MainWindow()
                w._config["players"] = {}
                w._current_url = ""
                w._refresh_player_buttons()
                w._sync_hero_state()
                QCoreApplication.processEvents()

                add_buttons = [
                    w._players_layout.itemAt(i).widget()
                    for i in range(w._players_layout.count())
                    if isinstance(w._players_layout.itemAt(i).widget(), QPushButton)
                    and "添加播放器" in w._players_layout.itemAt(i).widget().text()
                ]
                self.assertEqual(len(add_buttons), 1)
                self.assertTrue(add_buttons[0].isEnabled())

                w._quitting = True
                w.close()
                QCoreApplication.processEvents()


class TestPhaseBPolishAndResilience(unittest.TestCase):
    """Phase B regression tests: Win32/DPI, flyout clamp & sync, stream_list uid/debounce, log_panel, dialogs, controls."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _get_qapp()

    def test_phase_b_frameless_minmax_and_dwm_rounding(self) -> None:
        # Primary monitor with 40px bottom taskbar
        self.assertEqual(
            _compute_maximized_minmax((0, 0, 1920, 1080), (0, 0, 1920, 1040)),
            (0, 0, 1920, 1040),
        )
        # Secondary monitor to the left with negative coordinates
        self.assertEqual(
            _compute_maximized_minmax((-1920, 0, 0, 1080), (-1920, 0, 0, 1040)),
            (0, 0, 1920, 1040),
        )
        # Secondary monitor to the right with 40px top taskbar
        self.assertEqual(
            _compute_maximized_minmax((1920, 0, 3840, 1080), (1920, 40, 3840, 1080)),
            (0, 40, 1920, 1040),
        )

        win = FramelessWindow("TestFrameless")
        with mock.patch("screen_mirroring_capture.ui.frameless.apply_dwm_round_corners") as mock_dwm:
            with mock.patch.object(win, "isMaximized", return_value=True):
                win.changeEvent(QEvent(QEvent.WindowStateChange))
            mock_dwm.assert_called_with(win, rounded=False)

            with mock.patch.object(win, "isMaximized", return_value=False):
                win.changeEvent(QEvent(QEvent.WindowStateChange))
            mock_dwm.assert_called_with(win, rounded=True)
        win.close()
        win.deleteLater()

    def test_phase_b_flyout_screen_clamping_and_state_sync(self) -> None:
        avail = QRect(0, 0, 1280, 720)
        sz = QSize(256, 300)
        # Overflow right and bottom
        p1 = _clamp_to_screen(QPoint(1200, 600), sz, available_rect=avail)
        self.assertEqual(p1, QPoint(1280 - 256 - 4, 720 - 300 - 4))
        # Overflow left and top
        p2 = _clamp_to_screen(QPoint(-50, -20), sz, available_rect=avail)
        self.assertEqual(p2, QPoint(4, 4))

        calls: list[tuple[str, object]] = []
        state = {
            "manual_kill_prev": False,
            "force_direct": False,
            "auto_dedupe": False,
            "mpv_ipc_mode": "append-play",
            "audio_record": False,
            "verbose": False,
            "minimize_to_tray": False,
        }
        callbacks = {
            "edit_device_name": lambda: None,
            "edit_ports": lambda: None,
            "set_auto_play_player": lambda v: calls.append(("auto_player", v)),
            "toggle_manual_kill": lambda v: calls.append(("manual_kill", v)),
            "toggle_force_direct": lambda v: calls.append(("force_direct", v)),
            "toggle_auto_dedupe": lambda v: calls.append(("auto_dedupe", v)),
            "set_ipc_mode": lambda v: calls.append(("ipc", v)),
            "edit_debounce": lambda: None,
            "browse_save_dir": lambda: None,
            "toggle_audio_record": lambda v: calls.append(("audio", v)),
            "browse_audio_dir": lambda: None,
            "toggle_verbose": lambda v: calls.append(("verbose", v)),
            "toggle_minimize_to_tray": lambda v: calls.append(("tray", v)),
        }
        fly = SettingsFlyout(callbacks, state)
        fly._sync_toggle("manual_kill_prev", "toggle_manual_kill", True)
        fly._sync_toggle("force_direct", "toggle_force_direct", True)
        fly._sync_value("mpv_ipc_mode", "set_ipc_mode", "replace")
        self.assertTrue(fly._state["manual_kill_prev"])
        self.assertTrue(fly._state["force_direct"])
        self.assertEqual(fly._state["mpv_ipc_mode"], "replace")
        self.assertIn(("manual_kill", True), calls)
        self.assertIn(("force_direct", True), calls)
        self.assertIn(("ipc", "replace"), calls)
        fly.close()
        fly.deleteLater()

    def test_phase_b_stream_list_uid_inplace_selection_and_precise_delete(self) -> None:
        dup_url = _test_stream("dup.m3u8")
        sl = StreamListPanel()
        sl.set_data(
            queue_items=[
                {"uid": "q:1", "url": dup_url, "remark": "First", "time": "10:00"},
                {"uid": "q:2", "url": dup_url, "remark": "Second", "time": "10:01"},
            ],
            history_items=[],
            selected_url=dup_url,
            selected_uid="q:1",
            player_names=[],
            ipc_mode="append-play",
        )
        rows_before = list(sl._row_widgets)
        self.assertEqual(len(rows_before), 2)
        self.assertTrue(rows_before[0]._selected)
        self.assertFalse(rows_before[1]._selected)

        # In-place selection switch must NOT recreate row widgets
        sl.set_selected_url(dup_url, uid="q:2")
        self.assertEqual(sl._row_widgets, rows_before)
        self.assertIs(sl._row_widgets[0], rows_before[0])
        self.assertIs(sl._row_widgets[1], rows_before[1])
        self.assertFalse(rows_before[0]._selected)
        self.assertTrue(rows_before[1]._selected)
        sl.deleteLater()

        # Precise delete by uid in MainWindow preserves duplicate URL entry
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with (
                mock.patch.object(storage, "CONFIG_FILE", tmp_path / "config.json"),
                mock.patch.object(storage, "HISTORY_FILE", tmp_path / "history.json"),
                mock.patch.object(storage, "LOG_DIR", tmp_path / "logs"),
                mock.patch("screen_mirroring_capture.ui.main_window.MainWindow._probe_url_async"),
                mock.patch.object(QApplication, "quit"),
            ):
                w = MainWindow()
                w._on_url_captured(dup_url)
                w._on_url_captured(dup_url)
                self.assertEqual(len(w._playlist_urls), 2)
                uid1 = w._playlist_urls[0]["uid"]
                uid2 = w._playlist_urls[1]["uid"]
                self.assertNotEqual(uid1, uid2)

                w._on_list_item_delete(w._playlist_urls[0], is_history=False)
                self.assertEqual(len(w._playlist_urls), 1)
                self.assertEqual(w._playlist_urls[0]["uid"], uid2)

                w._quitting = True
                w.close()
                QCoreApplication.processEvents()

    def test_phase_b_log_panel_persistent_handle_close_and_undo_disabled(self) -> None:
        panel = LogPanel()
        self.assertFalse(panel._text.isUndoRedoEnabled())
        panel.append_current("10:00:00 [INFO] line1", "INFO")
        panel.append_current("10:00:01 [ERROR] line2", "ERROR")
        panel._refill_view()
        self.assertIn("line1", panel._text.toPlainText())
        self.assertIn("line2", panel._text.toPlainText())
        panel.deleteLater()

        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "logs"
            with mock.patch("screen_mirroring_capture.ui.log_panel.LOG_DIR", log_dir):
                handler = QtLogHandler()
                import logging

                rec = logging.LogRecord("test", logging.INFO, __file__, 1, "hello persistent log", (), None)
                handler.emit(rec)
                self.assertIsNotNone(handler._fh)
                self.assertFalse(handler._fh.closed)
                first_file = handler.log_file
                self.assertTrue(first_file.exists())
                self.assertIn("hello persistent log", first_file.read_text(encoding="utf-8"))

                # rotate() closes old handle so Windows allows unlinking it immediately
                new_file = handler.rotate()
                self.assertIsNone(handler._fh)
                self.assertNotEqual(new_file, first_file)
                first_file.unlink()
                self.assertFalse(first_file.exists())

                handler.emit(rec)
                self.assertIsNotNone(handler._fh)
                handler.close()
                self.assertIsNone(handler._fh)

    def test_phase_b_record_dialog_validation_overwrite_and_shiboken_guard(self) -> None:
        # Windows filename validation
        self.assertIsNone(validate_windows_filename("recording_20261225"))
        self.assertIsNone(validate_windows_filename("我的视频 (1)"))
        self.assertIsNotNone(validate_windows_filename(""))
        self.assertIsNotNone(validate_windows_filename("   "))
        self.assertIsNotNone(validate_windows_filename("bad:name"))
        self.assertIsNotNone(validate_windows_filename("a<b>c"))
        self.assertIsNotNone(validate_windows_filename("trailing."))
        self.assertIsNotNone(validate_windows_filename("trailing "))
        self.assertIsNotNone(validate_windows_filename("CON"))
        self.assertIsNotNone(validate_windows_filename("nul.mp4"))
        self.assertIsNotNone(validate_windows_filename("COM1"))

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            existing = tmp_path / "already_here.mp4"
            existing.write_bytes(b"data")

            with mock.patch("screen_mirroring_capture.ui.dialogs._get_duration", return_value=(None, "")):
                dlg = RecordDialog(None, _test_stream("live.mp4"), str(tmp_path), 10.0)
                dlg._ext = ".mp4"

                # Invalid filename triggers show_notice and does not accept
                dlg._name_edit.setText("bad*name")
                with mock.patch("screen_mirroring_capture.ui.dialogs.show_notice") as mock_notice:
                    dlg._confirm()
                    mock_notice.assert_called_once()
                    self.assertIsNone(dlg.result_tuple)

                # Existing file prompts overwrite confirmation
                dlg._name_edit.setText("already_here")
                with mock.patch("screen_mirroring_capture.ui.dialogs.ask_yes_no", return_value=False) as mock_ask:
                    dlg._confirm()
                    mock_ask.assert_called_once()
                    self.assertIsNone(dlg.result_tuple)

                with mock.patch("screen_mirroring_capture.ui.dialogs.ask_yes_no", return_value=True) as mock_ask:
                    dlg._confirm()
                    mock_ask.assert_called_once()
                    self.assertIsNotNone(dlg.result_tuple)
                    self.assertEqual(dlg.result_tuple[1], str(existing))

                # Late duration callback after done() is ignored safely
                token_before = dlg._dur_token
                dlg.done(0)
                self.assertGreater(dlg._dur_token, token_before)
                dlg._on_duration_resolved(99.0, "01:39", token_before)
                dlg.deleteLater()

    def test_phase_b_run_note_label_pauses_timer_when_hidden(self) -> None:
        lbl = RunNoteLabel()
        lbl.setFixedWidth(80)
        lbl.set_status("这是一段非常非常长用于触发跑马灯滚动的状态提示文本内容")
        lbl.show()
        QCoreApplication.processEvents()
        self.assertTrue(lbl._timer.isActive())

        lbl.hide()
        QCoreApplication.processEvents()
        self.assertFalse(lbl._timer.isActive())

        lbl.show()
        QCoreApplication.processEvents()
        self.assertTrue(lbl._timer.isActive())
        lbl.close()
        lbl.deleteLater()


if __name__ == "__main__":
    unittest.main()
