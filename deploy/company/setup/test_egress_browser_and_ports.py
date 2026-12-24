"""Regression tests for Firefox isolated-browser relaunch and POSIX TIME_WAIT port stability."""
from __future__ import annotations

import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

import egress_browser as eb
import egress_profile as ep


class EgressBrowserAndPortStabilityTests(unittest.TestCase):
    def test_firefox_launch_omits_no_remote_and_strips_moz_remote_env(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ff = root / 'firefox'
            ff.write_text('#!/bin/sh\n', encoding='utf-8')
            browser = eb.BrowserInfo('firefox', 'firefox', 'Mozilla Firefox', ff)
            profile = eb.prepare_isolated_browser(browser, root / 'state', 'demo-line', 17897)

            cmd = eb.browser_launch_command(browser, profile, 17897)
            self.assertEqual(cmd, [str(ff), '--profile', str(profile)])
            self.assertNotIn('--no-remote', cmd)
            self.assertNotIn('--new-instance', cmd)

            captured_env: dict[str, str] = {}

            def fake_popen(args, **kwargs):
                captured_env.update(kwargs.get('env') or {})
                return None

            with patch.dict(os.environ, {'MOZ_NO_REMOTE': '1', 'MOZ_NEW_INSTANCE': '1'}):
                eb.launch_isolated_browser(browser, profile, 17897, popen=fake_popen)
            self.assertNotIn('MOZ_NO_REMOTE', captured_env)
            self.assertNotIn('MOZ_NEW_INSTANCE', captured_env)

    def test_is_local_port_free_blocks_active_listener_and_allows_posix_time_wait(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(('127.0.0.1', 0))
            srv.listen(4)
            busy_port = srv.getsockname()[1]
            self.assertFalse(ep.is_local_port_free(busy_port))
        if os.name != 'nt':
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                srv.settimeout(2.0)
                srv.bind(('127.0.0.1', 0))
                srv.listen(4)
                tw_port = srv.getsockname()[1]
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as cli:
                    cli.settimeout(2.0)
                    cli.connect(('127.0.0.1', tw_port))
                    conn, _ = srv.accept()
                    conn.sendall(b'x')
                    self.assertEqual(cli.recv(1), b'x')
                    conn.close()
                    srv.close()
                    cli.close()
            self.assertTrue(ep.is_local_port_free(tw_port, os_name='posix'))

    def test_bring_to_front_raises_temporarily_and_releases_topmost(self):
        import ui_theme

        calls: list[tuple] = []
        scheduled: list = []

        class FakeWin:
            def deiconify(self):
                calls.append(('deiconify',))

            def lift(self):
                calls.append(('lift',))

            def attributes(self, name, val):
                calls.append(('attributes', name, val))

            def focus_force(self):
                calls.append(('focus_force',))

            def winfo_exists(self):
                return True

            def after(self, ms, fn):
                calls.append(('after', ms))
                scheduled.append(fn)

        win = FakeWin()
        with patch.object(ui_theme.os, 'name', 'posix'):
            ui_theme.bring_to_front(win, hold_ms=300)
        self.assertIn(('attributes', '-topmost', True), calls)
        self.assertIn(('lift',), calls)
        self.assertIn(('focus_force',), calls)
        self.assertEqual(len(scheduled), 1)
        scheduled[0]()
        self.assertIn(('attributes', '-topmost', False), calls)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux XDG symlinked ~/.local behavior')
    def test_linux_fleet_allows_user_owned_symlinked_dot_local_but_rejects_unsafe_targets(self):
        import linux_setup as ls
        from engine import SetupError

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / 'home'
            home.mkdir(mode=0o700)
            target_local = home / 'workspace/.desktop-apps/local'
            (target_local / 'share').mkdir(parents=True, mode=0o700)
            target_local.chmod(0o700)
            (target_local / 'share').chmod(0o700)
            (home / '.local').symlink_to(target_local)

            app = ls.LinuxFleet(home, 'unified', None, unified=True)
            self.assertEqual(app.clients(), {})
            self.assertEqual(app.menu, target_local / 'share/applications')

            # World-writable symlink target must STILL be rejected!
            target_local.chmod(0o777)
            try:
                unsafe_app = ls.LinuxFleet(home, 'unified', None, unified=True)
                with self.assertRaises(SetupError):
                    unsafe_app.clients()
            finally:
                target_local.chmod(0o700)

    def test_msi_version_matches_release_series(self):
        import build_windows_msi as msi
        self.assertRegex(msi.MSI_VERSION, r'^2\.0\.(?:0|[1-9][0-9]*)$')
        self.assertGreaterEqual(int(msi.MSI_VERSION.rsplit('.', 1)[1]), 6)

    def test_opencode_launcher_handles_long_userprofile_paths_with_dollar_and_spaces(self):
        import base64
        import json
        import profiles

        # 140+ char Windows USERPROFILE containing spaces and literal '$'
        long_home = Path(tempfile.gettempdir()) / ('Users_Enterprise Domain $User ' + 'a' * 110)
        root = long_home / 'AppData/Local/AURELIS/Profiles/unified'
        cmd = long_home / 'AppData/Roaming/npm/opencode.cmd'
        cfg = root / 'opencode/config/opencode.json'
        settings = {cfg: json.dumps({'provider': {'aurelis': {}}})}
        launcher = profiles._personal_launcher(
            long_home, root, 'opencode', cmd, settings, unified=True,
        )
        encoded = launcher.split(b'-EncodedCommand ')[1].splitlines()[0]
        self.assertLess(len(encoded), 7000)
        script = base64.b64decode(encoded).decode('utf-16-le')
        # Profile path must appear in single-quoted $p assignment only once, not repeated 9x
        self.assertEqual(script.count(str(root / 'opencode')), 1)
        self.assertIn("$env:APPDATA = Join-Path $p 'roaming'", script)
        self.assertIn("$env:OPENCODE_CONFIG = Join-Path $p ", script)
        # Single-quoted literal preserves '$' safely without PowerShell expansion
        self.assertIn("$p = '", script)

    def test_opencode_major_passes_create_no_window_on_windows(self):
        import linux_profiles as lp

        seen_kwargs: dict = {}
        concrete_path = type(Path())

        class FakeCompleted:
            stdout = 'opencode v2.1.0\n'

        def fake_run(cmd, **kwargs):
            seen_kwargs.update(kwargs)
            return FakeCompleted()

        exe_path = str(Path(tempfile.gettempdir()) / 'opencode.exe')
        with patch.object(lp, 'Path', concrete_path), \
                patch.object(lp.os, 'name', 'nt'), \
                patch.object(lp.subprocess, 'CREATE_NO_WINDOW', 0x08000000, create=True), \
                patch.object(lp.subprocess, 'run', side_effect=fake_run):
            major = lp._opencode_major(exe_path)
        self.assertEqual(major, 2)
        self.assertEqual(seen_kwargs.get('creationflags'), 0x08000000)

    def test_bundled_ca_roots_loaded_into_strict_tls_context_and_pyz(self):
        import ssl
        import zipfile
        import build_windows
        import engine

        pem = engine._bundled_ca_pem()
        self.assertIsNotNone(pem)
        self.assertIn('ISRG Root X1', pem)
        self.assertIn('GTS Root R4', pem)
        self.assertIn('DigiCert Global Root G2', pem)

        # Standalone empty SSLContext loaded ONLY with bundled ca-roots.pem must load >= 20 CA certs
        isolated = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        isolated.load_verify_locations(cadata=pem)
        self.assertGreaterEqual(isolated.cert_store_stats()['x509_ca'], 20)

        # engine.tls_context(load_bundled_roots=True) stays strictly verified
        ctx = engine.tls_context(load_bundled_roots=True)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)

        # Universal setup.pyz must bundle ca-roots.pem so fresh Windows 11 works offline from Windows Update CTL
        with tempfile.TemporaryDirectory() as td:
            pyz = Path(td) / 'setup.pyz'
            build_windows.make_application(pyz, universal=True)
            with zipfile.ZipFile(pyz) as zf:
                self.assertIn('ca-roots.pem', zf.namelist())
                bundled_pem = zf.read('ca-roots.pem').decode('ascii')
            self.assertIn('ISRG Root X1', bundled_pem)


if __name__ == '__main__':
    unittest.main()
