"""Upgrade a recorded Windows DSH shortcut without contacting the gateway."""
import base64
import json
import os
from pathlib import Path
import re

from configure import ConfigError, _apply_restore, _digest, _lock, _read, _record, _replace, _restore_plan
from engine import LINE, UNIFIED_LINE
from fleet import Fleet, guard
from genai import _powershell_text, desktop
from profiles import _dsh_windows_launch, _isolated_entry


MIGRATION = 'windows-dsh-profile'
_ENCODED = re.compile(rb'(?<=-EncodedCommand )[A-Za-z0-9+/=]+(?=\r\n)')
_OLD_DSH = re.compile(r"(& '(?:[^']|'')+[/\\]dsh[.](?:cmd|exe)') '--profile' "
                      r"(?:'tui'|'web' '--host' '127\.0\.0\.1' '--port' '0')", re.IGNORECASE)


def _upgrade_script(old, profile):
    if not old or not (match := _ENCODED.search(old)):
        return None
    lines = base64.b64decode(match[0], validate=True).decode('utf-16-le').split('\r\n')
    if (len(lines) < 3 or lines[-3] != '$env:DSH_HOME = ' + _powershell_text(str(profile))
            or lines[-1] != 'exit $LASTEXITCODE' or not (command := _OLD_DSH.fullmatch(lines[-2]))):
        return None
    lines[-2:-1] = _dsh_windows_launch(command[1])
    encoded = base64.b64encode('\r\n'.join(lines).encode('utf-16-le'))
    if len(encoded) > 7000:
        return None
    return old[:match.start()] + encoded + old[match.end():]


def _owned_entry(fleet, path):
    usual = _isolated_entry(fleet.cleanup_path().parent, 'dsh', fleet.line, unified=fleet.unified)
    return path.parent in (usual.parent, desktop(fleet.home)) and fleet.icon(path) == usual


def migrate_line(state, home):
    """Migrate unchanged owned entries in a single line under the existing setup lock."""
    line = state.name
    guard(state / 'installed.json')
    fleet = Fleet(home, home / '.codex', state.parent, line,
                  personal=line == 'personal', unified=line == UNIFIED_LINE)
    if not fleet.manifest.is_file():
        return 0
    with _lock(state.parent):
        guard(fleet.manifest)
        guard(fleet.pending)
        if pending := _read(fleet.pending):
            journal = json.loads(pending)
            if journal.get('migration') != MIGRATION or journal.get('line') != line:
                return 0
            if not all(Path(name) == fleet.manifest or _owned_entry(fleet, Path(name))
                       for name in journal['files']):
                return 0
            for name in journal['files']:
                guard(Path(name))
            _apply_restore(_restore_plan(state, journal['files']))
            fleet.pending.unlink()
        elif os.path.lexists(fleet.pending):
            return 0
        raw = _read(fleet.manifest)
        if raw is None:
            return 0
        data = json.loads(raw)
        if data['line'] != line:
            return 0
        files, changes, undo = data['files'], {}, {}
        for name, record in files.items():
            path = Path(name)
            if str(path) != name or record['before'] is not None or not _owned_entry(fleet, path):
                continue
            guard(path)
            old = _read(path)
            if old is None or _digest(old) != record['after_hash']:
                continue
            if new := _upgrade_script(old, state / 'profiles/dsh'):
                changes[path] = new
                undo[name] = _record(path, old, new)
                record['after_hash'] = _digest(new)
        if not changes:
            return 0
        document = json.dumps(data).encode()
        undo[str(fleet.manifest)] = _record(fleet.manifest, raw, document)
        journal = dict(line=line, migration=MIGRATION, files=undo, key=None, rotation=None)
        _replace(fleet.pending, json.dumps(journal).encode(), None)
        try:
            for path, new in changes.items():
                entry = undo[str(path)]
                _replace(path, new, entry['before_hash'], entry['mode'])
            _replace(fleet.manifest, document, undo[str(fleet.manifest)]['before_hash'])
        except (ConfigError, OSError, KeyboardInterrupt):
            _apply_restore(_restore_plan(state, undo))
            fleet.pending.unlink()
            raise
        fleet.pending.unlink()
        return len(changes)


def migrate_bound(archive, home, local):
    """Accept the updater invocation only from a known Windows bound archive."""
    state = archive.parent
    if (archive.name != 'setup.pyz' or not LINE.fullmatch(state.name)
            or state.parent != local / 'AURELIS' / ('PersonalSetup' if state.name == 'personal' else 'Setup')):
        return 0
    try:
        return migrate_line(state, home)
    except (ConfigError, OSError, ValueError, KeyError, TypeError, AttributeError):
        # Busy, edited, redirected and malformed profiles remain available for repair.
        return 0
