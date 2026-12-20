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
        with patch.dict(os.environ, {'HANDOFF_MANAGED':'1', 'HANDOFF_IMAGE_MCP': json.dumps(cfg)}):
            for provider in (None, 'openai', 'aurelis'):
                params = dict(modelProvider=provider, config={'other':True})
                session.image_tool(params)
                self.assertEqual(params['config'].get('mcp_servers.aurelis_image'), cfg if provider == 'aurelis' else None)
                self.assertTrue(params['config']['other'])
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
            _, listing, denied = map(json.loads, result.stdout.splitlines())
            self.assertEqual(listing['result']['tools'][0]['name'], 'generate_image')
            self.assertIn('AUTH_REQUIRED', denied['result']['content'][0]['text'])

    @unittest.skipUnless(os.name == 'posix', 'Linux')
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
