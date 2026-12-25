"""Separate the fields setup manages from everything else in a client's own configuration."""
import copy
import hashlib
import json
import math
from pathlib import Path
import re
try:
    import tomllib
except ModuleNotFoundError:
    import toml_compat
    tomllib = toml_compat.install()

EFFORT = 'model_reasoning_effort'
ROOT_KEYS = ('model', 'model_provider', 'model_catalog_json')
CONTINUE_KEY = 'AURELIS_CONTINUE_API_KEY'
CONTINUE_HEADER = {'name': 'AURELIS GPT 专线', 'version': '1.0.0', 'schema': 'v1'}
GEMINI_MANAGED = {
    ('security', 'auth', 'selectedType'): 'gemini-api-key',
    ('security', 'auth', 'enforcedType'): 'gemini-api-key',
    ('advanced', 'ignoreLocalEnv'): True,
}
# Defaults are written once. The user can change them, so they are never a conflict.
GEMINI_DEFAULTS = {
    ('general', 'enableAutoUpdate'): False,
    ('privacy', 'usageStatisticsEnabled'): False,
    ('telemetry', 'enabled'): False,
}
# Child processes also receive the credential under these names.
ALIASES = {'gemini': ('GEMINI_API_KEY',), 'claude': ('ANTHROPIC_AUTH_TOKEN',), 'continue': (CONTINUE_KEY,)}
SPACE = re.compile(r'(?:[ \t\r\n]|//[^\r\n]*|/\*.*?\*/)*', re.DOTALL)
TOML_TOKENS = re.compile(r''' "(?:[^"\\]|\\.)*" | '[^']*' | \#[^\r\n]* ''', re.VERBOSE)
ENDPOINT = re.compile(r'(?i)(?:url|uri|host|endpoint|proxy|apibase)$')
LIMIT = 1024 * 1024


def kind(path):
    """The client format stored at a managed path, or None for a file only setup writes."""
    path = Path(path)
    if path.name == 'settings.json':
        return 'gemini' if path.parent.name == '.gemini' else 'pi-settings'
    return {'config.toml': 'codex', 'models.json': 'pi', 'opencode.json': 'opencode',
            'opencode.jsonc': 'opencode', 'cordis.patch.yml': 'dsh', 'config.yaml': 'continue',
            'aurelis-settings.json': 'claude'}.get(path.name)


