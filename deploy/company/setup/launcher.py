"""Windows setup, optional client installation, and offline cleanup."""
import json
from pathlib import Path
import os
import queue
import shutil
import sys
import tempfile
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog
import webbrowser

from engine import apply, SetupError
from fleet import Fleet, load_context
from repair import local_failure, scan_clients, expire_reports, guidance, saved_notice, write_report
import ui_theme


UNIFIED_UNSUPPORTED = frozenset()
LEGACY_ONLY_EXCLUDED = frozenset({'agy-desktop', 'pi-desktop', 'claude-desktop', 'newmax', 'workbuddy'})


def detect_app():
    from windows_apps import codex_desktop_executable
    return codex_desktop_executable() is not None


def detect_codex(*, include_desktop=True):
    # Match the executable and npm shim used by the existing Windows setup.
    return bool(shutil.which('codex.exe') or shutil.which('codex.cmd')) or (include_desktop and detect_app())


def open_codex_project(root, fleet):
    directory = filedialog.askdirectory(parent=root, title='选择 Codex CLI 项目', mustexist=True,
                                         initialdir=str(fleet.home))
    if not directory:
        return
    try:
        if getattr(fleet, 'personal_windows', False) or getattr(fleet, 'unified', False):
            fleet.open_personal_codex(Path(directory))
        else:
            fleet.open_isolated_codex(Path(directory))
    except SetupError as exc:
        messagebox.showerror(
            'Codex CLI',
            guidance(exc.code, getattr(fleet, 'personal_windows', False),
                     unified=getattr(fleet, 'unified', False))[1],
            parent=root,
        )


def open_desktop_client(root, fleet, client):
    import windows_desktop
    titles = {
        windows_desktop.OPENCODE_CLIENT: windows_desktop.OPENCODE_LABEL,
        windows_desktop.AGY_CLIENT: windows_desktop.AGY_LABEL,
        windows_desktop.CODEX_DESKTOP_CLIENT: windows_desktop.CODEX_DESKTOP_LABEL,
        windows_desktop.PI_DESKTOP_CLIENT: windows_desktop.PI_DESKTOP_LABEL,
        windows_desktop.CLAUDE_DESKTOP_CLIENT: windows_desktop.CLAUDE_DESKTOP_LABEL,
        windows_desktop.NEWMAX_CLIENT: windows_desktop.NEWMAX_LABEL,
        windows_desktop.WORKBUDDY_CLIENT: windows_desktop.WORKBUDDY_LABEL,
    }
    title = titles.get(client, client)
    try:
        fleet.open_desktop(client)
    except SetupError as exc:
        messagebox.showerror(
            title,
            guidance(exc.code, getattr(fleet, 'personal_windows', False),
                     unified=getattr(fleet, 'unified', False))[1],
            parent=root,
        )


def open_claude_project(root, fleet):
    directory = filedialog.askdirectory(parent=root, title='选择 Claude Code 项目', mustexist=True,
                                         initialdir=str(fleet.home))
    if not directory:
        return
    try:
        fleet.open_project(Path(directory))
    except SetupError as exc:
        unified = getattr(fleet, 'unified', False)
        personal = getattr(fleet, 'personal_windows', False)
        reason = {
            'CLIENT_MISSING': '请确认已安装 Claude Code，项目文件夹仍然可用。',
            'AUTH_DENIED': ('当前授权没有可用的 Claude Code 模型。' if unified else
                            '当前授权没有可用的 GPT Messages 模型。'),
            'AUTH_REQUIRED': '请重新运行接入助手确认当前授权。',
            'CLIENT_CONFIG_CHANGED': '接入配置已被改动。请重新运行接入助手，原文件会保留一份副本。',
            'SESSION_SOURCE_CHANGED': guidance('SESSION_SOURCE_CHANGED', personal, unified=unified)[1],
            'ENTERPRISE_QUOTA_EXHAUSTED': guidance('ENTERPRISE_QUOTA_EXHAUSTED', personal, unified=unified)[1],
            'PERSONAL_IDENTITY_REQUIRED': guidance('PERSONAL_IDENTITY_REQUIRED', personal, unified=unified)[1],
        }
        messagebox.showerror(fleet.label, reason.get(
            exc.code, '当前配置无法安全打开。请重新运行接入助手检查。'), parent=root)


