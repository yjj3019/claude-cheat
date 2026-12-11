# SPDX-License-Identifier: MIT
"""Local metadata checks use disposable loopback HTTP and synthetic credentials only."""

import contextlib
import importlib.util
import io
import json
import os
import runpy
from pathlib import Path
import tempfile
import threading
import sys
import unittest
from unittest import mock
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import scheduler


SPEC = importlib.util.spec_from_file_location("local_config_route", Path(__file__).resolve().parents[1] / "openrouterAdvisor.py")
route = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(route)


class LocalTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        self.enterContext(mock.patch.object(route, "ROOT", self.root))
        self.enterContext(mock.patch.object(route, "check_connection", return_value=0))
        self.enterContext(mock.patch.dict(os.environ, {"SYSTEMROOT": os.environ.get("SYSTEMROOT") or os.environ.get("SystemRoot") or "C:\\Windows"}, clear=True))
        self.enterContext(mock.patch.object(route, "read_key", side_effect=AssertionError("OpenRouter key access")))
        self.enterContext(mock.patch.object(route, "run_owned", side_effect=AssertionError("Claude invocation")))
        self.guard = self.enterContext(mock.patch.object(route.localProcessTree, "ensure_windows_local_tree"))

    def configure(self, **values):
        os.environ.update({"LOCAL_LLM_MODEL": "synthetic-model", **values})