def same(left, right):
    """Compare values without conflating bool, int and float."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(same(left[key], right[key]) for key in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(map(same, left, right))
    return left == right or isinstance(left, float) and math.isnan(left) and math.isnan(right)


# JSON with comments. Each node keeps its position, so an edit changes only that value.
def _skip(text, at):
    return SPACE.match(text, at).end()


def _node(text, start):
    """Return (start, end, value, parts), where parts are (start, key, node)."""
    opening = text[start:start + 1]
    if opening not in ('{', '['):
        value, end = json.JSONDecoder().raw_decode(text, start)
        return start, end, value, None
    closing = '}' if opening == '{' else ']'
    parts, seen, at = [], set(), _skip(text, start + 1)
    while text[at:at + 1] != closing:
        begin, name = at, len(parts)
        if opening == '{':
            if text[at:at + 1] != '"':
                raise ValueError('Expected a property name')
            name, at = json.JSONDecoder().raw_decode(text, at)
            at = _skip(text, at)
            if text[at:at + 1] != ':' or name in seen:
                raise ValueError('Invalid property')
            seen.add(name)
            at = _skip(text, at + 1)
        item = _node(text, at)
        parts.append((begin, name, item))
        at = _skip(text, item[1])
        if text[at:at + 1] == ',':
            at = _skip(text, at + 1)
        elif text[at:at + 1] != closing:
            raise ValueError('Expected a separator')
    value = ({name: item[2] for _, name, item in parts} if opening == '{'
             else [item[2] for _, _, item in parts])
    return start, at + 1, value, parts


def _document(text):
    try:
        root = _node(text, _skip(text, 0))
    except RecursionError:
        raise ValueError('Nested too deeply') from None
    if _skip(text, root[1]) != len(text):
        raise ValueError('Unexpected content')
    return root


def _text(raw):
    if len(raw) > LIMIT:
        raise ValueError('File too large')
    return raw.decode('utf-8-sig')


def load(path, raw):
    if raw is None:
        return [] if kind(path) == 'dsh' else {}
    data = tomllib.loads(_text(raw)) if kind(path) == 'codex' else _document(_text(raw))[2]
    if not isinstance(data, list if kind(path) == 'dsh' else dict):
        raise ValueError('Unexpected configuration')
    return data


def _render(value, text, at):
    if '\n' not in text:
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    line = text[text.rfind('\n', 0, at) + 1:at]
    newline = '\r\n' if '\r\n' in text else '\n'
    return json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2).replace(
        '\n', newline + line[:len(line) - len(line.lstrip(' \t'))])


def _drop(text, parts, index):
    begin, _, item = parts[index]
    head, tail = text[:begin], text[item[1]:]
    following = _skip(text, item[1])
    if text[following:following + 1] == ',':
        tail = text[item[1]:following] + text[following + 1:]
    elif index:
        comma = _skip(text, parts[index - 1][2][1])
        head = text[:comma] + text[comma + 1:begin]
    line = head.rfind('\n') + 1
    blank = re.match(r'[ \t]*\r?\n', tail)
    if blank and not head[line:].strip(' \t'):
        head, tail = head[:line], tail[blank.end():]
    return head + tail


def _append(text, node, label, value):
    start, _, _, parts = node
    newline = '\r\n' if '\r\n' in text else '\n'
    if not parts:
        if '\n' not in text:
            return text[:start + 1] + label + _render(value, text, start) + text[start + 1:]
        line = text[text.rfind('\n', 0, start) + 1:start]
        lead = newline + line[:len(line) - len(line.lstrip(' \t'))]
        body = label + _render(value, text, start).replace(newline, newline + '  ')
        return text[:start + 1] + lead + '  ' + body + lead + text[start + 1:].lstrip(' \t\r\n')
    begin, _, last = parts[-1]
    lead = text[text.rfind('\n', 0, begin) + 1:begin]
    separator = ',' + (newline + lead if '\n' in text and not lead.strip(' \t') else ' ')
    return text[:last[1]] + separator + label + _render(value, text, begin) + text[last[1]:]


def _edit(text, node, desired):
    """Apply the first difference between one parsed value and the desired value."""
    start, end, value, parts = node
    if isinstance(value, dict) and isinstance(desired, dict):
        for index, (_, name, item) in enumerate(parts):
            if name not in desired:
                return _drop(text, parts, index)
            if not same(item[2], desired[name]):
                return _edit(text, item, desired[name])
        name = next(name for name in desired if name not in value)
        return _append(text, node, json.dumps(name, ensure_ascii=False) + ': ', desired[name])
    if (isinstance(value, list) and isinstance(desired, list)
            and all(isinstance(item, dict) for item in value + desired)):
        changed = next((i for i, pair in enumerate(zip(value, desired)) if not same(*pair)), len(desired))
        if len(desired) < len(value):
            return _drop(text, parts, changed)
        if changed < len(value):
            return _edit(text, parts[changed][2], desired[changed])
        return _append(text, node, '', desired[len(value)])
    return text[:start] + _render(desired, text, start) + text[end:]


def patch(raw, desired):
    """Change only the values that differ. Comments, order and layout stay as they were."""
    if raw is None:
        return (json.dumps(desired, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode()
    text = _text(raw)
    while not same((node := _document(text))[2], desired):
        text = _edit(text, node, desired)
    return (b'\xef\xbb\xbf' if raw.startswith(b'\xef\xbb\xbf') else b'') + text.encode()


def _get(data, keys):
    for key in keys:
        if not isinstance(data, dict) or key not in data:
            return None, False
        data = data[key]
    return data, True


def _put(data, keys, value):
    for key in keys[:-1]:
        data = data.setdefault(key, {})
        if not isinstance(data, dict):
            raise ValueError('Unexpected configuration')
    data[keys[-1]] = value


def _revert(data, original, keys):
    """Give one managed field its value from before setup, or remove it."""
    value, found = _get(original, keys)
    if found:
        _put(data, keys, copy.deepcopy(value))
    elif _get(data, keys)[1]:
        del _get(data, keys[:-1])[0][keys[-1]]
        for depth in range(len(keys) - 1, 0, -1):
            if _get(data, keys[:depth])[0] == {} and not _get(original, keys[:depth])[1]:
                del _get(data, keys[:depth - 1])[0][keys[depth - 1]]


def _rows(rows, plugin):
    if not all(isinstance(row, dict) for row in rows):
        raise ValueError('Unexpected configuration')
    return next((row for row in rows if row.get('id') == plugin
                 or row.get('name') == '@deepseek-ai/dsh-' + plugin), None)


def _without_json(path, data, original, provider):
    """Remove managed values from parsed settings, using the values from before setup."""
    name = kind(path)
    if name == 'pi':
        _revert(data, original, ('providers', provider))
    elif name == 'pi-settings':
        if data.get('defaultProvider') == provider:
            _revert(data, original, ('defaultProvider',))
            _revert(data, original, ('defaultModel',))
        # Team profiles keep the client's own default. A value found there belongs to the user.
        if (provider in ('aurelis-personal', 'aurelis') and 'profiles' in Path(path).parts
                and _get(data, ('retry', 'enabled'))[0] is False):
            _revert(data, original, ('retry', 'enabled'))
    elif name == 'opencode':
        for group in ('provider', 'providers'):
            _revert(data, original, (group, provider))
        if str(data.get('model')).startswith(provider + '/'):
            _revert(data, original, ('model',))
    elif name == 'gemini':
        for keys in GEMINI_MANAGED:
            _revert(data, original, keys)
        for keys, value in GEMINI_DEFAULTS.items():
            if same(_get(data, keys)[0], value):
                _revert(data, original, keys)
    elif name == 'claude':
        for keys in [(key,) for key in ('model', 'availableModels', 'modelPicker')] + [
                ('env', key) for key in list(data.get('env', {})) if key.startswith('ANTHROPIC_')]:
            _revert(data, original, keys)
        if data.get('effortLevel') == 'medium':
            _revert(data, original, ('effortLevel',))
        if data.get('skipWebFetchPreflight') is True:
            _revert(data, original, ('skipWebFetchPreflight',))
    elif name == 'continue':
        models = data.get('models')
        if not isinstance(models, list):
            raise ValueError('Unexpected configuration')
        data['models'] = [row for row in models if CONTINUE_KEY not in json.dumps(row)]
        if not data['models'] and all(data.get(key) == value for key, value in CONTINUE_HEADER.items()):
            for key in ('models', *CONTINUE_HEADER):
                _revert(data, original, (key,))
    elif name == 'dsh':
        for plugin, keys in (('agent-default-model', (('provider',), ('model',))),
                             ('llm-pi-ai', (('providers', provider),))):
            row, previous = _rows(data, plugin), _rows(original, plugin)
            if row is None or (plugin == 'agent-default-model'
                               and _get(row, ('config', 'provider'))[0] != provider):
                continue
            for key in keys:
                _revert(row, previous or {}, ('config', *key))
            if previous is None and not row.keys() - {'id'}:
                data.remove(row)
    return data


# TOML keeps its text. A statement is one heading or assignment, including its continuation lines.
def _statements(text):
    lines, prefix, index = re.findall(r'[^\n]*\n|[^\n]+', text), (), 0
    while index < len(lines):
        for end in range(index + 1, len(lines) + 1):
            block = ''.join(lines[index:end])
            try:
                value = tomllib.loads(block)
                break
            except tomllib.TOMLDecodeError:
                continue
        else:
            raise ValueError('Incomplete TOML statement')
        index, keys = end, ()
        heading = block.lstrip(' \t\ufeff').startswith('[')
        while isinstance(value, dict) and len(value) == 1:
            (key, value), = value.items()
            keys += (key,)
        if heading:
            prefix = keys
        yield block, (keys if heading or not keys else prefix + keys), heading


def _comment(block):
    found = next((match for match in TOML_TOKENS.finditer(block) if match[0].startswith('#')), None)
    return block[:len(block) - len(block.lstrip(' \t'))] + block[found.start():] if found else ''


def _original_effort(path, settings, original):
    """Setup may have replaced an effort which the selected model does not offer."""
    effort = original.get(EFFORT)
    try:
        catalog = json.loads(Path(settings['model_catalog_json']).read_bytes())
        selected, = (row for row in catalog['models'] if row['slug'] == settings['model'])
        levels = {row['effort'] for row in selected['supported_reasoning_levels']}
        if effort is not None and effort not in levels and settings[EFFORT] == selected['default_reasoning_level']:
            return effort
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def _without_toml(path, raw, before, provider):
    text, previous = _text(raw), _text(before) if before else ''
    settings, original = tomllib.loads(text), tomllib.loads(previous)
    table = ('model_providers', provider)
    roots = ROOT_KEYS if settings.get('model_provider') == provider else tuple(
        key for key in ('model_catalog_json',)
        if Path(str(settings.get(key))).name.startswith(provider + '-'))
    if _original_effort(path, settings, original):
        roots += (EFFORT,)
    target = copy.deepcopy(settings)
    for keys in (*((key,) for key in roots), table):
        _revert(target, original, keys)

    def managed(keys):
        return keys[:2] == table or len(keys) > 0 and keys[0] in roots

    top, rest, after_table = [], [], False
    for block, keys, heading in _statements(text):
        if managed(keys) or heading and keys == table[:1] and table[0] not in target:
            before_heading = rest or top
            if heading and before_heading and not before_heading[-1].strip():
                before_heading.pop()
            note = _comment(block)
            if note:
                (rest if rest or keys[:1] == table[:1] else top).append(note)
            after_table = keys[:1] == table[:1]
            continue
        if after_table and not block.strip():
            after_table = False
            continue
        if heading or rest:
            rest.append(block)
        else:
            top.append(block)
        after_table = after_table and not keys
    newline = '\r\n' if '\r\n' in text else '\n'
    saved = [(block, keys) for block, keys, _ in _statements(previous) if managed(keys)]
    top += [block for block, keys in saved if keys[:2] != table]
    if any(keys[:2] == table for _, keys in saved):
        rest += [newline, *(block for block, keys in saved if keys[:2] == table)]
    blocks = top + rest
    for index, block in enumerate(blocks[:-1]):
        if not block.endswith('\n'):
            blocks[index] += newline
    result = ''.join(blocks)
    found = tomllib.loads(result)
    for data in (found, target):
        if data.get(table[0]) == {}:
            # No text is left when the last provider is removed.
            del data[table[0]]
    if not same(found, target):
        raise ValueError('Managed settings cannot be separated')
    bom = b'\xef\xbb\xbf' if raw.startswith(b'\xef\xbb\xbf') else b''
    return bom + result.encode() if result.strip() else None


def without_managed(path, raw, before, provider):
    """Return the user's current file with each managed field as it was before setup."""
    try:
        if kind(path) == 'codex':
            return _without_toml(path, raw, before, provider)
        original = load(path, before)
        desired = _without_json(path, load(path, raw), original, provider)
        result = patch(raw, desired)
        empty = not desired and before is None and not re.search(r'//|/\*', _text(result))
        return None if empty else result
    except (AttributeError, TypeError, KeyError, RecursionError):
        raise ValueError('Unexpected configuration') from None


