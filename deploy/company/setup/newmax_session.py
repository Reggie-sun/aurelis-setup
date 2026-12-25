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
UPSTREAM_IDLE_TTL = 90.0
UPSTREAM_MAX_IDLE = 4
UPSTREAM_RESPONSE_TIMEOUT = 600
_MAX_POST_SIZE = 64 * 1024 * 1024
_FORWARD_SESSION_HEADERS = ('X-Session-Id', 'Session-Id', 'Conversation-Id', 'X-Client-Session-Id')
_BOUNDARY_RE = re.compile(r'(?:^|;)\s*boundary=(?:"([^"]+)"|([^;\s]+))', re.IGNORECASE)
_PART_NAME_RE = re.compile(r'(?:^|;)\s*name=(?:"([^"]+)"|([^;\s]+))', re.IGNORECASE)
_PART_FILENAME_RE = re.compile(r'(?:^|;)\s*filename\*?=', re.IGNORECASE)


def _safe_header_value(raw, max_len=256):
    """Return a trimmed printable ASCII header value, or None if unsafe/invalid."""
    if not isinstance(raw, str):
        return None
    if '\r' in raw or '\n' in raw or '\x00' in raw:
        return None
    val = raw.strip()
    if not val or len(val) > max_len or not val.isascii():
        return None
    if any(ord(c) < 0x20 or ord(c) == 0x7f for c in val):
        return None
    return val


def _multipart_model(body, content_type):
    """Extract the single non-file `model` field from multipart/form-data without decoding binary parts."""
    match = _BOUNDARY_RE.search(content_type or '')
    if not match:
        raise ValueError('missing boundary')
    boundary_str = match.group(1) or match.group(2)
    if not boundary_str or not boundary_str.isascii() or len(boundary_str) > 200:
        raise ValueError('invalid boundary')
    delimiter = b'--' + boundary_str.encode('ascii')
    parts = body.split(delimiter)
    if len(parts) < 3:
        raise ValueError('malformed multipart')
    models = []
    for raw_part in parts[1:]:
        if raw_part.startswith(b'--'):
            break
        if raw_part.startswith(b'\r\n'):
            part = raw_part[2:]
        elif raw_part.startswith(b'\n'):
            part = raw_part[1:]
        else:
            raise ValueError('malformed part')
        sep = b'\r\n\r\n'
        idx = part.find(sep)
        if idx < 0:
            raise ValueError('missing header separator')
        header_bytes = part[:idx]
        payload = part[idx + len(sep):]
        if payload.endswith(b'\r\n'):
            payload = payload[:-2]
        elif payload.endswith(b'\n'):
            payload = payload[:-1]
        disposition = None
        for line in header_bytes.split(b'\r\n'):
            if line.lower().startswith(b'content-disposition:'):
                disposition = line.split(b':', 1)[1].decode('latin-1', errors='strict').strip()
                break
        if not disposition:
            continue
        name_match = _PART_NAME_RE.search(disposition)
        field_name = (name_match.group(1) or name_match.group(2)) if name_match else None
        if field_name == 'model' and not _PART_FILENAME_RE.search(disposition):
            models.append(payload.decode('utf-8', errors='strict'))
    if len(models) != 1:
        raise ValueError('expected single model field')
    return models[0]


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
        if self.path == '/v1/responses':
            upstream_path = self.server.upstream_path
            image_request = False
        elif self.path in self.server.image_paths and self.server.image_models:
            upstream_path = self.server.image_paths[self.path]
            image_request = True
        else:
            self.send_error(404)
            return
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if self.headers.get('Transfer-Encoding') or not 0 < size <= _MAX_POST_SIZE:
                raise ValueError
            body = self.rfile.read(size)
            if len(body) != size:
                raise ValueError
            raw_ct = self.headers.get('Content-Type', '')
            ct_media = raw_ct.split(';', 1)[0].strip().lower()
            if image_request and self.path == '/v1/images/edits' and ct_media == 'multipart/form-data':
                if not raw_ct.isascii():
                    raise ValueError
                model = _multipart_model(body, raw_ct)
                if model not in self.server.image_models:
                    raise ValueError
                content_type = raw_ct
            elif image_request:
                if ct_media not in ('application/json', ''):
                    raise ValueError
                request = json.loads(body)
                if not isinstance(request, dict) or request.get('model') not in self.server.image_models:
                    raise ValueError
                content_type = raw_ct if (ct_media == 'application/json' and raw_ct.isascii()) else 'application/json'
            else:
                request = json.loads(body)
                if not isinstance(request, dict) or request.get('model') not in self.server.models:
                    raise ValueError
                content_type = 'application/json'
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
            raw_ua = _safe_header_value(self.headers.get('User-Agent'))
            user_agent = raw_ua if (raw_ua and raw_ua.startswith('claude-cli/')) else 'NewmaxApp/1.0'
            headers = {
                'Authorization': 'Bearer ' + self.server.key,
                'Content-Type': content_type,
                'Accept': _safe_header_value(self.headers.get('Accept')) or '*/*',
                'User-Agent': user_agent,
                'Connection': 'close' if fresh_upload else 'keep-alive',
            }
            for field in (*_FORWARD_SESSION_HEADERS, 'X-App'):
                val = _safe_header_value(self.headers.get(field))
                if val:
                    headers[field] = val
            upstream.request('POST', upstream_path, body, headers)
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


def _base_path(base, key, line=None):
    """Use only the fixed gateway, with a valid line binding for direct access."""
    if base == engine.UNIFIED_BASE and line is None and engine.is_valid_key(key):
        return '/v1'
    if (isinstance(base, str) and isinstance(line, str) and engine.LINE.fullmatch(line)
            and line not in (engine.UNIFIED_LINE, 'personal') and engine.is_device_key(key, line)):
        route = re.fullmatch(
            re.escape(f'https://{engine.HOST}/connect/') + f'({engine.LINE.pattern})/v1', base)
        if route:
            return f'/connect/{route[1]}/v1'
    raise engine.SetupError('VERIFY_FAILED')


def response_path(base, key, line=None):
    """Use only the fixed gateway, with a valid line binding for direct access."""
    return _base_path(base, key, line) + '/responses'


def image_paths(base, key, line=None):
    """Return fixed upstream paths for Images generations and edits."""
    prefix = _base_path(base, key, line)
    return prefix + '/images/generations', prefix + '/images/edits'


@contextmanager
def session(key, models, *, base=engine.UNIFIED_BASE, line=None, image_models=()):
    path = response_path(base, key, line)
    if image_models is None:
        images = ()
    elif isinstance(image_models, (list, tuple)) and all(
            isinstance(m, str) and engine.CATALOG_ID.fullmatch(m) for m in image_models):
        images = tuple(dict.fromkeys(image_models))
    else:
        raise engine.SetupError('VERIFY_FAILED')
    allowed_images = {}
    if images:
        gen_path, edit_path = image_paths(base, key, line)
        allowed_images = {
            '/v1/images/generations': gen_path,
            '/v1/images/edits': edit_path,
        }
    with ThreadingHTTPServer(('127.0.0.1', 0), _Handler) as server:
        server.key = key
        server.models = models
        server.image_models = images
        server.upstream_path = path
        server.image_paths = allowed_images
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
