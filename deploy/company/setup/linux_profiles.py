"""Plan isolated Linux profiles and build child-process launch parameters."""

import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys

import coexist
import linux_continue

from engine import (
    HOST, LINE, MODEL, CATALOG_ID, UNIFIED_BASE, UNIFIED_KEY_ENV, UNIFIED_LINE, UNIFIED_PROVIDER,
    is_valid_key, variable as device_variable,
)
from profiles import _bytes, _dsh, _opencode, _pi, _read

PERSONAL_BASE = UNIFIED_BASE
PERSONAL_KEY = 'AURELIS_PERSONAL_API_KEY'
UNIFIED_KEY = UNIFIED_KEY_ENV
PERSONAL_MODEL = CATALOG_ID
CLIENT_PROTOCOLS = {
    'pi': 'chat', 'pi-desktop': 'chat', 'opencode': 'chat', 'opencode-desktop': 'chat', 'dsh': 'chat',
    linux_continue.CLIENT: 'chat',
    'codex': 'responses', 'chatgpt': 'responses', 'newmax': 'responses', 'workbuddy': 'responses', 'claude-gpt': 'messages', 'claude-desktop': 'messages',
    'gemini': 'genai', 'agy': 'genai', 'agy-desktop': 'genai',
}
ANTIGRAVITY_DESKTOP_CLIENT = 'agy-desktop'
CLAUDE_DESKTOP_CLIENT = 'claude-desktop'
DSH_TUI_MANIFEST = 'profiles/tui/package.json'
DSH_TUI_ARGS = ('--profile', 'tui')
DSH_WEB_ARGS = ('--profile', 'web', '--host', '127.0.0.1', '--port', '0')

_OPENCODE_CACHE_DIRS = (
    ('config', 'ai.opencode.desktop', 'Cache', 'Cache_Data'),
    ('AppData', 'Roaming', 'ai.opencode.desktop', 'Cache', 'Cache_Data'),
    ('roaming', 'ai.opencode.desktop', 'Cache', 'Cache_Data'),
    ('Library', 'Application Support', 'ai.opencode.desktop', 'Cache', 'Cache_Data'),
    ('Library', 'Caches', 'ai.opencode.desktop', 'Cache', 'Cache_Data'),
)


def purge_opencode_http_cache(profile_root: Path) -> int:
    """Remove only regular files directly inside managed OpenCode Electron HTTP Cache_Data dirs.

    Never follows symlinks, junctions, or reparse points and never touches opencode.db,
    opencode.json, service.json, or other user configuration files.
    """
    import aurelis_image
    from configure import ConfigError, _info, _redirected
    from fleet import guard

    root = aurelis_image._canonicalize_macos_system_root(Path(profile_root))
    try:
        if not root.is_absolute() or '..' in root.parts:
            return 0
        guard(root)
        if _info(root, stat.S_ISDIR) is None:
            return 0
    except (ConfigError, OSError):
        return 0

    removed = 0
    for parts in _OPENCODE_CACHE_DIRS:
        current = root
        valid = True
        try:
            for part in parts:
                current = current / part
                if _info(current, stat.S_ISDIR) is None:
                    valid = False
                    break
        except (ConfigError, OSError):
            continue
        if not valid:
            continue
        if os.name == 'posix':
            dir_fd = None
            try:
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                dir_fd = os.open(root.anchor, flags)
                for component in current.parts[1:]:
                    next_fd = os.open(component, flags, dir_fd=dir_fd)
                    os.close(dir_fd)
                    dir_fd = next_fd
                with os.scandir(dir_fd) as entries:
                    for entry in entries:
                        if entry.name in ('.', '..'):
                            continue
                        try:
                            info = os.lstat(entry.name, dir_fd=dir_fd)
                        except OSError:
                            continue
                        if not stat.S_ISREG(info.st_mode) or _redirected(info):
                            continue
                        try:
                            os.unlink(entry.name, dir_fd=dir_fd)
                            removed += 1
                        except OSError:
                            continue
            except OSError:
                continue
            finally:
                if dir_fd is not None:
                    os.close(dir_fd)
        else:
            try:
                with os.scandir(current) as entries:
                    for entry in entries:
                        if entry.name in ('.', '..'):
                            continue
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if not stat.S_ISREG(info.st_mode) or _redirected(info):
                            continue
                        try:
                            os.unlink(entry.path)
                            removed += 1
                        except OSError:
                            continue
            except OSError:
                continue
    return removed


