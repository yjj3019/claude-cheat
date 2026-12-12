# SPDX-License-Identifier: MIT
"""Native host arguments and CLI backend boundaries, without using real credentials."""
import base64
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import openrouterAdvisor as route


class LauncherArgumentsTests(unittest.TestCase):
    def test_original_sonnet_runs_directly_without_proxy_and_preserves_native_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "settings.json"
            config.write_text(json.dumps({"enabledPlugins": {"fixture": True}, "env": {"CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1"}}), encoding="utf-8")
            env = {"CLAUDE_CONFIG_DIR": directory, "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1"}
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(route.Path, "cwd", return_value=root), \
                 mock.patch.object(route.shutil, "which", return_value="fixture"), \
                 mock.patch.object(route.routeCli, "resolve_command", return_value=["fixture"]), \
                 mock.patch.object(route.routeCli, "probe_version", return_value={"ok": True, "version": "2.1.312"}), \
                 mock.patch.object(route, "prepare_blackbox_hook", return_value=None), \
                 mock.patch.object(route, "routed_session", side_effect=AssertionError("must not start proxy")), \
                 mock.patch.object(route.subprocess, "call", return_value=0) as called:
                self.assertEqual(route.launch("sonnet", cli_args=["--resume", "fixture"]), 0)
            self.assertEqual(called.call_args.args[0], ["fixture", "--model", "sonnet", "--advisor", "opus", "--resume", "fixture"])
            self.assertEqual(called.call_args.kwargs["env"], env)
            self.assertEqual(json.loads(config.read_text(encoding="utf-8"))["enabledPlugins"], {"fixture": True})

    def test_every_mode_resolves_the_cmd_shim_the_same_way(self):
        """Audit L10: resolution must not depend on whether native args were supplied."""
        auth = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "pro"}
        version = mock.Mock(stdout="2.1.312 (Claude Code)", returncode=0)
        def spawn(*_args, **_kwargs):
            process = mock.MagicMock()
            process.stdout.readline.return_value = '{"port":12345}\n'
            return process
        for provider, flags in (("local", {}), ("openrouter", {}), ("sonnet", {}),
                                ("local", {"local_only": True}), ("openrouter", {"openrouter_compat": True})):
            for native in ([], ["--resume", "fixture"]):
                if native and flags.get("local_only") and not flags.get("local_compat"):
                    continue  # LocalMode rejects native arguments by design.
                with self.subTest(provider=provider, flags=flags, native=native):
                    with tempfile.TemporaryDirectory() as directory, \
                         mock.patch.object(route, "ROOT", Path(directory)), \
                         mock.patch.object(route.Path, "cwd", return_value=Path(directory)), \
                         mock.patch.object(route.Path, "home", return_value=Path(directory)), \
                         mock.patch.dict(os.environ, {"SYSTEMROOT": os.environ.get("SYSTEMROOT") or os.environ.get("SystemRoot") or "C:\\Windows"}, clear=True), \
                         mock.patch.object(route.shutil, "which", return_value="fixture.cmd"), \
                         mock.patch.object(route.routeCli, "resolve_command",
                                           return_value=["node", "fixture.js"]) as resolved, \
                         mock.patch.object(route.routeCli, "probe_version", return_value={"ok": True, "version": "2.1.312"}), \
                         mock.patch.object(route.subprocess, "run", return_value=version), \
                         mock.patch.object(route, "run_owned", return_value=auth), \
                         mock.patch.object(route, "provider_config", return_value={"OPENROUTER_MODEL": "fixture/model"}), \
                         mock.patch.object(route, "dual_provider_setup", return_value=None), \
                         mock.patch.object(route, "check_connection", return_value=0), \
                         mock.patch.object(route, "prepare_blackbox_hook", return_value=None), \
                         mock.patch.object(route.subprocess, "Popen", side_effect=spawn), \
                         mock.patch.object(route, "run_cli", return_value=0) as ran:
                        self.assertEqual(route.launch(provider, cli_args=native, **flags), 0)
                    resolved.assert_called_once_with("fixture.cmd")
                    command = ran.call_args.args[0]
                    self.assertEqual(command[:2], ["node", "fixture.js"],
                                     "a .cmd shim must never be the executed program")
                    self.assertNotIn("fixture.cmd", command)

    def test_original_advisor_respects_explicit_choice_and_detects_versions(self):
        with mock.patch.object(route.routeCli, "probe_version", return_value={"ok": True, "version": "2.1.312"}) as probe:
            self.assertEqual(route.original_sonnet_advisor(["fixture"], {}, ["--advisor", "off"]), [])
            probe.assert_not_called()
            self.assertEqual(route.original_sonnet_advisor(["fixture"], {}, []), ["--advisor", "opus"])
        for result in ({"ok": False, "version": None}, {"ok": True, "version": "2.1.259"}):
            with self.subTest(result=result), mock.patch.object(route.routeCli, "probe_version", return_value=result):
                self.assertEqual(route.original_sonnet_advisor(["fixture"], {}, []), [])

    def test_original_sonnet_rejects_custom_routing_without_printing_values(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with mock.patch.object(route.Path, "cwd", return_value=root), mock.patch.object(route.Path, "home", return_value=root):
                for key in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_DEFAULT_SONNET_MODEL", "CLAUDE_CODE_USE_BEDROCK"):
                    with self.subTest(key=key), self.assertRaises(route.LauncherArgumentsError) as error:
                        route.validate_original_sonnet({key: "fixture-private"}, [])
                    self.assertNotIn("fixture-private", str(error.exception))
                for flag in ("--model=other", "--settings", "--setting-sources"):
                    with self.subTest(flag=flag), self.assertRaises(route.LauncherArgumentsError):
                        route.validate_original_sonnet({}, [flag])
                project = root / ".claude"
                project.mkdir()
                (project / "settings.local.json").write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "fixture-private"}}), encoding="utf-8")
                with self.assertRaisesRegex(route.LauncherArgumentsError, "settings_routing_conflict") as error:
                    route.validate_original_sonnet({}, [])
                self.assertNotIn("fixture-private", str(error.exception))

    def test_original_sonnet_unreadable_settings_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / ".claude"
            project.mkdir()
            (project / "settings.json").write_text("{broken", encoding="utf-8")
            with mock.patch.object(route.Path, "cwd", return_value=root), mock.patch.object(route.Path, "home", return_value=root):
                with self.assertRaisesRegex(route.LauncherArgumentsError, "settings_unreadable"):
                    route.validate_original_sonnet({}, [])

    def test_detailed_blackbox_hook_uses_exec_argv_and_session_nonce(self):
        import types
        recorder = mock.Mock()
        recorder.status.return_value = {"active": True, "mode": "detailed"}
        recorder.prepare_launch.return_value = "fixture-nonce"
        module = types.SimpleNamespace(Blackbox=mock.Mock(return_value=recorder))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "blackbox_hook.py").write_text("# fixture", encoding="utf-8")
            env = {"CLAUDE_CONFIG_DIR": directory}
            with mock.patch.object(route, "ROOT", root), mock.patch.dict(sys.modules, {"blackbox": module}):
                session, hooks = route.prepare_blackbox_hook(env, [])
                self.assertEqual(env["CLAUDE_CHEAT_BLACKBOX_TOKEN"], "fixture-nonce")
                self.assertEqual(recorder.prepare_launch.call_args.args, (session, root / "projects"))
                command = hooks["SessionStart"][0]["hooks"][0]
                self.assertEqual(command["command"], sys.executable)
                self.assertEqual(command["args"], [str(root / "blackbox_hook.py")])
                self.assertNotIn("fixture-nonce", json.dumps(hooks))
                recorder.prepare_launch.reset_mock()
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertIsNone(route.prepare_blackbox_hook(env, ["--resume", "existing"]))
                recorder.prepare_launch.assert_not_called()
                self.assertNotIn("CLAUDE_CHEAT_BLACKBOX_TOKEN", env)
                recorder.prepare_launch.side_effect = OSError("fixture-private")
                with contextlib.redirect_stderr(io.StringIO()) as error:
                    self.assertIsNone(route.prepare_blackbox_hook(env, []))
                self.assertNotIn("fixture-private", error.getvalue())
                self.assertNotIn("CLAUDE_CHEAT_BLACKBOX_TOKEN", env)

    def test_cli_detailed_blackbox_merges_hooks_and_existing_output_settings(self):
        env = {}
        hooks = {"SessionStart": [{"hooks": [{"type": "command", "command": "fixture", "args": []}]}]}
        with mock.patch.object(route.shutil, "which", return_value="fixture"), \
             mock.patch.object(route, "routed_session", return_value=contextlib.nullcontext(env)), \
             mock.patch.object(route, "prepare_blackbox_hook", return_value=("fixture-id", hooks)), \
             mock.patch.object(route.subprocess, "call", return_value=0) as called:
            self.assertEqual(route.launch("cli"), 0)
        command = called.call_args.args[0]
        self.assertEqual(command[command.index("--session-id") + 1], "fixture-id")
        settings = json.loads(command[command.index("--settings") + 1])
        self.assertEqual(settings["hooks"], hooks)
        self.assertEqual(settings["env"]["CLAUDE_CODE_MAX_OUTPUT_TOKENS"], "8192")

    def test_print_prompt_travels_on_stdin_not_in_argv(self):
        with tempfile.TemporaryDirectory() as directory:
            record = Path(directory) / "record.json"
            script = ("import json,sys;"
                      "open(sys.argv[1],'w',encoding='utf-8').write(json.dumps("
                      "{'argv':sys.argv[2:],'stdin':sys.stdin.read()}))")
            prompt = "private prompt marker 7319"
            code = route.run_cli([sys.executable, "-c", script, str(record)], dict(os.environ), prompt)
            self.assertEqual(code, 0)
            seen = json.loads(record.read_text(encoding="utf-8"))
            self.assertEqual(seen["stdin"], prompt)
            self.assertNotIn(prompt, seen["argv"])

    def test_utf8_encoding_preserves_argument_boundaries(self):
        values = ["--resume", "session id", "--plugin-dir", "C:\\fixture plugin\\", "--mcp-config",
                  json.dumps({"mcpServers": {"fixture": {"args": ["a b", 'quoted"']}}}), "", "??"]
        encoded = base64.b64encode(json.dumps(values, ensure_ascii=False).encode("utf-8")).decode("ascii")
        self.assertEqual(route.decode_claude_args(encoded), values)
        for invalid in ("%%%", base64.b64encode(b'{}').decode(), base64.b64encode(b'[1]').decode()):
            with self.subTest(invalid=invalid), self.assertRaises(route.LauncherArgumentsError):
                route.decode_claude_args(invalid)

    def test_conflicting_wrapper_modes_fail_before_startup(self):
        for values, kwargs in ((["--resume", "id"], {"local_only": True}),
                               (["--settings=private"], {"compat": True}),
                               (["--output-format", "json"], {"print_prompt": "OK"}),
                               (["auth", "status"], {"print_prompt": "OK"})):
            with self.subTest(values=values), self.assertRaises(route.LauncherArgumentsError):
                route.validate_claude_args(values, **kwargs)

    def test_management_bypasses_provider_auth_and_proxy(self):
        with mock.patch.object(route.shutil, "which", return_value="fixture.cmd"), \
             mock.patch.object(route.routeCli, "resolve_command", return_value=["node", "fixture.js"]), \
             mock.patch.object(route, "configured_provider", side_effect=AssertionError("provider not needed")), \
             mock.patch.object(route, "routed_session", side_effect=AssertionError("proxy not needed")), \
             mock.patch.object(route.subprocess, "call", return_value=0) as called:
            for args in (["mcp", "list"], ["attach", "session id"], ["logs", "session id"],
                         ["respawn", "session id"], ["stop", "session id"], ["kill", "session id"],
                         ["rm", "session id"], ["purge"], ["gateway", "--help"],
                         ["setup-token"], ["upgrade"]):
                with self.subTest(args=args):
                    self.assertEqual(route.launch(cli_args=args), 0)
                    self.assertEqual(called.call_args.args[0], ["node", "fixture.js"] + args)
                    self.assertEqual(called.call_args.kwargs["env"], dict(os.environ))

    def test_frontend_preferences_survive_ordinary_and_compat_only(self):
        preferences = {
            "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1", "CLAUDE_CODE_FORK_SUBAGENT": "0",
            "CLAUDE_CODE_FORWARD_SUBAGENT_TEXT": "1", "CLAUDE_CODE_ENABLE_TASKS": "0",
            "CLAUDE_CODE_ENABLE_TODO_TOOLS": "1", "CLAUDE_CODE_TASK_LIST_ID": "shared-task-list",
            "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "0", "CLAUDE_CODE_DISABLE_AGENT_VIEW": "0",
            "CLAUDE_CODE_DISABLE_MCP_TASK_BACKGROUND": "1", "CLAUDE_CODE_AUTO_CONNECT_IDE": "true",
            "CLAUDE_CODE_PLUGIN_CACHE_DIR": "C:/fixture cache", "CLAUDE_CODE_PLUGIN_DIRS": "C:/one;C:/two",
            "CLAUDE_CODE_PLUGIN_DIR_WATCH": "0", "CLAUDE_CODE_PLUGIN_SEED_DIR": "C:/seed",
            "CLAUDE_CODE_SYNC_PLUGIN_INSTALL": "1", "CLAUDE_CODE_SYNC_PLUGIN_INSTALL_TIMEOUT_MS": "25000",
            "CLAUDE_CODE_SYNC_SKILLS": "1", "CLAUDE_CODE_SYNC_SKILLS_INSTALL_TIMEOUT_MS": "12000",
            "CLAUDE_CODE_SYNC_SKILLS_WAIT_TIMEOUT_MS": "15000",
        }
        auth = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "pro"}
        modes = [("local", {}), ("openrouter", {}), ("cli", {}),
                 ("local", {"local_only": True, "local_compat": True}),
                 ("openrouter", {"openrouter_compat": True}), ("local", {"local_only": True})]
        for provider, flags in modes:
            for explicit in (False, True):
                with self.subTest(provider=provider, flags=flags, explicit=explicit):
                    proxy = mock.Mock()
                    proxy.stdout.readline.return_value = '{"port":12345}\n'
                    inherited = dict(preferences) if explicit else {}
                    inherited.update(ANTHROPIC_API_KEY="fixture-secret", CLAUDE_CODE_OAUTH_TOKEN="fixture-oauth",
                                     CLAUDE_CODE_USE_BEDROCK="1")
                    with tempfile.TemporaryDirectory() as directory, mock.patch.object(route, "ROOT", Path(directory)), \
                         mock.patch.object(route.Path, "home", return_value=Path(directory)), \
                         mock.patch.dict(os.environ, inherited, clear=True), \
                         mock.patch.object(route.shutil, "which", return_value="fixture"), \
                         mock.patch.object(route, "run_owned", return_value=auth), \
                         mock.patch.object(route, "dual_provider_setup", return_value=None), \
                         mock.patch.object(route, "check_connection", return_value=0), \
                         mock.patch.object(route.subprocess, "Popen", return_value=proxy) as spawn:
                        with route._routed_session(provider, _config={"OPENROUTER_MODEL": "fixture/model"}, **flags) as env:
                            restricted = flags.get("local_only") and not flags.get("local_compat")
                            for name, value in preferences.items():
                                if restricted and name == "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS":
                                    self.assertEqual(env[name], "1")
                                elif restricted and name == "CLAUDE_CODE_AUTO_CONNECT_IDE":
                                    self.assertEqual(env[name], "false")
                                elif explicit and not restricted:
                                    self.assertEqual(env[name], value)
                                else:
                                    self.assertNotIn(name, env)
                                self.assertNotIn(name, spawn.call_args.kwargs["env"])
                            self.assertNotIn("ANTHROPIC_API_KEY", env)
                            self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", env)
                            if flags:
                                self.assertNotIn("CLAUDE_CODE_USE_BEDROCK", env)

    def test_native_agent_plugin_and_mcp_arguments_reach_compat_child(self):
        args = ["--agent", "reviewer", "--plugin-dir", "C:/fixture plugins", "--mcp-config", "fixture-mcp.json"]
        env = {"ANTHROPIC_BASE_URL": "http://127.0.0.1:12345", "ANTHROPIC_AUTH_TOKEN": "fixture-nonce",
               "ANTHROPIC_CUSTOM_HEADERS": "X-Local-Route-Token: fixture-nonce"}
        for provider, flags in (("local", {"local_only": True, "local_compat": True}),
                                ("openrouter", {"openrouter_compat": True})):
            with self.subTest(provider=provider), contextlib.redirect_stdout(io.StringIO()), \
                 mock.patch.object(route.shutil, "which", return_value="fixture"), \
                 mock.patch.object(route.routeCli, "resolve_command", return_value=["fixture"]), \
                 mock.patch.object(route.subprocess, "run", return_value=mock.Mock(stdout="2.1.304")), \
                 mock.patch.object(route, "routed_session", return_value=contextlib.nullcontext(env)), \
                 mock.patch.object(route.subprocess, "call", return_value=0) as called:
                self.assertEqual(route.launch(provider, cli_args=args, **flags), 0)
                command = called.call_args.args[0]
                self.assertEqual(command[-len(args):], args)
                settings = json.loads(command[command.index("--settings") + 1])
                for key in ("disableAllHooks", "autoMemoryEnabled", "enabledPlugins"):
                    self.assertNotIn(key, settings)
                self.assertNotIn("--safe-mode", command)
                self.assertNotIn("--strict-mcp-config", command)

    def test_native_suffix_reaches_launcher_unchanged(self):
        values = ["--resume", "a b", "", '{"quoted":"value"}']
        with mock.patch.object(route, "launch", return_value=0) as launch:
            self.assertEqual(route.main(["--provider", "cli", "--"] + values), 0)
        self.assertEqual(launch.call_args.kwargs["cli_args"], values)

    def test_real_child_argv_preserves_spaces_empty_json_and_backslashes(self):
        values = ["--resume", "session id", "", '{"mcpServers":{"fixture":{"args":["a b"]}}}', "C:\\space here\\", "??"]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "argv.json"
            receiver = root / "receiver.py"
            receiver.write_text("import json,sys; from pathlib import Path; Path(sys.argv[1]).write_text(json.dumps(sys.argv[2:],ensure_ascii=False),encoding='utf-8')", encoding="utf-8")
            with mock.patch.object(route.shutil, "which", return_value="fixture.cmd"), \
                 mock.patch.object(route.routeCli, "resolve_command", return_value=[sys.executable, str(receiver), str(output)]), \
                 mock.patch.object(route, "prepare_blackbox_hook", return_value=None), \
                 mock.patch.object(route, "routed_session", return_value=contextlib.nullcontext(dict(os.environ))), \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(route.launch("openrouter", cli_args=values), 0)
            self.assertEqual(json.loads(output.read_text(encoding="utf-8")), ["--model", "sonnet"] + values)

    def test_cli_bridge_config_stays_out_of_frontend(self):
        values = {"SONNET_PROVIDER": "cli", "CLI_KIND": "codex", "CLI_MODEL": "requested", "CLI_BINARY": "", "CLI_TIMEOUT_S": "60"}
        backend = mock.Mock(protocol_model="cli/codex")
        with mock.patch.object(route, "provider_config", return_value=values), \
             mock.patch.object(route.cliBackend, "serve", return_value=contextlib.nullcontext((backend, "http://127.0.0.1:1234/v1/messages", "synthetic-bridge-token"))), \
             mock.patch.object(route, "_routed_session", return_value=contextlib.nullcontext({"front": "only"})) as front:
            with route.routed_session("cli") as env:
                self.assertEqual(env, {"front": "only"})
        config = front.call_args.kwargs["_config"]
        self.assertEqual(config["LOCAL_LLM_MODEL"], "cli/codex")
        self.assertEqual(config["LOCAL_LLM_API_KEY"], "synthetic-bridge-token")
        self.assertIs(front.call_args.kwargs["_backend"], backend)

    def test_cli_proxy_environment_separates_backend_and_frontend(self):
        config = {"SONNET_PROVIDER": "cli", "CLI_KIND": "codex", "CLI_MODEL": "requested", "CLI_BINARY": "", "CLI_TIMEOUT_S": "60",
                  "LOCAL_LLM_URL": "http://127.0.0.1:1234/v1/messages", "LOCAL_LLM_MODEL": "cli/codex", "LOCAL_LLM_API_KEY": "synthetic-bridge-token"}
        proxy = mock.Mock()
        proxy.stdout.readline.return_value = '{"port":12345}\n'
        auth = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "pro"}
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(route, "ROOT", Path(directory)), \
             mock.patch.dict(os.environ, {"USERPROFILE": directory, "CLI_KIND": "codex", "CLI_MODEL": "requested", "CLI_BINARY": "fixture", "CLI_TIMEOUT_S": "60"}, clear=True), \
             mock.patch.object(route.shutil, "which", return_value="fixture"), \
             mock.patch.object(route, "run_owned", return_value=auth), \
             mock.patch.object(route, "check_cli_backend", return_value=0), \
             mock.patch.object(route.subprocess, "Popen", return_value=proxy) as spawn:
            with route._routed_session("cli", _config=config, _backend=mock.Mock()) as front:
                for key in config:
                    self.assertNotIn(key, front)
                self.assertNotIn("CLAUDE_CODE_DISABLE_ADVISOR_TOOL", front)
                self.assertEqual(front.get("CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS"), "1")
                self.assertNotIn("CLAUDE_CONFIG_DIR", front)
                self.assertEqual(spawn.call_args.kwargs["env"]["LOCAL_LLM_API_KEY"], "synthetic-bridge-token")
                self.assertEqual(spawn.call_args.kwargs["env"]["SONNET_PROVIDER"], "cli")
        proxy.terminate.assert_called_once()

    def test_cli_preserves_an_explicit_advisor_choice(self):
        # Requesting Advisor must not be silently rewritten or automatically enabled.
        for choice in ("off", "opus"):
            with self.subTest(choice=choice), mock.patch.object(route.shutil, "which", return_value="fixture"), \
                 mock.patch.object(route.routeCli, "resolve_command", return_value=["fixture"]), \
                 mock.patch.object(route, "prepare_blackbox_hook", return_value=None), \
                 mock.patch.object(route, "routed_session", return_value=contextlib.nullcontext({})), \
                 mock.patch.object(route, "run_cli", return_value=0) as run:
                self.assertEqual(route.launch("cli", cli_args=["--advisor", choice]), 0)
                self.assertEqual(run.call_args.args[0][-2:], ["--advisor", choice])

    def test_cli_saved_default_resolves_three_configured_services(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(route, "ROOT", Path(directory)), mock.patch.dict(os.environ, {}, clear=True):
            store = route.routeConfig.Store(Path(directory) / "openclaude.config.yaml")
            store.write_provider("openrouter", {"ANTHROPIC_AUTH_TOKEN": "sk-or-synthetic-key", "OPENROUTER_MODEL": "fixture/model"})
            store.write_provider("local", {"LOCAL_LLM_URL": "http://127.0.0.1:11434/v1/messages", "LOCAL_LLM_MODEL": "fixture/local"})
            store.write_provider("cli", {"CLI_KIND": "codex"})
            with self.assertRaises(route.ProviderChoiceError) as caught:
                route.configured_provider()
            self.assertEqual(caught.exception.providers, ["openrouter", "local", "cli"])
            store.write_provider("routing", {"ROUTE_DEFAULT_PROVIDER": "cli"})
            self.assertEqual(route.configured_provider(), "cli")
            self.assertEqual(route.provider_config("cli")["CLI_KIND"], "codex")

    def test_the_plan_login_check_accepts_pro_and_max_only(self):
        base = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"}
        for plan in ("pro", "max"):
            with self.subTest(plan=plan), mock.patch.object(route, "run_owned", return_value={**base, "subscriptionType": plan}):
                route._check_plan_login("synthetic-claude")
        for refused in ({**base, "subscriptionType": "free"}, base, {**base, "subscriptionType": "max", "loggedIn": False},
                        {**base, "subscriptionType": "max", "authMethod": "api_key"}):
            with self.subTest(refused=refused), mock.patch.object(route, "run_owned", return_value=refused):
                with self.assertRaises(route.PlanLoginError):
                    route._check_plan_login("synthetic-claude")

    def test_login_errors_are_actionable_and_sanitized(self):
        with mock.patch.object(route, "launch", side_effect=route.PlanLoginError()), contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(route.main(["--provider", "cli"]), 1)
        result = json.loads(stderr.getvalue().splitlines()[0])
        self.assertEqual(result["event"], "claude_login_required")
        self.assertEqual(result["command"], "claude auth login")
        self.assertIn("claude auth status", stderr.getvalue())
        self.assertIn("OpenClaude.ps1", stderr.getvalue())
        self.assertIn("로그인이 필요", stderr.getvalue())
    def test_keep_instance_exits_when_the_instance_handoff_is_cleared(self):
        # Missing instance directory: nothing to hold, return immediately.
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(route.keep_instance_alive(Path(directory), poll_seconds=0.05), 0)

    def test_keep_instance_holds_while_the_proxy_answers_then_releases(self):
        with tempfile.TemporaryDirectory() as directory:
            handoff = {"port": 12347, "nonce": "keep-token", "proxy_pid": 777, "mode": "ordinary"}
            (Path(directory) / "handoff.json").write_text(json.dumps(handoff), encoding="utf-8")
            with mock.patch.object(route, "port_open", return_value=True), \
                 mock.patch.object(route, "verify_owned_proxy", side_effect=[True, True, False]):
                self.assertEqual(route.keep_instance_alive(Path(directory), poll_seconds=0.05), 0)

    def test_keep_instance_reowns_the_handoff_so_the_dashboard_sweep_keeps_the_session(self):
        # A --bg launcher has already exited when the keeper takes over; without the
        # re-own write the dashboard dead-handoff sweep deletes the pointer and the
        # detached session would be released. The keeper must own it with its own pid.
        with tempfile.TemporaryDirectory() as directory:
            handoff = {"port": 12349, "nonce": "reown-token", "proxy_pid": 778, "provider": "openrouter",
                       "mode": "ordinary", "instance_id": "reown-instance"}
            (Path(directory) / "handoff.json").write_text(json.dumps(handoff), encoding="utf-8")
            with mock.patch.object(route, "port_open", return_value=False):
                self.assertEqual(route.keep_instance_alive(Path(directory), poll_seconds=0.05), 0)
            saved = json.loads((Path(directory) / "handoff.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["launcher_pid"], os.getpid(), "keeper must re-own the handoff with its own pid")
            self.assertEqual(saved["proxy_pid"], 778)
            self.assertEqual(saved["nonce"], "reown-token")

    def test_background_compat_detaches_only_on_frontend_success(self):
        states = []
        @contextlib.contextmanager
        def session(provider, *, _detach_if, **kwargs):
            self.assertTrue(kwargs["background"])
            try:
                yield {key: "fixture" for key in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_CUSTOM_HEADERS")}
            finally:
                states.append(_detach_if())
        for provider, mode in [("local", {"local_only": True, "local_compat": True}),
                               ("openrouter", {"openrouter_compat": True})]:
            with self.subTest(provider=provider), mock.patch.object(route.shutil, "which", return_value="fixture"), \
                    mock.patch.object(route, "version_banner", return_value=""), \
                    mock.patch.object(route, "local_cli_command",
                        side_effect=lambda *a, **kw: ["fixture", "--settings", '{"env":{}}', "--append-system-prompt", ""]), \
                    mock.patch.object(route, "routed_session", side_effect=session), \
                    mock.patch.object(route, "run_cli", side_effect=[9, OSError(), 0]):
                self.assertEqual(route.launch(provider, cli_args=["--bg"], **mode), 9)
                with self.assertRaises(route.LocalStartupError):
                    route.launch(provider, cli_args=["--bg"], **mode)
                self.assertEqual(route.launch(provider, cli_args=["--bg"], **mode), 0)
                self.assertEqual(states[-3:], [False, False, True])
        with self.assertRaises(route.LauncherArgumentsError):
            route.launch("local", cli_args=["--bg"], local_only=True)

    def test_bg_native_args_mark_the_session_background(self):
        # --bg marks the session so the launcher hands the proxy to a keeper instead of
        # terminating it; the launch call itself only probes, never questions anything.
        auth = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "pro"}
        with tempfile.TemporaryDirectory() as directory:
            proxy = mock.Mock()
            proxy.pid, proxy.stdout, proxy.stdin = 4242, mock.Mock(), mock.Mock()
            proxy.stdout.readline.return_value = '{"port": 12348}\n'
            with mock.patch.object(route, "configured_provider", return_value="openrouter"), \
                 mock.patch.object(route, "run_owned", return_value=auth), \
                 mock.patch.object(route.shutil, "which", return_value="claude"), \
                 mock.patch.object(route, "read_env", return_value={"ANTHROPIC_AUTH_TOKEN": "sk-or-test-placeholder", "OPENROUTER_MODEL": "fixture/model"}), \
                 mock.patch.object(route, "provider_config", return_value={"SONNET_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "sk-or-test-placeholder", "OPENROUTER_MODEL": "fixture/model"}), \
                 mock.patch.object(route, "check_connection", return_value=0), \
                 mock.patch.object(route.subprocess, "Popen", return_value=proxy) as spawn, \
                 mock.patch.object(route.subprocess, "call", return_value=0) as call, \
                 mock.patch.object(route, "verify_owned_proxy", return_value=True), \
                 mock.patch.object(route, "version_banner", return_value=""):
                self.assertEqual(route.launch("openrouter", cli_args=["x", "--bg"]), 0)
            self.assertGreaterEqual(call.call_count, 1)
            spawned = [a.args[0] for a in spawn.call_args_list][1:]
            self.assertTrue(any(a and str(a[1]).endswith("openrouterAdvisor.py") and "--keep-instance" in a for a in spawned),
                            "a --bg launch must hand the proxy to its --keep-instance keeper")
            self.assertEqual(call.call_args.args[0][0], "claude")


if __name__ == "__main__":
    unittest.main()
