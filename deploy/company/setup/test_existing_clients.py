"""Tests for Scheme 1: existing-client pre-flight scan, per-client selection, unified desktop filtering, and Windows/Linux isolation."""
from __future__ import annotations

import base64
import gc
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zipfile

import build
import build_linux
import build_windows
import client_scan
import fleet as fleet_mod
import linux_setup
import unified_access as ua
from windows_apps import APPS
import windows_desktop


BASE = 'https://aurelisapi.com/connect/tenant/v1'
VARIABLE = 'AURELIS_LINE_TENANT_DEVICE_KEY'
DEVICE_KEY = 'ar-line-tenant-' + 'a' * 32
SPEC = (
    'model = "gpt-fixture"\n'
    'model_provider = "aurelis-tenant-device"\n'
    'model_catalog_json = "__CATALOG__"\n\n'
    '[model_providers.aurelis-tenant-device]\n'
    'name = "AURELIS"\n'
    f'base_url = "{BASE}"\n'
    f'env_key = "{VARIABLE}"\n'
    'wire_api = "responses"\n'
)


class ClientScanTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.home = Path(td.name)
        self.codex = self.home / '.codex'

    def test_clean_machine_recommends_default_mode(self):
        scan = client_scan.scan_existing_configs(
            self.home, self.codex, 'tenant', detected_groups={'codex', 'pi', 'opencode', 'dsh'}, env={}, os_name='nt',
        )
        self.assertFalse(scan['has_foreign_global_configs'])
        self.assertFalse(scan['has_existing_configs'])
        self.assertEqual(scan['foreign_groups'], [])
        self.assertEqual(scan['recommended_mode'], 'default')
        self.assertFalse(scan['cc_switch_found'])
        self.assertEqual(scan['items']['codex']['status'], 'clean')

    def test_foreign_configs_detected_without_leaking_secrets(self):
        self.codex.mkdir(parents=True)
        (self.codex / 'config.toml').write_text(
            'model_provider = "other-relay"\n'
            '[model_providers.other-relay]\n'
            'base_url = "https://relay.example.com/v1?token=SUPER_SECRET_TOKEN"\n'
            'api_key = "sk-never-leak-me"\n',
            encoding='utf-8',
        )
        pi_dir = self.home / '.pi/agent'
        pi_dir.mkdir(parents=True)
        (pi_dir / 'settings.json').write_text(json.dumps({'defaultProvider': 'anthropic'}), encoding='utf-8')
        oc_dir = self.home / '.config/opencode'
        oc_dir.mkdir(parents=True)
        (oc_dir / 'opencode.json').write_text(json.dumps({'model': 'openai/gpt-5'}), encoding='utf-8')
        dsh_dir = self.home / '.dsh'
        dsh_dir.mkdir(parents=True)
        (dsh_dir / 'cordis.patch.yml').write_text(
            json.dumps([{'id': 'agent-default-model', 'config': {'provider': 'deepseek-direct'}}]),
            encoding='utf-8',
        )
        cc_exe = self.home / 'AppData/Local/Programs/cc-switch/cc-switch.exe'
        cc_exe.parent.mkdir(parents=True)
        cc_exe.write_bytes(b'MZ')

        scan = client_scan.scan_existing_configs(
            self.home, self.codex, 'tenant',
            detected_groups={'codex', 'pi', 'opencode', 'dsh', 'claude-gpt'},
            env={'LOCALAPPDATA': str(self.home / 'AppData/Local')},
            os_name='nt',
        )
        self.assertTrue(scan['has_foreign_global_configs'])
        self.assertEqual(scan['foreign_groups'], ['codex', 'pi', 'opencode', 'dsh'])
        self.assertEqual(scan['recommended_mode'], 'isolated')
        self.assertTrue(scan['cc_switch_found'])
        self.assertIn('other-relay', scan['items']['codex']['summary'])
        self.assertIn('relay.example.com', scan['items']['codex']['summary'])
        serialized = json.dumps(scan, ensure_ascii=False)
        self.assertNotIn('SUPER_SECRET_TOKEN', serialized)
        self.assertNotIn('sk-never-leak-me', serialized)
        self.assertTrue(scan['items']['claude-gpt']['always_isolated'])
        self.assertFalse(scan['items']['claude-gpt']['existing'])

    def test_unified_mode_scans_claude_desktop_and_marks_cli_isolated(self):
        self.codex.mkdir(parents=True)
        (self.codex / 'config.toml').write_text('model_provider = "other-relay"\n', encoding='utf-8')
        roaming = self.home / 'AppData/Roaming'
        meta = roaming / 'Claude/config-library/meta.json'
        meta.parent.mkdir(parents=True)
        meta.write_text(json.dumps({'appliedId': 'my-other-gateway'}), encoding='utf-8')

        scan = client_scan.scan_existing_configs(
            self.home, self.codex, 'unified', unified=True,
            detected_groups={'codex', 'claude-desktop'},
            env={'APPDATA': str(roaming)}, os_name='nt',
        )
        self.assertTrue(scan['has_existing_configs'])
        self.assertTrue(scan['has_foreign_global_configs'])
        self.assertEqual(scan['foreign_groups'], ['claude-desktop'])
        self.assertEqual(scan['existing_any_groups'], ['codex', 'claude-desktop'])
        self.assertIn('统一模式独立隔离', scan['items']['codex']['summary'])
        self.assertIn('my-other-gateway', scan['items']['claude-desktop']['summary'])

        # Self-managed Claude Desktop config is not flagged as foreign
        meta.write_text(json.dumps({'appliedId': 'aurelis-unified'}), encoding='utf-8')
        scan_self = client_scan.scan_existing_configs(
            self.home, self.codex, 'unified', unified=True,
            detected_groups={'claude-desktop'},
            env={'APPDATA': str(roaming)}, os_name='nt',
        )
        self.assertFalse(scan_self['has_foreign_global_configs'])
        self.assertEqual(scan_self['items']['claude-desktop']['status'], 'aurelis_self')

    def test_codex_auth_json_and_aurelis_self_distinction(self):
        self.codex.mkdir(parents=True)
        (self.codex / 'auth.json').write_text('{"tokens": {"id": "redacted"}}\n', encoding='utf-8')
        scan_auth = client_scan.scan_existing_configs(
            self.home, self.codex, 'tenant', detected_groups={'codex'}, env={}, os_name='posix',
        )
        self.assertTrue(scan_auth['has_foreign_global_configs'])
        self.assertEqual(scan_auth['items']['codex']['status'], 'foreign')

        (self.codex / 'config.toml').write_text(
            'model_provider = "aurelis-tenant-device"\n', encoding='utf-8',
        )
        scan_self = client_scan.scan_existing_configs(
            self.home, self.codex, 'tenant', detected_groups={'codex'}, env={}, os_name='posix',
        )
        self.assertFalse(scan_self['has_foreign_global_configs'])
        self.assertEqual(scan_self['items']['codex']['status'], 'aurelis_self')


