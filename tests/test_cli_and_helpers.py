"""Unit tests for CLI duration parsing, GUI pure helpers, atomic writes, and CastReceiver."""

from __future__ import annotations

import tempfile
import unittest
import warnings
from pathlib import Path

from screen_mirroring_capture.__main__ import _parse_duration
from screen_mirroring_capture.cast import CastReceiver, _generate_self_signed_cert
from screen_mirroring_capture.gui import (
    _atomic_write_text,
    _build_record_cmd,
    _format_size,
    _parse_ffmpeg_progress,
    _parse_port,
    _parse_stream_info,
)


class TestCLIDuration(unittest.TestCase):
    def test_valid_formats(self):
        self.assertEqual(_parse_duration("30"), 30.0)
        self.assertEqual(_parse_duration("05:30"), 330.0)
        self.assertEqual(_parse_duration("01:02:03"), 3723.0)
        self.assertAlmostEqual(_parse_duration("00:00:01.5"), 1.5)

    def test_invalid_formats_raise(self):
        for bad in ("", "0", "-5", "1:2:3:4", "abc", "01:-10"):
            with self.assertRaises(ValueError, msg=f"expected ValueError for {bad!r}"):
                _parse_duration(bad)


class TestGUIHelpers(unittest.TestCase):
    def test_build_record_cmd_detects_m3u8_with_query_params(self):
        hls_url = "https://cdn.example.test/live/channel/stream.m3u8?txSecret=abc123&txTime=67890"
        cmd = _build_record_cmd("ffmpeg", hls_url, "out.mp4", duration=120.0)
        self.assertIn("-reconnect", cmd)
        self.assertIn("-allowed_extensions", cmd)
        self.assertIn("-protocol_whitelist", cmd)
        self.assertIn("-t", cmd)
        self.assertIn("120.0", cmd)

    def test_build_record_cmd_plain_mp4_skips_hls_flags(self):
        cmd = _build_record_cmd("ffmpeg", "https://cdn.example.test/media/video.mp4?token=1", "out.mp4")
        self.assertNotIn("-reconnect", cmd)
        self.assertNotIn("-t", cmd)

    def test_build_record_cmd_rejects_unsafe_urls(self):
        for bad in ("", "   ", "-f lavfi", "-i secret", "live/a.m3u8\n-y", "live/a.m3u8\r", "live/a.m3u8\x00"):
            with self.assertRaises(ValueError, msg=f"expected ValueError for {bad!r}"):
                _build_record_cmd("ffmpeg", bad, "out.mp4")

    def test_cli_record_rejects_unsafe_url_before_spawning(self):
        from unittest import mock

        import screen_mirroring_capture.__main__ as main_mod

        with mock.patch.object(main_mod.subprocess, "Popen") as popen_mock:
            with self.assertRaises(SystemExit) as ctx:
                main_mod._record("-f lavfi", "out.mp4", None)
        self.assertEqual(ctx.exception.code, 1)
        popen_mock.assert_not_called()

    def test_parse_port(self):
        self.assertEqual(_parse_port("9090"), 9090)
        self.assertEqual(_parse_port(1), 1)
        self.assertEqual(_parse_port(65535), 65535)
        for bad in (0, -1, 65536, "", "abc", None):
            self.assertIsNone(_parse_port(bad))

    def test_format_size_and_progress(self):
        self.assertEqual(_format_size("512kB"), "512 KB")
        self.assertEqual(_format_size("2048kB"), "2.00 MB")
        prog = _parse_ffmpeg_progress("frame=100 size=   1536kB time=00:01:23.45 speed=1.25x")
        self.assertEqual(prog, {"time": "00:01:23.45", "size": "1536kB", "speed": "1.25x"})

    def test_parse_stream_info(self):
        raw = {
            "format": {"duration": "3661.0", "bit_rate": "2500000"},
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "profile": "High",
                    "width": 1920,
                    "height": 1080,
                    "r_frame_rate": "60000/1001",
                },
                {"codec_type": "audio", "codec_name": "aac", "sample_rate": "48000"},
            ],
        }
        info = _parse_stream_info(raw)
        self.assertEqual(info["duration"], "01:01:01")
        self.assertEqual(info["bitrate"], "2500 kbps")
        self.assertEqual(info["resolution"], "1920x1080")
        self.assertEqual(info["video_codec"], "H264 (High)")
        self.assertEqual(info["audio_codec"], "AAC")
        self.assertEqual(info["fps"], "59.94 fps")

    def test_atomic_write_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "sub" / "config.json"
            _atomic_write_text(target, '{"ok": true}')
            self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": true}')
            _atomic_write_text(target, '{"ok": 2}')
            self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": 2}')
            # No leftover temp files
            self.assertEqual([p.name for p in target.parent.iterdir()], ["config.json"])


