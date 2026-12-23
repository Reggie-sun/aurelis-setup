"""Regression tests for shared AURELIS UI theme, launcher layout, and egress console."""
import gc
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ui_theme


class UiThemeTests(unittest.TestCase):
    def test_palette_and_brand_assets_present(self):
        for key in ('bg', 'surface', 'line', 'ink', 'accent', 'gold', 'ok', 'warn', 'danger'):
            self.assertTrue(ui_theme.PALETTE[key].startswith('#'), key)
        self.assertGreater(len(ui_theme.BRAND_PNG_36), 500)
        self.assertGreater(len(ui_theme.BRAND_PNG_48), 500)
        self.assertIn('ui_theme', __import__('build_windows').MODULES)

    @unittest.skipUnless(os.name == 'nt' or os.getenv('DISPLAY'), 'needs Tk desktop')
    def test_egress_dialog_renders_and_toggles_cleanly(self):
        import tkinter as tk
        import egress_browser as eb
        import egress_core as core
        import egress_setup as es
        import egress_ui

        gc.collect()
        fake_state = {
            'client': core.MANAGED_CORE_ID,
            'mode': 'system-proxy',
            'expected_ipv4': '203.0.113.10',
            'mixed_port': 17896,
            'browser_port': 17897,
            'chained': False,
        }
        fake_live = {'configured': True, 'running': True, 'version': 'v1.19.21', 'client': core.MANAGED_CORE_ID}
        fake_browser = eb.BrowserInfo(id='chrome', family='chromium', label='Google Chrome', executable=Path('chrome.exe'))

        with tempfile.TemporaryDirectory() as tmp:
            root = tk.Tk()
            root.withdraw()
            try:
                with patch.object(es, 'load_egress_state', return_value=fake_state), \
                        patch.object(es, 'egress_status', return_value=fake_live), \
                        patch.object(eb, 'detect_browser', return_value=fake_browser), \
                        patch.object(core, 'detect_system_proxy_conflict', return_value=None), \
                        patch.object(core, 'detect_tun_proxy_services', return_value=[]):
                    dlg = egress_ui.open_egress_dialog(root, 'demo-line', 'demo-line', home=Path(tmp))
                    dlg.update_idletasks()
                    self.assertGreater(dlg.winfo_reqwidth(), 400)
                    self.assertLess(dlg.winfo_reqheight(), 900)
                    dlg.destroy()
            finally:
                root.destroy()
        gc.collect()

    @unittest.skipUnless(os.name == 'nt' or os.getenv('DISPLAY'), 'needs Tk desktop')
    def test_launcher_egress_home_keeps_buttons_as_direct_actions_children(self):
        import tkinter as tk
        import egress_setup as es
        import launcher

        gc.collect()
        with tempfile.TemporaryDirectory() as tmp:
            root = tk.Tk()
            root.withdraw()
            try:
                with patch.object(es, 'load_egress_state', return_value=None), \
                        patch.object(launcher.Window, 'start', lambda self, *a, **kw: None):
                    win = launcher.Window(root, 'demo-line', False, '', Path(tmp), Path(tmp) / 'reports', 'demo-line')
                    win._auto_opened_egress = True
                    win.show_egress_only_home()
                    root.update_idletasks()
                    labels = [w['text'] for w in win.actions.winfo_children() if isinstance(w, tk.Button)]
                    self.assertEqual(
                        labels,
                        ['打开固定出口与专属浏览器', '下载 / 安装已适配客户端', '打开企业门户', '一键清理'],
                    )
            finally:
                root.destroy()
        gc.collect()

    @unittest.skipUnless(os.name != 'nt' and os.getenv('DISPLAY'), 'needs Linux Tk desktop')
    def test_linux_setup_and_project_view_render_with_ui_theme_without_clipping(self):
        import sys
        import tkinter as tk
        from tkinter import ttk
        import linux_project_view
        import linux_setup

        gc.collect()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            captured = {}
            real_tk = tk.Tk

            def make_root():
                root = real_tk()

                def inspect():
                    try:
                        root.update_idletasks()
                        panel = root.nametowidget('.!frame.!canvas.content')
                        captured['bg'] = root.cget('bg')
                        captured['panel_bg'] = panel.cget('bg')
                        captured['root_w'] = root.winfo_reqwidth()
                        captured['root_h'] = root.winfo_reqheight()
                        captured['primary_bgs'] = [
                            w.cget('bg') for w in panel.winfo_children()
                            if isinstance(w, tk.Button) and w.cget('bg') == ui_theme.PALETTE['accent']
                        ]
                        viewer = linux_project_view.open_project_report(root)
                        viewer.update_idletasks()
                        captured['viewer_bg'] = viewer.cget('bg')
                        captured['viewer_w'] = viewer.winfo_reqwidth()
                        captured['viewer_h'] = viewer.winfo_reqheight()
                        captured['choose_btn'] = any(
                            isinstance(item, ttk.Button) and item.cget('text') == '选择脱敏项目报告'
                            for p in viewer.winfo_children()
                            for bar in p.winfo_children()
                            for item in bar.winfo_children()
                        )
                        viewer.destroy()
                    except BaseException as exc:
                        captured['error'] = exc
                    finally:
                        root.destroy()

                root.after(40, inspect)
                return root

            with patch('pathlib.Path.home', return_value=home), \
                    patch.object(sys, 'argv', ['setup.pyz']), \
                    patch('tkinter.Tk', side_effect=make_root), \
                    patch('linux_setup.detect', return_value={'codex': '/usr/bin/codex'}), \
                    patch('linux_setup.get_json', side_effect=AssertionError('offline')):
                rc = linux_setup.main('unified', None, {}, unified=True)
            self.assertEqual(rc, 0)
            if 'error' in captured:
                raise captured['error']
            self.assertEqual(captured['bg'], ui_theme.PALETTE['bg'])
            self.assertEqual(captured['panel_bg'], ui_theme.PALETTE['surface'])
            self.assertGreater(captured['root_w'], 400)
            self.assertLess(captured['root_h'], 900)
            self.assertEqual(len(captured['primary_bgs']), 1)
            self.assertEqual(captured['viewer_bg'], ui_theme.PALETTE['bg'])
            self.assertGreater(captured['viewer_w'], 500)
            self.assertLess(captured['viewer_h'], 900)
            self.assertTrue(captured['choose_btn'])
        gc.collect()

    @unittest.skipUnless(os.name == 'nt' or os.getenv('DISPLAY'), 'needs Tk desktop')
    def test_unified_access_choose_follows_zero_friction_protocol(self):
        import tkinter as tk
        from tkinter import ttk
        import unified_access

        gc.collect()
        captured = {}
        real_tk = tk.Tk

        def walk(w):
            yield w
            for c in w.winfo_children():
                yield from walk(c)

        def is_packed(widget, stop):
            cur = widget
            while cur is not None and cur != stop:
                if not cur.winfo_manager():
                    return False
                cur = cur.master
            return True

        def make_root():
            root = real_tk()

            def inspect():
                try:
                    root.update_idletasks()
                    labels = [w.cget('text') for w in walk(root) if isinstance(w, tk.Label)]
                    captured['labels'] = labels
                    captured['visible_btns'] = [
                        w.cget('text') for w in walk(root)
                        if isinstance(w, ttk.Button) and is_packed(w, root)
                    ]
                    captured['h_collapsed'] = root.winfo_reqheight()
                    toggle = next(w for w in walk(root) if isinstance(w, tk.Button) and '更多选项' in w.cget('text'))
                    toggle.invoke()
                    root.update_idletasks()
                    captured['expanded_btns'] = [
                        w.cget('text') for w in walk(root)
                        if isinstance(w, ttk.Button) and is_packed(w, root)
                    ]
                    captured['h_expanded'] = root.winfo_reqheight()
                except BaseException as exc:
                    captured['error'] = exc
                finally:
                    root.destroy()

            root.after(40, inspect)
            return root

        with patch('tkinter.Tk', side_effect=make_root):
            unified_access.choose({unified_access.UNIFIED_LINE: (None, {})}, {})
        if 'error' in captured:
            raise captured['error']
        joined = '\n'.join(captured['labels'])
        self.assertIn('在这台电脑上使用 AI', joined)
        self.assertIn('授权码', joined)
        self.assertIn('授权码仅保存在本机', joined)
        # Local tools must be reachable before entering a key or expanding more options.
        from assistant_update import VERSION
        self.assertEqual(captured['visible_btns'], ['一键接入', '免 Key 售后诊断', 'Claude 本地环境', '检查并更新 · ' + VERSION])
        self.assertIn('查看平台模型目录', captured['expanded_btns'])
        self.assertGreater(captured['h_expanded'], captured['h_collapsed'])
        gc.collect()

    @unittest.skipUnless(os.name == 'nt' or os.getenv('DISPLAY'), 'needs Tk desktop')
    def test_connect_rejects_double_click_and_recovers_after_network_failure(self):
        import tkinter as tk
        from tkinter import ttk
        import unified_access as access

        real_tk = tk.Tk
        def walk(widget):
            yield widget
            for child in widget.winfo_children():
                yield from walk(child)

        def make_root():
            root = real_tk()
            def submit():
                entry = next(w for w in walk(root) if isinstance(w, ttk.Entry))
                entry.insert(0, 'test-placeholder-credential')
                primary = next(w for w in walk(root) if isinstance(w, ttk.Button) and w['text'] == '一键接入')
                primary.invoke()
                primary.invoke()
                def retry():
                    if primary.instate(['disabled']):
                        root.after(25, retry)
                    else:
                        primary.invoke()
                root.after(25, retry)
            root.after(50, submit)
            root.after(3500, root.destroy)
            return root

        with patch('tkinter.Tk', side_effect=make_root), patch.object(access, '_clock_check_worker', lambda q: q.put({})), \
                patch.object(access, 'resolve_dynamic_line', side_effect=[OSError(), access.UNIFIED_LINE]) as resolve:
            result = access.choose(access.sources(), [])
        self.assertEqual(result, (access.UNIFIED_LINE, 'test-placeholder-credential'))
        self.assertEqual(resolve.call_count, 2)