def merge(path, raw, rendered):
    """Apply a rendered profile to the user's current file without touching other values."""
    if raw is None or kind(path) in (None, 'codex'):
        return rendered
    desired = load(path, rendered)
    name = kind(path)
    if name in ('gemini', 'claude', 'continue'):
        ours, desired = desired, load(path, raw)
        if (name == 'claude' and not isinstance(desired.get('env', {}), dict)
                or name == 'continue' and not isinstance(desired.get('models', []), list)):
            raise ValueError('Unexpected configuration')
        if name == 'gemini':
            for keys in (*GEMINI_DEFAULTS, *GEMINI_MANAGED):
                value, rendered = _get(ours, keys)
                if rendered and (keys in GEMINI_MANAGED or not _get(desired, keys)[1]):
                    _put(desired, keys, value)
        elif name == 'claude':
            effort = desired.get('effortLevel', ours.get('effortLevel'))
            desired = _without_json(path, desired, {}, '')
            env = {**desired.get('env', {}), **ours.pop('env', {})}
            desired.update(ours, **({'env': env} if env else {}))
            if effort and ours:
                desired['effortLevel'] = effort
        else:
            others = [row for row in desired.get('models', []) if CONTINUE_KEY not in json.dumps(row)]
            desired = {**ours, **desired, 'models': ours['models'] + others}
    return patch(raw, desired)


