"""Tests for AudioCapture lifecycle (shared per receiver, closed once)."""

from __future__ import annotations

import os
import socket
import tempfile
import time
import unittest

from screen_mirroring_capture.audio_capture import AudioCapture


class TestAudioCapture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self._tmp.name, "out.aac")

    def tearDown(self):
        self._tmp.cleanup()

    def _packet(self, payload: bytes) -> bytes:
        # 12-byte RTP header + payload + 24 bytes of tag/nonce.
        return b"\x80\x60\x00\x01" + b"\x00" * 8 + payload + b"\x00" * 24

    def test_captures_aac_frames(self):
        cap = AudioCapture("127.0.0.1")
        try:
            cap.start(self.path)
            sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sender.sendto(self._packet(b"\x11\x22\x33\x44"), ("127.0.0.1", cap.port))
            sender.close()
            deadline = time.monotonic() + 2.0
            while cap._pkt_count < 1 and time.monotonic() < deadline:
                time.sleep(0.02)
            n = cap.stop()
            self.assertGreaterEqual(n, 1)
            with open(self.path, "rb") as fh:
                head = fh.read(2)
            self.assertEqual(head, b"\xff\xf1", "ADTS header missing")
        finally:
            cap.close()

    def test_repeated_start_closes_previous_file_handle(self):
        cap = AudioCapture("127.0.0.1")
        path2 = os.path.join(self._tmp.name, "out2.aac")
        try:
            cap.start(self.path)
            first_fh = cap._file
            self.assertIsNotNone(first_fh)
            assert first_fh is not None
            self.assertFalse(first_fh.closed)

            cap.start(path2)
            self.assertTrue(first_fh.closed)
            second_fh = cap._file
            self.assertIsNotNone(second_fh)
            self.assertIsNot(second_fh, first_fh)

            cap.stop()
            assert second_fh is not None
            self.assertTrue(second_fh.closed)
        finally:
            cap.close()

    def test_stop_is_idempotent(self):
        cap = AudioCapture("127.0.0.1")
        try:
            cap.start(self.path)
            first = cap.stop()
            second = cap.stop()
            self.assertEqual(first, second)
            self.assertFalse(cap.active)
        finally:
            cap.close()

    def test_close_releases_udp_port(self):
        cap = AudioCapture("127.0.0.1")
        port = cap.port
        cap.close()
        self.assertIsNone(cap._sock)
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.bind(("127.0.0.1", port))
        finally:
            probe.close()

    def test_duration_limit_stops_capture(self):
        cap = AudioCapture("127.0.0.1")
        try:
            cap.start(self.path, duration=0.2)
            cap._thread.join(timeout=3)
            self.assertFalse(cap.active)
        finally:
            cap.close()

    def test_captures_encrypted_aac_frames(self):
        from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

        shk = os.urandom(32)
        nonce8 = os.urandom(8)
        rtp_hdr = b"\x80\x60\x00\x02" + b"\x01\x02\x03\x04\x05\x06\x07\x08"
        aad = rtp_hdr[4:12]
        plain_aac = b"\xde\xad\xbe\xef\xaa\xbb"
        ct_and_tag = ChaCha20Poly1305(shk).encrypt(nonce8.rjust(12, b"\x00"), plain_aac, aad)
        pkt = rtp_hdr + ct_and_tag + nonce8

        cap = AudioCapture("127.0.0.1")
        try:
            cap.start(self.path, shk=shk)
            sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sender.sendto(pkt, ("127.0.0.1", cap.port))
            sender.close()
            import time

            deadline = time.monotonic() + 2.0
            while cap._pkt_count < 1 and time.monotonic() < deadline:
                time.sleep(0.02)
            n = cap.stop()
            self.assertGreaterEqual(n, 1)
            with open(self.path, "rb") as fh:
                data = fh.read()
            self.assertEqual(data[:2], b"\xff\xf1")
            self.assertEqual(data[7 : 7 + len(plain_aac)], plain_aac)
        finally:
            cap.close()


if __name__ == "__main__":
    unittest.main()
