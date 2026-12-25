"""Discover supported Windows clients and install explicitly selected apps."""

from dataclasses import dataclass
import fnmatch
import os
from pathlib import Path
import platform
import re
import stat
import subprocess
import tempfile
import webbrowser


@dataclass(frozen=True)
class App:
    id: str
    label: str
    url: str
    method: str
    package: str = ''
    command: str = ''
    personal: bool = False

    @property
    def instructions(self):
        return {
            'winget': '由 Windows 软件包管理器安装。支持后台静默自动安装；若不可用将自动打开官网。',
            'msstore': '由 Windows 软件包管理器（微软商店）自动安装；若不可用将自动打开官方商店页面。',
            'npm': '通过官方 npm 软件包安装。需要相容版本的 Node.js 和 npm（一键全部安装时可自动补装/升级 LTS）。',
            'browser': '打开官方安装页面。安装完成后返回接入助手重新检测。',
        }[self.method]


NODE_URL = 'https://nodejs.org/en/download'
APPS = (
    # https://github.com/microsoft/winget-pkgs/tree/master/manifests/o/OpenAI/Codex
    App('codex-cli', 'Codex CLI', 'https://learn.chatgpt.com/docs/codex/cli',
        'winget', 'OpenAI.Codex', 'codex', personal=True),
    # https://learn.chatgpt.com/docs/windows/windows-app
    App('codex-desktop', 'Codex 桌面版（ChatGPT）',
        'https://apps.microsoft.com/detail/9plm9xgg6vks', 'msstore', '9PLM9XGG6VKS'),
    App('pi-cli', 'Pi CLI', 'https://docs.pi.dev/latest/quickstart',
        'npm', '@earendil-works/pi-coding-agent', 'pi', personal=True),
    App('pi-desktop', 'Pi Desktop', 'https://pi-desktop.com/#install', 'browser'),
    # https://github.com/anomalyco/opencode/pull/54808
    App('opencode-cli', 'OpenCode CLI', 'https://opencode.ai/docs/#cli',
        'winget', 'Anomaly.OpenCode', 'opencode', personal=True),
    App('opencode-desktop', 'OpenCode 桌面版', 'https://opencode.ai/docs/#desktop',
        'winget', 'Anomaly.OpenCode.Desktop'),
    App('dsh', 'DeepSeek Harness CLI', 'https://github.com/deepseek-ai/deepseek-harness#run-from-npm',
        'npm', '@deepseek-ai/dsh', 'dsh', personal=True),
    App('gemini', 'Gemini CLI',
        'https://github.com/google-gemini/gemini-cli/blob/main/docs/get-started/installation.mdx',
        'npm', '@google/gemini-cli', 'gemini'),
    App('agy', 'Antigravity CLI', 'https://antigravity.google/docs/getting-started/?tab=cli',
        'browser', command='agy'),
    App('agy-desktop', 'Antigravity Desktop', 'https://antigravity.google/download',
        'winget', 'Google.Antigravity'),
    App('claude-gpt', 'Claude Code · GPT', 'https://code.claude.com/docs/en/setup',
        'winget', 'Anthropic.ClaudeCode', personal=True),
    App('newmax', 'NewMax', 'https://www.newmax.cc/download', 'browser'),
    App('workbuddy', 'WorkBuddy', 'https://www.workbuddy.cn', 'browser'),
    App('claude-desktop', 'Claude Desktop', 'https://claude.ai/download',
        'winget', 'Anthropic.Claude'),
)
_BY_ID = {app.id: app for app in APPS}


def _registry_paths():
    if os.name != 'nt':
        return ()
    import winreg

    paths = []
    keys = (
        (winreg.HKEY_LOCAL_MACHINE, r'SYSTEM\CurrentControlSet\Control\Session Manager\Environment'),
        (winreg.HKEY_CURRENT_USER, 'Environment'),
    )
    for root, key in keys:
        try:
            with winreg.OpenKey(root, key) as handle:
                raw, kind = winreg.QueryValueEx(handle, 'Path')
            if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                paths.extend(winreg.ExpandEnvironmentStrings(raw).split(os.pathsep))
        except OSError:
            continue
    return paths


