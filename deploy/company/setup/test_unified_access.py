import os
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import unittest
from unittest.mock import patch

from engine import SetupError
import unified_access as access

PERSONAL = 'sk-' + 'p' * 48
DEVICE = 'ar-line-acme-tech-' + 'a' * 32
AMBIGUOUS_DEVICE = 'ar-line-' + 'b' * 64


def catalog(line, route=None):
    slug = route or line
    return dict(id=line, setup={'linux': True, 'windows': True}, access=True,
                base_url=f'https://aurelisapi.com/subscription/{slug}/v1',
                device_base_url=f'https://aurelisapi.com/connect/{slug}/v1',
                features={'claude-gpt': ['gpt-6.3-astra']})


class UnifiedAccess(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch('pathlib.Path.home', return_value=self.home))
        self.enterContext(patch.dict(os.environ, {'LOCALAPPDATA': str(self.home / 'Local')}))
        self.enterContext(patch('assistant_update.start_background_check'))
        self.catalog = [catalog('acme-tech', 'acme')]
        self.options = access.sources(self.catalog, 'linux')

    def test_ambiguous_device_never_probes_other_enterprise(self):
        stores = access.public_catalogs([catalog('first'), catalog('second')], 'windows')
        options = access.sources(stores, 'windows')
        self.assertEqual(access.identify(PERSONAL, options), 'personal')
        self.assertEqual(access.identify(AMBIGUOUS_DEVICE, options, 'second'), 'second')
        for key, selected in ((AMBIGUOUS_DEVICE, None), (AMBIGUOUS_DEVICE, 'personal'), (PERSONAL, 'first'),
                              ('ambiguous-device-key', None), (AMBIGUOUS_DEVICE, 'unknown')):
            with self.assertRaises(SetupError):
                access.identify(key, options, selected)
        with self.assertRaises(ValueError):
            access.public_catalogs([catalog('first')]*2, 'linux')

    def test_one_linux_command_for_both_keys_no_key_in_command_or_retry(self):
        for key, name in ((PERSONAL, 'personal'), (DEVICE, 'acme-tech')):
            with patch.object(sys, 'argv', ['/app.pyz', '--cli', 'configure']), patch(
                    'getpass.getpass', return_value=key) as prompt, patch('linux_setup.main', return_value=0) as launch:
                self.assertEqual(access.linux_main('', self.catalog), 0)
                prompt.assert_called_once()
                self.assertEqual(launch.call_args.args[0], name)
                self.assertEqual(launch.call_args.kwargs['initial_key'], key)
                self.assertNotIn(key, sys.argv)
        with patch.object(sys, 'argv', ['/app.pyz', '--cli', 'configure']), patch(
                'getpass.getpass', return_value='invalid'), patch('linux_setup.main') as launch:
            self.assertEqual(access.linux_main('', self.catalog), 2)
            launch.assert_not_called()

    def test_saved_shortcuts_bind_exact_local_directory_and_do_not_ask_again(self):
        for win in (False, True):
            for name, folder in access.locations(self.options, win).items():
                with patch.object(sys, 'argv', [str(folder/'setup.pyz'), '--cleanup']):
                    self.assertEqual(access.resolve(self.options, win), (name, None))
            with patch.object(sys, 'argv', [str(self.home/'setup.pyz'), '--cleanup']):
                with self.assertRaises(SetupError):
                    access.resolve(self.options, win)

    def test_models_follows_only_saved_source_and_refuses_ambiguity(self):
        folders = access.locations(self.options, False)
        with patch.object(sys, 'argv', ['/app.pyz', '--cli', 'models']):
            self.assertEqual(access.resolve(self.options, False), ('personal', None))
            for name in ('acme-tech', 'personal'):
                folders[name].mkdir(parents=True)
                (folders[name] / 'installed.json').write_text('{}')
                expected = (name, None) if name == 'acme-tech' else None
                self.assertEqual(access.resolve(self.options, False), expected)
        with patch.object(sys, 'argv', ['/app.pyz', '--cli', '--source', 'personal', 'models']):
            self.assertEqual(access.resolve(self.options, False), ('personal', None))

    def test_windows_one_entry_binds_both_sources(self):
        for name, key in (('acme-tech', DEVICE), ('personal', PERSONAL)):
            with patch.object(sys, 'argv', ['/setup.pyz']), patch('unified_access.choose', return_value=(name,key)), \
                    patch('launcher.main', return_value=0) as launch:
                self.assertEqual(access.windows_main('', self.catalog), 0)
                self.assertEqual(launch.call_args.args[0], name)
                self.assertEqual(launch.call_args.kwargs['initial_key'], key)
                self.assertEqual(launch.call_args.kwargs['personal'], name == 'personal')

    def test_legacy_or_foreign_device_needs_explicit_source(self):
        with self.assertRaises(SetupError):
            access.identify('p'*48, self.options)
        self.assertEqual(access.identify('p'*48, self.options, 'personal'), 'personal')
        other = access.sources([catalog('other')], 'windows')
        with self.assertRaises(SetupError):
            access.identify(AMBIGUOUS_DEVICE, other)
        self.assertEqual(access.identify(AMBIGUOUS_DEVICE, other, 'other'), 'other')

    def test_private_archive_rejects_cross_source_cleanup_and_wrong_key(self):
        folder = access.locations(self.options, False)['personal']
        with patch.object(sys, 'argv', [str(folder/'setup.pyz'), '--cli', '--source', 'acme-tech', 'cleanup']):
            with self.assertRaises(SetupError):
                access.resolve(self.options, False)
        with patch.object(sys, 'argv', [str(folder/'setup.pyz'), '--cli', 'configure']), patch(
                'getpass.getpass', return_value=DEVICE):
            with self.assertRaises(SetupError):
                access.resolve(self.options, False)
        with patch.object(sys, 'argv', ['/setup.pyz', '--cli', 'cleanup', '--source', 'personal']):
            with self.assertRaises(SetupError):
                access.resolve(self.options, False)

    def test_model_features_round_trip_into_linux_fleet(self):
        from linux_setup import LinuxFleet
        with patch.object(sys, 'argv', ['/setup.pyz']), patch('unified_access.choose',
                return_value=('acme-tech', DEVICE)), patch('linux_setup.main') as launch, \
                patch('assistant_update.start_background_check'):
            access.linux_main('', self.catalog)
        line, route, _ = launch.call_args.args
        app = LinuxFleet(self.home, line, route, features=launch.call_args.kwargs['features'])
        self.assertIn('gpt-6.3-astra', app.features['claude-gpt'])

    def test_same_public_registry_in_both_installers(self):
        from build_linux import universal_archive
        from build_windows import make_application
        from zipfile import ZipFile
        source = Path(__file__).resolve().parents[2] / 'catalog/model-catalog.json'
        linux, windows = self.home/'linux.pyz', self.home/'windows.pyz'
        universal_archive(linux, self.catalog)
        make_application(windows, universal=True, catalog=self.catalog)
        for path in (linux, windows):
            with ZipFile(path) as package:
                self.assertEqual(package.read('model-catalog.json'), source.read_bytes())

