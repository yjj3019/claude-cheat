# SPDX-License-Identifier: MIT
"""Keep the suite away from the user's settings and state at the repository root.

``start`` is the runner's switch: it names an empty temporary folder in ``MARKER`` and
``redirect`` sends every user-file lookup for the checkout there. Without the variable
nothing changes, so having ``tests`` on PYTHONPATH never moves a real program's files.
``watch`` records any file of that kind that is opened anyway, so the runner can fail.
"""
import atexit
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

import brandNames

ROOT = Path(__file__).resolve().parents[1]
USER_FILE = re.compile(r"^(\.{0,2}(routeyard|openclaude)[.-]|\.env\.(local-llm|openrouter)$)")


MARKER = "ROUTEYARD_TEST_ROOT"


def start():
    """Redirect this process and the programs it starts; the first caller owns the folder."""
    if not os.environ.get(MARKER):
        scratch = tempfile.mkdtemp(prefix="routeyard-test-root-")
        atexit.register(shutil.rmtree, scratch, True)
        os.environ[MARKER] = scratch
    redirect()


def redirect():
    if not os.environ.get(MARKER) or getattr(brandNames, "redirected_root", None):
        return
    scratch = Path(os.environ[MARKER])
    original = brandNames.data_path

    def data_path(root, name):
        return original(scratch if Path(root).resolve() == ROOT else root, name)

    brandNames.data_path = data_path
    brandNames.redirected_root = scratch


def _running_test():
    frame = sys._getframe(2)
    while frame:
        owner = frame.f_locals.get("self")
        if hasattr(owner, "_testMethodName"):
            return owner.id()
        frame = frame.f_back
    return "module import"


def watch(root=ROOT):
    """Return a list that collects ``(file name, test id)`` for opens of user files in ``root``."""
    root, seen = os.path.normcase(os.path.realpath(root)), []

    def hook(event, args):
        if event not in ("open", "sqlite3.connect") or not args or isinstance(args[0], int):
            return
        path = os.fsdecode(args[0])
        name = os.path.basename(path)
        if (not USER_FILE.match(name) or ".example" in name or name.endswith((".ps1", ".cmd"))
                or os.path.normcase(os.path.realpath(os.path.dirname(os.path.abspath(path)))) != root):
            return
        seen.append((name, _running_test()))

    sys.addaudithook(hook)
    return seen
