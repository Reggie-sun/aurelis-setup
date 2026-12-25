"""One installer. Direction A unified /v1 default with legacy /connect compatibility.

Never infers funding source or route from Key prefixes in unified mode, and never
probes across endpoints after an authentication refusal (401/403).
"""
import inspect
import os
from pathlib import Path
import re
import sys

from engine import (
    ISSUED_DEVICE, LINE, SetupError, UNIFIED_BASE, UNIFIED_GENAI_BASE, UNIFIED_KEY_ENV,
    UNIFIED_LINE, UNIFIED_PROVIDER, UnifiedAccessContext, catalog_route,
    fetch_optional_capabilities, is_device_key, is_valid_key, legacy_context,
    line_features, prepare_unified,
)

__all__ = [
    'UNIFIED_LINE', 'UNIFIED_BASE', 'UNIFIED_GENAI_BASE', 'UNIFIED_KEY_ENV', 'UNIFIED_PROVIDER',
    'UnifiedAccessContext', 'is_valid_key', 'prepare_unified', 'fetch_optional_capabilities',
    'legacy_context', 'public_catalog', 'public_catalogs', 'load_catalogs', 'sources',
    'identify', 'locations', 'show_directory', 'choose', 'resolve', 'run',
    'linux_main', 'windows_main',
]


def public_catalog(catalog, platform):
    """Copy only validated public routing and client metadata into a legacy multi-entry installer."""
    if not isinstance(catalog, dict):
        raise ValueError('A trusted enterprise catalog is required')
    line = catalog.get('id')
    if not isinstance(line, str) or not LINE.fullmatch(line) or line in ('personal', UNIFIED_LINE):
        raise ValueError('Invalid enterprise line')
    route = catalog_route(catalog, line, platform)
    features = line_features(catalog, line, route)
    result = {field: catalog[field] for field in ('id', 'base_url', 'device_base_url', 'access')}
    result['setup'] = {platform: catalog['setup'][platform] for platform in ('windows', 'linux')
                       if type(catalog['setup'].get(platform)) is bool}
    if 'features' in catalog:
        result['features'] = {name: list(value) if isinstance(value, tuple) else value
                              for name, value in features.items()}
    return result


def public_catalogs(value, platform):
    catalogs = [public_catalog(catalog, platform) for catalog in (value if isinstance(value, list) else [value])]
    if not catalogs or len({c['id'] for c in catalogs}) != len(catalogs):
        raise ValueError('Empty or duplicate enterprise catalogs')
    return catalogs


def load_catalogs(directory, lines, platform):
    import json
    if not directory or not lines or not all(LINE.fullmatch(line) for line in lines):
        raise ValueError('Expected enterprise catalog directory and line IDs')
    catalogs = public_catalogs([json.loads((directory / (line + '.json')).read_bytes()) for line in lines], platform)
    if [c['id'] for c in catalogs] != lines:
        raise ValueError('Catalog ID mismatch')
    return catalogs


def sources(catalogs=None, platform='linux'):
    """Return available sources. Empty/None catalogs activates Direction A unified /v1."""
    if not catalogs:
        return {UNIFIED_LINE: (None, {})}
    result = {'personal': (None, {})}
    for info in catalogs:
        line = info['id']
        if not LINE.fullmatch(line) or line in result or line == UNIFIED_LINE:
            raise SetupError('UNTRUSTED')
        route = catalog_route(info, line, platform)
        result[line] = (route, line_features(info, line, route))
    return result


def identify(key, options, selected=None):
    key = key.strip() if isinstance(key, str) else ''
    # Direction A unified mode: never inspect prefixes; basic character safety only.
    if UNIFIED_LINE in options and selected in (None, UNIFIED_LINE):
        if not is_valid_key(key):
            raise SetupError('AUTH_DENIED')
        return UNIFIED_LINE
    # Legacy multi-entry compatibility: selects endpoint locally without cross-entry probing.
    if re.fullmatch(r'sk-[a-zA-Z0-9]{48}', key) or (selected == 'personal' and re.fullmatch(r'[a-zA-Z0-9]{48}', key)):
        line = 'personal'
    elif issued := ISSUED_DEVICE.fullmatch(key):
        line = issued[1]
        if line == 'personal':
            raise SetupError('AUTH_DENIED')
    elif selected and selected not in ('personal', UNIFIED_LINE) and is_device_key(key, selected):
        line = selected  # Legacy device credentials (including ar-line-<64hex>) require an explicit company ID.
    else:
        raise SetupError('AUTH_DENIED')
    if line not in options or (selected and line != selected):
        raise SetupError('AUTH_DENIED')
    return line


