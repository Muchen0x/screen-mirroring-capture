"""Google Cast (Chromecast) receiver — emulates a Chromecast device.

Advertises via mDNS and runs a TLS server implementing the Cast V2
protocol (length-prefixed protobuf CastMessage over TLS on port 8009).

When a sender loads media, we capture the URL.

Protocol wire format (same as pychromecast):
  [4-byte big-endian length][CastMessage protobuf bytes]

Uses the official ``cast_channel.proto`` definition (from Chromium source,
via pychromecast) with the ``protobuf`` library for correct serialization.
"""

from __future__ import annotations

import json
import logging
import socket
import ssl
import struct
import tempfile
import threading
import uuid
import datetime
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from google.protobuf.message import DecodeError

from zeroconf import ServiceInfo, Zeroconf
from zeroconf._exceptions import NonUniqueNameException

from .generated.cast_channel_pb2 import CastMessage  # type: ignore[attr-defined]

log = logging.getLogger(__name__)

_MAX_CLIENTS = 32

NS_CONNECTION = "urn:x-cast:com.google.cast.tp.connection"
NS_HEARTBEAT = "urn:x-cast:com.google.cast.tp.heartbeat"
NS_RECEIVER = "urn:x-cast:com.google.cast.receiver"
NS_MEDIA = "urn:x-cast:com.google.cast.media"


def _build_message(
    source: str,
    dest: str,
    namespace: str,
    payload: str,
) -> bytes:
    """Build a length-prefixed CastMessage ready to send on the wire."""
    msg = CastMessage()
    msg.protocol_version = CastMessage.CASTV2_1_0
    msg.source_id = source
    msg.destination_id = dest
    msg.namespace = namespace
    msg.payload_type = CastMessage.STRING
    msg.payload_utf8 = payload
    serialized = msg.SerializeToString()
    return struct.pack(">I", len(serialized)) + serialized


def _parse_message(data: bytes) -> CastMessage | None:
    """Parse raw protobuf bytes into a CastMessage (``None`` when malformed)."""
    msg = CastMessage()
    try:
        msg.ParseFromString(data)
    except DecodeError:
        log.debug("Cast: dropping malformed protobuf frame (%d bytes)", len(data))
        return None
    return msg


def _payload_dict(msg: CastMessage) -> dict:
    """Extract the JSON payload from a CastMessage as a dict."""
    try:
        data = json.loads(msg.payload_utf8)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, ValueError):
        return {}


_CERT_CACHE_LOCK = threading.Lock()
_CERT_CACHE: tuple[bytes, bytes] | None = None  # (cert_pem, key_pem)


def _get_cached_self_signed_pem() -> tuple[bytes, bytes]:
    """Generate and cache a process-wide self-signed TLS cert+key PEM pair."""
    global _CERT_CACHE
    cached = _CERT_CACHE
    if cached is not None:
        return cached
    with _CERT_CACHE_LOCK:
        if _CERT_CACHE is not None:
            return _CERT_CACHE
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

        now = datetime.datetime.now(datetime.timezone.utc)
        subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "CastReceiver")])
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now)
            .not_valid_after(now + datetime.timedelta(days=365))
            .sign(key, hashes.SHA256())
        )

        key_pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
        cert_pem = cert.public_bytes(serialization.Encoding.PEM)
        _CERT_CACHE = (cert_pem, key_pem)
        return _CERT_CACHE


def _generate_self_signed_cert(tmpdir: str) -> tuple[str, str]:
    """Write the process-cached self-signed cert+key pair into ``tmpdir``."""
    cert_path = str(Path(tmpdir) / "cast.crt")
    key_path = str(Path(tmpdir) / "cast.key")

    cert_pem, key_pem = _get_cached_self_signed_pem()
    with open(key_path, "wb") as f:
        f.write(key_pem)
    with open(cert_path, "wb") as f:
        f.write(cert_pem)

    return cert_path, key_path


