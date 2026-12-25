"""Tests for isolated browser locale/timezone wiring, loopback CDP helper, and macOS install."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

import egress_browser as eb
import egress_tz_helper as tzh


def _recv_exact(conn: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = conn.recv(count - len(buf))
        if not chunk:
            raise EOFError('unexpected EOF from client')
        buf.extend(chunk)
    return bytes(buf)


def _ws_read_client_frame(conn: socket.socket) -> tuple[int, bytes]:
    b0, b1 = _recv_exact(conn, 2)
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F
    if length == 126:
        length = struct.unpack('!H', _recv_exact(conn, 2))[0]
    elif length == 127:
        length = struct.unpack('!Q', _recv_exact(conn, 8))[0]
    mask = _recv_exact(conn, 4) if masked else b''
    payload = _recv_exact(conn, length)
    if masked:
        payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return opcode, payload


def _ws_send_server_frame(conn: socket.socket, opcode: int, payload: bytes) -> None:
    header = bytearray([0x80 | (opcode & 0x0F)])
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length < 65536:
        header.append(126)
        header.extend(struct.pack('!H', length))
    else:
        header.append(127)
        header.extend(struct.pack('!Q', length))
    conn.sendall(bytes(header) + payload)


class _MockCdpServer:
    """Real loopback HTTP + RFC 6455 WebSocket mock Chrome DevTools endpoint."""

    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(('127.0.0.1', 0))
        self._sock.listen(8)
        self.port = int(self._sock.getsockname()[1])
        self.received: list[dict] = []
        self.pong_received = threading.Event()
        self.done = threading.Event()
        self.ws_error: BaseException | None = None
        self._stop = False
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._stop = True
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=3.0)

    def _serve(self) -> None:
        while not self._stop:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                break
            t = threading.Thread(target=self._handle_conn, args=(conn,), daemon=True)
            t.start()

    def _handle_conn(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(5.0)
            raw = bytearray()
            while b'\r\n\r\n' not in raw:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                raw.extend(chunk)
            sep = raw.index(b'\r\n\r\n')
            header_text = bytes(raw[:sep]).decode('latin-1')
            lines = header_text.split('\r\n')
            method, path, _ = lines[0].split(' ', 2)
            headers = {}
            for line in lines[1:]:
                if ':' in line:
                    k, v = line.split(':', 1)
                    headers[k.strip().lower()] = v.strip()

            if path == '/json/version' and method == 'GET':
                body = json.dumps({
                    'Browser': 'Chrome/159.0.8154.113',
                    'webSocketDebuggerUrl': f'ws://127.0.0.1:{self.port}/devtools/browser/mock-1',
                }).encode('utf-8')
                conn.sendall(
                    b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n'
                    + f'Content-Length: {len(body)}\r\nConnection: close\r\n\r\n'.encode('ascii')
                    + body
                )
                return

            if path == '/json/list' and method == 'GET':
                body = json.dumps([
                    {'id': 'page-1', 'type': 'page', 'title': 'Initial'},
                    {'id': 'sw-1', 'type': 'service_worker', 'title': 'Worker'},
                ]).encode('utf-8')
                conn.sendall(
                    b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n'
                    + f'Content-Length: {len(body)}\r\nConnection: close\r\n\r\n'.encode('ascii')
                    + body
                )
                return

            if path == '/devtools/browser/mock-1' and headers.get('upgrade', '').lower() == 'websocket':
                ws_key = headers['sec-websocket-key']
                accept = base64.b64encode(
                    hashlib.sha1((ws_key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode('ascii')).digest()
                ).decode('ascii')
                conn.sendall(
                    (
                        'HTTP/1.1 101 Switching Protocols\r\n'
                        'Upgrade: websocket\r\n'
                        'Connection: Upgrade\r\n'
                        f'Sec-WebSocket-Accept: {accept}\r\n\r\n'
                    ).encode('ascii')
                )
                self._run_cdp_session(conn)
                return

            conn.sendall(b'HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
        except BaseException as exc:
            self.ws_error = exc
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _run_cdp_session(self, conn: socket.socket) -> None:
        sent_new_target = False
        sent_ping = False
        while True:
            opcode, payload = _ws_read_client_frame(conn)
            if opcode == 0x8:
                break
            if opcode == 0xA:
                self.pong_received.set()
                _ws_send_server_frame(conn, 0x8, b'')
                self.done.set()
                break
            if opcode != 0x1:
                continue
            msg = json.loads(payload.decode('utf-8'))
            self.received.append(msg)
            msg_id = msg.get('id')
            method = msg.get('method')

            if method == 'Target.setDiscoverTargets':
                _ws_send_server_frame(conn, 0x1, json.dumps({'id': msg_id, 'result': {}}).encode('utf-8'))
            elif method == 'Target.setAutoAttach':
                _ws_send_server_frame(conn, 0x1, json.dumps({'id': msg_id, 'result': {}}).encode('utf-8'))
                _ws_send_server_frame(
                    conn,
                    0x1,
                    json.dumps({
                        'method': 'Target.attachedToTarget',
                        'params': {
                            'sessionId': 'sess-1',
                            'targetInfo': {'targetId': 'page-1', 'type': 'page'},
                        },
                    }).encode('utf-8'),
                )
            elif method == 'Target.attachToTarget':
                _ws_send_server_frame(
                    conn,
                    0x1,
                    json.dumps({'id': msg_id, 'result': {'sessionId': 'sess-1'}}).encode('utf-8'),
                )
            elif method in ('Emulation.setTimezoneOverride', 'Emulation.setLocaleOverride'):
                _ws_send_server_frame(conn, 0x1, json.dumps({'id': msg_id, 'result': {}}).encode('utf-8'))
                sessions_with_locale = {
                    m.get('sessionId')
                    for m in self.received
                    if m.get('method') == 'Emulation.setLocaleOverride'
                }
                if 'sess-1' in sessions_with_locale and not sent_new_target:
                    sent_new_target = True
                    _ws_send_server_frame(
                        conn,
                        0x1,
                        json.dumps({
                            'method': 'Target.attachedToTarget',
                            'params': {
                                'sessionId': 'sess-2',
                                'targetInfo': {'targetId': 'page-2', 'type': 'page'},
                            },
                        }).encode('utf-8'),
                    )
                elif 'sess-2' in sessions_with_locale and not sent_ping:
                    sent_ping = True
                    _ws_send_server_frame(conn, 0x9, b'hi')


class EgressBrowserLocaleAndCdpTests(unittest.TestCase):
    def test_chromium_preferences_and_lang_flag(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            chrome = root / 'chrome'
            chrome.write_text('#!/bin/sh\n', encoding='utf-8')
            browser = eb.BrowserInfo('chrome', 'chromium', 'Google Chrome', chrome)

            # Pre-seed existing Preferences to verify preservation of unrelated & intl keys.
            prefs_dir = root / 'state/browser-profile/Default'
            prefs_dir.mkdir(parents=True)
            prefs_file = prefs_dir / 'Preferences'
            prefs_file.write_text(
                json.dumps({'profile': {'name': 'KeepMe'}, 'intl': {'selected_languages': 'en-US'}}),
                encoding='utf-8',
            )

            profile = eb.prepare_isolated_browser(browser, root / 'state', 'demo-line', 17897, locale='ja-JP')
            saved = json.loads((profile / 'Default/Preferences').read_text(encoding='utf-8'))
            self.assertEqual(saved['profile']['name'], 'KeepMe')
            self.assertEqual(saved['intl']['selected_languages'], 'en-US')
            self.assertEqual(saved['intl']['accept_languages'], 'ja-JP,ja')

            cmd = eb.browser_launch_command(browser, profile, 17897, locale='ja-JP')
            self.assertIn('--lang=ja-JP', cmd)
            bad_cmd = eb.browser_launch_command(browser, profile, 17897, locale='ja-JP;rm -rf /')
            self.assertFalse(any(a.startswith('--lang=') for a in bad_cmd))

            # Malformed non-empty Preferences JSON must NOT be overwritten.
            prefs_file.write_text('{not-json', encoding='utf-8')
            self.assertIsNone(eb._write_chromium_preferences(root / 'state/browser-profile', 'en-GB'))
            self.assertEqual(prefs_file.read_text(encoding='utf-8'), '{not-json')

            # OSError reading existing Preferences must NOT overwrite it.
            with patch.object(Path, 'read_text', side_effect=OSError('permission denied')):
                self.assertIsNone(eb._write_chromium_preferences(root / 'state/browser-profile', 'en-GB'))
            self.assertEqual(prefs_file.read_text(encoding='utf-8'), '{not-json')

            # Valid empty file can still be seeded cleanly.
            prefs_file.write_text('', encoding='utf-8')
            eb.prepare_isolated_browser(browser, root / 'state', 'demo-line', 17897, locale='en-GB')
            repaired = json.loads(prefs_file.read_text(encoding='utf-8'))
            self.assertEqual(repaired['intl']['accept_languages'], 'en-GB,en')

            # Invalid locale must not overwrite Preferences.
            eb.prepare_isolated_browser(browser, root / 'state', 'demo-line', 17897, locale='bad locale')
            unchanged = json.loads(prefs_file.read_text(encoding='utf-8'))
            self.assertEqual(unchanged['intl']['accept_languages'], 'en-GB,en')

    def test_firefox_user_js_accept_languages_and_posix_tz(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ff = root / 'firefox'
            ff.write_text('#!/bin/sh\n', encoding='utf-8')
            browser = eb.BrowserInfo('firefox', 'firefox', 'Mozilla Firefox', ff)
            profile_root = root / 'state'
            ff_profile = profile_root / 'firefox-profile'
            ff_profile.mkdir(parents=True)
            (ff_profile / 'user.js').write_text('user_pref("custom.pref", true);\n', encoding='utf-8')

            profile = eb.prepare_isolated_browser(browser, profile_root, 'demo-line', 17897, locale='de-DE')
            content = (profile / 'user.js').read_text(encoding='utf-8')
            self.assertIn('user_pref("custom.pref", true);', content)
            self.assertIn('user_pref("intl.accept_languages", "de-DE, en");', content)
            begin = content.index('// BEGIN AURELIS EGRESS')
            end = content.index('// END AURELIS EGRESS')
            self.assertLess(begin, content.index('intl.accept_languages'))
            self.assertLess(content.index('intl.accept_languages'), end)

            # Invalid locale omits intl.accept_languages.
            eb.prepare_isolated_browser(browser, profile_root, 'demo-line', 17897, locale='de_DE;bad')
            content2 = (profile / 'user.js').read_text(encoding='utf-8')
            self.assertNotIn('intl.accept_languages', content2)

            captured: list[tuple[list[str], dict]] = []

            def fake_popen(args, **kwargs):
                captured.append((list(args), dict(kwargs)))
                return types.SimpleNamespace(pid=4321)

            with patch.object(eb, '_is_windows', return_value=True):
                eb.launch_isolated_browser(
                    browser, profile, 17897, timezone='Europe/Berlin', locale='de-DE', popen=fake_popen,
                )
            self.assertEqual(len(captured), 1)  # Never spawns CDP helper for Firefox.
            self.assertEqual(captured[0][1]['env']['TZ'], 'Europe/Berlin')

    def test_chromium_posix_uses_tz_env_without_cdp_helper(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            chrome = root / 'chrome'
            chrome.write_text('#!/bin/sh\n', encoding='utf-8')
            browser = eb.BrowserInfo('chrome', 'chromium', 'Google Chrome', chrome)
            profile = eb.prepare_isolated_browser(browser, root / 'state', 'demo-line', 17897, locale='ja-JP')
            calls: list[tuple[list[str], dict]] = []

            def fake_popen(args, **kwargs):
                calls.append((list(args), dict(kwargs)))
                return types.SimpleNamespace(pid=1001)

            cmd = eb.launch_isolated_browser(
                browser, profile, 17897, timezone='Asia/Tokyo', locale='ja-JP',
                use_cdp_tz=False, popen=fake_popen,
            )
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1]['env']['TZ'], 'Asia/Tokyo')
            self.assertIn('--lang=ja-JP', cmd)
            self.assertFalse(any(a.startswith('--remote-debugging-port=') for a in cmd))

    def test_windows_chromium_adds_cdp_args_and_spawns_helper(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            chrome = root / 'chrome.exe'
            chrome.write_text('', encoding='utf-8')
            browser = eb.BrowserInfo('chrome', 'chromium', 'Google Chrome', chrome)
            profile = eb.prepare_isolated_browser(browser, root / 'state', 'demo-line', 17897, locale='en-US')
            browser_calls: list[list[str]] = []
            helper_calls: list[tuple[list[str], dict]] = []

            def fake_browser_popen(args, **kwargs):
                browser_calls.append(list(args))
                return types.SimpleNamespace(pid=9876)

            def fake_helper_popen(args, **kwargs):
                helper_calls.append((list(args), dict(kwargs)))
                return types.SimpleNamespace(pid=9877)

            with patch.object(eb, '_is_windows', return_value=True), \
                    patch.object(tzh, 'allocate_loopback_port', return_value=45678):
                cmd = eb.launch_isolated_browser(
                    browser, profile, 17897, timezone='America/Los_Angeles', locale='en-US',
                    popen=fake_browser_popen, helper_popen=fake_helper_popen,
                )

            self.assertEqual(len(browser_calls), 1)
            self.assertIn('--remote-debugging-port=45678', cmd)
            self.assertIn('--remote-debugging-address=127.0.0.1', cmd)
            self.assertIn('--lang=en-US', cmd)
            self.assertEqual(len(helper_calls), 1)
            hcmd = helper_calls[0][0]
            self.assertIn('--port', hcmd)
            self.assertIn('45678', hcmd)
            self.assertIn('--tz', hcmd)
            self.assertIn('America/Los_Angeles', hcmd)
            self.assertIn('--locale', hcmd)
            self.assertIn('en-US', hcmd)
            self.assertIn('--browser-pid', hcmd)
            self.assertIn('9876', hcmd)

            # Invalid timezone rejects CDP launch & helper spawn.
            browser_calls.clear()
            helper_calls.clear()
            with patch.object(eb, '_is_windows', return_value=True):
                bad_cmd = eb.launch_isolated_browser(
                    browser, profile, 17897, timezone='../../bad;tz', locale='en-US',
                    popen=fake_browser_popen, helper_popen=fake_helper_popen,
                )
            self.assertFalse(any(a.startswith('--remote-debugging-port=') for a in bad_cmd))
            self.assertEqual(helper_calls, [])

    def test_loopback_cdp_helper_applies_overrides_and_exits_cleanly(self):
        srv = _MockCdpServer()
        srv.start()
        try:
            rc = tzh.run_tz_helper(
                srv.port, 'Asia/Tokyo', 'ja-JP', wait_timeout=5.0, poll_interval=0.05,
            )
            self.assertEqual(rc, 0)
            self.assertIsNone(srv.ws_error)
            self.assertTrue(srv.done.is_set())
            self.assertTrue(srv.pong_received.is_set())

            tz_calls = [
                (m.get('sessionId'), m.get('params'))
                for m in srv.received
                if m.get('method') == 'Emulation.setTimezoneOverride'
            ]
            loc_calls = [
                (m.get('sessionId'), m.get('params'))
                for m in srv.received
                if m.get('method') == 'Emulation.setLocaleOverride'
            ]
            self.assertEqual(tz_calls, [
                ('sess-1', {'timezoneId': 'Asia/Tokyo'}),
                ('sess-2', {'timezoneId': 'Asia/Tokyo'}),
            ])
            self.assertEqual(loc_calls, [
                ('sess-1', {'locale': 'ja-JP'}),
                ('sess-2', {'locale': 'ja-JP'}),
            ])
            # Ensure service_worker target was ignored.
            attach_targets = [
                m.get('params', {}).get('targetId')
                for m in srv.received
                if m.get('method') == 'Target.attachToTarget'
            ]
            self.assertNotIn('sw-1', attach_targets)
        finally:
            srv.close()

    def test_cdp_helper_validation_and_dead_pid_exit(self):
        self.assertEqual(tzh.run_tz_helper(0, 'Asia/Tokyo'), 2)
        self.assertEqual(tzh.run_tz_helper(9222, '../bad'), 2)
        self.assertEqual(tzh.run_tz_helper(9222, 'Asia/Tokyo', 'bad locale'), 2)

        bad_urls = [
            'ws://example.com:9222/devtools/browser/1',
            'ws://localhost:9222/devtools/browser/1',
            'wss://127.0.0.1:9222/devtools/browser/1',
            'ws://127.0.0.1:9333/devtools/browser/1',
            'ws://user:pass@127.0.0.1:9222/devtools/browser/1',
            'ws://127.0.0.1:9222/devtools/browser/1#frag',
            'ws://127.0.0.1:9222/devtools/browser/1\r\nEvil: 1',
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    tzh._validate_loopback_ws_url(url, 9222)
        self.assertEqual(
            tzh._validate_loopback_ws_url('ws://127.0.0.1:9222/devtools/browser/abc', 9222),
            '/devtools/browser/abc',
        )

        # Dead browser PID exits immediately with code 0 without hanging.
        free_port = tzh.allocate_loopback_port()
        with patch.object(tzh, '_is_pid_alive', return_value=False):
            self.assertEqual(
                tzh.run_tz_helper(free_port, 'Asia/Tokyo', browser_pid=99999, wait_timeout=5.0),
                0,
            )

    def test_find_tz_helper_command_source_and_pyz_layouts(self):
        src_cmd = tzh.find_tz_helper_command(9222, 'Asia/Tokyo', 'ja-JP', browser_pid=123)
        self.assertEqual(src_cmd[0], sys.executable)
        self.assertEqual(src_cmd[1], '-B')
        self.assertTrue(src_cmd[2].endswith('egress_tz_helper.py'))
        self.assertIn('--browser-pid', src_cmd)

        with tempfile.TemporaryDirectory() as td:
            fake_pyz = Path(td) / 'setup.pyz'
            fake_pyz.write_bytes(b'PK')
            fake_loader = types.SimpleNamespace(archive=str(fake_pyz))
            orig_is_file = Path.is_file

            def selective_is_file(self_path: Path) -> bool:
                if self_path.name == 'egress_tz_helper.py':
                    return False
                return orig_is_file(self_path)

            with patch.object(tzh, '__loader__', fake_loader, create=True), \
                    patch.object(Path, 'is_file', selective_is_file):
                pyz_cmd = tzh.find_tz_helper_command(9222, 'Asia/Tokyo', 'ja-JP')
            self.assertEqual(pyz_cmd[:3], [sys.executable, '-B', '-c'])
            self.assertEqual(pyz_cmd[4], str(fake_pyz.resolve()))
            self.assertIn('--port', pyz_cmd)

    def test_macos_install_browser_brew_dmg_and_fallback(self):
        class _FakeResp:
            def __init__(self, data: bytes, url: str = eb.CHROME_MAC_DMG_URL, cl: str | None = None):
                self._bio = io.BytesIO(data)
                self._url = url
                self.headers = {'Content-Length': cl} if cl is not None else {}

            def read(self, n: int = -1) -> bytes:
                return self._bio.read(n)

            def geturl(self) -> str:
                return self._url

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            chrome_info = eb.BrowserInfo('chrome', 'chromium', 'Google Chrome', Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'))

            # 1. Brew succeeds -> 'installed'
            brew_calls: list[list[str]] = []

            def fake_brew_runner(argv, **kwargs):
                brew_calls.append(list(argv))
                return subprocess.CompletedProcess(argv, 0)

            import macos_support
            with patch.object(eb.sys, 'platform', 'darwin'), \
                    patch.object(eb, '_is_windows', return_value=False), \
                    patch.object(macos_support, 'find_homebrew', return_value=Path('/opt/homebrew/bin/brew')), \
                    patch.object(eb, 'detect_browser', return_value=chrome_info):
                self.assertEqual(eb.install_browser(home=home, runner=fake_brew_runner), 'installed')
            self.assertEqual(
                [[a.replace('\\', '/') if i == 0 else a for i, a in enumerate(call)] for call in brew_calls],
                [['/opt/homebrew/bin/brew', 'install', '--cask', 'google-chrome']],
            )

            # 2. No brew -> downloads official DMG to ~/Downloads/googlechrome.dmg and opens it
            run_calls: list[list[str]] = []

            def fake_open_runner(argv, **kwargs):
                run_calls.append(list(argv))
                return subprocess.CompletedProcess(argv, 0)

            seen_urls: list[str] = []

            def fake_opener(req, timeout=60.0):
                seen_urls.append(req.full_url)
                return _FakeResp(b'FAKE_DMG_BYTES')

            with patch.object(eb.sys, 'platform', 'darwin'), \
                    patch.object(eb, '_is_windows', return_value=False), \
                    patch.object(macos_support, 'find_homebrew', return_value=None):
                res = eb.install_browser(home=home, runner=fake_open_runner, opener=fake_opener)
            self.assertEqual(res, 'opened')
            self.assertEqual(seen_urls, [eb.CHROME_MAC_DMG_URL])
            dmg_file = home / 'Downloads/googlechrome.dmg'
            self.assertTrue(dmg_file.is_file())
            self.assertEqual(dmg_file.read_bytes(), b'FAKE_DMG_BYTES')
            self.assertEqual(run_calls, [['/usr/bin/open', str(dmg_file)]])

            # 3. Allowlist & size cap reject untrusted host / non-HTTPS / oversized DMG
            self.assertIsNone(eb._download_macos_chrome_dmg(home, url='http://dl.google.com/chrome.dmg', opener=fake_opener))
            self.assertIsNone(eb._download_macos_chrome_dmg(home, url='https://evil.example/chrome.dmg', opener=fake_opener))
            self.assertIsNone(eb._download_macos_chrome_dmg(
                home,
                opener=lambda req, timeout=60.0: _FakeResp(b'x' * 32),
                max_bytes=16,
            ))

            # 4. Download fails -> falls back to open_browser(CHROME_DOWNLOAD_URL)
            opened_urls: list[str] = []
            with patch.object(eb.sys, 'platform', 'darwin'), \
                    patch.object(eb, '_is_windows', return_value=False), \
                    patch.object(macos_support, 'find_homebrew', return_value=None):
                res_fb = eb.install_browser(
                    home=home,
                    opener=lambda req, timeout=60.0: (_ for _ in ()).throw(OSError('offline')),
                    open_browser=lambda u: opened_urls.append(u) or True,
                )
            self.assertEqual(res_fb, 'opened')
            self.assertEqual(opened_urls, [eb.CHROME_DOWNLOAD_URL])

    def test_chromium_use_mock_keychain_only_on_darwin(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            chrome = root / 'Google Chrome'
            chrome.write_text('#!/bin/sh\n', encoding='utf-8')
            browser = eb.BrowserInfo('chrome', 'chromium', 'Google Chrome', chrome)
            profile = root / 'browser-profile'

            darwin_cmd = eb.browser_launch_command(browser, profile, 17897, sys_platform='darwin')
            linux_cmd = eb.browser_launch_command(browser, profile, 17897, sys_platform='linux')
            win_cmd = eb.browser_launch_command(browser, profile, 17897, sys_platform='win32')

            self.assertIn('--use-mock-keychain', darwin_cmd)
            self.assertNotIn('--use-mock-keychain', linux_cmd)
            self.assertNotIn('--use-mock-keychain', win_cmd)

            ff = root / 'firefox'
            ff.write_text('#!/bin/sh\n', encoding='utf-8')
            ff_browser = eb.BrowserInfo('firefox', 'firefox', 'Mozilla Firefox', ff)
            ff_cmd = eb.browser_launch_command(ff_browser, profile, 17897, sys_platform='darwin')
            self.assertNotIn('--use-mock-keychain', ff_cmd)

    def test_macos_detect_browser_checks_user_applications(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            user_chrome = home / 'Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
            user_chrome.parent.mkdir(parents=True)
            user_chrome.write_text('#!/bin/sh\n', encoding='utf-8')
            user_chrome.chmod(0o755)
            orig_is_file = Path.is_file

            def hide_system_apps(self_path: Path) -> bool:
                if str(self_path).startswith('/Applications'):
                    return False
                return orig_is_file(self_path)

            with patch.object(eb.sys, 'platform', 'darwin'), \
                    patch.object(eb, '_is_windows', return_value=False), \
                    patch.object(Path, 'is_file', hide_system_apps):
                detected = eb.detect_browser(home)
            self.assertIsNotNone(detected)
            self.assertEqual(detected.id, 'chrome')
            self.assertEqual(detected.executable, user_chrome)

    def test_macos_dmg_proxy_allowlist_and_direct_fallback(self):
        class _FakeResp:
            def __init__(self, data: bytes, url: str = eb.CHROME_MAC_DMG_URL):
                self._bio = io.BytesIO(data)
                self._url = url
                self.headers = {'Content-Length': str(len(data))}

            def read(self, n: int = -1) -> bytes:
                return self._bio.read(n)

            def geturl(self) -> str:
                return self._url

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            # 1. Proxy configured with ProxyHandler and falls back to direct on proxy error
            built_handlers: list[list] = []
            open_attempts: list[bool] = []

            def fake_build_opener(*handlers):
                built_handlers.append(list(handlers))
                has_proxy = any(isinstance(h, eb.ProxyHandler) for h in handlers)

                class _FakeOpener:
                    def open(self, req, timeout=60.0):
                        open_attempts.append(has_proxy)
                        if has_proxy:
                            raise OSError('proxy unavailable')
                        return _FakeResp(b'DIRECT_OK')

                return _FakeOpener()

            with patch.object(eb, 'build_opener', side_effect=fake_build_opener):
                dmg = eb._download_macos_chrome_dmg(home, proxy_port=17962)

            self.assertIsNotNone(dmg)
            self.assertEqual(dmg.read_bytes(), b'DIRECT_OK')
            self.assertEqual(open_attempts, [True, False])
            proxy_handlers = [h for h in built_handlers[0] if isinstance(h, eb.ProxyHandler)]
            self.assertEqual(len(proxy_handlers), 1)
            self.assertEqual(
                proxy_handlers[0].proxies,
                {'https': 'http://127.0.0.1:17962', 'http': 'http://127.0.0.1:17962'},
            )
            self.assertTrue(any(isinstance(h, eb._AllowlistedHttpsRedirectHandler) for h in built_handlers[0]))
            self.assertFalse(any(isinstance(h, eb.ProxyHandler) for h in built_handlers[1]))

            # 2. Disallowed redirect fails closed without direct fallback
            open_attempts.clear()

            def fake_redirect_reject_opener(*handlers):
                has_proxy = any(isinstance(h, eb.ProxyHandler) for h in handlers)

                class _RejectOpener:
                    def open(self, req, timeout=60.0):
                        open_attempts.append(has_proxy)
                        return _FakeResp(b'EVIL', url='https://evil.example/googlechrome.dmg')

                return _RejectOpener()

            with patch.object(eb, 'build_opener', side_effect=fake_redirect_reject_opener):
                self.assertIsNone(eb._download_macos_chrome_dmg(home, proxy_port=17962))
            self.assertEqual(open_attempts, [True])

            # 3. Brew install passes HTTPS_PROXY / HTTP_PROXY when proxy_port is valid
            brew_envs: list[dict] = []

            def fake_brew_runner(argv, **kwargs):
                brew_envs.append(dict(kwargs.get('env') or {}))
                return subprocess.CompletedProcess(argv, 0)

            chrome_info = eb.BrowserInfo('chrome', 'chromium', 'Google Chrome', Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'))
            import macos_support
            with patch.object(eb.sys, 'platform', 'darwin'), \
                    patch.object(eb, '_is_windows', return_value=False), \
                    patch.object(macos_support, 'find_homebrew', return_value=Path('/opt/homebrew/bin/brew')), \
                    patch.object(eb, 'detect_browser', return_value=chrome_info):
                status = eb.install_browser(home=home, runner=fake_brew_runner, proxy_port=17962)
            self.assertEqual(status, 'installed')
            self.assertEqual(brew_envs[0].get('HTTPS_PROXY'), 'http://127.0.0.1:17962')
            self.assertEqual(brew_envs[0].get('HTTP_PROXY'), 'http://127.0.0.1:17962')


if __name__ == '__main__':
    unittest.main()
