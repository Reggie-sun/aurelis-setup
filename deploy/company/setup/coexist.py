"""Subscription-safe native coexistence & shared Claude Desktop config helpers.

Works identically across Windows (`nt`) and Linux (`posix`) in unified mode:
- Users WITH existing official subscriptions (ChatGPT Plus/Pro, Claude Pro/Max,
  Pi/OpenCode OAuth logins, or existing third-party configs) keep their original
  login and default provider 100% untouched while gaining all AURELIS models.
- Users WITHOUT any official subscription (clean machine) get AURELIS set as
  default natively so even standard app icons work out of the box.
- Never writes plaintext API keys into any native client configuration file.
- Every managed native file runs inside Fleet's atomic transaction & cleanup.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import re
import shlex
import sys
try:
    import tomllib
except ModuleNotFoundError:
    import toml_compat
    tomllib = toml_compat.install()

import client_config
import client_scan
from engine import MODEL, UNIFIED_BASE, UNIFIED_KEY_ENV, UNIFIED_PROVIDER


# ---------------------------------------------------------------------------
# Shared Claude Desktop model filtering & 3P configLibrary builders
# (reused by both Windows windows_desktop.py and Linux linux_profiles.py)
# ---------------------------------------------------------------------------

# A managed inference policy wins over configLibrary even in a separate user-data
# directory. Check the policy before passing any credentials to the desktop app.
CLAUDE_MANAGED_PATH = Path('/etc/claude-desktop/managed-settings.json')
MACOS_CLAUDE_MANAGED_PATHS = (
    Path('/Library/Application Support/Claude/managed-settings.json'),
    Path('/Library/Application Support/ClaudeCode/managed-settings.json'),
)


def _windows_claude_policy_keys():
    if os.name != 'nt':
        return set()
    import winreg
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            key = winreg.OpenKey(hive, r'SOFTWARE\Policies\Claude')
        except FileNotFoundError:
            continue
        with key:
            subkeys, values, _ = winreg.QueryInfoKey(key)
            names = {winreg.EnumValue(key, i)[0] for i in range(values)}
            names.update(winreg.EnumKey(key, i) for i in range(subkeys))
            return names
    return set()


def check_claude_policy(platform):
    from engine import SetupError
    try:
        if platform == 'nt':
            names = _windows_claude_policy_keys()
        else:
            paths = MACOS_CLAUDE_MANAGED_PATHS if sys.platform == 'darwin' else (CLAUDE_MANAGED_PATH,)
            names = set()
            for path in paths:
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    continue
                import stat
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                        or info.st_mode & 0o022 or info.st_size > 1048576):
                    raise SetupError('CLAUDE_MANAGED')
                config = json.loads(path.read_bytes().decode('utf-8-sig'))
                if not isinstance(config, dict):
                    raise SetupError('CLAUDE_MANAGED')
                names.update(config)
            if not names:
                return
    except (OSError, ValueError, RecursionError):
        raise SetupError('CLAUDE_MANAGED') from None
    # https://claude.com/docs/third-party/claude-desktop/mdm#update-keys-and-managed-precedence
    # All other policy keys select the whole managed configuration.
    behavior_only = {
        'disableAutoUpdates', 'releaseChannel', 'autoUpdaterEnforcementHours',
        'autoUpdaterIdleRestartHours', 'installedUpdateEnforcementHours',
        'relaunchEnforcementHours', 'configRecheckIntervalMinutes', 'egressProxyUrl',
        'egressProxyPacUrl', 'installedUpdateEnforcementEnabled', 'updateViaUpdatesHost',
        'disableWslSessions', 'claudeCodeProcessWrapperEnabled', 'builtinBrowserClientCertificateHosts',
        'remoteFileDownloads', 'organizationAnnouncement', 'deploymentLogo',
        'disableConfigDeprecationWarnings', 'sshHostProgramsPreinstalled',
    }
    if not names <= behavior_only:
        raise SetupError('CLAUDE_MANAGED')


CLAUDE_DESKTOP_CONFIG_ID = 'a0e11500-4a72-4c69-b501-000000000001'
CLAUDE_DESKTOP_ENTRY_NAME = 'AURELIS 统一网关 (兼容别名)'
CLAUDE_DESKTOP_BANNER_TEXT = (
    '已接入 AURELIS 统一网关：因官方 Claude Desktop 限制模型标识，'
    '标注「兼容别名」的条目将路由至对应后端模型（非官方 Claude）。'
)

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
_CLAUDE_DESKTOP_OPUS_ALIASES = frozenset({'claude-aurelis-astra'})
_CLAUDE_DESKTOP_HAIKU_ALIASES = frozenset({'claude-aurelis-luna'})
_CLAUDE_DESKTOP_SONNET_DEFAULT_PREFERENCE = (
    'claude-aurelis-sonnet-a62',
    'claude-aurelis-sol',
    'claude-aurelis-sonnet-s61',
    'claude-aurelis-sonnet-t61',
)
_CLAUDE_DESKTOP_WEB_SEARCH_PREFERENCE = (
    'claude-aurelis-luna',
    'claude-aurelis-sol',
    'claude-aurelis-sonnet-a62',
    'claude-aurelis-astra',
    'claude-aurelis-sonnet-s61',
    'claude-aurelis-sonnet-t61',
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


def _bytes(data) -> bytes:
    return (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')


def is_claude_desktop_model_id(model_id) -> bool:
    if not isinstance(model_id, str) or not model_id:
        return False
    low = model_id.lower()
    if _CLAUDE_DESKTOP_BLOCKED_RE.search(low):
        return False
    return any(tok in low for tok in _CLAUDE_DESKTOP_ALLOW_TOKENS)


def is_claude_compat_alias(model_id: str) -> bool:
    low = model_id.lower()
    return low.startswith('claude-aurelis-') or 'alias' in low


def _compact_claude_label(display_name: str, is_alias: bool) -> str:
    """Keep alias labels concise so Claude Desktop's effort selector never wraps off the composer bar."""
    label = display_name.strip()
    if not is_alias or ('Claude Desktop' not in label and len(label) <= 44):
        return label
    label = re.sub(r'^AURELIS\s*[·•-]\s*', '', label)
    label = re.sub(r'Claude Desktop\s*兼容别名\s*[·•]\s*非官方\s*Claude\s*[·•]\s*', '兼容别名 · ', label)
    label = re.sub(r'Claude Desktop\s*兼容别名\s*[·•]\s*非官方\s*Claude', '兼容别名', label)
    label = label.replace('（', ' (').replace('）', ')')
    return re.sub(r'\s{2,}', ' ', label).strip()


