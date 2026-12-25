"""Tests for unified protocol default ordering (especially gemini/agy GenAI)."""

import base64
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

import engine
import genai
import linux_profiles

DUMMY_KEY = 'sk-' + 't' * 48
ALL_ENDPOINTS = ['openai', 'openai-response', 'anthropic', 'gemini']
ASCII_IDS = [
    '@cf/openai/gpt-oss-120b',
    'gpt-5.6-luna',
    'gpt-6.3-astra',
    'qwen/qwen4-max',
]


def _catalog_reply(ids=ASCII_IDS):
    return {
        'object': 'list',
        'has_more': False,
        'total': len(ids),
        'data': [
            {'id': mid, 'object': 'model', 'owned_by': 'openai',
             'supported_endpoint_types': list(ALL_ENDPOINTS)}
            for mid in ids
        ],
    }


def _v1beta_reply(ids=ASCII_IDS):
    return {
        'models': [
            {'name': f'models/{mid}', 'supportedGenerationMethods': ['generateContent']}
            for mid in ids
        ],
        'has_more': False,
        'total': len(ids),
    }


def _decode_cmd_powershell(payload: bytes) -> str:
    text = payload.decode('ascii')
    match = re.search(r'-EncodedCommand ([A-Za-z0-9+/=]+)', text)
    if not match:
        raise AssertionError('Missing -EncodedCommand in launcher payload')
    return base64.b64decode(match.group(1)).decode('utf-16-le')


