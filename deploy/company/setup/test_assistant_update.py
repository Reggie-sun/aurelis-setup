import base64
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import assistant_update as update
import build_update
import configure
import portal_release


class UpdateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(update, 'directory', return_value=self.root))
        self.enterContext(patch.object(update, 'authenticate'))

    def note(self, release='2.1.1', system=update.SYSTEM, fail=False):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, 'w') as z:
            z.writestr('__main__.py', 'raise SystemExit(1)' if fail else 'print("ok")')
            z.writestr('claude-local.zip', release)
        self.data = stream.getvalue()
        body = dict(version=release, platform=system, protocol=1, sha256=hashlib.sha256(self.data).hexdigest(),
                    size=len(self.data))
        return json.dumps(dict(body=base64.b64encode(json.dumps(body).encode()).decode(), signature='')).encode()

    def receive(self, path, output, limit):
        self.assertEqual(path, update.BASE + hashlib.sha256(self.data).hexdigest() + '.pyz')
        self.assertEqual(limit, len(self.data))
        output.write(self.data)

    def apply(self, note):
        return update.apply(note, self.receive, lambda msg: None)

    def test_downgrade_or_replay_skips_download(self):
        self.apply(self.note())
        for release in ('2.0.9', '2.1.1'):
            msg = update.apply(self.note(release), self.fail, lambda msg: None)
            self.assertIn('2.1.1', msg)

    def test_wrong_platform_or_signature(self):
        with self.assertRaises(ValueError):
            self.apply(self.note(system='other'))
        update.authenticate.side_effect = ValueError('invalid')
        with self.assertRaises(ValueError):
            self.apply(self.note())
        self.assertFalse((self.root / 'current.json').exists())

    def test_background_start_is_nonblocking_and_once_per_process(self):
        with patch.object(update, '_background_started', False), patch.object(update, 'Thread') as thread:
            update.start_background_check()
            update.start_background_check()
        thread.assert_called_once_with(target=update._background_check, daemon=False)
        thread.return_value.start.assert_called_once_with()

    def test_background_check_installs_update_without_rewriting_it(self):
        note = self.note()
        def receive(path, output, limit):
            if path == update.BASE + update.SYSTEM + '.json':
                output.write(note)
            else:
                self.receive(path, output, limit)

        with patch.object(portal_release, '_receive', side_effect=receive) as request:
            update._background_check()
            pointer = self.root / 'current.json'
            first = pointer.stat().st_mtime_ns
            self.assertEqual(update.active()[1]['version'], '2.1.1')
            self.assertEqual(request.call_count, 2)
            update._background_check()
            self.assertEqual(request.call_count, 2)
            self.assertIn('2.1.1', update.check(lambda msg: None))
            self.assertEqual(request.call_count, 3)
            self.assertEqual(pointer.stat().st_mtime_ns, first)

    def test_background_failure_preserves_version_and_throttles_only_automatic_checks(self):
        self.apply(self.note())
        with patch.object(portal_release, '_receive', side_effect=OSError('offline')) as request:
            update._background_check()
            update._background_check()
            self.assertEqual(request.call_count, 1)
            with self.assertRaises(OSError):
                update.check(lambda msg: None)
            self.assertEqual(request.call_count, 2)
            with patch.object(update, 'time', return_value=update.time() + update.AUTO_RETRY_INTERVAL):
                update._background_check()
            self.assertEqual(request.call_count, 3)
        self.assertEqual(update.active()[1]['version'], '2.1.1')

    def test_overlapping_background_and_manual_checks_skip_network(self):
        with configure._lock(self.root), patch.object(portal_release, '_receive') as request:
            update._background_check()
            self.assertIn('正在检查', update.check(lambda msg: None))
        request.assert_not_called()
        self.assertFalse((self.root / 'automatic-check').exists())

    def test_background_does_not_fetch_installers_on_missing_manifest(self):
        with patch.object(portal_release, '_receive', side_effect=ValueError('官网返回 HTTP 404')):
            with patch.object(portal_release, 'public_version', return_value='2.1.1') as package:
                update._background_check()
                package.assert_not_called()
                self.assertIn('尚未发布', update.check(lambda msg: None))
                package.assert_called_once_with()

    def test_rejected_background_update_keeps_previous_pointer(self):
        previous = self.note()
        self.apply(previous)
        candidate = self.note('2.1.2', fail=True)

        def receive(path, output, limit):
            if path == update.BASE + update.SYSTEM + '.json':
                output.write(candidate)
            else:
                self.receive(path, output, limit)

        with patch.object(portal_release, '_receive', side_effect=receive):
            update._background_check()
        self.assertEqual((self.root / 'current.json').read_bytes(), previous)
        self.assertFalse((self.root / 'previous.json').exists())
        self.assertEqual(update.active()[1]['version'], '2.1.1')

    def test_abrupt_check_exit_does_not_throttle_next_start(self):
        with patch.object(update, '_check', side_effect=SystemExit(1)):
            with self.assertRaises(SystemExit):
                update._background_check()
        self.assertFalse((self.root / 'automatic-check').exists())

    def test_retired_managed_object_is_pruned_after_latest_archive_starts(self):
        self.apply(self.note('2.1.1'))
        older = update.active()[0]
        self.apply(self.note('2.1.2'))
        fallback = update.active()[0]
        self.apply(self.note('2.1.3'))
        latest = update.active()[0]
        unrelated = self.root / ('1' * 64 + '.pyz')
        unrelated.write_bytes(b'user file')
        self.assertTrue(older.exists())
        with patch.object(update, '_runtime_archive', return_value=older, create=True):
            update._prune_retired(self.root)
        self.assertTrue(older.exists())

        with update._pin_archive(older):
            with patch.object(update, '_runtime_archive', return_value=latest, create=True):
                update._prune_retired(self.root)
            self.assertTrue(older.exists())

        with patch.object(update, '_runtime_archive', return_value=latest, create=True):
            update._prune_retired(self.root)
            update._prune_retired(self.root)
        self.assertFalse(older.exists())
        self.assertTrue(fallback.exists())
        self.assertTrue(latest.exists())
        self.assertEqual(unrelated.read_bytes(), b'user file')

    def test_prune_refuses_changed_old_archive(self):
        self.apply(self.note('2.1.1'))
        older = update.active()[0]
        self.apply(self.note('2.1.2'))
        self.apply(self.note('2.1.3'))
        older.write_bytes(b'replaced by user')
        with patch.object(update, '_runtime_archive', return_value=update.active()[0], create=True):
            update._prune_retired(self.root)
        self.assertEqual(older.read_bytes(), b'replaced by user')

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux directory pinning')
    def test_uninstall_does_not_follow_replaced_directory(self):
        updates = self.root / 'updates'
        updates.mkdir()
        marker = 'automatic-check'
        (updates / marker).write_bytes(b'checked\n')
        other = self.root / 'other'
        other.mkdir()
        (other / marker).write_bytes(b'checked\n')
        lock = configure._lock

        def swapped(path):
            updates.rename(self.root / 'moved')
            updates.symlink_to(other, target_is_directory=True)
            return lock(path)

        with patch.object(update, 'directory', return_value=updates), patch.object(configure, '_lock', swapped):
            update.uninstall_cleanup()
        self.assertEqual((other / marker).read_bytes(), b'checked\n')
        self.assertFalse((other / 'setup.lock').exists())

    def test_uninstall_clears_only_known_update_check_state(self):
        marker = self.root / 'automatic-check'
        for value in (b'checked\n', b''):
            marker.write_bytes(value)
            update.uninstall_cleanup()
            self.assertFalse(marker.exists())
        # Production writes bytes. Windows text-mode fixtures used to create
        # CRLF here, which is not a marker owned by the updater.
        for value in (b'do not delete', b'checked\r\n', b'checked!\n', b'checked\r\n!', b'checked\n!'):
            marker.write_bytes(value)
            update.uninstall_cleanup()
            self.assertEqual(marker.read_bytes(), value)

    def test_uninstall_removes_verified_current_previous_and_retired_payloads(self):
        archives = []
        for release in ('2.1.1', '2.1.2', '2.1.3'):
            self.apply(self.note(release))
            archives.append(update.active()[0])
        retired = archives[0].with_suffix('.retired.json')
        unknown = self.root / ('1' * 64 + '.pyz')
        unknown.write_bytes(b'user data')

        update.uninstall_cleanup()
        update.uninstall_cleanup()

        for path in (*archives, retired, self.root / 'current.json', self.root / 'previous.json'):
            self.assertFalse(path.exists(), path.name)
        self.assertEqual(unknown.read_bytes(), b'user data')

    def test_uninstall_can_retry_busy_payload_and_preserves_damaged_or_legacy(self):
        self.apply(self.note('2.1.1'))
        old = update.active()[0]
        self.apply(self.note('2.1.2'))
        busy = update.active()[0]
        old.write_bytes(b'changed')
        legacy_note = self.note('2.0.28')
        legacy = self.root / (hashlib.sha256(self.data).hexdigest() + '.pyz')
        legacy.write_bytes(self.data)
        legacy_pointer = legacy.with_suffix('.retired.json')
        legacy_pointer.write_bytes(legacy_note)

        with update._pin_archive(busy):
            update.uninstall_cleanup()
        self.assertEqual(update.active()[0], busy)

        update.uninstall_cleanup()
        self.assertFalse(busy.exists())
        self.assertFalse((self.root / 'current.json').exists())
        self.assertTrue((self.root / 'previous.json').exists())
        self.assertEqual(old.read_bytes(), b'changed')
        self.assertTrue(legacy.exists())
        self.assertEqual(legacy_pointer.read_bytes(), legacy_note)

    def test_uninstall_preserves_invalid_manifests_and_links(self):
        self.apply(self.note())
        payload = update.active()[0]
        elsewhere = self.root / 'elsewhere'
        payload.rename(elsewhere)
        try:
            payload.symlink_to(elsewhere)
        except (OSError, NotImplementedError):
            self.skipTest('symbolic links unavailable')
        invalid = self.root / 'previous.json'
        invalid.write_bytes(b'user data')
        note = self.root / 'current.json'
        saved = note.read_bytes()

        update.uninstall_cleanup()
        self.assertEqual(note.read_bytes(), saved)
        self.assertEqual(invalid.read_bytes(), b'user data')
        self.assertTrue(payload.is_symlink())
        self.assertEqual(payload.read_bytes(), self.data)

        redirect = self.root / 'redirect'
        redirect.symlink_to(self.root, target_is_directory=True)
        payload.unlink()
        elsewhere.rename(payload)
        with patch.object(update, 'directory', return_value=redirect):
            update.uninstall_cleanup()
        self.assertEqual(payload.read_bytes(), self.data)
        self.assertEqual(note.read_bytes(), saved)

    def test_uninstall_preserves_hard_linked_payload_and_its_manifest(self):
        self.apply(self.note())
        payload = update.active()[0]
        user_file = self.root / 'linked-user-file'
        try:
            user_file.hardlink_to(payload)
        except (OSError, NotImplementedError):
            self.skipTest('hard links unavailable')

        update.uninstall_cleanup()

        self.assertEqual(payload.read_bytes(), self.data)
        self.assertEqual(user_file.read_bytes(), self.data)
        self.assertTrue((self.root / 'current.json').exists())

    def test_uninstall_skips_absent_directory_and_busy_update_transaction(self):
        absent = self.root / 'not-installed'
        with patch.object(update, 'directory', return_value=absent):
            update.uninstall_cleanup()
        self.assertFalse(absent.exists())

        self.apply(self.note())
        payload = update.active()[0]
        with configure._lock(self.root):
            update.uninstall_cleanup()
        self.assertTrue(payload.exists())
        self.assertEqual(update.active()[0], payload)

    def test_base_uninstall_runs_update_cleanup_even_if_config_cleanup_fails(self):
        import egress_setup
        import unified_access

        self.apply(self.note())
        payload = update.active()[0]
        with patch.object(sys, 'argv', ['base.pyz', '--uninstall-cleanup']):
            with patch.object(egress_setup, 'uninstall_cleanup_all', side_effect=OSError('fixture')) as clean:
                self.assertEqual(unified_access.run('', windows=True), 0)
        clean.assert_called_once_with(archive_path=Path('base.pyz'), os_name='nt')
        self.assertFalse(payload.exists())

    def test_recover_previous_when_damaged(self):
        self.apply(self.note())
        self.apply(self.note('2.1.2'))
        update.active()[0].write_bytes(b'broken')
        self.assertEqual(update.active()[1]['version'], '2.1.1')

    def test_active_rejects_oversized_pointer_before_verification(self):
        (self.root / 'current.json').write_bytes(b' ' * 20000)
        self.assertIsNone(update.active())
        update.authenticate.assert_not_called()

    def test_pin_loaded_archive_failure_does_not_abort_import(self):
        archive = self.root / ('1' * 64 + '.pyz')
        with patch.object(update, '_runtime_archive', return_value=archive):
            with patch.object(update, '_pin_archive', side_effect=OSError('busy')) as pin:
                self.assertIsNone(update._pin_loaded_archive())
            pin.assert_called_once_with(archive)

    def test_failure_keeps_working_version(self):
        self.apply(self.note())
        for broken in ('short', 'substituted', 'offline', 'startup'):
            note = self.note('2.1.2', fail=broken == 'startup')
            def bad(path, output, limit):
                if broken == 'offline':
                    raise OSError('offline')
                if broken == 'startup':
                    return self.receive(path, output, limit)
                output.write(b'x' * (limit if broken == 'substituted' else 1))
            with self.assertRaises((ValueError, OSError, subprocess.CalledProcessError)):
                update.apply(note, bad, lambda msg: None)
            self.assertEqual(update.active()[1]['version'], '2.1.1')

    def test_version(self):
        self.assertGreater(update.version('2.0.20'), update.version('2.0.9'))
        for bad in ('-1', '2.0', '2.0.01', '2.0.1/../', None):
            with self.assertRaises(ValueError):
                update.version(bad)

    def test_reject_ambiguous_portal(self):
        name = 'AURELIS-Setup.deb'
        page = ('<strong>' + name + '</strong>: <code>' + 'a'*64 + '</code>').encode()
        self.assertEqual(portal_release._expected_hash(page, name), 'a'*64)
        for invalid in (page+page, b'', page.replace(b'.deb', b'.msi')):
            with self.assertRaises(ValueError):
                portal_release._expected_hash(invalid, name)


