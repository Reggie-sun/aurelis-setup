import sys
import unittest
from unittest.mock import patch

import unified_access


class DirectEntryTests(unittest.TestCase):
    def test_background_worker_runs_for_managed_launches_only(self):
        for windows, args, expected in (
                (False, [], True), (True, [], True),
                (True, ['--codex-desktop'], True), (False, ['--launch', 'chatgpt'], True),
                (True, ['--cli', 'egress'], False), (False, ['--cli', 'configure'], True),
                (True, ['--cleanup'], False), (False, ['--egress-ensure', 'x'], False),
                (True, ['--self-test'], False), (False, ['--launch', 'pi'], True)):
            with self.subTest(windows=windows, args=args), patch.object(sys, 'argv', ['setup.pyz', *args]), \
                    patch('assistant_update.start_background_check') as check, \
                    patch.object(unified_access, 'sources', return_value={}), \
                    patch.object(unified_access, 'resolve', return_value=None):
                unified_access.run('', windows=windows)
                self.assertEqual(check.call_count, int(expected))

    @unittest.skipIf(sys.platform == 'win32', 'Linux GIO launcher')
    def test_menu_buttons_dispatch_the_verified_bound_launcher(self):
        import json
        from pathlib import Path
        import tempfile
        import linux_setup
        import engine
        from configure import _digest
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            app = linux_setup.LinuxFleet(home, engine.UNIFIED_LINE, None, unified=True)
            app.archive.parent.mkdir(parents=True)
            app.archive.write_bytes(b'installed')
            app.manifest.write_text(json.dumps({'line': app.line, 'files': {
                str(app.archive): {'after_hash': _digest(b'installed')}}}))
            with patch.object(Path, 'home', return_value=home), \
                    patch.object(sys, 'argv', ['/usr/share/aurelis-setup/setup.pyz']):
                for name in ('pi', 'opencode', 'codex', 'chatgpt', 'pi-desktop', 'gemini', 'dsh'):
                    with self.subTest(name=name):
                        sys.argv[:] = ['/usr/share/aurelis-setup/setup.pyz']
                        archive = app.menu_launcher(name)
                        self.assertEqual(archive, app.archive)
                        sys.argv[:] = [str(archive), '--launch', name]
                        self.assertEqual(unified_access.resolve({app.line: (None, {})}, False), (app.line, None))
                for data in (b'changed', None):
                    if data:
                        app.archive.write_bytes(data)
                    else:
                        app.archive.unlink()
                    for name in ('pi', 'opencode', 'codex', 'chatgpt'):
                        with self.subTest(name=name, data=data), self.assertRaises(engine.SetupError):
                            app.menu_launcher(name)
