"""Crowsnest-compatible HTTP server for Mainsail, Fluidd, ONVIF, and Klipper macros.

Listens on a non-privileged configurable port (default ``8082``; set to ``8080``
when replacing Crowsnest directly) so it never conflicts with Mainsail/Fluidd's
nginx on port 80.

Endpoints:
* ``GET /?action=snapshot`` & ``GET /snapshot.jpg``  - JPEG snapshot
* ``GET /?action=stream`` & ``GET /stream.mjpg``     - multipart MJPEG stream
* ``GET /``                                          - status landing page
* ``GET /status``                                    - JSON diagnostics
* ``POST /settings``                                 - live settings via SettingsCoordinator
* ``POST /timelapse/frame``                          - capture a timelapse frame
* ``POST /timelapse/session/start``                  - open a per-print session
* ``POST /timelapse/session/stop``                   - close session (+ optional auto-build)
* ``POST /timelapse/build``                          - assemble AVI from frames
* ``GET /timelapse/videos``                          - list assembled .avi files
* ``GET /timelapse/videos/{name}``                   - download an assembled .avi file
* ``POST /onvif/{device|media}_service``             - Home Assistant ONVIF SOAP facade
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import subprocess
from typing import Awaitable, Callable, Dict, List, Optional, Set, Tuple

from klipper import ensure_app_on_path

ensure_app_on_path()
import onvif_facade  # noqa: E402
import timelapse  # noqa: E402

log = logging.getLogger('pibuddycam.klipper.http')

_JPEG_SOI = b'\xff\xd8'
_JPEG_EOI = b'\xff\xd9'
MJPEG_BOUNDARY = 'frame'


def extract_jpegs(buffer: bytearray) -> List[bytes]:
    """Extract all complete JPEG frames from *buffer*, mutating it in place."""
    frames: List[bytes] = []
    while True:
        start = buffer.find(_JPEG_SOI)
        if start < 0:
            buffer.clear()
            break
        if start > 0:
            del buffer[:start]
        end = buffer.find(_JPEG_EOI, 2)
        if end < 0:
            # Cap unbounded garbage growth if EOI never arrives.
            if len(buffer) > 8 * 1024 * 1024:
                buffer.clear()
            break
        frames.append(bytes(buffer[:end + 2]))
        del buffer[:end + 2]
    return frames


def format_mjpeg_part(jpeg: bytes, boundary: str = MJPEG_BOUNDARY) -> bytes:
    """Wrap one JPEG frame as a Crowsnest/ustreamer-compatible MJPEG chunk."""
    header = (
        f'--{boundary}\r\n'
        'Content-Type: image/jpeg\r\n'
        f'Content-Length: {len(jpeg)}\r\n'
        '\r\n'
    ).encode('ascii')
    return header + jpeg + b'\r\n'


def safe_video_path(timelapse_dir: str, name: str) -> Optional[str]:
    """Validate *name* as a regular ``.avi`` file inside *timelapse_dir*."""
    if (not isinstance(name, str) or not name or os.path.basename(name) != name
            or '/' in name or '\\' in name or not name.endswith(timelapse.AVI_SUFFIX)):
        return None
    full = os.path.join(timelapse_dir, name)
    try:
        info = os.lstat(full)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return full


def list_video_metadata(timelapse_dir: str) -> List[Dict[str, object]]:
    """Return sorted metadata for assembled ``.avi`` files in *timelapse_dir*."""
    items: List[Dict[str, object]] = []
    for name in timelapse.list_videos(timelapse_dir):
        full = safe_video_path(timelapse_dir, name)
        if full is None:
            continue
        try:
            st = os.stat(full)
        except OSError:
            continue
        items.append({
            'name': name,
            'size_bytes': st.st_size,
            'mtime': st.st_mtime,
            'url': f'/timelapse/videos/{name}',
        })
    return items


class MjpegBroadcaster:
    """On-demand shared MJPEG broadcaster for Mainsail/Fluidd live viewers.

    Starts a single GStreamer H.264->JPEG decoder (or snapshot poller in
    ``crowsnest`` snapshot-URL mode) only while at least one viewer is
    connected; uses zero idle CPU when no viewer is watching.
    """

    def __init__(
        self,
        *,
        mux_port: int = 8888,
        fps: int = 10,
        snapshot_fetcher: Optional[Callable[[], Awaitable[bytes]]] = None,
        use_snapshot_poller: bool = False,
    ):
        self.mux_port = int(mux_port)
        self.fps = max(1, min(30, int(fps)))
        self._snapshot_fetcher = snapshot_fetcher
        self._use_snapshot_poller = use_snapshot_poller
        self._subscribers: Set[asyncio.Queue] = set()
        self._pump_task: Optional[asyncio.Task] = None
        self._latest_frame: bytes = b''

    @property
    def viewer_count(self) -> int:
        return len(self._subscribers)

    @property
    def latest_frame(self) -> bytes:
        return self._latest_frame

    def set_latest_frame(self, jpeg: bytes) -> None:
        if jpeg:
            self._latest_frame = jpeg

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=2)
        self._subscribers.add(queue)
        if self._latest_frame:
            try:
                queue.put_nowait(self._latest_frame)
            except asyncio.QueueFull:
                pass
        if self._pump_task is None or self._pump_task.done():
            self._pump_task = asyncio.create_task(self._pump_loop())
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)
        if not self._subscribers and self._pump_task is not None and not self._pump_task.done():
            self._pump_task.cancel()
            self._pump_task = None

    def _publish(self, jpeg: bytes) -> None:
        self._latest_frame = jpeg
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(jpeg)
            except asyncio.QueueFull:
                pass

    async def _pump_loop(self) -> None:
        try:
            if self._use_snapshot_poller and self._snapshot_fetcher is not None:
                await self._poll_snapshots()
            else:
                await self._stream_from_mux()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            log.warning('mjpeg broadcaster stopped: %s', exc)

    async def _poll_snapshots(self) -> None:
        interval = 1.0 / self.fps
        while self._subscribers:
            t0 = asyncio.get_running_loop().time()
            try:
                assert self._snapshot_fetcher is not None
                jpeg = await self._snapshot_fetcher()
                if jpeg:
                    self._publish(jpeg)
            except Exception as exc:
                log.debug('mjpeg snapshot poll error: %s', exc)
            elapsed = asyncio.get_running_loop().time() - t0
            await asyncio.sleep(max(0.05, interval - elapsed))

    async def _stream_from_mux(self) -> None:
        while self._subscribers:
            proc = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    'gst-launch-1.0', '-q',
                    'tcpclientsrc', 'host=127.0.0.1', f'port={self.mux_port}', 'do-timestamp=true',
                    '!', 'h264parse',
                    '!', 'openh264dec',
                    '!', 'videorate',
                    '!', f'video/x-raw,framerate={self.fps}/1',
                    '!', 'videoconvert',
                    '!', 'jpegenc', 'quality=85',
                    '!', 'fdsink', 'fd=1',
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                buf = bytearray()
                assert proc.stdout is not None
                while self._subscribers:
                    chunk = await proc.stdout.read(65536)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    for frame in extract_jpegs(buf):
                        self._publish(frame)
            except FileNotFoundError:
                # Fallback when gst-launch-1.0 is absent: poll snapshot_fetcher if present.
                if self._snapshot_fetcher is not None:
                    await self._poll_snapshots()
                    return
                await asyncio.sleep(2.0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug('mjpeg mux decoder error: %s', exc)
                await asyncio.sleep(1.0)
            finally:
                if proc is not None and proc.returncode is None:
                    try:
                        proc.terminate()
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass

    async def stop(self) -> None:
        self._subscribers.clear()
        if self._pump_task is not None and not self._pump_task.done():
            self._pump_task.cancel()
            try:
                await self._pump_task
            except asyncio.CancelledError:
                pass
        self._pump_task = None


class KlipperHttpController:
    """Transport-agnostic handler logic for the Klipper HTTP plugin server."""

    def __init__(
        self,
        *,
        get_snapshot: Callable[[], Awaitable[bytes]],
        get_status: Callable[[], Dict[str, object]],
        apply_setting: Callable[[str, object], object],
        timelapse_dir: str,
        on_timelapse_frame: Callable[[], Awaitable[Dict[str, object]]],
        on_session_start: Callable[[], Awaitable[Dict[str, object]]],
        on_session_stop: Callable[[bool], Awaitable[Dict[str, object]]],
        on_timelapse_build: Callable[[], Awaitable[Dict[str, object]]],
        broadcaster: MjpegBroadcaster,
        onvif_context: Optional[object] = None,
    ):
        self.get_snapshot = get_snapshot
        self.get_status = get_status
        self.apply_setting = apply_setting
        self.timelapse_dir = timelapse_dir
        self.on_timelapse_frame = on_timelapse_frame
        self.on_session_start = on_session_start
        self.on_session_stop = on_session_stop
        self.on_timelapse_build = on_timelapse_build
        self.broadcaster = broadcaster
        self.onvif_context = onvif_context

    def status_payload(self) -> Dict[str, object]:
        payload = dict(self.get_status())
        payload['mjpeg_viewers'] = self.broadcaster.viewer_count
        return payload

    def handle_settings_post(self, body: object) -> Tuple[int, Dict[str, object]]:
        """Apply one or more settings fields via ``SettingsCoordinator``."""
        if not isinstance(body, dict) or not body:
            return 400, {'ok': False, 'error': 'expected a non-empty JSON object'}
        # Support either {"field": "rotation", "value": 180} or {"rotation": 180}.
        if 'field' in body and 'value' in body and len(body) == 2:
            items = [(str(body['field']), body['value'])]
        else:
            items = [(str(k), v) for k, v in body.items()]

        changed: List[str] = []
        last_state: Dict[str, object] = {}
        for field_name, value in items:
            result = self.apply_setting(field_name, value)
            last_state = getattr(result, 'state', {}) or {}
            if not getattr(result, 'ok', False):
                return 400, {
                    'ok': False,
                    'field': field_name,
                    'error': getattr(result, 'reason', None) or 'rejected',
                    'state': last_state,
                }
            changed.extend(getattr(result, 'changed', []) or [])
        return 200, {'ok': True, 'changed': changed, 'state': last_state}

    def handle_onvif_post(self, service: str, payload: bytes) -> Tuple[int, bytes]:
        if self.onvif_context is None:
            return 404, b'ONVIF disabled'
        return onvif_facade.soap_response(service, self.onvif_context, payload)


def build_aiohttp_app(controller: KlipperHttpController):
    """Build the ``aiohttp.web.Application`` wrapping *controller*."""
    from aiohttp import web

    async def handle_snapshot(request):
        try:
            jpeg = await controller.get_snapshot()
        except Exception as exc:
            log.warning('HTTP snapshot failed: %s', exc)
            return web.Response(status=503, text='Camera unavailable')
        return web.Response(
            body=jpeg,
            content_type='image/jpeg',
            headers={'Cache-Control': 'no-store'},
        )

    async def handle_stream(request):
        resp = web.StreamResponse(
            status=200,
            headers={
                'Content-Type': f'multipart/x-mixed-replace; boundary={MJPEG_BOUNDARY}',
                'Cache-Control': 'no-store, no-cache, must-revalidate',
                'Pragma': 'no-cache',
            },
        )
        await resp.prepare(request)
        queue = controller.broadcaster.subscribe()
        try:
            while True:
                jpeg = await queue.get()
                await resp.write(format_mjpeg_part(jpeg))
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            controller.broadcaster.unsubscribe(queue)
        return resp

    async def handle_root(request):
        action = (request.query.get('action') or '').strip().lower()
        if action == 'snapshot':
            return await handle_snapshot(request)
        if action == 'stream':
            return await handle_stream(request)
        status = controller.status_payload()
        html = (
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<title>PiBuddyCam Klipper Plugin</title></head>'
            '<body style="font-family:system-ui,sans-serif;max-width:44rem;margin:2rem auto;padding:0 1rem">'
            '<h1>PiBuddyCam (Klipper Plugin)</h1>'
            '<ul>'
            '<li><a href="/?action=snapshot">Snapshot (/?action=snapshot)</a></li>'
            '<li><a href="/?action=stream">MJPEG Stream (/?action=stream)</a></li>'
            '<li><a href="/status">JSON Status (/status)</a></li>'
            '<li><a href="/timelapse/videos">Timelapse Videos (/timelapse/videos)</a></li>'
            '</ul>'
            f'<pre>{json.dumps(status, indent=2, default=str)}</pre>'
            '</body></html>'
        )
        return web.Response(text=html, content_type='text/html', charset='utf-8')

    async def handle_status(request):
        return web.json_response(controller.status_payload())

    async def handle_settings(request):
        try:
            body = await request.json()
        except Exception:
            return web.json_response({'ok': False, 'error': 'invalid JSON body'}, status=400)
        code, payload = controller.handle_settings_post(body)
        return web.json_response(payload, status=code)

    async def handle_timelapse_frame(request):
        res = await controller.on_timelapse_frame()
        return web.json_response(res, status=200 if res.get('ok') else 500)

    async def handle_session_start(request):
        res = await controller.on_session_start()
        return web.json_response(res, status=200 if res.get('ok') else 500)

    async def handle_session_stop(request):
        build = True
        if request.can_read_body:
            try:
                body = await request.json()
                if isinstance(body, dict) and 'build' in body:
                    build = bool(body['build'])
            except Exception:
                pass
        res = await controller.on_session_stop(build)
        return web.json_response(res, status=200 if res.get('ok') else 500)

    async def handle_timelapse_build(request):
        res = await controller.on_timelapse_build()
        return web.json_response(res, status=200 if res.get('ok') else 500)

    async def handle_timelapse_videos(request):
        return web.json_response({
            'ok': True,
            'videos': list_video_metadata(controller.timelapse_dir),
            'active_session': timelapse.active_session(controller.timelapse_dir),
        })

    async def handle_timelapse_download(request):
        name = request.match_info['name']
        full = safe_video_path(controller.timelapse_dir, name)
        if full is None:
            return web.Response(status=404, text='Not found')
        return web.FileResponse(path=full)

    async def handle_onvif(request):
        service = request.match_info['service']
        payload = await request.read()
        code, body = controller.handle_onvif_post(service, payload)
        if code == 404:
            return web.Response(status=404, text='ONVIF disabled')
        return web.Response(
            status=code,
            body=body,
            content_type='application/soap+xml',
            charset='utf-8',
        )

    app = web.Application()
    app.router.add_get('/', handle_root)
    app.router.add_get('/snapshot', handle_snapshot)
    app.router.add_get('/snapshot.jpg', handle_snapshot)
    app.router.add_get('/stream', handle_stream)
    app.router.add_get('/stream.mjpg', handle_stream)
    app.router.add_get('/status', handle_status)
    app.router.add_post('/settings', handle_settings)
    app.router.add_post('/timelapse/frame', handle_timelapse_frame)
    app.router.add_post('/timelapse/session/start', handle_session_start)
    app.router.add_post('/timelapse/session/stop', handle_session_stop)
    app.router.add_post('/timelapse/build', handle_timelapse_build)
    app.router.add_get('/timelapse/videos', handle_timelapse_videos)
    app.router.add_get('/timelapse/videos/{name}', handle_timelapse_download)
    if controller.onvif_context is not None:
        app.router.add_post('/onvif/{service:device|media}_service', handle_onvif)
    return app


async def start_http_server(controller: KlipperHttpController, host: str, port: int):
    """Start the aiohttp server and return its ``AppRunner``."""
    from aiohttp import web

    app = build_aiohttp_app(controller)
    runner = web.AppRunner(app, access_log=log)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    log.info('Klipper HTTP/MJPEG/ONVIF server listening on http://%s:%d', host, port)
    return runner
