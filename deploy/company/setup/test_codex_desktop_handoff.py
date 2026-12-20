import json
import importlib.util
import sys
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import build_windows
import codex_desktop_handoff
import windows_desktop
from engine import variable
from fleet import _digest


class CodexDesktopHandoffTests(unittest.TestCase):
    def test_installer_contains_only_explicit_preview_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'setup.pyz'
            build_windows.make_application(archive, universal=True)
            with zipfile.ZipFile(archive) as package:
                assets = [x for x in package.namelist() if x.startswith('codex_handoff/')]
                self.assertCountEqual(assets, ['codex_handoff/' + x for x in codex_desktop_handoff.ASSETS])
                self.assertNotIn(b'trial-example', package.read('codex_handoff/windows_live.py'))
            target = Path(tmp) / 'assets'
            target.mkdir()
            codex_desktop_handoff._assets(target, archive)
            self.assertCountEqual(os.listdir(target), codex_desktop_handoff.ASSETS)

    def test_line_bound_marker_and_catalog(self):
        with tempfile.TemporaryDirectory() as tmp:
            profiles = Path(tmp)
            line = 'test-line'
            base = 'https://aurelisapi.com/connect/' + line + '/v1'
            provider = 'aurelis-' + line + '-device'
            key_env = variable(line)
            models = ['gpt-6.3-astra', 'qwen/qwen4-max']
            marker = windows_desktop.codex_desktop_marker(profiles)
            marker.parent.mkdir()
            marker.write_text(json.dumps(dict(enabled=True, base=base, models=models)))
            codex = profiles / 'codex'
            codex.mkdir()
            raw = json.dumps({'models': [{'slug': model} for model in models]}).encode()
            catalog = codex / (provider + '-' + _digest(raw)[:16] + '.json')
            catalog.write_bytes(raw)
            cfg = codex / 'config.toml'
            cfg.write_text(
                'model_provider = ' + json.dumps(provider) + '\nmodel = "gpt-6.3-astra"\n'
                + 'model_catalog_json = ' + json.dumps(str(catalog)) + '\n'
                + '[model_providers.' + provider + ']\nname = "AURELIS"\n'
                + 'base_url = ' + json.dumps(base) + '\nenv_key = ' + json.dumps(key_env)
                + '\nwire_api = "responses"\nrequires_openai_auth = false\n')
            state = codex / 'launch-enabled'
            state.write_bytes(b'1\n')
            files = {str(p): {'after_hash': _digest(p.read_bytes())} for p in (marker, catalog, cfg, state)}
            with patch('windows_desktop.client_config.check') as check:
                self.assertEqual(windows_desktop._validate_codex_desktop(
                    profiles, files, base=base, provider=provider, variable=key_env), codex)
                check.assert_called_once_with(cfg, cfg.read_bytes(), provider, base, key_env)
            with self.assertRaises(windows_desktop.SetupError):
                windows_desktop._validate_codex_desktop(profiles, files)

    def test_managed_settings_keep_line_base_and_refuse_other_host(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / 'accounts/account-abcdefgh'
            folder.mkdir(parents=True)
            (folder / 'reader.exe').write_bytes(b'mock')
            preview = Path(codex_desktop_handoff.__file__).resolve().parents[1] / 'codex_handoff'
            env = dict(LOCALAPPDATA=str(root), HANDOFF_ROOT=str(root), HANDOFF_ACCOUNT=str(folder),
                       HANDOFF_MANAGED='1', HANDOFF_MODELS='["gpt-6.3-astra","qwen/qwen4-max"]',
                       HANDOFF_BASE='https://aurelisapi.com/connect/example-test/v1')
            path_before = list(sys.path)
            try:
                with patch.dict(os.environ, env):
                    spec = importlib.util.spec_from_file_location('managed_live_fixture', preview / 'windows_live.py')
                    module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(module)
                    models, config = module.settings()
                    self.assertEqual(models, ['gpt-6.3-astra', 'qwen/qwen4-max'])
                    self.assertIn('base_url="https://aurelisapi.com/connect/example-test/v1"', config)
                    self.assertIn('auth={command=', config)
                    with patch.dict(os.environ, {'HANDOFF_BASE': 'https://other.test/v1'}):
                        with self.assertRaises(ValueError):
                            module.settings()
            finally:
                sys.path[:] = path_before

    def test_asset_base_is_only_unified_or_valid_line(self):
        self.assertTrue(codex_desktop_handoff.BASE.fullmatch('https://aurelisapi.com/v1'))
        self.assertTrue(codex_desktop_handoff.BASE.fullmatch('https://aurelisapi.com/connect/test-line/v1'))
        for url in ('https://other.test/v1', 'https://aurelisapi.com/connect/../v1', 'https://aurelisapi.com/v1?a=b'):
            self.assertIsNone(codex_desktop_handoff.BASE.fullmatch(url))


if __name__ == '__main__':
    unittest.main()
