"""Run the installed Codex App with the shared grouped picker on a private pipe."""
import hashlib
import json
import os
from pathlib import Path
import re
import select
import shlex
import subprocess
import sys
import tempfile
import time
import zipfile


ASSETS = ('adapter.py', 'history_store.py', 'history_pages.py', 'history_view.py', 'picker_groups.js', 'windows_picker.py')
BASE = re.compile(r'https://aurelisapi[.]com/(?:connect/[a-z][a-z0-9-]{0,27}/)?v1')
MODEL = re.compile(r'[A-Za-z0-9@][A-Za-z0-9._@/:-]{0,159}')


def settings():
    """Adapter contract, loaded from the private launch folder."""
    models = json.loads(os.environ['HANDOFF_MODELS'])
    base = os.environ['HANDOFF_BASE']
    reader = Path(os.environ['HANDOFF_READER'])
    if (not isinstance(models, list) or len(models) > 512
            or (not models and os.environ.get('HANDOFF_MANAGED') != '1')
            or not all(isinstance(model, str) and MODEL.fullmatch(model) for model in models)):
        raise ValueError('Invalid model roster')
    if not BASE.fullmatch(base) or not reader.is_file():
        raise ValueError('Invalid gateway')
    config = ('model_providers.aurelis={name="AURELIS",base_url=' + json.dumps(base)
              + ',wire_api="responses",requires_openai_auth=false,request_max_retries=0,'
              'stream_max_retries=0,auth={command=' + json.dumps(str(reader)) + '}}')
    return models, config


def official_available(home, cli, env):
    """Only an actual paid official account and unmodified provider settings qualify."""
    import tomllib
    from configure import _read, ConfigError
    from fleet import guard
    directory = home / '.codex'
    try:
        cfg_path = directory / 'config.toml'
        guard(cfg_path)
        config = tomllib.loads((_read(cfg_path) or b'').decode('utf-8'))
        if (config.get('model_provider') not in (None, 'openai')
                or any(config.get(k) for k in ('profile', 'model_catalog_json', 'openai_base_url', 'chatgpt_base_url'))
                or any(name == 'openai' or name == 'aurelis' or name.startswith('aurelis-')
                       for name in config.get('model_providers', {}))):
            return False
        auth = directory / 'auth.json'
        guard(auth)
        if not _read(auth):
            return False
        with subprocess.Popen([str(cli), 'app-server'], env=dict(env, CODEX_HOME=str(directory)),
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, cwd=home) as proc:
            try:
                pipe = proc.stdout
                buffer = b''
                for ident, method, params in (
                    (1, 'initialize', {'clientInfo': {'name': 'aurelis', 'version': '1'}}),
                    (2, 'account/read', {'refreshToken': False}),
                ):
                    proc.stdin.write((json.dumps(dict(id=ident, method=method, params=params)) + '\n').encode())
                    proc.stdin.flush()
                    until = time.monotonic() + (15 if sys.platform == 'darwin' else 6)
                    while True:
                        if b'\n' not in buffer:
                            if not select.select([pipe], [], [], max(0, until-time.monotonic()))[0]:
                                return False
                            chunk = os.read(pipe.fileno(), 65536)
                            if not chunk:
                                return False
                            buffer += chunk
                            continue
                        row, _, buffer = buffer.partition(b'\n')
                        message = json.loads(row)
                        if message.get('id') == ident:
                            break
                    if 'error' in message:
                        return False
                account = message.get('result', {}).get('account') or {}
                return account.get('type') == 'chatgpt' and account.get('planType') in (
                    'go', 'plus', 'pro', 'team', 'business', 'enterprise', 'edu')
            finally:
                proc.terminate()
                try:
                    proc.wait(3)
                except subprocess.TimeoutExpired:
                    proc.kill()
    except (ValueError, OSError, RuntimeError, ConfigError, subprocess.SubprocessError):
        return False


