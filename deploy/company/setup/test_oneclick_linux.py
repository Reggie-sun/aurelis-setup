"""Linux app center integration and managed configuration retention."""
import gc
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import app_center
import linux_chatgpt
import linux_setup


@unittest.skipUnless(sys.platform == 'linux' and os.environ.get('DISPLAY'), 'needs Linux Tk desktop')
class OneClickLinuxTests(unittest.TestCase):
    def drive(self, detected, *, key=None, configured=None, on_render, install=None, lookup=None,
              auth_error=None, can_install=('pi', 'opencode')):
        import tkinter as tk

        gc.collect()
        self.timeline = []
        saved_key = [None]
        configured = configured if configured is not None else {}
        archived = configured.copy()
        screens = []
        expected_screens = []
        real_tk = tk.Tk
        real_render = app_center.render
        timed_out = []

        def make_root():
            root = real_tk()

            def close():
                try:
                    for callback in root.tk.splitlist(root.tk.call('after', 'info')):
                        root.after_cancel(callback)
                    root.destroy()
                except tk.TclError:
                    pass

            def inspect():
                def widgets(widget):
                    yield widget
                    for child in widget.winfo_children():
                        yield from widgets(child)

                texts = [w.cget('text') for w in widgets(root) if isinstance(w, (tk.Label, tk.Button))]
                if any(title in texts for title in expected_screens):
                    root.update_idletasks()
                    self.final_bounds = root.winfo_y() + root.winfo_height(), root.winfo_screenheight()
                    self.final_buttons = texts
                    close()
                else:
                    root.after(25, inspect)

            root.after(25, inspect)
            root.after(10000, lambda: (timed_out.append(True), close()))
            return root

        def render(parent, rows, *, on_apply, on_refresh, checked=None, on_more=None):
            screens.append({row.id: row for row in rows})
            frame = real_render(parent, rows, on_apply=on_apply, on_refresh=on_refresh,
                                checked=checked, on_more=on_more)
            parent.after(15, on_render, screens, checked, on_apply, expected_screens)
            return frame

        def clients():
            if auth_error and saved_key[0] is None:
                raise linux_setup.SetupError(auth_error)
            return configured.copy()

        def setup(_merge, supplied, *, selected_clients, preserve_unselected, **_kwargs):
            self.timeline.append(('configure', tuple(selected_clients), supplied, preserve_unselected))
            if supplied is not None:
                saved_key[0] = supplied
            configured.update(dict.fromkeys(selected_clients, {}))
            return [], []

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(Path, 'home', return_value=Path(directory)), \
                patch.object(sys, 'argv', ['setup.pyz', *(['--menu'] if archived else [])]), \
                patch('tkinter.Tk', side_effect=make_root), \
                patch('app_center.render', side_effect=render), \
                patch('linux_setup.detect', side_effect=lambda _home: dict(detected)), \
                patch('linux_setup.linux_apps.can_install', side_effect=lambda name: name in can_install), \
                patch.object(linux_chatgpt, 'install_blocker', return_value='缺少管理员授权工具'), \
                patch.object(linux_setup.LinuxFleet, 'clients', side_effect=clients), \
                patch.object(linux_setup.LinuxFleet, 'read_device', side_effect=lambda _name: saved_key[0]), \
                patch.object(linux_setup.LinuxFleet, 'setup', side_effect=setup), \
                patch('linux_setup.install_selected_clients', side_effect=install or AssertionError('unexpected install')), \
                patch('linux_setup.get_json', side_effect=lookup or AssertionError('unexpected network')):
            self.assertEqual(linux_setup.main('unified', None, {}, unified=True, initial_key=key), 0)

        self.assertFalse(timed_out, 'the expected screen never appeared')
        return screens

    def test_pi_desktop_missing_libraries_cannot_be_selected_or_claim_readiness(self):
        def on_render(screens, _checked, apply, done):
            row = screens[-1]['pi-desktop']
            self.assertEqual(row.state, 'blocked')
            self.assertIn('重新检测', row.detail)
            self.assertNotIn('libnspr4.so', row.detail)
            self.assertEqual(row.action_label, '查看详情')
            row.action()
            self.assertNotIn('pi-desktop', app_center.preferred(tuple(screens[-1].values())))
            self.assertEqual(screens[-1]['pi'].state, 'ready')
            apply(['pi-desktop'])
            done.append('应用中心')

        for installed in (False, True):
            with self.subTest(installed=installed), \
                    patch('linux_setup.pi_desktop_missing_libraries', return_value=('libnspr4.so',)), \
                    patch('linux_setup.show_pi_desktop_runtime_details') as details:
                detected = {'pi': '/usr/bin/pi'}
                configured = {'pi': {}}
                if installed:
                    detected['pi-desktop'] = '/usr/bin/pi-desktop'
                    configured['pi-desktop'] = {}
                self.drive(detected, configured=configured, on_render=on_render,
                           can_install=('pi-desktop', 'pi'))
                self.assertEqual(self.timeline, [])
                self.assertEqual(details.call_args.args[1], ('libnspr4.so',))

    def test_pi_desktop_can_be_selected_or_opened_after_libraries_are_present(self):
        def on_render(screens, _checked, _apply, done):
            self.assertEqual(screens[-1]['pi-desktop'].state, expected)
            done.append('应用中心')

        with patch('linux_setup.pi_desktop_missing_libraries', return_value=()):
            expected = 'install'
            self.drive({}, key='test-onboarding-code', on_render=on_render, can_install=('pi-desktop',))
            expected = 'ready'
            self.drive({'pi-desktop': '/usr/bin/pi-desktop'}, configured={'pi-desktop': {}},
                       on_render=on_render, can_install=('pi-desktop',))

    def test_clean_and_existing_app_are_distinguished_before_any_changes(self):
        def on_render(_screens, _checked, _apply, done):
            done.append('应用中心')

        for detected, state in [({}, 'manual'), ({'chatgpt': '/usr/bin/chatgpt'}, 'installed')]:
            with self.subTest(state=state):
                screens = self.drive(detected, key='test-onboarding-code', on_render=on_render)
                self.assertEqual(self.timeline, [])
                self.assertEqual(screens[0]['chatgpt'].state, state)
                self.assertEqual(screens[0]['pi'].state, 'install')
                if state == 'manual':
                    self.assertIn('管理员', screens[0]['chatgpt'].detail)

    def test_partial_install_configures_success_and_retries_only_failed_app(self):
        from test_coexist import KEY as key, _fake_fetch

        detected = {}

        def lookup(path, credential):
            self.timeline.append(('verify', path, credential))
            return _fake_fetch(path, credential)

        def install(_home, selected, _personal, _features, *, unified, progress):
            progress('1 / 2 · Pi CLI')
            self.timeline.append(('install', tuple(selected), unified))
            if 'opencode' in selected:
                detected['opencode'] = '/usr/bin/opencode'
                return {'pi': 'fixture failure'}
            detected['pi'] = '/usr/bin/pi'
            return {}

        def on_render(screens, checked, apply, done):
            if len(screens) == 1:
                apply(['opencode', 'pi', 'chatgpt'])
            else:
                self.assertEqual(list(checked), ['pi'])
                self.assertEqual(screens[-1]['opencode'].state, 'ready')
                self.assertEqual(screens[-1]['pi'].detail, 'fixture failure')
                done.append('配置已完成，可以打开客户端使用')
                apply(checked)

        self.drive(detected, key=key, on_render=on_render, install=install, lookup=lookup)
        self.assertEqual(self.timeline, [
            ('verify', '/v1/models', key), ('install', ('opencode', 'pi'), True),
            ('configure', ('opencode',), key, True),
            ('verify', '/v1/models', key), ('install', ('pi',), True),
            ('configure', ('pi',), None, True),
        ])

    def test_expired_authorization_stops_before_any_download(self):
        from engine import SetupError

        key = 'test-expired-onboarding-code'

        def lookup(path, credential):
            self.timeline.append(('verify', path, credential))
            raise SetupError('AUTH_DENIED', http_status=401)

        def on_render(_screens, _checked, apply, done):
            done.append('输入授权码（AURELIS Key）')
            apply(['pi'])

        self.drive({}, key=key, on_render=on_render, lookup=lookup)
        self.assertEqual(self.timeline, [('verify', '/v1/models', key)])

    def test_replacement_key_reaches_setup_even_when_previous_authorization_is_unusable(self):
        def on_render(screens, checked, apply, done):
            self.assertEqual(screens[0]['codex'].state, 'installed')
            done.append('配置已完成，可以打开客户端使用')
            apply(['codex'])
        for code in ('AUTH_REQUIRED', 'AUTH_DENIED'):
            with self.subTest(code=code):
                self.drive({'codex': '/usr/bin/codex'}, key='replacement-fixture', configured={'codex': {}},
                           auth_error=code, on_render=on_render)
                self.assertEqual(self.timeline, [('configure', ('codex',), 'replacement-fixture', True)])

    def test_three_clients_and_sandbox_warning_fit_after_install(self):
        def on_render(screens, checked, apply, done):
            done.append('配置已完成，可以打开客户端使用')
            apply(['codex'])
        with patch('linux_sandbox.problem', return_value='缺少用于运行命令的组件。'), \
                patch('linux_sandbox.can_repair', return_value=False):
            self.drive(dict.fromkeys(('codex', 'opencode', 'pi'), '/bin/true'),
                       configured={'pi': {}, 'opencode': {}}, on_render=on_render)
        self.assertLessEqual(*self.final_bounds)
        self.assertIn('添加应用', self.final_buttons)
        self.assertIn('更多设置', self.final_buttons)
        self.assertNotIn('Claude 本地环境', self.final_buttons)

    def test_reopen_added_app_uses_saved_authorization_and_leaves_ready_app_out(self):
        def on_render(screens, checked, apply, done):
            self.assertEqual(checked, [])
            self.assertEqual(screens[0]['codex'].state, 'ready')
            self.assertEqual(screens[0]['pi'].state, 'installed')
            done.append('配置已完成，可以打开客户端使用')
            apply(['pi', 'codex'])

        self.drive({'codex': '/usr/bin/codex', 'pi': '/usr/bin/pi'}, configured={'codex': {}}, on_render=on_render)
        self.assertEqual(self.timeline, [('configure', ('pi',), None, True)])


