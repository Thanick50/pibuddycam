import types
import unittest

from klipper.config import CameraConfig
from klipper.sources import (
    build_source_pipeline,
    detect_h264_encoder,
    effective_mode,
)


class TestKlipperSources(unittest.TestCase):
    def test_rpicam_zero_and_rotated(self):
        cfg = CameraConfig(mode='rpicam')
        cmd0 = build_source_pipeline(cfg, 1920, 1080, 0, python='/usr/bin/python3', mux_script='/app/stream_mux.py')
        self.assertIn('/usr/bin/rpicam-vid', cmd0)
        self.assertIn('--width 1920 --height 1080', cmd0)
        self.assertIn('| /usr/bin/python3 /app/stream_mux.py', cmd0)

        cmd180 = build_source_pipeline(
            cfg, 1280, 720, 180, python='/usr/bin/python3', mux_script='/app/stream_mux.py',
            rpicam_backend='software',
        )
        self.assertIn('libcamerasrc', cmd180)
        self.assertIn('videoflip video-direction=180', cmd180)

    def test_v4l2_formats_rotation_and_encoders(self):
        cfg = CameraConfig(mode='v4l2', device='/dev/v4l/by-id/usb cam 0', v4l2_format='mjpeg', max_fps=25)
        cmd = build_source_pipeline(
            cfg, 1280, 720, 90, python='/usr/bin/python3', mux_script='/app/stream_mux.py',
            encoder='x264enc',
        )
        self.assertIn("v4l2src device='/dev/v4l/by-id/usb cam 0'", cmd)
        self.assertIn('image/jpeg,width=1280,height=720,framerate=25/1 ! jpegdec', cmd)
        self.assertIn('videoflip video-direction=90r', cmd)
        self.assertIn('x264enc tune=zerolatency', cmd)
        self.assertIn('h264parse config-interval=-1', cmd)

        cfg_raw = CameraConfig(mode='v4l2', device='/dev/video2', v4l2_format='raw')
        cmd_hw = build_source_pipeline(
            cfg_raw, 640, 480, 0, python='/usr/bin/python3', mux_script='/app/stream_mux.py',
            encoder='v4l2h264enc',
        )
        self.assertIn('video/x-raw,width=640,height=480', cmd_hw)
        self.assertIn('v4l2h264enc', cmd_hw)
        self.assertNotIn('videoflip', cmd_hw)

    def test_crowsnest_mjpeg_vs_rtsp(self):
        cfg_http = CameraConfig(mode='crowsnest', stream_url='http://127.0.0.1:8080/?action=stream')
        self.assertEqual(effective_mode(cfg_http), 'mjpeg')
        cmd_http = build_source_pipeline(
            cfg_http, 1280, 720, 0, python='/usr/bin/python3', mux_script='/app/stream_mux.py',
            encoder='x264enc',
        )
        self.assertIn("souphttpsrc location='http://127.0.0.1:8080/?action=stream' is-live=true", cmd_http)
        self.assertIn('multipartdemux ! jpegdec', cmd_http)

        cfg_rtsp = CameraConfig(mode='crowsnest', stream_url='rtsp://127.0.0.1:8554/stream')
        self.assertEqual(effective_mode(cfg_rtsp), 'rtsp')
        cmd_rtsp_zero = build_source_pipeline(
            cfg_rtsp, 1920, 1080, 0, python='/usr/bin/python3', mux_script='/app/stream_mux.py',
            encoder='x264enc',
        )
        # Zero-transcode pass-through when unrotated.
        self.assertIn('rtspsrc location=rtsp://127.0.0.1:8554/stream latency=0', cmd_rtsp_zero)
        self.assertIn('rtph264depay ! h264parse config-interval=-1', cmd_rtsp_zero)
        self.assertNotIn('x264enc', cmd_rtsp_zero)

        cmd_rtsp_rot = build_source_pipeline(
            cfg_rtsp, 1920, 1080, 180, python='/usr/bin/python3', mux_script='/app/stream_mux.py',
            encoder='x264enc',
        )
        self.assertIn('avdec_h264', cmd_rtsp_rot)
        self.assertIn('videoflip video-direction=180', cmd_rtsp_rot)
        self.assertIn('x264enc', cmd_rtsp_rot)

    def test_detect_h264_encoder(self):
        self.assertEqual(detect_h264_encoder('x264enc'), 'x264enc')
        self.assertEqual(detect_h264_encoder('v4l2h264enc'), 'v4l2h264enc')

        ok_runner = lambda *a, **kw: types.SimpleNamespace(returncode=0)
        fail_runner = lambda *a, **kw: types.SimpleNamespace(returncode=1)
        self.assertEqual(detect_h264_encoder('auto', runner=ok_runner), 'v4l2h264enc')
        self.assertEqual(detect_h264_encoder('auto', runner=fail_runner), 'x264enc')


if __name__ == '__main__':
    unittest.main()
