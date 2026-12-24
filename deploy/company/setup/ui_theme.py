"""Shared AURELIS desktop UI theme, DPI awareness, brand assets, and widgets."""
from __future__ import annotations

import os
import sys
from math import cos, radians, sin

# Official AURELIS light design tokens (aligned with aurelisapi.com portal-company.html).
PALETTE = {
    'bg': '#f6f7fb',
    'bg_2': '#eef1f7',
    'surface': '#ffffff',
    'surface_2': '#f2f4f9',
    'line': '#e2e6ef',
    'line_2': '#cfd6e3',
    'ink': '#0e1525',
    'ink_sub': '#465066',
    'ink_dim': '#636d82',
    'accent': '#3a55d1',
    'accent_hover': '#2c45b4',
    'accent_ink': '#ffffff',
    'accent_soft': '#eef1fc',
    'accent_soft_hover': '#e1e7fb',
    'accent_line': '#c7d2fa',
    'gold': '#8a5d16',
    'gold_soft': '#fdf6e9',
    'gold_line': '#ebd4aa',
    'ok': '#0c6b4a',
    'ok_dot': '#10b981',
    'ok_bg': '#ebfaf3',
    'ok_line': '#b7ebd3',
    'warn': '#9a5600',
    'warn_dot': '#d97706',
    'warn_bg': '#fef7ea',
    'warn_line': '#f3d49b',
    'danger': '#c2352b',
    'danger_hover': '#fbe2e0',
    'danger_bg': '#fdf1f0',
    'danger_line': '#f3c7c3',
    'code_ink': '#24315f',
    'disabled_bg': '#dfe4ef',
    'disabled_fg': '#8b95ab',
}

# Official transparent AURELIS mark (downscaled from new-api-theme/logo.png).
BRAND_PNG_36 = (
    'iVBORw0KGgoAAAANSUhEUgAAACQAAAAkCAYAAADhAJiYAAAAAXNSR0IArs4c6QAAAARnQU1BAACxjwv8YQUAAAAJcEhZcwAADsMAAA7DAcdvqGQAAAZm'
    'SURBVFhH7Zd9UNP3HcfpvOu2tlvXs3e9WjuuiOQZSAL55YEAITEJD4FEUpAUSJCHkIQQAoQYEwiCUpSAPAmjtRBgjOGUKoje1Glpaz3RdmjV6uautZ2z'
    'vT7Y652n9em9S9x63W/WB7R/lddd/vn93p/3ve57n/zu9wsJmWee23NqwhRPvvaj8HSoTN4x+q/crQdv5o4euJnbP3lNTs78bcr66Ac7jAeP7zT9hnzv'
    'ofFkhOqJZ5em73tyUSIq1x7AX04CW6YB/+6baPV/vGf95g+e+G/25Hjx6m/esWN2LL/5f1seIs8zskZCWblY+FsZOAlmDO66gk1bPofP/yE6Rr+A23fY'
    '/82BnIWnXy/2nJ004tS2ApzZpse7g9nr/urXLtrvFS8gd86ZUPZK8RJ2IUKZOVhMXY5nwpLhbjuMztELaOg5AVfrETRv3I6ZMdv7X75hxunxlTg6rMOx'
    'ER0u7NRjZrN6+mCPSgKQm+dIOLdkT0SsBS9E5SOUqcPToUpk6DvROvgRVrcehn3tfpQ3TKOwamz806mMnJNjeVdPjOowO5R142i/pmpvn/TX5M45Q+fb'
    'Y2miKkTwzAjnFOGFaAOeo74IlsgEz8YjqGp6Ayb3Tqys3ors0qFLISFYcGokPe/8pB6HXlU7yX0PDEPsHGdJ6kAV2G5JcYuDUs/TV8BgH0N5/R4UVG7B'
    'CtMAsox+SLVtjYG5Q30Z+97erPpu0R8Kkcu8jGhpww1Wohv0OAeoggpE8CxYGmPEYroOSZp1MLomgjJqQzeSc1qRkO797Blm1WPHX5VzyH0PDHvZy8Ox'
    'qe2ISvKCleAGQ1wDmtAOClGGMHYRmCIrcsx+qAs2QZG9AQkqL4TJtWDFmYvIXQ+MUN0RRqg6v41JaQVH3oQo6RqwEj1giJ2gCStBIawIjzFCsaINKbrg'
    'yYAnq0aUuBwUrmGW3PfACDS9PeKsYfDS2hGT7ANH/jKiZQ2IlNSCGb8K9MCiE+XgLXOdS9KsBU/mAEtoAoVbgEihFWyBOYncOWeStP5F4qyhS3HaAfAz'
    'esBTdSJ4UopmRMsaESmpQ7S0ATRh9e74FA+VWOa4HhlnQQS3AHReCXgSF4hExw5y75xJzPnjBlnBFMQvDkKUuRkCdS8IVRdiU9rAVTSDq2xBlLThPE3e'
    '+lQgzxCUztAIY1CGE2eDULoaEmXjNVlqQzi5+76JL5lYKDdMXJTpdyAhZxTirCGIMl+DQNMHfsamgNgNXlrnp8x4t53CKWZqNGM/C2frHZEiW1BGIFmF'
    'BEU9VJk9SFVvbCX33zdpRbvq1GXvQG7YDmneNkhy/4RE3VjwtPjp3WDL1l2mCSrPUril9UvY1rDADFNQQuGIK64LklxIVNRDntYMtXYTMrP6vtBq++b+'
    'lFaW7fqV2nzgM7VlGirjXigLpxCfPYzYZB9Y8S4wRA5QYi0XlsaUZpNn+RLnTFJKU1BGpekIyKCwaDsMhhETOXvPaG1v2/NXn4bWdhBS3e8RnVgLamxg'
    'WUvBEFSByrPuDeOaFpPnAkiUa5ypy7ug0rQHZXS5gzCWTKKk6PUTHo/nEXL+ruTX7f95vuv4x7nOWfBTfVjKKUEE1wgqYQVD6ACVV95Onvk+8jQfRbW8'
    '67o2+5WgTEHBFpQaJ1FTdQiVtun/e4m7K6a1nxQX138ItqQWS6ILgydDI2ygCypB5Vls5PztWJ7VO6M3jN2SKZlAuWUP6lzH4ao+PEXO3hEAC4rqTp8h'
    'lM23ZHhloPFtoPPtoPJMeeT8D/FS3rCz1LQbxv/IOCreQp3zPTTVnrne7DlDJed/kJqur3NkK/wIi1p5S4awgs6vACXWrCNn74Rev5ViKp2CrWwfHPa3'
    '4Kk5ggb3++jxXURb47lOcv62AAhRvDR0jMKzBmUCP6aoBjR+uYucvReslj+/Wec6BrdjJiizvv4sutd/jt6Wr74a6cHdX/rVRePpgX9TRIz5ezIV7wUe'
    'eOTsveComGbXu45dbWk8hw1r/oH2pvPobfkSW18DBjqu3HkXFYqORyPFzpMMYU1weRnCajCEVUeiEpyh5Oz94F01q2hb98+/9/ouYqDrKv7wO2DHIDDQ'
    'eeX8UMvNx8j57yAyfb+gEWVKKmGRUYlyWWSCWyQWex/K14HXe/SXr3RcIvrbL8v6uy7L+tuvyfydV5Td3XicnJ1nnnl+UvwbYXdBS4GYLtkAAAAASUVO'
    'RK5CYII='
)

