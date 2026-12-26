import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from klipper import REPO_ROOT, ensure_app_on_path
from klipper.config import PluginConfig
from klipper.daemon import (
    build_coordinator,
    build_mqtt_documents,
    main,
    safe_camera_restart,
    seed_state_from_config,
)
from klipper.state_store import HostStateStore
from klipper.supervisor import ProcessSupervisor

ensure_app_on_path()
from state import CameraState, ENUM_TO_RAW  # noqa: E402


class _FakeProc:
    def __init__(self, *args, **kwargs):
        self.pid = 9999
        self.returncode = None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = 0

    def wait(self, timeout=None):
        return 0


class TestDaemonWiring(unittest.TestCase):
    def test_seed_state_and_coordinator_mutations(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = PluginConfig()
            cfg.general.state_dir = tmp
            cfg.prusa.camera_name = 'Anet A8 Cam'
            cfg.camera.width = 1280
            cfg.camera.height = 720
            cfg.rtsp.enabled = True

            store = HostStateStore(tmp)
            state = CameraState()
            seed_state_from_config(cfg, state, store)
            self.assertEqual(state.camera_name, 'Anet A8 Cam')
            self.assertEqual(state.resolution(), (1280, 720))

            restarts = []
            sup = ProcessSupervisor(cfg, popen=lambda *a, **kw: (restarts.append(a) or _FakeProc()))
            sup.start_source(1280, 720, 0)
            coord = build_coordinator(cfg, state, store, sup, [None])

            # Quality change restarts source and persists to host state.json.
            res = coord.set_quality(ENUM_TO_RAW[3], persist=True)
            self.assertTrue(res.ok)
            self.assertEqual(state.resolution(), (1920, 1080))
            self.assertEqual(store.load()['quality_tier'], 3)

            # Rotation change restarts source and persists.
            res_rot = coord.set_rotation(180)
            self.assertTrue(res_rot.ok)
            self.assertEqual(state.rotation, 180)
            self.assertEqual(store.load()['rotation'], 180)

            # RTSP toggle uses supervisor (no sudo/systemctl) and persists in state_dir.
            res_rtsp = coord.set_rtsp_mode(2)
            self.assertTrue(res_rtsp.ok)
            self.assertTrue(sup.is_rtsp_running())
            self.assertTrue(os.path.exists(os.path.join(tmp, 'rtsp.mode')))

            # Safe reboot restarts only the camera pipeline, never the host OS.
            before = len(restarts)
            self.assertTrue(safe_camera_restart(sup, state))
            self.assertGreater(len(restarts), before)

            sup.stop_all()

    def test_build_mqtt_documents_shape(self):
        cfg = PluginConfig()
        cfg.mqtt.enabled = True
        cfg.mqtt.uri = 'mqtt://127.0.0.1:1883'
        cfg.mqtt.username = 'klipper'
        cfg.mqtt.password = 'secret'
        dev, sec = build_mqtt_documents(cfg)
        self.assertTrue(dev['mqtt']['enabled'])
        self.assertEqual(sec['mqtt']['username'], 'klipper')
        self.assertEqual(sec['mqtt']['password'], 'secret')

    def test_cli_check_config_flag(self):
        template = os.path.join(REPO_ROOT, 'klipper', 'templates', 'pibuddycam.conf')
        out = io.StringIO()
        with redirect_stdout(out):
            rc = main(['-c', template, '--check-config'])
        self.assertEqual(rc, 0)
        self.assertIn('OK:', out.getvalue())

        with tempfile.NamedTemporaryFile('w', suffix='.conf', delete=False) as bad:
            bad.write('[camera]\nmode: nonexistent\n')
            bad_path = bad.name
        try:
            err = io.StringIO()
            with redirect_stderr(err):
                rc = main(['-c', bad_path, '--check-config'])
            self.assertEqual(rc, 2)
            self.assertIn('configuration error', err.getvalue())
        finally:
            os.unlink(bad_path)


if __name__ == '__main__':
    unittest.main()