class ManagedWorkerTests(unittest.TestCase):
    def test_launch_is_detached_and_does_not_pass_client_arguments(self):
        import sys
        with tempfile.TemporaryDirectory() as tmp, patch.object(update,'directory',return_value=Path(tmp)), \
                patch.object(update,'_runtime_archive',return_value=Path('assistant.pyz')), \
                patch.object(update,'_background_started',False), patch.object(subprocess,'Popen') as popen, \
                patch.object(sys,'argv',['setup.pyz','--launch','pi','private path']):
            update.start_background_check(detached=True)
            update.start_background_check(detached=True)
            popen.assert_called_once()
            args,kw=popen.call_args
            self.assertEqual(args[0],[sys.executable,'-I','-B','assistant.pyz','--cli','update-worker'])
            for stream in ('stdin','stdout','stderr'):
                self.assertEqual(kw[stream],subprocess.DEVNULL)

    def test_worker_offline_and_recent_check(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(update,'directory',return_value=Path(tmp)), \
                patch.object(update,'_runtime_archive',return_value=Path('assistant.pyz')), \
                patch.object(update,'_background_started',False), patch.object(subprocess,'Popen',side_effect=OSError) as popen:
            marker=Path(tmp)/'automatic-check'
            marker.write_bytes(b'checked')
            update.start_background_check(detached=True)
            popen.assert_not_called()
            marker.unlink()
            update.start_background_check(detached=True)
            popen.assert_called_once()
            self.assertFalse(update._background_started)

    def test_shared_worker_never_resolves_authorization(self):
        import sys, unified_access
        with patch.object(sys,'argv',['setup.pyz','--cli','update-worker']), \
                patch.object(unified_access,'resolve') as resolve, patch.object(update,'_background_check') as check:
            self.assertEqual(unified_access.run('',windows=True),0)
            check.assert_called_once()
            resolve.assert_not_called()


class BootstrapTests(unittest.TestCase):
    def test_bootstrap_does_not_preload_installer_dependencies(self):
        script = """import sys
import assistant_update
assistant_update.bootstrap()
assert 'configure' not in sys.modules and 'portal_release' not in sys.modules
"""
        with tempfile.TemporaryDirectory() as home:
            import os
            subprocess.run([sys.executable, '-B', '-c', script],
                           cwd=Path(__file__).parent, check=True,
                           env=dict(os.environ, HOME=home, LOCALAPPDATA=home))


@unittest.skipUnless(os.name != 'nt' and Path('/usr/bin/openssl').is_file(), 'requires /usr/bin/openssl')
class RealOpenSSLSignatureRoundtripTests(unittest.TestCase):
    def test_publish_verify_and_reject_tampering_with_real_openssl(self):
        next_version = '9.9.9'
        self.assertGreater(update.version(next_version), update.version(update.VERSION))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            priv_key = root / 'signing.pem'
            pub_key = root / 'public.pem'
            subprocess.run(
                ['/usr/bin/openssl', 'genrsa', '-out', str(priv_key), '2048'],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ['/usr/bin/openssl', 'rsa', '-in', str(priv_key), '-pubout', '-out', str(pub_key)],
                check=True,
                capture_output=True,
            )
            src_pyz = root / 'src.pyz'
            with zipfile.ZipFile(src_pyz, 'w') as zf:
                zf.writestr('assistant_update.py', Path(update.__file__).read_bytes())

            pub_bytes = pub_key.read_bytes()
            orig_asset = update.asset

            def fake_asset(name):
                if name == 'assistant-update.pem':
                    return pub_bytes
                return orig_asset(name)

            out_dir = root / 'out'
            with patch.object(update, 'asset', side_effect=fake_asset):
                build_update.publish(src_pyz, update.SYSTEM, next_version, priv_key, out_dir)
                raw = (out_dir / f'{update.SYSTEM}.json').read_bytes()
                verified = update.manifest(raw)
                self.assertEqual(verified['version'], next_version)

                envelope = json.loads(raw)
                tampered_body = bytearray(base64.b64decode(envelope['body'], validate=True))
                tampered_body[-2] ^= 1
                bad_body_raw = json.dumps(
                    dict(envelope, body=base64.b64encode(bytes(tampered_body)).decode())
                ).encode()
                with self.assertRaisesRegex(ValueError, '^更新签名不正确$'):
                    update.manifest(bad_body_raw)

                tampered_sig = bytearray(base64.b64decode(envelope['signature'], validate=True))
                tampered_sig[0] ^= 1
                bad_sig_raw = json.dumps(
                    dict(envelope, signature=base64.b64encode(bytes(tampered_sig)).decode())
                ).encode()
                with self.assertRaisesRegex(ValueError, '^更新签名不正确$'):
                    update.manifest(bad_sig_raw)
