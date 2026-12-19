"""Verify a scoped Pi attempt with its current personal or team receipt."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import pkgutil
import re
import stat
import time
from uuid import UUID

from configure import ConfigError, _info, _read
from engine import SetupError, get_json
from fleet import guard, key_hash

REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")
AGE_SECONDS = 120
VERIFY_SECONDS = 30
CAPTURE_DIR = re.compile(r"proof-[a-z0-9_]{8}")
LEDGER_CLOCK_TOLERANCE_SECONDS = 10


@dataclass(frozen=True, eq=False)
class NativeAttempt:
    """One object per launch, held only inside the trusted observation path."""

    line: str
    client: str
    model: str
    target: str
    key_digest: str
    started: int


@dataclass(frozen=True)
class NativeObservation:
    """Completion observed by the launched CLI's transport, never a pasted ID."""

    attempt: NativeAttempt
    request_id: str
    model: str
    target: str
    finished: int
    terminal_received: bool


def native_target(app, client):
    if client != "pi":
        return None
    if getattr(app, "unified", False):
        try:
            raw = _read(Path(app.root) / "pi/models.json")
            if raw:
                provider = json.loads(raw).get("providers", {}).get(getattr(app, "provider", "aurelis"), {})
                if provider.get("api") == "openai-completions":
                    return app.base + "/chat/completions"
        except (ConfigError, OSError, ValueError, TypeError, AttributeError):
            pass
        return app.base + "/responses"
    if app.personal:
        return app.base + "/chat/completions"
    return app.base + "/responses"


def start_native_attempt(app, client, model, *, now=None):
    """Freeze the actual managed client, model, gateway and Key before launch."""
    target = native_target(app, client)
    if target is None:
        raise SetupError("UNTRUSTED")
    roster = app.clients()
    if model not in roster.get(client, {}).get("ids", ()):
        raise SetupError("UNTRUSTED")
    key = app.read_device(app.name)
    if not key:
        raise SetupError("AUTH_REQUIRED")
    return NativeAttempt(app.line, client, model, target,
                         key_hash(key), int(time.time()) if now is None else now)


def matching_observation(attempt, observation, current_key_digest, now):
    return (
        isinstance(attempt, NativeAttempt)
        and isinstance(observation, NativeObservation)
        and observation.attempt is attempt
        and observation.terminal_received is True
        and attempt.key_digest == current_key_digest
        and observation.model == attempt.model
        and observation.target == attempt.target
        and isinstance(observation.request_id, str)
        and REQUEST_ID.fullmatch(observation.request_id) is not None
        and type(attempt.started) is int
        and type(observation.finished) is int
        and attempt.started <= observation.finished <= min(now, attempt.started + AGE_SECONDS)
        and now <= observation.finished + VERIFY_SECONDS
    )


def receipt_result(rows, attempt, observation, current_key_digest, now):
    if not matching_observation(attempt, observation, current_key_digest, now):
        return "unverified"
    matches = [row for row in rows if isinstance(row, dict)
               and row.get("request_id") == observation.request_id]
    if len(matches) != 1:
        return "unverified"
    receipt = matches[0]
    integer = ("created_at", "type", "token_id", "prompt_tokens", "completion_tokens", "quota")
    if any(type(receipt.get(field)) is not int for field in integer):
        return "unverified"
    if (
        not attempt.started - LEDGER_CLOCK_TOLERANCE_SECONDS
            <= receipt["created_at"] <= observation.finished + LEDGER_CLOCK_TOLERANCE_SECONDS
        or receipt.get("model_name") != attempt.model
        or receipt["type"] != 2
        or receipt["token_id"] <= 0
        or receipt["prompt_tokens"] < 0
        or receipt["completion_tokens"] <= 0
        or receipt["quota"] < 0
    ):
        return "unverified"
    try:
        other = json.loads(receipt.get("other", ""))
        source = other.get("billing_source") if isinstance(other, dict) else None
    except (ValueError, TypeError):
        source = None
    valid_sources = ("wallet", "subscription", "enterprise_line", "personal_wallet", "organization_wallet")
    return "connected" if source in valid_sources else "source_unknown"


