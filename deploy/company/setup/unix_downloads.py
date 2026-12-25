"""Safe official installer downloader and launcher for Linux and macOS (pure stdlib)."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import hashlib
import http.client
import json
import os
from pathlib import Path
import platform
import re
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, build_opener

DEFAULT_MAX_BYTES = 450 * 1024 * 1024
_CASK_RE = re.compile(r'^[a-z0-9][a-z0-9@._-]{0,63}$')
_CONTROL_RE = re.compile(r'[\x00-\x1f\x7f]')
_GITHUB_API_HOSTS = frozenset({'api.github.com'})
_GITHUB_DL_HOSTS = frozenset({
    'github.com',
    'release-assets.githubusercontent.com',
    'objects.githubusercontent.com',
})

# Verified official Homebrew casks (formulae.brew.sh).
MACOS_CASKS: dict[str, str] = {
    'chatgpt': 'chatgpt',
    'claude-desktop': 'claude',
    'opencode-desktop': 'opencode-desktop',
    'agy-desktop': 'antigravity',
}


@dataclass(frozen=True)
class InstallerSpec:
    app_id: str
    platform: str
    kind: str  # 'dmg', 'pkg', 'deb', 'appimage', 'tar.gz', 'tar.xz', 'zip', 'cask'
    allowed_hosts: frozenset[str] = frozenset()
    url: str | None = None
    expected_sha256: str | None = None
    max_bytes: int = DEFAULT_MAX_BYTES
    filename: str | None = None
    cask: str | None = None
    github_repo: str | None = None
    asset_patterns: dict[str, str] | None = None
    size_mb: int | None = None
    official_page: str | None = None


# Only verified official endpoints and Homebrew casks are listed here.
# Redirect-to-latest official URLs intentionally leave expected_sha256=None and
# rely on strict HTTPS, final-redirect host allowlists, and content/magic checks.
OFFICIAL_INSTALLER_SPECS: dict[tuple[str, str], InstallerSpec] = {
    ('darwin', 'chatgpt'): InstallerSpec(
        app_id='chatgpt',
        platform='darwin',
        kind='dmg',
        url='https://persistent.oaistatic.com/sidekick/public/ChatGPT_Desktop_public_latest.dmg',
        allowed_hosts=frozenset({'persistent.oaistatic.com'}),
        max_bytes=600 * 1024 * 1024,
        filename='ChatGPT_Desktop_public_latest.dmg',
        cask='chatgpt',
        official_page='https://chatgpt.com/download',
    ),
    ('darwin', 'claude-desktop'): InstallerSpec(
        app_id='claude-desktop',
        platform='darwin',
        kind='dmg',
        url='https://claude.ai/api/desktop/darwin/universal/dmg/latest/redirect',
        allowed_hosts=frozenset({'claude.ai', 'downloads.claude.ai', 'storage.googleapis.com'}),
        max_bytes=600 * 1024 * 1024,
        filename='Claude-latest-universal.dmg',
        cask='claude',
        official_page='https://claude.ai/download',
    ),
    ('darwin', 'opencode-desktop'): InstallerSpec(
        app_id='opencode-desktop',
        platform='darwin',
        kind='dmg',
        allowed_hosts=_GITHUB_DL_HOSTS,
        max_bytes=450 * 1024 * 1024,
        cask='opencode-desktop',
        github_repo='anomalyco/opencode',
        asset_patterns={
            'arm64': r'^opencode-desktop-(?:mac-arm64|darwin-aarch64)\.dmg$',
            'x86_64': r'^opencode-desktop-(?:mac-x64|darwin-x64)\.dmg$',
        },
        official_page='https://opencode.ai/download',
    ),
    ('darwin', 'agy-desktop'): InstallerSpec(
        app_id='agy-desktop',
        platform='darwin',
        kind='cask',
        cask='antigravity',
        official_page='https://antigravity.google/download',
    ),
    ('darwin', 'pi-desktop'): InstallerSpec(
        app_id='pi-desktop',
        platform='darwin',
        kind='dmg',
        allowed_hosts=_GITHUB_DL_HOSTS,
        max_bytes=450 * 1024 * 1024,
        github_repo='FaqFirebase/pi-desktop',
        asset_patterns={
            'arm64': r'^Pi[-_ ]Desktop-.*-(?:arm64|aarch64)\.dmg$',
            'x86_64': r'^Pi[-_ ]Desktop-.*-(?:x64|x86_64|amd64)\.dmg$',
        },
        official_page='https://pi-desktop.com/#install',
    ),
    ('linux', 'opencode-desktop'): InstallerSpec(
        app_id='opencode-desktop',
        platform='linux',
        kind='deb',
        allowed_hosts=_GITHUB_DL_HOSTS,
        max_bytes=450 * 1024 * 1024,
        github_repo='anomalyco/opencode',
        asset_patterns={
            'x86_64': r'^opencode-desktop-linux-(?:amd64|x64)\.deb$',
            'aarch64': r'^opencode-desktop-linux-arm64\.deb$',
        },
        official_page='https://opencode.ai/download',
    ),
}


class DownloadError(Exception):
    """Raised when downloading or launching an official installer fails safely."""


def _normalize_platform(platform_name: str | None = None) -> str:
    value = (platform_name or sys.platform).lower()
    if value == 'darwin' or value.startswith('macos'):
        return 'darwin'
    if value.startswith('linux'):
        return 'linux'
    return value


def _normalize_arch(machine: str | None = None) -> str:
    raw = (machine or platform.machine()).lower()
    if raw in ('arm64', 'aarch64'):
        return 'arm64'
    if raw in ('x86_64', 'amd64', 'x64'):
        return 'x86_64'
    return raw


def _normalize_hosts(allowed_hosts) -> frozenset[str]:
    hosts = frozenset(h.strip().lower().rstrip('.') for h in (allowed_hosts or ()) if isinstance(h, str) and h.strip())
    if not hosts:
        raise DownloadError('未配置允许的官方下载域名。')
    return hosts


def _validate_https_url(url: str, allowed_hosts: frozenset[str]) -> str:
    if not isinstance(url, str) or not url or _CONTROL_RE.search(url):
        raise DownloadError('下载地址格式异常。')
    parsed = urlsplit(url)
    if parsed.scheme.lower() != 'https':
        raise DownloadError('仅允许通过 HTTPS 下载官方安装包。')
    if parsed.username or parsed.password:
        raise DownloadError('下载地址不允许包含凭据。')
    host = (parsed.hostname or '').lower().rstrip('.')
    if not host or host not in allowed_hosts:
        raise DownloadError(f'下载地址域名不在官方白名单内：{host or "未知"}')
    return url


def sanitize_filename(name: str) -> str:
    """Validate a single safe basename with no traversal, separators, or control chars."""
    if not isinstance(name, str) or not name:
        raise DownloadError('安装包文件名异常。')
    if _CONTROL_RE.search(name):
        raise DownloadError('安装包文件名包含非法控制字符。')
    if '/' in name or '\\' in name or name in ('.', '..') or '..' in name:
        raise DownloadError('安装包文件名包含非法路径成分。')
    cleaned = name.strip()
    if not cleaned or cleaned != name or cleaned.startswith('.') or len(cleaned) > 180:
        raise DownloadError('安装包文件名格式异常。')
    return cleaned


def _filename_from_url(url: str) -> str:
    path = urlsplit(url).path
    base = path.rsplit('/', 1)[-1]
    return sanitize_filename(base)


class _StrictHTTPSRedirectHandler(HTTPRedirectHandler):
    """Enforce HTTPS and allowed_hosts on every redirect hop before connecting."""

    def __init__(self, allowed_hosts: frozenset[str]):
        super().__init__()
        self._allowed_hosts = allowed_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        absolute = urljoin(req.full_url, newurl)
        _validate_https_url(absolute, self._allowed_hosts)
        return super().redirect_request(req, fp, code, msg, headers, absolute)


def _infer_kind(filename: str) -> str | None:
    lower = filename.lower()
    for suffix, kind in (
        ('.tar.gz', 'tar.gz'),
        ('.tgz', 'tar.gz'),
        ('.tar.xz', 'tar.xz'),
        ('.appimage', 'appimage'),
        ('.dmg', 'dmg'),
        ('.pkg', 'pkg'),
        ('.deb', 'deb'),
        ('.zip', 'zip'),
    ):
        if lower.endswith(suffix):
            return kind
    return None


def _verify_payload(path: Path, size: int, *, kind: str | None, content_type: str | None) -> None:
    """Reject HTML error pages and verify magic bytes for known installer formats."""
    ct = (content_type or '').split(';', 1)[0].strip().lower()
    if ct in ('text/html', 'application/xhtml+xml'):
        raise DownloadError('服务器返回了网页而非安装包，请重试或从官方入口下载。')
    with path.open('rb') as fh:
        head = fh.read(512)
        stripped = head.lstrip().lower()
        if stripped.startswith((b'<!doctype html', b'<html', b'<head', b'<?xml')):
            raise DownloadError('下载内容看起来是网页而非安装包，已自动取消。')
        if not kind:
            return
        if kind == 'deb':
            if not head.startswith(b'!<arch>\n'):
                raise DownloadError('下载的 .deb 安装包格式校验失败。')
        elif kind == 'appimage':
            if not head.startswith(b'\x7fELF'):
                raise DownloadError('下载的 AppImage 文件格式校验失败。')
        elif kind == 'tar.gz':
            if not head.startswith(b'\x1f\x8b'):
                raise DownloadError('下载的 .tar.gz 压缩包格式校验失败。')
        elif kind == 'tar.xz':
            if not head.startswith(b'\xfd7zXZ\x00'):
                raise DownloadError('下载的 .tar.xz 压缩包格式校验失败。')
        elif kind == 'zip':
            if not head.startswith((b'PK\x03\x04', b'PK\x05\x06')):
                raise DownloadError('下载的 ZIP 安装包格式校验失败。')
        elif kind == 'pkg':
            if not head.startswith(b'xar!'):
                raise DownloadError('下载的 .pkg 安装包格式校验失败。')
        elif kind == 'dmg':
            trailer = b''
            if size >= 512:
                fh.seek(size - 512)
                trailer = fh.read(512)
            recognized_header = head.startswith((b'xar!', b'BZ', b'\x1f\x8b', b'PK\x03\x04', b'ER'))
            recognized_ct = ct in (
                'application/x-apple-diskimage',
                'application/octet-stream',
                'binary/octet-stream',
                'application/x-bzip2',
                'application/x-gzip',
                'application/gzip',
            )
            if not trailer.startswith(b'koly') and not recognized_header and not recognized_ct:
                raise DownloadError('下载的 .dmg 镜像格式校验失败。')


def _build_https_opener(allowed_hosts: frozenset[str], *, ssl_context: ssl.SSLContext | None = None):
    handlers = [_StrictHTTPSRedirectHandler(allowed_hosts)]
    if ssl_context is not None:
        handlers.append(HTTPSHandler(context=ssl_context))
    else:
        handlers.append(HTTPSHandler())
    return build_opener(*handlers)


def download_official_installer(
    url: str,
    dest_dir: Path | str,
    *,
    allowed_hosts,
    expected_sha256: str | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    filename: str | None = None,
    progress=None,
    timeout: int = 30,
    deadline_seconds: int = 300,
    kind: str | None = None,
    ssl_context: ssl.SSLContext | None = None,
) -> Path:
    """Safely download an official installer over HTTPS atomically into dest_dir."""
    if max_bytes <= 0:
        raise DownloadError('下载大小上限配置异常。')
    hosts = _normalize_hosts(allowed_hosts)
    _validate_https_url(url, hosts)
    if filename is not None:
        safe_name = sanitize_filename(filename)
    else:
        safe_name = _filename_from_url(url)
    expected_hex = expected_sha256.strip().lower() if expected_sha256 else None
    if expected_hex is not None and not re.fullmatch(r'[0-9a-f]{64}', expected_hex):
        raise DownloadError('SHA-256 校验值格式异常。')

    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest.resolve()
    target = (dest_resolved / safe_name).resolve()
    if target.parent != dest_resolved:
        raise DownloadError('目标文件路径超出下载目录。')

    opener = _build_https_opener(hosts, ssl_context=ssl_context)
    fd, part_name = tempfile.mkstemp(prefix='.aurelis-dl-', suffix='.part', dir=str(dest_resolved))
    part = Path(part_name)
    deadline = time.monotonic() + deadline_seconds
    digest = hashlib.sha256()
    size = 0
    content_type = None
    replaced = False
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'wb') as out:
            fd = -1
            with closing(opener.open(url, timeout=timeout)) as response:
                final_url = response.geturl()
                _validate_https_url(final_url, hosts)
                headers = getattr(response, 'headers', None)
                total = None
                if headers is not None:
                    content_type = headers.get('Content-Type')
                    raw_len = headers.get('Content-Length')
                    if raw_len and str(raw_len).isdigit():
                        total = int(raw_len)
                        if total > max_bytes:
                            raise DownloadError('安装包大小超出安全限制。')
                while True:
                    if time.monotonic() > deadline:
                        raise DownloadError('下载超时，请检查网络后重试。')
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > max_bytes:
                        raise DownloadError('下载内容大小超出安全限制。')
                    digest.update(chunk)
                    out.write(chunk)
                    if progress is not None:
                        progress(size, total)
            out.flush()
            os.fsync(out.fileno())
        if size == 0:
            raise DownloadError('下载内容为空，请重试。')
        if expected_hex is not None:
            if digest.hexdigest() != expected_hex:
                raise DownloadError('安装包 SHA-256 校验失败，已自动清理。')
        else:
            _verify_payload(part, size, kind=kind or _infer_kind(safe_name), content_type=content_type)
        os.replace(part, target)
        replaced = True
        return target
    except DownloadError:
        raise
    except (HTTPError, URLError, http.client.HTTPException, OSError, ssl.SSLError, ValueError) as exc:
        raise DownloadError(f'官方安装包下载失败：{exc}') from exc
    finally:
        if fd != -1:
            try:
                os.close(fd)
            except OSError:
                pass
        if not replaced:
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass


def _clean_env(platform_name: str | None = None, *, extra_path: str | None = None, gui: bool = False) -> dict[str, str]:
    """Return a minimal environment without forwarding AURELIS or LLM API keys."""
    plat = _normalize_platform(platform_name)
    allow = {
        'HOME', 'USER', 'LOGNAME', 'LANG', 'LC_ALL', 'TMPDIR',
        'SSL_CERT_FILE', 'SSL_CERT_DIR',
        'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY',
        'http_proxy', 'https_proxy', 'no_proxy',
    }
    if gui and plat == 'linux':
        allow.update({'DISPLAY', 'XAUTHORITY', 'XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS', 'TERM'})
    env = {k: v for k, v in os.environ.items() if k in allow}
    if extra_path:
        env['PATH'] = extra_path + os.pathsep + os.defpath
    else:
        env['PATH'] = os.defpath
    return env


def _which_tool(name: str, fixed_paths: tuple[str, ...] = ()) -> str | None:
    for candidate in fixed_paths:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which(name)


def _safe_extract_tar(archive: Path, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, 'r:*') as tf:
        tf.extractall(dest_dir, filter='data')
    return dest_dir


def launch_installer(
    path: Path | str,
    *,
    platform_name: str | None = None,
    runner=None,
    extract_dir: Path | str | None = None,
) -> dict:
    """Open or invoke the OS-native installer safely (never shell=True, never modifies /Applications signatures)."""
    plat = _normalize_platform(platform_name)
    abs_path = Path(path).resolve()
    if not abs_path.is_file():
        raise DownloadError('未找到已下载的安装包文件。')
    run = runner or subprocess.run
    lower = abs_path.name.lower()

    if plat == 'darwin':
        if not lower.endswith(('.dmg', '.pkg')):
            raise DownloadError('macOS 安装器仅支持打开 .dmg 或 .pkg 文件。')
        open_bin = _which_tool('open', ('/usr/bin/open',)) or '/usr/bin/open'
        env = _clean_env('darwin')
        res = run([open_bin, str(abs_path)], check=False, capture_output=True, text=True, timeout=30, env=env)
        rc = getattr(res, 'returncode', 1)
        if rc != 0:
            raise DownloadError('未能打开 macOS 安装包，请手动打开下载文件完成安装。')
        return {
            'ok': True,
            'action': 'open',
            'path': str(abs_path),
            'returncode': rc,
            'message': f'已打开安装包 {abs_path.name}，按提示完成安装后点击「重新检测」。',
        }

    if plat == 'linux':
        if lower.endswith('.appimage'):
            os.chmod(abs_path, 0o700)
            return {
                'ok': True,
                'action': 'chmod',
                'path': str(abs_path),
                'returncode': 0,
                'message': f'已就绪 AppImage：{abs_path.name}',
            }
        if lower.endswith('.deb'):
            pkexec = _which_tool('pkexec', ('/usr/bin/pkexec',))
            apt_get = _which_tool('apt-get', ('/usr/bin/apt-get',))
            if pkexec and apt_get:
                env = _clean_env('linux', gui=True)
                res = run(
                    [pkexec, apt_get, 'install', '-y', '--no-remove',
                     '-o', 'DPkg::Lock::Timeout=30', str(abs_path)],
                    check=False, capture_output=True, text=True, timeout=600, env=env,
                )
                rc = getattr(res, 'returncode', 1)
                if rc in (126, 127):
                    raise DownloadError('管理员授权未完成，请确认后重试。')
                if rc != 0:
                    raise DownloadError('系统安装 .deb 包失败，请检查软件包管理器提示。')
                return {
                    'ok': True,
                    'action': 'pkexec-apt',
                    'path': str(abs_path),
                    'returncode': rc,
                    'message': f'已通过系统安装器安装 {abs_path.name}。',
                }
            xdg_open = _which_tool('xdg-open', ('/usr/bin/xdg-open',))
            if not xdg_open:
                raise DownloadError('未找到 pkexec/apt-get 或 xdg-open，无法自动打开 .deb 安装包。')
            env = _clean_env('linux', gui=True)
            res = run([xdg_open, str(abs_path)], check=False, capture_output=True, text=True, timeout=30, env=env)
            rc = getattr(res, 'returncode', 1)
            if rc != 0:
                raise DownloadError('未能打开 .deb 安装包，请手动安装。')
            return {
                'ok': True,
                'action': 'xdg-open',
                'path': str(abs_path),
                'returncode': rc,
                'message': f'已打开安装包 {abs_path.name}，按提示完成安装后点击「重新检测」。',
            }
        if lower.endswith(('.tar.gz', '.tgz', '.tar.xz')):
            if extract_dir is not None:
                target_dir = Path(extract_dir).resolve()
            else:
                stem = abs_path.name[:-7] if lower.endswith('.tar.gz') or lower.endswith('.tar.xz') else abs_path.stem
                target_dir = abs_path.parent / sanitize_filename(stem + '-extracted')
            try:
                _safe_extract_tar(abs_path, target_dir)
                return {
                    'ok': True,
                    'action': 'extract',
                    'path': str(target_dir),
                    'returncode': 0,
                    'message': f'已安全解压至 {target_dir}',
                }
            except (tarfile.TarError, OSError) as exc:
                xdg_open = _which_tool('xdg-open', ('/usr/bin/xdg-open',))
                if not xdg_open:
                    raise DownloadError(f'压缩包解压失败：{exc}') from exc
                env = _clean_env('linux', gui=True)
                res = run([xdg_open, str(abs_path)], check=False, capture_output=True, text=True, timeout=30, env=env)
                rc = getattr(res, 'returncode', 1)
                if rc != 0:
                    raise DownloadError(f'压缩包解压且打开失败：{exc}') from exc
                return {
                    'ok': True,
                    'action': 'xdg-open',
                    'path': str(abs_path),
                    'returncode': rc,
                    'message': f'已打开压缩包 {abs_path.name}。',
                }
        xdg_open = _which_tool('xdg-open', ('/usr/bin/xdg-open',))
        if not xdg_open:
            raise DownloadError('当前系统不支持自动打开该类型的安装包。')
        env = _clean_env('linux', gui=True)
        res = run([xdg_open, str(abs_path)], check=False, capture_output=True, text=True, timeout=30, env=env)
        rc = getattr(res, 'returncode', 1)
        if rc != 0:
            raise DownloadError('未能打开安装包，请手动打开。')
        return {
            'ok': True,
            'action': 'xdg-open',
            'path': str(abs_path),
            'returncode': rc,
            'message': f'已打开安装包 {abs_path.name}。',
        }

    raise DownloadError(f'不支持在当前平台打开安装器：{plat}')


def find_homebrew() -> Path | None:
    """Return the official Homebrew binary path on macOS if present."""
    import macos_support
    return macos_support.find_homebrew()


def brew_install_cask(
    cask: str,
    *,
    runner=None,
    brew_path: Path | str | None = None,
    timeout: int = 600,
) -> dict:
    """Install a verified macOS Homebrew cask with a sanitized environment."""
    if not isinstance(cask, str) or not _CASK_RE.fullmatch(cask):
        raise DownloadError('Homebrew Cask 名称异常。')
    brew = Path(brew_path) if brew_path is not None else find_homebrew()
    if brew is None or not (brew.is_file() and os.access(brew, os.X_OK)):
        raise DownloadError('未检测到 Homebrew。')
    env = _clean_env('darwin', extra_path=str(brew.parent))
    env['HOMEBREW_NO_AUTO_UPDATE'] = '1'
    env['HOMEBREW_NO_ANALYTICS'] = '1'
    run = runner or subprocess.run
    try:
        res = run(
            [str(brew), 'install', '--cask', cask],
            check=False, capture_output=True, text=True, timeout=timeout, env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise DownloadError('Homebrew 安装超时，请检查网络后重试。') from exc
    except OSError as exc:
        raise DownloadError(f'调用 Homebrew 失败：{exc}') from exc
    rc = getattr(res, 'returncode', 1)
    if rc != 0:
        raise DownloadError(f'Homebrew 安装 {cask} 未完成，请重试或改用官方直链安装包。')
    return {
        'ok': True,
        'action': 'brew-cask',
        'cask': cask,
        'returncode': rc,
        'message': f'已通过 Homebrew 安装 {cask}，点击「重新检测」即可接入。',
    }


def resolve_github_release_asset(
    repo: str,
    pattern: str,
    *,
    ssl_context: ssl.SSLContext | None = None,
    timeout: int = 20,
) -> tuple[str, str, str | None]:
    """Resolve (download_url, filename, sha256_or_none) from a GitHub latest release."""
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo):
        raise DownloadError('GitHub 仓库标识异常。')
    api_url = f'https://api.github.com/repos/{repo}/releases/latest'
    opener = _build_https_opener(_GITHUB_API_HOSTS, ssl_context=ssl_context)
    try:
        with closing(opener.open(api_url, timeout=timeout)) as response:
            _validate_https_url(response.geturl(), _GITHUB_API_HOSTS)
            raw = response.read(2 * 1024 * 1024)
        payload = json.loads(raw.decode('utf-8'))
    except (HTTPError, URLError, http.client.HTTPException, OSError, ValueError, ssl.SSLError) as exc:
        raise DownloadError(f'查询官方最新版本失败：{exc}') from exc
    regex = re.compile(pattern, re.IGNORECASE)
    for asset in payload.get('assets') or ():
        name = asset.get('name') or ''
        dl_url = asset.get('browser_download_url') or ''
        if regex.fullmatch(name):
            _validate_https_url(dl_url, _GITHUB_DL_HOSTS)
            digest_field = asset.get('digest') or ''
            sha256 = None
            if isinstance(digest_field, str) and digest_field.lower().startswith('sha256:'):
                cand = digest_field.split(':', 1)[1].strip().lower()
                if re.fullmatch(r'[0-9a-f]{64}', cand):
                    sha256 = cand
            return dl_url, sanitize_filename(name), sha256
    raise DownloadError('官方最新版本中未找到匹配当前系统架构的安装包。')


def get_spec(app_id: str, *, platform_name: str | None = None) -> InstallerSpec | None:
    return OFFICIAL_INSTALLER_SPECS.get((_normalize_platform(platform_name), app_id))


def unavailable_reason(
    app_id: str,
    *,
    platform_name: str | None = None,
    machine: str | None = None,
) -> str:
    """Return an honest Chinese explanation when no automated official installer exists."""
    plat = _normalize_platform(platform_name)
    arch = _normalize_arch(machine)
    if plat == 'linux':
        if app_id == 'claude-desktop':
            return '官方暂未提供 Linux 桌面版直装包，请直接使用已自动装好的 Claude Code CLI。'
        if app_id == 'workbuddy':
            return '官方暂未提供 Linux 桌面版（仅支持 Windows / macOS）。'
        if app_id == 'newmax':
            return '官方暂未提供 Linux 桌面版直装包，请前往官网确认当前系统支持情况。'
        if app_id == 'pi-desktop' and arch != 'x86_64':
            return 'Pi Desktop 官方 AppImage 仅支持 x86_64，请直接使用已自动装好的 Pi CLI。'
    if plat == 'darwin':
        if app_id == 'newmax':
            return 'NewMax 暂未提供 Homebrew 或免登录直链安装包，请从官方页面下载安装。'
        if app_id == 'workbuddy':
            return 'WorkBuddy 暂未提供 Homebrew 或免登录直链安装包，请从官方页面下载安装。'
    return ''


def can_auto_download(
    app_id: str,
    *,
    platform_name: str | None = None,
    machine: str | None = None,
) -> bool:
    """Return True when this app has a verified cask or direct official downloader."""
    plat = _normalize_platform(platform_name)
    arch = _normalize_arch(machine)
    spec = get_spec(app_id, platform_name=plat)
    if spec is None:
        return False
    if plat == 'darwin' and spec.cask and find_homebrew() is not None:
        return True
    if spec.url:
        return True
    if spec.github_repo and spec.asset_patterns and arch in spec.asset_patterns:
        return True
    return False


def download_dir(home: Path | None = None, *, platform_name: str | None = None) -> Path:
    base_home = home or Path.home()
    plat = _normalize_platform(platform_name)
    if plat == 'darwin':
        return base_home / 'Downloads/AURELIS-Installers'
    return base_home / '.cache/aurelis-installers'


def install_official_desktop(
    app_id: str,
    home: Path | None = None,
    *,
    platform_name: str | None = None,
    machine: str | None = None,
    runner=None,
    progress=None,
    ssl_context: ssl.SSLContext | None = None,
) -> dict:
    """Install or download+launch one desktop app via Homebrew cask or verified HTTPS download."""
    plat = _normalize_platform(platform_name)
    arch = _normalize_arch(machine)
    spec = get_spec(app_id, platform_name=plat)
    if spec is None:
        reason = unavailable_reason(app_id, platform_name=plat, machine=arch)
        raise DownloadError(reason or '此应用暂不支持自动下载官方安装包。')

    if plat == 'darwin' and spec.cask and find_homebrew() is not None:
        return brew_install_cask(spec.cask, runner=runner)

    url = spec.url
    filename = spec.filename
    sha256 = spec.expected_sha256
    if not url and spec.github_repo and spec.asset_patterns:
        pattern = spec.asset_patterns.get(arch)
        if not pattern:
            raise DownloadError('当前系统架构暂无对应的官方桌面安装包。')
        url, filename, sha256 = resolve_github_release_asset(
            spec.github_repo, pattern, ssl_context=ssl_context,
        )
    if not url:
        if plat == 'darwin' and spec.cask:
            raise DownloadError('未检测到 Homebrew，请先安装 Homebrew 或前往官方下载页安装。')
        raise DownloadError('暂无可用的官方直链安装包。')

    dest = download_dir(home, platform_name=plat)
    artifact = download_official_installer(
        url,
        dest,
        allowed_hosts=spec.allowed_hosts,
        expected_sha256=sha256,
        max_bytes=spec.max_bytes,
        filename=filename,
        progress=progress,
        kind=spec.kind,
        ssl_context=ssl_context,
    )
    result = launch_installer(artifact, platform_name=plat, runner=runner)
    result['downloaded'] = str(artifact)
    return result
