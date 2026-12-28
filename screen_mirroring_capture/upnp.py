"""UPnP HTTP handler for device description and SOAP control.

Serves the device/service XML descriptors over HTTP, and handles
incoming SOAP actions — most importantly ``SetAVTransportURI`` which
carries the video URL we want to capture.
"""

from __future__ import annotations

import html
import ipaddress
import logging
import re
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler
from typing import Any, Callable
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from . import descriptors
from .http_util import read_body
from .media_types import is_safe_cast_url

log = logging.getLogger(__name__)

# Event subscribers are bounded: every NOTIFY runs on a bounded callback pool,
# and a controller never needs more than a couple of subscriptions.
_MAX_SUBSCRIBERS = 32
_SUBSCRIBER_TTL = 1800.0  # seconds, also the TIMEOUT we advertise
_CALLBACK_MAX_WORKERS = 4

_LAST_CHANGE_STOPPED = (
    "&lt;Event xmlns=&quot;urn:schemas-upnp-org:metadata-1-0/AVT/&quot;&gt;"
    "&lt;InstanceID val=&quot;0&quot;&gt;"
    "&lt;TransportState val=&quot;STOPPED&quot;/&gt;"
    "&lt;/InstanceID&gt;"
    "&lt;/Event&gt;"
)

_NOTIFY_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>\n'
    '<e:propertyset xmlns:e="urn:schemas-upnp-org:event-1-0">\n'
    "  <e:property>\n"
    "    <LastChange>{last_change}</LastChange>\n"
    "  </e:property>\n"
    "</e:propertyset>"
)


def _send_notify(callback_url: str, sid: str) -> None:
    """Send a UPnP NOTIFY event with TransportState=STOPPED."""
    body = _NOTIFY_BODY.format(last_change=_LAST_CHANGE_STOPPED).encode()
    try:
        req = Request(
            callback_url,
            data=body,
            method="NOTIFY",
            headers={
                "Content-Type": 'text/xml; charset="utf-8"',
                "NT": "upnp:event",
                "NTS": "upnp:propchange",
                "SID": sid,
                "SEQ": "0",
                "Content-Length": str(len(body)),
            },
        )
        urlopen(req, timeout=3)
    except Exception:
        log.debug("Failed to send NOTIFY to %s", callback_url, exc_info=True)


def _parse_timeout(raw: str) -> float:
    """Parse a UPnP ``TIMEOUT`` header, clamped to our maximum lifetime."""
    raw = (raw or "").strip()
    if raw.lower() == "second-infinite":
        return _SUBSCRIBER_TTL
    m = re.fullmatch(r"Second-(\d+)", raw, re.IGNORECASE)
    if not m:
        return _SUBSCRIBER_TTL
    return max(60.0, min(float(m.group(1)), _SUBSCRIBER_TTL))


def _callback_allowed(url: str, peer_ip: str) -> bool:
    """Only accept a CALLBACK pointing back at the requesting device.

    ``_send_notify`` POSTs to this URL, so without the check any host on the
    LAN could make the renderer hit an arbitrary endpoint (router admin page,
    internal API, …) — a classic SSRF.
    """
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme != "http" or not parsed.hostname:
        return False
    try:
        host = ipaddress.ip_address(parsed.hostname)
        peer = ipaddress.ip_address(peer_ip)
    except ValueError:
        # A hostname would require DNS resolution; refuse instead of guessing.
        return False
    if host == peer:
        return True
    return host.is_loopback and peer.is_loopback


