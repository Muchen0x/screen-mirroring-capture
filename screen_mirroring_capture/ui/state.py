"""Shared UI state container and pure stream-summary helpers (no sys.modules reflection)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..media import _format_stream_info


def format_stream_summary(info: dict[str, Any]) -> str:
    """Format parsed stream info (or error dict) for adaptive single/multi-line display."""
    if not info:
        return "视频流"
    if "error" in info:
        return f"无法探测：{info['error']}"
    line1, line2 = _format_stream_info(info)
    parts = [p for p in (line1, line2) if p]
    return " · ".join(parts) if parts else "视频流"


@dataclass
class WorkbenchState:
    """Centralized reactive state snapshot shared across MainWindow, Controllers, and MiniCaptureWindow."""

    running: bool = False
    starting: bool = False
    continuous: bool = False
    current_url: str = ""
    current_remark: str = ""
    current_uid: str = ""
    bind_ip: str = ""
    captured_count: int = 0
    playlist_urls: list[dict[str, Any]] = field(default_factory=list)
    history_records: list[dict[str, Any]] = field(default_factory=list)
    selected_player: str = ""
