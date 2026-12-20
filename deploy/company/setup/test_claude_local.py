import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import claude_local as local
from build_claude_local import bundle_local


class LocalTools(unittest.TestCase):
    def test_real_payloads(self):
        for system, machine, binary in [('linux', 'x86_64', 'ccam'), ('linux', 'aarch64', 'ccam'),
                                         ('windows', 'AMD64', 'ccam.exe')]:
            with self.subTest(system=system, machine=machine), tempfile.TemporaryDirectory() as temp, \
                    patch.object(local, 'WINDOWS', system == 'windows'), \
                    patch.object(local.platform, 'machine', return_value=machine):
                stream = io.BytesIO()
                with zipfile.ZipFile(stream, 'w') as archive:
                    bundle_local(archive, system)
                    data = archive.read('claude-local.zip')
                root = Path(temp) / 'tools'
                local.install(root, data)
                local.install(root, data)
                names = [p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file()]
                self.assertIn(binary, names)
                self.assertIn('ccam-board/server.py', names)
                self.assertTrue(any(n.startswith(f'claude-switcher/{system}/') for n in names))
                self.assertFalse(any(x in n.lower() for n in names for x in ('relay', 'vps', 'client/', '.env', 'credentials')))
                if system == 'linux' and machine == 'x86_64' and os.name == 'posix' and os.uname().machine == machine:
                    self.assertEqual(subprocess.check_output([root / binary, 'version'], text=True).strip(), 'ccam 0.13.0')
                extra = root / 'unexpected.py'
                extra.write_bytes(b'')
                with self.assertRaises(ValueError):
                    local.verify(root, data)
                extra.unlink()
                (root / binary).write_bytes(b'changed')
                with self.assertRaises(ValueError):
                    local.install(root, data)
                self.assertEqual((root / binary).read_bytes(), b'changed')

    def test_no_inherited_endpoint_or_account_override(self):
        with patch.dict(os.environ, ANTHROPIC_BASE_URL='test', CLAUDE_CONFIG_DIR='test', ANTHROPIC_AUTH_TOKEN='test'):
            env = local.environment(Path('tools'))
            for key in ('ANTHROPIC_BASE_URL', 'CLAUDE_CONFIG_DIR', 'ANTHROPIC_AUTH_TOKEN'):
                self.assertNotIn(key, env)
                self.assertEqual(os.environ[key], 'test')

    def test_unexpected_files_rejected(self):
        for name in ('../ccam', 'client/default', 'relay-admin/server.py', 'ccam-board/../../outside'):
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, 'w') as out:
                out.writestr(name, b'')
            with self.assertRaises(ValueError):
                list(local.files(stream.getvalue()))
