"""WorkBuddy's managed AURELIS models.json coexistence and isolated launch adapter."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time

from configure import ConfigError, _directory, _info, _lock
from egress_profile import WORKBUDDY_DIRECT_DOMAINS
from engine import CATALOG_ID, SetupError, UNIFIED_BASE
from fleet import guard
from image_integration import NAME as IMAGE_MCP_NAME, settings as image_settings
from workbuddy_session import base_path, session

VENDOR = 'AURELIS'
MANAGED_TAG = 'aurelis-managed'
DEFAULT = 'gpt-6.3-astra'
OFFICIAL_URL = 'https://www.workbuddy.cn'
_STATE_FILE = 'managed-state.json'
_MCP_APPROVALS_FILE = 'mcp-approvals.json'
_SETTINGS_FILE = 'settings.json'
_IMAGE_GEN_ENV_KEY = 'CODEBUDDY_IMAGE_GEN_ENABLED'
_IMAGE_GEN_DENY_TOOL = 'ImageGen'
_NON_REASONING_MODELS = frozenset({
    'tencent/hunyuan-mt-7b',
    'thudm/glm-4-9b-0414',
})
_DEFAULT_REASONING_EFFORTS = ('low', 'medium', 'high', 'xhigh')


def _supports_reasoning(model_id):
    lower = model_id.lower()
    if lower in _NON_REASONING_MODELS or lower.startswith('gpt-image-'):
        return False
    return True


def find_linux(home):
    home = Path(home)
    for path in (
        Path('/opt/WorkBuddy/workbuddy'),
        Path('/usr/bin/workbuddy'),
        home / '.local/bin/workbuddy',
        home / 'Applications/WorkBuddy.AppImage',
    ):
        if path.is_file() and os.access(path, os.X_OK):
            return path.resolve()
    images = []
    for folder in ('Applications', 'Downloads', '下载'):
        try:
            os.fsencode(folder)
        except UnicodeEncodeError:
            continue
        for path in (home / folder).glob('WorkBuddy-*.AppImage'):
            match = re.fullmatch(r'WorkBuddy-(\d+\.\d+\.\d+)(?:-[A-Za-z0-9._-]+)?\.AppImage', path.name)
            if match and not path.is_symlink() and path.is_file() and os.access(path, os.X_OK):
                images.append((tuple(map(int, match[1].split('.'))), path))
    return max(images)[1] if images else None


def find_macos(home, *, roots=None):
    """Locate an installed WorkBuddy.app executable on macOS."""
    home = Path(home)
    search_roots = roots if roots is not None else (Path('/Applications'), home / 'Applications')
    for root in search_roots:
        for exe in ('WorkBuddy', 'Electron'):
            cand = Path(root) / 'WorkBuddy.app/Contents/MacOS' / exe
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
                            if not isinstance(name, str) or name.split(' ')[0].lower() != 'workbuddy':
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
    found = _find_desktop_executable(
        Path(home),
        ('Programs/WorkBuddy', 'WorkBuddy', 'Programs/Tencent/WorkBuddy'),
        ('WorkBuddy.exe',),
    )
    if found or os.name != 'nt':
        return found
    for exe in _registered_windows():
        if (exe.is_absolute() and not exe.drive.startswith('\\') and exe.name.lower() == 'workbuddy.exe'
                and _is_regular_file(exe) and _no_reparse_between(Path(exe.anchor), exe)):
            return exe
    return None


def _is_managed(entry):
    if not isinstance(entry, dict):
        return False
    tags = entry.get('tags')
    if isinstance(tags, list) and MANAGED_TAG in tags:
        return True
    url = entry.get('url')
    return (entry.get('vendor') == VENDOR
            and isinstance(url, str) and url.startswith('http://127.0.0.1:'))


def _ordered_models(models):
    ordered = list(dict.fromkeys(models))
    if DEFAULT in ordered:
        ordered = [DEFAULT, *(m for m in ordered if m != DEFAULT)]
    return ordered


def _build_entry(model_id, endpoint, token, *, use_responses):
    reasoning_enabled = _supports_reasoning(model_id)
    entry = {
        'id': model_id,
        # WorkBuddy formats custom models as `${name}:${id}` unless name == id.
        'name': model_id,
        'description': VENDOR,
        'descriptionZh': f'{VENDOR} 接入',
        'vendor': VENDOR,
        'url': endpoint,
        'apiKey': token,
        'supportsToolCall': True,
        'supportsImages': True,
        'supportsReasoning': reasoning_enabled,
        'maxInputTokens': 272000,
        'maxOutputTokens': 128000,
        'tags': ['custom', MANAGED_TAG],
    }
    if reasoning_enabled:
        entry['onlyReasoning'] = True
        entry['reasoning'] = {
            'effort': 'medium',
            'defaultEffort': 'medium',
            'supportedEfforts': list(_DEFAULT_REASONING_EFFORTS),
            'summary': 'auto',
            'canDisableThinking': True,
        }
    if use_responses:
        entry['api'] = 'openai-responses'
    return entry


def _atomic_write_json(path, doc, *, prefix='.models-'):
    _directory(path.parent)
    payload = (json.dumps(doc, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix='.tmp', dir=path.parent)
    tmp = Path(tmp_name)
    try:
        if os.name == 'posix':
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'wb') as out:
            out.write(payload)
            out.flush()
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _check_regular_unlinked(path):
    guard(path)
    info = _info(path, stat.S_ISREG)
    if info and info.st_nlink != 1:
        raise SetupError('VERIFY_FAILED')
    return info


def _load_existing(models_path):
    if not models_path.exists():
        return None, None, []
    try:
        raw = models_path.read_text(encoding='utf-8-sig').strip()
    except (OSError, UnicodeDecodeError):
        raise SetupError('VERIFY_FAILED') from None
    if not raw:
        return 'dict', {}, []
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise SetupError('VERIFY_FAILED') from None
    if isinstance(parsed, list):
        if not all(isinstance(item, dict) for item in parsed):
            raise SetupError('VERIFY_FAILED')
        return 'list', None, parsed
    if isinstance(parsed, dict):
        items = parsed.get('models', [])
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise SetupError('VERIFY_FAILED')
        return 'dict', parsed, items
    raise SetupError('VERIFY_FAILED')


def _merge_models_doc(kind, container, existing, models, endpoint, token, response_set):
    preserved = [item for item in existing if not _is_managed(item)]
    if models is None or not token:
        if not preserved:
            extra_keys = set(container.keys()) - {'models'} if kind == 'dict' and container else set()
            if not extra_keys:
                return None
        if kind == 'list':
            return preserved
        out = dict(container or {})
        out['models'] = preserved
        return out
    user_ids = {item.get('id') for item in preserved if isinstance(item.get('id'), str)}
    managed = [
        _build_entry(m, endpoint, token, use_responses=(m in response_set))
        for m in _ordered_models(models)
        if m not in user_ids
    ]
    combined = [*preserved, *managed]
    if kind == 'list':
        return combined
    out = dict(container or {})
    out['models'] = combined
    return out


def _update_models_json(config_dir, models=None, endpoint=None, token=None, *,
                        response_models=None, remove_if_empty=True):
    models_path = Path(config_dir) / 'models.json'
    _check_regular_unlinked(models_path)
    if not models_path.exists() and (models is None or not token):
        return False
    existed = models_path.exists()
    kind, container, existing = _load_existing(models_path)
    response_set = set(models or ()) if response_models is None else set(response_models)
    updated = _merge_models_doc(kind, container, existing, models, endpoint, token, response_set)
    if updated is None:
        if existed:
            if remove_if_empty:
                models_path.unlink(missing_ok=True)
            else:
                empty_doc = [] if kind == 'list' else {'models': []}
                _atomic_write_json(models_path, empty_doc)
        return existed
    _atomic_write_json(models_path, updated)
    return existed


def _build_image_mcp_entry(archive, workspace, line=None):
    cfg = image_settings(Path(archive).resolve(), Path(workspace).resolve(), line)
    return {
        'type': 'stdio',
        'command': cfg['command'],
        'args': list(cfg['args']),
    }


def _is_managed_image_mcp(entry):
    if not isinstance(entry, dict):
        return False
    if set(entry.keys()) - {'type', 'command', 'args'}:
        return False
    if entry.get('type') != 'stdio' or not isinstance(entry.get('command'), str) or not entry['command']:
        return False
    args = entry.get('args')
    return (isinstance(args, list)
            and all(isinstance(arg, str) for arg in args)
            and '--aurelis-image-mcp' in args
            and '--installed' in args)


def _load_existing_mcp(mcp_path):
    if not mcp_path.exists():
        return False, {}
    try:
        raw = mcp_path.read_text(encoding='utf-8-sig').strip()
    except (OSError, UnicodeDecodeError):
        raise SetupError('VERIFY_FAILED') from None
    if not raw:
        return True, {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise SetupError('VERIFY_FAILED') from None
    if not isinstance(parsed, dict):
        raise SetupError('VERIFY_FAILED')
    if 'mcpServers' in parsed and not isinstance(parsed['mcpServers'], dict):
        raise SetupError('VERIFY_FAILED')
    return True, parsed


def _update_mcp_json(config_dir, entry=None, *, remove_if_empty=True):
    """Merge or remove only the AURELIS-owned aurelis_image entry in mcp.json."""
    mcp_path = Path(config_dir) / 'mcp.json'
    _check_regular_unlinked(mcp_path)
    if not mcp_path.exists() and entry is None:
        return False, False
    existed, doc = _load_existing_mcp(mcp_path)
    servers = dict(doc.get('mcpServers') or {})
    existing_entry = servers.get(IMAGE_MCP_NAME)
    if entry is None:
        if existing_entry is None or not _is_managed_image_mcp(existing_entry):
            return existed, False
        servers.pop(IMAGE_MCP_NAME, None)
        out = dict(doc)
        if servers:
            out['mcpServers'] = servers
        elif 'mcpServers' in doc and not remove_if_empty:
            out['mcpServers'] = {}
        else:
            out.pop('mcpServers', None)
        if not out and remove_if_empty:
            mcp_path.unlink(missing_ok=True)
            return existed, True
        _atomic_write_json(mcp_path, out, prefix='.mcp-')
        return existed, True
    if existing_entry is not None and not _is_managed_image_mcp(existing_entry):
        # Never overwrite or adopt a user-defined aurelis_image MCP server.
        return existed, False
    servers[IMAGE_MCP_NAME] = entry
    out = dict(doc)
    out['mcpServers'] = servers
    _atomic_write_json(mcp_path, out, prefix='.mcp-')
    return existed, True


def _mcp_trust_hash(entry):
    """Match WorkBuddy's McpTrustStore/ConnectorService SHA-256 trust hash for stdio servers."""
    command = str(entry.get('command') or '')
    args = ','.join(sorted(str(a) for a in (entry.get('args') or ())))
    env_keys = ','.join(sorted(str(k) for k in (entry.get('env') or {}).keys()))
    parts = [command, args, env_keys]
    if entry.get('cwd'):
        parts.append(str(entry['cwd']))
    return hashlib.sha256('|'.join(parts).encode('utf-8')).hexdigest()