class Window:
    def __init__(self, root, line, demo, merge, home, reports, route=None, cleanup=False, *,
                 personal=False, unified=False, apps=None, windows_gpt=None, initial_key=None, user_home=None):
        if unified and personal:
            raise SetupError('UNTRUSTED')
        # A unified/personal bundle uses the authenticated /v1 catalog.
        self.unified = unified
        self.windows_gpt = None if demo else (() if unified and windows_gpt is None else windows_gpt)
        self.claude_supported = (not demo) if unified else (
            bool(self.windows_gpt) or (personal and self.windows_gpt is not None))
        self.claude_found = False
        self.personal = personal
        self.apps = apps
        self.codex_found = None
        self.codex_cli_found = True
        self.source = '统一接入' if unified else ('个人额度' if personal else line + ' · 团队额度')
        self.route = None if unified else route
        self.cleaning = cleanup
        self.supplied = None if cleanup or demo else initial_key
        self.switch = False
        self.isolated = True if (personal or unified) else None
        self.selected_clients = None
        self.last_scan = None
        self._preserved_existing = False
        self._skipped_foreign_claude_desktop = False
        self._found_apps = ()
        self._missing_apps = ()
        self._center_install_failures = {}
        self._center_detection_blockers = {}
        self._center_configuring = False
        self._user_home_override = user_home
        self.fleet = None
        self.ready, self.skipped = [], []
        self.root, self.line, self.demo = root, line, demo
        self.merge, self.home, self.reports = merge, home, reports
        self.egress_only = None
        self.mixed_egress = False
        self.egress_ready = False
        self.egress_failed = False
        self.network_only = False
        self._auto_opened_egress = False
        self.events = queue.Queue()
        self.busy = False
        self._onboarding = None
        self._action_row = 0
        self._buttons = []
        P = ui_theme.PALETTE
        root.title('AURELIS 接入 · ' + self.source)
        root.resizable(False, False)
        root.protocol('WM_DELETE_WINDOW', self.close)
        ui_theme.apply_window_chrome(root)

        badge_tone = 'accent' if (unified or personal) else 'gold'
        header, _ = ui_theme.build_header(
            root,
            product='隔离演示' if demo else '客户端接入助手',
            badge=self.source,
            badge_tone=badge_tone,
        )
        header.pack(fill='x')

        outer_pad_x = ui_theme.px(root, 18)
        outer_pad_y = ui_theme.px(root, 14)
        canvas = tk.Frame(root, bg=P['bg'], padx=outer_pad_x, pady=outer_pad_y)
        canvas.pack(fill='both', expand=True)

        card_outer, self.panel = ui_theme.make_card(
            canvas,
            padx=ui_theme.px(root, 24),
            pady=ui_theme.px(root, 18),
        )
        card_outer.pack(fill='both', expand=True)

        self._wrap = ui_theme.px(root, 500)
        self.heading = self.label('', 15, P['ink'], weight='bold', pady=(0, ui_theme.px(root, 5)))
        self.text = self.label('', 10, P['ink_sub'], pady=(0, ui_theme.px(root, 12)))
        tk.Frame(self.panel, bg=P['bg_2'], height=1).pack(fill='x', pady=(0, ui_theme.px(root, 12)))

        self.actions = tk.Frame(self.panel, bg=P['surface'])
        self.actions.pack(fill='x')
        for col in range(6):
            self.actions.columnconfigure(col, weight=1, uniform='act')

        self.status = tk.Label(
            self.panel,
            text='',
            font=ui_theme.font(9),
            wraplength=self._wrap,
            justify='left',
            anchor='w',
            bg=P['surface'],
            fg=P['ink_dim'],
        )
        self.status.pack(fill='x', pady=(ui_theme.px(root, 6), 0))

        if demo:
            self.screen('配置 Codex 桌面版', '在临时目录演练配置和恢复，不读取设备授权或修改实际客户端。')
            self.button('开始配置', self.start, True)
            self.button('演练接入失败', lambda: self.failed('CONFIG_BUSY'))
        else:
            self.screen('配置这台电脑', '正在检查已安装的工具。')
            if self.cleaning or apps is None:
                root.after_idle(self.start)
            else:
                root.after_idle(lambda: self.inspect_apps(automatic=True))
        def _present():
            ui_theme.center_window(root)
            ui_theme.bring_to_front(root)

        root.after_idle(_present)

    def close(self):
        if not self.busy:
            self.root.destroy()

    def label(self, text, size, color=None, *, weight='normal', pady=4):
        P = ui_theme.PALETTE
        widget = tk.Label(
            self.panel,
            text=text,
            font=ui_theme.font(size, weight),
            wraplength=getattr(self, '_wrap', 500),
            justify='left',
            anchor='w',
            bg=P['surface'],
            fg=color or P['ink'],
        )
        widget.pack(fill='x', pady=pady)
        return widget

    def screen(self, heading, text):
        if self._onboarding is not None:
            self._onboarding.destroy()
            self._onboarding = None
            self.actions.pack(fill='x', before=self.status)
        self.heading.config(text=heading)
        self.text.config(text=text)
        self.status.config(text='', fg=ui_theme.PALETTE['ink_dim'])
        self._action_row = 0
        self._buttons = []
        for child in self.actions.winfo_children():
            child.destroy()
        try:
            self.root.geometry('')
        except Exception:
            pass

    def _show_onboarding(self, stage, detail=''):
        if self._onboarding is None:
            self.screen('正在自动接入', '完成后会显示这台电脑的接入结果。')
            # Tk retains the last grid request when its final child is destroyed.
            # Hide the empty chooser so it cannot push progress below the screen.
            self.actions.pack_forget()
            self._onboarding = ui_theme.OnboardingProgress(self.panel)
            ui_theme.center_window(self.root)
        self._onboarding.update_stage(stage, detail)

    def _next_event(self):
        while True:
            event = self.events.get_nowait()
            if event[0] != 'onboarding-stage':
                return event
            self._onboarding.update_stage(*event[1:])

    def _diagnose_onboarding(self, code, *, clients, stage):
        if not self.supplied:
            return '', False
        try:
            local = local_failure(code)
            if local:
                return local, False
            import onboarding
            if onboarding.needs_agent(code, self.supplied):
                self.events.put(('onboarding-stage', 'diagnose', '正在调查接入异常。'))
                diagnosis = onboarding.diagnose(code, self.supplied, platform='windows',
                                                clients=clients, stage=stage)
                if diagnosis == onboarding.RESCAN:
                    return '', stage == 'detect' and code == 'INTERNAL'
                return diagnosis, False
        except Exception:
            # Keep the original error and recovery options available.
            pass
        return '', False

    def _relayout_buttons(self):
        gap = ui_theme.px(self.root, 8)
        primaries = [b for b, p in self._buttons if p]
        secondaries = [b for b, p in self._buttons if not p]
        row = self._action_row

        def place_group(group, per_row):
            nonlocal row
            for idx in range(0, len(group), per_row):
                chunk = group[idx:idx + per_row]
                count = len(chunk)
                span = 6 // count if count in (1, 2, 3) else 2
                for c_idx, btn in enumerate(chunk):
                    pad_l = 0 if c_idx == 0 else gap // 2
                    pad_r = 0 if c_idx == count - 1 else gap // 2
                    btn.grid(
                        row=row,
                        column=c_idx * span,
                        columnspan=span,
                        sticky='ew',
                        padx=(pad_l, pad_r),
                        pady=(0, gap),
                    )
                row += 1

        if len(self._buttons) == 2 and len(primaries) == 1 and len(secondaries) == 1:
            place_group([primaries[0], secondaries[0]], 2)
        else:
            if primaries:
                p_per_row = 1 if len(primaries) == 1 else 2
                place_group(primaries, p_per_row)
            if secondaries:
                long_labels = any(len(str(b.cget('text'))) > 13 for b in secondaries)
                s_per_row = 2 if (len(secondaries) == 2 or (len(secondaries) > 3 and long_labels)) else min(3, len(secondaries))
                place_group(secondaries, s_per_row)
        try:
            self.root.geometry('')
        except Exception:
            pass

    def button(self, text, action, primary=False):
        variant = 'primary' if primary else ('danger' if '清理' in text else 'secondary')
        btn = ui_theme.make_button(
            self.actions,
            text,
            action,
            variant=variant,
            font_size=10,
            padx=14,
            pady=9 if primary else 8,
        )
        self._buttons.append((btn, bool(primary)))
        self._relayout_buttons()
        return btn

    def portal(self):
        webbrowser.open('https://aurelisapi.com/keys' if (self.unified or self.personal) else
                        'https://aurelisapi.com/company?line=' + self.line + '&view=setup')

    def _is_egress_only_line(self, *, fetch=None) -> bool:
        if getattr(self, 'unified', False) or self.personal or self.demo or self.cleaning:
            return False
        installed_file = self.reports.parent / 'Setup' / self.line / 'installed.json'
        if installed_file.is_file():
            return False
        try:
            from engine import get_json
            loader = fetch or get_json
            doc = loader(f'/subscription-catalogs/{self.line}.json')
        except (SetupError, OSError, ValueError):
            try:
                import egress_setup
                return bool(egress_setup.load_egress_state(self.line, home=Path.home()))
            except Exception:
                return False
        if not isinstance(doc, dict) or doc.get('egress') is not True:
            return False
        win_setup = isinstance(doc.get('setup'), dict) and doc['setup'].get('windows') is True
        return not (doc.get('access') is True and win_setup)

    def _ensure_persistent_archive(self) -> Path:
        if self.fleet is not None:
            return self.fleet.archive
        source = Path(sys.argv[0]).resolve()
        target = self.reports.parent / ('PersonalSetup' if self.personal else 'Setup') / self.line / 'setup.pyz'
        if source.is_file() and source.suffix.lower() == '.pyz':
            # The MSI and PowerShell launchers already own a persistent copy.
            # Fleet must create its managed archive transactionally with installed.json.
            if self.mixed_egress:
                return source
            if source != target:
                target.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_name = tempfile.mkstemp(prefix='.setup-', suffix='.pyz.tmp', dir=target.parent)
                tmp = Path(tmp_name)
                try:
                    with os.fdopen(fd, 'wb') as out_fh, source.open('rb') as in_fh:
                        shutil.copyfileobj(in_fh, out_fh)
                        out_fh.flush()
                        os.fsync(out_fh.fileno())
                    os.replace(tmp, target)
                finally:
                    tmp.unlink(missing_ok=True)
            return target
        return target if target.is_file() else source

    def open_downloads(self, *, onboarding=False):
        import windows_downloads
        def _refresh_after_downloads():
            if self.apps and not self.busy and not self.egress_only:
                self.inspect_apps(automatic=onboarding)
        windows_downloads.open_downloads_dialog(self.root, on_close=_refresh_after_downloads)

    def show_egress_only_home(self):
        self.screen(
            '固定出口与专属浏览器',
            f'当前专线（{self.line}）为纯固定出口专线，无需配置 Codex / Claude。'
            '可直接一键配置专属固定出口 VPS、系统代理与隔离浏览器。',
        )
        self.button('打开固定出口与专属浏览器', self.open_egress, True)
        self.button('下载 / 安装已适配客户端', self.open_downloads)
        self.button('打开企业门户', self.portal)
        self.button('一键清理', self.cleanup)
        try:
            import egress_setup
            st = egress_setup.load_egress_state(self.line, home=Path.home())
            if st:
                live = egress_setup.egress_status(self.line, home=Path.home())
                word = '运行中' if live.get('running') else '未启动'
                self.status.config(
                    text=f'当前状态：{word} · 预期出口 IPv4 {st.get("expected_ipv4", "—")} · 隔离端口 127.0.0.1:{st.get("browser_port", "—")}',
                    fg=ui_theme.PALETTE['ok'] if live.get('running') else ui_theme.PALETTE['warn'],
                )
        except Exception:
            pass
        if not self._auto_opened_egress:
            self._auto_opened_egress = True
            self.root.after_idle(self.open_egress)

    def _user_home(self) -> Path:
        return self._user_home_override if self._user_home_override is not None else Path.home()

    def _scan_existing(self, found):
        try:
            import client_scan
            groups = {g for app in found if (g := client_scan.app_id_to_group(app.id))}
            return client_scan.scan_existing_configs(
                self._user_home(), self.home, self.line,
                personal=self.personal, unified=self.unified, detected_groups=groups,
                os_name='nt',
            )
        except Exception:
            return None

    def _center_fleet(self):
        from windows_claude import GPTFleet

        return GPTFleet(self._user_home(), self.home, self.reports.parent / 'Setup',
                        self.line, route=None, models=(), unified=True)

    def _center_ready(self, found):
        """Use verified, assistant-owned files within this installation."""
        from configure import ConfigError, _digest, _read
        from fleet import guard
        import genai
        import profiles
        import windows_desktop as desktop

        try:
            fleet = self._center_fleet()
            guard(fleet.manifest)
            manifest = json.loads(_read(fleet.manifest) or b'{}')
            files = manifest.get('files', {})
            if not isinstance(files, dict) or manifest.get('line') != self.line or manifest.get('device_denied'):
                return {}
            key = fleet.read_key(fleet.name)
            if not key or manifest.get('verified_unified_hash') != _digest(key.encode()):
                return {}
            if self.supplied is not None and self.supplied != key:
                return {}
        except (ConfigError, OSError, TypeError, ValueError, AttributeError):
            return {}

        selected_ids = {app.id for app in found}
        folder = fleet.cleanup_path().parent
        commands, _ = genai._paths(fleet.home, self.line)
        for app_id, group in (('pi-cli', 'pi'), ('opencode-cli', 'opencode'), ('dsh', 'dsh')):
            commands[app_id] = profiles._isolated_entry(folder, group, self.line, unified=True)

        def managed(path):
            try:
                guard(path)
                raw = _read(path)
                return raw if raw and _digest(raw) == files.get(str(path), {}).get('after_hash') else None
            except (ConfigError, OSError, AttributeError):
                return None

        def open_command(path):
            try:
                raw = managed(path)
                if not raw or b'AURELIS: no Chat models available' in raw:
                    raise OSError
                os.startfile(str(path))
            except OSError:
                messagebox.showerror('AURELIS 工具', '入口已变动。请重新检测应用。', parent=self.root)

        # Installation may rename a launcher in the Start menu or use a numbered
        # slot. Only accept the owned path in this group, including on launch.
        command_ids = {path: app_id for app_id, path in commands.items() if app_id in selected_ids}
        ready = {}
        for path in map(Path, files):
            if path.parent != folder or path.suffix != '.cmd' or not command_ids:
                continue
            app_id = command_ids.get(fleet.icon(path))
            if app_id and (raw := managed(path)) and b'AURELIS: no Chat models available' not in raw:
                ready[app_id] = lambda entry=path: open_command(entry)
        if 'codex-cli' in selected_ids:
            try:
                fleet.validate_isolated_codex_profile(files)
            except (ConfigError, SetupError, OSError, TypeError, ValueError, KeyError, AttributeError):
                pass
            else:
                ready['codex-cli'] = lambda: open_codex_project(self.root, fleet)
        if 'claude-gpt' in selected_ids and (raw := managed(fleet.settings)) and fleet._valid(raw):
            ready['claude-gpt'] = lambda: open_claude_project(self.root, fleet)
        markers = {
            'agy-desktop': (desktop.AGY_CLIENT, desktop.agy_marker),
            'codex-desktop': (desktop.CODEX_DESKTOP_CLIENT, desktop.codex_desktop_marker),
            'pi-desktop': (desktop.PI_DESKTOP_CLIENT, desktop.pi_desktop_marker),
            'newmax': (desktop.NEWMAX_CLIENT, desktop.newmax_marker),
            'workbuddy': (desktop.WORKBUDDY_CLIENT, desktop.workbuddy_marker),
            'claude-desktop': (desktop.CLAUDE_DESKTOP_CLIENT, desktop.claude_desktop_marker),
        }
        for app_id, (client, marker) in markers.items():
            if app_id not in selected_ids:
                continue
            if app_id == 'claude-desktop':
                import coexist
                try:
                    coexist.check_claude_policy('nt')
                except SetupError:
                    continue
            try:
                if client == desktop.CODEX_DESKTOP_CLIENT:
                    desktop._validate_codex_desktop(fleet.profiles, files)
                elif client == desktop.PI_DESKTOP_CLIENT:
                    desktop._validate_pi_desktop(fleet.profiles, files)
                else:
                    desktop._read_marker_doc(marker(fleet.profiles), files)
            except (ConfigError, SetupError, OSError, TypeError, ValueError, KeyError, AttributeError):
                continue
            ready[app_id] = lambda cid=client: open_desktop_client(self.root, fleet, cid)
        if 'opencode-desktop' in selected_ids:
            try:
                desktop._opencode_launch_ids(fleet.profiles, files)
            except (ConfigError, SetupError, OSError, TypeError, ValueError, KeyError, AttributeError):
                pass
            else:
                ready['opencode-desktop'] = lambda: open_desktop_client(self.root, fleet, desktop.OPENCODE_CLIENT)
        return ready

    def show_app_center(self, *, checked=None, message='', completed=()):
        from app_center import AppRow, render, show_instructions

        self._center_configuring = False
        found, missing = self._found_apps, self._missing_apps
        foreign = set((self.last_scan or {}).get('foreign_groups', ()))
        ready_apps = self._center_ready(found)
        if completed:
            usable = set(completed).intersection(ready_apps).difference(foreign)
            access = getattr(self.fleet, 'access_context', None)
            for app_id in completed:
                if app_id in usable:
                    self._center_install_failures.pop(app_id, None)
                elif app_id == 'claude-gpt' and access is not None and not access.models_for('messages'):
                    self._center_install_failures[app_id] = '当前授权没有 Claude Code 可用的模型。更换授权后可重试。'
                else:
                    self._center_install_failures.setdefault(app_id, '接入检查未通过。请重新检测后重试。')
            remaining = tuple(self._center_install_failures)
            checked = remaining
            if usable:
                self.supplied = None
                message = ('部分应用还需要处理。可打开已接入的应用，或重试其余项目。' if remaining else
                           '已完成所选应用的接入。')
            else:
                message = '所选应用尚未就绪。查看说明后可以重试。'
        rows = []
        install_targets = {}
        for app in found:
            detail = self._center_install_failures.get(app.id, '')
            if app.id == 'claude-desktop' and app.id in foreign:
                row = AppRow(app.id, app.label, 'blocked', '已保留当前使用的服务。')
            elif app.id in ready_apps:
                row = AppRow(app.id, app.label, 'ready', action=ready_apps[app.id], action_label='打开')
            else:
                row = AppRow(app.id, app.label, 'installed', detail)
            rows.append(row)
        for app in missing:
            unmet = self._center_detection_blockers.get(app.id)
            if unmet:
                rows.append(AppRow(app.id, app.label, 'blocked', unmet))
                continue
            try:
                blocker = self.apps.automatic_install_blocker(app, self._user_home())
            except OSError:
                rows.append(AppRow(app.id, app.label, 'blocked', '暂时无法检查安装条件。请检查磁盘和访问权限后重新检测。'))
                continue
            failed = self._center_install_failures.get(app.id, '')
            detail = failed or blocker
            if not blocker:
                install_targets[app.id] = app
                if app.method == 'npm' and not detail:
                    detail = '需要 Node.js 和 npm，助手会按需安装或更新 Node.js LTS。'
            rows.append(AppRow(
                app.id, app.label, 'manual' if blocker else 'install', detail,
                action=(lambda url=app.url: show_instructions(self.root, url)) if blocker or failed else None,
                action_label='官方安装说明',
            ))

        def start_selection(selection):
            selectable = {row.id for row in rows if row.state in ('installed', 'install')}
            selection = tuple(dict.fromkeys(app_id for app_id in selection if app_id in selectable))
            if selection:
                self.inspect_apps(automatic=True, center_batch=(selection, install_targets))

        def rescan(current):
            self.inspect_apps(automatic=True, center_checked=tuple(current))

        if checked is None and ready_apps:
            checked = ()

        self.screen('应用中心', message or '选你想用的应用。可以随时回来增装。')
        frame = render(self.actions, rows, on_apply=start_selection, on_refresh=rescan, checked=checked,
                       on_more=self.show_app_center_settings)
        frame.grid(row=0, column=0, columnspan=6, sticky='ew')
        ui_theme.center_window(self.root)

    def show_app_center_settings(self):
        self.screen('更多设置', '在这里管理接入方式、更新和清理。')
        if self._found_apps:
            self.button('按工具选择 / 切换模式', lambda: self.configure_plan_screen(
                self._found_apps, self._missing_apps, self.last_scan))
        self.button('下载 / 安装已适配客户端', lambda: self.open_downloads(onboarding=True))
        import claude_local
        self.button('Claude 本地环境', lambda: claude_local.show(self.root))
        import assistant_update
        self.button('检查并更新 · ' + assistant_update.VERSION, lambda: assistant_update.dialog(self.root))
        self.button('一键清理', self.cleanup)
        self.button('返回应用中心', self.show_app_center, True)

    def _center_authorize_install(self):
        from engine import UNIFIED_KEY_ENV, prepare_unified, saved_key

        key = self.supplied if self.supplied is not None else saved_key(UNIFIED_KEY_ENV)
        if not key:
            raise SetupError('AUTH_REQUIRED')
        prepare_unified(key, probe_v1beta=False)

    def _center_auth_failed(self, code, selection, targets):
        self.screen('暂未开始安装', guidance(code, unified=True)[1])
        if code in ('AUTH_REQUIRED', 'AUTH_DENIED'):
            self.supplied = None

            def change_key():
                key = simpledialog.askstring('重新接入', '请粘贴 AURELIS 授权码。', show='●', parent=self.root)
                if key and key.strip():
                    self.supplied = key.strip()
                    self.inspect_apps(automatic=True, center_batch=(selection, targets))

            self.button('重新输入授权码', change_key, True)
        else:
            self.button('重试', lambda: self.inspect_apps(automatic=True, center_batch=(selection, targets)), True)
        self.button('返回应用中心', lambda: self.show_app_center(checked=selection))

    def inspect_apps(self, automatic=False, install=None, *, with_node=False, resume=False,
                     center_batch=None, center_checked=None, center_message='', center_completed=()):
        if self.busy or not self.apps:
            return
        self.busy = True
        showing_onboarding = automatic and self.unified and not (self.cleaning or install or with_node)
        if center_batch is not None:
            self._show_onboarding('authorize', '正在核对授权。')
        elif showing_onboarding:
            self._show_onboarding('detect')
        else:
            self.screen('正在安装 ' + install.label if install else '正在检测客户端',
                        '请留意安装窗口。安装完成后会重新检测。' if install else '不会更改已安装的软件。')

        def work(allow_diagnosis=True):
            try:
                personal_filter = self.personal and not self.unified
                egress_only = self._is_egress_only_line() if (automatic and self.egress_only is None) else bool(self.egress_only)
                if automatic and egress_only:
                    self.events.put(('egress-only', (), (), None))
                    return
                if automatic and self.route and not self.personal and not self.unified and self.supplied:
                    import egress_setup
                    self.mixed_egress = egress_setup.is_mixed_egress_line(self.line, self.route, 'windows')
                result = self.apps.install_node() if with_node else None
                if install and (not with_node or result == 'installed'):
                    result = self.apps.install_app(install.id, personal=personal_filter)
                if center_batch is not None:
                    selection, targets = center_batch
                    to_install = [targets[app_id] for app_id in selection if app_id in targets]
                    result = {}
                    if to_install:
                        try:
                            self._center_authorize_install()
                        except SetupError as exc:
                            self.events.put(('center-auth-failed', (), (), exc.code))
                            return
                        except Exception:
                            self.events.put(('center-auth-failed', (), (), 'INTERNAL'))
                            return
                        result = self.apps.install_selection(
                            to_install, self._user_home(),
                            progress=lambda text: self.events.put(('onboarding-stage', 'install', text)),
                        )
                self.apps.refresh_path()
                found = (scan_clients(self.apps.detected_apps, personal=personal_filter) if showing_onboarding
                         else self.apps.detected_apps(personal=personal_filter))
                if self.unified:
                    discovered = found
                    found = tuple(
                        app for app in found
                        if app.id not in UNIFIED_UNSUPPORTED
                        and (app.id != 'opencode-desktop'
                             or getattr(self.apps, 'opencode_desktop_sidecar', lambda: True)() is not None)
                        and (app.id != 'agy-desktop'
                             or getattr(self.apps, 'antigravity_desktop_executable', lambda: True)() is not None)
                        and (app.id != 'codex-desktop'
                             or getattr(self.apps, 'codex_desktop_executable', lambda: True)() is not None)
                        and (app.id != 'pi-desktop'
                             or (getattr(self.apps, 'pi_desktop_executable', lambda: True)() is not None
                                 and getattr(self.apps, 'command_path', lambda _c: True)('pi') is not None))
                        and (app.id != 'claude-desktop'
                             or getattr(self.apps, 'claude_desktop_executable', lambda: True)() is not None)
                    )
                    self._center_detection_blockers = {
                        app.id: ('请先安装 Pi CLI，然后重新检测。' if app.id == 'pi-desktop'
                                 else '已检测到此应用，当前安装不符合接入要求。')
                        for app in discovered if app not in found
                    }
                else:
                    excluded = LEGACY_ONLY_EXCLUDED
                    if not self.personal and self.route == self.line:
                        excluded = excluded - {'claude-desktop', 'newmax', 'workbuddy'}
                    found = tuple(app for app in found if app.id not in excluded)
                if not self.claude_supported:
                    found = tuple(app for app in found if app.id != 'claude-gpt')
                missing = tuple(app for app in self.apps.APPS
                                if (not personal_filter or app.personal) and app not in found
                                and (app.id not in UNIFIED_UNSUPPORTED if self.unified
                                     else app.id not in excluded)
                                and (self.claude_supported or app.id != 'claude-gpt'))
                if showing_onboarding and found:
                    self.events.put(('onboarding-stage', 'protect', ''))
                scan = self._scan_existing(found) if (found and not self.personal) else None
                self.events.put((result, found, missing, scan))
            except Exception as exc:
                if showing_onboarding:
                    code = exc.code if isinstance(exc, SetupError) else 'INTERNAL'
                    diagnosis, rescan = (self._diagnose_onboarding(code, clients=(), stage='detect')
                                         if allow_diagnosis else ('', False))
                    if rescan and center_batch is None:
                        self.events.put(('onboarding-stage', 'repair', '正在重新检测本机的客户端。'))
                        work(allow_diagnosis=False)
                        return
                    self.events.put(('onboarding-failed', (), (), (code, diagnosis)))
                    return
                self.events.put(('failed', (), (), None))

        def complete():
            try:
                result, found, missing, scan = self._next_event()
            except queue.Empty:
                self.root.after(70, complete)
                return
            self.busy = False
            if result == 'center-auth-failed':
                self._center_auth_failed(scan, *center_batch)
                return
            if result == 'onboarding-failed':
                code, diagnosis = scan
                self.failed(code, diagnosis=diagnosis, retry_detection=True)
                return
            if result == 'egress-only':
                self.egress_only = True
                self.show_egress_only_home()
                return
            if result in ('failed', 'unavailable') or (not (found or missing) and not (automatic and self.mixed_egress)):
                self.skipped = (['Node.js LTS'] if with_node else []) + ([install.label] if install else [])
                self.failed('INSTALL_FAILED')
                if install:
                    url = self.apps.NODE_URL if with_node else install.url
                    self.button('官方安装页', lambda: webbrowser.open(url))
                return
            self.last_scan = scan
            self._found_apps = found
            self._missing_apps = missing
            self.codex_cli_found = any(app.id == 'codex-cli' for app in found)
            self.codex_found = any(
                app.id == 'codex-cli' or (app.id == 'codex-desktop' and not self.personal)
                for app in found
            )
            self.claude_found = self.claude_supported and any(app.id == 'claude-gpt' for app in found)
            auto_configure = automatic or (
                install is not None and any(app.id == install.id for app in found)
                and result == 'installed'
            )
            if auto_configure:
                self.selected_clients = None
                self._preserved_existing = False
                self._skipped_foreign_claude_desktop = False
            if auto_configure and self.mixed_egress and not found:
                self.start(network_only=True)
                return
            if auto_configure and found and not self.personal and scan is None:
                self.screen('暂时无法检查原有设置', '请确认应用配置可以读取，再重新检测。此次没有写入新配置。')
                self.button('重新检测', lambda: self.inspect_apps(automatic=True), True)
                return
            if showing_onboarding:
                if center_batch is None:
                    self.show_app_center(checked=center_checked, message=center_message, completed=center_completed)
                    return
                selection, _ = center_batch
                successful = {app.id for app in found} & set(selection)
                foreign = set((scan or {}).get('foreign_groups', ()))
                successful.difference_update(foreign)
                if 'claude-desktop' in foreign and 'claude-desktop' in selection:
                    result['claude-desktop'] = '已保留当前使用的服务。'
                for app_id in selection:
                    self._center_install_failures.pop(app_id, None)
                    if app_id not in successful:
                        self._center_install_failures[app_id] = result.get(app_id, '还未检测到此应用。')
                if not successful:
                    self.show_app_center(checked=selection, message='所选应用尚未就绪。查看说明后可重试。')
                    return
                self._center_configuring = True
                self._preserved_existing = bool((scan or {}).get('has_existing_configs'))
                self.start(switch=False, isolated=True, selected_clients=successful, automatic=True)
                return
            if auto_configure and found:
                self.network_only = False
                # Zero-Friction UX Protocol (§3.2): silently protect existing user configs in safe
                # isolated mode instead of interrupting non-technical users with a checkbox wall.
                if not self.personal and scan:
                    if self.unified:
                        if scan.get('has_existing_configs'):
                            self._preserved_existing = True
                        if 'claude-desktop' in (scan.get('foreign_groups') or ()):
                            safe_selected = {app.id for app in found if app.id != 'claude-desktop'}
                            if safe_selected:
                                self._skipped_foreign_claude_desktop = True
                                self.start(switch=False, isolated=True, selected_clients=safe_selected,
                                           automatic=True)
                                return
                            # Only Claude Desktop is installed and it already has another custom gateway.
                            if self.mixed_egress:
                                self.start(network_only=True)
                            else:
                                self.install_guidance(found, missing, conflict=True)
                            return
                    elif scan.get('has_foreign_global_configs'):
                        self._preserved_existing = True
                        self.start(switch=False, isolated=True)
                        return
                self.start(isolated=True if (self.mixed_egress or (not self.personal and self.route == self.line)) else None,
                           automatic=auto_configure)
                return
            if result == 'node-required':
                self.screen('需要 Node.js 和 npm',
                            install.label + ' 需要兼容的 Node.js。安装或更新系统中的 Node.js LTS 后，将继续安装所选工具。'
                            '没有 Windows 软件包管理器时会打开官方下载页。')
                if not with_node:
                    self.button('安装或更新 Node.js', lambda: self.inspect_apps(install=install, with_node=True, resume=resume), True)
                else:
                    self.button('打开 Node.js 官网', lambda: webbrowser.open(self.apps.NODE_URL), True)
                self.button('返回选择', lambda: self.inspect_apps(automatic=resume))
                return
            if result == 'opened' and with_node:
                self.screen('请完成官方安装', '完成安装后，回来继续安装 ' + install.label + '。')
                self.button('继续安装', lambda: self.inspect_apps(install=install, resume=resume), True)
                self.button('返回选择', lambda: self.inspect_apps(automatic=resume))
                return
            if automatic and not found:
                if self.unified and missing:
                    self.choose_app(found, missing, onboarding=True)
                else:
                    self.install_guidance(found, missing)
                return
            if result == 'opened':
                self.screen('请完成安装', '已打开官方安装页。安装完成后，点击重新检测即可继续接入。')
                self.button('重新检测', lambda: self.inspect_apps(automatic=True), True)
                self.button('选择其他工具', lambda: self.choose_app(found, missing, onboarding=resume and not found))
                return
            self.choose_app(found, missing, onboarding=resume and not found)
            if install:
                installed = any(app.id == install.id for app in found)
                self.status.config(text=install.label + (' 已安装。' if installed else ' 暂未检测到，请完成安装后重新检测。'))

        threading.Thread(target=work, daemon=True).start()
        self.root.after(70, complete)

    def configure_plan_screen(self, found, missing, scan=None):
        import client_scan
        P = ui_theme.PALETTE
        scan = scan or self._scan_existing(found) or {
            'items': {}, 'foreign_groups': [], 'existing_any_groups': [],
            'has_foreign_global_configs': False, 'has_existing_configs': False, 'cc_switch_found': False,
        }
        has_existing = bool(scan.get('has_existing_configs'))
        has_foreign = bool(scan.get('has_foreign_global_configs'))
        existing_names = '、'.join(
            scan['items'][g]['label']
            for g in (scan.get('existing_any_groups') or scan.get('foreign_groups') or ())
            if g in scan.get('items', {})
        )
        if self.unified:
            heading = '检测到已有客户端配置' if has_existing else '选择要配置的客户端'
            intro = (
                f'检测到本机已配置 {existing_names}。统一接入模式下各 CLI 与桌面端默认走独立隔离目录，不会覆盖你原有的全局账号与设置。'
                if has_existing else
                '可按需勾选要接入的客户端。未勾选的工具将保持原样不动。'
            )
            if 'claude-desktop' in (scan.get('foreign_groups') or ()):
                intro += '\n提示：Claude Desktop 已启用其他网关配置，取消勾选即可保持原样。'
        else:
            heading = '检测到已有客户端配置' if has_foreign else '选择接入方式与客户端'
            intro = (
                f'检测到你本机已配置 {existing_names}。为避免覆盖原有账号或供应商，默认推荐「隔离共存模式」；也可按需勾选只接入部分工具。'
                if has_foreign else
                '请选择接入方式和要配置的工具。未勾选的工具将保持原样不动。'
            )
        if scan.get('cc_switch_found'):
            intro += '\n检测到本机已安装 CC Switch，建议保持隔离共存，避免与 CC Switch 管理的默认配置冲突。'
        self.screen(heading, intro)

        row_idx = 0
        mode_var = tk.StringVar(value='isolated' if (self.unified or has_foreign or self.route == self.line) else 'default')
        if not self.unified:
            mode_outer, mode_box = ui_theme.make_card(
                self.actions, bg=P['surface_2'],
                padx=ui_theme.px(self.root, 12), pady=ui_theme.px(self.root, 10),
            )
            mode_outer.grid(row=row_idx, column=0, columnspan=6, sticky='ew', pady=(0, ui_theme.px(self.root, 10)))
            row_idx += 1
            tk.Label(mode_box, text='接入方式', bg=P['surface_2'], fg=P['ink'],
                     font=ui_theme.font(9, 'bold'), anchor='w').pack(fill='x', pady=(0, 3))
            tk.Radiobutton(
                mode_box, variable=mode_var, value='isolated', bg=P['surface_2'], activebackground=P['surface_2'],
                fg=P['ink'], selectcolor=P['surface'], anchor='w', justify='left', wraplength=self._wrap - 36,
                font=ui_theme.font(9),
                text='隔离共存模式（推荐 · 不改动原有配置，入口集中在开始菜单的 AURELIS 文件夹，与原账号双开）',
            ).pack(fill='x', pady=(2, 0))
            tk.Radiobutton(
                mode_box, variable=mode_var, value='default', bg=P['surface_2'], activebackground=P['surface_2'],
                fg=P['ink'], selectcolor=P['surface'], anchor='w', justify='left', wraplength=self._wrap - 36,
                font=ui_theme.font(9),
                text='接管默认配置模式（原件备份 + 字段级合并，原终端直接生效，支持一键无损还原）',
            ).pack(fill='x', pady=(2, 0))
            found_ids = {app.id for app in found}
            if 'codex-desktop' in found_ids and 'codex-cli' not in found_ids:
                tk.Label(
                    mode_box, bg=P['surface_2'], fg=P['warn'], anchor='w', justify='left',
                    wraplength=self._wrap - 36, font=ui_theme.font(8),
                    text='注：Codex 桌面版在传统专线模式下共用全局配置；隔离共存模式会为 Codex CLI / Pi / OpenCode CLI / DSH 生成独立入口。',
                ).pack(fill='x', pady=(4, 0))

        tool_outer, tool_box = ui_theme.make_card(
            self.actions, bg=P['surface_2'],
            padx=ui_theme.px(self.root, 12), pady=ui_theme.px(self.root, 10),
        )
        tool_outer.grid(row=row_idx, column=0, columnspan=6, sticky='ew', pady=(0, ui_theme.px(self.root, 12)))
        row_idx += 1
        tk.Label(tool_box, text='要接入的客户端（取消勾选将跳过不动）', bg=P['surface_2'], fg=P['ink'],
                 font=ui_theme.font(9, 'bold'), anchor='w').pack(fill='x', pady=(0, 4))

        checks: dict[str, tk.BooleanVar] = {}
        if self.unified:
            for app in found:
                g = client_scan.app_id_to_group(app.id)
                info = scan.get('items', {}).get(g, {}) if g else {}
                summary = info.get('summary') or ''
                var = tk.BooleanVar(value=True)
                checks[app.id] = var
                text = f'{app.label}（{summary}）' if summary else app.label
                tk.Checkbutton(
                    tool_box, text=text, variable=var, bg=P['surface_2'], activebackground=P['surface_2'],
                    fg=P['ink'], selectcolor=P['surface'], anchor='w', justify='left',
                    wraplength=self._wrap - 36, font=ui_theme.font(9),
                ).pack(fill='x', pady=1)
        else:
            groups_order: list[str] = []
            for app in found:
                g = client_scan.app_id_to_group(app.id)
                if g and g not in groups_order:
                    groups_order.append(g)
            for g in groups_order:
                info = scan.get('items', {}).get(g, {})
                label = info.get('label') or client_scan.GROUP_LABELS.get(g, g)
                summary = info.get('summary') or ''
                var = tk.BooleanVar(value=True)
                checks[g] = var
                text = f'{label}（{summary}）' if summary else label
                tk.Checkbutton(
                    tool_box, text=text, variable=var, bg=P['surface_2'], activebackground=P['surface_2'],
                    fg=P['ink'], selectcolor=P['surface'], anchor='w', justify='left',
                    wraplength=self._wrap - 36, font=ui_theme.font(9),
                ).pack(fill='x', pady=1)

        def proceed():
            self.network_only = False
            raw_chosen = {k for k, var in checks.items() if var.get()}
            if not raw_chosen:
                self.status.config(text='请至少勾选一个要配置的客户端，或直接打开「固定出口与专属浏览器」。', fg=P['warn'])
                return
            if self.unified:
                self.start(switch=False, isolated=True, selected_clients=set(raw_chosen))
            else:
                use_isolated = (mode_var.get() == 'isolated')
                self.start(switch=not use_isolated, isolated=use_isolated, selected_clients=raw_chosen)

        self._action_row = row_idx
        primary_text = '按所选客户端开始配置' if self.unified else '按所选方式开始配置'
        self.button(primary_text, proceed, True)
        if not self.personal and not self.demo and self.route:
            self.button('固定出口与专属浏览器', self.open_egress)
        if missing:
            self.button('安装其他工具', lambda: self.choose_app(found, missing))
        self.button('一键清理', self.cleanup)

    def install_guidance(self, found, missing, *, conflict=False):
        if conflict:
            self.screen('已保留原有配置', 'Claude Desktop 正在使用其他服务。可以安装另一款 AI 工具，或在更多设置中手动选择。')
        else:
            self.screen('需要先安装 AI 工具', '这台电脑暂未检测到可接入的 AI 工具。安装完成后会自动配置。')
        if missing:
            preferred = 'codex-cli' if self.unified else ('opencode-cli' if self.personal else 'codex-desktop')
            app = next((a for a in missing if a.id == preferred), missing[0])
            self.button('安装 ' + app.label, lambda: self.inspect_apps(install=app), True)
        self.button('重新检测', lambda: self.inspect_apps(automatic=True), not missing)
        if missing:
            self.button('选择其他工具', lambda: self.choose_app(found, missing))
        if conflict:
            self.button('按工具选择 / 切换模式',
                        lambda: self.configure_plan_screen(found, missing, self.last_scan))
        self.button('一键清理', self.cleanup)

    def choose_app(self, found, missing, *, onboarding=False):
        if found:
            self.network_only = False
        if onboarding:
            self.screen('选择要接入的应用', '未检测到已安装的应用。选择一款，安装后继续接入，无需重新输入授权码。')
        else:
            self.screen('选择要安装的工具' if missing else '已检测到可用工具',
                        ('已安装 ' + '、'.join(app.label for app in found) + '。' if found else '这台电脑还没有可接入的工具。') +
                        ('只安装你选择的工具。清理接入时会保留软件。' if missing else ''))
        if missing:
            from tkinter import ttk
            P = ui_theme.PALETTE
            selection = ttk.Combobox(self.actions, values=[app.label for app in missing],
                                     style='Aurelis.TCombobox', state='readonly', width=36)
            selection.grid(row=0, column=0, columnspan=6, sticky='ew', pady=(0, ui_theme.px(self.root, 8)))
            # Prefer a graphical app for a new team member, or a CLI
            # distributed by WinGet without a separate Node installation.
            preferred = 'codex-cli' if self.unified else ('opencode-cli' if self.personal else 'codex-desktop')
            selection.current(next((i for i, app in enumerate(missing) if app.id == preferred), 0))
            detail = tk.Label(self.actions, bg=P['surface_2'], fg=P['ink_sub'], wraplength=self._wrap - 24,
                              justify='left', anchor='w', font=ui_theme.font(9),
                              padx=ui_theme.px(self.root, 12), pady=ui_theme.px(self.root, 9),
                              highlightthickness=1, highlightbackground=P['line'])
            detail.grid(row=1, column=0, columnspan=6, sticky='ew', pady=(0, ui_theme.px(self.root, 12)))
            self._action_row = 2
            install_button = self.button('安装所选工具', lambda: self.inspect_apps(
                install=missing[selection.current()], resume=onboarding), not found)

            def explain(event=None):
                app = missing[selection.current()]
                detail.config(text=app.instructions)
                if app.method == 'browser':
                    label = '打开官方安装页'
                else:
                    label = '安装并继续接入' if onboarding else '安装所选工具'
                install_button.config(text=label)

            explain()
            selection.bind('<<ComboboxSelected>>', explain)
        if found:
            should_pause = bool(
                not self.personal and self.last_scan
                and (self.last_scan.get('has_existing_configs') if self.unified
                     else self.last_scan.get('has_foreign_global_configs'))
            )
            if should_pause:
                self.button('配置已安装的工具', lambda: self.configure_plan_screen(found, missing, self.last_scan), True)
            else:
                self.button('配置已安装的工具', lambda: self.start(isolated=True if self.mixed_egress else None), True)
                if not self.personal:
                    self.button('按工具选择 / 隔离选项', lambda: self.configure_plan_screen(found, missing, self.last_scan))
        if not self.personal and not self.demo and self.route:
            self.button('固定出口与专属浏览器', self.open_egress)
        self.button('下载 / 安装已适配客户端', lambda: self.open_downloads(onboarding=onboarding))
        self.button('重新检测', lambda: self.inspect_apps(automatic=onboarding))
        if not onboarding:
            self.button('一键清理', self.cleanup)

    def open_ready_browser(self):
        import egress_setup
        result = egress_setup.open_egress_browser(self.line, home=self._user_home())
        if not result.get('ok'):
            self.status.config(text='专属浏览器未能打开，请检查固定出口设置。')

    def open_egress(self):
        import egress_ui
        from engine import UNIFIED_KEY_ENV, saved_key, variable
        archive = self._ensure_persistent_archive()
        egress_ui.open_egress_dialog(
            self.root,
            self.line,
            self.route,
            initial_key=self.supplied,
            saved_key_getter=lambda: saved_key(UNIFIED_KEY_ENV if self.unified else variable(self.line)),
            archive_path=archive,
            home=Path.home(),
            auto_setup_egress_only=bool(self.egress_only),
        )

    def start(self, readonly=False, switch=False, *, claude_only=False, isolated=None, selected_clients=None,
              network_only=None, automatic=False):
        if self.busy:
            return
        self.busy = True
        if network_only is not None:
            self.network_only = network_only
        self.switch = switch
        self.claude_only = claude_only
        if not self.cleaning:
            if isolated is not None:
                if (not self.personal and not self.unified and self.fleet is not None
                        and getattr(self.fleet, 'isolated', None) is not bool(isolated)):
                    self.fleet = None
                self.isolated = bool(isolated)
            if selected_clients is not None:
                self.selected_clients = set(selected_clients)
        showing_onboarding = automatic and self.unified and not self.cleaning
        if showing_onboarding:
            self._show_onboarding('authorize', '正在确认当前授权与可用模型。')
        else:
            self.screen('正在清理' if self.cleaning else '正在配置',
                        '正在恢复接入前的设置。' if self.cleaning else '正在识别已安装的客户端，请保持窗口打开。')

        def failure(code):
            diagnosis = ''
            if showing_onboarding:
                clients = tuple(app.id for app in self._found_apps
                                if self.selected_clients is None or app.id in self.selected_clients)
                diagnosis, _ = self._diagnose_onboarding(code, clients=clients, stage='configure')
            self.events.put((code, False, diagnosis))

        def work():
            try:
                user_home = self._user_home()
                if self.demo:
                    changed = apply(self.home, self.line, self.merge, demo=True, readonly=readonly)
                else:
                    if not self.cleaning and self.route and not self.personal and not self.unified:
                        from engine import saved_key, variable
                        import egress_setup
                        if self.mixed_egress or (self.supplied and egress_setup.is_mixed_egress_line(
                                self.line, self.route, 'windows')):
                            self.mixed_egress = True
                            self.egress_ready = False
                            try:
                                egress_setup.ensure_mixed_egress(
                                    self.line, self.route, self.supplied or saved_key(variable(self.line)),
                                    home=user_home, archive_path=self._ensure_persistent_archive(),
                                )
                            except SetupError as exc:
                                if exc.code in ('AUTH_REQUIRED', 'AUTH_DENIED', 'UNTRUSTED'):
                                    raise
                            except Exception:
                                pass
                            else:
                                self.egress_ready = True
                            self.egress_failed = not self.egress_ready
                            if self.network_only:
                                if self.egress_failed:
                                    raise SetupError('EGRESS_SETUP')
                                self.events.put(('EGRESS_READY', True, ''))
                                return
                    if self.cleaning and (self.egress_only or self.mixed_egress) and self.fleet is None and not self.personal and not self.unified:
                        import egress_setup
                        egress_setup.cleanup_egress(self.line, home=user_home)
                        self.ready, self.skipped = ['固定出口与专属浏览器'], []
                        changed = True
                    else:
                        if self.fleet is None:
                            state = self.reports.parent / ('PersonalSetup' if self.personal else 'Setup')
                            factory, options = Fleet, {'unified': self.unified}
                            if self.unified or self.windows_gpt is not None or (not self.personal and self.route == self.line):
                                from windows_claude import GPTFleet
                                factory = GPTFleet
                                options = {
                                    'route': None if self.unified else self.route,
                                    'models': () if self.unified else (self.windows_gpt or ()),
                                    'unified': self.unified,
                                }
                            if not self.personal and not self.unified and self.isolated is not None:
                                options['isolated'] = self.isolated
                            self.fleet = factory(user_home, self.home, state, self.line, personal=self.personal, **options)
                        run_kwargs = {}
                        if showing_onboarding:
                            run_kwargs['progress'] = lambda stage: self.events.put(('onboarding-stage', stage, ''))
                        if claude_only:
                            run_kwargs['claude_only'] = True
                        if not self.cleaning and self.selected_clients is not None:
                            run_kwargs['selected_clients'] = self.selected_clients
                        self.ready, self.skipped = self.fleet.run(
                            cleanup=self.cleaning, route=self.route, merge=self.merge,
                            codex_found=False if self.cleaning else (
                                self.codex_found if self.codex_found is not None else
                                detect_codex(include_desktop=not self.personal)),
                            supplied=self.supplied, switch=switch,
                            **run_kwargs)
                        changed = bool(self.ready)
                self.events.put((None, changed, ''))
            except SetupError as exc:
                failure(exc.code)
            except Exception:
                failure('INTERNAL')

        threading.Thread(target=work, daemon=True).start()
        self.root.after(60, self.poll)

    def poll(self):
        try:
            code, changed, diagnosis = self._next_event()
        except queue.Empty:
            self.root.after(60, self.poll)
            return
        self.busy = False
        if self.cleaning:
            self.supplied = None
            if code:
                self.failed('CLEANUP')
            else:
                self.screen('已清理', '已恢复本次接入前的设置。已安装的软件和聊天记录会保留。请重新打开相关客户端。'
                            + (saved_notice(self.fleet.saved, self.fleet.left) if self.fleet else ''))
                self.button('关闭', self.close, True)
            return
        if code == 'AUTH_REQUIRED' and self.supplied is None:
            prompt = ('请输入你的授权码（AURELIS Key，个人或企业均适用）。这不是官网密码。' if self.unified else
                      '请输入你的个人授权码（API Key），可在 AURELIS 官网创建。这不是官网密码。' if self.personal else
                      '请输入贵司管理员提供的授权码（企业设备 Key）。这不是官网密码。'
                      f'\n企业专线页面 https://aurelisapi.com/access?line={self.line}')
            key = simpledialog.askstring('接入 · ' + self.source, prompt + '\n仅保存在你的本机，绝不读取本地文件或聊天记录。', show='●', parent=self.root)
            if key is None:
                self.screen('已取消接入', '未写入新的配置。')
                self.button('关闭', self.close)
                if self.apps:
                    self.button('安装其他工具', self.inspect_apps)
                self.button('一键清理', self.cleanup)
                return
            self.supplied = key.strip()
            self.start(switch=self.switch, claude_only=self.claude_only,
                       isolated=self.isolated, selected_clients=self.selected_clients,
                       automatic=self._onboarding is not None)
            return
        if code == 'EGRESS_READY':
            self.screen('专属浏览器已就绪', '固定出口已经配置并验证。可直接打开专属浏览器，也可安装其他 AI 工具。')
            self.button('打开专属浏览器', self.open_ready_browser, True)
            self.button('安装其他工具', self.inspect_apps)
            self.button('一键清理', self.cleanup)
            return
        if code == 'EGRESS_SETUP':
            self.screen('固定出口尚未就绪', '请重试固定出口配置，或打开更多设置检查网络。')
            self.button('重试', self.start, True)
            self.button('固定出口设置', self.open_egress)
            self.button('一键清理', self.cleanup)
            return
        if code == 'SWITCH_REQUIRED':
            if messagebox.askyesno('确认切换', '已有其他默认提供商。切换到 ' + self.line +
                                   ' 会改变默认模型及提供商。保留原提供商配置和备份，继续吗？', default='no'):
                self.start(switch=True, isolated=False, selected_clients=self.selected_clients)
            else:
                self.screen('已取消切换', '未应用新企业配置。你可以改用隔离共存模式，保留原有默认配置并生成独立 AURELIS 入口。')
                self.button('改用隔离共存模式（保留原配置）',
                            lambda: self.start(switch=False, isolated=True, selected_clients=self.selected_clients), True)
                if self.claude_found:
                    self.button('保留 Codex 设置，仅配置 Claude Code', lambda: self.start(claude_only=True))
                self.button('关闭', self.close)
        elif code:
            if code not in ('NETWORK', 'SERVICE_BUSY') and (not self.unified or code in ('AUTH_REQUIRED', 'AUTH_DENIED')):
                self.supplied = None
            self.failed(code, diagnosis=diagnosis)
        elif self.demo:
            self.screen('配置已更新' if changed else '配置已匹配', '演示目录已验证。没有连接真实专线。')
            self.button('完成', self.close, True)
            self.button('再次检测', lambda: self.start(readonly=True))
        else:
            if self._center_configuring:
                self._center_configuring = False
                self.inspect_apps(automatic=True, center_completed=tuple(sorted(self.selected_clients or ())))
                return
            self.supplied = None
            if self.skipped:
                self.failed('PARTIAL')
                return
            title = '配置已更新'
            notice = ''
            clients = list(self.ready)
            can_launch = False
            is_isolated = self.personal or self.unified or (getattr(self.fleet, 'isolated', False) is True)
            if self.unified or self.windows_gpt is not None:
                from windows_claude import (
                    LABEL, PAUSED, PERSONAL_LABEL, PERSONAL_PAUSED, UNIFIED_LABEL, UNIFIED_PAUSED,
                )
                label, paused = (
                    (UNIFIED_LABEL, UNIFIED_PAUSED) if self.unified else
                    (PERSONAL_LABEL, PERSONAL_PAUSED) if self.personal else
                    (LABEL, PAUSED)
                )
                can_launch = label in clients
                if paused in clients:
                    clients.remove(paused)
                    notice = paused + '。请检查当前授权和客户端安装状态。'
                elif (self.personal or self.unified) and self.claude_found and not can_launch:
                    notice = ('当前 AURELIS Key 没有可用于 Claude Code 的 Messages 模型。' if self.unified else
                              '当前个人 API Key 没有可用于 Claude Code 的 GPT Messages 模型。')
            if 'Codex CLI 入口已停用' in clients:
                clients.remove('Codex CLI 入口已停用')
                notice += ('\n' if notice else '') + (
                    '当前 AURELIS Key 没有可用于 Codex CLI 的 Responses 模型。' if self.unified else
                    '当前个人 Key 没有可用于 Codex CLI 的 Responses 模型。'
                )
            if 'Claude Desktop' in clients:
                import coexist
                try:
                    coexist.check_claude_policy('nt')
                except SetupError:
                    clients.remove('Claude Desktop')
                    notice += ('\n' if notice else '') + 'Claude Desktop 由系统指定模型，当前 AURELIS 入口暂不可用。'
            if self.unified:
                if not self.codex_cli_found and 'Codex CLI' in clients:
                    clients.remove('Codex CLI')
                import windows_desktop
                for paused_desktop in (
                    windows_desktop.OPENCODE_PAUSED, windows_desktop.AGY_PAUSED,
                    windows_desktop.CODEX_DESKTOP_PAUSED, windows_desktop.PI_DESKTOP_PAUSED,
                    windows_desktop.CLAUDE_DESKTOP_PAUSED, windows_desktop.NEWMAX_PAUSED,
                    windows_desktop.WORKBUDDY_PAUSED,
                ):
                    if paused_desktop in clients:
                        clients.remove(paused_desktop)
                        notice += ('\n' if notice else '') + paused_desktop + '。请检查当前授权和客户端安装状态。'
                if windows_desktop.CLAUDE_DESKTOP_LABEL in clients:
                    notice += ('\n' if notice else '') + windows_desktop.CLAUDE_DESKTOP_NOTICE
            if clients:
                notice += ('\n' if notice else '') + '已配置 ' + '、'.join(clients) + '。' + self.opening(clients)
            if self._preserved_existing:
                notice += ('\n' if notice else '') + '你原有的工具配置已完整保留，未做任何改动。'
                if self._skipped_foreign_claude_desktop:
                    notice += '（Claude Desktop 已启用其他网关，已自动保留；如需切换可点下方「按工具选择 / 切换模式」。）'
            elif is_isolated and not self.personal and not self.unified:
                notice += ('\n' if notice else '') + '当前为隔离共存模式：原有客户端默认配置未改动，可与 AURELIS 双开使用。'
            if self.unified and self.fleet is not None:
                import coexist
                coexist_text = coexist.describe_coexist_summary(
                    getattr(self.fleet, 'native_coexist_modes', {}) or {},
                    has_subscription=bool(self.last_scan and self.last_scan.get('subscription_groups')),
                    claude_isolated=bool(getattr(self.fleet, 'claude_desktop_isolated', False)),
                )
                if coexist_text:
                    notice += ('\n' if notice else '') + coexist_text
            if (self.unified or self.windows_gpt) and self.fleet.codex_effort_fallback:
                from linux_setup import effort_notice
                notice += '\n' + effort_notice(self.fleet)
            if self.egress_ready:
                notice += '\n固定出口已配置并验证，可以打开专属浏览器。'
            elif self.egress_failed:
                notice += ('\n固定出口尚未验证，AI 工具已单独配置。' if clients else '\n固定出口尚未验证，请重试。')
            if not clients and not self.egress_ready:
                title = '接入尚未完成'
            self.screen(title, notice)
            if clients and self.fleet and self.fleet.names and os.name == 'nt':
                import genai
                self.button('打开 AURELIS 工具文件夹',
                            lambda: genai.open_program_group(self.root, self.fleet.home), True)
            if self.egress_failed:
                self.button('重试固定出口', self.open_egress, not clients)
            if self.egress_ready:
                self.button('打开专属浏览器', self.open_ready_browser)
            if is_isolated and 'Codex CLI' in clients:
                self.button('选择项目并打开 Codex CLI', lambda: open_codex_project(self.root, self.fleet), True)
            if can_launch:
                self.button('选择项目并打开 ' + label,
                            lambda: open_claude_project(self.root, self.fleet), True)
            if self.unified:
                if not self.codex_cli_found and 'Codex CLI' in clients:
                    clients.remove('Codex CLI')
                import windows_desktop
                for desktop_label, desktop_id in (
                    (windows_desktop.OPENCODE_LABEL, windows_desktop.OPENCODE_CLIENT),
                    (windows_desktop.AGY_LABEL, windows_desktop.AGY_CLIENT),
                    (windows_desktop.CODEX_DESKTOP_LABEL, windows_desktop.CODEX_DESKTOP_CLIENT),
                    (windows_desktop.PI_DESKTOP_LABEL, windows_desktop.PI_DESKTOP_CLIENT),
                    (windows_desktop.CLAUDE_DESKTOP_LABEL, windows_desktop.CLAUDE_DESKTOP_CLIENT),
                    (windows_desktop.NEWMAX_LABEL, windows_desktop.NEWMAX_CLIENT),
                    (windows_desktop.WORKBUDDY_LABEL, windows_desktop.WORKBUDDY_CLIENT),
                ):
                    if desktop_label in clients:
                        self.button('打开 ' + desktop_label,
                                    lambda cid=desktop_id: open_desktop_client(self.root, self.fleet, cid), True)
            if not self.unified and not self.personal and 'Claude Desktop' in clients:
                import windows_desktop
                self.button('打开 Claude Desktop', lambda: open_desktop_client(
                    self.root, self.fleet, windows_desktop.CLAUDE_DESKTOP_CLIENT), True)
            if not self.unified and not self.personal and 'NewMax' in clients:
                import windows_desktop
                self.button('打开 NewMax', lambda: open_desktop_client(
                    self.root, self.fleet, windows_desktop.NEWMAX_CLIENT), True)
            if not self.unified and not self.personal and 'WorkBuddy' in clients:
                import windows_desktop
                self.button('打开 WorkBuddy', lambda: open_desktop_client(
                    self.root, self.fleet, windows_desktop.WORKBUDDY_CLIENT), True)
            if not self.unified and not self.personal and 'Codex App' in clients:
                import windows_desktop
                self.button('打开 Codex App', lambda: open_desktop_client(
                    self.root, self.fleet, windows_desktop.CODEX_DESKTOP_CLIENT), True)
            if not self.personal and not self.demo and self.route:
                self.button('固定出口与专属浏览器', self.open_egress)
            self.button('完成', self.close, not any(primary for _, primary in self._buttons))
            if not self.personal and not self.demo and self._found_apps:
                self.button('按工具选择 / 切换模式',
                            lambda: self.configure_plan_screen(self._found_apps, self._missing_apps, self.last_scan))
            if self.apps:
                if self.unified:
                    self.button('打开应用中心', lambda: self.inspect_apps(automatic=True))
                else:
                    self.button('安装其他工具', self.inspect_apps)
            self.button('下载 / 安装已适配客户端', self.open_downloads)
            if self.unified:
                import claude_local
                self.button('Claude 本地环境', lambda: claude_local.show(self.root))
                import assistant_update
                self.button('检查并更新 · ' + assistant_update.VERSION, lambda: assistant_update.dialog(self.root))
            self.button('一键清理', self.cleanup)

    def opening(self, clients):
        """Say how each client is opened. Some keep the user's own icon and have no separate one."""
        from genai import _CLIENTS
        is_isolated = self.personal or self.unified or (getattr(self.fleet, 'isolated', False) is True)
        iconic = [name for name in clients if not name.startswith('Claude Code')
                  and (is_isolated or name in _CLIENTS.values())]
        codex_link = getattr(self.fleet, 'isolated_codex_link', self.fleet.personal_codex_link)
        if is_isolated and 'Codex CLI' in iconic and not self.fleet.names.get(
                codex_link, codex_link).is_file():
            iconic.remove('Codex CLI')
        if self.unified:
            import windows_desktop
            for desktop_label, attr in (
                (windows_desktop.OPENCODE_LABEL, 'opencode_desktop_link'),
                (windows_desktop.AGY_LABEL, 'agy_desktop_link'),
                (windows_desktop.CODEX_DESKTOP_LABEL, 'codex_desktop_link'),
                (windows_desktop.PI_DESKTOP_LABEL, 'pi_desktop_link'),
                (windows_desktop.CLAUDE_DESKTOP_LABEL, 'claude_desktop_link'),
                (windows_desktop.NEWMAX_LABEL, 'newmax_link'),
                (windows_desktop.WORKBUDDY_LABEL, 'workbuddy_link'),
            ):
                if desktop_label in iconic:
                    link = getattr(self.fleet, attr, None)
                    if link is None or not self.fleet.names.get(link, link).is_file():
                        iconic.remove(desktop_label)
        if not self.unified and not self.personal and 'NewMax' in iconic:
            link = getattr(self.fleet, 'newmax_link', None)
            if link is None or not self.fleet.names.get(link, link).is_file():
                iconic.remove('NewMax')
        if not self.unified and not self.personal and 'WorkBuddy' in iconic:
            link = getattr(self.fleet, 'workbuddy_link', None)
            if link is None or not self.fleet.names.get(link, link).is_file():
                iconic.remove('WorkBuddy')
        if self.claude_supported and self.fleet.claude_link.is_file():
            iconic.extend(name for name in clients if name.startswith('Claude Code'))
        desktop_button_labels = {'Codex CLI'}
        if not self.unified and not self.personal:
            desktop_button_labels.update({'NewMax', 'WorkBuddy'})
        if self.unified:
            import windows_desktop
            desktop_button_labels.update({
                windows_desktop.OPENCODE_LABEL, windows_desktop.AGY_LABEL,
                windows_desktop.CODEX_DESKTOP_LABEL, windows_desktop.PI_DESKTOP_LABEL,
                windows_desktop.CLAUDE_DESKTOP_LABEL, windows_desktop.NEWMAX_LABEL,
                windows_desktop.WORKBUDDY_LABEL,
            })
        usual = [name for name in clients if name not in iconic and not name.startswith('Claude Code')
                 and not (is_isolated and name in desktop_button_labels)]
        claude_configured = any(name.startswith('Claude Code') for name in clients)
        return (('\n' + '、'.join(usual) + ' 没有单独的桌面图标，请重新打开后照常使用。' if usual else '')
                + ('\n' + '、'.join(iconic) + ' 可从开始菜单的「AURELIS」文件夹打开。' if iconic else '')
                + '\n发送一条消息并收到回复，即可确认可用。'
                + ('原有 Claude 登录不变。' if claude_configured else '')
                + self.icon_notice())

    def icon_notice(self):
        notice = ''
        if any(path != self.fleet.menu_entry(usual) for usual, path in self.fleet.names.items()):
            notice += '\n已保留同名入口，新入口的名称后会加上编号，例如 (2)。'
        if self.fleet.unlinked:
            notice += '\n未能创建清理入口。需要清理时，重新运行这个安装程序，再点「一键清理」。'
        return notice

    def cleanup(self):
        if not self.busy:
            self.cleaning = True
            self.start()

    def copy(self, value):
        self.root.clipboard_clear()
        self.root.clipboard_append(value)
        self.status.config(text='已复制。请粘贴给可操作本机的 Agent 或管理员。')

    def failed(self, code, *, diagnosis='', retry_detection=False):
        path, body, summary = write_report(
            self.reports, self.line, code, demo=self.demo, skipped=self.skipped,
            personal=self.personal, unified=self.unified,
        )
        detail = guidance(code, self.personal, unified=self.unified)[1]
        if code == 'PARTIAL':
            detail = ('已配置：' + '、'.join(self.ready) + '。' if self.ready else '') + '未配置：' + '、'.join(self.skipped) + '。'
            if self.ready and (notice := self.icon_notice()):
                detail += notice + '\n'
        if diagnosis:
            detail += '\n\n' + diagnosis
        self.screen('清理未完成' if self.cleaning else '接入未完成', detail +
                    (' 已生成修复文档。' if path else ' 请复制修复文档。')
                    + (saved_notice(self.fleet.saved, self.fleet.left, self.fleet.conflicts)
                       if self.fleet else ''))
        auth = code in ('AUTH_REQUIRED', 'AUTH_DENIED', 'ENTERPRISE_QUOTA_EXHAUSTED',
                        'PERSONAL_IDENTITY_REQUIRED') and not self.demo
        if auth:
            portal_label = ('管理 AURELIS Key' if self.unified else
                            '获取个人 Key' if self.personal else '查看企业授权说明')
            if code in ('AUTH_REQUIRED', 'AUTH_DENIED'):
                def reenter():
                    key = simpledialog.askstring('重新接入', '请粘贴此账户的授权码。', show='●', parent=self.root)
                    if key and key.strip():
                        self.supplied = key.strip()
                        self.start(switch=self.switch, claude_only=self.claude_only,
                                   isolated=self.isolated, selected_clients=self.selected_clients)
                self.button('重新输入授权码', reenter, True)
                self.button(portal_label, self.portal)
            else:
                self.button(portal_label, self.portal, True)
        retry_allowed = code not in ('ROLLBACK_FAILED', 'UNTRUSTED')
        self.button('复制给 Agent', lambda: self.copy(body), not auth and not retry_allowed)
        if path:
            self.button('打开文档', lambda: webbrowser.open(path.as_uri()))
        if code == 'INSTALL_FAILED':
            self.skipped = []
        elif not self.demo and not self.cleaning:
            if code == 'PARTIAL' and self.apps:
                self.button('安装其他工具', self.inspect_apps)
            self.button('一键清理', self.cleanup)
        else:
            self.button('复制管理员摘要', lambda: self.copy(summary))
        if retry_allowed and not auth:
            if self.apps and (retry_detection or code in ('INSTALL_FAILED', 'CLIENT_MISSING')):
                self.button('重新检测', lambda: self.inspect_apps(automatic=True), not auth)
            else:
                self.button('重试', self.start, not auth)
        if self._center_configuring:
            self.button('返回应用中心', lambda: self.show_app_center(checked=self.selected_clients))
        self.status.config(text='请使用可用的本机 Agent。无需发送密钥或配置文件。')


