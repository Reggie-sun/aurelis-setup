"""Detect, install, configure, and reversibly clean up Clash Verge Rev and FlClash on Windows & Linux."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import webbrowser

CLASH_VERGE_ID = 'clash-verge'
FLCLASH_ID = 'flclash'
VALID_CLIENTS = (CLASH_VERGE_ID, FLCLASH_ID)
VALID_MODES = ('isolated-browser', 'system-proxy', 'tun')
COMMON_LOCAL_PROXY_PORTS = (7890, 7891, 7897, 7898, 10808, 10809, 20171)


@dataclass(frozen=True)
class ProxyClientSpec:
    id: str
    label: str
    winget_id: str
    releases_url: str
    scheme: str


CLIENT_SPECS = {
    CLASH_VERGE_ID: ProxyClientSpec(
        id=CLASH_VERGE_ID,
        label='Clash Verge Rev',
        winget_id='ClashVergeRev.ClashVergeRev',
        releases_url='https://github.com/clash-verge-rev/clash-verge-rev/releases/latest',
        scheme='clash',
    ),
    FLCLASH_ID: ProxyClientSpec(
        id=FLCLASH_ID,
        label='FlClash',
        winget_id='chen08209.FlClash',
        releases_url='https://github.com/concord-net/FlClash/releases/latest',
        scheme='flclash',
    ),
}


def _is_windows(os_name: str | None = None) -> bool:
    return (os_name or os.name) == 'nt'


def _win_env_get(env: Mapping[str, str], key: str) -> str | None:
    """Case-insensitive env lookup for Windows dicts (e.g. dict(os.environ))."""
    if key in env:
        return env[key] or None
    upper = key.upper()
    if upper in env:
        return env[upper] or None
    target = key.casefold()
    for name, value in env.items():
        if name.casefold() == target:
            return value or None
    return None


def _atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{path.name}.tmp-', dir=path.parent)
    tmp = Path(tmp_name)
    try:
        if os.name != 'nt':
            os.fchmod(fd, mode)
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _safe_win_which(name: str, win_path: str | None) -> Path | None:
    """Resolve a Windows executable from explicit absolute PATH directories only (never CWD)."""
    if not win_path:
        return None
    for raw_dir in str(win_path).split(';'):
        entry = raw_dir.strip().strip('"')
        if not entry or entry in ('.', '.\\', './'):
            continue
        if not (re.match(r'^[A-Za-z]:[\\/]', entry) or entry.startswith('/')):
            continue
        cand = Path(entry) / name
        if cand.is_file():
            return cand
    return None


def _resolve_posix_system_bin(name: str) -> str | None:
    for directory in ('/usr/bin', '/bin', '/usr/sbin', '/sbin'):
        cand = os.path.join(directory, name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _clean_privileged_posix_env() -> dict[str, str]:
    env = {
        k: v for k, v in os.environ.items()
        if k in ('DISPLAY', 'WAYLAND_DISPLAY', 'XAUTHORITY', 'DBUS_SESSION_BUS_ADDRESS', 'XDG_RUNTIME_DIR', 'LANG', 'LC_ALL', 'HOME', 'USER')
    }
    env['PATH'] = '/usr/sbin:/usr/bin:/sbin:/bin'
    return env


def _clean_installer_env() -> dict[str, str]:
    return {
        name: value for name, value in os.environ.items()
        if not name.upper().startswith(('AURELIS_', 'NPM_CONFIG_'))
        and not name.upper().endswith(('_API_KEY', '_ACCESS_TOKEN', '_AUTH_TOKEN'))
    }


def clash_verge_data_dir(home: Path | None = None, *, env: dict[str, str] | None = None, os_name: str | None = None) -> Path:
    home = home or Path.home()
    env = env if env is not None else os.environ
    if _is_windows(os_name):
        base = Path(_win_env_get(env, 'APPDATA') or home / 'AppData/Roaming')
        return base / 'io.github.clash-verge-rev.clash-verge-rev'
    if sys.platform == 'darwin':
        return home / 'Library/Application Support/io.github.clash-verge-rev.clash-verge-rev'
    xdg = env.get('XDG_DATA_HOME')
    base = Path(xdg) if xdg and Path(xdg).is_absolute() else home / '.local/share'
    return base / 'io.github.clash-verge-rev.clash-verge-rev'


def flclash_data_dir(home: Path | None = None, *, env: dict[str, str] | None = None, os_name: str | None = None) -> Path:
    home = home or Path.home()
    env = env if env is not None else os.environ
    if _is_windows(os_name):
        roaming = Path(_win_env_get(env, 'APPDATA') or home / 'AppData/Roaming') / 'com.follow/clash'
        local = Path(_win_env_get(env, 'LOCALAPPDATA') or home / 'AppData/Local') / 'com.follow/clash'
        if local.exists() and not roaming.exists():
            return local
        return roaming
    if sys.platform == 'darwin':
        return home / 'Library/Application Support/com.follow.clash'
    xdg_data = env.get('XDG_DATA_HOME')
    data_base = Path(xdg_data) if xdg_data and Path(xdg_data).is_absolute() else home / '.local/share'
    primary = data_base / 'com.follow/clash'
    alt = home / '.config/com.follow/clash'
    if alt.exists() and not primary.exists():
        return alt
    return primary


def detect_client_binary(client_id: str, home: Path | None = None, *, env: dict[str, str] | None = None, os_name: str | None = None) -> Path | None:
    home = home or Path.home()
    env = env if env is not None else os.environ
    if client_id not in CLIENT_SPECS:
        return None
    if _is_windows(os_name):
        local = Path(_win_env_get(env, 'LOCALAPPDATA') or home / 'AppData/Local')
        roots = [local / 'Programs', local]
        for key in ('ProgramFiles', 'ProgramFiles(x86)'):
            if val := _win_env_get(env, key):
                roots.append(Path(val))
        if client_id == CLASH_VERGE_ID:
            rels = ('Clash Verge/clash-verge.exe', 'Clash Verge Rev/clash-verge.exe', 'clash-verge/clash-verge.exe')
            which_names = ('clash-verge.exe', 'clash-verge')
        else:
            rels = ('FlClash/FlClash.exe', 'FlClash/flclash.exe')
            which_names = ('FlClash.exe', 'flclash.exe')
        for root in roots:
            for rel in rels:
                cand = root / rel
                if cand.is_file():
                    return cand
        win_path = _win_env_get(env, 'PATH')
        for name in which_names:
            if found := _safe_win_which(name, win_path):
                return found
        return None

    if sys.platform == 'darwin':
        if client_id == CLASH_VERGE_ID:
            candidates = (
                Path('/Applications/Clash Verge.app/Contents/MacOS/clash-verge'),
                home / 'Applications/Clash Verge.app/Contents/MacOS/clash-verge',
                Path('/opt/homebrew/bin/clash-verge'),
                Path('/usr/local/bin/clash-verge'),
            )
            which_names = ('clash-verge', 'clash-verge-rev')
        else:
            candidates = (
                Path('/Applications/FlClash.app/Contents/MacOS/FlClash'),
                home / 'Applications/FlClash.app/Contents/MacOS/FlClash',
                Path('/opt/homebrew/bin/flclash'),
                Path('/usr/local/bin/flclash'),
            )
            which_names = ('flclash', 'FlClash')
    elif client_id == CLASH_VERGE_ID:
        candidates = (
            Path('/usr/bin/clash-verge'),
            Path('/usr/local/bin/clash-verge'),
            home / '.local/bin/clash-verge',
        )
        which_names = ('clash-verge', 'clash-verge-rev')
    else:
        candidates = (
            Path('/usr/bin/flclash'),
            Path('/usr/bin/FlClash'),
            Path('/usr/local/bin/flclash'),
            home / '.local/bin/flclash',
            home / '.local/bin/FlClash',
        )
        which_names = ('flclash', 'FlClash')
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand
    for name in which_names:
        if found := shutil.which(name, path=env.get('PATH')):
            return Path(found)
    return None


def detect_installed_clients(home: Path | None = None, *, env: dict[str, str] | None = None, os_name: str | None = None) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for cid in VALID_CLIENTS:
        binary = detect_client_binary(cid, home, env=env, os_name=os_name)
        if binary is not None:
            found[cid] = binary
    return found


def detect_existing_local_proxies(ports: tuple[int, ...] = COMMON_LOCAL_PROXY_PORTS, *, timeout: float = 0.25) -> list[int]:
    """Probe loopback-only ports to detect an existing user proxy for optional dialer-proxy chaining."""
    active: list[int] = []
    for port in ports:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            if sock.connect_ex(('127.0.0.1', port)) == 0:
                active.append(port)
        except OSError:
            pass
        finally:
            sock.close()
    return active


def install_proxy_client(
    client_id: str,
    *,
    home: Path | None = None,
    installer_deb: Path | None = None,
    open_browser=None,
    runner=None,
) -> str:
    """Install Clash Verge Rev or FlClash via WinGet (Windows) or verified .deb/official release (Linux)."""
    spec = CLIENT_SPECS.get(client_id)
    if spec is None:
        return 'unavailable'
    home = home or Path.home()
    if detect_client_binary(client_id, home) is not None:
        return 'installed'
    open_url = open_browser or webbrowser.open
    run_cmd = runner or subprocess.run

    if _is_windows():
        local_apps = Path(_win_env_get(os.environ, 'LOCALAPPDATA') or (home / 'AppData/Local')) / 'Microsoft/WindowsApps/winget.exe'
        win_path = _win_env_get(os.environ, 'PATH')
        winget = local_apps if local_apps.is_file() else (_safe_win_which('winget.exe', win_path) or _safe_win_which('winget', win_path))
        if not winget:
            return 'opened' if open_url(spec.releases_url) else 'unavailable'
        args = [
            str(winget), 'install', '--id', spec.winget_id, '--exact',
            '--source', 'winget', '--interactive', '--no-upgrade',
        ]
        try:
            res = run_cmd(args, cwd=home, env=_clean_installer_env(), check=False)
        except OSError:
            return 'failed'
        if getattr(res, 'returncode', 1) != 0:
            return 'failed'
        return 'installed' if detect_client_binary(client_id, home) is not None else 'failed'

    if sys.platform == 'darwin':
        return 'opened' if open_url(spec.releases_url) else 'manual'

    # Linux: install from a caller-provided .deb via fixed-path pkexec + apt-get, otherwise open official releases.
    if installer_deb is not None:
        deb = Path(installer_deb).resolve()
        if not deb.is_file() or deb.suffix != '.deb':
            return 'failed'
        pkexec = _resolve_posix_system_bin('pkexec')
        apt_get = _resolve_posix_system_bin('apt-get')
        if not pkexec or not apt_get:
            return 'unavailable'
        try:
            res = run_cmd(
                [pkexec, apt_get, '-o', 'DPkg::Lock::Timeout=30', 'install', '-y', str(deb)],
                env=_clean_privileged_posix_env(),
                check=False,
            )
        except OSError:
            return 'failed'
        if getattr(res, 'returncode', 1) != 0:
            return 'failed'
        return 'installed' if detect_client_binary(client_id, home) is not None else 'failed'

    if os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'):
        return 'opened' if open_url(spec.releases_url) else 'manual'
    return 'manual'


# --- Clash Verge Rev lossless stdlib YAML helpers (profiles.yaml & verge.yaml) ---

def _unquote_yaml_scalar(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        if val[0] == '"':
            try:
                return json.loads(val)
            except ValueError:
                return val[1:-1]
        return val[1:-1].replace("''", "'")
    return val


def _parse_profiles_yaml(text: str) -> tuple[str | None, list[str], list[tuple[str | None, list[str]]], list[str], str]:
    """Parse Clash Verge Rev profiles.yaml losslessly into (current, pre_items, item_blocks, post_items, item_indent)."""
    lines = text.splitlines()
    current: str | None = None
    pre_items: list[str] = []
    post_items: list[str] = []
    items: list[tuple[str | None, list[str]]] = []
    item_indent = ''

    in_items = False
    after_items = False
    cur_block: list[str] = []
    cur_uid: str | None = None

    def flush_block():
        nonlocal cur_block, cur_uid
        if cur_block:
            items.append((cur_uid, cur_block))
            cur_block = []
            cur_uid = None

    for line in lines:
        if not in_items and not after_items:
            m_cur = re.match(r'^current\s*:\s*(.*)$', line)
            if m_cur:
                raw_cur = m_cur.group(1).strip()
                current = None if raw_cur in ('', '~', 'null') else _unquote_yaml_scalar(raw_cur)
                continue
            if re.match(r'^items\s*:\s*(?:\[\s*\])?\s*(?:#.*)?$', line):
                in_items = True
                continue
            pre_items.append(line)
            continue

        if in_items:
            if line and not line[0].isspace() and not line.startswith('-') and not line.startswith('#'):
                flush_block()
                in_items = False
                after_items = True
                m_cur = re.match(r'^current\s*:\s*(.*)$', line)
                if m_cur:
                    raw_cur = m_cur.group(1).strip()
                    current = None if raw_cur in ('', '~', 'null') else _unquote_yaml_scalar(raw_cur)
                else:
                    post_items.append(line)
                continue

            m_start = re.match(r'^([ \t]*)-\s+(.*)$', line)
            if m_start and (not cur_block or len(m_start.group(1)) <= len(item_indent)):
                flush_block()
                if not item_indent and m_start.group(1):
                    item_indent = m_start.group(1)
                cur_block = [line]
                m_uid = re.match(r'^uid\s*:\s*(.+)$', m_start.group(2).strip())
                if m_uid:
                    cur_uid = _unquote_yaml_scalar(m_uid.group(1))
                continue

            if cur_block:
                cur_block.append(line)
                if cur_uid is None:
                    m_uid = re.match(r'^\s+uid\s*:\s*(.+)$', line)
                    if m_uid:
                        cur_uid = _unquote_yaml_scalar(m_uid.group(1))
            elif line.strip() == '' or line.lstrip().startswith('#'):
                continue
            continue

        m_cur = re.match(r'^current\s*:\s*(.*)$', line)
        if m_cur:
            raw_cur = m_cur.group(1).strip()
            current = None if raw_cur in ('', '~', 'null') else _unquote_yaml_scalar(raw_cur)
        else:
            post_items.append(line)

    flush_block()
    return current, pre_items, items, post_items, item_indent


def _render_profiles_yaml(
    current: str | None,
    pre_items: list[str],
    items: list[tuple[str | None, list[str]]],
    post_items: list[str],
) -> str:
    out: list[str] = []
    if current:
        out.append(f'current: {current}')
    out.extend(pre_items)
    if items:
        out.append('items:')
        for _, block in items:
            out.extend(block)
    else:
        out.append('items: []')
    out.extend(post_items)
    return '\n'.join(out).rstrip('\n') + '\n'


def _aurelis_profile_block(uid: str, name: str, filename: str, desc: str, indent: str = '') -> list[str]:
    pad = indent + '  '
    now = int(time.time())
    return [
        f'{indent}- uid: {uid}',
        f'{pad}type: local',
        f'{pad}name: {json.dumps(name, ensure_ascii=False)}',
        f'{pad}file: {filename}',
        f'{pad}desc: {json.dumps(desc, ensure_ascii=False)}',
        f'{pad}updated: {now}',
    ]


def _update_flat_yaml_keys(text: str, updates: dict[str, str | None]) -> tuple[str, dict[str, str | None]]:
    """Update top-level scalar keys in verge.yaml without altering any unrelated user lines."""
    lines = text.splitlines()
    previous: dict[str, str | None] = {k: None for k in updates}
    seen: set[str] = set()
    new_lines: list[str] = []

    for line in lines:
        matched_key = None
        for key in updates:
            m = re.match(rf'^{re.escape(key)}\s*:\s*(.*)$', line)
            if m:
                matched_key = key
                previous[key] = m.group(1).strip()
                seen.add(key)
                break
        if matched_key is not None:
            val = updates[matched_key]
            if val is not None:
                new_lines.append(f'{matched_key}: {val}')
        else:
            new_lines.append(line)

    for key, val in updates.items():
        if key not in seen and val is not None:
            new_lines.append(f'{key}: {val}')

    rendered = '\n'.join(new_lines).rstrip('\n') + '\n' if new_lines else ''
    return rendered, previous


def _system_proxy_bypass_value(bypass_hosts: list[str], *, os_name: str | None = None) -> str:
    entries = ['localhost', '127.0.0.1', '[::1]', '10.*', '172.16.*', '192.168.*', '*.local']
    for host in bypass_hosts:
        for item in (host, f'*.{host}'):
            if item not in entries:
                entries.append(item)
    sep = ';' if _is_windows(os_name) else ','
    return json.dumps(sep.join(entries), ensure_ascii=False)


def configure_clash_verge(
    line_id: str,
    profile_yaml: str,
    *,
    mixed_port: int,
    mode: str = 'isolated-browser',
    bypass_hosts: list[str] | None = None,
    data_dir: Path | None = None,
    state_dir: Path | None = None,
    previous_manifest: dict | None = None,
    os_name: str | None = None,
) -> dict:
    """Import AURELIS managed profile into Clash Verge Rev and configure system/TUN flags reversibly."""
    if mode not in VALID_MODES:
        raise ValueError(f'Invalid egress mode: {mode}')
    data_dir = data_dir or clash_verge_data_dir(os_name=os_name)
    profiles_dir = data_dir / 'profiles'
    profiles_dir.mkdir(parents=True, exist_ok=True)
    if os.name != 'nt':
        os.chmod(profiles_dir, 0o700)

    uid = f'aurelis-{line_id}'
    filename = f'{uid}.yaml'
    profile_file = profiles_dir / filename
    _atomic_write_text(profile_file, profile_yaml, mode=0o600)

    profiles_index = data_dir / 'profiles.yaml'
    existing_profiles_text = profiles_index.read_text(encoding='utf-8') if profiles_index.is_file() else ''
    prev_current, pre_items, items, post_items, indent = _parse_profiles_yaml(existing_profiles_text)

    # Preserve original pre-AURELIS current profile across reruns.
    saved_prev_current = (previous_manifest or {}).get('previous_current')
    if saved_prev_current is None and prev_current and prev_current != uid:
        saved_prev_current = prev_current

    block = _aurelis_profile_block(
        uid=uid,
        name=f'AURELIS · {line_id} 固定出口',
        filename=filename,
        desc='Managed by AURELIS Setup (fixed VPS egress)',
        indent=indent,
    )
    replaced = False
    new_items: list[tuple[str | None, list[str]]] = []
    for item_uid, item_lines in items:
        if item_uid == uid:
            new_items.append((uid, block))
            replaced = True
        else:
            new_items.append((item_uid, item_lines))
    if not replaced:
        new_items.append((uid, block))

    new_profiles_text = _render_profiles_yaml(uid, pre_items, new_items, post_items)

    # Save first-time backups in private state_dir if provided.
    if state_dir is not None:
        backup_dir = state_dir / 'backups'
        backup_dir.mkdir(parents=True, exist_ok=True)
        if profiles_index.is_file() and not (backup_dir / 'profiles.yaml.orig').exists():
            _atomic_write_text(backup_dir / 'profiles.yaml.orig', existing_profiles_text, mode=0o600)

    _atomic_write_text(profiles_index, new_profiles_text, mode=0o600)

    verge_path = data_dir / 'verge.yaml'
    existing_verge_text = verge_path.read_text(encoding='utf-8') if verge_path.is_file() else ''
    if state_dir is not None and verge_path.is_file() and not (state_dir / 'backups/verge.yaml.orig').exists():
        _atomic_write_text(state_dir / 'backups/verge.yaml.orig', existing_verge_text, mode=0o600)

    verge_updates: dict[str, str | None] = {
        'verge_mixed_port': str(int(mixed_port)),
        'enable_system_proxy': 'true' if mode == 'system-proxy' else 'false',
        'enable_tun_mode': 'true' if mode == 'tun' else 'false',
    }
    if mode == 'system-proxy':
        verge_updates['system_proxy_bypass'] = _system_proxy_bypass_value(bypass_hosts or ['aurelisapi.com'], os_name=os_name)

    new_verge_text, captured_verge_prev = _update_flat_yaml_keys(existing_verge_text, verge_updates)
    saved_verge_prev = (previous_manifest or {}).get('previous_verge_keys')
    if not isinstance(saved_verge_prev, dict):
        saved_verge_prev = captured_verge_prev
    else:
        for k, v in captured_verge_prev.items():
            saved_verge_prev.setdefault(k, v)

    _atomic_write_text(verge_path, new_verge_text, mode=0o600)

    return {
        'client': CLASH_VERGE_ID,
        'uid': uid,
        'data_dir': str(data_dir),
        'profile_file': str(profile_file),
        'profile_sha256': _sha256_text(profile_yaml),
        'profiles_index': str(profiles_index),
        'verge_path': str(verge_path),
        'verge_sha256': _sha256_text(new_verge_text),
        'previous_current': saved_prev_current,
        'previous_verge_keys': saved_verge_prev,
        'mode': mode,
        'mixed_port': int(mixed_port),
    }


def cleanup_clash_verge(manifest: dict) -> dict:
    """Reversibly remove only the AURELIS profile entry and restore pre-AURELIS settings."""
    uid = str(manifest.get('uid') or '')
    profile_file = Path(manifest['profile_file']) if manifest.get('profile_file') else None
    profiles_index = Path(manifest['profiles_index']) if manifest.get('profiles_index') else None
    verge_path = Path(manifest['verge_path']) if manifest.get('verge_path') else None
    removed_profile = False
    restored_verge = False

    if profile_file and profile_file.is_file():
        profile_file.unlink()
        removed_profile = True

    if profiles_index and profiles_index.is_file() and uid:
        raw = profiles_index.read_text(encoding='utf-8')
        current, pre_items, items, post_items, _ = _parse_profiles_yaml(raw)
        remaining = [(item_uid, block) for item_uid, block in items if item_uid != uid]
        remaining_uids = {item_uid for item_uid, _ in remaining if item_uid}
        new_current = current
        if current == uid:
            prev = manifest.get('previous_current')
            if prev and prev in remaining_uids:
                new_current = prev
            elif remaining:
                new_current = next((u for u, _ in remaining if u), None)
            else:
                new_current = None
        _atomic_write_text(profiles_index, _render_profiles_yaml(new_current, pre_items, remaining, post_items), mode=0o600)

    if verge_path and verge_path.is_file():
        current_verge = verge_path.read_text(encoding='utf-8')
        # Only restore verge.yaml keys automatically if user has not manually edited verge.yaml since setup.
        if manifest.get('verge_sha256') == _sha256_text(current_verge):
            prev_keys = manifest.get('previous_verge_keys')
            if isinstance(prev_keys, dict) and prev_keys:
                restored_text, _ = _update_flat_yaml_keys(current_verge, prev_keys)
                _atomic_write_text(verge_path, restored_text, mode=0o600)
                restored_verge = True

    return {'removed_profile': removed_profile, 'restored_verge': restored_verge}


def configure_flclash(
    line_id: str,
    profile_yaml: str,
    *,
    mixed_port: int,
    mode: str = 'isolated-browser',
    data_dir: Path | None = None,
    state_dir: Path | None = None,
    os_name: str | None = None,
) -> dict:
    """Write AURELIS managed Mihomo profile for FlClash and stage local import metadata."""
    if mode not in VALID_MODES:
        raise ValueError(f'Invalid egress mode: {mode}')
    data_dir = data_dir or flclash_data_dir(os_name=os_name)
    profiles_dir = data_dir / 'profiles'
    profiles_dir.mkdir(parents=True, exist_ok=True)
    if os.name != 'nt':
        os.chmod(profiles_dir, 0o700)

    uid = f'aurelis-{line_id}'
    profile_file = profiles_dir / f'{uid}.yaml'
    _atomic_write_text(profile_file, profile_yaml, mode=0o600)

    if state_dir is not None:
        _atomic_write_text(state_dir / f'{uid}.yaml', profile_yaml, mode=0o600)

    return {
        'client': FLCLASH_ID,
        'uid': uid,
        'data_dir': str(data_dir),
        'profile_file': str(profile_file),
        'profile_sha256': _sha256_text(profile_yaml),
        'mode': mode,
        'mixed_port': int(mixed_port),
    }


def cleanup_flclash(manifest: dict) -> dict:
    profile_file = Path(manifest['profile_file']) if manifest.get('profile_file') else None
    removed = False
    if profile_file and profile_file.is_file():
        profile_file.unlink()
        removed = True
    return {'removed_profile': removed}


def launch_proxy_client(
    client_id: str,
    *,
    home: Path | None = None,
    profile_file: Path | None = None,
    popen=None,
) -> bool:
    """Launch Clash Verge Rev or FlClash cleanly without passing AURELIS credentials."""
    binary = detect_client_binary(client_id, home)
    if binary is None:
        return False
    spawn = popen or subprocess.Popen
    kwargs: dict = {'env': _clean_installer_env()}
    if _is_windows():
        kwargs['creationflags'] = getattr(subprocess, 'DETACHED_PROCESS', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    else:
        kwargs['start_new_session'] = True
        kwargs['stdin'] = subprocess.DEVNULL
        kwargs['stdout'] = subprocess.DEVNULL
        kwargs['stderr'] = subprocess.DEVNULL
    try:
        spawn([str(binary)], **kwargs)
        return True
    except OSError:
        return False
