"""Optional local Claude tools. No device key, gateway setup or global PATH edits."""
from contextlib import closing
import hashlib
import http.client
import io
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
from threading import Thread
import urllib.error
import urllib.parse
import urllib.request
import zipfile

WINDOWS = os.name == 'nt'
MACOS = not WINDOWS and sys.platform == 'darwin'

CCAM_REPO = 'jhyunwoo/ccam'
SWITCHER_REPO = 'YOURSJEYO/claude-switcher'
ACTIVE_STATE = 'active.json'

_GITHUB_API_HOSTS = frozenset({'api.github.com'})
_GITHUB_DL_HOSTS = frozenset({
    'github.com',
    'release-assets.githubusercontent.com',
    'objects.githubusercontent.com',
})
_MAX_API_BYTES = 2 * 1024 * 1024
_MAX_ARCHIVE_BYTES = 48 * 1024 * 1024
_MAX_EXTRACTED_BINARY = 64 * 1024 * 1024
_MAX_SWITCHER_TOTAL = 32 * 1024 * 1024
_MAX_SWITCHER_FILES = 128
_FORBIDDEN_MARKERS = ('relay', 'vps', 'client/', '.env', 'credentials')
_ALLOWED_SWITCHER_ROOTS = frozenset({'LICENSE', 'README.md', 'SECURITY.md', 'VERSION', 'SHA256SUMS'})
_ALLOWED_SWITCHER_PREFIXES = {
    'linux': ('linux/',),
    'windows': ('windows/',),
    'macos': ('app/', 'core/', 'daemons/', 'installer/', 'assets/icon-2048.png'),
}


def current_system():
    if WINDOWS:
        return 'windows'
    if MACOS:
        return 'macos'
    return 'linux'


def current_arch():
    return {
        'aarch64': 'arm64',
        'arm64': 'arm64',
        'x86_64': 'amd64',
        'amd64': 'amd64',
    }.get(platform.machine().lower())


def destination():
    if WINDOWS:
        return Path(os.environ['LOCALAPPDATA']) / 'AURELIS/ClaudeLocal'
    if MACOS:
        return Path.home() / 'Library/Application Support/AURELIS/ClaudeLocal'
    return Path.home() / '.local/share/AurelisClaudeLocal'


def payload():
    if hasattr(__loader__, 'archive'):
        with zipfile.ZipFile(__loader__.archive) as app:
            return app.read('claude-local.zip')
    if zipfile.is_zipfile(sys.argv[0]):
        with zipfile.ZipFile(sys.argv[0]) as app:
            return app.read('claude-local.zip')
    return (Path(__file__).parent / 'assets' / f'claude-local-{current_system()}.zip').read_bytes()


def parse_semver(value):
    if not isinstance(value, str):
        return (0, 0, 0)
    match = re.match(r'^v?(\d+)\.(\d+)\.(\d+)', value.strip())
    if not match:
        return (0, 0, 0)
    return tuple(int(part) for part in match.groups())


def parse_manifest(data):
    default = {
        'schema': 1,
        'system': current_system(),
        'ccam': {'version': '0.0.0', 'repo': CCAM_REPO, 'license': 'MIT'},
        'claude_switcher': {
            'version': '0.0.0',
            'display_version': '0.0.0',
            'repo': SWITCHER_REPO,
            'license': 'AGPL-3.0-only',
        },
        'ccam_board': {},
    }
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if 'manifest.json' not in archive.namelist():
                return default
            raw = json.loads(archive.read('manifest.json').decode('utf-8'))
            if isinstance(raw, dict):
                merged = dict(default)
                merged.update(raw)
                return merged
    except (OSError, ValueError, KeyError, zipfile.BadZipFile):
        pass
    return default


def _check_safe_relpath(name):
    parts = name.split('/')
    if not name or name.startswith('/') or name.endswith('/') or '..' in parts or '.' in parts or '\\' in name or ':' in name:
        raise ValueError('工具包路径异常')


def files(data):
    arch = current_arch()
    if not arch:
        raise ValueError('本地工具仅支持 x64 和 ARM64。')
    binary = 'ccam.exe' if WINDOWS else 'ccam'
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = archive.namelist()
        if WINDOWS and arch == 'arm64' and f'arm64/{binary}' not in names and f'amd64/{binary}' in names:
            arch = 'amd64'
        for name in names:
            if name.startswith(('amd64/', 'arm64/')):
                if name.split('/', 1)[1] != binary:
                    raise ValueError('工具包架构目录异常')
                if name.startswith(arch + '/'):
                    yield Path(name).name, archive.read(name)
            elif name.startswith(('ccam-board/', 'claude-switcher/', 'ccam/')) or name in ('LICENSE', 'manifest.json'):
                _check_safe_relpath(name)
                yield name, archive.read(name)
            else:
                raise ValueError('工具包包含未批准的组件')