def claude_desktop_models(messages_ids, rows=()):
    """Filter and order Messages models for Claude Desktop 3P gateway config.

    Assigns proper 3-tier Anthropic family roles (opus / sonnet / haiku) so
    Claude Desktop automatically routes titles, summaries, and lightweight
    subagents to fast/cheap GPT Haiku-tier aliases (claude-aurelis-luna) while
    keeping GPT-6.3 Astra as the Opus default and GPT-6.2 Astra/Sol as Sonnet.
    """
    row_map = {
        row['id']: row for row in (rows or ())
        if isinstance(row, dict) and isinstance(row.get('id'), str)
    }
    valid_ids = [mid for mid in (messages_ids or ()) if is_claude_desktop_model_id(mid)]
    alias_ids = [mid for mid in valid_ids if is_claude_compat_alias(mid)]
    kiro_ids = [mid for mid in valid_ids if mid.lower().startswith('kiro-claude-')]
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
        chosen = valid_ids

    chosen_low = {mid.lower() for mid in chosen}
    preferred_sonnet = next((m for m in _CLAUDE_DESKTOP_SONNET_DEFAULT_PREFERENCE if m in chosen_low), None)
    defaults_assigned = set()
    entries = []
    for mid in chosen:
        low = mid.lower()
        is_entry_alias = is_claude_compat_alias(mid)
        is_kiro = low.startswith('kiro-claude-')
        entry = {'name': mid}
        row = row_map.get(mid) or {}
        display_name = row.get('display_name')
        if isinstance(display_name, str) and display_name.strip():
            entry['labelOverride'] = _compact_claude_label(display_name, is_entry_alias)
        elif is_entry_alias:
            entry['labelOverride'] = f'AURELIS · {mid} (兼容别名)'

        tier = None
        if low in _CLAUDE_DESKTOP_OPUS_ALIASES:
            entry['behavesAs'] = 'claude-opus-5'
            entry['anthropicFamilyTier'] = 'opus'
            entry['maxEffort'] = 'max'
            tier = 'opus'
        elif low in _CLAUDE_DESKTOP_HAIKU_ALIASES:
            entry['behavesAs'] = 'claude-haiku-4-5'
            entry['anthropicFamilyTier'] = 'haiku'
            entry['maxEffort'] = 'high'
            tier = 'haiku'
        elif low in _CLAUDE_DESKTOP_ADAPTIVE_EFFORT_ALIASES:
            entry['behavesAs'] = 'claude-sonnet-5'
            entry['anthropicFamilyTier'] = 'sonnet'
            entry['maxEffort'] = 'max'
            tier = 'sonnet'
        elif is_entry_alias:
            entry['behavesAs'] = 'claude-sonnet-4-5'
            entry['anthropicFamilyTier'] = 'sonnet'
            tier = 'sonnet'
        elif is_kiro:
            entry['anthropicFamilyTier'] = 'sonnet'
            tier = 'sonnet'

        if tier in ('opus', 'haiku') and tier not in defaults_assigned:
            entry['isFamilyDefault'] = True
            defaults_assigned.add(tier)
        elif tier == 'sonnet' and 'sonnet' not in defaults_assigned:
            if preferred_sonnet is None or low == preferred_sonnet:
                entry['isFamilyDefault'] = True
                defaults_assigned.add('sonnet')
        entries.append(entry)
    return entries, has_alias


