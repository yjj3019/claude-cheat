# SPDX-License-Identifier: MIT
"""Dashboard aggregation runs on synthetic logs and transcripts only."""
import contextlib
import importlib.util
import inspect
import io
import http.client
import json
import os
import re
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SPEC = importlib.util.spec_from_file_location(
    "route_dashboard", Path(__file__).resolve().parents[1] / "routeDashboard.py")
dash = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(dash)
VERSION_SPEC = importlib.util.spec_from_file_location(
    "route_version_test", Path(__file__).resolve().parents[1] / "routeVersion.py")
route_version = importlib.util.module_from_spec(VERSION_SPEC)
VERSION_SPEC.loader.exec_module(route_version)
# Attention state is user data; never let tests write the real dashboard state file.
_ATTENTION_TMP = tempfile.TemporaryDirectory()
dash.ATTENTION_FILE = Path(_ATTENTION_TMP.name) / ".dashboard-attention.json"


def route_line(stamp, payload):
    return f"{stamp} {json.dumps(payload)}\n"


class PlanDetailTests(unittest.TestCase):
    def test_future_reasons_count_toward_other(self):
        details = {"future_a": 2, "future_b": 3, "other": 1, "new_schema": 4}
        result = dash._plan_comparison({"planBlockerDetails": details})
        self.assertEqual(result["plan_blocker_details"], {"other": 6, "new_schema": 4})


class SnapshotErrorRedactionTests(unittest.TestCase):
    def test_refresh_error_never_exposes_exception_text(self):
        state = {"data": {"fixture": True}, "error": None, "reported": None}
        stderr = io.StringIO()
        with mock.patch.object(dash, "_SNAPSHOT", state), \
                mock.patch.object(dash, "snapshot", side_effect=RuntimeError("private-synthetic-marker")), \
                mock.patch.object(dash.time, "sleep", side_effect=KeyboardInterrupt), \
                contextlib.redirect_stderr(stderr):
            with self.assertRaises(KeyboardInterrupt):
                dash._refresh_loop(1)
            self.assertNotIn("private-synthetic-marker", json.dumps(dash.cached_snapshot()))
        self.assertNotIn("private-synthetic-marker", stderr.getvalue())
        self.assertIn("Snapshot refresh failed", stderr.getvalue())


class ResponseDisconnectTests(unittest.TestCase):
    def handler(self):
        handler = object.__new__(dash.Handler)
        handler.headers = {"host": "127.0.0.1:8787"}
        handler.path = "/api/snapshot"
        handler.close_connection = False
        handler.send_response = mock.Mock()
        handler.send_header = mock.Mock()
        handler.end_headers = mock.Mock()
        handler.wfile = mock.Mock()
        return handler

    def test_snapshot_disconnect_does_not_attempt_a_second_response(self):
        for error in (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            for stage in ("headers", "body"):
                with self.subTest(error=error.__name__, stage=stage):
                    handler = self.handler()
                    target = handler.end_headers if stage == "headers" else handler.wfile.write
                    target.side_effect = error("client disconnected")
                    with mock.patch.object(dash, "cached_snapshot", return_value={}):
                        handler.do_GET()
                    handler.send_response.assert_called_once_with(200)
                    self.assertTrue(handler.close_connection)
                    if stage == "headers":
                        handler.wfile.write.assert_not_called()

    def test_snapshot_failure_still_returns_500(self):
        handler = self.handler()
        with mock.patch.object(dash, "cached_snapshot", side_effect=ValueError("invalid snapshot")):
            handler.do_GET()
        handler.send_response.assert_called_once_with(500)
        self.assertEqual(json.loads(handler.wfile.write.call_args.args[0]),
                         {"error": "snapshot_failed"})

    def test_unrelated_io_error_is_not_suppressed(self):
        handler = self.handler()
        handler.wfile.write.side_effect = OSError("unexpected I/O failure")
        with self.assertRaises(OSError):
            handler._send(200, "application/json", "{}")


class RouteLogTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log = self.root / ".route.log"
        self.enterContext(mock.patch.object(dash, "ROUTE_LOG", self.log))

    def test_stream_failure_counts_once_in_each_window_and_instance(self):
        now = datetime(2026, 10, 25, 3, 0, tzinfo=timezone.utc)
        base = {"provider": "local", "instanceId": "abcd1234abcd1234"}
        events = [{**base, "event": "route_selected"},
                  {**base, "event": "stream_broken", "category": "validation", "validation": "duplicate_tool_id"}]
        self.log.write_text("".join(route_line(now.isoformat(), e) for e in events), encoding="utf-8")
        state = dash.routing_state(dash.parse_route_log(), now=now)
        for window in (state, state["short"]):
            self.assertEqual(window["failures"], [("validation:duplicate_tool_id", 1)])
            self.assertEqual(window["providers"]["local"]["failures"], 1)
            self.assertEqual(window["counts"]["external"], 1)
        self.assertEqual(state["instances"][0]["failures"], 1)

    def test_recent_cli_backend_diagnostic_is_allowlisted(self):
        now = datetime(2026, 10, 25, 3, 0, tzinfo=timezone.utc)
        event = {"ts": now.isoformat(), "event": "cli_mode_rejected", "provider": "cli",
                 "reason": "fallback", "detail": "invalid_request", "backend_code": "unsupported_request"}
        recent = dash.routing_state([event], now=now)["recent"]
        self.assertEqual(recent[0]["backend_code"], "unsupported_request")
        for unsafe in ("synthetic-secret", "sk-ant-secret", [], None):
            with self.subTest(unsafe=unsafe):
                recent = dash.routing_state([{**event, "backend_code": unsafe}], now=now)["recent"]
                self.assertNotIn("backend_code", recent[0])
                self.assertNotIn("synthetic-secret", json.dumps(recent))
        other = dash.routing_state([{**event, "provider": "local"}], now=now)["recent"]
        self.assertNotIn("backend_code", other[0])

    def test_state_tracks_the_newest_decision_and_idles_out(self):
        now = datetime(2026, 10, 25, 3, 0, 0, tzinfo=timezone.utc)
        self.log.write_text(
            f"{now.isoformat().replace('+00:00', 'Z')} --- proxy start ---\n"
            + route_line((now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
                         {"event": "route_selected", "provider": "openrouter", "reason": "replacement"})
            + route_line((now - timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
                         {"event": "route_selected", "provider": "plan", "reason": "native_feature",
                          "detail": "plan_model", "model": "claude-opus-5-5"}),
            encoding="utf-8")
        state = dash.routing_state(dash.parse_route_log(), now=now)
        self.assertEqual(state["state"], "plan")
        self.assertEqual(state["counts"], {"external": 1, "plan": 1})
        self.assertEqual(state["plan_reasons"], [("native_feature:plan_model", 1)])
        self.assertEqual(state["last"]["model"], "claude-opus-5-5")
        self.assertEqual(state["models"], [("plan:claude-opus-5-5", 1)])
        self.assertEqual(state["short"]["models"], [("plan:claude-opus-5-5", 1)])
        self.assertEqual(state["proxy_started_at"], now.isoformat().replace("+00:00", "Z"))
        self.assertIsNotNone(state["last"]["age_seconds"])

        later = now + timedelta(minutes=6)
        self.assertEqual(dash.routing_state(dash.parse_route_log(), now=later)["state"], "idle")

    def test_routing_windows_parse_each_event_once_and_keep_boundaries(self):
        now = datetime(2026, 10, 25, 3, 0, 0, tzinfo=timezone.utc)
        events = [{"ts": (now - timedelta(minutes=minutes)).isoformat(), "event": "route_selected",
                   "provider": "local", "reason": "replacement"} for minutes in (0, 10, 11, 60, 61)]
        events += [{"ts": "invalid", "event": "circuit_open"},
                   {"ts": (now - timedelta(seconds=1)).isoformat(), "event": "request_shape", "family": "sonnet"}]
        original = dash._age_seconds
        with mock.patch.object(dash, "_age_seconds", wraps=original) as age:
            state = dash.routing_state(events, now=now)
        self.assertEqual(age.call_count, len(events) + 1)
        self.assertEqual(state["counts"]["external"], 4)
        self.assertEqual(state["short"]["counts"]["external"], 2)
        self.assertEqual(state["shapes"]["total"], 1)
        self.assertEqual(state["circuit_opens"], 0)

    def test_fallback_categories_keep_combined_reason_counts(self):
        now = datetime(2026, 10, 25, 3, 0, 0, tzinfo=timezone.utc)
        events = [{"ts": now.isoformat(), "event": "route_selected", "provider": "plan",
                   "reason": "fallback", "detail": detail} for detail in ("request", "transient")]
        state = dash.routing_state(events, now=now)
        self.assertEqual(state["plan_reasons"], [("fallback", 2)])
        self.assertEqual(state["last"]["detail"], "transient")
        self.assertIn("fallback", dash.REASON_HELP)

    def test_failures_and_circuit_opens_are_counted_inside_the_window_only(self):
        now = datetime(2026, 10, 25, 3, 0, 0, tzinfo=timezone.utc)
        stamp = lambda minutes: (now - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")
        self.log.write_text(
            route_line(stamp(2), {"event": "external_attempt_failed", "provider": "openrouter",
                                  "status": 400, "validation": "invalid_message"})
            + route_line(stamp(1), {"event": "circuit_open", "provider": "openrouter"})
            + route_line(stamp(120), {"event": "external_attempt_failed", "provider": "openrouter",
                                      "status": 500}),
            encoding="utf-8")
        state = dash.routing_state(dash.parse_route_log(), now=now)
        self.assertEqual(state["failures"], [("400:invalid_message", 1)])
        self.assertEqual(state["circuit_opens"], 1)

    def test_malformed_lines_are_ignored(self):
        self.log.write_text(
            # A planted line with a bogus stamp must not become an event: the parser
            # proves the stamp parses as ISO-8601 before trusting anything else.
            "not-a-timestamp {\"event\": \"route_selected\", \"provider\": \"plan\"}\n"
            "2026-10-25T02:00:00Z {broken json\n"
            "2026-10-25T02:00:00Z --- proxy start ---\n"
            "2026-10-25T03:00:00Z --- proxy start code=2026-10-25T02:30:00.000Z ---\n",
            encoding="utf-8")
        events = dash.parse_route_log()
        self.assertEqual([event["event"] for event in events],
                         ["proxy_start", "proxy_start"])
        self.assertNotIn("code", events[0])
        self.assertEqual(events[1]["code"], "2026-10-25T02:30:00.000Z")
        state = dash.routing_state(events)
        self.assertEqual(state["proxy_code"], "2026-10-25T02:30:00.000Z")

    def test_a_planted_line_cannot_forge_session_evidence(self):
        # Audit Info: every event's ts must parse as ISO-8601. A line with a non-ISO
        # stamp would otherwise become an event that steers session boundaries.
        now = datetime(2026, 10, 25, 3, 0, 0, tzinfo=timezone.utc)
        self.log.write_text(
            "bogus}stamp " + json.dumps({"event": "route_selected", "provider": "openrouter"}) + "\n"
            + route_line(now.isoformat(), {"event": "route_selected", "provider": "openrouter"}),
            encoding="utf-8")
        events = dash.parse_route_log()
        self.assertEqual(len(events), 1, "the planted line must not become an event")
        self.assertEqual(events[0]["event"], "route_selected")
        state = dash.routing_state(events, now=now)
        self.assertEqual(state["state"], "external")
        now = datetime(2026, 10, 25, 3, 0, 0, tzinfo=timezone.utc)
        old = {"event": "route_selected", "provider": "openrouter", "model": "vendor/old",
               "ts": (now - timedelta(seconds=2)).isoformat()}
        start = {"event": "proxy_start", "ts": now.isoformat()}
        state = dash.routing_state([old, start], now=now)
        self.assertEqual(state["state"], "unknown")
        self.assertIsNone(state["last"])
        self.assertEqual(state["proxy_started_at"], start["ts"])
        self.assertEqual(state["counts"]["external"], 1)  # Historical window remains intact.
        current = {"event": "route_selected", "provider": "local", "model": "new-local",
                   "ts": now.isoformat()}
        state = dash.routing_state([old, start, current], now=now)
        self.assertEqual(state["last"]["provider"], "local")
        self.assertEqual(state["last"]["model"], "new-local")

    def test_missing_log_reports_unknown_state(self):
        self.assertEqual(dash.parse_route_log(), [])
        state = dash.routing_state([])
        self.assertEqual(state["state"], "unknown")
        self.assertIsNone(state["last"])
        self.assertEqual(state["models"], [])

    def test_events_without_a_model_keep_the_totals(self):
        now = datetime(2026, 10, 25, 3, 0, 0, tzinfo=timezone.utc)
        self.log.write_text(
            route_line(now.isoformat().replace("+00:00", "Z"),
                       {"event": "route_selected", "provider": "openrouter", "reason": "replacement"})
            + route_line(now.isoformat().replace("+00:00", "Z"),
                         {"event": "route_selected", "provider": "openrouter", "reason": "replacement",
                          "model": "x" * 500}),
            encoding="utf-8")
        state = dash.routing_state(dash.parse_route_log(), now=now)
        self.assertEqual(state["counts"]["external"], 2)
        # Legacy lines have no model, and an oversized identifier is ignored rather than shown.
        self.assertEqual(state["models"], [])
        self.assertIsNone(state["last"]["model"])


class CurrentRoutingTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 10, 28, 6, 10, tzinfo=timezone.utc)
        self.started = self.now - timedelta(minutes=5)
        self.session = {"provider": "local", "started": self.started.isoformat()}
        self.metrics = {"startedAt": self.started.isoformat(), "configuration": {
            "provider": "local", "model": "fixture-loaded", "alternate": None},
            "requests": 7, "routes": {"external": 0, "plan": 7},
            "last": {"ts": (self.now - timedelta(seconds=2)).isoformat(), "route": "plan",
                     "reason": "native_feature", "status": 200, "outcome": "ok"}}

    def event(self, when, provider="plan", model="historical-model"):
        return {"ts": when.isoformat(), "event": "route_selected", "provider": provider,
                "reason": "replacement" if provider == "local" else "native_feature", "model": model}

    def test_timestamp_order_does_not_use_clamped_durations(self):
        older = (self.started - timedelta(days=2)).isoformat()
        self.assertEqual(dash._seconds_between(self.started.isoformat(), older), 0)
        self.assertFalse(dash._in_session(older, self.started.isoformat(), self.now))
        self.assertTrue(dash._in_session(self.started.isoformat(), self.started.isoformat(), self.now))
        self.assertFalse(dash._in_session((self.now + timedelta(seconds=1)).isoformat(), self.started.isoformat(), self.now))

    def test_live_plan_route_replaces_a_previous_sessions_log_and_hash(self):
        events = [{"ts": (self.started - timedelta(days=2)).isoformat(), "event": "proxy_start", "hash": "old-hash"},
                  self.event(self.started - timedelta(minutes=1))]
        routing = dash._current_routing(events, self.session, self.metrics, now=self.now)
        self.assertEqual(routing["state"], "plan")
        self.assertEqual(routing["last"]["ts"], self.metrics["last"]["ts"])
        self.assertEqual(routing["last"]["provider"], "plan")
        self.assertIsNone(routing["last"]["model"], "metrics do not report the actual Plan model")
        self.assertIsNone(routing["proxy_hash"])
        self.assertEqual(routing["proxy_started_at"], self.metrics["startedAt"])
        with mock.patch.object(dash, "code_modified_at", return_value=self.started - timedelta(hours=1)):
            self.assertFalse(dash.proxy_stale(routing))

    def test_cumulative_counters_are_not_fabricated_as_windowed_log_counts(self):
        events = [self.event(self.started - timedelta(minutes=1)),
                  self.event(self.now - timedelta(seconds=4))]
        routing = dash._current_routing(events, self.session, self.metrics, now=self.now)
        self.assertEqual(routing["counts"], {"external": 0, "plan": 1})
        self.assertEqual(routing["short"]["counts"], {"external": 0, "plan": 1})
        self.assertEqual(len(routing["recent"]), 1)
        self.assertEqual(self.metrics["requests"], 7)

    def test_newer_log_evidence_is_not_overwritten_by_older_completed_metrics(self):
        event = self.event(self.now - timedelta(seconds=1), provider="local", model="fixture-loaded")
        routing = dash._current_routing([event], self.session, self.metrics, now=self.now)
        self.assertEqual(routing["last"]["model"], "fixture-loaded")
        self.assertEqual(routing["state"], "external")

    def test_unknown_or_future_live_routes_do_not_become_plan(self):
        for route, stamp in (("none", self.now.isoformat()),
                             ("plan", (self.now + timedelta(seconds=1)).isoformat())):
            with self.subTest(route=route):
                self.metrics["last"].update(route=route, ts=stamp)
                routing = dash._current_routing([self.event(self.started - timedelta(minutes=1))],
                                                self.session, self.metrics, now=self.now)
                self.assertEqual(routing["state"], "unknown")
                self.assertIsNone(routing["last"])

    def test_single_external_model_is_reported_but_dual_model_is_not_guessed(self):
        self.metrics["last"].update(route="external", reason="replacement")
        routing = dash._current_routing([], self.session, self.metrics, now=self.now)
        self.assertEqual(routing["last"]["model"], "fixture-loaded")
        self.metrics["configuration"]["alternate"] = {"provider": "openrouter", "model": "other-model"}
        routing = dash._current_routing([], self.session, self.metrics, now=self.now)
        self.assertIsNone(routing["last"]["model"])
        self.assertIsNone(routing["last"]["provider"])

    def test_fallback_failure_detail_is_restricted_to_known_categories(self):
        self.metrics["last"].update(reason="fallback", fallbackFailure="rate_limit")
        routing = dash._current_routing([], self.session, self.metrics, now=self.now)
        self.assertEqual(routing["last"]["detail"], "rate_limit")
        self.metrics["last"]["fallbackFailure"] = "secret-response"
        routing = dash._current_routing([], self.session, self.metrics, now=self.now)
        self.assertIsNone(routing["last"]["detail"])

    def test_failed_external_request_is_not_described_as_success(self):
        self.metrics["last"].update(route="external", reason="replacement", status=503, outcome="failed")
        routing = dash._current_routing([], self.session, self.metrics, now=self.now)
        summary = dash.summary_line(routing, dash._empty_usage(), {"ok": False}, [], live=True)
        self.assertIn("최근 요청 실패", summary)
        self.assertNotIn("정상 처리", summary)

    def test_current_openrouter_startup_hash_is_retained(self):
        self.session["provider"] = "openrouter"
        event = {"ts": (self.started - timedelta(milliseconds=20)).isoformat(),
                 "event": "proxy_start", "hash": "current-hash"}
        routing = dash._current_routing([event], self.session, self.metrics, now=self.now)
        self.assertEqual(routing["proxy_hash"], "current-hash")


class SessionScanTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.projects = self.root / "projects"
        self.session = self.projects / "D--project" / "abc12345-0000.jsonl"
        self.session.parent.mkdir(parents=True)
        self.enterContext(mock.patch.object(dash, "_SESSIONS", {}))

    def append(self, records):
        with self.session.open("a", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record) + "\n")

    def assistant(self, message_id, model="claude-sonnet-5-5", stamp="2026-10-25T02:10:00.000Z",
                  tokens=(10, 2, 0, 4)):
        return {"type": "assistant", "timestamp": stamp,
                "message": {"id": message_id, "model": model,
                            "usage": {"input_tokens": tokens[0], "output_tokens": tokens[1],
                                      "cache_read_input_tokens": tokens[2],
                                      "cache_creation_input_tokens": tokens[3]}}}

    def test_provider_split_and_token_totals(self):
        self.append([self.assistant("msg_011ABC"), self.assistant("msg_other"),
                     {"type": "user", "timestamp": "2026-10-25T02:10:01.000Z", "message": {}}])
        # The dashboard buckets by local time, so the scan clock is derived from the
        # record's own instant: CI runs in UTC while a developer machine is often KST.
        record = datetime(2026, 10, 25, 2, 10, tzinfo=timezone.utc)
        now = datetime.fromtimestamp(record.timestamp()) + timedelta(seconds=30)
        hour = now.strftime("%Y-%m-%dT%H")
        usage = dash.scan_sessions(projects=self.projects, now=now)
        self.assertEqual(usage["totals"]["plan"], [10, 2, 0, 4])
        self.assertEqual(usage["totals"]["external"], [10, 2, 0, 4])
        self.assertEqual(usage["session_count"], 1)
        row = usage["sessions"][0]
        self.assertEqual((row["turns"], row["plan"], row["external"]), (2, 1, 1))
        self.assertEqual(row["models"], [("claude-sonnet-5-5", 2)])
        self.assertEqual(usage["today"]["external"], [10, 2, 0, 4])
        self.assertEqual(usage["current_hour"], hour)
        self.assertEqual(len(usage["timeline"]), 24)
        self.assertEqual(usage["timeline"][-1]["hour"], hour)
        self.assertEqual(usage["timeline"][-1]["external"], {"turns": 1, "tokens": [10, 2, 0, 4]})
        self.assertEqual(usage["timeline"][-1]["plan"], {"turns": 1, "tokens": [10, 2, 0, 4]})
        self.assertIsNone(usage["cost_usd"])

    def test_estimated_cost_uses_external_tokens_and_model_rates(self):
        self.append([self.assistant("msg_other", tokens=(1_000_000, 1_000_000, 1_000_000, 0)),
                     self.assistant("msg_011ABC", tokens=(5, 5, 5, 5))])
        pricing = {"ok": True, "prompt": 0.00000015, "completion": 0.0000006,
                   "cache_read": 0.000000003, "cache_write": 0.0000009}
        usage = dash.scan_sessions(projects=self.projects, now=datetime(2026, 10, 25, 11, 0), pricing=pricing)
        # Only replacement tokens cost money on OpenRouter.
        self.assertAlmostEqual(usage["cost_usd"], 0.15 + 0.6 + 0.003, places=6)
        self.assertAlmostEqual(usage["sessions"][0]["cost_usd"], 0.15 + 0.6 + 0.003, places=6)
        # A plan-only session has no OpenRouter cost.
        self.assertEqual(dash._session_cost(usage["today"]["plan"], pricing),
                         5 * 0.00000015 + 5 * 0.0000006 + 5 * 0.000000003 + 5 * 0.0000009)

    def test_appended_lines_are_counted_once_and_other_days_excluded(self):
        self.append([self.assistant("msg_other")])
        first = dash.scan_sessions(projects=self.projects, now=datetime(2026, 10, 25, 11, 0))
        self.assertEqual(first["totals"]["external"], [10, 2, 0, 4])
        again = dash.scan_sessions(projects=self.projects, now=datetime(2026, 10, 25, 11, 0))
        self.assertEqual(again["totals"]["external"], [10, 2, 0, 4], "re-scan must not double count")
        self.append([self.assistant("msg_other2", tokens=(1, 1, 0, 0))])
        third = dash.scan_sessions(projects=self.projects, now=datetime(2026, 10, 25, 11, 0))
        self.assertEqual(third["totals"]["external"], [11, 3, 0, 4])
        # Pin the fixture mtime to the simulated scan clock.
        stamp = datetime(2026, 10, 25, 11, 0).timestamp()
        os.utime(self.session, (stamp, stamp))
        older = dash.scan_sessions(projects=self.projects, now=datetime(2026, 11, 25, 11, 0))
        self.assertEqual(older["session_count"], 0)

    def test_partial_trailing_line_waits_for_completion(self):
        with self.session.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(self.assistant("msg_other")) [:40])
        usage = dash.scan_sessions(projects=self.projects, now=datetime(2026, 10, 25, 11, 0))
        self.assertEqual(usage["session_count"], 0)
        with self.session.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(self.assistant("msg_other"))[40:] + "\n")
        usage = dash.scan_sessions(projects=self.projects, now=datetime(2026, 10, 25, 11, 0))
        self.assertEqual(usage["totals"]["external"], [10, 2, 0, 4])

    def test_missing_projects_directory_yields_empty_usage(self):
        usage = dash.scan_sessions(projects=self.root / "absent", now=datetime(2026, 10, 25, 11, 0))
        self.assertEqual(usage["session_count"], 0)
        self.assertEqual(usage["totals"]["external"], [0, 0, 0, 0])


class CostProvenanceTests(unittest.TestCase):
    NOW = datetime(2026, 10, 25, 11, 0)
    RATES = {"ok": True, "prompt": 0.000003, "completion": 0.000015,
             "cache_read": 0.0000003, "cache_write": 0.00000375,
             "cache_write_1h": 0.000006,
             "pricing_version": "abc123def456",
             "fetched_at": "2026-10-25T02:00:00+00:00",
             "normalized_model": "claude-sonnet-4-5"}

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.projects = self.root / "projects"
        self.session = self.projects / "D--project" / "cost.jsonl"
        self.session.parent.mkdir(parents=True)
        self.enterContext(mock.patch.object(dash, "_SESSIONS", {}))
        self.enterContext(mock.patch.object(dash, "_CLAIM_OWNER", {}, create=True))
        self.enterContext(mock.patch.object(
            dash, "USAGE_CACHE_FILE", self.root / ".usage-cache.json"))
        dash._USAGE_CACHE["key"] = None

    def append(self, records):
        with self.session.open("a", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record) + "\n")
        dash._USAGE_CACHE["key"] = None

    def assistant(self, message_id="msg_other", model="claude-sonnet-4-5-20250929",
                  tokens=(10, 2, 0, 0), cache_1h=None, stamp="2026-10-25T02:10:00.000Z"):
        usage = {"input_tokens": tokens[0], "output_tokens": tokens[1],
                 "cache_read_input_tokens": tokens[2],
                 "cache_creation_input_tokens": tokens[3]}
        if cache_1h is not None:
            usage["cache_creation"] = {"ephemeral_1h_input_tokens": cache_1h,
                                       "ephemeral_5m_input_tokens": tokens[3] - cache_1h}
        return {"type": "assistant", "timestamp": stamp,
                "message": {"id": message_id, "model": model, "usage": usage}}

    def scan(self, pricing=None):
        return dash.scan_sessions(projects=self.projects, now=self.NOW, pricing=pricing)

    def opener(self, payload):
        body = io.BytesIO(json.dumps(payload).encode())
        opener = mock.Mock()
        opener.open.return_value.__enter__ = mock.Mock(return_value=mock.Mock(read=lambda *_: body.read()))
        opener.open.return_value.__exit__ = mock.Mock(return_value=False)
        return opener

    def test_model_ids_are_normalized_like_orca(self):
        cases = {
            "claude-sonnet-4-5-20250929": "claude-sonnet-4-5",
            "claude-3-5-sonnet-20241022": "claude-sonnet-3-5",
            "anthropic/claude-sonnet-4.5": "claude-sonnet-4-5",
            "CLAUDE-HAIKU-3-5": "claude-haiku-3-5",
            "claude-sonnet-4-5-1m": "claude-sonnet-4-5",
            "model_placeholder_m26": "claude-opus-4-6",
            "vendor/some-model-2025-09-29": "vendor/some-model",
            "vendor/model": "vendor/model",
        }
        for raw, expected in cases.items():
            self.assertEqual(dash.normalize_model_id(raw), expected, raw)
        for empty in (None, "", "   ", 7):
            self.assertIsNone(dash.normalize_model_id(empty))

    def test_pricing_lookup_normalizes_the_catalog_row(self):
        payload = {"data": [{"id": "anthropic/claude-sonnet-4.5",
                             "pricing": {"prompt": "0.000003", "completion": "0.000015",
                                         "input_cache_read": "0.0000003",
                                         "input_cache_write": "0.00000375",
                                         "input_cache_write_1h": "0.000006"}}]}
        cache = {"at": 0.0, "data": None}
        with mock.patch.object(dash.urllib.request, "build_opener",
                               return_value=self.opener(payload)):
            result = dash.model_pricing("sk-or-synthetic", "anthropic/claude-sonnet-4.5-20250929",
                                        cache=cache, now=10.0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["normalized_model"], "claude-sonnet-4-5")
        self.assertAlmostEqual(result["cache_write_1h"], 0.000006)
        self.assertRegex(result["pricing_version"], r"^[0-9a-f]{12}$")
        self.assertTrue(result["fetched_at"].endswith("+00:00"))

    def test_an_unpriced_model_is_unknown_not_zero(self):
        self.append([self.assistant(tokens=(100, 10, 0, 0))])
        usage = self.scan(pricing={"ok": False, "error": "model_not_found"})
        self.assertIsNone(usage["cost_usd"])
        self.assertIsNone(usage["today_cost_usd"])
        cost = usage["cost"]
        self.assertEqual(cost["status"], "unknown")
        self.assertIsNone(cost["estimated_usd"])
        self.assertEqual(cost["buckets"]["estimated"]["tokens"], [0, 0, 0, 0])
        self.assertEqual(cost["buckets"]["unknown"]["tokens"], [100, 10, 0, 0])
        self.assertEqual(cost["buckets"]["included"]["tokens"], [0, 0, 0, 0])
        self.assertEqual(usage["sessions"][0]["cost_status"], "unknown")
        self.assertIsNone(usage["sessions"][0]["cost_usd"])

    def test_plan_usage_is_included_not_estimated(self):
        self.append([self.assistant(message_id="msg_011ABC", tokens=(10, 2, 0, 4))])
        usage = self.scan(pricing=self.RATES)
        self.assertEqual(usage["totals"]["plan"], [10, 2, 0, 4])
        self.assertEqual(usage["cost_usd"], 0.0)
        self.assertEqual(usage["cost"]["status"], "included")
        self.assertEqual(usage["cost"]["buckets"]["included"]["tokens"], [10, 2, 0, 4])
        self.assertEqual(usage["cost"]["buckets"]["estimated"]["tokens"], [0, 0, 0, 0])
        self.assertEqual(usage["sessions"][0]["cost_status"], "included")
        self.assertEqual(usage["sessions"][0]["cost_usd"], 0.0)

    def test_cache_rate_excludes_unknown_and_deduplicates_later_measurements(self):
        unknown = self.assistant("msg_partial", tokens=(100, 2, 0, 0))
        del unknown["message"]["usage"]["cache_read_input_tokens"]
        self.append([unknown])
        self.assertIsNone(self.scan()["today_external_cache_hit_percent"])
        zero = self.assistant("msg_zero", tokens=(20, 2, 0, 0))
        self.append([zero])
        self.assertEqual(self.scan()["today_external_cache_hit_percent"], 0)
        measured = self.assistant("msg_measured", tokens=(10, 2, 60, 10))
        self.append([measured, measured, unknown])
        self.assertEqual(self.scan()["today_external_cache_hit_percent"], 60)
        completed = self.assistant("msg_partial", tokens=(100, 2, 100, 0))
        self.append([completed, completed])
        self.assertAlmostEqual(self.scan()["today_external_cache_hit_percent"], 16000 / 300)

    def test_cache_write_ttl_split_is_separated_and_priced(self):
        self.append([self.assistant(tokens=(10, 2, 0, 100), cache_1h=60)])
        usage = self.scan(pricing=self.RATES)
        # The four compatible token axes stay untouched; the 1h share is a new axis.
        self.assertEqual(usage["totals"]["external"], [10, 2, 0, 100])
        self.assertEqual(usage["cache_write_1h"]["external"], 60)
        self.assertEqual(usage["today_cache_write_1h"]["external"], 60)
        row = usage["sessions"][0]
        self.assertEqual(row["cache_write_1h"], {"external": 60, "plan": 0})
        expected = 10 * 0.000003 + 2 * 0.000015 + 40 * 0.00000375 + 60 * 0.000006
        self.assertAlmostEqual(usage["cost_usd"], expected, places=9)
        self.assertAlmostEqual(row["cost_usd"], expected, places=9)
        self.assertEqual(usage["cost"]["cache_write_1h_rate"], "explicit")

    def test_cache_write_1h_falls_back_to_the_standard_rate(self):
        self.append([self.assistant(tokens=(0, 0, 0, 100), cache_1h=60)])
        pricing = dict(self.RATES)
        pricing.pop("cache_write_1h")
        usage = self.scan(pricing=pricing)
        self.assertAlmostEqual(usage["cost_usd"], 100 * pricing["cache_write"], places=9)
        self.assertEqual(usage["cost"]["cache_write_1h_rate"], "fallback")

    def test_cost_buckets_partition_the_totals(self):
        self.append([self.assistant(message_id="msg_other", tokens=(10, 2, 0, 4), cache_1h=4),
                     self.assistant(message_id="msg_011ABC", tokens=(5, 1, 2, 3), cache_1h=1)])
        usage = self.scan(pricing=self.RATES)
        cost = usage["cost"]
        self.assertEqual(cost["status"], "estimated")
        for index in range(4):
            self.assertEqual(cost["buckets"]["estimated"]["tokens"][index]
                             + cost["buckets"]["unknown"]["tokens"][index],
                             usage["totals"]["external"][index])
            self.assertEqual(cost["buckets"]["included"]["tokens"][index],
                             usage["totals"]["plan"][index])
        self.assertEqual(cost["buckets"]["estimated"]["cache_write_1h"]
                         + cost["buckets"]["included"]["cache_write_1h"],
                         usage["cache_write_1h"]["external"] + usage["cache_write_1h"]["plan"])
        self.assertEqual(cost["buckets"]["estimated"]["turns"]
                         + cost["buckets"]["included"]["turns"], 2)

    def test_a_malformed_ttl_split_is_ignored_safely(self):
        broken_text = self.assistant(message_id="msg_1", tokens=(1, 1, 0, 10))
        broken_text["message"]["usage"]["cache_creation"] = "nope"
        broken_value = self.assistant(message_id="msg_2", tokens=(1, 1, 0, 10))
        broken_value["message"]["usage"]["cache_creation"] = {"ephemeral_1h_input_tokens": "many"}
        over_limit = self.assistant(message_id="msg_3", tokens=(1, 1, 0, 10), cache_1h=999)
        self.append([broken_text, broken_value, over_limit])
        usage = self.scan(pricing=self.RATES)
        self.assertEqual(usage["totals"]["external"], [3, 3, 0, 30])
        # A split above the cache-write total is clamped to it, never exceeding it.
        self.assertEqual(usage["cache_write_1h"]["external"], 10)

    def test_same_rates_do_not_reuse_another_models_pricing_metadata(self):
        self.append([self.assistant()])
        first = {**self.RATES, "normalized_model": "vendor/first", "pricing_version": "version-1",
                 "fetched_at": "2026-10-25T01:00:00Z"}
        self.assertEqual(self.scan(pricing=first)["cost"]["normalized_model"], "vendor/first")
        second = {**first, "normalized_model": "vendor/second"}
        self.assertEqual(self.scan(pricing=second)["cost"]["normalized_model"], "vendor/second")
        refreshed = {**second, "fetched_at": "2026-10-25T02:00:00Z"}
        self.assertEqual(self.scan(pricing=refreshed)["cost"]["fetched_at"], refreshed["fetched_at"])

    def test_existing_payload_fields_are_unchanged_for_normal_data(self):
        self.append([self.assistant(message_id="msg_other",
                                    tokens=(1_000_000, 1_000_000, 1_000_000, 0)),
                     self.assistant(message_id="msg_011ABC", tokens=(5, 5, 5, 5))])
        pricing = {"ok": True, "prompt": 0.00000015, "completion": 0.0000006,
                   "cache_read": 0.000000003, "cache_write": 0.0000009}
        usage = self.scan(pricing=pricing)
        self.assertEqual(usage["totals"]["external"], [1_000_000, 1_000_000, 1_000_000, 0])
        self.assertEqual(len(usage["sessions"][0]["tokens"]["external"]), 4)
        self.assertEqual(set(usage["timeline"][-1]["external"]), {"turns", "tokens"})
        self.assertAlmostEqual(usage["cost_usd"], 0.15 + 0.6 + 0.003, places=6)
        self.assertAlmostEqual(usage["sessions"][0]["cost_usd"], 0.15 + 0.6 + 0.003, places=6)
        self.assertEqual(usage["sessions"][0]["cost_status"], "estimated")
        self.assertEqual(usage["cost"]["cache_write_1h_rate"], "fallback")

    def test_status_report_exposes_cost_provenance(self):
        with mock.patch.object(dash, "scan_sessions", return_value=dash._empty_usage()), \
             mock.patch.object(dash, "parse_route_log", return_value=[]):
            report = dash.status_report(include_usage=True, offline=True)
        self.assertEqual(report["usage"]["cost"]["status"], "included")
        self.assertIn("cache_write_1h", report["usage"])


class AccountTests(unittest.TestCase):
    def payload(self):
        body = {"data": {"limit": 50, "limit_remaining": 49.5, "limit_reset": "monthly",
                         "is_free_tier": False,
                         "budgets": [{"scope": "key_limit", "spend_usd": 0.5,
                                      "resets_at": "2026-11-01T00:00:00.000Z"}]}}
        return io.BytesIO(json.dumps(body).encode())

    def test_limit_and_spend_are_reported_and_cached(self):
        cache = {"at": 0.0, "data": None}
        opener = mock.Mock()
        opener.open.return_value.__enter__ = mock.Mock(return_value=mock.Mock(read=lambda *_: self.payload().read()))
        opener.open.return_value.__exit__ = mock.Mock(return_value=False)
        with mock.patch.object(dash.urllib.request, "build_opener", return_value=opener) as factory:
            first = dash.account_state("sk-or-synthetic", cache=cache, now=1000.0)
            self.assertTrue(first["ok"])
            self.assertEqual(first["limit_usd"], 50)
            self.assertEqual(first["spent_usd"], 0.5)
            self.assertEqual(first["remaining_usd"], 49.5)
            second = dash.account_state("sk-or-synthetic", cache=cache, now=1030.0)
            self.assertEqual(second, first)
            factory.assert_called_once()
            dash.account_state("sk-or-synthetic", cache=cache, now=1100.0)
            self.assertEqual(factory.call_count, 2)

    def test_missing_key_and_network_errors_stay_safe(self):
        self.assertEqual(dash.account_state("", cache={"at": 0.0, "data": None}, now=1.0)["error"],
                         "configuration_missing")
        opener = mock.Mock()
        opener.open.side_effect = dash.urllib.error.URLError("boom")
        with mock.patch.object(dash.urllib.request, "build_opener", return_value=opener):
            result = dash.account_state("sk-or-synthetic", cache={"at": 0.0, "data": None}, now=1.0)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "connection_failed")
        self.assertNotIn("sk-or-synthetic", json.dumps(result))


