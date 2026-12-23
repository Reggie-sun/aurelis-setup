"""Stdio MCP tool for authorized AURELIS image generation in Codex."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePath
import re
import stat
import subprocess
import sys

import aurelis_image
import engine


MODEL = 'gpt-image-2'
VERSIONS = ('2025-06-18', '2025-03-26', '2024-11-05')
FOLLOWUP_GUIDE = (
    ' Follow the latest user intent. When the user rejects an earlier SVG or code '
    'drawing and wants a picture instead (e.g. 不要svg我就要图), generate a fresh '
    'picture with aurelis_image.generate_image using the subject and requested '
    'details from the conversation. Do not rasterize the SVG or draw it in code. '
    'An explicit format conversion, export or request for vector source stays a file task. '
    'Discover the provider tool even when the built-in imagegen tool is absent. '
    'Do not infer missing permissions from the absence of the built-in tool.'
)
TOOL = {
    'name': 'generate_image',
    'description': (
        # Codex also searches the description when given a fully qualified namespace.
        'mcp__aurelis_image provides the AURELIS generate_image tool. '
        'If deferred, use tool_search query "generate_image". When listed, call the tool '
        'directly with the prompt and respect approval. No shell or local file lookup is '
        'needed to discover or invoke it. Generate one real PNG when the user '
        'requests AI image generation. On success, include the returned Markdown image and '
        'original file link in your current answer. On failure, explain the error and stop. '
        'Do not automatically retry, use another image service or substitute SVG/code drawings.'
        + FOLLOWUP_GUIDE
    ),
    'inputSchema': {
        'type': 'object',
        'properties': {'prompt': {'type': 'string', 'minLength': 1}},
        'required': ['prompt'],
        'additionalProperties': False,
    },
    'annotations': {'readOnlyHint': False, 'destructiveHint': False, 'idempotentHint': False, 'openWorldHint': True},
}


def installed_key(line):
    # Keep credentials out of the App's MCP config and unrelated tools.
    from fleet import guard, _read
    archive = Path(sys.argv[0]).absolute()
    guard(archive)
    if archive.name != 'setup.pyz' or archive.parent.name != (line or engine.UNIFIED_LINE):
        raise engine.SetupError('AUTH_REQUIRED')
    if os.name == 'nt':
        return engine.saved_key(engine.variable(line) if line else engine.UNIFIED_KEY_ENV)
    path = archive.parent / ('device.key' if line else 'api.key')
    guard(path)
    raw = _read(path)
    if raw is None or path.stat().st_mode & 0o077 or path.stat().st_uid != os.getuid():
        raise engine.SetupError('AUTH_REQUIRED')
    return raw.decode('ascii')


def credential(line, reader=None):
    if reader == 'installed':
        key = installed_key(line)
    elif reader is None:
        key = os.getenv(engine.variable(line) if line else engine.UNIFIED_KEY_ENV)
    else:
        try:
            result = subprocess.run([str(reader)], capture_output=True, check=True, timeout=10,
                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            key = result.stdout.decode('ascii').strip()
        except (OSError, subprocess.SubprocessError, UnicodeError):
            raise engine.SetupError('AUTH_REQUIRED') from None
    if not engine.is_valid_key(key):
        raise engine.SetupError('AUTH_REQUIRED')
    return key


def markdown(path: PurePath):
    target = path.as_posix()
    # Angle brackets keep spaces and parentheses within the Markdown destination.
    return f'![AURELIS generated image](<{target}>)\n\n[Open original PNG](<{target}>)'


def tool_result(message, error=False):
    return {'content': [{'type': 'text', 'text': message}], 'isError': error}


def generate_image(workspace, line, reader, arguments):
    if not isinstance(arguments, dict) or set(arguments) != {'prompt'}:
        return tool_result('IMAGE_PROMPT_REQUIRED. Supply only a nonempty image prompt.', True)
    prompt = arguments['prompt']
    if not isinstance(prompt, str) or not prompt.strip():
        return tool_result('IMAGE_PROMPT_REQUIRED. Supply a nonempty image prompt.', True)
    # Some legal POSIX filenames cannot be embedded as literal Markdown destinations.
    # Reject these workspace names before a billable request.
    if any(character in workspace.as_posix() for character in '<>\n\r\\'):
        return tool_result('IMAGE_OUTPUT_UNSAFE. Select a workspace with a displayable path.', True)
    try:
        key = credential(line, reader)
        relative = aurelis_image.generate(workspace, key, MODEL, prompt, line=line)
    except engine.SetupError as exc:
        code = exc.code if isinstance(exc.code, str) and re.fullmatch(r'[A-Z_0-9]{1,64}', exc.code) else 'IMAGE_REQUEST_FAILED'
        return tool_result(f'{code}. No image was delivered. Report the failure and stop. Do not retry or substitute another generator.', True)
    except Exception:
        # Never serialize raw subprocess, transport or internal exception details.
        return tool_result('IMAGE_REQUEST_FAILED. No image was delivered. Report the failure and stop. Do not retry or substitute another generator.', True)

    return tool_result('Image saved successfully. Include both lines below in your current answer.\n\n'
                       + markdown(workspace / relative))


def rpc_error(request_id, code, message):
    return {'jsonrpc': '2.0', 'id': request_id, 'error': {'code': code, 'message': message}}


class Server:
    def __init__(self, workspace, line=None, reader=None):
        self.workspace = workspace
        self.line = line
        self.reader = reader
        self.initialized = False
        # Keep only hashes in memory. Never resend a previously accepted call or
        # a prompt whose original generation might already have been billed.
        self.completed = set()
        self.uncertain = set()

    def dispatch(self, request):
        if not isinstance(request, dict) or request.get('jsonrpc') != '2.0' or not isinstance(request.get('method'), str):
            return rpc_error(None, -32600, 'Invalid Request')
        method = request['method']
        if 'id' not in request:
            # Notifications never perform side-effecting tool calls.
            return None
        request_id = request['id']
        if type(request_id) not in (str, int):
            return rpc_error(None, -32600, 'Invalid Request')
        params = request.get('params', {})
        if not isinstance(params, dict):
            return rpc_error(request_id, -32602, 'Invalid params')
        if method == 'initialize':
            version = params.get('protocolVersion')
            if not isinstance(version, str):
                return rpc_error(request_id, -32602, 'Invalid protocolVersion')
            self.initialized = True
            result = {
                'protocolVersion': version if version in VERSIONS else VERSIONS[0],
                'capabilities': {'tools': {'listChanged': False}},
                'serverInfo': {'name': 'aurelis-image', 'version': '1.0.0'},
                'instructions': TOOL['description'],
            }
        elif method == 'ping':
            result = {}
        elif not self.initialized:
            return rpc_error(request_id, -32002, 'Server not initialized')
        elif method == 'tools/list':
            result = {'tools': [TOOL]}
        elif method == 'tools/call':
            if params.get('name') != TOOL['name']:
                return rpc_error(request_id, -32602, 'Unknown tool')
            arguments = params.get('arguments')
            digest = hashlib.sha256(json.dumps(arguments, sort_keys=True).encode()).digest()
            if request_id in self.completed:
                return rpc_error(request_id, -32600, 'Duplicate image call. Do not retry.')
            if digest in self.uncertain:
                result = tool_result('IMAGE_REQUEST_UNCERTAIN. Check the earlier request. Do not retry.', True)
            else:
                result = generate_image(self.workspace, self.line, self.reader, arguments)
                message = result['content'][0]['text']
                if not result['isError'] or message.startswith((
                    'IMAGE_REQUEST_UNCERTAIN.', 'IMAGE_RESPONSE_INVALID.', 'IMAGE_SAVE_FAILED.',
                    'IMAGE_REQUEST_FAILED.', 'NETWORK.', 'SERVICE_BUSY.',
                )):
                    self.completed.add(request_id)
                    if result['isError']:
                        self.uncertain.add(digest)
        else:
            return rpc_error(request_id, -32601, 'Method not found')
        return {'jsonrpc': '2.0', 'id': request_id, 'result': result}

    def serve(self, source, sink):
        for line in source:
            try:
                request = json.loads(line.decode('utf-8'))
            except (ValueError, UnicodeError):
                response = rpc_error(None, -32700, 'Parse error')
            else:
                response = self.dispatch(request)
            if response is not None:
                sink.write(json.dumps(response, ensure_ascii=True).encode('ascii') + b'\n')
                sink.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', type=Path, required=True)
    parser.add_argument('--line')
    auth = parser.add_mutually_exclusive_group()
    auth.add_argument('--reader', type=Path)
    auth.add_argument('--installed', action='store_true')
    args = parser.parse_args()
    if not args.workspace.is_absolute():
        parser.error('workspace must be absolute')
    if args.line is not None and not engine.LINE.fullmatch(args.line):
        parser.error('invalid line')
    if args.reader is not None:
        if not args.reader.is_absolute():
            parser.error('reader requires an absolute executable path')
        if os.name != 'nt':
            # The same private, digest-bound reader as this launch's chat provider.
            from fleet import guard
            guard(args.reader)
            info = args.reader.lstat()
            if (args.reader.name != 'read-key' or not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700):
                parser.error('expected a private handoff reader')
    Server(args.workspace, args.line, 'installed' if args.installed else args.reader).serve(sys.stdin.buffer, sys.stdout.buffer)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
