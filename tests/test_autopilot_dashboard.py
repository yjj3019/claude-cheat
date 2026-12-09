# SPDX-License-Identifier: MIT
"""The dashboard surface of the autopilot: page, API, gates, approvals and run budget.

Every test points the dispatcher at a temporary policy, ledger, approval file and inbox, so
neither the repository's own manifests nor a real ``claude -p`` process is ever touched. The
runner is always injected; the module's default runner is patched to fail loudly.
"""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import autopilot  # noqa: E402
import routeDashboard as dash  # noqa: E402
import triggerRegistry  # noqa: E402

ARMED = autopilot.ARMED_ENV


class Recorder:
    """An injected runner: records the call instead of paying for a CLI."""

    def __init__(self, returncode=0, output="done"):
        self.returncode, self.output, self.calls = returncode, output, []

    def __call__(self, prompt, timeout_seconds):
        self.calls.append((prompt, timeout_seconds))
        return self.returncode, self.output


class AutopilotActionTest(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        self.policy_path = self.root / autopilot.POLICY_NAME
        self.ledger_path = self.root / "runs.sqlite3"
        self.inbox = self.root / triggerRegistry.INBOX_NAME
        self.approvals = self.root / autopilot.APPROVAL_NAME
        self.now = datetime(2026, 12, 9, 8, 0).astimezone()
        self.enterContext(mock.patch.dict(os.environ, {}, clear=False))
        os.environ.pop(ARMED, None)
        # A test that reaches the real runner must fail, not spend tokens.
        self.enterContext(mock.patch.object(
            autopilot, "default_runner",
            side_effect=AssertionError("the real CLI must never start from a test")))

    # -- helpers -----------------------------------------------------------
    def arm(self):
        os.environ[ARMED] = "1"

    def policy(self, **fields):
        raw = {"version": autopilot.POLICY_VERSION, "enabled": True, "max_runs_per_day": 5,
               "min_minutes_between_runs": 0, "max_tasks_per_tick": 5,
               "allowed_triggers": [], "require_approval": False}
        raw.update(fields)
        return autopilot.normalize_policy(raw)

    def save_policy(self, **fields):
        autopilot.save_policy(self.policy(**fields), self.policy_path)

    def task(self, task_id="task-0001", trigger="nightly", prompt="Summarize what changed."):
        return {"id": task_id, "trigger": trigger, "title": "Night run", "prompt": prompt,
                "slot": triggerRegistry.slot_id(self.now), "created_at": 1.0,
                "delivered_at": None}

    def write_queue(self, *entries):
        self.inbox.write_text(
            "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries),
            encoding="utf-8")

    def action(self, payload, *, now=None, runner=None):
        return dash.autopilot_action(payload, path=self.policy_path,
                                     ledger_path=self.ledger_path, inbox=self.inbox,
                                     approval_path=self.approvals,
                                     now=self.now if now is None else now, runner=runner)

    def view(self, *, now=None):
        return dash.autopilot_view(path=self.policy_path, ledger_path=self.ledger_path,
                                   inbox=self.inbox, approval_path=self.approvals,
                                   now=self.now if now is None else now)

    # -- view and plan -----------------------------------------------------
    def test_list_without_a_policy_is_disabled_and_empty_not_an_error(self):
        result = self.action({"action": "list"})
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["enabled"])
        self.assertFalse(result["armed"])
        self.assertEqual([], result["queue"])
        self.assertEqual([], result["pending_approvals"])
        self.assertEqual(0, result["pending_approval_count"])
        self.assertFalse(result["policy"]["enabled"])
        self.assertEqual(0, result["used_today"])
        self.assertIsNone(result["last_run"])
        for key in ("at", "remaining_today", "next_earliest", "policy", "queue"):
            self.assertIn(key, result)

    def test_unknown_actions_and_payloads_are_refused_as_codes(self):
        self.assertEqual(self.action({"action": "run-now"})["error"], "unknown_action")
        self.assertEqual(self.action("nope")["error"], "invalid_payload")
        self.assertEqual(self.action({})["error"], "unknown_action")
        self.write_queue(self.task())
        missing = self.action({"action": "run", "task_id": "task-9999"})
        self.assertEqual(missing["error"], "task_not_found")
        self.assertEqual(missing["detail"], "task-9999")
        self.assertEqual(self.action({"action": "run"})["error"], "invalid_payload")

    def test_plan_reports_a_refusal_code_per_task_and_runs_nothing(self):
        self.write_queue(self.task("task-0001"), self.task("task-0002"))
        self.save_policy(enabled=False)
        disabled = self.action({"action": "plan"})
        self.assertEqual(autopilot.DISABLED, disabled["tasks"][0]["code"])
        self.assertEqual(0, disabled["allowed"])
        self.save_policy()
        unarmed = self.action({"action": "plan"})
        self.assertEqual(autopilot.NOT_ARMED, unarmed["tasks"][0]["code"])
        self.assertEqual(0, unarmed["allowed"])
        self.assertEqual(2, len(unarmed["queue"]))
        self.arm()
        allowed = self.action({"action": "plan"})
        self.assertEqual([None, None], [row["code"] for row in allowed["tasks"]])
        self.assertEqual(2, allowed["allowed"])

    def test_run_without_the_arm_variable_never_calls_the_runner(self):
        self.save_policy()
        self.write_queue(self.task())
        runner = Recorder()
        result = self.action({"action": "run", "task_id": "task-0001"}, runner=runner)
        self.assertEqual(autopilot.NOT_ARMED, result["code"])
        self.assertFalse(result["allowed"])
        self.assertEqual([], runner.calls)
        self.assertEqual(0, self.action({"action": "list"})["used_today"])

    # -- approvals and execution ------------------------------------------
    def test_approve_then_run_records_ok_and_a_replay_is_stale(self):
        self.save_policy(require_approval=True)
        self.write_queue(self.task())
        self.arm()
        approved = self.action({"action": "approve", "task_id": "task-0001", "by": "ops"})
        self.assertTrue(approved["ok"], approved)
        self.assertEqual("ops", approved["approval"]["by"])
        self.assertEqual(1, approved["pending_approval_count"])
        self.assertEqual(["task-0001"],
                         [record["task_id"] for record in approved["pending_approvals"]])
        runner = Recorder(0, "summary text")
        result = self.action({"action": "run", "task_id": "task-0001"}, runner=runner)
        self.assertTrue(result["allowed"], result)
        self.assertTrue(result["ok"], result)
        self.assertEqual("OK", result["state"])
        self.assertEqual("summary text", result["output"])
        self.assertEqual(1, len(runner.calls))
        self.assertEqual(1, result["used_today"])
        self.assertEqual(0, result["pending_approval_count"])
        # A replay of the same task finds the queue entry again, but the approval is spent.
        self.write_queue(self.task())
        again = self.action({"action": "run", "task_id": "task-0001"}, runner=runner)
        self.assertFalse(again["allowed"])
        self.assertEqual(autopilot.APPROVAL_STALE, again["code"])
        self.assertEqual(1, len(runner.calls))

    def test_approve_requires_a_task_and_an_operator(self):
        missing_operator = self.action({"action": "approve", "task_id": "task-0001"})
        self.assertEqual("approval_invalid", missing_operator["error"])
        self.assertEqual("by_type", missing_operator["detail"])
        missing_task = self.action({"action": "approve", "by": "ops"})
        self.assertEqual("invalid_payload", missing_task["error"])
        self.assertEqual("task_id", missing_task["detail"])
        absent = self.action({"action": "revoke", "task_id": "task-0001"})
        self.assertTrue(absent["ok"], absent)
        self.assertFalse(absent["revoked"])
        self.assertEqual("approval_invalid",
                         self.action({"action": "revoke", "task_id": "bad id"})["error"])

    def test_a_broken_policy_or_ledger_is_reported_not_raised(self):
        self.policy_path.write_text('{"version": 1, "bogus": 1}', encoding="utf-8")
        broken = self.action({"action": "list"})
        self.assertEqual("policy_invalid", broken["error"])
        self.assertEqual("bogus_unknown", broken["detail"])
        self.policy_path.unlink()
        blocked = self.root / "blocked"
        blocked.write_text("not a directory", encoding="utf-8")
        self.ledger_path = blocked / "runs.sqlite3"
        self.assertEqual("storage_unavailable", self.action({"action": "list"})["error"])

    # -- policy ------------------------------------------------------------
    def test_a_partial_policy_update_keeps_the_other_keys(self):
        self.save_policy(max_runs_per_day=5, allowed_triggers=["nightly"], require_approval=True)
        updated = self.action({"action": "policy", "policy": {"max_runs_per_day": 2}})
        self.assertTrue(updated["ok"], updated)
        self.assertEqual(2, updated["policy"]["max_runs_per_day"])
        self.assertTrue(updated["policy"]["enabled"])
        self.assertTrue(updated["policy"]["require_approval"])
        self.assertEqual(["nightly"], updated["policy"]["allowed_triggers"])
        # The flat form is accepted too, and still merges instead of replacing.
        flat = self.action({"action": "policy", "enabled": False})
        self.assertFalse(flat["policy"]["enabled"])
        self.assertEqual(2, flat["policy"]["max_runs_per_day"])
        rejected = self.action({"action": "policy", "policy": {"max_runs_per_day": 99}})
        self.assertEqual("policy_invalid", rejected["error"])
        self.assertEqual("max_runs_per_day_range", rejected["detail"])
        stored = autopilot.load_policy(self.policy_path)
        self.assertFalse(stored["enabled"])
        self.assertEqual(2, stored["max_runs_per_day"])

    # -- privacy -----------------------------------------------------------
    def test_a_queued_prompt_is_truncated_in_the_view(self):
        secret = "sk-private-" + "x" * 400
        self.write_queue(self.task("task-0001", prompt=secret),
                         self.task("task-0002", prompt="short request"))
        result = self.view()
        long_row, short_row = result["queue"]
        self.assertLess(len(long_row["prompt"]), len(secret))
        self.assertLessEqual(len(long_row["prompt"]), dash.AUTOPILOT_PROMPT_PREVIEW)
        self.assertTrue(long_row["prompt"].endswith("…"))
        self.assertTrue(long_row["prompt_truncated"])
        self.assertEqual(len(secret), long_row["prompt_chars"])
        self.assertEqual("short request", short_row["prompt"])
        self.assertFalse(short_row["prompt_truncated"])
        self.assertNotIn(secret, json.dumps(result))


