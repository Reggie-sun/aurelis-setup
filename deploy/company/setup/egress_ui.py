"""Shared Tkinter dialog and shortcut runner for Windows & Linux fixed-egress automation."""
from __future__ import annotations

from collections.abc import Mapping
import math
import os
from pathlib import Path
import queue
import re
import threading

import egress_browser as eb
import egress_clients as ec
import egress_core as core
import egress_setup as es
from engine import SetupError

_BCP47_LOCALE_RE = re.compile(r'^[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,8}){0,2}$')
_TZ_LOCALE_FALLBACK = {
    'America/Los_Angeles': 'en-US',
    'America/New_York': 'en-US',
    'America/Chicago': 'en-US',
    'America/Denver': 'en-US',
    'Asia/Tokyo': 'ja-JP',
    'Asia/Singapore': 'en-SG',
    'Asia/Hong_Kong': 'zh-HK',
    'Asia/Taipei': 'zh-TW',
    'Asia/Seoul': 'ko-KR',
    'Europe/London': 'en-GB',
    'Europe/Berlin': 'de-DE',
    'Europe/Amsterdam': 'nl-NL',
    'Europe/Paris': 'fr-FR',
    'Australia/Sydney': 'en-AU',
}
_GB = 1_000_000_000


def _finite_nonneg_float(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return max(0.0, num)


def _parse_reset_day(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        raw = value.strip()
        if not raw.isdigit():
            return None
        day = int(raw)
    elif isinstance(value, int):
        day = value
    else:
        return None
    return day if 1 <= day <= 31 else None


def _format_gb(value_gb: float) -> str:
    val = max(0.0, float(value_gb))
    if val == 0:
        return '0 GB'
    if val < 0.1:
        return f'{val:.2f} GB'
    if abs(val - round(val)) < 0.05:
        return f'{int(round(val))} GB'
    return f'{val:.1f} GB'


def _extract_quota_gb(quota: Mapping, gb_keys: tuple[str, ...], byte_keys: tuple[str, ...]) -> float | None:
    for key in gb_keys:
        num = _finite_nonneg_float(quota.get(key))
        if num is not None:
            return num
    for key in byte_keys:
        num = _finite_nonneg_float(quota.get(key))
        if num is not None:
            return num / _GB
    return None


def _validate_locale_tag(value: object) -> str | None:
    raw = str(value or '').strip()
    if not raw or len(raw) > 24 or not _BCP47_LOCALE_RE.fullmatch(raw):
        return None
    parts = raw.replace('_', '-').split('-')
    normalized = [parts[0].lower()]
    for part in parts[1:]:
        if len(part) == 2 and part.isalpha():
            normalized.append(part.upper())
        elif len(part) == 4 and part.isalpha():
            normalized.append(part.capitalize())
        else:
            normalized.append(part)
    return '-'.join(normalized)


def format_quota_badge(quota: Mapping | None) -> dict:
    """Format an optional quota mapping into safe, concise UI display metadata."""
    if not isinstance(quota, Mapping) or not quota:
        return {
            'present': False,
            'status': 'unknown',
            'tone': 'neutral',
            'text': '暂无用量数据',
            'notice': '',
            'reset_day': None,
        }

    status_raw = str(quota.get('status') or '').strip().lower()
    used_gb = _extract_quota_gb(quota, ('used_gb',), ('used_bytes',))
    limit_gb = _extract_quota_gb(
        quota,
        ('limit_gb', 'quota_gb', 'total_gb'),
        ('limit_bytes', 'quota_bytes', 'total_bytes', 'monthly_limit_bytes'),
    )
    reset_day = _parse_reset_day(quota.get('reset_day'))
    reset_suffix = f' · 每月 {reset_day} 日重置' if reset_day is not None else ''

    if status_raw in ('expired', 'suspended', 'revoked'):
        state_meta = {
            'expired': ('已到期', '当前专线固定出口已到期，已暂停代理；请联系管理员续费或重新开通。'),
            'suspended': ('已暂停', '当前专线固定出口已暂停，请联系管理员核实状态。'),
            'revoked': ('已撤销', '当前专线固定出口授权已撤销，请联系管理员重新分配或授权。'),
        }
        state_label, notice = state_meta[status_raw]
        if used_gb is not None and limit_gb is not None and limit_gb > 0:
            text = f'{state_label} · 已用 {_format_gb(used_gb)} / {_format_gb(limit_gb)}{reset_suffix}'
        elif used_gb is not None:
            text = f'{state_label} · 已用 {_format_gb(used_gb)}{reset_suffix}'
        else:
            text = f'{state_label}（已暂停代理）{reset_suffix}'
        return {
            'present': True,
            'status': status_raw,
            'tone': 'danger',
            'text': text,
            'notice': notice,
            'reset_day': reset_day,
        }

    if status_raw == 'quota_exceeded':
        if used_gb is not None and limit_gb is not None and limit_gb > 0:
            text = f'已用满 {_format_gb(used_gb)} / {_format_gb(limit_gb)}{reset_suffix}'
        elif used_gb is not None:
            text = f'已用满 {_format_gb(used_gb)}{reset_suffix}'
        else:
            text = f'已用满（已暂停代理）{reset_suffix}'
        if reset_day is not None:
            notice = f'本月流量已用满，已暂停代理；将在每月 {reset_day} 日自动重置，或联系客服加购流量包。'
        else:
            notice = '本月流量已用满，已暂停代理；等待下个周期自动重置，或联系客服加购流量包。'
        return {
            'present': True,
            'status': 'quota_exceeded',
            'tone': 'danger',
            'text': text,
            'notice': notice,
            'reset_day': reset_day,
        }

    if used_gb is not None and limit_gb is not None and limit_gb > 0:
        ratio = used_gb / limit_gb
        used_str = _format_gb(used_gb)
        limit_str = _format_gb(limit_gb)
        text = f'已用 {used_str} / {limit_str}{reset_suffix}'
        if ratio >= 0.9 or status_raw in ('warning', 'near_limit'):
            pct = int(round(ratio * 100))
            return {
                'present': True,
                'status': 'warn',
                'tone': 'warn',
                'text': text,
                'notice': f'本月流量已使用 {pct}%（{used_str} / {limit_str}），接近上限；如需加购流量包请联系客服。',
                'reset_day': reset_day,
            }
        return {
            'present': True,
            'status': 'ok',
            'tone': 'ok',
            'text': text,
            'notice': '',
            'reset_day': reset_day,
        }

    if used_gb is not None:
        return {
            'present': True,
            'status': 'ok',
            'tone': 'ok',
            'text': f'已用 {_format_gb(used_gb)}{reset_suffix}',
            'notice': '',
            'reset_day': reset_day,
        }

    if limit_gb is not None and limit_gb > 0:
        return {
            'present': True,
            'status': 'ok',
            'tone': 'ok',
            'text': f'配额 {_format_gb(limit_gb)}{reset_suffix}',
            'notice': '',
            'reset_day': reset_day,
        }

    if reset_day is not None:
        return {
            'present': True,
            'status': 'ok',
            'tone': 'neutral',
            'text': f'每月 {reset_day} 日重置',
            'notice': '',
            'reset_day': reset_day,
        }

    return {
        'present': False,
        'status': 'unknown',
        'tone': 'neutral',
        'text': '暂无用量数据',
        'notice': '',
        'reset_day': None,
    }


def format_env_summary(egress_item: Mapping | None, clock_result: Mapping | None = None) -> dict:
    """Format auto-matched isolated browser timezone, locale, and clock check summary."""
    import clock_sync

    tz_val: str | None = None
    locale_val: str | None = None

    if isinstance(egress_item, Mapping):
        try:
            tz_val = clock_sync.resolve_egress_timezone(egress_item)
        except Exception:
            tz_val = None
        if not tz_val and egress_item.get('exit_timezone'):
            try:
                tz_val = clock_sync.validate_iana_timezone(str(egress_item.get('exit_timezone')))
            except Exception:
                tz_val = None

        locale_resolver = getattr(clock_sync, 'resolve_egress_locale', None)
        if callable(locale_resolver):
            try:
                locale_val = _validate_locale_tag(locale_resolver(egress_item))
            except Exception:
                locale_val = None
        if not locale_val:
            for key in ('locale', 'exit_locale'):
                cand = _validate_locale_tag(egress_item.get(key))
                if cand:
                    locale_val = cand
                    break

    if not locale_val and tz_val:
        locale_val = _TZ_LOCALE_FALLBACK.get(tz_val)

    if not isinstance(clock_result, Mapping):
        clock_status = 'pending'
        clock_text = '时钟待检测'
        tone = 'neutral'
    elif not clock_result.get('ok'):
        clock_status = 'unavailable'
        clock_text = '时钟检测未完成'
        tone = 'neutral'
    elif clock_result.get('skewed'):
        abs_skew = _finite_nonneg_float(clock_result.get('abs_skew_sec'))
        if abs_skew is None:
            raw_skew = _finite_nonneg_float(
                abs(float(clock_result['skew_sec']))
                if isinstance(clock_result.get('skew_sec'), (int, float))
                and not isinstance(clock_result.get('skew_sec'), bool)
                else None
            )
            abs_skew = raw_skew
        if abs_skew is not None:
            try:
                dur = clock_sync.format_skew_duration(abs_skew)
            except Exception:
                dur = f'{int(round(abs_skew))} 秒'
            clock_text = f'已偏差 {dur}'
        else:
            clock_text = '已偏差'
        clock_status = 'skewed'
        tone = 'warn'
    else:
        clock_status = 'ok'
        clock_text = '时钟正常'
        tone = 'ok'

    parts = [
        f'出口时区：{tz_val or "自动匹配"}',
        f'语言：{locale_val or "自动匹配"}',
        clock_text,
    ]
    return {
        'timezone': tz_val,
        'locale': locale_val,
        'clock_status': clock_status,
        'clock_text': clock_text,
        'tone': tone,
        'text': ' · '.join(parts),
    }


def format_clock_skew_banner(clock_result: Mapping | None) -> str:
    """Build clock drift banner text noting isolated browser env auto-matching."""
    base = ''
    if isinstance(clock_result, Mapping):
        base = str(clock_result.get('detail') or '').strip()
    if not base:
        base = '检测到本机时间偏差较大，可能导致登录或验证失败。'
    note = '专属浏览器时区与语言已自动匹配出口 VPS，不会修改本机系统时区。'
    if '不会修改本机系统时区' not in base:
        return f'{base} {note}'
    return base


def _extract_state_quota(state: Mapping | None) -> Mapping | None:
    if not isinstance(state, Mapping):
        return None
    direct = state.get('quota')
    if isinstance(direct, Mapping):
        return direct
    bundle = state.get('bundle')
    if isinstance(bundle, Mapping) and isinstance(bundle.get('quota'), Mapping):
        return bundle.get('quota')
    return None


def _extract_state_egress_item(state: Mapping | None) -> dict | None:
    if not isinstance(state, Mapping):
        return None
    item: dict = {}
    if state.get('exit_timezone'):
        item['timezone'] = state['exit_timezone']
    loc_val = state.get('egress_locale') or state.get('exit_locale')
    if loc_val:
        item['locale'] = loc_val
    if state.get('default_egress_id'):
        item['id'] = state['default_egress_id']
    bundle = state.get('bundle')
    if isinstance(bundle, Mapping) and isinstance(bundle.get('egresses'), list):
        default_id = str(bundle.get('default_egress_id') or state.get('default_egress_id') or '').strip().lower()
        match = None
        for entry in bundle['egresses']:
            if isinstance(entry, Mapping):
                if default_id and str(entry.get('id') or '').strip().lower() == default_id:
                    match = entry
                    break
                if match is None:
                    match = entry
        if match:
            merged = dict(match)
            for k, v in item.items():
                merged.setdefault(k, v)
            return merged
    return item or None


def _clock_check_worker(out_q: queue.SimpleQueue) -> None:
    """Module-level worker so no Tk widget or variable is ever captured by a background thread."""
    try:
        import clock_sync
        res = clock_sync.check_clock_skew()
    except Exception:
        res = {'ok': False, 'skewed': False}
    out_q.put(res)


def _clock_sync_worker(out_q: queue.SimpleQueue) -> None:
    """Module-level worker so no Tk widget or variable is ever captured by a background thread."""
    try:
        import clock_sync
        res = clock_sync.sync_system_clock()
    except Exception as exc:
        res = {'ok': False, 'detail': str(exc)}
    out_q.put(res)


def run_egress_browser_shortcut(line_id: str, *, home: Path | None = None) -> int:
    """Entry point for Desktop/Menu 'AURELIS 专属浏览器' shortcuts on Windows and Linux."""
    res = es.open_egress_browser(line_id, home=home)
    if res.get('ok'):
        return 0
    try:
        import tkinter as tk
        from tkinter import messagebox
        import ui_theme
        ui_theme.enable_dpi_awareness()
        root = tk.Tk()
        root.withdraw()
        messagebox.showwarning('AURELIS 专属浏览器', res.get('detail') or '无法启动专属浏览器。', parent=root)
        root.destroy()
    except Exception:
        pass
    return 1


def run_egress_ensure_shortcut(line_id: str, *, home: Path | None = None) -> int:
    """Silent login-autostart entry point: ensure managed core is running and system proxy is safe."""
    res = es.ensure_egress_running(line_id, home=home)
    return 0 if res.get('ok') else 1


def open_egress_dialog(
    parent,
    line_id: str,
    route: str | None,
    *,
    initial_key: str | None = None,
    saved_key_getter=None,
    archive_path: Path | None = None,
    home: Path | None = None,
    desktop_dir: Path | None = None,
    menu_dir: Path | None = None,
    auto_setup_egress_only: bool = False,
):
    """Open the unified one-stop fixed-egress & isolated-browser setup window."""
    import tkinter as tk
    from tkinter import messagebox, simpledialog, ttk
    import webbrowser
    import ui_theme

    ui_theme.enable_dpi_awareness()
    P = ui_theme.PALETTE

    home = home or Path.home()
    dialog = tk.Toplevel(parent)
    dialog.title(f'AURELIS 固定出口与专属浏览器 · {line_id}')
    dialog.resizable(False, False)
    ui_theme.apply_window_chrome(dialog)

    status_badge_var = tk.StringVar(value='● 检测中')
    header, status_pill = ui_theme.build_header(
        dialog,
        product='固定出口与专属浏览器',
        badge=line_id,
        badge_tone='gold',
        status_var=status_badge_var,
        status_tone='neutral',
    )
    header.pack(fill='x')

    body = tk.Frame(dialog, bg=P['bg'], padx=ui_theme.px(dialog, 16), pady=ui_theme.px(dialog, 10))
    body.pack(fill='both', expand=True)

    # --- Section 1: Compact 2x2 live telemetry card ---
    tele_outer, tele = ui_theme.make_card(body, padx=ui_theme.px(dialog, 10), pady=ui_theme.px(dialog, 10))
    tele_outer.pack(fill='x')

    engine_meta_var = tk.StringVar(value='代理引擎')
    engine_val_var = tk.StringVar(value='尚未配置')
    ip_meta_var = tk.StringVar(value='预期出口 IPv4 · 专属 VPS')
    ip_val_var = tk.StringVar(value='—')
    port_meta_var = tk.StringVar(value='专属浏览器端口 · 本地隔离')
    port_val_var = tk.StringVar(value='—')
    browser_meta_var = tk.StringVar(value='隔离浏览器')
    browser_val_var = tk.StringVar(value='检测中…')

    metrics_grid = tk.Frame(tele, bg=P['surface'])
    metrics_grid.pack(fill='x')
    metrics_grid.columnconfigure(0, weight=1, uniform='metric')
    metrics_grid.columnconfigure(1, weight=1, uniform='metric')

    def _make_metric_tile(row: int, col: int, meta_var, val_var, *, mono: bool = False):
        tile_outer = tk.Frame(metrics_grid, bg=P['line'], bd=0)
        tile_outer.grid(
            row=row,
            column=col,
            sticky='nsew',
            padx=(0 if col == 0 else ui_theme.px(dialog, 8), 0),
            pady=(0 if row == 0 else ui_theme.px(dialog, 7), 0),
        )
        tile = tk.Frame(tile_outer, bg=P['surface_2'], padx=ui_theme.px(dialog, 10), pady=ui_theme.px(dialog, 7))
        tile.pack(fill='both', expand=True, padx=1, pady=1)
        meta_lbl = tk.Label(tile, textvariable=meta_var, font=ui_theme.font(8), bg=P['surface_2'], fg=P['ink_dim'], anchor='w')
        meta_lbl.pack(fill='x')
        val_lbl = tk.Label(
            tile,
            textvariable=val_var,
            font=ui_theme.font(10, 'bold', mono=mono),
            bg=P['surface_2'],
            fg=P['code_ink'] if mono else P['ink'],
            anchor='w',
        )
        val_lbl.pack(fill='x', pady=(2, 0))
        return val_lbl, meta_lbl

    _make_metric_tile(0, 0, engine_meta_var, engine_val_var)
    _make_metric_tile(0, 1, ip_meta_var, ip_val_var, mono=True)
    _make_metric_tile(1, 0, port_meta_var, port_val_var, mono=True)
    browser_val_lbl, browser_meta_lbl = _make_metric_tile(1, 1, browser_meta_var, browser_val_var)

    # Compact quota & isolated browser environment summary strip
    tk.Frame(tele, bg=P['bg_2'], height=1).pack(fill='x', pady=(ui_theme.px(dialog, 8), ui_theme.px(dialog, 6)))
    summary_strip = tk.Frame(tele, bg=P['surface'])
    summary_strip.pack(fill='x')

    quota_row = tk.Frame(summary_strip, bg=P['surface'])
    quota_row.pack(fill='x')
    tk.Label(quota_row, text='月度流量配额', font=ui_theme.font(8), bg=P['surface'], fg=P['ink_dim']).pack(side='left')
    quota_val_var = tk.StringVar(value='暂无用量数据')
    quota_val_lbl = tk.Label(
        quota_row,
        textvariable=quota_val_var,
        font=ui_theme.font(8, 'bold'),
        bg=P['surface'],
        fg=P['ink_sub'],
        anchor='e',
    )
    quota_val_lbl.pack(side='right')

    env_row = tk.Frame(summary_strip, bg=P['surface'])
    env_row.pack(fill='x', pady=(ui_theme.px(dialog, 3), 0))
    tk.Label(env_row, text='专属浏览器环境', font=ui_theme.font(8), bg=P['surface'], fg=P['ink_dim']).pack(side='left')
    env_val_var = tk.StringVar(value='出口时区：自动匹配 · 语言：自动匹配 · 时钟待检测')
    env_val_lbl = tk.Label(
        env_row,
        textvariable=env_val_var,
        font=ui_theme.font(8),
        bg=P['surface'],
        fg=P['ink_sub'],
        anchor='e',
    )
    env_val_lbl.pack(side='right')

    # Conditional quota notice banner (kept distinct from conflict/clock banner)
    quota_notice_var = tk.StringVar(value='')
    quota_banner_outer = tk.Frame(body, bg=P['danger_line'], bd=0)
    quota_banner_inner = tk.Frame(quota_banner_outer, bg=P['danger_bg'])
    quota_banner_inner.pack(fill='x', padx=1, pady=1)
    quota_banner_bar = tk.Frame(quota_banner_inner, bg=P['danger'], width=3)
    quota_banner_bar.pack(side='left', fill='y')
    quota_banner_lbl = tk.Label(
        quota_banner_inner,
        textvariable=quota_notice_var,
        font=ui_theme.font(8),
        bg=P['danger_bg'],
        fg=P['danger'],
        justify='left',
        anchor='w',
        wraplength=ui_theme.px(dialog, 580),
        padx=ui_theme.px(dialog, 9),
        pady=ui_theme.px(dialog, 6),
    )
    quota_banner_lbl.pack(side='left', fill='x', expand=True)
    quota_banner_shown = [False]

    # Conditional conflict / clock drift notice banner (hidden cleanly when empty)
    conflict_var = tk.StringVar(value='')
    conflict_outer = tk.Frame(body, bg=P['warn_line'], bd=0)
    conflict_inner = tk.Frame(conflict_outer, bg=P['warn_bg'])
    conflict_inner.pack(fill='x', padx=1, pady=1)
    tk.Frame(conflict_inner, bg=P['warn_dot'], width=3).pack(side='left', fill='y')
    conflict_lbl = tk.Label(
        conflict_inner,
        textvariable=conflict_var,
        font=ui_theme.font(8),
        bg=P['warn_bg'],
        fg=P['warn'],
        justify='left',
        anchor='w',
        wraplength=ui_theme.px(dialog, 580),
        padx=ui_theme.px(dialog, 9),
        pady=ui_theme.px(dialog, 6),
    )
    conflict_lbl.pack(side='left', fill='x', expand=True)
    conflict_shown = [False]
    clock_btn_holder: list = []

    def _on_sync_clock():
        if clock_btn_holder:
            clock_btn_holder[0].configure(state='disabled', text='正在校准…')
        sync_q: queue.SimpleQueue = queue.SimpleQueue()

        def poll_sync():
            try:
                if not dialog.winfo_exists():
                    return
            except tk.TclError:
                return
            if sync_q.empty():
                dialog.after(120, poll_sync)
                return
            res = sync_q.get_nowait()
            if res.get('ok'):
                if clock_btn_holder:
                    clock_btn_holder[0].pack_forget()
                latest_clock_result[0] = res.get('after') or {'ok': True, 'skewed': False}
                set_conflict('')
                refresh_env_summary()
                set_feedback(res.get('detail') or '系统时间已自动校准。', 'ok')
            else:
                if clock_btn_holder:
                    clock_btn_holder[0].configure(state='normal', text='一键校准系统时间')
                set_feedback(res.get('detail') or '自动校准未生效。', 'warn')

        threading.Thread(target=_clock_sync_worker, args=(sync_q,), daemon=True).start()
        dialog.after(120, poll_sync)

    clock_sync_btn = ui_theme.make_ttk_button(conflict_inner, '一键校准系统时间', _on_sync_clock, variant='secondary', compact=True)
    clock_btn_holder.append(clock_sync_btn)

    def _refit_dialog_height():
        try:
            dialog.update_idletasks()
            cur_w = dialog.winfo_width()
            cur_h = dialog.winfo_height()
            req_w = max(cur_w, dialog.winfo_reqwidth())
            max_h = max(480, dialog.winfo_screenheight() - ui_theme.px(dialog, 72))
            req_h = min(max(cur_h, dialog.winfo_reqheight()), max_h)
            if req_h > cur_h or req_w > cur_w:
                if dialog.winfo_ismapped():
                    sw = dialog.winfo_screenwidth()
                    sh = dialog.winfo_screenheight()
                    x = dialog.winfo_x()
                    y = dialog.winfo_y()
                    max_x = max(16, sw - req_w - 16)
                    max_y = max(16, sh - req_h - ui_theme.px(dialog, 48))
                    if x > max_x or y > max_y or x < 0 or y < 0:
                        new_x = max(16, min(x, max_x))
                        new_y = max(16, min(y, max_y))
                        dialog.geometry(f'{req_w}x{req_h}+{new_x}+{new_y}')
                        return
                dialog.geometry(f'{req_w}x{req_h}')
        except Exception:
            pass

    def set_quota_banner(text: str, tone: str = 'danger'):
        if tone == 'warn':
            edge, bg, bar, fg = P['warn_line'], P['warn_bg'], P['warn_dot'], P['warn']
        else:
            edge, bg, bar, fg = P['danger_line'], P['danger_bg'], P['danger'], P['danger']
        quota_banner_outer.configure(bg=edge)
        quota_banner_inner.configure(bg=bg)
        quota_banner_bar.configure(bg=bar)
        quota_banner_lbl.configure(bg=bg, fg=fg)
        quota_notice_var.set(text)
        if text and not quota_banner_shown[0]:
            quota_banner_outer.pack(fill='x', pady=(ui_theme.px(dialog, 8), 0), after=tele_outer)
            quota_banner_shown[0] = True
        elif not text and quota_banner_shown[0]:
            quota_banner_outer.pack_forget()
            quota_banner_shown[0] = False
        _refit_dialog_height()

    def set_conflict(text: str, *, show_clock_btn: bool = False):
        conflict_var.set(text)
        if show_clock_btn:
            if clock_sync_btn.winfo_manager() != 'pack':
                clock_sync_btn.pack(side='right', padx=(0, ui_theme.px(dialog, 8)), pady=ui_theme.px(dialog, 4))
        else:
            if clock_sync_btn.winfo_manager() == 'pack':
                clock_sync_btn.pack_forget()
        if text and not conflict_shown[0]:
            anchor = quota_banner_outer if quota_banner_shown[0] else tele_outer
            conflict_outer.pack(fill='x', pady=(ui_theme.px(dialog, 8), 0), after=anchor)
            conflict_shown[0] = True
        elif not text and conflict_shown[0]:
            conflict_outer.pack_forget()
            conflict_shown[0] = False
        _refit_dialog_height()

    # --- Section 2: Connection configuration card ---
    cfg_outer, cfg = ui_theme.make_card(body, padx=ui_theme.px(dialog, 14), pady=ui_theme.px(dialog, 10))
    cfg_outer.pack(fill='x', pady=(ui_theme.px(dialog, 8), 0))

    cfg_head = tk.Frame(cfg, bg=P['surface'])
    cfg_head.pack(fill='x', pady=(0, ui_theme.px(dialog, 6)))
    tk.Label(cfg_head, text='连接配置', font=ui_theme.font(9, 'bold'), bg=P['surface'], fg=P['ink']).pack(side='left')
    tk.Label(
        cfg_head,
        text='仅需 AURELIS Key，自动匹配出口时区与语言，打开即可添加账号',
        font=ui_theme.font(8),
        bg=P['surface'],
        fg=P['ink_dim'],
    ).pack(side='right')

    form = tk.Frame(cfg, bg=P['surface'])
    form.pack(fill='x')
    form.columnconfigure(1, weight=1)

    existing_state = es.load_egress_state(line_id, home=home) or {}
    client_labels = {
        core.MANAGED_CORE_ID: '内置受管 Mihomo 内核（推荐 · 免装第三方、不冲突）',
        ec.CLASH_VERGE_ID: 'Clash Verge Rev（导入外部客户端）',
        ec.FLCLASH_ID: 'FlClash（导入外部客户端）',
    }
    label_to_client = {v: k for k, v in client_labels.items()}
    default_client = existing_state.get('client') or core.MANAGED_CORE_ID
    client_var = tk.StringVar(value=client_labels.get(default_client, client_labels[core.MANAGED_CORE_ID]))
    tk.Label(form, text='代理引擎', font=ui_theme.font(9, 'bold'), bg=P['surface'], fg=P['ink_sub']).grid(
        row=0, column=0, sticky='w', pady=3,
    )
    client_box = ttk.Combobox(
        form,
        state='readonly',
        textvariable=client_var,
        values=list(client_labels.values()),
        style='Aurelis.TCombobox',
        width=48,
    )
    client_box.grid(row=0, column=1, sticky='ew', padx=(ui_theme.px(dialog, 12), 0), pady=3)

    mode_labels = {
        'isolated-browser': '隔离专属浏览器（推荐，不扰动日常上网）',
        'system-proxy': '系统代理规则分流（接管日常浏览器）',
        'tun': 'TUN 虚拟网卡全机规则分流（需管理员授权）',
    }
    mode_short = {
        'isolated-browser': '隔离专属浏览器',
        'system-proxy': '系统代理规则分流',
        'tun': 'TUN 全机规则分流',
    }
    label_to_mode = {v: k for k, v in mode_labels.items()}
    default_mode = existing_state.get('mode') or ('system-proxy' if auto_setup_egress_only else 'isolated-browser')
    mode_var = tk.StringVar(value=mode_labels.get(default_mode, mode_labels['isolated-browser']))
    tk.Label(form, text='接管方式', font=ui_theme.font(9, 'bold'), bg=P['surface'], fg=P['ink_sub']).grid(
        row=1, column=0, sticky='w', pady=3,
    )
    mode_box = ttk.Combobox(
        form,
        state='readonly',
        textvariable=mode_var,
        values=list(mode_labels.values()),
        style='Aurelis.TCombobox',
        width=48,
    )
    mode_box.grid(row=1, column=1, sticky='ew', padx=(ui_theme.px(dialog, 12), 0), pady=3)

    tk.Frame(cfg, bg=P['bg_2'], height=1).pack(fill='x', pady=(ui_theme.px(dialog, 7), ui_theme.px(dialog, 6)))

    autostart_meta = (existing_state.get('client_manifest') or {}).get('autostart') or {}
    autostart_var = tk.BooleanVar(value=not bool(autostart_meta.get('disabled_by_user', False)))
    ttk.Checkbutton(
        cfg,
        text='开机自动保持固定出口（推荐 · 系统代理模式下若安全软件提示自启拦截，选择允许即可）',
        variable=autostart_var,
        style='Aurelis.TCheckbutton',
    ).pack(anchor='w', pady=(0, ui_theme.px(dialog, 4)))

    # Collapsed optional chained front proxy section
    use_chain = tk.BooleanVar(value=bool(existing_state.get('chained', False)))
    chain_frame = tk.Frame(cfg, bg=P['surface'])
    chain_var = tk.StringVar()

    def toggle_chain():
        if use_chain.get():
            local_ports = ec.detect_existing_local_proxies()
            if local_ports and not chain_var.get().strip():
                chain_var.set(f'http://127.0.0.1:{local_ports[0]}')
            chain_frame.pack(fill='x', pady=(ui_theme.px(dialog, 5), 0))
        else:
            chain_frame.pack_forget()
        _refit_dialog_height()

    ttk.Checkbutton(
        cfg,
        text='高级：通过本机已有梯子前置中转，再落地到专属固定 IP VPS（默认直连，通常无需勾选）',
        variable=use_chain,
        command=toggle_chain,
        style='Aurelis.TCheckbutton',
    ).pack(anchor='w')

    tk.Label(
        chain_frame,
        text='前置代理地址（如 http://127.0.0.1:7890 或 socks5://...）',
        font=ui_theme.font(8),
        bg=P['surface'],
        fg=P['ink_dim'],
    ).pack(anchor='w')
    ttk.Entry(chain_frame, textvariable=chain_var, style='Aurelis.TEntry', width=54).pack(fill='x', pady=(3, 0))

    # --- Section 3: Primary CTA Row + Structured Quick Tools ---
    hero = tk.Frame(body, bg=P['bg'])
    hero.pack(fill='x', pady=(ui_theme.px(dialog, 10), 0))
    hero.columnconfigure(0, weight=1, uniform='hero')
    hero.columnconfigure(1, weight=1, uniform='hero')

    tools_outer, tools = ui_theme.make_card(body, padx=ui_theme.px(dialog, 12), pady=ui_theme.px(dialog, 10))
    tools_outer.pack(fill='x', pady=(ui_theme.px(dialog, 8), 0))
    tk.Label(
        tools,
        text='快捷控制与多端接入',
        font=ui_theme.font(8, 'bold'),
        bg=P['surface'],
        fg=P['ink_dim'],
    ).pack(anchor='w', pady=(0, ui_theme.px(dialog, 6)))

    tools_grid = tk.Frame(tools, bg=P['surface'])
    tools_grid.pack(fill='x')
    for col in range(3):
        tools_grid.columnconfigure(col, weight=1, uniform='tool')

    # --- Section 4: Compact Footer Status + Utility Bar ---
    tk.Frame(dialog, bg=P['line'], height=1).pack(fill='x')
    footer = tk.Frame(dialog, bg=P['surface'], padx=ui_theme.px(dialog, 16), pady=ui_theme.px(dialog, 9))
    footer.pack(fill='x')

    feedback = tk.StringVar(value='就绪 · 点 1 下即可开通云环境，随后在专属浏览器中直接添加账号。')
    feedback_lbl = tk.Label(
        footer,
        textvariable=feedback,
        font=ui_theme.font(8),
        bg=P['surface'],
        fg=P['ink_sub'],
        justify='left',
        anchor='w',
        wraplength=ui_theme.px(dialog, 600),
    )
    feedback_lbl.pack(fill='x', pady=(0, ui_theme.px(dialog, 7)))

    footer_bar = tk.Frame(footer, bg=P['surface'])
    footer_bar.pack(fill='x', pady=(ui_theme.px(dialog, 8), ui_theme.px(dialog, 6)))

    def set_feedback(msg: str, tone: str = 'sub'):
        color_map = {
            'sub': P['ink_sub'],
            'busy': P['accent_hover'],
            'ok': P['ok'],
            'warn': P['warn'],
            'error': P['danger'],
        }
        feedback_lbl.configure(fg=color_map.get(tone, P['ink_sub']))
        feedback.set(msg)
        _refit_dialog_height()

    events: queue.Queue = queue.Queue()
    sticky_port_q: queue.SimpleQueue = queue.SimpleQueue()
    busy = False
    cached_key = [initial_key]
    latest_quota = [None]
    latest_egress_item = [None]
    latest_clock_result = [None]

    def _tone_fg(tone: str) -> str:
        return {
            'ok': P['ok'],
            'warn': P['warn'],
            'danger': P['danger'],
        }.get(tone, P['ink_sub'])

    def refresh_env_summary(state: Mapping | None = None):
        item = latest_egress_item[0]
        if item is None:
            src_state = state if state is not None else es.load_egress_state(line_id, home=home)
            item = _extract_state_egress_item(src_state)
        env_info = format_env_summary(item, latest_clock_result[0])
        env_val_var.set(env_info['text'])
        env_val_lbl.configure(fg=_tone_fg(env_info['tone']))

    def refresh_quota_summary(state: Mapping | None = None):
        quota_src = latest_quota[0]
        if quota_src is None:
            src_state = state if state is not None else es.load_egress_state(line_id, home=home)
            quota_src = _extract_state_quota(src_state)
        q_info = format_quota_badge(quota_src)
        quota_val_var.set(q_info['text'])
        quota_val_lbl.configure(fg=_tone_fg(q_info['tone']))
        if q_info['notice']:
            set_quota_banner(q_info['notice'], tone='danger' if q_info['tone'] == 'danger' else 'warn')
        else:
            set_quota_banner('')
        return q_info

    def refresh_status():
        state = es.load_egress_state(line_id, home=home)
        q_info = refresh_quota_summary(state)
        refresh_env_summary(state)
        if state:
            live = es.egress_status(line_id, home=home)
            eng_label = es.ENGINE_LABELS.get(state['client'], state['client'])
            running = bool(live.get('running'))
            ver = f' · {live["version"]}' if live.get('version') else ''
            engine_meta_var.set(f'代理引擎 · {mode_short.get(state["mode"], state["mode"])}')
            engine_val_var.set(f'{eng_label}{ver}')
            ip_meta_var.set('预期出口 IPv4 · 专属固定 VPS')
            ip_val_var.set(str(state.get('expected_ipv4') or '—'))
            port_meta_var.set('专属浏览器端口 · 本地隔离代理')
            port_val_var.set(f'127.0.0.1:{state["browser_port"]}')
            if q_info['status'] == 'quota_exceeded':
                status_badge_var.set('● 流量已满')
                if status_pill:
                    ui_theme.set_pill_tone(*status_pill, 'danger')
                b_toggle.configure(text='启动固定出口' if not running else '停止固定出口')
            elif q_info['status'] in ('expired', 'suspended', 'revoked'):
                badge_map = {'expired': '● 已到期', 'suspended': '● 已暂停', 'revoked': '● 已撤销'}
                status_badge_var.set(badge_map[q_info['status']])
                if status_pill:
                    ui_theme.set_pill_tone(*status_pill, 'danger')
                b_toggle.configure(text='启动固定出口' if not running else '停止固定出口')
            elif running:
                status_badge_var.set('● 运行中')
                if status_pill:
                    ui_theme.set_pill_tone(*status_pill, 'ok')
                b_toggle.configure(text='停止固定出口')
            else:
                status_badge_var.set('● 未启动')
                if status_pill:
                    ui_theme.set_pill_tone(*status_pill, 'warn')
                b_toggle.configure(text='启动固定出口')
        else:
            has_core = core.detect_mihomo_binary(home) is not None
            engine_meta_var.set('代理引擎 · 已检测内核' if has_core else '代理引擎 · 受管内核')
            engine_val_var.set('尚未配置')
            ip_meta_var.set('预期出口 IPv4 · 配置后自动分配')
            ip_val_var.set('待分配')
            port_meta_var.set('专属浏览器端口 · 配置后生成')
            port_val_var.set('未分配')
            status_badge_var.set('● 未配置')
            if status_pill:
                ui_theme.set_pill_tone(*status_pill, 'neutral')
            b_toggle.configure(text='启/停固定出口')

        detected_browser = eb.detect_browser(home)
        if detected_browser:
            browser_meta_var.set(f'隔离浏览器 · {detected_browser.family} 隔离模式')
            browser_val_var.set(detected_browser.label)
            browser_val_lbl.configure(fg=P['ink'])
            browser_meta_lbl.configure(fg=P['ok'])
        else:
            browser_meta_var.set('隔离浏览器 · 点击下方按钮安装')
            browser_val_var.set('未检测到浏览器')
            browser_val_lbl.configure(fg=P['warn'])
            browser_meta_lbl.configure(fg=P['ink_dim'])

        ignore_ports = {int(state['mixed_port']), int(state['browser_port'])} if state else set()
        conflict = core.detect_system_proxy_conflict(ignore_ports=ignore_ports)
        tun_services = core.detect_tun_proxy_services()
        tun_labels = '、'.join(s['label'] for s in tun_services)
        if conflict and tun_services:
            set_conflict(
                f'检测到 {conflict["app_label"]} 正在接管系统代理（{conflict["proxy_server"]}），'
                f'且后台 TUN 服务（{tun_labels}）仍在运行；一键配置时可自动停用并转为手动启动。'
            )
        elif conflict:
            set_conflict(
                f'检测到 {conflict["app_label"]} 正在接管系统代理（{conflict["proxy_server"]}），'
                '推荐保持「隔离专属浏览器」以免冲突。'
            )
        elif tun_services:
            set_conflict(
                f'检测到后台 TUN 系统服务（{tun_labels}）仍在运行，可能会拦截命令行/底层流量；'
                '配置系统代理时可按需一次性授权停用。'
            )
        else:
            set_conflict('')

    def set_busy(flag: bool):
        nonlocal busy
        busy = flag
        state = 'disabled' if flag else 'normal'
        for btn in buttons:
            btn.configure(state=state)

    def resolve_key() -> str | None:
        if cached_key[0]:
            return cached_key[0]
        if saved_key_getter is not None:
            try:
                found = saved_key_getter()
                if found:
                    cached_key[0] = found
                    return found
            except Exception:
                pass
        key = simpledialog.askstring(
            '输入 AURELIS Key',
            f'请输入 {line_id} 的 AURELIS Key（仅用于拉取分配给你的专属 VPS 配置）：',
            show='●',
            parent=dialog,
        )
        if key and key.strip():
            cached_key[0] = key.strip()
            return cached_key[0]
        return None

    def run_bg(task_name: str, fn):
        if busy:
            return
        set_busy(True)
        set_feedback(f'正在{task_name}…', 'busy')

        def work():
            try:
                events.put((True, fn()))
            except SetupError as exc:
                events.put((False, f'操作未完成（{exc.code}）。请确认 Key 有效且该专线已分配固定出口 VPS。'))
            except Exception as exc:
                events.put((False, f'操作失败：{exc}'))

        def poll():
            try:
                if not dialog.winfo_exists():
                    return
            except tk.TclError:
                return
            try:
                ok, payload = events.get_nowait()
            except queue.Empty:
                try:
                    dialog.after(80, poll)
                except tk.TclError:
                    return
                return
            set_busy(False)
            refresh_status()
            while not sticky_port_q.empty():
                try:
                    _schedule_sticky_check(sticky_port_q.get_nowait())
                except queue.Empty:
                    break
            if not ok:
                set_feedback(str(payload), 'error')
                return
            set_feedback(str(payload), 'ok')

        threading.Thread(target=work, daemon=True).start()
        dialog.after(80, poll)

    def _schedule_sticky_check(mixed_port: int):
        expected_srv = f'127.0.0.1:{int(mixed_port)}'

        def trigger():
            try:
                if not dialog.winfo_exists():
                    return
            except tk.TclError:
                return
            sticky_q: queue.SimpleQueue = queue.SimpleQueue()

            def check_worker():
                try:
                    res = core.verify_system_proxy_sticky(expected_srv, delay=0.0)
                except Exception:
                    res = {'hijacked': False}
                sticky_q.put(res)

            def poll_sticky():
                try:
                    if not dialog.winfo_exists():
                        return
                except tk.TclError:
                    return
                if sticky_q.empty():
                    try:
                        dialog.after(120, poll_sticky)
                    except tk.TclError:
                        return
                    return
                res = sticky_q.get_nowait()
                if isinstance(res, Mapping) and res.get('hijacked'):
                    detail = res.get('detail') or '系统代理已被其他软件改回。'
                    set_feedback(detail, 'warn')
                    set_conflict(detail)
                    messagebox.showwarning('固定出口系统代理被抢占', detail, parent=dialog)

            threading.Thread(target=check_worker, daemon=True).start()
            dialog.after(120, poll_sticky)

        dialog.after(5000, trigger)

    def do_setup(*, open_browser_after: bool = True):
        if not route:
            set_feedback('当前为个人按量入口，暂未绑定专线固定出口。请使用对应专线 Key。', 'warn')
            return
        key = resolve_key()
        if not key:
            set_feedback('已取消：未输入 AURELIS Key。', 'warn')
            return
        chosen_client = label_to_client.get(client_var.get(), core.MANAGED_CORE_ID)
        chosen_mode = label_to_mode.get(mode_var.get(), 'isolated-browser')
        chain = chain_var.get().strip() if use_chain.get() else None
        want_autostart = bool(autostart_var.get())
        conflict_to_release = None
        tun_to_disable: list[dict] = []

        if chosen_client == core.MANAGED_CORE_ID and chosen_mode == 'system-proxy':
            cur_state = es.load_egress_state(line_id, home=home)
            ignore_ports = {int(cur_state['mixed_port']), int(cur_state['browser_port'])} if cur_state else set()
            conflict = core.detect_system_proxy_conflict(ignore_ports=ignore_ports)
            tun_services = core.detect_tun_proxy_services()
            tun_labels = '、'.join(s['label'] for s in tun_services)
            if conflict:
                tun_line = (
                    f'\n（同时检测到后台 TUN 服务 {tun_labels}，选择「是」将弹一次管理员授权停用并改为手动启动）'
                    if tun_services else ''
                )
                choice = messagebox.askyesnocancel(
                    '检测到已有系统代理',
                    f'检测到 {conflict["app_label"]}（{conflict["proxy_server"]}）正在接管系统代理。{tun_line}\n\n'
                    '· 选择「是」：自动关闭原代理（含托盘驻留）并停用其自启后，由 AURELIS 接管并开机常驻\n'
                    '· 选择「否」：保持原代理不动，改用「隔离专属浏览器」模式（推荐）\n'
                    '· 选择「取消」：暂不更改',
                    parent=dialog,
                )
                if choice is None:
                    return
                if choice is False:
                    chosen_mode = 'isolated-browser'
                    mode_var.set(mode_labels['isolated-browser'])
                else:
                    conflict_to_release = conflict
                    tun_to_disable = list(tun_services)
            elif tun_services:
                stop_tun = messagebox.askyesno(
                    '检测到后台 TUN 系统服务',
                    f'检测到后台 TUN 服务（{tun_labels}）仍在运行，可能会拦截不走系统代理的命令行/底层流量。\n\n'
                    '是否触发一次管理员授权（UAC），将其停止并改为手动启动？（清理固定出口时可选择恢复）\n\n'
                    '选择「否」将跳过此步并继续配置 AURELIS。',
                    parent=dialog,
                )
                if stop_tun:
                    tun_to_disable = list(tun_services)

        def work():
            disabled_autostarts = []
            disabled_tun = []
            tun_note = ''
            if conflict_to_release is not None:
                rel = core.gracefully_release_proxy_conflict(
                    conflict_to_release,
                    allow_terminate=True,
                    disable_autostart=True,
                )
                if not rel.get('released'):
                    return rel.get('detail') or '原有代理尚未退出，已取消接管系统代理。'
                disabled_autostarts = list(rel.get('disabled_autostarts') or [])
            if tun_to_disable:
                tun_res = core.disable_tun_proxy_services(tun_to_disable)
                disabled_tun = list(tun_res.get('disabled_services') or [])
                tun_note = tun_res.get('detail') or ''
            res = es.setup_egress(
                line_id,
                route=route,
                key=key,
                client_id=chosen_client,
                mode=chosen_mode,
                chain_proxy=chain,
                auto_install_client=True,
                auto_install_browser=True,
                auto_launch_client=True,
                enable_autostart=want_autostart,
                verify_ip=False,
                archive_path=archive_path,
                home=home,
                desktop_dir=desktop_dir,
                menu_dir=menu_dir,
                disabled_conflict_autostarts=disabled_autostarts or None,
                disabled_tun_services=disabled_tun or None,
            )
            st = res['state']
            if isinstance(res.get('quota'), Mapping):
                latest_quota[0] = res['quota']
            elif isinstance(st, Mapping) and _extract_state_quota(st) is not None:
                latest_quota[0] = _extract_state_quota(st)
            elif isinstance(res.get('bundle'), Mapping) and isinstance(res['bundle'].get('quota'), Mapping):
                latest_quota[0] = res['bundle']['quota']
            eg_item = _extract_state_egress_item(st)
            if not eg_item and isinstance(res.get('bundle'), Mapping):
                eg_item = _extract_state_egress_item({'bundle': res['bundle'], 'default_egress_id': st.get('default_egress_id')})
            if eg_item:
                latest_egress_item[0] = eg_item

            q_info = format_quota_badge(latest_quota[0])
            eng_label = es.ENGINE_LABELS.get(st['client'], st['client'])
            parts = [
                f'已完成云环境配置（{eng_label} · {st["mode"]} · 预期 IP {st["expected_ipv4"]}）。'
            ]
            core_ok = True
            if res['client_install_status'] != 'installed':
                core_ok = False
                parts.append(f'尚未检测到 {eng_label}，请完成安装或改选其他代理引擎。')
            elif res.get('core_start') and not res['core_start'].get('ok'):
                core_ok = False
                parts.append(res['core_start'].get('detail') or '受管内核启动失败。')
            elif st['client'] == core.MANAGED_CORE_ID and st['mode'] == 'system-proxy':
                sticky_port_q.put(st['mixed_port'])
            if q_info['status'] == 'quota_exceeded':
                parts.append(q_info['notice'])
            elif st.get('browser'):
                if open_browser_after and core_ok:
                    try:
                        b_res = es.open_egress_browser(line_id, home=home, auto_start_proxy=False)
                        if b_res.get('ok'):
                            parts.append(f'已打开专属浏览器（{st["browser"]["label"]}），直接添加账号即可。')
                        else:
                            parts.append(b_res.get('detail') or f'专属浏览器已绑定 {st["browser"]["label"]}。')
                    except Exception as exc:
                        parts.append(f'专属浏览器已绑定 {st["browser"]["label"]}，但自动启动失败：{exc}')
                else:
                    parts.append(f'专属浏览器已绑定 {st["browser"]["label"]}。')
            elif res.get('browser_install_status') == 'opened':
                parts.append('已自动下载并打开官方浏览器安装包，请按提示完成安装后点击「打开专属浏览器」。')
            else:
                parts.append('未检测到浏览器，请点击「安装 Chrome / Chromium」。')
            if tun_note:
                parts.append(tun_note)
            return ' '.join(parts)

        run_bg('开通云环境与专属浏览器', work)

    def do_toggle_core():
        def work():
            live = es.egress_status(line_id, home=home)
            if live.get('configured') and live.get('client') == core.MANAGED_CORE_ID and live.get('running'):
                res = es.stop_egress(line_id, home=home)
            else:
                res = es.start_egress(line_id, home=home)
            return res.get('detail') or ('已启动固定出口服务。' if res.get('ok') else '操作未完成。')
        run_bg('切换固定出口服务状态', work)

    def do_open_browser():
        def work():
            res = es.open_egress_browser(line_id, home=home)
            return res.get('detail') or ('已启动专属浏览器。' if res.get('ok') else '无法启动专属浏览器。')
        run_bg('检查代理并启动专属浏览器', work)

    def do_check_ip():
        def work():
            res = es.check_egress(line_id, home=home)
            return res.get('detail') or res.get('status')
        run_bg('检测固定出口 IP', work)

    def do_install_browser():
        def work():
            proxy_port = None
            try:
                live = es.egress_status(line_id, home=home)
                raw_port = live.get('browser_port') if isinstance(live, Mapping) and live.get('running') else None
                if raw_port is not None and not isinstance(raw_port, bool) and 1 <= int(raw_port) <= 65535:
                    proxy_port = int(raw_port)
            except Exception:
                proxy_port = None
            res = eb.install_browser(home=home, proxy_port=proxy_port)
            mapping = {
                'installed': '浏览器安装完成，请重新点击「一键开通云环境并打开专属浏览器」生成隔离入口。',
                'opened': '已打开官方浏览器下载页，安装完成后回来重新检测。',
                'manual': f'请前往 {eb.CHROME_DOWNLOAD_URL} 安装浏览器。',
            }
            return mapping.get(res, '浏览器安装未完成，请重试或手动安装 Chrome / Edge / Firefox。')
        run_bg('安装浏览器', work)

    def do_open_mobile():
        url = es.load_subscription_url(line_id, home=home)
        if not url:
            set_feedback('尚未获取到手机订阅链接，请先点击「一键开通云环境并打开专属浏览器」。', 'warn')
            return
        if webbrowser.open(url):
            set_feedback('已打开手机接入与二维码页面（支持 iOS 小火箭 / FlClash / Clash / sing-box 扫码导入）。', 'ok')
        else:
            dialog.clipboard_clear()
            dialog.clipboard_append(url)
            set_feedback('无法自动打开浏览器，已将手机订阅链接复制到剪贴板。', 'ok')

    def do_copy_mobile():
        url = es.load_subscription_url(line_id, home=home)
        if not url:
            set_feedback('尚未获取到手机订阅链接，请先点击「一键开通云环境并打开专属浏览器」。', 'warn')
            return
        dialog.clipboard_clear()
        dialog.clipboard_append(url)
        set_feedback('已复制手机订阅链接（可直接粘贴到 iOS 小火箭 / FlClash / Clash / v2rayNG，或手机浏览器打开扫码）。', 'ok')

    def do_cleanup():
        if not messagebox.askyesno('清理固定出口', '将撤回 AURELIS 代理配置和专属浏览器快捷方式，保留已安装的客户端与浏览记录。继续吗？', parent=dialog):
            return
        cur_state = es.load_egress_state(line_id, home=home)
        disabled_tun = list(((cur_state or {}).get('client_manifest') or {}).get('disabled_tun_services') or [])
        restore_tun = False
        if disabled_tun:
            labels = '、'.join(str(x.get('label') or x.get('service_name')) for x in disabled_tun if isinstance(x, dict))
            restore_tun = messagebox.askyesno(
                '恢复后台 TUN 服务',
                f'检测到此前曾停用后台 TUN 服务（{labels}）。\n\n是否在本次清理时弹一次管理员授权（UAC）将其恢复？',
                parent=dialog,
            )
        def work():
            es.cleanup_egress(line_id, home=home, restore_tun_services=restore_tun)
            latest_quota[0] = None
            latest_egress_item[0] = None
            return '已清理固定出口配置并恢复原代理客户端设置。'
        run_bg('清理固定出口配置', work)

    def do_open_portal():
        webbrowser.open(f'https://aurelisapi.com/company?line={line_id}&view=setup')

    gap = ui_theme.px(dialog, 8)
    b_setup = ui_theme.make_ttk_button(hero, '一键开通云环境并打开专属浏览器', do_setup, variant='primary', hero=True)
    b_setup.grid(row=0, column=0, sticky='ew', padx=(0, gap // 2))
    b_open = ui_theme.make_ttk_button(hero, '打开 AURELIS 专属浏览器', do_open_browser, variant='accent', hero=True)
    b_open.grid(row=0, column=1, sticky='ew', padx=(gap // 2, 0))

    b_toggle = ui_theme.make_ttk_button(tools_grid, '启/停固定出口', do_toggle_core, variant='secondary', compact=True)
    b_check = ui_theme.make_ttk_button(tools_grid, '检测出口 IP', do_check_ip, variant='secondary', compact=True)
    b_browser = ui_theme.make_ttk_button(tools_grid, '安装 Chrome / Chromium', do_install_browser, variant='secondary', compact=True)
    b_mobile = ui_theme.make_ttk_button(tools_grid, '手机接入（小火箭/二维码）', do_open_mobile, variant='secondary', compact=True)
    b_copy_mobile = ui_theme.make_ttk_button(tools_grid, '复制手机订阅链接', do_copy_mobile, variant='secondary', compact=True)

    b_toggle.grid(row=0, column=0, sticky='ew', padx=(0, gap), pady=(0, gap))
    b_check.grid(row=0, column=1, sticky='ew', padx=(0, gap), pady=(0, gap))
    b_browser.grid(row=0, column=2, sticky='ew', pady=(0, gap))
    b_mobile.grid(row=1, column=0, sticky='ew', padx=(0, gap))
    b_copy_mobile.grid(row=1, column=1, sticky='ew', padx=(0, gap if os.name == 'nt' else 0))

    buttons = [b_setup, b_open, b_toggle, b_check, b_browser, b_mobile, b_copy_mobile]
    if os.name == 'nt':
        def do_open_downloads():
            import windows_downloads
            windows_downloads.open_downloads_dialog(dialog)

        b_apps = ui_theme.make_ttk_button(
            tools_grid,
            '下载 / 安装全部已适配 App',
            do_open_downloads,
            variant='subtle',
            compact=True,
        )
        b_apps.grid(row=1, column=2, sticky='ew')
        buttons.append(b_apps)

    b_clean = ui_theme.make_ttk_button(footer_bar, '清理固定出口', do_cleanup, variant='danger', compact=True)
    b_clean.pack(side='left')
    buttons.append(b_clean)
    if route:
        b_portal = ui_theme.make_ttk_button(footer_bar, '打开企业门户', do_open_portal, variant='subtle', compact=True)
        b_portal.pack(side='left', padx=(gap, 0))
        buttons.append(b_portal)
    b_close = ui_theme.make_ttk_button(footer_bar, '关闭', dialog.destroy, variant='secondary', compact=True)
    b_close.pack(side='right')
    buttons.append(b_close)

    refresh_status()
    if use_chain.get():
        toggle_chain()
    ui_theme.center_window(dialog, parent, offset_x=ui_theme.px(dialog, 24), offset_y=ui_theme.px(dialog, 16))
    _refit_dialog_height()
    dialog.lift()
    if auto_setup_egress_only and initial_key and route:
        live = es.egress_status(line_id, home=home) if existing_state else {'running': False}
        if not live.get('running'):
            dialog.after(150, lambda: do_setup(open_browser_after=False))
    clock_check_q: queue.SimpleQueue = queue.SimpleQueue()

    def _poll_clock_check():
        try:
            if not dialog.winfo_exists():
                return
        except tk.TclError:
            return
        if clock_check_q.empty():
            dialog.after(150, _poll_clock_check)
            return
        res = clock_check_q.get_nowait()
        latest_clock_result[0] = res if isinstance(res, Mapping) else {'ok': False, 'skewed': False}
        refresh_env_summary()
        if isinstance(res, Mapping) and res.get('skewed') and not conflict_shown[0]:
            set_conflict(format_clock_skew_banner(res), show_clock_btn=True)

    threading.Thread(target=_clock_check_worker, args=(clock_check_q,), daemon=True).start()
    dialog.after(150, _poll_clock_check)
    return dialog


def run_egress_cli(
    line_id: str,
    route: str | None,
    args: list[str],
    *,
    initial_key: str | None = None,
    saved_key_getter=None,
    home: Path | None = None,
    desktop_dir: Path | None = None,
    menu_dir: Path | None = None,
    prog: str | None = None,
) -> int:
    """Cross-platform CLI runner for `--cli egress ...` (supports Windows and Linux)."""
    import argparse
    from getpass import GetPassWarning, getpass
    import sys
    import warnings

    home = home or Path.home()
    parser = argparse.ArgumentParser(
        prog=(prog or 'aurelis-setup') + ' --cli egress',
        description='配置、检查或清理固定出口 VPS 与专属隔离浏览器',
    )
    sub = parser.add_subparsers(dest='egress_action', metavar='子命令')
    eg_setup = sub.add_parser('setup', help='一键配置内置受管 Mihomo 内核（或 Clash Verge Rev / FlClash）与专属浏览器')
    eg_setup.add_argument('--client', choices=list(es.VALID_ENGINES), default=core.MANAGED_CORE_ID,
                          help='代理引擎：默认 aurelis-mihomo（内置受管内核，免第三方、不冲突），也可选 clash-verge / flclash')
    eg_setup.add_argument('--mode', choices=['isolated-browser', 'system-proxy', 'tun'], default='isolated-browser',
                          help='接管模式：isolated-browser（默认隔离浏览器）、system-proxy 或 tun')
    eg_setup.add_argument('--chain-proxy', metavar='URL', help='可选：前置链式代理（如 http://127.0.0.1:7890）')
    eg_setup.add_argument('--mihomo-bin', metavar='路径', help='可选：指定本地 Mihomo 二进制路径')
    eg_setup.add_argument('--install-browser', action='store_true', help='未检测到浏览器时自动尝试安装')
    eg_setup.add_argument('--no-launch', action='store_true', help='仅写入配置，不自动启动代理引擎')
    eg_setup.add_argument('--check', action='store_true', help='配置完成后立刻执行出口 IP 自检')
    sub.add_parser('start', help='启动已配置的固定出口服务')
    sub.add_parser('stop', help='停止内置受管 Mihomo 固定出口服务')
    sub.add_parser('status', help='查看固定出口引擎运行状态')
    eg_browser = sub.add_parser('browser', help='打开 AURELIS 专属隔离浏览器')
    eg_browser.add_argument('--url', metavar='URL', help='启动后打开的初始网址')
    sub.add_parser('check', help='核对当前固定出口代理的实际公网 IP')
    sub.add_parser('mobile', help='显示手机端（小火箭 / FlClash / Clash / sing-box）专属订阅入口链接')
    eg_clean = sub.add_parser('cleanup', help='清理固定出口配置与专属浏览器快捷方式')
    eg_clean.add_argument('--purge-browser-profile', action='store_true', help='同时删除专属隔离浏览器目录')

    cli_args = args[1:] if args[:1] == ['egress'] else list(args)
    try:
        options = parser.parse_args(cli_args)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0

    action = options.egress_action or 'check'
    try:
        if action == 'cleanup':
            es.cleanup_egress(
                line_id,
                purge_browser_profile=bool(getattr(options, 'purge_browser_profile', False)),
                home=home,
            )
            print('已清理固定出口配置并恢复代理客户端设置。')
            return 0
        if action == 'start':
            res = es.start_egress(line_id, home=home)
            ok = bool(res.get('ok'))
            print(res.get('detail') or res.get('status'), file=sys.stdout if ok else sys.stderr)
            return 0 if ok else 1
        if action == 'stop':
            res = es.stop_egress(line_id, home=home)
            ok = bool(res.get('ok'))
            print(res.get('detail') or res.get('status'), file=sys.stdout if ok else sys.stderr)
            return 0 if ok else 1
        if action == 'status':
            st = es.egress_status(line_id, home=home)
            if not st.get('configured'):
                print(st.get('detail') or '尚未配置固定出口。', file=sys.stderr)
                return 1
            state_word = '运行中' if st.get('running') else '未启动'
            ver = f' · {st["version"]}' if st.get('version') else ''
            node = f' · 当前固定节点 {st["active_fixed_node"]}' if st.get('active_fixed_node') else ''
            print(f'固定出口状态：{state_word}（{st["client"]}{ver} · {st["mode"]} · 预期 IP {st["expected_ipv4"]}{node}）')
            return 0 if st.get('running') else 1
        if action == 'browser':
            res = es.open_egress_browser(line_id, home=home, start_url=getattr(options, 'url', None))
            stream = sys.stdout if res.get('ok') else sys.stderr
            print(res.get('detail') or res.get('status'), file=stream)
            return 0 if res.get('ok') else 1
        if action == 'check':
            res = es.check_egress(line_id, home=home)
            ok = res.get('status') == 'verified'
            print(res.get('detail') or res.get('status'), file=sys.stdout if ok else sys.stderr)
            return 0 if ok else 1
        if action == 'mobile':
            url = es.load_subscription_url(line_id, home=home)
            if not url:
                print('尚未保存手机订阅链接，请先运行 egress setup。', file=sys.stderr)
                return 1
            print('手机与多端订阅接入页（支持 iOS 小火箭 / FlClash / Clash / sing-box，含二维码；请勿外传）：')
            print(url)
            return 0
        if action == 'setup':
            if line_id == 'personal' or not route:
                print('请使用已分配固定出口 VPS 的专线 Key（--source <企业编号>）。', file=sys.stderr)
                return 2
            key = initial_key
            if not key and saved_key_getter:
                try:
                    key = saved_key_getter()
                except Exception:
                    key = None
            if not key:
                try:
                    with warnings.catch_warnings():
                        warnings.simplefilter('error', GetPassWarning)
                        key = getpass('企业设备 Key（输入不会显示） ').strip()
                except (EOFError, GetPassWarning, KeyboardInterrupt):
                    print('请在交互终端输入 Key。', file=sys.stderr)
                    return 2
            if not key:
                print('未输入 Key，已取消。', file=sys.stderr)
                return 2
            res = es.setup_egress(
                line_id,
                route=route,
                key=key,
                client_id=options.client,
                mode=options.mode,
                chain_proxy=options.chain_proxy,
                auto_install_client=True,
                auto_install_browser=bool(options.install_browser),
                auto_launch_client=not bool(options.no_launch),
                verify_ip=bool(options.check),
                archive_path=Path(sys.argv[0]).resolve(),
                home=home,
                desktop_dir=desktop_dir,
                menu_dir=menu_dir,
                mihomo_bin=Path(options.mihomo_bin) if options.mihomo_bin else None,
            )
            st = res['state']
            print(f'固定出口配置完成：{st["client"]} · 模式 {st["mode"]} · 预期出口 IP {st["expected_ipv4"]}')
            if st.get('browser'):
                print(f'专属浏览器已绑定：{st["browser"]["label"]}（端口 127.0.0.1:{st["browser_port"]}）')
            else:
                print('未检测到 Chrome / Edge / Chromium / Firefox，可加 --install-browser 安装浏览器。', file=sys.stderr)
            if res.get('subscription_url'):
                print('手机端接入（小火箭 / FlClash / Clash / sing-box）：运行 egress mobile 获取专属订阅页与二维码链接。')
            if res.get('ip_check'):
                chk = res['ip_check']
                ok = chk.get('status') == 'verified'
                print(chk.get('detail') or chk.get('status'), file=sys.stdout if ok else sys.stderr)
                return 0 if ok else 1
            return 0
    except SetupError as exc:
        print(f'固定出口操作失败：{exc.code}', file=sys.stderr)
        return 1
    parser.error('unknown egress command')
    return 2
