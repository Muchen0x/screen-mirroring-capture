"""Headless network-change and system sleep/resume monitor (no Qt dependency)."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import threading
import time
from typing import Callable

from ..net import get_lan_ip, list_adapters

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class NetworkChangeEvent:
    """Structured notification emitted on LAN IP change or system wake from sleep."""

    kind: str  # "network_changed" | "sleep_resume"
    old_ip: str = ""
    new_ip: str = ""
    drift_sec: float = 0.0
    detail: str = ""


class NetworkHealthMonitor:
    """Periodically polls LAN IP/adapters and detects wall-vs-monotonic clock jumps.

    Also accepts external OS power-resume notifications (e.g., Windows
    ``WM_POWERBROADCAST`` ``PBT_APMRESUMEAUTOMATIC`` / ``PBT_APMRESUMESUSPEND``)
    via :meth:`notify_power_resume`.
    """

    def __init__(
        self,
        on_event: Callable[[NetworkChangeEvent], None],
        *,
        interval_sec: float = 5.0,
        sleep_jump_sec: float = 15.0,
        resume_debounce_sec: float = 3.0,
        get_ip_fn: Callable[[], str] = get_lan_ip,
        list_adapters_fn: Callable[[], list[tuple[str, str]]] = list_adapters,
        time_fn: Callable[[], float] = time.time,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._on_event = on_event
        self._interval_sec = max(0.5, float(interval_sec))
        self._sleep_jump_sec = max(1.0, float(sleep_jump_sec))
        self._resume_debounce_sec = max(0.1, float(resume_debounce_sec))
        self._get_ip = get_ip_fn
        self._list_adapters = list_adapters_fn
        self._time = time_fn
        self._monotonic = monotonic_fn

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False

        self._last_ip = ""
        self._last_adapters: tuple[tuple[str, str], ...] = ()
        self._last_wall = 0.0
        self._last_mono = 0.0
        self._last_resume_notify_mono = -1e9

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def _safe_snapshot(self, fallback_ip: str = "") -> tuple[str, tuple[tuple[str, str], ...]]:
        ip = fallback_ip
        try:
            ip = self._get_ip() or fallback_ip
        except Exception:
            log.debug("NetworkHealthMonitor: get_ip_fn failed", exc_info=True)
        adapters: tuple[tuple[str, str], ...] = ()
        try:
            adapters = tuple(sorted(self._list_adapters()))
        except Exception:
            log.debug("NetworkHealthMonitor: list_adapters_fn failed", exc_info=True)
        return ip, adapters

    def start(self, initial_ip: str = "") -> None:
        """Capture baseline network & clock state and start background polling."""
        with self._lock:
            if self._running:
                if initial_ip:
                    self._last_ip = initial_ip
                return
            self._stop.clear()
            snap_ip, snap_adapters = self._safe_snapshot(initial_ip)
            self._last_ip = initial_ip or snap_ip
            self._last_adapters = snap_adapters
            self._last_wall = self._time()
            self._last_mono = self._monotonic()
            self._running = True
            self._thread = threading.Thread(
                target=self._loop,
                name="smc-net-monitor",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        """Stop background polling cleanly without blocking callers."""
        with self._lock:
            if not self._running:
                return
            self._running = False
            self._stop.set()
            thread = self._thread
            self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.3)

    def _emit(self, event: NetworkChangeEvent) -> None:
        try:
            self._on_event(event)
        except Exception:
            log.debug("NetworkHealthMonitor: on_event callback raised", exc_info=True)

    def poll_once(self) -> NetworkChangeEvent | None:
        """Run a single network & sleep-jump check; emit and return event if triggered."""
        with self._lock:
            if not self._running:
                return None
            now_wall = self._time()
            now_mono = self._monotonic()
            wall_delta = now_wall - self._last_wall
            mono_delta = now_mono - self._last_mono
            drift = wall_delta - mono_delta

            old_ip = self._last_ip
            old_adapters = self._last_adapters
            self._last_wall = now_wall
            self._last_mono = now_mono

        new_ip, new_adapters = self._safe_snapshot(old_ip)

        event: NetworkChangeEvent | None = None
        with self._lock:
            if not self._running:
                return None
            self._last_ip = new_ip or old_ip
            self._last_adapters = new_adapters

            if abs(drift) >= self._sleep_jump_sec:
                if now_mono - self._last_resume_notify_mono >= self._resume_debounce_sec:
                    self._last_resume_notify_mono = now_mono
                    detail = f"检测到系统休眠恢复（时钟偏移 {drift:+.1f}s）"
                    if old_ip and new_ip and old_ip != new_ip:
                        detail += f"，局域网 IP 已变更为 {new_ip}"
                    event = NetworkChangeEvent(
                        kind="sleep_resume",
                        old_ip=old_ip,
                        new_ip=new_ip or old_ip,
                        drift_sec=drift,
                        detail=detail,
                    )
            elif old_ip and new_ip and new_ip != old_ip:
                event = NetworkChangeEvent(
                    kind="network_changed",
                    old_ip=old_ip,
                    new_ip=new_ip,
                    drift_sec=0.0,
                    detail=f"检测到局域网切换：{old_ip} → {new_ip}",
                )
            elif old_adapters and new_adapters and new_adapters != old_adapters and new_ip != old_ip:
                event = NetworkChangeEvent(
                    kind="network_changed",
                    old_ip=old_ip,
                    new_ip=new_ip,
                    drift_sec=0.0,
                    detail=f"检测到网卡配置变化（当前 IP：{new_ip or '未知'}）",
                )

        if event is not None:
            self._emit(event)
        return event

    def notify_power_resume(self) -> NetworkChangeEvent | None:
        """Handle an explicit OS power-resume signal (e.g. WM_POWERBROADCAST)."""
        with self._lock:
            if not self._running:
                return None
            now_mono = self._monotonic()
            if now_mono - self._last_resume_notify_mono < self._resume_debounce_sec:
                return None
            self._last_resume_notify_mono = now_mono
            old_ip = self._last_ip
            self._last_wall = self._time()
            self._last_mono = now_mono

        new_ip, new_adapters = self._safe_snapshot(old_ip)
        with self._lock:
            if not self._running:
                return None
            self._last_ip = new_ip or old_ip
            self._last_adapters = new_adapters

        detail = "检测到系统休眠唤醒"
        if old_ip and new_ip and old_ip != new_ip:
            detail += f"（局域网 IP 变更：{old_ip} → {new_ip}）"
        event = NetworkChangeEvent(
            kind="sleep_resume",
            old_ip=old_ip,
            new_ip=new_ip or old_ip,
            drift_sec=0.0,
            detail=detail,
        )
        self._emit(event)
        return event

    def _loop(self) -> None:
        while not self._stop.wait(self._interval_sec):
            try:
                self.poll_once()
            except Exception:
                log.debug("NetworkHealthMonitor: poll_once error", exc_info=True)
