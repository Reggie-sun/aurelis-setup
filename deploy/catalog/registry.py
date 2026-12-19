"""Compile public metadata and line bindings. This module never creates model entitlements."""
import argparse
import json
from pathlib import Path
import re

SOURCE = Path(__file__).with_name('model-catalog.json')
BINDING = SOURCE.parents[1] / 'company-egress/personal-unified-models.json'
ID = re.compile(r'[a-zA-Z0-9@][a-zA-Z0-9_@./:-]{0,159}')
FIELDS = {'name', 'id', 'provider', 'reasoning_efforts', 'supported_endpoint_types'}


def validate(doc):
    if (not isinstance(doc, dict) or set(doc) != {'object', 'data'} or doc['object'] != 'list'
            or not isinstance(doc['data'], list) or not 0 < len(doc['data']) <= 512):
        raise ValueError('invalid platform catalog')
    by_id = {}
    for row in doc['data']:
        if (not isinstance(row, dict) or row.keys() - FIELDS or not isinstance(row.get('id'), str)
                or not ID.fullmatch(row['id']) or row['id'] in by_id or '..' in row['id']
                or not isinstance(row.get('name'), str) or not row['name'].strip()
                or not row['name'].isprintable() or len(row['name']) > 120
                or ('provider' in row and row['provider'] not in ('codex', 'claude'))):
            raise ValueError('invalid or duplicate public model')
        for field, allowed in [('reasoning_efforts', ('low', 'medium', 'high', 'xhigh', 'max')),
                               ('supported_endpoint_types', ('openai', 'openai-response', 'anthropic', 'gemini'))]:
            if field in row:
                values = row[field]
                if (not isinstance(values, list) or not values or any(x not in allowed for x in values)
                        or len(set(values)) != len(values)):
                    raise ValueError('invalid model capability')
        by_id[row['id']] = row
    return by_id


def definitions(path=SOURCE):
    return validate(json.loads(path.read_bytes()))


def granted(binding, models):
    # During upgrades accept existing snapshots as ID lists. Never trust their metadata.
    ids = binding.get('model_ids')
    if 'models' in binding:
        if ids is not None or not isinstance(binding['models'], list):
            raise ValueError('ambiguous line binding')
        ids = [item.get('id') if isinstance(item, dict) else None for item in binding['models']]
    if (not isinstance(ids, list) or not ids or any(not isinstance(i, str) or i not in models for i in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError('unknown or duplicate model grant')
    rows = [models[i] for i in ids]
    for row in rows:
        prefix = {'codex': 'gpt-', 'claude': 'claude-'}.get(row.get('provider'))
        if (not prefix or not row['id'].startswith(prefix) or row['id'].startswith('gpt-image-')
                or not re.fullmatch(r'[a-z0-9][a-z0-9.-]{1,127}', row['id']) or len(row['name']) > 100):
            raise ValueError('model cannot be served by the subscription gateway')
    return rows


def projection(binding, models):
    # Only these public fields are part of the existing subscription contract.
    safe = {key: binding[key] for key in ('id', 'name', 'base_url', 'access', 'legacy_base_urls',
                                          'device_base_url', 'setup', 'features') if key in binding}
    route = re.fullmatch(r'https://aurelisapi[.]com/subscription/([a-z][a-z0-9-]{0,27})/v1', str(safe.get('base_url')))
    legacy = safe.get('legacy_base_urls', [])
    setup = safe.get('setup', {})
    features = safe.get('features', {})
    if (not route or type(safe.get('access')) is not bool or not isinstance(safe.get('name'), str)
            or not safe['name'].isprintable() or not 1 <= len(safe['name']) <= 100
            or not isinstance(legacy, list) or not all(re.fullmatch(
                r'https://aurelisapi[.]com/[a-zA-Z0-9/_-]+', str(url)) for url in legacy)
            or ('device_base_url' in safe and safe['device_base_url'] !=
                f'https://aurelisapi.com/connect/{route[1]}/v1')
            or not isinstance(setup, dict) or setup.keys() - {'linux', 'windows'}
            or not all(type(value) is bool for value in setup.values())
            or not isinstance(features, dict)):
        raise ValueError('invalid public line metadata')
    rows = granted(binding, models)
    allowed = {row['id'] for row in rows}
    for key, value in features.items():
        if key in ('opencode-desktop', 'usage-receipt') and type(value) is bool:
            continue
        if key not in ('claude-gpt', 'agy-desktop', 'pi-effort') or (value is not False and (
                not isinstance(value, list) or not value or any(not isinstance(i, str) or i not in allowed for i in value)
                or len(set(value)) != len(value) or (key == 'agy-desktop' and len(value) != 1))):
            raise ValueError('invalid line feature or ungranted model')
    safe['models'] = [{key: row[key] for key in ('id', 'name', 'provider')} for row in rows]
    return safe


def export(output, bindings, source=SOURCE):
    models = definitions(source)
    files = {'model-catalog.json': {'object': 'list', 'data': list(models.values())}}
    for binding in bindings:
        line = binding['id']
        if not re.fullmatch('[a-z][a-z0-9-]{0,27}', line):
            raise ValueError('invalid line id')
        path = f'subscription-catalogs/{line}.json'
        if path in files:
            raise ValueError('duplicate line')
        files[path] = projection(binding, models)
    # Stage in a fresh directory. Never write over a running tenant's setup flags.
    output.mkdir(parents=True, exist_ok=False)
    for name, data in files.items():
        path = output / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf8')


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--out', type=Path, required=True)
    cli.add_argument('bindings', type=Path, nargs='*')
    args = cli.parse_args()
    export(args.out, [json.loads(p.read_bytes()) for p in args.bindings or [BINDING]])