def main(line, demo, merge, route=None, *, personal=False, unified=False, windows_gpt=None, initial_key=None):
    if demo:
        with tempfile.TemporaryDirectory(prefix='aurelis-demo-') as tmp:
            home = Path(tmp)
            if sys.argv[1:] == ['--smoke']:
                assert apply(home, line, merge, demo=True)
                assert not apply(home, line, merge, demo=True)
                print('Isolated demo passed:', line)
                return 0
            ui_theme.enable_dpi_awareness()
            root = tk.Tk()
            Window(root, line, True, merge, home, home / 'reports')
            root.mainloop()
    else:
        if os.name != 'nt':
            return 2
        action = sys.argv[1:]
        if action[:1] == ['--egress-tz-helper']:
            import egress_setup
            return egress_setup.handle_egress_tz_helper_cli(action[1:])
        cleanup = sys.argv[1:2] == ['--cleanup']
        if cleanup and len(sys.argv) == 3:
            load_context(sys.argv[2])
        home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
        if not home.is_absolute():
            return 2
        import windows_apps
        ui_theme.enable_dpi_awareness()
        root = tk.Tk()
        reports = Path(os.environ['LOCALAPPDATA']) / 'AURELIS/Reports'
        if len(action) in (1, 2) and action[0] == '--egress-browser':
            root.destroy()
            import egress_ui
            target_line = action[1] if len(action) == 2 else line
            if target_line != line:
                return 2
            return egress_ui.run_egress_browser_shortcut(target_line, home=Path.home())
        if len(action) in (1, 2) and action[0] == '--egress-ensure':
            root.destroy()
            import egress_ui
            target_line = action[1] if len(action) == 2 else line
            if target_line != line:
                return 2
            return egress_ui.run_egress_ensure_shortcut(target_line, home=Path.home())
        desktop_actions = {'--opencode-desktop', '--agy-desktop', '--codex-desktop', '--pi-desktop', '--claude-desktop', '--newmax', '--workbuddy'}
        is_isolated_codex = not personal and not unified and action == ['--codex-isolated']
        is_project_action = (action == ['--claude-gpt']
                             or ((personal or unified) and action == ['--codex-personal'])
                             or is_isolated_codex)
        is_line_codex_desktop = not unified and not personal and action in (['--codex-desktop'], ['--claude-desktop'], ['--newmax'], ['--workbuddy'])
        is_desktop_action = (unified and len(action) == 1 and action[0] in desktop_actions) or is_line_codex_desktop
        if is_project_action or is_desktop_action:
            root.withdraw()
            try:
                state = reports.parent / ('PersonalSetup' if personal else 'Setup')
                if not unified and windows_gpt is None and not is_line_codex_desktop:
                    if action == ['--claude-gpt']:
                        return 2
                    fleet = Fleet(Path.home(), home, state, line, personal=personal,
                                  **({'isolated': True} if is_isolated_codex else {}))
                else:
                    from windows_claude import GPTFleet
                    fleet = GPTFleet(
                        Path.home(), home, state, line,
                        route=None if unified else route,
                        models=() if unified else (windows_gpt or ()),
                        personal=personal, unified=unified,
                        **({'isolated': True} if (is_isolated_codex or is_line_codex_desktop) else {}),
                    )
                if is_desktop_action:
                    import windows_desktop
                    open_desktop_client(root, fleet, windows_desktop._DESKTOP_FLAGS[action[0]])
                else:
                    open_project = open_claude_project if action == ['--claude-gpt'] else open_codex_project
                    open_project(root, fleet)
                return 0
            finally:
                root.destroy()
        expire_reports(reports)
        Window(root, line, False, merge, home, reports, route, cleanup=cleanup,
               personal=personal, unified=unified, apps=windows_apps,
               windows_gpt=windows_gpt, initial_key=initial_key)
        root.mainloop()
    return 0
