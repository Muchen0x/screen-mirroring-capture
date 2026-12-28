"""Milestone A regression tests: media trust boundary, Cast TLS DoS/key cleanup, SRP, AudioCapture, net monitor."""

from __future__ import annotations

import json
import os
import socket
import ssl
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from screen_mirroring_capture import airplay, cast
from screen_mirroring_capture.audio_capture import AudioCapture
from screen_mirroring_capture.media import _build_record_cmd, _is_safe_media_url
from screen_mirroring_capture.media_types import (
    LocalMediaFile,
    RemoteStreamUrl,
    is_safe_cast_url,
    parse_local_media_file,
    parse_media_target,
    parse_remote_stream_url,
)
from screen_mirroring_capture.pairing import _N, HapSession, _SRPServer, _Tag, _tlv_decode, _tlv_encode
from screen_mirroring_capture.services.net_monitor import NetworkChangeEvent, NetworkHealthMonitor
from screen_mirroring_capture.services.player_service import PlayerService


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class TestMediaTrustBoundary(unittest.TestCase):
    def test_remote_url_allows_public_and_lan_and_blocks_dangerous_targets(self) -> None:
        # Allowed public & RFC 1918 LAN cast URLs
        for ok_url in (
            "https://cdn.example.com/live/stream.m3u8?k=1",
            "http://192.168.1.55:8080/video.mp4",
            "http://10.0.0.12/live.flv",
            "rtmp://live.example.org/app/key",
            "rtsp://192.168.0.10:554/stream1",
        ):
            parsed = parse_remote_stream_url(ok_url, allow_loopback=False)
            self.assertIsInstance(parsed, RemoteStreamUrl)
            self.assertTrue(is_safe_cast_url(ok_url))

        # Dangerous / SSRF / SMB / file / M3U directive inputs must be rejected
        for bad_url in (
            r"\\evil-server\share\video.mp4",
            "//evil-server/share/video.mp4",
            "file:///C:/Windows/win.ini",
            "concat:a.mp4|b.mp4",
            "subfile,,start,0,end,100,,:secret.txt",
            "#EXT-X-KEY:METHOD=AES-128,URI=\"https://evil.example/k\"",
            "-f lavfi",
            "http://169.254.169.254/latest/meta-data/",
            "http://0.0.0.0:8080/stream.m3u8",
            "http://127.0.0.1:9090/device.xml",
            "http://localhost:9090/device.xml",
            "http://[::1]:8080/test.m3u8",
            "ftp://example.com/a.mp4",
            "relative/path/video.m3u8",
            "https://example.com/a.m3u8\r\n#EXTINF:-1,x",
        ):
            self.assertFalse(is_safe_cast_url(bad_url), f"should reject {bad_url!r}")
            with self.assertRaises(ValueError, msg=f"should raise for {bad_url!r}"):
                parse_remote_stream_url(bad_url, allow_loopback=False)

    def test_local_media_file_rejects_unc_and_schemes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            valid = str(Path(tmp) / "recorded.mp4")
            parsed = parse_local_media_file(valid)
            self.assertIsInstance(parsed, LocalMediaFile)
            self.assertEqual(parsed.path, Path(valid))

            # parse_media_target allows local only when allow_local=True
            with self.assertRaises(ValueError):
                parse_media_target(valid, allow_local=False)
            self.assertIsInstance(parse_media_target(valid, allow_local=True), LocalMediaFile)

        for bad_local in (
            r"\\evil\share\clip.mp4",
            "//evil/share/clip.mp4",
            "file:///C:/Windows/win.ini",
            "concat:a|b",
            "-flag.mp4",
            "#comment.mp4",
            "relative/file.mp4",
        ):
            with self.assertRaises(ValueError, msg=f"should reject local {bad_local!r}"):
                parse_local_media_file(bad_local)
            self.assertFalse(_is_safe_media_url(bad_local, allow_local=True))

    def test_build_record_cmd_enforces_protocol_whitelist_and_rw_timeout(self) -> None:
        cmd = _build_record_cmd("ffmpeg", "https://cdn.example.com/live/s.m3u8", "out.mp4")
        self.assertIn("-protocol_whitelist", cmd)
        wl_idx = cmd.index("-protocol_whitelist")
        self.assertNotIn("file", cmd[wl_idx + 1].split(","))
        self.assertIn("-rw_timeout", cmd)
        with self.assertRaises(ValueError):
            _build_record_cmd("ffmpeg", r"\\evil\share\a.mp4", "out.mp4")
        with self.assertRaises(ValueError):
            _build_record_cmd("ffmpeg", "file:///C:/Windows/win.ini", "out.mp4")

    def test_player_playlist_drops_m3u_directive_and_unc_entries(self) -> None:
        svc = PlayerService()
        try:
            pl = svc.write_playlist(
                [
                    {"url": "#EXT-X-KEY:METHOD=AES-128,URI=https://evil.test/k", "remark": "bad1"},
                    {"url": r"\\evil\share\a.mp4", "remark": "bad2"},
                    {"url": "file:///C:/Windows/win.ini", "remark": "bad3"},
                    {"url": "https://cdn.example.com/ok.m3u8", "remark": "good"},
                ]
            )
            self.assertIsNotNone(pl)
            assert pl is not None
            content = pl.read_text(encoding="utf-8")
            self.assertNotIn("#EXT-X-KEY", content)
            self.assertNotIn(r"\\evil", content)
            self.assertNotIn("file://", content)
            self.assertIn("https://cdn.example.com/ok.m3u8", content)
        finally:
            svc.cleanup_playlist()


