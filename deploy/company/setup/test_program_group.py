import json
from pathlib import Path
import unittest
from unittest.mock import patch

import test_claude_line_windows as fixtures
from windows_claude import GPTFleet


class ProgramGroupTests(unittest.TestCase):
    def setUp(self):
        fixtures.WindowsDirectClaudeTests.setUp(self)
        self.enterContext(patch('genai.program_group', return_value=self.desktop))

    fetch = fixtures.WindowsDirectClaudeTests.fetch
    run_setup = fixtures.WindowsDirectClaudeTests.run_setup

    def use_programs(self):
        self.group = self.home / 'Redirected Programs' / 'AURELIS'
        self.enterContext(patch('genai.program_group', return_value=self.group))
        self.app = GPTFleet(self.home, self.home / '.codex', self.home / 'Setup', self.line,
                            route=self.line, models=(), isolated=True, read_key=self.values.get,
                            write_key=lambda name, value, expected=None: self.values.update({name: value}))

    def test_start_menu_only_and_repeat(self):
        self.use_programs()
        for _ in range(2):
            self.run_setup()
            self.assertEqual({p.name for p in self.desktop.iterdir()},
                             {'Claude Desktop · test-line.lnk'})
            self.assertEqual({p.name for p in self.group.iterdir()},
                             {'Claude Desktop · test-line.lnk', '一键清理 · test-line.lnk'})
        self.app.run(cleanup=True)
        self.assertFalse(list(self.group.iterdir()))
        self.assertFalse(list(self.desktop.iterdir()))

    def test_upgrade_moves_only_owned_and_keeps_collision(self):
        self.run_setup()
        old = self.app.claude_desktop_link
        user = self.desktop / 'AURELIS Setup.lnk'
        user.write_bytes(b'msi')
        edited = self.app.link
        edited.write_bytes(b'custom')
        self.use_programs()
        self.group.mkdir(parents=True)
        taken = self.group / 'Claude Desktop · test-line.lnk'
        taken.write_bytes(b'other')
        self.run_setup()
        self.assertFalse(old.exists())
        self.assertEqual(self.app.claude_desktop_link.name, 'Claude Desktop · test-line (2).lnk')
        self.assertEqual(self.app.claude_desktop_link.read_bytes(), b'claude-link')
        self.assertNotIn(str(edited), json.loads(self.app.manifest.read_bytes())['files'])
        self.app.run(cleanup=True)
        self.assertEqual(taken.read_bytes(), b'other')
        self.assertEqual(edited.read_bytes(), b'custom')
        self.assertEqual(user.read_bytes(), b'msi')

    def test_reconfigure_preserves_edited_menu_entry(self):
        self.use_programs()
        self.run_setup()
        edited = self.app.claude_desktop_link
        edited.write_bytes(b'user')
        self.run_setup()
        self.assertNotEqual(self.app.claude_desktop_link, edited)
        self.app.run(cleanup=True)
        self.assertEqual(edited.read_bytes(), b'user')

    def test_interrupted_migration_restores_original_shortcuts(self):
        import fleet
        self.run_setup()
        old = self.app.claude_desktop_link
        old_bytes = old.read_bytes()
        previous = self.app.manifest.read_bytes()
        self.use_programs()
        original = fleet._replace
        failed = False

        def interrupt(path, *args, **kwargs):
            nonlocal failed
            if path == self.app.manifest and not failed:
                failed = True
                raise OSError('interrupted')
            return original(path, *args, **kwargs)

        with patch('fleet._replace', side_effect=interrupt), self.assertRaises(fixtures.SetupError):
            self.run_setup()
        self.assertTrue(failed)
        self.assertEqual(old.read_bytes(), old_bytes)
        self.assertEqual(previous, self.app.manifest.read_bytes())
        self.assertFalse(self.app.pending.exists())
        self.assertFalse(list(self.group.glob('*.lnk')))

    def test_numbered_slots_full_does_not_touch_the_desktop(self):
        self.run_setup()
        old = self.app.claude_desktop_link
        previous = self.app.manifest.read_bytes()
        self.use_programs()
        self.group.mkdir(parents=True)
        for n in range(1, 10):
            suffix = '' if n == 1 else f' ({n})'
            (self.group / f'Claude Desktop · test-line{suffix}.lnk').write_bytes(b'other')
        with self.assertRaisesRegex(fixtures.SetupError, 'CONFIG_CONFLICT'):
            self.run_setup()
        self.assertEqual(old.read_bytes(), b'claude-link')
        self.assertEqual(previous, self.app.manifest.read_bytes())
        self.assertEqual([p.read_bytes() for p in self.group.iterdir()], [b'other'] * 9)