class UnifiedDesktopSelectionTests(unittest.TestCase):
    def test_windows_desktop_plan_respects_selected_clients(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            state = home / 'Setup/unified'
            profiles_dir = state / 'profiles'
            desktop = home / 'Desktop'
            desktop.mkdir(parents=True)
            state.mkdir(parents=True)
            archive = home / 'setup.pyz'
            archive.write_bytes(b'PK')
            context = SimpleNamespace(
                models_for=lambda proto: {
                    'chat': ['gpt-5.4'],
                    'responses': ['gpt-5.4'],
                    'genai': ['gemini-2.5-pro'],
                    'messages': ['claude-sonnet-4-5'],
                }.get(proto, []),
                rows=[{'id': 'gpt-5.4'}, {'id': 'claude-sonnet-4-5'}],
                key='sk-test-unified',
            )
            fake_app = home / 'App/app.exe'
            fake_app.parent.mkdir(parents=True)
            fake_app.write_bytes(b'MZ')
            before = {
                path: None for path in (
                    *windows_desktop.opencode_files(profiles_dir),
                    windows_desktop.opencode_service(profiles_dir),
                    windows_desktop.opencode_port_path(profiles_dir),
                    windows_desktop.agy_marker(profiles_dir),
                    windows_desktop.codex_desktop_marker(profiles_dir),
                    windows_desktop.pi_desktop_marker(profiles_dir),
                    windows_desktop.claude_desktop_marker(profiles_dir),
                    desktop / windows_desktop.OPENCODE_SHORTCUT,
                    desktop / windows_desktop.AGY_SHORTCUT,
                    desktop / windows_desktop.CODEX_DESKTOP_SHORTCUT,
                    desktop / windows_desktop.PI_DESKTOP_SHORTCUT,
                    desktop / windows_desktop.CLAUDE_DESKTOP_SHORTCUT,
                )
            }
            with patch('windows_desktop.opencode_desktop_executable', return_value=fake_app), \
                    patch('windows_desktop.opencode_desktop_sidecar', return_value=fake_app), \
                    patch('windows_desktop._opencode_major', return_value=2), \
                    patch('windows_desktop.antigravity_desktop_executable', return_value=fake_app), \
                    patch('windows_desktop.codex_desktop_executable', return_value=fake_app), \
                    patch('windows_desktop.pi_desktop_executable', return_value=fake_app), \
                    patch('windows_desktop.claude_desktop_executable', return_value=fake_app), \
                    patch('windows_desktop.command_path', return_value=fake_app), \
                    patch('windows_desktop.desktop_shortcut', return_value=b'LNK'):
                plans_only_opencode = windows_desktop.plan(
                    home, profiles_dir, desktop, state, archive,
                    context=context, before=before, prior_files={},
                    selected_clients={'opencode-desktop'},
                )
                self.assertEqual([p[0] for p in plans_only_opencode], [windows_desktop.OPENCODE_LABEL])

                plans_codex_cli_only = windows_desktop.plan(
                    home, profiles_dir, desktop, state, archive,
                    context=context, before=before, prior_files={},
                    selected_clients={'codex-cli'},
                )
                self.assertEqual(plans_codex_cli_only, [])

                plans_skip_claude = windows_desktop.plan(
                    home, profiles_dir, desktop, state, archive,
                    context=context, before=before, prior_files={},
                    selected_clients={'opencode-desktop', 'pi-desktop'},
                )
                self.assertEqual(
                    {p[0] for p in plans_skip_claude},
                    {windows_desktop.OPENCODE_LABEL, windows_desktop.PI_DESKTOP_LABEL},
                )


class EnterpriseIsolatedFleetTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.home = Path(td.name)
        self.codex = self.home / '.codex'
        self.state = self.home / 'Local/AURELIS/Setup'
        self.desktop = self.home / 'Desktop'
        self.desktop.mkdir(parents=True)
        self.archive_src = self.home / 'dist/setup.pyz'
        self.archive_src.parent.mkdir(parents=True)
        self.archive_src.write_bytes(b'PK-fixture-archive')
        self.keys: dict[str, str] = {}

        def read_key(name):
            return self.keys.get(name)

        def write_key(name, value, expected=None):
            cur = self.keys.get(name)
            if expected is not None and fleet_mod.key_hash(cur) != expected:
                raise fleet_mod.ConfigError('CONFIG_CONFLICT')
            if value is None:
                self.keys.pop(name, None)
            else:
                self.keys[name] = value

        self.read_key = read_key
        self.write_key = write_key
        self.merge = build.merge_source()

    def _seed_foreign_global_configs(self) -> dict[Path, bytes]:
        files = {
            self.codex / 'config.toml': (
                b'model = "o3"\nmodel_provider = "my-custom"\n'
                b'[model_providers.my-custom]\nbase_url = "https://other.example/v1"\n'
            ),
            self.home / '.pi/agent/settings.json': b'{"defaultProvider": "anthropic", "theme": "dark"}\n',
            self.home / '.pi/agent/models.json': b'{"providers": {"anthropic": {"api": "messages"}}}\n',
            self.home / '.config/opencode/opencode.json': b'{"model": "anthropic/claude-sonnet", "providers": {"anthropic": {}}}\n',
            self.home / '.dsh/cordis.patch.yml': b'[{"id": "agent-default-model", "config": {"provider": "deepseek"}}]\n',
        }
        for path, content in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        return files

    def test_enterprise_isolated_mode_leaves_global_configs_untouched_and_cleans_up(self):
        originals = self._seed_foreign_global_configs()
        fake_cmds = {
            'codex': self.home / 'bin/codex.cmd',
            'pi': self.home / 'bin/pi.cmd',
            'opencode': self.home / 'bin/opencode.exe',
            'dsh': self.home / 'bin/dsh.cmd',
        }
        for p in fake_cmds.values():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text('@echo off\r\n', encoding='ascii')

        def fake_prepare(line, route, *, credential, **_kw):
            key = credential(VARIABLE)
            assert key == DEVICE_KEY
            return SPEC, ['gpt-fixture']

        with patch.object(sys, 'argv', [str(self.archive_src)]), \
                patch('fleet.shortcut', return_value=b'fake-lnk'), \
                patch('fleet.prepare', side_effect=fake_prepare), \
                patch('genai.desktop', return_value=self.desktop), \
                patch('windows_apps.command_path', side_effect=lambda name, home=None: fake_cmds.get(name)), \
                patch('linux_profiles._opencode_major', return_value=2), \
                patch('genai._installed', return_value=None):
            fl = fleet_mod.Fleet(
                self.home, self.codex, self.state, 'tenant',
                isolated=True, read_key=self.read_key, write_key=self.write_key,
            )
            ready, skipped = fl.run(
                route='tenant', merge=self.merge, codex_found=True,
                supplied=DEVICE_KEY, selected_clients={'codex', 'pi', 'opencode'},
            )

        self.assertEqual(skipped, [])
        self.assertEqual(set(ready), {'Codex CLI', 'Pi CLI', 'OpenCode CLI'})
        self.assertFalse((self.desktop / 'AURELIS tenant - DeepSeek Harness.cmd').exists())

        for path, raw in originals.items():
            self.assertEqual(path.read_bytes(), raw, f'global config modified: {path}')

        iso_codex = self.state / 'tenant/profiles/codex/config.toml'
        self.assertTrue(iso_codex.is_file())
        self.assertTrue((self.desktop / 'AURELIS tenant - Codex CLI.lnk').is_file())
        pi_cmd = self.desktop / 'AURELIS tenant - Pi CLI.cmd'
        self.assertTrue(pi_cmd.is_file())
        encoded = pi_cmd.read_bytes().split(b'-EncodedCommand ')[1].splitlines()[0]
        ps_script = base64.b64decode(encoded).decode('utf-16-le')
        self.assertIn(VARIABLE, ps_script)
        self.assertNotIn(DEVICE_KEY, ps_script)

        manifest = json.loads((self.state / 'tenant/installed.json').read_text(encoding='utf-8'))
        self.assertTrue(manifest.get('isolated'))

        with patch('windows_apps.command_path', side_effect=lambda name, home=None: fake_cmds.get(name)), \
                patch('fleet.subprocess.Popen') as popen:
            reloaded = fleet_mod.Fleet(
                self.home, self.codex, self.state, 'tenant',
                read_key=self.read_key, write_key=self.write_key,
            )
            self.assertTrue(reloaded.isolated)
            reloaded.open_isolated_codex(self.home)
            popen.assert_called_once()
            args, kwargs = popen.call_args
            self.assertEqual(args[0], [str(fake_cmds['codex']), '-c', 'cli_auth_credentials_store="file"'])
            self.assertEqual(kwargs['env']['CODEX_HOME'], str(self.state / 'tenant/profiles/codex'))
            self.assertEqual(kwargs['env'][VARIABLE], DEVICE_KEY)

        with patch('genai.desktop', return_value=self.desktop):
            cleaner = fleet_mod.Fleet(
                self.home, self.codex, self.state, 'tenant',
                read_key=self.read_key, write_key=self.write_key,
            )
            cleaner.run(cleanup=True)
        self.assertFalse(iso_codex.exists())
        self.assertFalse(pi_cmd.exists())
        self.assertFalse((self.desktop / 'AURELIS tenant - Codex CLI.lnk').exists())
        for path, raw in originals.items():
            self.assertEqual(path.read_bytes(), raw)

    def test_adding_pi_keeps_codex_entry_active(self):
        commands = {name: self.home / (name + '.cmd') for name in ('codex', 'pi')}
        for cmd in commands.values():
            cmd.write_bytes(b'@echo off')
        with patch.object(sys, 'argv', [str(self.archive_src)]), \
                patch('fleet.shortcut', return_value=b'fake-lnk'), \
                patch('fleet.prepare', return_value=(SPEC, ['gpt-fixture'])), \
                patch('genai.desktop', return_value=self.desktop), \
                patch('windows_apps.command_path', side_effect=lambda name, home=None: commands.get(name)), \
                patch('genai._installed', return_value=None):
            def reopen():
                return fleet_mod.Fleet(self.home, self.codex, self.state, 'tenant',
                                       isolated=True, read_key=self.read_key, write_key=self.write_key)
            first = reopen()
            args = dict(route='tenant', merge=self.merge, codex_found=True)
            self.assertEqual(first.run(**args, supplied=DEVICE_KEY, selected_clients={'codex-cli'}),
                             (['Codex CLI'], []))
            keep = (first.isolated_codex_state, first.codex / 'config.toml', first.names[first.isolated_codex_link])
            before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in keep}
            self.assertEqual(first.isolated_codex_state.read_bytes(), b'1\n')
            keys = self.keys.copy()
            ready, skipped = reopen().run(**args, selected_clients={'pi'})
            self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in keep}, before)
            self.assertEqual(self.keys, keys)
            self.assertEqual((ready, skipped), (['Pi CLI'], []))

    def test_switching_between_default_and_isolated_restores_global_config_and_keeps_key(self):
        originals = self._seed_foreign_global_configs()

        def fake_prepare(line, route, *, credential, **_kw):
            return SPEC, ['gpt-fixture']

        with patch.object(sys, 'argv', [str(self.archive_src)]), \
                patch('fleet.shortcut', return_value=b'fake-lnk'), \
                patch('fleet.prepare', side_effect=fake_prepare), \
                patch('genai.desktop', return_value=self.desktop), \
                patch('profiles._command', return_value=False), \
                patch('profiles._desktop', return_value=False), \
                patch('genai._installed', return_value=None):
            fl_default = fleet_mod.Fleet(
                self.home, self.codex, self.state, 'tenant',
                isolated=False, read_key=self.read_key, write_key=self.write_key,
            )
            ready, skipped = fl_default.run(
                route='tenant', merge=self.merge, codex_found=True,
                supplied=DEVICE_KEY, switch=True, selected_clients={'codex'},
            )
            self.assertEqual(ready, ['Codex'])
            self.assertIn(b'aurelis-tenant-device', (self.codex / 'config.toml').read_bytes())

            fl_iso = fleet_mod.Fleet(
                self.home, self.codex, self.state, 'tenant',
                isolated=True, read_key=self.read_key, write_key=self.write_key,
            )
            ready2, skipped2 = fl_iso.run(
                route='tenant', merge=self.merge, codex_found=True,
                selected_clients={'codex'},
            )
            self.assertEqual(ready2, ['Codex CLI'])
            self.assertEqual(skipped2, [])
            self.assertEqual(self.keys.get(VARIABLE), DEVICE_KEY)
            self.assertEqual((self.codex / 'config.toml').read_bytes(), originals[self.codex / 'config.toml'])
            self.assertTrue((self.state / 'tenant/profiles/codex/config.toml').is_file())


