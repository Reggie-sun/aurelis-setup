"""Unit and loopback HTTPS tests for unix_downloads, linux_apps, and macos_support."""
from __future__ import annotations

import hashlib
import http.server
import io
import os
from pathlib import Path
import shutil
import ssl
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

import linux_apps
import linux_setup
import macos_support
import unix_downloads


def _make_self_signed_cert(directory: Path) -> tuple[Path, Path]:
    cert = directory / 'cert.pem'
    key = directory / 'key.pem'
    subprocess.run(
        [
            'openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
            '-keyout', str(key), '-out', str(cert), '-days', '1',
            '-subj', '/CN=127.0.0.1',
            '-addext', 'subjectAltName=IP:127.0.0.1,DNS:localhost',
        ],
        check=True, capture_output=True, timeout=15,
    )
    return cert, key


class _HttpsFixture:
    def __init__(self, routes: dict[str, tuple[int, dict[str, str], bytes]], cert: Path, key: Path):
        self.routes = routes
        self.hits: list[str] = []
        fixture = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                fixture.hits.append(self.path)
                entry = fixture.routes.get(self.path)
                if entry is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                status, headers, body = entry
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def log_message(self, format, *args):
                return

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
        self.server.socket = ctx.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class FilenameAndValidationTests(unittest.TestCase):
    def test_sanitize_filename_rejects_traversal_and_control_chars(self):
        for bad in ('', '.', '..', 'a/b.dmg', 'a\\b.dmg', '../x.deb', 'foo..bar.deb',
                    '.hidden.dmg', 'file\x00.deb', 'file\n.deb', ' leading.deb', 'trailing.deb '):
            with self.subTest(bad=bad):
                with self.assertRaises(unix_downloads.DownloadError):
                    unix_downloads.sanitize_filename(bad)
        self.assertEqual(unix_downloads.sanitize_filename('OpenCode-1.0.deb'), 'OpenCode-1.0.deb')

    def test_non_https_and_userinfo_rejected_before_network(self):
        with tempfile.TemporaryDirectory() as td:
            for bad_url in (
                'http://persistent.oaistatic.com/a.dmg',
                'file:///etc/passwd',
                'https://user:pass@persistent.oaistatic.com/a.dmg',
                'https://evil.example.com/a.dmg',
            ):
                with self.subTest(url=bad_url):
                    with self.assertRaises(unix_downloads.DownloadError):
                        unix_downloads.download_official_installer(
                            bad_url, td, allowed_hosts={'persistent.oaistatic.com'}, filename='a.dmg',
                        )
            self.assertEqual(list(Path(td).iterdir()), [])


