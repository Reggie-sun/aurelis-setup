"""Cross-platform isolated AI browser launcher (Chrome/Edge/Chromium/Brave/Firefox) and exit-IP verifier."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, urlopen
import webbrowser

CHROME_DOWNLOAD_URL = 'https://www.google.com/chrome/'
CHROME_MAC_DMG_URL = 'https://dl.google.com/chrome/mac/universal/stable/GGRO/googlechrome.dmg'
EDGE_DOWNLOAD_URL = 'https://www.microsoft.com/edge'
_MAC_DMG_ALLOWED_HOSTS = frozenset({'dl.google.com'})
_MAX_MAC_DMG_BYTES = 512 * 1024 * 1024


@dataclass(frozen=True)
class BrowserInfo:
    id: str
    family: str  # 'chromium' or 'firefox'
    label: str
    executable: Path


def _is_windows(os_name: str | None = None) -> bool:
    return (os_name or os.name) == 'nt'


def _win_env_get(env: Mapping[str, str], key: str) -> str | None:
    """Case-insensitive env lookup for Windows dicts (e.g. dict(os.environ))."""
    if key in env:
        return env[key] or None
    upper = key.upper()
    if upper in env:
        return env[upper] or None
    target = key.casefold()
    for name, value in env.items():
        if name.casefold() == target:
            return value or None
    return None


def _safe_win_which(name: str, win_path: str | None) -> Path | None:
    """Resolve a Windows executable from explicit absolute PATH directories only (never CWD)."""
    if not win_path:
        return None
    for raw_dir in str(win_path).split(';'):
        entry = raw_dir.strip().strip('"')
        if not entry or entry in ('.', '.\\', './'):
            continue
        if not (re.match(r'^[A-Za-z]:[\\/]', entry) or entry.startswith('/')):
            continue
        cand = Path(entry) / name
        if cand.is_file():
            return cand
    return None


def _resolve_posix_system_bin(name: str) -> str | None:
    for directory in ('/usr/bin', '/bin', '/usr/sbin', '/sbin'):
        cand = os.path.join(directory, name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _clean_privileged_posix_env() -> dict[str, str]:
    env = {
        k: v for k, v in os.environ.items()
        if k in ('DISPLAY', 'WAYLAND_DISPLAY', 'XAUTHORITY', 'DBUS_SESSION_BUS_ADDRESS', 'XDG_RUNTIME_DIR', 'LANG', 'LC_ALL', 'HOME', 'USER')
    }
    env['PATH'] = '/usr/sbin:/usr/bin:/sbin:/bin'
    return env


def _clean_env() -> dict[str, str]:
    return {
        name: value for name, value in os.environ.items()
        if not name.upper().startswith(('AURELIS_', 'NPM_CONFIG_'))
        and not name.upper().endswith(('_API_KEY', '_ACCESS_TOKEN', '_AUTH_TOKEN'))
    }


def detect_browser(
    home: Path | None = None,
    *,
    env: dict[str, str] | None = None,
    os_name: str | None = None,
    prefer: str | None = None,
) -> BrowserInfo | None:
    """Detect an installed Chromium-family browser, falling back gracefully to Firefox."""
    home = home or Path.home()
    env = env if env is not None else os.environ
    found: list[BrowserInfo] = []

    if _is_windows(os_name):
        local = Path(_win_env_get(env, 'LOCALAPPDATA') or home / 'AppData/Local')
        roots = [local]
        for key in ('ProgramFiles', 'ProgramFiles(x86)'):
            if val := _win_env_get(env, key):
                roots.append(Path(val))
        specs = (
            ('chrome', 'chromium', 'Google Chrome', ('Google/Chrome/Application/chrome.exe',), ('chrome.exe',)),
            ('edge', 'chromium', 'Microsoft Edge', ('Microsoft/Edge/Application/msedge.exe',), ('msedge.exe',)),
            ('brave', 'chromium', 'Brave', ('BraveSoftware/Brave-Browser/Application/brave.exe',), ('brave.exe',)),
            ('chromium', 'chromium', 'Chromium', ('Chromium/Application/chrome.exe',), ()),
            ('firefox', 'firefox', 'Mozilla Firefox', ('Mozilla Firefox/firefox.exe',), ('firefox.exe',)),
        )
        win_path = _win_env_get(env, 'PATH')
        for bid, family, label, rels, names in specs:
            exe = None
            for root in roots:
                for rel in rels:
                    cand = root / rel
                    if cand.is_file():
                        exe = cand
                        break
                if exe:
                    break
            if exe is None:
                for name in names:
                    if hit := _safe_win_which(name, win_path):
                        exe = hit
                        break
            if exe is not None:
                found.append(BrowserInfo(bid, family, label, exe))
    elif sys.platform == 'darwin':
        app_roots = (Path('/Applications'), home / 'Applications')
        specs = (
            ('chrome', 'chromium', 'Google Chrome', ('Google Chrome.app/Contents/MacOS/Google Chrome',)),
            ('edge', 'chromium', 'Microsoft Edge', ('Microsoft Edge.app/Contents/MacOS/Microsoft Edge',)),
            ('brave', 'chromium', 'Brave', ('Brave Browser.app/Contents/MacOS/Brave Browser',)),
            ('chromium', 'chromium', 'Chromium', ('Chromium.app/Contents/MacOS/Chromium',)),
            ('firefox', 'firefox', 'Mozilla Firefox', ('Firefox.app/Contents/MacOS/firefox',)),
        )
        for bid, family, label, rels in specs:
            exe = None
            for root in app_roots:
                for rel in rels:
                    cand = root / rel
                    if cand.is_file() and os.access(cand, os.X_OK):
                        exe = cand
                        break
                if exe:
                    break
            if exe is not None:
                found.append(BrowserInfo(bid, family, label, exe))
    else:
        path_env = env.get('PATH') or os.defpath
        specs = (
            ('chrome', 'chromium', 'Google Chrome',
             ('/usr/bin/google-chrome', '/usr/bin/google-chrome-stable'), ('google-chrome', 'google-chrome-stable')),
            ('edge', 'chromium', 'Microsoft Edge',
             ('/usr/bin/microsoft-edge', '/usr/bin/microsoft-edge-stable'), ('microsoft-edge', 'microsoft-edge-stable')),
            ('chromium', 'chromium', 'Chromium',
             ('/usr/bin/chromium', '/usr/bin/chromium-browser', '/snap/bin/chromium'), ('chromium', 'chromium-browser')),
            ('brave', 'chromium', 'Brave',
             ('/usr/bin/brave-browser', '/usr/bin/brave'), ('brave-browser', 'brave')),
            ('firefox', 'firefox', 'Mozilla Firefox',
             ('/usr/bin/firefox', '/snap/bin/firefox', '/usr/bin/firefox-esr'), ('firefox', 'firefox-esr')),
        )
        for bid, family, label, paths, names in specs:
            exe = None
            for raw in paths:
                cand = Path(raw)
                if cand.is_file() and os.access(cand, os.X_OK):
                    exe = cand
                    break
            if exe is None:
                for name in names:
                    if hit := shutil.which(name, path=path_env):
                        exe = Path(hit)
                        break
            if exe is not None:
                found.append(BrowserInfo(bid, family, label, exe))

    if not found:
        return None
    if prefer:
        for item in found:
            if item.id == prefer:
                return item
    return found[0]


def _validate_mac_dmg_url(url: str) -> str:
    parsed = urlsplit(str(url or ''))
    if parsed.scheme != 'https':
        raise ValueError(f'disallowed download scheme: {parsed.scheme!r}')
    if parsed.username is not None or parsed.password is not None:
        raise ValueError('download URL must not contain credentials')
    host = (parsed.hostname or '').lower()
    if host not in _MAC_DMG_ALLOWED_HOSTS:
        raise ValueError(f'disallowed download host: {host!r}')
    if not parsed.path or not parsed.path.startswith('/'):
        raise ValueError('invalid download path')
    return url


class _AllowlistedHttpsRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_mac_dmg_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _valid_proxy_port(proxy_port: int | None) -> int | None:
    if proxy_port is None or isinstance(proxy_port, bool):
        return None
    try:
        port = int(proxy_port)
    except (TypeError, ValueError):
        return None
    return port if 1 <= port <= 65535 else None


def _download_macos_chrome_dmg(
    home: Path,
    *,
    opener=None,
    url: str = CHROME_MAC_DMG_URL,
    max_bytes: int = _MAX_MAC_DMG_BYTES,
    timeout: float = 60.0,
    proxy_port: int | None = None,
) -> Path | None:
    """Download the official Chrome universal DMG strictly from dl.google.com with size cap."""
    try:
        _validate_mac_dmg_url(url)
    except ValueError:
        return None
    downloads_dir = home / 'Downloads'
    try:
        downloads_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    target_path = downloads_dir / 'googlechrome.dmg'
    req = Request(url, headers={'User-Agent': 'AURELIS-Setup/2.0'})
    valid_port = _valid_proxy_port(proxy_port)
    attempts = (valid_port, None) if (valid_port is not None and opener is None) else (None,)
    for active_proxy in attempts:
        tmp_path: Path | None = None
        try:
            if opener is not None:
                ctx_mgr = opener(req, timeout=timeout)
            else:
                from urllib.request import HTTPSHandler
                from engine import tls_context
                handlers = [
                    _AllowlistedHttpsRedirectHandler(),
                    HTTPSHandler(context=tls_context()),
                ]
                if active_proxy is not None:
                    proxy_url = f'http://127.0.0.1:{active_proxy}'
                    handlers.insert(0, ProxyHandler({'https': proxy_url, 'http': proxy_url}))
                https_opener = build_opener(*handlers)
                ctx_mgr = https_opener.open(req, timeout=timeout)
            with ctx_mgr as resp:
                final_url = getattr(resp, 'geturl', lambda: url)()
                if final_url:
                    _validate_mac_dmg_url(final_url)
                headers = getattr(resp, 'headers', None)
                content_length = headers.get('Content-Length') if headers is not None else None
                if content_length is not None:
                    try:
                        if int(content_length) > max_bytes:
                            return None
                    except ValueError:
                        return None
                fd, raw_tmp = tempfile.mkstemp(dir=downloads_dir, prefix='.googlechrome-', suffix='.dmg.part')
                tmp_path = Path(raw_tmp)
                total = 0
                with os.fdopen(fd, 'wb') as out:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            return None
                        out.write(chunk)
                if total <= 0:
                    return None
            os.replace(tmp_path, target_path)
            tmp_path = None
            return target_path
        except ValueError:
            return None
        except Exception:
            continue
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
    return None


def install_browser(
    *,
    home: Path | None = None,
    open_browser=None,
    runner=None,
    opener=None,
    proxy_port: int | None = None,
) -> str:
    """Install Google Chrome (Windows WinGet / macOS brew or DMG) or Chromium (Linux apt)."""
    home = home or Path.home()
    open_url = open_browser or webbrowser.open
    run_cmd = runner or subprocess.run
    valid_port = _valid_proxy_port(proxy_port)

    if _is_windows():
        local_apps = Path(_win_env_get(os.environ, 'LOCALAPPDATA') or (home / 'AppData/Local')) / 'Microsoft/WindowsApps/winget.exe'
        win_path = _win_env_get(os.environ, 'PATH')
        winget = local_apps if local_apps.is_file() else (_safe_win_which('winget.exe', win_path) or _safe_win_which('winget', win_path))
        if not winget:
            return 'opened' if open_url(CHROME_DOWNLOAD_URL) else 'unavailable'
        try:
            res = run_cmd(
                [str(winget), 'install', '--id', 'Google.Chrome', '--exact',
                 '--source', 'winget', '--interactive', '--no-upgrade'],
                cwd=home,
                env=_clean_env(),
                check=False,
            )
        except OSError:
            return 'failed'
        if getattr(res, 'returncode', 1) != 0:
            return 'failed'
        return 'installed' if detect_browser(home, prefer='chrome') is not None else 'failed'

    if sys.platform == 'darwin':
        brew = None
        try:
            import macos_support
            found_brew = macos_support.find_homebrew()
            brew = str(found_brew) if found_brew is not None else None
        except ImportError:
            brew = shutil.which('brew')
        if brew:
            brew_env = _clean_env()
            if valid_port is not None:
                proxy_url = f'http://127.0.0.1:{valid_port}'
                brew_env['HTTPS_PROXY'] = proxy_url
                brew_env['HTTP_PROXY'] = proxy_url
            try:
                res = run_cmd(
                    [brew, 'install', '--cask', 'google-chrome'],
                    cwd=home,
                    env=brew_env,
                    check=False,
                )
                if getattr(res, 'returncode', 1) == 0 and detect_browser(home, prefer='chrome') is not None:
                    return 'installed'
            except OSError:
                pass
        dmg_path = _download_macos_chrome_dmg(home, opener=opener, proxy_port=valid_port)
        if dmg_path is not None:
            try:
                res = run_cmd(['/usr/bin/open', str(dmg_path)], cwd=home, env=_clean_env(), check=False)
                if getattr(res, 'returncode', 1) == 0:
                    return 'opened'
            except OSError:
                pass
        return 'opened' if open_url(CHROME_DOWNLOAD_URL) else 'manual'

    pkexec = _resolve_posix_system_bin('pkexec')
    apt_get = _resolve_posix_system_bin('apt-get')
    if pkexec and apt_get:
        priv_env = _clean_privileged_posix_env()
        try:
            res = run_cmd(
                [pkexec, apt_get, '-o', 'DPkg::Lock::Timeout=30', 'install', '-y', 'chromium-browser'],
                env=priv_env,
                check=False,
            )
            if getattr(res, 'returncode', 1) != 0:
                res = run_cmd(
                    [pkexec, apt_get, '-o', 'DPkg::Lock::Timeout=30', 'install', '-y', 'chromium'],
                    env=priv_env,
                    check=False,
                )
        except OSError:
            return 'failed'
        if getattr(res, 'returncode', 1) == 0 and detect_browser(home) is not None:
            return 'installed'
    if os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'):
        return 'opened' if open_url(CHROME_DOWNLOAD_URL) else 'manual'
    return 'manual'


def _seed_chromium_bookmarks(profile_dir: Path, line_id: str) -> None:
    default_dir = profile_dir / 'Default'
    bookmarks_file = default_dir / 'Bookmarks'
    if bookmarks_file.exists():
        return
    default_dir.mkdir(parents=True, exist_ok=True)
    items = [
        ('Claude', 'https://claude.ai'),
        ('ChatGPT', 'https://chatgpt.com'),
        ('Gemini', 'https://gemini.google.com'),
        ('Antigravity', 'https://antigravity.google'),
        ('出口 IP 自检', 'https://api4.ipify.org'),
        ('AURELIS 门户', f'https://aurelisapi.com/company?line={line_id}'),
    ]
    children = [
        {
            'id': str(idx + 10),
            'name': name,
            'type': 'url',
            'url': url,
        }
        for idx, (name, url) in enumerate(items)
    ]
    payload = {
        'checksum': '',
        'roots': {
            'bookmark_bar': {
                'children': children,
                'id': '1',
                'name': 'Bookmarks bar',
                'type': 'folder',
            },
            'other': {'children': [], 'id': '2', 'name': 'Other bookmarks', 'type': 'folder'},
            'synced': {'children': [], 'id': '3', 'name': 'Mobile bookmarks', 'type': 'folder'},
        },
        'version': 1,
    }
    bookmarks_file.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    first_run = profile_dir / 'First Run'
    if not first_run.exists():
        first_run.write_text('', encoding='utf-8')


def _write_chromium_preferences(profile_dir: Path, locale: str | None) -> Path | None:
    """Write intl.accept_languages into Chromium Default/Preferences atomically, preserving existing keys."""
    if not locale:
        return None
    import clock_sync
    valid_locale = clock_sync.validate_bcp47_locale(locale)
    if not valid_locale:
        return None
    default_dir = profile_dir / 'Default'
    default_dir.mkdir(parents=True, exist_ok=True)
    prefs_file = default_dir / 'Preferences'
    data: dict = {}
    if prefs_file.is_file():
        try:
            raw_text = prefs_file.read_text(encoding='utf-8')
        except OSError:
            return None
        if raw_text.strip():
            try:
                parsed = json.loads(raw_text)
            except (ValueError, json.JSONDecodeError):
                return None
            if not isinstance(parsed, dict):
                return None
            data = parsed
    intl = data.get('intl')
    if not isinstance(intl, dict):
        intl = {}
    base_lang = valid_locale.split('-', 1)[0].lower()
    accept_languages = f'{valid_locale},{base_lang}' if base_lang != valid_locale.lower() else valid_locale
    intl['accept_languages'] = accept_languages
    data['intl'] = intl

    payload = json.dumps(data, ensure_ascii=False, separators=(',', ':')) + '\n'
    fd, raw_tmp = tempfile.mkstemp(dir=default_dir, prefix='.prefs-', suffix='.tmp')
    tmp_path = Path(raw_tmp)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            out.write(payload)
        os.replace(tmp_path, prefs_file)
        if os.name != 'nt':
            os.chmod(prefs_file, 0o600)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return prefs_file


def _write_firefox_user_js(
    profile_dir: Path,
    browser_port: int,
    bypass_hosts: list[str],
    *,
    locale: str | None = None,
) -> Path:
    profile_dir.mkdir(parents=True, exist_ok=True)
    no_proxy = ['localhost', '127.0.0.1', '[::1]']
    for host in bypass_hosts:
        for item in (host, f'.{host}'):
            if item not in no_proxy:
                no_proxy.append(item)
    valid_locale = None
    if locale:
        import clock_sync
        valid_locale = clock_sync.validate_bcp47_locale(locale)
    managed_lines = [
        '// BEGIN AURELIS EGRESS',
        'user_pref("network.proxy.type", 1);',
        'user_pref("network.proxy.http", "127.0.0.1");',
        f'user_pref("network.proxy.http_port", {int(browser_port)});',
        'user_pref("network.proxy.ssl", "127.0.0.1");',
        f'user_pref("network.proxy.ssl_port", {int(browser_port)});',
        'user_pref("network.proxy.socks", "127.0.0.1");',
        f'user_pref("network.proxy.socks_port", {int(browser_port)});',
        'user_pref("network.proxy.socks_version", 5);',
        'user_pref("network.proxy.socks_remote_dns", true);',
        f'user_pref("network.proxy.no_proxies_on", {json.dumps(", ".join(no_proxy))});',
        'user_pref("network.http.http3.enabled", false);',
        'user_pref("media.peerconnection.enabled", false);',
        'user_pref("network.trr.mode", 5);',
    ]
    if valid_locale:
        managed_lines.append(f'user_pref("intl.accept_languages", {json.dumps(f"{valid_locale}, en")});')
    managed_lines.append('// END AURELIS EGRESS')
    user_js = profile_dir / 'user.js'
    preserved: list[str] = []
    if user_js.is_file():
        in_block = False
        for line in user_js.read_text(encoding='utf-8').splitlines():
            if line.strip() == '// BEGIN AURELIS EGRESS':
                in_block = True
                continue
            if line.strip() == '// END AURELIS EGRESS':
                in_block = False
                continue
            if not in_block:
                preserved.append(line)
    final_lines = preserved + ([''] if preserved and preserved[-1] != '' else []) + managed_lines
    user_js.write_text('\n'.join(final_lines) + '\n', encoding='utf-8')
    if os.name != 'nt':
        os.chmod(user_js, 0o600)
    return user_js


def _is_snap_firefox(browser: BrowserInfo) -> bool:
    if os.name == 'nt' or browser.family != 'firefox':
        return False
    exe = str(browser.executable or '')
    if '/snap/' in exe:
        return True
    try:
        head = Path(exe).read_bytes()[:512]
        return b'/snap/bin/firefox' in head
    except OSError:
        return False


def prepare_isolated_browser(
    browser: BrowserInfo,
    profile_root: Path,
    line_id: str,
    browser_port: int,
    bypass_hosts: list[str] | None = None,
    *,
    home: Path | None = None,
    locale: str | None = None,
) -> Path:
    """Initialize hardened isolated profile directory for Chromium-family or Firefox."""
    bypass = list(bypass_hosts or ['aurelisapi.com'])
    if 'aurelisapi.com' not in bypass:
        bypass.insert(0, 'aurelisapi.com')
    if browser.family == 'firefox' and _is_snap_firefox(browser):
        # Ubuntu Snap Firefox AppArmor confines access to top-level ~/.dot dirs;
        # place isolated profile under ~/snap/firefox/common/aurelis-egress/<line_id>/.
        base_home = (home or Path.home()).resolve()
        try:
            in_home = profile_root.resolve().is_relative_to(base_home)
        except OSError:
            in_home = False
        if in_home:
            profile_dir = base_home / 'snap/firefox/common/aurelis-egress' / line_id / 'firefox-profile'
        else:
            profile_dir = profile_root / 'firefox-profile'
    else:
        profile_dir = profile_root / ('firefox-profile' if browser.family == 'firefox' else 'browser-profile')
    profile_dir.mkdir(parents=True, exist_ok=True)
    if os.name != 'nt':
        os.chmod(profile_dir, 0o700)
    if browser.family == 'firefox':
        _write_firefox_user_js(profile_dir, browser_port, bypass, locale=locale)
    else:
        _seed_chromium_bookmarks(profile_dir, line_id)
        _write_chromium_preferences(profile_dir, locale)
    return profile_dir


def browser_launch_command(
    browser: BrowserInfo,
    profile_dir: Path,
    browser_port: int,
    bypass_hosts: list[str] | None = None,
    *,
    start_url: str | None = None,
    locale: str | None = None,
    cdp_port: int | None = None,
    sys_platform: str | None = None,
) -> list[str]:
    """Build hardened browser launch argv binding strictly to the dedicated fixed-egress port."""
    bypass = list(bypass_hosts or ['aurelisapi.com'])
    if 'aurelisapi.com' not in bypass:
        bypass.insert(0, 'aurelisapi.com')

    if browser.family == 'firefox':
        # Modern Firefox scopes remote IPC strictly by profile path (Bug 1441894 / 1906260).
        # Passing --no-remote disables the per-profile remote server and causes any second click
        # on "Open AURELIS Browser" to fail with "Firefox is already running, but is not responding".
        args = [str(browser.executable), '--profile', str(profile_dir)]
        if start_url:
            args.append(start_url)
        return args

    bypass_list = ['localhost', '127.0.0.1', '[::1]']
    excludes = ['127.0.0.1', 'localhost']
    for host in bypass:
        for item in (host, f'*.{host}'):
            if item not in bypass_list:
                bypass_list.append(item)
        if host not in excludes:
            excludes.append(host)
    resolver_rules = 'MAP * ~NOTFOUND , ' + ', '.join(f'EXCLUDE {h}' for h in excludes)
    args = [
        str(browser.executable),
        f'--user-data-dir={profile_dir}',
        f'--proxy-server=http://127.0.0.1:{int(browser_port)}',
        f'--proxy-bypass-list={";".join(bypass_list)}',
        '--disable-quic',
        '--force-webrtc-ip-handling-policy=disable_non_proxied_udp',
        f'--host-resolver-rules={resolver_rules}',
        '--no-first-run',
        '--no-default-browser-check',
    ]
    if (sys_platform or sys.platform) == 'darwin':
        args.append('--use-mock-keychain')
    if locale:
        import clock_sync
        valid_locale = clock_sync.validate_bcp47_locale(locale)
        if valid_locale:
            args.append(f'--lang={valid_locale}')
    if cdp_port is not None and not isinstance(cdp_port, bool) and 1 <= int(cdp_port) <= 65535:
        args.extend([
            f'--remote-debugging-port={int(cdp_port)}',
            '--remote-debugging-address=127.0.0.1',
        ])
    if start_url:
        args.append(start_url)
    return args


def wait_for_proxy_port(port: int, *, timeout: float = 10.0, interval: float = 0.25) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(0.5)
        try:
            if sock.connect_ex(('127.0.0.1', int(port))) == 0:
                return True
        except OSError:
            pass
        finally:
            sock.close()
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)


def _fetch_ip_via_proxy(proxy_port: int, host: str, *, timeout: float = 8.0) -> str:
    from engine import tls_context
    ctx = tls_context()
    conn = http.client.HTTPSConnection('127.0.0.1', int(proxy_port), timeout=timeout, context=ctx)
    conn.set_tunnel(host, 443)
    try:
        conn.request('GET', '/', headers={'Host': host, 'User-Agent': 'AURELIS-Egress-Check/1.0'})
        res = conn.getresponse()
        if res.status != 200:
            raise ConnectionError(f'HTTP {res.status}')
        raw = res.read(128).decode('ascii', errors='strict').strip()
        return str(ipaddress.ip_address(raw))
    finally:
        conn.close()


def verify_egress_proxy(
    browser_port: int,
    expected_ipv4: str,
    expected_ipv6: str | None = None,
    *,
    fetcher=None,
    port_ready_check=None,
) -> dict:
    """Verify that the local fixed-egress listener is up and exits strictly from the assigned VPS IP."""
    check_port = port_ready_check or (lambda p: wait_for_proxy_port(p, timeout=0.6))
    if not check_port(browser_port):
        return {
            'status': 'proxy_not_running',
            'expected_ipv4': expected_ipv4,
            'observed_ipv4': None,
            'expected_ipv6': expected_ipv6,
            'observed_ipv6': None,
            'detail': f'本地固定出口端口 127.0.0.1:{browser_port} 未监听，请先启动 Clash Verge Rev / FlClash 并启用 AURELIS 配置。',
        }
    do_fetch = fetcher or _fetch_ip_via_proxy
    try:
        observed_v4 = do_fetch(browser_port, 'api4.ipify.org')
    except Exception as exc:
        return {
            'status': 'network_error',
            'expected_ipv4': expected_ipv4,
            'observed_ipv4': None,
            'expected_ipv6': expected_ipv6,
            'observed_ipv6': None,
            'detail': f'通过代理检测出口 IP 失败：{exc}',
        }

    observed_v6 = None
    if expected_ipv6:
        try:
            observed_v6 = do_fetch(browser_port, 'api6.ipify.org')
        except Exception:
            observed_v6 = None

    if observed_v4 != expected_ipv4:
        return {
            'status': 'ip_mismatch',
            'expected_ipv4': expected_ipv4,
            'observed_ipv4': observed_v4,
            'expected_ipv6': expected_ipv6,
            'observed_ipv6': observed_v6,
            'detail': f'出口 IP 不一致：预期 {expected_ipv4}，实测 {observed_v4}。请检查客户端是否已切换到 AURELIS 固定出口配置。',
        }

    return {
        'status': 'verified',
        'expected_ipv4': expected_ipv4,
        'observed_ipv4': observed_v4,
        'expected_ipv6': expected_ipv6,
        'observed_ipv6': observed_v6,
        'detail': f'出口校验通过：IPv4 {observed_v4}' + (f' · IPv6 {observed_v6}' if observed_v6 else ''),
    }


def launch_isolated_browser(
    browser: BrowserInfo,
    profile_dir: Path,
    browser_port: int,
    bypass_hosts: list[str] | None = None,
    *,
    start_url: str | None = None,
    timezone: str | None = None,
    locale: str | None = None,
    use_cdp_tz: bool | None = None,
    cdp_port: int | None = None,
    popen=None,
    helper_popen=None,
) -> list[str]:
    import clock_sync

    valid_tz = clock_sync.validate_iana_timezone(timezone) if timezone else None
    valid_locale = clock_sync.validate_bcp47_locale(locale) if locale else None
    want_cdp = bool(use_cdp_tz) if use_cdp_tz is not None else _is_windows()
    active_cdp_port: int | None = None
    if browser.family == 'chromium' and want_cdp and valid_tz:
        import egress_tz_helper
        active_cdp_port = int(cdp_port) if cdp_port is not None else egress_tz_helper.allocate_loopback_port()

    cmd = browser_launch_command(
        browser,
        profile_dir,
        browser_port,
        bypass_hosts,
        start_url=start_url,
        locale=valid_locale,
        cdp_port=active_cdp_port,
    )
    spawn = popen or subprocess.Popen
    child_env = _clean_env()
    if browser.family == 'firefox':
        for key in [k for k in child_env if k.upper() in ('MOZ_NO_REMOTE', 'MOZ_NEW_INSTANCE')]:
            child_env.pop(key, None)
    if valid_tz:
        child_env['TZ'] = valid_tz
    kwargs: dict = {'env': child_env}
    if _is_windows():
        kwargs['creationflags'] = getattr(subprocess, 'DETACHED_PROCESS', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    else:
        kwargs['start_new_session'] = True
        kwargs['stdin'] = subprocess.DEVNULL
        kwargs['stdout'] = subprocess.DEVNULL
        kwargs['stderr'] = subprocess.DEVNULL
    proc = spawn(cmd, **kwargs)

    if active_cdp_port is not None and valid_tz:
        import egress_tz_helper

        raw_pid = getattr(proc, 'pid', None)
        browser_pid = raw_pid if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0 else None
        helper_cmd = egress_tz_helper.find_tz_helper_command(
            active_cdp_port,
            valid_tz,
            valid_locale,
            browser_pid=browser_pid,
        )
        helper_kwargs: dict = {
            'env': _clean_env(),
            'stdin': subprocess.DEVNULL,
            'stdout': subprocess.DEVNULL,
            'stderr': subprocess.DEVNULL,
        }
        if _is_windows():
            helper_kwargs['creationflags'] = (
                getattr(subprocess, 'DETACHED_PROCESS', 0)
                | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
                | getattr(subprocess, 'CREATE_NO_WINDOW', 0)
            )
        else:
            helper_kwargs['start_new_session'] = True
        helper_spawn = helper_popen or spawn
        try:
            helper_spawn(helper_cmd, **helper_kwargs)
        except OSError:
            pass
    return cmd
