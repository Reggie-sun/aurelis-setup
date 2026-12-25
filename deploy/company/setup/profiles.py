"""Plan changes to installed Harness profiles. The caller owns writes and cleanup."""
import base64
import json
import os
from pathlib import Path
import re
import shutil
import stat

import client_config


class ProfileConflict(ValueError):
    pass


def _override(home, name, default):
    value = os.environ.get(name)
    if not value:
        return home / default
    path = Path(os.path.abspath(value))
    if not Path(value).is_absolute() or not path.is_relative_to(home):
        raise ProfileConflict()
    return path


def _locations(home):
    for name, env, default, files in (
        ('Pi', 'PI_CODING_AGENT_DIR', '.pi/agent', ('models.json', 'settings.json')),
        ('OpenCode', 'XDG_CONFIG_HOME', '.config', ('opencode/opencode.json', 'opencode/opencode.jsonc')),
        ('DeepSeek Harness', 'DSH_HOME', '.dsh', ('cordis.patch.yml',)),
    ):
        try:
            directory = _override(home, env, default)
            if name == 'OpenCode':
                if os.environ.get('OPENCODE_CONFIG') or os.environ.get('OPENCODE_CONFIG_CONTENT'):
                    raise ProfileConflict()
                if os.environ.get('OPENCODE_CONFIG_DIR'):
                    directory = _override(home, 'OPENCODE_CONFIG_DIR', '.config/opencode')
                    files = ('opencode.json', 'opencode.jsonc')
            yield name, tuple(directory / file for file in files)
        except ProfileConflict:
            yield name, ()


def targets(home: Path, line: str) -> set[Path]:
    return {file for _, files in _locations(home.absolute()) for file in files}


