"""Stdio MCP tool for authorized AURELIS image generation in Codex, WorkBuddy, and Claude Desktop."""
from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path, PurePath
import re
import stat
import struct
import subprocess
import sys
import threading

import aurelis_image
import engine


MODEL = 'gpt-image-2'
MAX_BATCH = 4
MAX_WORKERS = 4
VERSIONS = ('2025-06-18', '2025-03-26', '2024-11-05')
PREVIEW_RESOURCE_URI = 'ui://aurelis-image/preview.html'
PREVIEW_MIME_TYPE = 'text/html;profile=mcp-app'
MAX_INLINE_PREVIEW_BYTES = 12 * 1024 * 1024
_UNCERTAIN_PREFIXES = (
    'IMAGE_REQUEST_UNCERTAIN.', 'IMAGE_RESPONSE_INVALID.', 'IMAGE_SAVE_FAILED.',
    'IMAGE_REQUEST_FAILED.', 'NETWORK.', 'SERVICE_BUSY.',
)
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
        'directly with prompt (for one image) or prompts (an array of 2-4 prompts to generate '
        'multiple images in parallel in a single call) and respect approval. No shell or local '
        'file lookup is needed to discover or invoke it. Generate real PNG image(s) when the user '
        'requests AI image generation. On success, include the returned Markdown image(s) and '
        'original file link(s) directly in your current answer; do not call present_files or '
        'inspect the saved PNG unless the user explicitly asks to open it in a side file panel. '
        'On failure, explain the error and stop. '
        'Do not automatically retry, use another image service or substitute SVG/code drawings.'
        + FOLLOWUP_GUIDE
    ),
    'inputSchema': {
        'type': 'object',
        'properties': {
            'prompt': {'type': 'string', 'minLength': 1},
            'prompts': {
                'type': 'array',
                'items': {'type': 'string', 'minLength': 1},
                'minItems': 1,
                'maxItems': MAX_BATCH,
            },
        },
        'additionalProperties': False,
    },
    'annotations': {'readOnlyHint': False, 'destructiveHint': False, 'idempotentHint': False, 'openWorldHint': True},
}
CLAUDE_DESKTOP_TOOL = {
    'name': 'generate_image',
    'description': (
        'mcp__aurelis_image provides the AURELIS generate_image tool. '
        'If deferred, use tool_search query "generate_image". When listed, call the tool '
        'directly with the prompt and respect approval. Generate one real PNG when the user '
        'requests AI image generation. In Claude Desktop Chat, an interactive inline preview '
        'card is displayed automatically by this tool — summarize the generated image and cite '
        'the saved PNG path in inline code instead of emitting a local-path Markdown image or '
        'calling present_files (in Code mode, call SendUserFile if available). On failure, '
        'explain the error and stop. Do not automatically retry, use another image service or '
        'substitute SVG/code drawings.'
        + FOLLOWUP_GUIDE
    ),
    'inputSchema': {
        'type': 'object',
        'properties': {'prompt': {'type': 'string', 'minLength': 1}},
        'required': ['prompt'],
        'additionalProperties': False,
    },
    'annotations': TOOL['annotations'],
    '_meta': {
        'ui': {'resourceUri': PREVIEW_RESOURCE_URI},
        'ui/resourceUri': PREVIEW_RESOURCE_URI,
    },
}
PREVIEW_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AURELIS Image Preview</title>
<style>
  :root {
    color-scheme: light dark;
    --bg: #faf9f6;
    --card: #ffffff;
    --border: rgba(31, 30, 29, 0.12);
    --text: #1f1e1d;
    --muted: #6b6a65;
    --btn-bg: rgba(31, 30, 29, 0.05);
    --btn-hover: rgba(31, 30, 29, 0.11);
    --canvas: #f2f1ec;
    --accent: #2563eb;
    --err: #b91c1c;
  }
  @media (prefers-color-scheme: dark) {
    :root:not([data-theme="light"]) {
      --bg: #1e1e1c;
      --card: #262624;
      --border: rgba(255, 255, 255, 0.12);
      --text: #ecebe6;
      --muted: #a1a09a;
      --btn-bg: rgba(255, 255, 255, 0.08);
      --btn-hover: rgba(255, 255, 255, 0.15);
      --canvas: #191918;
      --accent: #60a5fa;
      --err: #f87171;
    }
  }
  :root[data-theme="dark"] {
    --bg: #1e1e1c;
    --card: #262624;
    --border: rgba(255, 255, 255, 0.12);
    --text: #ecebe6;
    --muted: #a1a09a;
    --btn-bg: rgba(255, 255, 255, 0.08);
    --btn-hover: rgba(255, 255, 255, 0.15);
    --canvas: #191918;
    --accent: #60a5fa;
    --err: #f87171;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    padding: 0;
    background: transparent;
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    font-size: 13px;
    line-height: 1.45;
  }
  .card {
    background: var(--card);
    overflow: hidden;
  }
  .stage {
    background: var(--canvas);
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 10px;
    min-height: 100px;
  }
  .stage img {
    display: block;
    max-width: 100%;
    max-height: 360px;
    width: auto;
    height: auto;
    border-radius: 8px;
    cursor: zoom-in;
    transition: max-height 140ms ease;
  }
  .stage.zoomed {
    overflow: auto;
    max-height: 640px;
    align-items: flex-start;
    justify-content: flex-start;
  }
  .stage.zoomed img {
    max-width: none;
    max-height: none;
    cursor: zoom-out;
  }
  .status {
    padding: 18px 16px;
    color: var(--muted);
    text-align: center;
  }
  .status.error { color: var(--err); }
  .footer {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px 12px;
    padding: 10px 14px;
    border-top: 1px solid var(--border);
    background: var(--card);
  }
  .meta {
    min-width: 0;
    flex: 1 1 240px;
  }
  .badge {
    font-weight: 600;
    font-size: 12px;
    color: var(--text);
  }
  .path {
    margin-top: 2px;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 11px;
    color: var(--muted);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .actions {
    display: flex;
    align-items: center;
    gap: 6px;
    flex-shrink: 0;
  }
  button {
    appearance: none;
    border: 1px solid var(--border);
    background: var(--btn-bg);
    color: var(--text);
    border-radius: 7px;
    padding: 5px 10px;
    font-size: 12px;
    font-weight: 500;
    cursor: pointer;
  }
  button:hover { background: var(--btn-hover); }
  button:disabled { opacity: 0.45; cursor: default; }
  .hidden { display: none !important; }
</style>
</head>
<body>
<div class="card">
  <div id="stage" class="stage">
    <div id="status" class="status">Generating image with AURELIS gpt-image-2…</div>
    <img id="preview" class="hidden" alt="AURELIS generated image">
  </div>
  <div id="footer" class="footer hidden">
    <div class="meta">
      <div id="badge" class="badge"></div>
      <div id="path" class="path"></div>
    </div>
    <div class="actions">
      <button id="zoomBtn" type="button" class="hidden">1:1</button>
      <button id="copyBtn" type="button">Copy path</button>
      <button id="saveBtn" type="button" class="hidden">Download PNG</button>
    </div>
  </div>
</div>
<script>
(() => {
  const stage = document.getElementById('stage');
  const statusEl = document.getElementById('status');
  const imgEl = document.getElementById('preview');
  const footer = document.getElementById('footer');
  const badgeEl = document.getElementById('badge');
  const pathEl = document.getElementById('path');
  const zoomBtn = document.getElementById('zoomBtn');
  const copyBtn = document.getElementById('copyBtn');
  const saveBtn = document.getElementById('saveBtn');

  let reqId = 1;
  let currentPath = '';
  let currentFilename = 'aurelis-image.png';
  let currentDataUrl = '';
  let blobUrl = '';

  const post = (msg) => window.parent.postMessage(msg, '*');

  const reportSize = () => {
    const rect = document.body.getBoundingClientRect();
    const w = Math.max(240, Math.ceil(rect.width));
    const h = Math.max(80, Math.ceil(document.documentElement.scrollHeight));
    post({ jsonrpc: '2.0', method: 'ui/notifications/size-changed', params: { width: w, height: h } });
  };

  const applyTheme = (ctx) => {
    const t = ctx && typeof ctx.theme === 'string' ? ctx.theme.toLowerCase() : '';
    if (t === 'dark' || t === 'light') {
      document.documentElement.setAttribute('data-theme', t);
    }
  };

  const formatBytes = (n) => {
    if (typeof n !== 'number' || !Number.isFinite(n) || n <= 0) return '';
    if (n >= 1024 * 1024) return (n / (1024 * 1024)).toFixed(2) + ' MB';
    return Math.max(1, Math.round(n / 1024)) + ' KB';
  };

  const showError = (msg) => {
    imgEl.classList.add('hidden');
    footer.classList.add('hidden');
    statusEl.className = 'status error';
    statusEl.textContent = msg || 'Image generation did not produce a preview.';
    statusEl.classList.remove('hidden');
    reportSize();
  };

  const extractPayload = (params) => {
    if (!params || typeof params !== 'object') return null;
    const metaInfo = params._meta && typeof params._meta === 'object' ? params._meta.aurelisImage : null;
    const structInfo = params.structuredContent && typeof params.structuredContent === 'object' ? params.structuredContent : null;
    const merged = Object.assign({}, structInfo || {}, metaInfo || {});
    if (!merged.dataUrl && Array.isArray(params.content)) {
      for (const block of params.content) {
        if (block && block.type === 'image') {
          const mime = block.mimeType || (block.source && block.source.media_type) || 'image/png';
          const data = block.data || (block.source && block.source.data) || '';
          if (data) {
            merged.dataUrl = 'data:' + mime + ';base64,' + data;
            break;
          }
        }
      }
    }
    return Object.keys(merged).length ? merged : null;
  };

  const renderResult = (params) => {
    if (!params || typeof params !== 'object') return;
    if (params.isError) {
      const txt = Array.isArray(params.content)
        ? params.content.map((b) => (b && b.type === 'text' ? b.text : '')).filter(Boolean).join(' ')
        : '';
      showError(txt || 'Image generation failed.');
      return;
    }
    const info = extractPayload(params);
    if (!info) {
      showError('Image saved, but preview metadata was unavailable.');
      return;
    }
    currentPath = typeof info.savedPath === 'string' ? info.savedPath : '';
    currentFilename = typeof info.filename === 'string' && info.filename ? info.filename : 'aurelis-image.png';
    currentDataUrl = typeof info.dataUrl === 'string' && info.dataUrl.startsWith('data:image/') ? info.dataUrl : '';

    const parts = [info.model || 'gpt-image-2'];
    if (info.width && info.height) parts.push(info.width + '×' + info.height);
    const sz = formatBytes(info.bytes);
    if (sz) parts.push(sz);
    badgeEl.textContent = parts.join(' · ');
    pathEl.textContent = currentPath || currentFilename;
    pathEl.title = currentPath || currentFilename;
    copyBtn.disabled = !currentPath;
    footer.classList.remove('hidden');

    if (currentDataUrl) {
      statusEl.classList.add('hidden');
      imgEl.onload = () => reportSize();
      imgEl.onerror = () => showError('Saved to ' + (currentPath || currentFilename) + ' (preview could not decode).');
      imgEl.src = currentDataUrl;
      imgEl.classList.remove('hidden');
      zoomBtn.classList.remove('hidden');
      saveBtn.classList.remove('hidden');
    } else {
      imgEl.classList.add('hidden');
      zoomBtn.classList.add('hidden');
      saveBtn.classList.add('hidden');
      statusEl.className = 'status';
      statusEl.textContent = 'PNG saved locally (file exceeds inline preview cap).';
      statusEl.classList.remove('hidden');
    }
    reportSize();
  };

  const toggleZoom = () => {
    const zoomed = stage.classList.toggle('zoomed');
    zoomBtn.textContent = zoomed ? 'Fit' : '1:1';
    reportSize();
  };
  imgEl.addEventListener('click', toggleZoom);
  zoomBtn.addEventListener('click', toggleZoom);

  copyBtn.addEventListener('click', async () => {
    if (!currentPath) return;
    let ok = false;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(currentPath);
        ok = true;
      }
    } catch (_) {}
    if (!ok) {
      try {
        const ta = document.createElement('textarea');
        ta.value = currentPath;
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        ok = document.execCommand('copy');
        ta.remove();
      } catch (_) {}
    }
    copyBtn.textContent = ok ? 'Copied' : 'Copy path';
    if (ok) setTimeout(() => { copyBtn.textContent = 'Copy path'; }, 1600);
  });

  saveBtn.addEventListener('click', () => {
    if (!currentDataUrl) return;
    try {
      const comma = currentDataUrl.indexOf(',');
      const bstr = atob(currentDataUrl.slice(comma + 1));
      const arr = new Uint8Array(bstr.length);
      for (let i = 0; i < bstr.length; i++) arr[i] = bstr.charCodeAt(i);
      if (blobUrl) URL.revokeObjectURL(blobUrl);
      blobUrl = URL.createObjectURL(new Blob([arr], { type: 'image/png' }));
      const a = document.createElement('a');
      a.href = blobUrl;
      a.download = currentFilename;
      document.body.appendChild(a);
      a.click();
      a.remove();
    } catch (_) {}
  });

  const initId = reqId++;
  window.addEventListener('message', (event) => {
    if (event.source !== window.parent) return;
    const msg = event.data;
    if (!msg || msg.jsonrpc !== '2.0') return;
    if (msg.id === initId && msg.result) {
      applyTheme(msg.result.hostContext);
      post({ jsonrpc: '2.0', method: 'ui/notifications/initialized', params: {} });
      reportSize();
      return;
    }
    if (msg.method === 'ui/notifications/host-context-changed') {
      applyTheme(msg.params);
    } else if (msg.method === 'ui/notifications/tool-input') {
      const args = msg.params && msg.params.arguments;
      if (args && typeof args.prompt === 'string' && args.prompt.trim() && imgEl.classList.contains('hidden')) {
        statusEl.className = 'status';
        statusEl.textContent = 'Generating PNG with AURELIS gpt-image-2…';
        reportSize();
      }
    } else if (msg.method === 'ui/notifications/tool-result') {
      renderResult(msg.params);
    }
  });

  if (typeof ResizeObserver === 'function') {
    new ResizeObserver(() => reportSize()).observe(document.body);
  }
  post({
    jsonrpc: '2.0',
    id: initId,
    method: 'ui/initialize',
    params: {
      protocolVersion: '2025-11-21',
      appInfo: { name: 'aurelis-image-preview', version: '1.0.0' },
      appCapabilities: {},
    },
  });
})();
</script>
</body>
</html>
"""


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


def tool_result(message, error=False, *, structured_content=None, meta=None):
    payload = {'content': [{'type': 'text', 'text': message}], 'isError': error}
    if structured_content is not None:
        payload['structuredContent'] = structured_content
    if meta is not None:
        payload['_meta'] = meta
    return payload


def _png_dimensions(raw: bytes) -> tuple[int, int] | tuple[None, None]:
    if len(raw) >= 24 and raw[:8] == b'\x89PNG\r\n\x1a\n' and raw[12:16] == b'IHDR':
        width, height = struct.unpack_from('>II', raw, 16)
        if width > 0 and height > 0:
            return width, height
    return None, None


def _claude_desktop_success(saved: Path, prompt: str) -> dict:
    target = saved.as_posix()
    raw = b''
    try:
        raw = saved.read_bytes()
    except OSError:
        raw = b''
    width, height = _png_dimensions(raw)
    size_bytes = len(raw)
    structured = {
        'model': MODEL,
        'savedPath': target,
        'filename': saved.name,
        'bytes': size_bytes,
    }
    if width is not None and height is not None:
        structured['width'] = width
        structured['height'] = height

    meta_info = {
        **structured,
        'mimeType': 'image/png',
        'prompt': prompt.strip()[:240],
    }
    if 0 < size_bytes <= MAX_INLINE_PREVIEW_BYTES:
        meta_info['dataUrl'] = 'data:image/png;base64,' + base64.b64encode(raw).decode('ascii')

    details = []
    if width is not None and height is not None:
        details.append(f'{width}x{height}')
    if size_bytes > 0:
        details.append(f'{max(1, round(size_bytes / 1024))} KB')
    detail_str = f' ({", ".join(details)})' if details else ''
    message = (
        f'Image saved to `{target}`{detail_str}.\n'
        'An interactive inline preview card is already displayed directly in Claude Desktop Chat. '
        'Summarize the generated image and cite the saved PNG path in inline code; '
        'do NOT emit a local-path Markdown image ![...](...) and do NOT call present_files '
        '(in Code mode, call SendUserFile with the saved path when available).'
    )
    return tool_result(message, structured_content=structured, meta={'aurelisImage': meta_info})


def _parse_prompts(arguments):
    if not isinstance(arguments, dict):
        return None
    keys = set(arguments)
    if keys == {'prompt'}:
        prompt = arguments['prompt']
        if isinstance(prompt, str) and prompt.strip():
            return [prompt], False
        return None
    if keys == {'prompts'}:
        items = arguments['prompts']
        if (isinstance(items, list) and 1 <= len(items) <= MAX_BATCH
                and all(isinstance(p, str) and p.strip() for p in items)):
            return list(items), True
        return None
    return None


def _prompt_digest(prompt):
    return hashlib.sha256(json.dumps({'prompt': prompt}, sort_keys=True).encode()).digest()


def _is_uncertain_message(message):
    return isinstance(message, str) and message.startswith(_UNCERTAIN_PREFIXES)


def _generate_one(workspace, key, line, prompt, reuse_session=None):
    try:
        if reuse_session is not None:
            with aurelis_image.use_session(reuse_session):
                relative = aurelis_image.generate(workspace, key, MODEL, prompt, line=line)
        else:
            relative = aurelis_image.generate(workspace, key, MODEL, prompt, line=line)
        return True, relative
    except engine.SetupError as exc:
        code = exc.code if isinstance(exc.code, str) and re.fullmatch(r'[A-Z_0-9]{1,64}', exc.code) else 'IMAGE_REQUEST_FAILED'
        return False, f'{code}. No image was delivered. Report the failure and stop. Do not retry or substitute another generator.'
    except Exception:
        # Never serialize raw subprocess, transport or internal exception details.
        return False, 'IMAGE_REQUEST_FAILED. No image was delivered. Report the failure and stop. Do not retry or substitute another generator.'


def generate_image(workspace, line, reader, arguments, *, reuse_session=None, uncertain_set=None,
                   lock=None, claude_desktop=False):
    parsed = _parse_prompts(arguments)
    if claude_desktop and parsed is not None and parsed[1]:
        return tool_result('IMAGE_PROMPT_REQUIRED. Supply only a nonempty image prompt.', True)
    if parsed is None:
        msg = (
            'IMAGE_PROMPT_REQUIRED. Supply only a nonempty image prompt.'
            if claude_desktop else
            f'IMAGE_PROMPT_REQUIRED. Supply either a nonempty prompt or prompts (1-{MAX_BATCH} nonempty strings).'
        )
        return tool_result(msg, True)
    prompts, _ = parsed
    # Some legal POSIX filenames cannot be embedded as literal Markdown destinations.
    # Reject these workspace names before a billable request.
    if any(character in workspace.as_posix() for character in '<>\n\r\\'):
        return tool_result('IMAGE_OUTPUT_UNSAFE. Select a workspace with a displayable path.', True)
    try:
        key = credential(line, reader)
    except engine.SetupError as exc:
        code = exc.code if isinstance(exc.code, str) and re.fullmatch(r'[A-Z_0-9]{1,64}', exc.code) else 'IMAGE_REQUEST_FAILED'
        return tool_result(f'{code}. No image was delivered. Report the failure and stop. Do not retry or substitute another generator.', True)
    except Exception:
        return tool_result('IMAGE_REQUEST_FAILED. No image was delivered. Report the failure and stop. Do not retry or substitute another generator.', True)

    if len(prompts) == 1:
        ok, payload = _generate_one(workspace, key, line, prompts[0], reuse_session=reuse_session)
        if not ok:
            return tool_result(payload, True)
        saved = workspace / payload
        if claude_desktop:
            return _claude_desktop_success(saved, prompts[0])
        return tool_result(
            'Image saved successfully. Include both lines below directly in your current answer. '
            'Do not call present_files unless the user explicitly asks for the file panel.\n\n'
            + markdown(saved)
        )

    # Multi-image batch: pre-check per-prompt uncertain dedupe before launching workers,
    # then generate all runnable prompts concurrently via ThreadPoolExecutor.
    digests = [_prompt_digest(p) for p in prompts]
    results = [None] * len(prompts)
    to_run = []
    if uncertain_set is not None:
        guard_ctx = lock if lock is not None else threading.Lock()
        with guard_ctx:
            for idx, digest in enumerate(digests):
                if digest in uncertain_set:
                    results[idx] = (False, 'IMAGE_REQUEST_UNCERTAIN. Check the earlier request. Do not retry.')
                else:
                    to_run.append((idx, prompts[idx]))
    else:
        to_run = list(enumerate(prompts))

    if to_run:
        with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(to_run))) as pool:
            futures = [
                (idx, pool.submit(_generate_one, workspace, key, line, prompt, reuse_session))
                for idx, prompt in to_run
            ]
            for idx, fut in futures:
                ok, payload = fut.result()
                results[idx] = (ok, payload)
                if not ok and uncertain_set is not None and _is_uncertain_message(payload):
                    guard_ctx = lock if lock is not None else threading.Lock()
                    with guard_ctx:
                        uncertain_set.add(digests[idx])

    succeeded = [(idx, payload) for idx, (ok, payload) in enumerate(results) if ok]
    failed = [(idx, payload) for idx, (ok, payload) in enumerate(results) if not ok]
    if not succeeded:
        lines = [f'Image {idx + 1} failed: {msg}' for idx, msg in failed]
        return tool_result('\n'.join(lines), True)

    blocks = []
    for idx, (ok, payload) in enumerate(results):
        if ok:
            blocks.append(f'### Image {idx + 1}\n\n' + markdown(workspace / payload))
        else:
            blocks.append(f'### Image {idx + 1} (failed)\n\n{payload}')
    header = (
        f'{len(succeeded)} of {len(prompts)} images saved successfully. '
        'Include the Markdown below directly in your current answer. '
        'Do not call present_files unless the user explicitly asks for the file panel.'
    )
    if failed:
        header += ' Report any failed item(s) without retrying them.'
    return tool_result(header + '\n\n' + '\n\n'.join(blocks), error=False)


def rpc_error(request_id, code, message):
    return {'jsonrpc': '2.0', 'id': request_id, 'error': {'code': code, 'message': message}}


class Server:
    def __init__(self, workspace, line=None, reader=None, *, claude_desktop=False):
        self.workspace = workspace
        self.line = line
        self.reader = reader
        self.claude_desktop = bool(claude_desktop)
        self.initialized = False
        # Keep only hashes in memory. Never resend a previously accepted call or
        # a prompt whose original generation might already have been billed.
        self.completed = set()
        self.uncertain = set()
        self._lock = threading.Lock()
        self._reuse_session = aurelis_image.ReuseSession()

    def close(self):
        self._reuse_session.close()

    def _call_tool(self, request_id, params):
        if params.get('name') != TOOL['name']:
            return rpc_error(request_id, -32602, 'Unknown tool')
        arguments = params.get('arguments')
        parsed = _parse_prompts(arguments)
        single_digest = _prompt_digest(parsed[0][0]) if parsed is not None and len(parsed[0]) == 1 else None
        with self._lock:
            if request_id in self.completed:
                return rpc_error(request_id, -32600, 'Duplicate image call. Do not retry.')
            if single_digest is not None and single_digest in self.uncertain:
                return {'jsonrpc': '2.0', 'id': request_id, 'result': tool_result('IMAGE_REQUEST_UNCERTAIN. Check the earlier request. Do not retry.', True)}
        result = generate_image(
            self.workspace, self.line, self.reader, arguments,
            reuse_session=self._reuse_session,
            uncertain_set=self.uncertain,
            lock=self._lock,
            claude_desktop=self.claude_desktop,
        )
        message = result['content'][0]['text']
        with self._lock:
            if not result['isError'] or _is_uncertain_message(message):
                self.completed.add(request_id)
                if result['isError'] and single_digest is not None:
                    self.uncertain.add(single_digest)
        return {'jsonrpc': '2.0', 'id': request_id, 'result': result}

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
        tool_spec = CLAUDE_DESKTOP_TOOL if self.claude_desktop else TOOL
        if method == 'initialize':
            version = params.get('protocolVersion')
            if not isinstance(version, str):
                return rpc_error(request_id, -32602, 'Invalid protocolVersion')
            self.initialized = True
            capabilities = {'tools': {'listChanged': False}}
            if self.claude_desktop:
                capabilities['resources'] = {'listChanged': False}
            result = {
                'protocolVersion': version if version in VERSIONS else VERSIONS[0],
                'capabilities': capabilities,
                'serverInfo': {'name': 'aurelis-image', 'version': '1.1.0' if self.claude_desktop else '1.0.0'},
                'instructions': tool_spec['description'],
            }
        elif method == 'ping':
            result = {}
        elif not self.initialized:
            return rpc_error(request_id, -32002, 'Server not initialized')
        elif method == 'tools/list':
            result = {'tools': [tool_spec]}
        elif method == 'resources/list' and self.claude_desktop:
            result = {
                'resources': [{
                    'uri': PREVIEW_RESOURCE_URI,
                    'name': 'AURELIS Image Preview',
                    'description': 'Interactive inline preview card for AURELIS gpt-image-2 PNG output.',
                    'mimeType': PREVIEW_MIME_TYPE,
                }]
            }
        elif method == 'resources/read' and self.claude_desktop:
            uri = params.get('uri')
            if not isinstance(uri, str) or not uri:
                return rpc_error(request_id, -32602, 'Invalid params')
            if uri != PREVIEW_RESOURCE_URI:
                return rpc_error(request_id, -32002, 'Resource not found')
            result = {
                'contents': [{
                    'uri': PREVIEW_RESOURCE_URI,
                    'mimeType': PREVIEW_MIME_TYPE,
                    'text': PREVIEW_HTML,
                    '_meta': {'ui': {'prefersBorder': True}},
                }]
            }
        elif method == 'tools/call':
            return self._call_tool(request_id, params)
        else:
            return rpc_error(request_id, -32601, 'Method not found')
        return {'jsonrpc': '2.0', 'id': request_id, 'result': result}

    def serve(self, source, sink):
        sink_lock = threading.Lock()

        def write_response(response):
            if response is None:
                return
            encoded = json.dumps(response, ensure_ascii=True).encode('ascii') + b'\n'
            with sink_lock:
                sink.write(encoded)
                sink.flush()

        futures = []
        try:
            with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
                for line in source:
                    try:
                        request = json.loads(line.decode('utf-8'))
                    except (ValueError, UnicodeError):
                        write_response(rpc_error(None, -32700, 'Parse error'))
                        continue
                    is_tool_call = (
                        isinstance(request, dict)
                        and request.get('jsonrpc') == '2.0'
                        and request.get('method') == 'tools/call'
                        and 'id' in request
                        and self.initialized
                    )
                    if is_tool_call:
                        futures.append(pool.submit(lambda req=request: write_response(self.dispatch(req))))
                    else:
                        write_response(self.dispatch(request))
                for fut in futures:
                    fut.result()
        finally:
            self.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', type=Path, required=True)
    parser.add_argument('--line')
    parser.add_argument('--claude-desktop', action='store_true')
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
    Server(
        args.workspace,
        args.line,
        'installed' if args.installed else args.reader,
        claude_desktop=args.claude_desktop,
    ).serve(sys.stdin.buffer, sys.stdout.buffer)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