def hash_file_map(file_map):
    return {name: hashlib.sha256(content).hexdigest() for name, content in sorted(file_map.items())}


def bundle_digest(file_hashes):
    lines = '\n'.join(f'{name}:{digest}' for name, digest in sorted(file_hashes.items()))
    return hashlib.sha256(lines.encode('utf-8')).hexdigest()[:16]


def verify_manifest(folder, file_hashes):
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError('工具目录异常')
    if not isinstance(file_hashes, dict) or not file_hashes:
        raise ValueError('工具清单异常')
    resolved_root = folder.resolve()
    for item in folder.rglob('*'):
        if item.is_symlink():
            raise ValueError('工具目录存在额外文件，请移出后重试。')
        if not item.is_dir() and item.relative_to(folder).as_posix() not in file_hashes:
            raise ValueError('工具目录存在额外文件，请移出后重试。')
    for name, expected_sha in file_hashes.items():
        _check_safe_relpath(name)
        path = folder / name
        if path.is_symlink() or not path.is_file() or path.resolve() != resolved_root / name:
            raise ValueError('工具文件已变化，请检查本地目录。')
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected_sha:
            raise ValueError('工具文件已变化，请检查本地目录。')


def verify(folder, data):
    verify_manifest(folder, hash_file_map(dict(files(data))))


def _is_executable(name):
    return name == 'ccam' or name.endswith(('.sh', '.command'))


def install_files(folder, file_map):
    file_hashes = hash_file_map(file_map)
    if not folder.exists():
        folder.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=folder.parent) as tmp:
            stage = Path(tmp) / 'tools'
            for name, content in file_map.items():
                _check_safe_relpath(name)
                path = stage / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
                if not WINDOWS and _is_executable(name):
                    path.chmod(0o755)
            try:
                stage.rename(folder)
            except OSError:
                if not folder.exists():
                    raise
    verify_manifest(folder, file_hashes)
    return file_hashes


def install(folder, data):
    install_files(folder, dict(files(data)))


def _write_atomic_json(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + '\n').encode('utf-8')
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix='.active-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(raw)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_active_state(dest):
    state_path = dest / ACTIVE_STATE
    if state_path.is_symlink() or not state_path.is_file():
        return None
    try:
        doc = json.loads(state_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    folder_id = doc.get('folder')
    file_hashes = doc.get('files')
    if not isinstance(folder_id, str) or not re.fullmatch(r'[0-9a-f]{16}', folder_id):
        return None
    if not isinstance(file_hashes, dict) or not file_hashes:
        return None
    return doc


def _bundled_state_meta(bundled_data):
    meta = parse_manifest(bundled_data)
    ccam_ver = str((meta.get('ccam') or {}).get('version') or '0.0.0')
    sw = meta.get('claude_switcher') or {}
    sw_base = str(sw.get('version') or '0.0.0')
    sw_display = str(sw.get('display_version') or sw_base)
    return {
        'ccam_version': ccam_ver,
        'switcher_base_version': sw_base,
        'switcher_version': sw_display,
    }


def resolve_active(dest, bundled_data):
    """Return (folder, state) for the newest verified installed toolset, or (None, None)."""
    bundled_meta = _bundled_state_meta(bundled_data)
    state = _read_active_state(dest)
    if state is not None:
        folder = dest / state['folder']
        active_ccam = parse_semver(state.get('ccam_version', '0.0.0'))
        active_sw = parse_semver(state.get('switcher_base_version', state.get('switcher_version', '0.0.0')))
        bundled_ccam = parse_semver(bundled_meta['ccam_version'])
        bundled_sw = parse_semver(bundled_meta['switcher_base_version'])
        if folder.is_dir() and active_ccam >= bundled_ccam and active_sw >= bundled_sw:
            verify_manifest(folder, state['files'])
            return folder, state
    return None, None


def _tls_context():
    try:
        import engine
        return engine.tls_context()
    except Exception:
        return ssl.create_default_context()


def _validate_https_url(url, allowed_hosts):
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or '').lower()
    if parsed.scheme != 'https' or host not in allowed_hosts:
        raise ValueError(f'拒绝访问未授权地址：{host or url}')
    return parsed


class _StrictRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_hosts):
        super().__init__()
        self._allowed_hosts = allowed_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        _validate_https_url(target, self._allowed_hosts)
        return super().redirect_request(req, fp, code, msg, headers, target)


