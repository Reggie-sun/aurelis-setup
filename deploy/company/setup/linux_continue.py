"""Authorize and launch the supported local VS Code Continue GPT profile."""
from contextlib import suppress
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from tempfile import mkdtemp

from configure import ConfigError, _digest, _directory, _read, _replace
from engine import LINE, SetupError, UNIFIED_BASE
from fleet import guard
from gpt_messages_continue import continue_entry

MODEL = 'gpt-6.3-astra'
_CONNECT_BASE_RE = re.compile(r'^https://aurelisapi\.com/connect/[a-z][a-z0-9-]{0,27}/v1$')
CLIENT = 'continue-gpt'
EXT_ID = 'continue.continue'
EXT_VERSION = '2.0.0'
SECRET = 'AURELIS_CONTINUE_API_KEY'
EXTENSIONS_DIR = '.vscode/extensions'


def extension(home):
    """Locate the supported version of the installed Continue extension."""
    folder = home / EXTENSIONS_DIR
    pattern = (r'continue[.]continue-2[.]0[.]0(?:-darwin-(?:x64|arm64))?'
               if sys.platform == 'darwin' else
               r'continue[.]continue-2[.]0[.]0(?:-linux-(?:x64|arm64))?')
    for path in sorted(folder.glob(f'{EXT_ID}-{EXT_VERSION}*')):
        if not re.fullmatch(pattern, path.name):
            continue
        try:
            metadata = path / 'package.json'
            guard(metadata)
            raw = _read(metadata)
            if raw is None:
                continue
            info = json.loads(raw)
            if (info.get('publisher'), info.get('name'), info.get('version')) == ('Continue', 'continue', EXT_VERSION):
                return path
        except (ConfigError, OSError, ValueError, TypeError, AttributeError):
            continue
    return None


_MACHO_MAGICS = (
    b'\xcf\xfa\xed\xfe', b'\xfe\xed\xfa\xcf',
    b'\xce\xfa\xed\xfe', b'\xfe\xed\xfa\xce',
    b'\xca\xfe\xba\xbe', b'\xbe\xba\xfe\xca',
)


def editor_command(command):
    path = Path(command).resolve()
    if sys.platform == 'darwin':
        parts = path.parts
        if (len(parts) >= 6 and parts[-1] == 'code' and parts[-2] == 'bin'
                and parts[-3] == 'app' and parts[-4] == 'Resources' and parts[-5] == 'Contents'
                and parts[-6].endswith('.app')):
            electron = path.parents[3] / 'MacOS' / 'Electron'
            if electron.is_file() and os.access(electron, os.X_OK):
                path = electron
        if path.name != 'Electron' or path.parent.name != 'MacOS':
            return None
        try:
            with path.open('rb') as binary:
                return str(path) if binary.read(4) in _MACHO_MAGICS else None
        except OSError:
            return None
    # Official VS Code Linux installs code/bin/code as its CLI wrapper and
    # code/code as the desktop binary. Open the independent desktop directly.
    if (path.name, path.parent.name, path.parent.parent.name) == ('code', 'bin', 'code'):
        desktop = path.parent.parent / 'code'
        if desktop.is_file() and os.access(desktop, os.X_OK):
            path = desktop
    # A shell launcher may exit as soon as it delegates to Electron, so
    # its exit cannot be used to release an active window's runtime.
    if path.name != 'code':
        return None
    try:
        with path.open('rb') as binary:
            return str(path) if binary.read(4) == b'\x7fELF' else None
    except OSError:
        return None


def supports_base(base):
    return bool(_CONNECT_BASE_RE.fullmatch(str(base or '')))


