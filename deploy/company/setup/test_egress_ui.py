"""Unit and Xvfb smoke tests for egress_ui quota, env summary, and 1-click cloud flow."""
from __future__ import annotations

import gc
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SETUP_DIR = Path(__file__).resolve().parent
if str(SETUP_DIR) not in sys.path:
    sys.path.insert(0, str(SETUP_DIR))

import clock_sync
import egress_ui


class QuotaBadgeFormattingTests(unittest.TestCase):
    def test_missing_or_invalid_quota_never_crashes(self):
        for bad in (None, {}, [], 'invalid', 123):
            res = egress_ui.format_quota_badge(bad)
            self.assertFalse(res['present'])
            self.assertEqual(res['status'], 'unknown')
            self.assertEqual(res['tone'], 'neutral')
            self.assertEqual(res['notice'], '')
            self.assertTrue(res['text'])

    def test_bytes_usage_and_reset_day(self):
        gb = 1_000_000_000
        res = egress_ui.format_quota_badge({
            'status': 'ok',
            'used_bytes': 120 * gb,
            'limit_bytes': 500 * gb,
            'reset_day': 15,
        })
        self.assertTrue(res['present'])
        self.assertEqual(res['status'], 'ok')
        self.assertEqual(res['tone'], 'ok')
        self.assertEqual(res['text'], '已用 120 GB / 500 GB · 每月 15 日重置')
        self.assertEqual(res['notice'], '')
        self.assertEqual(res['reset_day'], 15)

    def test_gb_usage_near_limit_warns(self):
        res = egress_ui.format_quota_badge({
            'used_gb': 460,
            'limit_gb': 500,
            'reset_day': '8',
        })
        self.assertEqual(res['status'], 'warn')
        self.assertEqual(res['tone'], 'warn')
        self.assertEqual(res['text'], '已用 460 GB / 500 GB · 每月 8 日重置')
        self.assertIn('92%', res['notice'])
        self.assertIn('加购流量包', res['notice'])

    def test_quota_exceeded_with_reset_day(self):
        res = egress_ui.format_quota_badge({
            'status': 'quota_exceeded',
            'used_gb': 500,
            'limit_gb': 500,
            'reset_day': 15,
        })
        self.assertTrue(res['present'])
        self.assertEqual(res['status'], 'quota_exceeded')
        self.assertEqual(res['tone'], 'danger')
        self.assertEqual(
            res['notice'],
            '本月流量已用满，已暂停代理；将在每月 15 日自动重置，或联系客服加购流量包。',
        )
        self.assertIn('已用满 500 GB / 500 GB', res['text'])
        self.assertIn('每月 15 日重置', res['text'])

    def test_quota_exceeded_without_usage_or_reset_day(self):
        res = egress_ui.format_quota_badge({'status': 'quota_exceeded'})
        self.assertEqual(res['status'], 'quota_exceeded')
        self.assertEqual(res['tone'], 'danger')
        self.assertIn('本月流量已用满，已暂停代理', res['notice'])
        self.assertIn('加购流量包', res['notice'])

    def test_expired_suspended_revoked_statuses(self):
        expected = {
            'expired': '已到期',
            'suspended': '已暂停',
            'revoked': '已撤销',
        }
        for status, word in expected.items():
            with self.subTest(status=status):
                res = egress_ui.format_quota_badge({'status': status})
                self.assertTrue(res['present'])
                self.assertEqual(res['status'], status)
                self.assertEqual(res['tone'], 'danger')
                self.assertIn(word, res['text'])
                self.assertIn(word, res['notice'])

    def test_extract_state_egress_item_prefers_egress_locale(self):
        item = egress_ui._extract_state_egress_item({
            'exit_timezone': 'Asia/Tokyo',
            'egress_locale': 'ja-JP',
            'exit_locale': 'en-US',
        })
        self.assertEqual(item['locale'], 'ja-JP')
        fallback = egress_ui._extract_state_egress_item({
            'exit_timezone': 'Europe/London',
            'exit_locale': 'en-GB',
        })
        self.assertEqual(fallback['locale'], 'en-GB')

    def test_ignores_bool_nan_negative_and_secrets(self):
        res = egress_ui.format_quota_badge({
            'used_bytes': True,
            'limit_bytes': float('nan'),
            'reset_day': 99,
            'api_key': 'sk-secret-never-show',
            'password': 'super-secret-password',
        })
        self.assertFalse(res['present'])
        self.assertNotIn('sk-secret', str(res))
        self.assertNotIn('super-secret', str(res))

        zero_limit = egress_ui.format_quota_badge({
            'used_gb': -5,
            'limit_gb': 0,
            'reset_day': 1,
        })
        self.assertEqual(zero_limit['text'], '已用 0 GB · 每月 1 日重置')
        self.assertEqual(zero_limit['status'], 'ok')


