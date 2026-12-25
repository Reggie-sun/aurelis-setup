"""Verify Codex discovery can use its WinGet registration when the portable link is blocked."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import MagicMock, patch
import stat

import windows_apps as apps


class RegisteredCodexTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.local = self.root / 'Local'
        self.links = self.local / 'Microsoft/WinGet/Links'
        self.package = (self.local / 'Microsoft/WinGet/Packages'
                        / 'OpenAI.Codex_Microsoft.Winget.Source_8wekyb3d8bbwe')
        self.package.mkdir(parents=True)
        self.links.mkdir(parents=True)
        self.exe = self.package / 'codex-x86_64-pc-windows-msvc.exe'
        self.exe.touch()
        registry = self.registry = MagicMock(HKEY_CURRENT_USER=1, HKEY_LOCAL_MACHINE=2, KEY_READ=1,
                                             KEY_WOW64_64KEY=2, REG_SZ=3)
        registry.QueryValueEx.return_value = (str(self.package), registry.REG_SZ)
        self.enterContext(patch.dict('sys.modules', winreg=registry))
        self.enterContext(patch.object(apps, 'os', SimpleNamespace(name='nt', environ={'LOCALAPPDATA':str(self.local)})))
        self.enterContext(patch.object(apps, '_directories', return_value=[self.links]))
        self.enterContext(patch.object(apps.Path, 'home', return_value=self.root))
        self.enterContext(patch.object(apps.platform, 'machine', return_value='AMD64'))
        original = type(self.exe).lstat
        def lstat(path):
            value = original(path)
            return SimpleNamespace(st_mode=value.st_mode, st_file_attributes=0)
        self.enterContext(patch.object(type(self.exe), 'lstat', lstat))

    def test_falls_back_when_portable_link_stat_reports_448(self):
        error = OSError('WinGet alias rejected')
        error.winerror = 448
        with patch.object(type(self.exe), 'is_file', side_effect=error):
            self.assertEqual(apps.command_path('codex', self.root), self.exe)
        self.registry.QueryValueEx.assert_called_once()
        self.assertIn('OpenAI.Codex_Microsoft.Winget.Source', self.registry.OpenKey.call_args.args[1])

    def test_preserves_working_command_priority(self):
        alias = self.links / 'codex.cmd'
        alias.touch()
        self.assertEqual(apps.command_path('codex', self.root), alias)
        self.registry.OpenKey.assert_not_called()

    def test_does_not_search_registered_package_for_another_client(self):
        self.assertIsNone(apps.command_path('pi', self.root))
        self.registry.OpenKey.assert_not_called()

    def test_opencode_uses_its_own_winget_package_when_a_link_is_blocked(self):
        package = self.package.with_name('Anomaly.OpenCode_Microsoft.Winget.Source_8wekyb3d8bbwe')
        package.mkdir()
        executable = package / 'opencode.exe'
        executable.touch()
        self.registry.QueryValueEx.return_value = (str(package), self.registry.REG_SZ)
        error = OSError('WinGet alias rejected')
        error.winerror = 448
        with patch.object(apps.Path, 'is_file', side_effect=error):
            self.assertEqual(apps.command_path('OpenCode', self.root), executable)
            self.assertIn(package.name, self.registry.OpenKey.call_args.args[1])
            self.assertIsNone(apps.command_path('codex', self.root))

    def test_opencode_rejects_cross_package_registration(self):
        (self.package / 'opencode.exe').touch()
        self.assertIsNone(apps.command_path('opencode', self.root))

    def test_opencode_prefers_available_npm_install(self):
        shim = self.links / 'opencode.cmd'
        shim.touch()
        self.assertEqual(apps.command_path('opencode', self.root), shim)
        self.registry.OpenKey.assert_not_called()

    def test_does_not_use_active_users_registration_for_a_staging_home(self):
        self.assertIsNone(apps.command_path('codex', self.root / 'staging-home'))
        self.registry.OpenKey.assert_not_called()

    def test_rejects_registry_value_outside_expected_package(self):
        outside = self.root / 'other'
        outside.mkdir()
        (outside / self.exe.name).touch()
        self.registry.QueryValueEx.return_value = (str(outside), self.registry.REG_SZ)
        self.assertIsNone(apps.command_path('codex', self.root))

    def test_rejects_executable_reparse_point(self):
        original = type(self.exe).lstat
        def lstat(path):
            if path == self.exe:
                return SimpleNamespace(st_mode=stat.S_IFREG,st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return original(path)
        with patch.object(type(self.exe), 'lstat', lstat):
            self.assertIsNone(apps.command_path('codex', self.root))

    def test_leaves_missing_package_unavailable(self):
        self.exe.unlink()
        self.assertIsNone(apps.command_path('codex', self.root))

    def test_uses_the_matching_native_architecture(self):
        arm = self.package / 'codex-aarch64-pc-windows-msvc.exe'
        arm.touch()
        self.assertEqual(apps.command_path('codex', self.root), self.exe)
        with patch.object(apps.platform, 'machine', return_value='ARM64'):
            self.assertEqual(apps.command_path('codex', self.root), arm)
        self.exe.unlink()
        self.assertIsNone(apps.command_path('codex', self.root))

    def test_rejects_a_reparse_point_at_the_package_directory(self):
        original = type(self.exe).lstat
        def lstat(path):
            if path == self.package:
                return SimpleNamespace(st_mode=stat.S_IFDIR,st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return original(path)
        with patch.object(type(self.exe), 'lstat', lstat):
            self.assertIsNone(apps.command_path('codex', self.root))


if __name__ == '__main__':
    main()
