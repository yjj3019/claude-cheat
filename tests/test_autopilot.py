"""Unattended execution: two gates, a durable budget, single-use approvals, one runner.

Every test pins a property the unattended path must not lose: nothing runs unless the policy
*and* the environment say so, the daily cap survives a crash and a race, an approval cannot
be replayed, and an outcome that may have happened is recorded as ``UNKNOWN`` instead of
being retried. Nothing here starts a real CLI: the runner is always injected, and the module's
default runner is patched to fail loudly if a test ever reaches it.
"""
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import autopilot
import runLedger
import triggerRegistry

ARMED = "OPENCLAUDE_AUTOPILOT"
DEFAULT_POLICY = object()


class Recorder:
    """An injected runner: records the call instead of paying for a CLI."""

    def __init__(self, returncode=0, output="done"):
        self.returncode, self.output, self.calls = returncode, output, []

    def __call__(self, prompt, timeout_seconds):
        self.calls.append((prompt, timeout_seconds))
        return self.returncode, self.output


class AutopilotCase(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        self.ledger_path = self.root / "runs.sqlite3"
        self.approvals = self.root / autopilot.APPROVAL_NAME
        self.policy_file = self.root / autopilot.POLICY_NAME
        self.inbox = self.root / triggerRegistry.INBOX_NAME
        # The clock is the fixed local instant every expectation is built from, so the same
        # assertions hold in any timezone (the suite also runs under TZ=UTC).
        self.now = datetime(2026, 12, 9, 8, 0).astimezone()
        # A test that reaches the real runner must fail, not spend tokens.
        self.enterContext(mock.patch.object(
            autopilot, "default_runner",
            side_effect=AssertionError("the real CLI must never start from a test")))
        self.enterContext(mock.patch.dict(os.environ, {}, clear=False))
        os.environ.pop(ARMED, None)

    # -- helpers -----------------------------------------------------------
    def arm(self, value="1"):
        os.environ[ARMED] = value

    def at(self, hour, minute=0, day=9):
        return datetime(2026, 12, day, hour, minute).astimezone()

    def policy(self, **fields):
        """An enabled policy that is otherwise permissive, so one limit is under test."""
        raw = {"version": 1, "enabled": True, "max_runs_per_day": 5,
               "min_minutes_between_runs": 0, "max_tasks_per_tick": 5,
               "allowed_triggers": [], "require_approval": False}
        raw.update(fields)
        return autopilot.normalize_policy(raw)

    def task(self, task_id="task-0001", trigger="nightly", prompt="Summarize what changed."):
        return {"id": task_id, "trigger": trigger, "title": "Night run", "prompt": prompt,
                "slot": triggerRegistry.slot_id(self.at(2, 30)), "delivered_at": None}

    def run_task(self, task=None, *, policy=DEFAULT_POLICY, runner=None, now=None, inbox=None,
                 approval_path="stored"):
        """Run one task; ``policy=None`` means *no policy file*, not *the default one*."""
        chosen = self.policy() if policy is DEFAULT_POLICY else policy
        return autopilot.run_task(
            task if task is not None else self.task(),
            policy=chosen,
            ledger_path=self.ledger_path,
            inbox=self.inbox if inbox is True else inbox,
            approval_path=self.approvals if approval_path == "stored" else approval_path,
            runner=runner if runner is not None else Recorder(),
            now=self.now if now is None else now)

    def plan(self, tasks, *, policy=DEFAULT_POLICY, now=None, approval_path="stored"):
        return autopilot.plan(
            tasks, policy=self.policy() if policy is DEFAULT_POLICY else policy,
            ledger_path=self.ledger_path,
            approval_path=self.approvals if approval_path == "stored" else approval_path,
            now=self.now if now is None else now)

    def status(self, *, policy=DEFAULT_POLICY, now=None):
        return autopilot.status(
            policy=self.policy() if policy is DEFAULT_POLICY else policy,
            ledger_path=self.ledger_path, approval_path=self.approvals,
            now=self.now if now is None else now)

    def accepted(self, now=None):
        """The durable count for the local day, read straight from SQLite."""
        day = (self.now if now is None else now).strftime("%Y-%m-%d")
        db = sqlite3.connect(os.fspath(self.ledger_path), timeout=5)
        try:
            return db.execute("SELECT COUNT(*) FROM autopilot_runs WHERE day=?",
                              (day,)).fetchone()[0]
        finally:
            db.close()

    def states(self):
        ledger = runLedger.Ledger(self.ledger_path)
        try:
            return ledger.counts(), ledger.history()
        finally:
            ledger.close()


class PolicyTest(AutopilotCase):
    def test_the_default_policy_is_off_and_spends_nothing(self):
        policy = autopilot.normalize_policy({"version": 1})
        self.assertFalse(policy["enabled"])
        self.assertEqual(0, policy["max_runs_per_day"])
        self.assertEqual(60, policy["min_minutes_between_runs"])
        self.assertEqual(1, policy["max_tasks_per_tick"])
        self.assertEqual(600, policy["timeout_seconds"])
        self.assertEqual(20000, policy["max_output_chars"])
        self.assertEqual([], policy["allowed_triggers"])
        self.assertTrue(policy["require_approval"])

    def test_an_unknown_key_is_refused_so_a_typo_cannot_widen_a_limit(self):
        with self.assertRaises(autopilot.AutopilotError) as caught:
            autopilot.normalize_policy({"version": 1, "enable": True})
        self.assertEqual("policy_invalid", caught.exception.code)
        self.assertEqual("enable_unknown", caught.exception.detail)

    def test_the_version_must_be_exactly_one(self):
        for version in (2, 0, True, None, "1"):
            with self.subTest(version=version):
                with self.assertRaises(autopilot.AutopilotError) as caught:
                    autopilot.normalize_policy({"version": version})
                self.assertEqual("version", caught.exception.detail)

    def test_a_bounded_integer_is_refused_outside_its_range(self):
        cases = {"max_runs_per_day": 51, "min_minutes_between_runs": 1441,
                 "max_tasks_per_tick": 0, "timeout_seconds": 29, "max_output_chars": 1000000}
        for key, value in cases.items():
            with self.subTest(key=key):
                with self.assertRaises(autopilot.AutopilotError) as caught:
                    autopilot.normalize_policy({"version": 1, key: value})
                self.assertEqual(f"{key}_range", caught.exception.detail)

    def test_a_boolean_is_not_an_integer(self):
        with self.assertRaises(autopilot.AutopilotError) as caught:
            autopilot.normalize_policy({"version": 1, "max_runs_per_day": True})
        self.assertEqual("max_runs_per_day_type", caught.exception.detail)
        with self.assertRaises(autopilot.AutopilotError) as caught:
            autopilot.normalize_policy({"version": 1, "max_runs_per_day": 2.5})
        self.assertEqual("max_runs_per_day_type", caught.exception.detail)

    def test_a_flag_needs_a_boolean(self):
        with self.assertRaises(autopilot.AutopilotError) as caught:
            autopilot.normalize_policy({"version": 1, "enabled": "yes"})
        self.assertEqual("enabled_type", caught.exception.detail)

    def test_allowed_triggers_is_a_list_of_known_names(self):
        policy = autopilot.normalize_policy({"version": 1, "allowed_triggers": ["nightly"]})
        self.assertEqual(["nightly"], policy["allowed_triggers"])
        for names, detail in (("nightly", "allowed_triggers_type"),
                              ([1], "allowed_triggers_item"),
                              (["Nightly Job"], "allowed_triggers_item"),
                              (["nightly", "nightly"], "allowed_triggers_duplicate")):
            with self.subTest(names=names):
                with self.assertRaises(autopilot.AutopilotError) as caught:
                    autopilot.normalize_policy({"version": 1, "allowed_triggers": names})
                self.assertEqual(detail, caught.exception.detail)

    def test_the_policy_file_round_trips(self):
        policy = self.policy(max_runs_per_day=3, allowed_triggers=["nightly"], require_approval=True)
        autopilot.save_policy(policy, self.policy_file)
        text = self.policy_file.read_text(encoding="utf-8")
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(json.loads(text), policy)
        self.assertEqual(policy, autopilot.load_policy(self.policy_file))

    def test_a_missing_policy_file_is_disabled_not_broken(self):
        self.assertIsNone(autopilot.load_policy(self.policy_file))

    def test_a_broken_policy_file_is_refused(self):
        self.policy_file.write_text('{"version": 1, "bogus": 1}', encoding="utf-8")
        with self.assertRaises(autopilot.AutopilotError) as caught:
            autopilot.load_policy(self.policy_file)
        self.assertEqual("bogus_unknown", caught.exception.detail)

    def test_an_edit_under_the_lock_keeps_the_file_intact(self):
        with autopilot.exclusive(self.policy_file):
            autopilot.save_policy(self.policy(), self.policy_file)
        self.assertTrue(autopilot.load_policy(self.policy_file)["enabled"])


class GateTest(AutopilotCase):
    def test_an_absent_policy_refuses_everything(self):
        self.arm()
        runner = Recorder()
        result = self.run_task(policy=None, runner=runner)
        self.assertEqual(autopilot.DISABLED, result["code"])
        self.assertFalse(result["allowed"])
        self.assertEqual([], runner.calls)
        self.assertEqual(0, self.accepted())

    def test_an_enabled_policy_without_the_arm_variable_refuses(self):
        runner = Recorder()
        result = self.run_task(runner=runner)
        self.assertEqual(autopilot.NOT_ARMED, result["code"])
        self.assertEqual([], runner.calls)
        self.assertEqual(0, self.accepted())

    def test_the_arm_variable_alone_does_not_enable_the_policy(self):
        self.arm()
        result = self.run_task(policy=autopilot.normalize_policy({"version": 1, "enabled": False}))
        self.assertEqual(autopilot.DISABLED, result["code"])

    def test_the_arm_variable_must_be_exactly_one(self):
        for value in ("true", "yes", "01", "", " 1"):
            with self.subTest(value=value):
                self.arm(value)
                self.assertEqual(autopilot.NOT_ARMED, self.run_task()["code"])
        self.arm()
        self.assertTrue(self.run_task()["allowed"])

    def test_an_unlisted_trigger_is_refused(self):
        self.arm()
        policy = self.policy(allowed_triggers=["nightly"])
        refused = self.run_task(self.task("task-0002", trigger="hourly"), policy=policy)
        self.assertEqual(autopilot.TRIGGER_NOT_ALLOWED, refused["code"])
        allowed = self.run_task(policy=policy)
        self.assertTrue(allowed["allowed"])
        self.assertEqual("OK", allowed["state"])

    def test_an_armed_run_is_allowed_only_with_both_gates_open(self):
        self.arm()
        self.assertTrue(autopilot.armed())
        self.assertFalse(autopilot.armed({}))
        self.assertTrue(autopilot.armed({ARMED: "1"}))


class BudgetTest(AutopilotCase):
    def test_the_daily_cap_stops_the_next_run(self):
        self.arm()
        policy = self.policy(max_runs_per_day=2)
        first = self.run_task(self.task("task-0001"), policy=policy)
        second = self.run_task(self.task("task-0002"), policy=policy)
        third = self.run_task(self.task("task-0003"), policy=policy)
        self.assertEqual(["OK", "OK"], [first["state"], second["state"]])
        self.assertEqual(autopilot.BUDGET_EXHAUSTED, third["code"])
        self.assertEqual(2, self.accepted())
        payload = self.status(policy=policy)
        self.assertEqual(2, payload["used_today"])
        self.assertEqual(0, payload["remaining_today"])
        # The next allowance is the next local midnight, built here from the injected clock.
        midnight = (self.now + timedelta(days=1)).replace(hour=0, minute=0, second=0,
                                                         microsecond=0)
        self.assertAlmostEqual(midnight.timestamp(),
                               datetime.fromisoformat(payload["next_earliest"]).timestamp())

    def test_a_zero_cap_allows_nothing(self):
        self.arm()
        self.assertEqual(autopilot.BUDGET_EXHAUSTED,
                         self.run_task(policy=self.policy(max_runs_per_day=0))["code"])

    def test_the_interval_is_measured_from_the_newest_run(self):
        self.arm()
        policy = self.policy(min_minutes_between_runs=60)
        self.assertEqual("OK", self.run_task(self.task("task-0001"), policy=policy,
                                             now=self.at(7, 0))["state"])
        self.assertEqual("OK", self.run_task(self.task("task-0002"), policy=policy,
                                             now=self.at(8, 0))["state"])
        # 08:30 is inside 60 minutes of the *newest* run, not of the 07:00 one.
        self.assertEqual(autopilot.TOO_SOON, self.run_task(self.task("task-0003"), policy=policy,
                                                           now=self.at(8, 30))["code"])
        self.assertEqual(2, self.accepted())
        self.assertEqual("OK", self.run_task(self.task("task-0004"), policy=policy,
                                             now=self.at(9, 0))["state"])
        self.assertEqual(3, self.accepted())

    def test_a_crashed_run_still_spends_its_slot(self):
        self.arm()
        policy = self.policy(max_runs_per_day=1)

        def crash(prompt, timeout_seconds):
            raise SystemExit("the process died mid-run")

        with self.assertRaises(SystemExit):
            self.run_task(policy=policy, runner=crash)
        # The reservation is durable even though the process never finished the run.
        self.assertEqual(1, self.accepted())
        self.assertEqual(autopilot.BUDGET_EXHAUSTED, self.run_task(policy=policy)["code"])


class ApprovalTest(AutopilotCase):
    def test_an_approval_is_required_when_the_policy_says_so(self):
        self.arm()
        runner = Recorder()
        policy = self.policy(require_approval=True)
        self.assertEqual(autopilot.APPROVAL_REQUIRED, self.run_task(policy=policy,
                                                                    runner=runner)["code"])
        self.assertEqual([], runner.calls)
        self.assertEqual(0, self.accepted())

    def test_an_approval_is_single_use(self):
        self.arm()
        runner = Recorder()
        policy = self.policy(require_approval=True)
        autopilot.approve("task-0001", by="ops", path=self.approvals, now=self.now)
        self.assertEqual("OK", self.run_task(policy=policy, runner=runner)["state"])
        self.assertEqual(1, len(runner.calls))
        # Replaying the task cannot reuse the approval it already spent.
        again = self.run_task(policy=policy, runner=runner)
        self.assertEqual(autopilot.APPROVAL_STALE, again["code"])
        self.assertEqual(1, len(runner.calls))
        self.assertEqual(1, self.accepted())

    def test_revoke_removes_the_approval(self):
        self.arm()
        policy = self.policy(require_approval=True)
        autopilot.approve("task-0001", by="ops", path=self.approvals, now=self.now)
        self.assertTrue(autopilot.revoke("task-0001", path=self.approvals))
        self.assertFalse(autopilot.revoke("task-0001", path=self.approvals))
        self.assertEqual(autopilot.APPROVAL_REQUIRED, self.run_task(policy=policy)["code"])

    def test_an_expired_approval_is_stale(self):
        self.arm()
        policy = self.policy(require_approval=True)
        autopilot.approve("task-0001", by="ops", path=self.approvals, now=self.at(8, 0),
                          minutes=30)
        later = self.at(8, 31)
        self.assertEqual(autopilot.APPROVAL_STALE,
                         self.run_task(policy=policy, now=later)["code"])
        self.assertEqual([], autopilot.pending_approvals(self.approvals, later))
        self.assertEqual(1, len(autopilot.pending_approvals(self.approvals, self.at(8, 0))))

    def test_an_approval_only_covers_its_own_task(self):
        self.arm()
        policy = self.policy(require_approval=True)
        autopilot.approve("task-0002", by="ops", path=self.approvals, now=self.now)
        self.assertEqual(autopilot.APPROVAL_REQUIRED,
                         self.run_task(self.task("task-0001"), policy=policy)["code"])
        self.assertEqual("OK", self.run_task(self.task("task-0002"), policy=policy)["state"])

    def test_approve_refuses_a_bad_task_or_an_anonymous_operator(self):
        for task_id, by, detail in (("bad id", "ops", "task_id"), ("", "ops", "task_id"),
                                    ("task-0001", "  ", "by_empty"),
                                    ("task-0001", "x" * (autopilot.MAX_OPERATOR + 1), "by_invalid")):
            with self.subTest(task_id=task_id, by=by):
                with self.assertRaises(autopilot.AutopilotError) as caught:
                    autopilot.approve(task_id, by=by, path=self.approvals, now=self.now)
                self.assertEqual("approval_invalid", caught.exception.code)
                self.assertEqual(detail, caught.exception.detail)

    def test_an_approval_outside_its_window_is_refused(self):
        for minutes in (0, -1, autopilot.MAX_APPROVAL_MINUTES + 1, True):
            with self.subTest(minutes=minutes):
                with self.assertRaises(autopilot.AutopilotError):
                    autopilot.approve("task-0001", by="ops", path=self.approvals,
                                      now=self.now, minutes=minutes)


class ExecutionTest(AutopilotCase):
    def test_a_successful_run_records_ok(self):
        self.arm()
        runner = Recorder(0, "summary text")
        result = self.run_task(runner=runner)
        self.assertTrue(result["allowed"])
        self.assertTrue(result["ok"])
        self.assertIsNone(result["code"])
        self.assertEqual("OK", result["state"])
        self.assertEqual("summary text", result["output"])
        self.assertFalse(result["truncated"])
        self.assertEqual([("Summarize what changed.", 600)], runner.calls)
        counts, history = self.states()
        self.assertEqual(1, counts["OK"])
        self.assertEqual("nightly", history[0]["trigger"])
        self.assertIsNone(history[0]["reason"])
        self.assertEqual(result["ledger_run_id"], history[0]["run_id"])

    def test_a_nonzero_exit_records_failed(self):
        self.arm()
        result = self.run_task(runner=Recorder(2, "boom"))
        self.assertFalse(result["ok"])
        self.assertEqual("FAILED", result["state"])
        self.assertEqual(autopilot.FAILED, result["code"])
        self.assertEqual("boom", result["output"])
        counts, history = self.states()
        self.assertEqual(1, counts["FAILED"])
        self.assertEqual(autopilot.FAILED, history[0]["reason"])

    def test_a_timeout_is_unknown_and_is_not_retried(self):
        self.arm()
        runner = Recorder(None, "")
        policy = self.policy(require_approval=True)
        autopilot.approve("task-0001", by="ops", path=self.approvals, now=self.now)
        result = self.run_task(policy=policy, runner=runner)
        self.assertEqual("UNKNOWN", result["state"])
        self.assertEqual(autopilot.TIMEOUT, result["code"])
        counts, _ = self.states()
        self.assertEqual(1, counts["UNKNOWN"])
        # A run that may have happened is never replayed: the slot stays spent, the approval
        # is gone, and a plan says so without touching the runner.
        self.assertEqual(1, self.accepted())
        planned = self.plan([self.task()], policy=policy)
        self.assertFalse(planned["tasks"][0]["allowed"])
        self.assertEqual(autopilot.TASK_ACTIVE, planned["tasks"][0]["code"],
                         "a task that already owns a run row is refused by name")
        refused = self.run_task(policy=policy, runner=runner)
        self.assertFalse(refused["allowed"])
        self.assertEqual(1, len(runner.calls))
        after, _ = self.states()
        self.assertEqual(1, after["UNKNOWN"])
        self.assertEqual(0, after["OK"] + after["FAILED"])
        self.assertEqual(1, self.accepted())

    def test_the_output_is_truncated_not_refused(self):
        self.arm()
        policy = self.policy(max_output_chars=1000)
        result = self.run_task(policy=policy, runner=Recorder(0, "x" * 5000))
        self.assertEqual("OK", result["state"])
        self.assertIsNone(result["code"])
        self.assertTrue(result["truncated"])
        self.assertEqual(1000, len(result["output"]))

    def test_the_runner_receives_the_policy_timeout(self):
        self.arm()
        runner = Recorder()
        self.run_task(policy=self.policy(timeout_seconds=120), runner=runner)
        self.assertEqual(120, runner.calls[0][1])

    def test_a_scrambled_runner_result_is_an_error_not_a_state(self):
        self.arm()
        with self.assertRaises(autopilot.AutopilotError) as caught:
            self.run_task(runner=lambda prompt, timeout: "not a pair")
        self.assertEqual("runner_invalid", caught.exception.code)

    def test_a_runner_that_cannot_start_is_recorded_as_failed(self):
        self.arm()

        def missing(prompt, timeout_seconds):
            raise FileNotFoundError("claude")

        result = self.run_task(runner=missing)
        self.assertEqual("FAILED", result["state"])
        self.assertEqual(autopilot.FAILED, result["code"])
        self.assertIsNone(result["returncode"])
        self.assertEqual("", result["output"])
        self.assertEqual(1, self.accepted())

    def test_the_queued_task_is_consumed_so_a_session_does_not_replay_it(self):
        self.arm()
        entries = [self.task("task-0001"), self.task("task-0002")]
        self.inbox.write_text("".join(json.dumps(entry) + "\n" for entry in entries),
                              encoding="utf-8")
        result = self.run_task(self.task("task-0001"), inbox=True)
        self.assertEqual("marked", result["inbox"])
        stored = [json.loads(line) for line in self.inbox.read_text(encoding="utf-8").splitlines()]
        self.assertEqual("OK", stored[0]["autopilot_state"])
        self.assertAlmostEqual(self.now.timestamp(),
                               datetime.fromisoformat(result["at"]).timestamp())
        self.assertAlmostEqual(self.now.timestamp(), stored[0]["delivered_at"])
        self.assertIsNone(stored[1]["delivered_at"])

    def test_a_missing_inbox_is_reported_not_fatal(self):
        self.arm()
        self.assertEqual("missing", self.run_task(inbox=True)["inbox"])


class PlanTest(AutopilotCase):
    def test_plan_reports_each_task_and_executes_nothing(self):
        self.arm()
        tasks = [self.task("task-0001"), self.task("task-0002", trigger="hourly")]
        payload = self.plan(tasks, policy=self.policy(allowed_triggers=["nightly"]))
        self.assertEqual([True, False], [row["allowed"] for row in payload["tasks"]])
        self.assertEqual([None, autopilot.TRIGGER_NOT_ALLOWED],
                         [row["code"] for row in payload["tasks"]])
        self.assertEqual(1, payload["allowed"])
        self.assertEqual(1, payload["refused"])
        self.assertEqual(0, self.accepted())

    def test_plan_simulates_the_budget_in_order(self):
        self.arm()
        tasks = [self.task("task-0001"), self.task("task-0002"), self.task("task-0003")]
        payload = self.plan(tasks, policy=self.policy(max_runs_per_day=1))
        self.assertEqual([True, False, False], [row["allowed"] for row in payload["tasks"]])
        self.assertEqual(autopilot.BUDGET_EXHAUSTED, payload["tasks"][1]["code"])

    def test_plan_applies_the_interval_after_an_allowed_run(self):
        self.arm()
        tasks = [self.task("task-0001"), self.task("task-0002")]
        payload = self.plan(tasks, policy=self.policy(min_minutes_between_runs=60))
        self.assertEqual(autopilot.TOO_SOON, payload["tasks"][1]["code"])

    def test_plan_applies_the_tasks_per_tick_cap(self):
        self.arm()
        tasks = [self.task(f"task-000{index}") for index in range(1, 4)]
        payload = self.plan(tasks, policy=self.policy(max_tasks_per_tick=2))
        self.assertEqual([True, True, False], [row["allowed"] for row in payload["tasks"]])
        self.assertEqual("max_tasks_per_tick", payload["tasks"][2]["detail"])

    def test_plan_never_calls_the_runner(self):
        self.arm()
        # The patched default runner would raise, so reaching it fails the test.
        payload = self.plan([self.task()])
        self.assertEqual(1, payload["allowed"])
        self.assertEqual(0, self.accepted())


class StatusTest(AutopilotCase):
    def test_status_reports_budget_and_the_last_run(self):
        self.arm()
        policy = self.policy(min_minutes_between_runs=60)
        self.run_task(policy=policy,
                      runner=Recorder(0, "a secret-looking body: sk-not-a-real-key"))
        payload = self.status(policy=policy)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["enabled"])
        self.assertTrue(payload["armed"])
        self.assertEqual(1, payload["used_today"])
        self.assertEqual(4, payload["remaining_today"])
        self.assertEqual("OK", payload["last_run"]["state"])
        self.assertEqual("task-0001", payload["last_run"]["task_id"])
        self.assertEqual("nightly", payload["last_run"]["trigger"])
        self.assertAlmostEqual((self.now + timedelta(minutes=60)).timestamp(),
                               datetime.fromisoformat(payload["next_earliest"]).timestamp())
        # The payload is JSON-safe and carries no output text and no environment value.
        text = json.dumps(payload)
        self.assertNotIn("sk-not-a-real-key", text)
        self.assertNotIn(ARMED, text)

    def test_status_without_a_policy_is_disabled(self):
        payload = self.status(policy=None)
        self.assertFalse(payload["enabled"])
        self.assertEqual(0, payload["used_today"])
        self.assertIsNone(payload["next_earliest"])
        self.assertIsNone(payload["last_run"])
        self.assertEqual(0, payload["pending_approvals"])

    def test_status_counts_pending_approvals(self):
        autopilot.approve("task-0001", by="ops", path=self.approvals, now=self.now)
        self.assertEqual(1, self.status()["pending_approvals"])

    def test_status_never_calls_the_runner(self):
        # The patched default runner would raise, so reaching it fails the test.
        payload = self.status()
        self.assertTrue(payload["ok"])
        self.assertIsNone(payload["last_run"])


