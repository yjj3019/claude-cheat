# SPDX-License-Identifier: MIT
"""The dashboard side of MCP connectors: the page, its API and the action dispatcher.

The registry owns validation and the protocol; this surface owns what a browser can do
with them. The tests here run the dispatcher against a temporary manifest, so a local
``openclaude.mcp.json`` never affects the suite.
"""
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import mcpRegistry  # noqa: E402
import routeDashboard as dash  # noqa: E402

sys.path.insert(0, str(ROOT / "tests"))
from test_mcp_registry import fixture_entry, fixture_server  # noqa: E402


class ConnectorActionTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "openclaude.mcp.json"

    def action(self, payload):
        return dash.mcp_action(payload, path=self.path)

    def add_fixture(self, **overrides):
        return self.action({"action": "add", "entry": fixture_entry(**overrides)})

    def test_list_without_a_manifest_is_empty_not_an_error(self):
        result = self.action({"action": "list"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["servers"], [])
        self.assertFalse(result["apply_to_sessions"])
        self.assertEqual(result["manifest"], "openclaude.mcp.json")
        self.assertEqual(result["example"], "openclaude.mcp.example.json")

    def test_the_session_opt_in_is_persisted_and_needs_a_boolean(self):
        self.add_fixture()
        result = self.action({"action": "session", "enabled": True})
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["apply_to_sessions"])
        self.assertTrue(mcpRegistry.load_document(self.path)["apply_to_sessions"])
        self.assertTrue(self.action({"action": "list"})["apply_to_sessions"])
        refused = self.action({"action": "session", "enabled": "yes"})
        self.assertEqual(refused["error"], "manifest_invalid")
        self.assertEqual(refused["detail"], "apply_to_sessions")
        self.assertTrue(self.action({"action": "remove", "name": "fixture"})["apply_to_sessions"],
                        "removing a server must not reset the session opt-in")

    def test_add_then_list_hides_values_and_arguments(self):
        entry = fixture_entry(description="검사용", env={"MCP_FIXTURE_MODE": "normal", "TOKEN": "literal"})
        result = self.action({"action": "add", "entry": entry})
        self.assertTrue(result["ok"], result)
        server = result["servers"][0]
        self.assertEqual(server["name"], "fixture")
        self.assertEqual(server["env_names"], ["MCP_FIXTURE_MODE", "TOKEN"])
        self.assertEqual(server["arg_count"], 1)
        self.assertNotIn("literal", json.dumps(result))
        self.assertTrue(self.path.is_file())

    def test_add_refuses_a_duplicate_and_an_invalid_entry(self):
        self.add_fixture()
        self.assertEqual(self.add_fixture()["error"], "server_exists")
        self.assertEqual(self.action({"action": "add", "entry": {"name": "BAD", "command": "node"}})["error"],
                         "manifest_invalid")
        self.assertEqual(self.action({"action": "add"})["error"], "manifest_invalid")

    def test_toggle_disables_a_connector_and_blocks_calls(self):
        self.add_fixture()
        result = self.action({"action": "toggle", "name": "fixture", "enabled": False})
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["servers"][0]["enabled"])
        refused = self.action({"action": "call", "name": "fixture", "tool": "echo", "arguments": {}})
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["error"], "server_disabled")
        self.assertEqual(self.action({"action": "toggle", "name": "missing", "enabled": True})["error"],
                         "server_not_found")

    def test_probe_lists_tools_and_call_returns_text(self):
        self.add_fixture()
        probe = self.action({"action": "probe", "name": "fixture"})
        self.assertTrue(probe["ok"], probe)
        self.assertEqual(probe["probe"]["server"], {"name": "fixture", "version": "1.2.3"})
        self.assertIn("echo", [tool["name"] for tool in probe["probe"]["tools"]])
        call = self.action({"action": "call", "name": "fixture", "tool": "echo", "arguments": {"text": "hello"}})
        self.assertTrue(call["ok"], call)
        self.assertEqual(call["call"]["text"], "hello")
        self.assertFalse(call["call"]["isError"])

    def test_a_failed_call_reports_the_protocol_code(self):
        self.add_fixture()
        result = self.action({"action": "call", "name": "fixture", "tool": "nope", "arguments": {}})
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "mcp_tool_not_found")
        result = self.action({"action": "call", "name": "fixture", "tool": "echo", "arguments": [1, 2]})
        self.assertEqual(result["error"], "mcp_arguments_invalid")

    def test_update_keeps_arguments_and_environment_when_omitted(self):
        self.add_fixture()
        result = self.action({"action": "update", "name": "fixture",
                              "entry": {"name": "fixture", "command": sys.executable,
                                        "description": "바뀐 설명", "timeout_s": 20}})
        self.assertTrue(result["ok"], result)
        server = result["servers"][0]
        self.assertEqual(server["description"], "바뀐 설명")
        self.assertEqual(server["arg_count"], 1)
        self.assertEqual(server["env_names"], ["MCP_FIXTURE_MODE"])
        self.assertTrue(server["enabled"])
        self.assertTrue(self.path.is_file())
        self.assertEqual(mcpRegistry.load_servers(self.path)[0]["args"], [str(ROOT / "tests" / "fixtures" / "mcp_echo_server.py")])

    def test_remove_deletes_only_the_named_entry(self):
        self.add_fixture()
        self.action({"action": "add", "entry": fixture_entry(name="second")})
        result = self.action({"action": "remove", "name": "fixture"})
        self.assertTrue(result["ok"], result)
        self.assertEqual([server["name"] for server in result["servers"]], ["second"])
        self.assertEqual([server["name"] for server in mcpRegistry.load_servers(self.path)], ["second"])

    def test_an_unknown_action_is_refused(self):
        self.assertEqual(self.action({"action": "explode"})["error"], "unknown_action")
        self.assertEqual(self.action(["not", "a", "dict"])["error"], "invalid_payload")

    def test_a_broken_manifest_is_reported_with_its_code(self):
        self.path.write_text("{not json", encoding="utf-8")
        result = self.action({"action": "list"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "manifest_invalid")
        self.assertEqual(result["detail"], "json")
        self.assertEqual(self.add_fixture()["error"], "manifest_invalid")

    def test_probe_reports_a_missing_executable_without_spawning(self):
        self.add_fixture(command="no-such-command-xyz")
        result = self.action({"action": "probe", "name": "fixture"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["probe"]["error"], "command_not_found")

    def test_probe_reports_a_server_that_speaks_no_protocol(self):
        self.add_fixture(env={"MCP_FIXTURE_MODE": "crash"})
        result = self.action({"action": "probe", "name": "fixture"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["probe"]["error"], "mcp_exited")

    def test_the_probe_cache_is_used_but_refresh_bypasses_it(self):
        mcpRegistry.clear_probe_cache()
        servers = mcpRegistry.normalize_servers([fixture_entry()])
        with mock.patch.object(mcpRegistry, "load_servers", return_value=servers):
            first = self.action({"action": "probe", "name": "fixture"})
            second = self.action({"action": "probe", "name": "fixture"})
            refreshed = self.action({"action": "probe", "name": "fixture", "refresh": True})
        self.assertTrue(first["ok"], first)
        self.assertFalse(first["probe"]["cached"])
        self.assertTrue(second["probe"]["cached"])
        self.assertFalse(refreshed["probe"]["cached"])


class ConnectorPageTest(unittest.TestCase):
    def test_the_page_carries_its_own_script_and_navigation(self):
        page = dash.CONNECTORS_PAGE
        self.assertIn('id="connectors-title"', page)
        self.assertIn("loadConnectors", page)
        self.assertIn('href="/connectors" aria-current="page"', page)
        self.assertIn('id="connectors-apply"', page)
        self.assertIn("setSessionConnectors", page)
        self.assertNotIn("renderGrid", page)
        self.assertNotIn(dash.TOKEN, page)
        self.assertNotIn('id="blackbox-title"', page)

    def test_every_page_links_to_the_connector_page(self):
        for kind in ("dashboard", "settings", "usage", "blackbox"):
            with self.subTest(page=kind):
                self.assertIn('href="/connectors"', dash._page(kind))

    def test_the_page_posts_only_to_the_connector_api(self):
        script = dash.JS_CONNECTORS
        self.assertIn("/api/mcp", script)
        self.assertIn("x-dashboard-token", script)
        self.assertNotIn("/api/config", script)

    def serve(self):
        server = dash.DashboardServer(("127.0.0.1", 0), dash.Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{port}"

    def test_the_page_is_served_and_the_api_needs_the_token(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "openclaude.mcp.json"
            base = self.serve()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            page = opener.open(base + "/connectors", timeout=10).read().decode("utf-8")
            self.assertIn('id="connectors-title"', page)
            with self.assertRaises(urllib.error.HTTPError) as refused:
                opener.open(base + "/api/mcp", timeout=10)
            self.assertEqual(refused.exception.code, 403)
            refused.exception.close()
            with mock.patch.object(dash.mcpRegistry, "manifest_path", return_value=manifest):
                request = urllib.request.Request(base + "/api/mcp", headers={"x-dashboard-token": dash.TOKEN})
                with opener.open(request, timeout=10) as response:
                    payload = json.loads(response.read().decode("utf-8"))
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["servers"], [])

    def test_a_post_without_the_token_is_refused_before_any_work(self):
        base = self.serve()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        request = urllib.request.Request(
            base + "/api/mcp", method="POST",
            data=json.dumps({"action": "list"}).encode("utf-8"),
            headers={"content-type": "application/json"})
        with mock.patch.object(dash, "mcp_action") as action, \
                self.assertRaises(urllib.error.HTTPError) as refused:
            opener.open(request, timeout=10)
        self.assertEqual(refused.exception.code, 403)
        refused.exception.close()
        action.assert_not_called()


if __name__ == "__main__":
    unittest.main()
