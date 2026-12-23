"""First install and later additions must require an explicit, scoped selection."""
import gc
import os
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import Mock, patch

import app_center
from app_center import AppRow
import unified_access


class Defaults(unittest.TestCase):
    def test_prefer_existing_then_one_installable_desktop(self):
        desktop = AppRow('codex-desktop', 'Codex', 'install')
        cli = AppRow('pi-cli', 'Pi', 'installed')
        other = AppRow('newmax', 'NewMax', 'manual')
        self.assertEqual(app_center.preferred([other, desktop, cli]), ['pi-cli'])
        self.assertEqual(app_center.preferred([other, desktop]), ['codex-desktop'])
        self.assertEqual(app_center.preferred([other]), [])
        self.assertEqual(app_center.preferred([AppRow('pi', 'Pi', 'ready'), desktop]), [])

    def test_estimate_does_not_treat_unknown_as_zero(self):
        known = AppRow('chatgpt', 'Codex App', 'install', size_mb=530)
        other = AppRow('pi', 'Pi', 'install')
        self.assertIn('另有 1 项大小未知', app_center.selection_text([known, other])[0])
        self.assertIn('由安装源决定', app_center.selection_text([other])[0])
        self.assertIn('无需重复安装', app_center.selection_text([AppRow('pi', 'Pi', 'installed')])[0])


def walk(root):
    for w in root.winfo_children():
        yield w
        yield from walk(w)


@unittest.skipUnless(os.name == 'nt' or os.environ.get('DISPLAY'), 'needs Tk')
class CenterWidgets(unittest.TestCase):
    def setUp(self):
        gc.collect()

    def test_choice_boundaries_and_refresh(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        apply, refresh, manual = Mock(), Mock(), Mock()
        rows = [AppRow('codex', 'Codex', 'ready'), AppRow('claude', 'Claude', 'blocked'),
                AppRow('newmax', 'NewMax', 'manual', action=manual, action_label='查看说明'),
                AppRow('pi', 'Pi', 'install'), AppRow('opencode', 'OpenCode', 'installed')]
        frame = app_center.render(root, rows, on_apply=apply, on_refresh=refresh, checked=[])
        frame.pack()
        root.update()
        buttons = {w['text']: w for w in walk(root) if isinstance(w, tk.Button)}
        choices = {w['text']: w for w in walk(root) if isinstance(w, tk.Checkbutton)}
        self.assertEqual(set(choices), {'Pi', 'OpenCode'})
        action = buttons['选择应用后继续']
        self.assertEqual(action['state'], 'disabled')
        buttons['全选可用'].invoke()
        self.assertEqual(action['text'], '一键安装并接入')
        buttons['清空'].invoke()
        action.invoke()
        buttons['重新检测'].invoke()
        refresh.assert_called_once_with([])
        choices['Pi'].invoke()
        buttons['重新检测'].invoke()
        refresh.assert_called_with(['pi'])
        buttons['推荐选择'].invoke()
        self.assertEqual(action['text'], '接入所选应用')
        apply.assert_not_called()
        manual.assert_not_called()
        action.invoke()
        apply.assert_called_once_with(['opencode'])
        buttons['全选可用'].invoke()
        action.invoke()
        apply.assert_called_with(['pi', 'opencode'])
        buttons['查看说明'].invoke()
        manual.assert_called_once_with()

    def test_center_scroll_does_not_hide_actions(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        rows = [AppRow(str(i), 'Tool ' + str(i), 'install') for i in range(20)]
        panel = app_center.render(root, rows, on_apply=Mock(), on_refresh=Mock(), on_more=Mock())
        panel.pack()
        root.update()
        canvas = next(w for w in walk(root) if isinstance(w, tk.Canvas))
        self.assertLess(canvas.yview()[1], 1)
        if os.name != 'nt':
            canvas.event_generate('<Button-5>')
        else:
            canvas.event_generate('<MouseWheel>', delta=-120)
        root.update()
        self.assertGreater(canvas.yview()[0], 0)
        for button in (w for w in walk(root) if isinstance(w, tk.Button)):
            self.assertLessEqual(button.winfo_rooty() + button.winfo_height(), root.winfo_screenheight())

    def test_missing_browser_fallback_requires_user_before_copy(self):
        root = Mock()
        with patch('webbrowser.open', return_value=False), patch('tkinter.messagebox.askyesno', side_effect=[False, True]):
            app_center.show_instructions(root, 'https://example.org/install')
            root.clipboard_clear.assert_not_called()
            app_center.show_instructions(root, 'https://example.org/install')
            root.clipboard_append.assert_called_once_with('https://example.org/install')

    def test_saved_setup_enters_center_without_key_or_request(self):
        def use_saved(root):
            self.addCleanup(gc.collect)
            opens = [w for w in walk(root) if isinstance(w, ttk.Button) and w['text'] == '打开应用中心']
            if len(opens) != 1:
                root.destroy()
                self.fail('saved entry missing')
            opens[0].invoke()
        with patch.object(tk.Tk, 'mainloop', use_saved), \
                patch.object(unified_access, '_clock_check_worker'), \
                patch.object(unified_access, '_resolve_for_gui') as resolve:
            self.assertEqual(unified_access.choose({'unified': (None, {})}, ['unified']), ('unified', None))
            resolve.assert_not_called()
