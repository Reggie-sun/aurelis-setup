import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import build
from engine import SetupError, specification, variable
from windows_claude import GPTFleet
import windows_desktop as wd


class WindowsDirectClaudeTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.home = Path(tmp)
        self.desktop = self.home / 'Desktop'
        self.desktop.mkdir()
        self.archive = self.home / 'setup.pyz'
        self.archive.write_bytes(b'archive')
        self.line = 'test-line'
        self.base = 'https://aurelisapi.com/connect/test-line/v1'
        self.key = 'ar-line-test-line-' + 'a' * 32
        self.key_env = variable(self.line)
        self.values = {}
        self.rows = [{'id': 'claude-aurelis-sonnet-a62'}, {'id': 'claude-aurelis-sonnet-q4m'}]
        self.enterContext(patch.dict(os.environ, {'USERPROFILE': str(self.home),
                                                 'LOCALAPPDATA': str(self.home / 'AppData/Local'),
                                                 'APPDATA': str(self.home / 'AppData/Roaming')}, clear=True))
        self.enterContext(patch('sys.argv', [str(self.archive)]))
        self.enterContext(patch('genai.desktop', return_value=self.desktop))
        self.enterContext(patch('fleet.shortcut', return_value=b'clean-link'))
        self.enterContext(patch('windows_desktop.desktop_shortcut', return_value=b'claude-link'))
        self.enterContext(patch('windows_desktop.claude_desktop_executable', return_value=self.archive))
        self.enterContext(patch('windows_desktop.codex_desktop_executable', return_value=None))
        self.enterContext(patch('windows_claude.claude_code_executable', return_value=None))
        self.enterContext(patch('genai._installed', return_value=None))
        self.prepare = self.enterContext(patch('windows_claude.prepare', side_effect=self.fetch))
        self.app = GPTFleet(self.home, self.home / '.codex', self.home / 'Setup', self.line,
                            route=self.line, models=(), isolated=True, read_key=self.values.get,
                            write_key=lambda name, value, expected=None: self.values.update({name: value}))

    def fetch(self, line, route, credential, on_models, on_messages, on_responses=None):
        self.assertEqual(credential(self.key_env), self.key)
        on_models(self.rows + [{'id': 'gpt-6.3-astra'}])
        on_messages(self.rows)
        ids = ['gpt-6.3-astra']
        if on_responses is not None:
            on_responses(ids)
        return specification(line, self.base, ids), ids

    def run_setup(self):
        return self.app.run(route=self.line, merge=build.merge_source(), codex_found=False,
                            supplied=self.key, selected_clients={'claude-desktop'})

    def test_codex_desktop_image_authorization_and_revocation(self):
        self.rows.append({'id': 'gpt-image-2', 'supported_endpoint_types': ['image-generation']})
        with patch('windows_desktop.codex_desktop_executable', return_value=self.archive):
            for allowed in (True, True, False):
                if not allowed:
                    self.rows.pop()
                ready, skipped = self.app.run(route=self.line, merge=build.merge_source(),
                    codex_found=True, supplied=self.key, selected_clients={'codex-desktop'})
                self.assertIn(wd.CODEX_DESKTOP_LABEL, ready)
                self.assertFalse(skipped)
                config = (self.app.codex / 'config.toml').read_text(encoding='utf-8')
                self.assertEqual(config.count('[mcp_servers.aurelis_image]'), int(allowed))
                self.assertNotIn(self.key, config)
                self.assertFalse((self.home / '.codex/config.toml').exists())

    def test_direct_install_launch_and_withdrawal(self):
        ready, skipped = self.run_setup()
        self.assertIn(wd.CLAUDE_DESKTOP_LABEL, ready)
        self.assertFalse(skipped)
        self.assertTrue(self.app.claude_desktop_link.is_file())
        self.assertFalse(wd.claude_desktop_config_path(self.home).exists())
        cfg = wd.claude_desktop_isolated_config_path(self.app.profiles)
        doc = json.loads(cfg.read_text(encoding='utf-8'))
        self.assertEqual(doc['inferenceGatewayBaseUrl'], self.base.removesuffix('/v1'))
        self.assertEqual({r['name'] for r in doc['inferenceModels']}, {r['id'] for r in self.rows})
        helper = wd.claude_desktop_helper(self.app.profiles).read_text(encoding='utf-8')
        self.assertIn('$env:' + self.key_env, helper)
        self.assertNotIn(self.key, helper)
        with patch('windows_desktop.Popen') as popen, patch('windows_desktop.coexist.check_claude_policy') as policy:
            self.app.open_desktop(wd.CLAUDE_DESKTOP_CLIENT)
            self.assertEqual(popen.call_args.kwargs['env'][self.key_env], self.key)
            self.assertEqual(popen.call_args.kwargs['env']['LOCALAPPDATA'],
                             str(self.app.profiles / 'claude-desktop/AppData/Local'))

            policy.side_effect = SetupError('CLAUDE_MANAGED')
            with self.assertRaises(SetupError) as exc:
                self.app.open_desktop(wd.CLAUDE_DESKTOP_CLIENT)
            self.assertEqual(exc.exception.code, 'CLAUDE_MANAGED')
            policy.side_effect = None

            self.values[self.key_env] = self.key + 'x'
            with self.assertRaises(SetupError) as exc:
                self.app.open_desktop(wd.CLAUDE_DESKTOP_CLIENT)
            self.assertEqual(exc.exception.code, 'AUTH_REQUIRED')
            self.values[self.key_env] = self.key

            meta = wd.claude_desktop_isolated_meta_path(self.app.profiles)
            old_meta = meta.read_bytes()
            meta.write_text('{"appliedId":"different"}')
            with self.assertRaises(SetupError):
                self.app.open_desktop(wd.CLAUDE_DESKTOP_CLIENT)
            meta.write_bytes(old_meta)

            self.rows = []
            ready, _ = self.run_setup()
            self.assertIn(wd.CLAUDE_DESKTOP_PAUSED, ready)
            with self.assertRaises(SetupError) as exc:
                self.app.open_desktop(wd.CLAUDE_DESKTOP_CLIENT)
            self.assertEqual(exc.exception.code, 'AUTH_DENIED')
            popen.assert_called_once()

    def test_empty_messages_never_installs_default_list(self):
        self.rows = []
        with self.assertRaises(SetupError):
            self.run_setup()
        self.assertFalse(wd.claude_desktop_marker(self.app.profiles).exists())
        self.assertFalse(wd.claude_desktop_isolated_config_path(self.app.profiles).exists())


if __name__ == '__main__':
    unittest.main()