def desktop_backend(home, exe):
    """Use Codex's own selected daemon release. Bundled 0.167 rejects cross-provider forks."""
    exe_path = Path(exe).resolve()
    if sys.platform == 'darwin':
        mac_candidates = (
            exe_path.parent.parent / 'Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex',
            exe_path.parent.parent / 'Resources/codex-cli/bin/codex',
            exe_path.parent.parent / 'Resources/codex',
        )
        bundled = next((p for p in mac_candidates if p.is_file()), mac_candidates[0])
    else:
        bundled = exe_path.parent / 'resources/codex'
    daemon = home / '.codex/packages/app-server-daemon'
    try:
        active = (daemon / 'current').resolve(strict=True)
        if active.parent != daemon / 'releases':
            return bundled
        if sys.platform == 'darwin':
            match = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)-(?:x86_64|aarch64)-apple-darwin', active.name)
        else:
            match = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)-(?:x86_64|aarch64)-unknown-linux-(?:musl|gnu)', active.name)
        if not match or tuple(map(int, match.groups())) < (0, 179, 0):
            return bundled
        cli = active / 'bin/codex'
        group_writable = False
        for path in (daemon.parent.parent, daemon.parent, daemon, active.parent, active, cli.parent, cli):
            st = path.lstat()
            if path.is_symlink() or st.st_uid != os.getuid() or st.st_mode & 0o002:
                return bundled
            group_writable |= bool(st.st_mode & 0o020)
        if cli.is_file() and os.access(cli, os.X_OK):
            # On group-writable installs accept only the exact tested Linux build.
            if group_writable:
                digest = hashlib.sha256()
                with cli.open('rb') as stream:
                    for block in iter(lambda: stream.read(1024 * 1024), b''):
                        digest.update(block)
                if digest.hexdigest() != 'edfc602904a8b44824d8741ee1c38574ba880734157e17181de72aa56deac316':
                    return bundled
            return cli
    except (OSError, RuntimeError):
        pass
    return bundled


def image_environment(archive, home, profile, variable, *, reader=None):
    """Build a thread-local tool from the running package and verified chat reader."""
    from client_config import tomllib
    from configure import ConfigError, _read
    from fleet import guard
    from image_integration import IMAGE_GUIDE, NAME, managed_override

    official = home / '.codex/config.toml'
    managed = profile / 'config.toml'
    try:
        for path in (official, managed):
            guard(path)
        cfg = tomllib.loads((_read(official) or b'').decode('utf-8-sig'))
        servers = cfg.get('mcp_servers', {})
        if not isinstance(servers, dict) or NAME in servers:
            return {}
        raw = _read(managed)
        if not raw:
            return {}
        override = managed_override(raw, archive, home, variable, reader,
                                    allow_missing=reader is not None,
                                    runtime=Path(getattr(__loader__, 'archive', archive)))
        if not override:
            return {}
        result = {'HANDOFF_IMAGE_MCP': json.dumps(override, ensure_ascii=False)}
        if 'developer_instructions' not in cfg:
            result['HANDOFF_IMAGE_GUIDE'] = IMAGE_GUIDE
        return result
    except (ConfigError, OSError, ValueError, TypeError, AttributeError):
        # Image registration is optional. Keep the verified paid chat launcher.
        return {}


