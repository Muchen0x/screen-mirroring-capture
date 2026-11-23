"""Regression tests for the shared HTTP layer used by the receivers.

Run with::

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import socket
import threading
import time
import unittest

from screen_mirroring_capture.http_util import MAX_BODY, ReceiverHTTPServer
from screen_mirroring_capture.upnp import UPnPHandler

_SOAP_HEADERS = (
    b"POST /AVTransport/control HTTP/1.0\r\n"
    b'SOAPAction: "urn:schemas-upnp-org:service:AVTransport:1#SetAVTransportURI"\r\n'
)


class TestUPnPHTTPLayer(unittest.TestCase):
    """The DLNA handler must survive malformed and slow clients."""

    @classmethod
    def setUpClass(cls):
        cls._original_on_url = UPnPHandler.on_url
        UPnPHandler.device_uuid = "uuid:test"
        UPnPHandler.friendly_name = "test"
        cls.urls: list[str] = []
        UPnPHandler.on_url = staticmethod(cls.urls.append)
        cls.server = ReceiverHTTPServer(("127.0.0.1", 0), UPnPHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        UPnPHandler.on_url = cls._original_on_url

    def _request(self, request: bytes, timeout: float = 2.0) -> bytes:
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as sock:
            sock.sendall(request)
            sock.settimeout(timeout)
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

    def test_empty_content_length_still_answers(self):
        """``Content-Length: `` used to raise ValueError and drop the request."""
        data = self._request(_SOAP_HEADERS + b"Content-Length: \r\n\r\n")
        self.assertIn(b"200 OK", data.split(b"\r\n")[0])

    def test_non_numeric_content_length_still_answers(self):
        data = self._request(_SOAP_HEADERS + b"Content-Length: abc\r\n\r\n")
        self.assertIn(b"200 OK", data.split(b"\r\n")[0])

    def test_oversized_body_is_rejected(self):
        data = self._request(
            _SOAP_HEADERS + b"Content-Length: %d\r\n\r\n" % (MAX_BODY + 1)
        )
        self.assertIn(b"413", data.split(b"\r\n")[0])

    def test_body_is_parsed(self):
        body = (
            b'<?xml version="1.0"?><s:Envelope><s:Body>'
            b"<u:SetAVTransportURI><u:CurrentURI>http://example/a.m3u8"
            b"</u:CurrentURI></u:SetAVTransportURI></s:Body></s:Envelope>"
        )
        self.urls.clear()
        data = self._request(
            _SOAP_HEADERS
            + b"Content-Length: %d\r\n\r\n" % len(body)
            + body
        )
        self.assertIn(b"200 OK", data.split(b"\r\n")[0])
        self.assertEqual(self.urls, ["http://example/a.m3u8"])

    def test_stalled_connection_does_not_block_others(self):
        """A client that promises 100 bytes and sends 3 must not freeze the rest."""
        stalled = socket.create_connection(("127.0.0.1", self.port), timeout=3)
        try:
            stalled.sendall(_SOAP_HEADERS + b"Content-Length: 100\r\n\r\nabc")
            time.sleep(0.1)
            started = time.monotonic()
            data = self._request(b"GET /device.xml HTTP/1.0\r\n\r\n")
            elapsed = time.monotonic() - started
        finally:
            stalled.close()
        self.assertIn(b"200 OK", data.split(b"\r\n")[0])
        self.assertLess(elapsed, 1.0, "second request was blocked by the stalled one")


if __name__ == "__main__":
    unittest.main()