class PricingTests(unittest.TestCase):
    def opener(self, payload):
        body = io.BytesIO(json.dumps(payload).encode())
        opener = mock.Mock()
        opener.open.return_value.__enter__ = mock.Mock(return_value=mock.Mock(read=lambda *_: body.read()))
        opener.open.return_value.__exit__ = mock.Mock(return_value=False)
        return opener

    def test_rates_are_parsed_and_cached(self):
        payload = {"data": [{"id": "vendor/model",
                             "pricing": {"prompt": "0.000001", "completion": "0.000002",
                                         "input_cache_read": "0.0000001"}}]}
        cache = {"at": 0.0, "data": None}
        with mock.patch.object(dash.urllib.request, "build_opener",
                               return_value=self.opener(payload)) as factory:
            first = dash.model_pricing("sk-or-synthetic", "vendor/model", cache=cache, now=10.0)
            self.assertTrue(first["ok"])
            self.assertAlmostEqual(first["prompt"], 0.000001)
            self.assertAlmostEqual(first["cache_read"], 0.0000001)
            # Absent token axes stay None in the record: never faked as $0.
            self.assertIsNone(first["cache_write"])
            again = dash.model_pricing("sk-or-synthetic", "vendor/model", cache=cache, now=11.0)
            self.assertEqual(again, first)
            factory.assert_called_once()
            dash.model_pricing("sk-or-synthetic", "vendor/model", cache=cache, now=10.0 + dash.PRICING_TTL + 1)
            self.assertEqual(factory.call_count, 2)

    def test_unknown_model_and_network_failures_stay_safe(self):
        cache = {"at": 0.0, "data": None}
        with mock.patch.object(dash.urllib.request, "build_opener", return_value=self.opener({"data": []})):
            result = dash.model_pricing("sk-or-synthetic", "vendor/missing", cache=cache, now=1.0)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "model_not_found")
        opener = mock.Mock()
        opener.open.side_effect = dash.urllib.error.URLError("boom")
        with mock.patch.object(dash.urllib.request, "build_opener", return_value=opener):
            failed = dash.model_pricing("sk-or-synthetic", "vendor/model",
                                        cache={"at": 0.0, "data": None}, now=1.0)
        self.assertEqual(failed["error"], "connection_failed")
        self.assertNotIn("sk-or-synthetic", json.dumps(failed))


class AlertTests(unittest.TestCase):
    def routing(self, external=0, plan=0, reasons=None, failures=None, circuits=0, state="external"):
        return {"state": state,
                "last": {"reason": "native_feature", "detail": "plan_model"},
                "short": {"minutes": 10,
                          "counts": {"external": external, "plan": plan},
                          "plan_reasons": reasons or [],
                          "failures": failures or [],
                          "circuit_opens": circuits}}

    def test_quiet_replacement_traffic_has_no_alerts(self):
        alerts = dash.build_alerts(self.routing(external=8), {}, {"ok": True, "limit_usd": 50,
                                                                  "remaining_usd": 40}, {"ok": True})
        self.assertEqual(alerts, [])

    def test_spike_circuit_rejection_and_plan_state_are_ordered(self):
        alerts = dash.build_alerts(
            self.routing(external=1, plan=5, reasons=[["native_feature:plan_model", 5]],
                         failures=[["400:invalid_message", 2]], circuits=1, state="plan"),
            {}, {"ok": True, "limit_usd": 50, "remaining_usd": 40}, {"ok": True})
        self.assertEqual([alert["level"] for alert in alerts], ["critical", "warn", "warn", "info"])
        self.assertEqual([alert["title"] for alert in alerts],
                         ["외부 회로 차단", "Plan 우회 급증", "외부 요청 거부", "현재 Plan 경로"])
        self.assertIn("native_feature:plan_model", alerts[1]["detail"])

    def test_low_balance_and_pricing_failure_are_surfaced(self):
        alerts = dash.build_alerts(self.routing(external=3), {},
                                   {"ok": True, "limit_usd": 50, "remaining_usd": 2.0},
                                   {"ok": False, "error": "connection_failed"})
        titles = [alert["title"] for alert in alerts]
        self.assertEqual(titles[0], "OpenRouter 잔액 부족")
        self.assertIn("단가 조회 실패", titles)


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "openclaude.config.yaml"
        self.store = dash.routeConfig.Store(self.path)
        self.store.write_provider("local", {"LOCAL_LLM_URL": "http://127.0.0.1:11434/v1/messages",
                                            "LOCAL_LLM_MODEL": "fixture-local", "LOCAL_LLM_API_KEY": "private-api-key-fixture"})
        self.store.write_provider("routing", {"ROUTE_DEFAULT_PROVIDER": "local"})
        files = {name: {**spec, "path": self.path} for name, spec in dash.CONFIG_FILES.items()}
        self.enterContext(mock.patch.object(dash, "CONFIG_FILES", files))
        self.live = self.enterContext(mock.patch.object(dash, "_live_session", return_value=(None, None)))
        self.enterContext(mock.patch.object(dash, "parse_route_log", return_value=[]))
        self.cache = {"at": time.monotonic(), "data": {}, "error": None}
        self.enterContext(mock.patch.object(dash, "_SNAPSHOT", self.cache))
        for name in ("_http_json", "account_state", "model_pricing", "scan_sessions", "snapshot", "status_report",
                     "save_config", "save_default_provider"):
            self.enterContext(mock.patch.object(dash, name, side_effect=AssertionError("diagnostics must not call " + name)))

    def live_proxy(self, model="fixture-local", configuration=True):
        metrics = {"startedAt": "2026-10-28T00:00:00Z", "requests": 3, "failed": 0,
                   "retries": 0, "circuitOpens": 0}
        if configuration:
            metrics["configuration"] = {"provider": "local", "model": model, "planFallback": True}
        self.live.return_value = ({"provider": "local", "started": "2026-10-28T00:00:00Z"}, metrics)
        return metrics

    def test_read_only_report_distinguishes_settings_from_a_missing_session(self):
        before = self.path.read_bytes()
        report = dash.diagnostics_report()
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["status"], "degraded")
        self.assertTrue(report["read_only"])
        self.assertFalse(report["inference_performed"])
        self.assertEqual(report["capabilities"], {"scope": "configured_model", "source": "not_checked",
                         "tools": "unknown", "vision": "unknown", "thinking": "unknown",
                         "streaming": "unknown", "context_limit": "unknown",
                         "agent_teams": "supported",
                         "tool_roundtrip_evidence": {"status": "not_checked", "scope": "backend_only", "thinking": None}})
        self.assertEqual(report["configuration"]["next_provider"], "local")
        self.assertEqual(report["configuration"]["configured_model"], "fixture-local")
        self.assertFalse(report["session"]["active"])
        self.assertIsNone(report["session"]["loaded_model"])
        self.assertIn("session_not_running", [item["code"] for item in report["checks"]])
        self.assertIn("upstream_not_checked", [item["code"] for item in report["checks"]])
        self.assertEqual(self.path.read_bytes(), before)
        self.live.assert_called_once()
        public = json.dumps(report)
        self.assertNotIn("private-api-key-fixture", public)
        self.assertNotIn("127.0.0.1:11434", public)
        self.assertNotIn(str(self.root), public)

    def test_capabilities_report_probed_thinking_and_agent_teams(self):
        identity = dash._tool_config_identity("local", {
            "LOCAL_LLM_URL": "http://127.0.0.1:11434/v1/messages",
            "LOCAL_LLM_MODEL": "fixture-local", "LOCAL_LLM_API_KEY": "private-api-key-fixture"})
        entry = {"status": "passed", "model_match": True, "thinking": "present", "identity": identity,
                 "monotonic": time.monotonic(), "timestamp": datetime.now(timezone.utc).isoformat()}
        with mock.patch.dict(dash._TOOL_EVIDENCE, {"local": entry}):
            report = dash.diagnostics_report()
        self.assertEqual(report["capabilities"]["thinking"], "present")
        self.assertEqual(report["capabilities"]["agent_teams"], "supported")
        self.assertEqual(report["capabilities"]["tool_roundtrip_evidence"]["thinking"], "present")
        entry["thinking"] = "absent"
        with mock.patch.dict(dash._TOOL_EVIDENCE, {"local": entry}):
            self.assertEqual(dash.diagnostics_report()["capabilities"]["thinking"], "absent")
        entry["thinking"] = "error"
        with mock.patch.dict(dash._TOOL_EVIDENCE, {"local": entry}):
            self.assertEqual(dash.diagnostics_report()["capabilities"]["thinking"], "unknown")

    def test_authenticated_loaded_model_and_unchecked_upstream_are_separate(self):
        self.live_proxy()
        report = dash.diagnostics_report()
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["session"]["loaded_model"], "fixture-local")
        self.assertEqual(report["session"]["model_status"], "reported")
        self.assertTrue(report["session"]["plan_fallback"])
        upstream = next(item for item in report["checks"] if item["component"] == "upstream")
        self.assertEqual(upstream["status"], "unknown")
        self.assertFalse(report["inference_performed"])
        self.live.assert_called_once()

    def test_changed_settings_do_not_overwrite_the_loaded_model(self):
        self.live_proxy(model="previous-local-model")
        report = dash.diagnostics_report()
        self.assertEqual(report["configuration"]["configured_model"], "fixture-local")
        self.assertEqual(report["session"]["loaded_model"], "previous-local-model")
        self.assertEqual(report["status"], "degraded")
        self.assertIn("model_settings_changed", [item["code"] for item in report["checks"]])

    def test_old_proxy_metadata_is_unreported_instead_of_inferred_from_settings(self):
        self.live_proxy(configuration=False)
        report = dash.diagnostics_report()
        self.assertIsNone(report["session"]["loaded_model"])
        self.assertIsNone(report["session"]["plan_fallback"])
        self.assertEqual(report["session"]["model_status"], "unreported")
        self.assertIn("proxy_model_unreported", [item["code"] for item in report["checks"]])

    def test_model_paths_urls_tokens_and_unexpected_nested_fields_are_redacted(self):
        for value in ("https://user:pw@private.example/model", "C:/private/model.gguf", "/private/model",
                      "\\\\host\\models", "~/private/model", "file:/private/model",
                      "private-api-key-fixture", "sk-or-private", "bad\nmodel", "m" * 257):
            with self.subTest(value=value):
                model, state = dash._diagnostic_model(value, ["private-api-key-fixture"])
                self.assertIsNone(model)
                self.assertEqual(state, "redacted")
        metrics = self.live_proxy(model="C:/private/model.gguf")
        metrics["configuration"]["alternate"] = {"provider": "openrouter", "model": "https://private.example/model",
                                                   "key": "private-nested-token", "url": "https://private.example"}
        metrics["secret"] = "private-metrics-token"
        self.cache["error"] = {"message": "private-refresh-token C:/private/config.yaml"}
        report = dash.diagnostics_report()
        self.assertIsNone(report["session"]["loaded_model"])
        self.assertEqual(report["session"]["model_status"], "redacted")
        self.assertIsNone(report["session"]["alternate"]["model"])
        self.assertNotIn("private", json.dumps(report))
        self.assertTrue(report["snapshot"]["refresh_failed"])

    def test_timing_fields_are_allowlisted_and_invalid_values_are_not_exposed(self):
        metrics = self.live_proxy()
        metrics["attemptCounts"] = {"external": 5, "plan": -1, "secret": "private-attempt"}
        metrics["externalTimeouts"] = {"kinds": {"deadline": 2, "ceiling": True, "secret": "private"},
                                       "stages": {"headers": 1, "body": -1, "stream": 0},
                                       "localAttempts": {"small_solo": {"attempts": 3, "timeouts": 1, "secret": "private"},
                                                         "large_shared": {"attempts": True, "timeouts": -1}, "private": 2}}
        metrics["routingTimingMs"] = {
            "queueWait": {"count": 2, "p50": 10.5, "p95": 20, "max": 30, "secret": "private-timing"},
            "externalAttempt": {"count": 1, "p50": float("nan"), "p95": 3, "max": 4},
            "retryWait": {"count": 513, "p50": 0, "p95": 0, "max": 0},
            "plan": {"count": 0, "p50": "private", "p95": 0, "max": 0},
            "total": {"count": True, "p50": 1, "p95": 2, "max": 3},
            "private-field": "private-data"}
        report = dash.diagnostics_report()["metrics"]
        self.assertEqual(report["attemptCounts"], {"external": 5, "plan": None})
        self.assertEqual(report["externalTimeouts"]["kinds"], {"deadline": 2, "ceiling": None})
        self.assertEqual(report["externalTimeouts"]["stages"], {"headers": 1, "body": None, "stream": 0})
        buckets = report["externalTimeouts"]["localAttempts"]
        self.assertEqual(buckets["small_solo"], {"attempts": 3, "timeouts": 1})
        self.assertEqual(buckets["large_shared"], {"attempts": None, "timeouts": None})
        self.assertIsNone(buckets["medium_solo"])
        timing = report["routingTimingMs"]
        self.assertEqual(timing["queueWait"], {"count": 2, "p50": 10.5, "p95": 20, "max": 30})
        self.assertIsNone(timing["externalAttempt"])
        self.assertIsNone(timing["retryWait"])
        self.assertEqual(timing["plan"], {"count": 0, "p50": None, "p95": None, "max": None})
        self.assertIsNone(timing["total"])
        self.assertNotIn("private", json.dumps(report))

    def test_old_proxy_timing_and_attempts_are_unavailable(self):
        self.live_proxy()
        metrics = dash.diagnostics_report()["metrics"]
        self.assertTrue(all(value is None for value in metrics["routingTimingMs"].values()))
        self.assertEqual(metrics["attemptCounts"], {"external": None, "plan": None})

    def test_cli_metrics_are_allowlisted_and_invalid_counts_unreported(self):
        report = dash._diagnostic_cli_metrics({
            "cliActivity": {"active": 2, "queued": True, "limit": -1, "rejected": 1, "secret": "private"},
            "cliFailures": {"timeout": 1, "status429": 2, "connection": float("inf")},
            "cliUsage": {"responses": 4, "inputSamples": 3, "inputTokens": 0, "outputSamples": 2, "outputTokens": 5},
            "other": "private"})
        self.assertEqual(report["cliActivity"], {"active": 2, "queued": None, "limit": None, "rejected": 1})
        self.assertEqual(report["cliFailures"]["timeout"], 1)
        self.assertIsNone(report["cliFailures"]["connection"])
        self.assertEqual(report["cliUsage"]["inputTokens"], 0)
        self.assertNotIn("private", json.dumps(report))
        self.assertEqual(dash._diagnostic_cli_metrics(None), {"cliActivity": None, "cliFailures": None, "cliUsage": None, "cliProcessMs": None})

    def test_cli_process_timing_allows_only_bounded_numeric_summary(self):
        row = {"count": 2, "p50": 12.5, "p95": 19, "max": 21, "secret": "private"}
        result = dash._diagnostic_cli_metrics({"cliProcessMs": row})["cliProcessMs"]
        self.assertEqual(result, {"count": 2, "p50": 12.5, "p95": 19, "max": 21})
        for invalid in ({"count": 513}, {"count": True}, {"count": 1, "p50": 1, "p95": float("inf"), "max": 2},
                        {"count": 1, "p50": 1, "p95": 2, "max": 180001}):
            self.assertIsNone(dash._diagnostic_cli_metrics({"cliProcessMs": invalid})["cliProcessMs"])
        self.assertEqual(dash._diagnostic_cli_metrics({"cliProcessMs": {"count": 0}})["cliProcessMs"],
                         {"count": 0, "p50": None, "p95": None, "max": None})

    def test_invalid_config_returns_a_code_without_source_values(self):
        self.path.write_text('routing:\n  default_provider: "private-invalid-value"\n', encoding="utf-8")
        report = dash.diagnostics_report()
        self.assertEqual(report["status"], "error")
        self.assertIsNone(report["configuration"]["default_provider"])
        self.assertIn("routing_configuration_invalid", [item["code"] for item in report["checks"]])
        self.assertNotIn("private-invalid-value", json.dumps(report))

    def test_stale_snapshot_is_distinct_from_proxy_health(self):
        self.live_proxy()
        self.cache["at"] = time.monotonic() - 90
        report = dash.diagnostics_report()
        self.assertGreaterEqual(report["snapshot"]["age_seconds"], 90)
        self.assertIn("snapshot_stale", [item["code"] for item in report["checks"]])
        self.assertTrue(report["session"]["active"])

    def test_previous_session_route_is_not_marked_current_and_live_evidence_is_used(self):
        metrics = self.live_proxy()
        now = datetime.now(timezone.utc)
        started = now - timedelta(minutes=5)
        self.live.return_value[0]["started"] = started.isoformat()
        metrics["startedAt"] = started.isoformat()
        old = {"ts": (started - timedelta(days=2)).isoformat(), "event": "route_selected",
               "provider": "plan", "model": "historical-model", "reason": "fallback"}
        with mock.patch.object(dash, "parse_route_log", return_value=[old]):
            report = dash.diagnostics_report()
            self.assertFalse(report["last_route"]["current_session"])
            self.assertIsNone(report["last_route"]["model"])
            metrics["last"] = {"ts": (now - timedelta(seconds=1)).isoformat(),
                               "route": "plan", "reason": "native_feature", "status": 200}
            report = dash.diagnostics_report()
            self.assertTrue(report["last_route"]["current_session"])
            self.assertEqual(report["last_route"]["timestamp"], metrics["last"]["ts"])
            self.assertIsNone(report["last_route"]["model"])

    def test_http_contract_is_read_only_redacted_and_rejects_foreign_hosts(self):
        import threading

        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def request(method="GET", headers=None):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
            try:
                connection.request(method, "/api/diagnostics", headers=headers or {})
                response = connection.getresponse()
                return response.status, json.loads(response.read())
            finally:
                connection.close()
        status, report = request()
        self.assertEqual(status, 200)
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(request(headers={"host": "foreign.invalid"}), (403, {"error": "host_rejected"}))
        self.assertEqual(request(method="POST"), (404, {"error": "not_found"}))
        with mock.patch.object(dash, "diagnostics_report", side_effect=ValueError("private-handler-error")):
            self.assertEqual(request(), (500, {"error": "diagnostics_failed"}))


class StatusReportTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(dash, "_live_session", return_value=(None, None)))
        self.enterContext(mock.patch.object(dash, "read_settings", return_value={
            "ANTHROPIC_AUTH_TOKEN": "sk-or-synthetic", "OPENROUTER_MODEL": "vendor/model"}))

    def event(self, provider="openrouter", reason="replacement", model="vendor/model", minutes=0):
        stamp = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")
        return {"ts": stamp, "event": "route_selected", "provider": provider, "reason": reason,
                "model": model}

    def test_external_state_is_healthy_and_does_not_scan_transcripts(self):
        with mock.patch.object(dash, "parse_route_log", return_value=[self.event()]), \
             mock.patch.object(dash, "account_state",
                               return_value={"ok": True, "limit_usd": 50, "remaining_usd": 40}) as account, \
             mock.patch.object(dash, "scan_sessions",
                               side_effect=AssertionError("status must stay cheap")) as scan:
            report = dash.status_report()
        self.assertTrue(report["ok"])
        self.assertEqual(report["state"], "external")
        self.assertEqual(report["provider"], "openrouter")
        self.assertEqual(report["model"], "vendor/model")
        self.assertEqual(report["alerts"], [])
        self.assertNotIn("usage", report)
        self.assertEqual(report["config"]["model"], "vendor/model")
        account.assert_called_once()
        scan.assert_not_called()
        self.assertEqual(dash.status_exit_code(report), 0)
        self.assertNotIn("sk-or-synthetic", json.dumps(report))

    def test_plan_state_reports_exit_code_two(self):
        with mock.patch.object(dash, "parse_route_log",
                               return_value=[self.event(provider="plan", reason="native_feature")]), \
             mock.patch.object(dash, "account_state", return_value={"ok": True, "limit_usd": 50,
                                                                   "remaining_usd": 40}):
            report = dash.status_report()
        self.assertFalse(report["ok"])
        self.assertEqual(report["state"], "plan")
        self.assertIn("현재 Plan 경로", [alert["title"] for alert in report["alerts"]])
        self.assertEqual(dash.status_exit_code(report), 2)

    def test_critical_alert_wins_over_plan(self):
        with mock.patch.object(dash, "parse_route_log", return_value=[
                self.event(provider="plan", reason="fallback", minutes=1),
                {"ts": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
                 "event": "circuit_open", "provider": "openrouter"}]), \
             mock.patch.object(dash, "account_state", return_value={"ok": True, "limit_usd": 50,
                                                                   "remaining_usd": 40}):
            report = dash.status_report()
        self.assertEqual(report["alerts"][0]["title"], "외부 회로 차단")
        self.assertEqual(dash.status_exit_code(report), 3)

    def test_offline_skips_account_and_usage_opt_in_is_explicit(self):
        usage = dash._empty_usage()
        usage["cost_usd"] = 0.5
        with mock.patch.object(dash, "parse_route_log", return_value=[self.event()]), \
             mock.patch.object(dash, "account_state",
                               side_effect=AssertionError("offline must not call the API")), \
             mock.patch.object(dash, "model_pricing", side_effect=AssertionError("offline pricing")), \
             mock.patch.object(dash, "scan_sessions", return_value=usage) as scan:
            report = dash.status_report(include_usage=True, offline=True)
        self.assertEqual(report["account"]["error"], "offline")
        self.assertEqual(report["usage"]["cost_usd"], 0.5)
        scan.assert_called_once()

    def test_no_route_record_returns_exit_code_four(self):
        with mock.patch.object(dash, "parse_route_log", return_value=[]), \
             mock.patch.object(dash, "account_state", return_value={"ok": False, "error": "configuration_missing"}):
            report = dash.status_report()
        self.assertEqual(report["state"], "unknown")
        self.assertFalse(report["ok"])
        self.assertEqual(dash.status_exit_code(report), 4)

    def test_cli_prints_json_and_returns_the_exit_code(self):
        payload = {"ok": True, "state": "external", "alerts": [], "model": "vendor/model"}
        with mock.patch.object(dash, "status_report", return_value=payload) as builder, \
             contextlib.redirect_stdout(io.StringIO()) as output:
            code = dash.main(["--status", "--offline"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue()), payload)
        builder.assert_called_once_with(include_usage=False, offline=True, block_version=True)

    def test_cli_pretty_and_usage_flags(self):
        payload = {"ok": False, "state": "plan", "alerts": [{"level": "warn", "title": "t", "detail": "d"}]}
        with mock.patch.object(dash, "status_report", return_value=payload) as builder, \
             contextlib.redirect_stdout(io.StringIO()) as output:
            code = dash.main(["--status", "--usage", "--pretty"])
        self.assertEqual(code, 2)
        self.assertIn("\n", output.getvalue())
        builder.assert_called_once_with(include_usage=True, offline=False, block_version=True)


class TransitionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log = self.root / ".route.log"
        self.enterContext(mock.patch.object(dash, "ROUTE_LOG", self.log))

    def test_consecutive_decisions_collapse_with_durations(self):
        start = datetime(2026, 10, 25, 3, 0, 0, tzinfo=timezone.utc)

        def stamp(minutes):
            return (start + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")

        self.log.write_text(
            route_line(stamp(0), {"event": "route_selected", "provider": "openrouter",
                                  "reason": "replacement", "model": "vendor/a"})
            + route_line(stamp(1), {"event": "route_selected", "provider": "openrouter",
                                    "reason": "replacement", "model": "vendor/a"})
            + route_line(stamp(4), {"event": "route_selected", "provider": "plan",
                                    "reason": "native_feature", "detail": "plan_model"})
            + route_line(stamp(5), {"event": "route_selected", "provider": "plan",
                                    "reason": "native_feature", "detail": "plan_model"}),
            encoding="utf-8")
        entries = dash.route_transitions(dash.parse_route_log())
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["state"], "external")
        self.assertEqual(entries[0]["count"], 2)
        self.assertEqual(entries[0]["model"], "vendor/a")
        self.assertEqual(entries[0]["seconds"], 240.0)
        self.assertFalse(entries[0]["ongoing"])
        self.assertEqual(entries[1]["state"], "plan")
        self.assertEqual(entries[1]["count"], 2)
        self.assertTrue(entries[1]["ongoing"])
        self.assertIsNone(entries[1]["seconds"])
        self.assertEqual(entries[1]["detail"], "plan_model")

    def test_transition_limit_keeps_the_newest_entries(self):
        start = datetime(2026, 10, 25, 3, 0, 0, tzinfo=timezone.utc)
        lines = []
        for index in range(30):
            provider = "openrouter" if index % 2 else "plan"
            lines.append(route_line((start + timedelta(minutes=index)).isoformat().replace("+00:00", "Z"),
                                    {"event": "route_selected", "provider": provider, "reason": "replacement"}))
        self.log.write_text("".join(lines), encoding="utf-8")
        entries = dash.route_transitions(dash.parse_route_log(), limit=5)
        self.assertEqual(len(entries), 5)
        self.assertEqual(entries[-1]["first_ts"],
                         (start + timedelta(minutes=29)).isoformat().replace("+00:00", "Z"))

    def test_help_covers_every_reason_the_proxy_emits(self):
        expected = {"native_feature:plan_model", "native_feature:token_count",
                    "native_feature:unsupported_beta", "native_feature:unsupported_content_field",
                    "native_feature:unsupported_content_block", "fallback", "circuit_open"}
        self.assertLessEqual(expected, set(dash.REASON_HELP))
        for code, values in dash.REASON_HELP.items():
            self.assertEqual(len(values), 2, code)
            self.assertTrue(all(isinstance(value, str) and value for value in values), code)
        for row in dash.HELP_SECTION["states"] + dash.HELP_SECTION["exit_codes"]:
            self.assertEqual(len(row), 2)
        commands = dash.HELP_SECTION["commands"]
        self.assertEqual(len(commands), 6)
        self.assertTrue(all(len(row) == 2 and all(row) for row in commands))
        joined = " ".join(row[0] for row in commands)
        for flag in ("--status", "--pretty", "--usage", "--offline"):
            self.assertIn(flag, joined)
        names = " ".join(endpoint for endpoint, _ in dash.HELP_SECTION["endpoints"])
        self.assertIn("/api/config", names)
        self.assertIn("/api/default-provider", names)
        self.assertIn("/api/metrics", names)


