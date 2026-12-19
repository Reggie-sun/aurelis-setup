"""Apply the existing Codex merge rules as one recoverable local operation."""

import base64
import hashlib
import json
import os
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
try:
    import tomllib
except ModuleNotFoundError:
    import toml_compat
    tomllib = toml_compat.install()
import uuid


class ConfigError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


LINE = re.compile(r"[a-z][a-z0-9-]{0,27}")
CATALOG_PATH = re.compile(rb"(?m)^[ \t]*model_catalog_json[ \t]*=[^\r\n]*")
CONFIG = "config.toml"


def _redirected(info: os.stat_result) -> bool:
    """Whether this is a link or junction. OneDrive marks its own files with a cloud tag and redirects nothing."""
    return bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        and getattr(info, "st_reparse_tag", 0) & 0xFFFF0FFF != 0x9000001A
    )


def _info(path: Path, valid: Callable[[int], bool]) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not valid(info.st_mode) or _redirected(info):
        raise ConfigError("CONFIG_CONFLICT")
    return info


def _read(path: Path) -> bytes | None:
    return path.read_bytes() if _info(path, stat.S_ISREG) else None


def _directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    _info(path, stat.S_ISDIR)


@contextmanager
def _lock(state: Path):
    path = state / "setup.lock"
    _info(path, stat.S_ISREG)
    with path.open("a+b") as file:
        file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ConfigError("CONFIG_BUSY") from None
        # The OS releases the lock when the handle closes, including process exit.
        yield


def _digest(data: bytes | None) -> str | None:
    return hashlib.sha256(data).hexdigest() if data is not None else None


def _replace(
    path: Path, data: bytes, expected_hash: str | None, mode: int = 0o600
) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        stage = Path(file.name)
        try:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            if os.name != "nt":
                stage.chmod(mode)
            if _digest(_read(path)) != expected_hash:
                raise ConfigError("CONFIG_CONFLICT")
            os.replace(stage, path)
        finally:
            stage.unlink(missing_ok=True)


def _encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _provider_name(line: str) -> str:
    if line == "unified":
        return "aurelis"
    if line == "personal":
        return "aurelis-personal"
    return f"aurelis-{line}-device"


def _provider(spec: str, line: str) -> str:
    try:
        settings = tomllib.loads(spec)
        provider = settings["model_provider"]
        if provider != _provider_name(line) or set(settings["model_providers"]) != {provider}:
            raise ValueError
        if set(settings) - {"model_provider", "model", "model_providers"}:
            raise ValueError
        if set(settings["model_providers"][provider]) - {
            "name", "base_url", "wire_api", "env_key", "requires_openai_auth",
            "env_http_headers",
        }:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ConfigError("CONFIG_CONFLICT") from None
    return provider


def _stage(home, state, before, provider, spec, models, merge_source, allow_switch):
    if not allow_switch and before is not None:
        try:
            current = tomllib.loads(before.decode("utf-8-sig")).get("model_provider")
        except (ValueError, UnicodeError):
            # Malformed configurations require review before taking ownership.
            raise ConfigError("CONFIG_CONFLICT") from None
        if current is not None and current != provider:
            raise ConfigError("SWITCH_REQUIRED")

    with tempfile.TemporaryDirectory(dir=state) as temp:
        stage = Path(temp)
        if before is not None:
            (stage / CONFIG).write_bytes(before)
        cache = _read(home / "models_cache.json")
        if cache is not None:
            (stage / "models_cache.json").write_bytes(cache)
        try:
            # Feed the bounded model list over stdin rather than the Windows command line.
            encoded = _encode(",".join(models).encode())
            prelude = ""
            if sys.version_info < (3, 11):
                import toml_compat
                prelude = toml_compat.subprocess_prelude()
            source = prelude + f"import sys\nsys.argv.append({encoded!r})\n" + merge_source
            result = subprocess.run(
                [sys.executable, "-I", "-", str(stage / CONFIG), _encode(spec.encode())],
                input=source.encode("utf-8"),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=20,
            )
        except subprocess.TimeoutExpired:
            raise ConfigError("CONFIG_CONFLICT") from None
        if result.returncode != 0:
            raise ConfigError("CONFIG_CONFLICT")
        content = (stage / CONFIG).read_bytes()
        desired = tomllib.loads(content.decode("utf-8-sig"))
        catalog = Path(desired["model_catalog_json"])
        expected_name = re.escape(provider) + r"-[0-9a-f]{16}\.json"
        if catalog.parent != stage or not re.fullmatch(expected_name, catalog.name):
            raise ConfigError("CONFIG_CONFLICT")
        catalog_bytes = _read(catalog)
        if catalog_bytes is None or catalog.name != f"{provider}-{_digest(catalog_bytes)[:16]}.json":
            raise ConfigError("CONFIG_CONFLICT")
        desired["model_catalog_json"] = str(home / catalog.name)
        updated, _ = CATALOG_PATH.subn(
            lambda _: ("model_catalog_json = " + json.dumps(desired["model_catalog_json"])).encode(),
            content, count=1,
        )
        if tomllib.loads(updated.decode("utf-8-sig")) != desired:
            raise ConfigError("CONFIG_CONFLICT")
        return {catalog.name: catalog_bytes, CONFIG: updated}


