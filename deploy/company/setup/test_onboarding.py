"""Exercise the local rules and platform-funded transport without network access."""
import json
from concurrent.futures import ThreadPoolExecutor
from unittest import TestCase
from unittest.mock import Mock, patch

import onboarding as flow
import repair


class Rules(TestCase):
    def setUp(self):
        self.key = flow.DiagnosticKey('fixture-' + 'x' * 32)
        self.enterContext(patch('clock_sync.check_clock_skew', return_value={}))
        self.local_failure = self.enterContext(patch('repair.local_failure', return_value=''))
        self.enterContext(patch('onboarding._device', return_value='f' * 64))
        self.catalog = self.enterContext(patch('engine.get_json'))
        self.connect = self.enterContext(patch('engine.connect_for_post'))
        self.conn = self.connect.return_value
        self.response = self.conn.getresponse.return_value
        self.response.status = 200
        self.response.read.return_value = b'{"action":"rescan"}'

    def run_check(self, key, code='INTERNAL', stage='detect'):
        return flow.diagnose(code, key, platform='linux', clients=['private-path'], stage=stage)

    def test_local_only(self):
        for code in set(repair.FAILURES) - {'INTERNAL'} | {'AUTH_DENIED', 'UNKNOWN', 'NETWORK'}:
            self.assertEqual(self.run_check(self.key, code), '')
        for key in (None, str(self.key)):
            self.assertEqual(self.run_check(key), '')
        self.catalog.assert_not_called()
        self.connect.assert_not_called()

    def test_summary_only_and_one_post(self):
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(self.run_check, [self.key] * 8))
        self.assertEqual(results.count('rescan'), 1)
        self.conn.request.assert_called_once()
        args, kwargs = self.conn.request.call_args
        self.assertEqual(args, ('POST', '/api/assistant/diagnose'))
        self.assertEqual(kwargs['headers'], {'Content-Type': 'application/json'})
        body = json.loads(kwargs['body'])
        self.assertEqual(set(body), {'platform', 'stage', 'client_count', 'has_node', 'has_npm', 'device'})
        self.assertEqual((body['platform'], body['stage'], body['client_count'], body['device']),
                         ('linux', 'detect', 1, 'f' * 64))
        self.assertIs(type(body['has_node']), bool)
        self.assertIs(type(body['has_npm']), bool)
        self.assertNotIn('private-path', kwargs['body'].decode())
        self.assertNotIn(self.key, kwargs['body'].decode())
        self.catalog.assert_not_called()
        self.conn.close.assert_called_once()

    def test_invalid_or_failed_response_cannot_trigger_repair(self):
        self.assertEqual(self.run_check(self.key, stage='configure'), flow.REPORT)
        rejects = [b'{"action":"rescan","command":"fixture"}', b'{"action":"arbitrary command"}',
                   b'{"action":"report","action":"rescan"}', b'{"action":["rescan"]}',
                   b'[{"action":"rescan"}]', b' ' * 513, b'{']
        for raw in rejects:
            with self.subTest(raw=raw[:50]):
                self.response.read.return_value = raw
                self.assertEqual(self.run_check(flow.DiagnosticKey(self.key)), flow.UNAVAILABLE)
        self.response.read.return_value = b'{"action":"rescan"}'
        for status in [302, 403, 429, 503]:
            self.response.status = status
            self.assertEqual(self.run_check(flow.DiagnosticKey(self.key)), flow.UNAVAILABLE)
        self.assertEqual(self.conn.request.call_count, 1 + len(rejects) + 4)

    def test_clock_read_only(self):
        with patch('clock_sync.check_clock_skew', return_value={'skewed': True}):
            self.assertIn('时间偏差', self.run_check(self.key))
        self.connect.assert_not_called()

    def test_standalone_local_result_and_local_failure_do_not_call_ai(self):
        progress = Mock()
        with patch('onboarding._standalone_scan', return_value=['client']):
            self.assertIn('已检测到 1 个', flow.troubleshoot('linux', progress))
        self.local_failure.return_value = '本机磁盘空间不足。'
        self.assertEqual(flow.troubleshoot('windows', progress), self.local_failure.return_value)
        self.connect.assert_not_called()

    def test_standalone_keyless_rescan_is_bounded(self):
        progress = Mock()
        with patch('onboarding._standalone_scan', side_effect=[RuntimeError, RuntimeError]) as scan:
            self.assertEqual(flow.troubleshoot('windows', progress), flow.REPORT)
        self.assertEqual(scan.call_count, 2)
        self.assertEqual([call.args[0] for call in progress.call_args_list],
                         ['detect', 'diagnose', 'repair'])
        self.conn.request.assert_called_once()
        self.assertEqual(json.loads(self.conn.request.call_args.kwargs['body'])['client_count'], 0)

    def test_standalone_local_retry_uses_no_service(self):
        with patch('onboarding._standalone_scan', side_effect=[FileNotFoundError, ['client']]) as scan, \
                patch('repair.time.sleep'):
            self.assertIn('已检测到 1 个', flow.troubleshoot('linux', Mock()))
        self.assertEqual(scan.call_count, 2)
        self.connect.assert_not_called()


class LocalRules(TestCase):
    def test_device_identifier_is_stable_and_scoped(self):
        identifier = 'a' * 32
        with patch('onboarding.sys.platform', 'linux'), \
                patch('onboarding.Path.read_text', return_value=identifier):
            first = flow._device()
            self.assertEqual(first, flow._device())
        self.assertRegex(first, r'^[a-f0-9]{64}$')
        self.assertNotIn(identifier, first)

    def test_random_uuid_node_is_not_a_stable_identifier(self):
        with patch('onboarding.sys.platform', 'linux'), \
                patch('onboarding.Path.read_text', side_effect=OSError), \
                patch('onboarding.uuid.getnode', return_value=1 << 40):
            self.assertRaises(ValueError, flow._device)

    def test_local_environment(self):
        with patch('repair.os.access', return_value=False):
            self.assertIn('不可写', repair.local_failure('INTERNAL'))
        with patch('repair.shutil.disk_usage', return_value=Mock(free=10)):
            self.assertIn('空间不足', repair.local_failure('INTERNAL'))

    def test_local_retry(self):
        with patch('repair.time.sleep'):
            for error in (InterruptedError, BlockingIOError, FileNotFoundError):
                scan = Mock(side_effect=[error, ['app']])
                self.assertEqual(repair.scan_clients(scan), ['app'])
            scan = Mock(side_effect=BlockingIOError)
            self.assertRaises(BlockingIOError, repair.scan_clients, scan)
            self.assertEqual(scan.call_count, 2)
            scan = Mock(side_effect=PermissionError)
            self.assertRaises(PermissionError, repair.scan_clients, scan)
            scan.assert_called_once()


class StandaloneWindowsScan(TestCase):
    def test_each_scan_uses_one_fresh_start_menu_snapshot(self):
        snapshots = [frozenset(), frozenset({'OpenAI.Codex_123!App'})]
        with patch('windows_apps.start_app_ids', side_effect=snapshots) as fetch, \
                patch('windows_apps.detected_apps', return_value=('app',)) as detect:
            for snapshot in snapshots:
                self.assertEqual(flow._standalone_scan('windows'), ('app',))
                detect.assert_called_with(start_apps=snapshot)
            self.assertEqual(fetch.call_count, 2)