def _https_get(url, allowed_hosts, *, limit, timeout=15, ssl_context=None):
    _validate_https_url(url, allowed_hosts)
    ctx = ssl_context or _tls_context()
    opener = urllib.request.build_opener(
        _StrictRedirectHandler(allowed_hosts),
        urllib.request.HTTPSHandler(context=ctx),
    )
    req = urllib.request.Request(
        url,
        headers={
            'User-Agent': 'AURELIS-Setup-ClaudeLocal/1',
            'Accept': 'application/vnd.github+json' if allowed_hosts == _GITHUB_API_HOSTS else '*/*',
        },
    )
    try:
        with closing(opener.open(req, timeout=timeout)) as resp:
            _validate_https_url(resp.geturl(), allowed_hosts)
            chunks = []
            total = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise ValueError('下载体积超出安全上限')
                chunks.append(chunk)
            return b''.join(chunks)
    except (urllib.error.URLError, http.client.HTTPException, OSError, ssl.SSLError) as exc:
        raise ValueError(f'网络请求失败：{exc}') from exc


def parse_checksums(text):
    table = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        match = re.match(r'^([0-9a-fA-F]{64})\s+\*?(.+)$', line)
        if match:
            table[match.group(2).strip()] = match.group(1).lower()
    return table


def _default_fetcher(url, *, api=False, limit=_MAX_ARCHIVE_BYTES):
    hosts = _GITHUB_API_HOSTS if api else _GITHUB_DL_HOSTS
    return _https_get(url, hosts, limit=limit)


def _fetch_latest_release(repo, fetcher):
    url = f'https://api.github.com/repos/{repo}/releases/latest'
    raw = fetcher(url, api=True, limit=_MAX_API_BYTES)
    payload_obj = json.loads(raw.decode('utf-8'))
    if not isinstance(payload_obj, dict) or not payload_obj.get('tag_name'):
        raise ValueError(f'{repo} 返回的版本信息无效')
    assets = {}
    for asset in payload_obj.get('assets') or ():
        name = asset.get('name')
        dl_url = asset.get('browser_download_url')
        if isinstance(name, str) and isinstance(dl_url, str):
            _validate_https_url(dl_url, _GITHUB_DL_HOSTS)
            assets[name] = dl_url
    return {
        'tag': str(payload_obj['tag_name']),
        'version': str(payload_obj['tag_name']).lstrip('v'),
        'assets': assets,
    }


def _ccam_asset_name(system, arch):
    if system == 'windows':
        return f'ccam_windows_{arch}.zip'
    os_name = 'darwin' if system == 'macos' else 'linux'
    return f'ccam_{os_name}_{arch}.tar.gz'


def _switcher_asset_name(system, version):
    if system == 'linux':
        return f'ClaudeSwitcher-{version}-linux.tar.gz'
    if system == 'windows':
        return f'ClaudeSwitcher-{version}-windows.zip'
    return f'ClaudeSwitcher-{version}-installer-kit.zip'


def _extract_ccam_binary(archive_bytes, archive_name, binary_name):
    if archive_name.endswith('.zip'):
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                if info.file_size > _MAX_EXTRACTED_BINARY:
                    raise ValueError('ccam 二进制体积异常')
                rel = info.filename.lstrip('./')
                _check_safe_relpath(rel)
                if Path(rel).name == binary_name:
                    return zf.read(info)
    else:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode='r:gz') as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                if member.size > _MAX_EXTRACTED_BINARY:
                    raise ValueError('ccam 二进制体积异常')
                rel = member.name.lstrip('./')
                _check_safe_relpath(rel)
                if Path(rel).name == binary_name:
                    extracted = tf.extractfile(member)
                    if extracted is not None:
                        return extracted.read(_MAX_EXTRACTED_BINARY + 1)
    raise ValueError(f'归档中未找到 {binary_name}')


def _allowed_switcher_member(rel, system):
    if rel in _ALLOWED_SWITCHER_ROOTS:
        return True
    for prefix in _ALLOWED_SWITCHER_PREFIXES[system]:
        if prefix.endswith('/') and rel.startswith(prefix):
            return True
        if rel == prefix:
            return True
    return False


