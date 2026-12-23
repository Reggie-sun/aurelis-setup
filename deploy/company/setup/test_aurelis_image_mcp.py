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


if __name__ == '__main__':
    unittest.main()