def _resolve_pure_egress_line(key, options, selected=None, *, fetch=None):
    """In Direction A unified mode, route ar-line-<cid>-<32hex> keys that belong to
    an isolated /connect/<cid>/v1 customer gateway (pure-egress OR direct multi-tenant
    AI+egress) via public unauthenticated catalog metadata (never sends the key)."""
    if UNIFIED_LINE not in options or selected not in (None, UNIFIED_LINE):
        return None
    issued = ISSUED_DEVICE.fullmatch(key)
    if not issued:
        return None
    line = issued[1]
    if line == 'personal':
        return None
    if fetch is None:
        from engine import get_json
        fetch = get_json
    try:
        doc = fetch(f'/subscription-catalogs/{line}.json')
    except (SetupError, OSError, ValueError):
        return None
    expected_connect = f'https://aurelisapi.com/connect/{line}/v1'
    if (
        not isinstance(doc, dict)
        or doc.get('id') != line
        or doc.get('enabled', True) is not True
        or doc.get('device_base_url') != expected_connect
    ):
        return None
    if doc.get('egress') is True and doc.get('access') is not True:
        options[line] = (line, {})
        return line
    # Direct multi-tenant /connect/<cid>/v1 AI (or AI + egress) line provisioned by
    # customer_manager.py: its device key authenticates exclusively on /connect/<cid>/v1.
    if doc.get('base_url') == expected_connect and doc.get('access') is True:
        try:
            features = line_features(doc, line, line)
        except SetupError:
            features = {}
        options[line] = (line, features)
        return line
    return None


def resolve_dynamic_line(key, options, selected=None, *, fetch=None):
    """Identify static options first; for newly issued ar-line-<cid>-<32hex> keys,
    verify the public catalog on aurelisapi.com (without sending the key) before binding."""
    key = key.strip() if isinstance(key, str) else ''
    direct_line = _resolve_pure_egress_line(key, options, selected, fetch=fetch)
    if direct_line is not None:
        return direct_line
    try:
        return identify(key, options, selected)
    except SetupError:
        pass
    issued = ISSUED_DEVICE.fullmatch(key)
    if not issued:
        raise SetupError('AUTH_DENIED')
    line = issued[1]
    if line == 'personal' or (selected and selected != line):
        raise SetupError('AUTH_DENIED')
    if line in options:
        return line
    if fetch is None:
        from engine import get_json
        fetch = get_json
    doc = fetch(f'/subscription-catalogs/{line}.json')
    if (
        not isinstance(doc, dict)
        or doc.get('id') != line
        or doc.get('enabled', True) is not True
        or doc.get('device_base_url') != f'https://aurelisapi.com/connect/{line}/v1'
        or not (
            doc.get('egress') is True
            or doc.get('access') is True
            or doc.get('base_url') == f'https://aurelisapi.com/connect/{line}/v1'
        )
    ):
        raise SetupError('AUTH_DENIED')
    try:
        features = line_features(doc, line, line) if doc.get('access') is True else {}
    except SetupError:
        features = {}
    options[line] = (line, features)
    return line


def locations(options, windows):
    root = Path(os.environ['LOCALAPPDATA']) / 'AURELIS' if windows else Path.home() / '.local/share'
    return {name: root / (('PersonalSetup' if name == 'personal' else 'Setup') if windows else
                          ('aurelis-harness-personal' if name == 'personal' else 'aurelis-harness'))
            / name for name in options}


def show_directory(parent):
    from queue import SimpleQueue
    from threading import Thread
    import tkinter as tk
    from tkinter.scrolledtext import ScrolledText
    from model_catalog import directory_lines, online_directory
    import ui_theme

    ui_theme.enable_dpi_awareness()
    P = ui_theme.PALETTE

    dialog = tk.Toplevel(parent)
    dialog.title('AURELIS · 平台模型目录')
    ui_theme.apply_window_chrome(dialog)

    header, _ = ui_theme.build_header(dialog, product='平台模型目录', badge='公开目录', badge_tone='accent')
    header.pack(fill='x')

    body = tk.Frame(dialog, bg=P['bg'], padx=ui_theme.px(dialog, 18), pady=ui_theme.px(dialog, 14))
    body.pack(fill='both', expand=True)

    status = tk.Label(
        body,
        text='',
        font=ui_theme.font(9),
        bg=P['bg'],
        fg=P['ink_sub'],
        anchor='w',
        justify='left',
    )
    status.pack(fill='x', pady=(0, ui_theme.px(dialog, 10)))

    card_outer, card = ui_theme.make_card(body, padx=ui_theme.px(dialog, 10), pady=ui_theme.px(dialog, 10))
    card_outer.pack(fill='both', expand=True)

    listing = ScrolledText(
        card,
        width=60,
        height=18,
        font=ui_theme.font(9, mono=True),
        bg=P['surface'],
        fg=P['code_ink'],
        relief='flat',
        bd=0,
        highlightthickness=0,
        padx=8,
        pady=6,
    )
    listing.pack(fill='both', expand=True)
    results = SimpleQueue()

    def display(lines, source):
        status.configure(text=source + ' · 实际可用范围以 Key 授权为准。')
        listing.configure(state='normal')
        listing.delete('1.0', 'end')
        listing.insert('end', '\n'.join(lines))
        listing.configure(state='disabled')

    def fetch():
        lines = None
        try:
            lines = online_directory()
        except SetupError:
            pass
        finally:
            results.put(lines)

    def poll():
        if results.empty():
            dialog.after(80, poll)
            return
        lines = results.get()
        if lines:
            display(lines, '在线目录')
        else:
            display(snapshot, '在线目录暂时不可用，显示安装包快照')
        refresh.configure(state='normal')

    def reload():
        refresh.configure(state='disabled')
        status.configure(text='正在读取公开目录，不发送 Key…')
        Thread(target=fetch, daemon=True).start()
        dialog.after(80, poll)

    snapshot = directory_lines()
    display(snapshot, '安装包快照')

    bar = tk.Frame(body, bg=P['bg'])
    bar.pack(fill='x', pady=(ui_theme.px(dialog, 12), 0))
    refresh = ui_theme.make_ttk_button(bar, '刷新公开目录', reload, variant='primary', compact=False)
    refresh.pack(side='left')
    ui_theme.make_ttk_button(bar, '关闭', dialog.destroy, variant='secondary').pack(side='right')
    ui_theme.center_window(dialog, parent)


