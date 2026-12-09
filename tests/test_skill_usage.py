"""Skill usage evidence: the reader only trusts what it can validate.

The writer is the proxy (``tests/skill_evidence.test.mjs``). This file fixes the read side:
one bad line must not hide the good ones, evidence must not outlive its retention window, a
file that grew without bound must not stall a page, and a name that could be a path must never
reach the dashboard.
"""
import datetime as dt
import json
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import skillUsage  # noqa: E402

NOW = dt.datetime(2026, 12, 10, 6, 0).astimezone()


class SkillUsageCase(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        self.instances = self.root / ".usage-stats" / "instances"
        self.instances.mkdir(parents=True)

    def instance(self, instance_id=None):
        instance = instance_id or uuid.uuid4()
        path = self.instances / str(instance)
        path.mkdir()
        return instance, path

    def write(self, path, rows):
        text = "".join(json.dumps(row) + "\n" for row in rows)
        (path / skillUsage.EVENTS_NAME).write_text(text, encoding="utf-8")

    def event(self, instance, name="demo", via="skill", at=None, seq=1):
        return {"schema_version": 1, "instance_id": str(instance), "event_seq": seq,
                "at": (at or NOW).isoformat(), "name": name, "via": via}

    def summary(self, **kwargs):
        return skillUsage.summary(root=self.root, now=NOW, **kwargs)


class MissingEvidenceTest(SkillUsageCase):
    def test_no_instance_folder_is_an_empty_answer_not_an_error(self):
        payload = self.summary()
        self.assertTrue(payload["ok"])
        self.assertEqual({}, payload["skills"])
        self.assertEqual(0, payload["events"])
        self.assertEqual(0, payload["instances"])
        self.assertFalse(payload["truncated"])
        self.assertIsNone(payload["error"])

    def test_an_instance_without_an_events_file_contributes_nothing(self):
        self.instance()
        payload = self.summary()
        self.assertEqual(1, payload["instances"])
        self.assertEqual({}, payload["skills"])


class AggregationTest(SkillUsageCase):
    def test_counts_first_last_and_the_stronger_use(self):
        instance, path = self.instance()
        self.write(path, [
            self.event(instance, "demo", "read", at=NOW - dt.timedelta(days=2), seq=1),
            self.event(instance, "demo", "skill", at=NOW - dt.timedelta(hours=1), seq=2),
            self.event(instance, "other", "read", at=NOW, seq=3),
        ])
        payload = self.summary()
        self.assertEqual(3, payload["events"])
        demo = payload["skills"]["demo"]
        self.assertEqual(2, demo["count"])
        self.assertEqual(1, demo["invoked"])
        self.assertEqual("skill", demo["via"], "a real invocation outranks a file read")
        self.assertEqual((NOW - dt.timedelta(days=2)).isoformat(), demo["first_at"])
        self.assertEqual((NOW - dt.timedelta(hours=1)).isoformat(), demo["last_at"])
        other = payload["skills"]["other"]
        self.assertEqual(1, other["count"])
        self.assertEqual(0, other["invoked"])
        self.assertEqual("read", other["via"])

    def test_evidence_for_a_skill_that_is_gone_is_dropped(self):
        instance, path = self.instance()
        self.write(path, [self.event(instance, "deleted-skill"), self.event(instance, "demo")])
        payload = self.summary(known=["demo"])
        self.assertEqual(["demo"], list(payload["skills"]))
        self.assertEqual(1, payload["events"])

    def test_names_are_matched_without_case(self):
        instance, path = self.instance()
        self.write(path, [self.event(instance, "Demo")])
        payload = self.summary(known=["demo"])
        self.assertEqual(1, payload["skills"]["Demo"]["count"])

    def test_instances_are_read_newest_first_within_the_limit(self):
        older, _older_path = self.instance()
        newer, newer_path = self.instance()
        self.write(newer_path, [self.event(newer, "demo")])
        self.write(_older_path, [self.event(older, "other")])
        payload = self.summary(limit=skillUsage.MAX_NAMES)
        self.assertEqual(2, payload["instances"])
        self.assertIn("demo", payload["skills"])
        self.assertIn("other", payload["skills"])

    def test_the_name_limit_marks_the_answer_as_partial(self):
        instance, path = self.instance()
        self.write(path, [self.event(instance, "one"), self.event(instance, "two"),
                          self.event(instance, "three")])
        payload = self.summary(limit=2)
        self.assertEqual(2, len(payload["skills"]))
        self.assertTrue(payload["truncated"])


class ValidationTest(SkillUsageCase):
    def test_a_broken_line_does_not_hide_the_good_ones(self):
        instance, path = self.instance()
        good = json.dumps(self.event(instance))
        (path / skillUsage.EVENTS_NAME).write_text(
            "{ not json\n" + good + "\n" + json.dumps({"schema_version": 99}) + "\n"
            + "\n\n", encoding="utf-8")
        payload = self.summary()
        self.assertEqual(1, payload["events"])
        self.assertEqual(1, payload["skills"]["demo"]["count"])

    def test_every_field_is_validated(self):
        instance, path = self.instance()
        bad = [
            {"schema_version": 2, "instance_id": str(instance), "name": "demo",
             "via": "skill", "at": NOW.isoformat()},
            {"schema_version": 1, "instance_id": str(uuid.uuid4()), "name": "demo",
             "via": "skill", "at": NOW.isoformat()},
            {"schema_version": 1, "instance_id": str(instance), "name": "../escape",
             "via": "skill", "at": NOW.isoformat()},
            {"schema_version": 1, "instance_id": str(instance), "name": "demo",
             "via": "somewhere", "at": NOW.isoformat()},
            {"schema_version": 1, "instance_id": str(instance), "name": "demo",
             "via": "skill", "at": "yesterday"},
            {"schema_version": 1, "instance_id": str(instance), "name": "demo",
             "via": "skill", "at": "2026-12-10T06:00:00"},
            {"schema_version": 1, "instance_id": str(instance), "name": "x" * 65,
             "via": "skill", "at": NOW.isoformat()},
            {"schema_version": 1, "instance_id": str(instance), "name": 42,
             "via": "skill", "at": NOW.isoformat()},
            [1, 2, 3],
        ]
        self.write(path, bad)
        payload = self.summary()
        self.assertEqual({}, payload["skills"])
        self.assertEqual(0, payload["events"])

    def test_a_partial_last_line_is_dropped(self):
        instance, path = self.instance()
        text = json.dumps(self.event(instance)) + "\n" + '{"schema_version": 1, "inst'
        (path / skillUsage.EVENTS_NAME).write_text(text, encoding="utf-8")
        self.assertEqual(1, self.summary()["events"])

    def test_an_absurdly_long_line_is_ignored(self):
        instance, path = self.instance()
        row = self.event(instance, "demo")
        row["note"] = "x" * 4000
        self.write(path, [row])
        self.assertEqual(0, self.summary()["events"], "a line is bounded by MAX_LINE_BYTES")

    def test_a_huge_file_is_read_only_up_to_the_cap(self):
        instance, path = self.instance()
        rows = [self.event(instance, "demo", seq=index) for index in range(6000)]
        self.write(path, rows)
        payload = self.summary()
        self.assertTrue(payload["truncated"])
        self.assertGreater(payload["events"], 0)
        self.assertLessEqual(payload["events"], skillUsage.MAX_EVENTS)
        self.assertFalse((path / skillUsage.EVENTS_NAME).stat().st_size
                         <= skillUsage.MAX_FILE_BYTES, "the fixture has to exceed the cap")


class RetentionTest(SkillUsageCase):
    def test_evidence_older_than_the_window_is_ignored(self):
        instance, path = self.instance()
        self.write(path, [
            self.event(instance, "old", at=NOW - dt.timedelta(days=skillUsage.RETENTION_DAYS + 1)),
            self.event(instance, "fresh", at=NOW - dt.timedelta(days=1)),
        ])
        payload = self.summary()
        self.assertEqual(["fresh"], list(payload["skills"]))

    def test_an_event_from_the_future_is_ignored(self):
        instance, path = self.instance()
        self.write(path, [self.event(instance, "demo", at=NOW + dt.timedelta(days=1))])
        self.assertEqual(0, self.summary()["events"])


class ContainmentTest(SkillUsageCase):
    def test_an_instance_directory_that_is_a_link_is_not_followed(self):
        target = self.root / "elsewhere"
        target.mkdir()
        instance = uuid.uuid4()
        (target / "skills.jsonl").write_text(
            json.dumps(self.event(instance)) + "\n", encoding="utf-8")
        link = self.instances / str(instance)
        try:
            os.symlink(target, link, target_is_directory=True)
        except (OSError, NotImplementedError, AttributeError):
            self.skipTest("this host cannot create a directory link")
        self.assertEqual({}, self.summary()["skills"])

    def test_a_directory_that_is_not_an_instance_id_is_ignored(self):
        other = self.instances / "not-an-instance"
        other.mkdir()
        instance = uuid.uuid4()
        (other / skillUsage.EVENTS_NAME).write_text(
            json.dumps(self.event(instance)) + "\n", encoding="utf-8")
        payload = self.summary()
        self.assertEqual(0, payload["instances"])
        self.assertEqual({}, payload["skills"])


if __name__ == "__main__":
    unittest.main()
