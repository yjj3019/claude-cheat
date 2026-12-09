"""Trigger validation and slot arithmetic.

The arithmetic is what an unattended scheduler gets wrong: a slot must keep one identity
across ticks and restarts, a missed slot must be enumerable, and a long absence must not
turn into a burst of runs.
"""
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import triggerRegistry as registry


def daily(name="nightly", at="02:30", **fields):
    entry = {"name": name, "kind": "daily", "at": at,
             "action": {"prompt": "Summarize what changed."}}
    entry.update(fields)
    return entry


def interval(name="poll", every_minutes=30, **fields):
    entry = {"name": name, "kind": "interval", "every_minutes": every_minutes,
             "action": {"prompt": "Check the queue."}}
    entry.update(fields)
    return entry


def weekly(name="monday", at="09:00", days=("mon",), **fields):
    entry = {"name": name, "kind": "weekly", "at": at, "days": list(days),
             "action": {"prompt": "Weekly review."}}
    entry.update(fields)
    return entry


class LocalNow:
    """A fixed aware local instant, so a test never depends on when it runs."""

    def __init__(self, moment):
        self.moment = moment

    def __call__(self):
        return self.moment


class ValidationTest(unittest.TestCase):
    def check(self, entry, detail):
        with self.assertRaises(registry.TriggerError) as caught:
            registry.normalize_trigger(entry)
        self.assertEqual(caught.exception.detail, detail)

    def test_a_daily_trigger_keeps_the_fields_it_needs(self):
        trigger = registry.normalize_trigger(daily())
        self.assertEqual(trigger["kind"], "daily")
        self.assertEqual(trigger["at"], "02:30")
        self.assertTrue(trigger["enabled"])
        self.assertEqual(trigger["action"], {"prompt": "Summarize what changed.",
                                             "title": "nightly"})

    def test_an_interval_trigger_keeps_its_minutes(self):
        self.assertEqual(registry.normalize_trigger(interval())["every_minutes"], 30)

    def test_a_weekly_trigger_sorts_its_days(self):
        trigger = registry.normalize_trigger(weekly(days=("fri", "mon")))
        self.assertEqual(trigger["days"], ["mon", "fri"])

    def test_a_bad_name_is_refused(self):
        self.check(daily(name="Nightly Job"), "trigger.name")

    def test_an_unknown_kind_is_refused(self):
        self.check({"name": "x", "kind": "cron", "action": {"prompt": "p"}}, "trigger.kind")

    def test_an_unknown_key_is_refused_so_a_typo_cannot_disable_a_trigger(self):
        self.check(daily(schedule="02:30"), "trigger.schedule_unknown")

    def test_an_unknown_action_key_is_refused(self):
        self.check({"name": "x", "kind": "daily", "at": "01:00",
                    "action": {"prompt": "p", "promt": "q"}}, "trigger.action.promt_unknown")

    def test_a_prompt_is_required(self):
        self.check({"name": "x", "kind": "daily", "at": "01:00", "action": {"prompt": "  "}},
                   "action.prompt_empty")

    def test_an_impossible_time_is_refused(self):
        self.check(daily(at="24:00"), "at")

    def test_an_interval_below_the_floor_is_refused(self):
        self.check(interval(every_minutes=1), "trigger.every_minutes_range")

    def test_a_boolean_is_not_an_interval(self):
        self.check(interval(every_minutes=True), "trigger.every_minutes")

    def test_weekly_needs_at_least_one_day(self):
        self.check(weekly(days=()), "trigger.days")

    def test_a_duplicate_day_is_refused(self):
        self.check(weekly(days=("mon", "mon")), "trigger.days_duplicate")

    def test_a_bad_day_name_is_refused(self):
        self.check(weekly(days=("monday",)), "trigger.days_item")

    def test_a_duplicate_name_is_refused_across_the_list(self):
        with self.assertRaises(registry.TriggerError) as caught:
            registry.normalize_triggers([daily(), daily()])
        self.assertEqual(caught.exception.detail, "triggers[1].name_duplicate")

    def test_too_many_triggers_are_refused(self):
        entries = [interval(name=f"poll-{index}") for index in range(registry.MAX_TRIGGERS + 1)]
        with self.assertRaises(registry.TriggerError) as caught:
            registry.normalize_triggers(entries)
        self.assertEqual(caught.exception.detail, "triggers_too_many")