def claude_desktop_files(root: Path) -> tuple[Path, Path, Path]:
    if sys.platform == 'darwin':
        lib = root / CLAUDE_DESKTOP_CLIENT / 'Library' / 'Application Support' / 'Claude-3p' / 'configLibrary'
    else:
        lib = root / CLAUDE_DESKTOP_CLIENT / 'config' / 'Claude-3p' / 'configLibrary'
    return (
        lib / f'{coexist.CLAUDE_DESKTOP_CONFIG_ID}.json',
        lib / '_meta.json',
        root / CLAUDE_DESKTOP_CLIENT / 'credential-helper.sh',
    )


def opencode_desktop_sidecar(executable: str | Path) -> Path | None:
    """Locate OpenCode Desktop's bundled v2 opencode-cli sidecar across macOS and Linux."""
    exe = Path(executable)
    if sys.platform == 'darwin':
        candidates = (
            exe.parent.parent / 'Resources/MacOS/opencode-cli',
            exe.parent.parent / 'Resources/opencode-cli',
            exe.parent / 'opencode-cli',
            exe.parent / 'resources/opencode-cli',
        )
    else:
        candidates = (exe.parent / 'resources/opencode-cli',)
    for candidate in candidates:
        try:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate
        except OSError:
            continue
    return None


def _files(root):
    return {
        'pi': (root / 'pi/models.json', root / 'pi/settings.json'),
        'opencode': (root / 'opencode/config/opencode/opencode.json',
                     root / 'opencode/config/opencode/opencode.jsonc'),
        'opencode-desktop': (root / 'opencode-desktop/config/opencode/opencode.json',
                             root / 'opencode-desktop/config/opencode/opencode.jsonc'),
        'dsh': (root / 'dsh/cordis.patch.yml',),
        'gemini': (root / 'gemini/.gemini/settings.json',),
        'agy': (),
        'newmax': (),
        'workbuddy': (),
        ANTIGRAVITY_DESKTOP_CLIENT: (),
        'claude-gpt': (root / 'claude-gpt/aurelis-settings.json',),
        CLAUDE_DESKTOP_CLIENT: claude_desktop_files(root),
        linux_continue.CLIENT: (root / linux_continue.CLIENT / 'continue/config.yaml',),
    }


def targets(root: Path) -> set[Path]:
    return {path for group in _files(root).values() for path in group} | {desktop_service(root)}


def desktop_service(root):
    # The state/opencode/service.json file is OpenCode's live registry, not configuration.
    return root / 'opencode-desktop/config/opencode/service.json'


def desktop_service_info(root):
    """Only the public port and ownership flag can leave the native settings reader."""
    path = desktop_service(root)
    service = _read(path, root, dict)
    if not service and not path.exists():
        return None, False
    port = service.get('port')
    native = 'password' in service
    if (service.keys() - {'port', 'password'} or type(port) is not int
            or not 1024 <= port <= 65535 or port == 49374
            or native and (not isinstance(service['password'], str) or not service['password'])):
        raise ValueError('Unexpected OpenCode Desktop service settings')
    return port, native


def desktop_bootstrap(port):
    return _bytes({'port': port})


def _desktop_port():
    """Give this profile a stable local service address separate from the personal app."""
    # OpenCode v2 does not accept 0 in its service settings. Let the OS select
    # a free port, keeping the first socket open if it picked the native default.
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        if port != 49374:
            return port
        with socket.socket() as alternative:
            alternative.bind(('127.0.0.1', 0))
            return alternative.getsockname()[1]


