"""Install selected Linux clients in the current user's application directory."""
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import http.client
import os
from pathlib import Path
import platform
import stat
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import urlsplit
from urllib.request import urlopen

from configure import _directory, _lock
from fleet import guard


TERMINAL_LINK = Path('/usr/bin/x-terminal-emulator')
ZUTTY = Path('/usr/bin/zutty')
FONT_DIR = Path('/usr/share/fonts/X11/misc')


def terminal_override():
    """Ubuntu minimal can select Zutty but omit its default 9x18 font."""
    try:
        if (TERMINAL_LINK.resolve() == ZUTTY
                and not any(FONT_DIR.glob('9x18.pcf*'))
                and os.access('/usr/bin/xterm', os.X_OK)):
            return ['/usr/bin/xterm', '-fa', 'monospace', '-e']
    except (OSError, RuntimeError):
        pass
    return None


@dataclass(frozen=True)
class App:
    label: str
    url: str
    package: str | None = None
    command: str | None = None


OPENCODE_DESKTOP = Path('/opt/OpenCode/ai.opencode')
ANTIGRAVITY_DESKTOP = Path('/opt/antigravity-official/antigravity')
CLAUDE_DESKTOP_CANDIDATES = (
    Path('/usr/bin/claude-desktop'),
    Path('/usr/lib/claude-desktop/claude-desktop'),
    Path('/opt/Claude/claude-desktop'),
)
# Ubuntu desktop acceptance covers this exact x86_64 release. Update with fresh native evidence.
_ANTIGRAVITY_DESKTOP_VERSION = '2.41.1'
_ANTIGRAVITY_DESKTOP_FILES = {
    'antigravity': (228826440, '3ba9114b7fbaafaf548f72c5d1bc86b7dc81098a85361784359c2c1199625bfc'),
    'resources/app.asar': (7675748, 'e9b27e4583b0809d7a9b209b09553bb65b31beb0e8b9ebc1857ca0a85fe1f123'),
}

APPS = {
    'newmax': App('NewMax', 'https://www.newmax.cc/download'),
    'workbuddy': App('WorkBuddy', 'https://www.workbuddy.cn'),
    'chatgpt': App('Codex App（ChatGPT）',
                   'https://chatgpt.com/download' if sys.platform == 'darwin' else 'https://learn.chatgpt.com/docs/linux/linux-app'),
    'pi': App('Pi CLI', 'https://docs.pi.dev/latest/quickstart', '@earendil-works/pi-coding-agent@1.10.0',
        command='npm install -g --ignore-scripts @earendil-works/pi-coding-agent'),
    'pi-desktop': App('Pi Desktop', 'https://pi-desktop.com/#install'),
    'opencode': App('OpenCode CLI', 'https://opencode.ai/docs/', '@opencode/cli@2.5.0',
        command='npm install -g @opencode/cli'),
    'opencode-desktop': App('OpenCode Desktop', 'https://opencode.ai/product'),
    'dsh': App('DeepSeek Harness', 'https://github.com/deepseek-ai/deepseek-harness#run-from-npm', '@deepseek-ai/dsh@0.2.2-rc.5'),
    'codex': App('Codex CLI', 'https://github.com/openai/codex#quickstart', '@openai/codex@0.177.4',
        command='npm install -g @openai/codex'),
    'claude-gpt': App('Claude Code · GPT', 'https://code.claude.com/docs/en/setup',
        '@anthropic-ai/claude-code@2.1.357',
        command='npm install -g @anthropic-ai/claude-code'),
    'claude-desktop': App('Claude Desktop', 'https://claude.ai/download'),
    'gemini': App('Gemini CLI', 'https://geminicli.com/docs/get-started/installation/', '@google/gemini-cli@0.72.0',
        command='npm install -g @google/gemini-cli'),
    'agy': App('Antigravity CLI', 'https://antigravity.google/docs/getting-started/?tab=cli',
        command='curl -fsSL https://antigravity.google/cli/install.sh | bash'),
    'agy-desktop': App('Antigravity App',
                       'https://antigravity.google/download' if sys.platform == 'darwin' else 'https://antigravity.google/download/?os=linux'),
}


