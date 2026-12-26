"""Desktop setup for one quota source. Launchers use private client profiles."""
import base64
from functools import partial
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
try:
    import tomllib
except ModuleNotFoundError:
    import toml_compat
    tomllib = toml_compat.install()

import client_config
import client_scan
import coexist
import linux_apps
import linux_continue
import linux_profiles
import aurelis_image
from image_integration import MODEL as IMAGE_MODEL
import newmax_profile
import workbuddy_profile
from configure import ConfigError, _digest, _directory, _lock, _read, _replace
from engine import (
    HOST, EmptyModelCatalog, SetupError, UNIFIED_BASE, UNIFIED_KEY_ENV, UNIFIED_LINE,
    complete_listing, get_json, is_valid_key, line_features, prepare, prepare_unified, specification,
)
from fleet import Fleet, genai_ids, guard, key_hash
from repair import local_failure, scan_clients, expire_reports, saved_notice, write_report

AGY_DESKTOP = linux_profiles.ANTIGRAVITY_DESKTOP_CLIENT
DSH_WORKSPACE = ('在 DSH 网页左侧点「添加工作区」(Add workspace)，在弹窗里点路径旁的「编辑路径」(Edit path)，'
                 '填写项目的绝对路径，按回车，再点「打开」(Open)。'
                 '弹窗里的「主目录」(Home) 是 DSH 自己的文件夹，不是你的主目录。')
LABELS = {'newmax': 'NewMax', 'workbuddy': 'WorkBuddy', 'chatgpt': 'Codex App', 'codex': 'Codex CLI', 'pi': 'Pi CLI', 'pi-desktop': 'Pi Desktop',
          'opencode': 'OpenCode CLI', 'opencode-desktop': 'OpenCode Desktop',
          AGY_DESKTOP: 'Antigravity App',
          'claude-gpt': 'Claude Code · GPT', 'claude-desktop': 'Claude Desktop',
          'continue-gpt': 'Continue · GPT 专线', 'dsh': 'DeepSeek Harness', 'agy': 'Antigravity CLI', 'gemini': 'Gemini CLI'}
PYTHON = sys.executable
GUI = {'newmax', 'workbuddy', 'chatgpt', 'pi-desktop', 'opencode-desktop', AGY_DESKTOP, 'claude-desktop', linux_continue.CLIENT}
PROJECT_CLIENTS = LABELS.keys() - (GUI - {linux_continue.CLIENT})
PERSONAL_LINE = 'personal'

# System SONAMEs required by the x86-64 Pi Desktop AppImage pinned in linux_apps.
# libffmpeg and other libraries inside the image are supplied by AppRun.
PI_DESKTOP_SYSTEM_LIBRARIES = (
    'libnspr4.so', 'libnss3.so', 'libnssutil3.so', 'libsmime3.so', 'libatk-1.0.so.0',
    'libatk-bridge-2.0.so.0', 'libcups.so.2', 'libdbus-1.so.3', 'libcairo.so.2', 'libgtk-3.so.0',
    'libpango-1.0.so.0', 'libXcomposite.so.1', 'libXdamage.so.1', 'libXfixes.so.3',
    'libXrandr.so.2', 'libgbm.so.1', 'libxkbcommon.so.0', 'libasound.so.2', 'libatspi.so.0',
)
PI_DESKTOP_RUNTIME_HINT = '这台电脑缺少桌面运行组件，可先用 Pi CLI。补齐后点「重新检测」。'


