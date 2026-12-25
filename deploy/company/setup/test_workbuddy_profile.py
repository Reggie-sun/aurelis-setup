import base64
from contextlib import closing
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import struct
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch
from urllib.request import proxy_bypass_environment
import zlib

import workbuddy_profile as wb
import workbuddy_session as wbs
from workbuddy_session import base_path, session

KEY = 'synthetic-aurelis-test-only'
MODELS = ['gpt-6.2-sol', wb.DEFAULT, 'deepseek/deepseek-v4-pro-0813']


def _make_valid_png(width=2, height=2):
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data) & 0xFFFFFFFF)
    ihdr = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    raw_rows = b''.join(b'\x00' + b'\x40\x80\xc0' * width for _ in range(height))
    return (
        b'\x89PNG\r\n\x1a\n'
        + chunk(b'IHDR', ihdr)
        + chunk(b'IDAT', zlib.compress(raw_rows))
        + chunk(b'IEND', b'')
    )


class WorkBuddyProfileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base_dir = Path(temp.name).resolve()
        self.home = self.base_dir / 'home'
        self.home.mkdir()
        self.root = self.base_dir / 'profiles' / 'workbuddy'

    def _join_threads(self):
        for t in threading.enumerate():
            if t.name == 'workbuddy-session':
                t.join(3)

    def test_launch_sets_official_service_bypass_and_preserves_proxy(self):
        parents = {
            'HTTPS_PROXY': 'http://127.0.0.1:17988',
            'https_proxy': 'http://127.0.0.1:17988',
            'ALL_PROXY': 'socks5://127.0.0.1:17987',
            'NO_PROXY': 'example.test,workbuddy.cn:8443',
        }
        process = MagicMock()
        process.wait.return_value = 0
        with patch('workbuddy_profile.subprocess.Popen', return_value=process) as start, \
                patch('workbuddy_profile._wait_existing_instance'):
            wb.launch('/opt/WorkBuddy/workbuddy', self.root, wb.UNIFIED_BASE, KEY, MODELS, parents,
                      home=self.home, isolated=True)
            self._join_threads()
        child = start.call_args.kwargs['env']
        for name in ('HTTPS_PROXY', 'https_proxy', 'ALL_PROXY'):
            self.assertEqual(child[name], parents[name])
        self.assertEqual(parents['NO_PROXY'], 'example.test,workbuddy.cn:8443')
        self.assertNotIn('no_proxy', parents)
        if os.name == 'nt':
            self.assertNotIn('no_proxy', child)
        else:
            self.assertEqual(child['NO_PROXY'], child['no_proxy'])
        rules = child['NO_PROXY'].split(',')
        self.assertIn('example.test', rules)
        self.assertIn('workbuddy.cn:8443', rules)
        proxy_env = {'no': child['NO_PROXY']}
        for domain in (
            'workbuddy.cn', 'codebuddy.cn', 'tencent.com', 'qq.com', 'gtimg.com', 'qpic.cn', 'wechat.com',
            'acc-1258344699.cos.accelerate.myqcloud.com', 'client-pkg-1258344699.cos.accelerate.myqcloud.com', 'cs-res-1258344699.file.myqcloud.com',
        ):
            with self.subTest(domain=domain):
                self.assertIn(domain, rules)
                self.assertIn('.' + domain, rules)
                self.assertTrue(proxy_bypass_environment(domain, proxy_env))
                self.assertTrue(proxy_bypass_environment('service.' + domain + ':443', proxy_env))
                self.assertFalse(proxy_bypass_environment('unrelated-' + domain, proxy_env))
                self.assertFalse(proxy_bypass_environment(domain + '.example.org', proxy_env))
        self.assertTrue(proxy_bypass_environment('127.0.0.1:43127', proxy_env))
        self.assertFalse(proxy_bypass_environment('api.openai.com', proxy_env))
        self.assertFalse(proxy_bypass_environment('aurelisapi.com', proxy_env))
        self.assertFalse(proxy_bypass_environment('unrelated.file.myqcloud.com', proxy_env))

    @unittest.skipUnless(os.name == 'posix', 'POSIX environment names are case-sensitive')
    def test_posix_keeps_explicit_bypass_lists_and_wildcard(self):
        env = {'NO_PROXY': 'company.example', 'no_proxy': 'private.example'}
        wb._with_workbuddy_no_proxy(env)
        self.assertIn('company.example', env['NO_PROXY'].split(','))
        self.assertNotIn('company.example', env['no_proxy'].split(','))
        self.assertIn('private.example', env['no_proxy'].split(','))
        self.assertNotIn('private.example', env['NO_PROXY'].split(','))
        self.assertIn('workbuddy.cn', env['no_proxy'].split(','))
        self.assertIn('workbuddy.cn', env['NO_PROXY'].split(','))

        env = {'NO_PROXY': '*'}
        wb._with_workbuddy_no_proxy(env)
        self.assertEqual(env, {'NO_PROXY': '*', 'no_proxy': '*'})

    def test_windows_normalizes_case_of_existing_bypass(self):
        env = {'No_Proxy': 'company.example', 'NO_PROXY': 'workbuddy.cn:8443'}
        with patch('workbuddy_profile.os.name', 'nt'):
            wb._with_workbuddy_no_proxy(env)
        self.assertEqual(list(env), ['NO_PROXY'])
        self.assertIn('company.example', env['NO_PROXY'].split(','))
        self.assertIn('workbuddy.cn:8443', env['NO_PROXY'].split(','))
        self.assertIn('workbuddy.cn', env['NO_PROXY'].split(','))

    def test_windows_bypass_wildcard_is_not_lost_when_keys_collide(self):
        env = {'NO_PROXY': '*', 'no_proxy': 'company.example'}
        with patch('workbuddy_profile.os.name', 'nt'):
            wb._with_workbuddy_no_proxy(env)
        self.assertEqual(env, {'NO_PROXY': '*'})

    def test_coexistence_preserves_user_models_and_strips_on_exit(self):
        wb_dir = self.home / '.workbuddy'
        wb_dir.mkdir()
        user_entry = {'id': 'my-local-llm', 'name': 'Local LLM', 'vendor': 'ollama', 'url': 'http://127.0.0.1:11434/v1'}
        colliding = {'id': MODELS[0], 'name': 'My Custom Sol', 'vendor': 'custom-mine', 'url': 'https://example.invalid/v1', 'apiKey': 'mine'}
        models_file = wb_dir / 'models.json'
        models_file.write_text(json.dumps({
            'models': [user_entry, colliding],
            'availableModels': ['my-local-llm'],
        }), encoding='utf-8')
        sentinel_db = wb_dir / 'workbuddy.db'
        sentinel_db.write_bytes(b'official-db-bytes')

        done = threading.Event()
        proc = MagicMock()
        proc.pid = 424242
        proc.wait.side_effect = lambda: (done.wait(5), 0)[1]
        with patch('workbuddy_profile.subprocess.Popen', return_value=proc) as start:
            try:
                wb.launch(
                    '/opt/WorkBuddy/workbuddy', self.root, wb.UNIFIED_BASE, KEY, MODELS,
                    {'AURELIS_API_KEY': KEY, 'WORKBUDDY_DEBUG': '1', 'NODE_OPTIONS': 'bad', 'NO_PROXY': 'example.com'},
                    home=self.home,
                    response_models=[wb.DEFAULT],
                    chat_models=MODELS,
                    isolated=False,
                )
                self.assertNotIn(KEY, str(start.call_args))
                child_env = start.call_args.kwargs['env']
                self.assertNotIn('WORKBUDDY_DEBUG', child_env)
                self.assertNotIn('NODE_OPTIONS', child_env)
                self.assertNotIn('WORKBUDDY_CONFIG_DIR', child_env)
                self.assertIn('127.0.0.1', child_env['NO_PROXY'])
                self.assertIn('localhost', child_env['NO_PROXY'])

                live = json.loads(models_file.read_text(encoding='utf-8'))
                self.assertNotIn(KEY, json.dumps(live))
                self.assertEqual(live['availableModels'], ['my-local-llm'])
                by_id = {m['id']: m for m in live['models']}
                # Preserved user entries untouched, including colliding ID.
                self.assertEqual(by_id['my-local-llm'], user_entry)
                self.assertEqual(by_id[MODELS[0]], colliding)
                # Managed entries ordered with DEFAULT first and protocol-scoped.
                managed = [m for m in live['models'] if wb._is_managed(m)]
                self.assertEqual([m['id'] for m in managed], [wb.DEFAULT, MODELS[2]])
                self.assertEqual(managed[0].get('api'), 'openai-responses')
                self.assertNotIn('api', managed[1])
                self.assertEqual(managed[0]['vendor'], wb.VENDOR)
                self.assertEqual(managed[0]['name'], wb.DEFAULT)
                self.assertEqual(managed[0]['description'], wb.VENDOR)
                self.assertTrue(managed[0]['supportsReasoning'])
                self.assertTrue(managed[0]['onlyReasoning'])
                self.assertEqual(managed[0]['reasoning']['summary'], 'auto')
                self.assertIn('medium', managed[0]['reasoning']['supportedEfforts'])
                self.assertIn(wb.MANAGED_TAG, managed[0]['tags'])

                # Lock blocks concurrent cleanup or second launch.
                with self.assertRaises(wb.SetupError):
                    wb.cleanup(self.root, home=self.home)
                with self.assertRaises(wb.SetupError):
                    wb.launch('/opt/WorkBuddy/workbuddy', self.root, wb.UNIFIED_BASE, KEY, MODELS, {}, home=self.home)
            finally:
                done.set()
                self._join_threads()

        after = json.loads(models_file.read_text(encoding='utf-8'))
        self.assertEqual(after, {'models': [user_entry, colliding], 'availableModels': ['my-local-llm']})
        self.assertEqual(sentinel_db.read_bytes(), b'official-db-bytes')
        wb.cleanup(self.root, home=self.home)
        self.assertEqual(json.loads(models_file.read_text(encoding='utf-8')),
                         {'models': [user_entry, colliding], 'availableModels': ['my-local-llm']})

    def test_coexistence_clean_models_json_removed_on_exit(self):
        done = threading.Event()
        proc = MagicMock()
        proc.wait.side_effect = lambda: (done.wait(5), 0)[1]
        models_file = self.home / '.workbuddy' / 'models.json'
        self.assertFalse(models_file.exists())
        with patch('workbuddy_profile.subprocess.Popen', return_value=proc):
            try:
                wb.launch('/opt/WorkBuddy/workbuddy', self.root, wb.UNIFIED_BASE, KEY, MODELS, {}, home=self.home)
                self.assertTrue(models_file.is_file())
            finally:
                done.set()
                self._join_threads()
        self.assertFalse(models_file.exists())

    def test_existing_empty_models_json_list_and_dict_preserved_cleanly(self):
        wb_dir = self.home / '.workbuddy'
        wb_dir.mkdir()
        models_file = wb_dir / 'models.json'
        for initial, expected in (('[]', []), ('{"models": []}', {'models': []})):
            models_file.write_text(initial, encoding='utf-8')
            done = threading.Event()
            proc = MagicMock()
            proc.wait.side_effect = lambda: (done.wait(5), 0)[1]
            with patch('workbuddy_profile.subprocess.Popen', return_value=proc):
                try:
                    wb.launch('/opt/WorkBuddy/workbuddy', self.root, wb.UNIFIED_BASE, KEY, MODELS, {}, home=self.home)
                    self.assertNotIn(KEY, models_file.read_text(encoding='utf-8'))
                finally:
                    done.set()
                    self._join_threads()
            self.assertTrue(models_file.is_file())
            self.assertEqual(json.loads(models_file.read_text(encoding='utf-8')), expected)

    def test_isolated_direct_line_does_not_touch_home(self):
        key = 'ar-line-tenant-' + '0' * 32
        base = 'https://aurelisapi.com/connect/tenant/v1'
        done = threading.Event()
        proc = MagicMock()
        proc.wait.side_effect = lambda: (done.wait(5), 0)[1]
        with patch('workbuddy_profile.subprocess.Popen', return_value=proc) as start:
            try:
                wb.launch('/opt/WorkBuddy/workbuddy', self.root, base, key, MODELS, {}, line='tenant', home=self.home)
                self.assertFalse((self.home / '.workbuddy').exists())
                child_env = start.call_args.kwargs['env']
                self.assertEqual(child_env['WORKBUDDY_CONFIG_DIR'], str(self.root / 'config'))
                self.assertEqual(child_env['WORKBUDDY_USER_DATA_DIR'], str(self.root / 'app'))
                self.assertIn(f'--user-data-dir={self.root / "app"}', start.call_args.args[0])
                self.assertTrue((self.root / 'config' / 'models.json').is_file())
            finally:
                done.set()
                self._join_threads()
        self.assertFalse((self.root / 'config' / 'models.json').exists())

    def test_reject_bad_routes_corrupt_json_and_symlinks(self):
        for base, models in [('https://example.org/v1', MODELS), (wb.UNIFIED_BASE, []),
                             (wb.UNIFIED_BASE, ['unsafe\n'])]:
            with self.assertRaises(wb.SetupError):
                wb.launch('/opt/WorkBuddy/workbuddy', self.root, base, KEY, models, {}, home=self.home)
        self.assertFalse(self.root.exists())

        wb_dir = self.home / '.workbuddy'
        wb_dir.mkdir()
        models_file = wb_dir / 'models.json'
        models_file.write_bytes(b'{not valid json')
        with self.assertRaises(wb.SetupError):
            wb.launch('/opt/WorkBuddy/workbuddy', self.root, wb.UNIFIED_BASE, KEY, MODELS, {}, home=self.home)
        self.assertEqual(models_file.read_bytes(), b'{not valid json')
        with self.assertRaises(wb.SetupError):
            wb.cleanup(self.root, home=self.home)
        self.assertEqual(models_file.read_bytes(), b'{not valid json')

        if os.name == 'posix':
            models_file.unlink()
            outside = self.base_dir / 'outside.json'
            outside.write_text('[]', encoding='utf-8')
            models_file.symlink_to(outside)
            with self.assertRaises(wb.SetupError):
                wb.launch('/opt/WorkBuddy/workbuddy', self.root, wb.UNIFIED_BASE, KEY, MODELS, {}, home=self.home)
            self.assertEqual(outside.read_text(encoding='utf-8'), '[]')

    def test_no_launch_cleans_up_session_secret(self):
        with patch('workbuddy_profile.subprocess.Popen', side_effect=OSError):
            with self.assertRaises(wb.SetupError):
                wb.launch('/opt/WorkBuddy/workbuddy', self.root, wb.UNIFIED_BASE, KEY, MODELS, {}, home=self.home)
        self.assertFalse((self.home / '.workbuddy' / 'models.json').exists())

    def test_existing_singleton_keeps_session_alive_until_owner_exits(self):
        if os.name != 'posix':
            self.skipTest('POSIX SingletonLock test')
        owner_alive = threading.Event()
        owner_alive.set()

        def fake_owner(_user_data_dir):
            return 999999 if owner_alive.is_set() else None

        proc = MagicMock()
        proc.pid = 111111
        proc.wait.return_value = 0
        models_file = self.home / '.workbuddy' / 'models.json'
        with patch('workbuddy_profile.subprocess.Popen', return_value=proc), \
                patch('workbuddy_profile._singleton_owner_pid', side_effect=fake_owner), \
                patch('workbuddy_profile.time.sleep', side_effect=lambda _: owner_alive.clear()):
            wb.launch('/opt/WorkBuddy/workbuddy', self.root, wb.UNIFIED_BASE, KEY, MODELS, {}, home=self.home)
            self._join_threads()
        self.assertFalse(owner_alive.is_set())
        self.assertFalse(models_file.exists())

    def test_windows_unavailable_snapshots_do_not_confirm_exit(self):
        proc = MagicMock(pid=123)
        proc.wait.return_value = 0
        exe = r'C:\WorkBuddy\WorkBuddy.exe'
        app = r'C:\WorkBuddy\versions\5.13.2\WorkBuddy-app.exe'
        success = json.dumps([dict(pid=124, parent=123, image=app, created=511, command='wb')])
        timeout = wb.subprocess.TimeoutExpired('powershell', 30)
        for answers, attempts, expected in (
                ([timeout, timeout, success], 3, {(124, 511)}),
                (['[]', timeout, success], 3, {(124, 511)}),
                ([timeout, '[]', '[]'], 3, set()),
                ([timeout] * 3, 3, set())):
            with self.subTest(attempts=attempts, expected=expected), \
                    patch.object(wb.os, 'name', 'nt'), \
                    patch('windows_apps._powershell', return_value='powershell.exe'), \
                    patch.object(wb.subprocess, 'check_output', side_effect=answers) as query, \
                    patch.object(wb, '_windows_arguments', return_value=[]), \
                    patch.object(wb.time, 'sleep'), \
                    patch.object(wb, '_wait_windows_workbuddy_owners') as hold:
                wb._wait_existing_instance(proc, r'C:\QA\app', exe, isolated=True)
                self.assertEqual(query.call_count, attempts)
                hold.assert_called_once_with(expected)

    def test_windows_handoff_when_cim_snapshot_takes_eight_seconds(self):
        exe = r'C:\Users\QA\Programs\WorkBuddy\WorkBuddy.exe'
        app = r'C:\Users\QA\Programs\WorkBuddy\versions\5.13.2\WorkBuddy-app.exe'
        proc = MagicMock(pid=120)
        proc.wait.return_value = 0

        def slow_snapshot(args, **options):
            if options['timeout'] < 8:
                raise wb.subprocess.TimeoutExpired('powershell', options['timeout'])
            return json.dumps([dict(pid=121, parent=120, image=app,
                                    created=511, command='wb')])

        with patch.object(wb.os, 'name', 'nt'), \
                patch('windows_apps._powershell', return_value='powershell.exe'), \
                patch.object(wb.subprocess, 'check_output', side_effect=slow_snapshot), \
                patch.object(wb, '_windows_arguments', return_value=[]), \
                patch.object(wb.time, 'sleep'), \
                patch.object(wb, '_wait_windows_workbuddy_owners') as hold:
            wb._wait_existing_instance(proc, r'C:\QA\app', exe, isolated=True)
        hold.assert_called_once_with({(121, 511)})

    def test_windows_handoff_tracks_versioned_owner_in_both_modes(self):
        for isolated in (False, True):
            with self.subTest(isolated=isolated):
                proc = MagicMock(pid=123)
                proc.wait.return_value = 0
                executable = r'C:\Program Files\Tencent\WorkBuddy\WorkBuddy.exe'
                profile = r'C:\Test Profile\WorkBuddy\app'
                with patch.object(wb.os, 'name', 'nt'), \
                        patch.object(wb, '_windows_workbuddy_owners',
                                     return_value={(456, 123456)}) as owners, \
                        patch.object(wb, '_wait_windows_workbuddy_owners') as wait:
                    wb._wait_existing_instance(proc, profile, executable, isolated=isolated)
                owners.assert_called_once_with(executable, profile, 123, isolated=isolated)
                wait.assert_called_once_with({(456, 123456)})

    def test_windows_failed_launch_and_missing_handoff_are_bounded(self):
        proc = MagicMock(pid=123)
        executable = r'C:\WorkBuddy\WorkBuddy.exe'
        profile = r'C:\Users\QA\.workbuddy\app'
        with patch.object(wb.os, 'name', 'nt'), \
                patch.object(wb, '_windows_workbuddy_owners', return_value=set()) as owners, \
                patch.object(wb.time, 'sleep') as pause:
            proc.wait.return_value = 1
            wb._wait_existing_instance(proc, profile, executable)
            owners.assert_not_called()
            proc.wait.return_value = 0
            wb._wait_existing_instance(proc, profile, executable)
            self.assertEqual(owners.call_count, 2)
            pause.assert_called_once_with(0.5)

    def test_windows_wait_rejects_reused_pid_and_closes_handles(self):
        kernel = MagicMock()
        kernel.OpenProcess.side_effect = [1005, 1008, 0]

        def process_times(handle, created, *unused):
            stamp = created._obj
            stamp.dwLowDateTime = {1005: 12345679, 1008: 98765430}[handle]
            return True

        kernel.GetProcessTimes.side_effect = process_times
        kernel.WaitForSingleObject.return_value = 0
        with patch('ctypes.WinDLL', return_value=kernel, create=True):
            wb._wait_windows_workbuddy_owners({(5, 12345672), (8, 12345672), (9, 12345672)})
        kernel.WaitForSingleObject.assert_called_once_with(1005, 0xFFFFFFFF)
        self.assertEqual([args.args[0] for args in kernel.CloseHandle.call_args_list], [1008, 1005])

    def test_windows_handoff_excludes_other_installations_and_profiles(self):
        executable = r'C:\Program Files\Tencent\WorkBuddy\WorkBuddy.exe'
        profile = r'C:\Test Profile\WorkBuddy\app'
        current = r'C:\Program Files\Tencent\WorkBuddy\versions\5.13.2\WorkBuddy-app.exe'

        def proc(pid, path, argv, parent=101):
            return {'pid': pid, 'parent': parent, 'image': path, 'created': 'created', 'argv': argv}

        rows = [
            proc(123, executable, []),
            proc(201, current, []),
            proc(202, current, ['--user-data-dir=' + profile]),
            proc(203, current, ['--user-data-dir', profile + '-elsewhere']),
            proc(204, current, ['--type=renderer']),
            proc(205, current.replace('Tencent', 'Other'), []),
            proc(206, executable, []),
            proc(207, current, [], parent=123),
            proc(208, current, [], parent=202),
        ]
        with patch.object(wb, '_windows_workbuddy_processes', return_value=rows):
            self.assertEqual(wb._windows_workbuddy_owners(
                                 executable, r'C:\Users\QA\.workbuddy\app', 123, isolated=False),
                             {(201, 'created'), (206, 'created'), (207, 'created')})
            self.assertEqual(wb._windows_workbuddy_owners(executable, profile, 123, isolated=True),
                             {(202, 'created'), (207, 'created')})

    def test_image_mcp_coexistence_preserves_user_servers_and_cleans_on_exit(self):
        wb_dir = self.home / '.workbuddy'
        wb_dir.mkdir()
        archive = self.base_dir / 'unified' / 'setup.pyz'
        archive.parent.mkdir()
        archive.write_bytes(b'PK-fixture')
        user_mcp = {'mcpServers': {'my-playwright': {'type': 'stdio', 'command': 'npx', 'args': ['@playwright/mcp']}},
                    'disabledMcpServers': ['other']}
        mcp_file = wb_dir / 'mcp.json'
        mcp_file.write_text(json.dumps(user_mcp), encoding='utf-8')

        done = threading.Event()
        proc = MagicMock()
        proc.wait.side_effect = lambda: (done.wait(5), 0)[1]
        with patch('workbuddy_profile.subprocess.Popen', return_value=proc):
            try:
                wb.launch(
                    '/opt/WorkBuddy/workbuddy', self.root, wb.UNIFIED_BASE, KEY, MODELS, {},
                    home=self.home, isolated=False, image_archive=archive,
                )
                live = json.loads(mcp_file.read_text(encoding='utf-8'))
                self.assertNotIn(KEY, json.dumps(live))
                self.assertEqual(live['disabledMcpServers'], ['other'])
                self.assertEqual(live['mcpServers']['my-playwright'], user_mcp['mcpServers']['my-playwright'])
                img = live['mcpServers']['aurelis_image']
                self.assertEqual(img['type'], 'stdio')
                self.assertIn('--aurelis-image-mcp', img['args'])
                self.assertIn('--installed', img['args'])
                self.assertIn(str(archive.resolve()), img['args'])
                self.assertIn(str(self.home.resolve()), img['args'])
                self.assertNotIn('--line', img['args'])
            finally:
                done.set()
                self._join_threads()

        self.assertEqual(json.loads(mcp_file.read_text(encoding='utf-8')), user_mcp)

    def test_image_mcp_created_from_scratch_removed_on_exit_and_revocation(self):
        archive = self.base_dir / 'unified' / 'setup.pyz'
        archive.parent.mkdir()
        archive.write_bytes(b'PK-fixture')
        mcp_file = self.home / '.workbuddy' / 'mcp.json'
        self.assertFalse(mcp_file.exists())

        done = threading.Event()
        proc = MagicMock()
        proc.wait.side_effect = lambda: (done.wait(5), 0)[1]
        with patch('workbuddy_profile.subprocess.Popen', return_value=proc):
            try:
                wb.launch(
                    '/opt/WorkBuddy/workbuddy', self.root, wb.UNIFIED_BASE, KEY, MODELS, {},
                    home=self.home, isolated=False, image_archive=archive,
                )
                self.assertTrue(mcp_file.is_file())
                live = json.loads(mcp_file.read_text(encoding='utf-8'))
                self.assertIn('aurelis_image', live['mcpServers'])
            finally:
                done.set()
                self._join_threads()
        self.assertFalse(mcp_file.exists())

        # Simulate stale managed mcp.json left after a crash, then revocation (image_archive=None).
        wb._update_mcp_json(self.home / '.workbuddy', wb._build_image_mcp_entry(archive, self.home))
        wb._write_state(self.root, self.home / '.workbuddy', False, mcp_existed_before=False, mcp_managed=True)
        self.assertTrue(mcp_file.is_file())
        done2 = threading.Event()
        proc2 = MagicMock()
        proc2.wait.side_effect = lambda: (done2.wait(5), 0)[1]
        with patch('workbuddy_profile.subprocess.Popen', return_value=proc2):
            try:
                wb.launch(
                    '/opt/WorkBuddy/workbuddy', self.root, wb.UNIFIED_BASE, KEY, MODELS, {},
                    home=self.home, isolated=False, image_archive=None,
                )
                self.assertFalse(mcp_file.exists())
            finally:
                done2.set()
                self._join_threads()
        self.assertFalse(mcp_file.exists())

    def test_image_mcp_never_overwrites_or_deletes_foreign_server(self):
        wb_dir = self.home / '.workbuddy'
        wb_dir.mkdir()
        archive = self.base_dir / 'unified' / 'setup.pyz'
        archive.parent.mkdir()
        archive.write_bytes(b'PK-fixture')
        foreign = {'mcpServers': {'aurelis_image': {'type': 'stdio', 'command': '/custom/img', 'args': ['--mine']}}}
        mcp_file = wb_dir / 'mcp.json'
        mcp_file.write_text(json.dumps(foreign), encoding='utf-8')

        done = threading.Event()
        proc = MagicMock()
        proc.wait.side_effect = lambda: (done.wait(5), 0)[1]
        with patch('workbuddy_profile.subprocess.Popen', return_value=proc):
            try:
                wb.launch(
                    '/opt/WorkBuddy/workbuddy', self.root, wb.UNIFIED_BASE, KEY, MODELS, {},
                    home=self.home, isolated=False, image_archive=archive,
                )
                self.assertEqual(json.loads(mcp_file.read_text(encoding='utf-8')), foreign)
            finally:
                done.set()
                self._join_threads()
        self.assertEqual(json.loads(mcp_file.read_text(encoding='utf-8')), foreign)
        wb.cleanup(self.root, home=self.home)
        self.assertEqual(json.loads(mcp_file.read_text(encoding='utf-8')), foreign)

    def test_image_mcp_isolated_line_uses_line_flag_and_rejects_symlink(self):
        key = 'ar-line-tenant-' + '0' * 32
        base = 'https://aurelisapi.com/connect/tenant/v1'
        archive = self.base_dir / 'tenant' / 'setup.pyz'
        archive.parent.mkdir()
        archive.write_bytes(b'PK-fixture')
        done = threading.Event()
        proc = MagicMock()
        proc.wait.side_effect = lambda: (done.wait(5), 0)[1]
        with patch('workbuddy_profile.subprocess.Popen', return_value=proc):
            try:
                wb.launch(
                    '/opt/WorkBuddy/workbuddy', self.root, base, key, MODELS, {},
                    line='tenant', home=self.home, image_archive=archive,
                )
                iso_mcp = self.root / 'config' / 'mcp.json'
                self.assertTrue(iso_mcp.is_file())
                self.assertFalse((self.home / '.workbuddy').exists())
                img = json.loads(iso_mcp.read_text(encoding='utf-8'))['mcpServers']['aurelis_image']
                self.assertIn('--line', img['args'])
                self.assertIn('tenant', img['args'])
                self.assertIn(str(self.root.resolve()), img['args'])
            finally:
                done.set()
                self._join_threads()
        self.assertFalse((self.root / 'config' / 'mcp.json').exists())

        if os.name == 'posix':
            wb_dir = self.home / '.workbuddy'
            wb_dir.mkdir(exist_ok=True)
            outside = self.base_dir / 'outside-mcp.json'
            outside.write_text('{"mcpServers":{}}', encoding='utf-8')
            (wb_dir / 'mcp.json').symlink_to(outside)
            with self.assertRaises(wb.SetupError):
                wb.launch(
                    '/opt/WorkBuddy/workbuddy', self.root, wb.UNIFIED_BASE, KEY, MODELS, {},
                    home=self.home, isolated=False, image_archive=archive,
                )
            self.assertEqual(outside.read_text(encoding='utf-8'), '{"mcpServers":{}}')
            self.assertFalse((wb_dir / 'models.json').exists())

    def test_model_display_name_no_duplicate_and_reasoning_metadata(self):
        gpt = wb._build_entry('gpt-6.3-astra', 'http://127.0.0.1:1/v1', 'sk-tok', use_responses=True)
        mt = wb._build_entry('tencent/Hunyuan-MT-7B', 'http://127.0.0.1:1/v1', 'sk-tok', use_responses=False)
        # WorkBuddy renders `${name}:${id}` unless name == id.
        self.assertEqual(gpt['name'], 'gpt-6.3-astra')
        self.assertEqual(gpt['description'], 'AURELIS')
        self.assertEqual(gpt['descriptionZh'], 'AURELIS 接入')
        self.assertTrue(gpt['supportsReasoning'])
        self.assertTrue(gpt['onlyReasoning'])
        self.assertEqual(gpt['reasoning'], {
            'effort': 'medium',
            'defaultEffort': 'medium',
            'supportedEfforts': ['low', 'medium', 'high', 'xhigh'],
            'summary': 'auto',
            'canDisableThinking': True,
        })
        self.assertEqual(mt['name'], 'tencent/Hunyuan-MT-7B')
        self.assertFalse(mt['supportsReasoning'])
        self.assertNotIn('onlyReasoning', mt)
        self.assertNotIn('reasoning', mt)

    def test_mcp_approvals_trust_hash_coexistence_revocation_and_symlink_guard(self):
        wb_dir = self.home / '.workbuddy'
        wb_dir.mkdir()
        archive = self.base_dir / 'unified' / 'setup.pyz'
        archive.parent.mkdir()
        archive.write_bytes(b'PK-fixture')
        approvals_file = wb_dir / 'mcp-approvals.json'
        user_approvals = {'deadbeef::my-playwright': 1700000000000}
        approvals_file.write_text(json.dumps(user_approvals), encoding='utf-8')

        expected_entry = wb._build_image_mcp_entry(archive, self.home)
        expected_material = f"{expected_entry['command']}|{','.join(sorted(expected_entry['args']))}|"
        expected_key = hashlib.sha256(expected_material.encode('utf-8')).hexdigest() + '::aurelis_image'

        done = threading.Event()
        proc = MagicMock()
        proc.wait.side_effect = lambda: (done.wait(5), 0)[1]
        settings_file = wb_dir / 'settings.json'
        user_settings = {'sandbox': {'preset': 5}, 'permissions': {'deny': ['WebFetch']}}
        settings_file.write_text(json.dumps(user_settings), encoding='utf-8')
        with patch('workbuddy_profile.subprocess.Popen', return_value=proc) as start:
            try:
                wb.launch(
                    '/opt/WorkBuddy/workbuddy', self.root, wb.UNIFIED_BASE, KEY, MODELS, {},
                    home=self.home, isolated=False, image_archive=archive,
                )
                self.assertEqual(start.call_args.kwargs['env'].get('CODEBUDDY_IMAGE_GEN_ENABLED'), '0')
                live_approvals = json.loads(approvals_file.read_text(encoding='utf-8'))
                self.assertEqual(live_approvals['deadbeef::my-playwright'], 1700000000000)
                self.assertIn(expected_key, live_approvals)
                self.assertIsInstance(live_approvals[expected_key], int)
                self.assertNotIn(KEY, approvals_file.read_text(encoding='utf-8'))
                live_settings = json.loads(settings_file.read_text(encoding='utf-8'))
                self.assertEqual(live_settings['sandbox'], {'preset': 5})
                self.assertEqual(live_settings['env']['CODEBUDDY_IMAGE_GEN_ENABLED'], '0')
                self.assertEqual(live_settings['permissions']['deny'], ['WebFetch', 'ImageGen'])
            finally:
                done.set()
                self._join_threads()
        self.assertEqual(json.loads(approvals_file.read_text(encoding='utf-8')), user_approvals)
        self.assertEqual(json.loads(settings_file.read_text(encoding='utf-8')), user_settings)

        # Scratch creation + crash recovery + revocation removes mcp-approvals.json cleanly.
        approvals_file.unlink()
        wb._update_mcp_json(wb_dir, expected_entry)
        wb._update_mcp_approvals_json(wb_dir, expected_key)
        wb._write_state(
            self.root, wb_dir, False,
            mcp_existed_before=False, mcp_managed=True,
            mcp_approval_key=expected_key, mcp_approvals_existed_before=False,
        )
        done2 = threading.Event()
        proc2 = MagicMock()
        proc2.wait.side_effect = lambda: (done2.wait(5), 0)[1]
        with patch('workbuddy_profile.subprocess.Popen', return_value=proc2) as start2:
            try:
                wb.launch(
                    '/opt/WorkBuddy/workbuddy', self.root, wb.UNIFIED_BASE, KEY, MODELS, {},
                    home=self.home, isolated=False, image_archive=None,
                )
                self.assertNotIn('CODEBUDDY_IMAGE_GEN_ENABLED', start2.call_args.kwargs['env'])
                self.assertFalse(approvals_file.exists())
            finally:
                done2.set()
                self._join_threads()

        if os.name == 'posix':
            outside = self.base_dir / 'outside-approvals.json'
            outside.write_text('{}', encoding='utf-8')
            approvals_file.symlink_to(outside)
            with self.assertRaises(wb.SetupError):
                wb.launch(
                    '/opt/WorkBuddy/workbuddy', self.root, wb.UNIFIED_BASE, KEY, MODELS, {},
                    home=self.home, isolated=False, image_archive=archive,
                )
            self.assertEqual(outside.read_text(encoding='utf-8'), '{}')
            self.assertFalse((wb_dir / 'mcp.json').exists())
            self.assertFalse((wb_dir / 'models.json').exists())


