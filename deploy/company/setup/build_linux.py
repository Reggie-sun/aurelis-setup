"""Build personal and enterprise Linux packages without embedding credentials."""
import argparse
import json
from pathlib import Path
import subprocess
import tempfile
import zipfile

import toml_compat
toml_compat.install()

from build import HERE, merge_source
from engine import LINE, catalog_route, line_features
from linux_project_view import project_status_source
from linux_desktop_entry import ASSISTANT_ID, desktop_entry


def archive(target, line, catalog, *, local=False):
    if not LINE.fullmatch(line):
        raise ValueError('invalid line')
    route = catalog_route(catalog, line, 'local' if local else 'linux')
    features = {name: list(value) if isinstance(value, tuple) else value
                for name, value in line_features(catalog, line, route).items()}
    return _archive(target, f'main({line!r}, {route!r}, {merge_source()!r}, {local}, features={features!r})')


def personal_archive(target):
    return _archive(target, f'main(PERSONAL_LINE, None, {merge_source()!r}, personal=True)')


def universal_archive(target, catalog=None):
    if catalog:
        from unified_access import public_catalogs
        public = public_catalogs(catalog, 'linux')
        start = f'linux_main({merge_source()!r}, {public!r})'
    else:
        start = f'linux_main({merge_source()!r}, None)'
    return _archive(target, start, universal=True)


def _archive(target, start, *, universal=False):
    # A release snapshot can carry its own readers outside the full workspace.
    retained = HERE.parents[2] / 'skills/aurelis-relay-optimize/scripts'
    readers = []
    for name in ("project_task_status", "project_task_phase"):
        source = retained / (name + '.py') if retained.is_dir() else project_status_source(name)
        if not source or not source.is_file():
            raise FileNotFoundError(f"Missing required project reader: {name}")
        readers.append(source)
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, 'w') as bundle:
        for name in ('toml_compat', 'ui_theme', 'macos_support', 'onboarding', 'app_center', 'aurelis_image', 'aurelis_image_mcp', 'aurelis_web_search_mcp', 'image_integration', 'newmax_profile', 'newmax_session', 'workbuddy_profile', 'workbuddy_session', 'client_scan', 'codex_handoff_catalog', 'coexist', 'clock_sync', 'engine', 'configure', 'repair', 'fleet', 'profiles', 'linux_apps',
                     'linux_profiles', 'linux_setup', 'linux_connection', 'linux_cli', 'linux_chatgpt', 'linux_agy',
                     'linux_project_view', 'linux_effort', 'gpt_messages_continue', 'linux_continue', 'linux_codex_handoff',
                     'client_config', 'linux_sandbox', 'model_catalog', 'personal_catalog',
                     'egress_profile', 'egress_interface', 'egress_clients', 'egress_core', 'egress_browser',
                     'egress_tz_helper', 'egress_setup', 'egress_ui', 'unix_downloads'):
            path = HERE / (name + '.py')
            bundle.writestr(zipfile.ZipInfo(path.name), path.read_bytes())
        for name in ('__init__.py', '_parser.py', '_re.py', '_types.py'):
            bundle.writestr(zipfile.ZipInfo(f'_tomli/{name}'), (HERE / '_tomli' / name).read_bytes())
        if universal:
            from model_catalog import bundle_directory
            bundle_directory(bundle)
            from build_claude_local import bundle_local
            bundle_local(bundle, 'linux')
            for module in ('unified_access', 'linux_desktop_entry'):
                bundle.writestr(zipfile.ZipInfo(module + '.py'), (HERE / (module + '.py')).read_bytes())
        for source in readers:
            bundle.writestr(zipfile.ZipInfo(source.name), source.read_bytes())
        from linux_codex_handoff import ASSETS
        for asset in ASSETS:
            source = HERE.parent / 'codex_handoff' / asset
            bundle.writestr(zipfile.ZipInfo('codex_handoff/' + asset), source.read_bytes())
        observer = HERE / 'linux_pi_observation.mjs'
        bundle.writestr(zipfile.ZipInfo(observer.name), observer.read_bytes())
        brand_png = HERE / 'assets' / 'aurelis.png'
        if brand_png.is_file():
            bundle.writestr(zipfile.ZipInfo('assets/aurelis.png'), brand_png.read_bytes())
        imports = '''import toml_compat
toml_compat.install()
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
''' + (
            'from unified_access import linux_main' if universal else 'from linux_setup import main, PERSONAL_LINE'
        )
        if universal:
            import build_update
            build_update.bundle(bundle)
            if start.endswith(', None)'):
                imports = build_update.BOOT + imports
            imports += '\nfrom linux_desktop_entry import finish_gui'
            start = f'finish_gui({start})'
        bundle.writestr(zipfile.ZipInfo('__main__.py'), f'{imports}\nraise SystemExit({start})\n')
    return target


