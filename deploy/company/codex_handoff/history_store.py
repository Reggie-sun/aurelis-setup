"""Private index of native threads in a Codex conversation."""

from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from typing import NamedTuple, Optional


class HistoryError(Exception):
    """The history index is inaccessible, invalid, or changed by another window."""


class Segment(NamedTuple):
    thread_id: str
    provider: str
    cutoff: Optional[str] = None


_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}")
_CREATE = """
    CREATE TABLE IF NOT EXISTS segments (
        scope TEXT NOT NULL,
        root_id TEXT NOT NULL,
        cwd TEXT NOT NULL,
        position INTEGER NOT NULL CHECK (position >= 0),
        thread_id TEXT NOT NULL,
        provider TEXT NOT NULL,
        cutoff TEXT,
        PRIMARY KEY (scope, root_id, position),
        UNIQUE (scope, thread_id)
    )
"""


def _identifier(value):
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def _segment(value):
    return (
        isinstance(value, Segment)
        and _identifier(value.thread_id)
        and _identifier(value.provider)
        and (value.cutoff in (None, "") or _identifier(value.cutoff))
    )


def _workspace(value):
    return isinstance(value, str) and bool(value) and "\x00" not in value and os.path.isabs(value)


def _private(path, *, directory):
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if (not expected(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or (not directory and info.st_nlink != 1)):
        raise HistoryError("Invalid history index path")
    if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise HistoryError("History index path is not private")


class HistoryStore:
    def __init__(self, directory, account, profile):
        """Use an installer-owned user directory and stable account/profile identity."""
        if not all(isinstance(label, str) and label.strip() and "\x00" not in label
                   for label in (account, profile)):
            raise HistoryError("History identity could not be established")
        self.directory = Path(directory) / "handoff-history"
        self.path = self.directory / "threads-v1.sqlite3"
        self.scope = hashlib.sha256(
            json.dumps([account, profile], ensure_ascii=True, separators=(",", ":")).encode("ascii")
        ).hexdigest()

    @contextmanager
    def _connection(self):
        try:
            parent = self.directory.parent
            parent_info = parent.lstat()
            if (not stat.S_ISDIR(parent_info.st_mode)
                    or getattr(parent_info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or (os.name != "nt" and
                        (parent_info.st_uid != os.getuid() or parent_info.st_mode & 0o022))):
                raise HistoryError("History index directory is untrusted")
            self.directory.mkdir(mode=0o700, exist_ok=True)
            _private(self.directory, directory=True)
            try:
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
            _private(self.path, directory=False)
            for suffix in ("-journal", "-wal", "-shm"):
                try:
                    _private(self.path.with_name(self.path.name + suffix), directory=False)
                except FileNotFoundError:
                    pass
            with closing(sqlite3.connect(self.path, timeout=1.0)) as conn, conn:
                conn.execute(_CREATE)
                yield conn
        except (OSError, sqlite3.Error, UnicodeError):
            raise HistoryError("History index unavailable") from None

    def _load(self, conn, root_id, cwd=None):
        if not _identifier(root_id) or (cwd is not None and not _workspace(cwd)):
            raise HistoryError("Invalid history lookup")
        rows = conn.execute(
            """SELECT cwd, position, thread_id, provider, cutoff
               FROM segments WHERE scope = ? AND root_id = ? ORDER BY position""",
            (self.scope, root_id),
        ).fetchall()
        if not rows:
            return None, ()
        stored_cwd = rows[0][0]
        segments = tuple(Segment(*row[2:]) for row in rows)
        if (not _workspace(stored_cwd)
                or (cwd is not None and cwd != stored_cwd)
                or any(row[:2] != (stored_cwd, index) for index, row in enumerate(rows))
                or len(segments) < 2
                or segments[0].thread_id != root_id
                or any(not _segment(segment) for segment in segments)
                or any(segment.cutoff is None for segment in segments[:-1])
                or segments[-1].cutoff is not None):
            raise HistoryError("History index entries could not be verified")
        return stored_cwd, segments

    def load(self, root_id, cwd=None):
        """Return ordered segments, or an empty tuple for an unassociated root."""
        with self._connection() as conn:
            return self._load(conn, root_id, cwd)[1]

    def cwd(self, root_id):
        with self._connection() as conn:
            return self._load(conn, root_id)[0]

    def append(self, root_id, cwd, current, new, expected):
        with self.stage(root_id, cwd, current, new, expected) as chain:
            return chain

    @contextmanager
    def stage(self, root_id, cwd, current, new, expected):
        """Hold the CAS until the native turn is accepted. An error or exit rolls it back."""
        if (not _identifier(root_id) or not _workspace(cwd)
                or not _segment(current) or current.cutoff is None
                or not _segment(new) or new.cutoff is not None
                or new.provider == current.provider or new.thread_id == current.thread_id):
            raise HistoryError("Invalid history association")
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            _, stored = self._load(conn, root_id, cwd)
            if expected != stored:
                raise HistoryError("History changed in another window")
            if stored:
                if stored[-1] != Segment(current.thread_id, current.provider):
                    raise HistoryError("History tail does not match the current thread")
                conn.execute(
                    """UPDATE segments SET cutoff = ?
                       WHERE scope = ? AND root_id = ? AND position = ?""",
                    (current.cutoff, self.scope, root_id, len(stored) - 1),
                )
                inserts = (new,)
            else:
                if current.thread_id != root_id:
                    raise HistoryError("History root does not match the current thread")
                inserts = (current, new)
            conn.executemany(
                """INSERT INTO segments (scope, root_id, cwd, position, thread_id, provider, cutoff)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                [(self.scope, root_id, cwd, pos, *entry)
                 for pos, entry in enumerate(inserts, start=len(stored))],
            )
            yield stored[:-1] + (current, new)
