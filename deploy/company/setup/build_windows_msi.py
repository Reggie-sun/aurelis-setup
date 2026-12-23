"""Build a pure per-user Windows Installer (AURELIS-Setup.msi) with zero unsigned PE shells.

Bundles ONLY:
  - Official PSF-signed Python 3.13.17 x64 runtime + Tcl/Tk (installed to %LOCALAPPDATA%\\AURELIS\\Runtime\\python-3.13.17-amd64-1\\)
  - Pure-Python universal setup.pyz + optional brand aurelis.ico (installed to %LOCALAPPDATA%\\AURELIS\\App\\)

Also optionally emits the companion zero-block PowerShell installer bundle:
  - setup.pyz
  - python-3.13.17-amd64-1.zip (deterministic ZIP of the exact PSF-signed runtime)
  - install.ps1 (strictly SHA-256 pinned to setup.pyz + runtime ZIP)
"""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import uuid
import xml.etree.ElementTree as ET
import zipfile

from build import HERE
from build_windows import RUNTIME_NAME, make_application, prepare_runtime

WIX_NS = 'http://schemas.microsoft.com/wix/2006/wi'
UPGRADE_CODE = 'A9D4E1F0-7C3B-4E2A-9B18-6F5C4E3D2B10'
from assistant_update import VERSION as MSI_VERSION
PRODUCT_NAME = 'AURELIS Setup'
MANUFACTURER = 'AURELIS'
SHORTCUT_NAME = 'AURELIS Setup'
SHORTCUT_DESC = 'AURELIS One-Click Setup'
ICON_ID = 'AurelisIcon.ico'
DEFAULT_ICON_PATH = HERE / 'assets' / 'aurelis.ico'
GUID_NAMESPACE = uuid.UUID('6b8a2f7e-4c1d-5b9a-8e3f-1a2b3c4d5e6f')


def deterministic_guid(key: str) -> str:
    return str(uuid.uuid5(GUID_NAMESPACE, key)).upper()


