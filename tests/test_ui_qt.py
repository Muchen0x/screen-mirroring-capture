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

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, QRect, QSize, Qt
from PySide6.QtGui import QCloseEvent, QMouseEvent, QWheelEvent
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QWidget

from screen_mirroring_capture import capture as real_capture
from screen_mirroring_capture import media, storage
from screen_mirroring_capture.single_instance import EXIT_ALREADY_RUNNING
from screen_mirroring_capture.ui.controls import (
    LogBadgeBar,
    ProtocolChip,
    SegmentedToggle,
    StartButton,
    ToggleSwitch,
    WheelSelector,
)
from screen_mirroring_capture.ui.dialogs import (
    PortsDialog,
    RecordDialog,
    _PlayerEditDialog,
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

    def test_wheel_selector_fast_drag_normalizes_offset(self) -> None:
        w = WheelSelector(0, 59)
        w.setValue(10)
        press = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            QPointF(30.0, 75.0),
            QPointF(30.0, 75.0),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        w.mousePressEvent(press)
        # Fast drag upward by 10.3 items (309 px)
        move = QMouseEvent(
            QEvent.Type.MouseMove,
            QPointF(30.0, 75.0 - 10.3 * WheelSelector.ITEM_H),
            QPointF(30.0, 75.0 - 10.3 * WheelSelector.ITEM_H),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        w.mouseMoveEvent(move)
        self.assertEqual(w.value(), 20)
        self.assertGreaterEqual(w._offset, -0.5)
        self.assertLess(w._offset, 0.5)
        rel = QMouseEvent(
            QEvent.Type.MouseButtonRelease,
            QPointF(30.0, 75.0 - 10.3 * WheelSelector.ITEM_H),
            QPointF(30.0, 75.0 - 10.3 * WheelSelector.ITEM_H),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        w.mouseReleaseEvent(rel)
        self.assertEqual(w._offset, 0.0)
        w.deleteLater()

    def test_wheel_selector_scroll_exits_inline_edit(self) -> None:
        w = WheelSelector(0, 59)
        w.setValue(5)
        dbl = QMouseEvent(
            QEvent.Type.MouseButtonDblClick,
            QPointF(30.0, 75.0),
            QPointF(30.0, 75.0),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        w.mouseDoubleClickEvent(dbl)
        self.assertIsNotNone(w._edit)
        w._edit.setText("12")
        wheel = QWheelEvent(
            QPointF(30.0, 75.0),
            QPointF(30.0, 75.0),
            QPoint(0, 0),
            QPoint(0, -120),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        QCoreApplication.sendEvent(w._edit, wheel)
        self.assertIsNone(w._edit)
        self.assertEqual(w.value(), 13)
        w.deleteLater()

    def test_flyout_shows_concrete_default_save_dir(self) -> None:
        from screen_mirroring_capture.storage import default_videos_dir

        fly = SettingsFlyout({}, {"save_dir": ""})
        texts = [lbl.text() for lbl in fly.findChildren(QLabel)]
        self.assertNotIn("默认", texts)
        expected_dir = default_videos_dir()
        self.assertTrue(any(t.endswith(expected_dir[-6:]) for t in texts))
        tooltips = [child.toolTip() for child in fly.findChildren(QWidget) if child.toolTip()]
        self.assertTrue(any(expected_dir in tip for tip in tooltips))
        fly.deleteLater()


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
        # Queue tab has 2 items in virtualized model
        self.assertEqual(sl.visible_count(), 2)
        self.assertEqual(sl._model.rowCount(), 2)
        self.assertEqual(sl._stack.currentIndex(), 1)
        sl._tabs.set_current("history")
        sl._on_tab_changed("history")
        self.assertEqual(sl.visible_count(), 2)
        sl._search.setText("movie")
        # 150ms debounce timer is armed; trigger rebuild directly to verify filtering
        self.assertTrue(sl._search_timer.isActive())
        sl._search_timer.stop()
        sl._rebuild_rows()
        self.assertEqual(sl.visible_count(), 1)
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

                # Default: queue is shown in bottom slot, log UI is hidden
                self.assertTrue(w._bottom_visible)
                self.assertEqual(w._bottom_panel_kind, "queue")
                self.assertFalse(w.is_queue_window_visible)
                self.assertFalse(w._log_visible)
                self.assertFalse(w._btn_log_toggle.isVisible())
                w._toggle_queue_window()
                QCoreApplication.processEvents()
                self.assertFalse(w._bottom_visible)
                w._toggle_queue_window()
                QCoreApplication.processEvents()
                self.assertTrue(w._bottom_visible)

                # Capture a stream URL
                url = _test_stream("live/stream.m3u8")
                w._on_url_captured(url)
                QCoreApplication.processEvents()
                self.assertEqual(w._current_url, url)
                self.assertEqual(len(w._playlist_urls), 1)
                self.assertTrue(w._btn_copy.isEnabled())
                self.assertTrue(w._lbl_stream_info.record_button.isEnabled())

                # Enable log UI switch & toggle log popup closed/open
                w._set_log_panel_visible(True)
                QCoreApplication.processEvents()
                self.assertTrue(w._btn_log_toggle.isVisible())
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

                # Titlebar no longer has standalone player manager button
                self.assertFalse(hasattr(w, "_btn_players"))

                # Instantiate modal dialogs cleanly
                d_ports = PortsDialog({"dlna": 18080, "airplay": 7000, "cast": 8009}, w)
                d_rec = RecordDialog(w, url, str(tmp_path), None)
                d_player_edit = _PlayerEditDialog("编辑播放器", parent=w)
                QCoreApplication.processEvents()
                d_ports.close()
                d_rec.close()
                d_player_edit.close()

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
            cont_arg = kwargs.get("continuous")
            is_cont = bool(cont_arg()) if callable(cont_arg) else bool(cont_arg)
            on_url = kwargs.get("on_url")
            assert callable(on_url)
            on_url(url_cont if is_cont else url_single)
            return url_cont if is_cont else url_single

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
                w._set_continuous(False)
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
                self.assertTrue(callable(c1["continuous"]))
                self.assertFalse(c1["continuous"]())
                self.assertTrue(callable(c1["on_url"]))
                self.assertEqual(w._current_url, url_single)

                # 2. Continuous mode with explicit bind_ip
                w._set_continuous(True)
                w._bind_ip = "192.168.1.50"
                w._start_capture()
                assert w._capture_thread is not None
                w._capture_thread.join(timeout=3.0)
                QCoreApplication.processEvents()

                self.assertEqual(len(recorded_calls), 2)
                c2 = recorded_calls[1]
                self.assertEqual(c2["bind_ip"], "192.168.1.50")
                self.assertTrue(callable(c2["continuous"]))
                self.assertTrue(c2["continuous"]())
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
                # Progress uses dot separator, shows total duration (without elapsed time), size/total, and no raw ffmpeg 'x' multiplier
                self.assertTrue(
                    any(
                        pct == 50
                        and "录制中 · " in info
                        and " | " not in info
                        and "00:30" not in info
                        and "01:00" in info
                        and "2.00 MB / 4.00 MB" in info
                        and "1.00x" not in info
                        for info, pct in observed_progress
                    )
                )
                self.assertTrue(w._lbl_rec_info.wordWrap())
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

    def test_player_bar_drag_reorder_right_click_edit_delete_and_add_icon(self) -> None:
        """Player bar supports trailing '+' icon, long-press drag reorder, and inline edit/delete."""
        from PySide6.QtCore import QPointF

        from screen_mirroring_capture.ui.controls import AddPlayerButton, PlayerIconButton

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
                w._config["players"] = {
                    "MPV": {"path": "C:/mpv.exe", "protocol": "auto", "manual_protocol": "auto"},
                    "PotPlayer": {"path": "C:/pot.exe", "protocol": "auto", "manual_protocol": "auto"},
                    "VLC": {"path": "C:/vlc.exe", "protocol": "auto", "manual_protocol": "auto"},
                }
                w._config["auto_play"] = True
                w._config["auto_play_player"] = "MPV"
                w._current_url = ""
                w._refresh_player_buttons()
                w.show()
                QCoreApplication.processEvents()

                widgets = [w._players_layout.itemAt(i).widget() for i in range(w._players_layout.count())]
                player_btns = [x for x in widgets if isinstance(x, PlayerIconButton)]
                add_icon_btns = [x for x in widgets if isinstance(x, AddPlayerButton)]

                self.assertEqual([b.player_name for b in player_btns], ["MPV", "PotPlayer", "VLC"])
                self.assertEqual(len(add_icon_btns), 1)
                self.assertIs(widgets[-1], add_icon_btns[0])
                self.assertTrue(add_icon_btns[0].isEnabled())
                # Player icons stay enabled for drag/right-click even without URL, but not playable
                self.assertTrue(all(b.isEnabled() and not b.is_playable for b in player_btns))

                # Real mouse click emits clicked only when playable
                from PySide6.QtCore import QEvent
                from PySide6.QtGui import QMouseEvent
                btn_mpv, _btn_pot, btn_vlc = player_btns
                click_hits: list[str] = []
                btn_mpv.clicked.connect(lambda _=False: click_hits.append("MPV"))
                lp = QPointF(btn_mpv.rect().center())
                gp = QPointF(btn_mpv.mapToGlobal(btn_mpv.rect().center()))
                QApplication.sendEvent(btn_mpv, QMouseEvent(QEvent.MouseButtonPress, lp, gp, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
                QApplication.sendEvent(btn_mpv, QMouseEvent(QEvent.MouseButtonRelease, lp, gp, Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
                self.assertEqual(click_hits, [])

                btn_mpv.set_playable(True)
                QApplication.sendEvent(btn_mpv, QMouseEvent(QEvent.MouseButtonPress, lp, gp, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
                QApplication.sendEvent(btn_mpv, QMouseEvent(QEvent.MouseButtonRelease, lp, gp, Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
                self.assertEqual(click_hits, ["MPV"])

                # Long-press drag reorder: move MPV past VLC
                target_global = w._players_area.content_widget.mapToGlobal(btn_vlc.geometry().center())
                w._on_player_drag_started(btn_mpv, QPointF(0.0, 0.0))
                w._on_player_drag_moved(btn_mpv, QPointF(float(target_global.x() + 20), float(target_global.y())))
                w._on_player_drag_finished(btn_mpv, QPointF(float(target_global.x() + 20), float(target_global.y())))
                self.assertEqual(list(w._config["players"].keys()), ["PotPlayer", "VLC", "MPV"])

                # Inline edit preserves order and updates auto_play_player on rename
                class _FakeEditDlg:
                    Accepted = 1

                    def __init__(self, *args, **kwargs):
                        self.result_data = ("MPV-New", "C:/mpv2.exe", "ipc", "direct", "")

                    def exec(self):
                        return self.Accepted

                with mock.patch("screen_mirroring_capture.ui.main_window._PlayerEditDialog", _FakeEditDlg):
                    w._edit_player_inline("MPV")
                self.assertEqual(list(w._config["players"].keys()), ["PotPlayer", "VLC", "MPV-New"])
                self.assertEqual(w._config["auto_play_player"], "MPV-New")

                # Inline add appends player
                class _FakeAddDlg:
                    Accepted = 1

                    def __init__(self, *args, **kwargs):
                        self.result_data = ("IINA", "C:/iina.exe", "auto", "auto", "")

                    def exec(self):
                        return self.Accepted

                with mock.patch("screen_mirroring_capture.ui.main_window._PlayerEditDialog", _FakeAddDlg):
                    w._add_player_inline()
                self.assertEqual(list(w._config["players"].keys()), ["PotPlayer", "VLC", "MPV-New", "IINA"])

                # Inline delete removes player and clears auto_play_player when matching
                with mock.patch("screen_mirroring_capture.ui.main_window.ask_yes_no", return_value=True):
                    w._delete_player_inline("MPV-New")
                self.assertEqual(list(w._config["players"].keys()), ["PotPlayer", "VLC", "IINA"])
                self.assertEqual(w._config["auto_play_player"], "")

                # Many players wrap into 2+ rows, cap viewport height at 2 rows, and support 2D drag reorder
                w._config["players"] = {
                    f"P{i}": {"path": f"C:/p{i}.exe", "protocol": "auto", "manual_protocol": "auto"}
                    for i in range(14)
                }
                w._refresh_player_buttons()
                w.resize(520, 620)
                QCoreApplication.processEvents()
                w._players_area.sync_height()
                QCoreApplication.processEvents()

                self.assertEqual(w._players_area.height(), w._players_area.max_visible_height)
                many_btns = [
                    w._players_layout.itemAt(i).widget()
                    for i in range(w._players_layout.count())
                    if isinstance(w._players_layout.itemAt(i).widget(), PlayerIconButton)
                ]
                self.assertGreater(many_btns[-1].geometry().y(), many_btns[0].geometry().y())

                # Drag P0 from row 0 onto a button on row 1
                row1_btn = next(b for b in many_btns if b.geometry().y() > many_btns[0].geometry().y())
                row1_idx = many_btns.index(row1_btn)
                dst_global = w._players_area.content_widget.mapToGlobal(row1_btn.geometry().center())
                w._on_player_drag_started(many_btns[0], QPointF(0.0, 0.0))
                w._on_player_drag_moved(many_btns[0], QPointF(float(dst_global.x() + 18), float(dst_global.y())))
                w._on_player_drag_finished(many_btns[0], QPointF(float(dst_global.x() + 18), float(dst_global.y())))
                new_keys = list(w._config["players"].keys())
                self.assertEqual(new_keys[row1_idx], "P0")

                # Titlebar no longer houses a standalone record button; Hero no longer has standalone auto-play chip
                self.assertFalse(hasattr(w, "_auto_play_chip"))
                self.assertFalse(hasattr(w, "_btn_record"))

                # Setting auto_play_player enables auto-play; clearing cancels it
                w._set_auto_play_player("P1")
                self.assertEqual(w._effective_auto_play_player(), "P1")
                self.assertTrue(w._config["auto_play"])
                w._set_auto_play_player("")
                self.assertEqual(w._effective_auto_play_player(), "")
                self.assertFalse(w._config["auto_play"])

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
        self.assertFalse(win.testAttribute(Qt.WA_TranslucentBackground))
        self.assertTrue(win.testAttribute(Qt.WA_OpaquePaintEvent))
        self.assertTrue(bool(win.windowFlags() & Qt.NoDropShadowWindowHint))
        with mock.patch("screen_mirroring_capture.ui.frameless.disable_dwm_frame_and_rounding") as mock_disable:
            win.show()
            QCoreApplication.processEvents()
            if sys.platform == "win32":
                mock_disable.assert_called_once_with(win)
            with mock.patch.object(win, "isMaximized", return_value=True):
                win.changeEvent(QEvent(QEvent.WindowStateChange))
            self.assertEqual(win._outer_layout.contentsMargins().left(), 0)

            with mock.patch.object(win, "isMaximized", return_value=False):
                win.changeEvent(QEvent(QEvent.WindowStateChange))
            self.assertEqual(win._outer_layout.contentsMargins().left(), 1)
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
        self.assertTrue(bool(fly.windowFlags() & Qt.NoDropShadowWindowHint))
        row_texts = [lbl.text() for lbl in fly.findChildren(QLabel)]
        for removed in ("设备名称", "协议端口与默认", "自动播放目标", "播放策略", "全局直连"):
            self.assertNotIn(removed, row_texts)
        self.assertIn("手动播放时杀旧进程", row_texts)
        fly._sync_toggle("manual_kill_prev", "toggle_manual_kill", True)
        self.assertTrue(fly._state["manual_kill_prev"])
        self.assertIn(("manual_kill", True), calls)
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
        from screen_mirroring_capture.ui.stream_list import SELECTED_ROLE

        self.assertEqual(sl._model.rowCount(), 2)
        self.assertTrue(sl._model.data(sl._model.index(0), SELECTED_ROLE))
        self.assertFalse(sl._model.data(sl._model.index(1), SELECTED_ROLE))

        # In-place selection switch must NOT reset the virtualized model
        resets: list[bool] = []
        changes: list[tuple[int, int]] = []
        sl._model.modelReset.connect(lambda: resets.append(True))
        sl._model.dataChanged.connect(lambda tl, br, _roles: changes.append((tl.row(), br.row())))
        sl.set_selected_url(dup_url, uid="q:2")
        self.assertEqual(resets, [])
        self.assertEqual(len(changes), 1)
        self.assertFalse(sl._model.data(sl._model.index(0), SELECTED_ROLE))
        self.assertTrue(sl._model.data(sl._model.index(1), SELECTED_ROLE))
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

                with mock.patch("screen_mirroring_capture.ui.main_window.ask_yes_no", return_value=False) as mock_ask:
                    w._on_list_item_delete(w._playlist_urls[0], is_history=False)
                    mock_ask.assert_called_once()
                self.assertEqual(len(w._playlist_urls), 2)

                with mock.patch("screen_mirroring_capture.ui.main_window.ask_yes_no", return_value=True) as mock_ask:
                    w._on_list_item_delete(w._playlist_urls[0], is_history=False)
                    mock_ask.assert_called_once()
                self.assertEqual(len(w._playlist_urls), 1)
                self.assertEqual(w._playlist_urls[0]["uid"], uid2)

                with mock.patch("screen_mirroring_capture.ui.main_window.ask_yes_no", return_value=False) as mock_ask:
                    w._clear_list(is_history=False)
                    mock_ask.assert_called_once()
                self.assertEqual(len(w._playlist_urls), 1)

                with mock.patch("screen_mirroring_capture.ui.main_window.ask_yes_no", return_value=True) as mock_ask:
                    w._clear_list(is_history=False)
                    mock_ask.assert_called_once()
                self.assertEqual(len(w._playlist_urls), 0)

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

    def test_start_button_right_click_toggles_continuous_and_paints_modes(self) -> None:
        """Right-clicking StartButton toggles continuous capture and updates visual state & tooltip."""
        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtGui import QMouseEvent, QPixmap

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with (
                mock.patch.object(storage, "CONFIG_FILE", tmp_path / "config.json"),
                mock.patch.object(storage, "HISTORY_FILE", tmp_path / "history.json"),
                mock.patch.object(storage, "LOG_DIR", tmp_path / "logs"),
                mock.patch.object(QApplication, "quit"),
            ):
                w = MainWindow()
                self.assertFalse(hasattr(w, "_continuous_chip"))
                initial = bool(w._config.get("continuous", False))
                self.assertEqual(w._start_btn.continuous, initial)
                self.assertEqual(w._continuous_event.is_set(), initial)

                # Right-click StartButton to toggle continuous mode
                pos = QPointF(w._start_btn.width() / 2.0, w._start_btn.height() / 2.0)
                ev = QMouseEvent(
                    QMouseEvent.MouseButtonPress,
                    pos,
                    w._start_btn.mapToGlobal(pos),
                    Qt.RightButton,
                    Qt.RightButton,
                    Qt.NoModifier,
                )
                w._start_btn.mousePressEvent(ev)
                QCoreApplication.processEvents()

                toggled = not initial
                self.assertEqual(w._start_btn.continuous, toggled)
                self.assertEqual(w._continuous_event.is_set(), toggled)
                self.assertEqual(bool(w._config.get("continuous", False)), toggled)
                if toggled:
                    self.assertIn("持续捕获", w._start_btn.toolTip())
                else:
                    self.assertIn("单次捕获", w._start_btn.toolTip())

                # Verify painting across all modes and that continuous vs single renders distinctly
                for mode in ("idle", "running"):
                    w._start_btn.set_mode(mode)
                    w._start_btn.set_continuous(False)
                    pm_single = QPixmap(w._start_btn.size())
                    w._start_btn.render(pm_single)
                    w._start_btn.set_continuous(True)
                    pm_cont = QPixmap(w._start_btn.size())
                    w._start_btn.render(pm_cont)
                    self.assertFalse(pm_single.isNull())
                    self.assertFalse(pm_cont.isNull())
                    self.assertNotEqual(pm_single.toImage(), pm_cont.toImage())

                w._start_btn.set_mode("working")
                pm_work = QPixmap(w._start_btn.size())
                w._start_btn.render(pm_work)
                self.assertFalse(pm_work.isNull())

                w._quitting = True
                w.close()
                QCoreApplication.processEvents()

    def test_continuous_toggle_takes_effect_immediately_while_running(self) -> None:
        """Toggling continuous capture mid-session takes effect immediately without restarting capture."""
        captured_cb: list = []
        received_urls: list[str] = []
        stop_ev = threading.Event()
        cont_ev = threading.Event()  # starts False (single-shot)
        ready_ev = threading.Event()

        def fake_make_upnp_handler(*, device_uuid, friendly_name, on_url, on_play=None):
            captured_cb.append(on_url)
            ready_ev.set()
            return object

        class FakeServer:
            def __init__(self, *_a, **_kw):
                pass

            def serve_forever(self):
                pass

            def shutdown(self):
                pass

            def server_close(self):
                pass

        class FakeSSDP:
            error = None

            def __init__(self, *_a, **_kw):
                pass

            def start(self):
                pass

            def stop(self):
                pass

        out_box: list[str | None] = []

        def run_cap():
            out_box.append(
                real_capture(
                    name="LiveToggleTV",
                    protocols=["dlna"],
                    stop_event=stop_ev,
                    on_url=received_urls.append,
                    continuous=cont_ev.is_set,
                )
            )

        with (
            mock.patch("screen_mirroring_capture.make_upnp_handler", side_effect=fake_make_upnp_handler),
            mock.patch("screen_mirroring_capture.ReceiverHTTPServer", FakeServer),
            mock.patch("screen_mirroring_capture.SSDPAdvertiser", FakeSSDP),
            mock.patch("screen_mirroring_capture.get_lan_ip", return_value="127.0.0.1"),
        ):
            t = threading.Thread(target=run_cap, daemon=True)
            t.start()
            self.assertTrue(ready_ev.wait(timeout=2.0))
            handle_url = captured_cb[0]

            # 1. Started in single mode -> switch to continuous BEFORE first URL
            cont_ev.set()
            handle_url(_test_stream("live1.m3u8"))
            t.join(timeout=0.35)
            self.assertTrue(t.is_alive(), "Switching to continuous mid-run must keep listening after URL 1")

            # 2. Second URL in continuous mode still keeps listening
            handle_url(_test_stream("live2.m3u8"))
            t.join(timeout=0.35)
            self.assertTrue(t.is_alive(), "Continuous mode must keep listening after URL 2")

            # 3. Switch back to single mode -> next URL is captured and stops session immediately
            cont_ev.clear()
            handle_url(_test_stream("live3.m3u8"))
            t.join(timeout=2.0)
            self.assertFalse(t.is_alive(), "Switching back to single mode must stop after next captured URL")

            self.assertEqual(
                received_urls,
                [_test_stream("live1.m3u8"), _test_stream("live2.m3u8"), _test_stream("live3.m3u8")],
            )
            self.assertEqual(out_box, [_test_stream("live3.m3u8")])

    def test_url_tooltips_wrap_and_cap_long_urls(self) -> None:
        """All URL tooltips wrap long URLs into multiple bounded lines and stay idempotent."""
        from screen_mirroring_capture.ui.stream_list import format_item_tooltip
        from screen_mirroring_capture.ui.theme import format_tooltip_urls, wrap_url_lines

        short_url = _test_stream("short.m3u8")
        self.assertEqual(wrap_url_lines(short_url), short_url)

        long_url = _test_stream("a" * 130 + "/live.m3u8?token=" + "b" * 240)
        wrapped = wrap_url_lines(long_url, width=56, max_lines=5)
        lines = wrapped.splitlines()
        self.assertLessEqual(len(lines), 5)
        self.assertTrue(all(len(ln) <= 56 for ln in lines))
        self.assertIn("…", wrapped)
        # Idempotent when passed through global tooltip formatter
        self.assertEqual(format_tooltip_urls(wrapped), wrapped)

        # Virtualized StreamListPanel tooltip wraps URL while preserving remark and time lines
        sl = StreamListPanel()
        sl.set_data(
            queue_items=[{"uid": "u1", "url": long_url, "remark": "测试备注", "time": "2026-12-25 23:15:00"}],
            history_items=[],
            selected_url="",
            player_names=[],
            ipc_mode="append-play",
        )
        tip = sl._model.data(sl._model.index(0), Qt.ToolTipRole)
        self.assertEqual(tip, format_item_tooltip(sl._model.item_at(0)))
        tip_lines = tip.splitlines()
        self.assertEqual(tip_lines[0], "备注：测试备注")
        self.assertEqual(tip_lines[1], "时间：2026-12-25 23:15:00")
        url_lines = tip_lines[2:]
        self.assertGreater(len(url_lines), 1)
        self.assertLessEqual(len(url_lines), 5)
        self.assertTrue(all(len(ln) <= 56 for ln in url_lines))
        sl.deleteLater()

    def test_queue_window_magnetic_docking_and_lifecycle(self) -> None:
        """QueueWindow supports PotPlayer-style magnetic docking, detent hysteresis, and MainWindow sync."""
        from PySide6.QtCore import QRect

        from screen_mirroring_capture.ui.queue_window import (
            WMSZ_BOTTOM,
            DockEdge,
            QueueWindow,
            SnapAxisState,
            compute_docked_bounds,
            detect_dock,
            resolve_initial_bounds,
            snap_move,
            snap_resize,
        )

        main_r = QRect(200, 150, 540, 460)  # right=740, bottom=610
        work = [QRect(0, 0, 1920, 1040)]

        # 1. Default initial placement docks 0px flush on right edge, top aligned & same height as main window
        init_r = resolve_initial_bounds(None, main_r, work)
        self.assertEqual(init_r, QRect(740, 150, QueueWindow.DEFAULT_WIDTH, main_r.height()))
        edge, off = detect_dock(init_r, main_r)
        self.assertEqual(edge, DockEdge.RIGHT)
        self.assertEqual(off, 0)

        # 2. Compute docked bounds when main window moves
        moved_main = QRect(320, 210, 540, 460)
        follow_r = compute_docked_bounds(moved_main, init_r.size(), edge, off)
        self.assertEqual(follow_r, QRect(860, 210, QueueWindow.DEFAULT_WIDTH, main_r.height()))

        # 3. Magnetic move snap: enter at <=10px, hold detent inside <22px, break at >=22px
        ax, ay = SnapAxisState(), SnapAxisState()
        r1 = snap_move(QRect(748, 156, 400, 400), main_r, 10, 22, ax, ay)
        self.assertEqual((r1.x(), r1.y()), (740, 150))
        self.assertTrue(ax.locked and ay.locked)
        r2 = snap_move(QRect(760, 168, 400, 400), main_r, 10, 22, ax, ay)
        self.assertEqual((r2.x(), r2.y()), (740, 150))  # still held in detent
        r3 = snap_move(QRect(765, 175, 400, 400), main_r, 10, 22, ax, ay)
        self.assertEqual((r3.x(), r3.y()), (765, 175))  # broken free
        self.assertFalse(ax.locked or ay.locked)

        # 4. Collinear resize snap: bottom edge aligns to main window bottom (610)
        rx, ry = SnapAxisState(), SnapAxisState()
        rs = snap_resize(QRect(740, 150, 400, 454), WMSZ_BOTTOM, main_r, 10, 22, rx, ry)
        self.assertEqual(rs.y() + rs.height(), 610)

        # 5. Live MainWindow <-> QueueWindow toggle, user-close hide, tray sync, and shutdown
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with (
                mock.patch.object(storage, "CONFIG_FILE", tmp_path / "config.json"),
                mock.patch.object(storage, "HISTORY_FILE", tmp_path / "history.json"),
                mock.patch.object(storage, "LOG_DIR", tmp_path / "logs"),
                mock.patch.object(QApplication, "quit"),
            ):
                w = MainWindow()
                w.show()
                QCoreApplication.processEvents()
                self.assertFalse(w.is_queue_window_visible)

                # Move queue from default bottom slot to independent popup window, and dock log in bottom slot
                w._btn_queue_toggle.rightClicked.emit()
                w._set_log_panel_visible(True)
                w._btn_log_toggle.rightClicked.emit()
                QCoreApplication.processEvents()
                self.assertTrue(w.is_queue_window_visible)
                self.assertTrue(w._config.get("queue_window_visible"))
                self.assertFalse(w.testAttribute(Qt.WA_TranslucentBackground))
                self.assertFalse(w._queue_window.testAttribute(Qt.WA_TranslucentBackground))
                self.assertTrue(w.testAttribute(Qt.WA_OpaquePaintEvent))
                self.assertTrue(w._queue_window.testAttribute(Qt.WA_OpaquePaintEvent))
                w_min = w.dynamic_minimum_size()
                q_min = w._queue_window.dynamic_minimum_size()
                self.assertGreater(w_min.width(), 0)
                self.assertGreater(w_min.height(), 0)
                self.assertGreater(q_min.width(), 0)
                self.assertGreater(q_min.height(), 0)
                self.assertEqual((w.minimumWidth(), w.minimumHeight()), (w_min.width(), w_min.height()))
                self.assertEqual(
                    (w._queue_window.minimumWidth(), w._queue_window.minimumHeight()),
                    (q_min.width(), q_min.height()),
                )

                # Shrinking below dynamic minimum clamps at anti-squeeze boundary
                saved_w_size = w.size()
                saved_q_size = w._queue_window.size()
                w.resize(100, 100)
                w._queue_window.resize(80, 60)
                QCoreApplication.processEvents()
                self.assertGreaterEqual(w.width(), w_min.width())
                self.assertGreaterEqual(w.height(), w_min.height())
                self.assertGreaterEqual(w._queue_window.width(), q_min.width())
                self.assertGreaterEqual(w._queue_window.height(), q_min.height())

                # Collapsing bottom slot adaptively lowers MainWindow minimum height
                w._collapse_bottom_slot()
                QCoreApplication.processEvents()
                collapsed_min = w.dynamic_minimum_size()
                self.assertLess(collapsed_min.height(), w_min.height())
                self.assertEqual((w.minimumWidth(), w.minimumHeight()), (collapsed_min.width(), collapsed_min.height()))
                w._expand_bottom_slot()
                w.resize(saved_w_size)
                w._queue_window.resize(saved_q_size)
                QCoreApplication.processEvents()

                w._queue_dock_edge = DockEdge.BOTTOM
                w._queue_dock_offset = 0
                w._queue_dock_offset_phys = 0
                w._sync_docked_queue_window()
                QCoreApplication.processEvents()
                from screen_mirroring_capture.ui.queue_window import get_win32_window_rect
                m_rect = get_win32_window_rect(w)
                q_rect = get_win32_window_rect(w._queue_window)
                self.assertEqual(q_rect.y(), m_rect.y() + m_rect.height())

                # User clicking X hides QueueWindow instead of destroying and syncs MainWindow
                w._queue_window.close()
                QCoreApplication.processEvents()
                self.assertFalse(w.is_queue_window_visible)
                self.assertFalse(w._config.get("queue_window_visible"))

                # Re-open, hide to tray -> hides queue window; restore -> brings it back
                w._toggle_queue_window()
                QCoreApplication.processEvents()
                self.assertTrue(w.is_queue_window_visible)
                w._hide_to_tray()
                QCoreApplication.processEvents()
                self.assertFalse(w.is_queue_window_visible)
                w._bring_to_front()
                QCoreApplication.processEvents()
                self.assertTrue(w.is_queue_window_visible)

                w._quitting = True
                w.close()
                QCoreApplication.processEvents()
                self.assertTrue(w._queue_window.allow_close)

    def test_swappable_log_queue_slots_and_bottom_height_trim(self) -> None:
        """Log/Queue panels swap between bottom slot & popup on right-click; bottom collapse trims height."""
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
                w.show()
                QCoreApplication.processEvents()

                # Default: queue in bottom slot (visible), log UI hidden (location=popup)
                self.assertEqual(w._bottom_panel_kind, "queue")
                self.assertTrue(w._bottom_visible)
                self.assertIs(w._stream_list.parentWidget(), w._bottom_slot)
                self.assertIs(w._log_panel.parentWidget(), w._log_window.host_widget)
                self.assertFalse(w._btn_log_toggle.isVisible())
                self.assertFalse(w._log_visible)
                self.assertEqual(w._queue_window.windowTitle(), "播放队列")

                # 1) Collapsing bottom slot trims MainWindow height to splitter upper edge
                h_expanded = w.height()
                sizes_before = w._splitter.sizes()
                cut_expected = sizes_before[1] + w._splitter.handleWidth()
                w._toggle_queue_window()
                QCoreApplication.processEvents()
                self.assertFalse(w._bottom_visible)
                self.assertEqual(w.height(), max(120, h_expanded - cut_expected))

                # Re-expanding restores height
                w._toggle_queue_window()
                QCoreApplication.processEvents()
                self.assertTrue(w._bottom_visible)
                self.assertGreaterEqual(w.height(), h_expanded - 4)

                # 2) Enable log UI -> log opens in its own popup while queue stays in bottom
                w._set_log_panel_visible(True)
                QCoreApplication.processEvents()
                self.assertTrue(w._btn_log_toggle.isVisible())
                self.assertTrue(w._dock_manager.is_log_window_visible)
                self.assertEqual(w._log_window.windowTitle(), "日志")
                self.assertFalse(w._log_panel._lbl_title.isVisible())

                # 3) Right-click queue -> moves queue to its own popup; both popup windows open simultaneously
                w._btn_queue_toggle.rightClicked.emit()
                QCoreApplication.processEvents()
                self.assertEqual(w._dock_manager.panel_location("queue"), "popup")
                self.assertFalse(w._bottom_visible)
                self.assertTrue(w.is_queue_window_visible)
                self.assertTrue(w._dock_manager.is_log_window_visible)
                self.assertEqual(w._queue_window.windowTitle(), "播放队列")

                # 4) Right-click log -> moves log to bottom while queue popup stays open
                w._btn_log_toggle.rightClicked.emit()
                QCoreApplication.processEvents()
                self.assertEqual(w._dock_manager.panel_location("log"), "bottom")
                self.assertEqual(w._bottom_panel_kind, "log")
                self.assertTrue(w._bottom_visible)
                self.assertIs(w._log_panel.parentWidget(), w._bottom_slot)
                self.assertTrue(w._log_panel._lbl_title.isVisible())
                self.assertTrue(w.is_queue_window_visible)

                # 5) Right-click queue -> moves queue to bottom; newly moved panel shows, previous bottom (log) hides
                w._btn_queue_toggle.rightClicked.emit()
                QCoreApplication.processEvents()
                self.assertEqual(w._dock_manager.panel_location("queue"), "bottom")
                self.assertEqual(w._bottom_panel_kind, "queue")
                self.assertTrue(w._bottom_visible)
                self.assertIs(w._stream_list.parentWidget(), w._bottom_slot)
                self.assertFalse(w.is_queue_window_visible)
                self.assertFalse(w._dock_manager.is_panel_visible("log"))

                w._quitting = True
                w.close()
                QCoreApplication.processEvents()

    def test_native_file_dialogs_suspend_crash_faulthandler(self) -> None:
        """All native QFileDialog entry points run inside suspend_crash_faulthandler()."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fh = storage._enable_crash_faulthandler(tmp_path / "logs")
            observed_depths: list[int] = []

            def fake_get_dir(*_args, **_kwargs) -> str:
                observed_depths.append(storage._CRASH_SUSPEND_DEPTH)
                return str(tmp_path)

            def fake_get_file(*_args, **_kwargs) -> tuple[str, str]:
                observed_depths.append(storage._CRASH_SUSPEND_DEPTH)
                return str(tmp_path / "demo.exe"), ""

            try:
                with (
                    mock.patch.object(storage, "CONFIG_FILE", tmp_path / "config.json"),
                    mock.patch.object(storage, "HISTORY_FILE", tmp_path / "history.json"),
                    mock.patch.object(storage, "LOG_DIR", tmp_path / "logs"),
                    mock.patch("screen_mirroring_capture.ui.main_window.MainWindow._probe_url_async"),
                    mock.patch.object(QApplication, "quit"),
                    mock.patch(
                        "screen_mirroring_capture.ui.main_window.QFileDialog.getExistingDirectory",
                        side_effect=fake_get_dir,
                    ),
                    mock.patch(
                        "screen_mirroring_capture.ui.dialogs.QFileDialog.getExistingDirectory",
                        side_effect=fake_get_dir,
                    ),
                    mock.patch(
                        "screen_mirroring_capture.ui.dialogs.QFileDialog.getOpenFileName",
                        side_effect=fake_get_file,
                    ),
                ):
                    w = MainWindow()
                    w._browse_save_dir()
                    w._browse_audio_dir()

                    rec_dlg = RecordDialog(w, _test_stream("live.m3u8"), str(tmp_path))
                    rec_dlg._browse_dir()
                    rec_dlg.close()

                    player_dlg = _PlayerEditDialog("编辑播放器", parent=w)
                    player_dlg._browse()
                    player_dlg._browse_icon()
                    player_dlg.close()

                    w._quitting = True
                    w.close()
                    QCoreApplication.processEvents()

                self.assertEqual(observed_depths, [1, 1, 1, 1, 1])
                self.assertEqual(storage._CRASH_SUSPEND_DEPTH, 0)
            finally:
                storage._disable_crash_faulthandler(fh)

    def test_open_recorded_folder_cross_platform(self) -> None:
        """_open_recorded_folder uses explorer/startfile on Windows, open on macOS, and xdg-open on Linux."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rec_file = tmp_path / "clip.mp4"
            rec_file.write_bytes(b"data")
            missing_file = tmp_path / "deleted.mp4"

            with (
                mock.patch.object(storage, "CONFIG_FILE", tmp_path / "config.json"),
                mock.patch.object(storage, "HISTORY_FILE", tmp_path / "history.json"),
                mock.patch.object(storage, "LOG_DIR", tmp_path / "logs"),
                mock.patch("screen_mirroring_capture.ui.main_window.MainWindow._probe_url_async"),
                mock.patch.object(QApplication, "quit"),
            ):
                w = MainWindow()
                try:
                    # Windows: existing file -> explorer /select,
                    w._recorder_service._last_output_path = str(rec_file)
                    with (
                        mock.patch("screen_mirroring_capture.ui.main_window.sys.platform", "win32"),
                        mock.patch("screen_mirroring_capture.ui.main_window.subprocess.Popen") as spy_popen,
                    ):
                        w._open_recorded_folder()
                        spy_popen.assert_called_once_with(["explorer", "/select,", str(rec_file)])

                    # macOS: existing file -> open -R; missing file -> open parent
                    with (
                        mock.patch("screen_mirroring_capture.ui.main_window.sys.platform", "darwin"),
                        mock.patch("screen_mirroring_capture.ui.main_window.subprocess.Popen") as spy_popen,
                    ):
                        w._open_recorded_folder()
                        spy_popen.assert_called_once_with(["open", "-R", str(rec_file)])

                    w._recorder_service._last_output_path = str(missing_file)
                    with (
                        mock.patch("screen_mirroring_capture.ui.main_window.sys.platform", "darwin"),
                        mock.patch("screen_mirroring_capture.ui.main_window.subprocess.Popen") as spy_popen,
                    ):
                        w._open_recorded_folder()
                        spy_popen.assert_called_once_with(["open", str(tmp_path)])

                    # Linux: xdg-open parent dir
                    w._recorder_service._last_output_path = str(rec_file)
                    with (
                        mock.patch("screen_mirroring_capture.ui.main_window.sys.platform", "linux"),
                        mock.patch("screen_mirroring_capture.ui.main_window.subprocess.Popen") as spy_popen,
                    ):
                        w._open_recorded_folder()
                        spy_popen.assert_called_once_with(["xdg-open", str(tmp_path)])
                finally:
                    w._quitting = True
                    w.close()
                    QCoreApplication.processEvents()

    def test_close_window_does_not_kill_launched_players(self) -> None:
        """Closing MainWindow leaves already-launched external player processes running."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_auto_proc = mock.MagicMock()
            fake_auto_proc.poll.return_value = None
            fake_manual_proc = mock.MagicMock()
            fake_manual_proc.poll.return_value = None

            with (
                mock.patch.object(storage, "CONFIG_FILE", tmp_path / "config.json"),
                mock.patch.object(storage, "HISTORY_FILE", tmp_path / "history.json"),
                mock.patch.object(storage, "LOG_DIR", tmp_path / "logs"),
                mock.patch("screen_mirroring_capture.ui.main_window.MainWindow._probe_url_async"),
                mock.patch.object(QApplication, "quit"),
            ):
                w = MainWindow()
                w._player_service.player_proc = fake_auto_proc
                w._player_service.manual_procs.append(fake_manual_proc)

                with mock.patch.object(
                    w._player_service, "cleanup_playlist", wraps=w._player_service.cleanup_playlist
                ) as spy_cleanup:
                    w._quitting = True
                    w.close()
                    QCoreApplication.processEvents()
                    spy_cleanup.assert_called_once()

                fake_auto_proc.terminate.assert_not_called()
                fake_auto_proc.kill.assert_not_called()
                fake_manual_proc.terminate.assert_not_called()
                fake_manual_proc.kill.assert_not_called()

    def test_start_capture_no_false_running_flash_on_bind_failure(self) -> None:
        """Port bind failure never flashes StartButton to 'running' and does not call get_lan_ip on UI thread."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            observed_modes: list[str] = []

            with (
                mock.patch.object(storage, "CONFIG_FILE", tmp_path / "config.json"),
                mock.patch.object(storage, "HISTORY_FILE", tmp_path / "history.json"),
                mock.patch.object(storage, "LOG_DIR", tmp_path / "logs"),
                mock.patch("screen_mirroring_capture.ui.main_window.MainWindow._probe_url_async"),
                mock.patch.object(QApplication, "quit"),
                mock.patch(
                    "screen_mirroring_capture.ui.main_window.capture",
                    side_effect=RuntimeError("所有协议都启动失败 — DLNA（端口 9090）端口已被占用"),
                ),
            ):
                w = MainWindow()
                orig_set_mode = w._start_btn.set_mode

                def record_mode(mode: str) -> None:
                    observed_modes.append(mode)
                    orig_set_mode(mode)

                with (
                    mock.patch.object(w._start_btn, "set_mode", side_effect=record_mode),
                    mock.patch("screen_mirroring_capture.ui.main_window.get_lan_ip") as spy_lan_ip,
                ):
                    w._start_capture()
                    assert w._capture_thread is not None
                    w._capture_thread.join(timeout=3.0)
                    QCoreApplication.processEvents()

                    spy_lan_ip.assert_not_called()
                    self.assertNotIn("running", observed_modes)
                    self.assertEqual(observed_modes[0], "working")
                    self.assertEqual(observed_modes[-1], "idle")
                    self.assertIn("端口已被占用", w._start_error)

                # When capture invokes on_started, StartButton transitions to 'running' with bound IP
                observed_modes.clear()
                ready_seen = threading.Event()

                def fake_capture_ok(**kwargs):
                    on_started = kwargs.get("on_started")
                    assert callable(on_started)
                    on_started("192.168.1.99", ["dlna"])
                    ready_seen.wait(timeout=1.0)
                    return None

                with (
                    mock.patch("screen_mirroring_capture.ui.main_window.capture", side_effect=fake_capture_ok),
                    mock.patch.object(w._start_btn, "set_mode", side_effect=record_mode),
                ):
                    w._start_capture()
                    for _ in range(50):
                        QCoreApplication.processEvents()
                        if "running" in observed_modes:
                            break
                        threading.Event().wait(0.01)
                    self.assertIn("running", observed_modes)
                    self.assertEqual(w._active_bind_ip, "192.168.1.99")
                    ready_seen.set()
                    assert w._capture_thread is not None
                    w._capture_thread.join(timeout=3.0)
                    QCoreApplication.processEvents()

                w._quitting = True
                w.close()
                QCoreApplication.processEvents()

    def test_qt_log_handler_batches_info_and_flushes_warning_immediately(self) -> None:
        """QtLogHandler coalesces INFO bursts and flushes WARNING+ immediately; LogPanel reuses formats."""
        import logging
        import time

        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "logs"
            batches: list[list[tuple[str, str]]] = []
            panel = LogPanel()
            with mock.patch("screen_mirroring_capture.ui.log_panel.LOG_DIR", log_dir):
                handler = QtLogHandler(flush_interval_ms=120)
                handler.bridge.batchEmitted.connect(batches.append)
                handler.bridge.batchEmitted.connect(panel.append_batch)
                try:
                    # 1) Burst of INFO records is buffered, not dispatched per record
                    for i in range(8):
                        rec = logging.LogRecord("t", logging.INFO, __file__, 1, f"info-{i}", (), None)
                        handler.emit(rec)
                    QCoreApplication.processEvents()
                    self.assertEqual(len(batches), 0)

                    # After flush window, all 8 arrive as a single batch
                    time.sleep(0.20)
                    QCoreApplication.processEvents()
                    self.assertEqual(len(batches), 1)
                    self.assertEqual(len(batches[0]), 8)

                    # 2) INFO followed by WARNING flushes immediately without waiting for timer
                    handler.emit(logging.LogRecord("t", logging.INFO, __file__, 1, "pre-warn", (), None))
                    self.assertEqual(len(batches), 1)
                    handler.emit(logging.LogRecord("t", logging.WARNING, __file__, 1, "urgent-warn", (), None))
                    QCoreApplication.processEvents()
                    self.assertEqual(len(batches), 2)
                    self.assertEqual([m for m, _ in batches[1]], ["pre-warn", "urgent-warn"])
                    self.assertIn("urgent-warn", panel._text.toPlainText())

                    # 3) Pre-built QTextCharFormat instances are reused across levels
                    self.assertIs(panel._format_for("ERROR", "x"), panel._format_for("ERROR", "y"))
                    self.assertIs(panel._format_for("WARNING", "x"), panel._format_for("WARNING", "y"))
                    self.assertIs(panel._format_for("INFO", "[DEBUG] x"), panel._format_for("INFO", "[DEBUG] y"))
                    self.assertIs(panel._format_for("INFO", "x"), panel._format_for("INFO", "y"))
                finally:
                    handler.close()
                    panel.deleteLater()

    def test_close_event_flushes_debounced_storage_without_killing_players(self) -> None:
        """MainWindow.closeEvent synchronously flushes debounced config/history and keeps players alive."""
        import json

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_file = tmp_path / "config.json"
            hist_file = tmp_path / "history.json"
            fake_proc = mock.MagicMock()
            fake_proc.poll.return_value = None

            with (
                mock.patch.object(storage, "CONFIG_FILE", cfg_file),
                mock.patch.object(storage, "HISTORY_FILE", hist_file),
                mock.patch.object(storage, "LOG_DIR", tmp_path / "logs"),
                mock.patch("screen_mirroring_capture.ui.main_window.MainWindow._probe_url_async"),
                mock.patch.object(QApplication, "quit"),
            ):
                w = MainWindow()
                w._player_service.player_proc = fake_proc
                w._set_cfg("device_name", "FlushCheckTV")
                url = _test_stream("flush_check.m3u8")
                w._on_url_captured(url)

                # Close immediately (well before 300ms debounce) -> must flush synchronously
                w._quitting = True
                w.close()
                QCoreApplication.processEvents()

                saved_cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
                saved_hist = storage._load_history()
                self.assertEqual(saved_cfg.get("device_name"), "FlushCheckTV")
                self.assertTrue(any(r.get("url") == url for r in saved_hist))
                self.assertTrue(hist_file.with_suffix(".db").is_file())
                fake_proc.terminate.assert_not_called()
                fake_proc.kill.assert_not_called()

    def test_stream_list_virtualization_1000_history_and_performance(self) -> None:
        """Virtualized StreamListPanel renders all 1,000 history items with <20ms load+first-frame paint."""
        import time

        sl = StreamListPanel()
        sl.resize(440, 320)
        sl.show()
        QCoreApplication.processEvents()
        # Warm up first-time widget/font initialization before measuring 1,000-row refresh
        sl.grab()

        history = [
            {
                "id": i + 1,
                "url": _test_stream(f"clip_{i:04d}.m3u8?sig={i}"),
                "remark": f"剧集 {i:04d}" if i % 3 == 0 else "",
                "time": f"2026-12-25 10:{i % 60:02d}:{i % 60:02d}",
                "resolution": "1920x1080",
                "duration": "12:34",
                "recorded": (i % 10 == 0),
            }
            for i in range(1000)
        ]

        sl._tabs.set_current("history")
        sl._on_tab_changed("history")

        t0 = time.perf_counter()
        sl.set_data(
            queue_items=[],
            history_items=history,
            selected_url=history[-1]["url"],
            selected_uid=f"hist:{history[-1]['id']}",
            player_names=["PotPlayer"],
            ipc_mode="append-play",
        )
        sl.grab()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        # All 1,000 records must be exposed without the legacy 150-row cap
        self.assertEqual(sl.visible_count(), 1000)
        self.assertEqual(sl._model.rowCount(), 1000)
        self.assertEqual(sl._stack.currentIndex(), 1)
        # First row is newest (reversed history)
        self.assertEqual(sl._model.item_at(0)["id"], 1000)
        self.assertEqual(sl._model.item_at(999)["id"], 1)
        # Load + first-frame paint must stay under 20 ms
        self.assertLess(elapsed_ms, 20.0, f"1,000-row load+render took {elapsed_ms:.2f} ms (>= 20 ms)")

        # Search filters across all 1,000 records (including items beyond legacy 150 cap)
        sl._search.setText("clip_0005")
        sl._search_timer.stop()
        sl._rebuild_rows()
        self.assertEqual(sl.visible_count(), 1)
        self.assertEqual(sl._model.item_at(0)["id"], 6)

        # Unmatched search switches to empty-state hint cleanly
        sl._search.setText("no_such_stream_xyz")
        sl._search_timer.stop()
        sl._rebuild_rows()
        self.assertEqual(sl.visible_count(), 0)
        self.assertEqual(sl._stack.currentIndex(), 0)
        self.assertIn("暂无匹配的捕获历史", sl._empty_label.text())

        sl.close()
        sl.deleteLater()

    def test_stream_list_virtualized_interactions_and_tooltips(self) -> None:
        """Virtualized rows emit selection, double-click play, hover actions, context menu, and tooltips."""
        from PySide6.QtCore import QEvent, QPointF
        from PySide6.QtGui import QHelpEvent, QMouseEvent
        from PySide6.QtWidgets import QStyleOptionViewItem

        sl = StreamListPanel()
        sl.resize(460, 260)
        sl.show()
        QCoreApplication.processEvents()

        item_h = {
            "id": 42,
            "url": _test_stream("interactive_stream.m3u8?token=" + "x" * 140),
            "remark": "重点回放",
            "time": "2026-12-25 22:30:00",
            "resolution": "1280x720",
            "duration": "05:20",
        }
        sl._tabs.set_current("history")
        sl._on_tab_changed("history")
        sl.set_data(
            queue_items=[],
            history_items=[item_h],
            selected_url="",
            player_names=["PotPlayer"],
            ipc_mode="append-play",
        )
        QCoreApplication.processEvents()

        events: list[tuple] = []
        sl.itemSelected.connect(lambda it, h: events.append(("selected", it["id"], h)))
        sl.playItem.connect(lambda it: events.append(("play", it["id"])))
        sl.copyItem.connect(lambda it: events.append(("copy", it["id"])))
        sl.recordItem.connect(lambda it: events.append(("record", it["id"])))
        sl.remarkItem.connect(lambda it, h: events.append(("remark", it["id"], h)))
        sl.addToQueue.connect(lambda it: events.append(("add_to_queue", it["id"])))
        sl.deleteItem.connect(lambda it, h: events.append(("delete", it["id"], h)))

        view = sl._list_view
        idx0 = sl._model.index(0)
        row_rect = view.visualRect(idx0)
        self.assertTrue(row_rect.isValid())

        # Left-click row body -> itemSelected
        body_pt = QPointF(row_rect.left() + 24, row_rect.center().y())
        ev_press = QMouseEvent(
            QEvent.MouseButtonPress,
            body_pt,
            QPointF(view.viewport().mapToGlobal(body_pt.toPoint())),
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        view.mousePressEvent(ev_press)
        self.assertIn(("selected", 42, True), events)

        # Double-click row body -> playItem
        ev_dbl = QMouseEvent(
            QEvent.MouseButtonDblClick,
            body_pt,
            QPointF(view.viewport().mapToGlobal(body_pt.toPoint())),
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        view.mouseDoubleClickEvent(ev_dbl)
        self.assertIn(("play", 42), events)

        # Right-click row -> itemSelected + context menu invoked
        with mock.patch.object(sl, "_show_context_menu") as mock_menu:
            ev_rc = QMouseEvent(
                QEvent.MouseButtonPress,
                body_pt,
                QPointF(view.viewport().mapToGlobal(body_pt.toPoint())),
                Qt.RightButton,
                Qt.RightButton,
                Qt.NoModifier,
            )
            view.mousePressEvent(ev_rc)
            mock_menu.assert_called_once()
            self.assertEqual(mock_menu.call_args[0][0]["id"], 42)
            self.assertTrue(mock_menu.call_args[0][2])

        # Hover + click every action button on history row
        action_rects = view._delegate.action_rects(row_rect, True)
        self.assertEqual([s.key for s, _ in action_rects], ["play", "copy", "record", "remark", "add_to_queue", "delete"])
        events.clear()
        for spec, rect in action_rects:
            pt = QPointF(rect.center())
            gpt = QPointF(view.viewport().mapToGlobal(rect.center()))
            view.mouseMoveEvent(QMouseEvent(QEvent.MouseMove, pt, gpt, Qt.NoButton, Qt.NoButton, Qt.NoModifier))
            self.assertEqual(view.hover_row, 0)
            self.assertEqual(view.hover_action, spec.key)
            view.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, pt, gpt, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
            view.mouseReleaseEvent(QMouseEvent(QEvent.MouseButtonRelease, pt, gpt, Qt.LeftButton, Qt.NoButton, Qt.NoModifier))

        self.assertEqual(
            events,
            [
                ("play", 42),
                ("copy", 42),
                ("record", 42),
                ("remark", 42, True),
                ("add_to_queue", 42),
                ("delete", 42, True),
            ],
        )

        # Verify action button tooltip vs row tooltip via delegate.helpEvent
        opt = QStyleOptionViewItem()
        opt.rect = row_rect
        first_spec, first_rect = action_rects[0]
        with mock.patch("screen_mirroring_capture.ui.stream_list.QToolTip.showText") as mock_tip:
            ev_help_btn = QHelpEvent(QEvent.ToolTip, first_rect.center(), view.viewport().mapToGlobal(first_rect.center()))
            self.assertTrue(view._delegate.helpEvent(ev_help_btn, view, opt, idx0))
            self.assertEqual(mock_tip.call_args[0][1], first_spec.tooltip)

            ev_help_row = QHelpEvent(QEvent.ToolTip, body_pt.toPoint(), view.viewport().mapToGlobal(body_pt.toPoint()))
            self.assertTrue(view._delegate.helpEvent(ev_help_row, view, opt, idx0))
            row_tip = mock_tip.call_args[0][1]
            from screen_mirroring_capture.ui.theme import wrap_url_lines

            self.assertTrue(row_tip.startswith("备注：重点回放\n"))
            self.assertIn("时间：2026-12-25 22:30:00\n", row_tip)
            self.assertTrue(row_tip.endswith(wrap_url_lines(sl._model.item_at(0)["url"])))

        sl.close()
        sl.deleteLater()


class TestStage26UiRefactor(unittest.TestCase):
    """Stage 2.6: win32_compat isolation, dead-code removal, widgets/ & controllers/ split."""

    def test_win32_compat_uses_isolated_windll_and_safe_guards(self):
        import ast
        import ctypes
        from pathlib import Path

        from screen_mirroring_capture.ui import win32_compat

        # UI modules must not access global ctypes.windll in executable code
        ui_dir = Path(win32_compat.__file__).resolve().parent
        for py_file in ui_dir.rglob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute) and node.attr == "windll":
                    self.fail(
                        f"Global ctypes.windll access found at {py_file.name}:{node.lineno}; "
                        "use ui/win32_compat.py instead"
                    )

        if sys.platform == "win32":
            self.assertIsNotNone(win32_compat._user32)
            self.assertIsNotNone(win32_compat._gdi32)
            self.assertIsNot(win32_compat._user32, ctypes.windll.user32)
            self.assertIsNot(win32_compat._gdi32, ctypes.windll.gdi32)
            if win32_compat._dwmapi is not None:
                self.assertIsNot(win32_compat._dwmapi, ctypes.windll.dwmapi)

        # Safe fallback on invalid hwnd=0
        self.assertIsNone(win32_compat.get_window_rect(0))
        self.assertFalse(win32_compat.set_window_pos(0, 0, 0, 0, 10, 10, 0))
        self.assertFalse(win32_compat.set_window_rgn(0, None))
        self.assertFalse(win32_compat.delete_gdi_object(0))
        self.assertFalse(win32_compat.dwm_set_window_attribute_int(0, 33, 2))
        self.assertIsNone(win32_compat.get_monitor_info_for_window(0))
        self.assertFalse(win32_compat.is_window_zoomed(0))
        self.assertEqual(win32_compat.get_window_long_ptr(0, -16), 0)
        self.assertEqual(win32_compat.set_window_long_ptr(0, -16, 0), 0)

    def test_controls_reexports_widgets_and_removes_dead_symbols(self):
        from screen_mirroring_capture.ui import controls, widgets
        from screen_mirroring_capture.ui.main_window import MainWindow

        # Dead widgets and dead methods must be removed
        for dead in ("ContinuousSegment", "ModeChip", "RunNoteLabel"):
            self.assertFalse(hasattr(controls, dead), f"{dead} should be removed from ui.controls")
            self.assertFalse(hasattr(widgets, dead), f"{dead} should be removed from ui.widgets")
        self.assertFalse(hasattr(MainWindow, "_edit_ports_dialog"))

        # Active widgets remain identical across ui.controls and ui.widgets
        for name in (
            "StartButton",
            "IconButton",
            "RoundButton",
            "ProtocolChip",
            "ToggleSwitch",
            "PlayerIconButton",
            "AddPlayerButton",
            "FlowLayout",
            "PlayerFlowArea",
            "WheelSelector",
            "CardFrame",
            "SegmentedToggle",
            "LogBadgeBar",
            "SeamSplitter",
            "ToastOverlay",
            "OverlayScrollBar",
            "install_overlay_scrollbar",
            "StreamInfoBar",
        ):
            self.assertIs(getattr(controls, name), getattr(widgets, name))

    def test_main_window_wires_controllers_cleanly(self):
        from screen_mirroring_capture.ui.controllers import (
            CaptureController,
            DockManager,
            PlayerBarController,
        )
        from screen_mirroring_capture.ui.main_window import MainWindow

        win = MainWindow()
        try:
            self.assertIsInstance(win._dock_manager, DockManager)
            self.assertIsInstance(win._capture_ctrl, CaptureController)
            self.assertIsInstance(win._player_bar_ctrl, PlayerBarController)
            self.assertIs(win._dock_manager._w, win)
            self.assertIs(win._capture_ctrl._w, win)
            self.assertIs(win._player_bar_ctrl._w, win)
            # Property & controller delegation check
            self.assertIn(win._popup_panel_kind, ("queue", "log"))
            self.assertFalse(win.is_queue_window_visible)
            self.assertIsInstance(win._player_bar_ctrl.current_player_button_names(), list)
        finally:
            win.close()
            win.deleteLater()
            QCoreApplication.processEvents()

    def test_stream_info_bar_borderless_button_and_responsive_position(self):
        from PySide6.QtGui import QPixmap

        from screen_mirroring_capture.ui.widgets.overlay import StreamInfoBar

        bar = StreamInfoBar()
        try:
            # 1) Single-line fit: button sits at far right edge, vertically centered
            bar.setText("1080p · H.264 · 60fps")
            bar.resize(360, bar.heightForWidth(360))
            bar.show()
            QCoreApplication.processEvents()
            layout, line_count, req_h, btn_pos = bar._build_layout(360, actual_h=bar.height())
            self.assertEqual(line_count, 1)
            self.assertEqual(bar.record_button.pos(), btn_pos)
            expected_right_x = 360 - bar.BTN_PAD_R - bar.BTN_SIZE
            self.assertEqual(btn_pos.x(), expected_right_x)
            self.assertGreaterEqual(btn_pos.y(), 0)
            self.assertLessEqual(btn_pos.y() + bar.BTN_SIZE, bar.height())

            # 2) Multi-line wrap: button moves to the end of the last line (not pinned at top-right)
            bar.setText("1920x1080 · H.264 · AAC · 60fps · 8.5Mbps · HLS")
            narrow_w = 180
            multi_h = bar.heightForWidth(narrow_w)
            bar.resize(narrow_w, multi_h)
            QCoreApplication.processEvents()
            layout2, line_count2, req_h2, btn_pos2 = bar._build_layout(narrow_w, actual_h=bar.height())
            self.assertGreaterEqual(line_count2, 2)
            self.assertGreater(multi_h, req_h)
            self.assertEqual(bar.record_button.pos(), btn_pos2)
            # Button stays right-aligned on the last line (or below it if full), never on line 0
            max_btn_x = narrow_w - bar.BTN_PAD_R - bar.BTN_SIZE
            self.assertEqual(btn_pos2.x(), max_btn_x)
            self.assertGreater(btn_pos2.y(), int(layout2.lineAt(0).position().y()))
            self.assertLessEqual(btn_pos2.x() + bar.BTN_SIZE, narrow_w)
            self.assertLessEqual(btn_pos2.y() + bar.BTN_SIZE, bar.height())

            # 3) Borderless paintEvent renders cleanly and hover visibly changes output
            rendered = {}
            for key, enabled, hovered, pressed in (
                ("normal", True, False, False),
                ("hover", True, True, False),
                ("pressed", True, True, True),
                ("disabled", False, False, False),
            ):
                bar.set_record_enabled(enabled)
                bar.record_button._hovered = hovered
                bar.record_button._pressed = pressed
                pix = QPixmap(bar.record_button.size())
                pix.fill(Qt.transparent)
                bar.record_button.render(pix)
                self.assertFalse(pix.isNull())
                rendered[key] = pix.toImage()
            self.assertNotEqual(rendered["normal"], rendered["hover"])
            self.assertNotEqual(rendered["hover"], rendered["pressed"])
        finally:
            bar.close()
            bar.deleteLater()
            QCoreApplication.processEvents()

    def test_stream_list_three_tabs_labels_and_recorded_filter(self):
        sl = StreamListPanel()
        try:
            q_items = [{"uid": "q1", "url": _test_stream("live1.m3u8"), "remark": "直播1"}]
            h_items = [
                {"id": 1, "url": _test_stream("h1.m3u8"), "remark": "未录", "recorded": False, "output": None},
                {
                    "id": 2,
                    "url": _test_stream("h2.m3u8"),
                    "remark": "已录",
                    "recorded": True,
                    "output": r"C:\Videos\clip_demo.mp4",
                },
            ]
            sl.set_data(
                queue_items=q_items,
                history_items=h_items,
                selected_url="",
                player_names=["PotPlayer"],
                ipc_mode="append-play",
            )
            self.assertEqual(sl._tabs._buttons["queue"].text(), "本次 (1)")
            self.assertEqual(sl._tabs._buttons["history"].text(), "历史 (2)")
            self.assertEqual(sl._tabs._buttons["recorded"].text(), "录制 (1)")

            # Switch to recorded tab: only recorded=True items appear, search matches output filename
            sl._tabs.set_current("recorded", emit=True)
            self.assertEqual(sl.visible_count(), 1)
            self.assertEqual(sl._model.item_at(0)["id"], 2)
            self.assertTrue(sl._btn_ipc.isHidden())
            self.assertTrue(sl._btn_dedupe.isHidden())
            self.assertFalse(sl._search.isHidden())

            sl._search.setText("clip_demo")
            sl._search_timer.stop()
            sl._rebuild_rows()
            self.assertEqual(sl.visible_count(), 1)

            sl._search.setText("not_found_xyz")
            sl._search_timer.stop()
            sl._rebuild_rows()
            self.assertEqual(sl.visible_count(), 0)
            self.assertIn("暂无匹配的录制记录", sl._empty_label.text())

            # Clear button on recorded tab emits clearRecordedRequested instead of clearRequested
            clear_rec_hits = []
            clear_hist_hits = []
            sl.clearRecordedRequested.connect(lambda: clear_rec_hits.append(True))
            sl.clearRequested.connect(lambda is_h: clear_hist_hits.append(is_h))
            sl._btn_clear.click()
            self.assertEqual(clear_rec_hits, [True])
            self.assertEqual(clear_hist_hits, [])
        finally:
            sl.close()
            sl.deleteLater()
            QCoreApplication.processEvents()

    def test_recorded_tooltip_local_play_and_missing_file_reaction(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from screen_mirroring_capture.ui.main_window import MainWindow
        from screen_mirroring_capture.ui.stream_list import (
            DISPLAY_SUB_ROLE,
            DISPLAY_TITLE_ROLE,
            FILE_MISSING_ROLE,
            format_item_tooltip,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            local_file = Path(tmpdir) / "saved_demo.mp4"
            local_file.write_bytes(b"fake-mp4")
            pending_file = Path(tmpdir) / "queued_next.mp4"
            item = {
                "id": 99,
                "url": _test_stream("origin.m3u8"),
                "remark": "测试录制",
                "time": "2026-12-28 18:24:58",
                "resolution": "1280x720",
                "duration": "02:04",
                "recorded": True,
                "output": str(local_file),
            }
            pending_item = {
                "uid": f"pending:0:{pending_file}",
                "url": _test_stream("queued.m3u8"),
                "remark": "排队流",
                "duration": "01:30",
                "pending": True,
                "recorded": False,
                "output": str(pending_file),
            }

            # Tooltip shows local path, stream info, timestamp, and puts URL on the last line
            tip_ok = format_item_tooltip(item)
            tip_lines = tip_ok.splitlines()
            self.assertIn(f"本地：{local_file}", tip_ok)
            self.assertIn("流信息：1280x720 · 02:04", tip_ok)
            self.assertNotIn("不存在", tip_ok)
            self.assertEqual(tip_lines[-1], item["url"])

            sl = StreamListPanel()
            win = MainWindow()
            try:
                sl._tabs.set_current("recorded", emit=True)
                sl.set_data(
                    queue_items=[],
                    history_items=[item],
                    selected_url="",
                    player_names=["PotPlayer"],
                    ipc_mode="append-play",
                    pending_recordings=[pending_item],
                )
                self.assertEqual(sl._tabs._buttons["recorded"].text(), "录制 (2)")
                # Pending recording is shown in its own dedicated box above the list
                self.assertFalse(sl.pending_strip.isHidden())
                self.assertEqual(sl._lbl_pending_header.text(), "待录制 (1)")
                self.assertEqual(sl._pending_items_lay.count(), 1)
                pending_card = sl._pending_items_lay.itemAt(0).widget()
                self.assertEqual(pending_card.objectName(), "PendingRecCard")
                from PySide6.QtWidgets import QLabel as _QLabel
                from PySide6.QtWidgets import QProgressBar as _QProgressBar
                pending_labels = [lbl.text() for lbl in pending_card.findChildren(_QLabel)]
                self.assertTrue(any("queued_next.mp4" in t for t in pending_labels))
                self.assertTrue(any("等待录制" in t for t in pending_labels))
                self.assertEqual(len(pending_card.findChildren(_QProgressBar)), 1)
                self.assertIn("状态：待录制", pending_card.toolTip())
                self.assertEqual(pending_card.toolTip().splitlines()[-1], pending_item["url"])

                # Row 0 of the recorded list view shows filename as card title
                idx = sl._model.index(0, 0)
                self.assertFalse(bool(idx.data(FILE_MISSING_ROLE)))
                self.assertEqual(str(idx.data(DISPLAY_TITLE_ROLE)), "saved_demo.mp4")
                self.assertNotIn("文件缺失", str(idx.data(DISPLAY_SUB_ROLE)))

                # History tab keeps the stream URL/remark as title rather than the recorded filename
                sl.switch_to_tab("history")
                hist_idx = sl._model.index(0, 0)
                self.assertNotEqual(str(hist_idx.data(DISPLAY_TITLE_ROLE)), "saved_demo.mp4")
                self.assertEqual(str(hist_idx.data(DISPLAY_TITLE_ROLE)), "测试录制")
                sl.switch_to_tab("recorded")

                # Existing file: on_list_item_play dispatches the local file path directly
                win._config["players"] = {"PotPlayer": {"path": "PotPlayerMini64.exe"}}
                with patch.object(win._player_bar_ctrl, "play_single_url", return_value=True) as mock_play:
                    win._capture_ctrl.on_list_item_play(item)
                    mock_play.assert_called_once_with("PotPlayer", str(local_file))

                # Delete the local file -> live tooltip/row status and playback reaction must update
                local_file.unlink()
                tip_missing = format_item_tooltip(item)
                self.assertIn(f"本地：{local_file}（文件不存在或已移动）", tip_missing)
                self.assertTrue(bool(idx.data(FILE_MISSING_ROLE)))
                self.assertIn("文件缺失", str(idx.data(DISPLAY_SUB_ROLE)))
                self.assertIn("不存在", str(idx.data(Qt.ToolTipRole)))

                # Missing file + user declines fallback -> do not call play_single_url
                with (
                    patch("screen_mirroring_capture.ui.main_window.ask_yes_no", return_value=False) as mock_ask,
                    patch.object(win._player_bar_ctrl, "play_single_url", return_value=True) as mock_play,
                ):
                    win._capture_ctrl.on_list_item_play(item)
                    mock_ask.assert_called_once()
                    mock_play.assert_not_called()

                # Missing file + user accepts fallback -> play original online URL
                with (
                    patch("screen_mirroring_capture.ui.main_window.ask_yes_no", return_value=True) as mock_ask,
                    patch.object(win._player_bar_ctrl, "play_single_url", return_value=True) as mock_play,
                ):
                    win._capture_ctrl.on_list_item_play(item)
                    mock_ask.assert_called_once()
                    mock_play.assert_called_once_with("PotPlayer", item["url"])

                # open_recorded_item reacts with toast when file is deleted
                with (
                    patch.object(win._player_bar_ctrl, "_reveal_recorded_path", return_value=True),
                    patch.object(win._toast, "show_message") as mock_toast,
                ):
                    win._player_bar_ctrl.open_recorded_item(item)
                    mock_toast.assert_called_once_with("本地文件已删除或移动，已打开所在目录")
            finally:
                sl.close()
                sl.deleteLater()
                win.close()
                win.deleteLater()
                QCoreApplication.processEvents()

    def test_recording_strip_hosted_in_recorded_tab_and_dismissible(self):
        from unittest.mock import patch

        from screen_mirroring_capture.ui.main_window import MainWindow
        from screen_mirroring_capture.ui.theme import ACCENT, ERROR, WARNING
        from screen_mirroring_capture.ui.widgets.buttons import IconButton

        win = MainWindow()
        try:
            # Hosted inside StreamListPanel, no longer inside _hero_card
            self.assertIs(win._rec_strip, win._stream_list.rec_strip)
            self.assertTrue(win._stream_list.isAncestorOf(win._rec_strip))
            self.assertFalse(win._hero_card.isAncestorOf(win._rec_strip))
            self.assertTrue(win._rec_strip.isHidden())
            self.assertIsInstance(win._btn_pause_rec, IconButton)
            self.assertIsInstance(win._btn_stop_rec, IconButton)

            # Starting recording switches to "recorded" tab, shows name on line 1, and shows pause/stop icons
            win._stream_list.switch_to_tab("queue")
            win._player_bar_ctrl._show_recording_strip(r"C:\Videos\live_rec.mp4", 60.0)
            self.assertEqual(win._stream_list._tab, "recorded")
            self.assertFalse(win._rec_strip.isHidden())
            self.assertEqual(win._lbl_rec_name.text(), "live_rec.mp4")
            self.assertFalse(win._btn_pause_rec.isHidden())
            self.assertFalse(win._btn_stop_rec.isHidden())
            self.assertTrue(win._btn_open_rec_dir.isHidden())
            self.assertTrue(win._stream_list.btn_dismiss_rec.isHidden())

            # Pause toggle updates glyph, progress color, and label prefix
            win._lbl_rec_info.setText("录制中 · 01:00 · 2.00 MB / 4.00 MB · 1.00 MB/s · 50%")
            with patch.object(win._recorder_service, "toggle_pause", side_effect=[True, False]):
                win._player_bar_ctrl.toggle_pause_recording()
                self.assertEqual(win._btn_pause_rec._glyph, "play")
                self.assertIn(WARNING, win._rec_progress.styleSheet())
                self.assertTrue(win._lbl_rec_info.text().startswith("已暂停"))
                win._player_bar_ctrl.toggle_pause_recording()
                self.assertEqual(win._btn_pause_rec._glyph, "pause")
                self.assertIn(ACCENT, win._rec_progress.styleSheet())
                self.assertTrue(win._lbl_rec_info.text().startswith("录制中"))

            self.assertEqual(win._btn_pause_rec.width(), 26)
            self.assertEqual(win._btn_pause_rec.height(), 26)
            self.assertEqual(win._btn_pause_rec._icon_size, 16)
            self.assertEqual(win._btn_stop_rec.width(), 26)
            self.assertEqual(win._btn_stop_rec.height(), 26)
            self.assertEqual(win._btn_stop_rec._icon_size, 16)
            from screen_mirroring_capture.services.recorder_service import RecorderService
            from screen_mirroring_capture.storage import DEFAULT_MAX_CONCURRENT_RECORDINGS
            self.assertEqual(DEFAULT_MAX_CONCURRENT_RECORDINGS, 1)
            self.assertEqual(RecorderService().max_concurrent, 1)

            # SettingsFlyout hosts max_concurrent_recordings stepper (default 1)
            from screen_mirroring_capture.ui.flyout import SettingsFlyout
            fly = SettingsFlyout(
                {"set_max_concurrent": win._set_max_concurrent_recordings},
                {"max_concurrent_recordings": 1, "max_concurrent_limit": 6},
                win,
            )
            self.assertEqual(fly.max_concurrent_row.value, 1)
            orig_conc = win._recorder_service.max_concurrent
            fly.max_concurrent_row.set_value(3)
            self.assertEqual(win._config.get("max_concurrent_recordings"), 3)
            self.assertEqual(win._recorder_service.max_concurrent, 3)
            fly.close()
            win._set_max_concurrent_recordings(orig_conc)

            # ask_stop_recording defaults chk_delete to checked
            from PySide6.QtWidgets import QCheckBox

            from screen_mirroring_capture.ui.dialogs import FramelessDialog, ask_stop_recording
            checked_seen: list[bool] = []

            def _fake_exec(dlg_self: FramelessDialog) -> int:
                chks = dlg_self.findChildren(QCheckBox)
                checked_seen.extend(c.isChecked() for c in chks)
                return FramelessDialog.Rejected

            with patch.object(FramelessDialog, "exec", _fake_exec):
                confirmed, delete_file = ask_stop_recording(win, "demo.mp4", pending_count=1)
            self.assertEqual((confirmed, delete_file), (False, False))
            self.assertEqual(checked_seen, [True])

            # Stop confirmation dialog: cancel does nothing, confirm forwards delete_file
            with (
                patch(
                    "screen_mirroring_capture.ui.controllers.player_bar_controller.ask_stop_recording",
                    return_value=(False, False),
                ) as mock_ask,
                patch.object(win._recorder_service, "stop_async", return_value=True) as mock_stop,
            ):
                win._player_bar_ctrl.stop_recording()
                mock_ask.assert_called_once()
                mock_stop.assert_not_called()

            with (
                patch(
                    "screen_mirroring_capture.ui.controllers.player_bar_controller.ask_stop_recording",
                    return_value=(True, True),
                ) as mock_ask,
                patch.object(win._recorder_service, "stop_async", return_value=True) as mock_stop,
            ):
                win._player_bar_ctrl.stop_recording()
                mock_ask.assert_called_once()
                mock_stop.assert_called_once_with(clear_queue=False, delete_file=True)

            # Switching to other tabs hides banner; switching back restores it
            win._stream_list.switch_to_tab("history")
            self.assertTrue(win._rec_strip.isHidden())
            win._stream_list.switch_to_tab("recorded")
            self.assertFalse(win._rec_strip.isHidden())

            # Hide per-row record action only in "recorded" tab while recording is active;
            # "queue" and "history" keep their record button so users can enqueue streams.
            from PySide6.QtCore import QRect
            sl_actions_active = win._stream_list._list_view._delegate.action_rects(
                QRect(0, 0, 420, 56), True, "recorded", hide_record=True
            )
            self.assertNotIn("record", [spec.key for spec, _r in sl_actions_active])
            sl_actions_queue_active = win._stream_list._list_view._delegate.action_rects(
                QRect(0, 0, 420, 56), False, "queue", hide_record=True
            )
            self.assertIn("record", [spec.key for spec, _r in sl_actions_queue_active])
            sl_actions_hist_active = win._stream_list._list_view._delegate.action_rects(
                QRect(0, 0, 420, 56), True, "history", hide_record=True
            )
            self.assertIn("record", [spec.key for spec, _r in sl_actions_hist_active])
            sl_actions_idle = win._stream_list._list_view._delegate.action_rects(
                QRect(0, 0, 420, 56), True, "recorded", hide_record=False
            )
            self.assertNotIn("record", [spec.key for spec, _r in sl_actions_idle])

            # Duplicate recorded URLs without uid highlight at most one row
            dup_url = _test_stream("dup.m3u8")
            win._stream_list.set_data(
                queue_items=[],
                history_items=[
                    {"id": 1, "url": dup_url, "recorded": True, "output": r"C:\v\a.mp4"},
                    {"id": 2, "url": dup_url, "recorded": True, "output": r"C:\v\b.mp4"},
                    {"id": 3, "url": dup_url, "recorded": True, "output": r"C:\v\c.mp4"},
                ],
                selected_url=dup_url,
                selected_uid="",
                player_names=[],
                ipc_mode="append-play",
            )
            selected_count = sum(
                1 for r in range(win._stream_list._model.rowCount()) if win._stream_list._model.is_row_selected(r)
            )
            self.assertEqual(selected_count, 1)

            # Finished (ok=True) auto-hides the banner so the completed recording
            # appears cleanly as a standard card inside the recorded list.
            win._player_bar_ctrl.on_record_finished(True, "录制完成 · live_rec.mp4 (2.0 MB)", r"C:\Videos\live_rec.mp4")
            self.assertTrue(win._btn_pause_rec.isHidden())
            self.assertTrue(win._btn_stop_rec.isHidden())
            self.assertTrue(win._stream_list.btn_dismiss_rec.isHidden())
            self.assertTrue(win._rec_strip.isHidden())

            # Error state keeps the banner visible with ERROR red & dismiss button
            win._player_bar_ctrl.on_record_finished(False, "录制失败", "")
            self.assertFalse(win._rec_strip.isHidden())
            self.assertIn(ERROR, win._rec_progress.styleSheet())
            self.assertFalse(win._stream_list.btn_dismiss_rec.isHidden())

            # Dismiss hides the error banner cleanly
            win._stream_list.btn_dismiss_rec.click()
            self.assertTrue(win._rec_strip.isHidden())
        finally:
            win.close()
            win.deleteLater()
            QCoreApplication.processEvents()


if __name__ == "__main__":
    unittest.main()
