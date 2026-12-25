"""Loopback-only CDP timezone & locale override helper for isolated Chromium browsers.

Pure Python 3 stdlib. Connects strictly to 127.0.0.1 (never external hosts, never alters
the host OS timezone) and applies Emulation.setTimezoneOverride / Emulation.setLocaleOverride
to existing and newly attached page targets. Exits cleanly when the browser disconnects
or the bound browser PID exits.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import struct
import sys
import time
from urllib.parse import urlsplit

import clock_sync

_WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
_MAX_HTTP_HEADER_BYTES = 16 * 1024
_MAX_WS_MESSAGE_BYTES = 4 * 1024 * 1024
_MAX_HTTP_JSON_BYTES = 2 * 1024 * 1024


def allocate_loopback_port() -> int:
    """Allocate an explicit free ephemeral TCP port on 127.0.0.1."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return int(sock.getsockname()[1])


def _valid_port(port: object) -> int | None:
    if isinstance(port, bool) or not isinstance(port, int):
        return None
    if 1 <= port <= 65535:
        return port
    return None


def _validate_loopback_ws_url(ws_url: str, expected_port: int) -> str:
    """Validate that a CDP WebSocket URL points strictly to ws://127.0.0.1:<expected_port>/..."""
    if not isinstance(ws_url, str) or not ws_url:
        raise ValueError('empty WebSocket URL')
    parsed = urlsplit(ws_url)
    if parsed.scheme != 'ws':
        raise ValueError(f'disallowed WebSocket scheme: {parsed.scheme!r}')
    if parsed.username is not None or parsed.password is not None:
        raise ValueError('WebSocket URL must not contain credentials')
    if parsed.hostname != '127.0.0.1':
        raise ValueError(f'disallowed WebSocket host: {parsed.hostname!r}')
    if parsed.port != expected_port:
        raise ValueError(f'unexpected WebSocket port: {parsed.port!r}')
    if parsed.fragment:
        raise ValueError('WebSocket URL must not contain a fragment')
    path = parsed.path or '/'
    if not path.startswith('/'):
        raise ValueError('WebSocket path must start with /')
    target = f'{path}?{parsed.query}' if parsed.query else path
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in target):
        raise ValueError('WebSocket target contains control or whitespace characters')
    return target


def _loopback_http_get_json(port: int, path: str, *, timeout: float = 2.0):
    """GET JSON strictly from http://127.0.0.1:<port><path>, bypassing any HTTP_PROXY env."""
    if not path.startswith('/') or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in path):
        raise ValueError('invalid loopback HTTP path')
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)
    try:
        conn.request('GET', path, headers={'Host': f'127.0.0.1:{port}'})
        resp = conn.getresponse()
        if resp.status != 200:
            raise OSError(f'HTTP {resp.status} for {path}')
        raw = resp.read(_MAX_HTTP_JSON_BYTES + 1)
        if len(raw) > _MAX_HTTP_JSON_BYTES:
            raise ValueError('CDP HTTP response too large')
        return json.loads(raw.decode('utf-8'))
    finally:
        conn.close()


