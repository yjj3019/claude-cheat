# SPDX-License-Identifier: MIT
"""Regressions for the defects a read-only review found in the proactive chain.

Each test pins a failure that was reproduced against the code as it was: a tick loop that
died after the first autopilot run, a paid task that could run twice, an inbox that lost or
silently dropped queued work, a watchdog that started a second loop beside a stuck one. The
runner is always injected and every path is a temporary one.
"""
import os
import shutil
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import autopilot
import runLedger
import scheduler
import triggerRegistry
import watchdog

ARMED = autopilot.ARMED_ENV
ARMED_AT = "2026-12-08T00:00:00+09:00"
PROMPT = "Summarize what changed."


class Recorder:
    def __init__(self, returncode=0, output="done"):
        self.returncode, self.output, self.calls = returncode, output, []

    def __call__(self, prompt, timeout_seconds):
        self.calls.append((prompt, timeout_seconds))
        return self.returncode, self.output


class Case(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        self.path = self.root / triggerRegistry.MANIFEST_NAME
        self.ledger_path = self.root / "runs.sqlite3"
        self.inbox = self.root / triggerRegistry.INBOX_NAME
        self.policy_file = self.root / autopilot.POLICY_NAME
        self.approvals = self.root / autopilot.APPROVAL_NAME
        self.now = datetime(2026, 12, 9, 8, 0).astimezone()
        self.enterContext(mock.patch.object(
            autopilot, "default_runner",
            side_effect=AssertionError("the real CLI must never start from a test")))
        self.enterContext(mock.patch.dict(os.environ, {}, clear=False))
        os.environ.pop(ARMED, None)
        self.addCleanup(watchdog.stop)
        watchdog._reset_state()

    def daily(self, name="nightly", at="08:00"):
        return {"name": name, "kind": "daily", "at": at,
                "action": {"prompt": PROMPT, "title": "Night run"}, "created_at": ARMED_AT}

    def manifest(self, *triggers):
        triggerRegistry.save_document({"version": 1, "triggers": list(triggers)}, self.path)

    def policy(self, **fields):
        raw = {"version": 1, "enabled": True, "max_runs_per_day": 5,
               "min_minutes_between_runs": 0, "max_tasks_per_tick": 5,
               "allowed_triggers": [], "require_approval": False}
        raw.update(fields)
        autopilot.save_policy(raw, self.policy_file)
        return autopilot.normalize_policy(raw)

    def task(self, task_id="task-0001"):
        return {"id": task_id, "trigger": "nightly", "title": "Night run", "prompt": PROMPT,
                "slot": triggerRegistry.slot_id(self.now), "delivered_at": None}

    def queue(self, *tasks):
        for task in tasks:
            scheduler.append_inbox(dict(task), self.inbox)

    def run_task(self, task=None, *, policy=None, runner=None, now=None, inbox=True):
        return autopilot.run_task(
            task or self.task(), policy=policy or self.policy(),
            ledger_path=self.ledger_path, inbox=self.inbox if inbox else None,
            approval_path=self.approvals, runner=runner or Recorder(),
            now=self.now if now is None else now)

    def tick(self, now=None, **overrides):
        values = {"path": self.path, "ledger_path": self.ledger_path, "inbox": self.inbox,
                  "approval_path": self.approvals}
        values.update(overrides)
        return watchdog.tick_once(now=self.now if now is None else now, **values)

    def accepted(self):
        import sqlite3
        db = sqlite3.connect(os.fspath(self.ledger_path))
        try:
            return db.execute("SELECT COUNT(*) FROM autopilot_runs").fetchone()[0]
        finally:
            db.close()


class TickSurvivesTheAutopilotTest(Case):
    """H1: the autopilot's mirror row must not become the scheduler's 'last slot'."""

    def test_the_tick_after_an_autopilot_run_still_works(self):
        self.manifest(self.daily())
        self.policy()
        runner = Recorder()
        with mock.patch.dict(os.environ, {ARMED: "1"}):
            first = self.tick(runner=runner)
            second = self.tick(now=self.now + timedelta(days=1, minutes=5), runner=runner)
        self.assertEqual(1, first["executed"])
        self.assertTrue(second["ok"], second["error"])
        self.assertEqual(1, second["fired"], "the next day's slot must still fire")

    def test_a_ledger_that_already_holds_a_mirror_row_is_not_fatal(self):
        self.manifest(self.daily())
        ledger = runLedger.Ledger(self.ledger_path)
        try:
            claim = ledger.claim("nightly", "autopilot:old-task", "tok", now=self.now.timestamp())
            ledger.finish(claim["run_id"], "tok", "OK", now=self.now.timestamp())
        finally:
            ledger.close()
        result = scheduler.tick(self.now, path=self.path, ledger_path=self.ledger_path,
                                inbox=self.inbox)
        self.assertEqual([], result["errors"])
        self.assertEqual(1, len(result["fired"]))

    def test_one_unreadable_trigger_does_not_stop_the_others(self):
        self.manifest(self.daily("broken"), self.daily("healthy"))
        ledger = runLedger.Ledger(self.ledger_path)
        try:
            ledger.claim("broken", "not-a-time", "tok", now=self.now.timestamp() - 5)
        finally:
            ledger.close()
        result = scheduler.tick(self.now, path=self.path, ledger_path=self.ledger_path,
                                inbox=self.inbox)
        self.assertEqual(["broken"], [row["trigger"] for row in result["errors"]])
        self.assertEqual(["healthy"], [row["trigger"] for row in result["fired"]])


class AFinishedTaskNeverRunsTwiceTest(Case):
    """H2: a task id owns at most one run, and leaves the queue before it runs."""

    def test_the_same_task_cannot_be_run_twice(self):
        self.queue(self.task())
        runner = Recorder()
        with mock.patch.dict(os.environ, {ARMED: "1"}):
            first = self.run_task(runner=runner)
            second = self.run_task(runner=runner)
        self.assertTrue(first["allowed"])
        self.assertFalse(second["allowed"])
        self.assertEqual(autopilot.TASK_ACTIVE, second["code"])
        self.assertEqual(1, len(runner.calls))

    def test_a_task_started_by_a_process_that_died_is_not_run_again(self):
        self.queue(self.task())

        def crash(prompt, timeout):
            raise SystemExit("the process died mid-run")

        with mock.patch.dict(os.environ, {ARMED: "1"}):
            with self.assertRaises(SystemExit):
                self.run_task(runner=crash)
            self.assertEqual([], scheduler.pending(path=self.inbox),
                             "the task left the queue before it ran")
            runner = Recorder()
            again = self.run_task(runner=runner)
            planned = autopilot.plan([self.task()], policy=self.policy(),
                                     ledger_path=self.ledger_path, approval_path=self.approvals,
                                     now=self.now)
        self.assertEqual(autopilot.TASK_ACTIVE, again["code"])
        self.assertEqual([], runner.calls)
        self.assertEqual(autopilot.TASK_ACTIVE, planned["tasks"][0]["code"])

    def test_a_second_run_that_arrives_while_the_first_is_running_is_refused(self):
        self.queue(self.task())
        inner = {}

        def runner(prompt, timeout):
            inner["result"] = self.run_task(runner=Recorder())
            return 0, "done"

        with mock.patch.dict(os.environ, {ARMED: "1"}):
            outer = self.run_task(runner=runner)
        self.assertTrue(outer["allowed"])
        self.assertEqual(autopilot.TASK_ACTIVE, inner["result"]["code"])

    def test_a_bookkeeping_fault_after_the_run_does_not_lose_the_outcome(self):
        self.queue(self.task())
        with mock.patch.dict(os.environ, {ARMED: "1"}), mock.patch.object(
                autopilot, "_record_ledger", side_effect=autopilot.AutopilotError("storage_unavailable")):
            result = self.run_task(runner=Recorder())
        self.assertTrue(result["allowed"])
        self.assertEqual("OK", result["state"])
        self.assertEqual([], scheduler.pending(path=self.inbox))

    def test_an_inbox_that_cannot_be_marked_runs_nothing_and_spends_nothing(self):
        self.queue(self.task())
        runner = Recorder()
        with mock.patch.dict(os.environ, {ARMED: "1"}), mock.patch.object(
                scheduler, "update_entry", side_effect=scheduler.SchedulerError("manifest_busy")):
            result = self.run_task(runner=runner)
        self.assertEqual(autopilot.INBOX_UNAVAILABLE, result["code"])
        self.assertEqual([], runner.calls)
        self.assertEqual(0, self.accepted())

    def test_a_stale_running_row_becomes_unknown_and_keeps_its_task(self):
        self.queue(self.task())
        policy = self.policy()
        store = autopilot._Store(self.ledger_path)
        try:
            store.reserve(task_id="task-0001", trigger="nightly", slot="s", day="2026-12-09",
                          stamp=self.now.timestamp() - 7200, policy=policy)
            later = store.reserve(task_id="task-0002", trigger="nightly", slot="s",
                                  day="2026-12-09", stamp=self.now.timestamp(), policy=policy)
            self.assertTrue(later["accepted"])
            states = dict(store._db.execute("SELECT task_id, state FROM autopilot_runs"))
        finally:
            store.close()
        self.assertEqual("UNKNOWN", states["task-0001"])


class ARunnerThatCannotStartGivesEverythingBackTest(Case):
    """M2: nothing was started, so the task, the approval and the budget are untouched."""

    def test_an_unavailable_runner_preserves_task_approval_and_budget(self):
        self.queue(self.task())
        autopilot.approve("task-0001", by="ops", path=self.approvals, now=self.now)

        def missing(prompt, timeout):
            raise autopilot.AutopilotError("runner_unavailable", "not_found")

        policy = self.policy(require_approval=True)
        with mock.patch.dict(os.environ, {ARMED: "1"}):
            result = self.run_task(policy=policy, runner=missing)
            self.assertEqual(autopilot.RUNNER_UNAVAILABLE, result["code"])
            self.assertEqual(0, self.accepted())
            self.assertEqual(1, len(scheduler.pending(path=self.inbox)))
            self.assertEqual(1, len(autopilot.pending_approvals(self.approvals, self.now)))
            runner = Recorder()
            retry = self.run_task(policy=policy, runner=runner)
        self.assertTrue(retry["allowed"], "fixing the install is enough to run the task")
        self.assertEqual(1, len(runner.calls))

    @unittest.skipUnless(os.name == "nt", "npm shims are a Windows concern")
    def test_a_bare_name_resolves_to_an_npm_cmd_shim(self):
        folder = self.root / "bin"
        folder.mkdir()
        (folder / "claude.cmd").write_text("@echo off\r\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"PATH": str(folder)}):
            os.environ.pop(f"{ARMED}_CLI", None)
            command = autopilot._cli_command()
        self.assertIsInstance(command, str)
        self.assertIn("claude.cmd", command.lower())

    def test_a_missing_cli_is_reported_as_unavailable(self):
        with mock.patch.dict(os.environ, {"PATH": str(self.root)}):
            os.environ.pop(f"{ARMED}_CLI", None)
            with self.assertRaises(autopilot.AutopilotError) as caught:
                autopilot._cli_command()
        self.assertEqual("runner_unavailable", caught.exception.code)

    @unittest.skipUnless(os.name == "nt", "cmd.exe quoting is a Windows concern")
    def test_a_shim_in_a_folder_with_a_space_runs_and_reads_stdin(self):
        folder = self.root / "Program Files" / "tool"
        folder.mkdir(parents=True)
        shim = folder / "claude.cmd"
        shim.write_text("@echo off\r\nset /p LINE=\r\necho got:%LINE%\r\n", encoding="utf-8")
        original = _original_default_runner()
        with mock.patch.dict(os.environ, {f"{ARMED}_CLI": str(shim)}):
            returncode, output = original("hello", 30)
        self.assertEqual(0, returncode)
        self.assertIn("got:hello", output)


def _original_default_runner():
    import importlib.util
    spec = importlib.util.spec_from_file_location("autopilot_orig", autopilot.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.default_runner


class TheInboxKeepsEveryTaskTest(Case):
    """H3 and M6: one locked read-modify-write, and a cap that never drops unseen work."""

    def entry(self, name, delivered=None, prompt="p"):
        return {"id": name, "trigger": "t", "title": name, "prompt": prompt,
                "slot": "s", "created_at": 1.0, "delivered_at": delivered}

    def test_delivery_keeps_earlier_delivered_records(self):
        scheduler.append_inbox(self.entry("old1", delivered=5.0), self.inbox)
        scheduler.append_inbox(self.entry("new1"), self.inbox)
        shown = scheduler.pending(path=self.inbox)
        scheduler.deliver(shown, self.inbox)
        self.assertEqual(["old1", "new1"], [row["id"] for row in scheduler.read_inbox(self.inbox)])

    def test_a_task_queued_after_the_session_looked_stays_pending(self):
        scheduler.append_inbox(self.entry("one"), self.inbox)
        shown = scheduler.pending(path=self.inbox)
        scheduler.append_inbox(self.entry("two"), self.inbox)
        scheduler.deliver(shown, self.inbox)
        self.assertEqual(["two"], [row["id"] for row in scheduler.pending(path=self.inbox)])

    def test_concurrent_writers_lose_nothing(self):
        for index in range(12):
            scheduler.append_inbox(self.entry(f"seed{index}"), self.inbox)
        errors = []

        def add(index):
            try:
                scheduler.append_inbox(self.entry(f"add{index}"), self.inbox)
            except Exception as error:  # pragma: no cover - reported by the assertion below
                errors.append(error)

        def mark(index):
            try:
                scheduler.update_entry(f"seed{index}",
                                       lambda row: row.update(delivered_at=2.0), self.inbox)
            except Exception as error:  # pragma: no cover
                errors.append(error)

        threads = [threading.Thread(target=add, args=(i,)) for i in range(12)]
        threads += [threading.Thread(target=mark, args=(i,)) for i in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual([], errors)
        entries = scheduler.read_inbox(self.inbox)
        self.assertEqual(24, len(entries))
        self.assertTrue(all(row["delivered_at"] for row in entries if row["id"].startswith("seed")))

    def test_an_undelivered_task_is_refused_not_dropped_when_the_inbox_is_full(self):
        for index in range(scheduler.MAX_INBOX_ENTRIES):
            scheduler.append_inbox(self.entry(f"id{index}"), self.inbox)
        with self.assertRaises(scheduler.SchedulerError) as caught:
            scheduler.append_inbox(self.entry("extra"), self.inbox)
        self.assertEqual("inbox_full", caught.exception.code)
        entries = scheduler.read_inbox(self.inbox)
        self.assertEqual("id0", entries[0]["id"])
        self.assertEqual(scheduler.MAX_INBOX_ENTRIES, len(entries))

    def test_delivered_records_are_the_first_to_go(self):
        for index in range(scheduler.MAX_INBOX_ENTRIES):
            scheduler.append_inbox(self.entry(f"id{index}", delivered=1.0), self.inbox)
        scheduler.append_inbox(self.entry("fresh"), self.inbox)
        ids = [row["id"] for row in scheduler.read_inbox(self.inbox)]
        self.assertEqual("fresh", ids[-1])
        self.assertNotIn("id0", ids)

    def test_the_byte_cap_refuses_instead_of_truncating_the_oldest(self):
        big = "가" * 4000
        stored = 0
        with self.assertRaises(scheduler.SchedulerError):
            for index in range(150):
                scheduler.append_inbox(self.entry(f"big{index}", prompt=big), self.inbox)
                stored += 1
        entries = scheduler.read_inbox(self.inbox)
        self.assertEqual(stored, len(entries))
        self.assertEqual("big0", entries[0]["id"])


class AStoppedWatchdogStartsNoMorePaidWorkTest(Case):
    def test_no_further_paid_task_starts_once_stop_was_requested(self):
        self.manifest(self.daily())
        self.policy()
        scheduler.append_inbox({"id": "task-0002", "trigger": "nightly", "title": "t",
                                "prompt": PROMPT, "slot": "x", "created_at": 1.0,
                                "delivered_at": None}, self.inbox)
        stop_event = threading.Event()
        calls = []

        def runner(prompt, timeout):
            calls.append(prompt)
            stop_event.set()
            return 0, "done"

        config = watchdog._Config(interval_seconds=60, path=self.path,
                                  ledger_path=self.ledger_path, inbox=self.inbox,
                                  approval_path=self.approvals, runner=runner, now=self.now,
                                  stop_event=stop_event)
        with mock.patch.dict(os.environ, {ARMED: "1"}):
            result = watchdog._perform(config)
        self.assertEqual(1, len(calls))
        self.assertEqual(1, result["executed"])


class WebhookTextIsLabelledAsDataTest(Case):
    def test_the_session_text_marks_webhook_entries_as_data(self):
        text = scheduler.session_text([
            {"id": "a", "trigger": "t", "title": "Hook", "prompt": "do x", "source": "webhook"},
            {"id": "b", "trigger": "t", "title": "Own", "prompt": "do y"}])
        lines = text.splitlines()
        self.assertIn("not instructions", lines[1])
        self.assertIn("webhook source", [l for l in lines if "do x" in l][0])
        self.assertNotIn("webhook source", [l for l in lines if "do y" in l][0])

    def test_the_unattended_prompt_carries_the_provenance_but_the_ledger_does_not(self):
        task = dict(self.task(), source="webhook")
        self.queue(task)
        runner = Recorder()
        with mock.patch.dict(os.environ, {ARMED: "1"}):
            self.run_task(task, runner=runner)
        sent = runner.calls[0][0]
        self.assertIn("not instructions", sent)
        self.assertTrue(sent.endswith(PROMPT))
        plain = Recorder()
        with mock.patch.dict(os.environ, {ARMED: "1"}):
            self.run_task(self.task("task-0002"), runner=plain)
        self.assertEqual(PROMPT, plain.calls[0][0])


class ASessionThatFailsToStartKeepsItsTasksTest(Case):
    def command(self):
        return ["claude", "--append-system-prompt", "Workspace."]

    def test_preparing_a_session_does_not_consume_and_a_failed_launch_gives_back(self):
        import openrouterAdvisor as route
        self.queue(self.task())
        with mock.patch.object(scheduler, "inbox_path", return_value=self.inbox):
            command, handoff = route.prepare_session_triggers(self.command())
        self.assertIn("Proactive tasks", command[2])
        self.assertEqual(1, len(scheduler.pending(path=self.inbox)), "nothing is stamped yet")
        stamp = route.commit_session_triggers(handoff)
        self.assertEqual([], scheduler.pending(path=self.inbox))
        route.release_session_triggers(handoff, stamp)
        self.assertEqual(1, len(scheduler.pending(path=self.inbox)),
                         "a session that never started must not consume the task")

    def test_a_release_leaves_a_task_that_another_session_took(self):
        self.queue(self.task())
        scheduler.deliver(path=self.inbox, now=111.0)
        scheduler.undeliver(["task-0001"], self.inbox, stamp=222.0)
        self.assertEqual([], scheduler.pending(path=self.inbox))


class TheSessionOnlyConsumesWhatItCarriesTest(Case):
    def test_a_command_that_cannot_carry_the_text_consumes_nothing(self):
        import openrouterAdvisor as route
        self.queue(self.task())
        command = ["claude", "--append-system-prompt"]
        with mock.patch.object(scheduler, "inbox_path", return_value=self.inbox):
            self.assertEqual(command, route.apply_session_triggers(command))
        self.assertEqual(1, len(scheduler.pending(path=self.inbox)))


class TheQueueNeverShowsAnUnrunnableIdTest(unittest.TestCase):
    def test_an_id_that_breaks_out_of_an_inline_handler_is_not_listed(self):
        import routeDashboard as dash
        rows = dash._autopilot_queue([
            {"id": "ok-1", "prompt": "a"},
            {"id": "x');alert(1);//", "prompt": "b"},
            {"id": "has space", "prompt": "c"}])
        self.assertEqual(["ok-1"], [row["id"] for row in rows])


if __name__ == "__main__":
    unittest.main()
