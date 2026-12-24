"""Optional local Claude tools. No device key, gateway setup or global PATH edits."""
import hashlib
import io
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import zipfile

WINDOWS = os.name == 'nt'
MACOS = not WINDOWS and sys.platform == 'darwin'


def destination():
    if WINDOWS:
        return Path(os.environ['LOCALAPPDATA']) / 'AURELIS/ClaudeLocal'
    if MACOS:
        return Path.home() / 'Library/Application Support/AURELIS/ClaudeLocal'
    return Path.home() / '.local/share/AurelisClaudeLocal'


def payload():
    if hasattr(__loader__, 'archive'):
        with zipfile.ZipFile(__loader__.archive) as app:
            return app.read('claude-local.zip')
    if zipfile.is_zipfile(sys.argv[0]):
        with zipfile.ZipFile(sys.argv[0]) as app:
            return app.read('claude-local.zip')
    name = 'windows' if WINDOWS else ('macos' if MACOS else 'linux')
    return (Path(__file__).parent / 'assets' / f'claude-local-{name}.zip').read_bytes()


def files(data):
    arch = 'amd64' if WINDOWS else {'aarch64': 'arm64', 'arm64': 'arm64',
                                    'x86_64': 'amd64', 'amd64': 'amd64'}.get(platform.machine().lower())
    if not arch:
        raise ValueError('本地工具仅支持 x64 和 Linux ARM64。')
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for name in archive.namelist():
            if name.startswith(('amd64/', 'arm64/')):
                if name.split('/', 1)[1] != ('ccam.exe' if WINDOWS else 'ccam'):
                    raise ValueError('工具包架构目录异常')
                if name.startswith(arch + '/'):
                    yield Path(name).name, archive.read(name)
            elif name.startswith(('ccam-board/', 'claude-switcher/', 'ccam/')) or name == 'LICENSE':
                if '..' in name.split('/') or '\\' in name or ':' in name:
                    raise ValueError('工具包路径异常')
                yield name, archive.read(name)
            else:
                raise ValueError('工具包包含未批准的组件')


def verify(folder, data):
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError('工具目录异常')
    expected = dict(files(data))
    for item in folder.rglob('*'):
        if item.is_symlink() or (not item.is_dir() and item.relative_to(folder).as_posix() not in expected):
            raise ValueError('工具目录存在额外文件，请移出后重试。')
    for name, content in expected.items():
        path = folder / name
        if path.is_symlink() or path.resolve() != folder.resolve() / name or path.read_bytes() != content:
            raise ValueError('工具文件已变化，请检查本地目录。')


def install(folder, data):
    if not folder.exists():
        folder.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=folder.parent) as tmp:
            stage = Path(tmp) / 'tools'
            for name, content in files(data):
                path = stage / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
                if name == 'ccam' or name.endswith('.sh'):
                    path.chmod(0o755)
            stage.rename(folder)
    verify(folder, data)


def environment(folder):
    env = os.environ.copy()
    env['PATH'] = str(folder) + os.pathsep + env.get('PATH', '')
    for name in ('ANTHROPIC_BASE_URL', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_API_KEY',
                 'CLAUDE_CONFIG_DIR', 'CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX',
                 'CLAUDE_CODE_USE_FOUNDRY', 'CCAM_HOME'):
        env.pop(name, None)
    return env