def _extract_switcher_files(archive_bytes, archive_name, system):
    entries = {}
    total_size = 0

    def record(raw_name, content):
        nonlocal total_size
        cleaned = raw_name.lstrip('./')
        if '/' not in cleaned:
            return
        rel = cleaned.split('/', 1)[1]
        if not rel or rel.endswith('/'):
            return
        _check_safe_relpath(rel)
        lowered = rel.lower()
        if any(marker in lowered for marker in _FORBIDDEN_MARKERS):
            return
        if not _allowed_switcher_member(rel, system):
            return
        if len(entries) >= _MAX_SWITCHER_FILES:
            raise ValueError('切换器文件数量超出限制')
        total_size += len(content)
        if total_size > _MAX_SWITCHER_TOTAL:
            raise ValueError('切换器解压体积超出限制')
        entries['claude-switcher/' + rel] = content

    if archive_name.endswith('.zip'):
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                mode = info.external_attr >> 16
                if (mode & 0o170000) == 0o120000:
                    raise ValueError('切换器归档包含符号链接')
                if info.file_size > _MAX_SWITCHER_TOTAL:
                    raise ValueError('切换器单文件体积异常')
                record(info.filename, zf.read(info))
    else:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode='r:gz') as tf:
            for member in tf.getmembers():
                if member.isdir():
                    continue
                if member.issym() or member.islnk() or not member.isfile():
                    raise ValueError('切换器归档包含非常规文件')
                if member.size > _MAX_SWITCHER_TOTAL:
                    raise ValueError('切换器单文件体积异常')
                extracted = tf.extractfile(member)
                if extracted is not None:
                    record(member.name, extracted.read(_MAX_SWITCHER_TOTAL + 1))

    required_prefix = f'claude-switcher/{system}/' if system in ('linux', 'windows') else 'claude-switcher/installer/'
    if not any(name.startswith(required_prefix) for name in entries):
        raise ValueError('切换器归档缺少目标平台核心文件')
    return entries


def check_latest(bundled_data, *, installed_state=None, fetcher=None):
    """Read-only check against GitHub latest releases for ccam and claude-switcher."""
    fetch = fetcher or _default_fetcher
    base_meta = _bundled_state_meta(bundled_data)
    cur_ccam = (installed_state or {}).get('ccam_version') or base_meta['ccam_version']
    cur_sw = (installed_state or {}).get('switcher_base_version') or base_meta['switcher_base_version']
    result = {
        'current_ccam': cur_ccam,
        'current_switcher': (installed_state or {}).get('switcher_version') or base_meta['switcher_version'],
        'ccam': None,
        'switcher': None,
        'has_update': False,
        'errors': [],
    }
    try:
        rel = _fetch_latest_release(CCAM_REPO, fetch)
        newer = parse_semver(rel['version']) > parse_semver(cur_ccam)
        result['ccam'] = {'latest': rel['version'], 'tag': rel['tag'], 'has_update': newer, 'assets': rel['assets']}
        result['has_update'] = result['has_update'] or newer
    except Exception as exc:
        result['errors'].append(f'ccam 检查失败：{exc}')
    try:
        rel = _fetch_latest_release(SWITCHER_REPO, fetch)
        newer = parse_semver(rel['version']) > parse_semver(cur_sw)
        result['switcher'] = {'latest': rel['version'], 'tag': rel['tag'], 'has_update': newer, 'assets': rel['assets']}
        result['has_update'] = result['has_update'] or newer
    except Exception as exc:
        result['errors'].append(f'切换器检查失败：{exc}')
    return result


