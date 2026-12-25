import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import build
import build_linux
import build_windows
import engine
import image_integration as integration
import linux_setup
from client_config import tomllib

IMAGE = {'id': 'gpt-image-2', 'supported_endpoint_types': ['image-generation']}
CHAT = {'id': 'gpt-6.3-astra', 'supported_endpoint_types': ['openai', 'openai-response']}


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='图片 测试 '))).resolve()
        self.archive = self.root / 'tenant/setup.pyz'
        self.archive.parent.mkdir()

    def test_unified_registration_does_not_replace_foreign_server(self):
        raw = b'[mcp_servers.aurelis_image]\ncommand = "other"\n'
        for existing in (False, True):
            self.assertEqual(integration.configure(raw, self.archive, self.root, None, [IMAGE], managed=existing), raw)
        raw = integration.configure(b'', self.archive, self.root, None, [IMAGE], managed=False)
        cfg = tomllib.loads(raw.decode())['mcp_servers']['aurelis_image']
        self.assertIn('--installed', cfg['args'])
        self.assertNotIn(engine.UNIFIED_KEY_ENV, raw.decode())
        self.assertNotIn('--line', cfg['args'])
        self.assertEqual(integration.configure(b'', self.archive, self.root, None, [IMAGE, IMAGE], managed=False), b'')
        self.assertEqual(engine._device_models([IMAGE, CHAT], None), [CHAT['id']])

    def test_managed_image_discovery_upgrade_and_revocation(self):
        raw = b'model = "gpt-6.3-astra"\n'
        def update(value, rows):
            return integration.configure(value, self.archive, self.root, 'tenant', rows, managed=True)
        legacy = raw + integration.render(integration.settings(self.archive, self.root, 'tenant')).encode()
        for before in (raw, legacy):
            upgraded = update(before, [IMAGE])
            msg = tomllib.loads(upgraded.decode())['developer_instructions']
            self.assertIn('aurelis_image', msg)
            self.assertIn('generate_image', msg)
            self.assertIn('SVG', msg)
            self.assertEqual(update(upgraded, [IMAGE]), upgraded)
            self.assertEqual(update(upgraded, []), raw)
        owned = b'developer_instructions = "leave this intact"\n' + raw
        self.assertEqual(update(update(owned, [IMAGE]), []), owned)
        self.assertEqual(update(raw, []), raw)

    def test_refresh_only_owned_discovery_after_svg_rejection(self):
        base = b'\xef\xbb\xbfmodel = "gpt-6.3-astra"\n'
        block = integration.render(integration.settings(self.archive, self.root, 'tenant')).encode()
        def update(raw, rows):
            return integration.configure(raw, self.archive, self.root, 'tenant', rows, managed=True)
        legacy = base[:3] + integration.LEGACY_GUIDE_BLOCK + base[3:] + block
        refreshed = update(legacy, [IMAGE])
        self.assertEqual(refreshed, update(base, [IMAGE]))
        self.assertIn('不要svg我就要图', tomllib.loads(refreshed.decode('utf-8-sig'))['developer_instructions'])
        self.assertEqual(update(refreshed, [IMAGE]), refreshed)
        for raw in (legacy, refreshed):
            self.assertEqual(update(raw, []), base)
        for sep in (b'\n', b'\r\n'):
            def commented(data):
                return data[:3] + b'# keep this header' + sep + data[3:].replace(b'\n', sep)
            self.assertEqual(update(commented(legacy), [IMAGE]), commented(refreshed))
            self.assertEqual(update(commented(legacy), []), commented(base))
            self.assertIsNotNone(integration.managed_override(
                commented(legacy), self.archive, self.root, engine.variable('tenant'), self.root / 'reader.exe'))
        custom = legacy.replace(b'For a request', b'Custom request')
        self.assertEqual(update(custom, [IMAGE]), custom)
        self.assertEqual(update(custom, []), custom[:-len(block)])

    def test_direct_image_tool_upgrades_only_the_managed_217_server(self):
        cfg = integration.settings(self.archive, self.root, 'tenant')
        old = {k: v for k, v in cfg.items() if k != 'omit_tools_from'}
        legacy = integration.render(old).encode()
        def update(raw, rows, managed=True):
            return integration.configure(raw, self.archive, self.root, 'tenant', rows, managed=managed)
        new = update(legacy, [IMAGE])
        v2 = integration._guide_block(2, integration._V2_GUIDE) + legacy
        self.assertEqual(update(v2, [IMAGE]), new)
        self.assertEqual(update(v2, []), b'')
        self.assertEqual(update(v2.replace(b'\n', b'\r\n'), [IMAGE]), new.replace(b'\n', b'\r\n'))
        parsed = tomllib.loads(new.decode())
        self.assertEqual(parsed['mcp_servers']['aurelis_image']['omit_tools_from'], ['deferred'])
        self.assertNotIn('features', parsed)
        self.assertIn('directly', parsed['developer_instructions'])
        self.assertNotIn('First discover', parsed['developer_instructions'])
        self.assertEqual(update(new, [IMAGE]), new)
        self.assertEqual(update(new, []), b'')
        self.assertEqual(update(legacy, [IMAGE], managed=False), legacy)
        custom = legacy + b'omit_tools_from = ["direct"]\n'
        self.assertEqual(update(custom, [IMAGE]), custom)
        self.assertEqual(update(custom, []), custom)
        reader = integration.managed_override(legacy, self.archive, self.root, engine.variable('tenant'),
                                              self.root / 'reader.exe')
        self.assertEqual(reader['omit_tools_from'], ['deferred'])

    def test_windows_switch_reads_the_original_credential_only(self):
        raw = integration.configure(b'', self.archive, self.root, 'tenant', [IMAGE], managed=False)
        def override(data, line):
            return integration.managed_override(data, self.archive, self.root, engine.variable(line), self.root / 'reader.exe')
        cfg = override(raw, 'tenant')
        self.assertNotIn('env_vars', cfg)
        self.assertEqual(cfg['args'][-2:], ['--reader', str(self.root / 'reader.exe')])
        self.assertIsNone(override(raw, 'other'))
        self.assertIsNone(override(raw.replace(b'--line', b'--other'), 'tenant'))

    def test_subscription_does_not_receive_aurelis_tool(self):
        import importlib.util
        module = Path(__file__).resolve().parents[1] / 'codex_handoff/adapter.py'
        spec = importlib.util.spec_from_file_location('image_test_adapter', module)
        adapter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(adapter)
        session = adapter.Adapter(None, ['gpt-6.3-astra'], 'openai')
        cfg = integration.settings(self.archive, self.root, 'tenant', reader=self.root/'reader.exe')
        with patch.dict(os.environ, {'HANDOFF_MANAGED':'1', 'HANDOFF_IMAGE_MCP': json.dumps(cfg),
                                     'HANDOFF_IMAGE_GUIDE': 'discover generate_image'}):
            for provider in (None, 'openai', 'aurelis'):
                params = dict(modelProvider=provider, config={'other':True}, developerInstructions='existing')
                session.image_tool(params)
                self.assertEqual(params['config'].get('mcp_servers.aurelis_image'), cfg if provider == 'aurelis' else None)
                self.assertTrue(params['config']['other'])
                expected = 'existing\n\ndiscover generate_image' if provider == 'aurelis' else 'existing'
                self.assertEqual(params['developerInstructions'], expected)
            with self.assertRaises(adapter.Refused):
                session.image_tool(params)

    def test_packaged_stdio_handshake_both_archives(self):
        for builder in [build_linux.universal_archive, lambda p: build_windows.make_application(p, universal=True)]:
            builder(self.archive)
            cfg = integration.settings(self.archive, self.root, 'tenant')
            packets = [dict(jsonrpc='2.0', id=1, method='initialize', params={'protocolVersion':'2025-06-18'}),
                       dict(jsonrpc='2.0', method='notifications/initialized'),
                       dict(jsonrpc='2.0', id=2, method='tools/list'),
                       dict(jsonrpc='2.0', id=3, method='tools/call', params={'name':'generate_image', 'arguments':{'prompt':'test'}})]
            result = subprocess.run([cfg['command'], *cfg['args']], input=''.join(json.dumps(p)+'\n' for p in packets),
                                    capture_output=True, env={k:v for k,v in os.environ.items() if not k.startswith('AURELIS_')},
                                    timeout=12, check=True, text=True)
            handshake, listing, denied = map(json.loads, result.stdout.splitlines())
            description = listing['result']['tools'][0]['description']
            self.assertIn('mcp__aurelis_image', description.split())
            self.assertIn('tool_search query "generate_image"', handshake['result']['instructions'])
            self.assertFalse(listing['result']['tools'][0]['annotations']['readOnlyHint'])
            self.assertIn('不要svg我就要图', listing['result']['tools'][0]['description'])
            self.assertEqual(listing['result']['tools'][0]['name'], 'generate_image')
            self.assertIn('AUTH_REQUIRED', denied['result']['content'][0]['text'])

    @unittest.skipUnless(sys.platform == 'linux', 'Linux')
    def test_linux_device_real_config_refresh_revoke(self):
        self.archive.write_bytes(b'PK-fixture')
        self.enterContext(patch.dict(os.environ, {'HOME':str(self.root)}, clear=True))
        self.enterContext(patch('sys.argv', [str(self.archive)]))
        self.enterContext(patch('linux_setup.desktop', return_value=self.root / 'Desktop'))
        self.enterContext(patch('linux_setup.detect', return_value={'chatgpt':'/bin/true'}))
        key = 'ar-line-tenant-' + 'd'*32
        rows = [CHAT, IMAGE]
        def fetch(path, credential=None):
            if path == '/subscription-catalogs/tenant.json':
                base = 'https://aurelisapi.com/connect/tenant/v1'
                return dict(id='tenant', base_url=base, device_base_url=base, access=True,
                            setup={'linux':True,'windows':True}, models=rows)
            self.assertEqual(credential, key)
            return {'data': rows, 'has_more':False}
        self.enterContext(patch('linux_setup.prepare', side_effect=lambda *a, **kw: engine.prepare(*a, fetch=fetch, **kw)))
        for authorized in (True,True,False):
            if not authorized:
                rows.pop()
            app = linux_setup.LinuxFleet(self.root, 'tenant', 'tenant')
            app.setup(build.merge_source(), key)
            text = (app.codex / 'config.toml').read_text()
            self.assertEqual(text.count(integration.HEADER), int(authorized))
            self.assertNotIn(key, text)
            self.assertFalse((self.root / '.codex/config.toml').exists())
