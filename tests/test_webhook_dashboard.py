# SPDX-License-Identifier: MIT
"""The dashboard surface of the inbound webhook receiver.

Route-level tests for ``webhook_view``, ``webhook_action`` and ``receive_webhook``, plus the
HTTP surface: the generated page, the token-gated ``/api/webhooks`` endpoint, and
``POST /hooks/<id>``, which is authenticated by an HMAC over the raw body instead of the
dashboard token.

Every manifest, state file and inbox points into a temporary directory, and every clock is
injected, so nothing reads the repository's own manifests or depends on the wall clock. A
signature check must never echo the shared secret, so the refusal bodies are inspected as
raw text as well as JSON.
"""
import hashlib
import hmac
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
import scheduler  # noqa: E402
import triggerRegistry  # noqa: E402
import webhookRegistry as registry  # noqa: E402

NOW = datetime(2026, 12, 9, 8, 0).astimezone()
SECRET = "0123456789abcdef0123456789abcdef"
OTHER_SECRET = "fedcba9876543210fedcba9876543210"
BODY = '{"event": "ci_failure", "run": 42}'
TASK = "Investigate the failed CI run and report the shortest fix."
CHARSET = "application/json"


def sign(secret, body=BODY, *, timestamp=None):
    """The header a caller sends: ``sha256=hex``, optionally with ``t=<unix>``."""
    payload = body.encode("utf-8") if isinstance(body, str) else body
    digest = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    text = f"sha256={digest}"
    if timestamp is not None:
        text = f"t={timestamp},{text}"
    return text


def hook(hook_id="ci-failure", **fields):
    # Legacy (body-only) hook: most tests pin that contract; the timestamp-bound one has
    # its own tests in test_webhook_registry.
    entry = {"id": hook_id, "secret": SECRET, "trigger": "nightly", "task": TASK,
             "max_requests_per_minute": 10, "created_at": NOW.isoformat(),
             "require_timestamp": False}
    entry.update(fields)
    return entry