def _clock_check_worker(out_q):
    """Module-level worker so no Tk widget or variable is ever captured by a background thread."""
    try:
        import clock_sync
        res = clock_sync.check_clock_skew()
    except Exception:
        res = {'ok': False, 'skewed': False}
    out_q.put(res)


def _clock_sync_worker(out_q):
    """Module-level worker so no Tk widget or variable is ever captured by a background thread."""
    try:
        import clock_sync
        res = clock_sync.sync_system_clock()
    except Exception as exc:
        res = {'ok': False, 'detail': str(exc)}
    out_q.put(res)


def _resolve_for_gui(key, options, selected, replies):
    # Catalog discovery may block. Keep Tk objects and the live options on the UI thread.
    try:
        name = resolve_dynamic_line(key, options, selected)
    except SetupError as exc:
        replies.put((None, exc.code))
    except OSError:
        replies.put((None, 'NETWORK'))
    except Exception:
        replies.put((None, 'INTERNAL'))
    else:
        replies.put((name, options[name]))


def choose(options, saved):
    from queue import SimpleQueue
    from threading import Thread
    import tkinter as tk
    from tkinter import ttk
    import ui_theme

    ui_theme.enable_dpi_awareness()
    P = ui_theme.PALETTE

    unified_only = UNIFIED_LINE in options
    root = tk.Tk()
    root.title('AURELIS 接入')
    root.resizable(False, False)
    ui_theme.apply_window_chrome(root)

    header, _ = ui_theme.build_header(
        root,
        product='一键接入助手',
        badge='这台电脑',
        badge_tone='accent' if unified_only else 'gold',
    )
    header.pack(fill='x')

    body = tk.Frame(root, bg=P['bg'], padx=ui_theme.px(root, 18), pady=ui_theme.px(root, 14))
    body.pack(fill='both', expand=True)

    card_outer, card = ui_theme.make_card(body, padx=ui_theme.px(root, 22), pady=ui_theme.px(root, 18))
    card_outer.pack(fill='both', expand=True)

    wrap = ui_theme.px(root, 490)
    tk.Label(card, text='在这台电脑上使用 AI', font=ui_theme.font(15, 'bold'), bg=P['surface'], fg=P['ink'], anchor='w').pack(fill='x')
    can_manage = unified_only and UNIFIED_LINE in saved
    if can_manage:
        subtitle = '打开已接入的应用，或使用本机保存的授权增装其他应用。'
    elif unified_only:
        subtitle = '粘贴授权码后，选择要安装或接入的应用。以后可以随时增装。'
    else:
        subtitle = '粘贴授权码，助手会自动检查连接并配置已安装的应用。'
    tk.Label(
        card,
        text=subtitle,
        font=ui_theme.font(9),
        bg=P['surface'],
        fg=P['ink_sub'],
        wraplength=wrap,
        justify='left',
        anchor='w',
    ).pack(fill='x', pady=(ui_theme.px(root, 5), ui_theme.px(root, 12)))

    if can_manage:
        ui_theme.make_ttk_button(
            card, '打开应用中心', lambda: finish(UNIFIED_LINE), variant='primary', hero=True,
        ).pack(fill='x', pady=(0, ui_theme.px(root, 12)))
    tk.Label(card, text='更换授权码' if can_manage else '授权码', font=ui_theme.font(9, 'bold'), bg=P['surface'], fg=P['ink_sub'], anchor='w').pack(
        fill='x', pady=(0, ui_theme.px(root, 4)),
    )
    field = ttk.Entry(card, show='●', width=50, style='Aurelis.TEntry', font=ui_theme.font(10, mono=True))
    ui_theme.bind_authorization_select_all(field)
    field.pack(fill='x')
    field.focus_set()

    default_hint = ''
    hint = tk.Label(
        card,
        text=default_hint,
        font=ui_theme.font(9),
        bg=P['surface'],
        fg=P['ink_dim'],
        wraplength=wrap,
        justify='left',
        anchor='w',
    )
    if default_hint:
        hint.pack(fill='x', pady=(ui_theme.px(root, 8), 0))

    team = None
    if not unified_only:
        team = ttk.Combobox(
            card,
            state='readonly',
            style='Aurelis.TCombobox',
            values=['自动识别', '个人额度', *(k for k in options if k not in ('personal', UNIFIED_LINE))],
        )
        team.current(0)
        if len(options) > 2:
            team.pack(fill="x", pady=(ui_theme.px(root, 6), 0))

    # The optional escalation uses platform funding after local checks.
    ai_enabled = tk.BooleanVar(master=root, value=False)
    if unified_only:
        tk.Checkbutton(
            card, variable=ai_enabled, anchor='w', font=ui_theme.font(9),
            text='疑难问题使用平台诊断（费用由 AURELIS 承担）',
            bg=P['surface'], activebackground=P['surface'], fg=P['ink_sub'],
            wraplength=wrap, justify='left',
        ).pack(fill='x', pady=(ui_theme.px(root, 5), 0))

    result = []

    def finish(line, key=None):
        if pending or result:
            return
        root.after_cancel(clock_timer)
        result.append((line, key))
        field.delete(0, 'end')
        root.destroy()

    pending = False

    def connect(event=None):
        nonlocal pending
        if pending:
            return
        key = field.get().strip()
        use_agent = unified_only and ai_enabled.get()
        selected = UNIFIED_LINE if unified_only else (
            'personal' if team.current() == 1 else team.get() if team.current() else None
        )
        replies = SimpleQueue()
        pending = True
        field.configure(state='disabled')
        primary.configure(state='disabled', text='正在检查连接…')
        hint.pack_forget()
        if team is not None:
            team.configure(state='disabled')

        progress = None

        def waiting():
            nonlocal progress
            if pending and not result:
                if not card_outer.winfo_ismapped():
                    return
                card_outer.pack_forget()
                progress = ui_theme.OnboardingProgress(body)
                progress.update_stage('authorize', '正在识别授权来源，确认适用的接入方式。')

        def poll():
            nonlocal pending
            if result or not root.winfo_exists():
                return
            if replies.empty():
                root.after(50, poll)
                return
            name, value = replies.get_nowait()
            root.after_cancel(wait_id)
            pending = False
            if progress is not None:
                progress.destroy()
                card_outer.pack(fill='both', expand=True)
            field.configure(state='normal')
            if name is not None:
                options[name] = value
                if use_agent and name == UNIFIED_LINE:
                    from onboarding import DiagnosticKey
                    finish(name, DiagnosticKey(key))
                else:
                    finish(name, key)
                return
            primary.configure(state='normal', text='一键接入')
            invalid = value == 'AUTH_DENIED'
            message = {
                'AUTH_DENIED': '请粘贴完整的授权码，检查是否有多余的空格或换行。',
                'NETWORK': '暂时无法连接，请检查网络后重试。',
                'SERVICE_BUSY': '服务正忙，请稍后重试。',
                'UNTRUSTED': '无法确认接入信息，请联系管理员。',
            }.get(value, '暂时无法检查接入信息，请稍后重试。')
            if team is not None:
                team.configure(state='readonly')
                if invalid:
                    message = '请检查授权码，或从下方选择对应的账户。'
                    team.pack(after=field, fill='x', pady=(ui_theme.px(root, 6), 0))
            hint.configure(text=message, fg=P['danger'])
            hint.pack(after=field, fill='x', pady=(ui_theme.px(root, 8), 0))
            field.focus_set()
            root.geometry('')

        Thread(target=_resolve_for_gui, args=(key, options.copy(), selected, replies), daemon=True).start()
        root.after(50, poll)
        wait_id = root.after(160, waiting)

    def support():
        nonlocal pending
        if pending:
            return
        from onboarding import troubleshoot, UNAVAILABLE

        pending = True
        card_outer.pack_forget()
        panel = tk.Frame(body, bg=P['bg'])
        panel.pack(fill='both', expand=True)
        progress = ui_theme.OnboardingProgress(panel)
        progress.update_stage('detect')
        updates = SimpleQueue()
        support_timer = None

        def work():
            try:
                platform = 'windows' if os.name == 'nt' else ('macos' if sys.platform == 'darwin' else 'linux')
                message = troubleshoot(platform, lambda stage, detail: updates.put((stage, detail)))
            except Exception:
                message = UNAVAILABLE
            updates.put((None, message))

        def back():
            nonlocal pending
            panel.destroy()
            pending = False
            card_outer.pack(fill='both', expand=True)
            field.focus_set()
            root.geometry('')

        def poll_support():
            nonlocal support_timer
            support_timer = None
            while not updates.empty():
                stage, message = updates.get_nowait()
                if stage is not None:
                    progress.update_stage(stage, message)
                    continue
                progress.destroy()
                tk.Label(panel, text='售后诊断结果', font=ui_theme.font(15, 'bold'),
                         bg=P['bg'], fg=P['ink'], anchor='w').pack(fill='x')
                tk.Label(panel, text=message, font=ui_theme.font(10), bg=P['bg'],
                         fg=P['ink_sub'], wraplength=wrap, justify='left',
                         anchor='w').pack(fill='x', pady=(ui_theme.px(root, 10), ui_theme.px(root, 14)))
                ui_theme.make_ttk_button(panel, '返回接入首页', back, variant='primary').pack(fill='x')
                root.geometry('')
                return
            support_timer = root.after(50, poll_support)

        def stop_poll(event):
            if event.widget is panel and support_timer is not None:
                root.after_cancel(support_timer)

        panel.bind('<Destroy>', stop_poll, add='+')
        Thread(target=work, daemon=True).start()
        support_timer = root.after(50, poll_support)

    def on_enter(event):
        if can_manage and not field.get().strip():
            finish(UNIFIED_LINE)
        else:
            connect(event)

    root.bind('<Return>', on_enter)
    primary = ui_theme.make_ttk_button(card, '一键接入', connect,
                                       variant='secondary' if can_manage else 'primary', hero=not can_manage)
    primary.pack(fill='x', pady=(ui_theme.px(root, 13), 0))

    if unified_only:
        ui_theme.make_ttk_button(card, '免 Key 售后诊断', support, variant='secondary').pack(
            fill='x', pady=(ui_theme.px(root, 8), 0))
        tk.Label(card, text='先检查本机。疑难问题只发送环境摘要和设备识别码，费用由 AURELIS 承担。',
                 font=ui_theme.font(8), bg=P['surface'], fg=P['ink_dim'], anchor='w',
                 wraplength=wrap, justify='left').pack(fill='x', pady=(ui_theme.px(root, 4), 0))

    tk.Label(
        card,
        text='授权码仅保存在本机，请勿转发。',
        font=ui_theme.font(8),
        bg=P['surface'],
        fg=P['ink_dim'],
        anchor='w',
    ).pack(fill='x', pady=(ui_theme.px(root, 8), 0))

    if unified_only:
        import claude_local
        ui_theme.make_ttk_button(
            card, 'Claude 本地环境', lambda: claude_local.show(root), variant='secondary',
        ).pack(fill='x', pady=(ui_theme.px(root, 10), 0))

        import assistant_update
        assistant_update.button(card, root)

    other_saved = [name for name in saved if not can_manage or name != UNIFIED_LINE]
    show_mac_folder = False
    if sys.platform == 'darwin' and saved:
        import macos_support
        show_mac_folder = macos_support.managed_apps_dir(Path.home()).is_dir()
    if other_saved or (saved and os.name == 'nt') or show_mac_folder:
        tk.Frame(card, bg=P['bg_2'], height=1).pack(fill='x', pady=(ui_theme.px(root, 10), ui_theme.px(root, 8)))
        if os.name == 'nt':
            import genai
            ui_theme.make_ttk_button(
                card, '打开 AURELIS 工具文件夹',
                lambda: genai.open_program_group(root, Path.home()), variant='secondary', compact=True,
            ).pack(fill='x', pady=(0, ui_theme.px(root, 5)))
        elif show_mac_folder:
            import macos_support
            ui_theme.make_ttk_button(
                card, '打开 AURELIS 应用文件夹',
                lambda: macos_support.open_path(macos_support.managed_apps_dir(Path.home())),
                variant='secondary', compact=True,
            ).pack(fill='x', pady=(0, ui_theme.px(root, 5)))
        for name in other_saved:
            title = '统一接入' if name == UNIFIED_LINE else '个人额度' if name == 'personal' else name
            ui_theme.make_ttk_button(
                card,
                '管理已接入的应用 · ' + title,
                lambda n=name: finish(n),
                variant='subtle',
                compact=True,
            ).pack(fill='x', pady=(0, ui_theme.px(root, 5)))

    # Progressive disclosure: collapse secondary tools until explicitly expanded.
    more_wrap = tk.Frame(card, bg=P['surface'])
    more_wrap.pack(fill='x', pady=(ui_theme.px(root, 8), 0))
    more_open = {'value': False}

    util_row = tk.Frame(more_wrap, bg=P['surface'])
    util_row.columnconfigure(0, weight=1, uniform='u')
    if os.name == 'nt':
        util_row.columnconfigure(1, weight=1, uniform='u')
        def open_downloads():
            import windows_downloads
            windows_downloads.open_downloads_dialog(root)
        ui_theme.make_ttk_button(
            util_row, '下载 / 安装已适配客户端', open_downloads, variant='secondary', compact=True,
        ).grid(row=0, column=0, sticky='ew', padx=(0, ui_theme.px(root, 4)))
        ui_theme.make_ttk_button(
            util_row, '查看平台模型目录', lambda: show_directory(root), variant='subtle', compact=True,
        ).grid(row=0, column=1, sticky='ew', padx=(ui_theme.px(root, 4), 0))
    else:
        ui_theme.make_ttk_button(
            util_row, '查看平台模型目录', lambda: show_directory(root), variant='subtle', compact=True,
        ).grid(row=0, column=0, sticky='ew')

    toggle_label = '更多选项 ▾'
    toggle_open_label = '收起更多选项 ▴'

    def toggle_more():
        more_open['value'] = not more_open['value']
        if more_open['value']:
            more_btn.configure(text=toggle_open_label)
            util_row.pack(fill='x', pady=(ui_theme.px(root, 8), 0))
        else:
            more_btn.configure(text=toggle_label)
            util_row.pack_forget()
        root.geometry('')

    more_btn = tk.Button(
        more_wrap,
        text=toggle_label,
        command=toggle_more,
        relief='flat',
        bd=0,
        highlightthickness=0,
        bg=P['surface'],
        activebackground=P['surface'],
        fg=P['ink_dim'],
        activeforeground=P['accent'],
        font=ui_theme.font(8),
        anchor='w',
        cursor='hand2',
        padx=0,
        pady=2,
    )
    more_btn.pack(anchor='w')

    # Silent background clock-drift check: completely hidden when clock skew <= 60s.
    clock_bar = tk.Frame(card, bg=P['warn_bg'], highlightthickness=1, highlightbackground=P['warn_line'])
    clock_msg = tk.StringVar(value='')
    clock_lbl = tk.Label(
        clock_bar,
        textvariable=clock_msg,
        font=ui_theme.font(8),
        bg=P['warn_bg'],
        fg=P['warn'],
        justify='left',
        anchor='w',
        wraplength=ui_theme.px(root, 340),
        padx=ui_theme.px(root, 8),
        pady=ui_theme.px(root, 6),
    )
    clock_lbl.pack(side='left', fill='x', expand=True)

    def _run_clock_sync():
        clock_btn.configure(state='disabled', text='正在校准…')
        clock_msg.set('正在校准系统时间，请在弹窗中确认授权…')
        sync_q = SimpleQueue()

        def poll_sync():
            try:
                if not root.winfo_exists():
                    return
            except tk.TclError:
                return
            if sync_q.empty():
                root.after(120, poll_sync)
                return
            res = sync_q.get_nowait()
            if res.get('ok'):
                clock_bar.pack_forget()
                hint.configure(text='系统时间已自动校准，可继续粘贴授权码。', fg=P['ok'])
                if not hint.winfo_ismapped():
                    hint.pack(after=field, fill='x', pady=(ui_theme.px(root, 8), 0))
            else:
                clock_msg.set(res.get('detail') or '自动校准未生效，请在系统设置中开启自动对时。')
                clock_btn.configure(state='normal', text='重试校准')
            root.geometry('')

        Thread(target=_clock_sync_worker, args=(sync_q,), daemon=True).start()
        root.after(120, poll_sync)

    clock_btn = ui_theme.make_ttk_button(clock_bar, '一键校准系统时间', _run_clock_sync, variant='secondary', compact=True)
    clock_btn.pack(side='right', padx=(0, ui_theme.px(root, 6)), pady=ui_theme.px(root, 4))

    clock_check_q = SimpleQueue()

    def _poll_clock_check():
        nonlocal clock_timer
        try:
            if not root.winfo_exists():
                return
        except tk.TclError:
            return
        if clock_check_q.empty():
            clock_timer = root.after(150, _poll_clock_check)
            return
        res = clock_check_q.get_nowait()
        if res.get('skewed'):
            clock_msg.set(res.get('detail') or '检测到本机时间偏差较大，可能导致登录或验证失败。')
            if not clock_bar.winfo_ismapped():
                clock_bar.pack(before=more_wrap, fill='x', pady=(ui_theme.px(root, 8), 0))
                root.geometry('')

    Thread(target=_clock_check_worker, args=(clock_check_q,), daemon=True).start()
    clock_timer = root.after(150, _poll_clock_check)

    def _present():
        ui_theme.center_window(root)
        ui_theme.bring_to_front(root)

    root.after_idle(_present)
    root.mainloop()
    return result[0] if result else None