def _file_identity(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _sha256_digest(file):
    file_digest = getattr(hashlib, 'file_digest', None)
    if file_digest is not None:
        return file_digest(file, 'sha256').hexdigest()
    digest = hashlib.sha256()
    for chunk in iter(lambda: file.read(65536), b''):
        digest.update(chunk)
    return digest.hexdigest()


@lru_cache(maxsize=8)
def _antigravity_file_matches(path, identity, digest):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as file:
        if _file_identity(os.fstat(file.fileno())) != identity:
            return False
        actual = _sha256_digest(file)
        return actual == digest and _file_identity(os.fstat(file.fileno())) == identity


def claude_desktop(home: Path) -> Path | None:
    """Locate an installed Linux or macOS Claude Desktop binary without mutating anything."""
    if sys.platform == 'darwin':
        import macos_support
        return macos_support.detect_macos_apps(home).get('claude-desktop')
    candidates = (*CLAUDE_DESKTOP_CANDIDATES, Path(home) / '.local/bin/claude-desktop')
    for candidate in candidates:
        try:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate
        except OSError:
            continue
    return None


def antigravity_desktop(home: Path) -> Path | None:
    """Find the tested desktop installation without running a probe or reading its profile."""
    if sys.platform == 'darwin':
        import macos_support
        return macos_support.detect_macos_apps(home).get('agy-desktop')
    if platform.machine() != 'x86_64':
        return None
    local = home / '.local/opt' / f'antigravity-app-{_ANTIGRAVITY_DESKTOP_VERSION}' / 'antigravity'
    candidates = (local, local.with_name('Antigravity'), ANTIGRAVITY_DESKTOP,
                  ANTIGRAVITY_DESKTOP.with_name('Antigravity'))
    for executable in candidates:
        try:
            if not os.access(executable, os.X_OK):
                continue
            for name, (size, digest) in _ANTIGRAVITY_DESKTOP_FILES.items():
                path = executable if name == 'antigravity' else executable.parent / name
                info = path.lstat()
                if (not stat.S_ISREG(info.st_mode) or info.st_size != size
                        or not _antigravity_file_matches(path, _file_identity(info), digest)):
                    break
            else:
                return executable
        except OSError:
            continue
    return None

NODE_VERSION = '24.24.0'
# Published at https://nodejs.org/en/blog/release/v24.24.0/
NODE_HASHES = {
    'x86_64': ('x64', 'e18f625c59096773a08eabc889e41a9b44a265478ca3ad36441b66f8216dde17'),
    'aarch64': ('arm64', '1d72b6c0f94bed300f455af7a57c373b1b899cf6768c51176b336a200db5de31'),
}
DARWIN_NODE_HASHES = {
    'arm64': ('arm64', 'b44dda7ea8b483f634fc68905757ce3f75f20a52467d748a12dfc364eb605960'),
    'aarch64': ('arm64', 'b44dda7ea8b483f634fc68905757ce3f75f20a52467d748a12dfc364eb605960'),
    'x86_64': ('x64', '9f749d88dc6e897408052afabe47634f9543b3f79a1e019324cbc8adba4c4862'),
}
PI_DESKTOP_URL = ('https://github.com/FaqFirebase/pi-desktop/releases/download/v0.2.3-alpha/'
                  'Pi-Desktop-0.2.3-alpha-linux-x86_64.AppImage')
PI_DESKTOP_HASH = '75a67c270b6022fc0a991e555bb3b5fea54dee0e0d7edf3cdb1ece7549a1635d'


class InstallError(Exception):
    """An installation step that can be retried or completed at the vendor site."""


def install_root(home: Path) -> Path:
    return home / '.local/share/aurelis-client-tools'


def supported_machine(machine: str | None = None) -> bool:
    table = DARWIN_NODE_HASHES if sys.platform == 'darwin' else NODE_HASHES
    return (machine or platform.machine()) in table


CLI_BINARIES = {
    'claude-gpt': 'claude',
}


def can_install(name: str) -> bool:
    if sys.platform == 'darwin':
        if name == 'agy':
            import linux_agy
            return linux_agy.supported()
        return supported_machine() and APPS[name].package is not None
    if name == 'agy':
        import linux_agy
        return linux_agy.supported()
    if name == 'chatgpt':
        import linux_chatgpt
        return linux_chatgpt.supported()
    return supported_machine() and (APPS[name].package is not None
                                    or name == 'pi-desktop' and platform.machine() == 'x86_64')


def runtime_bin(home: Path) -> Path:
    return install_root(home) / ('node-' + NODE_VERSION) / 'bin'


def client_bins(home: Path) -> list[Path]:
    folder = install_root(home)
    return [folder / name / 'bin' for name in APPS]


def _download(url: str, destination: Path, *, sha256: str, limit: int, hosts: set[str]) -> None:
    digest = hashlib.sha256()
    size = 0
    deadline = monotonic() + 240
    with closing(urlopen(url, timeout=30)) as response, destination.open('wb') as out:
        final = urlsplit(response.geturl())
        if final.scheme != 'https' or final.netloc not in hosts:
            raise InstallError('下载地址异常。')
        while chunk := response.read(65536):
            if monotonic() > deadline:
                raise InstallError('下载超时，请检查网络后重试。')
            size += len(chunk)
            if size > limit:
                raise InstallError('下载大小异常。')
            digest.update(chunk)
            out.write(chunk)
    if digest.hexdigest() != sha256:
        raise InstallError('下载文件校验失败，请重试。')


def _fetch_node(folder: Path, machine: str) -> Path:
    if sys.platform == 'darwin':
        arch, expected = DARWIN_NODE_HASHES[machine]
        dist = f'node-v{NODE_VERSION}-darwin-{arch}'
    else:
        arch, expected = NODE_HASHES[machine]
        dist = f'node-v{NODE_VERSION}-linux-{arch}'
    with TemporaryDirectory(dir=folder) as work:
        directory = Path(work)
        archive = directory / 'node.tar.xz'
        _download(f'https://nodejs.org/dist/v{NODE_VERSION}/{dist}.tar.xz', archive,
                  sha256=expected, limit=50 * 1024 * 1024, hosts={'nodejs.org'})
        with tarfile.open(archive, 'r:xz') as supplied:
            supplied.extractall(directory, filter='data')
        target = folder / ('node-' + NODE_VERSION)
        (directory / dist).rename(target)
    return target / 'bin'


def _install_root(home: Path) -> Path:
    root = install_root(home)
    guard(root)
    _directory(root)
    if root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o022:
        raise InstallError('客户端安装目录的权限异常。')
    return root


def _install_env(home: Path, node_bin: Path) -> dict[str, str]:
    # Avoid forwarding AURELIS keys or other app credentials to npm.
    safe = {'HOME', 'LANG', 'LC_ALL', 'TMPDIR', 'SSL_CERT_FILE', 'SSL_CERT_DIR',
            'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'http_proxy', 'https_proxy', 'no_proxy'}
    env = {name: value for name, value in os.environ.items() if name in safe}
    env['HOME'] = str(home)
    env['PATH'] = str(node_bin) + os.pathsep + os.defpath
    return env


def can_download_installer(name: str) -> bool:
    """Return True when a verified official desktop installer or Homebrew cask is available."""
    import unix_downloads
    return unix_downloads.can_auto_download(name, platform_name=sys.platform, machine=platform.machine())


def unavailable_reason(name: str) -> str:
    """Return an honest Chinese reason when no official automatic installer exists on this OS."""
    import unix_downloads
    return unix_downloads.unavailable_reason(name, platform_name=sys.platform, machine=platform.machine())


def install_desktop_installer(home: Path, name: str, *, progress=None, runner=None) -> dict:
    """Download and open the official desktop installer (or install via Homebrew cask on macOS)."""
    import unix_downloads
    try:
        return unix_downloads.install_official_desktop(
            name, home, platform_name=sys.platform, machine=platform.machine(),
            progress=progress, runner=runner,
        )
    except unix_downloads.DownloadError as exc:
        raise InstallError(str(exc)) from exc


def install_cli(home: Path, name: str) -> str:
    """Install one named CLI from the fixed catalog. Never invoke a shell."""
    machine = platform.machine()
    app = APPS.get(name)
    if app is None or not app.package or not supported_machine(machine):
        raise InstallError('此客户端暂不支持自动安装。')
    binary_name = CLI_BINARIES.get(name, name)
    try:
        folder = _install_root(home)
        with _lock(folder):
            target = folder / name
            guard(target / 'bin' / binary_name)
            if target.exists() or target.is_symlink():
                current = target / 'bin' / binary_name
                if current.is_file() and os.access(current, os.X_OK):
                    return str(current)
                raise InstallError('已有一个不完整的客户端安装，请查看修复说明。')
            node_bin = runtime_bin(home)
            guard(node_bin)
            if not node_bin.is_dir():
                node_bin = _fetch_node(folder, machine)
            node = node_bin / 'node'
            npm = node_bin.parent / 'lib/node_modules/npm/bin/npm-cli.js'
            with TemporaryDirectory(dir=folder) as work:
                root = Path(work)
                private_home = root / 'home'
                private_home.mkdir()
                env = _install_env(private_home, node_bin)
                prefix = root / 'client'
                command = [str(node), str(npm), 'install', '--global', '--prefix', str(prefix),
                           '--cache', str(root / 'cache'), '--registry', 'https://registry.npmjs.org/',
                           '--userconfig', str(root / 'user.npmrc'),
                           '--globalconfig', str(root / 'global.npmrc'), '--strict-ssl=true',
                           # Leave time for a retry before the overall installation deadline.
                           '--fetch-retries', '1', '--fetch-timeout', '30000', '--maxsockets', '6',
                           '--engine-strict', '--ignore-scripts', '--no-audit', '--no-fund', app.package]
                # The Harness preview ships many plugins as separate npm packages.
                timeout = 600 if name == 'dsh' else 300
                subprocess.run(command, check=True, capture_output=True, cwd=root, env=env, timeout=timeout)
                cli = prefix / 'bin' / binary_name
                if name == 'opencode':
                    # The package postinstall normally copies the native binary.
                    if sys.platform == 'darwin':
                        arch = 'arm64' if machine in ('arm64', 'aarch64') else 'x64-baseline'
                        plat_slug = 'darwin'
                    else:
                        arch = 'x64-baseline' if machine == 'x86_64' else 'arm64'
                        plat_slug = 'linux'
                    native = f'../lib/node_modules/@opencode/cli/node_modules/@opencode/cli-{plat_slug}-{arch}/bin/opencode'
                    if not (cli.parent / native).is_file():
                        native = f'../lib/node_modules/@opencode/cli-{plat_slug}-{arch}/bin/opencode'
                    cli.unlink(missing_ok=True)
                    cli.symlink_to(native)
                if not cli.is_file() or not os.access(cli, os.X_OK):
                    raise InstallError('安装结束后未找到客户端，请重试。')
                subprocess.run([str(cli), '--version'], check=True, capture_output=True,
                               cwd=root, env=env, timeout=30)
                prefix.rename(target)
            return str(target / 'bin' / binary_name)
    except subprocess.TimeoutExpired as exc:
        raise InstallError('安装超时，请检查网络后重试。已装好的应用会保留。') from exc
    except (OSError, http.client.HTTPException, subprocess.SubprocessError, tarfile.TarError) as exc:
        raise InstallError('客户端安装失败，请检查网络后重试。') from exc


def install_client(home: Path, name: str) -> str:
    if name == 'agy':
        import linux_agy
        return linux_agy.install(home)
    if name == 'chatgpt':
        import linux_chatgpt
        return linux_chatgpt.install(home)
    if name != 'pi-desktop':
        return install_cli(home, name)
    if not can_install(name):
        raise InstallError('Pi Desktop 仅支持 x86_64。')
    try:
        folder = _install_root(home)
        with _lock(folder):
            target = folder / name
            current = target / 'bin' / name
            guard(current)
            if current.is_file() and os.access(current, os.X_OK):
                return str(current)
            with TemporaryDirectory(dir=folder) as tmp:
                prefix = Path(tmp) / 'desktop'
                image = prefix / 'bin' / name
                image.parent.mkdir(parents=True)
                _download(PI_DESKTOP_URL, image, sha256=PI_DESKTOP_HASH, limit=170 * 1024 * 1024,
                          hosts={'github.com', 'release-assets.githubusercontent.com'})
                image.chmod(0o700)
                if target.exists():
                    guard(current)
                    _directory(current.parent)
                    if current.exists():
                        raise InstallError('已有一个不完整的 Pi Desktop 安装。')
                    image.replace(current)
                else:
                    prefix.rename(target)
            return str(current)
    except (OSError, http.client.HTTPException) as exc:
        raise InstallError('Pi Desktop 下载失败，请检查网络后重试。') from exc
