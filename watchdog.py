# SPDX-License-Identifier: MIT
"""The missing clock: call ``scheduler.tick`` on an interval and let the autopilot decide.

The proactive chain had every part except a heartbeat: ``triggerRegistry`` computes slots,
``runLedger`` claims them, ``scheduler.tick`` turns a due slot into a queued task, and
``autopilot`` decides whether a queued task may run unattended - but a person had to press
the tick button first. This module is the daemon thread that presses it.

One iteration, always in this order, because the later steps read what the earlier ones
wrote:

1. ``scheduler.tick`` claims due slots and appends one task per slot to the inbox. The
   ledger's single claim is what makes two ticks at the same instant queue one task.
2. ``scheduler.pending`` reads that queue and ``autopilot.plan`` reports which tasks the
   policy, the daily budget, the interval and the approvals would allow.
3. At most ``plan["allowed"]`` of those tasks go through ``autopilot.run_task``. The
   watchdog never overrides a refusal and never retries an ``UNKNOWN``: the autopilot's two
   gates are the authority, so an unattended run stays off unless the policy file and
   ``ROUTEYARD_AUTOPILOT`` both say so.

The policy file is the autopilot's own manifest beside the trigger manifest, i.e.
``Path(path).parent / autopilot.POLICY_NAME`` when a manifest path is injected, and the
default ``autopilot.load_policy()`` location otherwise. That keeps one feature folder
self-contained for tests without adding a policy argument to the public surface.

Failure is normal for a clock: an exception is caught, counted, kept as one stable code
plus the exception class name (never a message that could carry a prompt or an output),
and the next interval still runs. ``stop`` sets a ``threading.Event`` the loop is waiting
on, so shutdown is immediate even with a one-hour interval. Starting the thread has no
``atexit`` hook and no signal handler, and the thread is a daemon, so a web server that
starts it can still exit normally.

``python watchdog.py`` runs the same loop in the foreground for a machine that keeps the
dashboard closed, and ``--once`` runs a single iteration for a supervisor or a cron entry.
Both print one JSON object per line and exit non-zero on a start fault or a dead loop.
"""
import argparse
import datetime as dt
import functools
import json
import math
import re
import threading
import time
from pathlib import Path

import brandNames
import autopilot
import runLedger
import scheduler

MIN_INTERVAL_SECONDS = 15
MAX_INTERVAL_SECONDS = 3600
DEFAULT_INTERVAL_SECONDS = 60
DEFAULT_STOP_TIMEOUT = 5.0
MAX_LAST_CODES = 16
# Task ids whose outcome was UNKNOWN and whose inbox entry could not be consumed. The
# autopilot consumes a task when it can; this bounded memory is the second line of defence
# for the one failure mode that would otherwise replay a run that may already have happened.
MAX_UNKNOWN_TASKS = 200
THREAD_NAME = "routeyard-watchdog"

# Stable error codes. Everything else lives in ``last_error``/``last_codes`` as a value.
INTERVAL_INVALID = "interval_invalid"
ALREADY_FAILED = "already_failed"
START_FAILED = "start_failed"
STOP_TIMEOUT = "stop_timeout"