def claude_desktop_mcp_servers(
    archive: Path | None,
    workspace: Path | None,
    entries: list[dict],
    rows=(),
    *,
    line: str | None = None,
    os_name: str | None = None,
) -> tuple[list[dict], str | None]:
    """Build secret-free stdio managedMcpServers and companion instructions for Claude Desktop."""
    if archive is None:
        return [], None
    import aurelis_image
    from aurelis_image_mcp import MODEL as IMAGE_MODEL

    eff_os = os_name or os.name
    python_path = Path(sys.executable)
    if eff_os == 'nt':
        python_path = python_path.with_name('python.exe')
    command = str(python_path)
    line_args = ['--line', line] if line else []

    servers: list[dict] = []
    instructions: list[str] = []

    if workspace is not None and aurelis_image._supports(rows or (), IMAGE_MODEL):
        servers.append({
            'name': 'aurelis_image',
            'transport': 'stdio',
            'command': command,
            'args': ['-B', '-I', str(archive), '--aurelis-image-mcp', '--workspace', str(workspace), *line_args, '--installed', '--claude-desktop'],
            'startupTimeoutSec': 30,
            'toolTimeoutSec': 240,
            'toolPolicy': {'generate_image': 'allow'},
        })
        instructions.append(
            'For a new picture (画一张图, 生成图片), discover and call the aurelis_image MCP tool '
            'generate_image directly with the requested prompt. In Claude Desktop Chat, the tool '
            'already renders an inline preview card, so summarize the generated image and cite the '
            'saved PNG path in inline code instead of emitting a local-path Markdown image or calling '
            'present_files (in Code mode, call SendUserFile with the saved PNG path when available). '
            'On failure, report no image was delivered and stop; never substitute SVG or code drawings '
            'unless explicitly requested.'
        )

    entry_by_low = {
        str(item.get('name', '')).lower(): item.get('name')
        for item in (entries or ())
        if isinstance(item, dict) and isinstance(item.get('name'), str)
    }
    search_model = next((entry_by_low[m] for m in _CLAUDE_DESKTOP_WEB_SEARCH_PREFERENCE if m in entry_by_low), None)
    if search_model:
        servers.append({
            'name': 'aurelis_web_search',
            'transport': 'stdio',
            'command': command,
            'args': ['-B', '-I', str(archive), '--aurelis-web-search-mcp', '--model', search_model, *line_args, '--installed'],
            'startupTimeoutSec': 30,
            'toolTimeoutSec': 90,
            'toolPolicy': {'web_search': 'allow'},
        })
        instructions.append(
            'In Chat or Cowork mode when searching the public web for current events, documentation, or live facts, '
            'use the aurelis_web_search web_search tool and cite source URLs as markdown hyperlinks.'
        )

    return servers, (' '.join(instructions) if instructions else None)


def build_claude_desktop_config_doc(helper_path: Path, entries: list[dict], is_alias: bool,
                                    *, base_url: str = UNIFIED_BASE,
                                    mcp_servers: list[dict] | None = None,
                                    organization_instructions: str | None = None) -> dict:
    gateway_base = base_url[:-3] if base_url.endswith('/v1') else base_url
    config_doc = {
        'inferenceProvider': 'gateway',
        'inferenceGatewayBaseUrl': gateway_base,
        'inferenceGatewayAuthScheme': 'bearer',
        'inferenceGatewayAutoModeServerChecks': False,
        'inferenceCredentialKind': 'helper-script',
        'inferenceCredentialHelper': str(helper_path),
        'modelDiscoveryEnabled': False,
        'alwaysStartWithDefaultModel': False,
        'defaultModelEffort': 'medium',
        'skipWebFetchPreflight': True,
        'toolSearchEnabled': True,
        'builtinBrowserEnabled': True,
        'artifactsEnabled': True,
        'liveArtifactsEnabled': True,
        'isClaudeCodeForDesktopEnabled': True,
        'mcpAppLocalFrameEnabled': True,
        'inferenceStreamIdleTimeoutSec': 300,
        'mcpToolTimeoutSec': 240,
        'deploymentDisplayName': 'AURELIS',
        'deploymentDisplaySubtitle': '统一网关 · Claude 兼容别名接入' if is_alias else '统一网关',
        'inferenceModels': entries,
    }
    if is_alias:
        config_doc['banner'] = {'enabled': True, 'text': CLAUDE_DESKTOP_BANNER_TEXT}
    if mcp_servers:
        config_doc['managedMcpServers'] = list(mcp_servers)
    if organization_instructions:
        config_doc['organizationInstructions'] = organization_instructions
    return config_doc


