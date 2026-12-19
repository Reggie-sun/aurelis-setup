"""Credential-free Windows downloader, shared by the EXE and the handoff ZIP."""
import queue
import threading

import windows_apps as apps


# Keep the install method and package IDs in windows_apps.
NOTES = {
    'codex-cli': 'Responses 协议。使用独立隔离配置，保留原有登录。',
    'claude-gpt': '需要 Messages 协议授权。保留原 Claude 登录。',
    'pi-cli': 'Chat / Responses 协议。需要兼容的 Node.js 和 npm。',
    'pi-desktop': 'Chat / Responses 协议。使用独立隔离用户目录并联动 Pi CLI。',
    'opencode-cli': 'Chat 协议。已有配置冲突时请先备份。',
    'dsh': 'Chat 协议。需要兼容版本的 Node.js 和 npm。交互与 headless 需分别验证。',
    'gemini': '需要 GenAI 协议及模型授权。原生账号另行登录。',
    'agy': '需要 GenAI 协议及模型授权。原生账号另行登录。',
    'agy-desktop': '需要 GenAI 协议及模型授权。使用独立隔离目录启动，保留原生账号登录。',
    'codex-desktop': 'Responses 协议。使用独立隔离用户目录，保留原有登录。',
    'opencode-desktop': 'Chat / Responses 协议（支持 v2 桌面端与内置 CLI）。',
    'claude-desktop': 'Messages 协议。通过官方 3p 网关配置库与无冲突兼容别名接入，可自动还原原配置。',
}
EXTRA = (
    ('NewMax', 'https://www.newmax.cc/download', '手动添加 OpenAI Responses，使用本人的 Key 和统一入口。'),
)
EXTRA_IDS = {
    'NewMax': 'newmax',
}


def entries():
    for app in apps.APPS:
        yield app.id, app.label, app.method, app.url, NOTES[app.id]
    for label, url, note in EXTRA:
        yield None, label, 'browser', url, note


def row_status(row, *, home=None, start_apps=None):
    """Return a credential-free local install/Node compatibility status for one row."""
    key, label, method, _, _ = row
    if key:
        if apps.is_installed(key, home, start_apps=start_apps):
            return 'installed', '已安装'
        if method == 'npm':
            app = apps._BY_ID.get(key)
            if app is not None:
                state, version = apps.node_status(app.package, home)
                if state == 'missing':
                    return 'node-missing', '需安装 Node.js'
                if state == 'incompatible':
                    return 'node-incompatible', (
                        f'需升级 Node.js ({version})' if version else '需兼容版本 Node.js'
                    )
        return 'missing', '未安装'
    extra_id = EXTRA_IDS.get(label)
    if extra_id and apps.desktop_client_installed(extra_id, home, start_apps=start_apps):
        return 'installed', '已安装'
    return 'missing', '未安装'


def download(row):
    key, _, _, url, _ = row
    return apps.install_app(key) if key else apps._open(url)


def download_auto(row):
    """Silent-first automated install with browser fallback for full-auto batch runs."""
    key, _, _, url, _ = row
    return apps.install_app(key, silent=True, fallback_to_browser=True) if key else apps._open(url)


def missing_indices(statuses):
    """Return row indices whose detected status is not 'installed'."""
    return [i for i, code in enumerate(statuses) if code != 'installed']


