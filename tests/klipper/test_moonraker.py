import json
import unittest

from klipper.moonraker import (
    MoonrakerProtocol,
    REMOTE_METHODS,
    build_identify_request,
    build_register_remote_method_request,
    build_subscribe_request,
    websocket_url,
)


class TestMoonrakerBridge(unittest.TestCase):
    def test_websocket_url_conversion(self):
        self.assertEqual(websocket_url('http://127.0.0.1:7125'), 'ws://127.0.0.1:7125/websocket')
        self.assertEqual(websocket_url('https://printer.local/'), 'wss://printer.local/websocket')
        self.assertEqual(websocket_url('http://127.0.0.1:7125/websocket'), 'ws://127.0.0.1:7125/websocket')

    def test_rpc_request_builders(self):
        ident = build_identify_request(1)
        self.assertEqual(ident['method'], 'server.connection.identify')
        self.assertEqual(ident['params']['type'], 'agent')

        sub = build_subscribe_request(2)
        self.assertEqual(sub['method'], 'printer.objects.subscribe')
        self.assertIn('print_stats', sub['params']['objects'])

        reg = build_register_remote_method_request('pibuddycam_take_frame', 10)
        self.assertEqual(reg['method'], 'connection.register_remote_method')
        self.assertEqual(reg['params']['method_name'], 'pibuddycam_take_frame')

    def test_print_state_transitions_and_remote_methods(self):
        proto = MoonrakerProtocol()

        # Initial subscribe response shows standby -> no transition yet.
        initial = json.dumps({
            'jsonrpc': '2.0',
            'id': 2,
            'result': {'status': {'print_stats': {'state': 'standby', 'filename': ''}}},
        })
        self.assertEqual(proto.process_message(initial), [])
        self.assertEqual(proto.print_state, 'standby')

        # Print starts -> emits print_started once.
        start_msg = json.dumps({
            'jsonrpc': '2.0',
            'method': 'notify_status_update',
            'params': [{'print_stats': {'state': 'printing', 'filename': 'benchy.gcode'}}, 100.0],
        })
        self.assertEqual(
            proto.process_message(start_msg),
            [{'action': 'print_started', 'filename': 'benchy.gcode'}],
        )

        # Duplicate printing update -> no duplicate start.
        self.assertEqual(proto.process_message(start_msg), [])

        # Klipper macro triggers remote method.
        for method in REMOTE_METHODS:
            rpc = json.dumps({'jsonrpc': '2.0', 'method': method, 'params': {'layer': 5}})
            self.assertEqual(
                proto.process_message(rpc),
                [{'action': 'remote_method', 'method': method, 'params': {'layer': 5}}],
            )

        # Print completes -> emits print_ended.
        end_msg = json.dumps({
            'jsonrpc': '2.0',
            'method': 'notify_status_update',
            'params': [{'print_stats': {'state': 'complete'}}, 250.0],
        })
        self.assertEqual(
            proto.process_message(end_msg),
            [{'action': 'print_ended', 'state': 'complete', 'filename': 'benchy.gcode'}],
        )


if __name__ == '__main__':
    unittest.main()