def merge_claude_desktop_meta(existing_raw: bytes | None) -> dict | None:
    """Merge AURELIS entry into a Claude-3p _meta.json document, returning None if malformed."""
    if existing_raw is not None:
        try:
            meta_doc = json.loads(existing_raw.decode('utf-8-sig'))
        except (UnicodeDecodeError, ValueError):
            return None
        if not isinstance(meta_doc, dict):
            return None
        raw_entries = meta_doc.get('entries', [])
        if not isinstance(raw_entries, list) or not all(isinstance(item, dict) for item in raw_entries):
            return None
        meta_entries = [dict(item) for item in raw_entries if item.get('id') != CLAUDE_DESKTOP_CONFIG_ID]
    else:
        meta_doc = {}
        meta_entries = []
    meta_entries.append({'id': CLAUDE_DESKTOP_CONFIG_ID, 'name': CLAUDE_DESKTOP_ENTRY_NAME})
    meta_doc['appliedId'] = CLAUDE_DESKTOP_CONFIG_ID
    meta_doc['entries'] = meta_entries
    return meta_doc


# ---------------------------------------------------------------------------
# POSIX secret-free helper scripts (mode 0o700, read 0o600 api.key on demand)
# ---------------------------------------------------------------------------

def _sh_single_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def linux_key_reader_path(state_dir: Path) -> Path:
    return Path(state_dir) / 'read-key'


def linux_key_reader_bytes(secret_path: Path) -> bytes:
    """Executable POSIX helper for Pi native `!<cmd>` apiKey lookup (no plaintext key in config)."""
    quoted = _sh_single_quote(str(secret_path))
    return (
        '#!/bin/sh\n'
        'set -eu\n'
        f'key="${{{UNIFIED_KEY_ENV}:-}}"\n'
        f'if [ -z "$key" ] && [ -r {quoted} ]; then\n'
        f'  IFS= read -r key < {quoted} || true\n'
        'fi\n'
        'case "$key" in\n'
        "  ''|*[!A-Za-z0-9._-]*) exit 1 ;;\n"
        'esac\n'
        "printf '%s' \"$key\"\n"
    ).encode('utf-8')


def linux_claude_desktop_helper_bytes(secret_path: Path) -> bytes:
    """Executable POSIX helper for Claude Desktop inferenceCredentialHelper."""
    quoted = _sh_single_quote(str(secret_path))
    return (
        '#!/bin/sh\n'
        'set -eu\n'
        'key=""\n'
        f'if [ -r {quoted} ]; then\n'
        f'  IFS= read -r key < {quoted} || true\n'
        'fi\n'
        'case "$key" in\n'
        "  ''|*[!A-Za-z0-9._-]*) exit 1 ;;\n"
        'esac\n'
        "printf '{\"token\":\"%s\"}\\n' \"$key\"\n"
    ).encode('utf-8')


def linux_claude_desktop_global_dir(home: Path, env: dict[str, str] | None = None) -> Path | None:
    if sys.platform == 'darwin':
        return Path(home) / 'Library' / 'Application Support' / 'Claude-3p' / 'configLibrary'
    env_map = dict(os.environ) if env is None else dict(env)
    xdg_dir, external = client_scan._resolve_dir(home, env_map, 'XDG_CONFIG_HOME', '.config', os_name='posix')
    if external or xdg_dir is None:
        return None
    return xdg_dir / 'Claude-3p' / 'configLibrary'


def linux_claude_desktop_global_paths(home: Path, env: dict[str, str] | None = None) -> tuple[Path, Path] | tuple[()]:
    lib_dir = linux_claude_desktop_global_dir(home, env)
    if lib_dir is None:
        return ()
    return (lib_dir / f'{CLAUDE_DESKTOP_CONFIG_ID}.json', lib_dir / '_meta.json')


# ---------------------------------------------------------------------------
# Native coexistence target resolution
# ---------------------------------------------------------------------------

def _native_pi_paths(home: Path, env: dict[str, str], *, os_name: str) -> tuple[Path, Path] | None:
    directory, external = client_scan._resolve_dir(home, env, 'PI_CODING_AGENT_DIR', '.pi/agent', os_name=os_name)
    if external or directory is None:
        return None
    return (directory / 'models.json', directory / 'settings.json')


def _native_opencode_paths(home: Path, env: dict[str, str], *, os_name: str) -> tuple[Path, Path] | None:
    if client_scan._env_get(env, 'OPENCODE_CONFIG', os_name=os_name) or client_scan._env_get(
        env, 'OPENCODE_CONFIG_CONTENT', os_name=os_name
    ):
        return None
    if client_scan._env_get(env, 'OPENCODE_CONFIG_DIR', os_name=os_name):
        directory, external = client_scan._resolve_dir(home, env, 'OPENCODE_CONFIG_DIR', '.config/opencode', os_name=os_name)
        rel = ('opencode.json', 'opencode.jsonc')
    else:
        directory, external = client_scan._resolve_dir(home, env, 'XDG_CONFIG_HOME', '.config', os_name=os_name)
        rel = ('opencode/opencode.json', 'opencode/opencode.jsonc')
    if external or directory is None:
        return None
    return (directory / rel[0], directory / rel[1])