@unittest.skipUnless(sys.platform == 'linux', 'Linux only')
class AppCenterRosterTests(unittest.TestCase):
    def test_managed_pi_desktop_uses_only_native_system_libraries(self):
        home = Path('/fixture')
        all_libraries = linux_setup.PI_DESKTOP_SYSTEM_LIBRARIES
        cache = '\n'.join(f'\t{name} (libc6,x86-64) => /lib/x86_64-linux-gnu/{name}'
                          for name in all_libraries if name != 'libnspr4.so')
        cache += '\n\tlibnspr4.so (libc6) => /lib/i386-linux-gnu/libnspr4.so\n'
        with patch.dict(os.environ, {}, clear=True), \
                patch('linux_setup.shutil.which', return_value='/usr/sbin/ldconfig'), \
                patch('linux_setup.subprocess.run') as run:
            run.return_value = subprocess.CompletedProcess([], 0, cache)
            managed = linux_setup.linux_apps.install_root(home) / 'pi-desktop/bin/pi-desktop'
            self.assertEqual(linux_setup.pi_desktop_missing_libraries(home, managed), ('libnspr4.so',))
            self.assertEqual(linux_setup.pi_desktop_missing_libraries(home, '/usr/bin/pi-desktop'), ())
            run.return_value.stdout += '\tlibnspr4.so (libc6,x86-64) => /lib/x86_64-linux-gnu/libnspr4.so\n'
            self.assertEqual(linux_setup.pi_desktop_missing_libraries(home, managed), ())
            run.return_value.returncode = 1
            self.assertEqual(linux_setup.pi_desktop_missing_libraries(home, managed), ())
            run.side_effect = subprocess.TimeoutExpired('ldconfig', 2)
            self.assertEqual(linux_setup.pi_desktop_missing_libraries(home, managed), ())

    def test_blocked_desktop_install_does_not_pull_pi_cli_unless_selected(self):
        detected = {}

        def install(_home, name):
            detected[name] = '/fixture/' + name

        with patch('linux_setup.detect', side_effect=lambda _home: dict(detected)), \
                patch('linux_setup.pi_desktop_missing_libraries', return_value=('libnspr4.so',)), \
                patch('linux_setup.linux_apps.install_client', side_effect=install):
            home = Path('/fixture')
            self.assertEqual(linux_setup.install_selected_clients(home, ('pi-desktop',), False, unified=True),
                             {'pi-desktop': linux_setup.PI_DESKTOP_RUNTIME_HINT})
            self.assertEqual(detected, {})
            self.assertEqual(linux_setup.install_selected_clients(home, ('pi-desktop', 'pi'), False, unified=True),
                             {'pi-desktop': linux_setup.PI_DESKTOP_RUNTIME_HINT})
            self.assertEqual(detected, {'pi': '/fixture/pi'})

    def test_incremental_setup_uses_saved_authorization_and_keeps_prior_profile_byte_for_byte(self):
        from test_coexist import KEY, _fake_fetch
        import build

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            archive = home / 'setup.pyz'
            archive.write_bytes(b'fixture archive')
            detected = {'codex': '/bin/true', 'pi': '/bin/true', 'opencode': '/bin/true'}
            auth = home / '.codex/auth.json'
            auth.parent.mkdir()
            auth.write_text('{"auth_mode": "chatgpt"}', encoding='utf-8')
            auth_bytes = auth.read_bytes()
            with patch.dict(os.environ, {'HOME': str(home)}, clear=True), \
                    patch.object(sys, 'argv', [str(archive)]), \
                    patch('linux_setup.desktop', return_value=home / 'Desktop'), \
                    patch('linux_setup.detect', return_value=detected), \
                    patch('linux_setup.get_json', side_effect=_fake_fetch):
                app = linux_setup.LinuxFleet(home, 'unified', None, unified=True)
                app.setup(build.merge_source(), KEY, selected_clients=('codex',), preserve_unselected=True)
                old_files = (*app.config_files('codex'), app.menu_path('codex'))
                snapshot = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in old_files}
                ready, skipped = app.setup(build.merge_source(), selected_clients=('pi',), preserve_unselected=True)
                self.assertFalse(skipped)
                self.assertIn('Pi CLI', ready)
                self.assertEqual(set(app.clients()), {'codex', 'pi'})
                self.assertEqual(app.read_device(app.name), KEY)
                self.assertEqual(auth.read_bytes(), auth_bytes)
                for path, recorded in snapshot.items():
                    self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), recorded)