def _toml(value):
    if isinstance(value, dict):
        return '{ ' + ', '.join(f'{_toml(key)} = {_toml(item)}' for key, item in value.items()) + ' }'
    if isinstance(value, list):
        return '[' + ', '.join(map(_toml, value)) + ']'
    if isinstance(value, (str, bool)):
        return json.dumps(value, ensure_ascii=False).replace('\x7f', '\\u007f')
    return str(value)


def codex_extras(raw, provider, rendered):
    """Options the user added to the managed provider, as TOML lines for its table."""
    entry = _get(tomllib.loads(_text(raw)), ('model_providers', provider))[0] or {}
    wanted = tomllib.loads(rendered)['model_providers'][provider]
    extras = {key: value for key, value in entry.items() if key not in wanted}
    if not extras:
        return ''
    table, blocks = f'[model_providers.{provider}]\n', []
    for block, keys, _ in _statements(_text(raw)):
        if keys[:2] == ('model_providers', provider) and len(keys) > 2 and keys[2] not in wanted:
            blocks.append(block if block.endswith('\n') else block + '\n')
    for text in (''.join(blocks), ''.join(f'{_toml(key)} = {_toml(value)}\n' for key, value in extras.items())):
        # The user's own lines fit unless they used dotted keys or an inline table.
        try:
            if same(tomllib.loads(table + text), {'model_providers': {provider: extras}}):
                return text
        except tomllib.TOMLDecodeError:
            pass
    raise ValueError('Provider options cannot be separated')


