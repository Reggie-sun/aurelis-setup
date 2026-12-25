import json
import unittest
from unittest.mock import patch

import build
from engine import SetupError
import test_claude_line_windows
import windows_desktop as wd


class WindowsDirectWorkBuddyTests(test_claude_line_windows.WindowsDirectClaudeTests):
    def setUp(self):
        self.enterContext(patch('genai.program_group', side_effect=lambda home: home / 'Programs' / 'AURELIS'))
        super().setUp()
        self.response_models = ['gpt-6.3-astra']
        self.prepare.side_effect = self.fetch
        self.enterContext(patch('windows_desktop.workbuddy_profile.find_windows', return_value=self.archive))

    def fetch(self, line, route, credential, on_models, on_messages, on_responses=None):
        spec, ids = super().fetch(line, route, credential, on_models, on_messages)
        if on_responses is not None:
            on_responses(self.response_models)
        return spec, ids

    def run_workbuddy_setup(self):
        return self.app.run(route=self.line, merge=build.merge_source(), codex_found=False,
                            supplied=self.key, selected_clients={'workbuddy'})

    def test_direct_workbuddy_install_launch_withdraw_and_cleanup(self):
        marker = wd.workbuddy_marker(self.app.profiles)
        ready, skipped = self.run_workbuddy_setup()
        self.assertEqual(ready, [wd.WORKBUDDY_LABEL])
        self.assertFalse(skipped)
        self.assertEqual(json.loads(marker.read_text()), {
            'enabled': True,
            'base': self.base,
            'models': ['gpt-6.3-astra'],
            'response_models': ['gpt-6.3-astra'],
            'chat_models': ['gpt-6.3-astra'],
            'image_authorized': False,
        })
        self.assertTrue(self.app.workbuddy_link.is_file())
        self.assertIn(self.line, self.app.workbuddy_link.name)
        self.assertNotIn(self.key, marker.read_text())
        with patch('windows_desktop.workbuddy_profile.launch') as launch:
            self.app.open_desktop(wd.WORKBUDDY_CLIENT)
            args = launch.call_args.args
            self.assertEqual(args[:5], (self.archive, self.app.profiles / 'workbuddy', self.base,
                                        self.key, ['gpt-6.3-astra']))
            self.assertEqual(launch.call_args.kwargs['line'], self.line)
            self.assertTrue(launch.call_args.kwargs['isolated'])
            self.assertIsNone(launch.call_args.kwargs['image_archive'])
            self.values[self.key_env] = self.key + 'x'
            with self.assertRaises(SetupError):
                self.app.open_desktop(wd.WORKBUDDY_CLIENT)
            self.values[self.key_env] = self.key
            self.response_models = []
            ready, skipped = self.run_workbuddy_setup()
            self.assertIn(wd.WORKBUDDY_PAUSED, ready)
            self.assertFalse(skipped)
            with self.assertRaises(SetupError) as exc:
                self.app.open_desktop(wd.WORKBUDDY_CLIENT)
            self.assertEqual(exc.exception.code, 'AUTH_DENIED')
            launch.assert_called_once()

        with patch('windows_desktop.workbuddy_profile.cleanup') as cleanup:
            self.app.run(cleanup=True)
            cleanup.assert_called_once_with(self.app.profiles / 'workbuddy', home=None)
        self.assertFalse(marker.exists())
        self.assertFalse(self.app.workbuddy_link.exists())
        self.assertFalse(self.app.manifest.exists())

    def test_direct_workbuddy_no_responses_creates_no_entry(self):
        self.response_models = []
        with self.assertRaises(SetupError) as exc:
            self.run_workbuddy_setup()
        self.assertEqual(exc.exception.code, 'CLIENT_MISSING')
        self.assertFalse(wd.workbuddy_marker(self.app.profiles).exists())
        self.assertFalse(self.app.workbuddy_link.exists())

    def test_direct_workbuddy_rejects_cross_line_base(self):
        self.run_workbuddy_setup()
        with self.assertRaises(SetupError) as exc:
            wd.open_desktop(self.home, self.app.state, wd.WORKBUDDY_CLIENT,
                            line=self.line, base='https://aurelisapi.com/connect/other/v1',
                            key_env=self.key_env, provider=self.app.provider)
        self.assertEqual(exc.exception.code, 'UNTRUSTED')

    def test_unified_workbuddy_coexistence_launch_and_cleanup(self):
        import engine
        import windows_claude
        unified_key = 'sk-' + 'u' * 48
        rows = [
            {'id': 'gpt-6.3-astra', 'owned_by': 'openai',
             'supported_endpoint_types': ['openai', 'openai-response']},
            {'id': 'gpt-6.2-sol', 'owned_by': 'openai',
             'supported_endpoint_types': ['openai']},
            {'id': 'gpt-image-2', 'owned_by': 'openai',
             'supported_endpoint_types': ['image-generation']},
        ]
        values = {}
        app = windows_claude.GPTFleet(
            self.home, self.home / '.codex', self.app.state.parent,
            engine.UNIFIED_LINE, route=None, models=(), unified=True,
            read_key=lambda name: values.get(name),
            write_key=lambda name, value, *_: values.pop(name, None) if value is None else values.__setitem__(name, value),
        )
        user_link = app.menu_entry(app.cleanup_path())
        user_link.parent.mkdir(parents=True)
        user_link.write_bytes(b'user-shortcut')

        def fetch_unified(path, key=None):
            self.assertEqual(key, unified_key)
            if path == '/v1beta/models':
                return {'models': []}
            self.assertEqual(path, '/v1/models')
            return {'object': 'list', 'data': rows, 'has_more': False}

        with patch('fleet.get_json', side_effect=fetch_unified), \
                patch('engine.get_json', side_effect=fetch_unified):
            ready, skipped = app.run(
                route=None, merge=build.merge_source(), codex_found=False,
                supplied=unified_key, selected_clients={'workbuddy'},
            )
            self.assertIn(wd.WORKBUDDY_LABEL, ready)
            self.assertEqual(skipped, [])
            marker = wd.workbuddy_marker(app.profiles)
            doc = json.loads(marker.read_text(encoding='utf-8'))
            self.assertEqual(doc['models'], ['gpt-6.3-astra', 'gpt-6.2-sol'])
            self.assertEqual(doc['response_models'], ['gpt-6.3-astra'])
            self.assertEqual(doc['chat_models'], ['gpt-6.3-astra', 'gpt-6.2-sol'])
            self.assertTrue(doc['image_authorized'])
            self.assertTrue(app.workbuddy_link.is_file())
            self.assertNotEqual(app.link, user_link)
            self.assertEqual(app.link.read_bytes(), b'clean-link')
            with patch('windows_desktop.workbuddy_profile.launch') as launch:
                app.open_desktop(wd.WORKBUDDY_CLIENT)
                call = launch.call_args
                self.assertEqual(call.args[2:5], (engine.UNIFIED_BASE, unified_key, ['gpt-6.3-astra', 'gpt-6.2-sol']))
                self.assertEqual(call.kwargs['home'], self.home)
                self.assertEqual(call.kwargs['response_models'], ['gpt-6.3-astra'])
                self.assertEqual(call.kwargs['chat_models'], ['gpt-6.3-astra', 'gpt-6.2-sol'])
                self.assertEqual(call.kwargs['image_archive'], app.state / 'setup.pyz')
                self.assertFalse(call.kwargs['isolated'])
                self.assertNotIn('line', call.kwargs)
            # Revoking gpt-image-2 flips image_authorized to False.
            rows.pop()
            app.run(
                route=None, merge=build.merge_source(), codex_found=False,
                supplied=unified_key, selected_clients={'workbuddy'},
            )
            self.assertFalse(json.loads(marker.read_text(encoding='utf-8'))['image_authorized'])
            with patch('windows_desktop.workbuddy_profile.launch') as launch:
                app.open_desktop(wd.WORKBUDDY_CLIENT)
                self.assertIsNone(launch.call_args.kwargs['image_archive'])
            write_key = app.write_key

            def observe_key_removal(name, value, *args):
                write_key(name, value, *args)
                self.assertIsNone(value)
                self.assertIsNone(app.read_key(name))
                self.assertFalse(marker.exists())
                self.assertFalse(app.workbuddy_link.exists())
                # The window must remain open for the rest of the cleanup transaction.
                self.assertTrue(app.link.exists())

            with patch('windows_desktop.workbuddy_profile.cleanup') as cleanup, \
                    patch.object(app, 'write_key', side_effect=observe_key_removal) as observed:
                app.run(cleanup=True)
                cleanup.assert_called_once_with(app.profiles / 'workbuddy', home=self.home)
                observed.assert_called_once()
            self.assertFalse(marker.exists())
            self.assertFalse(app.workbuddy_link.exists())
            self.assertFalse(app.link.exists())
            self.assertFalse(app.manifest.exists())
            self.assertEqual(user_link.read_bytes(), b'user-shortcut')


if __name__ == '__main__':
    unittest.main()
