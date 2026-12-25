"""Offline stdio and authorization checks for the Codex image tool."""
import io
import json
import os
from pathlib import Path, PureWindowsPath
import tempfile
import unittest
from unittest.mock import Mock, patch

import aurelis_image_mcp as mcp
import engine
from test_aurelis_image import KEY, png


class MCPTests(unittest.TestCase):
    def setUp(self):
        self.workspace = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='AURELIS image ')))
        self.server = mcp.Server(self.workspace, 'test')
        self.env = self.enterContext(patch.dict(os.environ, {engine.variable('test'): KEY}, clear=True))
        self.generate = self.enterContext(patch.object(mcp.aurelis_image, 'generate'))

    def request(self, method, params=None, request_id=1):
        return {'jsonrpc': '2.0', 'id': request_id, 'method': method, 'params': params or {}}

    def init(self):
        return self.server.dispatch(self.request('initialize', {'protocolVersion': '2025-03-26'}))

    def call(self, arguments):
        return self.server.dispatch(self.request('tools/call', {'name': 'generate_image', 'arguments': arguments}))

    def test_stdio_lifecycle(self):
        messages = [
            self.request('initialize', {'protocolVersion': '2025-03-26'}),
            {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
            self.request('tools/list', request_id=2),
            self.request('ping', request_id=3),
            self.request('tools/call', {'name': 'generate_image', 'arguments': {'prompt': '画一张图'}}, request_id=4),
        ]
        relative = 'output/gpt-image-fixture.png'
        def write_image(*_args, **_kwargs):
            file = self.workspace / relative
            file.parent.mkdir()
            file.write_bytes(png())
            return relative
        self.generate.side_effect = write_image
        source = io.BytesIO(('\n'.join(json.dumps(message, ensure_ascii=False) for message in messages) + '\n').encode('utf-8'))
        output = io.BytesIO()
        self.server.serve(source, output)
        replies = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([reply['id'] for reply in replies], [1, 2, 3, 4])
        self.assertEqual(replies[0]['result']['protocolVersion'], '2025-03-26')
        self.assertEqual(replies[1]['result']['tools'], [mcp.TOOL])
        result = replies[3]['result']
        self.assertFalse(result['isError'])
        self.assertIn(mcp.markdown(self.workspace / relative), result['content'][0]['text'])
        self.assertEqual((self.workspace / relative).read_bytes(), png())
        self.assertNotIn(KEY.encode(), output.getvalue())
        self.generate.assert_called_once_with(self.workspace, KEY, 'gpt-image-2', '画一张图', line='test')

    def test_windows_markdown(self):
        path = PureWindowsPath('C:/Users/Test User/output/image (1).png')
        self.assertEqual(mcp.markdown(path), '![AURELIS generated image](<C:/Users/Test User/output/image (1).png>)\n\n[Open original PNG](<C:/Users/Test User/output/image (1).png>)')

    def test_invalid_arguments_and_notification_do_not_generate(self):
        self.init()
        for args in ({}, {'prompt': ''}, {'prompt': 'draw', 'workspace': '/etc'}, {'prompt': 'draw', 'model': 'other'}, {'prompt': 2}):
            self.assertTrue(self.call(args)['result']['isError'])
        notification = self.request('tools/call', {'name': 'generate_image', 'arguments': {'prompt': 'draw'}})
        del notification['id']
        self.assertIsNone(self.server.dispatch(notification))
        self.generate.assert_not_called()

    def test_missing_key_never_generates(self):
        self.init()
        self.env.clear()
        result = self.call({'prompt': 'draw'})['result']
        self.assertTrue(result['isError'])
        self.assertIn('AUTH_REQUIRED', result['content'][0]['text'])
        self.generate.assert_not_called()

    def test_tool_failure_no_retry_or_secret(self):
        self.init()
        for exc in (engine.SetupError('IMAGE_NOT_AUTHORIZED'), RuntimeError(KEY)):
            self.generate.reset_mock(side_effect=True)
            self.generate.side_effect = exc
            result = self.call({'prompt': 'draw'})['result']
            self.assertTrue(result['isError'])
            self.assertIn('Do not retry', result['content'][0]['text'])
            self.assertNotIn(KEY, str(result))
            self.generate.assert_called_once()

    def test_duplicate_and_ambiguous_result_are_not_replayed(self):
        self.init()
        self.generate.side_effect = engine.SetupError('IMAGE_REQUEST_UNCERTAIN')
        self.assertTrue(self.call({'prompt':'duck'})['result']['isError'])
        self.assertIn('error', self.call({'prompt':'duck'}))
        again = self.request('tools/call', {'name':'generate_image','arguments':{'prompt':'duck'}}, 8)
        self.assertTrue(self.server.dispatch(again)['result']['isError'])
        self.generate.assert_called_once()

    @unittest.skipIf(os.name == 'nt', 'Linux private reader')
    def test_handoff_reader_requires_private_regular_executable(self):
        executable = self.workspace / 'original'
        executable.touch(mode=0o700)
        reader = self.workspace / 'read-key'
        argv = ['mcp', '--workspace', str(self.workspace), '--reader', str(reader)]
        with (patch.object(mcp.sys, 'argv', argv), patch.object(mcp.Server, 'serve') as serve,
              patch.object(mcp.sys, 'stderr', io.StringIO())):
            reader.symlink_to(executable)
            with self.assertRaises(SystemExit):
                mcp.main()
            reader.unlink()
            reader.touch()
            for mode in (0o755, 0o600):
                reader.chmod(mode)
                with self.assertRaises(SystemExit):
                    mcp.main()
            serve.assert_not_called()
            reader.chmod(0o700)
            self.assertEqual(mcp.main(), 0)
            serve.assert_called_once()

    def test_reader_uses_only_verified_child_output(self):
        reader = Path('/example/reader.exe')
        with patch.object(mcp.subprocess, 'run', return_value=Mock(stdout=(KEY + '\r\n').encode())) as run:
            self.assertEqual(mcp.credential('test', reader), KEY)
            self.assertEqual(run.call_args.args[0], [str(reader)])
            self.assertTrue(run.call_args.kwargs['check'])
        with patch.object(mcp.subprocess, 'run', side_effect=OSError(KEY)):
            with self.assertRaisesRegex(engine.SetupError, '^AUTH_REQUIRED$'):
                mcp.credential('test', reader)

    def test_unified_environment_and_invalid_request(self):
        self.env[engine.UNIFIED_KEY_ENV] = KEY
        self.assertEqual(mcp.credential(None), KEY)
        output = io.BytesIO()
        self.server.serve(io.BytesIO(b'not json\n'), output)
        self.assertEqual(json.loads(output.getvalue())['error']['code'], -32700)
        self.assertEqual(self.call({'prompt': 'draw'})['error']['code'], -32002)
        self.generate.assert_not_called()
        # Default (Codex/WorkBuddy) server does not expose MCP App resources
        self.init()
        self.assertEqual(self.server.dispatch(self.request('resources/list', request_id=9))['error']['code'], -32601)

    def test_batch_prompts_run_in_parallel_and_suppress_present_files(self):
        import threading
        self.init()
        barrier = threading.Barrier(3, timeout=3.0)
        active = 0
        peak = 0
        lock = threading.Lock()

        def fake_gen(workspace, key, model, prompt, *, line=None):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            barrier.wait()
            try:
                idx = {'p1': '1', 'p2': '2', 'p3': '3'}[prompt]
                return f'output/gpt-image-{idx * 24}.png'
            finally:
                with lock:
                    active -= 1

        self.generate.side_effect = fake_gen
        reply = self.call({'prompts': ['p1', 'p2', 'p3']})
        result = reply['result']
        self.assertFalse(result['isError'])
        self.assertEqual(peak, 3)
        text = result['content'][0]['text']
        self.assertIn('3 of 3 images saved successfully', text)
        self.assertIn('Do not call present_files', text)
        pos1 = text.index('gpt-image-' + '1' * 24 + '.png')
        pos2 = text.index('gpt-image-' + '2' * 24 + '.png')
        pos3 = text.index('gpt-image-' + '3' * 24 + '.png')
        self.assertLess(pos1, pos2)
        self.assertLess(pos2, pos3)

    def test_batch_prompts_validation_partial_failure_and_uncertain_dedupe(self):
        self.init()
        for bad in (
            {'prompts': []},
            {'prompts': ['']},
            {'prompts': ['a', 'b', 'c', 'd', 'e']},
            {'prompts': [123]},
            {'prompt': 'a', 'prompts': ['b']},
        ):
            self.assertTrue(self.call(bad)['result']['isError'], bad)
        self.generate.assert_not_called()

        def partial_gen(workspace, key, model, prompt, *, line=None):
            if prompt == 'bad-uncertain':
                raise engine.SetupError('IMAGE_REQUEST_UNCERTAIN')
            return f'output/gpt-image-{prompt[:1] * 24}.png'

        self.generate.side_effect = partial_gen
        r1 = self.server.dispatch(self.request(
            'tools/call', {'name': 'generate_image', 'arguments': {'prompts': ['alpha', 'bad-uncertain', 'beta']}}, 10
        ))['result']
        self.assertFalse(r1['isError'])
        t1 = r1['content'][0]['text']
        self.assertIn('2 of 3 images saved successfully', t1)
        self.assertIn('Image 2 (failed)', t1)
        self.assertIn('IMAGE_REQUEST_UNCERTAIN', t1)
        self.assertEqual(self.generate.call_count, 3)

        r2 = self.server.dispatch(self.request(
            'tools/call', {'name': 'generate_image', 'arguments': {'prompt': 'bad-uncertain'}}, 11
        ))['result']
        self.assertTrue(r2['isError'])
        self.assertEqual(self.generate.call_count, 3)

        r3 = self.server.dispatch(self.request(
            'tools/call', {'name': 'generate_image', 'arguments': {'prompts': ['bad-uncertain', 'gamma']}}, 12
        ))['result']
        self.assertFalse(r3['isError'])
        self.assertIn('1 of 2 images saved successfully', r3['content'][0]['text'])
        self.assertEqual(self.generate.call_count, 4)

    def test_stdio_serve_dispatches_concurrent_tool_calls_in_parallel(self):
        import threading
        barrier = threading.Barrier(2, timeout=3.0)

        def concurrent_gen(workspace, key, model, prompt, *, line=None):
            barrier.wait()
            return f'output/gpt-image-{prompt[:1] * 24}.png'

        self.generate.side_effect = concurrent_gen
        messages = [
            self.request('initialize', {'protocolVersion': '2025-03-26'}, request_id=1),
            self.request('tools/call', {'name': 'generate_image', 'arguments': {'prompt': 'a-call'}}, request_id=2),
            self.request('tools/call', {'name': 'generate_image', 'arguments': {'prompt': 'b-call'}}, request_id=3),
        ]
        source = io.BytesIO(('\n'.join(json.dumps(m) for m in messages) + '\n').encode('utf-8'))
        output = io.BytesIO()
        self.server.serve(source, output)
        replies = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(len(replies), 3)
        self.assertEqual(replies[0]['id'], 1)
        self.assertEqual({replies[1]['id'], replies[2]['id']}, {2, 3})
        for rep in replies[1:]:
            self.assertFalse(rep['result']['isError'])
            self.assertIn('Do not call present_files', rep['result']['content'][0]['text'])

    def test_claude_desktop_mcp_app_preview_and_resources(self):
        import base64
        cd_server = mcp.Server(self.workspace, 'test', claude_desktop=True)
        relative = 'output/gpt-image-cd.png'
        raw_png = png()

        def write_image(*_args, **_kwargs):
            file = self.workspace / relative
            file.parent.mkdir(exist_ok=True)
            file.write_bytes(raw_png)
            return relative

        self.generate.side_effect = write_image
        messages = [
            self.request('initialize', {'protocolVersion': '2025-03-26'}, request_id=1),
            self.request('tools/list', request_id=2),
            self.request('resources/list', request_id=3),
            self.request('resources/read', {'uri': mcp.PREVIEW_RESOURCE_URI}, request_id=4),
            self.request('resources/read', {'uri': 'ui://aurelis-image/other.html'}, request_id=5),
            self.request('tools/call', {'name': 'generate_image', 'arguments': {'prompt': 'blue mountain'}}, request_id=6),
        ]
        source = io.BytesIO(('\n'.join(json.dumps(m) for m in messages) + '\n').encode('utf-8'))
        output = io.BytesIO()
        cd_server.serve(source, output)
        replies = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([r['id'] for r in replies], [1, 2, 3, 4, 5, 6])

        self.assertIn('resources', replies[0]['result']['capabilities'])
        tool = replies[1]['result']['tools'][0]
        self.assertEqual(tool['_meta']['ui']['resourceUri'], mcp.PREVIEW_RESOURCE_URI)
        self.assertEqual(tool['_meta']['ui/resourceUri'], mcp.PREVIEW_RESOURCE_URI)
        self.assertNotIn('prompts', tool['inputSchema']['properties'])
        res = replies[2]['result']['resources'][0]
        self.assertEqual(res['uri'], mcp.PREVIEW_RESOURCE_URI)
        self.assertEqual(res['mimeType'], mcp.PREVIEW_MIME_TYPE)
        content_item = replies[3]['result']['contents'][0]
        self.assertEqual(content_item['mimeType'], mcp.PREVIEW_MIME_TYPE)
        self.assertIn('ui/notifications/tool-result', content_item['text'])
        self.assertNotIn('http://', content_item['text'])
        self.assertNotIn('https://', content_item['text'])
        self.assertEqual(replies[4]['error']['code'], -32002)

        call_res = replies[5]['result']
        self.assertFalse(call_res['isError'])
        text = call_res['content'][0]['text']
        self.assertNotIn('![AURELIS generated image]', text)
        self.assertNotIn('data:image/', text)
        self.assertIn((self.workspace / relative).as_posix(), text)
        self.assertIn('do NOT call present_files', text)
        sc = call_res['structuredContent']
        self.assertEqual(sc['savedPath'], (self.workspace / relative).as_posix())
        self.assertEqual(sc['filename'], 'gpt-image-cd.png')
        self.assertEqual(sc['width'], 1)
        self.assertEqual(sc['height'], 1)
        self.assertEqual(sc['bytes'], len(raw_png))
        self.assertNotIn('dataUrl', sc)
        meta_img = call_res['_meta']['aurelisImage']
        self.assertEqual(meta_img['mimeType'], 'image/png')
        self.assertEqual(
            meta_img['dataUrl'],
            'data:image/png;base64,' + base64.b64encode(raw_png).decode('ascii'),
        )
        self.assertNotIn(KEY.encode(), output.getvalue())

    def test_claude_desktop_oversized_png_omits_inline_data_url_gracefully(self):
        cd_server = mcp.Server(self.workspace, 'test', claude_desktop=True)
        cd_server.dispatch(self.request('initialize', {'protocolVersion': '2025-03-26'}, request_id=1))
        relative = 'output/gpt-image-big.png'

        def write_image(*_args, **_kwargs):
            file = self.workspace / relative
            file.parent.mkdir(exist_ok=True)
            file.write_bytes(png())
            return relative

        self.generate.side_effect = write_image
        with patch.object(mcp, 'MAX_INLINE_PREVIEW_BYTES', 4):
            reply = cd_server.dispatch(
                self.request('tools/call', {'name': 'generate_image', 'arguments': {'prompt': 'huge'}}, request_id=2)
            )['result']
        self.assertFalse(reply['isError'])
        self.assertNotIn('dataUrl', reply['_meta']['aurelisImage'])
        self.assertEqual(reply['structuredContent']['filename'], 'gpt-image-big.png')


if __name__ == '__main__':
    unittest.main()
