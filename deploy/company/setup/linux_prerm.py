#!/usr/bin/python3 -I
"""Remove the initiating user's signed assistant overlays before a DEB removal."""
import os
import pwd
import sys


def main():
    if sys.argv[1:] != ['remove'] or os.environ.get('DPKG_ROOT', '/') not in ('', '/'):
        return
    # A system-wide or unattended removal has no safe per-user target.
    callers = {os.environ[k] for k in ('SUDO_UID', 'PKEXEC_UID') if k in os.environ}
    if len(callers) != 1 or os.geteuid() != 0:
        return
    caller = callers.pop()
    if not caller.isascii() or not caller.isdigit() or len(caller) > 5:
        return
    uid = int(caller)
    if not 1000 <= uid < 65534:
        return
    account = pwd.getpwuid(uid)
    if (account.pw_gid == 0 or not account.pw_dir.startswith('/home/')
            or os.environ.get('SUDO_USER', account.pw_name) != account.pw_name):
        return
    # Never import the application or inspect a home while privileged.
    os.chdir('/')
    os.closerange(3, os.sysconf('SC_OPEN_MAX'))
    os.setgroups([])
    os.setgid(account.pw_gid)
    os.setuid(uid)
    if (os.getresuid() != (uid,) * 3 or os.getresgid() != (account.pw_gid,) * 3
            or os.getgroups()):
        return
    os.environ.clear()
    os.environ.update(HOME=account.pw_dir, PATH='/usr/bin:/bin')
    sys.path.insert(0, '/usr/share/aurelis-setup/setup.pyz')
    import assistant_update
    assistant_update.uninstall_cleanup()


if __name__ == '__main__':
    try:
        main()
    except Exception:
        # A missing account or damaged installation must not block package removal.
        print('AURELIS left per-user update files in place.', file=sys.stderr)
