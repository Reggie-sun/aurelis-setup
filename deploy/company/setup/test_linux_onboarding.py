"""Linux onboarding GUI regression tests using an isolated home and fixture services."""
import gc
import os
from pathlib import Path
import sys
import tempfile
from threading import get_ident
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from engine import SetupError
import linux_setup
import ui_theme


class LinuxSetupProgressTests(unittest.TestCase):
    def test_stages_follow_authorization_and_configuration(self):
        trace = []
        with tempfile.TemporaryDirectory() as directory:
            app = linux_setup.LinuxFleet(Path(directory), 'unified', None, unified=True)

            def authorize(*_args, **_kwargs):
                trace.append('read catalog')
                return None, None, ()

            def configure(**kwargs):
                kwargs['source']('unified', None, None)
                trace.append('write configuration')
                return ['Pi'], []

            def emit(stage, _detail):
                trace.append(stage)

            with patch.object(linux_setup, 'detect', return_value={'pi': '/usr/bin/pi'}), \
                    patch.object(linux_setup, 'prepare_unified', side_effect=authorize), \
                    patch.object(app, 'run', side_effect=configure), \
                    patch.object(app, 'clients', side_effect=lambda: trace.append('check clients')), \
                    patch.object(Path, 'chmod'), patch.object(linux_setup.shutil, 'which', return_value=None):
                self.assertEqual(app.setup({}, 'fixture-key', progress=emit), (['Pi'], []))

            self.assertEqual(trace, ['protect', 'authorize', 'read catalog', 'configure',
                                     'write configuration', 'verify', 'check clients'])