def _is_pid_alive(pid: int | None) -> bool:
    """Return True if the given OS process ID is still running (False on invalid/exited PID)."""
    if pid is None or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes

        process_query_limited_information = 0x1000
        still_active = 259
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        handle = kernel32.OpenProcess(process_query_limited_information, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = wintypes.DWORD(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return int(exit_code.value) == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    # On Linux, treat unreaped zombie processes as exited so the helper never lingers.
    if sys.platform.startswith('linux'):
        try:
            stat_text = Path(f'/proc/{int(pid)}/stat').read_text(encoding='ascii', errors='replace')
            rparen = stat_text.rfind(')')
            if rparen != -1:
                fields = stat_text[rparen + 2:].split()
                if fields and fields[0] == 'Z':
                    return False
        except OSError:
            pass
    return True


def _build_ws_frame(opcode: int, payload: bytes) -> bytes:
    """Build a masked RFC 6455 client-to-server WebSocket frame."""
    header = bytearray([0x80 | (opcode & 0x0F)])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack('!H', length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack('!Q', length))
    mask_key = os.urandom(4)
    header.extend(mask_key)
    masked = bytes(b ^ mask_key[idx & 3] for idx, b in enumerate(payload))
    return bytes(header) + masked


class _LoopbackWebSocket:
    """Minimal RFC 6455 client restricted strictly to 127.0.0.1."""

    def __init__(self, port: int, target: str, *, timeout: float = 5.0) -> None:
        valid_port = _valid_port(port)
        if valid_port is None:
            raise ValueError(f'invalid loopback port: {port!r}')
        self.port = valid_port
        self._buf = bytearray()
        self._frag_opcode: int | None = None
        self._frag_data = bytearray()
        self._closed = False
        self._sock = socket.create_connection(('127.0.0.1', valid_port), timeout=timeout)
        try:
            self._handshake(target, timeout=timeout)
        except Exception:
            self.close()
            raise

    def _handshake(self, target: str, *, timeout: float) -> None:
        self._sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode('ascii')
        request = (
            f'GET {target} HTTP/1.1\r\n'
            f'Host: 127.0.0.1:{self.port}\r\n'
            'Upgrade: websocket\r\n'
            'Connection: Upgrade\r\n'
            f'Sec-WebSocket-Key: {key}\r\n'
            'Sec-WebSocket-Version: 13\r\n'
            '\r\n'
        ).encode('ascii')
        self._sock.sendall(request)

        while b'\r\n\r\n' not in self._buf:
            if len(self._buf) >= _MAX_HTTP_HEADER_BYTES:
                raise ValueError('WebSocket handshake response too large')
            chunk = self._sock.recv(4096)
            if not chunk:
                raise EOFError('WebSocket handshake closed before completion')
            self._buf.extend(chunk)

        sep = self._buf.index(b'\r\n\r\n')
        raw_headers = bytes(self._buf[:sep]).decode('latin-1')
        del self._buf[:sep + 4]

        lines = raw_headers.split('\r\n')
        if not lines or ' 101' not in lines[0]:
            raise ConnectionError(f'WebSocket upgrade rejected: {lines[0] if lines else ""}')
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ':' in line:
                name, value = line.split(':', 1)
                headers[name.strip().lower()] = value.strip()
        expected_accept = base64.b64encode(
            hashlib.sha1((key + _WS_GUID).encode('ascii')).digest()
        ).decode('ascii')
        if headers.get('sec-websocket-accept') != expected_accept:
            raise ConnectionError('invalid Sec-WebSocket-Accept header')

    def _try_parse_frame(self) -> tuple[bool, int, bytes] | None:
        """Non-destructively parse one complete WebSocket frame from self._buf, or return None."""
        buf = self._buf
        if len(buf) < 2:
            return None
        b0, b1 = buf[0], buf[1]
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        offset = 2
        if length == 126:
            if len(buf) < offset + 2:
                return None
            length = struct.unpack('!H', buf[offset:offset + 2])[0]
            offset += 2
        elif length == 127:
            if len(buf) < offset + 8:
                return None
            length = struct.unpack('!Q', buf[offset:offset + 8])[0]
            offset += 8
        if length > _MAX_WS_MESSAGE_BYTES:
            raise ValueError('WebSocket frame exceeds maximum size')
        mask_key = b''
        if masked:
            if len(buf) < offset + 4:
                return None
            mask_key = bytes(buf[offset:offset + 4])
            offset += 4
        if len(buf) < offset + length:
            return None
        payload = bytes(buf[offset:offset + length])
        del buf[:offset + length]
        if masked:
            payload = bytes(b ^ mask_key[idx & 3] for idx, b in enumerate(payload))
        return fin, opcode, payload

    def send_text(self, text: str) -> None:
        if self._closed:
            raise ConnectionError('WebSocket is closed')
        self._sock.sendall(_build_ws_frame(0x1, text.encode('utf-8')))

    def send_pong(self, payload: bytes = b'') -> None:
        if not self._closed:
            self._sock.sendall(_build_ws_frame(0xA, payload[:125]))

    def send_close(self) -> None:
        if not self._closed:
            try:
                self._sock.sendall(_build_ws_frame(0x8, b''))
            except OSError:
                pass

    def recv_text(self, *, timeout: float = 0.5) -> str | None:
        """Receive one text message, or None on clean close/EOF. Raises TimeoutError on timeout."""
        deadline = time.monotonic() + max(0.05, float(timeout))
        while True:
            parsed = self._try_parse_frame()
            if parsed is not None:
                fin, opcode, payload = parsed
                if opcode == 0x8:  # Close
                    self.send_close()
                    self.close()
                    return None
                if opcode == 0x9:  # Ping
                    self.send_pong(payload)
                    continue
                if opcode == 0xA:  # Pong
                    continue
                if opcode == 0x1:  # Text
                    if fin:
                        return payload.decode('utf-8', errors='replace')
                    self._frag_opcode = 0x1
                    self._frag_data = bytearray(payload)
                    continue
                if opcode == 0x0 and self._frag_opcode == 0x1:  # Continuation
                    if len(self._frag_data) + len(payload) > _MAX_WS_MESSAGE_BYTES:
                        raise ValueError('WebSocket fragmented message exceeds maximum size')
                    self._frag_data.extend(payload)
                    if fin:
                        data = bytes(self._frag_data)
                        self._frag_opcode = None
                        self._frag_data.clear()
                        return data.decode('utf-8', errors='replace')
                    continue
                # Ignore binary/unknown frames for CDP JSON text stream.
                continue

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('timed out waiting for WebSocket message')
            self._sock.settimeout(remaining)
            try:
                chunk = self._sock.recv(65536)
            except (TimeoutError, socket.timeout) as exc:
                raise TimeoutError('timed out waiting for WebSocket message') from exc
            except OSError:
                self.close()
                return None
            if not chunk:
                self.close()
                return None
            self._buf.extend(chunk)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._sock.close()
        except OSError:
            pass


def _wait_for_cdp_ws_target(
    cdp_port: int,
    *,
    browser_pid: int | None,
    wait_timeout: float,
    poll_interval: float,
) -> tuple[str | None, bool]:
    """Poll http://127.0.0.1:<port>/json/version until ready, timeout, or browser exit.

    Returns (ws_target, browser_exited).
    """
    deadline = time.monotonic() + max(0.1, float(wait_timeout))
    while True:
        if browser_pid is not None and not _is_pid_alive(browser_pid):
            return None, True
        try:
            info = _loopback_http_get_json(cdp_port, '/json/version', timeout=1.0)
            if isinstance(info, dict):
                ws_url = info.get('webSocketDebuggerUrl')
                if isinstance(ws_url, str) and ws_url:
                    return _validate_loopback_ws_url(ws_url, cdp_port), False
        except (OSError, ValueError, json.JSONDecodeError, http.client.HTTPException):
            pass
        if time.monotonic() >= deadline:
            return None, False
        time.sleep(max(0.02, float(poll_interval)))


def run_tz_helper(
    cdp_port: int,
    timezone_id: str,
    locale: str | None = None,
    *,
    browser_pid: int | None = None,
    wait_timeout: float = 20.0,
    poll_interval: float = 0.2,
) -> int:
    """Attach to a loopback Chromium CDP port and enforce timezone/locale overrides on page targets."""
    valid_port = _valid_port(cdp_port)
    if valid_port is None:
        return 2
    valid_tz = clock_sync.validate_iana_timezone(timezone_id)
    if not valid_tz:
        return 2
    valid_locale: str | None = None
    if locale is not None:
        valid_locale = clock_sync.validate_bcp47_locale(locale)
        if not valid_locale:
            return 2

    ws_target, browser_exited = _wait_for_cdp_ws_target(
        valid_port,
        browser_pid=browser_pid,
        wait_timeout=wait_timeout,
        poll_interval=poll_interval,
    )
    if browser_exited:
        return 0
    if not ws_target:
        return 1

    try:
        ws = _LoopbackWebSocket(valid_port, ws_target, timeout=5.0)
    except (OSError, ValueError, ConnectionError, EOFError):
        return 1

    next_id = 0
    applied_sessions: set[str] = set()
    applied_targets: set[str] = set()
    pending_attach_req: dict[int, str] = {}
    session_to_target: dict[str, str] = {}

    def send_cdp(method: str, params: dict | None = None, *, session_id: str | None = None) -> int:
        nonlocal next_id
        next_id += 1
        payload: dict = {'id': next_id, 'method': method}
        if params is not None:
            payload['params'] = params
        if session_id is not None:
            payload['sessionId'] = session_id
        ws.send_text(json.dumps(payload, separators=(',', ':')))
        return next_id

    def apply_overrides(session_id: str, target_id: str | None) -> None:
        if not session_id or session_id in applied_sessions:
            return
        applied_sessions.add(session_id)
        if target_id:
            applied_targets.add(target_id)
            session_to_target[session_id] = target_id
        send_cdp('Emulation.setTimezoneOverride', {'timezoneId': valid_tz}, session_id=session_id)
        if valid_locale:
            send_cdp('Emulation.setLocaleOverride', {'locale': valid_locale}, session_id=session_id)

    try:
        send_cdp('Target.setDiscoverTargets', {'discover': True})
        send_cdp(
            'Target.setAutoAttach',
            {'autoAttach': True, 'waitForDebuggerOnStart': False, 'flatten': True},
        )
        # Also enumerate initial page targets from /json/list in case they pre-date auto-attach.
        try:
            targets = _loopback_http_get_json(valid_port, '/json/list', timeout=2.0)
        except (OSError, ValueError, json.JSONDecodeError, http.client.HTTPException):
            targets = []
        if isinstance(targets, list):
            for entry in targets:
                if not isinstance(entry, dict) or entry.get('type') != 'page':
                    continue
                tid = entry.get('id')
                if isinstance(tid, str) and tid and tid not in applied_targets:
                    req_id = send_cdp('Target.attachToTarget', {'targetId': tid, 'flatten': True})
                    pending_attach_req[req_id] = tid

        while True:
            if browser_pid is not None and not _is_pid_alive(browser_pid):
                ws.send_close()
                return 0
            try:
                raw = ws.recv_text(timeout=0.5)
            except TimeoutError:
                continue
            except (OSError, ValueError, ConnectionError):
                return 0
            if raw is None:
                return 0
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue

            msg_id = msg.get('id')
            if isinstance(msg_id, int) and msg_id in pending_attach_req:
                tid = pending_attach_req.pop(msg_id)
                result = msg.get('result')
                if isinstance(result, dict):
                    sid = result.get('sessionId')
                    if isinstance(sid, str) and sid:
                        apply_overrides(sid, tid)
                continue

            method = msg.get('method')
            params = msg.get('params')
            if not isinstance(params, dict):
                continue

            if method == 'Target.attachedToTarget':
                sid = params.get('sessionId')
                tinfo = params.get('targetInfo')
                if isinstance(sid, str) and sid and isinstance(tinfo, dict) and tinfo.get('type') == 'page':
                    tid = tinfo.get('targetId') if isinstance(tinfo.get('targetId'), str) else None
                    apply_overrides(sid, tid)
            elif method == 'Target.targetCreated':
                tinfo = params.get('targetInfo')
                if isinstance(tinfo, dict) and tinfo.get('type') == 'page':
                    tid = tinfo.get('targetId')
                    if (
                        isinstance(tid, str)
                        and tid
                        and tid not in applied_targets
                        and tid not in pending_attach_req.values()
                    ):
                        req_id = send_cdp('Target.attachToTarget', {'targetId': tid, 'flatten': True})
                        pending_attach_req[req_id] = tid
            elif method == 'Target.detachedFromTarget':
                sid = params.get('sessionId')
                if isinstance(sid, str) and sid:
                    applied_sessions.discard(sid)
                    tid = session_to_target.pop(sid, None)
                    if tid:
                        applied_targets.discard(tid)
            elif method == 'Target.targetDestroyed':
                tid = params.get('targetId')
                if isinstance(tid, str) and tid:
                    applied_targets.discard(tid)
                    stale_sids = [s for s, t in session_to_target.items() if t == tid]
                    for sid in stale_sids:
                        session_to_target.pop(sid, None)
                        applied_sessions.discard(sid)
    except (OSError, ConnectionError, EOFError):
        return 0
    finally:
        ws.close()


def find_tz_helper_command(
    cdp_port: int,
    timezone_id: str,
    locale: str | None = None,
    *,
    browser_pid: int | None = None,
    wait_timeout: float = 20.0,
) -> list[str]:
    """Build the subprocess command to invoke egress_tz_helper from source, pyz, or frozen builds."""
    args = ['--port', str(int(cdp_port)), '--tz', str(timezone_id)]
    if locale:
        args.extend(['--locale', str(locale)])
    if browser_pid is not None:
        args.extend(['--browser-pid', str(int(browser_pid))])
    args.extend(['--wait-timeout', str(float(wait_timeout))])

    if getattr(sys, 'frozen', False):
        return [sys.executable, '--egress-tz-helper', *args]

    helper_path = Path(__file__)
    if helper_path.is_file():
        return [sys.executable, '-B', str(helper_path.resolve()), *args]

    loader = getattr(sys.modules.get(__name__), '__loader__', None)
    archive = getattr(loader, 'archive', None)
    if isinstance(archive, (str, os.PathLike)) and Path(archive).is_file():
        bootstrap = (
            'import sys; sys.path.insert(0, sys.argv.pop(1)); '
            'import egress_tz_helper; raise SystemExit(egress_tz_helper.main())'
        )
        return [sys.executable, '-B', '-c', bootstrap, str(Path(archive).resolve()), *args]

    return [sys.executable, '-B', '-m', 'egress_tz_helper', *args]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Loopback CDP timezone & locale override helper')
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--tz', required=True)
    parser.add_argument('--locale', default=None)
    parser.add_argument('--browser-pid', type=int, default=None)
    parser.add_argument('--wait-timeout', type=float, default=20.0)
    ns = parser.parse_args(argv)
    return run_tz_helper(
        ns.port,
        ns.tz,
        ns.locale,
        browser_pid=ns.browser_pid,
        wait_timeout=ns.wait_timeout,
    )


if __name__ == '__main__':
    raise SystemExit(main())
