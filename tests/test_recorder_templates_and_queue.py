"""Unit tests for Stage 3.4: recording filename templates, lightweight queue, and RecordDialog binding."""

from __future__ import annotations

import io
import os
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from screen_mirroring_capture.services.recorder_service import (
    DEFAULT_RECORD_TEMPLATE,
    RECORD_TEMPLATE_PRESETS,
    RecorderService,
    RecordTask,
    render_record_filename,
)


def _local_stream(path: str) -> str:
    scheme = "http"
    host = "127.0.0.1:9000"
    return f"{scheme}://{host}/{path}"


class _FakeProc:
    """Controllable fake subprocess.Popen for deterministic RecorderService queue tests."""

    def __init__(self, output_path: str, gate: threading.Event | None = None, rc: int = 0) -> None:
        self._output_path = output_path
        self._gate = gate
        self._rc = rc
        self._done = False
        self.stdin = io.StringIO()
        self.stderr = self._iter_stderr()

    def _iter_stderr(self):
        if self._gate is not None:
            self._gate.wait(timeout=5.0)
        yield "frame=   10 fps= 25 q=-1.0 size=     128kB time=00:00:02.00 bitrate= 512.0kbits/s speed=1.0x\n"
        if self._rc == 0:
            Path(self._output_path).write_bytes(b"fake-media-bytes")

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        self._done = True
        return self._rc

    def poll(self) -> int | None:
        return self._rc if self._done else None

    def terminate(self) -> None:
        self._done = True
        if self._gate is not None:
            self._gate.set()

    def kill(self) -> None:
        self.terminate()


class TestRecordFilenameTemplate(unittest.TestCase):
    def test_all_placeholders_render_accurately(self) -> None:
        fixed = datetime(2026, 12, 26, 9, 8, 7)
        name = render_record_filename(
            "{date}_{time}_{datetime}_{proto}_{remark}_{res}",
            remark="晚间直播",
            resolution="1920x1080",
            proto="hls",
            now=fixed,
        )
        self.assertEqual(name, "20261226_090807_20261226_090807_hls_晚间直播_1920x1080")

    def test_sanitizes_windows_illegal_chars_traversal_reserved_and_length(self) -> None:
        fixed = datetime(2026, 12, 26, 10, 20, 30)

        # Path traversal and illegal Windows filename characters
        traversal = render_record_filename(
            "../../{remark}/..\\{res}",
            remark='a<b>c:d"e/f\\g|h?i*j\x01k',
            resolution="../1080p",
            now=fixed,
        )
        self.assertNotIn("..", traversal)
        self.assertNotIn("/", traversal)
        self.assertNotIn("\\", traversal)
        for bad in '<>:"|?*\x01':
            self.assertNotIn(bad, traversal)
        self.assertIn("1080p", traversal)

        # Windows reserved device names must be neutralized
        reserved = render_record_filename("{remark}", remark="CON", now=fixed)
        self.assertNotEqual(reserved.upper(), "CON")
        self.assertTrue(reserved.startswith("recording_"))

        reserved_com = render_record_filename("com1", now=fixed)
        self.assertNotEqual(reserved_com.upper(), "COM1")
        self.assertTrue(reserved_com.startswith("recording_"))

        # Length clamping
        long_name = render_record_filename(
            "{date}_{remark}",
            remark="A" * 200,
            now=fixed,
            max_length=40,
        )
        self.assertLessEqual(len(long_name), 40)
        self.assertTrue(long_name.startswith("20261226_"))

    def test_missing_unknown_and_malformed_placeholders_fallback_safely(self) -> None:
        fixed = datetime(2026, 12, 26, 11, 22, 33)

        # Missing optional values collapse separators cleanly
        name = render_record_filename("{date}_{remark}_{res}", now=fixed)
        self.assertEqual(name, "20261226")

        # Unknown and unclosed braces do not raise
        name2 = render_record_filename("{date}_{unknown}_{unclosed", now=fixed)
        self.assertEqual(name2, "20261226_unclosed")

        # Completely empty rendered result falls back to default timestamp stem
        empty_res = render_record_filename("{remark}_{res}", remark="///...***", resolution="", now=fixed)
        self.assertEqual(empty_res, "recording_20261226_112233")


