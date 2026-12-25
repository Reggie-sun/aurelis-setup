"""Opt-in GPT Image client for the authorized AURELIS Images API."""
from __future__ import annotations

import argparse
import base64
import binascii
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import stat
import struct
import sys
import zlib

import engine

MODEL = re.compile(r'gpt-image-[a-zA-Z0-9._-]{1,100}')
ENDPOINT = 'image-generation'
MAX_RESPONSE = 48 * 1024 * 1024
MAX_RAW = 64 * 1024 * 1024


def _supports(rows, model):
    matches = [r for r in rows if isinstance(r, dict) and r.get('id') == model]
    return len(matches) == 1 and isinstance(matches[0].get('supported_endpoint_types'), list) and ENDPOINT in matches[0]['supported_endpoint_types']


def granted(rows, model, declared=None):
    matches = [r for r in rows if isinstance(r, dict) and r.get('id') == model]
    # Legacy device catalogs may strip endpoint metadata. Only the exact
    # public route's explicit Images declaration may fill that omission.
    return len(matches) == 1 and (_supports(matches, model) or (
        'supported_endpoint_types' not in matches[0] and isinstance(declared, list)
        and _supports(declared, model)
    ))


def authorized_path(key, model, *, line=None, fetch=None):
    """Return the exact path after checking this key's own complete directory."""
    if not isinstance(model, str) or not MODEL.fullmatch(model):
        raise engine.SetupError('IMAGE_MODEL_REQUIRED')
    if not engine.is_valid_key(key):
        raise engine.SetupError('AUTH_REQUIRED')
    fetch = fetch or engine.get_json
    declared = None
    path = '/v1'
    if line is not None:
        if not isinstance(line, str) or not engine.LINE.fullmatch(line) or not engine.is_device_key(key, line):
            raise engine.SetupError('AUTH_DENIED')
        info = fetch(f'/subscription-catalogs/{line}.json')
        if not isinstance(info, dict):
            raise engine.SetupError('UNTRUSTED')
        target_os = 'windows' if os.name == 'nt' else ('macos' if sys.platform == 'darwin' else 'linux')
        try:
            route = engine.catalog_route(info, line, target_os)
        except engine.SetupError:
            if target_os != 'macos':
                raise
            route = engine.catalog_route(info, line, 'linux')
        path = f'/connect/{route}/v1'
        if info.get('base_url') == f'https://{engine.HOST}{path}':
            declared = info.get('models')
    catalog = fetch(path + '/models', key)
    if not isinstance(catalog, dict) or not isinstance(catalog.get('data'), list):
        raise engine.SetupError('VERIFY_FAILED')
    rows = catalog['data']
    if len(rows) > 512 or not engine._complete_catalog(catalog, rows):
        raise engine.SetupError('VERIFY_FAILED')
    if not granted(rows, model, declared):
        raise engine.SetupError('IMAGE_NOT_AUTHORIZED')
    return path + '/images/generations'


def _post(path, key, model, prompt):
    body = json.dumps({'model': model, 'prompt': prompt, 'n': 1, 'output_format': 'png'}).encode('utf-8')
    try:
        conn = engine.connect_for_post(180)
    except ssl.SSLCertVerificationError:
        raise engine.SetupError('NETWORK_INTERCEPTED') from None
    except (OSError, http.client.HTTPException):
        raise engine.SetupError('NETWORK') from None
    try:
        conn.request('POST', path, body=body, headers={
            'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json',
            'User-Agent': 'AURELIS-Image/1.0',
        })
        res = conn.getresponse()
        if res.status != 200:
            code, _ = engine.classify_gateway_error(res.status)
            raise engine.SetupError(code, http_status=res.status)
        raw = res.read(MAX_RESPONSE + 1)
        if len(raw) > MAX_RESPONSE:
            raise engine.SetupError('IMAGE_RESPONSE_INVALID')
        result = json.loads(raw)
        images = result.get('data') if isinstance(result, dict) else None
        if not isinstance(images, list) or len(images) != 1 or not isinstance(images[0], dict):
            raise engine.SetupError('IMAGE_RESPONSE_INVALID')
        encoded = images[0].get('b64_json')
        if not isinstance(encoded, str):
            raise engine.SetupError('IMAGE_RESPONSE_INVALID')
        return base64.b64decode(encoded, validate=True)
    except ssl.SSLCertVerificationError:
        raise engine.SetupError('NETWORK_INTERCEPTED') from None
    except (OSError, http.client.HTTPException):
        raise engine.SetupError('IMAGE_REQUEST_UNCERTAIN') from None
    except (ValueError, binascii.Error):
        raise engine.SetupError('IMAGE_RESPONSE_INVALID') from None
    finally:
        conn.close()