class ConcurrencyTest(AutopilotCase):
    def test_concurrent_approvals_and_runs_cannot_exceed_the_daily_cap(self):
        self.arm()
        policy = self.policy(max_runs_per_day=2, min_minutes_between_runs=0,
                             max_tasks_per_tick=5, require_approval=True)
        tasks = [self.task(f"task-000{index}") for index in range(1, 7)]
        for entry in tasks[:3]:
            autopilot.approve(entry["id"], by="ops", path=self.approvals, now=self.now)
        calls, failures = [], []
        lock = threading.Lock()

        def runner(prompt, timeout_seconds):
            with lock:
                calls.append(prompt)
            return 0, "ran"

        barrier = threading.Barrier(len(tasks) + 1)
        results = []

        def run(entry):
            try:
                barrier.wait(20)
                results.append(self.run_task(entry, policy=policy, runner=runner))
            except Exception as error:  # pragma: no cover - reported below
                failures.append(error)

        def approve_rest():
            try:
                barrier.wait(20)
                for entry in tasks[3:]:
                    autopilot.approve(entry["id"], by="ops", path=self.approvals, now=self.now)
            except Exception as error:  # pragma: no cover - reported below
                failures.append(error)

        threads = [threading.Thread(target=run, args=(entry,)) for entry in tasks]
        threads.append(threading.Thread(target=approve_rest))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual([], failures)
        self.assertEqual(len(tasks), len(results))
        self.assertEqual(2, self.accepted(), "the durable count is the cap, not the loser count")
        self.assertEqual(2, len(calls), "the cap holds for the runner too, not just for the row")
        self.assertEqual(2, sum(1 for row in results if row["allowed"]))
        for row in results:
            if not row["allowed"]:
                self.assertIn(row["code"], (autopilot.BUDGET_EXHAUSTED,
                                            autopilot.APPROVAL_REQUIRED,
                                            autopilot.APPROVAL_STALE))


if __name__ == "__main__":
    unittest.main()