def reusable(path, raw, variable):
    """Whether managed fields can be added to this text without keeping a redirected credential."""
    if raw is None:
        return True
    try:
        data = load(path, raw)
    except ValueError:
        return False
    text = json.dumps(data, default=str, ensure_ascii=False)
    redirected = kind(path) == 'codex' and 'model_provider' in data.get('profiles', {}).get(data.get('profile'), {})
    return not redirected and not any(name in text for name in (variable, *ALIASES.get(kind(path), ())))


def complete(path, raw, base):
    """Add the fixed address to a Claude profile written without it. Other settings could supply another."""
    data = load(path, raw)
    if 'availableModels' in data and 'ANTHROPIC_BASE_URL' not in (env := data.setdefault('env', {})):
        env['ANTHROPIC_BASE_URL'] = base.removesuffix('/v1')
        return patch(raw, data)
    return raw


def without_earlier_retry(path, raw, before):
    """Remove the Pi setting which 1.2.7 and earlier wrote only if the user had no retry settings."""
    data = load(path, raw)
    if 'retry' in load(path, before) or _get(data, ('retry', 'enabled'))[0] is not False:
        return raw
    _revert(data, {}, ('retry', 'enabled'))
    return patch(raw, data)


def _endpoints(value, base):
    if isinstance(value, dict):
        return all((not ENDPOINT.search(key) or item == base) and _endpoints(item, base)
                   for key, item in value.items())
    return not isinstance(value, list) or all(_endpoints(item, base) for item in value)


