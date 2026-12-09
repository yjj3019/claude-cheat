# SPDX-License-Identifier: MIT
"""The trigger run ledger: claim fences, lease sweeps and human reconciliation.

Every test pins a failure that would otherwise silently re-fire a scheduled trigger or
lose the record that a fire may have happened. All state lives in a temporary directory so
no real dashboard ledger is touched.
"""
import datetime as dt
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import runLedger  # noqa: E402

SLOT = "2026-12-09T02:30:00+09:00"


class LedgerCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "runs.sqlite3"
        self.ledger = self.open()

    def open(self, path=None):
        ledger = runLedger.Ledger(self.path if path is None else path)
        self.addCleanup(ledger.close)
        return ledger

    def claim(self, trigger="nightly", slot=SLOT, claim_id="claim-1", now=1000.0):
        row = self.ledger.claim(trigger, slot, claim_id, now=now)
        self.assertIsNotNone(row)
        return row

    def stored_result(self, run_id, text):
        """Write a payload straight to SQLite, the way a crashed or hand-edited row looks."""
        db = sqlite3.connect(os.fspath(self.path), timeout=5)
        try:
            with db:
                db.execute("UPDATE runs SET result=? WHERE run_id=?", (text, run_id))
        finally:
            db.close()


class ClaimTest(LedgerCase):
    def test_a_slot_can_only_be_claimed_once(self):
        """A double tick must not fire twice."""
        first = self.claim()
        self.assertEqual(set(first), set(runLedger.COLUMNS))
        self.assertEqual(first["state"], "RUNNING")
        self.assertEqual(first["claim_id"], "claim-1")
        self.assertEqual(first["attempts"], 1)
        self.assertEqual(first["created_at"], 1000.0)
        self.assertEqual(first["updated_at"], 1000.0)
        self.assertIsNone(first["finished_at"])

        self.assertIsNone(self.ledger.claim("nightly", SLOT, "claim-2", now=1001.0))
        self.assertEqual(self.ledger.counts()["RUNNING"], 1)
        # The unique key is (trigger, slot): a different trigger owns its own slot.
        self.assertIsNotNone(self.ledger.claim("hourly", SLOT, "claim-3", now=1002.0))

    def test_two_ledgers_on_one_file_share_the_claim(self):
        """A second dashboard must not claim a slot the first one already owns."""
        second = self.open()
        row = self.claim()
        self.assertIsNone(second.claim("nightly", SLOT, "claim-2", now=1001.0))
        self.assertEqual(second.get(row["run_id"])["claim_id"], "claim-1")
        self.assertEqual(len(second.history()), 1)
        self.assertTrue(second.finish(row["run_id"], "claim-1", "OK", result={"exit": 0}, now=1010.0))
        self.assertEqual(self.ledger.get(row["run_id"])["state"], "OK")

    def test_threads_racing_on_one_slot_fire_once(self):
        """Two scheduler threads in one process must still produce one fire."""
        barrier = threading.Barrier(8)
        claimed, failures = [], []

        def attempt(index):
            try:
                barrier.wait(10)
                claimed.append(self.ledger.claim("nightly", SLOT, f"claim-{index}", now=1000.0 + index))
            except Exception as error:  # pragma: no cover - reported below
                failures.append(error)

        threads = [threading.Thread(target=attempt, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(failures, [])
        winners = [row for row in claimed if row is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.ledger.counts()["RUNNING"], 1)

    def test_two_ledgers_can_open_a_fresh_file_at_the_same_time(self):
        """A dashboard and a scheduler starting together must not fail the WAL switch."""
        target = Path(self.directory.name) / "fresh" / "runs.sqlite3"
        barrier = threading.Barrier(2)
        opened, failures = [], []

        def open_one():
            try:
                barrier.wait(10)
                opened.append(runLedger.Ledger(target))
            except Exception as error:  # pragma: no cover - reported below
                failures.append(error)

        threads = [threading.Thread(target=open_one) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        for ledger in opened:
            self.addCleanup(ledger.close)
        self.assertEqual(failures, [])
        self.assertEqual(len(opened), 2)
        self.assertIsNotNone(opened[0].claim("nightly", SLOT, "claim-1", now=1000.0))
        self.assertIsNone(opened[1].claim("nightly", SLOT, "claim-2", now=1001.0))


class FinishTest(LedgerCase):
    def test_a_stale_claim_cannot_finish_a_run(self):
        """A fenced write cannot overwrite a newer claim."""
        row = self.claim()
        self.assertFalse(self.ledger.finish(row["run_id"], "claim-old", "OK", now=1005.0))
        stored = self.ledger.get(row["run_id"])
        self.assertEqual(stored["state"], "RUNNING")
        self.assertEqual(stored["claim_id"], "claim-1")
        self.assertIsNone(stored["finished_at"])

        self.assertTrue(self.ledger.finish(row["run_id"], "claim-1", "FAILED",
                                           reason="exit_1", now=1006.0))
        stored = self.ledger.get(row["run_id"])
        self.assertEqual(stored["state"], "FAILED")
        self.assertEqual(stored["reason"], "exit_1")
        self.assertEqual(stored["finished_at"], 1006.0)
        self.assertFalse(self.ledger.finish(row["run_id"], "claim-1", "OK", now=1007.0),
                         "a finished run must not accept a second finish")

    def test_only_terminal_states_end_a_run(self):
        """Only a terminal state may end a run, so a typo cannot park the row."""
        row = self.claim()
        for state in ("RUNNING", "UNKNOWN", "DUE", "OK ", "", None, 5):
            with self.subTest(state=state):
                with self.assertRaises(runLedger.LedgerError) as caught:
                    self.ledger.finish(row["run_id"], "claim-1", state)
                self.assertEqual(caught.exception.code, "state_invalid")
        with self.assertRaises(runLedger.LedgerError) as caught:
            self.ledger.finish(row["run_id"], "claim-1", "BOGUS")
        self.assertEqual(str(caught.exception), "state_invalid: BOGUS")
        self.assertEqual(self.ledger.get(row["run_id"])["state"], "RUNNING")


class SweepTest(LedgerCase):
    def test_sweep_marks_expired_runs_unknown_and_leaves_fresh_ones(self):
        """A fire that may have happened becomes UNKNOWN, not a second attempt."""
        stale_slot = "2026-12-09T01:00:00+09:00"
        fresh_slot = "2026-12-09T02:00:00+09:00"
        stale = self.claim(slot=stale_slot, now=1000.0)
        fresh = self.claim(slot=fresh_slot, claim_id="claim-2", now=1500.0)

        swept = self.ledger.sweep(now=1000.0 + runLedger.LEASE_SECONDS + 1)
        self.assertEqual(swept, [stale["run_id"]])
        self.assertEqual(self.ledger.get(stale["run_id"])["state"], "UNKNOWN")
        self.assertEqual(self.ledger.get(fresh["run_id"])["state"], "RUNNING")
        self.assertEqual(self.ledger.sweep(now=1500.0), [])
        self.assertEqual(self.ledger.counts()["UNKNOWN"], 1)
        # UNKNOWN still occupies the slot, so a late tick cannot re-run it.
        self.assertIsNone(self.ledger.claim("nightly", stale_slot, "claim-3", now=2000.0))

    def test_sweep_honours_an_explicit_lease(self):
        """A shorter lease must retire a run the default lease would keep alive."""
        row = self.claim(now=1000.0)
        self.assertEqual(self.ledger.sweep(now=1002.0, lease=1.0), [row["run_id"]])
        self.assertEqual(self.ledger.get(row["run_id"])["state"], "UNKNOWN")


class ReconcileTest(LedgerCase):
    def test_a_reconciled_run_records_the_operator_once(self):
        """The outcome is decided once; a second reconcile cannot rewrite history."""
        row = self.claim(now=1000.0)
        self.assertEqual(self.ledger.sweep(now=1000.0 + runLedger.LEASE_SECONDS + 1),
                         [row["run_id"]])
        self.assertTrue(self.ledger.reconcile(row["run_id"], operator="ops@example", state="OK",
                                              result={"checked": True}, now=1200.0))
        stored = self.ledger.get(row["run_id"])
        self.assertEqual(stored["state"], "OK")
        self.assertEqual(stored["reconciled_by"], "ops@example")
        self.assertEqual(stored["result"], {"checked": True})
        self.assertEqual(stored["finished_at"], 1200.0)

        self.assertFalse(self.ledger.reconcile(row["run_id"], operator="ops@example",
                                               state="FAILED", now=1300.0))
        self.assertEqual(self.ledger.get(row["run_id"])["state"], "OK")
        self.assertEqual(self.ledger.get(row["run_id"])["finished_at"], 1200.0)

    def test_a_running_run_can_be_reconciled_without_resending(self):
        """An abandoned RUNNING row can be decided by a human, without a new fire."""
        row = self.claim(now=1000.0)
        self.assertTrue(self.ledger.reconcile(row["run_id"], operator="ops", state="FAILED",
                                              now=1001.0))
        stored = self.ledger.get(row["run_id"])
        self.assertEqual(stored["state"], "FAILED")
        self.assertEqual(stored["reconciled_by"], "ops")
        self.assertFalse(self.ledger.reconcile("no-such-run", operator="ops", state="OK"))

    def test_reconcile_requires_a_non_empty_operator(self):
        """An unattributed manual override is refused."""
        row = self.claim(now=1000.0)
        for operator in ("", "   ", "x" * (runLedger.MAX_OPERATOR_CHARS + 1), None, 5):
            with self.subTest(operator=operator):
                with self.assertRaises(runLedger.LedgerError) as caught:
                    self.ledger.reconcile(row["run_id"], operator=operator, state="OK")
                self.assertEqual(caught.exception.code, "operator_required")
        self.assertTrue(self.ledger.reconcile(row["run_id"], operator="x" * runLedger.MAX_OPERATOR_CHARS,
                                              state="OK", now=1001.0))

    def test_reconcile_only_accepts_terminal_outcomes(self):
        """Reconciling back into a live state would make the ledger lie."""
        row = self.claim(now=1000.0)
        self.ledger.sweep(now=1000.0 + runLedger.LEASE_SECONDS + 1)
        for state in ("RUNNING", "UNKNOWN", "DUE", "SKIPPED", None):
            with self.subTest(state=state):
                with self.assertRaises(runLedger.LedgerError) as caught:
                    self.ledger.reconcile(row["run_id"], operator="ops", state=state)
                self.assertEqual(caught.exception.code, "state_invalid")
        self.assertEqual(self.ledger.get(row["run_id"])["state"], "UNKNOWN")


class ResultTest(LedgerCase):
    def test_a_corrupt_result_is_none_instead_of_an_error(self):
        """A truncated or hand-edited payload must not break the dashboard."""
        row = self.claim(now=1000.0)
        self.stored_result(row["run_id"], "{not json")
        self.assertIsNone(self.ledger.get(row["run_id"])["result"])
        self.assertIsNone(self.ledger.history()[0]["result"])

    def test_an_oversized_result_is_replaced_by_a_truncation_marker(self):
        """A huge payload must not bloat the ledger, but its size stays visible."""
        row = self.claim(now=1000.0)
        payload = {"blob": "x" * (runLedger.MAX_RESULT_CHARS * 2)}
        self.assertTrue(self.ledger.finish(row["run_id"], "claim-1", "OK",
                                           result=payload, now=1001.0))
        stored = self.ledger.get(row["run_id"])["result"]
        self.assertEqual(set(stored), {"truncated", "bytes"})
        self.assertIs(stored["truncated"], True)
        self.assertGreater(stored["bytes"], runLedger.MAX_RESULT_CHARS)

        small = self.claim(trigger="small", claim_id="claim-2", now=1002.0)
        self.assertTrue(self.ledger.finish(small["run_id"], "claim-2", "OK",
                                           result={"exit": 0}, now=1003.0))
        self.assertEqual(self.ledger.get(small["run_id"])["result"], {"exit": 0})


class QueryTest(LedgerCase):
    def test_counts_includes_every_state(self):
        """A missing state must read 0 so the dashboard renders a full table."""
        self.assertEqual(set(self.ledger.counts()), set(runLedger.STATES))
        self.assertEqual(set(self.ledger.counts().values()), {0})
        row = self.claim(now=1000.0)
        self.assertTrue(self.ledger.finish(row["run_id"], "claim-1", "SKIPPED",
                                           reason="execute_disabled", now=1001.0))
        counts = self.ledger.counts()
        self.assertEqual(counts["SKIPPED"], 1)
        self.assertEqual(counts["OK"], 0)
        self.assertEqual(sum(counts.values()), 1)

    def test_history_is_newest_first_and_filterable(self):
        """The dashboard must show the latest fire first and isolate one trigger."""
        daily_early = "2026-12-09T01:00:00+09:00"
        daily_late = "2026-12-09T03:00:00+09:00"
        hourly_early = "2026-12-09T02:00:00+09:00"
        hourly_late = "2026-12-09T04:00:00+09:00"
        self.claim(trigger="daily", slot=daily_early, now=1000.0)
        self.claim(trigger="daily", slot=daily_late, claim_id="claim-2", now=1003.0)
        self.claim(trigger="hourly", slot=hourly_early, claim_id="claim-3", now=1001.0)
        self.claim(trigger="hourly", slot=hourly_late, claim_id="claim-4", now=1002.0)

        rows = [(row["trigger"], row["slot"]) for row in self.ledger.history()]
        self.assertEqual(rows, [("daily", daily_late), ("hourly", hourly_late),
                                ("hourly", hourly_early), ("daily", daily_early)])
        self.assertEqual([row["slot"] for row in self.ledger.history(trigger="daily")],
                         [daily_late, daily_early])
        self.assertEqual(len(self.ledger.history(limit=2)), 2)
        self.assertEqual(self.ledger.history(trigger="missing"), [])


class PathTest(LedgerCase):
    def test_an_explicit_path_creates_its_directory(self):
        """A first fire must not fail because the ledger directory is new."""
        nested = Path(self.directory.name) / "deep" / "nested" / "trigger-runs.sqlite3"
        ledger = self.open(nested)
        self.assertEqual(ledger.path, nested)
        self.assertTrue(nested.parent.is_dir())
        self.assertIsNotNone(ledger.claim("nightly", SLOT, "claim-1", now=1000.0))
        self.assertTrue(nested.is_file())
        ledger.close()
        with self.assertRaises(runLedger.LedgerError) as caught:
            ledger.claim("nightly", SLOT, "claim-2")
        self.assertEqual(caught.exception.code, "closed")
        self.assertTrue(nested.is_file())

    def test_an_explicit_path_expands_user_and_environment(self):
        """A config path may contain ~ or %VAR%; both must resolve before SQLite sees it."""
        fake_home = Path(self.directory.name) / "home"
        fake_home.mkdir()
        target = Path(self.directory.name) / "expanded"
        target.mkdir()
        saved = {name: os.environ.get(name) for name in ("HOME", "USERPROFILE")}
        os.environ["HOME"] = os.fspath(fake_home)
        os.environ["USERPROFILE"] = os.fspath(fake_home)
        os.environ["RUN_LEDGER_TEST_DIR"] = os.fspath(target)
        try:
            with runLedger.Ledger("~/from-home.sqlite3") as home_ledger:
                self.assertEqual(home_ledger.path, fake_home / "from-home.sqlite3")
            with runLedger.Ledger("%RUN_LEDGER_TEST_DIR%\\runs.sqlite3") as env_ledger:
                self.assertEqual(env_ledger.path, target / "runs.sqlite3")
                self.assertTrue((target / "runs.sqlite3").is_file())
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            os.environ.pop("RUN_LEDGER_TEST_DIR", None)

    def test_the_context_manager_closes_the_connection(self):
        """An open ledger holds the shared connection; the context manager releases it."""
        ledger = self.open()
        with ledger as entered:
            self.assertIs(entered, ledger)
            self.assertIsNotNone(entered.claim("nightly", SLOT, "claim-1", now=1000.0))
        with self.assertRaises(runLedger.LedgerError) as caught:
            ledger.counts()
        self.assertEqual(caught.exception.code, "closed")


class TimestampTest(LedgerCase):
    def test_datetime_inputs_are_accepted_and_naive_means_local(self):
        """A scheduler passing datetimes must store epoch seconds, not per-run strings."""
        naive = dt.datetime(2026, 12, 9, 2, 30, 0)
        aware = dt.datetime(2026, 12, 9, 2, 30, 0, tzinfo=dt.timezone(dt.timedelta(hours=9)))
        row = self.ledger.claim("nightly", SLOT, "claim-1", now=naive)
        self.assertAlmostEqual(row["created_at"], naive.timestamp())
        self.assertAlmostEqual(row["updated_at"], naive.timestamp())

        other = self.ledger.claim("hourly", SLOT, "claim-2", now=aware)
        self.assertAlmostEqual(other["created_at"], aware.timestamp())
        finished = dt.datetime(2027, 1, 1, 12, 0, tzinfo=dt.timezone.utc)
        self.assertTrue(self.ledger.finish(other["run_id"], "claim-2", "OK", now=finished))
        self.assertAlmostEqual(self.ledger.get(other["run_id"])["finished_at"],
                               finished.timestamp())
        self.assertIsInstance(self.ledger.get(other["run_id"])["created_at"], float)

    def test_an_invalid_timestamp_is_refused(self):
        """A non-time value must fail loudly instead of poisoning the ordering."""
        for now in ("2026-12-09", float("nan"), float("inf"), True, []):
            with self.subTest(now=now):
                with self.assertRaises(runLedger.LedgerError) as caught:
                    self.ledger.claim("nightly", SLOT, "claim-1", now=now)
                self.assertEqual(caught.exception.code, "timestamp_invalid")
        self.assertEqual(self.ledger.counts()["RUNNING"], 0)


if __name__ == "__main__":
    unittest.main()