BRAND_PNG_48 = (
    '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'
    'zPO/xH8AVFiEgtA78GMAAAAASUVORK5CYII='
)

_DPI_INITIALIZED = False


def enable_dpi_awareness() -> None:
    """Enable Windows system DPI awareness before creating the first Tk root."""
    global _DPI_INITIALIZED
    if _DPI_INITIALIZED or os.name != 'nt':
        return
    _DPI_INITIALIZED = True
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def font_family() -> str:
    if os.name == 'nt':
        return 'Microsoft YaHei UI'
    if sys.platform == 'darwin':
        return 'PingFang SC'
    return 'Noto Sans CJK SC'


def mono_family() -> str:
    if os.name == 'nt':
        return 'Consolas'
    if sys.platform == 'darwin':
        return 'Menlo'
    return 'DejaVu Sans Mono'


def font(size: int, weight: str = 'normal', *, mono: bool = False) -> tuple:
    fam = mono_family() if mono else font_family()
    if weight and weight != 'normal':
        return (fam, size, weight)
    return (fam, size)


def scale_factor(widget) -> float:
    try:
        dpi = float(widget.winfo_fpixels('1i'))
        if dpi > 0:
            return max(1.0, min(2.5, dpi / 96.0))
    except Exception:
        pass
    return 1.0


def px(widget, value: int) -> int:
    return max(1, int(round(value * scale_factor(widget)))) if value > 0 else 0


def _colorref(hex_color: str) -> int:
    h = hex_color.lstrip('#')
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return (b << 16) | (g << 8) | r


def _apply_win11_titlebar(win, titlebar_bg: str) -> None:
    if os.name != 'nt':
        return
    try:
        import ctypes
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
        if not hwnd:
            return
        dwm = ctypes.windll.dwmapi.DwmSetWindowAttribute
        for attr, val in (
            (35, _colorref(titlebar_bg)),
            (36, _colorref(PALETTE['ink'])),
            (34, _colorref(PALETTE['line'])),
        ):
            c_val = ctypes.c_int(val)
            dwm(ctypes.c_void_p(hwnd), ctypes.c_uint(attr), ctypes.byref(c_val), ctypes.sizeof(c_val))
    except Exception:
        pass


def _root_window(win):
    try:
        return win.winfo_toplevel()
    except Exception:
        return win


def brand_photo(widget, *, size: int = 36):
    """Return a cached Tk PhotoImage of the official AURELIS mark."""
    import tkinter as tk
    master = widget.winfo_toplevel()
    cache = getattr(master, '_aurelis_images', None)
    if cache is None:
        cache = {}
        setattr(master, '_aurelis_images', cache)
    key = 48 if size >= 44 else 36
    if key not in cache:
        data = BRAND_PNG_48 if key == 48 else BRAND_PNG_36
        cache[key] = tk.PhotoImage(master=master, data=data)
    return cache[key]


def apply_brand_icon(win) -> None:
    try:
        ico48 = brand_photo(win, size=48)
        ico36 = brand_photo(win, size=36)
        win.iconphoto(False, ico48, ico36)
    except Exception:
        pass


