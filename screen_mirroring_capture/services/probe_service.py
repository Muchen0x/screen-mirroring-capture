"""Asynchronous ffprobe stream metadata service with cache, dedupe, and sequence guard."""

from __future__ import annotations

import threading
from typing import Callable

from ..media import _get_stream_info, _parse_stream_info


class ProbeService:
    """Deduplicated async stream prober with result cache and stale-callback sequence guard."""

    def __init__(
        self,
        *,
        probe_fn: Callable[[str], dict] = _get_stream_info,
        parse_fn: Callable[[dict], dict] = _parse_stream_info,
    ) -> None:
        self._probe_fn = probe_fn
        self._parse_fn = parse_fn
        self._lock = threading.Lock()
        self._cache: dict[str, dict] = {}
        self._pending: set[str] = set()
        self._seq: int = 0

    @property
    def cache(self) -> dict[str, dict]:
        return self._cache

    @property
    def pending(self) -> set[str]:
        return self._pending

    @property
    def seq(self) -> int:
        with self._lock:
            return self._seq

    def get_cached(self, url: str) -> dict | None:
        with self._lock:
            return self._cache.get(url)

    def probe_async(self, url: str, on_ready: Callable[[str, dict, int], None]) -> int | None:
        """Schedule an async probe for url; returns sequence token or None if cached/empty."""
        if not url:
            return None
        with self._lock:
            if url in self._cache:
                return None
            self._seq += 1
            seq = self._seq
            if url in self._pending:
                return seq
            self._pending.add(url)

        def worker() -> None:
            try:
                raw = self._probe_fn(url)
                parsed = self._parse_fn(raw) if raw else {}
            except Exception:
                parsed = {}
            on_ready(url, parsed, seq)

        threading.Thread(target=worker, daemon=True).start()
        return seq

    def commit_result(self, url: str, info: dict, seq: int) -> tuple[bool, bool, bool]:
        """Record probe result on UI/consumer side.

        Returns (is_current_seq, cached_updated, has_error).
        """
        has_error = isinstance(info, dict) and "error" in info
        cached_updated = False
        with self._lock:
            self._pending.discard(url)
            if info and not has_error:
                self._cache[url] = info
                cached_updated = True
            is_current = seq == self._seq
        return is_current, cached_updated, has_error
