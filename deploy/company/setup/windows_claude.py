"""Launch the native Windows Claude Code CLI with an isolated GPT profile."""
import json
import os
from pathlib import Path
import subprocess

import client_config
from configure import ConfigError, _directory, _lock, _read
from engine import HOST, LINE, UNIFIED_BASE, UNIFIED_LINE, EmptyModelCatalog, SetupError, prepare
from fleet import Fleet, guard, key_hash, shortcut
from linux_profiles import PERSONAL_BASE, launch, message_profile
from windows_apps import claude_code_executable
import aurelis_image
from image_integration import MODEL as IMAGE_MODEL
import windows_desktop

LABEL = 'Claude Code · GPT 专线'
PAUSED = 'Claude Code · GPT 专线已停用'
PERSONAL_LABEL = 'Claude Code · GPT 个人额度'
PERSONAL_PAUSED = 'Claude Code · GPT 个人额度已停用'
UNIFIED_LABEL = 'Claude Code'
UNIFIED_PAUSED = 'Claude Code 入口已停用'


class GPTFleet(Fleet):
    """Extend the same Windows install and rollback transaction with one optional CLI.

    Without accepted models it only withdraws or cleans up an earlier entry.
    """

    def __init__(self, *args, route, models, **kwargs):
        super().__init__(*args, **kwargs)
        valid_route = route is None if (self.personal_windows or self.unified) else (
            isinstance(route, str) and LINE.fullmatch(route))
        if not valid_route or ((self.personal_windows or self.unified) and models):
            raise SetupError('UNTRUSTED')
        self.route, self.models = route, models
        self.base = (UNIFIED_BASE if self.unified else
                     PERSONAL_BASE if self.personal_windows else f'https://{HOST}/connect/{route}/v1')
        self.label = (UNIFIED_LABEL if self.unified else
                      PERSONAL_LABEL if self.personal_windows else LABEL)
        self.paused = (UNIFIED_PAUSED if self.unified else
                       PERSONAL_PAUSED if self.personal_windows else PAUSED)
        self.profiles = self.state / 'profiles'
        self.settings = self.profiles / 'claude-gpt/aurelis-settings.json'
        self.claude_link = self._claude_path()
        self.opencode_desktop_link = self.cleanup_path().with_name(windows_desktop.OPENCODE_SHORTCUT)
        self.agy_desktop_link = self.cleanup_path().with_name(windows_desktop.AGY_SHORTCUT)
        self.codex_desktop_link = self.cleanup_path().with_name(
            windows_desktop.CODEX_DESKTOP_SHORTCUT if self.unified else f'AURELIS {self.line} - Codex App.lnk')
        self.pi_desktop_link = self.cleanup_path().with_name(windows_desktop.PI_DESKTOP_SHORTCUT)
        self.newmax_link = self.cleanup_path().with_name(self._newmax_name())
        self.workbuddy_link = self.cleanup_path().with_name(self._workbuddy_name())
        self.claude_desktop_link = self.cleanup_path().with_name(
            windows_desktop.CLAUDE_DESKTOP_SHORTCUT if self.unified else f'AURELIS {self.line} - Claude Desktop.lnk')
        self.claude_desktop_isolated = False
        self.service_changed = False

    @property
    def direct_claude_desktop(self):
        return not self.unified and not self.personal_windows and self.route == self.line and self.isolated

    def _newmax_name(self):
        return windows_desktop.NEWMAX_SHORTCUT if self.unified else f'AURELIS {self.line} - NewMax.lnk'

    def _workbuddy_name(self):
        return windows_desktop.WORKBUDDY_SHORTCUT if self.unified else f'AURELIS {self.line} - WorkBuddy.lnk'

    def _claude_path(self):
        if self.unified:
            return self.cleanup_path().with_name('AURELIS - Claude Code.lnk')
        scope = '个人额度' if self.personal_windows else self.line
        return self.cleanup_path().with_name(f'AURELIS {scope} - Claude Code GPT.lnk')

    def _mode_clone(self, isolated: bool):
        return GPTFleet(self.home, self._global_codex, self.state.parent, self.line,
                        route=self.route, models=self.models, personal=self.personal_windows,
                        unified=self.unified, isolated=isolated,
                        read_key=self.read_key, write_key=self.write_key)

    def neighbour(self, line):
        if line == UNIFIED_LINE:
            return GPTFleet(self.home, self._global_codex, self.state.parent, line, route=None, models=(), unified=True,
                            read_key=self.read_key, write_key=self.write_key)
        if line == 'personal':
            return GPTFleet(self.home, self._global_codex, self.state.parent, line, route=None, models=(), personal=True,
                            read_key=self.read_key, write_key=self.write_key)
        return GPTFleet(self.home, self._global_codex, self.state.parent, line, route=self.route or line, models=(),
                        read_key=self.read_key, write_key=self.write_key)

    def targets(self):
        paths = super().targets() | {self.settings, self.claude_link}
        if not self.unified and not self.personal_windows and self.isolated:
            paths |= {windows_desktop.codex_desktop_marker(self.profiles),
                      self.names.get(self.codex_desktop_link, self.codex_desktop_link)}
        if self.direct_claude_desktop:
            paths |= {windows_desktop.newmax_marker(self.profiles), self.newmax_link}
            paths |= {windows_desktop.workbuddy_marker(self.profiles), self.workbuddy_link}
            paths |= {windows_desktop.claude_desktop_marker(self.profiles),
                      windows_desktop.claude_desktop_helper(self.profiles),
                      windows_desktop.claude_desktop_isolated_config_path(self.profiles),
                      windows_desktop.claude_desktop_isolated_meta_path(self.profiles),
                      self.claude_desktop_link}
        if self.unified:
            paths |= {
                *windows_desktop.opencode_files(self.profiles),
                windows_desktop.opencode_service(self.profiles),
                windows_desktop.opencode_port_path(self.profiles),
                windows_desktop.agy_marker(self.profiles),
                windows_desktop.codex_desktop_marker(self.profiles),
                windows_desktop.pi_desktop_marker(self.profiles),
                windows_desktop.newmax_marker(self.profiles),
                windows_desktop.workbuddy_marker(self.profiles),
                windows_desktop.claude_desktop_marker(self.profiles),
                windows_desktop.claude_desktop_helper(self.profiles),
                windows_desktop.claude_desktop_isolated_config_path(self.profiles),
                windows_desktop.claude_desktop_isolated_meta_path(self.profiles),
                windows_desktop.claude_desktop_config_path(self.home),
                windows_desktop.claude_desktop_meta_path(self.home),
                self.opencode_desktop_link,
                self.agy_desktop_link,
                self.codex_desktop_link,
                self.pi_desktop_link,
                self.newmax_link,
                self.workbuddy_link,
                self.claude_desktop_link,
            }
        return paths

    def icons(self):
        links = super().icons() | {self._claude_path()}
        if not self.unified and not self.personal_windows and self.isolated:
            links.add(self.cleanup_path().with_name(f'AURELIS {self.line} - Codex App.lnk'))
        if self.direct_claude_desktop:
            links.add(self.cleanup_path().with_name(self._newmax_name()))
            links.add(self.cleanup_path().with_name(self._workbuddy_name()))
            links.add(self.cleanup_path().with_name(f'AURELIS {self.line} - Claude Desktop.lnk'))
        if self.unified:
            links |= windows_desktop.icons(self.cleanup_path().parent)
        return links

    def locate(self, files):
        super().locate(files)
        self.claude_link = self.names[self._claude_path()]
        if not self.unified and not self.personal_windows and self.isolated:
            usual = self.cleanup_path().with_name(f'AURELIS {self.line} - Codex App.lnk')
            self.codex_desktop_link = self.names[usual]
        if self.direct_claude_desktop:
            self.newmax_link = self.names[self.cleanup_path().with_name(self._newmax_name())]
            self.workbuddy_link = self.names[self.cleanup_path().with_name(self._workbuddy_name())]
            self.claude_desktop_link = self.names[self.cleanup_path().with_name(f'AURELIS {self.line} - Claude Desktop.lnk')]
        if self.unified:
            self.opencode_desktop_link = self.names[
                self.cleanup_path().with_name(windows_desktop.OPENCODE_SHORTCUT)
            ]
            self.agy_desktop_link = self.names[
                self.cleanup_path().with_name(windows_desktop.AGY_SHORTCUT)
            ]
            self.codex_desktop_link = self.names[
                self.cleanup_path().with_name(windows_desktop.CODEX_DESKTOP_SHORTCUT)
            ]
            self.pi_desktop_link = self.names[
                self.cleanup_path().with_name(windows_desktop.PI_DESKTOP_SHORTCUT)
            ]
            self.newmax_link = self.names[self.cleanup_path().with_name(windows_desktop.NEWMAX_SHORTCUT)]
            self.workbuddy_link = self.names[self.cleanup_path().with_name(windows_desktop.WORKBUDDY_SHORTCUT)]
            self.claude_desktop_link = self.names[
                self.cleanup_path().with_name(windows_desktop.CLAUDE_DESKTOP_SHORTCUT)
            ]

    def restore(self, data, pending=False, *, installed_snapshot=None, keep_key=False):
        if data.get('line') != self.line:
            raise ConfigError('ROLLBACK_FAILED')
        if (self.unified or self.direct_claude_desktop) and not pending and not keep_key:
            marker = windows_desktop.newmax_marker(self.profiles)
            if str(marker) in data['files']:
                self.validate(data['files'], pending)
                windows_desktop.newmax_profile.cleanup(self.profiles / windows_desktop.NEWMAX_CLIENT)
            wb_marker = windows_desktop.workbuddy_marker(self.profiles)
            if str(wb_marker) in data['files']:
                self.validate(data['files'], pending)
                windows_desktop.workbuddy_profile.cleanup(
                    self.profiles / windows_desktop.WORKBUDDY_CLIENT,
                    home=None if self.direct_claude_desktop else self.home,
                )
        if self.unified and not pending and windows_desktop._installed_opencode_paths(self.profiles, data['files']):
            windows_desktop.linux_profiles.purge_opencode_http_cache(
                self.profiles / windows_desktop.OPENCODE_CLIENT)
        return super().restore(data, pending, installed_snapshot=installed_snapshot, keep_key=keep_key)

    def install(self, prior, raw, *, route, claude_only=False, **kwargs):
        if route != self.route:
            raise SetupError('UNTRUSTED')
        self.rows = []
        self.desktop_rows = []
        self.direct_response_models = []
        self.claude_only = claude_only
        if claude_only:
            kwargs['codex_found'] = False

        options = {}
        if not self.personal_windows and not self.unified and (self.models or str(self.settings) in prior['files'] or self.direct_claude_desktop):
            def source(line, route, credential):
                return prepare(line, route, credential=credential, on_models=self.rows.extend,
                               **({'on_messages': self.desktop_rows.extend,
                                   'on_responses': self.direct_response_models.extend} if self.direct_claude_desktop else {}))
            options = dict(source=source, retire_on_empty=self.retire)
        return super().install(prior, raw, route=route, **options, **kwargs)

    def personal_catalog_ready(self, rows):
        self.rows = rows

    def unified_context_ready(self, context):
        self.rows = list(context.rows)

    def retire_personal(self, prior):
        plans = []
        if str(self.settings) in prior['files']:
            plans.extend(self.retire(prior))
        if self.unified:
            plans.extend(windows_desktop.retire(self.profiles, prior['files'], home=self.home))
        plans.extend(self.pause_personal_chat(prior) + self.pause_personal_codex(prior))
        if not plans:
            raise EmptyModelCatalog()
        return plans

    def retire(self, prior):
        plans = []
        if self.direct_claude_desktop:
            plans.extend(windows_desktop.retire(self.profiles, prior['files']))
        if str(self.settings) not in prior['files']:
            if plans:
                return plans
            raise EmptyModelCatalog()
        # Do not change the existing link target. It checks this marker before
        # starting the client, so a withdrawn grant cannot reopen a stale profile.
        return plans + [(self.paused, {self.settings: b'{}\n'})]

    def _native_extra_installed(self):
        extra = set()
        if not self.unified:
            return extra
        if windows_desktop.opencode_desktop_executable(self.home) is not None:
            extra.add('opencode-desktop')
        if windows_desktop.pi_desktop_executable(self.home) is not None:
            extra.add('pi-desktop')
        return extra

    def extra_plans(self, base, ids, route, key, before, prior):
        if base != self.base:
            raise SetupError('UNTRUSTED')
        self.claude_desktop_isolated = False
        plans = [] if self.claude_only else super().extra_plans(base, ids, route, key, before, prior)
        if self.unified and not self.claude_only and self.access_context is not None:
            pi_ready = any(label == 'Pi CLI' and changes for label, changes in plans)
            desktop_plans = windows_desktop.plan(
                self.home, self.profiles, self.cleanup_path().parent, self.state, self.archive,
                context=self.access_context, before=before, prior_files=prior['files'],
                link_paths={
                    windows_desktop.OPENCODE_CLIENT: self.opencode_desktop_link,
                    windows_desktop.AGY_CLIENT: self.agy_desktop_link,
                    windows_desktop.CODEX_DESKTOP_CLIENT: self.codex_desktop_link,
                    windows_desktop.PI_DESKTOP_CLIENT: self.pi_desktop_link,
                    windows_desktop.NEWMAX_CLIENT: self.newmax_link,
                    windows_desktop.WORKBUDDY_CLIENT: self.workbuddy_link,
                    windows_desktop.CLAUDE_DESKTOP_CLIENT: self.claude_desktop_link,
                },
                planned_fn=self.planned,
                codex_ready=bool(getattr(self, 'codex_ready', False)),
                pi_ready=pi_ready,
                selected_clients=self._selected_clients,
            )
            claude_marker = windows_desktop.claude_desktop_marker(self.profiles)
            for label, changes in desktop_plans:
                if label == windows_desktop.CLAUDE_DESKTOP_LABEL and claude_marker in changes:
                    try:
                        self.claude_desktop_isolated = bool(json.loads(changes[claude_marker]).get('isolated'))
                    except ValueError:
                        pass
            plans.extend(desktop_plans)
        if not self.unified and not self.personal_windows and self.isolated and not self.claude_only:
            if self._selected_clients is None or {'codex', 'codex-desktop'} & self._selected_clients:
                candidates = self.personal_protocols['responses'] if self.personal_protocols is not None else ids
                marker = windows_desktop.codex_desktop_marker(self.profiles)
                line_plans = windows_desktop._plan_marker_client(
                    marker, prior['files'], before, self.codex_desktop_link, self.state, self.archive,
                    '--codex-desktop', windows_desktop.CODEX_DESKTOP_LABEL, windows_desktop.CODEX_DESKTOP_PAUSED,
                    candidates, self.codex_ready and windows_desktop.codex_desktop_executable(self.home) is not None)
                for label, changes in line_plans:
                    if marker in changes and label == windows_desktop.CODEX_DESKTOP_LABEL:
                        doc = json.loads(changes[marker])
                        doc['base'] = base
                        changes[marker] = json.dumps(doc).encode()
                plans.extend(line_plans)
        if self.direct_claude_desktop and not self.claude_only and (
                self._selected_clients is None or 'newmax' in self._selected_clients):
            plans.extend(windows_desktop._plan_marker_client(
                windows_desktop.newmax_marker(self.profiles), prior['files'], before,
                self.newmax_link, self.state, self.archive,
                '--newmax', windows_desktop.NEWMAX_LABEL, windows_desktop.NEWMAX_PAUSED,
                self.direct_response_models,
                windows_desktop.newmax_profile.find_windows(self.home) is not None,
                base=base,
                image_models=windows_desktop.newmax_profile.authorized_image_models(self.rows),
            ))
        if self.direct_claude_desktop and not self.claude_only and (
                self._selected_clients is None or 'workbuddy' in self._selected_clients):
            plans.extend(windows_desktop._plan_marker_client(
                windows_desktop.workbuddy_marker(self.profiles), prior['files'], before,
                self.workbuddy_link, self.state, self.archive,
                '--workbuddy', windows_desktop.WORKBUDDY_LABEL, windows_desktop.WORKBUDDY_PAUSED,
                self.direct_response_models,
                windows_desktop.workbuddy_profile.find_windows(self.home) is not None,
                base=base,
                extra={
                    'response_models': list(self.direct_response_models),
                    'chat_models': list(self.direct_response_models),
                    'image_authorized': bool(aurelis_image._supports(self.rows, IMAGE_MODEL)),
                },
            ))
        if self.direct_claude_desktop and not self.claude_only and (
                self._selected_clients is None or 'claude-desktop' in self._selected_clients):
            plans.extend(windows_desktop._plan_claude_desktop(
                self.home, self.profiles, self.state, self.archive, None, before, prior['files'],
                self.claude_desktop_link, isolate_only=True, base=base,
                key_env=self.name, device_rows=self.desktop_rows,
                catalog_rows=self.rows, line=self.line))
            self.claude_desktop_isolated = any(
                label == windows_desktop.CLAUDE_DESKTOP_LABEL and
                windows_desktop.claude_desktop_marker(self.profiles) in changes
                for label, changes in plans)
        if not self.claude_only and self._selected_clients is not None and 'claude-gpt' not in self._selected_clients:
            return plans
        installed = str(self.settings) in prior['files']
        if self.unified:
            candidates = self.access_context.models_for('messages') if self.access_context is not None else []
            profile = message_profile(self.profiles, base, candidates, self.rows, candidates, unified=True)
        else:
            candidates = self.personal_protocols['messages'] if self.personal_windows else self.models
            profile = message_profile(self.profiles, base, ids, self.rows, candidates)
        if not profile:
            if installed:
                plans.extend(self.retire(prior))
            elif self.models and claude_code_executable(self.home):
                plans.append((self.label, {}))
            return plans
        if not claude_code_executable(self.home):
            return plans + self.retire(prior) if installed else plans
        link = self.claude_link
        if self.settings not in before or link not in before or (
                before[link] is not None and str(link) not in prior['files']):
            return plans + [(self.label, {})]
        changes = self.planned((self.settings,), lambda: profile[1], base, profile[0], before, prior['files'])
        # The assistant window opens Claude Code as well, so this icon is optional.
        if before[link] is None or str(link) in prior['files']:
            if icon := shortcut(self.state, self.archive, project=True):
                changes[link] = icon
        elif icon := before[link]:
            changes[link] = icon
        return plans + [(self.label, changes)]

    def replaceable(self, paths, files):
        if not self.unified:
            return super().replaceable(paths, files)
        return all(path in self.reset or str(path) not in files for path in paths)

    def installed_files(self, files):
        if str(self.settings) in files:
            self.complete(self.settings, self.base)
        super().installed_files(files)
        self.service_changed = False
        if self.unified:
            try:
                windows_desktop.check_opencode_service(self.profiles, files)
            except (ConfigError, OSError, SetupError, ValueError):
                self.service_changed = True

    def authorized(self, files):
        raw = _read(self.settings)
        if raw and str(self.settings) in files and not self._retired(raw) and not self._valid(raw):
            self.reset_file(self.settings, files)
        if self.unified:
            oc_files = windows_desktop.opencode_files(self.profiles)
            managed = [path for path in oc_files if str(path) in files]
            has_unmanaged = any(
                path not in managed and (os.path.lexists(path) or _read(path) is not None)
                for path in oc_files
            ) if managed else False
            for path in oc_files:
                if str(path) not in files and not (managed and has_unmanaged):
                    continue
                if os.path.lexists(path):
                    oc_raw = _read(path)
                    if (str(path) not in files or has_unmanaged or (
                            oc_raw and not windows_desktop.is_retired_opencode(path, oc_raw)
                            and not windows_desktop.is_valid_opencode(path, oc_raw, self.provider, self.base, self.name))):
                        self.reset_file(path, files)
            if self.service_changed:
                for path in (windows_desktop.opencode_service(self.profiles),
                             windows_desktop.opencode_port_path(self.profiles)):
                    if os.path.lexists(path):
                        self.reset_file(path, files)
                    else:
                        files.pop(str(path), None)
                self.service_changed = False
            self._repair_isolated_codex_and_pi(files)

    def _repair_isolated_codex_and_pi(self, files):
        """Reset tampered private unified Codex or Pi profiles so re-runs self-heal cleanly."""
        codex_cfg = self.codex / 'config.toml'
        if str(codex_cfg) in files and os.path.lexists(codex_cfg) and _read(self.personal_codex_state) != b'0\n':
            try:
                guard(codex_cfg)
                raw_cfg = _read(codex_cfg)
                if not raw_cfg:
                    raise ValueError('Empty isolated Codex config')
                client_config.check(codex_cfg, raw_cfg, self.provider, self.base, self.name)
                import re
                import tomllib
                from fleet import _digest
                catalog = Path(tomllib.loads(raw_cfg.decode('utf-8-sig'))['model_catalog_json'])
                if (catalog.parent != self.codex
                        or not re.fullmatch(f'{re.escape(self.provider)}-[a-f0-9]{{16}}[.]json', catalog.name)
                        or _digest(_read(catalog)) != files.get(str(catalog), {}).get('after_hash')):
                    raise ValueError('Changed isolated Codex catalog')
            except (ConfigError, OSError, KeyError, TypeError, UnicodeDecodeError, ValueError):
                self.reset_file(codex_cfg, files)

        for pi_file in (self.profiles / 'pi/models.json', self.profiles / 'pi/settings.json'):
            if str(pi_file) in files and os.path.lexists(pi_file):
                try:
                    guard(pi_file)
                    pi_raw = _read(pi_file)
                    if not pi_raw:
                        raise ValueError('Empty Pi config')
                    client_config.check(pi_file, pi_raw, self.provider, self.base, self.name)
                except (ConfigError, OSError, ValueError):
                    self.reset_file(pi_file, files)

    def _retired(self, raw):
        """A withdrawn grant removes the managed fields and keeps the user's own settings."""
        try:
            return not client_config.load(self.settings, raw).keys() & {'model', 'availableModels'}
        except ValueError:
            return False

    def _valid(self, raw):
        try:
            client_config.check(self.settings, raw, self.provider, self.base, self.name)
        except ValueError:
            return False
        return True

    def _read_launch(self):
        self.recover_interrupted()
        manifest = json.loads(_read(self.manifest) or b'{}')
        if manifest.get('line') != self.line:
            raise SetupError('AUTH_REQUIRED')
        if manifest.get('device_denied'):
            raise SetupError('AUTH_DENIED')
        guard(self.settings)
        self.complete(self.settings, self.base)
        raw = _read(self.settings)
        if str(self.settings) not in manifest['files']:
            raise SetupError('AUTH_REQUIRED')
        if raw and self._retired(raw):
            raise SetupError('AUTH_DENIED')
        if not raw or not self._valid(raw):
            raise SetupError('CLIENT_CONFIG_CHANGED')
        ids = client_config.load(self.settings, raw)['availableModels']
        key = self.read_key(self.name)
        checked_key = ('verified_unified_hash' if self.unified else
                       'verified_personal_hash' if self.personal_windows else 'verified_device_hash')
        if not key or key_hash(key) != manifest.get(checked_key):
            raise SetupError('AUTH_REQUIRED')
        return launch(self.profiles, 'claude-gpt', self.base, ids, self.name, key, unified=self.unified)

    def open_project(self, directory):
        project = Path(directory)
        if not project.is_absolute() or not project.is_dir():
            raise SetupError('CLIENT_MISSING')
        command = claude_code_executable(self.home)
        if command is None:
            raise SetupError('CLIENT_MISSING')
        try:
            guard(self.manifest)
            with _lock(self.state.parent):
                delta, args = self._read_launch()
                delta.pop(self.name)
                profile = Path(delta['HOME'])
                _directory(Path(delta['CLAUDE_CONFIG_DIR']))
                env = client_config.clean_environment('claude-gpt', os.environ)
                env.update(delta, USERPROFILE=str(profile))
                subprocess.Popen([str(command), *args], cwd=project, env=env,
                                 creationflags=getattr(subprocess, 'CREATE_NEW_CONSOLE', 0))
        except (ConfigError, OSError, KeyError, ValueError, TypeError, AttributeError):
            raise SetupError('CONFIG_CONFLICT') from None

    def open_desktop(self, client):
        if not self.unified and (self.personal_windows or not self.isolated
                                 or (client != windows_desktop.CODEX_DESKTOP_CLIENT
                                     and not (self.direct_claude_desktop and client in (
                                         windows_desktop.CLAUDE_DESKTOP_CLIENT,
                                         windows_desktop.NEWMAX_CLIENT,
                                         windows_desktop.WORKBUDDY_CLIENT)))):
            raise SetupError('UNTRUSTED')
        return windows_desktop.open_desktop(
            self.home, self.state, client,
            read_key=self.read_key, recover=self.recover_interrupted,
            line=self.line, base=self.base, key_env=self.name, provider=self.provider,
        )