class CastReceiver:
    """Google Cast receiver: mDNS + TLS protobuf server on port 8009."""

    def __init__(
        self,
        friendly_name: str,
        local_ip: str,
        port: int,
        on_url: Callable[[str], None],
        on_play: Callable[[], None] | None = None,
        bind_ip: str | None = None,
    ):
        self._name = friendly_name
        self._ip = local_ip
        self._port = port
        self._on_url = on_url
        self._on_play = on_play
        self._bind_ip = bind_ip
        self._zc: Zeroconf | None = None
        self._info: ServiceInfo | None = None
        self._stop_event = threading.Event()
        self._server_sock: socket.socket | None = None
        self._tmpdir: tempfile.TemporaryDirectory | None = None
        self._device_uuid: str = uuid.uuid4().hex[:16]
        self._clients: set[socket.socket] = set()
        self._clients_lock = threading.Lock()
        self._callback_lock = threading.Lock()
        self._callback_executor: ThreadPoolExecutor | None = None
        self._callback_closed = False

    def _submit_callback(self, fn: Callable[[], None]) -> bool:
        """Dispatch a callback on the bounded pool (max_workers=2); returns False if stopped."""
        def _run() -> None:
            try:
                fn()
            except Exception:
                log.debug("Cast: callback failed", exc_info=True)

        with self._callback_lock:
            if self._callback_closed or self._stop_event.is_set():
                return False
            if self._callback_executor is None:
                self._callback_executor = ThreadPoolExecutor(
                    max_workers=2,
                    thread_name_prefix="smc-cast-cb",
                )
            try:
                self._callback_executor.submit(_run)
                return True
            except RuntimeError:
                return False

    def start(self) -> None:
        """Start the receiver; rolls back every allocated resource on failure."""
        self._stop_event.clear()  # allow restarting after a previous stop()
        with self._callback_lock:
            self._callback_closed = False
        self._tmpdir = tempfile.TemporaryDirectory()
        try:
            self._start()
        except Exception:
            log.debug("Cast: start failed, rolling back", exc_info=True)
            self.stop()
            raise

    def _start(self) -> None:
        tmpdir = self._tmpdir
        assert tmpdir is not None
        cert, key = _generate_self_signed_cert(tmpdir.name)

        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)

        raw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            raw.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            raw.bind((self._bind_ip or "", self._port))
            raw.listen(5)
            raw.settimeout(2.0)
            self._server_sock = ctx.wrap_socket(raw, server_side=True)
        except Exception:
            raw.close()
            raise

        threading.Thread(target=self._accept_loop, daemon=True).start()

        device_uuid = self._device_uuid
        self._info = ServiceInfo(
            "_googlecast._tcp.local.",
            f"Chromecast-{device_uuid}._googlecast._tcp.local.",
            addresses=[socket.inet_aton(self._ip)],
            port=self._port,
            properties={
                "id": device_uuid,
                "cd": device_uuid,
                "rm": "",
                "ve": "05",
                "md": "Chromecast",
                "ic": "/setup/icon.png",
                "fn": self._name,
                "ca": "4101",
                "st": "0",
                "bs": "FA8FCA771B27",
                "nf": "1",
                "rs": "",
            },
        )
        self._zc = Zeroconf(interfaces=[self._ip])
        try:
            self._zc.register_service(self._info)
            log.debug("Cast advertised on %s:%d", self._ip, self._port)
        except NonUniqueNameException:
            log.warning(
                "Cast service name already exists on network, "
                "advertising skipped (service still accepts direct connections)"
            )

    def stop(self) -> None:
        self._stop_event.set()
        if self._zc is not None:
            try:
                if self._info is not None:
                    self._zc.unregister_service(self._info)
            except Exception:
                log.debug("Cast: unregister failed", exc_info=True)
            finally:
                self._zc.close()
                self._zc = None
                self._info = None
        if self._server_sock is not None:
            try:
                self._server_sock.close()
            except OSError:
                pass
            self._server_sock = None
        with self._clients_lock:
            clients = list(self._clients)
            self._clients.clear()
        for conn in clients:
            try:
                conn.close()
            except OSError:
                pass
        if self._tmpdir is not None:
            self._tmpdir.cleanup()
            self._tmpdir = None
        with self._callback_lock:
            self._callback_closed = True
            executor = self._callback_executor
            self._callback_executor = None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    def _accept_loop(self) -> None:
        while not self._stop_event.is_set():
            sock = self._server_sock
            if sock is None:
                break
            try:
                conn, addr = sock.accept()
                with self._clients_lock:
                    if len(self._clients) >= _MAX_CLIENTS:
                        log.debug(
                            "Cast: max concurrent clients (%d) reached, rejecting %s",
                            _MAX_CLIENTS,
                            addr,
                        )
                        try:
                            conn.close()
                        except OSError:
                            pass
                        continue
                    self._clients.add(conn)
                log.debug("Cast connection from %s", addr)
                try:
                    threading.Thread(
                        target=self._handle_client,
                        args=(conn,),
                        daemon=True,
                    ).start()
                except Exception:
                    with self._clients_lock:
                        self._clients.discard(conn)
                    try:
                        conn.close()
                    except OSError:
                        pass
                    raise
            except socket.timeout:
                continue
            except ssl.SSLEOFError:
                # Client disconnected during SSL handshake - normal for Cast protocol
                log.debug("Cast client disconnected during handshake")
                continue
            except (OSError, ssl.SSLError):
                if not self._stop_event.is_set():
                    log.debug("Cast accept error", exc_info=True)
                break

    def _handle_client(self, conn: ssl.SSLSocket) -> None:
        conn.settimeout(60.0)
        with self._clients_lock:
            self._clients.add(conn)
        try:
            while not self._stop_event.is_set():
                header = self._recv_exact(conn, 4)
                if not header:
                    break
                length = struct.unpack(">I", header)[0]
                if length > 65536:
                    break
                data = self._recv_exact(conn, length)
                if data is None:
                    break

                msg = _parse_message(data)
                if msg is None:
                    # Frame boundaries are intact, so a single bad protobuf
                    # payload must not kill the whole connection.
                    continue
                payload = _payload_dict(msg)
                source = msg.source_id
                dest = msg.destination_id
                ns = msg.namespace

                if ns == NS_CONNECTION:
                    resp = json.dumps({"type": "CONNECTED"})
                    conn.sendall(_build_message(dest, source, NS_CONNECTION, resp))

                elif ns == NS_HEARTBEAT:
                    if payload.get("type") == "PING":
                        resp = json.dumps({"type": "PONG"})
                        conn.sendall(_build_message(dest, source, NS_HEARTBEAT, resp))

                elif ns == NS_RECEIVER:
                    self._handle_receiver(conn, payload, source, dest)

                elif ns == NS_MEDIA:
                    self._handle_media(conn, payload, source, dest)

        except (OSError, ssl.SSLError, ConnectionResetError):
            pass
        except Exception:
            # Never let one malformed frame spam stderr from a worker thread.
            log.debug("Cast: client handler error", exc_info=True)
        finally:
            with self._clients_lock:
                self._clients.discard(conn)
            try:
                conn.close()
            except OSError:
                pass

    def _handle_receiver(
        self,
        conn: ssl.SSLSocket,
        payload: dict,
        source: str,
        dest: str,
    ) -> None:
        req_type = payload.get("type", "")
        request_id = payload.get("requestId", 0)
        status = {
            "applications": [
                {
                    "appId": payload.get("appId", "CC1AD845"),
                    "displayName": "Default Media Receiver",
                    "isIdleScreen": False,
                    "sessionId": "session-1",
                    "statusText": "",
                    "transportId": "transport-1",
                }
            ],
            "volume": {
                "controlType": "attenuation",
                "level": 1.0,
                "muted": False,
                "stepInterval": 0.05,
            },
        }
        if req_type in ("GET_STATUS", "LAUNCH"):
            resp = json.dumps(
                {
                    "requestId": request_id,
                    "type": "RECEIVER_STATUS",
                    "status": status,
                }
            )
            conn.sendall(_build_message(dest, source, NS_RECEIVER, resp))

    def _handle_media(
        self,
        conn: ssl.SSLSocket,
        payload: dict,
        source: str,
        dest: str,
    ) -> None:
        req_type = payload.get("type", "")
        request_id = payload.get("requestId", 0)

        if req_type == "LOAD":
            media = payload.get("media", {})
            url = media.get("contentId") or media.get("contentUrl", "")
            if url:
                log.debug("Cast captured URL: %s", url)
                self._on_url(url)
                if self._on_play:
                    self._submit_callback(self._on_play)
            # Respond with IDLE/FINISHED so the sender exits casting UI.
            resp = json.dumps(
                {
                    "requestId": request_id,
                    "type": "MEDIA_STATUS",
                    "status": [
                        {
                            "mediaSessionId": 1,
                            "playbackRate": 1,
                            "playerState": "IDLE",
                            "idleReason": "FINISHED",
                            "currentTime": 0,
                            "supportedMediaCommands": 15,
                            "volume": {"level": 1, "muted": False},
                        }
                    ],
                }
            )
            conn.sendall(_build_message(dest, source, NS_MEDIA, resp))

        elif req_type == "GET_STATUS":
            resp = json.dumps(
                {
                    "requestId": request_id,
                    "type": "MEDIA_STATUS",
                    "status": [],
                }
            )
            conn.sendall(_build_message(dest, source, NS_MEDIA, resp))

    @staticmethod
    def _recv_exact(conn: ssl.SSLSocket, n: int) -> bytes | None:
        buf = bytearray()
        while len(buf) < n:
            try:
                chunk = conn.recv(n - len(buf))
            except (OSError, ssl.SSLError):
                return None
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)
