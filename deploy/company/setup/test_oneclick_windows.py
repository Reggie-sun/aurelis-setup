"""Regression coverage for Windows automatic onboarding screens."""
from hashlib import sha256
import json
import gc
import os
from pathlib import Path
import tempfile
import time
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from engine import SetupError
from launcher import Window
from windows_apps import APPS


@unittest.skipUnless(os.name == 'nt' or os.getenv('DISPLAY'), 'needs Tk desktop')
class OneClickWindowsTests(unittest.TestCase):
    def setUp(self):
        # Release the previous Tk interpreter on its owner thread before starting a worker.
        gc.collect()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.close_root)

    def close_root(self):
        for callback in self.root.tk.splitlist(self.root.tk.call('after', 'info')):
            self.root.after_cancel(callback)
        self.root.destroy()

    def wait(self, win):
        self.root.update()
        deadline = time.monotonic() + 5
        while win.busy and time.monotonic() < deadline:
            time.sleep(.02)
            self.root.update()
        self.assertFalse(win.busy)

    def window(self, apps):
        return Window(self.root, 'unified', False, 'merge', self.home / '.codex',
                      self.home / 'reports', unified=True, apps=apps, user_home=self.home)

    def configured_apps(self, ids):
        return tuple(app for app in APPS if app.id in ids)

    def fixture_apps(self):
        apps = Mock(APPS=APPS)
        apps.automatic_install_blocker.side_effect = lambda app, _: (
            '需要按官方说明安装。' if app.method == 'browser' else ''
        )
        return apps

    def shown_center(self):
        return self.enterContext(patch('app_center.render', side_effect=lambda parent, *a, **k: tk.Frame(parent)))

    def test_new_machine_lists_installers_without_installing(self):
        apps = self.fixture_apps()
        apps.detected_apps.return_value = ()
        renderer = self.shown_center()
        with patch.object(Window, 'start') as start:
            win = self.window(apps)
            self.wait(win)
            self.assertEqual(win.heading['text'], '应用中心')
            start.assert_not_called()
            apps.install_selection.assert_not_called()
            rows = {row.id: row for row in renderer.call_args.args[1]}
            self.assertEqual(rows['codex-desktop'].state, 'install')
            self.assertEqual(rows['newmax'].state, 'manual')
            self.assertEqual(rows['newmax'].action_label, '官方安装说明')

    def test_install_probe_io_error_only_blocks_affected_row_until_rescan(self):
        apps = self.fixture_apps()
        apps.detected_apps.return_value = ()
        renderer = self.shown_center()
        win = self.window(apps)
        self.wait(win)
        normal = apps.automatic_install_blocker.side_effect

        def probe(app, home):
            if app.id == 'codex-desktop':
                raise OSError('private disk path')
            return normal(app, home)

        apps.automatic_install_blocker.side_effect = probe
        win.show_app_center()
        rows = {row.id: row for row in renderer.call_args.args[1]}
        affected = rows['codex-desktop']
        self.assertEqual(affected.state, 'blocked')
        self.assertIn('重新检测', affected.detail)
        self.assertNotIn('private disk path', affected.detail)
        self.assertEqual(rows['newmax'].state, 'manual')
        self.assertEqual(rows['pi-cli'].state, 'install')
        renderer.call_args.kwargs['on_apply'](['codex-desktop'])
        self.assertFalse(win.busy)
        apps.install_selection.assert_not_called()

        apps.automatic_install_blocker.side_effect = normal
        renderer.call_args.kwargs['on_refresh'](['pi-cli'])
        self.wait(win)
        rows = {row.id: row for row in renderer.call_args.args[1]}
        self.assertEqual(rows['codex-desktop'].state, 'install')
        self.assertEqual(renderer.call_args.kwargs['checked'], ('pi-cli',))
        apps.install_selection.assert_not_called()

    def test_progress_replaces_entire_center_and_restores_action_area(self):
        apps = self.fixture_apps()
        apps.detected_apps.return_value = ()
        self.root.deiconify()
        win = self.window(apps)
        self.wait(win)
        self.assertEqual(win.heading['text'], '应用中心')
        win._show_onboarding('install', '正在安装应用')
        self.root.update()
        canvas = win._onboarding.canvas
        self.assertTrue(canvas.winfo_ismapped())
        self.assertLessEqual(canvas.winfo_rooty() + canvas.winfo_height(), self.root.winfo_screenheight())
        win.show_app_center()
        self.root.update()
        self.assertTrue(win.actions.winfo_ismapped())

    def test_selection_retries_only_missing_and_continues_partial(self):
        apps = self.fixture_apps()
        apps.detected_apps.side_effect = [(), self.configured_apps({'codex-cli'})]
        apps.install_selection.return_value = {'opencode-cli': 'fixture failure'}
        renderer = self.shown_center()
        with (patch.object(Window, 'start') as start, patch('launcher.webbrowser.open') as browser,
              patch('engine.prepare_unified') as authorize):
            win = self.window(apps)
            win.supplied = 'fixture-key'
            self.wait(win)
            renderer.call_args.kwargs['on_apply'](['codex-cli', 'opencode-cli', 'newmax', 'unknown', 'codex-cli'])
            self.wait(win)
            selected = apps.install_selection.call_args.args[0]
            self.assertEqual([app.id for app in selected], ['codex-cli', 'opencode-cli'])
            self.assertEqual(win._center_install_failures, {'opencode-cli': 'fixture failure'})
            start.assert_called_once_with(switch=False, isolated=True, selected_clients={'codex-cli'}, automatic=True)
            self.assertEqual(win.supplied, 'fixture-key')
            authorize.assert_called_once_with('fixture-key', probe_v1beta=False)
            browser.assert_not_called()
            win.screen('已检测到应用', '')

    def test_invalid_key_stops_download_and_leaves_selection_for_retry(self):
        apps = self.fixture_apps()
        apps.detected_apps.return_value = ()
        renderer = self.shown_center()
        with patch('engine.prepare_unified', side_effect=SetupError('AUTH_DENIED')) as authorize:
            win = self.window(apps)
            win.supplied = 'invalid-key'
            self.wait(win)
            renderer.call_args.kwargs['on_apply'](['codex-cli', 'opencode-cli'])
            self.wait(win)
            authorize.assert_called_once_with('invalid-key', probe_v1beta=False)
            apps.install_selection.assert_not_called()
            self.assertEqual(win.heading['text'], '暂未开始安装')
            self.assertIsNone(win.supplied)
            next(b for b, _ in win._buttons if b['text'] == '返回应用中心').invoke()
            self.assertEqual(renderer.call_args.kwargs['checked'], ('codex-cli', 'opencode-cli'))

    def test_manual_download_is_explicit_and_rescans_without_configuring(self):
        apps = self.fixture_apps()
        apps.detected_apps.side_effect = [(), self.configured_apps({'newmax'})]
        renderer = self.shown_center()
        with (patch.object(Window, 'start') as start, patch('launcher.webbrowser.open') as browser):
            win = self.window(apps)
            self.wait(win)
            rows = {row.id: row for row in renderer.call_args.args[1]}
            rows['newmax'].action()
            browser.assert_called_once_with(next(app.url for app in APPS if app.id == 'newmax'))
            renderer.call_args.kwargs['on_refresh'](['pi-cli'])
            self.wait(win)
            self.assertEqual(renderer.call_args.kwargs['checked'], ('pi-cli',))
            rows = {row.id: row for row in renderer.call_args.args[1]}
            self.assertEqual(rows['newmax'].state, 'installed')
            start.assert_not_called()

    def test_incremental_setup_uses_saved_auth_and_preserves_configured_rows(self):
        apps = self.fixture_apps()
        apps.detected_apps.return_value = self.configured_apps({'codex-cli', 'pi-cli'})
        apps.install_selection.return_value = {}
        renderer = self.shown_center()
        with (patch.object(Window, 'start') as start,
              patch.object(Window, '_center_ready', return_value={'codex-cli': Mock()})):
            win = self.window(apps)
            self.wait(win)
            self.assertIsNone(win.supplied)
            rows = {row.id: row for row in renderer.call_args.args[1]}
            self.assertEqual(rows['codex-cli'].state, 'ready')
            self.assertEqual(rows['pi-cli'].state, 'installed')
            renderer.call_args.kwargs['on_apply'](['codex-cli', 'pi-cli'])
            self.wait(win)
            apps.install_selection.assert_not_called()
            start.assert_called_once_with(switch=False, isolated=True, selected_clients={'pi-cli'}, automatic=True)
            win.screen('已检测到应用', '')

    def test_real_program_group_command_names_and_collision_slots(self):
        from windows_claude import GPTFleet
        import profiles

        folder = self.home / 'Redirected Programs' / 'AURELIS'
        folder.mkdir(parents=True)
        self.enterContext(patch('genai.program_group', return_value=folder))
        credential = 'local-fixture-test-key'
        fleet = GPTFleet(self.home, self.home / '.codex', self.home / 'Setup', 'unified',
                         route=None, models=(), unified=True, read_key=lambda _: credential)
        fleet.manifest.parent.mkdir(parents=True, exist_ok=True)
        apps = self.fixture_apps()
        found = self.configured_apps({'opencode-cli', 'pi-cli', 'dsh'})
        apps.detected_apps.return_value = found
        self.enterContext(patch.object(Window, '_center_fleet', return_value=fleet))
        self.shown_center()
        win = self.window(apps)
        self.wait(win)
        usual = profiles._isolated_entry(folder, 'opencode', 'unified', unified=True)
        actual = fleet.menu_entry(usual)
        taken = actual.with_name(actual.stem + ' (2).cmd')
        actual.write_bytes(b'not managed')
        unrelated = self.home / actual.name
        for path in (actual, taken, usual, unrelated):
            with self.subTest(path=path):
                path.write_bytes(b'controlled')
                fleet.manifest.write_text(json.dumps({
                    'line': 'unified', 'verified_unified_hash': sha256(credential.encode()).hexdigest(),
                    'files': {str(path): {'after_hash': sha256(b'controlled').hexdigest()}},
                }))
                ready = win._center_ready(found)
                if path == unrelated:
                    self.assertFalse(ready)
                    continue
                self.assertEqual(set(ready), {'opencode-cli'})
                with (patch('os.startfile', create=True) as start, patch('launcher.messagebox.showerror')):
                    ready['opencode-cli']()
                    start.assert_called_once_with(str(path))
                    path.write_bytes(b'changed')
                    ready['opencode-cli']()
                    self.assertEqual(start.call_count, 1)
                    self.assertFalse(win._center_ready(found))

    def test_managed_cli_is_ready_only_with_matching_key_and_enabled_state(self):
        apps = self.fixture_apps()
        apps.detected_apps.return_value = self.configured_apps({'codex-cli', 'codex-desktop'})
        renderer = self.shown_center()
        credential = 'local-fixture-test-key'
        from fleet import Fleet
        from types import SimpleNamespace
        with patch('windows_claude.GPTFleet') as factory:
            state = self.home / 'Setup' / 'unified'
            profile = state / 'profiles' / 'codex'
            profile.mkdir(parents=True)
            marker = profile / 'launch-enabled'
            manifest = state / 'installed.json'
            fleet = SimpleNamespace(
                home=self.home, profiles=profile.parent, manifest=manifest,
                name='AURELIS_API_KEY', read_key=lambda _: credential,
                cleanup_path=lambda: self.home / 'Desktop' / 'AURELIS cleanup.lnk',
                isolated_codex_state=marker, codex=profile,
            )
            fleet.validate_isolated_codex_profile = lambda files: Fleet.validate_isolated_codex_profile(fleet, files)
            fleet.provider = 'aurelis'
            factory.return_value = fleet
            win = self.window(apps)
            self.wait(win)

            catalog_bytes = json.dumps({'models': [{'slug': 'fixture-model'}]}).encode()
            catalog = profile / ('aurelis-' + sha256(catalog_bytes).hexdigest()[:16] + '.json')
            config = profile / 'config.toml'
            desktop_marker = profile.parent / 'codex-desktop' / 'launch-enabled.json'
            desktop_marker.parent.mkdir()
            desktop_marker.write_text(json.dumps({
                'enabled': True, 'base': 'https://aurelisapi.com/v1', 'models': ['fixture-model'],
            }))

            def render_status(*managed_files):
                manifest.write_text(json.dumps({
                    'line': 'unified',
                    'verified_unified_hash': sha256(credential.encode()).hexdigest(),
                    'files': {str(path): {'after_hash': sha256(path.read_bytes()).hexdigest()}
                              for path in managed_files},
                }))
                win.show_app_center()
                return {row.id: row.state for row in renderer.call_args.args[1]
                        if row.id in {'codex-cli', 'codex-desktop'}}

            marker.write_bytes(b'1\n')
            self.assertEqual(render_status(marker, desktop_marker),
                             {'codex-cli': 'installed', 'codex-desktop': 'installed'})
            config.write_text(
                'model = "fixture-model"\nmodel_provider = "aurelis"\n'
                'model_catalog_json = ' + json.dumps(str(catalog)) + '\n'
                '[model_providers.aurelis]\nname = "AURELIS"\n'
                'base_url = "https://aurelisapi.com/v1"\nenv_key = "AURELIS_API_KEY"\nwire_api = "responses"\n'
                'requires_openai_auth = false\n'
            )
            catalog.write_bytes(catalog_bytes)
            self.assertEqual(render_status(marker, desktop_marker, config, catalog),
                             {'codex-cli': 'ready', 'codex-desktop': 'ready'})
            win.supplied = 'different-fixture-key'
            win.show_app_center()
            self.assertTrue(all(row.state == 'installed' for row in renderer.call_args.args[1]
                                if row.id in {'codex-cli', 'codex-desktop'}))
            win.supplied = None
            config.unlink()
            win.show_app_center()
            self.assertTrue(all(row.state == 'installed' for row in renderer.call_args.args[1]
                                if row.id in {'codex-cli', 'codex-desktop'}))

    def test_foreign_claude_cannot_be_selected(self):
        roaming = self.home / 'AppData/Roaming'
        config = roaming / 'Claude/config-library/meta.json'
        config.parent.mkdir(parents=True)
        original = json.dumps({'appliedId': 'other-gw'})
        config.write_text(original)
        apps = self.fixture_apps()
        apps.detected_apps.return_value = self.configured_apps({'claude-desktop'})
        renderer = self.shown_center()
        with (patch.dict(os.environ, {'APPDATA': str(roaming)}), patch.object(Window, 'start') as start):
            win = self.window(apps)
            self.wait(win)
            rows = {row.id: row for row in renderer.call_args.args[1]}
            self.assertEqual(rows['claude-desktop'].state, 'blocked')
            renderer.call_args.kwargs['on_apply'](['claude-desktop'])
            start.assert_not_called()
            apps.install_selection.assert_not_called()
        self.assertEqual(config.read_text(), original)

    def test_unreadable_scan_never_overwrites_existing_settings(self):
        apps = Mock(APPS=APPS)
        apps.detected_apps.return_value = (next(a for a in APPS if a.id == 'codex-cli'),)
        with patch.object(Window, 'start') as start, patch.object(Window, '_scan_existing', return_value=None):
            win = self.window(apps)
            self.wait(win)
            self.assertEqual(win.heading['text'], '暂时无法检查原有设置')
            start.assert_not_called()


class InstallSelectionTests(unittest.TestCase):
    def test_installs_node_once_and_keeps_working_after_an_app_failure(self):
        import windows_apps as apps

        home = Path('/fixture')
        selected = [apps._BY_ID[app_id] for app_id in ('pi-cli', 'dsh', 'codex-cli', 'newmax')]
        visited = []
        def install(app_id, **options):
            self.assertFalse(options['open_official'])
            visited.append(app_id)
            if app_id == 'pi-cli':
                raise OSError('fixture failure')
            return 'installed'

        with (patch.object(apps, '_has_winget', return_value=True),
              patch.object(apps, 'node_status', return_value=('missing', None)),
              patch.object(apps, 'install_node') as node,
              patch.object(apps, 'install_app', side_effect=install)):
            failed = apps.install_selection(selected, home, progress=lambda _: None)
        node.assert_called_once_with(home=home, silent=True, open_official=False)
        self.assertEqual(visited, ['pi-cli', 'dsh', 'codex-cli'])
        self.assertEqual(set(failed), {'pi-cli', 'newmax'})
