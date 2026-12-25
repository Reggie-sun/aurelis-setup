"""Unit tests for Python 3.10 / Ubuntu 22.04 LTS compatibility (toml_compat + .deb packaging)."""
import importlib
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import _tomli
import build_linux
import hashlib
import linux_apps
import linux_chatgpt
import linux_continue
import toml_compat


class TomlCompatTests(unittest.TestCase):
    def test_bundled_tomli_parses_toml_and_raises_decode_error(self):
        sample = (
            'model = "gpt-6.3-astra"\n'
            'model_reasoning_effort = "max"\n'
            '[model_providers.aurelis]\n'
            'base_url = "https://aurelisapi.com/v1"\n'
            'wire_api = "responses"\n'
            'flags = [true, 42, 3.14]\n'
        )
        parsed = _tomli.loads(sample)
        self.assertEqual(parsed['model'], 'gpt-6.3-astra')
        self.assertEqual(parsed['model_providers']['aurelis']['wire_api'], 'responses')
        self.assertEqual(parsed['model_providers']['aurelis']['flags'], [True, 42, 3.14])
        self.assertEqual(_tomli.load(io.BytesIO(sample.encode('utf-8'))), parsed)
        with self.assertRaises(_tomli.TOMLDecodeError):
            _tomli.loads('[broken = ')

    def test_install_falls_back_to_bundled_tomli_when_stdlib_missing(self):
        real_import = importlib.import_module
        saved = sys.modules.pop('tomllib', None)
        try:
            def fake_import(name, package=None):
                if name == 'tomllib':
                    raise ModuleNotFoundError("No module named 'tomllib'", name='tomllib')
                return real_import(name, package)

            with patch.object(toml_compat.importlib, 'import_module', side_effect=fake_import):
                mod = toml_compat.install()
            self.assertIs(mod, _tomli)
            self.assertIs(sys.modules['tomllib'], _tomli)
            import tomllib  # noqa: PLC0415
            self.assertEqual(tomllib.loads('k = "v"\n'), {'k': 'v'})
        finally:
            if saved is not None:
                sys.modules['tomllib'] = saved
            else:
                sys.modules.pop('tomllib', None)

    @unittest.skipIf(sys.version_info < (3, 11), 'stdlib tomllib only exists on Python 3.11+')
    def test_install_preserves_stdlib_tomllib_on_py311_plus(self):
        mod = toml_compat.install()
        self.assertIsNot(mod, _tomli)
        self.assertEqual(mod.__name__, 'tomllib')


class Ubuntu22PackageTests(unittest.TestCase):
    def test_universal_archive_bundles_toml_compat_and_installs_before_imports(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'setup.pyz'
            build_linux.universal_archive(out)
            with zipfile.ZipFile(out) as zf:
                names = set(zf.namelist())
                for required in (
                    'toml_compat.py',
                    '_tomli/__init__.py',
                    '_tomli/_parser.py',
                    '_tomli/_re.py',
                    '_tomli/_types.py',
                ):
                    self.assertIn(required, names)
                entry = zf.read('__main__.py').decode('utf-8')
            self.assertLess(entry.index('toml_compat.install()'), entry.index('from unified_access import linux_main'))

    @unittest.skipUnless(os.name == 'posix', 'POSIX setup.pyz only')
    def test_setup_pyz_runs_when_stdlib_tomllib_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = build_linux.universal_archive(Path(tmp) / 'setup.pyz')
            probe = (
                "import runpy, sys\n"
                "target = sys.argv[1]\n"
                "sys.modules.pop('tomllib', None)\n"
                "class BlockStdlibTomllib:\n"
                "    def find_spec(self, fullname, path, target=None):\n"
                "        if fullname == 'tomllib':\n"
                "            raise ModuleNotFoundError(fullname)\n"
                "        return None\n"
                "sys.meta_path.insert(0, BlockStdlibTomllib())\n"
                "sys.argv = [target, '--cli', 'list']\n"
                "sys.path.insert(0, target)\n"
                "runpy.run_path(target, run_name='__main__')\n"
            )
            env = {k: v for k, v in os.environ.items() if k not in ('DISPLAY', 'WAYLAND_DISPLAY')}
            proc = subprocess.run(
                [sys.executable, '-I', '-c', probe, str(archive)],
                capture_output=True, text=True, env=env, timeout=20,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertIn('CLI', proc.stdout)

    def test_subprocess_prelude_injects_compat_path_on_py310(self):
        with patch.object(toml_compat.sys, 'version_info', (3, 10, 12)):
            prelude = toml_compat.subprocess_prelude()
        self.assertIn('toml_compat.install()', prelude)
        self.assertIn(repr(toml_compat.compat_path()), prelude)
        if sys.version_info >= (3, 11):
            self.assertEqual(toml_compat.subprocess_prelude(), '')

    def test_sha256_digest_falls_back_when_file_digest_missing(self):
        payload = b'aurelis-ubuntu-2204-compat-test' * 100
        expected = hashlib.sha256(payload).hexdigest()
        fake_hashlib = type('FakeHashlib', (), {'sha256': staticmethod(hashlib.sha256)})()
        with patch.object(linux_apps, 'hashlib', fake_hashlib), patch.object(linux_chatgpt, 'hashlib', fake_hashlib):
            self.assertEqual(linux_apps._sha256_digest(io.BytesIO(payload)), expected)
            self.assertEqual(linux_chatgpt._sha256_digest(io.BytesIO(payload)), expected)

    @unittest.skipIf(os.name != 'posix', 'dir_fd rmtree helper is POSIX-only')
    def test_rmtree_at_removes_nested_tree_without_following_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / 'outside'
            outside.mkdir()
            sentinel = outside / 'keep.txt'
            sentinel.write_text('keep', encoding='utf-8')
            target = root / 'work'
            nested = target / 'sub' / 'deep'
            nested.mkdir(parents=True)
            (nested / 'file.txt').write_text('x', encoding='utf-8')
            (target / 'sub' / 'link').symlink_to(outside)
            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                linux_continue._rmtree_at('work', fd)
            finally:
                os.close(fd)
            self.assertFalse(target.exists())
            self.assertEqual(sentinel.read_text(encoding='utf-8'), 'keep')

    @unittest.skipIf(sys.platform != 'linux' or not shutil.which('dpkg-deb'), 'Linux dpkg-deb only')
    def test_universal_deb_declares_python_310_dependency(self):
        with tempfile.TemporaryDirectory() as tmp:
            deb = build_linux.universal_package(Path(tmp))
            depends = subprocess.check_output(['dpkg-deb', '-f', str(deb), 'Depends'], text=True).strip()
            version = subprocess.check_output(['dpkg-deb', '-f', str(deb), 'Version'], text=True).strip()
            self.assertIn('python3 (>= 3.10)', depends)
            self.assertNotIn('python3 (>= 3.11)', depends)
            self.assertRegex(version, r'^2\.0\.[1-9]\d*$')


if __name__ == '__main__':
    unittest.main()