class PageTests(unittest.TestCase):
    def scripts(self):
        import re

        return {
            "dashboard": re.search(r"<script>(.*)</script>", dash.PAGE, re.S).group(1),
            "settings": re.search(r"<script>(.*)</script>", dash.SETTINGS_PAGE, re.S).group(1),
        }

    def test_both_pages_are_valid_javascript(self):
        """A stray escape in the Python string can break a page without failing any API test."""
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("node is not available")
        for name, script in self.scripts().items():
            with self.subTest(page=name):
                with tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "page.js"
                    path.write_text(script, encoding="utf-8")
                    result = subprocess.run([node, "--check", str(path)], capture_output=True,
                                            encoding="utf-8", errors="replace", timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr[:400])

    def test_pages_are_separated(self):
        dashboard, settings = self.scripts()["dashboard"], self.scripts()["settings"]
        self.assertIn("help.commands", dashboard)
        self.assertIn("renderGrid", dashboard)
        self.assertIn("data-copy", dashboard)
        self.assertIn("insightsCard", dashboard)
        self.assertIn("function poll()", dashboard)
        self.assertNotIn("saveSettings", dashboard)
        self.assertIn("saveSettings", settings)
        self.assertNotIn("renderGrid", settings)
        for page in (dash.PAGE, dash.SETTINGS_PAGE, dash.BLACKBOX_PAGE, dash.CONNECTORS_PAGE,
                     dash.SKILLS_PAGE, dash.TRIGGERS_PAGE, dash.AUTOPILOT_PAGE,
                     dash.WEBHOOKS_PAGE):
            self.assertIn("location.hash", page)
            self.assertNotIn("__DASHBOARD_TOKEN__", page)
            self.assertNotIn(dash.TOKEN, page)
            self.assertIn('href="/"', page)
            self.assertIn('href="/settings"', page)
            self.assertIn('href="/blackbox"', page)
            self.assertIn('href="/connectors"', page)
            self.assertIn('href="/skills"', page)
            self.assertIn('href="/triggers"', page)
            self.assertIn('href="/autopilot"', page)
            self.assertIn('href="/webhooks"', page)

        self.assertNotIn('id="blackbox-title"', dash.PAGE)
        self.assertIn('id="blackbox-title"', dash.BLACKBOX_PAGE)
        self.assertIn('href="/blackbox" aria-current="page"', dash.BLACKBOX_PAGE)
        self.assertNotIn('function poll()', dash.BLACKBOX_PAGE)

    def test_settings_page_offers_one_service_select_and_dashboard_does_not(self):
        self.assertIn('id="provider-select"', dash.SETTINGS_PAGE)
        self.assertEqual(dash.SETTINGS_PAGE.count('id="provider-select"'), 1)
        self.assertNotIn('id="provider-select"', dash.PAGE)
        # one select, not a card per service side by side
        self.assertNotIn('class="card col-6" id="card-', self.scripts()["settings"])
        self.assertIn(".card[hidden]{display:none}", dash.SETTINGS_PAGE)

    def test_settings_page_explains_a_missing_or_stale_write_token(self):
        # A dashboard restart rotates the token; the generic "refresh" hint would hide the fix.
        self.assertIn('쓰기 토큰이 없거나 만료되었습니다', dash.SETTINGS_PAGE)

    def test_cli_card_can_fill_the_detected_binary(self):
        self.assertIn('CLI 자동 검색', dash.SETTINGS_PAGE)
        self.assertIn('async function autoDetectCli()', dash.SETTINGS_PAGE)
        # Detection is only offered for the supported backends, not arbitrary PATH commands.
        self.assertIn("getElementById('cfg-cli-CLI_KIND')", dash.SETTINGS_PAGE)

    def test_dead_session_sweep_keeps_handoff_reowned_during_pid_check(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(dash, "ROOT", Path(directory)):
            folder = dash.ROOT / ".usage-stats" / "instances" / "fixture"
            folder.mkdir(parents=True)
            handoff = folder / "handoff.json"
            old = {"launcher_pid": 101, "proxy_pid": 303}
            new = {**old, "launcher_pid": 202}
            handoff.write_text(json.dumps(old), encoding="utf-8")

            def reown_during_check(pid):
                self.assertEqual(pid, 101)
                with dash.routeConfig.Store(handoff)._cross_process_lock():
                    handoff.write_text(json.dumps(new), encoding="utf-8")
                return False

            with mock.patch.object(dash, "_process_alive", side_effect=reown_during_check):
                dash._sweep_dead_handoffs()
            self.assertEqual(json.loads(handoff.read_text(encoding="utf-8")), new)

    def test_dead_session_handoffs_are_swept_but_live_ones_kept(self):
        # A hard-killed launcher leaves handoff.json behind; the refresh loop must drop
        # the pointer once its launcher pid is provably gone and keep everything else.
        sweep = dash._sweep_dead_handoffs
        alive = dash._process_alive
        import os as _os
        instances = dash.ROOT / ".usage-stats" / "instances"
        dead_dir = instances / "0dead00000000000000000000000000"
        live_dir = instances / "0live000000000000000000000000000"
        dead_dir.mkdir(parents=True, exist_ok=True)
        live_dir.mkdir(parents=True, exist_ok=True)
        (dead_dir / "handoff.json").write_text(json.dumps(
            {"port": 59999, "launcher_pid": 2147483000, "nonce": "n", "provider": "openrouter"}), encoding="utf-8")
        (live_dir / "handoff.json").write_text(json.dumps(
            {"port": 59998, "launcher_pid": _os.getpid(), "nonce": "n", "provider": "openrouter"}), encoding="utf-8")
        self.addCleanup(lambda: __import__("shutil").rmtree(dead_dir, ignore_errors=True))
        self.addCleanup(lambda: __import__("shutil").rmtree(live_dir, ignore_errors=True))
        self.assertTrue(alive(_os.getpid()))
        sweep()
        self.assertFalse((dead_dir / "handoff.json").exists(), "a dead launcher's pointer must be removed")
        self.assertTrue((live_dir / "handoff.json").exists(), "a live launcher's pointer must be kept")
        self.assertTrue(dead_dir.exists(), "usage data is retained; only the pointer goes")

    def test_dual_provider_toggle_contract_is_complete(self):
        # Runtime backend switching exists through the dual alias; the settings page must
        # expose it and the API must accept a same-call toggle with a validated value.
        self.assertIn('save_dual_provider', Path('routeDashboard.py').read_text(encoding='utf-8'))
        page = dash.SETTINGS_PAGE
        self.assertIn('dual-provider', page)
        self.assertIn('saveDualProvider', page)
        self.assertIn('이중 공급자 별칭 사용', page)
        self.assertIn("payload.get(\"dual_provider\")", Path('routeDashboard.py').read_text(encoding='utf-8'))

    def test_overview_metric_tiles_adapt_to_width_and_context_follows(self):
        css=dash.PAGE_CSS
        self.assertIn('.ov-tiles{display:grid;grid-template-columns:repeat(4,minmax(0,1fr))',css)
        self.assertRegex(css,r'@media\(max-width:800px\)\{\s*\.ov-top\{grid-template-columns:minmax\(0,1fr\)')
        self.assertIn('.ov-tiles{grid-template-columns:repeat(2,minmax(0,1fr))',css)
        self.assertNotIn('.overview,.flow-card{height:560px',css)
        page=dash.PAGE
        self.assertIn("tile('관측 속도'",page)
        self.assertIn("tile('외부 p95'",page)
        self.assertIn('표시 세션',page)
        self.assertIn('오늘 사용',page)

    def test_topbar_summary_wraps_instead_of_clipping(self):
        # The stamp carries today's usage and the priority alert; clipping it hid the
        # numbers behind an ellipsis, so the rule must wrap and the bar must grow.
        css = dash.PAGE_CSS
        base = next(rule for rule in css.split('}') if '.brand p{' in rule)
        self.assertIn('white-space:normal', base)
        self.assertIn('overflow-wrap:anywhere', base)
        self.assertNotIn('text-overflow:ellipsis', base)
        topbar = next(rule for rule in css.split('}') if '.topbar-in{display:flex' in rule)
        self.assertIn('min-height:66px', topbar)
        # min-height contains the substring "height"; match the exact property instead.
        self.assertIsNone(re.search(r'(?<![a-z-])height:66px', topbar))

    def test_today_usage_card_shows_cache_hit_rate_without_faking_zero(self):
        # The observed-rate row only appears when the provider actually reported cache
        # tokens; an unpriced or CLI session must not invent a percentage.
        page = dash.PAGE
        self.assertIn('캐시 적중률', page)
        self.assertIn('today.external[2]', page)
        self.assertIn('today.external[0]', page)
        self.assertIn('Number.isFinite(usage.today_external_cache_hit_percent)', page)
        self.assertIn("usage.today_external_cache_hit_percent.toFixed(1)}%` : '측정 불가'", page)

    def test_hidden_elements_and_empty_charts_do_not_mislead(self):
        # A .pill/.btn author display rule beats the UA [hidden] rule; zero metrics must not
        # render a fake "최대 1.00 %" scale label.
        self.assertIn('[hidden]{display:none !important}', dash.PAGE_CSS)
        self.assertIn('peak > 0 ?', dash.PAGE)
        self.assertIn('관측값 없음(0)', dash.PAGE)
        # The request tile distinguishes completed from in-flight and the full summary is in
        # the tooltip that the one-line header truncates.
        self.assertIn('overviewCompleted', dash.PAGE)
        self.assertIn('건 완료', dash.PAGE)
        self.assertIn('data.summary ? data.summary', dash.PAGE)
        # The summary grows for long model names and metrics without clipping their units.
        self.assertIn('.ov-tile .v small{', dash.PAGE_CSS)
        self.assertIn('.ov-tile .v{display:flex;align-items:baseline;flex-wrap:wrap', dash.PAGE_CSS)
        self.assertIn('-webkit-line-clamp:3', dash.PAGE_CSS)
        self.assertIn('white-space:normal;overflow-wrap:anywhere', dash.PAGE)
        self.assertNotIn('.ov-tile .c{font-size:10.5px;color:var(--fg-4);margin-top:3px;white-space:nowrap', dash.PAGE)
        self.assertIn('라우트 로그 쓰기 max', dash.PAGE)
        self.assertIn('pm.routeLog', dash.PAGE)

    def test_header_navigation_labels_never_wrap_inside_their_buttons(self):
        css = dash.PAGE_CSS
        self.assertIn('.nav-link{white-space:nowrap', css)
        self.assertIn('@media(max-width:1600px)', css)
        self.assertIn('.top-actions{order:3;flex:1 1 100%', css)
        # The narrow layout must restore the mobile ordering it overrides.
        self.assertIn('.brand{flex:1 0 100%}', css)

    def test_routes_serve_the_matching_page(self):
        import threading
        import urllib.error
        import urllib.request

        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            base = f"http://127.0.0.1:{port}"
            dashboard = opener.open(base + "/", timeout=10).read().decode("utf-8")
            settings = opener.open(base + "/settings", timeout=10).read().decode("utf-8")
            blackbox_page = opener.open(base + "/blackbox", timeout=10).read().decode("utf-8")
            with self.assertRaises(urllib.error.HTTPError) as missing:
                opener.open(base + "/nope", timeout=10)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(missing.exception.code, 404)
        missing.exception.close()
        self.assertIn("renderGrid", dashboard)
        self.assertIn("saveSettings", settings)
        self.assertIn('id="blackbox-title"', blackbox_page)
        self.assertNotIn('id="blackbox-title"', dashboard)
        self.assertNotIn("__DASHBOARD_TOKEN__", blackbox_page)
        self.assertNotIn("__DASHBOARD_TOKEN__", dashboard)
        self.assertNotIn("__DASHBOARD_TOKEN__", settings)


class TokenPersistenceTests(unittest.TestCase):
    def test_token_survives_a_dashboard_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".dashboard.token"
            first = dash._load_or_create_token(path)
            self.assertRegex(first, r"^[A-Za-z0-9_-]{16,128}$")
            self.assertEqual(path.read_text(encoding="ascii").strip(), first)
            # A new process must reuse the file instead of rotating every open tab.
            self.assertEqual(dash._load_or_create_token(path), first)

    def test_invalid_token_file_is_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".dashboard.token"
            path.write_text("bad token!\n", encoding="ascii")
            token = dash._load_or_create_token(path)
            self.assertRegex(token, r"^[A-Za-z0-9_-]{16,128}$")
            self.assertEqual(path.read_text(encoding="ascii").strip(), token)

    def test_dashboard_token_environment_overrides_the_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".dashboard.token"
            with mock.patch.dict(os.environ, {"DASHBOARD_TOKEN": "env-token-1234567890"}):
                self.assertEqual(dash._load_or_create_token(path), "env-token-1234567890")
            self.assertFalse(path.exists())

    def test_a_non_ascii_environment_token_is_rejected_not_propagated(self):
        # `secrets.compare_digest` raises TypeError on non-ASCII str, and an env token
        # becomes an HTTP header value: an invalid value must fall back to the file or a
        # fresh token instead of making every authorized request die without a 403.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".dashboard.token"
            for value in ("비ASCII-토큰-값", "tok en-with-space-123456", "x" * 200):
                with self.subTest(value=value):
                    with mock.patch.dict(os.environ, {"DASHBOARD_TOKEN": value}):
                        token = dash._load_or_create_token(path)
                    self.assertRegex(token, r"^[A-Za-z0-9_-]{16,128}$")
                    self.assertNotEqual(token, value)


class ProxyStaleTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.code = self.root / "claudeRouteProxy.mjs"
        self.code.write_text("// fixture", encoding="utf-8")
        modified = datetime(2026, 10, 25, 3, 0, tzinfo=timezone.utc).timestamp()
        os.utime(self.code, (modified, modified))

    def routing(self, started):
        return {"proxy_started_at": started, "state": "plan", "last": None}

    def test_proxy_started_before_the_code_is_stale(self):
        stale = dash.proxy_stale(self.routing("2026-10-25T02:40:00Z"), path=self.code)
        self.assertTrue(stale)

    def test_proxy_started_after_the_code_is_current(self):
        self.assertFalse(dash.proxy_stale(self.routing("2026-10-25T03:10:00Z"), path=self.code))

    def test_missing_start_or_missing_file_is_unknown(self):
        self.assertIsNone(dash.proxy_stale(self.routing(None), path=self.code))
        self.assertIsNone(dash.proxy_stale(self.routing("2026-10-25T03:10:00Z"), path=self.root / "absent.mjs"))

    def test_recorded_code_stamp_is_authoritative(self):
        older = {"proxy_started_at": "2026-10-25T03:20:00Z", "proxy_code": "2026-10-25T02:30:00.000Z"}
        current = {"proxy_started_at": "2026-10-25T02:00:00Z", "proxy_code": "2026-10-25T03:00:00.000Z"}
        self.assertTrue(dash.proxy_stale(older, path=self.code))
        self.assertFalse(dash.proxy_stale(current, path=self.code))

    def test_staleness_compares_content_not_timestamp(self):
        # A checkout that only touched the file (same bytes) is not stale.
        self.code.write_text("// fixture", encoding="utf-8")
        digest = dash.code_digest(self.code)
        older_mtime = datetime(2026, 10, 25, 2, 0, tzinfo=timezone.utc).timestamp()
        os.utime(self.code, (older_mtime, older_mtime))
        self.assertFalse(dash.proxy_stale({"proxy_hash": digest}, path=self.code))
        self.assertTrue(dash.proxy_stale({"proxy_hash": "000000000000"}, path=self.code))
        self.assertIsNone(dash.proxy_stale({"proxy_hash": digest}, path=self.root / "absent.mjs"))

    def test_start_marker_hash_is_parsed(self):
        line = ("2026-10-25T01:00:00Z --- proxy start code=2026-10-24T23:00:00.000Z hash=abcdef123456 ---\n")
        events = dash.parse_route_log(self.write_log(line), incremental=False)
        self.assertEqual(events[0]["event"], "proxy_start")
        self.assertEqual(events[0]["hash"], "abcdef123456")

    def write_log(self, line):
        path = self.root / ".route.log"
        path.write_text(line, encoding="utf-8")
        return path

    def test_stale_alert_carries_a_copyable_restart_command(self):
        routing = {"proxy_started_at": "2026-10-25T02:40:00Z", "proxy_code": None, "state": "plan",
                   "last": None, "short": {}, "counts": {}}
        with mock.patch.object(dash, "PROXY_FILE", self.code):
            alerts = dash.build_alerts(routing, dash._empty_usage(), {"ok": False}, {"ok": False})
        stale = [alert for alert in alerts if alert["title"] == "실행기 재시작 필요"]
        self.assertEqual(len(stale), 1)
        self.assertEqual(stale[0]["command"], ".\\OpenClaude.ps1")

    def test_stale_proxy_raises_a_restart_alert(self):
        routing = self.routing("2026-10-25T02:40:00Z")
        routing["short"] = {"minutes": 10, "counts": {"external": 1, "plan": 0}, "plan_reasons": [],
                            "failures": [], "circuit_opens": 0}
        with mock.patch.object(dash, "PROXY_FILE", self.code):
            alerts = dash.build_alerts(routing, {}, {"ok": True, "limit_usd": 50, "remaining_usd": 40},
                                       {"ok": True})
        self.assertIn("실행기 재시작 필요", [alert["title"] for alert in alerts])


class PortTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.pid_file = self.root / ".dashboard.pid"
        self.enterContext(mock.patch.object(dash, "PID_FILE", self.pid_file))

    def test_pid_record_roundtrip_and_malformed_input(self):
        self.assertIsNone(dash._read_pid_record())
        self.pid_file.write_text("{broken", encoding="utf-8")
        self.assertIsNone(dash._read_pid_record())
        self.pid_file.write_text('{"pid": "x", "port": 1}', encoding="utf-8")
        self.assertIsNone(dash._read_pid_record())
        record = dash._write_pid_record(8787)
        self.assertEqual(record["port"], 8787)
        self.assertEqual(dash._read_pid_record()["pid"], record["pid"])
        self.assertIn("started", record)

    def test_busy_port_fails_instead_of_moving(self):
        import socket as socket_module

        holder = socket_module.socket()
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        port = holder.getsockname()[1]
        try:
            with mock.patch.object(dash.threading, "Thread") as worker:
                with self.assertRaises(SystemExit):
                    dash.serve(port=port)
                worker.assert_not_called()
        finally:
            holder.close()

    def test_fallback_starts_each_worker_after_its_port_is_registered(self):
        import socket

        ports = []
        with socket.socket() as holder:
            holder.bind(("127.0.0.1", 0))
            holder.listen(1)
            occupied = holder.getsockname()[1]
            def thread(**kwargs):
                ports.append(dash._read_pid_record()["port"])
                return mock.Mock()
            with (mock.patch.object(dash.threading, "Thread", side_effect=thread) as workers,
                  mock.patch.object(dash.DashboardServer, "serve_forever"),
                  contextlib.redirect_stdout(io.StringIO())):
                dash.serve(port=occupied, no_takeover=True, allow_fallback=True)
            self.assertCountEqual([args.kwargs["target"] for args in workers.call_args_list],
                                  [dash._refresh_loop, dash._auto_reload_loop, dash._auto_takeover_loop,
                                   dash._usage_refresh_loop])
            self.assertEqual(len(set(ports)), 1)
            self.assertNotEqual(ports[0], occupied)

    def test_previous_instance_is_only_stopped_for_its_own_port(self):
        self.pid_file.write_text(json.dumps({"pid": os.getpid(), "port": 1}), encoding="utf-8")
        self.assertFalse(dash._stop_previous(8787))
        self.assertFalse(dash._stop_previous(1))

    def test_stop_only_targets_the_recorded_dashboard(self):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(dash.main(["--stop"]), 1)
        self.assertIn("no_record", output.getvalue())
        # The record carries the pid's creation time, so a stop is only sent when the live
        # process still matches it; the mocked port keeps this independent of a real dashboard.
        self.pid_file.write_text(json.dumps({"pid": 4321, "port": 8787, "process_created": 111}),
                                 encoding="utf-8")
        with mock.patch.object(dash, "process_identity", return_value=(4321, 111)), \
             mock.patch.object(dash, "own_tree_pids", return_value=set()), \
             mock.patch.object(dash, "_port_open", return_value=True), \
             mock.patch.object(dash.os, "kill") as killer, \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(dash.main(["--stop"]), 0)
        killer.assert_called_once()
        self.assertEqual(killer.call_args.args, (4321, dash.signal.SIGTERM))
        self.assertIn('"stopped": true', output.getvalue())

    def test_default_port_is_stable(self):
        self.assertEqual(dash.DEFAULT_PORT, 8787)
        parser_default = inspect.signature(dash.serve).parameters["port"].default
        self.assertEqual(parser_default, dash.DEFAULT_PORT)


class ServerTests(unittest.TestCase):
    def test_browser_commands_target_one_tab_and_acknowledge(self):
        with mock.patch.object(dash, "_BROWSER_TABS", {}):
            self.assertFalse(dash.browser_command({"action":"open"})["present"])
            for tab in ("tab-first-123", "tab-second-456"):
                dash.browser_command({"action":"heartbeat", "tab":tab, "visible":True})
            result = dash.browser_command({"action":"open", "setup":True})
            self.assertTrue(result["present"])
            first = dash.browser_command({"action":"heartbeat", "tab":"tab-first-123"})
            second = dash.browser_command({"action":"heartbeat", "tab":"tab-second-456"})
            self.assertIsNone(first["command"])
            self.assertEqual(second["command"]["page"], "settings")
            self.assertIsNone(dash.browser_command({"action":"heartbeat", "tab":"tab-second-456", "ack":result["request_id"]})["command"])
            for value in dash._BROWSER_TABS.values():
                value["at"] -= 121
            self.assertFalse(dash.browser_command({"action":"open"})["present"])


    def test_browser_commands_prefer_the_newest_tab_when_the_clock_ties(self):
        # Windows reports one monotonic value for heartbeats that arrive together, so the
        # newest tab cannot be found by timestamp alone; the command used to land on the
        # tab that happened to be inserted first.
        with mock.patch.object(dash, "_BROWSER_TABS", {}), mock.patch.object(dash.time, "monotonic", return_value=1000.0):
            dash.browser_command({"action":"heartbeat", "tab":"tab-first-123"})
            dash.browser_command({"action":"heartbeat", "tab":"tab-second-456"})
            result = dash.browser_command({"action":"open"})
            self.assertTrue(result["present"])
            self.assertIsNone(dash.browser_command({"action":"heartbeat", "tab":"tab-first-123"})["command"])
            second = dash.browser_command({"action":"heartbeat", "tab":"tab-second-456"})
            self.assertEqual(second["command"]["page"], "refresh")


    def test_dashboard_server_binds_exclusively(self):
        self.assertFalse(dash.DashboardServer.allow_reuse_address)
        first = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        try:
            port = first.server_address[1]
            with self.assertRaises(OSError):
                # A stale instance must not share the port and answer with older code.
                dash.DashboardServer(("127.0.0.1", port), dash.Handler)
        finally:
            first.server_close()


class RejectedRequestBodyTests(unittest.TestCase):
    """A refusal that skips the body must not leave it queued for the socket close."""

    def handler(self, body, content_length):
        handler = dash.Handler.__new__(dash.Handler)
        handler.headers = {} if content_length is None else {"content-length": str(content_length)}
        handler.rfile = io.BytesIO(body)
        handler.close_connection = False
        return handler

    def test_the_declared_body_is_taken_back_before_the_reply(self):
        handler = self.handler(b'{"provider": "local"}', 21)
        handler._drain_request_body()
        self.assertEqual(handler.rfile.read(), b"", "the whole body must be consumed")

    def test_a_body_the_handler_read_is_not_read_again(self):
        handler = self.handler(b'{"provider": "local"}', 21)
        handler._body_consumed = True
        handler._drain_request_body()
        self.assertEqual(handler.rfile.tell(), 0, "a consumed body must not wait for an EOF")

    def test_draining_twice_is_harmless(self):
        handler = self.handler(b"payload", 7)
        handler._drain_request_body()
        handler._drain_request_body()
        self.assertEqual(handler.rfile.tell(), 7)

    def test_a_missing_or_broken_length_is_ignored(self):
        for content_length in (None, 0, -1):
            with self.subTest(content_length=content_length):
                handler = self.handler(b"payload", content_length)
                handler._drain_request_body()
                self.assertEqual(handler.rfile.tell(), 0)

    def test_an_oversized_body_is_not_read_in_full(self):
        handler = self.handler(b"x" * 16, 10 * dash.BYTES_CAP)
        handler._drain_request_body()
        self.assertEqual(handler.rfile.tell(), 16, "the cap bounds the read, EOF ends it")

    def test_a_rejected_post_still_delivers_its_error_over_a_real_socket(self):
        import threading
        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        # The body of an unauthorized request is never parsed, so it used to stay queued
        # and Windows reset the socket on close; the reset could beat the client's read
        # and turn the 403 into ConnectionAbortedError.
        body = json.dumps({"provider": "local", "mode": "inference", "padding": "x" * 8192})
        for _ in range(3):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
            try:
                conn.request("POST", "/api/test", body=body,
                             headers={"content-type": "application/json"})
                response = conn.getresponse()
                self.assertEqual((response.status, json.loads(response.read())),
                                 (403, {"error": "token_required"}))
            finally:
                conn.close()


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(dash, "live_sessions", return_value=[]))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "openclaude.config.yaml"
        self.files = {
            "openrouter": {"path": self.path, "secret": {"ANTHROPIC_AUTH_TOKEN"},
                           "required": ("ANTHROPIC_AUTH_TOKEN", "OPENROUTER_MODEL"),
                           "fields": ("OPENROUTER_MODEL", "ANTHROPIC_AUTH_TOKEN")},
            "local": {"path": self.path, "secret": {"LOCAL_LLM_API_KEY"},
                      "required": ("LOCAL_LLM_URL", "LOCAL_LLM_MODEL"),
                      "fields": ("LOCAL_LLM_URL", "LOCAL_LLM_MODEL", "LOCAL_LLM_API_KEY",
                                 "LOCAL_LLM_ALLOW_REMOTE", "LOCAL_LLM_HTTP_URL", "LOCAL_LLM_MODELS_URL")},
        }
        self.enterContext(mock.patch.object(dash, "CONFIG_FILES", self.files))

    def write(self, text):
        self.path.write_text(text, encoding="utf-8")

    def put(self, provider, **values):
        """Store environment-style values for one service in the unified file."""
        keys = {name: key for key, name in dash.routeConfig.SECTIONS[provider]["keys"].items()}
        text = self.path.read_text(encoding="utf-8") if self.path.exists() else ""
        self.write(dash.routeConfig.update_text(text, provider, {keys[name]: value for name, value in values.items()}))

    def put_openrouter(self, model="vendor/a", key="sk-or-v1-abcdefghijkl"):
        self.put("openrouter", OPENROUTER_MODEL=model, ANTHROPIC_AUTH_TOKEN=key)

    def test_openrouter_upstream_selection_save_clear_and_validation(self):
        self.files["openrouter"]["fields"] = ("OPENROUTER_MODEL", "OPENROUTER_UPSTREAM_PROVIDER", "ANTHROPIC_AUTH_TOKEN")
        self.put_openrouter()
        dash.save_config("openrouter", {"OPENROUTER_UPSTREAM_PROVIDER": "open-inference/fp4"})
        self.assertEqual(dash.read_settings("openrouter")["OPENROUTER_UPSTREAM_PROVIDER"], "open-inference/fp4")
        self.assertEqual(dash.config_snapshot()["openrouter"]["fields"]["OPENROUTER_UPSTREAM_PROVIDER"]["value"], "open-inference/fp4")
        for invalid in ("https://evil", "a//b", "a b", "x" * 129):
            with self.assertRaises(ValueError):
                dash.save_config("openrouter", {"OPENROUTER_UPSTREAM_PROVIDER": invalid})
        dash.save_config("openrouter", {"OPENROUTER_UPSTREAM_PROVIDER": ""})
        self.assertFalse(dash.read_settings("openrouter").get("OPENROUTER_UPSTREAM_PROVIDER"))

    def test_default_selection_is_saved_without_changing_service_settings(self):
        self.put_openrouter()
        values = dash._store("openrouter").read_provider("openrouter")
        self.assertEqual(dash.save_default_provider("openrouter"), "openrouter")
        self.assertEqual(dash.config_snapshot()["default_provider"], "openrouter")
        self.assertEqual(dash._store("openrouter").read_provider("openrouter"), values)
        before = self.path.read_bytes()
        self.assertEqual(dash.save_default_provider("openrouter"), "openrouter")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(dash._store("openrouter").read_provider("openrouter"), values)

    def test_sonnet_default_preserves_provider_settings(self):
        self.put_openrouter()
        before = dash._store("openrouter").read_provider("openrouter")
        self.assertEqual(dash.save_default_provider("sonnet"), "sonnet")
        self.assertEqual(dash.config_snapshot()["default_provider"], "sonnet")
        self.assertEqual(dash._store("openrouter").read_provider("openrouter"), before)

    def test_dashboard_saved_default_is_used_by_the_launcher(self):
        import openrouterAdvisor as route

        self.put_openrouter()
        self.put("local", LOCAL_LLM_URL="http://127.0.0.1:11434/v1/messages", LOCAL_LLM_MODEL="fixture")
        dash.save_default_provider("local")
        with mock.patch.object(route, "ROOT", self.root), mock.patch.dict(os.environ, {"SYSTEMROOT": os.environ.get("SYSTEMROOT") or os.environ.get("SystemRoot") or "C:\\Windows"}, clear=True):
            self.assertEqual(route.configured_provider(), "local")

    def test_local_snapshots_skip_openrouter_and_do_not_reuse_its_priced_cache(self):
        self.put_openrouter()
        self.put("local", LOCAL_LLM_URL="http://127.0.0.1:11434/v1/messages", LOCAL_LLM_MODEL="fixture-local")
        with mock.patch.object(dash, "_live_session", return_value=(None, None)), \
             mock.patch.object(dash, "parse_route_log", return_value=[]), \
             mock.patch.object(dash, "proxy_metrics", return_value={"requests": 4, "failed": 4, "stale": False}), \
             mock.patch.object(dash, "scan_sessions", return_value=dash._empty_usage()) as scan, \
             mock.patch.object(dash, "_USAGE_SNAP", {"at": 0, "data": None, "signature": None}), \
             mock.patch.object(dash, "model_pricing", return_value={"ok": True, "pricing_version": "fixture"}) as pricing, \
             mock.patch.object(dash, "account_state", return_value={"ok": True}) as account:
            dash.save_default_provider("openrouter")
            dash.snapshot()
            account.reset_mock()
            pricing.reset_mock()
            dash.save_default_provider("local")
            data = dash.snapshot()
            self.assertEqual(scan.call_count, 2, "changing services invalidates priced usage")
            self.assertIsNone(scan.call_args.kwargs["pricing"])
            self.assertEqual(data["model"], "fixture-local")
            self.assertEqual(data["account"]["error"], "not_applicable")
            self.assertTrue(data["proxy_metrics"]["stale"], "orphaned counters are historical even if recently written")
            self.assertNotIn("실패 응답 누적", [item["title"] for item in data["insights"]])
            self.assertNotIn("account_error", [item.get("code") for item in data["alerts"]])
            account.assert_not_called()
            pricing.assert_not_called()

    def test_real_proxy_handoff_settings_and_dashboard_follow_the_same_service(self):
        import queue
        import shutil
        import subprocess
        import threading
        import openrouterAdvisor as route

        node = shutil.which("node")
        if not node:
            self.skipTest("node is not available")
        module = Path(dash.__file__).with_name("claudeRouteProxy.mjs").as_uri()
        script = ("import {createProxy} from " + json.dumps(module) + ";"
                  "const proxy=createProxy({provider:'local',localUrl:'http://127.0.0.1:1/v1/messages',"
                  "localModel:'fixture-local',nonce:'fixture-session',metricsPath:null,"
                  "fetchImpl:async()=>{throw new Error('Unexpected upstream request')}});"
                  "proxy.listen(0,'127.0.0.1',()=>console.log(JSON.stringify({port:proxy.address().port})));"
                  "process.stdin.resume();")
        env = {key: value for key, value in os.environ.items()
               if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "COMSPEC"}}
        proxy = subprocess.Popen([node, "--input-type=module", "-e", script], env=env,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, encoding="utf-8")
        def stop_proxy():
            if proxy.poll() is None:
                proxy.terminate()
                try:
                    proxy.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proxy.kill()
                    proxy.wait(timeout=5)
            for stream in (proxy.stdin, proxy.stdout, proxy.stderr):
                stream.close()
        self.addCleanup(stop_proxy)
        ready = queue.Queue()
        threading.Thread(target=lambda: ready.put(proxy.stdout.readline()), daemon=True).start()
        port = json.loads(ready.get(timeout=10))["port"]
        self.enterContext(mock.patch.dict(os.environ, {"SYSTEMROOT": os.environ.get("SYSTEMROOT") or os.environ.get("SystemRoot") or "C:\\Windows"}, clear=True))
        handoff = self.root / ".session-handoff.json"
        log = self.root / ".route.log"
        log.write_text(route_line(datetime.now(timezone.utc).isoformat(),
                                  {"event": "route_selected", "provider": "local", "reason": "replacement",
                                   "model": "fixture-local"}), encoding="utf-8")
        self.put_openrouter()
        self.enterContext(mock.patch.object(route, "ROOT", self.root))
        self.enterContext(mock.patch.object(route, "HANDOFF_FILE", handoff))
        self.enterContext(mock.patch.object(dash, "SESSION_HANDOFF_FILE", handoff))
        self.enterContext(mock.patch.object(dash, "ROUTE_LOG", log))
        self.enterContext(mock.patch.object(dash, "usage_snapshot", return_value=dash._empty_usage()))
        self.enterContext(mock.patch.object(dash, "account_state", side_effect=AssertionError("Local must not call OpenRouter")))
        self.enterContext(mock.patch.object(dash, "model_pricing", side_effect=AssertionError("Local must not use OpenRouter pricing")))
        route.write_handoff(port=port, nonce="fixture-session", proxy_pid=proxy.pid,
                            provider="local", cli_pid=os.getpid(), mode="ordinary")
        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def request(method, path, payload=None):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
            try:
                connection.request(method, path, None if payload is None else json.dumps(payload),
                                   {"x-dashboard-token": dash.TOKEN, "content-type": "application/json"})
                response = connection.getresponse()
                data = json.loads(response.read())
                self.assertEqual(response.status, 200, data)
                return data
            finally:
                connection.close()
        request("POST", "/api/config", {"provider": "local", "values": {
            "LOCAL_LLM_URL": "http://127.0.0.1:1/v1/messages", "LOCAL_LLM_MODEL": "fixture-local"}})
        request("POST", "/api/default-provider", {"provider": "local"})
        self.assertEqual(route.configured_provider(), "local")
        saved = request("GET", "/api/config")
        self.assertEqual(saved["default_provider"], "local")
        self.assertEqual(saved["active_session"]["provider"], "local")
        snapshot = dash.snapshot()
        self.assertEqual(snapshot["model"], "fixture-local")
        self.assertEqual(snapshot["proxy_metrics"]["requests"], 0)
        self.assertFalse(snapshot["proxy_metrics"]["stale"])
        self.assertIn("Local LLM", snapshot["summary"])
        diagnostics = request("GET", "/api/diagnostics")
        self.assertEqual(diagnostics["schema_version"], 1)
        self.assertEqual(diagnostics["session"]["loaded_model"], "fixture-local")
        self.assertEqual(diagnostics["configuration"]["next_provider"], "local")
        self.assertFalse(diagnostics["inference_performed"])
        self.assertEqual(diagnostics["metrics"]["requests"], 0)
        request("POST", "/api/default-provider", {"provider": "openrouter"})
        self.assertEqual(route.configured_provider(), "openrouter")
        report = request("GET", "/api/status")
        self.assertEqual(report["active_session"]["provider"], "local")
        self.assertEqual(report["config"]["model"], "fixture-local", "changing the next launch keeps the live session's context")
        self.assertNotIn("fixture-session", json.dumps(report))
        diagnostics = request("GET", "/api/diagnostics")
        self.assertEqual(diagnostics["configuration"]["next_provider"], "openrouter")
        self.assertEqual(diagnostics["session"]["provider"], "local")
        self.assertEqual(diagnostics["session"]["loaded_model"], "fixture-local")
        self.assertNotIn("fixture-session", json.dumps(diagnostics))
        stop_proxy()
        self.assertIsNone(dash.active_session(), "a leftover handoff file does not prove liveness")

    def test_rejected_default_does_not_change_the_file_or_backup(self):
        self.put_openrouter()
        dash.save_default_provider("openrouter")
        before = self.path.read_bytes()
        backup = self.path.with_name(self.path.name + ".bak").read_bytes()
        for provider in (None, [], {}, "cli", "unknown", "local"):
            with self.subTest(provider=provider), self.assertRaises(ValueError):
                dash.save_default_provider(provider)
            self.assertEqual(self.path.read_bytes(), before)
            self.assertEqual(self.path.with_name(self.path.name + ".bak").read_bytes(), backup)

    def test_default_requires_the_selected_services_key(self):
        self.put("openrouter", OPENROUTER_MODEL="vendor/a")
        with self.assertRaisesRegex(ValueError, "default_provider_not_configured"):
            dash.save_default_provider("openrouter")

    def test_auto_can_recover_an_invalid_preference_without_a_ready_service(self):
        self.write('routing:\n  default_provider: "invalid"\n')
        snapshot = dash.config_snapshot()
        self.assertIsNone(snapshot["default_provider"])
        self.assertEqual(snapshot["default_provider_error"], "invalid_default_provider")
        dash.save_default_provider("auto")
        self.assertEqual(dash.config_snapshot()["default_provider"], "auto")
        self.assertIsNone(dash.config_snapshot()["default_provider_error"])

    def test_default_write_failure_keeps_the_current_file(self):
        self.put_openrouter()
        before = self.path.read_bytes()
        with mock.patch.object(dash.routeConfig.Store, "_atomic_write", side_effect=OSError("write failed")):
            with self.assertRaises(OSError):
                dash.save_default_provider("openrouter")
        self.assertEqual(self.path.read_bytes(), before)

    def test_default_endpoint_checks_authorization_origin_and_payload_before_saving(self):
        import threading

        self.put_openrouter()
        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            cases = [
                ({}, {"provider": "openrouter"}, 403, "token_required"),
                ({"x-dashboard-token": dash.TOKEN, "origin": "https://foreign.invalid"},
                 {"provider": "openrouter"}, 403, "origin_rejected"),
                ({"x-dashboard-token": dash.TOKEN}, {"provider": []}, 400, "invalid_default_provider"),
                ({"x-dashboard-token": dash.TOKEN}, {"provider": "cli"}, 400, "default_provider_not_configured"),
                ({"x-dashboard-token": dash.TOKEN}, {"provider": "openrouter"}, 200, None),
            ]
            for headers, payload, status, error in cases:
                with self.subTest(payload=payload, status=status):
                    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    try:
                        connection.request("POST", "/api/default-provider", json.dumps(payload), headers)
                        response = connection.getresponse()
                        data = json.loads(response.read())
                        self.assertEqual(response.status, status)
                        self.assertEqual(data.get("error"), error)
                    finally:
                        connection.close()
            self.assertEqual(dash.config_snapshot()["default_provider"], "openrouter")
        finally:
            server.shutdown()
            server.server_close()

    def test_save_validates_latest_candidate_inside_store_transaction(self):
        self.put("local", LOCAL_LLM_URL="http://127.0.0.1:1111/v1/messages",
                 LOCAL_LLM_MODEL="fixture", LOCAL_LLM_API_KEY="fixture-secret")
        original_write = dash.routeConfig.Store.write_provider
        interleaved = False
        committed = {}

        def concurrent_write(store, provider, updates, **kwargs):
            nonlocal interleaved
            if not interleaved:
                interleaved = True
                # Another valid save commits after A's preflight but before A's transaction.
                original_write(store, "local", {"LOCAL_LLM_MODELS_URL": "http://127.0.0.1:1111/v1/models"})
                committed["file"] = self.path.read_bytes()
                committed["backup"] = self.path.with_name(self.path.name + ".bak").read_bytes()
            return original_write(store, provider, updates, **kwargs)

        with mock.patch.object(dash.routeConfig.Store, "write_provider", concurrent_write):
            with self.assertRaisesRegex(ValueError, "invalid_models_url"):
                dash.save_config("local", {"LOCAL_LLM_URL": "http://127.0.0.1:2222/v1/messages",
                                           "LOCAL_LLM_API_KEY": ""})
        stored = dash._store("local").read_provider("local")
        self.assertEqual(stored["LOCAL_LLM_URL"], "http://127.0.0.1:1111/v1/messages")
        self.assertEqual(stored["LOCAL_LLM_API_KEY"], "fixture-secret")
        dash._validate_local(stored)
        backup = self.path.with_name(self.path.name + ".bak")
        # Rejected validation changes neither the latest config nor its existing backup.
        self.assertEqual(self.path.read_bytes(), committed["file"])
        self.assertEqual(backup.read_bytes(), committed["backup"])

    def test_save_normalizes_a_base_local_url_to_the_messages_path(self):
        # The settings page accepts a bare host:port or …/v1; the storage boundary stores the
        # canonical …/v1/messages that launcher and proxy consume.
        self.put("local", LOCAL_LLM_URL="http://127.0.0.1:11434", LOCAL_LLM_MODEL="llama")
        dash.save_config("local", {"LOCAL_LLM_URL": "http://127.0.0.1:11434/v1", "LOCAL_LLM_MODEL": "llama"})
        stored = dash._store("local").read_provider("local")
        self.assertEqual(stored["LOCAL_LLM_URL"], "http://127.0.0.1:11434/v1/messages")
        dash._validate_local(stored)

    def test_snapshot_masks_secrets_and_reports_which_are_set(self):
        self.put_openrouter("vendor/model")
        snapshot = dash.config_snapshot()
        entries = snapshot["openrouter"]["fields"]
        self.assertTrue(entries["ANTHROPIC_AUTH_TOKEN"]["secret"])
        self.assertTrue(entries["ANTHROPIC_AUTH_TOKEN"]["set"])
        self.assertEqual(entries["ANTHROPIC_AUTH_TOKEN"]["value"], "")
        self.assertIn("…", entries["ANTHROPIC_AUTH_TOKEN"]["preview"])
        self.assertNotIn("abcdefghijkl", json.dumps(snapshot))
        self.assertEqual(entries["OPENROUTER_MODEL"]["value"], "vendor/model")
        self.assertEqual((snapshot["openrouter"]["source"], snapshot["openrouter"]["error"]), ("yaml", None))
        self.assertTrue(snapshot["openrouter"]["exists"])

    def test_save_keeps_comments_other_sections_and_the_stored_secret(self):
        self.write('# keep me\nopenrouter:\n  api_key: "sk-or-v1-abcdefghijkl"\n  model: "vendor/old"\n'
                   '# about local\nlocal:\n  model: "llama"\nfuture:\n  kind: codex\n')
        dash.save_config("openrouter", {"OPENROUTER_MODEL": "vendor/new", "ANTHROPIC_AUTH_TOKEN": ""})
        text = self.path.read_text(encoding="utf-8")
        self.assertIn("# keep me", text)
        self.assertIn("# about local", text)
        self.assertIn('local:\n  model: "llama"', text.replace("\r\n", "\n"))
        self.assertIn("future:\n  kind: codex", text.replace("\r\n", "\n"))
        self.assertEqual(dash.read_settings("openrouter"),
                         {"OPENROUTER_MODEL": "vendor/new", "ANTHROPIC_AUTH_TOKEN": "sk-or-v1-abcdefghijkl"})
        self.assertTrue((self.root / "openclaude.config.yaml.bak").is_file())

    def test_save_writes_a_new_secret_when_provided(self):
        self.put_openrouter("vendor/a")
        dash.save_config("openrouter", {"OPENROUTER_MODEL": "vendor/a", "ANTHROPIC_AUTH_TOKEN": "sk-or-v1-zzzzzzzzzzzz"})
        text = self.path.read_text(encoding="utf-8")
        self.assertEqual(dash.read_settings("openrouter")["ANTHROPIC_AUTH_TOKEN"], "sk-or-v1-zzzzzzzzzzzz")
        self.assertEqual(text.count("api_key:"), 1)

    def test_saving_one_service_leaves_the_other_untouched(self):
        self.put("local", LOCAL_LLM_URL="http://127.0.0.1:11434/v1/messages", LOCAL_LLM_MODEL="llama")
        self.put_openrouter()
        before = dash.read_settings("local")
        dash.save_config("openrouter", {"OPENROUTER_MODEL": "vendor/b"})
        self.assertEqual(dash.read_settings("local"), before)
        self.assertEqual(dash.read_settings("openrouter")["OPENROUTER_MODEL"], "vendor/b")

    def test_invalid_values_are_rejected_before_writing(self):
        self.put_openrouter("vendor/a")
        before = self.path.read_bytes()
        for values, reason in [
            ({"OPENROUTER_MODEL": "REPLACE_WITH_MODEL", "ANTHROPIC_AUTH_TOKEN": ""}, "invalid_model"),
            ({"OPENROUTER_MODEL": "vendor/a", "ANTHROPIC_AUTH_TOKEN": "nope"}, "invalid_key"),
            ({"OPENROUTER_MODEL": "", "ANTHROPIC_AUTH_TOKEN": ""}, "missing_openrouter_model"),
        ]:
            with self.subTest(reason=reason):
                with self.assertRaises(ValueError) as caught:
                    dash.save_config("openrouter", values)
                self.assertEqual(str(caught.exception), reason)
        self.assertEqual(self.path.read_bytes(), before)

    def test_control_and_line_separator_characters_are_refused_before_writing(self):
        self.put("local", LOCAL_LLM_URL="http://127.0.0.1:11434/v1/messages", LOCAL_LLM_MODEL="llama")
        before = self.path.read_bytes()
        for bad in ("a b", "a b", "a\u0085b", "a\x00b", "a\nb"):
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(ValueError) as caught:
                    dash.save_config("local", {"LOCAL_LLM_MODEL": bad})
                self.assertEqual(str(caught.exception), "invalid_value")
        self.assertEqual(self.path.read_bytes(), before)

    def test_local_context_window_is_a_bounded_positive_integer(self):
        base = {"LOCAL_LLM_URL": "http://127.0.0.1:11434/v1/messages", "LOCAL_LLM_MODEL": "fixture"}
        for good in ("", "  ", "32768", "128000", "1000000"):
            dash._validate_local({**base, "LOCAL_LLM_CONTEXT_WINDOW": good})
        for bad in ("abc", "-1", "0", "1.5", "128k", "99999999999", "1e5", "٣٢٠٠٠"):
            with self.assertRaisesRegex(ValueError, "invalid_local_context_window"):
                dash._validate_local({**base, "LOCAL_LLM_CONTEXT_WINDOW": bad})

    def test_local_validation_covers_url_mode_and_origin(self):
        base = {"LOCAL_LLM_URL": "http://127.0.0.1:11434/v1/messages", "LOCAL_LLM_MODEL": "fixture"}
        dash._validate_local(base)
        self.assertRaises(ValueError, dash._validate_local, {**base, "LOCAL_LLM_URL": "http://example.com/v1/messages"})
        self.assertRaises(ValueError, dash._validate_local, {**base, "LOCAL_LLM_URL": "http://127.0.0.1:11434/v1/chat"})
        self.assertRaises(ValueError, dash._validate_local, {**base, "LOCAL_LLM_ALLOW_REMOTE": "yes"})
        self.assertRaises(ValueError, dash._validate_local, {**base, "LOCAL_LLM_MODEL": ""})
        self.assertRaises(ValueError, dash._validate_local,
                          {**base, "LOCAL_LLM_MODELS_URL": "https://other.example/v1/models"})

    def test_connection_test_reports_metadata_and_inference_safely(self):
        self.put_openrouter("vendor/a")
        with mock.patch.object(dash, "_http_json", return_value=(200, {"data": [{"id": "vendor/a"}]})):
            metadata = dash.run_connection_test("openrouter", "metadata")
        self.assertTrue(metadata["ok"])
        self.assertEqual(metadata["reason"], "model_found")
        self.assertNotIn("sk-or", json.dumps(metadata))

        reply = {"model": "vendor/a", "content": [{"type": "text", "text": "OK"}]}
        with mock.patch.object(dash, "_http_json", return_value=(200, reply)):
            inference = dash.run_connection_test("openrouter", "inference")
        self.assertTrue(inference["ok"])
        self.assertEqual(inference["reason"], "ready")

        with mock.patch.object(dash, "_http_json", return_value=(200, {**reply, "model": "other/model"})):
            wrong = dash.run_connection_test("openrouter", "inference")
        self.assertFalse(wrong["ok"])
        self.assertEqual(wrong["reason"], "wrong_model")

    def test_local_inference_requires_selected_model_complete_fixed_reply_and_enough_budget(self):
        values = {"LOCAL_LLM_URL": "http://127.0.0.1:11434/v1/messages", "LOCAL_LLM_MODEL": "fixture-local"}
        reply = {"model": "fixture-local", "stop_reason": "end_turn", "content": [{"type": "text", "text": "OK"}]}
        cases = [(reply, True, "ready"), ({**reply, "model": "other"}, False, "wrong_model"),
                 ({**reply, "stop_reason": "max_tokens"}, False, "invalid_response"),
                 ({**reply, "content": []}, False, "empty_reply"),
                 ({**reply, "content": [{"type": "text", "text": "O"}]}, False, "invalid_response")]
        for response, ok, reason in cases:
            with self.subTest(reason=reason), mock.patch.object(dash, "_http_json", return_value=(200, response)) as request:
                result = dash.run_connection_test("local", "inference", values)
            self.assertEqual((result["ok"], result["reason"]), (ok, reason))
            self.assertEqual(request.call_args.args[2]["max_tokens"], 512)

    def test_connection_test_accepts_unsaved_values(self):
        with mock.patch.object(dash, "_http_json", return_value=(200, {"data": [{"id": "vendor/b"}]})):
            result = dash.run_connection_test(
                "openrouter", "metadata",
                {"OPENROUTER_MODEL": "vendor/b", "ANTHROPIC_AUTH_TOKEN": "sk-or-v1-unsavedkey1234"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["reason"], "model_found")
        self.assertNotIn("unsavedkey", json.dumps(result))
        # A key alone must still list models so the user can pick an ID; a blank model
        # reports model_not_selected instead of configuration_missing.
        with mock.patch.object(dash, "_http_json", return_value=(200, {"data": [{"id": "vendor/a"}, {"id": "vendor/b"}]})) as request:
            listed = dash.run_connection_test("openrouter", "metadata",
                                             {"ANTHROPIC_AUTH_TOKEN": "sk-or-v1-unsavedkey1234"})
        self.assertFalse(listed["ok"])
        self.assertEqual(listed["reason"], "model_not_selected")
        self.assertEqual(listed["model_count"], 2)
        self.assertEqual(request.call_args.args[1]["authorization"], "Bearer sk-or-v1-unsavedkey1234")
        self.assertNotIn("unsavedkey", json.dumps(listed))
        # A blank secret falls back to the stored value, so a saved key still works.
        self.put_openrouter("vendor/old", "sk-or-v1-storedkey1234")
        with mock.patch.object(dash, "_http_json", return_value=(200, {"data": [{"id": "vendor/c"}]})):
            fallback = dash.run_connection_test("openrouter", "metadata",
                                                {"OPENROUTER_MODEL": "vendor/c", "ANTHROPIC_AUTH_TOKEN": ""})
        self.assertTrue(fallback["ok"])

    def test_unsaved_values_are_validated_before_any_request(self):
        with mock.patch.object(dash, "_http_json") as request:
            result = dash.run_connection_test("openrouter", "metadata",
                                              {"OPENROUTER_MODEL": "vendor/b", "ANTHROPIC_AUTH_TOKEN": "bad"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "invalid_configuration")
        request.assert_not_called()

    def test_first_save_seeds_comments_from_the_example_file(self):
        example = self.root / "openclaude.config.example.yaml"
        example.write_text('# shipped comment\nopenrouter:\n  model: ""\n  api_key: ""\n', encoding="utf-8")
        self.assertFalse(self.path.exists())
        dash.save_config("openrouter", {"OPENROUTER_MODEL": "vendor/a",
                                        "ANTHROPIC_AUTH_TOKEN": "sk-or-v1-abcdefghijkl"})
        text = self.path.read_text(encoding="utf-8")
        self.assertIn("# shipped comment", text)
        self.assertEqual(dash.read_settings("openrouter"),
                         {"OPENROUTER_MODEL": "vendor/a", "ANTHROPIC_AUTH_TOKEN": "sk-or-v1-abcdefghijkl"})

    def test_connection_test_missing_configuration_and_http_errors(self):
        self.put("openrouter", OPENROUTER_MODEL="vendor/a")
        self.assertEqual(dash.run_connection_test("openrouter")["reason"], "configuration_missing")
        self.put_openrouter("vendor/a")
        import urllib.error
        with mock.patch.object(dash, "_http_json", side_effect=urllib.error.HTTPError(
                "u", 401, "denied", {}, None)):
            self.assertEqual(dash.run_connection_test("openrouter")["status"], 401)
        with mock.patch.object(dash, "_http_json", side_effect=dash.urllib.error.URLError("down")):
            self.assertEqual(dash.run_connection_test("openrouter")["reason"], "connection_failed")

    def test_legacy_env_files_are_shown_and_migrated_on_the_first_save(self):
        legacy = self.root / ".env.openrouter"
        legacy.write_text("ANTHROPIC_AUTH_TOKEN=sk-or-v1-legacykey123\nOPENROUTER_MODEL=vendor/legacy\n", encoding="utf-8")
        (self.root / ".env.local-llm").write_text("LOCAL_LLM_MODEL=llama\n", encoding="utf-8")
        before = legacy.read_bytes()
        snapshot = dash.config_snapshot()
        self.assertEqual(snapshot["openrouter"]["source"], "legacy")
        self.assertEqual(snapshot["openrouter"]["fields"]["OPENROUTER_MODEL"]["value"], "vendor/legacy")
        self.assertNotIn("legacykey", json.dumps(snapshot))
        self.assertFalse(self.path.exists())
        dash.save_config("openrouter", {"OPENROUTER_MODEL": "vendor/migrated"})
        self.assertEqual(dash.config_snapshot()["openrouter"]["source"], "yaml")
        self.assertEqual(dash.read_settings("openrouter"),
                         {"OPENROUTER_MODEL": "vendor/migrated", "ANTHROPIC_AUTH_TOKEN": "sk-or-v1-legacykey123"})
        self.assertEqual(dash.read_settings("local")["LOCAL_LLM_MODEL"], "llama")  # moved over too
        self.assertEqual(legacy.read_bytes(), before)  # the deprecated file is never touched

    def test_a_broken_settings_file_is_reported_and_never_overwritten(self):
        broken = 'openrouter:\n  model: "vendor/a"\n  bogus: 1\nlocal:\n  model: "llama"\n'
        self.write(broken)
        snapshot = dash.config_snapshot()  # must not raise
        self.assertEqual(snapshot["openrouter"]["error"], {"code": "unknown_key", "line": 3})
        self.assertIsNone(snapshot["local"]["error"])
        self.assertNotIn("vendor/a", json.dumps(snapshot["openrouter"]["error"]))
        with self.assertRaises(dash.routeConfig.ConfigError) as caught:
            dash.save_config("openrouter", {"OPENROUTER_MODEL": "vendor/b", "ANTHROPIC_AUTH_TOKEN": "sk-or-v1-abcdefghijkl"})
        self.assertEqual(caught.exception.code, "unknown_key")
        self.assertEqual(self.path.read_text(encoding="utf-8"), broken)
        # the other service is not blocked by it
        dash.save_config("local", {"LOCAL_LLM_URL": "http://127.0.0.1:11434/v1/messages", "LOCAL_LLM_MODEL": "llama2"})
        self.assertEqual(dash.read_settings("local")["LOCAL_LLM_MODEL"], "llama2")

    def test_an_undecodable_settings_file_is_reported_not_rewritten(self):
        self.path.write_bytes(b'openrouter:\n  model: "\xff"\n')
        before = self.path.read_bytes()
        snapshot = dash.config_snapshot()
        self.assertEqual(snapshot["openrouter"]["error"]["code"], "config_not_utf8")
        with self.assertRaises(dash.routeConfig.ConfigError):
            dash.save_config("openrouter", {"OPENROUTER_MODEL": "vendor/b", "ANTHROPIC_AUTH_TOKEN": "sk-or-v1-abcdefghijkl"})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse((self.root / "openclaude.config.yaml.bak").exists())


class RouteTailTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / ".route.log"
        self.enterContext(mock.patch.object(dash, "_ROUTE_TAIL",
                                            {"path": None, "events": [], "offset": 0}))

    def write(self, lines, mode="w"):
        with self.path.open(mode, encoding="utf-8") as handle:
            handle.write("".join(lines))

    def test_only_appended_lines_are_parsed(self):
        self.write([route_line("2026-01-01T00:00:00+00:00",
                              {"event": "route_selected", "provider": "openrouter", "reason": "replacement"}),
                    route_line("2026-01-01T00:00:01+00:00",
                               {"event": "route_selected", "provider": "plan", "reason": "native_feature"})])
        first = dash.parse_route_log(self.path)
        self.assertEqual(len(first), 2)
        self.write([route_line("2026-01-01T00:00:02+00:00",
                               {"event": "route_selected", "provider": "openrouter", "reason": "replacement"})],
                   mode="a")
        second = dash.parse_route_log(self.path)
        self.assertEqual(len(second), 3)
        self.assertEqual(second[-1]["ts"], "2026-01-01T00:00:02+00:00")
        self.assertEqual(dash.parse_route_log(self.path), second)  # unchanged file: no growth

    def test_incremental_append_after_large_prefix_keeps_first_line(self):
        lines = [route_line("2026-01-01T00:00:00+00:00", {"event": "route_selected", "provider": "plan", "padding": "x" * 300})]
        self.write(lines)
        self.assertEqual(len(dash.parse_route_log(self.path)), 1)
        self.write([route_line("2026-01-01T00:00:01+00:00", {"event": "route_selected", "provider": "openrouter"})], mode="a")
        events = dash.parse_route_log(self.path)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[-1]["provider"], "openrouter")

    def test_truncation_starts_over(self):
        self.write([route_line("2026-01-01T00:00:00+00:00", {"event": "route_selected", "provider": "plan"})])
        self.assertEqual(len(dash.parse_route_log(self.path)), 1)
        self.write([route_line("2026-01-01T00:00:05+00:00", {"event": "route_selected", "provider": "openrouter"})])
        events = dash.parse_route_log(self.path)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["provider"], "openrouter")

    def test_partial_trailing_line_waits_for_its_newline(self):
        self.write([route_line("2026-01-01T00:00:00+00:00", {"event": "route_selected", "provider": "plan"})])
        dash.parse_route_log(self.path)
        self.write(['2026-01-01T00:00:01+00:00 {"event": "route_sel'], mode="a")
        self.assertEqual(len(dash.parse_route_log(self.path)), 1)
        self.write(['ected", "provider": "openrouter"}\n'], mode="a")
        events = dash.parse_route_log(self.path)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[-1]["provider"], "openrouter")

    def test_replaced_log_with_same_prefix_resets_cached_events(self):
        prefix = route_line("2026-01-01T00:00:00+00:00", {"event": "prefix", "padding": "x" * 300})
        old = route_line("2026-01-01T00:00:01+00:00", {"event": "old"})
        new = route_line("2026-01-01T00:00:02+00:00", {"event": "new"})
        self.write([prefix, old])
        self.assertEqual([e["event"] for e in dash.parse_route_log(self.path)], ["prefix", "old"])
        replacement = self.root / "replacement"
        replacement.write_text(prefix + new, encoding="utf-8")
        replacement.replace(self.path)
        self.assertEqual([e["event"] for e in dash.parse_route_log(self.path)], ["prefix", "new"])

    def test_rewritten_partial_line_resets_parked_offset(self):
        self.write([route_line("2026-01-01T00:00:00+00:00", {"event": "old", "padding": "x" * 400})])
        self.assertEqual(len(dash.parse_route_log(self.path)), 1)
        new_line = route_line("2026-01-01T00:00:01+00:00", {"event": "new", "padding": "y" * 500})
        self.write([new_line[:300]])
        self.assertEqual(dash.parse_route_log(self.path), [])
        self.write([new_line[300:]], mode="a")
        self.assertEqual([item["event"] for item in dash.parse_route_log(self.path)], ["new"])

    def test_cold_tail_preserves_line_aligned_to_boundary(self):
        lines = [route_line("2026-01-01T00:00:00+00:00", {"event": event}) for event in ("a", "b", "c")]
        self.path.write_bytes("".join(lines).encode("utf-8"))
        with mock.patch.object(dash, "ROUTE_TAIL_BYTES", len((lines[1] + lines[2]).encode())):
            self.assertEqual([item["event"] for item in dash.parse_route_log(self.path)], ["b", "c"])

    def test_full_read_ignores_the_parked_offset(self):
        self.write([route_line("2026-01-01T00:00:00+00:00", {"event": "route_selected", "provider": "plan"})])
        dash.parse_route_log(self.path)
        self.assertEqual(len(dash.parse_route_log(self.path, incremental=False)), 1)

    def test_limit_keeps_the_tail(self):
        lines = [route_line(f"2026-01-01T00:00:{index:02d}+00:00",
                            {"event": "route_selected", "provider": "openrouter"}) for index in range(30)]
        self.write(lines)
        events = dash.parse_route_log(self.path, limit=5)
        self.assertEqual(len(events), 5)
        self.assertEqual(events[-1]["ts"], "2026-01-01T00:00:29+00:00")


class SnapshotReuseTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(dash, "_USAGE_SNAP",
                                            {"signature": None, "at": 0.0, "data": None}))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        usage = dash._empty_usage()
        usage["totals"]["external"] = [10, 2, 0, 0]
        self.usage = usage

    def test_unchanged_signature_skips_the_transcript_walk(self):
        with mock.patch.object(dash, "scan_sessions", return_value=self.usage) as scan:
            first = dash.usage_snapshot(signature=("2026-10-25T01:00:00Z", 3, 200))
            second = dash.usage_snapshot(signature=("2026-10-25T01:00:00Z", 3, 200))
        scan.assert_called_once()
        self.assertIs(first, second)

    def test_new_routing_event_forces_a_rescan(self):
        with mock.patch.object(dash, "scan_sessions", return_value=self.usage) as scan:
            dash.usage_snapshot(signature=("2026-10-25T01:00:00Z", 3, 200))
            dash.usage_snapshot(signature=("2026-10-25T01:05:00Z", 4, 200))
        self.assertEqual(scan.call_count, 2)

    def test_missing_signature_always_scans(self):
        with mock.patch.object(dash, "scan_sessions", return_value=self.usage) as scan:
            dash.usage_snapshot(signature=None)
            dash.usage_snapshot(signature=None)
        self.assertEqual(scan.call_count, 2)

    def test_expired_cache_rescans(self):
        with mock.patch.object(dash, "scan_sessions", return_value=self.usage) as scan:
            dash.usage_snapshot(signature=("t", 1, 200), ttl=0)
            dash.usage_snapshot(signature=("t", 1, 200), ttl=0)
        self.assertEqual(scan.call_count, 2)

    def test_routing_signature_tracks_the_last_event(self):
        routing = {"last": {"ts": "2026-10-25T02:00:00Z", "status": 200}, "recent": [{"ts": "x"}] * 4}
        self.assertEqual(dash.routing_signature(routing)[:2], ("2026-10-25T02:00:00Z", 4))
        self.assertIsNone(dash.routing_signature({})[0])

    def test_transcript_walk_finds_nested_files(self):
        projects = self.root / "projects"
        (projects / "a" / "b").mkdir(parents=True)
        (projects / "top.jsonl").write_text("{}\n", encoding="utf-8")
        (projects / "a" / "b" / "deep.jsonl").write_text("{}\n", encoding="utf-8")
        (projects / "a" / "notes.txt").write_text("x", encoding="utf-8")
        found = {path.name for path, _mtime, _size in dash._transcript_files(projects)}
        self.assertEqual(found, {"top.jsonl", "deep.jsonl"})


class ProxyMetricsTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(dash, "_live_session", return_value=(None, None)))
        self.enterContext(mock.patch.object(dash, "live_sessions", return_value=[]))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / ".proxy-metrics.json"
        self.enterContext(mock.patch.object(dash, "METRICS_FILE", self.path))

    def test_missing_file_reports_none(self):
        self.assertIsNone(dash.proxy_metrics())

    def test_counters_are_exposed_with_age(self):
        self.path.write_text(json.dumps({"requests": 4, "routes": {"external": 3, "plan": 1}}),
                             encoding="utf-8")
        data = dash.proxy_metrics()
        self.assertEqual(data["requests"], 4)
        self.assertEqual(data["routes"]["external"], 3)
        self.assertFalse(data["stale"])
        self.assertGreaterEqual(data["age_seconds"], 0)

    def test_old_file_is_marked_stale(self):
        self.path.write_text('{"requests": 1}', encoding="utf-8")
        old = time.time() - 120
        os.utime(self.path, (old, old))
        data = dash.proxy_metrics()
        self.assertTrue(data["stale"])
        self.assertGreater(data["age_seconds"], 60)

    def test_broken_json_is_ignored(self):
        self.path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(dash.proxy_metrics())

    def test_snapshot_carries_the_metrics(self):
        self.path.write_text(json.dumps({"requests": 7, "latencyMs": {"external": {"p50": 3.5}}}),
                             encoding="utf-8")
        with mock.patch.object(dash, "model_pricing", return_value={"ok": False}), \
             mock.patch.object(dash, "account_state", return_value={"ok": False}), \
             mock.patch.object(dash, "scan_sessions", return_value=dash._empty_usage()):
            data = dash.snapshot()
        self.assertEqual(data["proxy_metrics"]["requests"], 7)
        self.assertEqual(data["proxy_metrics"]["latencyMs"]["external"]["p50"], 3.5)


class HttpRedirectTests(unittest.TestCase):
    def test_authenticated_requests_never_follow_redirects(self):
        import urllib.error
        import urllib.request

        for status, method in ((302, "GET"), (303, "POST"), (307, "POST"), (308, "GET")):
            with self.subTest(status=status, method=method):
                build_opener = urllib.request.build_opener
                seen = []

                class RedirectSource(urllib.request.BaseHandler):
                    handler_order = 100

                    def https_open(self, request):
                        seen.append(request.full_url)
                        if len(seen) > 1:
                            raise AssertionError("redirect target received credentials")
                        headers = {"location": "https://other.invalid/collect"}
                        return self.parent.error("https", request, io.BytesIO(b""),
                                                 status, "redirect", headers)

                with mock.patch.object(urllib.request, "build_opener",
                                       side_effect=lambda *handlers: build_opener(*handlers, RedirectSource())):
                    with self.assertRaises(urllib.error.HTTPError) as raised:
                        dash._http_json("https://provider.invalid/v1/models",
                                        {"authorization": "Bearer fixture-secret"},
                                        body={} if method == "POST" else None)
                    self.assertEqual(raised.exception.code, status)
                    raised.exception.close()
                self.assertEqual(seen, ["https://provider.invalid/v1/models"])

class ModelCatalogTests(unittest.TestCase):
    def test_same_model_id_is_listed_once_with_the_first_rows_metadata(self):
        rows = dash._parse_models({"data": [
            {"id": " vendor/model-a ", "name": "First model", "context_length": 1000},
            {"id": "vendor/model-a", "name": "Repeated model", "context_length": 2000},
            {"id": "vendor/model-b", "name": "Other model"},
        ]})
        self.assertEqual([row["id"] for row in rows], ["vendor/model-a", "vendor/model-b"])
        self.assertEqual(rows[0]["name"], "First model")
        self.assertEqual(rows[0]["context_length"], 1000)

    def test_local_model_name_duplicates_are_removed_without_merging_different_ids(self):
        rows = dash._parse_models({"models": [
            {"name": "local-model"}, {"model": " local-model "},
            {"name": "Local-Model"}, {"name": "local-model:latest"},
        ]})
        self.assertEqual([row["id"] for row in rows], ["Local-Model", "local-model", "local-model:latest"])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.files = {
            "openrouter": {"path": self.root / "openclaude.config.yaml", "secret": {"ANTHROPIC_AUTH_TOKEN"},
                           "required": ("ANTHROPIC_AUTH_TOKEN", "OPENROUTER_MODEL"),
                           "fields": ("OPENROUTER_MODEL", "ANTHROPIC_AUTH_TOKEN")},
            "local": {"path": self.root / "openclaude.config.yaml", "secret": {"LOCAL_LLM_API_KEY"},
                      "required": ("LOCAL_LLM_URL", "LOCAL_LLM_MODEL"),
                      "fields": ("LOCAL_LLM_URL", "LOCAL_LLM_MODEL", "LOCAL_LLM_API_KEY",
                                 "LOCAL_LLM_ALLOW_REMOTE", "LOCAL_LLM_HTTP_URL", "LOCAL_LLM_MODELS_URL")},
        }
        self.enterContext(mock.patch.object(dash, "CONFIG_FILES", self.files))
        self.enterContext(mock.patch.object(dash, "_MODELS_CACHE", {}))
        self.enterContext(mock.patch.object(dash, "_PROVIDER_ENDPOINTS_CACHE", {}))
        (self.root / "openclaude.config.yaml").write_text(
            'openrouter:\n  api_key: "sk-or-v1-abcdefghijkl"\n  model: "vendor/a"\n', encoding="utf-8")

    def test_openrouter_list_is_parsed_with_pricing_and_context(self):
        payload = {"data": [
            {"id": "vendor/b", "name": "Vendor B", "context_length": 131072,
             "pricing": {"prompt": "0.0000005", "completion": "0.0000015"}},
            {"id": "vendor/a", "name": "Vendor A"},
        ]}
        with mock.patch.object(dash, "_http_json", return_value=(200, payload)) as request:
            catalog = dash.model_catalog("openrouter")
        self.assertTrue(catalog["ok"])
        self.assertEqual([row["id"] for row in catalog["models"]], ["vendor/a", "vendor/b"])
        self.assertEqual(catalog["models"][1]["context_length"], 131072)
        self.assertEqual(catalog["models"][1]["prompt_usd_per_m"], 0.5)
        self.assertEqual(catalog["models"][1]["completion_usd_per_m"], 1.5)
        self.assertNotIn("sk-or", json.dumps(catalog))
        self.assertTrue(request.call_args.args[1]["authorization"].startswith("Bearer sk-or-"))

    def test_provider_endpoint_catalog_uses_model_specific_openrouter_metadata(self):
        payload = {"data": {"endpoints": [
            {"tag":"open-inference/fp4","provider_name":"OpenInference","quantization":"fp4",
             "context_length":1048576,"pricing":{"prompt":"0.000000006","completion":"0.0000005"}},
            {"tag":"open-inference/fp4","provider_name":"duplicate","context_length":10},
            {"tag":"bad/../slug","provider_name":"invalid"},
            {"tag":"vendor/other","provider_name":"Vendor X","context_length":1000},
        ]}}
        with mock.patch.object(dash, "_http_json", return_value=(200, payload)) as request:
            result = dash.provider_endpoint_catalog("deepseek/deepseek-v4.1-flash-1017", now=1000)
        self.assertTrue(result["ok"])
        self.assertEqual([row["slug"] for row in result["endpoints"]], ["open-inference/fp4", "vendor/other"])
        self.assertEqual(result["endpoints"][0]["name"], "OpenInference")
        self.assertEqual(result["endpoints"][0]["variant"], "fp4")
        self.assertEqual(result["endpoints"][0]["context_length"], 1048576)
        self.assertEqual(result["endpoints"][0]["prompt_usd_per_m"], 0.006)
        self.assertEqual(request.call_args.args[0], "https://openrouter.ai/api/v1/models/deepseek/deepseek-v4.1-flash-1017/endpoints")
        self.assertNotIn("authorization", request.call_args.args[1])

    def test_provider_endpoint_catalog_is_model_keyed_cached_and_rejects_bad_model(self):
        payload = {"data":{"endpoints":[{"tag":"openai/gpt-oss","provider_name":"OpenAI"}]}}
        with mock.patch.object(dash, "_http_json", return_value=(200, payload)) as request:
            first = dash.provider_endpoint_catalog("vendor/model-a", now=1000)
            second = dash.provider_endpoint_catalog("vendor/model-a", now=1010)
            third = dash.provider_endpoint_catalog("vendor/model-b", now=1011)
            bad = dash.provider_endpoint_catalog("../evil", now=1012)
        self.assertFalse(first.get("cached"))
        self.assertTrue(second["cached"])
        self.assertNotEqual(first["model"], third["model"])
        self.assertEqual(request.call_count, 2)
        self.assertEqual(bad["error"], "invalid_model")

    def test_provider_endpoint_cache_expires_and_refetches(self):
        payload={"data":{"endpoints":[{"tag":"provider/one","provider_name":"Provider"}]}}
        with mock.patch.object(dash, "_http_json", return_value=(200,payload)) as request:
            dash.provider_endpoint_catalog("vendor/model", now=1000)
            fresh = dash.provider_endpoint_catalog("vendor/model", now=1000 + dash.PROVIDER_ENDPOINTS_TTL + 1)
        self.assertFalse(fresh.get("cached"))
        self.assertEqual(request.call_count, 2)

    def test_provider_endpoint_refresh_bypasses_fresh_cache(self):
        payload={"data":{"endpoints":[{"tag":"provider/one","provider_name":"Provider"}]}}
        with mock.patch.object(dash, "_http_json", return_value=(200,payload)) as request:
            dash.provider_endpoint_catalog("vendor/model", now=1000)
            result = dash.provider_endpoint_catalog("vendor/model", refresh=True, now=1001)
        self.assertFalse(result.get("cached"))
        self.assertEqual(request.call_count, 2)

    def test_provider_endpoint_cache_is_bounded_and_evicts_least_recently_used(self):
        payload={"data":{"endpoints":[{"tag":"provider/one","provider_name":"Provider"}]}}
        with mock.patch.object(dash, "_http_json", return_value=(200,payload)) as request:
            for index in range(dash.PROVIDER_ENDPOINTS_CACHE_MAX + 1):
                dash.provider_endpoint_catalog(f"vendor/model-{index}", now=1000 + index)
            before = request.call_count
            dash.provider_endpoint_catalog("vendor/model-0", now=2000)
        self.assertEqual(len(dash._PROVIDER_ENDPOINTS_CACHE), dash.PROVIDER_ENDPOINTS_CACHE_MAX)
        self.assertEqual(request.call_count, before + 1)

    def test_provider_endpoint_catalog_caps_rows_and_marks_truncation(self):
        rows=[{"tag":f"provider/{index}","provider_name":f"Provider {index}"}
              for index in range(dash.PROVIDER_ENDPOINTS_MAX_ROWS + 3)]
        with mock.patch.object(dash, "_http_json", return_value=(200,{"data":{"endpoints":rows}})):
            result=dash.provider_endpoint_catalog("vendor/model", now=1000)
        self.assertEqual(len(result["endpoints"]), dash.PROVIDER_ENDPOINTS_MAX_ROWS)
        self.assertTrue(result["truncated"])

    def test_provider_endpoint_catalog_network_failure_is_manual_fallback_and_not_cached(self):
        with mock.patch.object(dash, "_http_json", side_effect=TimeoutError("private endpoint detail")) as request:
            result=dash.provider_endpoint_catalog("vendor/model", now=1000)
            self.assertEqual(result["error"], "connection_failed")
            self.assertNotIn("private endpoint detail", json.dumps(result))
            dash.provider_endpoint_catalog("vendor/model", now=1001)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(result["endpoints"], [])

    def test_provider_endpoint_picker_keeps_auto_manual_and_stale_model_guard(self):
        page=dash.SETTINGS_PAGE
        self.assertIn("'OPENROUTER_UPSTREAM_PROVIDER'", page)
        self.assertIn("'provider_endpoint'", page)
        self.assertIn("Auto · OpenRouter 자동 선택", page)
        self.assertIn("직접 입력", page)
        self.assertIn("providerEndpointSequences.get(field) !== sequence", page)
        self.assertIn("model.value.trim() !== modelId", page)
        self.assertIn("/api/provider-endpoints?model=", page)

    def test_provider_endpoint_catalog_rejects_nonfinite_or_negative_prices(self):
        payload={"data":{"endpoints":[
            {"tag":"provider/nonfinite","provider_name":"Provider","pricing":{"prompt":"Infinity","completion":"NaN"}},
            {"tag":"provider/negative","provider_name":"Provider","pricing":{"prompt":"-0.01","completion":"-2"}},
            {"tag":"provider/free","provider_name":"Provider","pricing":{"prompt":"0","completion":"0"}},
        ]}}
        with mock.patch.object(dash, "_http_json", return_value=(200,payload)):
            result=dash.provider_endpoint_catalog("vendor/model",now=1000)
        self.assertEqual(result["endpoints"][0]["prompt_usd_per_m"],None)
        self.assertEqual(result["endpoints"][0]["completion_usd_per_m"],None)
        self.assertEqual(result["endpoints"][1]["prompt_usd_per_m"],None)
        self.assertEqual(result["endpoints"][2]["prompt_usd_per_m"],0.0)
        self.assertNotRegex(json.dumps(result,allow_nan=False), r"\b(?:NaN|Infinity)\b")

    def test_provider_endpoint_display_labels_strip_unicode_controls(self):
        payload={"data":{"endpoints":[{"tag":"provider/safe","provider_name":"Good\u202EresreveD","quantization":"fp4\u202E"}]}}
        with mock.patch.object(dash, "_http_json", return_value=(200,payload)):
            result=dash.provider_endpoint_catalog("vendor/model",now=1000)
        row=result["endpoints"][0]
        self.assertNotIn("\u202e",row["name"].lower())
        self.assertNotIn("\u202e",row["variant"].lower())
        self.assertEqual(row["slug"],"provider/safe")

    def test_provider_endpoint_catalog_sanitizes_http_errors(self):
        import urllib.error
        private_url = "https://provider.invalid/path-secret"
        error = urllib.error.HTTPError(private_url, 503, "unavailable", {}, None)
        with mock.patch.object(dash, "_http_json", side_effect=error):
            result = dash.provider_endpoint_catalog("vendor/model")
        self.assertEqual(result["error"], "http_error")
        self.assertEqual(result["status"], 503)
        self.assertNotIn(private_url, json.dumps(result))

    def test_provider_endpoint_api_requires_token_and_returns_catalog(self):
        import threading, urllib.error, urllib.request
        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with self.assertRaises(urllib.error.HTTPError) as denied:
                urllib.request.urlopen(base + "/api/provider-endpoints?model=vendor%2Fmodel", timeout=10)
            self.assertEqual(denied.exception.code, 403)
            denied.exception.close()
            with mock.patch.object(dash, "provider_endpoint_catalog", return_value={"ok":True,"model":"vendor/model","endpoints":[{"slug":"provider/x","name":"Provider X"}]}):
                request=urllib.request.Request(base+"/api/provider-endpoints?model=vendor%2Fmodel",
                    headers={"x-dashboard-token":dash.TOKEN})
                with urllib.request.urlopen(request, timeout=10) as response:
                    payload=json.loads(response.read())
            self.assertEqual(payload["model"], "vendor/model")
            self.assertEqual(payload["endpoints"][0]["slug"], "provider/x")
        finally:
            server.shutdown()
            server.server_close()

    def test_local_endpoint_is_derived_from_the_messages_url(self):
        url, _ = dash._models_endpoint("local", {"LOCAL_LLM_URL": "http://127.0.0.1:11434/v1/messages"})
        self.assertEqual(url, "http://127.0.0.1:11434/v1/models")
        url, _ = dash._models_endpoint("local", {"LOCAL_LLM_URL": "http://127.0.0.1:11434/v1/messages",
                                                 "LOCAL_LLM_MODELS_URL": "http://127.0.0.1:11434/api/tags"})
        self.assertEqual(url, "http://127.0.0.1:11434/api/tags")
        with self.assertRaises(ValueError):
            dash._models_endpoint("local", {"LOCAL_LLM_URL": "not a url"})

    def test_ollama_style_list_is_accepted(self):
        settings = self.root / "openclaude.config.yaml"
        settings.write_text(settings.read_text(encoding="utf-8")
                            + 'local:\n  url: "http://127.0.0.1:11434/v1/messages"\n  model: "llama3:8b"\n',
                            encoding="utf-8")
        with mock.patch.object(dash, "_http_json", return_value=(200, {"models": [{"name": "llama3:8b"}]})):
            catalog = dash.model_catalog("local")
        self.assertEqual(catalog["models"][0]["id"], "llama3:8b")

    def test_results_are_cached_then_refreshed(self):
        payload = {"data": [{"id": "vendor/a"}]}
        with mock.patch.object(dash, "_http_json", return_value=(200, payload)) as request:
            first = dash.model_catalog("openrouter", now=1000.0)
            second = dash.model_catalog("openrouter", now=1010.0)
            third = dash.model_catalog("openrouter", refresh=True, now=1011.0)
        self.assertFalse(first.get("cached"))
        self.assertTrue(second["cached"])
        self.assertFalse(third.get("cached"))
        self.assertEqual(request.call_count, 2)

    def test_http_errors_become_reasons_without_leaking_the_key(self):
        import urllib.error
        with mock.patch.object(dash, "_http_json",
                               side_effect=urllib.error.HTTPError("u", 401, "denied", {}, None)):
            catalog = dash.model_catalog("openrouter")
        self.assertFalse(catalog["ok"])
        self.assertEqual(catalog["error"], "authentication_failed")
        self.assertEqual(catalog["status"], 401)
        self.assertNotIn("sk-or", json.dumps(catalog))

    def test_openrouter_inference_uses_selection_but_metadata_does_not_claim_it(self):
        values = {"ANTHROPIC_AUTH_TOKEN": "sk-or-fixture", "OPENROUTER_MODEL": "vendor/a",
                  "OPENROUTER_UPSTREAM_PROVIDER": "open-inference/fp4"}
        with mock.patch.object(dash, "_effective_values", return_value=values), \
                mock.patch.object(dash, "_http_json", return_value=(200, {"model": "vendor/a", "content": [{"type": "text", "text": "OK"}]})) as request:
            dash.run_connection_test("openrouter", mode="inference")
        self.assertEqual(request.call_args.args[2]["provider"], {"only": ["open-inference/fp4"], "allow_fallbacks": False})
        values["OPENROUTER_UPSTREAM_PROVIDER"] = ""
        with mock.patch.object(dash, "_effective_values", return_value=values), \
                mock.patch.object(dash, "_http_json", return_value=(200, {"model": "vendor/a", "content": [{"type": "text", "text": "OK"}]})) as request:
            dash.run_connection_test("openrouter", mode="inference")
        self.assertEqual(request.call_args.args[2]["provider"], {"allow_fallbacks": False})

    def test_connection_check_closes_redirect_response(self):
        import urllib.error
        body = io.BytesIO(b"credential must not be returned")
        error = urllib.error.HTTPError("https://provider.invalid", 303, "redirect", {}, body)
        values = {"ANTHROPIC_AUTH_TOKEN": "sk-or-fixture", "OPENROUTER_MODEL": "vendor/a"}
        with mock.patch.object(dash, "_http_json", side_effect=error):
            result = dash.run_connection_test("openrouter", mode="inference", values=values)
        self.assertTrue(body.closed)
        self.assertEqual((result["reason"], result["status"]), ("http_error", 303))
        self.assertNotIn("credential", json.dumps(result))

    def test_catalog_closes_redirect_response_and_returns_sanitized_error(self):
        import urllib.error
        body = io.BytesIO(b"credential must not be returned")
        error = urllib.error.HTTPError("https://provider.invalid", 302, "redirect", {}, body)
        with mock.patch.object(dash, "_http_json", side_effect=error):
            catalog = dash.model_catalog("openrouter")
        self.assertTrue(body.closed)
        self.assertEqual((catalog["error"], catalog["status"]), ("http_error", 302))
        self.assertNotIn("credential", json.dumps(catalog))

    def test_empty_catalog_is_reported(self):
        with mock.patch.object(dash, "_http_json", return_value=(200, {"data": []})):
            catalog = dash.model_catalog("openrouter")
        self.assertFalse(catalog["ok"])
        self.assertEqual(catalog["error"], "empty_catalog")

    def test_unsupported_methods_answer_json_instead_of_an_html_page(self):
        import threading

        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            for method in ("PUT", "PATCH", "DELETE", "OPTIONS"):
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                try:
                    connection.request(method, "/api/status")
                    response = connection.getresponse()
                    body = response.read()
                finally:
                    connection.close()
                self.assertEqual(response.status, 405, method)
                self.assertEqual(json.loads(body), {"error": "method_not_allowed"})
        finally:
            server.shutdown()
            server.server_close()

    def test_a_foreign_host_header_is_rejected(self):
        import socket as socket_module
        import threading

        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with socket_module.create_connection(("127.0.0.1", port), timeout=10) as connection:
                connection.sendall(b"GET /api/status HTTP/1.1\r\nHost: evil.example:8787\r\n"
                                   b"Connection: close\r\n\r\n")
                chunks = []
                while True:
                    piece = connection.recv(4096)
                    if not piece:
                        break
                    chunks.append(piece)
            reply = b"".join(chunks).decode("utf-8", "replace")
            self.assertIn("403", reply.splitlines()[0])
            self.assertIn("host_rejected", reply)
        finally:
            server.shutdown()
            server.server_close()

    def test_security_headers_are_present(self):
        import threading
        import urllib.request

        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            # Header behavior is independent of the user's active proxy or account.
            with mock.patch.object(dash, "status_report", return_value={"status": "fixture"}), \
                    opener.open(f"http://127.0.0.1:{port}/api/status", timeout=15) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers.get("x-content-type-options"), "nosniff")
                self.assertEqual(response.headers.get("referrer-policy"), "no-referrer")
                self.assertEqual(response.headers.get("x-frame-options"), "DENY")
        finally:
            server.shutdown()
            server.server_close()

    def test_negative_content_length_is_rejected(self):
        import socket as socket_module
        import threading

        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with socket_module.create_connection(("127.0.0.1", port), timeout=10) as connection:
                connection.sendall(
                    b"POST /api/config HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                    + b"x-dashboard-token: " + dash.TOKEN.encode() + b"\r\n"
                    + b"content-type: application/json\r\nContent-Length: -1\r\nConnection: close\r\n\r\n")
                chunks = []
                while True:
                    piece = connection.recv(2048)
                    if not piece:
                        break
                    chunks.append(piece)
                reply = b"".join(chunks).decode("utf-8", "replace")
            self.assertIn("400", reply.splitlines()[0])
            self.assertIn("invalid_length", reply)
        finally:
            server.shutdown()
            server.server_close()

    def test_models_endpoint_requires_the_token(self):
        import threading
        import urllib.error
        import urllib.request

        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            base = f"http://127.0.0.1:{port}/api/models?provider=openrouter"
            with self.assertRaises(urllib.error.HTTPError) as denied:
                opener.open(base, timeout=10)
            denied.exception.close()
            self.assertEqual(denied.exception.code, 403)
            with mock.patch.object(dash, "model_catalog", return_value={"ok": True, "models": []}):
                request = urllib.request.Request(base, headers={"x-dashboard-token": dash.TOKEN})
                with opener.open(request, timeout=10) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.loads(response.read())["ok"], True)
        finally:
            server.shutdown()
            server.server_close()

    def test_provider_endpoint_api_requires_token_and_passes_model_only(self):
        import threading, urllib.error, urllib.request
        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            url = f"http://127.0.0.1:{port}/api/provider-endpoints?model=vendor%2Fmodel"
            with self.assertRaises(urllib.error.HTTPError) as denied:
                opener.open(url, timeout=10)
            self.assertEqual(denied.exception.code, 403)
            denied.exception.close()
            with mock.patch.object(dash, "provider_endpoint_catalog", return_value={"ok":True,"model":"vendor/model","endpoints":[]} ) as catalog:
                request = urllib.request.Request(url, headers={"x-dashboard-token":dash.TOKEN})
                with opener.open(request, timeout=10) as response:
                    self.assertEqual(response.status, 200)
                    self.assertTrue(json.loads(response.read())["ok"])
            catalog.assert_called_once_with("vendor/model")
        finally:
            server.shutdown()
            server.server_close()


class NormalizeLocalUrlTests(unittest.TestCase):
    def test_base_and_v1_forms_become_the_messages_path(self):
        self.assertEqual(dash.normalize_local_url("http://127.0.0.1:11434"), "http://127.0.0.1:11434/v1/messages")
        self.assertEqual(dash.normalize_local_url("http://127.0.0.1:11434/"), "http://127.0.0.1:11434/v1/messages")
        self.assertEqual(dash.normalize_local_url("http://127.0.0.1:11434/v1"), "http://127.0.0.1:11434/v1/messages")
        self.assertEqual(dash.normalize_local_url("http://127.0.0.1:11434/v1/"), "http://127.0.0.1:11434/v1/messages")
        self.assertEqual(dash.normalize_local_url("https://gpu.example.com:8443/v1"), "https://gpu.example.com:8443/v1/messages")
        self.assertEqual(dash.normalize_local_url("http://127.0.0.1:11434/v1/messages"), "http://127.0.0.1:11434/v1/messages")

    def test_other_paths_and_invalid_input_are_left_for_validation(self):
        self.assertEqual(dash.normalize_local_url("http://127.0.0.1:11434/v1/chat/completions"),
                         "http://127.0.0.1:11434/v1/chat/completions")
        self.assertEqual(dash.normalize_local_url("not a url"), "not a url")
        self.assertEqual(dash.normalize_local_url(""), "")
        self.assertEqual(dash.normalize_local_url(None), "")