class TestCastHardening(unittest.TestCase):
    def test_cast_survives_plaintext_http_probe_and_unlinks_key_after_start(self) -> None:
        captured: list[str] = []
        got_url = threading.Event()
        port = _free_tcp_port()
        target = "https://cdn.example.test/cast/live.m3u8"

        def on_url(u: str) -> None:
            captured.append(u)
            got_url.set()

        fake_zc = mock.MagicMock()
        with mock.patch.object(cast, "Zeroconf", return_value=fake_zc):
            recv = cast.CastReceiver(
                "HardenedCast",
                "127.0.0.1",
                port,
                on_url,
                bind_ip="127.0.0.1",
            )
            recv.start()
            try:
                # 1. Temp directory and plaintext key must already be cleaned up after start()
                self.assertIsNone(recv._tmpdir)

                # 2. Send a plain HTTP probe (previously killed _accept_loop permanently!)
                with socket.create_connection(("127.0.0.1", port), timeout=2.0) as plain:
                    plain.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
                    try:
                        plain.recv(1024)
                    except OSError:
                        pass

                # 3. Subsequent legitimate TLS Cast client must still connect and deliver URL
                client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                client_ctx.check_hostname = False
                client_ctx.verify_mode = ssl.CERT_NONE
                with socket.create_connection(("127.0.0.1", port), timeout=3.0) as raw:
                    with client_ctx.wrap_socket(raw, server_hostname="127.0.0.1") as tls:
                        tls.settimeout(3.0)
                        # Also verify malicious URL is rejected while valid URL is accepted
                        tls.sendall(
                            cast._build_message(
                                "sender-0",
                                "transport-1",
                                cast.NS_MEDIA,
                                json.dumps(
                                    {
                                        "type": "LOAD",
                                        "requestId": 1,
                                        "media": {"contentId": r"\\evil\share\leak.mp4"},
                                    }
                                ),
                            )
                        )
                        tls.sendall(
                            cast._build_message(
                                "sender-0",
                                "transport-1",
                                cast.NS_MEDIA,
                                json.dumps(
                                    {
                                        "type": "LOAD",
                                        "requestId": 2,
                                        "media": {"contentId": target},
                                    }
                                ),
                            )
                        )
                        # Read at least one frame response
                        hdr = tls.recv(4)
                        self.assertEqual(len(hdr), 4)
                        length = struct.unpack(">I", hdr)[0]
                        _ = tls.recv(length)

                self.assertTrue(got_url.wait(timeout=3.0), "CastReceiver died after plaintext probe")
                self.assertEqual(captured, [target])
            finally:
                recv.stop()

    def test_shared_zeroconf_not_closed_by_receivers(self) -> None:
        shared_zc = mock.MagicMock()
        p_ap = _free_tcp_port()
        p_cast = _free_tcp_port()
        ap = airplay.AirPlayReceiver("TV", "127.0.0.1", p_ap, lambda _u: None, bind_ip="127.0.0.1", zeroconf=shared_zc)
        cr = cast.CastReceiver("TV", "127.0.0.1", p_cast, lambda _u: None, bind_ip="127.0.0.1", zeroconf=shared_zc)
        ap.start()
        cr.start()
        ap.stop()
        cr.stop()
        shared_zc.close.assert_not_called()
        self.assertEqual(shared_zc.register_service.call_count, 2)
        self.assertEqual(shared_zc.unregister_service.call_count, 2)


