"""Entry point for PyInstaller — launch the PySide6 GUI directly."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from screen_mirroring_capture.ui.main_window import run_app

run_app()
