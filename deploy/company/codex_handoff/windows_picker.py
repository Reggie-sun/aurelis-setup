"""Install the grouped model picker in the preview's private Windows renderer."""

import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import sys
import time


class PrivatePipe:
    def __init__(self, app, env):
        import msvcrt

        child_read, parent_write = os.pipe()
        parent_read, child_write = os.pipe()
        try:
            handles = [msvcrt.get_osfhandle(fd) for fd in (child_read, child_write)]
            for handle in handles:
                os.set_handle_inheritable(handle, True)
            info = subprocess.STARTUPINFO(lpAttributeList={"handle_list": handles})
            self.proc = subprocess.Popen(
                [
                    str(app),
                    "--user-data-dir=" + env["CODEX_ELECTRON_USER_DATA_PATH"],
                    "--remote-debugging-pipe",
                    "--remote-debugging-io-pipes=" + ",".join(map(str, handles)),
                ],
                env=env,
                cwd=Path.cwd(),
                startupinfo=info,
                close_fds=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except BaseException:
            os.close(parent_read)
            os.close(parent_write)
            raise
        finally:
            os.close(child_read)
            os.close(child_write)

        self.incoming = parent_read
        self.outgoing = parent_write
        self.messages = queue.Queue()
        self.seq = 0
        threading.Thread(target=self.read_messages, daemon=True).start()

    def read_messages(self):
        buf = b""
        try:
            while data := os.read(self.incoming, 65536):
                buf += data
                while b"\0" in buf:
                    row, buf = buf.split(b"\0", 1)
                    msg = json.loads(row)
                    if "id" in msg:
                        self.messages.put(msg)
        except (OSError, ValueError):
            pass
        finally:
            self.messages.put(None)

    def rpc(self, method, session=None, timeout=15, **params):
        self.seq += 1
        msg = dict(id=self.seq, method=method, params=params)
        if session:
            msg["sessionId"] = session
        raw = (json.dumps(msg, ensure_ascii=True) + "\0").encode("utf-8")
        while raw:
            raw = raw[os.write(self.outgoing, raw) :]
        deadline = time.monotonic() + timeout
        while True:
            wait = max(0, deadline - time.monotonic())
            try:
                response = self.messages.get(timeout=wait)
            except queue.Empty:
                raise TimeoutError(method) from None
            if response is None:
                raise ConnectionError("App debugging pipe disconnected")
            if response["id"] != self.seq:
                continue
            if "error" in response:
                raise RuntimeError(method)
            return response["result"]

    def close(self):
        os.close(self.outgoing)
        os.close(self.incoming)


def serve(pipe, expression, ready):
    """Keep the renderer bootstrap registered for this process only."""
    attached = {}
    try:
        while pipe.proc.poll() is None:
            targets = pipe.rpc("Target.getTargets")["targetInfos"]
            pages = [
                target["targetId"]
                for target in targets
                if target["type"] == "page" and target["url"].startswith("app://-/")
            ]
            for target_id in pages:
                if target_id in attached:
                    continue
                session = pipe.rpc(
                    "Target.attachToTarget", targetId=target_id, flatten=True
                )["sessionId"]
                pipe.rpc(
                    "Page.addScriptToEvaluateOnNewDocument",
                    session=session,
                    source=expression,
                )
                result = pipe.rpc(
                    "Runtime.evaluate", session=session, expression=expression
                )
                if result.get("exceptionDetails"):
                    raise RuntimeError("Grouped model picker could not start")
                attached[target_id] = session
                ready.set()
            attached = {key: value for key, value in attached.items() if key in pages}
            time.sleep(0.8)
    except (OSError, TimeoutError, RuntimeError, KeyError):
        pass
    finally:
        pipe.close()


def launch_grouped(app, env, *, isolated=False):
    script = Path(__file__).with_name("picker_groups.js").read_text(encoding="utf-8")
    # The same target can navigate through the sign-in page. Guard the script
    # on each new document to keep it isolated to the Codex renderer.
    expression = (
        "(()=>{if(location.protocol==='app:' && location.hostname==='-'){\n"
        + ("window.__aurelisIsolatedPicker = true;\n" if isolated else "")
        + ("window.__aurelisCatalogUnavailable = true;\n"
           if not isolated and env.get("HANDOFF_MODELS") == "[]" else "")
        + script
        + "\n}})()"
    )
    pipe = PrivatePipe(app, env)
    ready = threading.Event()
    worker = threading.Thread(target=serve, args=(pipe, expression, ready))
    worker.start()
    deadline = time.monotonic() + 45
    while not ready.wait(timeout=0.2):
        if (
            not worker.is_alive()
            or pipe.proc.poll() is not None
            or time.monotonic() >= deadline
        ):
            # Only the preview instance created above is subject to this check.
            # Preserve the app if it is open while an official sign-in is in progress.
            if worker.is_alive() and pipe.proc.poll() is None:
                return False
            raise RuntimeError("Grouped model picker unavailable")
    return True


def launch_isolated():
    """Run inside the existing managed API profile without any routing shim."""
    ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    raw = subprocess.check_output(
        [str(ps), "-NoProfile", "-NonInteractive", "-Command",
         "[Console]::OutputEncoding=[Text.Encoding]::UTF8; (Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1).InstallLocation"],
        creationflags=subprocess.CREATE_NO_WINDOW, timeout=30,
    ).decode("utf-8-sig").strip()
    app = Path(raw) / "app/ChatGPT.exe"
    if not raw or not app.is_absolute() or not app.is_file():
        raise RuntimeError("Codex desktop unavailable")
    ready = launch_grouped(app, dict(os.environ), isolated=True)
    started = Path(sys.argv[2])
    (started if ready else started.with_name('grouping-delayed')).touch()


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--isolated":
    launch_isolated()