class AutopilotPageTest(unittest.TestCase):
    def assets(self):
        return {kind: dash._page(kind)
                for kind in ("dashboard", "settings", "usage", "blackbox", "connectors",
                             "skills", "triggers", "autopilot", "webhooks")}

    def test_the_page_carries_its_title_script_and_navigation(self):
        page = dash.AUTOPILOT_PAGE
        self.assertIn('<title>Claude-Cheat 오토파일럿</title>', page)
        self.assertIn('id="autopilot-title"', page)
        self.assertIn("loadAutopilot", page)
        self.assertIn('href="/autopilot" aria-current="page">오토파일럿</a>', page)
        self.assertIn(dash.JS_AUTOPILOT, page)
        self.assertIn('id="autopilot-queue"', page)
        self.assertIn('id="autopilot-approvals"', page)
        self.assertNotIn(dash.TOKEN, page)
        self.assertNotIn('id="triggers-title"', page)

    def test_every_page_links_to_the_autopilot_page(self):
        for kind, page in self.assets().items():
            with self.subTest(page=kind):
                self.assertIn('href="/autopilot"', page)

    def test_the_page_posts_only_to_the_autopilot_api(self):
        script = dash.JS_AUTOPILOT
        self.assertIn("/api/autopilot", script)
        self.assertIn("x-dashboard-token", script)
        self.assertNotIn("/api/config", script)
        self.assertNotIn("/api/mcp", script)

    def test_a_disabled_run_button_states_its_refusal_code(self):
        # The page derives the title from the refusal code the API returned, so a closed
        # gate is explained rather than leaving an inert button.
        script = dash.JS_AUTOPILOT
        self.assertIn("autopilotRunState", script)
        self.assertIn("title=", script)
        self.assertIn("disabled", script)
        self.assertIn("autopilot_not_armed", script)
        self.assertIn("autopilot_approval_required", script)