def _check_codex(path, data, provider, base, variable, ids, planned):
    entry = data['model_providers'].pop(provider)
    catalog = Path(data['model_catalog_json'])
    raw = planned[catalog] if catalog in planned else catalog.read_bytes()
    selected = data.get('profiles', {}).get(data.get('profile'), {})
    return (data['model_provider'] == provider and selected.get('model_provider', provider) == provider
            and entry['base_url'] == base and entry['wire_api'] == 'responses' and entry['env_key'] == variable
            and entry['requires_openai_auth'] is False and not entry.keys() & {'auth', 'experimental_bearer_token'}
            and _endpoints(entry, base) and catalog.parent == Path(path).parent and not catalog.is_symlink()
            and catalog.name == f'{provider}-{hashlib.sha256(raw).hexdigest()[:16]}.json'
            and (ids is None or data['model'] in ids
                 and selected.get('model', data['model']) in ids
                 and sorted(row['slug'] for row in json.loads(raw)['models']) == sorted(ids)))


def _check_json(path, data, provider, base, variable, ids, _planned):
    name = kind(path)

    def allowed(model):
        return isinstance(model, str) and (ids is None or model in ids)

    if name == 'pi':
        entry = data['providers'].pop(provider)
        allowed_apis = ('openai-responses',) if '/connect/' in base else ('openai-completions', 'openai-responses')
        return (entry['baseUrl'] == base
                and entry['apiKey'] in ('$' + variable, f'!printenv {variable}')
                and _endpoints(entry, base)
                and entry['api'] in allowed_apis
                and all(row.get('api', entry['api']) == entry['api'] for row in entry['models'])
                and all(allowed(row['id']) for row in entry['models']))
    if name == 'pi-settings':
        return data['defaultProvider'] == provider and allowed(data['defaultModel'])
    if name == 'opencode':
        if 'provider' in data and 'providers' in data:
            return False
        entry = data['provider' if 'provider' in data else 'providers'].pop(provider)
        legacy = 'options' in entry
        settings = entry['options' if legacy else 'settings']
        protocol = (entry['npm'] == '@ai-sdk/openai-compatible' if legacy else
                    entry['package'].startswith('@opencode/ai/providers/openai-compatible')
                    and entry['env'] == [variable])
        model = data['model'].removeprefix(provider + '/')
        return (protocol and settings['baseURL'] == base and settings['apiKey'] == '{env:' + variable + '}'
                and _endpoints(entry, base) and all(map(allowed, entry['models']))
                and data['model'] == provider + '/' + model and allowed(model)
                and provider in data.get('enabled_providers', [provider])
                and provider not in data.get('disabled_providers', []))
    if name == 'dsh':
        default, route = _rows(data, 'agent-default-model'), _rows(data, 'llm-pi-ai')
        entry = route['config']['providers'].pop(provider)
        return (not default.get('disabled') and not route.get('disabled')
                and default['config']['provider'] == provider and allowed(default['config']['model'])
                and entry['baseURL'] == base and entry['apiKeyEnv'] == variable
                and entry['api'] == 'openai-completions' and _endpoints(entry, base)
                and all(allowed(row['id']) for row in entry['models']))
    if name == 'gemini':
        return all(same(_get(data, keys)[0], value) for keys, value in GEMINI_MANAGED.items())
    if name == 'claude':
        env = data['env']
        if env.pop('ANTHROPIC_BASE_URL') != base.removesuffix('/v1'):
            return False
        for key, value in env.items():
            if key.endswith('_MODEL'):
                if not allowed(value):
                    return False
            elif key.startswith(('ANTHROPIC_', 'CLAUDE_CODE_USE_', 'CLAUDE_CODE_OAUTH_')):
                return False
        return ('apiKeyHelper' not in data and allowed(data['model']) and bool(data['availableModels'])
                and all(map(allowed, data['availableModels'])))
    if name == 'continue' and variable == 'AURELIS_API_KEY':
        from linux_continue import MODEL, unified_config
        expected = unified_config()
        if not allowed(MODEL) or not same(data, expected) or base != expected['models'][0]['apiBase']:
            return False
        data['models'].clear()
        return True
    entry, = [row for row in data['models'] if CONTINUE_KEY in json.dumps(row)]
    data['models'].remove(entry)
    return (entry['provider'] == 'anthropic' and entry['apiBase'] == base and allowed(entry['model'])
            and entry['apiKey'] == '${{ secrets.' + CONTINUE_KEY + ' }}' and _endpoints(entry, base))


