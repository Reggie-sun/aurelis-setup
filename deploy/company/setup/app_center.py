"""Shared desktop application chooser. Application IDs come from the platform registry."""
from dataclasses import dataclass


@dataclass(frozen=True)
class AppRow:
    id: str
    label: str
    state: str  # install, manual, installed (not configured), ready, blocked
    detail: str = ''  # optional reason, dependency or failure message
    size_mb: int | None = None  # only known downloads
    action: object = None  # optional callable with NO arguments (open/help/repair)
    action_label: str = ''


# These are use cases, not promises of protocol or model access.
_PURPOSE = {
    'newmax': ('聊', '日常聊天与长对话'),
    'workbuddy': ('聊', '国内桌面工作台与多模型协作'),
    'chatgpt': ('码', '在桌面上编程、处理项目文件'),
    'pi-desktop': ('桌', '在桌面上使用 Pi 助手'),
    'opencode-desktop': ('码', '在桌面上阅读和修改代码'),
    'claude-desktop': ('文', '阅读资料、整理文件和写作'),
    'agy-desktop': ('码', '编程与项目开发'),
    'codex': ('码', '在终端编程和运行任务'),
    'claude-gpt': ('码', '在终端使用 Claude Code'),
    'opencode': ('码', '在终端查看与修改代码'),
    'pi': ('助', '在终端使用轻量 AI 助手'),
    'dsh': ('助', '用 DeepSeek 执行终端任务'),
    'gemini': ('助', '在终端使用 Gemini'),
    'agy': ('码', '在终端执行开发任务'),
}
_ALIASES = {'codex-desktop': 'chatgpt', 'pi-cli': 'pi', 'codex-cli': 'codex', 'opencode-cli': 'opencode'}
_DESKTOP = ('newmax', 'workbuddy', 'chatgpt', 'pi-desktop', 'opencode-desktop', 'claude-desktop', 'agy-desktop')
_SELECTABLE = ('installed', 'install')
_STATUS = {'ready': '已接入', 'installed': '已安装', 'install': '可安装', 'manual': '手动安装', 'blocked': '需处理'}


def preferred(rows):
    """Prefer what is already installed, otherwise one available desktop app."""
    existing = [r.id for r in rows if r.state == 'installed']
    if existing or any(r.state == 'ready' for r in rows):
        return existing
    available = {_ALIASES.get(r.id, r.id): r.id for r in rows if r.state == 'install'}
    return [available[k] for k in _DESKTOP if k in available][:1]


def selection_text(selected):
    count = len(selected)
    if not count:
        return '勾选需要的应用，可随时增装', '选择应用后继续'
    downloads = [r for r in selected if r.state == 'install']
    if not downloads:
        return f'已选 {count} 项，无需重复安装', '接入所选应用'
    size = sum(r.size_mb or 0 for r in downloads)
    unknown = sum(r.size_mb is None for r in downloads)
    if not size:
        estimate = '大小由安装源决定'
    elif unknown:
        estimate = f'约 {size} MB，另有 {unknown} 项大小未知'
    else:
        estimate = f'约 {size} MB'
    return f'已选 {count} 项 · 需安装 {len(downloads)} 项 · {estimate}', '一键安装并接入'


def show_instructions(parent, url):
    import webbrowser
    from tkinter import messagebox
    try:
        if webbrowser.open(url):
            return
    except (OSError, webbrowser.Error):
        pass
    if messagebox.askyesno('安装说明', '未能打开浏览器。要复制官方安装网址吗？\n' + url, parent=parent):
        parent.clipboard_clear()
        parent.clipboard_append(url)


