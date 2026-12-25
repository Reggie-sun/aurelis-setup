"""Keep the user's Key out of WorkBuddy's models.json, config spill caches, and logs."""
import base64
import binascii
from collections import OrderedDict
from contextlib import contextmanager
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import threading
from urllib.parse import unquote

import aurelis_image
import engine
from newmax_session import (
    UPSTREAM_RESPONSE_TIMEOUT,
    _UpstreamPool,
    _close_quietly,
)

FRESH_UPLOAD_BYTES = 4 * 1024 * 1024
_MAX_MEDIA_FILES = 256
_GENERATED_IMAGE_NAME = re.compile(r'gpt-image-[0-9a-f]{24}\.png')
_MEDIA_PATH = re.compile(r'^/media/([A-Za-z0-9_-]{16,128})/(gpt-image-[0-9a-f]{24}\.png)$')

_FORWARD_SESSION_HEADERS = (
    'X-Session-Id',
    'Session-Id',
    'Conversation-Id',
    'X-Client-Session-Id',
    'X-Conversation-ID',
)
_USAGE_DETAIL_KEYS = (
    'input_tokens_details',
    'output_tokens_details',
    'prompt_tokens_details',
    'completion_tokens_details',
)


def _is_json_number(val):
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _clean_usage_obj(usage):
    if not isinstance(usage, dict):
        return False
    changed = False
    for key in _USAGE_DETAIL_KEYS:
        details = usage.get(key)
        if isinstance(details, dict):
            cleaned = {k: v for k, v in details.items() if _is_json_number(v)}
            if len(cleaned) != len(details):
                usage[key] = cleaned
                changed = True
    return changed


