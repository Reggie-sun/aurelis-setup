"""Local setup checks and one platform-funded diagnostic request."""
import hashlib
import json
from pathlib import Path
import shutil
import sys
import threading
import uuid

import engine
import repair

RESCAN = 'rescan'
DEPENDENCIES = '未检测到完整的 Node.js 和 npm。如果目标应用依赖它们，请检查安装和 PATH。'
UNAVAILABLE = '平台诊断暂不可用，请稍后再试或联系 AURELIS 售后。'
REPORT = '未找到可安全自动修复的原因。请联系 AURELIS 售后。'
_lock = threading.Lock()


class DiagnosticKey(str):
    """Carry consent for this run. The support transport never receives this value."""

    used = False


def needs_agent(code, key):
    return code == 'INTERNAL' and isinstance(key, DiagnosticKey) and not key.used


def _device():
    identity = None
    if sys.platform == 'win32':
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Microsoft\Cryptography',
                                0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as registry:
                identity = str(uuid.UUID(winreg.QueryValueEx(registry, 'MachineGuid')[0]))
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    elif sys.platform == 'darwin':
        try:
            import macos_support
            identity = macos_support.hardware_uuid()
        except Exception:
            identity = None
    else:
        try:
            candidate = Path('/etc/machine-id').read_text(encoding='ascii').strip()
            if len(candidate) == 32 and all(char in '0123456789abcdef' for char in candidate):
                identity = candidate
        except (OSError, UnicodeError):
            pass
    if not identity:
        node = uuid.getnode()
        if node & (1 << 40):  # uuid falls back to a random multicast address.
            raise ValueError('stable support device identifier unavailable')
        identity = f'{node:012x}'
    return hashlib.sha256(b'aurelis-assistant-support-v1\x00' + identity.encode('ascii')).hexdigest()


def _choose(facts):
    # Live /api/assistant/diagnose currently accepts only windows/linux.
    wire = dict(facts)
    if wire.get('platform') == 'macos':
        wire['platform'] = 'linux'
    body = json.dumps(dict(wire, device=_device())).encode('ascii')
    conn = engine.connect_for_post(45)
    try:
        conn.request('POST', '/api/assistant/diagnose', body=body,
                     headers={'Content-Type': 'application/json'})
        response = conn.getresponse()
        if response.status != 200:
            return None
        raw = response.read(513)
        if len(raw) > 512:
            return None
        # A tuple represents a JSON object here. Keep duplicate fields visible.
        fields = json.loads(raw, object_pairs_hook=tuple)
        if type(fields) is not tuple or len(fields) != 1 or fields[0][0] != 'action':
            return None
        action = fields[0][1]
        return action if action in (RESCAN, 'dependencies', 'report') else None
    finally:
        conn.close()


def _facts(platform, stage, clients):
    return dict(platform=platform, stage=stage, client_count=min(len(clients), 32),
                has_node=bool(shutil.which('node')), has_npm=bool(shutil.which('npm')))


def _clock_issue():
    import clock_sync
    if clock_sync.check_clock_skew(timeout=4).get('skewed'):
        return '检测到系统时间偏差，请在系统设置中校准后再试。'
    return ''


def _diagnosis(facts):
    try:
        choice = _choose(facts)
    except Exception:
        return UNAVAILABLE
    if choice == RESCAN and facts['stage'] == 'detect':
        return RESCAN
    if choice == 'dependencies' and not (facts['has_node'] and facts['has_npm']):
        return DEPENDENCIES
    return REPORT if choice else UNAVAILABLE


def diagnose(code, supplied_key, *, platform, clients, stage):
    """Return fixed UI copy or the read-only rescan action."""
    with _lock:
        if not needs_agent(code, supplied_key):
            return ''
        supplied_key.used = True
    if platform not in ('linux', 'windows', 'macos') or stage not in ('detect', 'configure'):
        return ''
    try:
        return (repair.local_failure(code) or _clock_issue()
                or _diagnosis(_facts(platform, stage, clients)))
    except Exception:
        return UNAVAILABLE


def _standalone_scan(platform):
    if platform == 'windows':
        import windows_apps
        return windows_apps.detected_apps(start_apps=windows_apps.start_app_ids())
    from linux_setup import detect
    return detect(Path.home())


def troubleshoot(platform, progress):
    """Check this computer before setup and escalate only a failed discovery."""
    if platform not in ('linux', 'windows', 'macos'):
        return UNAVAILABLE
    progress('detect', '正在检查系统时间、磁盘空间和已安装的应用。')
    issue = repair.local_failure('INTERNAL') or _clock_issue()
    if issue:
        return issue
    try:
        clients = repair.scan_clients(_standalone_scan, platform)
    except Exception:
        progress('diagnose', '正在向 AURELIS 售后发送环境摘要。')
        result = _diagnosis(_facts(platform, 'detect', ()))
        if result != RESCAN:
            return result
        progress('repair', '正在重新检测已安装的应用。')
        try:
            clients = _standalone_scan(platform)
        except Exception:
            return REPORT
    if not clients:
        return '未检测到可接入的应用。请先安装需要使用的 AI 应用。'
    return f'本地检查完成，已检测到 {len(clients)} 个可接入应用。需要配置时可返回填写授权码。'
