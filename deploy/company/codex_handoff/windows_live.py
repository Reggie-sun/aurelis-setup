"""Windows native Codex launcher. No test providers or replay in this entry."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib

HERE = Path(__file__).resolve().parent
sys.path[:0] = [
    str(HERE),
    str(HERE / "setup" if (HERE / "setup").is_dir() else HERE.parent / "setup"),
]
# Installer subprocess receives the validated archive path from its launcher.
if os.environ.get("HANDOFF_ARCHIVE"):
    sys.path.insert(0, os.environ["HANDOFF_ARCHIVE"])
from engine import prepare_unified, saved_key, UNIFIED_KEY_ENV, SetupError, is_valid_key  # noqa: E402
from winshim import make_reader, make_shim  # noqa: E402
from windows_picker import launch_grouped  # noqa: E402

ROOT = Path(os.environ.get("HANDOFF_ROOT") or (Path(os.environ["LOCALAPPDATA"]) / "AURELIS" / "CodexSwitch"))
HOME = Path.home() / ".codex"
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def desktop():
    ps = (
        Path(os.environ["SystemRoot"])
        / "System32/WindowsPowerShell/v1.0/powershell.exe"
    )
    raw = (
        subprocess.check_output(
            [
                str(ps),
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "[Console]::OutputEncoding=[Text.Encoding]::UTF8; (Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1).InstallLocation",
            ],
            creationflags=HIDDEN,
            timeout=30,
        )
        .decode("utf-8-sig")
        .strip()
    )
    if not raw or not Path(raw).is_absolute():
        raise ValueError("请先安装微软商店版 Codex。")
    app = Path(raw) / "app/ChatGPT.exe"
    cli = app.parent / "resources/codex.exe"
    if not (app.is_file() and cli.is_file()):
        raise ValueError("请先更新微软商店版 Codex。")
    return app, cli


def check_profile():
    cfg = HOME / "config.toml"
    if cfg.exists():
        profile = tomllib.loads(cfg.read_text(encoding="utf-8-sig"))
        if (
            profile.get("model_provider") not in (None, "openai")
            or any(
                profile.get(k)
                for k in (
                    "profile",
                    "model_catalog_json",
                    "openai_base_url",
                    "chatgpt_base_url",
                )
            )
            or set(profile.get("model_providers", {})).intersection(
                ("aurelis", "openai")
            )
        ):
            raise ValueError("现有 Codex 已配置其他服务商。为保护原配置，已停止打开。")


def catalog(key):
    ctx, _, _ = prepare_unified(key, probe_v1beta=False)
    models = list(ctx.protocols["responses"])
    if not models:
        raise ValueError("当前授权码没有可供 Codex 使用的模型。")
    return models


def settings():
    folder = Path(os.environ["HANDOFF_ACCOUNT"]).resolve(strict=True)
    reader = folder / "reader.exe"
    models = json.loads(os.environ["HANDOFF_MODELS"])
    if (
        folder.parent != (ROOT / "accounts").resolve()
        or reader.is_symlink()
        or not reader.is_file()
        or (os.environ.get("HANDOFF_MANAGED") != "1" and not (folder / "access.dat").is_file())
        or not isinstance(models, list)
        or len(models) > 512
        or (not models and os.environ.get("HANDOFF_MANAGED") != "1")
        or not all(
            isinstance(m, str)
            and re.fullmatch(r"[a-zA-Z0-9@][a-zA-Z0-9._@/:-]{0,159}", m)
            for m in models
        )
    ):
        raise ValueError("请重新打开 AURELIS。")
    base = os.environ.get("HANDOFF_BASE", "https://aurelisapi.com/v1")
    if not re.fullmatch(r"https://aurelisapi[.]com/(?:connect/[a-z][a-z0-9-]{0,27}/)?v1", base):
        raise ValueError("Invalid gateway")
    config = (
        'model_providers.aurelis={name="AURELIS",base_url=' + json.dumps(base) + ','
        + 'wire_api="responses",requires_openai_auth=false,request_max_retries=0,'
        "stream_max_retries=0,auth={command="
        + json.dumps(str(reader), ensure_ascii=False)
        + "}}"
    )
    return models, config


def load_account():
    marker = ROOT / "current"
    if not marker.exists():
        return None
    name = marker.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"account-[a-z0-9_]{8}", name):
        return None
    folder = ROOT / "accounts" / name
    if folder.is_junction() or folder.is_symlink():
        return None
    return folder


def read_key(folder):
    reader = folder / "reader.exe"
    if reader.is_symlink() or not reader.is_file():
        raise ValueError("授权助手缺失。")
    key = (
        subprocess.check_output([reader], creationflags=HIDDEN, timeout=12)
        .decode("ascii")
        .strip()
    )
    if not is_valid_key(key):
        raise ValueError("请重新输入授权码。")
    return key


def bind(key, models):
    if not is_valid_key(key) or not models:
        raise ValueError("请检查授权码。")
    accounts = ROOT / "accounts"
    accounts.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(dir=accounts, prefix="account-"))
    try:
        make_reader(folder, key)
        if read_key(folder) != key:
            raise ValueError("无法保存授权。")
        make_shim(folder)
        marker = folder / "selected"
        marker.write_text(folder.name, encoding="ascii")
        marker.replace(ROOT / "current")
        return folder
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def environment(folder, cli, models):
    check_profile()
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(
            (
                "HANDOFF_",
                "CODEX_",
                "OPENAI_",
                "AURELIS_",
                "CHATGPT_",
                "PYTHON",
                "NODE_OPTIONS",
                "ELECTRON_",
            )
        )
    }
    shim = folder / "codex.exe"
    if not shim.is_file() or shim.is_symlink():
        raise ValueError("启动助手缺失。")
    user_data = ROOT / "desktop-recovery-v5" / folder.name
    user_data.mkdir(parents=True, exist_ok=True)
    env.update(
        CODEX_HOME=str(HOME),
        CODEX_ELECTRON_USER_DATA_PATH=str(user_data),
        CODEX_APP_RUNTIME_CLI_PATH=str(shim),
        CODEX_CLI_PATH=str(shim),
        CODEX_APP_SERVER_FORCE_CLI="1",
        CODEX_APP_SERVER_USE_LOCAL_DAEMON="0",
        HANDOFF_CODEX=str(cli),
        HANDOFF_PYTHON=str(Path(sys.executable).with_name("python.exe")),
        HANDOFF_ADAPTER=str(HERE / "adapter.py"),
        HANDOFF_ACCOUNT=str(folder),
        HANDOFF_MODELS=json.dumps(models, separators=(",", ":")),
        HANDOFF_LIVE="1",
    )
    for name in ("HANDOFF_ROOT", "HANDOFF_BASE", "HANDOFF_MANAGED", "HANDOFF_ARCHIVE",
                 "HANDOFF_IMAGE_MCP", "HANDOFF_IMAGE_GUIDE", "HANDOFF_PROFILE"):
        if name in os.environ:
            env[name] = os.environ[name]
    return env


def launch(folder, models):
    app, cli = desktop()
    env = environment(folder, cli, models)
    launch_grouped(app, env)


def main():
    import tkinter as tk
    from tkinter import ttk
    import threading
    import queue

    root = tk.Tk()
    root.title("AURELIS · Codex")
    root.resizable(False, False)
    screen = ttk.Frame(root, padding=30)
    screen.pack()
    ttk.Label(
        screen, text="在 Codex 里继续对话", font=("Microsoft YaHei UI", 16, "bold")
    ).pack(anchor="w")
    ttk.Label(
        screen, text="首次使用请输入授权码（AURELIS Key）。原有登录和会话会保留。"
    ).pack(anchor="w", pady=(10, 18))
    field = ttk.Entry(screen, width=58, show="•")
    field.pack(fill="x")
    field.focus_set()
    status = ttk.Label(
        screen,
        text="登录后，左上角选 Codex → 输入框下点当前模型和档位 → 再点模型名，选择「官方订阅」或「AURELIS」。",
        wraplength=430,
    )
    status.pack(anchor="w", pady=12)
    events = queue.Queue()

    def start(auto=False):
        if str(button["state"]) == "disabled":
            return
        value = field.get().strip()
        if not auto and not value:
            status.configure(text="请输入你的 AURELIS 授权码。")
            return
        button.configure(state="disabled")
        field.configure(state="disabled")
        status.configure(text="正在确认可用模型…")

        def worker():
            try:
                folder = load_account() if auto else None
                key = (
                    read_key(folder)
                    if folder
                    else (saved_key(UNIFIED_KEY_ENV) if auto else value)
                )
                if not key:
                    events.put("在上方输入授权码，打开后使用 ChatGPT 登录。")
                    return
                models = catalog(key)
                if not folder:
                    folder = bind(key, models)
                launch(folder, models)
                events.put(None)
            except SetupError as e:
                events.put(
                    "授权码未通过验证，请检查后再试。"
                    if e.code in ("AUTH_REQUIRED", "AUTH_DENIED")
                    else "无法获取模型，请检查网络后重试。"
                )
            except Exception:
                events.put(
                    "暂时无法打开，请确认已安装商店版 Codex 且使用官方登录。原配置已保留。"
                )

        threading.Thread(target=worker, daemon=True).start()
        root.after(120, finish)

    def finish():
        try:
            error = events.get_nowait()
        except queue.Empty:
            root.after(120, finish)
            return
        if not error:
            root.destroy()
            return
        field.configure(state="normal")
        button.configure(state="normal")
        status.configure(text=error)

    button = ttk.Button(screen, text="打开 Codex", command=start)
    button.pack(anchor="e", ipadx=14, ipady=5)
    root.bind("<Return>", lambda _: start())
    if "--change-key" not in sys.argv and (
        (ROOT / "current").exists() or saved_key(UNIFIED_KEY_ENV)
    ):
        start(True)
    root.mainloop()


if __name__ == "__main__":
    if "--managed" in sys.argv:
        # The parent validated the manifest, authorization hash, and official
        # profile. Recheck local profile and compile the existing stdio bridge.
        folder = Path(os.environ["HANDOFF_ACCOUNT"])
        make_shim(folder)
        models = json.loads(os.environ["HANDOFF_MODELS"])
        launch(folder, models)
        (folder / 'started').touch()
    else:
        main()
