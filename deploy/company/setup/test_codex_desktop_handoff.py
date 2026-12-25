import json
import importlib.util
import sys
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
import zipfile

import build_windows
import codex_desktop_handoff
import image_integration
import windows_desktop
from engine import variable
from fleet import _digest


class CodexDesktopHandoffTests(unittest.TestCase):
    def test_update_supplies_assets_without_replacing_bound_archive(self):
        from zipimport import zipimporter
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            installed = root / 'setup.pyz'
            update = root / 'update.pyz'
            target = root / 'launch'
            target.mkdir()
            for path, content in ((installed, b'installed'), (update, b'updated')):
                with zipfile.ZipFile(path, 'w') as package:
                    for name in codex_desktop_handoff.ASSETS:
                        package.writestr('codex_handoff/' + name, content)
                    package.writestr('linux_codex_handoff.py', content)
            original = installed.read_bytes()
            with patch.object(codex_desktop_handoff, '__loader__', zipimporter(str(update))):
                codex_desktop_handoff._assets(target, installed)
            self.assertEqual((target / 'adapter.py').read_bytes(), b'updated')
            self.assertEqual(installed.read_bytes(), original)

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

    def test_managed_launch_uses_fresh_or_empty_catalog_with_original_official_auth(self):
        cases = (
            ('upgrade', ['fresh/model'], True, '', 'missing', True, True),
            ('already managed', ['fresh/model'], True, '', 'owned', True, True),
            ('revoked', ['fresh/model'], False, '', 'owned', False, False),
            ('unavailable', [], False, '', 'owned', False, False),
            ('image only', [], True, '', 'owned', False, False),
            ('custom managed server', ['fresh/model'], True, '', 'custom', False, False),
            ('custom official server', ['fresh/model'], True,
             '[mcp_servers.aurelis_image]\ncommand = "custom"\n', 'missing', False, False),
            ('custom official guide', ['fresh/model'], True,
             'developer_instructions = "custom"\n', 'missing', True, False),
        )
        for case, fresh_models, image_authorized, official_cfg, profile_mcp, with_mcp, with_guide in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state = root / 'unified'
                state.mkdir()
                folder = root / '.codex'
                folder.mkdir()
                auth = folder / 'auth.json'
                auth.write_text('{"tokens":{"test":"fixture"}}')
                config = folder / 'config.toml'
                config.write_bytes(official_cfg.encode())
                installed = state / 'setup.pyz'
                runtime = root / 'verified-update.pyz'
                with zipfile.ZipFile(installed, 'w') as archive:
                    archive.writestr('fixture', '')
                original = auth.read_bytes()
                managed = b'model_provider = "aurelis"\n'
                if profile_mcp == 'owned':
                    managed += image_integration.render(image_integration.settings(installed, root)).encode()
                elif profile_mcp == 'custom':
                    managed += b'[mcp_servers.aurelis_image]\ncommand = "custom"\n'

                def launch(*args, **kwargs):
                    target = Path(kwargs['env']['HANDOFF_ACCOUNT'])
                    (target / 'started').touch()
                    return Mock()

                module = codex_desktop_handoff
                with (patch.object(module, 'os', SimpleNamespace(name='nt', environ={
                          'OPENAI_API_KEY': 'exclude', 'AURELIS_API_KEY': 'exclude',
                          'HANDOFF_IMAGE_MCP': 'stale'})),
                      patch.object(module, '_assets', return_value=runtime),
                      patch.object(module, '_reader'),
                      patch.object(module.subprocess, 'CREATE_NO_WINDOW', 0, create=True),
                      patch.object(module.subprocess, 'Popen', side_effect=launch) as process,
                      patch('codex_handoff_catalog.refresh_capabilities',
                            return_value=(fresh_models, image_authorized)) as refresh):
                    self.assertTrue(module.try_launch(root, state, 'https://aurelisapi.com/v1',
                                                       'AURELIS_API_KEY', 'test-key', ['gpt-old'],
                                                       profile=managed))
                env = process.call_args.kwargs['env']
                self.assertEqual('HANDOFF_IMAGE_MCP' in env, with_mcp)
                self.assertEqual('HANDOFF_IMAGE_GUIDE' in env, with_guide)
                if with_mcp:
                    override = json.loads(env['HANDOFF_IMAGE_MCP'])
                    self.assertIn('--aurelis-image-mcp', override['args'])
                    self.assertIn(str(runtime), override['args'])
                    self.assertNotIn(str(installed), override['args'])
                    self.assertEqual(override['args'][-2:],
                                     ['--reader', str(Path(env['HANDOFF_ACCOUNT']) / 'reader.exe')])
                refresh.assert_called_once_with('https://aurelisapi.com/v1', 'AURELIS_API_KEY',
                                                'test-key', platform='windows')
                self.assertEqual(json.loads(env['HANDOFF_MODELS']), fresh_models)
                self.assertEqual(env['HANDOFF_ARCHIVE'], str(runtime))
                self.assertNotIn('OPENAI_API_KEY', env)
                self.assertNotIn('AURELIS_API_KEY', env)
                self.assertEqual(auth.read_bytes(), original)
                self.assertEqual(config.read_bytes(), official_cfg.encode())

    def test_asset_base_is_only_unified_or_valid_line(self):
        self.assertTrue(codex_desktop_handoff.BASE.fullmatch('https://aurelisapi.com/v1'))
        self.assertTrue(codex_desktop_handoff.BASE.fullmatch('https://aurelisapi.com/connect/test-line/v1'))
        for url in ('https://other.test/v1', 'https://aurelisapi.com/connect/../v1', 'https://aurelisapi.com/v1?a=b'):
            self.assertIsNone(codex_desktop_handoff.BASE.fullmatch(url))

    def test_reader_delegates_to_dpapi_winshim_and_removes_source(self):
        src_text = Path(codex_desktop_handoff.__file__).read_text(encoding='utf-8')
        self.assertNotIn('Registry.CurrentUser', src_text)
        self.assertNotIn('Microsoft.Win32', src_text)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            key = 'synthetic-dpapi-test-key-0123456789'

            class _FakeWinshim:
                calls = []

                @staticmethod
                def make_reader(target_dir, secret):
                    _FakeWinshim.calls.append((target_dir, secret))
                    (target_dir / 'reader.cs').write_text('// temp source', encoding='utf-8')
                    (target_dir / 'access.dat').write_bytes(b'dpapi-blob')
                    exe = target_dir / 'reader.exe'
                    exe.write_bytes(b'MZ-fake')
                    return exe

            with patch.object(codex_desktop_handoff, '_load_winshim', return_value=_FakeWinshim):
                result = codex_desktop_handoff._reader(folder, 'AURELIS_API_KEY', key)
            self.assertEqual(result, folder / 'reader.exe')
            self.assertEqual(_FakeWinshim.calls, [(folder, key)])
            self.assertFalse((folder / 'reader.cs').exists())
            self.assertTrue((folder / 'access.dat').is_file())
            self.assertTrue((folder / 'reader.exe').is_file())

            # Source must also be removed if compilation fails.
            class _FailingWinshim:
                @staticmethod
                def make_reader(target_dir, _secret):
                    (target_dir / 'reader.cs').write_text('// temp source', encoding='utf-8')
                    raise RuntimeError('compile failed')

            with patch.object(codex_desktop_handoff, '_load_winshim', return_value=_FailingWinshim):
                with self.assertRaises(RuntimeError):
                    codex_desktop_handoff._reader(folder, 'AURELIS_API_KEY', key)
            self.assertFalse((folder / 'reader.cs').exists())


if __name__ == '__main__':
    unittest.main()
