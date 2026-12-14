# SPDX-License-Identifier: MIT
"""RouteYard is the product name; an OpenClaude installation keeps working unchanged."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import autopilot
import brandNames
import mcpRegistry
import routeConfig
import skillRegistry
import triggerRegistry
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