def _record(path: Path, before: bytes | None, after: bytes) -> dict:
    info = _info(path, stat.S_ISREG)
    return {
        "before": _encode(before) if before is not None else None,
        "before_hash": _digest(before),
        "after_hash": _digest(after),
        "mode": stat.S_IMODE(info.st_mode) & 0o777 if info else 0o600,
    }


def _restore_plan(home: Path, files: dict) -> list:
    restore = []
    # Validate all inputs and live state before touching either file.
    for name, entry in files.items():
        path = home / name
        before = None if entry["before"] is None else base64.b64decode(entry["before"], validate=True)
        current_hash = _digest(_read(path))
        before_hash = entry["before_hash"]
        mode = entry["mode"]
        if (
            type(mode) is not int
            or not 0 <= mode <= 0o777
            or _digest(before) != before_hash
            or current_hash not in {before_hash, entry["after_hash"]}
        ):
            raise ConfigError("ROLLBACK_FAILED")
        if current_hash != before_hash:
            restore.append((path, before, current_hash, mode))
    # Restore config first, so it cannot refer to a newly created catalog after deletion.
    return list(reversed(restore))


def _apply_restore(restore):
    for path, before, current_hash, mode in restore:
        if _digest(_read(path)) != current_hash:
            raise ConfigError("ROLLBACK_FAILED")
        if before is None:
            path.unlink()
        else:
            _replace(path, before, current_hash, mode)


def _restore(home: Path, files: dict) -> None:
    _apply_restore(_restore_plan(home, files))


def _recover(home: Path, journal: Path, line: str, provider: str) -> None:
    try:
        raw = _read(journal)
        if raw is None:
            return
        transaction = json.loads(raw)
        if transaction["line"] != line:
            raise ConfigError("ROLLBACK_FAILED")
        files = transaction["files"]
        valid_catalog = re.escape(provider) + r"-[0-9a-f]{16}\.json"
        if not files or len(files) > 2 or not all(
            name == CONFIG or re.fullmatch(valid_catalog, name) for name in files
        ):
            raise ConfigError("ROLLBACK_FAILED")
        # Read in publication order regardless of JSON member order.
        _restore(home, dict(sorted(files.items(), key=lambda pair: pair[0] == CONFIG)))
        journal.unlink()
    except (AttributeError, ConfigError, KeyError, OSError, TypeError, ValueError):
        raise ConfigError("ROLLBACK_FAILED") from None


def recover_pending(home: Path, line: str) -> None:
    """An interrupted local write must be recoverable even after credentials expire."""
    if not LINE.fullmatch(line):
        raise ConfigError("CONFIG_CONFLICT")
    home = home.absolute()
    state = home / ".aurelis-setup"
    try:
        if not _info(home, stat.S_ISDIR) or not _info(state, stat.S_ISDIR):
            return
        with _lock(state):
            _recover(home, state / "pending.json", line, _provider_name(line))
    except OSError:
        raise ConfigError("CONFIG_BUSY") from None


def _validate_connection(
    verify: Callable[[], bool], home: Path, desired: dict[str, bytes]
) -> None:
    if not verify():
        raise ConfigError("VERIFY_FAILED")
    if any(_read(home / name) != data for name, data in desired.items()):
        raise ConfigError("CONFIG_CONFLICT")


def configure(
    home: Path,
    line: str,
    spec: str,
    models: list[str],
    merge_source: str,
    verify: Callable[[], bool],
    allow_switch: bool = False,
) -> bool:
    """Return True if committed. An interrupted transaction is recovered on retry."""
    if not LINE.fullmatch(line):
        raise ConfigError("CONFIG_CONFLICT")
    provider = _provider(spec, line)
    home = home.absolute()
    state = home / ".aurelis-setup"
    journal = state / "pending.json"
    try:
        _directory(home)
        _directory(state)
        with _lock(state):
            _recover(home, journal, line, provider)
            before = _read(home / CONFIG)
            desired = _stage(home, state, before, provider, spec, models, merge_source, allow_switch)
            files = {}
            for name, data in desired.items():
                path = home / name
                previous = before if name == CONFIG else _read(path)
                if previous != data:
                    files[name] = _record(path, previous, data)
            if not files:
                _validate_connection(verify, home, desired)
                return False

            backups = state / "backups"
            _directory(backups)
            document = json.dumps({"line": line, "files": files}).encode()
            _replace(journal, document, None)
            try:
                for name, entry in files.items():
                    _replace(home / name, desired[name], entry["before_hash"], entry["mode"])
                _validate_connection(verify, home, desired)
                os.replace(journal, backups / f"backup-{uuid.uuid4().hex}.json")
            except (Exception, KeyboardInterrupt):
                _recover(home, journal, line, provider)
                raise
            return True
    except (PermissionError, BlockingIOError):
        raise ConfigError("CONFIG_BUSY") from None
    except (OSError, UnicodeError, ValueError):
        raise ConfigError("CONFIG_CONFLICT") from None
