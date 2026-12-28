"""Regression tests for AirPlay pairing (TLV / HapSession / HAPSocket) and handler isolation."""

from __future__ import annotations

import os
import socket
import unittest

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import x25519

from screen_mirroring_capture.pairing import (
    HapSession,
    HAPSocket,
    _cc_encrypt,
    _hkdf_expand,
    _hkdf_extract,
    _Tag,
    _tlv_decode,
    _tlv_encode,
)
from screen_mirroring_capture.upnp import make_upnp_handler


class TestTLV(unittest.TestCase):
    def test_encode_decode_roundtrip_exact_multiples_of_255(self):
        for size in (0, 1, 255, 256, 510, 600):
            payload = bytes(i % 256 for i in range(size))
            encoded = _tlv_encode([_Tag.PUBLICKEY, payload, _Tag.STATE, b"\x01"])
            decoded = _tlv_decode(encoded)
            self.assertEqual(decoded[_Tag.PUBLICKEY], payload, f"failed for size={size}")
            self.assertEqual(decoded[_Tag.STATE], b"\x01")

    def test_decode_handles_truncated_input_without_raising(self):
        self.assertEqual(_tlv_decode(b""), {})
        # Dangling single byte (no length byte)
        self.assertEqual(_tlv_decode(b"\x06"), {})
        # Declared length exceeds remaining bytes
        self.assertEqual(_tlv_decode(b"\x06\x01\x01\x03\x20abc"), {_Tag.STATE: b"\x01"})


class TestHapSession(unittest.TestCase):
    def test_out_of_order_and_missing_fields_return_error_tlv(self):
        sess = HapSession()
        # M3 before M1 must not raise AssertionError
        resp = _tlv_decode(sess.pair_setup(_tlv_encode([_Tag.STATE, b"\x03"])))
        self.assertEqual(resp.get(_Tag.STATE), b"\x04")
        self.assertIn(_Tag.ERROR, resp)

        # Missing PUBLICKEY/PROOF after M1
        sess.pair_setup(_tlv_encode([_Tag.STATE, b"\x01"]))
        resp2 = _tlv_decode(sess.pair_setup(_tlv_encode([_Tag.STATE, b"\x03"])))
        self.assertIn(_Tag.ERROR, resp2)

        # pair_verify missing STATE / invalid key / short ciphertext
        resp3 = _tlv_decode(sess.pair_verify(b""))
        self.assertIn(_Tag.ERROR, resp3)
        resp4 = _tlv_decode(
            sess.pair_verify(_tlv_encode([_Tag.STATE, b"\x01", _Tag.PUBLICKEY, b"short"]))
        )
        self.assertIn(_Tag.ERROR, resp4)
        resp5 = _tlv_decode(
            sess.pair_verify(_tlv_encode([_Tag.STATE, b"\x03", _Tag.ENCRYPTEDDATA, b"short"]))
        )
        self.assertIn(_Tag.ERROR, resp5)

    def test_pair_verify_happy_path(self):
        sess = HapSession()
        cli_priv = x25519.X25519PrivateKey.generate()
        cli_pub = cli_priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        m2 = _tlv_decode(
            sess.pair_verify(_tlv_encode([_Tag.STATE, b"\x01", _Tag.PUBLICKEY, cli_pub]))
        )
        self.assertEqual(m2.get(_Tag.STATE), b"\x02")
        srv_pub = m2[_Tag.PUBLICKEY]
        shared = cli_priv.exchange(x25519.X25519PublicKey.from_public_bytes(srv_pub))
        prk = _hkdf_extract(b"Pair-Verify-Encrypt-Salt", shared)
        skey = _hkdf_expand(prk, b"Pair-Verify-Encrypt-Info", 32)
        enc, tag = _cc_encrypt(skey, b"PV-Msg03", b"ok")
        m4 = _tlv_decode(
            sess.pair_verify(_tlv_encode([_Tag.STATE, b"\x03", _Tag.ENCRYPTEDDATA, enc + tag]))
        )
        self.assertEqual(m4.get(_Tag.STATE), b"\x04")
        self.assertNotIn(_Tag.ERROR, m4)
        self.assertTrue(sess.encrypted)


class TestHAPSocket(unittest.TestCase):
    def test_roundtrip_and_small_recv_into(self):
        s1, s2 = socket.socketpair()
        try:
            shared = os.urandom(32)
            # Server sends with out_key (Read), client decrypts with in_key (Write).
            # Swap keys on the peer side to test full wire compatibility.
            writer = HAPSocket(s1, shared)
            reader = HAPSocket(s2, shared)
            reader._in_cipher = writer._out_cipher

            payload = os.urandom(2500)  # spans multiple 1024-byte HAP blocks
            writer.sendall(payload)

            received = bytearray()
            small_buf = bytearray(73)
            while len(received) < len(payload):
                n = reader.recv_into(small_buf, len(small_buf))
                self.assertGreater(n, 0)
                self.assertLessEqual(n, len(small_buf))
                received.extend(small_buf[:n])
            self.assertEqual(bytes(received), payload)
        finally:
            s1.close()
            s2.close()

    def test_truncated_header_returns_empty_without_struct_error(self):
        s1, s2 = socket.socketpair()
        try:
            reader = HAPSocket(s2, os.urandom(32))
            s1.sendall(b"\x10")
            s1.close()
            self.assertEqual(reader.recv(64), b"")
        finally:
            s2.close()


class TestUPnPHandlerIsolation(unittest.TestCase):
    def test_bound_handlers_do_not_share_state(self):
        urls_a: list[str] = []
        urls_b: list[str] = []
        h_a = make_upnp_handler(device_uuid="uuid:a", friendly_name="A", on_url=urls_a.append)
        h_b = make_upnp_handler(device_uuid="uuid:b", friendly_name="B", on_url=urls_b.append)
        h_a._subscribers["sid-1"] = ("cb-a", 999999999.0)
        h_a._captured = True
        self.assertEqual(h_b._subscribers, {})
        self.assertFalse(h_b._captured)
        self.assertIsNot(h_a._subscribers_lock, h_b._subscribers_lock)


if __name__ == "__main__":
    unittest.main()
