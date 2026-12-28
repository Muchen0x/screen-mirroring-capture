"""Capture AirPlay RTP audio stream to a raw AAC file.

Listens on a UDP port, receives RTP packets from the AirPlay sender,
optionally decrypts with ChaCha20-Poly1305 (using the stream key from
SETUP), strips RTP framing, and writes raw AAC frames to disk.

The output file can be played with::

    ffplay -f aac output.aac
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from typing import BinaryIO, Callable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

log = logging.getLogger(__name__)


class AudioCapture:
    """UDP listener that captures AirPlay RTP audio to a file.

    One instance is shared by the whole AirPlay receiver (see
    ``AirPlayHandler.audio_capture``) because TEARDOWN normally arrives on a
    different TCP connection than SETUP.  All state transitions go through
    ``self._lock`` so the file is closed exactly once and no packet is ever
    written to a closed handle.
    """

    def __init__(
        self, bind_addr: str = "", on_done: Callable[[str], None] | None = None
    ):
        self._sock: socket.socket | None = socket.socket(
            socket.AF_INET, socket.SOCK_DGRAM
        )
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((bind_addr, 0))
        self.port = self._sock.getsockname()[1]
        self._shk: bytes | None = None
        self._cipher: ChaCha20Poly1305 | None = None
        self._duration: float | None = None
        self._running = False
        self._file: BinaryIO | None = None
        self._thread: threading.Thread | None = None
        self._pkt_count = 0
        self._session_gen = 0
        self._on_done = on_done
        self._output_path: str | None = None
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.RLock()

    def start(
        self, output_path: str, shk: bytes | None = None, duration: float | None = None
    ) -> None:
        with self._lifecycle_lock:
            if self._sock is None:
                raise RuntimeError("AudioCapture is closed")
            # Ensure repeated or concurrent start() calls never leak a previous handle or thread.
            if self._running or self._file is not None:
                self.stop()
            cipher = ChaCha20Poly1305(shk) if shk else None
            fh = open(output_path, "wb")
            with self._lock:
                self._session_gen += 1
                gen = self._session_gen
                self._shk = shk
                self._cipher = cipher
                self._duration = duration
                self._output_path = output_path
                self._file = fh
                self._pkt_count = 0
                self._running = True
                self._thread = threading.Thread(target=self._loop, args=(gen, output_path), daemon=True)
                thread = self._thread
            thread.start()
        log.debug(
            "AudioCapture: listening on UDP :%d → %s (shk=%s, duration=%s)",
            self.port,
            output_path,
            "yes" if shk else "no",
            duration,
        )

    def stop(self) -> int:
        """Stop capturing.  Safe to call repeatedly and from several threads."""
        with self._lifecycle_lock:
            with self._lock:
                self._running = False
                thread = self._thread
            if thread and thread is not threading.current_thread():
                thread.join(timeout=2)
            with self._lock:
                self._close_file_locked()
                self._cipher = None
                n = self._pkt_count
        log.debug("AudioCapture: stopped, %d packets captured", n)
        return n

    def close(self) -> None:
        """Stop and release the UDP socket (receiver shutdown path)."""
        with self._lifecycle_lock:
            self.stop()
            with self._lock:
                sock, self._sock = self._sock, None
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    def _close_file_locked(self) -> None:
        if self._file is not None:
            try:
                self._file.close()
            except OSError:
                log.debug("AudioCapture: failed to close output file", exc_info=True)
            self._file = None

    @property
    def active(self) -> bool:
        return self._running

    def _loop(self, gen: int, output_path: str) -> None:
        sock = self._sock
        if sock is None:
            return
        started = time.monotonic()
        sock.settimeout(0.2)
        while self._running:
            if self._duration and (time.monotonic() - started) >= self._duration:
                log.debug("AudioCapture: duration limit reached")
                break
            try:
                data, _ = sock.recvfrom(8192)
                self._handle_packet(data)
            except socket.timeout:
                continue
            except OSError:
                break
        should_notify = False
        with self._lock:
            if self._session_gen == gen:
                self._running = False
                self._close_file_locked()
                should_notify = bool(self._on_done and output_path)
        if should_notify and self._on_done:
            self._on_done(output_path)

    def _handle_packet(self, data: bytes) -> None:
        # Minimum: 12 (RTP header) + 1 (payload) + 16 (tag) + 8 (nonce)
        if len(data) < 37:
            return

        nonce = data[-8:]
        tag = data[-24:-8]
        aad = data[4:12]  # timestamp + SSRC
        payload = data[12:-24]

        if not payload:
            return

        cipher = self._cipher
        if cipher is not None:
            try:
                audio_data = cipher.decrypt(
                    nonce.rjust(12, b"\x00"),
                    payload + tag,
                    aad,
                )
            except (InvalidTag, ValueError):
                # Decryption failed — might be a control packet
                return
        else:
            # No stream key — audio may be unencrypted.
            # Try treating the full payload (without tag/nonce) as audio.
            audio_data = payload

        if audio_data and self._file:
            # Wrap raw AAC frame in ADTS header so the file is playable
            with self._lock:
                if self._file is None:  # stop() won the race
                    return
                try:
                    self._file.write(self._adts_header(len(audio_data)))
                    self._file.write(audio_data)
                except ValueError:
                    log.debug("AudioCapture: write to closed file", exc_info=True)
                    return
                self._pkt_count += 1

    @staticmethod
    def _adts_header(frame_len: int) -> bytes:
        """7-byte ADTS header for AAC-LC, 44100 Hz, stereo."""
        total = frame_len + 7
        return bytes(
            [
                0xFF,
                0xF1,  # MPEG-4, no CRC
                0x50,  # AAC-LC, 44100 Hz
                0x80 | ((total >> 11) & 0x03),
                (total >> 3) & 0xFF,
                ((total & 0x07) << 5) | 0x1F,
                0xFC,  # VBR
            ]
        )
