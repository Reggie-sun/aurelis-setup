"""Offline stdio, authorization, and error-isolation checks for AURELIS web search MCP."""
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import aurelis_web_search_mcp as ws
import engine

KEY = 'sk-' + 'b' * 48
DEV_KEY = 'ar-line-demo-' + 'd' * 32
MODEL = 'claude-aurelis-luna'


class WebSearchMCPTests(unittest.TestCase):
    def setUp(self):
        self.server = ws.Server(MODEL)
        self.env = self.enterContext(patch.dict(os.environ, {engine.UNIFIED_KEY_ENV: KEY}, clear=True))

    def request(self, method, params=None, request_id=1):
        return {'jsonrpc': '2.0', 'id': request_id, 'method': method, 'params': params or {}}

    def test_stdio_lifecycle_and_result_formatting(self):
        messages = [
            self.request('initialize', {'protocolVersion': '2025-06-18'}),
            {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
            self.request('tools/list', request_id=2),
            self.request('ping', request_id=3),
            self.request('tools/call', {'name': 'web_search', 'arguments': {'query': 'IANA RFC 2606'}}, request_id=4),
        ]
        fake_catalog = {
            'data': [{'id': MODEL, 'supported_endpoint_types': ['anthropic']}],
            'has_more': False,
        }
        fake_reply = {
            'content': [
                {
                    'type': 'web_search_tool_result',
                    'content': [
                        {'title': 'IANA Example Domains', 'url': 'https://www.iana.org/help/example-domains'},
                        {'title': 'Duplicate', 'url': 'https://www.iana.org/help/example-domains'},
                        {'title': 'Unsafe Scheme', 'url': 'javascript:alert(1)'},
                        {'title': 'RFC 2606', 'url': 'https://www.rfc-editor.org/info/rfc2606/'},
                    ],
                },
                {'type': 'text', 'text': 'RFC 2606 reserves example.com for documentation.'},
            ]
        }
        with patch.object(engine, 'get_json', return_value=fake_catalog), \
             patch.object(ws, '_post', return_value=fake_reply) as post:
            source = io.BytesIO(('\n'.join(json.dumps(m) for m in messages) + '\n').encode('utf-8'))
            output = io.BytesIO()
            self.server.serve(source, output)
        replies = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([r['id'] for r in replies], [1, 2, 3, 4])
        self.assertEqual(replies[0]['result']['protocolVersion'], '2025-06-18')
        self.assertEqual(replies[1]['result']['tools'], [ws.TOOL])
        res = replies[3]['result']
        self.assertFalse(res['isError'])
        text = res['content'][0]['text']
        self.assertIn('IANA Example Domains', text)
        self.assertIn('https://www.iana.org/help/example-domains', text)
        self.assertIn('https://www.rfc-editor.org/info/rfc2606/', text)
        self.assertNotIn('javascript:', text)
        self.assertEqual(text.count('https://www.iana.org/help/example-domains'), 1)
        self.assertIn('RFC 2606 reserves example.com', text)
        self.assertNotIn(KEY.encode(), output.getvalue())
        post.assert_called_once_with('/v1/messages', KEY, MODEL, 'IANA RFC 2606')

    def test_device_line_authorization_and_legacy_fallback(self):
        base = 'https://aurelisapi.com/connect/demo/v1'
        meta = {
            'id': 'demo', 'base_url': base, 'device_base_url': base,
            'access': True, 'setup': {'linux': True, 'windows': True},
            'models': [{'id': MODEL, 'supported_endpoint_types': ['anthropic']}],
        }
        rows = {'data': [{'id': MODEL}], 'has_more': False}
        fetch = Mock(side_effect=[meta, rows])
        path = ws.authorized_path(DEV_KEY, MODEL, line='demo', fetch=fetch)
        self.assertEqual(path, '/connect/demo/v1/messages')

        # Missing model or unsupported endpoint is denied
        bad_fetch = Mock(return_value={'data': [{'id': 'gpt-6.3-astra', 'supported_endpoint_types': ['openai-response']}], 'has_more': False})
        with self.assertRaisesRegex(engine.SetupError, 'SEARCH_NOT_AUTHORIZED'):
            ws.authorized_path(KEY, MODEL, fetch=bad_fetch)

    def test_invalid_arguments_missing_key_and_error_redaction(self):
        self.server.dispatch(self.request('initialize', {'protocolVersion': '2025-06-18'}))
        for bad in ({}, {'query': ''}, {'query': '   '}, {'query': 'ok', 'extra': 1}, {'query': 'x' * 1001}, {'query': 123}):
            res = self.server.dispatch(self.request('tools/call', {'name': 'web_search', 'arguments': bad}))['result']
            self.assertTrue(res['isError'])
            self.assertIn('SEARCH_QUERY_REQUIRED', res['content'][0]['text'])

        # Uninitialized call rejected
        fresh = ws.Server(MODEL)
        self.assertEqual(fresh.dispatch(self.request('tools/list'))['error']['code'], -32002)

        # Missing key never makes network calls
        self.env.clear()
        with patch.object(ws, '_post') as post:
            res = self.server.dispatch(self.request('tools/call', {'name': 'web_search', 'arguments': {'query': 'test'}}))['result']
            self.assertTrue(res['isError'])
            self.assertIn('AUTH_REQUIRED', res['content'][0]['text'])
            post.assert_not_called()

        # Internal errors never leak secrets
        self.env[engine.UNIFIED_KEY_ENV] = KEY
        with patch.object(ws, 'authorized_path', side_effect=RuntimeError(f'boom {KEY}')):
            res = self.server.dispatch(self.request('tools/call', {'name': 'web_search', 'arguments': {'query': 'test'}}))['result']
            self.assertTrue(res['isError'])
            self.assertIn('SEARCH_REQUEST_FAILED', res['content'][0]['text'])
            self.assertNotIn(KEY, str(res))


if __name__ == '__main__':
    unittest.main()