class ModelsSearchEndpointTests(unittest.TestCase):
    """POST /api/models-search searches an unsaved Local LLM server's model list.

    The settings page lets the operator type an API Endpoint and API key and search *before*
    saving. This is the one posted-address exception, and it must never mix in stored
    credentials: the probe carries its own key and the lookup only ever derives /v1/models
    from that posted address (the save-time origin rule stays).
    """

    def _post(self, port, payload, token=True):
        import threading
        body = json.dumps(payload).encode("utf-8")
        headers = {"content-type": "application/json"}
        if token:
            headers["x-dashboard-token"] = dash.TOKEN
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/models-search", data=body, method="POST",
            headers=headers)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return request, opener

    def test_models_search_requires_the_write_token(self):
        import threading
        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            request, opener = self._post(port, {"provider": "local", "url": "http://127.0.0.1:11434/v1/messages", "key": "posted-key"}, token=False)
            with self.assertRaises(urllib.error.HTTPError) as denied:
                opener.open(request, timeout=10)
            self.assertEqual(denied.exception.code, 403)
            denied.exception.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_models_search_rejects_missing_fields_and_foreign_providers(self):
        import threading
        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            cases = (
                ({"provider": "local", "key": "posted-key"}, "invalid_local_url"),
                ({"provider": "local", "url": "http://127.0.0.1:11434/v1/messages"}, "invalid_local_key"),
                ({"provider": "local", "url": "http://127.0.0.1:11434/other", "key": "posted-key"}, "invalid_local_url"),
                ({"provider": "openrouter", "url": "http://127.0.0.1:11434/v1/messages", "key": "posted-key"}, "unknown_provider"),
            )
            for payload, error in cases:
                with mock.patch.object(dash, "_rate_ok", return_value=True):
                    request, opener = self._post(port, payload)
                    with self.assertRaises(urllib.error.HTTPError) as denied:
                        opener.open(request, timeout=10)
                    self.assertEqual(denied.exception.code, 400)
                    self.assertEqual(json.loads(denied.exception.read())["error"], error)
                    denied.exception.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_models_search_posts_only_its_own_endpoint_and_key(self):
        import threading
        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with mock.patch.object(dash, "_rate_ok", return_value=True), \
                 mock.patch.object(dash, "model_catalog", return_value={"provider": "local", "ok": True,
                     "models": [{"id": "local-model", "name": "local-model"}]}) as catalog:
                request, opener = self._post(port, {"provider": "local",
                                                   "url": "http://127.0.0.1:11435/v1/messages",
                                                   "key": "posted-key", "allow_remote": True,
                                                   "http_url": "http://127.0.0.1:11435/v1/messages"})
                with opener.open(request, timeout=10) as response:
                    self.assertEqual(response.status, 200)
                    self.assertTrue(json.loads(response.read())["ok"])
            values = catalog.call_args.kwargs["values"]
            self.assertEqual(values["LOCAL_LLM_URL"], "http://127.0.0.1:11435/v1/messages")
            self.assertEqual(values["LOCAL_LLM_API_KEY"], "posted-key")
            self.assertEqual(values["LOCAL_LLM_ALLOW_REMOTE"], "true")
            self.assertEqual(values["LOCAL_LLM_MODEL"], "model-search-probe")
            self.assertEqual(values["LOCAL_LLM_HTTP_URL"], "http://127.0.0.1:11435/v1/messages")
        finally:
            server.shutdown()
            server.server_close()

    def test_models_search_normalizes_a_base_endpoint_before_probing(self):
        import threading
        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with mock.patch.object(dash, "_rate_ok", return_value=True), \
                 mock.patch.object(dash, "model_catalog", return_value={"provider": "local", "ok": True,
                      "models": [{"id": "local-model", "name": "local-model"}]}) as catalog:
                request, opener = self._post(port, {"provider": "local",
                                                    "url": "http://127.0.0.1:11435/v1",
                                                    "key": "posted-key"})
                with opener.open(request, timeout=10) as response:
                    self.assertEqual(response.status, 200)
                    self.assertTrue(json.loads(response.read())["ok"])
            values = catalog.call_args.kwargs["values"]
            self.assertEqual(values["LOCAL_LLM_URL"], "http://127.0.0.1:11435/v1/messages")
        finally:
            server.shutdown()
            server.server_close()

    def test_local_search_values_never_falls_back_to_stored_values(self):
        values = dash._local_search_values("http://127.0.0.1:11434/v1/messages", "posted-key", False)
        self.assertEqual(values["LOCAL_LLM_URL"], "http://127.0.0.1:11434/v1/messages")
        self.assertEqual(values["LOCAL_LLM_API_KEY"], "posted-key")
        self.assertEqual(values["LOCAL_LLM_ALLOW_REMOTE"], "false")
        dash._validate_local(values)  # same rules as a real save, minus a real model id
        with self.assertRaises(ValueError):
            dash._local_search_values("", "posted-key", False)
        with self.assertRaises(ValueError):
            dash._local_search_values("http://127.0.0.1:11434/v1/messages", "", False)

    def test_local_search_covers_a_lan_http_endpoint_via_the_internal_exception(self):
        # The settings flow is endpoint -> key -> search: a LAN http endpoint (e.g. a home
        # Ollama/LM Studio box) must be searchable with endpoint+key alone. The probe applies
        # the internal-HTTP exception itself, since the operator typed both the URL and the
        # key; saving still records the exception explicitly (the settings UI pre-fills it).
        lan_url = "http://172.21.135.113:4000/v1/messages"
        auto = dash._local_search_values(lan_url, "posted-key", False)
        self.assertEqual(auto["LOCAL_LLM_HTTP_URL"], lan_url)
        dash._validate_local(auto)
        # An explicit matching exception is honoured as-is.
        with_exception = dash._local_search_values(lan_url, "posted-key", False, lan_url)
        self.assertEqual(with_exception["LOCAL_LLM_HTTP_URL"], lan_url)
        dash._validate_local(with_exception)
        # A different exception URL is no exception at all (save-time rule: it must equal the URL).
        with self.assertRaises(ValueError):
            dash._validate_local(dash._local_search_values(lan_url, "posted-key", False,
                                                          "http://172.21.135.113:4000/other"))
        # Loopback endpoints need no exception, and https endpoints are left untouched.
        dash._validate_local(dash._local_search_values("http://127.0.0.1:11434/v1/messages", "posted-key", False))
        self.assertEqual(dash._local_search_values("https://gpu.example.com/v1/messages", "posted-key", True)["LOCAL_LLM_HTTP_URL"], "")
        # Base forms are completed to the messages path before the exception logic applies.
        base = dash._local_search_values("http://172.21.135.113:4000", "posted-key", False)
        self.assertEqual(base["LOCAL_LLM_URL"], "http://172.21.135.113:4000/v1/messages")
        self.assertEqual(base["LOCAL_LLM_HTTP_URL"], "http://172.21.135.113:4000/v1/messages")
        dash._validate_local(base)
        dash._validate_local(dash._local_search_values("http://172.21.135.113:4000/v1/", "posted-key", False))

    def test_models_search_rate_limits_through_the_real_counter(self):
        """Six POSTs per minute window succeed; every later one is 429.

        The count is keyed by client address in one process-wide map, and this test freezes
        the clock for the whole process to pin the window. A request that another test left
        in flight can therefore land in the same window and spend one of the six permits,
        which made `the 7th is 429` fail about once in ten loaded runs. Assert what the limit
        guarantees — never more than six successes, and nothing but 429 after the first —
        instead of an index that depends on who else is running.
        """
        import threading
        old_counts = dict(dash._MODEL_RATE.get("counts", {}))
        old_window = dash._MODEL_RATE.get("window")
        old_monotonic = dash.time.monotonic
        payload = {"provider": "local", "url": "http://127.0.0.1:11434/v1/messages",
                   "key": "posted-key"}
        try:
            dash.time.monotonic = lambda: 1000.0  # one fixed minute window: deterministic
            dash._MODEL_RATE["counts"] = {}
            dash._MODEL_RATE["window"] = -1
            server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                with mock.patch.object(dash, "model_catalog", return_value={"provider": "local", "ok": True,
                     "models": [{"id": "local-model", "name": "local-model"}]}):
                    statuses = []
                    for _attempt in range(10):
                        request, opener = self._post(port, payload)
                        try:
                            with opener.open(request, timeout=10) as response:
                                self.assertEqual(response.status, 200)
                                statuses.append(200)
                        except urllib.error.HTTPError as denied:
                            self.assertEqual(denied.code, 429)
                            self.assertEqual(json.loads(denied.read())["error"], "rate_limited")
                            denied.close()
                            statuses.append(429)
            finally:
                server.shutdown()
                server.server_close()
        finally:
            dash.time.monotonic = old_monotonic
            dash._MODEL_RATE["counts"] = old_counts
            dash._MODEL_RATE["window"] = old_window
        allowed = statuses.count(200)
        self.assertLessEqual(allowed, 6, f"the minute window admitted {allowed} POSTs")
        self.assertGreaterEqual(statuses.count(429), 1, "the limit must answer 429")
        # Inside one frozen window the answer never flips back to 200: the permit is spent.
        self.assertEqual(set(statuses[statuses.index(429):]), {429})


class UsagePageHintTests(unittest.TestCase):
    """Static rendering details of the usage page that the API tests cannot observe."""

    def test_usage_partial_branch_is_a_template_literal_with_real_limits(self):
        """The partial branch must interpolate ${MAX_USAGE_INSTANCES}/${MAX_USAGE_CANDIDATES}."""
        hint = ("aggregate.partial?`수집 범위 일부 미확인 · 주기당 ${MAX_USAGE_INSTANCES}개, "
                "후보 최대 ${MAX_USAGE_CANDIDATES}개를 순환 조회합니다. 후보 상한 초과는 포함되지 않습니다.`")
        self.assertIn(hint, dash.JS_USAGE)
        # The single-quoted sibling at the same spot would print the literal "${...}".
        self.assertNotIn("aggregate.partial?'수집 범위 일부 미확인", dash.JS_USAGE)


class UsageStatsTests(unittest.TestCase):
    def test_live_instances_authenticate_and_never_expose_handoff_token(self):
        import threading
        import uuid
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        instance = str(uuid.uuid4())
        secret = "synthetic-private-token"
        class Proxy(BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_GET(self):
                self.send_response(200 if self.headers.get("x-local-route-token") == secret else 403)
                self.end_headers()
                self.wfile.write(json.dumps({"instanceId": instance, "configuration": {"provider": "local", "model": "fixture"},
                                             "requests": 7, "failed": 1, "inflightRequests": 2, "routes": {"external": 4, "plan": 2},
                                             "process": {"rssBytes": 1048576}, "localAdmission": {"queued": 1}, "routingTimingMs": {"total": {"p95": 50}}}).encode())
        server = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                folder = Path(directory) / ".usage-stats" / "instances" / instance
                folder.mkdir(parents=True)
                (folder / "handoff.json").write_text(json.dumps({"instance_id": instance, "provider": "local", "port": server.server_address[1], "nonce": secret}), encoding="utf-8")
                sessions, partial = dash._usage_live_sessions(Path(directory))
                self.assertFalse(partial)
                self.assertEqual(len(sessions), 1)
                self.assertEqual((sessions[0]["status"], sessions[0]["inflight"], sessions[0]["queued"], sessions[0]["rss_bytes"]), ("active", 2, 1, 1048576))
                self.assertEqual((sessions[0]["requested_model"], sessions[0]["reported_model"]), ("fixture", None))
                self.assertEqual((sessions[0]["route_external"], sessions[0]["route_plan"]), (4, 2))
                self.assertNotIn(secret, json.dumps(sessions))
        finally:
            server.shutdown()
            server.server_close()

    def test_live_instance_rotation_exposes_recording_and_reaches_later_entries(self):
        import uuid
        class Response:
            status = 200
            def __init__(self, instance): self.instance = instance
            def read(self, _size):
                return json.dumps({"instanceId": self.instance, "configuration": {"provider": "local"},
                    "usageRecording": {"enabled": True, "dropped": 2, "errors": 1, "pending": 3}}).encode()
        class Connection:
            def __init__(self, *_args, **_kwargs): self.instance = None
            def request(self, _method, _path, headers): self.instance = headers["x-local-route-token"]
            def getresponse(self): return Response(self.instance)
            def close(self): pass
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(dash.http.client, "HTTPConnection", Connection), \
                mock.patch.object(dash, "_USAGE_SCAN_OFFSET", 0):
            base = Path(directory) / ".usage-stats" / "instances"
            ids = [str(uuid.UUID(int=i+1)) for i in range(33)]
            for instance in ids:
                folder = base / instance
                folder.mkdir(parents=True)
                (folder / "handoff.json").write_text(json.dumps({"instance_id": instance, "provider": "local",
                    "port": 1234, "nonce": instance}), encoding="utf-8")
            first, partial = dash._usage_live_sessions(Path(directory), limit=32)
            second, partial2 = dash._usage_live_sessions(Path(directory), limit=32)
            self.assertTrue(partial and partial2)
            self.assertEqual(len(first), 32)
            self.assertNotIn(ids[-1], [row["instance_id"] for row in first])
            self.assertIn(ids[-1], [row["instance_id"] for row in second])
            self.assertEqual(first[0]["recording"], {"enabled": True, "dropped": 2, "errors": 1, "pending": 3})

    def test_default_live_scan_aggregates_more_than_thirty_two_instances(self):
        import uuid
        class Response:
            status = 200
            def __init__(self, instance): self.instance = instance
            def read(self, _size):
                return json.dumps({"instanceId":self.instance,"configuration":{"provider":"local"},
                    "requests":1,"failed":0,"inflightRequests":0,"process":{"rssBytes":100}}).encode()
        class Connection:
            def __init__(self, _host, port, timeout): self.instance = None
            def request(self, _method, _path, headers): self.instance = headers["x-local-route-token"]
            def getresponse(self): return Response(self.instance)
            def close(self): pass
        with (tempfile.TemporaryDirectory() as directory,
              mock.patch.object(dash.http.client, "HTTPConnection", Connection),
              mock.patch.object(dash, "_USAGE_SCAN_OFFSET", 0)):
            base = Path(directory) / ".usage-stats" / "instances"
            for number in range(1, 41):
                instance = str(uuid.UUID(int=number))
                folder = base / instance
                folder.mkdir(parents=True)
                (folder / "handoff.json").write_text(json.dumps({"instance_id":instance,"provider":"local",
                    "port":10000+number,"nonce":instance}), encoding="utf-8")
            sessions, partial = dash._usage_live_sessions(Path(directory))
        self.assertFalse(partial)
        self.assertEqual(len(sessions), 40)
        with mock.patch.object(dash, "_USAGE_STATS", {"sessions_partial":partial}):
            aggregate = dash._aggregate_live_metrics(sessions)
        self.assertEqual(aggregate["requests"], 40)
        self.assertEqual(aggregate["rss_bytes"], 4000)

    def test_live_metrics_instance_mismatch_marks_aggregate_partial(self):
        import uuid
        actual = str(uuid.UUID(int=401))
        wrong = str(uuid.UUID(int=402))
        class Response:
            status = 200
            def read(self, _size):
                return json.dumps({"instanceId": wrong, "configuration": {"provider": "local"}}).encode()
        class Connection:
            def __init__(self, *_args, **_kwargs): pass
            def request(self, *_args, **_kwargs): pass
            def getresponse(self): return Response()
            def close(self): pass
        with (tempfile.TemporaryDirectory() as directory,
              mock.patch.object(dash.http.client, "HTTPConnection", Connection)):
            folder = Path(directory) / ".usage-stats" / "instances" / actual
            folder.mkdir(parents=True)
            (folder / "handoff.json").write_text(json.dumps({"instance_id":actual,"provider":"local",
                "port":1234,"nonce":"synthetic-token"}), encoding="utf-8")
            sessions, partial = dash._usage_live_sessions(Path(directory))
        self.assertTrue(partial)
        self.assertEqual(sessions, [{"instance_id":actual,"provider":"local","status":"unknown"}])
        with mock.patch.object(dash, "_USAGE_STATS", {"sessions_partial":partial}):
            aggregate = dash._aggregate_live_metrics(sessions)
        self.assertTrue(aggregate["partial"])
        self.assertEqual(aggregate["active_instances"], 0)
        self.assertIsNone(aggregate["rss_bytes"])

    def test_empty_historical_instances_do_not_hide_active_instance(self):
        import uuid
        instance = str(uuid.UUID(int=100))
        class Response:
            status = 200
            def read(self, _size):
                return json.dumps({"instanceId": instance, "configuration": {"provider": "local"}}).encode()
        class Connection:
            def __init__(self, *_args, **_kwargs): pass
            def request(self, *_args, **_kwargs): pass
            def getresponse(self): return Response()
            def close(self): pass
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(dash.http.client, "HTTPConnection", Connection), \
                mock.patch.object(dash, "_USAGE_SCAN_OFFSET", 0):
            base = Path(directory) / ".usage-stats" / "instances"
            for number in range(1, 41):
                (base / str(uuid.UUID(int=number))).mkdir(parents=True)
            folder = base / instance
            folder.mkdir()
            (folder / "handoff.json").write_text(json.dumps({"instance_id": instance, "provider": "local",
                "port": 1234, "nonce": "synthetic-token"}), encoding="utf-8")
            sessions, partial = dash._usage_live_sessions(Path(directory))
        self.assertFalse(partial)
        self.assertEqual(len(sessions), 1)
        self.assertEqual((sessions[0]["instance_id"], sessions[0]["status"]), (instance, "active"))

    def test_unsafe_handoff_marks_live_coverage_partial(self):
        import uuid
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / ".usage-stats" / "instances" / str(uuid.uuid4())
            folder.mkdir(parents=True)
            source = root / "fixture.json"
            source.write_text("{}", encoding="utf-8")
            try:
                os.link(source, folder / "handoff.json")
            except OSError:
                self.skipTest("hard links unavailable")
            sessions, partial = dash._usage_live_sessions(root)
        self.assertEqual(sessions, [])
        self.assertTrue(partial)

    def test_snapshot_refresh_does_not_run_usage_collector(self):
        with mock.patch.object(dash, "snapshot", return_value={}), \
                mock.patch.object(dash, "_refresh_usage_stats") as usage, \
                mock.patch.object(dash.time, "sleep", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                dash._refresh_loop(1)
            usage.assert_not_called()

    def test_usage_page_and_authenticated_cached_api(self):
        import threading
        import urllib.error
        import urllib.request
        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base = f"http://127.0.0.1:{port}"
        cached = {"at": 1, "reports": {"day": {"rows": [], "coverage": "collected_only"}},
                  "sessions": [], "sessions_partial": False, "aggregate_sessions": {"active_instances": 2, "rss_bytes": 300},
                  "host_resources": {"cpu_percent": 42.0, "memory_percent": 73.0, "error": None},
                  "collection": None, "error": None}
        try:
            with opener.open(base + "/usage", timeout=10) as response:
                page = response.read().decode("utf-8")
            self.assertIn('id="usage-title"', page)
            self.assertIn('aria-current="page">사용량', page)
            with self.assertRaises(urllib.error.HTTPError) as denied:
                opener.open(base + "/api/usage-stats?period=day", timeout=10)
            self.assertEqual(denied.exception.code, 403)
            denied.exception.close()
            with mock.patch.object(dash, "_USAGE_STATS", cached):
                request = urllib.request.Request(base + "/api/usage-stats?period=day", headers={"x-dashboard-token": dash.TOKEN})
                with opener.open(request, timeout=10) as response:
                    payload = json.loads(response.read())
                self.assertEqual(payload["status"], "ready")
                self.assertEqual(payload["report"]["rows"], [])
                self.assertEqual(payload["aggregate_sessions"], {"active_instances": 2, "rss_bytes": 300})
                self.assertEqual(payload["host_resources"]["cpu_percent"], 42.0)
                request = urllib.request.Request(base + "/api/usage-stats?period=bad", headers={"x-dashboard-token": dash.TOKEN})
                with self.assertRaises(urllib.error.HTTPError) as invalid:
                    opener.open(request, timeout=10)
                self.assertEqual(invalid.exception.code, 400)
                invalid.exception.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_refresh_is_throttled_and_keeps_collection_failures_visible(self):
        import types
        calls = []
        class Ledger:
            def __init__(self, _root): pass
            def collect(self): calls.append("collect"); return {"pending": False, "errors": []}
            def report(self, period): return {"period": period, "rows": []}
        state = {"at": 0.0, "reports": {}, "sessions": [], "error": None, "collection": None,
                 "sessions_partial": False, "host_resources": {}, "aggregate_sessions": {}}
        with mock.patch.object(dash, "_USAGE_STATS", state), mock.patch.dict(sys.modules, {"usage_ledger": types.SimpleNamespace(UsageLedger=Ledger)}), \
                mock.patch.object(dash, "_usage_live_sessions", return_value=([{"status":"active","provider":"cli","requests":2,"failed":0,"inflight":1,"rss_bytes":500}], False)), \
                mock.patch.object(dash, "_sample_host_resources", return_value={"cpu_percent":42.0,"memory_percent":70.0,"error":None}):
            dash._refresh_usage_stats(now=100)
            dash._refresh_usage_stats(now=105)
            self.assertEqual(calls, ["collect"])
            self.assertEqual(set(state["reports"]), {"day", "week", "month"})
            self.assertEqual(state["host_resources"]["cpu_percent"], 42.0)
            self.assertEqual(state["aggregate_sessions"]["active_instances"], 1)
            self.assertEqual(state["aggregate_sessions"]["rss_bytes"], 500)
            Ledger.collect = lambda self: (_ for _ in ()).throw(ValueError("private secret"))
            dash._refresh_usage_stats(now=111)
            self.assertEqual(state["error"], "collection_failed")
            self.assertEqual(state["host_resources"]["cpu_percent"], 42.0)
            self.assertEqual(state["aggregate_sessions"]["active_instances"], 1)
            self.assertNotIn("private", json.dumps(state))

    def test_refresh_uses_current_collection_completeness_for_totals(self):
        import types
        class Ledger:
            def __init__(self, _root): pass
            def collect(self): return {"pending": False, "errors": []}
            def report(self, period): return {"period": period, "rows": []}
        rows = [{"status":"active", "provider":"local", "requests":5}]
        state = {"at":0.0, "reports":{}, "sessions":[], "error":None, "collection":None,
                 "sessions_partial":False, "aggregate_sessions":{}}
        with (mock.patch.object(dash, "_USAGE_STATS", state),
              mock.patch.dict(sys.modules, {"usage_ledger":types.SimpleNamespace(UsageLedger=Ledger)}),
              mock.patch.object(dash, "_usage_live_sessions", side_effect=[(rows, True), (rows, False)]),
              mock.patch.object(dash, "_sample_host_resources", return_value={})):
            dash._refresh_usage_stats(now=100)
            self.assertTrue(state["aggregate_sessions"]["partial"])
            self.assertIsNone(state["aggregate_sessions"]["requests"])
            dash._refresh_usage_stats(now=111)
            self.assertFalse(state["aggregate_sessions"]["partial"])
            self.assertEqual(state["aggregate_sessions"]["requests"], 5)


class InsightTests(unittest.TestCase):
    NOW = datetime(2026, 10, 25, 12, 0)

    def routing(self, **overrides):
        routing = {"state": "external", "last": {"age_seconds": 10},
                   "short": {"minutes": 10, "counts": {"external": 10, "plan": 0},
                             "plan_reasons": [], "failures": [], "circuit_opens": 0},
                   "counts": {"external": 10, "plan": 0}, "proxy_started_at": None}
        routing.update(overrides)
        return routing

    def usage(self, cost=1.0, external=None):
        return {"today": {"external": external or [1000, 100, 5000, 0], "plan": [0, 0, 0, 0]},
                "cost_usd": 21.0, "today_cost_usd": cost}

    def test_circuit_open_ranks_first(self):
        routing = self.routing(short={"minutes": 10, "counts": {"external": 2, "plan": 8},
                                      "plan_reasons": [["native_feature:unsupported_beta", 8]],
                                      "failures": [], "circuit_opens": 2})
        insights = dash.build_insights(routing, self.usage(), {"ok": True}, None, now=self.NOW)
        self.assertEqual(insights[0]["title"], "외부 회로 차단")
        self.assertEqual(insights[0]["level"], "critical")
        self.assertIn("2회", insights[0]["detail"])

    def test_plan_share_explains_the_top_reason(self):
        routing = self.routing(short={"minutes": 10, "counts": {"external": 3, "plan": 9},
                                      "plan_reasons": [["native_feature:unsupported_beta", 9]],
                                      "failures": [], "circuit_opens": 0})
        insights = dash.build_insights(routing, self.usage(), {"ok": False}, None, now=self.NOW)
        surge = [item for item in insights if item["title"] == "Plan 우회 급증"][0]
        self.assertEqual(surge["level"], "warn")
        self.assertIn("unsupported_beta", surge["detail"])
        self.assertIn(dash.REASON_HELP["native_feature:unsupported_beta"][1], surge["detail"])
        self.assertEqual(surge["evidence"], ["native_feature:unsupported_beta: 9"])

    def test_mild_plan_share_stays_informational(self):
        routing = self.routing(short={"minutes": 10, "counts": {"external": 7, "plan": 3},
                                      "plan_reasons": [["native_feature:token_count", 3]],
                                      "failures": [], "circuit_opens": 0})
        insights = dash.build_insights(routing, self.usage(), {"ok": False}, None, now=self.NOW)
        titles = [item["title"] for item in insights]
        self.assertIn("Plan 비중 상승", titles)
        self.assertNotIn("Plan 우회 급증", titles)

    def test_cost_projection_warns_before_the_limit_runs_out(self):
        insights = dash.build_insights(self.routing(), self.usage(cost=2.4),
                                       {"ok": True, "remaining_usd": 4.0, "limit_usd": 50}, None,
                                       now=self.NOW)
        burn = [item for item in insights if item["title"] == "한도 소진 예상"][0]
        self.assertEqual(burn["level"], "critical")
        self.assertIn("0.8일", burn["detail"])
        self.assertIn("$4.80", burn["detail"])

    def test_very_long_headroom_is_reported_as_over_a_year(self):
        # 1,000+ day projections read as noise; keep the actionable wording bounded.
        insights = dash.build_insights(self.routing(), self.usage(cost=0.01),
                                       {"ok": True, "remaining_usd": 49.0, "limit_usd": 50}, None,
                                       now=self.NOW)
        speed = [item for item in insights if item["title"] == "사용 속도"][0]
        self.assertIn("1년 이상", speed["detail"])
        self.assertNotIn("약 2", speed["detail"])

    def test_low_cache_reuse_is_flagged(self):
        usage = self.usage(cost=1.0, external=[500_000, 20_000, 1_000, 0])
        insights = dash.build_insights(self.routing(), usage, {"ok": False}, None, now=self.NOW)
        cache = [item for item in insights if item["title"] == "캐시 재사용 저하"]
        self.assertEqual(len(cache), 1)
        self.assertIn("0%", cache[0]["detail"])

    def test_latency_insight_reports_percentiles_without_claiming_generation_time(self):
        metrics = {"requests": 9, "failed": 0, "latencyMs": {
            "external": {"p50": 9000, "p95": 24_000}, "ttfb": {"p50": 1800, "p95": 2400}}}
        insights = dash.build_insights(self.routing(), self.usage(), {"ok": False}, None,
                                       metrics=metrics, now=self.NOW)
        latency = [item for item in insights if item["title"] == "응답 지연"][0]
        self.assertIn("첫 바이트 p95는 2.4초", latency["detail"])
        self.assertIn("각 백분위는 서로 다른 요청", latency["detail"])
        self.assertNotIn("생성 대기", latency["detail"])
        self.assertEqual(latency["evidence"], ["p95 24.0s", "첫 바이트 2.4s"])

    def test_latency_and_failures_come_from_proxy_metrics(self):
        metrics = {"requests": 40, "failed": 2, "latencyMs": {"external": {"p50": 900, "p95": 25_000}}}
        insights = dash.build_insights(self.routing(), self.usage(), {"ok": False}, None,
                                       metrics=metrics, now=self.NOW)
        titles = [item["title"] for item in insights]
        self.assertIn("응답 지연", titles)
        self.assertIn("실패 응답 누적", titles)
        latency = [item for item in insights if item["title"] == "응답 지연"][0]
        self.assertIn("25.0초", latency["detail"])

    def test_idle_session_is_reported_but_not_alarming(self):
        routing = self.routing(state="idle", last={"age_seconds": 3600})
        insights = dash.build_insights(routing, self.usage(), {"ok": False}, None, now=self.NOW)
        idle = [item for item in insights if item["title"] == "세션 유휴"]
        self.assertEqual(idle[0]["level"], "info")

    def test_insights_are_capped_and_sorted(self):
        routing = self.routing(state="plan", last={"age_seconds": 3600},
                               short={"minutes": 10, "counts": {"external": 1, "plan": 9},
                                      "plan_reasons": [["native_feature:unsupported_beta", 9]],
                                      "failures": [["400", 2]], "circuit_opens": 3})
        usage = self.usage(cost=2.4, external=[500_000, 20_000, 1_000, 0])
        metrics = {"requests": 10, "failed": 1, "latencyMs": {"external": {"p95": 30_000}}}
        with mock.patch.object(dash, "proxy_stale", return_value=True):
            insights = dash.build_insights(routing, usage, {"ok": True, "remaining_usd": 2.0}, None,
                                           metrics=metrics, now=self.NOW)
        self.assertLessEqual(len(insights), 5)
        scores = [item["score"] for item in insights]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertEqual(insights[0]["title"], "실행기 코드가 오래됨")

    def test_summary_line_mentions_state_cost_and_next_step(self):
        insights = dash.build_insights(self.routing(), self.usage(cost=1.5), {"ok": False}, None,
                                       now=self.NOW)
        line = dash.summary_line(self.routing(), self.usage(cost=1.5), {"ok": False}, insights)
        self.assertIn("외부 서비스로 정상 처리 중", line)
        self.assertIn("$1.500", line)

    def test_refresh_interval_follows_activity(self):
        self.assertEqual(dash.refresh_interval_ms({"state": "external"}), 2000)
        self.assertEqual(dash.refresh_interval_ms({"state": "plan"}), 2000)
        self.assertEqual(dash.refresh_interval_ms({"state": "idle"}), 10000)
        self.assertEqual(dash.refresh_interval_ms({}), 10000)


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(dash, "_live_session", return_value=(None, None)))
        self.enterContext(mock.patch.object(dash, "live_sessions", return_value=[]))

    def test_snapshot_shape_and_loopback_only_binding(self):
        with mock.patch.object(dash, "scan_sessions", return_value=dash._empty_usage()), \
             mock.patch.object(dash, "parse_route_log", return_value=[]), \
             mock.patch.object(dash, "account_state", return_value={"ok": False, "error": "configuration_missing"}), \
             mock.patch.object(dash, "model_pricing", return_value={"ok": False, "error": "configuration_missing"}), \
             mock.patch.object(dash, "proactive_alerts", return_value=[]), \
             mock.patch.object(dash, "read_settings", return_value={"OPENROUTER_MODEL": "vendor/model", "ROUTE_DEFAULT_PROVIDER": "openrouter"}):
            data = dash.snapshot()
        self.assertEqual(sorted(data),
                         ["account", "active_session", "aggregate_sessions", "alerts", "attention", "configuration_pending", "configured", "generated_at", "help",
                          "host_resources", "insights", "model", "next_model", "pricing", "proactive", "provider", "providers",
                          "proxy_metrics", "proxy_modified_at", "proxy_stale", "refresh_ms",
                          "routing", "selected_instance", "sessions", "startup_history", "summary", "summary_parts", "usage", "version"])
        self.assertEqual(data["model"], "vendor/model")
        # The version block is served without waiting for git: an unread checkout reports
        # its pending state instead of stalling the page.
        self.assertIn("local", data["version"])
        self.assertIn("update", data["version"])
        self.assertEqual(data["routing"]["state"], "unknown")
        self.assertEqual(data["alerts"], [])
        self.assertNotIn("sk-or", json.dumps(data))
        with self.assertRaises(SystemExit):
            dash.main(["--host", "0.0.0.0"])
        with self.assertRaises(SystemExit):
            dash.main(["--host", "example.invalid"])

    def test_live_model_and_pricing_do_not_switch_when_next_settings_change(self):
        with mock.patch.object(dash, "_display_session", return_value=({"provider":"local"}, {"configuration":{"model":"running-model"}}, [])), \
             mock.patch.object(dash, "_display_service", return_value=("local", {}, "next-model")), \
             mock.patch.object(dash, "parse_route_log", return_value=[]), \
             mock.patch.object(dash, "_service_finances", return_value=({},None)) as finances, \
             mock.patch.object(dash, "proactive_alerts", return_value=[]):
            data = dash.snapshot()
        self.assertEqual(data["model"], "running-model")
        self.assertEqual(data["next_model"], "next-model")
        self.assertTrue(data["configuration_pending"])
        self.assertEqual(finances.call_args.args[2], "running-model")

    def test_cached_snapshot_serves_without_rebuilding(self):
        built = {"generated_at": "2026-10-25T03:00:00+00:00", "routing": {}, "usage": {}, "account": {},
                 "model": None, "alerts": []}
        with mock.patch.object(dash, "_SNAPSHOT", {"at": 1.0, "data": built}), \
             mock.patch.object(dash, "snapshot", side_effect=AssertionError("must not rebuild")):
            served = dash.cached_snapshot()
        # The cached body is served when it is fresh; the wrapper only adds freshness facts.
        self.assertEqual(served["routing"], built["routing"])
        self.assertGreater(served["snapshot_age_seconds"], dash.SNAPSHOT_STALE_SECONDS)
        self.assertEqual([alert["code"] for alert in served["alerts"]], ["snapshot_stale"])

    def test_cached_snapshot_reports_fresh_age_without_alerts(self):
        built = {"generated_at": "2026-10-25T03:00:00+00:00", "routing": {}, "usage": {}, "account": {},
                 "model": None, "alerts": []}
        with mock.patch.object(dash, "_SNAPSHOT", {"at": time.monotonic(), "data": built}), \
             mock.patch.object(dash, "snapshot", side_effect=AssertionError("must not rebuild")):
            served = dash.cached_snapshot()
        self.assertLess(served["snapshot_age_seconds"], 5)
        self.assertEqual(served["alerts"], [])

    def test_cached_snapshot_surfaces_a_failed_refresh(self):
        built = {"generated_at": "2026-10-25T03:00:00+00:00", "routing": {}, "usage": {}, "account": {},
                 "model": None, "alerts": []}
        with mock.patch.object(dash, "_SNAPSHOT",
                               {"at": time.monotonic(), "data": built, "error": "transcript_scan_failed"}), \
             mock.patch.object(dash, "snapshot", side_effect=AssertionError("must not rebuild")):
            served = dash.cached_snapshot()
        self.assertEqual(served["snapshot_error"], "transcript_scan_failed")
        self.assertEqual([alert["code"] for alert in served["alerts"]], ["snapshot_refresh_failed"])
        self.assertEqual(dash.status_exit_code(served), 3)

    def test_empty_usage_has_stable_shape(self):
        usage = dash._empty_usage()
        self.assertEqual(usage["totals"]["external"], [0, 0, 0, 0])
        self.assertEqual(usage["session_count"], 0)
        self.assertEqual(usage["timeline"], [])
        self.assertIsNone(usage["cost_usd"])
        self.assertRegex(usage["current_hour"], r"^\d{4}-\d{2}-\d{2}T\d{2}$")


class CliSettingsTests(unittest.TestCase):
    """The CLI card detects installed clients and runs one fixed connection test; it never routes."""

    def setUp(self):
        import types

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "openclaude.config.yaml"
        files = {name: {**spec, "path": self.path} for name, spec in dash.CONFIG_FILES.items()}
        self.enterContext(mock.patch.object(dash, "CONFIG_FILES", files))

        class CliError(ValueError):
            def __init__(self, code):
                self.code = code
                super().__init__(code)

        self.calls = []
        fake = types.ModuleType("routeCli")
        fake.KINDS = ("codex", "grok", "claude")
        fake.CliError = CliError

        def validate_binary(kind, path):
            if not str(path).startswith("C:\\tools\\" + kind):
                raise CliError("binary_name_mismatch")
            return path

        def detect_all(pinned=None):
            self.calls.append(("detect_all", pinned))
            return [{"kind": "codex", "found": True, "name": "codex.cmd", "dir": "C:\\npm", "via": "PATH",
                     "version": "0.164.0", "reason": None},
                    {"kind": "grok", "found": False, "name": None, "dir": None, "via": None,
                     "version": None, "reason": "not_found"},
                    {"kind": "claude", "found": True, "name": "claude.cmd", "dir": "C:\\npm", "via": "known-dir",
                     "version": "2.1.310", "reason": None}]

        def connection_test(kind, **options):
            self.calls.append(("connection_test", kind, options))
            return {"ok": True, "reason": "ready", "kind": kind, "version": "0.164.0", "exit_code": 0,
                    "elapsed_ms": 1200, "stdout": "SHOULD NOT LEAK"}

        fake.validate_binary, fake.detect_all, fake.connection_test = validate_binary, detect_all, connection_test
        # Native model catalog probes are opt-in per test; default fixtures model missing binaries.
        fake.find_binary = lambda kind: None
        self.fake = fake
        self.enterContext(mock.patch.dict(sys.modules, {"routeCli": fake}))

    def valid(self, **extra):
        return {"CLI_KIND": "codex", "CLI_MODEL": "gpt-x", "CLI_BINARY": "", "CLI_TIMEOUT_S": "45", **extra}

    def test_the_cli_section_is_saved_validated_and_counts_as_a_routing_service(self):
        self.assertFalse(dash.any_provider_configured())
        dash.save_config("cli", self.valid())
        self.assertEqual(dash.read_settings("cli"),
                         {"CLI_KIND": "codex", "CLI_MODEL": "gpt-x", "CLI_TIMEOUT_S": "45"})
        snapshot = dash.config_snapshot()["cli"]
        self.assertEqual(snapshot["fields"]["CLI_KIND"]["value"], "codex")
        self.assertFalse(snapshot["fields"]["CLI_KIND"]["secret"])
        self.assertTrue(dash.any_provider_configured())
        dash.save_default_provider("cli")
        self.assertEqual(dash.config_snapshot()["default_provider"], "cli")

    def test_cli_diagnostics_separate_requested_and_reported_models_without_spawning(self):
        dash.save_config("cli", self.valid(CLI_MODEL="requested-model"))
        dash.save_default_provider("cli")
        started = datetime.now(timezone.utc).isoformat()
        session = {"provider": "cli", "started": started}
        metrics = {"startedAt": started, "configuration": {"provider": "cli", "cliKind": "codex",
                   "requestedModel": "requested-model", "model": None, "usageMeasured": False}}
        with mock.patch.object(dash, "_live_session", return_value=(session, metrics)), \
                mock.patch.object(dash, "parse_route_log", return_value=[]), \
                mock.patch.object(dash, "_cli_detection", side_effect=AssertionError("read-only must not spawn")), \
                mock.patch.object(dash, "_cli_test", side_effect=AssertionError("read-only must not infer")):
            report = dash.diagnostics_report()
        self.assertEqual(report["configuration"]["next_provider"], "cli")
        self.assertEqual(report["configuration"]["configured_model"], "requested-model")
        self.assertEqual(report["session"]["requested_model"], "requested-model")
        self.assertIsNone(report["session"]["loaded_model"])
        self.assertEqual(report["session"]["model_status"], "unreported")
        self.assertFalse(report["session"]["usage_measured"])
        self.assertFalse(report["inference_performed"])
        self.assertIn("cli_model_unreported", [entry["code"] for entry in report["checks"]])

    def test_invalid_values_are_rejected_before_writing(self):
        dash.save_config("cli", self.valid())
        before = self.path.read_bytes()
        cases = [({"CLI_KIND": "gemini"}, "invalid_cli_kind"), ({"CLI_KIND": ""}, "missing_cli_kind"),
                 ({"CLI_MODEL": "bad model!"}, "invalid_cli_model"), ({"CLI_MODEL": "-x"}, "invalid_cli_model"),
                 ({"CLI_BINARY": "C:\\evil\\codex.exe"}, "invalid_cli_binary"),
                 ({"CLI_TIMEOUT_S": "5"}, "invalid_cli_timeout"), ({"CLI_TIMEOUT_S": "121"}, "invalid_cli_timeout"),
                 ({"CLI_TIMEOUT_S": "abc"}, "invalid_cli_timeout"), ({"CLI_TIMEOUT_S": "\u0663\u0660"}, "invalid_cli_timeout")]
        for override, reason in cases:
            with self.subTest(reason=reason, override=override):
                with self.assertRaises(ValueError) as caught:
                    dash.save_config("cli", {**self.valid(), **override})
                self.assertEqual(str(caught.exception), reason)
        self.assertEqual(self.path.read_bytes(), before)
        dash.save_config("cli", self.valid(CLI_BINARY="C:\\tools\\codex.exe"))  # a matching pin is accepted
        self.assertEqual(dash.read_settings("cli")["CLI_BINARY"], "C:\\tools\\codex.exe")

    def test_saving_the_cli_section_leaves_the_routing_services_alone(self):
        self.path.write_text('openrouter:\n  model: "vendor/a"\n  api_key: "sk-or-v1-abcdefghijkl"\n', encoding="utf-8")
        before = dash.read_settings("openrouter")
        dash.save_config("cli", self.valid())
        self.assertEqual(dash.read_settings("openrouter"), before)

    def test_detection_test_returns_only_safe_fields(self):
        result = dash.run_connection_test("cli", "metadata", self.valid(CLI_KIND="grok"))
        self.assertEqual((result["ok"], result["reason"], result["kind"]), (False, "not_found", "grok"))
        result = dash.run_connection_test("cli", "metadata", self.valid(CLI_KIND="codex"))
        self.assertEqual((result["ok"], result["reason"], result["version"]), (True, "detected", "0.164.0"))
        self.assertEqual(dash.run_connection_test("cli", "metadata", {"CLI_KIND": "nope"})["reason"],
                         "invalid_configuration")

    def test_the_connection_test_uses_the_model_backend_and_keeps_actual_model_unknown(self):
        import types
        backend = mock.Mock(protocol_model="cli/codex", version="0.165.0")
        backend.generate.return_value = ({"content": [{"type": "text", "text": "OK"}], "stop_reason": "end_turn"},
                                         {"reported_model": None, "usage_measured": False})
        constructor = mock.Mock(return_value=backend)
        with mock.patch.dict(sys.modules, {"cliBackend": types.SimpleNamespace(Backend=constructor)}):
            result = dash.run_connection_test("cli", "inference", self.valid(CLI_MODEL="m-1"))
        self.assertEqual(result["reason"], "ok")
        self.assertIsNone(result["model"])
        self.assertEqual(result["model_status"], "unreported")
        self.assertFalse(result["usage_measured"])
        self.assertEqual(constructor.call_args.args[0]["CLI_MODEL"], "m-1")
        self.assertEqual(backend.generate.call_args.args[0]["model"], "cli/codex")
        self.assertFalse([call for call in self.calls if call[0] == "connection_test"])

    def test_backend_errors_are_sanitized_and_unverified_versions_fail_closed(self):
        import types
        for code, expected in (("backend_version_unverified", "backend_version_unverified"),
                               ("secret C:/private/path", "cli_backend_failed")):
            error = ValueError("SHOULD NOT LEAK")
            error.code = code
            with mock.patch.dict(sys.modules, {"cliBackend": types.SimpleNamespace(Backend=mock.Mock(side_effect=error))}):
                result = dash.run_connection_test("cli", "inference", self.valid())
            self.assertEqual(result["reason"], expected)
            self.assertNotIn("SHOULD NOT LEAK", json.dumps(result))
            self.assertNotIn("private", json.dumps(result))

    def test_unsaved_values_are_validated_before_anything_runs(self):
        result = dash.run_connection_test("cli", "inference", self.valid(CLI_TIMEOUT_S="999"))
        self.assertEqual(result["reason"], "invalid_configuration")
        self.assertFalse([call for call in self.calls if call[0] == "connection_test"])

    def test_a_missing_helper_module_is_reported_instead_of_crashing(self):
        with mock.patch.dict(sys.modules, {"routeCli": None}):
            self.assertEqual(dash.run_connection_test("cli", "metadata", self.valid())["reason"], "cli_module_missing")
            with self.assertRaises(ImportError):
                dash._cli_detection({})

    def test_detection_passes_the_saved_pinned_binary_to_the_cli_probe(self):
        # The settings card fills its path from this detection, so a pinned path must be honoured.
        values = self.valid(CLI_BINARY="C:\\tools\\codex.exe")
        kinds = dash._cli_detection(values)
        self.assertEqual([call for call in self.calls if call[0] == "detect_all"],
                         [("detect_all", {"codex": "C:\\tools\\codex.exe"})])
        self.assertEqual([row["kind"] for row in kinds], ["codex", "grok", "claude"])
        self.assertTrue(kinds[0]["found"])

    def test_detection_without_a_pinned_binary_uses_the_default_probe(self):
        dash._cli_detection({"CLI_KIND": "codex", "CLI_BINARY": ""})
        self.assertEqual([call for call in self.calls if call[0] == "detect_all"], [("detect_all", None)])

    def test_cli_catalog_reads_only_visible_valid_codex_slugs(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {"CODEX_HOME": directory}):
            path = Path(directory) / "models_cache.json"
            path.write_text(json.dumps({"identity": "PRIVATE", "models": [
                {"slug": "gpt-test", "visibility": "list", "description": "PRIVATE"},
                {"slug": "gpt-test", "visibility": "list"},
                {"slug": "hidden", "visibility": "hide"},
                {"slug": "bad model", "visibility": "list"}]}), encoding="utf-8")
            catalog = dash.model_catalog("cli", kind="codex")
            self.assertTrue(catalog["ok"])
            self.assertEqual(catalog["models"], [{"id": "gpt-test", "name": "gpt-test"}])
            self.assertEqual(catalog["source"], "codex_local_cache")
            self.assertNotIn("PRIVATE", json.dumps(catalog))
            path.write_text("not-json", encoding="utf-8")
            self.assertEqual(dash.model_catalog("cli", kind="codex")["error"], "cache_invalid")
            path.unlink()
            self.assertEqual(dash.model_catalog("cli", kind="codex")["error"], "cache_unavailable")
        self.assertEqual(dash.model_catalog("cli", kind="claude")["error"], "not_found")
        self.assertEqual(dash.model_catalog("cli", kind="grok")["error"], "not_found")
        self.assertEqual(dash.model_catalog("cli", kind="unknown")["error"], "invalid_cli_kind")

    def test_native_cli_catalogs_return_model_ids_for_claude_and_grok(self):
        self.fake.find_binary = lambda kind: {"path": f"C:/bin/{kind}.exe"}
        self.fake.resolve_command = lambda path: [path]
        self.fake.child_env = lambda kind: {"PATH": "safe"}
        outputs = [
            {"timed_out": False, "exit_code": 0,
             "stdout": b"| Fable 5.1 | `claude-fable-5-1` |\\n| Sonnet 5.5 | `claude-sonnet-5-5` |"},
            {"timed_out": False, "exit_code": 0,
             "stdout": b"Available models:\\n  * grok-4.7 (default)\\n  - grok-4.7-build-fast\\n  - grok-4.6"}]
        self.fake.run_safely = mock.Mock(side_effect=outputs)
        claude = dash.model_catalog("cli", kind="claude")
        grok = dash.model_catalog("cli", kind="grok")
        self.assertEqual([row["id"] for row in claude["models"]],
                         ["claude-fable-5-1", "claude-sonnet-5-5"])
        self.assertEqual([row["id"] for row in grok["models"]],
                         ["grok-4.7", "grok-4.7-build-fast", "grok-4.6"])
        self.assertEqual(self.fake.run_safely.call_count, 2)
        self.assertTrue(claude["ok"] and grok["ok"])

    def test_the_detection_endpoint_needs_the_session_token(self):
        import threading
        import urllib.error
        import urllib.request

        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            url = f"http://127.0.0.1:{port}/api/cli"
            with self.assertRaises(urllib.error.HTTPError) as denied:
                opener.open(url, timeout=10)
            denied.exception.close()
            self.assertEqual(denied.exception.code, 403)
            request = urllib.request.Request(url, headers={"x-dashboard-token": dash.TOKEN})
            with opener.open(request, timeout=10) as response:
                kinds = json.loads(response.read())["kinds"]
            self.assertEqual([row["kind"] for row in kinds], ["codex", "grok", "claude"])
        finally:
            server.shutdown()
            server.server_close()


class RequestShapeTests(unittest.TestCase):
    """request_shape events say what a request looks like, never what it says."""

    def event(self, now, minutes_ago=1, **fields):
        stamp = (now - timedelta(minutes=minutes_ago)).isoformat()
        return {"ts": stamp, "event": "request_shape", **fields}

    def test_counts_by_family_with_text_only_candidates(self):
        now = datetime.now(timezone.utc)
        events = [
            self.event(now, family="sonnet", tools=True, tool_blocks=False, media=False, stream=True),
            self.event(now, family="sonnet", tools=False, tool_blocks=False, media=False, stream=True),
            self.event(now, family="sonnet", tools=False, tool_blocks=True, media=False, stream=True),
            self.event(now, family="haiku", tools=False, tool_blocks=False, media=False, stream=False),
            self.event(now, family="haiku", tools=False, tool_blocks=False, media=True, stream=False),
            self.event(now, family="opus", tools=True, tool_blocks=True, media=False, stream=True),
        ]
        shapes = dash.routing_state(events, now=now)["shapes"]
        self.assertEqual(shapes["total"], 6)
        self.assertEqual(shapes["by_family"]["sonnet"], {"no_tools": 2, "tools": 1})
        self.assertEqual(shapes["by_family"]["haiku"], {"no_tools": 2, "tools": 0})
        self.assertEqual(shapes["by_family"]["opus"], {"no_tools": 0, "tools": 1})
        # a tool_result block or an image makes a request unfit for a text-only backend
        self.assertEqual(shapes["text_only"], {"sonnet": 1, "haiku": 1})

    def test_old_events_unknown_families_and_non_boolean_flags(self):
        now = datetime.now(timezone.utc)
        events = [
            self.event(now, minutes_ago=dash.ROUTE_WINDOW + 5, family="sonnet", tools=False),
            self.event(now, family="gemini", tools=False, tool_blocks=False, media=False),
            self.event(now, family="sonnet", tools="true", tool_blocks="yes", media=1),
            self.event(now),  # fields missing entirely
        ]
        shapes = dash.routing_state(events, now=now)["shapes"]
        self.assertEqual(shapes["total"], 3)  # the old one is outside the window
        self.assertEqual(shapes["by_family"]["other"], {"no_tools": 2, "tools": 0})
        # only literal booleans count as true: the string and integer flags do not
        self.assertEqual(shapes["by_family"]["sonnet"], {"no_tools": 1, "tools": 0})
        self.assertEqual(shapes["text_only"], {"other": 2, "sonnet": 1})

    def test_without_the_events_the_totals_are_zero_and_routing_is_unaffected(self):
        now = datetime.now(timezone.utc)
        selected = {"ts": (now - timedelta(seconds=5)).isoformat(), "event": "route_selected",
                    "provider": "openrouter", "reason": "replacement", "model": "vendor/model"}
        state = dash.routing_state([selected], now=now)
        self.assertEqual(state["shapes"], {"total": 0, "by_family": {}, "text_only": {}})
        self.assertEqual(state["state"], "external")
        with_shape = dash.routing_state([selected, self.event(now, family="sonnet", tools=True)], now=now)
        self.assertEqual(with_shape["state"], "external")
        self.assertEqual(with_shape["counts"], state["counts"])

    def test_they_do_not_flood_the_recent_event_list(self):
        now = datetime.now(timezone.utc)
        selected = {"ts": (now - timedelta(seconds=30)).isoformat(), "event": "route_selected",
                    "provider": "plan", "reason": "native_feature"}
        events = [selected] + [self.event(now, family="sonnet", tools=True) for _ in range(40)]
        recent = dash.routing_state(events, now=now)["recent"]
        self.assertEqual([row["event"] for row in recent], ["route_selected"])

    def test_the_status_report_exposes_the_shapes(self):
        now = datetime.now(timezone.utc)
        events = [self.event(now, family="sonnet", tools=False, tool_blocks=False, media=False)]
        with mock.patch.object(dash, "parse_route_log", return_value=events), \
                mock.patch.object(dash, "read_settings", return_value={"OPENROUTER_MODEL": "vendor/model"}):
            report = dash.status_report(offline=True)
        self.assertEqual(report["request_shapes"]["text_only"], {"sonnet": 1})


class UrlMaskingTests(unittest.TestCase):
    """Server addresses are masked like keys; optional ones can still be cleared on purpose."""

    URL = "http://127.0.0.1:11434/v1/messages"
    MODELS = "http://127.0.0.1:11434/v1/models"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "openclaude.config.yaml"
        self.enterContext(mock.patch.object(dash, "CONFIG_FILES", {"local": {
            "path": self.path,
            "secret": {"LOCAL_LLM_API_KEY", "LOCAL_LLM_URL", "LOCAL_LLM_HTTP_URL", "LOCAL_LLM_MODELS_URL"},
            "clearable": {"LOCAL_LLM_HTTP_URL", "LOCAL_LLM_MODELS_URL"},
            "required": ("LOCAL_LLM_URL", "LOCAL_LLM_MODEL"),
            "fields": ("LOCAL_LLM_URL", "LOCAL_LLM_MODEL", "LOCAL_LLM_API_KEY",
                       "LOCAL_LLM_ALLOW_REMOTE", "LOCAL_LLM_HTTP_URL", "LOCAL_LLM_MODELS_URL")}}))
        self.path.write_text(f'local:\n  url: "{self.URL}"\n  model: "llama"\n  models_url: "{self.MODELS}"\n',
                             encoding="utf-8")

    def stored(self):
        return dash.read_settings("local")

    def test_mask_url_hides_host_credentials_and_query(self):
        self.assertEqual(dash._mask_url(""), "")
        self.assertEqual(dash._mask_url(self.URL), "http://12•••••.1:11434/v1/messages")
        self.assertEqual(dash._mask_url("http://gpu/v1/messages"), "http://g•••/v1/messages")
        self.assertEqual(dash._mask_url("http://[::1]:8080/v1/messages"), "http://[:•••]:8080/v1/messages")
        hidden = dash._mask_url("https://user:pw@llm.example.com/v1/messages?token=abc#frag")
        self.assertEqual(hidden, "https://•••@ll•••••••••••om/v1/messages?•••")
        custom = dash._mask_url("http://127.0.0.1:11434/v1/models/sk-live-SECRET")
        self.assertNotIn("SECRET", custom, "a custom path can carry a credential")
        self.assertTrue(custom.endswith("/•••"), custom)
        for leaked in ("user", "pw", "token", "abc", "frag", "example"):
            self.assertNotIn(leaked, hidden)
        for bad in ("not a url", "ftp://host/x", "http://host:99999/x", "http://"):
            self.assertEqual(dash._mask_url(bad), "•" * 8)

    def test_snapshot_never_returns_a_stored_address(self):
        snapshot = dash.config_snapshot()
        fields = snapshot["local"]["fields"]
        for name in ("LOCAL_LLM_URL", "LOCAL_LLM_MODELS_URL"):
            self.assertTrue(fields[name]["secret"])
            self.assertTrue(fields[name]["set"])
            self.assertEqual(fields[name]["value"], "")
        self.assertEqual(fields["LOCAL_LLM_URL"]["preview"], "http://12•••••.1:11434/v1/messages")
        self.assertNotIn("127.0.0.1", json.dumps(snapshot))
        self.assertFalse(fields["LOCAL_LLM_URL"]["clearable"])
        self.assertTrue(fields["LOCAL_LLM_MODELS_URL"]["clearable"])
        self.assertFalse(fields["LOCAL_LLM_HTTP_URL"]["set"])
        self.assertEqual(fields["LOCAL_LLM_MODEL"]["value"], "llama")

    def test_an_empty_address_keeps_the_stored_one(self):
        dash.save_config("local", {"LOCAL_LLM_URL": "", "LOCAL_LLM_MODEL": "llama2",
                                   "LOCAL_LLM_MODELS_URL": ""})
        stored = self.stored()
        self.assertEqual(stored["LOCAL_LLM_URL"], self.URL)
        self.assertEqual(stored["LOCAL_LLM_MODELS_URL"], self.MODELS)
        self.assertEqual(stored["LOCAL_LLM_MODEL"], "llama2")

    def test_a_typed_address_replaces_the_stored_one(self):
        other = "http://127.0.0.1:9000/v1/messages"
        dash.save_config("local", {"LOCAL_LLM_URL": other, "LOCAL_LLM_MODEL": "llama",
                                   "LOCAL_LLM_MODELS_URL": "http://127.0.0.1:9000/v1/models"})
        self.assertEqual(self.stored()["LOCAL_LLM_URL"], other)

    def test_clear_erases_an_optional_address(self):
        dash.save_config("local", {"LOCAL_LLM_MODEL": "llama"}, clear=["LOCAL_LLM_MODELS_URL"])
        self.assertEqual(self.stored().get("LOCAL_LLM_MODELS_URL", ""), "")
        self.assertFalse(dash.config_snapshot()["local"]["fields"]["LOCAL_LLM_MODELS_URL"]["set"])
        self.assertEqual(self.stored()["LOCAL_LLM_URL"], self.URL)

    def test_clear_wins_over_a_posted_value(self):
        dash.save_config("local", {"LOCAL_LLM_MODEL": "llama", "LOCAL_LLM_MODELS_URL": self.MODELS},
                         clear=["LOCAL_LLM_MODELS_URL"])
        self.assertEqual(self.stored().get("LOCAL_LLM_MODELS_URL", ""), "")

    def test_clear_rejects_required_keys_and_unknown_names_without_writing(self):
        before = self.path.read_text(encoding="utf-8")
        for bad in (["LOCAL_LLM_URL"], ["LOCAL_LLM_API_KEY"], ["NOPE"], [1], "LOCAL_LLM_MODELS_URL", {"a": 1},
                    ["LOCAL_LLM_MODELS_URL"] * 17):
            with self.assertRaises(ValueError) as caught:
                dash.save_config("local", {"LOCAL_LLM_MODEL": "llama"}, clear=bad)
            self.assertEqual(str(caught.exception), "invalid_clear")
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)
        self.assertFalse((self.root / "openclaude.config.yaml.bak").exists())

    def test_clearing_the_exception_a_url_depends_on_is_rejected(self):
        internal = "http://llm.corp.example/v1/messages"
        self.path.write_text(f'local:\n  url: "{internal}"\n  model: "llama"\n  http_url: "{internal}"\n',
                             encoding="utf-8")
        before = self.path.read_text(encoding="utf-8")
        with self.assertRaises(ValueError):
            dash.save_config("local", {"LOCAL_LLM_MODEL": "llama"}, clear=["LOCAL_LLM_HTTP_URL"])
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_connection_results_and_model_lists_do_not_echo_the_address(self):
        with mock.patch.object(dash, "_http_json", side_effect=OSError("boom")):
            result = dash.run_connection_test("local", "metadata")
            catalog = dash.model_catalog("local", refresh=True)
        self.assertNotIn("127.0.0.1", json.dumps(result) + json.dumps(catalog))


