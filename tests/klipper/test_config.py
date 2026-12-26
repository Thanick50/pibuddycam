import json
import os
import tempfile
import unittest

from klipper import REPO_ROOT
from klipper.config import (
    DEFAULT_PRUSA_SERVER,
    KlipperConfigError,
    load_config,
    parse_config_text,
)


class TestKlipperConfig(unittest.TestCase):
    def test_shipped_template_parses_cleanly(self):
        template = os.path.join(REPO_ROOT, 'klipper', 'templates', 'pibuddycam.conf')
        cfg = load_config(template)
        self.assertEqual(cfg.camera.mode, 'rpicam')
        self.assertEqual((cfg.camera.width, cfg.camera.height), (1920, 1080))
        self.assertEqual(cfg.camera.rotation, 0)
        self.assertEqual(cfg.http.port, 8082)
        self.assertEqual(cfg.rtsp.port, 8554)
        self.assertEqual(cfg.prusa.server, DEFAULT_PRUSA_SERVER)
        self.assertEqual(cfg.timelapse.trigger, 'moonraker')
        self.assertTrue(cfg.moonraker.enabled)
        self.assertFalse(cfg.mqtt.enabled)

    def test_system_dependencies_json_valid(self):
        deps_path = os.path.join(REPO_ROOT, 'klipper', 'system-dependencies.json')
        with open(deps_path, encoding='utf-8') as handle:
            doc = json.load(handle)
        self.assertIn('debian', doc)
        self.assertIn('python3-gi', doc['debian'])
        self.assertIn('gir1.2-gst-rtsp-server-1.0', doc['debian'])

    def test_missing_file_returns_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(os.path.join(tmp, 'nonexistent.conf'))
            self.assertEqual(cfg.camera.mode, 'rpicam')
            self.assertEqual(cfg.http.port, 8082)

    def test_inline_comments_and_secret_preservation(self):
        text = """
[pibuddycam]
log_level: debug   # verbose logging
delete_log: true   ; clean start

[camera]
mode: v4l2         # USB webcam
device: /dev/v4l/by-id/usb-Cam # inline comment
resolution: hd     # 1280x720 shortcut
rotation: 180      # upside down

[prusa_connect]
token: tok#with;special#chars
server: webcam.connect.prusa3d.com # legacy server normalized

[mqtt]
enabled: true
uri: mqtts://broker.local:8883
username: user#1
password: p@ss#word;123
"""
        cfg = parse_config_text(text)
        self.assertEqual(cfg.general.log_level, 'debug')
        self.assertTrue(cfg.general.delete_log)
        self.assertEqual(cfg.camera.mode, 'v4l2')
        self.assertEqual(cfg.camera.device, '/dev/v4l/by-id/usb-Cam')
        self.assertEqual((cfg.camera.width, cfg.camera.height), (1280, 720))
        self.assertEqual(cfg.camera.quality_tier, 2)
        self.assertEqual(cfg.camera.rotation, 180)
        self.assertEqual(cfg.prusa.token, 'tok#with;special#chars')
        self.assertEqual(cfg.prusa.server, DEFAULT_PRUSA_SERVER)
        self.assertEqual(cfg.mqtt.username, 'user#1')
        self.assertEqual(cfg.mqtt.password, 'p@ss#word;123')

    def test_crowsnest_mode_defaults_urls(self):
        cfg = parse_config_text('[camera]\nmode: crowsnest\n')
        self.assertEqual(cfg.camera.stream_url, 'http://127.0.0.1:8080/?action=stream')
        self.assertEqual(cfg.camera.snapshot_url, 'http://127.0.0.1:8080/?action=snapshot')

    def test_rtsp_and_mjpeg_require_stream_url(self):
        for mode in ('rtsp', 'mjpeg'):
            with self.assertRaises(KlipperConfigError):
                parse_config_text(f'[camera]\nmode: {mode}\n')

    def test_validation_errors(self):
        bad_configs = [
            '[camera]\nmode: bogus\n',
            '[camera]\nresolution: invalid\n',
            '[camera]\nrotation: 45\n',
            '[camera]\nmux_port: 8888\nmux_patched_port: 8888\n',
            '[http]\nport: 99999\n',
            '[rtsp]\nenabled: true\nha_enabled: true\nport: 8554\nha_port: 8554\n',
            '[rtsp]\npath: relative/path\n',
            '[prusa_connect]\nsnapshot_interval: 5\n',
            '[mqtt]\nuri: mqtt://user:pass@broker:1883\n',
            '[timelapse]\ntrigger: unknown\n',
        ]
        for snippet in bad_configs:
            with self.subTest(snippet=snippet):
                with self.assertRaises(KlipperConfigError):
                    parse_config_text(snippet)


if __name__ == '__main__':
    unittest.main()
