"""Unit tests for quota parsing, safe Mihomo hot-switch, and auto profile refresh."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

import egress_clients as ec
import egress_core as core
import egress_profile as ep
import egress_setup as es
from engine import SetupError


def _sample_bundle(
    *,
    line_id: str = 'acme',
    version: str = 'v2',
    ipv4: str = '8.8.8.8',
    bypass: list[str] | None = None,
    quota: dict | None = None,
    timezone: str | None = 'America/Los_Angeles',
    locale: str | None = 'en_us',
    subscription_url: str | None = None,
) -> dict:
    eg: dict = {
        'id': 'la-01',
        'name': 'Los Angeles 01',
        'ipv4': ipv4,
        'proxy': {
            'type': 'vless',
            'server': ipv4,
            'port': 443,
            'uuid': '550e8400-e29b-41d4-a716-446655440000',
            'tls': True,
            'servername': 'www.microsoft.com',
        },
    }
    if timezone is not None:
        eg['timezone'] = timezone
    if locale is not None:
        eg['locale'] = locale
    doc: dict = {
        'line_id': line_id,
        'name': 'Acme Line',
        'profile_version': version,
        'default_egress_id': 'la-01',
        'relay_bypass_hosts': bypass if bypass is not None else ['aurelisapi.com'],
        'egresses': [eg],
    }
    if quota is not None:
        doc['quota'] = quota
    if subscription_url is not None:
        doc['subscription_url'] = subscription_url
    return doc


class QuotaParsingAndFormattingTests(unittest.TestCase):
    def test_valid_active_quota_and_locale_preserved(self):
        raw = _sample_bundle(
            quota={
                'status': 'active',
                'used_bytes': 120_000_000_000,
                'quota_bytes': 500_000_000_000,
                'remaining_bytes': 380_000_000_000,
                'expires_at': '2027-01-24T16:00:00Z',
                'reset_day': 15,
                'quota_mode': 'dynamic_by_active',
                'speed_limit_mbps': 250,
                'device_limit': 3,
                'untrusted_extra': 'drop-me',
            },
            locale='en_us',
        )
        parsed = ep.parse_client_egress_bundle(raw)
        self.assertEqual(parsed, ep.validate_egress_bundle(raw))
        self.assertEqual(parsed['egresses'][0]['locale'], 'en-US')
        self.assertEqual(parsed['quota'], {
            'status': 'active',
            'used_bytes': 120_000_000_000,
            'quota_bytes': 500_000_000_000,
            'remaining_bytes': 380_000_000_000,
            'expires_at': '2027-01-24T16:00:00Z',
            'reset_day': 15,
            'quota_mode': 'dynamic_by_active',
            'speed_limit_mbps': 250,
            'device_limit': 3,
        })
        self.assertNotIn('untrusted_extra', parsed['quota'])

    def test_quota_exceeded_accepted(self):
        raw = _sample_bundle(quota={'status': 'quota_exceeded', 'used_bytes': 500_000_000_000, 'quota_bytes': 500_000_000_000, 'reset_day': 1})
        parsed = ep.parse_client_egress_bundle(raw)
        self.assertEqual(parsed['quota']['status'], 'quota_exceeded')

    def test_absent_quota_backward_compatible(self):
        raw = _sample_bundle(quota=None, locale=None)
        parsed = ep.parse_client_egress_bundle(raw)
        self.assertNotIn('quota', parsed)
        self.assertNotIn('locale', parsed['egresses'][0])

    def test_invalid_quota_rejected(self):
        bad_quotas = [
            'not-a-dict',
            {'status': 'unknown_state'},
            {'status': 'active', 'used_bytes': -1},
            {'status': 'active', 'quota_bytes': -10},
            {'status': 'active', 'remaining_bytes': True},
            {'status': 'active', 'speed_limit_mbps': '250'},
            {'status': 'active', 'device_limit': -2},
            {'status': 'active', 'reset_day': 0},
            {'status': 'active', 'reset_day': 32},
            {'status': 'active', 'expires_at': 'not-an-iso-date'},
            {'status': 'active', 'expires_at': '2027-13-45T00:00:00Z'},
            {'status': 'active', 'quota_mode': 'bad mode; rm -rf'},
        ]
        for bad in bad_quotas:
            with self.subTest(bad=bad):
                with self.assertRaises(SetupError) as ctx:
                    ep.parse_client_egress_bundle(_sample_bundle(quota=bad))
                self.assertEqual(ctx.exception.code, 'UNTRUSTED')

    def test_invalid_locale_omitted(self):
        parsed = ep.parse_client_egress_bundle(_sample_bundle(locale='bad locale;!!'))
        self.assertNotIn('locale', parsed['egresses'][0])

    def test_format_quota_summary(self):
        self.assertEqual(ep.format_quota_summary(None), '')
        self.assertEqual(ep.format_quota_summary({}), '')
        self.assertEqual(
            ep.format_quota_summary({
                'status': 'active',
                'used_bytes': 120_000_000_000,
                'quota_bytes': 500_000_000_000,
                'reset_day': 15,
            }),
            '已用 120.0 GB / 500.0 GB · 每月 15 日重置',
        )
        exceeded = ep.format_quota_summary({
            'status': 'quota_exceeded',
            'used_bytes': 500_000_000_000,
            'quota_bytes': 500_000_000_000,
            'reset_day': 15,
        })
        self.assertIn('流量已用满', exceeded)
        self.assertIn('500.0 GB', exceeded)
        self.assertIn('每月 15 日重置', exceeded)
        expired = ep.format_quota_summary({
            'status': 'expired',
            'used_bytes': 2_000_000_000_000,
            'expires_at': '2026-12-01T00:00:00Z',
        })
        self.assertIn('已到期', expired)
        self.assertIn('2.00 TB', expired)
        self.assertIn('2026-12-01', expired)


class HotSwitchManagedCoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.runtime = self.root / 'runtime'
        self.runtime.mkdir(mode=0o700)
        self.fake_bin = self.root / 'mihomo'
        self.fake_bin.write_text('#!/bin/sh\n', encoding='utf-8')
        os.chmod(self.fake_bin, 0o700)
        self.cfg = self.runtime / 'mihomo.yaml'
        self.old_yaml = '# old config\nmixed-port: 17896\n'
        self.new_yaml = '# new config\nmixed-port: 17896\n'
        ec._atomic_write_text(self.cfg, self.old_yaml, mode=0o600)
        ec._atomic_write_text(self.runtime / 'core.secret', 'secret123\n', mode=0o600)
        ec._atomic_write_text(
            self.runtime / 'core_pid.json',
            json.dumps({'pid': 4242, 'binary': str(self.fake_bin), 'profile_sha256': ec._sha256_text(self.old_yaml)}),
            mode=0o600,
        )
        self.manifest = {
            'client': core.MANAGED_CORE_ID,
            'runtime_dir': str(self.runtime),
            'profile_file': str(self.cfg),
            'profile_sha256': ec._sha256_text(self.old_yaml),
            'binary': str(self.fake_bin),
            'mode': 'isolated-browser',
            'mixed_port': 17896,
            'browser_port': 17897,
            'ctrl_port': 19097,
        }

    def test_preflight_pass_swaps_atomically_and_reloads(self):
        reloaded = []
        with patch.object(core, 'validate_mihomo_config', return_value=(True, 'ok')) as validate:
            res = core.hot_switch_managed_core(
                self.root,
                self.manifest,
                self.new_yaml,
                expected_ipv4='198.51.100.10',
                binary=self.fake_bin,
                reload_fn=lambda payload: (reloaded.append(payload) or (True, 204, '')),
                health_fn=lambda: {'running': True, 'browser_port_open': True},
                ip_verifier=lambda p, v4, v6: {'status': 'verified', 'observed_ipv4': v4},
            )
        self.assertTrue(res['ok'])
        self.assertEqual(res['status'], 'reloaded')
        self.assertEqual(validate.call_count, 1)
        self.assertEqual(reloaded, [self.new_yaml])
        self.assertEqual(self.cfg.read_text(encoding='utf-8'), self.new_yaml)
        self.assertEqual((self.runtime / 'mihomo.yaml.bak').read_text(encoding='utf-8'), self.old_yaml)
        pid_meta = json.loads((self.runtime / 'core_pid.json').read_text(encoding='utf-8'))
        self.assertEqual(pid_meta['profile_sha256'], ec._sha256_text(self.new_yaml))

    def test_preflight_fail_preserves_original_config(self):
        with patch.object(core, 'validate_mihomo_config', return_value=(False, 'bad yaml')):
            res = core.hot_switch_managed_core(
                self.root,
                self.manifest,
                'broken: [',
                binary=self.fake_bin,
                reload_fn=lambda _p: self.fail('must not reload on preflight failure'),
            )
        self.assertFalse(res['ok'])
        self.assertEqual(res['status'], 'preflight_failed')
        self.assertEqual(self.cfg.read_text(encoding='utf-8'), self.old_yaml)
        self.assertFalse((self.runtime / 'mihomo.yaml.bak').exists())
        self.assertEqual(list(self.runtime.glob('.mihomo-cand-*')), [])

    def test_reload_fail_rolls_back_config(self):
        calls = []

        def fake_reload(payload):
            calls.append(payload)
            return (len(calls) > 1, 500 if len(calls) == 1 else 204, 'controller error')

        with patch.object(core, 'validate_mihomo_config', return_value=(True, 'ok')):
            res = core.hot_switch_managed_core(
                self.root,
                self.manifest,
                self.new_yaml,
                binary=self.fake_bin,
                reload_fn=fake_reload,
                health_fn=lambda: {'running': True, 'browser_port_open': True},
            )
        self.assertFalse(res['ok'])
        self.assertEqual(res['status'], 'reload_failed')
        self.assertTrue(res['rolled_back'])
        self.assertEqual(self.cfg.read_text(encoding='utf-8'), self.old_yaml)
        self.assertEqual(calls, [self.new_yaml, self.old_yaml])

    def test_exit_ip_mismatch_rolls_back(self):
        with patch.object(core, 'validate_mihomo_config', return_value=(True, 'ok')):
            res = core.hot_switch_managed_core(
                self.root,
                self.manifest,
                self.new_yaml,
                expected_ipv4='198.51.100.10',
                binary=self.fake_bin,
                reload_fn=lambda _p: (True, 204, ''),
                health_fn=lambda: {'running': True, 'browser_port_open': True},
                ip_verifier=lambda _p, _v4, _v6: {'status': 'ip_mismatch', 'detail': 'IP 不一致'},
            )
        self.assertFalse(res['ok'])
        self.assertEqual(res['status'], 'reload_failed')
        self.assertEqual(self.cfg.read_text(encoding='utf-8'), self.old_yaml)

    def test_restart_fallback_when_controller_unreachable(self):
        states = iter([
            {'running': False, 'browser_port_open': False},
            {'running': True, 'browser_port_open': True},
        ])
        with patch.object(core, 'validate_mihomo_config', return_value=(True, 'ok')), \
             patch.object(core, 'start_managed_core', return_value={'ok': True, 'status': 'started', 'pid': 9999}) as starter:
            res = core.hot_switch_managed_core(
                self.root,
                self.manifest,
                self.new_yaml,
                binary=self.fake_bin,
                health_fn=lambda: next(states),
                popen=lambda *a, **kw: SimpleNamespace(pid=9999),
            )
        self.assertTrue(res['ok'])
        self.assertEqual(res['status'], 'restarted')
        self.assertEqual(starter.call_count, 1)
        self.assertEqual(self.cfg.read_text(encoding='utf-8'), self.new_yaml)


class MaybeHotSwitchEgressTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.line_id = 'acme'
        self.device_key = f'ar-line-{self.line_id}-' + 'a1b2c3d4' * 4
        self.state_dir = es.egress_state_dir(self.line_id, home=self.home, env={}, os_name='posix')
        self.runtime = self.state_dir / 'runtime'
        self.runtime.mkdir(parents=True, mode=0o700)
        self.secret_file = self.home / '.local/share/aurelis-harness' / self.line_id / 'device.key'
        self.secret_file.parent.mkdir(parents=True, mode=0o700)
        self.secret_file.write_text(self.device_key + '\n', encoding='utf-8')
        os.chmod(self.secret_file, 0o600)
        self.state = {
            'line_id': self.line_id,
            'profile_version': 'v1',
            'routing_revision': ep.ROUTING_REVISION,
            'client': core.MANAGED_CORE_ID,
            'mode': 'isolated-browser',
            'chained': False,
            'mixed_port': 17896,
            'browser_port': 17897,
            'default_egress_id': 'la-01',
            'expected_ipv4': '8.8.8.8',
            'expected_ipv6': None,
            'relay_bypass_hosts': ['aurelisapi.com'],
            'shortcuts': ['/home/user/Desktop/browser.desktop'],
            'client_manifest': {
                'client': core.MANAGED_CORE_ID,
                'runtime_dir': str(self.runtime),
                'profile_file': str(self.runtime / 'mihomo.yaml'),
                'profile_sha256': 'oldsha',
                'binary': str(self.home / 'mihomo'),
                'mode': 'isolated-browser',
                'mixed_port': 17896,
                'browser_port': 17897,
                'ctrl_port': 19097,
            },
        }
        self._save_state(self.state)

    def _save_state(self, doc: dict):
        ec._atomic_write_text(
            self.state_dir / 'egress_state.json',
            json.dumps(doc, indent=2, ensure_ascii=False) + '\n',
            mode=0o600,
        )

    def test_unchanged_version_does_not_reload(self):
        bundle = _sample_bundle(
            version='v1',
            quota={'status': 'active', 'used_bytes': 10_000_000_000, 'quota_bytes': 500_000_000_000, 'reset_day': 15},
            timezone='America/Los_Angeles',
            locale='en-US',
        )
        with patch.object(core, 'hot_switch_managed_core') as hs:
            res = es.maybe_hot_switch_egress(
                self.line_id,
                home=self.home,
                env={},
                os_name='posix',
                fetch=lambda _path, _key: bundle,
            )
        self.assertTrue(res['ok'])
        self.assertFalse(res['switched'])
        self.assertEqual(res['status'], 'up_to_date')
        hs.assert_not_called()
        saved = es.load_egress_state(self.line_id, home=self.home, env={}, os_name='posix')
        self.assertEqual(saved['quota']['used_bytes'], 10_000_000_000)
        self.assertEqual(saved['egress_timezone'], 'America/Los_Angeles')
        self.assertEqual(saved['egress_locale'], 'en-US')

    def test_changed_version_swaps_and_preserves_shortcuts(self):
        bundle = _sample_bundle(
            version='v2',
            ipv4='1.1.1.1',
            quota={'status': 'active', 'used_bytes': 20_000_000_000, 'quota_bytes': 500_000_000_000, 'reset_day': 15},
            timezone='Asia/Tokyo',
            locale='ja_jp',
            subscription_url='https://aurelisapi.com/connect/acme/sub/tok123',
        )
        new_manifest = dict(self.state['client_manifest'], profile_sha256='newsha')
        with patch.object(core, 'hot_switch_managed_core', return_value={
            'ok': True, 'status': 'reloaded', 'manifest': new_manifest,
        }) as hs:
            res = es.maybe_hot_switch_egress(
                self.line_id,
                home=self.home,
                env={},
                os_name='posix',
                fetch=lambda _path, _key: bundle,
            )
        self.assertTrue(res['ok'])
        self.assertTrue(res['switched'])
        self.assertEqual(hs.call_count, 1)
        saved = es.load_egress_state(self.line_id, home=self.home, env={}, os_name='posix')
        self.assertEqual(saved['profile_version'], 'v2')
        self.assertEqual(saved['expected_ipv4'], '1.1.1.1')
        self.assertEqual(saved['shortcuts'], ['/home/user/Desktop/browser.desktop'])
        self.assertEqual(saved['egress_timezone'], 'Asia/Tokyo')
        self.assertEqual(saved['exit_timezone'], 'Asia/Tokyo')
        self.assertEqual(saved['egress_locale'], 'ja-JP')
        self.assertEqual(saved['quota']['used_bytes'], 20_000_000_000)
        self.assertEqual(
            es.load_subscription_url(self.line_id, home=self.home, env={}, os_name='posix'),
            'https://aurelisapi.com/connect/acme/sub/tok123',
        )
        self.assertNotIn(self.device_key, json.dumps(res))
        self.assertNotIn(self.device_key, json.dumps(saved))

    def test_network_error_keeps_config_and_redacts_key(self):
        def boom(_path, key):
            raise RuntimeError(f'connect failed with {key}')

        res = es.maybe_hot_switch_egress(
            self.line_id,
            home=self.home,
            env={},
            os_name='posix',
            fetch=boom,
        )
        self.assertFalse(res['ok'])
        self.assertFalse(res['switched'])
        self.assertEqual(res['status'], 'fetch_failed')
        self.assertNotIn(self.device_key, res.get('detail', ''))
        self.assertIn('***', res.get('detail', ''))
        saved = es.load_egress_state(self.line_id, home=self.home, env={}, os_name='posix')
        self.assertEqual(saved['profile_version'], 'v1')

    def test_external_client_and_chained_skipped(self):
        ext = dict(self.state, client=ec.CLASH_VERGE_ID)
        self._save_state(ext)
        res = es.maybe_hot_switch_egress(self.line_id, home=self.home, env={}, os_name='posix', fetch=lambda *a: self.fail('should not fetch'))
        self.assertEqual(res['status'], 'external_client')

        chained = dict(self.state, chained=True)
        self._save_state(chained)
        res = es.maybe_hot_switch_egress(self.line_id, home=self.home, env={}, os_name='posix', fetch=lambda *a: self.fail('should not fetch'))
        self.assertEqual(res['status'], 'chained_skipped')

    def test_ensure_and_open_browser_integration_and_cli_helper(self):
        # ensure_egress_running invokes maybe_hot_switch_egress when force_check=True
        with patch.object(core, 'start_managed_core', return_value={'ok': True, 'status': 'already_running'}), \
             patch.object(es, 'maybe_hot_switch_egress', return_value={'ok': True, 'switched': True, 'status': 'reloaded'}) as mhs:
            out = es.ensure_egress_running(self.line_id, home=self.home, env={}, os_name='posix', force_check=True)
        self.assertTrue(out['ok'])
        self.assertTrue(out.get('hot_switched'))
        self.assertEqual(mhs.call_count, 1)

        # open_egress_browser is non-fatal on refresh error and passes optional timezone/locale safely
        fake_browser = self.home / 'chrome'
        fake_browser.write_text('#!/bin/sh\n', encoding='utf-8')
        os.chmod(fake_browser, 0o700)
        st = dict(
            self.state,
            egress_timezone='America/Los_Angeles',
            egress_locale='en-US',
            browser={'id': 'chrome', 'family': 'chromium', 'label': 'Chrome', 'executable': str(fake_browser)},
        )
        self._save_state(st)
        seen_launch = {}

        def fake_launch(browser, profile_dir, port, bypass, *, start_url=None, timezone=None, popen=None):
            seen_launch['timezone'] = timezone
            return [str(browser.executable)]

        with patch.object(es, 'maybe_hot_switch_egress', side_effect=RuntimeError('offline')), \
             patch.object(core, 'start_managed_core', return_value={'ok': True, 'status': 'already_running'}), \
             patch.object(es.eb, 'prepare_isolated_browser', return_value=self.state_dir / 'browser-profile'), \
             patch.object(es.eb, 'launch_isolated_browser', side_effect=fake_launch):
            out = es.open_egress_browser(
                self.line_id,
                home=self.home,
                env={},
                os_name='posix',
                port_ready_check=lambda _p: True,
            )
        self.assertTrue(out['ok'])
        self.assertEqual(seen_launch['timezone'], 'America/Los_Angeles')

        # handle_egress_tz_helper_cli delegates cleanly to egress_tz_helper.main
        fake_mod = ModuleType('egress_tz_helper')
        fake_mod.main = lambda args: 7 if args == ['--probe'] else 1
        with patch.dict(sys.modules, {'egress_tz_helper': fake_mod}):
            self.assertEqual(es.handle_egress_tz_helper_cli(['--probe']), 7)

    def test_open_browser_auto_start_false_skips_hot_switch_and_core_start(self):
        fake_browser = self.home / 'chrome'
        fake_browser.write_text('#!/bin/sh\n', encoding='utf-8')
        os.chmod(fake_browser, 0o700)
        st = dict(
            self.state,
            browser={'id': 'chrome', 'family': 'chromium', 'label': 'Chrome', 'executable': str(fake_browser)},
        )
        self._save_state(st)
        with patch.object(es, 'maybe_hot_switch_egress') as mhs, \
             patch.object(core, 'start_managed_core') as start_core, \
             patch.object(es.eb, 'prepare_isolated_browser', return_value=self.state_dir / 'browser-profile'), \
             patch.object(es.eb, 'launch_isolated_browser', return_value=[str(fake_browser)]) as launch_mock:
            out = es.open_egress_browser(
                self.line_id,
                home=self.home,
                env={},
                os_name='posix',
                auto_start_proxy=False,
                port_ready_check=lambda _p: True,
            )
        self.assertTrue(out['ok'])
        mhs.assert_not_called()
        start_core.assert_not_called()
        launch_mock.assert_called_once()

    def test_auth_denied_distinguished_and_propagated_to_open_browser(self):
        def denied_fetch(_path, _key):
            raise SetupError('AUTH_DENIED', http_status=403)

        res = es.maybe_hot_switch_egress(
            self.line_id,
            home=self.home,
            env={},
            os_name='posix',
            fetch=denied_fetch,
        )
        self.assertFalse(res['ok'])
        self.assertFalse(res['switched'])
        self.assertEqual(res['status'], 'auth_denied')
        self.assertTrue(res.get('auth_denied'))

        # open_egress_browser must surface auth_denied instead of silently continuing
        fake_browser = self.home / 'chrome'
        fake_browser.write_text('#!/bin/sh\n', encoding='utf-8')
        os.chmod(fake_browser, 0o700)
        st = dict(
            self.state,
            browser={'id': 'chrome', 'family': 'chromium', 'label': 'Chrome', 'executable': str(fake_browser)},
        )
        self._save_state(st)
        with patch.object(es.eb, 'launch_isolated_browser') as launch_mock:
            out = es.open_egress_browser(
                self.line_id,
                home=self.home,
                env={},
                os_name='posix',
                fetch=denied_fetch,
                port_ready_check=lambda _p: True,
            )
        self.assertFalse(out['ok'])
        self.assertEqual(out['status'], 'auth_denied')
        self.assertTrue(out.get('auth_denied'))
        launch_mock.assert_not_called()

    def test_line_lock_reentrant_and_rereads_state_before_persist(self):
        # Reentrant acquisition in the same thread must not deadlock
        with es._line_lock(self.state_dir):
            with es._line_lock(self.state_dir):
                self.assertTrue((self.state_dir / '.egress.lock').is_file())

        # Concurrent field update during fetch must be preserved under lock re-read
        def concurrent_fetch(_path, _key):
            cur = es.load_egress_state(self.line_id, home=self.home, env={}, os_name='posix')
            cur['concurrent_marker'] = 'keep-me'
            self._save_state(cur)
            return _sample_bundle(
                version='v1',
                quota={'status': 'active', 'used_bytes': 123_000_000_000, 'quota_bytes': 500_000_000_000},
                timezone='America/Los_Angeles',
                locale='en-US',
            )

        res = es.maybe_hot_switch_egress(
            self.line_id,
            home=self.home,
            env={},
            os_name='posix',
            fetch=concurrent_fetch,
        )
        self.assertTrue(res['ok'])
        saved = es.load_egress_state(self.line_id, home=self.home, env={}, os_name='posix')
        self.assertEqual(saved.get('concurrent_marker'), 'keep-me')
        self.assertEqual(saved['quota']['used_bytes'], 123_000_000_000)

    def test_rollback_reload_preserves_uplink_binding_when_reload_fn_none(self):
        old_bound = '# bound old config\n'
        put_calls = []

        def fake_put(_port, _secret, _path, body):
            put_calls.append(body)
            return (False, 500, 'fail') if len(put_calls) == 1 else (True, 204, '')

        fake_bin = self.home / 'mihomo'
        fake_bin.write_text('#!/bin/sh\n', encoding='utf-8')
        os.chmod(fake_bin, 0o700)
        cfg = self.runtime / 'mihomo.yaml'
        ec._atomic_write_text(cfg, '# old unbound\n', mode=0o600)
        manifest = dict(self.state['client_manifest'], binary=str(fake_bin), mode='isolated-browser')

        with patch.object(core, 'validate_mihomo_config', return_value=(True, 'ok')), \
             patch.object(core, 'query_core_health', return_value={'running': True, 'browser_port_open': True}), \
             patch.object(core, '_bound_profile', side_effect=lambda text, os_name=None: old_bound if 'old' in text else '# bound new\n'), \
             patch.object(core, '_controller_put', side_effect=fake_put):
            res = core.hot_switch_managed_core(
                self.state_dir,
                manifest,
                '# new unbound\n',
                binary=fake_bin,
                os_name='posix',
            )
        self.assertFalse(res['ok'])
        self.assertTrue(res['rolled_back'])
        self.assertEqual(len(put_calls), 2)
        self.assertEqual(put_calls[1], {'payload': old_bound})


if __name__ == '__main__':
    unittest.main()
