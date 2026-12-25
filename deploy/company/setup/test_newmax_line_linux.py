"""Linux direct NewMax installation uses verified Responses grants on the bound line."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import build
import engine
import linux_setup

KEY = 'ar-line-tenant-' + 'a' * 32
BASE = 'https://aurelisapi.com/connect/tenant/v1'
ASTRA = {'id': 'gpt-6.3-astra', 'owned_by': 'openai',
         'supported_endpoint_types': ['openai', 'openai-response']}
CHAT_ONLY = {'id': 'gpt-6.2-sol', 'owned_by': 'openai',
             'supported_endpoint_types': ['openai']}


@unittest.skipUnless(sys.platform == 'linux', 'Linux only')
class DirectNewMaxLinuxTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        archive = self.home / 'setup.pyz'
        archive.write_bytes(b'PK-fixture')
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.home)}, clear=True))
        self.enterContext(patch('sys.argv', [str(archive)]))
        self.enterContext(patch('linux_setup.desktop', return_value=self.home / 'Desktop'))
        self.enterContext(patch('linux_setup.detect', return_value={'newmax': '/bin/true'}))
        self.models = [ASTRA.copy(), CHAT_ONLY.copy()]
        self.declared = [ASTRA.copy(), CHAT_ONLY.copy()]
        self.ai_access = True
        self.enterContext(patch('linux_setup.prepare', side_effect=self.prepare))
        self.app = linux_setup.LinuxFleet(self.home, 'tenant', 'tenant')

    def prepare(self, *args, **kwargs):
        return engine.prepare(*args, fetch=self.fetch, **kwargs)

    def fetch(self, path, key=None):
        if path == '/subscription-catalogs/tenant.json':
            self.assertIsNone(key)
            return {'id': 'tenant', 'base_url': BASE, 'device_base_url': BASE,
                    'access': self.ai_access, 'egress': True, 'models': self.declared,
                    'setup': {'linux': self.ai_access}}
        self.assertEqual(path, '/connect/tenant/v1/models')
        self.assertEqual(key, KEY)
        return {'data': self.models, 'has_more': False}

    def install(self):
        return self.app.setup(build.merge_source(), KEY)

    def test_direct_grant_launch_and_cleanup(self):
        ready, skipped = self.install()
        self.assertIn('NewMax', ready)
        self.assertEqual(skipped, [])
        self.assertEqual(self.app.clients()['newmax']['ids'], [ASTRA['id']])
        self.assertTrue(self.app.menu_path('newmax').is_file())
        # The shortcut opens a fresh app object, which must recover its verified roster.
        reopened = linux_setup.LinuxFleet(self.home, 'tenant', 'tenant')
        with patch('newmax_profile.launch') as launch:
            launch.return_value.wait.return_value = 0
            self.assertEqual(reopened.launch('newmax'), 0)
            call = launch.call_args
            self.assertEqual(call.args[2:5], (BASE, KEY, [ASTRA['id']]))
            self.assertEqual(call.kwargs, {'line': 'tenant'})
            self.assertNotIn(KEY, call.args[5].values())
        with patch('newmax_profile.cleanup') as cleanup:
            reopened.run(cleanup=True)
            cleanup.assert_called_once_with(reopened.root / 'newmax')
        self.assertFalse(reopened.menu_path('newmax').exists())
        self.assertFalse(reopened.secret.exists())

    def test_no_explicit_responses_does_not_install(self):
        self.models = [{'id': ASTRA['id'], 'owned_by': 'openai'}]
        self.declared = []
        try:
            self.install()
        except engine.SetupError:
            pass
        self.assertNotIn('newmax', self.app.clients())
        self.assertFalse(self.app.menu_path('newmax').exists())

    def test_withdrawn_responses_retires_saved_newmax(self):
        self.install()
        # A complete authenticated directory still contains a legacy GPT grant
        # but withdraws the explicit Responses metadata for every model.
        self.models = [{'id': ASTRA['id'], 'owned_by': 'openai'}]
        self.declared = []
        try:
            self.install()
        except engine.SetupError:
            pass
        self.assertNotIn('newmax', self.app.clients())
        self.assertIn(b'Hidden=true', self.app.menu_path('newmax').read_bytes())

    def test_pure_egress_does_not_authorize_ai(self):
        self.ai_access = False
        with self.assertRaisesRegex(engine.SetupError, 'UNTRUSTED'):
            self.install()
        self.assertFalse(self.app.menu_path('newmax').exists())

    def test_direct_grant_with_image_model_passes_image_models(self):
        img = {'id': 'gpt-image-2', 'owned_by': 'openai',
               'supported_endpoint_types': ['image-generation']}
        self.models = [ASTRA.copy(), img]
        self.declared = [ASTRA.copy(), img]
        ready, skipped = self.install()
        self.assertIn('NewMax', ready)
        self.assertEqual(skipped, [])
        self.assertEqual(self.app.clients()['newmax']['image_models'], ['gpt-image-2'])
        reopened = linux_setup.LinuxFleet(self.home, 'tenant', 'tenant')
        with patch('newmax_profile.launch') as launch:
            launch.return_value.wait.return_value = 0
            self.assertEqual(reopened.launch('newmax'), 0)
            self.assertEqual(launch.call_args.kwargs, {'line': 'tenant', 'image_models': ['gpt-image-2']})


if __name__ == '__main__':
    unittest.main()
