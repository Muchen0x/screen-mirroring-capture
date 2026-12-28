"""LAN discovery self-diagnostics and redacted diagnostic bundle export."""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import socket
import sys
import zipfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from . import PROTOCOLS
from .net import get_lan_ip, list_adapters
from .storage import (
    _DEFAULT_PORTS,
    LOG_DIR,
    _find_tool,
    _load_config,
    _load_history,
    _load_recent_logs,
    _parse_port,
)

# Case-insensitive sensitive query parameter names to mask with "***"
SENSITIVE_QUERY_KEYS: frozenset[str] = frozenset(
    {
        "token",
        "access_token",
        "auth",
        "auth_key",
        "auth_token",
        "id_token",
        "refresh_token",
        "sign",
        "signature",
        "sig",
        "key",
        "api_key",
        "apikey",
        "secret",
        "password",
        "passwd",
        "pwd",
        "cookie",
        "session",
        "sessionid",
        "sid",
        "expires",
        "e",
        "st",
        "k",
        "txsecret",
        "txtime",
        "wssecret",
        "wstime",
        "credential",
        "credentials",
        "ticket",
    }
)

_SENSITIVE_KEY_SUFFIXES = ("_token", "_secret", "_key", "_sig", "_signature", "_auth", "_password", "_passwd")

# VPN / virtual network adapter detection keywords (lowercase)
_VPN_VIRTUAL_KEYWORDS: tuple[str, ...] = (
    "wireguard",
    "tailscale",
    "zerotier",
    "clash",
    "mihomo",
    "sing-box",
    "openvpn",
    "nordlynx",
    "warp",
    "tap",
    "tun",
    "utun",
    "hyper-v",
    "vethernet",
    "vmware",
    "vmnet",
    "virtualbox",
    "vbox",
    "wsl",
    "docker",
    "veth",
    "radmin",
    "hamachi",
    "virtual",
    "pseudo",
    "vpn",
    "proxy",
)

_VPN_TOKEN_RE = re.compile(
    r"(?:^|[^a-z0-9])(tap|tun|utun|wg\d*|vpn|wsl|vbox)(?:$|[^a-z0-9])",
    re.IGNORECASE,
)

_URL_RE = re.compile(r"(?:https?|rtmps?|rtsps?|wss?)://[^\s\"'<>\]\)\}]+", re.IGNORECASE)
_AUTH_HEADER_RE = re.compile(
    r"(?im)\b(Authorization|Cookie|Set-Cookie|X-Api-Key|X-Auth-Token)\s*:\s*([^\r\n]+)"
)
_BEARER_TOKEN_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-~+/]+=*")
_WIN_USER_BSLASH_RE = re.compile(r"(?i)\b([A-Z]:\\Users\\)([^\\/\r\n\"'<>|]+)")
_WIN_USER_FSLASH_RE = re.compile(r"(?i)\b([A-Z]:/Users/)([^\\/\r\n\"'<>|]+)")
_POSIX_USER_PATH_RE = re.compile(r"(/(?:Users|home)/)([^\\/\s\"'<>|]+)")
_TRAILING_PUNCT = ".,;:!?"


@dataclass
class DiagnosticItem:
    id: str
    name: str
    status: str  # "ok" | "warn" | "error"
    detail: str
    suggestion: str = ""

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


@dataclass
class DiagnosticReport:
    timestamp: str
    platform: str
    python_version: str
    bind_ip: str
    items: list[DiagnosticItem] = field(default_factory=list)

    def summary_counts(self) -> dict[str, int]:
        counts = {"ok": 0, "warn": 0, "error": 0}
        for item in self.items:
            if item.status in counts:
                counts[item.status] += 1
        return counts

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "platform": self.platform,
            "python_version": self.python_version,
            "bind_ip": self.bind_ip,
            "summary": self.summary_counts(),
            "items": [item.to_dict() for item in self.items],
        }

    def format_text(self) -> str:
        counts = self.summary_counts()
        lines = [
            f"局域网发现与环境自检报告 ({self.timestamp})",
            f"平台: {self.platform} | Python: {self.python_version} | 监听网卡: {self.bind_ip or '自动检测'}",
            f"汇总: 正常 {counts['ok']} / 警告 {counts['warn']} / 异常 {counts['error']}",
            "",
        ]
        badge = {"ok": "[OK]   ", "warn": "[WARN] ", "error": "[ERROR]"}
        for item in self.items:
            lines.append(f"{badge.get(item.status, '[INFO] ')} {item.name}: {item.detail}")
            if item.suggestion:
                lines.append(f"         建议: {item.suggestion}")
        return "\n".join(lines)


