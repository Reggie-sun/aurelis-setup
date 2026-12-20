"""Signed per-user updates for the universal assistant. Keep the system launcher intact."""
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zipfile

VERSION = '2.0.22'
SYSTEM = 'windows' if os.name == 'nt' else 'linux'
BASE = '/downloads/updates/'
LIMIT = 64 * 1024 * 1024
PROTOCOL = 1


def version(value):
    if not isinstance(value, str) or not re.fullmatch(r'(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}', value):
        raise ValueError('无效的版本号')
    return tuple(map(int, value.split('.')))


def directory():
    base = Path(os.environ['LOCALAPPDATA']) if os.name == 'nt' else Path.home() / '.local/share'
    return base / 'AURELIS/AssistantUpdates'


def asset(name):
    loader = globals().get('__loader__')
    if hasattr(loader, 'archive'):
        with zipfile.ZipFile(loader.archive) as app:
            return app.read(name)
    return (Path(__file__).parent / 'assets' / name).read_bytes()


def authenticate(message, signature):
    if os.name == 'nt':
        # Use the system .NET provider. Only base64 data crosses the subprocess boundary.
        shell = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
        script = """
$ErrorActionPreference='Stop'
$rsa = [System.Security.Cryptography.RSACryptoServiceProvider]::new()
$rsa.FromXmlString($env:ASSISTANT_PUBLIC_KEY)
if (!$rsa.VerifyData([Convert]::FromBase64String($env:ASSISTANT_NOTE),'SHA256',
    [Convert]::FromBase64String($env:ASSISTANT_SIGNATURE))) {exit 1}
"""
        env = dict(os.environ, ASSISTANT_PUBLIC_KEY=asset('assistant-update.xml').decode('ascii'),
                   ASSISTANT_NOTE=base64.b64encode(message).decode('ascii'),
                   ASSISTANT_SIGNATURE=base64.b64encode(signature).decode('ascii'))
        result = subprocess.run([shell, '-NoProfile', '-NonInteractive', '-Command', script],
                                env=env, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW,
                                capture_output=True)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            key, sig = Path(tmp) / 'public.pem', Path(tmp) / 'signature'
            key.write_bytes(asset('assistant-update.pem'))
            sig.write_bytes(signature)
            result = subprocess.run(['/usr/bin/openssl', 'dgst', '-sha256', '-verify', key,
                                     '-signature', sig], input=message, capture_output=True, timeout=10)
    if result.returncode:
        raise ValueError('更新签名不正确')


def manifest(raw):
    if len(raw) > 16384:
        raise ValueError('更新清单过大')
    envelope = json.loads(raw)
    message = base64.b64decode(envelope['body'], validate=True)
    authenticate(message, base64.b64decode(envelope['signature'], validate=True))
    row = json.loads(message)
    version(row['version'])
    if (row['platform'] != SYSTEM or row['protocol'] != PROTOCOL
            or not re.fullmatch('[0-9a-f]{64}', row['sha256']) or not 0 < row['size'] <= LIMIT):
        raise ValueError('此更新不适用于当前助手')
    return row


def checked(path, row):
    if path.is_symlink() or path.stat().st_size != row['size']:
        raise ValueError('更新文件大小不符')
    if hashlib.sha256(path.read_bytes()).hexdigest() != row['sha256']:
        raise ValueError('更新文件校验失败')
    return path


def active():
    root = directory()
    for name in ('current.json', 'previous.json'):
        try:
            note = (root / name).read_bytes()
            row = manifest(note)
            if version(row['version']) < version(VERSION):
                return None
            return checked(root / (row['sha256'] + '.pyz'), row), row, note
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            continue
    return None


def bootstrap():
    # Keep bound shortcuts' argv[0] so the existing line selection remains intact.
    if sys.argv[1:2] in (['--self-test'], ['--uninstall-cleanup'], ['--update-probe']):
        return
    current = active()
    if current and version(current[1]['version']) > version(VERSION):
        sys.path.insert(0, str(current[0]))
        del sys.modules[__name__]


def write_atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def apply(note, receive, progress):
    row = manifest(note)
    current = active()
    installed = max(version(VERSION), version(current[1]['version']) if current else (0,))
    if version(row['version']) <= installed:
        return '已是最新版本 ' + '.'.join(map(str, installed))
    root = directory()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    digest = row['sha256']
    progress('正在下载 ' + row['version'] + '…')
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        stage = Path(tmp) / 'setup.pyz'
        with stage.open('xb') as output:
            receive(BASE + digest + '.pyz', output, row['size'])
        checked(stage, row)
        progress('正在校验助手和本地工具…')
        with zipfile.ZipFile(stage) as archive:
            if archive.testzip() or 'claude-local.zip' not in archive.namelist():
                raise ValueError('更新文件不完整')
        subprocess.run([sys.executable, '-I', '-B', stage, '--update-probe', row['version'], SYSTEM],
                       check=True, timeout=30, capture_output=True,
                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        current = active()
        if current and version(current[1]['version']) >= version(row['version']):
            return '已安装 ' + current[1]['version']
        os.replace(stage, root / (digest + '.pyz'))
        if current:
            write_atomic(root / 'previous.json', current[2])
        write_atomic(root / 'current.json', note)
    return '已更新到 ' + row['version'] + '，重新打开助手后生效。'


def check(progress):
    import portal_release
    note = io.BytesIO()
    try:
        portal_release._receive(BASE + SYSTEM + '.json', note, 16384)
    except ValueError as error:
        if str(error) != '官网返回 HTTP 404':
            raise
        progress('正在核对官网安装包…')
        latest = portal_release.public_version()
        if version(latest) <= version(VERSION):
            return f'当前 {VERSION}，官网 {latest}，无需更新。'
        return f'官网安装包 {latest} 较新，在线更新清单尚未发布。'
    return apply(note.getvalue(), portal_release._receive, progress)


def button(parent, root, *, auto=False):
    from queue import Empty, SimpleQueue
    from threading import Thread
    import tkinter as tk
    import ui_theme

    messages = SimpleQueue()
    status = tk.StringVar()
    label = tk.Label(parent, textvariable=status, bg=ui_theme.PALETTE['surface'],
                     fg=ui_theme.PALETTE['ink_sub'], font=ui_theme.font(9), wraplength=390)

    def worker():
        try:
            text = check(lambda msg: messages.put((False, msg)))
        except Exception:
            text = '更新失败，已保留原版本。请检查网络或稍后重试。'
        messages.put((True, text))

    def poll():
        if not control.winfo_exists():
            return
        try:
            done, text = messages.get_nowait()
        except Empty:
            done = False
        else:
            status.set(text)
        if done:
            control.configure(state='normal')
        else:
            root.after(120, poll)

    def start():
        control.configure(state='disabled')
        status.set('正在检查更新…')
        label.pack(after=control, fill='x', pady=3)
        Thread(target=worker, daemon=True).start()
        root.after(100, poll)

    control = ui_theme.make_ttk_button(parent, '检查并更新 · ' + VERSION, start,
                                       variant='subtle', compact=True)
    control.pack(fill='x', pady=(4, 0))
    if auto:
        start()


def dialog(root):
    import tkinter as tk
    import ui_theme
    win = tk.Toplevel(root)
    win.title('接入助手更新')
    win.transient(root)
    panel = tk.Frame(win, bg=ui_theme.PALETTE['surface'], padx=22, pady=16)
    panel.pack()
    button(panel, win, auto=True)
    ui_theme.center_window(win)
