"""Isolated Windows desktop adapters for OpenCode Desktop v2, Antigravity Desktop, Codex App, and Pi Desktop."""

import json
import os
from pathlib import Path
import re
import subprocess
from subprocess import Popen
import sys
import tempfile
import tomllib

import client_config
from configure import ConfigError, _directory, _lock, _read
from engine import (
    UNIFIED_BASE,
    UNIFIED_KEY_ENV,
    UNIFIED_LINE,
    UNIFIED_PROVIDER,
    SetupError,
    is_valid_key,
)
from fleet import _digest, guard, key_hash, saved_key, write_link
import linux_profiles
from profiles import _bytes
from windows_apps import (
    antigravity_desktop_executable,
    claude_desktop_executable,
    codex_desktop_executable,
    command_path,
    opencode_desktop_executable,
    opencode_desktop_sidecar,
    pi_desktop_executable,
)

OPENCODE_CLIENT = 'opencode-desktop'
AGY_CLIENT = linux_profiles.ANTIGRAVITY_DESKTOP_CLIENT
CODEX_DESKTOP_CLIENT = 'codex-desktop'
PI_DESKTOP_CLIENT = 'pi-desktop'
CLAUDE_DESKTOP_CLIENT = 'claude-desktop'

OPENCODE_LABEL = 'OpenCode Desktop'
OPENCODE_PAUSED = 'OpenCode Desktop 入口已停用'
AGY_LABEL = 'Antigravity Desktop'
AGY_PAUSED = 'Antigravity Desktop 入口已停用'
CODEX_DESKTOP_LABEL = 'Codex App'
CODEX_DESKTOP_PAUSED = 'Codex App 入口已停用'
PI_DESKTOP_LABEL = 'Pi Desktop'
PI_DESKTOP_PAUSED = 'Pi Desktop 入口已停用'
CLAUDE_DESKTOP_LABEL = 'Claude Desktop'
CLAUDE_DESKTOP_PAUSED = 'Claude Desktop 入口已停用'

OPENCODE_SHORTCUT = 'AURELIS - OpenCode Desktop.lnk'
AGY_SHORTCUT = 'AURELIS - Antigravity Desktop.lnk'
CODEX_DESKTOP_SHORTCUT = 'AURELIS - Codex App.lnk'
PI_DESKTOP_SHORTCUT = 'AURELIS - Pi Desktop.lnk'
CLAUDE_DESKTOP_SHORTCUT = 'AURELIS - Claude Desktop.lnk'

CLAUDE_DESKTOP_CONFIG_ID = 'a0e11500-4a72-4c69-b501-000000000001'
CLAUDE_DESKTOP_ENTRY_NAME = 'AURELIS 统一网关 (兼容别名)'
CLAUDE_DESKTOP_BANNER_TEXT = (
    '已接入 AURELIS 统一网关：因官方 Claude Desktop 限制模型标识，'
    '标注「兼容别名」的条目将路由至对应后端模型（非官方 Claude）。'
)
CLAUDE_DESKTOP_NOTICE = (
    'Claude Desktop：因官方客户端仅允许 claude-* 模型标识且不支持独立数据目录，'
    '已通过官方 3p 网关配置库与无冲突兼容别名接入，卸载/清理时可自动还原原配置。'
)

DESKTOP_CLIENTS = (
    OPENCODE_CLIENT, AGY_CLIENT, CODEX_DESKTOP_CLIENT, PI_DESKTOP_CLIENT, CLAUDE_DESKTOP_CLIENT,
)

_PAUSED_MARKER = b'{"enabled": false}\n'
_PAUSED_OPENCODE = b'{}\n'
_DESKTOP_FLAGS = {
    '--opencode-desktop': OPENCODE_CLIENT,
    '--agy-desktop': AGY_CLIENT,
    '--codex-desktop': CODEX_DESKTOP_CLIENT,
    '--pi-desktop': PI_DESKTOP_CLIENT,
    '--claude-desktop': CLAUDE_DESKTOP_CLIENT,
}
_CLAUDE_DESKTOP_ALLOW_TOKENS = ('claude', 'sonnet', 'opus', 'haiku', 'anthropic')
_CLAUDE_DESKTOP_BLOCKED_RE = re.compile(
    r'ark-code|astron|command-r|deepseek|doubao|gemini|gemma|glm|gpt|grok|hermes|hy3|'
    r'kimi|lfm|\bling\b|llama|longcat|mimo|minimax|mistral|mixtral|moonshot|nemotron|'
    r'openai|phi-|qianfan|qwen|tc-code|\bunic\b|yi-|stepfun|step-3|seed-|bytedance|'
    r'hunyuan|granite|amazon\.nova|nova-|devstral|ministral|ernie|codex|arcee|'
    r'trinity|abab|phi\d|\bk2\.|\bm2\.|jamba|arctic|solar|mercury|zamba|kat-coder|'
    r'\bds-|dpsk'
)
_CLAUDE_DESKTOP_GPT_ALIASES = (
    'claude-aurelis-astra',
    'claude-aurelis-sonnet-a62',
    'claude-aurelis-sol',
    'claude-aurelis-sonnet-s61',
    'claude-aurelis-sonnet-t61',
    'claude-aurelis-luna',
)
_CLAUDE_DESKTOP_ADAPTIVE_EFFORT_ALIASES = frozenset({
    *_CLAUDE_DESKTOP_GPT_ALIASES,
    'claude-aurelis-sonnet-d4p',
    'claude-aurelis-sonnet-q4m',
    'claude-aurelis-sonnet-d41f',
    'claude-aurelis-sonnet-m4',
    'claude-aurelis-sonnet-k31p',
    'claude-aurelis-sonnet-s5',
    'claude-aurelis-sonnet-x26p',
    'claude-aurelis-sonnet-b21p',
    'claude-aurelis-sonnet-t4',
})
_HOST_KEY_VARS = (
    'OPENAI_API_KEY', 'OPENAI_BASE_URL',
    'ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL',
    'GEMINI_API_KEY', 'GOOGLE_API_KEY',
)


