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


_default_json_run = _json_run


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


def _win32_if_info(iphlpapi, if_index: int) -> dict | None:
    """Query interface alias, hardware flag, connectivity, and oper status via GetIfEntry2."""
    import struct

    row = bytearray(1600)
    struct.pack_into('<I', row, 8, int(if_index))
    raw_c = (ctypes.c_char * len(row)).from_buffer(row)
    if iphlpapi.GetIfEntry2(raw_c) != 0:
        return None
    alias = bytes(row[28:542]).decode('utf-16-le').split('\x00', 1)[0]
    flags = row[1152]
    oper = struct.unpack_from('<I', row, 1156)[0]
    return {
        'alias': alias,
        'hw': bool(flags & 0x01),
        'not_connected': bool(flags & 0x10),
        'oper': oper,
    }


def _windows_uplink_win32(server: str) -> tuple[bool, str | None]:
    """Sub-millisecond Win32 iphlpapi lookup equivalent to _windows_uplink's PowerShell path."""
    import socket
    import struct

    dword = ctypes.c_uint32

    class MIB_IPFORWARDROW(ctypes.Structure):
        _fields_ = [
            ('dwForwardDest', dword),
            ('dwForwardMask', dword),
            ('dwForwardPolicy', dword),
            ('dwForwardNextHop', dword),
            ('dwForwardIfIndex', dword),
            ('dwForwardType', dword),
            ('dwForwardProto', dword),
            ('dwForwardAge', dword),
            ('dwForwardNextHopAS', dword),
            ('dwForwardMetric1', dword),
            ('dwForwardMetric2', dword),
            ('dwForwardMetric3', dword),
            ('dwForwardMetric4', dword),
            ('dwForwardMetric5', dword),
        ]

    try:
        iphlpapi = ctypes.WinDLL('iphlpapi')
        iphlpapi.GetIfEntry2.argtypes = [ctypes.c_void_p]
        iphlpapi.GetIfEntry2.restype = dword

        ip_u32 = struct.unpack('<I', socket.inet_aton(server))[0]
        best_idx = dword(0)
        if iphlpapi.GetBestInterface(ip_u32, ctypes.byref(best_idx)) != 0:
            return False, None

        info_cache: dict[int, dict | None] = {}

        def cached_info(idx: int) -> dict | None:
            if idx not in info_cache:
                info_cache[idx] = _win32_if_info(iphlpapi, idx)
            return info_cache[idx]

        best_info = cached_info(int(best_idx.value))
        if best_info is None:
            return False, None
        alias = best_info['alias']
        if not _usable_name(alias) or not _PROXY_TUN.fullmatch(alias) or best_info['hw'] is not False:
            return True, None

        size = dword(0)
        iphlpapi.GetIpForwardTable(None, ctypes.byref(size), False)
        if size.value <= 0:
            return False, None
        buf = ctypes.create_string_buffer(size.value)
        if iphlpapi.GetIpForwardTable(buf, ctypes.byref(size), False) != 0:
            return False, None
        num = struct.unpack_from('<I', buf.raw, 0)[0]
        row_sz = ctypes.sizeof(MIB_IPFORWARDROW)
        candidates: list[tuple[int, str]] = []
        for i in range(num):
            offset = 4 + i * row_sz
            if offset + row_sz > len(buf.raw):
                break
            row = MIB_IPFORWARDROW.from_buffer_copy(buf.raw, offset)
            if row.dwForwardDest != 0 or row.dwForwardMask != 0 or row.dwForwardNextHop == 0:
                continue
            metric = int(row.dwForwardMetric1)
            if metric < 0:
                continue
            info = cached_info(int(row.dwForwardIfIndex))
            if (
                info is None
                or not _usable_name(info['alias'])
                or info['hw'] is not True
                or info['oper'] != 1
                or info['not_connected']
            ):
                continue
            candidates.append((metric, info['alias']))
        return True, _select(candidates)
    except (OSError, AttributeError, ValueError, TypeError):
        return False, None


def _windows_uplink(server: str) -> str | None:
    if os.name == 'nt' and _json_run is _default_json_run:
        ok, selected = _windows_uplink_win32(server)
        if ok:
            return selected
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