def _sanitize_payload_json(raw_bytes):
    if b'_tokens_details' not in raw_bytes:
        return raw_bytes
    try:
        obj = json.loads(raw_bytes.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return raw_bytes
    if not isinstance(obj, dict):
        return raw_bytes
    changed = _clean_usage_obj(obj.get('usage'))
    resp = obj.get('response')
    if isinstance(resp, dict) and _clean_usage_obj(resp.get('usage')):
        changed = True
    if not changed:
        return raw_bytes
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def _sanitize_sse_line(line):
    if b'_tokens_details' not in line or not line.startswith(b'data:'):
        return line
    ending = b'\r\n' if line.endswith(b'\r\n') else (b'\n' if line.endswith(b'\n') else b'')
    body = line[5:len(line) - len(ending)] if ending else line[5:]
    prefix = b'data: ' if body.startswith(b' ') else b'data:'
    payload = body.lstrip(b' ')
    cleaned = _sanitize_payload_json(payload)
    if cleaned is payload:
        return line
    return prefix + cleaned + ending


def _normalize_responses_request(request, raw_body):
    """Ensure OpenAI Responses reasoning requests include reasoning.summary for WorkBuddy."""
    if not isinstance(request, dict):
        return raw_body
    changed = False
    top_summary = request.pop('reasoning_summary', None)
    if top_summary is not None:
        changed = True
        if not isinstance(top_summary, str) or top_summary not in ('auto', 'concise', 'detailed'):
            top_summary = 'auto'
    reasoning = request.get('reasoning')
    if isinstance(reasoning, dict):
        if not reasoning.get('summary'):
            reasoning['summary'] = top_summary or 'auto'
            changed = True
    elif isinstance(request.get('reasoning_effort'), str) and request['reasoning_effort'].strip():
        effort = request.pop('reasoning_effort').strip()
        request['reasoning'] = {'effort': effort, 'summary': top_summary or 'auto'}
        changed = True
    elif top_summary is not None:
        request['reasoning'] = {'effort': 'medium', 'summary': top_summary}
        changed = True
    if not changed:
        return raw_body
    return json.dumps(request, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def _read_regular_image_bytes(path):
    """Read a validated regular non-symlink PNG safely on POSIX and Windows."""
    if os.name == 'posix':
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(path, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > aurelis_image.MAX_RESPONSE:
                raise OSError('not a valid regular image file')
            with os.fdopen(fd, 'rb') as handle:
                fd = -1
                return handle.read(aurelis_image.MAX_RESPONSE + 1)
        finally:
            if fd >= 0:
                os.close(fd)
    st = path.lstat()
    if (not stat.S_ISREG(st.st_mode)
            or getattr(st, 'st_file_attributes', 0) & 0x400
            or st.st_size > aurelis_image.MAX_RESPONSE):
        raise OSError('not a valid regular image file')
    return path.read_bytes()


class _MediaStore:
    """Session-scoped loopback media allowlist for generated PNGs inside image_workspace."""

    def __init__(self, workspace, port):
        self.workspace = Path(workspace).absolute() if workspace is not None else None
        self.port = port
        self._lock = threading.Lock()
        self._entries = OrderedDict()
        self._by_path = {}

    def _url_for(self, token, name):
        return f'http://127.0.0.1:{self.port}/media/{token}/{name}'

    def _register_path_locked(self, target):
        key_path = os.path.normcase(str(target))
        existing = self._by_path.get(key_path)
        if existing and existing in self._entries:
            self._entries.move_to_end(existing)
            return self._url_for(existing[0], existing[1])
        token = secrets.token_urlsafe(24)
        entry_key = (token, target.name)
        self._entries[entry_key] = target
        self._by_path[key_path] = entry_key
        while len(self._entries) > _MAX_MEDIA_FILES:
            old_key, old_path = self._entries.popitem(last=False)
            self._by_path.pop(os.path.normcase(str(old_path)), None)
        return self._url_for(token, target.name)

    def save_png_b64(self, encoded):
        """Decode, validate, and save a base64 PNG; return (Path, media_url) or None."""
        if self.workspace is None or not isinstance(encoded, str) or not encoded:
            return None
        if len(encoded) > (aurelis_image.MAX_RESPONSE * 4) // 3 + 16:
            return None
        try:
            data = base64.b64decode(encoded, validate=True)
            aurelis_image._validate_png(data)
            directory = aurelis_image._output_directory(self.workspace)
            name = 'gpt-image-' + secrets.token_hex(12) + '.png'
            aurelis_image._write_file(directory, name, data)
            saved = directory / name
        except (ValueError, binascii.Error, OSError, engine.SetupError):
            return None
        with self._lock:
            url = self._register_path_locked(saved)
        return saved, url

    def register_local_generated(self, raw_target):
        """If raw_target points to a validated gpt-image-*.png in workspace/output, return its loopback URL."""
        if self.workspace is None or not isinstance(raw_target, str):
            return None
        cleaned = raw_target.strip()
        if cleaned.startswith('<') and cleaned.endswith('>') and len(cleaned) > 2:
            cleaned = cleaned[1:-1].strip()
        if not cleaned or cleaned.lower().startswith(('http://', 'https://', 'data:', 'blob:')):
            return None
        if cleaned.lower().startswith('file:///'):
            cleaned = cleaned[8:] if os.name == 'nt' else cleaned[7:]
        candidates = [cleaned]
        if '%' in cleaned:
            decoded = unquote(cleaned)
            if decoded and decoded != cleaned:
                candidates.append(decoded)
        try:
            expected_dir = aurelis_image._output_directory(self.workspace)
            resolved_dir = expected_dir.resolve()
        except (OSError, engine.SetupError):
            return None
        for item in candidates:
            candidate = Path(item)
            if not candidate.is_absolute():
                candidate = self.workspace / candidate
            if not _GENERATED_IMAGE_NAME.fullmatch(candidate.name):
                continue
            try:
                resolved_file = candidate.resolve(strict=True)
                if resolved_file.parent != resolved_dir:
                    continue
                if candidate.is_symlink() or resolved_file.is_symlink():
                    continue
                data = _read_regular_image_bytes(resolved_file)
                aurelis_image._validate_png(data)
            except (OSError, engine.SetupError):
                continue
            with self._lock:
                return self._register_path_locked(resolved_file)
        return None

    def read_media(self, token, name):
        with self._lock:
            path = self._entries.get((token, name))
        if path is None:
            return None
        try:
            data = _read_regular_image_bytes(path)
            if len(data) > aurelis_image.MAX_RESPONSE or not data.startswith(b'\x89PNG\r\n\x1a\n'):
                return None
            return data
        except OSError:
            return None


def _image_markdown_block(images):
    parts = []
    for saved_path, url in images:
        target = saved_path.as_posix()
        parts.append(f'![AURELIS generated image]({url})\n\n[Open original PNG](<{target}>)')
    return '\n\n'.join(parts)


_MAX_IMAGE_SYNTAX_HOLD = 1024


def _parse_markdown_image_at(text, start, *, max_hold=_MAX_IMAGE_SYNTAX_HOLD):
    """Parse ![alt](target) at start, handling escaped/nested brackets and parentheses in paths.

    Returns (alt, target, end_index), 'incomplete' when still within max_hold and no newline seen,
    or None when the sequence at start is not a valid single-line Markdown image.
    """
    n = len(text)
    if start + 2 > n or text[start:start + 2] != '![':
        return None
    i = start + 2
    bracket_depth = 0
    alt_end = -1
    while i < n:
        ch = text[i]
        if ch in ('\n', '\r'):
            return None
        if ch == '\\' and i + 1 < n:
            if text[i + 1] in ('\n', '\r'):
                return None
            i += 2
            continue
        if ch == '[':
            bracket_depth += 1
        elif ch == ']':
            if bracket_depth == 0:
                alt_end = i
                break
            bracket_depth -= 1
        i += 1
    if alt_end < 0:
        return 'incomplete' if (n - start) <= max_hold else None
    open_paren = alt_end + 1
    if open_paren >= n:
        return 'incomplete' if (n - start) <= max_hold else None
    if text[open_paren] != '(':
        return None
    j = open_paren + 1
    while j < n and text[j] in (' ', '\t'):
        j += 1
    if j >= n:
        return 'incomplete' if (n - start) <= max_hold else None
    if text[j] in ('\n', '\r'):
        return None
    alt = text[start + 2:alt_end]
    if text[j] == '<':
        k = j + 1
        while k < n and text[k] != '>':
            if text[k] in ('\n', '\r'):
                return None
            k += 1
        if k >= n:
            return 'incomplete' if (n - start) <= max_hold else None
        raw_target = text[j + 1:k]
        m = k + 1
        while m < n and text[m] != ')':
            if text[m] in ('\n', '\r'):
                return None
            m += 1
        if m >= n:
            return 'incomplete' if (n - start) <= max_hold else None
        return alt, raw_target, m + 1
    k = j
    paren_depth = 0
    while k < n:
        ch = text[k]
        if ch in ('\n', '\r'):
            return None
        if ch == '\\' and k + 1 < n:
            if text[k + 1] in ('\n', '\r'):
                return None
            k += 2
            continue
        if ch == '(':
            paren_depth += 1
        elif ch == ')':
            if paren_depth == 0:
                raw_target = text[j:k].strip()
                return alt, raw_target, k + 1
            paren_depth -= 1
        k += 1
    return 'incomplete' if (n - start) <= max_hold else None


def _rewrite_local_image_markdown(text, media_store):
    """Rewrite verified local gpt-image-*.png Markdown images to loopback HTTP URLs for WorkBuddy chat."""
    if not text or media_store is None or '![' not in text or 'gpt-image-' not in text:
        return text
    out = []
    pos = 0
    n = len(text)
    changed = False
    while pos < n:
        idx = text.find('![', pos)
        if idx < 0:
            out.append(text[pos:])
            break
        out.append(text[pos:idx])
        parsed = _parse_markdown_image_at(text, idx, max_hold=n)
        if isinstance(parsed, tuple):
            alt, target, end_idx = parsed
            url = media_store.register_local_generated(target)
            if url:
                out.append(f'![{alt}]({url})')
                changed = True
            else:
                out.append(text[idx:end_idx])
            pos = end_idx
        else:
            out.append(text[idx:idx + 2])
            pos = idx + 2
    return ''.join(out) if changed else text


class _StreamingMarkdownImageRewriter:
    """Rewrite verified local gpt-image-*.png Markdown images and defer them until stream finish.

    WorkBuddy's chat renderer applies a 40ms character-by-character typewriter buffer while a stream
    is open (`useStreamingTextBuffer`), which splits any inline `![alt](http://127.0.0.1:...)` URL
    and briefly displays the raw address via remarkLinkifyIt before the closing `)` renders `<img>`.
    Deferring from the first verified generated image until `flush()` (right before stream completion,
    when `isFinished=true` cancels the typewriter buffer atomically) prevents that URL flash while
    leaving non-image streams and external images completely untouched.
    """

    _MAX_HOLD = _MAX_IMAGE_SYNTAX_HOLD

    def __init__(self, media_store, *, defer_images_until_flush=True):
        self.media_store = media_store
        self.defer_images_until_flush = bool(defer_images_until_flush)
        self._buf = ''
        self._deferred = ''
        self._deferring = False

    @property
    def has_pending(self):
        return bool(self._buf or self._deferred or self._deferring)

    def feed(self, delta):
        if not delta or self.media_store is None:
            return delta
        if self._deferring:
            self._deferred += delta
            return ''
        text = self._buf + delta
        self._buf = ''
        if '![' not in text:
            if text.endswith('!'):
                self._buf = '!'
                return text[:-1]
            return text
        out = []
        pos = 0
        while True:
            idx = text.find('![', pos)
            if idx < 0:
                rem = text[pos:]
                if rem.endswith('!'):
                    out.append(rem[:-1])
                    self._buf = '!'
                else:
                    out.append(rem)
                break
            out.append(text[pos:idx])
            parsed = _parse_markdown_image_at(text, idx, max_hold=self._MAX_HOLD)
            if parsed == 'incomplete':
                self._buf = text[idx:]
                break
            if parsed is None:
                out.append(text[idx:idx + 2])
                pos = idx + 2
                continue
            alt, raw_target, end_idx = parsed
            url = self.media_store.register_local_generated(raw_target)
            if not url:
                out.append(text[idx:end_idx])
                pos = end_idx
                continue
            rewritten = f'![{alt}]({url})'
            if self.defer_images_until_flush:
                self._deferring = True
                self._deferred = rewritten + text[end_idx:]
                break
            out.append(rewritten)
            pos = end_idx
        return ''.join(out)

    def flush(self):
        if not (self._buf or self._deferred or self._deferring):
            return ''
        combined = self._deferred + self._buf
        self._buf = ''
        self._deferred = ''
        self._deferring = False
        return _rewrite_local_image_markdown(combined, self.media_store)


def _format_sse_event(event_type, obj, *, ending=b'\n', include_event_header=True):
    payload = json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    if include_event_header and event_type:
        return b'event: ' + event_type.encode('utf-8') + ending + b'data: ' + payload + ending + ending
    return b'data: ' + payload + ending


class _ResponsesStreamBridge:
    """Bridge OpenAI Responses SSE events so WorkBuddy shows thinking and generated images."""

    def __init__(self, media_store):
        self.media_store = media_store
        self._pending_reasoning_ws = ''
        self._reasoning_sections = 0
        self._saved_images = []
        self._handled_image_ids = set()
        self._injected_images = False
        self._image_suffix = ''
        self._text_target = None  # (item_id, output_index, content_index)
        self._seq_offset = 0
        self._last_seq = -1
        self._md_rewriter = _StreamingMarkdownImageRewriter(media_store)
        self._saw_event_header = False
        self._pending_event_line = None

    def _bump_seq(self, obj):
        if isinstance(obj.get('sequence_number'), int):
            val = obj['sequence_number'] + self._seq_offset
            if val <= self._last_seq:
                val = self._last_seq + 1
                self._seq_offset = val - obj['sequence_number']
            obj['sequence_number'] = val
            self._last_seq = val
            return val
        self._last_seq += 1
        return self._last_seq

    def _next_synthetic_seq(self):
        self._seq_offset += 1
        self._last_seq += 1
        return self._last_seq

    def _record_image_item(self, item):
        if not isinstance(item, dict) or item.get('type') != 'image_generation_call':
            return
        item_id = item.get('id')
        if item_id and item_id in self._handled_image_ids:
            return
        result = item.get('result')
        if not isinstance(result, str) or not result:
            return
        saved = self.media_store.save_png_b64(result) if self.media_store is not None else None
        if saved is not None:
            if item_id:
                self._handled_image_ids.add(item_id)
            self._saved_images.append(saved)

    def _ensure_image_suffix(self):
        if self._saved_images and not self._image_suffix:
            self._image_suffix = '\n\n' + _image_markdown_block(self._saved_images)
        return self._image_suffix

    def _emit_synthetic(self, ev_type, obj, ending):
        obj['sequence_number'] = self._next_synthetic_seq()
        return _format_sse_event(ev_type, obj, ending=ending, include_event_header=self._saw_event_header)

    def process_line(self, line):
        if line.startswith(b'event:'):
            self._saw_event_header = True
            prev = self._pending_event_line
            self._pending_event_line = line
            return [prev] if prev is not None else []
        if not line.startswith(b'data:'):
            if self._pending_event_line is not None:
                prev = self._pending_event_line
                self._pending_event_line = None
                return [prev, line]
            return [line]
        ev_header = self._pending_event_line
        self._pending_event_line = None
        ending = b'\r\n' if line.endswith(b'\r\n') else (b'\n' if line.endswith(b'\n') else b'')
        body = line[5:len(line) - len(ending)] if ending else line[5:]
        prefix = b'data: ' if body.startswith(b' ') else b'data:'
        payload = body.lstrip(b' ')
        if not payload or payload == b'[DONE]':
            return [ev_header, line] if ev_header is not None else [line]
        try:
            obj = json.loads(payload.decode('utf-8'))
        except (UnicodeDecodeError, ValueError):
            return [ev_header, line] if ev_header is not None else [line]
        if not isinstance(obj, dict):
            return [ev_header, line] if ev_header is not None else [line]

        ev_type = obj.get('type')
        changed = _clean_usage_obj(obj.get('usage'))
        resp = obj.get('response')
        if isinstance(resp, dict) and _clean_usage_obj(resp.get('usage')):
            changed = True

        # Track sequence numbers when synthetic events have been inserted.
        if self._seq_offset and isinstance(obj.get('sequence_number'), int):
            self._bump_seq(obj)
            changed = True
        elif isinstance(obj.get('sequence_number'), int):
            self._last_seq = max(self._last_seq, obj['sequence_number'])

        emitted_before = []

        # 1. Reasoning summary bridge: WorkBuddy 5.11.8 & 5.0.2 render live thinking from
        #    event.choices[0].delta.reasoning_content on raw model stream events.
        if ev_type == 'response.reasoning_summary_part.added':
            if self._reasoning_sections > 0 and '\n\n' not in self._pending_reasoning_ws:
                self._pending_reasoning_ws += '\n\n'
            self._reasoning_sections += 1
        elif ev_type in ('response.reasoning_summary_text.delta', 'response.reasoning_text.delta'):
            delta = obj.get('delta')
            if isinstance(delta, str) and delta:
                if delta.strip() == '':
                    self._pending_reasoning_ws += delta
                else:
                    combined = self._pending_reasoning_ws + delta
                    self._pending_reasoning_ws = ''
                    obj['choices'] = [{'index': 0, 'delta': {'reasoning_content': combined}}]
                    changed = True

        # 2. Capture native image_generation_call outputs as local PNGs + loopback URLs.
        elif ev_type == 'response.output_item.done':
            item = obj.get('item')
            self._record_image_item(item)
            if (isinstance(item, dict) and item.get('type') == 'message'
                    and isinstance(item.get('content'), list)):
                for idx, part in enumerate(item['content']):
                    if isinstance(part, dict) and part.get('type') == 'output_text' and isinstance(part.get('text'), str):
                        rewritten = _rewrite_local_image_markdown(part['text'], self.media_store)
                        if (self._injected_images and self._text_target is not None
                                and obj.get('output_index') == self._text_target[1]
                                and idx == self._text_target[2]
                                and self._image_suffix
                                and not rewritten.endswith(self._image_suffix)):
                            rewritten += self._image_suffix
                        if rewritten != part['text']:
                            part['text'] = rewritten
                            changed = True

        # 3. Track assistant output_text deltas and rewrite local aurelis_image MCP image paths.
        elif ev_type == 'response.output_text.delta':
            if self._text_target is None:
                self._text_target = (
                    obj.get('item_id'),
                    obj.get('output_index', 0),
                    obj.get('content_index', 0),
                )
            delta = obj.get('delta')
            if isinstance(delta, str) and self.media_store is not None:
                new_delta = self._md_rewriter.feed(delta)
                if new_delta != delta:
                    obj['delta'] = new_delta
                    changed = True

        elif ev_type == 'response.output_text.done':
            flushed = self._md_rewriter.flush()
            if self._text_target is None:
                self._text_target = (
                    obj.get('item_id'),
                    obj.get('output_index', 0),
                    obj.get('content_index', 0),
                )
            extra = flushed
            if self._saved_images and not self._injected_images:
                extra += self._ensure_image_suffix()
                self._injected_images = True
            if extra:
                delta_event = {
                    'type': 'response.output_text.delta',
                    'item_id': obj.get('item_id') or self._text_target[0] or 'msg_aurelis_img',
                    'output_index': obj.get('output_index', self._text_target[1]),
                    'content_index': obj.get('content_index', self._text_target[2]),
                    'delta': extra,
                }
                emitted_before.append(self._emit_synthetic('response.output_text.delta', delta_event, ending))
                if isinstance(obj.get('sequence_number'), int):
                    obj['sequence_number'] = self._last_seq + 1
                    self._last_seq = obj['sequence_number']
                    changed = True
            if isinstance(obj.get('text'), str):
                rewritten = _rewrite_local_image_markdown(obj['text'], self.media_store)
                if self._injected_images and self._image_suffix and not rewritten.endswith(self._image_suffix):
                    rewritten += self._image_suffix
                if rewritten != obj['text']:
                    obj['text'] = rewritten
                    changed = True

        elif ev_type == 'response.content_part.done':
            part = obj.get('part')
            if isinstance(part, dict) and part.get('type') == 'output_text' and isinstance(part.get('text'), str):
                rewritten = _rewrite_local_image_markdown(part['text'], self.media_store)
                if (self._injected_images and self._text_target is not None
                        and obj.get('output_index') == self._text_target[1]
                        and obj.get('content_index') == self._text_target[2]
                        and self._image_suffix
                        and not rewritten.endswith(self._image_suffix)):
                    rewritten += self._image_suffix
                if rewritten != part['text']:
                    part['text'] = rewritten
                    changed = True

        elif ev_type == 'response.completed' and isinstance(resp, dict):
            flushed = self._md_rewriter.flush()
            if flushed and self._text_target is not None:
                delta_event = {
                    'type': 'response.output_text.delta',
                    'item_id': self._text_target[0] or 'msg_aurelis_img',
                    'output_index': self._text_target[1],
                    'content_index': self._text_target[2],
                    'delta': flushed,
                }
                emitted_before.append(self._emit_synthetic('response.output_text.delta', delta_event, ending))
                if isinstance(obj.get('sequence_number'), int):
                    obj['sequence_number'] = self._last_seq + 1
                    self._last_seq = obj['sequence_number']
                    changed = True
            outputs = resp.get('output')
            if isinstance(outputs, list):
                for item in outputs:
                    self._record_image_item(item)
                if self._saved_images and not self._injected_images:
                    # Image-only turn (no assistant message item): synthesize a clean message item.
                    md = _image_markdown_block(self._saved_images)
                    msg_id = 'msg_aurelis_' + secrets.token_hex(6)
                    out_idx = len(outputs)
                    msg_item = {
                        'id': msg_id,
                        'type': 'message',
                        'role': 'assistant',
                        'status': 'completed',
                        'content': [{'type': 'output_text', 'text': md, 'annotations': []}],
                    }
                    emitted_before.append(self._emit_synthetic('response.output_item.added', {
                        'type': 'response.output_item.added',
                        'output_index': out_idx,
                        'item': {**msg_item, 'status': 'in_progress', 'content': []},
                    }, ending))
                    emitted_before.append(self._emit_synthetic('response.content_part.added', {
                        'type': 'response.content_part.added',
                        'item_id': msg_id,
                        'output_index': out_idx,
                        'content_index': 0,
                        'part': {'type': 'output_text', 'text': '', 'annotations': []},
                    }, ending))
                    emitted_before.append(self._emit_synthetic('response.output_text.delta', {
                        'type': 'response.output_text.delta',
                        'item_id': msg_id,
                        'output_index': out_idx,
                        'content_index': 0,
                        'delta': md,
                    }, ending))
                    emitted_before.append(self._emit_synthetic('response.output_text.done', {
                        'type': 'response.output_text.done',
                        'item_id': msg_id,
                        'output_index': out_idx,
                        'content_index': 0,
                        'text': md,
                    }, ending))
                    emitted_before.append(self._emit_synthetic('response.content_part.done', {
                        'type': 'response.content_part.done',
                        'item_id': msg_id,
                        'output_index': out_idx,
                        'content_index': 0,
                        'part': {'type': 'output_text', 'text': md, 'annotations': []},
                    }, ending))
                    emitted_before.append(self._emit_synthetic('response.output_item.done', {
                        'type': 'response.output_item.done',
                        'output_index': out_idx,
                        'item': msg_item,
                    }, ending))
                    outputs.append(msg_item)
                    self._injected_images = True
                    if isinstance(obj.get('sequence_number'), int):
                        obj['sequence_number'] = self._last_seq + 1
                        self._last_seq = obj['sequence_number']
                    changed = True
                else:
                    for out_idx, item in enumerate(outputs):
                        if not isinstance(item, dict) or item.get('type') != 'message':
                            continue
                        content = item.get('content')
                        if not isinstance(content, list):
                            continue
                        for c_idx, part in enumerate(content):
                            if isinstance(part, dict) and part.get('type') == 'output_text' and isinstance(part.get('text'), str):
                                rewritten = _rewrite_local_image_markdown(part['text'], self.media_store)
                                if (self._injected_images and self._text_target is not None
                                        and out_idx == self._text_target[1]
                                        and c_idx == self._text_target[2]
                                        and self._image_suffix
                                        and not rewritten.endswith(self._image_suffix)):
                                    rewritten += self._image_suffix
                                if rewritten != part['text']:
                                    part['text'] = rewritten
                                    changed = True

        if not emitted_before and not changed:
            return [ev_header, line] if ev_header is not None else [line]
        encoded = json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        main_line = prefix + encoded + ending
        out = list(emitted_before)
        if ev_header is not None:
            out.append(ev_header)
        out.append(main_line)
        return out

    def finish(self):
        out = []
        if self._pending_event_line is not None:
            out.append(self._pending_event_line)
            self._pending_event_line = None
        flushed = self._md_rewriter.flush()
        if flushed and self._text_target is not None:
            delta_event = {
                'type': 'response.output_text.delta',
                'item_id': self._text_target[0] or 'msg_aurelis_img',
                'output_index': self._text_target[1],
                'content_index': self._text_target[2],
                'delta': flushed,
            }
            out.append(self._emit_synthetic('response.output_text.delta', delta_event, b'\n'))
        return out


class _ChatStreamBridge:
    """Sanitize usage details and rewrite local generated image links on /v1/chat/completions SSE."""

    def __init__(self, media_store):
        self.media_store = media_store
        self._rewriters = {}

    def _rewriter(self, idx):
        rew = self._rewriters.get(idx)
        if rew is None:
            rew = _StreamingMarkdownImageRewriter(self.media_store)
            self._rewriters[idx] = rew
        return rew

    def process_line(self, line):
        if not line.startswith(b'data:'):
            return [line]
        ending = b'\r\n' if line.endswith(b'\r\n') else (b'\n' if line.endswith(b'\n') else b'')
        body = line[5:len(line) - len(ending)] if ending else line[5:]
        prefix = b'data: ' if body.startswith(b' ') else b'data:'
        payload = body.lstrip(b' ')
        if not payload or payload == b'[DONE]':
            if payload == b'[DONE]':
                flushed_chunks = self.finish()
                if flushed_chunks:
                    return [*flushed_chunks, line]
            return [line]
        if (b'_tokens_details' not in payload
                and (self.media_store is None or (
                    b'!' not in payload
                    and b'finish_reason' not in payload
                    and not any(r.has_pending for r in self._rewriters.values())
                ))):
            return [line]
        try:
            obj = json.loads(payload.decode('utf-8'))
        except (UnicodeDecodeError, ValueError):
            return [line]
        if not isinstance(obj, dict):
            return [line]
        changed = _clean_usage_obj(obj.get('usage'))
        choices = obj.get('choices')
        if self.media_store is not None and isinstance(choices, list):
            for ch in choices:
                if not isinstance(ch, dict):
                    continue
                idx = ch.get('index', 0)
                delta = ch.get('delta')
                if isinstance(delta, dict) and isinstance(delta.get('content'), str):
                    new_content = self._rewriter(idx).feed(delta['content'])
                    if new_content != delta['content']:
                        delta['content'] = new_content
                        changed = True
                if ch.get('finish_reason') is not None and idx in self._rewriters:
                    flushed = self._rewriters[idx].flush()
                    if flushed:
                        if not isinstance(delta, dict):
                            delta = {}
                            ch['delta'] = delta
                        delta['content'] = (delta.get('content') or '') + flushed
                        changed = True
        if not changed:
            return [line]
        encoded = json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        return [prefix + encoded + ending]

    def finish(self):
        out = []
        for idx, rew in list(self._rewriters.items()):
            flushed = rew.flush()
            if flushed:
                obj = {'choices': [{'index': idx, 'delta': {'content': flushed}}]}
                encoded = json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                out.append(b'data: ' + encoded + b'\n\n')
        return out


def _transform_json_response(raw_bytes, media_store, *, is_responses):
    try:
        obj = json.loads(raw_bytes.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return raw_bytes
    if not isinstance(obj, dict):
        return raw_bytes
    changed = _clean_usage_obj(obj.get('usage'))
    resp = obj.get('response')
    if isinstance(resp, dict) and _clean_usage_obj(resp.get('usage')):
        changed = True
    if media_store is not None:
        if is_responses and isinstance(obj.get('output'), list):
            saved = []
            for item in obj['output']:
                if isinstance(item, dict) and item.get('type') == 'image_generation_call' and isinstance(item.get('result'), str):
                    res = media_store.save_png_b64(item['result'])
                    if res is not None:
                        saved.append(res)
            injected = False
            for item in obj['output']:
                if not isinstance(item, dict) or item.get('type') != 'message' or not isinstance(item.get('content'), list):
                    continue
                for part in item['content']:
                    if isinstance(part, dict) and part.get('type') == 'output_text' and isinstance(part.get('text'), str):
                        text = _rewrite_local_image_markdown(part['text'], media_store)
                        if saved and not injected:
                            text = text + '\n\n' + _image_markdown_block(saved)
                            injected = True
                        if text != part['text']:
                            part['text'] = text
                            changed = True
            if saved and not injected:
                obj['output'].append({
                    'id': 'msg_aurelis_' + secrets.token_hex(6),
                    'type': 'message',
                    'role': 'assistant',
                    'status': 'completed',
                    'content': [{'type': 'output_text', 'text': _image_markdown_block(saved), 'annotations': []}],
                })
                changed = True
        elif not is_responses and isinstance(obj.get('choices'), list):
            for ch in obj['choices']:
                msg = ch.get('message') if isinstance(ch, dict) else None
                if isinstance(msg, dict) and isinstance(msg.get('content'), str):
                    rewritten = _rewrite_local_image_markdown(msg['content'], media_store)
                    if rewritten != msg['content']:
                        msg['content'] = rewritten
                        changed = True
    if not changed:
        return raw_bytes
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def base_path(base, key, line=None):
    """Use only the fixed gateway, with a valid line binding for direct access."""
    if base == engine.UNIFIED_BASE and line is None and engine.is_valid_key(key):
        return '/v1'
    if (isinstance(base, str) and isinstance(line, str) and engine.LINE.fullmatch(line)
            and line not in (engine.UNIFIED_LINE, 'personal') and engine.is_device_key(key, line)):
        route = re.fullmatch(
            re.escape(f'https://{engine.HOST}/connect/') + f'({engine.LINE.pattern})/v1', base)
        if route and route[1] == line:
            return f'/connect/{route[1]}/v1'
    raise engine.SetupError('VERIFY_FAILED')


class _Handler(BaseHTTPRequestHandler):
    # HTTP/1.0 closes each response cleanly, including SSE streams without Content-Length.
    def log_message(self, *args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(30)
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

    def _authorized(self):
        token = self.headers.get('Authorization', '')
        if not token.isascii() or not hmac.compare_digest(token, 'Bearer ' + self.server.token):
            self.send_error(401)
            return False
        return True

    def do_GET(self):
        media_match = _MEDIA_PATH.fullmatch(self.path)
        if media_match is not None:
            store = getattr(self.server, 'media_store', None)
            data = store.read_media(media_match[1], media_match[2]) if store is not None else None
            if data is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header('Content-Type', 'image/png')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'private, max-age=86400')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            self.wfile.write(data)
            return
        if not self._authorized():
            return
        if self.path != '/v1/models':
            self.send_error(404)
            return
        rows = [dict(id=m, object='model', owned_by='aurelis') for m in self.server.models]
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(dict(object='list', data=rows)).encode())

    def do_POST(self):
        if not self._authorized():
            return
        is_responses = self.path == '/v1/responses'
        if is_responses:
            allowed = self.server.response_models
            upstream_suffix = '/responses'
        elif self.path == '/v1/chat/completions':
            allowed = self.server.chat_models
            upstream_suffix = '/chat/completions'
        else:
            self.send_error(404)
            return
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if self.headers.get('Transfer-Encoding') or not 0 < size <= 64 * 1024 * 1024:
                raise ValueError
            body = self.rfile.read(size)
            request = json.loads(body)
            if (len(body) != size or not isinstance(request, dict)
                    or request.get('model') not in allowed):
                raise ValueError
        except (ValueError, RecursionError):
            self.send_error(400)
            return
        if is_responses:
            body = _normalize_responses_request(request, body)
        started = False
        proxy = engine._proxy()
        upstream = None
        reusable = False
        try:
            # Use the installer's fixed, TLS-verified upstream. Never retry a POST.
            fresh_upload = len(body) >= FRESH_UPLOAD_BYTES
            if fresh_upload:
                upstream = engine.connect_for_post(UPSTREAM_RESPONSE_TIMEOUT, proxy=proxy)
            else:
                upstream, _ = self.server.pool.acquire(proxy)
            headers = {
                'Authorization': 'Bearer ' + self.server.key,
                'Content-Type': 'application/json',
                'Accept': self.headers.get('Accept', '*/*'),
                'User-Agent': 'WorkBuddyApp/1.0',
                'Connection': 'close' if fresh_upload else 'keep-alive',
            }
            for field in _FORWARD_SESSION_HEADERS:
                val = self.headers.get(field)
                if val and val.isascii():
                    headers[field] = val.strip()
            upstream.request('POST', self.server.upstream_prefix + upstream_suffix, body, headers)
            with upstream.getresponse() as reply:
                content_type = (reply.getheader('Content-Type') or '').lower()
                is_sse = 'text/event-stream' in content_type
                is_json = 'application/json' in content_type
                self.send_response(reply.status)
                for field in ('Content-Type', 'Retry-After', 'X-Request-Id'):
                    if reply.getheader(field):
                        self.send_header(field, reply.getheader(field))
                started = True
                self.end_headers()
                media_store = getattr(self.server, 'media_store', None)
                if is_sse:
                    bridge = _ResponsesStreamBridge(media_store) if is_responses else _ChatStreamBridge(media_store)
                    pending = b''
                    while chunk := reply.read1(65536):
                        pending += chunk
                        while True:
                            nl = pending.find(b'\n')
                            if nl < 0:
                                break
                            line = pending[:nl + 1]
                            pending = pending[nl + 1:]
                            for out_chunk in bridge.process_line(line):
                                self.wfile.write(out_chunk)
                        self.wfile.flush()
                    if pending:
                        for out_chunk in bridge.process_line(pending):
                            self.wfile.write(out_chunk)
                        self.wfile.flush()
                    tail = bridge.finish()
                    if tail:
                        for out_chunk in tail:
                            self.wfile.write(out_chunk)
                        self.wfile.flush()
                elif is_json:
                    raw = reply.read()
                    self.wfile.write(_transform_json_response(raw, media_store, is_responses=is_responses))
                    self.wfile.flush()
                else:
                    while chunk := reply.read1(65536):
                        self.wfile.write(chunk)
                        self.wfile.flush()
                reusable = (not fresh_upload and getattr(reply, 'will_close', True) is False
                            and reply.isclosed() is True)
        except (OSError, http.client.HTTPException):
            reusable = False
            if not started:
                self.send_error(502)
        finally:
            if upstream is not None:
                if reusable:
                    self.server.pool.release(proxy, upstream)
                else:
                    _close_quietly(upstream)


@contextmanager
def session(key, models, *, base=engine.UNIFIED_BASE, line=None,
            response_models=None, chat_models=None, image_workspace=None):
    prefix = base_path(base, key, line)
    ordered = list(dict.fromkeys(models))
    resp_allowed = set(ordered if response_models is None else response_models)
    chat_allowed = set(ordered if chat_models is None else chat_models)
    if not ordered or not (resp_allowed or chat_allowed):
        raise engine.SetupError('VERIFY_FAILED')
    with ThreadingHTTPServer(('127.0.0.1', 0), _Handler) as server:
        server.key = key
        server.models = ordered
        server.response_models = resp_allowed
        server.chat_models = chat_allowed
        server.upstream_prefix = prefix
        server.token = 'sk-' + secrets.token_hex(32)
        server.pool = _UpstreamPool()
        server.media_store = _MediaStore(image_workspace, server.server_port) if image_workspace is not None else None
        thread = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/v1', server.token
        finally:
            server.shutdown()
            thread.join()
            server.pool.close_all()