def opencode_files(profiles):
    return linux_profiles._files(profiles)[OPENCODE_CLIENT]


def opencode_service(profiles):
    return linux_profiles.desktop_service(profiles)


def opencode_port_path(profiles):
    return profiles / OPENCODE_CLIENT / 'service-port.json'


def agy_marker(profiles):
    return profiles / AGY_CLIENT / 'launch-enabled.json'


def codex_desktop_marker(profiles):
    return profiles / CODEX_DESKTOP_CLIENT / 'launch-enabled.json'


def pi_desktop_marker(profiles):
    return profiles / PI_DESKTOP_CLIENT / 'launch-enabled.json'


def claude_desktop_marker(profiles):
    return profiles / CLAUDE_DESKTOP_CLIENT / 'launch-enabled.json'


def claude_desktop_helper(profiles):
    return profiles / CLAUDE_DESKTOP_CLIENT / 'credential-helper.ps1'


def claude_desktop_library_dir(home):
    local = Path(os.environ.get('LOCALAPPDATA') or Path(home) / 'AppData/Local')
    return local / 'Claude-3p' / 'configLibrary'


def claude_desktop_config_path(home):
    return claude_desktop_library_dir(home) / f'{CLAUDE_DESKTOP_CONFIG_ID}.json'


def claude_desktop_meta_path(home):
    return claude_desktop_library_dir(home) / '_meta.json'


def _is_claude_desktop_model_id(model_id):
    if not isinstance(model_id, str) or not model_id:
        return False
    low = model_id.lower()
    if _CLAUDE_DESKTOP_BLOCKED_RE.search(low):
        return False
    return any(tok in low for tok in _CLAUDE_DESKTOP_ALLOW_TOKENS)


def _is_claude_compat_alias(model_id):
    low = model_id.lower()
    return low.startswith('claude-aurelis-') or 'alias' in low


def _claude_desktop_models(context):
    if context is None:
        return [], False
    row_map = {
        row['id']: row for row in context.rows
        if isinstance(row, dict) and isinstance(row.get('id'), str)
    }
    messages_ids = [mid for mid in context.models_for('messages') if _is_claude_desktop_model_id(mid)]
    alias_ids = [mid for mid in messages_ids if _is_claude_compat_alias(mid)]
    kiro_ids = [mid for mid in messages_ids if mid.lower().startswith('kiro-claude-')]
    has_alias = bool(alias_ids)
    if has_alias:
        alias_by_low = {mid.lower(): mid for mid in alias_ids}
        gpt_ordered = [alias_by_low[k] for k in _CLAUDE_DESKTOP_GPT_ALIASES if k in alias_by_low]
        seen = set(gpt_ordered)
        kiro_ordered = [mid for mid in kiro_ids if mid not in seen]
        seen.update(kiro_ordered)
        other_aliases = [mid for mid in alias_ids if mid not in seen]
        chosen = gpt_ordered + kiro_ordered + other_aliases
    else:
        chosen = messages_ids
    entries = []
    for idx, mid in enumerate(chosen):
        low = mid.lower()
        is_entry_alias = _is_claude_compat_alias(mid)
        is_kiro = low.startswith('kiro-claude-')
        entry = {'name': mid}
        row = row_map.get(mid) or {}
        display_name = row.get('display_name')
        if isinstance(display_name, str) and display_name.strip():
            entry['labelOverride'] = display_name.strip()
        elif is_entry_alias:
            entry['labelOverride'] = f'AURELIS · {mid} (兼容别名)'
        if low in _CLAUDE_DESKTOP_ADAPTIVE_EFFORT_ALIASES:
            entry['behavesAs'] = 'claude-sonnet-5'
            entry['anthropicFamilyTier'] = 'sonnet'
            entry['maxEffort'] = 'max'
            if idx == 0:
                entry['isFamilyDefault'] = True
        elif is_entry_alias:
            entry['behavesAs'] = 'claude-sonnet-4-5'
            entry['anthropicFamilyTier'] = 'sonnet'
            if idx == 0:
                entry['isFamilyDefault'] = True
        elif is_kiro:
            entry['anthropicFamilyTier'] = 'sonnet'
            if idx == 0:
                entry['isFamilyDefault'] = True
        entries.append(entry)
    return entries, has_alias