class EditTest(unittest.TestCase):
    def setUp(self):
        self.triggers = registry.normalize_triggers([daily()])

    def test_add_refuses_a_duplicate(self):
        with self.assertRaises(registry.TriggerError) as caught:
            registry.add_trigger(self.triggers, daily())
        self.assertEqual(caught.exception.code, "trigger_exists")

    def test_update_merges_a_partial_edit(self):
        updated = registry.update_trigger(self.triggers, "nightly", {"description": "night run"})
        self.assertEqual(updated[0]["description"], "night run")
        self.assertEqual(updated[0]["at"], "02:30")
        self.assertEqual(updated[0]["action"]["prompt"], "Summarize what changed.")

    def test_update_merges_a_partial_action(self):
        updated = registry.update_trigger(self.triggers, "nightly", {"action": {"title": "Night"}})
        self.assertEqual(updated[0]["action"], {"prompt": "Summarize what changed.",
                                                "title": "Night"})

    def test_changing_the_kind_drops_the_old_kind_fields(self):
        updated = registry.update_trigger(self.triggers, "nightly",
                                          {"kind": "interval", "every_minutes": 15})
        self.assertEqual(updated[0]["kind"], "interval")
        self.assertEqual(updated[0]["every_minutes"], 15)
        self.assertNotIn("at", updated[0])

    def test_update_of_a_missing_trigger_is_refused(self):
        with self.assertRaises(registry.TriggerError) as caught:
            registry.update_trigger(self.triggers, "absent", {"description": "x"})
        self.assertEqual(caught.exception.code, "trigger_not_found")

    def test_remove_and_enable_flip_only_the_named_entry(self):
        two = registry.add_trigger(self.triggers, interval())
        self.assertEqual([entry["name"] for entry in registry.remove_trigger(two, "poll")],
                         ["nightly"])
        disabled = registry.set_enabled(two, "poll", False)
        self.assertFalse(registry.find_trigger(disabled, "poll")["enabled"])
        self.assertTrue(registry.find_trigger(disabled, "nightly")["enabled"])

    def test_enable_needs_a_boolean(self):
        with self.assertRaises(registry.TriggerError):
            registry.set_enabled(self.triggers, "nightly", "no")

    def test_the_document_round_trips(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / registry.MANIFEST_NAME
            self.assertEqual(registry.load_document(path),
                             {"version": 1, "triggers": []})
            registry.save_document({"version": 1, "triggers": [daily()]}, path)
            self.assertEqual(registry.load_document(path)["triggers"][0]["name"], "nightly")
            self.assertTrue(path.read_text(encoding="utf-8").endswith("\n"))

    def test_an_unknown_document_key_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / registry.MANIFEST_NAME
            path.write_text(json.dumps({"version": 1, "trigger": []}), encoding="utf-8")
            with self.assertRaises(registry.TriggerError) as caught:
                registry.load_document(path)
            self.assertEqual(caught.exception.detail, "trigger_unknown")

    def test_an_edit_under_the_lock_keeps_the_other_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / registry.MANIFEST_NAME
            registry.save_document({"version": 1, "triggers": [daily(), interval()]}, path)
            with registry.exclusive(path):
                document = registry.load_document(path)
                document["triggers"] = registry.remove_trigger(document["triggers"], "poll")
                registry.save_document(document, path)
            self.assertEqual([entry["name"] for entry in registry.load_document(path)["triggers"]],
                             ["nightly"])


class SlotTest(unittest.TestCase):
    def test_a_daily_slot_is_today_when_the_time_is_still_ahead(self):
        now = datetime(2026, 12, 9, 1, 0).astimezone()
        self.assertEqual(registry.next_slot(registry.normalize_trigger(daily()), now),
                         datetime(2026, 12, 9, 2, 30).astimezone())

    def test_a_daily_slot_rolls_to_tomorrow_when_the_time_passed(self):
        now = datetime(2026, 12, 9, 3, 0).astimezone()
        self.assertEqual(registry.next_slot(registry.normalize_trigger(daily()), now),
                         datetime(2026, 12, 10, 2, 30).astimezone())

    def test_an_interval_slot_is_on_a_fixed_grid(self):
        now = datetime(2026, 12, 9, 10, 7).astimezone()
        trigger = registry.normalize_trigger(interval(every_minutes=30))
        first = registry.next_slot(trigger, now)
        self.assertEqual(registry.slot_id(first), registry.slot_id(datetime(2026, 12, 9, 10, 30).astimezone()))
        # The next slot is the same grid point however late the tick runs.
        self.assertEqual(registry.next_slot(trigger, now + timedelta(seconds=90)), first)

    def test_a_weekly_slot_lands_on_an_allowed_day(self):
        now = datetime(2026, 12, 9, 10, 0).astimezone()  # Wednesday
        trigger = registry.normalize_trigger(weekly(days=("mon",)))
        upcoming = registry.next_slot(trigger, now)
        self.assertEqual(upcoming.weekday(), 0)
        self.assertEqual(upcoming.astimezone().strftime("%H:%M"), "09:00")

    def test_a_weekly_slot_skips_to_the_next_allowed_day(self):
        now = datetime(2026, 12, 9, 10, 0).astimezone()  # Wednesday
        trigger = registry.normalize_trigger(weekly(days=("thu",)))
        self.assertEqual(registry.next_slot(trigger, now).weekday(), 3)

    def test_a_new_trigger_is_armed_now_and_does_not_fire_a_past_slot(self):
        now = datetime(2026, 12, 9, 9, 0).astimezone()
        trigger = registry.normalize_trigger(daily(at="08:00"))
        self.assertEqual(registry.due_slots(trigger, now), [])

    def test_a_missed_slot_is_reported_once(self):
        trigger = registry.normalize_trigger(daily(at="02:30"))
        now = datetime(2026, 12, 9, 9, 0).astimezone()
        due = registry.due_slots(trigger, now, last_slot="2026-12-08T02:30:00+09:00")
        self.assertEqual([registry.slot_id(item) for item in due],
                         [registry.slot_id(datetime(2026, 12, 9, 2, 30).astimezone())])

    def test_a_long_absence_produces_one_slot_not_a_burst(self):
        trigger = registry.normalize_trigger(interval(every_minutes=5))
        now = datetime(2026, 12, 9, 12, 0).astimezone()
        due = registry.due_slots(trigger, now, last_slot="2026-12-08T12:00:00+09:00")
        self.assertEqual(len(due), 1)
        self.assertLessEqual(registry._local(due[0]), registry._local(now))

    def test_a_disabled_trigger_has_no_due_slot(self):
        trigger = registry.normalize_trigger(daily(enabled=False))
        self.assertEqual(registry.due_slots(trigger, datetime(2026, 12, 9, 9, 0),
                                            last_slot="2026-12-08T02:30:00"), [])

    def test_a_slot_identity_survives_a_restart(self):
        moment = datetime(2026, 12, 9, 2, 30, 17, 123456).astimezone()
        self.assertEqual(registry.slot_id(moment), registry.slot_id(moment))
        # The identity is wall-clock text with an offset, so it never depends on the zone.
        self.assertRegex(registry.slot_id(moment), r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:00[+-]\d{2}:\d{2}$")

    def test_a_garbage_last_slot_is_refused(self):
        trigger = registry.normalize_trigger(daily())
        with self.assertRaises(registry.TriggerError) as caught:
            registry.due_slots(trigger, datetime(2026, 12, 9, 9, 0), last_slot="not-a-time")
        self.assertEqual(caught.exception.detail, "last_slot")

    def test_the_schedule_view_describes_each_kind(self):
        triggers = registry.normalize_triggers([daily(), interval(), weekly(days=("mon", "fri"))])
        rows = registry.schedule_view(triggers, datetime(2026, 12, 9, 9, 0).astimezone())
        self.assertEqual(rows[0]["schedule"], "daily at 02:30")
        self.assertEqual(rows[1]["schedule"], "every 30 min")
        self.assertEqual(rows[2]["schedule"], "weekly at 09:00 on mon, fri")
        self.assertTrue(all(row["next_slot"] for row in rows))

    def test_a_disabled_trigger_has_no_next_slot_in_the_view(self):
        rows = registry.schedule_view(registry.normalize_triggers([daily(enabled=False)]))
        self.assertIsNone(rows[0]["next_slot"])


if __name__ == "__main__":
    unittest.main()
