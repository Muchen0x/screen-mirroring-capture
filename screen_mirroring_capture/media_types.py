"""Typed media target trust boundary: separates untrusted remote stream URLs from trusted local files."""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

ALLOWED_REMOTE_SCHEMES: frozenset[str] = frozenset(
    {"http", "https", "rtmp", "rtmps", "rtsp", "rtsps"}
)

FFMPEG_REMOTE_PROTOCOL_WHITELIST = "http,https,tcp,tls,crypto,rtmp,rtmps,rtsp,rtsps,rtp,udp"
FFMPEG_LOCAL_PROTOCOL_WHITELIST = "file"

_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_SCHEME_PREFIX_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


@dataclass(frozen=True)
class RemoteStreamUrl:
    """Validated remote stream URL restricted to safe network streaming protocols."""

    raw: str
    scheme: str
    host: str

    def __str__(self) -> str:
        return self.raw


@dataclass(frozen=True)
class LocalMediaFile:
    """Validated local filesystem media path (rejects UNC shares, file:// URIs, and flags)."""

    path: Path

    @property
    def raw(self) -> str:
        return str(self.path)

    def __str__(self) -> str:
        return str(self.path)


def _has_control_chars(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if code < 0x20 or code == 0x7F:
            return True
    return False


def is_blocked_host(host: str, *, allow_loopback: bool = False) -> bool:
    """Return True when *host* targets a disallowed SSRF destination.

    Allows public hosts and RFC 1918 private LAN addresses (since iOS/Android
    local casting commonly serves media from the sender's LAN IP). Blocks
    unspecified addresses, link-local / cloud metadata ranges (169.254.0.0/16,
    fe80::/10), multicast addresses, and (unless *allow_loopback* is True)
    loopback targets (localhost, 127.0.0.0/8, ::1).
    """
    cleaned = (host or "").strip().strip("[]").rstrip(".").lower()
    if not cleaned:
        return True
    if cleaned == "localhost" or cleaned.endswith(".localhost"):
        return not allow_loopback

    # Strip IPv6 zone identifier if present (e.g. fe80::1%eth0)
    addr_candidate = cleaned.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(addr_candidate)
    except ValueError:
        # Domain name: reject obviously invalid whitespace or null bytes
        return any(ch.isspace() for ch in cleaned)

    if ip.is_unspecified or ip.is_link_local or ip.is_multicast:
        return True
    if ip.is_loopback:
        return not allow_loopback
    return False


def parse_remote_stream_url(raw: str, *, allow_loopback: bool = False) -> RemoteStreamUrl:
    """Parse and validate an untrusted remote stream URL or raise ValueError."""
    if not isinstance(raw, str):
        raise ValueError("URL must be a string")
    if _has_control_chars(raw):
        raise ValueError("URL contains control characters")
    cleaned = raw.strip()
    if not cleaned or cleaned.startswith(("-", "#")):
        raise ValueError("URL is empty or starts with a forbidden prefix")
    if cleaned.startswith(("\\\\", "//")):
        raise ValueError("UNC or scheme-relative URLs are not allowed")

    parts = urlsplit(cleaned)
    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_REMOTE_SCHEMES:
        raise ValueError(f"Disallowed stream URL scheme: {scheme!r}")
    host = parts.hostname or ""
    if not host:
        raise ValueError("URL is missing a hostname")
    if is_blocked_host(host, allow_loopback=allow_loopback):
        raise ValueError(f"Blocked stream URL host: {host!r}")
    # Validate port if specified
    _ = parts.port
    return RemoteStreamUrl(raw=cleaned, scheme=scheme, host=host)


def parse_local_media_file(raw: str) -> LocalMediaFile:
    """Parse and validate a trusted local filesystem media path or raise ValueError."""
    if not isinstance(raw, str):
        raise ValueError("Local path must be a string")
    if _has_control_chars(raw):
        raise ValueError("Local path contains control characters")
    cleaned = raw.strip()
    if not cleaned or cleaned.startswith(("-", "#")):
        raise ValueError("Local path is empty or starts with a forbidden prefix")
    # Explicitly reject UNC network paths (\\server\share, //server/share, \\?\UNC\...)
    if cleaned.startswith(("\\\\", "//")):
        raise ValueError("UNC network paths are not allowed")
    # Reject URI schemes (file://, concat:, subfile:, http://, etc.) while allowing Windows drive letters (C:\...)
    if _SCHEME_PREFIX_RE.match(cleaned) and not _WIN_DRIVE_RE.match(cleaned):
        raise ValueError(f"URI scheme is not a local filesystem path: {cleaned!r}")
    p = Path(cleaned)
    if not p.is_absolute():
        raise ValueError(f"Local media path must be absolute: {cleaned!r}")
    return LocalMediaFile(path=p)


def parse_media_target(
    raw: str,
    *,
    allow_local: bool = False,
    allow_loopback: bool = False,
) -> RemoteStreamUrl | LocalMediaFile:
    """Validate *raw* as either a RemoteStreamUrl or (when *allow_local* is True) a LocalMediaFile."""
    try:
        return parse_remote_stream_url(raw, allow_loopback=allow_loopback)
    except ValueError as remote_err:
        if allow_local:
            try:
                return parse_local_media_file(raw)
            except ValueError:
                pass
        raise remote_err


def is_safe_cast_url(raw: str) -> bool:
    """Strict validation for untrusted URLs arriving over LAN casting protocols."""
    try:
        parse_remote_stream_url(raw, allow_loopback=False)
        return True
    except ValueError:
        return False
