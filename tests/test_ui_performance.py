"""Milestone D regression tests: zero UI-thread stat() on paint, incremental LogPanel, virtualized MiniCaptureWindow."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, Qt  # noqa: E402
from PySide6.QtGui import QColor  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from screen_mirroring_capture import storage  # noqa: E402
from screen_mirroring_capture.log_system import AsyncSessionLogger  # noqa: E402
from screen_mirroring_capture.services import RecordJobEvent  # noqa: E402
from screen_mirroring_capture.ui.log_panel import LogPanel, QtLogHandler  # noqa: E402
from screen_mirroring_capture.ui.main_window import MainWindow  # noqa: E402
from screen_mirroring_capture.ui.mini_window import MiniCaptureWindow  # noqa: E402
from screen_mirroring_capture.ui.state import WorkbenchState, format_stream_summary  # noqa: E402
from screen_mirroring_capture.ui.stream_list import (  # noqa: E402
    DISPLAY_SUB_ROLE,
    DISPLAY_TITLE_ROLE,
    FILE_MISSING_ROLE,
    HAS_REMARK_ROLE,
    StreamListPanel,
)
from screen_mirroring_capture.ui.widgets.buttons import IconButton  # noqa: E402


class TestMilestoneDUIPerformanceAndQuality(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def test_stream_list_model_executes_zero_sync_is_file_on_paint_roles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec_file = Path(tmp) / "recorded_clip.mp4"
            rec_file.write_bytes(b"video")

            sl = StreamListPanel()
            try:
                sl._tabs.set_current("recorded", emit=True)
                items = [
                    {
                        "id": i + 1,
                        "url": f"https://cdn.example.test/live_{i}.m3u8",
                        "recorded": True,
                        "output": str(rec_file),
                        "remark": f"录制 {i}",
                        "time": "2026-12-29 01:00:00",
                    }
                    for i in range(50)
                ]
                sl.set_data(
                    queue_items=[],
                    history_items=items,
                    selected_url="",
                    player_names=["mpv"],
                    ipc_mode="append-play",
                )
                # Pump briefly so background probe settles
                time.sleep(0.05)
                QCoreApplication.processEvents()

                # Querying all 5 paint/tooltip roles across 50 rows must perform ZERO Path.is_file() syscalls
                with mock.patch.object(Path, "is_file", side_effect=AssertionError("sync Path.is_file on UI thread!")):
                    for row in range(50):
                        idx = sl._model.index(row, 0)
                        _ = idx.data(DISPLAY_TITLE_ROLE)
                        _ = idx.data(DISPLAY_SUB_ROLE)
                        _ = idx.data(HAS_REMARK_ROLE)
                        _ = idx.data(FILE_MISSING_ROLE)
                        _ = idx.data(Qt.ItemDataRole.ToolTipRole)
            finally:
                sl._model._file_status_cache.shutdown()
                sl.close()
                sl.deleteLater()
                QCoreApplication.processEvents()

    def test_log_panel_incremental_counters_and_eviction(self) -> None:
        panel = LogPanel(verbose=True)
        try:
            with mock.patch.object(
                panel,
                "_sync_counts_for_entries",
                side_effect=AssertionError("append_batch must not run O(N) full recount"),
            ):
                panel.append_batch(
                    [
                        ("01:00:00 [ERROR] [a] err1", "ERROR"),
                        ("01:00:01 [WARNING] [a] warn1", "WARNING"),
                        ("01:00:02 [INFO] [a] info1", "INFO"),
                    ]
                )
            self.assertEqual(panel._counts, {"ERROR": 1, "WARNING": 1, "INFO": 1})

            # Switching verbose mode recalculates accurately
            panel.set_verbose(False)
            self.assertEqual(panel._counts["ERROR"], 1)
            self.assertEqual(panel._counts["WARNING"], 1)
        finally:
            panel.close()
            panel.deleteLater()
            QCoreApplication.processEvents()

    def test_icon_button_set_color_and_mini_window_virtualized_1000_items(self) -> None:
        btn = IconButton("queue_on", color="#112233")
        try:
            btn.set_color("#445566")
            self.assertEqual(btn._color, QColor("#445566"))
            btn.set_hover_color("#778899")
            self.assertEqual(btn._hover_color, QColor("#778899"))
        finally:
            btn.deleteLater()

        mini = MiniCaptureWindow()
        try:
            history = [
                {
                    "id": i + 1,
                    "url": f"https://cdn.example.test/s_{i}.m3u8",
                    "remark": f"流 {i}",
                    "resolution": "1920x1080",
                    "duration": "05:00",
                }
                for i in range(1000)
            ]
            t0 = time.perf_counter()
            mini.set_drawer_expanded(True)
            mini.sync_list_data(queue_items=[], history_items=history, selected_url="", selected_uid="")
            mini._switch_tab("history")
            QCoreApplication.processEvents()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

            self.assertEqual(mini._list_model.rowCount(), 1000)
            self.assertLess(elapsed_ms, 500.0)
            # Clicking row 0 emits itemSelected with the newest history item (reversed)
            selected: list[tuple[str, dict]] = []
            mini.itemSelected.connect(lambda tab, it: selected.append((tab, it)))
            mini._on_list_item_clicked(mini._list_model.index(0, 0))
            self.assertEqual(len(selected), 1)
            self.assertEqual(selected[0][0], "history")
            self.assertEqual(selected[0][1]["id"], 1000)
        finally:
            mini.close()
            mini.deleteLater()
            QCoreApplication.processEvents()

    def test_state_helpers_and_no_sys_modules_reflection_in_controllers(self) -> None:
        st = WorkbenchState()
        self.assertFalse(st.running)
        summary = format_stream_summary(
            {
                "resolution": "1920x1080",
                "fps": "60.00 fps",
                "video_codec": "H264 (High)",
                "audio_codec": "AAC",
                "bitrate": "3500 kbps",
                "duration": "10:00",
            }
        )
        self.assertIn("1920x1080", summary)
        self.assertIn("60.00 fps", summary)
        self.assertIn("10:00", summary)
        self.assertEqual(format_stream_summary({"error": "探测超时"}), "无法探测：探测超时")
        self.assertEqual(format_stream_summary({}), "视频流")

        ctrl_dir = Path(__file__).resolve().parent.parent / "screen_mirroring_capture" / "ui" / "controllers"
        for fname in ("capture_controller.py", "player_bar_controller.py"):
            src = (ctrl_dir / fname).read_text(encoding="utf-8")
            self.assertNotIn("sys.modules", src, f"sys.modules reflection still in {fname}")
            self.assertNotIn("def _mw(", src, f"_mw() helper still in {fname}")

    def test_qt_log_handler_uses_async_session_logger_and_lazy_history_loading(self) -> None:
        import logging

        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "logs"
            sessions_dir = log_dir / "sessions"
            sessions_dir.mkdir(parents=True, exist_ok=True)
            archived = sessions_dir / "session_2026-12-29_01-00-00.log"
            archived.write_text("01:00:00 [INFO] [app] 启动监听\n01:00:01 [ERROR] [app] 测试错误\n", encoding="utf-8")

            with (
                mock.patch("screen_mirroring_capture.storage.LOG_DIR", log_dir),
                mock.patch("screen_mirroring_capture.ui.log_panel.LOG_DIR", log_dir),
            ):
                handler = QtLogHandler(flush_interval_ms=50)
                try:
                    rec = logging.LogRecord("test", logging.INFO, __file__, 1, "async pipeline line", (), None)
                    handler.emit(rec)
                    self.assertIsInstance(handler._async_logger, AsyncSessionLogger)
                    handler.flush_ui()
                    self.assertIn("async pipeline line", handler.log_file.read_text(encoding="utf-8"))
                finally:
                    handler.close()

                # Lazy session scan must not read session file contents upfront
                panel = LogPanel(verbose=True)
                try:
                    with mock.patch.object(Path, "read_text", side_effect=AssertionError("lazy load must not read_text")):
                        panel._on_tab_changed("history")
                    self.assertEqual(len(panel._history_sessions), 1)
                    self.assertFalse(panel._history_sessions[0]["loaded"])
                    self.assertEqual(panel._history_sessions[0]["lines"], [])

                    # Clicking the session loads lines on demand
                    item = panel._history_list.item(0)
                    self.assertIsNotNone(item)
                    assert item is not None
                    panel._on_history_session_clicked(item)
                    self.assertTrue(panel._history_sessions[0]["loaded"])
                    self.assertEqual(len(panel._history_sessions[0]["lines"]), 2)
                finally:
                    panel.close()
                    panel.deleteLater()
                    QCoreApplication.processEvents()

    def test_main_window_state_and_record_job_event_routing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.json"
            hist_file = Path(tmp) / "history.json"
            log_dir = Path(tmp) / "logs"
            with (
                mock.patch.object(storage, "CONFIG_FILE", cfg_file),
                mock.patch.object(storage, "HISTORY_FILE", hist_file),
                mock.patch.object(storage, "LOG_DIR", log_dir),
                mock.patch("screen_mirroring_capture.ui.log_panel.LOG_DIR", log_dir),
                mock.patch("screen_mirroring_capture.ui.main_window.LOG_DIR", log_dir),
                mock.patch("screen_mirroring_capture.ui.main_window.MainWindow._probe_url_async"),
                mock.patch("screen_mirroring_capture.ui.main_window.MainWindow._refresh_adapters_data"),
            ):
                win = MainWindow()
                try:
                    # Single source of truth via WorkbenchState
                    win._running = True
                    win._current_url = "https://cdn.example.test/live.m3u8"
                    win._current_remark = "测试流"
                    self.assertTrue(win.state.running)
                    self.assertEqual(win.state.current_url, "https://cdn.example.test/live.m3u8")
                    self.assertEqual(win.state.current_remark, "测试流")

                    # RecordJobEvent drives banner and extra active jobs by immutable job_id
                    ctrl = win._player_bar_ctrl
                    ctrl._bind_started_job("job-1", str(Path(tmp) / "a.mp4"), 60.0)
                    ctrl._bind_started_job("job-2", str(Path(tmp) / "b.mp4"), 120.0)
                    ctrl.on_record_job_event(
                        RecordJobEvent(
                            job_id="job-1",
                            output=str(Path(tmp) / "a.mp4"),
                            state="progress",
                            text="录制中 00:10",
                            pct=16,
                        )
                    )
                    self.assertEqual(win._lbl_rec_info.text(), "录制中 00:10")
                    self.assertEqual(win._rec_progress.value(), 16)

                    ctrl.on_record_job_event(
                        RecordJobEvent(
                            job_id="job-2",
                            output=str(Path(tmp) / "b.mp4"),
                            state="progress",
                            text="录制中 00:20",
                            pct=17,
                        )
                    )
                    self.assertTrue(win._stream_list.has_extra_active_job(str(Path(tmp) / "b.mp4")))
                    ctrl.on_record_job_event(
                        RecordJobEvent(job_id="job-1", output=str(Path(tmp) / "a.mp4"), state="paused")
                    )
                    self.assertEqual(win._btn_pause_rec.toolTip(), "继续录制")
                    ctrl.on_record_job_event(
                        RecordJobEvent(job_id="job-1", output=str(Path(tmp) / "a.mp4"), state="resumed")
                    )
                    self.assertEqual(win._btn_pause_rec.toolTip(), "暂停录制")
                finally:
                    win._quitting = True
                    win.close()
                    win.deleteLater()
                    QCoreApplication.processEvents()
                    storage.close_history_db()


if __name__ == "__main__":
    unittest.main()
