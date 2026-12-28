"""Modular UI controllers extracted from MainWindow."""

from __future__ import annotations

from .capture_controller import CaptureController
from .dock_manager import DockManager
from .player_bar_controller import PlayerBarController
from .tray_controller import TrayController

__all__ = ["CaptureController", "DockManager", "PlayerBarController", "TrayController"]
