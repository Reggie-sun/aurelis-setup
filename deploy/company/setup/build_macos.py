"""Build native Apple Silicon (arm64) macOS artifacts: .app, .dmg, and .pkg.

Bundles:
  - Verified astral-sh python-build-standalone CPython 3.13.18 arm64 + Tk 9.0 + OpenSSL 3
  - Pure-Python universal setup.pyz (with macos_support, ca-roots.pem, claude-local-macos.zip)
  - Tiny native arm64 C Mach-O launcher (zero shell startup overhead, clean Dock/Bundle identity)
"""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile

import toml_compat
toml_compat.install()

from assistant_update import VERSION
from build import HERE, merge_source
from linux_project_view import project_status_source
import macos_support

PYTHON_VERSION = '3.13.18'
RUNTIME_TARBALL = 'cpython-3.13.18+20261215-aarch64-apple-darwin-install_only_stripped.tar.gz'
RUNTIME_SHA256 = 'd48c41b0e03bb060c3a87e18b00e4b1947671fb0286fa6c9066e1637f40c82c8'
RUNTIME_URL = f'https://github.com/astral-sh/python-build-standalone/releases/download/20261215/{RUNTIME_TARBALL}'
BUNDLE_ID = 'com.aurelisapi.setup'
APP_NAME = 'AURELIS Setup'
DISPLAY_NAME = 'AURELIS 接入助手'

MODULES = (
    'toml_compat', 'ui_theme', 'macos_support', 'onboarding', 'app_center',
    'aurelis_image', 'aurelis_image_mcp', 'aurelis_web_search_mcp', 'image_integration',
    'newmax_profile', 'newmax_session', 'workbuddy_profile', 'workbuddy_session',
    'client_scan', 'codex_handoff_catalog',
    'coexist', 'clock_sync', 'engine', 'configure', 'repair', 'fleet', 'profiles',
    'linux_apps', 'linux_profiles', 'linux_setup', 'linux_connection', 'linux_cli',
    'linux_chatgpt', 'linux_agy', 'linux_project_view', 'linux_effort',
    'gpt_messages_continue', 'linux_continue', 'linux_codex_handoff',
    'client_config', 'linux_sandbox', 'model_catalog', 'personal_catalog',
    'egress_profile', 'egress_interface', 'egress_clients', 'egress_core',
    'egress_browser', 'egress_tz_helper', 'egress_setup', 'egress_ui', 'unix_downloads',
    'unified_access', 'linux_desktop_entry',
)

LAUNCHER_C = r'''
#include <mach-o/dyld.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

int main(int argc, char *argv[]) {
    char raw[PATH_MAX];
    uint32_t size = sizeof(raw);
    if (_NSGetExecutablePath(raw, &size) != 0) {
        fprintf(stderr, "AURELIS: executable path too long\n");
        return 127;
    }
    char exe[PATH_MAX];
    if (!realpath(raw, exe)) {
        fprintf(stderr, "AURELIS: failed to resolve executable path\n");
        return 127;
    }
    char *slash = strrchr(exe, '/');
    if (!slash) return 127;
    *slash = '\0'; /* Contents/MacOS */
    slash = strrchr(exe, '/');
    if (!slash) return 127;
    *slash = '\0'; /* Contents */

    char python_bin[PATH_MAX];
    char archive[PATH_MAX];
    if (snprintf(python_bin, sizeof(python_bin), "%s/Resources/runtime/bin/python3", exe) >= (int)sizeof(python_bin) ||
        snprintf(archive, sizeof(archive), "%s/Resources/setup.pyz", exe) >= (int)sizeof(archive)) {
        fprintf(stderr, "AURELIS: bundle resource path too long\n");
        return 127;
    }

    setenv("PYTHONNOUSERSITE", "1", 1);
    setenv("PYTHONDONTWRITEBYTECODE", "1", 1);

    char **child_argv = (char **)calloc((size_t)argc + 5, sizeof(char *));
    if (!child_argv) return 127;
    int idx = 0;
    child_argv[idx++] = python_bin;
    child_argv[idx++] = "-I";
    child_argv[idx++] = "-B";
    child_argv[idx++] = archive;
    for (int i = 1; i < argc; i++) {
        child_argv[idx++] = argv[i];
    }
    child_argv[idx] = NULL;
    execv(python_bin, child_argv);
    perror("AURELIS: execv python3 failed");
    return 127;
}
'''

CLI_WRAPPER = r'''#!/bin/sh
SELF="$0"
while [ -L "$SELF" ]; do
    LINK=$(readlink "$SELF")
    case "$LINK" in
        /*) SELF="$LINK" ;;
        *) SELF="$(dirname -- "$SELF")/$LINK" ;;
    esac
done
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$SELF")" && pwd)
exec "$SCRIPT_DIR/AURELIS Setup" --cli "$@"
'''

