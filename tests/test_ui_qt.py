"""Automated Qt UI tests for the PySide6 Media Stream Workbench."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication

from screen_mirroring_capture import storage
from screen_mirroring_capture.ui.controls import (
    LogBadgeBar,
    ProtocolChip,
    SegmentedToggle,
    StartButton,
    ToggleSwitch,
    WheelSelector,
)
from screen_mirroring_capture.ui.dialogs import PlayerDialog, PortsDialog, RecordDialog
from screen_mirroring_capture.ui.flyout import SettingsFlyout
from screen_mirroring_capture.ui.log_panel import LogPanel
from screen_mirroring_capture.ui.main_window import MainWindow
from screen_mirroring_capture.ui.stream_list import StreamListPanel
from screen_mirroring_capture.ui.theme import build_app_stylesheet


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
        sl.set_data(
            queue_items=[
                {"url": "https://a.test/live1.m3u8", "remark": "CCTV", "time": "10:01", "info_str": "1080p"},
                {"url": "https://b.test/live2.flv", "remark": "Music", "time": "10:02", "info_str": "720p"},
            ],
            history_items=[
                {"url": "https://c.test/vod.mp4", "remark": "Movie", "time": "09:00", "info_str": "4K"},
                {"url": "https://d.test/news.m3u8", "remark": "News", "time": "09:10", "info_str": "720p"},
            ],
            selected_url="https://a.test/live1.m3u8",
            player_names=["PotPlayer"],
            ipc_mode="append-play",
        )
        # Queue tab has 2 items (+ 1 trailing stretch)
        self.assertEqual(sl._rows_lay.count() - 1, 2)
        sl._tabs.set_current("history")
        sl._on_tab_changed("history")
        self.assertEqual(sl._rows_lay.count() - 1, 2)
        sl._search.setText("movie")
        self.assertEqual(sl._rows_lay.count() - 1, 1)
        sl.deleteLater()


class TestMainWindowAndDialogs(unittest.TestCase):
    """Integration smoke tests for MainWindow, Flyout, and modal dialogs."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _get_qapp()

    def test_main_window_lifecycle_responsive_and_capture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_file = tmp_path / "config.json"
            hist_file = tmp_path / "history.json"
            log_dir = tmp_path / "logs"

            with (
                mock.patch.object(storage, "CONFIG_FILE", cfg_file),
                mock.patch.object(storage, "HISTORY_FILE", hist_file),
                mock.patch.object(storage, "LOG_DIR", log_dir),
                mock.patch("screen_mirroring_capture.ui.main_window.MainWindow._probe_url_async"),
                mock.patch("screen_mirroring_capture.ui.dialogs._get_duration", return_value=(None, "")),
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
                url = "https://example.com/live/stream.m3u8"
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

                # Clean shutdown
                w._force_quit = True
                w.close()
                QCoreApplication.processEvents()


if __name__ == "__main__":
    unittest.main()
