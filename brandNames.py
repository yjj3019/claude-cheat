# SPDX-License-Identifier: MIT
"""RouteYard was called OpenClaude. Old files and variables keep working in place.

A user's existing file is read and written where it is, never moved: the new name is used
when that file exists or when neither does.
"""
from pathlib import Path

NEW, OLD = "routeyard", "openclaude"
# Variables were also prefixed with the repository's old name, claude-cheat.
OLD_ENV_PREFIXES = (OLD.upper(), "CLAUDE_CHEAT")


def data_path(root, name):
    """``root / name``, or the old-named file when only that one exists."""
    new = Path(root) / name
    old = Path(root) / name.replace(NEW, OLD, 1)
    return old if not new.exists() and old.exists() else new


def lock_stem(root, stem):
    """The ``Store`` name whose ``.<name>.lock`` file an older version would also take."""
    return data_path(root, f".{stem}.lock").name[1:-len(".lock")]


def env(source, name, default=None):
    """``source[name]``, falling back to the variable's old prefixes when it is unset."""
    value = source.get(name)
    for prefix in OLD_ENV_PREFIXES:
        if value is None:
            value = source.get(name.replace(NEW.upper(), prefix, 1))
    return default if value is None else value