def _read(path, home, expected):
    # Reject redirected or special paths before any config is read. The writer
    # must validate these paths again immediately before replacing a file.
    for target in (path, *path.parents):
        if not target.is_relative_to(home):
            break
        try:
            entry = target.lstat()
        except FileNotFoundError:
            continue
        if getattr(entry, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ProfileConflict()
        valid = stat.S_ISREG if target == path else stat.S_ISDIR
        if not valid(entry.st_mode):
            raise ProfileConflict()
    try:
        with path.open('rb') as file:
            raw = file.read(1024 * 1024 + 1)
    except FileNotFoundError:
        return expected()
    if len(raw) > 1024 * 1024:
        raise ProfileConflict()
    return client_config.load(path, raw)


def _bytes(data):
    return (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')


def _dict(parent, key):
    value = parent.setdefault(key, {})
    if not isinstance(value, dict):
        raise ProfileConflict()
    return value


def _pi_api_key(variable):
    """Return a non-plaintext Pi/omp models.json apiKey reference.

    On POSIX, both official pi-coding-agent and Oh-My-Pi (omp) resolve
    `!printenv <VAR>`, whereas omp treats `$VAR` literally and causes 401s.
    """
    return f'!printenv {variable}' if os.name == 'posix' else '$' + variable


def _pi_api_key_aliases(variable):
    return ('$' + variable, f'!printenv {variable}')


def _owned_provider(providers, provider, fields, bindings, equivalents=None):
    # A matching endpoint and variable identify a previously installed entry.
    # Preserve a user-owned entry that happens to use the same provider name.
    old = providers.get(provider)
    equivalents = equivalents or {}
    if provider in providers:
        if not isinstance(old, dict):
            raise ProfileConflict()
        for key in bindings:
            accepted = equivalents.get(key, (fields[key],))
            if old.get(key) not in accepted:
                raise ProfileConflict()
        providers[provider] = old | fields
    else:
        providers[provider] = fields


def _pi(home, files, provider, base, ids, variable, *, api='openai-responses', effort_models=()):
    models, settings = (_read(path, home, dict) for path in files)
    providers = _dict(models, 'providers')
    entries = [{'id': model, 'name': model} for model in ids]
    if api == 'openai-responses':
        # Pi omits effort unless reasoning is advertised. It also clamps
        # xhigh and max to high unless their wire values are explicit.
        for entry in entries:
            if entry['id'] in effort_models:
                entry.update(reasoning=True, thinkingLevelMap={
                    'off': None, 'minimal': None, 'low': 'low', 'medium': 'medium',
                    'high': 'high', 'xhigh': 'xhigh', 'max': 'max',
                })
    if provider == 'aurelis-personal' and api == 'openai-completions':
        # Pi otherwise asks for 16,384 output tokens up front even for a short message.
        old = providers.get(provider, {})
        previous = old.get('models', []) if isinstance(old, dict) else []
        if not isinstance(previous, list):
            raise ProfileConflict()
        saved = {m['id']: m for m in previous if isinstance(m, dict) and isinstance(m.get('id'), str)}
        for entry in entries:
            # Keep the personal model's display name and limits only while it remains authorized.
            original = saved.get(entry['id'], {})
            if isinstance(original.get('name'), str) and original['name'].strip():
                entry['name'] = original['name']
            for field, default in (('contextWindow', 32768), ('maxTokens', 1024)):
                value = original.get(field)
                if type(value) is int and value > 0:
                    entry[field] = value
                elif entry['id'] == '@cf/openai/gpt-oss-120b':
                    entry[field] = default
        if not settings and not providers:
            settings['retry'] = {'enabled': False}
    _owned_provider(providers, provider, {
        'baseUrl': base,
        'api': api,
        'apiKey': _pi_api_key(variable),
        'models': entries,
    }, ('baseUrl', 'apiKey'), equivalents={'apiKey': _pi_api_key_aliases(variable)})
    current = settings.get('defaultModel') if settings.get('defaultProvider') == provider else None
    settings.update(defaultProvider=provider, defaultModel=current if current in ids else ids[0])
    return {files[0]: _bytes(models), files[1]: _bytes(settings)}


def _opencode(home, files, provider, base, ids, variable):
    # Simultaneous .json and .jsonc files have client-dependent precedence.
    seen = [path for path in files if path.exists() or path.is_symlink()]
    if len(seen) > 1:
        raise ProfileConflict()
    path = next(iter(seen), files[0])
    data = _read(path, home, dict)
    for key in ('enabled_providers', 'disabled_providers'):
        if key not in data:
            continue
        values = data[key]
        if (not isinstance(values, list)
                or (provider in values) == (key == 'disabled_providers')):
            raise ProfileConflict()
    if 'provider' in data:
        if 'providers' in data:
            raise ProfileConflict()
        profiles = _dict(data, 'provider')
        settings_key = 'options'
        fields = {'npm': '@ai-sdk/openai-compatible'}
    else:
        profiles = _dict(data, 'providers')
        settings_key = 'settings'
        fields = {'package': '@opencode/ai/providers/openai-compatible/responses', 'env': [variable]}
    settings = {'baseURL': base, 'apiKey': '{env:' + variable + '}'}
    fields.update(name='AURELIS', models={model: {'name': model} for model in ids})
    if provider in profiles:
        current = profiles[provider]
        old_settings = current.get(settings_key) if isinstance(current, dict) else None
        if not isinstance(old_settings, dict) or any(old_settings.get(k) != v for k, v in settings.items()):
            raise ProfileConflict()
        settings = old_settings | settings
    fields[settings_key] = settings
    _owned_provider(profiles, provider, fields, ())
    ids_with_provider = [provider + '/' + model for model in ids]
    if data.get('model') not in ids_with_provider:
        data['model'] = ids_with_provider[0]
    return {path: _bytes(data)}


def _dsh(home, files, provider, base, ids, variable):
    path, = files
    rows = _read(path, home, list)
    if any(not isinstance(row, dict) for row in rows):
        raise ProfileConflict()

    def config_for(plugin):
        matches = [row for row in rows if row.get('id') == plugin
                   or row.get('name') == '@deepseek-ai/dsh-' + plugin]
        if len(matches) > 1 or (matches and matches[0].get('disabled')):
            raise ProfileConflict()
        if matches:
            return _dict(matches[0], 'config')
        row = {'id': plugin, 'config': {}}
        rows.append(row)
        return row['config']

    default = config_for('agent-default-model')
    current = default.get('model') if default.get('provider') == provider else None
    default.update(provider=provider, model=current if current in ids else ids[0])
    routes = _dict(config_for('llm-pi-ai'), 'providers')
    _owned_provider(routes, provider, {
        'apiKeyEnv': variable,
        'api': 'openai-completions',
        'baseURL': base,
        'models': [{'id': model, 'name': model, 'contextWindow': 65536} for model in ids],
    }, ('apiKeyEnv', 'baseURL'))
    return {path: _bytes(rows)}


def _command(name):
    if os.name == 'nt':
        from windows_apps import command_path
        return command_path(name) is not None
    return any(shutil.which(name + suffix) for suffix in ('.cmd', '.exe', ''))


def _desktop(home, product, names):
    if os.name == 'nt' and product == 'OpenCode':
        from windows_apps import is_installed
        return is_installed('opencode-desktop', home)
    local = os.environ.get('LOCALAPPDATA') or home / 'AppData/Local'
    for root in filter(None, [local, os.environ.get('ProgramFiles'), os.environ.get('ProgramFiles(x86)')]):
        for folder in (product, 'Programs/' + product, product + ' Desktop', 'Programs/' + product + ' Desktop'):
            if any((Path(root) / folder / name).is_file() for name in names):
                return True
    roots = [Path(os.environ.get('APPDATA') or home / 'AppData/Roaming')]
    if os.environ.get('PROGRAMDATA'):
        roots.append(Path(os.environ['PROGRAMDATA']))
    for root in roots:
        start = root / 'Microsoft/Windows/Start Menu/Programs'
        for folder in (product, product + ' Desktop'):
            if (start / (folder + '.lnk')).is_file() or (start / product / (folder + '.lnk')).is_file():
                return True
    return False


def plan(home: Path, base: str, ids: list[str], variable: str, line: str,
         *, selected_clients: set[str] | None = None) -> list[tuple[str, dict[Path, bytes]]]:
    from engine import UNIFIED_BASE, UNIFIED_KEY_ENV, UNIFIED_LINE, UNIFIED_PROVIDER
    from linux_profiles import PERSONAL_MODEL
    home = home.absolute()
    is_unified = base == UNIFIED_BASE and line == UNIFIED_LINE
    if is_unified:
        if (variable != UNIFIED_KEY_ENV or not ids
                or any(not PERSONAL_MODEL.fullmatch(model) for model in ids)):
            raise ValueError('Invalid profile inputs')
        provider = UNIFIED_PROVIDER
    else:
        if (not re.fullmatch(r'https://aurelisapi[.]com/connect/[a-z][a-z0-9-]{0,27}/v1', base)
                or not re.fullmatch(r'[a-z][a-z0-9-]{0,27}', line)
                or variable != 'AURELIS_LINE_' + line.upper().replace('-', '_') + '_DEVICE_KEY'
                or not ids or any(not PERSONAL_MODEL.fullmatch(model) for model in ids)):
            raise ValueError('Invalid profile inputs')
        provider = 'aurelis-' + line + '-device'
    opencode_cli = _command('opencode')
    opencode_desktop = _desktop(home, 'OpenCode', ('OpenCode.exe', 'OpenCode Desktop.exe'))
    opencode_name = ('OpenCode CLI / Desktop' if opencode_cli and opencode_desktop else
                     'OpenCode CLI' if opencode_cli else 'OpenCode Desktop')
    adapters = {
        'Pi': ('pi', 'Pi', _command('pi'), _pi),
        'OpenCode': ('opencode', opencode_name, opencode_cli or opencode_desktop, _opencode),
        'DeepSeek Harness': ('dsh', 'DeepSeek Harness', _command('dsh'), _dsh),
    }
    result = []
    for adapter, files in _locations(home):
        group_id, name, installed, configure = adapters[adapter]
        if not installed:
            continue
        if selected_clients is not None and group_id not in selected_clients:
            continue
        changes = {}
        if files:
            try:
                changes = configure(home, files, provider, base, ids, variable)
            except (OSError, ValueError, RecursionError):
                pass
        result.append((name, changes))
    if selected_clients is None:
        for product in ('NewMax', 'Antigravity'):
            if _desktop(home, product, (product + '.exe',)):
                label = product + ' Desktop' if product == 'Antigravity' else product
                result.append((label, {}))
    return result


_ISOLATED_LABELS = {'pi': 'Pi CLI', 'opencode': 'OpenCode CLI', 'dsh': 'DeepSeek Harness'}
_PERSONAL_LABELS = _ISOLATED_LABELS


def _isolated_entry(desktop, client, line='personal', *, unified=False):
    prefix = 'AURELIS' if unified else ('AURELIS 个人额度' if line == 'personal' else f'AURELIS {line}')
    return desktop / f'{prefix} - {_ISOLATED_LABELS[client]}.cmd'


def _personal_entry(desktop, client, *, unified=False):
    return _isolated_entry(desktop, client, 'personal', unified=unified)


def isolated_targets(root, desktop, line='personal', *, unified=False):
    from linux_profiles import _files
    settings = _files(root)
    return {path for client in _ISOLATED_LABELS
            for path in (*settings[client], _isolated_entry(desktop, client, line, unified=unified))}


def personal_targets(root, desktop):
    return isolated_targets(root, desktop, 'personal', unified=False)


def unified_targets(root, desktop):
    return isolated_targets(root, desktop, 'unified', unified=True)


def _dsh_windows_launch(invocation):
    from genai import _powershell_text as quote
    from linux_profiles import DSH_TUI_ARGS, DSH_TUI_MANIFEST, DSH_WEB_ARGS

    manifest = quote(DSH_TUI_MANIFEST.replace('/', '\\'))
    tui = ', '.join(map(quote, DSH_TUI_ARGS))
    web = ', '.join(map(quote, DSH_WEB_ARGS))
    return [
        f'if (Test-Path -LiteralPath (Join-Path $env:DSH_HOME {manifest}) -PathType Leaf) {{',
        f' $dshArgs = @({tui})',
        '} else {',
        f' $dshArgs = @({web})',
        '}',
        invocation + ' @dshArgs',
    ]


def _personal_launcher(home, root, client, command, settings, *, key_env=None, unified=False, line='personal'):
    from genai import _powershell_text as quote, _update_command
    from engine import UNIFIED_KEY_ENV
    from linux_profiles import PERSONAL_KEY
    env_var = key_env or (UNIFIED_KEY_ENV if unified else PERSONAL_KEY)
    personal = (not unified) and (line == 'personal')
    profile = root / client
    args = []
    environment = {}
    env_exprs = []
    if client == 'pi':
        environment['PI_CODING_AGENT_DIR'] = profile
    elif client == 'dsh':
        environment['DSH_HOME'] = profile
    elif client == 'opencode':
        config, = settings
        data = json.loads(settings[config])
        # Assign $p once so long Windows USERPROFILE paths stay far below the 7000-byte encoded command cap.
        env_exprs.append(f'$p = {quote(str(profile))}')
        env_exprs.extend([
            '$env:HOME = $p',
            '$env:USERPROFILE = $p',
            "$env:APPDATA = Join-Path $p 'roaming'",
            "$env:LOCALAPPDATA = Join-Path $p 'local'",
            "$env:XDG_CONFIG_HOME = Join-Path $p 'config'",
            "$env:XDG_DATA_HOME = Join-Path $p 'data'",
            "$env:XDG_CACHE_HOME = Join-Path $p 'cache'",
            "$env:XDG_STATE_HOME = Join-Path $p 'state'",
        ])
        if config.is_relative_to(profile):
            env_exprs.append(f'$env:OPENCODE_CONFIG = Join-Path $p {quote(str(config.relative_to(profile)))}')
        else:
            environment['OPENCODE_CONFIG'] = config
        environment.update(
            OPENCODE_CONFIG_DIR='', OPENCODE_CONFIG_CONTENT='',
            OPENCODE_DISABLE_PROJECT_CONFIG='1', OPENCODE_CONFIG_PROJECT_DISABLE='1',
        )
        args = ['--pure' if 'provider' in data else '--standalone']

    missing_msg = (
        'AURELIS authorization is missing. Run setup again.' if unified else
        'AURELIS personal authorization is missing. Run setup again.' if personal else
        'AURELIS device authorization is missing or invalid. Run setup again.'
    )
    invocation = '& ' + ' '.join(quote(value) for value in (str(command), *args))
    launch = _dsh_windows_launch(invocation) if client == 'dsh' else [invocation]
    script = [
        "$ErrorActionPreference = 'Stop'",
        *_update_command('unified' if unified else line),
        f"$key = [Environment]::GetEnvironmentVariable({quote(env_var)}, 'User')",
        "if ($key -cnotmatch '^[A-Za-z0-9._-]{16,256}$') {"
        f" Write-Host {quote(missing_msg)}; exit 2 }}",
        f"if (!(Test-Path -LiteralPath {quote(str(command))} -PathType Leaf)) {{"
        " Write-Host 'Client location changed. Run setup again.'; exit 2 }",
        "$registryPath = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + "
        "[Environment]::GetEnvironmentVariable('Path', 'User')",
        "$env:Path = [Environment]::ExpandEnvironmentVariables($registryPath) + ';' + $env:Path",
        f'Set-Location -LiteralPath {quote(str(home))}',
        f'$env:{env_var} = $key',
        '$key = $null',
        *env_exprs,
        *(f'$env:{name} = {quote(str(value))}' for name, value in environment.items()),
        *launch,
        'exit $LASTEXITCODE',
    ]
    # The encoded command protects spaces and non-ASCII paths from cmd parsing.
    # It contains registry variable names, never their values.
    encoded = base64.b64encode('\r\n'.join(script).encode('utf-16-le')).decode('ascii')
    if len(encoded) > 7000:
        raise ProfileConflict()
    return (
        '@echo off\r\n'
        'setlocal DisableDelayedExpansion\r\n'
        '"%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" '
        f'-NoLogo -NoProfile -EncodedCommand {encoded}\r\n'
        'if errorlevel 1 pause\r\n'
    ).encode('ascii')


def isolated_plan(home, root, desktop, base, ids, key_env, line='personal',
                  *, selected_clients: set[str] | None = None):
    from linux_profiles import PERSONAL_BASE, PERSONAL_KEY, plan as isolated_linux_plan
    from windows_apps import command_path
    if line == 'personal':
        if base != PERSONAL_BASE or key_env != PERSONAL_KEY:
            raise ValueError('Invalid personal endpoint')
    else:
        if (not re.fullmatch(r'https://aurelisapi[.]com/connect/[a-z][a-z0-9-]{0,27}/v1', base)
                or not re.fullmatch(r'[a-z][a-z0-9-]{0,27}', line)
                or key_env != 'AURELIS_LINE_' + line.upper().replace('-', '_') + '_DEVICE_KEY'):
            raise ValueError('Invalid enterprise isolated endpoint')
    result = []
    for client, label in _ISOLATED_LABELS.items():
        if selected_clients is not None and client not in selected_clients:
            continue
        command = command_path(client, home)
        if command is None:
            continue
        changes = {}
        try:
            if command.is_absolute():
                changes = isolated_linux_plan(root, base, ids, key_env, line,
                                              {client: str(command)}, []).get(client, {})
                if changes:
                    changes[_isolated_entry(desktop, client, line)] = _personal_launcher(
                        home, root, client, command, changes, key_env=key_env, unified=False, line=line)
        except (OSError, ValueError, RecursionError):
            changes = {}
        result.append((label, changes))
    return result


def personal_plan(home, root, desktop, base, ids, *, selected_clients: set[str] | None = None):
    from linux_profiles import PERSONAL_KEY
    return isolated_plan(home, root, desktop, base, ids, PERSONAL_KEY, 'personal',
                         selected_clients=selected_clients)


def _unified_profile_selected(selected_clients: set[str] | None, client: str) -> bool:
    if selected_clients is None:
        return True
    aliases = {
        'pi': ('pi', 'pi-cli', 'pi-desktop'),
        'opencode': ('opencode', 'opencode-cli'),
        'dsh': ('dsh',),
    }.get(client, (client,))
    return any(a in selected_clients for a in aliases)


def unified_plan(home, root, desktop, context, *, selected_clients: set[str] | None = None):
    """Plan isolated CLI profiles and launchers from a shared UnifiedAccessContext."""
    from engine import UNIFIED_BASE, UnifiedAccessContext
    from linux_profiles import plan as isolated_linux_plan
    from windows_apps import command_path
    if not isinstance(context, UnifiedAccessContext) or context.base_url != UNIFIED_BASE:
        raise ValueError('Invalid unified access context')
    protocols = context.protocol_lists()
    result = []
    for client, label in _PERSONAL_LABELS.items():
        if not _unified_profile_selected(selected_clients, client):
            continue
        command = command_path(client, home)
        if command is None:
            continue
        if client == 'pi':
            ids = protocols['responses'] or protocols['chat']
        elif client == 'opencode':
            ids = protocols['chat'] or protocols['responses']
        else:
            ids = protocols['chat']
        if not ids:
            continue
        changes = {}
        try:
            if command.is_absolute():
                changes = isolated_linux_plan(
                    root, context.base_url, ids, context.key_env, context.profile_id,
                    {client: str(command)}, protocols['genai'], unified=True, protocols=protocols,
                ).get(client, {})
                if changes:
                    changes[_personal_entry(desktop, client, unified=True)] = _personal_launcher(
                        home, root, client, command, changes, key_env=context.key_env, unified=True)
        except (OSError, ValueError, RecursionError):
            changes = {}
        result.append((label, changes))
    return result