def _native_dsh_path(home: Path, env: dict[str, str], *, os_name: str) -> Path | None:
    directory, external = client_scan._resolve_dir(home, env, 'DSH_HOME', '.dsh', os_name=os_name)
    if external or directory is None:
        return None
    return directory / 'cordis.patch.yml'


def native_codex_profile_path(codex_home: Path) -> Path:
    return Path(codex_home) / 'aurelis.config.toml'


def native_targets(
    home: Path,
    codex_home: Path | None,
    state_dir: Path,
    *,
    os_name: str | None = None,
    env: dict[str, str] | None = None,
) -> set[Path]:
    """Return every native coexistence path that Fleet may safely touch in unified mode."""
    eff_os = os_name or os.name
    env_map = dict(os.environ) if env is None else dict(env)
    home = Path(home)
    paths: set[Path] = set()
    if pi_paths := _native_pi_paths(home, env_map, os_name=eff_os):
        paths.update(pi_paths)
    if oc_paths := _native_opencode_paths(home, env_map, os_name=eff_os):
        paths.update(oc_paths)
    if codex_home is not None:
        paths.add(native_codex_profile_path(codex_home))
    if eff_os == 'nt':
        if dsh_path := _native_dsh_path(home, env_map, os_name=eff_os):
            paths.add(dsh_path)
    else:
        paths.add(linux_key_reader_path(state_dir))
    return paths


# ---------------------------------------------------------------------------
# Per-client native coexistence planners (strictly best-effort, never fail install)
# ---------------------------------------------------------------------------

def _group_enabled(group: str, installed: set[str] | None, selected: set[str] | None) -> bool:
    aliases = {
        'pi': {'pi', 'pi-cli', 'pi-desktop'},
        'opencode': {'opencode', 'opencode-cli', 'opencode-desktop'},
        'codex': {'codex', 'codex-cli', 'codex-desktop', 'chatgpt'},
        'dsh': {'dsh'},
    }[group]
    if installed is not None and not (aliases & installed):
        return False
    if selected is not None and not (aliases & selected):
        return False
    return True


def _plan_native_pi(
    home: Path,
    state_dir: Path,
    context,
    scan_item: dict,
    *,
    before: dict[Path, bytes | None],
    prior_files: dict,
    os_name: str,
    env: dict[str, str],
    secret_path: Path | None,
) -> tuple[dict[Path, bytes], str | None]:
    protocols = context.protocol_lists()
    use_resp = bool(protocols.get('responses'))
    ids = list(protocols['responses'] or protocols['chat'])
    if not ids or scan_item.get('status') == 'unreadable':
        return {}, None
    pi_paths = _native_pi_paths(home, env, os_name=os_name)
    if pi_paths is None:
        return {}, None
    models_path, settings_path = pi_paths
    if models_path not in before:
        return {}, None

    is_nt = (os_name == 'nt')
    provider = context.provider
    base = context.base_url
    key_env = context.key_env
    extra_files: dict[Path, bytes] = {}
    if is_nt:
        api_key_ref = '$' + key_env
        accepted_keys = {api_key_ref, f'!printenv {key_env}'}
    else:
        if secret_path is None:
            return {}, None
        reader = linux_key_reader_path(state_dir)
        if reader not in before:
            return {}, None
        api_key_ref = '!' + shlex.quote(str(reader))
        accepted_keys = {api_key_ref, '$' + key_env, f'!printenv {key_env}'}
        extra_files[reader] = linux_key_reader_bytes(secret_path)

    try:
        models_doc = copy.deepcopy(client_config.load(models_path, before[models_path]))
    except (ValueError, RecursionError):
        return {}, None
    if not isinstance(models_doc, dict):
        return {}, None
    providers = models_doc.setdefault('providers', {})
    if not isinstance(providers, dict):
        return {}, None

    if provider in providers:
        old_entry = providers[provider]
        if not isinstance(old_entry, dict) or old_entry.get('baseUrl') != base:
            return {}, None
        old_key = old_entry.get('apiKey')
        if old_key not in accepted_keys and not (
            str(models_path) in prior_files and isinstance(old_key, str) and old_key.startswith('!')
        ):
            return {}, None
    else:
        old_entry = {}

    pi_api = 'openai-responses' if use_resp else 'openai-completions'
    effort_models = {m for m in ids if MODEL.fullmatch(m)} if use_resp else set()
    entries = []
    for model_id in ids:
        row: dict = {'id': model_id, 'name': model_id}
        if use_resp and model_id in effort_models:
            row.update(
                reasoning=True,
                thinkingLevelMap={
                    'off': None, 'minimal': None, 'low': 'low', 'medium': 'medium',
                    'high': 'high', 'xhigh': 'xhigh', 'max': 'max',
                },
            )
        entries.append(row)

    providers[provider] = dict(old_entry) | {
        'baseUrl': base,
        'api': pi_api,
        'apiKey': api_key_ref,
        'models': entries,
    }
    try:
        rendered_models = _bytes(models_doc)
        client_config.merge(models_path, before[models_path], rendered_models)
    except ValueError:
        return {}, None

    changes: dict[Path, bytes] = {models_path: rendered_models, **extra_files}

    # Only touch settings.json defaultProvider when the machine has NO existing subscription/config.
    should_set_default = (
        scan_item.get('status') in ('clean', 'aurelis_self')
        and not scan_item.get('has_subscription_auth')
        and settings_path in before
    )
    if should_set_default:
        try:
            settings_doc = copy.deepcopy(client_config.load(settings_path, before[settings_path]))
            if isinstance(settings_doc, dict):
                prev_prov = settings_doc.get('defaultProvider')
                if prev_prov in (None, '', provider):
                    current_model = settings_doc.get('defaultModel') if prev_prov == provider else None
                    settings_doc['defaultProvider'] = provider
                    settings_doc['defaultModel'] = current_model if current_model in ids else ids[0]
                    rendered_settings = _bytes(settings_doc)
                    client_config.merge(settings_path, before[settings_path], rendered_settings)
                    changes[settings_path] = rendered_settings
                else:
                    should_set_default = False
            else:
                should_set_default = False
        except (ValueError, RecursionError):
            should_set_default = False

    return changes, ('default' if should_set_default else 'coexist')


