"""Verify the actual desktop package metadata used by apt."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import build_linux


@unittest.skipUnless(sys.platform == 'linux' and shutil.which('dpkg-deb'), 'Linux dpkg-deb only')
class AssistantRequirements(unittest.TestCase):
    def test_apt_supplies_verifier_terminal_and_chinese_fonts(self):
        with tempfile.TemporaryDirectory() as folder:
            package = build_linux.universal_package(Path(folder))
            fields = subprocess.check_output(
                ['dpkg-deb', '-f', package, 'Depends', 'Recommends'], text=True)
            control = Path(folder) / 'control'
            subprocess.run(['dpkg-deb', '-e', package, control], check=True)
            self.assertTrue((control / 'prerm').stat().st_mode & 0o111)
        self.assertIn('ca-certificates', fields)
        self.assertIn('openssl', fields)
        self.assertIn('Recommends: xterm,', fields)
        self.assertIn('fonts-wqy-zenhei | fonts-noto-cjk', fields)


@unittest.skipUnless(os.name == 'posix', 'POSIX only')
class DownloadLimits(unittest.TestCase):
    def test_group_writable_root_rejected_before_download(self):
        import linux_apps
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            root = linux_apps.install_root(home)
            root.mkdir(parents=True)
            root.chmod(0o775)
            with patch.object(linux_apps.platform, 'machine', return_value='x86_64'), \
                    patch.object(linux_apps, '_fetch_node') as fetch, \
                    patch.object(linux_apps.subprocess, 'run') as run:
                with self.assertRaisesRegex(linux_apps.InstallError, '权限异常'):
                    linux_apps.install_cli(home, 'pi')
            fetch.assert_not_called()
            run.assert_not_called()
            self.assertEqual(list(root.iterdir()), [])

    def test_registry_stall_leaves_room_to_retry_and_no_partial_install(self):
        import linux_apps
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            linux_apps._install_root(home)
            linux_apps.runtime_bin(home).mkdir(parents=True)
            with patch.object(linux_apps.platform, 'machine', return_value='x86_64'), \
                    patch.object(linux_apps.subprocess, 'run',
                                 side_effect=subprocess.TimeoutExpired('npm', 300)) as run:
                with self.assertRaisesRegex(linux_apps.InstallError, '超时'):
                    linux_apps.install_cli(home, 'pi')
            args = run.call_args.args[0]
            self.assertEqual(args[args.index('--maxsockets') + 1], '6')
            self.assertEqual(args[args.index('--fetch-timeout') + 1], '30000')
            self.assertEqual(args[args.index('--fetch-retries') + 1], '1')
            self.assertIn('--strict-ssl=true', args)
            self.assertIn('--ignore-scripts', args)
            self.assertFalse((linux_apps.install_root(home) / 'pi').exists())


@unittest.skipUnless(sys.platform.startswith('linux'), 'Linux prerm only')
class PackageRemoval(unittest.TestCase):
    def invoke(self, env, action='remove', *, gid=1000, groups=()):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        import linux_prerm

        system = Mock(environ=env.copy())
        system.geteuid.return_value = 0
        system.getresuid.return_value = (1000,) * 3
        system.getresgid.return_value = (gid,) * 3
        system.getgroups.return_value = list(groups)
        account = SimpleNamespace(pw_name='qa', pw_dir='/home/qa', pw_gid=1000)
        update = Mock()
        with patch.object(linux_prerm, 'os', system), \
                patch.object(linux_prerm.pwd, 'getpwuid', return_value=account), \
                patch.object(sys, 'argv', ['prerm', action]), patch.object(sys, 'path', sys.path[:]), \
                patch.dict(sys.modules, assistant_update=update):
            linux_prerm.main()
        return system, update.uninstall_cleanup

    def test_only_remove_with_an_unambiguous_caller(self):
        sudo = dict(SUDO_UID='1000', SUDO_USER='qa')
        for env, action in [({}, 'remove'), (sudo, 'upgrade'), (sudo, 'deconfigure'),
                            (dict(sudo, PKEXEC_UID='1001'), 'remove'),
                            (dict(sudo, SUDO_USER='different'), 'remove'),
                            (dict(sudo, DPKG_ROOT='/foreign'), 'remove'),
                            (dict(SUDO_UID='0'), 'remove'), (dict(SUDO_UID='invalid'), 'remove')]:
            with self.subTest(env=env, action=action):
                system, clean = self.invoke(env, action)
                clean.assert_not_called()
                system.setuid.assert_not_called()

    def test_protect_users_if_drop_incomplete(self):
        for extra in (dict(gid=0), dict(groups=[0])):
            _, clean = self.invoke(dict(PKEXEC_UID='1000'), **extra)
            clean.assert_not_called()

    def test_clean_as_caller_with_sanitized_environment(self):
        for env in (dict(PKEXEC_UID='1000'), dict(SUDO_UID='1000', SUDO_USER='qa')):
            system, clean = self.invoke(dict(env, HOME='/root', PYTHONPATH='unused'))
            clean.assert_called_once_with()
            self.assertEqual(system.environ, dict(HOME='/home/qa', PATH='/usr/bin:/bin'))
            system.setgroups.assert_called_once_with([])
            system.setgid.assert_called_once_with(1000)
            system.setuid.assert_called_once_with(1000)


@unittest.skipUnless(sys.platform == 'linux', 'Linux only')
class LinuxTerminalSelection(unittest.TestCase):
    def test_zutty_without_its_bitmap_font_uses_installed_xterm_for_cli_only(self):
        import linux_apps
        import linux_setup
        import shlex
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            default = root / 'x-terminal-emulator'
            default.symlink_to(root / 'zutty')
            with patch.object(linux_apps, 'TERMINAL_LINK', default), \
                    patch.object(linux_apps, 'ZUTTY', root / 'zutty'), \
                    patch.object(linux_apps, 'FONT_DIR', root), \
                    patch.object(linux_apps.os, 'access', return_value=True):
                cli = linux_setup.entry('/dir with spaces/setup.pyz', 'CLI', '--launch codex', True).decode()
                self.assertIn('Terminal=false', cli)
                command = shlex.split(cli.split('Exec=')[1].splitlines()[0])
                self.assertEqual(command, ['/usr/bin/xterm', '-fa', 'monospace', '-e',
                                           sys.executable, '-I', '/dir with spaces/setup.pyz', '--launch', 'codex'])
                gui = linux_setup.entry('/setup.pyz', 'GUI', '--launch chatgpt')
                self.assertNotIn(b'xterm', gui)
                with patch.object(linux_apps.os, 'access', return_value=False):
                    self.assertIsNone(linux_apps.terminal_override())
                (root / '9x18.pcf.gz').touch()
                self.assertIsNone(linux_apps.terminal_override())
                (root / '9x18.pcf.gz').unlink()
                default.unlink()
                default.symlink_to(root / 'another-terminal')
                self.assertIsNone(linux_apps.terminal_override())