def _binding(root, base, ids, variable):
    unified_v1 = base == PERSONAL_BASE
    if (not root.is_absolute() or '..' in root.parts
            or not (unified_v1 or re.fullmatch(rf'https://{re.escape(HOST)}/connect/{LINE.pattern}/v1', base))
            or not ids or not all(CATALOG_ID.fullmatch(model) for model in ids)):
        raise ValueError('Invalid Linux client binding')
    if not (variable in (PERSONAL_KEY, UNIFIED_KEY) if unified_v1 else
            re.fullmatch(r'AURELIS_LINE_[A-Z][A-Z0-9_]{0,27}_DEVICE_KEY', variable)):
        raise ValueError('Invalid Linux client environment variable')


def message_profile(root, base, ids, rows, accepted=(), *, unified=False):
    """Render Claude Code settings. In unified mode, all /v1/models anthropic IDs are admitted."""
    from gpt_messages_continue import claude_code_order_models, claude_code_settings, claude_code_tier_models

    catalog = {'data': rows}
    options = []
    settings = None
    raw_candidates = list(dict.fromkeys(ids)) if unified else list(dict.fromkeys(model for model in ids if model in accepted))
    candidates = claude_code_order_models(raw_candidates) if unified else raw_candidates
    for model in candidates:
        try:
            profile = claude_code_settings(catalog, model, base, accepted, unified=unified)
        except ValueError:
            continue
        settings = settings or profile
        options.extend(profile['modelPicker']['options'])
    if settings is None:
        return None
    available = [entry['model'] for entry in options]
    settings['availableModels'] = available
    settings['modelPicker']['options'] = options
    opus, sonnet, haiku = claude_code_tier_models(available, settings['model'])
    settings['env']['ANTHROPIC_DEFAULT_OPUS_MODEL'] = opus
    settings['env']['ANTHROPIC_DEFAULT_SONNET_MODEL'] = sonnet
    settings['env']['ANTHROPIC_DEFAULT_HAIKU_MODEL'] = haiku
    # These settings take precedence over the profile's own settings.json, so no
    # other file can point the credential at a different host.
    settings['env']['ANTHROPIC_BASE_URL'] = base.removesuffix('/v1')
    path, = _files(root)['claude-gpt']
    return settings['availableModels'], {path: _bytes(settings)}


def claude_desktop_profile(
    root: Path,
    base: str,
    ids,
    rows,
    secret_path: Path,
    *,
    before: dict[Path, bytes | None] | None = None,
    prior_files: dict | None = None,
    global_dir: Path | None = None,
    archive: Path | None = None,
    workspace: Path | None = None,
    line: str | None = None,
    catalog_rows=None,
):
    """Build isolated (and optionally clean-machine global) Linux/macOS Claude Desktop 3P config."""
    entries, is_alias = coexist.claude_desktop_models(ids, rows)
    if not entries:
        return None
    iso_cfg, iso_meta, helper = claude_desktop_files(root)
    mcp_servers, org_instructions = coexist.claude_desktop_mcp_servers(
        archive, workspace, entries, catalog_rows if catalog_rows is not None else rows,
        line=line, os_name='posix',
    )
    config_doc = coexist.build_claude_desktop_config_doc(
        helper, entries, is_alias, base_url=base,
        mcp_servers=mcp_servers, organization_instructions=org_instructions,
    )
    config_bytes = _bytes(config_doc)
    iso_meta_doc = coexist.merge_claude_desktop_meta(before.get(iso_meta) if before else None)
    if iso_meta_doc is None:
        return None
    changes = {
        helper: coexist.linux_claude_desktop_helper_bytes(secret_path),
        iso_cfg: config_bytes,
        iso_meta: _bytes(iso_meta_doc),
    }
    if global_dir is not None and before is not None:
        g_cfg = global_dir / f'{coexist.CLAUDE_DESKTOP_CONFIG_ID}.json'
        g_meta = global_dir / '_meta.json'
        pfiles = prior_files or {}
        if (g_cfg in before and g_meta in before
                and (before[g_cfg] is None or str(g_cfg) in pfiles)):
            g_meta_doc = coexist.merge_claude_desktop_meta(before[g_meta])
            if g_meta_doc is not None:
                changes[g_cfg] = config_bytes
                changes[g_meta] = _bytes(g_meta_doc)
    return [entry['name'] for entry in entries], changes


