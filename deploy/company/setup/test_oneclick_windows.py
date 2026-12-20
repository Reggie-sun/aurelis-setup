"""Regression coverage for Windows automatic onboarding screens."""
import json
import os
from pathlib import Path
import tempfile
import time
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from launcher import Window
from windows_apps import APPS


@unittest.skipUnless(os.name == 'nt' or os.getenv('DISPLAY'), 'needs Tk desktop')
class OneClickWindowsTests(unittest.TestCase):
    def setUp(self):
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

    def test_no_apps_recommends_install_and_configures_after_install(self):
        apps = Mock(APPS=APPS)
        codex = next(a for a in APPS if a.id == 'codex-cli')
        apps.detected_apps.side_effect = [(), (codex,)]
        apps.install_app.return_value = 'installed'
        with patch.object(Window, 'start') as start:
            win = self.window(apps)
            self.wait(win)
            self.assertEqual(win.heading['text'], '需要先安装 AI 工具')
            primary = [button for button, is_primary in win._buttons if is_primary]
            self.assertEqual(len(primary), 1)
            start.assert_not_called()
            primary[0].invoke()
            self.wait(win)
            apps.install_app.assert_called_once_with(codex.id, personal=False)
            start.assert_called_once()

    def test_foreign_claude_only_is_preserved_without_selection_wall(self):
        roaming = self.home / 'AppData/Roaming'
        config = roaming / 'Claude/config-library/meta.json'
        config.parent.mkdir(parents=True)
        original = json.dumps({'appliedId': 'other-gw'})
        config.write_text(original)
        apps = Mock(APPS=APPS)
        apps.detected_apps.return_value = tuple(a for a in APPS if a.id == 'claude-desktop')
        with patch.dict(os.environ, {'APPDATA': str(roaming)}), patch.object(Window, 'start') as start:
            win = self.window(apps)
            self.wait(win)
        self.assertEqual(win.heading['text'], '已保留原有配置')
        self.assertEqual(config.read_text(), original)
        start.assert_not_called()
        self.assertEqual(sum(primary for _, primary in win._buttons), 1)
        self.assertIn('按工具选择 / 切换模式', [b['text'] for b, _ in win._buttons])



    def test_unreadable_scan_never_overwrites_existing_settings(self):
        apps = Mock(APPS=APPS)
        apps.detected_apps.return_value = (next(a for a in APPS if a.id == 'codex-cli'),)
        with patch.object(Window, 'start') as start, patch.object(Window, '_scan_existing', return_value=None):
            win = self.window(apps)
            self.wait(win)
            self.assertEqual(win.heading['text'], '暂时无法检查原有设置')
            start.assert_not_called()
