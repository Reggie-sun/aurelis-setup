"""Retire the old standalone shortcut after the system GUI runs successfully."""

from contextlib import ExitStack
import os
from pathlib import Path
import stat
import sys

LEGACY_ID = 'aurelis-setup.desktop'
ASSISTANT_ID = 'aurelis-setup-assistant.desktop'
SYSTEM_ARCHIVE = Path('/usr/share/aurelis-setup/setup.pyz')
BACKUP = '.aurelis-setup.desktop.legacy'
LEGACY_CLI = 'aurelis-setup'
CLI_BACKUP = '.aurelis-setup.legacy'


def desktop_entry(title, launch, *, hidden=False, icon='aurelis-setup'):
    return f"""[Desktop Entry]
Type=Application
Name={title}
Exec=/usr/bin/python3 -I {launch}
Icon={icon}
Categories=Development;
Terminal=false
""" + ('NoDisplay=true\n' if hidden else '')


def _retire(home, folders, name, backup, expected):
    expected = expected.encode()
    owner = os.getuid()
    try:
        with ExitStack() as cleanup:
            parent = None
            for part in (home, *folders):
                parent = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                cleanup.callback(os.close, parent)
                directory = os.fstat(parent)
                if directory.st_uid != owner or directory.st_mode & 0o022:
                    return False
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(name, flags, dir_fd=parent), 'rb') as current:
                original = os.fstat(current.fileno())
                if (not stat.S_ISREG(original.st_mode) or original.st_uid != owner
                        or original.st_mode & 0o022 or original.st_size != len(expected)
                        or current.read(len(expected) + 1) != expected):
                    return False
                if original.st_nlink == 1:
                    # Keep the exact preceding file for recovery. link() will never
                    # overwrite another file, including an existing user's backup.
                    os.link(name, backup, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                elif original.st_nlink != 2:
                    return False
                # A second invocation can finish an interrupted migration.
                for entry in (backup, name):
                    info = os.stat(entry, dir_fd=parent, follow_symlinks=False)
                    if not (os.path.samestat(original, info)
                            and original.st_mtime_ns == info.st_mtime_ns and original.st_size == info.st_size):
                        return False
                os.unlink(name, dir_fd=parent)
                return True
    except OSError:
        return False


def retire_legacy(home):
    launch = f'"{home}/.local/share/aurelis-setup/setup.pyz"'
    desktop = _retire(home, ('.local', 'share', 'applications'), LEGACY_ID, BACKUP,
                      desktop_entry('AURELIS 接入', launch, icon='applications-development'))
    cli = _retire(home, ('.local', 'bin'), LEGACY_CLI, CLI_BACKUP,
                  f'#!/bin/sh\nexec /usr/bin/python3 -I {launch} --cli "$@"\n')
    return desktop or cli


def finish_gui(status):
    if (status == 0 and sys.argv[1:] == [] and Path(sys.argv[0]) == SYSTEM_ARCHIVE
            and os.getuid() != 0 and (Path('/usr/share/applications') / ASSISTANT_ID).is_file()):
        retire_legacy(Path.home())
    return status