def sync_latest(dest, bundled_data, *, check_online=True, fetcher=None, progress=None):
    """Install the newest verified toolset (online latest when newer, else updated bundled payload)."""
    notify = progress or (lambda _msg: None)
    system = current_system()
    arch = current_arch()
    if not arch:
        raise ValueError('本地工具仅支持 x64 和 ARM64。')
    binary = 'ccam.exe' if WINDOWS else 'ccam'

    file_map = dict(files(bundled_data))
    bundled_meta = _bundled_state_meta(bundled_data)
    ccam_version = bundled_meta['ccam_version']
    switcher_version = bundled_meta['switcher_version']
    switcher_base = bundled_meta['switcher_base_version']
    source = 'bundled'

    # Keep any already-installed newer verified online files as starting point so we never downgrade.
    existing_folder, existing_state = resolve_active(dest, bundled_data)
    if existing_folder and existing_state and existing_state.get('source') == 'online':
        file_map = {name: (existing_folder / name).read_bytes() for name in existing_state['files']}
        ccam_version = existing_state['ccam_version']
        switcher_version = existing_state['switcher_version']
        switcher_base = existing_state.get('switcher_base_version', switcher_version)
        source = 'online'

    upgraded = []
    online_errors = []
    online_checked = False

    if check_online:
        fetch = fetcher or _default_fetcher
        online_checked = True
        notify('正在检查 GitHub 最新版本（ccam / Claude 切换器）…')
        report = check_latest(
            bundled_data,
            installed_state={
                'ccam_version': ccam_version,
                'switcher_version': switcher_version,
                'switcher_base_version': switcher_base,
            },
            fetcher=fetch,
        )
        online_errors.extend(report['errors'])

        ccam_info = report.get('ccam')
        if ccam_info and ccam_info['has_update']:
            try:
                asset_name = _ccam_asset_name(system, arch)
                checksums_url = ccam_info['assets'].get('checksums.txt')
                asset_url = ccam_info['assets'].get(asset_name)
                if not checksums_url or not asset_url:
                    raise ValueError(f'缺少 {asset_name} 或 checksums.txt')
                notify(f'正在下载并校验 ccam {ccam_info["latest"]}…')
                checksums = parse_checksums(fetch(checksums_url, api=False, limit=_MAX_API_BYTES).decode('utf-8'))
                expected_sha = checksums.get(asset_name)
                if not expected_sha:
                    raise ValueError(f'checksums.txt 未包含 {asset_name}')
                archive_bytes = fetch(asset_url, api=False, limit=_MAX_ARCHIVE_BYTES)
                if hashlib.sha256(archive_bytes).hexdigest() != expected_sha:
                    raise ValueError(f'{asset_name} SHA-256 校验失败')
                file_map[binary] = _extract_ccam_binary(archive_bytes, asset_name, binary)
                ccam_version = ccam_info['latest']
                source = 'online'
                upgraded.append(f'ccam {ccam_version}')
            except Exception as exc:
                online_errors.append(f'ccam 更新失败：{exc}')

        sw_info = report.get('switcher')
        if sw_info and sw_info['has_update']:
            try:
                asset_name = _switcher_asset_name(system, sw_info['latest'])
                sums_url = sw_info['assets'].get('SHA256SUMS-release.txt')
                asset_url = sw_info['assets'].get(asset_name)
                if not sums_url or not asset_url:
                    raise ValueError(f'缺少 {asset_name} 或 SHA256SUMS-release.txt')
                notify(f'正在下载并校验 Claude 切换器 {sw_info["latest"]}…')
                checksums = parse_checksums(fetch(sums_url, api=False, limit=_MAX_API_BYTES).decode('utf-8'))
                expected_sha = checksums.get(asset_name)
                if not expected_sha:
                    raise ValueError(f'SHA256SUMS-release.txt 未包含 {asset_name}')
                archive_bytes = fetch(asset_url, api=False, limit=_MAX_ARCHIVE_BYTES)
                if hashlib.sha256(archive_bytes).hexdigest() != expected_sha:
                    raise ValueError(f'{asset_name} SHA-256 校验失败')
                new_sw_files = _extract_switcher_files(archive_bytes, asset_name, system)
                for key in list(file_map):
                    if key.startswith('claude-switcher/'):
                        del file_map[key]
                file_map.update(new_sw_files)
                switcher_version = sw_info['latest']
                switcher_base = sw_info['latest']
                source = 'online'
                upgraded.append(f'Claude 切换器 {switcher_version}')
            except Exception as exc:
                online_errors.append(f'切换器更新失败：{exc}')

    file_hashes = hash_file_map(file_map)
    folder_id = bundle_digest(file_hashes)
    folder = dest / folder_id
    install_files(folder, file_map)
    state = {
        'schema': 1,
        'folder': folder_id,
        'ccam_version': ccam_version,
        'switcher_version': switcher_version,
        'switcher_base_version': switcher_base,
        'source': source,
        'files': file_hashes,
    }
    _write_atomic_json(dest / ACTIVE_STATE, state)
    return {
        'folder': folder,
        'state': state,
        'upgraded': upgraded,
        'online_checked': online_checked,
        'online_errors': online_errors,
    }


def environment(folder):
    env = os.environ.copy()
    env['PATH'] = str(folder) + os.pathsep + env.get('PATH', '')
    if not WINDOWS and not MACOS:
        typelib = str(Path.home() / '.local/lib/girepository-1.0')
        existing = env.get('GI_TYPELIB_PATH', '')
        parts = [p for p in existing.split(os.pathsep) if p]
        if typelib not in parts:
            env['GI_TYPELIB_PATH'] = os.pathsep.join([typelib, *parts]) if parts else typelib
    for name in ('ANTHROPIC_BASE_URL', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_API_KEY',
                 'CLAUDE_CONFIG_DIR', 'CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX',
                 'CLAUDE_CODE_USE_FOUNDRY', 'CCAM_HOME'):
        env.pop(name, None)
    return env


_LINUX_MONITOR_COMPAT = (
    'import os, runpy, sys\n'
    'try:\n'
    '    import gi\n'
    '    _orig = gi.Repository\n'
    '    if not hasattr(_orig, "prepend_search_path"):\n'
    '        class _RepoProxy:\n'
    '            def __init__(self, inner): self._inner = inner\n'
    '            def prepend_search_path(self, _p): return None\n'
    '            def __getattr__(self, n): return getattr(self._inner, n)\n'
    '        class _CompatRepository:\n'
    '            @staticmethod\n'
    '            def get_default(): return _RepoProxy(_orig.get_default())\n'
    '            def __getattr__(self, n): return getattr(_orig, n)\n'
    '        gi.Repository = _CompatRepository\n'
    'except Exception:\n'
    '    pass\n'
    'path = sys.argv[1]\n'
    'sys.path.insert(0, os.path.dirname(path))\n'
    'sys.argv = [path, *sys.argv[2:]]\n'
    'runpy.run_path(path, run_name="__main__")\n'
)


