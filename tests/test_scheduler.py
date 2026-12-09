"""The tick loop: one slot fires once, a task reaches the next session, and nothing is lost.

These tests run the real SQLite ledger and a temporary inbox, so what they prove is the
behaviour of a crash-prone loop rather than a mock's opinion of it.
"""
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import runLedger
import scheduler
import triggerRegistry

# Every trigger here is armed the day before the tick, which is what makes "today 08:00" a
# due slot. A trigger armed after a slot has passed is covered by its own test.
ARMED = "2026-12-08T00:00:00+09:00"


def manifest(*triggers, path):
    triggerRegistry.save_document({"version": 1, "triggers": list(triggers)}, path)
    return path


def daily(name="nightly", at="02:30", **fields):
    entry = {"name": name, "kind": "daily", "at": at,
             "action": {"prompt": "Summarize what changed.", "title": "Night run"},
             "created_at": ARMED}
    entry.update(fields)
    return entry


def interval(name="poll", every_minutes=30, **fields):
    entry = {"name": name, "kind": "interval", "every_minutes": every_minutes,
             "action": {"prompt": "Check the queue."}, "created_at": ARMED}
    entry.update(fields)
    return entry


class SchedulerTest(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        self.path = self.root / triggerRegistry.MANIFEST_NAME
        self.ledger_path = self.root / "runs.sqlite3"
        self.inbox = self.root / triggerRegistry.INBOX_NAME

    def at(self, hour, minute=0, day=9):
        return datetime(2026, 12, day, hour, minute).astimezone()

    def tick(self, moment, **kwargs):
        return scheduler.tick(moment, path=self.path, ledger_path=self.ledger_path,
                              inbox=self.inbox, **kwargs)

    def test_a_due_slot_records_a_run_and_queues_the_task(self):
        manifest(daily(at="08:00"), path=self.path)
        # Armed the day before, so this tick may catch up, and it must pick the newest
        # missed slot rather than replaying yesterday's too.
        result = self.tick(self.at(8, 0) + timedelta(minutes=1))
        self.assertEqual(len(result["fired"]), 1)
        self.assertEqual(result["fired"][0]["slot"], triggerRegistry.slot_id(self.at(8, 0)))
        self.assertEqual(result["fired"][0]["state"], "OK")
        entries = scheduler.read_inbox(self.inbox)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["trigger"], "nightly")
        self.assertEqual(entries[0]["title"], "Night run")
        self.assertIsNone(entries[0]["delivered_at"])
        ledger = runLedger.Ledger(self.ledger_path)
        try:
            self.assertEqual(ledger.counts()["OK"], 1)
            self.assertEqual(ledger.history()[0]["state"], "OK")
        finally:
            ledger.close()

    def test_a_tick_before_the_slot_does_not_fire(self):
        manifest(daily(at="08:00", created_at="2026-12-09T07:00:00+09:00"), path=self.path)
        self.assertEqual([], self.tick(self.at(7, 59))["fired"])

    def test_the_same_slot_never_fires_twice(self):
        manifest(daily(at="08:00"), path=self.path)
        moment = self.at(8, 5)
        first = self.tick(moment)
        second = self.tick(moment)
        self.assertEqual(len(first["fired"]), 1)
        self.assertEqual([], second["fired"])
        self.assertEqual(1, len(scheduler.read_inbox(self.inbox)))

    def test_a_second_scheduler_cannot_fire_the_claimed_slot(self):
        manifest(daily(at="08:00"), path=self.path)
        moment = self.at(8, 5)
        ledger = runLedger.Ledger(self.ledger_path)
        try:
            self.tick(moment, ledger=ledger)
            # The other process already advanced the run, so its own tick sees no new slot.
            again = self.tick(moment, ledger=ledger)
        finally:
            ledger.close()
        self.assertEqual([], again["fired"])
        self.assertEqual(1, len(scheduler.read_inbox(self.inbox)))

    def test_a_trigger_without_history_waits_for_its_next_slot(self):
        manifest(daily(at="08:00", created_at=self.at(9, 0).isoformat()), path=self.path)
        result = self.tick(self.at(9, 0))
        self.assertEqual([], result["fired"], "a trigger armed after the slot must not fire it")

    def test_a_missed_slot_is_caught_up_once(self):
        manifest(interval(every_minutes=60), path=self.path)
        ledger = runLedger.Ledger(self.ledger_path)
        try:
            ledger.claim("poll", "2026-12-08T09:00:00+09:00", "seed")
            ledger.finish(ledger.history()[0]["run_id"], "seed", "OK")
        finally:
            ledger.close()
        result = self.tick(self.at(12, 0))
        self.assertEqual(1, len(result["fired"]),
                         "a long absence must produce one run, not a burst")
        self.assertEqual(1, len(scheduler.read_inbox(self.inbox)))

    def test_a_disabled_trigger_is_not_ticked(self):
        manifest(daily(at="08:00", enabled=False), path=self.path)
        self.assertEqual([], self.tick(self.at(8, 5))["fired"])
        self.assertEqual([], scheduler.read_inbox(self.inbox))

    def test_an_empty_manifest_is_not_an_error(self):
        self.assertEqual([], self.tick(self.at(8, 5))["fired"])

    def test_a_broken_manifest_is_reported_not_raised(self):
        self.path.write_text('{"version": 7}', encoding="utf-8")
        with self.assertRaises(triggerRegistry.TriggerError):
            self.tick(self.at(8, 5))

    def test_an_expired_claim_is_swept_to_unknown(self):
        manifest(daily(at="08:00"), path=self.path)
        ledger = runLedger.Ledger(self.ledger_path)
        try:
            ledger.claim("nightly", "2026-12-09T02:30:00+09:00", "crashed",
                         now=self.at(2, 30).timestamp())
            result = self.tick(self.at(9, 0), ledger=ledger)
            self.assertEqual(1, len(result["recovered"]))
            crashed = next(row for row in ledger.history() if row["claim_id"] == "crashed")
            self.assertEqual("UNKNOWN", crashed["state"])
        finally:
            ledger.close()
        slots = [entry["slot"] for entry in scheduler.read_inbox(self.inbox)]
        self.assertNotIn(triggerRegistry.slot_id(self.at(2, 30)), slots,
                         "a run whose outcome is unknown must not also queue a task")

    def test_a_task_reaches_the_next_session_once(self):
        manifest(daily(at="08:00"), path=self.path)
        self.tick(self.at(8, 5))
        entries = scheduler.read_inbox(self.inbox)
        delivered = scheduler.deliver(entries, self.inbox)
        self.assertEqual(1, len(delivered))
        self.assertIsNone(scheduler.deliver(path=self.inbox) or None)
        self.assertEqual([], scheduler.deliver(path=self.inbox))
        self.assertEqual(1, len(scheduler.read_inbox(self.inbox)),
                         "delivery marks the task, it does not delete the record")

    def test_the_session_text_names_the_trigger_and_the_prompt(self):
        manifest(daily(at="08:00"), path=self.path)
        self.tick(self.at(8, 5))
        text = scheduler.session_text(scheduler.pending(path=self.inbox))
        self.assertIn("Proactive tasks", text)
        self.assertIn("[nightly] Night run", text)
        self.assertIn("Summarize what changed.", text)

    def test_no_pending_task_means_no_text(self):
        self.assertEqual("", scheduler.session_text([]))

    def test_the_status_payload_lists_schedules_counts_and_the_queue(self):
        manifest(daily(at="08:00"), path=self.path)
        self.tick(self.at(8, 5))
        payload = scheduler.status(self.at(9, 0), path=self.path,
                                   ledger_path=self.ledger_path, inbox=self.inbox)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["counts"]["OK"], 1)
        self.assertEqual(payload["pending"], 1)
        self.assertEqual(payload["triggers"][0]["schedule"], "daily at 08:00")
        self.assertEqual(len(payload["runs"]), 1)

    def test_a_corrupt_inbox_line_is_skipped(self):
        self.inbox.write_text('{"id": "a", "trigger": "x", "prompt": "p"}\nnot json\n',
                              encoding="utf-8")
        entries = scheduler.read_inbox(self.inbox)
        self.assertEqual([entry["id"] for entry in entries], ["a"])

    def test_a_missing_inbox_is_empty(self):
        self.assertEqual([], scheduler.read_inbox(self.inbox))
        self.assertEqual([], scheduler.pending(path=self.inbox))


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.inbox = Path(self.temp) / triggerRegistry.INBOX_NAME

    def test_delivery_returns_the_tasks_and_stamps_them(self):
        scheduler.append_inbox({"id": "one", "trigger": "t", "title": "T", "prompt": "p",
                                "slot": "s", "created_at": 1.0, "delivered_at": None}, self.inbox)
        delivered = scheduler.deliver(path=self.inbox, now=123.0)
        self.assertEqual([entry["id"] for entry in delivered], ["one"])
        self.assertEqual(123.0, scheduler.read_inbox(self.inbox)[0]["delivered_at"])
        self.assertEqual([], scheduler.deliver(path=self.inbox))

    def test_the_inbox_is_trimmed_to_the_cap(self):
        entries = [{"id": f"id-{index}", "trigger": "t", "prompt": "p"} for index in range(5)]
        scheduler.write_inbox(entries, self.inbox)
        self.assertEqual(5, len(scheduler.read_inbox(self.inbox)))


if __name__ == "__main__":
    unittest.main()
