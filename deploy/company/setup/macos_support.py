"""macOS (Apple Silicon / Darwin) helpers using Python stdlib and native OS tools.

Avoids AppleScript/System Events TCC prompts and preserves existing user
network/app settings unless explicitly asked to modify and restore them.
"""
from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import uuid

_UUID_RE = re.compile(r'"IOPlatformUUID"\s*=\s*"([^"]+)"')
_SKIP_SERVICE_PREFIXES = ('Tailscale', 'Thunderbolt Bridge')
_PROXY_TUN_RE = re.compile(r'^utun\d+$', re.IGNORECASE)
_MAC_APP_SPECS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ('chatgpt', ('ChatGPT.app/Contents/MacOS/ChatGPT', 'Codex.app/Contents/MacOS/Codex')),
    ('agy-desktop', ('Antigravity.app/Contents/MacOS/Antigravity',)),
    ('claude-desktop', ('Claude.app/Contents/MacOS/Claude',)),
    ('opencode-desktop', ('OpenCode.app/Contents/MacOS/OpenCode',)),
    ('newmax', ('NewMax.app/Contents/MacOS/NewMax',)),
    ('workbuddy', ('WorkBuddy.app/Contents/MacOS/WorkBuddy', 'WorkBuddy.app/Contents/MacOS/Electron')),
    ('pi-desktop', ('Pi Desktop.app/Contents/MacOS/Pi Desktop', 'PI Desktop.app/Contents/MacOS/PI Desktop', 'Pi.app/Contents/MacOS/Pi')),
    ('continue-gpt', ('Visual Studio Code.app/Contents/Resources/app/bin/code', 'Visual Studio Code.app/Contents/MacOS/Electron')),
    ('cc-switch', ('CC Switch.app/Contents/MacOS/cc-switch', 'CC Switch.app/Contents/MacOS/CC Switch')),
)
_LAUNCH_AGENT_PREFIX = 'com.aurelisapi.egress.'
_NETWORKSETUP = '/usr/sbin/networksetup'
_SCUTIL = '/usr/sbin/scutil'
_IOREG = '/usr/sbin/ioreg'
_LSOF = '/usr/sbin/lsof'
_ROUTE = '/sbin/route'
_OPEN = '/usr/bin/open'
_LAUNCHCTL = '/bin/launchctl'
_SNTP = '/usr/bin/sntp'
_SIPS = '/usr/bin/sips'
_ICONUTIL = '/usr/bin/iconutil'


def is_macos(*, os_name: str | None = None, sys_platform: str | None = None) -> bool:
    """Return True when targeting macOS/Darwin (never True for Windows)."""
    if (os_name or os.name) == 'nt':
        return False
    return (sys_platform or sys.platform) == 'darwin'


def app_support_dir(home: Path | None = None) -> Path:
    """Return ~/Library/Application Support/AURELIS."""
    return (home or Path.home()) / 'Library/Application Support/AURELIS'


def managed_apps_dir(home: Path | None = None) -> Path:
    """Return ~/Applications/AURELIS."""
    return (home or Path.home()) / 'Applications/AURELIS'


def logs_dir(home: Path | None = None) -> Path:
    """Return ~/Library/Logs/AURELIS."""
    return (home or Path.home()) / 'Library/Logs/AURELIS'


def _run(runner, argv: list[str], *, timeout: int = 8) -> subprocess.CompletedProcess:
    fn = runner or subprocess.run
    return fn(argv, capture_output=True, text=True, timeout=timeout, check=False)