def prepare(folder, archive, secret, key, exe, env, home, profile, base, models, *,
            variable=None, platform='linux'):
    """Reuse the existing managed key and distinguish the official and isolated launch."""
    from configure import _read
    from fleet import guard
    env = {k: v for k, v in env.items()
           if not k.upper().startswith(('HANDOFF_', 'OPENAI_', 'AURELIS_', 'CODEX_APP_SERVER_',
                                        'CHATGPT_', 'PYTHON', 'ELECTRON_', 'NODE_OPTIONS'))}
    for name in ('CODEX_CLI_PATH', 'CODEX_APP_RUNTIME_CLI_PATH', 'CODEX_ELECTRON_USER_DATA_PATH'):
        env.pop(name, None)
    cli = desktop_backend(home, exe)
    official = (secret.is_file() and cli.is_file() and BASE.fullmatch(base) and models
                and all(MODEL.fullmatch(m) for m in models)
                and official_available(home, cli, env))
    # Shortcuts keep their installed path, but the loaded launcher owns its assets.
    with zipfile.ZipFile(getattr(__loader__, 'archive', archive)) as package:
        for asset in ASSETS:
            (folder / asset).write_bytes(package.read('codex_handoff/' + asset))
        (folder / 'live.py').write_bytes(package.read('linux_codex_handoff.py'))
    # The existing API profile remains independently usable if the official account
    # is unavailable. No official credential is copied into the adapter folder.
    if not official:
        env['CODEX_HOME'] = str(profile)
        return False, env
    guard(secret)
    raw = _read(secret)
    if raw is None or raw.decode() != key or secret.stat().st_mode & 0o077:
        raise ValueError('Managed authorization missing')
    from codex_handoff_catalog import refresh_capabilities
    models, image_authorized = refresh_capabilities(base, variable, key, platform=platform)
    reader = folder / 'read-key'
    digest = hashlib.sha256(raw).hexdigest()
    reader_code = (
        'import hashlib,os,stat,sys\n'
        'fd=os.open(' + repr(str(secret)) + ', os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)\n'
        'st=os.fstat(fd)\n'
        'if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.getuid() or st.st_mode & 0o077: sys.exit(1)\n'
        'with os.fdopen(fd,"rb") as f: raw=f.read()\n'
        'if hashlib.sha256(raw).hexdigest()!=' + repr(digest) + ': sys.exit(1)\n'
        'sys.stdout.buffer.write(raw+b"\\n")\n'
    )
    reader.write_text('#!/bin/sh\nexec ' + shlex.join(
        [sys.executable, '-I', '-c', reader_code]) + '\n')
    reader.chmod(0o700)
    wrapper = folder / 'codex-handoff'
    wrapper.write_text('#!/bin/sh\nexec ' + shlex.join(
        [sys.executable, '-E', '-s', str(folder / 'adapter.py')]) + ' "$@"\n')
    wrapper.chmod(0o700)
    env.update(CODEX_HOME=str(home / '.codex'), CODEX_CLI_PATH=str(wrapper),
               CODEX_APP_RUNTIME_CLI_PATH=str(wrapper), CODEX_APP_SERVER_FORCE_CLI='1',
               CODEX_APP_SERVER_USE_LOCAL_DAEMON='0', HANDOFF_CODEX=str(cli), HANDOFF_LIVE='1',
               HANDOFF_MEMORY_UI='1', HANDOFF_MODELS=json.dumps(models), HANDOFF_BASE=base,
               HANDOFF_READER=str(reader), HANDOFF_MANAGED='1', HANDOFF_PROFILE=digest,
               HANDOFF_ROOT=str(folder.parent))
    if models and image_authorized:
        env.update(image_environment(archive, home, profile, variable, reader=reader))
    return True, env


class TargetError(RuntimeError):
    """A single CDP operation failed, possibly because its page was closed."""


