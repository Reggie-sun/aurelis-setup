"""Refresh the offline payloads from reviewed Git trees and verified ccam releases."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tarfile
import zipfile

HERE = Path(__file__).resolve().parent
CCAM_VERSION = '0.28.2'
CCAM_REPO = 'jhyunwoo/ccam'
BOARD_REV = 'c2b77f1075ca948cea1f39adc58365260fb8aa9c'
SWITCHER_REPO = 'YOURSJEYO/claude-switcher'
SWITCHER_VERSION = '1.10.0'
SWITCHER_REV = 'ad0d2da19d1d48043c1c9c0f4f4a27a946d342bd'
SWITCHER_DISPLAY = f'{SWITCHER_VERSION}+{SWITCHER_REV[:7]}'
# Keep legacy alias for external scripts/tests that import REV.
REV = BOARD_REV

# https://github.com/jhyunwoo/ccam/releases/download/v0.28.2/checksums.txt
SHA = {
    'ccam_linux_amd64.tar.gz': 'a3ea7b36672456f21ad820a1c574a3eefc555e32ca67a3162a0f67337598608f',
    'ccam_linux_arm64.tar.gz': '0331d49bab4f9a34e1b9196fd58f29b79db38ebf8efe5117318936571e05ac51',
    'ccam_darwin_amd64.tar.gz': '8d11e254d24792ad294f9cebd033d32bd1d7358bcf3f04a3e6e5f7e6010fc1d9',
    'ccam_darwin_arm64.tar.gz': '4cd730026440579927b13514ab9d5e1609fccc2172f83df1e9d7f79191cb0168',
    'ccam_windows_amd64.zip': '5c742b5672e4a703ea3f58669d7314489dea43153643e48da2a9a316ff3129d1',
    'ccam_windows_arm64.zip': '31dc39ce23c2df86228b5f78343d3cb5b853f3c749e6cdd97deb7425f5c31ead',
}

SWITCHER_COMMON = ('LICENSE', 'README.md', 'SECURITY.md')
SWITCHER_FILES = {
    'linux': (
        'linux/monitor.py', 'linux/monitor.css', 'linux/claude-switcher-shield-symbolic.svg',
        'linux/update_check.py', 'linux/install-monitor.sh', 'linux/install.sh',
        'linux/claude-switch.sh', 'linux/desktop-entry.py', 'linux/README.md',
        'linux/stun-probe.py', 'linux/claude-bodyguard.sh',
    ),
    'windows': (
        'windows/SwitcherUI.ps1', 'windows/claude-switch.ps1', 'windows/claude-bodyguard.ps1',
        'windows/install.ps1', 'windows/README.md',
    ),
    'macos': (
        'SHA256SUMS', 'assets/icon-2048.png', 'app/main.swift',
        'core/claude-switch.sh', 'core/stun-probe.py',
        'daemons/claude-bodyguard.sh', 'daemons/tz-watchdog.sh',
        'daemons/local.claude-bodyguard.plist', 'daemons/local.tz-watchdog.plist',
        'daemons/local.claude-update.plist',
        'installer/安装.command', 'installer/卸载.command', 'installer/install-app.sh',
    ),
}


def _git_show(repo, rev, name):
    return subprocess.check_output(['git', '-C', str(repo), 'show', f'{rev}:{name}'])


def _manifest_bytes(system):
    doc = {
        'schema': 1,
        'system': system,
        'ccam': {
            'version': CCAM_VERSION,
            'repo': CCAM_REPO,
            'license': 'MIT',
        },
        'claude_switcher': {
            'version': SWITCHER_VERSION,
            'display_version': SWITCHER_DISPLAY,
            'commit': SWITCHER_REV,
            'repo': SWITCHER_REPO,
            'license': 'AGPL-3.0-only',
        },
        'ccam_board': {
            'rev': BOARD_REV,
        },
    }
    return (json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + '\n').encode('utf-8')


def _verify_switcher_checksums(switcher_repo):
    raw = _git_show(switcher_repo, SWITCHER_REV, 'SHA256SUMS').decode('utf-8')
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        expected, _, relpath = line.partition('  ')
        if not expected or not relpath:
            continue
        actual = hashlib.sha256(_git_show(switcher_repo, SWITCHER_REV, relpath)).hexdigest()
        if actual != expected.lower():
            raise ValueError(f'claude-switcher SHA256SUMS mismatch: {relpath}')


def refresh(board_repo, downloads, switcher_repo):
    for filename, digest in SHA.items():
        if hashlib.sha256((downloads / filename).read_bytes()).hexdigest() != digest:
            raise ValueError(filename)
    _verify_switcher_checksums(switcher_repo)

    for system in ('linux', 'windows', 'macos'):
        files = {
            'LICENSE': _git_show(board_repo, BOARD_REV, 'LICENSE'),
            'ccam-board/server.py': _git_show(board_repo, BOARD_REV, 'ccam-board/server.py'),
            'ccam-board/static/index.html': _git_show(board_repo, BOARD_REV, 'ccam-board/static/index.html'),
            'ccam-board/static/board.html': _git_show(board_repo, BOARD_REV, 'ccam-board/static/board.html'),
            'manifest.json': _manifest_bytes(system),
        }
        ccam_license = _git_show(board_repo, BOARD_REV, 'ccam/LICENSE')
        if system == 'windows':
            files['ccam/LICENSE'] = ccam_license
        else:
            files['ccam-board/CCAM-LICENSE'] = ccam_license

        for name in SWITCHER_COMMON:
            files[f'claude-switcher/{name}'] = _git_show(switcher_repo, SWITCHER_REV, name)
        for name in SWITCHER_FILES[system]:
            files[f'claude-switcher/{name}'] = _git_show(switcher_repo, SWITCHER_REV, name)
        if system == 'linux':
            # Upstream Linux release packages core/claude-switch.sh beside linux/ as clash-support.sh.
            files['claude-switcher/linux/clash-support.sh'] = _git_show(
                switcher_repo, SWITCHER_REV, 'core/claude-switch.sh'
            )
        elif system == 'windows':
            files['claude-switcher/VERSION'] = (SWITCHER_VERSION + '\n').encode('ascii')

        if system == 'windows':
            for arch in ('amd64', 'arm64'):
                with zipfile.ZipFile(downloads / f'ccam_windows_{arch}.zip') as archive:
                    files[f'{arch}/ccam.exe'] = archive.read('ccam.exe')
        elif system == 'linux':
            for arch in ('amd64', 'arm64'):
                with tarfile.open(downloads / f'ccam_linux_{arch}.tar.gz') as archive:
                    files[f'{arch}/ccam'] = archive.extractfile('ccam').read()
        else:
            for arch in ('amd64', 'arm64'):
                with tarfile.open(downloads / f'ccam_darwin_{arch}.tar.gz') as archive:
                    files[f'{arch}/ccam'] = archive.extractfile('ccam').read()

        with zipfile.ZipFile(HERE / 'assets' / f'claude-local-{system}.zip', 'w') as out:
            for name, data in sorted(files.items()):
                out.writestr(zipfile.ZipInfo(name), data, compress_type=zipfile.ZIP_DEFLATED)


def bundle_local(bundle, system):
    bundle.writestr(zipfile.ZipInfo('claude_local.py'), (HERE / 'claude_local.py').read_bytes())
    bundle.writestr(zipfile.ZipInfo('claude-local.zip'), (HERE / 'assets' / f'claude-local-{system}.zip').read_bytes())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('board_repo', type=Path, help='Local clone of ccam-agent-setup-bundle (for ccam-board)')
    parser.add_argument('downloads', type=Path, help='Directory containing verified ccam v0.28.2 release archives')
    parser.add_argument('switcher_repo', type=Path, help='Local clone of YOURSJEYO/claude-switcher')
    args = parser.parse_args()
    refresh(args.board_repo, args.downloads, args.switcher_repo)
