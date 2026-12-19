"""Unit tests for Windows Authenticode code signing helper (Azure Artifact Signing & PKCS#12)."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

import sign_windows as sw


class SignWindowsTests(unittest.TestCase):
    def test_resolve_mode_auto_and_explicit(self):
        self.assertEqual(sw.resolve_mode(None, {}), 'none')
        self.assertEqual(sw.resolve_mode('auto', {}), 'none')
        self.assertEqual(
            sw.resolve_mode('auto', {
                'AURELIS_AZURE_SIGN_ENDPOINT': 'https://eus.codesigning.azure.net/',
                'AURELIS_AZURE_SIGN_ACCOUNT': 'aurelis-signing',
                'AURELIS_AZURE_SIGN_PROFILE': 'aurelis-public-trust',
            }),
            'azure',
        )
        self.assertEqual(
            sw.resolve_mode('auto', {'AURELIS_SIGN_CERT_PATH': '/tmp/cert.pfx'}),
            'pkcs12',
        )
        with self.assertRaises(sw.SigningError):
            sw.resolve_mode('bogus', {})

    def test_azure_signing_builds_metadata_and_verifies_signature(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            exe = root / 'AURELIS-Setup.exe'
            exe.write_bytes(b'MZfixture')
            signtool = root / 'signtool.exe'
            signtool.write_bytes(b'MZ')
            dlib = root / 'Azure.CodeSigning.Dlib.dll'
            dlib.write_bytes(b'MZ')

            calls = []
            captured_meta = {}

            def fake_run(cmd, **kw):
                calls.append(list(cmd))
                if '/dmdf' in cmd:
                    meta_path = Path(cmd[cmd.index('/dmdf') + 1])
                    captured_meta.update(json.loads(meta_path.read_text(encoding='utf-8')))
                return SimpleNamespace(returncode=0, stdout='Signed OK', stderr='')

            env = {
                'AURELIS_SIGNTOOL_PATH': str(signtool),
                'AURELIS_AZURE_SIGN_DLIB': str(dlib),
                'AURELIS_AZURE_SIGN_ENDPOINT': 'https://eus.codesigning.azure.net/',
                'AURELIS_AZURE_SIGN_ACCOUNT': 'aurelis-acct',
                'AURELIS_AZURE_SIGN_PROFILE': 'aurelis-prof',
            }
            with patch('sign_windows.subprocess.run', side_effect=fake_run):
                used = sw.sign_executable(exe, mode='azure', env=env, verify=True)

            self.assertEqual(used, 'azure')
            self.assertEqual(len(calls), 2)
            self.assertIn('/dlib', calls[0])
            self.assertIn(sw.DEFAULT_AZURE_TIMESTAMP, calls[0])
            self.assertEqual(calls[1][:3], [str(signtool), 'verify', '/pa'])
            self.assertEqual(captured_meta, {
                'Endpoint': 'https://eus.codesigning.azure.net/',
                'CodeSigningAccountName': 'aurelis-acct',
                'CertificateProfileName': 'aurelis-prof',
            })

    def test_azure_signing_rejects_non_https_endpoint_and_missing_env(self):
        with tempfile.TemporaryDirectory() as td:
            exe = Path(td) / 'AURELIS-Setup.exe'
            exe.write_bytes(b'MZ')
            signtool = Path(td) / 'signtool.exe'
            signtool.write_bytes(b'MZ')
            dlib = Path(td) / 'Azure.CodeSigning.Dlib.dll'
            dlib.write_bytes(b'MZ')
            base_env = {'AURELIS_SIGNTOOL_PATH': str(signtool), 'AURELIS_AZURE_SIGN_DLIB': str(dlib)}
            with self.assertRaises(sw.SigningError):
                sw.sign_executable(exe, mode='azure', env=base_env)
            with self.assertRaises(sw.SigningError):
                sw.sign_executable(exe, mode='azure', env={
                    **base_env,
                    'AURELIS_AZURE_SIGN_ENDPOINT': 'http://insecure.example/',
                    'AURELIS_AZURE_SIGN_ACCOUNT': 'acct',
                    'AURELIS_AZURE_SIGN_PROFILE': 'prof',
                })

    def test_pkcs12_osslsigncode_uses_readpass_file_never_exposing_password_in_argv(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            exe = root / 'AURELIS-Setup.exe'
            exe.write_bytes(b'MZorig')
            cert = root / 'cert.pfx'
            cert.write_bytes(b'PFX')

            calls = []

            def fake_run(cmd, **kw):
                calls.append(list(cmd))
                if '-out' in cmd:
                    Path(cmd[cmd.index('-out') + 1]).write_bytes(b'MZsigned')
                return SimpleNamespace(returncode=0, stdout='OK', stderr='')

            env = {
                'AURELIS_SIGN_CERT_PATH': str(cert),
                'AURELIS_SIGN_CERT_PASSWORD': 'SUPER-SECRET-CERT-PASSWORD',
            }
            with patch('sign_windows.find_signtool', return_value=None), \
                    patch('sign_windows.shutil.which', return_value='/usr/bin/osslsigncode'), \
                    patch('sign_windows.subprocess.run', side_effect=fake_run):
                used = sw.sign_executable(exe, mode='pkcs12', env=env, verify=True)

            self.assertEqual(used, 'pkcs12')
            self.assertEqual(exe.read_bytes(), b'MZsigned')
            self.assertEqual(len(calls), 2)
            for argv in calls:
                self.assertNotIn('SUPER-SECRET-CERT-PASSWORD', ' '.join(argv))
            self.assertIn('-readpass', calls[0])
            self.assertEqual(calls[1][:2], ['/usr/bin/osslsigncode', 'verify'])

    def test_sign_artifact_supports_msi_packages(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            msi_file = root / 'AURELIS-Setup.msi'
            msi_file.write_bytes(b'\xd0\xcf\x11\xe0msi-orig')
            cert = root / 'cert.pfx'
            cert.write_bytes(b'PFX')

            def fake_run(cmd, **kw):
                if '-out' in cmd:
                    Path(cmd[cmd.index('-out') + 1]).write_bytes(b'\xd0\xcf\x11\xe0msi-signed')
                return SimpleNamespace(returncode=0, stdout='OK', stderr='')

            env = {'AURELIS_SIGN_CERT_PATH': str(cert), 'AURELIS_SIGN_CERT_PASSWORD': 'pw'}
            with patch('sign_windows.find_signtool', return_value=None), \
                    patch('sign_windows.shutil.which', return_value='/usr/bin/osslsigncode'), \
                    patch('sign_windows.subprocess.run', side_effect=fake_run):
                used = sw.sign_artifact(msi_file, mode='pkcs12', env=env, verify=True)

            self.assertEqual(used, 'pkcs12')
            self.assertEqual(msi_file.read_bytes(), b'\xd0\xcf\x11\xe0msi-signed')


if __name__ == '__main__':
    unittest.main()
