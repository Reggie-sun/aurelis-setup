"""Codex registration for the isolated AURELIS profile and managed Windows App."""
import os
from pathlib import Path
import sys

import aurelis_image
from aurelis_image_mcp import MODEL
from client_config import _toml, tomllib
import engine

NAME = 'aurelis_image'
HEADER = '[mcp_servers.' + NAME + ']'
MARKER = '# AURELIS managed Images tool v1'


def settings(archive, workspace, line=None, *, reader=None):
    python = Path(sys.executable)
    if os.name == 'nt':
        python = python.with_name('python.exe')
    args = ['-B', '-I', str(archive), '--aurelis-image-mcp', '--workspace', str(workspace)]
    if line:
        args += ['--line', line]
    if reader:
        args += ['--reader', str(reader)]
    cfg = dict(command=str(python), args=args, tool_timeout_sec=240)
    if not reader:
        args.append('--installed')
    return cfg


def configure(raw, archive, workspace, line, rows, *, managed):
    """Change only a block we own. Never adopt or overwrite a user's MCP server."""
    text = raw.decode('utf-8-sig')
    old = tomllib.loads(text).get('mcp_servers', {}).get(NAME)
    authorized = aurelis_image._supports(rows, MODEL)
    if old is not None:
        if not managed or not isinstance(old, dict):
            return raw
        # The complete, unmodified block must match, including its executable and arguments.
        block = render(settings(archive, workspace, line))
        if text.count(block) != 1 or old != settings(archive, workspace, line):
            return raw
        if authorized:
            return raw
        return raw.replace(block.encode(), b'', 1)
    if not authorized:
        return raw
    return raw + (b'' if raw.endswith(b'\n') else b'\n') + render(settings(archive, workspace, line)).encode()


def render(cfg):
    return MARKER + '\n' + HEADER + '\n' + ''.join(f'{k} = {_toml(v)}\n' for k, v in cfg.items())


def managed_override(raw, archive, workspace, variable, reader):
    """Rebuild the ephemeral override from trusted paths, never execute profile content."""
    line = None if variable == engine.UNIFIED_KEY_ENV else archive.parent.name
    if line and (not engine.LINE.fullmatch(line) or variable != engine.variable(line)):
        return None
    cfg = settings(archive, workspace, line)
    if render(cfg).encode() not in raw:
        return None
    if tomllib.loads(raw.decode('utf-8-sig')).get('mcp_servers', {}).get(NAME) != cfg:
        return None
    return settings(archive, workspace, line, reader=reader)
