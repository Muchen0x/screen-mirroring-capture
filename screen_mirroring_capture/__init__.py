"""screen-mirroring-capture — Capture live stream URLs via fake screen casting.

Pretends to be a TV on your local network. When you cast a WeChat Video
Channel (视频号) live stream to it, the real m3u8 stream URL is captured.

Supports multiple casting protocols: DLNA/UPnP, AirPlay, and Google Cast.

Example::

    from screen_mirroring_capture import capture

    url = capture(name="My TV")
    print(f"Stream: {url}")

    # AirPlay only
    url = capture(name="My TV", protocols=["airplay"])

    # All protocols
    url = capture(name="My TV", protocols=["dlna", "airplay", "cast"])
"""

from __future__ import annotations

import logging
import sys
import threading
import uuid
from typing import Callable

log = logging.getLogger(__name__)

from .http_util import ReceiverHTTPServer  # noqa: E402
from .net import get_lan_ip, is_bindable  # noqa: E402
from .ssdp import SSDPAdvertiser  # noqa: E402
from .upnp import make_upnp_handler  # noqa: E402

__all__ = ["capture"]

PROTOCOLS = ("dlna", "airplay", "cast")

# In continuous mode only the last URL is returned, so cap the buffer to keep
# a long-running capture from growing without bound.
_MAX_COLLECTED = 200

# WSA / errno codes that a plain "OSError" hides from the user.
# On Windows a port held exclusively by another process surfaces as 10013
# (WSAEACCES), not 10048 — both mean "that port is taken".
_SOCKET_HINTS = {
    13: "无权限，或端口被其他程序独占",
    98: "端口已被占用",
    99: "网卡地址无效（当前网络可能已变化）",
    10013: "无权限，或端口被其他程序独占",
    10048: "端口已被占用",
    10049: "网卡地址无效（当前网络可能已变化）",
}


def _explain(exc: BaseException) -> str:
    """Turn a bind/start failure into something a user can act on."""
    code = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
    hint = _SOCKET_HINTS.get(code) if isinstance(code, int) else None
    if hint:
        return f"{hint}：{exc}"
    return str(exc) or exc.__class__.__name__


