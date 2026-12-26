"""One-stop fixed-egress orchestrator for Windows & Linux AURELIS setup."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import inspect
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading

import egress_browser as eb
import egress_clients as ec
import egress_core as core
import egress_profile as ep
from engine import SetupError, get_json

VALID_ENGINES = (core.MANAGED_CORE_ID, *ec.VALID_CLIENTS)
ENGINE_LABELS = {
    core.MANAGED_CORE_ID: '内置受管 Mihomo 内核',
    ec.CLASH_VERGE_ID: ec.CLIENT_SPECS[ec.CLASH_VERGE_ID].label,
    ec.FLCLASH_ID: ec.CLIENT_SPECS[ec.FLCLASH_ID].label,
}


def _is_windows(os_name: str | None = None) -> bool:
    return (os_name or os.name) == 'nt'


def egress_root_dir(
    *,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    os_name: str | None = None,
) -> Path:
    home = home or Path.home()
    env = env if env is not None else os.environ
    if _is_windows(os_name):
        local = Path(ec._win_env_get(env, 'LOCALAPPDATA') or home / 'AppData/Local')
        return local / 'AURELIS/Egress'
    xdg = env.get('XDG_DATA_HOME')
    base = Path(xdg) if xdg and Path(xdg).is_absolute() else home / '.local/share'
    return base / 'aurelis-egress'


def egress_state_dir(
    line_id: str,
    *,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    os_name: str | None = None,
) -> Path:
    return egress_root_dir(home=home, env=env, os_name=os_name) / line_id


def list_configured_egress_lines(
    *,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    os_name: str | None = None,
) -> list[str]:
    """Return sorted line IDs that currently have a saved egress_state.json on this machine."""
    from engine import LINE
    root = egress_root_dir(home=home, env=env, os_name=os_name)
    if not root.is_dir():
        return []
    found: list[str] = []
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for entry in entries:
        if (
            entry.is_dir()
            and entry.name != 'personal'
            and LINE.fullmatch(entry.name)
            and (entry / 'egress_state.json').is_file()
        ):
            found.append(entry.name)
    return found


def load_egress_state(
    line_id: str,
    *,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    os_name: str | None = None,
) -> dict | None:
    path = egress_state_dir(line_id, home=home, env=env, os_name=os_name) / 'egress_state.json'
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def load_subscription_url(
    line_id: str,
    *,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    os_name: str | None = None,
) -> str | None:
    """Read the private 0600 mobile subscription portal URL saved for this line."""
    path = egress_state_dir(line_id, home=home, env=env, os_name=os_name) / 'subscription.url'
    if not path.is_file():
        return None
    try:
        val = path.read_text(encoding='utf-8').strip()
        return val if val.startswith('https://') else None
    except OSError:
        return None


def fetch_client_egress(route: str, key: str, *, fetch=get_json) -> dict:
    """Fetch and validate customer-assigned VPS egress nodes using the single AURELIS Key."""
    raw = fetch(f'/connect/{route}/v1/client-egress', key)
    return ep.validate_egress_bundle(raw)


def is_mixed_egress_line(line_id, route, platform, *, fetch=get_json):
    """Only a trusted, enabled direct AI+egress catalog authorizes auto-setup."""
    from engine import LINE
    if not isinstance(line_id, str) or not LINE.fullmatch(line_id) or route != line_id:
        return False
    doc = fetch(f'/subscription-catalogs/{line_id}.json')
    endpoint = f'https://aurelisapi.com/connect/{route}/v1'
    return (isinstance(doc, dict) and doc.get('id') == line_id
            and doc.get('enabled', True) is True
            and doc.get('access') is True and doc.get('egress') is True
            and doc.get('base_url') == endpoint and doc.get('device_base_url') == endpoint
            and isinstance(doc.get('setup'), dict) and doc['setup'].get(platform) is True)


def _check_browser_bundle(path):
    # Never follow a substituted link when the managed bundle needs a repair.
    contents = path / 'Contents'
    for part in (path, contents, contents / 'MacOS', contents / 'Resources',
                 contents / 'Info.plist', contents / 'MacOS/launcher'):
        if part.is_symlink():
            raise SetupError('EGRESS_SETUP')


def _browser_shortcut_exists(raw, os_name):
    path = Path(raw)
    if not _is_windows(os_name) and sys.platform == 'darwin' and path.suffix.lower() == '.app':
        _check_browser_bundle(path)
        launcher = path / 'Contents/MacOS/launcher'
        return (path / 'Contents/Info.plist').is_file() and launcher.is_file() and os.access(launcher, os.X_OK)
    return path.is_file()


def ensure_mixed_egress(line_id, route, key, *, home, archive_path,
                        desktop_dir=None, menu_dir=None, os_name=None, fetch=get_json):
    """Configure the authorized isolated browser and prove its assigned exit."""
    from engine import is_device_key
    if not key:
        raise SetupError('AUTH_REQUIRED')
    if not is_device_key(key, line_id):
        raise SetupError('AUTH_DENIED')
    bundle = fetch_client_egress(route, key, fetch=fetch)
    if bundle['line_id'] != line_id:
        raise SetupError('UNTRUSTED')
    state = load_egress_state(line_id, home=home, os_name=os_name)
    if state and (state.get('mode') != 'isolated-browser' or state.get('client') != core.MANAGED_CORE_ID
                  or state.get('chained') or (state.get('client_manifest') or {}).get('os_system_proxy', {}).get('applied')):
        # Automatic onboarding must never replace an existing manual network mode.
        if not egress_status(line_id, home=home, os_name=os_name).get('running'):
            raise SetupError('EGRESS_SETUP')
        if state.get('profile_version') != bundle['profile_version']:
            raise SetupError('EGRESS_SETUP')
    elif (state and state.get('profile_version') == bundle['profile_version']
          and state.get('routing_revision') == ep.ROUTING_REVISION
          and state.get('relay_bypass_hosts') == bundle['relay_bypass_hosts']
          and state.get('browser') and any(_browser_shortcut_exists(p, os_name) for p in state.get('shortcuts', []))
          and Path((state.get('client_manifest') or {}).get('binary') or '/nonexistent').is_file()):
        if not ensure_egress_running(line_id, home=home, os_name=os_name).get('ok'):
            raise SetupError('EGRESS_SETUP')
    else:
        result = setup_egress(
            line_id, bundle=bundle, home=home, archive_path=archive_path,
            desktop_dir=desktop_dir, menu_dir=menu_dir, os_name=os_name,
            client_id=core.MANAGED_CORE_ID, mode='isolated-browser',
            auto_install_client=True, enable_autostart=False, preserve_other_lines=True,
        )
        state = result['state']
        if not result.get('launched_client'):
            raise SetupError('EGRESS_SETUP')
    if _is_windows(os_name) and state.get('browser'):
        hashes = {}
        state_dir = egress_state_dir(line_id, home=home, os_name=os_name)
        shortcuts = _create_browser_shortcuts(
            line_id, state_dir, archive_path=archive_path, home=home,
            desktop_dir=desktop_dir, menu_dir=menu_dir, os_name=os_name,
            previous_state=state, shortcut_hashes=hashes,
        )
        if shortcuts and (shortcuts != state.get('shortcuts') or hashes != state.get('shortcut_hashes')):
            new_state = dict(state, shortcuts=shortcuts, shortcut_hashes=hashes)
            try:
                ec._atomic_write_text(state_dir / 'egress_state.json',
                                      json.dumps(new_state, indent=2, ensure_ascii=False) + '\n', mode=0o600)
            except OSError:
                _remove_browser_shortcuts(new_state, os_name=os_name, keep=state.get('shortcuts') or [])
                raise
            _remove_browser_shortcuts(state, os_name=os_name, keep=shortcuts)
            state = new_state
    if not state.get('browser') or not any(_browser_shortcut_exists(p, os_name) for p in state.get('shortcuts', [])):
        raise SetupError('EGRESS_SETUP')
    if check_egress(line_id, home=home, os_name=os_name).get('status') != 'verified':
        raise SetupError('EGRESS_SETUP')
    return state


def _linux_desktop_entry(title: str, exec_line: str) -> bytes:
    return (
        f'[Desktop Entry]\n'
        f'Type=Application\n'
        f'Name={title}\n'
        f'Comment=AURELIS 固定 IP 隔离浏览器（自动绑定专属 VPS 出口）\n'
        f'Exec={exec_line}\n'
        f'Terminal=false\n'
        f'Icon=web-browser\n'
        f'Categories=Network;WebBrowser;\n'
    ).encode('utf-8')


def _escape_desktop_arg(value: str) -> str:
    text = value.replace('%', '%%')
    for ch in ('\\', '"', '$', '`'):
        text = text.replace(ch, '\\' + ch)
    return text.replace('\\', '\\\\')


def _create_browser_shortcuts(
    line_id: str,
    state_dir: Path,
    *,
    archive_path: Path | None = None,
    home: Path | None = None,
    desktop_dir: Path | None = None,
    menu_dir: Path | None = None,
    os_name: str | None = None,
    previous_state: dict | None = None,
    shortcut_hashes: dict[str, str] | None = None,
) -> list[str]:
    created: list[str] = []
    home = home or Path.home()
    title = f'AURELIS 专属浏览器 · {line_id}'

    if _is_windows(os_name):
        from fleet import ensure_brand_ico, guard, icon_hash, write_link
        from configure import ConfigError
        from genai import program_group

        if archive_path is None:
            return created
        # Preserve edited and unmanaged shortcuts, including same-name files.
        previous = (previous_state or {}).get('shortcut_hashes') or {}
        if not isinstance(previous, dict):
            previous = {}
        try:
            folder = menu_dir or desktop_dir or program_group(home)
            guard(folder / 'placeholder')
            folder.mkdir(parents=True, exist_ok=True)
            names = [folder / f'专属浏览器 · {line_id}.lnk', *(
                folder / f'专属浏览器 · {line_id} ({n}).lnk' for n in range(2, 10))]
            for path in names:
                digest = icon_hash(path)
                if digest and previous.get(str(path)) == digest:
                    created.append(str(path))
                    if shortcut_hashes is not None:
                        shortcut_hashes[str(path)] = digest
                    return created
            with tempfile.TemporaryDirectory() as tmp:
                staged = Path(tmp) / 'browser.lnk'
                ico = ensure_brand_ico(archive_path, state_dir)
                kwargs = {'icon': ico} if ico is not None else {}
                write_link(staged, sys.executable, f'-B -I "{archive_path}" --egress-browser {line_id}', archive_path.parent, **kwargs)
                payload = staged.read_bytes()
                for path in names:
                    if icon_hash(path) is not None:
                        continue
                    try:
                        with path.open('xb') as link:
                            link.write(payload)
                    except FileExistsError:
                        continue
                    created.append(str(path))
                    if shortcut_hashes is not None:
                        shortcut_hashes[str(path)] = hashlib.sha256(payload).hexdigest()
                    break
        except (ConfigError, OSError):
            pass
        return created

    if not _is_windows(os_name) and sys.platform == 'darwin':
        import macos_support
        target_dir = menu_dir or macos_support.managed_apps_dir(home)
        target_dir.mkdir(parents=True, exist_ok=True)
        bundle = target_dir / f'AURELIS 专属浏览器 · {line_id}.app'
        if archive_path is not None:
            argv = [sys.executable, '-B', '-I', str(archive_path), '--egress-browser', line_id]
        else:
            argv = ['aurelis-setup', '--source', line_id, 'egress', 'browser']
        try:
            _check_browser_bundle(bundle)
            icon_cand = (archive_path.parent / 'aurelis.icns') if archive_path is not None else None
            icon_icns = icon_cand if icon_cand is not None and icon_cand.is_file() else None
            digest = macos_support.write_app_bundle_launcher(
                bundle,
                title=title,
                bundle_id=f'com.aurelisapi.browser.{line_id}',
                exec_argv=argv,
                icon_icns=icon_icns,
                terminal=False,
            )
            created.append(str(bundle))
            if shortcut_hashes is not None:
                shortcut_hashes[str(bundle)] = digest
        except OSError:
            pass
        return created

    if archive_path is not None:
        exec_line = f'{sys.executable} -B -I "{_escape_desktop_arg(str(archive_path))}" --egress-browser {line_id}'
    else:
        exec_line = f'aurelis-setup --source {line_id} egress browser'

    payload = _linux_desktop_entry(title, exec_line)
    filename = f'aurelis-egress-browser-{line_id}.desktop'
    targets: list[Path] = []
    if menu_dir is not None:
        menu_dir.mkdir(parents=True, exist_ok=True)
        targets.append(menu_dir / filename)
    if desktop_dir is not None and desktop_dir.is_dir():
        targets.append(desktop_dir / filename)
    for target in targets:
        try:
            target.write_bytes(payload)
            os.chmod(target, 0o755)
            created.append(str(target))
        except OSError:
            continue
    return created


def _remove_browser_shortcuts(state: dict, *, os_name=None, keep=()) -> list[str]:
    """Remove recorded Windows links only while their content still matches."""
    from fleet import icon_hash
    hashes = state.get('shortcut_hashes') or {}
    removed = []
    for raw in state.get('shortcuts') or []:
        if raw in keep:
            continue
        path = Path(raw)
        if not _is_windows(os_name) and path.suffix == '.app' and path.is_dir():
            import macos_support
            launcher = path / 'Contents/MacOS/launcher'
            if isinstance(hashes, dict) and raw in hashes and launcher.is_file():
                if hashlib.sha256(launcher.read_bytes()).hexdigest() != hashes[raw]:
                    continue
            if macos_support.remove_app_bundle(path):
                removed.append(raw)
            continue
        if _is_windows(os_name):
            digest = icon_hash(path)
            if not isinstance(hashes, dict) or not digest or hashes.get(raw) != digest:
                continue
        if path.is_file():
            try:
                path.unlink()
                removed.append(raw)
            except OSError:
                pass
    return removed


def _pick_default_egress(bundle: dict) -> dict:
    default_id = bundle.get('default_egress_id')
    for item in bundle['egresses']:
        if item['id'] == default_id:
            return item
    return bundle['egresses'][0]


def _call_with_optional_kwargs(fn, *args, **kwargs):
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        filtered = kwargs if accepts_var_kw else {k: v for k, v in kwargs.items() if k in params}
    except (TypeError, ValueError):
        filtered = dict(kwargs)
    try:
        return fn(*args, **filtered)
    except TypeError:
        if 'locale' in filtered:
            without_locale = {k: v for k, v in filtered.items() if k != 'locale'}
            try:
                return fn(*args, **without_locale)
            except TypeError:
                pass
        if 'timezone' in filtered:
            without_tz_locale = {k: v for k, v in filtered.items() if k not in ('timezone', 'locale')}
            return fn(*args, **without_tz_locale)
        raise


def _resolve_egress_locale(egress_item: dict) -> str | None:
    import clock_sync
    resolver = getattr(clock_sync, 'resolve_egress_locale', None)
    if callable(resolver):
        try:
            val = resolver(egress_item)
            if val:
                return str(val)
        except Exception:
            pass
    raw = egress_item.get('locale')
    return str(raw) if raw else None


def _load_saved_device_key(
    line_id: str,
    *,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    os_name: str | None = None,
) -> str | None:
    from engine import is_device_key, saved_key, variable
    if _is_windows(os_name):
        try:
            found = saved_key(variable(line_id))
        except Exception:
            return None
        if isinstance(found, str) and found.strip() and is_device_key(found.strip(), line_id):
            return found.strip()
        return None
    base_home = home or Path.home()
    env_map = env if env is not None else os.environ
    xdg = env_map.get('XDG_DATA_HOME')
    data_dir = Path(xdg) if xdg and Path(xdg).is_absolute() else base_home / '.local/share'
    secret_path = data_dir / 'aurelis-harness' / line_id / 'device.key'
    try:
        if not secret_path.is_file() or secret_path.is_symlink():
            return None
        if os.name != 'nt' and (secret_path.stat().st_mode & 0o077):
            return None
        found = secret_path.read_text(encoding='utf-8').strip()
    except OSError:
        return None
    if found and is_device_key(found, line_id):
        return found
    return None


def _redact_error(exc: Exception, secret: str | None = None) -> str:
    msg = str(exc) or exc.__class__.__name__
    if secret and len(secret) >= 6:
        msg = msg.replace(secret, '***')
    return msg[:160]


_LINE_LOCKS_GUARD = threading.Lock()
_LINE_LOCKS: dict[str, threading.RLock] = {}
_THREAD_LOCK_STATE = threading.local()


def _get_in_process_line_lock(key: str) -> threading.RLock:
    with _LINE_LOCKS_GUARD:
        lock = _LINE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LINE_LOCKS[key] = lock
        return lock


def _acquire_file_lock(fd: int) -> None:
    if os.name == 'nt':
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        if os.fstat(fd).st_size == 0:
            os.write(fd, b'\0')
            os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX)


def _release_file_lock(fd: int) -> None:
    if os.name == 'nt':
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def _line_lock(state_dir: Path):
    """Reentrant per-line lock combining in-process RLock and cross-process advisory file lock."""
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / '.egress.lock'
    key = str(lock_path.resolve())
    held = getattr(_THREAD_LOCK_STATE, 'held', None)
    if held is None:
        held = {}
        _THREAD_LOCK_STATE.held = held
    entry = held.get(key)
    if entry is not None:
        entry[2] += 1
        try:
            yield lock_path
        finally:
            entry[2] -= 1
        return

    rlock = _get_in_process_line_lock(key)
    rlock.acquire()
    fd = -1
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        if os.name != 'nt':
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        _acquire_file_lock(fd)
        held[key] = [rlock, fd, 1]
    except BaseException:
        if fd != -1:
            try:
                os.close(fd)
            except OSError:
                pass
        rlock.release()
        raise
    try:
        yield lock_path
    finally:
        held.pop(key, None)
        try:
            _release_file_lock(fd)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass
        rlock.release()


def _is_auth_denied_error(exc: Exception) -> bool:
    return (
        isinstance(exc, SetupError)
        and (exc.code == 'AUTH_DENIED' or exc.http_status == 403)
    )


def maybe_hot_switch_egress(
    line_id: str,
    *,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    archive_path: Path | None = None,
    os_name: str | None = None,
    fetch=get_json,
    key_getter=None,
    force_check: bool = False,
    popen=None,
    reload_fn=None,
    health_fn=None,
    ip_verifier=None,
) -> dict:
    """Silently check /v1/client-egress for profile_version changes and hot-switch managed Mihomo safely."""
    del archive_path, force_check
    state = load_egress_state(line_id, home=home, env=env, os_name=os_name)
    if not state:
        return {'ok': False, 'switched': False, 'status': 'not_configured'}
    if state.get('client') != core.MANAGED_CORE_ID:
        return {'ok': False, 'switched': False, 'status': 'external_client'}
    if state.get('chained'):
        return {'ok': False, 'switched': False, 'status': 'chained_skipped'}

    if key_getter is not None:
        try:
            key = key_getter()
        except Exception:
            key = None
        key = key.strip() if isinstance(key, str) and key.strip() else None
    else:
        key = _load_saved_device_key(line_id, home=home, env=env, os_name=os_name)
    if not key:
        return {'ok': False, 'switched': False, 'status': 'no_key'}

    try:
        bundle = fetch_client_egress(line_id, key, fetch=fetch)
    except Exception as exc:
        if _is_auth_denied_error(exc):
            return {
                'ok': False,
                'switched': False,
                'status': 'auth_denied',
                'auth_denied': True,
                'detail': _redact_error(exc, key),
            }
        return {'ok': False, 'switched': False, 'status': 'fetch_failed', 'detail': _redact_error(exc, key)}

    if bundle.get('line_id') != line_id:
        return {'ok': False, 'switched': False, 'status': 'untrusted'}

    import clock_sync
    default_eg = _pick_default_egress(bundle)
    exit_tz = clock_sync.resolve_egress_timezone(default_eg)
    exit_locale = _resolve_egress_locale(default_eg)
    state_dir = egress_state_dir(line_id, home=home, env=env, os_name=os_name)

    with _line_lock(state_dir):
        fresh_state = load_egress_state(line_id, home=home, env=env, os_name=os_name)
        if not fresh_state:
            return {'ok': False, 'switched': False, 'status': 'not_configured'}
        if fresh_state.get('client') != core.MANAGED_CORE_ID:
            return {'ok': False, 'switched': False, 'status': 'external_client'}
        if fresh_state.get('chained'):
            return {'ok': False, 'switched': False, 'status': 'chained_skipped'}
        state = fresh_state

        needs_switch = (
            bundle['profile_version'] != state.get('profile_version')
            or state.get('routing_revision') != ep.ROUTING_REVISION
            or state.get('relay_bypass_hosts') != bundle['relay_bypass_hosts']
        )

        if not needs_switch:
            meta_changed = False
            new_state = dict(state)
            if 'quota' in bundle and new_state.get('quota') != bundle['quota']:
                new_state['quota'] = bundle['quota']
                meta_changed = True
            if exit_tz and new_state.get('egress_timezone') != exit_tz:
                new_state['egress_timezone'] = exit_tz
                new_state['exit_timezone'] = exit_tz
                meta_changed = True
            if exit_locale and new_state.get('egress_locale') != exit_locale:
                new_state['egress_locale'] = exit_locale
                meta_changed = True
            if meta_changed:
                ec._atomic_write_text(
                    state_dir / 'egress_state.json',
                    json.dumps(new_state, indent=2, ensure_ascii=False) + '\n',
                    mode=0o600,
                )
            return {
                'ok': True,
                'switched': False,
                'status': 'up_to_date',
                'profile_version': bundle['profile_version'],
                'quota': bundle.get('quota'),
                'state': new_state,
            }

        manifest = dict(state.get('client_manifest') or {})
        runtime_dir = Path(manifest.get('runtime_dir') or (state_dir / 'runtime'))
        runtime_dir.mkdir(parents=True, exist_ok=True)
        if not _is_windows(os_name):
            os.chmod(runtime_dir, 0o700)
        ctrl_port = int(manifest.get('ctrl_port') or ep.DEFAULT_MANAGED_CTRL_PORT)
        ctrl_secret = core._read_core_secret(runtime_dir) or core.generate_controller_secret()
        if not (runtime_dir / 'core.secret').is_file():
            ec._atomic_write_text(runtime_dir / 'core.secret', ctrl_secret + '\n', mode=0o600)
        mixed_port = int(state.get('mixed_port') or manifest.get('mixed_port') or ep.DEFAULT_MANAGED_MIXED_PORT)
        browser_port = int(state.get('browser_port') or manifest.get('browser_port') or ep.DEFAULT_MANAGED_BROWSER_PORT)

        candidate_yaml = ep.render_mihomo_profile(
            bundle,
            mixed_port=mixed_port,
            browser_port=browser_port,
            enable_tun=(state.get('mode') == 'tun'),
            controller_port=ctrl_port,
            controller_secret=ctrl_secret,
        )
        sw = core.hot_switch_managed_core(
            state_dir,
            manifest,
            candidate_yaml,
            expected_ipv4=default_eg['ipv4'],
            expected_ipv6=default_eg.get('ipv6'),
            os_name=os_name,
            popen=popen,
            reload_fn=reload_fn,
            health_fn=health_fn,
            ip_verifier=ip_verifier,
        )
        if not sw.get('ok'):
            return {
                'ok': False,
                'switched': False,
                'status': sw.get('status') or 'reload_failed',
                'detail': _redact_error(RuntimeError(str(sw.get('detail') or '热切换失败')), key),
            }

        latest_state = load_egress_state(line_id, home=home, env=env, os_name=os_name) or state
        new_state = dict(latest_state)
        new_state['profile_version'] = bundle['profile_version']
        new_state['routing_revision'] = ep.ROUTING_REVISION
        new_state['default_egress_id'] = default_eg['id']
        new_state['expected_ipv4'] = default_eg['ipv4']
        new_state['expected_ipv6'] = default_eg.get('ipv6')
        new_state['relay_bypass_hosts'] = bundle['relay_bypass_hosts']
        new_state['client_manifest'] = sw['manifest']
        if 'quota' in bundle:
            new_state['quota'] = bundle['quota']
        if exit_tz:
            new_state['egress_timezone'] = exit_tz
            new_state['exit_timezone'] = exit_tz
        if exit_locale:
            new_state['egress_locale'] = exit_locale
        ec._atomic_write_text(
            state_dir / 'egress_state.json',
            json.dumps(new_state, indent=2, ensure_ascii=False) + '\n',
            mode=0o600,
        )
        sub_url = bundle.get('subscription_url')
        if sub_url:
            ec._atomic_write_text(state_dir / 'subscription.url', sub_url + '\n', mode=0o600)
        return {
            'ok': True,
            'switched': True,
            'status': sw.get('status') or 'reloaded',
            'profile_version': bundle['profile_version'],
            'quota': bundle.get('quota'),
            'state': new_state,
        }


def handle_egress_tz_helper_cli(args) -> int:
    """Delegate `--egress-tz-helper` CLI execution to egress_tz_helper.main."""
    import egress_tz_helper
    return int(egress_tz_helper.main(list(args)))


def setup_egress(
    line_id: str,
    *,
    route: str | None = None,
    key: str | None = None,
    bundle: dict | None = None,
    client_id: str | None = None,
    mode: str = 'isolated-browser',
    chain_proxy: str | dict | None = None,
    preferred_mixed_port: int | None = None,
    preferred_browser_port: int | None = None,
    preferred_ctrl_port: int = ep.DEFAULT_MANAGED_CTRL_PORT,
    auto_install_client: bool = True,
    auto_install_browser: bool = False,
    auto_launch_client: bool = True,
    enable_autostart: bool = True,
    verify_ip: bool = False,
    archive_path: Path | None = None,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    os_name: str | None = None,
    data_dir: Path | None = None,
    desktop_dir: Path | None = None,
    menu_dir: Path | None = None,
    installer_deb: Path | None = None,
    mihomo_bin: Path | str | None = None,
    mihomo_download_url: str | None = None,
    mihomo_sha256: str | None = None,
    preserve_other_lines: bool = False,
    disabled_conflict_autostarts: list[dict] | None = None,
    disabled_tun_services: list[dict] | None = None,
    fetch=get_json,
    runner=None,
    open_browser=None,
    popen=None,
    ip_fetcher=None,
    port_ready_check=None,
) -> dict:
    """Run full one-stop fixed-egress automation (managed Mihomo core by default, or Clash Verge Rev / FlClash)."""
    if mode not in ec.VALID_MODES:
        raise ValueError(f'Unsupported egress mode: {mode}')

    home = home or Path.home()
    env = env if env is not None else os.environ
    if bundle is None:
        if not route or not key:
            raise SetupError('AUTH_REQUIRED')
        clean_bundle = fetch_client_egress(route, key, fetch=fetch)
    else:
        clean_bundle = ep.validate_egress_bundle(bundle)

    state_dir = egress_state_dir(line_id, home=home, env=env, os_name=os_name)
    state_dir.mkdir(parents=True, exist_ok=True)
    if not _is_windows(os_name):
        os.chmod(state_dir, 0o700)

    with _line_lock(state_dir):
        previous_state = load_egress_state(line_id, home=home, env=env, os_name=os_name) or {}

        # 0. Cross-line handoff: preserve earliest non-AURELIS OS proxy snapshot & retire sibling egress lines
        # so switching lines never saves an AURELIS loopback port as original snapshot or leaves duplicate Run entries.
        other_lines = [
            cid for cid in list_configured_egress_lines(home=home, env=env, os_name=os_name)
            if cid != line_id and not preserve_other_lines
        ]
        managed_ports: set[int] = {int(ep.DEFAULT_MANAGED_MIXED_PORT), int(ep.DEFAULT_MANAGED_BROWSER_PORT)}
        for port_key in ('mixed_port', 'browser_port'):
            val = previous_state.get(port_key)
            if val:
                managed_ports.add(int(val))
        other_states: list[tuple[str, Path, dict]] = []
        for cid in other_lines:
            o_dir = egress_state_dir(cid, home=home, env=env, os_name=os_name)
            o_state = load_egress_state(cid, home=home, env=env, os_name=os_name) or {}
            if o_state:
                other_states.append((cid, o_dir, o_state))
                for port_key in ('mixed_port', 'browser_port'):
                    val = o_state.get(port_key)
                    if val:
                        managed_ports.add(int(val))

        inherited_snapshot: dict | None = None
        inherited_disabled_autostarts: list[dict] = []
        inherited_disabled_tun: list[dict] = []
        other_had_applied_proxy = False
        for st in [previous_state, *(s for _, _, s in other_states)]:
            cm = st.get('client_manifest') or {}
            proxy_rec = cm.get('os_system_proxy')
            if isinstance(proxy_rec, dict):
                if st is not previous_state and proxy_rec.get('applied'):
                    other_had_applied_proxy = True
                snap = proxy_rec.get('snapshot')
                if inherited_snapshot is None and isinstance(snap, dict) and snap:
                    if not core.is_aurelis_proxy_snapshot(snap, managed_ports, os_name=os_name):
                        inherited_snapshot = dict(snap)
            for rec in (cm.get('disabled_conflict_autostarts') or []):
                if isinstance(rec, dict) and rec.get('name') and not any(x.get('name') == rec['name'] for x in inherited_disabled_autostarts):
                    inherited_disabled_autostarts.append(rec)
            for rec in (cm.get('disabled_tun_services') or []):
                if isinstance(rec, dict) and rec.get('service_name') and not any(
                    str(x.get('service_name') or '').lower() == str(rec['service_name']).lower()
                    for x in inherited_disabled_tun
                ):
                    inherited_disabled_tun.append(rec)

        for cid, o_dir, o_state in other_states:
            o_manifest = o_state.get('client_manifest') or {}
            if o_state.get('client') == core.MANAGED_CORE_ID:
                core.stop_managed_core(o_dir, os_name=os_name)
                core.remove_egress_autostart(cid, home=home, os_name=os_name)
                runtime_dir = Path(o_manifest.get('runtime_dir') or (o_dir / 'runtime'))
                for fname in ('mihomo.yaml', 'core.secret', 'core_pid.json', 'core.log'):
                    (runtime_dir / fname).unlink(missing_ok=True)
            elif o_state.get('client') == ec.CLASH_VERGE_ID:
                ec.cleanup_clash_verge(o_manifest)
            elif o_state.get('client') == ec.FLCLASH_ID:
                ec.cleanup_flclash(o_manifest)
            _remove_browser_shortcuts(o_state, os_name=os_name)
            (o_dir / f'aurelis-{cid}.yaml').unlink(missing_ok=True)
            (o_dir / 'subscription.url').unlink(missing_ok=True)
            (o_dir / 'egress_state.json').unlink(missing_ok=True)

        if other_had_applied_proxy and mode != 'system-proxy':
            core.force_restore_dead_aurelis_proxy(
                managed_ports,
                fallback_snapshot=inherited_snapshot,
                os_name=os_name,
                runner=runner,
            )

        # 1. Select engine: default to AURELIS-managed Mihomo core (coexists cleanly with user's own Clash)
        chosen_client = client_id if client_id in VALID_ENGINES else core.MANAGED_CORE_ID

        # If switching away from managed core, stop previous daemon and restore OS system proxy first.
        if previous_state.get('client') == core.MANAGED_CORE_ID and chosen_client != core.MANAGED_CORE_ID:
            core.cleanup_managed_core(state_dir, previous_state.get('client_manifest') or {}, os_name=os_name, runner=runner)
        elif previous_state.get('client') == core.MANAGED_CORE_ID and chosen_client == core.MANAGED_CORE_ID:
            # Stop our own previous managed core so its old ports are freed before probing available ports.
            core.stop_managed_core(state_dir, os_name=os_name)

        parsed_chain = ep.parse_chain_proxy(chain_proxy)
        avoid_ports: set[int] = set()
        if parsed_chain and parsed_chain.get('server') in ('127.0.0.1', '::1'):
            avoid_ports.add(int(parsed_chain['port']))

        core_binary: Path | None = None
        ctrl_port: int | None = None
        ctrl_secret: str | None = None

        if chosen_client == core.MANAGED_CORE_ID:
            private_bin = core.managed_binary_path(home, env=env, os_name=os_name)
            if mihomo_bin is not None:
                core_binary = core.detect_mihomo_binary(home, env=env, os_name=os_name, explicit=mihomo_bin)
            elif private_bin.is_file() and (core._is_windows(os_name) or os.access(private_bin, os.X_OK)):
                core_binary = private_bin
            elif auto_install_client:
                try:
                    core_binary = core.install_mihomo_binary(
                        home=home,
                        env=env,
                        os_name=os_name,
                        source_binary=mihomo_bin,
                        download_url=mihomo_download_url,
                        expected_sha256=mihomo_sha256,
                    )
                except (OSError, ValueError):
                    core_binary = core.detect_mihomo_binary(home, env=env, os_name=os_name)
            else:
                core_binary = core.detect_mihomo_binary(home, env=env, os_name=os_name)
            if core_binary is None and auto_install_client and mihomo_bin is not None:
                try:
                    core_binary = core.install_mihomo_binary(
                        home=home,
                        env=env,
                        os_name=os_name,
                        source_binary=mihomo_bin,
                        download_url=mihomo_download_url,
                        expected_sha256=mihomo_sha256,
                    )
                except (OSError, ValueError):
                    core_binary = None
            client_install_status = 'installed' if core_binary is not None else 'missing'
            mixed_port, browser_port, ctrl_port = ep.choose_managed_ports(
                preferred_mixed_port if preferred_mixed_port is not None else ep.DEFAULT_MANAGED_MIXED_PORT,
                preferred_browser_port if preferred_browser_port is not None else ep.DEFAULT_MANAGED_BROWSER_PORT,
                preferred_ctrl_port,
                avoid_ports=avoid_ports,
                check_available=(preferred_mixed_port is None and preferred_browser_port is None),
            )
            ctrl_secret = core.generate_controller_secret()
        else:
            installed_clients = ec.detect_installed_clients(home, env=env, os_name=os_name)
            client_install_status = 'installed' if chosen_client in installed_clients else 'missing'
            if client_install_status == 'missing' and auto_install_client:
                client_install_status = ec.install_proxy_client(
                    chosen_client,
                    home=home,
                    installer_deb=installer_deb,
                    open_browser=open_browser,
                    runner=runner,
                )
            mixed_port, browser_port = ep.choose_ports(
                preferred_mixed_port if preferred_mixed_port is not None else ep.DEFAULT_MIXED_PORT,
                preferred_browser_port if preferred_browser_port is not None else ep.DEFAULT_BROWSER_PORT,
                avoid_ports=avoid_ports,
            )

        # 2. Render Mihomo YAML
        profile_yaml = ep.render_mihomo_profile(
            clean_bundle,
            mixed_port=mixed_port,
            browser_port=browser_port,
            chain_proxy=parsed_chain,
            enable_tun=(mode == 'tun'),
            controller_port=ctrl_port,
            controller_secret=ctrl_secret,
        )

        # 3. Apply configuration to chosen engine with reversible backup
        prev_client_manifest = dict(previous_state.get('client_manifest') or {}) if previous_state.get('client') == chosen_client else {}
        if chosen_client == core.MANAGED_CORE_ID and inherited_snapshot is not None:
            existing_proxy = prev_client_manifest.get('os_system_proxy')
            existing_snap = existing_proxy.get('snapshot') if isinstance(existing_proxy, dict) else None
            if not isinstance(existing_snap, dict) or not existing_snap or core.is_aurelis_proxy_snapshot(existing_snap, managed_ports, os_name=os_name):
                prev_client_manifest['os_system_proxy'] = {
                    'applied': bool(existing_proxy.get('applied')) if isinstance(existing_proxy, dict) else other_had_applied_proxy,
                    'snapshot': dict(inherited_snapshot),
                }
        if chosen_client == core.MANAGED_CORE_ID:
            client_manifest = core.configure_managed_core(
                line_id,
                profile_yaml,
                state_dir=state_dir,
                mixed_port=mixed_port,
                browser_port=browser_port,
                ctrl_port=ctrl_port,
                ctrl_secret=ctrl_secret,
                mode=mode,
                bypass_hosts=clean_bundle['relay_bypass_hosts'],
                binary=core_binary,
                os_name=os_name,
                previous_manifest=prev_client_manifest or None,
                forbidden_snapshot_ports=managed_ports,
                runner=runner,
            )
            merged_disabled = list(inherited_disabled_autostarts)
            for rec in (disabled_conflict_autostarts or []):
                if isinstance(rec, dict) and rec.get('name') and not any(x.get('name') == rec['name'] for x in merged_disabled):
                    merged_disabled.append(rec)
            if merged_disabled:
                client_manifest['disabled_conflict_autostarts'] = merged_disabled
            merged_tun_disabled = list(inherited_disabled_tun)
            for rec in (disabled_tun_services or []):
                if isinstance(rec, dict) and rec.get('service_name') and not any(
                    str(x.get('service_name') or '').lower() == str(rec['service_name']).lower()
                    for x in merged_tun_disabled
                ):
                    merged_tun_disabled.append(rec)
            if merged_tun_disabled:
                client_manifest['disabled_tun_services'] = merged_tun_disabled
        elif chosen_client == ec.CLASH_VERGE_ID:
            client_manifest = ec.configure_clash_verge(
                line_id,
                profile_yaml,
                mixed_port=mixed_port,
                mode=mode,
                bypass_hosts=clean_bundle['relay_bypass_hosts'],
                data_dir=data_dir,
                state_dir=state_dir,
                previous_manifest=prev_client_manifest,
                os_name=os_name,
            )
        else:
            client_manifest = ec.configure_flclash(
                line_id,
                profile_yaml,
                mixed_port=mixed_port,
                mode=mode,
                data_dir=data_dir,
                state_dir=state_dir,
                os_name=os_name,
            )

        # 4. Detect browser now (auto-install is deferred until after managed core starts)
        browser = eb.detect_browser(home, env=env, os_name=os_name)
        browser_install_status = 'installed' if browser is not None else 'missing'

        import clock_sync
        default_eg = _pick_default_egress(clean_bundle)
        exit_timezone = clock_sync.resolve_egress_timezone(default_eg)
        exit_locale = _resolve_egress_locale(default_eg)

        def _bind_browser(target_browser):
            profile_dir = _call_with_optional_kwargs(
                eb.prepare_isolated_browser,
                target_browser,
                state_dir,
                line_id,
                browser_port,
                clean_bundle['relay_bypass_hosts'],
                home=home,
                timezone=exit_timezone,
                locale=exit_locale,
            )
            hashes: dict[str, str] = {}
            created = _create_browser_shortcuts(
                line_id,
                state_dir,
                archive_path=archive_path,
                home=home,
                desktop_dir=desktop_dir,
                menu_dir=menu_dir,
                os_name=os_name,
                previous_state=previous_state,
                shortcut_hashes=hashes,
            )
            if _is_windows(os_name) and not created:
                # A temporarily unavailable group must not orphan a previously owned link.
                created = previous_state.get('shortcuts') or []
                hashes = previous_state.get('shortcut_hashes') or {}
            return profile_dir, created, hashes

        browser_profile_dir = None
        shortcuts: list[str] = []
        shortcut_hashes: dict[str, str] = {}
        if browser is not None:
            browser_profile_dir, shortcuts, shortcut_hashes = _bind_browser(browser)

        # 5. Persist non-secret reversible state manifest (0600)
        state_doc = {
            'line_id': line_id,
            'profile_version': clean_bundle['profile_version'],
            'routing_revision': ep.ROUTING_REVISION,
            'client': chosen_client,
            'mode': mode,
            'chained': parsed_chain is not None,
            'mixed_port': mixed_port,
            'browser_port': browser_port,
            'default_egress_id': default_eg['id'],
            'expected_ipv4': default_eg['ipv4'],
            'expected_ipv6': default_eg.get('ipv6'),
            'exit_timezone': exit_timezone,
            'egress_timezone': exit_timezone,
            **({'egress_locale': exit_locale} if exit_locale else {}),
            **({'quota': clean_bundle['quota']} if 'quota' in clean_bundle else {}),
            'relay_bypass_hosts': clean_bundle['relay_bypass_hosts'],
            'client_manifest': client_manifest,
            'browser': (
                {
                    'id': browser.id,
                    'family': browser.family,
                    'label': browser.label,
                    'executable': str(browser.executable),
                    'profile_dir': str(browser_profile_dir),
                }
                if browser is not None and browser_profile_dir is not None
                else None
            ),
            'shortcuts': shortcuts,
            **({'shortcut_hashes': shortcut_hashes} if _is_windows(os_name) else {}),
        }
        try:
            ec._atomic_write_text(
                state_dir / 'egress_state.json',
                json.dumps(state_doc, indent=2, ensure_ascii=False) + '\n',
                mode=0o600,
            )
        except OSError:
            if _is_windows(os_name):
                _remove_browser_shortcuts(state_doc, os_name=os_name, keep=previous_state.get('shortcuts') or [])
            raise
        if _is_windows(os_name) and shortcuts:
            _remove_browser_shortcuts(previous_state, os_name=os_name, keep=shortcuts)
        sub_url = clean_bundle.get('subscription_url')
        if sub_url:
            ec._atomic_write_text(state_dir / 'subscription.url', sub_url + '\n', mode=0o600)
        else:
            (state_dir / 'subscription.url').unlink(missing_ok=True)

        launched_client = False
        core_start_result = None
        if auto_launch_client and client_install_status == 'installed':
            if chosen_client == core.MANAGED_CORE_ID:
                core_start_result = core.start_managed_core(
                    state_dir,
                    client_manifest,
                    binary=core_binary,
                    os_name=os_name,
                    popen=popen,
                )
                launched_client = bool(core_start_result.get('ok'))
            else:
                launched_client = ec.launch_proxy_client(
                    chosen_client,
                    home=home,
                    profile_file=Path(client_manifest['profile_file']),
                    popen=popen,
                )

        if chosen_client == core.MANAGED_CORE_ID:
            state_changed = False
            if mode == 'system-proxy' and auto_launch_client and not launched_client:
                # Never leave the user's OS system proxy pointing at a dead local port.
                core.restore_os_system_proxy(client_manifest.get('os_system_proxy'), os_name=os_name, runner=runner)
                client_manifest['os_system_proxy'] = {'applied': False}
                core.remove_egress_autostart(line_id, home=home, os_name=os_name)
                client_manifest['autostart'] = {'installed': False}
                state_changed = True
            elif mode == 'system-proxy':
                if enable_autostart:
                    client_manifest['autostart'] = core.install_egress_autostart(
                        line_id,
                        archive_path=archive_path,
                        home=home,
                        os_name=os_name,
                    )
                else:
                    core.remove_egress_autostart(line_id, home=home, os_name=os_name)
                    client_manifest['autostart'] = {'installed': False, 'disabled_by_user': True}
                state_changed = True
            else:
                core.remove_egress_autostart(line_id, home=home, os_name=os_name)
            if state_changed:
                state_doc['client_manifest'] = client_manifest
                ec._atomic_write_text(
                    state_dir / 'egress_state.json',
                    json.dumps(state_doc, indent=2, ensure_ascii=False) + '\n',
                    mode=0o600,
                )

        if browser is None and auto_install_browser:
            install_proxy_port: int | None = None
            if (
                chosen_client == core.MANAGED_CORE_ID
                and isinstance(core_start_result, dict)
                and core_start_result.get('ok')
                and not isinstance(browser_port, bool)
                and 1 <= int(browser_port) <= 65535
            ):
                health = core_start_result.get('health')
                if isinstance(health, dict) and 'browser_port_open' in health:
                    is_listening = bool(health['browser_port_open'])
                elif port_ready_check is not None:
                    is_listening = bool(port_ready_check(browser_port))
                else:
                    is_listening = bool(eb.wait_for_proxy_port(browser_port, timeout=0.6))
                if is_listening:
                    install_proxy_port = int(browser_port)
            browser_install_status = _call_with_optional_kwargs(
                eb.install_browser,
                home=home,
                open_browser=open_browser,
                runner=runner,
                proxy_port=install_proxy_port,
            )
            browser = eb.detect_browser(home, env=env, os_name=os_name)
            if browser is not None:
                browser_profile_dir, shortcuts, shortcut_hashes = _bind_browser(browser)
                state_doc['browser'] = {
                    'id': browser.id,
                    'family': browser.family,
                    'label': browser.label,
                    'executable': str(browser.executable),
                    'profile_dir': str(browser_profile_dir),
                }
                state_doc['shortcuts'] = shortcuts
                if _is_windows(os_name):
                    state_doc['shortcut_hashes'] = shortcut_hashes
                try:
                    ec._atomic_write_text(
                        state_dir / 'egress_state.json',
                        json.dumps(state_doc, indent=2, ensure_ascii=False) + '\n',
                        mode=0o600,
                    )
                except OSError:
                    if _is_windows(os_name):
                        _remove_browser_shortcuts(state_doc, os_name=os_name, keep=previous_state.get('shortcuts') or [])
                    raise
                if _is_windows(os_name) and shortcuts:
                    _remove_browser_shortcuts(previous_state, os_name=os_name, keep=shortcuts)

        ip_check = None
        if verify_ip:
            ip_check = eb.verify_egress_proxy(
                browser_port,
                default_eg['ipv4'],
                default_eg.get('ipv6'),
                fetcher=ip_fetcher,
                port_ready_check=port_ready_check,
            )

        return {
            'state': state_doc,
            'subscription_url': sub_url,
            'client_install_status': client_install_status,
            'browser_install_status': browser_install_status,
            'launched_client': launched_client,
            'core_start': core_start_result,
            'ip_check': ip_check,
        }


def start_egress(
    line_id: str,
    *,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    os_name: str | None = None,
    popen=None,
    runner=None,
) -> dict:
    """Start the configured fixed-egress engine (managed Mihomo core or external GUI client)."""
    state = load_egress_state(line_id, home=home, env=env, os_name=os_name)
    if not state:
        return {'ok': False, 'status': 'not_configured', 'detail': '尚未配置固定出口，请先运行配置。'}
    state_dir = egress_state_dir(line_id, home=home, env=env, os_name=os_name)
    if state.get('client') == core.MANAGED_CORE_ID:
        manifest = dict(state.get('client_manifest') or {})
        res = core.start_managed_core(state_dir, manifest, os_name=os_name, popen=popen)
        if res.get('ok') and state.get('mode') == 'system-proxy':
            prev_proxy = manifest.get('os_system_proxy')
            prev_snapshot = prev_proxy.get('snapshot') if isinstance(prev_proxy, dict) else None
            manifest['os_system_proxy'] = core.apply_os_system_proxy(
                int(state['mixed_port']),
                state.get('relay_bypass_hosts'),
                previous_snapshot=prev_snapshot,
                os_name=os_name,
                runner=runner,
            )
            state['client_manifest'] = manifest
            ec._atomic_write_text(
                state_dir / 'egress_state.json',
                json.dumps(state, indent=2, ensure_ascii=False) + '\n',
                mode=0o600,
            )
        return res
    started = ec.launch_proxy_client(state['client'], home=home, popen=popen)
    label = ENGINE_LABELS.get(state['client'], state['client'])
    return {
        'ok': started,
        'status': 'started' if started else 'client_missing',
        'detail': f'已拉起 {label}。' if started else f'未找到 {label} 可执行文件。',
    }


def ensure_egress_running(
    line_id: str,
    *,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    os_name: str | None = None,
    popen=None,
    runner=None,
    fetch=get_json,
    force_check: bool = False,
) -> dict:
    """Silent login-time helper: ensure managed core is running and keep system-proxy safe."""
    state = load_egress_state(line_id, home=home, env=env, os_name=os_name)
    if not state:
        return {'ok': False, 'status': 'not_configured'}
    if state.get('client') != core.MANAGED_CORE_ID:
        return {'ok': False, 'status': 'external_client'}
    state_dir = egress_state_dir(line_id, home=home, env=env, os_name=os_name)
    with _line_lock(state_dir):
        state = load_egress_state(line_id, home=home, env=env, os_name=os_name)
        if not state:
            return {'ok': False, 'status': 'not_configured'}
        if state.get('client') != core.MANAGED_CORE_ID:
            return {'ok': False, 'status': 'external_client'}
        manifest = dict(state.get('client_manifest') or {})
        res = core.start_managed_core(state_dir, manifest, os_name=os_name, popen=popen)
        if (force_check or not res.get('ok')) and not state.get('chained'):
            try:
                sw = maybe_hot_switch_egress(
                    line_id,
                    home=home,
                    env=env,
                    os_name=os_name,
                    fetch=fetch,
                    force_check=force_check,
                    popen=popen,
                )
                if sw.get('switched'):
                    refreshed = load_egress_state(line_id, home=home, env=env, os_name=os_name)
                    if refreshed:
                        state = refreshed
                        manifest = dict(state.get('client_manifest') or {})
                    res = {'ok': True, 'status': sw.get('status') or 'reloaded', 'hot_switched': True}
            except Exception:
                pass
        if state.get('mode') == 'system-proxy':
            prev_proxy = manifest.get('os_system_proxy')
            if res.get('ok'):
                prev_snapshot = prev_proxy.get('snapshot') if isinstance(prev_proxy, dict) else None
                manifest['os_system_proxy'] = core.apply_os_system_proxy(
                    int(state['mixed_port']),
                    state.get('relay_bypass_hosts'),
                    previous_snapshot=prev_snapshot,
                    os_name=os_name,
                    runner=runner,
                )
            else:
                core.restore_os_system_proxy(prev_proxy, os_name=os_name, runner=runner)
                manifest['os_system_proxy'] = {'applied': False}
            state['client_manifest'] = manifest
            ec._atomic_write_text(
                state_dir / 'egress_state.json',
                json.dumps(state, indent=2, ensure_ascii=False) + '\n',
                mode=0o600,
            )
        return res


def stop_egress(
    line_id: str,
    *,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    os_name: str | None = None,
    runner=None,
) -> dict:
    """Stop the AURELIS-managed Mihomo daemon (and restore OS system proxy if enabled)."""
    state = load_egress_state(line_id, home=home, env=env, os_name=os_name)
    if not state:
        return {'ok': False, 'status': 'not_configured', 'detail': '尚未配置固定出口。'}
    if state.get('client') != core.MANAGED_CORE_ID:
        label = ENGINE_LABELS.get(state['client'], state['client'])
        return {'ok': False, 'status': 'external_client', 'detail': f'当前使用外部客户端 {label}，请在客户端内手动退出或切换。'}
    state_dir = egress_state_dir(line_id, home=home, env=env, os_name=os_name)
    res = core.stop_managed_core(state_dir, os_name=os_name)
    core.remove_egress_autostart(line_id, home=home, os_name=os_name)
    core.restore_os_system_proxy((state.get('client_manifest') or {}).get('os_system_proxy'), os_name=os_name, runner=runner)
    return {
        'ok': True,
        'status': 'stopped' if res.get('stopped') else 'not_running',
        'detail': '已停止内置受管 Mihomo 固定出口服务。' if res.get('stopped') else '内置受管 Mihomo 当前未运行。',
    }


def egress_status(
    line_id: str,
    *,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    os_name: str | None = None,
) -> dict:
    """Return live status of the configured fixed-egress engine."""
    state = load_egress_state(line_id, home=home, env=env, os_name=os_name)
    if not state:
        return {'configured': False, 'running': False, 'detail': '尚未配置固定出口。'}
    browser_port = int(state['browser_port'])
    mixed_port = int(state['mixed_port'])
    if state.get('client') == core.MANAGED_CORE_ID:
        manifest = state.get('client_manifest') or {}
        runtime_dir = Path(manifest.get('runtime_dir') or (egress_state_dir(line_id, home=home, env=env, os_name=os_name) / 'runtime'))
        ctrl_port = int(manifest.get('ctrl_port') or ep.DEFAULT_MANAGED_CTRL_PORT)
        ctrl_secret = core._read_core_secret(runtime_dir)
        health = core.query_core_health(ctrl_port, ctrl_secret, browser_port=browser_port, mixed_port=mixed_port)
        return {
            'configured': True,
            'client': core.MANAGED_CORE_ID,
            'running': bool(health['running'] and health['browser_port_open']),
            'version': health['version'],
            'active_fixed_node': health['active_fixed_node'],
            'browser_port_open': health['browser_port_open'],
            'mixed_port_open': health['mixed_port_open'],
            'browser_port': browser_port,
            'expected_ipv4': state['expected_ipv4'],
            'mode': state['mode'],
        }
    port_up = core._port_open(browser_port)
    return {
        'configured': True,
        'client': state['client'],
        'running': port_up,
        'browser_port_open': port_up,
        'mixed_port_open': core._port_open(mixed_port),
        'browser_port': browser_port,
        'expected_ipv4': state['expected_ipv4'],
        'mode': state['mode'],
    }


def open_egress_browser(
    line_id: str,
    *,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    os_name: str | None = None,
    start_url: str | None = None,
    auto_start_proxy: bool = True,
    wait_timeout: float = 8.0,
    fetch=get_json,
    popen=None,
    port_ready_check=None,
) -> dict:
    """Verify fixed-egress proxy readiness (auto-starting managed core or external client), then open isolated AI browser."""
    state = load_egress_state(line_id, home=home, env=env, os_name=os_name)
    if not state:
        return {'ok': False, 'status': 'not_configured', 'detail': '尚未配置固定出口，请先运行固定出口接入。'}

    if auto_start_proxy and state.get('client') == core.MANAGED_CORE_ID and not state.get('chained'):
        try:
            sw = maybe_hot_switch_egress(
                line_id,
                home=home,
                env=env,
                os_name=os_name,
                fetch=fetch,
                popen=popen,
            )
            if sw.get('auth_denied') or sw.get('status') == 'auth_denied':
                return {
                    'ok': False,
                    'status': 'auth_denied',
                    'auth_denied': True,
                    'detail': '当前专线授权已失效或被撤销，无法启动专属浏览器，请重新授权或联系管理员。',
                }
            if sw.get('switched'):
                refreshed = load_egress_state(line_id, home=home, env=env, os_name=os_name)
                if refreshed:
                    state = refreshed
        except Exception:
            pass

    browser_port = int(state['browser_port'])
    state_dir = egress_state_dir(line_id, home=home, env=env, os_name=os_name)
    ready_fn = port_ready_check or (lambda p: eb.wait_for_proxy_port(p, timeout=0.5))
    # A listener alone may be a stale, pre-upgrade core or use a disconnected NIC.
    refresh = (auto_start_proxy and state.get('mode') == 'isolated-browser'
               and state.get('client') == core.MANAGED_CORE_ID and not state.get('chained')
               and (state.get('client_manifest') or {}).get('profile_sha256'))
    if refresh or not ready_fn(browser_port):
        if auto_start_proxy:
            if state.get('client') == core.MANAGED_CORE_ID:
                start_res = core.start_managed_core(
                    state_dir,
                    state.get('client_manifest') or {},
                    timeout=wait_timeout,
                    os_name=os_name,
                    popen=popen,
                )
                ready = bool(start_res.get('ok')) and (
                    port_ready_check(browser_port) if port_ready_check is not None else eb.wait_for_proxy_port(browser_port, timeout=1.0)
                )
            else:
                ec.launch_proxy_client(state['client'], home=home, popen=popen)
                ready = (
                    port_ready_check(browser_port)
                    if port_ready_check is not None
                    else eb.wait_for_proxy_port(browser_port, timeout=wait_timeout)
                )
        else:
            ready = False
        if not ready:
            label = ENGINE_LABELS.get(state['client'], state['client'])
            return {
                'ok': False,
                'status': 'proxy_not_running',
                'detail': f'本地固定出口端口 127.0.0.1:{browser_port} 尚未就绪。请先启动 {label}。',
            }

    browser_meta = state.get('browser')
    browser = None
    if isinstance(browser_meta, dict) and browser_meta.get('executable'):
        exe = Path(browser_meta['executable'])
        if exe.is_file():
            browser = eb.BrowserInfo(
                browser_meta['id'],
                browser_meta['family'],
                browser_meta['label'],
                exe,
            )
    if browser is None:
        browser = eb.detect_browser(home, env=env, os_name=os_name)
    if browser is None:
        return {
            'ok': False,
            'status': 'browser_missing',
            'detail': '未检测到 Chrome、Edge、Chromium 或 Firefox 浏览器，请先在接入助手中安装浏览器。',
        }

    state_dir = egress_state_dir(line_id, home=home, env=env, os_name=os_name)
    tz_val = state.get('egress_timezone') or state.get('exit_timezone')
    locale_val = state.get('egress_locale')
    profile_dir = _call_with_optional_kwargs(
        eb.prepare_isolated_browser,
        browser,
        state_dir,
        line_id,
        browser_port,
        state.get('relay_bypass_hosts'),
        home=home,
        timezone=tz_val,
        locale=locale_val,
    )
    cmd = _call_with_optional_kwargs(
        eb.launch_isolated_browser,
        browser,
        profile_dir,
        browser_port,
        state.get('relay_bypass_hosts'),
        start_url=start_url,
        timezone=tz_val,
        locale=locale_val,
        popen=popen,
    )
    return {
        'ok': True,
        'status': 'launched',
        'browser': browser.label,
        'browser_family': browser.family,
        'command': cmd,
        'detail': f'已启动 {browser.label} 隔离窗口（绑定 127.0.0.1:{browser_port} -> {state["expected_ipv4"]}）。',
    }


def check_egress(
    line_id: str,
    *,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    os_name: str | None = None,
    fetcher=None,
    port_ready_check=None,
) -> dict:
    state = load_egress_state(line_id, home=home, env=env, os_name=os_name)
    if not state:
        return {'status': 'not_configured', 'detail': '尚未配置固定出口。'}
    return eb.verify_egress_proxy(
        int(state['browser_port']),
        state['expected_ipv4'],
        state.get('expected_ipv6'),
        fetcher=fetcher,
        port_ready_check=port_ready_check,
    )


def cleanup_egress(
    line_id: str,
    *,
    purge_browser_profile: bool = False,
    restore_tun_services: bool = False,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    os_name: str | None = None,
) -> dict:
    """Reversibly remove AURELIS proxy profile, shortcuts, and state while preserving installed apps."""
    state_dir = egress_state_dir(line_id, home=home, env=env, os_name=os_name)
    state = load_egress_state(line_id, home=home, env=env, os_name=os_name)
    result = {'had_state': bool(state), 'removed_shortcuts': [], 'client_cleanup': None, 'purged_browser_profile': False}
    if not state:
        return result

    client_manifest = state.get('client_manifest') or {}
    if state.get('client') == core.MANAGED_CORE_ID:
        result['client_cleanup'] = core.cleanup_managed_core(
            state_dir,
            client_manifest,
            line_id=line_id,
            home=home,
            os_name=os_name,
            restore_tun_services=restore_tun_services,
        )
    elif state.get('client') == ec.CLASH_VERGE_ID:
        result['client_cleanup'] = ec.cleanup_clash_verge(client_manifest)
    elif state.get('client') == ec.FLCLASH_ID:
        result['client_cleanup'] = ec.cleanup_flclash(client_manifest)

    result['removed_shortcuts'] = _remove_browser_shortcuts(state, os_name=os_name)

    (state_dir / f'aurelis-{line_id}.yaml').unlink(missing_ok=True)
    (state_dir / 'subscription.url').unlink(missing_ok=True)
    (state_dir / 'egress_state.json').unlink(missing_ok=True)

    if purge_browser_profile:
        base_home = (home or Path.home()).resolve()
        snap_profile = base_home / 'snap/firefox/common/aurelis-egress' / line_id / 'firefox-profile'
        for p in (state_dir / 'browser-profile', state_dir / 'firefox-profile', snap_profile):
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
                result['purged_browser_profile'] = True

    return result


def uninstall_cleanup_all(
    *,
    archive_path: Path | None = None,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    os_name: str | None = None,
    runner=None,
) -> dict:
    """Offline-safe pre-uninstall cleanup: stop all managed cores, restore WinINet/OS proxy,
    remove all AURELIS-Egress-* autostart entries, owned browser shortcuts, and Runtime __pycache__."""
    home = home or Path.home()
    env_map = env if env is not None else os.environ
    cleaned_lines: list[str] = []
    managed_ports: set[int] = {int(ep.DEFAULT_MANAGED_MIXED_PORT), int(ep.DEFAULT_MANAGED_BROWSER_PORT)}
    earliest_snapshot: dict | None = None

    lines = list_configured_egress_lines(home=home, env=env_map, os_name=os_name)
    for cid in lines:
        st = load_egress_state(cid, home=home, env=env_map, os_name=os_name) or {}
        for port_key in ('mixed_port', 'browser_port'):
            val = st.get(port_key)
            if val:
                managed_ports.add(int(val))
        snap = ((st.get('client_manifest') or {}).get('os_system_proxy') or {}).get('snapshot')
        if earliest_snapshot is None and isinstance(snap, dict) and snap:
            if not core.is_aurelis_proxy_snapshot(snap, managed_ports, os_name=os_name):
                earliest_snapshot = dict(snap)

    for cid in lines:
        try:
            cleanup_egress(
                cid,
                purge_browser_profile=False,
                restore_tun_services=False,
                home=home,
                env=env_map,
                os_name=os_name,
            )
            cleaned_lines.append(cid)
        except Exception:
            pass

    forced_proxy_restore = False
    try:
        forced_proxy_restore = core.force_restore_dead_aurelis_proxy(
            managed_ports,
            fallback_snapshot=earliest_snapshot,
            os_name=os_name,
            runner=runner,
        )
    except Exception:
        pass

    removed_autostarts: list[str] = []
    try:
        removed_autostarts = core.remove_all_egress_autostarts(home=home, os_name=os_name)
    except Exception:
        pass

    removed_legacy_shortcuts: list[str] = []
    removed_pycaches = 0
    if _is_windows(os_name):
        if archive_path is not None:
            try:
                arch = Path(archive_path).resolve()
                install_root = arch.parent.parent if arch.parent.name.lower() == 'app' else arch.parent
                runtime_dir = install_root / 'Runtime'
                if runtime_dir.is_dir() and not runtime_dir.is_symlink():
                    for pycache in sorted(runtime_dir.rglob('__pycache__'), reverse=True):
                        if pycache.is_dir() and not pycache.is_symlink():
                            shutil.rmtree(pycache, ignore_errors=True)
                            removed_pycaches += 1
            except OSError:
                pass

    return {
        'cleaned_lines': cleaned_lines,
        'forced_proxy_restore': forced_proxy_restore,
        'removed_autostarts': removed_autostarts,
        'removed_legacy_shortcuts': removed_legacy_shortcuts,
        'removed_pycaches': removed_pycaches,
    }