def _build_window(root, *, standalone=True, on_close=None):
    import tkinter as tk
    from tkinter import ttk
    import ui_theme

    ui_theme.enable_dpi_awareness()
    P = ui_theme.PALETTE

    root.title('AURELIS · Windows 客户端下载')
    root.resizable(False, False)
    ui_theme.apply_window_chrome(root)

    # Keep outer ttk.Frame as root.winfo_children()[0], table as first ttk.Frame child,
    # and actions as last ttk.Frame child for full GUI test compatibility.
    frame = ttk.Frame(root, style='Aurelis.TFrame')
    frame.pack(fill='both', expand=True)

    header, _ = ui_theme.build_header(
        frame,
        product='Windows 客户端下载',
        badge='免 Key 检测与安装',
        badge_tone='gold',
    )
    header.pack(fill='x')

    pad_x = ui_theme.px(root, 18)
    intro = tk.Frame(frame, bg=P['bg'], padx=pad_x, pady=ui_theme.px(root, 9))
    intro.pack(fill='x')
    tk.Label(intro, text='选择需要的客户端', font=ui_theme.font(13, 'bold'), bg=P['bg'], fg=P['ink']).pack(anchor='w')
    tk.Label(
        intro,
        text='免 Key 检测并自动静默安装（支持 WinGet / 微软商店 / npm 及自动补装 Node.js LTS）；若环境受限将自动打开官方下载页。',
        font=ui_theme.font(9),
        bg=P['bg'],
        fg=P['ink_sub'],
    ).pack(anchor='w', pady=(2, 0))

    table = ttk.Frame(frame, style='Aurelis.Table.TFrame', padding=(ui_theme.px(root, 14), ui_theme.px(root, 8)))
    table.pack(fill='x', padx=pad_x)
    table.columnconfigure(0, weight=2)
    table.columnconfigure(1, weight=1)
    table.columnconfigure(2, weight=2)

    # Use tk.Label (not ttk.Label) for table column headers so ttk.Label col 2 matches rows 1:1.
    tk.Label(table, text='客户端', font=ui_theme.font(8, 'bold'), bg=P['surface'], fg=P['ink_dim'], anchor='w').grid(
        row=0, column=0, sticky='w', pady=(0, 6),
    )
    tk.Label(table, text='安装方式', font=ui_theme.font(8, 'bold'), bg=P['surface'], fg=P['ink_dim'], anchor='w').grid(
        row=0, column=1, sticky='w', padx=16, pady=(0, 6),
    )
    tk.Label(table, text='本机状态', font=ui_theme.font(8, 'bold'), bg=P['surface'], fg=P['ink_dim'], anchor='w').grid(
        row=0, column=2, sticky='w', pady=(0, 6),
    )

    rows = list(entries())
    checks, choices, labels = [], [], []
    row_codes = ['unknown'] * len(rows)
    detail = tk.StringVar(value='正在检测本机已安装的客户端…')
    for i, row in enumerate(rows):
        _, label, method, _, note = row
        choice = tk.BooleanVar(value=False)
        check = ttk.Checkbutton(
            table,
            text=label,
            variable=choice,
            style='Aurelis.Row.TCheckbutton',
            command=lambda text=note: detail.set(text),
        )
        check.grid(row=i + 1, column=0, sticky='w', pady=1)
        ttk.Label(
            table,
            text={'winget': 'WinGet', 'msstore': '微软商店', 'npm': 'npm', 'browser': '官网'}[method],
            style='Aurelis.Dim.TLabel',
        ).grid(row=i + 1, column=1, sticky='w', padx=16, pady=1)
        status = ttk.Label(table, text='正在检测…', width=24, style='Aurelis.Sub.TLabel')
        status.grid(row=i + 1, column=2, sticky='w', pady=1)
        checks.append(check)
        choices.append(choice)
        labels.append(status)
    detail_wrap = tk.Frame(frame, bg=P['bg'], padx=pad_x, pady=ui_theme.px(root, 10))
    detail_wrap.pack(fill='x')
    progress = ttk.Progressbar(
        detail_wrap,
        mode='determinate',
        maximum=max(len(rows), 1),
        style='Aurelis.Horizontal.TProgressbar',
    )
    progress.pack(fill='x', pady=(0, ui_theme.px(root, 7)))
    detail_box = tk.Frame(detail_wrap, bg=P['accent_soft'], highlightthickness=1, highlightbackground=P['accent_line'])
    detail_box.pack(fill='x')
    tk.Label(
        detail_box,
        textvariable=detail,
        wraplength=ui_theme.px(root, 640),
        justify='left',
        anchor='w',
        font=ui_theme.font(9),
        bg=P['accent_soft'],
        fg=P['code_ink'],
        padx=12,
        pady=8,
    ).pack(fill='x')

    actions = ttk.Frame(frame, style='Aurelis.TFrame', padding=(pad_x, 0, pad_x, ui_theme.px(root, 16)))
    actions.pack(fill='x')
    events = queue.Queue()
    busy = False
    state = {'proceed': False}

    def _style_status(lbl, code: str):
        fg_map = {
            'installed': P['ok'],
            'opened': P['ok'],
            'node-missing': P['warn'],
            'node-incompatible': P['warn'],
            'node-required': P['warn'],
            'busy': P['accent_hover'],
            'error': P['danger'],
            'failed': P['danger'],
        }
        lbl.configure(foreground=fg_map.get(code, P['ink_dim']))

    def set_controls(widget_state):
        for widget in checks + [install_all, install, select_btn, refresh, right_btn]:
            widget.configure(state=widget_state)

    def probe_all(message):
        total = max(len(rows), 1)
        try:
            apps.refresh_path()
            start_apps = apps.start_app_ids()
            for i, row in enumerate(rows):
                try:
                    code, text = row_status(row, start_apps=start_apps)
                except Exception:
                    code, text = 'error', '检测失败'
                events.put(('status', i, (code, text)))
                events.put(('progress', None, (i + 1, total, f'正在检测 ({i + 1}/{total})：{row[1]}…')))
        finally:
            events.put(('done', None, (total, total, message, False)))

    def work(selected, *, auto=False):
        total = max(len(selected), 1)
        installed_names, opened_names, node_names, failed_names = [], [], [], []
        try:
            outcomes = {}
            if auto:
                needs_node_lts = False
                upgrading_existing_node = False
                for i in selected:
                    app_id, _, method, _, _ = rows[i]
                    if method != 'npm':
                        continue
                    if row_codes[i] in ('node-missing', 'node-incompatible'):
                        needs_node_lts = True
                        if row_codes[i] == 'node-incompatible':
                            upgrading_existing_node = True
                        break
                    app = apps._BY_ID.get(app_id)
                    if app is not None:
                        st_node, _ = apps.node_status(app.package)
                        if st_node != 'ok':
                            needs_node_lts = True
                            if st_node == 'incompatible':
                                upgrading_existing_node = True
                            break
                if needs_node_lts:
                    node_msg = (
                        '正在升级前置环境 Node.js LTS（安装期间 Windows 可能会重启正在运行的 Node 进程，请稍候）…'
                        if upgrading_existing_node else
                        '正在自动安装前置环境 Node.js LTS（解决 npm 客户端依赖）…'
                    )
                    events.put(('progress', None, (
                        0,
                        total,
                        node_msg,
                    )))
                    try:
                        node_res = apps.install_node(silent=True, fallback_to_browser=False)
                        if node_res == 'failed':
                            apps.install_node(silent=False, fallback_to_browser=False)
                    except Exception:
                        pass
                    apps.refresh_path()
            for step, i in enumerate(selected, 1):
                label = rows[i][1]
                events.put(('progress', None, (
                    step - 1,
                    total,
                    f'正在处理 ({step}/{total})：{label}…（npm/WinGet 可能需要 1–2 分钟，请稍候）',
                )))
                events.put(('status', i, ('busy', '正在处理…')))
                try:
                    result = download_auto(rows[i]) if auto else download(rows[i])
                except Exception:
                    result = 'failed'
                outcomes[i] = result
                if result == 'installed':
                    installed_names.append(label)
                elif result == 'opened':
                    opened_names.append(label)
                elif result == 'node-required':
                    node_names.append(label)
                else:
                    failed_names.append(label)
                text = {'installed': '已安装', 'opened': '已打开官网',
                        'node-required': '需要兼容 Node.js 和 npm'}.get(result, '未完成，请重试')
                events.put(('result', i, (result, text)))
                events.put(('progress', None, (step, total, f'已完成 ({step}/{total})：{label} · {text}')))
            apps.refresh_path()
            needs_start_apps = any(rows[i][0] in ('codex-desktop', 'agy-desktop', None) for i in selected)
            start_apps = apps.start_app_ids() if needs_start_apps else None
            for i in selected:
                try:
                    code, text = row_status(rows[i], start_apps=start_apps)
                except Exception:
                    continue
                if code == 'installed' or outcomes.get(i) == 'node-required':
                    events.put(('status', i, (code, text)))
        finally:
            parts = []
            if installed_names:
                parts.append(f'自动安装 {len(installed_names)} 款（{"、".join(installed_names)}）')
            if opened_names:
                parts.append(f'已打开官网 {len(opened_names)} 款（{"、".join(opened_names)}）')
            if node_names:
                parts.append(f'需升级 Node.js {len(node_names)} 款（{"、".join(node_names)}）')
            if failed_names:
                parts.append(f'未完成 {len(failed_names)} 款（{"、".join(failed_names)}）')
            summary = ('已完成：' + '，'.join(parts) + '。' if parts else '未处理任何项目。') + '可关闭或继续配置。'
            events.put(('done', None, (total, total, summary, True)))

    def poll():
        nonlocal busy
        while not events.empty():
            kind, i, payload = events.get()
            if kind == 'done':
                done_val, max_val, msg, lift_window = payload
                progress.configure(maximum=max(max_val, 1), value=done_val)
                busy = False
                set_controls('normal')
                detail.set(msg)
                if lift_window:
                    try:
                        root.lift()
                        root.focus_force()
                    except Exception:
                        pass
                return
            if kind == 'progress':
                cur_val, max_val, msg = payload
                progress.configure(maximum=max(max_val, 1), value=cur_val)
                detail.set(msg)
            elif kind == 'status':
                code, text = payload
                if code != 'busy':
                    row_codes[i] = code
                labels[i].configure(text=text)
                _style_status(labels[i], code)
            elif kind == 'result':
                result, text = payload
                if result == 'installed':
                    row_codes[i] = 'installed'
                labels[i].configure(text=text)
                _style_status(labels[i], result)
                if result in ('installed', 'opened'):
                    choices[i].set(False)
        root.after(100, poll)

    def start_probe():
        detail.set('正在检测本机客户端和 Node.js 状态，不读取 Key…')
        threading.Thread(
            target=probe_all,
            args=('点击客户端查看接入方式。安装完成后，点击「进入接入配置」或「关闭」。',),
            daemon=True,
        ).start()
        root.after(100, poll)

    def detect():
        nonlocal busy
        if busy:
            return
        busy = True
        set_controls('disabled')
        start_probe()

    def select_missing():
        targets = missing_indices(row_codes)
        target_set = set(targets)
        for i, choice in enumerate(choices):
            choice.set(i in target_set)
        if targets:
            has_node_upgrade = any(row_codes[i] == 'node-incompatible' for i in targets)
            node_hint = '（升级 Node.js LTS 期间 Windows 可能会关闭正在运行的 Node 进程，请先保存本地 Node 服务）' if has_node_upgrade else ''
            detail.set(f'已全选 {len(targets)} 个未安装客户端，点击「一键下载所选客户端」或「一键安装全部未安装」即可开始。{node_hint}')
        else:
            detail.set('本机所有已适配客户端均已安装。')
        return targets

    def install_all_missing():
        nonlocal busy
        if busy:
            return
        targets = select_missing()
        if not targets:
            return
        busy = True
        set_controls('disabled')
        threading.Thread(target=work, args=(targets,), kwargs={'auto': True}, daemon=True).start()
        root.after(100, poll)

    def start():
        nonlocal busy
        if busy:
            return
        selected = [i for i, choice in enumerate(choices) if choice.get()]
        if not selected:
            detail.set('请先勾选要安装的客户端。')
            return
        busy = True
        set_controls('disabled')
        threading.Thread(target=work, args=(selected,), daemon=True).start()
        root.after(100, poll)

    install_all = ttk.Button(actions, text='一键安装全部未安装', command=install_all_missing, style='Aurelis.Primary.TButton')
    install_all.pack(side='left')
    install = ttk.Button(actions, text='一键下载所选客户端', command=start, style='Aurelis.Accent.TButton')
    install.pack(side='left', padx=(8, 0))
    select_btn = ttk.Button(actions, text='全选未安装', command=select_missing, style='Aurelis.Secondary.TButton')
    select_btn.pack(side='left', padx=(8, 0))
    refresh = ttk.Button(actions, text='重新检测', command=detect, style='Aurelis.Secondary.TButton')
    refresh.pack(side='left', padx=(8, 0))
    ttk.Button(
        actions, text='Node.js 官网', command=lambda: apps._open(apps.NODE_URL), style='Aurelis.Secondary.TButton',
    ).pack(side='left', padx=8)

    def close_dialog():
        if standalone:
            state['proceed'] = True
        root.destroy()
        if not standalone and on_close is not None:
            on_close()

    right_btn = ttk.Button(
        actions,
        text='进入接入配置' if standalone else '关闭',
        command=close_dialog,
        style='Aurelis.Primary.TButton' if standalone else 'Aurelis.Secondary.TButton',
    )
    right_btn.pack(side='right')
    busy = True
    set_controls('disabled')
    root.protocol('WM_DELETE_WINDOW', lambda: None if busy else (root.destroy(), on_close() if (not standalone and on_close) else None))
    root.after_idle(start_probe)
    root.after_idle(lambda: ui_theme.center_window(root))
    return state


def open_downloads_dialog(parent, *, on_close=None):
    """Open the credential-free adapted clients downloader as a child dialog inside an active Tk app."""
    import tkinter as tk
    import ui_theme
    ui_theme.enable_dpi_awareness()
    dialog = tk.Toplevel(parent)
    dialog.transient(parent)
    dialog.lift()
    _build_window(dialog, standalone=False, on_close=on_close)
    dialog.after_idle(lambda: ui_theme.center_window(dialog, parent))
    return dialog


def main():
    import tkinter as tk
    import ui_theme
    ui_theme.enable_dpi_awareness()
    root = tk.Tk()
    state = _build_window(root, standalone=True)
    root.mainloop()
    return bool(state['proceed'])