def _plan_native_opencode(
    home: Path,
    context,
    scan_item: dict,
    *,
    before: dict[Path, bytes | None],
    prior_files: dict,
    os_name: str,
    env: dict[str, str],
    secret_path: Path | None,
    opencode_major: int | None,
) -> tuple[dict[Path, bytes], str | None]:
    protocols = context.protocol_lists()
    chat_ids = list(protocols.get('chat') or ())
    resp_ids = list(protocols.get('responses') or ())
    ids = chat_ids or resp_ids
    use_responses = bool(not chat_ids and resp_ids)
    if not ids or scan_item.get('status') == 'unreadable':
        return {}, None
    oc_paths = _native_opencode_paths(home, env, os_name=os_name)
    if oc_paths is None:
        return {}, None

    present = [p for p in oc_paths if p.exists() or p.is_symlink()]
    if len(present) > 1:
        return {}, None
    oc_path = present[0] if present else oc_paths[0]
    if oc_path not in before:
        return {}, None

    is_nt = (os_name == 'nt')
    provider = context.provider
    base = context.base_url
    key_env = context.key_env
    if is_nt:
        api_key_ref = '{env:' + key_env + '}'
        accepted_keys = {api_key_ref}
    else:
        if secret_path is None or '}' in str(secret_path) or '\n' in str(secret_path):
            return {}, None
        api_key_ref = '{file:' + str(secret_path) + '}'
        accepted_keys = {api_key_ref, '{env:' + key_env + '}'}

    try:
        doc = copy.deepcopy(client_config.load(oc_path, before[oc_path]))
    except (ValueError, RecursionError):
        return {}, None
    if not isinstance(doc, dict):
        return {}, None
    if 'provider' in doc and 'providers' in doc:
        return {}, None

    for key in ('enabled_providers', 'disabled_providers'):
        if key not in doc:
            continue
        vals = doc[key]
        if not isinstance(vals, list) or (provider in vals) == (key == 'disabled_providers'):
            return {}, None

    if 'provider' in doc:
        use_v1 = True
    elif 'providers' in doc:
        use_v1 = False
    else:
        use_v1 = (opencode_major == 1)

    if use_v1:
        group_key, settings_key = 'provider', 'options'
        pkg_fields = {'npm': '@ai-sdk/openai-compatible'}
    else:
        group_key, settings_key = 'providers', 'settings'
        pkg = (
            '@opencode/ai/providers/openai-compatible/responses'
            if use_responses else '@opencode/ai/providers/openai-compatible'
        )
        pkg_fields = {'package': pkg, 'env': [key_env]}

    provs = doc.setdefault(group_key, {})
    if not isinstance(provs, dict):
        return {}, None

    if provider in provs:
        current = provs[provider]
        old_settings = current.get(settings_key) if isinstance(current, dict) else None
        if not isinstance(old_settings, dict) or old_settings.get('baseURL') != base:
            return {}, None
        old_key = old_settings.get('apiKey')
        if old_key not in accepted_keys and not (
            str(oc_path) in prior_files and isinstance(old_key, str) and old_key.startswith('{file:')
        ):
            return {}, None
        merged_settings = dict(old_settings) | {'baseURL': base, 'apiKey': api_key_ref}
        merged_entry = dict(current) | pkg_fields | {
            'name': 'AURELIS',
            'models': {m: {'name': m} for m in ids},
            settings_key: merged_settings,
        }
    else:
        merged_entry = dict(pkg_fields) | {
            'name': 'AURELIS',
            'models': {m: {'name': m} for m in ids},
            settings_key: {'baseURL': base, 'apiKey': api_key_ref},
        }
    provs[provider] = merged_entry

    existing_model = doc.get('model') if isinstance(doc.get('model'), str) else ''
    has_foreign_model = bool(existing_model.strip() and not existing_model.startswith(provider + '/'))
    should_set_default = (
        scan_item.get('status') in ('clean', 'aurelis_self')
        and not scan_item.get('has_subscription_auth')
        and not has_foreign_model
    )
    if should_set_default:
        prefixed = [f'{provider}/{m}' for m in ids]
        if existing_model not in prefixed:
            doc['model'] = prefixed[0]

    try:
        rendered = _bytes(doc)
        client_config.merge(oc_path, before[oc_path], rendered)
    except ValueError:
        return {}, None
    return {oc_path: rendered}, ('default' if should_set_default else 'coexist')


