import base64, copy, hashlib, json, os, pathlib, re, sys, tempfile, tomllib, uuid
path = pathlib.Path(sys.argv[1])
spec = base64.b64decode(sys.argv[2]).decode()
settings = tomllib.loads(spec)
pid = settings['model_provider']
block = '[model_providers.' + pid + ']'
def stop(msg):
    sys.exit(str(path) + ': ' + msg)
if path.is_symlink():
    stop('Refusing to replace a symlink.')
raw = path.read_bytes() if path.exists() else None
text = (raw or b'').decode('utf-8-sig')
nl = '\r\n' if '\r\n' in text else '\n'
lines = text.splitlines(keepends=True)
if lines and not lines[-1].endswith('\n'):
    lines[-1] += nl
def parse(s):
    try:
        return tomllib.loads(s)
    except tomllib.TOMLDecodeError as e:
        pos = re.search(r'line [0-9]+, column [0-9]+', str(e))
        stop('Invalid TOML or duplicate key at ' + (pos[0] if pos else 'end of file') + '. Resolve conflicts first.')
# Only collapse exact repeated simple root assignments in a broken file.
repaired = False
try:
    before = tomllib.loads(text)
except tomllib.TOMLDecodeError:
    seen = set()
    for i,row in enumerate(lines):
        if row.lstrip().startswith('[') or row.count('"') > 2 or "'" in row or row.rstrip().endswith(('=', '[', '{')):
            break
        if re.fullmatch(r'\s*(?:model|model_provider)\s*=\s*"[A-Za-z0-9_./:@+-]+"\s*', row):
            if row.strip() in seen:
                lines[i] = nl
                repaired = True
            seen.add(row.strip())
    before = parse(''.join(lines))
ids = list(dict.fromkeys(base64.b64decode(sys.argv[3]).decode().split(',')))
model_pat = r'[A-Za-z0-9@][A-Za-z0-9._@/:-]{0,159}' if pid == 'aurelis' or re.fullmatch(r'aurelis-[a-z][a-z0-9-]{0,27}-device', pid) else r'gpt-[A-Za-z0-9._-]{1,120}'
ids = [x for x in ids if re.fullmatch(model_pat, x)]
if not ids:
    stop('Invalid catalog.')
if settings.get('model') and settings['model'] not in ids:
    stop('Selected model not in device catalog.')
# Reuse client metadata only on exact ID match. Never alias a different model.
native = {}
for src in [path.parent / 'models_cache.json', *map(pathlib.Path, sys.argv[4:])]:
    try:
        data = json.loads(src.read_bytes())
        for m in data['models']:
            if m.get('base_instructions') or (m.get('model_messages') or {}).get('instructions_template'):
                native[m['slug']] = m
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        continue
models = []
# Codex marks the first model as the default in model/list.
ids.sort(key=lambda slug: (slug != settings.get('model'), not slug.startswith('gpt-'), slug))
for slug in ids:
    m = native.get(slug) or dict(
        slug=slug, display_name=slug, base_instructions='You are a coding assistant.',
        shell_type='unified_exec', support_verbosity=False, experimental_supported_tools=[],
        truncation_policy=dict(mode='tokens',limit=10000),
        default_reasoning_level='medium' if slug.startswith('gpt-') else None,
        supported_reasoning_levels=[dict(effort=x, description=x.title()) for x in
            ('low','medium','high','xhigh')] if slug.startswith('gpt-') else [])
    m.update(visibility='list', supported_in_api=True, priority=len(models)+1)
    # Only the managed catalog gets a source label. The wire slug stays unchanged.
    if pid == 'aurelis' or pid.startswith('aurelis-'):
        m['display_name'] = 'AURELIS · ' + slug
    elif slug.startswith('gpt-'):
        m['display_name'] = 'GPT ' + slug[4:].replace('-', ' ').title()
    if slug == 'gpt-6.3-astra':
        # Codex 0.179.0 bundled metadata for this exact model. A clean install
        # has no native cache yet. Include its context and image metadata
        # while preserving existing exact cache values.
        modalities = m.get('input_modalities')
        if not isinstance(modalities, list):
            modalities = ['text', 'image']
        m['input_modalities'] = [mode for mode in modalities if mode != 'audio']
        m.setdefault('supports_image_detail_original', True)
        m.setdefault('web_search_tool_type', 'text_and_image')
        m.setdefault('context_window', 272000)
        m.setdefault('max_context_window', 872000)
        m.setdefault('effective_context_window_percent', 95)
    # Match the five wire levels accepted by the Responses route, including on older clients.
    if re.fullmatch(r'gpt-(?:6[.]3-astra|6[.]2-(?:astra|sol)|6[.]1-(?:sol|terra)|6-(?:astra|sol|luna)|5[.]6-(?:sol|terra|luna))', slug):
        levels = ('low','medium','high','xhigh','max')
        m['supported_reasoning_levels'] = [dict(effort=x,description='Extra High' if x=='xhigh' else x.title()) for x in levels]
        if m.get('default_reasoning_level') not in levels:
            m['default_reasoning_level'] = 'medium'
        m['supports_search_tool'] = True
    models.append(m)