# A code that passes this pattern cannot contain a prompt, an output body or a secret: it is
# lower-case ASCII, has no whitespace, and is short. Anything else is replaced by a fixed
# step name before it reaches the status payload.
_CODE_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class WatchdogError(Exception):
    """A watchdog that cannot start or stop, with a stable code the dashboard can show."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


# ---------------------------------------------------------------------------
# Validation and clock helpers


def _interval(value):
    """One bounded interval in seconds; booleans, strings and NaN are refused."""
    if value is None:
        return DEFAULT_INTERVAL_SECONDS
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise WatchdogError(INTERVAL_INVALID)
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        raise WatchdogError(INTERVAL_INVALID) from None
    if not math.isfinite(seconds) or not MIN_INTERVAL_SECONDS <= seconds <= MAX_INTERVAL_SECONDS:
        raise WatchdogError(INTERVAL_INVALID)
    return int(seconds) if seconds.is_integer() else seconds


def _moment(value):
    """A timezone-aware local datetime; a callable is read for every iteration."""
    if value is None:
        return dt.datetime.now().astimezone()
    if callable(value):
        return _moment(value())
    if isinstance(value, dt.datetime):
        return value.astimezone()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = float(value)
        if not math.isfinite(seconds):
            raise WatchdogError("clock_invalid")
        try:
            return dt.datetime.fromtimestamp(seconds).astimezone()
        except (OverflowError, OSError, ValueError):
            raise WatchdogError("clock_invalid") from None
    raise WatchdogError("clock_invalid")


def _inbox_target(manifest, inbox):
    """The queue ``tick`` writes and ``pending`` reads: always the same path."""
    return Path(inbox) if inbox is not None else scheduler.inbox_path(manifest)


def _policy_target(manifest):
    """The autopilot policy beside the trigger manifest; ``None`` means its default file."""
    if manifest is None:
        return None
    return brandNames.data_path(Path(manifest).parent, autopilot.POLICY_NAME)


def _fault(step, error):
    """A stable step code plus the exception class name, never the exception message."""
    code = getattr(error, "code", None)
    if not isinstance(code, str) or not _CODE_PATTERN.match(code):
        code = f"{step}_failed"
    return f"{code}:{type(error).__name__}"


def _codes(values):
    """Deduplicated, bounded, payload-free codes in the order they were observed."""
    kept = []
    for value in values:
        if isinstance(value, str) and _CODE_PATTERN.match(value) and value not in kept:
            kept.append(value)
        if len(kept) >= MAX_LAST_CODES:
            break
    return kept


# ---------------------------------------------------------------------------
# State: one watchdog per module, guarded by one lock


class _Config:
    """Everything one iteration needs, captured at start time."""

    __slots__ = ("interval_seconds", "path", "ledger_path", "inbox", "approval_path",
                 "runner", "now", "stop_event")

    def __init__(self, *, interval_seconds, path, ledger_path, inbox, approval_path, runner,
                 now, stop_event):
        self.interval_seconds = interval_seconds
        self.path = path
        self.ledger_path = ledger_path
        self.inbox = inbox
        self.approval_path = approval_path
        self.runner = runner
        self.now = now
        self.stop_event = stop_event


class _State:
    def __init__(self):
        self.lock = threading.Lock()
        self.thread = None
        self.stop_event = None
        self.interval_seconds = None
        self.started_at = None
        self.last_tick_at = None
        self.next_tick_at = None
        self.ticks = 0
        self.fired = 0
        self.queued = 0
        self.executed = 0
        self.refused = 0
        self.last_error = None
        self.last_codes = []
        self.unknown_tasks = []


_STATE = _State()


def _alive(thread):
    if thread is None:
        return False
    try:
        return bool(thread.is_alive())
    except Exception:  # pragma: no cover - a broken thread object is a dead one
        return False


def _snapshot_locked():
    """The public status document; the caller already holds ``_STATE.lock``."""
    running = _alive(_STATE.thread)
    return {
        "running": running,
        "interval_seconds": _STATE.interval_seconds,
        "started_at": _STATE.started_at,
        "last_tick_at": _STATE.last_tick_at,
        "next_tick_at": _STATE.next_tick_at if running else None,
        "ticks": int(_STATE.ticks),
        "fired": int(_STATE.fired),
        "queued": int(_STATE.queued),
        "executed": int(_STATE.executed),
        "refused": int(_STATE.refused),
        "last_error": _STATE.last_error,
        "last_codes": list(_STATE.last_codes),
    }


def _record(*, moment, fired, queued, executed, refused, codes, error):
    """Fold one finished iteration into the counters; called exactly once per tick."""
    with _STATE.lock:
        _STATE.ticks += 1
        if moment is not None:
            _STATE.last_tick_at = moment.isoformat()
        _STATE.fired += int(fired)
        _STATE.queued += int(queued)
        _STATE.executed += int(executed)
        _STATE.refused += int(refused)
        _STATE.last_error = error
        _STATE.last_codes = _codes(codes)


def _unknown_ids():
    with _STATE.lock:
        return set(_STATE.unknown_tasks)


def _remember_unknown(task_id):
    """Never replay a task whose run may already have happened, even if it stays queued."""
    if not isinstance(task_id, str) or not task_id:
        return
    with _STATE.lock:
        if task_id not in _STATE.unknown_tasks:
            _STATE.unknown_tasks.append(task_id)
            del _STATE.unknown_tasks[:-MAX_UNKNOWN_TASKS]


# ---------------------------------------------------------------------------
# One iteration: the whole loop body, synchronous and directly testable


def _perform(config):
    """Run steps 1-3 once; never raises. Returns this iteration's numbers and codes."""
    moment = None
    fired = queued = executed = refused = 0
    codes = []
    error = None
    step = "clock"
    try:
        moment = _moment(config.now)
        target_inbox = _inbox_target(config.path, config.inbox)

        step = "scheduler_tick"
        fired_document = scheduler.tick(moment, path=config.path,
                                        ledger_path=config.ledger_path, inbox=target_inbox)
        rows = fired_document.get("fired") or []
        fired = len(rows)
        # A slot whose inbox append failed was claimed but never queued; the task id is the
        # thing that says a queue entry exists.
        queued = sum(1 for row in rows if row.get("task_id"))
        codes.extend(row.get("reason") for row in rows if row.get("reason"))
        # A trigger that could not be read is reported, and the others still fired.
        codes.extend(row.get("reason") for row in fired_document.get("errors") or []
                     if row.get("reason"))

        step = "queue_read"
        tasks = scheduler.pending(path=target_inbox)
        blocked = _unknown_ids()
        if blocked:
            tasks = [task for task in tasks if task.get("id") not in blocked]

        step = "policy_load"
        policy = autopilot.load_policy(_policy_target(config.path))

        step = "plan"
        planned = autopilot.plan(tasks, policy=policy, ledger_path=config.ledger_path,
                                 approval_path=config.approval_path, now=moment)
        rows = planned.get("tasks") or []
        codes.extend(row.get("code") for row in rows if row.get("code"))
        refused = sum(1 for row in rows if not row.get("allowed"))

        step = "run"
        by_id = {}
        for task in tasks:
            if isinstance(task, dict) and isinstance(task.get("id"), str):
                by_id.setdefault(task["id"], task)
        for row in rows:
            # The plan's own cap is authoritative; this guard only enforces it literally.
            if executed >= planned["allowed"]:
                break
            if config.stop_event is not None and config.stop_event.is_set():
                # stop() was called while an earlier task ran: finish no further paid work.
                codes.append("stopping")
                break
            if not row.get("allowed"):
                continue
            task = by_id.get(row.get("task_id"))
            if task is None:  # pragma: no cover - plan echoes the ids it was given
                refused += 1
                codes.append("task_missing")
                continue
            result = autopilot.run_task(task, policy=policy, ledger_path=config.ledger_path,
                                        inbox=target_inbox,
                                        approval_path=config.approval_path,
                                        runner=config.runner, now=moment)
            if result.get("allowed"):
                executed += 1
                if result.get("state") == "UNKNOWN":
                    _remember_unknown(task.get("id"))
                if result.get("code"):
                    codes.append(result["code"])
            else:
                # The plan said yes but the reservation said no: keep the refusal visible.
                refused += 1
                if result.get("code"):
                    codes.append(result["code"])
    except Exception as caught:
        error = _fault(step, caught)
    _record(moment=moment, fired=fired, queued=queued, executed=executed, refused=refused,
            codes=codes, error=error)
    return {"ok": error is None, "at": None if moment is None else moment.isoformat(),
            "fired": fired, "queued": queued, "executed": executed, "refused": refused,
            "codes": _codes(codes), "error": error}


