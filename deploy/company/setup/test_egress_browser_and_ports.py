"""Regression tests for Firefox isolated-browser relaunch and POSIX TIME_WAIT port stability."""
from __future__ import annotations

import os
from pathlib import Path
import socket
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


if __name__ == '__main__':
    unittest.main()
