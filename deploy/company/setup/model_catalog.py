"""Select model IDs by protocol from a Key-authorized model directory."""

from collections import Counter

import re

from engine import SetupError
from gpt_messages_continue import GPT_MODEL
from linux_profiles import PERSONAL_MODEL as MODEL_ID


# See New API relaykit/types/endpoint_type.go. The compact Responses and
# OpenAI-compatible Gemini endpoints do not imply the standard protocols.
ENDPOINT_BY_PROTOCOL = {
    'chat': 'openai',
    'responses': 'openai-response',
    'messages': 'anthropic',
    'genai': 'gemini',
}


def parse_catalog(rows: object, *, unified: bool = False) -> dict[str, list[str]]:
    """Keep directory order and require explicit endpoint metadata.

    When unified=True, all safe model IDs returned by authenticated /v1/models
    are mapped across all four protocols strictly from supported_endpoint_types
    without hardcoded provider or GPT-prefix blocklists.
    """
    if not isinstance(rows, list) or len(rows) > 512:
        raise SetupError('UNTRUSTED')

    model_counts = Counter(row['id'] for row in rows
                           if isinstance(row, dict) and isinstance(row.get('id'), str))
    models: dict[str, dict[str, None]] = {protocol: {} for protocol in ENDPOINT_BY_PROTOCOL}
    for row in rows:
        if not isinstance(row, dict):
            continue
        model, endpoints = row.get('id'), row.get('supported_endpoint_types')
        if not isinstance(model, str) or not MODEL_ID.fullmatch(model) or not isinstance(endpoints, list):
            continue
        if not unified and (
                row.get('owned_by') == 'anthropic'
                or any(part.startswith('claude') for part in model.lower().split('/'))):
            continue
        if ENDPOINT_BY_PROTOCOL['chat'] in endpoints:
            models['chat'][model] = None
        # Conflicting directory rows still use the historical Chat behavior.
        if model_counts[model] != 1:
            continue
        if not unified and not GPT_MODEL.fullmatch(model):
            continue
        for protocol, endpoint in ENDPOINT_BY_PROTOCOL.items():
            if protocol != 'chat' and endpoint in endpoints:
                models[protocol][model] = None
    return {protocol: list(ids) for protocol, ids in models.items()}


def parse_v1beta_models(reply: object, *, allowed_ids=None) -> list[str]:
    """Validate a complete /v1beta/models listing and return generateContent model IDs."""
    if not isinstance(reply, dict):
        raise SetupError('VERIFY_FAILED')
    rows = reply.get('models')
    if (reply.keys() - {'models', 'nextPageToken', 'has_more', 'total', 'success'}
            or not isinstance(rows, list) or len(rows) > 512
            or reply.get('nextPageToken', '') != '' or reply.get('has_more', False) is not False
            or reply.get('success', True) is not True
            or type(reply.get('total', 0)) is not int or reply.get('total', len(rows)) != len(rows)):
        raise SetupError('VERIFY_FAILED')
    seen, ordered = set(), []
    for row in rows:
        if not isinstance(row, dict):
            raise SetupError('VERIFY_FAILED')
        name, methods = row.get('name'), row.get('supportedGenerationMethods')
        if (not isinstance(name, str) or not re.fullmatch(r'models/\S+', name) or name in seen
                or not isinstance(methods, list) or not all(isinstance(m, str) and m for m in methods)):
            raise SetupError('VERIFY_FAILED')
        seen.add(name)
        model_id = name.removeprefix('models/')
        if 'generateContent' in methods and MODEL_ID.fullmatch(model_id):
            ordered.append(model_id)
    if allowed_ids is None:
        return ordered
    confirmed = set(ordered)
    return [model for model in allowed_ids if model in confirmed]


def bundle_directory(bundle):
    """Ship the same validated, non-authorizing snapshot in both installers."""
    import json
    import runpy
    import zipfile
    from pathlib import Path
    path = Path(__file__).resolve().parents[2] / 'catalog'
    registry = runpy.run_path(str(path / 'registry.py'))
    raw = registry['SOURCE'].read_bytes()
    registry['validate'](json.loads(raw))
    bundle.writestr(zipfile.ZipInfo('model-catalog.json'), raw)
    bundle.writestr(zipfile.ZipInfo('catalog_registry.py'), (path / 'registry.py').read_bytes())


def _lines(rows):
    return [row['id'] if row['id'] == row['name'] else row['id'] + '  ·  ' + row['name']
            for row in rows]


def online_directory():
    # Metadata only. Do not merge this with the authenticated client configuration.
    from engine import get_json
    if getattr(__loader__, 'archive', None):
        from catalog_registry import validate
    else:
        import runpy
        from pathlib import Path
        validate = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'catalog/registry.py'))['validate']
    try:
        return _lines(validate(get_json('/model-catalog.json')).values())
    except (ValueError, TypeError, RecursionError):
        raise SetupError('UNTRUSTED') from None


def directory_lines():
    """Display metadata only. This list is never used to authorize a model."""
    import json
    from pathlib import Path
    import zipfile
    archive = getattr(__loader__, 'archive', None)
    if archive:
        with zipfile.ZipFile(archive) as bundle:
            if 'model-catalog.json' not in bundle.namelist():
                return []
            raw = bundle.read('model-catalog.json')
    else:
        raw = (Path(__file__).resolve().parents[2] / 'catalog/model-catalog.json').read_bytes()
    return _lines(json.loads(raw)['data'])