@unittest.skipUnless(shutil.which('openssl'), 'requires openssl for loopback TLS cert')
@unittest.skipIf(os.name == 'nt', 'OpenSSL -addext loopback cert fixture is POSIX-only')
class LoopbackHttpsDownloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._cert_dir = tempfile.TemporaryDirectory()
        cls.cert, cls.key = _make_self_signed_cert(Path(cls._cert_dir.name))
        cls.client_ctx = ssl.create_default_context(cafile=str(cls.cert))

    @classmethod
    def tearDownClass(cls):
        cls._cert_dir.cleanup()

    def test_valid_deb_download_sha256_match_and_progress(self):
        payload = b'!<arch>\ndebian-binary   ' + b'0' * 128
        digest = hashlib.sha256(payload).hexdigest()
        routes = {
            '/pkg.deb': (200, {'Content-Type': 'application/vnd.debian.binary-package',
                               'Content-Length': str(len(payload))}, payload),
        }
        seen = []
        with tempfile.TemporaryDirectory() as td, _HttpsFixture(routes, self.cert, self.key) as srv:
            out = unix_downloads.download_official_installer(
                f'https://127.0.0.1:{srv.port}/pkg.deb',
                td,
                allowed_hosts={'127.0.0.1'},
                expected_sha256=digest,
                progress=lambda done, total: seen.append((done, total)),
                ssl_context=self.client_ctx,
            )
            self.assertEqual(out.name, 'pkg.deb')
            self.assertEqual(out.read_bytes(), payload)
            self.assertTrue(seen and seen[-1] == (len(payload), len(payload)))
            self.assertEqual(list(Path(td).glob('*.part')), [])

    def test_valid_dmg_trailer_without_sha256(self):
        payload = b'\x00' * 1024 + b'koly' + b'\x00' * 508
        routes = {
            '/app.dmg': (200, {'Content-Type': 'application/octet-stream',
                               'Content-Length': str(len(payload))}, payload),
        }
        with tempfile.TemporaryDirectory() as td, _HttpsFixture(routes, self.cert, self.key) as srv:
            out = unix_downloads.download_official_installer(
                f'https://127.0.0.1:{srv.port}/app.dmg',
                td,
                allowed_hosts={'127.0.0.1'},
                kind='dmg',
                ssl_context=self.client_ctx,
            )
            self.assertEqual(out.read_bytes(), payload)

    def test_sha256_mismatch_removes_part_and_target(self):
        payload = b'!<arch>\nfake-deb-content'
        routes = {'/bad.deb': (200, {'Content-Length': str(len(payload))}, payload)}
        with tempfile.TemporaryDirectory() as td, _HttpsFixture(routes, self.cert, self.key) as srv:
            with self.assertRaisesRegex(unix_downloads.DownloadError, 'SHA-256'):
                unix_downloads.download_official_installer(
                    f'https://127.0.0.1:{srv.port}/bad.deb',
                    td,
                    allowed_hosts={'127.0.0.1'},
                    expected_sha256='0' * 64,
                    ssl_context=self.client_ctx,
                )
            self.assertEqual(list(Path(td).iterdir()), [])

    def test_redirect_to_disallowed_host_or_http_is_blocked(self):
        rogue_routes = {'/evil.deb': (200, {}, b'!<arch>\nevil')}
        with tempfile.TemporaryDirectory() as td, \
                _HttpsFixture(rogue_routes, self.cert, self.key) as rogue:
            routes = {
                '/redir-host': (302, {'Location': f'https://localhost:{rogue.port}/evil.deb'}, b''),
                '/redir-http': (302, {'Location': f'http://127.0.0.1:{rogue.port}/evil.deb'}, b''),
            }
            with _HttpsFixture(routes, self.cert, self.key) as srv:
                with self.assertRaisesRegex(unix_downloads.DownloadError, '白名单'):
                    unix_downloads.download_official_installer(
                        f'https://127.0.0.1:{srv.port}/redir-host',
                        td,
                        allowed_hosts={'127.0.0.1'},
                        filename='out.deb',
                        ssl_context=self.client_ctx,
                    )
                with self.assertRaisesRegex(unix_downloads.DownloadError, 'HTTPS'):
                    unix_downloads.download_official_installer(
                        f'https://127.0.0.1:{srv.port}/redir-http',
                        td,
                        allowed_hosts={'127.0.0.1'},
                        filename='out.deb',
                        ssl_context=self.client_ctx,
                    )
            self.assertEqual(rogue.hits, [])
            self.assertEqual(list(Path(td).iterdir()), [])

    def test_max_bytes_enforced_with_and_without_content_length(self):
        payload = b'!<arch>\n' + b'A' * 2048
        routes = {
            '/big-cl.deb': (200, {'Content-Length': str(len(payload))}, payload),
            '/big-nocl.deb': (200, {}, payload),
        }
        with tempfile.TemporaryDirectory() as td, _HttpsFixture(routes, self.cert, self.key) as srv:
            for route in ('/big-cl.deb', '/big-nocl.deb'):
                with self.subTest(route=route):
                    with self.assertRaisesRegex(unix_downloads.DownloadError, '大小'):
                        unix_downloads.download_official_installer(
                            f'https://127.0.0.1:{srv.port}{route}',
                            td,
                            allowed_hosts={'127.0.0.1'},
                            max_bytes=512,
                            filename='big.deb',
                            ssl_context=self.client_ctx,
                        )
            self.assertEqual(list(Path(td).iterdir()), [])

    def test_part_file_cleaned_up_on_keyboard_interrupt_and_callback_error(self):
        payload = b'!<arch>\n' + b'X' * 1024
        routes = {'/cb.deb': (200, {'Content-Length': str(len(payload))}, payload)}
        for exc_cls in (KeyboardInterrupt, RuntimeError):
            with self.subTest(exc=exc_cls.__name__), \
                    tempfile.TemporaryDirectory() as td, \
                    _HttpsFixture(routes, self.cert, self.key) as srv:
                def boom_progress(_done, _total):
                    raise exc_cls('interrupted')

                with self.assertRaises(exc_cls):
                    unix_downloads.download_official_installer(
                        f'https://127.0.0.1:{srv.port}/cb.deb',
                        td,
                        allowed_hosts={'127.0.0.1'},
                        progress=boom_progress,
                        ssl_context=self.client_ctx,
                    )
                self.assertEqual(list(Path(td).iterdir()), [])
        routes = {
            '/html.dmg': (200, {'Content-Type': 'text/html; charset=utf-8'}, b'<!doctype html><html>hi</html>'),
        }
        with tempfile.TemporaryDirectory() as td, _HttpsFixture(routes, self.cert, self.key) as srv:
            with self.assertRaisesRegex(unix_downloads.DownloadError, '网页'):
                unix_downloads.download_official_installer(
                    f'https://127.0.0.1:{srv.port}/html.dmg',
                    td,
                    allowed_hosts={'127.0.0.1'},
                    kind='dmg',
                    ssl_context=self.client_ctx,
                )
            self.assertEqual(list(Path(td).iterdir()), [])


