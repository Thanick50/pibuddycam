"""Multi-source H.264 capture pipelines and snapshot helpers for Klipper hosts.

Supports five camera modes so PiBuddyCam can either replace Crowsnest directly
or run alongside an existing Crowsnest installation:

* ``rpicam``    - Raspberry Pi CSI camera (reuses ``app/camera_source.py``)
* ``v4l2``      - USB / V4L2 webcam via GStreamer ``v4l2src``
* ``crowsnest`` - Consumes an existing Crowsnest HTTP MJPEG or RTSP stream
* ``mjpeg``     - Consumes any HTTP MJPEG stream
* ``rtsp``      - Consumes any RTSP H.264 stream

Every source emits H.264 Annex-B with inline SPS/PPS into ``app/stream_mux.py``
so RTSP, Prusa Connect WebRTC, snapshots, MJPEG, and timelapses all share one
camera stream.

Stdlib only, Python 3.9+ compatible.
"""
from __future__ import annotations

import os
import shlex
import subprocess
import sys
from typing import Optional
from urllib.parse import urlsplit
import urllib.request

from klipper import APP_DIR, ensure_app_on_path
from klipper.config import CameraConfig

ensure_app_on_path()
import camera_source  # noqa: E402
import rotation as rotation_mod  # noqa: E402

_VIDEOFLIP = {90: '90r', 180: '180', 270: '90l'}
_DEFAULT_INTRA_PERIOD = 30
_JPEG_SOI = b'\xff\xd8'


def detect_h264_encoder(preferred: str = 'auto', runner=subprocess.run) -> str:
    """Return ``'v4l2h264enc'`` when hardware H.264 encoding is available, else ``'x264enc'``."""
    if preferred in ('v4l2h264enc', 'x264enc'):
        return preferred
    try:
        proc = runner(
            ['gst-inspect-1.0', 'v4l2h264enc'],
            capture_output=True, text=True, timeout=5, check=False,
        )
        if proc.returncode == 0:
            return 'v4l2h264enc'
    except (OSError, subprocess.SubprocessError):
        pass
    return 'x264enc'


