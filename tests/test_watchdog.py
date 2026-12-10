"""The missing clock: one tick queues work, the autopilot gates execution, stop is prompt.

Every test injects the clock and the paths, so the assertions mean the same thing under any
timezone and no test depends on wall-clock timing except the one that proves an interruptible
sleep returns immediately. The runner is always injected; the module's default runner is
patched to fail loudly if a test ever reaches it.
"""
import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import autopilot
import runLedger
import scheduler
import triggerRegistry
import watchdog

ARMED = autopilot.ARMED_ENV
# The trigger is armed the day before the tick, which is what makes "today 08:00" a due slot.
ARMED_AT = "2026-12-08T00:00:00+09:00"
PROMPT = "Summarize what changed."


class Recorder:
    """An injected runner: records the call instead of paying for a CLI."""

    def __init__(self, returncode=0, output="done"):
        self.returncode, self.output, self.calls = returncode, output, []

    def __call__(self, prompt, timeout_seconds):
        self.calls.append((prompt, timeout_seconds))
        return self.returncode, self.output


class FakeThread:
    """A thread that never runs its target, so start/stop tests own no timing."""

    created = []

    def __init__(self, target=None, name=None, daemon=None, args=None, kwargs=None):
        self.target = target
        self.name = name
        self.daemon = daemon
        self.alive = False
        self.joins = []
        FakeThread.created.append(self)

    def start(self):
        self.alive = True

    def is_alive(self):
        return self.alive

    def join(self, timeout=None):
        self.joins.append(timeout)
        self.alive = False