class EnvSummaryFormattingTests(unittest.TestCase):
    def test_env_summary_uses_timezone_and_locale_fallback(self):
        item = {'id': 'us-la', 'name': '洛杉矶专线', 'timezone': 'America/Los_Angeles'}
        with patch.object(clock_sync, 'resolve_egress_locale', None, create=True):
            res = egress_ui.format_env_summary(item, {'ok': True, 'skewed': False})
        self.assertEqual(res['timezone'], 'America/Los_Angeles')
        self.assertEqual(res['locale'], 'en-US')
        self.assertEqual(res['clock_status'], 'ok')
        self.assertEqual(res['tone'], 'ok')
        self.assertEqual(res['text'], '出口时区：America/Los_Angeles · 语言：en-US · 时钟正常')

    def test_env_summary_prefers_clock_sync_resolve_egress_locale(self):
        item = {'id': 'jp-tyo', 'name': 'Tokyo', 'timezone': 'Asia/Tokyo'}
        with patch.object(clock_sync, 'resolve_egress_locale', return_value='ja-JP', create=True) as mock_loc:
            res = egress_ui.format_env_summary(item, {'ok': True, 'skewed': True, 'abs_skew_sec': 300})
        mock_loc.assert_called_once_with(item)
        self.assertEqual(res['timezone'], 'Asia/Tokyo')
        self.assertEqual(res['locale'], 'ja-JP')
        self.assertEqual(res['clock_status'], 'skewed')
        self.assertEqual(res['tone'], 'warn')
        self.assertEqual(res['text'], '出口时区：Asia/Tokyo · 语言：ja-JP · 已偏差 约 5 分钟')

    def test_env_summary_handles_locale_resolver_error_and_invalid_values(self):
        item = {'timezone': '../../etc/passwd', 'locale': 'en; rm -rf /'}
        with patch.object(clock_sync, 'resolve_egress_locale', side_effect=RuntimeError('boom'), create=True):
            res = egress_ui.format_env_summary(item, None)
        self.assertIsNone(res['timezone'])
        self.assertIsNone(res['locale'])
        self.assertEqual(res['clock_status'], 'pending')
        self.assertEqual(res['text'], '出口时区：自动匹配 · 语言：自动匹配 · 时钟待检测')

    def test_env_summary_reads_legacy_state_exit_fields(self):
        state = {'exit_timezone': 'Europe/London', 'exit_locale': 'en_GB'}
        with patch.object(clock_sync, 'resolve_egress_locale', None, create=True):
            res = egress_ui.format_env_summary(state, {'ok': False, 'skewed': False})
        self.assertEqual(res['timezone'], 'Europe/London')
        self.assertEqual(res['locale'], 'en-GB')
        self.assertEqual(res['clock_status'], 'unavailable')
        self.assertIn('时钟检测未完成', res['text'])

    def test_clock_skew_banner_notes_host_timezone_untouched(self):
        banner = egress_ui.format_clock_skew_banner({
            'ok': True,
            'skewed': True,
            'detail': '检测到本机时间比标准时间慢约 5 分钟。',
        })
        self.assertIn('慢约 5 分钟', banner)
        self.assertIn('不会修改本机系统时区', banner)


