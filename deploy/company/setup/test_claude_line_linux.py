"""Linux device-line Claude Desktop setup, revocation and launch safeguards."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from io import StringIO
from contextlib import redirect_stdout
from unittest.mock import patch
import subprocess

import build
from fleet import _digest
import coexist
from engine import SetupError, prepare, UNIFIED_KEY_ENV
import linux_profiles
import linux_setup


KEY = 'ar-line-tenant-' + 'a' * 32
BASE = 'https://aurelisapi.com/connect/tenant/v1'
MESSAGES = [{'id': 'claude-aurelis-astra', 'display_name': 'AURELIS Astra'},
            {'id': 'claude-aurelis-sonnet-a62', 'display_name': 'AURELIS Astra 6.2'}]


@unittest.skipUnless(sys.platform == 'linux', 'Linux only')
class ClaudeLineLinuxTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        archive = self.home / 'setup.pyz'
        archive.write_bytes(b'PK-fixture')
        self.messages = MESSAGES.copy()
        display = {name: os.environ[name] for name in ('DISPLAY', 'XAUTHORITY') if name in os.environ}
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.home), **display}, clear=True))
        self.enterContext(patch('sys.argv', [str(archive)]))
        self.enterContext(patch('linux_setup.desktop', return_value=self.home / 'Desktop'))
        self.enterContext(patch('linux_setup.detect', return_value={'claude-desktop': '/bin/true'}))
        self.enterContext(patch('linux_setup.prepare', side_effect=self.prepare))
        self.policy = self.enterContext(patch.object(coexist, 'check_claude_policy', create=True))
        self.app = linux_setup.LinuxFleet(self.home, 'tenant', 'tenant')

    def prepare(self, line, route, *, credential, platform, on_messages):
        self.assertEqual(credential(None), KEY)
        self.assertEqual((line, route, platform), ('tenant', 'tenant', 'linux'))
        response = {'id': 'gpt-6.3-astra', 'owned_by': 'openai',
                    'supported_endpoint_types': ['openai', 'openai-response']}
        declared = [
            response,
            *[dict(row, provider='claude', supported_endpoint_types=['anthropic']) for row in MESSAGES],
            {'id': 'claude-aurelis-sonnet-q4m', 'supported_endpoint_types': ['anthropic']},
        ]
        rows = [response, *(dict(row, owned_by='anthropic') for row in self.messages), {'id': 'claude-aurelis-sonnet-d4p'}]
        catalog = {'id': 'tenant', 'base_url': BASE, 'device_base_url': BASE,
                   'setup': {'windows': True, 'linux': True}, 'access': True, 'egress': True,
                   'models': declared}

        def fetch(path, key=None):
            if path == '/subscription-catalogs/tenant.json':
                self.assertIsNone(key)
                return catalog
            self.assertEqual(path, '/connect/tenant/v1/models')
            self.assertEqual(key, KEY)
            return {'data': rows, 'has_more': False}

        return prepare(line, route, fetch=fetch, credential=credential, platform=platform,
                       on_messages=on_messages)

    def install(self):
        return self.app.setup(build.merge_source(), KEY)

    def test_only_claude_desktop_installed(self):
        self.assertTrue(self.app.features['claude-desktop'])
        ready, skipped = self.install()
        self.assertIn('Claude Desktop', ready)
        self.assertFalse(skipped)
        cfg, meta, helper = linux_profiles.claude_desktop_files(self.app.root)
        self.assertFalse((self.home / '.config/Claude-3p').exists())
        doc = json.loads(cfg.read_bytes())
        self.assertEqual(doc['inferenceGatewayBaseUrl'], BASE.removesuffix('/v1'))
        self.assertEqual([m['name'] for m in doc['inferenceModels']], [r['id'] for r in MESSAGES])
        self.assertEqual(json.loads(meta.read_bytes())['appliedId'], coexist.CLAUDE_DESKTOP_CONFIG_ID)
        with patch.dict(os.environ, {UNIFIED_KEY_ENV: 'sk-foreign-fake'}):
            exe, args, env = self.app.client_process('claude-desktop')
        self.assertEqual(exe, '/bin/true')
        self.assertNotIn(UNIFIED_KEY_ENV, env)
        self.assertEqual(env['XDG_CONFIG_HOME'], str(self.app.root / 'claude-desktop/config'))
        self.assertEqual(env[self.app.name], KEY)
        self.policy.assert_called_once_with('posix')
        result = subprocess.run([str(helper)], env={UNIFIED_KEY_ENV: 'sk-foreign-fake'},
                                capture_output=True, check=True)
        self.assertEqual(json.loads(result.stdout), {'token': KEY})
        self.assertTrue(self.app.secret.exists())
        self.app.run(cleanup=True)
        self.assertFalse(self.app.secret.exists())

    def test_withdrawn_messages_removes_launch_entry(self):
        self.install()
        self.messages = []
        self.install()
        self.assertNotIn('claude-desktop', self.app.clients())
        self.assertIn(b'Hidden=true', self.app.menu_path('claude-desktop').read_bytes())

    def test_policy_conflict_prevents_launch(self):
        self.install()
        self.policy.side_effect = SetupError('CLAUDE_MANAGED')
        with self.assertRaisesRegex(SetupError, 'CLAUDE_MANAGED'):
            self.app.client_process('claude-desktop')

    def test_changed_meta_blocks_only_its_client(self):
        self.install()
        _, meta, _ = linux_profiles.claude_desktop_files(self.app.root)
        meta.write_text(json.dumps({'appliedId': 'different', 'entries': []}))
        with self.assertRaisesRegex(SetupError, 'CLIENT_CONFIG_CHANGED'):
            self.app.client_process('claude-desktop')

    def test_model_config_identity_matches_roster(self):
        self.install()
        cfg, meta, helper = linux_profiles.claude_desktop_files(self.app.root)
        manifest = json.loads(self.app.manifest.read_bytes())
        files = manifest['files']
        expected = [row['id'] for row in MESSAGES]
        self.assertIsNone(self.app._changed_file('claude-desktop', files, expected))
        replacements = (
            (cfg, {'inferenceModels': [{'name': 'claude-sonnet-4-6'}]}),
            (cfg, {'inferenceCredentialHelper': str(helper.with_name('other-helper'))}),
            (meta, {'appliedId': 'foreign'}),
        )
        for path, update in replacements:
            with self.subTest(update=update):
                original = path.read_bytes()
                doc = json.loads(original)
                doc.update(update)
                raw = json.dumps(doc).encode()
                path.write_bytes(raw)
                files[str(path)]['after_hash'] = _digest(raw)
                self.assertEqual(self.app._changed_file('claude-desktop', files, expected), path)
                path.write_bytes(original)
                files[str(path)]['after_hash'] = _digest(original)

    def test_policy_keeps_profile_and_reports_unavailable(self):
        import linux_cli
        self.policy.side_effect = SetupError('CLAUDE_MANAGED')
        with redirect_stdout(StringIO()) as output:
            rc = linux_cli.configure(self.app, build.merge_source(), initial_key=KEY)
        self.assertEqual(rc, 0)
        self.assertIn('Claude Desktop 受本机系统设置限制', output.getvalue())
        self.assertNotIn('可以打开客户端使用：Claude Desktop', output.getvalue())
        self.assertIn('claude-desktop', self.app.clients())
        self.assertTrue(linux_profiles.claude_desktop_files(self.app.root)[0].exists())
        self.policy.side_effect = None
        self.assertEqual(self.app.client_process('claude-desktop')[0], '/bin/true')

    def policy_gui(self, args):
        import tkinter as tk
        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest('interactive Tk display unavailable')
        self.addCleanup(root.destroy)
        self.install()
        self.policy.side_effect = SetupError('CLAUDE_MANAGED')
        old_umask = os.umask(0o077)
        self.addCleanup(os.umask, old_umask)
        seen = []

        def inspect():
            root.update_idletasks()
            def collect(widget):
                if 'text' in widget.keys():
                    seen.append(str(widget.cget('text')))
                for child in widget.winfo_children():
                    collect(child)
            collect(root)
            for callback in root.tk.splitlist(root.tk.call('after', 'info')):
                root.after_cancel(callback)

        with patch('linux_setup.LinuxFleet', return_value=self.app), \
             patch('tkinter.Tk', return_value=root), \
             patch.object(root, 'mainloop', side_effect=inspect), \
             patch('sys.argv', ['setup.pyz', *args]):
            self.assertEqual(linux_setup.main('tenant', 'tenant', build.merge_source()), 0)
        return seen

    def test_policy_menu_omits_launch_button(self):
        seen = self.policy_gui(['--menu'])
        self.assertTrue(any('Claude Desktop 受本机系统设置限制' in item for item in seen))
        self.assertFalse(any('打开 Claude Desktop' in item for item in seen))

    def test_policy_desktop_entry_shows_clear_error(self):
        seen = self.policy_gui(['--launch', 'claude-desktop'])
        self.assertTrue(any('这台电脑的系统设置指定了另一套 Claude 模型' in item for item in seen))
        self.assertFalse(any('打开 Claude Desktop' in item for item in seen))
