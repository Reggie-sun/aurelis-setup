"""Per-user, reversible Harness configuration. No gateway changes."""
import base64
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
try:
    import tomllib
except ModuleNotFoundError:
    import toml_compat
    tomllib = toml_compat.install()

import client_config
from configure import (CONFIG, ConfigError, _digest, _directory, _info, _lock, _read, _record,
                       _replace, _apply_restore, _stage, recover_pending)
from engine import (
    DeviceAccessDenied, EmptyModelCatalog, LINE, SetupError, UNIFIED_KEY_ENV, UNIFIED_LINE,
    UNIFIED_PROVIDER, check, get_json, prepare, prepare_unified, saved_key, variable,
)


def genai_ids(route, key, ids, *, require_complete=False, fetch=None):
    """Query /v1beta/models (unified when route is None) or /connect/{route}/v1beta/models.

    An incomplete optional listing never establishes or withdraws access.
    """
    from model_catalog import parse_v1beta_models
    if route is not None:
        # The direct line's v1beta generation routes accept only GPT IDs.
        from engine import MODEL
        ids = [model for model in ids if MODEL.fullmatch(model)]
    fetch = fetch or get_json
    path = '/v1beta/models' if route is None else f'/connect/{route}/v1beta/models'
    try:
        reply = fetch(path, key)
        return parse_v1beta_models(reply, allowed_ids=ids)
    except SetupError:
        if require_complete:
            raise
        return []


def set_key(name, value, expected=None):
    import ctypes
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment', 0,
                        winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as key:
        try:
            current, kind = winreg.QueryValueEx(key, name)
        except FileNotFoundError:
            current, kind = None, winreg.REG_SZ
        if kind != winreg.REG_SZ or key_hash(current) != expected:
            raise ConfigError('CONFIG_CONFLICT')
        if value is None:
            winreg.DeleteValue(key, name)
        else:
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
    if saved_key(name) != value:
        raise ConfigError('VERIFY_FAILED')
    ctypes.windll.user32.SendMessageTimeoutW(0xffff, 0x1a, 0, ctypes.c_wchar_p('Environment'),
                                             2, 2000, None)


PROFILE_VARS = ('CODEX_HOME', 'DSH_HOME', 'PI_CODING_AGENT_DIR', 'OPENCODE_CONFIG_DIR',
                'XDG_CONFIG_HOME')


def profile_context():
    paths = {name: os.environ[name] for name in PROFILE_VARS if os.environ.get(name)
             and Path(os.environ[name]).is_absolute()}
    return base64.urlsafe_b64encode(json.dumps(paths).encode()).decode()


def load_context(encoded):
    paths = json.loads(base64.b64decode(encoded, altchars=b'-_', validate=True))
    if not isinstance(paths, dict) or not all(
            name in PROFILE_VARS and isinstance(path, str) and Path(path).is_absolute()
            for name, path in paths.items()):
        raise ValueError('Invalid cleanup context')
    for name in PROFILE_VARS:
        os.environ.pop(name, None)
    os.environ.update(paths)


def _brand_ico_bytes(archive):
    """Read official assets/aurelis.ico from the bundled pyz archive or source tree."""
    if archive is not None:
        try:
            arc_path = Path(archive)
            if arc_path.is_file() and zipfile.is_zipfile(arc_path):
                with zipfile.ZipFile(arc_path) as zf:
                    if 'assets/aurelis.ico' in zf.namelist():
                        data = zf.read('assets/aurelis.ico')
                        if data[:4] == b'\x00\x00\x01\x00':
                            return data
        except (OSError, zipfile.BadZipFile, KeyError, ValueError):
            pass
    try:
        local = Path(__file__).resolve().parent / 'assets' / 'aurelis.ico'
        if local.is_file():
            data = local.read_bytes()
            if data[:4] == b'\x00\x00\x01\x00':
                return data
    except OSError:
        pass
    return None


def ensure_brand_ico(archive, state=None):
    """Ensure the official AURELIS .ico is present on disk and return its Path, or None."""
    data = _brand_ico_bytes(archive)
    arc_path = Path(archive) if archive is not None else None
    state_path = Path(state) if state is not None else None
    if data is None:
        if arc_path is not None:
            cand = arc_path.parent / 'aurelis.ico'
            if cand.is_file():
                return cand
        return None
    target_dir = state_path.parent if state_path is not None else (arc_path.parent if arc_path is not None else None)
    if target_dir is None:
        return None
    target = target_dir / 'aurelis.ico'
    try:
        guard(target)
        _directory(target_dir)
        cur = _read(target)
        if cur != data:
            _replace(target, data, _digest(cur) if cur is not None else None, 0o644)
    except (ConfigError, OSError):
        fallback = arc_path.parent / 'aurelis.ico' if arc_path is not None else None
        return fallback if fallback is not None and fallback.is_file() else None
    # Refresh existing MSI/PS1 aurelis.ico beside setup.pyz so AURELIS Setup.lnk updates too.
    if arc_path is not None:
        sibling = arc_path.parent / 'aurelis.ico'
        if sibling != target and sibling.is_file():
            try:
                guard(sibling)
                cur_sib = _read(sibling)
                if cur_sib is not None and cur_sib != data:
                    _replace(sibling, data, _digest(cur_sib), 0o644)
            except (ConfigError, OSError):
                pass
    return target


def write_link(link, target, arguments, directory, icon=None, icon_index=0):
    """Create a .lnk with the Windows shell interface. Policies block script hosts, not this call."""
    import ctypes
    from ctypes import wintypes
    import uuid

    def guid(value):
        return (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID(value).bytes_le)

    def call(pointer, index, *args, result=ctypes.HRESULT):
        table = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        return ctypes.WINFUNCTYPE(result, ctypes.c_void_p, *map(type, args))(table[index])(pointer, *args)

    ole32 = ctypes.OleDLL('ole32')
    ole32.CoInitialize(None)
    shell, file = ctypes.c_void_p(), ctypes.c_void_p()
    try:
        ole32.CoCreateInstance(guid('00021401-0000-0000-C000-000000000046'), None, 1,
                               guid('000214F9-0000-0000-C000-000000000046'), ctypes.byref(shell))
        # IShellLinkW: SetPath, SetArguments and SetWorkingDirectory.
        for index, value in ((20, target), (11, arguments), (9, directory)):
            call(shell, index, wintypes.LPCWSTR(str(value)))
        if icon:
            # IShellLinkW::SetIconLocation (vtable index 17).
            call(shell, 17, wintypes.LPCWSTR(str(icon)), ctypes.c_int(int(icon_index)))
        persist = guid('0000010b-0000-0000-C000-000000000046')
        call(shell, 0, ctypes.cast(persist, ctypes.c_void_p), ctypes.cast(ctypes.byref(file), ctypes.c_void_p))
        # IPersistFile: Save.
        call(file, 6, wintypes.LPCWSTR(str(link)), wintypes.BOOL(True))
    finally:
        for pointer in (file, shell):
            if pointer:
                call(pointer, 2, result=ctypes.c_ulong)
        ole32.CoUninitialize()


def shortcut(state, archive, *, project=False, codex=False, personal=True):
    """Return the bytes of a Windows shortcut, or None when this computer does not allow one."""
    # The .lnk invokes a private copy, so deleting Downloads does not disable cleanup.
    if codex:
        action = '--codex-personal' if personal else '--codex-isolated'
    elif project:
        action = '--claude-gpt'
    else:
        action = '--cleanup ' + profile_context()
    ico = ensure_brand_ico(archive, state)
    kwargs = {'icon': ico} if ico is not None else {}
    with tempfile.TemporaryDirectory(dir=state) as tmp:
        link = Path(tmp) / 'cleanup.lnk'
        try:
            write_link(link, sys.executable, f'-B -I "{archive}" {action}', archive.parent, **kwargs)
            return link.read_bytes()
        except OSError:
            return None


