"""Check that Codex can run commands on Linux, and apply the official Ubuntu 24.04 fix on request."""
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys

from linux_apps import InstallError
from linux_chatgpt import authorization_environment


DOCS = 'https://learn.chatgpt.com/docs/sandboxing'
# Codex CLI and the Codex binary inside the ChatGPT app use the same command sandbox.
CLIENTS = frozenset({'codex', 'chatgpt'})
BWRAP = Path('/usr/bin/bwrap')
PROFILE = Path('/etc/apparmor.d/bwrap-userns-restrict')
PROBE = ('--unshare-user', '--unshare-net', '--ro-bind', '/', '/', '/bin/true')
PROBE_SECONDS = 5
TOOLS = ('/usr/bin/pkexec', '/usr/bin/apt-get', '/bin/sh')
PACKAGES_FAILED, PROFILE_CONFLICT, PROFILE_REJECTED = 41, 43, 44
# Runs as administrator after approval. It is a constant, reads no argument or
# user file, and leaves the system-wide namespace restriction enabled.
REPAIR = f'''umask 022
export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1
options='--assume-yes --no-remove -o DPkg::Lock::Timeout=30 -o Acquire::Retries=1'
options="$options -o Acquire::http::Timeout=20 -o Acquire::https::Timeout=20"
options="$options -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold"
source=/usr/share/apparmor/extra-profiles/bwrap-userns-restrict
target=/etc/apparmor.d/bwrap-userns-restrict
/usr/bin/apt-get $options update
/usr/bin/apt-get $options install bubblewrap || exit {PACKAGES_FAILED}
restricted=$(/usr/bin/cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns 2>/dev/null)
[ "$restricted" = 1 ] || exit 0
/usr/bin/apt-get $options install apparmor-profiles apparmor-utils || exit {PACKAGES_FAILED}
created=
if [ -e "$target" ] || [ -L "$target" ]; then
  [ ! -L "$target" ] && /usr/bin/cmp -s "$source" "$target" || exit {PROFILE_CONFLICT}
else
  /usr/bin/install -m 0644 -o root -g root "$source" "$target" || exit {PROFILE_REJECTED}
  created=1
fi
/usr/sbin/apparmor_parser -r "$target" && exit 0
[ -z "$created" ] || /usr/bin/rm -f "$target"
exit {PROFILE_REJECTED}
'''


def probe():
    """Create the same user and network namespaces as Codex, as the current user."""
    program = shutil.which('bwrap')
    if program is None or not os.path.isabs(program):
        return 'missing'
    try:
        result = subprocess.run([program, *PROBE], cwd='/', env={'PATH': os.defpath}, timeout=PROBE_SECONDS,
                                stdin=subprocess.DEVNULL, capture_output=True)
    except subprocess.TimeoutExpired:
        return 'unknown'
    except OSError:
        return 'blocked'
    return 'blocked' if result.returncode else 'ready'


def _other_program():
    """Codex uses the first bwrap on PATH. The system profile only applies to the packaged one."""
    program = shutil.which('bwrap')
    return program if program and os.path.realpath(program) != os.path.realpath(BWRAP) else None


def _ubuntu_2404():
    try:
        release = platform.freedesktop_os_release()
    except OSError:
        return False
    return (release.get('ID'), release.get('VERSION_ID')) == ('ubuntu', '24.04')


def can_repair():
    return (_ubuntu_2404() and os.geteuid() != 0 and _other_program() is None
            and all(os.access(tool, os.X_OK) for tool in TOOLS))


def problem():
    """Explain in plain language why commands may not run. Empty when they can."""
    if sys.platform == 'darwin':
        return ''
    state = probe()
    if state == 'ready':
        return ''
    if state == 'unknown':
        return 'Codex 执行命令所需的安全隔离环境未能完成检查，请稍后重新检测。'
    text = ('这台电脑缺少 Codex 执行命令所需的安全隔离组件 bubblewrap。' if state == 'missing' else
            '系统阻止了 Codex 执行命令所需的安全隔离环境 bubblewrap。')
    text += '不处理的话，Codex 可以聊天，但可能不能读写项目文件或运行命令。'
    if other := _other_program():
        text += f'当前使用的是 {other}，请改用系统软件包提供的 {BWRAP}。'
    return text


def commands():
    """Official Ubuntu 24.04 steps to copy. An existing profile is never overwritten."""
    if not _ubuntu_2404():
        return ''
    lines = ['sudo apt update', 'sudo apt install bubblewrap apparmor-profiles apparmor-utils']
    if not os.path.lexists(PROFILE):
        lines.append(f'sudo install -m 0644 /usr/share/apparmor/extra-profiles/{PROFILE.name} {PROFILE}')
    return '\n'.join([*lines, f'sudo apparmor_parser -r {PROFILE}'])


def repair():
    """Request administrator approval once, run the official steps, then probe again."""
    if not can_repair():
        raise InstallError('当前系统不能由助手自动修复，请按官方说明处理。')
    try:
        # No timeout: the user may take time to approve, and apt has its own limits.
        result = subprocess.run(['/usr/bin/pkexec', '/bin/sh', '-c', REPAIR], cwd='/',
                                env=authorization_environment(), stdin=subprocess.DEVNULL, capture_output=True)
    except OSError as exc:
        raise InstallError('无法请求管理员授权，修复未完成。') from exc
    if result.returncode in (126, 127):
        raise InstallError('管理员授权未完成，系统没有改动。请确认后重试。')
    if result.returncode == PACKAGES_FAILED:
        if b' lock' in result.stderr:
            raise InstallError('系统正在安装或更新软件，请等它完成后重试。')
        if any(text in result.stderr for text in (b'resolving', b'Failed to fetch', b'Unable to fetch',
                                                  b'connect', b'Unable to locate package')):
            raise InstallError('未能下载 Ubuntu 官方组件，请检查网络或软件源后重试。')
        raise InstallError('系统软件包管理器未能安装所需组件，请先处理未完成的软件安装后重试。')
    if result.returncode == PROFILE_CONFLICT:
        raise InstallError(f'{PROFILE} 已存在且内容与官方规则不同，助手没有覆盖它。请联系设置这台电脑的管理员核对。')
    if result.returncode == PROFILE_REJECTED:
        raise InstallError('系统未能启用官方 AppArmor 规则，限制保持原样。请按官方说明检查。')
    if result.returncode:
        raise InstallError('修复未完成，请重试或按官方说明处理。')
    if probe() != 'ready':
        raise InstallError('官方步骤已执行，但重新检测后 Codex 仍然不能执行命令。请按官方说明检查。')
