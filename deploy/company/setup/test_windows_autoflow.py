"""Exercise the Windows onboarding controller with Tk and bounded local fixtures."""
import gc
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from engine import SetupError
from launcher import Window
from ui_theme import OnboardingProgress
from windows_apps import APPS


@unittest.skipUnless(os.name == 'nt' or os.getenv('DISPLAY'), 'requires Tk desktop')
class WindowsAutoflowTests(unittest.TestCase):
    def setUp(self):
        # Finalize the previous Tk interpreter on its owner thread before starting a worker.
        gc.collect()
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.home = Path(directory)
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.close)
        self.apps = Mock(APPS=APPS)
        self.apps.automatic_install_blocker.return_value = ''
        self.apps.install_selection.return_value = {}
        self.center = self.enterContext(patch('app_center.render', side_effect=lambda parent, *a, **k: tk.Frame(parent)))
        self.apps.detected_apps.return_value = tuple(a for a in APPS if a.id == 'codex-cli')
        self.fleet = Mock(saved=[], left=[], conflicts=[], names={}, codex_effort_fallback=None)
        self.fleet.run.return_value = ([], [])
        self.enterContext(patch('windows_claude.GPTFleet', return_value=self.fleet))
        self.scan = self.enterContext(patch.object(Window, '_scan_existing', return_value={}))
        self.enterContext(patch('launcher.write_report', return_value=(None, 'Report', 'Summary')))
        self.diagnostics = Mock()
        self.diagnostics.RESCAN = 'rescan'
        self.diagnostics.needs_agent.side_effect = lambda code, key: code == 'INTERNAL'
        self.diagnostics.diagnose.return_value = '已生成下一步检查建议。'
        self.enterContext(patch.dict(sys.modules, {'onboarding': self.diagnostics}))
        self.transitions = []
        update_stage = OnboardingProgress.update_stage

        def trace(widget, stage, detail=''):
            self.transitions.append((stage, threading.get_ident()))
            return update_stage(widget, stage, detail)

        self.enterContext(patch.object(OnboardingProgress, 'update_stage', trace))

    def close(self):
        for callback in self.root.tk.splitlist(self.root.tk.call('after', 'info')):
            self.root.after_cancel(callback)
        self.root.destroy()

    def open_window(self, *, key='test-key', cleanup=False, select=True, selected=('codex-cli',)):
        win = Window(self.root, 'unified', False, 'merge', self.home / '.codex',
                     self.home / 'reports', unified=True, apps=self.apps, user_home=self.home,
                     initial_key=key, cleanup=cleanup)
        def wait():
            self.root.update()
            deadline = time.monotonic() + 5
            while win.busy and time.monotonic() < deadline:
                time.sleep(0.015)
                self.root.update()
            self.assertFalse(win.busy)

        wait()
        if select and self.center.called:
            self.center.call_args.kwargs['on_apply'](selected)
            wait()
        return win

    def test_key_flows_into_single_automatic_configuration(self):
        def apply(*, progress, **kwargs):
            progress('configure')
            progress('verify')
            return ['Codex App'], []
        self.fleet.run.side_effect = apply
        self.enterContext(patch.object(Window, 'opening', return_value=''))
        self.enterContext(patch.object(Window, '_center_ready', side_effect=[{}, {'codex-cli': Mock()}]))
        win = self.open_window()
        stages = [stage for stage, _ in self.transitions]
        self.assertEqual(stages[:2], ['detect', 'protect'])
        self.assertEqual(stages[stages.index('verify') - 2:stages.index('verify') + 1],
                         ['authorize', 'configure', 'verify'])
        self.assertTrue(all(thread == threading.get_ident() for _, thread in self.transitions))
        self.fleet.run.assert_called_once()
        self.assertEqual(self.fleet.run.call_args.kwargs['supplied'], 'test-key')
        self.assertEqual(win.heading['text'], '应用中心')
        self.assertIn('已完成', win.text['text'])
        self.assertIsNone(win._onboarding)
        self.diagnostics.diagnose.assert_not_called()

    def test_responses_only_key_reports_unverified_claude_and_preserves_retry(self):
        self.apps.detected_apps.return_value = tuple(
            app for app in APPS if app.id in ('codex-cli', 'claude-gpt')
        )
        self.fleet.run.return_value = (['Codex CLI'], [])
        self.fleet.access_context.models_for.side_effect = lambda kind: (
            () if kind == 'messages' else ('fixture-model',)
        )
        ready = self.enterContext(patch.object(Window, '_center_ready', side_effect=[
            {}, {'codex-cli': Mock()},
        ]))
        win = self.open_window(selected=('codex-cli', 'claude-gpt'))
        self.assertEqual(ready.call_count, 2)
        self.assertIn('部分', win.text['text'])
        kwargs = self.center.call_args.kwargs
        self.assertEqual(kwargs['checked'], ('claude-gpt',))
        rows = {row.id: row for row in self.center.call_args.args[1]}
        self.assertEqual(rows['codex-cli'].state, 'ready')
        self.assertEqual(rows['claude-gpt'].state, 'installed')
        self.assertIn('Claude Code', rows['claude-gpt'].detail)
        self.assertEqual(self.fleet.run.call_args.kwargs['selected_clients'], {'codex-cli', 'claude-gpt'})

    def test_unreadable_config_stops_before_writing_or_contacting_agent(self):
        self.scan.return_value = None
        win = self.open_window()
        self.assertEqual(win.heading['text'], '暂时无法检查原有设置')
        self.fleet.run.assert_not_called()
        self.diagnostics.diagnose.assert_not_called()

    def test_known_setup_error_uses_local_guidance(self):
        self.fleet.run.side_effect = SetupError('CONFIG_BUSY')
        win = self.open_window()
        self.assertEqual(win.heading['text'], '接入未完成')
        self.assertIn('配置正在使用', win.text['text'])
        self.assertEqual(win.supplied, 'test-key')
        self.diagnostics.diagnose.assert_not_called()
        self.fleet.run.assert_called_once()

    def test_unexpected_failure_displays_diagnosis_without_replaying_setup(self):
        self.fleet.run.side_effect = RuntimeError('private detail')
        win = self.open_window()
        self.assertEqual(self.transitions[-1], ('diagnose', threading.get_ident()))
        self.diagnostics.diagnose.assert_called_once_with(
            'INTERNAL', 'test-key', platform='windows', clients=('codex-cli',), stage='configure')
        self.assertIn('已生成下一步检查建议。', win.text['text'])
        self.assertNotIn('private detail', win.text['text'])
        self.fleet.run.assert_called_once()

    def test_diagnostic_failure_preserves_original_error(self):
        self.fleet.run.side_effect = RuntimeError('private detail')
        self.diagnostics.diagnose.side_effect = RuntimeError('diagnostic failed')
        win = self.open_window()
        self.assertEqual(win.heading['text'], '接入未完成')
        self.assertIn('复制给 Agent', [button['text'] for button, _ in win._buttons])
        self.fleet.run.assert_called_once()

    def test_starting_with_saved_authorization_does_not_send_a_diagnostic_request(self):
        self.fleet.run.side_effect = RuntimeError()
        win = self.open_window(key=None)
        self.assertEqual(win.heading['text'], '接入未完成')
        self.diagnostics.diagnose.assert_not_called()

    def test_agent_can_ask_for_one_read_only_rescan(self):
        self.apps.detected_apps.side_effect = [RuntimeError(), self.apps.detected_apps.return_value]
        self.diagnostics.diagnose.return_value = self.diagnostics.RESCAN
        self.open_window(select=False)
        self.assertEqual(self.apps.detected_apps.call_count, 2)
        self.apps.install_app.assert_not_called()
        self.diagnostics.diagnose.assert_called_once_with(
            'INTERNAL', 'test-key', platform='windows', clients=(), stage='detect')
        self.assertIn(('repair', threading.get_ident()), self.transitions)
        self.fleet.run.assert_not_called()

    def test_failed_rescan_does_not_retry_again(self):
        self.apps.detected_apps.side_effect = RuntimeError()
        self.diagnostics.diagnose.return_value = self.diagnostics.RESCAN
        win = self.open_window()
        self.assertEqual(self.apps.detected_apps.call_count, 2)
        self.diagnostics.diagnose.assert_called_once()
        self.assertEqual(win.heading['text'], '接入未完成')
        self.fleet.run.assert_not_called()

    def test_config_write_error_cannot_replay_setup_or_request_rescan(self):
        self.fleet.run.side_effect = RuntimeError()
        self.diagnostics.diagnose.return_value = self.diagnostics.RESCAN
        self.open_window()
        self.assertEqual(self.apps.detected_apps.call_count, 2)
        self.fleet.run.assert_called_once()
        self.assertNotIn(('repair', threading.get_ident()), self.transitions)

    def test_cleanup_never_uses_diagnosis(self):
        self.fleet.run.side_effect = RuntimeError('cleanup failed')
        win = self.open_window(cleanup=True)
        self.assertEqual(win.heading['text'], '清理未完成')
        self.diagnostics.diagnose.assert_not_called()
        self.assertEqual(self.transitions, [])
