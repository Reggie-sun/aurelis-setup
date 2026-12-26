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
import client_scan
import coexist
from configure import ConfigError, _directory, _lock, _read
from engine import (
    UNIFIED_BASE,
    UNIFIED_KEY_ENV,
    UNIFIED_LINE,
    UNIFIED_PROVIDER,
    SetupError,
    is_valid_key,
)
from fleet import _digest, ensure_brand_ico, guard, key_hash, saved_key, write_link
import linux_profiles
import newmax_profile
import aurelis_image
from image_integration import MODEL as IMAGE_MODEL
import workbuddy_profile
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
NEWMAX_CLIENT = 'newmax'
WORKBUDDY_CLIENT = 'workbuddy'

OPENCODE_LABEL = 'OpenCode Desktop'
OPENCODE_PAUSED = 'OpenCode Desktop 入口已停用'
AGY_LABEL = 'Antigravity Desktop'
AGY_PAUSED = 'Antigravity Desktop 入口已停用'
CODEX_DESKTOP_LABEL = 'Codex App'
CODEX_DESKTOP_PAUSED = 'Codex App 入口已停用'
PI_DESKTOP_LABEL = 'Pi Desktop'
PI_DESKTOP_PAUSED = 'Pi Desktop 入口已停用'
NEWMAX_LABEL = 'NewMax'
NEWMAX_PAUSED = 'NewMax 入口已停用'
WORKBUDDY_LABEL = 'WorkBuddy'
WORKBUDDY_PAUSED = 'WorkBuddy 入口已停用'
CLAUDE_DESKTOP_LABEL = 'Claude Desktop'
CLAUDE_DESKTOP_PAUSED = 'Claude Desktop 入口已停用'

OPENCODE_SHORTCUT = 'AURELIS - OpenCode Desktop.lnk'
AGY_SHORTCUT = 'AURELIS - Antigravity Desktop.lnk'
CODEX_DESKTOP_SHORTCUT = 'AURELIS - Codex App.lnk'
PI_DESKTOP_SHORTCUT = 'AURELIS - Pi Desktop.lnk'
NEWMAX_SHORTCUT = 'AURELIS - NewMax.lnk'
WORKBUDDY_SHORTCUT = 'AURELIS - WorkBuddy.lnk'
CLAUDE_DESKTOP_SHORTCUT = 'AURELIS - Claude Desktop.lnk'

CLAUDE_DESKTOP_CONFIG_ID = coexist.CLAUDE_DESKTOP_CONFIG_ID
CLAUDE_DESKTOP_ENTRY_NAME = coexist.CLAUDE_DESKTOP_ENTRY_NAME
CLAUDE_DESKTOP_BANNER_TEXT = coexist.CLAUDE_DESKTOP_BANNER_TEXT
CLAUDE_DESKTOP_NOTICE = (
    'Claude Desktop：已通过兼容别名接入 AURELIS 全部支持模型；'
    '如本机已登录官方 Claude 账号，原订阅保持不变，请从开始菜单的 AURELIS 文件夹打开 Claude Desktop。'
)

DESKTOP_CLIENTS = (
    OPENCODE_CLIENT, AGY_CLIENT, CODEX_DESKTOP_CLIENT, PI_DESKTOP_CLIENT, CLAUDE_DESKTOP_CLIENT, NEWMAX_CLIENT,
    WORKBUDDY_CLIENT,
)

_PAUSED_MARKER = b'{"enabled": false}\n'
_PAUSED_OPENCODE = b'{}\n'
_DESKTOP_FLAGS = {
    '--opencode-desktop': OPENCODE_CLIENT,
    '--agy-desktop': AGY_CLIENT,
    '--codex-desktop': CODEX_DESKTOP_CLIENT,
    '--pi-desktop': PI_DESKTOP_CLIENT,
    '--claude-desktop': CLAUDE_DESKTOP_CLIENT,
    '--newmax': NEWMAX_CLIENT,
    '--workbuddy': WORKBUDDY_CLIENT,
}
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