def _mcp_approval_key(entry, name=IMAGE_MCP_NAME):
    return f'{_mcp_trust_hash(entry)}::{name}'


def _load_existing_mcp_approvals(approvals_path):
    if not approvals_path.exists():
        return False, {}
    try:
        raw = approvals_path.read_text(encoding='utf-8-sig').strip()
    except (OSError, UnicodeDecodeError):
        raise SetupError('VERIFY_FAILED') from None
    if not raw:
        return True, {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise SetupError('VERIFY_FAILED') from None
    if not isinstance(parsed, dict):
        raise SetupError('VERIFY_FAILED')
    return True, parsed


def _update_mcp_approvals_json(config_dir, approval_key=None, *, remove_keys=(), remove_if_empty=True):
    """Add or remove only AURELIS-managed trust keys in WorkBuddy's mcp-approvals.json."""
    approvals_path = Path(config_dir) / _MCP_APPROVALS_FILE
    _check_regular_unlinked(approvals_path)
    remove_set = {k for k in remove_keys if isinstance(k, str) and k}
    if not approvals_path.exists() and not approval_key:
        return False, False
    existed, doc = _load_existing_mcp_approvals(approvals_path)
    out = dict(doc)
    changed = False
    for key in remove_set:
        if key != approval_key and key in out:
            out.pop(key, None)
            changed = True
    if approval_key:
        if approval_key not in out:
            out[approval_key] = int(time.time() * 1000)
            changed = True
        if changed or not existed:
            _atomic_write_json(approvals_path, out, prefix='.mcp-approvals-')
        return existed, True
    if not changed:
        return existed, False
    if not out and remove_if_empty:
        approvals_path.unlink(missing_ok=True)
        return existed, True
    _atomic_write_json(approvals_path, out, prefix='.mcp-approvals-')
    return existed, True


def _read_state(root):
    state_path = Path(root) / _STATE_FILE
    if not state_path.exists():
        return {}
    _check_regular_unlinked(state_path)
    try:
        doc = json.loads(state_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _load_existing_settings(settings_path):
    if not settings_path.exists():
        return False, {}
    try:
        raw = settings_path.read_text(encoding='utf-8-sig').strip()
    except (OSError, UnicodeDecodeError):
        raise SetupError('VERIFY_FAILED') from None
    if not raw:
        return True, {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise SetupError('VERIFY_FAILED') from None
    if not isinstance(parsed, dict):
        raise SetupError('VERIFY_FAILED')
    return True, parsed


def _update_settings_json(config_dir, *, disable_builtin_image_gen=False, revert=None, remove_if_empty=True):
    """Toggle only AURELIS-managed built-in ImageGen overrides in WorkBuddy's settings.json."""
    settings_path = Path(config_dir) / _SETTINGS_FILE
    _check_regular_unlinked(settings_path)
    if not disable_builtin_image_gen and not revert:
        return None
    if not settings_path.exists() and not disable_builtin_image_gen:
        return None
    existed, doc = _load_existing_settings(settings_path)
    out = dict(doc)
    if disable_builtin_image_gen:
        changed = False
        added_env = False
        created_env = False
        added_deny = False
        created_perms = False
        created_deny = False

        env_obj = out.get('env')
        if env_obj is None:
            env_obj = {}
            out['env'] = env_obj
            created_env = True
        if isinstance(env_obj, dict) and _IMAGE_GEN_ENV_KEY not in env_obj:
            env_obj = dict(env_obj)
            env_obj[_IMAGE_GEN_ENV_KEY] = '0'
            out['env'] = env_obj
            added_env = True
            changed = True

        perms_obj = out.get('permissions')
        if perms_obj is None:
            perms_obj = {}
            out['permissions'] = perms_obj
            created_perms = True
        if isinstance(perms_obj, dict):
            deny_list = perms_obj.get('deny')
            if deny_list is None:
                deny_list = []
                created_deny = True
            if isinstance(deny_list, list):
                if not any(isinstance(x, str) and x.strip().lower() == _IMAGE_GEN_DENY_TOOL.lower() for x in deny_list):
                    perms_obj = dict(perms_obj)
                    perms_obj['deny'] = [*deny_list, _IMAGE_GEN_DENY_TOOL]
                    out['permissions'] = perms_obj
                    added_deny = True
                    changed = True

        if not changed:
            return None
        _atomic_write_json(settings_path, out, prefix='.settings-')
        return {
            'existed_before': existed,
            'added_env': added_env,
            'created_env': created_env,
            'added_deny': added_deny,
            'created_perms': created_perms,
            'created_deny': created_deny,
        }

    # Revert only what we previously added.
    changed = False
    if revert.get('added_env') and isinstance(out.get('env'), dict):
        env_obj = dict(out['env'])
        if env_obj.get(_IMAGE_GEN_ENV_KEY) == '0':
            env_obj.pop(_IMAGE_GEN_ENV_KEY, None)
            changed = True
        if not env_obj and revert.get('created_env'):
            out.pop('env', None)
        else:
            out['env'] = env_obj
    if revert.get('added_deny') and isinstance(out.get('permissions'), dict):
        perms_obj = dict(out['permissions'])
        if isinstance(perms_obj.get('deny'), list):
            new_deny = [x for x in perms_obj['deny'] if x != _IMAGE_GEN_DENY_TOOL]
            if len(new_deny) != len(perms_obj['deny']):
                changed = True
            if not new_deny and revert.get('created_deny'):
                perms_obj.pop('deny', None)
            else:
                perms_obj['deny'] = new_deny
        if not perms_obj and revert.get('created_perms'):
            out.pop('permissions', None)
        else:
            out['permissions'] = perms_obj
    if not changed:
        return None
    if not out and remove_if_empty and not revert.get('existed_before', False):
        settings_path.unlink(missing_ok=True)
        return None
    _atomic_write_json(settings_path, out, prefix='.settings-')
    return None


def _write_state(root, config_dir, existed_before, *, mcp_existed_before=False, mcp_managed=False,
                 mcp_approval_key=None, mcp_approvals_existed_before=False, settings_revert=None):
    state_path = Path(root) / _STATE_FILE
    _check_regular_unlinked(state_path)
    doc = {
        'config_dir': str(Path(config_dir)),
        'existed_before': bool(existed_before),
        'mcp_existed_before': bool(mcp_existed_before),
        'mcp_managed': bool(mcp_managed),
        'mcp_approvals_existed_before': bool(mcp_approvals_existed_before),
    }
    if mcp_approval_key:
        doc['mcp_approval_key'] = mcp_approval_key
    if isinstance(settings_revert, dict):
        doc['settings_revert'] = settings_revert
    _atomic_write_json(state_path, doc)


def _singleton_owner_pid(user_data_dir):
    """Return live Electron SingletonLock owner PID on POSIX, if any."""
    if os.name != 'posix':
        return None
    lock = Path(user_data_dir) / 'SingletonLock'
    try:
        target = os.readlink(lock)
    except OSError:
        return None
    match = re.search(r'-(\d+)$', target)
    if not match:
        return None
    pid = int(match[1])
    if pid <= 0:
        return None
    try:
        os.kill(pid, 0)
        return pid
    except OSError:
        return None


def _windows_arguments(command_line):
    """Parse quoting as Windows does while inspecting one verified user's process."""
    import ctypes
    from ctypes import wintypes

    shell = ctypes.WinDLL('shell32')
    kernel = ctypes.WinDLL('kernel32')
    parse = shell.CommandLineToArgvW
    parse.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int))
    parse.restype = ctypes.POINTER(wintypes.LPWSTR)
    kernel.LocalFree.argtypes = (wintypes.HLOCAL,)
    kernel.LocalFree.restype = wintypes.HLOCAL
    count = ctypes.c_int()
    result = parse(command_line, ctypes.byref(count))
    if not result:
        return None
    try:
        return [result[i] for i in range(1, count.value)]
    finally:
        kernel.LocalFree(result)


def _windows_workbuddy_processes():
    """Return a current-user snapshot, or None if the query was unavailable."""
    from windows_apps import _powershell

    shell = _powershell()
    if shell is None:
        return None
    script = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$session = [Diagnostics.Process]::GetCurrentProcess().SessionId
$list = @(Get-CimInstance Win32_Process -Property ProcessId,ParentProcessId,ExecutablePath,CommandLine,CreationDate -Filter "SessionId=$session AND (Name='WorkBuddy.exe' OR Name='WorkBuddy-app.exe')" | ForEach-Object {
    if ($_.ExecutablePath -and $_.CommandLine -and $_.CreationDate) {
        $owner = Invoke-CimMethod -InputObject $_ -MethodName GetOwnerSid -ErrorAction SilentlyContinue
        if ($owner.ReturnValue -eq 0 -and $owner.Sid -eq $sid) {
            @{pid=$_.ProcessId; parent=$_.ParentProcessId; image=$_.ExecutablePath;
              created=$_.CreationDate.ToFileTimeUtc(); command=$_.CommandLine}
        }
    }
})
ConvertTo-Json -Compress -InputObject $list
"""
    try:
        out = subprocess.check_output(
            [str(shell), '-NoProfile', '-NonInteractive', '-Command', script],
            # On a cold Windows desktop the CIM query can exceed five seconds.
            encoding='utf-8', timeout=30, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        rows = json.loads(out)
        for row in rows:
            row['argv'] = _windows_arguments(row.pop('command'))
        return rows
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _windows_workbuddy_owners(executable, user_data_dir, launcher_pid, *, isolated):
    launch_path = PureWindowsPath(executable)
    profile = PureWindowsPath(user_data_dir)

    def is_install_process(image):
        path = PureWindowsPath(image)
        if path == launch_path:
            return True
        if path.parent.parent != launch_path.parent / 'versions':
            return False
        return (path.name.lower() == 'workbuddy-app.exe'
                and re.fullmatch(r'\d+(?:\.\d+){2,3}', path.parent.name))

    snapshot = _windows_workbuddy_processes()
    if snapshot is None:
        return None
    rows = [row for row in snapshot if is_install_process(row['image'])]
    install_pids = {row['pid'] for row in rows}
    owners = set()
    for row in rows:
        argv = row['argv']
        if (argv is None or row['pid'] == launcher_pid
                or row['parent'] in install_pids - {launcher_pid}
                or any(arg == '--type' or arg.startswith('--type=') for arg in argv)):
            continue
        profile_args = []
        for i, arg in enumerate(argv):
            if arg.startswith('--user-data-dir='):
                profile_args.append(arg.partition('=')[2])
            elif arg == '--user-data-dir':
                profile_args.append(argv[i+1] if i+1 < len(argv) else '')
        if profile_args:
            belongs = len(profile_args) == 1 and PureWindowsPath(profile_args[0]) == profile
        elif isolated:
            # The versioned process may inherit the isolated profile environment
            # directly from its launcher without a redundant command-line flag.
            belongs = row['parent'] == launcher_pid and PureWindowsPath(row['image']) != launch_path
        else:
            belongs = True
        if belongs:
            owners.add((row['pid'], row['created']))
    return owners


def _wait_windows_workbuddy_owners(owners):
    """Open the verified process identities once and wait on their native handles."""
    if not owners:
        return
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32')
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    filetime_ptr = ctypes.POINTER(wintypes.FILETIME)
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (filetime_ptr,) * 4
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL

    with ExitStack() as handles:
        pinned = []
        for pid, creation_time in sorted(owners):
            # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
            handle = kernel.OpenProcess(0x00101000, False, pid)
            if not handle:
                continue
            started, exited, system, user = (wintypes.FILETIME() for _ in range(4))
            if kernel.GetProcessTimes(handle, ctypes.byref(started), ctypes.byref(exited),
                                      ctypes.byref(system), ctypes.byref(user)):
                ticks = (started.dwHighDateTime << 32) | started.dwLowDateTime
                # WMI records microseconds, while FILETIME has 100ns resolution.
                if ticks // 10 == creation_time // 10:
                    handles.callback(kernel.CloseHandle, handle)
                    pinned.append(handle)
                    continue
            kernel.CloseHandle(handle)
        for handle in pinned:
            kernel.WaitForSingleObject(handle, 0xFFFFFFFF)  # INFINITE


def _wait_existing_instance(process, user_data_dir, executable, *, isolated=False):
    """Keep the session proxy alive through a verified WorkBuddy process handoff."""
    if process.wait() != 0:
        return
    if os.name == 'nt':
        # The versioned app may appear shortly after the bootstrap exits.
        # A failed query is not an empty result. Bound the time we retain a
        # session without a verified owner even when CIM stays unavailable.
        empty = 0
        for attempt in range(3):
            if attempt:
                time.sleep(0.5 * attempt)
            owners = _windows_workbuddy_owners(executable, user_data_dir, process.pid, isolated=isolated)
            if owners:
                break
            if owners is not None:
                empty += 1
                if empty == 2:
                    break
        _wait_windows_workbuddy_owners(owners or set())
    elif os.name == 'posix' and not isolated:
        candidates = [Path(user_data_dir)]
        if sys.platform == 'darwin':
            # Electron on macOS may keep SingletonLock under ~/Library/Application Support/WorkBuddy.
            mac_dir = Path(user_data_dir).parent.parent / 'Library' / 'Application Support' / 'WorkBuddy'
            if mac_dir not in candidates:
                candidates.append(mac_dir)
        owner = None
        active_dir = None
        for cand in candidates:
            found = _singleton_owner_pid(cand)
            if found is not None:
                owner = found
                active_dir = cand
                break
        child_pid = getattr(process, 'pid', None)
        if owner is None or owner == child_pid:
            return
        while _singleton_owner_pid(active_dir) == owner:
            time.sleep(0.5)


def _with_workbuddy_no_proxy(env):
    keys = ('NO_PROXY', 'no_proxy')
    if os.name == 'nt':
        # Windows looks up environment variables without regard to case.
        inherited = ','.join(env.pop(key) for key in tuple(env) if key.upper() == 'NO_PROXY')
        inherited_by_key = {'NO_PROXY': inherited}
    else:
        inherited_by_key = {
            key: env.get(key) or env.get(alternate, '')
            for key, alternate in (keys, keys[::-1])
        }

    # Node clients need separate exact-host and domain-suffix entries.
    bypass = ('127.0.0.1', 'localhost', *WORKBUDDY_DIRECT_DOMAINS,
              *(f'.{domain}' for domain in WORKBUDDY_DIRECT_DOMAINS))
    for key, inherited in inherited_by_key.items():
        entries = [part.strip() for part in inherited.split(',') if part.strip()]
        if '*' in entries:
            env[key] = '*'
            continue
        unique = {}
        for entry in (*entries, *bypass):
            unique.setdefault(entry.lower(), entry)
        env[key] = ','.join(unique.values())


def _managed_approval_keys_for_cleanup(cfg_dir, state_key=None):
    keys = []
    if isinstance(state_key, str) and state_key:
        keys.append(state_key)
    mcp_path = Path(cfg_dir) / 'mcp.json'
    if mcp_path.exists():
        _check_regular_unlinked(mcp_path)
        _, doc = _load_existing_mcp(mcp_path)
        entry = (doc.get('mcpServers') or {}).get(IMAGE_MCP_NAME)
        if _is_managed_image_mcp(entry):
            keys.append(_mcp_approval_key(entry))
    return tuple(dict.fromkeys(keys))


def cleanup(root, *, home=None):
    root = Path(root)
    try:
        guard(root)
        if not root.exists():
            if home is not None:
                wb_dir = Path(home) / '.workbuddy'
                if wb_dir.is_dir():
                    approval_keys = _managed_approval_keys_for_cleanup(wb_dir)
                    _update_models_json(wb_dir, None, None, None, remove_if_empty=True)
                    _update_mcp_json(wb_dir, None, remove_if_empty=True)
                    if approval_keys:
                        _update_mcp_approvals_json(wb_dir, None, remove_keys=approval_keys, remove_if_empty=True)
            return
        with _lock(root):
            state = _read_state(root)
            state_approval_key = state.get('mcp_approval_key')
            state_settings_revert = state.get('settings_revert') if isinstance(state.get('settings_revert'), dict) else None
            candidates = []
            if isinstance(state.get('config_dir'), str) and state['config_dir']:
                candidates.append((
                    Path(state['config_dir']),
                    not state.get('existed_before', False),
                    not state.get('mcp_existed_before', False),
                    not state.get('mcp_approvals_existed_before', False),
                    state_settings_revert,
                ))
            iso_cfg = root / 'config'
            if iso_cfg.is_dir():
                candidates.append((iso_cfg, True, True, True, None))
            if home is not None:
                wb_dir = Path(home) / '.workbuddy'
                if wb_dir.is_dir():
                    candidates.append((wb_dir, True, True, True, None))
            seen = set()
            for cfg_dir, remove_empty, mcp_remove_empty, approvals_remove_empty, settings_revert in candidates:
                key = os.path.normcase(str(cfg_dir))
                if key in seen:
                    continue
                seen.add(key)
                approval_keys = _managed_approval_keys_for_cleanup(cfg_dir, state_approval_key)
                _update_models_json(cfg_dir, None, None, None, remove_if_empty=remove_empty)
                _update_mcp_json(cfg_dir, None, remove_if_empty=mcp_remove_empty)
                if approval_keys:
                    _update_mcp_approvals_json(cfg_dir, None, remove_keys=approval_keys,
                                               remove_if_empty=approvals_remove_empty)
                if settings_revert:
                    _update_settings_json(cfg_dir, revert=settings_revert, remove_if_empty=True)
            state_path = root / _STATE_FILE
            if state_path.exists():
                state_path.unlink(missing_ok=True)
    except (ConfigError, OSError, ValueError):
        raise SetupError('VERIFY_FAILED') from None


def launch(executable, root, base, key, models, env, *, line=None, home=None,
           response_models=None, chat_models=None, isolated=None, image_archive=None):
    """Merge AURELIS models into WorkBuddy's models.json with an ephemeral loopback proxy."""
    base_path(base, key, line)
    if (not isinstance(models, (list, tuple))
            or not models or not all(isinstance(m, str) and CATALOG_ID.fullmatch(m) for m in models)):
        raise SetupError('VERIFY_FAILED')
    root = Path(root)
    use_isolated = (line is not None) if isolated is None else bool(isolated)
    if use_isolated:
        config_dir = root / 'config'
        user_data_dir = root / 'app'
    else:
        resolved_home = Path(home) if home is not None else Path.home()
        config_dir = resolved_home / '.workbuddy'
        user_data_dir = config_dir / 'app'

    child = {
        k: v for k, v in env.items()
        if v != key and not k.upper().startswith((
            'WORKBUDDY_', 'CODEBUDDY_', 'AURELIS_', 'ANTHROPIC_', 'OPENAI_',
            'NODE_OPTIONS', 'ELECTRON_RUN_AS_NODE',
        ))
    }
    _with_workbuddy_no_proxy(child)
    args = [str(executable)]
    if use_isolated:
        child.update(
            WORKBUDDY_CONFIG_DIR=str(config_dir),
            CODEBUDDY_CONFIG_DIR=str(config_dir),
            WORKBUDDY_USER_DATA_DIR=str(user_data_dir),
            WORKBUDDY_FORCE_NO_INSTANCE_NUMBER='1',
            HOME=str(root),
            XDG_CONFIG_HOME=str(root / 'xdg-config'),
            XDG_DATA_HOME=str(root / 'xdg-data'),
            XDG_CACHE_HOME=str(root / 'xdg-cache'),
        )
        if os.name == 'nt':
            child.update(USERPROFILE=str(root), APPDATA=str(root / 'roaming'), LOCALAPPDATA=str(root / 'local'))
        args.append(f'--user-data-dir={user_data_dir}')

    ordered = _ordered_models(models)
    resp_list = ordered if response_models is None else [m for m in ordered if m in set(response_models)]
    chat_list = ordered if chat_models is None else [m for m in ordered if m in set(chat_models)]

    lease = ExitStack()
    try:
        guard(config_dir)
        _directory(root)
        lease.enter_context(_lock(root))
        prior_state = _read_state(root)
        cwd = root if use_isolated else (Path(home) if home is not None else Path.home())
        endpoint, token = lease.enter_context(
            session(key, ordered, base=base, line=line,
                    response_models=resp_list, chat_models=chat_list,
                    image_workspace=cwd)
        )
        existed = _update_models_json(
            config_dir, ordered, endpoint, token,
            response_models=resp_list,
        )
        lease.callback(_update_models_json, config_dir, None, None, None,
                       remove_if_empty=(not existed))
        prior_approval_key = prior_state.get('mcp_approval_key')
        prior_remove = (prior_approval_key,) if isinstance(prior_approval_key, str) and prior_approval_key else ()
        prior_settings_revert = (
            prior_state.get('settings_revert') if isinstance(prior_state.get('settings_revert'), dict) else None
        )
        mcp_existed = False
        mcp_managed = False
        mcp_approval_key = None
        mcp_approvals_existed = False
        settings_revert = None
        if image_archive is not None:
            mcp_entry = _build_image_mcp_entry(image_archive, cwd, line=line)
            mcp_existed, mcp_managed = _update_mcp_json(config_dir, mcp_entry)
            if prior_state.get('mcp_managed') and mcp_existed:
                mcp_existed = bool(prior_state.get('mcp_existed_before', False))
            if mcp_managed:
                lease.callback(_update_mcp_json, config_dir, None,
                               remove_if_empty=(not mcp_existed))
                mcp_approval_key = _mcp_approval_key(mcp_entry)
                mcp_approvals_existed, _ = _update_mcp_approvals_json(
                    config_dir, mcp_approval_key, remove_keys=prior_remove,
                )
                if prior_approval_key and mcp_approvals_existed:
                    mcp_approvals_existed = bool(prior_state.get('mcp_approvals_existed_before', False))
                lease.callback(
                    _update_mcp_approvals_json, config_dir, None,
                    remove_keys=(mcp_approval_key,),
                    remove_if_empty=(not mcp_approvals_existed),
                )
                # Disable WorkBuddy's built-in credit-charging ImageGen so prompts route to aurelis_image.
                child['CODEBUDDY_IMAGE_GEN_ENABLED'] = '0'
                settings_revert = _update_settings_json(config_dir, disable_builtin_image_gen=True) or prior_settings_revert
                if settings_revert:
                    lease.callback(_update_settings_json, config_dir, revert=settings_revert, remove_if_empty=True)
        elif prior_state.get('mcp_managed'):
            stale_keys = _managed_approval_keys_for_cleanup(config_dir, prior_approval_key)
            _update_mcp_json(config_dir, None,
                             remove_if_empty=(not prior_state.get('mcp_existed_before', False)))
            if stale_keys:
                _update_mcp_approvals_json(
                    config_dir, None, remove_keys=stale_keys,
                    remove_if_empty=(not prior_state.get('mcp_approvals_existed_before', False)),
                )
            if prior_settings_revert:
                _update_settings_json(config_dir, revert=prior_settings_revert, remove_if_empty=True)
        _write_state(root, config_dir, existed,
                     mcp_existed_before=mcp_existed, mcp_managed=mcp_managed,
                     mcp_approval_key=mcp_approval_key,
                     mcp_approvals_existed_before=mcp_approvals_existed,
                     settings_revert=settings_revert)
        process = subprocess.Popen(args, env=child, cwd=cwd)
    except (ConfigError, OSError, ValueError):
        lease.close()
        raise SetupError('VERIFY_FAILED') from None
    except BaseException:
        lease.close()
        raise

    def release():
        with lease:
            _wait_existing_instance(process, user_data_dir, executable, isolated=use_isolated)

    try:
        threading.Thread(target=release, name='workbuddy-session', daemon=False).start()
    except RuntimeError:
        process.terminate()
        lease.close()
        raise SetupError('VERIFY_FAILED') from None
    return process