@unittest.skipUnless(os.name == 'nt' or os.getenv('DISPLAY'), 'needs Tk desktop')
class WindowsGuiPreFlightTests(unittest.TestCase):
    def setUp(self):
        gc.collect()
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.home = Path(td.name)
        self.codex = self.home / '.codex'
        self.root = __import__('tkinter').Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)

    def _wait(self, win):
        self.root.update()
        deadline = time.monotonic() + 5
        while win.busy and time.monotonic() < deadline:
            time.sleep(0.02)
            self.root.update()
        self.assertFalse(win.busy)

    def _walk(self, widget):
        yield widget
        for child in widget.winfo_children():
            yield from self._walk(child)

    def test_existing_configs_silently_auto_protect_in_isolated_mode_and_expose_advanced_options(self):
        import tkinter as tk
        from launcher import Window

        self.codex.mkdir(parents=True)
        (self.codex / 'config.toml').write_text('model_provider = "existing-openai"\n', encoding='utf-8')
        apps = Mock(APPS=APPS)
        apps.detected_apps.return_value = tuple(a for a in APPS if a.id in ('codex-cli', 'pi-cli'))

        with patch('engine.get_json', return_value={'access': True}), patch('launcher.Fleet') as fleet_cls:
            inst = fleet_cls.return_value
            inst.isolated = True
            inst.home = self.home
            inst.names = {}
            inst.isolated_codex_link = self.home / 'Codex.lnk'
            inst.unlinked = False
            inst.run.return_value = (['Codex CLI'], [])

            win = Window(
                self.root, 'acme-tech', False, 'merge', self.codex, self.home / 'reports',
                'acme', personal=False, apps=apps, user_home=self.home,
            )
            self._wait(win)

            # Protocol §3.2: silently enters safe isolated mode without blocking non-technical users.
            self.assertTrue(fleet_cls.call_args.kwargs['isolated'])
            self.assertFalse(inst.run.call_args.kwargs['switch'])
            self.assertEqual(win.heading['text'], '配置已更新')
            self.assertIn('你原有的工具配置已完整保留', win.text['text'])

            # Power users can still click '按工具选择 / 切换模式' to customize per-tool checkboxes.
            adv_btn = next(w for w in self._walk(win.actions) if isinstance(w, tk.Button) and w['text'] == '按工具选择 / 切换模式')
            adv_btn.invoke()
            self.assertEqual(win.heading['text'], '检测到已有客户端配置')
            for w in self._walk(win.actions):
                if isinstance(w, tk.Checkbutton) and 'Pi' in w['text']:
                    w.invoke()
            proceed_btn = next(w for w in self._walk(win.actions) if isinstance(w, tk.Button) and w['text'] == '按所选方式开始配置')
            proceed_btn.invoke()
            self._wait(win)
            self.assertEqual(inst.run.call_args.kwargs['selected_clients'], {'codex'})

    def test_unified_mode_silently_preserves_foreign_claude_desktop_and_allows_advanced_selection(self):
        import tkinter as tk
        from launcher import Window

        roaming = self.home / 'AppData/Roaming'
        meta = roaming / 'Claude/config-library/meta.json'
        meta.parent.mkdir(parents=True)
        meta.write_text(json.dumps({'appliedId': 'other-gw'}), encoding='utf-8')
        apps = Mock(APPS=APPS)
        apps.detected_apps.return_value = tuple(
            a for a in APPS if a.id in ('codex-cli', 'claude-desktop', 'opencode-desktop')
        )

        with patch.dict(os.environ, {'APPDATA': str(roaming)}, clear=False), \
                patch('windows_claude.GPTFleet') as fleet_cls:
            inst = fleet_cls.return_value
            inst.isolated = True
            inst.home = self.home
            inst.names = {}
            inst.isolated_codex_link = self.home / 'Codex.lnk'
            inst.personal_codex_link = self.home / 'Codex.lnk'
            inst.claude_link = self.home / 'Claude.lnk'
            inst.codex_effort_fallback = False
            inst.unlinked = False
            inst.run.return_value = (['Codex CLI', windows_desktop.OPENCODE_LABEL], [])

            win = Window(
                self.root, 'unified', False, 'merge', self.codex, self.home / 'reports',
                None, unified=True, apps=apps, user_home=self.home,
            )
            self._wait(win)

            self.assertEqual(win.heading['text'], '应用中心')
            inst.run.assert_not_called()
            widgets = list(self._walk(win.actions))
            self.assertFalse(any(isinstance(w, tk.Checkbutton) and 'Claude Desktop' in w['text']
                                 for w in widgets))
            with patch.object(win, '_center_ready', return_value={'codex-cli': Mock(), 'opencode-desktop': Mock()}):
                next(w for w in widgets if isinstance(w, tk.Button) and w['text'] == '接入所选应用').invoke()
                self._wait(win)
            selected = inst.run.call_args.kwargs['selected_clients']
            self.assertEqual(selected, {'codex-cli', 'opencode-desktop'})
            self.assertNotIn('claude-desktop', selected)
            self.assertEqual(json.loads(meta.read_text())['appliedId'], 'other-gw')
            self.assertEqual(win.heading['text'], '应用中心')
            self.assertIn('已完成所选应用的接入', win.text['text'])
            next(w for w in self._walk(win.actions) if isinstance(w, tk.Button) and w['text'] == '更多设置').invoke()
            next(w for w in self._walk(win.actions) if isinstance(w, tk.Button)
                 and w['text'] == '按工具选择 / 切换模式').invoke()
            self.assertEqual(win.heading['text'], '检测到已有客户端配置')
            for w in self._walk(win.actions):
                if isinstance(w, tk.Checkbutton) and 'Claude Desktop' in w['text']:
                    w.invoke()
            proceed_btn = next(w for w in self._walk(win.actions) if isinstance(w, tk.Button) and w['text'] == '按所选客户端开始配置')
            proceed_btn.invoke()
            self._wait(win)
            self.assertEqual(inst.run.call_args.kwargs['selected_clients'], {'codex-cli', 'opencode-desktop'})

    def test_existing_configs_can_explicitly_choose_default_takeover_mode(self):
        import tkinter as tk
        from launcher import Window

        self.codex.mkdir(parents=True)
        (self.codex / 'config.toml').write_text('model_provider = "existing-openai"\n', encoding='utf-8')
        apps = Mock(APPS=APPS)
        apps.detected_apps.return_value = tuple(a for a in APPS if a.id in ('codex-cli', 'pi-cli'))

        with patch('engine.get_json', return_value={'access': True}), patch('launcher.Fleet') as fleet_cls:
            inst = fleet_cls.return_value
            inst.isolated = True
            inst.home = self.home
            inst.names = {}
            inst.isolated_codex_link = self.home / 'Codex.lnk'
            inst.unlinked = False
            inst.run.return_value = (['Codex', 'Pi'], [])

            win = Window(
                self.root, 'acme-tech', False, 'merge', self.codex, self.home / 'reports',
                'acme', personal=False, apps=apps, user_home=self.home,
            )
            self._wait(win)
            adv_btn = next(w for w in self._walk(win.actions) if isinstance(w, tk.Button) and w['text'] == '按工具选择 / 切换模式')
            adv_btn.invoke()
            self.assertEqual(win.heading['text'], '检测到已有客户端配置')

            for w in self._walk(win.actions):
                if isinstance(w, tk.Radiobutton) and '接管默认配置模式' in w['text']:
                    w.invoke()
            proceed_btn = next(w for w in self._walk(win.actions) if isinstance(w, tk.Button) and w['text'] == '按所选方式开始配置')
            proceed_btn.invoke()
            self._wait(win)

            self.assertFalse(fleet_cls.call_args.kwargs['isolated'])
            self.assertTrue(inst.run.call_args.kwargs['switch'])
            self.assertEqual(inst.run.call_args.kwargs['selected_clients'], {'codex', 'pi'})
            self.assertEqual(win.heading['text'], '配置已更新')

    def test_codex_isolated_shortcut_and_dynamic_bound_resolution(self):
        from launcher import main

        windows = SimpleNamespace(name='nt', environ={'LOCALAPPDATA': str(self.home)})
        with patch('launcher.os', windows), patch.object(sys, 'argv', ['setup.pyz', '--codex-isolated']), \
                patch('launcher.tk.Tk') as root, patch('windows_claude.GPTFleet') as fleet_cls, \
                patch('launcher.open_codex_project') as open_project:
            self.assertEqual(main('acme-tech', False, 'fixture', 'acme', personal=False, windows_gpt=()), 0)
        open_project.assert_called_once_with(root.return_value, fleet_cls.return_value)
        self.assertTrue(fleet_cls.call_args.kwargs['isolated'])

        dyn_dir = self.home / 'AURELIS/Setup/dyn-co'
        dyn_dir.mkdir(parents=True)
        (dyn_dir / 'setup.pyz').write_bytes(b'PK')
        (dyn_dir / 'installed.json').write_text('{"line":"dyn-co","isolated":true,"files":{}}', encoding='utf-8')
        opts = {'personal': (None, {})}
        with patch.dict(os.environ, {'LOCALAPPDATA': str(self.home)}, clear=False), \
                patch.object(sys, 'argv', [str(dyn_dir / 'setup.pyz'), '--codex-isolated']):
            self.assertEqual(ua.resolve(opts, True), ('dyn-co', None))
            self.assertIn('dyn-co', opts)


