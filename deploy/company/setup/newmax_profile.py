"""NewMax's private, per-user AURELIS desktop profile."""
from contextlib import closing, ExitStack
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import threading

from configure import ConfigError, _directory, _info, _lock
from engine import CATALOG_ID, SetupError, UNIFIED_BASE
from fleet import guard
from newmax_session import response_path, session

PROVIDER = 'custom-aurelis-unified'
DEFAULT = 'gpt-6.3-astra'


def find_linux(home):
    home = Path(home)
    for path in (home / '.local/bin/newmax', home / 'Applications/NewMax.AppImage',
                 Path('/opt/NewMax/newmax'), Path('/usr/bin/newmax')):
        if path.is_file() and os.access(path, os.X_OK):
            return path.resolve()
    images = []
    for folder in ('Applications', 'Downloads', '下载'):
        try:
            os.fsencode(folder)
        except UnicodeEncodeError:
            continue
        for path in (home / folder).glob('NewMax-*-x86_64-linux.AppImage'):
            match = re.fullmatch(r'NewMax-(\d+\.\d+\.\d+)-x86_64-linux\.AppImage', path.name)
            if match and not path.is_symlink() and path.is_file() and os.access(path, os.X_OK):
                images.append((tuple(map(int, match[1].split('.'))), path))
    return max(images)[1] if images else None


def find_macos(home):
    """Locate an installed NewMax.app executable on macOS."""
    home = Path(home)
    for root in (Path('/Applications'), home / 'Applications'):
        cand = root / 'NewMax.app/Contents/MacOS/NewMax'
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand.resolve()
    return None


def _registered_windows():
    import winreg
    uninstall = r'Software\Microsoft\Windows\CurrentVersion\Uninstall'
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, uninstall) as root:
                for idx in range(winreg.QueryInfoKey(root)[0]):
                    try:
                        with winreg.OpenKey(root, winreg.EnumKey(root, idx)) as app:
                            name = winreg.QueryValueEx(app, 'DisplayName')[0]
                            if not isinstance(name, str) or name.split(' ')[0].lower() != 'newmax':
                                continue
                            icon = winreg.QueryValueEx(app, 'DisplayIcon')[0]
                            if isinstance(icon, str):
                                yield Path(icon.split(',')[0].strip('"'))
                    except OSError:
                        continue
        except OSError:
            continue


def find_windows(home):
    from windows_apps import _find_desktop_executable, _is_regular_file, _no_reparse_between
    found = _find_desktop_executable(Path(home), ('Programs/NewMax', 'NewMax', 'Programs/NewmaxAI',
                                                'NewmaxAI'), ('NewMax.exe',))
    if found or os.name != 'nt':
        return found
    for exe in _registered_windows():
        if (exe.is_absolute() and not exe.drive.startswith('\\') and exe.name.lower() == 'newmax.exe'
                and _is_regular_file(exe) and _no_reparse_between(Path(exe.anchor), exe)):
            return exe
    return None


def authorized_image_models(rows):
    """Return authorized NewMax image model IDs from a complete /v1/models listing."""
    if not rows:
        return []
    import aurelis_image
    from aurelis_image_mcp import MODEL as IMAGE_MODEL
    return [IMAGE_MODEL] if aurelis_image._supports(rows, IMAGE_MODEL) else []


def _validate_image_models(image_models):
    if image_models is None or image_models == () or image_models == []:
        return []
    if (not isinstance(image_models, (list, tuple))
            or not all(isinstance(m, str) and CATALOG_ID.fullmatch(m) for m in image_models)):
        raise SetupError('VERIFY_FAILED')
    return list(dict.fromkeys(image_models))


def _clear_image_provider(app):
    if 'imageProviderOrder' in app and isinstance(app['imageProviderOrder'], list):
        app['imageProviderOrder'] = [i for i in app['imageProviderOrder'] if i != PROVIDER]
    if app.get('defaultImageProviderId') == PROVIDER:
        app.pop('defaultImageProviderId', None)


def _settings(app, models, endpoint, token, image_models=()):
    providers = app.setdefault('providers', [])
    order = app.setdefault('providerOrder', [])
    image_order = app.get('imageProviderOrder')
    if (not isinstance(providers, list) or not all(isinstance(p, dict) for p in providers)
            or not isinstance(order, list)
            or (image_order is not None and not isinstance(image_order, list))):
        raise SetupError('NEWMAX_PROFILE_ERROR')
    prior = next((p for p in providers if p.get('id') == PROVIDER), None)
    if sum(p.get('id') == PROVIDER for p in providers) > 1:
        raise SetupError('NEWMAX_PROFILE_ERROR')
    if models is None:
        _clear_image_provider(app)
        if not prior:
            return
        providers.remove(prior)
        app['providerOrder'] = [i for i in order if i != PROVIDER]
        if app.get('providerId') == PROVIDER:
            app.pop('providerId')
            app.pop('model', None)
        return
    if not token:
        if prior:
            prior.update(apiKey='', apiKeys=[], enabled=False)
        return
    images = _validate_image_models(image_models)
    # The native picker takes the first provider model on a fresh conversation.
    preferred = app.get('model') if prior and app.get('providerId') == PROVIDER else None
    if preferred not in models:
        preferred = DEFAULT if DEFAULT in models else models[0]
    models = [preferred, *(m for m in models if m != preferred)]
    managed = dict(id=PROVIDER, name='AURELIS', baseUrl=endpoint, enabled=True,
                   models=models, enabledModels=models, apiKey=token, apiKeys=[],
                   apiKeyRotationEnabled=False, apiFormat='openai', openaiApiMode='responses',
                   forceResponsesApi=True, canDelete=True)
    if images:
        managed['imageBaseUrl'] = endpoint
        managed['imageModels'] = images
        app['defaultImageProviderId'] = PROVIDER
        app['imageAutoSwitch'] = False
        img_order = app.setdefault('imageProviderOrder', [])
        if PROVIDER not in img_order:
            img_order.insert(0, PROVIDER)
    else:
        _clear_image_provider(app)
    if prior:
        providers[providers.index(prior)] = managed
    else:
        providers.insert(0, managed)
    if PROVIDER not in order:
        order.insert(0, PROVIDER)
    if not prior or app.get('providerId') == PROVIDER:
        app['model'] = preferred
        app['providerId'] = PROVIDER
    app.update(providerOnboardingCompleted=True, providerOnboardingSkipped=True, modelGatewayEnabled=True)


