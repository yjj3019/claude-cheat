# SPDX-License-Identifier: MIT
"""The dashboard side of triggers: the page, its API and the action dispatcher.

Each test runs the dispatcher against a temporary manifest, ledger and inbox, so the
repository's own `.openclaude-triggers-*` files are never touched.
"""
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import routeDashboard as dash  # noqa: E402
import runLedger  # noqa: E402
import scheduler  # noqa: E402
import triggerRegistry  # noqa: E402


class TriggerActionTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.path = self.root / triggerRegistry.MANIFEST_NAME
        self.ledger_path = self.root / "runs.sqlite3"
        self.inbox = self.root / triggerRegistry.INBOX_NAME

    def at(self, hour, minute=0):
        return datetime(2026, 12, 9, hour, minute).astimezone()

    def action(self, payload, now=None, **kwargs):
        return dash.trigger_action(payload, path=self.path, ledger_path=self.ledger_path,
                                   inbox=self.inbox, now=now, **kwargs)

    def entry(self, **overrides):
        entry = {"name": "nightly", "kind": "daily", "at": "08:00",
                 "action": {"prompt": "Check the build.", "title": "Night run"},
                 "created_at": "2026-12-08T00:00:00+09:00"}
        entry.update(overrides)
        return entry

    def test_list_without_a_manifest_is_empty_not_an_error(self):
        result = self.action({"action": "list"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["triggers"], [])
        self.assertEqual(result["counts"]["OK"], 0)
        self.assertEqual(result["pending"], 0)

    def test_add_then_list_shows_the_schedule_and_keeps_the_prompt(self):
        added = self.action({"action": "add", "entry": self.entry()})
        self.assertTrue(added["ok"], added)
        trigger = added["triggers"][0]
        self.assertEqual(trigger["name"], "nightly")
        self.assertEqual(trigger["schedule"], "daily at 08:00")
        self.assertEqual(trigger["action"]["prompt"], "Check the build.")
        self.assertTrue(trigger["next_slot"])

    def test_add_refuses_a_duplicate_and_an_invalid_entry(self):
        self.action({"action": "add", "entry": self.entry()})
        self.assertEqual(self.action({"action": "add", "entry": self.entry()})["error"],
                         "trigger_exists")
        broken = self.entry(name="Bad Name")
        self.assertEqual(self.action({"action": "add", "entry": broken})["error"],
                         "trigger_invalid")

    def test_toggle_and_remove_keep_the_other_entries(self):
        self.action({"action": "add", "entry": self.entry()})
        self.action({"action": "add", "entry": self.entry(name="poll", kind="interval",
                                                          every_minutes=30)})
        toggled = self.action({"action": "toggle", "name": "poll", "enabled": False})
        self.assertFalse(next(t for t in toggled["triggers"] if t["name"] == "poll")["enabled"])
        removed = self.action({"action": "remove", "name": "poll"})
        self.assertEqual([t["name"] for t in removed["triggers"]], ["nightly"])
        self.assertEqual(self.action({"action": "remove", "name": "poll"})["error"],
                         "trigger_not_found")

    def test_update_merges_a_partial_edit(self):
        self.action({"action": "add", "entry": self.entry()})
        updated = self.action({"action": "update", "name": "nightly",
                               "entry": {"action": {"title": "Nightly"}}})
        self.assertTrue(updated["ok"], updated)
        trigger = updated["triggers"][0]
        self.assertEqual(trigger["action"]["title"], "Nightly")
        self.assertEqual(trigger["action"]["prompt"], "Check the build.")
        self.assertEqual(trigger["at"], "08:00")

    def test_a_tick_queues_one_task_and_records_a_run(self):
        self.action({"action": "add", "entry": self.entry()})
        result = self.action({"action": "tick"}, now=self.at(8, 5))
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["tick"]["fired"]), 1)
        self.assertEqual(result["counts"]["OK"], 1)
        self.assertEqual(result["pending"], 1)
        self.assertEqual(result["inbox"][0]["title"], "Night run")
        self.assertEqual(result["runs"][0]["state"], "OK")

    def test_a_second_tick_does_not_queue_the_same_slot(self):
        self.action({"action": "add", "entry": self.entry()})
        self.action({"action": "tick"}, now=self.at(8, 5))
        again = self.action({"action": "tick"}, now=self.at(8, 5))
        self.assertEqual([], again["tick"]["fired"])
        self.assertEqual(1, again["pending"])

    def test_a_disabled_trigger_is_never_ticked(self):
        entry = self.entry(enabled=False)
        self.action({"action": "add", "entry": entry})
        result = self.action({"action": "tick"}, now=self.at(9, 0))
        self.assertEqual([], result["tick"]["fired"])
        self.assertEqual(0, result["pending"])

    def test_unknown_actions_and_payloads_are_refused(self):
        self.assertEqual(self.action({"action": "run-now"})["error"], "unknown_action")
        self.assertEqual(self.action("nope")["error"], "invalid_payload")
        self.assertEqual(self.action({})["error"], "unknown_action")

    def test_an_invalid_manifest_is_reported_not_raised(self):
        self.path.write_text('{"version": 9}', encoding="utf-8")
        self.assertEqual(self.action({"action": "list"})["error"], "manifest_invalid")

    def test_a_broken_ledger_is_reported_not_raised(self):
        self.action({"action": "add", "entry": self.entry()})
        blocked = self.root / "blocked"
        blocked.write_text("not a directory", encoding="utf-8")
        self.ledger_path = blocked / "runs.sqlite3"  # a file cannot hold a database
        result = self.action({"action": "list"})
        self.assertEqual(result["error"], "storage_unavailable")

    def test_the_run_history_reaches_the_page_without_the_prompt(self):
        self.action({"action": "add", "entry": self.entry()})
        result = self.action({"action": "tick"}, now=self.at(8, 5))
        run = result["runs"][0]
        self.assertNotIn("Check the build.", json.dumps(run))
        self.assertEqual(run["slot"], triggerRegistry.slot_id(self.at(8, 0)))