class EgressDialogSmokeTests(unittest.TestCase):
    @staticmethod
    def _walk(widget):
        yield widget
        for child in widget.winfo_children():
            yield from EgressDialogSmokeTests._walk(child)

    @unittest.skipUnless(os.name == 'nt' or os.getenv('DISPLAY'), 'needs Tk desktop')
    def test_dialog_displays_quota_env_summary_and_cta(self):
        import tkinter as tk
        from tkinter import ttk
        import egress_browser as eb
        import egress_core as core
        import egress_setup as es

        gb = 1_000_000_000
        fake_state = {
            'client': core.MANAGED_CORE_ID,
            'mode': 'isolated-browser',
            'expected_ipv4': '203.0.113.10',
            'mixed_port': 17896,
            'browser_port': 17897,
            'chained': False,
            'exit_timezone': 'America/Los_Angeles',
            'quota': {
                'status': 'ok',
                'used_bytes': 120 * gb,
                'limit_bytes': 500 * gb,
                'reset_day': 15,
            },
        }
        fake_live = {'configured': True, 'running': True, 'version': 'v1.19.21', 'client': core.MANAGED_CORE_ID}
        fake_browser = eb.BrowserInfo(id='chrome', family='chromium', label='Google Chrome', executable=Path('chrome'))

        gc.collect()
        with tempfile.TemporaryDirectory() as tmp:
            root = tk.Tk()
            root.withdraw()
            try:
                with patch.object(es, 'load_egress_state', return_value=fake_state), \
                        patch.object(es, 'egress_status', return_value=fake_live), \
                        patch.object(eb, 'detect_browser', return_value=fake_browser), \
                        patch.object(core, 'detect_system_proxy_conflict', return_value=None), \
                        patch.object(core, 'detect_tun_proxy_services', return_value=[]), \
                        patch.object(egress_ui, '_clock_check_worker', lambda q: q.put({'ok': True, 'skewed': False})):
                    dlg = egress_ui.open_egress_dialog(
                        root, 'demo-line', 'demo-line', initial_key='sk-test-key', home=Path(tmp),
                    )
                    dlg.update_idletasks()
                    labels = [w.cget('text') for w in self._walk(dlg) if isinstance(w, tk.Label)]
                    buttons = [w.cget('text') for w in self._walk(dlg) if isinstance(w, ttk.Button)]
                    self.assertIn('已用 120 GB / 500 GB · 每月 15 日重置', labels)
                    self.assertTrue(any('出口时区：America/Los_Angeles · 语言：en-US' in txt for txt in labels))
                    self.assertIn('一键开通云环境并打开专属浏览器', buttons)
                    self.assertLess(dlg.winfo_reqheight(), 900)
                    dlg.destroy()
            finally:
                root.destroy()
        gc.collect()

    @unittest.skipUnless(os.name == 'nt' or os.getenv('DISPLAY'), 'needs Tk desktop')
    def test_dialog_quota_exceeded_banner_and_clock_skew_button(self):
        import tkinter as tk
        from tkinter import ttk
        import egress_browser as eb
        import egress_core as core
        import egress_setup as es

        fake_state = {
            'client': core.MANAGED_CORE_ID,
            'mode': 'isolated-browser',
            'expected_ipv4': '203.0.113.10',
            'mixed_port': 17896,
            'browser_port': 17897,
            'chained': False,
            'exit_timezone': 'America/Los_Angeles',
            'quota': {
                'status': 'quota_exceeded',
                'used_gb': 500,
                'limit_gb': 500,
                'reset_day': 15,
            },
        }
        fake_live = {'configured': True, 'running': False, 'version': 'v1.19.21', 'client': core.MANAGED_CORE_ID}
        fake_browser = eb.BrowserInfo(id='chrome', family='chromium', label='Google Chrome', executable=Path('chrome'))

        gc.collect()
        with tempfile.TemporaryDirectory() as tmp:
            root = tk.Tk()
            root.withdraw()
            try:
                with patch.object(es, 'load_egress_state', return_value=fake_state), \
                        patch.object(es, 'egress_status', return_value=fake_live), \
                        patch.object(eb, 'detect_browser', return_value=fake_browser), \
                        patch.object(core, 'detect_system_proxy_conflict', return_value=None), \
                        patch.object(core, 'detect_tun_proxy_services', return_value=[]), \
                        patch.object(
                            egress_ui,
                            '_clock_check_worker',
                            lambda q: q.put({
                                'ok': True,
                                'skewed': True,
                                'abs_skew_sec': 600,
                                'detail': '检测到本机时间比标准时间快约 10 分钟。',
                            }),
                        ):
                    dlg = egress_ui.open_egress_dialog(
                        root, 'demo-line', 'demo-line', initial_key='sk-test-key', home=Path(tmp),
                    )
                    dlg.deiconify()
                    import time
                    deadline = time.monotonic() + 1.5
                    while time.monotonic() < deadline:
                        root.update()
                        labels = [w.cget('text') for w in self._walk(dlg) if isinstance(w, tk.Label)]
                        if any('不会修改本机系统时区' in txt for txt in labels):
                            break
                        time.sleep(0.03)
                    labels = [w.cget('text') for w in self._walk(dlg) if isinstance(w, tk.Label)]
                    buttons = [w for w in self._walk(dlg) if isinstance(w, ttk.Button)]
                    clock_btn = next(w for w in buttons if w.cget('text') == '一键校准系统时间')
                    self.assertIn(
                        '本月流量已用满，已暂停代理；将在每月 15 日自动重置，或联系客服加购流量包。',
                        labels,
                    )
                    self.assertTrue(any('● 流量已满' in txt for txt in labels))
                    self.assertTrue(any('快约 10 分钟' in txt and '不会修改本机系统时区' in txt for txt in labels))
                    self.assertTrue(any('已偏差 约 10 分钟' in txt for txt in labels))
                    self.assertEqual(clock_btn.winfo_manager(), 'pack')
                    self.assertLess(dlg.winfo_reqheight(), 900)
                    dlg.destroy()
            finally:
                root.destroy()
        gc.collect()

    @unittest.skipUnless(os.name == 'nt' or os.getenv('DISPLAY'), 'needs Tk desktop')
    def test_hero_setup_auto_installs_browser_and_reports_opened_installer(self):
        import time
        import tkinter as tk
        from tkinter import ttk
        import egress_browser as eb
        import egress_core as core
        import egress_setup as es

        fake_live = {'configured': False, 'running': False}
        fake_setup_result = {
            'state': {
                'client': core.MANAGED_CORE_ID,
                'mode': 'isolated-browser',
                'expected_ipv4': '8.8.8.8',
                'mixed_port': 17896,
                'browser_port': 17897,
                'browser': None,
            },
            'client_install_status': 'installed',
            'browser_install_status': 'opened',
            'core_start': {'ok': True},
        }
        setup_calls: list[dict] = []

        def fake_setup_egress(line_id, **kwargs):
            setup_calls.append(dict(kwargs))
            return fake_setup_result

        install_calls: list[dict] = []

        def fake_install_browser(**kwargs):
            install_calls.append(dict(kwargs))
            return 'opened'

        gc.collect()
        with tempfile.TemporaryDirectory() as tmp:
            root = tk.Tk()
            root.withdraw()
            try:
                with patch.object(es, 'load_egress_state', return_value=None), \
                        patch.object(es, 'egress_status', return_value={'running': True, 'browser_port': 17962}), \
                        patch.object(es, 'setup_egress', side_effect=fake_setup_egress), \
                        patch.object(eb, 'detect_browser', return_value=None), \
                        patch.object(eb, 'install_browser', side_effect=fake_install_browser), \
                        patch.object(core, 'detect_system_proxy_conflict', return_value=None), \
                        patch.object(core, 'detect_tun_proxy_services', return_value=[]), \
                        patch.object(egress_ui, '_clock_check_worker', lambda q: q.put({'ok': True, 'skewed': False})):
                    dlg = egress_ui.open_egress_dialog(
                        root, 'demo-line', 'demo-line', initial_key='sk-test-key', home=Path(tmp),
                    )
                    buttons = [w for w in self._walk(dlg) if isinstance(w, ttk.Button)]
                    hero_btn = next(w for w in buttons if w.cget('text') == '一键开通云环境并打开专属浏览器')
                    hero_btn.invoke()
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline and not setup_calls:
                        root.update()
                        time.sleep(0.02)
                    deadline = time.monotonic() + 2.0
                    feedback_text = ''
                    while time.monotonic() < deadline:
                        root.update()
                        labels = [w.cget('text') for w in self._walk(dlg) if isinstance(w, tk.Label)]
                        match = next((t for t in labels if '已自动下载并打开官方浏览器安装包' in t), '')
                        if match:
                            feedback_text = match
                            break
                        time.sleep(0.02)
                    self.assertEqual(len(setup_calls), 1)
                    self.assertTrue(setup_calls[0]['auto_install_browser'])
                    self.assertIn('已自动下载并打开官方浏览器安装包', feedback_text)

                    install_btn = next(w for w in buttons if w.cget('text') == '安装 Chrome / Chromium')
                    install_btn.invoke()
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline and not install_calls:
                        root.update()
                        time.sleep(0.02)
                    self.assertEqual(len(install_calls), 1)
                    self.assertEqual(install_calls[0].get('proxy_port'), 17962)
                    dlg.destroy()
            finally:
                root.destroy()
        gc.collect()

    @unittest.skipUnless(os.name == 'nt' or os.getenv('DISPLAY'), 'needs Tk desktop')
    def test_multiline_feedback_refits_dialog_height_without_clipping_footer(self):
        import time
        import tkinter as tk
        from tkinter import ttk
        import egress_browser as eb
        import egress_core as core
        import egress_setup as es

        multiline_detail = '\n'.join([
            '出口检测完成（共 6 行详细信息）：',
            '1. 预期 IPv4: 198.51.100.10',
            '2. 实测 IPv4: 198.51.100.10',
            '3. 本地隔离端口: 127.0.0.1:17897',
            '4. 时区匹配: America/Los_Angeles (en-US)',
            '5. 结论: 全部校验通过，可在专属浏览器中继续操作。',
        ])

        gc.collect()
        with tempfile.TemporaryDirectory() as tmp:
            root = tk.Tk()
            root.withdraw()
            try:
                with patch.object(es, 'load_egress_state', return_value=None), \
                        patch.object(es, 'egress_status', return_value={'configured': False, 'running': False}), \
                        patch.object(es, 'check_egress', return_value={'status': 'verified', 'detail': multiline_detail}), \
                        patch.object(eb, 'detect_browser', return_value=None), \
                        patch.object(core, 'detect_system_proxy_conflict', return_value=None), \
                        patch.object(core, 'detect_tun_proxy_services', return_value=[]), \
                        patch.object(egress_ui, '_clock_check_worker', lambda q: q.put({'ok': True, 'skewed': False})):
                    dlg = egress_ui.open_egress_dialog(
                        root, 'demo-line', 'demo-line', initial_key='sk-test-key', home=Path(tmp),
                    )
                    dlg.deiconify()
                    root.update()
                    initial_h = dlg.winfo_height()

                    buttons = [w for w in self._walk(dlg) if isinstance(w, ttk.Button)]
                    check_btn = next(w for w in buttons if w.cget('text') == '检测出口 IP')
                    close_btn = next(w for w in buttons if w.cget('text') == '关闭')
                    check_btn.invoke()

                    deadline = time.monotonic() + 2.0
                    found = False
                    while time.monotonic() < deadline:
                        root.update()
                        labels = [w.cget('text') for w in self._walk(dlg) if isinstance(w, tk.Label)]
                        if any('共 6 行详细信息' in txt for txt in labels):
                            found = True
                            break
                        time.sleep(0.02)
                    self.assertTrue(found)
                    root.update_idletasks()
                    root.update()
                    footer_bar = close_btn.master
                    footer = footer_bar.master
                    self.assertGreater(dlg.winfo_height(), initial_h)
                    self.assertLessEqual(footer.winfo_y() + footer.winfo_height(), dlg.winfo_height())
                    self.assertLessEqual(footer_bar.winfo_y() + footer_bar.winfo_height(), footer.winfo_height())
                    dlg.destroy()
            finally:
                root.destroy()
        gc.collect()


