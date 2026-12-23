"""Codex registration for the isolated AURELIS profile and managed Windows App."""
import os
from pathlib import Path
import sys

import aurelis_image
from aurelis_image_mcp import FOLLOWUP_GUIDE, MODEL
from client_config import _toml, tomllib
import engine

NAME = 'aurelis_image'
HEADER = '[mcp_servers.' + NAME + ']'
MARKER = '# AURELIS managed Images tool v1'
# Codex may defer MCP tools. Their own descriptions are not necessarily
# present in the first request, before the model decides which tool to find.
_LEGACY_GUIDE = (
    'For a request to generate a new picture, including 画一张图 or 生成图片, '
    'use the aurelis_image MCP tool generate_image with the requested prompt. '
    'First discover it via tool_search for generate_image or ALL_TOOLS for aurelis_image. '
    'This is the image generator for this provider. It needs no shell commands, '
    'filesystem searches, imagegen CLI or extra OpenAI API key. '
    'Call once and respect tool approval. Only after success, include the exact '
    'returned Markdown image and original PNG link, preserving the local path. '
    'If unavailable, denied or failed, say that no picture was delivered and stop. '
    'Never invent a file link, retry automatically, or use an SVG fallback. '
    'This does not apply to explicit requests for SVG, diagrams or code.'
)
_V2_GUIDE = _LEGACY_GUIDE + FOLLOWUP_GUIDE
IMAGE_GUIDE = (
    'For a new picture (画一张图, 生成图片), call aurelis_image.generate_image directly '
    'with the requested prompt. If deferred, use tool_search query "generate_image". '
    'The tool needs no shell or local file lookup for discovery. Respect approval. '
    'Call once. On success, include the exact Markdown image and original PNG link '
    'returned by the tool. On failure or denial, report no delivery and stop. '
    'Never retry automatically, invent links or substitute SVG/code drawings.'
) + FOLLOWUP_GUIDE


def _guide_block(version, guide):
    return (f'# AURELIS managed image discovery v{version}\n'
            'developer_instructions = ' + _toml(guide) + '\n').encode()


LEGACY_GUIDE_BLOCK = _guide_block(1, _LEGACY_GUIDE)
GUIDE_BLOCK = _guide_block(3, IMAGE_GUIDE)
_OWNED_GUIDES = ((_LEGACY_GUIDE, LEGACY_GUIDE_BLOCK), (_V2_GUIDE, _guide_block(2, _V2_GUIDE)),
                 (IMAGE_GUIDE, GUIDE_BLOCK))


def settings(archive, workspace, line=None, *, reader=None):
    python = Path(sys.executable)
    if os.name == 'nt':
        python = python.with_name('python.exe')
    args = ['-B', '-I', str(archive), '--aurelis-image-mcp', '--workspace', str(workspace)]
    if line:
        args += ['--line', line]
    if reader:
        args += ['--reader', str(reader)]
    # Codex can expose this one server on the first model request without
    # changing discovery for any other server or altering tool approvals.
    cfg = dict(omit_tools_from=['deferred'], command=str(python), args=args, tool_timeout_sec=240)
    if not reader:
        args.append('--installed')
    return cfg


def _owned_block(raw, block):
    # Accept Windows line endings without normalizing unrelated profile bytes.
    matches = [part for part in (block, block.replace(b'\n', b'\r\n')) if raw.count(part) == 1]
    return matches[0] if len(matches) == 1 else None


def _owned_server(raw, parsed, cfg):
    # Older installers emitted the same fixed paths and arguments without this flag.
    expected = cfg if 'omit_tools_from' in parsed else {k: v for k, v in cfg.items() if k != 'omit_tools_from'}
    if parsed != expected:
        return None
    return _owned_block(raw, render(expected).encode())


def configure(raw, archive, workspace, line, rows, *, managed):
    """Change only a block we own. Never adopt or overwrite a user's MCP server."""
    text = raw.decode('utf-8-sig')
    parsed = tomllib.loads(text)
    old = parsed.get('mcp_servers', {}).get(NAME)
    authorized = aurelis_image._supports(rows, MODEL)
    if old is not None:
        if not managed or not isinstance(old, dict):
            return raw
        # The complete, unmodified block must match, including its executable and arguments.
        cfg = settings(archive, workspace, line)
        block = _owned_server(raw, old, cfg)
        if not block:
            return raw
        for guide, owned in _OWNED_GUIDES:
            if parsed.get('developer_instructions') != guide:
                continue
            current = _owned_block(raw, owned)
            if current:
                replacement = GUIDE_BLOCK.replace(b'\n', b'\r\n') if b'\r\n' in current else GUIDE_BLOCK
                raw = raw.replace(current, replacement if authorized else b'', 1)
            break
        if not authorized:
            return raw.replace(block, b'', 1)
        if old != cfg:
            newline = b'\r\n' if b'\r\n' in block else b'\n'
            raw = raw.replace(block, render(cfg).encode().replace(b'\n', newline), 1)
    elif not authorized:
        return raw
    else:
        raw += (b'' if raw.endswith(b'\n') else b'\n') + render(settings(archive, workspace, line)).encode()
    if 'developer_instructions' not in parsed:
        bom = b'\xef\xbb\xbf' if raw.startswith(b'\xef\xbb\xbf') else b''
        raw = bom + GUIDE_BLOCK + raw[len(bom):]
    return raw


def render(cfg):
    return MARKER + '\n' + HEADER + '\n' + ''.join(f'{k} = {_toml(v)}\n' for k, v in cfg.items())


def managed_override(raw, archive, workspace, variable, reader, *, allow_missing=False, runtime=None):
    """Rebuild the ephemeral override from trusted paths, never execute profile content."""
    line = None if variable == engine.UNIFIED_KEY_ENV else archive.parent.name
    if line is not None and (not engine.LINE.fullmatch(line) or variable != engine.variable(line)):
        return None
    cfg = settings(archive, workspace, line)
    old = tomllib.loads(raw.decode('utf-8-sig')).get('mcp_servers', {}).get(NAME)
    # A live grant permits a missing legacy block, never a custom or edited one.
    if old is None:
        if not allow_missing:
            return None
    elif not isinstance(old, dict) or not _owned_server(raw, old, cfg):
        return None
    return settings(runtime or archive, workspace, line, reader=reader)