def _claude_desktop_helper_bytes():
    return (
        "$ErrorActionPreference = 'Stop'\r\n"
        f"$token = [Environment]::GetEnvironmentVariable('{UNIFIED_KEY_ENV}', 'User')\r\n"
        f"if ([string]::IsNullOrWhiteSpace($token)) {{ $token = $env:{UNIFIED_KEY_ENV} }}\r\n"
        "if ([string]::IsNullOrWhiteSpace($token)) { exit 1 }\r\n"
        "@{ token = $token } | ConvertTo-Json -Compress\r\n"
    ).encode('utf-8')


def icons(desktop):
    return {
        desktop / OPENCODE_SHORTCUT,
        desktop / AGY_SHORTCUT,
        desktop / CODEX_DESKTOP_SHORTCUT,
        desktop / PI_DESKTOP_SHORTCUT,
        desktop / CLAUDE_DESKTOP_SHORTCUT,
    }


def targets(profiles, desktop, home=None):
    paths = {
        *opencode_files(profiles),
        opencode_service(profiles),
        opencode_port_path(profiles),
        agy_marker(profiles),
        codex_desktop_marker(profiles),
        pi_desktop_marker(profiles),
        claude_desktop_marker(profiles),
        claude_desktop_helper(profiles),
        *icons(desktop),
    }
    if home is not None:
        paths.update({
            claude_desktop_config_path(home),
            claude_desktop_meta_path(home),
        })
    return paths