class TestRecorderServiceQueue(unittest.TestCase):
    def test_enqueue_runs_tasks_sequentially_in_fifo_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marked: list[tuple[str, str]] = []
            finished: list[tuple[bool, str, str]] = []
            next_started: list[str] = []
            all_done = threading.Event()
            gate1 = threading.Event()

            svc = RecorderService(mark_history_fn=lambda u, o: marked.append((u, o)))

            def fake_popen(cmd, **_kwargs):
                out_path = cmd[-1]
                gate = gate1 if out_path.endswith("job1.mp4") else None
                return _FakeProc(out_path, gate=gate, rc=0)

            def on_finished(ok: bool, msg: str, out: str) -> None:
                finished.append((ok, msg, out))
                if len(finished) == 3:
                    all_done.set()

            t1 = RecordTask(_local_stream("1.m3u8"), str(Path(tmp) / "job1.mp4"), None, "ffmpeg", "job1")
            t2 = RecordTask(_local_stream("2.m3u8"), str(Path(tmp) / "job2.mp4"), None, "ffmpeg", "job2")
            t3 = RecordTask(_local_stream("3.m3u8"), str(Path(tmp) / "job3.mp4"), None, "ffmpeg", "job3")

            started1 = svc.enqueue(
                t1,
                on_progress=lambda _t, _p: None,
                on_finished=on_finished,
                on_next_started=lambda task: next_started.append(Path(task.output).name),
                popen_fn=fake_popen,
            )
            self.assertTrue(started1)
            self.assertTrue(svc.is_recording)

            started2 = svc.enqueue(t2)
            started3 = svc.enqueue(t3)
            self.assertFalse(started2)
            self.assertFalse(started3)
            self.assertEqual(svc.queue_size, 2)
            self.assertEqual([t.remark for t in svc.pending_tasks()], ["job2", "job3"])

            gate1.set()
            self.assertTrue(all_done.wait(timeout=5.0), "Queued recording tasks did not complete in time")
            self.assertEqual([Path(out).name for _, _, out in finished], ["job1.mp4", "job2.mp4", "job3.mp4"])
            self.assertTrue(all(ok for ok, _, _ in finished))
            self.assertEqual(next_started, ["job2.mp4", "job3.mp4"])
            self.assertEqual(svc.queue_size, 0)
            self.assertEqual(len(marked), 3)

    def test_cancel_queued_and_clear_queue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gate = threading.Event()
            done = threading.Event()
            svc = RecorderService(mark_history_fn=lambda _u, _o: None)

            def fake_popen(cmd, **_kwargs):
                return _FakeProc(cmd[-1], gate=gate, rc=0)

            t1 = RecordTask(_local_stream("1.m3u8"), str(Path(tmp) / "a.mp4"), None, "ffmpeg", "a")
            t2 = RecordTask(_local_stream("2.m3u8"), str(Path(tmp) / "b.mp4"), None, "ffmpeg", "b")
            t3 = RecordTask(_local_stream("3.m3u8"), str(Path(tmp) / "c.mp4"), None, "ffmpeg", "c")
            t4 = RecordTask(_local_stream("4.m3u8"), str(Path(tmp) / "d.mp4"), None, "ffmpeg", "d")

            svc.enqueue(t1, on_finished=lambda *_a: done.set(), popen_fn=fake_popen)
            svc.enqueue(t2)
            svc.enqueue(t3)
            svc.enqueue(t4)
            self.assertEqual(svc.queue_size, 3)

            removed_mid = svc.cancel_queued(1)
            self.assertIsNotNone(removed_mid)
            assert removed_mid is not None
            self.assertEqual(removed_mid.remark, "c")
            self.assertEqual([t.remark for t in svc.pending_tasks()], ["b", "d"])

            removed_last = svc.cancel_queued()
            self.assertIsNotNone(removed_last)
            assert removed_last is not None
            self.assertEqual(removed_last.remark, "d")

            cleared = svc.clear_queue()
            self.assertEqual(cleared, 1)
            self.assertEqual(svc.queue_size, 0)
            self.assertIsNone(svc.cancel_queued())

            gate.set()
            self.assertTrue(done.wait(timeout=5.0))

    def test_manual_stop_clears_queue_and_does_not_start_next(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gate = threading.Event()
            done = threading.Event()
            finished: list[str] = []
            next_started: list[str] = []
            svc = RecorderService(mark_history_fn=lambda _u, _o: None)

            def fake_popen(cmd, **_kwargs):
                return _FakeProc(cmd[-1], gate=gate, rc=0)

            def on_finished(_ok: bool, _msg: str, out: str) -> None:
                finished.append(Path(out).name)
                done.set()

            t1 = RecordTask(_local_stream("1.m3u8"), str(Path(tmp) / "first.mp4"), None, "ffmpeg", "first")
            t2 = RecordTask(_local_stream("2.m3u8"), str(Path(tmp) / "second.mp4"), None, "ffmpeg", "second")
            t3 = RecordTask(_local_stream("3.m3u8"), str(Path(tmp) / "third.mp4"), None, "ffmpeg", "third")

            self.assertTrue(
                svc.enqueue(
                    t1,
                    on_finished=on_finished,
                    on_next_started=lambda task: next_started.append(Path(task.output).name),
                    popen_fn=fake_popen,
                )
            )
            self.assertFalse(svc.enqueue(t2))
            self.assertFalse(svc.enqueue(t3))
            self.assertEqual(svc.queue_size, 2)

            # Wait briefly until fake proc is assigned so stop_async acts on it.
            for _ in range(50):
                if svc.proc is not None:
                    break
                threading.Event().wait(0.02)

            stopped = svc.stop_async(clear_queue=True)
            self.assertTrue(stopped)
            self.assertEqual(svc.queue_size, 0)
            gate.set()

            self.assertTrue(done.wait(timeout=5.0))
            threading.Event().wait(0.1)
            self.assertEqual(finished, ["first.mp4"])
            self.assertEqual(next_started, [])
            self.assertEqual(svc.queue_size, 0)


class TestRecordDialogTemplateUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls._app = QApplication.instance() or QApplication([])

    def test_record_dialog_template_switching_and_queue_mode(self) -> None:
        from PySide6.QtWidgets import QWidget

        from screen_mirroring_capture.ui.dialogs import RecordDialog

        parent = QWidget()
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("screen_mirroring_capture.ui.dialogs._get_duration", return_value=(None, "")):
                dlg = RecordDialog(
                    parent,
                    _local_stream("live.m3u8"),
                    tmp,
                    stream_duration=120.0,
                    template=DEFAULT_RECORD_TEMPLATE,
                    remark="测试频道/HD",
                    resolution="1920x1080",
                    proto="hls",
                    is_recording=True,
                )
                try:
                    self.assertEqual(dlg.selected_template, DEFAULT_RECORD_TEMPLATE)
                    self.assertTrue(dlg._name_edit.text().startswith("recording_"))
                    self.assertEqual(dlg._tpl_combo.count(), len(RECORD_TEMPLATE_PRESETS))

                    # Switch template to {date}_{remark}_{res}
                    dlg._tpl_combo.setCurrentText("{date}_{remark}_{res}")
                    self.assertEqual(dlg.selected_template, "{date}_{remark}_{res}")
                    rendered = dlg._name_edit.text()
                    self.assertIn("测试频道_HD", rendered)
                    self.assertIn("1920x1080", rendered)
                    self.assertNotIn("/", rendered)
                finally:
                    dlg.close()
                    parent.close()

    def test_main_window_keeps_record_button_enabled_while_recording_and_clears_queue_on_stop(self) -> None:
        from screen_mirroring_capture import storage as storage_mod
        from screen_mirroring_capture.ui import main_window as mw_mod
        from screen_mirroring_capture.ui.controllers import player_bar_controller as pbc_mod
        from screen_mirroring_capture.ui.dialogs import RecordDialog

        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(storage_mod, "LOG_DIR", Path(tmp) / "logs"),
                mock.patch.object(mw_mod, "_load_config", return_value={}),
                mock.patch.object(mw_mod, "_load_history", return_value=[]),
                mock.patch.object(mw_mod, "_save_config"),
                mock.patch.object(pbc_mod, "_save_config"),
            ):
                w = mw_mod.MainWindow()
                try:
                    stream_url = _local_stream("live.m3u8")
                    w._current_url = stream_url
                    w._recording = True
                    w._sync_hero_state()
                    w._player_bar_ctrl._show_recording_strip(str(Path(tmp) / "cur.mp4"), None)

                    # Record button remains reachable while recording so user can enqueue.
                    self.assertTrue(w._lbl_stream_info.record_button.isEnabled())

                    fake_dlg = mock.MagicMock()
                    fake_dlg.exec.return_value = RecordDialog.Accepted
                    fake_dlg.selected_template = DEFAULT_RECORD_TEMPLATE
                    fake_dlg.result_tuple = (stream_url, str(Path(tmp) / "queued.mp4"), None)
                    fake_dlg_cls = mock.MagicMock(return_value=fake_dlg)
                    fake_dlg_cls.Accepted = RecordDialog.Accepted

                    with (
                        mock.patch.object(pbc_mod, "_find_tool", return_value="ffmpeg"),
                        mock.patch.object(pbc_mod, "RecordDialog", fake_dlg_cls),
                    ):
                        w._player_bar_ctrl.on_record_click()

                    self.assertEqual(w._recorder_service.queue_size, 1)
                    # Active recording banner stays clean (no inline pending count)
                    self.assertNotIn("待录", w._lbl_rec_info.text())
                    # Pending queued item is displayed in its own dedicated box above the list
                    self.assertFalse(w._stream_list.pending_strip.isHidden())
                    self.assertEqual(w._stream_list._lbl_pending_header.text(), "待录制 (1)")
                    self.assertEqual(w._stream_list._pending_items_lay.count(), 1)
                    self.assertEqual(w._stream_list._model.rowCount(), 0)

                    # Manual stop preserves pending queue so queued tasks are unaffected.
                    gate = threading.Event()
                    fake_proc = _FakeProc(str(Path(tmp) / "cur.mp4"), gate=gate, rc=0)
                    w._recorder_service.proc = fake_proc
                    with mock.patch.object(pbc_mod, "ask_stop_recording", return_value=(True, False)):
                        w._player_bar_ctrl.stop_recording()
                    gate.set()

                    self.assertEqual(w._recorder_service.queue_size, 1)
                    self.assertIn("自动开始下一项", w._lbl_rec_info.text())
                finally:
                    w._closing = True
                    w.close()


if __name__ == "__main__":
    unittest.main()
