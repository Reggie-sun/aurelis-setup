"""AURELIS-managed Mihomo core engine for Windows & Linux (zero third-party GUI required)."""
from __future__ import annotations

from contextlib import closing
import csv
import gzip
import hashlib
import http.client
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

_STDLIB_URLOPEN = urlopen
import zipfile

import egress_clients as ec
import egress_profile as ep

MANAGED_CORE_ID = 'aurelis-mihomo'
MIHOMO_VERSION = 'v1.19.21'
MIHOMO_RELEASES_URL = f'https://github.com/MetaCubeX/mihomo/releases/tag/{MIHOMO_VERSION}'
TRUSTED_DOWNLOAD_HOSTS = frozenset({
    'aurelisapi.com',
    'github.com',
    'release-assets.githubusercontent.com',
    'objects.githubusercontent.com',
})
PINNED_MIHOMO_ASSETS = {
    ('windows', 'x86_64'): {
        'filename': f'mihomo-windows-amd64-compatible-{MIHOMO_VERSION}.zip',
        'sha256': 'fa69c639504f47dafaf300dbdb63ce93f0387b73b5ec08f08c8ee4edc8df4787',
        'size': 12991599,
    },
    ('linux', 'x86_64'): {
        'filename': f'mihomo-linux-amd64-compatible-{MIHOMO_VERSION}.gz',
        'sha256': '1558a817b0dc9938fd8162e041558b4f252c68b2dea64c30d34562feb0a0bc42',
        'size': 13375273,
    },
    ('linux', 'aarch64'): {
        'filename': f'mihomo-linux-arm64-{MIHOMO_VERSION}.gz',
        'sha256': 'e859609f136b87764b6cba53a9bb6c84086d63ce1bf232cf0697f84b28e43a22',
        'size': 11971100,
    },
    ('darwin', 'aarch64'): {
        'filename': f'mihomo-darwin-arm64-{MIHOMO_VERSION}.gz',
        'sha256': '044dc61263cd810436862e19e6616fbacf7106c666ccc805ce8f0f6fbd0e178b',
        'size': 11696683,
    },
    ('darwin', 'x86_64'): {
        'filename': f'mihomo-darwin-amd64-compatible-{MIHOMO_VERSION}.gz',
        'sha256': '0dfca885eb27c25812faa4acca2279d2d7223c9a6c51070245a4b9aba002107e',
        'size': 12792798,
    },
}
_SPAWNED_PROCS: dict[int, subprocess.Popen] = {}


def pinned_mihomo_asset(*, os_name: str | None = None, machine: str | None = None, sys_platform: str | None = None) -> dict | None:
    """Return pinned official Mihomo asset metadata (aurelisapi.com primary + GitHub fallback + SHA-256)."""
    if _is_windows(os_name):
        plat = 'windows'
    elif (sys_platform or sys.platform) == 'darwin':
        plat = 'darwin'
    else:
        plat = 'linux'
    raw_arch = (machine or platform.machine()).lower()
    arch = 'x86_64' if raw_arch in ('x86_64', 'amd64') else ('aarch64' if raw_arch in ('aarch64', 'arm64') else raw_arch)
    base = PINNED_MIHOMO_ASSETS.get((plat, arch))
    if not base:
        return None
    fn = base['filename']
    return {
        'version': MIHOMO_VERSION,
        'filename': fn,
        'sha256': base['sha256'],
        'size': base['size'],
        'urls': (
            f'https://aurelisapi.com/downloads/egress/{MIHOMO_VERSION}/{fn}',
            f'https://github.com/MetaCubeX/mihomo/releases/download/{MIHOMO_VERSION}/{fn}',
        ),
    }


def _is_windows(os_name: str | None = None) -> bool:
    return (os_name or os.name) == 'nt'


def _windows_system32_dir(env: dict[str, str] | None = None) -> str:
    src = env if env is not None else os.environ
    raw = str(ec._win_env_get(src, 'SystemRoot') or ec._win_env_get(src, 'WINDIR') or r'C:\Windows').strip().rstrip('\\/')
    if not re.fullmatch(r'[A-Za-z]:\\[^<>:"/|?*]+', raw):
        raw = r'C:\Windows'
    return rf'{raw}\System32'


def _win_sys32_exe(name: str, env: dict[str, str] | None = None) -> str:
    return rf'{_windows_system32_dir(env)}\{name}'


def _win_no_window_kwargs(*, os_name: str | None = None) -> dict[str, int]:
    if not _is_windows(os_name):
        return {}
    return {'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0)}


def _clean_env() -> dict[str, str]:
    return {
        name: value for name, value in os.environ.items()
        if not name.upper().startswith(('AURELIS_', 'NPM_CONFIG_'))
        and not name.upper().endswith(('_API_KEY', '_ACCESS_TOKEN', '_AUTH_TOKEN'))
    }


def managed_core_root(
    home: Path | None = None,
    *,
    env: dict[str, str] | None = None,
    os_name: str | None = None,
) -> Path:
    home = home or Path.home()
    env = env if env is not None else os.environ
    if _is_windows(os_name):
        local = Path(ec._win_env_get(env, 'LOCALAPPDATA') or home / 'AppData/Local')
        return local / 'AURELIS/Egress/core'
    xdg = env.get('XDG_DATA_HOME')
    base = Path(xdg) if xdg and Path(xdg).is_absolute() else home / '.local/share'
    return base / 'aurelis-egress/core'


def managed_binary_path(
    home: Path | None = None,
    *,
    env: dict[str, str] | None = None,
    os_name: str | None = None,
) -> Path:
    name = 'mihomo.exe' if _is_windows(os_name) else 'mihomo'
    return managed_core_root(home, env=env, os_name=os_name) / name


def detect_mihomo_binary(
    home: Path | None = None,
    *,
    env: dict[str, str] | None = None,
    os_name: str | None = None,
    explicit: Path | str | None = None,
) -> Path | None:
    """Locate AURELIS-managed or system-available Mihomo core binary."""
    home = home or Path.home()
    env = env if env is not None else os.environ

    def _usable(path: Path) -> bool:
        if not path.is_file():
            return False
        if _is_windows(os_name):
            return True
        return os.access(path, os.X_OK)

    if explicit:
        cand = Path(explicit)
        if _usable(cand):
            return cand

    private_bin = managed_binary_path(home, env=env, os_name=os_name)
    if _usable(private_bin):
        return private_bin

    if _is_windows(os_name):
        local = Path(ec._win_env_get(env, 'LOCALAPPDATA') or home / 'AppData/Local')
        roots = [local / 'Programs', local]
        for key in ('ProgramFiles', 'ProgramFiles(x86)'):
            if val := ec._win_env_get(env, key):
                roots.append(Path(val))
        for root in roots:
            for rel in (
                'AURELIS/mihomo.exe',
                'Clash Verge/verge-mihomo.exe',
                'Clash Verge Rev/verge-mihomo.exe',
                'FlClash/FlClashCore.exe',
            ):
                cand = root / rel
                if _usable(cand):
                    return cand
        win_path = ec._win_env_get(env, 'PATH')
        for name in ('mihomo.exe', 'verge-mihomo.exe'):
            if hit := ec._safe_win_which(name, win_path):
                return hit
        return None

    extra_darwin = (
        '/opt/homebrew/bin/mihomo',
        '/Applications/Clash Verge.app/Contents/MacOS/verge-mihomo',
        '/Applications/FlClash.app/Contents/MacOS/FlClashCore',
    ) if sys.platform == 'darwin' else ()
    for raw in (
        *extra_darwin,
        '/usr/bin/mihomo',
        '/usr/local/bin/mihomo',
        '/usr/bin/verge-mihomo',
        '/opt/codex-egress/mihomo',
        str(home / '.local/bin/mihomo'),
    ):
        cand = Path(raw)
        if _usable(cand):
            return cand
    for name in ('mihomo', 'verge-mihomo', 'clash-meta'):
        if hit := shutil.which(name, path=env.get('PATH')):
            return Path(hit)
    return None


def _verify_binary_executes(binary: Path, *, os_name: str | None = None) -> bool:
    try:
        res = subprocess.run(
            [str(binary), '-v'],
            capture_output=True,
            text=True,
            timeout=10,
            env=_clean_env(),
            check=False,
            **_win_no_window_kwargs(os_name=os_name),
        )
        return res.returncode == 0 and ('mihomo' in (res.stdout + res.stderr).lower() or 'meta' in (res.stdout + res.stderr).lower())
    except (OSError, subprocess.TimeoutExpired):
        return False


def install_mihomo_binary(
    *,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    os_name: str | None = None,
    machine: str | None = None,
    source_binary: Path | str | None = None,
    download_url: str | None = None,
    expected_sha256: str | None = None,
    verify_exec: bool = True,
) -> Path:
    """Install a SHA-256 verified Mihomo core binary into AURELIS's private user core directory."""
    target = managed_binary_path(home, env=env, os_name=os_name)
    target.parent.mkdir(parents=True, exist_ok=True)
    if not _is_windows(os_name):
        os.chmod(target.parent, 0o700)

    urls: list[str] = []
    if source_binary is None:
        if download_url:
            urls = [download_url]
        else:
            pinned = pinned_mihomo_asset(os_name=os_name, machine=machine)
            if not pinned:
                raise ValueError('当前系统架构暂未配置托管 Mihomo 内核。')
            urls = list(pinned['urls'])
            expected_sha256 = expected_sha256 or pinned['sha256']

    with tempfile.TemporaryDirectory(dir=target.parent, prefix='.mihomo-stage-') as td:
        stage_dir = Path(td)
        staged = stage_dir / target.name

        if source_binary is not None:
            src = Path(source_binary).resolve()
            if not src.is_file():
                raise FileNotFoundError(f'Mihomo binary not found: {src}')
            if expected_sha256:
                actual = hashlib.sha256(src.read_bytes()).hexdigest()
                if actual != expected_sha256.lower():
                    raise ValueError('Mihomo 二进制 SHA-256 校验失败。')
            shutil.copy2(src, staged)
        elif urls:
            if not expected_sha256 or len(expected_sha256.strip()) != 64:
                raise ValueError('在线下载 Mihomo 内核必须提供有效的 SHA-256 校验值。')
            raw_archive = stage_dir / 'download.bin'
            chosen_path = ''
            last_err: Exception | None = None
            for cand_url in urls:
                parsed = urlsplit(cand_url)
                if parsed.scheme != 'https' or parsed.hostname not in TRUSTED_DOWNLOAD_HOSTS:
                    raise ValueError('不受信任的 Mihomo 下载来源。')
                digest = hashlib.sha256()
                size = 0
                limit = 64 * 1024 * 1024
                try:
                    req = Request(cand_url, headers={'User-Agent': 'AURELIS-Setup/1.3'})
                    if urlopen is _STDLIB_URLOPEN:
                        from engine import tls_context
                        opened = urlopen(req, timeout=60, context=tls_context())
                    else:
                        opened = urlopen(req, timeout=60)
                    with closing(opened) as resp, raw_archive.open('wb') as out:
                        final = urlsplit(resp.geturl())
                        if final.scheme != 'https' or final.hostname not in TRUSTED_DOWNLOAD_HOSTS:
                            raise ValueError('Mihomo 下载重定向到不受信任主机。')
                        while chunk := resp.read(65536):
                            size += len(chunk)
                            if size > limit:
                                raise ValueError('Mihomo 下载体积超出上限。')
                            digest.update(chunk)
                            out.write(chunk)
                except ValueError:
                    raise
                except Exception as exc:
                    last_err = exc
                    continue
                if digest.hexdigest() != expected_sha256.lower():
                    raise ValueError('Mihomo 下载文件 SHA-256 校验失败。')
                chosen_path = parsed.path.lower()
                last_err = None
                break
            if last_err is not None or not chosen_path:
                raise ValueError(f'无法下载 Mihomo 内核：{last_err}')

            if chosen_path.endswith('.zip'):
                with zipfile.ZipFile(raw_archive) as zf:
                    members = [m for m in zf.namelist() if not m.endswith('/') and '..' not in Path(m).parts]
                    picked = next((m for m in members if m.lower().endswith('.exe' if _is_windows(os_name) else '')), None)
                    if not picked:
                        raise ValueError('压缩包内未找到 Mihomo 可执行文件。')
                    staged.write_bytes(zf.read(picked))
            elif chosen_path.endswith('.gz'):
                with gzip.open(raw_archive, 'rb') as gz, staged.open('wb') as out:
                    shutil.copyfileobj(gz, out)
            else:
                raw_archive.replace(staged)
        else:
            raise ValueError('需要提供本地 Mihomo 二进制或受校验的 HTTPS 下载地址。')

        if not _is_windows(os_name):
            os.chmod(staged, 0o700)
        if verify_exec and not _verify_binary_executes(staged, os_name=os_name):
            raise ValueError('Mihomo 内核自检未通过。')
        os.replace(staged, target)
    return target


def validate_mihomo_config(
    binary: Path,
    runtime_dir: Path,
    config_path: Path,
    *,
    os_name: str | None = None,
) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            [str(binary), '-d', str(runtime_dir), '-t', '-f', str(config_path)],
            capture_output=True,
            text=True,
            timeout=15,
            env=_clean_env(),
            check=False,
            **_win_no_window_kwargs(os_name=os_name),
        )
        if proc.returncode == 0:
            return True, 'ok'
        detail = (proc.stderr or proc.stdout or '').strip().splitlines()
        return False, detail[-1][:200] if detail else 'mihomo -t failed'
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)


