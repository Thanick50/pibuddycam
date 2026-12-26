"""Host-filesystem state store and network identity detection for Klipper hosts.

Unlike the standalone Pi appliance (which gates persistence on ``/data`` being
an ext4 mountpoint over a read-only overlayfs), a Klipper host has a normal
writable filesystem (e.g. ``~/printer_data/database/pibuddycam``) and may use
either Wi-Fi (``wlan0``) or Ethernet (``eth0``/``end0``/``enp*``).

Stdlib only, Python 3.9+ compatible.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
from typing import Dict, Optional, Tuple

from klipper import ensure_app_on_path

ensure_app_on_path()
import identity  # noqa: E402

log = logging.getLogger('pibuddycam.klipper.state_store')

VERSION = 1


class HostStateStore:
    """Atomic JSON persistence under a normal writable host directory."""

    def __init__(self, state_dir: str):
        self.state_dir = os.path.abspath(os.path.expanduser(state_dir))
        self.state_path = os.path.join(self.state_dir, 'state.json')
        self.identity_fallback_path = os.path.join(self.state_dir, 'identity.fallback')

    def load(self) -> Dict[str, object]:
        """Load persisted settings, returning ``{}`` when absent or corrupt."""
        try:
            with open(self.state_path, encoding='utf-8') as handle:
                data = json.load(handle)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            log.warning('state_store: could not read %s: %s', self.state_path, exc)
            self._quarantine()
            return {}
        if not isinstance(data, dict):
            log.warning('state_store: %s is not a JSON object; ignoring', self.state_path)
            self._quarantine()
            return {}
        return data

    def save(self, data: Dict[str, object]) -> bool:
        """Atomically persist *data* to ``state.json``; returns True on success."""
        payload = dict(data)
        payload['version'] = VERSION
        tmp = self.state_path + '.tmp'
        try:
            os.makedirs(self.state_dir, exist_ok=True)
            with open(tmp, 'w', encoding='utf-8') as handle:
                json.dump(payload, handle, indent=2, sort_keys=True)
                handle.write('\n')
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.state_path)
            _fsync_dir(self.state_dir)
            return True
        except OSError as exc:
            log.warning('state_store: could not persist %s: %s', self.state_path, exc)
            try:
                os.remove(tmp)
            except OSError:
                pass
            return False

    def save_camera_state(self, camera_state) -> bool:
        """Persist ``camera_state.persistable_state()``."""
        return self.save(camera_state.persistable_state())

    def _quarantine(self) -> None:
        try:
            os.replace(self.state_path, self.state_path + '.bad')
        except OSError:
            pass


def _fsync_dir(directory: str) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _default_route_interface(runner=subprocess.run) -> str:
    """Return the interface used by the default IPv4 route, or ''."""
    try:
        proc = runner(
            ['ip', '-4', 'route', 'show', 'default'],
            capture_output=True, text=True, timeout=3, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ''
    for line in (proc.stdout or '').splitlines():
        parts = line.split()
        if 'dev' in parts:
            idx = parts.index('dev')
            if idx + 1 < len(parts):
                return parts[idx + 1]
    return ''


def detect_interface(preferred: str = '', sys_net: str = '/sys/class/net',
                     runner=subprocess.run) -> str:
    """Choose the best network interface on a Klipper host (Wi-Fi or Ethernet)."""
    if preferred:
        return preferred
    routed = _default_route_interface(runner=runner)
    if routed and routed != 'lo':
        return routed
    try:
        names = sorted(os.listdir(sys_net))
    except OSError:
        return 'wlan0'
    for candidate in ('wlan0', 'eth0', 'end0'):
        if candidate in names:
            return candidate
    for name in names:
        if name != 'lo' and not name.startswith(('docker', 'veth', 'br-', 'virbr')):
            return name
    return 'wlan0'


def detect_network_info(interface: str = '', configured_fingerprint: str = '',
                        fallback_path: Optional[str] = None,
                        sys_net: str = '/sys/class/net',
                        runner=subprocess.run) -> Tuple[str, str, str, str, str]:
    """Return ``(interface, mac, ip, ssid, fingerprint)`` for the Klipper host."""
    iface = detect_interface(interface, sys_net=sys_net, runner=runner)
    raw_mac = ''
    try:
        with open(os.path.join(sys_net, iface, 'address'), encoding='utf-8') as handle:
            raw_mac = handle.read().strip()
    except OSError:
        raw_mac = ''

    mac, fingerprint = identity.resolve_fingerprint(
        configured_fingerprint or None, raw_mac, fallback_path=fallback_path
    )

    ip = ''
    try:
        proc = runner(
            ['ip', '-4', 'addr', 'show', iface],
            capture_output=True, text=True, timeout=3, check=False,
        )
        for line in (proc.stdout or '').splitlines():
            stripped = line.strip()
            if stripped.startswith('inet '):
                ip = stripped.split()[1].split('/')[0]
                break
    except (OSError, subprocess.SubprocessError):
        ip = ''

    ssid = ''
    if iface.startswith(('wl', 'wifi')):
        try:
            proc = runner(
                ['nmcli', '-t', '-f', 'active,ssid', 'dev', 'wifi'],
                capture_output=True, text=True, timeout=3, check=False,
            )
            for line in (proc.stdout or '').splitlines():
                if line.startswith('yes:'):
                    ssid = line.split(':', 1)[1]
                    break
        except (OSError, subprocess.SubprocessError):
            ssid = ''

    return iface, mac, ip, ssid, fingerprint