def check(path, raw, provider, base, variable, ids=None, planned=()):
    """Reject a file which can no longer send this credential only to its fixed line.

    Planned files are about to be written together with this one.
    """
    try:
        data = load(path, raw)
        valid = (_check_codex if kind(path) == 'codex' else _check_json)(
            path, data, provider, base, variable, ids, planned)
        # Managed provider entries have been taken out. No other setting may name the credential.
        rest = json.dumps(data, default=str, ensure_ascii=False)
        if not valid or any(name in rest for name in (variable, *ALIASES.get(kind(path), ()))):
            raise ValueError('Managed settings changed')
    except (OSError, AttributeError, TypeError, KeyError, RecursionError):
        raise ValueError('Managed settings changed') from None


# Inherited settings which select another model, effort, endpoint, account or provider.
# Proxy, certificate, shell and editor settings always stay.
GOOGLE = (r'GEMINI_(?:API_KEY\w*|MODEL|DEFAULT_AUTH_TYPE|CLI_(?:HOME|CUSTOM_HEADERS|AUTH_OVERRIDE|SYSTEM_\w+|USE_\w+))'
           r'|GOOGLE_(?:API|APPLICATION_CREDENTIALS|CLOUD|GEMINI|GENAI|VERTEX)\w*|CODE_ASSIST_\w+')
OVERRIDES = {
    'claude-gpt': (r'ANTHROPIC_\w+|CLAUDE_EFFORT|MAX_THINKING_TOKENS|CLAUDE_CONFIG_DIR'
                   r'|CLAUDE_CODE_(?:USE_(?!POWERSHELL)\w+|\w*(?:MODEL|EFFORT|THINKING|OAUTH|AUTH|API_KEY|BASE_URL'
                   r'|GATEWAY|PROVIDER|CREDS|FAST_MODE|TOKEN(?!S))\w*)'),
    'gemini': GOOGLE,
    'agy': GOOGLE + r'|AGY_(?:LLM_GATEWAY|ADC)\w*',
    'opencode': (r'OPENCODE_(?:API_KEY|AUTH_CONTENT|CONFIG\w*|CLI_CONFIG_CONTENT|TUI_CONFIG|MODELS_\w+'
                 r'|CONSOLE_TOKEN|PASSWORD|SERVER_\w+|ROUTE|TEST_\w+)'),
    'opencode-desktop': r'OPENCODE_\w+|NODE_OPTIONS',
    'agy-desktop': GOOGLE + r'|GEMINI_\w+|AGY_(?:LLM_GATEWAY|ADC)\w*|NODE_OPTIONS',
    'continue-gpt': r'VSCODE_\w+|NODE_OPTIONS',
    'codex': 'CODEX_SQLITE_HOME',
    'chatgpt': 'CODEX_SQLITE_HOME',
}


def clean_environment(client, environment):
    """Keep one client's fixed connection independent of settings for other accounts."""
    pattern = re.compile(r'(?i)AURELIS_(?:LINE_\w+_DEVICE_KEY|PERSONAL_API_KEY|API_KEY|CONTINUE_API_KEY)|ELECTRON_RUN_AS_NODE'
                         + ('|' + OVERRIDES[client] if client in OVERRIDES else ''))
    return {name: value for name, value in environment.items() if not pattern.fullmatch(name)}