def render(parent, rows, *, on_apply, on_refresh, checked=None, on_more=None):
    """Return an unmanaged Frame; caller packs/grids and centers the root.

    Caller displays the title 应用中心 and short status outside. No other buttons required.
    on_apply and on_refresh get only the current selectable IDs.
    on_more takes no arguments. checked=None means recommend, [] means nothing. Host supplies
    installed & ready statuses and safe hooks; renderer handles selection and scrolling.
    """
    import tkinter as tk
    import ui_theme as ui
    rows = tuple(rows)
    available = [r for r in rows if r.state in _SELECTABLE]
    recommended = preferred(rows)
    initial = set(recommended if checked is None else checked)
    palette = ui.PALETTE
    white = palette['surface']
    frame = tk.Frame(parent, bg=white)
    choices = {r.id: tk.BooleanVar(frame, value=r.id in initial) for r in available}
    visuals = {}

    def selected():
        return [r for r in available if choices[r.id].get()]

    def update():
        current = selected()
        text, cta = selection_text(current)
        status.config(text=text)
        apply.config(text=cta, state='normal' if current else 'disabled')
        for name, (card, label) in visuals.items():
            active = choices[name].get()
            card.config(highlightbackground=palette['accent_line' if active else 'line'])
            label.config(fg=palette['accent' if active else 'ink'])

    def choose(ids):
        for name, flag in choices.items():
            flag.set(name in ids)
        update()

    def submit():
        ids = [r.id for r in selected()]
        if ids:
            on_apply(ids)

    def small(container, text, command, variant='subtle'):
        return ui.make_button(container, text, command, variant=variant, font_size=9, padx=9, pady=4)

    bar = tk.Frame(frame, bg=white)
    bar.pack(fill='x', pady=(0, 7))
    if choices:
        if recommended:
            small(bar, '推荐选择', lambda: choose(recommended), 'accent').pack(side='left', padx=(0, 5))
        small(bar, '全选可用', lambda: choose(choices)).pack(side='left')
        small(bar, '清空', lambda: choose(())).pack(side='left', padx=5)
    small(bar, '重新检测', lambda: on_refresh([r.id for r in selected()])).pack(side='right')

    # The list scrolls independently. Keep confirmation above the bottom edge even on small displays.
    area = tk.Frame(frame, bg=white)
    area.pack(fill='both', expand=True)
    screen = parent.winfo_screenheight()
    height = max(135, min(ui.px(frame, 345), screen - ui.px(frame, 414)))
    width = min(ui.px(frame, 472), parent.winfo_screenwidth() - 125)
    canvas = tk.Canvas(area, width=width, height=height, bg=white, bd=0, highlightthickness=0)
    scroll = tk.Scrollbar(area, orient='vertical', command=canvas.yview)
    canvas.config(yscrollcommand=scroll.set)
    scroll.pack(side='right', fill='y')
    canvas.pack(side='left', fill='both', expand=True)
    listing = tk.Frame(canvas, bg=white)
    window = canvas.create_window(0, 0, anchor='nw', window=listing, width=width)
    canvas.bind('<Configure>', lambda e: canvas.itemconfigure(window, width=e.width))
    listing.bind('<Configure>', lambda e: canvas.configure(scrollregion=canvas.bbox('all')))

    def wheel(event):
        import macos_support
        units = macos_support.mouse_wheel_units(event)
        if units:
            canvas.yview_scroll(units, 'units')
        return 'break'

    def reveal(event):
        target = event.widget
        y = target.winfo_rooty() - canvas.winfo_rooty()
        amount = y if y < 0 else max(0, y + target.winfo_height() - canvas.winfo_height())
        if amount:
            canvas.yview_moveto((canvas.canvasy(0) + amount) / max(1, listing.winfo_height()))

    def add_row(row):
        key = _ALIASES.get(row.id, row.id)
        icon, purpose = _PURPOSE.get(key, ('助', row.label))
        card = tk.Frame(listing, bg=white, highlightthickness=1, highlightbackground=palette['line'])
        card.pack(fill='x', pady=(0, 5), padx=(0, 4))
        card.columnconfigure(1, weight=1)
        tint = 'accent' if key in _DESKTOP else 'ok'
        glyph = tk.Label(card, text=icon, font=ui.font(11, 'bold'), fg=palette[tint],
                         bg=palette['accent_soft' if tint == 'accent' else 'ok_bg'], width=3, pady=4)
        glyph.grid(row=0, column=0, rowspan=2, padx=(8, 4), pady=6)
        if row.id in choices:
            title = tk.Checkbutton(card, text=row.label, variable=choices[row.id], command=update,
                                   selectcolor=white, activebackground=white, cursor='hand2',
                                   font=ui.font(10, 'bold'), bg=white, anchor='w')
            visuals[row.id] = (card, title)
            title.bind('<FocusIn>', reveal)
        else:
            title = tk.Label(card, text=row.label, bg=white, font=ui.font(10, 'bold'), fg=palette['ink'], anchor='w')
        title.grid(row=0, column=1, sticky='ew', padx=4, pady=(4, 0))
        state = _STATUS[row.state]
        detail = purpose + (f' · 约 {row.size_mb} MB' if row.state == 'install' and row.size_mb else '')
        desc = tk.Label(card, text=detail, bg=white, font=ui.font(9), fg=palette['ink_sub'], anchor='w')
        desc.grid(row=1, column=1, sticky='ew', padx=5, pady=(0, 5))
        if row.action:
            action = small(card, row.action_label or state, row.action, 'accent')
            action.bind('<FocusIn>', reveal)
        else:
            action = tk.Label(card, text=state, font=ui.font(9), bg=white,
                              fg=palette['ok' if row.state in ('ready', 'installed') else 'ink_dim'])
        action.grid(row=0, column=2, rowspan=2, padx=8)
        if row.detail:
            tk.Label(card, text=row.detail, wraplength=width - 64, font=ui.font(9), bg=white, justify='left',
                     fg=palette['warn' if row.state in ('manual', 'blocked') else 'ink_sub']).grid(
                         row=2, column=0, columnspan=3, sticky='w', padx=10, pady=(0, 6))
        if row.id in choices:
            def toggle(_event):
                title.invoke()
            for child in (card, glyph, desc):
                child.config(cursor='hand2')
                child.bind('<ButtonRelease-1>', toggle)

    groups = [
        ('已接入', [r for r in rows if r.state == 'ready']),
        ('需要处理', [r for r in rows if r.state == 'blocked']),
        ('已安装 · 可直接接入', [r for r in rows if r.state == 'installed']),
        ('桌面应用', [r for r in rows if r.state == 'install' and _ALIASES.get(r.id, r.id) in _DESKTOP]),
        ('命令行工具 · 适合开发者', [r for r in rows if r.state == 'install' and _ALIASES.get(r.id, r.id) not in _DESKTOP]),
        ('手动安装 · 完成后请重新检测', [r for r in rows if r.state == 'manual']),
    ]
    for heading, items in groups:
        if not items:
            continue
        tk.Label(listing, text=heading, font=ui.font(9, 'bold'), bg=white, fg=palette['ink_sub']).pack(
            anchor='w', pady=(3, 5))
        for row in items:
            add_row(row)

    def bind_scroll(widget):
        for sequence in ('<MouseWheel>', '<Button-4>', '<Button-5>'):
            widget.bind(sequence, wheel)
        for child in widget.winfo_children():
            bind_scroll(child)

    bind_scroll(canvas)
    if choices:
        status = tk.Label(frame, bg=white, fg=palette['ink_sub'], font=ui.font(9), anchor='w', wraplength=width)
        status.pack(fill='x', pady=(7, 4))
        apply = ui.make_button(frame, '', submit, variant='primary')
        apply.pack(fill='x')
        update()
    if on_more:
        small(frame, '更多设置', on_more).pack(fill='x', pady=(5, 0))
    return frame
