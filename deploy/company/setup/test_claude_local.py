import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import claude_local as local
from build_claude_local import CCAM_VERSION, SWITCHER_DISPLAY, SWITCHER_VERSION, bundle_local


def _make_tar_gz(entries):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tf:
        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _make_zip(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


class LocalTools(unittest.TestCase):
    def _bundled(self, system):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, 'w') as archive:
            bundle_local(archive, system)
            return archive.read('claude-local.zip')

    def test_real_payloads_all_platforms_and_arches(self):
        cases = [
            ('linux', 'x86_64', 'ccam'),
            ('linux', 'aarch64', 'ccam'),
            ('windows', 'AMD64', 'ccam.exe'),
            ('windows', 'ARM64', 'ccam.exe'),
            ('macos', 'x86_64', 'ccam'),
            ('macos', 'arm64', 'ccam'),
        ]
        for system, machine, binary in cases:
            with self.subTest(system=system, machine=machine), tempfile.TemporaryDirectory() as temp, \
                    patch.object(local, 'WINDOWS', system == 'windows'), \
                    patch.object(local, 'MACOS', system == 'macos'), \
                    patch.object(local.platform, 'machine', return_value=machine):
                data = self._bundled(system)
                manifest = local.parse_manifest(data)
                self.assertEqual(manifest['ccam']['version'], CCAM_VERSION)
                self.assertEqual(manifest['claude_switcher']['version'], SWITCHER_VERSION)
                self.assertEqual(manifest['claude_switcher']['display_version'], SWITCHER_DISPLAY)
                self.assertEqual(manifest['claude_switcher']['license'], 'AGPL-3.0-only')

                root = Path(temp) / 'tools'
                local.install(root, data)
                local.install(root, data)
                names = [p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file()]
                self.assertIn(binary, names)
                self.assertIn('manifest.json', names)
                self.assertIn('ccam-board/server.py', names)
                self.assertIn('claude-switcher/LICENSE', names)
                self.assertIn('GNU AFFERO GENERAL PUBLIC LICENSE', (root / 'claude-switcher/LICENSE').read_text(encoding='utf-8', errors='replace')[:600].upper())
                if system == 'linux':
                    self.assertIn('claude-switcher/linux/monitor.py', names)
                    self.assertIn('claude-switcher/linux/monitor.css', names)
                    self.assertIn('claude-switcher/linux/clash-support.sh', names)
                    self.assertIn('claude-switcher/linux/update_check.py', names)
                    self.assertEqual(local.linux_switcher_entrypoint(root), root / 'claude-switcher/linux/monitor.py')
                elif system == 'windows':
                    self.assertIn('claude-switcher/windows/SwitcherUI.ps1', names)
                    self.assertIn('claude-switcher/windows/claude-switch.ps1', names)
                    self.assertIn('claude-switcher/VERSION', names)
                    self.assertEqual((root / 'claude-switcher/VERSION').read_text(encoding='ascii').strip(), SWITCHER_VERSION)
                    self.assertGreater((root / 'claude-switcher/windows/SwitcherUI.ps1').stat().st_size, 60000)
                    self.assertGreater((root / 'claude-switcher/windows/claude-switch.ps1').stat().st_size, 150000)
                else:
                    self.assertIn('claude-switcher/app/main.swift', names)
                    self.assertIn('claude-switcher/core/claude-switch.sh', names)
                    self.assertIn('claude-switcher/installer/安装.command', names)
                    self.assertIn('claude-switcher/assets/icon-2048.png', names)
                    self.assertIn('claude-switcher/SHA256SUMS', names)

                self.assertFalse(any(x in n.lower() for n in names for x in ('relay', 'vps', 'client/', '.env', 'credentials')))
                if system == 'linux' and machine == 'x86_64' and os.name == 'posix' and os.uname().machine == machine:
                    self.assertEqual(subprocess.check_output([root / binary, 'version'], text=True).strip(), f'ccam {CCAM_VERSION}')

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

    def test_sync_latest_upgrades_online_with_sha256_and_never_downgrades(self):
        data = self._bundled('linux')
        new_ccam_bin = b'#!/bin/sh\necho "ccam 0.29.0"\n'
        ccam_archive = _make_tar_gz({'ccam': new_ccam_bin})
        ccam_sha = hashlib.sha256(ccam_archive).hexdigest()

        new_monitor = b'# monitor v1.11.0\n'
        sw_archive = _make_tar_gz({
            'ClaudeSwitcher-1.11.0-linux/LICENSE': b'AGPL-3.0-only\n',
            'ClaudeSwitcher-1.11.0-linux/README.md': b'# Claude Switcher 1.11.0\n',
            'ClaudeSwitcher-1.11.0-linux/linux/monitor.py': new_monitor,
            'ClaudeSwitcher-1.11.0-linux/linux/claude-switch.sh': b'#!/bin/bash\n',
        })
        sw_sha = hashlib.sha256(sw_archive).hexdigest()

        routes = {
            f'https://api.github.com/repos/{local.CCAM_REPO}/releases/latest': json.dumps({
                'tag_name': 'v0.29.0',
                'assets': [
                    {'name': 'checksums.txt', 'browser_download_url': 'https://github.com/jhyunwoo/ccam/releases/download/v0.29.0/checksums.txt'},
                    {'name': 'ccam_linux_amd64.tar.gz', 'browser_download_url': 'https://github.com/jhyunwoo/ccam/releases/download/v0.29.0/ccam_linux_amd64.tar.gz'},
                ],
            }).encode(),
            'https://github.com/jhyunwoo/ccam/releases/download/v0.29.0/checksums.txt': f'{ccam_sha}  ccam_linux_amd64.tar.gz\n'.encode(),
            'https://github.com/jhyunwoo/ccam/releases/download/v0.29.0/ccam_linux_amd64.tar.gz': ccam_archive,
            f'https://api.github.com/repos/{local.SWITCHER_REPO}/releases/latest': json.dumps({
                'tag_name': 'v1.11.0',
                'assets': [
                    {'name': 'SHA256SUMS-release.txt', 'browser_download_url': 'https://github.com/YOURSJEYO/claude-switcher/releases/download/v1.11.0/SHA256SUMS-release.txt'},
                    {'name': 'ClaudeSwitcher-1.11.0-linux.tar.gz', 'browser_download_url': 'https://github.com/YOURSJEYO/claude-switcher/releases/download/v1.11.0/ClaudeSwitcher-1.11.0-linux.tar.gz'},
                ],
            }).encode(),
            'https://github.com/YOURSJEYO/claude-switcher/releases/download/v1.11.0/SHA256SUMS-release.txt': f'{sw_sha}  ClaudeSwitcher-1.11.0-linux.tar.gz\n'.encode(),
            'https://github.com/YOURSJEYO/claude-switcher/releases/download/v1.11.0/ClaudeSwitcher-1.11.0-linux.tar.gz': sw_archive,
        }

        def fake_fetch(url, *, api=False, limit=0):
            self.assertIn(url, routes)
            return routes[url]

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(local, 'WINDOWS', False), \
                patch.object(local, 'MACOS', False), \
                patch.object(local.platform, 'machine', return_value='x86_64'):
            dest = Path(tmp) / 'ClaudeLocal'
            res = local.sync_latest(dest, data, check_online=True, fetcher=fake_fetch)
            self.assertEqual(res['online_errors'], [])
            self.assertEqual(res['upgraded'], ['ccam 0.29.0', 'Claude 切换器 1.11.0'])
            self.assertEqual(res['state']['source'], 'online')
            self.assertEqual((res['folder'] / 'ccam').read_bytes(), new_ccam_bin)
            self.assertEqual((res['folder'] / 'claude-switcher/linux/monitor.py').read_bytes(), new_monitor)
            self.assertTrue((res['folder'] / 'ccam-board/server.py').is_file())
            local.verify_manifest(res['folder'], res['state']['files'])

            # Subsequent offline sync preserves the newer online install rather than downgrading.
            res2 = local.sync_latest(dest, data, check_online=False)
            self.assertEqual(res2['state']['ccam_version'], '0.29.0')
            self.assertEqual(res2['state']['switcher_version'], '1.11.0')
            self.assertEqual(res2['state']['source'], 'online')

    def test_sync_latest_rejects_bad_sha256_and_falls_back_to_bundled(self):
        data = self._bundled('linux')
        bad_archive = _make_tar_gz({'ccam': b'evil'})
        routes = {
            f'https://api.github.com/repos/{local.CCAM_REPO}/releases/latest': json.dumps({
                'tag_name': 'v0.99.0',
                'assets': [
                    {'name': 'checksums.txt', 'browser_download_url': 'https://github.com/jhyunwoo/ccam/releases/download/v0.99.0/checksums.txt'},
                    {'name': 'ccam_linux_amd64.tar.gz', 'browser_download_url': 'https://github.com/jhyunwoo/ccam/releases/download/v0.99.0/ccam_linux_amd64.tar.gz'},
                ],
            }).encode(),
            'https://github.com/jhyunwoo/ccam/releases/download/v0.99.0/checksums.txt': ('0' * 64 + '  ccam_linux_amd64.tar.gz\n').encode(),
            'https://github.com/jhyunwoo/ccam/releases/download/v0.99.0/ccam_linux_amd64.tar.gz': bad_archive,
            f'https://api.github.com/repos/{local.SWITCHER_REPO}/releases/latest': json.dumps({
                'tag_name': f'v{SWITCHER_VERSION}',
                'assets': [],
            }).encode(),
        }

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(local, 'WINDOWS', False), \
                patch.object(local, 'MACOS', False), \
                patch.object(local.platform, 'machine', return_value='x86_64'):
            dest = Path(tmp) / 'ClaudeLocal'
            res = local.sync_latest(dest, data, check_online=True, fetcher=lambda u, **kw: routes[u])
            self.assertEqual(res['upgraded'], [])
            self.assertTrue(any('SHA-256' in err for err in res['online_errors']))
            self.assertEqual(res['state']['ccam_version'], CCAM_VERSION)
            self.assertEqual(res['state']['switcher_version'], SWITCHER_DISPLAY)
            self.assertEqual(res['state']['source'], 'bundled')

    def test_stale_active_version_is_superseded_by_newer_bundled_payload(self):
        data = self._bundled('linux')
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(local, 'WINDOWS', False), \
                patch.object(local, 'MACOS', False), \
                patch.object(local.platform, 'machine', return_value='x86_64'):
            dest = Path(tmp) / 'ClaudeLocal'
            old_dir = dest / '0123456789abcdef'
            old_dir.mkdir(parents=True)
            (old_dir / 'ccam').write_bytes(b'old-0.13.0')
            old_state = {
                'schema': 1,
                'folder': '0123456789abcdef',
                'ccam_version': '0.13.0',
                'switcher_version': '1.6.0',
                'switcher_base_version': '1.6.0',
                'source': 'bundled',
                'files': {'ccam': hashlib.sha256(b'old-0.13.0').hexdigest()},
            }
            (dest / local.ACTIVE_STATE).write_text(json.dumps(old_state), encoding='utf-8')
            self.assertEqual(local.resolve_active(dest, data), (None, None))
            res = local.sync_latest(dest, data, check_online=False)
            self.assertEqual(res['state']['ccam_version'], CCAM_VERSION)
            self.assertEqual(res['state']['switcher_version'], SWITCHER_DISPLAY)
            folder, state = local.resolve_active(dest, data)
            self.assertEqual(folder, res['folder'])
            self.assertEqual(state['ccam_version'], CCAM_VERSION)

    def test_online_url_allowlist_and_offline_fallback(self):
        with self.assertRaises(ValueError):
            local._validate_https_url('http://github.com/a/b', local._GITHUB_DL_HOSTS)
        with self.assertRaises(ValueError):
            local._validate_https_url('https://evil.example/a/b', local._GITHUB_DL_HOSTS)

        data = self._bundled('linux')
        def offline(url, **kw):
            raise ValueError('network down')

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(local, 'WINDOWS', False), \
                patch.object(local, 'MACOS', False), \
                patch.object(local.platform, 'machine', return_value='x86_64'):
            dest = Path(tmp) / 'ClaudeLocal'
            res = local.sync_latest(dest, data, check_online=True, fetcher=offline)
            self.assertEqual(res['state']['ccam_version'], CCAM_VERSION)
            self.assertEqual(res['state']['source'], 'bundled')
            self.assertEqual(len(res['online_errors']), 2)

    def test_extract_switcher_rejects_symlink_and_traversal_and_windows_status(self):
        bad_tar = io.BytesIO()
        with tarfile.open(fileobj=bad_tar, mode='w:gz') as tf:
            sym = tarfile.TarInfo(name='ClaudeSwitcher-1.11.0-linux/linux/evil')
            sym.type = tarfile.SYMTYPE
            sym.linkname = '/etc/passwd'
            tf.addfile(sym)
        with self.assertRaises(ValueError):
            local._extract_switcher_files(bad_tar.getvalue(), 'ClaudeSwitcher-1.11.0-linux.tar.gz', 'linux')

        bad_zip = _make_zip({'ClaudeSwitcher-1.11.0-windows/windows/../../evil.ps1': b'bad'})
        with self.assertRaises(ValueError):
            local._extract_switcher_files(bad_zip, 'ClaudeSwitcher-1.11.0-windows.zip', 'windows')

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self.assertFalse(local.windows_switcher_status(home)['installed'])
            sw = home / '.claude-switcher'
            sw.mkdir()
            (sw / 'claude-switch.ps1').write_text('# core\n', encoding='utf-8')
            (sw / 'SwitcherUI.ps1').write_text('# ui\n', encoding='utf-8')
            (sw / 'version.txt').write_text('1.9.0\n', encoding='utf-8')
            info = local.windows_switcher_status(home)
            self.assertTrue(info['installed'])
            self.assertEqual(info['ui_script'], sw / 'SwitcherUI.ps1')
            self.assertEqual(info['installed_version'], '1.9.0')
            self.assertLess(local.parse_semver(info['installed_version']), local.parse_semver(SWITCHER_VERSION))

    def test_linux_switcher_command_compat_shim_handles_pygobject_348(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mon = root / 'claude-switcher/linux/monitor.py'
            mon.parent.mkdir(parents=True)
            mon.write_text(
                'import gi\n'
                'gi.Repository.get_default().prepend_search_path("/tmp/fake")\n'
                'print("SHIM_OK")\n',
                encoding='utf-8',
            )
            cmd = local.linux_switcher_command(root)
            self.assertEqual(cmd[-1], str(mon))
            if os.name == 'posix' and Path('/usr/bin/python3').exists():
                probe = subprocess.run(['/usr/bin/python3', '-c', 'import gi'], capture_output=True)
                if probe.returncode == 0:
                    out = subprocess.check_output(cmd, text=True, timeout=10).strip()
                    self.assertEqual(out, 'SHIM_OK')