def _managed_entry(state, shortcut, *, verify_profile):
    manifest, roster = state / 'installed.json', state / 'clients.json'
    profile_path = state / 'profiles' / CLIENT / 'continue/config.yaml'
    try:
        guard(manifest)
        record = json.loads(_read(manifest) or b'{}')
        if record.get('line') != state.name or record.get('device_denied'):
            return False
        files = record['files']
        paths = (roster, profile_path, shortcut) if verify_profile else (roster, shortcut)
        data = {}
        for path in paths:
            guard(path)
            raw = _read(path)
            if not raw or _digest(raw) != files.get(str(path), {}).get('after_hash'):
                return False
            data[path] = raw
        return json.loads(data[roster]).get(CLIENT, {}).get('ids') == [MODEL]
    except (ConfigError, OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def managed_pilot(state_root, menu):
    """Recognize only a recorded pilot or its previously configured unified successor."""
    suffix = '.command' if sys.platform == 'darwin' else '.desktop'
    if _managed_entry(state_root / 'unified', menu / f'aurelis-harness-{CLIENT}{suffix}',
                      verify_profile=False):
        # The unified profile itself can be restored if edited. Its owned launcher and roster still prove discovery.
        return True
    try:
        guard(state_root / 'installed.json')
        states = list(state_root.iterdir())
    except (ConfigError, OSError):
        return False
    for state in states:
        line = state.name
        if line in ('personal', 'unified') or not LINE.fullmatch(line):
            continue
        shortcut = menu / f'aurelis-{line}-harness-{CLIENT}{suffix}'
        if _managed_entry(state, shortcut, verify_profile=True):
            return True
    return False


def unified_config():
    """Keep this isolated profile on the authorized official Chat provider."""
    model = {
        'name': 'AURELIS GPT',
        'model': MODEL,
        'provider': 'openai',
        'apiBase': UNIFIED_BASE,
        'apiKey': '${{ secrets.' + SECRET + ' }}',
        'roles': ['chat'],
        'capabilities': ['tool_use'],
        'useResponsesApi': False,
        'useLegacyCompletionsEndpoint': False,
    }
    # Keep the existing ownership header for managed-file merge and cleanup.
    return {'name': 'AURELIS GPT 专线', 'version': '1.0.0', 'schema': 'v1', 'models': [model]}


def profile(root, base, ids, rows, *, unified=False):
    if unified:
        from model_catalog import parse_catalog
        matching = [row for row in rows if isinstance(row, dict) and row.get('id') == MODEL]
        if (base != UNIFIED_BASE or ids != [MODEL] or len(matching) != 1
                or MODEL not in parse_catalog(matching, unified=True)['chat']):
            return None
        content = unified_config()
    else:
        if not supports_base(base) or MODEL not in ids:
            return None
        catalog = {'data': rows}
        try:
            result = continue_entry(catalog, MODEL, base, tools=True, accepted=(MODEL,))
        except ValueError:
            return None
        result['apiKey'] = '${{ secrets.' + SECRET + ' }}'
        content = {'name': 'AURELIS GPT 专线', 'version': '1.0.0', 'schema': 'v1', 'models': [result]}
    return [MODEL], {root / CLIENT / 'continue/config.yaml': (json.dumps(content, indent=2, ensure_ascii=False) + '\n').encode()}


def window_package(root, home):
    package = extension(home)
    if package is None:
        raise SetupError('CLIENT_MISSING')
    dot_env = root / CLIENT / 'continue/.env'
    guard(dot_env)
    if dot_env.is_symlink() or dot_env.exists():
        raise SetupError('CONFIG_CONFLICT')
    return package


def window_args(runtime, package):
    extensions = runtime / 'extensions'
    _directory(extensions)
    (extensions / package.name).symlink_to(package, target_is_directory=True)
    editor = runtime / 'editor'
    user = editor / 'User'
    _directory(user)
    settings = {
        'telemetry.telemetryLevel': 'off',
        'continue.telemetryEnabled': False,
        'continue.enableTabAutocomplete': False,
        'extensions.autoUpdate': False,
        'extensions.autoCheckUpdates': False,
        'update.mode': 'none',
        'workbench.startupEditor': 'none',
        'chat.disableAIFeatures': True,
    }
    _replace(user / 'settings.json', json.dumps(settings).encode(), None)
    return ['--new-window', '--user-data-dir', str(editor), '--extensions-dir', str(extensions),
            '--disable-extension', 'GitHub.copilot', '--disable-extension', 'GitHub.copilot-chat']


def _rmtree_at(name, dir_fd):
    """Remove a subdirectory relative to an open dir_fd without following symlinks (Python 3.10+ safe)."""
    with suppress(FileNotFoundError):
        child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
        try:
            for entry in os.listdir(child):
                with suppress(FileNotFoundError):
                    info = os.stat(entry, dir_fd=child, follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        _rmtree_at(entry, child)
                    else:
                        os.unlink(entry, dir_fd=child)
        finally:
            os.close(child)
        os.rmdir(name, dir_fd=dir_fd)


def release(path, directory):
    """Release only the owned runtime inode and never follow its links."""
    initial = os.fstat(directory)
    identity = (initial.st_dev, initial.st_ino, initial.st_uid)

    def matches():
        try:
            current = path.lstat()
        except FileNotFoundError:
            return False
        return (stat.S_ISDIR(current.st_mode)
                and (current.st_dev, current.st_ino, current.st_uid) == identity)

    if not matches() or not shutil.rmtree.avoids_symlink_attacks:
        return
    # Work through the still-open directory, rather than following the
    # visible root name if another process renames or replaces it.
    for name in os.listdir(directory):
        if not matches():
            return
        with suppress(FileNotFoundError):
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                _rmtree_at(name, directory)
            else:
                os.unlink(name, dir_fd=directory)
    if matches():
        path.rmdir()


def launch(root, home, executable, args, env):
    binary = editor_command(executable)
    if binary is None:
        raise SetupError('CLIENT_MISSING')
    package = window_package(root, home)
    # Electron's fallback Unix socket needs a short pathname.
    runtime = Path(mkdtemp(prefix='aurelis-continue-', dir='/tmp'))
    directory = os.open(runtime, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    process = None
    try:
        process = subprocess.Popen([binary, *args, *window_args(runtime, package)], env=env,
                                   start_new_session=True)
        return process.wait()
    finally:
        try:
            # An interrupted supervisor must not remove files in use by
            # an independently running editor. An ordinary exit is reaped.
            if process is None or process.poll() is not None:
                release(runtime, directory)
        finally:
            os.close(directory)
