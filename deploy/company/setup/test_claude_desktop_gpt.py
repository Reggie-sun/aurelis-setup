"""Dual-OS tests for Claude Desktop & Claude Code CLI GPT full-tool adaptation."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import build
import build_linux
import build_windows
import client_config
import coexist
from engine import UNIFIED_BASE, UNIFIED_KEY_ENV, UNIFIED_LINE, UNIFIED_PROVIDER, specification, variable
import gpt_messages_continue as gmc
import linux_profiles
import linux_setup
from windows_claude import GPTFleet
import windows_desktop as wd

KEY = 'sk-' + 'e' * 48
DEV_KEY = 'ar-line-tenant-' + 'f' * 32
GPT_ROWS = [
    {'id': 'claude-aurelis-astra', 'owned_by': 'advanced_custom', 'object': 'model',
     'supported_endpoint_types': ['anthropic'], 'display_name': 'AURELIS · GPT-6.3 Astra (兼容别名)'},
    {'id': 'claude-aurelis-sonnet-a62', 'owned_by': 'advanced_custom', 'object': 'model',
     'supported_endpoint_types': ['anthropic'], 'display_name': 'AURELIS · GPT-6.2 Astra (兼容别名)'},
    {'id': 'claude-aurelis-sol', 'owned_by': 'advanced_custom', 'object': 'model',
     'supported_endpoint_types': ['anthropic'], 'display_name': 'AURELIS · GPT-6.2 Sol (兼容别名)'},
    {'id': 'claude-aurelis-sonnet-s61', 'owned_by': 'advanced_custom', 'object': 'model',
     'supported_endpoint_types': ['anthropic'], 'display_name': 'AURELIS · GPT-6.1 Sol (兼容别名)'},
    {'id': 'claude-aurelis-sonnet-t61', 'owned_by': 'advanced_custom', 'object': 'model',
     'supported_endpoint_types': ['anthropic'], 'display_name': 'AURELIS · GPT-6.1 Terra (兼容别名)'},
    {'id': 'claude-aurelis-luna', 'owned_by': 'advanced_custom', 'object': 'model',
     'supported_endpoint_types': ['anthropic'], 'display_name': 'AURELIS · GPT-5.6 Luna (兼容别名)'},
    {'id': 'claude-aurelis-sonnet-d4p', 'owned_by': 'advanced_custom', 'object': 'model',
     'supported_endpoint_types': ['anthropic'], 'display_name': 'AURELIS · DeepSeek V4 Pro (兼容别名)'},
    {'id': 'gpt-image-2', 'owned_by': 'openai', 'object': 'model',
     'supported_endpoint_types': ['image-generation']},
]


class ClaudeDesktopGPTConfigTests(unittest.TestCase):
    def test_three_tier_gpt_family_mapping_and_defaults(self):
        ids = [r['id'] for r in GPT_ROWS if 'anthropic' in r['supported_endpoint_types']]
        entries, is_alias = coexist.claude_desktop_models(ids, GPT_ROWS)
        self.assertTrue(is_alias)
        by_name = {e['name']: e for e in entries}
        # Exact ordering preserves GPT-6.3 Astra first
        self.assertEqual([e['name'] for e in entries[:6]], list(coexist._CLAUDE_DESKTOP_GPT_ALIASES))

        # Opus tier -> GPT-6.3 Astra
        self.assertEqual(by_name['claude-aurelis-astra']['anthropicFamilyTier'], 'opus')
        self.assertEqual(by_name['claude-aurelis-astra']['behavesAs'], 'claude-opus-5')
        self.assertEqual(by_name['claude-aurelis-astra']['maxEffort'], 'max')
        self.assertIs(by_name['claude-aurelis-astra'].get('isFamilyDefault'), True)

        # Sonnet tier default -> GPT-6.2 Astra; other sonnet entries do NOT duplicate default
        self.assertEqual(by_name['claude-aurelis-sonnet-a62']['anthropicFamilyTier'], 'sonnet')
        self.assertEqual(by_name['claude-aurelis-sonnet-a62']['behavesAs'], 'claude-sonnet-5')
        self.assertIs(by_name['claude-aurelis-sonnet-a62'].get('isFamilyDefault'), True)
        for other in ('claude-aurelis-sol', 'claude-aurelis-sonnet-s61', 'claude-aurelis-sonnet-t61', 'claude-aurelis-sonnet-d4p'):
            self.assertEqual(by_name[other]['anthropicFamilyTier'], 'sonnet')
            self.assertNotIn('isFamilyDefault', by_name[other])

        # Haiku tier -> GPT-5.6 Luna
        self.assertEqual(by_name['claude-aurelis-luna']['anthropicFamilyTier'], 'haiku')
        self.assertEqual(by_name['claude-aurelis-luna']['behavesAs'], 'claude-haiku-4-5')
        self.assertEqual(by_name['claude-aurelis-luna']['maxEffort'], 'high')
        self.assertIs(by_name['claude-aurelis-luna'].get('isFamilyDefault'), True)

        # Fallback sonnet default when a62 absent -> claude-aurelis-sol
        no_a62 = [m for m in ids if m != 'claude-aurelis-sonnet-a62']
        entries2, _ = coexist.claude_desktop_models(no_a62, GPT_ROWS)
        by_name2 = {e['name']: e for e in entries2}
        self.assertIs(by_name2['claude-aurelis-sol'].get('isFamilyDefault'), True)
        self.assertNotIn('isFamilyDefault', by_name2['claude-aurelis-sonnet-d4p'])

        # Verbose server display_name is compacted so the effort picker stays visible in the composer bar
        verbose_rows = [{
            'id': 'claude-aurelis-astra',
            'display_name': 'AURELIS · GPT-6.3 Astra（Claude Desktop 兼容别名 · 非官方 Claude · ¥3.5/¥17.5）',
        }]
        v_entries, _ = coexist.claude_desktop_models(['claude-aurelis-astra'], verbose_rows)
        self.assertEqual(v_entries[0]['labelOverride'], 'GPT-6.3 Astra (兼容别名 · ¥3.5/¥17.5)')

    def test_config_doc_includes_all_gpt_readiness_flags_and_mcp_servers(self):
        ids = [r['id'] for r in GPT_ROWS if 'anthropic' in r['supported_endpoint_types']]
        entries, is_alias = coexist.claude_desktop_models(ids, GPT_ROWS)
        archive = Path('/opt/aurelis/unified/setup.pyz')
        workspace = Path('/home/tester')

        servers, org_inst = coexist.claude_desktop_mcp_servers(
            archive, workspace, entries, GPT_ROWS, os_name='posix',
        )
        self.assertEqual([s['name'] for s in servers], ['aurelis_image', 'aurelis_web_search'])
        img_srv, ws_srv = servers
        self.assertEqual(img_srv['transport'], 'stdio')
        self.assertIn('--aurelis-image-mcp', img_srv['args'])
        self.assertIn('--installed', img_srv['args'])
        self.assertIn('--claude-desktop', img_srv['args'])
        self.assertEqual(img_srv['toolPolicy'], {'generate_image': 'allow'})
        self.assertEqual(ws_srv['transport'], 'stdio')
        self.assertIn('--aurelis-web-search-mcp', ws_srv['args'])
        self.assertIn('claude-aurelis-luna', ws_srv['args'])
        self.assertIn('--installed', ws_srv['args'])
        self.assertEqual(ws_srv['toolPolicy'], {'web_search': 'allow'})
        self.assertIsNotNone(org_inst)
        self.assertIn('aurelis_image', org_inst)
        self.assertIn('inline preview card', org_inst)
        self.assertIn('instead of emitting a local-path Markdown image or calling present_files', org_inst)
        self.assertIn('aurelis_web_search', org_inst)

        doc = coexist.build_claude_desktop_config_doc(
            Path('/opt/helper.sh'), entries, is_alias,
            mcp_servers=servers, organization_instructions=org_inst,
        )
        self.assertEqual(doc['defaultModelEffort'], 'medium')
        self.assertIs(doc['inferenceGatewayAutoModeServerChecks'], False)
        self.assertIs(doc['skipWebFetchPreflight'], True)
        self.assertIs(doc['toolSearchEnabled'], True)
        self.assertIs(doc['builtinBrowserEnabled'], True)
        self.assertIs(doc['artifactsEnabled'], True)
        self.assertIs(doc['liveArtifactsEnabled'], True)
        self.assertIs(doc['isClaudeCodeForDesktopEnabled'], True)
        self.assertIs(doc['mcpAppLocalFrameEnabled'], True)
        self.assertEqual(doc['inferenceStreamIdleTimeoutSec'], 300)
        self.assertEqual(doc['mcpToolTimeoutSec'], 240)
        self.assertIs(doc['alwaysStartWithDefaultModel'], False)
        self.assertEqual(doc['managedMcpServers'], servers)
        self.assertEqual(doc['organizationInstructions'], org_inst)

    def test_mcp_servers_revocation_and_windows_python_exe(self):
        ids = [r['id'] for r in GPT_ROWS if 'anthropic' in r['supported_endpoint_types']]
        entries, _ = coexist.claude_desktop_models(ids, GPT_ROWS)
        archive = Path('C:/Users/Test/AppData/Local/AURELIS/unified/setup.pyz')
        workspace = Path('C:/Users/Test')

        # Without gpt-image-2, aurelis_image is omitted while aurelis_web_search stays
        no_image_rows = [r for r in GPT_ROWS if r['id'] != 'gpt-image-2']
        servers, org_inst = coexist.claude_desktop_mcp_servers(
            archive, workspace, entries, no_image_rows, line='tenant', os_name='nt',
        )
        self.assertEqual([s['name'] for s in servers], ['aurelis_web_search'])
        self.assertTrue(servers[0]['command'].endswith('python.exe'))
        self.assertIn('--line', servers[0]['args'])
        self.assertIn('tenant', servers[0]['args'])
        self.assertNotIn('aurelis_image', org_inst)

        # Non-GPT alias catalog without gpt-image-2 gets empty managedMcpServers
        d4p_entries, _ = coexist.claude_desktop_models(['claude-aurelis-sonnet-d4p'], no_image_rows)
        servers_none, org_none = coexist.claude_desktop_mcp_servers(
            archive, workspace, d4p_entries, no_image_rows, os_name='posix',
        )
        self.assertEqual(servers_none, [])
        self.assertIsNone(org_none)

    def test_claude_code_cli_three_tier_and_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rows = [
                {'id': '@cf/openai/gpt-oss-120b', 'supported_endpoint_types': ['anthropic']},
                {'id': 'gpt-6.3-astra', 'supported_endpoint_types': ['anthropic']},
                {'id': 'gpt-6.2-astra', 'supported_endpoint_types': ['anthropic']},
                {'id': 'gpt-5.6-luna', 'supported_endpoint_types': ['anthropic']},
                *GPT_ROWS,
            ]
            ids = [r['id'] for r in rows if 'anthropic' in r['supported_endpoint_types']]
            avail, files = linux_profiles.message_profile(root, UNIFIED_BASE, ids, rows, ids, unified=True)
            # Flagship GPT models are ordered first, never @cf/openai/gpt-oss-120b!
            self.assertEqual(avail[:3], ['gpt-6.3-astra', 'gpt-6.2-astra', 'gpt-5.6-luna'])
            self.assertEqual(set(avail), set(ids))
            path, raw = next(iter(files.items()))
            doc = json.loads(raw.decode('utf-8'))
            self.assertEqual(doc['model'], 'gpt-6.3-astra')
            self.assertEqual(doc['env']['ANTHROPIC_DEFAULT_MODEL'], 'gpt-6.3-astra')
            self.assertIs(doc['skipWebFetchPreflight'], True)
            self.assertEqual(doc['effortLevel'], 'medium')
            self.assertEqual(doc['env']['ANTHROPIC_DEFAULT_OPUS_MODEL'], 'gpt-6.3-astra')
            self.assertEqual(doc['env']['ANTHROPIC_DEFAULT_SONNET_MODEL'], 'gpt-6.2-astra')
            self.assertEqual(doc['env']['ANTHROPIC_DEFAULT_HAIKU_MODEL'], 'gpt-5.6-luna')
            # Integrity checker accepts enhanced settings
            client_config.check(path, raw, UNIFIED_PROVIDER, UNIFIED_BASE, UNIFIED_KEY_ENV, avail)
            # Cleanup reverts all managed fields including skipWebFetchPreflight (returning None -> remove file)
            reverted = client_config.without_managed(path, raw, None, UNIFIED_PROVIDER)
            self.assertIsNone(reverted)
            # Launch env silences unknown model window warning
            env, args = linux_profiles.launch(root, 'claude-gpt', UNIFIED_BASE, avail, UNIFIED_KEY_ENV, KEY, unified=True)
            self.assertEqual(env['CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT'], '1')
            self.assertIn('--settings', args)

    def test_windows_claude_code_executable_falls_back_to_winget_packages(self):
        import windows_apps
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            local = home / 'AppData/Local'
            pkg_exe = local / 'Microsoft/WinGet/Packages/Anthropic.ClaudeCode_Microsoft.Winget.Source_8wekyb3d8bbwe/claude.exe'
            pkg_exe.parent.mkdir(parents=True)
            pkg_exe.write_bytes(b'MZ')
            real_is_file = Path.is_file

            def flaky_is_file(self_path):
                if 'WinGet/Links' in self_path.as_posix():
                    raise OSError(448, 'untrusted mount point')
                return real_is_file(self_path)

            with patch.dict(os.environ, {'LOCALAPPDATA': str(local)}, clear=True), \
                 patch.object(Path, 'is_file', flaky_is_file):
                found = windows_apps.claude_code_executable(home)
                self.assertEqual(found, pkg_exe)

    def test_both_linux_and_windows_archives_bundle_web_search_mcp(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            lin = td / 'linux.pyz'
            win = td / 'windows.pyz'
            build_linux.universal_archive(lin)
            build_windows.make_application(win, universal=True)
            for label, pkg in (('linux', lin), ('windows', win)):
                with self.subTest(platform=label), zipfile.ZipFile(pkg) as zf:
                    names = set(zf.namelist())
                    self.assertIn('aurelis_web_search_mcp.py', names)
                    self.assertIn('aurelis_image_mcp.py', names)
                    entry = zf.read('__main__.py').decode('utf-8')
                    self.assertIn('--aurelis-web-search-mcp', entry)
                    self.assertIn('--aurelis-image-mcp', entry)


class DualOSClaudeDesktopIntegrationTests(unittest.TestCase):
    def test_windows_unified_and_revocation_image_mcp(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            desktop = home / 'Desktop'
            desktop.mkdir()
            archive = home / 'setup.pyz'
            archive.write_bytes(b'PK-win')
            rows = list(GPT_ROWS)
            values = {}

            def fetch(path, key=None):
                if path == '/v1/models':
                    return {'object': 'list', 'data': rows, 'has_more': False}
                if path == '/v1beta/models':
                    return {'models': []}
                raise AssertionError(path)

            with patch.dict(os.environ, {'USERPROFILE': str(home),
                                         'LOCALAPPDATA': str(home / 'AppData/Local'),
                                         'APPDATA': str(home / 'AppData/Roaming')}, clear=True), \
                 patch('sys.argv', [str(archive)]), \
                 patch('genai.desktop', return_value=desktop), \
                 patch('fleet.shortcut', return_value=b'lnk'), \
                 patch('windows_desktop.desktop_shortcut', return_value=b'cd-lnk'), \
                 patch('windows_desktop.claude_desktop_executable', return_value=archive), \
                 patch('windows_desktop.codex_desktop_executable', return_value=None), \
                 patch('windows_desktop.opencode_desktop_executable', return_value=None), \
                 patch('windows_desktop.antigravity_desktop_executable', return_value=None), \
                 patch('windows_desktop.pi_desktop_executable', return_value=None), \
                 patch('windows_desktop.newmax_profile.find_windows', return_value=None), \
                 patch('windows_claude.claude_code_executable', return_value=None), \
                 patch('genai._installed', return_value=None), \
                 patch('engine.get_json', side_effect=fetch):
                app = GPTFleet(home, home / '.codex', home / 'Setup', UNIFIED_LINE,
                               route=None, models=(), unified=True,
                               read_key=values.get,
                               write_key=lambda n, v, expected=None: values.update({n: v}))
                ready, skipped = app.run(route=None, merge=build.merge_source(), codex_found=False,
                                         supplied=KEY, selected_clients={'claude-desktop'})
                self.assertIn(wd.CLAUDE_DESKTOP_LABEL, ready)
                self.assertFalse(skipped)
                cfg = wd.claude_desktop_config_path(home)
                doc = json.loads(cfg.read_text(encoding='utf-8'))
                self.assertEqual([s['name'] for s in doc['managedMcpServers']], ['aurelis_image', 'aurelis_web_search'])
                self.assertIs(doc['inferenceGatewayAutoModeServerChecks'], False)
                self.assertIs(doc['skipWebFetchPreflight'], True)
                self.assertNotIn(KEY, cfg.read_text(encoding='utf-8'))

                # Revoking gpt-image-2 removes aurelis_image cleanly on re-run
                rows[:] = [r for r in rows if r['id'] != 'gpt-image-2']
                ready2, skipped2 = app.run(route=None, merge=build.merge_source(), codex_found=False,
                                           supplied=KEY, selected_clients={'claude-desktop'})
                self.assertIn(wd.CLAUDE_DESKTOP_LABEL, ready2)
                self.assertFalse(skipped2)
                doc2 = json.loads(cfg.read_text(encoding='utf-8'))
                self.assertEqual([s['name'] for s in doc2['managedMcpServers']], ['aurelis_web_search'])

    @unittest.skipUnless(sys.platform == 'linux', 'Linux only')
    def test_linux_unified_claude_desktop_and_revocation_no_secret_leak(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            archive = home / 'setup.pyz'
            archive.write_bytes(b'PK-linux')
            rows = list(GPT_ROWS)

            def fetch(path, key=None):
                if path == '/v1/models':
                    return {'object': 'list', 'data': rows, 'has_more': False}
                if path == '/v1beta/models':
                    return {'models': []}
                raise AssertionError(path)

            with patch.dict(os.environ, {'HOME': str(home)}, clear=True), \
                 patch('sys.argv', [str(archive)]), \
                 patch('linux_setup.desktop', return_value=home / 'Desktop'), \
                 patch('linux_setup.detect', return_value={'claude-desktop': '/bin/true', 'claude-gpt': '/bin/true'}), \
                 patch('linux_setup.get_json', side_effect=fetch):
                app = linux_setup.LinuxFleet(home, UNIFIED_LINE, None, unified=True)
                ready, skipped = app.setup(build.merge_source(), KEY)
                self.assertFalse(skipped)
                self.assertIn('Claude Desktop', ready)
                self.assertIn('Claude Code · GPT', ready)
                iso_cfg, _, _ = linux_profiles.claude_desktop_files(app.root)
                doc = json.loads(iso_cfg.read_text(encoding='utf-8'))
                self.assertEqual([s['name'] for s in doc['managedMcpServers']], ['aurelis_image', 'aurelis_web_search'])
                self.assertEqual(doc['defaultModelEffort'], 'medium')
                self.assertIs(doc['builtinBrowserEnabled'], True)

                # Zero plaintext key anywhere except 0600 api.key
                for path in home.rglob('*'):
                    if path.is_file() and path != app.secret:
                        self.assertNotIn(KEY.encode(), path.read_bytes(), f'Leaked key in {path}')

                # Revoking gpt-image-2 removes aurelis_image cleanly
                rows[:] = [r for r in rows if r['id'] != 'gpt-image-2']
                ready2, skipped2 = app.setup(build.merge_source())
                self.assertFalse(skipped2)
                doc2 = json.loads(iso_cfg.read_text(encoding='utf-8'))
                self.assertEqual([s['name'] for s in doc2['managedMcpServers']], ['aurelis_web_search'])

                # Full cleanup removes all managed files
                app.run(cleanup=True)
                self.assertFalse(iso_cfg.exists())


if __name__ == '__main__':
    unittest.main()