@unittest.skipUnless(os.environ.get('DISPLAY'), 'needs Tk desktop')
class LinuxOnboardingTests(unittest.TestCase):
    def run_onboarding(self, detected, code, *, unknown=False, diagnostic_error=None,
                       detect_failures=0, rescan=False):
        import tkinter as tk
        # Finalize the previous Tk interpreter on its owner thread before starting a worker.
        gc.collect()

        ui_thread = get_ident()
        detection_threads = []
        stages = []
        observed = []
        key = 'sk-test-linux-onboarding-fixture'
        diagnose_threads = []
        real_tk = tk.Tk

        class Progress:
            def __init__(self, parent):
                self.parent = parent

            def update_stage(self, stage, detail=''):
                stages.append((stage, get_ident()))

        def detect(_home):
            detection_threads.append(get_ident())
            if len(detection_threads) <= detect_failures:
                raise OSError('fixture detection failure')
            return detected

        def setup(_merge, _key, *, progress, discovered, selected_clients, preserve_unselected):
            self.assertEqual(selected_clients, ('codex',))
            self.assertTrue(preserve_unselected)
            self.assertIs(discovered, detected)
            progress('protect', 'fixture')
            progress('authorize', 'fixture')
            if code != 'AUTH_DENIED':
                progress('configure', 'fixture')
            raise SetupError(code)

        def diagnose(*_args, **_kwargs):
            diagnose_threads.append(get_ident())
            if diagnostic_error:
                raise diagnostic_error
            return boundary.RESCAN if rescan else '已生成脱敏诊断'

        def widgets(widget):
            yield widget
            for child in widget.winfo_children():
                yield from widgets(child)

        title = '接入未完成' if detected else '应用中心'
        confirmed = False

        def root_factory():
            root = real_tk()

            def close():
                for callback in root.tk.splitlist(root.tk.call('after', 'info')):
                    root.after_cancel(callback)
                root.destroy()

            def inspect():
                nonlocal confirmed
                controls = {w.cget('text'): w for w in widgets(root) if isinstance(w, (tk.Label, tk.Button))}
                observed[:] = list(controls)
                if detected and not confirmed and '接入所选应用' in controls:
                    confirmed = True
                    controls['接入所选应用'].invoke()
                if title in observed:
                    close()
                else:
                    root.after(25, inspect)

            root.after(25, inspect)
            root.after(2500, close)
            return root

        agent = Mock(side_effect=diagnose)
        boundary = SimpleNamespace(needs_agent=Mock(return_value=unknown), diagnose=agent, RESCAN='fixture rescan')
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(Path, 'home', return_value=Path(directory)), \
                patch.object(sys, 'argv', ['setup.pyz']), \
                patch.dict(sys.modules, onboarding=boundary), \
                patch.object(ui_theme, 'OnboardingProgress', Progress), \
                patch.object(tk, 'Tk', side_effect=root_factory), \
                patch.object(linux_setup, 'detect', side_effect=detect), \
                patch.object(linux_setup.LinuxFleet, 'setup', side_effect=setup) as run_setup, \
                patch.object(linux_setup, 'get_json', side_effect=AssertionError('unexpected network')):
            self.assertEqual(linux_setup.main('unified', None, {}, unified=True, initial_key=key), 0)

        self.assertIn(title, observed)
        self.assertTrue(detection_threads)
        self.assertTrue(all(tid != ui_thread for tid in detection_threads))
        self.assertTrue(all(tid == ui_thread for _, tid in stages))
        self.assertNotIn(key, '\n'.join(observed))
        if detected and detect_failures < 2:
            self.assertEqual(run_setup.call_count, 1)
            self.assertEqual(run_setup.call_args.args, ({}, key))
        else:
            run_setup.assert_not_called()
            if not detected:
                self.assertEqual(len(detection_threads), 1)
        if unknown:
            if detect_failures:
                agent.assert_called_once_with('INTERNAL', key, platform='linux', clients=(), stage='detect')
                self.assertEqual(len(detection_threads), 3 if detect_failures == 1 and rescan else 2)
            else:
                agent.assert_called_once_with(code, key, platform='linux', clients=('codex',), stage='configure')
                self.assertEqual(len(detection_threads), 2)
            self.assertTrue(all(tid != ui_thread for tid in diagnose_threads))
        else:
            agent.assert_not_called()
        return [stage for stage, _ in stages], observed

    def test_known_authorization_failure_stays_local(self):
        stages, texts = self.run_onboarding({'codex': '/usr/bin/codex'}, 'AUTH_DENIED')
        self.assertEqual(stages, ['detect', 'detect', 'protect', 'authorize'])
        self.assertIn('重新输入授权码', texts)

    def test_unknown_failure_reports_diagnosis_without_replaying_setup(self):
        stages, texts = self.run_onboarding({'codex': '/usr/bin/codex'}, 'VERIFY_FAILED', unknown=True)
        self.assertEqual(stages, ['detect', 'detect', 'protect', 'authorize', 'configure', 'diagnose'])
        self.assertIn('已生成脱敏诊断', texts)
        self.assertIn('重试', texts)

    def test_diagnosis_unavailable_preserves_original_recovery(self):
        _, texts = self.run_onboarding({'codex': '/usr/bin/codex'}, 'VERIFY_FAILED', unknown=True,
                                       diagnostic_error=OSError('fixture failure'))
        self.assertNotIn('已生成脱敏诊断', texts)
        self.assertIn('重试', texts)

    def test_missing_app_skips_diagnosis_and_shows_install_choice(self):
        stages, texts = self.run_onboarding({}, 'CLIENT_MISSING')
        self.assertEqual(stages, ['detect'])
        self.assertNotIn('选择要安装的应用', texts)
        self.assertIn('重新检测', texts)

    def test_agent_can_retry_read_only_detection_once(self):
        stages, texts = self.run_onboarding({'codex': '/usr/bin/codex'}, 'AUTH_DENIED', unknown=True,
                                            detect_failures=1, rescan=True)
        self.assertEqual(stages, ['detect', 'diagnose', 'repair', 'detect', 'protect', 'authorize'])
        self.assertIn('重新输入授权码', texts)

    def test_rescan_failure_does_not_request_another_diagnosis(self):
        stages, texts = self.run_onboarding({'codex': '/usr/bin/codex'}, 'VERIFY_FAILED', unknown=True,
                                            detect_failures=2, rescan=True)
        self.assertEqual(stages, ['detect', 'diagnose', 'repair'])
        self.assertIn('重试', texts)

    def test_rescan_suggestion_after_setup_does_not_repeat_setup(self):
        stages, texts = self.run_onboarding({'codex': '/usr/bin/codex'}, 'VERIFY_FAILED', unknown=True,
                                            rescan=True)
        self.assertEqual(stages, ['detect', 'detect', 'protect', 'authorize', 'configure', 'diagnose'])
        self.assertIn('重试', texts)