def _encoder_stage(encoder: str, width: int, height: int, intra: int = _DEFAULT_INTRA_PERIOD) -> str:
    """Build the GStreamer H.264 encoder + Annex-B byte-stream stage."""
    bitrate_bps = camera_source.bitrate_for(width, height)
    if encoder == 'v4l2h264enc':
        return (
            f'video/x-raw,format=NV12 '
            f'! v4l2h264enc extra-controls="controls,repeat_sequence_header=1,'
            f'h264_profile=0,h264_i_frame_period={intra},video_bitrate={bitrate_bps}" '
            '! "video/x-h264,level=(string)4" '
            '! h264parse config-interval=-1 '
            '! video/x-h264,stream-format=byte-stream,alignment=au '
            '! fdsink fd=1'
        )
    bitrate_kbps = max(256, bitrate_bps // 1000)
    return (
        'video/x-raw,format=I420 '
        f'! x264enc tune=zerolatency speed-preset=ultrafast bitrate={bitrate_kbps} '
        f'key-int-max={intra} byte-stream=true '
        '! "video/x-h264,profile=constrained-baseline" '
        '! h264parse config-interval=-1 '
        '! video/x-h264,stream-format=byte-stream,alignment=au '
        '! fdsink fd=1'
    )


def _rotation_stage(rotation: int) -> str:
    if not rotation:
        return ''
    direction = _VIDEOFLIP.get(rotation)
    if not direction:
        return ''
    return f'! videoflip video-direction={direction} ! videoconvert '


def build_v4l2_capture(device: str, width: int, height: int, fps: int,
                       rotation: int, encoder: str, v4l2_format: str = 'auto') -> str:
    """Build a GStreamer capture pipeline for a USB/V4L2 webcam."""
    dev = shlex.quote(device)
    if v4l2_format == 'mjpeg':
        src = (
            f'v4l2src device={dev} '
            f'! image/jpeg,width={width},height={height},framerate={fps}/1 '
            '! jpegdec ! videoconvert'
        )
    elif v4l2_format == 'raw':
        src = (
            f'v4l2src device={dev} '
            f'! video/x-raw,width={width},height={height},framerate={fps}/1 '
            '! videoconvert'
        )
    else:
        src = (
            f'v4l2src device={dev} '
            '! decodebin ! videoconvert ! videoscale ! videorate '
            f'! video/x-raw,width={width},height={height},framerate={fps}/1 '
            '! videoconvert'
        )
    rot = _rotation_stage(rotation)
    out_w, out_h = rotation_mod.oriented(width, height, rotation)
    enc = _encoder_stage(encoder, out_w, out_h)
    return f'/usr/bin/gst-launch-1.0 -q {src} {rot}! {enc}'


def build_mjpeg_capture(stream_url: str, width: int, height: int,
                        rotation: int, encoder: str) -> str:
    """Build a GStreamer ingest pipeline for an HTTP MJPEG stream (e.g. Crowsnest ustreamer)."""
    loc = shlex.quote(stream_url)
    rot = _rotation_stage(rotation)
    out_w, out_h = rotation_mod.oriented(width, height, rotation)
    enc = _encoder_stage(encoder, out_w, out_h)
    return (
        f'/usr/bin/gst-launch-1.0 -q '
        f'souphttpsrc location={loc} is-live=true '
        f'! multipartdemux ! jpegdec ! videoconvert {rot}! {enc}'
    )


def build_rtsp_capture(stream_url: str, width: int, height: int,
                       rotation: int, encoder: str) -> str:
    """Build a GStreamer ingest pipeline for an RTSP H.264 stream (e.g. Crowsnest camera-streamer).

    Zero-transcode when ``rotation == 0``; decodes, flips, and re-encodes when rotated.
    """
    loc = shlex.quote(stream_url)
    if not rotation:
        return (
            f'/usr/bin/gst-launch-1.0 -q '
            f'rtspsrc location={loc} latency=0 '
            '! rtph264depay ! h264parse config-interval=-1 '
            '! video/x-h264,stream-format=byte-stream,alignment=au '
            '! fdsink fd=1'
        )
    rot = _rotation_stage(rotation)
    out_w, out_h = rotation_mod.oriented(width, height, rotation)
    enc = _encoder_stage(encoder, out_w, out_h)
    return (
        f'/usr/bin/gst-launch-1.0 -q '
        f'rtspsrc location={loc} latency=0 '
        '! rtph264depay ! h264parse ! avdec_h264 ! videoconvert '
        f'{rot}! {enc}'
    )


def effective_mode(camera_cfg: CameraConfig) -> str:
    """Resolve ``crowsnest`` into ``rtsp`` or ``mjpeg`` based on ``stream_url``."""
    if camera_cfg.mode != 'crowsnest':
        return camera_cfg.mode
    scheme = urlsplit(camera_cfg.stream_url).scheme.lower()
    if scheme in ('rtsp', 'rtsps'):
        return 'rtsp'
    return 'mjpeg'


def build_source_pipeline(camera_cfg: CameraConfig, width: int, height: int,
                          rotation: int, *, python: Optional[str] = None,
                          mux_script: Optional[str] = None,
                          encoder: Optional[str] = None,
                          rpicam_backend: Optional[str] = None) -> str:
    """Build the full ``<capture> | stream_mux.py`` shell pipeline."""
    python_exe = python or sys.executable
    mux = mux_script or os.path.join(APP_DIR, 'stream_mux.py')
    mode = effective_mode(camera_cfg)

    if mode == 'rpicam':
        backend = rpicam_backend
        if rotation and backend is None:
            backend = camera_source.detect_rotation_backend(rotation)
        return camera_source.build_source_command(
            width, height, rotation, backend, python=python_exe, mux=mux
        )

    resolved_encoder = encoder or detect_h264_encoder(camera_cfg.encoder)
    if mode == 'v4l2':
        capture = build_v4l2_capture(
            camera_cfg.device, width, height, camera_cfg.max_fps,
            rotation, resolved_encoder, v4l2_format=camera_cfg.v4l2_format,
        )
    elif mode == 'rtsp':
        capture = build_rtsp_capture(
            camera_cfg.stream_url, width, height, rotation, resolved_encoder,
        )
    else:
        capture = build_mjpeg_capture(
            camera_cfg.stream_url, width, height, rotation, resolved_encoder,
        )
    return f'{capture} | {shlex.quote(python_exe)} {shlex.quote(mux)}'


def fetch_snapshot_url(url: str, timeout: float = 5.0) -> bytes:
    """Fetch a single JPEG snapshot from an upstream HTTP URL (e.g. Crowsnest)."""
    req = urllib.request.Request(url, headers={'User-Agent': 'PiBuddyCam-Klipper'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(16 * 1024 * 1024)
    if len(data) < 100 or not data.startswith(_JPEG_SOI):
        raise RuntimeError('fetch_snapshot_url: response is not a valid JPEG')
    return data
