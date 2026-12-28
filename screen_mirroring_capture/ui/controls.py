"""Backward-compatible re-exports for custom painted controls (now split under ``ui/widgets/``)."""

from __future__ import annotations

from .widgets import (
    AddPlayerButton,
    CardFrame,
    FlowLayout,
    IconButton,
    LogBadgeBar,
    OverlayScrollBar,
    PlayerFlowArea,
    PlayerIconButton,
    ProtocolChip,
    RoundButton,
    SeamSplitter,
    SegmentedToggle,
    StartButton,
    StreamInfoBar,
    ToastOverlay,
    ToggleSwitch,
    WheelSelector,
    install_overlay_scrollbar,
)
from .widgets.buttons import _now_ms as _now_ms
from .widgets.overlay import _BadgeSegment as _BadgeSegment
from .widgets.overlay import _SeamHandle as _SeamHandle
from .widgets.overlay import _StreamRecordButton as _StreamRecordButton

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