def _is_sensitive_key(key: str) -> bool:
    low = key.strip().lower()
    if not low:
        return False
    if low in SENSITIVE_QUERY_KEYS:
        return True
    return any(low.endswith(suf) for suf in _SENSITIVE_KEY_SUFFIXES)


def _redact_query_string(query: str) -> str:
    if not query:
        return query
    pairs = parse_qsl(query, keep_blank_values=True)
    if not pairs:
        return query
    redacted: list[tuple[str, str]] = []
    changed = False
    for k, v in pairs:
        if _is_sensitive_key(k):
            redacted.append((k, "***"))
            changed = True
        else:
            redacted.append((k, v))
    if not changed:
        return query
    return urlencode(redacted, doseq=True, safe="*:/@")


def redact_url(url: str) -> str:
    """Mask sensitive query/auth parameters and userinfo in a URL with ``***``."""
    if not url or not isinstance(url, str):
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if not parts.scheme and not parts.netloc:
        return url

    netloc = parts.netloc
    if "@" in netloc:
        _, hostpart = netloc.rsplit("@", 1)
        netloc = f"***@{hostpart}"

    new_query = _redact_query_string(parts.query)
    new_fragment = parts.fragment
    if "=" in new_fragment:
        new_fragment = _redact_query_string(new_fragment)

    return urlunsplit((parts.scheme, netloc, parts.path, new_query, new_fragment))


def _redact_user_paths(text: str) -> str:
    """Mask OS usernames in common home directory paths and the current user's home path."""
    result = _WIN_USER_BSLASH_RE.sub(r"\1<USER>", text)
    result = _WIN_USER_FSLASH_RE.sub(r"\1<USER>", result)
    result = _POSIX_USER_PATH_RE.sub(r"\1<USER>", result)
    try:
        home = Path.home()
        home_str = str(home)
        if len(home_str) > 3 and home_str in result:
            result = result.replace(home_str, "<HOME>")
        home_posix = home.as_posix()
        if len(home_posix) > 3 and home_posix in result:
            result = result.replace(home_posix, "<HOME>")
    except Exception:
        pass
    return result


def redact_text(text: str) -> str:
    """Redact sensitive parameters inside embedded stream URLs, auth headers/tokens, and user paths."""
    if not text or not isinstance(text, str):
        return text

    def _replace_url(match: re.Match[str]) -> str:
        raw = match.group(0)
        suffix = ""
        while raw and raw[-1] in _TRAILING_PUNCT:
            suffix = raw[-1] + suffix
            raw = raw[:-1]
        return redact_url(raw) + suffix

    result = _URL_RE.sub(_replace_url, text)
    result = _AUTH_HEADER_RE.sub(lambda m: f"{m.group(1)}: ***", result)
    result = _BEARER_TOKEN_RE.sub("Bearer ***", result)
    result = _redact_user_paths(result)
    return result


def redact_data(obj: Any) -> Any:
    """Recursively redact sensitive keys and embedded URLs in JSON-like data."""
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, list):
        return [redact_data(v) for v in obj]
    if isinstance(obj, tuple):
        return [redact_data(v) for v in obj]
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            if isinstance(k, str) and _is_sensitive_key(k) and isinstance(v, (str, int, float)):
                out[k] = "***"
            else:
                out[k] = redact_data(v)
        return out
    return obj


def _is_vpn_or_virtual_adapter(name: str) -> bool:
    low = (name or "").lower()
    if any(kw in low for kw in _VPN_VIRTUAL_KEYWORDS if kw not in ("tap", "tun", "utun", "vpn", "wsl", "vbox")):
        return True
    return bool(_VPN_TOKEN_RE.search(low))