class InstallerLauncherTests(unittest.TestCase):
    def test_macos_open_uses_clean_env(self):
        with tempfile.TemporaryDirectory() as td:
            dmg = Path(td) / 'Claude.dmg'
            dmg.write_bytes(b'dmg')
            runner = MagicMock(return_value=subprocess.CompletedProcess([], 0, '', ''))
            with patch.dict(os.environ, {
                'AURELIS_KEY': 'secret-should-not-leak',
                'OPENAI_API_KEY': 'sk-secret',
                'ANTHROPIC_AUTH_TOKEN': 'tok-secret',
                'HOME': td,
            }, clear=False):
                res = unix_downloads.launch_installer(dmg, platform_name='darwin', runner=runner)
            self.assertTrue(res['ok'])
            self.assertEqual(res['action'], 'open')
            cmd = runner.call_args.args[0]
            env = runner.call_args.kwargs['env']
            self.assertEqual(cmd[-1], str(dmg.resolve()))
            self.assertNotIn('AURELIS_KEY', env)
            self.assertNotIn('OPENAI_API_KEY', env)
            self.assertNotIn('ANTHROPIC_AUTH_TOKEN', env)

    def test_macos_brew_install_cask_clean_env_and_validation(self):
        with tempfile.TemporaryDirectory() as td:
            fake_brew = Path(td) / 'brew'
            fake_brew.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
            fake_brew.chmod(0o755)
            runner = MagicMock(return_value=subprocess.CompletedProcess([], 0, '', ''))
            with self.assertRaises(unix_downloads.DownloadError):
                unix_downloads.brew_install_cask('--evil', runner=runner, brew_path=fake_brew)
            with patch.dict(os.environ, {'AURELIS_KEY': 'secret', 'ANTHROPIC_API_KEY': 'secret'}, clear=False):
                res = unix_downloads.brew_install_cask('claude', runner=runner, brew_path=fake_brew)
            self.assertTrue(res['ok'])
            self.assertEqual(runner.call_args.args[0], [str(fake_brew), 'install', '--cask', 'claude'])
            env = runner.call_args.kwargs['env']
            self.assertNotIn('AURELIS_KEY', env)
            self.assertNotIn('ANTHROPIC_API_KEY', env)
            self.assertEqual(env['HOMEBREW_NO_AUTO_UPDATE'], '1')

    def test_find_homebrew_checks_official_paths(self):
        with tempfile.TemporaryDirectory() as td:
            arm_brew = Path(td) / 'opt-brew'
            arm_brew.write_text('#!/bin/sh\n', encoding='utf-8')
            arm_brew.chmod(0o755)
            self.assertEqual(
                macos_support.find_homebrew(candidates=(str(Path(td) / 'missing'), str(arm_brew))),
                arm_brew,
            )
            self.assertIsNone(macos_support.find_homebrew(candidates=(str(Path(td) / 'missing'),)))

    def test_linux_deb_pkexec_and_xdg_open_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            deb = Path(td) / 'opencode.deb'
            deb.write_bytes(b'!<arch>\ndeb')
            runner = MagicMock(return_value=subprocess.CompletedProcess([], 0, '', ''))

            def which_pkexec(name, fixed=()):
                return {'pkexec': '/usr/bin/pkexec', 'apt-get': '/usr/bin/apt-get'}.get(name)

            with patch.object(unix_downloads, '_which_tool', side_effect=which_pkexec), \
                    patch.dict(os.environ, {'AURELIS_LINE_X_DEVICE_KEY': 'secret', 'DISPLAY': ':0'}, clear=False):
                res = unix_downloads.launch_installer(deb, platform_name='linux', runner=runner)
            self.assertEqual(res['action'], 'pkexec-apt')
            self.assertEqual(runner.call_args.args[0][:3], ['/usr/bin/pkexec', '/usr/bin/apt-get', 'install'])
            env = runner.call_args.kwargs['env']
            self.assertNotIn('AURELIS_LINE_X_DEVICE_KEY', env)
            self.assertEqual(env['DISPLAY'], ':0')

            def which_xdg(name, fixed=()):
                return {'xdg-open': '/usr/bin/xdg-open'}.get(name)

            with patch.object(unix_downloads, '_which_tool', side_effect=which_xdg):
                res2 = unix_downloads.launch_installer(deb, platform_name='linux', runner=runner)
            self.assertEqual(res2['action'], 'xdg-open')
            self.assertEqual(runner.call_args.args[0], ['/usr/bin/xdg-open', str(deb.resolve())])

    @unittest.skipIf(os.name == 'nt', 'POSIX file mode bits only')
    def test_linux_appimage_chmod_and_tar_extract(self):
        with tempfile.TemporaryDirectory() as td:
            appimage = Path(td) / 'Pi.AppImage'
            appimage.write_bytes(b'\x7fELF')
            appimage.chmod(0o644)
            res = unix_downloads.launch_installer(appimage, platform_name='linux')
            self.assertEqual(res['action'], 'chmod')
            self.assertEqual(stat.S_IMODE(appimage.stat().st_mode), 0o700)

            tar_path = Path(td) / 'tool.tar.gz'
            with tarfile.open(tar_path, 'w:gz') as tf:
                data = b'hello'
                info = tarfile.TarInfo('bin/tool')
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            out_dir = Path(td) / 'extracted'
            res_tar = unix_downloads.launch_installer(tar_path, platform_name='linux', extract_dir=out_dir)
            self.assertEqual(res_tar['action'], 'extract')
            self.assertEqual((out_dir / 'bin/tool').read_bytes(), b'hello')


