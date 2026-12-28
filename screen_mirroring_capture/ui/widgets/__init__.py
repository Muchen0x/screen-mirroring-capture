"""Modular custom-painted Qt widget package."""

from __future__ import annotations

from .buttons import (
    IconButton,
    ProtocolChip,
    RoundButton,
    StartButton,
    ToggleSwitch,
)
from .buttons import _now_ms as _now_ms
from .flow import (
    AddPlayerButton,
    FlowLayout,
    PlayerFlowArea,
    PlayerIconButton,
)
from .overlay import (
    CardFrame,
    LogBadgeBar,
    OverlayScrollBar,
    SeamSplitter,
    SegmentedToggle,
    StreamInfoBar,
    ToastOverlay,
    install_overlay_scrollbar,
)
from .overlay import _BadgeSegment as _BadgeSegment
from .overlay import _SeamHandle as _SeamHandle
from .overlay import _StreamRecordButton as _StreamRecordButton
from .wheel import WheelSelector

__all__ = [
    "AddPlayerButton",
    "CardFrame",
    "FlowLayout",
    "IconButton",
    "LogBadgeBar",
    "OverlayScrollBar",
    "PlayerFlowArea",
    "PlayerIconButton",
    "ProtocolChip",
    "RoundButton",
    "SeamSplitter",
    "SegmentedToggle",
    "StartButton",
    "StreamInfoBar",
    "ToastOverlay",
    "ToggleSwitch",
    "WheelSelector",
    "install_overlay_scrollbar",
]