class WatchdogCase(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        self.path = self.root / triggerRegistry.MANIFEST_NAME
        self.ledger_path = self.root / "runs.sqlite3"
        self.inbox = self.root / triggerRegistry.INBOX_NAME
        self.policy_file = self.root / autopilot.POLICY_NAME
        self.approval_path = self.root / autopilot.APPROVAL_NAME
        # The fixed local instant every expectation is derived from.
        self.now = datetime(2026, 12, 9, 8, 0).astimezone()
        # A test that reaches the real runner must fail, not spend tokens.
        self.enterContext(mock.patch.object(
            autopilot, "default_runner",
            side_effect=AssertionError("the real CLI must never start from a test")))
        self.enterContext(mock.patch.dict(os.environ, {}, clear=False))
        os.environ.pop(ARMED, None)
        self.addCleanup(watchdog.stop)
        FakeThread.created.clear()
        watchdog._reset_state()

    # -- fixtures ----------------------------------------------------------
    def config(self, **overrides):
        values = {"path": self.path, "ledger_path": self.ledger_path, "inbox": self.inbox,
                  "approval_path": self.approval_path}
        values.update(overrides)
        return values

    def manifest(self, *triggers):
        triggerRegistry.save_document({"version": 1, "triggers": list(triggers)}, self.path)
        return self.path

    def daily(self, name="nightly", at="08:00", **fields):
        entry = {"name": name, "kind": "daily", "at": at,
                 "action": {"prompt": PROMPT, "title": "Night run"},
                 "created_at": ARMED_AT}
        entry.update(fields)
        return entry

    def policy(self, **fields):
        """Write an enabled, otherwise permissive policy into the feature folder."""
        raw = {"version": 1, "enabled": True, "max_runs_per_day": 5,
               "min_minutes_between_runs": 0, "max_tasks_per_tick": 5,
               "allowed_triggers": [], "require_approval": False}
        raw.update(fields)
        autopilot.save_policy(raw, self.policy_file)
        return raw

    def tick(self, now=None, **overrides):
        return watchdog.tick_once(now=self.now if now is None else now,
                                  **self.config(**overrides))

    def autopilot_row(self):
        ledger = runLedger.Ledger(self.ledger_path)
        try:
            return next(row for row in ledger.history()
                        if row["trigger"] == "nightly"
                        and (row["slot"] or "").startswith("autopilot:"))
        finally:
            ledger.close()


class TickTest(WatchdogCase):
    def test_a_due_daily_trigger_is_queued_and_reported(self):
        self.manifest(self.daily())
        result = self.tick()
        self.assertTrue(result["ok"])
        self.assertEqual(1, result["fired"])
        self.assertEqual(1, result["queued"])
        entries = scheduler.read_inbox(self.inbox)
        self.assertEqual(1, len(entries))
        self.assertEqual("nightly", entries[0]["trigger"])
        self.assertEqual("Night run", entries[0]["title"])
        # The expected slot comes from the registry, never from a timezone literal.
        self.assertEqual(triggerRegistry.slot_id(self.now), entries[0]["slot"])
        self.assertIsNone(entries[0]["delivered_at"])
        # No policy file means the paid path is disabled: the task is queued but not run.
        self.assertEqual([autopilot.DISABLED], result["codes"])
        self.assertEqual(1, result["refused"])
        payload = watchdog.status()
        self.assertEqual(1, payload["ticks"])
        self.assertEqual(1, payload["fired"])
        self.assertEqual(1, payload["queued"])
        self.assertEqual(0, payload["executed"])
        self.assertEqual(1, payload["refused"])

    def test_the_same_instant_does_not_queue_a_second_task(self):
        self.manifest(self.daily())
        first = self.tick()
        second = self.tick()
        self.assertEqual(1, first["queued"])
        self.assertEqual(0, second["fired"], "the ledger's single claim must hold")
        self.assertEqual(0, second["queued"])
        self.assertEqual(1, len(scheduler.read_inbox(self.inbox)))
        self.assertEqual(1, watchdog.status()["fired"])

    def test_a_disabled_policy_records_the_refusal_and_never_calls_the_runner(self):
        self.manifest(self.daily())
        self.policy(enabled=False)
        runner = Recorder()
        result = self.tick(runner=runner)
        self.assertEqual(0, result["executed"])
        self.assertEqual([], runner.calls)
        self.assertEqual([autopilot.DISABLED], result["codes"])
        self.assertEqual(1, result["refused"])
        self.assertEqual([autopilot.DISABLED], watchdog.status()["last_codes"])

    def test_an_enabled_policy_without_the_arm_variable_is_refused(self):
        self.manifest(self.daily())
        self.policy()  # enabled, permissive, but the environment gate stays shut
        runner = Recorder()
        result = self.tick(runner=runner)
        self.assertEqual(0, result["executed"])
        self.assertEqual([], runner.calls)
        self.assertEqual([autopilot.NOT_ARMED], result["codes"])
        self.assertEqual(1, result["refused"])
        self.assertEqual([autopilot.NOT_ARMED], watchdog.status()["last_codes"])

    def test_both_gates_open_execute_the_queued_task(self):
        self.manifest(self.daily())
        self.policy(min_minutes_between_runs=0, require_approval=False)
        runner = Recorder(0, "done")
        with mock.patch.dict(os.environ, {ARMED: "1"}):
            result = self.tick(runner=runner)
        self.assertEqual(1, result["executed"])
        self.assertEqual([(PROMPT, 600)], runner.calls)
        self.assertEqual([], result["codes"])
        self.assertEqual(1, watchdog.status()["executed"])
        self.assertEqual("OK", self.autopilot_row()["state"])
        self.assertEqual(1, len(scheduler.read_inbox(self.inbox)),
                         "the inbox keeps the task as a record")

    def test_a_nonzero_exit_records_failed(self):
        self.manifest(self.daily())
        self.policy(min_minutes_between_runs=0)
        runner = Recorder(2, "boom")
        with mock.patch.dict(os.environ, {ARMED: "1"}):
            result = self.tick(runner=runner)
        self.assertEqual(1, result["executed"])
        self.assertEqual([autopilot.FAILED], result["codes"])
        self.assertEqual("FAILED", self.autopilot_row()["state"])
        self.assertEqual(1, len(runner.calls))

    def test_a_timeout_is_unknown_and_a_later_tick_does_not_retry_it(self):
        self.manifest(self.daily())
        self.policy(min_minutes_between_runs=0)
        runner = Recorder(None, "")
        with mock.patch.dict(os.environ, {ARMED: "1"}):
            first = self.tick(runner=runner)
            second = self.tick(runner=runner)
        self.assertEqual("UNKNOWN", self.autopilot_row()["state"])
        self.assertEqual([autopilot.TIMEOUT], first["codes"])
        self.assertEqual(1, len(runner.calls), "an UNKNOWN outcome must never be retried")
        self.assertEqual(0, second["fired"])
        self.assertEqual(0, second["executed"])

    def test_an_unknown_task_is_not_retried_even_when_it_stays_queued(self):
        self.manifest(self.daily())
        self.policy(min_minutes_between_runs=0)
        runner = Recorder(None, "")
        with mock.patch.dict(os.environ, {ARMED: "1"}):
            # The queue entry stays pending (the mark finds nothing to mark); the autopilot
            # would otherwise be willing to run it again, so both the run row that owns the
            # task id and the watchdog's own memory have to refuse the UNKNOWN outcome.
            with mock.patch.object(autopilot, "_mark_inbox", return_value="missing"):
                first = self.tick(runner=runner)
            self.assertEqual(1, len(scheduler.pending(path=self.inbox)))
            second = self.tick(runner=runner)
        self.assertEqual(autopilot.TIMEOUT, first["codes"][-1])
        self.assertEqual(1, len(runner.calls))
        self.assertEqual(0, second["executed"])

    def test_a_scheduler_fault_is_caught_counted_and_the_next_tick_runs(self):
        self.path.write_text('{"version": 7}', encoding="utf-8")
        failed = self.tick()
        self.assertFalse(failed["ok"])
        self.assertIn("TriggerError", failed["error"])
        self.assertIn("manifest_invalid", failed["error"])
        payload = watchdog.status()
        self.assertEqual(1, payload["ticks"])
        self.assertEqual(0, payload["fired"])
        self.assertIsNotNone(payload["last_error"])
        self.assertNotIn(PROMPT, json.dumps(payload))
        # The loop survives: the same call succeeds once the manifest is valid again.
        self.manifest(self.daily())
        recovered = self.tick()
        self.assertTrue(recovered["ok"])
        payload = watchdog.status()
        self.assertEqual(2, payload["ticks"])
        self.assertEqual(1, payload["fired"])
        self.assertIsNone(payload["last_error"], "a clean tick clears the previous fault")


class ThreadTest(WatchdogCase):
    def test_start_twice_keeps_one_thread_and_stop_joins_it(self):
        first = watchdog.start(interval_seconds=60, spawn=FakeThread, now=self.now,
                               **self.config())
        second = watchdog.start(interval_seconds=60, spawn=FakeThread, now=self.now,
                                **self.config())
        self.assertTrue(first["running"])
        self.assertTrue(second["running"])
        self.assertEqual(1, len(FakeThread.created), "a fake spawn must be used and used once")
        self.assertEqual(first["started_at"], second["started_at"])
        self.assertEqual(60, second["interval_seconds"])
        self.assertTrue(watchdog.running())
        stopped = watchdog.stop()
        self.assertFalse(stopped["running"])
        self.assertFalse(watchdog.running())
        self.assertEqual([5.0], FakeThread.created[0].joins, "stop must join with its timeout")
        self.assertIsNone(stopped["next_tick_at"])

    def test_stop_with_nothing_running_is_not_an_error(self):
        payload = watchdog.stop()
        self.assertFalse(payload["running"])
        self.assertEqual(0, payload["ticks"])
        self.assertIsNone(payload["last_error"])

    def test_a_thread_that_died_is_reported_as_already_failed(self):
        started = watchdog.start(interval_seconds=60, spawn=FakeThread, now=self.now,
                                 **self.config())
        self.assertTrue(started["running"])
        FakeThread.created[0].alive = False  # died without stop()
        with self.assertRaises(watchdog.WatchdogError) as caught:
            watchdog.start(interval_seconds=60, spawn=FakeThread, now=self.now,
                           **self.config())
        self.assertEqual("already_failed", caught.exception.code)
        # stop() clears the dead registration, so a fresh start is possible.
        self.assertFalse(watchdog.stop()["running"])
        restarted = watchdog.start(interval_seconds=60, spawn=FakeThread, now=self.now,
                                   **self.config())
        self.assertTrue(restarted["running"])
        self.assertEqual(2, len(FakeThread.created))

    def test_a_factory_that_cannot_start_raises_start_failed(self):
        def broken(**kwargs):
            raise RuntimeError("no thread for you")

        with self.assertRaises(watchdog.WatchdogError) as caught:
            watchdog.start(interval_seconds=60, spawn=broken, **self.config())
        self.assertEqual("start_failed", caught.exception.code)
        self.assertFalse(watchdog.running())

    def test_a_thread_that_will_not_end_raises_stop_timeout(self):
        class Stuck(FakeThread):
            def join(self, timeout=None):
                self.joins.append(timeout)

        stuck = Stuck()
        watchdog.start(interval_seconds=60, spawn=lambda **kwargs: stuck, **self.config())
        with self.assertRaises(watchdog.WatchdogError) as caught:
            watchdog.stop(timeout=0.1)
        self.assertEqual("stop_timeout", caught.exception.code)
        # The stop event is set, so that thread cannot begin another iteration. Retiring the
        # registration anyway keeps one wedged join from answering `already_failed` to every
        # later start in the process - a silent "nothing ever ticks" dashboard.
        stuck.alive = False
        self.assertFalse(watchdog.running())
        restarted = watchdog.start(interval_seconds=60, spawn=FakeThread, now=self.now,
                                   **self.config())
        self.assertTrue(restarted["running"], "a timed-out stop must not poison the next start")
        self.assertFalse(watchdog.stop()["running"])

    def test_stop_wakes_a_thread_waiting_for_a_long_interval(self):
        self.manifest()  # no triggers: the one immediate tick is cheap
        started = watchdog.start(interval_seconds=30, now=None, **self.config())
        self.assertTrue(started["running"])
        self.assertEqual(30, started["interval_seconds"])
        # Wait (bounded) until the thread has ticked once and is parked in Event.wait(30).
        deadline = time.monotonic() + 5.0
        while watchdog.status()["ticks"] < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertGreaterEqual(watchdog.status()["ticks"], 1)
        begin = time.monotonic()
        stopped = watchdog.stop(timeout=5)
        elapsed = time.monotonic() - begin
        self.assertFalse(stopped["running"])
        self.assertLess(elapsed, 1.0, "stop must interrupt the interval, not outwait it")

    def test_the_interval_bounds_are_inclusive_and_the_default_is_one_minute(self):
        cases = ((None, 60), (15, 15), (3600, 3600), (30.5, 30.5))
        for value, expected in cases:
            with self.subTest(interval_seconds=value):
                started = watchdog.start(interval_seconds=value, spawn=FakeThread,
                                         now=self.now, **self.config())
                self.assertEqual(expected, started["interval_seconds"])
                self.assertFalse(watchdog.stop()["running"])

    def test_an_out_of_range_interval_raises_interval_invalid(self):
        for value in (0, 14, 14.9, 3601, -1, True, "60", float("nan")):
            with self.subTest(interval_seconds=value):
                FakeThread.created.clear()
                with self.assertRaises(watchdog.WatchdogError) as caught:
                    watchdog.start(interval_seconds=value, spawn=FakeThread,
                                   **self.config())
                self.assertEqual("interval_invalid", caught.exception.code)
                self.assertEqual([], FakeThread.created, "an invalid start spawns nothing")
                self.assertFalse(watchdog.running())


class StatusTest(WatchdogCase):
    def test_status_has_the_documented_keys_and_no_prompt_text(self):
        self.manifest(self.daily())
        self.tick()
        payload = watchdog.status(now=self.now)
        self.assertEqual(
            {"running", "interval_seconds", "started_at", "last_tick_at", "next_tick_at",
             "ticks", "fired", "queued", "executed", "refused", "last_error",
             "last_codes"},
            set(payload))
        text = json.dumps(payload)  # must be JSON-safe as-is
        self.assertNotIn(PROMPT, text)
        self.assertNotIn("Summarize", text)
        self.assertNotIn(ARMED, text)
        self.assertEqual(1, payload["ticks"])
        self.assertEqual(triggerRegistry.slot_id(self.now), payload["last_tick_at"])
        self.assertIsNone(payload["last_error"])


class CliTest(WatchdogCase):
    """``python watchdog.py``: the dashboard-free entry point a supervisor would run."""

    def run_cli(self, argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = watchdog.main(argv)
        lines = [line for line in out.getvalue().splitlines() if line.strip()]
        return code, [json.loads(line) for line in lines]

    def test_once_runs_one_iteration_and_prints_one_line(self):
        self.manifest()
        code, docs = self.run_cli(["--once", "--path", str(self.path)])
        self.assertEqual(0, code)
        self.assertEqual(1, len(docs))
        self.assertEqual({"ok", "at", "fired", "queued", "executed", "refused", "codes", "error"},
                         set(docs[0]))
        self.assertTrue(docs[0]["ok"])
        self.assertEqual(0, docs[0]["fired"])

    def test_once_keeps_its_ledger_in_the_folder_it_reads(self):
        self.manifest()
        self.run_cli(["--once", "--path", str(self.path)])
        beside = self.root / runLedger.DEFAULT_PATH_NAME
        self.assertTrue(beside.exists(), "a standalone tick must not write the repo's ledger")
        self.assertNotEqual(self.ledger_path, beside)

    def test_a_broken_manifest_is_one_line_and_a_nonzero_exit(self):
        self.path.write_text("{ not json", encoding="utf-8")
        code, docs = self.run_cli(["--once", "--path", str(self.path)])
        self.assertEqual(1, code)
        self.assertFalse(docs[0]["ok"])
        self.assertTrue(docs[0]["error"])
        self.assertNotIn("{ not json", json.dumps(docs[0]))

    def test_an_out_of_range_interval_refuses_to_start(self):
        code, docs = self.run_cli(["--interval", "5"])
        self.assertEqual(1, code)
        self.assertEqual("interval_invalid", docs[0]["error"])
        self.assertFalse(watchdog.running())

    def test_the_loop_reports_a_start_line_and_a_stop_line(self):
        started = {**watchdog.status(), "running": True, "interval_seconds": 30,
                   "started_at": "2026-12-09T08:00:00+09:00"}
        stopped = {**started, "running": False, "ticks": 2}
        with mock.patch.object(watchdog, "start", return_value=started) as start, \
                mock.patch.object(watchdog, "running", side_effect=KeyboardInterrupt), \
                mock.patch.object(watchdog, "stop", return_value=stopped):
            code, docs = self.run_cli(["--interval", "30"])
        self.assertEqual(30, start.call_args.kwargs["interval_seconds"])
        self.assertEqual(0, code, "Ctrl+C is a clean stop")
        self.assertEqual(2, len(docs))
        self.assertTrue(docs[0]["ok"])
        self.assertEqual(30, docs[0]["interval_seconds"])
        self.assertFalse(docs[1]["running"])

    def test_a_loop_that_leaves_on_its_own_exits_nonzero(self):
        started = {**watchdog.status(), "running": True, "interval_seconds": 60}
        with mock.patch.object(watchdog, "start", return_value=started), \
                mock.patch.object(watchdog, "running", return_value=False), \
                mock.patch.object(watchdog, "stop", return_value={**started, "running": False}):
            code, docs = self.run_cli(["--interval", "60"])
        self.assertEqual(1, code, "a supervisor has to see that the thread is gone")
        self.assertFalse(docs[-1]["ok"])

    def test_help_lists_the_interval_bounds(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as caught:
            watchdog.main(["--help"])
        self.assertEqual(0, caught.exception.code)
        text = out.getvalue()
        self.assertIn(str(watchdog.MIN_INTERVAL_SECONDS), text)
        self.assertIn(str(watchdog.MAX_INTERVAL_SECONDS), text)
        self.assertIn("--once", text)


if __name__ == "__main__":
    unittest.main()
