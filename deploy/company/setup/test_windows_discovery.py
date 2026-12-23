"""One inaccessible Windows link must not break other applications."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import windows_apps as apps


class DiscoveryTest(unittest.TestCase):
    def test_untrusted_link_then_valid_shim(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blocked = root / 'WinGet' / 'Links'
            valid = root / 'npm'
            valid.mkdir()
            shim = valid / 'codex.cmd'
            shim.touch()
            is_file = Path.is_file

            def probe(path):
                if path == blocked / 'codex.exe':
                    error = OSError('untrusted mount')
                    error.winerror = 448
                    raise error
                return is_file(path)

            with patch.object(apps, '_directories', return_value=[blocked, valid]), \
                    patch.object(Path, 'is_file', probe):
                self.assertEqual(apps.command_path('codex', root), shim)
                shim.unlink()
                self.assertIsNone(apps.command_path('codex', root))
                self.assertIsNone(apps.command_path('../codex', root))

    def test_inaccessible_claude_does_not_abort_detection(self):
        with patch.object(Path, 'is_file', side_effect=PermissionError):
            self.assertFalse(apps.is_installed('claude-gpt', Path.home()))

    def test_unrelated_io_fault_is_not_reported_as_absent(self):
        with patch.object(Path, 'is_file', side_effect=OSError('disk I/O error')):
            with self.assertRaisesRegex(OSError, 'disk I/O'):
                apps.command_path('codex', Path.home())