class TriggerPageTest(unittest.TestCase):
    def test_the_page_carries_its_own_script_and_navigation(self):
        page = dash.TRIGGERS_PAGE
        self.assertIn('id="triggers-title"', page)
        self.assertIn("loadTriggers", page)
        self.assertIn('href="/triggers" aria-current="page"', page)
        self.assertIn("tickTriggers", page)
        self.assertNotIn("renderGrid", page)
        self.assertNotIn(dash.TOKEN, page)
        self.assertNotIn('id="skills-title"', page)

    def test_every_page_links_to_the_trigger_page(self):
        for kind in ("dashboard", "settings", "usage", "blackbox", "connectors", "skills",
                     "autopilot", "webhooks"):
            with self.subTest(page=kind):
                self.assertIn('href="/triggers"', dash._page(kind))

    def test_the_page_posts_only_to_the_trigger_api(self):
        script = dash.JS_TRIGGERS
        self.assertIn("/api/triggers", script)
        self.assertIn("x-dashboard-token", script)
        self.assertNotIn("/api/config", script)
        self.assertNotIn("/api/mcp", script)

    def serve(self):
        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{port}"

    def test_the_page_is_served_and_the_api_needs_the_token(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = root / triggerRegistry.MANIFEST_NAME
            ledger = root / "runs.sqlite3"
            base = self.serve()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            page = opener.open(base + "/triggers", timeout=10).read().decode("utf-8")
            self.assertIn('id="triggers-title"', page)
            with self.assertRaises(urllib.error.HTTPError) as refused:
                opener.open(base + "/api/triggers", timeout=10)
            self.assertEqual(refused.exception.code, 403)
            refused.exception.close()
            with mock.patch.object(dash.triggerRegistry, "manifest_path", return_value=manifest), \
                    mock.patch.object(dash.scheduler, "status", return_value={"ok": True,
                                                                             "triggers": []}), \
                    mock.patch.object(runLedger, "DEFAULT_PATH_NAME", ledger.name):
                request = urllib.request.Request(base + "/api/triggers",
                                                 headers={"x-dashboard-token": dash.TOKEN})
                with opener.open(request, timeout=10) as response:
                    payload = json.loads(response.read().decode("utf-8"))
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["triggers"], [])

    def test_a_post_without_the_token_is_refused_before_any_work(self):
        base = self.serve()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        request = urllib.request.Request(
            base + "/api/triggers", method="POST",
            data=json.dumps({"action": "tick"}).encode("utf-8"),
            headers={"content-type": "application/json"})
        with mock.patch.object(dash, "trigger_action") as action, \
                self.assertRaises(urllib.error.HTTPError) as refused:
            opener.open(request, timeout=10)
        self.assertEqual(refused.exception.code, 403)
        refused.exception.close()
        action.assert_not_called()


class InboxDeliveryTest(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.inbox = Path(self.temp) / triggerRegistry.INBOX_NAME

    def test_a_session_receives_the_pending_task_and_marks_it(self):
        scheduler.append_inbox({"id": "one", "trigger": "nightly", "title": "Night run",
                                "prompt": "Check the build.", "slot": "2026-12-09T08:00:00+09:00",
                                "created_at": 1.0, "delivered_at": None}, self.inbox)
        command = ["claude", "--safe-mode", "--append-system-prompt", "Workspace context."]
        with mock.patch.object(dash.scheduler, "inbox_path", return_value=self.inbox):
            delivered = dash.scheduler.deliver(path=self.inbox)
        self.assertEqual([entry["id"] for entry in delivered], ["one"])
        self.assertTrue(scheduler.read_inbox(self.inbox)[0]["delivered_at"])


if __name__ == "__main__":
    unittest.main()
