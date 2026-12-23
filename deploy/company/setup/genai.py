"""Plan dedicated launchers for the installed Windows GenAI command-line clients."""

import base64
import json
import os
from pathlib import Path
import re
import stat
import sys
import uuid

from client_config import OVERRIDES
from configure import _redirected
from engine import (
    HOST, LINE, MODEL, UNIFIED_BASE, UNIFIED_GENAI_BASE, UNIFIED_KEY_ENV, UNIFIED_LINE,
    UnifiedAccessContext, variable,
)


_CLIENTS = {"gemini": "Gemini CLI", "agy": "Antigravity CLI"}
_UNIFIED_MODEL = re.compile(r"[A-Za-z0-9@][A-Za-z0-9._@/:-]{0,159}")


def desktop(home: Path) -> Path:
    """Resolve the active user Desktop, including Windows folder redirection."""
    if os.name != "nt" or home != Path.home():
        return home / "Desktop"

    return _known_folder("B4BFCC3A-DB2C-424C-B029-7FE99A87C641")


def program_group(home: Path) -> Path:
    """Use the same per-user Programs folder as the MSI, including redirected profiles."""
    if os.name != "nt" or home != Path.home():
        # A staging home must never write to the running user's real Start menu.
        return desktop(home)
    return _known_folder("A77F5D77-2E2B-44C3-A6A2-ABA601054A51") / "AURELIS"


def open_program_group(parent, home: Path):
    """Open the folder itself so command entries remain visible even if Start filters them."""
    from tkinter import messagebox
    from configure import ConfigError
    from fleet import guard
    try:
        folder = program_group(home)
        guard(folder / "AURELIS Setup.lnk")
        if not folder.is_dir():
            raise FileNotFoundError
        os.startfile(str(folder))
    except (OSError, ConfigError):
        messagebox.showinfo("AURELIS 工具", "暂时无法打开工具文件夹，请在接入助手中重新检测已安装的工具。", parent=parent)


def _known_folder(identifier: str) -> Path:
    import ctypes
    from ctypes import wintypes

    folder_id = uuid.UUID(identifier)
    guid = (ctypes.c_ubyte * 16).from_buffer_copy(folder_id.bytes_le)
    desktop_path = wintypes.LPWSTR()
    get_folder = ctypes.windll.shell32.SHGetKnownFolderPath
    get_folder.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.HANDLE,
                           ctypes.POINTER(wintypes.LPWSTR)]
    get_folder.restype = wintypes.LONG
    free = ctypes.windll.ole32.CoTaskMemFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = None
    try:
        # KF_FLAG_DONT_VERIFY allows resolution before the folder is created.
        if get_folder(ctypes.byref(guid), 0x4000, None, ctypes.byref(desktop_path)) < 0:
            raise OSError("Known folder location unavailable")
        value = desktop_path.value
        if not value or not Path(value).is_absolute():
            raise OSError("Known folder location invalid")
        return Path(value)
    finally:
        free(desktop_path)


def _paths(home: Path, line: str) -> tuple[dict[str, Path], Path]:
    if not home.is_absolute() or not LINE.fullmatch(line):
        raise ValueError("Invalid setup scope")
    directory = program_group(home)
    if line == UNIFIED_LINE:
        commands = {client: directory / f"AURELIS - {name}.cmd"
                    for client, name in _CLIENTS.items()}
    elif line == "personal":
        commands = {client: directory / f"AURELIS 个人额度 - {name}.cmd"
                    for client, name in _CLIENTS.items()}
    else:
        commands = {client: directory / f"AURELIS {line} - {name}.cmd"
                    for client, name in _CLIENTS.items()}
    settings = home / ".aurelis-genai" / line / "gemini" / ".gemini" / "settings.json"
    return commands, settings


def targets(home: Path, line: str) -> set[Path]:
    commands, settings = _paths(home, line)
    return {*commands.values(), settings}


