"""Shared HTTP plumbing for the DLNA / AirPlay receivers.

Two problems are solved here, both of them observable in practice:

* Both receivers used a single-threaded ``HTTPServer``.  An AirPlay control
  channel is kept open for the whole session, so the first connected device
  starved every other request until it disconnected; a client that announced
  a body and then stalled (``Content-Length: 100`` + 3 bytes) froze DLNA
  discovery for good.
* ``Content-Length`` was parsed with ``int(self.headers.get(...))`` on an
  untrusted header, which raises ``ValueError`` for ``Content-Length: `` and
  kills the request without any response.
"""

from __future__ import annotations

import logging
import socket
import sys
from http.server import ThreadingHTTPServer
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - import cycle only for type hints
    from http.server import BaseHTTPRequestHandler

log = logging.getLogger(__name__)

# SOAP and plist bodies are a few KiB at most.  Cap the size so a broken (or
# hostile) client cannot make the receiver allocate an arbitrary amount of
# memory before the request is rejected.
MAX_BODY = 1 << 20  # 1 MiB

# Errors that simply mean "the peer went away"; not worth a traceback.
_QUIET_ERRORS = (
    TimeoutError,
    socket.timeout,
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
)


def content_length(handler: "BaseHTTPRequestHandler") -> int | None:
    """Return the declared body length.

    ``None`` means the request has already been answered with an error and the
    handler must stop.  Missing, empty, malformed and negative values are
    treated as ``0`` — plenty of controllers send ``Content-Length: `` for
    body-less requests.
    """
    raw = handler.headers.get("Content-Length")
    if not raw or not raw.strip():
        return 0
    try:
        length = int(raw.strip())
    except (TypeError, ValueError):
        log.debug("Malformed Content-Length %r from %s", raw, handler.client_address)
        return 0
    if length <= 0:
        return 0
    if length > MAX_BODY:
        log.warning(
            "Rejecting %d-byte body from %s", length, handler.client_address
        )
        try:
            handler.send_error(413, "Request body too large")
        except OSError:
            pass
        return None
    return length


def read_body(handler: "BaseHTTPRequestHandler") -> bytes | None:
    """Read the request body; ``None`` means the request must be abandoned."""
    length = content_length(handler)
    if length is None:
        return None
    if not length:
        return b""
    try:
        return handler.rfile.read(length)
    except _QUIET_ERRORS:
        # The stream is out of sync now; never try to parse another request.
        handler.close_connection = True
        log.debug(
            "Failed to read %d-byte body from %s",
            length,
            handler.client_address,
            exc_info=True,
        )
        return None


class ReceiverHTTPServer(ThreadingHTTPServer):
    """Threaded HTTP server that isolates slow or broken clients.

    Each connection gets its own daemon thread, so a stalled or long-lived
    connection can no longer block the rest of the receiver.
    """

    daemon_threads = True
    request_queue_size = 32

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, _QUIET_ERRORS):
            log.debug("Connection from %s closed: %r", client_address, exc)
            return
        super().handle_error(request, client_address)
