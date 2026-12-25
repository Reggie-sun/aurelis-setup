"""Pre-request failover and catalog error classification. No live requests."""
import socket
import ssl
import unittest
from unittest.mock import MagicMock, patch

import engine
import repair


class HandshakeTests(unittest.TestCase):
    def setUp(self):
        self.ip4 = ('192.0.2.1', 443)
        self.ip6 = ('2001:db8::1', 443, 0, 0)
        addresses = [(socket.AF_INET6, socket.SOCK_STREAM, 6, '', self.ip6),
                     (socket.AF_INET, socket.SOCK_STREAM, 6, '', self.ip4)]
        self.enterContext(patch('engine.socket.getaddrinfo', return_value=addresses))
        self.first, self.second, self.tls = MagicMock(), MagicMock(), MagicMock()
        self.socket = self.enterContext(patch('engine.socket.socket', side_effect=[self.first, self.second]))
        self.context = self.enterContext(patch('engine.tls_context')).return_value
        self.enterContext(patch('engine._proxy', return_value=None))

    def test_handshake_timeout_then_one_post(self):
        self.context.wrap_socket.side_effect = [TimeoutError(), self.tls]
        conn = engine.connect_for_post(90)
        self.addCleanup(conn.close)
        self.first.connect.assert_called_once_with(self.ip4)
        self.first.close.assert_called_once()
        self.second.connect.assert_called_once_with(self.ip6)
        for call in self.context.wrap_socket.call_args_list:
            self.assertEqual(call.kwargs['server_hostname'], engine.HOST)
        self.assertEqual(self.tls.settimeout.call_args.args, (90,))
        conn.request('POST', '/example', b'body-once')
        self.first.sendall.assert_not_called()
        self.second.sendall.assert_not_called()
        self.assertEqual(sum(b'body-once' in c.args[0] for c in self.tls.sendall.call_args_list), 1)

    def test_reset_then_single_catalog_request(self):
        self.context.wrap_socket.side_effect = [ConnectionResetError(), self.tls]
        response = MagicMock(status=200)
        response.read.return_value = b'{"data":[]}'
        with patch('engine.http.client.HTTPSConnection.getresponse', return_value=response):
            self.assertEqual(engine.get_json('/v1/models'), {'data': []})
        self.second.connect.assert_called_once_with(self.ip6)
        self.assertEqual(self.tls.sendall.call_count, 1)
        self.assertEqual(self.tls.settimeout.call_args.args, (10,))

    def test_eof_during_handshake_can_switch_address(self):
        self.context.wrap_socket.side_effect = [ssl.SSLEOFError(), self.tls]
        conn = engine._connect(None)
        self.addCleanup(conn.close)
        conn.connect()
        self.first.close.assert_called_once()
        self.second.connect.assert_called_once_with(self.ip6)
        self.assertIs(conn.sock, self.tls)

    def test_each_remaining_address_has_a_share_of_the_deadline(self):
        addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('192.0.2.' + str(i), 443))
                     for i in range(1, 5)]
        addresses.append((socket.AF_INET6, socket.SOCK_STREAM, 6, '', self.ip6))
        sockets = [MagicMock() for _ in addresses]
        self.socket.side_effect = sockets
        clock = [0.0]
        def handshake(sock, server_hostname):
            if sock is sockets[-1]:
                return self.tls
            clock[0] += sock.settimeout.call_args.args[0]
            raise TimeoutError()
        self.context.wrap_socket.side_effect = handshake
        conn = engine._connect(None)
        self.addCleanup(conn.close)
        with patch('engine.socket.getaddrinfo', return_value=addresses), patch('time.monotonic', side_effect=lambda: clock[0]):
            conn.connect()
        for sock in sockets:
            self.assertAlmostEqual(sock.settimeout.call_args.args[0], 2.0)
        sockets[-1].connect.assert_called_once_with(self.ip6)
        self.tls.settimeout.assert_called_once_with(10)

    def test_bad_certificate_never_fails_over(self):
        self.context.wrap_socket.side_effect = ssl.SSLCertVerificationError()
        with self.assertRaisesRegex(engine.SetupError, 'NETWORK_INTERCEPTED'):
            engine.get_json('/v1/models')
        self.assertEqual(self.socket.call_count, 1)
        self.first.close.assert_called_once()
        self.tls.sendall.assert_not_called()

    def test_certificate_failure_on_fallback_stops_the_whole_dial(self):
        self.context.wrap_socket.side_effect = [TimeoutError(), ssl.SSLCertVerificationError()]
        with self.assertRaisesRegex(engine.SetupError, 'NETWORK_INTERCEPTED'):
            engine.get_json('/v1/models')
        self.assertEqual(self.socket.call_count, 2)
        self.first.close.assert_called_once()
        self.second.close.assert_called_once()
        self.first.sendall.assert_not_called()
        self.second.sendall.assert_not_called()

    def test_tls_protocol_error_is_not_an_address_failure(self):
        self.context.wrap_socket.side_effect = ssl.SSLError('bad protocol')
        with self.assertRaises(ssl.SSLError):
            engine._connect(None).connect()
        self.assertEqual(self.socket.call_count, 1)
        self.first.close.assert_called_once()

    def test_timeouts_share_one_deadline(self):
        clock = [0.0]
        def stall(sock, server_hostname):
            clock[0] += sock.settimeout.call_args.args[0]
            raise TimeoutError()
        self.context.wrap_socket.side_effect = stall
        self.first.connect.side_effect = lambda sa: clock.__setitem__(0, clock[0]+1)
        with patch('time.monotonic', side_effect=lambda: clock[0]):
            with self.assertRaises(TimeoutError):
                engine._connect(None).connect()
        self.assertEqual(self.context.wrap_socket.call_count, 2)
        self.assertAlmostEqual(clock[0], 10.0)
        self.first.close.assert_called_once()
        self.second.close.assert_called_once()

    def test_slow_preferred_address_recovers_when_fallback_is_unreachable(self):
        for method in ('GET', 'POST'):
            with self.subTest(method=method):
                first, fallback, retry, retry_fallback, tls = [MagicMock() for _ in range(5)]
                self.socket.reset_mock()
                self.socket.side_effect = [first, fallback, retry, retry_fallback]
                for sock in (fallback, retry_fallback):
                    sock.connect.side_effect = OSError('fixture has no IPv6 route')
                clock = [0.0]

                def handshake(sock, *, server_hostname):
                    self.assertEqual(server_hostname, engine.HOST)
                    timeout = sock.settimeout.call_args.args[0]
                    clock[0] += min(timeout, 6.0)
                    if timeout < 6.0:
                        raise TimeoutError('fixture IPv4 handshake needs six seconds')
                    return tls

                self.context.wrap_socket.side_effect = handshake
                response = MagicMock(status=200)
                response.read.return_value = b'{"data":[]}'
                with patch('time.monotonic', side_effect=lambda: clock[0]), \
                        patch('engine.http.client.HTTPSConnection.getresponse', return_value=response):
                    if method == 'GET':
                        self.assertEqual(engine.get_json('/v1/models'), {'data': []})
                    else:
                        conn = engine.connect_for_post(90)
                        try:
                            conn.request('POST', '/example', b'body-once')
                        finally:
                            conn.close()

                self.assertEqual(self.socket.call_count, 3)
                first.connect.assert_called_once_with(self.ip4)
                fallback.connect.assert_called_once_with(self.ip6)
                retry.connect.assert_called_once_with(self.ip4)
                first.close.assert_called_once()
                fallback.close.assert_called_once()
                for sock in (first, fallback, retry):
                    sock.sendall.assert_not_called()
                requests = [call.args[0] for call in tls.sendall.call_args_list]
                self.assertEqual(sum(data.startswith(method.encode() + b' ') for data in requests), 1)
                if method == 'POST':
                    self.assertEqual(sum(b'body-once' in data for data in requests), 1)
                self.assertLessEqual(clock[0], 20.0)

    def test_two_direct_attempts_stop_within_the_existing_dial_budgets(self):
        retry = MagicMock()
        sockets = (self.first, self.second, retry)
        self.socket.side_effect = sockets
        clock = [0.0]

        def stall(sock, *, server_hostname):
            clock[0] += sock.settimeout.call_args.args[0]
            raise TimeoutError()

        self.context.wrap_socket.side_effect = stall
        with patch('time.monotonic', side_effect=lambda: clock[0]), self.assertRaises(TimeoutError):
            engine.connect_for_post(90)

        self.assertEqual(self.socket.call_count, 3)
        self.assertAlmostEqual(clock[0], 20.0)
        for sock in sockets:
            sock.close.assert_called_once()
            sock.sendall.assert_not_called()


