"""Read-only detector for pre-existing CLI/App configurations before setup writes anything.

Uses local read-only probes. Never modifies files, never touches the network,
and never reads or exposes API keys, tokens, or raw configuration contents.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import sys
try:
    import tomllib
except ModuleNotFoundError:
    import toml_compat
    tomllib = toml_compat.install()
from urllib.parse import urlparse

import client_config

GLOBAL_CONFIG_GROUPS = ('codex', 'pi', 'opencode', 'dsh', 'claude-desktop')
ISOLATED_ONLY_GROUPS = ('claude-gpt', 'gemini', 'agy', 'newmax', 'workbuddy')
ALL_GROUPS = (*GLOBAL_CONFIG_GROUPS, *ISOLATED_ONLY_GROUPS)

GROUP_LABELS = {
    'codex': 'Codex CLI / 桌面版',
    'pi': 'Pi CLI / Desktop',
    'opencode': 'OpenCode CLI / 桌面版',
    'dsh': 'DeepSeek Harness',
    'claude-gpt': 'Claude Code',
    'claude-desktop': 'Claude Desktop',
    'gemini': 'Gemini CLI',
    'agy': 'Antigravity CLI / Desktop',
    'newmax': 'NewMax',
    'workbuddy': 'WorkBuddy',
}

APP_ID_TO_GROUP = {
    'codex-cli': 'codex',
    'codex-desktop': 'codex',
    'codex': 'codex',
    'chatgpt': 'codex',
    'pi-cli': 'pi',
    'pi': 'pi',
    'pi-desktop': 'pi',
    'opencode-cli': 'opencode',
    'opencode-desktop': 'opencode',
    'opencode': 'opencode',
    'dsh': 'dsh',
    'gemini': 'gemini',
    'agy': 'agy',
    'agy-desktop': 'agy',
    'newmax': 'newmax',
    'workbuddy': 'workbuddy',
    'claude-gpt': 'claude-gpt',
    'claude-desktop': 'claude-desktop',
}

_MAX_BYTES = 1024 * 1024
_CLAUDE_DESKTOP_CONFIG_ID = 'a0e11500-4a72-4c69-b501-000000000001'
_CLAUDE_DESKTOP_CONFIG_IDS = frozenset({_CLAUDE_DESKTOP_CONFIG_ID, 'aurelis-unified'})
_CLAUDE_DESKTOP_DEFAULT_IDS = frozenset({'default'})
_CLAUDE_SIGNED_IN_CONFIG_KEYS = (
    'oauth:tokenCacheV2',
    'oauth:tokenCache',
    'lastActiveOrgUuid',
    'lastKnownAccountUuid',
)


def _has_nonempty_json_dict(path: Path, root: Path) -> bool:
    """Return True if path exists as a non-empty JSON object or unreadable/protected file."""
    try:
        raw = _safe_read_bytes(path, root)
    except (OSError, ValueError):
        return True
    if raw is None or not raw.strip():
        return False
    try:
        data = json.loads(raw.decode('utf-8-sig'))
    except (UnicodeDecodeError, ValueError):
        return True
    if isinstance(data, dict):
        return bool(data)
    return bool(data)


def _has_claude_official_login(user_data_dir: Path, root: Path) -> bool:
    """Detect whether official 1P Claude Desktop has an active/saved account session."""
    if not user_data_dir.is_dir():
        return False
    cfg_path = user_data_dir / 'config.json'
    try:
        raw_cfg = _safe_read_bytes(cfg_path, root)
    except (OSError, ValueError):
        return True
    if raw_cfg is not None and raw_cfg.strip():
        try:
            cfg = json.loads(raw_cfg.decode('utf-8-sig'))
        except (UnicodeDecodeError, ValueError):
            return True
        if isinstance(cfg, dict):
            if cfg.get('windowSizeWasSignedIn') is True:
                return True
            for key in _CLAUDE_SIGNED_IN_CONFIG_KEYS:
                val = cfg.get(key)
                if isinstance(val, str) and val.strip():
                    return True
                if isinstance(val, (dict, list)) and val:
                    return True
    for marker_rel in ('Cookies', 'Network/Cookies', 'plan-usage-history.json'):
        marker = user_data_dir / marker_rel
        try:
            resolved_root = Path(os.path.abspath(root))
            candidate = Path(os.path.abspath(marker))
            if not candidate.is_relative_to(resolved_root):
                continue
            st = candidate.lstat()
            if stat.S_ISREG(st.st_mode) and st.st_size > 0:
                return True
        except OSError:
            continue
    return False


def _opencode_auth_present(home: Path, env: dict[str, str], *, os_name: str | None = None) -> bool:
    """Detect official/existing OpenCode auth.json in XDG data or Windows AppData dirs."""
    eff_os = os_name or os.name
    candidates: list[tuple[Path, Path]] = []
    data_dir, external = _resolve_dir(home, env, 'XDG_DATA_HOME', '.local/share', os_name=eff_os)
    if not external and data_dir is not None:
        candidates.append((data_dir / 'opencode/auth.json', home))
    default_local = home / '.local/share/opencode/auth.json'
    if not any(p == default_local for p, _ in candidates):
        candidates.append((default_local, home))
    if eff_os == 'nt':
        for env_key, rel in (('APPDATA', 'AppData/Roaming'), ('LOCALAPPDATA', 'AppData/Local')):
            base = Path(_env_get(env, env_key, os_name=eff_os) or (home / rel))
            candidates.append((base / 'opencode/auth.json', base))
    for path, root in candidates:
        if _has_nonempty_json_dict(path, root):
            return True
    return False


def app_id_to_group(app_id: str) -> str | None:
    return APP_ID_TO_GROUP.get(str(app_id))


def _env_get(env: dict[str, str], name: str, *, os_name: str | None = None) -> str | None:
    if name in env:
        return env[name]
    if (os_name or os.name) == 'nt':
        target = name.lower()
        for key, value in env.items():
            if key.lower() == target:
                return value
    return None


def _safe_read_bytes(path: Path, root: Path) -> bytes | None:
    """Safely read a regular file within root without following symlinks or reparse points."""
    try:
        resolved_root = Path(os.path.abspath(root))
        candidate = Path(os.path.abspath(path))
        if not candidate.is_relative_to(resolved_root):
            return None
        for node in (candidate, *candidate.parents):
            if not node.is_relative_to(resolved_root):
                break
            try:
                st = node.lstat()
            except FileNotFoundError:
                return None
            if getattr(st, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0):
                raise ValueError('redirected')
            if node == candidate:
                if not stat.S_ISREG(st.st_mode):
                    raise ValueError('not regular file')
            elif not stat.S_ISDIR(st.st_mode):
                raise ValueError('not directory')
        with candidate.open('rb') as handle:
            raw = handle.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            raise ValueError('too large')
        return raw
    except FileNotFoundError:
        return None


def _safe_host(url: object) -> str:
    if not isinstance(url, str) or not url.strip():
        return ''
    try:
        host = urlparse(url.strip()).hostname or ''
    except ValueError:
        return ''
    return host[:64]


def _resolve_dir(home: Path, env: dict[str, str], env_var: str, default_rel: str,
                 *, os_name: str | None = None) -> tuple[Path | None, bool]:
    """Return (directory, external_override). external_override=True if env points outside home."""
    val = _env_get(env, env_var, os_name=os_name)
    if not val:
        return home / default_rel, False
    raw_path = Path(val)
    if not raw_path.is_absolute():
        return None, True
    abs_path = Path(os.path.abspath(raw_path))
    abs_home = Path(os.path.abspath(home))
    if not abs_path.is_relative_to(abs_home):
        return None, True
    return abs_path, False


def _scan_codex(home: Path, codex_home: Path | None, provider: str) -> dict:
    root = codex_home or (home / '.codex')
    cfg_path = root / 'config.toml'
    auth_path = root / 'auth.json'
    has_auth = _has_nonempty_json_dict(auth_path, root)
    try:
        raw_cfg = _safe_read_bytes(cfg_path, root)
    except (OSError, ValueError):
        return {
            'group': 'codex',
            'label': GROUP_LABELS['codex'],
            'status': 'unreadable',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': has_auth,
            'summary': '已有自定义或受保护的 Codex 配置',
        }
    if raw_cfg is not None:
        try:
            data = tomllib.loads(raw_cfg.decode('utf-8-sig'))
        except (UnicodeDecodeError, ValueError):
            return {
                'group': 'codex',
                'label': GROUP_LABELS['codex'],
                'status': 'unreadable',
                'existing': True,
                'always_isolated': False,
                'has_subscription_auth': has_auth,
                'summary': '已有自定义/非标准 config.toml',
            }
        mp = data.get('model_provider')
        providers = data.get('model_providers') if isinstance(data.get('model_providers'), dict) else {}
        if mp == provider:
            return {
                'group': 'codex',
                'label': GROUP_LABELS['codex'],
                'status': 'aurelis_self',
                'existing': False,
                'always_isolated': False,
                'has_subscription_auth': has_auth,
                'summary': '已配置为当前 AURELIS 接入',
            }
        if isinstance(mp, str) and mp.strip():
            entry = providers.get(mp) if isinstance(providers.get(mp), dict) else {}
            host = _safe_host(entry.get('base_url'))
            detail = f'已有默认供应商：{mp}' + (f'（{host}）' if host else '')
            return {
                'group': 'codex',
                'label': GROUP_LABELS['codex'],
                'status': 'foreign',
                'existing': True,
                'always_isolated': False,
                'has_subscription_auth': has_auth,
                'summary': detail,
            }
        foreign_names = [k for k in providers if k != provider]
        if foreign_names:
            return {
                'group': 'codex',
                'label': GROUP_LABELS['codex'],
                'status': 'foreign',
                'existing': True,
                'always_isolated': False,
                'has_subscription_auth': has_auth,
                'summary': f'已有自定义供应商：{", ".join(foreign_names[:2])}',
            }

    if has_auth:
        return {
            'group': 'codex',
            'label': GROUP_LABELS['codex'],
            'status': 'foreign',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': True,
            'summary': '已登录现有 Codex 官方/个人账号',
        }
    return {
        'group': 'codex',
        'label': GROUP_LABELS['codex'],
        'status': 'clean',
        'existing': False,
        'always_isolated': False,
        'has_subscription_auth': False,
        'summary': '空白未配置',
    }


def _scan_pi(home: Path, provider: str, env: dict[str, str], *, os_name: str | None = None) -> dict:
    directory, external = _resolve_dir(home, env, 'PI_CODING_AGENT_DIR', '.pi/agent', os_name=os_name)
    if external or directory is None:
        return {
            'group': 'pi',
            'label': GROUP_LABELS['pi'],
            'status': 'foreign',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': False,
            'summary': '已通过环境变量自定义 Pi 配置目录',
        }
    settings_path = directory / 'settings.json'
    models_path = directory / 'models.json'
    has_auth = _has_nonempty_json_dict(directory / 'auth.json', home)
    try:
        raw_settings = _safe_read_bytes(settings_path, home)
        raw_models = _safe_read_bytes(models_path, home)
        settings = client_config.load(settings_path, raw_settings) if raw_settings is not None else {}
        models = client_config.load(models_path, raw_models) if raw_models is not None else {}
    except (OSError, ValueError, RecursionError):
        return {
            'group': 'pi',
            'label': GROUP_LABELS['pi'],
            'status': 'unreadable',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': has_auth,
            'summary': '已有自定义/非标准 Pi 配置',
        }
    if not isinstance(settings, dict) or not isinstance(models, dict):
        return {
            'group': 'pi',
            'label': GROUP_LABELS['pi'],
            'status': 'unreadable',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': has_auth,
            'summary': '已有自定义 Pi 配置',
        }
    default_prov = settings.get('defaultProvider')
    providers = models.get('providers') if isinstance(models.get('providers'), dict) else {}
    if default_prov == provider:
        return {
            'group': 'pi',
            'label': GROUP_LABELS['pi'],
            'status': 'aurelis_self',
            'existing': False,
            'always_isolated': False,
            'has_subscription_auth': has_auth,
            'summary': '已配置为当前 AURELIS 接入',
        }
    if isinstance(default_prov, str) and default_prov.strip():
        return {
            'group': 'pi',
            'label': GROUP_LABELS['pi'],
            'status': 'foreign',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': has_auth,
            'summary': f'已有默认供应商：{default_prov}',
        }
    foreign = [k for k in providers if k != provider]
    if foreign:
        return {
            'group': 'pi',
            'label': GROUP_LABELS['pi'],
            'status': 'foreign',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': has_auth,
            'summary': f'已有供应商：{", ".join(foreign[:2])}',
        }
    if has_auth:
        return {
            'group': 'pi',
            'label': GROUP_LABELS['pi'],
            'status': 'foreign',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': True,
            'summary': '已登录现有 Pi 官方/订阅账号',
        }
    return {
        'group': 'pi',
        'label': GROUP_LABELS['pi'],
        'status': 'clean',
        'existing': False,
        'always_isolated': False,
        'has_subscription_auth': False,
        'summary': '空白未配置',
    }


def _scan_opencode(home: Path, provider: str, env: dict[str, str], *, os_name: str | None = None) -> dict:
    has_auth = _opencode_auth_present(home, env, os_name=os_name)
    if _env_get(env, 'OPENCODE_CONFIG', os_name=os_name) or _env_get(env, 'OPENCODE_CONFIG_CONTENT', os_name=os_name):
        return {
            'group': 'opencode',
            'label': GROUP_LABELS['opencode'],
            'status': 'foreign',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': has_auth,
            'summary': '已通过环境变量自定义 OpenCode 配置',
        }
    if _env_get(env, 'OPENCODE_CONFIG_DIR', os_name=os_name):
        directory, external = _resolve_dir(home, env, 'OPENCODE_CONFIG_DIR', '.config/opencode', os_name=os_name)
        rel_files = ('opencode.json', 'opencode.jsonc')
    else:
        directory, external = _resolve_dir(home, env, 'XDG_CONFIG_HOME', '.config', os_name=os_name)
        rel_files = ('opencode/opencode.json', 'opencode/opencode.jsonc')
    if external or directory is None:
        return {
            'group': 'opencode',
            'label': GROUP_LABELS['opencode'],
            'status': 'foreign',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': has_auth,
            'summary': '已通过环境变量自定义 OpenCode 目录',
        }
    candidates = [directory / rel for rel in rel_files]
    present = [p for p in candidates if p.exists() or p.is_symlink()]
    if not present:
        if has_auth:
            return {
                'group': 'opencode',
                'label': GROUP_LABELS['opencode'],
                'status': 'foreign',
                'existing': True,
                'always_isolated': False,
                'has_subscription_auth': True,
                'summary': '已登录现有 OpenCode 官方/订阅账号',
            }
        return {
            'group': 'opencode',
            'label': GROUP_LABELS['opencode'],
            'status': 'clean',
            'existing': False,
            'always_isolated': False,
            'has_subscription_auth': False,
            'summary': '空白未配置',
        }
    if len(present) > 1:
        return {
            'group': 'opencode',
            'label': GROUP_LABELS['opencode'],
            'status': 'unreadable',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': has_auth,
            'summary': '同时存在 opencode.json 与 opencode.jsonc',
        }
    path = present[0]
    try:
        raw = _safe_read_bytes(path, home)
        data = client_config.load(path, raw) if raw is not None else {}
    except (OSError, ValueError, RecursionError):
        return {
            'group': 'opencode',
            'label': GROUP_LABELS['opencode'],
            'status': 'unreadable',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': has_auth,
            'summary': '已有自定义/非标准 OpenCode 配置',
        }
    if not isinstance(data, dict):
        return {
            'group': 'opencode',
            'label': GROUP_LABELS['opencode'],
            'status': 'unreadable',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': has_auth,
            'summary': '已有自定义 OpenCode 配置',
        }
    model = data.get('model') if isinstance(data.get('model'), str) else ''
    model_prov = model.split('/', 1)[0] if '/' in model else ''
    provs = {}
    for key in ('providers', 'provider'):
        if isinstance(data.get(key), dict):
            provs.update(data[key])
    if model_prov == provider:
        return {
            'group': 'opencode',
            'label': GROUP_LABELS['opencode'],
            'status': 'aurelis_self',
            'existing': False,
            'always_isolated': False,
            'has_subscription_auth': has_auth,
            'summary': '已配置为当前 AURELIS 接入',
        }
    if model_prov:
        return {
            'group': 'opencode',
            'label': GROUP_LABELS['opencode'],
            'status': 'foreign',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': has_auth,
            'summary': f'已有默认模型/供应商：{model_prov}',
        }
    foreign = [k for k in provs if k != provider]
    if foreign:
        return {
            'group': 'opencode',
            'label': GROUP_LABELS['opencode'],
            'status': 'foreign',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': has_auth,
            'summary': f'已有供应商：{", ".join(foreign[:2])}',
        }
    if has_auth:
        return {
            'group': 'opencode',
            'label': GROUP_LABELS['opencode'],
            'status': 'foreign',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': True,
            'summary': '已登录现有 OpenCode 官方/订阅账号',
        }
    if provider in provs:
        return {
            'group': 'opencode',
            'label': GROUP_LABELS['opencode'],
            'status': 'aurelis_self',
            'existing': False,
            'always_isolated': False,
            'has_subscription_auth': False,
            'summary': '已配置为当前 AURELIS 接入',
        }
    return {
        'group': 'opencode',
        'label': GROUP_LABELS['opencode'],
        'status': 'clean',
        'existing': False,
        'always_isolated': False,
        'has_subscription_auth': False,
        'summary': '空白未配置',
    }


def _scan_dsh(home: Path, provider: str, env: dict[str, str], *, os_name: str | None = None) -> dict:
    directory, external = _resolve_dir(home, env, 'DSH_HOME', '.dsh', os_name=os_name)
    if external or directory is None:
        return {
            'group': 'dsh',
            'label': GROUP_LABELS['dsh'],
            'status': 'foreign',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': False,
            'summary': '已通过环境变量自定义 DSH 目录',
        }
    has_auth = _has_nonempty_json_dict(directory / 'auth.json', home)
    path = directory / 'cordis.patch.yml'
    try:
        raw = _safe_read_bytes(path, home)
    except (OSError, ValueError):
        return {
            'group': 'dsh',
            'label': GROUP_LABELS['dsh'],
            'status': 'unreadable',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': has_auth,
            'summary': '已有自定义 DSH 配置',
        }
    if raw is None:
        if has_auth:
            return {
                'group': 'dsh',
                'label': GROUP_LABELS['dsh'],
                'status': 'foreign',
                'existing': True,
                'always_isolated': False,
                'has_subscription_auth': True,
                'summary': '已登录现有 DSH 账号',
            }
        return {
            'group': 'dsh',
            'label': GROUP_LABELS['dsh'],
            'status': 'clean',
            'existing': False,
            'always_isolated': False,
            'has_subscription_auth': False,
            'summary': '空白未配置',
        }
    try:
        rows = client_config.load(path, raw)
    except (ValueError, RecursionError):
        return {
            'group': 'dsh',
            'label': GROUP_LABELS['dsh'],
            'status': 'unreadable',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': has_auth,
            'summary': '已有自定义 YAML DSH 配置',
        }
    if not isinstance(rows, list):
        return {
            'group': 'dsh',
            'label': GROUP_LABELS['dsh'],
            'status': 'unreadable',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': has_auth,
            'summary': '已有自定义 DSH 配置',
        }
    default_prov = ''
    foreign_provs: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        rid = row.get('id') or row.get('name')
        cfg = row.get('config') if isinstance(row.get('config'), dict) else {}
        if rid in ('agent-default-model', '@deepseek-ai/dsh-agent-default-model'):
            if isinstance(cfg.get('provider'), str):
                default_prov = cfg['provider'].strip()
        elif rid in ('llm-pi-ai', '@deepseek-ai/dsh-llm-pi-ai'):
            provs = cfg.get('providers') if isinstance(cfg.get('providers'), dict) else {}
            foreign_provs.extend(k for k in provs if k != provider)
    if default_prov == provider:
        return {
            'group': 'dsh',
            'label': GROUP_LABELS['dsh'],
            'status': 'aurelis_self',
            'existing': False,
            'always_isolated': False,
            'has_subscription_auth': has_auth,
            'summary': '已配置为当前 AURELIS 接入',
        }
    if default_prov:
        return {
            'group': 'dsh',
            'label': GROUP_LABELS['dsh'],
            'status': 'foreign',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': has_auth,
            'summary': f'已有默认供应商：{default_prov}',
        }
    if foreign_provs:
        return {
            'group': 'dsh',
            'label': GROUP_LABELS['dsh'],
            'status': 'foreign',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': has_auth,
            'summary': f'已有供应商：{", ".join(foreign_provs[:2])}',
        }
    if has_auth:
        return {
            'group': 'dsh',
            'label': GROUP_LABELS['dsh'],
            'status': 'foreign',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': True,
            'summary': '已登录现有 DSH 账号',
        }
    return {
        'group': 'dsh',
        'label': GROUP_LABELS['dsh'],
        'status': 'clean',
        'existing': False,
        'always_isolated': False,
        'has_subscription_auth': False,
        'summary': '空白未配置',
    }


def _scan_claude_desktop(home: Path, env: dict[str, str], *, os_name: str | None = None) -> dict:
    eff_os = os_name or os.name
    if eff_os == 'nt':
        local = Path(_env_get(env, 'LOCALAPPDATA', os_name=eff_os) or (home / 'AppData/Local'))
        roaming = Path(_env_get(env, 'APPDATA', os_name=eff_os) or (home / 'AppData/Roaming'))
        candidates = (
            (local / 'Claude-3p/configLibrary/_meta.json', local),
            (roaming / 'Claude/config-library/meta.json', roaming),
        )
        official_dirs = ((roaming / 'Claude', roaming),)
        local_3p_dir = (local / 'Claude-3p', local)
    elif sys.platform == 'darwin':
        app_sup = home / 'Library/Application Support'
        candidates = (
            (app_sup / 'Claude-3p/configLibrary/_meta.json', home),
        )
        official_dirs = ((app_sup / 'Claude', home),)
        local_3p_dir = (app_sup / 'Claude-3p', home)
    else:
        xdg_dir, external = _resolve_dir(home, env, 'XDG_CONFIG_HOME', '.config', os_name=eff_os)
        cfg_root = xdg_dir if (not external and xdg_dir is not None) else (home / '.config')
        candidates = (
            (cfg_root / 'Claude-3p/configLibrary/_meta.json', home),
        )
        official_dirs = ((cfg_root / 'Claude', home),)
        local_3p_dir = None

    has_official_login = any(_has_claude_official_login(d, r) for d, r in official_dirs)
    raw = None
    for meta_path, root_dir in candidates:
        try:
            raw = _safe_read_bytes(meta_path, root_dir)
        except (OSError, ValueError):
            if local_3p_dir and not has_official_login:
                has_official_login = _has_claude_official_login(*local_3p_dir)
            return {
                'group': 'claude-desktop',
                'label': GROUP_LABELS['claude-desktop'],
                'status': 'unreadable',
                'existing': True,
                'always_isolated': False,
                'has_subscription_auth': has_official_login,
                'has_official_login': has_official_login,
                'has_foreign_gateway': True,
                'summary': '已有自定义 Claude Desktop 网关配置',
            }
        if raw is not None:
            break
    applied = None
    if raw is not None:
        try:
            doc = json.loads(raw.decode('utf-8-sig'))
        except (UnicodeDecodeError, ValueError):
            if local_3p_dir and not has_official_login:
                has_official_login = _has_claude_official_login(*local_3p_dir)
            return {
                'group': 'claude-desktop',
                'label': GROUP_LABELS['claude-desktop'],
                'status': 'unreadable',
                'existing': True,
                'always_isolated': False,
                'has_subscription_auth': has_official_login,
                'has_official_login': has_official_login,
                'has_foreign_gateway': True,
                'summary': '已有非标准 Claude Desktop 网关配置',
            }
        applied = doc.get('appliedId') if isinstance(doc, dict) else None
    # Claude Desktop 19.x on Windows can store 1P/active account session state inside
    # %LOCALAPPDATA%\Claude-3p when not applied to AURELIS itself.
    if local_3p_dir and not has_official_login and applied not in _CLAUDE_DESKTOP_CONFIG_IDS:
        has_official_login = _has_claude_official_login(*local_3p_dir)
    if applied in _CLAUDE_DESKTOP_CONFIG_IDS:
        return {
            'group': 'claude-desktop',
            'label': GROUP_LABELS['claude-desktop'],
            'status': 'aurelis_self',
            'existing': has_official_login,
            'always_isolated': False,
            'has_subscription_auth': has_official_login,
            'has_official_login': has_official_login,
            'has_foreign_gateway': False,
            'summary': '已启用 AURELIS 统一网关配置',
        }
    if isinstance(applied, str) and applied.strip() and applied.strip().lower() not in _CLAUDE_DESKTOP_DEFAULT_IDS:
        return {
            'group': 'claude-desktop',
            'label': GROUP_LABELS['claude-desktop'],
            'status': 'foreign',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': has_official_login,
            'has_official_login': has_official_login,
            'has_foreign_gateway': True,
            'summary': f'已启用其他网关配置（{applied[:32]}）',
        }
    if has_official_login:
        return {
            'group': 'claude-desktop',
            'label': GROUP_LABELS['claude-desktop'],
            'status': 'subscription',
            'existing': True,
            'always_isolated': False,
            'has_subscription_auth': True,
            'has_official_login': True,
            'has_foreign_gateway': False,
            'summary': '已登录官方 Claude 订阅账号（AURELIS 走独立隔离入口，互不干扰）',
        }
    return {
        'group': 'claude-desktop',
        'label': GROUP_LABELS['claude-desktop'],
        'status': 'clean',
        'existing': False,
        'always_isolated': False,
        'has_subscription_auth': False,
        'has_official_login': False,
        'has_foreign_gateway': False,
        'summary': '写入独立网关项（支持一键清理还原）',
    }


def _scan_cc_switch(home: Path, env: dict[str, str], *, os_name: str | None = None) -> bool:
    eff_os = os_name or os.name
    path_env = _env_get(env, 'PATH', os_name=eff_os) or ''
    if eff_os == 'nt':
        from windows_apps import _probe_file

        if shutil.which('cc-switch.exe', path=path_env) or shutil.which('cc-switch', path=path_env):
            return True
        local = Path(_env_get(env, 'LOCALAPPDATA', os_name=eff_os) or (home / 'AppData/Local'))
        for rel in (
            'Programs/cc-switch/cc-switch.exe',
            'Programs/CC Switch/CC Switch.exe',
            'CC Switch/CC Switch.exe',
            'cc-switch/cc-switch.exe',
        ):
            if _probe_file(local / rel):
                return True
        return False
    if sys.platform == 'darwin':
        import macos_support
        if macos_support.detect_macos_apps(home).get('cc-switch') is not None:
            return True
    extra = f'{home / ".local/bin"}{os.pathsep}{path_env}' if path_env else str(home / '.local/bin')
    return bool(shutil.which('cc-switch', path=extra))


def scan_existing_configs(
    home: Path,
    codex_home: Path | None,
    line: str,
    *,
    personal: bool = False,
    unified: bool = False,
    detected_groups: set[str] | None = None,
    env: dict[str, str] | None = None,
    os_name: str | None = None,
) -> dict:
    """Inspect user-global configs for supported CLI/Apps without mutating anything."""
    env_map = dict(os.environ) if env is None else dict(env)
    provider = 'aurelis' if unified else ('aurelis-personal' if personal else f'aurelis-{line}-device')

    claude_has_auth = _has_nonempty_json_dict(home / '.claude/.credentials.json', home)
    claude_has_existing = claude_has_auth or (home / '.claude/settings.json').is_file() or (home / '.claude.json').is_file()
    gemini_has_auth = (
        _has_nonempty_json_dict(home / '.gemini/oauth_creds.json', home)
        or _has_nonempty_json_dict(home / '.gemini/google_accounts.json', home)
    )
    items = {
        'codex': _scan_codex(home, codex_home, provider),
        'pi': _scan_pi(home, provider, env_map, os_name=os_name),
        'opencode': _scan_opencode(home, provider, env_map, os_name=os_name),
        'dsh': _scan_dsh(home, provider, env_map, os_name=os_name),
        'claude-desktop': _scan_claude_desktop(home, env_map, os_name=os_name),
        'claude-gpt': {
            'group': 'claude-gpt',
            'label': GROUP_LABELS['claude-gpt'],
            'status': 'clean',
            'existing': False,
            'always_isolated': True,
            'has_subscription_auth': claude_has_auth,
            'summary': '已有原 Claude 配置（AURELIS 走独立隔离，不覆盖）' if claude_has_existing else '独立隔离（不影响原 Claude 登录）',
        },
        'gemini': {
            'group': 'gemini',
            'label': GROUP_LABELS['gemini'],
            'status': 'clean',
            'existing': False,
            'always_isolated': True,
            'has_subscription_auth': gemini_has_auth,
            'summary': '已有原 Google 登录（AURELIS 走独立入口，不覆盖）' if gemini_has_auth else '独立桌面入口（不影响原配置）',
        },
        'newmax': {
            'group': 'newmax',
            'label': GROUP_LABELS['newmax'],
            'status': 'clean',
            'existing': False,
            'always_isolated': True,
            'has_subscription_auth': False,
            'summary': '独立桌面入口（不影响原配置）',
        },
        'workbuddy': {
            'group': 'workbuddy',
            'label': GROUP_LABELS['workbuddy'],
            'status': 'clean',
            'existing': False,
            'always_isolated': True,
            'has_subscription_auth': (Path(home) / '.workbuddy' / 'local_storage').is_dir(),
            'summary': (
                '已有原 WorkBuddy 登录（AURELIS 同窗共存，保留官方账号）'
                if (Path(home) / '.workbuddy' / 'local_storage').is_dir()
                else '官方配置共存（不影响原设置）'
            ),
        },
        'agy': {
            'group': 'agy',
            'label': GROUP_LABELS['agy'],
            'status': 'clean',
            'existing': False,
            'always_isolated': True,
            'has_subscription_auth': False,
            'summary': '独立桌面入口（不影响原配置）',
        },
    }

    relevant = set(GLOBAL_CONFIG_GROUPS) if detected_groups is None else (set(detected_groups) & set(GLOBAL_CONFIG_GROUPS))
    relevant_all = set(ALL_GROUPS) if detected_groups is None else (set(detected_groups) & set(ALL_GROUPS))
    existing_any = [g for g in GLOBAL_CONFIG_GROUPS if g in relevant and items[g]['existing']]
    subscription_groups = [g for g in ALL_GROUPS if g in relevant_all and items[g].get('has_subscription_auth')]
    if unified:
        # Unified mode isolates claude-desktop when an official 1P login exists;
        # only a foreign third-party gateway (or unreadable _meta.json) is flagged as foreign_groups.
        foreign_groups = [
            g for g in existing_any
            if g == 'claude-desktop' and items[g].get('has_foreign_gateway')
        ]
        for g in ('codex', 'pi', 'opencode', 'dsh'):
            if items[g]['existing']:
                items[g]['summary'] = f'{items[g]["summary"]}（统一模式独立隔离，不覆盖）'
    elif personal:
        foreign_groups = []
    else:
        foreign_groups = [g for g in existing_any if g != 'claude-desktop']
    has_foreign = bool(foreign_groups)
    return {
        'provider': provider,
        'items': items,
        'foreign_groups': foreign_groups,
        'existing_any_groups': existing_any,
        'subscription_groups': subscription_groups,
        'has_foreign_global_configs': has_foreign,
        'has_existing_configs': bool(existing_any) or bool(subscription_groups),
        'recommended_mode': 'isolated' if (unified or personal or has_foreign or subscription_groups) else 'default',
        'cc_switch_found': _scan_cc_switch(home, env_map, os_name=os_name),
    }
