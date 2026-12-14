# SPDX-License-Identifier: MIT
"""Durable run ledger for locally scheduled triggers.

A scheduler that fires a trigger must be able to answer one question after a crash or a
restart: did this scheduled slot already fire? This module keeps one row per
``(trigger, slot)`` and makes every transition a conditional write:

* ``claim`` inserts the row in ``RUNNING`` with a unique claim token. The unique index on
  ``(trigger, slot)`` means a second tick for the same slot gets ``None`` instead of a
  second fire.
* ``finish`` only succeeds while the caller still owns the claim token, so a late worker
  cannot overwrite a newer claim.
* ``sweep`` turns a run whose lease expired into ``UNKNOWN`` - it may or may not have
  happened - instead of guessing, and never re-runs it.
* ``reconcile`` is the human override that records who decided the outcome.

The SQLite conventions match ``usage_ledger``: WAL, a busy timeout, parameterised
statements, and a ``threading.Lock`` because one dashboard process shares a connection
across threads. The threat model is "nobody was watching", not a remote attacker.
"""
import datetime as dt
import json
import math
import os
from pathlib import Path
import sqlite3
import threading
import time
import uuid

import brandNames

SCHEMA_VERSION = 1
ROOT = Path(__file__).resolve().parent
DEFAULT_PATH_NAME = ".routeyard-trigger-runs.sqlite3"
LEASE_SECONDS = 120.0
MAX_RESULT_CHARS = 4096
MAX_OPERATOR_CHARS = 120
MAX_TEXT_CHARS = 512
STATES = ("DUE", "RUNNING", "OK", "FAILED", "UNKNOWN", "SKIPPED")
# A finished run is never claimed again and never swept; the remaining states are owned
# by the scheduler until a human (or a sweep) resolves them.
TERMINAL_STATES = ("OK", "FAILED", "SKIPPED")
COLUMNS = ("run_id", "trigger", "slot", "state", "claim_id", "attempts", "reason", "result",
           "reconciled_by", "created_at", "updated_at", "finished_at")
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS runs ("
    " run_id TEXT PRIMARY KEY,"
    " trigger TEXT NOT NULL,"
    " slot TEXT NOT NULL,"
    " state TEXT NOT NULL,"
    " claim_id TEXT,"
    " attempts INTEGER NOT NULL DEFAULT 1,"
    " reason TEXT,"
    " result TEXT,"
    " reconciled_by TEXT,"
    " created_at REAL NOT NULL,"
    " updated_at REAL NOT NULL,"
    " finished_at REAL)",
    "CREATE UNIQUE INDEX IF NOT EXISTS runs_slot ON runs(trigger, slot)",
    "CREATE INDEX IF NOT EXISTS runs_state ON runs(state, updated_at)",
)