def linux_switcher_entrypoint(folder):
    monitor = folder / 'claude-switcher/linux/monitor.py'
    if monitor.is_file():
        return monitor
    return folder / 'claude-switcher/linux/desktop.py'


def linux_switcher_command(folder):
    entry = linux_switcher_entrypoint(folder)
    return ['/usr/bin/python3', '-B', '-c', _LINUX_MONITOR_COMPAT, str(entry)]


def windows_switcher_status(home=None):
    base = (home or Path.home()) / '.claude-switcher'
    core = base / 'claude-switch.ps1'
    ui_script = base / 'SwitcherUI.ps1'
    version_file = base / 'version.txt'
    installed_version = ''
    if version_file.is_file():
        try:
            installed_version = version_file.read_text(encoding='utf-8', errors='replace').strip()
        except OSError:
            installed_version = ''
    return {
        'installed': core.is_file(),
        'ui_script': ui_script if ui_script.is_file() else None,
        'installed_version': installed_version,
    }


def format_version_summary(state_or_meta):
    ccam_ver = state_or_meta.get('ccam_version') or '0.0.0'
    sw_ver = state_or_meta.get('switcher_version') or '0.0.0'
    src = state_or_meta.get('source')
    tag = '（在线最新）' if src == 'online' else ('（内置最新）' if src == 'bundled' else '')
    return f'ccam {ccam_ver} · Claude 切换器 {sw_ver} · 额度看板{tag}'