def configure_ttk(win) -> None:
    """Apply cohesive AURELIS ttk styles once per Tcl interpreter."""
    from tkinter import ttk
    root = _root_window(win)
    if getattr(root, '_aurelis_ttk_configured', False):
        return
    setattr(root, '_aurelis_ttk_configured', True)

    style = ttk.Style(root)
    try:
        if 'clam' in style.theme_names():
            style.theme_use('clam')
    except Exception:
        pass

    base_font = font(10)
    bold_font = font(10, 'bold')
    small_font = font(9)

    try:
        root.option_add('*TCombobox*Listbox.background', PALETTE['surface'])
        root.option_add('*TCombobox*Listbox.foreground', PALETTE['ink'])
        root.option_add('*TCombobox*Listbox.selectBackground', PALETTE['accent_soft'])
        root.option_add('*TCombobox*Listbox.selectForeground', PALETTE['accent_hover'])
        root.option_add('*TCombobox*Listbox.font', base_font)
        root.option_add('*TCombobox*Listbox.borderWidth', 0)
    except Exception:
        pass

    style.configure('.', background=PALETTE['bg'], foreground=PALETTE['ink'], font=base_font)
    style.configure('Aurelis.TFrame', background=PALETTE['bg'])
    style.configure('Aurelis.Card.TFrame', background=PALETTE['surface'])
    style.configure(
        'Aurelis.Table.TFrame',
        background=PALETTE['surface'],
        bordercolor=PALETTE['line'],
        lightcolor=PALETTE['line'],
        darkcolor=PALETTE['line'],
        borderwidth=1,
        relief='solid',
    )
    style.configure('Aurelis.Muted.TFrame', background=PALETTE['surface_2'])

    style.configure('Aurelis.TLabel', background=PALETTE['bg'], foreground=PALETTE['ink'], font=base_font)
    style.configure('Aurelis.Card.TLabel', background=PALETTE['surface'], foreground=PALETTE['ink'], font=base_font)
    style.configure('Aurelis.Sub.TLabel', background=PALETTE['surface'], foreground=PALETTE['ink_sub'], font=small_font)
    style.configure('Aurelis.Dim.TLabel', background=PALETTE['surface'], foreground=PALETTE['ink_dim'], font=small_font)
    style.configure('Aurelis.BgSub.TLabel', background=PALETTE['bg'], foreground=PALETTE['ink_sub'], font=small_font)
    style.configure('Aurelis.Field.TLabel', background=PALETTE['surface'], foreground=PALETTE['ink_sub'], font=font(9, 'bold'))
    style.configure('Aurelis.Title.TLabel', background=PALETTE['bg'], foreground=PALETTE['ink'], font=font(14, 'bold'))
    style.configure('Aurelis.CardTitle.TLabel', background=PALETTE['surface'], foreground=PALETTE['ink'], font=font(14, 'bold'))

    style.configure(
        'Aurelis.TEntry',
        fieldbackground=PALETTE['surface'],
        foreground=PALETTE['ink'],
        bordercolor=PALETTE['line_2'],
        lightcolor=PALETTE['line_2'],
        darkcolor=PALETTE['line_2'],
        insertcolor=PALETTE['accent'],
        padding=(10, 8),
        relief='flat',
    )
    style.map(
        'Aurelis.TEntry',
        bordercolor=[('focus', PALETTE['accent']), ('hover', '#a7b4ce')],
        lightcolor=[('focus', PALETTE['accent'])],
        darkcolor=[('focus', PALETTE['accent'])],
    )

    style.configure(
        'Aurelis.TCombobox',
        fieldbackground=PALETTE['surface'],
        background=PALETTE['surface_2'],
        foreground=PALETTE['ink'],
        arrowcolor=PALETTE['ink_sub'],
        bordercolor=PALETTE['line_2'],
        lightcolor=PALETTE['line_2'],
        darkcolor=PALETTE['line_2'],
        selectbackground=PALETTE['surface'],
        selectforeground=PALETTE['ink'],
        padding=(10, 7),
        arrowsize=14,
    )
    style.map(
        'Aurelis.TCombobox',
        fieldbackground=[('readonly', PALETTE['surface']), ('disabled', PALETTE['surface_2'])],
        foreground=[('readonly', PALETTE['ink']), ('disabled', PALETTE['disabled_fg'])],
        bordercolor=[('focus', PALETTE['accent']), ('hover', '#a7b4ce')],
        lightcolor=[('focus', PALETTE['accent'])],
        darkcolor=[('focus', PALETTE['accent'])],
        arrowcolor=[('disabled', PALETTE['disabled_fg']), ('hover', PALETTE['accent'])],
    )

    style.configure(
        'Aurelis.TCheckbutton',
        background=PALETTE['surface'],
        foreground=PALETTE['ink_sub'],
        indicatorcolor=PALETTE['surface'],
        indicatorrelief='flat',
        indicatormargin=(0, 2, 8, 2),
        font=small_font,
        focuscolor=PALETTE['surface'],
    )
    style.map(
        'Aurelis.TCheckbutton',
        background=[('active', PALETTE['surface'])],
        foreground=[('active', PALETTE['ink']), ('disabled', PALETTE['disabled_fg'])],
        indicatorcolor=[('selected', PALETTE['accent']), ('active', PALETTE['accent_soft'])],
    )

    style.configure(
        'Aurelis.Row.TCheckbutton',
        background=PALETTE['surface'],
        foreground=PALETTE['ink'],
        indicatorcolor=PALETTE['surface'],
        indicatorrelief='flat',
        indicatormargin=(0, 2, 8, 2),
        font=font(10),
        focuscolor=PALETTE['surface'],
    )
    style.map(
        'Aurelis.Row.TCheckbutton',
        background=[('active', PALETTE['surface'])],
        foreground=[('active', PALETTE['accent_hover']), ('disabled', PALETTE['disabled_fg'])],
        indicatorcolor=[('selected', PALETTE['accent']), ('active', PALETTE['accent_soft'])],
    )

    style.configure(
        'Aurelis.Horizontal.TProgressbar',
        troughcolor=PALETTE['bg_2'],
        background=PALETTE['accent'],
        bordercolor=PALETTE['line'],
        lightcolor=PALETTE['accent'],
        darkcolor=PALETTE['accent'],
        thickness=8,
    )

    style.configure(
        'Aurelis.Treeview',
        background=PALETTE['surface'],
        fieldbackground=PALETTE['surface'],
        foreground=PALETTE['ink'],
        bordercolor=PALETTE['line'],
        lightcolor=PALETTE['line'],
        darkcolor=PALETTE['line'],
        font=small_font,
        rowheight=24,
    )
    style.map(
        'Aurelis.Treeview',
        background=[('selected', PALETTE['accent_soft'])],
        foreground=[('selected', PALETTE['accent_hover'])],
    )
    style.configure(
        'Aurelis.Treeview.Heading',
        background=PALETTE['surface_2'],
        foreground=PALETTE['ink_sub'],
        bordercolor=PALETTE['line'],
        lightcolor=PALETTE['line'],
        darkcolor=PALETTE['line'],
        font=font(9, 'bold'),
        relief='flat',
        padding=(8, 6),
    )
    style.map(
        'Aurelis.Treeview.Heading',
        background=[('active', PALETTE['bg_2'])],
        foreground=[('active', PALETTE['ink'])],
    )

    # Styled ttk Buttons (used where tests assert isinstance(..., ttk.Button)).
    style.configure(
        'Aurelis.Primary.TButton',
        background=PALETTE['accent'],
        foreground=PALETTE['accent_ink'],
        bordercolor=PALETTE['accent'],
        lightcolor=PALETTE['accent'],
        darkcolor=PALETTE['accent'],
        focuscolor=PALETTE['accent'],
        font=bold_font,
        padding=(14, 8),
        relief='flat',
    )
    style.map(
        'Aurelis.Primary.TButton',
        background=[('disabled', PALETTE['disabled_bg']), ('pressed', '#243a9c'), ('active', PALETTE['accent_hover'])],
        foreground=[('disabled', PALETTE['disabled_fg']), ('active', PALETTE['accent_ink'])],
        bordercolor=[('disabled', PALETTE['disabled_bg']), ('active', PALETTE['accent_hover'])],
    )

    style.configure(
        'Aurelis.Accent.TButton',
        background=PALETTE['accent_soft'],
        foreground=PALETTE['accent_hover'],
        bordercolor=PALETTE['accent_line'],
        lightcolor=PALETTE['accent_line'],
        darkcolor=PALETTE['accent_line'],
        focuscolor=PALETTE['accent_soft'],
        font=bold_font,
        padding=(14, 8),
        borderwidth=1,
        relief='solid',
    )
    style.map(
        'Aurelis.Accent.TButton',
        background=[('disabled', PALETTE['surface_2']), ('active', PALETTE['accent_soft_hover'])],
        foreground=[('disabled', PALETTE['disabled_fg']), ('active', PALETTE['accent_hover'])],
        bordercolor=[('active', PALETTE['accent'])],
    )

    style.configure(
        'Aurelis.Secondary.TButton',
        background=PALETTE['surface'],
        foreground=PALETTE['ink'],
        bordercolor=PALETTE['line_2'],
        lightcolor=PALETTE['line_2'],
        darkcolor=PALETTE['line_2'],
        focuscolor=PALETTE['surface'],
        font=base_font,
        padding=(12, 8),
        borderwidth=1,
        relief='solid',
    )
    style.map(
        'Aurelis.Secondary.TButton',
        background=[('disabled', PALETTE['surface_2']), ('active', PALETTE['surface_2'])],
        foreground=[('disabled', PALETTE['disabled_fg']), ('active', PALETTE['ink'])],
        bordercolor=[('active', '#96a5c4')],
    )

    style.configure(
        'Aurelis.Subtle.TButton',
        background=PALETTE['surface_2'],
        foreground=PALETTE['ink_sub'],
        bordercolor=PALETTE['line'],
        lightcolor=PALETTE['line'],
        darkcolor=PALETTE['line'],
        focuscolor=PALETTE['surface_2'],
        font=base_font,
        padding=(12, 7),
        borderwidth=1,
        relief='solid',
    )
    style.map(
        'Aurelis.Subtle.TButton',
        background=[('disabled', PALETTE['surface_2']), ('active', '#e6eaf4')],
        foreground=[('disabled', PALETTE['disabled_fg']), ('active', PALETTE['ink'])],
        bordercolor=[('active', PALETTE['line_2'])],
    )

    style.configure(
        'Aurelis.Danger.TButton',
        background=PALETTE['danger_bg'],
        foreground=PALETTE['danger'],
        bordercolor=PALETTE['danger_line'],
        lightcolor=PALETTE['danger_line'],
        darkcolor=PALETTE['danger_line'],
        focuscolor=PALETTE['danger_bg'],
        font=base_font,
        padding=(12, 8),
        borderwidth=1,
        relief='solid',
    )
    style.map(
        'Aurelis.Danger.TButton',
        background=[('disabled', PALETTE['surface_2']), ('active', PALETTE['danger_hover'])],
        foreground=[('disabled', PALETTE['disabled_fg']), ('active', PALETTE['danger'])],
    )

    # Hero and compact size variants for consoles/dialogs.
    style.configure('Aurelis.HeroPrimary.TButton', padding=(16, 10), font=bold_font)
    style.configure('Aurelis.HeroAccent.TButton', padding=(16, 10), font=bold_font)
    style.configure('Aurelis.Compact.TButton', padding=(10, 6), font=small_font)
    style.configure('Aurelis.CompactSubtle.TButton', padding=(10, 6), font=small_font)
    style.configure('Aurelis.CompactDanger.TButton', padding=(12, 6), font=small_font)

    for derived, parent_style in (
        ('Aurelis.HeroPrimary.TButton', 'Aurelis.Primary.TButton'),
        ('Aurelis.HeroAccent.TButton', 'Aurelis.Accent.TButton'),
        ('Aurelis.Compact.TButton', 'Aurelis.Secondary.TButton'),
        ('Aurelis.CompactSubtle.TButton', 'Aurelis.Subtle.TButton'),
        ('Aurelis.CompactDanger.TButton', 'Aurelis.Danger.TButton'),
    ):
        for opt in ('background', 'foreground', 'bordercolor', 'lightcolor', 'darkcolor', 'focuscolor', 'borderwidth', 'relief'):
            val = style.lookup(parent_style, opt)
            if val:
                style.configure(derived, **{opt: val})
        style.map(derived, **style.map(parent_style))


