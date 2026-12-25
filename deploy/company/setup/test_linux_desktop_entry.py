import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch
import unittest

import build_linux
import linux_desktop_entry


def old_cli(home):
    return f'#!/bin/sh\nexec /usr/bin/python3 -I "{home}/.local/share/aurelis-setup/setup.pyz" --cli "$@"\n'.encode()


def old_entry(home):
    return f"""[Desktop Entry]
Type=Application
Name=AURELIS 接入
Exec=/usr/bin/python3 -I "{home}/.local/share/aurelis-setup/setup.pyz"
Icon=applications-development
Categories=Development;
Terminal=false
""".encode()


@unittest.skipUnless(os.name == 'posix', 'POSIX only')
class LinuxDesktopEntryTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / '测试 home'
        self.apps = self.home / '.local/share/applications'
        self.apps.mkdir(parents=True)
        for directory in (self.home, self.home / '.local', self.apps.parent, self.apps):
            directory.chmod(0o700)
        self.entry = self.apps / 'aurelis-setup.desktop'
        self.backup = self.apps / '.aurelis-setup.desktop.legacy'
        self.old_archive = self.home / '.local/share/aurelis-setup/setup.pyz'
        self.old_archive.parent.mkdir()
        self.old_archive.write_bytes(b'legacy archive')
        self.entry.write_bytes(old_entry(self.home))
        self.entry.chmod(0o644)

    def test_verified_legacy_entry_is_backed_up_and_can_be_restored(self):
        self.assertTrue(linux_desktop_entry.retire_legacy(self.home))
        self.assertFalse(self.entry.exists())
        self.assertEqual(old_entry(self.home), self.backup.read_bytes())
        self.assertEqual(b'legacy archive', self.old_archive.read_bytes())
        self.assertFalse(linux_desktop_entry.retire_legacy(self.home))
        self.backup.rename(self.entry)
        self.assertEqual(old_entry(self.home), self.entry.read_bytes())

    def test_retry_finishes_interrupted_migration(self):
        os.link(self.entry, self.backup)
        self.assertTrue(linux_desktop_entry.retire_legacy(self.home))
        self.assertFalse(self.entry.exists())
        self.assertEqual(old_entry(self.home), self.backup.read_bytes())

    def test_failed_gui_cli_and_archive_outside_system_do_not_migrate(self):
        launch = str(linux_desktop_entry.SYSTEM_ARCHIVE)
        with patch.object(linux_desktop_entry, 'retire_legacy') as retire:
            for argv, result in [([launch], 2), ([launch, '--cli'], 0), (['/tmp/setup.pyz'], 0)]:
                with patch('sys.argv', argv):
                    self.assertEqual(result, linux_desktop_entry.finish_gui(result))
            retire.assert_not_called()

    def test_custom_entry_and_existing_backup_are_preserved(self):
        custom = old_entry(self.home) + b'Comment=User customization\n'
        self.entry.write_bytes(custom)
        self.assertFalse(linux_desktop_entry.retire_legacy(self.home))
        self.assertEqual(custom, self.entry.read_bytes())
        self.entry.write_bytes(old_entry(self.home))
        self.backup.write_bytes(b'unrelated backup')
        self.assertFalse(linux_desktop_entry.retire_legacy(self.home))
        self.assertEqual(old_entry(self.home), self.entry.read_bytes())
        self.assertEqual(b'unrelated backup', self.backup.read_bytes())

    def test_cli_shadow_is_retired_and_custom_wrapper_is_unchanged(self):
        bin_dir = self.home / '.local/bin'
        bin_dir.mkdir(mode=0o700)
        cli = bin_dir / 'aurelis-setup'
        backup = bin_dir / '.aurelis-setup.legacy'
        cli.write_bytes(b'#!/bin/sh\nexit 1\n')
        cli.chmod(0o755)
        self.assertTrue(linux_desktop_entry.retire_legacy(self.home))
        self.assertEqual(cli.read_bytes(), b'#!/bin/sh\nexit 1\n')
        self.assertFalse(backup.exists())
        cli.write_bytes(old_cli(self.home))
        self.assertTrue(linux_desktop_entry.retire_legacy(self.home))
        self.assertFalse(cli.exists())
        self.assertEqual(backup.read_bytes(), old_cli(self.home))
        self.assertTrue(os.access(backup, os.X_OK))
        backup.rename(cli)
        self.assertEqual(cli.read_bytes(), old_cli(self.home))

    def test_symlink_and_hardlink_are_preserved(self):
        target = self.root / 'other.desktop'
        self.entry.rename(target)
        self.entry.symlink_to(target)
        self.assertFalse(linux_desktop_entry.retire_legacy(self.home))
        self.assertTrue(self.entry.is_symlink())
        self.entry.unlink()
        os.link(target, self.entry)
        self.assertFalse(linux_desktop_entry.retire_legacy(self.home))
        self.assertTrue(self.entry.samefile(target))
        self.assertEqual(old_entry(self.home), target.read_bytes())

    def test_symlinked_parent_is_preserved(self):
        target = self.root / 'other-applications'
        self.apps.rename(target)
        self.apps.symlink_to(target, target_is_directory=True)
        self.assertFalse(linux_desktop_entry.retire_legacy(self.home))
        self.assertEqual(old_entry(self.home), (target / self.entry.name).read_bytes())

    @unittest.skipUnless(sys.platform == 'linux' and shutil.which('dpkg-deb'), 'Linux dpkg-deb only')
    def test_deb_installs_visible_entry_and_hidden_pinned_alias(self):
        package = build_linux.universal_package(self.root / 'out')
        extracted = self.root / 'package'
        subprocess.run(['dpkg-deb', '-x', package, extracted], check=True)
        applications = extracted / 'usr/share/applications'
        visible = (applications / 'aurelis-setup-assistant.desktop').read_text()
        alias = (applications / 'aurelis-setup.desktop').read_text()
        self.assertIn('Name=AURELIS 接入助手\n', visible)
        self.assertNotIn('NoDisplay=', visible)
        self.assertEqual(alias, visible + 'NoDisplay=true\n')
        self.assertIn('Exec=/usr/bin/python3 -I /usr/share/aurelis-setup/setup.pyz\n', alias)

    def test_gio_loads_new_entry_despite_legacy_override(self):
        try:
            subprocess.run(['/usr/bin/python3', '-c', 'from gi.repository import Gio'],
                           capture_output=True, check=True)
        except (FileNotFoundError, subprocess.CalledProcessError):
            self.skipTest('GIO bindings unavailable')
        local_share = self.apps.parent
        system_share = self.root / 'usr/share'
        applications = system_share / 'applications'
        applications.mkdir(parents=True)
        for name, hidden in [(linux_desktop_entry.ASSISTANT_ID, False), (self.entry.name, True)]:
            (applications / name).write_text(linux_desktop_entry.desktop_entry(
                'AURELIS 接入助手', str(linux_desktop_entry.SYSTEM_ARCHIVE), hidden=hidden))

        def resolve():
            return subprocess.check_output(['/usr/bin/python3', '-c', '''
from gi.repository import Gio
for name in ("aurelis-setup-assistant.desktop", "aurelis-setup.desktop"):
    app = Gio.DesktopAppInfo.new(name)
    print(app.get_commandline(), app.should_show())
'''], env={**os.environ, 'XDG_DATA_HOME': str(local_share), 'XDG_DATA_DIRS': str(system_share)},
                text=True).splitlines()

        self.assertEqual([
            '/usr/bin/python3 -I /usr/share/aurelis-setup/setup.pyz True',
            f'/usr/bin/python3 -I "{self.old_archive}" True',
        ], resolve())
        self.assertTrue(linux_desktop_entry.retire_legacy(self.home))
        self.assertEqual([
            '/usr/bin/python3 -I /usr/share/aurelis-setup/setup.pyz True',
            '/usr/bin/python3 -I /usr/share/aurelis-setup/setup.pyz False',
        ], resolve())


if __name__ == '__main__':
    unittest.main()
