"""Windows Authenticode code signing helper for AURELIS-Setup.exe and AURELIS-Setup.msi.

Supports:
  - Microsoft Azure Artifact Signing (formerly Trusted Signing) via signtool.exe + Azure.CodeSigning.Dlib.dll
  - PKCS#12 (.pfx/.p12) certificates via signtool.exe (Windows) or osslsigncode (Linux)

Pure Python stdlib. Never logs credentials or passes secrets to stdout.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

DEFAULT_AZURE_TIMESTAMP = 'http://timestamp.acs.microsoft.com'
DEFAULT_PKCS12_TIMESTAMP = 'http://timestamp.digicert.com'
PUBLISHER_DESC = 'AURELIS Setup'
PUBLISHER_URL = 'https://aurelisapi.com'


class SigningError(RuntimeError):
    """Raised when requested code signing or signature verification fails."""


def resolve_mode(mode: str | None = None, env: dict[str, str] | None = None) -> str:
    env_map = os.environ if env is None else env
    raw = (mode or env_map.get('AURELIS_SIGN_MODE') or 'none').strip().lower()
    if raw not in ('none', 'auto', 'azure', 'pkcs12'):
        raise SigningError(f'Unsupported sign mode: {raw}')
    if raw != 'auto':
        return raw
    if all(env_map.get(k, '').strip() for k in (
        'AURELIS_AZURE_SIGN_ENDPOINT',
        'AURELIS_AZURE_SIGN_ACCOUNT',
        'AURELIS_AZURE_SIGN_PROFILE',
    )):
        return 'azure'
    if env_map.get('AURELIS_SIGN_CERT_PATH', '').strip():
        return 'pkcs12'
    return 'none'


def find_signtool(env: dict[str, str] | None = None) -> str | None:
    env_map = os.environ if env is None else env
    if explicit := env_map.get('AURELIS_SIGNTOOL_PATH', '').strip():
        p = Path(explicit)
        if p.is_file():
            return str(p)
    if found := shutil.which('signtool.exe') or shutil.which('signtool'):
        return found
    if os.name == 'nt':
        roots = [
            env_map.get('ProgramFiles(x86)') or env_map.get('PROGRAMFILES(X86)'),
            env_map.get('ProgramFiles') or env_map.get('PROGRAMFILES'),
        ]
        for root in roots:
            if not root:
                continue
            kits = Path(root) / 'Windows Kits/10/bin'
            if not kits.is_dir():
                continue
            candidates = sorted(kits.glob('*/x64/signtool.exe'), reverse=True)
            if candidates:
                return str(candidates[0])
    return None


def find_azure_dlib(env: dict[str, str] | None = None) -> str | None:
    env_map = os.environ if env is None else env
    if explicit := env_map.get('AURELIS_AZURE_SIGN_DLIB', '').strip():
        p = Path(explicit)
        if p.is_file():
            return str(p)
    local = env_map.get('LOCALAPPDATA') or env_map.get('USERPROFILE')
    search_roots = []
    if local:
        base = Path(local)
        search_roots.extend([
            base / 'Microsoft/MicrosoftArtifactSigningClientTools',
            base / 'Microsoft/MicrosoftTrustedSigningClientTools',
        ])
    userprofile = env_map.get('USERPROFILE')
    if userprofile:
        search_roots.append(Path(userprofile) / '.nuget/packages/microsoft.trusted.signing.client')
        search_roots.append(Path(userprofile) / '.nuget/packages/microsoft.artifact.signing.client')
    for root in search_roots:
        if not root.is_dir():
            continue
        for match in sorted(root.rglob('Azure.CodeSigning.Dlib.dll'), reverse=True):
            if 'x64' in str(match).lower() or match.is_file():
                return str(match)
    return None


def _build_azure_metadata(env: dict[str, str]) -> dict[str, str]:
    endpoint = env.get('AURELIS_AZURE_SIGN_ENDPOINT', '').strip()
    account = env.get('AURELIS_AZURE_SIGN_ACCOUNT', '').strip()
    profile = env.get('AURELIS_AZURE_SIGN_PROFILE', '').strip()
    if not (endpoint and account and profile):
        raise SigningError(
            'Azure Artifact Signing requires AURELIS_AZURE_SIGN_ENDPOINT, '
            'AURELIS_AZURE_SIGN_ACCOUNT, and AURELIS_AZURE_SIGN_PROFILE.'
        )
    if not endpoint.startswith('https://'):
        raise SigningError('AURELIS_AZURE_SIGN_ENDPOINT must be an https:// URI.')
    return {
        'Endpoint': endpoint,
        'CodeSigningAccountName': account,
        'CertificateProfileName': profile,
    }


def verify_signature(exe_path: Path, *, env: dict[str, str] | None = None) -> None:
    """Verify Authenticode PE signature using signtool.exe (Windows) or osslsigncode (Linux)."""
    env_map = dict(os.environ) if env is None else dict(env)
    exe_path = Path(exe_path).resolve()
    if not exe_path.is_file():
        raise SigningError(f'Missing executable to verify: {exe_path}')

    if signtool := find_signtool(env_map):
        cp = subprocess.run(
            [signtool, 'verify', '/pa', '/v', str(exe_path)],
            capture_output=True, text=True, check=False,
        )
        if cp.returncode != 0:
            raise SigningError(f'signtool verify failed (rc={cp.returncode}): {(cp.stderr or cp.stdout).strip()[:400]}')
        return

    if osslsign := shutil.which('osslsigncode'):
        cp = subprocess.run(
            [osslsign, 'verify', '-in', str(exe_path)],
            capture_output=True, text=True, check=False,
        )
        if cp.returncode != 0:
            raise SigningError(f'osslsigncode verify failed (rc={cp.returncode}): {(cp.stderr or cp.stdout).strip()[:400]}')
        return

    raise SigningError('No signature verification tool found (need signtool.exe or osslsigncode).')


def sign_executable(exe_path: Path, *, mode: str | None = None, env: dict[str, str] | None = None, verify: bool = True) -> str:
    """Sign exe_path in place when mode resolves to 'azure' or 'pkcs12'. Returns resolved mode."""
    env_map = dict(os.environ) if env is None else dict(env)
    resolved = resolve_mode(mode, env_map)
    if resolved == 'none':
        return 'none'

    exe_path = Path(exe_path).resolve()
    if not exe_path.is_file():
        raise SigningError(f'Executable not found: {exe_path}')

    if resolved == 'azure':
        signtool = find_signtool(env_map)
        if not signtool:
            raise SigningError('Azure Artifact Signing requires Windows signtool.exe (Windows 10/11 SDK).')
        dlib = find_azure_dlib(env_map)
        if not dlib:
            raise SigningError(
                'Azure.CodeSigning.Dlib.dll not found. Install Microsoft Artifact Signing Client Tools '
                'or set AURELIS_AZURE_SIGN_DLIB.'
            )
        metadata = _build_azure_metadata(env_map)
        ts_url = env_map.get('AURELIS_SIGN_TIMESTAMP_URL', '').strip() or DEFAULT_AZURE_TIMESTAMP
        with tempfile.TemporaryDirectory(prefix='aurelis-sign-') as tmp:
            meta_file = Path(tmp) / 'metadata.json'
            meta_file.write_text(json.dumps(metadata, indent=2), encoding='utf-8')
            cmd = [
                signtool, 'sign', '/v', '/fd', 'SHA256',
                '/tr', ts_url, '/td', 'SHA256',
                '/dlib', dlib, '/dmdf', str(meta_file),
                str(exe_path),
            ]
            cp = subprocess.run(cmd, env=env_map, capture_output=True, text=True, check=False)
            if cp.returncode != 0:
                raise SigningError(f'Azure Artifact Signing failed (rc={cp.returncode}): {(cp.stderr or cp.stdout).strip()[:500]}')
        if verify:
            verify_signature(exe_path, env=env_map)
        return 'azure'

    # pkcs12 mode
    cert_path = Path(env_map.get('AURELIS_SIGN_CERT_PATH', '').strip())
    if not str(cert_path) or not cert_path.is_file():
        raise SigningError('AURELIS_SIGN_CERT_PATH must point to an existing .pfx/.p12 certificate file.')
    password = env_map.get('AURELIS_SIGN_CERT_PASSWORD', '')
    ts_url = env_map.get('AURELIS_SIGN_TIMESTAMP_URL', '').strip() or DEFAULT_PKCS12_TIMESTAMP

    if signtool := find_signtool(env_map):
        cmd = [
            signtool, 'sign', '/v', '/fd', 'SHA256',
            '/tr', ts_url, '/td', 'SHA256',
            '/d', PUBLISHER_DESC, '/du', PUBLISHER_URL,
            '/f', str(cert_path),
        ]
        if password:
            cmd.extend(['/p', password])
        cmd.append(str(exe_path))
        cp = subprocess.run(cmd, env=env_map, capture_output=True, text=True, check=False)
        if cp.returncode != 0:
            raise SigningError('signtool PKCS#12 signing failed (check certificate path/password and timestamp server).')
    elif osslsign := shutil.which('osslsigncode'):
        with tempfile.TemporaryDirectory(prefix='aurelis-sign-') as tmp:
            out_file = Path(tmp) / exe_path.name
            pass_file = Path(tmp) / 'pass.txt'
            pass_file.write_text(password + '\n', encoding='utf-8')
            try:
                os.chmod(pass_file, 0o600)
            except OSError:
                pass
            cmd = [
                osslsign, 'sign',
                '-h', 'sha256',
                '-pkcs12', str(cert_path),
                '-readpass', str(pass_file),
                '-n', PUBLISHER_DESC,
                '-i', PUBLISHER_URL,
                '-ts', ts_url,
                '-in', str(exe_path),
                '-out', str(out_file),
            ]
            cp = subprocess.run(cmd, env=env_map, capture_output=True, text=True, check=False)
            if cp.returncode != 0:
                raise SigningError(f'osslsigncode signing failed (rc={cp.returncode}).')
            shutil.copyfile(out_file, exe_path)
    else:
        raise SigningError('PKCS#12 signing requires signtool.exe (Windows) or osslsigncode (Linux).')

    if verify:
        verify_signature(exe_path, env=env_map)
    return 'pkcs12'


# Alias for signing either PE (.exe/.dll) or Windows Installer (.msi) packages.
sign_artifact = sign_executable


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('exe', type=Path, help='Path to Windows installer (.exe or .msi)')
    parser.add_argument('--mode', choices=('none', 'auto', 'azure', 'pkcs12'), default=None)
    parser.add_argument('--verify-only', action='store_true')
    parser.add_argument('--no-verify', action='store_true')
    args = parser.parse_args()
    if args.verify_only:
        verify_signature(args.exe)
        print(f'Verified Authenticode signature: {args.exe}')
        return 0
    used = sign_executable(args.exe, mode=args.mode, verify=not args.no_verify)
    print(f'Signing completed (mode={used}): {args.exe}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