def tick_once(*, path=None, ledger_path=None, inbox=None, approval_path=None, runner=None,
              now=None):
    """One synchronous iteration: exactly what the thread runs, without a thread.

    Returns ``{"ok", "at", "fired", "queued", "executed", "refused", "codes", "error"}``.
    The counters are for this iteration only; ``status`` holds the cumulative ones.
    """
    config = _Config(interval_seconds=None, path=path, ledger_path=ledger_path, inbox=inbox,
                     approval_path=approval_path, runner=runner, now=now, stop_event=None)
    return _perform(config)


# ---------------------------------------------------------------------------
# The thread


def _set_next_tick(config):
    """Advertise when the loop intends to wake next; kept out of the tick's own clock."""
    try:
        deadline = _moment(config.now) + dt.timedelta(seconds=config.interval_seconds)
        text = deadline.isoformat()
    except Exception:  # pragma: no cover - a bad injected clock was already recorded
        text = None
    with _STATE.lock:
        if _STATE.thread is threading.current_thread():
            _STATE.next_tick_at = text


def _loop(config):
    """The daemon body: tick, wait on the interruptible event, repeat; never die of a tick."""
    while not config.stop_event.is_set():
        try:
            _perform(config)
        except BaseException as error:  # pragma: no cover - the last net around a tick
            _record(moment=None, fired=0, queued=0, executed=0, refused=0, codes=[],
                    error=_fault("tick", error))
        _set_next_tick(config)
        # Event.wait is the interruptible sleep: stop() sets the event and returns at once.
        if config.stop_event.wait(config.interval_seconds):
            break
    with _STATE.lock:
        if _STATE.thread is threading.current_thread():
            _STATE.next_tick_at = None