def apply_window_chrome(win, *, titlebar_bg: str | None = None) -> None:
    """Apply background, brand icon, ttk styles, and Windows 11 titlebar tint."""
    win.configure(bg=PALETTE['bg'])
    configure_ttk(win)
    apply_brand_icon(win)
    tb = titlebar_bg or PALETTE['surface']
    try:
        win.after_idle(lambda: _apply_win11_titlebar(win, tb))
    except Exception:
        pass


_BUTTON_SPECS = {
    'primary': (
        PALETTE['accent'], PALETTE['accent_hover'],
        PALETTE['accent_ink'], PALETTE['accent'], PALETTE['accent_hover'], True,
    ),
    'accent': (
        PALETTE['accent_soft'], PALETTE['accent_soft_hover'],
        PALETTE['accent_hover'], PALETTE['accent_line'], PALETTE['accent'], True,
    ),
    'secondary': (
        '#eef1f8', '#e1e7f6',
        '#1b294a', PALETTE['line_2'], '#a7b4ce', False,
    ),
    'subtle': (
        PALETTE['surface_2'], '#e6eaf4',
        PALETTE['ink_sub'], PALETTE['line'], PALETTE['line_2'], False,
    ),
    'danger': (
        PALETTE['danger_bg'], PALETTE['danger_hover'],
        PALETTE['danger'], PALETTE['danger_line'], '#e6a19b', False,
    ),
}


