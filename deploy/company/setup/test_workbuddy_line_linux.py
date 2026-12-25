"""Linux unified and direct-line WorkBuddy setup, launch, withdraw, and cleanup tests."""
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import build
import engine
import linux_setup

DIRECT_KEY = 'ar-line-tenant-' + 'a' * 32
DIRECT_BASE = 'https://aurelisapi.com/connect/tenant/v1'
UNIFIED_KEY = 'sk-' + 'u' * 48
ASTRA = {'id': 'gpt-6.3-astra', 'owned_by': 'openai',
         'supported_endpoint_types': ['openai', 'openai-response']}
CHAT_ONLY = {'id': 'gpt-6.2-sol', 'owned_by': 'openai',
             'supported_endpoint_types': ['openai']}
IMAGE = {'id': 'gpt-image-2', 'owned_by': 'openai',
         'supported_endpoint_types': ['image-generation']}


@unittest.skipUnless(os.name == 'posix', 'Linux only')
class WorkBuddyLinuxTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        archive = self.home / 'setup.pyz'
        archive.write_bytes(b'PK-fixture')
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.home)}, clear=True))
        self.enterContext(patch('sys.argv', [str(archive)]))
        self.enterContext(patch('linux_setup.desktop', return_value=self.home / 'Desktop'))
        self.enterContext(patch('linux_setup.detect', return_value={'workbuddy': shutil.which('true') or '/usr/bin/true'}))
        self.models = [ASTRA.copy(), CHAT_ONLY.copy(), IMAGE.copy()]
        self.declared = [ASTRA.copy(), CHAT_ONLY.copy(), IMAGE.copy()]
        self.ai_access = True

    def _fetch_direct(self, path, key=None):
        if path == '/subscription-catalogs/tenant.json':
            self.assertIsNone(key)
            return {'id': 'tenant', 'base_url': DIRECT_BASE, 'device_base_url': DIRECT_BASE,
                    'access': self.ai_access, 'egress': True, 'models': self.declared,
                    'setup': {'linux': self.ai_access}}
        self.assertEqual(path, '/connect/tenant/v1/models')
        self.assertEqual(key, DIRECT_KEY)
        return {'data': self.models, 'has_more': False}

    def test_unified_install_coexist_launch_and_cleanup(self):
        def fetch_unified(path, key=None):
            self.assertEqual(key, UNIFIED_KEY)
            if path == '/v1beta/models':
                return {'models': []}
            self.assertEqual(path, '/v1/models')
            return {'object': 'list', 'data': self.models, 'has_more': False}

        with patch('linux_setup.get_json', side_effect=fetch_unified):
            app = linux_setup.LinuxFleet(self.home, engine.UNIFIED_LINE, None, unified=True)
            ready, skipped = app.setup(build.merge_source(), UNIFIED_KEY)
            self.assertIn('WorkBuddy', ready)
            self.assertEqual(skipped, [])
            roster_item = app.clients()['workbuddy']
            self.assertEqual(roster_item['ids'], [ASTRA['id'], CHAT_ONLY['id']])
            self.assertEqual(roster_item['response_ids'], [ASTRA['id']])
            self.assertEqual(roster_item['chat_ids'], [ASTRA['id'], CHAT_ONLY['id']])
            self.assertTrue(roster_item['image_authorized'])
            self.assertTrue(app.menu_path('workbuddy').is_file())

            reopened = linux_setup.LinuxFleet(self.home, engine.UNIFIED_LINE, None, unified=True)
            with patch('workbuddy_profile.launch') as launch:
                launch.return_value.wait.return_value = 0
                self.assertEqual(reopened.launch('workbuddy'), 0)
                call = launch.call_args
                self.assertEqual(call.args[2:5], (engine.UNIFIED_BASE, UNIFIED_KEY, [ASTRA['id'], CHAT_ONLY['id']]))
                self.assertEqual(call.kwargs['home'], self.home)
                self.assertEqual(call.kwargs['response_models'], [ASTRA['id']])
                self.assertEqual(call.kwargs['chat_models'], [ASTRA['id'], CHAT_ONLY['id']])
                self.assertEqual(call.kwargs['image_archive'], reopened.archive)
                self.assertFalse(call.kwargs['isolated'])
                self.assertNotIn('line', call.kwargs)
                self.assertNotIn(UNIFIED_KEY, call.args[5].values())

            # Revoking gpt-image-2 removes image_authorized without removing chat/responses models.
            self.models = [ASTRA.copy(), CHAT_ONLY.copy()]
            app.setup(build.merge_source(), UNIFIED_KEY)
            self.assertFalse(app.clients()['workbuddy']['image_authorized'])
            with patch('workbuddy_profile.launch') as launch:
                launch.return_value.wait.return_value = 0
                self.assertEqual(reopened.launch('workbuddy'), 0)
                self.assertIsNone(launch.call_args.kwargs['image_archive'])

            with patch('workbuddy_profile.cleanup') as cleanup:
                reopened.run(cleanup=True)
                cleanup.assert_called_once_with(reopened.root / 'workbuddy', home=self.home)
            self.assertFalse(reopened.menu_path('workbuddy').exists())
            self.assertFalse(reopened.secret.exists())

    def test_direct_line_install_isolated_launch_withdraw_and_cleanup(self):
        with patch('linux_setup.prepare', side_effect=lambda *a, **kw: engine.prepare(*a, fetch=self._fetch_direct, **kw)):
            app = linux_setup.LinuxFleet(self.home, 'tenant', 'tenant')
            ready, skipped = app.setup(build.merge_source(), DIRECT_KEY)
            self.assertIn('WorkBuddy', ready)
            self.assertEqual(skipped, [])
            self.assertEqual(app.clients()['workbuddy']['ids'], [ASTRA['id']])
            self.assertTrue(app.clients()['workbuddy']['image_authorized'])
            self.assertTrue(app.menu_path('workbuddy').is_file())

            reopened = linux_setup.LinuxFleet(self.home, 'tenant', 'tenant')
            with patch('workbuddy_profile.launch') as launch:
                launch.return_value.wait.return_value = 0
                self.assertEqual(reopened.launch('workbuddy'), 0)
                call = launch.call_args
                self.assertEqual(call.args[2:5], (DIRECT_BASE, DIRECT_KEY, [ASTRA['id']]))
                self.assertEqual(call.kwargs['image_archive'], reopened.archive)
                self.assertTrue(call.kwargs['isolated'])
                self.assertEqual(call.kwargs['line'], 'tenant')

            # Withdrawn Responses retires the WorkBuddy shortcut.
            self.models = [{'id': ASTRA['id'], 'owned_by': 'openai'}]
            self.declared = []
            try:
                app.setup(build.merge_source(), DIRECT_KEY)
            except engine.SetupError:
                pass
            import sys
            self.assertNotIn('workbuddy', app.clients())
            expected = b'#!/bin/sh\nexit 0\n' if sys.platform == 'darwin' else b'Hidden=true'
            self.assertIn(expected, app.menu_path('workbuddy').read_bytes())

            with patch('workbuddy_profile.cleanup') as cleanup:
                reopened.run(cleanup=True)
                cleanup.assert_called_once_with(reopened.root / 'workbuddy', home=None)
            self.assertFalse(reopened.menu_path('workbuddy').exists())

    def test_open_client_uses_bound_archive_from_universal_launcher(self):
        import unified_access

        def fetch_unified(path, key=None):
            if path == '/v1beta/models':
                return {'models': []}
            return {'object': 'list', 'data': self.models, 'has_more': False}

        with patch('linux_setup.get_json', side_effect=fetch_unified):
            app = linux_setup.LinuxFleet(self.home, engine.UNIFIED_LINE, None, unified=True)
            app.setup(build.merge_source(), UNIFIED_KEY)

        universal = self.home / 'setup.pyz'
        chosen = linux_setup._bound_launcher_archive(app, universal)
        self.assertEqual(chosen, app.archive.resolve())
        self.assertNotEqual(chosen, universal.resolve())

        options = {engine.UNIFIED_LINE: (None, {})}
        with patch('sys.argv', [str(chosen), '--launch', 'workbuddy']):
            self.assertEqual(unified_access.resolve(options, windows=False), (engine.UNIFIED_LINE, None))
        with patch('sys.argv', [str(universal), '--launch', 'workbuddy']):
            with self.assertRaises(engine.SetupError) as ctx:
                unified_access.resolve(options, windows=False)
            self.assertEqual(ctx.exception.code, 'UNTRUSTED')

        # Symlinked app.archive must be rejected in favor of the fallback path.
        app.archive.unlink()
        app.archive.symlink_to(universal)
        self.assertEqual(linux_setup._bound_launcher_archive(app, universal), universal.resolve())


if __name__ == '__main__':
    unittest.main()
