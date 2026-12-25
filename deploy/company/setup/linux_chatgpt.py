"""Fetch the official ChatGPT Linux preview and request system installation."""
import hashlib
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from linux_apps import InstallError


DOCS = 'https://learn.chatgpt.com/docs/linux/linux-app'
REPO = 'https://persistent.oaistatic.com/codex-app-prod/linux/deb'
VERSION = '26.1212.32238'
# These size and SHA-256 pairs come from the package indexes covered by the
# Codex Linux Repository's signed InRelease dated 2026-12-15. Pin the versioned
# repository URL too. Refresh both pins together if OpenAI retires the version.
PACKAGES = {
    'amd64': (534571770, '890df54dcb3858906bd39d70e15df2af31b75ec0f0d913cedc350cb4f4f8d3eb'),
    'arm64': (518101582, '9c2ed2547cebfc408b5e4e1ecf57e6334117111a26ad8db62564148b0c8c86f2'),
}
TOOLS = ('/usr/bin/curl', '/usr/bin/dpkg', '/usr/bin/dpkg-deb', '/usr/bin/pkexec', '/usr/bin/apt-get')
BINARY = Path('/usr/bin/chatgpt')


def _architecture() -> str | None:
    try:
        arch = subprocess.check_output(
            ['/usr/bin/dpkg', '--print-architecture'], text=True, timeout=5,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return arch if arch in PACKAGES else None


def install_blocker() -> str:
    """Return the first reason the official Debian package cannot be installed here."""
    if sys.platform == 'darwin':
        return 'macOS 请从 OpenAI 官网下载并安装 ChatGPT（Codex）桌面应用到「应用程序」后，点「重新检测」。'
    if os.geteuid() == 0:
        return '请使用普通用户打开助手，安装时再确认管理员权限。'
    try:
        distro = platform.freedesktop_os_release()
    except OSError:
        return '无法识别系统版本，请按官方说明安装。'
    if (distro.get('ID'), distro.get('VERSION_ID')) not in {
        ('ubuntu', '24.04'), ('ubuntu', '26.04'), ('debian', '13'),
    }:
        return '目前仅支持在 Ubuntu 24.04、26.04 或 Debian 13 自动安装。请核对系统版本。'
    missing = [Path(tool).name for tool in TOOLS if not shutil.which(tool)]
    if missing:
        return '缺少 ' + '、'.join(missing) + '。补齐后重新检测，或按官方说明手动安装。'
    if _architecture() is None:
        return '无法确认系统架构为 amd64 或 arm64，请按官方说明安装。'
    return ''


def supported() -> bool:
    return not install_blocker()


def _sha256_digest(file) -> str:
    file_digest = getattr(hashlib, 'file_digest', None)
    if file_digest is not None:
        return file_digest(file, 'sha256').hexdigest()
    digest = hashlib.sha256()
    for chunk in iter(lambda: file.read(65536), b''):
        digest.update(chunk)
    return digest.hexdigest()


def _download(path: Path, architecture: str) -> None:
    size, expected = PACKAGES[architecture]
    url = f'{REPO}/pool/main/c/chatgpt/chatgpt_{VERSION}_{architecture}.deb'
    subprocess.run([
        '/usr/bin/curl', '--disable', '--proto', '=https', '--tlsv1.2', '--fail',
        '--silent', '--show-error', '--connect-timeout', '20', '--max-time', '600',
        '--max-filesize', str(size), '--output', str(path), url,
    ], check=True, timeout=605, capture_output=True)
    if path.stat().st_size != size:
        raise InstallError('ChatGPT 官方安装包大小不符，请重试。')
    with path.open('rb') as source:
        digest = _sha256_digest(source)
    if digest != expected:
        raise InstallError('ChatGPT 官方安装包校验失败，请重试。')
    result = subprocess.check_output(
        ['/usr/bin/dpkg-deb', '--field', str(path), 'Package', 'Architecture', 'Version'],
        text=True, timeout=15,
    )
    fields = dict(line.split(': ', 1) for line in result.splitlines() if ': ' in line)
    if fields != {'Package': 'chatgpt', 'Architecture': architecture, 'Version': VERSION}:
        raise InstallError('ChatGPT 官方安装包与当前系统不匹配。')


def authorization_environment() -> dict[str, str]:
    # Do not forward API keys, user package-manager configuration, or Python
    # settings to the privileged command. Polkit handles authorization itself.
    safe_env = {'DISPLAY', 'XAUTHORITY', 'XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS',
                'LANG', 'LC_ALL', 'TERM'}
    auth_env = {key: value for key, value in os.environ.items() if key in safe_env}
    auth_env['PATH'] = os.defpath
    return auth_env


def install(home: Path) -> str:
    """Install for the supported system after the user approves administrator access."""
    if BINARY.is_file() and os.access(BINARY, os.X_OK):
        return str(BINARY)
    if not supported() or (architecture := _architecture()) is None:
        raise InstallError('当前环境无法从助手安装 ChatGPT 桌面版。')
    auth_env = authorization_environment()
    try:
        with TemporaryDirectory(prefix='aurelis-chatgpt-', dir='/tmp') as temporary:
            directory = Path(temporary)
            package = directory / f'chatgpt_{architecture}.deb'
            _download(package, architecture)
            # apt's sandbox user needs to read the validated public artifact.
            package.chmod(0o644)
            directory.chmod(0o755)
            if BINARY.is_file() and os.access(BINARY, os.X_OK):
                return str(BINARY)
            subprocess.run([
                '/usr/bin/pkexec', '/usr/bin/apt-get', '--assume-yes', '--no-remove',
                '-o', 'DPkg::Lock::Timeout=30', 'install', str(package),
            ], check=True, cwd=home, env=auth_env)
    except subprocess.CalledProcessError as exc:
        if exc.cmd[0] == '/usr/bin/pkexec':
            if exc.returncode in (126, 127):
                raise InstallError('管理员授权未完成。请确认后重试。') from exc
            raise InstallError('系统安装 ChatGPT 失败。请查看软件包管理器提示后重试。') from exc
        raise InstallError('ChatGPT 安装包下载或检查失败。请检查网络后重试。') from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise InstallError('ChatGPT 桌面版安装失败。请检查网络和系统安装权限后重试。') from exc
    if not BINARY.is_file() or not os.access(BINARY, os.X_OK):
        raise InstallError('系统安装结束后未找到 ChatGPT，请重新检测。')
    return str(BINARY)