class ManagedUpdateEntries(unittest.TestCase):
    def test_launch_and_maintenance(self):
        import assistant_update as update
        for args in ([], ['--menu'], ['--launch', 'pi'], ['--launch', 'chatgpt', '/work'],
                     ['--newmax'], ['--workbuddy'], ['--codex-personal'], ['--codex-isolated'], ['--claude-gpt'],
                     ['--agy-desktop'], ['--pi-desktop'], ['--claude-desktop'], ['--opencode-desktop'],
                     ['--codex-desktop'], ['--cli', 'launch', 'pi'], ['--cli', '--source', 'personal', 'launch', 'codex'],
                     ['--cli', 'configure'], ['--cli', 'models'], ['--cli','install','pi']):
            with self.subTest(args=args), patch.object(sys,'argv',['setup.pyz',*args]), patch.object(
                    access,'resolve',return_value=None), patch.object(update,'start_background_check') as start:
                access.run('', None)
                start.assert_called_once()
                self.assertEqual(sys.argv[1:],args)
        for args in (['--smoke'],['--cleanup'],['--self-test'],['--update-probe'],['--aurelis-image-mcp'],
                     ['--aurelis-web-search-mcp'],
                     ['--cli','restore','codex'],['--cli','cleanup'],['--cli','launch','--help'],
                     ['--cli','--source','personal','cleanup'],['--cli','--help']):
            with self.subTest(args=args), patch.object(sys,'argv',['setup.pyz',*args]), patch.object(
                    access,'resolve',return_value=None), patch.object(update,'start_background_check') as start:
                access.run('',None)
                start.assert_not_called()
