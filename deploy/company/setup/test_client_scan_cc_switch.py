"""Optional Windows CC Switch discovery must not block client configuration scans."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import client_scan


class CCSwitchDiscoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.local = self.home / 'AppData/Local'
        self.blocked = self.local / 'Programs/cc-switch/cc-switch.exe'
        self.valid = self.local / 'Programs/CC Switch/CC Switch.exe'
        self.pi = self.home / '.pi/agent/settings.json'
        self.pi.parent.mkdir(parents=True)
        self.original = json.dumps({'defaultProvider': 'other-relay'})
        self.pi.write_text(self.original)

    def scan(self, failure):
        is_file = Path.is_file

        def file_probe(path):
            if path == self.blocked:
                raise failure
            return is_file(path)

        with patch.object(Path, 'is_file', file_probe):
            return client_scan.scan_existing_configs(
                self.home, self.home / '.codex', 'unified', unified=True,
                detected_groups={'pi'}, env={'LOCALAPPDATA': str(self.local)}, os_name='nt',
            )

    def assert_pi_preserved(self, scan):
        self.assertEqual(scan['recommended_mode'], 'isolated')
        self.assertEqual(scan['items']['pi']['status'], 'foreign')
        self.assertEqual(self.pi.read_text(), self.original)

    def test_winerror_448_without_fallback_is_not_installed(self):
        failure = OSError('restricted CC Switch path')
        failure.winerror = 448
        scan = self.scan(failure)
        self.assertFalse(scan['cc_switch_found'])
        self.assert_pi_preserved(scan)

    def test_winerror_448_continues_to_accessible_candidate(self):
        self.valid.parent.mkdir(parents=True)
        self.valid.write_bytes(b'fixture')
        failure = OSError('restricted CC Switch path')
        failure.winerror = 448
        scan = self.scan(failure)
        self.assertTrue(scan['cc_switch_found'])
        self.assert_pi_preserved(scan)

    def test_permission_denied_candidate_is_not_installed(self):
        scan = self.scan(PermissionError('blocked CC Switch path'))
        self.assertFalse(scan['cc_switch_found'])
        self.assert_pi_preserved(scan)

    def test_unrelated_io_failure_is_propagated(self):
        with self.assertRaisesRegex(OSError, 'disk I/O error'):
            self.scan(OSError('disk I/O error'))
        self.assertEqual(self.pi.read_text(), self.original)

    def test_linux_scan_does_not_require_windows_discovery_module(self):
        bindir = self.home / '.local/bin'
        with patch.dict(sys.modules, {'windows_apps': None}), \
                patch.object(client_scan.shutil, 'which', return_value=str(bindir / 'cc-switch')) as lookup:
            scan = client_scan.scan_existing_configs(
                self.home, self.home / '.codex', 'unified', unified=True,
                detected_groups={'pi'}, env={}, os_name='posix',
            )
        lookup.assert_called_once_with('cc-switch', path=str(bindir))
        self.assertTrue(scan['cc_switch_found'])
        self.assert_pi_preserved(scan)


if __name__ == '__main__':
    unittest.main()