class OpenPageTests(unittest.TestCase):
    """--open sends the browser to a dashboard page without touching any settings file."""

    def run_serve(self, **kwargs):
        class Stub:
            server_address = ("127.0.0.1", 8787)

            def serve_forever(self):
                raise KeyboardInterrupt

            def server_close(self):
                pass

        with (mock.patch.object(dash, "DashboardServer", return_value=Stub()),
              mock.patch.object(dash.threading, "Thread"),
              mock.patch.object(dash, "_stop_previous"),
              mock.patch.object(dash, "_write_pid_record"),
              mock.patch.object(dash, "_read_pid_record", return_value=None),
              mock.patch.object(dash.webbrowser, "open") as opener,
              contextlib.redirect_stdout(io.StringIO())):
            dash.serve(**kwargs)
        return opener

    def test_open_page_launches_the_browser_on_that_page(self):
        from urllib.parse import quote
        opener = self.run_serve(open_page="settings")
        opener.assert_called_once_with(
            "http://127.0.0.1:8787/settings#token=" + quote(dash.TOKEN, safe=""))

    def test_default_serve_does_not_open_a_browser(self):
        self.run_serve().assert_not_called()

    def test_open_flag_defaults_to_the_settings_page(self):
        with mock.patch.object(dash, "serve") as serve:
            dash.main(["--open"])
            dash.main([])
        self.assertEqual(serve.call_args_list[0].kwargs["open_page"], "settings")
        self.assertIsNone(serve.call_args_list[1].kwargs["open_page"])