class TestSRPAudioAndNetMonitor(unittest.TestCase):
    def test_srp_rejects_zero_and_multiple_of_n(self) -> None:
        srv = _SRPServer(b"Pair-Setup", b"3939")
        with self.assertRaises(ValueError):
            srv.set_client_public(b"\x00" * 32)
        with self.assertRaises(ValueError):
            srv.set_client_public(_N.to_bytes((_N.bit_length() + 7) // 8, "big"))

        # HapSession M3 with A=0 must return TLV error 0x02 cleanly
        sess = HapSession()
        sess.pair_setup(_tlv_encode([_Tag.STATE, b"\x01"]))
        resp = _tlv_decode(
            sess.pair_setup(
                _tlv_encode([_Tag.STATE, b"\x03", _Tag.PUBLICKEY, b"\x00" * 32, _Tag.PROOF, b"\x01" * 64])
            )
        )
        self.assertEqual(resp.get(_Tag.ERROR), b"\x02")
        self.assertFalse(sess.encrypted)

    def test_audio_capture_concurrent_start_and_cached_cipher(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cap = AudioCapture("127.0.0.1")
            shk = os.urandom(32)
            errors: list[Exception] = []

            def worker(idx: int) -> None:
                try:
                    for j in range(2):
                        cap.start(str(Path(tmp) / f"a_{idx}_{j}.aac"), shk=shk)
                except Exception as exc:
                    errors.append(exc)

            try:
                threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=10.0)
                    self.assertFalse(t.is_alive(), "AudioCapture concurrent start thread timed out")
                self.assertEqual(errors, [])
                self.assertIsNotNone(cap._cipher)
                cap.stop()
                self.assertIsNone(cap._file)
                self.assertIsNone(cap._cipher)
            finally:
                cap.close()

    def test_net_monitor_detects_adapter_topology_change_with_same_primary_ip(self) -> None:
        events: list[NetworkChangeEvent] = []
        state = {
            "ip": "192.168.1.10",
            "adapters": [("192.168.1.10", "Wi-Fi")],
            "wall": 1000.0,
            "mono": 100.0,
        }
        mon = NetworkHealthMonitor(
            on_event=events.append,
            interval_sec=60.0,
            get_ip_fn=lambda: str(state["ip"]),
            list_adapters_fn=lambda: list(state["adapters"]),  # type: ignore[arg-type]
            time_fn=lambda: float(state["wall"]),
            monotonic_fn=lambda: float(state["mono"]),
        )
        mon.start(initial_ip="192.168.1.10")
        try:
            state["adapters"] = [("192.168.1.10", "Wi-Fi"), ("10.8.0.2", "WireGuard")]
            state["wall"] = 1005.0
            state["mono"] = 105.0
            ev = mon.poll_once()
            self.assertIsNotNone(ev)
            assert ev is not None
            self.assertEqual(ev.kind, "network_changed")
            self.assertEqual(ev.new_ip, "192.168.1.10")
            self.assertEqual(len(events), 1)
        finally:
            mon.stop()


if __name__ == "__main__":
    unittest.main()