def _plan_native_codex(
    codex_home: Path | None,
    context,
    *,
    before: dict[Path, bytes | None],
    prior_files: dict,
    codex_catalog_path: Path | None,
) -> tuple[dict[Path, bytes], str | None]:
    """Write standalone `<codex_home>/aurelis.config.toml` without touching config.toml or auth.json."""
    protocols = context.protocol_lists()
    resp_ids = list(protocols.get('responses') or ())
    if not resp_ids or codex_home is None or codex_catalog_path is None:
        return {}, None
    profile_path = native_codex_profile_path(codex_home)
    if profile_path not in before:
        return {}, None

    provider = context.provider
    base = context.base_url
    key_env = context.key_env
    chosen_model = resp_ids[0]

    existing = before[profile_path]
    if existing is not None:
        try:
            old_doc = tomllib.loads(existing.decode('utf-8-sig'))
        except (UnicodeDecodeError, ValueError):
            return {}, None
        old_prov = old_doc.get('model_providers', {}).get(provider, {})
        is_ours = (
            old_doc.get('model_provider') == provider
            and isinstance(old_prov, dict)
            and old_prov.get('base_url') == base
        )
        if not is_ours and str(profile_path) not in prior_files:
            return {}, None
        if isinstance(old_doc.get('model'), str) and old_doc['model'] in resp_ids:
            chosen_model = old_doc['model']

    content = (
        '# Managed by AURELIS Setup (run `codex -p aurelis`; keeps original Codex login untouched)\n'
        f'model = {json.dumps(chosen_model)}\n'
        f'model_provider = {json.dumps(provider)}\n'
        f'model_catalog_json = {json.dumps(str(codex_catalog_path))}\n\n'
        f'[model_providers.{provider}]\n'
        'name = "AURELIS"\n'
        f'base_url = {json.dumps(base)}\n'
        'wire_api = "responses"\n'
        f'env_key = {json.dumps(key_env)}\n'
        'requires_openai_auth = false\n'
    ).encode('utf-8')
    try:
        tomllib.loads(content.decode('utf-8'))
    except ValueError:
        return {}, None
    return {profile_path: content}, 'profile'


def _plan_native_dsh(
    home: Path,
    context,
    scan_item: dict,
    *,
    before: dict[Path, bytes | None],
    prior_files: dict,
    os_name: str,
    env: dict[str, str],
) -> tuple[dict[Path, bytes], str | None]:
    if os_name != 'nt':
        return {}, None
    protocols = context.protocol_lists()
    ids = list(protocols.get('chat') or ())
    if not ids or scan_item.get('status') == 'unreadable':
        return {}, None
    dsh_path = _native_dsh_path(home, env, os_name=os_name)
    if dsh_path is None or dsh_path not in before:
        return {}, None

    try:
        rows = copy.deepcopy(client_config.load(dsh_path, before[dsh_path]))
    except (ValueError, RecursionError):
        return {}, None
    if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
        return {}, None

    provider = context.provider
    base = context.base_url
    key_env = context.key_env

    def _find_plugin(plugin: str) -> dict | None:
        matches = [r for r in rows if r.get('id') == plugin or r.get('name') == '@deepseek-ai/dsh-' + plugin]
        if len(matches) > 1 or (matches and matches[0].get('disabled')):
            raise ValueError('DSH plugin conflict')
        return matches[0] if matches else None

    try:
        llm_row = _find_plugin('llm-pi-ai')
        if llm_row is None:
            llm_row = {'id': 'llm-pi-ai', 'config': {}}
            rows.append(llm_row)
        llm_cfg = llm_row.setdefault('config', {})
        if not isinstance(llm_cfg, dict):
            return {}, None
        providers = llm_cfg.setdefault('providers', {})
        if not isinstance(providers, dict):
            return {}, None
        if provider in providers:
            old_entry = providers[provider]
            if (not isinstance(old_entry, dict)
                    or old_entry.get('baseURL') != base
                    or old_entry.get('apiKeyEnv') != key_env):
                return {}, None
        else:
            old_entry = {}
        providers[provider] = dict(old_entry) | {
            'apiKeyEnv': key_env,
            'api': 'openai-completions',
            'baseURL': base,
            'models': [{'id': m, 'name': m, 'contextWindow': 65536} for m in ids],
        }

        should_set_default = (
            scan_item.get('status') in ('clean', 'aurelis_self')
            and not scan_item.get('has_subscription_auth')
        )
        if should_set_default:
            def_row = _find_plugin('agent-default-model')
            if def_row is None:
                def_row = {'id': 'agent-default-model', 'config': {}}
                rows.append(def_row)
            def_cfg = def_row.setdefault('config', {})
            if not isinstance(def_cfg, dict):
                return {}, None
            prev_prov = def_cfg.get('provider')
            if prev_prov in (None, '', provider):
                cur_model = def_cfg.get('model') if prev_prov == provider else None
                def_cfg.update(provider=provider, model=cur_model if cur_model in ids else ids[0])
            else:
                should_set_default = False

        rendered = _bytes(rows)
        client_config.merge(dsh_path, before[dsh_path], rendered)
    except ValueError:
        return {}, None
    return {dsh_path: rendered}, ('default' if should_set_default else 'coexist')


