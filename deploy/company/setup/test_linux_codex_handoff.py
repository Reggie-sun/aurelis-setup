"""The installed Linux app uses real shared assets and selects routes safely."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

import build_linux
import linux_codex_handoff as handoff


class LinuxHandoffTests(unittest.TestCase):
    def prepare(self, official):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            secret = root / 'device.key'
            secret.write_text('test-device-only')
            secret.chmod(0o600)
            archive = root / 'setup.pyz'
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
            env = dict(CODEX_HOME=str(root / 'wrong-profile'), HANDOFF_MODELS='wrong',
                       AURELIS_API_KEY='unrelated', OPENAI_API_KEY='unrelated')
            with patch.object(handoff, 'official_available', return_value=official):
                actual, output = handoff.prepare(
                    folder, archive, secret, 'test-device-only', str(root / 'ChatGPT'),
                    env, root, profile, 'https://aurelisapi.com/connect/trial/v1', ['gpt-6.3-astra'])
            self.assertEqual(actual, official)
            self.assertNotIn('OPENAI_API_KEY', output)
            self.assertNotIn('AURELIS_API_KEY', output)
            for asset in handoff.ASSETS:
                self.assertTrue((folder / asset).is_file())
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
                self.assertEqual(models, ['gpt-6.3-astra'])
                self.assertIn('requires_openai_auth=false', config)
                self.assertIn('request_max_retries=0', config)
            else:
                self.assertEqual(output['CODEX_HOME'], str(profile))
                self.assertNotIn('HANDOFF_MODELS', output)
                self.assertNotIn('CODEX_CLI_PATH', output)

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

    def test_api_only_profile_keeps_own_route(self):
        self.prepare(False)


if __name__ == '__main__':
    unittest.main()