def _opencode_major(sidecar):
    try:
        path = Path(sidecar)
        if not path.is_absolute():
            return None
        env = client_config.clean_environment(OPENCODE_CLIENT, os.environ)
        env['PATH'] = os.pathsep.join((str(path.parent), str(path.resolve().parent), env.get('PATH', '')))
        kwargs = {'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0)} if os.name == 'nt' else {}
        result = subprocess.run(
            [str(path), '--version'], env=env, check=True, timeout=5,
            capture_output=True, text=True, **kwargs,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    version = re.search(r'(?im)^(?:opencode v)?([12])\.\d+\.\d+[^\n]*$', result.stdout)
    return int(version[1]) if version else None


def desktop_shortcut(state, archive, flag):
    """Return Windows .lnk bytes targeting archive with a desktop launch flag, or None."""
    if flag not in _DESKTOP_FLAGS:
        raise ValueError('Invalid desktop shortcut flag')
    with tempfile.TemporaryDirectory(dir=state) as tmp:
        link = Path(tmp) / 'desktop.lnk'
        try:
            write_link(link, sys.executable, f'-I "{archive}" {flag}', archive.parent)
            return link.read_bytes()
        except OSError:
            return None


def is_retired_opencode(path, raw):
    """Whether an OpenCode Desktop profile was paused by a prior empty-withdrawal."""
    try:
        data = client_config.load(path, raw)
    except ValueError:
        return False
    return isinstance(data, dict) and not data


def is_valid_opencode(path, raw, provider=UNIFIED_PROVIDER, base=UNIFIED_BASE, variable=UNIFIED_KEY_ENV):
    """Whether an OpenCode Desktop profile binds strictly to the given provider and endpoint."""
    try:
        client_config.check(path, raw, provider, base, variable)
    except ValueError:
        return False
    return True


def _installed_opencode_paths(profiles, prior_files):
    return [path for path in opencode_files(profiles) if str(path) in prior_files]


def _read_expected_port(profiles, files):
    port_path = opencode_port_path(profiles)
    if str(port_path) not in files:
        return None
    guard(port_path)
    raw = _read(port_path)
    if not raw or _digest(raw) != files[str(port_path)].get('after_hash'):
        raise SetupError('CONFIG_CONFLICT')
    try:
        port = json.loads(raw).get('port')
    except ValueError:
        raise SetupError('CONFIG_CONFLICT') from None
    if type(port) is not int or not 1024 <= port <= 65535 or port == 49374:
        raise SetupError('CONFIG_CONFLICT')
    return port


def check_opencode_service(profiles, files):
    """Validate bound OpenCode Desktop port and detach ownership once live password appears."""
    service = opencode_service(profiles)
    record = files.get(str(service))
    expected = _read_expected_port(profiles, files)
    if not record and expected is None:
        return
    port, native = linux_profiles.desktop_service_info(profiles)
    if port is None and record and record.get('before') is None:
        return
    if expected is not None and port != expected:
        raise SetupError('CONFIG_CONFLICT')
    if record:
        if (record.get('before') is not None
                or record.get('after_hash') != _digest(linux_profiles.desktop_bootstrap(port))):
            raise SetupError('CONFIG_CONFLICT')
        if native:
            del files[str(service)]


def retire(profiles, prior_files, home=None):
    """Return paused changes for previously managed desktop adapters."""
    plans = []
    if installed := _installed_opencode_paths(profiles, prior_files):
        plans.append((OPENCODE_PAUSED, {path: _PAUSED_OPENCODE for path in installed}))
    for marker, paused in (
        (agy_marker(profiles), AGY_PAUSED),
        (codex_desktop_marker(profiles), CODEX_DESKTOP_PAUSED),
        (pi_desktop_marker(profiles), PI_DESKTOP_PAUSED),
    ):
        if str(marker) in prior_files:
            plans.append((paused, {marker: _PAUSED_MARKER}))
    claude_marker = claude_desktop_marker(profiles)
    if str(claude_marker) in prior_files:
        changes = {claude_marker: _PAUSED_MARKER}
        if home is not None:
            cfg_path = claude_desktop_config_path(home)
            if str(cfg_path) in prior_files:
                changes[cfg_path] = _PAUSED_OPENCODE
        plans.append((CLAUDE_DESKTOP_PAUSED, changes))
    return plans


def _link_free_or_owned(link, before, prior_files):
    return link in before and (before[link] is None or str(link) in prior_files)


def _plan_opencode(home, profiles, state, archive, context, before, prior_files, link, planned_fn):
    oc_files = opencode_files(profiles)
    chat_ids = context.models_for('chat') if context is not None else []
    resp_ids = context.models_for('responses') if context is not None else []
    ids = chat_ids or resp_ids
    use_responses = bool(not chat_ids and resp_ids)
    installed = _installed_opencode_paths(profiles, prior_files)

    exe = opencode_desktop_executable(home)
    sidecar = opencode_desktop_sidecar(home)
    v2_ready = (exe is not None and sidecar is not None
                and _opencode_major(sidecar) == 2 and bool(ids))
    if not v2_ready:
        return [(OPENCODE_PAUSED, {path: _PAUSED_OPENCODE for path in installed})] if installed else []

    service = opencode_service(profiles)
    port_path = opencode_port_path(profiles)
    if (not all(path in before for path in (*oc_files, service, port_path))
            or not _link_free_or_owned(link, before, prior_files)):
        return [(OPENCODE_LABEL, {})]

    if installed and any(before.get(p) is not None and str(p) not in prior_files for p in oc_files):
        return [(OPENCODE_LABEL, {})]

    try:
        port, native = linux_profiles.desktop_service_info(profiles)
    except (ConfigError, OSError, ValueError):
        return [(OPENCODE_LABEL, {})]

    def build():
        return linux_profiles._opencode_profile(
            profiles, oc_files, UNIFIED_PROVIDER, UNIFIED_BASE, ids,
            UNIFIED_KEY_ENV, 2, use_responses=use_responses,
        )

    try:
        if planned_fn is not None:
            changes = planned_fn(oc_files, build, UNIFIED_BASE, ids, before, prior_files)
        else:
            changes = build()
            for path, content in changes.items():
                client_config.check(
                    path, client_config.merge(path, before.get(path), content),
                    UNIFIED_PROVIDER, UNIFIED_BASE, UNIFIED_KEY_ENV, ids, changes,
                )
    except (ConfigError, OSError, ValueError, KeyError, TypeError, AttributeError):
        return [(OPENCODE_LABEL, {})]

    if port is None:
        if (before.get(service) is not None and str(service) not in prior_files) or (
                before.get(port_path) is not None and str(port_path) not in prior_files):
            return [(OPENCODE_LABEL, {})]
        new_port = linux_profiles._desktop_port()
        changes[service] = linux_profiles.desktop_bootstrap(new_port)
        changes[port_path] = _bytes({'port': new_port})
    else:
        existing_port_raw = before.get(port_path)
        if existing_port_raw is not None:
            try:
                recorded_port = json.loads(existing_port_raw).get('port')
            except ValueError:
                recorded_port = None
            if recorded_port != port or str(port_path) not in prior_files:
                return [(OPENCODE_LABEL, {})]
        elif str(service) in prior_files:
            changes[port_path] = _bytes({'port': port})
        elif native or str(port_path) not in prior_files:
            return [(OPENCODE_LABEL, {})]

    if icon := before[link] or desktop_shortcut(state, archive, '--opencode-desktop'):
        changes[link] = icon
    return [(OPENCODE_LABEL, changes)]


def _plan_marker_client(marker, prior_files, before, link, state, archive, flag,
                        label, paused_label, models, available):
    installed = str(marker) in prior_files
    if not available or not models:
        return [(paused_label, {marker: _PAUSED_MARKER})] if installed else []

    if (marker not in before
            or (before[marker] is not None and str(marker) not in prior_files)
            or not _link_free_or_owned(link, before, prior_files)):
        return [(label, {})]

    changes = {
        marker: _bytes({'enabled': True, 'base': UNIFIED_BASE, 'models': list(models)}),
    }
    if icon := before[link] or desktop_shortcut(state, archive, flag):
        changes[link] = icon
    return [(label, changes)]


def _plan_claude_desktop(home, profiles, state, archive, context, before, prior_files, link):
    marker = claude_desktop_marker(profiles)
    helper = claude_desktop_helper(profiles)
    cfg_path = claude_desktop_config_path(home)
    meta_path = claude_desktop_meta_path(home)
    installed = str(marker) in prior_files
    entries, is_alias = _claude_desktop_models(context)
    available = claude_desktop_executable(home) is not None and bool(entries)
    if not available:
        if not installed:
            return []
        changes = {marker: _PAUSED_MARKER}
        if str(cfg_path) in prior_files:
            changes[cfg_path] = _PAUSED_OPENCODE
        return [(CLAUDE_DESKTOP_PAUSED, changes)]

    required = (marker, helper, cfg_path, meta_path)
    if (not all(path in before for path in required)
            or any(before[path] is not None and str(path) not in prior_files
                   for path in (marker, helper, cfg_path))
            or not _link_free_or_owned(link, before, prior_files)):
        return [(CLAUDE_DESKTOP_LABEL, {})]

    existing_meta_raw = before[meta_path]
    if existing_meta_raw is not None:
        try:
            meta_doc = json.loads(existing_meta_raw.decode('utf-8-sig'))
        except (UnicodeDecodeError, ValueError):
            return [(CLAUDE_DESKTOP_LABEL, {})]
        if not isinstance(meta_doc, dict):
            return [(CLAUDE_DESKTOP_LABEL, {})]
        raw_entries = meta_doc.get('entries', [])
        if not isinstance(raw_entries, list) or not all(isinstance(item, dict) for item in raw_entries):
            return [(CLAUDE_DESKTOP_LABEL, {})]
        meta_entries = [dict(item) for item in raw_entries if item.get('id') != CLAUDE_DESKTOP_CONFIG_ID]
    else:
        meta_doc = {}
        meta_entries = []
    meta_entries.append({'id': CLAUDE_DESKTOP_CONFIG_ID, 'name': CLAUDE_DESKTOP_ENTRY_NAME})
    meta_doc['appliedId'] = CLAUDE_DESKTOP_CONFIG_ID
    meta_doc['entries'] = meta_entries

    gateway_base = UNIFIED_BASE[:-3] if UNIFIED_BASE.endswith('/v1') else UNIFIED_BASE
    config_doc = {
        'inferenceProvider': 'gateway',
        'inferenceGatewayBaseUrl': gateway_base,
        'inferenceGatewayAuthScheme': 'bearer',
        'inferenceCredentialKind': 'helper-script',
        'inferenceCredentialHelper': str(helper),
        'modelDiscoveryEnabled': False,
        'deploymentDisplayName': 'AURELIS',
        'deploymentDisplaySubtitle': '统一网关 · Claude 兼容别名接入' if is_alias else '统一网关',
        'inferenceModels': entries,
    }
    if is_alias:
        config_doc['banner'] = {'enabled': True, 'text': CLAUDE_DESKTOP_BANNER_TEXT}

    changes = {
        marker: _bytes({
            'enabled': True,
            'base': UNIFIED_BASE,
            'models': [item['name'] for item in entries],
            'alias': is_alias,
        }),
        helper: _claude_desktop_helper_bytes(),
        cfg_path: _bytes(config_doc),
        meta_path: _bytes(meta_doc),
    }
    if icon := before[link] or desktop_shortcut(state, archive, '--claude-desktop'):
        changes[link] = icon
    return [(CLAUDE_DESKTOP_LABEL, changes)]


def _is_selected(selected_clients, group_id, client_id) -> bool:
    return selected_clients is None or client_id in selected_clients or group_id in selected_clients


def plan(home, profiles, desktop, state, archive, *, context, before, prior_files,
         link_paths=None, planned_fn=None, codex_ready=True, pi_ready=True,
         selected_clients=None):
    """Plan isolated Windows profiles and desktop shortcuts for supported GUI apps."""
    links = link_paths or {
        OPENCODE_CLIENT: desktop / OPENCODE_SHORTCUT,
        AGY_CLIENT: desktop / AGY_SHORTCUT,
        CODEX_DESKTOP_CLIENT: desktop / CODEX_DESKTOP_SHORTCUT,
        PI_DESKTOP_CLIENT: desktop / PI_DESKTOP_SHORTCUT,
        CLAUDE_DESKTOP_CLIENT: desktop / CLAUDE_DESKTOP_SHORTCUT,
    }
    genai_ids = context.models_for('genai') if context is not None else []
    resp_ids = context.models_for('responses') if context is not None else []
    chat_ids = context.models_for('chat') if context is not None else []
    pi_ids = resp_ids or chat_ids

    plans = []
    if _is_selected(selected_clients, 'opencode', OPENCODE_CLIENT):
        plans.extend(_plan_opencode(
            home, profiles, state, archive, context, before, prior_files,
            links[OPENCODE_CLIENT], planned_fn,
        ))
    if _is_selected(selected_clients, 'agy', AGY_CLIENT):
        plans.extend(_plan_marker_client(
            agy_marker(profiles), prior_files, before, links[AGY_CLIENT], state, archive,
            '--agy-desktop', AGY_LABEL, AGY_PAUSED, genai_ids,
            antigravity_desktop_executable(home) is not None,
        ))
    if _is_selected(selected_clients, 'codex', CODEX_DESKTOP_CLIENT):
        plans.extend(_plan_marker_client(
            codex_desktop_marker(profiles), prior_files, before, links[CODEX_DESKTOP_CLIENT],
            state, archive, '--codex-desktop', CODEX_DESKTOP_LABEL, CODEX_DESKTOP_PAUSED,
            resp_ids, bool(codex_ready) and codex_desktop_executable(home) is not None,
        ))
    if _is_selected(selected_clients, 'pi', PI_DESKTOP_CLIENT):
        plans.extend(_plan_marker_client(
            pi_desktop_marker(profiles), prior_files, before, links[PI_DESKTOP_CLIENT],
            state, archive, '--pi-desktop', PI_DESKTOP_LABEL, PI_DESKTOP_PAUSED,
            pi_ids, bool(pi_ready) and pi_desktop_executable(home) is not None and command_path('pi', home) is not None,
        ))
    if CLAUDE_DESKTOP_CLIENT in links and _is_selected(selected_clients, 'claude-desktop', CLAUDE_DESKTOP_CLIENT):
        plans.extend(_plan_claude_desktop(
            home, profiles, state, archive, context, before, prior_files,
            links[CLAUDE_DESKTOP_CLIENT],
        ))
    return plans


def _managed_bytes(path, files):
    guard(path)
    raw = _read(path)
    if not raw or _digest(raw) != files.get(str(path), {}).get('after_hash'):
        raise SetupError('CLIENT_CONFIG_CHANGED')
    return raw


def _read_marker(marker, files):
    if str(marker) not in files:
        raise SetupError('AUTH_REQUIRED')
    raw = _managed_bytes(marker, files)
    try:
        data = json.loads(raw)
    except ValueError:
        raise SetupError('CLIENT_CONFIG_CHANGED') from None
    if not isinstance(data, dict):
        raise SetupError('CLIENT_CONFIG_CHANGED')
    if data.get('enabled') is False:
        raise SetupError('AUTH_DENIED')
    models = data.get('models')
    if (data.get('enabled') is not True or data.get('base') != UNIFIED_BASE
            or not isinstance(models, list) or not models
            or not all(isinstance(model, str) and model for model in models)):
        raise SetupError('CLIENT_CONFIG_CHANGED')
    return models


def _opencode_launch_ids(profiles, files):
    oc_files = opencode_files(profiles)
    candidates = [path for path in oc_files if str(path) in files]
    if len(candidates) != 1:
        raise SetupError('AUTH_REQUIRED')
    chosen = candidates[0]
    for sibling in oc_files:
        if sibling != chosen:
            guard(sibling)
            if os.path.lexists(sibling) or _read(sibling) is not None:
                raise SetupError('CLIENT_CONFIG_CHANGED')

    raw = _managed_bytes(chosen, files)
    if is_retired_opencode(chosen, raw):
        raise SetupError('AUTH_DENIED')
    if not is_valid_opencode(chosen, raw):
        raise SetupError('CLIENT_CONFIG_CHANGED')

    port_path = opencode_port_path(profiles)
    if str(port_path) not in files:
        raise SetupError('CLIENT_CONFIG_CHANGED')
    port_raw = _managed_bytes(port_path, files)
    try:
        expected_port = json.loads(port_raw).get('port')
        port, native = linux_profiles.desktop_service_info(profiles)
    except (ConfigError, OSError, ValueError):
        raise SetupError('CLIENT_CONFIG_CHANGED') from None
    if (type(expected_port) is not int or not 1024 <= expected_port <= 65535
            or expected_port == 49374 or port != expected_port):
        raise SetupError('CLIENT_CONFIG_CHANGED')
    if not native:
        _managed_bytes(opencode_service(profiles), files)

    data = client_config.load(chosen, raw)
    block = data.get('providers') or data.get('provider') or {}
    models = block.get(UNIFIED_PROVIDER, {}).get('models', {})
    ids = list(models) if isinstance(models, (dict, list)) else []
    if not ids:
        raise SetupError('CLIENT_CONFIG_CHANGED')
    return ids, {}


def _agy_launch_ids(profiles, files):
    models = _read_marker(agy_marker(profiles), files)
    return models, {AGY_CLIENT: tuple(models)}


def _validate_codex_desktop(profiles, files):
    marker_models = _read_marker(codex_desktop_marker(profiles), files)
    codex_dir = profiles / 'codex'
    state_file = codex_dir / 'launch-enabled'
    if str(state_file) not in files:
        raise SetupError('AUTH_REQUIRED')
    if _managed_bytes(state_file, files) != b'1\n':
        raise SetupError('AUTH_DENIED')
    try:
        cfg_raw = _managed_bytes(codex_dir / 'config.toml', files)
        client_config.check(codex_dir / 'config.toml', cfg_raw, UNIFIED_PROVIDER, UNIFIED_BASE, UNIFIED_KEY_ENV)
        cfg = tomllib.loads(cfg_raw.decode('utf-8-sig'))
        catalog = Path(cfg['model_catalog_json'])
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, KeyError, TypeError, ValueError):
        raise SetupError('CLIENT_CONFIG_CHANGED') from None
    if catalog.parent != codex_dir or not re.fullmatch(
            f'{re.escape(UNIFIED_PROVIDER)}-[a-f0-9]{{16}}[.]json', catalog.name):
        raise SetupError('CLIENT_CONFIG_CHANGED')
    cat_raw = _managed_bytes(catalog, files)
    try:
        rows = json.loads(cat_raw).get('models', [])
        slugs = {row['slug'] for row in rows if isinstance(row, dict) and isinstance(row.get('slug'), str)}
    except (ValueError, TypeError):
        raise SetupError('CLIENT_CONFIG_CHANGED') from None
    if not set(marker_models) <= slugs:
        raise SetupError('CLIENT_CONFIG_CHANGED')
    return codex_dir


def _validate_pi_desktop(profiles, files):
    marker_models = _read_marker(pi_desktop_marker(profiles), files)
    pi_dir = profiles / 'pi'
    models_file, settings_file = pi_dir / 'models.json', pi_dir / 'settings.json'
    if str(models_file) not in files or str(settings_file) not in files:
        raise SetupError('AUTH_REQUIRED')
    for path in (models_file, settings_file):
        raw = _managed_bytes(path, files)
        try:
            client_config.check(path, raw, UNIFIED_PROVIDER, UNIFIED_BASE, UNIFIED_KEY_ENV)
        except ValueError:
            raise SetupError('CLIENT_CONFIG_CHANGED') from None
    try:
        models_data = client_config.load(models_file, _read(models_file))
        pi_models = {
            row['id'] for row in models_data['providers'][UNIFIED_PROVIDER]['models']
            if isinstance(row, dict) and isinstance(row.get('id'), str)
        }
    except (KeyError, TypeError, ValueError):
        raise SetupError('CLIENT_CONFIG_CHANGED') from None
    if not set(marker_models) <= pi_models:
        raise SetupError('CLIENT_CONFIG_CHANGED')
    return pi_dir


def _desktop_executable(home, client):
    if client == OPENCODE_CLIENT:
        return opencode_desktop_executable(home), None
    if client == AGY_CLIENT:
        return antigravity_desktop_executable(home), None
    if client == CODEX_DESKTOP_CLIENT:
        return codex_desktop_executable(home), None
    if client == CLAUDE_DESKTOP_CLIENT:
        return claude_desktop_executable(home), None
    exe = pi_desktop_executable(home)
    pi_cli = command_path('pi', home)
    return (exe if exe is not None and pi_cli is not None else None), pi_cli


def open_desktop(home, state, client, *, read_key=saved_key, recover=None, directory=None):
    """Validate installation integrity and spawn a supported Windows desktop client cleanly."""
    if client not in DESKTOP_CLIENTS:
        raise SetupError('UNTRUSTED')
    home = Path(home)
    state = Path(state)
    exe, pi_cli = _desktop_executable(home, client)
    if exe is None:
        raise SetupError('CLIENT_MISSING')
    cwd = None
    if directory is not None:
        cwd = Path(directory)
        if not cwd.is_absolute() or not cwd.is_dir():
            raise SetupError('CLIENT_MISSING')

    manifest_path = state / 'installed.json'
    pending_path = state / 'pending.json'
    profiles = state / 'profiles'
    profile = profiles / client

    try:
        guard(manifest_path)
        if not os.path.lexists(manifest_path):
            raise SetupError('AUTH_REQUIRED')
        with _lock(state.parent):
            guard(manifest_path)
            if recover is not None:
                recover()
            else:
                guard(pending_path)
                if os.path.lexists(pending_path):
                    raise SetupError('CONFIG_CONFLICT')
            try:
                manifest = json.loads(_read(manifest_path) or b'{}')
            except (OSError, ValueError):
                raise SetupError('CLIENT_CONFIG_CHANGED') from None
            key = read_key(UNIFIED_KEY_ENV)
            if (manifest.get('line') != UNIFIED_LINE or not is_valid_key(key or '')
                    or key_hash(key) != manifest.get('verified_unified_hash')):
                raise SetupError('AUTH_REQUIRED')
            if manifest.get('device_denied'):
                raise SetupError('AUTH_DENIED')
            files = manifest.get('files')
            if not isinstance(files, dict):
                raise SetupError('CLIENT_CONFIG_CHANGED')

            clean_target = {'codex-desktop': 'chatgpt', 'pi-desktop': 'pi'}.get(client, client)
            env = {
                k: v for k, v in client_config.clean_environment(clean_target, os.environ).items()
                if not k.upper().startswith('AURELIS_')
            }
            roaming = profile / 'AppData' / 'Roaming'
            local = profile / 'AppData' / 'Local'
            subdirs = [profile, profile / 'Desktop', profile / 'Documents', profile / 'AppData', roaming, local, local / 'Temp']

            if client == CLAUDE_DESKTOP_CLIENT:
                _read_marker(claude_desktop_marker(profiles), files)
                _managed_bytes(claude_desktop_helper(profiles), files)
                cfg_raw = _managed_bytes(claude_desktop_config_path(home), files)
                try:
                    cfg_doc = json.loads(cfg_raw.decode('utf-8-sig'))
                except (UnicodeDecodeError, ValueError):
                    raise SetupError('CLIENT_CONFIG_CHANGED') from None
                gateway_base = UNIFIED_BASE[:-3] if UNIFIED_BASE.endswith('/v1') else UNIFIED_BASE
                if (not isinstance(cfg_doc, dict)
                        or cfg_doc.get('inferenceProvider') != 'gateway'
                        or cfg_doc.get('inferenceGatewayBaseUrl') != gateway_base):
                    raise SetupError('CLIENT_CONFIG_CHANGED')
                host_keys = {var.upper() for var in _HOST_KEY_VARS}
                env = {k: v for k, v in env.items() if k.upper() not in host_keys}
                env[UNIFIED_KEY_ENV] = key
                _directory(profile)
                Popen([str(exe)], cwd=cwd or profile, env=env)
                return

            if client in (OPENCODE_CLIENT, AGY_CLIENT):
                ids, features = (_opencode_launch_ids(profiles, files) if client == OPENCODE_CLIENT
                                 else _agy_launch_ids(profiles, files))
                delta, args = linux_profiles.launch(
                    profiles, client, UNIFIED_BASE, ids, UNIFIED_KEY_ENV, key, features, unified=True,
                )
                if client == AGY_CLIENT:
                    subdirs.append(profile / 'user-data')
                elif client == OPENCODE_CLIENT:
                    host_keys = {var.upper() for var in _HOST_KEY_VARS}
                    env = {k: v for k, v in env.items() if k.upper() not in host_keys}
                env.update(delta)
            elif client == CODEX_DESKTOP_CLIENT:
                codex_dir = _validate_codex_desktop(profiles, files)
                user_data = profile / 'user-data'
                subdirs.extend((user_data, profile / 'config', profile / 'data', profile / 'cache', profile / 'state'))
                host_keys = {var.upper() for var in _HOST_KEY_VARS}
                env = {k: v for k, v in env.items()
                       if k.upper() not in host_keys
                       and not k.upper().startswith(('CODEX_', 'OPENAI_', 'CHATGPT_', 'NODE_OPTIONS'))}
                env.update({
                    UNIFIED_KEY_ENV: key,
                    'HOME': str(profile),
                    'CODEX_HOME': str(codex_dir),
                    'CODEX_ELECTRON_USER_DATA_PATH': str(user_data),
                    'XDG_CONFIG_HOME': str(profile / 'config'),
                    'XDG_DATA_HOME': str(profile / 'data'),
                    'XDG_CACHE_HOME': str(profile / 'cache'),
                    'XDG_STATE_HOME': str(profile / 'state'),
                })
                args = ['--user-data-dir=' + str(user_data)]
            else:
                pi_dir = _validate_pi_desktop(profiles, files)
                user_data = profile / 'user-data'
                subdirs.extend((user_data, profile / 'config', profile / 'data', profile / 'cache', profile / 'state'))
                host_keys = {var.upper() for var in _HOST_KEY_VARS}
                env = {k: v for k, v in env.items()
                       if k.upper() not in host_keys
                       and not k.upper().startswith(('PI_', 'OPENAI_', 'NODE_OPTIONS'))}
                env['PATH'] = os.pathsep.join((str(pi_cli.parent), env.get('PATH', '')))
                env.update({
                    UNIFIED_KEY_ENV: key,
                    'HOME': str(profile),
                    'PI_CODING_AGENT_DIR': str(pi_dir),
                    'PI_DESKTOP_USER_DATA_DIR': str(user_data),
                    'XDG_CONFIG_HOME': str(profile / 'config'),
                    'XDG_DATA_HOME': str(profile / 'data'),
                    'XDG_CACHE_HOME': str(profile / 'cache'),
                    'XDG_STATE_HOME': str(profile / 'state'),
                })
                args = []

            for sub in subdirs:
                _directory(sub)
            env.update(
                USERPROFILE=str(profile),
                APPDATA=str(roaming),
                LOCALAPPDATA=str(local),
            )
            Popen([str(exe), *args], cwd=cwd or profile, env=env)
    except SetupError:
        raise
    except (ConfigError, OSError, KeyError, ValueError, TypeError, AttributeError):
        raise SetupError('CONFIG_CONFLICT') from None
