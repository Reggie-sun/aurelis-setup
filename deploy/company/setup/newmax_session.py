"""Keep the user's Key out of NewMax's SQLite and Chromium settings caches."""
from contextlib import contextmanager
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import secrets
import select
import socket
import threading
import time

import engine

# NewMax 1.1.28 treats any 502 at this size as a permanent upload rejection.
# Avoid a keep-alive close race before sending. Never replay an uncertain POST.
FRESH_UPLOAD_BYTES = 4 * 1024 * 1024
UPSTREAM_IDLE_TTL = 30.0
UPSTREAM_MAX_IDLE = 4
UPSTREAM_RESPONSE_TIMEOUT = 600
_FORWARD_SESSION_HEADERS = ('X-Session-Id', 'Session-Id', 'Conversation-Id', 'X-Client-Session-Id')


def _proxy_key(proxy):
    if proxy is None:
        return None
    host, port, login = proxy
    auth = tuple(sorted(login.items())) if isinstance(login, dict) else login
    return (host, port, auth)


def _socket_is_idle_alive(sock):
    """Verify an idle pooled socket has not been closed or sent unexpected bytes/EOF."""
    if sock is None or getattr(sock, '_closed', False):
        return False
    fileno = getattr(sock, 'fileno', None)
    if callable(fileno):
        try:
            fd = fileno()
        except (OSError, ValueError):
            return False
        if isinstance(fd, int):
            if fd < 0:
                return False
            pending = getattr(sock, 'pending', None)
            if callable(pending):
                try:
                    if pending() > 0:
                        return False
                except OSError:
                    return False
            try:
                readable, _, errored = select.select([sock], [], [sock], 0)
            except (OSError, ValueError):
                return False
            if readable or errored:
                return False
    return True


def _close_quietly(conn):
    if conn is None:
        return
    try:
        conn.close()
    except Exception:
        pass


class _UpstreamPool:
    """Thread-safe HTTP/1.1 Keep-Alive pool keyed by proxy route with pre-send liveness checks."""

    def __init__(self, *, idle_ttl=UPSTREAM_IDLE_TTL, max_idle=UPSTREAM_MAX_IDLE,
                 response_timeout=UPSTREAM_RESPONSE_TIMEOUT, clock=time.monotonic):
        self._idle_ttl = float(idle_ttl)
        self._max_idle = max(1, int(max_idle))
        self._response_timeout = response_timeout
        self._clock = clock
        self._lock = threading.Lock()
        self._idle = {}
        self._closed = False

    def acquire(self, proxy):
        key = _proxy_key(proxy)
        now = self._clock()
        stale = []
        chosen = None
        with self._lock:
            if not self._closed:
                bucket = self._idle.get(key)
                while bucket:
                    conn, idle_since = bucket.pop()
                    if now - idle_since > self._idle_ttl:
                        stale.append(conn)
                        continue
                    if not _socket_is_idle_alive(getattr(conn, 'sock', None)):
                        stale.append(conn)
                        continue
                    chosen = conn
                    break
                if bucket is not None and not bucket:
                    self._idle.pop(key, None)
        for conn in stale:
            _close_quietly(conn)
        if chosen is not None:
            sock = getattr(chosen, 'sock', None)
            if sock is not None:
                try:
                    sock.settimeout(self._response_timeout)
                except OSError:
                    _close_quietly(chosen)
                    chosen = None
        if chosen is not None:
            return chosen, True
        return engine.connect_for_post(self._response_timeout, proxy=proxy), False

    def release(self, proxy, conn):
        if conn is None or not _socket_is_idle_alive(getattr(conn, 'sock', None)):
            _close_quietly(conn)
            return
        key = _proxy_key(proxy)
        now = self._clock()
        evicted = []
        with self._lock:
            if self._closed:
                evicted.append(conn)
            else:
                bucket = self._idle.setdefault(key, [])
                kept = []
                for item_conn, idle_since in bucket:
                    if now - idle_since > self._idle_ttl:
                        evicted.append(item_conn)
                    else:
                        kept.append((item_conn, idle_since))
                kept.append((conn, now))
                while len(kept) > self._max_idle:
                    old_conn, _ = kept.pop(0)
                    evicted.append(old_conn)
                self._idle[key] = kept
        for old in evicted:
            _close_quietly(old)

    def close_all(self):
        with self._lock:
            self._closed = True
            buckets = list(self._idle.values())
            self._idle.clear()
        for bucket in buckets:
            for conn, _ in bucket:
                _close_quietly(conn)