class AutopilotHTTPTest(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        # Every default path the handler uses is redirected into the temporary folder.
        self.enterContext(mock.patch.object(dash.autopilot, "ROOT", self.root))
        self.enterContext(mock.patch.object(dash.runLedger, "ROOT", self.root))
        self.enterContext(mock.patch.object(dash.triggerRegistry, "ROOT", self.root))
        self.enterContext(mock.patch.dict(os.environ, {}, clear=False))
        os.environ.pop(ARMED, None)
        self.enterContext(mock.patch.object(
            autopilot, "default_runner",
            side_effect=AssertionError("the real CLI must never start from a test")))
        self.enterContext(mock.patch.object(dash, "_RATE", {"window": -1, "counts": {}}))
        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def get(self, path, token=True):
        headers = {"x-dashboard-token": dash.TOKEN} if token else {}
        request = urllib.request.Request(self.base + path, headers=headers)
        try:
            with self.opener.open(request, timeout=10) as response:
                return response.status, response.read().decode("utf-8")
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read().decode("utf-8")

    def post(self, payload, token=True):
        headers = {"content-type": "application/json"}
        if token:
            headers["x-dashboard-token"] = dash.TOKEN
        request = urllib.request.Request(self.base + "/api/autopilot", method="POST",
                                         data=json.dumps(payload).encode("utf-8"),
                                         headers=headers)
        try:
            with self.opener.open(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read().decode("utf-8"))

    def test_the_api_needs_the_token_and_returns_the_status_keys(self):
        status, body = self.get("/api/autopilot", token=False)
        self.assertEqual(403, status)
        self.assertIn("token_required", body)
        status, body = self.get("/api/autopilot")
        self.assertEqual(200, status)
        payload = json.loads(body)
        for key in ("ok", "at", "enabled", "armed", "used_today", "remaining_today",
                    "next_earliest", "last_run", "policy", "queue", "pending_approvals"):
            self.assertIn(key, payload)
        self.assertFalse(payload["enabled"])
        self.assertFalse(payload["armed"])
        self.assertEqual([], payload["queue"])
        self.assertEqual([], payload["pending_approvals"])

    def test_a_post_without_the_token_is_refused_before_any_work(self):
        with mock.patch.object(dash, "autopilot_action") as action:
            status, body = self.post({"action": "list"}, token=False)
        # A 404 here would mean the path is missing from the POST allowlist.
        self.assertEqual(403, status)
        self.assertEqual("token_required", body["error"])
        action.assert_not_called()

    def test_the_page_is_served(self):
        status, page = self.get("/autopilot", token=False)
        self.assertEqual(200, status)
        self.assertIn('id="autopilot-title"', page)
        self.assertIn("loadAutopilot", page)

    def test_the_run_budget_refuses_the_fourth_request(self):
        allowed = {"ok": True, "allowed": True, "state": "OK", "code": None}
        with mock.patch.object(dash, "_AUTOPILOT_RUN_RATE",
                               {"window": -1, "counts": {}}), \
                mock.patch.object(dash, "autopilot_action", return_value=allowed):
            statuses = [self.post({"action": "run", "task_id": f"task-{index}"})[0]
                        for index in range(4)]
        self.assertEqual([200, 200, 200, 429], statuses)

    def test_a_run_over_http_uses_the_modules_own_budget(self):
        # Not seeded and not patched: the first run request in a fresh process must reach
        # the gate and come back with an answer, not reset the connection.
        self.addCleanup(setattr, dash, "_AUTOPILOT_RUN_RATE", {"window": -1, "counts": {}})
        dash._AUTOPILOT_RUN_RATE.clear()
        status, body = self.post({"action": "run", "task_id": "task-9999"})
        self.assertEqual(400, status)
        self.assertEqual("task_not_found", body["error"])

    def test_a_refused_run_does_not_spend_the_run_budget(self):
        refused = {"ok": False, "allowed": False, "code": autopilot.NOT_ARMED}
        allowed = {"ok": True, "allowed": True, "state": "OK", "code": None}
        results = [refused, allowed, allowed, allowed, allowed]
        with mock.patch.object(dash, "_AUTOPILOT_RUN_RATE",
                               {"window": -1, "counts": {}}), \
                mock.patch.object(dash, "autopilot_action", side_effect=results) as action:
            statuses = [self.post({"action": "run", "task_id": f"task-{index}"})[0]
                        for index in range(5)]
        # The refusal is refunded: three accepted runs still fit, the next one does not.
        self.assertEqual([200, 200, 200, 200, 429], statuses)
        self.assertEqual(4, action.call_count)


class BudgetStateTest(unittest.TestCase):
    """Every per-feature budget has to work on its first call, not only once a test seeds it."""

    def test_every_budget_declares_its_window(self):
        for name in ("_RATE", "_MODEL_RATE", "_MCP_PROBE_RATE", "_TRIGGER_TICK_RATE",
                     "_AUTOPILOT_RUN_RATE"):
            with self.subTest(name=name):
                state = getattr(dash, name)
                self.assertIn("window", state)
                self.assertIn("counts", state)

    def test_an_empty_budget_answers_instead_of_raising(self):
        # Regression: the budgets were declared as a bare ``{}``, and `_rate_ok` reads
        # ``window`` on its first call, so the very first probe, tick or run raised inside
        # the request handler and the browser saw a reset connection instead of a code.
        state = {}
        self.assertTrue(dash._rate_ok("client", now=100.0, limit=1, state=state))
        self.assertIn("window", state)
        dash._rate_refund("client", state=state)
        self.assertEqual(0, state["counts"]["client"])
        # The refunded slot is usable again, and the budget still closes after one use.
        self.assertTrue(dash._rate_ok("client", now=100.0, limit=1, state=state))
        self.assertFalse(dash._rate_ok("client", now=100.0, limit=1, state=state))


if __name__ == "__main__":
    unittest.main()