def start(*, interval_seconds=None, path=None, ledger_path=None, inbox=None,
          approval_path=None, runner=None, now=None, spawn=None):
    """Start the tick thread once and return its status; a second call returns that status."""
    interval = _interval(interval_seconds)
    try:
        started = _moment(now)
    except Exception:
        raise WatchdogError(START_FAILED) from None
    config = _Config(interval_seconds=interval, path=path, ledger_path=ledger_path,
                     inbox=inbox, approval_path=approval_path, runner=runner, now=now,
                     stop_event=threading.Event())
    with _STATE.lock:
        worker = _STATE.thread
        if worker is not None:
            if _alive(worker):
                return _snapshot_locked()
            # A thread that died without stop() is a fault the caller must see and clear.
            raise WatchdogError(ALREADY_FAILED)
        factory = threading.Thread if spawn is None else spawn
        target = functools.partial(_loop, config)
        try:
            try:
                worker = factory(target=target, name=THREAD_NAME, daemon=True)
            except TypeError:
                # A minimal injected factory may only accept the target.
                worker = factory(target)
        except Exception:
            raise WatchdogError(START_FAILED) from None
        try:
            worker.daemon = True
        except (AttributeError, RuntimeError):  # pragma: no cover - an already-started fake
            pass
        _STATE.thread = worker
        _STATE.stop_event = config.stop_event
        _STATE.interval_seconds = interval
        _STATE.started_at = started.isoformat()
        _STATE.next_tick_at = (started + dt.timedelta(seconds=interval)).isoformat()
        try:
            worker.start()
        except Exception:
            _STATE.thread = None
            _STATE.stop_event = None
            _STATE.interval_seconds = None
            _STATE.started_at = None
            _STATE.next_tick_at = None
            raise WatchdogError(START_FAILED) from None
        return _snapshot_locked()


def stop(*, timeout=DEFAULT_STOP_TIMEOUT):
    """Wake the thread, join it and retire the registration; not running is not an error."""
    try:
        wait_for = float(timeout)
    except (TypeError, ValueError, OverflowError):
        raise WatchdogError(STOP_TIMEOUT) from None
    if isinstance(timeout, bool) or not math.isfinite(wait_for) or wait_for < 0:
        raise WatchdogError(STOP_TIMEOUT)
    with _STATE.lock:
        worker, event = _STATE.thread, _STATE.stop_event
        if worker is None:
            return _snapshot_locked()
        if event is not None:
            event.set()
    if worker is threading.current_thread():
        # Called from the runner inside the loop: the loop exits after this iteration and a
        # later call from another thread can join it.
        return status()
    try:
        worker.join(wait_for)
    except Exception:
        raise WatchdogError(STOP_TIMEOUT) from None
    # The stop event is already set, so a worker that is still winding down cannot begin
    # another iteration, and ``_perform`` checks it before every task, so a worker that is
    # still inside a paid run finishes that one run and starts nothing else. The registration
    # is cleared either way: keeping it would make every later start answer
    # ``already_failed`` for a loop that will never tick again, and one wedged stop would
    # poison the rest of the process. Two runs cannot overlap on one task (the run row owns
    # the task id) and the daily budget is durable, so a late worker cannot double-spend.
    stuck = _alive(worker)
    with _STATE.lock:
        if _STATE.thread is worker:
            _STATE.thread = None
            _STATE.stop_event = None
            _STATE.next_tick_at = None
        snapshot = _snapshot_locked()
    if stuck:
        raise WatchdogError(STOP_TIMEOUT)
    return snapshot


