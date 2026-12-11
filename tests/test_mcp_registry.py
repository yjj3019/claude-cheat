# SPDX-License-Identifier: MIT
"""The connector manifest and the MCP stdio client.

A connector is a third-party program started by the dashboard, so these tests pin the
two things that matter beyond "it works": an invalid manifest is refused with a stable
code instead of starting something unexpected, and a server never sees the proxy's
credentials unless the manifest forwards them on purpose.
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import mcpRegistry as mcp  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "mcp_echo_server.py"


def fixture_entry(mode="normal", **overrides):
    entry = {"name": "fixture", "command": sys.executable, "args": [str(FIXTURE)],
             "env": {"MCP_FIXTURE_MODE": mode}, "timeout_s": 10}
    entry.update(overrides)
    return entry


def fixture_server(mode="normal", **overrides):
    return mcp.normalize_server(fixture_entry(mode=mode, **overrides))


class ManifestValidationTest(unittest.TestCase):
    def assert_code(self, code, entry, detail=None):
        with self.assertRaises(mcp.ManifestError) as caught:
            mcp.normalize_server(entry)
        self.assertEqual(caught.exception.code, code)
        if detail is not None:
            self.assertEqual(caught.exception.detail, detail)

    def test_a_valid_entry_is_normalized(self):
        server = mcp.normalize_server(fixture_entry())
        self.assertEqual(server["name"], "fixture")
        self.assertTrue(server["enabled"])
        self.assertEqual(server["env"], {"MCP_FIXTURE_MODE": "normal"})
        self.assertEqual(server["timeout_s"], 10.0)

    def test_defaults_are_applied(self):
        server = mcp.normalize_server({"name": "s1", "command": "node"})
        self.assertEqual(server["args"], [])
        self.assertEqual(server["env"], {})
        self.assertTrue(server["enabled"])
        self.assertEqual(server["description"], "")
        self.assertEqual(server["timeout_s"], mcp.DEFAULT_TIMEOUT_SECONDS)

    def test_unknown_keys_are_refused(self):
        # "enabeld" would be accepted and silently ignored by a lenient reader.
        self.assert_code("manifest_invalid", {"name": "s1", "command": "node", "enabeld": True},
                         "server.enabeld_unknown")
        self.assert_code("manifest_invalid", {"command": "node"}, "server.name")

    def test_names_are_lowercase_tokens(self):
        for name in ("Fixture", "fixture server", "", "-leading", "a" * 33, "with/slash", 5):
            with self.subTest(name=name):
                self.assert_code("manifest_invalid", {"name": name, "command": "node"})

    def test_command_must_be_a_short_control_free_string(self):
        for command in ("", "  ", "node\x00", "node\nx", "a" * (mcp.MAX_COMMAND + 1), 5):
            with self.subTest(command=command):
                self.assert_code("manifest_invalid", {"name": "s1", "command": command})

    def test_arguments_are_bounded(self):
        self.assert_code("manifest_invalid", {"name": "s1", "command": "node",
                                              "args": ["a" * (mcp.MAX_ARG_LENGTH + 1)]})
        self.assert_code("manifest_invalid", {"name": "s1", "command": "node",
                                              "args": ["a"] * (mcp.MAX_ARGS + 1)})
        self.assert_code("manifest_invalid", {"name": "s1", "command": "node",
                                              "args": ["a" * 4000] * 3})
        self.assert_code("manifest_invalid", {"name": "s1", "command": "node", "args": "a"})

    def test_environment_names_and_values_are_validated(self):
        self.assert_code("manifest_invalid", {"name": "s1", "command": "node", "env": {"1BAD": "x"}})
        self.assert_code("manifest_invalid", {"name": "s1", "command": "node", "env": {"K": 5}})
        self.assert_code("manifest_invalid", {"name": "s1", "command": "node",
                                              "env": {"K": "a" * (mcp.MAX_ENV_VALUE + 1)}})
        self.assert_code("manifest_invalid", {"name": "s1", "command": "node", "env": []})
        self.assert_code("manifest_invalid", {"name": "s1", "command": "node",
                                              "env": {"K": "pre${VAR}"}}, "env.K_placeholder")

    def test_a_whole_placeholder_is_kept_for_resolution(self):
        server = mcp.normalize_server({"name": "s1", "command": "node", "env": {"K": "${TOKEN}"}})
        self.assertEqual(server["env"], {"K": "${TOKEN}"})

    def test_enabled_is_boolean(self):
        self.assert_code("manifest_invalid", {"name": "s1", "command": "node", "enabled": "yes"})

    def test_timeout_is_a_bounded_number(self):
        for value in (0, 0.5, mcp.MAX_TIMEOUT_SECONDS + 1, "10", True):
            with self.subTest(value=value):
                self.assert_code("manifest_invalid", {"name": "s1", "command": "node", "timeout_s": value})
        self.assertEqual(mcp.normalize_server({"name": "s1", "command": "node", "timeout_s": 5})["timeout_s"], 5.0)

    def test_description_is_bounded(self):
        self.assert_code("manifest_invalid", {"name": "s1", "command": "node",
                                              "description": "d" * (mcp.MAX_DESCRIPTION + 1)})

    def test_duplicate_names_are_refused_case_insensitively(self):
        with self.assertRaises(mcp.ManifestError):
            mcp.normalize_servers([{"name": "a", "command": "node"}, {"name": "A", "command": "node"}])

    def test_normalize_does_not_alias_the_caller(self):
        entry = fixture_entry()
        server = mcp.normalize_server(entry)
        entry["args"].append("x")
        server["args"].append("y")
        self.assertNotIn("x", server["args"])
        self.assertNotIn("y", entry["args"])


class ManifestFileTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "openclaude.mcp.json"

    def tearDown(self):
        self.directory.cleanup()

    def test_a_missing_manifest_means_no_connectors(self):
        self.assertEqual(mcp.load_servers(self.path), [])

    def test_save_then_load_round_trips(self):
        saved = mcp.save_servers([fixture_entry()], self.path)
        self.assertEqual(saved, self.path)
        loaded = mcp.load_servers(self.path)
        self.assertEqual(loaded[0]["name"], "fixture")
        self.assertEqual(loaded[0]["env"], {"MCP_FIXTURE_MODE": "normal"})
        document = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(document["version"], mcp.MANIFEST_VERSION)
        self.assertEqual([server["name"] for server in document["servers"]], ["fixture"])

    def test_save_leaves_no_temporary_file_behind(self):
        mcp.save_servers([], self.path)
        mcp.save_servers([fixture_entry()], self.path)
        leftovers = [path.name for path in Path(self.directory.name).iterdir() if path.suffix == ".tmp"]
        self.assertEqual(leftovers, [])

    def test_a_saved_manifest_is_utf8_without_a_bom(self):
        mcp.save_servers([fixture_entry(description="한글 설명")], self.path)
        raw = self.path.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertIn("한글 설명".encode("utf-8"), raw)

    def test_a_bom_is_tolerated_when_reading(self):
        self.path.write_text(json.dumps({"version": 1, "servers": []}), encoding="utf-8-sig")
        self.assertEqual(mcp.load_servers(self.path), [])

    def test_an_invalid_document_is_refused_with_a_code(self):
        cases = {
            "json": b"{not json",
            "root": b"[]",
            "version": b'{"version": 2, "servers": []}',
            "servers": b'{"version": 1, "servers": {}}',
            "extra_unknown": b'{"version": 1, "servers": [], "extra": 1}',
        }
        for detail, raw in cases.items():
            with self.subTest(detail=detail):
                self.path.write_bytes(raw)
                with self.assertRaises(mcp.ManifestError) as caught:
                    mcp.load_servers(self.path)
                self.assertEqual(caught.exception.code, "manifest_invalid")
                self.assertEqual(caught.exception.detail, detail)

    def test_a_bool_version_is_not_version_one(self):
        self.path.write_bytes(b'{"version": true, "servers": []}')
        with self.assertRaises(mcp.ManifestError):
            mcp.load_servers(self.path)

    def test_non_utf8_is_refused(self):
        self.path.write_bytes(b'{"version": 1, "servers": ["\xff"]}')
        with self.assertRaises(mcp.ManifestError) as caught:
            mcp.load_servers(self.path)
        self.assertEqual(caught.exception.detail, "json")

    def test_an_oversized_manifest_is_refused_before_parsing(self):
        self.path.write_bytes(b"{" + b" " * (mcp.MAX_MANIFEST_BYTES + 1) + b"}")
        with self.assertRaises(mcp.ManifestError) as caught:
            mcp.load_servers(self.path)
        self.assertEqual(caught.exception.code, "manifest_too_large")

    def test_concurrent_edits_never_lose_a_server(self):
        mcp.save_servers([], self.path)
        failures = []

        def add(index):
            try:
                with mcp.exclusive(self.path):
                    servers = mcp.load_servers(self.path)
                    mcp.save_servers(mcp.add_server(servers, fixture_entry(name=f"server{index}")), self.path)
            except Exception as error:  # pragma: no cover - reported below
                failures.append(error)

        threads = [threading.Thread(target=add, args=(index,)) for index in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        self.assertEqual(failures, [])
        names = sorted(server["name"] for server in mcp.load_servers(self.path))
        self.assertEqual(names, ["server0", "server1", "server2", "server3"])

    def test_the_lock_is_exclusive_while_held(self):
        entered = threading.Event()

        def second():
            with mcp.exclusive(self.path):
                entered.set()

        with mcp.exclusive(self.path):
            thread = threading.Thread(target=second)
            thread.start()
            self.assertFalse(entered.wait(0.3), "the second writer entered while the lock was held")
        self.assertTrue(entered.wait(10))
        thread.join(10)


    def test_save_keeps_the_session_opt_in(self):
        self.path.write_text(json.dumps({"version": 1, "apply_to_sessions": True, "servers": []}),
                             encoding="utf-8")
        mcp.save_servers([fixture_entry()], self.path)
        document = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertTrue(document["apply_to_sessions"])
        self.assertTrue(mcp.load_document(self.path)["apply_to_sessions"])

    def test_apply_to_sessions_must_be_boolean(self):
        self.path.write_text(json.dumps({"version": 1, "apply_to_sessions": "yes", "servers": []}),
                             encoding="utf-8")
        with self.assertRaises(mcp.ManifestError) as caught:
            mcp.load_servers(self.path)
        self.assertEqual(caught.exception.code, "manifest_invalid")
        self.assertEqual(caught.exception.detail, "apply_to_sessions")

    def test_the_shipped_example_is_valid_and_off(self):
        document = mcp.load_document(ROOT / mcp.EXAMPLE_NAME)
        self.assertTrue(document["servers"])
        self.assertFalse(document["apply_to_sessions"], "shipping the example must not enable anything")
        self.assertFalse(any(server["enabled"] for server in document["servers"]))


class SessionConfigTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "openclaude.mcp.json"

    def store(self, *, apply_to_sessions=True, servers=None):
        mcp.save_document({"apply_to_sessions": apply_to_sessions,
                           "servers": [fixture_entry()] if servers is None else servers}, self.path)

    def test_a_missing_manifest_offers_nothing_to_a_session(self):
        self.assertEqual(mcp.session_servers(self.path), [])

    def test_servers_need_the_opt_in(self):
        self.store(apply_to_sessions=False)
        self.assertEqual(mcp.session_servers(self.path), [])
        self.store(apply_to_sessions=True)
        self.assertEqual([server["name"] for server in mcp.session_servers(self.path)], ["fixture"])

    def test_a_disabled_connector_is_not_handed_to_a_session(self):
        self.store(servers=[fixture_entry(enabled=False)])
        self.assertEqual(mcp.session_servers(self.path), [])

    def test_session_config_resolves_the_command_and_keeps_the_clean_environment(self):
        base = {"PATH": os.environ.get("PATH", ""), "SystemRoot": os.environ.get("SystemRoot", ""),
                "ANTHROPIC_AUTH_TOKEN": "sk-must-not-leak"}
        self.store()
        config = mcp.session_config(mcp.session_servers(self.path), base_env=base)
        entry = config["mcpServers"]["fixture"]
        self.assertEqual(entry["command"], sys.executable)
        self.assertEqual(entry["args"], [str(FIXTURE)])
        self.assertEqual(entry["env"]["MCP_FIXTURE_MODE"], "normal")
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", entry["env"])

    def test_write_session_config_is_atomic_and_private(self):
        self.store()
        target = mcp.write_session_config(mcp.session_servers(self.path), mcp.session_path(self.path))
        self.assertEqual(target.name, ".mcp-session.json")
        stored = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(list(stored["mcpServers"]), ["fixture"])
        leftovers = [path.name for path in Path(self.directory.name).iterdir() if path.suffix == ".tmp"]
        self.assertEqual(leftovers, [])

    def test_write_session_config_refuses_an_empty_list(self):
        with self.assertRaises(mcp.ManifestError) as caught:
            mcp.write_session_config([], Path(self.directory.name) / ".mcp-session.json")
        self.assertEqual(caught.exception.code, "no_servers")


class ServerListTest(unittest.TestCase):
    def test_add_update_remove_and_toggle(self):
        servers = mcp.add_server([], fixture_entry())
        self.assertEqual(len(servers), 1)
        with self.assertRaises(mcp.ManifestError) as caught:
            mcp.add_server(servers, fixture_entry())
        self.assertEqual(caught.exception.code, "server_exists")

        servers = mcp.set_enabled(servers, "fixture", False)
        self.assertFalse(servers[0]["enabled"])
        with self.assertRaises(mcp.ManifestError):
            mcp.set_enabled(servers, "fixture", "no")

        servers = mcp.update_server(servers, "fixture", fixture_entry(description="updated"))
        self.assertEqual(servers[0]["description"], "updated")
        self.assertFalse(servers[0]["enabled"], "an edit that omits enabled keeps the toggle")
        servers = mcp.update_server(servers, "fixture", fixture_entry(description="updated", enabled=True))
        self.assertTrue(servers[0]["enabled"])

        servers = mcp.remove_server(servers, "fixture")
        self.assertEqual(servers, [])
        for operation in (lambda: mcp.find_server(servers, "fixture"),
                          lambda: mcp.remove_server(servers, "fixture"),
                          lambda: mcp.set_enabled(servers, "fixture", True)):
            with self.assertRaises(mcp.ManifestError) as caught:
                operation()
            self.assertEqual(caught.exception.code, "server_not_found")

    def test_rename_to_an_existing_name_is_refused(self):
        servers = mcp.add_server(mcp.add_server([], fixture_entry()), fixture_entry(name="other"))
        with self.assertRaises(mcp.ManifestError) as caught:
            mcp.update_server(servers, "other", fixture_entry(name="fixture"))
        self.assertEqual(caught.exception.code, "server_exists")
        renamed = mcp.update_server(servers, "other", fixture_entry(name="renamed"))
        self.assertEqual([server["name"] for server in renamed], ["fixture", "renamed"])

    def test_the_server_cap_is_enforced(self):
        servers = [{"name": f"s{index}", "command": "node"} for index in range(mcp.MAX_SERVERS)]
        with self.assertRaises(mcp.ManifestError):
            mcp.add_server(servers, {"name": "extra", "command": "node"})


class SpawnTest(unittest.TestCase):
    def test_an_absolute_command_is_used_as_is(self):
        argv = mcp.resolve_command({"command": sys.executable, "args": ["-V"]})
        self.assertEqual(argv, [sys.executable, "-V"])

    def test_a_missing_absolute_command_is_reported(self):
        missing = str(Path(tempfile.gettempdir()) / "definitely-not-here-12345.exe")
        with self.assertRaises(mcp.ManifestError) as caught:
            mcp.resolve_command({"command": missing, "args": []})
        self.assertEqual(caught.exception.code, "command_not_found")

    def test_a_bare_name_is_resolved_through_path(self):
        argv = mcp.resolve_command({"command": "npx", "args": ["-y", "server"]},
                                   which=lambda name, path=None: r"C:\node\npx.cmd")
        self.assertEqual(argv[0], os.environ.get("COMSPEC") or "cmd.exe")
        self.assertEqual(argv[1:4], ["/d", "/s", "/c"])
        self.assertIn("npx.cmd", argv[4])
        self.assertIn("server", argv[4])

    def test_a_batch_argument_cmd_cannot_quote_is_refused(self):
        with self.assertRaises(mcp.ManifestError) as caught:
            mcp.resolve_command({"command": "npx", "args": ["a&calc"]},
                                which=lambda name, path=None: r"C:\node\npx.cmd")
        self.assertEqual(caught.exception.code, "command_quoting_unsupported")

    def test_an_unknown_bare_command_is_reported(self):
        with self.assertRaises(mcp.ManifestError) as caught:
            mcp.resolve_command({"command": "nope", "args": []}, which=lambda name, path=None: None)
        self.assertEqual(caught.exception.code, "command_not_found")

    def test_the_child_environment_excludes_the_proxy_credentials(self):
        base = {"PATH": r"C:\bin", "SystemRoot": r"C:\Windows", "TEMP": r"C:\Temp",
                "ANTHROPIC_AUTH_TOKEN": "sk-secret", "OPENROUTER_MODEL": "vendor/model",
                "GITHUB_TOKEN": "gh-secret"}
        clean = mcp.build_env({"env": {}}, base=base)
        self.assertEqual(sorted(clean), ["PATH", "SystemRoot", "TEMP"])

    def test_a_placeholder_forwards_one_variable_on_purpose(self):
        base = {"PATH": r"C:\bin", "GITHUB_TOKEN": "gh-secret"}
        clean = mcp.build_env({"env": {"TOKEN": "${GITHUB_TOKEN}", "LITERAL": "plain"}}, base=base)
        self.assertEqual(clean["TOKEN"], "gh-secret")
        self.assertEqual(clean["LITERAL"], "plain")

    def test_a_placeholder_for_an_unset_variable_fails_closed(self):
        with self.assertRaises(mcp.ManifestError) as caught:
            mcp.build_env({"env": {"TOKEN": "${NOT_SET_ANYWHERE}"}}, base={"PATH": "x"})
        self.assertEqual(caught.exception.code, "env_missing")

    def test_snapshot_hides_values_and_arguments(self):
        servers = [mcp.normalize_server(fixture_entry(description="described"))]
        entry = mcp.snapshot(servers)[0]
        self.assertEqual(entry["env_names"], ["MCP_FIXTURE_MODE"])
        self.assertEqual(entry["arg_count"], 1)
        self.assertNotIn("env", entry)
        self.assertNotIn("args", entry)
        self.assertTrue(entry["resolved"])

    def test_snapshot_marks_a_command_that_cannot_be_resolved(self):
        servers = [mcp.normalize_server({"name": "gone", "command": "no-such-command-xyz"})]
        entry = mcp.snapshot(servers)[0]
        self.assertFalse(entry["resolved"])
        self.assertEqual(entry["error"], "command_not_found")


@unittest.skipUnless(os.name == "nt", "cmd.exe batch shims exist only on Windows")
class BatchShimSpawnTest(unittest.TestCase):
    """A .cmd connector must run with its arguments intact, with or without spaces in its path."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def shim(self, *parts):
        folder = Path(self.directory.name, *parts)
        folder.mkdir(parents=True, exist_ok=True)
        script = folder / "fake.cmd"
        script.write_bytes(b'@echo off\r\n(echo [%~1]& echo [%~2]) > "%~dp0out.txt"\r\n')
        return script

    def spawn_through_client(self, script, args):
        server = mcp.normalize_server({"name": "shim", "command": str(script), "args": args})
        client = mcp.Client(server)
        client.start()
        try:
            client.process.wait(timeout=20)
        finally:
            client.close()
        out = script.parent / "out.txt"
        return out.read_text(encoding="utf-8").split() if out.exists() else None

    def test_a_path_with_spaces_runs_and_keeps_its_arguments(self):
        script = self.shim("Program Files", "nodejs")
        self.assertEqual(self.spawn_through_client(script, ["-y", "server"]), ["[-y]", "[server]"])

    def test_a_path_without_spaces_still_runs(self):
        script = self.shim("plain")
        self.assertEqual(self.spawn_through_client(script, ["-y", "server"]), ["[-y]", "[server]"])

    def test_an_argument_with_a_space_survives(self):
        script = self.shim("Program Files", "nodejs")
        out = self.spawn_through_client(script, ["a b", "c"])
        self.assertEqual(out, ["[a", "b]", "[c]"])

    def test_session_config_never_hands_a_quote_to_a_list_spawner(self):
        # Claude Code starts command/args itself; any list spawner escapes an embedded quote
        # as \", which cmd.exe cannot read. So no argument may carry one.
        for parts in (("plain",), ("Program Files", "nodejs")):
            script = self.shim(*parts)
            server = mcp.normalize_server({"name": "shim", "command": str(script), "args": ["-y", "server"]})
            entry = mcp.session_config([server], base_env=dict(os.environ))["mcpServers"].get("shim")
            if entry is None:
                continue  # skipped because the path cannot be spelled without a quote
            self.assertFalse(any('"' in part for part in entry["args"]), entry)
            subprocess.run([entry["command"], *entry["args"]], check=True, timeout=20,
                           env=entry["env"], creationflags=subprocess.CREATE_NO_WINDOW)
            self.assertEqual((script.parent / "out.txt").read_text().split(), ["[-y]", "[server]"])

    def test_unsafe_arguments_are_still_refused(self):
        script = self.shim("Program Files", "nodejs")
        with self.assertRaises(mcp.ManifestError) as caught:
            mcp.resolve_command({"command": str(script), "args": ["a&calc"]})
        self.assertEqual(caught.exception.code, "command_quoting_unsupported")


class ClientTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # One child answers the read-only tool tests: a Windows process start costs more
        # than the assertions, and the soak repeats this file ten times.
        cls.shared = mcp.Client(fixture_server(), timeout=20)
        cls.shared.start()
        cls.shared.initialize()

    @classmethod
    def tearDownClass(cls):
        cls.shared.close()

    def server(self, mode="normal", **overrides):
        return fixture_server(mode=mode, **overrides)

    def test_probe_lists_every_tool(self):
        result = mcp.probe(self.server())
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["protocol_version"], "2024-11-05")
        self.assertEqual(result["server"], {"name": "fixture", "version": "1.2.3"})
        self.assertEqual(len(result["tools"]), 7)
        self.assertEqual(result["tools"][0]["name"], "echo")
        self.assertTrue(result["tools"][0]["description"])

    def test_probe_follows_tool_pages(self):
        result = mcp.probe(self.server(mode="pages"))
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["tools"]), 7)

    def test_a_crashing_server_is_reported_not_raised(self):
        result = mcp.probe(self.server(mode="crash"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "mcp_exited")
        self.assertEqual(result["tools"], [])

    def test_garbage_on_stdout_is_a_protocol_error(self):
        result = mcp.probe(self.server(mode="garbage"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "mcp_protocol_error")

    def test_an_oversized_line_is_rejected(self):
        result = mcp.probe(self.server(mode="huge"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "mcp_output_too_large")

    def test_a_hanging_server_times_out(self):
        started = time.monotonic()
        result = mcp.probe(self.server(mode="hang"), timeout=3)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "mcp_timeout")
        self.assertLess(time.monotonic() - started, 20)

    def test_a_missing_command_never_spawns(self):
        result = mcp.probe(self.server(command="no-such-command-xyz"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "command_not_found")

    def test_call_tool_returns_text(self):
        result = self.shared.call_tool("echo", {"text": "안녕"})
        self.assertFalse(result["isError"])
        self.assertEqual(result["text"], "안녕")
        self.assertFalse(result["truncated"])

    def test_call_tool_requires_an_advertised_tool(self):
        with self.assertRaises(mcp.McpError) as caught:
            self.shared.call_tool("not-a-tool", {})
        self.assertEqual(caught.exception.code, "mcp_tool_not_found")

    def test_call_tool_reports_is_error(self):
        result = self.shared.call_tool("fail", {})
        self.assertTrue(result["isError"])
        self.assertEqual(result["text"], "it failed")

    def test_call_tool_truncates_a_huge_result(self):
        result = self.shared.call_tool("big", {})
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["text"]), mcp.MAX_RESULT_TEXT)

    def test_call_tool_answers_a_server_request(self):
        # The fixture sends a ping request before its result. A client that ignored it
        # would leave the server waiting, so the tool call itself is the assertion.
        result = self.shared.call_tool("ping_me", {})
        self.assertEqual(result["text"], "pinged")

    def test_a_tool_times_out(self):
        # The handshake gets the default budget; only the tool call is short. A timed-out
        # client is not reusable, so this one is never shared.
        with mcp.Client(self.server(), timeout=20) as client:
            client.initialize()
            with self.assertRaises(mcp.McpError) as caught:
                client.call_tool("slow", {"seconds": 20}, timeout=1)
        self.assertEqual(caught.exception.code, "mcp_timeout")

    def test_the_child_sees_only_the_clean_environment(self):
        base = dict(os.environ)
        base["ANTHROPIC_AUTH_TOKEN"] = "sk-must-not-leak"
        base["MCP_FORWARDED"] = "forwarded-value"
        server = self.server(env={"MCP_FIXTURE_MODE": "normal", "FORWARDED": "${MCP_FORWARDED}"})
        with mcp.Client(server, base_env=base) as client:
            client.initialize()
            names = client.call_tool("env", {})["text"].splitlines()
            forwarded = client.call_tool("read_env", {"name": "FORWARDED"})["text"]
            leaked = client.call_tool("read_env", {"name": "ANTHROPIC_AUTH_TOKEN"})["text"]
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", names)
        self.assertIn("FORWARDED", names)
        self.assertEqual(forwarded, "forwarded-value")
        self.assertEqual(leaked, "")

    def test_close_releases_the_child(self):
        client = mcp.Client(self.server())
        client.start()
        client.initialize()
        process = client.process
        client.close()
        self.assertIsNone(client.process)
        self.assertIsNotNone(process.poll())
        client.close()  # idempotent: a second close must not raise

    def test_arguments_must_be_an_object(self):
        with self.assertRaises(mcp.McpError) as caught:
            self.shared.call_tool("echo", ["not", "an", "object"])
        self.assertEqual(caught.exception.code, "mcp_arguments_invalid")

    def test_probe_cache_answers_the_second_call_without_a_child(self):
        mcp.clear_probe_cache()
        server = self.server()
        first = mcp.probe_cached(server)
        second = mcp.probe_cached(server)
        self.assertTrue(first["ok"], first)
        self.assertFalse(first["cached"])
        self.assertTrue(second["cached"])
        refreshed = mcp.probe_cached(server, refresh=True)
        self.assertFalse(refreshed["cached"])
        self.assertTrue(refreshed["ok"])


if __name__ == "__main__":
    unittest.main()
