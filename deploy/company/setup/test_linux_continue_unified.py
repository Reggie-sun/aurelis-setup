"""Continue can be moved to the unified key only where the legacy pilot is managed."""
import copy
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import build_windows
import client_config
from engine import UNIFIED_BASE, UNIFIED_KEY_ENV, UNIFIED_LINE
from fleet import _digest
import linux_continue as editor
import linux_profiles
from linux_setup import LinuxFleet, entry

MODEL = editor.MODEL
CLIENT = editor.CLIENT
KEY = 'local-test-fixture-only'
CHAT = dict(id=MODEL, supported_endpoint_types=['openai', 'openai-response'])

@unittest.skipUnless(sys.platform == 'linux', 'Linux only')
class LinuxContinueUnified(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.legacy = LinuxFleet(self.directory, 'legacy', 'legacy')
        self.unified = LinuxFleet(self.directory, UNIFIED_LINE, None, unified=True)

    def seed_legacy(self):
        legacy = self.legacy
        roster = dict({CLIENT: dict(executable='/usr/share/code/code', ids=[MODEL])})
        paths = {
            legacy.roster: json.dumps(roster).encode(),
            legacy.menu_path(CLIENT): entry(legacy.archive, 'Continue', '--launch ' + CLIENT),
            legacy.config_files(CLIENT)[0]: next(iter(editor.profile(
                legacy.root, legacy.base, [MODEL],
                [dict(id=MODEL, supported_endpoint_types=['anthropic'])])[1].values())),
        }
        for path, value in paths.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(value)
        legacy.manifest.write_text(json.dumps(dict(line='legacy', files={
            str(path): {'after_hash': _digest(value)} for path, value in paths.items()
        })))
        return paths

    def test_existing_managed_pilot_is_only_new_unified_detection(self):
        with patch('linux_setup.detect', side_effect=lambda _dir, *, legacy_editor=False:
                   {CLIENT: '/usr/share/code/code'} if legacy_editor else {}):
            self.assertEqual(self.unified.detect_clients(), {})
            files = self.seed_legacy()
            self.assertEqual(self.unified.detect_clients(), {CLIENT: '/usr/share/code/code'})
            for path, original in files.items():
                path.write_bytes(original + b' ')
                self.assertEqual(self.unified.detect_clients(), {})
                path.write_bytes(original)

    def test_unified_config_uses_the_catalog_chat_endpoint_and_no_stored_key(self):
        models, changes = editor.profile(self.unified.root, UNIFIED_BASE, [MODEL], [CHAT], unified=True)
        self.assertEqual(models, [MODEL])
        path, = changes
        expected = json.loads(changes[path])
        self.assertEqual(expected['models'][0]['provider'], 'openai')
        self.assertEqual(expected['models'][0]['apiBase'], UNIFIED_BASE)
        self.assertIs(expected['models'][0]['useResponsesApi'], False)
        client_config.check(path, changes[path], 'aurelis', UNIFIED_BASE, UNIFIED_KEY_ENV, models)
        self.assertNotIn(KEY.encode(), changes[path])
        for row in [dict(id=MODEL, supported_endpoint_types=['anthropic']),
                    dict(id=MODEL, supported_endpoint_types=['openai-response']), dict(id=MODEL)]:
            self.assertIsNone(editor.profile(self.unified.root, UNIFIED_BASE, [MODEL], [row], unified=True))
        self.assertIsNone(editor.profile(self.unified.root, UNIFIED_BASE, [MODEL], [CHAT, CHAT], unified=True))

    def test_managed_unified_config_rejects_secret_alias_and_endpoint_drift(self):
        _, changes = editor.profile(self.unified.root, UNIFIED_BASE, [MODEL], [CHAT], unified=True)
        path, = changes
        for field, replacement in [('provider', 'anthropic'), ('useResponsesApi', True),
                                   ('apiBase', 'https://example.test/v1'),
                                   ('requestOptions', {'headers': {'Authorization': 'other'}})]:
            desired = json.loads(changes[path])
            desired['models'][0][field] = replacement
            with self.assertRaises(ValueError):
                client_config.check(path, json.dumps(desired).encode(), 'aurelis', UNIFIED_BASE, UNIFIED_KEY_ENV, [MODEL])
        desired = json.loads(changes[path])
        desired['models'].append(copy.deepcopy(desired['models'][0]))
        with self.assertRaises(ValueError):
            client_config.check(path, json.dumps(desired).encode(), 'aurelis', UNIFIED_BASE, UNIFIED_KEY_ENV, [MODEL])

    def test_unified_process_has_only_dedicated_continue_credential(self):
        overrides, _ = linux_profiles.launch(self.unified.root, CLIENT, UNIFIED_BASE, [MODEL],
                                             UNIFIED_KEY_ENV, KEY, unified=True)
        self.assertNotIn(UNIFIED_KEY_ENV, overrides)
        self.assertEqual(overrides[editor.SECRET], KEY)
        self.assertEqual(overrides['CONTINUE_GLOBAL_DIR'],
                         str(self.unified.root / CLIENT / 'continue'))
        with self.assertRaises(ValueError):
            linux_profiles.launch(self.unified.root, CLIENT, UNIFIED_BASE, [MODEL], UNIFIED_KEY_ENV, KEY)
        with self.assertRaises(ValueError):
            linux_profiles.launch(self.unified.root, CLIENT, UNIFIED_BASE, ['other-model'],
                                  UNIFIED_KEY_ENV, KEY, unified=True)

    def test_legacy_anthropic_profile_still_valid(self):
        raw = self.seed_legacy()[self.legacy.config_files(CLIENT)[0]]
        parsed = json.loads(raw)
        self.assertEqual(parsed['models'][0]['provider'], 'anthropic')
        client_config.check(self.legacy.config_files(CLIENT)[0], raw, self.legacy.provider, self.legacy.base,
                            self.legacy.name, [MODEL])

    def test_setup_creates_only_an_isolated_unified_profile_and_preserves_the_pilot(self):
        old = self.seed_legacy()
        default_config = self.directory / '.continue/config.yaml'
        default_config.parent.mkdir()
        default_config.write_text('name: existing native profile\n')
        archive = self.directory / 'fixture.pyz'
        archive.write_bytes(b'archive fixture')
        with patch.dict(os.environ, {'HOME': str(self.directory)}, clear=True), \
                patch('sys.argv', [str(archive)]), \
                patch('linux_setup.detect', return_value={CLIENT: '/usr/share/code/code'}), \
                patch('linux_setup.get_json', side_effect=lambda path, key:
                      {'data': [CHAT]} if path == '/v1/models' else {'models': []}):
            ready, skipped = self.unified.setup(build_windows.merge_source(), KEY)
            self.assertIn('Continue · GPT 专线', ready)
            self.assertFalse(skipped)
            self.assertEqual(self.unified.clients()[CLIENT]['ids'], [MODEL])
        for path, original in old.items():
            self.assertEqual(path.read_bytes(), original)
        self.assertEqual(default_config.read_text(), 'name: existing native profile\n')
        unified_path, = self.unified.config_files(CLIENT)
        self.assertNotIn(KEY.encode(), unified_path.read_bytes())
        self.legacy.manifest.unlink()
        # An existing unified customer must still be able to restore this client after retiring the pilot.
        unified_path.write_text('{"edited":true}')
        self.assertEqual(self.unified.clients()[CLIENT]['ids'], [MODEL])
        self.assertEqual(self.unified.blocked[CLIENT], unified_path)
        with patch('linux_setup.detect', side_effect=lambda _dir, *, legacy_editor=False:
                   {CLIENT: '/usr/share/code/code'} if legacy_editor else {}):
            self.assertIn(CLIENT, self.unified.detect_clients())

    def test_setup_preserves_an_unowned_configuration_at_the_isolated_path(self):
        self.seed_legacy()
        path, = self.unified.config_files(CLIENT)
        path.parent.mkdir(parents=True)
        original = b'{"name": "already here", "models": []}\n'
        path.write_bytes(original)
        archive = self.directory / 'fixture.pyz'
        archive.write_bytes(b'archive fixture')
        with patch.dict(os.environ, {'HOME': str(self.directory)}, clear=True), \
                patch('sys.argv', [str(archive)]), \
                patch('linux_setup.detect', return_value={CLIENT: '/usr/share/code/code'}), \
                patch('linux_setup.get_json', side_effect=lambda route, key:
                      {'data': [CHAT]} if route == '/v1/models' else {'models': []}):
            ready, _ = self.unified.setup(build_windows.merge_source(), KEY)
            self.assertNotIn('Continue · GPT 专线', ready)
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(self.unified.menu_path(CLIENT).exists())

if __name__ == '__main__':
    unittest.main()