def resolve(options, windows):
    os_name = 'nt' if windows else 'posix'
    setup_root = (Path(os.environ['LOCALAPPDATA']) / 'AURELIS/Setup' if windows
                  else Path.home() / '.local/share/aurelis-harness')
    paths = locations(options, windows)
    archive = Path(sys.argv[0]).resolve()
    bound = next((name for name, folder in paths.items() if archive == folder.resolve() / 'setup.pyz'), None)
    # Guard against older MSI/PS1 installs that placed the universal launcher at Setup\unified\setup.pyz:
    # a bare GUI launch without installed.json must still open choose() so multi-tenant /connect keys route cleanly.
    if bound == UNIFIED_LINE and len(sys.argv) == 1 and not (paths[UNIFIED_LINE] / 'installed.json').is_file():
        bound = None
    if not bound and archive.name == 'setup.pyz':
        cand_dir = archive.parent
        if (cand_dir.parent.resolve() == setup_root.resolve()
                and LINE.fullmatch(cand_dir.name) and cand_dir.name != 'personal'
                and (cand_dir / 'installed.json').is_file()):
            bound = cand_dir.name
            options.setdefault(bound, (bound, {}))
            paths[bound] = cand_dir
    if bound and sys.argv[1:2] != ['--cli']:
        return bound, None
    if UNIFIED_LINE in options and setup_root.is_dir():
        try:
            for cand_dir in sorted(setup_root.iterdir()):
                cid = cand_dir.name
                if (cand_dir.is_dir() and LINE.fullmatch(cid)
                        and cid not in ('personal', UNIFIED_LINE)
                        and (cand_dir / 'installed.json').is_file()):
                    options.setdefault(cid, (cid, {}))
                    paths.setdefault(cid, cand_dir)
        except OSError:
            pass
    saved = [name for name, folder in paths.items() if (folder / 'installed.json').is_file()]
    if len(sys.argv) == 1:
        try:
            import egress_setup
            for cid in egress_setup.list_configured_egress_lines(os_name=os_name):
                options.setdefault(cid, (cid, {}))
                if cid not in saved:
                    saved.append(cid)
        except Exception:
            pass
        return choose(options, saved)
    if len(sys.argv) == 3 and sys.argv[1] in ('--egress-browser', '--egress-ensure'):
        target_line = sys.argv[2]
        if not LINE.fullmatch(target_line) or target_line == 'personal' or (bound and target_line != bound):
            raise SetupError('UNTRUSTED')
        if target_line not in options:
            import egress_setup
            if not egress_setup.load_egress_state(target_line, os_name=os_name):
                raise SetupError('UNTRUSTED')
            options[target_line] = (target_line, {})
        return target_line, None
    if sys.argv[1] != '--cli':
        raise SetupError('UNTRUSTED')
    args = sys.argv[2:]
    if windows:
        cmd_args = args[2:] if args[:1] == ['--source'] else args
        if cmd_args[:1] != ['egress']:
            raise SetupError('UNTRUSTED')
    selected = bound
    if args[:1] == ['--source']:
        if len(args) < 2 or not LINE.fullmatch(args[1]) or (bound and args[1] != bound):
            raise SetupError('UNTRUSTED')
        if args[1] not in options:
            import egress_setup
            has_installed = (UNIFIED_LINE in options
                             and (setup_root / args[1] / 'installed.json').is_file())
            has_egress_state = bool(egress_setup.load_egress_state(args[1], os_name=os_name))
            allow_dynamic_egress_setup = (
                args[1] != 'personal'
                and UNIFIED_LINE in options
                and args[2:4] == ['egress', 'setup']
            )
            if args[1] == 'personal' or (not has_installed and not has_egress_state and not allow_dynamic_egress_setup):
                raise SetupError('UNTRUSTED')
            if allow_dynamic_egress_setup and not has_installed and not has_egress_state:
                from engine import get_json
                doc = get_json(f'/subscription-catalogs/{args[1]}.json')
                expected_connect = f'https://aurelisapi.com/connect/{args[1]}/v1'
                if (not isinstance(doc, dict) or doc.get('id') != args[1]
                        or doc.get('enabled', True) is not True
                        or doc.get('device_base_url') != expected_connect):
                    raise SetupError('UNTRUSTED')
            options[args[1]] = (args[1], {})
            if has_installed:
                paths.setdefault(args[1], setup_root / args[1])
        selected, args = args[1], args[2:]
        sys.argv[2:] = args
    if '--source' in args or (args[:1] == ['configure'] and len(args) != 1):
        raise SetupError('UNTRUSTED')
    if args == ['configure']:
        import getpass
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            key = getpass.getpass('AURELIS Key（输入不会显示） ').strip()
        return resolve_dynamic_line(key, options, selected), key
    if args[:2] == ['egress', 'setup'] and not selected and not any(a in ('-h', '--help') for a in args[2:]):
        import getpass
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            key = getpass.getpass('AURELIS Key（输入不会显示） ').strip()
        egress_opts = {k: v for k, v in options.items() if k != UNIFIED_LINE}
        resolved = resolve_dynamic_line(key, egress_opts, selected)
        if resolved not in options and resolved in egress_opts:
            options[resolved] = egress_opts[resolved]
        return resolved, key
    if not selected and args[:1] == ['egress']:
        if len(args) == 1 or any(a in ('-h', '--help') for a in args[1:]):
            teams = [name for name in options if name not in ('personal', UNIFIED_LINE)]
            return (teams[0] if teams else (UNIFIED_LINE if UNIFIED_LINE in options else 'personal')), None
        import egress_setup
        egress_saved = list(dict.fromkeys([
            *(name for name in options if name not in ('personal', UNIFIED_LINE) and egress_setup.load_egress_state(name, os_name=os_name)),
            *egress_setup.list_configured_egress_lines(os_name=os_name),
        ]))
        if len(egress_saved) == 1:
            selected = egress_saved[0]
            options.setdefault(selected, (selected, {}))
        elif len(saved) == 1 and saved[0] != 'personal':
            selected = saved[0]
        else:
            prog = 'AURELIS-Setup --cli' if windows else 'aurelis-setup'
            print(f'请用 {prog} --source <企业编号> 指定固定出口来源。', file=sys.stderr)
            return None
    if not selected and (args[:1] in (['launch'], ['restore'], ['cleanup']) or (args[:1] == ['models'] and saved)):
        if len(saved) != 1 or any(folder.exists() and name not in saved for name, folder in paths.items()):
            prog = 'AURELIS-Setup --cli' if windows else 'aurelis-setup'
            print(f'请用 {prog} --source <personal 或企业编号> 指定已有配置。', file=sys.stderr)
            return None
        selected = saved[0]
    default_line = UNIFIED_LINE if UNIFIED_LINE in options else 'personal'
    return selected or default_line, None


