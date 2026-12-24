"""Signed per-user updates for the universal assistant. Keep the system launcher intact."""
import base64
from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from threading import Lock, Thread
from time import time
import zipfile

VERSION = '2.0.44'
SYSTEM = 'windows' if os.name == 'nt' else ('macos' if sys.platform == 'darwin' else 'linux')
BASE = '/downloads/updates/'
LIMIT = 64 * 1024 * 1024
PROTOCOL = 1
AUTO_CHECK_INTERVAL = 6 * 60 * 60
AUTO_RETRY_INTERVAL = 5 * 60
# Older payloads do not hold an archive handle throughout a session.
FIRST_PINNED_VERSION = (2, 0, 31)
_background_start_lock = Lock()
_background_started = False


def version(value):
    if not isinstance(value, str) or not re.fullmatch(r'(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}', value):
        raise ValueError('无效的版本号')
    return tuple(map(int, value.split('.')))


def directory():
    if os.name == 'nt':
        return Path(os.environ['LOCALAPPDATA']) / 'AURELIS/AssistantUpdates'
    if sys.platform == 'darwin':
        return Path.home() / 'Library/Application Support/AURELIS/AssistantUpdates'
    return Path.home() / '.local/share/AURELIS/AssistantUpdates'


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
            signed = _signed_note(root / name)
            if signed is None:
                continue
            row, note = signed
            if version(row['version']) < version(VERSION):
                return None
            return checked(root / (row['sha256'] + '.pyz'), row), row, note
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            continue
    return None


def _runtime_archive():
    archive = getattr(globals().get('__loader__'), 'archive', '')
    return Path(archive) if archive else None


def _regular_file(path):
    # Bootstrap must not preload application modules from the base installer.
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or
            getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError('更新文件路径不安全')
    return info


def _pin_archive(path):
    before = _regular_file(path)
    if before is None:
        raise FileNotFoundError(path)
    handle = path.open('rb')
    try:
        if os.name != 'nt':
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        # Windows keeps a normal Python file handle open without delete sharing.
        if not (os.path.samestat(before, os.fstat(handle.fileno()))
                and os.path.samestat(before, path.lstat())):
            raise ValueError('更新文件路径已变化')
        return handle
    except BaseException:
        handle.close()
        raise


def _pin_loaded_archive():
    # Older installation launchers may load this module without pinning it.
    archive = _runtime_archive()
    if archive and re.fullmatch('[0-9a-f]{64}\\.pyz', archive.name):
        try:
            if archive.parent == directory():
                return _pin_archive(archive)
        except (OSError, ValueError, KeyError):
            pass
    return None


_archive_pin = _pin_loaded_archive()


def bootstrap():
    # Keep bound shortcuts' argv[0] so the existing line selection remains intact.
    global _archive_pin
    if sys.argv[1:2] in (['--self-test'], ['--uninstall-cleanup'], ['--update-probe']):
        return
    current = active()
    if current and version(current[1]['version']) > version(VERSION):
        try:
            _archive_pin = _pin_archive(current[0])
        except (OSError, ValueError):
            return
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


@contextmanager
def _verified_reader(path, before):
    """Reject redirected files and avoid blocking on a replacement FIFO."""
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0)
    if os.name != 'nt':
        flags |= os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), 'rb') as file:
        if not os.path.samestat(before, os.fstat(file.fileno())):
            raise ValueError('更新文件路径已变化')
        yield file


def _signed_note(path):
    info = _regular_file(path)
    if info is None:
        return None
    with _verified_reader(path, info) as file:
        raw = file.read(16385)
    return manifest(raw), raw


def _remember_retired(root):
    try:
        previous = _signed_note(root / 'previous.json')
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return
    if previous and version(previous[0]['version']) >= FIRST_PINNED_VERSION:
        write_atomic(root / (previous[0]['sha256'] + '.retired.json'), previous[1])


def _remove_unused_archive(path, row):
    # Check both the signed content and the type of the file before removal.
    # On POSIX the lock excludes active readers until unlink completes.
    before = _regular_file(path)
    if before is None:
        return
    if before.st_nlink != 1:
        raise ValueError('更新文件路径不安全')
    with _verified_reader(path, before) as handle:
        if os.name != 'nt':
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (before.st_size != row['size']
                or hashlib.sha256(handle.read(row['size'] + 1)).hexdigest() != row['sha256']):
            raise ValueError('更新文件校验失败')
        if os.name != 'nt':
            if not os.path.samestat(before, path.lstat()):
                raise ValueError('更新文件路径已变化')
            path.unlink()
            return
    # Windows must close our reader before deleting. Other readers still pin it.
    if not os.path.samestat(before, path.lstat()):
        raise ValueError('更新文件路径已变化')
    path.unlink()


def _prune_retired(root):
    """Reclaim only signed payloads after the current payload has started."""
    current = _signed_note(root / 'current.json')
    if not current:
        return
    row = current[0]
    if _runtime_archive() != root / (row['sha256'] + '.pyz'):
        return
    previous = _signed_note(root / 'previous.json')
    protected = {row['sha256']}
    if previous:
        protected.add(previous[0]['sha256'])
    for path in root.glob('*.retired.json'):
        try:
            retired = _signed_note(path)
            if not retired:
                continue
            old = retired[0]
            digest = old['sha256']
            if (path.name != digest + '.retired.json' or digest in protected
                    or not FIRST_PINNED_VERSION <= version(old['version']) < version(row['version'])):
                continue
            _remove_unused_archive(root / (digest + '.pyz'), old)
            path.unlink()
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            # Busy, uncertain or redirected files are preserved for inspection or retry.
            continue