_MACOS_SYSTEM_ROOT_SYMLINKS = frozenset({'/var', '/tmp', '/etc'})


def _is_macos_system_root_symlink(parent):
    if sys.platform != 'darwin' or str(parent) not in _MACOS_SYSTEM_ROOT_SYMLINKS:
        return False
    try:
        return os.readlink(parent) == f'private/{parent.name}' and parent.is_dir()
    except OSError:
        return False


def guard(path):
    if not path.is_absolute() or '..' in path.parts:
        raise ConfigError('CONFIG_CONFLICT')
    for parent in path.parents:
        if _is_macos_system_root_symlink(parent):
            continue
        _info(parent, stat.S_ISDIR)


def icon_hash(path):
    """Identify an icon. The result is None for a free name, and empty for one that cannot be used."""
    try:
        guard(path)
        return _digest(_read(path))
    except (ConfigError, OSError):
        return ''


def key_hash(key):
    return _digest(key.encode()) if key is not None else None


def _reconcile_codex_effort(desired):
    """Keep a compatible effort or use the new selected model's catalog default."""
    name = 'model_reasoning_effort'
    config = 'config.toml'
    content = desired[config].decode('utf-8-sig')
    settings = tomllib.loads(content)
    effort = settings.get(name)
    if effort is None:
        return None
    catalog = json.loads(desired[Path(settings['model_catalog_json']).name])
    model = settings['model']
    selected, = (row for row in catalog['models'] if row['slug'] == model)
    allowed = {row['effort'] for row in selected['supported_reasoning_levels']}
    known = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')
    default = selected['default_reasoning_level']
    if effort in allowed or effort not in known or (not allowed and default is None):
        return None
    if default not in known or default not in allowed:
        raise ConfigError('CONFIG_CONFLICT')

    # Only replace a standalone assignment and verify that the parse differs
    # from the staged config at this one root setting.
    pattern = (r'(?m)^([ \t]*model_reasoning_effort[ \t]*=[ \t]*)'
               r'''(?:"[^"\r\n]*"|'[^'\r\n]*')([ \t]*(?:#[^\r\n]*)?)(?=\r?$)''')
    updated, count = re.subn(pattern, lambda match: match[1] + json.dumps(default) + match[2], content, count=1)
    if count != 1 or tomllib.loads(updated) != dict(settings, model_reasoning_effort=default):
        raise ConfigError('CONFIG_CONFLICT')
    desired[config] = updated.encode('utf-8')
    return model, effort, default


OTHER_LINE = re.compile(rb'aurelis-[a-z][a-z0-9-]{0,27}-device')


def _saved(text):
    return None if text is None else base64.b64decode(text, validate=True)


def _encoded(raw):
    return None if raw is None else base64.b64encode(raw).decode()


def _line_provider(line):
    if line == UNIFIED_LINE:
        return UNIFIED_PROVIDER
    return 'aurelis-personal' if line == 'personal' else f'aurelis-{line}-device'