payload = json.dumps(dict(models=models),ensure_ascii=False).encode('utf-8')
digest = hashlib.sha256(payload).hexdigest()[:16]
catalog = path.with_name(pid + '-' + digest + '.json').absolute()
settings['model_catalog_json'] = str(catalog)
target = copy.deepcopy(before)
providers = target.setdefault('model_providers', {})
if not isinstance(providers, dict):
    stop('Invalid model_providers.')
old = providers.get(pid, {})
new = settings['model_providers'][pid]
if not isinstance(old, dict) or set(old) - set(new) - {'experimental_bearer_token'}:
    stop('Custom settings in ' + block + '. Review before replacing.')
providers[pid] = new
first = next((i for i,s in enumerate(lines) if s.lstrip().startswith('[')),len(lines))
for k in ('model_provider','model','model_catalog_json'):
    if k not in settings:
        continue
    target[k] = settings[k]
    if before.get(k) == settings[k]:
        continue
    row = k + ' = ' + json.dumps(settings[k]) + nl
    if k in before:
        matches = [i for i in range(first) if re.match(r'^\s*'+k+r'\s*=',lines[i])]
        if len(matches) != 1:
            stop('Review root setting ' + k)
        lines[matches[0]] = row
    else:
        lines.insert(first,row)
        first += 1
if old != new:
    if pid in before.get('model_providers', {}):
        indices = [i for i,s in enumerate(lines) if s.split('#')[0].strip() == block]
        if len(indices) != 1:
            stop('Review table ' + block)
        start = indices[0]
        end = next((i for i in range(start+1,len(lines)) if lines[i].lstrip().startswith('[')),len(lines))
        del lines[start:end]
    lines.append(nl + spec[spec.index(block):].replace('\n',nl) + nl)
out = ''.join(lines)
if parse(out) != target:
    stop('Unexpected changes. Original preserved.')
path.parent.mkdir(parents=True,exist_ok=True)
if not catalog.exists() or catalog.read_bytes() != payload:
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        stage = pathlib.Path(f.name)
    try:
        stage.write_bytes(payload)
        os.replace(stage,catalog)
    finally:
        stage.unlink(missing_ok=True)
if repaired or target != before:
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        tmp = pathlib.Path(f.name)
    try:
        tmp.write_bytes(out.encode('utf-8'))
        if parse(tmp.read_text(encoding='utf-8')) != target:
            stop('Validation failed.')
        if raw is not None:
            backup = path.with_name('config.toml.aurelis-backup.'+uuid.uuid4().hex)
            with backup.open('xb') as f:
                f.write(raw)
            print('Backup:',ascii(str(backup)))
        if (path.read_bytes() if path.exists() else None) != raw:
            stop('File changed. Please retry.')
        os.replace(tmp,path)
    finally:
        tmp.unlink(missing_ok=True)