def package(folder, line, catalog):
    if not LINE.fullmatch(line):
        raise ValueError('invalid line')
    return _package(folder / line / 'AURELIS-Setup.deb', 'aurelis-setup-' + line,
                    f'AURELIS 接入 · {line}', f'AURELIS per-user enterprise client setup for {line}',
                    lambda target: archive(target, line, catalog))


def personal_package(folder):
    return _package(folder / 'AURELIS-Setup.deb', 'aurelis-personal-setup',
                    'AURELIS 接入 · 个人额度', 'AURELIS per-user personal client setup',
                    personal_archive, version='1.2.2')


def universal_package(folder, catalog=None):
    from assistant_update import VERSION
    version = '1.3.0' if catalog else VERSION
    return _package(folder / 'AURELIS-Setup.deb', 'aurelis-setup',
                    'AURELIS 接入', 'AURELIS per-user client setup',
                    lambda target: universal_archive(target, catalog), version=version)


def _package(output, name, title, description, build_archive, *, version='1.2.9'):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / 'package'
        app = Path('usr/share') / name / 'setup.pyz'
        build_archive(root / app)
        (root / 'DEBIAN').mkdir()
        requirements = 'python3 (>= 3.10), python3-tk, libglib2.0-bin, xdg-utils'
        if name == 'aurelis-setup':
            prerm = root / 'DEBIAN/prerm'
            prerm.write_bytes((HERE / 'linux_prerm.py').read_bytes())
            prerm.chmod(0o755)
            # HTTPS downloads and signed updates use the OS trust store and OpenSSL.
            requirements += ', ca-certificates, openssl'
            # A virtual terminal provider can be Zutty without its bitmap fonts.
            requirements += '\nRecommends: xterm, fonts-wqy-zenhei | fonts-noto-cjk'
        (root / 'DEBIAN/control').write_text(f'''Package: {name}
Version: {version}
Architecture: all
Section: utils
Priority: optional
Maintainer: AURELIS
Depends: {requirements}
Description: {description}
''')
        command = root / 'usr/bin' / name
        command.parent.mkdir(parents=True)
        command.write_text(f'#!/bin/sh\nexec /usr/bin/python3 -I "/{app}" --cli "$@"\n', encoding='utf-8')
        command.chmod(0o755)
        menu = root / 'usr/share/applications'
        menu.mkdir()
        entries = {name + '.desktop': desktop_entry(title, f'/{app}')}
        if name == 'aurelis-setup':
            title = 'AURELIS 接入助手'
            entries[ASSISTANT_ID] = desktop_entry(title, f'/{app}')
            # Existing favorites retain their ID, while a clean menu lists one assistant.
            entries[name + '.desktop'] = desktop_entry(title, f'/{app}', hidden=True)
        for filename, content in entries.items():
            (menu / filename).write_text(content, encoding='utf-8')
        icon_files = []
        brand_png = HERE / 'assets' / 'aurelis.png'
        if name == 'aurelis-setup' and brand_png.is_file():
            icon_dst = root / 'usr/share/icons/hicolor/256x256/apps/aurelis-setup.png'
            icon_dst.parent.mkdir(parents=True, exist_ok=True)
            icon_dst.write_bytes(brand_png.read_bytes())
            icon_files.append(icon_dst)
        # The package payload is public. Keep the enclosing temporary directory private.
        for directory in (root, *(path for path in root.rglob('*') if path.is_dir())):
            directory.chmod(0o755)
        for public_file in (root / app, root / 'DEBIAN/control', *(menu / filename for filename in entries), *icon_files):
            public_file.chmod(0o644)
        output.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(['dpkg-deb', '--root-owner-group', '--build', str(root), str(output)], check=True)
        return output


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('line', nargs='*')
    parser.add_argument('--catalogs', type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--personal', action='store_true')
    mode.add_argument('--universal', action='store_true')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    if args.personal:
        if args.line or args.catalogs is not None:
            parser.error('--personal cannot be combined with line IDs or --catalogs')
        print(personal_package(args.out))
        raise SystemExit(0)
    if args.universal:
        if args.line or args.catalogs is not None:
            if not args.line or args.catalogs is None:
                parser.error('line IDs and --catalogs must be supplied together for legacy catalog builds')
            from unified_access import load_catalogs
            catalog = load_catalogs(args.catalogs, args.line, 'linux')
        else:
            catalog = None
        print(universal_package(args.out, catalog))
        raise SystemExit(0)
    if not args.line or args.catalogs is None:
        parser.error('line IDs and --catalogs are required for enterprise packages')
    for line in args.line:
        if not LINE.fullmatch(line):
            parser.error('Invalid line')
        print(package(args.out, line, json.loads((args.catalogs / (line + '.json')).read_bytes())))