class WebhookActionTest(unittest.TestCase):
    """The direct calls the HTTP handlers delegate to, with an injected clock."""

    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        self.path = self.root / registry.MANIFEST_NAME
        self.inbox = self.root / triggerRegistry.INBOX_NAME

    def action(self, payload, *, now=None):
        return dash.webhook_action(payload, path=self.path,
                                   now=NOW if now is None else now)

    def view(self):
        return dash.webhook_view(path=self.path, now=NOW)

    def add(self, entry=None, *, enabled=True):
        added = self.action({"action": "add", "entry": hook() if entry is None else entry})
        self.assertNotIn("error", added, added)
        if enabled:
            self.assertTrue(self.action({"action": "enable", "enabled": True})["enabled"])
        return added

    def accept(self, *, body=BODY, headers=None, hook_id="ci-failure", now=None):
        if headers is None:
            headers = {registry.SIGNATURE_HEADER: sign(SECRET, body)}
        return dash.receive_webhook(hook_id, body, headers, path=self.path,
                                    inbox=self.inbox, now=NOW if now is None else now)

    def test_a_missing_manifest_is_an_empty_receiver_not_an_error(self):
        result = self.action({"action": "list"})
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["present"])
        self.assertFalse(result["enabled"])
        self.assertEqual(0, result["hook_count"])
        self.assertEqual([], result["hooks"])
        self.assertEqual(NOW.isoformat(), result["at"])
        self.assertEqual(result, self.view())

    def test_unknown_actions_and_payloads_are_refused_as_codes(self):
        self.assertEqual("unknown_action", self.action({"action": "create"})["error"])
        self.assertEqual("unknown_action", self.action({})["error"])
        self.assertEqual("invalid_payload", self.action("nope")["error"])

    def test_a_template_round_trips_through_the_api_and_renders_the_body(self):
        self.add(hook(template="이슈 {{body.issue.title}} (#{{body.issue.number}})"))
        row = self.action({"action": "list"})["hooks"][0]
        self.assertEqual("이슈 {{body.issue.title}} (#{{body.issue.number}})", row["template"])
        result = self.accept(body=json.dumps({"issue": {"title": "Loop hangs", "number": 42}}))
        self.assertTrue(result["ok"], result)
        self.assertEqual("이슈 \u00abLoop hangs\u00bb (#\u00ab42\u00bb)", result["entry"]["prompt"])

    def test_an_unknown_placeholder_is_a_validation_error_not_a_render_time_surprise(self):
        entry = hook(template="{{secret}}")
        del entry["created_at"]
        result = self.action({"action": "add", "entry": entry})
        self.assertEqual("manifest_invalid", result["error"])
        self.assertTrue(result["detail"].endswith("template_placeholder"))
        self.assertFalse(self.path.exists(), "a refused add must not write a manifest")

    def test_add_list_update_remove_and_enable(self):
        entry = hook()
        del entry["created_at"]  # the injected clock stamps it
        added = self.add(entry)
        self.assertEqual(1, added["hook_count"])
        self.assertTrue(added["present"])
        row = added["hooks"][0]
        self.assertEqual("ci-failure", row["id"])
        self.assertEqual(registry.REDACTED, row["secret"])
        self.assertEqual(NOW.isoformat(), row["created_at"])
        self.assertEqual(0, row["accepted"])
        self.assertEqual(0, row["refused"])
        self.assertIsNone(row["last_used_at"])

        updated = self.action({"action": "update", "id": "ci-failure",
                               "entry": {"task": "A shorter task.",
                                         "max_requests_per_minute": 3}})
        row = updated["hooks"][0]
        self.assertEqual("A shorter task.", row["task"])
        self.assertEqual(3, row["max_requests_per_minute"])
        self.assertEqual("nightly", row["trigger"])
        self.assertEqual(NOW.isoformat(), row["created_at"])
        self.assertEqual(registry.REDACTED, row["secret"])
        # A partial edit leaves the stored secret alone; only the view redacts it.
        stored = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(SECRET, stored["hooks"][0]["secret"])

        self.assertTrue(self.action({"action": "enable", "enabled": True})["enabled"])
        self.assertTrue(json.loads(self.path.read_text(encoding="utf-8"))["enabled"])
        off = self.action({"action": "enable", "enabled": False})
        self.assertFalse(off["enabled"])
        self.assertFalse(json.loads(self.path.read_text(encoding="utf-8"))["enabled"])

        removed = self.action({"action": "remove", "id": "ci-failure"})
        self.assertTrue(removed["ok"], removed)
        self.assertTrue(removed["present"])
        self.assertEqual(0, removed["hook_count"])
        self.assertEqual([], removed["hooks"])
        missing = self.action({"action": "remove", "id": "ci-failure"})
        self.assertEqual("hook_not_found", missing["error"])
        self.assertEqual("ci-failure", missing["detail"])
        missing_update = self.action({"action": "update", "id": "ci-failure",
                                      "entry": {"task": "gone"}})
        self.assertEqual("hook_not_found", missing_update["error"])

    def test_a_hook_can_be_disabled_and_enabled_through_the_update_action(self):
        self.add()
        off = self.action({"action": "update", "id": "ci-failure",
                           "entry": {"enabled": False}})
        self.assertNotIn("error", off, off)
        self.assertTrue(off["enabled"], "the document switch must not change")
        self.assertFalse(off["hooks"][0]["enabled"])
        stored = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertFalse(stored["hooks"][0]["enabled"])

        refused = self.accept()
        self.assertEqual("webhook_hook_disabled", refused["code"])
        self.assertNotIn(SECRET, json.dumps(refused))
        self.assertFalse(self.inbox.exists())
        # A disabled hook does not consume its minute, so the first call after re-enabling
        # works even with the smallest limit.
        self.assertTrue(self.action({"action": "update", "id": "ci-failure",
                                     "entry": {"max_requests_per_minute": 1}})["ok"])
        on = self.action({"action": "update", "id": "ci-failure",
                          "entry": {"enabled": True}})
        self.assertTrue(on["hooks"][0]["enabled"])
        self.assertTrue(self.accept()["ok"])

    def test_a_duplicate_hook_id_is_refused_and_keeps_one_hook(self):
        self.add()
        duplicate = self.action({"action": "add", "entry": hook()})
        self.assertEqual("hook_exists", duplicate["error"])
        self.assertEqual("ci-failure", duplicate["detail"])
        self.assertEqual(1, self.action({"action": "list"})["hook_count"])

    def test_every_read_path_redacts_the_secret(self):
        self.add()
        results = [self.action({"action": "list"}), self.view(),
                   registry.get_hook("ci-failure", path=self.path)]
        for result in results:
            with self.subTest(result=result):
                self.assertNotIn(SECRET, json.dumps(result))
        rows = [results[0]["hooks"][0], results[1]["hooks"][0], results[2]]
        for row in rows:
            with self.subTest(row=row):
                self.assertEqual(registry.REDACTED, row["secret"])

    def test_accept_queues_one_task_and_reports_it_in_status(self):
        self.add()
        result = self.accept()
        self.assertTrue(result["ok"], result)
        self.assertEqual(registry.ACCEPTED, result["code"])
        self.assertIsInstance(result["task_id"], str)
        self.assertNotIn(SECRET, json.dumps(result))

        entries = scheduler.read_inbox(self.inbox)
        self.assertEqual(1, len(entries))
        task = entries[0]
        self.assertEqual(result["task_id"], task["id"])
        self.assertEqual("webhook", task["source"])
        self.assertEqual("ci-failure", task["hook"])
        self.assertEqual("nightly", task["trigger"])
        self.assertEqual(TASK, task["prompt"])
        self.assertEqual("Webhook ci-failure", task["title"])
        self.assertEqual(NOW.replace(second=0, microsecond=0).isoformat(), task["slot"])
        self.assertEqual(NOW.timestamp(), task["created_at"])
        self.assertIsNone(task["delivered_at"])

        status = self.view()
        row = status["hooks"][0]
        self.assertEqual(1, row["accepted"])
        self.assertEqual(0, row["refused"])
        self.assertEqual(NOW.isoformat(), row["last_used_at"])
        self.assertEqual(registry.REDACTED, row["secret"])
        self.assertNotIn(SECRET, json.dumps(status))

    def test_refusals_are_codes_and_queue_nothing(self):
        missing = self.accept()
        self.assertEqual("manifest_missing", missing["code"])
        self.assertFalse(self.inbox.exists())

        self.add(enabled=False)
        disabled = self.accept()
        self.assertEqual("webhook_disabled", disabled["code"])
        self.assertFalse(self.inbox.exists())

        self.assertTrue(self.action({"action": "enable", "enabled": True})["enabled"])
        unknown = self.accept(hook_id="ghost")
        self.assertEqual("webhook_unknown_hook", unknown["code"])
        self.assertFalse(self.inbox.exists())
        for result in (missing, disabled, unknown):
            self.assertFalse(result["ok"])
            self.assertNotIn(SECRET, json.dumps(result))
            self.assertNotIn(BODY, json.dumps(result))


