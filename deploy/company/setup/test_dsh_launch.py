"""Regression checks for the official npm build without a custom TUI."""
import base64
from pathlib import Path
import tempfile
import unittest

from engine import UNIFIED_BASE, UNIFIED_KEY_ENV
from linux_profiles import PERSONAL_KEY, launch
from profiles import _personal_launcher


class DeepSeekHarnessLaunchTests(unittest.TestCase):
    def setUp(self):
        workdir = tempfile.TemporaryDirectory(prefix="DeepSeek $'Test ")
        self.addCleanup(workdir.cleanup)
        self.home = Path(workdir.name)
        self.root = self.home / 'profiles' / 'unified'

    def linux_args(self, base=UNIFIED_BASE, variable=UNIFIED_KEY_ENV):
        env, args = launch(self.root, 'dsh', base, ['fixture-model'], variable,
                           'local-fixture-value-12345', unified=variable == UNIFIED_KEY_ENV)
        self.assertEqual(env['DSH_HOME'], str(self.root / 'dsh'))
        return args

    def test_linux_shipped_profile_for_isolated_entrances(self):
        custom_daily_tui = self.home / '.dsh/profiles/tui/package.json'
        custom_daily_tui.parent.mkdir(parents=True)
        custom_daily_tui.write_text('{}')
        for base, variable in [
            (UNIFIED_BASE, UNIFIED_KEY_ENV),
            (UNIFIED_BASE, PERSONAL_KEY),
            ('https://aurelisapi.com/connect/tenant/v1', 'AURELIS_LINE_TENANT_DEVICE_KEY'),
        ]:
            with self.subTest(variable=variable):
                self.assertEqual(self.linux_args(base, variable),
                                 ['--profile', 'web', '--host', '127.0.0.1', '--port', '0'])

    def test_linux_preserves_existing_custom_profile(self):
        manifest = self.root / 'dsh/profiles/tui/package.json'
        manifest.parent.mkdir(parents=True)
        manifest.write_text('{"name":"custom-tui"}')
        self.assertEqual(self.linux_args(), ['--profile', 'tui'])
        self.assertEqual(manifest.read_text(), '{"name":"custom-tui"}')
        manifest.unlink()
        self.assertEqual(self.linux_args()[:2], ['--profile', 'web'])

    def test_windows_checks_only_managed_manifest_at_each_launch(self):
        for options in ({'unified': True}, {}, {'line': 'tenant'}):
            with self.subTest(options=options):
                launcher = _personal_launcher(
                    self.home, self.root, 'dsh', self.home / 'bin/dsh.cmd', {}, **options,
                )
                encoded = launcher.split(b'-EncodedCommand ', 1)[1].splitlines()[0]
                script = base64.b64decode(encoded).decode('utf-16-le')
                self.assertIn("$env:DSH_HOME = '" + str(self.root / 'dsh').replace("'", "''") + "'", script)
                self.assertIn("if (Test-Path -LiteralPath (Join-Path $env:DSH_HOME", script)
                self.assertIn(r"'profiles\tui\package.json') -PathType Leaf)", script)
                self.assertIn("@('--profile', 'tui')", script)
                self.assertIn("@('--profile', 'web', '--host', '127.0.0.1', '--port', '0')", script)
                self.assertIn(" @dshArgs\r\nexit $LASTEXITCODE", script)


if __name__ == '__main__':
    unittest.main()
