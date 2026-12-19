"""Read the recognized effort fields from the two default client files."""

import json
import os
import stat
try:
    import tomllib
except ModuleNotFoundError:
    import toml_compat
    tomllib = toml_compat.install()


MAX_SETTINGS_BYTES = 1024 * 1024
CLAUDE_LEVELS = frozenset(('low', 'medium', 'high', 'xhigh', 'max'))
CODEX_LEVELS = frozenset(('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'))


def _settings(directory, filename, parse):
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
    try:
        parent = os.open(directory, flags | os.O_DIRECTORY)
        try:
            fd = os.open(filename, flags | os.O_NONBLOCK, dir_fd=parent)
        finally:
            os.close(parent)
        with os.fdopen(fd, 'rb') as source:
            info = os.fstat(source.fileno())
            if stat.S_ISREG(info.st_mode) and info.st_size <= MAX_SETTINGS_BYTES:
                data = source.read(MAX_SETTINGS_BYTES + 1)
                if len(data) <= MAX_SETTINGS_BYTES:
                    result = parse(data.decode('utf-8'))
                    if isinstance(result, dict):
                        return result
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def _level(settings, name, choices):
    value = settings.get(name)
    return value if isinstance(value, str) and value in choices else '未识别'


def effort_summary(home):
    claude = _settings(home / '.claude', 'settings.json', json.loads)
    env = claude.get('env')
    if not isinstance(env, dict):
        env = {}
    codex = _settings(home / '.codex', 'config.toml', tomllib.loads)
    return (
        f"Claude Code 个人设置 effortLevel · {_level(claude, 'effortLevel', CLAUDE_LEVELS)}\n"
        f"Claude Code 文件中的环境档位 · {_level(env, 'CLAUDE_CODE_EFFORT_LEVEL', CLAUDE_LEVELS)}\n"
        f"Codex 默认设置 model_reasoning_effort · {_level(codex, 'model_reasoning_effort', CODEX_LEVELS)}"
    )