class UPnPHandler(BaseHTTPRequestHandler):
    """HTTP request handler for a fake DLNA MediaRenderer."""

    # Idle/stalled connections are dropped instead of holding a thread forever.
    timeout = 60

    device_uuid: str = ""
    friendly_name: str = ""
    on_url: Callable[[str], None] | None = None
    on_play: Callable[[], None] | None = None
    _captured: bool = False
    # sid -> (callback URL, monotonic expiry)
    _subscribers: dict[str, tuple[str, float]] = {}
    _subscribers_lock = threading.Lock()
    _callback_executor: ThreadPoolExecutor | None = None
    _executor_lock = threading.Lock()
    _executor_closed: bool = False

    @classmethod
    def _get_callback_executor(cls) -> ThreadPoolExecutor | None:
        with cls._executor_lock:
            if cls._executor_closed:
                return None
            if cls._callback_executor is None:
                cls._callback_executor = ThreadPoolExecutor(
                    max_workers=_CALLBACK_MAX_WORKERS,
                    thread_name_prefix="smc-upnp-cb",
                )
            return cls._callback_executor

    @classmethod
    def _submit_callback(cls, fn: Callable[..., Any], *args: Any) -> Future | None:
        executor = cls._get_callback_executor()
        if executor is None:
            return None
        try:
            return executor.submit(fn, *args)
        except RuntimeError:
            log.debug("UPnP callback executor already shut down; dropping callback")
            return None

    @classmethod
    def shutdown_executor(cls, *, wait: bool = False) -> None:
        """Gracefully shut down this handler class's bounded callback thread pool."""
        with cls._executor_lock:
            cls._executor_closed = True
            executor = cls._callback_executor
            cls._callback_executor = None
        if executor is not None:
            executor.shutdown(wait=wait, cancel_futures=True)

    def log_message(self, *_):
        pass

    def do_GET(self):
        routes = {
            "/device.xml": descriptors.DEVICE.format(
                friendly_name=html.escape(self.friendly_name),
                uuid=html.escape(self.device_uuid),
            ),
            "/AVTransport/scpd.xml": descriptors.AVTRANSPORT_SCPD,
            "/RenderingControl/scpd.xml": descriptors.RENDERING_SCPD,
            "/ConnectionManager/scpd.xml": descriptors.CONNMGR_SCPD,
        }
        body = routes.get(self.path)
        if body:
            self._xml(200, body.encode())
        else:
            self._xml(404, b"Not Found")

    def do_POST(self):
        raw = read_body(self)
        if raw is None:
            return
        body = raw.decode("utf-8", errors="replace")
        action = self.headers.get("SOAPAction", "")

        if "SetAVTransportURI" in action:
            self._on_set_uri(body)
        elif "GetTransportInfo" in action:
            state = "PLAYING" if self._captured else "STOPPED"
            self._xml(
                200,
                descriptors.soap_response(
                    "GetTransportInfo",
                    "AVTransport",
                    f"<CurrentTransportState>{state}</CurrentTransportState>"
                    "<CurrentTransportStatus>OK</CurrentTransportStatus>"
                    "<CurrentSpeed>1</CurrentSpeed>",
                ),
            )
        elif "GetPositionInfo" in action:
            self._xml(
                200,
                descriptors.soap_response(
                    "GetPositionInfo",
                    "AVTransport",
                    "<Track>1</Track><TrackDuration>00:00:00</TrackDuration>"
                    "<TrackMetaData/><TrackURI/>"
                    "<RelTime>00:00:00</RelTime><AbsTime>00:00:00</AbsTime>"
                    "<RelCount>0</RelCount><AbsCount>0</AbsCount>",
                ),
            )
        elif "GetVolume" in action:
            self._xml(
                200,
                descriptors.soap_response(
                    "GetVolume",
                    "RenderingControl",
                    "<CurrentVolume>50</CurrentVolume>",
                ),
            )
        elif "GetProtocolInfo" in action:
            self._xml(
                200,
                descriptors.soap_response(
                    "GetProtocolInfo",
                    "ConnectionManager",
                    "<Source/><Sink>"
                    "http-get:*:video/mp4:*,"
                    "http-get:*:video/x-matroska:*,"
                    "http-get:*:video/x-msvideo:*,"
                    "http-get:*:video/x-flv:*,"
                    "http-get:*:video/x-ms-wmv:*,"
                    "http-get:*:video/mpeg:*,"
                    "http-get:*:video/webm:*,"
                    "http-get:*:video/3gpp:*,"
                    "http-get:*:video/quicktime:*,"
                    "http-get:*:video/m3u8:*,"
                    "http-get:*:application/vnd.apple.mpegurl:*,"
                    "http-get:*:application/x-mpegURL:*,"
                    "http-get:*:audio/mpeg:*,"
                    "http-get:*:audio/mp4:*,"
                    "http-get:*:audio/x-ms-wma:*,"
                    "http-get:*:audio/flac:*,"
                    "http-get:*:audio/ogg:*,"
                    "http-get:*:audio/wav:*"
                    "</Sink>",
                ),
            )
        elif "Play" in action:
            if self.on_play:
                type(self)._submit_callback(self.on_play)
            self._xml(200, descriptors.soap_response("Play", "AVTransport"))
        elif "Stop" in action:
            self._xml(200, descriptors.soap_response("Stop", "AVTransport"))
        else:
            name = next(
                (n for n in ("Pause",) if n in action),
                "Unknown",
            )
            svc = (
                "AVTransport"
                if "AVTransport" in self.path
                else "RenderingControl"
                if "Rendering" in self.path
                else "ConnectionManager"
            )
            self._xml(200, descriptors.soap_response(name, svc))

    def do_SUBSCRIBE(self):
        sid = self.headers.get("SID", "").strip()
        callback = self.headers.get("CALLBACK", "")
        ttl = _parse_timeout(self.headers.get("TIMEOUT", ""))
        m = re.search(r"<(.+?)>", callback)
        callback_url = m.group(1).strip() if m else ""

        if not callback_url and not sid:
            self._refuse(412, "Missing CALLBACK")
            return
        if callback_url and not _callback_allowed(
            callback_url, self.client_address[0]
        ):
            log.warning(
                "SUBSCRIBE from %s: refusing off-host CALLBACK %r",
                self.client_address[0],
                callback_url,
            )
            self._refuse(412, "CALLBACK host not allowed")
            return

        is_new = False
        cls = type(self)
        with cls._subscribers_lock:
            _prune_subscribers_locked(cls._subscribers)
            existing = cls._subscribers.get(sid) if sid else None
            if existing is not None:
                # Re-SUBSCRIBE with the same SID renews the lease.
                callback_url = callback_url or existing[0]
                cls._subscribers[sid] = (
                    callback_url,
                    time.monotonic() + ttl,
                )
            else:
                if not callback_url:
                    self._refuse(412, "Unknown SID")
                    return
                if len(cls._subscribers) >= _MAX_SUBSCRIBERS:
                    oldest = min(
                        cls._subscribers,
                        key=lambda k: cls._subscribers[k][1],
                    )
                    cls._subscribers.pop(oldest, None)
                    log.debug("SUBSCRIBE: evicted oldest subscriber %s", oldest)
                sid = f"uuid:{uuid.uuid4()}"
                cls._subscribers[sid] = (
                    callback_url,
                    time.monotonic() + ttl,
                )
                is_new = True

        if is_new:
            log.debug("SUBSCRIBE from %s (SID=%s)", callback_url, sid)
            # UPnP spec: send initial event with current state (SEQ=0)
            cls._submit_callback(_send_notify, callback_url, sid)

        self.send_response(200)
        self.send_header("SID", sid)
        self.send_header("TIMEOUT", f"Second-{int(ttl)}")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_UNSUBSCRIBE(self):
        sid = self.headers.get("SID", "")
        cls = type(self)
        with cls._subscribers_lock:
            _prune_subscribers_locked(cls._subscribers)
            cls._subscribers.pop(sid, None)
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _on_set_uri(self, body: str) -> None:
        # Controllers may or may not use a namespace prefix (<u:CurrentURI>).
        m = re.search(
            r"<(?:[\w.-]+:)?CurrentURI[^>]*>(.*?)</(?:[\w.-]+:)?CurrentURI>",
            body,
            re.DOTALL,
        )
        if m and self.on_url:
            url = html.unescape(m.group(1).strip())
            if is_safe_cast_url(url):
                cls = type(self)
                cls._captured = True
                self.on_url(url)

                # Notify subscribers that a URI was set (stopped state)
                def _delayed_stop():
                    time.sleep(1)
                    cls._notify_stopped()

                cls._submit_callback(_delayed_stop)
            else:
                log.warning("DLNA rejected unsafe media URL: %r", url)
        self._xml(200, descriptors.soap_response("SetAVTransportURI", "AVTransport"))

    @classmethod
    def _notify_stopped(cls) -> None:
        """Send LastChange STOPPED event to all AVTransport subscribers."""
        with cls._subscribers_lock:
            _prune_subscribers_locked(cls._subscribers)
            subs = dict(cls._subscribers)
        for sid, (url, _expiry) in subs.items():
            cls._submit_callback(_send_notify, url, sid)

    def _refuse(self, code: int, reason: str) -> None:
        log.debug("Refusing %s %s: %s", self.command, self.path, reason)
        self._xml(code, reason.encode())

    def _xml(self, code: int, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", 'text/xml; charset="utf-8"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def make_upnp_handler(
    *,
    device_uuid: str,
    friendly_name: str,
    on_url: Callable[[str], None] | None,
    on_play: Callable[[], None] | None = None,
) -> type[UPnPHandler]:
    """Build an isolated UPnPHandler subclass so concurrent runs never share state."""
    return type(
        "BoundUPnPHandler",
        (UPnPHandler,),
        {
            "device_uuid": device_uuid,
            "friendly_name": friendly_name,
            "on_url": staticmethod(on_url) if on_url is not None else None,
            "on_play": staticmethod(on_play) if on_play is not None else None,
            "_captured": False,
            "_subscribers": {},
            "_subscribers_lock": threading.Lock(),
            "_callback_executor": None,
            "_executor_lock": threading.Lock(),
            "_executor_closed": False,
        },
    )


def _prune_subscribers_locked(
    subscribers: dict[str, tuple[str, float]] | None = None,
) -> None:
    """Drop expired subscriptions.  Caller must hold ``_subscribers_lock``."""
    target = UPnPHandler._subscribers if subscribers is None else subscribers
    now = time.monotonic()
    expired = [sid for sid, (_url, expiry) in target.items() if expiry <= now]
    for sid in expired:
        del target[sid]
