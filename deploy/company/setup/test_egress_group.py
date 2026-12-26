"""Windows isolated browser shortcut ownership and migration tests."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import egress_setup as setup


class EgressGroupTests(TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.home = Path(root)
        self.group = self.home / 'Programs' / 'AURELIS'
        self.state = self.home / 'State'
        self.desktop = self.home / 'Desktop'
        self.desktop.mkdir()
        self.archive = self.state / 'setup.pyz'
        self.enterContext(patch('genai.program_group', return_value=self.group))
        self.enterContext(patch('fleet.write_link', side_effect=self.fake_link))

    @staticmethod
    def fake_link(path, target, args, directory, icon=None, icon_index=0):
        path.write_bytes(b'aurelis browser fixture')

    def create(self, previous=None, **options):
        hashes = {}
        paths = setup._create_browser_shortcuts(
            'demo-line', self.state, home=self.home, archive_path=self.archive,
            os_name='nt', previous_state=previous, shortcut_hashes=hashes, **options,
        )
        return {'shortcuts': paths, 'shortcut_hashes': hashes}

    def test_program_group_and_same_owned_shortcut_reused(self):
        created = self.create()
        link = self.group / '专属浏览器 · demo-line.lnk'
        self.assertEqual(created['shortcuts'], [str(link)])
        self.assertEqual(self.create(created), created)
        self.assertEqual(setup._remove_browser_shortcuts(created, os_name='nt'), [str(link)])
        self.assertFalse(link.exists())

    def test_foreign_and_edited_shortcuts_are_preserved(self):
        self.group.mkdir(parents=True)
        foreign = self.group / '专属浏览器 · demo-line.lnk'
        foreign.write_bytes(b'user')
        created = self.create()
        link, = map(Path, created['shortcuts'])
        self.assertEqual(link.name, '专属浏览器 · demo-line (2).lnk')
        link.write_bytes(b'user edited')
        self.assertEqual(setup._remove_browser_shortcuts(created, os_name='nt'), [])
        new = self.create(created)
        self.assertEqual(Path(new['shortcuts'][0]).name, '专属浏览器 · demo-line (3).lnk')
        self.assertEqual(foreign.read_bytes(), b'user')
        self.assertEqual(link.read_bytes(), b'user edited')

    def test_legacy_without_evidence_is_preserved_and_owned_old_is_removed(self):
        old = self.desktop / 'AURELIS 专属浏览器 · demo-line.lnk'
        old.write_bytes(b'unknown origin')
        legacy = {'shortcuts': [str(old)]}
        new = self.create(legacy)
        self.assertEqual(setup._remove_browser_shortcuts(legacy, os_name='nt', keep=new['shortcuts']), [])
        self.assertTrue(old.exists())
        owned_old = self.create(desktop_dir=self.desktop)
        new = self.create(owned_old)
        self.assertEqual(setup._remove_browser_shortcuts(owned_old, os_name='nt', keep=new['shortcuts']),
                         owned_old['shortcuts'])
        self.assertTrue(old.exists())

    def test_linux_existing_cleanup_behavior(self):
        path = self.desktop / 'aurelis-egress-demo-line.desktop'
        path.write_bytes(b'linux shortcut')
        self.assertEqual(setup._remove_browser_shortcuts({'shortcuts': [str(path)]}, os_name='posix'),
                         [str(path)])