def pi_desktop_missing_libraries(home, executable=None):
    """Check the managed AppImage against the native loader cache when it is authoritative."""
    if sys.platform == 'darwin':
        return ()
    managed = linux_apps.install_root(home) / 'pi-desktop/bin/pi-desktop'
    if executable is not None and Path(executable) != managed:
        return ()
    # A frozen Python wrapper may add its own library path. Neither that path nor
    # a custom user library path can be validated against the system loader cache.
    library_path = 'LD_LIBRARY_PATH_ORIG' if getattr(sys, 'frozen', False) else 'LD_LIBRARY_PATH'
    if os.environ.get(library_path):
        return ()
    tool = shutil.which('ldconfig', path='/usr/sbin:/usr/bin:/sbin:/bin')
    if not tool:
        return ()
    try:
        result = subprocess.run([tool, '-p'], env={'PATH': os.defpath, 'LC_ALL': 'C'},
                                capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return ()
    if result.returncode:
        return ()
    native = set(re.findall(r'^\s*(\S+)[ \t]+\([^\n]*\bx86-64\b[^\n]*\) => /', result.stdout, re.MULTILINE))
    if not native:
        return ()
    return tuple(library for library in PI_DESKTOP_SYSTEM_LIBRARIES if library not in native)


def show_pi_desktop_runtime_details(root, libraries):
    import tkinter as tk
    import app_center
    import ui_theme

    win = tk.Toplevel(root)
    win.title('Pi Desktop 缺少运行组件')
    win.transient(root)
    surface = ui_theme.PALETTE['surface']
    panel = tk.Frame(win, bg=surface, padx=20, pady=16)
    panel.pack(fill='both', expand=True)
    tk.Label(panel, text='请通过系统软件包管理器补齐下列组件，或将清单发给管理员。\n' + PI_DESKTOP_RUNTIME_HINT,
             bg=surface, justify='left', anchor='w', wraplength=380,
             font=ui_theme.font(10)).pack(fill='x', pady=(0, 8))
    names = '\n'.join(libraries)
    details = tk.Text(panel, width=44, height=min(8, len(libraries)), font=ui_theme.font(10, mono=True))
    details.insert('1.0', names)
    details.config(state='disabled')
    details.pack(fill='both', expand=True, pady=(0, 8))
    actions = tk.Frame(panel, bg=surface)
    actions.pack(fill='x')

    def copy():
        win.clipboard_clear()
        win.clipboard_append(names)
        copy_button.config(text='已复制组件清单')

    copy_button = ui_theme.make_button(actions, '复制组件清单', copy, variant='primary')
    copy_button.pack(side='left')
    ui_theme.make_button(actions, '打开安装说明',
        lambda: app_center.show_instructions(win, linux_apps.APPS['pi-desktop'].url)).pack(side='left', padx=6)
    ui_theme.make_button(actions, '关闭', win.destroy).pack(side='right')
    ui_theme.center_window(win, parent=root)
    return win


PERSONAL_KEY_FORMAT = re.compile(r'(?:sk-)?[A-Za-z0-9]{48}|ar-line-[a-f0-9]{64}')


def prepare_personal(line, credential, *, on_catalog=None):
    key = credential(linux_profiles.PERSONAL_KEY)
    if not key:
        raise SetupError('AUTH_REQUIRED')
    if not PERSONAL_KEY_FORMAT.fullmatch(key):
        raise SetupError('AUTH_DENIED')
    from model_catalog import parse_catalog
    catalog = get_json('/v1/models', key)
    rows = catalog.get('data')
    protocols = parse_catalog(rows)
    if not complete_listing(catalog, rows):
        raise SetupError('VERIFY_FAILED')
    ids = list(dict.fromkeys(model for models in protocols.values() for model in models))
    if not rows:
        raise EmptyModelCatalog()
    if not ids:
        raise SetupError('VERIFY_FAILED')
    if on_catalog:
        on_catalog(rows, protocols)
    # Codex uses only the Responses subset. Other clients share the same verified source.
    return specification(line, linux_profiles.PERSONAL_BASE, protocols['responses'] or ids, personal=True), ids


MODEL_CATALOG_HINT = (
    '如果找不到某个型号，请重新检测配置，并核对当前 Key 的可用模型和客户端所需协议。'
    '平台目录只供查询。'
)


def configured_model_groups(clients, blocked):
    """Group intact saved client profiles by their exact model list."""
    groups = {}
    for name, label in LABELS.items():
        if name in clients and name not in blocked:
            groups.setdefault(tuple(clients[name]['ids']), []).append(label)
    return groups


def executable_paths(home):
    bins = [home / '.local/bin', home / '.opencode/bin', home / '.bun/bin']
    if sys.platform == 'darwin':
        bins += [home / '.claude/local', home / '.npm-global/bin', home / '.volta/bin',
                 Path('/opt/homebrew/bin'), Path('/usr/local/bin')]
    bins += sorted(home.glob('.nvm/versions/node/*/bin'), reverse=True)
    bins += sorted(home.glob('.local/opt/deepseek-harness/*/node_modules/.bin'), reverse=True)
    bins += sorted(home.glob('.local/opt/aurelis-opencode/*/node_modules/@opencode/cli-linux-x64/bin'), reverse=True)
    if sys.platform == 'darwin':
        bins += sorted(home.glob('.local/opt/aurelis-opencode/*/node_modules/@opencode/cli-darwin-arm64/bin'), reverse=True)
        bins += sorted(home.glob('.local/opt/aurelis-opencode/*/node_modules/@opencode/cli-darwin-x64/bin'), reverse=True)
    return os.pathsep.join([str(p) for p in bins] + [s for s in os.get_exec_path() if s.startswith('/')]
                           + [str(p) for p in linux_apps.client_bins(home)])


def detect(home, *, legacy_editor=False):
    paths = executable_paths(home)
    commands = {'claude-gpt': 'claude', linux_continue.CLIENT: 'code'}
    found = {name: path for name in LABELS
             if name not in ('newmax', 'workbuddy', 'opencode-desktop', AGY_DESKTOP, 'claude-desktop')
             and (name != linux_continue.CLIENT or (legacy_editor and linux_continue.extension(home)))
             and (path := shutil.which(commands.get(name, name), path=paths))}
    if sys.platform == 'darwin':
        import macos_support
        mac_apps = macos_support.detect_macos_apps(home)
        for key in ('chatgpt', AGY_DESKTOP, 'claude-desktop', 'opencode-desktop', 'newmax', 'workbuddy', 'pi-desktop'):
            if key in mac_apps:
                found[key] = str(mac_apps[key])
        if legacy_editor and linux_continue.extension(home) and 'continue-gpt' in mac_apps:
            executable = linux_continue.editor_command(mac_apps['continue-gpt'])
            if executable:
                found[linux_continue.CLIENT] = executable
        return found
    desktop_app = linux_apps.OPENCODE_DESKTOP
    if all(p.is_file() and os.access(p, os.X_OK)
           for p in (desktop_app, desktop_app.parent / 'resources/opencode-cli')):
        found['opencode-desktop'] = str(desktop_app)
    if agy_app := linux_apps.antigravity_desktop(home):
        found[AGY_DESKTOP] = str(agy_app)
    if newmax_app := newmax_profile.find_linux(home):
        found['newmax'] = str(newmax_app)
    if workbuddy_app := workbuddy_profile.find_linux(home):
        found['workbuddy'] = str(workbuddy_app)
    if claude_app := linux_apps.claude_desktop(home):
        found['claude-desktop'] = str(claude_app)
    if linux_continue.CLIENT in found:
        executable = linux_continue.editor_command(found[linux_continue.CLIENT])
        if executable:
            found[linux_continue.CLIENT] = executable
        else:
            found.pop(linux_continue.CLIENT)
    return found


def cc_switch_environment(home):
    """Open CC Switch without a managed client's profile or device credentials."""
    env = dict(os.environ, HOME=str(home))
    device_variables = {
        name for name in env
        if name.startswith('AURELIS_LINE_') and name.endswith('_DEVICE_KEY')
    }
    credential_variables = device_variables | {linux_profiles.PERSONAL_KEY, UNIFIED_KEY_ENV}
    assistant_credentials = {env[name] for name in credential_variables if env.get(name)}
    private = {linux_continue.SECRET} | credential_variables
    directories = {
        'CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'DSH_HOME', 'PI_CODING_AGENT_DIR',
        'PI_DESKTOP_USER_DATA_DIR', 'OPENCODE_CONFIG', 'OPENCODE_CONFIG_DIR', 'GEMINI_CLI_HOME',
        'CONTINUE_GLOBAL_DIR',
    }
    if env.get('ANTHROPIC_AUTH_TOKEN') in assistant_credentials:
        private.update({'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL'})
    if env.get('GEMINI_API_KEY') in assistant_credentials:
        private.update({'GEMINI_API_KEY', 'GOOGLE_GEMINI_BASE_URL'})
    if env.get('AGY_LLM_GATEWAY_API_KEY') in assistant_credentials:
        private.update(name for name in env if name.startswith('AGY_LLM_GATEWAY_'))
    for name in list(env):
        if name in private:
            env.pop(name)
        elif name in directories or name.startswith('XDG_') and name != 'XDG_RUNTIME_DIR':
            # The user's own directories stay.
            path = Path(env[name])
            if not env[name] or any(path.is_relative_to(home / '.local/share' / folder) for folder in (
                    'aurelis-harness', 'aurelis-harness-personal', 'aurelis-codex-app')):
                env.pop(name)
    return env


def compatible_clients(commands, personal, features=(), *, unified=False):
    if unified:
        return commands.keys() & linux_profiles.CLIENT_PROTOCOLS
    if personal:
        return (commands.keys() & linux_profiles.CLIENT_PROTOCOLS) - {'newmax', 'workbuddy', linux_continue.CLIENT}
    return commands.keys() - ({'newmax', 'workbuddy', linux_continue.CLIENT, 'claude-gpt', 'claude-desktop',
                              'opencode-desktop', AGY_DESKTOP} - set(features))


def claude_desktop_policy_blocked():
    try:
        coexist.check_claude_policy('posix')
    except SetupError as exc:
        if exc.code != 'CLAUDE_MANAGED':
            raise
        return True
    return False


def effort_notice(app):
    change = getattr(app, 'codex_effort_fallback', None)
    if not change:
        return ''
    model, previous, current = change
    return f'Codex 的 {model} 不支持 {previous}，已改用该模型的默认推理强度 {current}。'


def missing_apps(commands, personal, features=(), *, unified=False):
    compatible = compatible_clients(linux_apps.APPS, personal, features, unified=unified)
    return [name for name in linux_apps.APPS if name not in commands and name in compatible]


def install_selected_clients(home, selected, personal, features=(), *, unified=False, progress=None):
    tasks = list(dict.fromkeys(selected))
    if not set(tasks) <= compatible_clients(linux_apps.APPS, personal, features, unified=unified):
        raise ValueError('客户端不适用于当前接入方式')
    failed = {}
    if 'pi-desktop' in tasks:
        found = detect(home)
        if unified and pi_desktop_missing_libraries(home, found.get('pi-desktop')):
            failed['pi-desktop'] = PI_DESKTOP_RUNTIME_HINT
            tasks.remove('pi-desktop')
        elif 'pi' not in found:
            tasks = ['pi'] + [name for name in tasks if name != 'pi']
    for index, name in enumerate(tasks, 1):
        if progress:
            progress(f'{index} / {len(tasks)} · {LABELS[name]}')
        try:
            found = detect(home)
            if name == 'pi-desktop' and 'pi' not in found:
                failed[name] = '需要先成功安装 Pi CLI。'
                continue
            if name not in found:
                linux_apps.install_client(home, name)
            if name not in detect(home):
                failed[name] = '安装后仍未检测到客户端。'
        except linux_apps.InstallError as exc:
            failed[name] = str(exc)
        except (OSError, ValueError, SetupError):
            failed[name] = '请检查安装目录和文件权限。'
    return failed


def desktop(home):
    tool = shutil.which('xdg-user-dir')
    if tool:
        result = subprocess.run([tool, 'DESKTOP'], capture_output=True, timeout=4)
        # A file name is bytes. Decode it like every other path, in any locale.
        path = Path(os.fsdecode(result.stdout.strip()))
        if result.returncode == 0 and path.is_absolute() and path.is_relative_to(home) and path != home:
            return path
    return home / 'Desktop'


def _safe_xdg_data_dir(home: Path) -> Path:
    """Return ~/.local/share, safely resolving a user-owned symlinked ~/.local or ~/.local/share."""
    default = home / '.local/share'
    if os.name == 'nt':
        return default
    try:
        guard(default / 'entry')
        return default
    except (ConfigError, OSError):
        pass
    uid = os.geteuid()
    local_dir = home / '.local'
    try:
        lst = local_dir.lstat()
        if stat.S_ISLNK(lst.st_mode) and lst.st_uid != uid:
            return default
    except FileNotFoundError:
        return default
    except OSError:
        return default
    try:
        dst = default.lstat()
        if stat.S_ISLNK(dst.st_mode):
            if dst.st_uid != uid:
                return default
            resolved = default.resolve(strict=True)
            rst = resolved.stat()
            if stat.S_ISDIR(rst.st_mode) and rst.st_uid == uid and not (rst.st_mode & 0o002):
                guard(resolved / 'entry')
                return resolved
            return default
    except FileNotFoundError:
        pass
    except (ConfigError, OSError):
        return default
    if stat.S_ISLNK(lst.st_mode):
        try:
            resolved_local = local_dir.resolve(strict=True)
            rst = resolved_local.stat()
            if stat.S_ISDIR(rst.st_mode) and rst.st_uid == uid and not (rst.st_mode & 0o002):
                cand = resolved_local / 'share'
                guard(cand / 'entry')
                return cand
        except (ConfigError, OSError):
            return default
    return default


def menu_directory(home):
    """Follow the session's data directory only while its entries can be managed safely."""
    if sys.platform == 'darwin':
        import macos_support
        return macos_support.managed_apps_dir(home)
    default = _safe_xdg_data_dir(home)
    data = Path(os.environ.get('XDG_DATA_HOME') or default)
    # Profiles and sandboxed terminals export a private directory the system menu never reads.
    private = (home / 'snap', home / '.var/app')
    if (data.is_relative_to(home) and not str(data).startswith(str(default / 'aurelis-'))
            and not any(data.is_relative_to(path) for path in private)):
        try:
            guard(data / 'applications/entry')
            return data / 'applications'
        except (OSError, ConfigError):
            pass
    return default / 'applications'


def _ensure_linux_brand_icon(archive, home=None):
    """Ensure the official AURELIS PNG icon exists on Linux and return the Icon= value."""
    sys_icon = Path('/usr/share/icons/hicolor/256x256/apps/aurelis-setup.png')
    if sys_icon.is_file():
        return 'aurelis-setup'
    data = None
    if archive is not None:
        try:
            import zipfile
            arc_path = Path(archive)
            if arc_path.is_file() and zipfile.is_zipfile(arc_path):
                with zipfile.ZipFile(arc_path) as zf:
                    if 'assets/aurelis.png' in zf.namelist():
                        raw = zf.read('assets/aurelis.png')
                        if raw[:8] == b'\x89PNG\r\n\x1a\n':
                            data = raw
        except (OSError, Exception):
            pass
    if data is None:
        try:
            local = Path(__file__).resolve().parent / 'assets' / 'aurelis.png'
            if local.is_file():
                raw = local.read_bytes()
                if raw[:8] == b'\x89PNG\r\n\x1a\n':
                    data = raw
        except OSError:
            pass
    if data is not None and home is not None:
        dst = Path(home) / '.local/share/icons/hicolor/256x256/apps/aurelis-setup.png'
        try:
            guard(dst)
            _directory(dst.parent)
            cur = _read(dst)
            if cur != data:
                _replace(dst, data, _digest(cur) if cur is not None else None, 0o644)
            return str(dst)
        except (ConfigError, OSError):
            pass
    return 'aurelis-setup'


def _resolve_macos_client_icns(info, fallback_icns=None):
    """Return target .app's .icns icon Path when available, else fallback_icns."""
    exe = info.get('executable') if isinstance(info, dict) else None
    if exe:
        try:
            import plistlib
            p = Path(exe)
            app_dir = next((par for par in (p, *p.parents) if par.suffix.lower() == '.app'), None)
            if app_dir is not None:
                plist_path = app_dir / 'Contents/Info.plist'
                if plist_path.is_file():
                    plist = plistlib.loads(plist_path.read_bytes())
                    icon_name = str(plist.get('CFBundleIconFile') or '').strip()
                    if icon_name:
                        if not icon_name.lower().endswith('.icns'):
                            icon_name += '.icns'
                        cand = app_dir / 'Contents/Resources' / icon_name
                        if cand.is_file():
                            return cand
        except (OSError, Exception):
            pass
    return fallback_icns


def entry(archive, title, action, terminal=False, *, icon=None):
    if any(c in str(archive) for c in '\r\n'):
        raise ValueError('Invalid launcher path')
    if sys.platform == 'darwin':
        import shlex
        parts = shlex.split(action)
        argv = [PYTHON, '-I', '-B', str(archive), *parts]
        if terminal:
            import macos_support
            return macos_support.command_script_bytes(argv, env={'PYTHONDONTWRITEBYTECODE': '1'})
        import shlex as _s
        return (
            '#!/bin/sh\nexport PYTHONDONTWRITEBYTECODE=1\nexec '
            + ' '.join(_s.quote(str(p)) for p in argv) + '\n'
        ).encode('utf-8')
    path = str(archive).replace('%', '%%')
    for char in ('\\', '"', '$', '`'):
        path = path.replace(char, '\\' + char)
    path = path.replace('\\', '\\\\')
    prefix = linux_apps.terminal_override() if terminal else None
    launcher = ' '.join([*(prefix or ()), PYTHON])
    icon_val = icon or 'aurelis-setup'
    return (f'[Desktop Entry]\nType=Application\nName={title}\nExec={launcher} -I "'.encode() + os.fsencode(path)
            + f'" {action}\nTerminal={str(terminal and not prefix).lower()}\n'
            f'Icon={icon_val}\nCategories=Development;\n'.encode())


class ProjectLaunchError(ValueError):
    pass


def project_directory(value):
    try:
        path = Path(value).expanduser().resolve(strict=True)
        if path.is_dir() and os.access(path, os.R_OK | os.X_OK):
            return path
    except (OSError, ValueError, RuntimeError):
        pass
    raise ProjectLaunchError('项目文件夹无法打开，请重新选择。')


def _bound_launcher_archive(app, fallback):
    """Prefer the line-bound setup.pyz copy so --launch resolves cleanly from universal GUI sessions."""
    archive = getattr(app, 'archive', None)
    if archive is not None and not archive.is_symlink() and archive.is_file():
        return archive.resolve()
    return Path(fallback).resolve()


def open_project_client(archive, name, project, *, unified=False):
    """Use the current CLI runtime after validating the saved launcher in menu_launcher."""
    if sys.platform == 'darwin':
        import macos_support
        folder = str(project_directory(project)) if project is not None else None
        mac_env = {'PYTHONDONTWRITEBYTECODE': '1'}
        if unified and name not in GUI:
            archive = Path(sys.argv[0]).resolve()
            argv = [PYTHON, '-I', '-B', str(archive), '--cli', '--source', UNIFIED_LINE, 'launch', name]
            if folder is not None:
                argv.extend(['--project', folder])
            macos_support.open_in_terminal(argv, cwd=folder or Path.home(), env=mac_env, title=f'AURELIS-{name}')
        elif name not in GUI:
            argv = [PYTHON, '-I', '-B', str(archive), '--launch', name]
            if folder is not None:
                argv.append(folder)
            macos_support.open_in_terminal(argv, cwd=folder or Path.home(), env=mac_env, title=f'AURELIS-{name}')
        else:
            argv = [PYTHON, '-I', '-B', str(archive), '--launch', name]
            if folder is not None:
                argv.append(folder)
            subprocess.Popen(argv, start_new_session=True, env={**os.environ, **mac_env},
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return
    if unified and name not in GUI:
        # An upgraded DEB can be newer than the saved copy. A universal
        # archive needs an explicit source, and CLI launch inherits cwd.
        archive = Path(sys.argv[0]).resolve()
        action = f'--cli --source {UNIFIED_LINE} launch {name} --project %f'
        if project is None:
            project = Path.home()
    else:
        action = '--launch ' + name + (' %f' if project is not None else '')
    folders = [str(project_directory(project))] if project is not None else []
    with tempfile.TemporaryDirectory(prefix='aurelis-project-') as directory:
        shortcut = Path(directory) / 'launch.desktop'
        shortcut.write_bytes(entry(archive, LABELS[name], action, name not in GUI))
        # An editor may inherit GIO's streams for the lifetime of its window.
        # Wait for dispatch, without waiting for the editor to close its pipes.
        subprocess.run(['gio', 'launch', str(shortcut), *folders], check=True, timeout=8,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class LinuxFleet(Fleet):
    windows_mode = False

    def __init__(self, home, line, route, *, local=False, personal=False, unified=False, features=None):
        if personal and (line != PERSONAL_LINE or route is not None or local or unified):
            raise SetupError('UNTRUSTED')
        if unified and (line != UNIFIED_LINE or route is not None or local):
            raise SetupError('UNTRUSTED')
        self.local = local
        self.personal = personal
        self.private_key = not local
        self.restoring = None
        self._app_center_selection = None
        self.route = route
        self.base = UNIFIED_BASE if (personal or unified) else f'https://{HOST}/connect/{route}/v1'
        self.features = {} if (personal or unified) else line_features(
            {} if features is None else {'features': features}, line, route)
        self.direct_claude_desktop = not (unified or personal or local) and route == line
        self.direct_newmax = self.direct_claude_desktop
        self.direct_workbuddy = self.direct_claude_desktop
        if self.direct_newmax:
            # Discover direct-line NewMax. Authenticated Responses grants gate configuration.
            self.features['newmax'] = True
        if self.direct_workbuddy:
            # Discover direct-line WorkBuddy. Authenticated Responses/Chat grants gate configuration.
            self.features['workbuddy'] = True
        if self.direct_claude_desktop:
            # Discovery only; authenticated Messages authorization gates profile creation.
            self.features['claude-desktop'] = True
        if not unified and not personal and linux_continue.supports_base(self.base):
            # Only keeps an editor entry from the earlier pilot working.
            self.features[linux_continue.CLIENT] = True
        self.menu = menu_directory(home)
        self.desktop = desktop(home)
        data_dir = _safe_xdg_data_dir(home)
        state = data_dir / ('aurelis-harness-personal' if personal else 'aurelis-harness')
        self.root = state / line / 'profiles'
        self.secret = state / line / ('api.key' if (personal or unified) else 'device.key')
        self.roster = state / line / 'clients.json'
        super().__init__(home, self.root / 'codex', state, line, unified=unified,
                         read_key=self.read_device, write_key=self.write_device)
        self.hub = self.hub_path()
        self.claude_desktop_isolated = False
        if personal:
            self.name = linux_profiles.PERSONAL_KEY

    @property
    def quota_label(self):
        if self.unified:
            return '统一接入'
        return '个人额度' if self.personal else f'企业专线 · {self.line}'

    @property
    def payment_label(self):
        if self.unified:
            return '额度来源与付款方由 AURELIS 网站当前设置决定，切换后无需重新配置客户端。'
        return ('付款方：本人的个人账户。' if self.personal else
                '用量归入当前企业专线，付款方按团队合同确认。')

    @property
    def key_source(self):
        if self.unified:
            return '请输入你的 AURELIS Key（个人 Key 或企业 Key 均适用）。这不是官网密码。'
        return ('请输入你的个人 API Key，可在 AURELIS 的 API Key 页面创建和查看。这不是官网密码。' if self.personal else
                '请输入贵司管理员提供的企业设备 Key。这不是官网密码，也不是个人 API Key。')

    @property
    def key_url(self):
        if self.unified:
            return f'https://{HOST}/keys'
        return f'https://{HOST}/keys' if self.personal else self.access_url

    @property
    def access_url(self):
        if self.unified:
            return f'https://{HOST}/access'
        view = 'source=personal' if self.personal else f'line={self.line}'
        return f'https://{HOST}/access?{view}'

    @property
    def usage_url(self):
        # The team portal evaluates the signed-in member's permissions
        # before presenting usage, invitations, devices and management.
        if self.unified:
            return f'https://{HOST}/usage-logs'
        return f'https://{HOST}/usage-logs' if self.personal else self.access_url

    def hub_path(self):
        if sys.platform == 'darwin':
            return self.menu / ('AURELIS.command' if self.unified else (
                'AURELIS-Personal.command' if self.personal else f'AURELIS-{self.line}.command'))
        if self.unified:
            return self.desktop / 'AURELIS.desktop'
        return self.desktop / ('AURELIS.Personal.desktop' if self.personal else f'AURELIS-{self.line}.desktop')

    def cleanup_path(self):
        if sys.platform == 'darwin':
            return self.menu / ('AURELIS-cleanup.command' if self.unified else (
                'AURELIS-Personal-cleanup.command' if self.personal else f'AURELIS-{self.line}-cleanup.command'))
        if self.unified:
            return self.desktop / 'AURELIS-cleanup.desktop'
        if self.personal:
            return self.desktop / 'AURELIS.Personal.Cleanup.desktop'
        return self.desktop / f'AURELIS-{self.line}-cleanup.desktop'

    def cleanup_entry(self):
        if self.unified:
            return entry(self.archive, 'AURELIS 一键清理', '--cleanup')
        title = '个人额度' if self.personal else self.line
        return entry(self.archive, f'AURELIS 一键清理 · {title}', '--cleanup')

    def menu_path(self, name):
        if sys.platform == 'darwin':
            suffix = '.command'
            if self.unified:
                return self.menu / f'aurelis-harness-{name}{suffix}'
            if self.personal:
                return self.menu / f'aurelis.personal-harness-{name}{suffix}'
            return self.menu / f'aurelis-{self.line}-harness-{name}{suffix}'
        if self.unified:
            return self.menu / f'aurelis-harness-{name}.desktop'
        if self.personal:
            return self.menu / f'aurelis.personal-harness-{name}.desktop'
        return self.menu / f'aurelis-{self.line}-harness-{name}.desktop'

    def targets(self):
        paths = {self.archive, self.link, self.hub, self.roster, self.codex / 'config.toml',
                 self.menu_path('cleanup'), *[self.menu_path(name) for name in LABELS],
                 *linux_profiles.targets(self.root)}
        if self.unified:
            paths |= coexist.native_targets(self.home, self.home / '.codex', self.state, os_name='posix')
            paths.update(coexist.linux_claude_desktop_global_paths(self.home))
        return paths

    def icons(self):
        return {self.cleanup_path(), self.hub_path(), *(self.menu_path(name) for name in ('cleanup', *LABELS))}

    def icon(self, path):
        """The menu and desktop folders follow XDG_DATA_HOME, XDG_CONFIG_HOME and the language of the session."""
        usual = super().icon(path)
        menu_ok = (path.parent == self.menu) if sys.platform == 'darwin' else (path.parent.name == 'applications')
        if usual and path.is_relative_to(self.home) and (
                usual.parent != self.menu or menu_ok):
            return usual
        return None

    def ours(self, raw):
        if sys.platform == 'darwin':
            return raw is None or os.fsencode(str(self.archive)) in raw or str(self.archive).encode() in raw
        # Every icon of this line starts the same archive.
        start = self.cleanup_entry().partition(b' -I ')[2].partition(b' --cleanup')[0]
        return raw is None or start in raw

    def leftover(self, path, raw):
        # The user changed how this menu entry starts our archive, so cleanup left it.
        return path.parent == self.menu and self.archive.name.encode() in raw

    def locate(self, files):
        super().locate(files)
        self.hub = self.names[self.hub_path()]

    def read_device(self, name):
        guard(self.secret)
        raw = _read(self.secret)
        if raw is not None:
            if self.local:
                raise SetupError('CONFIG_CONFLICT')
            if self.secret.stat().st_mode & 0o077:
                raise SetupError('CONFIG_CONFLICT')
            return raw.decode()
        if self.local:
            path = self.home / '.local/share/aurelis-codex-app' / (self.line + '-device') / 'codex/config.toml'
            guard(path)
            raw = _read(path)
            if raw and not path.stat().st_mode & 0o077:
                cfg = tomllib.loads(raw.decode('utf-8-sig'))
                item = cfg.get('model_providers', {}).get(f'aurelis-{self.line}-device', {})
                if item.get('base_url') == self.base:
                    return item.get('experimental_bearer_token')
        return None

    def write_device(self, name, value, expected=None):
        if self.local:
            raise SetupError('CONFIG_CONFLICT')
        guard(self.secret)
        if _digest(_read(self.secret)) != expected:
            raise SetupError('CONFIG_CONFLICT')
        if value is None:
            self.secret.unlink(missing_ok=True)
        else:
            _replace(self.secret, value.encode(), expected)

    def config_files(self, name):
        """The files which hold this client's connection."""
        if name in ('codex', 'chatgpt'):
            return (self.codex / 'config.toml',)
        return linux_profiles._files(self.root)['pi' if name == 'pi-desktop' else name]

    def _changed_file(self, name, files, ids=None):
        """Return a file whose managed fields no longer match. Other user content is not checked."""
        if name == 'claude-desktop':
            iso_cfg, iso_meta, helper = linux_profiles.claude_desktop_files(self.root)
            gateway_base = self.base.removesuffix('/v1')
            for path in (iso_cfg, iso_meta, helper):
                if str(path) not in files:
                    if ids is not None:
                        return path
                    continue
                try:
                    guard(path)
                    raw = _read(path)
                    if raw is None or _digest(raw) != files[str(path)].get('after_hash'):
                        return path
                    if path == iso_cfg:
                        doc = json.loads(raw.decode('utf-8-sig'))
                        if (not isinstance(doc, dict)
                                or doc.get('inferenceProvider') != 'gateway'
                                or doc.get('inferenceGatewayBaseUrl') != gateway_base
                                or doc.get('inferenceCredentialHelper') != str(helper)
                                or doc.get('inferenceCredentialKind') != 'helper-script'
                                or doc.get('modelDiscoveryEnabled') is not False
                                or not isinstance(doc.get('inferenceModels'), list)
                                or not all(isinstance(model, dict) and isinstance(model.get('name'), str)
                                           for model in doc['inferenceModels'])
                                or (ids is not None and [model['name'] for model in doc['inferenceModels']] != ids)):
                            return path
                    elif path == iso_meta:
                        doc = json.loads(raw.decode('utf-8-sig'))
                        if (not isinstance(doc, dict)
                                or doc.get('appliedId') != coexist.CLAUDE_DESKTOP_CONFIG_ID
                                or not isinstance(doc.get('entries'), list)
                                or sum(isinstance(item, dict)
                                       and item.get('id') == coexist.CLAUDE_DESKTOP_CONFIG_ID
                                       for item in doc['entries']) != 1):
                            return path
                    elif not os.access(path, os.X_OK):
                        return path
                except (ConfigError, OSError, UnicodeDecodeError, ValueError, TypeError):
                    return path
            return None
        managed = [path for path in self.config_files(name) if str(path) in files]
        for path in self.config_files(name):
            try:
                guard(path)
                raw = _read(path)
                if path not in managed:
                    # Two alternative files have client-dependent precedence.
                    if raw is not None and managed and name in ('opencode', 'opencode-desktop'):
                        return path
                elif raw is not None:
                    client_config.check(path, raw, self.provider, self.base, self.name, ids)
                elif ids is not None:
                    return path
            except (ConfigError, OSError, ValueError):
                return path
        if name == 'opencode-desktop' and self.service_changed:
            return linux_profiles.desktop_service(self.root)
        return None

    def authorized(self, files):
        if self.restoring in self.commands:
            paths = list(self.config_files(self.restoring))
            if self.restoring == 'opencode-desktop' and self.service_changed:
                paths.append(linux_profiles.desktop_service(self.root))
                self.service_changed = False
            for path in paths:
                if os.path.lexists(path):
                    # What remains has none of our fields, so the normal plan adds them again.
                    self.reset_file(path, files)
        self.blocked = {name: path for name in self.commands
                        if not self.reset.intersection(self.config_files(name))
                        and (path := self._changed_file(name, files))}

    def replaceable(self, paths, files):
        """These profiles belong to this line. Text left from an earlier setup may also be replaced."""
        return all(path in self.reset or str(path) not in files for path in paths)

    def _unified_client_models(self, name):
        protocols = self.personal_protocols or {}
        if name == linux_continue.CLIENT:
            return [linux_continue.MODEL] if linux_continue.MODEL in protocols.get('chat', ()) else []
        if name in ('pi', 'pi-desktop'):
            return list(protocols.get('responses') or protocols.get('chat') or ())
        if name in ('opencode', 'opencode-desktop'):
            return list(protocols.get('chat') or protocols.get('responses') or ())
        if name == 'workbuddy':
            return list(dict.fromkeys([*(protocols.get('responses') or ()), *(protocols.get('chat') or ())]))
        proto = linux_profiles.CLIENT_PROTOCOLS.get(name)
        return list(protocols.get(proto, ())) if proto else []

    def unified_context_ready(self, context):
        self.message_catalog = list(context.rows)
        self.commands = {name: exe for name, exe in self.commands.items()
                         if self._unified_client_models(name)}
        self.features = {}
        if context.models_for('messages'):
            self.features['claude-gpt'] = tuple(context.models_for('messages'))
        if context.models_for('genai'):
            self.features[AGY_DESKTOP] = tuple(context.models_for('genai'))
        if context.models_for('responses'):
            self.features['pi-effort'] = tuple(context.models_for('responses'))

    def personal_catalog_ready(self, rows):
        self.message_catalog = rows
        # Installable software and the models usable with this Key are different lists.
        self.commands = {name: exe for name, exe in self.commands.items()
                         if self.personal_protocols[linux_profiles.CLIENT_PROTOCOLS[name]]}
        self.features = {'claude-gpt': tuple(self.personal_protocols['messages'])}
        if self.personal_protocols['genai']:
            self.features[AGY_DESKTOP] = tuple(self.personal_protocols['genai'][:1])

    def detect_clients(self):
        # A new installation never discovers or offers optional IDE extensions.
        legacy = (not self.unified and linux_continue.CLIENT in self.features and self.manifest.is_file()
                  and self.roster.is_file()
                  and self.menu_path(linux_continue.CLIENT).name.encode() in self.manifest.read_bytes())
        pilot = self.unified and linux_continue.managed_pilot(self.state.parent, self.menu)
        return detect(self.home, legacy_editor=True) if legacy or pilot else detect(self.home)

    def setup(self, merge, supplied=None, *, restore=None, selected_clients=None, progress=None, discovered=None,
              preserve_unselected=False):
        """Configure installed clients. Restore also rewrites one client's changed file."""
        detected = discovered if discovered is not None else self.detect_clients()
        allowed = compatible_clients(detected, self.personal, self.features, unified=self.unified)
        self.commands = {k: v for k, v in detected.items() if k in allowed}
        if selected_clients is not None:
            chosen = set(selected_clients)
            self.commands = {k: v for k, v in self.commands.items() if k in chosen}
        if restore and restore not in self.commands:
            if restore in ('newmax', 'workbuddy'):
                raise SetupError('CLIENT_MISSING')
            # Another installed client can use the same file.
            restore = next((name for name in self.commands if self.config_files(name) == self.config_files(restore)), None)
            if restore is None:
                raise SetupError('CLIENT_MISSING')
        self.restoring = restore
        self._app_center_selection = (chosen & LABELS.keys()
                                      if self.unified and preserve_unselected and selected_clients is not None
                                      else None)
        if not self.commands:
            raise SetupError('CLIENT_MISSING')
        if self.local and not self.read_device(self.name):
            raise SetupError('AUTH_DENIED')
        self.message_catalog = []
        self.desktop_message_catalog = []
        self.newmax_response_ids = []
        self.personal_protocols = None
        self.access_context = None

        def source(line, route, credential):
            if self.unified:
                if progress is not None:
                    progress('authorize', '正在核验授权与可用模型')
                _, spec, ids = prepare_unified(credential, fetch=get_json, on_context=self._unified_context)
                if progress is not None:
                    progress('configure', '正在为已安装应用写入接入设置')
                return spec, ids
            if self.personal:
                return prepare_personal(line, credential, on_catalog=self._personal_catalog)
            capture = {'on_models': self.message_catalog.extend} if (
                {'claude-gpt', linux_continue.CLIENT, 'chatgpt', 'codex', 'workbuddy'} & self.commands.keys()
                or (self.direct_newmax and 'newmax' in self.commands)
            ) else {}
            if (self.direct_newmax and 'newmax' in self.commands) or (self.direct_workbuddy and 'workbuddy' in self.commands):
                capture['on_responses'] = self.newmax_response_ids.extend
            if self.direct_claude_desktop and 'claude-desktop' in self.commands:
                capture['on_messages'] = self.desktop_message_catalog.extend
            return prepare(line, route, credential=credential, platform='local' if self.local else 'linux', **capture)
        try:
            if progress is not None:
                progress('protect', '正在检查现有设置和受管配置')
            ready, skipped = self.run(merge=merge, route=self.route, supplied=supplied, source=source,
                                      retire_on_empty=(None if self.local or self._app_center_selection is not None
                                                       else self.retire_clients),
                                      codex_found=bool({'codex', 'chatgpt'} & self.commands.keys()))
        except SetupError as exc:
            if exc.code == 'CLIENT_MISSING' and self.personal_protocols is not None and not self.commands:
                raise SetupError('CLIENT_PROTOCOL_MISMATCH') from None
            raise
        if self.personal_protocols is not None and not self.commands:
            # A refresh may first withdraw previously managed launch entries.
            raise SetupError('CLIENT_PROTOCOL_MISMATCH')
        ready, skipped = ([label for label in labels if label != 'Codex'] for labels in (ready, skipped))
        if ready:
            if progress is not None:
                progress('verify', '正在核对客户端入口与配置')
            # Only clients which pass the check made before every launch are reported as ready.
            blocked = self.blocked
            self.clients()
            unusable = [LABELS[name] for name in self.blocked
                        if self._app_center_selection is None or name in self._app_center_selection]
            ready = [label for label in ready if label not in unusable]
            skipped += [label for label in unusable if label not in skipped]
            self.blocked = blocked | self.blocked
            for path in (self.hub, self.link):
                path.chmod(0o700)
                if sys.platform != 'darwin' and shutil.which('gio'):
                    subprocess.run(['gio', 'set', str(path), 'metadata::trusted', 'true'],
                                   capture_output=True, timeout=5)
            if sys.platform == 'darwin':
                for cmd_path in (self.menu_path('cleanup'), *(self.menu_path(n) for n in LABELS)):
                    if cmd_path.is_file():
                        cmd_path.chmod(0o700)
            try:
                saved_clients = json.loads(_read(self.roster)) if self.roster.is_file() else {}
            except (ConfigError, OSError, ValueError, TypeError):
                saved_clients = {}
            if isinstance(saved_clients, dict):
                self._sync_desktop_harness_shortcuts(saved_clients)
        if self._app_center_selection is not None:
            skipped += [LABELS[name] for name in sorted(self._app_center_selection - self.commands.keys())
                        if LABELS[name] not in skipped]
        return ready, skipped

    def _sync_desktop_harness_shortcuts(self, clients: dict) -> None:
        """Create managed Desktop shortcuts (.desktop on Linux, .app bundles on macOS) for adapted Harnesses."""
        try:
            _directory(self.desktop)
        except (ConfigError, OSError):
            return
        prev = self._load_desktop_shortcuts()
        new_map: dict[str, str] = {}
        suffix_label = 'AURELIS' if self.unified else f'AURELIS {self.line}'
        if sys.platform == 'darwin':
            import macos_support
            icon_cand = self.archive.parent / 'aurelis.icns'
            icon_icns = icon_cand if icon_cand.is_file() else None
            for name in sorted(clients):
                if name not in LABELS:
                    continue
                bundle = self.desktop / f'{LABELS[name]} · {suffix_label}.app'
                try:
                    guard(bundle)
                    if bundle.exists() and str(bundle) not in prev:
                        continue
                    launcher = bundle / 'Contents/MacOS/launcher'
                    if bundle.is_dir() and str(bundle) in prev:
                        if bundle.is_symlink() or not launcher.is_file() or _digest(launcher.read_bytes()) != prev[str(bundle)]:
                            continue
                    sha = macos_support.write_app_bundle_launcher(
                        bundle,
                        title=f'{LABELS[name]} · {suffix_label}',
                        bundle_id=f'com.aurelisapi.harness.{self.line}.{name}',
                        exec_argv=[PYTHON, '-I', '-B', str(self.archive), '--launch', name],
                        icon_icns=_resolve_macos_client_icns(clients.get(name), icon_icns),
                        terminal=(name not in GUI),
                    )
                    new_map[str(bundle)] = sha
                except (ConfigError, OSError):
                    continue
            for old_str, old_hash in prev.items():
                if old_str in new_map:
                    continue
                old_path = Path(old_str)
                try:
                    launcher = old_path / 'Contents/MacOS/launcher'
                    if (old_path.suffix.lower() == '.app' and not old_path.is_symlink()
                            and old_path.is_dir() and launcher.is_file() and not launcher.is_symlink()
                            and _digest(launcher.read_bytes()) == old_hash):
                        macos_support.remove_app_bundle(old_path)
                except OSError:
                    continue
        else:
            brand_icon = _ensure_linux_brand_icon(self.archive, self.home)
            for name in sorted(clients):
                if name not in LABELS:
                    continue
                dst = self.desktop / f'{LABELS[name]} · {suffix_label}.desktop'
                raw = entry(self.archive, f'{LABELS[name]} · AURELIS {self.quota_label}', '--launch ' + name, name not in GUI, icon=brand_icon)
                want_hash = _digest(raw)
                try:
                    guard(dst)
                    cur = _read(dst)
                    cur_hash = _digest(cur) if cur is not None else None
                    if cur is not None and cur_hash not in (prev.get(str(dst)), want_hash):
                        continue
                    if cur != raw:
                        _replace(dst, raw, cur_hash, 0o700)
                    else:
                        dst.chmod(0o700)
                    if shutil.which('gio'):
                        subprocess.run(['gio', 'set', str(dst), 'metadata::trusted', 'true'],
                                       capture_output=True, timeout=5)
                    new_map[str(dst)] = want_hash
                except (ConfigError, OSError, subprocess.SubprocessError):
                    continue
            for old_str, old_hash in prev.items():
                if old_str in new_map:
                    continue
                old_path = Path(old_str)
                try:
                    guard(old_path)
                    cur = _read(old_path)
                    if cur is not None and _digest(cur) == old_hash:
                        old_path.unlink(missing_ok=True)
                except (ConfigError, OSError):
                    continue
        self._save_desktop_shortcuts(new_map)

    def _leave_other_lines(self, files):
        """Every line has its own client files here."""

    _forget_removed_lines = _leave_other_lines

    def _recover_other_lines(self):
        """Other Linux lines have no shared files to recover."""

    def upgrade(self, prior, raw):
        """Give Pi its own retry default back. A value which the user sets later stays."""
        if self.personal or self.unified or prior.get('native_retry'):
            return raw
        if raw is not None:
            path = self.config_files('pi')[1]
            try:
                guard(path)
                current, record = _read(path), prior['files'].get(str(path))
                if record and current is not None:
                    before = None if record['before'] is None else base64.b64decode(record['before'], validate=True)
                    kept = client_config.without_earlier_retry(path, current, before)
                    if kept != current:
                        _replace(path, kept, _digest(current))
            except (ConfigError, OSError, ValueError, RecursionError):
                # This file needs attention first. Other clients are not affected.
                return raw
        prior['native_retry'] = True
        if raw is None:
            return None
        document = json.dumps(prior).encode()
        _replace(self.manifest, document, _digest(raw))
        return document

    def installed_files(self, files):
        for path in () if (self.personal or self.unified) else self.config_files('claude-gpt'):
            if str(path) in files:
                self.complete(path, self.base)
        super().installed_files(files)
        self.service_changed = False
        try:
            self._check_opencode_service(files)
        except (ConfigError, OSError, SetupError, ValueError):
            # Only OpenCode Desktop uses this address.
            self.service_changed = True

    def _check_opencode_service(self, files):
        # OpenCode adds its own local service setting on first use. The file
        # belongs to OpenCode from that point on. Never back it up or overwrite it.
        service = linux_profiles.desktop_service(self.root)
        record = files.get(str(service))
        roster_record = files.get(str(self.roster))
        if not roster_record:
            return
        raw = _read(self.roster)
        if not raw or _digest(raw) != roster_record['after_hash']:
            return
        clients = json.loads(raw)
        if not isinstance(clients, dict) or not isinstance(clients.get('opencode-desktop', {}), dict):
            raise SetupError('CONFIG_CONFLICT')
        expected = clients.get('opencode-desktop', {}).get('service_port')
        if not record and expected is None:
            return
        port, native = linux_profiles.desktop_service_info(self.root)
        if port is None and record and record['before'] is None:
            # A previous cleanup can already have removed the bootstrap file.
            return
        if expected is not None and port != expected:
            raise SetupError('CONFIG_CONFLICT')
        if record:
            if record['before'] is not None or record['after_hash'] != _digest(linux_profiles.desktop_bootstrap(port)):
                raise SetupError('CONFIG_CONFLICT')
            if native:
                del files[str(service)]

    def retire_clients(self, prior):
        if str(self.roster) not in prior['files']:
            raise SetupError('VERIFY_FAILED')
        changes = {self.roster: b'{}'}
        for name in LABELS:
            path = self.menu_path(name)
            if str(path) in prior['files']:
                changes[path] = entry(self.archive, LABELS[name], '--menu') + b'Hidden=true\n'
        return [('AURELIS', changes)]

    def extra_plans(self, base, ids, route, key, before, prior):
        if base != self.base:
            raise SetupError('UNTRUSTED')
        gen_clients = {'agy', 'gemini', AGY_DESKTOP}
        gen = self.personal_protocols['genai'] if (self.personal or self.unified) else []
        active = {}
        if str(self.roster) in prior['files']:
            try:
                roster = before.get(self.roster)
                if self._app_center_selection is not None and (
                        roster is None or _digest(roster) != prior['files'][str(self.roster)]['after_hash']):
                    raise SetupError('CONFIG_CONFLICT')
                active = json.loads(roster or b'{}')
                active = {name: item for name, item in active.items() if item['executable'] and item['ids']}
            except (ValueError, AttributeError, KeyError, TypeError):
                if self._app_center_selection is not None:
                    raise SetupError('CONFIG_CONFLICT') from None
                # Refresh rebuilds a damaged list, and treats every optional route as in use.
                active = dict.fromkeys(gen_clients)
        if not self.personal and not self.unified and gen_clients & self.commands.keys():
            # A transient directory failure must not look like an empty model list on refresh.
            gen = genai_ids(route, key, ids, require_complete=bool(gen_clients & active.keys()))

        def client_models(name):
            if self.unified:
                return self._unified_client_models(name)
            if self.personal:
                return self.personal_protocols[linux_profiles.CLIENT_PROTOCOLS[name]]
            if name == 'newmax' and self.direct_newmax:
                return self.newmax_response_ids
            if name == 'workbuddy' and self.direct_workbuddy:
                return self.newmax_response_ids
            if name == 'claude-desktop' and self.direct_claude_desktop:
                return [row['id'] for row in self.desktop_message_catalog]
            return gen if name in gen_clients else ids

        self.claude_desktop_isolated = False
        inputs = self.commands.copy()
        if 'pi-desktop' in inputs:
            inputs.setdefault('pi', inputs['pi-desktop'])
        settings = {}
        for name, executable in inputs.items():
            if name in ('codex', 'chatgpt', 'claude-gpt', 'claude-desktop', linux_continue.CLIENT, 'pi-desktop'):
                continue
            selected = client_models(name)
            if not selected:
                continue

            def build():
                settings.pop(name, None)
                settings.update(linux_profiles.plan(
                    self.root, base, selected, self.name, self.line, {name: executable}, gen, self.features,
                    unified=self.unified, protocols=(
                        {'responses': self.newmax_response_ids}
                        if (name == 'newmax' and self.direct_newmax) or (name == 'workbuddy' and self.direct_workbuddy)
                        else self.personal_protocols)))
                return settings.get(name, {})

            try:
                self.planned(self.config_files(name), build, base, selected, before, prior['files'])
            except (OSError, ValueError, TypeError, AttributeError, RecursionError):
                # This client's own file needs attention. The others continue.
                settings.pop(name, None)
                self.blocked.setdefault(name, next(iter(self.config_files(name)), None))
        message_ids = {}
        profiles = {
            'claude-gpt': partial(linux_profiles.message_profile, accepted=self.features.get('claude-gpt', ()),
                                  unified=self.unified),
            linux_continue.CLIENT: partial(linux_continue.profile, unified=self.unified)}
        for name, render in profiles.items():
            if self.unified and name == linux_continue.CLIENT and name in inputs:
                path, = self.config_files(name)
                if before.get(path) is not None and str(path) not in prior['files']:
                    self.blocked.setdefault(name, path)
                    continue
            if name in inputs and (result := render(self.root, base, client_models(name), self.message_catalog)):
                message_ids[name], changes = result
                settings[name] = self.planned(self.config_files(name), lambda: changes, base, result[0],
                                              before, prior['files'])
        if 'claude-desktop' in inputs:
            cd_scan = client_scan._scan_claude_desktop(self.home, dict(os.environ), os_name='posix')
            clean_global = (
                self.unified
                and not cd_scan.get('has_official_login')
                and not cd_scan.get('has_foreign_gateway')
            )
            g_dir = coexist.linux_claude_desktop_global_dir(self.home) if clean_global else None
            cd_res = linux_profiles.claude_desktop_profile(
                self.root, base, client_models('claude-desktop'),
                self.desktop_message_catalog if self.direct_claude_desktop else self.message_catalog,
                self.secret,
                before=before, prior_files=prior['files'], global_dir=g_dir,
                archive=self.archive, workspace=self.home,
                line=None if (self.unified or self.personal) else self.line,
                catalog_rows=self.message_catalog or self.desktop_message_catalog,
            )
            if cd_res:
                message_ids['claude-desktop'], settings['claude-desktop'] = cd_res
                self.claude_desktop_isolated = (g_dir is None)
        if 'pi-desktop' in inputs and 'pi' in settings:
            settings['pi-desktop'] = {} if 'pi' in self.commands else settings.pop('pi')
        clients = ({name: item for name, item in active.items() if name not in self._app_center_selection}
                   if self._app_center_selection is not None else {})
        plans = []
        optional_message_clients = set(profiles) | {'claude-desktop'}
        for name, executable in self.commands.items():
            if name in ('codex', 'chatgpt') and not self.codex_ready:
                self.blocked.setdefault(name, self.codex / 'config.toml')
            changes = settings.get(name, {})
            if name in self.blocked or any(
                    path not in before or before[path] is not None and before[path] != content
                    and str(path) not in prior['files'] and not client_config.kind(path)
                    and not (name == 'claude-desktop' and path.name == '_meta.json')
                    for path, content in changes.items()):
                self.blocked.setdefault(name, None)
                if active.get(name):
                    # Its entry stays, so the user can open the recovery step from there.
                    clients[name] = active[name]
                plans.append((LABELS[name], {}))
                continue
            if (name in optional_message_clients and name not in message_ids) or (name == AGY_DESKTOP and name not in settings):
                # Optional clients do not prevent use of the other authorized clients.
                continue
            if name not in settings and name not in ('codex', 'chatgpt'):
                plans.append((LABELS[name], {}))
                continue
            if name == AGY_DESKTOP:
                client_ids = list(self.features[AGY_DESKTOP])
            else:
                client_ids = message_ids[name] if name in message_ids else client_models(name)
            clients[name] = {'executable': executable, 'ids': client_ids}
            if name == 'newmax':
                nm_rows = (self.access_context.rows if self.unified and self.access_context is not None
                           else self.message_catalog if self.direct_newmax else ())
                if img_ids := newmax_profile.authorized_image_models(nm_rows):
                    clients[name]['image_models'] = img_ids
            if name == 'workbuddy':
                if self.unified and self.personal_protocols:
                    clients[name]['response_ids'] = [m for m in client_ids if m in set(self.personal_protocols.get('responses') or ())]
                    clients[name]['chat_ids'] = [m for m in client_ids if m in set(self.personal_protocols.get('chat') or ())]
                elif self.direct_workbuddy:
                    clients[name]['response_ids'] = list(client_ids)
                    clients[name]['chat_ids'] = list(client_ids)
                catalog_rows = (list(self.access_context.rows) if self.unified and self.access_context is not None
                                else self.message_catalog if isinstance(self.message_catalog, list) else [])
                clients[name]['image_authorized'] = bool(aurelis_image._supports(catalog_rows, IMAGE_MODEL))
            if name == 'opencode-desktop':
                service = linux_profiles.desktop_service(self.root)
                port = (json.loads(changes[service])['port'] if service in changes
                        else linux_profiles.desktop_service_info(self.root)[0])
                clients[name]['service_port'] = port
            changes[self.menu_path(name)] = entry(
                self.archive, f'{LABELS[name]} · AURELIS {self.quota_label}', '--launch ' + name, name not in GUI)
            plans.append((LABELS[name], changes))
        managed = linux_profiles.CLIENT_PROTOCOLS if (self.personal or self.unified) else (*profiles, 'claude-desktop', 'opencode-desktop', 'newmax', 'workbuddy', *gen_clients)
        retired = {name: self.menu_path(name) for name in managed
                   if name not in clients
                   and str(self.menu_path(name)) in prior['files']}
        if not clients:
            plans.extend((LABELS[name], {}) for name in optional_message_clients if name in inputs and name not in message_ids)
            if AGY_DESKTOP in inputs and AGY_DESKTOP not in settings:
                plans.append((LABELS[AGY_DESKTOP], {}))
        if clients or retired:
            menu = {
                self.hub: entry(self.archive, f'AURELIS {self.quota_label}', '--menu'),
                self.menu_path('cleanup'): self.cleanup_entry(),
                self.roster: json.dumps(clients, sort_keys=True).encode()}
            for name, previous in retired.items():
                # Update old shortcuts and the roster in the same managed transaction.
                if sys.platform == 'darwin':
                    menu[previous] = b'#!/bin/sh\nexit 0\n'
                else:
                    menu[previous] = entry(self.archive, LABELS[name], '--menu') + b'Hidden=true\n'
            plans.append(('AURELIS', menu))
        self.conflicts += [
            path for label, changes in plans if label is not None for path in changes
            if path not in before or (before[path] is not None and str(path) not in prior['files']
                                      and before[path] != changes[path] and not client_config.kind(path)
                                      and path.name != '_meta.json'
                                      and not self.leftover(path, before[path]))]
        if self.conflicts:
            raise SetupError('CONFIG_CONFLICT')
        if self.unified and self.access_context is not None and clients:
            oc_major = None
            for oc_key in ('opencode', 'opencode-desktop'):
                if oc_key in settings:
                    for p, raw_c in settings[oc_key].items():
                        if p.name in ('opencode.json', 'opencode.jsonc'):
                            try:
                                parsed = json.loads(raw_c.decode('utf-8-sig'))
                                oc_major = 1 if 'provider' in parsed else 2
                            except ValueError:
                                pass
                            break
                    if oc_major is not None:
                        break
            native_plans, modes = coexist.plan_native_coexist(
                self.home, self.home / '.codex', self.state, self.access_context,
                before=before, prior_files=prior['files'],
                os_name='posix',
                secret_path=self.secret,
                codex_catalog_path=self._codex_catalog_path,
                installed_clients=set(clients),
                selected_clients=self._app_center_selection,
                opencode_major=oc_major,
            )
            self.native_coexist_modes = modes
            plans.extend(native_plans)
        return plans

    def menu_launcher(self, name):
        # --launch requires a bound source for every client. Use the same
        # manifest-verified launcher as the installed desktop shortcut.
        try:
            guard(self.manifest)
            guard(self.archive)
            saved = json.loads(_read(self.manifest))
            expected = saved['files'][str(self.archive)]['after_hash']
            raw = _read(self.archive)
            if saved['line'] == self.line and raw and _digest(raw) == expected:
                return self.archive
        except (ConfigError, OSError, ValueError, TypeError, KeyError):
            pass
        raise SetupError('CLIENT_CONFIG_CHANGED')

    def clients(self):
        """Read back the files and owners that were actually applied."""
        return self._client_snapshot()[0]

    def _client_snapshot(self):
        """Return a roster and the exact device value validated with this manifest."""
        try:
            guard(self.manifest)
            if _read(self.pending) is not None:
                self._finish_interrupted()
            document = _read(self.manifest)
            if document is None:
                return {}, None
            installed = json.loads(document)
            if not isinstance(installed, dict):
                raise SetupError('CONFIG_CONFLICT')
            if installed.get('device_denied'):
                raise SetupError('AUTH_DENIED')
            verified = installed.get('verified_unified_hash' if self.unified else 'verified_device_hash')
            key = self.read_device(self.name)
            if verified and verified != key_hash(key):
                raise SetupError('AUTH_REQUIRED')
            files = installed['files']
            if installed['line'] != self.line or not isinstance(files, dict) or str(self.roster) not in files:
                raise SetupError('CONFIG_CONFLICT')
            if not self.personal and not self.unified and not installed.get('native_retry'):
                try:
                    with _lock(self.state.parent):
                        self.upgrade(installed, document)
                except (ConfigError, OSError):
                    # Another window holds the lock. The next launch tries again.
                    pass
            self.installed_files(files)
            roster = _read(self.roster)
            if _digest(roster) != files[str(self.roster)]['after_hash']:
                raise SetupError('CONFIG_CONFLICT')
            clients = json.loads(roster)
            allowed = compatible_clients(LABELS, self.personal, self.features, unified=self.unified)
            if not isinstance(clients, dict) or not clients.keys() <= LABELS.keys():
                raise SetupError('CONFIG_CONFLICT')
            # An entry this line no longer offers must not stop the others.
            clients = {name: item for name, item in clients.items() if name in allowed}
            # A client's own file can only stop that client.
            self.blocked = {name: path for name, item in clients.items()
                            if (path := self._changed_file(name, files, item['ids']))}
            return clients, key
        except (ConfigError, OSError, TypeError, ValueError, KeyError):
            raise SetupError('CONFIG_CONFLICT') from None

    def _finish_interrupted(self):
        try:
            with _lock(self.state.parent):
                self.recover_interrupted()
        except ConfigError as exc:
            raise SetupError('CONFIG_BUSY' if exc.code == 'CONFIG_BUSY' else 'ROLLBACK_FAILED') from None
        except (OSError, ValueError, TypeError, KeyError):
            raise SetupError('ROLLBACK_FAILED') from None

    def restore(self, data, pending=False, *, installed_snapshot=None, keep_key=False):
        if (self.unified or self.direct_newmax) and not pending and str(self.menu_path('newmax')) in data['files']:
            self.validate(data['files'], pending)
            newmax_profile.cleanup(self.root / 'newmax')
        if (self.unified or self.direct_workbuddy) and not pending and str(self.menu_path('workbuddy')) in data['files']:
            self.validate(data['files'], pending)
            workbuddy_profile.cleanup(self.root / 'workbuddy', home=None if self.direct_workbuddy else self.home)
        if self.unified and not pending and str(self.menu_path('opencode-desktop')) in data['files']:
            linux_profiles.purge_opencode_http_cache(self.root / 'opencode-desktop')
        return super().restore(data, pending, installed_snapshot=installed_snapshot, keep_key=keep_key)

    def unconfigured(self, name):
        """Why a client has no saved connection."""
        return 'NOT_CONFIGURED' if name in self.detect_clients() else 'CLIENT_MISSING'

    def client_process(self, name):
        clients, key = self._client_snapshot()
        item = clients[name]
        if name in self.blocked:
            raise SetupError('CLIENT_CONFIG_CHANGED')
        exe, ids = item['executable'], item['ids']
        if name not in LABELS or not Path(exe).is_absolute() or not os.access(exe, os.X_OK):
            raise SetupError('CLIENT_MISSING')
        if name == AGY_DESKTOP and Path(exe) != linux_apps.antigravity_desktop(self.home):
            raise SetupError('CLIENT_MISSING')
        if name == 'newmax' and not (self.unified or self.direct_newmax):
            raise SetupError('CLIENT_MISSING')
        if name == 'workbuddy' and not (self.unified or self.direct_workbuddy):
            raise SetupError('CLIENT_MISSING')
        if (self.personal or self.unified) and name not in linux_profiles.CLIENT_PROTOCOLS:
            raise SetupError('CLIENT_MISSING')
        features = self.features
        if self.unified and name == AGY_DESKTOP:
            if not ids or not all(linux_profiles.PERSONAL_MODEL.fullmatch(m) for m in ids):
                raise SetupError('CLIENT_CONFIG_CHANGED')
            features = {AGY_DESKTOP: tuple(ids)}
        elif self.personal and name == AGY_DESKTOP:
            from gpt_messages_continue import GPT_MODEL
            # The saved roster was verified against the manifest before this launch.
            if len(ids) != 1 or not GPT_MODEL.fullmatch(ids[0]):
                raise SetupError('CLIENT_CONFIG_CHANGED')
            features = {AGY_DESKTOP: tuple(ids)}
        elif name == AGY_DESKTOP and tuple(ids) != features[name]:
            # This package was accepted with another model.
            raise SetupError('CLIENT_CONFIG_CHANGED')
        if not key:
            raise SetupError('AUTH_REQUIRED')
        if name == 'claude-desktop':
            coexist.check_claude_policy('posix')
        env = client_config.clean_environment(name, os.environ)
        bins = [Path(exe).parent]
        if Path(exe).is_relative_to(linux_apps.install_root(self.home)):
            bins.append(linux_apps.runtime_bin(self.home))
        if name == 'pi-desktop' and (pi := detect(self.home).get('pi')):
            bins.append(Path(pi).parent)
            if Path(pi).is_relative_to(linux_apps.install_root(self.home)):
                bins.append(linux_apps.runtime_bin(self.home))
        env['PATH'] = os.pathsep.join([*[str(p) for p in bins], *[str(p) for p in
            sorted(self.home.glob('.nvm/versions/node/*/bin'), reverse=True)], env.get('PATH','')])
        if name in ('newmax', 'workbuddy'):
            env[self.name] = key
            args = []
        elif name in ('codex', 'chatgpt'):
            env.update(CODEX_HOME=str(self.codex), **{self.name: key})
            args = ['--user-data-dir=' + str(self.root / 'codex-desktop')] if name == 'chatgpt' else []
        elif name == 'pi-desktop':
            env.update(PI_CODING_AGENT_DIR=str(self.root / 'pi'),
                       PI_DESKTOP_USER_DATA_DIR=str(self.root / 'pi-desktop'), **{self.name: key})
            if sys.platform != 'darwin' and Path(exe).is_relative_to(linux_apps.install_root(self.home)):
                env['APPIMAGE_EXTRACT_AND_RUN'] = '1'
            args = []
        else:
            delta, args = linux_profiles.launch(
                self.root, name, self.base, ids, self.name, key, features, unified=self.unified)
            _directory(self.root / name)
            if name == linux_continue.CLIENT:
                try:
                    linux_continue.window_package(self.root, self.home)
                except (ConfigError, OSError):
                    raise SetupError('CONFIG_CONFLICT') from None
            if name == 'claude-desktop':
                for host_key in ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL',
                                 'OPENAI_API_KEY', 'OPENAI_BASE_URL'):
                    env.pop(host_key, None)
            env.update(delta)
        return exe, args, env

    def launch(self, name, *, desktop_entry=False, project=None):
        if project is not None:
            if name not in PROJECT_CLIENTS:
                raise ProjectLaunchError('请在该客户端内打开项目文件夹。')
            project = project_directory(project)
        elif name == linux_continue.CLIENT and not desktop_entry:
            cwd = Path.cwd()
            if cwd not in (self.home.resolve(), Path('/')):
                project = cwd
        exe, args, env = self.client_process(name)
        if name == 'dsh' and args[:2] == ['--profile', 'web']:
            print(DSH_WORKSPACE, file=sys.stderr, flush=True)
            if project is not None:
                print(project, file=sys.stderr, flush=True)
        if project is not None:
            try:
                os.chdir(project)
            except OSError:
                raise ProjectLaunchError('项目文件夹无法打开，请重新选择。') from None
        elif desktop_entry:
            os.chdir(self.home)
        if name == 'newmax':
            clients, verified_key = self._client_snapshot()
            if (name not in clients or name in self.blocked or verified_key != env.pop(self.name)
                    or clients[name]['executable'] != exe):
                raise SetupError('CLIENT_CONFIG_CHANGED')
            img_ids = clients[name].get('image_models') or ()
            if img_ids and (not isinstance(img_ids, list) or not all(
                    isinstance(m, str) and newmax_profile.CATALOG_ID.fullmatch(m) for m in img_ids)):
                raise SetupError('CLIENT_CONFIG_CHANGED')
            extra = {'line': self.line} if self.direct_newmax else {}
            if img_ids:
                extra['image_models'] = list(img_ids)
            try:
                return newmax_profile.launch(Path(exe), self.root / name, self.base, verified_key,
                                             clients[name]['ids'], env, **extra).wait()
            except (OSError, ValueError, subprocess.SubprocessError):
                raise SetupError('CLIENT_CONFIG_CHANGED') from None
        if name == 'workbuddy':
            clients, verified_key = self._client_snapshot()
            if (name not in clients or name in self.blocked or verified_key != env.pop(self.name)
                    or clients[name]['executable'] != exe):
                raise SetupError('CLIENT_CONFIG_CHANGED')
            try:
                item = clients[name]
                return workbuddy_profile.launch(
                    Path(exe), self.root / name, self.base, verified_key,
                    item['ids'], env,
                    home=self.home,
                    response_models=item.get('response_ids'),
                    chat_models=item.get('chat_ids'),
                    isolated=self.direct_workbuddy,
                    image_archive=(self.archive if item.get('image_authorized') else None),
                    **({'line': self.line} if self.direct_workbuddy else {}),
                ).wait()
            except (OSError, ValueError, subprocess.SubprocessError):
                raise SetupError('CLIENT_CONFIG_CHANGED') from None
        if name == 'chatgpt':
            import linux_codex_handoff
            clients, verified_key = self._client_snapshot()
            if (name not in clients or name in self.blocked or verified_key != env.get(self.name)
                    or clients[name]['executable'] != exe):
                raise SetupError('CLIENT_CONFIG_CHANGED')
            try:
                return linux_codex_handoff.launch(self, exe, args, env, verified_key, clients[name]['ids'])
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                raise SetupError('CLIENT_CONFIG_CHANGED') from None
        if name == linux_continue.CLIENT:
            if project is not None:
                args = [*args, str(project)]
            return linux_continue.launch(self.root, self.home, exe, args, env)
        if name == 'opencode-desktop' and self.unified:
            linux_profiles.purge_opencode_http_cache(self.root / name)
        os.execve(exe, [exe, *args], env)


def _is_linux_egress_only_line(app, *, personal=False, unified=False, local=False, fetch=None) -> bool:
    if unified or personal or local or app.manifest.is_file() or app.pending.is_file():
        return False
    try:
        loader = fetch or get_json
        doc = loader(f'/subscription-catalogs/{app.line}.json')
    except (SetupError, OSError, ValueError):
        try:
            import egress_setup
            return bool(egress_setup.load_egress_state(app.line, home=app.home))
        except Exception:
            return False
    if not isinstance(doc, dict) or doc.get('egress') is not True:
        return False
    linux_setup_ok = isinstance(doc.get('setup'), dict) and doc['setup'].get('linux') is True
    return not (doc.get('access') is True and linux_setup_ok)


def main(line, route, merge, local=False, *, personal=False, unified=False, attempt=None, observation=None, features=None,
         initial_key=None, prog=None):
    os.umask(0o077)
    app = LinuxFleet(Path.home(), line, route, local=local, personal=personal, unified=unified, features=features)
    args = sys.argv[1:]
    if args[:1] == ['--cli']:
        import linux_cli
        if hasattr(sys.stdout, 'reconfigure'):
            # Chinese output must not stop a command in an ASCII or Latin-1 terminal.
            sys.stdout.reconfigure(errors='backslashreplace')
        return linux_cli.main(app, merge, args[1:], initial_key=initial_key, prog=prog)

    if len(args) in (1, 2) and args[0] == '--egress-browser':
        import egress_ui
        target_line = args[1] if len(args) == 2 else app.line
        if target_line != app.line:
            return 2
        return egress_ui.run_egress_browser_shortcut(target_line, home=app.home)

    if len(args) in (1, 2) and args[0] == '--egress-ensure':
        import egress_ui
        target_line = args[1] if len(args) == 2 else app.line
        if target_line != app.line:
            return 2
        return egress_ui.run_egress_ensure_shortcut(target_line, home=app.home)

    if args[:1] == ['--egress-tz-helper']:
        tail = args[1:]
        if not tail:
            return 2
        if tail[0].startswith('-'):
            import egress_setup
            handler = getattr(egress_setup, 'handle_egress_tz_helper_cli', None)
            if handler is not None:
                return int(handler(tail) or 0)
            try:
                import egress_tz_helper
            except ImportError:
                print('AURELIS 时区辅助模块暂不可用。', file=sys.stderr)
                return 2
            return int(egress_tz_helper.main(tail) or 0)
        if not (2 <= len(tail) <= 4):
            return 2
        import egress_setup
        handler = getattr(egress_setup, 'handle_egress_tz_helper_cli', None)
        if handler is not None:
            return int(handler(tail) or 0)
        try:
            import egress_tz_helper
        except ImportError:
            print('AURELIS 时区辅助模块暂不可用。', file=sys.stderr)
            return 2
        runner = getattr(egress_tz_helper, 'run_tz_helper', None)
        if runner is None:
            return 2
        try:
            port = int(tail[0])
            tz = tail[1]
            locale = tail[2] if len(tail) >= 3 else ''
            pid = int(tail[3]) if len(tail) == 4 else None
        except ValueError:
            return 2
        return int(runner(port, tz, locale or None, browser_pid=pid) or 0)

    if len(args) == 2 and args[0] == '--observe-pi':
        from linux_connection import pi_observer_process
        try:
            exe, extra, env = pi_observer_process(app, args[1])
            os.chdir(app.home)
            os.execve(exe, [exe, *extra], env)
        except (ValueError, SetupError, OSError, ConfigError, KeyError, TypeError):
            print('AURELIS 无法启动 Pi 核对，请返回接入助手重新检测。', file=sys.stderr)
            return 2

    expire_reports(app.state.parent / 'reports')
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk
    import queue
    import threading
    import webbrowser
    import ui_theme
    from repair import guidance
    root = tk.Tk()
    # Tcl uses Latin-1 file names under LC_ALL=C, so a Chinese folder could not be selected.
    root.tk.call('encoding', 'system', 'utf-8')

    def path_text(path):
        return os.fsencode(path).decode(errors='replace')

    P = ui_theme.PALETTE
    ui_theme.apply_window_chrome(root)
    root.title('AURELIS · ' + app.quota_label)
    # Create outer BEFORE header so Tcl keeps outer as .!frame (and panel as .!frame.!canvas.content).
    outer = tk.Frame(root, bg=P['bg'])
    header, _ = ui_theme.build_header(
        root,
        product='客户端接入助手',
        badge=app.quota_label,
        badge_tone='gold' if (not personal and not unified) else 'accent',
    )
    header.pack(fill='x')
    outer.pack(padx=14, pady=12)
    width = min(560, max(420, root.winfo_screenwidth() - 64))
    max_height = max(240, min(680, root.winfo_screenheight() - 150))
    canvas = tk.Canvas(
        outer, width=width, height=200,
        highlightthickness=1, highlightbackground=P['line'], bd=0, bg=P['surface'],
    )
    scrollbar = tk.Scrollbar(outer, orient='vertical', command=canvas.yview)
    canvas.configure(yscrollcommand=scrollbar.set)
    canvas.pack(side='left')
    panel = tk.Frame(canvas, name='content', bg=P['surface'], padx=24, pady=20)
    canvas.create_window(0, 0, anchor='nw', width=width, window=panel)

    def fit_panel(_event):
        height = panel.winfo_reqheight()
        canvas.configure(height=min(height, max_height), scrollregion=(0, 0, width, height))
        if height > max_height:
            scrollbar.pack(side='right', fill='y')
        else:
            scrollbar.pack_forget()

    panel.bind('<Configure>', fit_panel)
    if sys.platform == 'darwin':
        import macos_support
        root.bind('<MouseWheel>', lambda e: canvas.yview_scroll(macos_support.mouse_wheel_units(e), 'units'))
    else:
        root.bind('<Button-4>', lambda _: canvas.yview_scroll(-3, 'units'))
        root.bind('<Button-5>', lambda _: canvas.yview_scroll(3, 'units'))

    def ensure_focus_visible(event):
        if event.widget.master != panel:
            return
        top = event.widget.winfo_y()
        bottom = top + event.widget.winfo_height()
        height = panel.winfo_reqheight()
        if top < canvas.canvasy(0):
            canvas.yview_moveto(top / height)
        elif bottom > canvas.canvasy(canvas.winfo_height()):
            canvas.yview_moveto((bottom - canvas.winfo_height()) / height)

    root.bind('<FocusIn>', ensure_focus_visible)
    events = queue.Queue()
    busy = False
    install_failures = {}
    attempted_diagnosis = False
    root.protocol('WM_DELETE_WINDOW', lambda: None if busy else root.destroy())

    def screen(title, info):
        for w in panel.winfo_children():
            w.destroy()
        canvas.yview_moveto(0)
        tk.Label(
            panel, text=title, font=ui_theme.font(15, 'bold'), wraplength=width - 52,
            anchor='w', justify='left', bg=P['surface'], fg=P['ink'],
        ).pack(fill='x', pady=(0, 6))
        tk.Label(
            panel, text=info, font=ui_theme.font(10), wraplength=width - 52,
            anchor='w', justify='left', bg=P['surface'], fg=P['ink_sub'],
        ).pack(fill='x', pady=(0, 8))

    def button(text, command, primary=False, *, variant=None):
        resolved = variant or (
            'primary' if primary else ('danger' if ('安全清理' in text or '一键清理' in text) else 'secondary')
        )
        control = ui_theme.make_button(
            panel, text, command, variant=resolved, anchor='w', font_size=10, padx=14, pady=7,
        )
        control.pack(fill='x', pady=3)
        return control

    def note(text, heading=False, color=None):
        tk.Label(
            panel, text=text, font=ui_theme.font(11, 'bold') if heading else ui_theme.font(9),
            wraplength=width - 52, justify='left', bg=P['surface'],
            fg=color or (P['ink'] if heading else P['ink_sub']),
            anchor='w',
        ).pack(fill='x', pady=(8 if heading else 2, 2))

    def portal_link(label, url):
        def open_page():
            try:
                opened = webbrowser.open(url)
            except (OSError, webbrowser.Error):
                opened = False
            if not opened:
                root.clipboard_clear()
                root.clipboard_append(url)
                control.configure(text='未能打开浏览器 · 网址已复制')
        control = button(label, open_page)

    def account_links():
        if unified:
            portal_link('查看用量与资金记录', app.usage_url)
            portal_link('我的接入 · 切换额度来源', f'https://{HOST}/access')
            return
        portal_link('查看个人用量' if personal else '团队用量、设备与管理', app.usage_url)
        if personal:
            portal_link('个人余额与充值', f'https://{HOST}/wallet')
        portal_link('我的接入 · 切换额度来源', f'https://{HOST}/access')

    def repair_links(code, skipped=(), *, primary=True):
        path, body, _ = write_report(
            app.state.parent / 'reports', line, code,
            linux=sys.platform != 'darwin', macos=sys.platform == 'darwin',
            skipped=skipped, personal=personal, unified=unified,
        )
        if path:
            button('打开修复文档', lambda: webbrowser.open(path.as_uri()), primary)
        button('复制给 Agent', lambda: (root.clipboard_clear(), root.clipboard_append(body)))

    def restore_links():
        for path in dict.fromkeys(filter(None, app.blocked.values())):
            names = [name for name in LABELS if app.blocked.get(name) == path]
            label = '、'.join(LABELS[name] for name in names)
            note(label + ' 的接入配置已被改动或无法读取，暂时不能打开。其他客户端不受影响。'
                 '\n文件位置：' + path_text(path) +
                 '\n恢复时会先在同一目录保留一份带时间的副本，再重写接入字段。', color=P['warn'])
            button('恢复此客户端配置 · ' + label, lambda name=names[0]: start(restore=name), True)

    def fail(code, skipped=(), *, restore=None, selected_clients=None, diagnosis=''):
        message = '未配置：' + '、'.join(skipped) if skipped else guidance(code, personal, unified=unified)[1]
        screen('清理未完成' if code == 'CLEANUP' else '接入未完成',
               message + saved_notice(app.saved, app.left, app.conflicts))
        if diagnosis:
            note(diagnosis)
        if code in ('PARTIAL', 'CLIENT_CONFIG_CHANGED'):
            restore_links()
        if code in ('AUTH_DENIED', 'AUTH_REQUIRED'):
            button('重新输入授权码', lambda: key_screen(restore, selected_clients), True)
        elif code in ('CLIENT_MISSING', 'CLIENT_PROTOCOL_MISMATCH'):
            button('寻找或安装客户端', install_menu, True)
            button('重新检测', lambda: start(restore=restore, selected_clients=selected_clients))
        elif code not in ('ROLLBACK_FAILED', 'UNTRUSTED'):
            button('重试', lambda: start(code == 'CLEANUP', restore=restore, selected_clients=selected_clients), True)
        repair_links(code, skipped, primary=code in ('ROLLBACK_FAILED', 'UNTRUSTED'))
        if (skipped or code in ('CLIENT_CONFIG_CHANGED', 'LAUNCH_FAILED')) and app.manifest.is_file():
            try:
                if app.clients():
                    button('查看已配置的客户端', menu)
            except SetupError:
                pass
        button('返回接入首页', home_screen)

    project = None

    def open_client(name, folder=None):
        try:
            item = app.clients().get(name)
            if item is None:
                raise SetupError('CLIENT_MISSING')
            if name in app.blocked:
                raise SetupError('CLIENT_CONFIG_CHANGED')
            if unified and name == 'pi-desktop':
                if libraries := pi_desktop_missing_libraries(app.home, item['executable']):
                    show_pi_desktop_runtime_details(root, libraries)
                    return
            open_project_client(app.menu_launcher(name), name, folder, unified=unified)
        except ProjectLaunchError as exc:
            messagebox.showerror('项目文件夹', str(exc), parent=root)
        except SetupError as exc:
            fail(exc.code)
        except (OSError, subprocess.SubprocessError):
            fail('LAUNCH_FAILED')

    def choose_project():
        nonlocal project
        selected = filedialog.askdirectory(parent=root, title='选择项目文件夹',
                                            initialdir=path_text(project or app.home), mustexist=True)
        if selected:
            project = Path(os.fsdecode(selected.encode(errors='surrogateescape')))
            menu()

    def clear_project():
        nonlocal project
        project = None
        menu()

    def menu(expanded=False):
        try:
            names = list(app.clients())
        except SetupError as exc:
            fail(exc.code)
            return
        except (OSError, TypeError, ValueError, KeyError):
            fail('CONFIG_CONFLICT')
            return
        if not names:
            home_screen()
            return
        usable = [name for name in names if name not in app.blocked]
        policy_blocked = 'claude-desktop' in usable and claude_desktop_policy_blocked()
        if policy_blocked:
            usable.remove('claude-desktop')
        notice = effort_notice(app)
        coexist_note = coexist.describe_coexist_summary(
            getattr(app, 'native_coexist_modes', {}) or {},
            claude_isolated=bool(getattr(app, 'claude_desktop_isolated', False)),
        ) if unified else ''
        title = ('配置已完成，可以打开客户端使用' if usable else
                 '配置已保存，Claude Desktop 暂不可用' if policy_blocked else '客户端配置需要恢复')
        screen(title,
               (notice + '\n' if notice else '') + app.payment_label +
               ('\n从下面打开客户端，发送一条消息并收到回复即可确认可用。' if usable else '') +
               ('\n' + coexist_note if coexist_note else '') +
               '\n你平时使用的客户端配置保持不变。' + saved_notice(app.saved, app.left))
        if policy_blocked:
            note('Claude Desktop 受本机系统设置限制，暂不可用。配置已保留，请联系管理员核对设置后重新打开助手。', color=P['warn'])
        restore_links()
        names = usable
        codex_sandbox_notice(names)
        if unified and expanded:
            import claude_local
            button('Claude 本地环境', lambda: claude_local.show(root))
            import assistant_update
            button('检查并更新 · ' + assistant_update.VERSION, lambda: assistant_update.dialog(root))
        choose = bool(PROJECT_CLIENTS.intersection(names))
        if choose:
            button('选择项目文件夹（可选）', choose_project)
            if project is not None:
                tk.Label(panel, text=path_text(project), wraplength=width - 52, anchor='w',
                         justify='left', bg=P['surface'], fg=P['ink_sub'],
                         font=ui_theme.font(9)).pack(fill='x', pady=5)
                button('清除项目选择', clear_project)
        for name in names:
            folder = project if name in PROJECT_CLIENTS else None
            suffix = '（在客户端内选择项目）' if project is not None and name not in PROJECT_CLIENTS else ''
            button('打开 ' + LABELS[name] + suffix, lambda n=name, p=folder: open_client(n, p),
                   True)
            if name == 'dsh' and linux_profiles.dsh_web(app.root):
                tk.Label(panel, text=DSH_WORKSPACE, wraplength=width - 52, anchor='w', justify='left',
                         bg=P['surface'], fg=P['ink_sub'], font=ui_theme.font(9)).pack(fill='x', pady=3)
                if project is not None:
                    def copy_project():
                        root.clipboard_clear()
                        root.clipboard_append(path_text(project))
                        copy.config(text='已复制项目路径')
                    copy = button('复制项目路径供 DSH 使用', copy_project)
        if egress_ready:
            note('固定出口已配置并验证。')
            button('打开专属浏览器', open_ready_browser)
        elif mixed_egress:
            note('固定出口尚未验证，AI 工具已单独配置。')
            button('重试固定出口', open_egress_panel)
        if unified and not expanded:
            button('添加应用', lambda: start(selecting=True))
        if usable and not expanded:
            button('更多设置', lambda: menu(expanded=True))
            ui_theme.center_window(root)
            return
        if missing_apps(detect(app.home), personal, app.features, unified=unified):
            button('安装其他客户端', install_menu)
        button('查看模型与客户端', lambda: show_catalog(menu))
        button('重新检测并配置', start)
        button('一键清理此接入', lambda: start(True))
        button('核对用量回执（可选）', connection_help)
        account_links()
        button('返回接入首页', home_screen)
        ui_theme.center_window(root)

    def codex_sandbox_notice(names):
        # Keep this Linux-only module out of the Windows import graph.
        import linux_sandbox
        if not linux_sandbox.CLIENTS.intersection(names) or not (problem := linux_sandbox.problem()):
            return
        repairable = linux_sandbox.can_repair()
        if repairable:
            problem += '点击修复后，系统会请你输入密码，安装并启用 Ubuntu 官方组件，其他接入配置不变。'
        tk.Label(panel, text=problem, wraplength=width - 52, anchor='w', justify='left',
                 bg=P['surface'], fg=P['warn'], font=ui_theme.font(9)).pack(fill='x', pady=5)
        if repairable:
            button('修复 Codex 执行命令（需管理员授权）', repair_codex_sandbox, True)
        if commands := linux_sandbox.commands():
            button('复制官方修复命令', lambda: (root.clipboard_clear(), root.clipboard_append(commands)))
        portal_link('查看 Codex 官方说明', linux_sandbox.DOCS)

    def repair_codex_sandbox():
        nonlocal busy
        import linux_sandbox
        if busy:
            return
        busy = True
        screen('正在修复 Codex 命令环境', '请在系统弹窗中确认授权，并保持窗口打开。')

        def work():
            try:
                linux_sandbox.repair()
                events.put(None)
            except linux_apps.InstallError as exc:
                events.put(str(exc))
            except Exception:
                events.put('修复未完成，请重试。')

        def finished():
            nonlocal busy
            try:
                failure = events.get_nowait()
            except queue.Empty:
                root.after(60, finished)
                return
            busy = False
            if failure:
                screen('Codex 命令环境未修复', failure + '\n其他接入配置不受影响。')
                button('重试', repair_codex_sandbox, True)
                portal_link('查看 Codex 官方说明', linux_sandbox.DOCS)
            else:
                screen('已修复 Codex 命令环境', '重新检测已通过。请重新打开 Codex 后继续使用。')
            button('返回已应用的配置', menu)

        threading.Thread(target=work, daemon=True).start()
        root.after(60, finished)

    def connection_help():
        screen('核对用量回执（可选）',
               '在客户端发送一条消息并收到回复，即可确认可用。'
               '\n需要对账时，再到对应账户或团队页面核对该次请求的模型和归属。')
        try:
            available = app.clients().keys() - app.blocked.keys()
        except SetupError as error:
            fail(error.code)
            return
        if 'pi' in available:
            button('打开 Pi 并核对下一次回复', observe_pi, True)
        if 'codex' in available:
            button('Codex CLI 接入核对', codex_connection_help)
        button('核对本次连接（只读）', verify_connection)
        account_links()
        button('返回已应用的配置', menu)

    def codex_connection_help():
        screen('Codex CLI · 核对用量回执（可选）',
               app.payment_label + '\n用下面的企业入口打开新会话，发送一条消息并收到回复即可确认可用。'
               '\n需要对账时，到企业用量选择本设备，以模型与时间找到请求编号。'
               '\n设备回执只说明该请求已计入本设备。要对应到某条回复，还需核对该回复的请求编号。')
        button('打开企业 Codex CLI', lambda: open_client('codex'), True)
        button('检查当前设备授权（只读）', verify_connection)
        if 'usage-receipt' in app.features:
            portal_link('打开我的企业逐笔用量',
                        f'https://{HOST}/company?line={app.line}&view=usage-ledger&member=1')
            button('按请求编号核对设备回执', lookup_codex_receipt)
        account_links()
        button('返回连接核对', connection_help)

    def lookup_codex_receipt():
        nonlocal busy
        from linux_connection import check_codex_receipt, device_receipt_path

        if busy:
            return
        value = simpledialog.askstring('企业设备回执', '粘贴企业逐笔用量中的请求编号。', parent=root)
        if value is None:
            return
        request_id = value.strip().lower()
        if not device_receipt_path(app, request_id):
            screen('企业请求编号格式有误', '请从当前设备的逐笔用量复制完整 UUID。')
            button('返回 Codex CLI 核对', codex_connection_help)
            return
        busy = True
        screen('正在读取企业设备回执', '此操作只读取当前设备的计量记录。')

        def work():
            events.put(check_codex_receipt(app, request_id))

        def finish():
            nonlocal busy
            try:
                status, usage = events.get_nowait()
            except queue.Empty:
                root.after(60, finish)
                return
            busy = False
            labels = {
                'invalid': ('请求编号不可用', '请复制当前企业设备的请求编号。'),
                'confirmed': ('设备回执已确认', '企业付款金额以团队账单为准。'),
                'pending': ('设备回执待核清', '该请求尚无已确认用量。'),
                'conflict': ('设备回执有冲突', '请在企业用量中查看该请求的状态。'),
                'invisible': ('设备回执不可用', '请核对当前设备与请求编号。'),
                'authorization_missing': ('未保存可用的授权', '请重新核对此企业设备的授权。'),
                'authorization_denied': ('授权被拒绝 · 连接未验证', '请到企业页面查看此设备的授权状态。'),
                'rate_limited': ('查询过于频繁', '请稍后再次核对。'),
                'unverified': ('设备回执待核对', '查询未完成，请稍后再试。'),
            }
            title, detail = labels[status]
            if usage is not None:
                model, incoming, outgoing, timestamp = usage
                recorded = time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(timestamp))
                detail = (f'{model} · 输入 {incoming:,} Token · 输出 {outgoing:,} Token\n'
                          f'记录时间 {recorded}\n' + detail)
            screen(title, app.payment_label + '\n' + detail)
            button('返回 Codex CLI 核对', codex_connection_help)

        threading.Thread(target=work, daemon=True).start()
        root.after(60, finish)

    def observe_pi():
        nonlocal busy, attempt, observation
        from linux_connection import AGE_SECONDS, default_pi_attempt, expire_pi_captures, private_capture_dir, read_pi_observation
        if busy:
            return
        try:
            attempt = default_pi_attempt(app)
            capture_root = app.state / 'connection'
            guard(capture_root / 'capture')
            _directory(capture_root)
            if not private_capture_dir(capture_root):
                raise SetupError("UNTRUSTED")
            expire_pi_captures(capture_root)
            temporary = tempfile.TemporaryDirectory(dir=capture_root, prefix='proof-')
            directory = Path(temporary.name)
            if sys.platform == 'darwin':
                import macos_support
                macos_support.open_in_terminal(
                    [PYTHON, '-I', '-B', str(Path(sys.argv[0]).absolute()), '--observe-pi', directory.name],
                    cwd=app.home, env={'PYTHONDONTWRITEBYTECODE': '1'}, title='AURELIS-observe-pi',
                )
                process = None
            else:
                shortcut = directory / 'verify.desktop'
                shortcut.write_bytes(entry(_bound_launcher_archive(app, sys.argv[0]), 'AURELIS · 核对 Pi 回复',
                                           '--observe-pi ' + directory.name, True))
                process = subprocess.Popen(['gio', 'launch', str(shortcut)], start_new_session=True)
        except (OSError, ConfigError, SetupError, ValueError, KeyError, TypeError):
            if 'temporary' in locals():
                temporary.cleanup()
            attempt = observation = None
            fail('CONFIG_CONFLICT')
            return
        busy = True
        screen('等待 Pi 的下一次回复',
               '在新打开的 Pi 窗口自行发送一条消息。仅你主动提交时会使用当前额度。'
               '\n助手只读取请求编号与完成状态，不保存正文或凭据。')

        def stop():
            nonlocal busy, attempt, observation
            busy = False
            attempt = observation = None
            temporary.cleanup()
            connection_help()

        def wait_for_pi():
            nonlocal busy, observation
            if not busy:
                return
            if not directory.is_dir():
                stop()
                return
            try:
                observation = read_pi_observation(directory, attempt)
            except (OSError, ConfigError, SetupError, ValueError):
                stop()
                return
            if observation is not None:
                temporary.cleanup()
                busy = False
                verify_connection()
            elif (process is not None and process.poll() not in (None, 0)) or time.monotonic() >= deadline:
                stop()
            else:
                root.after(180, wait_for_pi)

        deadline = time.monotonic() + AGE_SECONDS
        button('停止核对', stop)
        root.after(180, wait_for_pi)

    def verify_connection():
        nonlocal busy, attempt, observation
        from linux_connection import check_connection
        if busy:
            return
        busy = True
        proof, capture = attempt, observation
        attempt = observation = None
        screen('正在核对', '仅访问同一额度来源的只读接口。不会提交推理。')

        def work():
            events.put(check_connection(app, capture, attempt=proof))

        def finish():
            nonlocal busy
            try:
                result = events.get_nowait()
            except queue.Empty:
                root.after(60, finish)
                return
            busy = False
            title, detail = {
                'connected': ('连接已验证', '本次原生客户端终答与同一 Key 的网关用量回执相符。'
                              if personal else '本次客户端终答与团队设备用量回执相符。付款金额以团队账单为准。'),
                'authorized': ('授权有效', '当前 Key 可以读取本专线的模型目录。发送一条消息并收到回复即可确认可用。'),
                'authorization_missing': ('未保存可用的授权', '请检查此入口的设备 Key 或个人 API Key。'),
                'authorization_denied': ('授权被拒绝 · 连接未验证', 'Key 可能已撤销、过期或无权限，请到对应账户查看。'),
                'source_unknown': ('用量来源未核明', '本次有效回复无法与明确的计量来源匹配。'),
                'unverified': ('未匹配到用量回执', '本次核对没有找到与新回复对应的用量记录。客户端能正常收到回复时不影响使用。'),
            }[result]
            screen(title, app.payment_label + '\n' + detail)
            account_links()
            button('返回已应用的配置', menu)

        threading.Thread(target=work, daemon=True).start()
        root.after(60, finish)

    def find_cc_switch():
        found = shutil.which('cc-switch', path=executable_paths(app.home))
        if found:
            return found
        if sys.platform == 'darwin':
            import macos_support
            mac_cc = macos_support.detect_macos_apps(app.home).get('cc-switch')
            if mac_cc:
                return str(mac_cc)
        return None

    def cc_switch():
        executable = find_cc_switch()
        subtitle = (
            '日常入口读取客户端默认配置。保存模板不会应用。请在 CC Switch 中明确切换，再重新打开客户端。'
            '\n带 AURELIS 名称的专用入口读取助手管理的配置。请在相应工具内切回或恢复。'
        )
        if not personal:
            subtitle += '\n请在当前团队的接入页核对设备授权和适用方式。'
        screen('CC Switch · 客户端默认配置', app.payment_label + '\n' + subtitle)
        if executable:
            def open_switch():
                try:
                    subprocess.Popen([executable], env=cc_switch_environment(app.home), start_new_session=True)
                except OSError:
                    fail('CLIENT_MISSING')
            button('打开本机 CC Switch', open_switch, True)
        else:
            tk.Label(panel, text='未检测到 CC Switch，可继续使用助手。', bg=P['surface'],
                     fg=P['ink_sub'], font=ui_theme.font(9), anchor='w').pack(fill='x', pady=4)
        button('核对本机推理档位', cc_switch_effort)
        portal_link('打开此额度来源的接入页', app.access_url)
        if personal:
            portal_link('打开 API Key 页面导入模板', f'https://{HOST}/keys')
        button('返回接入首页', home_screen)

    def cc_switch_effort():
        from linux_effort import effort_summary

        screen('推理档位 · 默认配置', (
            app.payment_label + '\n\n' + effort_summary(app.home)
            + '\n\n此处仅显示默认配置文件中的预设值。其他配置来源、已有会话和实际请求的档位均未核验。'
            + '\n\nCC Switch 的 Claude 模板保留 Claude Code 的个人档位。请在 Claude Code 内检查或选择档位，再新开会话。'
            + '\n切换 Codex 供应商后，请在 Codex 中检查所选档位，再新开会话确认。'
        ))
        button('重新读取默认配置', cc_switch_effort, True)
        button('返回 CC Switch', cc_switch)

    def use_assistant():
        if unified:
            start(selecting=True)
            return
        if initial_key is not None:
            start()
            return
        try:
            if initial_key is None and app.clients():
                menu()
                return
        except SetupError as exc:
            fail(exc.code)
            return
        if missing_apps(detect(app.home), personal, app.features, unified=unified):
            install_menu()
        else:
            start()

    egress_only = False
    mixed_egress = False
    egress_ready = False
    auto_opened_egress = False

    def open_ready_browser():
        import egress_setup
        result = egress_setup.open_egress_browser(app.line, home=app.home)
        if not result.get('ok'):
            messagebox.showerror('专属浏览器', '专属浏览器未能打开，请检查固定出口设置。', parent=root)

    def open_egress_panel():
        import egress_ui
        egress_ui.open_egress_dialog(
            root,
            app.line,
            app.route,
            initial_key=initial_key,
            saved_key_getter=lambda: app.read_device(app.name),
            archive_path=Path(sys.argv[0]).resolve(),
            home=app.home,
            desktop_dir=app.desktop,
            menu_dir=app.menu,
        )

    def egress_only_home():
        nonlocal auto_opened_egress
        screen(
            '固定出口与专属浏览器',
            f'当前专线（{app.line}）为纯固定出口专线，无需配置 Codex / Claude。'
            '\n可直接一键配置专属固定出口 VPS、系统代理与隔离浏览器。',
        )
        button('打开固定出口与专属浏览器', open_egress_panel, True)
        button('安全清理固定出口', lambda: start(True))
        account_links()
        if not auto_opened_egress:
            auto_opened_egress = True
            root.after_idle(open_egress_panel)

    def show_project_report():
        from linux_project_view import open_project_report
        open_project_report(root)

    def show_catalog(back):
        try:
            clients = app.clients()
        except SetupError as exc:
            fail(exc.code)
            return
        if not clients:
            status = '尚未配置。完成授权后可在这里查看此来源的模型和对应客户端。'
        elif not clients.keys() - app.blocked.keys():
            status = '当前所有客户端都需要恢复配置，暂时没有可用的模型列表。'
        else:
            status = '以下是上次配置时保存的模型。权限有变化时，请重新检测并配置。'
        screen('模型与客户端', app.payment_label + '\n' + status)
        button('返回已应用的配置' if back is menu else '返回接入首页', back)
        from model_catalog import directory_lines
        note(MODEL_CATALOG_HINT)
        note('Claude Desktop 与 Claude Code 是不同的客户端。Claude Desktop 仅显示授权且兼容的模型。')
        portal_link('查看其他额度来源', f'https://{HOST}/access')
        if groups := configured_model_groups(clients, app.blocked):
            note('按客户端查看上次配置的模型', heading=True)
            for ids, labels in groups.items():
                note('、'.join(labels), heading=True)
                note('  ·  '.join(ids))
        if directory := directory_lines():
            note('平台模型目录 · 安装包快照', heading=True)
            note('此列表不代表当前 Key 已开通。')
            if prog == 'aurelis-setup':
                from unified_access import show_directory
                button('查看并刷新平台目录', lambda: show_directory(root))
            note('\n'.join(directory))
        if clients and app.blocked:
            note('配置待恢复：' + '、'.join(LABELS[n] for n in app.blocked))
        supported = compatible_clients(LABELS, personal, app.features, unified=unified)
        remaining = [LABELS[n] for n in LABELS if n in supported and n not in clients]
        if remaining:
            if unified and linux_continue.CLIENT not in app.detect_clients():
                remaining = [label for label in remaining if label != LABELS[linux_continue.CLIENT]]
            if remaining:
                note('其他客户端（取决于安装状态和模型协议）', heading=True)
                note('、'.join(remaining))

    def select_clients_screen(message=None):
        if unified:
            start(selecting=True)
            return
        found = app.detect_clients()
        supported = [name for name in LABELS if name in compatible_clients(found, personal, app.features, unified=unified)]
        if not supported:
            install_menu()
            return
        intro = message or (
            ('macOS' if sys.platform == 'darwin' else 'Linux')
            + ' 助手采用独立隔离目录，不会改写你的默认客户端配置。'
            '\n勾选本次要接入的客户端，未勾选的工具将保持原样不动。'
        )
        screen('按客户端选择配置', intro)
        selected = {}
        for name in supported:
            var = tk.BooleanVar(value=True)
            selected[name] = var
            tk.Checkbutton(
                panel, text=LABELS[name], variable=var, anchor='w', wraplength=width - 70,
                font=ui_theme.font(10), bg=P['surface'], activebackground=P['surface'],
                fg=P['ink'], selectcolor=P['surface'],
            ).pack(fill='x', pady=1)

        def proceed():
            chosen = [name for name, var in selected.items() if var.get()]
            if not chosen:
                select_clients_screen('请至少勾选一个要配置的客户端。')
                return
            start(selected_clients=chosen)

        button('按所选客户端开始配置', proceed, True)
        button('返回接入首页', home_screen)

    def home_screen():
        import client_scan
        found = app.detect_clients()
        supported = compatible_clients(found, personal, app.features, unified=unified)
        names = '、'.join(LABELS[name] for name in LABELS if name in supported)
        switch_found = find_cc_switch()
        claude = shutil.which('claude', path=executable_paths(app.home))
        notes = [
            ('接入方式：统一网关 https://aurelisapi.com/v1' if unified else
             '身份：个人账户' if personal else f'身份：团队 · {app.line}'),
            app.payment_label,
            '已检测到：' + (names or '暂无可由助手配置的工具'),
        ]
        try:
            existing_scan = client_scan.scan_existing_configs(
                app.home, None, app.line, unified=unified, personal=personal, os_name='posix',
            )
            if existing_scan.get('existing_any_groups'):
                existing_labels = '、'.join(
                    client_scan.GROUP_LABELS.get(g, g) for g in existing_scan['existing_any_groups']
                )
                notes.append(f'检测到原有客户端配置（{existing_labels}），助手采用独立隔离目录，不会改写默认配置。')
        except Exception:
            pass
        if claude:
            notes.append('Claude 已安装，使用官方账号')
        if claude and (unified or personal or 'claude-gpt' in app.features):
            notes.append('Key 支持 Messages 协议时，可从助手打开「Claude Code · GPT」。原登录与设置保持不变。')
        if switch_found:
            notes.append('CC Switch 已安装，可切换日常入口。助手管理带 AURELIS 名称的专用入口。')
        applied = usable = False
        try:
            clients = app.clients()
            applied, usable = bool(clients), bool(clients.keys() - app.blocked.keys())
        except SetupError:
            state = '本机配置需要检查'
        else:
            state = ('尚未配置' if not applied else '客户端配置需要恢复' if not usable else
                     '部分客户端的配置需要恢复' if app.blocked else
                     '配置已完成，可以打开客户端使用')
        screen('AURELIS 接入', '\n'.join([*notes, '状态：' + state]))
        action = '开始配置客户端' if unified else ('开始配置个人客户端' if personal else '开始配置企业客户端')
        if initial_key is None:
            if usable:
                action = '打开已配置的客户端'
            elif applied:
                action = '恢复客户端配置'
        if egress_ready and not supported:
            button('打开专属浏览器', open_ready_browser, True)
            button(action, use_assistant)
        else:
            button(action, use_assistant, True)
            if egress_ready:
                button('打开专属浏览器', open_ready_browser)
        tk.Label(
            panel, text='更多选项与排查', font=ui_theme.font(9),
            bg=P['surface'], fg=P['ink_dim'], anchor='w',
        ).pack(fill='x', pady=(12, 2))
        if supported:
            button('按客户端选择配置', select_clients_screen)
        if not personal and route:
            button('固定出口与专属浏览器', open_egress_panel)
        if unified:
            import claude_local
            button('Claude 本地环境', lambda: claude_local.show(root))
            import assistant_update
            button('检查并更新 · ' + assistant_update.VERSION, lambda: assistant_update.dialog(root))
        button('查看模型与客户端', lambda: show_catalog(home_screen))
        if switch_found:
            button('使用 CC Switch 管理默认配置', cc_switch)
        button('查看本地项目状态', show_project_report)
        if not supported:
            button('查找或安装客户端', install_menu)
        if app.manifest.is_file() or app.pending.is_file():
            button('安全清理此接入', lambda: start(True))
        elif not personal:
            try:
                import egress_setup
                if egress_setup.load_egress_state(app.line, home=app.home):
                    button('安全清理固定出口', lambda: start(True))
            except Exception:
                pass
        account_links()

    def app_picker(detected, checked=None):
        import app_center
        import linux_chatgpt

        replacing = False
        try:
            configured = app.clients()
            replacing = bool(configured and initial_key is not None and initial_key != app.read_device(app.name))
        except SetupError as exc:
            if exc.code not in ('AUTH_REQUIRED', 'AUTH_DENIED'):
                fail(exc.code)
                return
            if initial_key is None:
                key_screen(denied=exc.code == 'AUTH_DENIED')
                return
            replacing = True
        if replacing:
            # The old installation cannot establish readiness for a replacement key.
            # Keep all ownership checks in setup and never open a client with the old key.
            configured = {}
        supported = compatible_clients(linux_apps.APPS, personal, app.features, unified=True)
        rows = []
        for name, item in linux_apps.APPS.items():
            if name not in supported:
                continue
            label = LABELS[name]
            failure = install_failures.get(name, '')
            if name == 'pi-desktop' and (name in detected or linux_apps.can_install(name)):
                if libraries := pi_desktop_missing_libraries(app.home, detected.get(name)):
                    rows.append(app_center.AppRow(name, label, 'blocked', PI_DESKTOP_RUNTIME_HINT,
                        action=lambda missing=libraries: show_pi_desktop_runtime_details(root, missing),
                        action_label='查看详情'))
                    continue
                if failure == PI_DESKTOP_RUNTIME_HINT:
                    install_failures.pop(name, None)
                    failure = ''
            if name in detected:
                if name in configured and name in app.blocked:
                    rows.append(app_center.AppRow(name, label, 'blocked', '原接入配置需要恢复。',
                        action=lambda n=name: start(restore=n, selected_clients=(n,)), action_label='恢复'))
                elif name in configured:
                    rows.append(app_center.AppRow(name, label, 'ready',
                        action=lambda n=name: open_client(n, project if n in PROJECT_CLIENTS else None),
                        action_label='打开'))
                else:
                    rows.append(app_center.AppRow(name, label, 'installed', failure))
            elif linux_apps.can_install(name):
                detail = failure
                if not detail and name == 'chatgpt':
                    detail = '安装时需确认管理员权限。'
                if not detail and name == 'pi-desktop' and 'pi' not in detected:
                    detail = '同时安装 Pi CLI。'
                rows.append(app_center.AppRow(name, label, 'install', detail,
                                              size_mb=530 if name == 'chatgpt' else None))
            else:
                reason = (linux_chatgpt.install_blocker() if name == 'chatgpt'
                          else linux_apps.unavailable_reason(name))
                detail = '\n'.join(part for part in (failure, reason) if part)
                if linux_apps.can_download_installer(name):
                    def run_installer(n=name, lbl=label):
                        nonlocal busy
                        if busy:
                            return
                        busy = True
                        screen('正在准备官方安装包', f'正在为 {lbl} 下载并打开官方安装器，请稍候…')
                        def worker():
                            try:
                                result = linux_apps.install_desktop_installer(app.home, n)
                                events.put(('installer_ok', result))
                            except linux_apps.InstallError as exc:
                                events.put(('installer_err', str(exc)))
                            except Exception:
                                events.put(('installer_err', '下载或打开官方安装器失败，请稍后重试。'))
                        def poll_installer():
                            nonlocal busy
                            try:
                                if not root.winfo_exists():
                                    return
                            except tk.TclError:
                                return
                            try:
                                tag, payload = events.get_nowait()
                            except queue.Empty:
                                try:
                                    root.after(120, poll_installer)
                                except tk.TclError:
                                    return
                                return
                            busy = False
                            if tag == 'installer_ok':
                                messagebox.showinfo('官方安装器', payload.get('message') or '已完成，请点击「重新检测」。', parent=root)
                            else:
                                messagebox.showerror('官方安装器', str(payload), parent=root)
                            start(selecting=True)
                        threading.Thread(target=worker, daemon=True).start()
                        root.after(120, poll_installer)
                    rows.append(app_center.AppRow(name, label, 'manual', detail,
                        action=run_installer, action_label='自动下载并打开安装器'))
                elif reason and name in ('claude-desktop', 'workbuddy') and sys.platform != 'darwin':
                    rows.append(app_center.AppRow(name, label, 'manual', detail))
                else:
                    rows.append(app_center.AppRow(name, label, 'manual', detail,
                        action=lambda url=item.url: app_center.show_instructions(root, url), action_label='打开安装说明'))

        def apply(selected):
            available = {row.id for row in rows if row.state in ('install', 'installed')}
            chosen = tuple(dict.fromkeys(name for name in selected if name in available))
            if chosen:
                install_selected(chosen, detected=detected)

        if install_failures:
            status = '部分应用安装未完成。已选中可重试的应用，其他应用可继续使用。'
        elif replacing:
            status = '请选择要重新接入的应用。验证通过后将更新本机共用的授权码。'
        elif configured:
            status = '打开已接入的应用，或选择要添加的应用。'
        else:
            status = '选择你想使用的应用。助手会为已选应用安装所需组件并配置接入。'
        screen('应用中心', status)
        if checked is None:
            checked = install_failures or ([] if configured else None)
        app_center.render(panel, rows, on_apply=apply, checked=checked,
                          on_refresh=lambda current: start(selecting=True, selected_clients=tuple(current)),
                          on_more=(lambda: menu(expanded=True)) if configured else home_screen).pack(fill='x', expand=True)
        ui_theme.center_window(root)

    def install_menu(message=None, *, detected=None, checked=()):
        if unified:
            if detected is None:
                start(selecting=True)
            else:
                app_picker(detected)
            return
        if detected is None:
            detected = app.detect_clients()
        choices = missing_apps(detected, personal, app.features, unified=unified)
        ready = compatible_clients(detected, personal, app.features, unified=unified)
        automatic, manual = [], []
        for name in choices:
            (automatic if linux_apps.can_install(name) else manual).append(name)
        if not message:
            if ready:
                message = '已检测到 ' + '、'.join(LABELS[name] for name in LABELS if name in ready) + '。'
            else:
                message = '这台电脑还没有可接入的应用。'
                if automatic:
                    message += '勾选后由助手安装并继续接入。'
                elif manual:
                    message += '请先按下方说明安装，再回来重新检测。'
        screen('安装客户端' if ready else '选择要接入的应用', message)
        if ready:
            button('直接配置已安装的客户端', start, not checked)
        selected = {}

        def checked_apps():
            return [name for name, value in selected.items() if value.get()]

        def official():
            checked = checked_apps()
            screen('官方安装命令', '以下命令由软件发布方提供，在终端运行后返回助手重新检测。npm 命令需要 Node.js，并会全局安装。')
            button('返回安装列表', lambda: install_menu(detected=detected, checked=checked))
            for name in choices:
                item = linux_apps.APPS[name]
                if item.command:
                    note(item.label, True)
                    note(item.url)
                    note(item.command)
                    button('复制 ' + item.label + ' 命令', lambda cmd=item.command: (
                        root.clipboard_clear(), root.clipboard_append(cmd)))
            button('重新检测并配置', start, True)

        if automatic:
            note('可自动安装', True)
        for heading, desktop_app in [('桌面 App', True), ('命令行 CLI', False)]:
            group = [name for name in automatic if (name in GUI) == desktop_app]
            if not group:
                continue
            note(heading)
            for name in group:
                item = linux_apps.APPS[name]
                value = tk.BooleanVar(value=name in checked)
                selected[name] = value
                label = item.label
                if name == 'pi-desktop':
                    label += '（独立项目' + ('，同时安装 Pi CLI' if 'pi' not in detected else '') + '）'
                if name == 'chatgpt':
                    label += ' · 约 530 MB，需管理员确认'
                tk.Checkbutton(panel, text=label, variable=value, anchor='w', wraplength=width - 70,
                               font=ui_theme.font(10), bg=P['surface'], activebackground=P['surface'],
                               fg=P['ink'], selectcolor=P['surface']).pack(fill='x')
        if selected:
            button('安装并继续接入', lambda: install_selected(checked_apps(), detected=detected),
                   bool(checked) or not ready)
            note('CLI 安装在当前用户目录，必要时会自动安装 Node.js。')
        if manual or not ready:
            button('安装后重新检测', start, not selected)
        if manual:
            note('手动安装', True)
            note('下列应用需要按官方说明安装。完成后，回来点击「安装后重新检测」。')
            for name in manual:
                item = linux_apps.APPS[name]
                reason = ''
                if name == 'chatgpt':
                    import linux_chatgpt
                    reason = linux_chatgpt.install_blocker()
                else:
                    reason = linux_apps.unavailable_reason(name)
                if linux_apps.can_download_installer(name):
                    def download_manual(n=name, lbl=item.label):
                        nonlocal busy
                        if busy:
                            return
                        busy = True
                        screen('正在准备官方安装包', f'正在为 {lbl} 下载并打开官方安装器，请稍候…')
                        def worker():
                            try:
                                res = linux_apps.install_desktop_installer(app.home, n)
                                events.put(('installer_ok', res))
                            except linux_apps.InstallError as exc:
                                events.put(('installer_err', str(exc)))
                            except Exception:
                                events.put(('installer_err', '下载或打开官方安装器失败，请稍后重试。'))
                        def poll_installer():
                            nonlocal busy
                            try:
                                if not root.winfo_exists():
                                    return
                            except tk.TclError:
                                return
                            try:
                                tag, payload = events.get_nowait()
                            except queue.Empty:
                                try:
                                    root.after(120, poll_installer)
                                except tk.TclError:
                                    return
                                return
                            busy = False
                            if tag == 'installer_ok':
                                messagebox.showinfo('官方安装器', payload.get('message') or '已完成，请重新检测。', parent=root)
                            else:
                                messagebox.showerror('官方安装器', str(payload), parent=root)
                            start(selecting=True)
                        threading.Thread(target=worker, daemon=True).start()
                        root.after(120, poll_installer)
                    button(item.label + ' · 自动下载并打开安装器', download_manual)
                elif item.command:
                    button(item.label + ' · 查看官方命令', official)
                elif reason and name in ('claude-desktop', 'workbuddy') and sys.platform != 'darwin':
                    note(item.label, True)
                else:
                    portal_link(item.label + ' · 官方安装说明', item.url)
                if reason:
                    note(reason)
        if any(linux_apps.APPS[name].command for name in choices):
            button('查看官方安装命令', official)
        if app.manifest.is_file():
            button('返回已配置的客户端', menu)
        button('返回接入首页', home_screen)
        # The progress window is shorter than the picker. Keep all controls reachable
        # even when no window manager constrains the resized dialog.
        root.update_idletasks()
        if root.winfo_y() + root.winfo_reqheight() > root.winfo_screenheight() - 24:
            ui_theme.center_window(root)

    def install_selected(selected, *, detected=None):
        nonlocal busy, initial_key
        if busy:
            return
        if not selected:
            install_menu('请先勾选要安装的桌面 App 或 CLI。', detected=detected)
            return
        to_install = [name for name in selected if name not in (detected or {})] if unified else selected
        if unified and not to_install:
            start(selected_clients=selected)
            return
        busy = True
        supplied = initial_key

        def show_installing():
            screen('正在安装客户端', '正在安装 ' + '、'.join(LABELS[name] for name in to_install)
                   + '。安装完成后会重新检测，请保持窗口打开。')

        if unified:
            screen('正在准备所选应用', '安装完成后会自动检测并接入，请保持窗口打开。')
            progress = ui_theme.OnboardingProgress(panel)
            progress.update_stage('authorize')
            ui_theme.center_window(root)
        else:
            show_installing()

        def work():
            if unified:
                try:
                    credential = supplied if supplied is not None else app.read_device(app.name)
                    prepare_unified(credential, fetch=get_json, probe_v1beta=False)
                except SetupError as exc:
                    events.put(('authorization', exc.code))
                    return
                except Exception:
                    events.put(('authorization', 'CONFIG_CONFLICT'))
                    return
            try:
                failed = (install_selected_clients(
                    app.home, to_install, personal, app.features, unified=True,
                    progress=lambda detail: events.put(('installing', detail)))
                          if unified else install_selected_clients(app.home, to_install, personal, app.features))
            except Exception:
                failed = dict.fromkeys(to_install, '安装未完成，请重试。')
            events.put(('result', failed))

        def resume_with_key(key):
            nonlocal initial_key
            initial_key = key
            install_selected(selected, detected=detected)

        def finished():
            nonlocal busy, initial_key
            try:
                stage, result = events.get_nowait()
            except queue.Empty:
                root.after(100, finished)
                return
            if stage == 'installing':
                progress.update_stage('install', result)
                root.after(100, finished)
                return
            busy = False
            if stage == 'authorization':
                if result in ('AUTH_REQUIRED', 'AUTH_DENIED'):
                    initial_key = None
                    key_screen(submit_key=resume_with_key, denied=result == 'AUTH_DENIED')
                else:
                    screen('授权验证未完成', guidance(result, personal, unified=unified)[1])
                    button('重试验证授权', lambda: install_selected(selected, detected=detected), True)
                    button('返回应用中心', lambda: start(selecting=True, selected_clients=selected))
                return
            missing = result
            if unified:
                for name in selected:
                    install_failures.pop(name, None)
                # Implicit dependencies are part of the parent's retry, never a new selection.
                install_failures.update((name, missing[name]) for name in selected if name in missing)
                successful = tuple(name for name in selected if name not in missing)
                if successful:
                    start(selected_clients=successful)
                else:
                    start(selecting=True)
                return
            if missing:
                install_menu('\n'.join(LABELS[name] + ' · ' + reason for name, reason in missing.items()),
                             checked=missing)
                repair_links('INSTALL_FAILED', [LABELS[name] for name in missing], primary=False)
            else:
                start()

        threading.Thread(target=work, daemon=True).start()
        root.after(100, finished)

    def key_screen(restore=None, selected_clients=None, *, submit_key=None, denied=False):
        title = '输入授权码（AURELIS Key）' if unified else ('输入个人 API Key' if personal else '输入企业设备 Key')
        summary = '授权验证未通过，请检查并重新输入。\n' if denied else ''
        screen(title, summary + app.key_source + '\n授权码仅保存在你的本机，绝不读取本地文件或改动原有配置。')
        value = ttk.Entry(panel, show='●', font=ui_theme.font(11), style='Aurelis.TEntry')
        ui_theme.bind_authorization_select_all(value)
        value.pack(fill='x', pady=6, ipady=6)
        value.focus_set()

        def submit(_event=None):
            if key := value.get().strip():
                if submit_key is not None:
                    submit_key(key)
                else:
                    start(False, key, restore, selected_clients=selected_clients,
                          selecting=unified and restore is None and selected_clients is None)

        value.bind('<Return>', submit)
        button('继续配置', submit, True)
        note('还没有 Key？' + ('在 API Key 页面创建：' if (personal or unified) else '查看企业专线页面，或联系贵司管理员：') + app.key_url)
        portal_link('打开 API Key 页面' if (personal or unified) else '打开企业专线页面', app.key_url)
        button('返回接入首页', home_screen)

    def poll(cleanup, restore, selected_clients, progress, supplied):
        nonlocal busy, egress_only, initial_key
        try:
            kind, value, detail, diagnosis = events.get_nowait()
        except queue.Empty:
            root.after(60, poll, cleanup, restore, selected_clients, progress, supplied)
            return
        if kind == 'progress':
            progress.update_stage(value, detail)
            root.after_idle(poll, cleanup, restore, selected_clients, progress, supplied)
            return
        code, skipped = value, detail
        busy = False
        if kind == 'scan-failed':
            initial_key = supplied
            screen('接入未完成', guidance(code, personal, unified=True)[1])
            if diagnosis:
                note(diagnosis)
            button('重试', lambda: start(selecting=True, selected_clients=selected_clients), True)
            button('返回接入首页', home_screen)
            return
        if code in ('CHOOSE_APPS', 'NO_APPS'):
            # Keep the credential in memory while the user chooses and installs clients.
            initial_key = supplied
            if unified:
                app_picker(detail, selected_clients)
            else:
                install_menu(detected=detail)
            return
        if not cleanup and (code in ('NETWORK', 'SERVICE_BUSY', 'EGRESS_ONLY', 'EGRESS_READY', 'EGRESS_SETUP')
                            or (progress is not None and code and code not in ('AUTH_REQUIRED', 'AUTH_DENIED'))):
            initial_key = supplied
        if code == 'EGRESS_ONLY' and not cleanup:
            egress_only = True
            egress_only_home()
        elif code == 'EGRESS_READY' and not cleanup:
            screen('专属浏览器已就绪', '固定出口已经配置并验证，可以直接打开专属浏览器。')
            button('打开专属浏览器', open_ready_browser, True)
            button('安装其他客户端', install_menu)
            button('一键清理此接入', lambda: start(True))
        elif code == 'EGRESS_SETUP' and not cleanup:
            screen('固定出口尚未就绪', '请重试固定出口配置，或打开更多设置检查网络。')
            button('重试', lambda: start(selected_clients=selected_clients), True)
            button('固定出口设置', open_egress_panel)
            button('一键清理此接入', lambda: start(True))
        elif code == 'AUTH_REQUIRED' and not cleanup:
            key_screen(restore, selected_clients=selected_clients)
        elif code:
            if code == 'PARTIAL' and unified and selected_clients:
                selected_clients = tuple(name for name in selected_clients if LABELS[name] in skipped) or selected_clients
            fail('CLEANUP' if cleanup else code, skipped, restore=restore, selected_clients=selected_clients,
                 diagnosis=diagnosis)
        elif cleanup:
            screen('已清理本机接入', '受管配置已恢复，客户端的聊天记录和个人设置保留。服务端授权仍需在对应账户或团队页面管理。'
                   + saved_notice(app.saved, app.left))
            button('关闭', root.destroy, True)
        elif unified and selected_clients is not None:
            if install_failures:
                start(selecting=True)
            else:
                menu()
        else:
            menu()

    def start(cleanup=False, supplied=None, restore=None, selected_clients=None, *, selecting=False):
        nonlocal busy, initial_key, attempted_diagnosis
        if busy:
            return
        if selecting or selected_clients is None:
            attempted_diagnosis = False
        if not cleanup:
            if supplied is None:
                supplied = initial_key
            initial_key = None
        busy = True
        screen('正在清理' if cleanup else '正在接入',
               '正在核对本机配置，请保持窗口打开。')
        progress = None
        if unified and not cleanup and restore is None and (supplied or selecting or selected_clients is not None):
            progress = ui_theme.OnboardingProgress(panel)
            progress.update_stage('detect', '正在识别可接入的应用')

        def emit(stage, detail=''):
            events.put(('progress', stage, detail, ''))

        def diagnose_failure(code, clients, stage):
            nonlocal attempted_diagnosis
            if progress is None or attempted_diagnosis or not code or code == 'NO_APPS':
                return '', False
            try:
                local = local_failure(code)
                if local:
                    return local, False
                import onboarding
                if onboarding.needs_agent(code, supplied):
                    attempted_diagnosis = True
                    emit('diagnose', '正在核对异常原因')
                    result = onboarding.diagnose(code, supplied, platform='linux', clients=clients, stage=stage)
                    if result == onboarding.RESCAN:
                        return '', stage == 'detect' and code == 'INTERNAL'
                    return result, False
            except Exception:
                # The original recovery controls remain available if diagnosis fails.
                pass
            return '', False

        def finish(code=None, skipped=(), *, diagnosis=''):
            kind = 'scan-failed' if selecting and code != 'CHOOSE_APPS' else 'result'
            events.put((kind, code, skipped, diagnosis))

        discovered = None

        def scan():
            nonlocal discovered
            discovered = app.detect_clients()
            return tuple(sorted(compatible_clients(
                discovered, personal, app.features, unified=unified)))

        def work():
            nonlocal egress_ready
            clients = ()
            if not cleanup:
                try:
                    clients = scan_clients(scan) if progress is not None else scan()
                except SetupError as exc:
                    finish(exc.code)
                    return
                except Exception:
                    diagnosis, rescan = diagnose_failure('INTERNAL', (), 'detect')
                    if not rescan:
                        finish('INTERNAL', diagnosis=diagnosis)
                        return
                    emit('repair', '正在重新检测已安装的应用')
                    try:
                        clients = scan()
                    except SetupError as exc:
                        finish(exc.code)
                        return
                    except Exception:
                        finish('INTERNAL')
                        return
            try:
                if selecting:
                    finish('CHOOSE_APPS', discovered)
                    return
                if not cleanup and not clients and not mixed_egress:
                    finish('NO_APPS', discovered)
                    return
                if not cleanup and mixed_egress:
                    egress_ready = False
                    import egress_setup
                    try:
                        egress_setup.ensure_mixed_egress(
                            app.line, app.route, supplied or app.read_device(app.name),
                            home=app.home, archive_path=Path(sys.argv[0]).resolve(),
                            desktop_dir=app.desktop, menu_dir=app.menu,
                        )
                    except SetupError as exc:
                        if exc.code in ('AUTH_REQUIRED', 'AUTH_DENIED', 'UNTRUSTED'):
                            raise
                    except Exception:
                        pass
                    else:
                        egress_ready = True
                    if not clients:
                        finish('EGRESS_READY' if egress_ready else 'EGRESS_SETUP')
                        return
                if cleanup and not personal and not app.manifest.is_file() and not app.pending.is_file():
                    import egress_setup
                    egress_setup.cleanup_egress(app.line, home=app.home)
                    finish()
                    return
                setup_kwargs = {}
                if restore:
                    setup_kwargs['restore'] = restore
                if selected_clients is not None:
                    setup_kwargs['selected_clients'] = selected_clients
                    if unified:
                        setup_kwargs['preserve_unselected'] = True
                if progress is not None:
                    setup_kwargs.update(progress=emit, discovered=discovered)
                _, skipped = app.run(cleanup=True) if cleanup else app.setup(merge, supplied, **setup_kwargs)
                code = 'PARTIAL' if skipped else None
            except SetupError as exc:
                if not cleanup and exc.code == 'UNTRUSTED' and _is_linux_egress_only_line(app, personal=personal, unified=unified, local=local):
                    finish('EGRESS_ONLY')
                    return
                code, skipped = exc.code, ()
            except Exception:
                code, skipped = 'INTERNAL', ()
            diagnosis, _ = diagnose_failure(code, clients, 'configure')
            finish(code, skipped, diagnosis=diagnosis)
        threading.Thread(target=work, daemon=True).start()
        root.after(60, poll, cleanup, restore, selected_clients, progress, supplied)

    if args == ['--menu']:
        if unified:
            root.after_idle(lambda: start(selecting=True))
        else:
            menu()
    elif args == ['--cleanup']:
        start(True)
    elif len(args) in (2, 3) and args[0] == '--launch' and args[1] in LABELS:
        try:
            if unified and args[1] == 'pi-desktop':
                item = app.clients().get('pi-desktop')
                if item and 'pi-desktop' not in app.blocked:
                    if libraries := pi_desktop_missing_libraries(app.home, item['executable']):
                        root.wait_window(show_pi_desktop_runtime_details(root, libraries))
                        root.destroy()
                        return 2
            return app.launch(args[1], desktop_entry=True, project=args[2] if len(args) == 3 else None) or 0
        except ProjectLaunchError as exc:
            messagebox.showerror('项目文件夹', str(exc), parent=root)
            return 2
        except SetupError as exc:
            fail(exc.code)
        except KeyError:
            fail(app.unconfigured(args[1]))
        except (OSError, ValueError, TypeError):
            fail('CLIENT_MISSING')
    elif not args:
        if not personal and not unified and not local and initial_key is not None and _is_linux_egress_only_line(app, personal=personal, unified=unified, local=local):
            egress_only = True
            egress_only_home()
        else:
            if not personal and not unified and not local and initial_key is not None and route:
                import egress_setup
                try:
                    mixed_egress = egress_setup.is_mixed_egress_line(line, route, 'linux')
                except (SetupError, OSError, ValueError):
                    pass
            if unified and (initial_key is not None or app.manifest.is_file()):
                root.after_idle(lambda: start(selecting=True))
            elif mixed_egress or initial_key is not None:
                root.after_idle(start)
            else:
                home_screen()
    else:
        return 2
    def _present():
        ui_theme.center_window(root)
        ui_theme.bring_to_front(root)

    root.after_idle(_present)
    root.mainloop()
    return 0
