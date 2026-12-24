"""Read-only discovery of an uplink for an isolated Mihomo proxy node."""
from __future__ import annotations

import ctypes
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys


# Match the names of known local proxy tunnels, leaving ordinary VPNs alone.
_PROXY_TUN = re.compile(
    r'^(?:mihomo|meta|clash(?:[ -](?:meta|verge(?:[ -]rev)?|for[ -]windows))?'
    r'|flclash)(?:[ -](?:tun|tunnel))?(?:[ -]?\d+)?$',
    re.IGNORECASE,
)
_SYS_NET = Path('/sys/class/net')


def _usable_name(value: object) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 256
            and value == value.strip() and value not in ('.', '..')
            and not any(ord(c) < 32 or ord(c) == 127 or c in '/\\' for c in value))


def _select(candidates: list[tuple[int, str]]) -> str | None:
    """Return the sole interface at the best metric, even if it has several routes."""
    if not candidates:
        return None
    best = min(metric for metric, _ in candidates)
    names = {name for metric, name in candidates if metric == best}
    return next(iter(names)) if len(names) == 1 else None


def _json_run(args: list[str], *, windows: bool = False):
    opts = {'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0)} if windows else {}
    result = subprocess.run(
        args, capture_output=True, timeout=8, check=True, **opts,
    )
    return json.loads(result.stdout.decode('utf-8-sig'))


def _linux_physical(name: str) -> bool:
    directory = _SYS_NET / name
    try:
        return (
            (directory / 'device').exists()
            and (directory / 'type').read_text().strip() == '1'
            and (directory / 'operstate').read_text().strip() == 'up'
            and (directory / 'carrier').read_text().strip() == '1'
        )
    except OSError:
        return False


def _linux_uplink(server: str) -> str | None:
    routes = _json_run(['ip', '-j', '-4', 'route', 'get', server])
    if len(routes) != 1:
        return None
    tunnel = routes[0].get('dev')
    if (not _usable_name(tunnel) or not _PROXY_TUN.fullmatch(tunnel)
            or not (_SYS_NET / tunnel / 'tun_flags').is_file()):
        return None
    defaults = _json_run(['ip', '-j', '-4', 'route', 'show', 'table', 'main', 'default'])
    candidates = []
    for route in defaults:
        name = route.get('dev')
        metric = route.get('metric', 0)
        if (not _usable_name(name) or name == tunnel or not _linux_physical(name)
                or not isinstance(metric, int) or metric < 0
                or route.get('type', 'unicast') != 'unicast' or not route.get('gateway')
                or any(f in ('linkdown', 'dead') for f in route.get('flags', []))):
            continue
        candidates.append((metric, name))
    return _select(candidates)


def _powershell_path() -> str:
    # Resolve the installed OS binary without PATH or environment-controlled SystemRoot.
    buf = ctypes.create_unicode_buffer(32768)
    size = ctypes.windll.kernel32.GetSystemDirectoryW(buf, len(buf))
    if not 0 < size < len(buf):
        raise OSError('GetSystemDirectoryW failed')
    return str(Path(buf.value) / 'WindowsPowerShell' / 'v1.0' / 'powershell.exe')


def _windows_uplink(server: str) -> str | None:
    # server has already been canonicalized as an IPv4 address, so interpolation
    # here cannot inject PowerShell code. Import modules from the OS directory.
    script = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$env:PSModulePath = Join-Path $PSHOME 'Modules'
Import-Module NetTCPIP -ErrorAction Stop
Import-Module NetAdapter -ErrorAction Stop
$target = @(Find-NetRoute -RemoteIPAddress '""" + server + r"""' |
    Where-Object { $_.PSObject.Properties.Name -contains 'DestinationPrefix' } |
    Select-Object InterfaceIndex, InterfaceAlias)
$adapters = @(Get-NetAdapter -IncludeHidden |
    Select-Object ifIndex, Name, HardwareInterface, @{n='Status';e={[string]$_.Status}})
$defaults = @(Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' -PolicyStore ActiveStore |
    Select-Object InterfaceIndex, RouteMetric, NextHop)
$interfaces = @(Get-NetIPInterface -AddressFamily IPv4 |
    Select-Object InterfaceIndex, InterfaceMetric, @{n='ConnectionState';e={[string]$_.ConnectionState}})
@{target=$target; adapters=$adapters; defaults=$defaults; interfaces=$interfaces} |
    ConvertTo-Json -Depth 4 -Compress
"""
    data = _json_run([_powershell_path(), '-NoLogo', '-NoProfile', '-NonInteractive',
                      '-Command', script], windows=True)
    targets = data['target']
    if len(targets) != 1:
        return None
    adapters = {a['ifIndex']: a for a in data['adapters']}
    tunnel = adapters.get(targets[0]['InterfaceIndex'], {})
    alias = tunnel.get('Name')
    if (not _usable_name(alias) or not _PROXY_TUN.fullmatch(alias)
            or tunnel.get('HardwareInterface') is not False):
        return None

    interfaces = {i['InterfaceIndex']: i for i in data['interfaces']}
    candidates = []
    for route in data['defaults']:
        idx = route['InterfaceIndex']
        adapter = adapters.get(idx, {})
        interface = interfaces.get(idx, {})
        name = adapter.get('Name')
        # Windows chooses routes by route metric + interface metric.
        rm, im = route.get('RouteMetric'), interface.get('InterfaceMetric')
        if (not _usable_name(name) or adapter.get('HardwareInterface') is not True
                or adapter.get('Status') != 'Up'
                or interface.get('ConnectionState') != 'Connected'
                or not isinstance(rm, int) or not isinstance(im, int)
                or rm < 0 or im < 0 or route.get('NextHop') in ('0.0.0.0', '', None)):
            continue
        candidates.append((rm + im, name))
    return _select(candidates)


def detect_uplink(server: str, *, os_name=None) -> str | None:
    """Pick a physical interface only if the public IPv4 currently routes via a known proxy TUN."""
    if not isinstance(server, str):
        return None
    try:
        address = ipaddress.IPv4Address(server)
        if not address.is_global or address.is_multicast:
            return None
        platform = os_name or os.name
        if platform == 'nt':
            return _windows_uplink(str(address))
        if platform == 'posix' and sys.platform.startswith('linux'):
            return _linux_uplink(str(address))
        if platform == 'posix' and sys.platform == 'darwin':
            import macos_support
            return macos_support.darwin_uplink(str(address))
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError):
        return None
    return None
