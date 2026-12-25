"""Build a GPT Messages profile from an authorized AURELIS device catalog."""

import argparse
import json
import re
import sys
from urllib.parse import urlsplit

AURELIS_HOST = "aurelisapi.com"
DEVICE_PATH = re.compile(r"/connect/[a-z0-9][a-z0-9-]{0,62}/v1")
GPT_MODEL = re.compile(r"gpt-[A-Za-z0-9][A-Za-z0-9._-]{0,120}")
UNIFIED_MODEL = re.compile(r"[A-Za-z0-9@][A-Za-z0-9._@/:-]{0,159}")
KEY_PLACEHOLDER = "REPLACE_WITH_YOUR_AURELIS_DEVICE_KEY"


def check_messages_model(catalog, model, base, accepted=(), *, personal=False, unified=False):
    pattern = UNIFIED_MODEL if unified else GPT_MODEL
    if not isinstance(model, str) or not pattern.fullmatch(model):
        raise ValueError("Choose an exact model ID from the authorized catalog" if unified
                         else "Choose an exact GPT model ID from the authorized device catalog")
    target = urlsplit(base)
    if (
        target.netloc != AURELIS_HOST
        or target.scheme != "https"
        or not (target.path == "/v1" if (personal or unified) else DEVICE_PATH.fullmatch(target.path))
        or target.query
        or target.fragment
    ):
        raise ValueError("Use the HTTPS device Base URL ending in /v1")
    rows = catalog.get("data") if isinstance(catalog, dict) else None
    if not isinstance(rows, list):
        raise ValueError("Expected the device model catalog JSON")
    matching = [row for row in rows if isinstance(row, dict) and row.get("id") == model]
    endpoints = matching[0].get("supported_endpoint_types") if len(matching) == 1 else None
    # The deployed subscription catalog predates endpoint metadata. Accept only
    # the models with a live Messages and device-ledger receipt on this line.
    # Never override an explicit list.
    if (
        not personal and not unified and len(matching) == 1
        and "supported_endpoint_types" not in matching[0]
        and model in accepted
        and matching[0].get("owned_by") == "openai"
        and matching[0].get("object") == "model"
    ):
        return
    if not isinstance(endpoints, list) or "anthropic" not in endpoints:
        raise ValueError("This model is absent from the authorized Messages catalog")


def continue_entry(catalog, model, base, *, tools=False, accepted=(), unified=False):
    check_messages_model(catalog, model, base, accepted, unified=unified)
    return {
        "name": "AURELIS" if unified else "AURELIS GPT",
        "model": model,
        "provider": "anthropic",
        "apiBase": base,
        "apiKey": KEY_PLACEHOLDER,
        "roles": ["chat"],
        "capabilities": ["tool_use"] if tools else [],
        "defaultCompletionOptions": {"maxTokens": 4096},
        "requestOptions": {"extraBodyProperties": {"output_config": {"effort": "medium"}}},
    }


_CLAUDE_CODE_GPT_ORDER = (
    "gpt-6.3-astra",
    "gpt-6.2-astra",
    "gpt-6.2-sol",
    "gpt-6.1-sol",
    "gpt-6.1-terra",
    "gpt-5.6-luna",
    "claude-aurelis-astra",
    "claude-aurelis-sonnet-a62",
    "claude-aurelis-sol",
    "claude-aurelis-sonnet-s61",
    "claude-aurelis-sonnet-t61",
    "claude-aurelis-luna",
)
_OPUS_TIER_PREFERENCE = ("gpt-6.3-astra", "claude-aurelis-astra")
_SONNET_TIER_PREFERENCE = (
    "gpt-6.2-astra",
    "gpt-6.2-sol",
    "gpt-6.1-sol",
    "gpt-6.1-terra",
    "claude-aurelis-sonnet-a62",
    "claude-aurelis-sol",
    "claude-aurelis-sonnet-s61",
    "claude-aurelis-sonnet-t61",
)
_HAIKU_TIER_PREFERENCE = (
    "gpt-5.6-luna",
    "claude-aurelis-luna",
    "gpt-6.2-sol",
    "claude-aurelis-sol",
)


def claude_code_order_models(models):
    """Place flagship AURELIS GPT models first so Claude Code defaults cleanly to GPT."""
    items = list(dict.fromkeys(m for m in (models or ()) if isinstance(m, str) and m))
    by_low = {m.lower(): m for m in items}
    preferred = [by_low[c] for c in _CLAUDE_CODE_GPT_ORDER if c in by_low]
    seen = set(preferred)
    return preferred + [m for m in items if m not in seen]


def claude_code_tier_models(models, default_model):
    """Select optimal Opus / Sonnet / Haiku tier defaults from authorized Messages models."""
    by_low = {m.lower(): m for m in (models or ()) if isinstance(m, str) and m}
    opus = next((by_low[c] for c in _OPUS_TIER_PREFERENCE if c in by_low), default_model)
    sonnet = next((by_low[c] for c in _SONNET_TIER_PREFERENCE if c in by_low), default_model)
    haiku = next((by_low[c] for c in _HAIKU_TIER_PREFERENCE if c in by_low), default_model)
    return opus, sonnet, haiku


def claude_code_settings(catalog, model, base, accepted=(), *, unified=False):
    check_messages_model(catalog, model, base, accepted,
                         personal=base == f"https://{AURELIS_HOST}/v1" and not unified,
                         unified=unified)
    return {
        "model": model,
        "effortLevel": "medium",
        "skipWebFetchPreflight": True,
        "availableModels": [model],
        "modelPicker": {"replaceBuiltInOptions": True, "options": [{"model": model, "label": model}]},
        "env": {
            "ANTHROPIC_DEFAULT_MODEL": model,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": model,
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model")
    parser.add_argument("base")
    parser.add_argument("--client", choices=("continue", "claude-code"), default="continue")
    parser.add_argument("--tools", action="store_true", help="Enable tools for a qualified model")
    parser.add_argument("--accepted", action="store_true",
                        help="This model passed Messages acceptance on this line, its catalog has no endpoint metadata")
    args = parser.parse_args()
    accepted = (args.model,) if args.accepted else ()
    try:
        catalog = json.load(sys.stdin)
        result = (claude_code_settings(catalog, args.model, args.base, accepted) if args.client == "claude-code"
                  else continue_entry(catalog, args.model, args.base, tools=args.tools, accepted=accepted))
        print(json.dumps(result, indent=2))
    except ValueError as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