def newmax_marker(profiles):
    return profiles / NEWMAX_CLIENT / 'launch-enabled.json'


def workbuddy_marker(profiles):
    return profiles / WORKBUDDY_CLIENT / 'launch-enabled.json'


def claude_desktop_marker(profiles):
    return profiles / CLAUDE_DESKTOP_CLIENT / 'launch-enabled.json'


def claude_desktop_helper(profiles):
    return profiles / CLAUDE_DESKTOP_CLIENT / 'credential-helper.ps1'


def claude_desktop_isolated_library_dir(profiles):
    return profiles / CLAUDE_DESKTOP_CLIENT / 'AppData' / 'Local' / 'Claude-3p' / 'configLibrary'


def claude_desktop_isolated_config_path(profiles):
    return claude_desktop_isolated_library_dir(profiles) / f'{CLAUDE_DESKTOP_CONFIG_ID}.json'


def claude_desktop_isolated_meta_path(profiles):
    return claude_desktop_isolated_library_dir(profiles) / '_meta.json'


def claude_desktop_library_dir(home):
    local = Path(os.environ.get('LOCALAPPDATA') or Path(home) / 'AppData/Local')
    return local / 'Claude-3p' / 'configLibrary'


def claude_desktop_config_path(home):
    return claude_desktop_library_dir(home) / f'{CLAUDE_DESKTOP_CONFIG_ID}.json'


def claude_desktop_meta_path(home):
    return claude_desktop_library_dir(home) / '_meta.json'


_is_claude_desktop_model_id = coexist.is_claude_desktop_model_id
_is_claude_compat_alias = coexist.is_claude_compat_alias


def _claude_desktop_models(context):
    if context is None:
        return [], False
    return coexist.claude_desktop_models(context.models_for('messages'), context.rows)


def _claude_desktop_helper_bytes(key_env=UNIFIED_KEY_ENV):
    fallback = (f"if ([string]::IsNullOrWhiteSpace($token)) {{ $token = [Environment]::GetEnvironmentVariable('{key_env}', 'User') }}\r\n"
                if key_env == UNIFIED_KEY_ENV else '')
    return (
        "$ErrorActionPreference = 'Stop'\r\n"
        f"$token = $env:{key_env}\r\n"
        + fallback +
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
        desktop / NEWMAX_SHORTCUT,
        desktop / WORKBUDDY_SHORTCUT,
    }