def check_ssdp_udp_1900(*, ssdp_active: bool = False) -> DiagnosticItem:
    """Probe UDP 1900 (SSDP) availability and detect potential SSDP Discovery conflicts."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        sock.bind(("", 1900))
    except OSError as exc:
        return DiagnosticItem(
            id="ssdp_udp_1900",
            name="UDP 1900 (SSDP)",
            status="error",
            detail=f"UDP 1900 绑定失败：{exc}",
            suggestion=(
                "端口 1900 被其他程序占用或权限受限；在 Windows 上请检查是否与「SSDP Discovery」服务或其他 DLNA 软件冲突，"
                "或在防火墙中放行 UDP 1900。"
            ),
        )
    finally:
        try:
            sock.close()
        except OSError:
            pass

    if ssdp_active:
        return DiagnosticItem(
            id="ssdp_udp_1900",
            name="UDP 1900 (SSDP)",
            status="ok",
            detail="本程序 DLNA 正在监听 UDP 1900",
        )

    # Secondary exclusive check on Windows to detect shared UDP 1900 (e.g. SSDP Discovery)
    if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        excl = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            excl.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            excl.bind(("", 1900))
        except OSError:
            return DiagnosticItem(
                id="ssdp_udp_1900",
                name="UDP 1900 (SSDP)",
                status="warn",
                detail="UDP 1900 可复用绑定，但检测到已有进程占用（常见为 Windows SSDP Discovery 服务）",
                suggestion="如 DLNA 投屏设备无法被手机发现，可尝试暂时停止 Windows「SSDP Discovery」服务或改用 AirPlay/Cast。",
            )
        finally:
            try:
                excl.close()
            except OSError:
                pass

    return DiagnosticItem(
        id="ssdp_udp_1900",
        name="UDP 1900 (SSDP)",
        status="ok",
        detail="UDP 1900 可正常绑定",
    )


def check_mdns_availability() -> DiagnosticItem:
    """Check zeroconf import and UDP 5353 (mDNS) socket availability."""
    try:
        import zeroconf  # noqa: F401
    except Exception as exc:
        return DiagnosticItem(
            id="mdns_udp_5353",
            name="mDNS (UDP 5353 / zeroconf)",
            status="error",
            detail=f"zeroconf 模块不可用：{exc}",
            suggestion="请执行 pip install zeroconf 安装 mDNS 依赖后重试。",
        )

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        sock.bind(("", 5353))
        return DiagnosticItem(
            id="mdns_udp_5353",
            name="mDNS (UDP 5353 / zeroconf)",
            status="ok",
            detail="zeroconf 可用且 UDP 5353 绑定正常",
        )
    except OSError as exc:
        return DiagnosticItem(
            id="mdns_udp_5353",
            name="mDNS (UDP 5353 / zeroconf)",
            status="error",
            detail=f"UDP 5353 绑定失败：{exc}",
            suggestion="请检查防火墙是否放行 UDP 5353，或排查 Bonjour / 其他 mDNS 服务是否独占端口。",
        )
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _probe_tcp_port_free(port: int, bind_ip: str = "") -> tuple[bool, str]:
    """Return ``(is_free, error_detail)`` by attempting a real TCP bind without SO_REUSEADDR."""
    targets = [bind_ip] if bind_ip else ["0.0.0.0", "127.0.0.1"]
    for host in targets:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                except OSError:
                    pass
            sock.bind((host, port))
        except OSError as exc:
            return False, str(exc)
        finally:
            try:
                sock.close()
            except OSError:
                pass
    return True, ""


def check_protocol_ports(
    config: dict[str, Any] | None = None,
    bind_ip: str = "",
    *,
    active_ports: Mapping[str, int] | None = None,
) -> list[DiagnosticItem]:
    """Probe TCP listening availability for configured DLNA/AirPlay/Cast ports."""
    cfg = config if config is not None else _load_config()
    saved_protos = cfg.get("protocols", {}) if isinstance(cfg, dict) else {}
    target_ip = bind_ip or (str(cfg.get("bind_ip", "") or "").strip() if isinstance(cfg, dict) else "")
    labels = {"dlna": "DLNA", "airplay": "AirPlay", "cast": "Cast"}
    items: list[DiagnosticItem] = []

    for proto in PROTOCOLS:
        pc = saved_protos.get(proto, {}) if isinstance(saved_protos, dict) else {}
        enabled = bool(pc.get("enabled", True))
        port = _parse_port(pc.get("port", _DEFAULT_PORTS[proto])) or _DEFAULT_PORTS[proto]
        if not enabled:
            items.append(
                DiagnosticItem(
                    id=f"port_{proto}",
                    name=f"{labels.get(proto, proto.upper())} 端口 (TCP {port})",
                    status="ok",
                    detail=f"协议已禁用，跳过端口 {port} 检测",
                )
            )
            continue

        if active_ports and active_ports.get(proto) == port:
            items.append(
                DiagnosticItem(
                    id=f"port_{proto}",
                    name=f"{labels.get(proto, proto.upper())} 端口 (TCP {port})",
                    status="ok",
                    detail=f"本程序正在监听中 (TCP {port})",
                )
            )
            continue

        is_free, err = _probe_tcp_port_free(port, target_ip)
        if is_free:
            items.append(
                DiagnosticItem(
                    id=f"port_{proto}",
                    name=f"{labels.get(proto, proto.upper())} 端口 (TCP {port})",
                    status="ok",
                    detail=f"TCP 端口 {port} 可正常监听",
                )
            )
        else:
            items.append(
                DiagnosticItem(
                    id=f"port_{proto}",
                    name=f"{labels.get(proto, proto.upper())} 端口 (TCP {port})",
                    status="error",
                    detail=f"TCP 端口 {port} 已被占用或无法绑定：{err}",
                    suggestion=f"请关闭占用端口 {port} 的进程，或在界面中右键 {labels.get(proto, proto.upper())} 修改监听端口。",
                )
            )
    return items


def check_vpn_virtual_adapters(adapters: list[tuple[str, str]] | None = None) -> DiagnosticItem:
    """Inspect LAN adapters and flag VPN / virtual interfaces that may interfere with casting."""
    detected = adapters if adapters is not None else list_adapters()
    if not detected:
        return DiagnosticItem(
            id="network_adapters",
            name="局域网网卡 / VPN 检测",
            status="error",
            detail="未检测到可用的私网 IPv4 网卡",
            suggestion="请确认已连接到 Wi-Fi 或有线局域网。",
        )

    virtuals = [(ip, name) for ip, name in detected if _is_vpn_or_virtual_adapter(name)]
    physicals = [(ip, name) for ip, name in detected if not _is_vpn_or_virtual_adapter(name)]

    if virtuals:
        virt_desc = "、".join(f"{name} ({ip})" for ip, name in virtuals[:4])
        if len(virtuals) > 4:
            virt_desc += f" 等共 {len(virtuals)} 个"
        if not physicals:
            return DiagnosticItem(
                id="network_adapters",
                name="局域网网卡 / VPN 检测",
                status="warn",
                detail=f"仅检测到 VPN/虚拟网卡：{virt_desc}",
                suggestion="投屏需要手机与电脑处于同一物理局域网，请检查 Wi-Fi/以太网连接并关闭全局 TUN/VPN 模式。",
            )
        return DiagnosticItem(
            id="network_adapters",
            name="局域网网卡 / VPN 检测",
            status="warn",
            detail=f"检测到 {len(virtuals)} 个 VPN/虚拟网卡（{virt_desc}），可能干扰局域网投屏发现",
            suggestion="如手机搜不到设备，请在主界面顶部网卡下拉菜单中手动指定物理 Wi-Fi/以太网，或暂时关闭代理 TUN 模式。",
        )

    phys_desc = "、".join(f"{name} ({ip})" for ip, name in physicals[:3])
    return DiagnosticItem(
        id="network_adapters",
        name="局域网网卡 / VPN 检测",
        status="ok",
        detail=f"局域网网卡正常：{phys_desc}",
    )


def check_media_tools() -> list[DiagnosticItem]:
    """Check availability of ffmpeg and ffprobe binaries."""
    tool_specs = [
        ("ffmpeg", "用于直播流录制与转封装", "请安装 FFmpeg 并将其 bin 目录加入系统 PATH，或与播放器放在同一目录。"),
        ("ffprobe", "用于流编码、分辨率与时长探测", "请安装 FFmpeg（随附 ffprobe）并将其加入系统 PATH。"),
    ]
    items: list[DiagnosticItem] = []
    for tool, purpose, suggestion in tool_specs:
        found = _find_tool(tool) or shutil.which(tool)
        if found and (Path(found).is_file() or shutil.which(found)):
            items.append(
                DiagnosticItem(
                    id=f"tool_{tool}",
                    name=f"{tool} 可用性",
                    status="ok",
                    detail=f"已检测到 {tool}：{found}",
                )
            )
        else:
            items.append(
                DiagnosticItem(
                    id=f"tool_{tool}",
                    name=f"{tool} 可用性",
                    status="warn",
                    detail=f"未检测到 {tool}（{purpose}；缺失不影响基础 URL 捕获）",
                    suggestion=suggestion,
                )
            )
    return items


def run_diagnostics(
    config: dict[str, Any] | None = None,
    *,
    bind_ip: str = "",
    active_ports: Mapping[str, int] | None = None,
) -> DiagnosticReport:
    """Run all LAN discovery and runtime environment self-checks."""
    cfg = config if config is not None else _load_config()
    effective_ip = bind_ip or (str(cfg.get("bind_ip", "") or "").strip() if isinstance(cfg, dict) else "")
    if not effective_ip:
        try:
            effective_ip = get_lan_ip()
        except Exception:
            effective_ip = ""

    items: list[DiagnosticItem] = [
        check_ssdp_udp_1900(ssdp_active=bool(active_ports and "dlna" in active_ports)),
        check_mdns_availability(),
        *check_protocol_ports(cfg, bind_ip=bind_ip, active_ports=active_ports),
        check_vpn_virtual_adapters(),
        *check_media_tools(),
    ]
    return DiagnosticReport(
        timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        platform=f"{platform.system()} {platform.release()} ({platform.machine()})",
        python_version=platform.python_version(),
        bind_ip=effective_ip,
        items=items,
    )


def export_diagnostics_bundle(
    output_path: str | Path | None = None,
    *,
    config: dict[str, Any] | None = None,
    history: list[dict[str, Any]] | None = None,
    log_dir: Path | None = None,
    report: DiagnosticReport | None = None,
    bind_ip: str = "",
    active_ports: Mapping[str, int] | None = None,
    max_log_lines: int = 500,
) -> Path:
    """Export a redacted ``.zip`` diagnostics bundle atomically and return its path."""
    target_log_dir = Path(log_dir) if log_dir is not None else LOG_DIR
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if output_path is None or not str(output_path).strip():
        dest = target_log_dir / f"diagnostics_{stamp}.zip"
    else:
        dest = Path(output_path)
        if dest.exists() and dest.is_dir():
            dest = dest / f"diagnostics_{stamp}.zip"
        elif dest.suffix.lower() != ".zip":
            dest = dest.with_suffix(".zip")

    dest = dest.resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)

    cfg = config if config is not None else _load_config()
    hist = history if history is not None else _load_history()
    rep = report if report is not None else run_diagnostics(cfg, bind_ip=bind_ip, active_ports=active_ports)

    redacted_report = redact_data(rep.to_dict())
    redacted_config = redact_data(cfg)
    redacted_history = redact_data(hist)

    # Read recent logs from target_log_dir: include active session_*.log,
    # archived sessions/session_*.log, and legacy history.log.
    recent_log_lines = _load_recent_logs(
        max_log_lines,
        log_dir=target_log_dir,
        include_active_sessions=True,
    )
    redacted_logs = redact_text("\n".join(recent_log_lines))

    crash_content: str | None = None
    crash_log = target_log_dir / "crash.log"
    if crash_log.is_file():
        try:
            raw_bytes = crash_log.read_bytes()
            if raw_bytes:
                tail_bytes = raw_bytes[-262_144:]
                crash_content = redact_text(tail_bytes.decode("utf-8", errors="replace"))
        except OSError:
            crash_content = None

    tmp_path = dest.with_name(f".{dest.name}.{os.getpid()}.tmp")
    try:
        with zipfile.ZipFile(tmp_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "diagnostics_report.json",
                json.dumps(redacted_report, ensure_ascii=False, indent=2) + "\n",
            )
            zf.writestr(
                "config.json",
                json.dumps(redacted_config, ensure_ascii=False, indent=2) + "\n",
            )
            zf.writestr(
                "history.json",
                json.dumps(redacted_history, ensure_ascii=False, indent=2) + "\n",
            )
            zf.writestr("recent_logs.txt", (redacted_logs + "\n") if redacted_logs else "")
            if crash_content is not None:
                zf.writestr("crash.log", crash_content)
        os.replace(tmp_path, dest)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise

    return dest
