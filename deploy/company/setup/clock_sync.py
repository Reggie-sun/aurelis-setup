"""Zero-friction system clock drift detection, one-click repair, and isolated-browser timezone helper.

Pure Python stdlib. Never changes the host OS timezone; only syncs UTC clock when explicitly triggered
by the user after detecting drift > threshold_sec. Isolated browser exit-region timezone is applied solely
via the browser child process's TZ environment variable.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import os
import re
import shutil
import subprocess
import sys
import time
from urllib.request import Request, urlopen

CLOCK_CHECK_URL = 'https://aurelisapi.com/'
DEFAULT_SKEW_THRESHOLD_SEC = 60.0
_IANA_TZ_RE = re.compile(r'^[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+){0,2}$')
_BCP47_LOCALE_RE = re.compile(r'^[A-Za-z]{2,3}(?:-[A-Za-z]{4})?(?:-(?:[A-Za-z]{2}|[0-9]{3}))?$')
_ISO_UTC_RE = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$')

_POSIX_SYSTEM_PATH = '/usr/sbin:/usr/bin:/sbin:/bin'


def _windows_system32_dir(env: Mapping[str, str] | None = None) -> str:
    src = env if env is not None else os.environ
    raw = str(src.get('SystemRoot') or src.get('WINDIR') or r'C:\Windows').strip().rstrip('\\/')
    if not re.fullmatch(r'[A-Za-z]:\\[^<>:"/|?*]+', raw):
        raw = r'C:\Windows'
    return rf'{raw}\System32'


def _win_sys32_exe(name: str, env: Mapping[str, str] | None = None) -> str:
    return rf'{_windows_system32_dir(env)}\{name}'


def _win_sys32_powershell(env: Mapping[str, str] | None = None) -> str:
    return rf'{_windows_system32_dir(env)}\WindowsPowerShell\v1.0\powershell.exe'


def _windows_ntp_cmd(env: Mapping[str, str] | None = None) -> str:
    sc = _win_sys32_exe('sc.exe', env)
    w32tm = _win_sys32_exe('w32tm.exe', env)
    return (
        f'/s /c ""{sc}" config w32time start= auto '
        f'& "{sc}" start w32time '
        f'& "{w32tm}" /config /manualpeerlist:time.windows.com,0x8 /syncfromflags:manual /update '
        f'& "{w32tm}" /resync /force"'
    )


_WINDOWS_NTP_CMD = _windows_ntp_cmd()


def _clean_posix_env() -> dict[str, str]:
    env = {
        k: v for k, v in os.environ.items()
        if k in ('DISPLAY', 'WAYLAND_DISPLAY', 'XAUTHORITY', 'DBUS_SESSION_BUS_ADDRESS', 'XDG_RUNTIME_DIR', 'LANG', 'LC_ALL', 'HOME', 'USER')
    }
    env['PATH'] = _POSIX_SYSTEM_PATH
    return env


def _resolve_posix_system_bin(name: str) -> str | None:
    """Resolve privileged POSIX system binaries only from root-owned system directories."""
    for directory in ('/usr/bin', '/bin', '/usr/sbin', '/sbin'):
        cand = os.path.join(directory, name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None

_REGION_TIMEZONE_HINTS: tuple[tuple[tuple[str, ...], str], ...] = (
    (('洛杉矶', 'los angeles', 'losangeles', 'lax', 'san jose', 'sjc', 'california', '美西', '加州'), 'America/Los_Angeles'),
    (('西雅图', 'seattle', 'sea'), 'America/Los_Angeles'),
    (('纽约', 'new york', 'nyc', 'virginia', 'ashburn', 'iad', '美东', '弗吉尼亚'), 'America/New_York'),
    (('芝加哥', 'chicago', 'ord', 'dallas', 'dfw', '达拉斯', '美中'), 'America/Chicago'),
    (('丹佛', 'denver', 'den'), 'America/Denver'),
    (('东京', 'tokyo', 'japan', 'nrt', 'hnd', '日本'), 'Asia/Tokyo'),
    (('大阪', 'osaka', 'kix'), 'Asia/Tokyo'),
    (('新加坡', 'singapore', 'sin', 'sg'), 'Asia/Singapore'),
    (('香港', 'hong kong', 'hongkong', 'hkg'), 'Asia/Hong_Kong'),
    (('台湾', '台北', 'taiwan', 'taipei', 'tpe'), 'Asia/Taipei'),
    (('首尔', 'seoul', 'korea', 'icn', '韩国'), 'Asia/Seoul'),
    (('伦敦', 'london', 'uk', 'lhr', '英国'), 'Europe/London'),
    (('法兰克福', 'frankfurt', 'germany', 'fra', '德国'), 'Europe/Berlin'),
    (('阿姆斯特丹', 'amsterdam', 'netherlands', 'ams', '荷兰'), 'Europe/Amsterdam'),
    (('巴黎', 'paris', 'france', 'cdg', '法国'), 'Europe/Paris'),
    (('悉尼', 'sydney', 'australia', 'syd', '澳大利亚'), 'Australia/Sydney'),
)

_TIMEZONE_LOCALE_MAP: dict[str, str] = {
    'Asia/Tokyo': 'ja-JP',
    'Asia/Seoul': 'ko-KR',
    'Asia/Singapore': 'en-SG',
    'Asia/Hong_Kong': 'zh-HK',
    'Asia/Taipei': 'zh-TW',
    'Europe/London': 'en-GB',
    'Europe/Berlin': 'de-DE',
    'Europe/Paris': 'fr-FR',
    'Europe/Amsterdam': 'nl-NL',
    'Australia/Sydney': 'en-AU',
}


def parse_http_date(date_header: str | None) -> float | None:
    """Parse an RFC 7231 HTTP Date header into a UTC epoch timestamp float."""
    raw = str(date_header or '').strip()
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return float(dt.timestamp())


def format_skew_duration(abs_skew_sec: float) -> str:
    """Format an absolute clock skew in seconds into a concise Chinese duration string."""
    secs = max(0, int(round(float(abs_skew_sec))))
    if secs >= 86400:
        days = round(secs / 86400, 1)
        return f'约 {int(days)} 天' if days.is_integer() else f'约 {days} 天'
    if secs >= 3600:
        hours = round(secs / 3600, 1)
        return f'约 {int(hours)} 小时' if hours.is_integer() else f'约 {hours} 小时'
    if secs >= 60:
        mins = max(1, round(secs / 60))
        return f'约 {mins} 分钟'
    return f'约 {secs} 秒'


def check_clock_skew(
    *,
    url: str = CLOCK_CHECK_URL,
    threshold_sec: float = DEFAULT_SKEW_THRESHOLD_SEC,
    timeout: float = 5.0,
    opener=None,
    now_fn=time.time,
) -> dict:
    """Compare local UTC clock against server HTTP Date header (zero credentials, graceful degradation)."""
    open_fn = opener or urlopen
    req = Request(url, method='HEAD', headers={'User-Agent': 'AURELIS-Setup/2.0'})
    try:
        if opener is not None:
            ctx_mgr = open_fn(req, timeout=timeout)
        else:
            from engine import tls_context
            ctx_mgr = urlopen(req, timeout=timeout, context=tls_context())
        with ctx_mgr as resp:
            headers = getattr(resp, 'headers', None)
            date_header = headers.get('Date') if headers is not None else None
    except Exception:
        return {
            'ok': False,
            'skewed': False,
            'skew_sec': None,
            'abs_skew_sec': None,
            'threshold_sec': float(threshold_sec),
            'server_date': None,
            'server_utc_iso': None,
            'detail': '',
        }

    server_epoch = parse_http_date(date_header)
    if server_epoch is None:
        return {
            'ok': False,
            'skewed': False,
            'skew_sec': None,
            'abs_skew_sec': None,
            'threshold_sec': float(threshold_sec),
            'server_date': None,
            'server_utc_iso': None,
            'detail': '',
        }

    local_epoch = float(now_fn())
    skew_sec = local_epoch - server_epoch
    abs_skew_sec = abs(skew_sec)
    skewed = abs_skew_sec > float(threshold_sec)
    server_utc_iso = datetime.fromtimestamp(server_epoch, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    direction = '快' if skew_sec > 0 else '慢'
    detail = (
        f'检测到本机时间比标准时间{direction}{format_skew_duration(abs_skew_sec)}，可能导致登录或安全验证失败。'
        if skewed
        else '系统时间准确。'
    )
    return {
        'ok': True,
        'skewed': skewed,
        'skew_sec': round(skew_sec, 2),
        'abs_skew_sec': round(abs_skew_sec, 2),
        'threshold_sec': float(threshold_sec),
        'server_date': str(date_header).strip(),
        'server_utc_iso': server_utc_iso,
        'detail': detail,
    }


def _valid_iso_utc(value: str | None) -> str | None:
    raw = str(value or '').strip()
    if not _ISO_UTC_RE.fullmatch(raw):
        return None
    try:
        dt = datetime.strptime(raw, '%Y-%m-%dT%H:%M:%SZ')
    except ValueError:
        return None
    if not (2024 <= dt.year <= 2100):
        return None
    return raw


def _run_windows_elevated(file_path: str, parameters: str, *, timeout: float = 25.0) -> dict:
    """Execute a fixed elevated Windows command via a single UAC prompt (ShellExecuteExW)."""
    if os.name != 'nt':
        return {'ok': False, 'cancelled': False, 'error_code': -1}
    import ctypes
    from ctypes import wintypes

    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [
            ('cbSize', wintypes.DWORD),
            ('fMask', wintypes.ULONG),
            ('hwnd', wintypes.HWND),
            ('lpVerb', wintypes.LPCWSTR),
            ('lpFile', wintypes.LPCWSTR),
            ('lpParameters', wintypes.LPCWSTR),
            ('lpDirectory', wintypes.LPCWSTR),
            ('nShow', ctypes.c_int),
            ('hInstApp', wintypes.HINSTANCE),
            ('lpIDList', ctypes.c_void_p),
            ('lpClass', wintypes.LPCWSTR),
            ('hkeyClass', wintypes.HKEY),
            ('dwHotKey', wintypes.DWORD),
            ('hIconOrMonitor', wintypes.HANDLE),
            ('hProcess', wintypes.HANDLE),
        ]

    see_mask_nocloseprocess = 0x00000040
    sw_hide = 0
    error_cancelled = 1223

    sei = SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(SHELLEXECUTEINFOW)
    sei.fMask = see_mask_nocloseprocess
    sei.hwnd = None
    sei.lpVerb = 'runas'
    sei.lpFile = file_path
    sei.lpParameters = parameters
    sei.lpDirectory = _windows_system32_dir()
    sei.nShow = sw_hide

    shell32 = ctypes.WinDLL('shell32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    if not shell32.ShellExecuteExW(ctypes.byref(sei)):
        err = int(ctypes.get_last_error())
        return {'ok': False, 'cancelled': err == error_cancelled, 'error_code': err}
    if sei.hProcess:
        try:
            kernel32.WaitForSingleObject(sei.hProcess, int(max(1.0, timeout) * 1000))
        finally:
            kernel32.CloseHandle(sei.hProcess)
    return {'ok': True, 'cancelled': False, 'error_code': 0}


def sync_system_clock(
    *,
    os_name: str | None = None,
    url: str = CLOCK_CHECK_URL,
    threshold_sec: float = DEFAULT_SKEW_THRESHOLD_SEC,
    elevated_runner=None,
    runner=None,
    checker=None,
    sleep_fn=time.sleep,
) -> dict:
    """Repair host UTC clock drift via native NTP (with HTTPS Date fallback on Windows if UDP 123 is blocked)."""
    check_fn = checker or (lambda: check_clock_skew(url=url, threshold_sec=threshold_sec))
    platform = os_name or os.name
    before = check_fn()

    if platform == 'nt':
        elevate = elevated_runner or _run_windows_elevated
        ntp_res = elevate(_win_sys32_exe('cmd.exe'), _windows_ntp_cmd(), timeout=25.0)
        if ntp_res.get('cancelled'):
            return {
                'ok': False,
                'cancelled': True,
                'method': 'w32time-ntp',
                'before': before,
                'after': before,
                'detail': '已取消系统时间校准授权。',
            }
        sleep_fn(1.5)
        after = check_fn()
        if after.get('ok') and not after.get('skewed'):
            return {
                'ok': True,
                'cancelled': False,
                'method': 'w32time-ntp',
                'before': before,
                'after': after,
                'detail': '系统时间已自动校准。',
            }
        fallback_iso = _valid_iso_utc(after.get('server_utc_iso')) or _valid_iso_utc(before.get('server_utc_iso'))
        if fallback_iso:
            ps_args = f'-NoProfile -Command "Set-Date ([DateTimeOffset]::Parse(\'{fallback_iso}\').LocalDateTime)"'
            fb_res = elevate(_win_sys32_powershell(), ps_args, timeout=20.0)
            if fb_res.get('cancelled'):
                return {
                    'ok': False,
                    'cancelled': True,
                    'method': 'https-date-fallback',
                    'before': before,
                    'after': after,
                    'detail': '已取消系统时间校准授权。',
                }
            sleep_fn(0.5)
            after_fb = check_fn()
            ok_fb = bool(after_fb.get('ok') and not after_fb.get('skewed'))
            return {
                'ok': ok_fb,
                'cancelled': False,
                'method': 'https-date-fallback',
                'before': before,
                'after': after_fb,
                'detail': (
                    '系统时间已自动校准。'
                    if ok_fb
                    else '自动校准未生效，请在系统设置中开启「自动设置时间」后重试。'
                ),
            }
        return {
            'ok': False,
            'cancelled': False,
            'method': 'w32time-ntp',
            'before': before,
            'after': after,
            'detail': '自动校准未生效，请在系统设置中开启「自动设置时间」后重试。',
        }

    if sys.platform == 'darwin':
        import macos_support
        return macos_support.sync_clock_macos(before, check_fn, runner=runner, sleep_fn=sleep_fn)

    # POSIX / Linux: strictly resolve from root-owned system directories, never user PATH
    timedatectl = _resolve_posix_system_bin('timedatectl')
    if not timedatectl:
        return {
            'ok': False,
            'cancelled': False,
            'method': 'timedatectl',
            'before': before,
            'after': before,
            'detail': '未检测到 timedatectl，请在系统设置中开启自动对时。',
        }
    cmd: list[str]
    is_root = hasattr(os, 'geteuid') and os.geteuid() == 0
    if is_root:
        cmd = [timedatectl, 'set-ntp', 'true']
    else:
        pkexec = _resolve_posix_system_bin('pkexec')
        if not pkexec:
            return {
                'ok': False,
                'cancelled': False,
                'method': 'timedatectl',
                'before': before,
                'after': before,
                'detail': '缺少提权工具 pkexec，请在系统设置中开启自动对时。',
            }
        cmd = [pkexec, timedatectl, 'set-ntp', 'true']
    run_cmd = runner or subprocess.run
    try:
        res = run_cmd(cmd, capture_output=True, text=True, check=False, timeout=30, env=_clean_posix_env())
    except (OSError, subprocess.SubprocessError):
        return {
            'ok': False,
            'cancelled': False,
            'method': 'timedatectl',
            'before': before,
            'after': before,
            'detail': '系统时间校准命令执行失败，请在系统设置中开启自动对时。',
        }
    rc = getattr(res, 'returncode', 1)
    if rc == 126 or rc == 127:
        return {
            'ok': False,
            'cancelled': rc == 126,
            'method': 'timedatectl',
            'before': before,
            'after': before,
            'detail': '已取消系统时间校准授权。' if rc == 126 else '系统时间校准命令不可用。',
        }
    sleep_fn(1.5)
    after = check_fn()
    ok = bool(rc == 0 and (not after.get('ok') or not after.get('skewed')))
    return {
        'ok': ok,
        'cancelled': False,
        'method': 'timedatectl',
        'before': before,
        'after': after,
        'detail': '系统时间已自动校准。' if ok else '自动校准未生效，请在系统设置中开启自动对时后重试。',
    }


def validate_iana_timezone(value: str | None) -> str | None:
    """Validate an IANA timezone name strictly (never raises on missing tzdata)."""
    raw = str(value or '').strip()
    if not raw or len(raw) > 64 or not _IANA_TZ_RE.fullmatch(raw):
        return None
    if '..' in raw or raw.startswith('/') or raw.endswith('/'):
        return None
    try:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    except ImportError:
        return raw
    try:
        ZoneInfo(raw)
    except ZoneInfoNotFoundError:
        # Minimal Windows embedded Python may not ship IANA tzdata; regex already guards safety.
        return raw
    except ValueError:
        return None
    return raw


def validate_bcp47_locale(value: str | None) -> str | None:
    """Validate and normalize a BCP-47 locale tag strictly (rejects whitespace/injection)."""
    if not isinstance(value, str) or not value or len(value) > 20:
        return None
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        return None
    if not _BCP47_LOCALE_RE.fullmatch(value):
        return None
    parts = value.split('-')
    normalized = [parts[0].lower()]
    for part in parts[1:]:
        if len(part) == 4 and part.isalpha():
            normalized.append(part.title())
        elif len(part) == 2 and part.isalpha():
            normalized.append(part.upper())
        else:
            normalized.append(part)
    return '-'.join(normalized)


def resolve_egress_timezone(egress_item: Mapping | None) -> str | None:
    """Resolve an optional IANA timezone for the isolated browser from an egress item."""
    if not isinstance(egress_item, Mapping):
        return None
    explicit = validate_iana_timezone(egress_item.get('timezone'))
    if explicit:
        return explicit
    haystack = ' '.join(
        str(egress_item.get(key) or '').strip().lower()
        for key in ('region', 'name', 'id')
    )
    if not haystack.strip():
        return None
    for keywords, tz_name in _REGION_TIMEZONE_HINTS:
        if any(kw in haystack for kw in keywords):
            return tz_name
    return None


def resolve_egress_locale(egress_item: Mapping | None) -> str | None:
    """Resolve a matching BCP-47 locale from an egress item's explicit locale or IANA timezone."""
    if not isinstance(egress_item, Mapping):
        return None
    explicit = validate_bcp47_locale(egress_item.get('locale'))
    if explicit:
        return explicit
    tz_name = resolve_egress_timezone(egress_item)
    if not tz_name:
        return None
    if tz_name in _TIMEZONE_LOCALE_MAP:
        return _TIMEZONE_LOCALE_MAP[tz_name]
    if tz_name.startswith('America/'):
        return 'en-US'
    return None
