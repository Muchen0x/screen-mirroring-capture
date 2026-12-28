"""Headless service layer for playback, recording, probing, and network health (no Qt dependency)."""

from .net_monitor import NetworkChangeEvent, NetworkHealthMonitor
from .player_service import PLAYLIST_STEMS, LaunchPlan, PlayerService
from .probe_service import ProbeService
from .recorder_service import (
    DEFAULT_RECORD_TEMPLATE,
    RECORD_TEMPLATE_PRESETS,
    RecorderService,
    RecordJobEvent,
    RecordTask,
    render_record_filename,
)
from .win_job import ProcessJobGuard, get_default_job_guard

__all__ = [
    "DEFAULT_RECORD_TEMPLATE",
    "LaunchPlan",
    "NetworkChangeEvent",
    "NetworkHealthMonitor",
    "PLAYLIST_STEMS",
    "PlayerService",
    "ProbeService",
    "ProcessJobGuard",
    "RECORD_TEMPLATE_PRESETS",
    "RecordJobEvent",
    "RecordTask",
    "RecorderService",
    "get_default_job_guard",
    "render_record_filename",
]