def _gemini_settings():
    return (json.dumps({
        'security': {'auth': {'selectedType': 'gemini-api-key', 'enforcedType': 'gemini-api-key'}},
        'advanced': {'ignoreLocalEnv': True},
        'general': {'enableAutoUpdate': False},
        'privacy': {'usageStatisticsEnabled': False},
        'telemetry': {'enabled': False},
    }, indent=2) + '\n').encode()


def _opencode_major(command):
    try:
        path = Path(command)
        if not path.is_absolute():
            return None
        env = dict(os.environ)
        env['PATH'] = os.pathsep.join((str(path.parent), str(path.resolve().parent),
                                      env.get('PATH', '')))
        extra = {'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0)} if os.name == 'nt' else {}
        result = subprocess.run([str(path), '--version'], env=env, check=True, timeout=5,
                                capture_output=True, text=True, **extra)
    except (OSError, subprocess.SubprocessError):
        return None
    version = re.search(r'(?im)^(?:opencode v)?([12])\.\d+\.\d+[^\n]*$', result.stdout)
    return int(version[1]) if version else None


def _opencode_profile(root, files, provider, base, ids, variable, major, *, use_responses=False):
    rendered = _opencode(root, files, provider, base, ids, variable)
    path, = rendered
    settings = json.loads(rendered[path])
    # OpenCode renamed providers and changed the package format in v2.
    if major == 1 and 'providers' in settings:
        if set(settings['providers']) != {provider}:
            raise ValueError('OpenCode profile has other providers')
        entry = settings.pop('providers')[provider]
        entry.pop('package')
        entry.pop('env')
        entry.update(npm='@ai-sdk/openai-compatible', options=entry.pop('settings'))
        settings['provider'] = {provider: entry}
    elif major == 2 and 'provider' in settings:
        if set(settings['provider']) != {provider}:
            raise ValueError('OpenCode profile has other providers')
        entry = settings.pop('provider')[provider]
        entry.pop('npm')
        entry.update(package='@opencode/ai/providers/openai-compatible/responses',
                     env=[variable], settings=entry.pop('options'))
        settings['providers'] = {provider: entry}
    if major == 2 and base == PERSONAL_BASE and not use_responses:
        settings['providers'][provider]['package'] = '@opencode/ai/providers/openai-compatible'
    return {path: _bytes(settings)}


def plan(root: Path, base: str, ids: list[str], variable: str, line: str,
         commands: dict[str, str], genai_ids: list[str], features: dict = {}, *,
         unified: bool = False, protocols: dict | None = None) -> dict[str, dict[Path, bytes]]:
    _binding(root, base, ids, variable)
    is_unified = unified or (base == PERSONAL_BASE and line == UNIFIED_LINE)
    personal = base == PERSONAL_BASE and not is_unified
    if is_unified:
        if line != UNIFIED_LINE or variable != UNIFIED_KEY:
            raise ValueError('Invalid Linux client scope')
        provider = UNIFIED_PROVIDER
    elif personal:
        if line != 'personal' or variable != PERSONAL_KEY:
            raise ValueError('Invalid Linux client scope')
        provider = 'aurelis-personal'
    else:
        if not LINE.fullmatch(line) or variable != device_variable(line):
            raise ValueError('Invalid Linux client scope')
        provider = f'aurelis-{line}-device'
    files = _files(root)
    result = {}
    direct_newmax = (not personal and not is_unified and features.get('newmax') is True
                     and protocols and set(ids) <= set(protocols.get('responses', ())))
    if 'newmax' in commands and (is_unified or direct_newmax):
        result['newmax'] = {}
    direct_workbuddy = (not personal and not is_unified and features.get('workbuddy') is True
                        and protocols and set(ids) <= set(protocols.get('responses', ())) | set(protocols.get('chat', ())))
    if 'workbuddy' in commands and (is_unified or direct_workbuddy):
        result['workbuddy'] = {}
    if 'pi' in commands:
        if is_unified:
            use_resp = bool(protocols and protocols.get('responses'))
            pi_api = 'openai-responses' if use_resp else 'openai-completions'
            effort = tuple(m for m in ids if MODEL.fullmatch(m)) if use_resp else ()
        else:
            pi_api = 'openai-completions' if personal else 'openai-responses'
            effort = features.get('pi-effort', ())
        result['pi'] = _pi(root, files['pi'], provider, base, ids, variable,
                           api=pi_api, effort_models=effort)
    if 'dsh' in commands:
        result['dsh'] = _dsh(root, files['dsh'], provider, base, ids, variable)
    oc_use_resp = bool(is_unified and protocols and not protocols.get('chat') and protocols.get('responses'))
    if 'opencode' in commands and (major := _opencode_major(commands['opencode'])):
        result['opencode'] = _opencode_profile(root, files['opencode'], provider, base, ids, variable, major,
                                               use_responses=oc_use_resp)
    if 'opencode-desktop' in commands:
        # Desktop v2 runs a bundled service. A separate CLI may still use the v1 schema.
        sidecar = opencode_desktop_sidecar(commands['opencode-desktop'])
        if sidecar is not None and _opencode_major(sidecar) == 2:
            result['opencode-desktop'] = _opencode_profile(
                root, files['opencode-desktop'], provider, base, ids, variable, 2,
                use_responses=oc_use_resp)
            if desktop_service_info(root)[0] is None:
                result['opencode-desktop'][desktop_service(root)] = desktop_bootstrap(_desktop_port())
    if set(genai_ids).intersection(ids):
        if 'gemini' in commands:
            result['gemini'] = {files['gemini'][0]: _gemini_settings()}
        if 'agy' in commands:
            result['agy'] = {}
        desktop_model = set(features.get(ANTIGRAVITY_DESKTOP_CLIENT, ()))
        if is_unified and not desktop_model and genai_ids:
            desktop_model = {m for m in ids if m in genai_ids}
        if (ANTIGRAVITY_DESKTOP_CLIENT in commands and desktop_model
                and desktop_model <= set(ids).intersection(genai_ids)):
            result[ANTIGRAVITY_DESKTOP_CLIENT] = {}
    return result


def dsh_web(root: Path) -> bool:
    """Use the bundled Web profile unless this managed home has a custom TUI."""
    return not (root / 'dsh' / DSH_TUI_MANIFEST).is_file()


def launch(root: Path, client: str, base: str, ids: list[str], variable: str,
           key: str, features: dict = {}, *, unified: bool = False) -> tuple[dict[str, str], list[str]]:
    _binding(root, base, ids, variable)
    if (client not in _files(root) or (base == PERSONAL_BASE and client not in CLIENT_PROTOCOLS)
            or not is_valid_key(key)):
        raise ValueError('Invalid Linux client launch')

    profile = root / client
    env = {
        variable: key,
        'HOME': str(profile),
        'XDG_CONFIG_HOME': str(profile / 'config'),
        'XDG_DATA_HOME': str(profile / 'data'),
        'XDG_CACHE_HOME': str(profile / 'cache'),
        'XDG_STATE_HOME': str(profile / 'state'),
    }
    args = []
    if client == 'claude-gpt':
        settings, = _files(root)[client]
        env.update(CLAUDE_CONFIG_DIR=str(profile / 'config'), ANTHROPIC_AUTH_TOKEN=key,
                   ANTHROPIC_BASE_URL=base.removesuffix('/v1'), CLAUDE_CODE_DISABLE_FAST_MODE='1',
                   CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK='1',
                   CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT='1')
        if os.name == 'nt':
            # Not yet tested with the native Windows client.
            env.update(ANTHROPIC_MAX_RETRIES='0', CLAUDE_CODE_MAX_RETRIES='0')
        args = ['--setting-sources', 'user', '--settings', str(settings)]
    elif client == CLAUDE_DESKTOP_CLIENT:
        # Keep real HOME on both Linux (X11/Wayland/fonts) and macOS (Keychain).
        # On Linux Electron isolates via XDG_CONFIG_HOME; on macOS Electron ignores
        # $HOME for appData, so isolate explicitly via --user-data-dir=.../Claude-3p.
        env.pop('HOME', None)
        args = (['--user-data-dir=' + str(profile / 'Library' / 'Application Support' / 'Claude-3p')]
                if sys.platform == 'darwin' else [])
    elif client == linux_continue.CLIENT:
        supported = base == UNIFIED_BASE if unified else linux_continue.supports_base(base)
        if not supported or ids != [linux_continue.MODEL]:
            raise ValueError('Unverified Continue GPT route')
        env.pop(variable)
        env.update(CONTINUE_GLOBAL_DIR=str(profile / 'continue'), **{linux_continue.SECRET: key})
    elif client == 'pi':
        env['PI_CODING_AGENT_DIR'] = str(profile)
    elif client in ('opencode', 'opencode-desktop'):
        env.update(OPENCODE_CONFIG='', OPENCODE_CONFIG_DIR='', OPENCODE_CONFIG_CONTENT='',
                   OPENCODE_DISABLE_PROJECT_CONFIG='1', OPENCODE_CONFIG_PROJECT_DISABLE='1')
        if client == 'opencode':
            files = _files(root)[client]
            candidate = next((path for path in files if path.exists()), files[0])
            settings = _read(candidate, root, dict)
            # The interactive CLI calls mkdir on this setting even when empty.
            env['OPENCODE_CONFIG_DIR'] = str(candidate.parent)
            args = ['--pure' if 'provider' in settings else '--standalone']
        elif unified:
            # The Desktop renderer reads resolved provider settings from its local sidecar.
            # Keep those HTTP responses out of the Electron disk cache.
            args = ['--disable-http-cache']
    elif client == 'dsh':
        env['DSH_HOME'] = str(profile)
        args = list(DSH_WEB_ARGS if dsh_web(root) else DSH_TUI_ARGS)
    elif client == 'gemini':
        env.update(GEMINI_CLI_HOME=str(profile), GEMINI_API_KEY=key, GOOGLE_API_KEY='',
                   GOOGLE_GEMINI_BASE_URL=base.removesuffix('/v1'),
                   GEMINI_API_KEY_AUTH_MECHANISM='bearer', GOOGLE_GENAI_API_VERSION='v1beta',
                   GEMINI_CLI_CUSTOM_HEADERS='', GOOGLE_GENAI_USE_VERTEXAI='',
                   GOOGLE_GENAI_USE_ENTERPRISE='')
        args = ['--model', ids[0]]
    elif client in ('agy', ANTIGRAVITY_DESKTOP_CLIENT):
        if client == ANTIGRAVITY_DESKTOP_CLIENT and tuple(ids) != features.get(client):
            raise ValueError('Invalid Antigravity desktop binding')
        env.update(AGY_LLM_GATEWAY_URL=base.removesuffix('/v1'), AGY_LLM_GATEWAY_API_KEY=key,
                   AGY_LLM_GATEWAY_WIRE_PROTOCOL='genai', AGY_LLM_GATEWAY_MODELS=','.join(ids),
                   AGY_LLM_GATEWAY_HEADERS='', AGY_LLM_GATEWAY_CA_CERT='')
        if client == ANTIGRAVITY_DESKTOP_CLIENT:
            env.pop(variable)
            args = ['--user-data-dir=' + str(profile / 'user-data')]
        else:
            args = ['--model', ids[0]]
    return env, args