POSTINSTALL = r'''#!/bin/sh
set -eu
TARGET_ROOT="${2:-/Applications}"
APP_CLI="$TARGET_ROOT/AURELIS Setup.app/Contents/MacOS/aurelis-setup"
if [ ! -x "$APP_CLI" ]; then
    exit 0
fi
if [ "${EUID:-$(id -u)}" -eq 0 ] && [ "$TARGET_ROOT" = "/Applications" ]; then
    LINK_DIR="/usr/local/bin"
else
    LINK_DIR="$HOME/.local/bin"
fi
mkdir -p "$LINK_DIR"
ln -sf "$APP_CLI" "$LINK_DIR/aurelis-setup"
exit 0
'''


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def obtain_runtime(cache: Path) -> Path:
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / RUNTIME_TARBALL
    if not target.is_file():
        import engine
        from urllib.request import urlopen
        with urlopen(RUNTIME_URL, timeout=120, context=engine.tls_context()) as resp:
            data = resp.read(64 * 1024 * 1024 + 1)
        if hashlib.sha256(data).hexdigest() != RUNTIME_SHA256:
            raise ValueError(f'Invalid SHA-256 for {RUNTIME_TARBALL}')
        target.write_bytes(data)
    actual = _sha256_file(target)
    if actual != RUNTIME_SHA256:
        raise ValueError(f'Runtime SHA-256 mismatch: expected {RUNTIME_SHA256}, got {actual}')
    return target


def prepare_runtime(dest: Path, cache: Path) -> Path:
    tarball = obtain_runtime(cache)
    with tempfile.TemporaryDirectory(prefix='aurelis-mac-rt-') as td:
        tmp = Path(td)
        with tarfile.open(tarball, 'r:gz') as tf:
            if hasattr(tarfile, 'data_filter'):
                tf.extractall(tmp, filter='data')
            else:
                tf.extractall(tmp)
        extracted = tmp / 'python'
        if not (extracted / 'bin/python3').is_file():
            raise ValueError('Extracted Python runtime missing bin/python3')
        # Prune tests, demos, idlelib, and bytecode caches to keep .app slim.
        for rel in (
            'lib/python3.13/test',
            'lib/python3.13/idlelib',
            'lib/python3.13/turtledemo',
            'lib/python3.13/tkinter/test',
            'lib/python3.13/ensurepip',
            'include',
        ):
            shutil.rmtree(extracted / rel, ignore_errors=True)
        for cache_dir in list(extracted.rglob('__pycache__')):
            shutil.rmtree(cache_dir, ignore_errors=True)
        for pyc in list(extracted.rglob('*.pyc')):
            pyc.unlink(missing_ok=True)
        if dest.exists():
            shutil.rmtree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(extracted), str(dest))
    return dest


def universal_archive(target: Path, catalog=None) -> Path:
    retained = HERE.parents[2] / 'skills/aurelis-relay-optimize/scripts'
    readers = []
    for name in ('project_task_status', 'project_task_phase'):
        source = retained / (name + '.py') if retained.is_dir() else project_status_source(name)
        if not source or not source.is_file():
            raise FileNotFoundError(f'Missing required project reader: {name}')
        readers.append(source)

    if catalog:
        from unified_access import public_catalogs
        public = public_catalogs(catalog, 'linux')
        start = f'linux_main({merge_source()!r}, {public!r})'
    else:
        start = f'linux_main({merge_source()!r}, None)'

    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, 'w', compression=zipfile.ZIP_DEFLATED) as bundle:
        for name in MODULES:
            path = HERE / (name + '.py')
            bundle.writestr(zipfile.ZipInfo(path.name), path.read_bytes())
        for name in ('__init__.py', '_parser.py', '_re.py', '_types.py'):
            bundle.writestr(zipfile.ZipInfo(f'_tomli/{name}'), (HERE / '_tomli' / name).read_bytes())
        from model_catalog import bundle_directory
        bundle_directory(bundle)
        from build_claude_local import bundle_local
        bundle_local(bundle, 'macos')
        ca_roots = HERE / 'ca-roots.pem'
        if not ca_roots.is_file():
            raise FileNotFoundError(f'Missing required CA root bundle: {ca_roots}')
        bundle.writestr(zipfile.ZipInfo('ca-roots.pem'), ca_roots.read_bytes())
        for source in readers:
            bundle.writestr(zipfile.ZipInfo(source.name), source.read_bytes())
        from linux_codex_handoff import ASSETS
        for asset in ASSETS:
            source = HERE.parent / 'codex_handoff' / asset
            bundle.writestr(zipfile.ZipInfo('codex_handoff/' + asset), source.read_bytes())
        observer = HERE / 'linux_pi_observation.mjs'
        bundle.writestr(zipfile.ZipInfo(observer.name), observer.read_bytes())

        import build_update
        build_update.bundle(bundle)

        entry = '''import toml_compat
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
if sys.argv[1:] == ['--self-test']:
    import sqlite3
    import ssl
    import tkinter
    import tomllib
    import assistant_update
    import aurelis_web_search_mcp
    import engine
    import macos_support
    import onboarding
    import workbuddy_profile
    import workbuddy_session
    assert engine.UNIFIED_BASE == 'https://aurelisapi.com/v1'
    assert assistant_update.SYSTEM == 'macos'
    assert engine.tls_context().cert_store_stats()['x509_ca'] >= 20
    assert macos_support.is_macos()
    assert isinstance(onboarding._device(), str) and len(onboarding._device()) == 64
    r = tkinter.Tk()
    r.withdraw()
    assert r.tk.call('info', 'patchlevel')
    r.destroy()
    raise SystemExit(0)
from unified_access import linux_main
'''
        if start.endswith(', None)'):
            entry = build_update.BOOT + entry
        bundle.writestr(zipfile.ZipInfo('__main__.py'), f'{entry}raise SystemExit({start})\n')
    return target