def show(parent):
    import tkinter as tk
    import ui_theme as ui

    window = tk.Toplevel(parent)
    window.title('Claude 本地环境')
    window.transient(parent)
    window.resizable(False, False)
    window.grab_set()
    colors = ui.PALETTE
    panel = tk.Frame(window, bg=colors['surface'], padx=24, pady=20)
    panel.pack(fill='both', expand=True)
    tk.Label(panel, text='Claude 本地环境', font=ui.font(15, 'bold'), bg=colors['surface'],
             fg=colors['ink']).pack(anchor='w')
    tk.Label(panel, text='使用自己的 Claude 官方账号，无需 AURELIS 授权码。\n需已安装 Claude Code。账号和登录信息保留在本机。',
             justify='left', bg=colors['surface'], fg=colors['ink_sub'], font=ui.font(9)).pack(anchor='w', pady=8)
    status = tk.StringVar()
    data = payload()
    folder = destination() / hashlib.sha256(data).hexdigest()[:16]
    exe = folder / ('ccam.exe' if WINDOWS else 'ccam')
    env = environment(folder)
    board = None

    def stop_board():
        if board and board.poll() is None:
            board.terminate()
            try:
                board.wait(timeout=3)
            except subprocess.TimeoutExpired:
                board.kill()
                board.wait()


    def close():
        stop_board()
        window.destroy()

    def remove():
        from tkinter import messagebox
        if not messagebox.askokcancel('移除本地工具', '只移除此版本的工具文件。保留账号、登录和单独安装的切换器。', parent=window):
            return
        stop_board()
        paths = [folder / name for name, _ in files(data)]
        for path in paths:
            path.unlink()
        for directory in sorted({d for path in paths for d in path.parents if folder in d.parents},
                                key=lambda d: len(d.parts), reverse=True):
            if not any(directory.iterdir()):
                directory.rmdir()
        if not any(folder.iterdir()):
            folder.rmdir()
        for widget in actions:
            widget.configure(state='disabled')
        status.set('已移除本地工具。账号及原有配置均已保留。')

    def setup():
        install(folder, data)
        version = subprocess.check_output([exe, 'version'], env=env, text=True, timeout=8,
                                          creationflags=subprocess.CREATE_NO_WINDOW if WINDOWS else 0)
        status.set(version.strip() + ' 已就绪。首次使用请添加账号。')
        for widget in actions:
            widget.configure(state='normal')

    def launch(args, console=False):
        if console and MACOS:
            import macos_support
            macos_support.open_in_terminal([str(a) for a in args], cwd=Path.home(), env=env, title='AURELIS-ccam')
            return None
        if console and not WINDOWS:
            from linux_apps import terminal_override
            terminal = shutil.which('x-terminal-emulator') or shutil.which('xterm')
            if not terminal:
                raise ValueError('未找到终端，请安装 x-terminal-emulator。')
            args = [*(terminal_override() or [terminal, '-e']), *args]
        return subprocess.Popen(args, env=env, cwd=Path.home() if console else folder,
                                creationflags=subprocess.CREATE_NEW_CONSOLE if WINDOWS and console else 0)

    def open_board():
        nonlocal board
        if board and board.poll() is None:
            import webbrowser
            webbrowser.open('http://127.0.0.1:47321')
            return
        board = launch([sys.executable, '-I', '-B', folder / 'ccam-board/server.py', '--open-browser'])
        status.set('看板仅在本机运行。关闭此窗口会停止看板。')
        def check():
            if board.poll() is not None:
                status.set('看板已退出，请检查本机端口 47321 是否被占用。')
        window.after(1200, check)

    def switcher():
        if MACOS:
            status.set('macOS 版已包含 ccam 与额度看板；GTK 桌面切换器仅限 Linux。')
            return
        if WINDOWS:
            from tkinter import messagebox
            source = folder / 'claude-switcher/windows'
            if (Path.home() / '.claude-switcher/claude-switch.ps1').is_file():
                shell = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
                launch([shell, '-NoProfile', '-STA', '-File', source / 'SwitcherUI.ps1'])
            else:
                messagebox.showinfo('安装切换器', '即将打开切换器目录。请先阅读 README.md。单独安装需管理员权限，会调整时区、网络和后台任务。', parent=window)
                os.startfile(source)
        else:
            proc = launch(['/usr/bin/python3', '-B', folder / 'claude-switcher/linux/desktop.py'])
            def check_switcher():
                if proc.poll() not in (None, 0):
                    status.set('无法启动切换器，请检查 GTK 3 和 Python GI 是否已安装。')
            window.after(1000, check_switcher)

    def open_folder():
        if WINDOWS:
            os.startfile(folder)
        elif MACOS:
            import macos_support
            macos_support.open_path(folder)
        else:
            subprocess.Popen(['xdg-open', folder], cwd=Path.home())

    def button(text, action, primary=False):
        def invoke():
            try:
                if not primary and action != open_folder:
                    verify(folder, data)
                action()
            except (OSError, ValueError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
                status.set('操作失败，请检查文件和权限。' + str(exc)[:120])
        widget = ui.make_ttk_button(panel, text, invoke, variant='primary' if primary else 'secondary')
        widget.pack(fill='x', pady=3)
        return widget

    button('安装本地工具', setup, True)
    actions = [
        button('添加官方账号', lambda: launch([exe, 'add'], True)),
        button('启动 Claude Code', lambda: launch([exe, 'run'], True)),
        button('打开额度看板', open_board),
        button('桌面切换器' if WINDOWS else '打开 Claude 切换器', switcher),
        button('打开工具目录', open_folder),
        button('移除本地工具', remove),
    ]
    for widget in actions:
        widget.configure(state='disabled')
    status.set('包含 ccam、额度看板和切换器。不会替换已有命令。')
    tk.Label(panel, textvariable=status, wraplength=ui.px(window, 400), justify='left',
             bg=colors['surface'], fg=colors['ink_sub'], font=ui.font(9)).pack(anchor='w', pady=7)
    if folder.is_dir():
        try:
            setup()
        except (OSError, ValueError, subprocess.SubprocessError):
            actions[-2].configure(state='normal')
            status.set('文件校验失败。请打开工具目录，将该版本目录移走后重新安装。')
    window.protocol('WM_DELETE_WINDOW', close)
    window.bind('<Escape>', lambda event: close())
    ui.center_window(window)
