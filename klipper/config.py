"""Crowsnest-style INI configuration loader for the PiBuddyCam Klipper plugin.

Reads ``~/printer_data/config/pibuddycam.conf`` (or any path passed via ``-c``),
matching the conventions of ``crowsnest.conf`` and ``moonraker.conf`` so users
can edit settings directly inside Mainsail or Fluidd and restart the
``pibuddycam`` systemd service.

Pure standard library, Python 3.9+ compatible, no side effects on import.
"""
from __future__ import annotations

import configparser
from dataclasses import dataclass, field
import os
import re
from typing import Optional, Tuple
from urllib.parse import urlsplit

DEFAULT_CONFIG_PATH = '~/printer_data/config/pibuddycam.conf'
DEFAULT_LOG_PATH = '~/printer_data/logs/pibuddycam.log'
DEFAULT_STATE_DIR = '~/printer_data/database/pibuddycam'
DEFAULT_TIMELAPSE_DIR = '~/printer_data/timelapse/pibuddycam'
DEFAULT_PRUSA_SERVER = 'connect.prusa3d.com'
LEGACY_PRUSA_SERVERS = frozenset({
    'webcam.connect.prusa3d.com',
    'camera-service-webcam.prusa3d.com',
})

CAMERA_MODES = frozenset({'rpicam', 'v4l2', 'crowsnest', 'rtsp', 'mjpeg'})
V4L2_FORMATS = frozenset({'auto', 'mjpeg', 'raw'})
ENCODERS = frozenset({'auto', 'v4l2h264enc', 'x264enc'})
TIMELAPSE_TRIGGERS = frozenset({'moonraker', 'interval', 'gcode'})
LOG_LEVELS = frozenset({'debug', 'info', 'warning', 'error'})
ROTATIONS = frozenset({0, 90, 180, 270})

QUALITY_TIER_BY_NAME = {'sd': 1, 'hd': 2, 'fhd': 3}
QUALITY_RESOLUTIONS = {1: (640, 480), 2: (1280, 720), 3: (1920, 1080)}
RESOLUTION_TO_QUALITY = {v: k for k, v in QUALITY_RESOLUTIONS.items()}

_RES_RE = re.compile(r'^\s*(\d+)\s*[xX]\s*(\d+)\s*$')
_PREFIX_RE = re.compile(r'^[A-Za-z0-9_/-]+$')


class KlipperConfigError(ValueError):
    """Raised when ``pibuddycam.conf`` contains an invalid value."""


@dataclass
class GeneralConfig:
    log_path: str = DEFAULT_LOG_PATH
    log_level: str = 'info'
    delete_log: bool = False
    state_dir: str = DEFAULT_STATE_DIR
    interface: str = ''


@dataclass
class CameraConfig:
    mode: str = 'rpicam'
    device: str = '/dev/video0'
    v4l2_format: str = 'auto'
    stream_url: str = ''
    snapshot_url: str = ''
    width: int = 1920
    height: int = 1080
    max_fps: int = 30
    rotation: int = 0
    encoder: str = 'auto'
    mux_port: int = 8888
    mux_patched_port: int = 8889
    custom_flags: str = ''

    @property
    def quality_tier(self) -> int:
        return RESOLUTION_TO_QUALITY.get((self.width, self.height), 3)


@dataclass
class HttpConfig:
    enabled: bool = True
    host: str = '0.0.0.0'
    port: int = 8082
    mjpeg_fps: int = 10
    enable_onvif: bool = True


@dataclass
class RtspConfig:
    enabled: bool = True
    port: int = 8554
    path: str = '/live'
    ha_enabled: bool = False
    ha_port: int = 8555
    ha_path: str = '/live'


@dataclass
class PrusaConnectConfig:
    token: str = ''
    fingerprint: str = ''
    server: str = DEFAULT_PRUSA_SERVER
    camera_name: str = 'Klipper Camera'
    snapshot_interval: int = 10
    snapshot_upload_enabled: bool = True
    enable_webrtc: bool = True


@dataclass
class TimelapseConfig:
    enabled: bool = False
    output_dir: str = DEFAULT_TIMELAPSE_DIR
    trigger: str = 'moonraker'
    interval: int = 10
    fps: int = 10
    auto_build: bool = True


