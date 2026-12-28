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


class TestAirPlayAndCastHardening(unittest.TestCase):
    def test_airplay_start_survives_non_unique_name_exception(self) -> None:
        import http.client
        from unittest import mock

        from zeroconf._exceptions import NonUniqueNameException

        import screen_mirroring_capture.airplay as airplay_mod

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]

        fake_zc = mock.MagicMock()
        fake_zc.register_service.side_effect = NonUniqueNameException()

        with mock.patch.object(airplay_mod, "Zeroconf", return_value=fake_zc):
            recv = airplay_mod.AirPlayReceiver(
                friendly_name="MAGI",
                local_ip="127.0.0.1",
                port=port,
                on_url=lambda _u: None,
                bind_ip="127.0.0.1",
            )
            recv.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
                try:
                    conn.request("GET", "/playback-info")
                    resp = conn.getresponse()
                    resp.read()
                    self.assertEqual(resp.status, 200)
                finally:
                    conn.close()
            finally:
                recv.stop()
            fake_zc.close.assert_called_once()

    def test_cast_accept_loop_enforces_max_clients_cap(self) -> None:
        from unittest import mock

        import screen_mirroring_capture.cast as cast_mod

        recv = cast_mod.CastReceiver("TV", "127.0.0.1", 8009, lambda _u: None)
        gate = threading.Event()
        entered = threading.Event()
        entered_count = 0
        count_lock = threading.Lock()
        handled_conns: list[object] = []

        def fake_handle(conn) -> None:
            nonlocal entered_count
            with count_lock:
                handled_conns.append(conn)
                entered_count += 1
                if entered_count >= 2:
                    entered.set()
            gate.wait(timeout=3.0)
            with recv._clients_lock:
                recv._clients.discard(conn)
            conn.close()

        conns = [mock.MagicMock(name=f"conn_{i}") for i in range(4)]
        idx = 0

        def fake_accept():
            nonlocal idx
            if idx < len(conns):
                c = conns[idx]
                idx += 1
                return c, ("127.0.0.1", 50000 + idx)
            recv._stop_event.set()
            raise OSError("done")

        fake_server = mock.MagicMock()
        fake_server.accept.side_effect = fake_accept
        recv._server_sock = fake_server

        with (
            mock.patch.object(cast_mod, "_MAX_CLIENTS", 2),
            mock.patch.object(recv, "_handle_client", side_effect=fake_handle),
        ):
            recv._accept_loop()
            self.assertTrue(entered.wait(timeout=2.0))
            with recv._clients_lock:
                self.assertLessEqual(len(recv._clients), 2)
            # Excess connections beyond _MAX_CLIENTS=2 were rejected & closed immediately
            conns[2].close.assert_called_once()
            conns[3].close.assert_called_once()
            self.assertEqual(len(handled_conns), 2)
            gate.set()

        # Wait briefly for worker threads to discard active connections
        import time

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with recv._clients_lock:
                if not recv._clients:
                    break
            time.sleep(0.01)
        with recv._clients_lock:
            self.assertEqual(len(recv._clients), 0)
        recv.stop()


if __name__ == "__main__":
    unittest.main()
