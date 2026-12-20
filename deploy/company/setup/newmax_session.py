"""Keep the user's Key out of NewMax's SQLite and Chromium settings caches."""
from contextlib import closing, contextmanager
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import secrets
import threading

import engine


class _Handler(BaseHTTPRequestHandler):
    # HTTP/1.0 closes each response, including streams with no content length.
    def log_message(self, *args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(30)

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
        try:
            # Use the installer's fixed, TLS-verified upstream. Never retry a POST.
            with closing(engine._connect(engine._proxy())) as upstream:
                upstream.timeout = 600
                headers = {'Authorization': 'Bearer ' + self.server.key, 'Content-Type': 'application/json',
                           'Accept': self.headers.get('Accept', '*/*'), 'User-Agent': 'NewmaxApp/1.0'}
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
        except (OSError, http.client.HTTPException):
            if not started:
                self.send_error(502)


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
        thread = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/v1', server.token
        finally:
            server.shutdown()
            thread.join()
