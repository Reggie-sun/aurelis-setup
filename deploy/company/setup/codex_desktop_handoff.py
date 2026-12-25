"""Installed Windows Codex subscription switch, scoped to an authorized installation."""
import hashlib
import importlib.util
import json
import os
import shutil
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import types
import zipfile

from configure import _directory
from fleet import guard

ASSETS = ('windows_live.py', 'windows_picker.py', 'picker_groups.js', 'adapter.py', 'history_store.py', 'history_pages.py', 'history_view.py', 'winshim.py')
BASE = re.compile(r'https://aurelisapi[.]com/(?:connect/[a-z][a-z0-9-]{0,27}/)?v1')
NAME = re.compile(r'AURELIS_(?:API_KEY|LINE_[A-Z][A-Z0-9_]{0,27}_DEVICE_KEY)')
MODEL = re.compile(r'[A-Za-z0-9@][A-Za-z0-9._@/:-]{0,159}')

def _load_winshim(folder):
    """Load the bundled DPAPI winshim helper without importing untrusted directories."""
    candidate = folder / 'winshim.py'
    if candidate.is_file() and not candidate.is_symlink():
        spec = importlib.util.spec_from_file_location('codex_handoff_winshim', candidate)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    archive = Path(getattr(__loader__, 'archive', ''))
    if str(archive) and zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as source:
            code = source.read('codex_handoff/winshim.py').decode('utf-8')
        module = types.ModuleType('codex_handoff_winshim')
        exec(compile(code, 'codex_handoff/winshim.py', 'exec'), module.__dict__)
        return module
    source = Path(__file__).resolve().parent.parent / 'codex_handoff' / 'winshim.py'
    spec = importlib.util.spec_from_file_location('codex_handoff_winshim', source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Store the credential inside the private account folder using DPAPI CurrentUser
# via codex_handoff/winshim.py. Never read/write HKCU\Environment and remove the
# temporary reader.cs source after compilation.
def _reader(folder, variable, key):
    folder = Path(folder)
    source = folder / 'reader.cs'
    try:
        winshim = _load_winshim(folder)
        return winshim.make_reader(folder, key)
    finally:
        source.unlink(missing_ok=True)


def _assets(folder, archive):
    # Keep profile validation bound to the install, and load code from the
    # same archive as this launcher, including a verified in-app update.
    archive = Path(getattr(__loader__, 'archive', archive))
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as source:
            for name in ASSETS:
                (folder / name).write_bytes(source.read('codex_handoff/' + name))
    else:
        source = Path(__file__).resolve().parent.parent / 'codex_handoff'
        for name in ASSETS:
            (folder / name).write_bytes((source / name).read_bytes())
    return archive


def try_launch(home, state, base, variable, key, models, *, profile=None):
    """Return false when the official profile is unavailable, leaving the native
    isolated launcher available. Fail only before opening a new preview."""
    if os.name != 'nt' or not zipfile.is_zipfile(state / 'setup.pyz'):
        return False
    if not BASE.fullmatch(base) or not NAME.fullmatch(variable) or not models or not all(
            isinstance(m, str) and MODEL.fullmatch(m) for m in models):
        return False
    try:
        import tomllib
        config = home / '.codex/config.toml'
        auth = home / '.codex/auth.json'
        if not auth.is_file():
            return False
        guard(auth)
        if auth.is_symlink():
            return False
        doc = json.loads(auth.read_text(encoding='utf-8-sig'))
        if not isinstance(doc, dict) or not isinstance(doc.get('tokens'), dict) or not doc['tokens']:
            return False
        del doc
        guard(config)
        cfg = tomllib.loads(config.read_text(encoding='utf-8-sig')) if config.is_file() else {}
        if (cfg.get('model_provider') not in (None, 'openai')
                or any(cfg.get(k) for k in ('profile', 'model_catalog_json', 'openai_base_url', 'chatgpt_base_url'))
                or set(cfg.get('model_providers', {})).intersection(('aurelis', 'openai'))):
            return False
        from codex_handoff_catalog import refresh_capabilities
        models, image_authorized = refresh_capabilities(base, variable, key, platform='windows')
        root = state / 'codex-switch'
        accounts = root / 'accounts'
        guard(accounts)
        _directory(accounts)
        folder = Path(tempfile.mkdtemp(dir=accounts, prefix='account-'))
        archive = state / 'setup.pyz'
        runtime = _assets(folder, archive)
        _reader(folder, variable, key)
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(
            ('HANDOFF_', 'CODEX_', 'OPENAI_', 'AURELIS_', 'CHATGPT_', 'PYTHON', 'NODE_OPTIONS', 'ELECTRON'))}
        env.update(HANDOFF_ROOT=str(root), HANDOFF_ACCOUNT=str(folder),
                   HANDOFF_MODELS=json.dumps(models, separators=(',', ':')), HANDOFF_BASE=base,
                   HANDOFF_MANAGED='1', HANDOFF_ARCHIVE=str(runtime),
                   HANDOFF_PROFILE=hashlib.sha256(key.encode()).hexdigest())
        if (models and image_authorized and profile
                and 'aurelis_image' not in cfg.get('mcp_servers', {})):
            from image_integration import IMAGE_GUIDE, managed_override
            override = managed_override(profile, archive, home, variable, folder / 'reader.exe',
                                        allow_missing=True, runtime=runtime)
            if override:
                env['HANDOFF_IMAGE_MCP'] = json.dumps(override, ensure_ascii=False)
                # Respect a developer policy already set in the official login profile.
                if 'developer_instructions' not in cfg:
                    env['HANDOFF_IMAGE_GUIDE'] = IMAGE_GUIDE
        # Compile the existing native shim and open the grouped renderer in a
        # separate Python process, so closing the setup window preserves the app.
        exe = Path(sys.executable).with_name('pythonw.exe')
        proc = subprocess.Popen([str(exe), '-E', '-s', str(folder / 'windows_live.py'), '--managed'],
                                env=env, cwd=home, creationflags=subprocess.CREATE_NO_WINDOW)
        deadline = time.monotonic() + 55
        while time.monotonic() < deadline:
            if (folder / 'started').is_file():
                return True
            if proc.poll() is not None:
                return False
            time.sleep(0.2)
        # The isolated process may already be showing an official sign-in
        # window. Avoid opening a second application on an ambiguous timeout.
        return True
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return False


