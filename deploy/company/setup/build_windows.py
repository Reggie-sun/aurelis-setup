"""Build the single-file Windows x64 installer with bundled Python and Tk."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from urllib.request import urlopen
import zipfile

from build import HERE, merge_source
from unified_access import public_catalogs, load_catalogs
from engine import LINE, catalog_route, line_features

PYTHON = '3.13.17'
PYTHON_FILES = {
    f'python-{PYTHON}-embed-amd64.zip': '9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38',
    'amd64/tcltk.msi': 'ae3e5f9dd998b36d14655cd3444d0af906c1849c60aee40994eeb1e460a3cabf',
}
LICENSES = {
    'tcl-license.terms': (
        'https://raw.githubusercontent.com/python/cpython-source-deps/tcl-core-8.6.15.0/license.terms',
        'c0a69a2bfd757361ec7e6143973b103c90409316b49e9c88db26ad6388e79f16',
    ),
    'zlib-1.3.1-LICENSE.txt': (
        'https://raw.githubusercontent.com/madler/zlib/v1.3.1/LICENSE',
        '845efc77857d485d91fb3e0b884aaa929368c717ae8186b66fe1ed2495753243',
    ),
}
RUNTIME_NAME = f'python-{PYTHON}-amd64-1'
HANDOFF_FILES = ('windows_live.py', 'windows_picker.py', 'picker_groups.js', 'adapter.py', 'history_store.py', 'history_pages.py', 'history_view.py', 'winshim.py')
MODULES = ('ui_theme', 'macos_support', 'onboarding', 'app_center', 'aurelis_image', 'aurelis_image_mcp', 'aurelis_web_search_mcp', 'image_integration', 'newmax_profile', 'newmax_session', 'workbuddy_profile', 'workbuddy_session', 'client_scan', 'codex_handoff_catalog', 'coexist', 'clock_sync', 'windows_downloads', 'engine', 'configure', 'repair', 'launcher', 'fleet', 'profiles', 'genai',
           'windows_apps', 'windows_claude', 'windows_desktop', 'windows_dsh', 'codex_desktop_handoff', 'linux_setup', 'linux_profiles', 'linux_apps',
           'client_config', 'linux_continue', 'gpt_messages_continue', 'model_catalog', 'personal_catalog',
           'unified_access', 'egress_profile', 'egress_interface', 'egress_clients', 'egress_core', 'egress_browser',
           'egress_tz_helper', 'egress_setup', 'egress_ui')


def obtain(cache, source, expected, url=None):
    target = cache / Path(source).name
    if target.exists():
        data = target.read_bytes()
    else:
        url = url or f'https://www.python.org/ftp/python/{PYTHON}/{source}'
        with urlopen(url, timeout=45) as response:
            data = response.read(25 * 1024 * 1024 + 1)
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError(f'Invalid SHA-256 for {target}')
    if not target.exists():
        cache.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return target


def _extract_msi(msi_path: Path, target: Path) -> None:
    if extractor := shutil.which('msiextract'):
        subprocess.run([extractor, '-C', target, msi_path], check=True, stdout=subprocess.DEVNULL)
        return
    if os.name == 'nt':
        target.mkdir(parents=True, exist_ok=True)
        msi_abs, target_abs = str(msi_path.resolve()), str(target.resolve())
        sysroot = os.environ.get('SystemRoot')
        candidate = Path(sysroot) / 'System32/msiexec.exe' if sysroot and Path(sysroot).is_absolute() else None
        msiexec = str(candidate) if candidate and candidate.is_file() else 'msiexec'
        if any('"' in value for value in (msiexec, msi_abs, target_abs)):
            raise ValueError('Unsafe MSI extraction path')
        command = f'"{msiexec}"' if msiexec != 'msiexec' else 'msiexec'
        subprocess.run(
            f'{command} /a "{msi_abs}" /qn TARGETDIR="{target_abs}"',
            check=True, stdout=subprocess.DEVNULL,
        )
        return
    raise FileNotFoundError('msiextract not found')


def _makensis() -> str:
    if compiler := shutil.which('makensis'):
        return compiler
    if os.name == 'nt':
        for key in ('ProgramFiles(x86)', 'ProgramFiles'):
            if root := os.environ.get(key):
                candidate = Path(root) / 'NSIS' / 'makensis.exe'
                if candidate.is_file():
                    return str(candidate)
    raise FileNotFoundError('makensis not found')


def prepare_runtime(folder, cache):
    runtime = folder / 'runtime'
    parts = [obtain(cache, source, expected) for source, expected in PYTHON_FILES.items()]
    with zipfile.ZipFile(parts[0]) as package:
        package.extractall(runtime)
    tcl = folder / 'tcltk'
    _extract_msi(parts[1], tcl)
    for name in ('_tkinter.pyd', 'tcl86t.dll', 'tk86t.dll', 'zlib1.dll'):
        shutil.copy2(tcl / 'DLLs' / name, runtime)
    shutil.copytree(tcl / 'tcl', runtime / 'tcl', ignore=shutil.ignore_patterns('nmake', 'demos'))
    for name, (url, expected) in LICENSES.items():
        shutil.copy2(obtain(cache, name, expected, url), runtime / name)
    shutil.copytree(tcl / 'Lib/tkinter', runtime / 'tkinter')
    # Validate the assembled distribution before invoking the PE packager.
    for name in ('pythonw.exe', 'python.exe', 'python313.dll', 'python313.zip', 'python313._pth',
                 'LICENSE.txt', 'tkinter/__init__.py', 'tcl/tcl8.6/init.tcl', 'tcl/tk8.6/tk.tcl'):
        if not (runtime / name).is_file():
            raise ValueError(f'Missing Python runtime file: {name}')
    (runtime / 'completed.txt').write_text(RUNTIME_NAME, encoding='ascii')


def make_application(path, line=None, route=None, personal=False, models=(), *, universal=False, catalog=None):
    if universal:
        if line is not None or route is not None or personal or models:
            raise ValueError('invalid Windows universal installer target')
        if catalog is not None:
            catalogs = public_catalogs(catalog, 'windows')
            launch = (f'from unified_access import windows_main\n'
                      f'raise SystemExit(windows_main({merge_source()!r}, {catalogs!r}))\n')
        else:
            launch = (f'from unified_access import windows_main\n'
                      f'raise SystemExit(windows_main({merge_source()!r}, None))\n')
    else:
        valid_mode = (line == 'personal' and route is None and not models) if personal else (
            line != 'personal' and isinstance(route, str) and LINE.fullmatch(route))
        if not isinstance(line, str) or not LINE.fullmatch(line) or not valid_mode or catalog is not None:
            raise ValueError('invalid Windows installer target')
        launch = (f'from launcher import main\nraise SystemExit(main({line!r}, False, {merge_source()!r}, '
                  f'{route!r}, personal={personal!r}, windows_gpt={tuple(models)!r}))\n')
    entry = '''
import sys
if sys.argv[1:2] == ['--aurelis-image-mcp']:
    del sys.argv[1]
    from aurelis_image_mcp import main as image_main
    raise SystemExit(image_main())
if sys.argv[1:2] == ['--aurelis-web-search-mcp']:
    del sys.argv[1]
    from aurelis_web_search_mcp import main as web_search_main
    raise SystemExit(web_search_main())
if sys.argv[1:2] == ['--egress-tz-helper']:
    import egress_setup
    raise SystemExit(egress_setup.handle_egress_tz_helper_cli(sys.argv[2:]))


if sys.argv[1:] == ['--downloads']:
    import windows_downloads
    if not windows_downloads.main():
        raise SystemExit(0)
    sys.argv[1:] = []

if sys.argv[1:] == ['--self-test']:
    from inspect import signature
    import tkinter
    import tomllib
    import ssl
    import winreg

    from engine import UNIFIED_BASE, prepare_unified, tls_context
    from launcher import main
    from linux_setup import prepare_personal
    from linux_profiles import message_profile
    from model_catalog import parse_catalog
    import windows_claude
    import windows_desktop
    assert UNIFIED_BASE == 'https://aurelisapi.com/v1' and callable(prepare_unified)
    assert tls_context(load_bundled_roots=True).cert_store_stats()['x509_ca'] >= 20
    assert callable(windows_desktop.open_desktop)
    signature(main).bind(None, False, '', None, personal=False, unified=False, windows_gpt=(), initial_key=None)
    root = tkinter.Tk()
    root.withdraw()
    assert root.tk.call('info', 'patchlevel')
    root.destroy()
    raise SystemExit(0)

''' + launch
    with zipfile.ZipFile(path, 'w', compression=zipfile.ZIP_DEFLATED) as bundle:
        if universal:
            from model_catalog import bundle_directory
            bundle_directory(bundle)
            from build_claude_local import bundle_local
            bundle_local(bundle, 'windows')
            import build_update
            build_update.bundle(bundle)
            if catalog is None:
                entry = build_update.BOOT + entry
        ca_roots = HERE / 'ca-roots.pem'
        if not ca_roots.is_file():
            raise FileNotFoundError(f'Missing required CA root bundle: {ca_roots}')
        bundle.writestr(zipfile.ZipInfo('ca-roots.pem'), ca_roots.read_bytes())
        brand_ico = HERE / 'assets' / 'aurelis.ico'
        if brand_ico.is_file():
            bundle.writestr(zipfile.ZipInfo('assets/aurelis.ico'), brand_ico.read_bytes())
        for name in MODULES:
            module = name + '.py'
            bundle.writestr(zipfile.ZipInfo(module), (HERE / module).read_bytes())
        for name in HANDOFF_FILES:
            source = HERE.parent / 'codex_handoff' / name
            bundle.writestr(zipfile.ZipInfo('codex_handoff/' + name), source.read_bytes())
        bundle.writestr(zipfile.ZipInfo('__main__.py'), entry.encode('utf-8'))


def build(folder, workspace, line=None, catalog=None, *, personal=False, universal=False, sign_mode='none'):
    app = workspace / 'setup.pyz'
    if universal:
        make_application(app, line, personal=personal, universal=True, catalog=catalog)
    else:
        route = None if personal else catalog_route(catalog, line)
        models = () if personal else line_features(catalog, line, route).get('claude-gpt', ())
        make_application(app, line, route, personal, models)
    target = (folder if personal or universal else folder / line) / 'AURELIS-Setup.exe'
    target.parent.mkdir(parents=True, exist_ok=True)
    brand_ico = HERE / 'assets' / 'aurelis.ico'
    if brand_ico.is_file():
        shutil.copy2(brand_ico, workspace / 'aurelis.ico')
    script = (HERE / 'windows_setup.nsi').read_text(encoding='utf-8')
    (workspace / 'setup.nsi').write_text(script.replace('@RUNTIME_NAME@', RUNTIME_NAME), encoding='utf-8-sig')
    subprocess.run([_makensis(), '-INPUTCHARSET', 'UTF8', '-V2', 'setup.nsi'], cwd=workspace, check=True)
    built = workspace / 'AURELIS-Setup.exe'
    if sign_mode and sign_mode != 'none':
        import sign_windows
        sign_windows.sign_executable(built, mode=sign_mode)
    shutil.copyfile(built, target)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('line', nargs='*')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--cache', type=Path, default=Path.home() / '.cache/aurelis-windows')
    parser.add_argument('--catalogs', type=Path, help='Trusted release catalogs')
    parser.add_argument(
        '--sign-mode', choices=('none', 'auto', 'azure', 'pkcs12'),
        default=os.environ.get('AURELIS_SIGN_MODE', 'none'),
        help='Optional Authenticode signing mode (Azure Artifact Signing or PKCS#12)',
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--personal', action='store_true')
    mode.add_argument('--universal', action='store_true',
                      help='One unified installer for https://aurelisapi.com/v1 (optional legacy --catalogs)')
    args = parser.parse_args()
    if args.personal:
        if args.line or args.catalogs:
            parser.error('--personal cannot be combined with an enterprise catalog')
        targets = [('personal', None)]
    elif args.universal:
        if args.line or args.catalogs is not None:
            if not args.line or args.catalogs is None:
                parser.error('line IDs and --catalogs must be supplied together for legacy catalog builds')
            targets = [(None, load_catalogs(args.catalogs, args.line, 'windows'))]
        else:
            targets = [(None, None)]
    else:
        if not args.line or args.catalogs is None:
            parser.error('enterprise installers require --catalogs and line IDs')
        targets = []
        for line in args.line:
            if not LINE.fullmatch(line) or line == 'personal':
                parser.error('invalid line')
            catalog = json.loads((args.catalogs / f'{line}.json').read_bytes())
            catalog_route(catalog, line)
            targets.append((line, catalog))

    with tempfile.TemporaryDirectory(prefix='aurelis-win-build-') as directory:
        workspace = Path(directory)
        prepare_runtime(workspace, args.cache)
        for line, catalog in targets:
            print(build(args.out, workspace, line, catalog,
                        personal=args.personal, universal=args.universal, sign_mode=args.sign_mode))


if __name__ == '__main__':
    main()
