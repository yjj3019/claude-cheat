# SPDX-License-Identifier: MIT
"""RouteYard is the product name; an OpenClaude installation keeps working unchanged."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import autopilot
import blackbox_hook
import brandNames
import launcherStartup
import mcpRegistry
import routeConfig
import runLedger
import scheduler
import skillRegistry
import triggerRegistry
import watchdog
import webhookRegistry

ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")


class DataFileNameTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_a_new_installation_uses_the_new_name(self):
        self.assertEqual(brandNames.data_path(self.root, "routeyard.config.yaml"),
                         self.root / "routeyard.config.yaml")

    def test_an_existing_old_file_stays_in_use_and_is_not_moved(self):
        old = self.root / "openclaude.config.yaml"
        old.write_text("kept", encoding="utf-8")
        self.assertEqual(brandNames.data_path(self.root, "routeyard.config.yaml"), old)
        self.assertEqual(old.read_text(encoding="utf-8"), "kept")
        self.assertFalse((self.root / "routeyard.config.yaml").exists())

    def test_the_new_file_wins_when_both_exist(self):
        (self.root / "openclaude.mcp.json").write_text("{}", encoding="utf-8")
        (self.root / "routeyard.mcp.json").write_text("{}", encoding="utf-8")
        self.assertEqual(brandNames.data_path(self.root, "routeyard.mcp.json"),
                         self.root / "routeyard.mcp.json")

    def test_every_registry_reads_an_old_manifest(self):
        for module, finder in ((mcpRegistry, mcpRegistry.manifest_path),
                               (skillRegistry, skillRegistry.manifest_path),
                               (triggerRegistry, triggerRegistry.manifest_path),
                               (webhookRegistry, webhookRegistry.manifest_path),
                               (autopilot, autopilot.policy_path)):
            name = getattr(module, "MANIFEST_NAME", None) or module.POLICY_NAME
            self.assertTrue(name.startswith("routeyard."), name)
            old = self.root / name.replace("routeyard", "openclaude")
            old.write_text("{}", encoding="utf-8")
            with self.subTest(name=name), patch.object(module, "ROOT", self.root):
                self.assertEqual(finder(None), old)

    def test_the_config_keeps_the_new_name(self):
        self.assertEqual(routeConfig.CONFIG_NAME, "routeyard.config.yaml")


class EnvironmentNameTests(unittest.TestCase):
    def test_the_old_variable_still_works_and_the_new_one_wins(self):
        self.assertEqual(brandNames.env({"OPENCLAUDE_SKILL_PATH": "old"}, "ROUTEYARD_SKILL_PATH"), "old")
        self.assertEqual(brandNames.env({"OPENCLAUDE_SKILL_PATH": "old", "ROUTEYARD_SKILL_PATH": "new"},
                                        "ROUTEYARD_SKILL_PATH"), "new")
        self.assertIsNone(brandNames.env({}, "ROUTEYARD_SKILL_PATH"))

    def test_either_name_arms_the_autopilot_and_the_new_one_can_disarm(self):
        self.assertTrue(autopilot.armed({"ROUTEYARD_AUTOPILOT": "1"}))
        self.assertTrue(autopilot.armed({"OPENCLAUDE_AUTOPILOT": "1"}))
        self.assertFalse(autopilot.armed({"ROUTEYARD_AUTOPILOT": "0", "OPENCLAUDE_AUTOPILOT": "1"}))

    def test_project_skill_folders_include_both_names(self):
        project = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.dict(os.environ, {}, clear=True):
            roots = skillRegistry.default_roots(project)
        self.assertEqual(roots[:2], [project / ".routeyard" / "skills", project / ".openclaude" / "skills"])


class RepositoryNameTests(unittest.TestCase):
    """The repository was called claude-cheat; its variable prefix keeps working."""

    def test_the_old_prefix_is_read_and_the_new_name_wins(self):
        self.assertEqual(brandNames.env({"CLAUDE_CHEAT_BLACKBOX_TOKEN": "old"}, "ROUTEYARD_BLACKBOX_TOKEN"), "old")
        self.assertEqual(brandNames.env({"CLAUDE_CHEAT_LIVE": "1", "ROUTEYARD_LIVE": "0"}, "ROUTEYARD_LIVE"), "0")

    def test_a_session_started_by_an_older_launcher_still_registers(self):
        for name in ("ROUTEYARD_BLACKBOX_TOKEN", "CLAUDE_CHEAT_BLACKBOX_TOKEN"):
            event = io.BytesIO(json.dumps({"hook_event_name": "SessionStart"}).encode())
            with self.subTest(name=name), patch.dict(os.environ, {name: "nonce"}, clear=True), \
                    patch.object(blackbox_hook.sys, "stdin", io.TextIOWrapper(event)), \
                    patch.object(blackbox_hook.blackbox, "Blackbox") as recorder:
                blackbox_hook.main()
                recorder.return_value.register_launch.assert_called_once_with("nonce", {"hook_event_name": "SessionStart"})


class WebhookHeaderTests(unittest.TestCase):
    def test_senders_using_the_old_headers_are_still_read(self):
        for header in ("x-routeyard-signature", "x-openclaude-signature"):
            self.assertIn(header, webhookRegistry.SIGNATURE_HEADERS)
        for header in ("x-routeyard-timestamp", "x-openclaude-timestamp"):
            self.assertIn(header, webhookRegistry.TIMESTAMP_HEADERS)


@unittest.skipUnless(os.name == "nt" and POWERSHELL, "Windows with PowerShell required")
class OldCommandTests(unittest.TestCase):
    def run_script(self, name, *args):
        return subprocess.run([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass",
                               "-File", str(ROOT / name), *args], cwd=str(ROOT), capture_output=True,
                              text=True, timeout=120, encoding="utf-8", errors="replace")

    def test_old_session_commands_forward_named_arguments(self):
        expected = self.run_script("RouteYard.ps1", "-Help")
        self.assertEqual(expected.returncode, 0, expected.stderr)
        for name in ("OpenClaude.ps1", "startOpenClaude.ps1", "startClaudeOpenRouter.ps1"):
            with self.subTest(name=name):
                actual = self.run_script(name, "-Help")
                self.assertEqual(actual.returncode, 0, actual.stderr)
                self.assertIn(expected.stdout.strip(), actual.stdout)

    def test_an_older_launcher_can_restart_itself_after_updating(self):
        # The previous OpenClaude.ps1 auto-updates, then runs ``& $PSCommandPath @PSBoundParameters``:
        # the file it restarts is by then the shim, and the splat is a hashtable.
        for parameters in ("@{Help=$true}", "@{Provider='Local'; Help=$true}"):
            with self.subTest(parameters=parameters):
                result = subprocess.run(
                    [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                     f"$p={parameters}; & .\\OpenClaude.ps1 @p; exit $LASTEXITCODE"],
                    cwd=str(ROOT), capture_output=True, text=True, timeout=120,
                    encoding="utf-8", errors="replace")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("usage:", result.stdout)

    def test_a_restart_from_the_older_launcher_does_not_check_for_updates_again(self):
        text = (ROOT / "RouteYard.ps1").read_text(encoding="utf-8")
        self.assertIn("$env:OPENCLAUDE_UPDATED -ne '1'", text)

    def test_the_shim_declares_the_same_parameters(self):
        def declared(name):
            return [line for line in (ROOT / name).read_text(encoding="utf-8").splitlines()
                    if line.startswith("param(")]
        self.assertEqual(declared("OpenClaude.ps1"), declared("RouteYard.ps1"))

    def test_old_cmd_files_point_at_the_new_scripts(self):
        for old, new in (("OpenClaude.cmd", "RouteYard.ps1"),
                         ("OpenClaudeDashboard.cmd", "RouteYardDashboard.ps1")):
            self.assertIn(new, (ROOT / old).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()


class InternalFileNameTests(unittest.TestCase):
    """Hidden state files follow the same rule: new name, old file read where it is."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.manifest = self.root / "routeyard.triggers.json"

    def resolvers(self):
        return (
            (".routeyard-autopilot-approvals.json", lambda: autopilot.approval_file(None), autopilot),
            (".routeyard-trigger-runs.sqlite3", lambda: runLedger._resolve(None), runLedger),
            (".routeyard-trigger-runs.sqlite3", lambda: autopilot._ledger_file(None), runLedger),
            (".routeyard-trigger-runs.sqlite3", lambda: watchdog._cli_ledger(self.manifest), None),
            (".routeyard-trigger-inbox.jsonl", lambda: scheduler.inbox_path(self.manifest), None),
            (".routeyard-webhook-state.json",
             lambda: webhookRegistry.state_path(self.root / "routeyard.webhooks.json"), None),
        )

    def check(self, create, expected):
        for name, resolve, module in self.resolvers():
            files = [self.root / item for item in create(name)]
            for item in files:
                item.write_text("", encoding="utf-8")
            redirect = patch.object(module, "ROOT", self.root) if module else contextlib.nullcontext()
            with self.subTest(name=name, create=create(name)), redirect:
                self.assertEqual(resolve(), self.root / expected(name))
            for item in files:
                item.unlink()

    def test_a_new_installation_gets_the_new_names(self):
        self.check(lambda name: [], lambda name: name)

    def test_old_state_files_stay_in_use(self):
        old = lambda name: name.replace("routeyard", "openclaude")
        self.check(lambda name: [old(name)], old)

    def test_the_new_state_file_wins(self):
        self.check(lambda name: [name, name.replace("routeyard", "openclaude")], lambda name: name)

    def test_the_update_lock_is_shared_with_an_older_launcher(self):
        self.assertEqual(brandNames.lock_stem(self.root, "routeyard-update"), "routeyard-update")
        (self.root / ".openclaude-update.lock").write_bytes(b"\0")
        self.assertEqual(brandNames.lock_stem(self.root, "routeyard-update"), "openclaude-update")

    def test_an_interrupted_update_is_seen_under_either_name(self):
        for name in (".routeyard-update-incomplete", ".openclaude-update-incomplete"):
            marker = self.root / name
            marker.write_text("incomplete", encoding="utf-8")
            with self.subTest(name=name), patch.object(launcherStartup, "ROOT", self.root), \
                    patch.object(launcherStartup.routeVersion, "_env_flag", return_value=False):
                with self.assertRaises(launcherStartup.UnsafeUpdate):
                    launcherStartup.update(lock_held=True)
            marker.unlink()

    def test_history_written_under_the_old_comment_is_still_read(self):
        entry = {"id": 1, "provider": "local",
                 "values": {key: "" for key in routeConfig.HISTORY_FIELDS["local"]}}
        old = "# openclaude-history-v1: " + json.dumps(entry) + "\n"
        self.assertEqual(routeConfig._history(old), [entry])
        written = routeConfig._history_append(old, [entry], "local", entry["values"])
        self.assertIn("# routeyard-history-v1: ", written)
        self.assertEqual([item["id"] for item in routeConfig._history(written)], [1, 2])
