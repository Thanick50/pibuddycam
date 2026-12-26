"""Moonraker WebSocket JSON-RPC bridge for Klipper integration.

Connects to Moonraker (``ws://127.0.0.1:7125/websocket``), subscribes to
``print_stats`` so per-print timelapse sessions automatically open when a print
starts and close/build when a print finishes, and registers Klipper remote
methods so users can trigger frames directly from G-code macros via::

    {action_call_remote_method("pibuddycam_take_frame")}

All protocol and state-machine logic is pure stdlib and offline-testable; the
``aiohttp`` WebSocket loop stays isolated at the edge. Failure to reach
Moonraker is logged and retried with backoff — it never interrupts camera
streaming or Prusa Connect.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Awaitable, Callable, Dict, List, Optional
from urllib.parse import urlsplit, urlunsplit

log = logging.getLogger('pibuddycam.klipper.moonraker')

REMOTE_METHODS = (
    'pibuddycam_take_frame',
    'pibuddycam_start_session',
    'pibuddycam_stop_session',
    'pibuddycam_build_timelapse',
)

PRINT_TERMINAL_STATES = frozenset({'complete', 'cancelled', 'error', 'standby'})


def websocket_url(http_url: str) -> str:
    """Convert a Moonraker HTTP base URL into its WebSocket endpoint URL."""
    parts = urlsplit(http_url.strip().rstrip('/'))
    scheme = 'wss' if parts.scheme.lower() == 'https' else 'ws'
    base_path = parts.path.rstrip('/')
    path = f'{base_path}/websocket' if not base_path.endswith('/websocket') else base_path
    return urlunsplit((scheme, parts.netloc, path, '', ''))


def build_identify_request(req_id: int = 1, version: str = '1.0.0') -> Dict[str, object]:
    """Build Moonraker ``server.connection.identify`` JSON-RPC request."""
    return {
        'jsonrpc': '2.0',
        'method': 'server.connection.identify',
        'params': {
            'client_name': 'pibuddycam',
            'version': version,
            'type': 'agent',
            'url': 'https://github.com/Thanick50/pibuddycam',
        },
        'id': req_id,
    }


def build_subscribe_request(req_id: int = 2) -> Dict[str, object]:
    """Build Moonraker ``printer.objects.subscribe`` request for ``print_stats``."""
    return {
        'jsonrpc': '2.0',
        'method': 'printer.objects.subscribe',
        'params': {
            'objects': {
                'print_stats': ['state', 'filename'],
            },
        },
        'id': req_id,
    }


def build_register_remote_method_request(method_name: str, req_id: int) -> Dict[str, object]:
    """Build Moonraker ``connection.register_remote_method`` JSON-RPC request."""
    return {
        'jsonrpc': '2.0',
        'method': 'connection.register_remote_method',
        'params': {
            'method_name': method_name,
        },
        'id': req_id,
    }


class MoonrakerProtocol:
    """Pure JSON-RPC message router and Klipper print-state tracker."""

    def __init__(self):
        self.connected: bool = False
        self.print_state: str = 'unknown'
        self.print_filename: str = ''
        self.registered_methods: List[str] = []

    def process_message(self, raw_text: str) -> List[Dict[str, object]]:
        """Parse one Moonraker JSON-RPC frame and return abstract actions.

        Returned actions have ``{'action': <name>, ...}``:
        * ``print_started`` (``filename``)
        * ``print_ended`` (``state``, ``filename``)
        * ``remote_method`` (``method``, ``params``)
        """
        try:
            msg = json.loads(raw_text)
        except (TypeError, ValueError):
            return []
        if not isinstance(msg, dict):
            return []

        actions: List[Dict[str, object]] = []
        method = msg.get('method')

        # Initial subscribe response: {"result": {"status": {"print_stats": ...}}}
        result = msg.get('result')
        if isinstance(result, dict):
            status = result.get('status')
            if isinstance(status, dict) and 'print_stats' in status:
                actions.extend(self._apply_print_stats(status['print_stats']))
            return actions

        if method == 'notify_status_update':
            params = msg.get('params')
            if isinstance(params, list) and params and isinstance(params[0], dict):
                ps = params[0].get('print_stats')
                if isinstance(ps, dict):
                    actions.extend(self._apply_print_stats(ps))
            return actions

        if method in REMOTE_METHODS:
            params = msg.get('params')
            actions.append({
                'action': 'remote_method',
                'method': method,
                'params': params if isinstance(params, dict) else {},
            })
            return actions

        return actions

    def _apply_print_stats(self, ps: Dict[str, object]) -> List[Dict[str, object]]:
        actions: List[Dict[str, object]] = []
        if isinstance(ps.get('filename'), str):
            self.print_filename = ps['filename']
        new_state = ps.get('state')
        if not isinstance(new_state, str) or not new_state:
            return actions

        prev = self.print_state
        self.print_state = new_state
        if prev != 'printing' and new_state == 'printing':
            actions.append({
                'action': 'print_started',
                'filename': self.print_filename,
            })
        elif prev == 'printing' and new_state in PRINT_TERMINAL_STATES:
            actions.append({
                'action': 'print_ended',
                'state': new_state,
                'filename': self.print_filename,
            })
        return actions

    def status(self) -> Dict[str, object]:
        return {
            'connected': self.connected,
            'print_state': self.print_state,
            'print_filename': self.print_filename,
            'remote_methods': list(self.registered_methods),
        }


class MoonrakerBridge:
    """Resilient async Moonraker WebSocket client."""

    def __init__(
        self,
        url: str,
        *,
        api_key: str = '',
        on_print_start: Optional[Callable[[str], Awaitable[None]]] = None,
        on_print_end: Optional[Callable[[str, str], Awaitable[None]]] = None,
        on_remote_method: Optional[Callable[[str, Dict[str, object]], Awaitable[None]]] = None,
    ):
        self.url = url
        self.ws_url = websocket_url(url)
        self.api_key = api_key
        self._on_print_start = on_print_start
        self._on_print_end = on_print_end
        self._on_remote_method = on_remote_method
        self.protocol = MoonrakerProtocol()
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    def status(self) -> Dict[str, object]:
        data = self.protocol.status()
        data['url'] = self.url
        return data

    async def _dispatch_actions(self, actions: List[Dict[str, object]]) -> None:
        for act in actions:
            kind = act.get('action')
            try:
                if kind == 'print_started' and self._on_print_start is not None:
                    await self._on_print_start(str(act.get('filename') or ''))
                elif kind == 'print_ended' and self._on_print_end is not None:
                    await self._on_print_end(
                        str(act.get('state') or ''),
                        str(act.get('filename') or ''),
                    )
                elif kind == 'remote_method' and self._on_remote_method is not None:
                    await self._on_remote_method(
                        str(act.get('method') or ''),
                        act.get('params') if isinstance(act.get('params'), dict) else {},
                    )
            except Exception as exc:
                log.warning('moonraker: action %s handler failed: %s', kind, exc)

    async def run(self) -> None:
        """Connect to Moonraker and keep reconnecting until :meth:`stop`."""
        import aiohttp

        backoff = 2.0
        headers = {'X-Api-Key': self.api_key} if self.api_key else {}

        while not self._stop.is_set():
            try:
                async with aiohttp.ClientSession(headers=headers) as session:
                    async with session.ws_connect(self.ws_url, heartbeat=30.0) as ws:
                        self.protocol.connected = True
                        self.protocol.registered_methods = []
                        backoff = 2.0
                        log.info('moonraker: connected to %s', self.ws_url)

                        await ws.send_json(build_identify_request(1))
                        await ws.send_json(build_subscribe_request(2))
                        req_id = 10
                        for method_name in REMOTE_METHODS:
                            await ws.send_json(
                                build_register_remote_method_request(method_name, req_id)
                            )
                            self.protocol.registered_methods.append(method_name)
                            req_id += 1

                        async for msg in ws:
                            if self._stop.is_set():
                                break
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                actions = self.protocol.process_message(msg.data)
                                if actions:
                                    await self._dispatch_actions(actions)
                            elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED):
                                break
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log.info('moonraker: connection unavailable (%s); retrying in %.0fs', exc, backoff)
            finally:
                self.protocol.connected = False

            if self._stop.is_set():
                break
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2.0, 30.0)