def team_receipt_result(response, attempt, observation, current_key_digest, now):
    if not matching_observation(attempt, observation, current_key_digest, now):
        return "unverified"
    if not isinstance(response, dict) or response.get("request_id") != observation.request_id:
        return "unverified"
    if response.get("state") != "confirmed" or response.get("model") != attempt.model:
        return "unverified"
    if any(type(response.get(field)) is not int
           for field in ("created_at", "status", "input_tokens", "output_tokens")):
        return "unverified"
    if (not attempt.started - LEDGER_CLOCK_TOLERANCE_SECONDS
            <= response["created_at"] <= observation.finished + LEDGER_CLOCK_TOLERANCE_SECONDS
            or not 200 <= response["status"] < 300
            or response["input_tokens"] < 0 or response["output_tokens"] <= 0):
        return "unverified"
    return "connected" if response.get("scope") == "enterprise_device" else "source_unknown"


def device_receipt_path(app, request_id):
    if app.personal or "usage-receipt" not in app.features or not isinstance(request_id, str):
        return None
    try:
        if str(UUID(request_id)) == request_id:
            return f"/connect/{app.route}/v1/usage/requests/{request_id}"
    except ValueError:
        pass
    return None


def check_codex_receipt(app, request_id, fetch=get_json):
    """Look up a single device receipt without treating it as client completion."""
    path = device_receipt_path(app, request_id)
    if path is None:
        return "invalid", None
    try:
        if "codex" not in app.clients():
            return "unverified", None
        key = app.read_device(app.name)
        if not key:
            return "authorization_missing", None
        row = fetch(path, key)
    except SetupError as error:
        status = {401: "authorization_denied", 403: "authorization_denied", 404: "invisible",
                  429: "rate_limited"}.get(error.http_status, "unverified")
        return status, None
    except (ConfigError, OSError, ValueError, KeyError, TypeError):
        return "unverified", None
    if (not isinstance(row, dict) or row.get("request_id") != request_id
            or row.get("scope") != "enterprise_device" or row.get("amount_status") != "not_reported"):
        return "unverified", None
    state = row.get("state")
    if state in ("pending", "conflict"):
        return state, None
    model = row.get("model")
    if (state != "confirmed" or not isinstance(model, str)
            or not re.fullmatch(r"[A-Za-z0-9._-]{1,192}", model)
            or any(type(row.get(field)) is not int or row[field] < 0
                   for field in ("input_tokens", "output_tokens", "status", "created_at"))
            or not 200 <= row["status"] < 300
            or row["created_at"] > int(time.time()) + LEDGER_CLOCK_TOLERANCE_SECONDS):
        return "unverified", None
    return "confirmed", (model, row["input_tokens"], row["output_tokens"], row["created_at"])


def read_team_receipt(app, observation, key, fetch, pause):
    # Only canonical UUIDs enter the approved team route; never put Key in URL.
    request_id = str(UUID(observation.request_id))
    if request_id != observation.request_id:
        return None
    path = f"/connect/{app.route}/v1/usage/requests/{request_id}"
    for delay in (0.25, 0.5, 1):
        try:
            return fetch(path, key)
        except SetupError as error:
            if error.http_status != 404:
                raise
        pause(delay)
    return fetch(path, key)


def check_connection(app, observation=None, *, attempt=None, fetch=get_json, now=None, pause=time.sleep):
    """Revalidate current authorization before interpreting any historical log."""
    is_unified = getattr(app, "unified", False)
    try:
        roster = app.clients()
        if not roster:
            return "unverified"
        key = app.read_device(app.name)
        if not key:
            return "authorization_missing"
        model_path = "/v1/models" if (app.personal or is_unified) else f"/connect/{app.route}/v1/models"
        catalog = fetch(model_path, key)
        models = catalog.get("data") if isinstance(catalog, dict) else None
        if not isinstance(models, list) or not models:
            return "unverified"
    except SetupError as error:
        return "authorization_denied" if error.code == "AUTH_DENIED" else "unverified"
    except (ConfigError, OSError, KeyError, ValueError, TypeError):
        return "unverified"
    if observation is None:
        return "authorized"
    timestamp = int(time.time()) if now is None else now
    digest = key_hash(key)
    if not matching_observation(attempt, observation, digest, timestamp):
        return "authorized"
    if (attempt.line != app.line
            or attempt.target != native_target(app, attempt.client)
            or attempt.model not in roster.get(attempt.client, {}).get("ids", ())
            or not any(isinstance(model, dict) and model.get("id") == attempt.model for model in models)):
        return "authorized"
    try:
        if not app.personal and not is_unified:
            response = read_team_receipt(app, observation, key, fetch, pause)
            timestamp = int(time.time()) if now is None else now
            result = team_receipt_result(response, attempt, observation, digest, timestamp)
        else:
            response = fetch("/api/log/token", key)
            rows = response.get("data") if isinstance(response, dict) else None
            if not isinstance(rows, list) or response.get("success") is not True:
                return "authorized"
            timestamp = int(time.time()) if now is None else now
            result = receipt_result(rows, attempt, observation, digest, timestamp)
        return "authorized" if result == "unverified" else result
    except (SetupError, OSError, KeyError, ValueError, TypeError):
        # A log-read failure doesn't prove that inference authorization was withdrawn.
        return "authorized"