def capture(
    *,
    name: str = "MAGI",
    port: int = 9090,
    airplay_port: int | None = None,
    cast_port: int = 8009,
    on_url: Callable[[str], None] | None = None,
    on_play: Callable[[], None] | None = None,
    on_started: Callable[[str, list[str]], None] | None = None,
    protocols: list[str] | None = None,
    audio_output: str | None = None,
    audio_duration: float | None = None,
    stop_event: threading.Event | None = None,
    bind_ip: str | None = None,
    continuous: bool | Callable[[], bool] = False,
) -> str | None:
    """Start fake casting receivers and block until a URL is captured.

    Args:
        name: Device name shown in the cast list.
        port: DLNA HTTP port (default: 9090).
        airplay_port: AirPlay port. If None, uses port+1 when DLNA is enabled, otherwise uses port.
        cast_port: Google Cast port (default: 8009).
        on_url: Optional callback fired when a URL is captured.
        on_play: Optional callback fired when a Play command is received.
        on_started: Optional callback fired once at least one protocol has bound
                    and started, receiving ``(local_ip, started_protocols)``.
        protocols: List of protocols to enable. Defaults to all:
                   ``["dlna", "airplay", "cast"]``.
        audio_output: Path of the ``.aac`` file to write AirPlay audio to.
        audio_duration: Max audio capture duration in seconds.
        stop_event: Optional threading.Event. When set, the function
                    stops waiting and returns ``None``.
        bind_ip: Optional IP address to bind services to. When set,
                 overrides auto-detection via ``get_lan_ip()``.
        continuous: If True (or a callable returning True), keep waiting after
                    each URL capture until stop_event is set or continuous
                    becomes False. Calls on_url for each URL.

    Returns:
        The captured stream/video URL, or ``None`` if stopped early.
    """
    if protocols is None:
        protocols = list(PROTOCOLS)
    for p in protocols:
        if p not in PROTOCOLS:
            raise ValueError(f"Unknown protocol {p!r}, expected one of {PROTOCOLS}")

    # A bind target remembered from an earlier run may no longer exist (Wi-Fi
    # switched network, VPN adapter went down, DHCP lease changed). Binding to
    # it fails with WSAEADDRNOTAVAIL and takes down every protocol, so verify
    # it first and quietly fall back to auto-detection instead.
    if bind_ip and not is_bindable(bind_ip):
        log.warning("%s 已不在本机（网络可能已变化），改用自动检测", bind_ip)
        print(
            f"  ⚠️  网卡地址 {bind_ip} 已不存在，改用自动检测",
            file=sys.stderr,
        )
        bind_ip = None

    local_ip = bind_ip if bind_ip else get_lan_ip()
    dev_uuid = f"uuid:{uuid.uuid4()}"

    def _is_continuous() -> bool:
        return bool(continuous()) if callable(continuous) else bool(continuous)

    result: list[str] = []
    event = threading.Event()
    handle_lock = threading.Lock()
    single_done = False

    def _handle(url: str) -> None:
        nonlocal single_done
        with handle_lock:
            if single_done:
                return
            if not _is_continuous():
                single_done = True
            result.append(url)
            if len(result) > _MAX_COLLECTED:
                del result[:-_MAX_COLLECTED]
        if on_url:
            on_url(url)
        event.set()

    cleanups: list[Callable[[], None]] = []
    started: list[str] = []
    errors: dict[str, str] = {}

    if "dlna" in protocols:
        try:
            location = f"http://{local_ip}:{port}/device.xml"
            handler_cls = make_upnp_handler(
                device_uuid=dev_uuid,
                friendly_name=name,
                on_url=_handle,
                on_play=on_play,
            )

            server = ReceiverHTTPServer((bind_ip or "", port), handler_cls)
            ssdp = SSDPAdvertiser(dev_uuid, location, local_ip)
            shutdown_cb = getattr(handler_cls, "shutdown_executor", None)
            try:
                ssdp.start()
                ssdp_error = getattr(ssdp, "error", None)
                if ssdp_error:
                    print(
                        f"  ⚠️  DLNA   SSDP 广播异常: {ssdp_error}"
                        "（UDP 1900 可能被占用，部分控制器将无法搜索到设备）",
                        file=sys.stderr,
                    )
                threading.Thread(target=server.serve_forever, daemon=True).start()
            except Exception:
                server.server_close()
                ssdp.stop()
                if callable(shutdown_cb):
                    shutdown_cb(wait=False)
                raise
            cleanups.extend([server.shutdown, server.server_close, ssdp.stop])
            if callable(shutdown_cb):
                cleanups.append(shutdown_cb)
            started.append("dlna")
            log.info("DLNA advertised on %s:%d", local_ip, port)
            print(f'  📺 DLNA    "{name}" on {local_ip}:{port}', file=sys.stderr)
        except Exception as exc:
            log.warning("Failed to start DLNA", exc_info=True)
            errors["dlna"] = f"DLNA（端口 {port}）{_explain(exc)}"
            print("  ⚠️  DLNA   failed to start (see --verbose)", file=sys.stderr)

    shared_zc = None
    if "airplay" in protocols and "cast" in protocols:
        try:
            from zeroconf import Zeroconf

            shared_zc = Zeroconf(interfaces=[local_ip])
        except Exception:
            log.debug("Failed to create shared Zeroconf instance; falling back per-receiver", exc_info=True)
            shared_zc = None

    if "airplay" in protocols:
        ap_port = airplay_port if airplay_port is not None else (port + 1 if "dlna" in protocols else port)
        try:
            from .airplay import AirPlayReceiver

            airplay_recv = AirPlayReceiver(
                name,
                local_ip,
                ap_port,
                _handle,
                on_play=on_play,
                audio_output=audio_output,
                audio_duration=audio_duration,
                bind_ip=bind_ip,
                zeroconf=shared_zc,
            )
            airplay_recv.start()
            cleanups.append(airplay_recv.stop)
            started.append("airplay")
            log.info("AirPlay advertised on %s:%d", local_ip, ap_port)
            print(
                f'  🍎 AirPlay "{name}" on {local_ip}:{ap_port}', file=sys.stderr
            )
        except Exception as exc:
            log.warning("Failed to start AirPlay", exc_info=True)
            errors["airplay"] = f"AirPlay（端口 {ap_port}）{_explain(exc)}"
            print("  ⚠️  AirPlay failed to start (see --verbose)", file=sys.stderr)

    if "cast" in protocols:
        cp_port = cast_port
        try:
            from .cast import CastReceiver

            cast_recv = CastReceiver(
                name,
                local_ip,
                cp_port,
                _handle,
                on_play=on_play,
                bind_ip=bind_ip,
                zeroconf=shared_zc,
            )
            cast_recv.start()
            started.append("cast")
            cleanups.append(cast_recv.stop)
            log.info("Cast advertised on %s:%d", local_ip, cp_port)
        except Exception as exc:
            log.warning("Failed to start Cast receiver", exc_info=True)
            errors["cast"] = f"Cast（端口 {cp_port}）{_explain(exc)}"
            print("  ⚠️  Cast   failed to start (see --verbose)", file=sys.stderr)

    if shared_zc is not None:
        cleanups.append(shared_zc.close)

    if not started:
        detail = "；".join(errors.values()) or "未知原因"
        raise RuntimeError(f"所有协议都启动失败 — {detail}")

    if on_started is not None:
        try:
            on_started(local_ip, list(started))
        except Exception:
            log.debug("on_started callback raised", exc_info=True)

    enabled = ", ".join(p.upper() for p in started)
    print(f"\n  Protocols: {enabled}", file=sys.stderr)
    print(f'  Open your app > cast > select "{name}"\n', file=sys.stderr)

    try:
        if stop_event is not None:
            while not stop_event.is_set():
                with handle_lock:
                    if single_done:
                        break
                if event.wait(timeout=0.2):
                    with handle_lock:
                        if single_done:
                            break
                        event.clear()
        else:
            event.wait()
    except KeyboardInterrupt:
        pass
    finally:
        for fn in cleanups:
            try:
                fn()
            except Exception:
                pass

    if not result:
        return None
    return result[-1]
