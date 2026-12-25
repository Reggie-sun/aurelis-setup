"""Install the verified official Antigravity CLI in the user's AURELIS tools."""
import http.client
import os
from pathlib import Path
import platform
import shutil
import stat
import subprocess
import tarfile
from tempfile import TemporaryDirectory

from configure import ConfigError, _info, _lock
from fleet import guard
from linux_apps import InstallError, _download, _install_env, _install_root


# The Linux manifests queried by https://antigravity.google/cli/install.sh
# publish archived URLs and SHA-512 checksums. These SHA-256 values pin the
# same archive bytes after verifying both against their manifest SHA-512.
RELEASE = '1.5.31-6688508300099584'
RELEASE_HOST = 'storage.googleapis.com'
ARCHIVES = {
    'x86_64': ('linux-x64/cli_linux_x64.tar.gz', 125675469,
               '5aa8b7ef5fe9c5d008bfceeb9db6ad9519f5a4be4b32d15711e5991e9138d076'),
    'aarch64': ('linux-arm/cli_linux_arm64.tar.gz', 115205542,
                '821aa8ed33fc494b53f178b1a77b6fb9e9bbb4fd3f9e41ea32fb6ded19be4d08'),
}
# Verified against https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/darwin_{arm64,amd64}.json SHA-512.
DARWIN_RELEASE = '1.6.4-4620199824064512'
DARWIN_ARCHIVES = {
    'arm64': ('darwin-arm/cli_mac_arm64.tar.gz', 113847356,
              '3efb2d78bd8f0d22fa8114b04c915b242511fe7c857ebba16ab70a7126fa5ad8'),
    'aarch64': ('darwin-arm/cli_mac_arm64.tar.gz', 113847356,
                '3efb2d78bd8f0d22fa8114b04c915b242511fe7c857ebba16ab70a7126fa5ad8'),
    'x86_64': ('darwin-x64/cli_mac_x64.tar.gz', 122288085,
               '9429e0cc40d6c7cca1318101afb1896cfd5ac841b27ae7100b5293fa034ef5d7'),
}


def supported() -> bool:
    system = platform.system()
    if system == 'Darwin':
        return platform.machine() in DARWIN_ARCHIVES
    if system != 'Linux' or platform.machine() not in ARCHIVES:
        return False
    try:
        # Both pinned binaries require GLIBC_2.26 according to readelf.
        name, version = (os.confstr('CS_GNU_LIBC_VERSION') or '').split()
        return name == 'glibc' and tuple(map(int, version.split('.'))) >= (2, 26)
    except (OSError, ValueError):
        return False


def _extract_binary(archive: Path, binary: Path) -> None:
    with tarfile.open(archive, 'r|gz') as supplied:
        member = supplied.next()
        if (member is None or member.name != 'antigravity' or not member.isfile()
                or not 0 < member.size <= 350 * 1024 * 1024):
            raise InstallError('Antigravity CLI 安装包结构不匹配。')
        with supplied.extractfile(member) as source, binary.open('xb') as output:
            shutil.copyfileobj(source, output)
    binary.chmod(0o700)


def install(home: Path) -> str:
    if not supported():
        raise InstallError('此系统无法自动安装 Antigravity CLI，可使用 Google 官方命令。')
    is_darwin = platform.system() == 'Darwin'
    release, table = (DARWIN_RELEASE, DARWIN_ARCHIVES) if is_darwin else (RELEASE, ARCHIVES)
    path, limit, expected = table[platform.machine()]
    url = f'https://{RELEASE_HOST}/antigravity-public/antigravity-cli/{release}/{path}'
    try:
        folder = _install_root(home)
        with _lock(folder):
            target = folder / 'agy'
            current = target / 'bin/agy'
            guard(current)
            if target.exists():
                if _info(current, stat.S_ISREG) and os.access(current, os.X_OK):
                    return str(current)
                raise InstallError('Antigravity CLI 已有不完整的安装，请查看修复文档。')
            with TemporaryDirectory(dir=folder) as work:
                directory = Path(work)
                archive = directory / 'agy.tar.gz'
                _download(url, archive, sha256=expected, limit=limit, hosts={RELEASE_HOST})
                staged = directory / 'client'
                binary = staged / 'bin/agy'
                binary.parent.mkdir(parents=True)
                private_home = directory / 'home'
                private_home.mkdir(mode=0o700)
                _extract_binary(archive, binary)
                if is_darwin:
                    subprocess.run(['/usr/bin/xattr', '-d', 'com.apple.quarantine', str(binary)],
                                   capture_output=True, check=False, timeout=5)
                subprocess.run([str(binary), '--version'], check=True, capture_output=True,
                               cwd=directory, env=_install_env(private_home, binary.parent), timeout=30)
                staged.rename(target)
        return str(current)
    except (ConfigError, OSError, http.client.HTTPException, subprocess.SubprocessError,
            tarfile.TarError) as exc:
        raise InstallError('Antigravity CLI 安装失败。可重试或使用 Google 官方命令。') from exc