def bind_authorization_select_all(entry):
    """Give Linux/macOS masked authorization fields the familiar select-all shortcut."""
    if not (sys.platform.startswith('linux') or sys.platform == 'darwin'):
        return

    def select_all(_event):
        entry.selection_range(0, 'end')
        entry.icursor('end')
        return 'break'

    # Selecting a masked code should not replace the user's X11 PRIMARY selection.
    entry.configure(exportselection=False)
    if sys.platform == 'darwin':
        entry.bind('<Command-a>', select_all)
        entry.bind('<Command-A>', select_all)
    else:
        entry.bind('<Control-a>', select_all)


def make_ttk_button(parent, text: str, command, *, variant: str = 'secondary', hero: bool = False, compact: bool = False, **kwargs):
    """Create a crisp 1px hairline-bordered ttk.Button using the AURELIS clam theme."""
    from tkinter import ttk
    if hero and variant == 'primary':
        style = 'Aurelis.HeroPrimary.TButton'
    elif hero and variant == 'accent':
        style = 'Aurelis.HeroAccent.TButton'
    elif compact and variant == 'danger':
        style = 'Aurelis.CompactDanger.TButton'
    elif compact and variant == 'subtle':
        style = 'Aurelis.CompactSubtle.TButton'
    elif compact:
        style = 'Aurelis.Compact.TButton'
    else:
        style = {
            'primary': 'Aurelis.Primary.TButton',
            'accent': 'Aurelis.Accent.TButton',
            'secondary': 'Aurelis.Secondary.TButton',
            'subtle': 'Aurelis.Subtle.TButton',
            'danger': 'Aurelis.Danger.TButton',
        }.get(variant, 'Aurelis.Secondary.TButton')
    return ttk.Button(parent, text=text, command=command, style=style, cursor='hand2', **kwargs)