def _validate_png(data):
    """Check noninterlaced PNG structure, CRCs and complete decoded scanlines."""
    if not isinstance(data, bytes) or not data.startswith(b'\x89PNG\r\n\x1a\n'):
        raise engine.SetupError('IMAGE_RESPONSE_INVALID')
    offset, header, ended, compressed = 8, None, False, bytearray()
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    palette = False
    idat_closed = False
    try:
        while offset + 12 <= len(data):
            size, kind = struct.unpack_from('>I4s', data, offset)
            end = offset + 12 + size
            if end > len(data):
                raise ValueError
            chunk = data[offset + 8:end - 4]
            crc = struct.unpack_from('>I', data, end - 4)[0]
            if crc != zlib.crc32(kind + chunk):
                raise ValueError
            if header is None:
                if kind != b'IHDR' or size != 13:
                    raise ValueError
                width, height, depth, color, compression, filtering, interlace = struct.unpack('>IIBBBBB', chunk)
                allowed = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
                if not (0 < width <= 4096 and 0 < height <= 4096 and depth in allowed.get(color, ()) and compression == filtering == interlace == 0):
                    raise ValueError
                header = (height, (width * channels[color] * depth + 7) // 8 + 1)
            elif kind == b'PLTE':
                if palette or compressed or not size or size % 3 or size > 768 or color in (0, 4):
                    raise ValueError
                palette = True
            elif kind == b'IDAT':
                if idat_closed or (color == 3 and not palette):
                    raise ValueError
                compressed.extend(chunk)
            elif kind == b'IEND':
                if size or end != len(data):
                    raise ValueError
                ended = True
                break
            elif not kind[0] & 32:
                raise ValueError
            if compressed and kind != b'IDAT':
                idat_closed = True
            offset = end
        if not ended or not compressed or header is None:
            raise ValueError
        height, stride = header
        expected = height * stride
        if expected > MAX_RAW:
            raise ValueError
        decoder = zlib.decompressobj()
        rows = decoder.decompress(compressed, expected + 1)
        if (not decoder.eof or decoder.unused_data or len(rows) != expected
                or any(rows[i] > 4 for i in range(0, expected, stride))):
            raise ValueError
    except (ValueError, struct.error, zlib.error):
        raise engine.SetupError('IMAGE_RESPONSE_INVALID') from None


def _canonicalize_macos_system_root(path: Path) -> Path:
    """Resolve only Darwin's /var, /tmp, /etc -> private/<name> system root symlinks."""
    if sys.platform != 'darwin':
        return path
    parts = path.parts
    if len(parts) >= 2 and parts[0] == '/' and parts[1] in ('var', 'tmp', 'etc'):
        root_link = Path('/', parts[1])
        try:
            if root_link.is_symlink() and os.readlink(root_link) == f'private/{parts[1]}':
                return Path('/private', *parts[1:])
        except OSError:
            pass
    return path


def _output_directory(workspace):
    directory = _canonicalize_macos_system_root(Path(workspace).absolute()) / 'output'
    if '..' in directory.parts:
        raise OSError
    for parent in reversed(directory.parents):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise OSError
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
        raise OSError
    return directory


def _write_file(directory, name, data):
    target = directory / name
    folder_fd = None
    try:
        if os.name == 'posix':
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            folder_fd = os.open(directory.anchor, flags)
            for component in directory.parts[1:]:
                next_fd = os.open(component, flags, dir_fd=folder_fd)
                os.close(folder_fd)
                folder_fd = next_fd
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=folder_fd)
            handle = os.fdopen(fd, 'wb')
        else:
            handle = target.open('xb')
        try:
            with handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:
            if folder_fd is not None:
                os.unlink(name, dir_fd=folder_fd)
            else:
                target.unlink()
            raise
    finally:
        if folder_fd is not None:
            os.close(folder_fd)


def generate(workspace, key, model, prompt, *, line=None):
    """Generate one authorized PNG and return its workspace-relative path."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise engine.SetupError('IMAGE_PROMPT_REQUIRED')
    # A bad existing output location must be detected before billing.
    try:
        directory = _output_directory(workspace)
    except OSError:
        raise engine.SetupError('IMAGE_OUTPUT_UNSAFE') from None
    path = authorized_path(key, model, line=line)
    data = _post(path, key, model, prompt)
    _validate_png(data)
    name = 'gpt-image-' + secrets.token_hex(12) + '.png'
    try:
        if directory != _output_directory(workspace):
            raise OSError
        # Exclusive creation protects existing local files, including symlinks.
        # POSIX also pins each directory component to avoid following symlinks
        # introduced after the initial workspace check.
        _write_file(directory, name, data)
    except OSError:
        raise engine.SetupError('IMAGE_SAVE_FAILED') from None
    return 'output/' + name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', type=Path, default=Path.cwd())
    parser.add_argument('--model', required=True)
    parser.add_argument('--line')
    args = parser.parse_args()
    env_name = engine.variable(args.line) if args.line and engine.LINE.fullmatch(args.line) else engine.UNIFIED_KEY_ENV
    key = os.getenv(env_name)
    if not key:
        print('AUTH_REQUIRED', file=sys.stderr)
        return 1
    prompt = sys.stdin.read()
    try:
        print(generate(args.workspace, key, args.model, prompt, line=args.line))
    except engine.SetupError as exc:
        print(exc.code, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