@dataclass
class MoonrakerConfig:
    enabled: bool = True
    url: str = 'http://127.0.0.1:7125'
    api_key: str = ''


@dataclass
class MqttConfig:
    enabled: bool = False
    uri: str = 'mqtt://127.0.0.1:1883'
    username: str = ''
    password: str = ''
    client_id: str = ''
    discovery_prefix: str = 'homeassistant'
    topic_prefix: str = 'pibuddycam'
    ca_file: str = ''


@dataclass
class PluginConfig:
    general: GeneralConfig = field(default_factory=GeneralConfig)
    camera: CameraConfig = field(default_factory=CameraConfig)
    http: HttpConfig = field(default_factory=HttpConfig)
    rtsp: RtspConfig = field(default_factory=RtspConfig)
    prusa: PrusaConnectConfig = field(default_factory=PrusaConnectConfig)
    timelapse: TimelapseConfig = field(default_factory=TimelapseConfig)
    moonraker: MoonrakerConfig = field(default_factory=MoonrakerConfig)
    mqtt: MqttConfig = field(default_factory=MqttConfig)
    config_path: str = ''


def _strip_inline_comment(raw: str) -> str:
    """Strip Crowsnest-style inline comments preceded by whitespace."""
    value = raw.strip()
    for sep in (' #', '\t#', ' ;', '\t;'):
        idx = value.find(sep)
        if idx != -1:
            value = value[:idx].rstrip()
    return value


def _expand_path(value: str) -> str:
    if not value:
        return ''
    return os.path.abspath(os.path.expanduser(value))


def _parse_bool(raw: str, key: str) -> bool:
    val = _strip_inline_comment(raw).lower()
    if val in ('1', 'true', 'yes', 'on'):
        return True
    if val in ('0', 'false', 'no', 'off'):
        return False
    raise KlipperConfigError(f'{key}: expected boolean (true/false), got {raw!r}')


def _parse_int(raw: str, key: str, minimum: int, maximum: int) -> int:
    cleaned = _strip_inline_comment(raw)
    try:
        val = int(cleaned)
    except ValueError as exc:
        raise KlipperConfigError(f'{key}: expected integer, got {cleaned!r}') from exc
    if not (minimum <= val <= maximum):
        raise KlipperConfigError(
            f'{key}: must be between {minimum} and {maximum}, got {val}'
        )
    return val


def _parse_resolution(raw: str, key: str = 'camera.resolution') -> Tuple[int, int]:
    cleaned = _strip_inline_comment(raw).lower()
    if cleaned in QUALITY_TIER_BY_NAME:
        return QUALITY_RESOLUTIONS[QUALITY_TIER_BY_NAME[cleaned]]
    match = _RES_RE.match(cleaned)
    if not match:
        raise KlipperConfigError(
            f'{key}: expected WIDTHxHEIGHT (e.g. 1920x1080) or sd/hd/fhd, got {raw!r}'
        )
    w, h = int(match.group(1)), int(match.group(2))
    if not (160 <= w <= 3840 and 120 <= h <= 2160):
        raise KlipperConfigError(f'{key}: resolution out of supported bounds: {w}x{h}')
    return w, h


def _parse_rtsp_path(raw: str, key: str) -> str:
    path = _strip_inline_comment(raw)
    if not path.startswith('/') or path == '/' or any(c.isspace() for c in path):
        raise KlipperConfigError(f'{key}: must be a non-root absolute path like /live')
    return path


def _parse_url(raw: str, key: str, schemes: Tuple[str, ...]) -> str:
    value = raw.strip()
    if not value:
        return ''
    parts = urlsplit(value)
    if parts.scheme.lower() not in schemes or not parts.netloc:
        allowed = '/'.join(schemes)
        raise KlipperConfigError(f'{key}: must be a valid {allowed} URL')
    return value


def _normalize_prusa_server(value: str) -> str:
    cleaned = _strip_inline_comment(value)
    if not cleaned:
        return DEFAULT_PRUSA_SERVER
    if cleaned.lower() in LEGACY_PRUSA_SERVERS:
        return DEFAULT_PRUSA_SERVER
    return cleaned


