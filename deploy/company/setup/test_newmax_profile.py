from contextlib import closing
import http.client
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

import newmax_profile as nm
from newmax_session import response_path, session

KEY = 'synthetic-aurelis-test-only'
MODELS = ['gpt-6.2-sol', nm.DEFAULT, 'qwen/qwen4-max']


class ProfileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / 'newmax'

    def load(self):
        with closing(sqlite3.connect(self.root / 'data/newmax.db')) as db:
            return json.loads(db.execute("SELECT value FROM settings WHERE key='app'").fetchone()[0])

    def test_lifecycle(self):
        done = threading.Event()
        proc = MagicMock()
        proc.wait.side_effect = lambda: done.wait(5)
        with patch('newmax_profile.subprocess.Popen', return_value=proc) as start:
            try:
                nm.launch('/test', self.root, nm.UNIFIED_BASE, KEY, MODELS,
                          {'AURELIS_API_KEY': KEY, 'NEWMAX_DEBUG_PORT': '99', 'NODE_OPTIONS': 'bad'})
                self.assertNotIn(KEY, str(start.call_args))
                self.assertNotIn('NEWMAX_DEBUG_PORT', start.call_args.kwargs['env'])
                app = self.load()
                self.assertNotIn(KEY, str(app))
                self.assertEqual(app['model'], nm.DEFAULT)
                self.assertEqual(app['providers'][0]['models'], [nm.DEFAULT, MODELS[0], MODELS[2]])
                with self.assertRaises(nm.SetupError):
                    nm.cleanup(self.root)
                with self.assertRaises(nm.SetupError):
                    nm.launch('/test', self.root, nm.UNIFIED_BASE, KEY, MODELS, {})
                self.assertEqual(start.call_count, 1)
            finally:
                done.set()
                for t in threading.enumerate():
                    if t.name == 'newmax-session':
                        t.join(3)
        self.assertFalse(self.load()['providers'][0]['apiKey'])
        nm.cleanup(self.root)
        self.assertEqual(self.load()['providers'], [])

    def test_refresh_preserves_other_providers_and_model(self):
        other = {'id': 'mine', 'enabled': True}
        app = {'providers': [other], 'custom': 'untouched'}
        nm._settings(app, MODELS, 'local', 'test')
        app['model'] = MODELS[-1]
        nm._settings(app, MODELS, 'local', 'test')
        self.assertEqual(app['providers'][0]['models'][0], MODELS[-1])
        nm._settings(app, MODELS[:2], 'local', 'test')
        self.assertEqual(app['model'], nm.DEFAULT)
        nm._settings(app, None, None, None)
        self.assertEqual(app['providers'], [other])
        self.assertEqual(app['custom'], 'untouched')

    def test_reject_bad_routes_and_files(self):
        for base, models in [('https://example.org/v1', MODELS), (nm.UNIFIED_BASE, []),
                             (nm.UNIFIED_BASE, ['unsafe\n'])]:
            with self.assertRaises(nm.SetupError):
                nm.launch('/test', self.root, base, KEY, models, {})
        self.assertFalse(self.root.exists())
        (self.root / 'data').mkdir(parents=True)
        db = self.root / 'data/newmax.db'
        db.write_bytes(b'invalid database' * 60)
        with self.assertRaises(nm.SetupError):
            nm.cleanup(self.root)
        self.assertEqual(db.read_bytes(), b'invalid database' * 60)

    def test_no_launch_no_session_secret(self):
        with patch('newmax_profile.subprocess.Popen', side_effect=OSError):
            with self.assertRaises(nm.SetupError):
                nm.launch('/test', self.root, nm.UNIFIED_BASE, KEY, MODELS, {})
        self.assertFalse(self.load()['providers'][0]['apiKey'])
        nm.cleanup(self.root)


class SessionTests(unittest.TestCase):
    def test_scoped_request_and_stream(self):
        with patch('engine._connect') as connect, session(KEY, MODELS) as (endpoint, token):
            def send(path, auth, model):
                client = http.client.HTTPConnection(endpoint.split('/')[2], timeout=3)
                client.request('POST', path, json.dumps({'model': model}), {'Authorization': 'Bearer '+auth})
                response = client.getresponse()
                return response.status, response.read()
            self.assertEqual(send('/v1/responses', 'invalid', MODELS[0])[0], 401)
            self.assertEqual(send('/v1/responses', token, 'other')[0], 400)
            self.assertEqual(send('/v1/admin', token, MODELS[0])[0], 404)
            connect.assert_not_called()
            upstream = connect.return_value
            reply = upstream.getresponse.return_value.__enter__.return_value
            reply.status = 200
            reply.getheader.return_value = None
            reply.read1.side_effect = io.BytesIO(b'data: hello\n\ndata: [DONE]\n\n').read1
            self.assertEqual(send('/v1/responses', token, MODELS[0]), (200, b'data: hello\n\ndata: [DONE]\n\n'))
            self.assertEqual(upstream.request.call_count, 1)
            self.assertEqual(upstream.request.call_args.args[3]['Authorization'], 'Bearer '+KEY)
        with self.assertRaises(OSError):
            send('/v1/responses', token, MODELS[0])


    def test_direct_request_fixes_route_and_never_retries(self):
        key = 'ar-line-tenant-' + '0' * 32
        base = 'https://aurelisapi.com/connect/tenant/v1'
        with patch('engine._connect') as connect, session(key, MODELS, base=base, line='tenant') as (endpoint, token):
            with closing(http.client.HTTPConnection(endpoint.split('/')[2], timeout=3)) as client:
                upstream = connect.return_value
                upstream.request.side_effect = OSError('unavailable')
                client.request('POST', '/v1/responses', json.dumps({'model': MODELS[0]}),
                               {'Authorization': 'Bearer ' + token})
                self.assertEqual(client.getresponse().status, 502)
                self.assertEqual(upstream.request.call_count, 1)
                self.assertEqual(upstream.request.call_args.args[1], '/connect/tenant/v1/responses')
                self.assertEqual(upstream.request.call_args.args[3]['Authorization'], 'Bearer ' + key)
        for untrusted, line in [(base+'?x=1', 'tenant'), (base, None),
                                (base, 'other'), ('https://example.org/connect/tenant/v1', 'tenant'),
                                ('https://aurelisapi.com/connect/../v1', 'tenant')]:
            with self.assertRaises(nm.SetupError):
                response_path(untrusted, key, line)


class HandshakeTests(unittest.TestCase):
    def test_same_route_before_post_only(self):
        import engine
        first, second = MagicMock(), MagicMock()
        first.connect.side_effect = TimeoutError()
        with patch('engine._proxy', return_value='same') as proxy, patch(
                'engine._connect', side_effect=[first, second]) as factory:
            with closing(engine.connect_for_post(600)) as conn:
                self.assertIs(conn, second)
                conn.sock.settimeout.assert_called_once_with(600)
        proxy.assert_called_once()
        self.assertEqual([c.args for c in factory.call_args_list], [('same',), ('same',)])
        for c in (first, second):
            c.request.assert_not_called()
            c.close.assert_called_once()

    def test_handshake_failure_limits_and_certificates(self):
        import engine, ssl
        for error, attempts in [(TimeoutError(), 2), (ssl.SSLCertVerificationError(), 1)]:
            with patch('engine._connect') as factory:
                conn = factory.return_value
                conn.connect.side_effect = error
                with self.assertRaises(type(error)):
                    engine.connect_for_post(600)
                self.assertEqual(conn.connect.call_count, attempts)
                self.assertEqual(conn.close.call_count, attempts)
                conn.request.assert_not_called()