class LocalConfigTests(LocalTestCase):
    def test_default_loopback_and_file_environment_precedence(self):
        (self.root / ".env.local-llm").write_text("LOCAL_LLM_MODEL=file-model\nLOCAL_LLM_API_KEY=file-key\n", encoding="utf-8")
        config = route.provider_config("local")
        self.assertEqual(config["LOCAL_LLM_URL"], "http://127.0.0.1:11434/v1/messages")
        self.assertEqual(config["LOCAL_LLM_MODELS_URL"], "http://127.0.0.1:11434/v1/models")
        self.assertEqual(config["LOCAL_LLM_MODEL"], "file-model")
        self.configure(LOCAL_LLM_API_KEY="process-key")
        self.assertEqual(route.provider_config("local")["LOCAL_LLM_API_KEY"], "process-key")

    def test_unified_file_empty_values_fall_back_to_defaults_and_environment_still_wins(self):
        (self.root / "openclaude.config.yaml").write_text(
            'local:\n  url: ""\n  model: "yaml-model"\n  api_key: "yaml-key"\n  allow_remote: false\n'
            '  models_url: ""\n  http_url: ""\n', encoding="utf-8")
        config = route.provider_config("local")
        self.assertEqual(config["LOCAL_LLM_URL"], "http://127.0.0.1:11434/v1/messages")
        self.assertEqual(config["LOCAL_LLM_MODELS_URL"], "http://127.0.0.1:11434/v1/models")
        self.assertEqual((config["LOCAL_LLM_MODEL"], config["LOCAL_LLM_API_KEY"]), ("yaml-model", "yaml-key"))
        self.configure(LOCAL_LLM_API_KEY="process-key")
        self.assertEqual(route.provider_config("local")["LOCAL_LLM_API_KEY"], "process-key")

    def test_a_broken_unified_file_fails_local_closed_without_leaking_values(self):
        (self.root / "openclaude.config.yaml").write_text(
            'local:\n  model: "m"\n  api_key: "private-key-marker"\n  bogus: 1\n', encoding="utf-8")
        with self.assertRaises(ValueError) as caught:
            route.provider_config("local")
        self.assertNotIn("private-key-marker", str(caught.exception))

    def test_remote_https_requires_explicit_opt_in(self):
        self.configure(LOCAL_LLM_URL="https://llm.invalid/v1/messages")
        with self.assertRaises(ValueError):
            route.provider_config("local")
        os.environ["LOCAL_LLM_ALLOW_REMOTE"] = "true"
        self.assertEqual(route.provider_config("local")["LOCAL_LLM_ALLOW_REMOTE"], "true")
        os.environ["LOCAL_LLM_URL"] = "http://llm.invalid/v1/messages"
        with self.assertRaises(ValueError):
            route.provider_config("local")

    def test_invalid_endpoint_components(self):
        for url in ("http://127.0.0.1:bad/v1/messages", "http://user:pass@127.0.0.1/v1/messages",
                    "http://127.0.0.1:0/v1/messages", "http://@127.0.0.1/v1/messages",
                    " http://127.0.0.1/v1/messages", "http://127.0.0.1/v1/messages\n",
                    "http://127.0.0.1/\tv1/messages", "http://127.0.0.1/v1/mess ages",
                    "http://127.0.0.1/v1/messages?x=1", "http://127.0.0.1/v1/messages#fragment",
                    "http://127.0.0.1/other", "ftp://127.0.0.1/v1/messages",
                    "http://127.1/v1/messages", "http://127.0.0.1/a/../v1/messages",
                    "http://127.0.0.1/%2e%2e/v1/messages", "http://[0:0:0:0:0:0:0:1]/v1/messages"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                route.local_endpoint(url, False)

    def test_internal_http_exception_is_limited_to_approved_origin(self):
        url = "http://192.0.2.10:4000/v1/messages"
        self.configure(LOCAL_LLM_URL=url)
        with self.assertRaises(ValueError):
            route.provider_config("local")
        self.configure(LOCAL_LLM_HTTP_URL=url)
        config = route.provider_config("local")
        self.assertEqual(config["LOCAL_LLM_URL"], url)
        self.assertEqual(config["LOCAL_LLM_MODELS_URL"], "http://192.0.2.10:4000/v1/models")
        self.assertEqual(config["LOCAL_LLM_ALLOW_REMOTE"], "false")
        for invalid in (url.replace(".10", ".11"), url.replace(":4000", ":4001"),
                        url.replace(":4000", ""), url.replace("http://", "http://user:password@"),
                        url + "?q=1", url + "#fragment", url.replace("/v1/messages", "/other"),
                        url.replace("192.0.2.10", "0xc000020a"),
                        url.replace("/v1/messages", "/other/../v1/messages")):
            for allow_remote in (False, True):
                with self.subTest(url=invalid, allow_remote=allow_remote), self.assertRaises(ValueError):
                    route.local_endpoint(invalid, allow_remote, url)
        self.configure(LOCAL_LLM_MODELS_URL="http://192.0.2.11:4000/v1/models")
        with self.assertRaises(ValueError):
            route.provider_config("local")

    def test_http_pin_cannot_bypass_other_origins_or_https_opt_in(self):
        url = "http://192.0.2.10:4000/v1/messages"
        (self.root / ".env.local-llm").write_text(
            "LOCAL_LLM_MODEL=synthetic-model\nLOCAL_LLM_URL=" + url + "\nLOCAL_LLM_HTTP_URL=" + url + "\n")
        self.assertEqual(route.provider_config("local")["LOCAL_LLM_HTTP_URL"], url)
        self.configure(LOCAL_LLM_URL=url.replace(":4000", ":4001"))
        with self.assertRaises(ValueError):
            route.provider_config("local")
        https = "https://llm.invalid/v1/messages"
        self.configure(LOCAL_LLM_URL=https, LOCAL_LLM_HTTP_URL=https)
        with self.assertRaises(ValueError):
            route.provider_config("local")

    def test_key_control_characters_rejected(self):
        for key in ("synthetic\rheader", "synthetic\nheader", "synthetic\x7f"):
            self.configure(LOCAL_LLM_API_KEY=key)
            with self.subTest(key=repr(key)), self.assertRaisesRegex(ValueError, "value hidden"):
                route.provider_config("local")

    def test_metadata_url_same_origin_effective_port(self):
        self.configure(LOCAL_LLM_URL="http://127.0.0.1:80/v1/messages", LOCAL_LLM_MODELS_URL="http://127.0.0.1/custom")
        self.assertEqual(route.provider_config("local")["LOCAL_LLM_MODELS_URL"], "http://127.0.0.1/custom")
        for url in ("http://127.0.0.1:81/models", "https://127.0.0.1/models", "http://localhost/models",
                    "http://127.0.0.1:0/models", "http://@127.0.0.1/models", " http://127.0.0.1/models",
                    "http://127.0.0.1/mo dels", "http://127.0.0.1/models\n", "http://127.0.0.1/mo\tdels",
                    "http://user@127.0.0.1/models", "http://127.0.0.1/models?q=1", "http://127.0.0.1/models#x"):
            os.environ["LOCAL_LLM_MODELS_URL"] = url
            with self.subTest(url=url), self.assertRaises(ValueError):
                route.provider_config("local")
        self.configure(LOCAL_LLM_URL="https://llm.invalid/v1/messages", LOCAL_LLM_ALLOW_REMOTE="true",
                       LOCAL_LLM_MODELS_URL="https://llm.invalid:443/models")
        route.provider_config("local")


class LocalDiagnosticTests(LocalTestCase):
    def test_diagnostic_launches_only_node_with_isolated_provider_environment(self):
        self.configure(LOCAL_LLM_API_KEY="synthetic-local-key")
        os.environ.update({"ANTHROPIC_AUTH_TOKEN": "private-marker", "CLAUDE_CODE_OAUTH_TOKEN": "private-marker", "OPENROUTER_API_KEY": "private-marker"})
        with mock.patch.object(route.shutil, "which", return_value="synthetic-node") as which, mock.patch.object(route.subprocess, "call", return_value=0) as child:
            self.assertEqual(route.diagnose_local(), 0)
        which.assert_called_once_with("node")
        self.assertEqual(child.call_args.args[0], ["synthetic-node", str(self.root / "claudeRouteProxy.mjs"), "--diagnose-local"])
        self.assertNotIn("creationflags", child.call_args.kwargs)
        env = child.call_args.kwargs["env"]
        self.assertEqual(env["SONNET_PROVIDER"], "local")
        self.assertEqual(env["LOCAL_LLM_API_KEY"], "synthetic-local-key")
        for name in ("ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "OPENROUTER_API_KEY"):
            self.assertNotIn(name, env)

    def test_diagnostic_cli_rejects_conflicting_modes_before_network(self):
        for args in (["--diagnose-local"], ["--provider", "local", "--check-local", "--diagnose-local"]):
            result = route.subprocess.run([route.sys.executable, SPEC.origin, *args], capture_output=True,
                                          encoding="utf-8", errors="replace", timeout=10)
            self.assertEqual(result.returncode, 2)
            self.assertIn("--diagnose-local requires --provider local", result.stderr)


class LocalCliModeTests(LocalTestCase):
    def test_compat_command_restores_client_integrations_with_default_permissions(self):
        with mock.patch.object(route.subprocess, "run", return_value=mock.Mock(stdout="2.1.304")):
            command = route.local_cli_command("synthetic-cli", compat=True)
        for flag in ("--safe-mode", "--tools", "--disallowedTools", "--strict-mcp-config", "--mcp-config",
                     "--no-chrome", "--setting-sources", "--dangerously-skip-permissions"):
            self.assertNotIn(flag, command)
        self.assertEqual(command[command.index("--permission-mode") + 1], "default")
        self.assertEqual(command[command.index("--model") + 1], "sonnet")
        self.assertIn("--append-system-prompt", command)
        settings = json.loads(command[command.index("--settings") + 1])
        self.assertEqual(settings, {"apiKeyHelper": "", "env": {"CLAUDE_CODE_MAX_OUTPUT_TOKENS": "8192"}})

    def test_compat_environment_is_opt_in_preserves_preferences_and_keeps_credentials_private(self):
        self.configure(LOCAL_LLM_API_KEY="private-local-key")
        preferences = {"CLAUDE_CONFIG_DIR": str(self.root / "custom-config"), "CLAUDE_CODE_EFFORT_LEVEL": "high",
                       "MAX_THINKING_TOKENS": "2048", "CLAUDE_CODE_AUTOCOMPACT_PCT_OVERRIDE": "65"}
        os.environ.update(preferences)
        os.environ.update(ANTHROPIC_API_KEY="private-api-key", CLAUDE_CODE_OAUTH_TOKEN="private-oauth",
                          ANTHROPIC_DEFAULT_OPUS_MODEL="private-model", LOCAL_ROUTE_COMPAT="1")
        for compat in (False, True):
            with self.subTest(compat=compat):
                proxy = mock.Mock()
                proxy.stdout.readline.return_value = '{"port":12345}'
                with mock.patch.object(route.Path, "home", return_value=self.root), mock.patch.object(route.shutil, "which", return_value="synthetic-cli"), mock.patch.object(route.subprocess, "Popen", return_value=proxy) as spawn:
                    with route.routed_session("local", local_only=True, local_compat=compat) as env:
                        self.assertNotIn("LOCAL_ROUTE_COMPAT", env)
                        for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "LOCAL_LLM_API_KEY"):
                            self.assertNotIn(name, env)
                        self.assertNotEqual(env["ANTHROPIC_AUTH_TOKEN"], "private-api-key")
                        if compat:
                            for name, value in preferences.items():
                                self.assertEqual(env[name], value)
                            for name in ("CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS", "CLAUDE_CODE_DISABLE_ADVISOR_TOOL",
                                         "CLAUDE_CODE_AUTO_CONNECT_IDE", "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"):
                                self.assertNotIn(name, env)
                            for name, model in {
                                "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-5-5",
                                "ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-5-5",
                                "ANTHROPIC_DEFAULT_HAIKU_MODEL": "claude-haiku-5-5",
                                "ANTHROPIC_DEFAULT_FABLE_MODEL": "claude-fable-5-1",
                                "ANTHROPIC_SMALL_FAST_MODEL": "claude-haiku-5-5",
                                "CLAUDE_CODE_SUBAGENT_MODEL": "claude-sonnet-5-5",
                            }.items():
                                self.assertEqual(env[name], model)
                        else:
                            self.assertEqual(env["MAX_THINKING_TOKENS"], "0")
                        proxy_env = spawn.call_args.kwargs["env"]
                        self.assertEqual(proxy_env.get("LOCAL_ROUTE_COMPAT"), "1" if compat else None)
                        self.assertEqual(proxy_env["LOCAL_ROUTE_ONLY"], "1")
                        self.assertEqual(proxy_env["ROUTE_LOG_PATH"], str(self.root / ".route.log"))
                        self.assertEqual(proxy_env["ROUTE_METRICS_PATH"], str(self.root / ".proxy-metrics.json"))
                        self.assertEqual(proxy_env["LOCAL_LLM_API_KEY"], "private-local-key")
                        self.assertEqual(spawn.call_args.args[0][-1], "--parent-pipe")
                proxy.terminate.assert_called_once()
                proxy.stdin.close.assert_called_once()

    def test_stream_passthrough_reaches_a_local_proxy_only_when_requested(self):
        self.configure(LOCAL_LLM_API_KEY="private-local-key")
        for requested in (None, "1"):
            with self.subTest(requested=requested):
                proxy = mock.Mock()
                proxy.stdout.readline.return_value = '{"port":12345}'
                with mock.patch.dict(os.environ, {"ROUTE_STREAM_PASSTHROUGH": requested} if requested else {}), \
                        mock.patch.object(route.Path, "home", return_value=self.root), \
                        mock.patch.object(route.shutil, "which", return_value="synthetic-cli"), \
                        mock.patch.object(route.subprocess, "Popen", return_value=proxy) as spawn:
                    if requested is None:
                        os.environ.pop("ROUTE_STREAM_PASSTHROUGH", None)
                    with route.routed_session("local", local_only=True):
                        self.assertEqual(spawn.call_args.kwargs["env"].get("ROUTE_STREAM_PASSTHROUGH"), requested)
                        # -Stream also lets a local-only/compat session stream its replies.
                        self.assertEqual(spawn.call_args.kwargs["env"].get("ROUTE_LOCAL_STREAM"), requested)

    def context_window_env(self, compat, declared=None, user=None):
        values = {}
        if declared is not None:
            values["LOCAL_LLM_CONTEXT_WINDOW"] = declared
        if user is not None:
            values["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = user
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, values), mock.patch.object(route.subprocess, "run", return_value=mock.Mock(stdout="2.1.341")), \
                contextlib.redirect_stderr(stderr):
            command = route.local_cli_command("synthetic-cli", compat=compat)
        return json.loads(command[command.index("--settings") + 1])["env"], stderr.getvalue()

    @staticmethod
    def pinned_session_env():
        return {"ANTHROPIC_BASE_URL": "http://127.0.0.1:12345", "ANTHROPIC_AUTH_TOKEN": "synthetic-nonce",
                "ANTHROPIC_CUSTOM_HEADERS": "X-Local-Route-Token: synthetic-nonce",
                "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-5-5", "ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-5-5",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": "claude-haiku-5-5", "ANTHROPIC_DEFAULT_FABLE_MODEL": "claude-fable-5-1",
                "ANTHROPIC_SMALL_FAST_MODEL": "claude-haiku-5-5", "CLAUDE_CODE_SUBAGENT_MODEL": "claude-sonnet-5-5"}

    def launched_settings(self, saved=None, env=None, compat=False):
        """The --settings env of a launched Local-only session; the saved config lives in a temp root."""
        if saved is not None:
            (self.root / "openclaude.config.yaml").write_text(f'local:\n  context_window: "{saved}"\n', encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.dict(os.environ, env or {}), \
                mock.patch.object(route.shutil, "which", return_value="synthetic-cli"), \
                mock.patch.object(route.subprocess, "run", return_value=mock.Mock(stdout="2.1.341")), \
                mock.patch.object(route, "routed_session", return_value=contextlib.nullcontext(self.pinned_session_env())), \
                mock.patch.object(route.subprocess, "call", return_value=0) as child:
            self.assertEqual(route.launch("local", local_only=True, local_compat=compat), 0)
        command = child.call_args.args[0]
        return json.loads(command[command.index("--settings") + 1])["env"]

    def test_a_saved_window_reaches_the_launched_session(self):
        for compat in (False, True):
            with self.subTest(compat=compat):
                self.assertEqual(self.launched_settings(saved="128000", compat=compat)["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "128000")

    def test_the_environment_beats_the_saved_window_like_the_other_local_settings(self):
        env = self.launched_settings(saved="128000", env={"LOCAL_LLM_CONTEXT_WINDOW": "200000"})
        self.assertEqual(env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "200000")

    def test_a_users_window_wins_only_where_the_session_inherits_it(self):
        # Compatibility sessions keep the user's CLAUDE_CODE_* choice, so theirs applies and ours is not sent.
        self.assertNotIn("CLAUDE_CODE_AUTO_COMPACT_WINDOW", self.launched_settings(
            saved="128000", env={"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "150000"}, compat=True))
        # Local-only sessions strip every CLAUDE_CODE_* variable, so the saved window is the only one that can apply.
        self.assertEqual(self.launched_settings(saved="128000", env={"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "150000"})
                         ["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "128000")

    def test_without_saved_settings_the_launch_adds_nothing(self):
        self.assertNotIn("CLAUDE_CODE_AUTO_COMPACT_WINDOW", self.launched_settings())

    def test_a_declared_context_window_sets_the_compaction_window_for_local_sessions(self):
        for compat in (False, True):
            with self.subTest(compat=compat):
                env, _ = self.context_window_env(compat, declared="128000")
                self.assertEqual(env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "128000")
                self.assertEqual(env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"], "8192")

    def test_without_a_declaration_nothing_is_added(self):
        env, _ = self.context_window_env(False)
        self.assertNotIn("CLAUDE_CODE_AUTO_COMPACT_WINDOW", env)

    def test_the_users_own_compaction_window_wins_where_it_is_inherited(self):
        env, _ = self.context_window_env(True, declared="128000", user="150000")
        self.assertNotIn("CLAUDE_CODE_AUTO_COMPACT_WINDOW", env)
        env, _ = self.context_window_env(False, declared="128000", user="150000")
        self.assertEqual(env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "128000", "a Local-only session never sees the user's variable")

    def test_a_window_below_the_client_floor_is_not_sent_and_says_why(self):
        env, note = self.context_window_env(False, declared="32768")
        self.assertNotIn("CLAUDE_CODE_AUTO_COMPACT_WINDOW", env)
        self.assertIn("80000", note)

    def test_an_invalid_declaration_is_ignored_without_blocking_the_session(self):
        for bad in ("abc", "0", "-5", "99999999999"):
            with self.subTest(bad=bad):
                env, note = self.context_window_env(False, declared=bad)
                self.assertNotIn("CLAUDE_CODE_AUTO_COMPACT_WINDOW", env)
                self.assertIn("LOCAL_LLM_CONTEXT_WINDOW", note)

    def test_compat_invalid_combinations_fail_before_startup(self):
        for args in (["--local-compat"], ["--provider", "local", "--local-compat", "--local-mode"],
                     ["--provider", "local", "--local-compat", "--check-local"],
                     ["--provider", "local", "--local-compat", "--diagnose-local"]):
            result = route.subprocess.run([route.sys.executable, SPEC.origin, *args], capture_output=True,
                                          encoding="utf-8", errors="replace", timeout=10)
            self.assertEqual(result.returncode, 2)
            self.assertIn("--local-compat requires --provider local", result.stderr)
        for provider, local_only in (("local", False), ("openrouter", True)):
            with self.assertRaises(ValueError):
                with route.routed_session(provider, local_only=local_only, local_compat=True):
                    self.fail("Invalid compatibility session started")
            with self.assertRaises(ValueError):
                route.launch(provider, local_only=local_only, local_compat=True)

    def test_compat_launch_uses_separate_opt_in_session(self):
        output = io.StringIO()
        pinned = {"ANTHROPIC_BASE_URL": "http://127.0.0.1:12345", "ANTHROPIC_AUTH_TOKEN": "synthetic-nonce",
                  "ANTHROPIC_CUSTOM_HEADERS": "X-Local-Route-Token: synthetic-nonce",
                  "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-5-5", "ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-5-5",
                  "ANTHROPIC_DEFAULT_HAIKU_MODEL": "claude-haiku-5-5", "ANTHROPIC_DEFAULT_FABLE_MODEL": "claude-fable-5-1",
                  "ANTHROPIC_SMALL_FAST_MODEL": "claude-haiku-5-5", "CLAUDE_CODE_SUBAGENT_MODEL": "claude-sonnet-5-5"}
        with contextlib.redirect_stdout(output), mock.patch.object(route.shutil, "which", return_value="synthetic-cli"), mock.patch.object(route.subprocess, "run", return_value=mock.Mock(stdout="2.1.304")), mock.patch.object(route, "routed_session", return_value=contextlib.nullcontext(pinned)) as session, mock.patch.object(route.subprocess, "call", return_value=0) as child:
            self.assertEqual(route.launch("local", local_only=True, local_compat=True), 0)
        session.assert_called_once_with("local", local_only=True, local_compat=True, background=False, debug=False)
        self.assertIn("compatibility mode", output.getvalue())
        self.assertIn("No Plan fallback", output.getvalue())
        command = child.call_args.args[0]
        settings = json.loads(command[command.index("--settings") + 1])
        # Simulate lower-priority saved settings.env trying to replace routing and credentials.
        saved_env = {name: "private-saved-override" for name in settings["env"]}
        effective = {**saved_env, **settings["env"]}
        for name, value in pinned.items():
            self.assertEqual(effective[name], value)
        for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "OPENROUTER_API_KEY",
                     "ANTHROPIC_MODEL", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
                     "CLAUDE_CODE_USE_FOUNDRY", "LOCAL_LLM_API_KEY", "LOCAL_LLM_URL"):
            self.assertEqual(effective[name], "")
        self.assertEqual(settings["apiKeyHelper"], "")
        self.assertEqual(effective[route.PRO_SESSION_GATE], "")
        self.assertEqual(effective["CLAUDE_CODE_MAX_OUTPUT_TOKENS"], "8192")
        self.assertNotIn("private-saved-override", json.dumps(settings))

    def test_local_mode_pins_route_against_saved_settings_env(self):
        pinned = {"ANTHROPIC_BASE_URL": "http://127.0.0.1:12345", "ANTHROPIC_AUTH_TOKEN": "synthetic-nonce",
                  "ANTHROPIC_CUSTOM_HEADERS": "X-Local-Route-Token: synthetic-nonce",
                  "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "MAX_THINKING_TOKENS": "0"}
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(route.shutil, "which", return_value="synthetic-cli"), mock.patch.object(route.subprocess, "run", return_value=mock.Mock(stdout="2.1.304")), mock.patch.object(route, "routed_session", return_value=contextlib.nullcontext(pinned)), mock.patch.object(route.subprocess, "call", return_value=0) as child:
            self.assertEqual(route.launch("local", local_only=True), 0)
        command = child.call_args.args[0]
        settings = json.loads(command[command.index("--settings") + 1])
        effective = {**{name: "private-saved-override" for name in settings["env"]}, **settings["env"]}
        for name, value in pinned.items():
            self.assertEqual(effective[name], value)
        for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", route.PRO_SESSION_GATE):
            self.assertEqual(effective[name], "")
        self.assertNotIn("ANTHROPIC_DEFAULT_SONNET_MODEL", settings["env"])

    def test_cmd_shim_triggers_warning_but_does_not_block(self):
        pinned = {"ANTHROPIC_BASE_URL": "http://127.0.0.1:12345", "ANTHROPIC_AUTH_TOKEN": "synthetic-nonce",
                  "ANTHROPIC_CUSTOM_HEADERS": "X-Local-Route-Token: synthetic-nonce"}
        for executable, warned in (("C:/tools/claude.cmd", True), ("C:/tools/claude.exe", False)):
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err), mock.patch.object(route.shutil, "which", return_value=executable), mock.patch.object(route.subprocess, "run", return_value=mock.Mock(stdout="2.1.304")), mock.patch.object(route, "routed_session", return_value=contextlib.nullcontext(pinned)), mock.patch.object(route.subprocess, "call", return_value=0):
                self.assertEqual(route.launch("local", local_only=True), 0)
            self.assertEqual(".cmd/.bat shim" in err.getvalue(), warned)

    def test_compat_retains_version_budget_and_cleanup_startup_guards(self):
        with mock.patch.object(route.subprocess, "run", return_value=mock.Mock(stdout="2.1.303")):
            with self.assertRaises(route.LocalStartupError) as result:
                route.local_cli_command("synthetic-cli", compat=True)
        self.assertEqual(result.exception.code, "local_cli_unsupported")
        os.environ["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = "2048"
        with mock.patch.object(route.subprocess, "run", return_value=mock.Mock(stdout="2.1.304")):
            command = route.local_cli_command("synthetic-cli", compat=True)
        settings = json.loads(command[command.index("--settings") + 1])
        self.assertEqual(settings["env"]["CLAUDE_CODE_MAX_OUTPUT_TOKENS"], "8192")
        self.guard.side_effect = RuntimeError("private-exception-marker")
        err = io.StringIO()
        with mock.patch.object(sys, "argv", [str(SPEC.origin), "--provider", "local", "--local-compat"]), \
             mock.patch("shutil.which", side_effect=AssertionError("No CLI before cleanup readiness")), \
             contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as result:
                runpy.run_path(str(SPEC.origin), run_name="__main__")
        self.assertEqual(result.exception.code, 1)
        self.assertEqual(json.loads(err.getvalue())["code"], "local_process_cleanup_failed")
        self.assertNotIn("private-exception-marker", err.getvalue())

    def test_cleanup_preparation_failure_stops_before_cli_and_hides_exception(self):
        self.guard.side_effect = RuntimeError("private-exception-marker")
        err = io.StringIO()
        with mock.patch.object(sys, "argv", [str(SPEC.origin), "--provider", "local", "--local-mode"]), \
             mock.patch("shutil.which", side_effect=AssertionError("No CLI before cleanup readiness")), \
             contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as result:
                runpy.run_path(str(SPEC.origin), run_name="__main__")
        self.assertEqual(result.exception.code, 1)
        diagnostic = json.loads(err.getvalue())
        self.assertEqual(diagnostic["code"], "local_process_cleanup_failed")
        self.assertNotIn("private-exception-marker", err.getvalue())

    def test_missing_cli_keeps_ordinary_errors_and_classifies_only_local_mode(self):
        with mock.patch.object(route.shutil, "which", return_value=None):
            with self.assertRaises(FileNotFoundError):
                with route.routed_session("local"):
                    self.fail("Missing CLI must fail before session")
            with self.assertRaises(route.LocalStartupError) as result:
                with route.routed_session("local", local_only=True):
                    self.fail("Missing CLI must fail before Local session")
            self.assertEqual(result.exception.code, "local_cli_not_found")

    def test_local_mode_preserves_only_proxy_credentials_and_never_queries_plan_auth(self):
        self.configure(LOCAL_LLM_API_KEY="private-local-key")
        os.environ.update({"ANTHROPIC_AUTH_TOKEN": "private-plan-key", "ANTHROPIC_API_KEY": "private-api-key",
                           "CLAUDE_CODE_OAUTH_TOKEN": "private-oauth", "OPENROUTER_API_KEY": "private-openrouter"})
        proxy = mock.Mock()
        proxy.stdout.readline.return_value = '{"port":12345}\n'
        with mock.patch.object(route.Path, "home", return_value=self.root), mock.patch.object(route.shutil, "which", return_value="synthetic-cli"), mock.patch.object(route.subprocess, "Popen", return_value=proxy) as start:
            with route.routed_session("local", local_only=True) as env:
                self.assertEqual(env["ANTHROPIC_BASE_URL"], "http://127.0.0.1:12345")
                self.assertNotEqual(env["ANTHROPIC_AUTH_TOKEN"], "private-plan-key")
                self.assertEqual(env["ANTHROPIC_CUSTOM_HEADERS"], "X-Local-Route-Token: " + env["ANTHROPIC_AUTH_TOKEN"])
                self.assertNotIn("CLAUDE_CONFIG_DIR", env)
                self.assertEqual(env["CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS"], "1")
                self.assertEqual(env["CLAUDE_CODE_DISABLE_ADVISOR_TOOL"], "1")
                self.assertEqual(env["CLAUDE_CODE_AUTO_CONNECT_IDE"], "false")
                self.assertEqual(env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"], "1")
                self.assertEqual(env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"], "1")
                for name in ("LOCAL_LLM_API_KEY", "LOCAL_LLM_URL", "LOCAL_LLM_HTTP_URL", "LOCAL_LLM_MODEL",
                             "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "OPENROUTER_API_KEY"):
                    self.assertNotIn(name, env)
                proxy_env = start.call_args.kwargs["env"]
                self.assertEqual(proxy_env["LOCAL_ROUTE_ONLY"], "1")
                self.assertEqual(proxy_env["LOCAL_LLM_API_KEY"], "private-local-key")
                self.assertNotIn("ANTHROPIC_API_KEY", proxy_env)
                self.assertNotIn("ANTHROPIC_AUTH_TOKEN", proxy_env)
        proxy.terminate.assert_called_once()

    def test_local_cli_command_isolates_customizations_without_hiding_file_tools_or_permission_rules(self):
        for version in ("2.1.304", "2.1.305"):
            with self.subTest(version=version), mock.patch.object(route.subprocess, "run", return_value=mock.Mock(stdout=version + " (Claude Code)")):
                command = route.local_cli_command("synthetic-cli")
                self.assertIn("--safe-mode", command)
                self.assertNotIn("--bare", command)
                self.assertEqual(command[command.index("--permission-mode") + 1], "default")
                self.assertNotIn("--dangerously-skip-permissions", command)
                self.assertNotIn("--allowedTools", command)
                self.assertNotIn("--setting-sources", command)
                self.assertEqual(command[command.index("--tools") + 1], "Bash,Read,Edit,Write,Glob,Grep")
                self.assertIn("--strict-mcp-config", command)
                self.assertEqual(json.loads(command[command.index("--mcp-config") + 1]), {"mcpServers": {}})
                self.assertEqual(command[command.index("--disallowedTools") + 1], "mcp__*")
                self.assertNotIn("--disable-slash-commands", command)  # Keep built-in /compact and /exit.
                self.assertIn("--no-chrome", command)
                settings = json.loads(command[command.index("--settings") + 1])
                self.assertTrue(settings["disableAllHooks"])
                self.assertFalse(settings["autoMemoryEnabled"])
                self.assertEqual(settings["apiKeyHelper"], "")
                self.assertNotIn("permissions", settings)
        for version in ("2.1.183", "2.1.286", "2.1.303", "invalid-version"):
            with self.subTest(version=version), mock.patch.object(route.subprocess, "run", return_value=mock.Mock(stdout=version)):
                with self.assertRaisesRegex(RuntimeError, "requires Claude Code 2.1.304 or later"):
                    route.local_cli_command("synthetic-cli")

    def test_local_workspace_context_uses_cwd_and_preserves_the_default_system_prompt(self):
        for workspace in (self.root / "separate-workspace", self.root / "한글 작업 공간" / "프로젝트 하위"):
            with self.subTest(workspace=workspace), mock.patch.object(route.Path, "cwd", return_value=workspace), \
                 mock.patch.dict(os.environ, {"PWD": str(self.root / "wrong-pwd"), "CLAUDE_CONFIG_DIR": str(self.root / "history")}), \
                 mock.patch.object(route.subprocess, "run", return_value=mock.Mock(stdout="2.1.304 (Claude Code)")):
                command = route.local_cli_command("synthetic-cli")
                self.assertNotIn("--system-prompt", command)
                self.assertNotIn("--system-prompt-file", command)
                self.assertIn("--append-system-prompt", command)
                prompt = command[command.index("--append-system-prompt") + 1]
                label = "Local session workspace directory (JSON string): "
                self.assertEqual(prompt.count(label), 1)
                line = next(line for line in prompt.splitlines() if line.startswith(label))
                self.assertEqual(json.loads(line[len(label):]), str(workspace))
                self.assertNotIn(json.dumps(str(self.root / "wrong-pwd")), prompt)
                self.assertNotIn(json.dumps(str(self.root / "history")), prompt)

    def test_unsupported_local_cli_is_rejected_before_starting_proxy_or_session(self):
        with mock.patch.object(route.shutil, "which", return_value="synthetic-cli"), mock.patch.object(route.subprocess, "run", return_value=mock.Mock(stdout="2.1.303 (Claude Code)")), mock.patch.object(route, "routed_session") as session, mock.patch.object(route.subprocess, "call") as child:
            with self.assertRaisesRegex(RuntimeError, "requires Claude Code 2.1.304 or later"):
                route.launch("local", local_only=True)
        session.assert_not_called()
        child.assert_not_called()

    def test_local_output_budget_is_applied_before_cli_context_calculation(self):
        for requested, expected in ((None, "8192"), ("", "8192"), ("2048", "8192"),
                                    ("8192", "8192"), ("16384", "16384"), ("32_768", "32768"), ("3.2e4", "32000")):
            with self.subTest(requested=requested), mock.patch.dict(os.environ, {"SYSTEMROOT": os.environ.get("SYSTEMROOT") or os.environ.get("SystemRoot") or "C:\\Windows"}, clear=True), mock.patch.object(route.subprocess, "run", return_value=mock.Mock(stdout="2.1.304 (Claude Code)")):
                if requested is not None:
                    os.environ["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = requested
                command = route.local_cli_command("synthetic-cli")
                settings = json.loads(command[command.index("--settings") + 1])
                self.assertEqual(settings["env"]["CLAUDE_CODE_MAX_OUTPUT_TOKENS"], expected)
                self.assertFalse(settings["alwaysThinkingEnabled"])
                self.assertEqual(os.environ.get("CLAUDE_CODE_MAX_OUTPUT_TOKENS"), requested)

    def test_local_output_budget_rejects_invalid_values(self):
        for value in ("invalid", "0", "-1", "1.5", "nan", "inf", "1e999"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"CLAUDE_CODE_MAX_OUTPUT_TOKENS": value}), mock.patch.object(route.subprocess, "run", return_value=mock.Mock(stdout="2.1.304 (Claude Code)")):
                with self.assertRaisesRegex(route.LocalStartupError, "Local output budget must be a positive integer"):
                    route.local_cli_command("synthetic-cli")

    def test_local_startup_failures_report_fixed_codes_without_environment_or_exception_values(self):
        for label, version, which, config_error, spawn_error, ready, expected in [
            ("missing CLI", "2.1.304", lambda _: None, None, None, "", "local_cli_not_found"),
            ("missing Node", "2.1.304", lambda n: "synthetic-cli" if n == "claude" else None, None, None, "", "local_node_not_found"),
            ("old CLI", "2.1.303", lambda _: "synthetic-cli", None, None, "", "local_cli_unsupported"),
            ("bad version", "private-exception-marker", lambda _: "synthetic-cli", None, None, "", "local_cli_unsupported"),
            ("bad config", "2.1.304", lambda _: "synthetic-cli", ValueError("private-exception-marker"), None, "", "local_configuration_invalid"),
            ("proxy spawn", "2.1.304", lambda _: "synthetic-cli", None, OSError("private-exception-marker"), "", "local_proxy_start_failed"),
            ("proxy EOF", "2.1.304", lambda _: "synthetic-cli", None, None, "", "local_proxy_start_failed"),
            ("proxy unreadable output", "2.1.304", lambda _: "synthetic-cli", None, None, UnicodeError("private-exception-marker"), "local_proxy_start_failed"),
            ("proxy invalid JSON", "2.1.304", lambda _: "synthetic-cli", None, None, "private-exception-marker", "local_proxy_start_failed"),
            ("proxy invalid port", "2.1.304", lambda _: "synthetic-cli", None, None, '{"port":0}', "local_proxy_start_failed"),
            ("CLI spawn", "2.1.304", lambda _: "synthetic-cli", None, None, '{"port":12345}', "local_cli_start_failed"),
        ]:
            with self.subTest(label=label):
                proxy = mock.Mock()
                if isinstance(ready, Exception):
                    proxy.stdout.readline.side_effect = ready
                else:
                    proxy.stdout.readline.return_value = ready
                out, err = io.StringIO(), io.StringIO()
                config = {"SONNET_PROVIDER": "local", "LOCAL_LLM_URL": "http://127.0.0.1:9/v1/messages",
                          "LOCAL_LLM_MODEL": "private-model-marker", "LOCAL_LLM_API_KEY": "private-key-marker"}
                is_file = Path.is_file
                # run_path exercises the actual CLI error handler, with every external action replaced.
                with mock.patch.object(sys, "argv", [str(SPEC.origin), "--provider", "local", "--local-mode"]), \
                     mock.patch("shutil.which", side_effect=which), \
                     mock.patch("subprocess.run", return_value=mock.Mock(stdout=version)), \
                     mock.patch("subprocess.Popen", side_effect=spawn_error, return_value=proxy), \
                     mock.patch("subprocess.call", side_effect=lambda args, **kwargs: 0 if args[-1] == "--check-connection" else (_ for _ in ()).throw(OSError("private-exception-marker"))), \
                     mock.patch.object(Path, "home", return_value=self.root), \
                     mock.patch.object(Path, "is_file", lambda p: False if p.name == ".env.local-llm" else is_file(p)), \
                     mock.patch.dict(os.environ, config), \
                     contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    # Invalid configuration is supplied by the existing boundary validator.
                    if config_error:
                        os.environ["LOCAL_LLM_URL"] = "private-exception-marker"
                    with self.assertRaises(SystemExit) as exit_result:
                        runpy.run_path(str(SPEC.origin), run_name="__main__")
                self.assertEqual(exit_result.exception.code, 1)
                diagnostics = [json.loads(line) for line in err.getvalue().splitlines()]
                diagnostic = diagnostics[-1]
                if label.startswith("proxy"):
                    self.assertEqual(diagnostics[0]["event"], "proxy_startup")
                    self.assertIn(diagnostics[0]["code"], {"spawn_failed", "invalid_ready"})
                self.assertEqual(diagnostic["event"], "openrouter_start_failed")
                self.assertEqual(diagnostic["kind"], "LocalStartupError")
                self.assertEqual(diagnostic["code"], expected)
                self.assertEqual(diagnostic["message"], route.LOCAL_STARTUP_MESSAGES[expected])
                for hidden in ("private-exception-marker", "private-key-marker", "private-model-marker", config["LOCAL_LLM_URL"]):
                    self.assertNotIn(hidden, out.getvalue() + err.getvalue())

    def test_local_version_check_errors_and_budget_have_safe_startup_codes(self):
        for failure in (OSError("private-marker"), route.subprocess.TimeoutExpired("private-marker", 10),
                        route.subprocess.CalledProcessError(1, "private-marker")):
            with self.subTest(failure=type(failure).__name__), mock.patch.object(route.subprocess, "run", side_effect=failure):
                with self.assertRaises(route.LocalStartupError) as result:
                    route.local_cli_command("synthetic-cli")
                self.assertEqual(result.exception.code, "local_cli_version_check_failed")
                self.assertNotIn("private-marker", str(result.exception))
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_MAX_OUTPUT_TOKENS": "private-marker"}), mock.patch.object(route.subprocess, "run", return_value=mock.Mock(stdout="2.1.304")):
            with self.assertRaises(route.LocalStartupError) as result:
                route.local_cli_command("synthetic-cli")
            self.assertEqual(result.exception.code, "local_output_budget_invalid")

    def test_local_parent_pipe_is_opt_in_and_closed_during_cleanup(self):
        self.configure()
        proxy = mock.Mock()
        proxy.stdout.readline.return_value = '{"port":12345}'
        with mock.patch.object(route.Path, "home", return_value=self.root), mock.patch.object(route.shutil, "which", return_value="synthetic-cli"), mock.patch.object(route.subprocess, "Popen", return_value=proxy) as spawn:
            with route.routed_session("local", local_only=True):
                self.assertEqual(spawn.call_args.args[0][-1], "--parent-pipe")
                self.assertEqual(spawn.call_args.kwargs["stdin"], route.subprocess.PIPE)
        proxy.stdin.close.assert_called_once()
        proxy.terminate.assert_called_once()

    def test_local_proxy_startup_deadline_cleans_up_without_exposing_output(self):
        self.configure()
        proxy = mock.Mock()
        proxy.stdout.readline.return_value = "private-output-marker"
        ready = mock.Mock()
        ready.get.side_effect = route.queue.Empty
        with mock.patch.object(route.Path, "home", return_value=self.root), mock.patch.object(route.shutil, "which", return_value="synthetic-cli"), mock.patch.object(route.subprocess, "Popen", return_value=proxy), mock.patch.object(route.queue, "Queue", return_value=ready):
            with self.assertRaises(route.LocalStartupError) as result:
                with route.routed_session("local", local_only=True):
                    self.fail("Unready proxy must not start CLI")
        self.assertEqual(result.exception.code, "local_proxy_start_failed")
        self.assertNotIn("private-output-marker", str(result.exception))
        ready.get.assert_called_once_with(timeout=15)
        proxy.terminate.assert_called_once()
        proxy.stdin.close.assert_called_once()

    def test_native_config_lookup_and_auth_probe_keep_unset_and_explicit_paths(self):
        self.configure()
        auth = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "pro"}
        for configured in (None, "", str(self.root / ".claude-openrouter"), str(self.root / "custom"), str(self.root / ".claude")):
            expected = None if not configured or configured == str(self.root / ".claude-openrouter") else configured
            with self.subTest(configured=configured):
                if configured is None: os.environ.pop("CLAUDE_CONFIG_DIR", None)
                else: os.environ["CLAUDE_CONFIG_DIR"] = configured
                proxy = mock.Mock()
                proxy.stdout.readline.return_value = '{"port":12345}\n'
                with mock.patch.object(route.Path, "home", return_value=self.root), mock.patch.object(route.shutil, "which", return_value="synthetic-cli"), mock.patch.object(route, "run_owned", return_value=auth) as probe, mock.patch.object(route.subprocess, "Popen", return_value=proxy):
                    with route.routed_session("local") as env:
                        self.assertEqual(env.get("CLAUDE_CONFIG_DIR"), expected)
                    self.assertEqual(probe.call_args.args[1].get("CLAUDE_CONFIG_DIR"), expected)

    def test_ordinary_local_default_budget_preserves_native_integrations(self):
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(route.shutil, "which", return_value="synthetic-cli"), mock.patch.object(route, "routed_session", return_value=contextlib.nullcontext({})), mock.patch.object(route.subprocess, "call", return_value=0) as child:
            self.assertEqual(route.launch("local"), 0)
        command = child.call_args.args[0]
        self.assertEqual(command[:4], ["synthetic-cli", "--model", "sonnet", "--settings"])
        self.assertEqual(json.loads(command[4]), {"env": {"CLAUDE_CODE_MAX_OUTPUT_TOKENS": "8192"}})
        for flag in ("--safe-mode", "--strict-mcp-config", "--disallowedTools", "--no-chrome"):
            self.assertNotIn(flag, command)

    def test_ordinary_launch_preserves_existing_output_budget(self):
        env = {"CLAUDE_CODE_MAX_OUTPUT_TOKENS": "2048"}
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(route.shutil, "which", return_value="synthetic-cli"), mock.patch.object(route, "routed_session", return_value=contextlib.nullcontext(env)) as session, mock.patch.object(route.subprocess, "call", return_value=0) as child:
            self.assertEqual(route.launch("local"), 0)
        session.assert_called_once_with("local", background=False, debug=False)
        command = child.call_args.args[0]
        self.assertEqual(command[:3], ["synthetic-cli", "--model", "sonnet"])
        self.assertEqual(json.loads(command[4]), {"env": {"CLAUDE_CODE_MAX_OUTPUT_TOKENS": "2048"}})
        self.assertEqual(child.call_args.kwargs["env"]["CLAUDE_CODE_MAX_OUTPUT_TOKENS"], "2048")

    def test_local_mode_cli_rejects_other_modes_before_network(self):
        for args in (["--local-mode"], ["--provider", "local", "--local-mode", "--check-local"],
                     ["--provider", "local", "--local-mode", "--diagnose-local"]):
            result = route.subprocess.run([route.sys.executable, SPEC.origin, *args], capture_output=True,
                                          encoding="utf-8", errors="replace", timeout=10)
            self.assertEqual(result.returncode, 2)
            self.assertIn("--local-mode requires --provider local", result.stderr)

    def test_local_mode_is_rejected_for_other_providers(self):
        with self.assertRaises(ValueError):
            with route.routed_session("openrouter", local_only=True):
                self.fail("Invalid Local mode entered")


@unittest.skipUnless(os.name == "nt", "Windows guardian startup contract")
class LocalProcessGuardTests(unittest.TestCase):
    def test_guardian_gets_only_parent_handle_and_os_environment_once(self):
        guard = route.localProcessTree
        kernel, process = mock.Mock(), mock.Mock()
        kernel.OpenProcess.return_value = 123
        process.stdout.readline.return_value = '{"ready":true}'
        process.poll.return_value = None
        env = {"SYSTEMROOT": "synthetic-system", "LOCAL_LLM_API_KEY": "private-key-marker", "LOCAL_LLM_URL": "private-url-marker", "ANTHROPIC_AUTH_TOKEN": "private-plan-marker"}
        with mock.patch.object(guard, "_guardian", None), mock.patch.object(guard, "_kernel", return_value=kernel), mock.patch.dict(os.environ, env, clear=True), mock.patch.object(guard.subprocess, "Popen", return_value=process) as spawn:
            guard.ensure_windows_local_tree()
            guard.ensure_windows_local_tree()
        spawn.assert_called_once()
        args, kwargs = spawn.call_args.args[0], spawn.call_args.kwargs
        self.assertEqual(kwargs["env"], {"SYSTEMROOT": "synthetic-system"})
        self.assertEqual(kwargs["startupinfo"].lpAttributeList, {"handle_list": [123]})
        self.assertTrue(kwargs["close_fds"])
        self.assertEqual(kwargs["creationflags"], route.subprocess.CREATE_NO_WINDOW)
        self.assertEqual(args[-1], "123")
        for hidden in ("private-key-marker", "private-url-marker", "private-plan-marker"):
            self.assertNotIn(hidden, repr(args) + repr(kwargs))
        kernel.CloseHandle.assert_called_once_with(123)
        process.wait.assert_not_called()
        process.terminate.assert_not_called()

    def test_bad_guardian_readiness_fails_without_terminating_guardian(self):
        guard = route.localProcessTree
        for message in ('', 'invalid', '{"ready":false}', '{"ready":1}', '{"ready":true,"extra":true}'):
            with self.subTest(message=message):
                kernel, process = mock.Mock(), mock.Mock()
                kernel.OpenProcess.return_value = 123
                process.stdout.readline.return_value = message
                with mock.patch.object(guard, "_guardian", None), mock.patch.object(guard, "_kernel", return_value=kernel), mock.patch.object(guard.subprocess, "Popen", return_value=process):
                    with self.assertRaisesRegex(RuntimeError, "Local process cleanup unavailable"):
                        guard.ensure_windows_local_tree()
                kernel.CloseHandle.assert_called_once_with(123)
                process.kill.assert_not_called()
                process.terminate.assert_not_called()
                self.assertEqual(process.stdout.close.call_count, 1,
                                 "a failed guardian must not leak its stdout pipe")

    def test_guardian_spawn_failure_closes_parent_handle(self):
        guard = route.localProcessTree
        kernel = mock.Mock()
        kernel.OpenProcess.return_value = 123
        with mock.patch.object(guard, "_guardian", None), mock.patch.object(guard, "_kernel", return_value=kernel), mock.patch.object(guard.subprocess, "Popen", side_effect=OSError("synthetic spawn failure")):
            with self.assertRaises(OSError):
                guard.ensure_windows_local_tree()
        kernel.CloseHandle.assert_called_once_with(123)

    def test_job_assignment_failure_reports_not_ready_and_closes_only_owned_handles(self):
        guard = route.localProcessTree
        kernel = mock.Mock()
        kernel.CreateJobObjectW.return_value = 456
        kernel.SetInformationJobObject.return_value = True
        kernel.AssignProcessToJobObject.return_value = False
        out = io.StringIO()
        with mock.patch.object(guard, "_kernel", return_value=kernel), contextlib.redirect_stdout(out):
            self.assertEqual(guard._watch(123), 1)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["ready"])
        self.assertEqual(payload["step"], "AssignProcessToJobObject")
        kernel.AssignProcessToJobObject.assert_called_once_with(456, 123)
        self.assertEqual(kernel.SetInformationJobObject.call_args.args[2]._obj.basic.flags, 0x2000)
        kernel.WaitForSingleObject.assert_not_called()
        self.assertEqual(kernel.CloseHandle.call_args_list, [mock.call(456), mock.call(123)])

    def test_missing_parent_handle_does_not_start_guardian(self):
        guard = route.localProcessTree
        kernel = mock.Mock()
        kernel.OpenProcess.return_value = 0
        with mock.patch.object(guard, "_guardian", None), mock.patch.object(guard, "_kernel", return_value=kernel), mock.patch.object(guard.subprocess, "Popen") as spawn:
            with self.assertRaises(OSError):
                guard.ensure_windows_local_tree()
        spawn.assert_not_called()


class ProcessTreeOwnershipTests(unittest.TestCase):
    """A pid captured at spawn can be reused; the job must not adopt a stranger."""

    @unittest.skipUnless(os.name == "nt", "Windows job-object contract")
    def test_job_attach_refuses_a_pid_whose_identity_changed(self):
        guard = route.localProcessTree
        kernel = mock.Mock()
        kernel.CreateJobObjectW.return_value = 456
        kernel.SetInformationJobObject.return_value = True
        kernel.AssignProcessToJobObject.return_value = True
        kernel.OpenProcess.return_value = 789
        with mock.patch.object(guard, "_kernel", return_value=kernel), \
             mock.patch.object(guard, "process_identity", return_value=(4321, 999)):
            self.assertIsNone(guard.create_job_for(4321, (4321, 111)))
        kernel.AssignProcessToJobObject.assert_not_called()
        closed = [call.args[0] for call in kernel.CloseHandle.call_args_list]
        self.assertIn(456, closed, "the unused job handle must be closed")
        self.assertIn(789, closed, "the process handle must be closed")

    @unittest.skipUnless(os.name == "nt", "Windows job-object contract")
    def test_job_attach_proceeds_when_the_identity_matches(self):
        guard = route.localProcessTree
        kernel = mock.Mock()
        kernel.CreateJobObjectW.return_value = 456
        kernel.SetInformationJobObject.return_value = True
        kernel.AssignProcessToJobObject.return_value = True
        kernel.OpenProcess.return_value = 789
        with mock.patch.object(guard, "_kernel", return_value=kernel), \
             mock.patch.object(guard, "process_identity", return_value=(4321, 111)):
            self.assertEqual(guard.create_job_for(4321, (4321, 111)), 456)
        kernel.AssignProcessToJobObject.assert_called_once()

    @unittest.skipUnless(os.name == "nt", "kernel32 is only resolved on Windows")
    def test_kernel_entry_points_are_resolved_once(self):
        guard = route.localProcessTree
        with mock.patch.object(guard, "_KERNEL", None):
            first = guard._kernel()
            second = guard._kernel()
        self.assertIs(first, second, "a long takeover must not re-resolve kernel32 every second")

    def test_keeper_ends_on_a_handoff_without_a_usable_port(self):
        with mock.patch.object(route, "_adopt_detached_handoff"), \
             mock.patch.object(route, "read_instance_handoff", return_value={"port": "not-a-port"}), \
             mock.patch.object(route, "port_open") as opened:
            self.assertEqual(route.keep_instance_alive(Path("unused-instance")), 0)
        opened.assert_not_called()

    def test_keeper_still_uses_a_valid_port(self):
        with mock.patch.object(route, "_adopt_detached_handoff"), \
             mock.patch.object(route, "read_instance_handoff",
                               side_effect=[{"port": 8787, "nonce": "n"}, None]), \
             mock.patch.object(route, "port_open", return_value=True) as opened, \
             mock.patch.object(route, "verify_owned_proxy", return_value=True):
            self.assertEqual(route.keep_instance_alive(Path("unused-instance"), poll_seconds=0), 0)
        opened.assert_called_once_with(8787)


class LocalMetadataTests(LocalTestCase):
    def setUp(self):
        super().setUp()
        self.requests = []
        self.payload = json.dumps({"data": [{"id": "synthetic-model"}, {"id": "private-name-marker"}]}).encode()
        self.status = 200
        self.location = None
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                owner.requests.append((self.command, self.path, dict(self.headers)))
                self.send_response(owner.status)
                self.send_header("Content-Type", "application/json")
                if owner.location:
                    self.send_header("Location", owner.location)
                self.end_headers()
                self.wfile.write(owner.payload)

            def do_POST(self):
                owner.requests.append((self.command, self.path, dict(self.headers)))
                self.send_error(405)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.configure(LOCAL_LLM_URL=self.base + "/v1/messages", LOCAL_LLM_API_KEY="synthetic-local-key")

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.assertFalse(self.thread.is_alive())

    def check(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = route.check_local()
        self.assertEqual(stdout.getvalue() + stderr.getvalue(), "")
        serialized = json.dumps(result)
        for hidden in ("synthetic-local-key", "private-name-marker", self.base, "sensitive-error-marker"):
            self.assertNotIn(hidden, serialized)
        self.assertIs(result["inference_checked"], False)
        return result

    def test_openai_metadata_uses_only_fresh_local_bearer_and_get(self):
        os.environ.update({"ANTHROPIC_AUTH_TOKEN": "stale-provider-marker", "OPENROUTER_API_KEY": "stale-router-marker"})
        self.assertEqual(self.check(), {"local_check": True, "inference_checked": False, "model_count": 2,
                                      "configured_model_found": True, "reason": "ready_metadata_only"})
        self.assertEqual(len(self.requests), 1)
        method, path, headers = self.requests[0]
        self.assertEqual((method, path), ("GET", "/v1/models"))
        self.assertEqual(headers["Authorization"], "Bearer synthetic-local-key")
        self.assertNotIn("stale-", json.dumps(headers))
        os.environ["LOCAL_LLM_API_KEY"] = ""
        self.check()
        self.assertNotIn("Authorization", self.requests[-1][2])

    def test_ollama_names_and_model_fields(self):
        for field in ("name", "model"):
            self.payload = json.dumps({"models": [{field: "synthetic-model"}]}).encode()
            with self.subTest(field=field):
                result = self.check()
                self.assertTrue(result["local_check"])
                self.assertEqual(result["model_count"], 1)

    def test_missing_and_not_found_model(self):
        for model, reason in (("", "model_not_configured"), ("absent-model", "model_not_found")):
            os.environ["LOCAL_LLM_MODEL"] = model
            with self.subTest(model=model):
                result = self.check()
                self.assertFalse(result["local_check"])
                self.assertFalse(result["configured_model_found"])
                self.assertEqual(result["reason"], reason)

    def test_malformed_oversized_and_invalid_schema(self):
        cases = [(b"{invalid", "invalid_configuration_or_response"),
                 (b" " * (1024 * 1024 + 1), "response_too_large")]
        cases += [(json.dumps(value).encode(), "invalid_model_list") for value in
                  ([], {}, {"data": {}}, {"data": ["x"]}, {"data": [{"id": 7}]}, {"models": [{"name": ""}]})]
        for payload, reason in cases:
            self.payload = payload
            with self.subTest(reason=reason, size=len(payload)):
                self.assertEqual(self.check()["reason"], reason)

    def test_redirect_rejected_without_contacting_target(self):
        self.status, self.location = 302, self.base + "/redirect-target"
        result = self.check()
        self.assertEqual((result["reason"], result["status"]), ("redirect_rejected", 302))
        self.assertEqual([item[1] for item in self.requests], ["/v1/models"])

    def test_http_401_does_not_expose_response_body(self):
        self.status, self.payload = 401, b"sensitive-error-marker"
        result = self.check()
        self.assertEqual((result["reason"], result["status"]), ("http_error", 401))

    def test_url_error_is_classified_and_open_has_five_second_socket_timeout(self):
        opener = mock.Mock()
        opener.open.side_effect = urllib.error.URLError("sensitive-error-marker " + self.base)
        with mock.patch.object(route.urllib.request, "build_opener", return_value=opener):
            self.assertEqual(self.check()["reason"], "connection_failed")
        self.assertEqual(opener.open.call_args.kwargs, {"timeout": 5})
        self.assertEqual(self.requests, [])

    def test_environment_proxy_is_explicitly_disabled(self):
        os.environ.update({"http_proxy": "http://127.0.0.1:1", "HTTP_PROXY": "http://127.0.0.1:1", "NO_PROXY": "", "no_proxy": ""})
        original = route.urllib.request.build_opener
        captured = []

        def build(*handlers):
            captured.extend(handlers)
            return original(*handlers)

        with mock.patch.object(route.urllib.request, "build_opener", side_effect=build):
            self.assertTrue(self.check()["local_check"])
        proxies = [handler for handler in captured if isinstance(handler, route.urllib.request.ProxyHandler)]
        self.assertEqual(len(proxies), 1)
        self.assertEqual(proxies[0].proxies, {})
        self.assertEqual(len(self.requests), 1)


class SessionMcpTest(unittest.TestCase):
    """A session receives connectors only after the user opts the manifest in."""

    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(self.temp) / "openclaude.mcp.json"
        self.fixture = Path(__file__).resolve().parent / "fixtures" / "mcp_echo_server.py"

    def store(self, *, apply_to_sessions=True, servers=None):
        document = {"version": 1, "apply_to_sessions": apply_to_sessions,
                    "servers": [self.server()] if servers is None else servers}
        self.path.write_text(json.dumps(document), encoding="utf-8")

    def server(self, **overrides):
        entry = {"name": "fixture", "command": sys.executable, "args": [str(self.fixture)],
                 "env": {"MCP_FIXTURE_MODE": "normal"}}
        entry.update(overrides)
        return entry

    def command(self):
        return ["claude", "--safe-mode", "--tools", "Bash,Read", "--disallowedTools", "mcp__*",
                "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}']

    def session_file(self):
        return Path(self.temp) / ".mcp-session.json"

    def apply(self):
        return route.apply_session_mcp(self.command(), path=self.path)

    def test_a_session_without_a_manifest_keeps_the_empty_configuration(self):
        self.assertEqual(self.apply(), self.command())
        self.assertFalse(self.session_file().exists())

    def test_the_opt_in_replaces_the_config_and_lifts_the_mcp_ban(self):
        self.store()
        command = self.apply()
        config_path = Path(command[command.index("--mcp-config") + 1])
        self.assertEqual(config_path.name, ".mcp-session.json")
        self.assertNotIn("--disallowedTools", command)
        stored = json.loads(config_path.read_text(encoding="utf-8"))
        entry = stored["mcpServers"]["fixture"]
        self.assertEqual(entry["command"], sys.executable)
        self.assertEqual(entry["args"], [str(self.fixture)])
        self.assertEqual(entry["env"]["MCP_FIXTURE_MODE"], "normal")

    def test_without_the_opt_in_nothing_changes(self):
        self.store(apply_to_sessions=False)
        self.assertEqual(self.apply(), self.command())
        self.assertFalse(self.session_file().exists())

    def test_a_disabled_connector_leaves_the_session_contained(self):
        self.store(servers=[self.server(enabled=False)])
        self.assertEqual(self.apply(), self.command())
        self.assertFalse(self.session_file().exists())

    def test_a_missing_executable_keeps_the_contained_command(self):
        self.store(servers=[self.server(command="no-such-command-xyz")])
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            command = self.apply()
        self.assertEqual(command, self.command())
        self.assertIn("command_not_found", stderr.getvalue())
        self.assertFalse(self.session_file().exists())

    def test_an_unreadable_manifest_never_stops_a_session(self):
        self.path.write_text("{not json", encoding="utf-8")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            command = self.apply()
        self.assertEqual(command, self.command())
        self.assertIn("manifest_invalid", stderr.getvalue())

    def test_compatibility_mode_has_no_mcp_flags_to_replace(self):
        self.store()
        command = ["claude", "--model", "sonnet", "--settings", "{}"]
        self.assertEqual(route.apply_session_mcp(command, path=self.path), command)
        self.assertFalse(self.session_file().exists())


class SessionSkillsTest(unittest.TestCase):
    """A session receives the skill index only after the user opts the manifest in."""

    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.project = Path(self.temp)
        self.path = self.project / "openclaude.skills.json"
        self.roots = [self.project / ".openclaude" / "skills"]

    def install(self, name="demo", description="Does a demo thing", body="Demo body.\n"):
        target = self.roots[0] / name
        target.mkdir(parents=True, exist_ok=True)
        (target / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {description}\n---\n{body}", encoding="utf-8")

    def store(self, *, apply_to_sessions=True, pinned=None):
        self.path.write_text(json.dumps({"version": 1, "apply_to_sessions": apply_to_sessions,
                                         "pinned": pinned or []}), encoding="utf-8")

    def command(self):
        return ["claude", "--safe-mode", "--append-system-prompt", "Workspace context."]

    def apply(self):
        return route.apply_session_skills(self.command(), path=self.path, roots=self.roots)

    def prompt(self, command):
        return command[command.index("--append-system-prompt") + 1]

    def test_without_a_manifest_the_prompt_is_unchanged(self):
        self.install()
        self.assertEqual(self.apply(), self.command())

    def test_without_the_opt_in_nothing_is_delivered(self):
        self.install()
        self.store(apply_to_sessions=False)
        self.assertEqual(self.apply(), self.command())

    def test_the_opt_in_appends_the_index_after_the_workspace_context(self):
        self.install()
        self.store()
        prompt = self.prompt(self.apply())
        self.assertTrue(prompt.startswith("Workspace context."))
        self.assertIn("- demo: Does a demo thing", prompt)

    def test_a_pinned_skill_adds_its_body_to_the_prompt(self):
        self.install(body="Pinned instructions.\n")
        self.store(pinned=["demo"])
        self.assertIn("Pinned instructions.", self.prompt(self.apply()))

    def test_a_session_without_the_prompt_flag_is_untouched(self):
        self.install()
        self.store()
        command = ["claude", "--safe-mode", "--model", "sonnet"]
        self.assertEqual(route.apply_session_skills(command, path=self.path, roots=self.roots),
                         command)

    def test_no_installed_skill_leaves_the_prompt_unchanged(self):
        self.store()
        self.assertEqual(self.apply(), self.command())

    def test_a_broken_manifest_never_stops_a_session(self):
        self.install()
        self.path.write_text("{not json", encoding="utf-8")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            command = self.apply()
        self.assertEqual(command, self.command())
        self.assertIn("manifest_invalid", stderr.getvalue())

    def test_a_broken_skill_file_does_not_stop_a_session(self):
        self.install()
        (self.roots[0] / "demo" / "SKILL.md").write_text("---\nnot a mapping\n---\n", encoding="utf-8")
        self.store()
        self.assertEqual(self.apply(), self.command())


class SessionTriggersTest(unittest.TestCase):
    """A session is handed the queued proactive tasks once, and only once."""

    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.project = Path(self.temp)
        self.path = self.project / "openclaude.triggers.json"
        self.inbox = self.project / ".openclaude-trigger-inbox.jsonl"

    def queue(self, count=1):
        entries = [{"id": f"run-{index}", "trigger": "nightly", "title": "Night run",
                    "prompt": f"Do task {index}.", "slot": f"2026-12-09T08:0{index}:00+09:00",
                    "created_at": 1.0, "delivered_at": None} for index in range(count)]
        scheduler.write_inbox(entries, self.inbox)
        return entries

    def command(self):
        return ["claude", "--safe-mode", "--append-system-prompt", "Workspace context."]

    def apply(self, command=None):
        return route.apply_session_triggers(command or self.command(), path=self.path)

    def test_without_a_queue_the_prompt_is_unchanged(self):
        self.assertEqual(self.apply(), self.command())

    def test_a_queued_task_is_appended_and_marked_delivered(self):
        self.queue()
        prompt = self.apply()[3]
        self.assertTrue(prompt.startswith("Workspace context."))
        self.assertIn("Proactive tasks", prompt)
        self.assertIn("[nightly] Night run: Do task 0.", prompt)
        self.assertTrue(scheduler.read_inbox(self.inbox)[0]["delivered_at"])

    def test_the_second_session_does_not_repeat_the_task(self):
        self.queue()
        self.apply()
        self.assertEqual(self.apply(), self.command())

    def test_several_queued_tasks_arrive_together(self):
        self.queue(2)
        prompt = self.apply()[3]
        self.assertIn("Do task 0.", prompt)
        self.assertIn("Do task 1.", prompt)

    def test_a_session_without_the_prompt_flag_is_untouched(self):
        self.queue()
        command = ["claude", "--safe-mode", "--model", "sonnet"]
        self.assertEqual(self.apply(command), command)
        self.assertFalse(scheduler.read_inbox(self.inbox)[0]["delivered_at"],
                         "a command that cannot carry the tasks must not consume them")

    def test_an_unreadable_inbox_never_stops_a_session(self):
        self.inbox.mkdir()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            command = self.apply()
        self.assertEqual(command, self.command())
        self.assertIn("Triggers skipped", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