class LedgerError(Exception):
    """A fixed, non-sensitive error code with an optional detail string."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def _stamp(value, code="timestamp_invalid"):
    """Epoch seconds from a float/int or a datetime; a naive datetime is local time."""
    if value is None:
        return time.time()
    if isinstance(value, dt.datetime):
        try:
            seconds = value.timestamp()
        except (OverflowError, OSError, ValueError):
            raise LedgerError(code) from None
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = float(value)
    else:
        raise LedgerError(code)
    if not math.isfinite(seconds):
        raise LedgerError(code)
    return seconds


def _text(value, code):
    if (not isinstance(value, str) or not value or len(value) > MAX_TEXT_CHARS
            or any(ord(character) < 32 for character in value)):
        raise LedgerError(code)
    return value


def _operator(value):
    if not isinstance(value, str):
        raise LedgerError("operator_required")
    operator = value.strip()
    if (not operator or len(operator) > MAX_OPERATOR_CHARS
            or any(ord(character) < 32 for character in operator)):
        raise LedgerError("operator_required")
    return operator


def _encode_result(result):
    """JSON text for a payload, or a truncation marker once the text passes the cap."""
    if result is None:
        return None
    try:
        text = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
                          sort_keys=True)
    except (TypeError, ValueError):
        raise LedgerError("result_invalid") from None
    if len(text) > MAX_RESULT_CHARS:
        text = json.dumps({"bytes": len(text), "truncated": True}, separators=(",", ":"),
                          sort_keys=True)
    return text


def _decode_result(text):
    if text is None:
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError, RecursionError):
        return None


def _resolve(path):
    """Expand ``~`` and environment variables; the default lives at the repository root."""
    if path is None:
        return brandNames.data_path(ROOT, DEFAULT_PATH_NAME)
    try:
        raw = os.fspath(path)
    except TypeError:
        raise LedgerError("path_invalid") from None
    if not isinstance(raw, str) or not raw.strip() or isinstance(path, (bytes, bytearray)):
        raise LedgerError("path_invalid")
    return Path(os.path.abspath(os.path.expandvars(os.path.expanduser(raw))))


def _row(record):
    if record is None:
        return None
    return {
        "run_id": record[0],
        "trigger": record[1],
        "slot": record[2],
        "state": record[3],
        "claim_id": record[4],
        "attempts": int(record[5]),
        "reason": record[6],
        "result": _decode_result(record[7]),
        "reconciled_by": record[8],
        "created_at": float(record[9]),
        "updated_at": float(record[10]),
        "finished_at": None if record[11] is None else float(record[11]),
    }


class Ledger:
    """One SQLite file shared by schedulers and dashboards in this process."""

    def __init__(self, path=None):
        self.path = _resolve(path)
        self._lock = threading.Lock()
        self._db = self._open()

    def _open(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            raise LedgerError("storage_unavailable") from None
        deadline = time.monotonic() + 2.0
        while True:
            try:
                return self._connect()
            except sqlite3.Error as error:
                # A scheduler and a dashboard may open a fresh file at the same instant;
                # the WAL switch needs a short exclusive lock, so retry a busy/locked open.
                busy = (getattr(error, "sqlite_errorcode", 0) & 255) in (sqlite3.SQLITE_BUSY,
                                                                          sqlite3.SQLITE_LOCKED)
                if not busy or time.monotonic() >= deadline:
                    raise LedgerError("storage_unavailable") from None
                time.sleep(0.01)
            except OSError:
                raise LedgerError("storage_unavailable") from None

    def _connect(self):
        db = sqlite3.connect(os.fspath(self.path), timeout=5.0, check_same_thread=False,
                             isolation_level=None)
        try:
            db.execute("PRAGMA busy_timeout=5000")
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, SCHEMA_VERSION):
                raise LedgerError("unsupported_schema")
            for statement in _SCHEMA:
                db.execute(statement)
            db.execute(f"PRAGMA user_version={int(SCHEMA_VERSION)}")
            return db
        except BaseException:
            db.close()
            raise

    def _run(self, operation):
        """Serialise one database operation on the shared connection."""
        with self._lock:
            if self._db is None:
                raise LedgerError("closed")
            try:
                return operation(self._db)
            except sqlite3.Error:
                raise LedgerError("storage_unavailable") from None

    def close(self):
        with self._lock:
            db, self._db = self._db, None
        if db is not None:
            try:
                db.close()
            except sqlite3.Error:
                raise LedgerError("storage_unavailable") from None

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False

    def claim(self, trigger, slot, claim_id, now=None):
        """Insert a RUNNING claim for one slot, or return None when the slot is taken.

        The insert is a single ``ON CONFLICT DO NOTHING`` statement so two schedulers
        (or two threads) racing on one slot produce exactly one row.
        """
        trigger = _text(trigger, "trigger_invalid")
        slot = _text(slot, "slot_invalid")
        claim_id = _text(claim_id, "claim_invalid")
        stamp = _stamp(now)
        run_id = uuid.uuid4().hex

        def operation(db):
            cursor = db.execute(
                "INSERT INTO runs(run_id, trigger, slot, state, claim_id, attempts, created_at, updated_at)"
                " VALUES(?,?,?,'RUNNING',?,1,?,?) ON CONFLICT(trigger, slot) DO NOTHING",
                (run_id, trigger, slot, claim_id, stamp, stamp))
            if cursor.rowcount != 1:
                return None
            record = db.execute(f"SELECT {', '.join(COLUMNS)} FROM runs WHERE run_id=?",
                                (run_id,)).fetchone()
            return _row(record)

        return self._run(operation)

    def finish(self, run_id, claim_id, state, *, result=None, reason=None, now=None):
        """End a RUNNING run only while ``claim_id`` still owns it.

        Returns False when a different claim finished the run first; the caller must treat
        that as "someone else decided the outcome" and must not retry.
        """
        if state not in TERMINAL_STATES:
            raise LedgerError("state_invalid", state)
        run_id = _text(run_id, "run_invalid")
        claim_id = _text(claim_id, "claim_invalid")
        if reason is not None:
            reason = _text(reason, "reason_invalid")
        stamp = _stamp(now)
        encoded = _encode_result(result)

        def operation(db):
            cursor = db.execute(
                "UPDATE runs SET state=?, result=?, reason=COALESCE(?, reason),"
                " finished_at=?, updated_at=?"
                " WHERE run_id=? AND claim_id=? AND state='RUNNING'",
                (state, encoded, reason, stamp, stamp, run_id, claim_id))
            return cursor.rowcount > 0

        return self._run(operation)

    def sweep(self, now=None, *, lease=LEASE_SECONDS):
        """Turn RUNNING rows older than the lease into UNKNOWN and return their ids.

        A run that may have happened is never re-run: the row stays in the ledger so a
        human can reconcile it.
        """
        if isinstance(lease, bool) or not isinstance(lease, (int, float)):
            raise LedgerError("lease_invalid")
        try:
            seconds = float(lease)
        except (OverflowError, ValueError):
            raise LedgerError("lease_invalid") from None
        if not math.isfinite(seconds) or seconds < 0:
            raise LedgerError("lease_invalid")
        stamp = _stamp(now)
        cutoff = stamp - seconds

        def operation(db):
            db.execute("BEGIN IMMEDIATE")
            try:
                stale = [record[0] for record in db.execute(
                    "SELECT run_id FROM runs WHERE state='RUNNING' AND updated_at < ?"
                    " ORDER BY created_at, run_id", (cutoff,))]
                if stale:
                    db.executemany(
                        "UPDATE runs SET state='UNKNOWN', updated_at=?"
                        " WHERE run_id=? AND state='RUNNING'",
                        [(stamp, run_id) for run_id in stale])
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
            return stale

        return self._run(operation)

    def reconcile(self, run_id, *, operator, state, result=None, now=None):
        """Record a human decision for an UNKNOWN or abandoned RUNNING run.

        Never resends anything: it only writes the state, the operator and an optional
        result. Returns False when the row is missing or already terminal.
        """
        operator = _operator(operator)
        if state not in ("OK", "FAILED"):
            raise LedgerError("state_invalid", state)
        run_id = _text(run_id, "run_invalid")
        stamp = _stamp(now)
        encoded = _encode_result(result)

        def operation(db):
            cursor = db.execute(
                "UPDATE runs SET state=?, result=COALESCE(?, result), reconciled_by=?,"
                " updated_at=?, finished_at=?"
                " WHERE run_id=? AND state IN ('UNKNOWN','RUNNING')",
                (state, encoded, operator, stamp, stamp, run_id))
            return cursor.rowcount > 0

        return self._run(operation)

    def get(self, run_id):
        run_id = _text(run_id, "run_invalid")

        def operation(db):
            return _row(db.execute(
                f"SELECT {', '.join(COLUMNS)} FROM runs WHERE run_id=?", (run_id,)).fetchone())

        return self._run(operation)

    def history(self, *, trigger=None, limit=50):
        """Newest-first rows, optionally for one trigger."""
        if trigger is not None:
            trigger = _text(trigger, "trigger_invalid")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise LedgerError("limit_invalid")

        def operation(db):
            sql = f"SELECT {', '.join(COLUMNS)} FROM runs"
            parameters = []
            if trigger is not None:
                sql += " WHERE trigger=?"
                parameters.append(trigger)
            sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
            parameters.append(limit)
            return [_row(record) for record in db.execute(sql, parameters)]

        return self._run(operation)

    def last_slot(self, trigger):
        """The newest slot the scheduler claimed for ``trigger``, or None.

        The autopilot mirrors its runs into this table as ``autopilot:<task>``; those rows
        are not positions on the schedule, and reading one as the last slot made every later
        tick fail. They are excluded in SQL because ordering by creation time would
        otherwise put them first.
        """
        trigger = _text(trigger, "trigger_invalid")

        def operation(db):
            record = db.execute(
                "SELECT slot FROM runs WHERE trigger=? AND substr(slot, 1, 10) != 'autopilot:'"
                " ORDER BY created_at DESC, rowid DESC LIMIT 1", (trigger,)).fetchone()
            return None if record is None else record[0]

        return self._run(operation)

    def counts(self):
        """Every state in ``STATES``, with 0 for states no row holds yet."""
        def operation(db):
            counts = dict.fromkeys(STATES, 0)
            for state, total in db.execute("SELECT state, COUNT(*) FROM runs GROUP BY state"):
                if state in counts:
                    counts[state] = int(total)
            return counts

        return self._run(operation)