def make_button(
    parent,
    text: str,
    command,
    *,
    variant: str = 'secondary',
    font_size: int = 10,
    padx: int = 14,
    pady: int = 8,
    bold: bool | None = None,
    **kwargs,
):
    """Create a crisp bordered flat tk.Button with hover feedback."""
    import tkinter as tk
    bg, hover_bg, fg, border, hover_border, default_bold = _BUTTON_SPECS.get(variant, _BUTTON_SPECS['secondary'])
    is_bold = default_bold if bold is None else bold
    btn = tk.Button(
        parent,
        text=text,
        command=command,
        relief='flat',
        bd=0,
        highlightthickness=1,
        highlightbackground=border,
        highlightcolor=PALETTE['accent'],
        bg=bg,
        fg=fg,
        activebackground=hover_bg,
        activeforeground=fg,
        disabledforeground=PALETTE['disabled_fg'],
        font=font(font_size, 'bold' if is_bold else 'normal'),
        padx=padx,
        pady=pady,
        cursor='hand2',
        **kwargs,
    )

    def on_enter(_event):
        if str(btn.cget('state')) != 'disabled':
            btn.configure(bg=hover_bg, highlightbackground=hover_border)

    def on_leave(_event):
        if str(btn.cget('state')) != 'disabled':
            btn.configure(bg=bg, highlightbackground=border)

    btn.bind('<Enter>', on_enter, add='+')
    btn.bind('<Leave>', on_leave, add='+')
    return btn


_PILL_TONES = {
    'ok': (PALETTE['ok_bg'], PALETTE['ok'], PALETTE['ok_line']),
    'warn': (PALETTE['warn_bg'], PALETTE['warn'], PALETTE['warn_line']),
    'danger': (PALETTE['danger_bg'], PALETTE['danger'], PALETTE['danger_line']),
    'accent': (PALETTE['accent_soft'], PALETTE['accent_hover'], PALETTE['accent_line']),
    'gold': (PALETTE['gold_soft'], PALETTE['gold'], PALETTE['gold_line']),
    'neutral': (PALETTE['surface_2'], PALETTE['ink_sub'], PALETTE['line']),
}


def make_pill(parent, text: str = '', *, tone: str = 'neutral', textvariable=None, mono: bool = False):
    """Create a clean hairline-bordered status or metadata badge."""
    import tkinter as tk
    bg, fg, border = _PILL_TONES.get(tone, _PILL_TONES['neutral'])
    box = tk.Frame(parent, bg=bg, highlightthickness=1, highlightbackground=border, bd=0)
    lbl = tk.Label(
        box,
        text=text,
        textvariable=textvariable,
        bg=bg,
        fg=fg,
        font=font(8 if mono else 9, 'bold', mono=mono),
        padx=9,
        pady=3,
    )
    lbl.pack()
    return box, lbl


def set_pill_tone(box, label, tone: str) -> None:
    bg, fg, border = _PILL_TONES.get(tone, _PILL_TONES['neutral'])
    box.configure(bg=bg, highlightbackground=border)
    label.configure(bg=bg, fg=fg)


def make_card(parent, *, bg: str | None = None, padx: int = 18, pady: int = 15, border: str | None = None):
    """Create a 1px hairline-bordered white surface card and return (outer, inner)."""
    import tkinter as tk
    surface = bg or PALETTE['surface']
    edge = border or PALETTE['line']
    outer = tk.Frame(parent, bg=edge, bd=0, highlightthickness=0)
    inner = tk.Frame(outer, bg=surface, padx=padx, pady=pady, bd=0)
    inner.pack(fill='both', expand=True, padx=1, pady=1)
    return outer, inner


def build_header(
    parent,
    *,
    product: str,
    badge: str | None = None,
    badge_tone: str = 'accent',
    status_var=None,
    status_tone: str = 'neutral',
):
    """Build the signature white AURELIS brand header bar with logo, wordmark, and badges."""
    import tkinter as tk
    wrap = tk.Frame(parent, bg=PALETTE['surface'], bd=0)
    bar = tk.Frame(wrap, bg=PALETTE['surface'], padx=18, pady=9)
    bar.pack(fill='x')

    left = tk.Frame(bar, bg=PALETTE['surface'])
    left.pack(side='left', fill='y')
    try:
        img = brand_photo(parent, size=36)
        tk.Label(left, image=img, bg=PALETTE['surface'], bd=0).pack(side='left', padx=(0, 10))
    except Exception:
        pass

    brand_text = tk.Frame(left, bg=PALETTE['surface'])
    brand_text.pack(side='left')
    tk.Label(
        brand_text,
        text='AURELIS',
        font=font(11, 'bold'),
        bg=PALETTE['surface'],
        fg=PALETTE['ink'],
    ).pack(side='left')
    tk.Frame(brand_text, bg=PALETTE['line_2'], width=1, height=15).pack(side='left', padx=10, pady=2)
    tk.Label(
        brand_text,
        text=product,
        font=font(10),
        bg=PALETTE['surface'],
        fg=PALETTE['ink_sub'],
    ).pack(side='left')

    right = tk.Frame(bar, bg=PALETTE['surface'])
    right.pack(side='right')
    status_pill = None
    if status_var is not None:
        status_pill = make_pill(right, textvariable=status_var, tone=status_tone)
        status_pill[0].pack(side='right', padx=(8, 0))
    if badge:
        b_box, _ = make_pill(right, text=badge, tone=badge_tone)
        b_box.pack(side='right')

    # Crisp 1px divider separating header from canvas.
    tk.Frame(wrap, bg=PALETTE['line'], height=1).pack(fill='x')
    return wrap, status_pill


