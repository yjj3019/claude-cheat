# SPDX-License-Identifier: MIT
"""Fixture-only tests for bounded local statistics; no real session data."""
import datetime as dt
import contextlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
import uuid
from unittest.mock import patch

from usage_ledger import LedgerError, UsageLedger


class UsageLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ledger = UsageLedger(self.root)
        self.addCleanup(self.ledger.close_scan)
        self.session = str(uuid.uuid4())
        self.now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)

    def event(self, seq=1, **values):
        return {"instance_id": self.session, "event_seq": seq, "timestamp": self.now.isoformat(),
                "provider": "cli", "requested_model": "synthetic-model", "reported_model": None,
                "usage_measured": True, "input_tokens": 9, "output_tokens": 2,
                "status": "ok", "elapsed_ms": 15.5, **values}

    def log_path(self):
        path = self.root / ".usage-stats" / "instances" / self.session / "events.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def test_retention_waits_for_a_durable_cursor_before_removing_old_sources(self):
        import routeDashboard as dash
        old = self.now - dt.timedelta(days=31)
        root = self.ledger.directory / "instances"
        for i in range(1, 34):
            key = str(uuid.UUID(int=i))
            folder = root / key
            folder.mkdir(parents=True)
            source = folder / "events.jsonl"
            source.write_text(json.dumps(self.event(instance_id=key, timestamp=old.isoformat())) + "\n")
            for path in (source, folder):
                os.utime(path, (old.timestamp(), old.timestamp()))
        with patch.object(dash, "ROOT", self.root):
            dash._sweep_orphan_instances()
            self.assertEqual(len(list(root.iterdir())), 33)
            self.assertEqual(self.ledger.collect()["events_inserted"], 32)
            dash._sweep_orphan_instances()
            self.assertEqual(len(list(root.iterdir())), 1)
            self.assertEqual(self.ledger.collect()["events_inserted"], 1)
            dash._sweep_orphan_instances()
            self.assertEqual(list(root.iterdir()), [])
        rows = self.ledger.report("month", self.now)["rows"]
        self.assertEqual(sum(row["requests"] for row in rows), 33)

    def test_retention_preserves_partial_replaced_and_unreadable_sources(self):
        source = self.log_path()
        data = (json.dumps(self.event()) + "\n").encode()
        source.write_bytes(data + b"{")
        self.ledger.collect()
        cutoff = self.now.timestamp() + 3600
        self.assertFalse(self.ledger.source_ready_for_cleanup(source.parent, cutoff))
        replacement = source.with_suffix(".new")
        replacement.write_bytes(data)
        os.replace(replacement, source)
        self.assertFalse(self.ledger.source_ready_for_cleanup(source.parent, cutoff))
        import routeDashboard as dash
        old = self.now.timestamp() - 31 * 86400
        for path in (source, source.parent):
            os.utime(path, (old, old))
        with patch.object(dash, "ROOT", self.root), patch.object(UsageLedger, "_connect", side_effect=LedgerError("storage_unavailable")):
            dash._sweep_orphan_instances()
        self.assertTrue(source.exists())

    def test_retention_rechecks_a_source_that_grows_during_cursor_lookup(self):
        source = self.log_path()
        source.write_text(json.dumps(self.event()) + "\n")
        self.ledger.collect()
        connect = self.ledger._connect
        def late_append(**kwargs):
            with source.open("a") as stream:
                stream.write(json.dumps(self.event(2)) + "\n")
            return connect(**kwargs)
        with patch.object(self.ledger, "_connect", side_effect=late_append):
            self.assertFalse(self.ledger.source_ready_for_cleanup(source.parent, self.now.timestamp() + 3600))
        self.assertEqual(self.ledger.collect()["events_inserted"], 1)

    def test_storage_uses_wal_journal_for_concurrent_readers_perf(self):
        # ingest() opens the store for writing only when rows exist; that creation must enable
        # WAL so the read-side dashboard never contends with the writer (audit perf: WAL/NORMAL).
        connector = UsageLedger(self.root)
        connector.ingest(self.session, [self.event()])
        prop = connector._connect(create=False)
        self.addCleanup(prop.close)
        self.assertIsNotNone(prop)
        self.assertEqual(prop.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(prop.execute("PRAGMA synchronous").fetchone()[0], 1)

    def test_empty_report_does_not_create_files(self):
        data = self.ledger.report("day", self.now)
        self.assertEqual(data["rows"], [])
        self.assertIsNone(data["collection_started"])
        self.assertEqual(data["coverage"], "collected_only")
        self.assertFalse((self.root / ".usage-stats").exists())

    def test_credential_shaped_model_ids_are_rejected_before_storage(self):
        for value in ("gsk_" + "x" * 32, "provider/AIza" + "y" * 35):
            for field in ("requested_model", "reported_model"):
                with self.subTest(field=field), self.assertRaisesRegex(LedgerError, "invalid_model"):
                    self.ledger.ingest(self.session, [self.event(**{field: value})])
        self.assertFalse(self.ledger.path.exists())

    def test_legacy_provenance_migration_preserves_and_replays(self):
        self.ledger.directory.mkdir()
        identity = uuid.UUID(self.session).hex
        legacy = self.event(provider="local", reported_model="guessed-model")
        with contextlib.closing(sqlite3.connect(self.ledger.path)) as db, db:
            db.executescript("""
                CREATE TABLE events (instance_id TEXT NOT NULL, event_seq INTEGER NOT NULL,
                    timestamp REAL NOT NULL, provider TEXT NOT NULL, requested_model TEXT,
                    reported_model TEXT, usage_measured INTEGER NOT NULL, input_tokens INTEGER,
                    output_tokens INTEGER, status TEXT NOT NULL, elapsed_ms REAL NOT NULL,
                    PRIMARY KEY(instance_id, event_seq));
                CREATE INDEX events_timestamp ON events(timestamp);
                CREATE TABLE cursors (instance_id TEXT PRIMARY KEY, device TEXT NOT NULL,
                    inode TEXT NOT NULL, offset INTEGER NOT NULL, invalid_lines INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE collector_state (name TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE collector_issues (instance_id TEXT NOT NULL, code TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(instance_id, code));
                PRAGMA user_version=1;
            """)
            db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (identity, 1, self.now.timestamp(), "local", "synthetic-model", "guessed-model",
                        1, 9, 2, "ok", 15.5))
            db.execute("INSERT INTO cursors VALUES (?,?,?,?,?)", (identity, "1", "2", 88, 0))
        before = self.ledger.report("day", self.now)
        self.assertIsNone(before["rows"][0]["reported_model"])
        self.assertEqual(before["model_provenance_unverified"], 1)
        self.assertEqual(self.ledger.ingest(self.session, [legacy])["duplicates"], 1)
        v2 = self.event(2, provider="local", reported_model="actual-model", schema_version=2)
        self.assertEqual(self.ledger.ingest(self.session, [v2])["inserted"], 1)
        with contextlib.closing(sqlite3.connect(self.ledger.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT reported_model,event_version FROM events ORDER BY event_seq").fetchall(),
                             [("guessed-model", 1), ("actual-model", 2)])
            self.assertEqual(db.execute("SELECT offset FROM cursors").fetchone()[0], 88)
        report = self.ledger.report("day", self.now)
        self.assertEqual({row["reported_model"] for row in report["rows"]}, {None, "actual-model"})
        self.assertEqual(sum(row["requests"] for row in report["rows"]), 2)
        self.assertEqual(report["model_provenance_unverified"], 1)

    def test_idempotent_and_conflicting_sequences_do_not_double_count(self):
        event = self.event()
        self.assertEqual(self.ledger.ingest(self.session, [event]), {"inserted": 1, "duplicates": 0})
        self.assertEqual(self.ledger.ingest(self.session, [event]), {"inserted": 0, "duplicates": 1})
        with self.assertRaisesRegex(LedgerError, "event_conflict"):
            self.ledger.ingest(self.session, [self.event(input_tokens=10)])
        row = self.ledger.report("day", self.now)["rows"][0]
        self.assertEqual((row["requests"], row["input_tokens"], row["reported_model"]), (1, 9, None))

    def test_missing_usage_is_not_zero_and_session_provider_are_distinct(self):
        self.ledger.ingest(self.session, [self.event(), self.event(2, usage_measured=False,
                            input_tokens=None, output_tokens=None), self.event(3, provider="plan", status="failed",
                            usage_measured=False, input_tokens=None, output_tokens=None)])
        rows = self.ledger.report("day", self.now)["rows"]
        cli = next(row for row in rows if row["provider"] == "cli")
        plan = next(row for row in rows if row["provider"] == "plan")
        self.assertEqual((cli["requests"], cli["input_samples"], cli["input_tokens"]), (2, 1, 9))
        self.assertEqual((plan["failed"], plan["input_samples"], plan["input_tokens"]), (1, 0, None))

    def test_local_day_week_month_buckets_and_cutoffs(self):
        current = self.now.astimezone()
        self.ledger.ingest(self.session, [self.event(timestamp=current.isoformat()),
                           self.event(2, timestamp=(current - dt.timedelta(days=45)).isoformat())])
        day = self.ledger.report("day", self.now)
        week = self.ledger.report("week", self.now)
        month = self.ledger.report("month", self.now)
        self.assertEqual(sum(row["requests"] for row in day["rows"]), 1)
        self.assertEqual(sum(row["requests"] for row in week["rows"]), 2)
        self.assertEqual(sum(row["requests"] for row in month["rows"]), 2)
        self.assertEqual(week["week_starts"], "monday")
        self.assertTrue(all(dt.date.fromisoformat(row["bucket"]).weekday() == 0 for row in week["rows"]))

    def test_rejects_secrets_extra_fields_and_wrong_instance_before_writing(self):
        for event in (self.event(requested_model="sk-" + "x" * 40),
                      self.event(secret="fixture"), self.event(instance_id=str(uuid.uuid4())),
                      self.event(timestamp="not-a-date"), self.event(event_seq=True),
                      self.event(usage_measured=False)):
            with self.subTest(keys=list(event)), self.assertRaises(LedgerError):
                self.ledger.ingest(self.session, [event])
        self.assertFalse(self.ledger.path.exists())

    def test_jsonl_incremental_partial_and_replay(self):
        path = self.log_path()
        first = json.dumps(self.event()).encode() + b"\n"
        second = json.dumps(self.event(2)).encode() + b"\n"
        path.write_bytes(first + second[:20])
        first_pass = self.ledger.collect()
        self.assertEqual(first_pass["events_inserted"], 1)
        self.assertTrue(first_pass["pending"])
        with path.open("ab") as f:
            f.write(second[20:])
        self.assertEqual(self.ledger.collect()["events_inserted"], 1)
        self.assertEqual(self.ledger.collect()["events_inserted"], 0)
        self.assertEqual(self.ledger.report("day", self.now)["rows"][0]["requests"], 2)

    def test_invalid_records_are_flagged_without_echo_and_valid_records_still_saved(self):
        path = self.log_path()
        path.write_bytes(b'{"credential":"PRIVATE-CONTENT"}\n' + json.dumps(self.event()).encode() + b"\n")
        result = self.ledger.collect()
        self.assertEqual((result["invalid_lines"], result["events_inserted"]), (1, 1))
        self.assertNotIn("PRIVATE-CONTENT", json.dumps(result))
        report = self.ledger.report("day", self.now)
        self.assertEqual((report["coverage"], report["invalid_lines"]), ("partial", 1))

    def test_truncation_detected_without_rewriting_source(self):
        path = self.log_path()
        path.write_text(json.dumps(self.event()) + "\n", encoding="utf-8")
        self.ledger.collect()
        path.write_text("", encoding="utf-8")
        self.assertIn("source_changed", self.ledger.collect()["errors"])
        self.assertEqual(path.read_text(encoding="utf-8"), "")
        report = self.ledger.report("day", self.now)
        self.assertEqual(report["coverage"], "partial")
        self.assertIn("source_changed", report["collection_issues"])

    def test_long_line_recovers_after_restart_and_eof_without_removing_source(self):
        import usage_ledger
        path = self.log_path()
        chunk = usage_ledger.MAX_FILE_CHUNK
        path.write_bytes(b"x" * (2 * chunk + 7))
        for _ in range(3):
            result = UsageLedger(self.root).collect()
            self.assertTrue(result["pending"])
        self.assertEqual(self.ledger.report("day", self.now)["invalid_lines"], 1)
        self.assertFalse(self.ledger.source_ready_for_cleanup(path.parent, self.now.timestamp() + 60))
        with path.open("ab") as stream:
            stream.write(b"\n" + json.dumps(self.event()).encode() + b"\n")
        result = UsageLedger(self.root).collect()
        self.assertFalse(result["pending"])
        self.assertEqual(result["events_inserted"], 1)
        report = self.ledger.report("day", self.now)
        self.assertIn("line_too_long", report["collection_issues"])
        self.assertEqual(report["invalid_lines"], 1)
        self.assertFalse(self.ledger.source_ready_for_cleanup(path.parent, self.now.timestamp() + 60))

    def test_conflicts_do_not_hide_following_rows_or_overwrite_original(self):
        path = self.log_path()
        self.ledger.ingest(self.session, [self.event()])
        events = [self.event(input_tokens=20), self.event(2), self.event(2, output_tokens=99), self.event(2)]
        path.write_text("".join(json.dumps(row) + "\n" for row in events))
        result = self.ledger.collect()
        self.assertEqual((result["events_inserted"], result["duplicates"], result["invalid_lines"]), (1, 1, 2))
        self.assertIn("event_conflict", result["errors"])
        self.assertEqual(self.ledger.collect()["invalid_lines"], 0)
        report = self.ledger.report("day", self.now)
        self.assertEqual(report["invalid_lines"], 2)
        self.assertEqual((report["rows"][0]["input_tokens"], report["rows"][0]["output_tokens"]), (18, 4))
        self.assertFalse(self.ledger.source_ready_for_cleanup(path.parent, self.now.timestamp() + 60))

    def test_concurrent_collector_cannot_rewind_or_count_invalid_line_twice(self):
        import usage_ledger
        from concurrent.futures import ThreadPoolExecutor
        path = self.log_path()
        path.write_text(json.dumps(self.event()) + "\n")
        self.ledger.collect()
        with path.open("a") as stream:
            stream.write("invalid\n" + json.dumps(self.event(2)) + "\n")
        parsed, resume = threading.Event(), threading.Event()
        parse = usage_ledger._event

        def pause_worker(*args):
            if threading.current_thread() is not threading.main_thread():
                parsed.set()
                if not resume.wait(5):
                    raise RuntimeError("collector did not resume")
            return parse(*args)

        with patch.object(usage_ledger, "_event", pause_worker), ThreadPoolExecutor(1) as pool:
            delayed = pool.submit(UsageLedger(self.root).collect)
            try:
                self.assertTrue(parsed.wait(5))
                with path.open("a") as stream:
                    stream.write(json.dumps(self.event(3)) + "\n")
                self.assertEqual(self.ledger.collect()["events_inserted"], 2)
            finally:
                resume.set()
            self.assertEqual(delayed.result()["invalid_lines"], 0)
        with contextlib.closing(sqlite3.connect(self.ledger.path)) as db:
            self.assertEqual(db.execute("SELECT offset,invalid_lines FROM cursors").fetchone(), (path.stat().st_size, 1))
        self.assertEqual(self.ledger.collect()["duplicates"], 0)

    def test_fresh_store_can_be_initialized_by_two_collectors(self):
        from concurrent.futures import ThreadPoolExecutor
        self.log_path().write_text("bad\n" + json.dumps(self.event()) + "\n")
        gate = threading.Barrier(2)

        def collect():
            ledger = UsageLedger(self.root)
            gate.wait(timeout=5)
            return ledger.collect()

        with ThreadPoolExecutor(2) as pool:
            results = [future.result() for future in [pool.submit(collect), pool.submit(collect)]]
        self.assertEqual(sum(row["events_inserted"] for row in results), 1)
        self.assertEqual(sum(row["invalid_lines"] for row in results), 1)
        self.assertEqual(self.ledger.report("day", self.now)["invalid_lines"], 1)

    def test_cursor_and_events_roll_back_together_on_failed_insert(self):
        path = self.log_path()
        path.write_text(json.dumps(self.event()) + "\n", encoding="utf-8")
        with patch.object(UsageLedger, "_insert_rows", side_effect=LedgerError("event_conflict")):
            self.assertIn("event_conflict", self.ledger.collect()["errors"])
        self.assertEqual(self.ledger.collect()["events_inserted"], 1)
        self.assertEqual(self.ledger.collect()["events_inserted"], 0)

    def test_empty_registered_session_is_not_an_error(self):
        self.log_path()  # directory exists but no request has created events.jsonl
        self.assertEqual(self.ledger.collect()["errors"], [])

    def test_round_robin_advances_past_empty_and_incomplete_sessions(self):
        base = self.root / ".usage-stats" / "instances"
        for number in range(1, 33):
            directory = base / str(uuid.UUID(int=number))
            directory.mkdir(parents=True)
            if number % 3 == 0:
                (directory / "events.jsonl").write_bytes(b'{"partial":')
            elif number % 3 == 1:
                (directory / "events.jsonl").write_bytes(b"")
        later = str(uuid.UUID(int=33))
        directory = base / later
        directory.mkdir()
        (directory / "events.jsonl").write_text(
            json.dumps(self.event(instance_id=later)) + "\n", encoding="utf-8")
        self.assertEqual(self.ledger.collect()["events_inserted"], 1)
        self.assertEqual(self.ledger.collect()["events_inserted"], 0)
        self.assertEqual(self.ledger.collect()["events_inserted"], 0)
        self.assertEqual(self.ledger.report("day", self.now)["rows"][0]["requests"], 1)

    def test_distinct_instances_are_not_merged(self):
        other = str(uuid.uuid4())
        self.ledger.ingest(self.session, [self.event()])
        self.ledger.ingest(other, [self.event(instance_id=other)])
        rows = self.ledger.report("day", self.now)["rows"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(sum(row["requests"] for row in rows), 2)
        self.assertNotEqual(rows[0]["instance_id"], rows[1]["instance_id"])

    def test_discovery_resumes_after_scan_file_and_processing_limits_on_restart(self):
        root = self.root / ".usage-stats" / "instances"
        names = set()
        for i in range(11):
            name = str(uuid.uuid4())
            names.add(uuid.UUID(name).hex)
            folder = root / name
            folder.mkdir(parents=True)
            (folder / "events.jsonl").write_text(json.dumps(self.event(instance_id=name)) + "\n")
            (root / f"unrelated-{i}").mkdir()
        with patch("usage_ledger.MAX_DISCOVERY", 3), patch("usage_ledger.MAX_SCAN_ENTRIES", 5), \
                patch("usage_ledger.MAX_COLLECT_FILES", 2):
            for _ in range(30):
                UsageLedger(self.root).collect()
        rows = self.ledger.report("day", self.now)["rows"]
        self.assertEqual({row["instance_id"] for row in rows}, names)
        self.assertEqual(sum(row["requests"] for row in rows), len(names))

    def test_physical_scan_budget_covers_replay_and_repeated_sweeps(self):
        path = self.log_path()
        path.write_text(json.dumps(self.event()) + "\n")
        for i in range(20):
            (path.parent.parent / f"unused-{i}").mkdir()
        self.ledger.ingest(self.session, [self.event(2)])
        with contextlib.closing(sqlite3.connect(self.ledger.path)) as db, db:
            db.execute("INSERT INTO collector_state VALUES ('discovery_offset','15')")
        real_scan = os.scandir
        counts = []

        def counting_scan(folder):
            with real_scan(folder) as entries:
                for entry in entries:
                    counts[-1] += 1
                    yield entry

        with patch("usage_ledger.os.scandir", counting_scan), patch("usage_ledger.MAX_SCAN_ENTRIES", 3):
            for index in range(40):
                counts.append(0)
                self.ledger.collect()
                if index == 9:
                    self.ledger.close_scan()  # Cold process restart with a persisted scan hint.
                if index == 20:
                    with path.open("a") as stream:
                        stream.write(json.dumps(self.event(3)) + "\n")
        self.assertEqual(max(counts), 3)
        report = self.ledger.report("day", self.now)
        self.assertEqual(report["rows"][0]["requests"], 3)

    def test_truncated_report_keeps_cache_totals_with_their_own_group(self):
        events = [self.event(i, schema_version=3, requested_model=f"req-{101-i:03d}",
                             reported_model=f"model-{i:03d}", cache_read_tokens=i,
                             cache_creation_tokens=i * 2) for i in range(1, 101)]
        self.ledger.ingest(self.session, events)
        with patch("usage_ledger.MAX_ROWS", 1):
            report = self.ledger.report("day", self.now)
        self.assertTrue(report["truncated"])
        row, = report["rows"]
        self.assertEqual((row["reported_model"], row["cache_read_tokens"], row["cache_creation_tokens"]),
                         ("model-001", 1, 2))

    def test_discovery_limit_is_persistently_reported_as_incomplete(self):
        self.log_path().write_bytes(b"")
        base = self.root / ".usage-stats" / "instances"
        for _ in range(2):
            folder = base / str(uuid.uuid4())
            folder.mkdir()
            (folder / "events.jsonl").write_bytes(b"")
        with patch("usage_ledger.MAX_DISCOVERY", 2):
            result = self.ledger.collect()
        self.assertTrue(result["pending"])
        self.assertIn("instance_discovery_limit", result["errors"])
        report = self.ledger.report("day", self.now)
        self.assertEqual(report["coverage"], "partial")
        self.assertIn("instance_discovery_limit", report["collection_issues"])

    def test_empty_historical_directories_do_not_delay_real_event(self):
        base = self.root / ".usage-stats" / "instances"
        for number in range(1, 41):
            (base / str(uuid.UUID(int=number))).mkdir(parents=True)
        path = self.log_path()
        path.write_text(json.dumps(self.event()) + "\n", encoding="utf-8")
        result = self.ledger.collect()
        self.assertEqual(result["events_inserted"], 1)
        self.assertFalse(result["pending"])
        self.assertEqual(result["files_seen"], 1)

    def test_exact_discovery_boundaries_do_not_permanently_mark_partial(self):
        for actual_cap in ("MAX_SCAN_ENTRIES", "MAX_DISCOVERY"):
            with self.subTest(actual_cap=actual_cap), tempfile.TemporaryDirectory() as temp:
                ledger = UsageLedger(temp)
                for i in range(2):
                    folder = ledger.directory / "instances" / str(uuid.UUID(int=i + 1))
                    folder.mkdir(parents=True)
                    (folder / "events.jsonl").touch()
                with patch("usage_ledger." + actual_cap, 2):
                    self.assertTrue(ledger.collect()["pending"])
                    self.assertFalse(ledger.collect()["pending"])
                    self.assertNotIn("instance_discovery_limit", ledger.report("day")["collection_issues"])
                    third = folder.parent / str(uuid.uuid4())
                    third.mkdir()
                    (third / "events.jsonl").touch()
                    self.assertTrue(ledger.collect()["pending"])
                    ledger.collect()
                self.assertIn("instance_discovery_limit", ledger.report("day")["collection_issues"])
                ledger.close_scan()

    def test_more_than_one_batch_is_pending_only_until_all_events_are_collected(self):
        base = self.root / ".usage-stats" / "instances"
        for number in range(1, 34):
            instance = str(uuid.UUID(int=number))
            folder = base / instance
            folder.mkdir(parents=True)
            (folder / "events.jsonl").write_text(json.dumps(self.event(instance_id=instance)) + "\n", encoding="utf-8")
        first = self.ledger.collect()
        self.assertEqual(first["events_inserted"], 32)
        self.assertTrue(first["pending"])
        second = self.ledger.collect()
        self.assertEqual(second["events_inserted"], 1)
        self.assertFalse(second["pending"])
        self.assertEqual(self.ledger.collect()["events_inserted"], 0)

    def test_total_scan_limit_marks_coverage_even_without_candidate_files(self):
        base = self.root / ".usage-stats" / "instances"
        base.mkdir(parents=True)
        for number in range(3):
            (base / f"unrelated-{number}").mkdir()
        with patch("usage_ledger.MAX_SCAN_ENTRIES", 2):
            result = self.ledger.collect()
        self.assertTrue(result["pending"])
        self.assertIn("instance_discovery_limit", result["errors"])
        self.assertEqual(self.ledger.report("day", self.now)["coverage"], "partial")

    def test_missing_sequence_is_reported_not_assumed_zero(self):
        path = self.log_path()
        path.write_text(json.dumps(self.event(1)) + "\n" + json.dumps(self.event(3)) + "\n", encoding="utf-8")
        self.assertEqual(self.ledger.collect()["events_inserted"], 2)
        report = self.ledger.report("day", self.now)
        self.assertEqual(report["coverage"], "partial")
        self.assertIn("sequence_gap", report["collection_issues"])
        self.assertEqual(report["rows"][0]["requests"], 2)

    def test_unsupported_database_not_overwritten(self):
        self.ledger.directory.mkdir()
        with contextlib.closing(sqlite3.connect(self.ledger.path)) as db:
            db.execute("CREATE TABLE untouched (value TEXT)")
            db.commit()
        with self.assertRaisesRegex(LedgerError, "unsupported_schema"):
            self.ledger.ingest(self.session, [self.event()])
        with contextlib.closing(sqlite3.connect(self.ledger.path)) as db:
            self.assertIsNotNone(db.execute("SELECT name FROM sqlite_master WHERE name='untouched'").fetchone())

    def test_rejects_symlink_source_when_supported(self):
        path = self.log_path()
        target = self.root / "other.jsonl"
        target.write_text(json.dumps(self.event()) + "\n", encoding="utf-8")
        try:
            path.symlink_to(target)
        except OSError:
            self.skipTest("symlinks unavailable")
        result = self.ledger.collect()
        self.assertIn("unsafe_source", result["errors"])
        self.assertEqual(result["events_inserted"], 0)


    def test_report_carries_prompt_cache_sums_for_v3_events(self):
        read = self.event(1, provider="openrouter", reported_model="vendor/m",
                          schema_version=3, cache_read_tokens=400, cache_creation_tokens=60)
        self.ledger.ingest(self.session, [read])
        rows = self.ledger.report("day", self.now)["rows"]
        self.assertEqual(rows[0]["cache_read_tokens"], 400)
        self.assertEqual(rows[0]["cache_creation_tokens"], 60)
        # v1/v2 producers do not report cache fields: the sums must stay None, not zero.
        plain = self.event(2, provider="openrouter", reported_model="vendor/m", schema_version=2)
        self.ledger.ingest(self.session, [plain])
        rows = self.ledger.report("day", self.now)["rows"]
        self.assertEqual(rows[0]["cache_read_tokens"], 400)

    def test_cache_sample_counts_distinguish_zero_missing_and_partial_reports(self):
        common = {"provider": "local", "reported_model": "fixture"}
        self.ledger.ingest(self.session, [
            self.event(1, **common, schema_version=2),
            self.event(2, **common, schema_version=3, cache_read_tokens=0, cache_creation_tokens=None),
            self.event(3, **common, schema_version=3, cache_read_tokens=40, cache_creation_tokens=0),
        ])
        for period in ("day", "week", "month"):
            row, = self.ledger.report(period, self.now)["rows"]
            self.assertEqual(row["requests"], 3)
            self.assertEqual((row["cache_read_tokens"], row["cache_read_samples"]), (40, 2))
            self.assertEqual((row["cache_creation_tokens"], row["cache_creation_samples"]), (0, 1))


class LedgerRetentionTests(unittest.TestCase):
    """Rows past the retention window are retired; without a bound the ledger grows forever."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ledger = UsageLedger(self.root)
        self.addCleanup(self.ledger.close_scan)
        self.session = str(uuid.uuid4())
        self.now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)

    def event(self, seq, timestamp):
        return {"instance_id": self.session, "event_seq": seq, "timestamp": timestamp,
                "provider": "cli", "requested_model": "synthetic-model", "reported_model": None,
                "usage_measured": True, "input_tokens": 1, "output_tokens": 1,
                "status": "ok", "elapsed_ms": 1.0}

    def count(self):
        db = self.ledger._connect(create=False)
        try:
            return db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        finally:
            db.close()

    def test_events_older_than_the_window_are_retired_on_ingest(self):
        stale = (self.now - dt.timedelta(days=500)).isoformat()
        self.ledger.ingest(self.session, [self.event(1, stale), self.event(2, self.now.isoformat())])
        self.assertEqual(self.count(), 1, "only the in-window event survives")

    def test_a_zero_window_keeps_every_event(self):
        with patch.dict(os.environ, {"ROUTE_LEDGER_RETENTION_DAYS": "0"}):
            self.ledger.ingest(self.session,
                               [self.event(1, (self.now - dt.timedelta(days=900)).isoformat())])
        self.assertEqual(self.count(), 1)

    def test_an_invalid_override_falls_back_to_the_default(self):
        with patch.dict(os.environ, {"ROUTE_LEDGER_RETENTION_DAYS": "not-a-number"}):
            self.ledger.ingest(self.session, [self.event(1, self.now.isoformat())])
        self.assertEqual(self.count(), 1)


class LedgerBatchTests(unittest.TestCase):
    """One batch is one lookup plus one executemany, with the same conflict semantics."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ledger = UsageLedger(self.root)
        self.addCleanup(self.ledger.close_scan)
        self.session = str(uuid.uuid4())
        self.now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)

    def event(self, seq, elapsed=1.0):
        return {"instance_id": self.session, "event_seq": seq, "timestamp": self.now.isoformat(),
                "provider": "cli", "requested_model": "synthetic-model", "reported_model": None,
                "usage_measured": True, "input_tokens": 1, "output_tokens": 1,
                "status": "ok", "elapsed_ms": elapsed}

    def count(self):
        db = self.ledger._connect(create=False)
        try:
            return db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        finally:
            db.close()

    def test_a_full_batch_inserts_once_and_stays_idempotent(self):
        batch = [self.event(seq) for seq in range(1, 513)]
        self.assertEqual(self.ledger.ingest(self.session, batch), {"inserted": 512, "duplicates": 0})
        self.assertEqual(self.ledger.ingest(self.session, batch), {"inserted": 0, "duplicates": 512})

    def test_a_changed_row_is_still_a_conflict_and_rolls_back(self):
        self.ledger.ingest(self.session, [self.event(1), self.event(2)])
        with self.assertRaisesRegex(LedgerError, "event_conflict"):
            self.ledger.ingest(self.session, [self.event(1, elapsed=99.0), self.event(3)])
        self.assertEqual(self.count(), 2, "the rejected batch must not leave a partial row")

    def test_duplicates_inside_one_batch_are_not_inserted_twice(self):
        result = self.ledger.ingest(self.session, [self.event(1), self.event(1), self.event(2)])
        self.assertEqual(result, {"inserted": 2, "duplicates": 1})


if __name__ == "__main__":
    unittest.main()