def hardware_uuid(*, runner=None) -> str | None:
    """Read and validate IOPlatformUUID from IOKit without admin privileges."""
    try:
        res = _run(runner, [_IOREG, '-rd1', '-c', 'IOPlatformExpertDevice'], timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if getattr(res, 'returncode', 1) != 0:
        return None
    match = _UUID_RE.search(getattr(res, 'stdout', '') or '')
    if not match:
        return None
    try:
        return str(uuid.UUID(match.group(1).strip()))
    except (ValueError, AttributeError):
        return None


def find_homebrew(*, candidates: tuple[str, ...] = ('/opt/homebrew/bin/brew', '/usr/local/bin/brew')) -> Path | None:
    """Return the first executable official Homebrew binary path on macOS."""
    for raw in candidates:
        path = Path(raw)
        try:
            if path.is_file() and os.access(path, os.X_OK):
                return path
        except OSError:
            continue
    return None


def open_path(path: Path | str, *, runner=None) -> bool:
    """Open a file, folder, or .app bundle using /usr/bin/open (no shell)."""
    fn = runner or subprocess.Popen
    try:
        fn([_OPEN, str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def command_script_bytes(
    argv: list[str],
    *,
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
    self_delete: bool = False,
) -> bytes:
    """Build a safe POSIX shell .command launcher script with shlex quoting."""
    lines = ['#!/bin/sh']
    if self_delete:
        lines.append('rm -f -- "$0" 2>/dev/null || true')
    if cwd is not None:
        lines.append(f'cd {shlex.quote(str(cwd))} || exit 1')
    merged_env = {'PYTHONDONTWRITEBYTECODE': '1', **(env or {})}
    for key, value in sorted(merged_env.items()):
        if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key):
            lines.append(f'export {key}={shlex.quote(str(value))}')
    lines.append('exec ' + ' '.join(shlex.quote(str(part)) for part in argv))
    return ('\n'.join(lines) + '\n').encode('utf-8')


def open_in_terminal(
    argv: list[str],
    *,
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
    title: str = 'AURELIS',
    script_dir: Path | None = None,
    runner=None,
) -> Path:
    """Launch argv in Terminal.app via a 0700 .command script (zero AppleScript/TCC)."""
    base_dir = script_dir or Path(tempfile.gettempdir())
    base_dir.mkdir(parents=True, exist_ok=True)
    safe_prefix = re.sub(r'[^A-Za-z0-9_-]+', '-', title).strip('-') or 'aurelis'
    fd, name = tempfile.mkstemp(prefix=f'{safe_prefix}-', suffix='.command', dir=str(base_dir))
    script = Path(name)
    try:
        os.fchmod(fd, 0o700)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(command_script_bytes(argv, cwd=cwd, env=env, self_delete=True))
    except BaseException:
        script.unlink(missing_ok=True)
        raise
    fn = runner or subprocess.Popen
    fn(
        [_OPEN, '-a', 'Terminal', str(script)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return script


def write_app_bundle_launcher(
    bundle_path: Path,
    *,
    title: str,
    bundle_id: str,
    exec_argv: list[str],
    icon_icns: Path | bytes | None = None,
    terminal: bool = False,
) -> str:
    """Create a lightweight .app launcher bundle and return its launcher SHA-256 hex."""
    contents = bundle_path / 'Contents'
    macos_dir = contents / 'MacOS'
    resources = contents / 'Resources'
    macos_dir.mkdir(parents=True, exist_ok=True)
    resources.mkdir(parents=True, exist_ok=True)

    launcher_name = 'launcher'
    launcher_path = macos_dir / launcher_name
    if terminal:
        cmd_path = resources / 'run.command'
        cmd_bytes = command_script_bytes(exec_argv)
        cmd_path.write_bytes(cmd_bytes)
        os.chmod(cmd_path, 0o755)
        launcher_bytes = (
            '#!/bin/sh\n'
            f'exec {_OPEN} -a Terminal "$(dirname "$0")/../Resources/run.command"\n'
        ).encode('utf-8')
    else:
        launcher_bytes = command_script_bytes(exec_argv)

    launcher_path.write_bytes(launcher_bytes)
    os.chmod(launcher_path, 0o755)

    plist: dict[str, object] = {
        'CFBundleDevelopmentRegion': 'zh_CN',
        'CFBundleDisplayName': title,
        'CFBundleExecutable': launcher_name,
        'CFBundleIdentifier': bundle_id,
        'CFBundleInfoDictionaryVersion': '6.0',
        'CFBundleName': title,
        'CFBundlePackageType': 'APPL',
        'CFBundleShortVersionString': '1.0.0',
        'CFBundleVersion': '1',
        'LSUIElement': False,
        'NSHighResolutionCapable': True,
    }
    if icon_icns is not None:
        icns_target = resources / 'aurelis.icns'
        if isinstance(icon_icns, (bytes, bytearray)):
            icns_target.write_bytes(bytes(icon_icns))
        elif Path(icon_icns).is_file():
            shutil.copy2(icon_icns, icns_target)
        if icns_target.is_file():
            plist['CFBundleIconFile'] = 'aurelis'

    (contents / 'Info.plist').write_bytes(plistlib.dumps(plist))
    return hashlib.sha256(launcher_bytes).hexdigest()


def remove_app_bundle(bundle_path: Path) -> bool:
    """Safely remove a managed .app bundle directory (never follows symlinks)."""
    if bundle_path.is_symlink() or not bundle_path.is_dir():
        return False
    shutil.rmtree(bundle_path)
    return True


def detect_macos_apps(
    home: Path | None = None,
    *,
    roots: tuple[Path, ...] | None = None,
) -> dict[str, Path]:
    """Detect installed macOS desktop apps under /Applications and ~/Applications."""
    base_home = home or Path.home()
    search_roots = roots if roots is not None else (Path('/Applications'), base_home / 'Applications')
    found: dict[str, Path] = {}
    for app_id, rel_paths in _MAC_APP_SPECS:
        for root in search_roots:
            for rel in rel_paths:
                cand = root / rel
                try:
                    if cand.is_file() and os.access(cand, os.X_OK):
                        found[app_id] = cand
                        break
                except OSError:
                    continue
            if app_id in found:
                break
    return found


def list_network_services(*, runner=None) -> list[str]:
    """List enabled macOS network services, excluding Tailscale/Thunderbolt Bridge."""
    try:
        res = _run(runner, [_NETWORKSETUP, '-listallnetworkservices'], timeout=5)
    except (OSError, subprocess.SubprocessError):
        return []
    if getattr(res, 'returncode', 1) != 0:
        return []
    services: list[str] = []
    for raw in (getattr(res, 'stdout', '') or '').splitlines():
        name = raw.strip()
        if not name or name.startswith('*') or name.startswith('An asterisk'):
            continue
        if any(name.startswith(prefix) for prefix in _SKIP_SERVICE_PREFIXES):
            continue
        services.append(name)
    return services


def _hardware_port_map(*, runner=None) -> dict[str, str]:
    """Map BSD interface name (e.g. en0) -> macOS network service name (e.g. Wi-Fi)."""
    try:
        res = _run(runner, [_NETWORKSETUP, '-listallhardwareports'], timeout=5)
    except (OSError, subprocess.SubprocessError):
        return {}
    if getattr(res, 'returncode', 1) != 0:
        return {}
    mapping: dict[str, str] = {}
    current_port: str | None = None
    for raw in (getattr(res, 'stdout', '') or '').splitlines():
        line = raw.strip()
        if line.startswith('Hardware Port:'):
            current_port = line.split(':', 1)[1].strip()
        elif line.startswith('Device:') and current_port:
            dev = line.split(':', 1)[1].strip()
            if dev:
                mapping[dev] = current_port
            current_port = None
    return mapping


def primary_network_services(*, runner=None) -> list[str]:
    """Identify the active primary macOS network service(s), falling back to Wi-Fi/Ethernet."""
    enabled = list_network_services(runner=runner)
    if not enabled:
        return []
    port_map = _hardware_port_map(runner=runner)
    try:
        res = _run(runner, [_ROUTE, '-n', 'get', 'default'], timeout=5)
        if getattr(res, 'returncode', 1) == 0:
            match = re.search(r'^\s*interface:\s*(\S+)\s*$', getattr(res, 'stdout', '') or '', re.MULTILINE)
            if match:
                svc = port_map.get(match.group(1))
                if svc and svc in enabled:
                    return [svc]
    except (OSError, subprocess.SubprocessError):
        pass
    preferred = [name for name in enabled if name in ('Wi-Fi', 'Ethernet')]
    return preferred or enabled[:1]


def _parse_scutil_proxy(text: str) -> dict:
    """Parse `scutil --proxy` output into a flat dictionary."""
    data: dict[str, object] = {}
    in_exceptions = False
    exceptions: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if in_exceptions:
            if line == '}':
                in_exceptions = False
                data['ExceptionsList'] = exceptions
                continue
            m_item = re.match(r'^\d+\s*:\s*(.+)$', line)
            if m_item:
                exceptions.append(m_item.group(1).strip())
            continue
        if line.startswith('ExceptionsList') and '<array>' in line:
            in_exceptions = True
            exceptions = []
            continue
        m_kv = re.match(r'^([A-Za-z0-9]+)\s*:\s*(.+)$', line)
        if m_kv:
            data[m_kv.group(1)] = m_kv.group(2).strip()
    return data


def read_macos_system_proxy(*, runner=None) -> dict:
    """Read current macOS system proxy settings via `scutil --proxy` (read-only)."""
    empty = {
        'enabled': False,
        'proxy_server': None,
        'host': None,
        'port': None,
        'proxy_override': None,
        'pac_enabled': False,
        'pac_url': None,
    }
    try:
        res = _run(runner, [_SCUTIL, '--proxy'], timeout=5)
    except (OSError, subprocess.SubprocessError):
        return empty
    if getattr(res, 'returncode', 1) != 0:
        return empty
    parsed = _parse_scutil_proxy(getattr(res, 'stdout', '') or '')
    pac_enabled = str(parsed.get('ProxyAutoConfigEnable') or '0') == '1'
    pac_url = str(parsed.get('ProxyAutoConfigURLString') or '').strip() or None
    exceptions = parsed.get('ExceptionsList')
    override = ','.join(exceptions) if isinstance(exceptions, list) and exceptions else None

    http_on = str(parsed.get('HTTPEnable') or '0') == '1'
    https_on = str(parsed.get('HTTPSEnable') or '0') == '1'
    if http_on:
        host = str(parsed.get('HTTPProxy') or '').strip().lower() or None
        port_raw = str(parsed.get('HTTPPort') or '').strip()
    elif https_on:
        host = str(parsed.get('HTTPSProxy') or '').strip().lower() or None
        port_raw = str(parsed.get('HTTPSPort') or '').strip()
    else:
        host, port_raw = None, ''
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
        'proxy_override': override,
        'pac_enabled': pac_enabled,
        'pac_url': pac_url,
    }


def disabled_macos_proxy_snapshot() -> dict:
    """Return a clean disabled snapshot representation for macOS services."""
    return {'services': {}}


def is_aurelis_macos_proxy_snapshot(snapshot: dict | None, managed_ports: set[int]) -> bool:
    """Return True if a stored macOS snapshot points to an AURELIS loopback port."""
    if not isinstance(snapshot, dict) or not snapshot:
        return False
    services = snapshot.get('services')
    if isinstance(services, dict):
        for entry in services.values():
            if not isinstance(entry, dict):
                continue
            for key in ('webproxy', 'securewebproxy'):
                sec = entry.get(key) or {}
                if (
                    sec.get('enabled')
                    and str(sec.get('server') or '').lower() in ('127.0.0.1', 'localhost', '::1')
                    and sec.get('port') in managed_ports
                ):
                    return True
    return False


def _parse_networksetup_proxy(text: str) -> dict:
    out = {'enabled': False, 'server': '', 'port': None}
    for raw in text.splitlines():
        if ':' not in raw:
            continue
        key, val = raw.split(':', 1)
        k = key.strip().lower()
        v = val.strip()
        if k == 'enabled':
            out['enabled'] = v.lower() == 'yes'
        elif k == 'server':
            out['server'] = v
        elif k == 'port':
            try:
                out['port'] = int(v)
            except ValueError:
                out['port'] = None
    return out


def _parse_networksetup_pac(text: str) -> dict:
    out = {'enabled': False, 'url': ''}
    for raw in text.splitlines():
        if ':' not in raw:
            continue
        key, val = raw.split(':', 1)
        k = key.strip().lower()
        v = val.strip()
        if k == 'enabled':
            out['enabled'] = v.lower() == 'yes'
        elif k == 'url':
            out['url'] = '' if v == '(null)' else v
    return out


def _parse_networksetup_bypass(text: str) -> list[str]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lines and lines[0].startswith("There aren't any bypass domains"):
        return []
    return lines


def find_aurelis_proxy_services(managed_ports: set[int], *, runner=None) -> list[str]:
    """Return enabled macOS network services whose HTTP/HTTPS proxy points to an AURELIS loopback port."""
    ports = {int(p) for p in (managed_ports or set()) if p}
    if not ports:
        return []
    matched: list[str] = []
    for svc in list_network_services(runner=runner):
        info = _snapshot_service(svc, runner=runner)
        for key in ('webproxy', 'securewebproxy'):
            sec = info.get(key) or {}
            if (
                sec.get('enabled')
                and str(sec.get('server') or '').lower() in ('127.0.0.1', 'localhost', '::1')
                and sec.get('port') in ports
            ):
                matched.append(svc)
                break
    return matched


def _snapshot_service(service: str, *, runner=None) -> dict:
    wp = _run(runner, [_NETWORKSETUP, '-getwebproxy', service])
    swp = _run(runner, [_NETWORKSETUP, '-getsecurewebproxy', service])
    pac = _run(runner, [_NETWORKSETUP, '-getautoproxyurl', service])
    bp = _run(runner, [_NETWORKSETUP, '-getproxybypassdomains', service])
    return {
        'webproxy': _parse_networksetup_proxy(getattr(wp, 'stdout', '') or '') if getattr(wp, 'returncode', 1) == 0 else {'enabled': False, 'server': '', 'port': None},
        'securewebproxy': _parse_networksetup_proxy(getattr(swp, 'stdout', '') or '') if getattr(swp, 'returncode', 1) == 0 else {'enabled': False, 'server': '', 'port': None},
        'autoproxy': _parse_networksetup_pac(getattr(pac, 'stdout', '') or '') if getattr(pac, 'returncode', 1) == 0 else {'enabled': False, 'url': ''},
        'bypass': _parse_networksetup_bypass(getattr(bp, 'stdout', '') or '') if getattr(bp, 'returncode', 1) == 0 else [],
    }


def apply_macos_system_proxy(
    mixed_port: int,
    bypass_hosts: list[str] | None = None,
    *,
    previous_snapshot: dict | None = None,
    forbidden_snapshot_ports: set[int] | None = None,
    services: list[str] | None = None,
    runner=None,
) -> dict:
    """Apply HTTP/HTTPS proxy to active macOS network service(s) and save reversible snapshot."""
    bypass = list(bypass_hosts or ['aurelisapi.com'])
    if 'aurelisapi.com' not in bypass:
        bypass.insert(0, 'aurelisapi.com')
    forbidden = {int(p) for p in (forbidden_snapshot_ports or set()) if p}
    forbidden.add(int(mixed_port))

    targets = list(services) if services is not None else primary_network_services(runner=runner)
    if not targets:
        return {'applied': False, 'platform': 'macos', 'snapshot': disabled_macos_proxy_snapshot()}

    if isinstance(previous_snapshot, dict) and previous_snapshot and not is_aurelis_macos_proxy_snapshot(previous_snapshot, forbidden):
        snapshot = dict(previous_snapshot)
    else:
        snapshot = {'services': {svc: _snapshot_service(svc, runner=runner) for svc in targets}}

    bypass_list = ['localhost', '127.0.0.1', '::1', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '*.local', '169.254/16']
    for host in bypass:
        for item in (host, f'*.{host}'):
            if item not in bypass_list:
                bypass_list.append(item)

    port_str = str(int(mixed_port))
    ok = True
    for svc in targets:
        cmds = (
            [_NETWORKSETUP, '-setwebproxy', svc, '127.0.0.1', port_str],
            [_NETWORKSETUP, '-setsecurewebproxy', svc, '127.0.0.1', port_str],
            [_NETWORKSETUP, '-setwebproxystate', svc, 'on'],
            [_NETWORKSETUP, '-setsecurewebproxystate', svc, 'on'],
            [_NETWORKSETUP, '-setproxybypassdomains', svc, *bypass_list],
        )
        for cmd in cmds:
            res = _run(runner, cmd, timeout=8)
            if getattr(res, 'returncode', 1) != 0:
                ok = False
                break
        if not ok:
            break
    return {
        'applied': ok,
        'platform': 'macos',
        'proxy_server': f'127.0.0.1:{port_str}',
        'services': targets,
        'snapshot': snapshot,
    }


def restore_macos_system_proxy(proxy_record: dict | None, *, runner=None) -> bool:
    """Restore saved macOS per-service proxy, bypass domains, and PAC state."""
    if not isinstance(proxy_record, dict) or not proxy_record.get('applied'):
        return False
    snapshot = proxy_record.get('snapshot')
    if not isinstance(snapshot, dict):
        return False
    services_map = snapshot.get('services')
    if not isinstance(services_map, dict):
        if proxy_record.get('services'):
            services_map = {}
        else:
            return False

    record_services = list(proxy_record.get('services') or [])
    if services_map:
        targets = list(dict.fromkeys([*services_map.keys(), *record_services]))
    else:
        targets = record_services or primary_network_services(runner=runner)
    if not targets:
        return False
    for svc in targets:
        saved = services_map.get(svc)
        if not isinstance(saved, dict):
            # Emergency recovery without a saved snapshot: disable HTTP/HTTPS proxy only, preserving PAC and bypass.
            _run(runner, [_NETWORKSETUP, '-setwebproxystate', svc, 'off'])
            _run(runner, [_NETWORKSETUP, '-setsecurewebproxystate', svc, 'off'])
            continue
        wp = saved.get('webproxy') or {}
        if wp.get('enabled') and wp.get('server') and wp.get('port'):
            _run(runner, [_NETWORKSETUP, '-setwebproxy', svc, str(wp['server']), str(int(wp['port']))])
            _run(runner, [_NETWORKSETUP, '-setwebproxystate', svc, 'on'])
        else:
            _run(runner, [_NETWORKSETUP, '-setwebproxystate', svc, 'off'])

        swp = saved.get('securewebproxy') or {}
        if swp.get('enabled') and swp.get('server') and swp.get('port'):
            _run(runner, [_NETWORKSETUP, '-setsecurewebproxy', svc, str(swp['server']), str(int(swp['port']))])
            _run(runner, [_NETWORKSETUP, '-setsecurewebproxystate', svc, 'on'])
        else:
            _run(runner, [_NETWORKSETUP, '-setsecurewebproxystate', svc, 'off'])

        if 'autoproxy' in saved:
            pac = saved.get('autoproxy') or {}
            if pac.get('url'):
                _run(runner, [_NETWORKSETUP, '-setautoproxyurl', svc, str(pac['url'])])
            _run(runner, [_NETWORKSETUP, '-setautoproxystate', svc, 'on' if pac.get('enabled') else 'off'])

        if 'bypass' in saved:
            bypass = saved.get('bypass')
            if isinstance(bypass, list) and bypass:
                _run(runner, [_NETWORKSETUP, '-setproxybypassdomains', svc, *[str(x) for x in bypass]])
            else:
                _run(runner, [_NETWORKSETUP, '-setproxybypassdomains', svc, 'Empty'])
    return True


def find_loopback_port_owner_macos(port: int, *, runner=None) -> tuple[int | None, str | None]:
    """Identify (pid, command) listening on a TCP port using /usr/sbin/lsof."""
    try:
        res = _run(runner, [_LSOF, '-nP', f'-iTCP:{int(port)}', '-sTCP:LISTEN', '-Fpc'], timeout=6)
    except (OSError, subprocess.SubprocessError):
        return None, None
    if getattr(res, 'returncode', 1) != 0:
        return None, None
    pid: int | None = None
    cmd: str | None = None
    for raw in (getattr(res, 'stdout', '') or '').splitlines():
        if raw.startswith('p') and raw[1:].isdigit() and pid is None:
            pid = int(raw[1:])
        elif raw.startswith('c') and cmd is None:
            cmd = raw[1:].strip() or None
    return pid, cmd


def darwin_uplink(server: str, *, runner=None) -> str | None:
    """Return physical en* interface only when server routes through a utun* proxy tunnel."""
    try:
        res = _run(runner, [_ROUTE, '-n', 'get', server], timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if getattr(res, 'returncode', 1) != 0:
        return None
    match = re.search(r'^\s*interface:\s*(\S+)\s*$', getattr(res, 'stdout', '') or '', re.MULTILINE)
    if not match or not _PROXY_TUN_RE.fullmatch(match.group(1)):
        return None
    port_map = _hardware_port_map(runner=runner)
    physical = sorted(dev for dev, svc in port_map.items() if dev.startswith('en') and svc in ('Ethernet', 'Wi-Fi'))
    if not physical:
        return None
    # Prefer Ethernet if listed, otherwise first Wi-Fi en* device.
    for dev in physical:
        if port_map.get(dev) == 'Ethernet':
            return dev
    return physical[0]


def _launch_agent_path(line_id: str, *, home: Path | None = None, launch_agents_dir: Path | None = None) -> Path:
    base = launch_agents_dir or ((home or Path.home()) / 'Library/LaunchAgents')
    return base / f'{_LAUNCH_AGENT_PREFIX}{line_id}.plist'


def install_launch_agent(
    line_id: str,
    *,
    archive_path: Path | None = None,
    home: Path | None = None,
    python_executable: str | None = None,
    launch_agents_dir: Path | None = None,
) -> dict:
    """Write a per-user LaunchAgent plist for login autostart of fixed egress."""
    base_home = home or Path.home()
    plist_path = _launch_agent_path(line_id, home=base_home, launch_agents_dir=launch_agents_dir)
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    log_dir = logs_dir(base_home)
    log_dir.mkdir(parents=True, exist_ok=True)
    label = f'{_LAUNCH_AGENT_PREFIX}{line_id}'
    if archive_path is not None:
        py = python_executable or sys.executable
        program_args = [str(py), '-B', '-I', str(archive_path), '--egress-ensure', line_id]
    else:
        program_args = ['aurelis-setup', '--source', line_id, 'egress', 'start']
    payload = {
        'Label': label,
        'ProgramArguments': program_args,
        'EnvironmentVariables': {'PYTHONDONTWRITEBYTECODE': '1'},
        'RunAtLoad': True,
        'StandardOutPath': str(log_dir / f'egress-{line_id}.log'),
        'StandardErrorPath': str(log_dir / f'egress-{line_id}.err.log'),
    }
    raw = plistlib.dumps(payload)
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{plist_path.name}.tmp-', dir=str(plist_path.parent))
    tmp = Path(tmp_name)
    try:
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, 'wb') as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, plist_path)
    finally:
        tmp.unlink(missing_ok=True)
    return {
        'installed': True,
        'platform': 'macos',
        'label': label,
        'path': str(plist_path),
        'command': ' '.join(shlex.quote(a) for a in program_args),
    }


def remove_launch_agent(
    line_id: str,
    *,
    home: Path | None = None,
    launch_agents_dir: Path | None = None,
    runner=None,
) -> bool:
    """Boot out (best effort) and remove a managed LaunchAgent plist."""
    plist_path = _launch_agent_path(line_id, home=home, launch_agents_dir=launch_agents_dir)
    if not plist_path.is_file():
        return False
    if launch_agents_dir is None and hasattr(os, 'getuid'):
        try:
            _run(runner, [_LAUNCHCTL, 'bootout', f'gui/{os.getuid()}', str(plist_path)], timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        plist_path.unlink()
        return True
    except OSError:
        return False


def remove_all_launch_agents(
    *,
    home: Path | None = None,
    launch_agents_dir: Path | None = None,
    runner=None,
) -> list[str]:
    """Remove every com.aurelisapi.egress.*.plist LaunchAgent."""
    base = launch_agents_dir or ((home or Path.home()) / 'Library/LaunchAgents')
    removed: list[str] = []
    if not base.is_dir():
        return removed
    for path in sorted(base.glob(f'{_LAUNCH_AGENT_PREFIX}*.plist')):
        if launch_agents_dir is None and hasattr(os, 'getuid'):
            try:
                _run(runner, [_LAUNCHCTL, 'bootout', f'gui/{os.getuid()}', str(path)], timeout=5)
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            path.unlink()
            removed.append(path.name)
        except OSError:
            pass
    return removed


def sync_clock_macos(before: dict, check_fn, *, runner=None, sleep_fn=time.sleep) -> dict:
    """Sync system clock on macOS when root, otherwise return System Settings guidance."""
    is_root = hasattr(os, 'geteuid') and os.geteuid() == 0
    if not is_root:
        return {
            'ok': False,
            'cancelled': False,
            'method': 'macos-settings',
            'before': before,
            'after': before,
            'detail': '请在「系统设置 → 通用 → 日期与时间」中开启「自动设置时间和日期」。',
        }
    try:
        res = _run(runner, [_SNTP, '-sS', 'time.apple.com'], timeout=15)
    except (OSError, subprocess.SubprocessError):
        return {
            'ok': False,
            'cancelled': False,
            'method': 'sntp',
            'before': before,
            'after': before,
            'detail': '系统时间校准失败，请在「系统设置 → 通用 → 日期与时间」中开启自动对时。',
        }
    rc = getattr(res, 'returncode', 1)
    sleep_fn(1.0)
    after = check_fn()
    ok = bool(rc == 0 and (not after.get('ok') or not after.get('skewed')))
    return {
        'ok': ok,
        'cancelled': False,
        'method': 'sntp',
        'before': before,
        'after': after,
        'detail': '系统时间已自动校准。' if ok else '自动校准未生效，请在「系统设置 → 通用 → 日期与时间」中开启自动对时。',
    }


def _pack_icns_from_pngs(png_chunks: list[tuple[bytes, bytes]]) -> bytes:
    """Pack PNG payloads into a valid Apple ICNS container using stdlib only."""
    body = b''.join(chunk_type + struct.pack('>I', len(data) + 8) + data for chunk_type, data in png_chunks)
    return b'icns' + struct.pack('>I', len(body) + 8) + body


def build_icns(source_png_or_ico: Path | bytes | None, out_icns: Path) -> Path:
    """Build a valid .icns file using sips/iconutil on macOS or pure-Python PNG-in-ICNS."""
    out_icns.parent.mkdir(parents=True, exist_ok=True)
    if (
        sys.platform == 'darwin'
        and source_png_or_ico is not None
        and not isinstance(source_png_or_ico, (bytes, bytearray))
        and Path(source_png_or_ico).is_file()
        and Path(_SIPS).is_file()
        and Path(_ICONUTIL).is_file()
    ):
        with tempfile.TemporaryDirectory(prefix='aurelis-icns-') as td:
            work = Path(td)
            iconset = work / 'aurelis.iconset'
            iconset.mkdir()
            src = Path(source_png_or_ico)
            base_png = work / 'base.png'
            if src.suffix.lower() == '.png':
                shutil.copy2(src, base_png)
            else:
                res = subprocess.run([_SIPS, '-s', 'format', 'png', str(src), '--out', str(base_png)],
                                     capture_output=True, check=False)
                if res.returncode != 0 or not base_png.is_file():
                    base_png = None
            if base_png is not None and base_png.is_file():
                sizes = (
                    (16, 'icon_16x16.png'), (32, 'icon_16x16@2x.png'),
                    (32, 'icon_32x32.png'), (64, 'icon_32x32@2x.png'),
                    (128, 'icon_128x128.png'), (256, 'icon_128x128@2x.png'),
                    (256, 'icon_256x256.png'), (512, 'icon_256x256@2x.png'),
                    (512, 'icon_512x512.png'), (1024, 'icon_512x512@2x.png'),
                )
                ok = True
                for px, filename in sizes:
                    r = subprocess.run([_SIPS, '-z', str(px), str(px), str(base_png), '--out', str(iconset / filename)],
                                       capture_output=True, check=False)
                    if r.returncode != 0:
                        ok = False
                        break
                if ok:
                    r = subprocess.run([_ICONUTIL, '-c', 'icns', str(iconset), '-o', str(out_icns)],
                                       capture_output=True, check=False)
                    if r.returncode == 0 and out_icns.is_file():
                        return out_icns

    # Fallback: wrap PNG bytes directly in ICNS (ic07 = 128x128 PNG, ic08 = 256x256 PNG).
    png_bytes: bytes | None = None
    if isinstance(source_png_or_ico, (bytes, bytearray)):
        png_bytes = bytes(source_png_or_ico)
    elif source_png_or_ico is not None and Path(source_png_or_ico).is_file():
        raw = Path(source_png_or_ico).read_bytes()
        if raw.startswith(b'\x89PNG\r\n\x1a\n'):
            png_bytes = raw
    if png_bytes is None:
        import ui_theme
        png_bytes = base64.b64decode(ui_theme.BRAND_PNG_48)
    out_icns.write_bytes(_pack_icns_from_pngs([(b'ic07', png_bytes)]))
    return out_icns


def mouse_wheel_units(event, *, sys_platform: str | None = None) -> int:
    """Convert a Tk MouseWheel / Button-4 / Button-5 event into scroll units."""
    if getattr(event, 'num', None) == 4:
        return -3
    if getattr(event, 'num', None) == 5:
        return 3
    delta = getattr(event, 'delta', 0) or 0
    if not delta:
        return 0
    if (sys_platform or sys.platform) == 'darwin':
        return -int(delta) if abs(delta) >= 1 else (-1 if delta > 0 else 1)
    return -int(delta / 120) if abs(delta) >= 120 else (-1 if delta > 0 else 1)
