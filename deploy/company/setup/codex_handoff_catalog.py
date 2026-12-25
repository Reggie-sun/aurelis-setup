"""Read the current Responses roster for an already-bound Codex App launch."""

import re

import aurelis_image
from aurelis_image_mcp import MODEL
import engine
from model_catalog import parse_catalog


LINE_BASE = re.compile(r'https://aurelisapi[.]com/connect/([a-z][a-z0-9-]{0,27})/v1')
LINE_VARIABLE = re.compile(r'AURELIS_LINE_([A-Z][A-Z0-9_]{0,27})_DEVICE_KEY')
PERSONAL_VARIABLE = 'AURELIS_PERSONAL_API_KEY'


def refresh(base, variable, key, *, platform, fetch=None):
    return refresh_capabilities(base, variable, key, platform=platform, fetch=fetch)[0]


def refresh_capabilities(base, variable, key, *, platform, fetch=None):
    """Fetch a fresh menu without changing authorization or the installed profile.

    Missing or untrustworthy listings leave the official session available with
    no AURELIS models. A prior roster cannot confirm access at a new launch.
    """
    fetch = fetch or engine.get_json
    if not isinstance(base, str) or not isinstance(variable, str) or not engine.is_valid_key(key):
        return [], False
    try:
        if base == engine.UNIFIED_BASE and variable == engine.UNIFIED_KEY_ENV:
            context, _, _ = engine.prepare_unified(key, fetch=fetch, probe_v1beta=False)
            chat = context.models_for('responses')
            # prepare_unified checks the envelope. Match the Images sender's
            # stricter row validation without fetching the catalog a second time.
            valid = engine._complete_catalog({'data': context.rows}, context.rows)
            return chat, bool(chat) and valid and aurelis_image.granted(context.rows, MODEL)

        if base == engine.UNIFIED_BASE and variable == PERSONAL_VARIABLE and platform in ('linux', 'macos'):
            reply = fetch('/v1/models', key)
            rows = _rows(reply)
            return parse_catalog(rows)['responses'], False

        route = LINE_BASE.fullmatch(base)
        binding = LINE_VARIABLE.fullmatch(variable or '')
        if route is None or binding is None:
            return [], False
        line = binding[1].lower().replace('_', '-')
        if not engine.LINE.fullmatch(line) or not engine.is_device_key(key, line):
            return [], False
        info = fetch(f'/subscription-catalogs/{line}.json')
        if not isinstance(info, dict):
            return [], False
        try:
            expected_route = engine.catalog_route(info, line, platform)
        except engine.SetupError:
            if platform != 'macos':
                return [], False
            expected_route = engine.catalog_route(info, line, 'linux')
        if expected_route != route[1]:
            return [], False
        reply = fetch(f'/connect/{route[1]}/v1/models', key)
        declared = info.get('models') if info.get('base_url') == base else None
        rows = _rows(reply)
        chat = engine._device_responses(rows, declared)
        return chat, bool(chat) and aurelis_image.granted(rows, MODEL, declared)
    except (engine.SetupError, OSError, ValueError):
        return [], False


def _rows(reply):
    if not isinstance(reply, dict):
        raise engine.SetupError('VERIFY_FAILED')
    rows = reply.get('data')
    if not isinstance(rows, list) or len(rows) > 512 or not engine._complete_catalog(reply, rows):
        raise engine.SetupError('VERIFY_FAILED')
    return rows