class _Handler(BaseHTTPRequestHandler):
    # HTTP/1.0 closes each response, including streams with no content length.
    def log_message(self, *args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(30)
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

    def _authorized(self):
        token = self.headers.get('Authorization', '')
        if not token.isascii() or not hmac.compare_digest(token, 'Bearer ' + self.server.token):
            self.send_error(401)
            return False
        return True

    def do_GET(self):
        if not self._authorized():
            return
        if self.path != '/v1/models':
            self.send_error(404)
            return
        rows = [dict(id=m, object='model', owned_by='aurelis') for m in self.server.models]
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(dict(object='list', data=rows)).encode())

    def do_POST(self):
        if not self._authorized():
            return
        if self.path != '/v1/responses':
            self.send_error(404)
            return
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if self.headers.get('Transfer-Encoding') or not 0 < size <= 64 * 1024 * 1024:
                raise ValueError
            body = self.rfile.read(size)
            request = json.loads(body)
            if (len(body) != size or not isinstance(request, dict)
                    or request.get('model') not in self.server.models):
                raise ValueError
        except (ValueError, RecursionError):
            self.send_error(400)
            return
        started = False
        proxy = engine._proxy()
        upstream = None
        reusable = False
        try:
            # Use the installer's fixed, TLS-verified upstream. Never retry a POST.
            fresh_upload = size >= FRESH_UPLOAD_BYTES
            if fresh_upload:
                upstream = engine.connect_for_post(UPSTREAM_RESPONSE_TIMEOUT, proxy=proxy)
            else:
                upstream, _ = self.server.pool.acquire(proxy)
            headers = {
                'Authorization': 'Bearer ' + self.server.key,
                'Content-Type': 'application/json',
                'Accept': self.headers.get('Accept', '*/*'),
                'User-Agent': 'NewmaxApp/1.0',
                'Connection': 'close' if fresh_upload else 'keep-alive',
            }
            for field in _FORWARD_SESSION_HEADERS:
                val = self.headers.get(field)
                if val and val.isascii():
                    headers[field] = val.strip()
            upstream.request('POST', self.server.upstream_path, body, headers)
            with upstream.getresponse() as reply:
                self.send_response(reply.status)
                for field in ('Content-Type', 'Retry-After', 'X-Request-Id'):
                    if reply.getheader(field):
                        self.send_header(field, reply.getheader(field))
                started = True
                self.end_headers()
                while chunk := reply.read1(65536):
                    self.wfile.write(chunk)
                    self.wfile.flush()
                reusable = (not fresh_upload and getattr(reply, 'will_close', True) is False
                            and reply.isclosed() is True)
        except (OSError, http.client.HTTPException):
            reusable = False
            if not started:
                self.send_error(502)
        finally:
            if upstream is not None:
                if reusable:
                    self.server.pool.release(proxy, upstream)
                else:
                    _close_quietly(upstream)


def response_path(base, key, line=None):
    """Use only the fixed gateway, with a valid line binding for direct access."""
    if base == engine.UNIFIED_BASE and line is None and engine.is_valid_key(key):
        return '/v1/responses'
    if (isinstance(base, str) and isinstance(line, str) and engine.LINE.fullmatch(line)
            and line not in (engine.UNIFIED_LINE, 'personal') and engine.is_device_key(key, line)):
        route = re.fullmatch(
            re.escape(f'https://{engine.HOST}/connect/') + f'({engine.LINE.pattern})/v1', base)
        if route:
            return f'/connect/{route[1]}/v1/responses'
    raise engine.SetupError('VERIFY_FAILED')


@contextmanager
def session(key, models, *, base=engine.UNIFIED_BASE, line=None):
    path = response_path(base, key, line)
    with ThreadingHTTPServer(('127.0.0.1', 0), _Handler) as server:
        server.key = key
        server.models = models
        server.upstream_path = path
        server.token = 'sk-' + secrets.token_hex(32)
        server.pool = _UpstreamPool()
        thread = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/v1', server.token
        finally:
            server.shutdown()
            thread.join()
            server.pool.close_all()
