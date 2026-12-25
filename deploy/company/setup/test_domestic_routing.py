"""Protect direct domestic traffic without weakening the fixed browser fallback."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import egress_profile as ep
import egress_setup as es

BUNDLE = dict(line_id='test', profile_version='one', default_egress_id='fixed',
              relay_bypass_hosts=['aurelisapi.com','tencent.com'],
              egresses=[dict(id='fixed', ipv4='8.8.8.8',
                             proxy=dict(type='http',server='8.8.8.8',port=8080))])


class DomesticRoutes(TestCase):
    def test_tun_recovers_domain_for_secure_traffic_without_changing_destination(self):
        sniffer = (
            'sniffer:\n'
            '  enable: true\n'
            '  force-dns-mapping: false\n'
            '  parse-pure-ip: true\n'
            '  override-destination: false\n'
            '  sniff:\n'
            '    TLS:\n'
            '      ports: [443]\n'
            '    QUIC:\n'
            '      ports: [443]\n'
        )
        with patch.object(ep, 'choose_ports', return_value=(28997, 28897)):
            ordinary = ep.render_mihomo_profile(BUNDLE)
            tun = ep.render_mihomo_profile(BUNDLE, enable_tun=True)
        self.assertNotIn('sniffer:', ordinary)
        self.assertEqual(tun.count(sniffer), 1)
        self.assertEqual(
            tun.replace(sniffer, '').replace('tun:\n  enable: true', 'tun:\n  enable: false'),
            ordinary,
        )

    def test_both_listeners_and_front_proxy(self):
        for chain in (None, 'http://127.0.0.1:7999'):
            with self.subTest(chain=chain):
                data = ep.render_mihomo_profile(BUNDLE, chain_proxy=chain)
                self.assertNotIn('    proxy: ', data)
                pinned = data.index('IN-NAME,aurelis-browser-in,' + ep.FIXED_GROUP)
                self.assertLess(pinned, data.index('MATCH,' + ep.OVERSEAS_GROUP))
                for resource in ('fe-static.ima.myqcloud.com',
                                 'docs-ai-user-history-1251316161.cos.ap-guangzhou.myqcloud.com'):
                    self.assertIn(resource, ep.WORKBUDDY_DIRECT_DOMAINS)
                for domain in ('cn', 'deepseek.com', 'dashscope.aliyuncs.com', *ep.WORKBUDDY_DIRECT_DOMAINS):
                    rule = 'DOMAIN-SUFFIX,' + domain + ',DIRECT'
                    self.assertEqual(data.count(rule), 1)
                    self.assertLess(data.index(rule), pinned)
                for domain in ('myqcloud.com','codebuddy.ai','aliyuncs.com','volces.com'):
                    self.assertNotIn('DOMAIN-SUFFIX,' + domain + ',DIRECT', data)
                for domain in ('openai.com','claude.ai','googleapis.com'):
                    self.assertLess(data.index('DOMAIN-SUFFIX,' + domain + ',' + ep.FIXED_GROUP), pinned)

    def test_legacy_bundle_without_exceptions_and_repeated_subdomains(self):
        legacy = {k: v for k, v in BUNDLE.items() if k != 'relay_bypass_hosts'}
        bundle = es.fetch_client_egress('test', 'synthetic', fetch=lambda *_: legacy)
        self.assertEqual(bundle['relay_bypass_hosts'], ['aurelisapi.com'])
        bundle['relay_bypass_hosts'] += ['WorkBuddy.cn', 'workbuddy.cn', 'cdn.workbuddy.cn']
        data = ep.render_mihomo_profile(bundle)
        for host in ('workbuddy.cn', 'cdn.workbuddy.cn', 'cn'):
            rule = f'DOMAIN-SUFFIX,{host},DIRECT'
            self.assertEqual(data.count(rule), 1)
            self.assertLess(data.index(rule), data.index('IN-NAME,aurelis-browser-in,'))
        self.assertIn('DOMAIN-SUFFIX,openai.com,' + ep.FIXED_GROUP, data)

    def test_macos_shortcut_needs_intact_bundle(self):
        import macos_support
        with TemporaryDirectory() as td, patch.object(es.sys, 'platform', 'darwin'):
            app = Path(td) / 'Browser.APP'
            macos_support.write_app_bundle_launcher(
                app, title='Browser', bundle_id='com.aurelisapi.browser.test',
                exec_argv=['/usr/bin/true'])
            self.assertTrue(es._browser_shortcut_exists(app, 'posix'))
            info = app / 'Contents/Info.plist'
            info.rename(app / 'old.plist')
            self.assertFalse(es._browser_shortcut_exists(app, 'posix'))
            info.symlink_to(app / 'old.plist')
            with self.assertRaises(es.SetupError):
                es._browser_shortcut_exists(app, 'posix')

    def test_old_auto_profile_refreshes_once_and_manual_mode_survives(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            binary = root / 'binary'
            binary.touch()
            state = dict(client=es.core.MANAGED_CORE_ID, mode='isolated-browser', browser='chrome',
                         profile_version='one', relay_bypass_hosts=BUNDLE['relay_bypass_hosts'],
                         shortcuts=[str(binary)], client_manifest={'binary':str(binary)})
            updated = dict(state, routing_revision=ep.ROUTING_REVISION)
            with patch('engine.is_device_key', return_value=True), \
                 patch.object(es, 'fetch_client_egress', return_value=BUNDLE), \
                 patch.object(es, 'load_egress_state', return_value=state), \
                 patch.object(es, 'egress_status', return_value={'running':True}), \
                 patch.object(es, 'ensure_egress_running', return_value={'ok':True}) as ensure, \
                 patch.object(es, 'check_egress', return_value={'status':'verified'}), \
                 patch.object(es, 'setup_egress', return_value={'state':updated,'launched_client':True}) as setup:
                def run():
                    es.ensure_mixed_egress('test','test','synthetic',home=root,archive_path=binary,os_name='posix')
                run()
                setup.assert_called_once()
                state.update(updated)
                run()
                ensure.assert_called_once()
                setup.assert_called_once()
                app = root / 'Browser.app'
                launcher = app / 'Contents/MacOS/launcher'
                import macos_support
                macos_support.write_app_bundle_launcher(
                    app, title='Browser', bundle_id='com.aurelisapi.browser.test',
                    exec_argv=['/usr/bin/true'])
                state['shortcuts'] = [str(app)]
                with patch.object(es.sys, 'platform', 'darwin'):
                    run()
                    setup.assert_called_once()
                    self.assertEqual(ensure.call_count, 2)
                    launcher.unlink()
                    run()
                    self.assertEqual(setup.call_count, 2)
                state['shortcuts'] = [str(binary)]
                setup.reset_mock()
                state['routing_revision'] = 3
                run()
                setup.assert_called_once()
                state.update(updated)
                setup.reset_mock()
                state.pop('relay_bypass_hosts')
                run()
                setup.assert_called_once()
                state.update(updated)
                state['relay_bypass_hosts'] = ['previous.example']
                setup.reset_mock()
                run()
                setup.assert_called_once()
                setup.reset_mock()
                state['mode'] = 'system-proxy'
                state.pop('routing_revision')
                run()
                setup.assert_not_called()