class WebhookPageTest(unittest.TestCase):
    def pages(self):
        return {kind: dash._page(kind) for kind in dash._PAGE_TITLES}

    def test_the_page_carries_its_title_script_and_navigation(self):
        page = dash.WEBHOOKS_PAGE
        self.assertIn("<title>" + dash._PAGE_TITLES["webhooks"] + "</title>", page)
        self.assertIn('id="webhooks-title"', page)
        self.assertIn("loadWebhooks", page)
        self.assertIn('href="/webhooks" aria-current="page">웹훅</a>', page)
        self.assertIn(dash.JS_WEBHOOKS, page)
        self.assertIn(dash.WEBHOOKS_BODY, page)
        self.assertNotIn(dash.TOKEN, page)
        self.assertNotIn('id="autopilot-title"', page)

    def test_every_generated_page_links_to_the_webhook_page(self):
        for kind, page in self.pages().items():
            with self.subTest(page=kind):
                self.assertIn('href="/webhooks"', page)

    def test_the_page_can_edit_a_template(self):
        page = dash.WEBHOOKS_PAGE
        self.assertIn('id="webhook-template"', page)
        self.assertIn("{{body.a.b}}", page, "the placeholder grammar has to be on the page")
        script = dash.JS_WEBHOOKS
        self.assertIn("webhook-template", script)
        self.assertIn("template", script)

    def test_the_page_can_toggle_one_hook(self):
        script = dash.JS_WEBHOOKS
        self.assertIn("toggleWebhookHook", script)
        self.assertIn("사용 중", script)
        self.assertIn("중지됨", script)
        self.assertIn("webhook_hook_disabled", script)
        self.assertIn("action: 'update'", script)
        self.assertIn("entry: {enabled", script)

    def test_the_page_shows_and_edits_replay_protection(self):
        page, script = dash.WEBHOOKS_PAGE, dash.JS_WEBHOOKS
        self.assertRegex(page, r'id="webhook-require-timestamp" checked')
        self.assertIn("x-hub-signature-256", page, "the form must warn who cannot use it")
        self.assertIn("require_timestamp: Boolean(", script)
        self.assertIn("재전송 보호 꺼짐", script, "a legacy hook has to read as unprotected")
        self.assertIn("재전송 보호 켜짐", script)
        self.assertIn("toggleWebhookGuard", script)
        self.assertIn("entry: {require_timestamp", script)
        self.assertIn("webhook_replayed", script)

    def test_the_page_posts_only_to_the_webhook_api(self):
        script = dash.JS_WEBHOOKS
        self.assertIn("/api/webhooks", script)
        self.assertIn("x-dashboard-token", script)
        self.assertNotIn("/api/config", script)
        self.assertNotIn("/api/autopilot", script)


