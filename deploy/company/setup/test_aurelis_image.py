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


if __name__ == '__main__':
    unittest.main()