class TestCastReceiverImprovements(unittest.TestCase):
    def test_unique_device_uuid_per_instance(self):
        r1 = CastReceiver("TV1", "127.0.0.1", 8009, lambda _u: None)
        r2 = CastReceiver("TV2", "127.0.0.1", 8010, lambda _u: None)
        self.assertNotEqual(r1._device_uuid, r2._device_uuid)
        self.assertEqual(len(r1._device_uuid), 16)

    def test_cert_generation_emits_no_deprecation_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", DeprecationWarning)
                cert, key = _generate_self_signed_cert(tmp)
                self.assertTrue(Path(cert).is_file())
                self.assertTrue(Path(key).is_file())
            dep_warnings = [w for w in caught if issubclass(w.category, DeprecationWarning)]
            self.assertEqual(dep_warnings, [])

    def test_cert_generation_reuses_process_cache(self):
        from unittest import mock

        import screen_mirroring_capture.cast as cast_mod

        orig_cache = cast_mod._CERT_CACHE
        orig_gen = cast_mod.rsa.generate_private_key
        cast_mod._CERT_CACHE = None
        try:
            with mock.patch.object(cast_mod.rsa, "generate_private_key", wraps=orig_gen) as spy_gen:
                with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
                    with warnings.catch_warnings(record=True) as caught:
                        warnings.simplefilter("always", DeprecationWarning)
                        c1, k1 = _generate_self_signed_cert(tmp1)
                        c2, k2 = _generate_self_signed_cert(tmp2)
                    self.assertEqual(spy_gen.call_count, 1)
                    self.assertEqual(Path(c1).read_bytes(), Path(c2).read_bytes())
                    self.assertEqual(Path(k1).read_bytes(), Path(k2).read_bytes())
                    dep_warnings = [w for w in caught if issubclass(w.category, DeprecationWarning)]
                    self.assertEqual(dep_warnings, [])
        finally:
            cast_mod._CERT_CACHE = orig_cache

    def test_on_play_uses_bounded_callback_pool_and_shuts_down_cleanly(self):
        import threading
        import time
        from unittest import mock

        lock = threading.Lock()
        active = 0
        max_active = 0
        completed = 0
        worker_names: set[str] = set()
        all_done = threading.Event()
        total_calls = 12

        def on_play() -> None:
            nonlocal active, max_active, completed
            with lock:
                active += 1
                if active > max_active:
                    max_active = active
                worker_names.add(threading.current_thread().name)
            try:
                time.sleep(0.02)
            finally:
                with lock:
                    active -= 1
                    completed += 1
                    if completed >= total_calls:
                        all_done.set()

        urls: list[str] = []
        recv = CastReceiver("TV1", "127.0.0.1", 8009, urls.append, on_play=on_play)
        conn = mock.MagicMock()
        try:
            for i in range(total_calls):
                recv._handle_media(
                    conn,
                    {
                        "type": "LOAD",
                        "requestId": i + 1,
                        "media": {"contentId": f"https://cdn.example.test/live/stream_{i}.m3u8"},
                    },
                    "sender-0",
                    "transport-1",
                )
            self.assertTrue(all_done.wait(timeout=5.0), "Not all on_play callbacks finished")
            self.assertEqual(len(urls), total_calls)
            self.assertLessEqual(max_active, 2)
            self.assertLessEqual(len(worker_names), 2)
            for name in worker_names:
                self.assertTrue(name.startswith("smc-cast-cb"), f"Unexpected thread name: {name}")
            self.assertIsNotNone(recv._callback_executor)
        finally:
            recv.stop()

        self.assertIsNone(recv._callback_executor)
        self.assertTrue(recv._callback_closed)

        # Submitting after stop() must be ignored without recreating the executor.
        before_count = completed
        recv._handle_media(
            conn,
            {
                "type": "LOAD",
                "requestId": 999,
                "media": {"contentId": "https://cdn.example.test/live/after_stop.m3u8"},
            },
            "sender-0",
            "transport-1",
        )
        time.sleep(0.05)
        self.assertEqual(completed, before_count)
        self.assertIsNone(recv._callback_executor)

    def test_on_play_exception_does_not_break_callback_pool(self):
        import threading
        from unittest import mock

        second_ran = threading.Event()
        calls = 0

        def flaky_on_play() -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("boom")
            second_ran.set()

        recv = CastReceiver("TV1", "127.0.0.1", 8009, lambda _u: None, on_play=flaky_on_play)
        conn = mock.MagicMock()
        try:
            for req_id in (1, 2):
                recv._handle_media(
                    conn,
                    {
                        "type": "LOAD",
                        "requestId": req_id,
                        "media": {"contentId": f"https://cdn.example.test/live/s_{req_id}.m3u8"},
                    },
                    "sender-0",
                    "transport-1",
                )
            self.assertTrue(second_ran.wait(timeout=3.0), "Pool stopped working after callback error")
        finally:
            recv.stop()


if __name__ == "__main__":
    unittest.main()