def _wix_id(prefix: str, key: str) -> str:
    digest = hashlib.sha256(key.encode('utf-8')).hexdigest()[:16]
    return f'{prefix}_{digest}'


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def build_runtime_zip(runtime_dir: Path, out_zip: Path) -> str:
    """Create a deterministic ZIP of the prepared PSF-signed Python runtime."""
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    files = sorted(p for p in runtime_dir.rglob('*') if p.is_file())
    with zipfile.ZipFile(out_zip, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for fpath in files:
            rel = fpath.relative_to(runtime_dir).as_posix()
            zi = zipfile.ZipInfo(rel, date_time=(2026, 1, 1, 0, 0, 0))
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = 0o644 << 16
            zf.writestr(zi, fpath.read_bytes())
    return _sha256(out_zip)


def render_install_ps1(
    *,
    runtime_zip_sha256: str,
    setup_pyz_sha256: str,
    default_base_url: str = 'https://aurelisapi.com/downloads',
    icon_sha256: str = '',
) -> str:
    template = (HERE / 'windows_install.ps1.in').read_text(encoding='utf-8')
    return (
        template
        .replace('@RUNTIME_NAME@', RUNTIME_NAME)
        .replace('@RUNTIME_ZIP_NAME@', f'{RUNTIME_NAME}.zip')
        .replace('@RUNTIME_ZIP_SHA256@', runtime_zip_sha256)
        .replace('@SETUP_PYZ_SHA256@', setup_pyz_sha256)
        .replace('@ICON_SHA256@', icon_sha256)
        .replace('@DEFAULT_BASE_URL@', default_base_url.rstrip('/'))
    )


def _resolve_icon(icon_path: Path | None) -> Path | None:
    if icon_path is not None:
        candidate = Path(icon_path)
        return candidate if candidate.is_file() else None
    return DEFAULT_ICON_PATH if DEFAULT_ICON_PATH.is_file() else None


def generate_wxs(
    runtime_dir: Path,
    setup_pyz: Path,
    *,
    version: str = MSI_VERSION,
    icon_path: Path | None = None,
) -> str:
    """Generate a per-user WiX v3 source document compatible with wixl and WiX Toolset."""
    resolved_icon = _resolve_icon(icon_path)
    ET.register_namespace('', WIX_NS)
    wix = ET.Element(f'{{{WIX_NS}}}Wix')

    product = ET.SubElement(
        wix,
        f'{{{WIX_NS}}}Product',
        {
            'Id': '*',
            'Name': PRODUCT_NAME,
            'Language': '1033',
            'Codepage': '1252',
            'Version': version,
            'Manufacturer': MANUFACTURER,
            'UpgradeCode': UPGRADE_CODE,
        },
    )
    ET.SubElement(
        product,
        f'{{{WIX_NS}}}Package',
        {
            'InstallerVersion': '200',
            'Compressed': 'yes',
            'InstallScope': 'perUser',
            'Description': PRODUCT_NAME,
            'Manufacturer': MANUFACTURER,
            'Comments': 'Official PSF-signed Python 3.13.17 runtime and pure-Python AURELIS Setup',
        },
    )
    ET.SubElement(
        product,
        f'{{{WIX_NS}}}MajorUpgrade',
        {
            'DowngradeErrorMessage': 'A newer version of AURELIS Setup is already installed.',
            'AllowSameVersionUpgrades': 'yes',
        },
    )
    ET.SubElement(
        product,
        f'{{{WIX_NS}}}Media',
        {
            'Id': '1',
            'Cabinet': 'aurelis.cab',
            'EmbedCab': 'yes',
        },
    )

    if resolved_icon is not None:
        ET.SubElement(
            product,
            f'{{{WIX_NS}}}Icon',
            {
                'Id': ICON_ID,
                'SourceFile': str(resolved_icon.resolve()),
            },
        )

    props = [
        ('ARPURLINFOABOUT', 'https://aurelisapi.com/'),
        ('ARPHELPLINK', 'https://aurelisapi.com/access'),
        ('ARPNOMODIFY', '1'),
        ('ARPNOREPAIR', '1'),
    ]
    if resolved_icon is not None:
        props.append(('ARPPRODUCTICON', ICON_ID))
    for prop_id, prop_val in props:
        ET.SubElement(product, f'{{{WIX_NS}}}Property', {'Id': prop_id, 'Value': prop_val})

    # Root directory layout:
    #   %LOCALAPPDATA%\AURELIS\Runtime\python-3.13.17-amd64-1\...
    #   %LOCALAPPDATA%\AURELIS\App\setup.pyz  (kept separate from Setup\<line>\ per-line bindings!)
    #   Desktop\AURELIS Setup.lnk
    #   Start Menu\Programs\AURELIS\AURELIS Setup.lnk
    target_dir = ET.SubElement(product, f'{{{WIX_NS}}}Directory', {'Id': 'TARGETDIR', 'Name': 'SourceDir'})
    local_app = ET.SubElement(target_dir, f'{{{WIX_NS}}}Directory', {'Id': 'LocalAppDataFolder'})
    aurelis_dir = ET.SubElement(local_app, f'{{{WIX_NS}}}Directory', {'Id': 'AURELISDIR', 'Name': 'AURELIS'})
    runtime_root = ET.SubElement(aurelis_dir, f'{{{WIX_NS}}}Directory', {'Id': 'RUNTIMEROOT', 'Name': 'Runtime'})
    python_dir = ET.SubElement(runtime_root, f'{{{WIX_NS}}}Directory', {'Id': 'PYTHONDIR', 'Name': RUNTIME_NAME})
    app_dir = ET.SubElement(aurelis_dir, f'{{{WIX_NS}}}Directory', {'Id': 'APPDIR', 'Name': 'App'})

    desktop_dir = ET.SubElement(target_dir, f'{{{WIX_NS}}}Directory', {'Id': 'DesktopFolder'})
    prog_menu = ET.SubElement(target_dir, f'{{{WIX_NS}}}Directory', {'Id': 'ProgramMenuFolder'})
    menu_dir = ET.SubElement(prog_menu, f'{{{WIX_NS}}}Directory', {'Id': 'AURELISMENUDIR', 'Name': 'AURELIS'})

    component_ids: list[str] = []

    def add_hkcu_keypath(comp_el: ET.Element, reg_name: str) -> None:
        ET.SubElement(
            comp_el,
            f'{{{WIX_NS}}}RegistryValue',
            {
                'Root': 'HKCU',
                'Key': r'Software\AURELIS\Setup\Components',
                'Name': reg_name,
                'Type': 'integer',
                'Value': '1',
                'KeyPath': 'yes',
            },
        )

    def populate_runtime_dir(src_dir: Path, dir_el: ET.Element, rel_dir: str, dir_id: str) -> None:
        files = sorted(p for p in src_dir.iterdir() if p.is_file())
        subdirs = sorted(p for p in src_dir.iterdir() if p.is_dir())

        comp_key = f'runtime-dir:{rel_dir or "."}'
        comp_id = _wix_id('CmpRt', comp_key)
        comp = ET.SubElement(
            dir_el,
            f'{{{WIX_NS}}}Component',
            {'Id': comp_id, 'Guid': deterministic_guid(comp_key), 'Win64': 'yes'},
        )
        add_hkcu_keypath(comp, comp_id)
        for fpath in files:
            rel_file = f'{rel_dir}/{fpath.name}' if rel_dir else fpath.name
            file_id = 'PythonwExe' if rel_file == 'pythonw.exe' else _wix_id('FilRt', rel_file)
            ET.SubElement(
                comp,
                f'{{{WIX_NS}}}File',
                {
                    'Id': file_id,
                    'Name': fpath.name,
                    'Source': str(fpath.resolve()),
                },
            )
        ET.SubElement(comp, f'{{{WIX_NS}}}RemoveFolder', {'Id': f'Rm_{dir_id}', 'On': 'uninstall'})
        component_ids.append(comp_id)

        for sub in subdirs:
            sub_rel = f'{rel_dir}/{sub.name}' if rel_dir else sub.name
            sub_id = _wix_id('DirRt', sub_rel)
            sub_el = ET.SubElement(dir_el, f'{{{WIX_NS}}}Directory', {'Id': sub_id, 'Name': sub.name})
            populate_runtime_dir(sub, sub_el, sub_rel, sub_id)

    populate_runtime_dir(runtime_dir, python_dir, '', 'PYTHONDIR')

    # Universal launcher payload (pure-Python setup.pyz) + parent directory cleanup on uninstall
    setup_comp = ET.SubElement(
        app_dir,
        f'{{{WIX_NS}}}Component',
        {'Id': 'CmpSetupPyz', 'Guid': deterministic_guid('app:setup.pyz'), 'Win64': 'yes'},
    )
    add_hkcu_keypath(setup_comp, 'CmpSetupPyz')
    ET.SubElement(
        setup_comp,
        f'{{{WIX_NS}}}File',
        {
            'Id': 'SetupPyz',
            'Name': 'setup.pyz',
            'Source': str(setup_pyz.resolve()),
        },
    )
    if resolved_icon is not None:
        ET.SubElement(
            setup_comp,
            f'{{{WIX_NS}}}File',
            {
                'Id': 'AurelisIco',
                'Name': 'aurelis.ico',
                'Source': str(resolved_icon.resolve()),
            },
        )
    ET.SubElement(setup_comp, f'{{{WIX_NS}}}RemoveFolder', {'Id': 'Rm_APPDIR', 'On': 'uninstall'})
    component_ids.append('CmpSetupPyz')

    for dir_el, cid, rm_id in (
        (runtime_root, 'CmpRuntimeRootDir', 'Rm_RUNTIMEROOT'),
        (aurelis_dir, 'CmpAurelisDir', 'Rm_AURELISDIR'),
    ):
        dcomp = ET.SubElement(
            dir_el,
            f'{{{WIX_NS}}}Component',
            {'Id': cid, 'Guid': deterministic_guid(f'dir:{cid}'), 'Win64': 'yes'},
        )
        add_hkcu_keypath(dcomp, cid)
        ET.SubElement(dcomp, f'{{{WIX_NS}}}RemoveFolder', {'Id': rm_id, 'On': 'uninstall'})
        component_ids.append(cid)

    shortcut_common = {
        'Name': SHORTCUT_NAME,
        'Description': SHORTCUT_DESC,
        'Target': '[PYTHONDIR]pythonw.exe',
        'Arguments': '-B -I "[APPDIR]setup.pyz"',
        'WorkingDirectory': 'APPDIR',
    }
    if resolved_icon is not None:
        shortcut_common['Icon'] = ICON_ID

    # Desktop shortcut
    desk_comp = ET.SubElement(
        desktop_dir,
        f'{{{WIX_NS}}}Component',
        {'Id': 'CmpDesktopShortcut', 'Guid': deterministic_guid('shortcut:desktop'), 'Win64': 'yes'},
    )
    add_hkcu_keypath(desk_comp, 'CmpDesktopShortcut')
    ET.SubElement(
        desk_comp,
        f'{{{WIX_NS}}}Shortcut',
        {'Id': 'DesktopShortcut', **shortcut_common},
    )
    component_ids.append('CmpDesktopShortcut')

    # Start Menu shortcut
    menu_comp = ET.SubElement(
        menu_dir,
        f'{{{WIX_NS}}}Component',
        {'Id': 'CmpMenuShortcut', 'Guid': deterministic_guid('shortcut:startmenu'), 'Win64': 'yes'},
    )
    add_hkcu_keypath(menu_comp, 'CmpMenuShortcut')
    ET.SubElement(
        menu_comp,
        f'{{{WIX_NS}}}Shortcut',
        {'Id': 'MenuShortcut', **shortcut_common},
    )
    ET.SubElement(menu_comp, f'{{{WIX_NS}}}RemoveFolder', {'Id': 'Rm_AURELISMENUDIR', 'On': 'uninstall'})
    component_ids.append('CmpMenuShortcut')

    feature = ET.SubElement(
        product,
        f'{{{WIX_NS}}}Feature',
        {'Id': 'MainFeature', 'Title': PRODUCT_NAME, 'Level': '1'},
    )
    for cid in component_ids:
        ET.SubElement(feature, f'{{{WIX_NS}}}ComponentRef', {'Id': cid})

    # wixl can resolve Before=InstallValidate to sequence 1 (MSI error 2731).
    # Run after CostFinalize and MigrateFeatureStates, before InstallValidate.
    # Pre-uninstall cleanup (full uninstall only, skipped on MajorUpgrade):
    # stops managed Mihomo, restores WinINet proxy, clears HKCU\Run autostart,
    # removes browser shortcuts & Runtime __pycache__ BEFORE FilesInUse / RemoveFiles.
    ET.SubElement(
        product,
        f'{{{WIX_NS}}}CustomAction',
        {
            'Id': 'CleanupBeforeUninstall',
            'FileKey': 'PythonwExe',
            'ExeCommand': '-B -I "[APPDIR]setup.pyz" --uninstall-cleanup',
            'Execute': 'immediate',
            'Return': 'ignore',
            'Impersonate': 'yes',
        },
    )

    # Standard MSI Type-18 CustomAction: directly executes the installed, PSF-signed pythonw.exe.
    # Runs only on interactive fresh install (UILevel >= 3) unless AURELIS_NO_LAUNCH=1 is passed.
    ET.SubElement(
        product,
        f'{{{WIX_NS}}}CustomAction',
        {
            'Id': 'LaunchAurelisSetup',
            'FileKey': 'PythonwExe',
            'ExeCommand': '-B -I "[APPDIR]setup.pyz"',
            'Execute': 'immediate',
            'Return': 'asyncNoWait',
            'Impersonate': 'yes',
        },
    )
    seq = ET.SubElement(product, f'{{{WIX_NS}}}InstallExecuteSequence')
    # wixl 0.103 ignores MajorUpgrade.Schedule. Keep removal in the rollback
    # transaction, before ProcessComponents starts generating the install script.
    ET.SubElement(seq, f'{{{WIX_NS}}}RemoveExistingProducts', {'After': 'InstallInitialize'})
    pre_uninstall = ET.SubElement(
        seq,
        f'{{{WIX_NS}}}Custom',
        {'Action': 'CleanupBeforeUninstall', 'Sequence': '1300'},
    )
    pre_uninstall.text = 'REMOVE="ALL" AND NOT UPGRADINGPRODUCTCODE'
    custom = ET.SubElement(
        seq,
        f'{{{WIX_NS}}}Custom',
        {'Action': 'LaunchAurelisSetup', 'After': 'InstallFinalize'},
    )
    custom.text = 'NOT Installed AND NOT REMOVE AND NOT AURELIS_NO_LAUNCH AND UILevel >= 3'

    ET.indent(wix, space='  ')
    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(wix, encoding='unicode') + '\n'


def _find_wixl() -> str:
    if found := shutil.which('wixl'):
        return found
    raise FileNotFoundError('wixl not found (install msitools/wixl)')


def build_msi(
    out_dir: Path,
    workspace: Path,
    *,
    sign_mode: str = 'none',
    emit_ps1_bundle: bool = True,
    ps1_base_url: str = 'https://aurelisapi.com/downloads',
    icon_path: Path | None = None,
) -> dict[str, Path]:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    runtime_dir = workspace / 'runtime'
    setup_pyz = workspace / 'setup.pyz'
    make_application(setup_pyz, universal=True, catalog=None)
    resolved_icon = _resolve_icon(icon_path)

    wxs_path = workspace / 'aurelis-setup.wxs'
    wxs_path.write_text(
        generate_wxs(runtime_dir, setup_pyz, icon_path=resolved_icon),
        encoding='utf-8',
    )

    built_msi = workspace / 'AURELIS-Setup.msi'
    subprocess.run(
        [_find_wixl(), '-a', 'x64', '-o', str(built_msi), str(wxs_path)],
        cwd=workspace,
        check=True,
    )
    if sign_mode and sign_mode != 'none':
        import sign_windows
        sign_windows.sign_executable(built_msi, mode=sign_mode)

    target_msi = out_dir / 'AURELIS-Setup.msi'
    shutil.copyfile(built_msi, target_msi)
    outputs: dict[str, Path] = {'msi': target_msi}

    if emit_ps1_bundle:
        target_pyz = out_dir / 'setup.pyz'
        shutil.copyfile(setup_pyz, target_pyz)
        pyz_sha = _sha256(target_pyz)

        target_rt_zip = out_dir / f'{RUNTIME_NAME}.zip'
        rt_sha = build_runtime_zip(runtime_dir, target_rt_zip)

        icon_sha = ''
        if resolved_icon is not None:
            target_ico = out_dir / 'aurelis.ico'
            shutil.copyfile(resolved_icon, target_ico)
            icon_sha = _sha256(target_ico)
            outputs['icon'] = target_ico

        target_ps1 = out_dir / 'install.ps1'
        ps1_text = render_install_ps1(
            runtime_zip_sha256=rt_sha,
            setup_pyz_sha256=pyz_sha,
            default_base_url=ps1_base_url,
            icon_sha256=icon_sha,
        )
        # UTF-8 with BOM so Windows PowerShell 5.1 reliably decodes Chinese strings
        target_ps1.write_text(ps1_text, encoding='utf-8-sig', newline='\r\n')

        outputs['setup_pyz'] = target_pyz
        outputs['runtime_zip'] = target_rt_zip
        outputs['install_ps1'] = target_ps1

    return outputs


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--cache', type=Path, default=Path.home() / '.cache/aurelis-windows')
    parser.add_argument(
        '--sign-mode',
        choices=('none', 'auto', 'azure', 'pkcs12'),
        default=os.environ.get('AURELIS_SIGN_MODE', 'none'),
    )
    parser.add_argument(
        '--ps1-base-url',
        default='https://aurelisapi.com/downloads',
        help='Default download base URL embedded in install.ps1',
    )
    parser.add_argument('--no-ps1-bundle', action='store_true')
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix='aurelis-msi-build-') as directory:
        workspace = Path(directory)
        prepare_runtime(workspace, args.cache)
        outputs = build_msi(
            args.out,
            workspace,
            sign_mode=args.sign_mode,
            emit_ps1_bundle=not args.no_ps1_bundle,
            ps1_base_url=args.ps1_base_url,
        )
        for label, path in outputs.items():
            print(f'{label}: {path} ({path.stat().st_size} bytes, sha256={_sha256(path)})')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