def _update_on_launch(args):
    if not args or args == ['--menu']:
        return True
    if args[0] == '--cli':
        command = args[3:] if args[1:2] == ['--source'] else args[1:]
        return (bool(command) and command[0] in {'configure', 'install', 'launch', 'models'}
                and not any(arg in ('-h', '--help') for arg in command))
    if args[0] == '--launch':
        return len(args) in (2, 3)
    return len(args) == 1 and (args[0].endswith('-desktop') or args[0] in {
        '--newmax', '--workbuddy', '--codex-personal', '--codex-isolated', '--claude-gpt',
    })


def run(merge, catalogs=None, windows=False):
    # The 2.0.22 bootstrap removes its own module. Load the selected copy
    # even for offline commands so the running archive remains pinned.
    import assistant_update
    if sys.argv[1:2] == ['--uninstall-cleanup']:
        try:
            assistant_update.uninstall_cleanup()
        except Exception:
            pass
        try:
            import egress_setup
            egress_setup.uninstall_cleanup_all(
                archive_path=Path(sys.argv[0]),
                os_name='nt' if windows else 'posix',
            )
        except Exception:
            pass
        return 0
    args = sys.argv[1:]
    if args == ['--cli', 'update-worker']:
        assistant_update._background_check()
        return 0
    if args[:1] == ['--egress-tz-helper']:
        import egress_setup
        return egress_setup.handle_egress_tz_helper_cli(args[1:])
    if _update_on_launch(args):
        assistant_update.start_background_check(detached=bool(args) and args != ['--menu'])
    try:
        options = sources(catalogs, 'windows' if windows else 'linux')
        result = resolve(options, windows)
    except (SetupError, EOFError, KeyboardInterrupt, Warning):
        print('未能确认接入来源，请检查 AURELIS Key 或企业编号。', file=sys.stderr)
        return 2
    if not result:
        return 2 if len(sys.argv) > 1 else 0
    line, key = result
    route, features = options[line]
    if windows:
        if sys.argv[1:2] == ['--cli']:
            import egress_ui
            from engine import saved_key, variable
            return egress_ui.run_egress_cli(
                line,
                route,
                sys.argv[2:],
                initial_key=key,
                saved_key_getter=lambda: saved_key(UNIFIED_KEY_ENV if line == UNIFIED_LINE else variable(line)),
                prog='AURELIS-Setup',
            )
        from launcher import main
        if line == UNIFIED_LINE:
            if 'unified' in inspect.signature(main).parameters:
                return main(line, False, merge, None, unified=True, initial_key=key)
            return main('personal', False, merge, None, personal=True, windows_gpt=(), initial_key=key)
        return main(line, False, merge, route, personal=line == 'personal',
                    windows_gpt=features.get('claude-gpt', ()), initial_key=key)
    from linux_setup import main
    if line == UNIFIED_LINE:
        return main(line, None, merge, unified=True, initial_key=key, prog='aurelis-setup')
    features = {name: list(value) if isinstance(value, tuple) else value for name, value in features.items()}
    return main(line, route, merge, personal=line == 'personal', features=features,
                initial_key=key, prog='aurelis-setup')


def linux_main(merge, catalogs=None):
    return run(merge, catalogs, False)


def windows_main(merge, catalogs=None):
    if sys.argv[1:] == ['--cli', 'update-worker'] and (local := os.environ.get('LOCALAPPDATA')):
        from windows_dsh import migrate_bound
        migrate_bound(Path(sys.argv[0]), Path.home(), Path(local))
    return run(merge, catalogs, True)