class LinuxAppsAndSetupIntegrationTests(unittest.TestCase):
    def test_claude_gpt_installable_on_linux_and_macos(self):
        self.assertEqual(linux_apps.APPS['claude-gpt'].package, '@anthropic-ai/claude-code@2.1.357')
        self.assertEqual(linux_apps.CLI_BINARIES['claude-gpt'], 'claude')
        for plat, mach in (('linux', 'x86_64'), ('darwin', 'arm64')):
            with patch.object(linux_apps.sys, 'platform', plat), \
                    patch.object(linux_apps.platform, 'machine', return_value=mach):
                self.assertTrue(linux_apps.can_install('claude-gpt'))

    @unittest.skipIf(os.name == 'nt', 'POSIX install_cli requires os.getuid and executable mode bits')
    def test_install_cli_uses_claude_binary_name_for_claude_gpt(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            linux_apps._install_root(home)
            linux_apps.runtime_bin(home).mkdir(parents=True)

            def fake_run(cmd, **_kwargs):
                if '--prefix' in cmd:
                    prefix = Path(cmd[cmd.index('--prefix') + 1])
                    binary = prefix / 'bin/claude'
                    binary.parent.mkdir(parents=True, exist_ok=True)
                    binary.write_text('#!/bin/sh\necho 2.1.357\n', encoding='utf-8')
                    binary.chmod(0o755)
                return subprocess.CompletedProcess(cmd, 0, '', '')

            with patch.object(linux_apps.platform, 'machine', return_value='x86_64'), \
                    patch.object(linux_apps.subprocess, 'run', side_effect=fake_run):
                installed = linux_apps.install_cli(home, 'claude-gpt')
            self.assertTrue(installed.endswith('/claude-gpt/bin/claude'))
            self.assertTrue(Path(installed).is_file())

    def test_honest_unavailable_reasons_and_pi_hash_preserved(self):
        self.assertEqual(
            linux_apps.PI_DESKTOP_HASH,
            '75a67c270b6022fc0a991e555bb3b5fea54dee0e0d7edf3cdb1ece7549a1635d',
        )
        self.assertIn('Claude Code CLI', unix_downloads.unavailable_reason('claude-desktop', platform_name='linux'))
        self.assertIn('Linux', unix_downloads.unavailable_reason('workbuddy', platform_name='linux'))
        self.assertIn('x86_64', unix_downloads.unavailable_reason('pi-desktop', platform_name='linux', machine='aarch64'))
        self.assertTrue(unix_downloads.can_auto_download('opencode-desktop', platform_name='linux', machine='x86_64'))
        self.assertTrue(unix_downloads.can_auto_download('chatgpt', platform_name='darwin', machine='arm64'))
        self.assertTrue(unix_downloads.can_auto_download('claude-desktop', platform_name='darwin', machine='arm64'))

    def test_egress_tz_helper_cli_dispatch(self):
        handler = MagicMock(return_value=0)
        with patch.object(sys, 'argv', ['setup.pyz', '--egress-tz-helper', '17999', 'America/Los_Angeles', 'en-US', '123']), \
                patch.dict(sys.modules, {'egress_setup': MagicMock(handle_egress_tz_helper_cli=handler)}):
            rc = linux_setup.main('unified', None, {}, unified=True)
        self.assertEqual(rc, 0)
        handler.assert_called_once_with(['17999', 'America/Los_Angeles', 'en-US', '123'])

        with patch.object(sys, 'argv', ['setup.pyz', '--egress-tz-helper', 'only-one-arg']):
            self.assertEqual(linux_setup.main('unified', None, {}, unified=True), 2)

        flag_args = ['--port', '17999', '--tz', 'America/Los_Angeles', '--locale', 'en-US', '--browser-pid', '1234', '--wait-timeout', '5.0']
        flag_handler = MagicMock(return_value=0)
        with patch.object(sys, 'argv', ['setup.pyz', '--egress-tz-helper', *flag_args]), \
                patch.dict(sys.modules, {'egress_setup': MagicMock(handle_egress_tz_helper_cli=flag_handler)}):
            rc = linux_setup.main('unified', None, {}, unified=True)
        self.assertEqual(rc, 0)
        flag_handler.assert_called_once_with(flag_args)

        direct_main = MagicMock(return_value=0)
        with patch.object(sys, 'argv', ['setup.pyz', '--egress-tz-helper', *flag_args]), \
                patch.dict(sys.modules, {
                    'egress_setup': MagicMock(handle_egress_tz_helper_cli=None),
                    'egress_tz_helper': MagicMock(main=direct_main),
                }):
            rc = linux_setup.main('unified', None, {}, unified=True)
        self.assertEqual(rc, 0)
        direct_main.assert_called_once_with(flag_args)

        import launcher
        import unified_access
        ua_handler = MagicMock(return_value=0)
        with patch.object(sys, 'argv', ['setup.pyz', '--egress-tz-helper', '--port', '17999', '--tz', 'America/Los_Angeles']), \
                patch.dict(sys.modules, {'egress_setup': MagicMock(handle_egress_tz_helper_cli=ua_handler)}):
            self.assertEqual(unified_access.run('', windows=False), 0)
        ua_handler.assert_called_once_with(['--port', '17999', '--tz', 'America/Los_Angeles'])

        ln_handler = MagicMock(return_value=0)
        with patch.object(sys, 'argv', ['setup.pyz', '--egress-tz-helper', '--port', '17999', '--tz', 'America/Los_Angeles']), \
                patch.object(launcher.os, 'name', 'nt'), \
                patch.dict(sys.modules, {'egress_setup': MagicMock(handle_egress_tz_helper_cli=ln_handler)}):
            self.assertEqual(launcher.main('demo', False, {}), 0)
        ln_handler.assert_called_once_with(['--port', '17999', '--tz', 'America/Los_Angeles'])

    def test_bundles_include_egress_tz_helper_and_unix_downloads(self):
        import zipfile
        import build_linux
        import build_macos
        import build_windows
        with tempfile.TemporaryDirectory() as td:
            lin_pyz = build_linux.universal_archive(Path(td) / 'lin.pyz')
            mac_pyz = build_macos.universal_archive(Path(td) / 'mac.pyz')
            win_pyz = Path(td) / 'win.pyz'
            build_windows.make_application(win_pyz, universal=True)
            for pyz, required in (
                (lin_pyz, ('egress_tz_helper.py', 'unix_downloads.py')),
                (mac_pyz, ('egress_tz_helper.py', 'unix_downloads.py')),
                (win_pyz, ('egress_tz_helper.py',)),
            ):
                with zipfile.ZipFile(pyz) as zf:
                    names = set(zf.namelist())
                    for mod in required:
                        self.assertIn(mod, names)
                    self.assertIn('--egress-tz-helper', zf.read('__main__.py').decode('utf-8'))


if __name__ == '__main__':
    unittest.main()
