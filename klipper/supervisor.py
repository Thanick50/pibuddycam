"""In-process subprocess supervisor for the single-service Klipper daemon.

Replaces the standalone appliance's multiple systemd units and root sudo
helper (``pibuddycam-priv``) with one unprivileged supervisor inside
``pibuddycam.service``. Manages:

* ``source``  - camera capture pipeline piped into ``app/stream_mux.py``
* ``rtsp``    - Prusa-controlled RTSP server (``app/rtsp_server.py``)
* ``ha_rtsp`` - optional always-on Home Assistant RTSP server

Each child runs in its own process group so stopping or restarting a pipeline
cleanly terminates every process in the shell pipe without leaving orphans.

Stdlib only, Python 3.9+ compatible.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Callable, Dict, List, Optional

from klipper import APP_DIR
from klipper.config import PluginConfig
from klipper.sources import build_source_pipeline

log = logging.getLogger('pibuddycam.klipper.supervisor')


class _ManagedChild:
    """State of one supervised subprocess."""

    def __init__(self, name: str):
        self.name = name
        self.desired = False
        self.cmd: Optional[List[str]] = None
        self.env: Optional[Dict[str, str]] = None
        self.proc: Optional[subprocess.Popen] = None
        self.started_at: float = 0.0
        self.restarts: int = 0
        self.backoff: float = 1.0
        self.next_restart_at: float = 0.0


def _terminate_proc(proc: Optional[subprocess.Popen], timeout: float = 3.0) -> None:
    """Terminate *proc* and its entire process group cleanly."""
    if proc is None:
        return
    if proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
    except (OSError, ProcessLookupError):
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=timeout)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


class ProcessSupervisor:
    """Thread-safe subprocess supervisor with an async crash-restart watchdog."""

    def __init__(
        self,
        cfg: PluginConfig,
        *,
        popen: Callable = subprocess.Popen,
        python: Optional[str] = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.cfg = cfg
        self._popen = popen
        self._python = python or sys.executable
        self._clock = clock
        self._lock = threading.Lock()
        self._stopping = False

        self._source = _ManagedChild('source')
        self._rtsp = _ManagedChild('rtsp')
        self._ha_rtsp = _ManagedChild('ha_rtsp')
        self._children = (self._source, self._rtsp, self._ha_rtsp)

        self._source_width = cfg.camera.width
        self._source_height = cfg.camera.height
        self._source_rotation = cfg.camera.rotation

    def _base_env(self) -> Dict[str, str]:
        env = dict(os.environ)
        env['PIBUDDYCAM_MUX_PORT'] = str(self.cfg.camera.mux_port)
        env['PIBUDDYCAM_MUX_PATCHED_PORT'] = str(self.cfg.camera.mux_patched_port)
        existing_py = env.get('PYTHONPATH', '')
        env['PYTHONPATH'] = f'{APP_DIR}:{existing_py}' if existing_py else APP_DIR
        return env

    def _spawn_locked(self, child: _ManagedChild) -> bool:
        if child.cmd is None:
            return False
        _terminate_proc(child.proc)
        child.proc = None
        try:
            child.proc = self._popen(
                child.cmd,
                env=child.env,
                cwd=APP_DIR,
                start_new_session=True,
                stdin=subprocess.DEVNULL,
            )
            child.started_at = self._clock()
            log.info('supervisor: started %s (pid=%s)', child.name, getattr(child.proc, 'pid', '?'))
            return True
        except OSError as exc:
            log.error('supervisor: failed to start %s: %s', child.name, exc)
            child.proc = None
            return False

    def _stop_locked(self, child: _ManagedChild) -> None:
        child.desired = False
        proc = child.proc
        child.proc = None
        if proc is not None:
            _terminate_proc(proc)
            log.info('supervisor: stopped %s', child.name)

    # -- camera source -----------------------------------------------------

    def start_source(self, width: Optional[int] = None, height: Optional[int] = None,
                     rotation: Optional[int] = None) -> bool:
        """Start (or restart) the camera capture + stream_mux pipeline."""
        with self._lock:
            if width is not None:
                self._source_width = int(width)
            if height is not None:
                self._source_height = int(height)
            if rotation is not None:
                self._source_rotation = int(rotation)

            pipeline = build_source_pipeline(
                self.cfg.camera,
                self._source_width,
                self._source_height,
                self._source_rotation,
                python=self._python,
            )
            env = self._base_env()
            env['CAM_WIDTH'] = str(self._source_width)
            env['CAM_HEIGHT'] = str(self._source_height)
            env['CAM_ROTATION'] = str(self._source_rotation)

            self._source.cmd = ['/bin/bash', '-o', 'pipefail', '-c', pipeline]
            self._source.env = env
            self._source.desired = True
            self._source.backoff = 1.0
            self._source.next_restart_at = 0.0
            return self._spawn_locked(self._source)

    def restart_source(self, width: Optional[int] = None, height: Optional[int] = None,
                       rotation: Optional[int] = None) -> bool:
        """Restart the camera source and refresh any active RTSP endpoints.

        Matches PiBuddyCam's ``quality-restart`` semantics: an already-running
        Prusa RTSP server is restarted to pick up the new SPS/resolution, while
        a disabled RTSP server stays stopped.
        """
        ok = self.start_source(width=width, height=height, rotation=rotation)
        if not ok:
            return False
        with self._lock:
            if self._rtsp.desired:
                self._spawn_locked(self._rtsp)
            if self._ha_rtsp.desired:
                self._spawn_locked(self._ha_rtsp)
        return True

    def is_source_running(self) -> bool:
        with self._lock:
            return self._source.proc is not None and self._source.proc.poll() is None

    # -- RTSP servers ------------------------------------------------------

    def _rtsp_command(self) -> List[str]:
        return [self._python, os.path.join(APP_DIR, 'rtsp_server.py')]

    def start_rtsp(self) -> bool:
        """Start the Prusa-controlled RTSP server."""
        with self._lock:
            if self._rtsp.desired and self._rtsp.proc is not None and self._rtsp.proc.poll() is None:
                return True
            env = self._base_env()
            env['RTSP_PORT'] = str(self.cfg.rtsp.port)
            env['RTSP_PATH'] = self.cfg.rtsp.path
            env['RTSP_LABEL'] = 'Prusa'
            self._rtsp.cmd = self._rtsp_command()
            self._rtsp.env = env
            self._rtsp.desired = True
            self._rtsp.backoff = 1.0
            self._rtsp.next_restart_at = 0.0
            return self._spawn_locked(self._rtsp)

    def stop_rtsp(self) -> None:
        """Stop the Prusa-controlled RTSP server."""
        with self._lock:
            self._stop_locked(self._rtsp)

    def is_rtsp_running(self) -> bool:
        with self._lock:
            return self._rtsp.proc is not None and self._rtsp.proc.poll() is None

    def start_ha_rtsp(self) -> bool:
        """Start the independent always-on Home Assistant RTSP server."""
        with self._lock:
            if (self._ha_rtsp.desired and self._ha_rtsp.proc is not None
                    and self._ha_rtsp.proc.poll() is None):
                return True
            env = self._base_env()
            env['RTSP_PORT'] = str(self.cfg.rtsp.ha_port)
            env['RTSP_PATH'] = self.cfg.rtsp.ha_path
            env['RTSP_LABEL'] = 'Home Assistant'
            self._ha_rtsp.cmd = self._rtsp_command()
            self._ha_rtsp.env = env
            self._ha_rtsp.desired = True
            self._ha_rtsp.backoff = 1.0
            self._ha_rtsp.next_restart_at = 0.0
            return self._spawn_locked(self._ha_rtsp)

    def stop_ha_rtsp(self) -> None:
        with self._lock:
            self._stop_locked(self._ha_rtsp)

    def is_ha_rtsp_running(self) -> bool:
        with self._lock:
            return self._ha_rtsp.proc is not None and self._ha_rtsp.proc.poll() is None

    # -- watchdog & shutdown -----------------------------------------------

    def check_once(self) -> List[str]:
        """Inspect all desired children once and restart any that exited.

        Returns the list of child names restarted in this pass.
        """
        restarted: List[str] = []
        now = self._clock()
        with self._lock:
            if self._stopping:
                return restarted
            for child in self._children:
                if not child.desired:
                    continue
                if child.proc is not None and child.proc.poll() is None:
                    if now - child.started_at >= 10.0:
                        child.backoff = 1.0
                    continue
                if child.proc is not None:
                    rc = child.proc.poll()
                    log.warning('supervisor: %s exited unexpectedly (rc=%s)', child.name, rc)
                    child.proc = None
                    child.next_restart_at = now + child.backoff
                    child.backoff = min(child.backoff * 2.0, 15.0)
                if now >= child.next_restart_at:
                    child.restarts += 1
                    if self._spawn_locked(child):
                        restarted.append(child.name)
        return restarted

    async def watchdog_loop(self, interval: float = 1.0) -> None:
        """Continuously supervise managed children until cancelled."""
        while not self._stopping:
            await asyncio.sleep(interval)
            await asyncio.to_thread(self.check_once)

    def stop_all(self) -> None:
        """Stop every managed child cleanly."""
        with self._lock:
            self._stopping = True
            for child in (self._rtsp, self._ha_rtsp, self._source):
                self._stop_locked(child)

    def status(self) -> Dict[str, object]:
        """Return a JSON-safe status summary of all supervised processes."""
        with self._lock:
            return {
                'source': {
                    'running': self._source.proc is not None and self._source.proc.poll() is None,
                    'desired': self._source.desired,
                    'restarts': self._source.restarts,
                    'width': self._source_width,
                    'height': self._source_height,
                    'rotation': self._source_rotation,
                },
                'rtsp': {
                    'running': self._rtsp.proc is not None and self._rtsp.proc.poll() is None,
                    'desired': self._rtsp.desired,
                    'restarts': self._rtsp.restarts,
                    'port': self.cfg.rtsp.port,
                    'path': self.cfg.rtsp.path,
                },
                'ha_rtsp': {
                    'running': self._ha_rtsp.proc is not None and self._ha_rtsp.proc.poll() is None,
                    'desired': self._ha_rtsp.desired,
                    'restarts': self._ha_rtsp.restarts,
                    'port': self.cfg.rtsp.ha_port,
                    'path': self.cfg.rtsp.ha_path,
                },
            }
