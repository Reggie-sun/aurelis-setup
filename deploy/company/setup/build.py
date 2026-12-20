"""Build an isolated demo or an internal, saved-device Windows pilot. No secrets."""
import argparse
import json
from pathlib import Path
import zipfile

from engine import LINE, catalog_route, line_features

HERE = Path(__file__).resolve().parent
PAGE = HERE.parents[1] / 'local/public-portal/portal-company.html'
# cmd exits before the zip data. Python runs the archive directly, even with spaces in its path.
HEADER = r'''@echo off
setlocal DisableDelayedExpansion
set "AURELIS_FILE=%~f0"
cd /d "%SystemRoot%"
py.exe -3 -I -c "import tkinter,tomllib" >nul 2>&1
if not errorlevel 1 goto launcher
python.exe -I -c "import tkinter,tomllib" >nul 2>&1
if errorlevel 1 goto missing
python.exe -I "%AURELIS_FILE%"
goto finish
:launcher
py.exe -3 -I "%AURELIS_FILE%"
:finish
if not errorlevel 1 exit /b 0
set "ISSUE=STARTUP_FAILED"
goto report
:missing
echo AURELIS requires Python 3.11+ with Tcl/Tk. Install it and reopen this file.
set "ISSUE=PYTHON_OR_TK_MISSING"
:report
set "REPORT=%TEMP%\Aurelis-%RANDOM%-%RANDOM%-%RANDOM%"
mkdir "%REPORT%" 2>nul || goto manual
> "%REPORT%\AURELIS-Repair.md" echo # AURELIS - %ISSUE%
>> "%REPORT%\AURELIS-Repair.md" echo Check Python 3.11+, tkinter and the original launcher on this Windows device. Retry once after resolving the issue. Do not request credentials, change security settings or overwrite user files. If unresolved, send only the error code to the administrator.
if exist "%REPORT%\AURELIS-Repair.md" start "" "%SystemRoot%\explorer.exe" "%REPORT%"
:manual
echo %ISSUE%. Agent: verify Python 3.11+ and tkinter availability before retrying.
pause
exit /b 2
'''


def merge_source():
    if PAGE.is_file():
        text = PAGE.read_text(encoding='utf-8')
        start = "$merge = @'\n"
        if text.count(start) != 1:
            raise ValueError('Unexpected portal merge count')
        source = text.split(start)[1].split("\n'@", 1)[0]
    else:
        standalone = HERE / 'codex_merge.py'
        if not standalone.is_file():
            raise FileNotFoundError(f'Missing portal merge source: {PAGE} or {standalone}')
        source = standalone.read_text(encoding='utf-8').rstrip('\n')
    compile(source, 'portal-merge', 'exec')
    return source


def build(folder, line, *, catalog=None):
    if not LINE.fullmatch(line):
        raise ValueError('invalid line')
    demo = catalog is None
    route = None if demo else catalog_route(catalog, line)
    if not demo:
        line_features(catalog, line, route)
    target = folder / line / ('AURELIS-Demo.cmd' if demo else 'AURELIS-Setup.cmd')
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open('wb') as file:
        file.write(HEADER.replace('\n', '\r\n').encode('ascii'))
        with zipfile.ZipFile(file, 'w') as bundle:
            for module in ('ui_theme', 'newmax_profile', 'newmax_session', 'client_scan', 'coexist', 'engine', 'configure', 'repair', 'launcher', 'fleet', 'profiles', 'genai',
                           'windows_apps', 'client_config'):
                bundle.writestr(zipfile.ZipInfo(module + '.py'), (HERE / (module + '.py')).read_bytes())
            bundle.writestr(zipfile.ZipInfo('__main__.py'),
                            f'from launcher import main\nraise SystemExit(main({line!r}, {demo}, {merge_source()!r}, {route!r}))\n')
    return target


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('line', nargs='+')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--pilot-catalogs', type=Path, help='Trusted release catalogs, internal pilot only')
    args = parser.parse_args()
    for slug in args.line:
        if not LINE.fullmatch(slug):
            parser.error('invalid line')
        catalog = None
        if args.pilot_catalogs:
            catalog = json.loads((args.pilot_catalogs / (slug + '.json')).read_bytes())
            if not isinstance(catalog, dict):
                parser.error('invalid catalog')
        print(build(args.out, slug, catalog=catalog))