def _directories(home):
    local = Path(os.environ.get('LOCALAPPDATA') or home / 'AppData/Local')
    roaming = Path(os.environ.get('APPDATA') or home / 'AppData/Roaming')
    paths = [
        *os.environ.get('PATH', '').split(os.pathsep), *_registry_paths(),
        str(local / 'Microsoft/WindowsApps'), str(local / 'Microsoft/WinGet/Links'),
        str(roaming / 'npm'), str(local / 'agy/bin'), str(home / '.local/bin'),
        str(home / '.pi/bin'),
    ]
    for key in ('ProgramFiles', 'ProgramFiles(x86)'):
        if directory := os.environ.get(key):
            paths.extend(str(Path(directory) / name) for name in ('nodejs', 'WinGet/Links'))

    seen = set()
    for raw in paths:
        path = Path(raw.strip().strip('"'))
        key = os.path.normcase(str(path))
        if path.is_absolute() and key not in seen:
            seen.add(key)
            yield path


def refresh_path(home=None):
    """Refresh command discovery in this process after an external install."""
    value = os.pathsep.join(str(directory) for directory in _directories(home or Path.home()))
    os.environ['PATH'] = value
    return value


def _probe_file(path):
    """Skip inaccessible discovery candidates such as blocked WinGet links."""
    try:
        return path.is_file()
    except OSError as exc:
        if isinstance(exc, PermissionError) or getattr(exc, 'winerror', None) == 448 or exc.errno == 448:
            return False
        raise


def _registered_winget_cli(name, home):
    """Find the registered WinGet binary independently of its portable command link."""
    if name not in ('codex', 'opencode') or os.name != 'nt' or home != Path.home():
        return None
    import winreg

    arch = {'amd64': 'x86_64', 'x86_64': 'x86_64',
            'arm64': 'aarch64', 'aarch64': 'aarch64'}.get(platform.machine().casefold())
    if not arch:
        return None
    app = _BY_ID[name + '-cli']
    package = app.package + '_Microsoft.Winget.Source_8wekyb3d8bbwe'
    executable = f'codex-{arch}-pc-windows-msvc.exe' if name == 'codex' else 'opencode.exe'
    key = rf'Software\Microsoft\Windows\CurrentVersion\Uninstall\{package}'
    rules = (
        (winreg.HKEY_CURRENT_USER,
         Path(os.environ.get('LOCALAPPDATA') or home / 'AppData/Local') / 'Microsoft/WinGet/Packages'),
        (winreg.HKEY_LOCAL_MACHINE,
         Path(os.environ.get('ProgramFiles') or r'C:\Program Files') / 'WinGet/Packages'),
    )
    for hive, packages in rules:
        try:
            with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as handle:
                location, kind = winreg.QueryValueEx(handle, 'InstallLocation')
                if kind != winreg.REG_SZ or not location:
                    continue
            binary_dir = packages / package
            if Path(location) != binary_dir or not binary_dir.is_absolute() or '..' in binary_dir.parts:
                continue
            directory_meta = binary_dir.lstat()
            if (not stat.S_ISDIR(directory_meta.st_mode)
                    or directory_meta.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or binary_dir.resolve(strict=True) != binary_dir):
                continue
            candidate = binary_dir / executable
            meta = candidate.lstat()
            if stat.S_ISREG(meta.st_mode) and not meta.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return candidate
        except (OSError, TypeError, ValueError):
            continue
    return None


def command_path(name, home=None):
    """Find an absolute executable or npm shim without searching the working directory."""
    if not re.fullmatch(r'[A-Za-z0-9-]+', name):
        return None
    home = home or Path.home()
    for directory in _directories(home):
        for suffix in ('.exe', '.cmd'):
            candidate = directory / (name + suffix)
            if _probe_file(candidate):
                return candidate
    return _registered_winget_cli(name.casefold(), home)


