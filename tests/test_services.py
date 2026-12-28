"""Pure-Python unit tests for screen_mirroring_capture.services (no Qt required)."""

from __future__ import annotations

import io
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from screen_mirroring_capture.media import _NO_WINDOW
from screen_mirroring_capture.services import LaunchPlan, PlayerService, ProbeService, RecorderService


def _stream(name: str) -> str:
    return "http" + "://" + "127.0.0.1:18080/" + name


class _FakePlayerProc:
    def __init__(self, *, exit_code: int | None = None) -> None:
        self._exit_code = exit_code
        self.stderr = io.BytesIO(b"")
        self.terminated = False
        self._done = threading.Event()
        if exit_code is not None:
            self._done.set()

    def poll(self) -> int | None:
        return self._exit_code

    def terminate(self) -> None:
        self.terminated = True
        self._exit_code = 0
        self._done.set()

    def wait(self, timeout: float | None = None) -> int:
        self._done.wait(timeout=timeout)
        return 0 if self._exit_code is None else self._exit_code


class TestPlayerService(unittest.TestCase):
    """Tests for PlayerService strategy routing, _NO_WINDOW, process pruning, playlist, and IPC."""

    def test_resolve_launch_policies(self) -> None:
        svc = PlayerService(find_executable_fn=lambda p: p)
        cfg = {
            "players": {
                "MPV": {"path": r"C:\tools\mpv.exe", "protocol": "auto", "manual_protocol": "playlist"},
                "VLC": {"path": r"C:\tools\vlc.exe", "protocol": "ipc", "manual_protocol": "direct"},
                "FFplay": {"path": r"C:\tools\ffplay.exe", "protocol": "auto", "manual_protocol": "auto"},
            },
        }

        # auto + mpv -> playlist + ipc
        p_mpv_auto = svc.resolve_launch(cfg, "MPV", manual=False)
        self.assertEqual(
            p_mpv_auto,
            LaunchPlan(r"C:\tools\mpv.exe", "mpv", "auto", use_playlist=True, use_ipc=True),
        )
        # explicit playlist + mpv -> playlist without forcing ipc
        p_mpv_pl = svc.resolve_launch(cfg, "MPV", manual=True)
        self.assertEqual(
            p_mpv_pl,
            LaunchPlan(r"C:\tools\mpv.exe", "mpv", "playlist", use_playlist=True, use_ipc=False),
        )
        # ipc + non-mpv (vlc) -> playlist without ipc
        p_vlc_ipc = svc.resolve_launch(cfg, "VLC", manual=False)
        self.assertEqual(
            p_vlc_ipc,
            LaunchPlan(r"C:\tools\vlc.exe", "vlc", "ipc", use_playlist=True, use_ipc=False),
        )
        # direct + vlc -> direct
        p_vlc_dir = svc.resolve_launch(cfg, "VLC", manual=True)
        self.assertEqual(
            p_vlc_dir,
            LaunchPlan(r"C:\tools\vlc.exe", "vlc", "direct", use_playlist=False, use_ipc=False),
        )
        # auto + ffplay -> direct
        p_ff = svc.resolve_launch(cfg, "FFplay", manual=False)
        self.assertEqual(
            p_ff,
            LaunchPlan(r"C:\tools\ffplay.exe", "ffplay", "auto", use_playlist=False, use_ipc=False),
        )
        # legacy force_direct in old config is ignored and does not break mpv IPC
        cfg["force_direct"] = True
        p_legacy = svc.resolve_launch(cfg, "MPV", manual=False)
        self.assertEqual(
            p_legacy,
            LaunchPlan(r"C:\tools\mpv.exe", "mpv", "auto", use_playlist=True, use_ipc=True),
        )

    def test_launch_injects_no_window_prunes_exited_and_cleans_playlist(self) -> None:
        spawned: list[tuple[list[str], dict]] = []

        def fake_popen(cmd, **kwargs):
            spawned.append((list(cmd), dict(kwargs)))
            return _FakePlayerProc(exit_code=None)

        svc = PlayerService(
            popen_fn=fake_popen,
            find_executable_fn=lambda p: p,
            log_stderr_fn=lambda _p, _t: None,
        )
        # Seed exited processes to verify pruning
        exited = _FakePlayerProc(exit_code=0)
        alive = _FakePlayerProc(exit_code=None)
        svc.manual_procs = [exited, alive]

        cfg = {
            "players": {"VLC": {"path": r"C:\tools\vlc.exe", "protocol": "playlist", "manual_protocol": "playlist"}},
            "manual_kill_prev": False,
        }
        url = _stream("video.m3u8")
        ok = svc.launch(cfg, "VLC", url, [{"url": url, "remark": "Demo"}], manual=True)
        self.assertTrue(ok)
        # Exited proc pruned, alive kept + newly spawned added
        self.assertNotIn(exited, svc.manual_procs)
        self.assertIn(alive, svc.manual_procs)
        self.assertEqual(len(svc.manual_procs), 2)

        # Verify creationflags=_NO_WINDOW on Windows and playlist written
        cmd, kwargs = spawned[0]
        if _NO_WINDOW:
            self.assertEqual(kwargs.get("creationflags"), _NO_WINDOW)
        self.assertIsNotNone(svc.playlist_path)
        assert svc.playlist_path is not None
        self.assertTrue(svc.playlist_path.is_file())
        self.assertEqual(cmd[1], "--")
        self.assertEqual(cmd[2], str(svc.playlist_path))
        self.assertIn(url, svc.playlist_path.read_text(encoding="utf-8"))

        # Single URL play also injects _NO_WINDOW and '--' for VLC
        ok_single, err = svc.play_single(cfg, "VLC", _stream("single.mp4"))
        self.assertTrue(ok_single)
        self.assertEqual(err, "")
        self.assertEqual(spawned[1][0][1], "--")
        if _NO_WINDOW:
            self.assertEqual(spawned[1][1].get("creationflags"), _NO_WINDOW)

        # Cleanup removes temp playlist and terminates processes
        pl_path = svc.playlist_path
        svc.stop_all()
        svc.cleanup_playlist()
        self.assertIsNone(svc.playlist_path)
        self.assertFalse(pl_path.exists())
        self.assertTrue(alive.terminated)

    def test_mpv_ipc_reuse_and_generation_guard(self) -> None:
        spawned: list[list[str]] = []

        def fake_popen(cmd, **_kwargs):
            spawned.append(list(cmd))
            return _FakePlayerProc(exit_code=None)

        svc = PlayerService(
            popen_fn=fake_popen,
            find_executable_fn=lambda p: p,
            log_stderr_fn=lambda _p, _t: None,
        )
        cfg = {
            "players": {"MPV": {"path": r"C:\tools\mpv.exe", "protocol": "auto", "manual_protocol": "auto"}},
            "mpv_ipc_mode": "append-play",
        }
        url1 = _stream("s1.m3u8")
        url2 = _stream("s2.m3u8")
        try:
            self.assertTrue(svc.launch(cfg, "MPV", url1, [{"url": url1}], manual=False))
            self.assertEqual(len(spawned), 1)
            self.assertTrue(svc.ipc_pipe.startswith("smc-mpv-"))
            gen1 = svc.mpv_generation

            # Second launch reuses active mpv via IPC instead of spawning new process
            with mock.patch.object(svc, "mpv_ipc_append", return_value=True) as mock_ipc:
                self.assertTrue(svc.launch(cfg, "MPV", url2, [{"url": url1}, {"url": url2}], manual=False))
                mock_ipc.assert_called_once_with(url2, "append-play")
            self.assertEqual(len(spawned), 1)

            # Stale generation does not clear active state; current generation does
            svc.on_mpv_exited(gen1 - 1)
            self.assertNotEqual(svc.ipc_pipe, "")
            svc.on_mpv_exited(gen1)
            self.assertEqual(svc.ipc_pipe, "")
            self.assertIsNone(svc.player_proc)
        finally:
            svc.stop_all()
            svc.cleanup_playlist()

    def test_mpv_ipc_append_switch_keeps_playlist_and_jumps_to_last(self) -> None:
        import json

        from screen_mirroring_capture.storage import IPC_MODE_SWITCH, _get_ipc_mode

        self.assertEqual(_get_ipc_mode({"mpv_ipc_mode": IPC_MODE_SWITCH}), IPC_MODE_SWITCH)

        written: list[bytes] = []

        class _FakePipe:
            def __init__(self) -> None:
                self._lines = iter(
                    [
                        b'{"event":"property-change","name":"playlist-count"}\n',
                        b'{"data":3,"request_id":2,"error":"success"}\n',
                    ]
                )

            def write(self, data: bytes) -> int:
                written.append(data)
                return len(data)

            def flush(self) -> None:
                pass

            def readline(self) -> bytes:
                return next(self._lines, b"")

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        svc = PlayerService(
            popen_fn=lambda *_a, **_kw: _FakePlayerProc(exit_code=None),
            find_executable_fn=lambda p: p,
            log_stderr_fn=lambda _p, _t: None,
        )
        svc.ipc_pipe = "smc-mpv-test"
        url = _stream("switch.m3u8")
        with (
            mock.patch("screen_mirroring_capture.services.player_service.sys.platform", "win32"),
            mock.patch("builtins.open", return_value=_FakePipe()),
        ):
            self.assertTrue(svc.mpv_ipc_append(url, IPC_MODE_SWITCH))

        cmds = [json.loads(line)["command"] for chunk in written for line in chunk.decode("utf-8").splitlines() if line]
        self.assertEqual(
            cmds,
            [
                ["loadfile", url, "append"],
                ["get_property", "playlist-count"],
                ["set_property", "playlist-pos", 2],
                ["set_property", "pause", False],
            ],
        )

    def test_mpv_ipc_append_timeout_and_error_fallback_respawns_player(self) -> None:
        import time

        spawned: list[list[str]] = []
        procs: list[_FakePlayerProc] = []

        def fake_popen(cmd, **_kwargs):
            spawned.append(list(cmd))
            p = _FakePlayerProc(exit_code=None)
            procs.append(p)
            return p

        svc = PlayerService(
            popen_fn=fake_popen,
            find_executable_fn=lambda p: p,
            log_stderr_fn=lambda _p, _t: None,
        )
        cfg = {
            "players": {"MPV": {"path": r"C:\tools\mpv.exe", "protocol": "auto", "manual_protocol": "auto"}},
            "mpv_ipc_mode": "append-play",
        }
        url1 = _stream("s1.m3u8")
        url2 = _stream("s2.m3u8")
        url3 = _stream("s3.m3u8")
        release_hung = threading.Event()
        try:
            self.assertTrue(svc.launch(cfg, "MPV", url1, [{"url": url1}], manual=False))
            self.assertEqual(len(spawned), 1)

            # 1) Hung named pipe times out quickly, returns False, and launch() falls back to respawn
            def hung_writer(_pipe_path: str, _payload: bytes) -> None:
                release_hung.wait(timeout=2.0)

            with (
                mock.patch("screen_mirroring_capture.services.player_service.sys.platform", "win32"),
                mock.patch.object(svc, "MPV_IPC_TIMEOUT_SEC", 0.05),
                mock.patch.object(svc, "_write_mpv_pipe", side_effect=hung_writer),
            ):
                t0 = time.monotonic()
                self.assertFalse(svc.mpv_ipc_append(url2, "append-play"))
                self.assertLess(time.monotonic() - t0, 0.35)

                # Calling launch() with the same hung pipe must fall back to stop_all + respawn
                self.assertTrue(svc.launch(cfg, "MPV", url2, [{"url": url1}, {"url": url2}], manual=False))
                self.assertEqual(len(spawned), 2)
                self.assertTrue(procs[0].terminated)

            # 2) Pipe OSError also returns False and triggers fallback respawn
            with (
                mock.patch("screen_mirroring_capture.services.player_service.sys.platform", "win32"),
                mock.patch.object(svc, "_write_mpv_pipe", side_effect=OSError("broken pipe")),
            ):
                self.assertTrue(svc.launch(cfg, "MPV", url3, [{"url": url3}], manual=False))
                self.assertEqual(len(spawned), 3)
                self.assertTrue(procs[1].terminated)

            # 3) Fast successful IPC write returns True and avoids respawn
            written: list[tuple[str, bytes]] = []
            with (
                mock.patch("screen_mirroring_capture.services.player_service.sys.platform", "win32"),
                mock.patch.object(svc, "_write_mpv_pipe", side_effect=lambda p, b: written.append((p, b))),
            ):
                self.assertTrue(svc.launch(cfg, "MPV", url3, [{"url": url3}], manual=False))
                self.assertEqual(len(spawned), 3)
                self.assertEqual(len(written), 1)
                self.assertIn(url3.encode("utf-8"), written[0][1])
        finally:
            release_hung.set()
            svc.stop_all()
            svc.cleanup_playlist()

    def test_debounce_helpers(self) -> None:
        svc = PlayerService()
        cfg = {"manual_click_debounce": 9.9}  # ignored: fixed MANUAL_CLICK_DEBOUNCE_SEC
        self.assertTrue(svc.allow_manual_click(cfg, now=10.0))
        self.assertFalse(svc.allow_manual_click(cfg, now=10.0 + svc.MANUAL_CLICK_DEBOUNCE_SEC - 0.1))
        self.assertTrue(svc.allow_manual_click(cfg, now=10.0 + svc.MANUAL_CLICK_DEBOUNCE_SEC + 0.05))

        u = _stream("same.m3u8")
        self.assertTrue(svc.allow_auto_play(u, cooldown=2.0, now=20.0))
        self.assertFalse(svc.allow_auto_play(u, cooldown=2.0, now=21.0))
        self.assertTrue(svc.allow_auto_play(_stream("other.m3u8"), cooldown=2.0, now=21.0))

    def test_rejects_flag_like_urls_and_sanitizes_m3u_newlines(self) -> None:
        from screen_mirroring_capture import media as media_mod

        spawned: list[list[str]] = []

        def fake_popen(cmd, **_kwargs):
            spawned.append(list(cmd))
            return _FakePlayerProc(exit_code=None)

        svc = PlayerService(
            popen_fn=fake_popen,
            find_executable_fn=lambda p: p,
            log_stderr_fn=lambda _p, _t: None,
        )
        cfg = {
            "players": {"MPV": {"path": r"C:\tools\mpv.exe", "protocol": "direct", "manual_protocol": "direct"}},
        }
        unsafe_urls = [
            "--script=evil.lua",
            "-vf",
            f"{_stream('ok.m3u8')}\n#EXTINF:-1,injected",
            f"{_stream('ok.m3u8')}\x00bad",
        ]
        for bad in unsafe_urls:
            self.assertFalse(svc.launch(cfg, "MPV", bad, [{"url": bad}], manual=True))
            ok, reason = svc.play_single(cfg, "MPV", bad)
            self.assertFalse(ok)
            self.assertEqual(reason, "invalid_url")
        self.assertEqual(spawned, [])

        # ffprobe must reject unsafe URLs without spawning and pass '-i' before safe URLs.
        probe_cmds: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            probe_cmds.append(list(cmd))
            return mock.MagicMock(returncode=1, stdout="")

        with (
            mock.patch.object(media_mod, "_find_tool", return_value="ffprobe"),
            mock.patch.object(media_mod.subprocess, "run", side_effect=fake_run),
        ):
            for bad in unsafe_urls:
                self.assertEqual(media_mod._get_duration(bad), (None, "未知"))
                self.assertEqual(media_mod._get_stream_info(bad), {})
            self.assertEqual(probe_cmds, [])

            good = _stream("live.m3u8")
            media_mod._get_duration(good)
            media_mod._get_stream_info(good)
            self.assertEqual(len(probe_cmds), 2)
            for cmd in probe_cmds:
                self.assertEqual(cmd[-2:], ["-i", good])

        # write_playlist must strip CR/LF so line count is strictly 1 + 2 * N.
        try:
            items = [
                {"url": f"{_stream('a.m3u8')}\r\n/etc/passwd", "remark": "标题1\n#EXT-X-KEY:BAD"},
                {"url": _stream("b.m3u8"), "remark": "正常\r\n备注"},
            ]
            pl = svc.write_playlist(items)
            self.assertIsNotNone(pl)
            assert pl is not None
            lines = pl.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1 + 2 * len(items))
            self.assertEqual(lines[0], "#EXTM3U")
        finally:
            svc.cleanup_playlist()


