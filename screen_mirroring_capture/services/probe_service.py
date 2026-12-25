"""Asynchronous ffprobe stream metadata service with bounded pool, LRU cache, and sequence guard."""

from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
import threading
from typing import Callable

from ..media import _get_stream_info, _parse_stream_info

DEFAULT_MAX_WORKERS = 2
DEFAULT_MAX_CACHE_SIZE = 500


class ProbeService:
    """Deduplicated async stream prober with bounded worker pool, LRU cache, and sequence guard."""

    def __init__(
        self,
        *,
        probe_fn: Callable[[str], dict] = _get_stream_info,
        parse_fn: Callable[[dict], dict] = _parse_stream_info,
        max_workers: int = DEFAULT_MAX_WORKERS,
        max_cache_size: int = DEFAULT_MAX_CACHE_SIZE,
    ) -> None:
        self._probe_fn = probe_fn
        self._parse_fn = parse_fn
        self._max_workers = max(1, int(max_workers))
        self._max_cache_size = max(1, int(max_cache_size))
        self._lock = threading.Lock()
        self._cache: OrderedDict[str, dict] = OrderedDict()
        self._pending: set[str] = set()
        self._futures: dict[str, Future] = {}
        self._seq: int = 0
        self._closed: bool = False
        self._executor = ThreadPoolExecutor(
            max_workers=self._max_workers,
            thread_name_prefix="smc-probe",
        )

    @property
    def cache(self) -> OrderedDict[str, dict]:
        return self._cache

    @property
    def pending(self) -> set[str]:
        return self._pending

    @property
    def seq(self) -> int:
        with self._lock:
            return self._seq

    @property
    def max_workers(self) -> int:
        return self._max_workers

    @property
    def max_cache_size(self) -> int:
        return self._max_cache_size

    def get_cached(self, url: str) -> dict | None:
        with self._lock:
            val = self._cache.get(url)
            if val is not None:
                self._cache.move_to_end(url)
            return val

    def probe_async(self, url: str, on_ready: Callable[[str, dict, int], None]) -> int | None:
        """Schedule an async probe for url; returns sequence token or None if cached/empty/closed."""
        if not url:
            return None
        with self._lock:
            if self._closed:
                return None
            if url in self._cache:
                self._cache.move_to_end(url)
                return None
            self._seq += 1
            seq = self._seq
            if url in self._pending:
                return seq
            self._pending.add(url)

            def worker() -> None:
                with self._lock:
                    if self._closed:
                        self._pending.discard(url)
                        self._futures.pop(url, None)
                        return
                try:
                    raw = self._probe_fn(url)
                    parsed = self._parse_fn(raw) if raw else {}
                except Exception:
                    parsed = {}
                with self._lock:
                    self._futures.pop(url, None)
                    if self._closed:
                        self._pending.discard(url)
                        return
                on_ready(url, parsed, seq)

            try:
                fut = self._executor.submit(worker)
            except RuntimeError:
                self._pending.discard(url)
                return None
            self._futures[url] = fut
            return seq

    def commit_result(self, url: str, info: dict, seq: int) -> tuple[bool, bool, bool]:
        """Record probe result on UI/consumer side.

        Returns (is_current_seq, cached_updated, has_error).
        """
        has_error = isinstance(info, dict) and "error" in info
        cached_updated = False
        with self._lock:
            self._pending.discard(url)
            self._futures.pop(url, None)
            if info and not has_error:
                self._cache[url] = info
                self._cache.move_to_end(url)
                while len(self._cache) > self._max_cache_size:
                    self._cache.popitem(last=False)
                cached_updated = True
            is_current = seq == self._seq
        return is_current, cached_updated, has_error

    def cancel_pending(self) -> int:
        """Cancel queued (not-yet-started) probe futures; returns number of cancelled tasks."""
        cancelled = 0
        with self._lock:
            for url, fut in list(self._futures.items()):
                if fut.cancel():
                    cancelled += 1
                    self._futures.pop(url, None)
                    self._pending.discard(url)
        return cancelled

    def shutdown(self, *, wait: bool = False) -> int:
        """Cancel queued probes and shut down the underlying worker pool."""
        cancelled = 0
        with self._lock:
            self._closed = True
            for url, fut in list(self._futures.items()):
                if fut.cancel():
                    cancelled += 1
            self._futures.clear()
            self._pending.clear()
        self._executor.shutdown(wait=wait, cancel_futures=True)
        return cancelled