def _port_open(port: int, timeout: float = 0.25) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        return sock.connect_ex(('127.0.0.1', int(port))) == 0
    except OSError:
        return False
    finally:
        sock.close()


def _controller_get(ctrl_port: int, ctrl_secret: str, path: str, *, timeout: float = 1.5) -> dict | None:
    conn = http.client.HTTPConnection('127.0.0.1', int(ctrl_port), timeout=timeout)
    headers = {'Authorization': f'Bearer {ctrl_secret}'} if ctrl_secret else {}
    try:
        conn.request('GET', path, headers=headers)
        res = conn.getresponse()
        if res.status != 200:
            return None
        return json.loads(res.read(262144).decode('utf-8'))
    except (OSError, http.client.HTTPException, ValueError):
        return None
    finally:
        conn.close()


def _controller_put(
    ctrl_port: int,
    ctrl_secret: str,
    path: str,
    body: dict,
    *,
    timeout: float = 3.0,
) -> tuple[bool, int, str]:
    conn = http.client.HTTPConnection('127.0.0.1', int(ctrl_port), timeout=timeout)
    payload = json.dumps(body, ensure_ascii=False).encode('utf-8')
    headers = {'Content-Type': 'application/json'}
    if ctrl_secret:
        headers['Authorization'] = f'Bearer {ctrl_secret}'
    try:
        conn.request('PUT', path, body=payload, headers=headers)
        res = conn.getresponse()
        raw = res.read(4096).decode('utf-8', errors='replace').strip()
        return (200 <= res.status < 300), res.status, raw[:200]
    except (OSError, http.client.HTTPException, ValueError) as exc:
        return False, 0, str(exc)[:200]
    finally:
        conn.close()


def query_core_health(
    ctrl_port: int,
    ctrl_secret: str,
    *,
    browser_port: int | None = None,
    mixed_port: int | None = None,
    timeout: float = 1.5,
) -> dict:
    """Query the live managed Mihomo local REST controller for status and active fixed node."""
    ver_doc = _controller_get(ctrl_port, ctrl_secret, '/version', timeout=timeout)
    browser_open = _port_open(browser_port) if browser_port else False
    mixed_open = _port_open(mixed_port) if mixed_port else False
    if not isinstance(ver_doc, dict):
        return {
            'running': False,
            'version': None,
            'active_fixed_node': None,
            'browser_port_open': browser_open,
            'mixed_port_open': mixed_open,
        }
    active_node = None
    group_doc = _controller_get(ctrl_port, ctrl_secret, f'/proxies/{quote(ep.FIXED_GROUP, safe="")}', timeout=timeout)
    if isinstance(group_doc, dict) and isinstance(group_doc.get('now'), str):
        active_node = group_doc['now']
    return {
        'running': True,
        'version': str(ver_doc.get('version') or 'unknown'),
        'active_fixed_node': active_node,
        'browser_port_open': browser_open,
        'mixed_port_open': mixed_open,
    }


def _pid_is_managed_mihomo(
    pid: int,
    runtime_dir: Path,
    *,
    os_name: str | None = None,
    sys_platform: str | None = None,
) -> bool:
    if not isinstance(pid, int) or pid <= 1:
        return False
    if _is_windows(os_name):
        try:
            res = subprocess.run(
                [_win_sys32_exe('tasklist.exe'), '/FI', f'PID eq {pid}', '/FO', 'CSV', '/NH'],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                **_win_no_window_kwargs(os_name=os_name),
            )
            return res.returncode == 0 and f'"{pid}"' in res.stdout and 'mihomo' in res.stdout.lower()
        except OSError:
            return False
    platform_name = sys_platform if sys_platform is not None else sys.platform
    if platform_name == 'darwin' or not Path('/proc').is_dir():
        try:
            res = subprocess.run(
                ['/bin/ps', '-p', str(pid), '-o', 'command='],
                capture_output=True,
                text=True,
                timeout=5,
                env=_clean_env(),
                check=False,
            )
            return res.returncode == 0 and str(runtime_dir) in res.stdout and 'mihomo' in res.stdout.lower()
        except (OSError, subprocess.TimeoutExpired):
            return False
    proc_cmd = Path(f'/proc/{pid}/cmdline')
    if not proc_cmd.is_file():
        return False
    try:
        raw = proc_cmd.read_bytes().replace(b'\x00', b' ').decode('utf-8', errors='replace')
    except OSError:
        return False
    return str(runtime_dir) in raw and 'mihomo' in raw.lower()


def _read_core_secret(runtime_dir: Path) -> str:
    secret_path = runtime_dir / 'core.secret'
    if not secret_path.is_file():
        return ''
    try:
        return secret_path.read_text(encoding='utf-8').strip()
    except OSError:
        return ''


def stop_managed_core(state_dir: Path, *, os_name: str | None = None) -> dict:
    """Safely stop only the AURELIS-managed Mihomo process tracked by core_pid.json."""
    runtime_dir = state_dir / 'runtime'
    pid_file = runtime_dir / 'core_pid.json'
    if not pid_file.is_file():
        return {'stopped': False, 'was_running': False}
    try:
        meta = json.loads(pid_file.read_text(encoding='utf-8'))
        pid = int(meta.get('pid') or 0)
    except (OSError, ValueError):
        pid_file.unlink(missing_ok=True)
        return {'stopped': False, 'was_running': False}

    was_running = _pid_is_managed_mihomo(pid, runtime_dir, os_name=os_name)
    proc = _SPAWNED_PROCS.pop(pid, None)
    if was_running:
        if _is_windows(os_name):
            subprocess.run(
                [_win_sys32_exe('taskkill.exe'), '/PID', str(pid), '/F'],
                capture_output=True,
                timeout=8,
                check=False,
                **_win_no_window_kwargs(os_name=os_name),
            )
            if proc is not None:
                try:
                    proc.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        else:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                if proc is not None and proc.poll() is not None:
                    break
                try:
                    reaped, _ = os.waitpid(pid, os.WNOHANG)
                    if reaped == pid:
                        break
                except ChildProcessError:
                    pass
                if not _pid_is_managed_mihomo(pid, runtime_dir, os_name=os_name):
                    break
                time.sleep(0.1)
            if _pid_is_managed_mihomo(pid, runtime_dir, os_name=os_name):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                if proc is not None:
                    try:
                        proc.wait(timeout=2)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                else:
                    try:
                        os.waitpid(pid, os.WNOHANG)
                    except ChildProcessError:
                        pass
    elif proc is not None:
        try:
            proc.poll()
        except OSError:
            pass
    pid_file.unlink(missing_ok=True)
    return {'stopped': was_running, 'was_running': was_running, 'pid': pid}


def _disabled_os_proxy_snapshot(*, os_name: str | None = None, sys_platform: str | None = None) -> dict:
    """Return a clean non-proxy OS snapshot used when avoiding saving an AURELIS loopback port."""
    if _is_windows(os_name):
        return {
            'ProxyEnable': {'exists': True, 'value': 0, 'kind': 4},
            'ProxyServer': {'exists': False},
            'ProxyOverride': {'exists': False},
        }
    if (sys_platform or sys.platform) == 'darwin':
        import macos_support
        return macos_support.disabled_macos_proxy_snapshot()
    return {'mode': "'none'"}


def is_aurelis_proxy_snapshot(
    snapshot: dict | None,
    managed_ports: set[int] | None = None,
    *,
    os_name: str | None = None,
    sys_platform: str | None = None,
) -> bool:
    """Return True if a stored OS proxy snapshot points to an AURELIS-managed loopback port."""
    if not isinstance(snapshot, dict) or not snapshot:
        return False
    ports = {int(p) for p in (managed_ports or set()) if p}
    ports.add(int(ep.DEFAULT_MANAGED_MIXED_PORT))
    ports.add(int(ep.DEFAULT_MANAGED_BROWSER_PORT))
    if _is_windows(os_name):
        enable_rec = snapshot.get('ProxyEnable') or {}
        if not enable_rec.get('exists') or not enable_rec.get('value'):
            return False
        srv_rec = snapshot.get('ProxyServer') or {}
        if not srv_rec.get('exists'):
            return False
        host, port = _parse_win_proxy_server(str(srv_rec.get('value') or ''))
        return host in ('127.0.0.1', 'localhost', '::1') and port in ports
    if (sys_platform or sys.platform) == 'darwin' and 'services' in snapshot:
        import macos_support
        return macos_support.is_aurelis_macos_proxy_snapshot(snapshot, ports)
    mode = str(snapshot.get('mode') or '').strip("'\"")
    if mode != 'manual':
        return False
    host = str(snapshot.get('http_host') or '').strip("'\"")
    try:
        port = int(str(snapshot.get('http_port') or '').strip("'\""))
    except ValueError:
        port = None
    return host in ('127.0.0.1', 'localhost', '::1') and port in ports


def sanitize_os_proxy_snapshot(
    snapshot: dict | None,
    managed_ports: set[int] | None = None,
    *,
    os_name: str | None = None,
) -> dict | None:
    """Never retain an AURELIS-managed loopback proxy as the user's pre-AURELIS snapshot."""
    if not isinstance(snapshot, dict) or not snapshot:
        return None
    if is_aurelis_proxy_snapshot(snapshot, managed_ports, os_name=os_name):
        return _disabled_os_proxy_snapshot(os_name=os_name)
    return dict(snapshot)


