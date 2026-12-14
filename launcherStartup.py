# SPDX-License-Identifier: MIT
"""Startup-only update and dashboard coordination for RouteYard."""
import subprocess
import sys
import time
import webbrowser
import re
import os
import json
import contextlib
import stat
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, ProxyHandler, build_opener

# The write token must only reach the authenticated loopback dashboard.


ROOT = Path(__file__).resolve().parent
_bootstrap_lock = None
if __name__ == "__main__":
    # Acquire before importing project modules: another launcher may be replacing them.
    try:
        lock_file = ROOT / ".routeyard-update.lock"
        if not lock_file.exists() and (ROOT / ".openclaude-update.lock").exists():
            lock_file = ROOT / ".openclaude-update.lock"
        _bootstrap_lock = open(lock_file, "a+b")
        if os.name == "nt":
            import msvcrt
            _bootstrap_lock.seek(0, os.SEEK_END)
            if not _bootstrap_lock.tell():
                _bootstrap_lock.write(b"\0")
                _bootstrap_lock.flush()
        else:
            import fcntl
        deadline = time.monotonic() + 30
        while True:
            try:
                if os.name == "nt":
                    _bootstrap_lock.seek(0)
                    msvcrt.locking(_bootstrap_lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(_bootstrap_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
    except OSError:
        print("RouteYard: startup lock unavailable.", file=sys.stderr)
        sys.exit(1)

import brandNames
import routeDashboard as dash
import routeVersion

urlopen = build_opener(ProxyHandler({}), dash._NoRedirect()).open


class UnsafeUpdate(Exception):
    pass


def _session_active():
    instances = ROOT / ".usage-stats" / "instances"
    try:
        paths = [entry / "handoff.json" for entry in instances.iterdir() if stat.S_ISDIR(entry.stat().st_mode)]
    except FileNotFoundError:
        paths = []
    paths.append(dash.SESSION_HANDOFF_FILE)
    for path in paths:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        if (not isinstance(record, dict) or type(record.get("port")) is not int
                or not 1 <= record["port"] <= 65535):
            raise ValueError("invalid_handoff")
        if dash._port_open(record["port"]):
            return True
    session, _ = dash._live_session()
    return bool(session or dash.live_sessions())


def update(lock_held=False):
    """Fast-forward the configured origin branch only when the checkout is clean."""
    try:
        lock = contextlib.nullcontext() if lock_held else dash.routeConfig.Store(ROOT / brandNames.lock_stem(ROOT, "routeyard-update"))._cross_process_lock()
        with lock:
            if brandNames.data_path(ROOT, ".routeyard-update-incomplete").exists():
                raise UnsafeUpdate("update_incomplete")
            if not routeVersion._env_flag("ROUTE_UPDATE_CHECK", True):
                return False
            if (os.environ.get("ROUTE_UPDATE_REMOTE") or "origin") != "origin":
                print("RouteYard: automatic update supports origin only; skipped.")
                return False
            if _session_active():
                print("RouteYard: active session; automatic update skipped.")
                return False
            return _update_locked(_session_active)
    except (OSError, ValueError, dash.routeConfig.ConfigError):
        if brandNames.data_path(ROOT, ".routeyard-update-incomplete").exists():
            raise UnsafeUpdate("update_incomplete") from None
        print("RouteYard: session or update state unavailable; automatic update skipped.")
        return False


def _update_locked(session_check=None):
    def git(*args, timeout=None):
        return routeVersion._git(list(args), timeout=timeout)

    marker = brandNames.data_path(ROOT, ".routeyard-update-incomplete")
    if marker.exists():
        raise UnsafeUpdate("update_incomplete")
    code, dirty, _ = git("status", "--porcelain", "--untracked-files=all")
    if code != 0 or dirty:
        print("RouteYard: local changes or unavailable Git; automatic update skipped.")
        return False
    code, branch, _ = git("symbolic-ref", "--quiet", "--short", "HEAD")
    if code != 0 or not branch:
        print("RouteYard: no active branch; automatic update skipped.")
        return False
    code, initial_head, _ = git("rev-parse", "HEAD")
    if code != 0 or not re.fullmatch(r"[0-9a-f]{40,64}", initial_head):
        print("RouteYard: current revision unavailable; automatic update skipped.")
        return False
    if os.environ.get("ROUTE_UPDATE_BRANCH") not in (None, "", branch):
        print("RouteYard: configured update branch differs; automatic update skipped.")
        return False
    for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply"):
        code, path, _ = git("rev-parse", "--git-path", name)
        if code != 0 or not path or (ROOT / path).exists():
            print("RouteYard: repository operation in progress; automatic update skipped.")
            return False
    code, upstream, _ = git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
    if code != 0 or upstream != "origin/" + branch:
        print("RouteYard: origin tracking branch is not configured; automatic update skipped.")
        return False
    code, _, _ = git("fetch", "--no-tags", "origin", branch, timeout=15)
    if code != 0:
        print("RouteYard: update check failed; continuing with the current version.")
        return False
    code, remote, _ = git("rev-parse", "FETCH_HEAD")
    local_code, local, _ = git("rev-parse", "HEAD")
    if code != 0 or local_code != 0 or local != initial_head or not re.fullmatch(r"[0-9a-f]{40,64}", remote) or remote == local:
        return False
    local_version_code, local_version, _ = git("show", f"{local}:VERSION")
    remote_version_code, remote_version, _ = git("show", f"{remote}:VERSION")
    version_pattern = r"v?(\d+)\.(\d+)\.(\d+)"
    current_version = re.fullmatch(version_pattern, local_version.strip())
    next_version = re.fullmatch(version_pattern, remote_version.strip())
    if local_version_code != 0 or remote_version_code != 0 or not current_version or not next_version:
        print("RouteYard: release versions cannot be compared; automatic update skipped.")
        return False
    if tuple(map(int, next_version.groups())) <= tuple(map(int, current_version.groups())):
        return False
    code, _, _ = git("merge-base", "--is-ancestor", local, remote)
    if code != 0:
        print("RouteYard: branches cannot fast-forward; automatic update skipped.")
        return False
    code, dirty, _ = git("status", "--porcelain", "--untracked-files=all")
    if code != 0 or dirty:
        print("RouteYard: local changes detected; automatic update skipped.")
        return False
    if session_check is not None and session_check():
        print("RouteYard: active session; automatic update skipped.")
        return False
    branch_code, current_branch, _ = git("symbolic-ref", "--quiet", "--short", "HEAD")
    head_code, current_head, _ = git("rev-parse", "HEAD")
    if branch_code != 0 or head_code != 0 or current_branch != branch or current_head != initial_head:
        print("RouteYard: checkout changed; automatic update skipped.")
        return False
    with marker.open("x", encoding="ascii") as handle:
        handle.write("Inspect the checkout before removing this update marker.\n")
    code, _, _ = git("merge", "--ff-only", "--no-overwrite-ignore", remote, timeout=15)
    if code != 0:
        status_code, dirty, _ = git("status", "--porcelain", "--untracked-files=all")
        head_code, head, _ = git("rev-parse", "HEAD")
        if status_code != 0 or dirty or head_code != 0 or head != local:
            raise UnsafeUpdate("update_incomplete")
        marker.unlink()
        print("RouteYard: update could not be applied; continuing with the current version.")
        return False
    marker.unlink()
    print("RouteYard: update applied; restarting launcher.")
    return True


def dashboard(setup=False):
    """Reuse a verified dashboard or start one without stopping any existing process."""
    port = dash.DEFAULT_PORT
    record = dash._read_pid_record()
    host = "::1" if record and record.get("port") == port and record.get("host") == "::1" else "127.0.0.1"
    # Open the token-backed write_url so the settings page can save; a plain
    # http://127.0.0.1:<port>/ visit is read-only by design (token_required).
    def open_write_url():
        page = 'settings' if setup else ''
        webbrowser.open(f"http://{dash._display_host(host)}:{port}/{page}#token={quote(getattr(dash, 'TOKEN', ''), safe='')}")
    def browser_present():
        headers = {"x-dashboard-token": dash.TOKEN}
        headers["content-type"] = "application/json"
        def post(payload, timeout=2):
            request = Request(f"http://{dash._display_host(host)}:{port}/api/browser", headers=headers,
                              data=json.dumps(payload).encode())
            with urlopen(request, timeout=timeout) as response:
                data = json.load(response)
                return data if isinstance(data, dict) else {}
        request_id = None
        try:
            deadline = time.monotonic() + dash.BROWSER_COMMAND_TIMEOUT_SECONDS
            result = post({"action": "open", "setup": setup})
            request_id = result.get("request_id")
            if result.get("present") is not True or not isinstance(request_id, str):
                return False
            while time.monotonic() < deadline:
                result = post({"action": "result", "request_id": request_id},
                              timeout=max(.01, min(.5, deadline - time.monotonic())))
                if result.get("acknowledged") is True:
                    return True
                if result.get("pending") is not True:
                    return False
                time.sleep(min(.1, max(0, deadline - time.monotonic())))
        except (OSError, ValueError, TypeError):
            pass
        # Atomically retire the command before opening a replacement tab. A tab
        # that wakes later must not execute it; an acknowledgement racing this
        # cancellation still counts as successful reuse.
        if request_id:
            try:
                return post({"action": "cancel", "request_id": request_id}, timeout=.5).get("acknowledged") is True
            except (OSError, ValueError, TypeError):
                pass
        return False
    if dash._port_open(port, host):
        if record and record.get("port") == port and dash._verify_pid_record(record) == "verified":
            if not browser_present():
                open_write_url()
            return True
        print("RouteYard: dashboard port is occupied by an unverified process.", file=sys.stderr)
        return False
    host = "127.0.0.1"  # A newly launched dashboard uses the default IPv4 listener.
    try:
        process = subprocess.Popen([sys.executable, str(ROOT / "routeDashboard.py"), "--no-takeover"],
                         cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True,
                         env={**os.environ, "DASHBOARD_TOKEN": dash.TOKEN},
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError:
        print("RouteYard: could not start dashboard.", file=sys.stderr)
        return False
    for _ in range(50):
        record = dash._read_pid_record()
        if record and record.get("port") == port and record.get("host", host) == host and dash._port_open(port):
            if record.get("pid") == process.pid or dash._verify_pid_record(record) == "verified":
                if not browser_present():
                    open_write_url()
                return True
        if process.poll() is not None and not dash._port_open(port):
            break
        time.sleep(0.1)
    print("RouteYard: dashboard did not become ready.", file=sys.stderr)
    return False


if __name__ == "__main__":
    if sys.argv[1:] == ["--update"]:
        try:
            sys.exit(10 if update(lock_held=True) else 0)
        except UnsafeUpdate:
            print("RouteYard: update incomplete; inspect the checkout before starting.", file=sys.stderr)
            sys.exit(20)
    if sys.argv[1:] == ["--dashboard"]:
        sys.exit(0 if dashboard() else 1)
    if sys.argv[1:] == ["--setup"]:
        sys.exit(0 if dashboard(setup=True) else 1)
    sys.exit(2)