def _installed(name: str, home: Path) -> Path | None:
    """Find a full command path without treating the launcher's directory as PATH."""
    directories = os.environ.get("PATH", "").split(os.pathsep)
    appdata = os.environ.get("APPDATA")
    npm_dir = Path(appdata) / "npm" if appdata else home / "AppData" / "Roaming" / "npm"
    directories.extend([str(npm_dir), str(home / ".local" / "bin")])
    for directory in directories:
        path = Path(directory.strip('"'))
        if not path.is_absolute():
            continue
        for suffix in (".exe", ".cmd"):
            command = path / (name + suffix)
            if command.is_file():
                return command
    return None


def _powershell_text(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _update_command(line):
    """Use the same user-bound launcher before applying a CLI's HOME overrides."""
    if os.name != 'nt' or 'assistant_update' not in sys.modules:
        return []
    from unified_access import locations
    archive = locations([line], True)[line] / 'setup.pyz'
    runtime = Path(sys.executable).with_name('pythonw.exe')
    # Start-Process joins the argument list, so quote the archive for Windows
    # command-line parsing as well as the outer PowerShell literal.
    args = f'-I -B "{archive}" --cli update-worker'
    return [f'try {{ Start-Process -FilePath {_powershell_text(str(runtime))} '
            f'-ArgumentList {_powershell_text(args)} -ErrorAction Stop }} catch {{}}']


def _launcher(client: str, command: Path, base: str, ids: list[str],
              key_env: str, profile: Path) -> bytes:
    ps = [
        "$ErrorActionPreference = 'Stop'",
        *_update_command(profile.parent.name),
        "$key = [Environment]::GetEnvironmentVariable(" + _powershell_text(key_env) + ", 'User')",
        "if ($key -cnotmatch '^[A-Za-z0-9._-]{16,256}$') { "
        "Write-Host 'AURELIS device authorization is missing or invalid. Run the setup file again.'; exit 2 }",
    ]
    ps.append(f"Get-ChildItem Env: | Where-Object {{ $_.Name -match '^(?:{OVERRIDES[client]})$' }} | Remove-Item")
    settings_path = profile / ".gemini" / "settings.json"
    if client == "gemini":
        ps += [
            f"if (!(Test-Path -LiteralPath {_powershell_text(str(settings_path))} -PathType Leaf)) "
            "{ Write-Host 'AURELIS Gemini CLI settings are missing. Run the setup file again.'; exit 2 }",
            "$env:GEMINI_CLI_HOME = " + _powershell_text(str(profile)),
            "$env:GEMINI_API_KEY = $key",
            "$env:GOOGLE_GEMINI_BASE_URL = " + _powershell_text(base),
            "$env:GEMINI_API_KEY_AUTH_MECHANISM = 'bearer'",
            "$env:GOOGLE_GENAI_API_VERSION = 'v1beta'",
            "$env:GEMINI_CLI_CUSTOM_HEADERS = $null",
            "$env:GOOGLE_GENAI_USE_VERTEXAI = $null",
            "$env:GOOGLE_GENAI_USE_ENTERPRISE = $null",
            "$env:GOOGLE_API_KEY = $null",
        ]
    else:
        ps += [
            "$env:AGY_LLM_GATEWAY_URL = " + _powershell_text(base),
            "$env:AGY_LLM_GATEWAY_API_KEY = $key",
            "$env:AGY_LLM_GATEWAY_WIRE_PROTOCOL = 'genai'",
            "$env:AGY_LLM_GATEWAY_MODELS = " + _powershell_text(",".join(ids)),
            "$env:AGY_LLM_GATEWAY_HEADERS = $null",
            "$env:AGY_LLM_GATEWAY_CA_CERT = $null",
        ]

    ps += [
        "$key = $null",
        f"if (!(Test-Path -LiteralPath {_powershell_text(str(command))} -PathType Leaf)) "
        "{ Write-Host 'Client location changed. Run the setup file again.'; exit 2 }",
        f"& {_powershell_text(str(command))} '--model' {_powershell_text(ids[0])}",
        "exit $LASTEXITCODE",
    ]
    # Keep paths and punctuation out of cmd parsing. This string holds public settings only.
    encoded = base64.b64encode("\r\n".join(ps).encode("utf-16-le")).decode("ascii")
    if len(encoded) > 7000:
        raise ValueError("Launcher command exceeds cmd.exe length limit")
    return (
        "@echo off\r\n"
        "rem AURELIS enterprise launcher\r\n"
        "setlocal DisableDelayedExpansion\r\n"
        f'"%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" '
        f"-NoLogo -NoProfile -EncodedCommand {encoded}\r\n"
        'if not "%ERRORLEVEL%"=="0" pause\r\n'
    ).encode("ascii")


def _compatible_path(path: Path, payload: bytes) -> bool:
    """Protect an existing file at the reserved path unless setup rendered it."""
    try:
        info = path.lstat()
        return (stat.S_ISREG(info.st_mode)
                and not _redirected(info)
                and info.st_size == len(payload) and path.read_bytes() == payload)
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _genai_gateway_root(base: str) -> str:
    if base.endswith("/v1beta"):
        return base[:-7]
    if base.endswith("/v1"):
        return base[:-3]
    raise ValueError("Invalid GenAI binding")


def plan(home: Path, base: str, ids: list[str], key_env: str,
         line: str, *, owned: frozenset[Path] = frozenset(),
         selected_clients: set[str] | None = None) -> list[tuple[str, dict[Path, bytes]]]:
    commands, settings = _paths(home, line)
    is_unified = base in (UNIFIED_BASE, UNIFIED_GENAI_BASE)
    if is_unified:
        valid_env = (
            (line == UNIFIED_LINE and key_env == UNIFIED_KEY_ENV)
            or (line == "personal" and key_env in (UNIFIED_KEY_ENV, "AURELIS_PERSONAL_API_KEY"))
        )
        if not valid_env:
            raise ValueError("Invalid GenAI binding")
        model_pattern = _UNIFIED_MODEL
    else:
        if key_env != variable(line) or not re.fullmatch(
                rf"https://{re.escape(HOST)}/connect/{LINE.pattern}/v1(?:beta)?", base):
            raise ValueError("Invalid GenAI binding")
        model_pattern = MODEL

    gateway_root = _genai_gateway_root(base)
    models = list(dict.fromkeys(model for model in ids if isinstance(model, str) and model_pattern.fullmatch(model)))
    profile = settings.parent.parent
    settings_bytes = (json.dumps({
        "security": {"auth": {"selectedType": "gemini-api-key", "enforcedType": "gemini-api-key"}},
        "advanced": {"ignoreLocalEnv": True},
        "privacy": {"usageStatisticsEnabled": False},
        "telemetry": {"enabled": False},
    }, indent=2) + "\n").encode("utf-8")

    result = []
    for client, name in _CLIENTS.items():
        if selected_clients is not None and client not in selected_clients:
            continue
        command = _installed(client, home)
        if command is None:
            continue
        files = {}
        if models:
            try:
                files[commands[client]] = _launcher(client, command, gateway_root, models, key_env, profile)
                if client == "gemini":
                    files[settings] = settings_bytes
            except ValueError:
                files = {}
            # A kept settings file belongs to this private profile. Setup merges into it.
            if not all(path == settings or path in owned or _compatible_path(path, payload)
                       for path, payload in files.items()):
                files = {}
        result.append((name, files))
    return result


def plan_unified(home: Path, context: UnifiedAccessContext, *,
                 owned: frozenset[Path] = frozenset(),
                 selected_clients: set[str] | None = None) -> list[tuple[str, dict[Path, bytes]]]:
    """Plan GenAI CLI launchers directly from a shared UnifiedAccessContext."""
    return plan(home, context.genai_base_url, context.models_for("genai"),
                context.key_env, context.profile_id, owned=owned, selected_clients=selected_clients)
