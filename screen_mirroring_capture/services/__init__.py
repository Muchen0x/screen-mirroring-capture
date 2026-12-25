"""Headless service layer for playback, recording, probing, and network health (no Qt dependency)."""

from .net_monitor import NetworkChangeEvent, NetworkHealthMonitor
from .player_service import LaunchPlan, PLAYLIST_STEMS, PlayerService
from .probe_service import ProbeService
from .recorder_service import (
    DEFAULT_RECORD_TEMPLATE,
    RECORD_TEMPLATE_PRESETS,
    RecordTask,
    RecorderService,
    render_record_filename,
)

__all__ = [
    "DEFAULT_RECORD_TEMPLATE",
    "LaunchPlan",
    "NetworkChangeEvent",
    "NetworkHealthMonitor",
    "PLAYLIST_STEMS",
    "PlayerService",
    "ProbeService",
    "RECORD_TEMPLATE_PRESETS",
    "RecordTask",
    "RecorderService",
    "render_record_filename",
]