class GenaiDefaultOrderTests(unittest.TestCase):
    def test_prepare_unified_probe_disabled_sorts_chat_responses_genai(self):
        def fetch(path, key):
            self.assertEqual(path, '/v1/models')
            return _catalog_reply()

        ctx, _spec, _ids = engine.prepare_unified(
            lambda _env: DUMMY_KEY, fetch=fetch, probe_v1beta=False,
        )
        self.assertEqual(ctx.models_for('genai')[0], 'gpt-6.3-astra')
        self.assertEqual(ctx.models_for('chat')[0], 'gpt-6.3-astra')
        self.assertEqual(ctx.models_for('responses')[0], 'gpt-6.3-astra')
        for proto in ('genai', 'chat', 'responses'):
            self.assertEqual(set(ctx.models_for(proto)), set(ASCII_IDS))
            self.assertEqual(len(ctx.models_for(proto)), len(ASCII_IDS))
        # messages keeps raw catalog order so alias/tier sorting stays untouched.
        self.assertEqual(ctx.models_for('messages'), ASCII_IDS)

    def test_prepare_unified_v1beta_success_preserves_preferred_order(self):
        def fetch(path, key):
            if path == '/v1/models':
                return _catalog_reply()
            if path == '/v1beta/models':
                return _v1beta_reply(ASCII_IDS)
            raise AssertionError(f'Unexpected path: {path}')

        ctx, _spec, _ids = engine.prepare_unified(
            lambda _env: DUMMY_KEY, fetch=fetch, probe_v1beta=True,
        )
        self.assertEqual(ctx.models_for('genai')[0], 'gpt-6.3-astra')
        self.assertEqual(ctx.models_for('chat')[0], 'gpt-6.3-astra')
        self.assertEqual(ctx.models_for('responses')[0], 'gpt-6.3-astra')
        for proto in ('genai', 'chat', 'responses'):
            self.assertEqual(set(ctx.models_for(proto)), set(ASCII_IDS))
            self.assertEqual(len(ctx.models_for(proto)), len(ASCII_IDS))
        self.assertEqual(ctx.models_for('messages'), ASCII_IDS)

    def test_prepare_unified_v1beta_verify_failed_contract(self):
        broken_v1beta = {
            'models': [
                {'name': f'models/{mid}', 'supportedGenerationMethods': None}
                for mid in ASCII_IDS
            ],
        }

        def fetch(path, key):
            if path == '/v1/models':
                return _catalog_reply()
            if path == '/v1beta/models':
                return broken_v1beta
            raise AssertionError(f'Unexpected path: {path}')

        # Existing contract: require_complete_v1beta=True re-raises VERIFY_FAILED.
        with self.assertRaises(engine.SetupError) as raised:
            engine.prepare_unified(
                lambda _env: DUMMY_KEY,
                fetch=fetch,
                probe_v1beta=True,
                require_complete_v1beta=True,
            )
        self.assertEqual(raised.exception.code, 'VERIFY_FAILED')

        # Existing contract: default require_complete_v1beta=False keeps /v1 genai list, now sorted.
        ctx, _spec, _ids = engine.prepare_unified(
            lambda _env: DUMMY_KEY,
            fetch=fetch,
            probe_v1beta=True,
            require_complete_v1beta=False,
        )
        self.assertEqual(ctx.models_for('genai')[0], 'gpt-6.3-astra')
        self.assertEqual(ctx.models_for('chat')[0], 'gpt-6.3-astra')
        self.assertEqual(ctx.models_for('responses')[0], 'gpt-6.3-astra')
        self.assertEqual(set(ctx.models_for('genai')), set(ASCII_IDS))

    def test_prepare_unified_v1beta_auth_denied_403_clears_genai(self):
        def fetch(path, key):
            if path == '/v1/models':
                return _catalog_reply()
            if path == '/v1beta/models':
                raise engine.SetupError('AUTH_DENIED', http_status=403)
            raise AssertionError(f'Unexpected path: {path}')

        ctx, _spec, _ids = engine.prepare_unified(
            lambda _env: DUMMY_KEY, fetch=fetch, probe_v1beta=True,
        )
        self.assertEqual(ctx.models_for('genai'), [])
        self.assertEqual(ctx.models_for('chat')[0], 'gpt-6.3-astra')
        self.assertEqual(ctx.models_for('responses')[0], 'gpt-6.3-astra')

    def test_linux_and_macos_launch_uses_preferred_genai_default(self):
        def fetch(path, key):
            return _catalog_reply() if path == '/v1/models' else _v1beta_reply()

        ctx, _spec, _ids = engine.prepare_unified(
            lambda _env: DUMMY_KEY, fetch=fetch, probe_v1beta=True,
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for client in ('gemini', 'agy'):
                env, args = linux_profiles.launch(
                    root,
                    client,
                    ctx.base_url,
                    ctx.models_for('genai'),
                    ctx.key_env,
                    DUMMY_KEY,
                    unified=True,
                )
                self.assertEqual(args, ['--model', 'gpt-6.3-astra'])
                if client == 'agy':
                    self.assertTrue(env['AGY_LLM_GATEWAY_MODELS'].startswith('gpt-6.3-astra,'))

    def test_windows_plan_unified_launchers_use_preferred_genai_default(self):
        def fetch(path, key):
            return _catalog_reply() if path == '/v1/models' else _v1beta_reply()

        ctx, _spec, _ids = engine.prepare_unified(
            lambda _env: DUMMY_KEY, fetch=fetch, probe_v1beta=True,
        )
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            group = home / 'StartMenu' / 'AURELIS'
            fake_bin = {
                'gemini': home / 'bin' / 'gemini.cmd',
                'agy': home / 'bin' / 'agy.exe',
            }
            with patch('genai.program_group', return_value=group), \
                    patch('genai._installed', side_effect=lambda name, _home: fake_bin.get(name)):
                planned = genai.plan_unified(home, ctx)

            self.assertEqual(len(planned), 2)
            for client_name, files in planned:
                cmd_files = [payload for path, payload in files.items() if path.suffix == '.cmd']
                self.assertEqual(len(cmd_files), 1, f'Expected one .cmd for {client_name}')
                ps = _decode_cmd_powershell(cmd_files[0])
                self.assertIn("'--model' 'gpt-6.3-astra'", ps)
                self.assertNotIn("'--model' '@cf/openai/gpt-oss-120b'", ps)

    def test_fallback_ordering_without_astra_and_non_gpt_only(self):
        no_astra = ['@cf/openai/gpt-oss-120b', 'qwen/qwen4-max', 'gpt-5.6-luna']
        ctx_gpt, _, _ = engine.prepare_unified(
            lambda _env: DUMMY_KEY,
            fetch=lambda path, _k: _catalog_reply(no_astra) if path == '/v1/models' else _v1beta_reply(no_astra),
            probe_v1beta=True,
        )
        self.assertEqual(ctx_gpt.models_for('genai')[0], 'gpt-5.6-luna')
        self.assertEqual(ctx_gpt.models_for('chat')[0], 'gpt-5.6-luna')
        self.assertEqual(ctx_gpt.models_for('responses')[0], 'gpt-5.6-luna')
        self.assertEqual(set(ctx_gpt.models_for('genai')), set(no_astra))

        non_gpt = ['qwen/qwen4-max', '@cf/openai/gpt-oss-120b', 'deepseek/deepseek-r1']
        ctx_non_gpt, _, _ = engine.prepare_unified(
            lambda _env: DUMMY_KEY,
            fetch=lambda path, _k: _catalog_reply(non_gpt) if path == '/v1/models' else _v1beta_reply(non_gpt),
            probe_v1beta=True,
        )
        self.assertEqual(ctx_non_gpt.models_for('genai'), non_gpt)
        self.assertEqual(ctx_non_gpt.models_for('chat'), non_gpt)
        self.assertEqual(ctx_non_gpt.models_for('responses'), non_gpt)


if __name__ == '__main__':
    unittest.main()