def _update(root, models=None, endpoint=None, token=None, image_models=()):
    db = root / 'data/newmax.db'
    guard(db)
    for suffix in ('', '-shm', '-wal', '-journal'):
        info = _info(Path(str(db) + suffix), stat.S_ISREG)
        if info and info.st_nlink != 1:
            raise SetupError('NEWMAX_PROFILE_ERROR')
    if not db.exists():
        if not token:
            return
        _directory(db.parent)
        db.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(db, timeout=2)) as con, con:
        con.execute('PRAGMA trusted_schema=OFF')
        con.execute('PRAGMA secure_delete=ON')
        con.execute('BEGIN IMMEDIATE')
        con.execute('CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        row = con.execute("SELECT value FROM settings WHERE key='app'").fetchone()
        app = json.loads(row[0]) if row else {}
        if not isinstance(app, dict):
            raise SetupError('NEWMAX_PROFILE_ERROR')
        _settings(app, models, endpoint, token, image_models)
        con.execute("INSERT OR REPLACE INTO settings VALUES ('app', ?)", (json.dumps(app),))


def _profile_error(exc):
    # A second launch may encounter a running tray process or its final database write.
    if isinstance(exc, ConfigError) and exc.code == 'CONFIG_BUSY':
        return SetupError('CONFIG_BUSY')
    if isinstance(exc, sqlite3.Error) and (getattr(exc, 'sqlite_errorcode', 0) & 0xff) in (
            sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return SetupError('CONFIG_BUSY')
    if isinstance(exc, (ConfigError, sqlite3.Error, ValueError)):
        return SetupError('NEWMAX_PROFILE_ERROR')
    return SetupError('INTERNAL')


def cleanup(root):
    root = Path(root)
    try:
        guard(root / 'data')
        if root.exists():
            with _lock(root):
                _update(root)
    except (ConfigError, OSError, sqlite3.Error, ValueError) as exc:
        raise _profile_error(exc) from None


def launch(executable, root, base, key, models, env, *, line=None, image_models=()):
    """Seed NewMax before startup. Keep the profile locked until the app exits."""
    response_path(base, key, line)
    if (not isinstance(models, (list, tuple))
            or not models or not all(isinstance(m, str) and CATALOG_ID.fullmatch(m) for m in models)):
        raise SetupError('VERIFY_FAILED')
    images = _validate_image_models(image_models)
    root = Path(root)
    data = root / 'data'
    child = {k: v for k, v in env.items() if v != key and not k.upper().startswith(
        ('NEWMAX_', 'AURELIS_', 'ANTHROPIC_', 'OPENAI_', 'NODE_OPTIONS', 'ELECTRON_RUN_AS_NODE'))}
    child.update(NEWMAX_USER_DATA_DIR=str(data), NEWMAX_DISABLE_QUICK_WINDOW='1',
                 HOME=str(root), XDG_CONFIG_HOME=str(root / 'config'), XDG_DATA_HOME=str(root / 'share'),
                 XDG_CACHE_HOME=str(root / 'cache'))
    if os.name == 'nt':
        child.update(USERPROFILE=str(root), APPDATA=str(root / 'roaming'), LOCALAPPDATA=str(root / 'local'))
    lease = ExitStack()
    try:
        guard(data)
        _directory(root)
        lease.enter_context(_lock(root))
        endpoint, token = lease.enter_context(
            session(key, models, base=base, line=line, image_models=images))
        _update(root, list(dict.fromkeys(models)), endpoint, token, images)
        lease.callback(_update, root, [])
        process = subprocess.Popen([str(executable), f'--user-data-dir={data}'], env=child, cwd=root)
    except (ConfigError, OSError, sqlite3.Error, ValueError) as exc:
        lease.close()
        raise _profile_error(exc) from None
    except BaseException:
        lease.close()
        raise

    def release():
        with lease:
            process.wait()

    try:
        threading.Thread(target=release, name='newmax-session', daemon=False).start()
    except RuntimeError:
        process.terminate()
        lease.close()
        raise SetupError('INTERNAL') from None
    return process
