from contextlib import closing
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
import io
import json
from pathlib import Path
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import engine
import newmax_profile as nm
import newmax_session as nms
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


class KeepAliveTests(unittest.TestCase):
    def test_keepalive_pool_reuses_chunked_sse_and_evicts_server_closed_socket(self):
        state = {'posts': 0, 'close_after_next': False, 'seen_sessions': [], 'accepted': 0}

        class _CountingHTTPServer(HTTPServer):
            def get_request(self):
                req, addr = super().get_request()
                state['accepted'] += 1
                return req, addr

        class _KeepAliveUpstream(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get('Content-Length', '0'))
                _ = self.rfile.read(length)
                state['posts'] += 1
                state['seen_sessions'].append(self.headers.get('X-Session-Id'))
                idx = state['posts']
                c1 = f'data: turn-{idx}\n\n'.encode()
                c2 = b'data: [DONE]\n\n'
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.send_header('Transfer-Encoding', 'chunked')
                self.send_header('Connection', 'keep-alive')
                self.end_headers()
                for part in (c1, c2):
                    self.wfile.write(f'{len(part):x}\r\n'.encode() + part + b'\r\n')
                    self.wfile.flush()
                self.wfile.write(b'0\r\n\r\n')
                self.wfile.flush()
                if state['close_after_next']:
                    self.close_connection = True

        upstream_srv = _CountingHTTPServer(('127.0.0.1', 0), _KeepAliveUpstream)
        up_port = upstream_srv.server_port
        up_thread = threading.Thread(target=upstream_srv.serve_forever, args=(0.05,), daemon=True)
        up_thread.start()
        self.addCleanup(lambda: (upstream_srv.shutdown(), upstream_srv.server_close(), up_thread.join(3)))

        dialed = []

        def fake_connect(_proxy):
            conn = http.client.HTTPConnection('127.0.0.1', up_port, timeout=5)
            dialed.append(conn)
            return conn

        with patch('engine._proxy', return_value=None), \
                patch('engine._connect', side_effect=fake_connect), \
                session(KEY, MODELS) as (endpoint, token):
            def post_once(sess_id):
                client = http.client.HTTPConnection(endpoint.split('/')[2], timeout=5)
                try:
                    client.request(
                        'POST', '/v1/responses', json.dumps({'model': MODELS[0]}),
                        {'Authorization': 'Bearer ' + token, 'X-Session-Id': sess_id},
                    )
                    res = client.getresponse()
                    return res.status, res.read()
                finally:
                    client.close()

            # 3 sequential chunked SSE turns must reuse ONE upstream TCP connection.
            self.assertEqual(post_once('sess-1'), (200, b'data: turn-1\n\ndata: [DONE]\n\n'))
            self.assertEqual(post_once('sess-1'), (200, b'data: turn-2\n\ndata: [DONE]\n\n'))
            state['close_after_next'] = True
            self.assertEqual(post_once('sess-1'), (200, b'data: turn-3\n\ndata: [DONE]\n\n'))
            self.assertEqual(len(dialed), 1)
            self.assertEqual(state['accepted'], 1)

            # Give FIN a moment to arrive in OS recv buffer; pre-send liveness must evict
            # the closed socket BEFORE sending POST #4 (zero POST replay).
            time.sleep(0.05)
            state['close_after_next'] = False
            self.assertEqual(post_once('sess-1'), (200, b'data: turn-4\n\ndata: [DONE]\n\n'))
            self.assertEqual(len(dialed), 2)
            self.assertEqual(state['accepted'], 2)
            self.assertEqual(state['posts'], 4)
            self.assertEqual(state['seen_sessions'], ['sess-1'] * 4)

    def test_large_upload_avoids_keepalive_close_race_without_replay(self):
        received = []

        class Origin(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers['Content-Length'])
                received.append((self.client_address, len(self.rfile.read(length))))
                # A live socket at checkout can still disappear on the second POST.
                if getattr(self, 'used', False) or self.headers.get('X-Session-Id') == 'drop':
                    self.close_connection = True
                    return
                self.used = True
                self.send_response(200)
                self.send_header('Content-Length', '0')
                self.end_headers()

        with ThreadingHTTPServer(('127.0.0.1', 0), Origin) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            def dial(proxy):
                return http.client.HTTPConnection(*server.server_address, timeout=5)
            try:
                with patch('engine._proxy', return_value=None), patch('engine._connect', side_effect=dial), \
                        session(KEY, MODELS) as (endpoint, token):
                    sizes = [128, 5 << 20, 27 << 20, 4 << 20]
                    for i, size in enumerate(sizes):
                        body = json.dumps({'model': MODELS[0]}).encode().ljust(size)
                        with closing(http.client.HTTPConnection(endpoint.split('/')[2], timeout=10)) as client:
                            client.request('POST', '/v1/responses', body, {
                                'Authorization': 'Bearer ' + token, 'X-Session-Id': 'drop' if i == 3 else 'ok'})
                            response = client.getresponse()
                            response.read()
                            self.assertEqual(response.status, 502 if i == 3 else 200, size)
                    self.assertEqual([n for _, n in received], sizes)
                    self.assertEqual(len({addr for addr, _ in received}), 4)
            finally:
                server.shutdown()

    def test_pool_ttl_proxy_dict_key_and_no_post_replay(self):
        fake_now = [100.0]
        pool = nms._UpstreamPool(idle_ttl=30.0, max_idle=2, clock=lambda: fake_now[0])
        p_auth = ('127.0.0.1', 7897, {'Proxy-Authorization': 'Basic abc'})
        p_direct = None

        c1, c2 = MagicMock(), MagicMock()
        c1.sock._closed = False
        c2.sock._closed = False
        pool.release(p_auth, c1)
        pool.release(p_direct, c2)

        got1, reused1 = pool.acquire(p_auth)
        self.assertIs(got1, c1)
        self.assertTrue(reused1)

        # Advance past TTL -> c2 must be evicted and freshly dialed instead of reused.
        fake_now[0] = 135.0
        fresh = MagicMock()
        with patch('engine.connect_for_post', return_value=fresh) as dial:
            got2, reused2 = pool.acquire(p_direct)
            self.assertIs(got2, fresh)
            self.assertFalse(reused2)
            dial.assert_called_once_with(nms.UPSTREAM_RESPONSE_TIMEOUT, proxy=p_direct)
        c2.close.assert_called_once()
        pool.close_all()

        # Verify failed POST is NEVER retried after request() begins.
        with patch('engine._proxy', return_value=None), \
                patch('engine._connect') as connect, \
                session(KEY, MODELS) as (endpoint, token):
            upstream = connect.return_value
            upstream.request.side_effect = http.client.RemoteDisconnected('closed')
            client = http.client.HTTPConnection(endpoint.split('/')[2], timeout=3)
            try:
                client.request('POST', '/v1/responses', json.dumps({'model': MODELS[0]}),
                               {'Authorization': 'Bearer ' + token})
                self.assertEqual(client.getresponse().status, 502)
            finally:
                client.close()
            self.assertEqual(connect.call_count, 1)
            self.assertEqual(upstream.request.call_count, 1)


