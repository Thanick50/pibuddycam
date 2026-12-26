import os
import tempfile
import types
import unittest

from klipper.state_store import HostStateStore, detect_interface, detect_network_info


class TestHostStateStore(unittest.TestCase):
    def test_save_and_load_without_mountpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = HostStateStore(os.path.join(tmp, 'nested', 'state'))
            self.assertEqual(store.load(), {})
            ok = store.save({'camera_name': 'Voron Cam', 'quality_tier': 2, 'rotation': 180})
            self.assertTrue(ok)
            loaded = store.load()
            self.assertEqual(loaded['camera_name'], 'Voron Cam')
            self.assertEqual(loaded['quality_tier'], 2)
            self.assertEqual(loaded['rotation'], 180)
            self.assertEqual(loaded['version'], 1)

    def test_corrupt_state_quarantined(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = HostStateStore(tmp)
            with open(store.state_path, 'w', encoding='utf-8') as handle:
                handle.write('{not json')
            self.assertEqual(store.load(), {})
            self.assertTrue(os.path.exists(store.state_path + '.bad'))

    def test_detect_interface_and_network_info(self):
        with tempfile.TemporaryDirectory() as sys_net:
            eth_dir = os.path.join(sys_net, 'eth0')
            os.makedirs(eth_dir)
            with open(os.path.join(eth_dir, 'address'), 'w', encoding='utf-8') as handle:
                handle.write('aa:bb:cc:dd:ee:ff\n')

            def fake_runner(cmd, **kwargs):
                if cmd[:3] == ['ip', '-4', 'route']:
                    return types.SimpleNamespace(stdout='default via 192.168.1.1 dev eth0\n', returncode=0)
                if cmd[:3] == ['ip', '-4', 'addr']:
                    return types.SimpleNamespace(
                        stdout='2: eth0\n    inet 192.168.1.50/24 brd 192.168.1.255 scope global eth0\n',
                        returncode=0,
                    )
                return types.SimpleNamespace(stdout='', returncode=0)

            self.assertEqual(detect_interface('', sys_net=sys_net, runner=fake_runner), 'eth0')
            self.assertEqual(detect_interface('wlan0', sys_net=sys_net, runner=fake_runner), 'wlan0')

            iface, mac, ip, ssid, fp = detect_network_info(
                sys_net=sys_net,
                fallback_path=os.path.join(sys_net, 'fallback'),
                runner=fake_runner,
            )
            self.assertEqual(iface, 'eth0')
            self.assertEqual(mac, 'AA:BB:CC:DD:EE:FF')
            self.assertEqual(ip, '192.168.1.50')
            self.assertEqual(ssid, '')
            self.assertEqual(len(fp), 32)


if __name__ == '__main__':
    unittest.main()