def _get_str(parser: configparser.ConfigParser, section: str, option: str,
             default: str = '', *, strip_comment: bool = True) -> str:
    if not parser.has_option(section, option):
        return default
    raw = parser.get(section, option)
    return _strip_inline_comment(raw) if strip_comment else raw.strip()


def parse_config_text(text: str, config_path: str = '') -> PluginConfig:
    """Parse and validate a ``pibuddycam.conf`` INI string."""
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(text)
    except configparser.Error as exc:
        raise KlipperConfigError(f'invalid configuration syntax: {exc}') from exc

    cfg = PluginConfig(config_path=config_path)

    # [pibuddycam]
    g = cfg.general
    g.log_path = _expand_path(_get_str(parser, 'pibuddycam', 'log_path', DEFAULT_LOG_PATH))
    g.log_level = _get_str(parser, 'pibuddycam', 'log_level', 'info').lower()
    if g.log_level not in LOG_LEVELS:
        raise KlipperConfigError(
            f'pibuddycam.log_level: must be one of {sorted(LOG_LEVELS)}, got {g.log_level!r}'
        )
    if parser.has_option('pibuddycam', 'delete_log'):
        g.delete_log = _parse_bool(parser.get('pibuddycam', 'delete_log'), 'pibuddycam.delete_log')
    g.state_dir = _expand_path(_get_str(parser, 'pibuddycam', 'state_dir', DEFAULT_STATE_DIR))
    g.interface = _get_str(parser, 'pibuddycam', 'interface', '')

    # [camera]
    c = cfg.camera
    c.mode = _get_str(parser, 'camera', 'mode', 'rpicam').lower()
    if c.mode not in CAMERA_MODES:
        raise KlipperConfigError(
            f'camera.mode: must be one of {sorted(CAMERA_MODES)}, got {c.mode!r}'
        )
    c.device = _get_str(parser, 'camera', 'device', '/dev/video0')
    c.v4l2_format = _get_str(parser, 'camera', 'v4l2_format', 'auto').lower()
    if c.v4l2_format not in V4L2_FORMATS:
        raise KlipperConfigError(
            f'camera.v4l2_format: must be one of {sorted(V4L2_FORMATS)}, got {c.v4l2_format!r}'
        )
    raw_stream_url = _get_str(parser, 'camera', 'stream_url', '', strip_comment=False)
    raw_snapshot_url = _get_str(parser, 'camera', 'snapshot_url', '', strip_comment=False)
    if raw_stream_url:
        c.stream_url = _parse_url(raw_stream_url, 'camera.stream_url', ('http', 'https', 'rtsp', 'rtsps'))
    if raw_snapshot_url:
        c.snapshot_url = _parse_url(raw_snapshot_url, 'camera.snapshot_url', ('http', 'https'))

    if c.mode in ('crowsnest', 'mjpeg', 'rtsp') and not c.stream_url:
        if c.mode == 'crowsnest':
            c.stream_url = 'http://127.0.0.1:8080/?action=stream'
            if not c.snapshot_url:
                c.snapshot_url = 'http://127.0.0.1:8080/?action=snapshot'
        else:
            raise KlipperConfigError(f'camera.stream_url is required when camera.mode is {c.mode!r}')

    if parser.has_option('camera', 'resolution'):
        c.width, c.height = _parse_resolution(parser.get('camera', 'resolution'))
    if parser.has_option('camera', 'max_fps'):
        c.max_fps = _parse_int(parser.get('camera', 'max_fps'), 'camera.max_fps', 1, 60)
    if parser.has_option('camera', 'rotation'):
        rot = _parse_int(parser.get('camera', 'rotation'), 'camera.rotation', 0, 270)
        if rot not in ROTATIONS:
            raise KlipperConfigError(f'camera.rotation: must be one of 0, 90, 180, 270, got {rot}')
        c.rotation = rot
    c.encoder = _get_str(parser, 'camera', 'encoder', 'auto').lower()
    if c.encoder not in ENCODERS:
        raise KlipperConfigError(
            f'camera.encoder: must be one of {sorted(ENCODERS)}, got {c.encoder!r}'
        )
    if parser.has_option('camera', 'mux_port'):
        c.mux_port = _parse_int(parser.get('camera', 'mux_port'), 'camera.mux_port', 1024, 65535)
    if parser.has_option('camera', 'mux_patched_port'):
        c.mux_patched_port = _parse_int(
            parser.get('camera', 'mux_patched_port'), 'camera.mux_patched_port', 1024, 65535
        )
    if c.mux_port == c.mux_patched_port:
        raise KlipperConfigError('camera.mux_port and camera.mux_patched_port must differ')
    c.custom_flags = _get_str(parser, 'camera', 'custom_flags', '')

    # [http]
    h = cfg.http
    if parser.has_option('http', 'enabled'):
        h.enabled = _parse_bool(parser.get('http', 'enabled'), 'http.enabled')
    h.host = _get_str(parser, 'http', 'host', '0.0.0.0') or '0.0.0.0'
    if parser.has_option('http', 'port'):
        h.port = _parse_int(parser.get('http', 'port'), 'http.port', 1, 65535)
    if parser.has_option('http', 'mjpeg_fps'):
        h.mjpeg_fps = _parse_int(parser.get('http', 'mjpeg_fps'), 'http.mjpeg_fps', 1, 30)
    if parser.has_option('http', 'enable_onvif'):
        h.enable_onvif = _parse_bool(parser.get('http', 'enable_onvif'), 'http.enable_onvif')

    # [rtsp]
    r = cfg.rtsp
    if parser.has_option('rtsp', 'enabled'):
        r.enabled = _parse_bool(parser.get('rtsp', 'enabled'), 'rtsp.enabled')
    if parser.has_option('rtsp', 'port'):
        r.port = _parse_int(parser.get('rtsp', 'port'), 'rtsp.port', 1, 65535)
    if parser.has_option('rtsp', 'path'):
        r.path = _parse_rtsp_path(parser.get('rtsp', 'path'), 'rtsp.path')
    if parser.has_option('rtsp', 'ha_enabled'):
        r.ha_enabled = _parse_bool(parser.get('rtsp', 'ha_enabled'), 'rtsp.ha_enabled')
    if parser.has_option('rtsp', 'ha_port'):
        r.ha_port = _parse_int(parser.get('rtsp', 'ha_port'), 'rtsp.ha_port', 1, 65535)
    if parser.has_option('rtsp', 'ha_path'):
        r.ha_path = _parse_rtsp_path(parser.get('rtsp', 'ha_path'), 'rtsp.ha_path')
    if r.enabled and r.ha_enabled and r.port == r.ha_port:
        raise KlipperConfigError('rtsp.port and rtsp.ha_port must differ when both are enabled')

    # [prusa_connect]
    p = cfg.prusa
    p.token = _get_str(parser, 'prusa_connect', 'token', '', strip_comment=False)
    p.fingerprint = _get_str(parser, 'prusa_connect', 'fingerprint', '')
    p.server = _normalize_prusa_server(
        _get_str(parser, 'prusa_connect', 'server', DEFAULT_PRUSA_SERVER)
    )
    name = _get_str(parser, 'prusa_connect', 'camera_name', 'Klipper Camera')
    if not name or len(name) > 64:
        raise KlipperConfigError('prusa_connect.camera_name: must be 1..64 characters')
    p.camera_name = name
    if parser.has_option('prusa_connect', 'snapshot_interval'):
        p.snapshot_interval = _parse_int(
            parser.get('prusa_connect', 'snapshot_interval'),
            'prusa_connect.snapshot_interval', 10, 600,
        )
    if parser.has_option('prusa_connect', 'snapshot_upload_enabled'):
        p.snapshot_upload_enabled = _parse_bool(
            parser.get('prusa_connect', 'snapshot_upload_enabled'),
            'prusa_connect.snapshot_upload_enabled',
        )
    if parser.has_option('prusa_connect', 'enable_webrtc'):
        p.enable_webrtc = _parse_bool(
            parser.get('prusa_connect', 'enable_webrtc'),
            'prusa_connect.enable_webrtc',
        )

    # [timelapse]
    t = cfg.timelapse
    if parser.has_option('timelapse', 'enabled'):
        t.enabled = _parse_bool(parser.get('timelapse', 'enabled'), 'timelapse.enabled')
    t.output_dir = _expand_path(
        _get_str(parser, 'timelapse', 'output_dir', DEFAULT_TIMELAPSE_DIR)
    )
    t.trigger = _get_str(parser, 'timelapse', 'trigger', 'moonraker').lower()
    if t.trigger not in TIMELAPSE_TRIGGERS:
        raise KlipperConfigError(
            f'timelapse.trigger: must be one of {sorted(TIMELAPSE_TRIGGERS)}, got {t.trigger!r}'
        )
    if parser.has_option('timelapse', 'interval'):
        t.interval = _parse_int(parser.get('timelapse', 'interval'), 'timelapse.interval', 1, 3600)
    if parser.has_option('timelapse', 'fps'):
        t.fps = _parse_int(parser.get('timelapse', 'fps'), 'timelapse.fps', 1, 30)
    if parser.has_option('timelapse', 'auto_build'):
        t.auto_build = _parse_bool(parser.get('timelapse', 'auto_build'), 'timelapse.auto_build')

    # [moonraker]
    mr = cfg.moonraker
    if parser.has_option('moonraker', 'enabled'):
        mr.enabled = _parse_bool(parser.get('moonraker', 'enabled'), 'moonraker.enabled')
    raw_mr_url = _get_str(parser, 'moonraker', 'url', 'http://127.0.0.1:7125', strip_comment=False)
    mr.url = _parse_url(raw_mr_url, 'moonraker.url', ('http', 'https')).rstrip('/')
    mr.api_key = _get_str(parser, 'moonraker', 'api_key', '', strip_comment=False)

    # [mqtt]
    mq = cfg.mqtt
    if parser.has_option('mqtt', 'enabled'):
        mq.enabled = _parse_bool(parser.get('mqtt', 'enabled'), 'mqtt.enabled')
    raw_mqtt_uri = _get_str(parser, 'mqtt', 'uri', 'mqtt://127.0.0.1:1883', strip_comment=False)
    if raw_mqtt_uri:
        parts = urlsplit(raw_mqtt_uri)
        if parts.scheme not in ('mqtt', 'mqtts') or not parts.netloc:
            raise KlipperConfigError("mqtt.uri: must use 'mqtt://' or 'mqtts://'")
        if parts.username is not None or parts.password is not None:
            raise KlipperConfigError(
                'mqtt.uri: do not embed credentials in uri; use mqtt.username and mqtt.password'
            )
        mq.uri = raw_mqtt_uri
    mq.username = _get_str(parser, 'mqtt', 'username', '', strip_comment=False)
    mq.password = _get_str(parser, 'mqtt', 'password', '', strip_comment=False)
    mq.client_id = _get_str(parser, 'mqtt', 'client_id', '')
    mq.discovery_prefix = _get_str(parser, 'mqtt', 'discovery_prefix', 'homeassistant')
    mq.topic_prefix = _get_str(parser, 'mqtt', 'topic_prefix', 'pibuddycam')
    for key, val in (('mqtt.discovery_prefix', mq.discovery_prefix),
                     ('mqtt.topic_prefix', mq.topic_prefix)):
        if not val or not _PREFIX_RE.fullmatch(val):
            raise KlipperConfigError(f'{key}: must match [A-Za-z0-9_/-]+')
    ca_file = _get_str(parser, 'mqtt', 'ca_file', '')
    mq.ca_file = _expand_path(ca_file) if ca_file else ''

    return cfg


def load_config(path: Optional[str] = None) -> PluginConfig:
    """Load ``pibuddycam.conf`` from *path* (defaults to ``~/printer_data/config/pibuddycam.conf``).

    If *path* does not exist, returns defaults so the daemon can still start in
    local mode with sensible Crowsnest-compatible defaults.
    """
    resolved = _expand_path(path or os.environ.get('PIBUDDYCAM_CONF', DEFAULT_CONFIG_PATH))
    try:
        with open(resolved, encoding='utf-8') as handle:
            text = handle.read()
    except FileNotFoundError:
        cfg = PluginConfig(config_path=resolved)
        cfg.general.log_path = _expand_path(cfg.general.log_path)
        cfg.general.state_dir = _expand_path(cfg.general.state_dir)
        cfg.timelapse.output_dir = _expand_path(cfg.timelapse.output_dir)
        return cfg
    except OSError as exc:
        raise KlipperConfigError(f'could not read {resolved}: {exc}') from exc
    return parse_config_text(text, config_path=resolved)