class DirectIPv4FirstTests(unittest.TestCase):
    def test_ipv4_first_order_and_ipv6_fallback(self):
        v6 = (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('2606:4700::1', 443, 0, 0))
        v4 = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('104.21.68.134', 443))

        # Case 1: getaddrinfo returns IPv6 first, IPv4 second -> IPv4 must be attempted first.
        attempted = []

        class _FakeSock:
            def __init__(self, af, *_):
                self.af = af
                self.closed = False

            def settimeout(self, _t):
                pass

            def setsockopt(self, *_):
                pass

            def connect(self, sa):
                attempted.append((self.af, sa))

            def close(self):
                self.closed = True

        ctx = MagicMock()
        ctx.wrap_socket.side_effect = lambda s, server_hostname=None: (s, server_hostname)
        conn = engine._IPv4FirstHTTPSConnection('aurelisapi.com', timeout=10, context=ctx)
        with patch('engine.socket.getaddrinfo', return_value=[v6, v4]), \
                patch('engine.socket.socket', side_effect=_FakeSock):
            conn.connect()
        self.assertEqual(attempted, [(socket.AF_INET, ('104.21.68.134', 443))])
        self.assertEqual(conn.sock[1], 'aurelisapi.com')

        # Case 2: IPv4 unreachable -> automatically falls back to IPv6 with strict SNI.
        attempted.clear()

        class _FallbackSock(_FakeSock):
            def connect(self, sa):
                attempted.append((self.af, sa))
                if self.af == socket.AF_INET:
                    raise OSError('network unreachable')

        conn2 = engine._IPv4FirstHTTPSConnection('aurelisapi.com', timeout=10, context=ctx)
        with patch('engine.socket.getaddrinfo', return_value=[v6, v4]), \
                patch('engine.socket.socket', side_effect=_FallbackSock):
            conn2.connect()
        self.assertEqual(attempted, [
            (socket.AF_INET, ('104.21.68.134', 443)),
            (socket.AF_INET6, ('2606:4700::1', 443, 0, 0)),
        ])
        self.assertEqual(conn2.sock[1], 'aurelisapi.com')

    def test_connect_for_post_retries_tls_setup_only_and_raises_response_timeout(self):
        c1, c2 = MagicMock(), MagicMock()
        c1.connect.side_effect = TimeoutError('tls handshake stall')
        with patch('engine._connect', side_effect=[c1, c2]) as dial:
            got = engine.connect_for_post(600, proxy=None)
        self.assertIs(got, c2)
        self.assertEqual(dial.call_count, 2)
        c1.close.assert_called_once()
        c2.sock.settimeout.assert_called_once_with(600)
