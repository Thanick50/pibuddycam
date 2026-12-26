"""Crowsnest-style Klipper/Moonraker plugin runtime for PiBuddyCam.

Reuses PiBuddyCam's core Prusa Connect protocol, stream multiplexer, RTSP,
WebRTC, ONVIF, MQTT, timelapse, and SettingsCoordinator modules from ``app/``
without requiring a dedicated standalone Raspberry Pi appliance image, a
read-only rootfs, a ``/data`` partition, or root privileges.
"""
from __future__ import annotations

import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(REPO_ROOT, 'app')


def ensure_app_on_path() -> str:
    """Ensure ``app/`` is importable on ``sys.path`` and return its path."""
    if APP_DIR not in sys.path:
        sys.path.insert(0, APP_DIR)
    return APP_DIR