class CatalogErrors(unittest.TestCase):
    def setUp(self):
        self.proxy = self.enterContext(patch('engine._proxy', return_value=None))

    def test_service_failure_is_distinct_from_connectivity(self):
        for status in (500, 502, 503, 504):
            with self.subTest(status=status), patch('engine._connect') as make:
                make.return_value.getresponse.return_value.status = status
                with self.assertRaises(engine.SetupError) as failed:
                    engine.get_json('/v1/models', 'offline-catalog-key')
                self.assertEqual(failed.exception.code, 'SERVICE_BUSY')
                self.assertEqual(failed.exception.http_status, status)
                self.assertEqual(make.call_count, 1 if status == 500 else 2)
        for mode in ({'unified': True}, {'personal': True}, {}):
            self.assertIn('稍后', repair.guidance('SERVICE_BUSY', **mode)[1])

    def test_catalog_network_authentication_does_not_report_busy_or_retry(self):
        proxy = ('127.0.0.1', 9999, {})
        self.proxy.return_value = proxy
        for path in ('/v1/models', '/v1beta/models'):
            with self.subTest(path=path), patch('engine._connect') as make:
                make.return_value.getresponse.return_value.status = 511
                with self.assertRaises(engine.SetupError) as failed:
                    engine.get_json(path, 'offline-catalog-key')
                self.assertEqual(failed.exception.code, 'NETWORK_INTERCEPTED')
                self.assertEqual(failed.exception.http_status, 511)
                make.assert_called_once_with(proxy)
        self.assertIn('登录', ''.join(repair.guidance('NETWORK_INTERCEPTED', unified=True)))

    def test_non_catalog_error_mapping_is_unchanged(self):
        with patch('engine._connect') as make:
            make.return_value.getresponse.return_value.status = 503
            with self.assertRaises(engine.SetupError) as failed:
                engine.get_json('/other')
            self.assertEqual(failed.exception.code, 'NETWORK')
            self.assertEqual(failed.exception.http_status, 503)