class OnboardingProgress:
    """Live stages of client setup. The caller reports each stage as it starts."""

    STEPS = (
        ('detect', '检测环境'),
        ('protect', '检查配置'),
        ('authorize', '验证授权'),
        ('configure', '配置接入'),
        ('verify', '复核结果'),
    )
    CONTENT = {
        'authorize': ('正在验证授权', '确认授权可用，并读取此授权可接入的服务。'),
        'detect': ('正在检测这台电脑', '查找已安装的 AI 工具及其运行环境。'),
        'protect': ('正在检查现有设置', '检查已登录的账号和已有配置，识别需要保留的设置。'),
        'install': ('正在安装应用', '下载并检查所需组件，完成后会自动接入。'),
        'configure': ('正在配置接入', '为可接入的应用写入所需设置。'),
        'verify': ('正在复核接入结果', '检查配置状态，并核对可用的启动入口。'),
        'diagnose': ('正在调查接入异常', '正在根据检测结果定位原因。'),
        'repair': ('正在执行修复', '应用可用的修复动作，随后重新检查。'),
    }
    BACKGROUND = '#0b1023'

    def __init__(self, parent):
        import tkinter as tk
        from tkinter import font as tkfont

        self.canvas = tk.Canvas(parent, width=px(parent, 440), height=px(parent, 266),
                                background=self.BACKGROUND, bd=0, highlightthickness=0)
        self._font = tkfont.Font(root=self.canvas, family=font_family(), size=-13)
        self._brand = brand_photo(parent)
        self._stage = 'detect'
        self._detail = ''
        self._angle = 32
        self._timer = None
        self._orbit = None
        self._spark = None
        self._center = (0, 0, 0)
        self.canvas.bind('<Configure>', self._draw)
        self.canvas.bind('<Map>', self._tick)
        self.canvas.bind('<Unmap>', self._stop)
        self.canvas.bind('<Destroy>', self._on_destroy)
        self.canvas.pack(fill='both', expand=True)

    def update_stage(self, stage, detail=''):
        if stage not in self.CONTENT:
            raise ValueError(f'Unknown onboarding stage: {stage}')
        self._stage = stage
        self._detail = ' '.join(detail.split()) if detail else ''
        self._draw()

    def destroy(self):
        self._stop()
        self.canvas.destroy()

    def _on_destroy(self, _event):
        self._stop()
        # Release the Tcl font on its owner thread. A later worker GC can
        # otherwise block in Font.__del__ while Tk waits for Thread.start().
        self._font = None

    def _stop(self, _event=None):
        if self._timer is not None:
            self.canvas.after_cancel(self._timer)
            self._timer = None

    def _tick(self, _event=None):
        self._timer = None
        if not self.canvas.winfo_ismapped():
            return
        self._angle = (self._angle + 5) % 360
        self._rotate()
        self._timer = self.canvas.after(36, self._tick)

    def _rotate(self):
        if self._orbit is None:
            return
        c = self.canvas
        c.itemconfigure(self._orbit, start=self._angle - 70)
        x, y, radius = self._center
        angle = radians(self._angle)
        x += radius * cos(angle)
        y -= radius * sin(angle)
        c.coords(self._spark, x - 2, y - 2, x + 2, y + 2)

    def _fit_detail(self, text, width, size):
        # Keep the message within two lines even with a long unbroken value.
        self._font.configure(size=-size)
        lines = []
        for _ in range(2):
            line = ''
            for ch in text:
                end = '…' if lines else ''
                if self._font.measure(line + ch + end) > width:
                    break
                line += ch
            text = text[len(line):].lstrip()
            lines.append(line.rstrip())
            if not text:
                break
        if text:
            lines[-1] += '…'
        return '\n'.join(lines)

    def _draw(self, _event=None):
        c = self.canvas
        width, height = c.winfo_width(), c.winfo_height()
        if width < 2 or height < 2:
            return
        c.delete('all')
        s = max(.5, min(1.6, width / 420, height / 260))

        def label(x, y, value, size, fill, weight='normal', anchor='w'):
            c.create_text(x, y, text=value, font=(font_family(), -round(size * s), weight),
                          fill=fill, anchor=anchor, tags='copy')

        def circle(x, y, r, **style):
            return c.create_oval(x - r, y - r, x + r, y + r, **style)

        margin = 26 * s
        x, y = margin + 64 * s, height * .48
        for index in range(36, 0, -1):
            radius = index * 2.35 * s
            light = ((36 - index) / 35) ** 1.5
            color = '#%02x%02x%02x' % (11 + round(26 * light), 16 + round(18 * light),
                                       35 + round(55 * light))
            circle(x, y, radius, fill=color, outline='')

        c.create_rectangle(.5, .5, width - .5, height - .5, outline='#2b3558')
        c.create_line(margin, 24 * s, margin + 15 * s, 24 * s, fill='#aaadff', width=2)
        label(margin + 24 * s, 24 * s, 'AURELIS  /  自动接入', 12, '#c3caff', 'bold')

        radius = 47 * s
        self._center = (x, y, radius)
        circle(x, y, radius + 14 * s, outline='#35406a', dash=(1, 4))
        circle(x, y, radius, outline='#5a5b91')
        circle(x, y, radius - 15 * s, fill='#121c3b', outline='#7184ce')
        self._orbit = c.create_arc(x - radius, y - radius, x + radius, y + radius,
                                   style='arc', extent=70, outline='#a9b7ff', width=2 * s)
        self._spark = circle(x, y, 2, fill='#e5ddff', outline='')
        c.create_image(x, y, image=self._brand)
        self._rotate()

        title, default_detail = self.CONTENT[self._stage]
        left = x + 80 * s
        size = round(13 * s)
        detail = self._fit_detail(self._detail or default_detail, width - margin - left, size)
        label(left, y - 13 * s, title, 22, '#f2f4ff', 'bold')
        label(left, y + 9 * s, detail, 13, '#b9c2df', anchor='nw')

        separator = height - 61 * s
        c.create_line(margin, separator, width - margin, separator, fill='#293553')
        step_width = (width - 2 * margin) / len(self.STEPS)
        for index, (key, value) in enumerate(self.STEPS):
            center = margin + step_width * (index + .5)
            if self._stage == 'install' and key == 'configure':
                key, value = 'install', '安装应用'
            current = key == self._stage
            color = '#b9c5ff' if current else '#8796b8'
            circle(center, separator + 15 * s, (3 if current else 2) * s, fill=color, outline='')
            label(center, separator + 35 * s, value, 12, color,
                  'bold' if current else 'normal', anchor='center')