def running():
    """True while the registered loop is alive and has not been asked to stop.

    A stop clears the registration even when the join timed out, so ``False`` here means
    "this module will not tick again", not "no thread object exists anywhere".
    """
    with _STATE.lock:
        return _alive(_STATE.thread)


def status(*, now=None):
    """A JSON-safe snapshot: counters, instants and stable codes, never a prompt or output."""
    del now  # accepted so a caller can share one clock; only recorded instants are reported
    with _STATE.lock:
        return _snapshot_locked()


# ---------------------------------------------------------------------------
# Standalone process: the same loop without the dashboard


def _cli_ledger(path):
    """``--path`` names one folder, so that symbol's ledger sits beside its manifest."""
    if path is None:
        return None
    return brandNames.data_path(Path(path).parent, runLedger.DEFAULT_PATH_NAME)


def _print_line(payload):
    """One JSON object per line: a supervisor reads it, a human reads the same line."""
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def main(argv=None):
    """``python watchdog.py``: tick until interrupted, or ``--once`` and exit.

    The dashboard starts this module as a thread; this entry point is for a machine that
    keeps the dashboard closed. Nothing here decides whether a task may run: the autopilot's
    policy file and ``ROUTEYARD_AUTOPILOT`` still gate every execution, so a standalone
    ticker queues work without becoming a way to bypass those two gates.
    """
    parser = argparse.ArgumentParser(
        prog="watchdog.py",
        description="Tick due triggers and hand the tasks the autopilot allows to its runner.")
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_SECONDS,
                        metavar="SECONDS",
                        help=f"tick every SECONDS ({MIN_INTERVAL_SECONDS}..{MAX_INTERVAL_SECONDS}, "
                             f"default {DEFAULT_INTERVAL_SECONDS})")
    parser.add_argument("--once", action="store_true",
                        help="run one iteration, print its numbers and exit")
    parser.add_argument("--path", default=None, metavar="MANIFEST",
                        help="trigger manifest to read; its inbox, ledger and autopilot policy "
                             "sit in the same folder (default: this folder)")
    args = parser.parse_args(argv)
    ledger_path = _cli_ledger(args.path)
    if args.once:
        result = tick_once(path=args.path, ledger_path=ledger_path)
        _print_line(result)
        return 0 if result["ok"] else 1
    try:
        started = start(interval_seconds=args.interval, path=args.path,
                        ledger_path=ledger_path)
    except WatchdogError as error:
        _print_line({"ok": False, "error": error.code,
                     **({"detail": error.detail} if error.detail else {})})
        return 1
    _print_line({"ok": True, **started})
    # The thread owns the clock; this process only stays alive so the thread has a home.
    died = False
    try:
        while running():
            time.sleep(0.5)
        died = True
    except KeyboardInterrupt:
        pass
    finally:
        try:
            stopped = stop()
        except WatchdogError:
            stopped = status()
    _print_line({"ok": not died, **stopped})
    return 1 if died else 0


if __name__ == "__main__":
    raise SystemExit(main())


# ---------------------------------------------------------------------------
# Test seam


def _reset_state():
    """Forget every counter and a stopped thread; refuse to reset under a live one."""
    with _STATE.lock:
        if _alive(_STATE.thread):
            raise WatchdogError(ALREADY_FAILED)
        _STATE.thread = None
        _STATE.stop_event = None
        _STATE.interval_seconds = None
        _STATE.started_at = None
        _STATE.last_tick_at = None
        _STATE.next_tick_at = None
        _STATE.ticks = 0
        _STATE.fired = 0
        _STATE.queued = 0
        _STATE.executed = 0
        _STATE.refused = 0
        _STATE.last_error = None
        _STATE.last_codes = []
        _STATE.unknown_tasks = []