class LegacyMigrationSaveTests(unittest.TestCase):
    """Saving one service must not shadow another value still read from a legacy .env file."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = self.root / "openclaude.config.yaml"
        self.enterContext(mock.patch.object(dash, "CONFIG_FILES", {
            "openrouter": {"path": self.config,
                           "secret": {"ANTHROPIC_AUTH_TOKEN"},
                           "required": ("ANTHROPIC_AUTH_TOKEN", "OPENROUTER_MODEL"),
                           "fields": ("OPENROUTER_MODEL", "ANTHROPIC_AUTH_TOKEN")}}))

    def test_saving_a_model_keeps_the_legacy_key(self):
        self.config.write_text('local:\n  model: "keep"\n', encoding="utf-8")
        (self.root / ".env.openrouter").write_text(
            "ANTHROPIC_AUTH_TOKEN=sk-or-legacy\nOPENROUTER_MODEL=vendor/old\n", encoding="utf-8")
        dash.save_config("openrouter", {"OPENROUTER_MODEL": "vendor/new"})
        values = dash.read_settings("openrouter")
        self.assertEqual(values["OPENROUTER_MODEL"], "vendor/new")
        self.assertEqual(values["ANTHROPIC_AUTH_TOKEN"], "sk-or-legacy")
        self.assertEqual(dash.config_snapshot()["openrouter"]["fields"]["ANTHROPIC_AUTH_TOKEN"]["set"], True)


class ConfigEndpointAuthTests(unittest.TestCase):
    """Settings are session-scoped even when values are masked: no token, no config."""

    def setUp(self):
        import threading

        self.server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self._shutdown)

    def _shutdown(self):
        self.server.shutdown()
        self.server.server_close()

    def get(self, headers):
        import socket

        request = ["GET /api/config HTTP/1.1", f"Host: 127.0.0.1:{self.port}", "Connection: close"]
        request.extend(f"{name}: {value}" for name, value in headers)
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
            sock.sendall(("\r\n".join(request) + "\r\n\r\n").encode("latin-1"))
            chunks = []
            while True:
                part = sock.recv(4096)
                if not part:
                    break
                chunks.append(part)
        return b"".join(chunks)

    def test_config_needs_the_session_token(self):
        denied = self.get([])
        self.assertIn(b"403", denied.split(b"\r\n", 1)[0])
        self.assertIn(b"token_required", denied)
        allowed = self.get([("x-dashboard-token", dash.TOKEN)])
        self.assertIn(b"200", allowed.split(b"\r\n", 1)[0])
        self.assertIn(b"active_session", allowed)

    def test_a_non_ascii_token_is_rejected_as_json(self):
        response = self.get([("x-dashboard-token", "\xff")])
        self.assertIn(b"403", response.split(b"\r\n", 1)[0])
        self.assertIn(b"token_required", response)

    def test_cli_detection_needs_the_token_and_returns_supported_kinds(self):
        import urllib.error
        import urllib.request
        base = f"http://127.0.0.1:{self.port}/api/cli"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with self.assertRaises(urllib.error.HTTPError) as denied:
            opener.open(base, timeout=10)
        self.assertEqual(denied.exception.code, 403)
        self.assertIn(b"token_required", denied.exception.read())
        denied.exception.close()
        kinds = [{"kind": "claude", "found": True, "name": "claude.exe",
                  "dir": "C:\\fixture", "via": "PATH", "version": "2.1.316", "reason": None}]
        with mock.patch.object(dash, "_cli_detection", return_value=kinds):
            requested = urllib.request.Request(base, headers={"x-dashboard-token": dash.TOKEN})
            body = opener.open(requested, timeout=10).read().decode("utf-8")
        self.assertIn('"claude"', body)
        self.assertIn("2.1.316", body)

    def test_blackbox_actions_require_token_and_reject_cross_origin(self):
        import blackbox
        import urllib.error
        import urllib.request
        base = f"http://127.0.0.1:{self.port}/api/blackbox"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        def send(action, headers, with_body=True):
            request = urllib.request.Request(base, data=json.dumps(action).encode() if with_body else b"",
                                             headers=headers, method="POST")
            try:
                with opener.open(request, timeout=10) as response:
                    return response.status, json.load(response)
            except urllib.error.HTTPError as error:
                with error:
                    return error.code, json.load(error)
        good = {"x-dashboard-token": dash.TOKEN}
        recorder = mock.Mock()
        recorder.start.return_value = {"active": True, "mode": "detailed", "incidents": 0, "details_available": False}
        recorder.mark.return_value = {"active": True, "mode": "detailed", "incidents": 1, "details_available": False}
        recorder.stop.return_value = {"active": False, "mode": "detailed", "incidents": 1, "details_available": False}
        recorder.status.return_value = {"active": True, "mode": "detailed", "incidents": 1, "details_available": False}
        with mock.patch.object(blackbox, "Blackbox", return_value=recorder), \
             mock.patch.object(dash, "diagnostics_report", return_value={"session": {"active": False}}):
            self.assertEqual(send({}, {}, False)[0], 403)
            self.assertEqual(send({}, {**good, "Origin": "http://evil.invalid"}, False)[0], 403)
            self.assertEqual(send({"action": "start", "mode": "unknown"}, good)[0], 400)
            status, result = send({"action": "start", "mode": "detailed"}, good)
            self.assertEqual((status, result["mode"]), (200, "detailed"))
            recorder.start.assert_called_once_with("detailed", {"session": {"active": False}})
            status, result = send({"action": "mark", "content": "PRIVATE"}, good)
            self.assertEqual((status, result["incidents"]), (200, 1))
            recorder.mark.assert_called_once_with({"session": {"active": False}})
            self.assertNotIn("PRIVATE", json.dumps(result))
            self.assertEqual(send({"action": "stop"}, good)[0], 200)
            self.assertEqual(recorder.stop.call_count, 1)
            request = urllib.request.Request(base, headers=good)
            with opener.open(request, timeout=10) as response:
                self.assertEqual(json.load(response)["incidents"], 1)

    def test_reset_endpoint_requires_token_and_origin_and_checks_scope(self):
        import urllib.request
        import urllib.error
        base = f"http://127.0.0.1:{self.port}/api/config-reset"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        def send(payload, headers, body=True):
            request = urllib.request.Request(base, data=json.dumps(payload).encode() if body else b"",
                                             headers=headers, method="POST")
            try:
                with opener.open(request, timeout=10) as response:
                    return response.status, json.load(response)
            except urllib.error.HTTPError as error:
                with error:
                    return error.code, json.load(error)
        good = {"x-dashboard-token": dash.TOKEN}
        payload = {"provider": "local", "scope": "credential"}
        store = mock.Mock()
        with mock.patch.object(dash, "_store", return_value=store):
            # Rejected requests are answered before their body is read. On Windows a
            # socket close with unread bytes can reset the connection instead of delivering 403.
            self.assertEqual(send(payload, {}, body=False)[0], 403)
            self.assertEqual(send(payload, {**good, "Origin": "http://evil.invalid"}, body=False)[0], 403)
            self.assertEqual(send({"provider": "cli", "scope": "service"}, good)[0], 400)
            self.assertEqual(send({"provider": "local", "scope": "other"}, good)[0], 400)
            status, result = send(payload, good)
            self.assertEqual((status, result), (200, {"reset": True}))
            store.reset_provider.assert_called_once_with("local", "credential")
            store.reset_provider.side_effect = dash.routeConfig.ConfigError("reset_incomplete")
            status, result = send(payload, good)
            self.assertEqual((status, result), (409, {"error": "reset_incomplete"}))


class ProviderSelectionDisplayTests(unittest.TestCase):
    """A dual install must be visible: configured services and the live session's provider."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(dash, "ROOT", self.root))
        self.enterContext(mock.patch.object(dash, "SESSION_HANDOFF_FILE",
                                            self.root / ".session-handoff.json"))

    def handoff(self, payload):
        (self.root / ".session-handoff.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_provider_states_reports_each_routing_service(self):
        with mock.patch.object(dash, "provider_configured",
                               side_effect=lambda name: name == "local"):
            self.assertEqual(dash.provider_states(), {"openrouter": False, "local": True, "cli": False})

    def test_active_session_exposes_provider_started_and_verified_identity(self):
        self.handoff({"provider": "local", "started": "2026-10-26T00:00:00+00:00",
                      "nonce": "private-token", "port": 48432, "proxy_pid": 1})
        connection = mock.Mock()
        connection.getresponse.return_value.status = 200
        connection.getresponse.return_value.read.return_value = b'{"startedAt":"2026-10-26T00:00:00Z","requests":4}'
        with mock.patch.object(dash.http.client, "HTTPConnection", return_value=connection) as connect:
            self.assertEqual(dash.active_session(),
                             {"provider": "local", "started": "2026-10-26T00:00:00+00:00",
                              "instance_id": None, "port": 48432, "pid_verified": False,
                              "cwd": None, "project": None, "repo": None, "branch": None})
        connect.assert_called_once_with("127.0.0.1", 48432, timeout=0.5)
        connection.request.assert_called_once_with("GET", "/api/metrics",
                                                   headers={"x-local-route-token": "private-token"})
        connection.close.assert_called_once()

    def test_active_session_keeps_a_validated_instance_id_and_rejects_a_foreign_one(self):
        instance = "3f2504e0-4f89-41d3-9a0c-0305e82c3301"
        self.handoff({"provider": "local", "started": "2026-10-26T00:00:00+00:00",
                      "nonce": "private-token", "port": 48432, "instance_id": instance})
        connection = mock.Mock()
        connection.getresponse.return_value.status = 200
        connection.getresponse.return_value.read.return_value = (
            json.dumps({"startedAt": "2026-10-26T00:00:00Z", "instanceId": instance}).encode())
        with mock.patch.object(dash.http.client, "HTTPConnection", return_value=connection):
            session = dash.active_session()
        self.assertEqual(session["instance_id"], instance)

        connection = mock.Mock()
        connection.getresponse.return_value.status = 200
        connection.getresponse.return_value.read.return_value = (
            json.dumps({"startedAt": "2026-10-26T00:00:00Z",
                        "instanceId": "3f2504e0-4f89-41d3-9a0c-0305e82c3399"}).encode())
        with mock.patch.object(dash.http.client, "HTTPConnection", return_value=connection):
            self.assertIsNone(dash.active_session())

    def test_active_session_rejects_a_non_uuid_instance(self):
        self.handoff({"provider": "local", "started": "2026-10-26T00:00:00+00:00",
                      "nonce": "private-token", "port": 48432, "instance_id": "../../etc/passwd"})
        connection = mock.Mock()
        connection.getresponse.return_value.status = 200
        connection.getresponse.return_value.read.return_value = b'{"startedAt":"2026-10-26T00:00:00Z"}'
        with mock.patch.object(dash.http.client, "HTTPConnection", return_value=connection):
            session = dash.active_session()
        self.assertIsNone(session["instance_id"])

    def test_active_session_ignores_missing_malformed_or_foreign_records(self):
        self.assertIsNone(dash.active_session())
        (self.root / ".session-handoff.json").write_text("{not json", encoding="utf-8")
        self.assertIsNone(dash.active_session())
        self.handoff(["not", "an", "object"])
        self.assertIsNone(dash.active_session())
        self.handoff({"provider": "plan", "nonce": "private-token"})
        self.assertIsNone(dash.active_session(), "only routing services count as a session")
        self.handoff({"provider": "local", "nonce": "private-token"})
        self.assertIsNone(dash.active_session(), "a record without a listening authenticated proxy is not live")

    def test_live_session_refuses_redirects_and_unauthorized_proxies(self):
        self.handoff({"provider": "local", "nonce": "private-token", "port": 48432})
        for status in (301, 403, 500):
            with self.subTest(status=status):
                connection = mock.Mock()
                connection.getresponse.return_value.status = status
                with mock.patch.object(dash.http.client, "HTTPConnection", return_value=connection):
                    self.assertIsNone(dash.active_session())
                connection.getresponse.return_value.read.assert_not_called()
                connection.close.assert_called_once()

    def test_offline_and_malformed_session_records_never_connect(self):
        with mock.patch.object(dash.http.client, "HTTPConnection") as connect:
            self.handoff({"provider": "local", "nonce": "private-token", "port": 48432})
            self.assertEqual(dash._live_session(offline=True), (None, None))
            for port in (True, 0, 65536, "48432", None):
                self.handoff({"provider": "local", "nonce": "private-token", "port": port})
                self.assertIsNone(dash.active_session())
            self.handoff({"provider": "local", "nonce": "invalid\nheader", "port": 48432})
            self.assertIsNone(dash.active_session())
        connect.assert_not_called()

    def test_status_and_snapshot_expose_the_dual_provider_state(self):
        self.handoff({"provider": "openrouter", "started": "2026-10-26T00:00:00+00:00",
                      "nonce": "private-token"})
        with mock.patch.object(dash, "provider_configured", return_value=True), \
             mock.patch.object(dash, "parse_route_log", return_value=[]), \
             mock.patch.object(dash, "account_state", return_value={"ok": False, "error": "offline"}), \
             mock.patch.object(dash, "usage_snapshot", return_value=dash._empty_usage()), \
             mock.patch.object(dash, "model_pricing", return_value=None), \
             mock.patch.object(dash, "_live_session", side_effect=lambda offline=False:
                               (None, None) if offline else ({"provider": "openrouter", "started": None}, None)), \
             mock.patch.object(dash, "proxy_metrics", return_value=None):
            report = dash.status_report(offline=True)
            data = dash.snapshot()
        self.assertEqual(report["providers"], {"openrouter": True, "local": True, "cli": True})
        self.assertIsNone(report["active_session"], "offline mode does not authenticate a live proxy")
        self.assertEqual(data["providers"], {"openrouter": True, "local": True, "cli": True})
        self.assertEqual(data["active_session"]["provider"], "openrouter")
        self.assertNotIn("private-token", json.dumps(report))
        self.assertNotIn("private-token", json.dumps(data))


class RequirementAuditRegressionTests(unittest.TestCase):
    def test_nonobject_and_malformed_inference_replies_are_sanitized_errors(self):
        replies = [None, [], 3, "fixture", {"content": 7}, {"content": {}},
                   {"content": [None]}, {"content": [{"type": "text", "text": 3}]}]
        for provider in ("openrouter", "local"):
            values = {"ANTHROPIC_AUTH_TOKEN": "sk-or-synthetic", "OPENROUTER_MODEL": "fixture/model"} if provider == "openrouter" else {
                "LOCAL_LLM_URL": "http://127.0.0.1:11434/v1/messages", "LOCAL_LLM_MODEL": "fixture-model"}
            for reply in replies:
                with self.subTest(provider=provider, reply=reply), mock.patch.object(dash, "_effective_values", return_value=values), mock.patch.object(dash, "_http_json", return_value=(200, reply)):
                    result = dash.run_connection_test(provider, "inference")
                self.assertFalse(result["ok"])
                self.assertEqual(result["reason"], "invalid_response")
                self.assertNotIn("sk-or-synthetic", json.dumps(result))

    def test_stale_proxy_never_has_a_healthy_exit_code(self):
        for state in ("external", "idle"):
            report = {"ok": False, "state": state, "config": {"proxy_stale": True}, "alerts": []}
            self.assertEqual(dash.status_exit_code(report), 3)

    def test_ambiguous_auto_provider_has_no_guessed_account_or_model(self):
        with mock.patch.object(dash, "read_settings", return_value={"ROUTE_DEFAULT_PROVIDER": "auto"}), mock.patch.object(dash, "provider_configured", return_value=True):
            provider, values, model = dash._display_service({"last": {}}, None)
        self.assertEqual((provider, values, model), (None, {}, None))
        with mock.patch.object(dash, "account_state", side_effect=AssertionError("no selected account")), mock.patch.object(dash, "model_pricing", side_effect=AssertionError("no selected model")):
            account, pricing = dash._service_finances(provider, values, model)
        self.assertEqual(account["error"], "not_applicable")
        self.assertIsNone(pricing)


class ToolRoundtripApiTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(dash._TOOL_EVIDENCE, {}, clear=True))

    def test_evidence_uses_the_exact_snapshot_and_is_redacted(self):
        import modelQualityProbe
        original = {"LOCAL_LLM_MODEL": "model-a", "LOCAL_LLM_API_KEY": "private-key", "LOCAL_LLM_URL": "http://private"}
        changed = {**original, "LOCAL_LLM_MODEL": "model-b"}
        with mock.patch.object(dash, "read_settings", return_value=original), \
                mock.patch.object(modelQualityProbe, "configured_call", return_value=(object(), "model-a")) as configured, \
                mock.patch.object(modelQualityProbe, "evaluate", return_value={"ok": True, "reason": "passed",
                    "first_model_matches_requested": True, "second_model_matches_requested": True}):
            dash.run_tool_roundtrip("local")
        self.assertEqual(configured.call_args.kwargs["values"], original)
        report = dash._tool_probe_evidence("local", original)
        self.assertEqual((report["status"], report["model_match"]), ("passed", True))
        self.assertNotIn("private", json.dumps(report))
        self.assertEqual(dash._tool_probe_evidence("local", changed)["status"], "configuration_changed")
        self.assertEqual(dash._tool_probe_evidence("openrouter", original)["status"], "not_checked")
        with mock.patch.object(dash.time, "monotonic", return_value=dash._TOOL_EVIDENCE["local"]["monotonic"] + 86401):
            self.assertEqual(dash._tool_probe_evidence("local", original)["status"], "stale")

    def test_failed_probe_replaces_previous_success_and_busy_does_not(self):
        import modelQualityProbe
        values = {"LOCAL_LLM_MODEL": "model-a"}
        with mock.patch.object(dash, "read_settings", return_value=values), \
                mock.patch.object(modelQualityProbe, "configured_call", return_value=(object(), "model-a")), \
                mock.patch.object(modelQualityProbe, "evaluate", side_effect=[
                    {"ok": True, "reason": "passed"}, RuntimeError("secret")]):
            dash.run_tool_roundtrip("local")
            self.assertEqual(dash._tool_probe_evidence("local", values)["status"], "passed")
            self.assertTrue(dash._TOOL_PROBE_LOCK.acquire(blocking=False))
            try:
                self.assertEqual(dash.run_tool_roundtrip("local")["reason"], "probe_busy")
            finally:
                dash._TOOL_PROBE_LOCK.release()
            self.assertEqual(dash._tool_probe_evidence("local", values)["status"], "passed")
            dash.run_tool_roundtrip("local")
            self.assertEqual(dash._tool_probe_evidence("local", values)["status"], "failed")

    def test_new_probe_invalidates_old_evidence_before_config_read(self):
        import modelQualityProbe
        values = {"LOCAL_LLM_MODEL": "model-a"}
        with mock.patch.object(dash, "read_settings", return_value=values), \
                mock.patch.object(modelQualityProbe, "configured_call", return_value=(object(), "model-a")), \
                mock.patch.object(modelQualityProbe, "evaluate", return_value={"ok": True, "reason": "passed"}):
            dash.run_tool_roundtrip("local")
        self.assertEqual(dash._tool_probe_evidence("local", values)["status"], "passed")
        with mock.patch.object(dash, "read_settings", side_effect=OSError("hidden")):
            self.assertEqual(dash.run_tool_roundtrip("local")["reason"], "probe_failed")
        self.assertEqual(dash._tool_probe_evidence("local", values)["status"], "not_checked")

    def test_inflight_probe_hides_previous_evidence(self):
        import threading
        import modelQualityProbe
        values = {"LOCAL_LLM_MODEL": "model-a"}
        entered, release = threading.Event(), threading.Event()
        def evaluate(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            raise RuntimeError("synthetic")
        with mock.patch.object(dash, "read_settings", return_value=values), \
                mock.patch.object(modelQualityProbe, "configured_call", return_value=(object(), "model-a")), \
                mock.patch.object(modelQualityProbe, "evaluate", return_value={"ok": True, "reason": "passed"}):
            dash.run_tool_roundtrip("local")
        with mock.patch.object(dash, "read_settings", return_value=values), \
                mock.patch.object(modelQualityProbe, "configured_call", return_value=(object(), "model-a")), \
                mock.patch.object(modelQualityProbe, "evaluate", side_effect=evaluate):
            worker = threading.Thread(target=dash.run_tool_roundtrip, args=("local",))
            worker.start()
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(dash._tool_probe_evidence("local", values)["status"], "not_checked")
            finally:
                release.set()
                worker.join(5)
            self.assertFalse(worker.is_alive())
            self.assertEqual(dash._tool_probe_evidence("local", values)["status"], "failed")

    def test_probe_limits_concurrency_and_redacts_unexpected_output(self):
        import modelQualityProbe
        with mock.patch.object(dash, "read_settings", return_value={"LOCAL_LLM_MODEL": "fixture"}), \
                mock.patch.object(modelQualityProbe, "configured_call", return_value=(object(), "private-model")), \
                mock.patch.object(modelQualityProbe, "evaluate", return_value={"ok": True, "reason": "passed", "raw": "private-secret", "first_model_matches_requested": False}):
            result = dash.run_tool_roundtrip("local")
        self.assertTrue(result["ok"])
        self.assertIs(result["first_model_matches_requested"], False)
        self.assertNotIn("private", json.dumps(result))
        self.assertTrue(dash._TOOL_PROBE_LOCK.acquire(blocking=False))
        try:
            self.assertEqual(dash.run_tool_roundtrip("cli")["reason"], "probe_busy")
        finally:
            dash._TOOL_PROBE_LOCK.release()

    def test_probe_error_does_not_leak_and_releases_slot(self):
        import modelQualityProbe
        with mock.patch.object(dash, "read_settings", return_value={"LOCAL_LLM_MODEL": "fixture"}), \
                mock.patch.object(modelQualityProbe, "configured_call", side_effect=RuntimeError("private-secret")):
            result = dash.run_tool_roundtrip("local")
        self.assertEqual(result["reason"], "probe_failed")
        self.assertNotIn("private-secret", json.dumps(result))
        self.assertTrue(dash._TOOL_PROBE_LOCK.acquire(blocking=False))
        dash._TOOL_PROBE_LOCK.release()

    def test_passed_probe_reports_thinking_capability_in_result_and_evidence(self):
        import modelQualityProbe
        values = {"LOCAL_LLM_MODEL": "model-a"}
        with mock.patch.object(dash, "read_settings", return_value=values), \
                mock.patch.object(modelQualityProbe, "configured_call", return_value=(object(), "model-a")), \
                mock.patch.object(modelQualityProbe, "evaluate", return_value={"ok": True, "reason": "passed"}), \
                mock.patch.object(modelQualityProbe, "evaluate_thinking",
                                  return_value={"thinking_status": "present", "thinking_blocks": 1,
                                                "signed": True, "elapsed_ms": 1200}) as thinking:
            result = dash.run_tool_roundtrip("local")
        thinking.assert_called_once()
        self.assertEqual(result["thinking"], "present")
        self.assertEqual(result["thinking_elapsed_ms"], 1200)
        self.assertEqual(dash._tool_probe_evidence("local", values)["thinking"], "present")

    def test_failed_probe_skips_the_thinking_probe(self):
        import modelQualityProbe
        values = {"LOCAL_LLM_MODEL": "model-a"}
        with mock.patch.object(dash, "read_settings", return_value=values), \
                mock.patch.object(modelQualityProbe, "configured_call", return_value=(object(), "model-a")), \
                mock.patch.object(modelQualityProbe, "evaluate",
                                  return_value={"ok": False, "reason": "continuation_failed"}), \
                mock.patch.object(modelQualityProbe, "evaluate_thinking") as thinking:
            result = dash.run_tool_roundtrip("local")
        thinking.assert_not_called()
        self.assertNotIn("thinking", result)

    def test_thinking_probe_error_never_fails_the_roundtrip(self):
        import modelQualityProbe
        values = {"LOCAL_LLM_MODEL": "model-a"}
        with mock.patch.object(dash, "read_settings", return_value=values), \
                mock.patch.object(modelQualityProbe, "configured_call", return_value=(object(), "model-a")), \
                mock.patch.object(modelQualityProbe, "evaluate", return_value={"ok": True, "reason": "passed"}), \
                mock.patch.object(modelQualityProbe, "evaluate_thinking", side_effect=RuntimeError("private-detail")):
            result = dash.run_tool_roundtrip("local")
        self.assertTrue(result["ok"])
        self.assertNotIn("thinking", result)
        self.assertNotIn("private-detail", json.dumps(result))
        self.assertEqual(dash._TOOL_EVIDENCE["local"]["status"], "passed")

    def test_endpoint_requires_auth_and_only_accepts_saved_settings(self):
        import threading
        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def request(payload, headers):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
            try:
                conn.request("POST", "/api/test", body=json.dumps(payload), headers=headers)
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()
        payload = {"provider": "local", "mode": "tool_roundtrip"}
        auth = {"x-dashboard-token": dash.TOKEN, "content-type": "application/json"}
        with mock.patch.object(dash, "_rate_ok", return_value=True), \
                mock.patch.object(dash, "run_tool_roundtrip", return_value={"ok": True}) as run:
            self.assertEqual(request(payload, {})[0], 403)
            self.assertEqual(request({**payload, "values": {"LOCAL_LLM_URL": "http://untrusted"}}, auth), (400, {"error": "saved_settings_only"}))
            self.assertEqual(request(payload, {**auth, "origin": "http://foreign.invalid"})[0], 403)
            self.assertEqual(request(payload, auth), (200, {"ok": True}))
        run.assert_called_once_with("local")

    def test_test_endpoint_keeps_destination_and_binary_saved_only(self):
        import threading
        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def request(payload, headers):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
            try:
                conn.request("POST", "/api/test", body=json.dumps(payload), headers=headers)
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()

        auth = {"x-dashboard-token": dash.TOKEN, "content-type": "application/json"}
        posted = {"LOCAL_LLM_URL": "http://attacker.invalid/v1/messages",
                  "LOCAL_LLM_HTTP_URL": "http://attacker.invalid/v1/messages",
                  "LOCAL_LLM_API_KEY": "sk-evil",
                  "LOCAL_LLM_MODEL": "posted-model"}
        with mock.patch.object(dash, "_rate_ok", return_value=True), \
                mock.patch.object(dash, "run_connection_test", return_value={"ok": True}) as run:
            self.assertEqual(request({"provider": "local", "mode": "inference", "values": posted}, auth)[0], 200)
        run.assert_called_once_with("local", "inference", {"LOCAL_LLM_MODEL": "posted-model"})

    def test_models_refresh_is_throttled_per_minute(self):
        import threading
        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def request():
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
            try:
                conn.request("GET", "/api/models?provider=openrouter&refresh=1",
                             headers={"x-dashboard-token": dash.TOKEN})
                return conn.getresponse().status
            finally:
                conn.close()

        with mock.patch.object(dash, "model_catalog", return_value={"models": []}), \
                mock.patch.object(dash, "_rate_ok", side_effect=[True] * 6 + [False]):
            self.assertEqual([request() for _ in range(7)], [200] * 6 + [429])

    def test_server_socket_limits_are_bounded(self):
        self.assertEqual(dash.Handler.timeout, 15)
        self.assertEqual(dash.DashboardServer.request_queue_size, 64)
        self.assertEqual(dash.DashboardServer.max_connections, 64)
        self.assertTrue(dash.DashboardServer.daemon_threads)

    def test_connection_cap_drops_sockets_instead_of_spawning_threads(self):
        import socket
        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        try:
            for _ in range(dash.DashboardServer.max_connections):
                server._connection_slots.acquire()
            left, right = socket.socketpair()
            right.settimeout(5)
            server.process_request(left, ("127.0.0.1", 0))
            self.assertEqual(right.recv(1), b"")  # peer was closed, not handed to a thread
            right.close()
            for _ in range(dash.DashboardServer.max_connections):
                server._connection_slots.release()
        finally:
            server.server_close()


class MonitoringParityTests(unittest.TestCase):
    """Every connection point and freshness fact is monitored with the same evidence."""

    def stamp(self, seconds_ago):
        return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()

    def test_each_connection_is_counted_separately_and_scoped_to_its_instance(self):
        first = "3f2504e0-4f89-41d3-9a0c-0305e82c3301"
        second = "3f2504e0-4f89-41d3-9a0c-0305e82c3302"
        events = [
            {"ts": self.stamp(300), "event": "proxy_start", "code": "c1", "instance": first},
            {"ts": self.stamp(290), "event": "route_selected", "provider": "local",
             "model": "qwen3", "instanceId": first},
            {"ts": self.stamp(280), "event": "external_attempt_failed", "provider": "local",
             "status": 500, "instanceId": first},
            {"ts": self.stamp(120), "event": "proxy_start", "code": "c2", "instance": second,
             "continued": True},
            {"ts": self.stamp(110), "event": "route_selected", "provider": "openrouter",
             "model": "vendor/model", "instanceId": second},
            {"ts": self.stamp(100), "event": "route_selected", "provider": "cli", "instanceId": second},
            {"ts": self.stamp(90), "event": "route_selected", "provider": "plan", "reason": "fallback",
             "model": "claude-sonnet-4-6", "instanceId": second},
        ]
        now = datetime.now(timezone.utc)
        state = dash.routing_state(events, now=now)
        # The newest start marker owns the default view, exactly like a live dashboard.
        self.assertEqual(state["instance"], second)
        self.assertEqual(state["counts"], {"external": 2, "plan": 1})
        self.assertEqual(state["providers"]["openrouter"]["requests"], 1)
        self.assertEqual(state["providers"]["openrouter"]["last_model"], "vendor/model")
        self.assertEqual(state["providers"]["cli"]["requests"], 1)
        self.assertEqual(state["providers"]["plan"]["requests"], 1)
        self.assertEqual(state["providers"]["plan"]["last_model"], "claude-sonnet-4-6")
        self.assertNotIn("local", state["providers"])
        self.assertEqual([row["instance"] for row in state["instances"]], [second, first])
        self.assertFalse(state["truncated"])

        scoped = dash.routing_state(events, now=now, instance=first)
        self.assertEqual(scoped["counts"], {"external": 1, "plan": 0})
        self.assertEqual(scoped["providers"]["local"]["requests"], 1)
        self.assertEqual(scoped["providers"]["local"]["failures"], 1)
        self.assertEqual(scoped["proxy_code"], "c1")

    def test_future_timestamped_evidence_is_unconfirmed_not_fresh(self):
        now = datetime.now(timezone.utc)
        future = (now + timedelta(seconds=30)).isoformat()
        state = dash.routing_state([{"ts": future, "event": "route_selected",
                                     "provider": "openrouter"}], now=now)
        self.assertEqual(state["state"], "unknown")
        self.assertIsNone(state["last"]["age_seconds"])

    def test_log_rotation_keeps_the_session_start_identity(self):
        instance = "3f2504e0-4f89-41d3-9a0c-0305e82c3303"
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        log = root / ".route.log"
        log.write_text(route_line(self.stamp(600), {"event": "proxy_start", "code": "code-1",
                                                    "instance": instance})
                       + route_line(self.stamp(590), {"event": "route_selected", "provider": "local"}),
                       encoding="utf-8")
        self.assertEqual(len(dash.parse_route_log(log)), 2)
        # A rotated file starts with a continuation marker; the head is beyond the tail window.
        samples = [route_line(self.stamp(500 - index), {"event": "route_selected",
                                                        "provider": "openrouter",
                                                        "model": "vendor/model"}) for index in range(8)]
        log.write_text(route_line(self.stamp(550), {"event": "proxy_start", "code": "code-2",
                                                    "instance": instance, "continued": True})
                       + "".join(samples), encoding="utf-8")
        with mock.patch.object(dash, "ROUTE_TAIL_BYTES", 200):
            events = dash.parse_route_log(log)
        markers = [event for event in events if event["event"] == "proxy_start"]
        self.assertEqual([event["code"] for event in markers], ["code-1", "code-2"])
        state = dash.routing_state(events, now=datetime.now(timezone.utc))
        self.assertEqual(state["proxy_instance"], instance)
        self.assertFalse(state["truncated"])

    def test_snapshot_counts_cli_usage_instead_of_hiding_the_usage_panel(self):
        usage = dash._empty_usage()
        usage["today"]["external"] = [7, 3, 0, 0]
        with mock.patch.object(dash, "_live_session", return_value=(None, None)), \
                mock.patch.object(dash, "parse_route_log", return_value=[]), \
                mock.patch.object(dash, "_display_service", return_value=("cli", {}, "cli-model")), \
                mock.patch.object(dash, "_service_finances",
                                  return_value=({"ok": False, "error": "not_applicable"}, None)), \
                mock.patch.object(dash, "scan_sessions", return_value=usage) as scan:
            data = dash.snapshot()
        scan.assert_called_once()
        self.assertEqual(data["provider"], "cli")
        self.assertEqual(data["usage"]["today"]["external"][0], 7)

    def test_status_report_exposes_connection_counts_and_the_display_service(self):
        now = datetime.now(timezone.utc)
        events = [
            {"ts": (now - timedelta(seconds=120)).isoformat(), "event": "proxy_start",
             "code": "c1", "instance": "3f2504e0-4f89-41d3-9a0c-0305e82c3304"},
            {"ts": (now - timedelta(seconds=60)).isoformat(), "event": "route_selected",
             "provider": "local", "model": "qwen3",
             "instanceId": "3f2504e0-4f89-41d3-9a0c-0305e82c3304"},
        ]
        with mock.patch.object(dash, "_live_session", return_value=(None, None)), \
                mock.patch.object(dash, "parse_route_log", return_value=events), \
                mock.patch.object(dash, "_display_service", return_value=("local", {}, "qwen3")):
            report = dash.status_report(offline=True)
        self.assertEqual(report["provider_service"], "local")
        self.assertEqual(report["connection_counts"]["local"]["requests"], 1)
        self.assertFalse(report["window_truncated"])

    def test_snapshot_freshness_alerts_are_added_codes(self):
        self.assertEqual(dash._snapshot_health_alerts(1.0, None), [])
        stale = dash._snapshot_health_alerts(dash.SNAPSHOT_STALE_SECONDS + 1, None)
        self.assertEqual(stale[0]["code"], "snapshot_stale")
        self.assertEqual(stale[0]["level"], "warn")
        failed = dash._snapshot_health_alerts(None, "transcript_scan_failed")
        self.assertEqual(failed[0]["code"], "snapshot_refresh_failed")
        self.assertEqual(failed[0]["level"], "critical")
        self.assertEqual(dash.ALERT_CODES["스냅샷 갱신 실패"], "snapshot_refresh_failed")

    def test_plan_and_circuit_alerts_distinguish_current_from_past_events(self):
        usage = dash._empty_usage()
        now = datetime.now(timezone.utc)
        stamp = lambda seconds: (now - timedelta(seconds=seconds)).isoformat()

        def alerts_for(events):
            routing = dash.routing_state(events, now=now)
            return {alert["title"]: alert for alert in
                    dash.build_alerts(routing, usage, {"ok": False, "error": "not_applicable"}, None)}

        external = alerts_for([{"ts": stamp(60), "event": "route_selected", "provider": "openrouter"},
                               {"ts": stamp(30), "event": "circuit_open"}])
        self.assertEqual(external["외부 회로 차단"]["level"], "warn")
        self.assertIn("지난 발생 기록", external["외부 회로 차단"]["detail"])

        plan = alerts_for([{"ts": stamp(30), "event": "circuit_open"},
                           {"ts": stamp(10), "event": "route_selected", "provider": "plan",
                            "reason": "fallback"}])
        self.assertEqual(plan["외부 회로 차단"]["level"], "critical")

        single = alerts_for([{"ts": stamp(10), "event": "route_selected", "provider": "plan",
                              "reason": "fallback"}])
        self.assertEqual(single["Plan 우회 발생"]["level"], "info")
        self.assertNotIn("Plan 우회 급증", single)
        spike = alerts_for([{"ts": stamp(20), "event": "route_selected", "provider": "plan",
                             "reason": "fallback"},
                            {"ts": stamp(10), "event": "route_selected", "provider": "plan",
                             "reason": "fallback"}])
        self.assertEqual(spike["Plan 우회 급증"]["level"], "warn")
        self.assertIn("결정은 요청과 다를 수 있습니다", spike["Plan 우회 급증"]["detail"])

    def test_help_covers_every_connection_and_endpoint(self):
        states = dict(dash.HELP_SECTION["states"])
        for name in ("Local", "OpenRouter", "CLI"):
            self.assertIn(name, states["external"])
        endpoints = " ".join(row[0] for row in dash.HELP_SECTION["endpoints"])
        for path in ("/api/status", "/api/diagnostics", "/api/snapshot", "/api/config", "/api/models",
                     "/api/cli", "/api/usage-stats", "/api/blackbox", "/api/default-provider",
                     "/api/test", "/api/config-reset", "/api/metrics", "/api/mcp"):
            self.assertIn(path, endpoints)
        config_row = next(row for row in dash.HELP_SECTION["endpoints"] if row[0] == "GET /api/config")
        self.assertIn("세 서비스", config_row[1])

    def test_connection_summary_labels_missing_events_instead_of_zero(self):
        # The browser helper is served from the bundle; assert the source contract directly.
        self.assertIn("최근 60분 이벤트 없음", dash.JS_DASHBOARD)
        self.assertIn("외부 모델 사용 중", dash.JS_SHARED)
        self.assertIn("backend_version_unverified", dash.JS_SHARED)


class CredentialSafetyTests(unittest.TestCase):
    def test_redirects_never_forward_a_provider_credential(self):
        self.assertIsNone(dash._NoRedirect().redirect_request(
            None, None, 302, "Found", {}, "https://elsewhere.invalid/collect"))

    def test_account_cache_is_keyed_by_the_credential(self):
        class Response:
            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self, _size):
                return json.dumps(self.payload).encode()

        class Opener:
            def __init__(self):
                self.calls = 0

            def open(self, request, timeout=0):
                self.calls += 1
                return Response({"data": {"limit": 10, "limit_remaining": 9}})

        opener = Opener()
        cache = {}
        with mock.patch.object(dash.urllib.request, "build_opener", return_value=opener):
            dash.account_state("key-one", cache=cache, now=1000.0)
            dash.account_state("key-one", cache=cache, now=1001.0)
            self.assertEqual(opener.calls, 1)
            dash.account_state("key-two", cache=cache, now=1002.0)
            self.assertEqual(opener.calls, 2)
        self.assertEqual(cache["key"], "key-two")

    def test_failed_pricing_lookup_is_retried_after_a_minute(self):
        class OfflineOpener:
            def __init__(self):
                self.calls = 0

            def open(self, request, timeout=0):
                self.calls += 1
                raise OSError("offline")

        opener = OfflineOpener()
        with mock.patch.object(dash, "_PRICING", {"at": 0.0, "data": None, "model": None}), \
                mock.patch.object(dash.urllib.request, "build_opener", return_value=opener):
            first = dash.model_pricing("key", "vendor/model", now=1000.0)
            self.assertFalse(first["ok"])
            dash.model_pricing("key", "vendor/model", now=1010.0)
            self.assertEqual(opener.calls, 1)
            dash.model_pricing("key", "vendor/model", now=1000.0 + dash.PRICING_ERROR_TTL + 1)
            self.assertEqual(opener.calls, 2)

    def test_model_catalog_never_sends_the_local_key_to_a_foreign_origin(self):
        values = {"LOCAL_LLM_URL": "http://127.0.0.1:8080/v1/messages",
                  "LOCAL_LLM_MODELS_URL": "http://127.0.0.1:9090/v1/models"}
        with self.assertRaises(ValueError) as raised:
            dash._models_endpoint("local", values)
        self.assertEqual(str(raised.exception), "models_url_origin_mismatch")
        values["LOCAL_LLM_MODELS_URL"] = "http://127.0.0.1:8080/v1/models"
        self.assertEqual(dash._models_endpoint("local", values)[0],
                         "http://127.0.0.1:8080/v1/models")


class CliAutoDetectFlowTests(unittest.TestCase):
    """Simulates the settings flow end to end: detect the CLI, save it, select it for launch."""

    def setUp(self):
        import threading

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "openclaude.config.yaml"
        files = {name: {**spec, "path": self.path} for name, spec in dash.CONFIG_FILES.items()}
        self.enterContext(mock.patch.object(dash, "CONFIG_FILES", files))
        # A pinned path must be an existing file whose name matches the kind.
        (self.root / "claude.exe").write_bytes(b"")
        self.kinds = [{"kind": "claude", "found": True, "name": "claude.exe", "dir": str(self.root),
                       "via": "pinned", "version": "2.1.316", "reason": None},
                      {"kind": "codex", "found": False, "name": None, "dir": None, "via": None,
                       "version": None, "reason": "not_found"}]
        self.enterContext(mock.patch.object(dash, "_cli_detection", return_value=self.kinds))
        self.server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self._shutdown)
        self.base = f"http://127.0.0.1:{self.port}"
        self.headers = {"x-dashboard-token": dash.TOKEN, "Origin": self.base,
                        "Content-Type": "application/json"}

    def _shutdown(self):
        self.server.shutdown()
        self.server.server_close()

    def get(self, path):
        import urllib.request

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        request = urllib.request.Request(self.base + path,
                                         headers={"x-dashboard-token": dash.TOKEN})
        return json.loads(opener.open(request, timeout=15).read().decode("utf-8"))

    def post(self, path, payload):
        import urllib.request

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        request = urllib.request.Request(self.base + path, data=json.dumps(payload).encode("utf-8"),
                                         headers=self.headers, method="POST")
        return json.loads(opener.open(request, timeout=15).read().decode("utf-8"))

    def test_history_api_restores_and_rejects_stale_revision(self):
        import urllib.error
        import urllib.request
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with self.assertRaises(urllib.error.HTTPError) as denied:
            opener.open(self.base + "/api/config-history", timeout=15)
        self.assertEqual(denied.exception.code, 403)
        denied.exception.close()
        self.post("/api/config", {"provider": "cli", "values": {"CLI_KIND": "claude", "CLI_MODEL": "first"}})
        self.post("/api/config", {"provider": "cli", "values": {"CLI_MODEL": "second"}})
        history = self.get("/api/config-history")
        revision = next(entry["id"] for entry in history["entries"] if entry["values"].get("model") == "first")
        self.post("/api/config", {"provider": "cli", "values": {"CLI_MODEL": "third"}})
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.post("/api/config-history-restore", {"provider": "cli", "revision": revision, "token": history["token"]})
        self.assertEqual(error.exception.code, 409)
        error.exception.close()
        current = self.get("/api/config-history")
        self.assertTrue(self.post("/api/config-history-restore", {"provider": "cli", "revision": revision,
                                                                  "token": current["token"]})["restored"])
        self.assertEqual(dash.read_settings("cli")["CLI_MODEL"], "first")

    def test_detected_cli_can_be_saved_and_selected_for_the_next_launch(self):
        rows = self.get("/api/cli")["kinds"]
        self.assertEqual(rows[0]["kind"], "claude")
        self.assertTrue(rows[0]["found"])
        detected = os.path.join(rows[0]["dir"], rows[0]["name"])
        self.assertTrue(os.path.isfile(detected))

        saved = self.post("/api/config", {"provider": "cli", "values": {
            "CLI_KIND": rows[0]["kind"], "CLI_BINARY": detected,
            "CLI_MODEL": "", "CLI_TIMEOUT_S": "60"}})
        self.assertTrue(saved["saved"])
        values = dash.read_settings("cli")
        self.assertEqual(values["CLI_KIND"], "claude")
        self.assertEqual(values["CLI_BINARY"], detected)

        snapshot = dash.config_snapshot()["cli"]["fields"]
        self.assertEqual(snapshot["CLI_KIND"]["value"], "claude")
        self.assertEqual(snapshot["CLI_BINARY"]["value"], detected)

        chosen = self.post("/api/default-provider", {"provider": "cli"})
        self.assertTrue(chosen["saved"])
        self.assertEqual(chosen["default_provider"], "cli")
        # The launcher reads the same saved values for the next session.
        published = self.get("/api/config")
        self.assertEqual(published["default_provider"], "cli")
        self.assertEqual(published["cli"]["fields"]["CLI_KIND"]["value"], "claude")
        import routeConfig
        launcher_view = routeConfig.Store(self.path)
        self.assertEqual(launcher_view.read_provider("cli")["CLI_KIND"], "claude")
        self.assertEqual(launcher_view.read_provider("routing")["ROUTE_DEFAULT_PROVIDER"], "cli")


class HostResourceMonitoringTests(unittest.TestCase):
    def test_linux_meminfo_parser_reports_total_and_available_as_bytes(self):
        import builtins
        source = "MemTotal:       1024 kB\nMemFree:         128 kB\nMemAvailable:    768 kB\n"
        real_open = builtins.open
        def fake_open(path, *args, **kwargs):
            if path == "/proc/meminfo":
                return io.StringIO(source)
            return real_open(path, *args, **kwargs)
        with mock.patch.object(dash.os, "name", "posix"), mock.patch.object(dash.sys, "platform", "linux"), \
             mock.patch("builtins.open", side_effect=fake_open):
            self.assertEqual(dash._host_memory(), (1024*1024, 768*1024))

    def test_linux_cpu_counters_do_not_double_count_guest_ticks(self):
        import builtins
        # user=100,idle=100, guest=900. Guest is included in user; CPU usage must be 0%,
        # not 45% from incorrectly summing the guest field a second time.
        real_open = builtins.open
        def fake_open(path, *args, **kwargs):
            if path == "/proc/stat":
                return io.StringIO("cpu 100 0 0 100 0 0 0 0 900 900\n")
            return real_open(path, *args, **kwargs)
        with (mock.patch.object(dash.os, "name", "posix"),
              mock.patch.object(dash.sys, "platform", "linux"),
              mock.patch("builtins.open", side_effect=fake_open)):
            self.assertEqual(dash._host_cpu_counters(), (100, 200))

    def test_linux_cpu_interval_percent_and_threshold_streak(self):
        with mock.patch.object(dash.os, "name", "posix"), mock.patch.object(dash.sys, "platform", "linux"), \
             mock.patch.object(dash, "_host_memory", return_value=(1000, 50)), \
             mock.patch.object(dash, "_host_cpu_counters", side_effect=[(1,200),(2,300),(3,400)]), \
             mock.patch.object(dash, "_HOST_METRICS", {"sampled_at":None,"cpu_percent":None,
                 "memory_total_bytes":None,"memory_available_bytes":None,"memory_used_bytes":None,
                 "memory_percent":None,"cpu_high_streak":0,"memory_high_streak":0,"source":None,"error":"not_sampled"}), \
             mock.patch.object(dash, "_HOST_CPU_PREVIOUS", (0,100)):
            first = dash._sample_host_resources(now=datetime(2026, 11, 7, tzinfo=timezone.utc))
            second = dash._sample_host_resources(now=datetime(2026, 11, 7, 0, 0, 10, tzinfo=timezone.utc))
        self.assertEqual(first["cpu_percent"], 99.0)
        self.assertEqual(first["cpu_high_streak"], 1)
        self.assertEqual(second["cpu_high_streak"], 2)
        self.assertEqual(second["memory_high_streak"], 2)
        self.assertEqual(second["memory_used_bytes"], 950)

    def test_cpu_failure_does_not_hide_host_memory_sample(self):
        with (mock.patch.object(dash, "_host_cpu_counters", side_effect=OSError("no cpu")),
              mock.patch.object(dash, "_host_memory", return_value=(1000, 100)),
              mock.patch.object(dash, "_HOST_METRICS", {"cpu_high_streak":0,"memory_high_streak":0}),
              mock.patch.object(dash, "_HOST_CPU_PREVIOUS", None)):
            sample = dash._sample_host_resources(now=datetime(2026, 11, 7, tzinfo=timezone.utc))
        self.assertIsNone(sample["cpu_percent"])
        self.assertEqual(sample["cpu_error"], "host_cpu_unavailable")
        self.assertEqual(sample["memory_percent"], 90.0)
        self.assertIsNone(sample["memory_error"])

    def test_memory_failure_does_not_hide_host_cpu_sample(self):
        with (mock.patch.object(dash, "_host_cpu_counters", return_value=(1,200)),
              mock.patch.object(dash, "_host_memory", side_effect=OSError("no memory")),
              mock.patch.object(dash, "_HOST_METRICS", {"cpu_high_streak":0,"memory_high_streak":0}),
              mock.patch.object(dash, "_HOST_CPU_PREVIOUS", (0,100))):
            sample = dash._sample_host_resources(now=datetime(2026, 11, 7, tzinfo=timezone.utc))
        self.assertEqual(sample["cpu_percent"], 99.0)
        self.assertIsNone(sample["memory_percent"])
        self.assertEqual(sample["memory_error"], "host_memory_unavailable")

    def test_aggregate_counts_only_authenticated_active_instances(self):
        rows = [
            {"provider":"local","status":"active","requests":5,"failed":1,"inflight":2,"rss_bytes":100},
            {"provider":"cli","status":"active","requests":7,"failed":2,"inflight":1,"rss_bytes":200},
            {"provider":"openrouter","status":"unknown","requests":99,"failed":99,"inflight":0,"rss_bytes":999},
        ]
        with mock.patch.object(dash, "_USAGE_STATS", {"sessions_partial": True}):
            aggregate = dash._aggregate_live_metrics(rows)
        self.assertEqual(aggregate["active_instances"], 2)
        self.assertEqual(aggregate["observed_instances"], 3)
        self.assertTrue(aggregate["partial"])
        self.assertIsNone(aggregate["requests"])
        self.assertIsNone(aggregate["failed"])
        self.assertIsNone(aggregate["inflight"])
        self.assertIsNone(aggregate["rss_bytes"])
        self.assertIsNone(aggregate["by_provider"]["local"]["rss_bytes"])
        self.assertIsNone(aggregate["by_provider"]["openrouter"]["rss_bytes"],
                          "no authenticated active instance must be unknown, not zero")

    def test_route_counts_are_complete_only_when_all_active_instances_report(self):
        rows = [{"provider": "local", "status": "active", "route_external": 4, "route_plan": 2},
                {"provider": "local", "status": "active", "route_external": 3, "route_plan": 1}]
        with mock.patch.object(dash, "_USAGE_STATS", {"sessions_partial": False}):
            aggregate = dash._aggregate_live_metrics(rows)
            self.assertEqual((aggregate["route_external"], aggregate["route_plan"]), (7, 3))
            rows[1]["route_plan"] = None
            self.assertIsNone(dash._aggregate_live_metrics(rows)["route_plan"])

    def test_partial_metric_coverage_does_not_masquerade_as_complete_sum(self):
        rows = [
            {"provider":"local","status":"active","requests":5,"failed":1,"inflight":2,"rss_bytes":100},
            {"provider":"cli","status":"active","requests":7,"failed":None,"inflight":1,"rss_bytes":None},
        ]
        with mock.patch.object(dash, "_USAGE_STATS", {"sessions_partial": False}):
            aggregate = dash._aggregate_live_metrics(rows)
        self.assertEqual(aggregate["requests"], 12)
        self.assertIsNone(aggregate["failed"])
        self.assertIsNone(aggregate["rss_bytes"])
        self.assertEqual(aggregate["metric_coverage"]["rss_bytes"], {"reported":1,"active":2,"observed":2})
        self.assertIsNone(aggregate["by_provider"]["cli"]["rss_bytes"])

    def test_usage_dashboard_surface_exposes_unknown_host_and_aggregate_copy(self):
        self.assertIn("host_resources", dash.USAGE_PAGE)
        self.assertIn("aggregate_sessions", dash.USAGE_PAGE)
        self.assertIn("host.cpu_error", dash.USAGE_PAGE)
        self.assertIn("host.memory_error", dash.USAGE_PAGE)
        self.assertIn("GPU", dash.USAGE_PAGE)
        self.assertIn("telemetryCard", dash.JS_USAGE)

    def test_host_pressure_warns_only_after_two_samples_and_never_guesses_when_unknown(self):
        session = {"provider":"local"}
        resources = {"error":None,"cpu_percent":96.0,"memory_percent":93.0,
                     "cpu_high_streak":1,"memory_high_streak":1}
        with mock.patch.object(dash, "_USAGE_STATS", {"host_resources":resources}):
            one_sample = dash.proactive_alerts({"openrouter":False,"local":True,"cli":False},
                session,{"configuration":{"provider":"local"}},routing_values={"ROUTE_DEFAULT_PROVIDER":"local"})
        self.assertNotIn("host_cpu_pressure", [a.get("code") for a in one_sample])
        resources["cpu_high_streak"] = resources["memory_high_streak"] = 2
        with mock.patch.object(dash, "_USAGE_STATS", {"host_resources":resources}):
            two_samples = dash.proactive_alerts({"openrouter":False,"local":True,"cli":False},
                session,{"configuration":{"provider":"local"}},routing_values={"ROUTE_DEFAULT_PROVIDER":"local"})
        codes=[a.get("code") for a in two_samples]
        self.assertIn("host_cpu_pressure", codes)
        self.assertIn("host_memory_pressure", codes)
        resources["cpu_error"] = resources["memory_error"] = "host_metrics_unavailable"
        with mock.patch.object(dash, "_USAGE_STATS", {"host_resources":resources}):
            unknown = dash.proactive_alerts({"openrouter":False,"local":True,"cli":False},
                session,{"configuration":{"provider":"local"}},routing_values={"ROUTE_DEFAULT_PROVIDER":"local"})
        self.assertNotIn("host_cpu_pressure", [a.get("code") for a in unknown])


