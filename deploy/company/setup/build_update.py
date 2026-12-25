"""Build signed universal assistant updates locally, without repackaging MSI or DEB."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import zipfile

import assistant_update as update

HERE = Path(__file__).resolve().parent
BOOT = """import sys
if sys.argv[1:2] not in (['--self-test'], ['--aurelis-image-mcp'], ['--aurelis-web-search-mcp'], ['--egress-tz-helper']):
    import assistant_update
    if sys.argv[1:2] == ['--update-probe']:
        if sys.argv[2:] != [assistant_update.VERSION, assistant_update.SYSTEM]:
            raise SystemExit(2)
        import tkinter, claude_local, unified_access, portal_release, app_center, codex_handoff_catalog
        if sys.platform == 'win32':
            import launcher
        elif sys.platform == 'darwin':
            import macos_support
            import linux_setup
        else:
            import linux_setup
        raise SystemExit(0)
    assistant_update.bootstrap()
"""


def bundle(bundle):
    for name in ('assistant_update.py', 'portal_release.py'):
        bundle.writestr(zipfile.ZipInfo(name), (HERE / name).read_bytes())
    for ext in ('xml', 'pem'):
        name = 'assistant-update.' + ext
        bundle.writestr(zipfile.ZipInfo(name), (HERE / 'assets' / name).read_bytes())


def publish(source, system, release, key, out):
    update.version(release)
    if update.version(release) < update.version(update.VERSION):
        raise ValueError('版本号低于基础安装器')
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / 'setup.pyz'
        with zipfile.ZipFile(source) as src, zipfile.ZipFile(target, 'w') as dst:
            for name in src.namelist():
                data = src.read(name)
                if name == 'assistant_update.py':
                    marker = f"VERSION = '{update.VERSION}'".encode()
                    if data.count(marker) != 1:
                        raise ValueError('版本标记不匹配')
                    data = data.replace(marker, f"VERSION = '{release}'".encode())
                dst.writestr(zipfile.ZipInfo(name), data, compress_type=zipfile.ZIP_DEFLATED)
        content = target.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    body = json.dumps(dict(protocol=update.PROTOCOL, platform=system, version=release,
                           sha256=digest, size=len(content)), sort_keys=True).encode()
    signature = subprocess.check_output(['/usr/bin/openssl', 'dgst', '-sha256', '-sign', key], input=body)
    update.authenticate(body, signature)
    note = json.dumps(dict(body=base64.b64encode(body).decode(), signature=base64.b64encode(signature).decode())).encode()
    out.mkdir(parents=True, exist_ok=True)
    update.write_atomic(out / (digest + '.pyz'), content)
    update.write_atomic(out / (system + '.json'), note)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', required=True)
    parser.add_argument('--key', type=Path, default=Path.home() / '.config/aurelis/assistant-update/signing.pem')
    parser.add_argument('--platform', choices=('all', 'linux', 'windows', 'macos'), default='all')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'setup.pyz'
        if args.platform in ('all', 'linux'):
            from build_linux import universal_archive
            universal_archive(path)
            publish(path, 'linux', args.version, args.key, args.out)
        if args.platform in ('all', 'windows'):
            from build_windows import make_application
            make_application(path, universal=True)
            publish(path, 'windows', args.version, args.key, args.out)
        if args.platform in ('all', 'macos'):
            from build_macos import universal_archive as macos_archive
            macos_archive(path)
            publish(path, 'macos', args.version, args.key, args.out)


if __name__ == '__main__':
    main()
