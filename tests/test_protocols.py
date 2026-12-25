"""Tests for the UPnP event-subscription hardening and Cast framing."""

from __future__ import annotations

import socket
import threading
import unittest

from screen_mirroring_capture.cast import _parse_message
from screen_mirroring_capture.http_util import ReceiverHTTPServer
from screen_mirroring_capture.upnp import _MAX_SUBSCRIBERS, UPnPHandler


class TestUPnPSubscribe(unittest.TestCase):
    """SUBSCRIBE must not act as an SSRF proxy nor grow without bound."""

    @classmethod
    def setUpClass(cls):
        cls.server = ReceiverHTTPServer(("127.0.0.1", 0), UPnPHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self):
        with UPnPHandler._subscribers_lock:
            UPnPHandler._subscribers.clear()

    def _request(self, request: bytes) -> bytes:
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as sock:
            sock.sendall(request)
            sock.settimeout(2)
            data = b""
            try:
                while b"\r\n\r\n" not in data:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    data += chunk
            except TimeoutError:
                pass
            return data

    def _subscribe(self, callback: str) -> bytes:
        return self._request(
            b"SUBSCRIBE /AVTransport/event HTTP/1.0\r\n"
            b"NT: upnp:event\r\n"
            b"CALLBACK: <%s>\r\n"
            b"TIMEOUT: Second-300\r\n\r\n" % callback.encode()
        )

    def test_off_host_callback_is_refused(self):
        """A LAN peer must not be able to make us POST to another host."""
        data = self._subscribe("http://10.0.0.1:8080/hijack")
        self.assertIn(b"412", data.split(b"\r\n")[0])
        self.assertEqual(UPnPHandler._subscribers, {})

    def test_hostname_callback_is_refused(self):
        data = self._subscribe("http://example.com/hijack")
        self.assertIn(b"412", data.split(b"\r\n")[0])

    def test_same_host_callback_is_accepted(self):
        data = self._subscribe("http://127.0.0.1:9999/event")
        self.assertIn(b"200 OK", data.split(b"\r\n")[0])
        self.assertIn(b"SID: uuid:", data)
        self.assertEqual(len(UPnPHandler._subscribers), 1)

    def test_subscriber_table_is_bounded(self):
        for i in range(_MAX_SUBSCRIBERS + 5):
            self._subscribe(f"http://127.0.0.1:{9000 + i}/event")
        self.assertEqual(len(UPnPHandler._subscribers), _MAX_SUBSCRIBERS)


class TestCastFraming(unittest.TestCase):
    def test_malformed_protobuf_is_dropped(self):
        self.assertIsNone(_parse_message(b"\xff\xff\xff\xff"))

    def test_empty_protobuf_is_parsed(self):
        msg = _parse_message(b"")
        self.assertIsNotNone(msg)
        self.assertEqual(msg.namespace, "")


class TestReceiverCallbackBoundedPools(unittest.TestCase):
    """UPnPHandler and AirPlayHandler dispatch callbacks via bounded thread pools."""

    def _assert_bounded_pool(self, handler_cls, max_workers: int = 4) -> None:
        import time

        lock = threading.Lock()
        active = 0
        peak = 0
        done = 0
        all_done = threading.Event()
        total = 12

        def work() -> None:
            nonlocal active, peak, done
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.02)
            with lock:
                active -= 1
                done += 1
                if done >= total:
                    all_done.set()

        try:
            for _ in range(total):
                fut = handler_cls._submit_callback(work)
                self.assertIsNotNone(fut)
            self.assertTrue(all_done.wait(timeout=5.0))
            self.assertLessEqual(peak, max_workers)
            self.assertGreaterEqual(peak, 1)
        finally:
            handler_cls.shutdown_executor(wait=True)

        # Post-shutdown submissions are dropped safely without raising
        self.assertIsNone(handler_cls._submit_callback(lambda: None))

    def test_upnp_handler_callback_pool_bounded_and_recycled(self):
        from screen_mirroring_capture.upnp import make_upnp_handler

        bound = make_upnp_handler(device_uuid="uuid:pool-test", friendly_name="TV", on_url=None)
        self._assert_bounded_pool(bound, max_workers=4)

    def test_airplay_handler_callback_pool_bounded_and_recycled(self):
        from screen_mirroring_capture.airplay import AirPlayHandler

        bound = type(
            "TestBoundAirPlayHandler",
            (AirPlayHandler,),
            {
                "_callback_executor": None,
                "_executor_lock": threading.Lock(),
                "_executor_closed": False,
            },
        )
        self._assert_bounded_pool(bound, max_workers=4)


if __name__ == "__main__":
    unittest.main()
