"""Refresh the offline payloads from a reviewed Git tree and verified ccam releases."""
import argparse
import hashlib
from pathlib import Path
import subprocess
import tarfile
import zipfile

HERE = Path(__file__).resolve().parent
REV = 'c2b77f1075ca948cea1f39adc58365260fb8aa9c'
# https://github.com/jhyunwoo/ccam/releases/download/v0.13.0/checksums.txt
SHA = {
    'ccam_linux_amd64.tar.gz': '6c7540bc5e5159b2b3d386e9cf08f8f26d5b32a5b039ff2b152d9f0c36be52f6',
    'ccam_linux_arm64.tar.gz': '67632c9a4eee4ff2cdeb9f347ced4579a112fe4fe442e3bf72666747431a8976',
    'ccam_darwin_amd64.tar.gz': '22d242790df90c592c21f65e115e048ff402f3587c4c87ff5013398cac604410',
    'ccam_darwin_arm64.tar.gz': 'e716e7e3cc87df6d949d3ee0e51f2c40a185fa148eda002ff14451aa73579eb4',
    'ccam_windows_amd64.zip': '9290d10fcb172ca84aad2efbc7347bc0319ceb586f34c5fd0ee3281783526eaa',
}
SWITCH = {
    'linux': 'desktop.py desktop_support.py claude-switch.sh claude-bodyguard.sh stun-probe.py install.sh install-desktop.py',
    'windows': 'install.ps1 SwitcherUI.ps1 claude-bodyguard.ps1 claude-switch.ps1 README.md environment-patch/iana-windows-map.json environment-patch/UNICODE-LICENSE.txt',
}


def refresh(repo, downloads):
    def read(name):
        return subprocess.check_output(['git', '-C', repo, 'show', REV + ':' + name])

    for filename, digest in SHA.items():
        if hashlib.sha256((downloads / filename).read_bytes()).hexdigest() != digest:
            raise ValueError(filename)
    for system, names in SWITCH.items():
        files = {name: read(name) for name in ('LICENSE', 'ccam/LICENSE', 'ccam-board/server.py',
                 'ccam-board/static/index.html', 'ccam-board/static/board.html',
                 'claude-switcher/LICENSE', 'claude-switcher/assets/icon-2048.png')}
        for name in names.split():
            path = f'claude-switcher/{system}/{name}'
            files[path] = read(path)
        if system == 'windows':
            with zipfile.ZipFile(downloads / 'ccam_windows_amd64.zip') as archive:
                files['amd64/ccam.exe'] = archive.read('ccam.exe')
        else:
            files['ccam-board/CCAM-LICENSE'] = files.pop('ccam/LICENSE')
            for arch in ('amd64', 'arm64'):
                with tarfile.open(downloads / f'ccam_linux_{arch}.tar.gz') as archive:
                    files[arch + '/ccam'] = archive.extractfile('ccam').read()
        with zipfile.ZipFile(HERE / 'assets' / f'claude-local-{system}.zip', 'w') as out:
            for name, data in sorted(files.items()):
                out.writestr(zipfile.ZipInfo(name), data, compress_type=zipfile.ZIP_DEFLATED)
    # Build macOS archive (ccam darwin arm64/amd64 + cross-platform board + licenses).
    mac_files = {name: read(name) for name in ('LICENSE', 'ccam-board/server.py',
                 'ccam-board/static/index.html', 'ccam-board/static/board.html',
                 'claude-switcher/LICENSE', 'claude-switcher/assets/icon-2048.png')}
    mac_files['ccam-board/CCAM-LICENSE'] = read('ccam/LICENSE')
    for arch in ('amd64', 'arm64'):
        with tarfile.open(downloads / f'ccam_darwin_{arch}.tar.gz') as archive:
            mac_files[arch + '/ccam'] = archive.extractfile('ccam').read()
    with zipfile.ZipFile(HERE / 'assets' / 'claude-local-macos.zip', 'w') as out:
        for name, data in sorted(mac_files.items()):
            out.writestr(zipfile.ZipInfo(name), data, compress_type=zipfile.ZIP_DEFLATED)


def bundle_local(bundle, system):
    bundle.writestr(zipfile.ZipInfo('claude_local.py'), (HERE / 'claude_local.py').read_bytes())
    bundle.writestr(zipfile.ZipInfo('claude-local.zip'), (HERE / 'assets' / f'claude-local-{system}.zip').read_bytes())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('repo', type=Path)
    parser.add_argument('downloads', type=Path)
    args = parser.parse_args()
    refresh(args.repo, args.downloads)