class WorkBuddySessionTests(unittest.TestCase):
    def test_dual_protocol_scoping_and_streaming(self):
        resp_only = [wb.DEFAULT]
        chat_only = [MODELS[0]]
        with patch('engine._connect') as connect, session(
            KEY, [wb.DEFAULT, MODELS[0]], response_models=resp_only, chat_models=chat_only
        ) as (endpoint, token):
            def send(method, path, auth, body=None, extra_headers=None):
                with closing(http.client.HTTPConnection(endpoint.split('/')[2], timeout=3)) as client:
                    hdrs = {'Authorization': 'Bearer ' + auth}
                    if extra_headers:
                        hdrs.update(extra_headers)
                    client.request(method, path, body, hdrs)
                    r = client.getresponse()
                    return r.status, r.read()

            # Models listing
            status, payload = send('GET', '/v1/models', token)
            self.assertEqual(status, 200)
            self.assertEqual([r['id'] for r in json.loads(payload)['data']], [wb.DEFAULT, MODELS[0]])

            # Auth, path, and per-endpoint model scoping
            self.assertEqual(send('POST', '/v1/responses', 'invalid', json.dumps({'model': wb.DEFAULT}))[0], 401)
            self.assertEqual(send('POST', '/v1/responses', token, json.dumps({'model': MODELS[0]}))[0], 400)
            self.assertEqual(send('POST', '/v1/chat/completions', token, json.dumps({'model': wb.DEFAULT}))[0], 400)
            self.assertEqual(send('POST', '/v1/admin', token, json.dumps({'model': wb.DEFAULT}))[0], 404)
            connect.assert_not_called()

            upstream = connect.return_value
            reply = upstream.getresponse.return_value.__enter__.return_value
            reply.status = 200
            reply.getheader.return_value = None
            reply.read1.side_effect = io.BytesIO(b'data: resp-ok\n\n').read1
            self.assertEqual(
                send('POST', '/v1/responses', token, json.dumps({'model': wb.DEFAULT}),
                     {'X-Conversation-ID': 'conv-123'}),
                (200, b'data: resp-ok\n\n'),
            )
            self.assertEqual(upstream.request.call_args.args[1], '/v1/responses')
            self.assertEqual(upstream.request.call_args.args[3]['Authorization'], 'Bearer ' + KEY)
            self.assertEqual(upstream.request.call_args.args[3]['X-Conversation-ID'], 'conv-123')

            reply.read1.side_effect = io.BytesIO(b'data: chat-ok\n\n').read1
            self.assertEqual(
                send('POST', '/v1/chat/completions', token, json.dumps({'model': MODELS[0]})),
                (200, b'data: chat-ok\n\n'),
            )
            self.assertEqual(upstream.request.call_args.args[1], '/v1/chat/completions')

    def test_direct_route_and_no_post_replay(self):
        key = 'ar-line-tenant-' + '0' * 32
        base = 'https://aurelisapi.com/connect/tenant/v1'
        with patch('engine._connect') as connect, session(key, MODELS, base=base, line='tenant') as (endpoint, token):
            with closing(http.client.HTTPConnection(endpoint.split('/')[2], timeout=3)) as client:
                upstream = connect.return_value
                upstream.request.side_effect = OSError('down')
                client.request('POST', '/v1/chat/completions', json.dumps({'model': MODELS[0]}),
                               {'Authorization': 'Bearer ' + token})
                self.assertEqual(client.getresponse().status, 502)
                self.assertEqual(upstream.request.call_count, 1)
                self.assertEqual(upstream.request.call_args.args[1], '/connect/tenant/v1/chat/completions')
                self.assertEqual(upstream.request.call_args.args[3]['Authorization'], 'Bearer ' + key)
        for untrusted, line in [(base + '?x=1', 'tenant'), (base, None),
                                (base, 'other'), ('https://example.org/connect/tenant/v1', 'tenant')]:
            with self.assertRaises(wb.SetupError):
                base_path(untrusted, key, line)

    def test_large_upload_fresh_connection_without_replay(self):
        received = []

        class Origin(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            def log_message(self, *args):
                pass
            def do_POST(self):
                length = int(self.headers['Content-Length'])
                received.append((self.client_address, self.path, len(self.rfile.read(length))))
                self.send_response(200)
                self.send_header('Content-Length', '0')
                self.end_headers()

        with ThreadingHTTPServer(('127.0.0.1', 0), Origin) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            dial = lambda _proxy: http.client.HTTPConnection(*server.server_address, timeout=5)
            try:
                with patch('engine._proxy', return_value=None), patch('engine._connect', side_effect=dial), \
                        session(KEY, MODELS) as (endpoint, token):
                    for size in (128, 5 << 20):
                        body = json.dumps({'model': wb.DEFAULT}).encode().ljust(size)
                        with closing(http.client.HTTPConnection(endpoint.split('/')[2], timeout=10)) as client:
                            client.request('POST', '/v1/responses', body, {'Authorization': 'Bearer ' + token})
                            r = client.getresponse()
                            r.read()
                            self.assertEqual(r.status, 200)
                self.assertEqual([n for _, _, n in received], [128, 5 << 20])
                self.assertEqual(len({addr for addr, _, _ in received}), 2)
            finally:
                server.shutdown()

    def test_sanitizes_nested_usage_details_for_workbuddy_zod(self):
        # Regression: WorkBuddy 5.11.8 @openai/agents validates usage.*_tokens_details
        # as z.record(z.string(), z.number()) and aborts on nested objects like
        # cache_write_tokens_details returned by gateway Responses/Chat endpoints.
        sse_event = (
            b'event: response.completed\n'
            b'data: {"type":"response.completed","response":{"id":"resp_1","status":"completed",'
            b'"usage":{"input_tokens":100,"output_tokens":20,"total_tokens":120,'
            b'"input_tokens_details":{"cached_tokens":32,"cache_write_tokens_details":{"ephemeral_5m":10},"note":null},'
            b'"output_tokens_details":{"reasoning_tokens":5,"nested":{"a":1}}}}}\n\n'
        )
        # Split mid-line across two TCP chunks to verify SSE line buffering.
        chunks = [sse_event[:90], sse_event[90:], b'']
        with patch('engine._connect') as connect, session(KEY, MODELS) as (endpoint, token):
            upstream = connect.return_value
            reply = upstream.getresponse.return_value.__enter__.return_value
            reply.status = 200
            reply.getheader.side_effect = lambda h: 'text/event-stream' if h == 'Content-Type' else None
            reply.read1.side_effect = chunks
            with closing(http.client.HTTPConnection(endpoint.split('/')[2], timeout=3)) as client:
                client.request('POST', '/v1/responses', json.dumps({'model': wb.DEFAULT}),
                               {'Authorization': 'Bearer ' + token})
                res = client.getresponse()
                body = res.read().decode('utf-8')
            self.assertEqual(res.status, 200)
            data_line = next(l for l in body.splitlines() if l.startswith('data:'))
            parsed = json.loads(data_line[5:].strip())
            usage = parsed['response']['usage']
            self.assertEqual(usage['input_tokens_details'], {'cached_tokens': 32})
            self.assertEqual(usage['output_tokens_details'], {'reasoning_tokens': 5})

            # Non-streaming JSON response must also sanitize nested details.
            raw_json = json.dumps({
                'id': 'chatcmpl-1',
                'usage': {
                    'prompt_tokens': 10,
                    'prompt_tokens_details': {'cached_tokens': 4, 'cache_write_tokens_details': {'x': 1}},
                },
            }).encode('utf-8')
            reply.getheader.side_effect = lambda h: 'application/json' if h == 'Content-Type' else None
            reply.read.return_value = raw_json
            with closing(http.client.HTTPConnection(endpoint.split('/')[2], timeout=3)) as client:
                client.request('POST', '/v1/chat/completions', json.dumps({'model': wb.DEFAULT}),
                               {'Authorization': 'Bearer ' + token})
                res = client.getresponse()
                parsed_json = json.loads(res.read().decode('utf-8'))
            self.assertEqual(parsed_json['usage']['prompt_tokens_details'], {'cached_tokens': 4})

    def test_responses_reasoning_request_normalization_and_live_thinking_bridge(self):
        # Outbound normalization: ensures reasoning.summary='auto' and respects thinking-off requests.
        raw_off = json.dumps({'model': wb.DEFAULT, 'input': 'hi'}).encode()
        self.assertEqual(wbs._normalize_responses_request(json.loads(raw_off), raw_off), raw_off)

        req_no_summary = {'model': wb.DEFAULT, 'reasoning': {'effort': 'high'}}
        norm = json.loads(wbs._normalize_responses_request(req_no_summary, b'{}'))
        self.assertEqual(norm['reasoning'], {'effort': 'high', 'summary': 'auto'})

        req_top_summary = {'model': wb.DEFAULT, 'reasoning': {'effort': 'low'}, 'reasoning_summary': 'detailed'}
        norm2 = json.loads(wbs._normalize_responses_request(req_top_summary, b'{}'))
        self.assertNotIn('reasoning_summary', norm2)
        self.assertEqual(norm2['reasoning'], {'effort': 'low', 'summary': 'detailed'})

        req_effort = {'model': wb.DEFAULT, 'reasoning_effort': 'xhigh'}
        norm3 = json.loads(wbs._normalize_responses_request(req_effort, b'{}'))
        self.assertNotIn('reasoning_effort', norm3)
        self.assertEqual(norm3['reasoning'], {'effort': 'xhigh', 'summary': 'auto'})

        # Inbound SSE reasoning bridge: mirrors summary deltas to choices[0].delta.reasoning_content,
        # preserving inter-word spaces and inserting paragraph breaks across summary parts.
        events = [
            ('response.reasoning_summary_part.added', {'type': 'response.reasoning_summary_part.added', 'sequence_number': 1, 'part': {'type': 'summary_text', 'text': ''}}),
            ('response.reasoning_summary_text.delta', {'type': 'response.reasoning_summary_text.delta', 'sequence_number': 2, 'delta': '**Step 1**'}),
            ('response.reasoning_summary_text.delta', {'type': 'response.reasoning_summary_text.delta', 'sequence_number': 3, 'delta': ' '}),
            ('response.reasoning_summary_text.delta', {'type': 'response.reasoning_summary_text.delta', 'sequence_number': 4, 'delta': 'Compute 6*7.'}),
            ('response.reasoning_summary_part.added', {'type': 'response.reasoning_summary_part.added', 'sequence_number': 5, 'part': {'type': 'summary_text', 'text': ''}}),
            ('response.reasoning_summary_text.delta', {'type': 'response.reasoning_summary_text.delta', 'sequence_number': 6, 'delta': '**Step 2** Answer 42.'}),
            ('response.output_text.delta', {'type': 'response.output_text.delta', 'sequence_number': 7, 'item_id': 'msg_1', 'output_index': 1, 'content_index': 0, 'delta': '42'}),
            ('response.completed', {'type': 'response.completed', 'sequence_number': 8, 'response': {'id': 'r1', 'status': 'completed', 'output': []}}),
        ]
        stream = b''.join(
            f'event: {t}\ndata: {json.dumps(obj)}\n\n'.encode('utf-8') for t, obj in events
        )
        with patch('engine._connect') as connect, session(KEY, MODELS) as (endpoint, token):
            upstream = connect.return_value
            reply = upstream.getresponse.return_value.__enter__.return_value
            reply.status = 200
            reply.getheader.side_effect = lambda h: 'text/event-stream' if h == 'Content-Type' else None
            # Split across odd chunk boundary to test line reassembly.
            reply.read1.side_effect = [stream[:73], stream[73:241], stream[241:], b'']
            with closing(http.client.HTTPConnection(endpoint.split('/')[2], timeout=3)) as client:
                client.request('POST', '/v1/responses', json.dumps({'model': wb.DEFAULT, 'reasoning': {'effort': 'medium'}}),
                               {'Authorization': 'Bearer ' + token})
                res = client.getresponse()
                body = res.read().decode('utf-8')
            self.assertEqual(res.status, 200)
            sent_body = json.loads(upstream.request.call_args.args[2])
            self.assertEqual(sent_body['reasoning'], {'effort': 'medium', 'summary': 'auto'})
            thought_chunks = []
            for line in body.splitlines():
                if not line.startswith('data:'):
                    continue
                ev = json.loads(line[5:].strip())
                rc = (ev.get('choices') or [{}])[0].get('delta', {}).get('reasoning_content')
                if rc is not None:
                    self.assertNotEqual(rc.strip(), '')
                    thought_chunks.append(rc)
            self.assertEqual(''.join(thought_chunks), '**Step 1** Compute 6*7.\n\n**Step 2** Answer 42.')

    def test_responses_image_generation_call_saves_png_injects_markdown_and_serves_media(self):
        png_bytes = _make_valid_png(4, 3)
        png_b64 = base64.b64encode(png_bytes).decode('ascii')
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / '空间 work'
            ws.mkdir()
            img_item = {
                'id': 'ig_1', 'type': 'image_generation_call', 'status': 'completed', 'result': png_b64,
            }
            msg_item = {
                'id': 'msg_1', 'type': 'message', 'role': 'assistant', 'status': 'completed',
                'content': [{'type': 'output_text', 'text': '图片已生成。', 'annotations': []}],
            }
            events = [
                ('response.output_item.done', {'type': 'response.output_item.done', 'sequence_number': 1, 'output_index': 0, 'item': img_item}),
                ('response.output_text.delta', {'type': 'response.output_text.delta', 'sequence_number': 2, 'item_id': 'msg_1', 'output_index': 1, 'content_index': 0, 'delta': '图片已生成。'}),
                ('response.output_text.done', {'type': 'response.output_text.done', 'sequence_number': 3, 'item_id': 'msg_1', 'output_index': 1, 'content_index': 0, 'text': '图片已生成。'}),
                ('response.content_part.done', {'type': 'response.content_part.done', 'sequence_number': 4, 'item_id': 'msg_1', 'output_index': 1, 'content_index': 0, 'part': {'type': 'output_text', 'text': '图片已生成。', 'annotations': []}}),
                ('response.output_item.done', {'type': 'response.output_item.done', 'sequence_number': 5, 'output_index': 1, 'item': msg_item}),
                ('response.completed', {'type': 'response.completed', 'sequence_number': 6, 'response': {'id': 'resp_img', 'status': 'completed', 'output': [img_item, msg_item]}}),
            ]
            stream = b''.join(f'event: {t}\ndata: {json.dumps(obj, ensure_ascii=False)}\n\n'.encode('utf-8') for t, obj in events)
            with patch('engine._connect') as connect, session(KEY, MODELS, image_workspace=ws) as (endpoint, token):
                upstream = connect.return_value
                reply = upstream.getresponse.return_value.__enter__.return_value
                reply.status = 200
                reply.getheader.side_effect = lambda h: 'text/event-stream' if h == 'Content-Type' else None
                reply.read1.side_effect = [stream[:120], stream[120:], b'']
                host = endpoint.split('/')[2]
                with closing(http.client.HTTPConnection(host, timeout=3)) as client:
                    client.request('POST', '/v1/responses', json.dumps({'model': wb.DEFAULT}),
                                   {'Authorization': 'Bearer ' + token})
                    res = client.getresponse()
                    raw_sse = res.read().decode('utf-8')
                self.assertEqual(res.status, 200)

                # Saved exactly once on disk (not duplicated by response.completed).
                saved_files = list((ws / 'output').glob('gpt-image-*.png'))
                self.assertEqual(len(saved_files), 1)
                self.assertEqual(saved_files[0].read_bytes(), png_bytes)

                # Verify SSE framing (strictly monotonic sequence_number, no back-to-back duplicate event: lines).
                blocks = [b for b in raw_sse.strip().split('\n\n') if b.strip()]
                seqs = []
                streamed_text = ''
                completed_text = ''
                for block in blocks:
                    lines = block.splitlines()
                    event_lines = [l for l in lines if l.startswith('event:')]
                    self.assertEqual(len(event_lines), 1, f'Bad SSE framing: {block}')
                    data_line = next(l for l in lines if l.startswith('data:'))
                    obj = json.loads(data_line[5:].strip())
                    seqs.append(obj['sequence_number'])
                    if obj['type'] == 'response.output_text.delta':
                        streamed_text += obj['delta']
                    elif obj['type'] == 'response.completed':
                        completed_text = obj['response']['output'][1]['content'][0]['text']
                self.assertEqual(seqs, sorted(seqs))
                self.assertEqual(len(seqs), len(set(seqs)))
                self.assertEqual(streamed_text, completed_text)
                m = re.search(r'!\[AURELIS generated image\]\((http://127\.0\.0\.1:\d+/media/[A-Za-z0-9_-]+/gpt-image-[0-9a-f]{24}\.png)\)', streamed_text)
                self.assertIsNotNone(m, streamed_text)
                self.assertIn(f'[Open original PNG](<{saved_files[0].resolve().as_posix()}>)', streamed_text)

                # Media endpoint serves exact PNG without Bearer auth, rejects invalid tokens/paths.
                media_path = '/' + m.group(1).split('/', 3)[3]
                with closing(http.client.HTTPConnection(host, timeout=3)) as client:
                    client.request('GET', media_path)
                    r = client.getresponse()
                    self.assertEqual(r.status, 200)
                    self.assertEqual(r.getheader('Content-Type'), 'image/png')
                    self.assertEqual(r.getheader('X-Content-Type-Options'), 'nosniff')
                    self.assertEqual(r.read(), png_bytes)
                for bad in ('/media/wrongtoken12345678/' + saved_files[0].name, '/media/../etc/passwd', '/v1/models'):
                    with closing(http.client.HTTPConnection(host, timeout=3)) as client:
                        client.request('GET', bad)
                        r = client.getresponse()
                        r.read()
                        self.assertIn(r.status, (401, 404))

                # Edge case 1: image-only turn (no assistant message) synthesizes clean assistant message.
                img2 = {'id': 'ig_2', 'type': 'image_generation_call', 'status': 'completed', 'result': png_b64}
                only_stream = b''.join(
                    f'event: {t}\ndata: {json.dumps(obj)}\n\n'.encode('utf-8') for t, obj in [
                        ('response.output_item.done', {'type': 'response.output_item.done', 'sequence_number': 1, 'output_index': 0, 'item': img2}),
                        ('response.completed', {'type': 'response.completed', 'sequence_number': 2, 'response': {'id': 'resp_only', 'status': 'completed', 'output': [img2]}}),
                    ]
                )
                reply.read1.side_effect = [only_stream, b'']
                with closing(http.client.HTTPConnection(host, timeout=3)) as client:
                    client.request('POST', '/v1/responses', json.dumps({'model': wb.DEFAULT}),
                                   {'Authorization': 'Bearer ' + token})
                    res2 = client.getresponse()
                    raw2 = res2.read().decode('utf-8')
                self.assertEqual(res2.status, 200)
                self.assertIn('![AURELIS generated image](http://127.0.0.1:', raw2)
                self.assertEqual(len(list((ws / 'output').glob('gpt-image-*.png'))), 2)

                # Edge case 2: corrupt base64 / invalid PNG does not crash SSE stream.
                bad_img = {'id': 'ig_bad', 'type': 'image_generation_call', 'status': 'completed', 'result': 'not-valid-png!!!'}
                bad_stream = b''.join(
                    f'event: {t}\ndata: {json.dumps(obj)}\n\n'.encode('utf-8') for t, obj in [
                        ('response.output_item.done', {'type': 'response.output_item.done', 'sequence_number': 1, 'output_index': 0, 'item': bad_img}),
                        ('response.completed', {'type': 'response.completed', 'sequence_number': 2, 'response': {'id': 'resp_bad', 'status': 'completed', 'output': [bad_img]}}),
                    ]
                )
                reply.read1.side_effect = [bad_stream, b'']
                with closing(http.client.HTTPConnection(host, timeout=3)) as client:
                    client.request('POST', '/v1/responses', json.dumps({'model': wb.DEFAULT}),
                                   {'Authorization': 'Bearer ' + token})
                    res3 = client.getresponse()
                    res3.read()
                self.assertEqual(res3.status, 200)
                self.assertEqual(len(list((ws / 'output').glob('gpt-image-*.png'))), 2)

                # Edge case 3: non-streaming JSON /v1/responses saves PNG and injects Markdown.
                reply.getheader.side_effect = lambda h: 'application/json' if h == 'Content-Type' else None
                reply.read.return_value = json.dumps({
                    'id': 'resp_json', 'status': 'completed',
                    'output': [
                        {'id': 'ig_json', 'type': 'image_generation_call', 'status': 'completed', 'result': png_b64},
                        {'id': 'm_json', 'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'Done.'}]},
                    ],
                }).encode('utf-8')
                with closing(http.client.HTTPConnection(host, timeout=3)) as client:
                    client.request('POST', '/v1/responses', json.dumps({'model': wb.DEFAULT}),
                                   {'Authorization': 'Bearer ' + token})
                    res4 = client.getresponse()
                    parsed4 = json.loads(res4.read().decode('utf-8'))
                self.assertIn('![AURELIS generated image](http://127.0.0.1:', parsed4['output'][1]['content'][0]['text'])

    def test_mcp_local_image_markdown_rewritten_for_chat_and_responses_streams(self):
        png_bytes = _make_valid_png(3, 3)
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / 'ws'
            out_dir = ws / 'output'
            out_dir.mkdir(parents=True)
            img_name = 'gpt-image-' + 'a' * 24 + '.png'
            img_path = out_dir / img_name
            img_path.write_bytes(png_bytes)
            outside = Path(tmp) / ('gpt-image-' + 'b' * 24 + '.png')
            outside.write_bytes(png_bytes)

            md = (
                f'Here it is:\n\n![AURELIS generated image](<{img_path.as_posix()}>)\n\n'
                f'[Open original PNG](<{img_path.as_posix()}>)\n\n'
                f'![outside](<{outside.as_posix()}>)'
            )
            # Split the Markdown image syntax across 4 tiny chat SSE chunks.
            parts = [md[:18], md[18:45], md[45:90], md[90:]]
            chat_stream = b''.join(
                f'data: {json.dumps({"choices": [{"index": 0, "delta": {"content": p}}]})}\n\n'.encode('utf-8')
                for p in parts
            ) + b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'

            with patch('engine._connect') as connect, session(KEY, MODELS, image_workspace=ws) as (endpoint, token):
                upstream = connect.return_value
                reply = upstream.getresponse.return_value.__enter__.return_value
                reply.status = 200
                reply.getheader.side_effect = lambda h: 'text/event-stream' if h == 'Content-Type' else None
                reply.read1.side_effect = [chat_stream, b'']
                host = endpoint.split('/')[2]
                with closing(http.client.HTTPConnection(host, timeout=3)) as client:
                    client.request('POST', '/v1/chat/completions', json.dumps({'model': wb.DEFAULT}),
                                   {'Authorization': 'Bearer ' + token})
                    res = client.getresponse()
                    raw = res.read().decode('utf-8')
                self.assertEqual(res.status, 200)
                combined = ''
                for line in raw.splitlines():
                    if line.startswith('data:') and line.strip() != 'data: [DONE]':
                        ev = json.loads(line[5:].strip())
                        combined += ev['choices'][0]['delta'].get('content', '')
                # Verified workspace image rewritten to loopback URL; link & outside file untouched.
                m = re.search(r'!\[AURELIS generated image\]\((http://127\.0\.0\.1:\d+/media/[A-Za-z0-9_-]+/' + img_name + r')\)', combined)
                self.assertIsNotNone(m, combined)
                self.assertIn(f'[Open original PNG](<{img_path.as_posix()}>)', combined)
                self.assertIn(f'![outside](<{outside.as_posix()}>)', combined)
                media_path = '/' + m.group(1).split('/', 3)[3]
                with closing(http.client.HTTPConnection(host, timeout=3)) as client:
                    client.request('GET', media_path)
                    r = client.getresponse()
                    self.assertEqual(r.status, 200)
                    self.assertEqual(r.read(), png_bytes)

    def test_responses_defers_verified_images_until_done_zero_flash_and_edge_paths(self):
        from urllib.parse import quote
        png_bytes = _make_valid_png(4, 4)
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / 'AURELIS image (1)'
            out_dir = ws / 'output'
            out_dir.mkdir(parents=True)
            names = [f'gpt-image-{ch * 24}.png' for ch in ('a', 'b', 'c')]
            paths = []
            for name in names:
                p = out_dir / name
                p.write_bytes(png_bytes)
                paths.append(p)
            outside = Path(tmp) / ('gpt-image-' + 'd' * 24 + '.png')
            outside.write_bytes(png_bytes)

            encoded_p2 = quote(paths[1].as_posix(), safe='/')
            full_text = (
                'Intro text before images.\n\n'
                '![external](https://example.com/logo.png)\n\n'
                f'![outside](<{outside.as_posix()}>)\n\n'
                f'### 1\n![古风 [v1]](<{paths[0].as_posix()}>)\n\n'
                f'[下载原图1](<{paths[0].as_posix()}>)\n\n'
                f'### 2\n![卡通 \\[encoded\\]]({encoded_p2})\n\n'
                f'### 3\n![赛博]({paths[2].as_posix()})\n'
            )

            # Stream character-by-character to stress every single split boundary!
            sse_chunks = [
                'event: response.created\ndata: {"type":"response.created","sequence_number":0,"response":{"id":"r1"}}\n\n',
            ]
            seq = 1
            for ch in full_text:
                ev = {
                    'type': 'response.output_text.delta',
                    'sequence_number': seq,
                    'item_id': 'msg_1',
                    'output_index': 0,
                    'content_index': 0,
                    'delta': ch,
                }
                sse_chunks.append(f'event: response.output_text.delta\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n')
                seq += 1
            done_ev = {
                'type': 'response.output_text.done',
                'sequence_number': seq,
                'item_id': 'msg_1',
                'output_index': 0,
                'content_index': 0,
                'text': full_text,
            }
            sse_chunks.append(f'event: response.output_text.done\ndata: {json.dumps(done_ev, ensure_ascii=False)}\n\n')
            seq += 1
            comp_ev = {
                'type': 'response.completed',
                'sequence_number': seq,
                'response': {
                    'id': 'r1',
                    'status': 'completed',
                    'output': [{
                        'id': 'msg_1',
                        'type': 'message',
                        'role': 'assistant',
                        'status': 'completed',
                        'content': [{'type': 'output_text', 'text': full_text, 'annotations': []}],
                    }],
                },
            }
            sse_chunks.append(f'event: response.completed\ndata: {json.dumps(comp_ev, ensure_ascii=False)}\n\n')
            stream_bytes = ''.join(sse_chunks).encode('utf-8')

            with patch('engine._connect') as connect, session(KEY, MODELS, image_workspace=ws) as (endpoint, token):
                upstream = connect.return_value
                reply = upstream.getresponse.return_value.__enter__.return_value
                reply.status = 200
                reply.getheader.side_effect = lambda h: 'text/event-stream' if h == 'Content-Type' else None
                reply.read1.side_effect = [stream_bytes, b'']
                host = endpoint.split('/')[2]
                with closing(http.client.HTTPConnection(host, timeout=5)) as client:
                    client.request('POST', '/v1/responses', json.dumps({'model': wb.DEFAULT, 'stream': True}),
                                   {'Authorization': 'Bearer ' + token})
                    res = client.getresponse()
                    raw = res.read().decode('utf-8')
                self.assertEqual(res.status, 200)

                events = [json.loads(line[5:].strip()) for line in raw.splitlines() if line.startswith('data:')]
                seqs = [ev['sequence_number'] for ev in events if 'sequence_number' in ev]
                self.assertEqual(seqs, sorted(set(seqs)))

                # Split deltas into pre-flush (streaming) and the final atomic delta right before output_text.done.
                done_idx = next(i for i, ev in enumerate(events) if ev.get('type') == 'response.output_text.done')
                deltas_before_done = [ev for ev in events[:done_idx] if ev.get('type') == 'response.output_text.delta']
                streaming_prefix = ''.join(ev['delta'] for ev in deltas_before_done[:-1])
                final_atomic_delta = deltas_before_done[-1]['delta']

                # Intro + external + outside images stream live immediately; ZERO verified media URLs flash early!
                self.assertIn('Intro text before images.', streaming_prefix)
                self.assertIn('![external](https://example.com/logo.png)', streaming_prefix)
                self.assertIn(f'![outside](<{outside.as_posix()}>)', streaming_prefix)
                self.assertNotIn('http://127.0.0.1:', streaming_prefix)
                self.assertNotIn('/media/', streaming_prefix)
                self.assertNotIn(names[0], streaming_prefix)

                # Final atomic delta carries all 3 rewritten loopback URLs + preserved original link!
                for name in names:
                    m = re.search(r'http://127\.0\.0\.1:\d+/media/[A-Za-z0-9_-]+/' + name, final_atomic_delta)
                    self.assertIsNotNone(m, final_atomic_delta)
                    media_path = '/' + m.group(0).split('/', 3)[3]
                    with closing(http.client.HTTPConnection(host, timeout=3)) as client:
                        client.request('GET', media_path)
                        r = client.getresponse()
                        self.assertEqual(r.status, 200)
                        self.assertEqual(r.read(), png_bytes)
                self.assertIn(f'[下载原图1](<{paths[0].as_posix()}>)', final_atomic_delta)
                self.assertEqual(streaming_prefix + final_atomic_delta, events[done_idx]['text'])
                comp_text = events[-1]['response']['output'][0]['content'][0]['text']
                self.assertEqual(comp_text, events[done_idx]['text'])

    def test_responses_flushes_deferred_image_without_output_text_done_and_chat_zero_flash(self):
        png_bytes = _make_valid_png(2, 2)
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / 'ws'
            out_dir = ws / 'output'
            out_dir.mkdir(parents=True)
            img_name = 'gpt-image-' + 'f' * 24 + '.png'
            img_path = out_dir / img_name
            img_path.write_bytes(png_bytes)
            md = f'Before.\n\n![ok](<{img_path.as_posix()}>)\n\nAfter.'

            # Case 1: /v1/responses ending directly with response.completed (no output_text.done).
            resp_stream = ''.join([
                f'event: response.output_text.delta\ndata: {json.dumps({"type":"response.output_text.delta","sequence_number":1,"item_id":"m1","output_index":0,"content_index":0,"delta":md[:15]})}\n\n',
                f'event: response.output_text.delta\ndata: {json.dumps({"type":"response.output_text.delta","sequence_number":2,"item_id":"m1","output_index":0,"content_index":0,"delta":md[15:]})}\n\n',
                f'event: response.completed\ndata: {json.dumps({"type":"response.completed","sequence_number":3,"response":{"id":"r2","output":[]}})}\n\n',
            ]).encode('utf-8')

            # Case 2: /v1/chat/completions must NOT emit loopback URL until finish_reason chunk.
            chat_chunks = [
                f'data: {json.dumps({"choices":[{"index":0,"delta":{"content":ch}}]})}\n\n'
                for ch in md
            ] + ['data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n']
            chat_stream = ''.join(chat_chunks).encode('utf-8')

            with patch('engine._connect') as connect, session(KEY, MODELS, image_workspace=ws) as (endpoint, token):
                upstream = connect.return_value
                reply = upstream.getresponse.return_value.__enter__.return_value
                reply.status = 200
                reply.getheader.side_effect = lambda h: 'text/event-stream' if h == 'Content-Type' else None
                host = endpoint.split('/')[2]

                reply.read1.side_effect = [resp_stream, b'']
                with closing(http.client.HTTPConnection(host, timeout=3)) as client:
                    client.request('POST', '/v1/responses', json.dumps({'model': wb.DEFAULT, 'stream': True}),
                                   {'Authorization': 'Bearer ' + token})
                    raw1 = client.getresponse().read().decode('utf-8')
                evs1 = [json.loads(line[5:].strip()) for line in raw1.splitlines() if line.startswith('data:')]
                text1 = ''.join(e['delta'] for e in evs1 if e.get('type') == 'response.output_text.delta')
                self.assertIn('Before.\n\n![ok](http://127.0.0.1:', text1)
                self.assertIn('\n\nAfter.', text1)

                reply.read1.side_effect = [chat_stream, b'']
                with closing(http.client.HTTPConnection(host, timeout=3)) as client:
                    client.request('POST', '/v1/chat/completions', json.dumps({'model': wb.DEFAULT, 'stream': True}),
                                   {'Authorization': 'Bearer ' + token})
                    raw2 = client.getresponse().read().decode('utf-8')
                evs2 = [json.loads(line[5:].strip()) for line in raw2.splitlines()
                        if line.startswith('data:') and line.strip() != 'data: [DONE]']
                non_final = ''.join(e['choices'][0]['delta'].get('content', '') for e in evs2 if e['choices'][0].get('finish_reason') is None)
                final_chunk = ''.join(e['choices'][0]['delta'].get('content', '') for e in evs2 if e['choices'][0].get('finish_reason') is not None)
                self.assertIn('Before.', non_final)
                self.assertNotIn('http://127.0.0.1:', non_final)
                self.assertIn('![ok](http://127.0.0.1:', final_chunk)
                self.assertIn('After.', final_chunk)


if __name__ == '__main__':
    unittest.main()