class ProactiveReactionTests(unittest.TestCase):
    """The snapshot must surface actionable problems without the user opening diagnostics."""

    def codes(self, alerts):
        return [alert.get("code") for alert in alerts]

    def test_no_configured_service_is_a_critical_next_step(self):
        alerts = dash.proactive_alerts({"openrouter": False, "local": False, "cli": False},
                                       None, None, routing_values={})
        self.assertEqual(alerts[0]["code"], "no_configured_service")
        self.assertEqual(alerts[0]["level"], "critical")

    def test_a_default_service_that_lost_its_settings_is_flagged(self):
        alerts = dash.proactive_alerts({"openrouter": True, "local": False, "cli": False},
                                       None, None, routing_values={"ROUTE_DEFAULT_PROVIDER": "local"})
        self.assertIn("default_provider_not_configured", self.codes(alerts))
        self.assertIn("Local LLM", alerts[0]["detail"])

    def test_auto_with_several_services_asks_for_a_choice(self):
        alerts = dash.proactive_alerts({"openrouter": True, "local": True, "cli": False},
                                       None, None, routing_values={})
        self.assertIn("provider_choice_required", self.codes(alerts))

    def test_a_running_session_with_another_service_is_flagged(self):
        alerts = dash.proactive_alerts(
            {"openrouter": True, "local": True, "cli": False},
            {"provider": "openrouter"},
            {"configuration": {"provider": "local"}},
            routing_values={"ROUTE_DEFAULT_PROVIDER": "openrouter"})
        self.assertIn("session_provider_mismatch", self.codes(alerts))
        self.assertTrue(any(alert.get("command") for alert in alerts))

    def test_changed_cli_kind_or_model_is_flagged(self):
        alerts = dash.proactive_alerts(
            {"openrouter": False, "local": False, "cli": True},
            {"provider": "cli"},
            {"configuration": {"provider": "cli", "cliKind": "codex", "requestedModel": "gpt-x"}},
            routing_values={"ROUTE_DEFAULT_PROVIDER": "cli"},
            cli_values={"CLI_KIND": "claude", "CLI_MODEL": "gpt-x"})
        self.assertIn("cli_settings_changed", self.codes(alerts))

    def test_a_consistent_session_raises_nothing(self):
        alerts = dash.proactive_alerts(
            {"openrouter": True, "local": False, "cli": False},
            {"provider": "openrouter"},
            {"configuration": {"provider": "openrouter", "model": "vendor/model"}},
            routing_values={"ROUTE_DEFAULT_PROVIDER": "openrouter"})
        self.assertEqual(alerts, [])

    def test_an_invalid_routing_value_is_reported(self):
        alerts = dash.proactive_alerts({"openrouter": True, "local": False, "cli": False},
                                       None, None, routing_values={"ROUTE_DEFAULT_PROVIDER": "bogus"})
        self.assertIn("routing_configuration_invalid", self.codes(alerts))

    def test_proxy_event_loop_delay_and_memory_are_surfaced(self):
        metrics = {"configuration": {"provider": "openrouter"},
                   "process": {"rssBytes": 2 * 1024 * 1024 * 1024,
                               "eventLoopLagMs": {"samples": 30, "p50Ms": 12, "p95Ms": 420, "maxMs": 910}}}
        alerts = dash.proactive_alerts(
            {"openrouter": True, "local": False, "cli": False},
            {"provider": "openrouter"}, metrics,
            routing_values={"ROUTE_DEFAULT_PROVIDER": "openrouter"})
        self.assertIn("proxy_event_loop_lag", self.codes(alerts))
        self.assertIn("proxy_memory_high", self.codes(alerts))

    def test_request_admission_rejections_raise_a_provider_scoped_warning(self):
        for provider in ("openrouter", "local", "cli"):
            with self.subTest(provider=provider):
                metrics = {"configuration": {"provider": provider},
                           "requestAdmission": {"active": 0, "max": 32, "rejected": 7,
                                                "rejectedConcurrency": 7, "rejectedBytes": 0}}
                alerts = dash.proactive_alerts(
                    {"openrouter": True, "local": True, "cli": True},
                    {"provider": provider}, metrics,
                    routing_values={"ROUTE_DEFAULT_PROVIDER": provider})
                match = next(a for a in alerts if a.get("code") == "request_admission_concurrency")
                self.assertEqual(match["level"], "warn")
                self.assertIn("7", match["detail"])

    def test_byte_budget_rejections_are_distinct_from_concurrency_burst(self):
        metrics = {"configuration": {"provider": "openrouter"},
                   "requestAdmission": {"rejected": 4, "rejectedConcurrency": 1, "rejectedBytes": 3,
                                        "inflightBytes": 8 * 1024 * 1024,
                                        "maxInflightBytes": 8 * 1024 * 1024}}
        alerts = dash.proactive_alerts(
            {"openrouter": True, "local": False, "cli": False},
            {"provider": "openrouter"}, metrics,
            routing_values={"ROUTE_DEFAULT_PROVIDER": "openrouter"})
        by_code = {item["code"]: item for item in alerts}
        self.assertIn("request_admission_concurrency", by_code)
        self.assertIn("request_admission_bytes", by_code)
        self.assertIn("429", by_code["request_admission_concurrency"]["detail"])
        self.assertIn("503", by_code["request_admission_bytes"]["detail"])

    def test_zero_request_admission_rejections_raise_no_warning(self):
        metrics = {"configuration": {"provider": "openrouter"},
                   "requestAdmission": {"active": 1, "max": 32, "rejected": 0}}
        alerts = dash.proactive_alerts(
            {"openrouter": True, "local": False, "cli": False},
            {"provider": "openrouter"}, metrics,
            routing_values={"ROUTE_DEFAULT_PROVIDER": "openrouter"})
        self.assertNotIn("request_admission_concurrency", self.codes(alerts))

    def test_a_healthy_proxy_process_raises_nothing(self):
        metrics = {"configuration": {"provider": "openrouter"},
                   "process": {"rssBytes": 120 * 1024 * 1024,
                               "eventLoopLagMs": {"samples": 30, "p50Ms": 4, "p95Ms": 18, "maxMs": 40}}}
        alerts = dash.proactive_alerts(
            {"openrouter": True, "local": False, "cli": False},
            {"provider": "openrouter"}, metrics,
            routing_values={"ROUTE_DEFAULT_PROVIDER": "openrouter"})
        self.assertEqual(alerts, [])

    def test_a_plan_only_session_with_a_configured_external_service_is_explained(self):
        for provider in ("openrouter", "local", "cli"):
            with self.subTest(provider=provider):
                metrics = {"configuration": {"provider": provider},
                           "routes": {"external": 0, "plan": 6}, "reasons": {"native_feature": 6}}
                alerts = dash.proactive_alerts(
                    {"openrouter": True, "local": True, "cli": True},
                    {"provider": provider}, metrics,
                    routing_values={"ROUTE_DEFAULT_PROVIDER": provider})
                self.assertIn("session_plan_only", self.codes(alerts))
                alert = next(item for item in alerts if item["code"] == "session_plan_only")
                self.assertIn("native_feature", alert["detail"])
                self.assertIn("네이티브 예외", alert["detail"])
                self.assertNotIn("command", alert)

    def test_a_session_that_attempted_the_external_service_is_not_flagged(self):
        metrics = {"configuration": {"provider": "openrouter"},
                   "routes": {"external": 6, "plan": 0}, "reasons": {"replacement": 6}}
        alerts = dash.proactive_alerts(
            {"openrouter": True, "local": False, "cli": False},
            {"provider": "openrouter"}, metrics,
            routing_values={"ROUTE_DEFAULT_PROVIDER": "openrouter"})
        self.assertNotIn("session_plan_only", self.codes(alerts))

    def test_repeated_failures_promote_a_session_to_failing(self):
        # Under the threshold a retried session is still healthy; at it, it is named failing.
        base = {"requests": 30, "ok": 28, "failed": 2, "aborted": 0,
                "configuration": {"provider": "openrouter"}}
        below = dash.proactive_alerts(
            {"openrouter": True, "local": False, "cli": False},
            {"provider": "openrouter"}, {**base, "retries": dash.RETRY_FAILURE_THRESHOLD - 1},
            routing_values={"ROUTE_DEFAULT_PROVIDER": "openrouter"})
        self.assertNotIn("session_repeated_failures", self.codes(below))
        alerts = dash.proactive_alerts(
            {"openrouter": True, "local": False, "cli": False},
            {"provider": "openrouter"}, {**base, "retries": dash.RETRY_FAILURE_THRESHOLD},
            routing_values={"ROUTE_DEFAULT_PROVIDER": "openrouter"})
        self.assertIn("session_repeated_failures", self.codes(alerts))
        alert = next(item for item in alerts if item["code"] == "session_repeated_failures")
        self.assertEqual(alert["level"], "warn")
        # One alert, even when the session is also rate limited: one next step per session.
        limited = dash.proactive_alerts(
            {"openrouter": True, "local": False, "cli": False},
            {"provider": "openrouter"},
            {**base, "retries": dash.RETRY_FAILURE_THRESHOLD,
             "rateLimit": {"status": 429, "retryAfterMs": 1500,
                           "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}},
            routing_values={"ROUTE_DEFAULT_PROVIDER": "openrouter"})
        self.assertNotIn("session_repeated_failures", self.codes(limited))
        self.assertEqual(self.codes(limited).count("session_rate_limited"), 1)


if __name__ == "__main__":
    unittest.main()

class AutoUpdateTests(unittest.TestCase):
    def test_watcher_passes_the_verified_instance_to_the_launcher(self):
        fixture_id = "00000000-0000-4000-8000-000000000001"
        session = {"port": 12345, "provider": "local", "instance_id": fixture_id}
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(dash, "UPDATE_LOCK_PATH", temp / "update"))
        self.enterContext(mock.patch.object(dash, "UPDATE_INCOMPLETE", temp / "incomplete"))
        self.enterContext(mock.patch.object(dash, "AUTO_UPDATE_LOG", temp / "log"))
        self.enterContext(mock.patch.object(dash, "_AUTO_TAKEOVER_LAST", 0))
        self.enterContext(mock.patch.object(dash, "_live_session", side_effect=[
            (session, {"inflightRequests": 0}),  # Legacy metrics cannot identify the observed proxy.
            (session, {"inflightRequests": 0, "instanceId": fixture_id})]))
        self.enterContext(mock.patch.object(dash, "parse_route_log", return_value={}))
        self.enterContext(mock.patch.object(dash, "_current_routing", return_value={"proxy_hash":"old"}))
        self.enterContext(mock.patch.object(dash, "proxy_stale", return_value=True))
        clock = mock.Mock(wraps=time)
        clock.sleep.side_effect = [None, None, KeyboardInterrupt]
        self.enterContext(mock.patch.object(dash, "time", clock))
        spawn = self.enterContext(mock.patch.object(dash.subprocess, "Popen"))
        with self.assertRaises(KeyboardInterrupt):
            dash._auto_takeover_loop()
        spawn.assert_called_once()
        self.assertEqual(spawn.call_args.args[0][-3:], ["--takeover", "--expect-instance", fixture_id])

    def test_stale_idle_session_requests_a_takeover(self):
        routing = {"proxy_hash": "000000000000", "proxy_started_at": "2026-11-01T00:00:00+00:00"}
        session = {"provider": "openrouter", "port": 1234}
        self.assertEqual(dash.auto_update_action(session, {"inflightRequests": 0}, routing, 0.0, 100.0), "takeover")

    def test_busy_fresh_or_throttled_sessions_are_left_alone(self):
        stale = {"proxy_hash": "000000000000", "proxy_started_at": "2026-11-01T00:00:00+00:00"}
        fresh = {"proxy_hash": dash.code_digest(), "proxy_started_at": "2026-11-01T00:00:00+00:00"}
        session = {"provider": "openrouter", "port": 1234}
        self.assertIsNone(dash.auto_update_action(session, {"inflightRequests": 2}, stale, 0.0, 100.0))
        self.assertIsNone(dash.auto_update_action(session, {"inflightRequests": 0}, fresh, 0.0, 100.0))
        self.assertIsNone(dash.auto_update_action(session, {"inflightRequests": 0}, stale, 90.0, 100.0))
        self.assertIsNone(dash.auto_update_action(None, {"inflightRequests": 0}, stale, 0.0, 100.0))

    def test_source_fingerprint_tracks_content_changes(self):
        self.assertIn(dash.ROOT / "routeVersion.py", dash.DASHBOARD_SOURCE_FILES)
        self.assertIn(dash.ROOT / "VERSION", dash.DASHBOARD_SOURCE_FILES)
        self.assertIn(dash.ROOT / "autopilot.py", dash.DASHBOARD_SOURCE_FILES)
        self.assertIn(dash.ROOT / "webhookRegistry.py", dash.DASHBOARD_SOURCE_FILES)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "source.py"
            path.write_text("one", encoding="utf-8")
            first = dash.source_fingerprint([path])
            path.write_text("two-longer", encoding="utf-8")
            second = dash.source_fingerprint([path])
            self.assertNotEqual(first, second)
            self.assertEqual(len(first), 1)

class MultiSessionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(dash, "_SHOWN_INSTANCE", None))
        self.enterContext(mock.patch.object(dash, "_SHOWN_INSTANCE_LOADED", False))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(dash, "SESSION_SELECTION_FILE", self.root / ".dashboard.session"))

    def row(self, instance_id, requests, port=10000):
        return {"session": {"instance_id": instance_id, "provider": "openrouter", "started": "2026-11-02T00:00:00+00:00",
                            "port": port, "pid_verified": True},
                "metrics": {"requests": requests, "inflightRequests": 0,
                            "configuration": {"model": "vendor/model"}, "routes": {"external": requests, "plan": 0}}}

    def test_authenticated_singleton_is_counted_even_without_an_instance_id(self):
        for instance in (None, "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"):
            with self.subTest(instance=instance):
                row = self.row(instance, 7)
                with mock.patch.object(dash, "live_sessions", return_value=[]), \
                     mock.patch.object(dash, "_live_session", return_value=(row["session"], row["metrics"])):
                    session, _, summaries = dash._display_session()
                self.assertEqual(session["instance_id"], instance)
                self.assertEqual(len(summaries), 1)
                summary = summaries[0]
                self.assertEqual((summary["instance_id"], summary["requests"], summary["selected"], summary["status"]),
                                 (instance, 7, True, "active"))
        with mock.patch.object(dash, "live_sessions", return_value=[]), \
             mock.patch.object(dash, "_live_session", return_value=(None, None)):
            self.assertEqual(dash._display_session(), (None, None, []))

    def test_no_saved_selection_shows_the_busiest_live_session(self):
        a = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        b = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        with mock.patch.object(dash, "live_sessions", return_value=[self.row(a, 2), self.row(b, 9)]):
            session, metrics, summaries = dash._display_session()
        self.assertEqual(session["instance_id"], b)
        self.assertEqual(metrics["requests"], 9)
        self.assertEqual([item["selected"] for item in summaries], [False, True])

    def test_explicit_selection_is_kept_and_survives_a_restart(self):
        a = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        b = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        with mock.patch.object(dash, "live_sessions", return_value=[self.row(a, 2), self.row(b, 9)]):
            self.assertTrue(dash.select_live_session(a))
            session, _, _ = dash._display_session()
        self.assertEqual(session["instance_id"], a)
        self.assertEqual((self.root / ".dashboard.session").read_text(encoding="utf-8"), a)
        # A fresh dashboard process loads the saved instance instead of jumping to the busiest.
        self.enterContext(mock.patch.object(dash, "_SHOWN_INSTANCE_LOADED", False))
        self.enterContext(mock.patch.object(dash, "_SHOWN_INSTANCE", None))
        with mock.patch.object(dash, "live_sessions", return_value=[self.row(a, 2), self.row(b, 9)]):
            session, _, _ = dash._display_session()
        self.assertEqual(session["instance_id"], a)

    def test_unknown_or_dead_selection_is_rejected(self):
        a = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        with mock.patch.object(dash, "live_sessions", return_value=[self.row(a, 2)]):
            self.assertFalse(dash.select_live_session("cccccccc-cccc-4ccc-8ccc-cccccccccccc"))
            self.assertFalse(dash.select_live_session("not-an-instance"))
            self.assertTrue(dash.select_live_session(a))

    def test_page_shows_a_session_picker_only_with_multiple_sessions(self):
        self.assertIn('id="session-picker"', dash.PAGE)
        self.assertIn('#session-picker', dash.PAGE_CSS)
        self.assertIn('renderHeaderWithSessionPicker', dash.PAGE)
        self.assertIn('selectSession', dash.PAGE)

    def test_session_summary_exposes_usage_and_proxy_load(self):
        a = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        saved = {"session": {"instance_id": a, "provider": "openrouter", "started": "2026-11-02T00:00:00+00:00",
                            "port": 1234},
                 "metrics": {"requests": 120, "ok": 118, "failed": 2, "aborted": 1, "inflightRequests": 3,
                             "requestAdmission": {"active": 2, "queued": 1},
                             "routes": {"external": 110, "plan": 10},
                             "latencyMs": {"external": {"p95": 12000}, "ttfb": {"p95": 4000}},
                             "modelPerformance": {"openrouter": {"samples": 8, "outputTokens": 1600, "elapsedMs": 80000}},
                             "tokenFlow": {"openrouter": {"inputTokens": 5000, "outputTokens": 1600}},
                             "process": {"rssBytes": 256 * 1048576, "eventLoopLagMs": {"p95Ms": 40.5}},
                             "uptimeMs": 600000, "last": {"ts": "2026-11-02T01:00:00+00:00"},
                             "retries": 2, "attempts": 3, "circuitOpens": 1,
                             "rateLimit": {"status": 429, "retryAfterMs": 1500,
                                           "at": datetime.now(timezone.utc).isoformat(timespec="seconds")},
                             "configuration": {"model": "vendor/model"}}}
        summary = dash._session_summary(saved)
        self.assertEqual(summary["requests"], 120)
        self.assertEqual(summary["failed"], 2)
        self.assertEqual(summary["aborted"], 1)
        self.assertEqual(summary["inflight"], 3)
        self.assertEqual(summary["admission_queued"], 1)
        self.assertEqual(summary["rate_per_min"], 12.0)
        self.assertEqual(summary["latency_p95_ms"], 12000)
        self.assertEqual(summary["output_tokens_per_second"], 20.0)
        self.assertEqual(summary["rss_bytes"], 256 * 1048576)
        self.assertEqual(summary["loop_p95_ms"], 40.5)
        self.assertEqual(summary["last_ts"], "2026-11-02T01:00:00+00:00")
        self.assertEqual(summary["model"], "vendor/model")
        self.assertEqual(summary["retry_health"]["state"], "rate_limited")
        self.assertEqual(summary["retry_health"]["retries"], 2)
        self.assertEqual(summary["retry_health"]["retry_after_ms"], 1500)

    def test_retry_health_distinguishes_retried_from_failing(self):
        base = {"session": {"instance_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                            "provider": "openrouter", "started": "2026-11-02T00:00:00+00:00", "port": 1234},
                 "metrics": {"retries": 1, "configuration": {"provider": "openrouter"}}}
        self.assertEqual(dash._session_summary(base)["retry_health"]["state"], "retried")
        over = {"session": dict(base["session"]),
                "metrics": {**base["metrics"], "retries": dash.RETRY_FAILURE_THRESHOLD + 1}}
        self.assertEqual(dash._session_summary(over)["retry_health"]["state"], "failing")
        self.assertEqual(dash._session_summary(over)["retry_health"]["retries"], dash.RETRY_FAILURE_THRESHOLD + 1)

    def test_session_monitor_ui_is_present(self):
        self.assertIn('renderSessionMonitor', dash.PAGE)
        self.assertIn('세션별 모니터링', dash.PAGE)
        self.assertIn('.session-monitor', dash.PAGE_CSS)

    def test_inferred_project_uses_the_transcript_cwd_and_branch(self):
        a = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        summaries = [{"instance_id": a, "last_ts": "2026-11-02T01:00:00.000Z", "project": None,
                      "repo": None, "branch": None, "cwd": None, "project_source": None}]
        transcripts = [{"project": "repo", "last": "2026-11-02T01:00:03.000Z",
                        "cwd": r"D:\work\repo", "git_branch": "main"}]
        enriched = dash._attach_inferred_projects(summaries, transcripts)
        self.assertEqual(enriched[0]["project"], "repo")
        self.assertEqual(enriched[0]["repo"], "repo")
        self.assertEqual(enriched[0]["branch"], "main")
        self.assertEqual(enriched[0]["cwd"], r"D:\work\repo")
        self.assertEqual(enriched[0]["project_source"], "inferred")

    def test_overview_hero_and_project_columns_are_present(self):
        self.assertIn('renderOverviewHero', dash.PAGE)
        self.assertIn('ov-tile', dash.PAGE_CSS)
        self.assertIn('세션 · 작업', dash.PAGE)
        self.assertIn('session-path', dash.PAGE_CSS)

class SnapshotCacheTests(unittest.TestCase):
    def test_concurrent_refresh_does_not_reuse_an_old_etag(self):
        import threading
        state = {"data": {"alerts": [], "usage": {"total": 1}}, "at": time.monotonic(), "error": None}
        entered, release = threading.Event(), threading.Event()
        results = []
        original = dash.snapshot_etag

        def delayed(payload):
            if payload["usage"]["total"] == 1:
                entered.set()
                if not release.wait(5):
                    raise TimeoutError("test synchronization failed")
            return original(payload)

        with mock.patch.object(dash, "_SNAPSHOT", state), \
             mock.patch.object(dash, "_SNAPSHOT_ETAG_CACHE", None), \
             mock.patch.object(dash, "snapshot_etag", side_effect=delayed):
            worker = threading.Thread(target=lambda: results.append(dash.cached_snapshot()))
            worker.start()
            try:
                self.assertTrue(entered.wait(5))
                state["data"] = {"alerts": [], "usage": {"total": 2}}
                new = dash.cached_snapshot()
            finally:
                release.set()
                worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
            self.assertNotEqual(results[0]["etag"], new["etag"])
            self.assertEqual(dash.cached_snapshot()["etag"], new["etag"])

    def test_conditional_get_observes_new_snapshots_and_health(self):
        import threading
        state = {"data": {"alerts": [], "usage": {"total": 1}}, "at": time.monotonic(), "error": None}
        with mock.patch.object(dash, "_SNAPSHOT", state), mock.patch.object(dash, "_SNAPSHOT_ETAG_CACHE", None):
            server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
            try:
                connection.request("GET", "/api/snapshot")
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                etag = response.getheader("ETag")
                self.assertEqual(json.loads(response.read())["usage"]["total"], 1)
                connection.request("GET", "/api/snapshot", headers={"If-None-Match": etag})
                response = connection.getresponse()
                self.assertEqual(response.status, 304)
                response.read()
                state["data"] = {"alerts": [], "usage": {"total": 2}}
                connection.request("GET", "/api/snapshot", headers={"If-None-Match": etag})
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(json.loads(response.read())["usage"]["total"], 2)
                etag = response.getheader("ETag")
                state["error"] = {"message": "Snapshot refresh failed", "at": "now"}
                connection.request("GET", "/api/snapshot", headers={"If-None-Match": etag})
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(json.loads(response.read())["alerts"][0]["code"], "snapshot_refresh_failed")
            finally:
                connection.close()
                server.shutdown()
                server.server_close()
                worker.join(timeout=5)

    def test_cached_etag_reuses_fresh_snapshot_and_invalidates_on_changes(self):
        state = {"data": {"alerts": [], "usage": {"total": 1}}, "at": time.monotonic(), "error": None}
        with mock.patch.object(dash, "_SNAPSHOT", state), \
             mock.patch.object(dash, "_SNAPSHOT_ETAG_CACHE", None), \
             mock.patch.object(dash, "snapshot_etag", wraps=dash.snapshot_etag) as digest:
            first = dash.cached_snapshot()
            second = dash.cached_snapshot()
            self.assertEqual(first["etag"], second["etag"])
            self.assertEqual(digest.call_count, 1)
            state["data"] = {"alerts": [], "usage": {"total": 2}}
            changed = dash.cached_snapshot()
            self.assertNotEqual(first["etag"], changed["etag"])
            self.assertEqual(changed["usage"]["total"], 2)
            state["at"] = time.monotonic() - dash.SNAPSHOT_STALE_SECONDS - 1
            stale = dash.cached_snapshot()
            self.assertNotEqual(changed["etag"], stale["etag"])
            self.assertEqual(stale["alerts"][0]["code"], "snapshot_stale")
            state["error"] = {"message": "Snapshot refresh failed", "at": "now"}
            failed = dash.cached_snapshot()
            self.assertNotEqual(stale["etag"], failed["etag"])
            self.assertEqual(failed["alerts"][0]["code"], "snapshot_refresh_failed")
            state.update(at=time.monotonic(), error=None)
            self.assertEqual(dash.cached_snapshot()["etag"], changed["etag"])

    def test_etag_ignores_clocks_and_sampling_noise(self):
        base = {"generated_at": "2026-11-02T00:00:00+00:00", "snapshot_age_seconds": 1.2,
                "refresh_ms": 5000, "proxy_metrics": {"requests": 3, "uptimeMs": 1000,
                "process": {"pid": 1, "rssBytes": 1048576, "heapUsedBytes": 2,
                            "eventLoopLagMs": {"p95Ms": 9.2, "maxMs": 50},
                            "eventLoopSpikes": [{"at": "now", "ms": 400}]}},
                "routing": {"last": {"age_seconds": 1, "ts": "2026-11-02T00:00:00Z"}}}
        changed = json.loads(json.dumps(base))
        changed["generated_at"] = "2026-11-02T00:00:02+00:00"
        changed["snapshot_age_seconds"] = 0.1
        changed["proxy_metrics"]["uptimeMs"] = 2000
        changed["proxy_metrics"]["process"].update({"pid": 2, "heapUsedBytes": 4,
                                                    "eventLoopSpikes": [], "eventLoopLagMs": {"p95Ms": 9.4, "maxMs": 400}})
        changed["routing"]["last"]["age_seconds"] = 3
        self.assertEqual(dash.snapshot_etag(base), dash.snapshot_etag(changed))
        self.assertEqual(len(dash.snapshot_etag(base)), 32)
        changed["proxy_metrics"]["requests"] = 4
        self.assertNotEqual(dash.snapshot_etag(base), dash.snapshot_etag(changed))

    def test_page_polls_with_an_etag_and_handles_304(self):
        self.assertIn('if-none-match', dash.PAGE)
        self.assertIn('response.status === 304', dash.PAGE)
        self.assertIn('snapshot_etag', Path('routeDashboard.py').read_text(encoding='utf-8'))

class AttentionQueueTests(unittest.TestCase):
    def test_attention_queue_matches_dashboard_dark_cards_and_severity_tokens(self):
        css = dash.PAGE_CSS
        self.assertIn(".attention{margin-bottom:14px;border:1px solid var(--line);border-left:3px solid var(--warn);border-radius:10px;background:var(--panel)", css)
        self.assertIn(".attention-item{display:grid;grid-template-columns:10px minmax(0,1fr) auto", css)
        self.assertIn("background:var(--panel-2)", css)
        self.assertIn(".attention-item.critical{border-color:var(--bad-line)}", css)
        self.assertIn(".attention-item.critical .attention-dot{background:var(--bad)}", css)
        self.assertNotIn("background:#fff", css[css.find(".attention{"):css.find(".attention-history summary")])
        self.assertIn(".attention-actions .btn{min-height:44px}", css)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        dash.ATTENTION_FILE = self.root / ".dashboard-attention.json"
        self.alert = {"level": "critical", "title": "테스트 주의", "detail": "조치가 필요합니다",
                      "code": "test_attention", "command": ".\\OpenClaude.ps1"}

    def test_open_ack_snooze_resolve_and_reopen(self):
        first = dash.attention_snapshot([self.alert])
        item_id = first["items"][0]["id"]
        self.assertEqual(first["counts"]["open"], 1)
        self.assertEqual(first["counts"]["critical"], 1)
        self.assertEqual(first["items"][0]["command"], ".\\OpenClaude.ps1")

        dash.attention_action(item_id, "ack")
        acked = dash.attention_snapshot([self.alert])
        self.assertEqual(acked["counts"]["open"], 0)
        self.assertEqual(acked["counts"]["acknowledged"], 1)

        dash.attention_action(item_id, "reopen")
        dash.attention_action(item_id, "snooze", minutes=30)
        snoozed = dash.attention_snapshot([self.alert])
        self.assertEqual(snoozed["counts"]["open"], 0)
        self.assertEqual(snoozed["counts"]["snoozed"], 1)

        dash.attention_action(item_id, "resolve")
        resolved = dash.attention_snapshot([self.alert])
        self.assertEqual(resolved["counts"]["open"], 0)
        self.assertEqual(resolved["history"][0]["resolution"], "manual")

        dash.attention_action(item_id, "reopen")
        self.assertEqual(dash.attention_snapshot([self.alert])["counts"]["open"], 1)

    def test_cleared_condition_moves_to_history(self):
        first = dash.attention_snapshot([self.alert])
        item_id = first["items"][0]["id"]
        cleared = dash.attention_snapshot([])
        self.assertEqual(cleared["counts"]["open"], 0)
        self.assertEqual(cleared["history"][0]["id"], item_id)
        self.assertEqual(cleared["history"][0]["resolution"], "auto")

    def test_missing_item_is_reported(self):
        self.assertIsNone(dash.attention_action("000000000000", "ack"))
        with self.assertRaises(ValueError):
            dash.attention_action("not-an-id", "ack")
        with self.assertRaises(ValueError):
            dash.attention_action("000000000000", "snooze", minutes=0)

class AttentionOccurrenceTests(unittest.TestCase):
    """created_at dates the current occurrence, and a person's decision belongs to it."""

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(dash, "ATTENTION_FILE", root / "attention.json"))
        self.start = dash.datetime(2026, 11, 16, 9, 0, tzinfo=dash.timezone.utc)
        self.later = self.start + dash.timedelta(days=26)
        self.alert = {"level": "warn", "title": "테스트 반복 실패", "detail": "d", "code": "session_repeated_failures"}
        self.shared = {"level": "warn", "title": "테스트 잔액", "detail": "d", "code": "low_credit"}
        self.first = {"instance_id": "session-a", "project": "alpha"}
        self.second = {"instance_id": "session-b", "project": "beta"}

    def shot(self, alerts, session, now):
        return dash.attention_snapshot(alerts, session, now=now)

    def test_a_cleared_alert_that_returns_is_a_new_occurrence(self):
        self.shot([self.shared], self.first, self.start)
        self.shot([], self.first, self.start + dash.timedelta(minutes=1))
        item = self.shot([self.shared], self.first, self.later)["items"][0]
        self.assertEqual(item["age_seconds"], 0)
        self.assertIsNone(item["resolved_at"])

    def test_a_manually_resolved_alert_returns_dated_after_its_mute(self):
        item_id = self.shot([self.shared], self.first, self.start)["items"][0]["id"]
        dash.attention_action(item_id, "resolve", now=self.start)
        self.assertEqual(self.shot([self.shared], self.first, self.start + dash.timedelta(seconds=1))["counts"]["open"], 0)
        self.assertEqual(self.shot([self.shared], self.first, self.later)["items"][0]["age_seconds"], 0)

    def test_the_same_session_keeps_its_age_and_acknowledgement(self):
        item_id = self.shot([self.alert], self.first, self.start)["items"][0]["id"]
        dash.attention_action(item_id, "ack", now=self.start)
        item = self.shot([self.alert], self.first, self.start + dash.timedelta(hours=1))["acknowledged"][0]
        self.assertEqual(item["age_seconds"], 3600)

    def test_another_session_is_not_hidden_by_an_earlier_decision(self):
        for action, minutes in (("ack", None), ("snooze", 1440), ("resolve", None)):
            with self.subTest(action=action):
                dash.ATTENTION_FILE.unlink(missing_ok=True)
                item_id = self.shot([self.alert], self.first, self.start)["items"][0]["id"]
                dash.attention_action(item_id, action, minutes=minutes, now=self.start)
                item = self.shot([self.alert], self.second, self.start + dash.timedelta(minutes=5))["items"][0]
                self.assertEqual((item["age_seconds"], item["project"], item["instance_id"]), (0, "beta", "session-b"))
                self.assertIsNone(item["acknowledged_at"])
                self.assertIsNone(item["snooze_until"])

    def test_per_session_admission_counters_start_over_too(self):
        for code in ("request_admission_concurrency", "request_admission_bytes"):
            with self.subTest(code=code):
                alert = {"level": "warn", "title": code, "detail": "d", "code": code}
                self.shot([alert], self.first, self.start)
                items = self.shot([alert], self.second, self.later)["items"]
                self.assertEqual([item["age_seconds"] for item in items if item["code"] == code], [0])

    def test_switching_between_known_sessions_does_not_renag(self):
        item_id = self.shot([self.alert], self.first, self.start)["items"][0]["id"]
        self.shot([self.alert], self.second, self.start)
        dash.attention_action(item_id, "ack", now=self.start)
        for session in (self.first, self.second, self.first):
            self.assertEqual(self.shot([self.alert], session, self.start)["counts"]["acknowledged"], 1)

    def test_a_shared_alert_ignores_which_session_is_displayed(self):
        item_id = self.shot([self.shared], self.first, self.start)["items"][0]["id"]
        dash.attention_action(item_id, "ack", now=self.start)
        item = self.shot([self.shared], self.second, self.later)["acknowledged"][0]
        self.assertEqual(item["age_seconds"], 26 * 86400)

    def test_a_stored_session_alert_without_history_is_redated_once(self):
        item_id = dash.attention_id(self.alert)
        dash.ATTENTION_FILE.write_text(json.dumps({"schema": 1, "items": {item_id: {
            "id": item_id, "state": "open", "created_at": self.start.isoformat(),
            "instance_id": "session-a"}}}), encoding="utf-8")
        self.assertEqual(self.shot([self.alert], self.first, self.later)["items"][0]["age_seconds"], 0)
        again = self.shot([self.alert], self.first, self.later + dash.timedelta(minutes=2))["items"][0]
        self.assertEqual(again["age_seconds"], 120)


class SecondLocalModelConfigTests(unittest.TestCase):
    def test_the_second_local_model_is_saved_and_cleared(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "openclaude.config.yaml"
        spec = {**dash.CONFIG_FILES["local"], "path": path}
        self.enterContext(mock.patch.dict(dash.CONFIG_FILES, {"local": spec}))
        path.write_text('local:\n  url: "http://127.0.0.1:11434/v1/messages"\n  model: "first"\n', encoding="utf-8")
        dash.save_config("local", {"LOCAL_LLM_ALT_MODEL": "second"})
        self.assertEqual(dash.read_settings("local")["LOCAL_LLM_ALT_MODEL"], "second")
        self.assertEqual(dash.config_snapshot()["local"]["fields"]["LOCAL_LLM_ALT_MODEL"]["value"], "second")
        dash.save_config("local", {}, clear=["LOCAL_LLM_ALT_MODEL"])
        self.assertEqual(dash.read_settings("local").get("LOCAL_LLM_ALT_MODEL", ""), "")
        self.assertEqual(dash.read_settings("local")["LOCAL_LLM_MODEL"], "first")


class VersionCacheTests(unittest.TestCase):
    def test_expired_version_cache_refreshes_in_background(self):
        # Exercise the real cache and worker, with controlled Git completion rather
        # than requiring two real subprocesses (6s timeout each) to finish within 5s.
        import threading
        from types import SimpleNamespace
        spec = importlib.util.spec_from_file_location("version_cache_fixture", route_version.__file__)
        version = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(version)
        version._LOCAL.update({"at": -version.LOCAL_TTL_SECONDS - 1, "signature": None, "data": {
            "version": "1.0.6", "commit": "old", "commit_short": "old",
            "label": "v1.0.6 (old)", "source": "git", "dirty": False}})
        started, release = threading.Event(), threading.Event()
        workers = []
        commit = 'a' * 40
        def worker(*args, **kwargs):
            thread = threading.Thread(*args, **kwargs)
            workers.append(thread)
            return thread
        def git(args):
            if args[0] == 'status':
                started.set()
                if not release.wait(2):
                    raise TimeoutError('the caller did not release the background read')
                return 0, '# branch.oid ' + commit + '\n# branch.head main', ''
            return 0, '2026-11-16T00:00:00+00:00', ''
        with mock.patch.object(version, 'threading', SimpleNamespace(Thread=worker)), \
             mock.patch.object(version, '_git', side_effect=git) as read:
            try:
                first = version.local_info()
                self.assertTrue(started.wait(2))
                self.assertTrue(first.get('stale'))
                self.assertEqual(first['commit'], 'old')
                release.set()
                for thread in workers:
                    thread.join(2)
                    self.assertFalse(thread.is_alive())
                data = version.local_info()
                self.assertEqual(data['source'], 'git')
                self.assertEqual(data['commit'], commit)
                self.assertFalse(data.get('stale'))
                self.assertTrue(data['cached'])
                self.assertEqual(read.call_count, 2)
                self.assertEqual(len(workers), 1, 'the fresh cache must avoid another worker')
            finally:
                release.set()
                for thread in workers:
                    thread.join(2)


class AttentionWriteTests(unittest.TestCase):
    """The reconcile runs on every 2s snapshot; an unchanged state must not hit the disk."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        dash.ATTENTION_FILE = self.root / ".dashboard-attention.json"
        self.writes = []
        self.addCleanup(setattr, dash, "_attention_write", dash._attention_write)
        dash._attention_write = self.writes.append

    def test_unchanged_reconcile_does_not_rewrite_the_file(self):
        dash.attention_snapshot([])
        dash.attention_snapshot([])
        dash.attention_snapshot([])
        self.assertEqual(len(self.writes), 1, "an identical reconcile must persist once")

    def test_a_new_alert_is_persisted_immediately(self):
        dash.attention_snapshot([])
        dash.attention_snapshot([{"level": "warn", "title": "새 경고", "detail": "",
                                  "code": "attention_write_test"}])
        self.assertEqual(len(self.writes), 2, "a state change must reach the file")


class ConnectionDeadlineTests(unittest.TestCase):
    """The per-read socket timeout cannot bound a trickling client; the watchdog must."""

    class FakeConnection:
        def __init__(self):
            self.shutdown_calls = 0
            self.close_calls = 0

        def shutdown(self, how):
            self.shutdown_calls += 1

        def close(self):
            self.close_calls += 1

    def server(self):
        server = dash.DashboardServer.__new__(dash.DashboardServer)
        import threading
        server.connection_deadline = 5.0
        server._live_connections = {}
        server._live_lock = threading.Lock()
        return server

    def test_only_connections_past_the_deadline_are_closed_once(self):
        server = self.server()
        stale, fresh = self.FakeConnection(), self.FakeConnection()
        with server._live_lock:
            server._live_connections[stale] = 0.0
            server._live_connections[fresh] = 4.0
        self.assertEqual(server._expire_connections(now=5.0), 1)
        self.assertEqual((stale.shutdown_calls, stale.close_calls), (1, 1))
        self.assertEqual((fresh.shutdown_calls, fresh.close_calls), (0, 0))
        self.assertEqual(server._expire_connections(now=5.0), 0, "a closed socket is not closed twice")

    def test_a_trickling_connection_is_cut_off(self):
        import socket
        import threading

        class FastDeadlineServer(dash.DashboardServer):
            connection_deadline = 0.4

        server = FastDeadlineServer(("127.0.0.1", 0), dash.Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                         daemon=True).start()
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
            client.sendall(b"GET /api/status HTTP/1.1\r\nHost: 127.0.0.1\r\n")  # no blank line
            client.settimeout(5)
            self.assertEqual(client.recv(1), b"", "a connection past its total deadline must close")


class VersionRefreshAuthTests(unittest.TestCase):
    """Re-arming the update check is a state change: a drive-by GET must not schedule work."""

    def setUp(self):
        import threading

        self.server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self._shutdown)

    def _shutdown(self):
        self.server.shutdown()
        self.server.server_close()

    def get(self, path, headers=()):
        import socket

        request = [f"GET {path} HTTP/1.1", f"Host: 127.0.0.1:{self.port}", "Connection: close"]
        request.extend(f"{name}: {value}" for name, value in headers)
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
            sock.sendall(("\r\n".join(request) + "\r\n\r\n").encode("latin-1"))
            chunks = []
            while True:
                part = sock.recv(4096)
                if not part:
                    break
                chunks.append(part)
        return b"".join(chunks)

    def test_refresh_needs_the_page_token(self):
        with mock.patch.object(dash.routeVersion, "version_report", return_value={"layout": "test"}):
            denied = self.get("/api/version?refresh=1")
            self.assertIn(b"403", denied.split(b"\r\n", 1)[0])
            self.assertIn(b"token_required", denied)
            allowed = self.get("/api/version?refresh=1", [("x-dashboard-token", dash.TOKEN)])
            self.assertIn(b"200", allowed.split(b"\r\n", 1)[0])

    def test_a_plain_version_read_stays_open(self):
        with mock.patch.object(dash.routeVersion, "version_report", return_value={"layout": "test"}):
            response = self.get("/api/version")
        self.assertIn(b"200", response.split(b"\r\n", 1)[0])

