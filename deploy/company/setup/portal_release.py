"""Read the official portal version without launching or installing its package."""

import hashlib
import http.client
import io
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tempfile
import time

from engine import tls_context

HOST = 'aurelisapi.com'
PAGE_LIMIT = 4 * 1024 * 1024
PACKAGE_LIMIT = 128 * 1024 * 1024
UPGRADE_CODE = '{A9D4E1F0-7C3B-4E2A-9B18-6F5C4E3D2B10}'
VERSION = re.compile(r'(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}')

# COM's mode 0 opens just the database. A session or InstallProduct can execute
# package logic, so neither is used. Values read from the MSI stay data.
READ_MSI = r"""
$ErrorActionPreference = 'Stop'
$installer = New-Object -ComObject WindowsInstaller.Installer
$database = $installer.GetType().InvokeMember('OpenDatabase', 'InvokeMethod', $null, $installer, @($env:AURELIS_INSPECT_PACKAGE, 0))
foreach ($name in @('ProductName', 'UpgradeCode', 'ProductVersion')) {
    $query = 'SELECT `Value` FROM `Property` WHERE `Property` = ' + "'" + $name + "'"
    $view = $database.GetType().InvokeMember('OpenView', 'InvokeMethod', $null, $database, @($query))
    [void]$view.GetType().InvokeMember('Execute', 'InvokeMethod', $null, $view, $null)
    $row = $view.GetType().InvokeMember('Fetch', 'InvokeMethod', $null, $view, $null)
    if ($null -eq $row) { throw 'Missing product property' }
    $row.GetType().InvokeMember('StringData', 'GetProperty', $null, $row, @(1))
}
"""


def _receive(path, destination, limit):
    deadline = time.monotonic() + 90
    digest = hashlib.sha256()
    count = 0
    connection = http.client.HTTPSConnection(HOST, timeout=12, context=tls_context())
    try:
        connection.request('GET', path, headers={'Accept-Encoding': 'identity'})
        with connection.getresponse() as response:
            if response.status != 200:
                raise ValueError(f'官网返回 HTTP {response.status}')
            length = response.getheader('Content-Length')
            if length is not None and (not length.isdecimal() or int(length) > limit):
                raise ValueError('官网文件大小异常')
            while True:
                chunk = response.read1(min(65536, limit - count + 1))
                if not chunk:
                    break
                count += len(chunk)
                if count > limit or time.monotonic() > deadline:
                    raise ValueError('官网文件超出下载限制')
                digest.update(chunk)
                destination.write(chunk)
            if not count or (length is not None and count != int(length)):
                raise ValueError('官网下载不完整')
    finally:
        connection.close()
    return digest.hexdigest()


def _expected_hash(html, name):
    # Existing portal template renders an exact, labeled digest for each file.
    marker = rb'<strong>\s*' + re.escape(name.encode('ascii')) + rb'\s*</strong>\s*:\s*<code>\s*([0-9a-fA-F]{64})\s*</code>'
    hashes = re.findall(marker, html)
    if len(hashes) != 1:
        raise ValueError('官网未提供明确的安装包校验值')
    return hashes[0].decode('ascii').lower()


def _macos_dmg_version(package):
    import shutil
    mount_point = Path(tempfile.mkdtemp(prefix='aurelis-dmg-check-'))
    attached = False
    try:
        attach = subprocess.run(
            ['/usr/bin/hdiutil', 'attach', '-nobrowse', '-readonly', '-mountpoint', str(mount_point), str(package)],
            capture_output=True, text=True, timeout=30, check=False,
        )
        if attach.returncode != 0:
            raise ValueError('无法挂载 macOS 安装镜像')
        attached = True
        info_plist = mount_point / 'AURELIS Setup.app/Contents/Info.plist'
        if not info_plist.is_file():
            raise ValueError('官网安装包缺少 Info.plist')
        data = plistlib.loads(info_plist.read_bytes())
        if data.get('CFBundleIdentifier') != 'com.aurelisapi.setup':
            raise ValueError('官网安装包的产品或版本不匹配')
        ver = str(data.get('CFBundleShortVersionString') or '')
        if not VERSION.fullmatch(ver):
            raise ValueError('官网安装包的产品或版本不匹配')
        return ver
    finally:
        if attached:
            subprocess.run(['/usr/bin/hdiutil', 'detach', '-quiet', str(mount_point)],
                           capture_output=True, timeout=15, check=False)
        shutil.rmtree(mount_point, ignore_errors=True)


def _macos_pkg_version(package):
    import shutil
    with tempfile.TemporaryDirectory(prefix='aurelis-pkg-check-') as tmp:
        expanded = Path(tmp) / 'expanded'
        subprocess.check_call(['/usr/sbin/pkgutil', '--expand-full', str(package), str(expanded)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30)
        plists = list(expanded.rglob('AURELIS Setup.app/Contents/Info.plist'))
        if len(plists) != 1:
            raise ValueError('官网安装包的产品或版本不匹配')
        data = plistlib.loads(plists[0].read_bytes())
        ver = str(data.get('CFBundleShortVersionString') or '')
        if data.get('CFBundleIdentifier') != 'com.aurelisapi.setup' or not VERSION.fullmatch(ver):
            raise ValueError('官网安装包的产品或版本不匹配')
        return ver


def _version(package):
    if os.name == 'nt':
        system_root = Path(os.environ['SystemRoot'])
        powershell = system_root / 'System32/WindowsPowerShell/v1.0/powershell.exe'
        args = [powershell, '-NoLogo', '-NoProfile', '-NonInteractive', '-Command', READ_MSI]
        env = dict(os.environ, AURELIS_INSPECT_PACKAGE=str(package))
        values = subprocess.check_output(args, text=True, timeout=20, env=env,
                                         stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW).splitlines()
        valid = (len(values) == 3 and values[0] == 'AURELIS Setup' and values[1].upper() == UPGRADE_CODE)
    elif sys.platform == 'darwin':
        suffix = Path(package).suffix.lower()
        if suffix == '.dmg':
            return _macos_dmg_version(package)
        if suffix == '.pkg':
            return _macos_pkg_version(package)
        raise ValueError('不支持的 macOS 安装包格式')
    else:
        executable = '/usr/bin/dpkg-deb'
        # One field per invocation makes the output independent of field order.
        values = [subprocess.check_output([executable, '-f', package, field], text=True, encoding='ascii',
                                          timeout=15, stderr=subprocess.PIPE).strip()
                  for field in ('Package', 'Version')]
        valid = values[0] == 'aurelis-setup'
    if not valid or not VERSION.fullmatch(values[-1]):
        raise ValueError('官网安装包的产品或版本不匹配')
    return values[-1]


def public_version():
    """Return the verified current portal package version for this platform."""
    if os.name == 'nt':
        name = 'AURELIS-Setup.msi'
    elif sys.platform == 'darwin':
        name = 'AURELIS-Setup-arm64.dmg'
    else:
        name = 'AURELIS-Setup.deb'
    page = io.BytesIO()
    _receive('/', page, PAGE_LIMIT)
    expected = _expected_hash(page.getvalue(), name)
    with tempfile.TemporaryDirectory(prefix='aurelis-portal-version-') as directory:
        package = Path(directory) / name
        with package.open('xb') as output:
            if _receive('/downloads/' + name, output, PACKAGE_LIMIT) != expected:
                raise ValueError('官网安装包与公布的校验值不一致')
        return _version(package)
