import unittest

from klipper.config import PluginConfig
from klipper.supervisor import ProcessSupervisor


class _FakeProc:
    _next_pid = 1000

    def __init__(self, cmd, env=None, **kwargs):
        _FakeProc._next_pid += 1
        self.pid = _FakeProc._next_pid
        self.cmd = cmd
        self.env = env or {}
        self.kwargs = kwargs
        self.returncode = None
        self.terminated = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.terminated = True
        self.returncode = -9

    def wait(self, timeout=None):
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


class TestProcessSupervisor(unittest.TestCase):
    def setUp(self):
        self.spawned = []
        self.now = 100.0

        def fake_popen(cmd, **kwargs):
            proc = _FakeProc(cmd, **kwargs)
            self.spawned.append(proc)
            return proc

        self.cfg = PluginConfig()
        self.cfg.camera.mux_port = 9888
        self.cfg.camera.mux_patched_port = 9889
        self.sup = ProcessSupervisor(self.cfg, popen=fake_popen, clock=lambda: self.now)

    def test_source_and_rtsp_lifecycle(self):
        self.assertTrue(self.sup.start_source(1280, 720, 0))
        self.assertTrue(self.sup.is_source_running())
        self.assertFalse(self.sup.is_rtsp_running())

        src_proc = self.spawned[-1]
        self.assertEqual(src_proc.env['PIBUDDYCAM_MUX_PORT'], '9888')
        self.assertEqual(src_proc.env['PIBUDDYCAM_MUX_PATCHED_PORT'], '9889')
        self.assertEqual(src_proc.env['CAM_WIDTH'], '1280')
        self.assertEqual(src_proc.env['CAM_HEIGHT'], '720')

        # Restarting source when RTSP is disabled must NOT start RTSP.
        self.assertTrue(self.sup.restart_source(640, 480, 0))
        self.assertEqual(len(self.spawned), 2)
        self.assertFalse(self.sup.is_rtsp_running())

        # Start RTSP, then restart source -> both source and RTSP refresh.
        self.assertTrue(self.sup.start_rtsp())
        self.assertTrue(self.sup.is_rtsp_running())
        rtsp_before = len(self.spawned)
        self.assertTrue(self.sup.restart_source(1920, 1080, 0))
        self.assertEqual(len(self.spawned), rtsp_before + 2)
        self.assertTrue(self.sup.is_rtsp_running())

        self.sup.stop_rtsp()
        self.assertFalse(self.sup.is_rtsp_running())

        self.sup.stop_all()
        self.assertFalse(self.sup.is_source_running())

    def test_watchdog_restarts_crashed_child_with_backoff(self):
        self.sup.start_source(1280, 720, 0)
        first = self.spawned[-1]
        first.returncode = 1  # Simulate unexpected crash

        # First check notices crash and schedules restart after 1s backoff.
        self.assertEqual(self.sup.check_once(), [])
        self.now += 0.5
        self.assertEqual(self.sup.check_once(), [])
        self.now += 1.0
        self.assertEqual(self.sup.check_once(), ['source'])
        self.assertTrue(self.sup.is_source_running())
        self.assertEqual(self.sup.status()['source']['restarts'], 1)


if __name__ == '__main__':
    unittest.main()