def default_pi_attempt(app):
    # start_native_attempt revalidates the full managed profile and roster.
    if "pi" not in app.clients():
        raise SetupError("CLIENT_MISSING")
    settings = json.loads(_read(Path(app.root) / "pi/settings.json"))
    model = settings.get("defaultModel") if isinstance(settings, dict) else None
    if not isinstance(model, str):
        raise SetupError("UNTRUSTED")
    return start_native_attempt(app, "pi", model)


def expire_pi_captures(root):
    if not private_capture_dir(root):
        return
    cutoff = time.time() - 2 * (AGE_SECONDS + VERIFY_SECONDS)
    for directory in root.iterdir():
        if not CAPTURE_DIR.fullmatch(directory.name):
            continue
        try:
            info = private_capture_dir(directory)
            if not info or info.st_mtime > cutoff:
                continue
            for file in ("verify.desktop", "observer.mjs", "receipt.json", "receipt.json.pending"):
                (directory / file).unlink(missing_ok=True)
            directory.rmdir()
        except (OSError, ConfigError):
            continue


def private_capture_dir(directory):
    info = _info(directory, stat.S_ISDIR)
    return info if info and info.st_uid == os.getuid() and not info.st_mode & 0o077 else None


def pi_observer_process(app, folder):
    if not CAPTURE_DIR.fullmatch(folder):
        raise SetupError("UNTRUSTED")
    directory = app.state / "connection" / folder
    guard(directory / "observer.mjs")
    if not private_capture_dir(directory.parent) or not private_capture_dir(directory):
        raise SetupError("UNTRUSTED")
    attempt = default_pi_attempt(app)
    exe, args, env = app.client_process("pi")
    extension = pkgutil.get_data(__name__, "linux_pi_observation.mjs")
    if extension is None:
        raise SetupError("UNTRUSTED")
    observer = directory / "observer.mjs"
    with observer.open("xb") as out:
        out.write(extension)
    is_unified = getattr(app, "unified", False)
    provider = "aurelis" if is_unified else "aurelis-personal" if app.personal else f"aurelis-{app.line}-device"
    env.update(
        AURELIS_OBS_RESULT=str(directory / "receipt.json"),
        AURELIS_OBS_MODEL=attempt.model,
        AURELIS_OBS_PROVIDER=provider,
        AURELIS_OBS_TARGET=attempt.target,
        AURELIS_OBS_HEADER="x-oneapi-request-id" if (app.personal or is_unified) else "x-aurelis-usage-event-id",
        AURELIS_OBS_DEADLINE=str(int(directory.stat().st_ctime) + AGE_SECONDS),
    )
    return exe, [*args, "--no-session", "--no-tools", "--no-extensions",
                 "--extension", str(observer), "--provider", provider, "--model", attempt.model], env


def read_pi_observation(directory, attempt):
    path = directory / "receipt.json"
    info = _info(path, stat.S_ISREG)
    if info is None:
        return None
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise SetupError("UNTRUSTED")
    with path.open("rb") as data:
        raw = data.read(1025)
    if len(raw) > 1024:
        raise SetupError("UNTRUSTED")
    data = json.loads(raw)
    if not isinstance(data, dict) or set(data) != {"request_id", "model", "target", "finished"}:
        raise SetupError("UNTRUSTED")
    return NativeObservation(attempt, terminal_received=True, **data)
