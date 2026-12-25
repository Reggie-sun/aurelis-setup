"""Comprehensive dual-OS tests for subscription-safe coexistence and clean-machine defaults."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch
import zipfile

import build
import build_linux
import build_windows
import client_scan
import coexist
from engine import UNIFIED_BASE, UNIFIED_KEY_ENV, UNIFIED_LINE, UNIFIED_PROVIDER
import linux_profiles
import linux_setup
from windows_claude import GPTFleet
import windows_desktop

KEY = 'sk-' + 'c' * 48
ROWS = [
    {
        'id': 'gpt-6.3-astra',
        'owned_by': 'openai',
        'object': 'model',
        'supported_endpoint_types': ['openai', 'openai-response', 'anthropic', 'gemini'],
    },
    {
        'id': 'deepseek/deepseek-v4-pro-0813',
        'owned_by': 'deepseek',
        'object': 'model',
        'supported_endpoint_types': ['openai', 'anthropic'],
    },
    {
        'id': 'claude-aurelis-astra',
        'owned_by': 'advanced_custom',
        'object': 'model',
        'supported_endpoint_types': ['anthropic'],
        'display_name': 'AURELIS · GPT-6.3 Astra (兼容别名)',
    },
]
V1BETA_REPLY = {
    'models': [
        {'name': 'models/gpt-6.3-astra', 'supportedGenerationMethods': ['generateContent']},
    ],
}


def _fake_fetch(path, key=None):
    assert key == KEY
    if path == '/v1/models':
        return {'object': 'list', 'data': ROWS, 'has_more': False}
    if path == '/v1beta/models':
        return V1BETA_REPLY
    raise AssertionError(f'Unexpected path: {path}')


class SubscriptionScanTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.home = Path(td.name)

    def test_detects_official_subscriptions_across_all_clients_without_leaking_secrets(self):
        # Pi auth.json without settings.json/models.json
        pi_dir = self.home / '.pi/agent'
        pi_dir.mkdir(parents=True)
        (pi_dir / 'auth.json').write_text(
            json.dumps({'openai-codex': {'access': 'SECRET_PI_OAUTH_TOKEN'}}),
            encoding='utf-8',
        )
        # OpenCode auth.json without opencode.json
        oc_auth = self.home / '.local/share/opencode/auth.json'
        oc_auth.parent.mkdir(parents=True)
        oc_auth.write_text(
            json.dumps({'anthropic': {'access': 'SECRET_OC_OAUTH_TOKEN'}}),
            encoding='utf-8',
        )
        # Codex auth.json
        codex_dir = self.home / '.codex'
        codex_dir.mkdir(parents=True)
        (codex_dir / 'auth.json').write_text(
            json.dumps({'auth_mode': 'chatgpt', 'tokens': {'access_token': 'SECRET_CX_TOKEN'}}),
            encoding='utf-8',
        )
        # Official 1P Claude Desktop login (macOS Application Support vs Linux XDG)
        claude_rel = 'Library/Application Support/Claude/config.json' if sys.platform == 'darwin' else '.config/Claude/config.json'
        claude_cfg = self.home / claude_rel
        claude_cfg.parent.mkdir(parents=True)
        claude_cfg.write_text(
            json.dumps({'oauth:tokenCacheV2': {'tok': 'SECRET_CLAUDE_OAUTH'}, 'windowSizeWasSignedIn': True}),
            encoding='utf-8',
        )
        # Claude Code + Gemini official logins
        cc_creds = self.home / '.claude/.credentials.json'
        cc_creds.parent.mkdir(parents=True)
        cc_creds.write_text(json.dumps({'claudeAiOauth': {'accessToken': 'SECRET_CC'}}), encoding='utf-8')
        gem_creds = self.home / '.gemini/oauth_creds.json'
        gem_creds.parent.mkdir(parents=True)
        gem_creds.write_text(json.dumps({'access_token': 'SECRET_GEM'}), encoding='utf-8')

        scan = client_scan.scan_existing_configs(
            self.home, codex_dir, UNIFIED_LINE, unified=True, env={}, os_name='posix',
        )
        self.assertTrue(scan['items']['pi']['has_subscription_auth'])
        self.assertEqual(scan['items']['pi']['status'], 'foreign')
        self.assertTrue(scan['items']['opencode']['has_subscription_auth'])
        self.assertEqual(scan['items']['opencode']['status'], 'foreign')
        self.assertTrue(scan['items']['codex']['has_subscription_auth'])
        self.assertTrue(scan['items']['claude-desktop']['has_official_login'])
        self.assertFalse(scan['items']['claude-desktop']['has_foreign_gateway'])
        self.assertEqual(scan['items']['claude-desktop']['status'], 'subscription')
        self.assertEqual(scan['foreign_groups'], [])
        self.assertTrue(scan['items']['claude-gpt']['has_subscription_auth'])
        self.assertTrue(scan['items']['gemini']['has_subscription_auth'])
        self.assertEqual(
            set(scan['subscription_groups']),
            {'codex', 'pi', 'opencode', 'claude-desktop', 'claude-gpt', 'gemini'},
        )
        dumped = json.dumps(scan, ensure_ascii=False)
        for secret in ('SECRET_PI_OAUTH_TOKEN', 'SECRET_OC_OAUTH_TOKEN', 'SECRET_CX_TOKEN',
                       'SECRET_CLAUDE_OAUTH', 'SECRET_CC', 'SECRET_GEM'):
            self.assertNotIn(secret, dumped)

    def test_windows_claude_desktop_official_login_vs_default_meta_vs_foreign_gateway(self):
        local = self.home / 'AppData/Local'
        roaming = self.home / 'AppData/Roaming'
        env = {'LOCALAPPDATA': str(local), 'APPDATA': str(roaming)}

        # Default built-in appliedId='Default' is NOT a foreign gateway.
        meta = local / 'Claude-3p/configLibrary/_meta.json'
        meta.parent.mkdir(parents=True)
        meta.write_text(json.dumps({'appliedId': 'Default', 'entries': [{'id': 'Default', 'name': 'Default'}]}),
                        encoding='utf-8')
        scan_default = client_scan.scan_existing_configs(
            self.home, self.home / '.codex', UNIFIED_LINE, unified=True,
            detected_groups={'claude-desktop'}, env=env, os_name='nt',
        )
        self.assertEqual(scan_default['items']['claude-desktop']['status'], 'clean')
        self.assertFalse(scan_default['items']['claude-desktop']['has_foreign_gateway'])
        self.assertEqual(scan_default['foreign_groups'], [])

        # Adding official 1P login in %APPDATA%\Claude marks subscription (NOT foreign gateway).
        win_1p = roaming / 'Claude/config.json'
        win_1p.parent.mkdir(parents=True)
        win_1p.write_text(json.dumps({'lastKnownAccountUuid': 'acct-123', 'windowSizeWasSignedIn': True}),
                          encoding='utf-8')
        scan_sub = client_scan.scan_existing_configs(
            self.home, self.home / '.codex', UNIFIED_LINE, unified=True,
            detected_groups={'claude-desktop'}, env=env, os_name='nt',
        )
        self.assertTrue(scan_sub['items']['claude-desktop']['has_official_login'])
        self.assertFalse(scan_sub['items']['claude-desktop']['has_foreign_gateway'])
        self.assertEqual(scan_sub['foreign_groups'], [])
        self.assertIn('claude-desktop', scan_sub['subscription_groups'])

        # A third-party gateway appliedId still flags foreign_groups.
        meta.write_text(json.dumps({'appliedId': 'third-party-gw', 'entries': []}), encoding='utf-8')
        scan_gw = client_scan.scan_existing_configs(
            self.home, self.home / '.codex', UNIFIED_LINE, unified=True,
            detected_groups={'claude-desktop'}, env=env, os_name='nt',
        )
        self.assertTrue(scan_gw['items']['claude-desktop']['has_foreign_gateway'])
        self.assertEqual(scan_gw['foreign_groups'], ['claude-desktop'])

    def test_windows_claude_desktop_19x_localappdata_claude_3p_official_login_vs_self(self):
        local = self.home / 'AppData/Local'
        roaming = self.home / 'AppData/Roaming'
        (roaming / 'Claude').mkdir(parents=True)  # empty like Claude Desktop 19.x
        cfg_3p = local / 'Claude-3p/config.json'
        cfg_3p.parent.mkdir(parents=True)
        cfg_3p.write_text(json.dumps({'lastKnownAccountUuid': 'acct-19x', 'windowSizeWasSignedIn': True}),
                          encoding='utf-8')
        meta = local / 'Claude-3p/configLibrary/_meta.json'
        meta.parent.mkdir(parents=True)
        meta.write_text(json.dumps({'appliedId': 'Default', 'entries': [{'id': 'Default', 'name': 'Default'}]}),
                        encoding='utf-8')
        env = {'LOCALAPPDATA': str(local), 'APPDATA': str(roaming)}
        scan_19x = client_scan.scan_existing_configs(
            self.home, self.home / '.codex', UNIFIED_LINE, unified=True,
            detected_groups={'claude-desktop'}, env=env, os_name='nt',
        )
        self.assertTrue(scan_19x['items']['claude-desktop']['has_official_login'])
        self.assertFalse(scan_19x['items']['claude-desktop']['has_foreign_gateway'])
        self.assertEqual(scan_19x['items']['claude-desktop']['status'], 'subscription')

        # When appliedId is AURELIS itself (e.g. re-run on clean machine), do NOT mistake our own 3P session for 1P!
        meta.write_text(json.dumps({'appliedId': coexist.CLAUDE_DESKTOP_CONFIG_ID, 'entries': []}), encoding='utf-8')
        scan_self = client_scan.scan_existing_configs(
            self.home, self.home / '.codex', UNIFIED_LINE, unified=True,
            detected_groups={'claude-desktop'}, env=env, os_name='nt',
        )
        self.assertEqual(scan_self['items']['claude-desktop']['status'], 'aurelis_self')
        self.assertFalse(scan_self['items']['claude-desktop']['has_official_login'])


@unittest.skipUnless(sys.platform == 'linux', 'Linux-only tests')
class LinuxCoexistTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        # Include a space and CJK characters to exercise quoting in read-key & credential-helper.sh.
        self.home = Path(td.name) / '用户 Home'
        self.home.mkdir()
        self.archive = self.home / 'setup.pyz'
        self.archive.write_bytes(b'PK-fake-linux')
        true_bin = '/usr/bin/true' if Path('/usr/bin/true').exists() else '/bin/true'
        self.commands = {
            'codex': true_bin,
            'pi': true_bin,
            'opencode': true_bin,
            'claude-gpt': true_bin,
            'claude-desktop': true_bin,
        }
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.home)}, clear=True))
        self.enterContext(patch('sys.argv', [str(self.archive)]))
        self.enterContext(patch('linux_setup.desktop', return_value=self.home / 'Desktop'))
        self.enterContext(patch('linux_setup.detect', return_value=dict(self.commands)))
        self.enterContext(patch('linux_profiles._opencode_major', return_value=2))
        self.enterContext(patch('linux_setup.get_json', side_effect=_fake_fetch))
        self.app = linux_setup.LinuxFleet(self.home, UNIFIED_LINE, None, unified=True)

    def test_linux_with_existing_subscriptions_coexists_and_restores_cleanly(self):
        # Seed official subscriptions across Codex, Pi, OpenCode, Claude Desktop, Claude Code
        codex_auth = self.home / '.codex/auth.json'
        codex_cfg = self.home / '.codex/config.toml'
        codex_auth.parent.mkdir(parents=True)
        orig_codex_auth = b'{"auth_mode": "chatgpt"}\n'
        orig_codex_cfg = b'model = "gpt-5.4"\n# keep my settings\n'
        codex_auth.write_bytes(orig_codex_auth)
        codex_cfg.write_bytes(orig_codex_cfg)

        pi_auth = self.home / '.pi/agent/auth.json'
        pi_settings = self.home / '.pi/agent/settings.json'
        pi_models = self.home / '.pi/agent/models.json'
        pi_auth.parent.mkdir(parents=True)
        orig_pi_auth = b'{"openai-codex": {"type": "oauth"}}\n'
        orig_pi_settings = b'{"defaultProvider": "openai-codex", "theme": "dark"}\n'
        orig_pi_models = b'{\n  // user local provider\n  "providers": {\n    "local": {"baseUrl": "http://127.0.0.1:8080/v1"}\n  }\n}\n'
        pi_auth.write_bytes(orig_pi_auth)
        pi_settings.write_bytes(orig_pi_settings)
        pi_models.write_bytes(orig_pi_models)

        oc_auth = self.home / '.local/share/opencode/auth.json'
        oc_cfg = self.home / '.config/opencode/opencode.json'
        oc_auth.parent.mkdir(parents=True)
        oc_cfg.parent.mkdir(parents=True)
        orig_oc_auth = b'{"anthropic": {"type": "oauth"}}\n'
        orig_oc_cfg = b'{"model": "anthropic/claude-sonnet-4-5", "providers": {"anthropic": {"name": "Anthropic"}}}\n'
        oc_auth.write_bytes(orig_oc_auth)
        oc_cfg.write_bytes(orig_oc_cfg)

        cd_rel = 'Library/Application Support/Claude/config.json' if sys.platform == 'darwin' else '.config/Claude/config.json'
        cd_1p_cfg = self.home / cd_rel
        cd_1p_cfg.parent.mkdir(parents=True)
        orig_cd_1p = b'{"oauth:tokenCacheV2": {"ok": true}, "windowSizeWasSignedIn": true}\n'
        cd_1p_cfg.write_bytes(orig_cd_1p)

        ready, skipped = self.app.setup(build.merge_source(), KEY)
        self.assertEqual(skipped, [])
        self.assertIn('Claude Desktop', ready)
        self.assertTrue(self.app.claude_desktop_isolated)
        self.assertEqual(self.app.native_coexist_modes, {
            'pi': 'coexist', 'opencode': 'coexist', 'codex': 'profile',
        })

        # Official subscription logins & defaults MUST be byte-for-byte untouched!
        self.assertEqual(codex_auth.read_bytes(), orig_codex_auth)
        self.assertEqual(codex_cfg.read_bytes(), orig_codex_cfg)
        self.assertEqual(pi_auth.read_bytes(), orig_pi_auth)
        self.assertEqual(pi_settings.read_bytes(), orig_pi_settings)
        self.assertEqual(oc_auth.read_bytes(), orig_oc_auth)
        self.assertEqual(cd_1p_cfg.read_bytes(), orig_cd_1p)
        # Global ~/.config/Claude-3p MUST NOT be touched when official 1P login exists!
        self.assertFalse((self.home / '.config/Claude-3p').exists())

        # Pi native models.json keeps user's `local` provider AND adds `aurelis` via executable read-key
        pi_doc = json.loads(
            '\n'.join(line for line in pi_models.read_text(encoding='utf-8').splitlines() if not line.strip().startswith('//'))
        )
        self.assertIn('local', pi_doc['providers'])
        self.assertIn(UNIFIED_PROVIDER, pi_doc['providers'])
        self.assertEqual(pi_doc['providers'][UNIFIED_PROVIDER]['baseUrl'], UNIFIED_BASE)
        self.assertTrue(pi_doc['providers'][UNIFIED_PROVIDER]['apiKey'].startswith('!'))
        reader = coexist.linux_key_reader_path(self.app.state)
        self.assertEqual(stat.S_IMODE(reader.stat().st_mode), 0o700)
        # Execute read-key with empty env (simulating native desktop app without AURELIS_API_KEY)
        out = subprocess.run([str(reader)], env={}, capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout, KEY)

        # OpenCode native opencode.json keeps user's default model & anthropic, adds aurelis via {file:...}
        oc_doc = json.loads(oc_cfg.read_text(encoding='utf-8'))
        self.assertEqual(oc_doc['model'], 'anthropic/claude-sonnet-4-5')
        self.assertIn('anthropic', oc_doc['providers'])
        self.assertEqual(oc_doc['providers'][UNIFIED_PROVIDER]['settings']['apiKey'], f'{{file:{self.app.secret}}}')

        # Codex standalone profile ~/.codex/aurelis.config.toml works for `codex -p aurelis`
        cx_profile = self.home / '.codex/aurelis.config.toml'
        self.assertTrue(cx_profile.is_file())
        cx_doc = tomllib.loads(cx_profile.read_text(encoding='utf-8'))
        self.assertEqual(cx_doc['model_provider'], UNIFIED_PROVIDER)
        self.assertEqual(cx_doc['model_providers'][UNIFIED_PROVIDER]['env_key'], UNIFIED_KEY_ENV)
        self.assertTrue(Path(cx_doc['model_catalog_json']).is_file())

        # Isolated Linux Claude Desktop profile & 0700 credential-helper.sh
        iso_cfg, iso_meta, helper = linux_profiles.claude_desktop_files(self.app.root)
        self.assertTrue(iso_cfg.is_file())
        self.assertTrue(iso_meta.is_file())
        self.assertEqual(stat.S_IMODE(helper.stat().st_mode), 0o700)
        helper_out = subprocess.run([str(helper)], env={}, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(helper_out.stdout), {'token': KEY})
        with patch('coexist.check_claude_policy'), patch('linux_setup.os.chdir'), patch('linux_setup.os.execve') as execve:
            self.app.launch('claude-desktop')
            _, _, env = execve.call_args.args
            self.assertEqual(env['XDG_CONFIG_HOME'], str(self.app.root / 'claude-desktop/config'))
            expected_home = self.app.root / 'claude-desktop' if sys.platform == 'darwin' else self.home
            self.assertEqual(env['HOME'], str(expected_home))
            self.assertEqual(env[UNIFIED_KEY_ENV], KEY)

        # Zero plaintext API key in ANY file under $HOME except 0600 api.key
        for path in self.home.rglob('*'):
            if path.is_file() and path != self.app.secret:
                self.assertNotIn(KEY.encode(), path.read_bytes(), f'Plaintext key leaked in {path}')

        # User adds another provider `ollama` to native Pi models.json after setup; re-run & cleanup preserve it!
        current_pi = json.loads(
            '\n'.join(line for line in pi_models.read_text(encoding='utf-8').splitlines() if not line.strip().startswith('//'))
        )
        current_pi['providers']['ollama'] = {'baseUrl': 'http://127.0.0.1:11434/v1'}
        pi_models.write_text(json.dumps(current_pi, indent=2) + '\n', encoding='utf-8')

        ready2, skipped2 = self.app.setup(build.merge_source())
        self.assertEqual(skipped2, [])
        self.assertIn('Pi CLI', ready2)
        self.assertEqual(pi_settings.read_bytes(), orig_pi_settings)
        pi_after_rerun = json.loads(pi_models.read_text(encoding='utf-8'))
        self.assertIn('ollama', pi_after_rerun['providers'])
        self.assertIn(UNIFIED_PROVIDER, pi_after_rerun['providers'])

        # Cleanup removes all AURELIS changes while preserving user's subscriptions AND newly added `ollama`
        self.app.run(cleanup=True)
        self.assertFalse(cx_profile.exists())
        self.assertFalse(reader.exists())
        self.assertFalse(iso_cfg.exists())
        self.assertFalse(helper.exists())
        self.assertEqual(codex_auth.read_bytes(), orig_codex_auth)
        self.assertEqual(codex_cfg.read_bytes(), orig_codex_cfg)
        self.assertEqual(pi_settings.read_bytes(), orig_pi_settings)
        self.assertEqual(oc_cfg.read_bytes(), orig_oc_cfg)
        pi_after_clean = json.loads(pi_models.read_text(encoding='utf-8'))
        self.assertNotIn(UNIFIED_PROVIDER, pi_after_clean['providers'])
        self.assertIn('local', pi_after_clean['providers'])
        self.assertIn('ollama', pi_after_clean['providers'])

    def test_linux_clean_machine_sets_native_defaults_and_global_claude_desktop(self):
        ready, skipped = self.app.setup(build.merge_source(), KEY)
        self.assertEqual(skipped, [])
        self.assertIn('Claude Desktop', ready)
        self.assertFalse(self.app.claude_desktop_isolated)
        self.assertEqual(self.app.native_coexist_modes, {
            'pi': 'default', 'opencode': 'default', 'codex': 'profile',
        })

        pi_settings = json.loads((self.home / '.pi/agent/settings.json').read_text(encoding='utf-8'))
        self.assertEqual(pi_settings['defaultProvider'], UNIFIED_PROVIDER)
        self.assertEqual(pi_settings['defaultModel'], 'gpt-6.3-astra')

        oc_doc = json.loads((self.home / '.config/opencode/opencode.json').read_text(encoding='utf-8'))
        self.assertEqual(oc_doc['model'], f'{UNIFIED_PROVIDER}/gpt-6.3-astra')
        self.assertIn(UNIFIED_PROVIDER, oc_doc['providers'])

        # Both isolated AND global ~/.config/Claude-3p written on clean Linux machine
        iso_cfg, _, helper = linux_profiles.claude_desktop_files(self.app.root)
        g_cfg, g_meta = coexist.linux_claude_desktop_global_paths(self.home, env={'HOME': str(self.home)})
        self.assertTrue(iso_cfg.is_file())
        self.assertTrue(g_cfg.is_file())
        self.assertTrue(g_meta.is_file())
        self.assertEqual(json.loads(g_cfg.read_text(encoding='utf-8'))['inferenceCredentialHelper'], str(helper))
        self.assertEqual(json.loads(g_meta.read_text(encoding='utf-8'))['appliedId'], coexist.CLAUDE_DESKTOP_CONFIG_ID)

        self.app.run(cleanup=True)
        self.assertFalse((self.home / '.pi/agent/models.json').exists())
        self.assertFalse((self.home / '.pi/agent/settings.json').exists())
        self.assertFalse((self.home / '.config/opencode/opencode.json').exists())
        self.assertFalse((self.home / '.codex/aurelis.config.toml').exists())
        self.assertFalse(g_cfg.exists())
        self.assertFalse(g_meta.exists())


class WindowsCoexistTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.home = Path(td.name)
        self.local = self.home / 'AppData/Local'
        self.roaming = self.home / 'AppData/Roaming'
        self.desktop = self.home / 'Desktop'
        self.desktop.mkdir(parents=True)
        self.archive = self.home / 'setup.pyz'
        self.archive.write_bytes(b'PK-fake-win')
        self.fake_cmds = {}
        for name in ('codex', 'pi', 'opencode', 'dsh'):
            p = self.home / 'bin' / f'{name}.cmd'
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text('@echo off\r\n', encoding='ascii')
            self.fake_cmds[name] = p
        self.claude_exe = self.local / 'AnthropicClaude/claude.exe'
        self.claude_exe.parent.mkdir(parents=True)
        self.claude_exe.write_bytes(b'MZ')
        self.values: dict[str, str] = {}

        self.env = {
            'HOME': str(self.home),
            'USERPROFILE': str(self.home),
            'LOCALAPPDATA': str(self.local),
            'APPDATA': str(self.roaming),
            'PATH': '',
        }
        self.enterContext(patch.dict(os.environ, self.env, clear=True))
        self.enterContext(patch('sys.argv', [str(self.archive)]))
        self.enterContext(patch('genai.desktop', return_value=self.desktop))
        self.enterContext(patch('fleet.shortcut', return_value=b'win-lnk'))
        self.enterContext(patch('windows_claude.shortcut', return_value=b'win-claude-lnk'))
        self.enterContext(patch('windows_desktop.desktop_shortcut', return_value=b'win-desktop-lnk'))
        self.enterContext(patch('windows_apps.command_path', side_effect=lambda name, _h=None: self.fake_cmds.get(name)))
        self.enterContext(patch('windows_desktop.claude_desktop_executable', return_value=self.claude_exe))
        self.enterContext(patch('windows_desktop.opencode_desktop_executable', return_value=None))
        self.enterContext(patch('windows_desktop.pi_desktop_executable', return_value=None))
        self.enterContext(patch('windows_desktop.codex_desktop_executable', return_value=None))
        self.enterContext(patch('windows_desktop.antigravity_desktop_executable', return_value=None))
        self.enterContext(patch('windows_claude.claude_code_executable', return_value=None))
        self.enterContext(patch('linux_profiles._opencode_major', return_value=2))
        self.enterContext(patch('genai._installed', return_value=None))
        self.enterContext(patch('engine.get_json', side_effect=_fake_fetch))

        def write_key(name, val, expected=None):
            if val is None:
                self.values.pop(name, None)
            else:
                self.values[name] = val

        self.app = GPTFleet(
            self.home, self.home / '.codex', self.local / 'AURELIS/Setup',
            UNIFIED_LINE, route=None, models=(), unified=True,
            read_key=self.values.get, write_key=write_key,
        )

    def test_windows_with_official_subscriptions_isolates_claude_desktop_and_coexists_natively(self):
        # Seed official Windows subscriptions
        codex_auth = self.home / '.codex/auth.json'
        codex_cfg = self.home / '.codex/config.toml'
        codex_auth.parent.mkdir(parents=True)
        orig_cx_auth = b'{"auth_mode": "chatgpt"}\n'
        orig_cx_cfg = b'model = "o3"\n'
        codex_auth.write_bytes(orig_cx_auth)
        codex_cfg.write_bytes(orig_cx_cfg)

        pi_auth = self.home / '.pi/agent/auth.json'
        pi_settings = self.home / '.pi/agent/settings.json'
        pi_auth.parent.mkdir(parents=True)
        orig_pi_auth = b'{"anthropic": {"type": "oauth"}}\n'
        orig_pi_settings = b'{"defaultProvider": "anthropic"}\n'
        pi_auth.write_bytes(orig_pi_auth)
        pi_settings.write_bytes(orig_pi_settings)

        oc_auth = self.home / '.local/share/opencode/auth.json'
        oc_cfg = self.home / '.config/opencode/opencode.json'
        oc_auth.parent.mkdir(parents=True)
        oc_cfg.parent.mkdir(parents=True)
        orig_oc_auth = b'{"openai": {"type": "oauth"}}\n'
        orig_oc_cfg = b'{"model": "openai/gpt-5", "providers": {"openai": {"name": "OpenAI"}}}\n'
        oc_auth.write_bytes(orig_oc_auth)
        oc_cfg.write_bytes(orig_oc_cfg)

        dsh_cfg = self.home / '.dsh/cordis.patch.yml'
        dsh_cfg.parent.mkdir(parents=True)
        orig_dsh = b'[{"id": "agent-default-model", "config": {"provider": "deepseek", "model": "deepseek-chat"}}]\n'
        dsh_cfg.write_bytes(orig_dsh)

        # Official 1P Claude Pro/Max login in %APPDATA%\Claude
        win_claude_1p = self.roaming / 'Claude/config.json'
        win_claude_1p.parent.mkdir(parents=True)
        orig_claude_1p = b'{"lastKnownAccountUuid": "sub-user-1", "windowSizeWasSignedIn": true}\n'
        win_claude_1p.write_bytes(orig_claude_1p)

        ready, skipped = self.app.run(route=None, merge=build.merge_source(), codex_found=True, supplied=KEY)
        self.assertEqual(skipped, [])
        self.assertIn(windows_desktop.CLAUDE_DESKTOP_LABEL, ready)
        self.assertTrue(self.app.claude_desktop_isolated)
        self.assertEqual(self.app.native_coexist_modes, {
            'pi': 'coexist', 'opencode': 'coexist', 'codex': 'profile', 'dsh': 'coexist',
        })

        # Official subscriptions & defaults untouched
        self.assertEqual(codex_auth.read_bytes(), orig_cx_auth)
        self.assertEqual(codex_cfg.read_bytes(), orig_cx_cfg)
        self.assertEqual(pi_auth.read_bytes(), orig_pi_auth)
        self.assertEqual(pi_settings.read_bytes(), orig_pi_settings)
        self.assertEqual(oc_auth.read_bytes(), orig_oc_auth)
        self.assertEqual(win_claude_1p.read_bytes(), orig_claude_1p)

        # Windows global %LOCALAPPDATA%\Claude-3p MUST NOT be touched!
        self.assertFalse(windows_desktop.claude_desktop_config_path(self.home).exists())
        self.assertFalse(windows_desktop.claude_desktop_meta_path(self.home).exists())

        # Isolated Claude Desktop configLibrary IS written and open_desktop redirects LOCALAPPDATA + APPDATA
        iso_cfg = windows_desktop.claude_desktop_isolated_config_path(self.app.profiles)
        iso_meta = windows_desktop.claude_desktop_isolated_meta_path(self.app.profiles)
        self.assertTrue(iso_cfg.is_file())
        self.assertTrue(iso_meta.is_file())
        with patch('coexist.check_claude_policy'), patch('windows_desktop.Popen') as popen:
            self.app.open_desktop(windows_desktop.CLAUDE_DESKTOP_CLIENT)
        popen.assert_called_once()
        spawn_env = popen.call_args.kwargs['env']
        expected_profile = self.app.profiles / windows_desktop.CLAUDE_DESKTOP_CLIENT
        self.assertEqual(spawn_env['LOCALAPPDATA'], str(expected_profile / 'AppData' / 'Local'))
        self.assertEqual(spawn_env['APPDATA'], str(expected_profile / 'AppData' / 'Roaming'))
        self.assertEqual(spawn_env['USERPROFILE'], str(expected_profile))
        self.assertEqual(spawn_env[UNIFIED_KEY_ENV], KEY)

        # Native Pi / OpenCode / DSH / Codex use Windows env references, ZERO plaintext key
        pi_models_doc = json.loads((self.home / '.pi/agent/models.json').read_text(encoding='utf-8'))
        self.assertEqual(pi_models_doc['providers'][UNIFIED_PROVIDER]['apiKey'], '$' + UNIFIED_KEY_ENV)
        oc_doc = json.loads(oc_cfg.read_text(encoding='utf-8'))
        self.assertEqual(oc_doc['model'], 'openai/gpt-5')
        self.assertEqual(oc_doc['providers'][UNIFIED_PROVIDER]['settings']['apiKey'], f'{{env:{UNIFIED_KEY_ENV}}}')
        dsh_rows = json.loads(dsh_cfg.read_text(encoding='utf-8'))
        self.assertEqual(dsh_rows[0]['config']['provider'], 'deepseek')
        llm_row = next(r for r in dsh_rows if r.get('id') == 'llm-pi-ai')
        self.assertEqual(llm_row['config']['providers'][UNIFIED_PROVIDER]['apiKeyEnv'], UNIFIED_KEY_ENV)
        self.assertTrue((self.home / '.codex/aurelis.config.toml').is_file())

        for path in self.home.rglob('*'):
            if path.is_file():
                self.assertNotIn(KEY.encode(), path.read_bytes(), f'Plaintext key leaked in {path}')

        # Cleanup restores everything byte-for-byte
        self.app.run(cleanup=True)
        self.assertFalse((self.home / '.pi/agent/models.json').exists())
        self.assertFalse((self.home / '.codex/aurelis.config.toml').exists())
        self.assertFalse(iso_cfg.exists())
        self.assertEqual(pi_settings.read_bytes(), orig_pi_settings)
        self.assertEqual(oc_cfg.read_bytes(), orig_oc_cfg)
        self.assertEqual(dsh_cfg.read_bytes(), orig_dsh)
        self.assertEqual(codex_cfg.read_bytes(), orig_cx_cfg)
        self.assertEqual(win_claude_1p.read_bytes(), orig_claude_1p)

    def test_windows_clean_machine_sets_defaults_and_global_claude_desktop(self):
        ready, skipped = self.app.run(route=None, merge=build.merge_source(), codex_found=True, supplied=KEY)
        self.assertEqual(skipped, [])
        self.assertIn(windows_desktop.CLAUDE_DESKTOP_LABEL, ready)
        self.assertFalse(self.app.claude_desktop_isolated)
        self.assertEqual(self.app.native_coexist_modes, {
            'pi': 'default', 'opencode': 'default', 'codex': 'profile', 'dsh': 'default',
        })
        self.assertEqual(
            json.loads((self.home / '.pi/agent/settings.json').read_text(encoding='utf-8'))['defaultProvider'],
            UNIFIED_PROVIDER,
        )
        self.assertEqual(
            json.loads((self.home / '.config/opencode/opencode.json').read_text(encoding='utf-8'))['model'],
            f'{UNIFIED_PROVIDER}/gpt-6.3-astra',
        )
        dsh_rows = json.loads((self.home / '.dsh/cordis.patch.yml').read_text(encoding='utf-8'))
        def_row = next(r for r in dsh_rows if r.get('id') == 'agent-default-model')
        self.assertEqual(def_row['config']['provider'], UNIFIED_PROVIDER)
        self.assertTrue(windows_desktop.claude_desktop_config_path(self.home).is_file())
        self.assertTrue(windows_desktop.claude_desktop_meta_path(self.home).is_file())
        self.assertTrue(windows_desktop.claude_desktop_isolated_config_path(self.app.profiles).is_file())

        self.app.run(cleanup=True)
        self.assertFalse((self.home / '.pi/agent/settings.json').exists())
        self.assertFalse((self.home / '.config/opencode/opencode.json').exists())
        self.assertFalse((self.home / '.dsh/cordis.patch.yml').exists())
        self.assertFalse((self.home / '.codex/aurelis.config.toml').exists())
        self.assertFalse(windows_desktop.claude_desktop_config_path(self.home).exists())


class FaultToleranceAndBundlingTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == 'linux', 'Linux-only tests')
    def test_corrupt_and_symlinked_native_configs_never_block_isolated_setup(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            archive = home / 'setup.pyz'
            archive.write_bytes(b'PK')
            # Corrupt native Pi models.json
            pi_models = home / '.pi/agent/models.json'
            pi_models.parent.mkdir(parents=True)
            pi_models.write_bytes(b'{not valid json!!!')
            # Symlinked native opencode.json
            oc_cfg = home / '.config/opencode/opencode.json'
            oc_cfg.parent.mkdir(parents=True)
            outside = home / 'outside.json'
            outside.write_text('{}', encoding='utf-8')
            oc_cfg.symlink_to(outside)
            # Foreign user-owned aurelis.config.toml pointing elsewhere
            cx_prof = home / '.codex/aurelis.config.toml'
            cx_prof.parent.mkdir(parents=True)
            orig_cx_prof = b'model_provider = "other"\n[model_providers.other]\nbase_url = "https://other.example/v1"\n'
            cx_prof.write_bytes(orig_cx_prof)

            with patch.dict(os.environ, {'HOME': str(home)}, clear=True), \
                    patch('sys.argv', [str(archive)]), \
                    patch('linux_setup.desktop', return_value=home / 'Desktop'), \
                    patch('linux_setup.detect', return_value={'pi': '/bin/true', 'opencode': '/bin/true', 'codex': '/bin/true'}), \
                    patch('linux_profiles._opencode_major', return_value=2), \
                    patch('linux_setup.get_json', side_effect=_fake_fetch):
                app = linux_setup.LinuxFleet(home, UNIFIED_LINE, None, unified=True)
                ready, skipped = app.setup(build.merge_source(), KEY)
            self.assertEqual(skipped, [])
            self.assertIn('Pi CLI', ready)
            self.assertIn('OpenCode CLI', ready)
            self.assertIn('Codex CLI', ready)
            # Broken/foreign native files left completely untouched!
            self.assertEqual(pi_models.read_bytes(), b'{not valid json!!!')
            self.assertTrue(oc_cfg.is_symlink())
            self.assertEqual(cx_prof.read_bytes(), orig_cx_prof)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux-only tests')
    def test_opencode_v1_schema_preserved_on_native_merge(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            archive = home / 'setup.pyz'
            archive.write_bytes(b'PK')
            oc_cfg = home / '.config/opencode/opencode.json'
            oc_cfg.parent.mkdir(parents=True)
            oc_cfg.write_text(json.dumps({
                'model': 'anthropic/claude-sonnet-4-5',
                'provider': {'anthropic': {'npm': '@ai-sdk/anthropic'}},
            }), encoding='utf-8')
            with patch.dict(os.environ, {'HOME': str(home)}, clear=True), \
                    patch('sys.argv', [str(archive)]), \
                    patch('linux_setup.desktop', return_value=home / 'Desktop'), \
                    patch('linux_setup.detect', return_value={'opencode': '/bin/true'}), \
                    patch('linux_profiles._opencode_major', return_value=1), \
                    patch('linux_setup.get_json', side_effect=_fake_fetch):
                app = linux_setup.LinuxFleet(home, UNIFIED_LINE, None, unified=True)
                _, skipped = app.setup(build.merge_source(), KEY)
            self.assertEqual(skipped, [])
            merged = json.loads(oc_cfg.read_text(encoding='utf-8'))
            self.assertIn('provider', merged)
            self.assertNotIn('providers', merged)
            self.assertEqual(merged['model'], 'anthropic/claude-sonnet-4-5')
            self.assertEqual(merged['provider'][UNIFIED_PROVIDER]['npm'], '@ai-sdk/openai-compatible')

    def test_windows_corrupt_native_configs_never_block_isolated_setup(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            local = home / 'AppData/Local'
            roaming = home / 'AppData/Roaming'
            desktop = home / 'Desktop'
            desktop.mkdir(parents=True)
            archive = home / 'setup.pyz'
            archive.write_bytes(b'PK')
            pi_cmd = home / 'bin/pi.cmd'
            pi_cmd.parent.mkdir(parents=True)
            pi_cmd.write_text('@echo off\r\n', encoding='ascii')
            # Corrupt native Pi models.json + foreign aurelis.config.toml
            pi_models = home / '.pi/agent/models.json'
            pi_models.parent.mkdir(parents=True)
            pi_models.write_bytes(b'{corrupt json!!!')
            cx_prof = home / '.codex/aurelis.config.toml'
            cx_prof.parent.mkdir(parents=True)
            orig_cx_prof = b'model_provider = "other"\n[model_providers.other]\nbase_url = "https://other.example/v1"\n'
            cx_prof.write_bytes(orig_cx_prof)
            vals: dict[str, str] = {}

            def wkey(n, v, expected=None):
                if v is None:
                    vals.pop(n, None)
                else:
                    vals[n] = v

            env = {'HOME': str(home), 'USERPROFILE': str(home), 'LOCALAPPDATA': str(local), 'APPDATA': str(roaming)}
            with patch.dict(os.environ, env, clear=True), \
                    patch('sys.argv', [str(archive)]), \
                    patch('genai.desktop', return_value=desktop), \
                    patch('fleet.shortcut', return_value=b'LNK'), \
                    patch('windows_claude.shortcut', return_value=b'LNK'), \
                    patch('windows_apps.command_path', side_effect=lambda name, _h=None: pi_cmd if name == 'pi' else None), \
                    patch('windows_desktop.claude_desktop_executable', return_value=None), \
                    patch('windows_desktop.opencode_desktop_executable', return_value=None), \
                    patch('windows_desktop.pi_desktop_executable', return_value=None), \
                    patch('windows_desktop.codex_desktop_executable', return_value=None), \
                    patch('windows_desktop.antigravity_desktop_executable', return_value=None), \
                    patch('windows_claude.claude_code_executable', return_value=None), \
                    patch('genai._installed', return_value=None), \
                    patch('engine.get_json', side_effect=_fake_fetch):
                app = GPTFleet(
                    home, home / '.codex', local / 'AURELIS/Setup',
                    UNIFIED_LINE, route=None, models=(), unified=True,
                    read_key=vals.get, write_key=wkey,
                )
                ready, skipped = app.run(route=None, merge=build.merge_source(), codex_found=True, supplied=KEY)
            self.assertEqual(skipped, [])
            self.assertIn('Pi CLI', ready)
            self.assertIn('Codex CLI', ready)
            self.assertEqual(pi_models.read_bytes(), b'{corrupt json!!!')
            self.assertEqual(cx_prof.read_bytes(), orig_cx_prof)

    def test_coexist_module_bundled_in_all_packagers(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            win_pyz = out / 'win.pyz'
            build_windows.make_application(win_pyz, universal=True)
            with zipfile.ZipFile(win_pyz) as zf:
                self.assertIn('coexist.py', zf.namelist())

            linux_pyz = out / 'linux.pyz'
            build_linux.universal_archive(linux_pyz)
            with zipfile.ZipFile(linux_pyz) as zf:
                self.assertIn('coexist.py', zf.namelist())

            cmd_pkg = build.build(out / 'demo', 'demo-co')
            with zipfile.ZipFile(cmd_pkg) as zf:
                self.assertIn('coexist.py', zf.namelist())


if __name__ == '__main__':
    unittest.main()