def _powershell():
    root = os.environ.get('SystemRoot')
    if root and Path(root).is_absolute():
        return Path(root) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    return None


_APP_ID_PATTERN = re.compile(r'^[A-Za-z0-9._*!-]+$')
_EXTRA_DESKTOP_SPECS = {
    'antigravity-desktop': (
        ('Programs/antigravity', 'Antigravity', 'Programs/Antigravity'),
        ('Antigravity.exe',),
        ('Antigravity',),
        ('Google.Antigravity', 'electron.app.Antigravity'),
    ),
    'workbuddy': (
        ('Programs/WorkBuddy', 'WorkBuddy', 'Programs/Tencent/WorkBuddy'),
        ('WorkBuddy.exe',),
        ('WorkBuddy',),
        (),
    ),
    'cc-switch': (
        ('Programs/CC Switch', 'CC Switch'),
        ('cc-switch.exe', 'CC Switch.exe'),
        ('CC Switch',),
        ('com.ccswitch.desktop',),
    ),
    'cursor': (
        ('Programs/cursor', 'Cursor', 'Programs/Cursor'),
        ('Cursor.exe',),
        ('Cursor',),
        (),
    ),
    'pi-desktop': (
        ('Programs/Pi Desktop', 'Programs/pi-desktop', 'Pi Desktop', 'AurelisHub'),
        ('Pi Desktop.exe', 'pi-desktop.exe'),
        ('Pi Desktop',),
        (),
    ),
    'newmax': (
        ('Programs/NewMax', 'NewMax', 'Programs/NewmaxAI', 'NewmaxAI'),
        ('NewMax.exe',),
        ('NewMax',),
        ('cc.newmax.desktop',),
    ),
    'claude-desktop': (
        ('AnthropicClaude', 'Programs/Claude'),
        ('claude.exe', 'Claude.exe'),
        ('Claude',),
        ('AnthropicPBC.Claude_*!Claude', 'Claude_*!Claude'),
    ),
}