class SetupEgressDeferredBrowserInstallTests(unittest.TestCase):
    def test_setup_egress_defers_browser_install_until_after_core_start(self):
        import egress_browser as eb
        import egress_core as core
        import egress_setup as es

        bundle = {
            'line_id': 'demo-line',
            'profile_version': 'v1',
            'default_egress_id': 'us-1',
            'relay_bypass_hosts': ['aurelisapi.com'],
            'egresses': [
                {
                    'id': 'us-1',
                    'ipv4': '8.8.8.8',
                    'timezone': 'America/Los_Angeles',
                    'proxy': {'type': 'http', 'server': 'upstream.example.org', 'port': 8080},
                }
            ],
        }
        events: list[tuple] = []
        installed = {'done': False}

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            fake_bin = home / 'mihomo'
            fake_bin.write_text('#!/bin/sh\n', encoding='utf-8')
            fake_bin.chmod(0o755)
            fake_chrome = home / 'chrome'
            fake_chrome.write_text('#!/bin/sh\n', encoding='utf-8')
            fake_chrome.chmod(0o755)
            chrome_info = eb.BrowserInfo('chrome', 'chromium', 'Google Chrome', fake_chrome)

            def fake_start_core(*args, **kwargs):
                events.append(('start_core',))
                return {
                    'ok': True,
                    'status': 'started',
                    'pid': 12345,
                    'health': {'running': True, 'browser_port_open': True},
                }

            def fake_detect(*args, **kwargs):
                return chrome_info if installed['done'] else None

            def fake_install(*args, **kwargs):
                events.append(('install_browser', kwargs.get('proxy_port')))
                installed['done'] = True
                return 'installed'

            with patch.object(core, '_verify_binary_executes', return_value=True), \
                    patch.object(core, 'validate_mihomo_config', return_value=(True, 'ok')), \
                    patch.object(core, 'start_managed_core', side_effect=fake_start_core), \
                    patch.object(eb, 'detect_browser', side_effect=fake_detect), \
                    patch.object(eb, 'install_browser', side_effect=fake_install):
                res = es.setup_egress(
                    'demo-line',
                    bundle=bundle,
                    client_id=core.MANAGED_CORE_ID,
                    mode='isolated-browser',
                    preferred_mixed_port=17961,
                    preferred_browser_port=17962,
                    auto_install_client=False,
                    auto_install_browser=True,
                    auto_launch_client=True,
                    enable_autostart=False,
                    verify_ip=False,
                    mihomo_bin=fake_bin,
                    home=home,
                    desktop_dir=home / 'Desktop',
                    menu_dir=home / 'apps',
                )

            self.assertEqual(events, [('start_core',), ('install_browser', 17962)])
            self.assertEqual(res['browser_install_status'], 'installed')
            self.assertIsNotNone(res['state']['browser'])
            self.assertEqual(res['state']['browser']['id'], 'chrome')
            saved_state = es.load_egress_state('demo-line', home=home)
            self.assertIsNotNone(saved_state['browser'])
            self.assertEqual(saved_state['browser']['id'], 'chrome')


if __name__ == '__main__':
    unittest.main()
