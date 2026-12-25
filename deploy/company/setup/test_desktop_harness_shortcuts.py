"""Unit tests for managed Desktop Harness shortcuts on Windows, Linux, and macOS."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import plistlib
import sys
import tempfile
import unittest
from unittest.mock import patch

import fleet as fl
import linux_setup as ls


class DesktopHarnessShortcutsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / 'home'
        self.home.mkdir()
        self.desktop = self.home / 'Desktop'
        self.desktop.mkdir()
        self.state = self.home / 'state' / 'unified'
        self.state.mkdir(parents=True)

    def test_windows_mirror_non_clobber_retire_and_cleanup(self):
        group = self.home / 'Programs' / 'AURELIS'
        group.mkdir(parents=True)
        codex_lnk = group / 'Codex App · AURELIS.lnk'
        pi_cmd = group / 'Pi CLI · AURELIS.cmd'
        cleanup_lnk = group / 'AURELIS 一键清理.lnk'
        user_lnk = self.desktop / 'Pi CLI · AURELIS.cmd'
        user_lnk.write_bytes(b'user-owned')

        f = fl.Fleet(self.home, self.home / '.codex', self.state.parent, 'unified', unified=True)
        f.windows_mode = True
        with patch('genai.program_group', return_value=group), patch('genai.desktop', return_value=self.desktop):
            f._sync_desktop_harness_shortcuts({
                codex_lnk: b'codex-bytes',
                pi_cmd: b'pi-bytes',
                cleanup_lnk: b'cleanup-bytes',
            })
            # Adapted Harness mirrored, cleanup excluded, user-owned file preserved!
            self.assertEqual((self.desktop / codex_lnk.name).read_bytes(), b'codex-bytes')
            self.assertEqual(user_lnk.read_bytes(), b'user-owned')
            self.assertFalse((self.desktop / cleanup_lnk.name).exists())
            self.assertTrue(f._desktop_shortcuts_file.is_file())

            # Retire Codex -> removed cleanly while preserving user_lnk
            f._sync_desktop_harness_shortcuts({cleanup_lnk: b'cleanup-bytes'})
            self.assertFalse((self.desktop / codex_lnk.name).exists())
            self.assertEqual(user_lnk.read_bytes(), b'user-owned')
            self.assertFalse(f._desktop_shortcuts_file.exists())

            # Re-add and verify _cleanup_desktop_harness_shortcuts removes all
            f._sync_desktop_harness_shortcuts({codex_lnk: b'codex-v2'})
            self.assertTrue((self.desktop / codex_lnk.name).is_file())
            f._cleanup_desktop_harness_shortcuts()
            self.assertFalse((self.desktop / codex_lnk.name).exists())
            self.assertFalse(f._desktop_shortcuts_file.exists())

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux chmod/guard semantics')
    def test_linux_desktop_entries_trusted_non_clobber_and_cleanup(self):
        with patch.object(ls.sys, 'platform', 'linux'), \
                patch.object(ls, 'desktop', return_value=self.desktop), \
                patch.object(ls.shutil, 'which', return_value='/usr/bin/gio'), \
                patch.object(ls.subprocess, 'run') as run_mock:
            app = ls.LinuxFleet(self.home, 'unified', None, unified=True)
            app.archive.parent.mkdir(parents=True, exist_ok=True)
            app.archive.write_bytes(b'pyz')
            unmanaged = self.desktop / 'Pi CLI · AURELIS.desktop'
            unmanaged.write_bytes(b'custom-entry')

            app._sync_desktop_harness_shortcuts({'codex': {'executable': '/bin/true'}, 'pi': {'executable': '/bin/true'}})
            codex_file = self.desktop / 'Codex CLI · AURELIS.desktop'
            self.assertTrue(codex_file.is_file())
            self.assertEqual(codex_file.stat().st_mode & 0o777, 0o700)
            self.assertIn(b'--launch codex', codex_file.read_bytes())
            self.assertEqual(unmanaged.read_bytes(), b'custom-entry')
            self.assertTrue(any('metadata::trusted' in c.args[0] for c in run_mock.call_args_list))

            app._cleanup_desktop_harness_shortcuts()
            self.assertFalse(codex_file.exists())
            self.assertEqual(unmanaged.read_bytes(), b'custom-entry')
            self.assertFalse(app._desktop_shortcuts_file.exists())

    def test_macos_app_bundles_non_clobber_retire_and_cleanup(self):
        with patch.object(ls.sys, 'platform', 'darwin'), \
                patch.object(ls, 'desktop', return_value=self.desktop):
            app = ls.LinuxFleet(self.home, 'unified', None, unified=True)
            app.archive.parent.mkdir(parents=True, exist_ok=True)
            app.archive.write_bytes(b'pyz')
            unmanaged_app = self.desktop / 'Pi CLI · AURELIS.app'
            unmanaged_app.mkdir()
            (unmanaged_app / 'marker.txt').write_text('keep')

            app._sync_desktop_harness_shortcuts({'codex': {'executable': '/bin/true'}, 'pi': {'executable': '/bin/true'}})
            bundle = self.desktop / 'Codex CLI · AURELIS.app'
            self.assertTrue(bundle.is_dir())
            plist = plistlib.loads((bundle / 'Contents/Info.plist').read_bytes())
            self.assertEqual(plist['CFBundleDisplayName'], 'Codex CLI · AURELIS')
            run_cmd = (bundle / 'Contents/Resources/run.command').read_text(encoding='utf-8')
            self.assertIn('PYTHONDONTWRITEBYTECODE', run_cmd)
            self.assertIn('-B', run_cmd)
            self.assertIn('--launch codex', run_cmd)
            self.assertTrue((unmanaged_app / 'marker.txt').is_file())

            # Tracked SHA matches launcher bytes
            recorded = json.loads(app._desktop_shortcuts_file.read_text(encoding='utf-8'))
            expected_sha = hashlib.sha256((bundle / 'Contents/MacOS/launcher').read_bytes()).hexdigest()
            self.assertEqual(recorded[str(bundle)], expected_sha)

            app._cleanup_desktop_harness_shortcuts()
            self.assertFalse(bundle.exists())
            self.assertTrue((unmanaged_app / 'marker.txt').is_file())
            self.assertFalse(app._desktop_shortcuts_file.exists())


if __name__ == '__main__':
    unittest.main()
