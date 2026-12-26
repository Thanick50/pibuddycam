"""Unified Crowsnest-style Klipper plugin daemon for PiBuddyCam.

Run directly or via ``pibuddycam.service``::

    python3 -m klipper.daemon -c ~/printer_data/config/pibuddycam.conf

Combines camera capture/ingest, local MJPEG/snapshot HTTP serving for Mainsail
and Fluidd, RTSP, ONVIF, Prusa Connect (snapshots, Socket.IO, WebRTC), MQTT,
and Moonraker-driven per-print timelapses inside a single unprivileged service
managed by Moonraker — with zero root privileges and zero risk of rebooting the
Klipper host mid-print.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
import time
from typing import Dict, List, Optional, Tuple

from klipper import ensure_app_on_path
from klipper.config import KlipperConfigError, PluginConfig, load_config
from klipper.http_server import KlipperHttpController, MjpegBroadcaster, start_http_server
from klipper.moonraker import MoonrakerBridge
from klipper.sources import fetch_snapshot_url
from klipper.state_store import HostStateStore, detect_network_info
from klipper.supervisor import ProcessSupervisor

ensure_app_on_path()
import admin_auth  # noqa: E402
import app_metrics  # noqa: E402
import app_version  # noqa: E402
import camera  # noqa: E402
import device_control  # noqa: E402
from features import FIRMWARE_VERSION  # noqa: E402
from http_result import SUCCESS  # noqa: E402
from info_service import (  # noqa: E402
    countdown_after_result,
    info_dirty_after_result,
    next_info_action,
)
import media_build  # noqa: E402
from onvif_facade import OnvifContext  # noqa: E402
import ota  # noqa: E402
from proto import (  # noqa: E402
    WEBRTC_CANDIDATE,
    WEBRTC_OFFER,
    decode_camera_webrtc_message,
    decode_config_message,
    decode_message,
    decode_ice_config,
    encode_camera_webrtc_message,
    find_webrtc_candidate,
)
import quality_control  # noqa: E402
import rtsp_control  # noqa: E402
from scheduling import next_deadline, time_until  # noqa: E402
from settings_coordinator import SettingsCoordinator  # noqa: E402
from state import (  # noqa: E402
    CameraState,
    ENUM_TO_RAW,
    RAW_TO_ENUM,
    RESOLUTIONS,
    SNAPSHOT_INTERVAL_MAX,
    SNAPSHOT_INTERVAL_MIN,
)
import timelapse  # noqa: E402
import timezone  # noqa: E402
import trigger  # noqa: E402
import webrtc_control  # noqa: E402
import webrtc_lifecycle  # noqa: E402

log = logging.getLogger('pibuddycam.klipper')

QUALITY_EVENT_PERSIST = {'change_video_size': False, 'save_video_size': False}


def configure_logging(cfg: PluginConfig) -> None:
    """Set up Crowsnest-style logging to stdout and ``cfg.general.log_path``."""
    level = getattr(logging, cfg.general.log_level.upper(), logging.INFO)
    handlers: List[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    log_path = cfg.general.log_path
    if log_path:
        try:
            os.makedirs(os.path.dirname(log_path) or '.', exist_ok=True)
            if cfg.general.delete_log and os.path.exists(log_path):
                os.remove(log_path)
            handlers.append(logging.FileHandler(log_path, encoding='utf-8'))
        except OSError as exc:
            print(f'pibuddycam: could not open log file {log_path}: {exc}', file=sys.stderr)
    logging.basicConfig(
        level=level,
        format='%(asctime)s.%(msecs)03d %(levelname)-5s %(name)s | %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S',
        handlers=handlers,
        force=True,
    )


def seed_state_from_config(cfg: PluginConfig, state: CameraState,
                           store: HostStateStore) -> List[str]:
    """Seed *state* from ``pibuddycam.conf`` and overlay persisted ``state.json``."""
    state.set_camera_name(cfg.prusa.camera_name)
    state.set_quality(cfg.camera.quality_tier)
    state.set_rotation(cfg.camera.rotation)
    state.set_snapshot_interval(cfg.prusa.snapshot_interval)
    state.snapshot_interval_changed.clear()
    state.snapshot_upload_enabled = cfg.prusa.snapshot_upload_enabled
    state.rtsp_mode = rtsp_control.RTSP_ENABLED if cfg.rtsp.enabled else rtsp_control.RTSP_DISABLED
    state.webrtc_mode = 1 if cfg.prusa.enable_webrtc else 0
    state.webrtc_status = 1 if cfg.prusa.enable_webrtc else 0
    state.timelapse_enabled = cfg.timelapse.enabled
    state.set_timelapse_interval(cfg.timelapse.interval)
    state.timelapse_fps = cfg.timelapse.fps

    persisted = store.load()
    if not persisted:
        return []
    return state.apply_persisted(persisted)


def build_coordinator(
    cfg: PluginConfig,
    state: CameraState,
    store: HostStateStore,
    supervisor: ProcessSupervisor,
    webrtc_holder: List[object],
) -> SettingsCoordinator:
    """Create a ``SettingsCoordinator`` backed by the local supervisor and host store."""
    # Keep RTSP mode persistence inside the Klipper user's state_dir (never /etc/pibuddycam).
    rtsp_control.RTSP_MODE_FILE = os.path.join(store.state_dir, 'rtsp.mode')

    def apply_live_quality(raw_byte: int) -> bool:
        qenum = RAW_TO_ENUM.get(raw_byte)
        if qenum is None:
            return False
        width, height = RESOLUTIONS[qenum]
        ok = supervisor.restart_source(width=width, height=height)
        if not ok:
            return False
        state.quality = qenum
        return True

    def persist_quality(_qenum: int) -> None:
        # Durable state is written by store.save_camera_state in coordinator._commit.
        return None

    def apply_rotation(degrees: int) -> bool:
        return supervisor.restart_source(rotation=degrees)

    def start_webrtc() -> None:
        w = webrtc_holder[0] if webrtc_holder else None
        if w is not None and not getattr(w, 'is_running', False):
            w.start()

    def stop_webrtc() -> None:
        w = webrtc_holder[0] if webrtc_holder else None
        if w is not None and getattr(w, 'is_running', False):
            w.stop()
        state.streaming = False

    return SettingsCoordinator(
        state,
        persist=store.save_camera_state,
        publish=state.mark_info_dirty,
        quality_apply=apply_live_quality,
        quality_persist=persist_quality,
        rotation_apply=apply_rotation,
        rtsp_start=supervisor.start_rtsp,
        rtsp_stop=supervisor.stop_rtsp,
        rtsp_query=supervisor.is_rtsp_running,
        webrtc_start=start_webrtc,
        webrtc_stop=stop_webrtc,
        timezone_apply=None,  # Never alter the Klipper host OS timezone.
    )


def build_mqtt_documents(cfg: PluginConfig) -> Tuple[Dict[str, object], Dict[str, object]]:
    """Build ``(device_doc, secrets_doc)`` matching ``app/mqtt_service.MqttConfig``."""
    device_doc: Dict[str, object] = {
        'camera_name': cfg.prusa.camera_name,
        'mqtt': {
            'enabled': cfg.mqtt.enabled,
            'uri': cfg.mqtt.uri,
            'client_id': cfg.mqtt.client_id,
            'discovery_prefix': cfg.mqtt.discovery_prefix,
            'topic_prefix': cfg.mqtt.topic_prefix,
            'ca_file': cfg.mqtt.ca_file,
        },
    }
    secrets_doc: Dict[str, object] = {}
    if cfg.mqtt.username or cfg.mqtt.password:
        secrets_doc['mqtt'] = {
            'username': cfg.mqtt.username,
            'password': cfg.mqtt.password,
        }
    return device_doc, secrets_doc


def safe_camera_restart(supervisor: ProcessSupervisor, state: CameraState) -> bool:
    """Handle a remote ``reboot`` request safely on a Klipper host.

    Never reboots the host OS (which would abort a running 3D print); instead
    restarts only the managed camera source pipeline and refreshes active RTSP.
    """
    log.warning('Remote reboot requested: restarting camera pipeline only (Klipper host reboot disabled)')
    width, height = state.resolution()
    return supervisor.restart_source(width=width, height=height, rotation=state.rotation)


def _find_sdp(msg: Dict[str, object]) -> str:
    raw = msg.get('raw')
    if not isinstance(raw, dict):
        return ''
    for value in raw.values():
        if isinstance(value, bytes) and b'v=0' in value:
            return value.decode('utf-8', 'replace')
        if isinstance(value, str) and 'v=0' in value:
            return value
    return ''


def _request_id_from_event(data: object) -> Optional[str]:
    if not isinstance(data, (bytes, bytearray)) or not data:
        return None
    try:
        fields = decode_message(bytes(data))
    except Exception:
        return None
    val = fields.get(11)
    if isinstance(val, str) and val:
        return val
    for field_val in fields.values():
        if isinstance(field_val, str) and field_val:
            return field_val
    return None


def _redact(value: object, secrets: Tuple[str, ...]) -> object:
    return admin_auth.redact(value, secrets)


async def run_daemon(cfg: PluginConfig) -> None:
    """Run the unified Klipper PiBuddyCam plugin until SIGTERM/SIGINT."""
    from onvif_discovery import start_ws_discovery
    from signaling import PrusaSignaling
    from upload import make_session, upload_info, upload_snapshot

    os.makedirs(cfg.general.state_dir, exist_ok=True)
    os.makedirs(cfg.timelapse.output_dir, exist_ok=True)

    # Propagate configured mux ports into the process environment for app/ modules.
    os.environ['PIBUDDYCAM_MUX_PORT'] = str(cfg.camera.mux_port)
    os.environ['PIBUDDYCAM_MUX_PATCHED_PORT'] = str(cfg.camera.mux_patched_port)
    camera.DEFAULT_MUX_PORT = cfg.camera.mux_port

    store = HostStateStore(cfg.general.state_dir)
    state = CameraState()
    applied = seed_state_from_config(cfg, state, store)
    if applied:
        log.info('Restored persisted settings from %s: %s', store.state_path, ', '.join(applied))

    iface, mac, ip, ssid, fingerprint = detect_network_info(
        interface=cfg.general.interface,
        configured_fingerprint=cfg.prusa.fingerprint,
        fallback_path=store.identity_fallback_path,
    )
    log.info(
        'Klipper plugin starting: mode=%s resolution=%dx%d rotation=%d iface=%s ip=%s',
        cfg.camera.mode, *state.resolution(), state.rotation, iface, ip or 'unknown',
    )

    supervisor = ProcessSupervisor(cfg)
    webrtc_holder: List[object] = [None]
    coordinator = build_coordinator(cfg, state, store, supervisor, webrtc_holder)

    # Start camera source + stream mux first so RTSP, snapshots, WebRTC, and MJPEG have media.
    width, height = state.resolution()
    supervisor.start_source(width=width, height=height, rotation=state.rotation)

    # Reconcile RTSP services according to config / persisted state.
    rtsp_control.apply_mode(
        state.rtsp_mode,
        state,
        start_service=supervisor.start_rtsp,
        stop_service=supervisor.stop_rtsp,
        query_service=supervisor.is_rtsp_running,
    )
    if cfg.rtsp.ha_enabled:
        supervisor.start_ha_rtsp()

    token = cfg.prusa.token.strip()
    server = cfg.prusa.server
    cloud_enabled = bool(token)
    secrets_tuple: Tuple[str, ...] = tuple(
        s for s in (token, fingerprint, cfg.mqtt.username, cfg.mqtt.password, cfg.moonraker.api_key)
        if s
    )
    if not cloud_enabled:
        log.info('No Prusa Connect token configured; running in local Klipper/Crowsnest mode')

    # Snapshot capture helper: prefer fast upstream snapshot_url in crowsnest mode,
    # else decode a frame from the local H.264 stream mux.
    def capture_frame_sync() -> bytes:
        if cfg.camera.snapshot_url:
            try:
                return fetch_snapshot_url(cfg.camera.snapshot_url)
            except Exception as exc:
                log.debug('Upstream snapshot_url failed (%s); falling back to mux', exc)
        w, h = state.resolution()
        return camera.capture_jpeg(w, h, mux_port=cfg.camera.mux_port)

    async def capture_frame_async() -> bytes:
        jpeg = await asyncio.to_thread(capture_frame_sync)
        state.last_capture_at = time.time()
        state.last_capture_ok = True
        broadcaster.set_latest_frame(jpeg)
        return jpeg

    broadcaster = MjpegBroadcaster(
        mux_port=cfg.camera.mux_port,
        fps=cfg.http.mjpeg_fps,
        snapshot_fetcher=capture_frame_async,
        use_snapshot_poller=bool(cfg.camera.snapshot_url),
    )

    session_builder = media_build.BuildManager(cfg.timelapse.output_dir)
    loop = asyncio.get_running_loop()

    # Timelapse helpers shared by HTTP routes, Moonraker bridge, Prusa Connect, and MQTT.
    async def take_timelapse_frame() -> Dict[str, object]:
        try:
            jpeg = await capture_frame_async()
            target = timelapse.session_frame_dir(cfg.timelapse.output_dir)
            path = await asyncio.to_thread(timelapse.save_frame, jpeg, target)
            log.info('Timelapse: stored %s', os.path.basename(path))
            return {'ok': True, 'file': os.path.basename(path)}
        except Exception as exc:
            log.warning('Timelapse capture failed: %s', exc)
            return {'ok': False, 'error': str(exc)}

    async def start_timelapse_session() -> Dict[str, object]:
        try:
            name = await asyncio.to_thread(timelapse.open_session, cfg.timelapse.output_dir)
            state.timelapse_recording = True
            log.info('Timelapse: opened session %s', name)
            return {'ok': True, 'session': name}
        except Exception as exc:
            log.warning('Timelapse open session failed: %s', exc)
            return {'ok': False, 'error': str(exc)}

    async def stop_timelapse_session(auto_build: bool = True) -> Dict[str, object]:
        try:
            name = await asyncio.to_thread(timelapse.close_session, cfg.timelapse.output_dir)
            state.timelapse_recording = False
            if name and auto_build:
                w, h = state.oriented_resolution()
                loop.run_in_executor(
                    None,
                    lambda: session_builder.enqueue_session(name, state.timelapse_fps, w, h),
                )
            log.info('Timelapse: closed session %s (auto_build=%s)', name, auto_build)
            return {'ok': True, 'session': name, 'queued_build': bool(name and auto_build)}
        except Exception as exc:
            log.warning('Timelapse close session failed: %s', exc)
            return {'ok': False, 'error': str(exc)}

    def build_timelapse_sync() -> bool:
        try:
            w, h = state.oriented_resolution()
            path = timelapse.build_avi(
                cfg.timelapse.output_dir, fps=state.timelapse_fps, width=w, height=h,
            )
        except Exception as exc:
            log.warning('Timelapse build failed: %s', exc)
            return False
        if path:
            log.info('Timelapse build: wrote %s', path)
            return True
        log.warning('Timelapse build: no frames stored')
        return False

    async def build_timelapse_async() -> Dict[str, object]:
        ok = await asyncio.to_thread(build_timelapse_sync)
        return {'ok': ok}

    # Moonraker bridge: print-state timelapse automation + native Klipper remote methods.
    async def on_print_start(filename: str) -> None:
        log.info('Moonraker: print started (%s)', filename or 'unknown')
        if cfg.timelapse.enabled and cfg.timelapse.trigger in ('moonraker', 'gcode'):
            await start_timelapse_session()

    async def on_print_end(print_state: str, filename: str) -> None:
        log.info('Moonraker: print ended (state=%s, file=%s)', print_state, filename or 'unknown')
        if cfg.timelapse.trigger in ('moonraker', 'gcode'):
            active = timelapse.active_session(cfg.timelapse.output_dir)
            if active:
                await stop_timelapse_session(auto_build=cfg.timelapse.auto_build)

    async def on_remote_method(method: str, _params: Dict[str, object]) -> None:
        log.info('Moonraker remote method invoked: %s', method)
        if method == 'pibuddycam_take_frame':
            await take_timelapse_frame()
        elif method == 'pibuddycam_start_session':
            await start_timelapse_session()
        elif method == 'pibuddycam_stop_session':
            await stop_timelapse_session(auto_build=cfg.timelapse.auto_build)
        elif method == 'pibuddycam_build_timelapse':
            await build_timelapse_async()

    moonraker_bridge: Optional[MoonrakerBridge] = None
    if cfg.moonraker.enabled:
        moonraker_bridge = MoonrakerBridge(
            cfg.moonraker.url,
            api_key=cfg.moonraker.api_key,
            on_print_start=on_print_start,
            on_print_end=on_print_end,
            on_remote_method=on_remote_method,
        )

    # ONVIF context pointing at our configured non-privileged HTTP and RTSP ports.
    onvif_context = None
    if cfg.http.enabled and cfg.http.enable_onvif:
        rtsp_port_for_onvif = cfg.rtsp.ha_port if cfg.rtsp.ha_enabled else cfg.rtsp.port
        onvif_context = OnvifContext.create(
            state, ip or '127.0.0.1', mac, FIRMWARE_VERSION, stable_seed=fingerprint,
        )
        onvif_context.http_port = cfg.http.port
        onvif_context.rtsp_port = rtsp_port_for_onvif
        onvif_context.frame_rate = cfg.camera.max_fps

    # Prusa Connect session + signaling.
    session = make_session()
    sig = PrusaSignaling(fingerprint, token, state, mac=mac, ip=ip, ssid=ssid)

    # Optional WebRTC (gracefully skipped if PyGObject/GStreamer WebRTC isn't installed).
    webrtc = None
    if cfg.prusa.enable_webrtc and cloud_enabled:
        try:
            from webrtc import PrusaWebRTC

            async def on_webrtc_offer(request_id, sdp_text):
                msg = encode_camera_webrtc_message(
                    token, request_id, fingerprint, WEBRTC_OFFER, sdp=sdp_text
                )
                await sig.sio_emit('webrtc', msg)

            async def on_ice_candidate(request_id, candidate, mline_index):
                msg = encode_camera_webrtc_message(
                    token, request_id, fingerprint, WEBRTC_CANDIDATE,
                    candidate=candidate, mid=str(mline_index),
                )
                await sig.sio_emit('webrtc', msg)

            async def on_stream_ended(reason):
                state.turn_online = False
                state.streaming = False
                log.info('WebRTC stream ended (%s)', reason)

            def on_teardown():
                state.turn_online = False

            async def on_connection_info(client_id, local_code, remote_code):
                await sig.send_webrtc_connection_info(client_id, local_code, remote_code)

            webrtc = PrusaWebRTC(
                on_offer=on_webrtc_offer,
                on_ice_candidate=on_ice_candidate,
                on_stream_ended=on_stream_ended,
                on_connection_info=on_connection_info,
                on_teardown=on_teardown,
            )
            webrtc.start()
            webrtc_holder[0] = webrtc
        except Exception as exc:
            log.warning('Prusa WebRTC unavailable (%s); snapshots and RTSP continue normally', exc)
            state.webrtc_status = 0

    # Optional MQTT service (isolated off the event loop).
    mqtt_service_instance = None
    mqtt_start_task = None
    if cfg.mqtt.enabled:
        try:
            import mqtt_service

            dev_doc, sec_doc = build_mqtt_documents(cfg)
            mqtt_cfg = mqtt_service.MqttConfig.from_documents(
                dev_doc, sec_doc, device_seed=fingerprint
            )
            if mqtt_cfg.enabled:
                mqtt_service_instance = mqtt_service.MqttService(
                    coordinator,
                    mqtt_cfg,
                    application_version=app_version.application_version(),
                    serial=mqtt_cfg.device_id,
                    mac=mac,
                    build_timelapse=build_timelapse_sync,
                    restart=lambda: safe_camera_restart(supervisor, state),
                    metrics_provider=app_metrics.metrics_provider,
                    loop=loop,
                    secrets=secrets_tuple,
                )

                async def _start_mqtt():
                    try:
                        started = await asyncio.to_thread(mqtt_service_instance.start)
                        log.info('MQTT %s (%s)', 'connected' if started else 'not connected', mqtt_cfg.uri)
                    except Exception as exc:
                        log.warning('MQTT start failed: %s', admin_auth.error_text(exc, secrets_tuple))

                mqtt_start_task = asyncio.create_task(_start_mqtt())
        except Exception as exc:
            log.warning('MQTT unavailable: %s', admin_auth.error_text(exc, secrets_tuple))

    # Prusa Connect background loops & event dispatcher.
    async def wait_for_deadline_or_change(deadline: float) -> None:
        remaining = time_until(deadline)
        if remaining <= 0:
            return
        try:
            await asyncio.wait_for(state.snapshot_interval_changed.wait(), timeout=remaining)
        except asyncio.TimeoutError:
            return
        state.snapshot_interval_changed.clear()

    async def snapshot_loop() -> None:
        last_start = time.monotonic()
        while True:
            deadline = next_deadline(last_start, state.snapshot_interval)
            await wait_for_deadline_or_change(deadline)
            last_start = time.monotonic()
            if not state.periodic_snapshot_allowed():
                continue
            try:
                jpeg = await capture_frame_async()
            except Exception as exc:
                state.last_capture_at = time.time()
                state.last_capture_ok = False
                log.error('Snapshot capture error: %s', _redact(str(exc), secrets_tuple))
                continue
            try:
                status_code, result_class = await upload_snapshot(
                    session, jpeg, token, fingerprint, server
                )
                state.last_snapshot_at = time.time()
                state.last_snapshot_ok = (result_class == SUCCESS)
                log.info('Prusa snapshot: HTTP %s (%s, %d bytes)', status_code, result_class, len(jpeg))
            except Exception as exc:
                state.last_snapshot_at = time.time()
                state.last_snapshot_ok = False
                log.error('Prusa snapshot upload error: %s', _redact(str(exc), secrets_tuple))

    async def info_service_loop() -> None:
        countdown = 0
        failures = 0
        while True:
            await asyncio.sleep(1)
            attempt, countdown = next_info_action(state.info_dirty, countdown)
            if not attempt:
                if not state.info_dirty:
                    failures = 0
                continue
            try:
                status_code, result_class, _ = await upload_info(
                    session, state, token, fingerprint, mac, ip, ssid, server
                )
            except Exception as exc:
                log.error('/c/info refresh error: %s', _redact(str(exc), secrets_tuple))
                state.info_dirty = info_dirty_after_result('connection_error', failures)
                countdown = countdown_after_result('connection_error', failures)
                failures += 1
                continue
            if result_class == SUCCESS:
                state.info_dirty = False
                countdown = 0
                failures = 0
                log.info('/c/info refresh: HTTP %s', status_code)
            else:
                state.info_dirty = info_dirty_after_result(result_class, failures)
                countdown = countdown_after_result(result_class, failures)
                failures += 1

    async def timelapse_interval_loop() -> None:
        while True:
            if not state.timelapse_enabled or cfg.timelapse.trigger != 'interval':
                await asyncio.sleep(1)
                continue
            await take_timelapse_frame()
            await asyncio.sleep(state.timelapse_interval)

    async def send_timelapse_file_list(request_id: Optional[str] = None) -> None:
        listing = timelapse.file_list_entries(cfg.timelapse.output_dir)
        if not listing:
            return
        fragments = timelapse.file_list_fragments(listing)
        for index, (page, total, chunk) in enumerate(fragments):
            fragment = timelapse.format_file_list_fragment(page, total, chunk)
            await sig.send_file_list(fragment, request_id)
            if index + 1 < len(fragments):
                await asyncio.sleep(0.05)

    async def dispatch_trigger(action: str, request_id: Optional[str]) -> None:
        if action == trigger.STATUS:
            await sig.send_status(request_id=request_id)
        elif action == trigger.FEATURES:
            await sig.send_features(request_id=request_id)
        elif action == trigger.PROTOCOL_INFO:
            await sig.send_protobuf_version(request_id=request_id)
        elif action == trigger.SNAPSHOT:
            try:
                jpeg = await capture_frame_async()
                _st, result_class = await upload_snapshot(session, jpeg, token, fingerprint, server)
                state.last_snapshot_at = time.time()
                state.last_snapshot_ok = (result_class == SUCCESS)
            except Exception as exc:
                log.error('Trigger snapshot failed: %s', _redact(str(exc), secrets_tuple))
        elif action in (trigger.SNAPSHOT_ENABLE, trigger.SNAPSHOT_DISABLE):
            coordinator.set_snapshot_upload(action == trigger.SNAPSHOT_ENABLE)
        elif action in (trigger.RTSP_START, trigger.RTSP_STOP):
            mode = rtsp_control.RTSP_ENABLED if action == trigger.RTSP_START else rtsp_control.RTSP_DISABLED
            coordinator.set_rtsp_mode(mode)
        elif action == trigger.REBOOT:
            device_control.request_reboot(state, lambda: safe_camera_restart(supervisor, state))
        elif action == trigger.FW_UPDATE:
            log.warning('OTA fw_update declined (%s)', ota.decline_reason())
        elif action in (trigger.TIMELAPSE_ENABLE, trigger.TIMELAPSE_DISABLE):
            coordinator.set_timelapse_enabled(action)
        elif action == trigger.TIMELAPSE_MAKE:
            await build_timelapse_async()
        elif action == trigger.TIMELAPSE_FILE_LIST:
            await send_timelapse_file_list(request_id)

    async def handle_sio_event(event: str, data: object) -> None:
        if event == 'webrtc' and isinstance(data, bytes) and webrtc is not None:
            msg = decode_camera_webrtc_message(data)
            if msg['ice_config']:
                if not webrtc_control.offer_allowed(state) or not msg['request_id']:
                    return
                servers, turn_user, turn_cred = decode_ice_config(msg['ice_config'])
                state.streaming = True
                await asyncio.sleep(1)
                try:
                    webrtc.create_offer(
                        msg['client_id'] or msg['session_id'] or msg['request_id'],
                        servers, loop, turn_user, turn_cred,
                    )
                except Exception as exc:
                    log.error('WebRTC create_offer failed: %s', exc)
                    state.streaming = False
            elif msg['field5'] == WEBRTC_CANDIDATE:
                candidate = find_webrtc_candidate(msg)
                if candidate:
                    webrtc.add_ice_candidate(candidate)
                    if webrtc_lifecycle.parse_candidate_type(candidate) == 'relay':
                        state.turn_online = True
            elif _find_sdp(msg):
                webrtc.handle_answer(msg['request_id'], _find_sdp(msg))
        elif event == 'trigger' and isinstance(data, bytes):
            decoded = trigger.decode_trigger(data)
            for action in trigger.trigger_actions(decoded):
                await dispatch_trigger(action, decoded.request_id or None)
        elif event == 'configuration' and isinstance(data, bytes):
            msg = decode_config_message(data)
            if not isinstance(msg, dict):
                return
            vq = msg.get(8)
            if isinstance(vq, dict) and vq.get(1) in (1, 2, 3):
                raw = ENUM_TO_RAW.get(vq[1])
                if raw is not None:
                    coordinator.set_quality(raw, persist=True)
            if msg.get(2) is not None:
                coordinator.set_timelapse_interval(msg.get(2))
            t3 = msg.get(3)
            if isinstance(t3, dict):
                if t3.get(4) is not None:
                    device_control.apply_light_control(t3.get(4), state)
                if t3.get(5) is not None:
                    coordinator.set_snapshot_interval(t3.get(5))
            if msg.get('camera_name') is not None:
                coordinator.set_camera_name(msg.get('camera_name'))
            if msg.get('snapshot_interval') is not None:
                coordinator.set_snapshot_interval(msg.get('snapshot_interval'))
            if msg.get('video_quality') is not None:
                qenum = {'sd': 1, 'hd': 2, 'fhd': 3}.get(str(msg['video_quality']).lower())
                if qenum is not None:
                    coordinator.set_quality(ENUM_TO_RAW[qenum], persist=True)
            if msg.get('rtsp') is not None:
                rmode = rtsp_control.mode_from_config(msg.get('rtsp'))
                if rmode is not None:
                    coordinator.set_rtsp_mode(rmode)
            if msg.get('webrtc') is not None:
                wreq = {'on': 1, 'off': 0}.get(str(msg['webrtc']).strip().lower())
                if wreq is not None:
                    res = coordinator.set_webrtc_mode(wreq)
                    if res.ok and wreq == 1 and state.rtsp_mode != 1:
                        coordinator.set_rtsp_mode(1)
        elif event == 'set_rtsp_server_mode':
            rmode = rtsp_control.decode_mode(data)
            if rmode is not None:
                coordinator.set_rtsp_mode(rmode)
        elif event == 'set_webrtc_mode':
            wreq = webrtc_control.decode_mode(data)
            if wreq is not None:
                coordinator.set_webrtc_mode(wreq)
        elif event in ('change_video_size', 'save_video_size'):
            val = data[0] if isinstance(data, (bytes, bytearray)) and data else None
            coordinator.set_quality(val, persist=QUALITY_EVENT_PERSIST.get(event, False))
        elif event == 'timelapse_get_file_list':
            await send_timelapse_file_list(_request_id_from_event(data))

    sig.on_trigger(handle_sio_event)

    # Build status provider for GET /status.
    def status_snapshot() -> Dict[str, object]:
        w, h = state.oriented_resolution()
        return {
            'plugin': 'pibuddycam-klipper',
            'version': app_version.application_version(),
            'camera': {
                'mode': cfg.camera.mode,
                'name': state.camera_name,
                'resolution': f'{w}x{h}',
                'rotation': state.rotation,
                'quality_tier': state.quality,
                'last_capture_ok': state.last_capture_ok,
                'last_capture_at': state.last_capture_at,
            },
            'prusa_connect': {
                'enabled': cloud_enabled,
                'server': server,
                'snapshot_upload_enabled': state.snapshot_upload_enabled,
                'snapshot_interval': state.snapshot_interval,
                'last_snapshot_ok': state.last_snapshot_ok,
                'last_snapshot_at': state.last_snapshot_at,
                'streaming': state.streaming,
            },
            'processes': supervisor.status(),
            'timelapse': {
                'enabled': state.timelapse_enabled,
                'trigger': cfg.timelapse.trigger,
                'recording': state.timelapse_recording,
                'active_session': timelapse.active_session(cfg.timelapse.output_dir),
                'output_dir': cfg.timelapse.output_dir,
                'fps': state.timelapse_fps,
            },
            'moonraker': moonraker_bridge.status() if moonraker_bridge else {'enabled': False},
        }

    # Start Crowsnest-compatible HTTP server + ONVIF WS-Discovery.
    http_runner = None
    discovery_transport = None
    if cfg.http.enabled:
        controller = KlipperHttpController(
            get_snapshot=capture_frame_async,
            get_status=status_snapshot,
            apply_setting=coordinator.apply_mutation,
            timelapse_dir=cfg.timelapse.output_dir,
            on_timelapse_frame=take_timelapse_frame,
            on_session_start=start_timelapse_session,
            on_session_stop=stop_timelapse_session,
            on_timelapse_build=build_timelapse_async,
            broadcaster=broadcaster,
            onvif_context=onvif_context,
        )
        try:
            http_runner = await start_http_server(controller, cfg.http.host, cfg.http.port)
        except OSError as exc:
            log.warning('HTTP server unavailable on %s:%d: %s', cfg.http.host, cfg.http.port, exc)
        if http_runner is not None and onvif_context is not None:
            try:
                discovery_transport = await start_ws_discovery(onvif_context)
            except OSError as exc:
                log.warning('ONVIF WS-Discovery unavailable: %s', exc)

    # Background tasks.
    tasks: List[asyncio.Task] = [
        asyncio.create_task(supervisor.watchdog_loop()),
        asyncio.create_task(timelapse_interval_loop()),
    ]
    if moonraker_bridge is not None:
        tasks.append(asyncio.create_task(moonraker_bridge.run()))

    if cloud_enabled:
        try:
            status_code, result_class, _body = await upload_info(
                session, state, token, fingerprint, mac, ip, ssid, server
            )
            log.info('Prusa /c/info initial upload: HTTP %s (%s)', status_code, result_class)
            state.info_dirty = info_dirty_after_result(result_class, 0)
        except Exception as exc:
            log.warning('Prusa /c/info initial upload failed: %s', _redact(str(exc), secrets_tuple))
        tasks.append(asyncio.create_task(snapshot_loop()))
        tasks.append(asyncio.create_task(info_service_loop()))
        try:
            await sig.connect()
            tasks.append(asyncio.create_task(sig.supervise()))
        except Exception as exc:
            log.warning('Prusa signaling initial connect failed: %s', _redact(str(exc), secrets_tuple))

    # Wait for SIGTERM / SIGINT.
    stop_event = asyncio.Event()
    for sig_num in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig_num, stop_event.set)
        except NotImplementedError:
            pass

    try:
        await stop_event.wait()
    finally:
        log.info('Klipper plugin shutting down...')
        if moonraker_bridge is not None:
            moonraker_bridge.stop()
        for task in tasks:
            task.cancel()
        if mqtt_start_task is not None:
            mqtt_start_task.cancel()
        if mqtt_service_instance is not None:
            try:
                await asyncio.to_thread(mqtt_service_instance.stop)
            except Exception:
                pass
        if webrtc is not None:
            try:
                webrtc.stop()
            except Exception:
                pass
        await broadcaster.stop()
        if discovery_transport is not None:
            discovery_transport.close()
        if http_runner is not None:
            await http_runner.cleanup()
        session_builder.stop()
        supervisor.stop_all()
        await session.close()


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog='pibuddycam-klipper',
        description='PiBuddyCam Crowsnest-style Klipper/Moonraker camera plugin',
    )
    parser.add_argument(
        '-c', '--config',
        default=None,
        help='Path to pibuddycam.conf (default: ~/printer_data/config/pibuddycam.conf)',
    )
    parser.add_argument(
        '--check-config',
        action='store_true',
        help='Validate pibuddycam.conf and exit without starting services',
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    try:
        cfg = load_config(args.config)
    except KlipperConfigError as exc:
        print(f'pibuddycam: configuration error: {exc}', file=sys.stderr)
        return 2
    if args.check_config:
        print(
            f'OK: {cfg.config_path} '
            f'(mode={cfg.camera.mode}, {cfg.camera.width}x{cfg.camera.height}, '
            f'http={cfg.http.host}:{cfg.http.port}, rtsp={cfg.rtsp.port}{cfg.rtsp.path})'
        )
        return 0
    configure_logging(cfg)
    try:
        asyncio.run(run_daemon(cfg))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