def apply_os_system_proxy(
    mixed_port: int,
    bypass_hosts: list[str] | None = None,
    *,
    previous_snapshot: dict | None = None,
    forbidden_snapshot_ports: set[int] | None = None,
    os_name: str | None = None,
    runner=None,
) -> dict:
    """Enable non-admin user-level OS system proxy pointing to managed Mihomo mixed_port."""
    bypass = list(bypass_hosts or ['aurelisapi.com'])
    if 'aurelisapi.com' not in bypass:
        bypass.insert(0, 'aurelisapi.com')
    forbidden = {int(p) for p in (forbidden_snapshot_ports or set()) if p}
    forbidden.add(int(mixed_port))

    if _is_windows(os_name):
        if os.name != 'nt':
            return {'applied': False, 'platform': 'windows', 'snapshot': sanitize_os_proxy_snapshot(previous_snapshot, forbidden, os_name=os_name)}
        import ctypes
        import winreg

        key_path = r'Software\Microsoft\Windows\CurrentVersion\Internet Settings'
        snapshot = sanitize_os_proxy_snapshot(previous_snapshot, forbidden, os_name=os_name) or {}
        override_entries = ['localhost', '127.0.0.1', '[::1]', '10.*', '172.16.*', '192.168.*', '*.local']
        for host in bypass:
            for item in (host, f'*.{host}'):
                if item not in override_entries:
                    override_entries.append(item)
        override_entries.append('<local>')
        proxy_server = f'127.0.0.1:{int(mixed_port)}'
        proxy_override = ';'.join(override_entries)

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as handle:
            if not snapshot:
                captured = {}
                for name in ('ProxyEnable', 'ProxyServer', 'ProxyOverride'):
                    try:
                        val, kind = winreg.QueryValueEx(handle, name)
                        captured[name] = {'exists': True, 'value': val, 'kind': kind}
                    except FileNotFoundError:
                        captured[name] = {'exists': False}
                snapshot = sanitize_os_proxy_snapshot(captured, forbidden, os_name=os_name) or _disabled_os_proxy_snapshot(os_name=os_name)
            winreg.SetValueEx(handle, 'ProxyEnable', 0, winreg.REG_DWORD, 1)
            winreg.SetValueEx(handle, 'ProxyServer', 0, winreg.REG_SZ, proxy_server)
            winreg.SetValueEx(handle, 'ProxyOverride', 0, winreg.REG_SZ, proxy_override)
        try:
            wininet = ctypes.WinDLL('wininet', use_last_error=True)
            wininet.InternetSetOptionW(0, 39, 0, 0)  # INTERNET_OPTION_SETTINGS_CHANGED
            wininet.InternetSetOptionW(0, 37, 0, 0)  # INTERNET_OPTION_REFRESH
        except OSError:
            pass
        return {'applied': True, 'platform': 'windows', 'proxy_server': proxy_server, 'snapshot': snapshot}

    if not _is_windows(os_name) and sys.platform == 'darwin':
        import macos_support
        return macos_support.apply_macos_system_proxy(
            mixed_port, bypass,
            previous_snapshot=previous_snapshot,
            forbidden_snapshot_ports=forbidden,
            runner=runner,
        )

    gsettings = shutil.which('gsettings')
    if not gsettings:
        return {'applied': False, 'platform': 'linux', 'snapshot': sanitize_os_proxy_snapshot(previous_snapshot, forbidden, os_name=os_name)}
    run_cmd = runner or subprocess.run

    def _get(schema: str, key: str) -> str | None:
        res = run_cmd([gsettings, 'get', schema, key], capture_output=True, text=True, check=False)
        return res.stdout.strip() if res.returncode == 0 else None

    snapshot = sanitize_os_proxy_snapshot(previous_snapshot, forbidden, os_name=os_name) or {}
    if not snapshot:
        captured = {
            'mode': _get('org.gnome.system.proxy', 'mode'),
            'http_host': _get('org.gnome.system.proxy.http', 'host'),
            'http_port': _get('org.gnome.system.proxy.http', 'port'),
            'https_host': _get('org.gnome.system.proxy.https', 'host'),
            'https_port': _get('org.gnome.system.proxy.https', 'port'),
            'ignore_hosts': _get('org.gnome.system.proxy', 'ignore-hosts'),
        }
        snapshot = sanitize_os_proxy_snapshot(captured, forbidden, os_name=os_name) or _disabled_os_proxy_snapshot(os_name=os_name)
    ignore_list = ['localhost', '127.0.0.0/8', '::1', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16']
    for host in bypass:
        for item in (host, f'*.{host}'):
            if item not in ignore_list:
                ignore_list.append(item)
    ignore_gvariant = '[' + ', '.join(f"'{h}'" for h in ignore_list) + ']'
    cmds = (
        [gsettings, 'set', 'org.gnome.system.proxy', 'mode', "'manual'"],
        [gsettings, 'set', 'org.gnome.system.proxy.http', 'host', "'127.0.0.1'"],
        [gsettings, 'set', 'org.gnome.system.proxy.http', 'port', str(int(mixed_port))],
        [gsettings, 'set', 'org.gnome.system.proxy.https', 'host', "'127.0.0.1'"],
        [gsettings, 'set', 'org.gnome.system.proxy.https', 'port', str(int(mixed_port))],
        [gsettings, 'set', 'org.gnome.system.proxy', 'ignore-hosts', ignore_gvariant],
    )
    ok = True
    for cmd in cmds:
        res = run_cmd(cmd, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            ok = False
            break
    return {'applied': ok, 'platform': 'linux', 'proxy_server': f'127.0.0.1:{int(mixed_port)}', 'snapshot': snapshot}


def restore_os_system_proxy(
    proxy_record: dict | None,
    *,
    os_name: str | None = None,
    runner=None,
) -> bool:
    """Restore pre-AURELIS user-level OS system proxy if it still points to our managed port."""
    if not isinstance(proxy_record, dict) or not proxy_record.get('applied'):
        return False
    snapshot = proxy_record.get('snapshot')
    if not isinstance(snapshot, dict) or not snapshot:
        return False

    if _is_windows(os_name):
        if os.name != 'nt':
            return False
        import ctypes
        import winreg

        key_path = r'Software\Microsoft\Windows\CurrentVersion\Internet Settings'
        expected = proxy_record.get('proxy_server')
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as handle:
            try:
                cur_srv, _ = winreg.QueryValueEx(handle, 'ProxyServer')
            except FileNotFoundError:
                cur_srv = None
            if expected and cur_srv != expected:
                return False
            for name in ('ProxyEnable', 'ProxyServer', 'ProxyOverride'):
                entry = snapshot.get(name) or {}
                if entry.get('exists'):
                    winreg.SetValueEx(handle, name, 0, entry['kind'], entry['value'])
                else:
                    try:
                        winreg.DeleteValue(handle, name)
                    except FileNotFoundError:
                        pass
        try:
            wininet = ctypes.WinDLL('wininet', use_last_error=True)
            wininet.InternetSetOptionW(0, 39, 0, 0)
            wininet.InternetSetOptionW(0, 37, 0, 0)
        except OSError:
            pass
        return True

    if not _is_windows(os_name) and sys.platform == 'darwin':
        import macos_support
        return macos_support.restore_macos_system_proxy(proxy_record, runner=runner)

    gsettings = shutil.which('gsettings')
    if not gsettings:
        return False
    run_cmd = runner or subprocess.run
    restore_pairs = (
        ('org.gnome.system.proxy', 'mode', snapshot.get('mode')),
        ('org.gnome.system.proxy.http', 'host', snapshot.get('http_host')),
        ('org.gnome.system.proxy.http', 'port', snapshot.get('http_port')),
        ('org.gnome.system.proxy.https', 'host', snapshot.get('https_host')),
        ('org.gnome.system.proxy.https', 'port', snapshot.get('https_port')),
        ('org.gnome.system.proxy', 'ignore-hosts', snapshot.get('ignore_hosts')),
    )
    for schema, key, val in restore_pairs:
        if val is not None:
            run_cmd([gsettings, 'set', schema, key, str(val)], capture_output=True, text=True, check=False)
    return True


def force_restore_dead_aurelis_proxy(
    managed_ports: set[int] | None = None,
    *,
    fallback_snapshot: dict | None = None,
    os_name: str | None = None,
    runner=None,
) -> bool:
    """Safety net for uninstall/switch: if OS proxy still points at an AURELIS port, restore or disable it."""
    ports = {int(p) for p in (managed_ports or set()) if p}
    ports.add(int(ep.DEFAULT_MANAGED_MIXED_PORT))
    ports.add(int(ep.DEFAULT_MANAGED_BROWSER_PORT))
    if not _is_windows(os_name) and sys.platform == 'darwin':
        import macos_support
        affected_services = macos_support.find_aurelis_proxy_services(ports, runner=runner)
        proxy_server = None
        if not affected_services:
            cur = read_os_system_proxy(os_name=os_name, runner=runner)
            if (
                not cur.get('enabled')
                or cur.get('host') not in ('127.0.0.1', 'localhost', '::1')
                or cur.get('port') not in ports
            ):
                return False
            affected_services = macos_support.primary_network_services(runner=runner)
            proxy_server = cur.get('proxy_server')
        safe_snap = sanitize_os_proxy_snapshot(fallback_snapshot, ports, os_name=os_name) or _disabled_os_proxy_snapshot(os_name=os_name)
        return restore_os_system_proxy(
            {
                'applied': True,
                'proxy_server': proxy_server,
                'services': affected_services,
                'snapshot': safe_snap,
            },
            os_name=os_name,
            runner=runner,
        )
    cur = read_os_system_proxy(os_name=os_name, runner=runner)
    if not cur.get('enabled') or cur.get('host') not in ('127.0.0.1', 'localhost', '::1'):
        return False
    if cur.get('port') not in ports:
        return False
    safe_snap = sanitize_os_proxy_snapshot(fallback_snapshot, ports, os_name=os_name) or _disabled_os_proxy_snapshot(os_name=os_name)
    return restore_os_system_proxy(
        {
            'applied': True,
            'proxy_server': cur.get('proxy_server'),
            'snapshot': safe_snap,
        },
        os_name=os_name,
        runner=runner,
    )


_PROXY_APP_INFO = {
    'clash-verge.exe': ('Clash Verge Rev', 'clash-verge.exe'),
    'clash-verge': ('Clash Verge Rev', 'clash-verge'),
    'verge-mihomo.exe': ('Clash Verge Rev', 'clash-verge.exe'),
    'verge-mihomo': ('Clash Verge Rev', 'clash-verge'),
    'flclash.exe': ('FlClash', 'FlClash.exe'),
    'flclash': ('FlClash', 'flclash'),
    'flclashcore.exe': ('FlClash', 'FlClash.exe'),
    'v2rayn.exe': ('v2rayN', 'v2rayN.exe'),
    'xray.exe': ('v2rayN', 'v2rayN.exe'),
    'v2ray.exe': ('v2rayN', 'v2rayN.exe'),
}


def _parse_win_proxy_server(raw: str | None) -> tuple[str | None, int | None]:
    """Parse Windows ProxyServer ('127.0.0.1:7897' or 'http=127.0.0.1:7897;https=...')."""
    if not raw or not isinstance(raw, str):
        return None, None
    text = raw.strip()
    if not text:
        return None, None
    selected = text
    if '=' in text and ';' in text:
        parts: dict[str, str] = {}
        for seg in text.split(';'):
            if '=' in seg:
                k, v = seg.split('=', 1)
                parts[k.strip().lower()] = v.strip()
        selected = parts.get('http') or parts.get('https') or next(iter(parts.values()), '')
    elif '=' in text:
        selected = text.split('=', 1)[1].strip()
    selected = re.sub(r'^[A-Za-z][A-Za-z0-9+.-]*://', '', selected).strip().rstrip('/')
    if not selected:
        return None, None
    parsed = urlsplit(f'//{selected}')
    try:
        port = parsed.port
    except ValueError:
        return None, None
    host = parsed.hostname
    if not host:
        return None, None
    return host.lower(), int(port) if port is not None else None


def read_os_system_proxy(*, os_name: str | None = None, runner=None) -> dict:
    """Read current user-level OS system proxy configuration without modifying it."""
    if _is_windows(os_name):
        if os.name != 'nt':
            return {'enabled': False, 'proxy_server': None, 'host': None, 'port': None, 'proxy_override': None}
        import winreg

        key_path = r'Software\Microsoft\Windows\CurrentVersion\Internet Settings'
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ) as handle:
                def _q(name: str):
                    try:
                        val, _ = winreg.QueryValueEx(handle, name)
                        return val
                    except FileNotFoundError:
                        return None

                enable = int(_q('ProxyEnable') or 0)
                srv = _q('ProxyServer')
                override = _q('ProxyOverride')
        except OSError:
            return {'enabled': False, 'proxy_server': None, 'host': None, 'port': None, 'proxy_override': None}
        srv_str = str(srv).strip() if srv else None
        host, port = _parse_win_proxy_server(srv_str)
        return {
            'enabled': bool(enable and srv_str),
            'proxy_server': srv_str,
            'host': host,
            'port': port,
            'proxy_override': str(override) if override is not None else None,
        }

    if not _is_windows(os_name) and sys.platform == 'darwin':
        import macos_support
        return macos_support.read_macos_system_proxy(runner=runner)

    gsettings = shutil.which('gsettings')
    if not gsettings:
        return {'enabled': False, 'proxy_server': None, 'host': None, 'port': None, 'proxy_override': None}
    run_cmd = runner or subprocess.run

    def _get(schema: str, key: str) -> str:
        res = run_cmd([gsettings, 'get', schema, key], capture_output=True, text=True, check=False)
        return res.stdout.strip().strip("'") if res.returncode == 0 else ''

    mode = _get('org.gnome.system.proxy', 'mode')
    if mode != 'manual':
        return {'enabled': False, 'proxy_server': None, 'host': None, 'port': None, 'proxy_override': None}
    host = _get('org.gnome.system.proxy.http', 'host').lower() or None
    port_raw = _get('org.gnome.system.proxy.http', 'port')
    try:
        port = int(port_raw) if port_raw else None
    except ValueError:
        port = None
    srv = f'{host}:{port}' if host and port else None
    return {
        'enabled': bool(srv),
        'proxy_server': srv,
        'host': host,
        'port': port,
        'proxy_override': _get('org.gnome.system.proxy', 'ignore-hosts') or None,
    }


def _find_loopback_port_owner(port: int, *, os_name: str | None = None, runner=None) -> tuple[int | None, str | None]:
    """Identify (pid, process_name) listening on a loopback TCP port."""
    run_cmd = runner or subprocess.run
    kwargs: dict = {'capture_output': True, 'text': True, 'timeout': 6, 'check': False}
    target_port = int(port)

    if _is_windows(os_name):
        kwargs['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        try:
            res = run_cmd([_win_sys32_exe('netstat.exe'), '-ano', '-p', 'tcp'], **kwargs)
        except (OSError, subprocess.SubprocessError):
            return None, None
        pid: int | None = None
        valid_addrs = (
            f'127.0.0.1:{target_port}',
            f'0.0.0.0:{target_port}',
            f'[::1]:{target_port}',
            f'[::]:{target_port}',
        )
        for line in (getattr(res, 'stdout', '') or '').splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[0].upper() == 'TCP' and parts[3].upper() == 'LISTENING':
                if parts[1] in valid_addrs:
                    try:
                        pid = int(parts[4])
                    except ValueError:
                        continue
                    break
        if not pid or pid <= 0:
            return None, None
        try:
            tl = run_cmd([_win_sys32_exe('tasklist.exe'), '/FI', f'PID eq {pid}', '/FO', 'CSV', '/NH'], **kwargs)
        except (OSError, subprocess.SubprocessError):
            return pid, None
        for row in csv.reader((getattr(tl, 'stdout', '') or '').splitlines()):
            if row and row[0].strip() and not row[0].strip().startswith('INFO:'):
                return pid, row[0].strip()
        return pid, None

    if not _is_windows(os_name) and sys.platform == 'darwin':
        import macos_support
        return macos_support.find_loopback_port_owner_macos(target_port, runner=runner)

    ss_bin = shutil.which('ss')
    if not ss_bin:
        return None, None
    try:
        res = run_cmd([ss_bin, '-ltnp'], **kwargs)
    except (OSError, subprocess.SubprocessError):
        return None, None
    for line in (getattr(res, 'stdout', '') or '').splitlines():
        if f':{target_port} ' not in line:
            continue
        m = re.search(r'users:\(\("([^"]+)",pid=(\d+)', line)
        if m:
            return int(m.group(2)), m.group(1)
    return None, None


def detect_system_proxy_conflict(
    *,
    ignore_ports: set[int] | None = None,
    os_name: str | None = None,
    runner=None,
    proxy_reader=None,
    owner_lookup=None,
) -> dict | None:
    """Detect whether another proxy app currently owns the user's OS system proxy."""
    reader = proxy_reader or (lambda: read_os_system_proxy(os_name=os_name, runner=runner))
    cur = reader()
    if not isinstance(cur, dict) or not cur.get('enabled'):
        return None
    srv = cur.get('proxy_server')
    host = cur.get('host')
    port = cur.get('port')
    if not srv:
        return None
    if port is not None and ignore_ports and int(port) in ignore_ports:
        return None

    pid: int | None = None
    proc_name: str | None = None
    if host in ('127.0.0.1', 'localhost', '::1') and port is not None:
        lookup = owner_lookup or (lambda p: _find_loopback_port_owner(p, os_name=os_name, runner=runner))
        pid, proc_name = lookup(int(port))

    lower_name = (proc_name or '').lower()
    app_label, graceful_image = _PROXY_APP_INFO.get(
        lower_name,
        (proc_name or srv, proc_name),
    )
    return {
        'proxy_server': srv,
        'host': host,
        'port': port,
        'pid': pid,
        'process_name': proc_name,
        'graceful_image': graceful_image,
        'app_label': app_label,
        'can_graceful_close': bool(graceful_image or (pid and pid > 1)),
    }


def _disable_conflicting_autostart(
    graceful_image: str | None,
    *,
    os_name: str | None = None,
    reg_key_path: str = r'Software\Microsoft\Windows\CurrentVersion\Run',
) -> list[dict]:
    """Remove HKCU Run autostart entries matching a replaced proxy app, returning backup records."""
    if not _is_windows(os_name) or os.name != 'nt' or not graceful_image:
        return []
    import winreg

    needle = str(graceful_image).strip().lower()
    if not needle:
        return []
    removed: list[dict] = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_key_path, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as handle:
            idx = 0
            matches: list[tuple[str, object, int]] = []
            while True:
                try:
                    name, val, kind = winreg.EnumValue(handle, idx)
                    idx += 1
                except OSError:
                    break
                if name.lower().startswith('aurelis-'):
                    continue
                if isinstance(val, str) and needle in val.lower():
                    matches.append((name, val, kind))
            for name, val, kind in matches:
                try:
                    winreg.DeleteValue(handle, name)
                    removed.append({'name': name, 'value': val, 'kind': kind})
                except OSError:
                    pass
    except OSError:
        return removed
    return removed


def restore_disabled_autostarts(
    records: list[dict] | None,
    *,
    os_name: str | None = None,
    reg_key_path: str = r'Software\Microsoft\Windows\CurrentVersion\Run',
) -> int:
    """Restore previously backed-up HKCU Run autostart entries on cleanup."""
    if not _is_windows(os_name) or os.name != 'nt' or not isinstance(records, list) or not records:
        return 0
    import winreg

    restored = 0
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_key_path, 0, winreg.KEY_SET_VALUE) as handle:
            for item in records:
                if not isinstance(item, dict) or not item.get('name') or item.get('value') is None:
                    continue
                try:
                    kind = int(item.get('kind', winreg.REG_SZ))
                    winreg.SetValueEx(handle, str(item['name']), 0, kind, item['value'])
                    restored += 1
                except OSError:
                    pass
    except OSError:
        return restored
    return restored


_TUN_PROXY_SERVICES: tuple[tuple[str, str], ...] = (
    ('clash_verge_service', 'Clash Verge Service'),
    ('clash-verge-service', 'Clash Verge Service'),
    ('Clash Verge Service', 'Clash Verge Service'),
    ('clash-nyanpasu-service', 'Clash Nyanpasu Service'),
    ('mihomo-party-service', 'Mihomo Party Service'),
    ('MihomoPartyService', 'Mihomo Party Service'),
    ('FlClashHelperService', 'FlClash Helper Service'),
    ('flclash-service', 'FlClash Service'),
)
_TUN_SERVICE_LABELS: dict[str, str] = dict(_TUN_PROXY_SERVICES)
_ALLOWED_TUN_SERVICE_NAMES: frozenset[str] = frozenset(_TUN_SERVICE_LABELS)
_SC_START_CODE_TO_ARG: dict[int, str] = {2: 'auto', 3: 'demand', 4: 'disabled'}
_VALID_SC_START_ARGS: frozenset[str] = frozenset({'auto', 'demand', 'disabled'})


def _parse_sc_state_running(stdout: str) -> bool:
    """Return True if `sc.exe query` output reports RUNNING (4) or START_PENDING (2)."""
    if not stdout:
        return False
    if re.search(r':\s*(?:2|4)\s+(?:RUNNING|START_PENDING)\b', stdout, re.I):
        return True
    for line in stdout.splitlines():
        if 'STATE' in line.upper() or '状态' in line:
            if re.search(r':\s*(?:2|4)\b', line):
                return True
    return False


def _parse_sc_start_type(stdout: str) -> str | None:
    """Extract sc.exe start argument ('auto'|'demand'|'disabled') from `sc.exe qc` output."""
    if not stdout:
        return None
    for line in stdout.splitlines():
        if 'START_TYPE' in line.upper() or '启动类型' in line:
            m = re.search(r':\s*([234])\b', line)
            if m:
                return _SC_START_CODE_TO_ARG.get(int(m.group(1)))
    m = re.search(r'START_TYPE\s*:\s*([234])\b', stdout, re.I)
    if m:
        return _SC_START_CODE_TO_ARG.get(int(m.group(1)))
    return None


def _is_windows_admin(*, os_name: str | None = None) -> bool:
    """Return True when running elevated on Windows."""
    if not _is_windows(os_name) or os.name != 'nt':
        return False
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _manual_tun_stop_hint(service_names: list[str]) -> str:
    """Return a copyable elevated PowerShell snippet to stop and switch TUN services to Manual."""
    parts = [f"Stop-Service '{name}' -Force; Set-Service '{name}' -StartupType Manual" for name in service_names]
    return '; '.join(parts)


def detect_tun_proxy_services(
    *,
    os_name: str | None = None,
    runner=None,
) -> list[dict]:
    """Read-only detection of running Windows background TUN proxy services (no admin required)."""
    if not _is_windows(os_name):
        return []
    candidates: list[tuple[str, str, str | None]] = []
    if runner is None and os.name == 'nt':
        import winreg

        for svc_name, default_label in _TUN_PROXY_SERVICES:
            reg_path = rf'SYSTEM\CurrentControlSet\Services\{svc_name}'
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, reg_path, 0, winreg.KEY_READ) as handle:
                    start_type: str | None = None
                    label = default_label
                    try:
                        start_raw, _ = winreg.QueryValueEx(handle, 'Start')
                        start_type = _SC_START_CODE_TO_ARG.get(int(start_raw))
                    except (FileNotFoundError, OSError, TypeError, ValueError):
                        pass
                    try:
                        disp_raw, _ = winreg.QueryValueEx(handle, 'DisplayName')
                        if isinstance(disp_raw, str) and disp_raw.strip():
                            label = disp_raw.strip()
                    except (FileNotFoundError, OSError):
                        pass
                    candidates.append((svc_name, label, start_type))
            except OSError:
                continue
    else:
        candidates = [(svc_name, label, None) for svc_name, label in _TUN_PROXY_SERVICES]

    run_cmd = runner or subprocess.run
    no_win = _win_no_window_kwargs(os_name=os_name)
    found: list[dict] = []
    seen: set[str] = set()
    sc_exe = _win_sys32_exe('sc.exe')
    for svc_name, label, start_type in candidates:
        key = svc_name.lower()
        if key in seen:
            continue
        try:
            q_res = run_cmd(
                [sc_exe, 'query', svc_name],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                **no_win,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if getattr(q_res, 'returncode', 1) != 0:
            continue
        if not _parse_sc_state_running(getattr(q_res, 'stdout', '') or ''):
            continue
        resolved_start = start_type
        if not resolved_start:
            try:
                qc_res = run_cmd(
                    [sc_exe, 'qc', svc_name],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                    **no_win,
                )
                if getattr(qc_res, 'returncode', 1) == 0:
                    resolved_start = _parse_sc_start_type(getattr(qc_res, 'stdout', '') or '')
            except (OSError, subprocess.SubprocessError):
                pass
        seen.add(key)
        found.append({
            'service_name': svc_name,
            'label': label,
            'state': 'running',
            'start_type': resolved_start or 'auto',
        })
    return found


_SYS32_SC_RE = re.compile(r'^[A-Za-z]:\\[^<>:"/|?*]+\\System32\\sc\.exe$', re.IGNORECASE)


def _validate_sc_commands(sc_cmds: list[list[str]]) -> None:
    """Strictly validate allowlisted sc.exe commands before any elevated execution."""
    if not sc_cmds:
        raise ValueError('No sc.exe commands provided.')
    for cmd in sc_cmds:
        if not isinstance(cmd, list) or len(cmd) < 3 or (cmd[0] != 'sc.exe' and not _SYS32_SC_RE.fullmatch(str(cmd[0]))):
            raise ValueError(f'Disallowed sc.exe command: {cmd!r}')
        action = cmd[1]
        svc_name = cmd[2]
        if svc_name not in _ALLOWED_TUN_SERVICE_NAMES:
            raise ValueError(f'Disallowed TUN service name: {svc_name!r}')
        if action in ('stop', 'start'):
            if len(cmd) != 3:
                raise ValueError(f'Invalid sc.exe {action} arguments: {cmd!r}')
        elif action == 'config':
            if len(cmd) != 5 or cmd[3] != 'start=' or cmd[4] not in _VALID_SC_START_ARGS:
                raise ValueError(f'Invalid sc.exe config arguments: {cmd!r}')
        else:
            raise ValueError(f'Disallowed sc.exe action: {action!r}')


def _run_windows_elevated_sc(sc_cmds: list[list[str]], *, timeout: float = 15.0) -> dict:
    """Run strictly validated allowlisted sc.exe commands via a single Windows UAC prompt."""
    _validate_sc_commands(sc_cmds)
    if os.name != 'nt':
        return {'ok': False, 'cancelled': False, 'error_code': -1}
    import ctypes
    from ctypes import wintypes

    sys32 = _windows_system32_dir()
    sc_exe = _win_sys32_exe('sc.exe')
    formatted_cmds: list[str] = []
    for cmd in sc_cmds:
        full_cmd = [sc_exe, *cmd[1:]]
        quoted = [f'"{part}"' if (' ' in part or '\\' in part) else part for part in full_cmd]
        formatted_cmds.append(' '.join(quoted))
    joined = ' & '.join(formatted_cmds)

    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [
            ('cbSize', wintypes.DWORD),
            ('fMask', wintypes.ULONG),
            ('hwnd', wintypes.HWND),
            ('lpVerb', wintypes.LPCWSTR),
            ('lpFile', wintypes.LPCWSTR),
            ('lpParameters', wintypes.LPCWSTR),
            ('lpDirectory', wintypes.LPCWSTR),
            ('nShow', ctypes.c_int),
            ('hInstApp', wintypes.HINSTANCE),
            ('lpIDList', ctypes.c_void_p),
            ('lpClass', wintypes.LPCWSTR),
            ('hkeyClass', wintypes.HKEY),
            ('dwHotKey', wintypes.DWORD),
            ('hIconOrMonitor', wintypes.HANDLE),
            ('hProcess', wintypes.HANDLE),
        ]

    see_mask_nocloseprocess = 0x00000040
    sw_hide = 0
    error_cancelled = 1223

    sei = SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(SHELLEXECUTEINFOW)
    sei.fMask = see_mask_nocloseprocess
    sei.hwnd = None
    sei.lpVerb = 'runas'
    sei.lpFile = _win_sys32_exe('cmd.exe')
    sei.lpParameters = f'/s /c "{joined}"'
    sei.lpDirectory = sys32
    sei.nShow = sw_hide

    shell32 = ctypes.WinDLL('shell32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    if not shell32.ShellExecuteExW(ctypes.byref(sei)):
        err = int(ctypes.get_last_error())
        return {'ok': False, 'cancelled': err == error_cancelled, 'error_code': err}
    if sei.hProcess:
        try:
            kernel32.WaitForSingleObject(sei.hProcess, int(max(1.0, timeout) * 1000))
        finally:
            kernel32.CloseHandle(sei.hProcess)
    return {'ok': True, 'cancelled': False, 'error_code': 0}


def disable_tun_proxy_services(
    services: list[dict] | None,
    *,
    os_name: str | None = None,
    runner=None,
    elevated_runner=None,
    service_detector=None,
    sleep_fn=time.sleep,
    timeout: float = 12.0,
) -> dict:
    """Stop allowlisted Windows TUN proxy services and set them to Manual via a single UAC prompt."""
    empty = {
        'ok': True,
        'stopped': [],
        'remaining': [],
        'disabled_services': [],
        'uac_cancelled': False,
        'detail': '',
    }
    if not _is_windows(os_name) or not isinstance(services, list) or not services:
        return empty

    valid: list[dict] = []
    seen: set[str] = set()
    for item in services:
        if not isinstance(item, dict):
            continue
        svc_name = str(item.get('service_name') or '').strip()
        if svc_name not in _ALLOWED_TUN_SERVICE_NAMES or svc_name.lower() in seen:
            continue
        seen.add(svc_name.lower())
        prev_start = str(item.get('start_type') or 'auto').strip().lower()
        valid.append({
            'service_name': svc_name,
            'label': str(item.get('label') or _TUN_SERVICE_LABELS[svc_name]),
            'start_type': prev_start if prev_start in _VALID_SC_START_ARGS else 'auto',
        })
    if not valid:
        return empty

    sc_exe = _win_sys32_exe('sc.exe')
    sc_cmds: list[list[str]] = []
    for item in valid:
        svc = item['service_name']
        sc_cmds.append([sc_exe, 'stop', svc])
        sc_cmds.append([sc_exe, 'config', svc, 'start=', 'demand'])
    _validate_sc_commands(sc_cmds)

    if elevated_runner is not None:
        elev_res = elevated_runner(sc_cmds, timeout=timeout)
    elif runner is not None or _is_windows_admin(os_name=os_name):
        run_cmd = runner or subprocess.run
        no_win = _win_no_window_kwargs(os_name=os_name)
        for cmd in sc_cmds:
            try:
                run_cmd(cmd, capture_output=True, text=True, timeout=6, check=False, **no_win)
            except (OSError, subprocess.SubprocessError):
                pass
        elev_res = {'ok': True, 'cancelled': False}
    else:
        elev_res = _run_windows_elevated_sc(sc_cmds, timeout=timeout)

    target_names = [item['service_name'] for item in valid]
    if elev_res.get('cancelled'):
        return {
            'ok': False,
            'stopped': [],
            'remaining': target_names,
            'disabled_services': [],
            'uac_cancelled': True,
            'detail': f'已取消管理员授权，后台 TUN 服务仍在运行；如需手动停用，请用管理员 PowerShell 运行：{_manual_tun_stop_hint(target_names)}',
        }
    if not elev_res.get('ok'):
        return {
            'ok': False,
            'stopped': [],
            'remaining': target_names,
            'disabled_services': [],
            'uac_cancelled': False,
            'detail': f'无法自动提权停用后台 TUN 服务；请用管理员 PowerShell 运行：{_manual_tun_stop_hint(target_names)}',
        }

    detector = service_detector or (lambda: detect_tun_proxy_services(os_name=os_name, runner=runner))
    poll_deadline = time.monotonic() + min(max(float(timeout), 0.0), 6.0)
    target_lower = {n.lower() for n in target_names}
    still_running_lower: set[str] = set(target_lower)
    while True:
        running = detector() or []
        still_running_lower = {
            str(s.get('service_name') or '').lower()
            for s in running
            if isinstance(s, dict) and str(s.get('service_name') or '').lower() in target_lower
        }
        if not still_running_lower or time.monotonic() >= poll_deadline:
            break
        sleep_fn(0.3)

    stopped: list[str] = []
    remaining: list[str] = []
    disabled_services: list[dict] = []
    for item in valid:
        svc = item['service_name']
        if svc.lower() in still_running_lower:
            remaining.append(svc)
        else:
            stopped.append(svc)
            disabled_services.append({
                'service_name': svc,
                'label': item['label'],
                'previous_start_type': item['start_type'],
            })

    if not remaining:
        labels = '、'.join(item['label'] for item in valid)
        detail = f'已停用后台 TUN 服务（{labels}）并改为手动启动，清理固定出口时可选择恢复。'
    else:
        detail = (
            f'部分后台 TUN 服务仍在运行（{"、".join(remaining)}）；'
            f'如需手动停用，请用管理员 PowerShell 运行：{_manual_tun_stop_hint(remaining)}'
        )
    return {
        'ok': not remaining,
        'stopped': stopped,
        'remaining': remaining,
        'disabled_services': disabled_services,
        'uac_cancelled': False,
        'detail': detail,
    }


def restore_disabled_tun_services(
    records: list[dict] | None,
    *,
    os_name: str | None = None,
    runner=None,
    elevated_runner=None,
    timeout: float = 15.0,
) -> dict:
    """Restore previously disabled Windows TUN proxy services via a single UAC prompt."""
    empty = {'ok': True, 'restored': [], 'uac_cancelled': False, 'detail': ''}
    if not _is_windows(os_name) or not isinstance(records, list) or not records:
        return empty

    valid: list[dict] = []
    seen: set[str] = set()
    for item in records:
        if not isinstance(item, dict):
            continue
        svc_name = str(item.get('service_name') or '').strip()
        if svc_name not in _ALLOWED_TUN_SERVICE_NAMES or svc_name.lower() in seen:
            continue
        seen.add(svc_name.lower())
        prev_start = str(item.get('previous_start_type') or 'auto').strip().lower()
        valid.append({
            'service_name': svc_name,
            'label': str(item.get('label') or _TUN_SERVICE_LABELS[svc_name]),
            'previous_start_type': prev_start if prev_start in _VALID_SC_START_ARGS else 'auto',
        })
    if not valid:
        return empty

    sc_exe = _win_sys32_exe('sc.exe')
    sc_cmds: list[list[str]] = []
    for item in valid:
        svc = item['service_name']
        prev_start = item['previous_start_type']
        sc_cmds.append([sc_exe, 'config', svc, 'start=', prev_start])
        if prev_start != 'disabled':
            sc_cmds.append([sc_exe, 'start', svc])
    _validate_sc_commands(sc_cmds)

    if elevated_runner is not None:
        elev_res = elevated_runner(sc_cmds, timeout=timeout)
    elif runner is not None or _is_windows_admin(os_name=os_name):
        run_cmd = runner or subprocess.run
        no_win = _win_no_window_kwargs(os_name=os_name)
        for cmd in sc_cmds:
            try:
                run_cmd(cmd, capture_output=True, text=True, timeout=6, check=False, **no_win)
            except (OSError, subprocess.SubprocessError):
                pass
        elev_res = {'ok': True, 'cancelled': False}
    else:
        elev_res = _run_windows_elevated_sc(sc_cmds, timeout=timeout)

    if elev_res.get('cancelled'):
        return {'ok': False, 'restored': [], 'uac_cancelled': True, 'detail': '已取消管理员授权，未恢复后台 TUN 服务。'}
    if not elev_res.get('ok'):
        return {'ok': False, 'restored': [], 'uac_cancelled': False, 'detail': '无法自动提权恢复后台 TUN 服务，请在需要时打开原代理客户端恢复。'}
    restored = [item['service_name'] for item in valid]
    labels = '、'.join(item['label'] for item in valid)
    return {'ok': True, 'restored': restored, 'uac_cancelled': False, 'detail': f'已恢复后台 TUN 服务（{labels}）。'}


def gracefully_release_proxy_conflict(
    conflict: dict,
    *,
    timeout: float = 5.0,
    allow_terminate: bool = False,
    disable_autostart: bool = False,
    os_name: str | None = None,
    runner=None,
    proxy_reader=None,
    port_check=None,
    sleep_fn=time.sleep,
) -> dict:
    """Ask a conflicting proxy app to exit gracefully; escalate only when allow_terminate=True."""
    if not isinstance(conflict, dict):
        return {'released': True, 'detail': '', 'disabled_autostarts': []}
    label = str(conflict.get('app_label') or conflict.get('proxy_server') or '原有代理')
    port = conflict.get('port')
    pid = conflict.get('pid')
    graceful_image = conflict.get('graceful_image')
    run_cmd = runner or subprocess.run
    reader = proxy_reader or (lambda: read_os_system_proxy(os_name=os_name, runner=runner))
    is_port_up = port_check or _port_open
    target_srv = conflict.get('proxy_server')

    def _is_released() -> bool:
        port_gone = (port is None) or (not is_port_up(int(port)))
        cur = reader()
        proxy_released = (not cur.get('enabled')) or (target_srv and cur.get('proxy_server') != target_srv)
        return port_gone or proxy_released

    win_kwargs: dict = {
        'capture_output': True,
        'text': True,
        'timeout': 6,
        'check': False,
        'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    }

    if _is_windows(os_name):
        taskkill_exe = _win_sys32_exe('taskkill.exe')
        try:
            # Always try a graceful WM_CLOSE first (no /F).
            if graceful_image:
                run_cmd([taskkill_exe, '/IM', str(graceful_image)], **win_kwargs)
            elif pid and int(pid) > 1:
                run_cmd([taskkill_exe, '/PID', str(int(pid))], **win_kwargs)
        except (OSError, subprocess.SubprocessError):
            pass
    elif pid and int(pid) > 1:
        try:
            os.kill(int(pid), signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError:
            pass

    total_timeout = max(0.0, float(timeout))
    graceful_window = min(2.5, total_timeout) if allow_terminate else total_timeout
    deadline = time.monotonic() + graceful_window
    while True:
        if _is_released():
            disabled = _disable_conflicting_autostart(graceful_image, os_name=os_name) if disable_autostart else []
            return {'released': True, 'detail': f'已通知 {label} 退出并释放系统代理。', 'disabled_autostarts': disabled}
        if time.monotonic() >= deadline:
            break
        sleep_fn(0.25)

    # Escalate only when explicitly approved by the user (e.g., tray apps ignoring WM_CLOSE).
    if allow_terminate:
        if _is_windows(os_name):
            taskkill_exe = _win_sys32_exe('taskkill.exe')
            try:
                if graceful_image:
                    run_cmd([taskkill_exe, '/F', '/T', '/IM', str(graceful_image)], **win_kwargs)
                elif pid and int(pid) > 1:
                    run_cmd([taskkill_exe, '/F', '/PID', str(int(pid))], **win_kwargs)
            except (OSError, subprocess.SubprocessError):
                pass
        elif pid and int(pid) > 1:
            try:
                os.kill(int(pid), signal.SIGKILL)
            except (ProcessLookupError, OSError):
                pass
        end_deadline = time.monotonic() + max(0.5, total_timeout - graceful_window)
        while True:
            if _is_released():
                disabled = _disable_conflicting_autostart(graceful_image, os_name=os_name) if disable_autostart else []
                return {'released': True, 'detail': f'已结束驻留托盘的 {label} 并接管系统代理。', 'disabled_autostarts': disabled}
            if time.monotonic() >= end_deadline:
                break
            sleep_fn(0.25)

    return {
        'released': False,
        'disabled_autostarts': [],
        'detail': f'{label} 仍在运行（可能最小化到了系统托盘或以系统服务运行）。请先在托盘右键退出 {label}，或改用「隔离专属浏览器」模式。',
    }


def verify_system_proxy_sticky(
    expected_proxy_server: str,
    *,
    delay: float = 5.0,
    os_name: str | None = None,
    runner=None,
    proxy_reader=None,
    owner_lookup=None,
    sleep_fn=time.sleep,
) -> dict:
    """Re-check OS system proxy after a delay to detect third-party proxy-guard hijacking."""
    if delay > 0:
        sleep_fn(delay)
    reader = proxy_reader or (lambda: read_os_system_proxy(os_name=os_name, runner=runner))
    cur = reader()
    cur_srv = cur.get('proxy_server') if isinstance(cur, dict) else None
    if isinstance(cur, dict) and cur.get('enabled') and cur_srv == expected_proxy_server:
        return {
            'ok': True,
            'hijacked': False,
            'expected_proxy_server': expected_proxy_server,
            'current_proxy_server': cur_srv,
            'conflict': None,
            'detail': '',
        }
    conflict = detect_system_proxy_conflict(
        os_name=os_name,
        runner=runner,
        proxy_reader=lambda: cur,
        owner_lookup=owner_lookup,
    )
    if conflict:
        label = conflict.get('app_label') or cur_srv
        detail = (
            f'警告：系统代理已被 {label}（{conflict.get("proxy_server")}）改回，当前流量不会走固定出口！'
            f'请关闭 {label} 的「系统代理守卫」/退出该软件，或改用「隔离专属浏览器」模式。'
        )
    else:
        detail = (
            f'警告：系统代理已变为 {cur_srv or "关闭"}（预期 {expected_proxy_server}），'
            '当前日常浏览器可能不会走固定出口，请检查其他代理软件或改用「隔离专属浏览器」模式。'
        )
    return {
        'ok': False,
        'hijacked': True,
        'expected_proxy_server': expected_proxy_server,
        'current_proxy_server': cur_srv,
        'conflict': conflict,
        'detail': detail,
    }


def _preferred_windowless_python(python_executable: str | None = None) -> str:
    exe = python_executable or sys.executable
    p = Path(exe)
    if p.name.lower() == 'python.exe':
        sibling = p.with_name('pythonw.exe')
        if sibling.is_file():
            return str(sibling)
    return str(p)


def install_egress_autostart(
    line_id: str,
    *,
    archive_path: Path | None = None,
    home: Path | None = None,
    os_name: str | None = None,
    python_executable: str | None = None,
    autostart_dir: Path | None = None,
    reg_key_path: str = r'Software\Microsoft\Windows\CurrentVersion\Run',
) -> dict:
    """Register user-level login autostart (no admin rights) to ensure system-proxy core starts cleanly."""
    if _is_windows(os_name):
        if os.name != 'nt' or archive_path is None:
            return {'installed': False, 'platform': 'windows'}
        import winreg

        pyw = _preferred_windowless_python(python_executable)
        cmd = f'"{pyw}" -B -I "{Path(archive_path)}" --egress-ensure {line_id}'
        value_name = f'AURELIS-Egress-{line_id}'
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_key_path, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as handle:
            try:
                existing_val, existing_kind = winreg.QueryValueEx(handle, value_name)
            except FileNotFoundError:
                existing_val, existing_kind = None, None
            if existing_val == cmd and existing_kind == winreg.REG_SZ:
                return {'installed': True, 'platform': 'windows', 'name': value_name, 'command': cmd, 'unchanged': True}
            winreg.SetValueEx(handle, value_name, 0, winreg.REG_SZ, cmd)
        return {'installed': True, 'platform': 'windows', 'name': value_name, 'command': cmd, 'unchanged': False}

    home = home or Path.home()
    if sys.platform == 'darwin':
        import macos_support
        return macos_support.install_launch_agent(
            line_id, archive_path=archive_path, home=home,
            python_executable=python_executable, launch_agents_dir=autostart_dir,
        )
    target_dir = autostart_dir or (home / '.config/autostart')
    target_dir.mkdir(parents=True, exist_ok=True)
    desktop_file = target_dir / f'aurelis-egress-{line_id}.desktop'
    if archive_path is not None:
        py = python_executable or sys.executable
        exec_line = f'"{py}" -B -I "{archive_path}" --egress-ensure {line_id}'
    else:
        exec_line = f'aurelis-setup --source {line_id} egress start'
    content = (
        '[Desktop Entry]\n'
        'Type=Application\n'
        f'Name=AURELIS Fixed Egress ({line_id})\n'
        f'Exec={exec_line}\n'
        'Terminal=false\n'
        'X-GNOME-Autostart-enabled=true\n'
    )
    ec._atomic_write_text(desktop_file, content, mode=0o644)
    return {'installed': True, 'platform': 'linux', 'path': str(desktop_file), 'command': exec_line}


def remove_egress_autostart(
    line_id: str,
    *,
    home: Path | None = None,
    os_name: str | None = None,
    autostart_dir: Path | None = None,
    reg_key_path: str = r'Software\Microsoft\Windows\CurrentVersion\Run',
) -> bool:
    """Remove user-level login autostart entry registered by install_egress_autostart."""
    if _is_windows(os_name):
        if os.name != 'nt':
            return False
        import winreg

        value_name = f'AURELIS-Egress-{line_id}'
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_key_path, 0, winreg.KEY_SET_VALUE) as handle:
                winreg.DeleteValue(handle, value_name)
            return True
        except FileNotFoundError:
            return False
        except OSError:
            return False

    home = home or Path.home()
    if sys.platform == 'darwin':
        import macos_support
        return macos_support.remove_launch_agent(line_id, home=home, launch_agents_dir=autostart_dir)
    target_dir = autostart_dir or (home / '.config/autostart')
    desktop_file = target_dir / f'aurelis-egress-{line_id}.desktop'
    if desktop_file.is_file():
        try:
            desktop_file.unlink()
            return True
        except OSError:
            return False
    return False


def remove_all_egress_autostarts(
    *,
    home: Path | None = None,
    os_name: str | None = None,
    autostart_dir: Path | None = None,
    reg_key_path: str = r'Software\Microsoft\Windows\CurrentVersion\Run',
) -> list[str]:
    """Remove every AURELIS-Egress-* autostart entry (even if state files are already missing)."""
    removed: list[str] = []
    if _is_windows(os_name):
        if os.name != 'nt':
            return removed
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_key_path, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as handle:
                names: list[str] = []
                idx = 0
                while True:
                    try:
                        name, _, _ = winreg.EnumValue(handle, idx)
                    except OSError:
                        break
                    if isinstance(name, str) and name.startswith('AURELIS-Egress-'):
                        names.append(name)
                    idx += 1
                for name in names:
                    try:
                        winreg.DeleteValue(handle, name)
                        removed.append(name)
                    except OSError:
                        pass
        except OSError:
            pass
        return removed

    home = home or Path.home()
    if sys.platform == 'darwin':
        import macos_support
        return macos_support.remove_all_launch_agents(home=home, launch_agents_dir=autostart_dir)
    target_dir = autostart_dir or (home / '.config/autostart')
    if target_dir.is_dir():
        for p in sorted(target_dir.glob('aurelis-egress-*.desktop')):
            try:
                p.unlink()
                removed.append(p.name)
            except OSError:
                pass
    return removed


def configure_managed_core(
    line_id: str,
    profile_yaml: str,
    *,
    state_dir: Path,
    mixed_port: int,
    browser_port: int,
    ctrl_port: int,
    ctrl_secret: str,
    mode: str = 'isolated-browser',
    bypass_hosts: list[str] | None = None,
    binary: Path | None = None,
    os_name: str | None = None,
    previous_manifest: dict | None = None,
    forbidden_snapshot_ports: set[int] | None = None,
    runner=None,
) -> dict:
    """Write validated managed Mihomo runtime config (0600) and optional OS system proxy state."""
    runtime_dir = state_dir / 'runtime'
    runtime_dir.mkdir(parents=True, exist_ok=True)
    if not _is_windows(os_name):
        os.chmod(runtime_dir, 0o700)

    cfg_path = runtime_dir / 'mihomo.yaml'
    ec._atomic_write_text(cfg_path, profile_yaml, mode=0o600)
    ec._atomic_write_text(runtime_dir / 'core.secret', ctrl_secret + '\n', mode=0o600)

    if binary is not None and binary.is_file():
        ok, err = validate_mihomo_config(binary, runtime_dir, cfg_path, os_name=os_name)
        if not ok:
            raise ValueError(f'Mihomo 配置校验失败：{err}')

    prev_proxy_rec = (previous_manifest or {}).get('os_system_proxy')
    prev_snapshot = prev_proxy_rec.get('snapshot') if isinstance(prev_proxy_rec, dict) else None
    if mode == 'system-proxy':
        os_proxy_record = apply_os_system_proxy(
            mixed_port,
            bypass_hosts,
            previous_snapshot=prev_snapshot,
            forbidden_snapshot_ports=forbidden_snapshot_ports,
            os_name=os_name,
            runner=runner,
        )
    else:
        if isinstance(prev_proxy_rec, dict) and prev_proxy_rec.get('applied'):
            restore_os_system_proxy(prev_proxy_rec, os_name=os_name, runner=runner)
        os_proxy_record = {'applied': False}

    return {
        'client': MANAGED_CORE_ID,
        'uid': f'aurelis-{line_id}',
        'runtime_dir': str(runtime_dir),
        'profile_file': str(cfg_path),
        'profile_sha256': ec._sha256_text(profile_yaml),
        'binary': str(binary) if binary is not None else None,
        'mode': mode,
        'mixed_port': int(mixed_port),
        'browser_port': int(browser_port),
        'ctrl_port': int(ctrl_port),
        'os_system_proxy': os_proxy_record,
    }


def _bound_profile(profile: str, *, os_name=None) -> str | None:
    """Handle our exact single-node renderer, including existing installations."""
    import egress_interface
    if not profile.startswith('# AURELIS Managed Fixed-Egress Profile ('):
        return None
    _, sep, tail = profile.partition('\nproxies:\n')
    nodes, end, _ = tail.partition('\nproxy-groups:\n')
    if (not sep or not end or not nodes.startswith('  - name: "AURELIS-')
            or '\n  - ' in nodes or 'interface-name:' in profile or 'dialer-proxy:' in nodes):
        return None
    match = re.search(r'^    server: "([0-9.]+)"$', nodes, re.MULTILINE)
    if match is None:
        return None
    device = egress_interface.detect_uplink(match[1], os_name=os_name)
    if not device:
        return None
    bound = nodes[:match.end()] + '\n    interface-name: ' + json.dumps(device, ensure_ascii=False) + nodes[match.end():]
    return profile.replace(sep + nodes + end, sep + bound + end, 1)


def start_managed_core(
    state_dir: Path,
    manifest: dict,
    *,
    binary: Path | None = None,
    timeout: float = 6.0,
    os_name: str | None = None,
    popen=None,
) -> dict:
    """Start (or reuse healthy) AURELIS-managed Mihomo daemon silently without third-party GUI."""
    runtime_dir = Path(manifest.get('runtime_dir') or (state_dir / 'runtime'))
    cfg_path = Path(manifest.get('profile_file') or (runtime_dir / 'mihomo.yaml'))
    if not cfg_path.is_file():
        return {'ok': False, 'status': 'config_missing', 'detail': '缺少受管 Mihomo 配置文件。'}

    def start(path, effective):
        return _start_effective_core(state_dir, runtime_dir, path, effective, binary=binary,
                                     timeout=timeout, os_name=os_name, popen=popen)

    if manifest.get('mode') == 'isolated-browser' and cfg_path == state_dir / 'runtime/mihomo.yaml':
        profile = cfg_path.read_text(encoding='utf-8')
        if ec._sha256_text(profile) == manifest.get('profile_sha256'):
            bound = _bound_profile(profile, os_name=os_name)
            if bound:
                # The immutable source remains valid after a network switch. Keep
                # the derived secret-bearing file only while Mihomo loads it.
                with tempfile.TemporaryDirectory(dir=runtime_dir) as folder:
                    derived = Path(folder) / 'mihomo.yaml'
                    ec._atomic_write_text(derived, bound, mode=0o600)
                    return start(derived, dict(manifest, profile_sha256=ec._sha256_text(bound)))
    return start(cfg_path, manifest)


def _start_effective_core(state_dir, runtime_dir, cfg_path, manifest, *, binary, timeout, os_name, popen):
    ctrl_port = int(manifest.get('ctrl_port') or ep.DEFAULT_MANAGED_CTRL_PORT)
    browser_port = int(manifest.get('browser_port') or ep.DEFAULT_MANAGED_BROWSER_PORT)
    mixed_port = int(manifest.get('mixed_port') or ep.DEFAULT_MANAGED_MIXED_PORT)
    ctrl_secret = _read_core_secret(runtime_dir)

    pid_file = runtime_dir / 'core_pid.json'
    if pid_file.is_file():
        try:
            old_meta = json.loads(pid_file.read_text(encoding='utf-8'))
            old_pid = int(old_meta.get('pid') or 0)
            if (
                old_meta.get('profile_sha256') == manifest.get('profile_sha256')
                and _pid_is_managed_mihomo(old_pid, runtime_dir, os_name=os_name)
            ):
                health = query_core_health(ctrl_port, ctrl_secret, browser_port=browser_port, mixed_port=mixed_port)
                if health['running'] and health['browser_port_open']:
                    return {'ok': True, 'status': 'already_running', 'pid': old_pid, 'health': health}
        except (OSError, ValueError):
            pass

    exe = binary or (Path(manifest['binary']) if manifest.get('binary') else None) or detect_mihomo_binary(os_name=os_name)
    if exe is None or not exe.is_file():
        return {'ok': False, 'status': 'binary_missing', 'detail': '未找到 Mihomo 内核二进制文件。'}

    if cfg_path.parent != runtime_dir:
        valid, _ = validate_mihomo_config(exe, runtime_dir, cfg_path, os_name=os_name)
        if not valid:
            return {'ok': False, 'status': 'invalid_profile', 'detail': '固定出口配置校验失败。'}

    # Stop stale managed process before relaunching with updated config.
    stop_managed_core(state_dir, os_name=os_name)

    log_path = runtime_dir / 'core.log'
    spawn = popen or subprocess.Popen
    log_fh = None
    try:
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        if not _is_windows(os_name):
            os.fchmod(fd, 0o600)
        log_fh = os.fdopen(fd, 'wb')
        kwargs: dict = {
            'cwd': str(runtime_dir),
            'env': _clean_env(),
            'stdin': subprocess.DEVNULL,
            'stdout': log_fh,
            'stderr': subprocess.STDOUT,
        }
        if _is_windows(os_name):
            kwargs['creationflags'] = (
                getattr(subprocess, 'CREATE_NO_WINDOW', 0)
                | getattr(subprocess, 'DETACHED_PROCESS', 0)
                | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
            )
        else:
            kwargs['start_new_session'] = True
        proc = spawn([str(exe), '-d', str(runtime_dir), '-f', str(cfg_path)], **kwargs)
    except OSError as exc:
        return {'ok': False, 'status': 'spawn_failed', 'detail': f'启动 Mihomo 内核失败：{exc}'}
    finally:
        if log_fh is not None:
            log_fh.close()

    pid = int(getattr(proc, 'pid', 0) or 0)
    if popen is None and pid > 1:
        _SPAWNED_PROCS[pid] = proc
    ec._atomic_write_text(
        pid_file,
        json.dumps(
            {
                'pid': pid,
                'binary': str(exe),
                'profile_sha256': manifest.get('profile_sha256'),
                'started_at': int(time.time()),
            },
            indent=2,
        ) + '\n',
        mode=0o600,
    )

    if popen is not None:
        return {'ok': True, 'status': 'started', 'pid': pid, 'health': None}

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            tail = ''
            if log_path.is_file():
                lines = log_path.read_text(encoding='utf-8', errors='replace').strip().splitlines()
                tail = lines[-1][:200] if lines else ''
            pid_file.unlink(missing_ok=True)
            return {'ok': False, 'status': 'exited', 'detail': f'Mihomo 内核异常退出（{proc.returncode}）：{tail}'}
        health = query_core_health(ctrl_port, ctrl_secret, browser_port=browser_port, mixed_port=mixed_port, timeout=0.6)
        if health['running'] and health['browser_port_open']:
            return {'ok': True, 'status': 'started', 'pid': pid, 'health': health}
        time.sleep(0.15)

    stop_managed_core(state_dir, os_name=os_name)
    return {'ok': False, 'status': 'timeout', 'detail': f'等待受管 Mihomo 监听 127.0.0.1:{browser_port} 超时。'}


def hot_switch_managed_core(
    state_dir: Path,
    manifest: dict,
    new_profile_yaml: str,
    *,
    expected_ipv4: str | None = None,
    expected_ipv6: str | None = None,
    binary: Path | None = None,
    timeout: float = 6.0,
    os_name: str | None = None,
    popen=None,
    reload_fn=None,
    health_fn=None,
    ip_verifier=None,
) -> dict:
    """Safely preflight, atomically swap, reload/restart, and verify a managed Mihomo profile update."""
    runtime_dir = Path(manifest.get('runtime_dir') or (state_dir / 'runtime'))
    runtime_dir.mkdir(parents=True, exist_ok=True)
    if not _is_windows(os_name):
        os.chmod(runtime_dir, 0o700)
    cfg_path = Path(manifest.get('profile_file') or (runtime_dir / 'mihomo.yaml'))
    ctrl_port = int(manifest.get('ctrl_port') or ep.DEFAULT_MANAGED_CTRL_PORT)
    browser_port = int(manifest.get('browser_port') or ep.DEFAULT_MANAGED_BROWSER_PORT)
    mixed_port = int(manifest.get('mixed_port') or ep.DEFAULT_MANAGED_MIXED_PORT)
    ctrl_secret = _read_core_secret(runtime_dir)

    exe = binary or (Path(manifest['binary']) if manifest.get('binary') else None) or detect_mihomo_binary(os_name=os_name)
    if exe is None or not exe.is_file():
        return {
            'ok': False,
            'status': 'binary_missing',
            'detail': '未找到 Mihomo 内核二进制文件。',
            'manifest': manifest,
        }

    cand_path: Path | None = None
    try:
        fd, raw_tmp = tempfile.mkstemp(dir=runtime_dir, prefix='.mihomo-cand-', suffix='.yaml')
        cand_path = Path(raw_tmp)
        try:
            os.write(fd, new_profile_yaml.encode('utf-8'))
        finally:
            os.close(fd)
        if not _is_windows(os_name):
            os.chmod(cand_path, 0o600)

        ok, err = validate_mihomo_config(exe, runtime_dir, cand_path, os_name=os_name)
        if not ok:
            return {
                'ok': False,
                'status': 'preflight_failed',
                'detail': f'候选配置预检失败：{err}',
                'manifest': manifest,
            }

        bak_path = runtime_dir / 'mihomo.yaml.bak'
        had_prev = cfg_path.is_file()
        prev_bytes: bytes | None = None
        if had_prev:
            prev_bytes = cfg_path.read_bytes()
            ec._atomic_write_text(bak_path, prev_bytes.decode('utf-8'), mode=0o600)

        os.replace(cand_path, cfg_path)
        cand_path = None
        if not _is_windows(os_name):
            os.chmod(cfg_path, 0o600)
    except OSError as exc:
        return {
            'ok': False,
            'status': 'preflight_failed',
            'detail': f'暂存候选配置失败：{exc}',
            'manifest': manifest,
        }
    finally:
        if cand_path is not None:
            cand_path.unlink(missing_ok=True)

    new_sha = ec._sha256_text(new_profile_yaml)
    new_manifest = dict(manifest, profile_file=str(cfg_path), profile_sha256=new_sha)
    effective_yaml = new_profile_yaml
    if manifest.get('mode') == 'isolated-browser' and cfg_path == state_dir / 'runtime/mihomo.yaml':
        bound = _bound_profile(new_profile_yaml, os_name=os_name)
        if bound:
            effective_yaml = bound

    check_health = health_fn or (
        lambda: query_core_health(
            ctrl_port,
            ctrl_secret,
            browser_port=browser_port,
            mixed_port=mixed_port,
            timeout=1.0,
        )
    )

    def _rollback(method: str) -> None:
        if had_prev and prev_bytes is not None:
            try:
                ec._atomic_write_text(cfg_path, prev_bytes.decode('utf-8'), mode=0o600)
            except OSError:
                pass
            if method == 'reload':
                prev_text = prev_bytes.decode('utf-8', errors='replace')
                if reload_fn is not None:
                    try:
                        reload_fn(prev_text)
                    except Exception:
                        pass
                else:
                    try:
                        prev_bound = None
                        if manifest.get('mode') == 'isolated-browser' and cfg_path == state_dir / 'runtime/mihomo.yaml':
                            prev_bound = _bound_profile(prev_text, os_name=os_name)
                        body = {'payload': prev_bound} if prev_bound else {'path': str(cfg_path)}
                        _controller_put(ctrl_port, ctrl_secret, '/configs?force=true', body)
                    except Exception:
                        pass
            elif method == 'restart':
                try:
                    start_managed_core(state_dir, manifest, binary=exe, timeout=timeout, os_name=os_name, popen=popen)
                except Exception:
                    pass
        else:
            cfg_path.unlink(missing_ok=True)

    cur_health = check_health()
    use_reload = bool(cur_health.get('running')) or (reload_fn is not None)
    method = 'reload' if use_reload else 'restart'

    if method == 'reload':
        do_reload = reload_fn or (
            lambda payload_yaml: _controller_put(
                ctrl_port,
                ctrl_secret,
                '/configs?force=true',
                {'payload': payload_yaml} if payload_yaml != new_profile_yaml else {'path': str(cfg_path)},
            )
        )
        try:
            reload_res = do_reload(effective_yaml)
            if isinstance(reload_res, tuple):
                reloaded_ok = bool(reload_res[0])
                err_detail = str(reload_res[2] if len(reload_res) > 2 else '')
            else:
                reloaded_ok = bool(reload_res)
                err_detail = ''
        except Exception as exc:
            reloaded_ok = False
            err_detail = str(exc)[:200]
        if not reloaded_ok:
            _rollback(method)
            return {
                'ok': False,
                'status': 'reload_failed',
                'detail': f'Mihomo 热重载失败：{err_detail}' if err_detail else 'Mihomo 热重载失败。',
                'rolled_back': True,
                'manifest': manifest,
            }
        after_health = check_health()
        if health_fn is None and not (after_health.get('running') and after_health.get('browser_port_open')):
            deadline = time.monotonic() + min(max(timeout, 0.5), 3.0)
            while time.monotonic() < deadline:
                time.sleep(0.15)
                after_health = check_health()
                if after_health.get('running') and after_health.get('browser_port_open'):
                    break
        if not (after_health.get('running') and after_health.get('browser_port_open')):
            _rollback(method)
            return {
                'ok': False,
                'status': 'reload_failed',
                'detail': f'热重载后监听 127.0.0.1:{browser_port} 未就绪。',
                'rolled_back': True,
                'manifest': manifest,
            }
    else:
        start_res = start_managed_core(
            state_dir,
            new_manifest,
            binary=exe,
            timeout=timeout,
            os_name=os_name,
            popen=popen,
        )
        if not start_res.get('ok'):
            _rollback(method)
            return {
                'ok': False,
                'status': 'reload_failed',
                'detail': start_res.get('detail') or '重启受管 Mihomo 失败。',
                'rolled_back': True,
                'manifest': manifest,
            }
        after_health = start_res.get('health')
        if health_fn is not None:
            after_health = check_health()
            if not (after_health.get('running') and after_health.get('browser_port_open')):
                _rollback(method)
                return {
                    'ok': False,
                    'status': 'reload_failed',
                    'detail': f'重启后监听 127.0.0.1:{browser_port} 未就绪。',
                    'rolled_back': True,
                    'manifest': manifest,
                }

    ip_check = None
    if expected_ipv4 and (ip_verifier is not None or (method == 'reload' or popen is None)):
        import egress_browser as eb
        verify_fn = ip_verifier or (lambda port, v4, v6: eb.verify_egress_proxy(port, v4, v6))
        try:
            ip_check = verify_fn(browser_port, expected_ipv4, expected_ipv6)
        except Exception as exc:
            ip_check = {'status': 'network_error', 'detail': str(exc)[:200]}
        if not isinstance(ip_check, dict) or ip_check.get('status') != 'verified':
            _rollback(method)
            return {
                'ok': False,
                'status': 'reload_failed',
                'detail': (ip_check.get('detail') if isinstance(ip_check, dict) else None) or '热切换后出口 IP 校验未通过。',
                'ip_check': ip_check,
                'rolled_back': True,
                'manifest': manifest,
            }

    if method == 'reload':
        pid_file = runtime_dir / 'core_pid.json'
        if pid_file.is_file():
            try:
                pid_meta = json.loads(pid_file.read_text(encoding='utf-8'))
                if isinstance(pid_meta, dict):
                    pid_meta['profile_sha256'] = new_sha
                    ec._atomic_write_text(pid_file, json.dumps(pid_meta, indent=2) + '\n', mode=0o600)
            except (OSError, ValueError):
                pass

    return {
        'ok': True,
        'status': 'reloaded' if method == 'reload' else 'restarted',
        'method': method,
        'backup_file': str(bak_path) if had_prev else None,
        'profile_sha256': new_sha,
        'manifest': new_manifest,
        'health': after_health,
        'ip_check': ip_check,
    }


def cleanup_managed_core(
    state_dir: Path,
    manifest: dict,
    *,
    line_id: str | None = None,
    home: Path | None = None,
    os_name: str | None = None,
    runner=None,
    elevated_runner=None,
    restore_tun_services: bool = False,
) -> dict:
    """Stop managed Mihomo daemon, remove autostart, restore OS system proxy, and remove runtime secrets/configs."""
    stop_res = stop_managed_core(state_dir, os_name=os_name)
    resolved_line = line_id
    if not resolved_line and isinstance(manifest.get('uid'), str) and manifest['uid'].startswith('aurelis-'):
        resolved_line = manifest['uid'][len('aurelis-'):]
    removed_autostart = False
    if resolved_line:
        removed_autostart = remove_egress_autostart(resolved_line, home=home, os_name=os_name)
    restored_conflict_autostarts = restore_disabled_autostarts(
        manifest.get('disabled_conflict_autostarts'),
        os_name=os_name,
    )
    disabled_tun = list(manifest.get('disabled_tun_services') or [])
    tun_restore = None
    if restore_tun_services and disabled_tun:
        tun_restore = restore_disabled_tun_services(
            disabled_tun,
            os_name=os_name,
            runner=runner,
            elevated_runner=elevated_runner,
        )
    restored_proxy = restore_os_system_proxy(manifest.get('os_system_proxy'), os_name=os_name, runner=runner)
    runtime_dir = Path(manifest.get('runtime_dir') or (state_dir / 'runtime'))
    removed_files = 0
    for name in ('mihomo.yaml', 'core.secret', 'core_pid.json', 'core.log'):
        p = runtime_dir / name
        if p.is_file():
            for attempt in range(2 if _is_windows(os_name) else 1):
                try:
                    p.unlink(missing_ok=True)
                    removed_files += 1
                    break
                except OSError:
                    if attempt == 0 and _is_windows(os_name):
                        time.sleep(0.1)
    return {
        'stopped': stop_res.get('stopped', False),
        'removed_autostart': removed_autostart,
        'restored_conflict_autostarts': restored_conflict_autostarts,
        'restored_tun_services': tun_restore,
        'pending_tun_service_restore': [] if (restore_tun_services and tun_restore and tun_restore.get('ok')) else disabled_tun,
        'restored_system_proxy': restored_proxy,
        'removed_files': removed_files,
    }


def generate_controller_secret() -> str:
    return secrets.token_hex(16)