def _win32_user32():
    """Return user32 with explicit Win64-safe HWND ctypes prototypes."""
    import ctypes
    user32 = ctypes.windll.user32
    user32.GetParent.argtypes = [ctypes.c_void_p]
    user32.GetParent.restype = ctypes.c_void_p
    user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    user32.ShowWindow.restype = ctypes.c_bool
    user32.SetWindowPos.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, ctypes.c_uint,
    ]
    user32.SetWindowPos.restype = ctypes.c_bool
    user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    user32.SetForegroundWindow.restype = ctypes.c_bool
    return ctypes, user32


def bring_to_front(win, *, hold_ms: int = 450) -> None:
    """Bring a top-level Tk window above background browsers (e.g. Edge after MSI launch)."""
    try:
        win.deiconify()
        win.lift()
        win.attributes('-topmost', True)
        win.focus_force()
        if os.name == 'nt':
            try:
                ctypes, user32 = _win32_user32()
                win.update_idletasks()
                wid = win.winfo_id()
                hwnd = user32.GetParent(ctypes.c_void_p(wid)) or wid
                if hwnd:
                    user32.ShowWindow(ctypes.c_void_p(hwnd), 9)  # SW_RESTORE
                    # HWND_TOPMOST (-1), SWP_NOMOVE|SWP_NOSIZE|SWP_SHOWWINDOW (0x0043)
                    user32.SetWindowPos(ctypes.c_void_p(hwnd), ctypes.c_void_p(-1), 0, 0, 0, 0, 0x0043)
                    user32.SetForegroundWindow(ctypes.c_void_p(hwnd))
            except Exception:
                pass

        def _release_topmost():
            try:
                if win.winfo_exists():
                    win.attributes('-topmost', False)
                    if os.name == 'nt':
                        try:
                            ctypes, user32 = _win32_user32()
                            wid = win.winfo_id()
                            hwnd = user32.GetParent(ctypes.c_void_p(wid)) or wid
                            if hwnd:
                                # HWND_NOTOPMOST (-2), keep position & Z-order above Edge without pinning forever
                                user32.SetWindowPos(
                                    ctypes.c_void_p(hwnd), ctypes.c_void_p(-2), 0, 0, 0, 0, 0x0003,
                                )
                        except Exception:
                            pass
            except Exception:
                pass

        timer = win.after(max(100, int(hold_ms)), _release_topmost)
        win.bind('<Destroy>', lambda event: win.after_cancel(timer) if event.widget is win else None, add='+')
    except Exception:
        pass


def center_window(win, parent=None, *, offset_x: int = 0, offset_y: int = 0) -> None:
    """Resize tightly to content and center window on screen or over parent."""
    try:
        win.geometry('')
        win.update_idletasks()
        w = win.winfo_reqwidth()
        h = win.winfo_reqheight()
        sw = win.winfo_screenwidth()
        sh = win.winfo_screenheight()
        if parent is not None and parent.winfo_viewable():
            px0 = parent.winfo_rootx() + (parent.winfo_width() - w) // 2 + offset_x
            py0 = parent.winfo_rooty() + (parent.winfo_height() - h) // 2 + offset_y
        else:
            px0 = (sw - w) // 2 + offset_x
            py0 = max(24, (sh - h) // 2 - 20) + offset_y
        x = max(16, min(px0, max(16, sw - w - 16)))
        y = max(16, min(py0, max(16, sh - h - 48)))
        win.geometry(f'+{x}+{y}')
    except Exception:
        pass