def show(parent):
    import tkinter as tk
    import ui_theme as ui

    window = tk.Toplevel(parent)
    window.title('Claude 本地环境')
    window.transient(parent)
    window.resizable(False, False)
    window.grab_set()
    colors = ui.PALETTE
    panel = tk.Frame(window, bg=colors['surface'], padx=24, pady=20)
    panel.pack(fill='both', expand=True)
    tk.Label(panel, text='Claude 本地环境', font=ui.font(15, 'bold'), bg=colors['surface'],
             fg=colors['ink']).pack(anchor='w')
    tk.Label(panel, text='使用自己的 Claude 官方账号，无需 AURELIS 授权码。\n需已安装 Claude Code。账号和登录信息保留在本机。',
             justify='left', bg=colors['surface'], fg=colors['ink_sub'], font=ui.font(9)).pack(anchor='w', pady=(8, 4))

    dest = destination()
    data = payload()
    bundled_meta = _bundled_state_meta(data)
    version_text = tk.StringVar(value='内置版本：' + format_version_summary(bundled_meta))
    tk.Label(panel, textvariable=version_text, wraplength=ui.px(window, 410), justify='left',
             bg=colors['surface'], fg=colors['ink_dim'], font=ui.font(8)).pack(anchor='w', pady=(0, 8))

    status = tk.StringVar()
    active = {'folder': None, 'state': None, 'closed': False, 'syncing': False}
    board = None

    def current_folder():
        if active['folder'] is None or active['state'] is None:
            raise ValueError('请先点击「安装 / 更新到最新版」。')
        return active['folder']

    def current_exe():
        return current_folder() / ('ccam.exe' if WINDOWS else 'ccam')

    def current_env():
        return environment(current_folder())

    def schedule_ui(callback):
        if active['closed']:
            return
        try:
            if window.winfo_exists():
                window.after(0, callback)
        except tk.TclError:
            pass

    def apply_active(folder, state, note=None):
        active['folder'] = folder
        active['state'] = state
        exe = folder / ('ccam.exe' if WINDOWS else 'ccam')
        ver_out = subprocess.check_output(
            [exe, 'version'],
            env=environment(folder),
            text=True,
            timeout=8,
            creationflags=subprocess.CREATE_NO_WINDOW if WINDOWS else 0,
        ).strip()
        version_text.set('当前版本：' + format_version_summary(state))
        status.set(note or (ver_out + ' 已就绪。首次使用请添加账号。'))
        for widget in actions:
            widget.configure(state='normal')

    def stop_board():
        if board and board.poll() is None:
            board.terminate()
            try:
                board.wait(timeout=3)
            except subprocess.TimeoutExpired:
                board.kill()
                board.wait()

    def close():
        active['closed'] = True
        stop_board()
        window.destroy()

    def remove():
        from tkinter import messagebox
        folder = current_folder()
        state = active['state']
        if not messagebox.askokcancel('移除本地工具', '只移除当前版本的工具文件。保留账号、登录和单独安装的切换器。', parent=window):
            return
        stop_board()
        paths = [folder / name for name in state['files']]
        for path in paths:
            if path.exists():
                path.unlink()
        for directory in sorted({d for path in paths for d in path.parents if folder in d.parents},
                                key=lambda d: len(d.parts), reverse=True):
            if directory.exists() and not any(directory.iterdir()):
                directory.rmdir()
        if folder.exists() and not any(folder.iterdir()):
            folder.rmdir()
        state_file = dest / ACTIVE_STATE
        if state_file.is_file():
            try:
                stored = json.loads(state_file.read_text(encoding='utf-8'))
                if stored.get('folder') == state.get('folder'):
                    state_file.unlink()
            except (OSError, ValueError):
                pass
        active['folder'] = None
        active['state'] = None
        for widget in actions:
            widget.configure(state='disabled')
        version_text.set('内置版本：' + format_version_summary(bundled_meta))
        status.set('已移除本地工具。账号及原有配置均已保留。')

    def setup_latest():
        if active['syncing']:
            return
        # Step 1: Ensure the updated bundled latest is immediately ready offline.
        offline = sync_latest(dest, data, check_online=False)
        apply_active(offline['folder'], offline['state'], '已就绪，正在核对 GitHub 上游最新版本…')
        active['syncing'] = True
        primary_btn.configure(state='disabled')

        def worker():
            try:
                res = sync_latest(
                    dest,
                    data,
                    check_online=True,
                    progress=lambda msg: schedule_ui(lambda m=msg: status.set(m)),
                )
            except Exception as exc:
                def on_fail(err=str(exc)):
                    active['syncing'] = False
                    primary_btn.configure(state='normal')
                    status.set('在线检查失败，当前已使用内置最新版本。' + err[:90])
                schedule_ui(on_fail)
                return

            def on_done():
                active['syncing'] = False
                primary_btn.configure(state='normal')
                if res['upgraded']:
                    note = '已更新到上游最新：' + '、'.join(res['upgraded']) + '。'
                elif res['online_errors']:
                    note = '在线检查未完成，已使用内置最新版本（' + format_version_summary(res['state']) + '）。'
                else:
                    note = '已是最新版本：' + format_version_summary(res['state']) + '。'
                try:
                    apply_active(res['folder'], res['state'], note)
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    status.set('更新后校验失败：' + str(exc)[:100])
            schedule_ui(on_done)

        Thread(target=worker, daemon=True).start()

    def launch(args, console=False):
        folder = current_folder()
        env = current_env()
        if console and MACOS:
            import macos_support
            macos_support.open_in_terminal([str(a) for a in args], cwd=Path.home(), env=env, title='AURELIS-ccam')
            return None
        if console and not WINDOWS:
            from linux_apps import terminal_override
            terminal = shutil.which('x-terminal-emulator') or shutil.which('xterm')
            if not terminal:
                raise ValueError('未找到终端，请安装 x-terminal-emulator。')
            args = [*(terminal_override() or [terminal, '-e']), *args]
        return subprocess.Popen(args, env=env, cwd=Path.home() if console else folder,
                                creationflags=subprocess.CREATE_NEW_CONSOLE if WINDOWS and console else 0)

    def open_board():
        nonlocal board
        if board and board.poll() is None:
            import webbrowser
            webbrowser.open('http://127.0.0.1:47321')
            return
        folder = current_folder()
        board = launch([sys.executable, '-I', '-B', folder / 'ccam-board/server.py', '--open-browser'])
        status.set('看板仅在本机运行。关闭此窗口会停止看板。')

        def check():
            if not active['closed'] and board and board.poll() is not None:
                status.set('看板已退出，请检查本机端口 47321 是否被占用。')
        window.after(1200, check)

    def switcher():
        folder = current_folder()
        if MACOS:
            from tkinter import messagebox
            import macos_support
            app_bundle = Path('/Applications/Claude切换器.app')
            if app_bundle.exists():
                subprocess.Popen(['open', '-a', str(app_bundle)], cwd=Path.home())
                status.set('已启动 /Applications/Claude切换器.app。')
                return
            kit_dir = folder / 'claude-switcher'
            messagebox.showinfo(
                '安装 Claude 切换器 (macOS)',
                '即将打开最新 macOS Claude 切换器目录（AGPL-3.0-only）。\n请先阅读 README.md，再双击 installer/安装.command 安装到「应用程序」。',
                parent=window,
            )
            macos_support.open_path(kit_dir)
            status.set('已打开 macOS 切换器安装目录。')
            return
        if WINDOWS:
            from tkinter import messagebox
            source = folder / 'claude-switcher/windows'
            win_info = windows_switcher_status()
            if win_info['installed']:
                shell = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
                target_ui = win_info['ui_script'] or (source / 'SwitcherUI.ps1')
                launch([shell, '-NoProfile', '-STA', '-File', target_ui])
                inst_ver = win_info['installed_version']
                target_ver = active['state'].get('switcher_base_version', '0.0.0')
                if not inst_ver or parse_semver(inst_ver) < parse_semver(target_ver):
                    status.set(f'已启动已安装切换器（{inst_ver or "旧版"}）；可在窗口内点「一键更新」或打开工具目录运行新版 install.ps1 升级到 {target_ver}。')
            else:
                messagebox.showinfo(
                    '安装切换器',
                    '即将打开最新切换器目录（AGPL-3.0-only）。请先阅读 README.md。\n单独安装需管理员权限，会调整时区、网络和后台任务。',
                    parent=window,
                )
                os.startfile(source)
            return
        proc = launch(linux_switcher_command(folder))

        def check_switcher():
            if not active['closed'] and proc and proc.poll() not in (None, 0):
                status.set('无法启动切换器，请检查 GTK 3 和 Python GI 是否已安装。')
        window.after(1000, check_switcher)

    def open_folder():
        target = active['folder'] if active['folder'] and active['folder'].exists() else dest
        target.mkdir(parents=True, exist_ok=True)
        if WINDOWS:
            os.startfile(target)
        elif MACOS:
            import macos_support
            macos_support.open_path(target)
        else:
            subprocess.Popen(['xdg-open', target], cwd=Path.home())

    def button(text, action, primary=False):
        def invoke():
            try:
                if not primary and action != open_folder:
                    verify_manifest(current_folder(), active['state']['files'])
                action()
            except (OSError, ValueError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
                status.set('操作失败，请检查文件和权限。' + str(exc)[:120])
        widget = ui.make_ttk_button(panel, text, invoke, variant='primary' if primary else 'secondary')
        widget.pack(fill='x', pady=3)
        return widget

    primary_btn = button('安装 / 更新到最新版', setup_latest, True)
    actions = [
        button('添加官方账号', lambda: launch([current_exe(), 'add'], True)),
        button('启动 Claude Code', lambda: launch([current_exe(), 'run'], True)),
        button('打开 ccam 终端看板', lambda: launch([current_exe()], True)),
        button('打开网页额度看板', open_board),
        button('桌面切换器' if WINDOWS else '打开 Claude 切换器', switcher),
        button('打开工具目录', open_folder),
        button('移除本地工具', remove),
    ]
    for widget in actions:
        widget.configure(state='disabled')
    status.set('包含最新 ccam、Claude 切换器与额度看板，安装/更新自动核对 GitHub 最新版本。')
    tk.Label(panel, textvariable=status, wraplength=ui.px(window, 410), justify='left',
             bg=colors['surface'], fg=colors['ink_sub'], font=ui.font(9)).pack(anchor='w', pady=7)

    # Auto-activate newest verified installation; seamlessly upgrade older installed versions.
    try:
        resolved_folder, resolved_state = resolve_active(dest, data)
        if resolved_folder and resolved_state:
            apply_active(resolved_folder, resolved_state)
        elif dest.is_dir() and any(dest.iterdir()):
            upgraded = sync_latest(dest, data, check_online=False)
            apply_active(
                upgraded['folder'],
                upgraded['state'],
                '已自动升级到最新内置版本：' + format_version_summary(upgraded['state']) + '。',
            )
    except (OSError, ValueError, subprocess.SubprocessError):
        actions[-2].configure(state='normal')
        status.set('文件校验失败。请打开工具目录，将该版本目录移走后重新安装。')

    # Quiet background upstream check so the user immediately sees if an even newer release exists.
    def background_probe():
        try:
            report = check_latest(data, installed_state=active['state'])
        except Exception:
            return
        if not report.get('has_update'):
            return
        parts = []
        if (report.get('ccam') or {}).get('has_update'):
            parts.append('ccam ' + report['ccam']['latest'])
        if (report.get('switcher') or {}).get('has_update'):
            parts.append('Claude 切换器 ' + report['switcher']['latest'])
        if parts:
            hint = '发现上游新版：' + '、'.join(parts) + '，点击「安装 / 更新到最新版」即可升级。'
            schedule_ui(lambda h=hint: None if active['syncing'] else status.set(h))

    Thread(target=background_probe, daemon=True).start()

    window.protocol('WM_DELETE_WINDOW', close)
    window.bind('<Escape>', lambda event: close())
    ui.center_window(window)