class LinuxParityAndBundlingTests(unittest.TestCase):
    def test_linux_setup_selected_clients_filter(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            app = linux_setup.LinuxFleet(home, 'tenant', 'tenant')
            captured = {}

            def fake_run(**kw):
                captured['commands'] = dict(app.commands)
                for p in (home / 'Desktop/AURELIS-tenant.desktop', home / 'Desktop/AURELIS-tenant-cleanup.desktop'):
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text('[Desktop Entry]\n', encoding='utf-8')
                return ['Codex CLI'], []

            with patch('linux_setup.detect', return_value={'codex': '/usr/bin/codex', 'pi': '/usr/bin/pi'}), \
                    patch('linux_setup.desktop', return_value=home / 'Desktop'), \
                    patch.object(app, 'run', side_effect=fake_run):
                app.setup('merge', selected_clients={'codex'})
            self.assertEqual(captured['commands'], {'codex': '/usr/bin/codex'})

    @unittest.skipUnless(os.environ.get('DISPLAY'), 'needs Tk desktop')
    def test_linux_home_screen_notes_existing_configs_without_network(self):
        import tkinter as tk

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / '.codex').mkdir(parents=True)
            (home / '.codex/config.toml').write_text('model_provider = "other-provider"\n', encoding='utf-8')
            texts = []
            real_tk = tk.Tk

            def make_root():
                root = real_tk()
                def inspect_and_close():
                    def walk(w):
                        if isinstance(w, (tk.Label, tk.Button)):
                            texts.append(w.cget('text'))
                        for c in w.winfo_children():
                            walk(c)
                    walk(root)
                    root.destroy()
                root.after(40, inspect_and_close)
                return root

            with patch('pathlib.Path.home', return_value=home), \
                    patch.object(sys, 'argv', ['setup.pyz']), \
                    patch('tkinter.Tk', side_effect=make_root), \
                    patch('linux_setup.detect', return_value={'codex': '/usr/bin/codex', 'pi': '/usr/bin/pi'}), \
                    patch('linux_setup.get_json', side_effect=AssertionError('home_screen must stay offline')):
                rc = linux_setup.main('tenant', 'tenant', {})
            self.assertEqual(rc, 0)
            joined = '\n'.join(texts)
            self.assertIn('独立隔离目录，不会改写默认配置', joined)
            self.assertIn('按客户端选择配置', joined)

    def test_client_scan_bundled_in_all_packagers(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            pyz_win = out / 'win.pyz'
            build_windows.make_application(pyz_win, universal=True)
            with zipfile.ZipFile(pyz_win) as zf:
                names = set(zf.namelist())
                self.assertIn('client_scan.py', names)
                self.assertIn('ui_theme.py', names)

            pyz_lin = out / 'lin.pyz'
            build_linux.universal_archive(pyz_lin)
            with zipfile.ZipFile(pyz_lin) as zf:
                names = set(zf.namelist())
                self.assertIn('client_scan.py', names)
                self.assertIn('ui_theme.py', names)

            cmd_demo = build.build(out, 'tenant')
            with zipfile.ZipFile(cmd_demo) as zf:
                names = set(zf.namelist())
                self.assertIn('client_scan.py', names)
                self.assertIn('ui_theme.py', names)


if __name__ == '__main__':
    unittest.main()