def compile_launcher(out_binary: Path) -> Path:
    if sys.platform != 'darwin':
        raise RuntimeError('compile_launcher requires macOS with clang')
    out_binary.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='aurelis-launcher-src-') as td:
        src = Path(td) / 'launcher.c'
        src.write_text(LAUNCHER_C, encoding='utf-8')
        subprocess.run(
            ['/usr/bin/clang', '-arch', 'arm64', '-O2', '-Wall', '-Wextra',
             '-mmacosx-version-min=12.0', str(src), '-o', str(out_binary)],
            check=True,
        )
    out_binary.chmod(0o755)
    return out_binary


def _write_info_plist(plist_path: Path, version: str) -> None:
    info = {
        'CFBundleDevelopmentRegion': 'zh_CN',
        'CFBundleDisplayName': DISPLAY_NAME,
        'CFBundleExecutable': APP_NAME,
        'CFBundleIconFile': 'aurelis',
        'CFBundleIdentifier': BUNDLE_ID,
        'CFBundleInfoDictionaryVersion': '6.0',
        'CFBundleName': APP_NAME,
        'CFBundlePackageType': 'APPL',
        'CFBundleShortVersionString': version,
        'CFBundleVersion': version,
        'LSArchitecturePriority': ['arm64'],
        'LSMinimumSystemVersion': '12.0',
        'NSHighResolutionCapable': True,
        'NSRequiresAquaSystemAppearance': True,
    }
    plist_path.write_bytes(plistlib.dumps(info))


def build_app(out_dir: Path, cache: Path, *, version: str = VERSION, sign_identity: str = '-') -> Path:
    if sys.platform != 'darwin':
        raise RuntimeError('build_app requires macOS')
    out_dir.mkdir(parents=True, exist_ok=True)
    app_path = out_dir / f'{APP_NAME}.app'
    if app_path.exists():
        shutil.rmtree(app_path)
    contents = app_path / 'Contents'
    macos_dir = contents / 'MacOS'
    resources = contents / 'Resources'
    macos_dir.mkdir(parents=True)
    resources.mkdir(parents=True)

    _write_info_plist(contents / 'Info.plist', version)
    compile_launcher(macos_dir / APP_NAME)
    cli_path = macos_dir / 'aurelis-setup'
    cli_path.write_text(CLI_WRAPPER, encoding='utf-8')
    cli_path.chmod(0o755)

    universal_archive(resources / 'setup.pyz')
    prepare_runtime(resources / 'runtime', cache)
    icon_src = HERE / 'assets/aurelis.png'
    if not icon_src.is_file():
        icon_src = HERE / 'assets/aurelis.ico'
    macos_support.build_icns(icon_src, resources / 'aurelis.icns')

    subprocess.run(
        ['/usr/bin/codesign', '--force', '--deep', '--sign', sign_identity, str(app_path)],
        check=True,
    )
    subprocess.run(
        ['/usr/bin/codesign', '--verify', '--deep', '--strict', '--verbose=2', str(app_path)],
        check=True,
    )
    return app_path