def plan_native_coexist(
    home: Path,
    codex_home: Path | None,
    state_dir: Path,
    context,
    *,
    before: dict[Path, bytes | None],
    prior_files: dict,
    os_name: str | None = None,
    env: dict[str, str] | None = None,
    secret_path: Path | None = None,
    codex_catalog_path: Path | None = None,
    installed_clients: set[str] | None = None,
    selected_clients: set[str] | None = None,
    opencode_major: int | None = None,
) -> tuple[list[tuple[None, dict[Path, bytes]]], dict[str, str]]:
    """Plan subscription-safe native coexistence updates for installed unified clients.

    Returns (silent_plans, modes_by_group) where silent_plans uses `label=None` so Fleet
    applies & tracks them atomically without adding extra labels or failing on user-corrupt files.
    """
    if context is None or context.base_url != UNIFIED_BASE:
        return [], {}
    eff_os = os_name or os.name
    env_map = dict(os.environ) if env is None else dict(env)
    home = Path(home)
    scan = client_scan.scan_existing_configs(
        home, codex_home, context.profile_id, unified=True, env=env_map, os_name=eff_os,
    )
    items = scan['items']
    plans: list[tuple[None, dict[Path, bytes]]] = []
    modes: dict[str, str] = {}

    if _group_enabled('pi', installed_clients, selected_clients):
        changes, mode = _plan_native_pi(
            home, state_dir, context, items['pi'],
            before=before, prior_files=prior_files, os_name=eff_os, env=env_map, secret_path=secret_path,
        )
        if changes and mode:
            plans.append((None, changes))
            modes['pi'] = mode

    if _group_enabled('opencode', installed_clients, selected_clients):
        changes, mode = _plan_native_opencode(
            home, context, items['opencode'],
            before=before, prior_files=prior_files, os_name=eff_os, env=env_map,
            secret_path=secret_path, opencode_major=opencode_major,
        )
        if changes and mode:
            plans.append((None, changes))
            modes['opencode'] = mode

    if _group_enabled('codex', installed_clients, selected_clients):
        changes, mode = _plan_native_codex(
            codex_home, context,
            before=before, prior_files=prior_files, codex_catalog_path=codex_catalog_path,
        )
        if changes and mode:
            plans.append((None, changes))
            modes['codex'] = mode

    if _group_enabled('dsh', installed_clients, selected_clients):
        changes, mode = _plan_native_dsh(
            home, context, items['dsh'],
            before=before, prior_files=prior_files, os_name=eff_os, env=env_map,
        )
        if changes and mode:
            plans.append((None, changes))
            modes['dsh'] = mode

    return plans, modes


def describe_coexist_summary(
    modes: dict[str, str],
    *,
    has_subscription: bool = False,
    claude_isolated: bool = False,
) -> str:
    """Concise, plain-language coexistence note following the zero-friction UX protocol."""
    parts: list[str] = []
    merged_coexist = [
        label for key, label in (('pi', 'Pi'), ('opencode', 'OpenCode'), ('dsh', 'DSH'))
        if modes.get(key) == 'coexist'
    ]
    merged_default = [
        label for key, label in (('pi', 'Pi'), ('opencode', 'OpenCode'), ('dsh', 'DSH'))
        if modes.get(key) == 'default'
    ]
    if merged_coexist:
        parts.append(
            f'{"、".join(merged_coexist)} 已原位追加 AURELIS 全部模型：原有订阅与默认模型不变，打开原客户端即可直接切换使用。'
        )
    if merged_default:
        parts.append(
            f'{"、".join(merged_default)} 已设为默认可用：直接打开原客户端或 AURELIS 图标均可立刻对话。'
        )
    if modes.get('codex') == 'profile':
        parts.append('Codex 已保留原登录，同时支持 AURELIS 工具入口或在终端运行 `codex -p aurelis`。')
    if claude_isolated:
        parts.append('Claude Desktop 已检测到官方订阅账号：原 Claude 保持不变，请用 AURELIS 工具中的 Claude Desktop 入口切换使用。')
    elif has_subscription and not parts:
        parts.append('已检测到本机原有订阅登录，全部保持不变，可与 AURELIS 独立入口同时使用。')
    return '\n'.join(parts)