def try_launch_isolated(state, env, directory):
    """Decorate only this API-only window using its established user-data path."""
    if os.name != 'nt' or not zipfile.is_zipfile(state / 'setup.pyz'):
        return False
    root = state / 'codex-switch' / 'isolated-bootstrap'
    try:
        guard(root)
        _directory(root)
        folder = Path(tempfile.mkdtemp(dir=root, prefix='session-'))
        # Reuse the existing isolated user's data directory and API configuration.
        # The helper carries the same process environment as the normal App launch.
        _assets(folder, state / 'setup.pyz')
        started = folder / 'started'
        child_env = {k: v for k, v in env.items() if not k.upper().startswith('HANDOFF_')}
        exe = Path(sys.executable).with_name('pythonw.exe')
        proc = subprocess.Popen([str(exe), '-E', '-s', str(folder / 'windows_picker.py'),
                                 '--isolated', str(started)],
                                env=child_env, cwd=directory, creationflags=subprocess.CREATE_NO_WINDOW)
        deadline = time.monotonic() + 80
        while time.monotonic() < deadline:
            if started.is_file():
                return True
            if started.with_name('grouping-delayed').is_file():
                _isolated_notice()
                return True
            if proc.poll() is not None:
                shutil.rmtree(folder, ignore_errors=True)
                _isolated_notice()
                return False
            time.sleep(0.2)
        # A slow start may already have opened the isolated app. Avoid another.
        _isolated_notice()
        return True
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
        _isolated_notice()
        return False



def _isolated_notice():
    try:
        from tkinter import messagebox
        messagebox.showwarning('AURELIS · Codex', '暂时无法显示分组菜单，仍可在独立窗口使用 AURELIS。请关闭旧的 AURELIS Codex 窗口后重试。')
    except Exception:
        pass
