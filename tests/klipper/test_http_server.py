import os
import tempfile
import unittest

from klipper import ensure_app_on_path
from klipper.http_server import (
    KlipperHttpController,
    MjpegBroadcaster,
    extract_jpegs,
    format_mjpeg_part,
    list_video_metadata,
    safe_video_path,
)

ensure_app_on_path()
from onvif_facade import OnvifContext  # noqa: E402
from settings_coordinator import SettingsCoordinator  # noqa: E402
from state import CameraState  # noqa: E402


class TestHttpServerHelpers(unittest.TestCase):
    def test_extract_jpegs_handles_partial_and_multi_frames(self):
        f1 = b'\xff\xd8FRAME1\xff\xd9'
        f2 = b'\xff\xd8FRAME2\xff\xd9'
        buf = bytearray(b'garbage' + f1 + f2[:5])
        got = extract_jpegs(buf)
        self.assertEqual(got, [f1])
        buf.extend(f2[5:])
        got2 = extract_jpegs(buf)
        self.assertEqual(got2, [f2])
        self.assertEqual(len(buf), 0)

    def test_format_mjpeg_part(self):
        payload = b'\xff\xd8abc\xff\xd9'
        part = format_mjpeg_part(payload)
        self.assertTrue(part.startswith(b'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: 7\r\n\r\n'))
        self.assertTrue(part.endswith(payload + b'\r\n'))

    def test_safe_video_path_blocks_traversal_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = os.path.join(tmp, 'clip.avi')
            with open(good, 'wb') as handle:
                handle.write(b'RIFF')
            outside = os.path.join(tmp, 'other.txt')
            with open(outside, 'wb') as handle:
                handle.write(b'nope')
            link = os.path.join(tmp, 'link.avi')
            os.symlink(outside, link)

            self.assertEqual(safe_video_path(tmp, 'clip.avi'), good)
            self.assertIsNone(safe_video_path(tmp, '../clip.avi'))
            self.assertIsNone(safe_video_path(tmp, 'other.txt'))
            self.assertIsNone(safe_video_path(tmp, 'link.avi'))
            self.assertEqual(len(list_video_metadata(tmp)), 1)

    def test_controller_settings_and_onvif(self):
        state = CameraState(camera_name='Initial')
        rotations = []
        coord = SettingsCoordinator(
            state,
            persist=lambda _s: True,
            publish=state.mark_info_dirty,
            rotation_apply=lambda deg: (rotations.append(deg) or True),
        )
        ctx = OnvifContext.create(state, '192.168.1.55', 'AA:BB:CC:DD:EE:FF', '1.0.0')
        ctx.http_port = 8082
        ctx.rtsp_port = 8554

        async def _noop(*_a, **_kw):
            return {'ok': True}

        ctrl = KlipperHttpController(
            get_snapshot=_noop,
            get_status=lambda: {'ok': True},
            apply_setting=coord.apply_mutation,
            timelapse_dir='/tmp',
            on_timelapse_frame=_noop,
            on_session_start=_noop,
            on_session_stop=_noop,
            on_timelapse_build=_noop,
            broadcaster=MjpegBroadcaster(),
            onvif_context=ctx,
        )

        # Dict shorthand updates multiple allowlisted fields.
        code, resp = ctrl.handle_settings_post({'camera_name': 'Voron 2.4', 'rotation': 180})
        self.assertEqual(code, 200)
        self.assertTrue(resp['ok'])
        self.assertEqual(state.camera_name, 'Voron 2.4')
        self.assertEqual(state.rotation, 180)
        self.assertEqual(rotations, [180])

        # Invalid field is rejected cleanly with 400 and authoritative state.
        code, resp = ctrl.handle_settings_post({'field': 'rotation', 'value': 45})
        self.assertEqual(code, 400)
        self.assertFalse(resp['ok'])
        self.assertEqual(resp['state']['rotation'], 180)

        # ONVIF GetServices advertises the configured non-80 port 8082.
        soap_req = (
            b'<?xml version="1.0"?>'
            b'<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
            b'<s:Body><tds:GetServices xmlns:tds="http://www.onvif.org/ver10/device/wsdl"/>'
            b'</s:Body></s:Envelope>'
        )
        status, xml_body = ctrl.handle_onvif_post('device', soap_req)
        self.assertEqual(status, 200)
        self.assertIn(b'http://192.168.1.55:8082/onvif/media_service', xml_body)


if __name__ == '__main__':
    unittest.main()
