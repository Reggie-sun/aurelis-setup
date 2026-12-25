"""Offline GPT Image authorization, transport and file delivery fixtures."""
import base64
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch
import zlib

import aurelis_image as image
import engine

KEY = 'ar-line-test-' + '0' * 32
MODEL = 'gpt-image-2'
ROW = {'id': MODEL, 'supported_endpoint_types': ['image-generation']}


def png():
    def chunk(kind, payload):
        return struct.pack('>I', len(payload)) + kind + payload + struct.pack('>I', zlib.crc32(kind + payload))
    return (b'\x89PNG\r\n\x1a\n'
            + chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(b'\x00\xff\x00\x00'))
            + chunk(b'IEND', b''))


class ImageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.fetch = self.enterContext(patch.object(engine, 'get_json', return_value={'data': [ROW]}))
        self.conn = Mock()
        self.response = self.conn.getresponse.return_value
        self.response.status = 200
        self.response.read.return_value = json.dumps({'data': [{'b64_json': base64.b64encode(png()).decode()}]}).encode()
        self.enterContext(patch.object(engine, '_connect', return_value=self.conn))
        self.enterContext(patch.object(engine, '_proxy', return_value=None))

    def generate(self, **kwargs):
        return image.generate(self.root, KEY, MODEL, 'draw a pixel', **kwargs)

    def test_authorized_png_delivery(self):
        relative = self.generate()
        self.assertTrue(relative.startswith('output/gpt-image-'))
        self.assertEqual((self.root / relative).read_bytes(), png())
        self.fetch.assert_called_once_with('/v1/models', KEY)
        self.conn.request.assert_called_once()
        args, kwargs = self.conn.request.call_args
        self.assertEqual(args, ('POST', '/v1/images/generations'))
        self.assertEqual(json.loads(kwargs['body'])['model'], MODEL)
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer ' + KEY)

    def test_missing_explicit_capability_never_posts(self):
        for rows in ([], [{'id': MODEL}], [ROW, ROW], [{'id': MODEL, 'supported_endpoint_types': ['openai-response']}]):
            self.fetch.return_value = {'data': rows}
            with self.assertRaisesRegex(engine.SetupError, 'IMAGE_NOT_AUTHORIZED'):
                self.generate()
        self.conn.request.assert_not_called()

    def test_legacy_matching_public_route(self):
        base = 'https://aurelisapi.com/connect/test/v1'
        self.fetch.side_effect = [dict(id='test', access=True, base_url=base, device_base_url=base,
                                      setup=dict(windows=True, linux=True), models=[ROW]),
                                  {'data': [{'id': MODEL}]}]
        self.generate(line='test')
        self.assertEqual(self.conn.request.call_args.args, ('POST', '/connect/test/v1/images/generations'))
        self.assertEqual(self.fetch.call_args_list[-1].args, ('/connect/test/v1/models', KEY))

    def test_handshake_timeout_before_generation(self):
        self.conn.connect.side_effect = TimeoutError()
        with self.assertRaisesRegex(engine.SetupError, 'NETWORK'):
            self.generate()
        self.assertEqual(self.conn.connect.call_count, 2)
        self.conn.request.assert_not_called()

    def test_redirect_and_timeout_no_retry(self):
        self.response.status = 302
        with self.assertRaisesRegex(engine.SetupError, 'NETWORK_INTERCEPTED'):
            self.generate()
        self.conn.request.assert_called_once()
        self.conn.reset_mock()
        self.conn.getresponse.side_effect = TimeoutError()
        with self.assertRaisesRegex(engine.SetupError, 'IMAGE_REQUEST_UNCERTAIN'):
            self.generate()
        self.conn.request.assert_called_once()

    def test_bad_response_and_existing_file(self):
        for data in (b'<svg/>', png()[:-1], png()[:-5] + b'error', b'\x89PNG\r\n\x1a\n'):
            self.response.read.return_value = json.dumps({'data': [{'b64_json': base64.b64encode(data).decode()}]}).encode()
            with self.assertRaisesRegex(engine.SetupError, 'IMAGE_RESPONSE_INVALID'):
                self.generate()
        self.assertEqual(list((self.root / 'output').iterdir()), [])
        self.response.read.return_value = json.dumps({'data': [{'b64_json': base64.b64encode(png()).decode()}]}).encode()
        with patch.object(image.secrets, 'token_hex', return_value='existing'):
            target = self.root / 'output/gpt-image-existing.png'
            target.write_bytes(b'preserve')
            with self.assertRaisesRegex(engine.SetupError, 'IMAGE_SAVE_FAILED'):
                self.generate()
            self.assertEqual(target.read_bytes(), b'preserve')

    def test_symlink_rejected_before_billing(self):
        outside = self.root / 'other'
        outside.mkdir()
        try:
            (self.root / 'output').symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest('symlinks unavailable on this system')
        with self.assertRaisesRegex(engine.SetupError, 'IMAGE_OUTPUT_UNSAFE'):
            self.generate()
        self.conn.request.assert_not_called()

    def test_reuse_session_keepalive_single_flight_and_auth_invalidation(self):
        import http.client
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        from concurrent.futures import ThreadPoolExecutor

        png_b64 = base64.b64encode(png()).decode('ascii')
        state = {'conns': 0, 'models_gets': 0, 'image_posts': 0, 'fail_post_401': False}
        lock = threading.Lock()
        first_get_entered = threading.Event()
        release_first_get = threading.Event()

        class KeepAliveOrigin(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def setup(self):
                super().setup()
                with lock:
                    state['conns'] += 1

            def do_GET(self):
                with lock:
                    state['models_gets'] += 1
                    count = state['models_gets']
                if count == 1:
                    first_get_entered.set()
                    release_first_get.wait(2.0)
                body = json.dumps({'data': [ROW]}).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Connection', 'keep-alive')
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()

            def do_POST(self):
                size = int(self.headers.get('Content-Length', '0'))
                self.rfile.read(size)
                with lock:
                    state['image_posts'] += 1
                    fail_401 = state['fail_post_401']
                if fail_401:
                    body = b'{"error":{"message":"revoked"}}'
                    self.send_response(401)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.send_header('Connection', 'keep-alive')
                    self.end_headers()
                    self.wfile.write(body)
                    self.wfile.flush()
                    return
                body = json.dumps({'data': [{'b64_json': png_b64}]}).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Connection', 'keep-alive')
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()

        server = ThreadingHTTPServer(('127.0.0.1', 0), KeepAliveOrigin)
        srv_thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        srv_thread.start()
        port = server.server_port

        def local_connect(_proxy):
            return http.client.HTTPConnection('127.0.0.1', port, timeout=10)

        # Unpatch setUp's engine.get_json mock so ReuseSession uses its own pooled fetch_json.
        sess = image.ReuseSession(auth_ttl=60.0, idle_ttl=90.0, max_idle=4)
        try:
            with patch.object(engine, 'get_json', image._ORIG_GET_JSON), patch.object(engine, '_connect', side_effect=local_connect):
                def run_one(idx):
                    with image.use_session(sess):
                        return image.generate(self.root, KEY, MODEL, f'prompt {idx}')

                with ThreadPoolExecutor(max_workers=3) as pool:
                    futs = [pool.submit(run_one, i) for i in range(3)]
                    self.assertTrue(first_get_entered.wait(2.0))
                    release_first_get.set()
                    paths = [f.result() for f in futs]

                self.assertEqual(len(paths), 3)
                # Single-flight + cache: 3 concurrent calls triggered only ONE GET /v1/models!
                self.assertEqual(state['models_gets'], 1)
                self.assertEqual(state['image_posts'], 3)
                conns_after_batch = state['conns']
                self.assertLessEqual(conns_after_batch, 3)

                # Sequential 4th call hits auth cache and reuses an idle Keep-Alive socket (0 new conns).
                p4 = run_one(4)
                self.assertTrue(p4.startswith('output/gpt-image-'))
                self.assertEqual(state['models_gets'], 1)
                self.assertEqual(state['image_posts'], 4)
                self.assertEqual(state['conns'], conns_after_batch)

                # A 401 from POST invalidates the auth cache so the next call re-checks /v1/models.
                state['fail_post_401'] = True
                with self.assertRaisesRegex(engine.SetupError, 'AUTH_DENIED'):
                    run_one(5)
                state['fail_post_401'] = False
                p6 = run_one(6)
                self.assertTrue(p6.startswith('output/gpt-image-'))
                self.assertEqual(state['models_gets'], 2)
        finally:
            sess.close()
            server.shutdown()
            srv_thread.join(timeout=3)
            server.server_close()


if __name__ == '__main__':
    unittest.main()