class TestRecorderService(unittest.TestCase):
    """Tests for RecorderService progress parsing, async graceful stop, and error propagation."""

    def test_start_parses_progress_and_marks_history_on_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "nested" / "clip.mp4"
            marked: list[tuple[str, str]] = []
            progress_events: list[tuple[str, int]] = []
            finished_event = threading.Event()
            finished_payload: list[tuple[bool, str, str]] = []

            class FakeFfmpegProc:
                def __init__(self) -> None:
                    self.stderr = io.StringIO(
                        "frame=  60 fps= 30 q=-1.0 size=   1024kB "
                        "time=00:00:15.00 bitrate= 559.2kbits/s speed=1.20x\n"
                    )
                    self.stdin = io.StringIO()

                def wait(self, timeout=None) -> int:
                    out_file.write_bytes(b"a" * 4096)
                    return 0

            svc = RecorderService(mark_history_fn=lambda u, o: marked.append((u, o)))
            url = _stream("rec.m3u8")
            svc.start(
                url,
                str(out_file),
                30.0,
                "ffmpeg",
                on_progress=lambda t, p: progress_events.append((t, p)),
                on_finished=lambda ok, m, o: (finished_payload.append((ok, m, o)), finished_event.set()),
                popen_fn=lambda *_a, **_kw: FakeFfmpegProc(),
            )
            self.assertTrue(finished_event.wait(timeout=3.0))
            self.assertFalse(svc.is_recording)
            self.assertIsNone(svc.proc)
            self.assertEqual(marked, [(url, str(out_file))])
            self.assertTrue(
                any(
                    p == 50
                    and "录制中 · " in t
                    and " | " not in t
                    and "00:15" not in t
                    and "00:30" in t
                    and "1.00 MB / 2.00 MB" in t
                    and "1.20x" not in t
                    for t, p in progress_events
                )
            )
            self.assertEqual(len(finished_payload), 1)
            ok, msg, out = finished_payload[0]
            self.assertTrue(ok)
            self.assertIn("4 KB", msg)
            self.assertEqual(out, str(out_file))

    def test_stop_async_graceful_and_timeout_fallback_to_kill(self) -> None:
        killed = threading.Event()

        class StubbornProc:
            def __init__(self) -> None:
                self.stdin = io.StringIO()
                self.terminated = False

            def poll(self):
                return None if not killed.is_set() else -9

            def wait(self, timeout=None):
                raise subprocess.TimeoutExpired("ffmpeg", timeout or 0.1)

            def terminate(self):
                self.terminated = True

            def kill(self):
                killed.set()

        svc = RecorderService()
        proc = StubbornProc()
        svc.proc = proc
        self.assertTrue(svc.stop_async(grace_timeout=0.05))
        self.assertTrue(killed.wait(timeout=3.0))
        self.assertTrue(proc.terminated)

    def test_start_rejects_unsafe_url_without_spawning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "unsafe.mp4"
            spawned = False

            def fake_popen(*_a, **_kw):
                nonlocal spawned
                spawned = True
                raise AssertionError("popen_fn must not be called for unsafe URL")

            svc = RecorderService()
            for bad in ("", "   ", "-f lavfi", "live/a.m3u8\n-y", "live/a.m3u8\x00"):
                with self.assertRaises(ValueError, msg=f"expected ValueError for {bad!r}"):
                    svc.start(
                        bad,
                        str(out_file),
                        None,
                        "ffmpeg",
                        on_progress=lambda _t, _p: None,
                        on_finished=lambda _ok, _m, _o: None,
                        popen_fn=fake_popen,
                    )
            self.assertFalse(spawned)
            self.assertFalse(svc.is_recording)
            self.assertIsNone(svc.proc)

    def test_stop_async_during_popen_window_stops_proc_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "race_async.mp4"
            popen_entered = threading.Event()
            popen_release = threading.Event()
            finished = threading.Event()
            stopped_via_stdin = threading.Event()

            class RaceProc:
                def __init__(self) -> None:
                    self.stderr = io.StringIO("")
                    self._exited = False
                    self.stdin_writes: list[str] = []
                    self.stdin = self

                def write(self, data: str) -> int:
                    self.stdin_writes.append(data)
                    if "q" in data:
                        self._exited = True
                        stopped_via_stdin.set()
                    return len(data)

                def flush(self) -> None:
                    pass

                def close(self) -> None:
                    pass

                def poll(self):
                    return 255 if self._exited else None

                def wait(self, timeout=None) -> int:
                    stopped_via_stdin.wait(timeout=timeout or 2.0)
                    return 255

                def terminate(self) -> None:
                    self._exited = True
                    stopped_via_stdin.set()

                def kill(self) -> None:
                    self._exited = True
                    stopped_via_stdin.set()

            proc_holder: list[RaceProc] = []

            def blocking_popen(*_a, **_kw):
                popen_entered.set()
                popen_release.wait(timeout=3.0)
                p = RaceProc()
                proc_holder.append(p)
                return p

            svc = RecorderService()
            svc.start(
                _stream("race_async.m3u8"),
                str(out_file),
                None,
                "ffmpeg",
                on_progress=lambda _t, _p: None,
                on_finished=lambda _ok, _m, _o: finished.set(),
                popen_fn=blocking_popen,
            )
            self.assertTrue(popen_entered.wait(timeout=2.0))
            # While popen_fn is still blocked (self._proc is None), stop_async must still succeed
            self.assertTrue(svc.stop_async(grace_timeout=0.5, clear_queue=True))
            popen_release.set()

            self.assertTrue(finished.wait(timeout=3.0))
            self.assertEqual(len(proc_holder), 1)
            self.assertIn("q\n", proc_holder[0].stdin_writes)
            self.assertFalse(svc.is_recording)
            self.assertIsNone(svc.proc)

    def test_stop_and_wait_during_popen_window_joins_worker_and_stops_proc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "race_sync.mp4"
            popen_entered = threading.Event()
            popen_release = threading.Event()
            stopped_via_stdin = threading.Event()

            class RaceProc:
                def __init__(self) -> None:
                    self.stderr = io.StringIO("")
                    self._exited = False
                    self.stdin_writes: list[str] = []
                    self.stdin = self

                def write(self, data: str) -> int:
                    self.stdin_writes.append(data)
                    if "q" in data:
                        self._exited = True
                        stopped_via_stdin.set()
                    return len(data)

                def flush(self) -> None:
                    pass

                def close(self) -> None:
                    pass

                def poll(self):
                    return 255 if self._exited else None

                def wait(self, timeout=None) -> int:
                    stopped_via_stdin.wait(timeout=timeout or 2.0)
                    return 255

                def terminate(self) -> None:
                    self._exited = True
                    stopped_via_stdin.set()

                def kill(self) -> None:
                    self._exited = True
                    stopped_via_stdin.set()

            proc_holder: list[RaceProc] = []

            def blocking_popen(*_a, **_kw):
                popen_entered.set()
                popen_release.wait(timeout=3.0)
                p = RaceProc()
                proc_holder.append(p)
                return p

            svc = RecorderService()
            svc.start(
                _stream("race_sync.m3u8"),
                str(out_file),
                None,
                "ffmpeg",
                on_progress=lambda _t, _p: None,
                on_finished=lambda _ok, _m, _o: None,
                popen_fn=blocking_popen,
            )
            self.assertTrue(popen_entered.wait(timeout=2.0))

            # Release popen slightly after stop_and_wait enters so stop_and_wait joins the worker
            releaser = threading.Timer(0.05, popen_release.set)
            releaser.start()
            try:
                svc.stop_and_wait(timeout=2.0)
            finally:
                releaser.cancel()

            self.assertEqual(len(proc_holder), 1)
            self.assertIn("q\n", proc_holder[0].stdin_writes)
            self.assertFalse(svc.is_recording)
            self.assertIsNone(svc.proc)

    def test_error_propagation_on_popen_exception(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "err.mp4"
            done = threading.Event()
            res: list[tuple[bool, str, str]] = []

            def boom(*_a, **_kw):
                raise RuntimeError("spawn failed")

            svc = RecorderService()
            svc.start(
                _stream("err.m3u8"),
                str(out_file),
                None,
                "ffmpeg",
                on_progress=lambda _t, _p: None,
                on_finished=lambda ok, m, o: (res.append((ok, m, o)), done.set()),
                popen_fn=boom,
            )
            self.assertTrue(done.wait(timeout=3.0))
            self.assertFalse(svc.is_recording)
            self.assertFalse(res[0][0])
            self.assertIn("spawn failed", res[0][1])


class TestProbeService(unittest.TestCase):
    """Tests for ProbeService caching, in-flight dedupe, error passthrough, and seq guard."""

    def test_cache_dedupe_error_and_sequence_guard(self) -> None:
        gate = threading.Event()
        calls: list[str] = []

        def slow_probe(url: str) -> dict:
            calls.append(url)
            gate.wait(timeout=2.0)
            if "fail" in url:
                return {"error": "ffprobe 不可用"}
            return {"video_codec": "h264", "duration_sec": 42.0}

        svc = ProbeService(probe_fn=slow_probe, parse_fn=lambda d: d)
        results: list[tuple[str, dict, int]] = []
        done1 = threading.Event()

        def on_ready(u: str, info: dict, seq: int) -> None:
            results.append((u, info, seq))
            done1.set()

        u1 = _stream("one.m3u8")
        seq1 = svc.probe_async(u1, on_ready)
        self.assertEqual(seq1, 1)
        # Second call for same URL while in-flight is deduplicated (no second probe thread)
        seq1_dup = svc.probe_async(u1, on_ready)
        self.assertEqual(seq1_dup, 2)

        gate.set()
        self.assertTrue(done1.wait(timeout=3.0))
        self.assertEqual(calls, [u1])

        # seq1 is now stale compared to seq1_dup (2), but result is still cached
        is_cur, cached_upd, has_err = svc.commit_result(u1, results[0][1], results[0][2])
        self.assertFalse(is_cur)
        self.assertTrue(cached_upd)
        self.assertFalse(has_err)
        self.assertEqual(svc.get_cached(u1), {"video_codec": "h264", "duration_sec": 42.0})
        # Cached URL returns None immediately without probing again
        self.assertIsNone(svc.probe_async(u1, on_ready))

        # Error result is NOT cached
        u_err = _stream("fail.m3u8")
        done2 = threading.Event()
        err_res: list[tuple[str, dict, int]] = []
        seq_err = svc.probe_async(u_err, lambda u, info, s: (err_res.append((u, info, s)), done2.set()))
        self.assertTrue(done2.wait(timeout=3.0))
        is_cur2, cached_upd2, has_err2 = svc.commit_result(*err_res[0])
        self.assertTrue(is_cur2)
        self.assertFalse(cached_upd2)
        self.assertTrue(has_err2)
        self.assertIsNone(svc.get_cached(u_err))
        self.assertEqual(seq_err, err_res[0][2])
        svc.shutdown(wait=True)

    def test_max_concurrency_bounded_to_two(self) -> None:
        import time

        lock = threading.Lock()
        active = 0
        peak = 0
        completed = 0
        all_done = threading.Event()
        total = 8

        def slow_probe(url: str) -> dict:
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                time.sleep(0.03)
            finally:
                with lock:
                    active -= 1
            return {"video_codec": "h264", "duration_sec": 10.0}

        svc = ProbeService(probe_fn=slow_probe, parse_fn=lambda d: d)
        try:
            self.assertEqual(svc.max_workers, 2)

            def on_ready(_u: str, _info: dict, _seq: int) -> None:
                nonlocal completed
                with lock:
                    completed += 1
                    if completed >= total:
                        all_done.set()

            for i in range(total):
                svc.probe_async(_stream(f"conc_{i}.m3u8"), on_ready)

            self.assertTrue(all_done.wait(timeout=5.0))
            self.assertLessEqual(peak, 2)
            self.assertGreaterEqual(peak, 1)
        finally:
            svc.shutdown(wait=True)

    def test_lru_cache_evicts_oldest_beyond_500(self) -> None:
        svc = ProbeService(probe_fn=lambda _u: {}, parse_fn=lambda d: d)
        try:
            self.assertEqual(svc.max_cache_size, 500)
            for i in range(500):
                svc.commit_result(_stream(f"lru_{i}.m3u8"), {"duration_sec": float(i)}, i + 1)
            self.assertEqual(len(svc.cache), 500)

            # Touch entry 0 so it becomes most-recently-used and survives eviction
            self.assertIsNotNone(svc.get_cached(_stream("lru_0.m3u8")))

            # Add 5 more entries -> entries 1..5 must be evicted, entry 0 retained
            for i in range(500, 505):
                svc.commit_result(_stream(f"lru_{i}.m3u8"), {"duration_sec": float(i)}, i + 1)

            self.assertEqual(len(svc.cache), 500)
            self.assertIsNotNone(svc.get_cached(_stream("lru_0.m3u8")))
            for evicted_i in range(1, 6):
                self.assertIsNone(svc.get_cached(_stream(f"lru_{evicted_i}.m3u8")))
            self.assertIsNotNone(svc.get_cached(_stream("lru_504.m3u8")))
        finally:
            svc.shutdown(wait=True)

    def test_shutdown_cancels_queued_probes(self) -> None:
        gate = threading.Event()
        started_two = threading.Event()
        started_urls: list[str] = []
        callbacks: list[str] = []
        lock = threading.Lock()

        def blocking_probe(url: str) -> dict:
            with lock:
                started_urls.append(url)
                if len(started_urls) >= 2:
                    started_two.set()
            gate.wait(timeout=3.0)
            return {"video_codec": "h264"}

        svc = ProbeService(probe_fn=blocking_probe, parse_fn=lambda d: d)
        try:
            for i in range(6):
                svc.probe_async(_stream(f"cancel_{i}.m3u8"), lambda u, _info, _s: callbacks.append(u))

            self.assertTrue(started_two.wait(timeout=2.0))
            cancelled = svc.shutdown(wait=False)
            self.assertEqual(cancelled, 4)
            self.assertIsNone(svc.probe_async(_stream("after_shutdown.m3u8"), lambda *_a: None))
        finally:
            gate.set()
            svc.shutdown(wait=True)

        self.assertEqual(len(started_urls), 2)
        self.assertEqual(callbacks, [])

    def test_services_package_has_no_qt_dependency(self) -> None:
        for mod_name in (
            "screen_mirroring_capture.services",
            "screen_mirroring_capture.services.player_service",
            "screen_mirroring_capture.services.recorder_service",
            "screen_mirroring_capture.services.probe_service",
        ):
            mod = sys.modules.get(mod_name)
            self.assertIsNotNone(mod)
            src = Path(mod.__file__).read_text(encoding="utf-8")
            self.assertNotIn("PySide6", src)


if __name__ == "__main__":
    unittest.main()