def _same_canonical_path(root: Path) -> bool:
    resolved = root.resolve(strict=True)
    if resolved == root:
        return True
    if sys.platform == 'darwin' and str(root).startswith(('/var/', '/tmp/')):
        return resolved == Path('/private') / str(root).lstrip('/')
    return False


@contextmanager
def _cleanup_directory(root):
    """Keep Linux cleanup on the verified directory across renames."""
    from configure import _info

    before = _info(root, stat.S_ISDIR)
    if before is None or not _same_canonical_path(root):
        yield None
    elif sys.platform.startswith('linux'):
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if (not os.path.samestat(before, info) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o022):
                yield None
                return
            # The existing lock, manifest checks and unlink all share this fd.
            pinned = Path('/proc/self/fd') / str(fd)
            yield pinned if os.path.samestat(info, pinned.stat()) else None
        finally:
            os.close(fd)
    elif sys.platform == 'darwin':
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if (not os.path.samestat(before, info) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o022):
                yield None
                return
            yield root
        finally:
            os.close(fd)
    else:
        yield root


def uninstall_cleanup():
    """Remove verified, unused updates when the base installer is uninstalled."""
    from configure import ConfigError, _lock

    try:
        with _cleanup_directory(directory()) as root:
            if root is None:
                return
            with _lock(root):
                _clean_unlocked(root)
    except (OSError, ConfigError, RuntimeError):
        # Another update transaction or an unfamiliar path leaves it intact.
        return


def _clean_unlocked(root):
    marker = root / 'automatic-check'
    try:
        info = _regular_file(marker)
        if info and info.st_nlink == 1 and info.st_size in (0, 8):
            with _verified_reader(marker, info) as file:
                managed = file.read(9) in (b'', b'checked\n')
            if managed and os.path.samestat(info, marker.lstat()):
                marker.unlink()
    except (OSError, ValueError):
        pass
    for path in (root / 'current.json', root / 'previous.json', *root.glob('*.retired.json')):
        try:
            before = _regular_file(path)
            if before is None or before.st_nlink != 1:
                continue
            row, _ = _signed_note(path)
            digest = row['sha256']
            if (version(row['version']) < FIRST_PINNED_VERSION
                    or path.name not in ('current.json', 'previous.json', digest + '.retired.json')
                    or not os.path.samestat(before, path.lstat())):
                continue
            _remove_unused_archive(root / (digest + '.pyz'), row)
            if os.path.samestat(before, path.lstat()):
                path.unlink()
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            continue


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
            _remember_retired(root)
            write_atomic(root / 'previous.json', current[2])
        write_atomic(root / 'current.json', note)
    return '已更新到 ' + row['version'] + '，重新打开助手后生效。'


def _check(progress, *, automatic=False):
    import portal_release
    note = io.BytesIO()
    try:
        portal_release._receive(BASE + SYSTEM + '.json', note, 16384)
    except ValueError as error:
        if str(error) != '官网返回 HTTP 404':
            raise
        if automatic:
            raise
        progress('正在核对官网安装包…')
        latest = portal_release.public_version()
        if version(latest) <= version(VERSION):
            return f'当前 {VERSION}，官网 {latest}，无需更新。'
        return f'官网安装包 {latest} 较新，在线更新清单尚未发布。'
    return apply(note.getvalue(), portal_release._receive, progress)


def check(progress):
    from configure import ConfigError, _directory, _lock
    root = directory()
    _directory(root)
    try:
        with _lock(root):
            return _check(progress)
    except ConfigError as error:
        if error.code != 'CONFIG_BUSY':
            raise
        return '另一个窗口正在检查更新，请稍后重试。'


def _due(root):
    last = _regular_file(root / 'automatic-check')
    if last is None:
        return True
    interval = AUTO_RETRY_INTERVAL if last.st_size == 0 else AUTO_CHECK_INTERVAL
    return not 0 <= time() - last.st_mtime < interval


def _background_check():
    try:
        from configure import _directory, _lock
        root = directory()
        _directory(root)
        with _lock(root):
            try:
                _prune_retired(root)
            except Exception:
                pass
            marker = root / 'automatic-check'
            if not _due(root):
                return
            try:
                _check(lambda _: None, automatic=True)
            except Exception:
                write_atomic(marker, b'')
            else:
                write_atomic(marker, b'checked\n')
    except Exception:
        # Keep the active version on transient failures. Manual checks can retry immediately.
        return


def start_background_check(*, detached=False):
    """Start the per-user update check from an interactive assistant entry point."""
    global _background_started
    with _background_start_lock:
        if not _background_started:
            try:
                if detached:
                    # Short-lived launchers must not wait for the network or hold
                    # a caller's pipeline open. Never forward user arguments.
                    archive = _runtime_archive()
                    if archive is None or not _due(directory()):
                        return
                    subprocess.Popen(
                        [sys.executable, '-I', '-B', str(archive), '--cli', 'update-worker'],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        start_new_session=os.name != 'nt',
                        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
                    )
                else:
                    # A closed window must not interrupt the bounded download.
                    Thread(target=_background_check, daemon=False).start()
            except (RuntimeError, OSError, ValueError, KeyError):
                return
            _background_started = True


def button(parent, root, *, auto=False):
    from queue import Empty, SimpleQueue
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
