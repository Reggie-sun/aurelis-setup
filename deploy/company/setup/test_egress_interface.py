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

    def test_win32_fast_path_and_fallback(self):
        import struct

        class _FakeIpHlpApi:
            def __init__(self, best_idx, rows, infos, *, best_rc=0, table_rc=0):
                self.best_idx = best_idx
                self.rows = rows
                self.infos = infos
                self.best_rc = best_rc
                self.table_rc = table_rc

                class _EntryFn:
                    argtypes = None
                    restype = None

                    def __call__(_self, raw_buf):
                        return self._get_if_entry2(raw_buf)

                self.GetIfEntry2 = _EntryFn()

            def GetBestInterface(self, _ip, out_ptr):
                if self.best_rc != 0:
                    return self.best_rc
                out_ptr._obj.value = self.best_idx
                return 0

            def _get_if_entry2(self, raw_buf):
                idx = struct.unpack_from('<I', bytes(raw_buf), 8)[0]
                info = self.infos.get(idx)
                if info is None:
                    return 1168
                alias_bytes = info['alias'].encode('utf-16-le')[:512]
                out = bytearray(1600)
                struct.pack_into('<I', out, 8, idx)
                out[28:28 + len(alias_bytes)] = alias_bytes
                flags = (0x01 if info.get('hw') else 0) | (0x10 if info.get('not_connected') else 0)
                out[1152] = flags
                struct.pack_into('<I', out, 1156, info.get('oper', 1))
                for i, b in enumerate(out):
                    raw_buf[i] = b
                return 0

            def GetIpForwardTable(self, buf, size_ptr, _order):
                if self.table_rc != 0:
                    return self.table_rc
                total = 4 + len(self.rows) * 56
                if buf is None:
                    size_ptr._obj.value = total
                    return 122
                payload = bytearray(total)
                struct.pack_into('<I', payload, 0, len(self.rows))
                for i, (dest, mask, nh, idx, metric) in enumerate(self.rows):
                    struct.pack_into('<I', payload, 4 + i * 56 + 0, dest)
                    struct.pack_into('<I', payload, 4 + i * 56 + 4, mask)
                    struct.pack_into('<I', payload, 4 + i * 56 + 12, nh)
                    struct.pack_into('<I', payload, 4 + i * 56 + 16, idx)
                    struct.pack_into('<I', payload, 4 + i * 56 + 36, metric)
                buf.raw = bytes(payload)
                return 0

        infos = {
            44: {'alias': 'Meta', 'hw': False, 'oper': 1, 'not_connected': False},
            15: {'alias': 'WLAN', 'hw': True, 'oper': 1, 'not_connected': False},
            11: {'alias': '以太网', 'hw': True, 'oper': 1, 'not_connected': False},
            49: {'alias': 'Tailscale', 'hw': False, 'oper': 1, 'not_connected': False},
        }
        rows_single = [
            (0, 0, 0x0103A8C0, 15, 35),
            (0, 0, 0x020012C6, 44, 0),
            (0, 0, 0x0100000A, 49, 5),
        ]
        with patch.object(ei.ctypes, 'WinDLL', return_value=_FakeIpHlpApi(44, rows_single, infos), create=True):
            self.assertEqual(ei._windows_uplink_win32(SERVER), (True, 'WLAN'))

        # Non-TUN best interface immediately returns (True, None) without fallback
        with patch.object(ei.ctypes, 'WinDLL', return_value=_FakeIpHlpApi(15, rows_single, infos), create=True):
            self.assertEqual(ei._windows_uplink_win32(SERVER), (True, None))

        # Tied physical default routes return (True, None)
        rows_tie = [
            (0, 0, 0x0103A8C0, 15, 35),
            (0, 0, 0x0101A8C0, 11, 35),
        ]
        with patch.object(ei.ctypes, 'WinDLL', return_value=_FakeIpHlpApi(44, rows_tie, infos), create=True):
            self.assertEqual(ei._windows_uplink_win32(SERVER), (True, None))

        # Win32 failure transparently falls back to PowerShell in _windows_uplink
        with patch.object(ei.os, 'name', 'nt'), \
             patch.object(ei, '_windows_uplink_win32', return_value=(False, None)) as w32, \
             patch.object(ei, '_powershell_path', return_value='C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe'), \
             patch.object(ei, '_default_json_run', return_value=self.data):
            with patch.object(ei, '_json_run', ei._default_json_run):
                self.assertEqual(ei._windows_uplink(SERVER), '以太网')
                w32.assert_called_once_with(SERVER)


if __name__ == '__main__':
    unittest.main()
