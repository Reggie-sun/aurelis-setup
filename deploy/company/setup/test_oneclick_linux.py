"""GUI regression coverage for the Linux authorization-to-setup flow."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import linux_setup


@unittest.skipUnless(os.environ.get('DISPLAY'), 'needs Tk desktop')
class OneClickLinuxTests(unittest.TestCase):
    def run_screen(self, detected, initial_key, expected):
        import tkinter as tk
        from engine import SetupError

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            actual = []
            real_tk = tk.Tk

            def widgets(widget):
                yield widget
                for child in widget.winfo_children():
                    yield from widgets(child)

            def make_root():
                root = real_tk()

                def close():
                    for callback in root.tk.splitlist(root.tk.call('after', 'info')):
                        root.after_cancel(callback)
                    root.destroy()

                def inspect():
                    actual[:] = [
                        widget.cget('text') for widget in widgets(root)
                        if isinstance(widget, (tk.Label, tk.Button))
                    ]
                    if expected in actual:
                        close()
                    else:
                        root.after(30, inspect)

                root.after(30, inspect)
                root.after(2000, close)
                return root

            with patch.object(Path, 'home', return_value=home), \
                    patch.object(sys, 'argv', ['setup.pyz']), \
                    patch('tkinter.Tk', side_effect=make_root), \
                    patch('linux_setup.detect', return_value=detected), \
                    patch.object(linux_setup.LinuxFleet, 'setup', side_effect=SetupError('AUTH_DENIED')) as setup, \
                    patch('linux_setup.get_json', side_effect=AssertionError('unexpected network')):
                self.assertEqual(linux_setup.main('unified', None, {}, unified=True,
                                                  initial_key=initial_key), 0)
                self.assertIn(expected, actual)
                return setup.call_args_list, actual

    def test_authorization_runs_setup_without_second_button(self):
        credential = 'sk-test-local-placeholder'
        calls, texts = self.run_screen({'codex': '/usr/bin/codex'}, credential, '接入未完成')
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].args, ({}, credential))
        self.assertIn('重新输入授权码', texts)

    def test_no_installed_app_shows_install_prompt_without_attempt(self):
        calls, texts = self.run_screen({}, 'sk-test-local-placeholder', '请先安装 AI 应用')
        self.assertEqual(calls, [])
        self.assertIn('选择要安装的应用', texts)
        self.assertIn('重新检测', texts)

    def test_management_without_new_authorization_still_opens_home(self):
        calls, texts = self.run_screen({'codex': '/usr/bin/codex'}, None, 'AURELIS 接入')
        self.assertEqual(calls, [])
        self.assertIn('按客户端选择配置', texts)


if __name__ == '__main__':
    unittest.main()
