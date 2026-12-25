"""Unit tests for macOS (Apple Silicon arm64) support across AURELIS-Setup."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import plistlib
import stat
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
import zipfile

import aurelis_image
import assistant_update
import build_macos
import claude_local
import client_scan
import clock_sync
import codex_handoff_catalog
import coexist
import egress_browser
import egress_clients
import egress_core
import egress_interface
import engine
import linux_agy
import linux_apps
import linux_chatgpt
import linux_codex_handoff
import linux_continue
import linux_profiles
import linux_sandbox
import macos_support
import newmax_profile
import onboarding
import ui_theme


def _cp(stdout='', stderr='', returncode=0):
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)


class MacOSSupportTests(unittest.TestCase):
    def test_is_macos(self):
        self.assertTrue(macos_support.is_macos(os_name='posix', sys_platform='darwin'))
        self.assertFalse(macos_support.is_macos(os_name='posix', sys_platform='linux'))
        self.assertFalse(macos_support.is_macos(os_name='nt', sys_platform='darwin'))

    def test_paths(self):
        home = Path('/Users/tester')
        self.assertEqual(macos_support.app_support_dir(home), home / 'Library/Application Support/AURELIS')
        self.assertEqual(macos_support.managed_apps_dir(home), home / 'Applications/AURELIS')
        self.assertEqual(macos_support.logs_dir(home), home / 'Library/Logs/AURELIS')

    def test_hardware_uuid_parsing_and_rejection(self):
        valid = '  "IOPlatformUUID" = "EBF47430-9D3C-5A0F-A12D-3F427C720ED8"\n'
        self.assertEqual(
            macos_support.hardware_uuid(runner=lambda *a, **k: _cp(valid)),
            'ebf47430-9d3c-5a0f-a12d-3f427c720ed8',
        )
        self.assertIsNone(macos_support.hardware_uuid(runner=lambda *a, **k: _cp('"IOPlatformUUID" = "not-a-uuid"')))
        self.assertIsNone(macos_support.hardware_uuid(runner=lambda *a, **k: _cp('', returncode=1)))

    @unittest.skipUnless(os.name == 'posix', 'POSIX only')
    def test_command_script_and_open_in_terminal(self):
        captured = []
        with tempfile.TemporaryDirectory() as td:
            script = macos_support.open_in_terminal(
                ['/opt/bin/cli', 'arg with space', '$(nope)'],
                cwd=Path('/tmp/my project'),
                env={'AURELIS_TEST': 'hello world', 'BAD-KEY': 'ignored'},
                title='AURELIS test',
                script_dir=Path(td),
                runner=lambda cmd, **kw: captured.append(cmd),
            )
            mode = stat.S_IMODE(script.stat().st_mode)
            self.assertEqual(mode, 0o700)
            body = script.read_text(encoding='utf-8')
            self.assertIn('rm -f -- "$0"', body)
            self.assertIn("cd '/tmp/my project'", body)
            self.assertIn("export AURELIS_TEST='hello world'", body)
            self.assertIn('export PYTHONDONTWRITEBYTECODE=1', body)
            self.assertNotIn('BAD-KEY', body)
            self.assertIn("'$(nope)'", body)
            self.assertEqual(captured, [['/usr/bin/open', '-a', 'Terminal', str(script)]])

    def test_command_script_bytes_pythondontwritebytecode_default_and_override(self):
        default_script = macos_support.command_script_bytes(['/usr/bin/python3', '-m', 'foo']).decode('utf-8')
        self.assertIn('export PYTHONDONTWRITEBYTECODE=1', default_script)
        override_script = macos_support.command_script_bytes(
            ['/usr/bin/python3', '-m', 'foo'],
            env={'PYTHONDONTWRITEBYTECODE': '0', 'OTHER': 'ok'},
        ).decode('utf-8')
        self.assertIn('export PYTHONDONTWRITEBYTECODE=0', override_script)
        self.assertNotIn('export PYTHONDONTWRITEBYTECODE=1', override_script)
        self.assertIn('export OTHER=ok', override_script)

    def test_app_bundle_launcher_create_and_remove(self):
        with tempfile.TemporaryDirectory() as td:
            bundle = Path(td) / 'AURELIS Test.app'
            icns = Path(td) / 'icon.icns'
            macos_support.build_icns(None, icns)
            digest = macos_support.write_app_bundle_launcher(
                bundle,
                title='AURELIS Test',
                bundle_id='com.aurelisapi.test',
                exec_argv=['/usr/bin/env', 'echo', 'ok'],
                icon_icns=icns,
                terminal=True,
            )
            self.assertEqual(len(digest), 64)
            plist = plistlib.loads((bundle / 'Contents/Info.plist').read_bytes())
            self.assertEqual(plist['CFBundleIdentifier'], 'com.aurelisapi.test')
            self.assertEqual(plist['CFBundleIconFile'], 'aurelis')
            self.assertTrue((bundle / 'Contents/Resources/aurelis.icns').is_file())
            self.assertTrue((bundle / 'Contents/Resources/run.command').is_file())
            self.assertEqual(
                hashlib.sha256((bundle / 'Contents/MacOS/launcher').read_bytes()).hexdigest(),
                digest,
            )
            self.assertTrue(macos_support.remove_app_bundle(bundle))
            self.assertFalse(bundle.exists())

    def test_detect_macos_apps(self):
        with tempfile.TemporaryDirectory() as td:
            apps = Path(td) / 'Applications'
            for rel in (
                'ChatGPT.app/Contents/MacOS/ChatGPT',
                'Antigravity.app/Contents/MacOS/Antigravity',
                'Claude.app/Contents/MacOS/Claude',
                'OpenCode.app/Contents/MacOS/OpenCode',
                'NewMax.app/Contents/MacOS/NewMax',
                'Pi Desktop.app/Contents/MacOS/Pi Desktop',
                'Visual Studio Code.app/Contents/Resources/app/bin/code',
                'CC Switch.app/Contents/MacOS/cc-switch',
            ):
                target = apps / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b'#!/bin/sh\n')
                target.chmod(0o755)
            found = macos_support.detect_macos_apps(roots=(apps,))
            self.assertEqual(
                set(found),
                {'chatgpt', 'agy-desktop', 'claude-desktop', 'opencode-desktop',
                 'newmax', 'pi-desktop', 'continue-gpt', 'cc-switch'},
            )

    def test_read_apply_restore_macos_system_proxy_preserves_pac(self):
        scutil_out = """<dictionary> {
  ExceptionsList : <array> {
    0 : *.local
    1 : 169.254/16
  }
  HTTPEnable : 0
  ProxyAutoConfigEnable : 1
  ProxyAutoConfigURLString : http://127.0.0.1:17985/ai-v2.pac
}
"""
        read_res = macos_support.read_macos_system_proxy(runner=lambda *a, **k: _cp(scutil_out))
        self.assertFalse(read_res['enabled'])
        self.assertTrue(read_res['pac_enabled'])
        self.assertEqual(read_res['pac_url'], 'http://127.0.0.1:17985/ai-v2.pac')
        self.assertEqual(read_res['proxy_override'], '*.local,169.254/16')

        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            cmd = argv[1:]
            if cmd == ['-listallnetworkservices']:
                return _cp('An asterisk (*)...\n*Disabled\nEthernet\nThunderbolt Bridge\nWi-Fi\nTailscale\n')
            if cmd == ['-listallhardwareports']:
                return _cp('Hardware Port: Wi-Fi\nDevice: en0\n\nHardware Port: Ethernet\nDevice: en1\n')
            if argv[0] == '/sbin/route':
                return _cp('   interface: en0\n')
            if cmd == ['-getwebproxy', 'Wi-Fi']:
                return _cp('Enabled: No\nServer: \nPort: 0\n')
            if cmd == ['-getsecurewebproxy', 'Wi-Fi']:
                return _cp('Enabled: No\nServer: \nPort: 0\n')
            if cmd == ['-getautoproxyurl', 'Wi-Fi']:
                return _cp('URL: http://127.0.0.1:17985/ai-v2.pac\nEnabled: Yes\n')
            if cmd == ['-getproxybypassdomains', 'Wi-Fi']:
                return _cp('*.local\n169.254/16\n')
            return _cp('')

        applied = macos_support.apply_macos_system_proxy(17890, ['aurelisapi.com'], runner=fake_run)
        self.assertTrue(applied['applied'])
        self.assertEqual(applied['services'], ['Wi-Fi'])
        self.assertEqual(applied['snapshot']['services']['Wi-Fi']['autoproxy'], {
            'enabled': True, 'url': 'http://127.0.0.1:17985/ai-v2.pac',
        })
        self.assertTrue(macos_support.is_aurelis_macos_proxy_snapshot({
            'services': {'Wi-Fi': {'webproxy': {'enabled': True, 'server': '127.0.0.1', 'port': 17890}}}
        }, {17890}))
        calls.clear()
        self.assertTrue(macos_support.restore_macos_system_proxy(applied, runner=fake_run))
        self.assertIn(['/usr/sbin/networksetup', '-setautoproxyurl', 'Wi-Fi', 'http://127.0.0.1:17985/ai-v2.pac'], calls)
        self.assertIn(['/usr/sbin/networksetup', '-setautoproxystate', 'Wi-Fi', 'on'], calls)
        self.assertIn(['/usr/sbin/networksetup', '-setproxybypassdomains', 'Wi-Fi', '*.local', '169.254/16'], calls)

    def test_lsof_owner_and_darwin_uplink(self):
        pid, name = macos_support.find_loopback_port_owner_macos(
            7890, runner=lambda *a, **k: _cp('p4321\ncmihomo\n'),
        )
        self.assertEqual((pid, name), (4321, 'mihomo'))

        def fake_route(argv, **kw):
            if argv[0] == '/sbin/route':
                return _cp('   interface: utun4\n')
            return _cp('Hardware Port: Wi-Fi\nDevice: en0\n\nHardware Port: Ethernet\nDevice: en1\n')

        self.assertEqual(macos_support.darwin_uplink('1.2.3.4', runner=fake_route), 'en1')
        self.assertIsNone(macos_support.darwin_uplink('1.2.3.4', runner=lambda *a, **k: _cp('   interface: en0\n')))

    @unittest.skipUnless(os.name == 'posix', 'POSIX only')
    def test_launch_agent_lifecycle(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            agents = home / 'Library/LaunchAgents'
            res = macos_support.install_launch_agent(
                'acme', archive_path=home / 'setup.pyz', home=home,
                python_executable='/usr/bin/python3', launch_agents_dir=agents,
            )
            self.assertTrue(res['installed'])
            plist_path = Path(res['path'])
            data = plistlib.loads(plist_path.read_bytes())
            self.assertEqual(data['Label'], 'com.aurelisapi.egress.acme')
            self.assertEqual(data['EnvironmentVariables'], {'PYTHONDONTWRITEBYTECODE': '1'})
            self.assertTrue(data['RunAtLoad'])
            self.assertIn('--egress-ensure', data['ProgramArguments'])
            self.assertEqual(macos_support.remove_all_launch_agents(home=home, launch_agents_dir=agents),
                             [plist_path.name])
            self.assertFalse(plist_path.exists())

    @unittest.skipUnless(os.name == 'posix', 'POSIX only')
    def test_sync_clock_macos_non_root_and_root(self):
        before = {'ok': True, 'skewed': True}
        with patch('macos_support.os.geteuid', return_value=501):
            res = macos_support.sync_clock_macos(before, lambda: before)
        self.assertFalse(res['ok'])
        self.assertIn('日期与时间', res['detail'])

        with patch('macos_support.os.geteuid', return_value=0):
            res = macos_support.sync_clock_macos(
                before, lambda: {'ok': True, 'skewed': False},
                runner=lambda *a, **k: _cp(''), sleep_fn=lambda _: None,
            )
        self.assertTrue(res['ok'])
        self.assertEqual(res['method'], 'sntp')

    def test_build_icns_fallback_header(self):
        with tempfile.TemporaryDirectory() as td:
            out = macos_support.build_icns(None, Path(td) / 'aurelis.icns')
            raw = out.read_bytes()
            self.assertEqual(raw[:4], b'icns')
            self.assertEqual(struct.unpack('>I', raw[4:8])[0], len(raw))

    def test_mouse_wheel_units(self):
        self.assertEqual(macos_support.mouse_wheel_units(SimpleNamespace(num=4, delta=0)), -3)
        self.assertEqual(macos_support.mouse_wheel_units(SimpleNamespace(num=5, delta=0)), 3)
        self.assertEqual(macos_support.mouse_wheel_units(SimpleNamespace(num=0, delta=-2), sys_platform='darwin'), 2)
        self.assertEqual(macos_support.mouse_wheel_units(SimpleNamespace(num=0, delta=3), sys_platform='darwin'), -3)
        self.assertEqual(macos_support.mouse_wheel_units(SimpleNamespace(num=0, delta=-240), sys_platform='linux'), 2)


class CrossModuleMacOSTests(unittest.TestCase):
    def test_pinned_mihomo_darwin_assets(self):
        arm = egress_core.pinned_mihomo_asset(os_name='posix', machine='arm64', sys_platform='darwin')
        x64 = egress_core.pinned_mihomo_asset(os_name='posix', machine='x86_64', sys_platform='darwin')
        self.assertEqual(arm['filename'], 'mihomo-darwin-arm64-v1.19.21.gz')
        self.assertEqual(arm['sha256'], '044dc61263cd810436862e19e6616fbacf7106c666ccc805ce8f0f6fbd0e178b')
        self.assertEqual(x64['filename'], 'mihomo-darwin-amd64-compatible-v1.19.21.gz')
        self.assertEqual(x64['sha256'], '0dfca885eb27c25812faa4acca2279d2d7223c9a6c51070245a4b9aba002107e')

    def test_linux_apps_darwin_support(self):
        with patch.object(linux_apps.sys, 'platform', 'darwin'), \
             patch.object(linux_apps.platform, 'machine', return_value='arm64'), \
             patch.object(linux_agy.platform, 'system', return_value='Darwin'), \
             patch.object(linux_agy.platform, 'machine', return_value='arm64'):
            self.assertTrue(linux_apps.supported_machine())
            self.assertTrue(linux_apps.can_install('pi'))
            self.assertTrue(linux_apps.can_install('codex'))
            self.assertTrue(linux_apps.can_install('opencode'))
            self.assertTrue(linux_apps.can_install('dsh'))
            self.assertTrue(linux_apps.can_install('gemini'))
            self.assertTrue(linux_apps.can_install('agy'))
            self.assertFalse(linux_apps.can_install('pi-desktop'))
            self.assertFalse(linux_apps.can_install('chatgpt'))

    def test_codex_handoff_darwin_backends_and_catalog(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            app_root = home / 'Applications/ChatGPT.app/Contents'
            exe = app_root / 'MacOS/ChatGPT'
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b'\xcf\xfa\xed\xfe')
            codex_app = app_root / 'Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex'
            codex_bin = app_root / 'Resources/codex-cli/bin/codex'
            codex_alt = app_root / 'Resources/codex'
            with patch.object(linux_codex_handoff.sys, 'platform', 'darwin'):
                codex_alt.parent.mkdir(parents=True, exist_ok=True)
                codex_alt.write_bytes(b'x')
                self.assertEqual(linux_codex_handoff.desktop_backend(home, exe), codex_alt.resolve())
                codex_bin.parent.mkdir(parents=True, exist_ok=True)
                codex_bin.write_bytes(b'x')
                self.assertEqual(linux_codex_handoff.desktop_backend(home, exe), codex_bin.resolve())
                codex_app.parent.mkdir(parents=True, exist_ok=True)
                codex_app.write_bytes(b'x')
                self.assertEqual(linux_codex_handoff.desktop_backend(home, exe), codex_app.resolve())

        def fake_fetch(path, key=None):
            if path == '/v1/models':
                return {'object': 'list', 'data': [
                    {'id': 'gpt-6.3-astra', 'supported_endpoint_types': ['openai-response']},
                ]}
            raise AssertionError(f'unexpected fetch {path}')

        models, img = codex_handoff_catalog.refresh_capabilities(
            engine.UNIFIED_BASE, codex_handoff_catalog.PERSONAL_VARIABLE,
            'sk-' + 'a' * 48, platform='macos', fetch=fake_fetch,
        )
        self.assertEqual(models, ['gpt-6.3-astra'])
        self.assertFalse(img)

    def test_claude_desktop_macos_paths_and_home_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            root = home / 'profiles'
            with patch.object(coexist.sys, 'platform', 'darwin'), \
                 patch.object(linux_profiles.sys, 'platform', 'darwin'):
                self.assertEqual(
                    coexist.linux_claude_desktop_global_dir(home),
                    home / 'Library/Application Support/Claude-3p/configLibrary',
                )
                cfg, meta, helper = linux_profiles.claude_desktop_files(root)
                self.assertEqual(
                    cfg.parent,
                    root / 'claude-desktop/Library/Application Support/Claude-3p/configLibrary',
                )
                self.assertEqual(meta.parent, cfg.parent)
                self.assertEqual(helper, root / 'claude-desktop/credential-helper.sh')
                env, args = linux_profiles.launch(
                    root, 'claude-desktop', engine.UNIFIED_BASE, ['claude-sonnet-4-5'],
                    engine.UNIFIED_KEY_ENV, 'sk-' + 'b' * 48, unified=True,
                )
                self.assertNotIn('HOME', env)
                self.assertEqual(
                    args,
                    ['--user-data-dir=' + str(root / 'claude-desktop' / 'Library' / 'Application Support' / 'Claude-3p')],
                )

    def test_opencode_desktop_sidecar_darwin(self):
        with tempfile.TemporaryDirectory() as td:
            app_contents = Path(td) / 'OpenCode.app/Contents'
            exe = app_contents / 'MacOS/OpenCode'
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b'#!/bin/sh\n')
            res_cli = app_contents / 'Resources/opencode-cli'
            res_macos_cli = app_contents / 'Resources/MacOS/opencode-cli'
            res_cli.parent.mkdir(parents=True, exist_ok=True)
            res_cli.write_bytes(b'#!/bin/sh\n')
            res_cli.chmod(0o755)
            with patch.object(linux_profiles.sys, 'platform', 'darwin'):
                self.assertEqual(linux_profiles.opencode_desktop_sidecar(exe), res_cli)
                res_macos_cli.parent.mkdir(parents=True, exist_ok=True)
                res_macos_cli.write_bytes(b'#!/bin/sh\n')
                res_macos_cli.chmod(0o755)
                self.assertEqual(linux_profiles.opencode_desktop_sidecar(exe), res_macos_cli)

    def test_linux_agy_darwin_archives_and_support(self):
        self.assertIn('arm64', linux_agy.DARWIN_ARCHIVES)
        self.assertIn('x86_64', linux_agy.DARWIN_ARCHIVES)
        self.assertEqual(linux_agy.DARWIN_ARCHIVES['arm64'][2],
                         '3efb2d78bd8f0d22fa8114b04c915b242511fe7c857ebba16ab70a7126fa5ad8')
        with patch.object(linux_agy.platform, 'system', return_value='Darwin'), \
             patch.object(linux_agy.platform, 'machine', return_value='arm64'):
            self.assertTrue(linux_agy.supported())
        with patch.object(linux_agy.platform, 'system', return_value='Darwin'), \
             patch.object(linux_agy.platform, 'machine', return_value='x86_64'):
            self.assertTrue(linux_agy.supported())
        with patch.object(linux_agy.platform, 'system', return_value='Darwin'), \
             patch.object(linux_agy.platform, 'machine', return_value='ppc64'):
            self.assertFalse(linux_agy.supported())

    def test_linux_continue_darwin_extension_and_macho(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            ext = home / '.vscode/extensions/continue.continue-2.0.0-darwin-arm64'
            ext.mkdir(parents=True)
            (ext / 'package.json').write_text(
                '{"publisher":"Continue","name":"continue","version":"2.0.0"}', encoding='utf-8',
            )
            vscode = home / 'Applications/Visual Studio Code.app/Contents'
            cli = vscode / 'Resources/app/bin/code'
            cli.parent.mkdir(parents=True)
            cli.write_bytes(b'#!/bin/sh\n')
            cli.chmod(0o755)
            electron = vscode / 'MacOS/Electron'
            electron.parent.mkdir(parents=True)
            electron.write_bytes(b'\xcf\xfa\xed\xfe' + b'\x00' * 16)
            electron.chmod(0o755)
            with patch.object(linux_continue.sys, 'platform', 'darwin'):
                self.assertEqual(linux_continue.extension(home), ext)
                self.assertEqual(linux_continue.editor_command(cli), str(electron.resolve()))
                electron.write_bytes(b'\x7fELF' + b'\x00' * 16)
                self.assertIsNone(linux_continue.editor_command(cli))

    @unittest.skipUnless(os.name == 'posix', 'POSIX only')
    def test_aurelis_image_canonicalize_macos_system_root(self):
        with patch.object(aurelis_image.sys, 'platform', 'darwin'), \
             patch.object(Path, 'is_symlink', return_value=True), \
             patch.object(aurelis_image.os, 'readlink', return_value='private/tmp'):
            self.assertEqual(
                aurelis_image._canonicalize_macos_system_root(Path('/tmp/work')),
                Path('/private/tmp/work'),
            )
        with patch.object(aurelis_image.sys, 'platform', 'darwin'), \
             patch.object(Path, 'is_symlink', return_value=True), \
             patch.object(aurelis_image.os, 'readlink', return_value='evil/path'):
            self.assertEqual(
                aurelis_image._canonicalize_macos_system_root(Path('/tmp/work')),
                Path('/tmp/work'),
            )
        with patch.object(aurelis_image.sys, 'platform', 'linux'):
            self.assertEqual(
                aurelis_image._canonicalize_macos_system_root(Path('/tmp/work')),
                Path('/tmp/work'),
            )

    def test_linux_chatgpt_blocker_and_apps_urls_darwin(self):
        import importlib
        with patch.object(linux_chatgpt.sys, 'platform', 'darwin'):
            msg = linux_chatgpt.install_blocker()
            self.assertIn('macOS', msg)
            self.assertNotIn('Ubuntu', msg)
        try:
            with patch.object(sys, 'platform', 'darwin'):
                importlib.reload(linux_apps)
                self.assertEqual(linux_apps.APPS['chatgpt'].url, 'https://chatgpt.com/download')
                self.assertEqual(linux_apps.APPS['agy-desktop'].url, 'https://antigravity.google/download')
        finally:
            importlib.reload(linux_apps)

    def test_linux_sandbox_noop_on_darwin(self):
        with patch.object(linux_sandbox.sys, 'platform', 'darwin'):
            self.assertEqual(linux_sandbox.problem(), '')

    def test_ui_theme_darwin_fonts_and_cmd_a(self):
        with patch.object(ui_theme.sys, 'platform', 'darwin'), patch.object(ui_theme.os, 'name', 'posix'):
            self.assertEqual(ui_theme.font_family(), 'PingFang SC')
            self.assertEqual(ui_theme.mono_family(), 'Menlo')
            entry = MagicMock()
            ui_theme.bind_authorization_select_all(entry)
            bound = [call.args[0] for call in entry.bind.call_args_list]
            self.assertIn('<Command-a>', bound)
            self.assertIn('<Command-A>', bound)

    def test_onboarding_device_and_wire_platform_on_darwin(self):
        with patch.object(onboarding.sys, 'platform', 'darwin'), \
             patch.object(macos_support, 'hardware_uuid', return_value='ebf47430-9d3c-5a0f-a12d-3f427c720ed8'):
            dev = onboarding._device()
            self.assertEqual(len(dev), 64)
        sent = {}

        class FakeResp:
            status = 200
            def read(self, n):
                return b'{"action":"rescan"}'

        class FakeConn:
            def request(self, method, path, body=None, headers=None):
                sent['body'] = body
            def getresponse(self):
                return FakeResp()
            def close(self):
                pass

        with patch.object(onboarding.engine, 'connect_for_post', return_value=FakeConn()), \
             patch.object(onboarding, '_device', return_value='a' * 64):
            choice = onboarding._choose(dict(platform='macos', stage='detect', client_count=0, has_node=True, has_npm=True))
        self.assertEqual(choice, 'rescan')
        self.assertIn(b'"platform": "linux"', sent['body'])

    def test_build_macos_universal_archive_contents(self):
        with tempfile.TemporaryDirectory() as td:
            pyz = build_macos.universal_archive(Path(td) / 'setup.pyz')
            self.assertTrue(pyz.is_file())
            with zipfile.ZipFile(pyz) as zf:
                names = set(zf.namelist())
                for required in (
                    '__main__.py', 'macos_support.py', 'ca-roots.pem',
                    'claude-local.zip', 'assistant_update.py', 'portal_release.py',
                    'assistant-update.pem', 'assistant-update.xml',
                    'codex_handoff/adapter.py', 'linux_pi_observation.mjs',
                    'aurelis_web_search_mcp.py', 'workbuddy_profile.py', 'workbuddy_session.py',
                    'egress_tz_helper.py', 'unix_downloads.py',
                ):
                    self.assertIn(required, names)
                with zipfile.ZipFile(zf.open('claude-local.zip')) as local:
                    self.assertIn('arm64/ccam', local.namelist())
                    self.assertIn('amd64/ccam', local.namelist())
                    self.assertIn('ccam-board/server.py', local.namelist())

    def test_macos_parity_workbuddy_opencode_continue_claude_app_center(self):
        import app_center
        import workbuddy_profile
        import egress_profile

        self.assertEqual(egress_profile.ROUTING_REVISION, 4)
        self.assertIn('workbuddy', app_center._PURPOSE)
        self.assertIn('workbuddy', app_center._DESKTOP)

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            wb_bin = home / 'Applications/WorkBuddy.app/Contents/MacOS/WorkBuddy'
            wb_bin.parent.mkdir(parents=True)
            wb_bin.write_bytes(b'#!/bin/sh\nexit 0\n')
            wb_bin.chmod(0o755)
            wb_roots = (home / 'Applications',)
            detected = macos_support.detect_macos_apps(home, roots=wb_roots)
            self.assertEqual(detected.get('workbuddy'), wb_bin)
            self.assertEqual(workbuddy_profile.find_macos(home, roots=wb_roots), wb_bin.resolve())

            # Real signed WorkBuddy.app 5.13.2 on macOS uses Contents/MacOS/Electron.
            wb_bin.unlink()
            wb_electron = home / 'Applications/WorkBuddy.app/Contents/MacOS/Electron'
            wb_electron.write_bytes(b'#!/bin/sh\nexit 0\n')
            wb_electron.chmod(0o755)
            detected = macos_support.detect_macos_apps(home, roots=wb_roots)
            self.assertEqual(detected.get('workbuddy'), wb_electron)
            self.assertEqual(workbuddy_profile.find_macos(home, roots=wb_roots), wb_electron.resolve())

            # macOS OpenCode Desktop HTTP Cache_Data purge skips symlinks and preserves opencode.db.
            profile = home / 'opencode-desktop'
            for rel in (
                'Library/Application Support/ai.opencode.desktop/Cache/Cache_Data',
                'Library/Caches/ai.opencode.desktop/Cache/Cache_Data',
            ):
                cache = profile / rel
                cache.mkdir(parents=True)
                (cache / 'f_0001').write_bytes(b'cached')
            outside = home / 'outside.txt'
            outside.write_bytes(b'keep')
            (profile / 'Library/Caches/ai.opencode.desktop/Cache/Cache_Data/link').symlink_to(outside)
            db = profile / 'Library/Application Support/ai.opencode.desktop/opencode.db'
            db.write_bytes(b'sqlite')
            self.assertEqual(linux_profiles.purge_opencode_http_cache(profile), 2)
            self.assertTrue(outside.exists())
            self.assertTrue(db.exists())

            # macOS Continue managed_pilot recognizes .command launcher.
            state_root = home / 'state'
            uni = state_root / 'unified'
            (uni / 'profiles/continue-gpt/continue').mkdir(parents=True)
            menu = home / 'Applications/AURELIS'
            menu.mkdir(parents=True)
            roster = uni / 'clients.json'
            roster_bytes = b'{"continue-gpt": {"ids": ["gpt-6.3-astra"]}}'
            roster.write_bytes(roster_bytes)
            shortcut = menu / 'aurelis-harness-continue-gpt.command'
            shortcut_bytes = b'#!/bin/sh\n'
            shortcut.write_bytes(shortcut_bytes)
            manifest = {
                'line': 'unified',
                'files': {
                    str(roster): {'after_hash': hashlib.sha256(roster_bytes).hexdigest()},
                    str(shortcut): {'after_hash': hashlib.sha256(shortcut_bytes).hexdigest()},
                },
            }
            (uni / 'installed.json').write_text(__import__('json').dumps(manifest), encoding='utf-8')
            with patch.object(linux_continue.sys, 'platform', 'darwin'):
                self.assertTrue(linux_continue.managed_pilot(state_root, menu))

            # Claude Desktop MCP App + Web Search servers and local frame flag.
            rows = [
                {'id': 'claude-aurelis-astra', 'display_name': 'GPT-6.3 Astra', 'supported_endpoint_types': ['anthropic']},
                {'id': 'claude-aurelis-luna', 'display_name': 'GPT-5.6 Luna', 'supported_endpoint_types': ['anthropic']},
                {'id': 'gpt-image-2', 'supported_endpoint_types': ['image-generation']},
            ]
            entries, is_alias = coexist.claude_desktop_models(['claude-aurelis-astra', 'claude-aurelis-luna'], rows)
            servers, instr = coexist.claude_desktop_mcp_servers(home / 'setup.pyz', home, entries, rows, os_name='posix')
            self.assertEqual([s['name'] for s in servers], ['aurelis_image', 'aurelis_web_search'])
            self.assertIn('--claude-desktop', servers[0]['args'])
            doc = coexist.build_claude_desktop_config_doc(
                home / 'helper.sh', entries, is_alias, mcp_servers=servers, organization_instructions=instr,
            )
            self.assertTrue(doc['mcpAppLocalFrameEnabled'])
            self.assertFalse(doc['inferenceGatewayAutoModeServerChecks'])
            self.assertTrue(doc['skipWebFetchPreflight'])

    def test_egress_interface_dispatches_darwin(self):
        with patch.object(egress_interface.sys, 'platform', 'darwin'), \
             patch.object(macos_support, 'darwin_uplink', return_value='en0') as mock_up:
            self.assertEqual(egress_interface.detect_uplink('1.2.3.4', os_name='posix'), 'en0')
            mock_up.assert_called_once_with('1.2.3.4')

    @unittest.skipUnless(os.name == 'posix', 'POSIX only')
    def test_assistant_update_same_canonical_path_darwin(self):
        root = Path('/var/folders/ab/cd/AssistantUpdates')
        evil = Path('/var/folders/ab/symlinked/AssistantUpdates')
        with patch.object(assistant_update.sys, 'platform', 'darwin'):
            with patch.object(Path, 'resolve', return_value=Path('/private/var/folders/ab/cd/AssistantUpdates')):
                self.assertTrue(assistant_update._same_canonical_path(root))
            with patch.object(Path, 'resolve', return_value=Path('/private/tmp/evil/AssistantUpdates')):
                self.assertFalse(assistant_update._same_canonical_path(evil))
        with patch.object(assistant_update.sys, 'platform', 'linux'):
            with patch.object(Path, 'resolve', return_value=Path('/private/var/folders/ab/cd/AssistantUpdates')):
                self.assertFalse(assistant_update._same_canonical_path(root))

    def test_force_restore_dead_aurelis_proxy_darwin_preserves_pac(self):
        scutil_aurelis = """<dictionary> {
  HTTPEnable : 1
  HTTPProxy : 127.0.0.1
  HTTPPort : 17890
  HTTPSEnable : 1
  HTTPSProxy : 127.0.0.1
  HTTPSPort : 17890
  ProxyAutoConfigEnable : 1
  ProxyAutoConfigURLString : http://127.0.0.1:17985/ai-v2.pac
}
"""
        poisoned_snapshot = {
            'services': {
                'Wi-Fi': {
                    'webproxy': {'enabled': True, 'server': '127.0.0.1', 'port': 17890},
                    'securewebproxy': {'enabled': True, 'server': '127.0.0.1', 'port': 17890},
                    'autoproxy': {'enabled': False, 'url': ''},
                    'bypass': [],
                }
            }
        }
        for label, fallback in (('none', None), ('poisoned', poisoned_snapshot)):
            with self.subTest(fallback=label):
                calls = []

                def fake_run(argv, **kwargs):
                    calls.append(list(argv))
                    if argv[0] == '/usr/sbin/scutil':
                        return _cp(scutil_aurelis)
                    cmd = argv[1:]
                    if cmd == ['-listallnetworkservices']:
                        return _cp('An asterisk (*)...\nEthernet\nWi-Fi\n')
                    if cmd == ['-listallhardwareports']:
                        return _cp('Hardware Port: Wi-Fi\nDevice: en0\n')
                    if argv[0] == '/sbin/route':
                        return _cp('   interface: en0\n')
                    if cmd == ['-getwebproxy', 'Wi-Fi']:
                        return _cp('Enabled: Yes\nServer: 127.0.0.1\nPort: 17890\n')
                    if cmd == ['-getsecurewebproxy', 'Wi-Fi']:
                        return _cp('Enabled: Yes\nServer: 127.0.0.1\nPort: 17890\n')
                    if cmd == ['-getwebproxy', 'Ethernet']:
                        return _cp('Enabled: No\nServer: \nPort: 0\n')
                    if cmd == ['-getsecurewebproxy', 'Ethernet']:
                        return _cp('Enabled: No\nServer: \nPort: 0\n')
                    if cmd[0] in ('-getautoproxyurl', '-getproxybypassdomains'):
                        return _cp('')
                    return _cp('')

                with patch.object(egress_core.sys, 'platform', 'darwin'):
                    res = egress_core.force_restore_dead_aurelis_proxy(
                        {17890}, fallback_snapshot=fallback, os_name='posix', runner=fake_run,
                    )
                self.assertTrue(res)
                self.assertIn(['/usr/sbin/networksetup', '-setwebproxystate', 'Wi-Fi', 'off'], calls)
                self.assertIn(['/usr/sbin/networksetup', '-setsecurewebproxystate', 'Wi-Fi', 'off'], calls)
                self.assertFalse(any('-setautoproxystate' in c for c in calls), calls)
                self.assertFalse(any('-setautoproxyurl' in c for c in calls), calls)
                self.assertFalse(any('-setproxybypassdomains' in c for c in calls), calls)

    def test_force_restore_dead_aurelis_proxy_darwin_https_only_stuck(self):
        scutil_mixed = """<dictionary> {
  HTTPEnable : 1
  HTTPProxy : 127.0.0.1
  HTTPPort : 7890
  HTTPSEnable : 1
  HTTPSProxy : 127.0.0.1
  HTTPSPort : 17890
}
"""
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            if argv[0] == '/usr/sbin/scutil':
                return _cp(scutil_mixed)
            cmd = argv[1:]
            if cmd == ['-listallnetworkservices']:
                return _cp('An asterisk (*)...\nWi-Fi\n')
            if cmd == ['-getwebproxy', 'Wi-Fi']:
                return _cp('Enabled: Yes\nServer: 127.0.0.1\nPort: 7890\n')
            if cmd == ['-getsecurewebproxy', 'Wi-Fi']:
                return _cp('Enabled: Yes\nServer: 127.0.0.1\nPort: 17890\n')
            return _cp('')

        with patch.object(egress_core.sys, 'platform', 'darwin'):
            res = egress_core.force_restore_dead_aurelis_proxy(
                {17890}, os_name='posix', runner=fake_run,
            )
        self.assertTrue(res)
        self.assertIn(['/usr/sbin/networksetup', '-setwebproxystate', 'Wi-Fi', 'off'], calls)
        self.assertIn(['/usr/sbin/networksetup', '-setsecurewebproxystate', 'Wi-Fi', 'off'], calls)
        self.assertFalse(any('-setautoproxystate' in c for c in calls), calls)
        self.assertFalse(any('-setautoproxyurl' in c for c in calls), calls)

    def test_force_restore_dead_aurelis_proxy_darwin_ethernet_snapshot_wifi_stuck(self):
        eth_snapshot = {
            'services': {
                'Ethernet': {
                    'webproxy': {'enabled': True, 'server': '127.0.0.1', 'port': 7890},
                    'securewebproxy': {'enabled': True, 'server': '127.0.0.1', 'port': 7890},
                    'autoproxy': {'enabled': True, 'url': 'http://127.0.0.1:17985/ai-v2.pac'},
                    'bypass': ['*.local', 'corp.internal'],
                }
            }
        }
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            cmd = argv[1:]
            if cmd == ['-listallnetworkservices']:
                return _cp('An asterisk (*)...\nEthernet\nWi-Fi\n')
            if cmd == ['-getwebproxy', 'Ethernet']:
                return _cp('Enabled: Yes\nServer: 127.0.0.1\nPort: 7890\n')
            if cmd == ['-getsecurewebproxy', 'Ethernet']:
                return _cp('Enabled: Yes\nServer: 127.0.0.1\nPort: 7890\n')
            if cmd == ['-getwebproxy', 'Wi-Fi']:
                return _cp('Enabled: Yes\nServer: 127.0.0.1\nPort: 17890\n')
            if cmd == ['-getsecurewebproxy', 'Wi-Fi']:
                return _cp('Enabled: Yes\nServer: 127.0.0.1\nPort: 17890\n')
            return _cp('')

        with patch.object(egress_core.sys, 'platform', 'darwin'):
            res = egress_core.force_restore_dead_aurelis_proxy(
                {17890}, fallback_snapshot=eth_snapshot, os_name='posix', runner=fake_run,
            )
        self.assertTrue(res)
        # Wi-Fi cleared without touching its PAC or bypass.
        self.assertIn(['/usr/sbin/networksetup', '-setwebproxystate', 'Wi-Fi', 'off'], calls)
        self.assertIn(['/usr/sbin/networksetup', '-setsecurewebproxystate', 'Wi-Fi', 'off'], calls)
        self.assertFalse(any('Wi-Fi' in c and ('-setautoproxystate' in c or '-setautoproxyurl' in c or '-setproxybypassdomains' in c) for c in calls), calls)
        # Ethernet restored to its non-AURELIS snapshot, never turned off.
        self.assertIn(['/usr/sbin/networksetup', '-setwebproxy', 'Ethernet', '127.0.0.1', '7890'], calls)
        self.assertIn(['/usr/sbin/networksetup', '-setwebproxystate', 'Ethernet', 'on'], calls)
        self.assertIn(['/usr/sbin/networksetup', '-setsecurewebproxy', 'Ethernet', '127.0.0.1', '7890'], calls)
        self.assertIn(['/usr/sbin/networksetup', '-setsecurewebproxystate', 'Ethernet', 'on'], calls)
        self.assertIn(['/usr/sbin/networksetup', '-setautoproxyurl', 'Ethernet', 'http://127.0.0.1:17985/ai-v2.pac'], calls)
        self.assertIn(['/usr/sbin/networksetup', '-setautoproxystate', 'Ethernet', 'on'], calls)
        self.assertNotIn(['/usr/sbin/networksetup', '-setwebproxystate', 'Ethernet', 'off'], calls)
        self.assertNotIn(['/usr/sbin/networksetup', '-setsecurewebproxystate', 'Ethernet', 'off'], calls)

    def test_force_restore_dead_aurelis_proxy_darwin_ignores_non_aurelis_port(self):
        scutil_other = """<dictionary> {
  HTTPEnable : 1
  HTTPProxy : 127.0.0.1
  HTTPPort : 7890
  HTTPSEnable : 1
  HTTPSProxy : 127.0.0.1
  HTTPSPort : 7890
}
"""
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            if argv[0] == '/usr/sbin/scutil':
                return _cp(scutil_other)
            return _cp('')

        with patch.object(egress_core.sys, 'platform', 'darwin'):
            res = egress_core.force_restore_dead_aurelis_proxy(
                {17890}, os_name='posix', runner=fake_run,
            )
        self.assertFalse(res)
        self.assertFalse(any('-setwebproxystate' in c for c in calls), calls)
        self.assertFalse(any('-setsecurewebproxystate' in c for c in calls), calls)

    def test_build_macos_main_output_filenames_match_portal_release(self):
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / 'dist'
            dmg_targets = []
            pkg_targets = []

            def fake_build_app(out, cache, version, sign_identity):
                app = out / 'AURELIS Setup.app'
                pyz = app / 'Contents/Resources/setup.pyz'
                pyz.parent.mkdir(parents=True, exist_ok=True)
                pyz.write_bytes(b'pyz')
                return app

            def fake_build_dmg(app_path, target):
                dmg_targets.append(target)
                target.write_bytes(b'dmg')
                return target

            def fake_build_pkg(app_path, target, version):
                pkg_targets.append(target)
                target.write_bytes(b'pkg')
                return target

            with patch.object(build_macos, 'build_app', side_effect=fake_build_app), \
                 patch.object(build_macos, 'build_dmg', side_effect=fake_build_dmg), \
                 patch.object(build_macos, 'build_pkg', side_effect=fake_build_pkg), \
                 patch.object(sys, 'argv', ['build_macos.py', '--universal', '--out', str(out_dir), '--version', '2.9.9']):
                rc = build_macos.main()
            self.assertEqual(rc, 0)
            self.assertEqual(dmg_targets, [out_dir.resolve() / 'AURELIS-Setup-arm64.dmg'])
            self.assertEqual(pkg_targets, [out_dir.resolve() / 'AURELIS-Setup-arm64.pkg'])

    @unittest.skipUnless(os.name == 'posix', 'POSIX only')
    def test_cli_wrapper_resolves_symlink_to_bundle(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            macos_dir = root / 'AURELIS Setup.app/Contents/MacOS'
            bin_dir = root / 'bin'
            macos_dir.mkdir(parents=True)
            bin_dir.mkdir()
            fake_bin = macos_dir / 'AURELIS Setup'
            fake_bin.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding='utf-8')
            fake_bin.chmod(0o755)
            wrapper = macos_dir / 'aurelis-setup'
            wrapper.write_text(build_macos.CLI_WRAPPER, encoding='utf-8')
            wrapper.chmod(0o755)
            link = bin_dir / 'aurelis-setup'
            link.symlink_to(wrapper)
            res = subprocess.run([str(link), 'list'], capture_output=True, text=True, check=True)
            self.assertEqual(res.stdout.splitlines(), ['--cli', 'list'])


if __name__ == '__main__':
    unittest.main()
