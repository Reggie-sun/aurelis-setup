import json
import unittest
from unittest.mock import patch

import build
from engine import SetupError
import test_claude_line_windows
import windows_desktop as wd


class WindowsDirectNewMaxTests(test_claude_line_windows.WindowsDirectClaudeTests):
    def setUp(self):
        super().setUp()
        self.response_models = ['gpt-6.3-astra']
        # The shared authenticated callback has already intersected protocol grants.
        self.prepare.side_effect = self.fetch
        self.enterContext(patch('windows_desktop.newmax_profile.find_windows', return_value=self.archive))

    def fetch(self, line, route, credential, on_models, on_messages, on_responses=None):
        spec, ids = super().fetch(line, route, credential, on_models, on_messages)
        if on_responses is not None:
            on_responses(self.response_models)
        return spec, ids

    def run_newmax_setup(self):
        return self.app.run(route=self.line, merge=build.merge_source(), codex_found=False,
                            supplied=self.key, selected_clients={'newmax'})

    def test_direct_newmax_install_launch_withdraw_and_cleanup(self):
        marker = wd.newmax_marker(self.app.profiles)
        ready, skipped = self.run_newmax_setup()
        self.assertEqual(ready, [wd.NEWMAX_LABEL])
        self.assertFalse(skipped)
        self.assertEqual(json.loads(marker.read_text()), {
            'enabled': True, 'base': self.base, 'models': ['gpt-6.3-astra']})
        self.assertTrue(self.app.newmax_link.is_file())
        self.assertIn(self.line, self.app.newmax_link.name)
        self.assertNotIn(self.key, marker.read_text())
        with patch('windows_desktop.newmax_profile.launch') as launch:
            self.app.open_desktop(wd.NEWMAX_CLIENT)
            args = launch.call_args.args
            self.assertEqual(args[:5], (self.archive, self.app.profiles / 'newmax', self.base,
                                       self.key, ['gpt-6.3-astra']))
            self.assertEqual(launch.call_args.kwargs, {'line': self.line})
            self.values[self.key_env] = self.key + 'x'
            with self.assertRaises(SetupError):
                self.app.open_desktop(wd.NEWMAX_CLIENT)
            self.values[self.key_env] = self.key
            self.response_models = []
            ready, skipped = self.run_newmax_setup()
            self.assertIn(wd.NEWMAX_PAUSED, ready)
            self.assertFalse(skipped)
            with self.assertRaises(SetupError) as exc:
                self.app.open_desktop(wd.NEWMAX_CLIENT)
            self.assertEqual(exc.exception.code, 'AUTH_DENIED')
            launch.assert_called_once()

        with patch('windows_desktop.newmax_profile.cleanup') as cleanup:
            self.app.run(cleanup=True)
            cleanup.assert_called_once_with(self.app.profiles / 'newmax')
        self.assertFalse(marker.exists())
        self.assertFalse(self.app.newmax_link.exists())
        self.assertFalse(self.app.manifest.exists())

    def test_direct_newmax_no_responses_creates_no_entry(self):
        self.response_models = []
        with self.assertRaises(SetupError) as exc:
            self.run_newmax_setup()
        self.assertEqual(exc.exception.code, 'CLIENT_MISSING')
        self.assertFalse(wd.newmax_marker(self.app.profiles).exists())
        self.assertFalse(self.app.newmax_link.exists())

    def test_direct_newmax_rejects_cross_line_base(self):
        self.run_newmax_setup()
        with self.assertRaises(SetupError) as exc:
            wd.open_desktop(self.home, self.app.state, wd.NEWMAX_CLIENT,
                            line=self.line, base='https://aurelisapi.com/connect/other/v1',
                            key_env=self.key_env, provider=self.app.provider)
        self.assertEqual(exc.exception.code, 'UNTRUSTED')

    def test_direct_newmax_with_image_model_passes_image_models(self):
        img = {'id': 'gpt-image-2', 'owned_by': 'openai',
               'supported_endpoint_types': ['image-generation']}
        orig_fetch = self.fetch

        def fetch_with_img(line, route, credential, on_models, on_messages, on_responses=None):
            spec, ids = orig_fetch(line, route, credential, on_models, on_messages, on_responses)
            on_models([img])
            return spec, ids

        self.prepare.side_effect = fetch_with_img
        ready, skipped = self.run_newmax_setup()
        self.assertEqual(ready, [wd.NEWMAX_LABEL])
        self.assertFalse(skipped)
        marker = wd.newmax_marker(self.app.profiles)
        self.assertEqual(json.loads(marker.read_text()), {
            'enabled': True, 'base': self.base, 'models': ['gpt-6.3-astra'],
            'image_models': ['gpt-image-2'],
        })
        with patch('windows_desktop.newmax_profile.launch') as launch:
            self.app.open_desktop(wd.NEWMAX_CLIENT)
            self.assertEqual(launch.call_args.kwargs,
                             {'line': self.line, 'image_models': ['gpt-image-2']})


if __name__ == '__main__':
    unittest.main()