def targets(profiles, desktop, home=None):
    paths = {
        *opencode_files(profiles),
        opencode_service(profiles),
        opencode_port_path(profiles),
        agy_marker(profiles),
        codex_desktop_marker(profiles),
        pi_desktop_marker(profiles),
        newmax_marker(profiles),
        workbuddy_marker(profiles),
        claude_desktop_marker(profiles),
        claude_desktop_helper(profiles),
        claude_desktop_isolated_config_path(profiles),
        claude_desktop_isolated_meta_path(profiles),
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


def _is_usable_win32_exe(path):
    """Return True when path is a real non-alias executable suitable for .lnk IconLocation."""
    if path is None:
        return False
    p = Path(path)
    if 'windowsapps' in str(p).lower():
        return False
    try:
        return p.is_file() and p.stat().st_size > 4096
    except OSError:
        return False


def _probe_msix_codex_icon(state):
    """Copy a stable .ico from MSIX OpenAI.Codex package into state/icons/ if readable."""
    pf_env = os.environ.get('ProgramFiles') or os.environ.get('PROGRAMFILES') or ''
    if not pf_env:
        return None
    winapps = Path(pf_env) / 'WindowsApps'
    try:
        if not winapps.is_dir():
            return None
        pkgs = sorted(winapps.glob('OpenAI.Codex_*'), reverse=True)
    except OSError:
        return None
    for pkg in pkgs:
        for rel in (
            'app/resources/icon-chatgpt.ico',
            'app/resources/chatgpt-app-dark.ico',
            'app/resources/chatgpt-app-light.ico',
        ):
            src = pkg / rel
            try:
                if not src.is_file():
                    continue
                data = src.read_bytes()
                if data[:4] != b'\x00\x00\x01\x00':
                    continue
                icons_dir = Path(state) / 'icons'
                _directory(icons_dir)
                dst = icons_dir / 'codex-desktop.ico'
                guard(dst)
                cur = _read(dst)
                if cur != data:
                    from configure import _replace
                    _replace(dst, data, _digest(cur) if cur is not None else None, 0o644)
                return dst
            except (ConfigError, OSError):
                continue
    return None


def resolve_desktop_icon(client, archive, state, *, home=None):
    """Resolve a real native exe/.ico or official AURELIS .ico for a Windows desktop shortcut."""
    target_home = Path(home) if home is not None else Path.home()
    try:
        exe, _ = _desktop_executable(target_home, client)
    except Exception:
        exe = None
    if _is_usable_win32_exe(exe):
        return Path(exe)
    if client == CODEX_DESKTOP_CLIENT:
        if msix_ico := _probe_msix_codex_icon(state):
            return msix_ico
    return ensure_brand_ico(archive, state)


def desktop_shortcut(state, archive, flag, *, home=None):
    """Return Windows .lnk bytes targeting archive with a desktop launch flag, or None."""
    if flag not in _DESKTOP_FLAGS:
        raise ValueError('Invalid desktop shortcut flag')
    ico = resolve_desktop_icon(_DESKTOP_FLAGS[flag], archive, state, home=home)
    kwargs = {'icon': ico} if ico is not None else {}
    with tempfile.TemporaryDirectory(dir=state) as tmp:
        link = Path(tmp) / 'desktop.lnk'
        try:
            write_link(link, sys.executable, f'-I "{archive}" {flag}', archive.parent, **kwargs)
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
        linux_profiles.purge_opencode_http_cache(profiles / OPENCODE_CLIENT)
        plans.append((OPENCODE_PAUSED, {path: _PAUSED_OPENCODE for path in installed}))
    for marker, paused in (
        (agy_marker(profiles), AGY_PAUSED),
        (codex_desktop_marker(profiles), CODEX_DESKTOP_PAUSED),
        (pi_desktop_marker(profiles), PI_DESKTOP_PAUSED),
        (newmax_marker(profiles), NEWMAX_PAUSED),
        (workbuddy_marker(profiles), WORKBUDDY_PAUSED),
    ):
        if str(marker) in prior_files:
            plans.append((paused, {marker: _PAUSED_MARKER}))
    claude_marker = claude_desktop_marker(profiles)
    if str(claude_marker) in prior_files:
        changes = {claude_marker: _PAUSED_MARKER}
        iso_cfg = claude_desktop_isolated_config_path(profiles)
        if str(iso_cfg) in prior_files:
            changes[iso_cfg] = _PAUSED_OPENCODE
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

    if before[link] is None or str(link) in prior_files:
        if icon := desktop_shortcut(state, archive, '--opencode-desktop'):
            changes[link] = icon
    elif icon := before[link]:
        changes[link] = icon
    return [(OPENCODE_LABEL, changes)]


def _plan_marker_client(marker, prior_files, before, link, state, archive, flag,
                        label, paused_label, models, available, *, base=UNIFIED_BASE,
                        image_models=(), extra=None):
    installed = str(marker) in prior_files
    if not available or not models:
        return [(paused_label, {marker: _PAUSED_MARKER})] if installed else []

    if (marker not in before
            or (before[marker] is not None and str(marker) not in prior_files)
            or not _link_free_or_owned(link, before, prior_files)):
        return [(label, {})]

    doc = {'enabled': True, 'base': base, 'models': list(models)}
    if image_models:
        doc['image_models'] = list(image_models)
    if extra:
        doc.update(extra)
    changes = {
        marker: _bytes(doc),
    }
    if before[link] is None or str(link) in prior_files:
        if icon := desktop_shortcut(state, archive, flag):
            changes[link] = icon
    elif icon := before[link]:
        changes[link] = icon
    return [(label, changes)]


def _plan_claude_desktop(home, profiles, state, archive, context, before, prior_files, link,
                         *, isolate_only=None, base=UNIFIED_BASE, key_env=UNIFIED_KEY_ENV,
                         device_rows=None, catalog_rows=None, line=None):
    marker = claude_desktop_marker(profiles)
    helper = claude_desktop_helper(profiles)
    iso_cfg = claude_desktop_isolated_config_path(profiles)
    iso_meta = claude_desktop_isolated_meta_path(profiles)
    cfg_path = claude_desktop_config_path(home)
    meta_path = claude_desktop_meta_path(home)
    installed = str(marker) in prior_files
    if device_rows is None:
        entries, is_alias = _claude_desktop_models(context)
        all_rows = context.rows if context is not None else ()
    else:
        entries, is_alias = coexist.claude_desktop_models([row['id'] for row in device_rows], device_rows)
        all_rows = catalog_rows if catalog_rows is not None else device_rows
    available = claude_desktop_executable(home) is not None and bool(entries)
    if not available:
        if not installed:
            return []
        changes = {marker: _PAUSED_MARKER}
        if str(iso_cfg) in prior_files:
            changes[iso_cfg] = _PAUSED_OPENCODE
        if str(cfg_path) in prior_files:
            changes[cfg_path] = _PAUSED_OPENCODE
        return [(CLAUDE_DESKTOP_PAUSED, changes)]

    if isolate_only is None:
        scan_item = client_scan._scan_claude_desktop(Path(home), dict(os.environ), os_name='nt')
        isolate_only = bool(scan_item.get('has_official_login'))

    mcp_servers, org_instructions = coexist.claude_desktop_mcp_servers(
        archive, Path(home), entries, all_rows, line=line, os_name='nt',
    )
    config_doc = coexist.build_claude_desktop_config_doc(
        helper, entries, is_alias, base_url=base,
        mcp_servers=mcp_servers, organization_instructions=org_instructions,
    )
    config_bytes = _bytes(config_doc)

    if isolate_only:
        required = (marker, helper, iso_cfg, iso_meta)
        if (not all(path in before for path in required)
                or any(before[path] is not None and str(path) not in prior_files
                       for path in (marker, helper, iso_cfg))
                or not _link_free_or_owned(link, before, prior_files)):
            return [(CLAUDE_DESKTOP_LABEL, {})]
        iso_meta_doc = coexist.merge_claude_desktop_meta(before[iso_meta])
        if iso_meta_doc is None:
            return [(CLAUDE_DESKTOP_LABEL, {})]
        changes = {
            marker: _bytes({
                'enabled': True,
                'isolated': True,
                'base': base,
                'models': [item['name'] for item in entries],
                'alias': is_alias,
            }),
            helper: _claude_desktop_helper_bytes(key_env),
            iso_cfg: config_bytes,
            iso_meta: _bytes(iso_meta_doc),
        }
        if before[link] is None or str(link) in prior_files:
            if icon := desktop_shortcut(state, archive, '--claude-desktop'):
                changes[link] = icon
        elif icon := before[link]:
            changes[link] = icon
        return [(CLAUDE_DESKTOP_LABEL, changes)]

    required = (marker, helper, cfg_path, meta_path)
    if (not all(path in before for path in required)
            or any(before[path] is not None and str(path) not in prior_files
                   for path in (marker, helper, cfg_path))
            or not _link_free_or_owned(link, before, prior_files)):
        return [(CLAUDE_DESKTOP_LABEL, {})]

    meta_doc = coexist.merge_claude_desktop_meta(before[meta_path])
    if meta_doc is None:
        return [(CLAUDE_DESKTOP_LABEL, {})]

    changes = {
        marker: _bytes({
            'enabled': True,
            'isolated': False,
            'base': base,
            'models': [item['name'] for item in entries],
            'alias': is_alias,
        }),
        helper: _claude_desktop_helper_bytes(key_env),
        cfg_path: config_bytes,
        meta_path: _bytes(meta_doc),
    }
    if iso_cfg in before and iso_meta in before:
        iso_meta_doc = coexist.merge_claude_desktop_meta(before[iso_meta])
        if iso_meta_doc is not None and (before[iso_cfg] is None or str(iso_cfg) in prior_files):
            changes[iso_cfg] = config_bytes
            changes[iso_meta] = _bytes(iso_meta_doc)
    if before[link] is None or str(link) in prior_files:
        if icon := desktop_shortcut(state, archive, '--claude-desktop'):
            changes[link] = icon
    elif icon := before[link]:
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
        NEWMAX_CLIENT: desktop / NEWMAX_SHORTCUT,
        WORKBUDDY_CLIENT: desktop / WORKBUDDY_SHORTCUT,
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
    if NEWMAX_CLIENT in links and _is_selected(selected_clients, NEWMAX_CLIENT, NEWMAX_CLIENT):
        nm_images = newmax_profile.authorized_image_models(context.rows) if context is not None else []
        plans.extend(_plan_marker_client(
            newmax_marker(profiles), prior_files, before, links[NEWMAX_CLIENT], state, archive,
            '--newmax', NEWMAX_LABEL, NEWMAX_PAUSED, resp_ids,
            newmax_profile.find_windows(home) is not None,
            image_models=nm_images,
        ))
    if WORKBUDDY_CLIENT in links and _is_selected(selected_clients, WORKBUDDY_CLIENT, WORKBUDDY_CLIENT):
        wb_ids = list(dict.fromkeys([*resp_ids, *chat_ids]))
        wb_rows = context.rows if context is not None else ()
        plans.extend(_plan_marker_client(
            workbuddy_marker(profiles), prior_files, before, links[WORKBUDDY_CLIENT], state, archive,
            '--workbuddy', WORKBUDDY_LABEL, WORKBUDDY_PAUSED, wb_ids,
            workbuddy_profile.find_windows(home) is not None,
            extra={
                'response_models': list(resp_ids),
                'chat_models': list(chat_ids),
                'image_authorized': bool(aurelis_image._supports(wb_rows, IMAGE_MODEL)),
            },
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


def _read_marker_doc(marker, files, *, base=UNIFIED_BASE):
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
    if (data.get('enabled') is not True or data.get('base') != base
            or not isinstance(models, list) or not models
            or not all(isinstance(model, str) and model for model in models)):
        raise SetupError('CLIENT_CONFIG_CHANGED')
    image_models = data.get('image_models')
    if image_models is not None and (
            not isinstance(image_models, list)
            or not all(isinstance(m, str) and newmax_profile.CATALOG_ID.fullmatch(m) for m in image_models)):
        raise SetupError('CLIENT_CONFIG_CHANGED')
    return data


def _read_marker(marker, files):
    return _read_marker_doc(marker, files)['models']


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


def _validate_codex_desktop(profiles, files, *, base=UNIFIED_BASE, provider=UNIFIED_PROVIDER, variable=UNIFIED_KEY_ENV):
    marker_models = _read_marker_doc(codex_desktop_marker(profiles), files, base=base)['models']
    codex_dir = profiles / 'codex'
    state_file = codex_dir / 'launch-enabled'
    if str(state_file) not in files:
        raise SetupError('AUTH_REQUIRED')
    if _managed_bytes(state_file, files) != b'1\n':
        raise SetupError('AUTH_DENIED')
    try:
        cfg_raw = _managed_bytes(codex_dir / 'config.toml', files)
        client_config.check(codex_dir / 'config.toml', cfg_raw, provider, base, variable)
        cfg = tomllib.loads(cfg_raw.decode('utf-8-sig'))
        catalog = Path(cfg['model_catalog_json'])
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, KeyError, TypeError, ValueError):
        raise SetupError('CLIENT_CONFIG_CHANGED') from None
    if catalog.parent != codex_dir or not re.fullmatch(
            f'{re.escape(provider)}-[a-f0-9]{{16}}[.]json', catalog.name):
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
    if client == NEWMAX_CLIENT:
        return newmax_profile.find_windows(home), None
    if client == WORKBUDDY_CLIENT:
        return workbuddy_profile.find_windows(home), None
    exe = pi_desktop_executable(home)
    pi_cli = command_path('pi', home)
    return (exe if exe is not None and pi_cli is not None else None), pi_cli


def open_desktop(home, state, client, *, read_key=saved_key, recover=None, directory=None,
                 line=UNIFIED_LINE, base=UNIFIED_BASE, key_env=UNIFIED_KEY_ENV,
                 provider=UNIFIED_PROVIDER):
    """Validate installation integrity and spawn a supported Windows desktop client cleanly."""
    if client not in DESKTOP_CLIENTS or (line != UNIFIED_LINE and client not in (CODEX_DESKTOP_CLIENT, CLAUDE_DESKTOP_CLIENT, NEWMAX_CLIENT, WORKBUDDY_CLIENT)):
        raise SetupError('UNTRUSTED')
    if line != UNIFIED_LINE:
        from engine import LINE, variable
        if (not LINE.fullmatch(line) or key_env != variable(line)
                or provider != f'aurelis-{line}-device'
                or not re.fullmatch(r'https://aurelisapi[.]com/connect/[a-z][a-z0-9-]{0,27}/v1', base)
                or (client in (CLAUDE_DESKTOP_CLIENT, NEWMAX_CLIENT, WORKBUDDY_CLIENT) and base != f'https://aurelisapi.com/connect/{line}/v1')):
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
            key = read_key(key_env)
            expected_hash = (manifest.get('verified_unified_hash') if line == UNIFIED_LINE
                             else manifest.get('verified_device_hash') if client in (CLAUDE_DESKTOP_CLIENT, NEWMAX_CLIENT, WORKBUDDY_CLIENT)
                             else manifest.get('verified_device_hash') or manifest.get('key'))
            if (manifest.get('line') != line or not is_valid_key(key or '')
                    or key_hash(key) != expected_hash):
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

            if client == NEWMAX_CLIENT:
                marker_doc = _read_marker_doc(newmax_marker(profiles), files, base=base)
                models = marker_doc['models']
                img_models = marker_doc.get('image_models') or ()
                _directory(profile)
                env = {k: v for k, v in env.items() if k.upper() not in _HOST_KEY_VARS
                       and k.upper() != 'NODE_OPTIONS'}
                extra = {'line': line} if line != UNIFIED_LINE else {}
                if img_models:
                    extra['image_models'] = list(img_models)
                newmax_profile.launch(exe, profile, base, key, models, env, **extra)
                return

            if client == WORKBUDDY_CLIENT:
                doc = _read_marker_doc(workbuddy_marker(profiles), files, base=base)
                _directory(profile)
                env = {k: v for k, v in env.items() if k.upper() not in _HOST_KEY_VARS
                       and k.upper() != 'NODE_OPTIONS'}
                workbuddy_profile.launch(
                    exe, profile, base, key, doc['models'], env,
                    home=home,
                    response_models=doc.get('response_models'),
                    chat_models=doc.get('chat_models'),
                    isolated=(line != UNIFIED_LINE),
                    image_archive=(state / 'setup.pyz' if doc.get('image_authorized') else None),
                    **({'line': line} if line != UNIFIED_LINE else {}),
                )
                return

            if client == CLAUDE_DESKTOP_CLIENT:
                coexist.check_claude_policy('nt')
                marker_data = _read_marker_doc(claude_desktop_marker(profiles), files, base=base)
                helper = claude_desktop_helper(profiles)
                if _managed_bytes(helper, files) != _claude_desktop_helper_bytes(key_env):
                    raise SetupError('CLIENT_CONFIG_CHANGED')
                is_isolated = marker_data.get('isolated') is True
                if line != UNIFIED_LINE and not is_isolated:
                    raise SetupError('CLIENT_CONFIG_CHANGED')
                cfg_target = (
                    claude_desktop_isolated_config_path(profiles)
                    if is_isolated else claude_desktop_config_path(home)
                )
                meta_target = (
                    claude_desktop_isolated_meta_path(profiles)
                    if is_isolated else claude_desktop_meta_path(home)
                )
                try:
                    cfg_doc = json.loads(_managed_bytes(cfg_target, files).decode('utf-8-sig'))
                    meta_doc = json.loads(_managed_bytes(meta_target, files).decode('utf-8-sig'))
                except (UnicodeDecodeError, ValueError):
                    raise SetupError('CLIENT_CONFIG_CHANGED') from None
                if (not isinstance(cfg_doc, dict)
                        or not isinstance(meta_doc, dict)
                        or meta_doc.get('appliedId') != CLAUDE_DESKTOP_CONFIG_ID
                        or not isinstance(meta_doc.get('entries'), list)
                        or sum(isinstance(item, dict) and item.get('id') == CLAUDE_DESKTOP_CONFIG_ID
                               for item in meta_doc['entries']) != 1
                        or cfg_doc.get('inferenceProvider') != 'gateway'
                        or cfg_doc.get('inferenceGatewayBaseUrl') != base.removesuffix('/v1')
                        or cfg_doc.get('inferenceGatewayAuthScheme') != 'bearer'
                        or cfg_doc.get('inferenceCredentialKind') != 'helper-script'
                        or cfg_doc.get('inferenceCredentialHelper') != str(helper)
                        or cfg_doc.get('modelDiscoveryEnabled') is not False
                        or not isinstance(cfg_doc.get('inferenceModels'), list)
                        or [row.get('name') if isinstance(row, dict) else None
                            for row in cfg_doc['inferenceModels']] != marker_data['models']):
                    raise SetupError('CLIENT_CONFIG_CHANGED')
                host_keys = {var.upper() for var in _HOST_KEY_VARS}
                env = {k: v for k, v in env.items() if k.upper() not in host_keys}
                env[key_env] = key
                if is_isolated:
                    for sub in (*subdirs, claude_desktop_isolated_library_dir(profiles)):
                        _directory(sub)
                    env.update(
                        USERPROFILE=str(profile),
                        APPDATA=str(roaming),
                        LOCALAPPDATA=str(local),
                    )
                else:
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
                codex_dir = _validate_codex_desktop(profiles, files, base=base, provider=provider, variable=key_env)
                models = _read_marker_doc(codex_desktop_marker(profiles), files, base=base)['models']
                from codex_desktop_handoff import try_launch
                if try_launch(home, state, base, key_env, key, models,
                              profile=_managed_bytes(codex_dir / 'config.toml', files)):
                    return
                user_data = profile / 'user-data'
                subdirs.extend((user_data, profile / 'config', profile / 'data', profile / 'cache', profile / 'state'))
                host_keys = {var.upper() for var in _HOST_KEY_VARS}
                env = {k: v for k, v in env.items()
                       if k.upper() not in host_keys
                       and not k.upper().startswith(('CODEX_', 'OPENAI_', 'CHATGPT_', 'NODE_OPTIONS'))}
                env.update({
                    key_env: key,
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
            if client == CODEX_DESKTOP_CLIENT:
                from codex_desktop_handoff import try_launch_isolated
                if try_launch_isolated(state, env, cwd or profile):
                    return
            if client == OPENCODE_CLIENT and line == UNIFIED_LINE:
                linux_profiles.purge_opencode_http_cache(profile)
            Popen([str(exe), *args], cwd=cwd or profile, env=env)
    except SetupError:
        raise
    except (ConfigError, OSError, KeyError, ValueError, TypeError, AttributeError):
        raise SetupError('CONFIG_CONFLICT') from None
