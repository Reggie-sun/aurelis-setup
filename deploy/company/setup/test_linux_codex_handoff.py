"""The installed Linux app uses real shared assets and selects routes safely."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

import build_linux
import engine
import image_integration
import linux_codex_handoff as handoff


@unittest.skipUnless(sys.platform == 'linux', 'Linux only')
class LinuxHandoffTests(unittest.TestCase):
    def prepare(self, official, *, image=False, fresh_models=None, grant=None):
        if fresh_models is None:
            fresh_models = ['gpt-new']
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / engine.UNIFIED_LINE
            state.mkdir()
            secret = state / 'api.key'
            secret.write_text('test-device-only')
            secret.chmod(0o600)
            archive = state / 'setup.pyz'
            build_linux.universal_archive(archive)
            with zipfile.ZipFile(archive) as package:
                self.assertTrue(all('codex_handoff/' + name in package.namelist()
                                    for name in handoff.ASSETS))
            folder = root / 'launch'
            folder.mkdir(mode=0o700)
            cli = root / 'resources/codex'
            cli.parent.mkdir()
            cli.touch()
            profile = root / 'profile'
            profile.mkdir()
            managed = profile / 'config.toml'
            managed.write_text('model_provider = "aurelis"\n')
            if grant is None:
                grant = image
            if image:
                image_config = image_integration.settings(archive, root)
                (profile / 'config.toml').write_text(image_integration.render(image_config))
            before = managed.read_bytes()
            env = dict(CODEX_HOME=str(root / 'wrong-profile'), HANDOFF_MODELS='wrong',
                       HANDOFF_IMAGE_MCP='unrelated', AURELIS_API_KEY='unrelated',
                       OPENAI_API_KEY='unrelated')
            with (patch.object(handoff, 'official_available', return_value=official),
                  patch('codex_handoff_catalog.refresh_capabilities', return_value=(fresh_models, grant)) as refresh):
                actual, output = handoff.prepare(
                    folder, archive, secret, 'test-device-only', str(root / 'ChatGPT'),
                    env, root, profile, 'https://aurelisapi.com/v1', ['gpt-6.3-astra'],
                    variable=engine.UNIFIED_KEY_ENV)
            if official:
                refresh.assert_called_once_with(engine.UNIFIED_BASE, engine.UNIFIED_KEY_ENV,
                                                'test-device-only', platform='linux')
            else:
                refresh.assert_not_called()
            self.assertEqual(actual, official)
            self.assertNotIn('OPENAI_API_KEY', output)
            self.assertNotIn('AURELIS_API_KEY', output)
            for asset in handoff.ASSETS:
                self.assertTrue((folder / asset).is_file())
            self.assertEqual(managed.read_bytes(), before)
            if official and grant and fresh_models:
                image_config = image_integration.settings(archive, root, reader=folder / 'read-key')
                self.assertEqual(output['HANDOFF_MANAGED'], '1')
                self.assertEqual(json.loads(output['HANDOFF_IMAGE_MCP']), image_config)
                self.assertEqual(image_config['args'][-2:], ['--reader', str(folder / 'read-key')])
                self.assertEqual(output['HANDOFF_IMAGE_GUIDE'], image_integration.IMAGE_GUIDE)
            else:
                self.assertNotIn('HANDOFF_IMAGE_MCP', output)
                self.assertNotIn('HANDOFF_IMAGE_GUIDE', output)
            if official:
                self.assertEqual(output['CODEX_HOME'], str(root / '.codex'))
                self.assertNotIn('test-device-only', str(output))
                import subprocess
                reader = Path(output['HANDOFF_READER'])
                self.assertEqual(subprocess.check_output([str(reader)]).strip(), b'test-device-only')
                secret.write_text('different')
                self.assertNotEqual(subprocess.run([str(reader)], capture_output=True).returncode, 0)
                with patch.dict(os.environ, output, clear=True):
                    models, config = handoff.settings()
                self.assertEqual(models, fresh_models)
                self.assertIn('requires_openai_auth=false', config)
                self.assertIn('request_max_retries=0', config)
            else:
                self.assertEqual(output['CODEX_HOME'], str(profile))
                self.assertNotIn('HANDOFF_MODELS', output)
                self.assertNotIn('CODEX_CLI_PATH', output)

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
                    for name in handoff.ASSETS:
                        package.writestr('codex_handoff/' + name, content)
                    package.writestr('linux_codex_handoff.py', content)
            original = installed.read_bytes()
            with patch.object(handoff, '__loader__', zipimporter(str(update))):
                handoff.prepare(target, installed, root / 'no-key', '', str(root / 'ChatGPT'),
                                {}, root, root / 'profile', '', [])
            self.assertEqual((target / 'adapter.py').read_bytes(), b'updated')
            self.assertEqual(installed.read_bytes(), original)

    def test_backend_uses_safe_current_release_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            exe = home / 'ChatGPT'
            bundled = home / 'resources/codex'
            daemon = home / '.codex/packages/app-server-daemon'
            active = daemon / 'releases/0.179.0-x86_64-unknown-linux-musl'
            cli = active / 'bin/codex'
            cli.parent.mkdir(parents=True)
            cli.touch(mode=0o700)
            for parent in cli.parents:
                if parent == home:
                    break
                parent.chmod(0o700)
            self.assertEqual(handoff.desktop_backend(home, exe), bundled)
            (daemon / 'current').symlink_to(active)
            self.assertEqual(handoff.desktop_backend(home, exe), cli)
            cli.chmod(0o777)
            self.assertEqual(handoff.desktop_backend(home, exe), bundled)
            (daemon / 'current').unlink()
            (daemon / 'current').symlink_to(home)
            self.assertEqual(handoff.desktop_backend(home, exe), bundled)

    def test_real_pipe_roundtrip(self):
        # Exercise the actual Chromium fd assignments via a standalone
        # process speaking the framed RPC protocol.
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / 'child'
            script.write_text("#!/usr/bin/python3\n"
                              "import json,os\n"
                              "data=b''\n"
                              "while b'\\0' not in data: data+=os.read(3,65536)\n"
                              "request=json.loads(data.split(b'\\0')[0])\n"
                              "os.write(4,json.dumps({'id':request['id'],'result':request['params']}).encode()+b'\\0')\n")
            script.chmod(0o700)
            pipe = handoff.PrivatePipe(str(script), [], os.environ)
            try:
                self.assertEqual(pipe.rpc('probe', proof='ok'), {'proof': 'ok'})
                self.assertEqual(pipe.proc.wait(2), 0)
            finally:
                pipe.close()
                if pipe.proc.poll() is None:
                    pipe.proc.kill()
                    pipe.proc.wait(2)

    def test_desktop_symlink_refused_and_key_removed_before_prepare(self):
        from configure import ConfigError
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            switch = root / 'codex-switch'
            switch.mkdir()
            foreign = root / 'foreign'
            foreign.mkdir()
            (switch / 'desktop').symlink_to(foreign, target_is_directory=True)
            app = SimpleNamespace(root=root, archive=root/'archive', secret=root/'secret',
                                  home=root, codex=root/'profile', base='https://aurelisapi.com/v1',
                                  name='UNEXPECTED_KEY')
            with patch.object(handoff, 'prepare', return_value=(True, {})) as prepare, \
                    patch.object(handoff, 'PrivatePipe') as pipe:
                with self.assertRaises(ConfigError):
                    handoff.launch(app, '/fake', [], {'UNEXPECTED_KEY':'key'}, 'key', ['gpt-6.3-astra'])
                self.assertNotIn('UNEXPECTED_KEY', prepare.call_args.args[5])
                pipe.assert_not_called()

    def test_normal_exit_during_rpc(self):
        pipe = Mock()
        pipe.proc.poll.return_value = None
        pipe.proc.wait.return_value = 0
        pipe.rpc.side_effect = BrokenPipeError
        self.assertEqual(handoff.serve(pipe, 'script'), 0)
        pipe.proc.terminate.assert_not_called()
        pipe.close.assert_called_once()

    def test_window_disappears_before_attach(self):
        pipe = Mock()
        pipe.proc.poll.side_effect = [None, None, 0]
        pipe.proc.returncode = 0
        page = {'type': 'page', 'url': 'app://-/index.html', 'targetId': 'old'}
        pipe.rpc.side_effect = [
            {'targetInfos': [page]}, handoff.TargetError('Target.attachToTarget'),
            {'targetInfos': []},
        ]
        with patch.object(handoff.time, 'sleep'):
            self.assertEqual(handoff.serve(pipe, 'script'), 0)
        pipe.proc.terminate.assert_not_called()
        pipe.close.assert_called_once()

    def test_sandbox_helper_never_imports_pythonpath(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / 'hashlib.py').write_text('raise RuntimeError("unexpected import")')
            secret = folder / 'device.key'
            secret.write_text('test-device-only')
            secret.chmod(0o600)
            archive = folder / 'setup.pyz'
            build_linux.universal_archive(archive)
            cli = folder / 'resources/codex'
            cli.parent.mkdir()
            cli.touch()
            launch = folder / 'launch'
            launch.mkdir()
            with patch.object(handoff, 'official_available', return_value=True):
                _, env = handoff.prepare(
                    launch, archive, secret, 'test-device-only', str(folder / 'ChatGPT'),
                    {}, folder, folder / 'profile', 'https://aurelisapi.com/v1', ['gpt-6.3-astra'])
            import subprocess
            self.assertEqual(subprocess.check_output(
                [env['HANDOFF_READER']], env=dict(os.environ, PYTHONPATH=tmp)).strip(), b'test-device-only')

    def test_official_profile_existing(self):
        self.prepare(True)

    def test_official_profile_starts_without_aurelis_models(self):
        self.prepare(True, fresh_models=[])
        with tempfile.TemporaryDirectory() as tmp:
            reader = Path(tmp) / 'reader'
            reader.touch()
            env = dict(HANDOFF_MODELS='[]', HANDOFF_BASE=engine.UNIFIED_BASE,
                       HANDOFF_READER=str(reader))
            with patch.dict(os.environ, env, clear=True), self.assertRaises(ValueError):
                handoff.settings()

    def test_catalog_unavailable_flag_keeps_official_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = Mock(root=root, name=engine.UNIFIED_KEY_ENV, local=False)
            def prepare(folder, *args, **kwargs):
                (folder / 'picker_groups.js').write_text('/* picker */')
                return True, {'HANDOFF_MODELS': '[]'}
            with (patch.object(handoff, 'prepare', side_effect=prepare),
                  patch.object(handoff, 'PrivatePipe') as pipe,
                  patch.object(handoff, 'serve', return_value=0) as serve):
                self.assertEqual(handoff.launch(app, '/app', [], {}, 'test-device-only', ['gpt-old']), 0)
            self.assertIn('HANDOFF_MODELS', pipe.call_args.args[2])
            expression = serve.call_args.args[1]
            self.assertIn('window.__aurelisCatalogUnavailable = true;', expression)
            self.assertNotIn('window.__aurelisIsolatedPicker', expression)

    def test_authorized_upgrade_without_installer_image_block(self):
        self.prepare(True, image=False, grant=True)

    def test_stale_image_registration_cannot_restore_revoked_entitlement(self):
        self.prepare(True, image=True, grant=False)
        self.prepare(True, image=True, fresh_models=[])

    def test_official_profile_uses_verified_installed_image_tool(self):
        self.prepare(True, image=True)

    def test_api_only_profile_keeps_own_route(self):
        self.prepare(False, image=True)

    def test_image_override_respects_official_config_and_managed_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            archive = home / 'tenant/setup.pyz'
            profile = archive.parent / 'profiles/codex'
            profile.mkdir(parents=True)
            official = home / '.codex/config.toml'
            official.parent.mkdir()
            managed = profile / 'config.toml'
            expected = image_integration.settings(archive, home, 'tenant')
            raw = image_integration.render(expected)
            managed.write_text(raw)
            def environment(variable=engine.variable('tenant')):
                return handoff.image_environment(archive, home, profile, variable)

            official.write_text('developer_instructions = "keep this"\n')
            self.assertEqual(environment(), {'HANDOFF_IMAGE_MCP': json.dumps(expected)})
            self.assertEqual(environment(engine.variable('different')), {})
            official.write_text('[mcp_servers.aurelis_image]\ncommand = "custom"\n')
            self.assertEqual(environment(), {})
            official.write_text('')
            managed.write_text(raw.replace('--installed', '--reader'))
            self.assertEqual(environment(), {})


if __name__ == '__main__':
    unittest.main()