def start_app_ids():
    """Fetch all installed Start Menu / MSIX AppIDs in a single PowerShell call."""
    if os.name != 'nt' or not (powershell := _powershell()):
        return frozenset()
    try:
        result = subprocess.run(
            [str(powershell), '-NoProfile', '-NonInteractive', '-Command',
             'Get-StartApps | ForEach-Object { $_.AppID }'],
            capture_output=True, timeout=12, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if result.returncode != 0:
            return frozenset()
        return frozenset(
            line.strip() for line in result.stdout.decode('utf-8', errors='ignore').splitlines()
            if line.strip()
        )
    except (OSError, subprocess.TimeoutExpired):
        return frozenset()


def _matches_app_ids(app_ids, patterns):
    lowered = tuple(pattern.lower() for pattern in patterns)
    return any(fnmatch.fnmatchcase(app_id.lower(), pattern)
               for app_id in app_ids for pattern in lowered)


def _start_app_exists(patterns, *, marker='APP_FOUND'):
    if (os.name != 'nt' or not patterns or not (powershell := _powershell())
            or not all(_APP_ID_PATTERN.fullmatch(p) for p in patterns)
            or not re.fullmatch(r'[A-Z0-9_]+', marker)):
        return False
    checks = ' -or '.join(f"$_.AppID -Like '{pattern}'" for pattern in patterns)
    command = f"if (Get-StartApps | Where-Object {{ {checks} }}) {{[Console]::Out.Write('{marker}'); exit 0}} else {{exit 1}}"
    try:
        result = subprocess.run(
            [str(powershell), '-NoProfile', '-NonInteractive', '-Command', command],
            capture_output=True, timeout=12, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return result.returncode == 0 and result.stdout.strip() == marker.encode('ascii')
    except (OSError, subprocess.TimeoutExpired):
        return False


def _codex_desktop():
    # Match the production app identity even when the display name is ChatGPT.
    return _start_app_exists(('OpenAI.Codex_*!App',), marker='CODEX_FOUND')


def _install_roots(home):
    local = Path(os.environ.get('LOCALAPPDATA') or home / 'AppData/Local')
    roots = [local]
    roots.extend(Path(os.environ[key]) for key in ('ProgramFiles', 'ProgramFiles(x86)')
                 if os.environ.get(key))
    return roots


def _is_reparse(info, path):
    attrs = getattr(info, 'st_file_attributes', 0)
    reparse = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)
    return bool(attrs & reparse) or stat.S_ISLNK(info.st_mode) or path.is_symlink()


def _is_regular_file(path):
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and not _is_reparse(info, path)


def _no_reparse_between(root, target):
    current = target
    while current != root and current != current.parent:
        try:
            info = current.lstat()
        except OSError:
            return False
        if _is_reparse(info, current):
            return False
        if current != target and not stat.S_ISDIR(info.st_mode):
            return False
        current = current.parent
    return True


def _find_desktop_executable(home, folders, executables):
    for root in _install_roots(home):
        for folder in folders:
            for exe in executables:
                candidate = root / folder / exe
                if _is_regular_file(candidate) and _no_reparse_between(root, candidate):
                    return candidate
    return None


def _start_menu_shortcut(home, names):
    roaming = Path(os.environ.get('APPDATA') or home / 'AppData/Roaming')
    roots = [roaming]
    if data := os.environ.get('PROGRAMDATA'):
        roots.append(Path(data))
    for root in roots:
        start = root / 'Microsoft/Windows/Start Menu/Programs'
        for name in names:
            if _probe_file(start / (name + '.lnk')):
                return True
            for folder in names:
                if _probe_file(start / folder / (name + '.lnk')):
                    return True
    return False


def opencode_desktop_executable(home=None):
    home = home or Path.home()
    return _find_desktop_executable(
        home,
        ('OpenCode', 'OpenCode Desktop', 'Programs/OpenCode',
         'Programs/OpenCode Desktop', 'Programs/@opencodedesktop',
         'Programs/ai.opencode.desktop'),
        ('OpenCode.exe', 'OpenCode Desktop.exe', 'opencode-desktop.exe'),
    )


def opencode_desktop_sidecar(home=None):
    exe = opencode_desktop_executable(home)
    if exe is None:
        return None
    for sidecar in (exe.parent / 'resources' / 'opencode-cli.exe', exe.parent / 'opencode-cli.exe'):
        if _is_regular_file(sidecar) and _no_reparse_between(exe.parent, sidecar):
            return sidecar
    return None


def antigravity_desktop_executable(home=None):
    home = home or Path.home()
    folders, executables, _, _ = _EXTRA_DESKTOP_SPECS['antigravity-desktop']
    return _find_desktop_executable(home, folders, executables)


def pi_desktop_executable(home=None):
    home = home or Path.home()
    folders, executables, _, _ = _EXTRA_DESKTOP_SPECS['pi-desktop']
    return _find_desktop_executable(home, folders, executables)


def codex_desktop_executable(home=None):
    home = home or Path.home()
    if not is_installed('codex-desktop', home):
        return None
    local = Path(os.environ.get('LOCALAPPDATA') or home / 'AppData/Local')
    if not local.is_absolute():
        return None
    try:
        if local.exists() and _is_reparse(local.lstat(), local):
            return None
    except OSError:
        return None
    alias = local / 'Microsoft/WindowsApps/chatgpt-desktop.exe'
    if not _no_reparse_between(local, alias.parent):
        return None
    try:
        info = alias.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    tag = getattr(info, 'st_reparse_tag', 0)
    if _is_reparse(info, alias) and tag != 0x8000001B:
        return None
    return alias


def claude_desktop_executable(home=None):
    home = home or Path.home()
    folders, executables, _, _ = _EXTRA_DESKTOP_SPECS['claude-desktop']
    if exe := _find_desktop_executable(home, folders, executables):
        return exe
    if not is_installed('claude-desktop', home):
        return None
    local = Path(os.environ.get('LOCALAPPDATA') or home / 'AppData/Local')
    if not local.is_absolute():
        return None
    try:
        if local.exists() and _is_reparse(local.lstat(), local):
            return None
    except OSError:
        return None
    for name in ('claude-desktop-msstore.exe', 'claude-desktop.exe'):
        alias = local / 'Microsoft/WindowsApps' / name
        if not _no_reparse_between(local, alias.parent):
            continue
        try:
            info = alias.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        tag = getattr(info, 'st_reparse_tag', 0)
        if _is_reparse(info, alias) and tag != 0x8000001B:
            continue
        return alias
    return None


def _opencode_desktop(home):
    return (opencode_desktop_executable(home) is not None
            or _start_menu_shortcut(home, ('OpenCode', 'OpenCode Desktop')))


def desktop_client_installed(client_id, home=None, *, start_apps=None):
    spec = _EXTRA_DESKTOP_SPECS.get(client_id)
    if spec is None:
        return False
    home = home or Path.home()
    folders, executables, shortcuts, app_ids = spec
    if _find_desktop_executable(home, folders, executables) is not None:
        return True
    if _start_menu_shortcut(home, shortcuts):
        return True
    if not app_ids:
        return False
    if start_apps is not None:
        return _matches_app_ids(start_apps, app_ids)
    return _start_app_exists(app_ids)


def claude_code_executable(home):
    """The Claude desktop alias under WindowsApps is not the command-line app."""
    local = Path(os.environ.get('LOCALAPPDATA') or home / 'AppData/Local')
    locations = [home / '.local/bin', local / 'Microsoft/WinGet/Links']
    if program_files := os.environ.get('ProgramFiles'):
        locations.append(Path(program_files) / 'WinGet/Links')
    direct = next((p / 'claude.exe' for p in locations
                   if p.is_absolute() and _probe_file(p / 'claude.exe')), None)
    if direct is not None:
        return direct
    packages = local / 'Microsoft/WinGet/Packages'
    try:
        if packages.is_dir():
            for pkg in sorted(packages.glob('Anthropic.ClaudeCode_*'), reverse=True):
                candidate = pkg / 'claude.exe'
                if _probe_file(candidate):
                    return candidate
    except OSError:
        pass
    return None


def is_installed(app_id, home=None, *, start_apps=None):
    home = home or Path.home()
    app = _BY_ID.get(app_id)
    if app is None:
        return False
    if app_id == 'claude-gpt':
        return claude_code_executable(home) is not None
    if app.command:
        return command_path(app.command, home) is not None
    if app_id == 'codex-desktop':
        if start_apps is not None:
            return _matches_app_ids(start_apps, ('OpenAI.Codex_*!App',))
        return _codex_desktop()
    if app_id == 'agy-desktop':
        return desktop_client_installed('antigravity-desktop', home, start_apps=start_apps)
    if app_id == 'pi-desktop':
        return desktop_client_installed('pi-desktop', home, start_apps=start_apps)
    if app_id == 'newmax':
        from newmax_profile import find_windows
        return find_windows(home) is not None
    if app_id == 'workbuddy':
        from workbuddy_profile import find_windows
        return find_windows(home) is not None
    if app_id == 'claude-desktop':
        return desktop_client_installed('claude-desktop', home, start_apps=start_apps)
    return _opencode_desktop(home)


def detected_apps(personal=False, *, home=None, start_apps=None):
    return tuple(app for app in APPS if (not personal or app.personal)
                 and is_installed(app.id, home, start_apps=start_apps))


def missing_apps(personal=False, *, home=None):
    return tuple(app for app in APPS if (not personal or app.personal)
                 and not is_installed(app.id, home))


def _open(url):
    try:
        return 'opened' if webbrowser.open(url) else 'unavailable'
    except (OSError, webbrowser.Error):
        return 'unavailable'


def _installer_env():
    # Vendor installers do not need AURELIS credentials or Node injection hooks.
    return {
        name: value for name, value in os.environ.items()
        if not name.upper().startswith(('AURELIS_', 'NPM_CONFIG_'))
        and not name.upper().endswith(('_API_KEY', '_ACCESS_TOKEN', '_AUTH_TOKEN'))
        and name.upper() not in {'NODE_OPTIONS', 'NODE_PATH'}
    }


def _run(args, home, *, visible, timeout=None):
    flags = subprocess.CREATE_NEW_CONSOLE if visible else subprocess.CREATE_NO_WINDOW
    return subprocess.run(args, cwd=home, env=_installer_env(), creationflags=flags,
                          capture_output=not visible, timeout=timeout, check=False)


def _node_version_satisfies(package, stdout):
    match = re.fullmatch(rb'v(\d+)\.(\d+)\.(\d+)', stdout.strip())
    if not match:
        return False
    version = tuple(map(int, match.groups()))
    if package == '@deepseek-ai/dsh':  # npm 0.3.0-rc.2 package engines
        return ((24, 22, 3) <= version < (25, 0, 0)) or version >= (26, 13, 1)
    if package == '@earendil-works/pi-coding-agent':
        return version >= (22, 19, 0)
    return version >= (20, 0, 0)


def _node_tools(home):
    node = command_path('node', home)
    if node is None or node.suffix.lower() != '.exe':
        return None, None
    npm = command_path('npm', home)
    npm_dirs = [node.parent] + ([npm.parent] if npm else [])
    npm_cli = next((path for directory in npm_dirs
                    if _probe_file(path := directory / 'node_modules/npm/bin/npm-cli.js')), None)
    if npm_cli is None:
        return None, None
    return node, npm_cli


def node_status(package, home=None):
    """Inspect local Node.js/npm compatibility for an npm package without running npm."""
    home = home or Path.home()
    node, _ = _node_tools(home)
    if node is None:
        return 'missing', None
    try:
        version = _run([str(node), '--version'], home, visible=False, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return 'missing', None
    raw = version.stdout.strip()
    text = (raw.decode('ascii') if version.returncode == 0
            and re.fullmatch(rb'v\d+\.\d+\.\d+(?:-[A-Za-z0-9.]+)?', raw) else None)
    if version.returncode or not _node_version_satisfies(package, raw):
        return 'incompatible', text
    return 'ok', text


def _npm(app, home):
    node, npm_cli = _node_tools(home)
    if node is None or npm_cli is None:
        return 'node-required'
    version = _run([str(node), '--version'], home, visible=False, timeout=15)
    if version.returncode or not _node_version_satisfies(app.package, version.stdout):
        return 'node-required'
    roaming = Path(os.environ.get('APPDATA') or home / 'AppData/Roaming')
    prefix = roaming / 'npm'
    if not prefix.is_absolute():
        return 'failed'
    prefix.mkdir(parents=True, exist_ok=True)
    # Install to the current user's standard npm location and use npm's official registry.
    # Pi's publisher recommends disabling lifecycle scripts. The other packages
    # may require dependency lifecycle scripts.
    with tempfile.TemporaryDirectory(prefix='aurelis-npm-') as directory:
        user_config = Path(directory) / 'user.npmrc'
        global_config = Path(directory) / 'global.npmrc'
        user_config.touch()
        global_config.touch()
        args = [
            str(node), str(npm_cli), 'install', '--global', '--prefix', str(prefix),
            '--registry', 'https://registry.npmjs.org/', '--userconfig', str(user_config),
            '--globalconfig', str(global_config), '--no-audit', '--no-fund',
            '--fetch-retries', '1', '--fetch-timeout', '60000',
        ]
        if app.id == 'pi-cli':
            args.append('--ignore-scripts')
        args.append(app.package)
        return 'complete' if not _run(args, Path(directory), visible=False, timeout=600).returncode else 'failed'


def _winget(app, home, *, upgrade=False, silent=False, source=None, open_official=True):
    winget = command_path('winget', home)
    if winget is None or winget.suffix.lower() != '.exe':
        return _open(app.url) if open_official else 'failed'
    pkg_source = source or ('msstore' if app.method == 'msstore' else 'winget')
    args = [str(winget), 'install', '--id', app.package, '--exact', '--source', pkg_source]
    if silent:
        args.extend([
            '--silent',
            '--accept-package-agreements',
            '--accept-source-agreements',
            '--disable-interactivity',
        ])
    else:
        args.append('--interactive')
    if not upgrade:
        args.append('--no-upgrade')
    if silent:
        res = _run(args, home, visible=False, timeout=600)
    else:
        res = _run(args, home, visible=True)
    return 'complete' if not res.returncode else 'failed'


def _has_winget(home):
    command = command_path('winget', home)
    return command is not None and command.suffix.lower() == '.exe'


def automatic_install_blocker(app, home):
    """Describe local requirements for automatic installation without starting it."""
    if app.method == 'browser':
        return '请按软件发布方的说明安装。'
    if app.method in ('winget', 'msstore') and not _has_winget(home):
        return '此电脑没有 Windows 程序包管理器（WinGet）。'
    if app.method == 'npm' and not _has_winget(home) and _node_tools(home)[1] is None:
        return '需要先安装 Node.js LTS 和 npm。'
    return ''


def install_selection(selected, home, *, progress):
    """Run chosen installers independently and return any failures by app ID."""
    failures = {}
    npm_apps = [app for app in selected if app.method == 'npm']
    if npm_apps and _has_winget(home):
        try:
            needs_node = any(node_status(app.package, home)[0] != 'ok' for app in npm_apps)
            if needs_node:
                progress('正在准备应用需要的 Node.js LTS。')
                install_node(home=home, silent=True, open_official=False)
        except (OSError, subprocess.SubprocessError):
            pass
    for app in selected:
        progress('正在安装 ' + app.label)
        try:
            blocker = automatic_install_blocker(app, home)
            if blocker:
                failures[app.id] = blocker
                continue
            result = install_app(app.id, home=home, silent=True, open_official=False)
        except Exception:
            result = 'failed'
        if result != 'installed':
            failures[app.id] = ('需要兼容的 Node.js LTS 和 npm。' if result == 'node-required'
                                else '安装未完成。可重试或查看官方说明。')
    return failures


def install_app(app_id, *, personal=False, home=None, silent=False, fallback_to_browser=False,
                open_official=True):
    """Handle one user-selected app, then verify discovery independently."""
    app = _BY_ID.get(app_id)
    if os.name != 'nt' or app is None or (personal and not app.personal):
        return 'unavailable'
    home = home or Path.home()
    try:
        refresh_path(home)
        if is_installed(app_id, home):
            return 'installed'
        if app.method == 'browser':
            return _open(app.url) if open_official else 'unavailable'
        if app.method in ('winget', 'msstore'):
            result = _winget(app, home, silent=silent, source=app.method, open_official=open_official)
            if result == 'opened':
                return 'opened'
            refresh_path(home)
            if is_installed(app_id, home):
                return 'installed'
            if fallback_to_browser:
                return _open(app.url)
            return 'failed'
        result = _npm(app, home)
        if result != 'complete':
            return result
        refresh_path(home)
        return 'installed' if is_installed(app_id, home) else 'failed'
    except (OSError, subprocess.TimeoutExpired):
        if fallback_to_browser and app.method in ('winget', 'msstore'):
            return _open(app.url)
        return 'failed'


def install_node(*, home=None, silent=False, fallback_to_browser=False, open_official=True):
    """Install or update Node LTS after the user selects that prerequisite."""
    if os.name != 'nt':
        return 'unavailable'
    home = home or Path.home()
    node_lts = App('node-lts', 'Node.js LTS', NODE_URL, 'winget', 'OpenJS.NodeJS.LTS', 'node')
    try:
        refresh_path(home)
        result = _winget(node_lts, home, upgrade=True, silent=silent, open_official=open_official)
        if result == 'opened':
            return 'opened'
        refresh_path(home)
        node = command_path('node', home)
        if result == 'complete' and node and node.suffix.lower() == '.exe':
            return 'installed'
        if fallback_to_browser:
            return _open(NODE_URL)
        return 'failed'
    except (OSError, subprocess.TimeoutExpired):
        if fallback_to_browser:
            return _open(NODE_URL)
        return 'failed'