class WebhookHTTPTest(unittest.TestCase):
    """The real handler on loopback, with every default path redirected to a temp folder."""

    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        self.path = self.root / registry.MANIFEST_NAME
        self.inbox = self.root / triggerRegistry.INBOX_NAME
        self.enterContext(mock.patch.object(dash.webhookRegistry, "ROOT", self.root))
        self.enterContext(mock.patch.object(dash.triggerRegistry, "ROOT", self.root))
        self.enterContext(mock.patch.object(dash, "_RATE", {"window": -1, "counts": {}}))
        self.enterContext(mock.patch.object(dash, "_WEBHOOK_REQUEST_RATE",
                                            {"window": -1, "counts": {}}))
        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    # -- helpers -----------------------------------------------------------
    def install(self, *, enabled=True, **fields):
        entry = hook(**fields)
        result = dash.webhook_action({"action": "add", "entry": entry}, path=self.path,
                                     now=NOW)
        self.assertNotIn("error", result, result)
        if enabled:
            result = dash.webhook_action({"action": "enable", "enabled": True},
                                         path=self.path, now=NOW)
            self.assertTrue(result["enabled"], result)
        return entry

    def freeze(self, clock):
        """Patch the registry clock; the list lets one test advance the minute."""
        return mock.patch.object(dash.webhookRegistry, "_local",
                                 new=lambda value=None: clock[0])

    def exchange(self, request):
        try:
            with self.opener.open(request, timeout=10) as response:
                return (response.status, response.read().decode("utf-8"),
                        response.headers.get("content-type") or "")
        except urllib.error.HTTPError as error:
            with error:
                return (error.code, error.read().decode("utf-8"),
                        error.headers.get("content-type") or "")

    def get(self, path, *, token=True):
        headers = {"x-dashboard-token": dash.TOKEN} if token else {}
        return self.exchange(urllib.request.Request(self.base + path, headers=headers))

    def post_json(self, payload, *, token=True):
        headers = {"content-type": "application/json"}
        if token:
            headers["x-dashboard-token"] = dash.TOKEN
        request = urllib.request.Request(
            self.base + "/api/webhooks", method="POST",
            data=json.dumps(payload).encode("utf-8"), headers=headers)
        return self.exchange(request)

    def post_hook(self, hook_id, *, body=BODY, headers=None, origin=None):
        if headers is None:
            headers = {registry.SIGNATURE_HEADER: sign(SECRET, body)}
        if origin is not None:
            headers["Origin"] = origin
        data = body.encode("utf-8") if isinstance(body, str) else body
        request = urllib.request.Request(self.base + "/hooks/" + hook_id, method="POST",
                                         data=data, headers=headers)
        return self.exchange(request)

    # -- page and API ------------------------------------------------------
    def test_the_page_is_served_without_a_token(self):
        status, page, content_type = self.get("/webhooks", token=False)
        self.assertEqual(200, status)
        self.assertTrue(content_type.startswith("text/html"), content_type)
        self.assertIn('id="webhooks-title"', page)
        self.assertIn("loadWebhooks", page)
        self.assertIn('href="/webhooks" aria-current="page"', page)

    def test_the_api_needs_the_token_and_returns_the_status_keys(self):
        status, raw, content_type = self.get("/api/webhooks", token=False)
        self.assertEqual(403, status)
        self.assertTrue(content_type.startswith(CHARSET), content_type)
        self.assertEqual("token_required", json.loads(raw)["error"])

        status, raw, _ = self.get("/api/webhooks")
        self.assertEqual(200, status, raw)
        payload = json.loads(raw)
        for key in ("ok", "at", "present", "enabled", "hook_count", "hooks"):
            self.assertIn(key, payload)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["present"])
        self.assertFalse(payload["enabled"])
        self.assertEqual(0, payload["hook_count"])
        self.assertEqual([], payload["hooks"])

    def test_a_post_without_the_token_is_refused_before_any_work(self):
        with mock.patch.object(dash, "webhook_action") as action:
            status, raw, _ = self.post_json({"action": "list"}, token=False)
        # A 404 here would mean the path is missing from the POST allowlist.
        self.assertEqual(403, status, raw)
        self.assertEqual("token_required", json.loads(raw)["error"])
        action.assert_not_called()

    def test_administration_redacts_removes_and_toggles(self):
        status, raw, _ = self.post_json({"action": "create"})
        self.assertEqual(400, status, raw)
        self.assertEqual("unknown_action", json.loads(raw)["error"])
        self.assertEqual(0, self.action_count())

        status, raw, _ = self.post_json({"action": "add", "entry": hook()})
        self.assertEqual(200, status, raw)
        added = json.loads(raw)
        self.assertTrue(added["ok"], added)
        self.assertEqual(1, added["hook_count"])
        self.assertEqual(registry.REDACTED, added["hooks"][0]["secret"])
        self.assertNotIn(SECRET, raw)

        for status, raw, _ in (self.post_json({"action": "list"}),
                               self.get("/api/webhooks")):
            self.assertEqual(200, status, raw)
            self.assertEqual(registry.REDACTED, json.loads(raw)["hooks"][0]["secret"])
            self.assertNotIn(SECRET, raw)

        status, raw, _ = self.post_json({"action": "add", "entry": hook()})
        self.assertEqual(400, status, raw)
        self.assertEqual("hook_exists", json.loads(raw)["error"])
        self.assertEqual("ci-failure", json.loads(raw)["detail"])

        status, raw, _ = self.post_json({"action": "enable", "enabled": False})
        self.assertEqual(200, status, raw)
        self.assertFalse(json.loads(raw)["enabled"])
        self.assertFalse(json.loads(self.path.read_text(encoding="utf-8"))["enabled"])
        status, raw, _ = self.post_json({"action": "enable", "enabled": True})
        self.assertEqual(200, status, raw)
        self.assertTrue(json.loads(raw)["enabled"])
        self.assertTrue(json.loads(self.path.read_text(encoding="utf-8"))["enabled"])

        status, raw, _ = self.post_json({"action": "remove", "id": "ci-failure"})
        self.assertEqual(200, status, raw)
        removed = json.loads(raw)
        self.assertEqual(0, removed["hook_count"])
        self.assertEqual([], removed["hooks"])
        self.assertNotIn(SECRET, raw)
        status, raw, _ = self.get("/api/webhooks")
        self.assertEqual(200, status, raw)
        self.assertEqual([], json.loads(raw)["hooks"])
        status, raw, _ = self.post_json({"action": "remove", "id": "ci-failure"})
        self.assertEqual(400, status, raw)
        self.assertEqual("hook_not_found", json.loads(raw)["error"])

    def action_count(self):
        return dash.webhook_action({"action": "list"}, path=self.path, now=NOW)["hook_count"]

    # -- POST /hooks/<id> --------------------------------------------------
    def test_a_missing_manifest_or_disabled_receiver_is_404_and_an_unknown_hook_is_401(self):
        status, raw, _ = self.post_hook("ci-failure")
        self.assertEqual(404, status, raw)
        self.assertEqual("manifest_missing", json.loads(raw)["code"])
        self.assertFalse(self.inbox.exists())

        self.install(enabled=False)
        status, raw, _ = self.post_hook("ci-failure")
        self.assertEqual(404, status, raw)
        self.assertEqual("webhook_disabled", json.loads(raw)["code"])
        self.assertFalse(self.inbox.exists())

        self.assertTrue(dash.webhook_action({"action": "enable", "enabled": True},
                                            path=self.path, now=NOW)["enabled"])
        # An unknown id answers exactly like a bad signature, so ids cannot be enumerated.
        status, raw, _ = self.post_hook("ghost")
        self.assertEqual(401, status, raw)
        self.assertEqual("webhook_unauthorized", json.loads(raw)["code"])
        self.assertFalse(self.inbox.exists())

    def test_a_disabled_hook_is_refused_before_the_signature_is_checked(self):
        self.install()
        status, raw, _ = self.post_json({"action": "update", "id": "ci-failure",
                                         "entry": {"enabled": False}})
        self.assertEqual(200, status, raw)
        self.assertFalse(json.loads(raw)["hooks"][0]["enabled"])
        self.assertTrue(json.loads(raw)["enabled"], "the receiver stays on")

        status, raw, _ = self.post_hook("ci-failure", headers={
            registry.SIGNATURE_HEADER: sign(OTHER_SECRET)})
        # Same reply as an unknown hook or a bad signature; the dashboard counter keeps
        # the precise reason.
        self.assertEqual(401, status, raw)
        self.assertEqual("webhook_unauthorized", json.loads(raw)["code"])
        self.assertFalse(self.inbox.exists())
        row = dash.webhook_view(path=self.path, now=NOW)["hooks"][0]
        self.assertEqual("webhook_hook_disabled", row["last_refused_code"])

        status, raw, _ = self.post_json({"action": "update", "id": "ci-failure",
                                         "entry": {"enabled": True}})
        self.assertEqual(200, status, raw)
        status, raw, _ = self.post_hook("ci-failure")
        self.assertEqual(202, status, raw)
        self.assertTrue(json.loads(raw)["ok"])
        self.assertEqual(1, len(scheduler.read_inbox(self.inbox)))

    def test_unknown_stopped_and_badly_signed_hooks_cannot_be_told_apart(self):
        self.install()
        self.install_second = dash.webhook_action(
            {"action": "add", "entry": hook("stopped", enabled=False)}, path=self.path, now=NOW)
        wrong = {registry.SIGNATURE_HEADER: sign(OTHER_SECRET)}
        replies = {name: self.post_hook(hook_id, headers=dict(wrong))
                   for name, hook_id in (("unknown", "ghost"), ("stopped", "stopped"),
                                         ("bad-signature", "ci-failure"))}
        statuses = {name: reply[0] for name, reply in replies.items()}
        self.assertEqual({"unknown": 401, "stopped": 401, "bad-signature": 401}, statuses)
        self.assertEqual(1, len({reply[1] for reply in replies.values()}), replies)
        self.assertEqual("webhook_unauthorized", json.loads(replies["unknown"][1])["code"])
        # A disabled receiver is not hook-specific, so it keeps its own answer.
        dash.webhook_action({"action": "enable", "enabled": False}, path=self.path, now=NOW)
        status, raw, _ = self.post_hook("ghost", headers=dict(wrong))
        self.assertEqual((404, "webhook_disabled"), (status, json.loads(raw)["code"]))

    def test_a_timestamp_bound_hook_accepts_once_and_refuses_the_replay_with_401(self):
        self.install(require_timestamp=True)
        clock = [NOW]
        stamp = int(NOW.timestamp())
        signed = hmac.new(SECRET.encode(), f"{stamp}.{BODY}".encode(), hashlib.sha256).hexdigest()
        headers = {registry.SIGNATURE_HEADER: f"t={stamp},sha256={signed}"}
        with self.freeze(clock):
            first = self.post_hook("ci-failure", headers=dict(headers))
            clock[0] = NOW + timedelta(seconds=20)
            replay = self.post_hook("ci-failure", headers=dict(headers))
            replayed = dash.webhook_view(path=self.path, now=clock[0])["hooks"][0]
            body_only = self.post_hook("ci-failure", headers={
                registry.SIGNATURE_HEADER: sign(SECRET, timestamp=int(clock[0].timestamp()))})
        self.assertEqual(202, first[0], first[1])
        self.assertEqual(401, replay[0], replay[1])
        self.assertEqual(401, body_only[0], body_only[1])
        self.assertEqual("webhook_unauthorized", json.loads(replay[1])["code"])
        self.assertEqual(1, len(scheduler.read_inbox(self.inbox)))
        self.assertEqual("webhook_replayed", replayed["last_refused_code"])

    def test_a_signed_request_queues_the_task(self):
        self.install()
        clock = [NOW]
        with self.freeze(clock):
            status, raw, content_type = self.post_hook("ci-failure", headers={
                registry.SIGNATURE_HEADER: sign(SECRET, timestamp=NOW.timestamp())})
        self.assertEqual(202, status, raw)
        self.assertTrue(content_type.startswith(CHARSET), content_type)
        payload = json.loads(raw)
        self.assertTrue(payload["ok"], payload)
        self.assertEqual("accepted", payload["code"])
        self.assertIsInstance(payload["task_id"], str)
        self.assertNotIn(SECRET, raw)

        entries = scheduler.read_inbox(self.inbox)
        self.assertEqual(1, len(entries))
        task = entries[0]
        self.assertEqual(payload["task_id"], task["id"])
        self.assertEqual("webhook", task["source"])
        self.assertEqual("ci-failure", task["hook"])
        self.assertEqual(TASK, task["prompt"])
        self.assertEqual(NOW.replace(second=0, microsecond=0).isoformat(), task["slot"])

        row = dash.webhook_view(path=self.path, now=NOW)["hooks"][0]
        self.assertEqual(1, row["accepted"])
        self.assertEqual(NOW.isoformat(), row["last_used_at"])
        self.assertEqual(registry.REDACTED, row["secret"])

    def test_a_wrong_signature_is_401_and_queues_nothing(self):
        self.install()
        clock = [NOW]
        with self.freeze(clock):
            status, raw, _ = self.post_hook("ci-failure", headers={
                registry.SIGNATURE_HEADER: sign(OTHER_SECRET)})
        self.assertEqual(401, status, raw)
        self.assertEqual("webhook_unauthorized", json.loads(raw)["code"])
        self.assertFalse(self.inbox.exists())

    def test_a_stale_timestamp_is_401_and_queues_nothing(self):
        self.install()
        too_old = NOW.timestamp() - (registry.DEFAULT_TOLERANCE_SECONDS + 60)
        clock = [NOW]
        with self.freeze(clock):
            status, raw, _ = self.post_hook("ci-failure", headers={
                registry.SIGNATURE_HEADER: sign(SECRET, timestamp=too_old)})
        self.assertEqual(401, status, raw)
        self.assertEqual("webhook_unauthorized", json.loads(raw)["code"])
        self.assertFalse(self.inbox.exists())
        row = dash.webhook_view(path=self.path, now=NOW)["hooks"][0]
        self.assertEqual("webhook_stale", row["last_refused_code"])

    def test_an_origin_header_is_refused_even_when_signed(self):
        self.install()
        status, raw, _ = self.post_hook("ci-failure", origin="https://example.invalid")
        self.assertEqual(403, status, raw)
        self.assertEqual("origin_rejected", json.loads(raw)["error"])
        self.assertFalse(self.inbox.exists())

    def test_a_body_over_the_cap_is_refused(self):
        self.install()
        oversized = b"x" * (registry.MAX_BODY_BYTES + 1)
        status, raw, _ = self.post_hook("ci-failure", body=oversized)
        self.assertEqual(413, status, raw)
        self.assertEqual("webhook_too_large", json.loads(raw)["error"])
        self.assertFalse(self.inbox.exists())

    def test_the_hook_minute_returns_429_then_accepts_in_a_later_minute(self):
        self.install(max_requests_per_minute=2)
        clock = [NOW]
        with self.freeze(clock):
            first = self.post_hook("ci-failure")
            second = self.post_hook("ci-failure")
            third = self.post_hook("ci-failure")
            clock[0] = NOW + timedelta(seconds=registry.RATE_WINDOW_SECONDS + 1)
            fourth = self.post_hook("ci-failure")
        self.assertEqual([202, 202, 429, 202],
                         [status for status, _, _ in (first, second, third, fourth)])
        limited = json.loads(third[1])
        self.assertFalse(limited["ok"])
        self.assertEqual("webhook_rate_limited", limited["code"])
        self.assertNotIn(SECRET, third[1])
        self.assertTrue(json.loads(fourth[1])["ok"], fourth[1])
        self.assertEqual(3, len(scheduler.read_inbox(self.inbox)))
        row = dash.webhook_view(path=self.path, now=clock[0])["hooks"][0]
        self.assertEqual(3, row["accepted"])
        self.assertEqual(1, row["refused"])
        self.assertEqual("webhook_rate_limited", row["last_refused_code"])

    def test_every_refusal_is_json_and_never_echoes_the_secret(self):
        refusals = []

        def record(name, triple):
            refusals.append((name, triple))

        record("manifest_missing", self.post_hook("ci-failure"))
        self.install(enabled=False)
        record("webhook_disabled", self.post_hook("ci-failure"))
        self.assertTrue(dash.webhook_action({"action": "enable", "enabled": True},
                                            path=self.path, now=NOW)["enabled"])
        record("webhook_unknown_hook", self.post_hook("ghost"))
        record("webhook_unauthorized", self.post_hook(
            "ci-failure", headers={registry.SIGNATURE_HEADER: sign(OTHER_SECRET)}))
        too_old = NOW.timestamp() - (registry.DEFAULT_TOLERANCE_SECONDS + 60)
        with self.freeze([NOW]):
            record("webhook_stale", self.post_hook(
                "ci-failure", headers={registry.SIGNATURE_HEADER: sign(
                    SECRET, timestamp=too_old)}))
        record("origin_rejected", self.post_hook("ci-failure",
                                                 origin="https://example.invalid"))

        expected = {
            "manifest_missing": (404, "code", "manifest_missing"),
            "webhook_disabled": (404, "code", "webhook_disabled"),
            "webhook_unknown_hook": (401, "code", "webhook_unauthorized"),
            "webhook_unauthorized": (401, "code", "webhook_unauthorized"),
            "webhook_stale": (401, "code", "webhook_unauthorized"),
            "origin_rejected": (403, "error", "origin_rejected"),
        }
        for name, (status, raw, content_type) in refusals:
            with self.subTest(refusal=name):
                status_expected, key, code = expected[name]
                self.assertEqual(status_expected, status, raw)
                self.assertTrue(content_type.startswith(CHARSET), content_type)
                self.assertNotIn(SECRET, raw)
                self.assertNotIn(BODY, raw)
                payload = json.loads(raw)
                self.assertEqual(code, payload.get(key))
                if key == "code":
                    self.assertFalse(payload["ok"])
        self.assertFalse(self.inbox.exists())


if __name__ == "__main__":
    unittest.main()