@unittest.skipUnless(sys.platform == 'linux', 'Linux only')
class ManagedLaunchTests(unittest.TestCase):
    def test_opencode_tui_uses_existing_private_config_directory(self):
        import linux_profiles
        from engine import UNIFIED_BASE, UNIFIED_KEY_ENV
        for extension, config, flag in [('json', '{"provider": {}}', '--pure'),
                                        ('jsonc', '{}', '--standalone')]:
            with self.subTest(extension=extension), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                folder = root / 'opencode/config/opencode'
                folder.mkdir(parents=True)
                (folder / ('opencode.' + extension)).write_text(config)
                env, args = linux_profiles.launch(root, 'opencode', UNIFIED_BASE, ['gpt-5.6-luna'],
                                                  UNIFIED_KEY_ENV, 'x' * 32, unified=True)
                self.assertEqual(env['OPENCODE_CONFIG_DIR'], str(folder))
                self.assertEqual(args, [flag])
                self.assertEqual(env['OPENCODE_DISABLE_PROJECT_CONFIG'], '1')

    def test_unified_cli_menu_uses_current_package_with_explicit_source(self):
        for prefix in ([], ['/usr/bin/xterm', '-fa', 'monospace', '-e']):
            with self.subTest(prefix=prefix), patch.object(linux_setup.linux_apps, 'terminal_override',
                                                          return_value=prefix or None):
                self._check_cli_dispatch(prefix)

    def _check_cli_dispatch(self, prefix):
        import shlex
        import unified_access
        with tempfile.TemporaryDirectory(prefix='workspace with spaces ') as folder, \
                patch.object(sys, 'argv', ['/usr/share/aurelis-setup/setup.pyz']), \
                patch.object(subprocess, 'run') as dispatch:
            def check_entry(args, **kwargs):
                data = Path(args[2]).read_text()
                line = next(line for line in data.splitlines() if line.startswith('Exec='))
                self.assertIn('Terminal=false' if prefix else 'Terminal=true', data)
                argv = shlex.split(line[5:])
                self.assertEqual(argv[:len(prefix) + 2], [*prefix, sys.executable, '-I'])
                command = argv[len(prefix) + 2:]
                self.assertEqual(command, [sys.argv[0], '--cli', '--source', 'unified',
                                           'launch', 'opencode', '--project', '%f'])
                self.assertEqual(args[3:], [folder])
                sys.argv[:] = command[:-1] + [folder]
                self.assertEqual(unified_access.resolve({'unified': (None, {})}, False), ('unified', None))
                self.assertEqual(sys.argv[1:], ['--cli', 'launch', 'opencode', '--project', folder])
            dispatch.side_effect = check_entry
            linux_setup.open_project_client(Path(folder) / 'old/setup.pyz', 'opencode', folder, unified=True)
            dispatch.assert_called_once()

    @patch.object(linux_setup.linux_apps, 'terminal_override', return_value=None)
    def test_menu_uses_home_for_cli_and_retains_bound_gui_and_other_sources(self, _terminal):
        import shlex
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(sys, 'argv', ['/usr/share/aurelis-setup/setup.pyz']), \
                patch.object(subprocess, 'run') as dispatch:
            home = Path(directory)
            bound = home / 'saved/setup.pyz'
            def capture(args, **kwargs):
                data = Path(args[2]).read_text()
                line = next(line for line in data.splitlines() if line.startswith('Exec='))
                return shlex.split(line[5:])[2:], args[3:]
            for name, unified in [('pi', True), ('codex', True), ('chatgpt', True),
                                  ('opencode-desktop', True), ('opencode', False)]:
                with self.subTest(name=name, unified=unified), patch.object(Path, 'home', return_value=home):
                    commands = []
                    dispatch.side_effect = lambda *a, **kw: commands.append(capture(*a, **kw))
                    linux_setup.open_project_client(bound, name, None, unified=unified)
                    if unified and name in ('pi', 'codex'):
                        self.assertEqual(commands, [([sys.argv[0], '--cli', '--source', 'unified', 'launch',
                                                      name, '--project', '%f'], [directory])])
                    else:
                        self.assertEqual(commands, [([str(bound), '--launch', name], [])])
