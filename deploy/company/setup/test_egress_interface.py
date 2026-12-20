import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import egress_interface as ei


SERVER = '8.8.4.4'


class LinuxUplinkTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(ei, '_SYS_NET', self.root))
        self.enterContext(patch.object(ei.sys, 'platform', 'linux'))
        self.tunnel = self.root / 'Mihomo'
        self.tunnel.mkdir()
        (self.tunnel / 'tun_flags').write_text('0x1001')
        for name in ('eth0', 'wlan0'):
            self.add_physical(name)

    def add_physical(self, name, *, state='up', carrier='1'):
        directory = self.root / name
        directory.mkdir()
        (directory / 'device').mkdir()
        (directory / 'type').write_text('1')
        (directory / 'operstate').write_text(state)
        (directory / 'carrier').write_text(carrier)

    def detect(self, defaults, target='Mihomo'):
        with patch.object(ei, '_json_run', side_effect=[[{'dev': target}], defaults]) as run:
            selected = ei.detect_uplink(SERVER, os_name='posix')
            self.assertEqual(run.call_args_list[0].args[0][-1], SERVER)
            return selected

    @staticmethod
    def route(name, metric):
        return {'dev': name, 'metric': metric, 'gateway': '192.168.0.1'}

    def test_physical_uplink_metric(self):
        self.assertEqual(self.detect([self.route('eth0', 100), self.route('wlan0', 600)]), 'eth0')

    def test_tied_interfaces_ambiguous_same_interface_ok(self):
        self.assertIsNone(self.detect([self.route('eth0', 100), self.route('wlan0', 100)]))
        self.assertEqual(self.detect([self.route('eth0', 100)] * 2), 'eth0')

    def test_unknown_tunnel_and_direct_path(self):
        for name in ('tun0', 'wg0', 'tailscale0', 'eth0', '../Mihomo'):
            self.assertIsNone(self.detect([self.route('eth0', 100)], target=name))
        (self.tunnel / 'tun_flags').unlink()
        self.assertIsNone(self.detect([self.route('eth0', 100)]))

    def test_disconnected_virtual_and_failed_routes(self):
        self.add_physical('eth1', state='down', carrier='0')
        self.assertEqual(self.detect([
            self.route('eth1', 0), self.route('docker0', 1),
            self.route('Mihomo', 2), self.route('../eth0', 3),
            dict(self.route('eth0', 100), flags=['linkdown']), self.route('wlan0', 600),
        ]), 'wlan0')

    def test_invalid_addresses_and_os_errors(self):
        with patch.object(ei, '_json_run') as run:
            for server in ('127.0.0.1', '10.0.0.1', '224.0.0.1', '2001:db8::1', 'example.com',
                           '8.8.4.4;echo x', '198.18.0.1', None):
                self.assertIsNone(ei.detect_uplink(server))
            run.assert_not_called()
        for failure in (OSError(), subprocess.TimeoutExpired('ip', 8), json.JSONDecodeError('bad', 'x', 0)):
            with patch.object(ei, '_json_run', side_effect=failure):
                self.assertIsNone(ei.detect_uplink(SERVER, os_name='posix'))


class WindowsUplinkTests(unittest.TestCase):
    def setUp(self):
        self.data = {
            'target': [{'InterfaceIndex': 5, 'InterfaceAlias': 'Mihomo'}],
            'adapters': [
                {'ifIndex': 5, 'Name': 'Mihomo', 'HardwareInterface': False, 'Status': 'Up'},
                {'ifIndex': 6, 'Name': '以太网', 'HardwareInterface': True, 'Status': 'Up'},
                {'ifIndex': 7, 'Name': '无线网络', 'HardwareInterface': True, 'Status': 'Up'},
                {'ifIndex': 8, 'Name': 'Virtual LAN', 'HardwareInterface': False, 'Status': 'Up'},
            ],
            'interfaces': [{'InterfaceIndex': idx, 'ConnectionState': 'Connected', 'InterfaceMetric': metric}
                           for idx, metric in ((5, 1), (6, 10), (7, 20), (8, 0))],
            'defaults': [{'InterfaceIndex': idx, 'NextHop': '192.168.0.1', 'RouteMetric': metric}
                         for idx, metric in ((5, 0), (6, 25), (7, 20), (8, 0))],
        }

    def detect(self):
        with patch.object(ei, '_powershell_path', return_value='C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe'):
            with patch.object(ei, '_json_run', return_value=self.data) as run:
                result = ei.detect_uplink(SERVER, os_name='nt')
                self.assertIn(SERVER, run.call_args.args[0][-1])
                self.assertIn('-NonInteractive', run.call_args.args[0])
                self.assertTrue(run.call_args.kwargs['windows'])
                return result

    def test_unicode_and_combined_metric(self):
        self.assertEqual(self.detect(), '以太网')
        self.data['defaults'][2]['RouteMetric'] = 10
        self.assertEqual(self.detect(), '无线网络')

    def test_ties_vpn_and_physical_target(self):
        self.data['defaults'][2]['RouteMetric'] = 15
        self.assertIsNone(self.detect())
        self.data['defaults'][2]['RouteMetric'] = 20
        self.data['adapters'][0]['Name'] = 'WireGuard Tunnel'
        self.assertIsNone(self.detect())
        self.data['adapters'][0]['Name'] = 'Meta'
        self.data['adapters'][0]['HardwareInterface'] = True
        self.assertIsNone(self.detect())

    def test_disconnected_and_virtual_not_chosen(self):
        self.data['adapters'][1]['Status'] = 'Disconnected'
        self.data['interfaces'][2]['ConnectionState'] = 'Disconnected'
        self.assertIsNone(self.detect())


if __name__ == '__main__':
    unittest.main()
