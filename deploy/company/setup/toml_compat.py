"""TOML parser compatibility shim for Python 3.10 (e.g. Ubuntu 22.04 LTS).

On Python 3.11+, stdlib ``tomllib`` is returned untouched without shadowing.
On Python 3.10, the bundled MIT-licensed pure-Python ``_tomli`` package is
registered as ``sys.modules['tomllib']`` so existing ``import tomllib`` calls
work seamlessly without extra system packages.
"""
import importlib
from pathlib import Path
import sys


def install():
    """Ensure ``import tomllib`` resolves on both Python 3.10 and 3.11+."""
    existing = sys.modules.get('tomllib')
    if existing is not None:
        return existing
    try:
        return importlib.import_module('tomllib')
    except ModuleNotFoundError:
        compat = importlib.import_module('_tomli')
        sys.modules['tomllib'] = compat
        return compat


def compat_path():
    """Return the archive or directory containing ``toml_compat`` and ``_tomli``."""
    loader = globals().get('__loader__')
    archive = getattr(loader, 'archive', None)
    if archive:
        return str(archive)
    return str(Path(__file__).resolve().parent)


def subprocess_prelude():
    """Return Python prelude that enables ``import tomllib`` inside ``python3 -I -`` children."""
    if sys.version_info >= (3, 11):
        return ''
    root = compat_path()
    return f"import sys\nsys.path.insert(0, {root!r})\nimport toml_compat\ntoml_compat.install()\n"