class PrivatePipe:
    """Chromium inherited fd 3/4, with no listening TCP socket."""
    def __init__(self, exe, args, env):
        rd, self.outgoing = os.pipe()
        self.incoming, wr = os.pipe()
        try:
            self.proc = subprocess.Popen([
                sys.executable, '-I', '-c',
                'import fcntl,os,sys; a,b=map(int,sys.argv[1:3]);'
                'x=fcntl.fcntl(a,fcntl.F_DUPFD_CLOEXEC,5);y=fcntl.fcntl(b,fcntl.F_DUPFD_CLOEXEC,5);'
                'os.close(a);os.close(b);os.dup2(x,3);os.dup2(y,4);'
                'os.close(x);os.close(y);os.execv(sys.argv[3],sys.argv[3:])',
                str(rd), str(wr), exe, *args, '--remote-debugging-pipe'],
                pass_fds=(rd, wr), env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except BaseException:
            self.close()
            raise
        finally:
            os.close(rd)
            os.close(wr)
        self.seq = 0
        self.buffer = b''

    def rpc(self, method, session=None, **params):
        self.seq += 1
        request = dict(id=self.seq, method=method, params=params)
        if session:
            request['sessionId'] = session
        raw = json.dumps(request).encode() + b'\0'
        while raw:
            raw = raw[os.write(self.outgoing, raw):]
        until = time.monotonic() + 15
        while True:
            while b'\0' not in self.buffer:
                if not select.select([self.incoming], [], [], max(0, until-time.monotonic()))[0]:
                    raise TimeoutError(method)
                part = os.read(self.incoming, 65536)
                if not part:
                    raise RuntimeError('Desktop disconnected')
                self.buffer += part
            row, _, self.buffer = self.buffer.partition(b'\0')
            message = json.loads(row)
            if message.get('id') == self.seq:
                if 'error' in message:
                    raise TargetError(method)
                return message['result']

    def close(self):
        os.close(self.incoming)
        os.close(self.outgoing)


def serve(pipe, expression):
    """Reattach as windows change, and never terminate an open user window."""
    attached = {}
    try:
        while pipe.proc.poll() is None:
            targets = pipe.rpc('Target.getTargets')['targetInfos']
            pages = [target['targetId'] for target in targets
                     if target['type'] == 'page' and target['url'].startswith('app://-/')]
            for target_id in pages:
                if target_id in attached:
                    continue
                try:
                    session = pipe.rpc('Target.attachToTarget', targetId=target_id, flatten=True)['sessionId']
                    pipe.rpc('Page.addScriptToEvaluateOnNewDocument', session=session, source=expression)
                    result = pipe.rpc('Runtime.evaluate', session=session, expression=expression)
                    if result.get('exceptionDetails'):
                        raise RuntimeError('Grouped model picker could not start')
                    attached[target_id] = session
                except TargetError:
                    # A target can vanish between listing it and attaching. The
                    # next poll handles replacement targets.
                    continue
            attached = {target: session for target, session in attached.items() if target in pages}
            time.sleep(.8)
        return pipe.proc.returncode
    except (OSError, RuntimeError, ValueError, KeyError):
        # EOF can precede an ordinary Electron exit. If the App is still open
        # after a brief wait, explain the menu failure and keep routing assets
        # available until that process exits on its own.
        try:
            return pipe.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            print('AURELIS：模型分组连接已断开，请保存当前工作，关闭窗口后重新打开接入助手。',
                  file=sys.stderr, flush=True)
            return pipe.proc.wait()
    finally:
        pipe.close()


def launch(app, exe, args, env, key, models):
    from configure import _directory
    from fleet import guard
    root = app.root / 'codex-switch'
    guard(root)
    _directory(root)
    with tempfile.TemporaryDirectory(prefix='session-', dir=root) as directory:
        folder = Path(directory)
        env = dict(env)
        env.pop(app.name, None)
        official, clean = prepare(folder, app.archive, app.secret, key, exe, env, app.home,
                                  app.codex, app.base, models, variable=app.name,
                                  platform='local' if getattr(app, 'local', False) else (
                                      'macos' if sys.platform == 'darwin' else 'linux'))
        desktop = root / 'desktop' if official else app.root / 'codex-desktop'
        guard(desktop)
        _directory(desktop)
        args = [arg for arg in args if not arg.startswith('--user-data-dir=')]
        args.append('--user-data-dir=' + str(desktop))
        if not official:
            clean[app.name] = key
        script = (folder / 'picker_groups.js').read_text(encoding='utf-8')
        flags = ''
        if not official:
            flags = 'window.__aurelisIsolatedPicker = true;\n'
        elif clean.get('HANDOFF_MODELS') == '[]':
            flags = 'window.__aurelisCatalogUnavailable = true;\n'
        expression = ("(()=>{if(location.protocol==='app:' && location.hostname==='-'){\n"
                      + flags + script + '\n}})()')
        return serve(PrivatePipe(exe, args, clean), expression)