class Fleet:
    # A Windows user variable can belong to another installer. A private key file cannot.
    private_key = False
    windows_mode = True

    def __init__(self, home, codex, state, line, *, personal=False, unified=False, isolated=None,
                 read_key=saved_key, write_key=set_key):
        if (not LINE.fullmatch(line) or (personal and line != 'personal')
                or (unified and (personal or line != UNIFIED_LINE))):
            raise SetupError('UNTRUSTED')
        self.home, self.codex, self.line = home, codex, line
        self._global_codex = codex
        self.state = state / line
        self.manifest = self.state / 'installed.json'
        self.pending = self.state / 'pending.json'
        self.personal_windows = personal
        self.unified = unified
        if personal or unified:
            self.isolated = True
        elif isolated is not None:
            self.isolated = bool(isolated)
        else:
            self.isolated = self._manifest_isolated()
        self.isolated_windows_codex = personal or ((unified or self.isolated) and self.windows_mode)
        if personal or unified or (self.isolated and self.windows_mode):
            self.codex = self.state / 'profiles/codex'
        self.personal_protocols = None
        self.access_context = None
        self.archive = self.state / 'setup.pyz'
        self.link = self.cleanup_path()
        self.name = UNIFIED_KEY_ENV if unified else variable(line)
        if personal:
            from linux_profiles import PERSONAL_KEY
            self.name = PERSONAL_KEY
        self.read_key, self.write_key = read_key, write_key
        self._selected_clients = None
        self._codex_catalog_path = None
        self.native_coexist_modes = {}
        self.codex_effort_fallback = None
        self.saved = []
        # Recorded files which could not be read or are no longer ours. They stay as they are.
        self.left = []
        # Files in the place of ours which this run did not replace.
        self.conflicts = []
        # Where this run finds each desktop icon, by its usual path.
        self.names = {}
        # No cleanup icon could be created.
        self.unlinked = False
        # Clients whose own configuration needs the user's attention, with the file to open.
        self.blocked = {}

    def _manifest_isolated(self) -> bool:
        try:
            raw = _read(self.manifest)
            if not raw:
                return False
            data = json.loads(raw)
            return isinstance(data, dict) and data.get('isolated') is True
        except (ConfigError, OSError, ValueError, TypeError):
            return False

    @property
    def provider(self):
        if self.unified:
            return UNIFIED_PROVIDER
        return 'aurelis-personal' if self.personal_windows or getattr(self, 'personal', False) else f'aurelis-{self.line}-device'

    def cleanup_path(self):
        import genai
        if self.unified:
            return genai.program_group(self.home) / 'AURELIS 一键清理.lnk'
        source = '个人额度' if self.personal_windows else self.line
        return genai.program_group(self.home) / f'AURELIS 一键清理 - {source}.lnk'

    @property
    def adapters(self):
        import profiles
        import genai
        return profiles, genai

    def _client_targets(self):
        if self.unified:
            import coexist
            import genai
            import profiles
            return (profiles.unified_targets(self.state / 'profiles', self.cleanup_path().parent)
                    | genai.targets(self.home, self.line)
                    | coexist.native_targets(
                        self.home, self._global_codex, self.state,
                        os_name='nt' if self.windows_mode else 'posix',
                    )
                    | {self.codex / CONFIG, self.personal_codex_state, self.personal_codex_link})
        if self.personal_windows:
            import profiles
            return profiles.personal_targets(self.state / 'profiles', self.cleanup_path().parent) | {
                self.codex / CONFIG, self.personal_codex_state, self.personal_codex_link,
            }
        if self.isolated and self.windows_mode:
            import genai
            import profiles
            return (profiles.isolated_targets(self.state / 'profiles', self.cleanup_path().parent, self.line)
                    | genai.targets(self.home, self.line)
                    | {self.codex / CONFIG, self.isolated_codex_state, self.isolated_codex_link})
        return {self.codex / 'config.toml'}.union(*(a.targets(self.home, self.line) for a in self.adapters))

    def targets(self):
        return {self.link, self.archive, *(self.names.get(path, path) for path in self._client_targets())}

    def icons(self):
        """Usual paths of the files this line adds to folders it shares with the user."""
        link = self.cleanup_path()
        return {link, *(path for path in self._client_targets() if path.parent == link.parent)}

    def menu_entry(self, usual):
        """Use tool-first names inside the per-user group, retaining distinct account labels."""
        if not self.windows_mode or usual.parent.name != 'AURELIS':
            return usual
        stem = usual.stem
        if stem.startswith('AURELIS 一键清理'):
            label, _, source = stem.removeprefix('AURELIS ').partition(' - ')
        else:
            prefix, sep, label = stem.partition(' - ')
            if not sep or not prefix.startswith('AURELIS'):
                return usual
            source = prefix.removeprefix('AURELIS').strip()
        return usual.with_name(f'{label} · {source or "AURELIS"}{usual.suffix}')

    def icon(self, path):
        """The usual path of an icon of this line, which can be recorded in an earlier folder or with a number."""
        if not path.is_absolute() or '..' in path.parts:
            return None
        name = re.sub(r' \([2-9]\)(?=\.[a-z]+$)', '', path.name)
        return next((usual for usual in self.icons() if usual.name == name or (
            usual.parent == path.parent and self.menu_entry(usual).name == name)), None)

    def moved(self, path):
        """The usual path of an icon recorded before its folder was relocated."""
        usual = self.icon(path)
        return usual if usual and usual.parent != path.parent else None

    def ours(self, raw):
        """Whether a file with the name of an icon still has our content."""
        return True

    def leftover(self, path, raw):
        """Whether an unrecorded icon remains from an earlier setup, so a copy of it is enough."""
        return False

    def locate(self, files):
        """Choose the name of each desktop icon. One that belongs to another computer is never replaced."""
        self.names = {}
        ours = {}
        for name, record in files.items():
            ours.setdefault(self.icon(Path(name)), set()).add(record['after_hash'])
        folder = self.cleanup_path().parent
        for usual in self.icons():
            if usual.parent != folder:
                continue
            target = self.menu_entry(usual)
            names = [target, *(target.with_name(f'{target.stem} ({n}){target.suffix}') for n in range(2, 10))]
            chosen = [path for path in names if str(path) in files]
            if target != usual and not chosen:
                chosen = [path for path in names if icon_hash(path) is None]
                if not chosen:
                    raise ConfigError('CONFIG_CONFLICT')
            if not chosen:
                found = {path: icon_hash(path) for path in names}
                # Windows can move our icons together with the folder.
                chosen = ([path for path in names if found[path] in ours.get(usual, ())]
                          or [path for path in names if found[path] is None] or names)
            self.names[usual] = chosen[0]
        self.link = self.names[self.cleanup_path()]

    def validate(self, files, pending=False):
        allowed = self.targets()
        if pending:
            allowed.add(self.manifest)
        for name in files:
            p = Path(name)
            if self.moved(p):
                # Each use checks this folder again. It may have become a link to the new one.
                continue
            guard(p)
            if p not in allowed and not self.icon(p) and not (p.parent == self.codex and re.fullmatch(
                    f'{re.escape(self.provider)}-[a-f0-9]{{16}}[.]json', p.name)):
                raise ConfigError('ROLLBACK_FAILED')

    def _copy_path(self, path):
        name = f'{path.name}.aurelis-backup-{time.strftime("%Y%m%d-%H%M%S")}'
        copy, number = path.with_name(name), 1
        while copy.exists() or copy.is_symlink():
            number += 1
            copy = path.with_name(f'{name}-{number}')
        return copy

    def keep_copy(self, path, raw):
        """Save the user's version beside the original before replacing it."""
        copy = self._copy_path(path)
        _replace(copy, raw, None)
        self.saved.append(copy)

    def _undo_plan(self, files):
        """Plan removal of our changes. Edits made by the user never block it and are never dropped."""
        plan, copies = [], []
        for name, entry in files.items():
            path, mode = Path(name), entry['mode']
            before = None if entry['before'] is None else base64.b64decode(entry['before'], validate=True)
            if type(mode) is not int or not 0 <= mode <= 0o777 or _digest(before) != entry['before_hash']:
                raise ConfigError('ROLLBACK_FAILED')
            try:
                guard(path)
                current = _read(path)
            except (ConfigError, OSError) as exc:
                usual = self.moved(path)
                if usual and isinstance(exc, ConfigError) and (
                        not os.path.lexists(path)
                        or os.path.realpath(path.parent) == os.path.realpath(usual.parent)):
                    # The earlier folder is now a link to the new one, where this icon is found.
                    continue
                # Windows reports a file which is in use in the same way. There, cleanup can be repeated.
                if not usual and (path == self.manifest or isinstance(exc, OSError) and (
                        os.name == 'nt' or not client_config.kind(path))):
                    raise
                # The user removed the permission, or replaced the regular file. Leave it alone.
                self.left.append(path)
                continue
            if self.moved(path) and not (self.ours(current) and self.ours(before)):
                self.left.append(path)
                continue
            if current is None and self.icon(path) and not path.parent.exists():
                # The folder was removed together with the icon.
                continue
            if _digest(current) not in (entry['before_hash'], entry['after_hash']):
                if path == self.manifest:
                    raise ConfigError('ROLLBACK_FAILED')
                if current is None:
                    continue
                try:
                    if not client_config.kind(path):
                        raise ValueError
                    before = client_config.without_managed(path, current, before, self.provider)
                except ValueError:
                    copies.append((path, current))
            if _digest(current) != _digest(before):
                plan.append((path, before, _digest(current), mode))
        # Restore config first, so it cannot refer to a newly created catalog after deletion.
        return plan[::-1], copies

    def restore(self, data, pending=False, *, installed_snapshot=None, keep_key=False):
        if data['line'] != self.line:
            raise ConfigError('ROLLBACK_FAILED')
        self.validate(data['files'], pending)
        # Validate the whole transaction before the first mutation. A transient
        # registry error must leave the offline cleanup entry usable for retry.
        plan, copies = self._undo_plan(data['files'])
        if installed_snapshot is not None and data != json.loads(installed_snapshot):
            # Preserve reconciled preferences before cleanup can remove the
            # catalogs and profiles that were used to validate them.
            _replace(self.manifest, json.dumps(data).encode(), _digest(installed_snapshot))
        for path, content in copies:
            self.keep_copy(path, content)
        if installed_snapshot is not None:
            self.saved += [path for path, content, *_ in plan if client_config.kind(path) and content is not None]
        links = {item[0] for item in plan if self.icon(item[0]) == self.cleanup_path()}
        recovery = {self.archive, self.manifest, *links}
        _apply_restore(item for item in plan if item[0] not in recovery)
        verified_hash = (data.get('verified_unified_hash') if self.unified else
                         data.get('verified_personal_hash') if self.personal_windows else data.get('verified_device_hash'))
        owned = None if keep_key else (data['key'] or (verified_hash if self.private_key else None))
        if owned and key_hash(self.read_key(self.name)) == owned:
            self.write_key(self.name, None, owned)
            if self.read_key(self.name) is not None:
                raise ConfigError('ROLLBACK_FAILED')

        # The retry shortcut must still point to the archive if cleanup fails
        # after the application files or registry value have been restored.
        launch = [item for item in plan if item[0] in links]
        archive = [item for item in plan if item[0] == self.archive]
        archive_before_cleanup = _read(self.archive) if launch and archive else None
        _apply_restore(item for item in plan if item[0] in recovery - links)
        try:
            _apply_restore(launch)
        except (OSError, ConfigError):
            if archive_before_cleanup is not None:
                _replace(self.archive, archive_before_cleanup, _digest(archive[0][1]))
            raise
        if not pending:
            self._cleanup_desktop_harness_shortcuts()

    @property
    def _desktop_shortcuts_file(self) -> Path:
        return self.state / 'desktop-shortcuts.json'

    def _load_desktop_shortcuts(self) -> dict[str, str]:
        try:
            guard(self._desktop_shortcuts_file)
            raw = _read(self._desktop_shortcuts_file)
            if not raw:
                return {}
            data = json.loads(raw)
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}
        except (ConfigError, OSError, ValueError, TypeError):
            pass
        return {}

    def _save_desktop_shortcuts(self, mapping: dict[str, str]) -> None:
        try:
            guard(self._desktop_shortcuts_file)
            _directory(self.state)
            if mapping:
                _replace(self._desktop_shortcuts_file, json.dumps(mapping, sort_keys=True).encode('utf-8'), None, 0o600)
            else:
                self._desktop_shortcuts_file.unlink(missing_ok=True)
        except (ConfigError, OSError):
            pass

    def _sync_desktop_harness_shortcuts(self, output: dict[Path, bytes]) -> None:
        """Mirror adapted Windows Harness shortcuts (excluding cleanup) onto the user's Desktop."""
        if not self.windows_mode:
            return
        try:
            import genai
            group_dir = genai.program_group(self.home)
            desk_dir = genai.desktop(self.home)
            if os.path.normcase(os.path.abspath(str(group_dir))) == os.path.normcase(os.path.abspath(str(desk_dir))):
                return
            _directory(desk_dir)
        except (ConfigError, OSError):
            return

        prev = self._load_desktop_shortcuts()
        new_map: dict[str, str] = {}
        cleanup_name = self.link.name
        for src_path, raw_bytes in output.items():
            if src_path.parent != group_dir or src_path == self.link or src_path.name == cleanup_name:
                continue
            if src_path.suffix.lower() not in ('.lnk', '.cmd'):
                continue
            dst = desk_dir / src_path.name
            want_hash = _digest(raw_bytes)
            try:
                guard(dst)
                cur = _read(dst)
                cur_hash = _digest(cur) if cur is not None else None
                prev_hash = prev.get(str(dst))
                if cur is not None and cur_hash not in (prev_hash, want_hash):
                    continue
                if cur != raw_bytes:
                    _replace(dst, raw_bytes, cur_hash, 0o644)
                new_map[str(dst)] = want_hash
            except (ConfigError, OSError):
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

    def _cleanup_desktop_harness_shortcuts(self) -> None:
        """Remove mirrored Desktop Harness shortcuts whose contents/launchers still match our record."""
        prev = self._load_desktop_shortcuts()
        if not prev and not self._desktop_shortcuts_file.exists():
            return
        for old_str, old_hash in prev.items():
            old_path = Path(old_str)
            try:
                if sys.platform == 'darwin' and old_path.suffix.lower() == '.app':
                    import macos_support
                    launcher = old_path / 'Contents/MacOS/launcher'
                    if not old_path.is_symlink() and old_path.is_dir() and launcher.is_file() and not launcher.is_symlink():
                        if _digest(launcher.read_bytes()) == old_hash:
                            macos_support.remove_app_bundle(old_path)
                else:
                    guard(old_path)
                    cur = _read(old_path)
                    if cur is not None and _digest(cur) == old_hash:
                        old_path.unlink(missing_ok=True)
            except (ConfigError, OSError):
                continue
        try:
            self._desktop_shortcuts_file.unlink(missing_ok=True)
        except OSError:
            pass

    def _mode_clone(self, isolated: bool):
        return Fleet(self.home, self._global_codex, self.state.parent, self.line,
                     personal=self.personal_windows, unified=self.unified, isolated=isolated,
                     read_key=self.read_key, write_key=self.write_key)

    def neighbour(self, line):
        """Another line of this user, only to finish a write of it which was interrupted."""
        return Fleet(self.home, self._global_codex, self.state.parent, line,
                     personal=(line == 'personal'), unified=(line == UNIFIED_LINE),
                     read_key=self.read_key, write_key=self.write_key)

    def _others(self, name):
        """Other lines which recorded the same client file, with their whole manifest."""
        for manifest in sorted(self.state.parent.glob('*/installed.json')):
            if manifest == self.manifest:
                continue
            try:
                guard(manifest)
                raw = _read(manifest)
                data = json.loads(raw)
                if data['line'] == manifest.parent.name and (name is None or name in data['files']):
                    yield manifest, raw, data
            except (ConfigError, OSError, ValueError, KeyError, TypeError, AttributeError):
                # That line needs its own repair, which does not involve us.
                continue

    def _user_text(self, name, text):
        """What the user had in this file before the line which wrote its current text."""
        for _, _, data in self._others(name):
            if _line_provider(data['line']).encode() in text:
                record = data['files'][name]
                return {'earlier': record.get('earlier', record['before'])}
        return {}

    def _forget_removed_lines(self, files):
        """An earlier version can remove its line and leave our saved text pointing at it."""
        for name, record in files.items():
            if record['before'] is None or not client_config.kind(Path(name)):
                continue
            try:
                before, earlier = map(_saved, (record['before'], record.get('earlier')))
                for provider in sorted(set(OTHER_LINE.findall(before))):
                    provider = provider.decode()
                    line = provider.removeprefix('aurelis-').removesuffix('-device')
                    if before is None or line == self.line or (self.state.parent / line / 'installed.json').exists():
                        continue
                    earlier = earlier and client_config.without_managed(Path(name), earlier, None, provider)
                    before = client_config.without_managed(Path(name), before, earlier, provider)
            except (ValueError, KeyError, TypeError):
                continue
            if _encoded(before) != record['before']:
                record.update(before=_encoded(before), before_hash=_digest(before), after_hash='')

    def _recover_other_lines(self):
        """Restore shared files before deciding which changes were made by the user."""
        for pending in self.state.parent.glob('*/pending.json'):
            if pending.parent != self.state and LINE.fullmatch(pending.parent.name):
                try:
                    guard(pending)
                    self.neighbour(pending.parent.name).recover_interrupted()
                except (ConfigError, OSError, ValueError, KeyError, TypeError, AttributeError):
                    # Never adopt partially written shared files as user edits.
                    raise ConfigError('ROLLBACK_FAILED') from None

    def _leave_other_lines(self, files):
        """Lines set up later saved client files with our fields. Their cleanup must not bring those back."""
        for manifest, raw, data in self._others(None):
            if manifest.with_name('pending.json').exists():
                continue
            provider, changed = _line_provider(data['line']), False
            for name in data['files'].keys() & files.keys():
                path, record = Path(name), data['files'][name]
                try:
                    if not client_config.kind(path):
                        continue
                    ours = _saved(files[name].get('earlier', files[name]['before']))
                    texts = {key: _saved(record[key]) for key in ('before', 'earlier') if key in record}
                    if ours is not None:
                        # Either line can have been set up, refreshed or made the default last.
                        ours = client_config.without_managed(path, ours, texts.get('earlier'), provider)
                    update = {key: _encoded(text and client_config.without_managed(path, text, ours, self.provider))
                              for key, text in texts.items()}
                except (ValueError, KeyError, TypeError):
                    continue
                if any(update[key] != record[key] for key in update):
                    # Without this hash, the next cleanup compares fields and never the whole file.
                    record.update(update, before_hash=_digest(_saved(update['before'])), after_hash='')
                    changed = True
            if changed:
                _replace(manifest, json.dumps(data).encode(), _digest(raw))

    def recover(self, journal):
        # A validated replacement Key is written last. Never roll a committed
        # rotation back to an expired credential or store that credential on disk.
        if journal.get('rotation') and key_hash(self.read_key(self.name)) == journal['rotation']:
            return
        self.restore(journal, True)

    def recover_interrupted(self):
        """Finish an interrupted write. The caller holds the setup lock."""
        raw = _read(self.pending)
        if raw is None:
            return
        # A full disk or power loss can leave an empty journal, before any file was changed.
        if raw.strip():
            self.recover(json.loads(raw))
        self.pending.unlink()

    def installed_files(self, files):
        """Validate the transaction, then adopt edits the user made around our fields.

        Only the in-memory restore record changes. Cleanup returns to the user's
        current text without our fields, rather than to an older copy.
        """
        self.validate(files)
        if any(entry['before'] is not None and self.icon(Path(name)) for name, entry in files.items()):
            # Setup never adds an icon in place of another file.
            raise ConfigError('ROLLBACK_FAILED')
        # Relinquish edited shortcuts without moving or deleting user content.
        # Keep the original record for interrupted transactions until commit.
        for name, entry in list(files.items()):
            path = Path(name)
            usual = self.icon(path)
            if usual and self.menu_entry(usual) != usual:
                current = icon_hash(path)
                if current is not None and current != entry['after_hash']:
                    self.left.append(path)
                    del files[name]
        self.locate(files)
        for name, entry in files.items():
            path = Path(name)
            if not client_config.kind(path):
                continue
            try:
                current = _read(path)
                if current is None or _digest(current) in (entry['before_hash'], entry['after_hash']):
                    continue
                before = None if entry['before'] is None else base64.b64decode(entry['before'], validate=True)
                if _digest(before) == entry['before_hash']:
                    before = client_config.without_managed(path, current, before, self.provider)
                    files[name] = dict(_record(path, before, current), mode=entry['mode'])
                    if before and OTHER_LINE.search(before):
                        # Another line is in use here. Keep the values the user had before any of them.
                        files[name]['earlier'] = entry.get('earlier', entry['before'])
            except (ConfigError, OSError, ValueError):
                # The file itself needs attention. Other clients are not affected.
                continue

    def _adopt_icons(self, files):
        """Record icons which were moved or copied together with their folder."""
        for name, record in list(files.items()):
            if usual := self.moved(Path(name)):
                path = self.names.get(usual, usual)
                if str(path) not in files and icon_hash(path) == record['after_hash']:
                    files[str(path)] = dict(record, before=None, before_hash=None)

    def _move_icons(self, prior, raw):
        """Carry recorded icons to the current folder in one recoverable step."""
        files, created, undo, earlier = {}, {}, {}, {}
        for name, record in prior['files'].items():
            old = Path(name)
            usual = self.moved(old)
            if not usual:
                files[name] = record
                continue
            new = self.names.get(usual, usual)
            try:
                guard(new)
                present = _read(new)
            except (ConfigError, OSError):
                self.conflicts.append(new)
                raise
            try:
                guard(old)
                content = _read(old)
                kept = not self.ours(content)
            except ConfigError:
                content = None
                # The earlier folder can be a link to the new one, where this icon is found.
                kept = os.path.lexists(old) and os.path.realpath(old.parent) != os.path.realpath(usual.parent)
            except OSError:
                kept = True
            if kept:
                # Keep the record, so cleanup can remove this icon or name it.
                files[name] = record
                self.left.append(old)
                continue
            edited = content is not None and _digest(content) not in (record['before_hash'], record['after_hash'])
            if edited:
                self.keep_copy(old, content)
            earlier[name] = dict(record, after_hash=_digest(content)) if edited else record
            if content is not None and _digest(content) != record['before_hash']:
                undo[name] = dict(_record(old, content, b''), after_hash=record['before_hash'])
            if edited or str(new) in prior['files']:
                continue
            if _digest(content if present is None else present) != record['after_hash']:
                if present is not None and not self.leftover(new, present):
                    self.conflicts.append(new)
                    raise ConfigError('CONFIG_CONFLICT')
                # Setup writes a new icon.
                continue
            files[str(new)] = dict(record, before=None, before_hash=None)
            if present is None:
                created[new] = content
                undo[str(new)] = _record(new, None, content)
        if not earlier:
            return raw
        document = json.dumps(dict(prior, files=files)).encode()
        undo[str(self.manifest)] = _record(self.manifest, raw, document)
        journal = dict(line=self.line, files=undo, key=None, rotation=None)
        _replace(self.pending, json.dumps(journal).encode(), None)
        try:
            for path, content in created.items():
                _directory(path.parent)
                _replace(path, content, None)
            _apply_restore(self._undo_plan(earlier)[0])
            _replace(self.manifest, document, _digest(raw))
            self.pending.unlink()
        except (Exception, KeyboardInterrupt):
            self.recover(journal)
            self.pending.unlink()
            raise
        prior['files'] = files
        return document

    def _remove_stages(self):
        """Delete files left by a stopped write. One can hold a new key. The caller holds the setup lock."""
        for path in self.state.iterdir():
            # The names which tempfile gives in _replace.
            if re.fullmatch('tmp[a-z0-9_]{8}', path.name) and stat.S_ISREG(path.lstat().st_mode):
                path.unlink()

    def _clean_unrecorded(self):
        """Remove the key when the record of this setup is gone, and name what else it left."""
        key = self.read_key(self.name)
        if key is not None and self.private_key:
            self.write_key(self.name, None, key_hash(key))
        if self.archive.exists():
            folders = {path.parent for path in self.icons()}
            found = {path for folder in folders for path in folder.glob('AURELIS*') if self.icon(path)}
            self.left = sorted(path for path in self.targets() | found
                               if os.path.lexists(path) and not client_config.kind(path))
            if self.read_key(self.name) is not None:
                # It can belong to another installer.
                raise ConfigError('ROLLBACK_FAILED')

    def run(self, *, cleanup=False, **options):
        self.codex_effort_fallback = None
        self._codex_catalog_path = None
        self.native_coexist_modes = {}
        self.saved, self.left, self.conflicts, self.reset, self.codex_model = [], [], [], set(), None
        try:
            guard(self.manifest)
            _directory(self.state)
            with _lock(self.state.parent):
                self.recover_interrupted()
                self._recover_other_lines()
                raw = _read(self.manifest)
                prior = json.loads(raw) if raw else dict(line=self.line, key=None, files={})
                if prior['line'] != self.line:
                    raise ConfigError('CONFIG_CONFLICT')
                raw = self.upgrade(prior, raw)
                if (not cleanup and not self.personal_windows and not self.unified and self.windows_mode
                        and raw and prior.get('files')
                        and bool(prior.get('isolated', False)) != self.isolated):
                    previous = self._mode_clone(bool(prior.get('isolated', False)))
                    previous.installed_files(prior['files'])
                    previous._adopt_icons(prior['files'])
                    previous._leave_other_lines(prior['files'])
                    previous._forget_removed_lines(prior['files'])
                    previous.restore(prior, installed_snapshot=raw, keep_key=True)
                    self.manifest.unlink()
                    self.saved.extend(previous.saved)
                    raw = None
                    prior = dict(line=self.line, key=prior.get('key'), files={})
                self.installed_files(prior['files'])
                self._adopt_icons(prior['files'])
                if cleanup:
                    # restore() can delete the running setup.pyz. Finish line-specific
                    # network cleanup while its modules and retry entry still exist.
                    if not (self.personal_windows or self.unified or getattr(self, 'local', False)):
                        import egress_setup
                        egress_setup.cleanup_egress(self.line, home=self.home)
                    self._remove_stages()
                    if raw:
                        # Repeating this after a failed cleanup changes nothing more.
                        self._leave_other_lines(prior['files'])
                        self._forget_removed_lines(prior['files'])
                        self.restore(prior, installed_snapshot=raw)
                        self.manifest.unlink()
                    else:
                        self._clean_unrecorded()
                    return [], []
                return self.install(prior, self._move_icons(prior, raw), **options)
        except ConfigError as exc:
            raise SetupError(exc.code) from None
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            raise SetupError('CONFIG_CONFLICT') from None

    def personal_catalog_ready(self, rows):
        pass

    def _personal_catalog(self, rows, protocols):
        self.personal_protocols = protocols
        self.personal_catalog_ready(rows)

    def unified_context_ready(self, context):
        pass

    def _unified_context(self, context):
        self.access_context = context
        self.personal_protocols = context.protocol_lists()
        self.unified_context_ready(context)

    def install(self, prior, raw, *, route, merge, codex_found, supplied=None, switch=False,
                source=None, retire_on_empty=None, selected_clients=None, progress=None):
        self._selected_clients = set(selected_clients) if selected_clients is not None else None
        codex_selected = self._selected_clients is None or not self._selected_clients.isdisjoint(
            ('codex', 'codex-cli', 'codex-desktop'))
        if not codex_selected:
            codex_found = False
        if self.unified and source is None:
            if route is not None:
                raise SetupError('UNTRUSTED')

            def spec_source(line, route, credential):
                _, spec, ids = prepare_unified(credential, on_context=self._unified_context)
                return spec, ids

            if retire_on_empty is None:
                retire_on_empty = self.retire_personal
        elif self.personal_windows:
            if route is not None or source is not None:
                raise SetupError('UNTRUSTED')
            from linux_setup import prepare_personal

            def spec_source(line, route, credential):
                return prepare_personal(line, credential, on_catalog=self._personal_catalog)

            retire_on_empty = self.retire_personal
        else:
            spec_source = source or prepare
        saved = self.read_key(self.name)
        managed = saved is not None and prior['key'] == key_hash(saved)
        key = supplied if supplied is not None else saved
        # The verified device determines which catalog applies. Ownership of
        # a pre-existing device setting stays with the original installer.
        hash_field = ('verified_unified_hash' if self.unified else
                      'verified_personal_hash' if self.personal_windows else 'verified_device_hash')
        verified = saved is not None and prior.get(hash_field) == key_hash(saved)
        replaceable = managed or (verified and not self.personal_windows) or (saved is not None and self.private_key)
        if saved is not None and key != saved and not replaceable:
            raise SetupError('CONFIG_CONFLICT')
        try:
            spec, ids = spec_source(self.line, route, credential=lambda _: key)
        except EmptyModelCatalog:
            # Only an authenticated refresh of this exact saved installation
            # can withdraw launchers. A replacement key must leave it intact.
            if not retire_on_empty or not raw or not (managed or verified) or key != saved:
                raise
            spec, ids, codex_found = None, [], False
        except SetupError as exc:
            denied = isinstance(exc, DeviceAccessDenied) or (
                (self.personal_windows or self.unified) and exc.code == 'AUTH_DENIED' and exc.http_status in (401, 403))
            if denied and retire_on_empty and raw and (managed or verified) and key == saved:
                suspended = json.loads(raw)
                suspended['device_denied'] = True
                _replace(self.manifest, json.dumps(suspended).encode(), _digest(raw))
            if exc.code == 'AUTH_DENIED' and replaceable and supplied is None:
                raise SetupError('AUTH_REQUIRED') from None
            raise
        if progress is not None:
            progress('configure')
        base = tomllib.loads(spec)['model_providers'][self.provider]['base_url'] if spec else None
        codex_ids = self.personal_protocols['responses'] if spec and self.personal_protocols is not None else ids
        codex_found = codex_found and bool(codex_ids)
        if codex_found:
            recover_pending(self.codex, self.line)
        self.authorized(prior['files'])
        if {'codex', 'chatgpt'} & self.blocked.keys():
            codex_found = False
        before = {}
        for path in self.targets():
            try:
                guard(path)
                before[path] = _read(path)
            except (OSError, ConfigError):
                if path in (self.link, self.archive):
                    self.conflicts.append(path)
                    raise
                # Unused or redirected profiles must not block other clients.
        plans = []
        fallback = None
        if codex_found:
            planned = []

            def build():
                planned[:] = self._codex_plan(before, prior, spec, codex_ids, merge, switch)
                return planned[1]

            try:
                changes = self.planned((self.codex / CONFIG,), build, base, codex_ids, before, prior['files'])
                spec, _, fallback = planned
                if self._unadopted(self.codex / CONFIG, before[self.codex / CONFIG], prior['files']):
                    raise ConfigError('CONFIG_CONFLICT')
                for path in changes:
                    before.setdefault(path, _read(path))
            except (ConfigError, OSError, ValueError, KeyError, TypeError) as exc:
                if isinstance(exc, ConfigError) and exc.code == 'SWITCH_REQUIRED':
                    raise
                # A damaged Codex file must not stop the other clients.
                codex_found, changes = False, {}
            if changes and self.isolated_windows_codex:
                changes[self.isolated_codex_state] = b'1\n'
                link = self.names[self.isolated_codex_link]
                if before[link] is None or str(link) in prior['files']:
                    if icon := shortcut(
                            self.state, self.archive, codex=True, personal=(self.personal_windows or self.unified)):
                        changes[link] = icon
                elif icon := before[link]:
                    changes[link] = icon
            plans.append(('Codex CLI' if self.isolated_windows_codex else 'Codex', changes))
        self.codex_ready = codex_found
        if spec is None:
            plans.extend(retire_on_empty(prior))
        else:
            plans.extend(self.extra_plans(base, ids, route, key, before, prior))
            if codex_selected and self.isolated_windows_codex and not self.codex_ready:
                plans.extend(self.pause_personal_codex(prior))
        ready, skipped, output = [], [], {}
        files = prior['files']
        for label, changes in plans:
            try:
                changes = {path: client_config.merge(path, before.get(path), content)
                           for path, content in changes.items()}
            except ValueError:
                changes = {}
            if not changes or not changes.keys() <= before.keys() or any(
                    self._unadopted(path, before[path], files) for path in changes):
                if label is None:
                    continue
                if spec is None:
                    raise ConfigError('CONFIG_CONFLICT')
                skipped.append(label)
                continue
            if changes.keys() & output.keys():
                if label is None:
                    continue
                raise ConfigError('CONFIG_CONFLICT')
            output.update(changes)
            if label is not None:
                ready.append(label)
        if not ready:
            if skipped:
                return [], skipped
            raise SetupError('CLIENT_MISSING')
        self.conflicts += [path for path in (self.link, self.archive)
                           if before[path] is not None and str(path) not in files]
        if self.conflicts:
            raise ConfigError('CONFIG_CONFLICT')
        output[self.archive] = Path(sys.argv[0]).read_bytes()
        # The entry names the program and folders in use now, so a later cleanup finds the same files.
        context = [sys.executable, profile_context()]
        current = prior.get('cleanup_context') == context
        link = before[self.link] if before[self.link] and current else self.cleanup_entry()
        if link:
            output[self.link] = link
            prior['cleanup_context'] = context
        self.unlinked = not (link or before[self.link])
        self.validate(output)
        undo = {}
        for path, content in output.items():
            old = before[path]
            entry, icon = files.get(str(path)), self.icon(path)
            if old not in (None, content) and (_digest(old) not in (entry['before_hash'], entry['after_hash'])
                                               if entry else icon):
                # Only generated files get here. Keep the edited copy and write a working one.
                self.keep_copy(path, old)
            if old != content:
                undo[str(path)] = _record(path, old, content)
            if old != content or icon and not entry:
                # Cleanup removes an icon. It never puts an earlier one back.
                record = entry or _record(path, None if icon else old, content)
                if not entry and old and client_config.kind(path):
                    record |= self._user_text(str(path), old)
                files[str(path)] = dict(record, after_hash=_digest(content))
        created = key_hash(key) if saved is None else None
        rotation = key_hash(key) if replaceable and key != saved else None
        if created or rotation:
            prior['key'] = created or rotation
        if self.unified:
            prior['verified_unified_hash'] = key_hash(key)
            prior.pop('device_denied', None)
        elif self.personal_windows:
            prior['verified_personal_hash'] = key_hash(key)
            prior.pop('device_denied', None)
        elif retire_on_empty or (self.isolated and self.windows_mode):
            prior['verified_device_hash'] = key_hash(key)
            prior.pop('device_denied', None)
        if self.isolated and not self.personal_windows and not self.unified and self.windows_mode:
            prior['isolated'] = True
        else:
            prior.pop('isolated', None)
        document = json.dumps(prior).encode()
        if document != raw:
            undo[str(self.manifest)] = _record(self.manifest, raw, document)
            output[self.manifest] = document
        journal = dict(line=self.line, files=undo, key=created, rotation=rotation)
        _replace(self.pending, json.dumps(journal).encode(), None)
        try:
            if created:
                self.write_key(self.name, key)
            for path, data in output.items():
                if str(path) in undo:
                    guard(path)
                    _directory(path.parent)
                    _replace(path, data, undo[str(path)]['before_hash'], self._file_mode(path))
                if _read(path) != data:
                    raise ConfigError('VERIFY_FAILED')
            if progress is not None:
                progress('verify')
            if codex_found and not check(self.codex, spec, codex_ids):
                raise ConfigError('VERIFY_FAILED')
            if rotation:
                self.write_key(self.name, key, key_hash(saved))
            self.pending.unlink()
        except (Exception, KeyboardInterrupt):
            self.recover(journal)
            self.pending.unlink()
            raise
        if self.windows_mode and spec is not None:
            self._sync_desktop_harness_shortcuts(output)
        if spec is None:
            raise SetupError('NO_AUTHORIZED_MODELS')
        self.codex_effort_fallback = fallback
        return ready, skipped

    def planned(self, paths, build, base, ids, before, files):
        """Plan one client's files. Text that cannot be combined with our fields is kept only as a copy."""
        if not self.replaceable(paths, files):
            return build()
        try:
            changes = build()
            for path, content in changes.items():
                if client_config.kind(path):
                    client_config.check(path, client_config.merge(path, before.get(path), content),
                                        self.provider, base, self.name, ids, changes)
            return changes
        except (ConfigError, OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            existing = [path for path in paths if before.get(path) is not None]
            if not existing:
                raise
        for path in existing:
            if path not in self.reset:
                self.keep_copy(path, before[path])
            path.unlink()
            before[path] = None
            files.pop(str(path), None)
        return build()

    def replaceable(self, paths, files):
        """Whether the user asked for these files to be written again."""
        return bool(paths) and self.reset.issuperset(paths)

    def complete(self, path, base):
        """Finish a profile from an earlier version, before its contents are compared."""
        try:
            guard(path)
            raw = _read(path)
            if raw is not None and (text := client_config.complete(path, raw, base)) != raw:
                _replace(path, text, _digest(raw))
        except (ConfigError, OSError, ValueError, TypeError, AttributeError):
            # The check before a launch reports this file.
            pass

    def upgrade(self, prior, raw):
        """Change once what an earlier version wrote. The caller holds the setup lock."""
        return raw

    def reset_file(self, path, files):
        """Keep a dated copy, then leave only text to which our fields can be added again."""
        guard(path)
        self.reset.add(path)
        try:
            raw = _read(path)
        except (ConfigError, OSError):
            # Nothing can be read here. Set it aside as it is.
            copy = self._copy_path(path)
            path.rename(copy)
            self.saved.append(copy)
            files.pop(str(path), None)
            return
        entry = files.get(str(path))
        self.keep_copy(path, raw)
        if path == self.codex / CONFIG:
            try:
                self.codex_model = tomllib.loads(raw.decode('utf-8-sig')).get('model')
            except ValueError:
                pass
        kept = None
        if entry and client_config.kind(path):
            try:
                kept = client_config.without_managed(path, raw, None, self.provider)
            except ValueError:
                # The file cannot be read. The text from before setup may still be usable.
                kept = None if entry['before'] is None else base64.b64decode(entry['before'], validate=True)
            if not client_config.reusable(path, kept, self.name):
                kept = None
        if kept is None:
            path.unlink()
            files.pop(str(path), None)
        else:
            _replace(path, kept, _digest(raw), entry['mode'])
            files[str(path)] = dict(_record(path, kept, kept), mode=entry['mode'])

    def authorized(self, files):
        """Called when the line accepted the device, before any client file is read."""

    def _unadopted(self, path, old, files):
        """A client file whose user edits could not be separated from our fields."""
        entry = files.get(str(path))
        return bool(entry and client_config.kind(path) and old is not None
                    and _digest(old) not in (entry['before_hash'], entry['after_hash']))

    def _file_mode(self, path):
        if path.name in ('read-key', 'credential-helper.sh') and path.is_relative_to(self.state):
            return 0o700
        return 0o600

    def _native_extra_installed(self):
        return set()

    def _codex_plan(self, before, prior, spec, ids, merge, switch):
        path = self.codex / CONFIG
        config = before[path]
        own, extras, model = False, '', self.codex_model
        if config:
            old = tomllib.loads(config.decode('utf-8-sig'))
            own = old.get('model_provider') == self.provider
            if own:
                model = old.get('model')
            if own and str(path) in prior['files']:
                extras = client_config.codex_extras(config, self.provider, spec)
        if model in ids:
            spec = spec.replace(f'model = "{ids[0]}"', f'model = "{model}"', 1)
        if extras:
            # The portal merge accepts only its own provider fields.
            config = client_config.without_managed(path, config, None, self.provider)
        desired = _stage(self.codex, self.state, config, self.provider, spec, ids, merge, switch)
        if extras:
            desired[CONFIG] = desired[CONFIG].rstrip(b'\r\n') + b'\n' + extras.encode()
            tomllib.loads(desired[CONFIG].decode('utf-8-sig'))
        fallback = _reconcile_codex_effort(desired) if own and str(path) in prior['files'] else None
        if self.codex == self.state / 'profiles/codex' and not self.personal_windows and not getattr(self, 'personal', False):
            from image_integration import configure
            rows = self.access_context.rows if self.unified and self.access_context else (
                getattr(self, 'rows', ()) if self.windows_mode else getattr(self, 'message_catalog', ()))
            desired[CONFIG] = configure(desired[CONFIG], self.archive, self.home, None if self.unified else self.line,
                                        rows, managed=str(path) in prior['files'])
        catalog_name = next((name for name in desired if name != CONFIG), None)
        self._codex_catalog_path = (self.codex / catalog_name) if catalog_name else None
        return spec, {self.codex / name: data for name, data in desired.items()}, fallback

    def cleanup_entry(self):
        return shortcut(self.state, self.archive)

    def pause_personal_chat(self, prior):
        # Already-issued Windows .cmd wrappers launch independently of the GUI.
        # Withdraw just those managed launchers, preserving client preferences.
        shortcuts = {self.names.get(path, path) for path in self._client_targets() if path.suffix == '.cmd'}
        paused = {path: b'@echo off\r\necho AURELIS: no Chat models available. Run setup again.\r\nexit /b 2\r\n'
                  for path in shortcuts if str(path) in prior['files']}
        return [('Chat 入口已停用', paused)] if paused else []

    @property
    def isolated_codex_state(self):
        return self.codex / 'launch-enabled'

    @property
    def isolated_codex_link(self):
        name = (
            'AURELIS - Codex CLI.lnk' if self.unified else
            'AURELIS 个人额度 - Codex CLI.lnk' if self.personal_windows else
            f'AURELIS {self.line} - Codex CLI.lnk'
        )
        return self.cleanup_path().with_name(name)

    @property
    def personal_codex_state(self):
        return self.isolated_codex_state

    @property
    def personal_codex_link(self):
        return self.isolated_codex_link

    def pause_personal_codex(self, prior):
        if str(self.isolated_codex_state) not in prior['files']:
            return []
        return [('Codex CLI 入口已停用', {self.isolated_codex_state: b'0\n'})]

    def validate_isolated_codex_profile(self, files):
        """Read-only launch validation within the current verified installation."""
        def managed(path):
            guard(path)
            raw = _read(path)
            if not raw or _digest(raw) != files.get(str(path), {}).get('after_hash'):
                raise SetupError('CLIENT_CONFIG_CHANGED')
            return raw

        if managed(self.isolated_codex_state) != b'1\n':
            raise SetupError('AUTH_DENIED')
        cfg = tomllib.loads(managed(self.codex / CONFIG).decode('utf-8-sig'))
        catalog = Path(cfg['model_catalog_json'])
        if catalog.parent != self.codex or not re.fullmatch(
                f'{re.escape(self.provider)}-[a-f0-9]{{16}}[.]json', catalog.name):
            raise SetupError('CLIENT_CONFIG_CHANGED')
        managed(catalog)

    def open_isolated_codex(self, project):
        from windows_apps import command_path
        if not self.isolated_windows_codex:
            raise SetupError('UNTRUSTED')
        if not project.is_absolute() or not project.is_dir():
            raise SetupError('CLIENT_MISSING')
        command = command_path('codex', self.home)
        if command is None:
            raise SetupError('CLIENT_MISSING')
        try:
            with _lock(self.state.parent):
                guard(self.manifest)
                self.recover_interrupted()
                manifest = json.loads(_read(self.manifest) or b'{}')
                key = self.read_key(self.name)
                expected_hash = (
                    manifest.get('verified_unified_hash') if self.unified else
                    manifest.get('verified_personal_hash') if self.personal_windows else
                    (manifest.get('verified_device_hash') or manifest.get('key'))
                )
                if manifest.get('line') != self.line or not key or key_hash(key) != expected_hash:
                    raise SetupError('AUTH_REQUIRED')
                if manifest.get('device_denied'):
                    raise SetupError('AUTH_DENIED')
                files = manifest['files']

                self.validate_isolated_codex_profile(files)
                env = {k: v for k, v in client_config.clean_environment('codex', os.environ).items()
                       if not k.upper().startswith(('CODEX_', 'OPENAI_', 'CHATGPT_'))}
                env.update(CODEX_HOME=str(self.codex), **{self.name: key})
                subprocess.Popen([str(command), '-c', 'cli_auth_credentials_store="file"'], cwd=project, env=env,
                                 creationflags=getattr(subprocess, 'CREATE_NEW_CONSOLE', 0))
        except (ConfigError, OSError, KeyError, ValueError, TypeError, AttributeError):
            raise SetupError('CLIENT_CONFIG_CHANGED') from None

    def open_personal_codex(self, project):
        if not (self.personal_windows or self.unified):
            raise SetupError('UNTRUSTED')
        return self.open_isolated_codex(project)

    def retire_personal(self, prior):
        plans = self.pause_personal_chat(prior) + self.pause_personal_codex(prior)
        if not plans:
            raise EmptyModelCatalog()
        return plans

    def extra_plans(self, base, ids, route, key, before, prior):
        def placed(changes):
            return {self.names.get(path, path): content for path, content in changes.items()}

        if self.unified and self.access_context is not None:
            import coexist
            import genai
            import profiles
            root = self.state / 'profiles'
            guard(root / 'profile')
            plans = [(label, placed(changes)) for label, changes in profiles.unified_plan(
                self.home, root, self.link.parent, self.access_context,
                selected_clients=self._selected_clients)]
            plans = [(label, changes if all(
                path in before and (before[path] is None or str(path) in prior['files'] or client_config.kind(path))
                for path in changes) else {}) for label, changes in plans]
            installed = set(self._native_extra_installed())
            if self.codex_ready:
                installed.add('codex')
            label_to_client = {'Pi CLI': 'pi', 'OpenCode CLI': 'opencode', 'DeepSeek Harness': 'dsh'}
            for label, changes in plans:
                if changes and label in label_to_client:
                    installed.add(label_to_client[label])
            oc_major = None
            for label, changes in plans:
                if label == 'OpenCode CLI' and changes:
                    for p, raw_c in changes.items():
                        if p.name in ('opencode.json', 'opencode.jsonc'):
                            try:
                                parsed = json.loads(raw_c.decode('utf-8-sig'))
                                oc_major = 1 if 'provider' in parsed else 2
                            except ValueError:
                                pass
                            break
            native_plans, modes = coexist.plan_native_coexist(
                self.home, self._global_codex, self.state, self.access_context,
                before=before, prior_files=prior['files'],
                os_name='nt' if self.windows_mode else 'posix',
                codex_catalog_path=self._codex_catalog_path,
                installed_clients=installed,
                selected_clients=self._selected_clients,
                opencode_major=oc_major,
            )
            self.native_coexist_modes = modes
            plans.extend(native_plans)
            owned = frozenset({path for path in before if str(path) in prior['files']}
                              | {usual for usual, path in self.names.items() if path != usual})
            if self.access_context.models_for('genai'):
                extra = genai.plan_unified(self.home, self.access_context, owned=owned,
                                           selected_clients=self._selected_clients)
                plans.extend((label, placed(changes)) for label, changes in extra)
            return plans
        if self.personal_windows:
            import profiles
            ids = self.personal_protocols['chat']
            if not ids:
                return self.pause_personal_chat(prior)
            root = self.state / 'profiles'
            guard(root / 'profile')
            plans = [(label, placed(changes)) for label, changes in profiles.personal_plan(
                self.home, root, self.link.parent, base, ids,
                selected_clients=self._selected_clients)]
            return [(label, changes if all(
                path in before and (before[path] is None or str(path) in prior['files'] or client_config.kind(path))
                for path in changes) else {}) for label, changes in plans]
        profiles, genai = self.adapters
        if self.isolated and self.windows_mode:
            root = self.state / 'profiles'
            guard(root / 'profile')
            raw_plans = [(label, placed(changes)) for label, changes in profiles.isolated_plan(
                self.home, root, self.link.parent, base, ids, self.name, self.line,
                selected_clients=self._selected_clients)]
            plans = [(label, changes if all(
                path in before and (before[path] is None or str(path) in prior['files'] or client_config.kind(path))
                for path in changes) else {}) for label, changes in raw_plans]
        else:
            plans = profiles.plan(self.home, base, ids, self.name, self.line,
                                  selected_clients=self._selected_clients)
        owned = frozenset({path for path in before if str(path) in prior['files']}
                          | {usual for usual, path in self.names.items() if path != usual})
        extra = genai.plan(self.home, base, ids, self.name, self.line, owned=owned,
                           selected_clients=self._selected_clients)
        if extra:
            eligible = genai_ids(route, key, ids)
            if eligible != ids:
                extra = genai.plan(self.home, base, eligible, self.name, self.line, owned=owned,
                                   selected_clients=self._selected_clients)
            plans.extend((label, placed(changes)) for label, changes in extra)
        return plans
