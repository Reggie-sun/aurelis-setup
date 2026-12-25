"""Windows managed DSH shortcut migration and interrupted-write regression."""
import base64
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from configure import ConfigError, _digest, _replace, _record
from genai import _powershell_text
from profiles import _dsh_windows_launch, _isolated_entry, _personal_launcher
from windows_dsh import MIGRATION, migrate_bound, migrate_line


class ManagedDshMigrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="Aurelis migration ' ")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        local = self.home / 'Local'
        self.state = local / 'AURELIS/Setup/unified'
        self.bound = self.state / 'setup.pyz'
        self.local = local
        self.state.mkdir(parents=True)
        self.desktop = self.home / 'Desktop'
        self.desktop.mkdir()
        self.manifest = self.state / 'installed.json'
        self.pending = self.state / 'pending.json'
        self.launcher = _isolated_entry(self.desktop, 'dsh', unified=True)
        self.settings = self.state / 'profiles/dsh/cordis.patch.yml'
        self.settings.parent.mkdir(parents=True)
        self.settings.write_bytes(b'fixture configuration\n')
        self.command = self.home / 'bin/dsh.cmd'
        generated = _personal_launcher(self.home, self.state/'profiles', 'dsh', self.command, {}, unified=True)
        payload = generated.split(b'-EncodedCommand ', 1)[1].splitlines()[0]
        new_lines = _dsh_windows_launch('& '+_powershell_text(str(self.command)))
        old_line = '& ' + _powershell_text(str(self.command)) + " '--profile' 'tui'"
        old_text = base64.b64decode(payload).decode('utf-16-le').replace('\r\n'.join(new_lines), old_line)
        self.old = generated.replace(payload, base64.b64encode(old_text.encode('utf-16-le')))
        self.new = generated
        self.launcher.write_bytes(self.old)
        self._manifest()

    def _manifest(self):
        self.snapshot = json.dumps(dict(line='unified', key='unchanged-key-binding', files={
            str(self.launcher): _record(self.launcher, None, self.old),
            str(self.settings): _record(self.settings, b'older settings', self.settings.read_bytes()),
        })).encode()
        self.manifest.write_bytes(self.snapshot)

    def test_migrates_owned_launcher_and_retains_existing_rollback_record(self):
        self.assertEqual(migrate_bound(self.bound, self.home, self.local), 1)
        self.assertEqual(self.launcher.read_bytes(), self.new)
        prior = json.loads(self.snapshot)
        prior['files'][str(self.launcher)]['after_hash'] = _digest(self.new)
        self.assertEqual(json.loads(self.manifest.read_bytes()), prior)
        self.assertEqual(self.settings.read_bytes(), b'fixture configuration\n')
        self.assertEqual(migrate_bound(self.bound, self.home, self.local), 0)
        self.assertFalse(self.pending.exists())

    def test_edited_untracked_and_unrelated_pending_are_preserved(self):
        self.launcher.write_bytes(self.old + b'echo user edit\r\n')
        unrelated = self.launcher.with_stem(self.launcher.stem + ' (2)')
        unrelated.write_bytes(self.old)
        self.assertEqual(migrate_line(self.state, self.home), 0)
        self.assertTrue(self.launcher.read_bytes().endswith(b'echo user edit\r\n'))
        self.assertEqual(unrelated.read_bytes(), self.old)
        self.launcher.write_bytes(self.old)
        self.pending.write_bytes(b'{"line":"unified"}')
        self.assertEqual(migrate_line(self.state, self.home), 0)
        self.assertEqual(self.pending.read_bytes(), b'{"line":"unified"}')
        self.assertEqual(self.launcher.read_bytes(), self.old)
        self.assertEqual(self.manifest.read_bytes(), self.snapshot)

    def test_noncanonical_manifest_path_is_left_untouched(self):
        data = json.loads(self.snapshot)
        entry = data['files'].pop(str(self.launcher))
        data['files'][str(self.desktop) + '/./' + self.launcher.name] = entry
        self.manifest.write_text(json.dumps(data))
        self.assertEqual(migrate_bound(self.bound, self.home, self.local), 0)
        self.assertFalse(self.pending.exists())
        self.assertEqual(self.launcher.read_bytes(), self.old)
        self.assertEqual(json.loads(self.manifest.read_bytes()), data)

    @unittest.skipIf(os.name == 'nt', 'ordinary Windows accounts can lack symlink privileges')
    def test_redirected_pending_is_preserved(self):
        outside = self.home / 'other.json'
        outside.write_bytes(b'{}')
        self.pending.symlink_to(outside)
        self.assertEqual(migrate_bound(self.bound, self.home, self.local), 0)
        self.assertTrue(self.pending.is_symlink())
        self.assertEqual(outside.read_bytes(), b'{}')
        self.assertEqual(self.launcher.read_bytes(), self.old)

    def test_failed_manifest_write_restores_previous_launcher_and_manifest(self):
        def fail_once(path, data, expected, *args):
            if path == self.manifest and data != self.snapshot:
                raise ConfigError('VERIFY_FAILED')
            return _replace(path, data, expected, *args)

        with patch('windows_dsh._replace', side_effect=fail_once):
            with self.assertRaises(ConfigError):
                migrate_line(self.state, self.home)
        self.assertEqual(self.launcher.read_bytes(), self.old)
        self.assertEqual(self.manifest.read_bytes(), self.snapshot)
        self.assertFalse(self.pending.exists())

    def test_interrupted_migration_recovers_before_retry(self):
        data = json.loads(self.snapshot)
        data['files'][str(self.launcher)]['after_hash'] = _digest(self.new)
        new_manifest = json.dumps(data).encode()
        self.pending.write_text(json.dumps(dict(line='unified', migration=MIGRATION, files={
            str(self.launcher): _record(self.launcher, self.old, self.new),
            str(self.manifest): _record(self.manifest, self.snapshot, new_manifest),
        })), encoding='utf-8')
        self.launcher.write_bytes(self.new)
        self.assertEqual(migrate_line(self.state, self.home), 1)
        self.assertEqual(self.launcher.read_bytes(), self.new)
        self.assertEqual(self.manifest.read_bytes(), new_manifest)
        self.assertFalse(self.pending.exists())

    @unittest.skipIf(os.name == 'nt', 'ordinary Windows accounts can lack symlink privileges')
    def test_redirected_shortcut_is_not_followed(self):
        outside = self.home / 'separate.cmd'
        outside.write_bytes(self.old)
        self.launcher.unlink()
        self.launcher.symlink_to(outside)
        self.assertEqual(migrate_bound(self.bound, self.home, self.local), 0)
        self.assertTrue(self.launcher.is_symlink())
        self.assertEqual(outside.read_bytes(), self.old)
        self.assertEqual(self.manifest.read_bytes(), self.snapshot)


if __name__ == '__main__':
    unittest.main()