def build_dmg(app_path: Path, out_dmg: Path) -> Path:
    if sys.platform != 'darwin':
        raise RuntimeError('build_dmg requires macOS')
    out_dmg.parent.mkdir(parents=True, exist_ok=True)
    if out_dmg.exists():
        out_dmg.unlink()
    with tempfile.TemporaryDirectory(prefix='aurelis-dmg-stage-') as td:
        stage = Path(td)
        staged_app = stage / app_path.name
        subprocess.run(['/usr/bin/ditto', str(app_path), str(staged_app)], check=True)
        (stage / 'Applications').symlink_to('/Applications')
        subprocess.run(
            ['/usr/bin/hdiutil', 'create', '-volname', APP_NAME,
             '-srcfolder', str(stage), '-ov', '-format', 'UDZO', str(out_dmg)],
            check=True,
        )
    subprocess.run(['/usr/bin/hdiutil', 'verify', str(out_dmg)], check=True)
    return out_dmg


def build_pkg(app_path: Path, out_pkg: Path, *, version: str = VERSION) -> Path:
    if sys.platform != 'darwin':
        raise RuntimeError('build_pkg requires macOS')
    out_pkg.parent.mkdir(parents=True, exist_ok=True)
    if out_pkg.exists():
        out_pkg.unlink()
    with tempfile.TemporaryDirectory(prefix='aurelis-pkg-stage-') as td:
        work = Path(td)
        scripts = work / 'scripts'
        scripts.mkdir()
        postinstall = scripts / 'postinstall'
        postinstall.write_text(POSTINSTALL, encoding='utf-8')
        postinstall.chmod(0o755)
        comp_pkg = work / 'aurelis-component.pkg'
        plist_path = work / 'component.plist'
        root_dir = work / 'root'
        root_dir.mkdir()
        subprocess.run(['/usr/bin/ditto', str(app_path), str(root_dir / app_path.name)], check=True)
        subprocess.run(
            ['/usr/bin/pkgbuild', '--analyze', '--root', str(root_dir), str(plist_path)],
            check=True,
        )
        # Ensure Installer never relocates onto an existing dev copy elsewhere.
        comp_info = plistlib.loads(plist_path.read_bytes())
        for entry in comp_info:
            if isinstance(entry, dict):
                entry['BundleIsRelocatable'] = False
        plist_path.write_bytes(plistlib.dumps(comp_info))
        subprocess.run(
            ['/usr/bin/pkgbuild',
             '--root', str(root_dir),
             '--component-plist', str(plist_path),
             '--install-location', '/Applications',
             '--identifier', BUNDLE_ID,
             '--version', version,
             '--scripts', str(scripts),
             str(comp_pkg)],
            check=True,
        )
        dist_xml = work / 'distribution.xml'
        dist_xml.write_text(f'''<?xml version="1.0" encoding="utf-8"?>
<installer-gui-script minSpecVersion="2">
    <title>{DISPLAY_NAME}</title>
    <options customize="never" require-scripts="false" hostArchitectures="arm64"/>
    <domains enable_anywhere="false" enable_currentUserHome="true" enable_localSystem="true"/>
    <choices-outline>
        <line choice="default">
            <line choice="{BUNDLE_ID}"/>
        </line>
    </choices-outline>
    <choice id="default"/>
    <choice id="{BUNDLE_ID}" visible="false">
        <pkg-ref id="{BUNDLE_ID}"/>
    </choice>
    <pkg-ref id="{BUNDLE_ID}" version="{version}" onConclusion="none">aurelis-component.pkg</pkg-ref>
</installer-gui-script>
''', encoding='utf-8')
        subprocess.run(
            ['/usr/bin/productbuild',
             '--distribution', str(dist_xml),
             '--package-path', str(work),
             str(out_pkg)],
            check=True,
        )
    return out_pkg


def write_checksums(out_dir: Path, files: list[Path]) -> Path:
    lines = [f'{_sha256_file(path)}  {path.name}' for path in files if path.is_file()]
    target = out_dir / 'SHA256SUMS.txt'
    target.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--universal', action='store_true', required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--cache', type=Path, default=Path.home() / '.cache/aurelis-macos')
    parser.add_argument('--version', default=VERSION)
    parser.add_argument('--sign-identity', default=os.environ.get('AURELIS_MAC_SIGN_IDENTITY', '-'))
    parser.add_argument('--archive-only', action='store_true', help='Only build setup.pyz')
    args = parser.parse_args()

    out_dir = args.out.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    if args.archive_only:
        pyz = universal_archive(out_dir / 'setup.pyz')
        print(pyz)
        return 0

    app_path = build_app(out_dir, args.cache, version=args.version, sign_identity=args.sign_identity)
    dmg_path = build_dmg(app_path, out_dir / 'AURELIS-Setup-arm64.dmg')
    pkg_path = build_pkg(app_path, out_dir / 'AURELIS-Setup-arm64.pkg', version=args.version)
    sums = write_checksums(out_dir, [app_path / 'Contents/Resources/setup.pyz', dmg_path, pkg_path])
    for item in (app_path, dmg_path, pkg_path, sums):
        print(item)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
