"""Windows delivery checks without needing a Python installation on Windows."""
import ast
import hashlib
import os
from pathlib import Path
import subprocess
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import build_windows
from engine import SetupError


class WindowsDelivery(unittest.TestCase):
    def test_msi_cleanup_runs_after_costing_and_before_validation(self):
        import xml.etree.ElementTree as ET
        import build_windows_msi as msi
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'pythonw.exe').touch()
            xml = ET.fromstring(msi.generate_wxs(root, root / 'setup.pyz'))
        cleanup = xml.find(".//{*}Custom[@Action='CleanupBeforeUninstall']")
        self.assertGreater(int(cleanup.attrib['Sequence']), 1200)
        self.assertLess(int(cleanup.attrib['Sequence']), 1400)
        self.assertEqual(cleanup.text, 'REMOVE="ALL" AND NOT UPGRADINGPRODUCTCODE')

    @unittest.skipUnless(shutil.which('wixl') and shutil.which('msiinfo'), 'needs msitools')
    def test_compiled_upgrade_keeps_removal_inside_rollback_transaction(self):
        import build_windows_msi as msi

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = root / 'runtime'
            runtime.mkdir()
            (runtime / 'pythonw.exe').write_text('inert fixture')
            payload = root / 'setup.pyz'
            payload.write_text('inert fixture')
            wxs = root / 'test.wxs'
            wxs.write_text(msi.generate_wxs(runtime, payload, icon_path=root / 'absent'))
            subprocess.run(['wixl', '-a', 'x64', '-o', 'test.msi', 'test.wxs'], cwd=root, check=True)
            table = subprocess.check_output(['msiinfo', 'export', 'test.msi', 'InstallExecuteSequence'],
                                            cwd=root, text=True)
        steps = {line.split('\t')[0]: int(line.split('\t')[-1]) for line in table.splitlines()[3:] if line}
        self.assertLess(steps['InstallInitialize'], steps['RemoveExistingProducts'])
        self.assertLess(steps['RemoveExistingProducts'], steps['ProcessComponents'])

    def test_packaged_setup_flows_use_only_bundled_modules(self):
        probe = """
import json
from pathlib import Path
import sys
from unittest.mock import patch

package, mode = sys.argv[1:]
sys.path.insert(0, package)
import launcher
import windows_claude
from linux_profiles import PERSONAL_BASE, PERSONAL_KEY, message_profile
from linux_setup import prepare_personal

assert Path(launcher.__file__).is_relative_to(package)
assert Path(windows_claude.__file__).is_relative_to(package)
if mode == 'personal':
    model = 'gpt-fixture'
    rows = [{'id': model, 'supported_endpoint_types': ['anthropic']}]
    observed = []
    with patch('linux_setup.get_json', return_value={'data': rows}) as fetch:
        spec, ids = prepare_personal(mode, lambda name: 'a' * 48 if name == PERSONAL_KEY else None,
                                     on_catalog=lambda rows, protocols: observed.extend(rows))
    assert ids == [model] and PERSONAL_BASE in spec and observed == rows
    selected, files = message_profile(Path.cwd(), PERSONAL_BASE, ids, observed, accepted=(model,))
    data, = files.values()
    assert selected == [model] and json.loads(data)['model'] == model
    fetch.assert_called_once()
else:
    model = 'gpt-6.3-astra'
    rows = [{'id': model, 'object': 'model', 'owned_by': 'openai'}]
    selected, files = message_profile(Path.cwd(), 'https://aurelisapi.com/connect/acme/v1', [model], rows, (model,))
    data, = files.values()
    assert selected == [model] and json.loads(data)['model'] == model
"""
        for line, route, personal in (('personal', None, True), ('acme-tech', 'acme', False)):
            with self.subTest(line=line), tempfile.TemporaryDirectory() as directory:
                app = Path(directory) / 'setup.pyz'
                build_windows.make_application(app, line, route, personal)
                result = subprocess.run([sys.executable, '-I', '-B', '-c', probe, str(app), line],
                                        cwd=directory, text=True, capture_output=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_personal_entry_has_no_team_route(self):
        self.verify_entry('personal', None, True)

    def test_team_entry_is_locked_to_release_catalog(self):
        self.verify_entry('example-tech', 'example', False)
        self.verify_entry('example-tech', 'example', False, ('gpt-fixture',))

    def verify_entry(self, line, route, personal, models=()):
        with tempfile.TemporaryDirectory() as directory:
            app = Path(directory) / 'setup.pyz'
            build_windows.make_application(app, line, route, personal, models)
            with zipfile.ZipFile(app) as package:
                expected = {'__main__.py', 'ca-roots.pem'} | {name + '.py' for name in build_windows.MODULES} | {'codex_handoff/' + name for name in build_windows.HANDOFF_FILES}
                if (build_windows.HERE / 'assets' / 'aurelis.ico').is_file():
                    expected.add('assets/aurelis.ico')
                self.assertEqual(set(package.namelist()), expected)
                program = ast.parse(package.read('__main__.py'))
            launch = program.body[-1].exc.args[0]
            self.assertEqual(launch.func.id, 'main')
            self.assertEqual(ast.literal_eval(launch.args[0]), line)
            self.assertFalse(ast.literal_eval(launch.args[1]))
            self.assertEqual(ast.literal_eval(launch.args[3]), route)
            self.assertEqual(ast.literal_eval(launch.keywords[0].value), personal)
            self.assertEqual(launch.keywords[1].arg, 'windows_gpt')
            self.assertEqual(ast.literal_eval(launch.keywords[1].value), models)

    def test_universal_entry_embeds_only_public_catalog_metadata(self):
        catalog = {
            'id': 'example-tech',
            'access': True,
            'base_url': 'https://aurelisapi.com/subscription/example/v1',
            'device_base_url': 'https://aurelisapi.com/connect/example/v1',
            'setup': {'linux': True, 'windows': True, 'private': 'private fixture'},
            'features': {'claude-gpt': ['gpt-fixture']},
            'secret': 'private fixture',
        }
        with tempfile.TemporaryDirectory() as directory:
            app = Path(directory) / 'setup.pyz'
            build_windows.make_application(app, universal=True, catalog=catalog)
            with zipfile.ZipFile(app) as package:
                self.assertIn('unified_access.py', package.namelist())
                entry = package.read('__main__.py')
            self.assertNotIn(b'private fixture', entry)
            launch = ast.parse(entry).body[-1].exc.args[0]
            self.assertEqual(launch.func.id, 'windows_main')
            self.assertEqual(ast.literal_eval(launch.args[1]), [{
                'id': catalog['id'],
                'access': True,
                'base_url': catalog['base_url'],
                'device_base_url': catalog['device_base_url'],
                'setup': {'linux': True, 'windows': True},
                'features': catalog['features'],
            }])

    def test_universal_target_rejects_untrusted_catalog_or_mixed_identity(self):
        for options in (
            {'line': 'example-tech'},
            {'personal': True},
            {'catalog': {'id': 'personal'}},
            {'catalog': {'id': 'example-tech', 'base_url': 'https://different.example/v1'}},
        ):
            with self.subTest(options=options), self.assertRaises((ValueError, SetupError)):
                build_windows.make_application(None, universal=True, **options)

    def test_reject_mixed_account_bindings(self):
        for target in (('personal', 'example', True), ('personal', 'example', False),
                       ('example', None, False), ('example', None, True),
                       ('example', '../untrusted', False), ('personal', None, True, ('gpt-fixture',))):
            with self.subTest(target=target), self.assertRaises(ValueError):
                build_windows.make_application(None, *target)

    def test_reject_changed_cached_runtime_even_offline(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            artifact = cache / 'test.zip'
            artifact.write_bytes(b'original')
            digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
            with patch.object(build_windows, 'urlopen') as download:
                self.assertEqual(build_windows.obtain(cache, 'test.zip', digest), artifact)
                artifact.write_bytes(b'changed')
                with self.assertRaisesRegex(ValueError, 'SHA-256'):
                    build_windows.obtain(cache, 'test.zip', digest)
                download.assert_not_called()

    def test_extract_msi_uses_msiextract_when_available(self):
        with tempfile.TemporaryDirectory() as directory:
            msi = Path(directory) / 'tcltk.msi'
            target = Path(directory) / 'tcltk'
            with patch.object(build_windows.shutil, 'which', return_value='/usr/bin/msiextract'), \
                    patch.object(build_windows.subprocess, 'run') as run:
                build_windows._extract_msi(msi, target)
            run.assert_called_once_with(
                ['/usr/bin/msiextract', '-C', target, msi],
                check=True, stdout=subprocess.DEVNULL,
            )

    def test_extract_msi_falls_back_to_msiexec_on_windows_with_spaces(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory(prefix='win msi 测试 ') as directory:
            msi = Path(directory) / 'tcltk.msi'
            msi.write_bytes(b'fixture')
            target = Path(directory) / 'tcl dir'
            sysroot = Path(directory) / 'Windows'
            msiexec = sysroot / 'System32' / 'msiexec.exe'
            msiexec.parent.mkdir(parents=True)
            msiexec.touch()
            with patch.object(build_windows.shutil, 'which', return_value=None), \
                    patch.object(build_windows, 'os', SimpleNamespace(
                        name='nt', environ={'SystemRoot': str(sysroot)}
                    )), \
                    patch.object(build_windows.subprocess, 'run') as run:
                build_windows._extract_msi(msi, target)
            self.assertTrue(target.is_dir())
            expected_cmd = f'"{msiexec}" /a "{msi.resolve()}" /qn TARGETDIR="{target.resolve()}"'
            run.assert_called_once_with(expected_cmd, check=True, stdout=subprocess.DEVNULL)

    def test_makensis_finds_standard_windows_nsis_install(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            nsis_exe = Path(directory) / 'NSIS' / 'makensis.exe'
            nsis_exe.parent.mkdir(parents=True)
            nsis_exe.touch()
            with patch.object(build_windows.shutil, 'which', return_value=None), \
                    patch.object(build_windows, 'os', SimpleNamespace(
                        name='nt', environ={'ProgramFiles(x86)': directory}
                    )):
                self.assertEqual(build_windows._makensis(), str(nsis_exe))

    def test_build_passes_utf8_input_charset_and_bom_to_makensis(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            out, workspace = root / 'out', root / 'work'
            workspace.mkdir()

            def fake_nsis(args, *, cwd, check):
                self.assertTrue(check)
                self.assertEqual(cwd, workspace)
                self.assertEqual(args, ['makensis', '-INPUTCHARSET', 'UTF8', '-V2', 'setup.nsi'])
                self.assertTrue((workspace / 'setup.nsi').read_bytes().startswith(b'\xef\xbb\xbf'))
                (workspace / 'AURELIS-Setup.exe').write_bytes(b'MZfixture')

            with patch.object(build_windows, '_makensis', return_value='makensis'), \
                    patch.object(build_windows.subprocess, 'run', side_effect=fake_nsis):
                target = build_windows.build(out, workspace, 'personal', personal=True)
            self.assertEqual(target.read_bytes(), b'MZfixture')

    def test_universal_entry_builds_without_catalogs_and_checks_unified_selftest(self):
        probe = """
from inspect import signature
import sys

sys.path.insert(0, sys.argv[1])
from engine import UNIFIED_BASE, prepare_unified
from launcher import main
from unified_access import windows_main

assert UNIFIED_BASE == 'https://aurelisapi.com/v1' and callable(prepare_unified) and callable(windows_main)
signature(main).bind(None, False, '', None, personal=False, unified=False, windows_gpt=(), initial_key=None)
"""
        with tempfile.TemporaryDirectory() as directory:
            app = Path(directory) / 'setup.pyz'
            build_windows.make_application(app, universal=True)
            with zipfile.ZipFile(app) as package:
                names = set(package.namelist())
                self.assertIn('unified_access.py', names)
                self.assertIn('windows_desktop.py', names)
                self.assertIn('model-catalog.json', names)
                entry = package.read('__main__.py').decode('utf-8')
            self.assertIn('windows_desktop', entry)
            self.assertIn('from unified_access import windows_main', entry)
            self.assertIn(', None)', entry)
            self.assertNotIn('acme-tech', entry)
            result = subprocess.run(
                [sys.executable, '-I', '-B', '-c', probe, str(app)],
                cwd=directory, text=True, capture_output=True, timeout=20,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(os.name == 'nt', 'Windows self-test requires winreg and Tk')
    def test_universal_pyz_selftest_on_windows(self):
        with tempfile.TemporaryDirectory() as directory:
            app = Path(directory) / 'setup.pyz'
            build_windows.make_application(app, universal=True)
            result = subprocess.run(
                [sys.executable, '-I', '-B', str(app), '--self-test'],
                cwd=directory, text=True, capture_output=True, timeout=20,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_universal_pyz_skips_update_boot_for_selftest_and_helpers(self):
        with tempfile.TemporaryDirectory() as directory:
            app = Path(directory) / 'setup.pyz'
            build_windows.make_application(app, universal=True)
            with zipfile.ZipFile(app) as package:
                entry = package.read('__main__.py').decode('utf-8')
        tree = ast.parse(entry)
        boot_guard = tree.body[1]
        self.assertIsInstance(boot_guard, ast.If)
        guard_src = ast.get_source_segment(entry, boot_guard)
        self.assertIsNotNone(guard_src)

        class _SentinelError(RuntimeError):
            pass

        class _FakeUpdate:
            VERSION = '0.0.0'
            SYSTEM = 'windows'

            @staticmethod
            def bootstrap():
                raise _SentinelError('bootstrap called')

        for flag in ('--self-test', '--aurelis-image-mcp', '--aurelis-web-search-mcp', '--egress-tz-helper'):
            with self.subTest(flag=flag), patch.object(sys, 'argv', ['setup.pyz', flag]), \
                    patch.dict(sys.modules, {'assistant_update': _FakeUpdate}):
                exec(compile(guard_src, '__main__.py', 'exec'), {'__name__': '__main__', 'sys': sys})

        with patch.object(sys, 'argv', ['setup.pyz']), \
                patch.dict(sys.modules, {'assistant_update': _FakeUpdate}), \
                self.assertRaises(_SentinelError):
            exec(compile(guard_src, '__main__.py', 'exec'), {'__name__': '__main__', 'sys': sys})

    def test_cli_universal_without_catalogs_builds_single_unified_target(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / 'dist'
            with patch.object(sys, 'argv', ['build_windows.py', '--universal', '--out', str(out)]), \
                    patch.object(build_windows, 'prepare_runtime'), \
                    patch.object(build_windows, 'build', return_value=out / 'AURELIS-Setup.exe') as built:
                build_windows.main()
            built.assert_called_once()
            _, _, line, catalog = built.call_args.args
            self.assertIsNone(line)
            self.assertIsNone(catalog)
            self.assertTrue(built.call_args.kwargs['universal'])

            with patch.object(sys, 'argv', ['build_windows.py', '--universal', 'acme-tech', '--out', str(out)]), \
                    self.assertRaises(SystemExit) as raised:
                build_windows.main()
            self.assertEqual(raised.exception.code, 2)

    def test_nsis_forwards_cli_and_egress_browser_arguments(self):
        script = (build_windows.HERE / 'windows_setup.nsi').read_text(encoding='utf-8')
        self.assertIn('Var CliMode', script)
        self.assertIn('StrCmp $SelfTest "--cli"', script)
        self.assertIn('StrCmp $1 "--cli "', script)
        self.assertIn('StrCmp $1 "--egress-browser " egressBrowser', script)
        self.assertIn("System::Call 'kernel32::AttachConsole(i -1)i'", script)
        self.assertIn('ExecWait \'"$Runtime\\python.exe" -I "$PLUGINSDIR\\setup.pyz" $SelfTest\' $0', script)
        self.assertIn('ExecWait \'"$Runtime\\pythonw.exe" -I "$PLUGINSDIR\\setup.pyz" $SelfTest\' $0', script)
        self.assertIn('StrCmp $CliMode "1" finish', script)


if __name__ == '__main__':
    unittest.main()
