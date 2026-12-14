# SPDX-License-Identifier: MIT
"""Launcher switches must not change the caller's environment after the run."""
import os
import base64
import json
import shutil
import subprocess
import unittest

import brandNames
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")
LAUNCHER = ROOT / "RouteYard.ps1"


@unittest.skipUnless(os.name == "nt" and POWERSHELL, "Windows with PowerShell required")
class LauncherEnvironmentTests(unittest.TestCase):
    def run_script(self, body):
        return subprocess.run([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass",
                               "-Command", body], cwd=str(ROOT), capture_output=True, text=True,
                              timeout=180, encoding="utf-8", errors="replace")

    def test_cli_args_transport_keeps_json_unicode_and_empty_arguments(self):
        values = ["--resume", "session id", "--plugin-dir", "C:\\fixture plugin\\", "--mcp-config", '{"fixture":{"args":["a b"]}}', "", "??"]
        literals = ",".join("'" + value.replace("'", "''") + "'" for value in values)
        result = self.run_script(
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
            "function global:python { if ($args[0] -like '*launcherStartup.py') { $global:LASTEXITCODE = 0; return }; [Console]::WriteLine((ConvertTo-Json -InputObject @($args) -Compress)); $global:LASTEXITCODE = 0 }; "
            f"& '{LAUNCHER}' -Provider CLI -CliArgs @({literals})")
        self.assertEqual(result.returncode, 0, result.stderr[-400:])
        arguments = json.loads(result.stdout.strip())
        position = arguments.index("--cli-args-b64")
        self.assertEqual(json.loads(base64.b64decode(arguments[position + 1]).decode("utf-8")), values)

    def test_usage_error_keeps_exit_two_without_a_powershell_error_stack(self):
        for script in (LAUNCHER, ROOT / "startOpenClaude.ps1"):
            with self.subTest(script=script.name):
                result = self.run_script(
                    "function global:python { if ($args[0] -like '*launcherStartup.py') { $global:LASTEXITCODE = 0; return }; $global:LASTEXITCODE = 2 }; "
                    f"& '{script}'; exit $LASTEXITCODE")
                self.assertEqual(result.returncode, 2, result.stderr[-400:])
                self.assertIn("exit code 2", result.stdout)
                self.assertNotIn("FullyQualifiedErrorId", result.stderr)
                self.assertNotIn("WriteErrorException", result.stderr)

    def test_exit_one_preserves_code_without_a_powershell_error_stack(self):
        for script in (LAUNCHER, ROOT / "startOpenClaude.ps1"):
            with self.subTest(script=script.name):
                result = self.run_script(
                    "function global:python { if ($args[0] -like '*launcherStartup.py') { $global:LASTEXITCODE = 0; return }; [Console]::WriteLine('claude auth login'); $global:LASTEXITCODE = 1 }; "
                    f"& '{script}'; exit $LASTEXITCODE")
                self.assertEqual(result.returncode, 1, result.stderr[-400:])
                self.assertIn("claude auth login", result.stdout)
                self.assertNotIn("FullyQualifiedErrorId", result.stderr)
                self.assertNotIn("WriteErrorException", result.stderr)

    def test_runtime_failure_keeps_its_original_exit_code(self):
        result = self.run_script(
            "function global:python { if ($args[0] -like '*launcherStartup.py') { $global:LASTEXITCODE = 0; return }; $global:LASTEXITCODE = 7 }; "
            f"& '{LAUNCHER}'; exit $LASTEXITCODE")
        self.assertEqual(result.returncode, 7, result.stderr[-400:])
        self.assertIn("exited with code 7", result.stderr.replace("\n", ""))

    def test_help_shows_examples_without_starting_a_session(self):
        result = self.run_script(f"& '{LAUNCHER}' -Help")
        self.assertEqual(result.returncode, 0, result.stderr[-400:])
        self.assertIn("Examples:", result.stdout)
        self.assertIn("--provider local", result.stdout)
        self.assertIn("saved default", result.stdout)
        self.assertIn("Setup: .\\RouteYard.ps1 -Setup", result.stdout)
        self.assertNotIn("connection_check", result.stdout)

    def test_interactive_start_checks_update_then_starts_dashboard(self):
        result = self.run_script(
            "function global:python { if ($args[0] -like '*launcherStartup.py') { "
            "[Console]::WriteLine($args[1]); $global:LASTEXITCODE = 0; return }; "
            "[Console]::WriteLine('session'); $global:LASTEXITCODE = 0 }; "
            f"& '{LAUNCHER}'")
        self.assertEqual(result.returncode, 0, result.stderr[-400:])
        self.assertEqual(result.stdout.splitlines(), ["--update", "--dashboard", "session"])

    def test_updated_launcher_restarts_once_with_original_arguments(self):
        result = self.run_script(
            "function global:python { if ($args[0] -like '*launcherStartup.py') { "
            "[Console]::WriteLine($args[1]); if ($args[1] -eq '--update') { $global:LASTEXITCODE = 10 } "
            "else { $global:LASTEXITCODE = 0 }; return }; "
            "[Console]::WriteLine(($args -join ' ')); $global:LASTEXITCODE = 0 }; "
            f"& '{LAUNCHER}' -Provider CLI")
        self.assertEqual(result.returncode, 0, result.stderr[-400:])
        self.assertEqual(result.stdout.splitlines()[:2], ["--update", "--dashboard"])
        self.assertIn("--provider cli", result.stdout)

    def test_stream_switch_does_not_leak_into_the_shell(self):
        # A fast failing check exercises the script without opening a session.
        result = self.run_script(
            f"try {{ & '{LAUNCHER}' -Provider Local -CheckLocal -Stream }} catch {{ }}; "
            "if ($env:ROUTE_STREAM_PASSTHROUGH) { 'LEAKED' } else { 'clean' }")
        self.assertEqual(result.returncode, 0, result.stderr[-400:])
        self.assertIn("clean", result.stdout)
        self.assertNotIn("LEAKED", result.stdout)

    def test_setup_with_stream_never_changes_the_environment(self):
        # Run a disposable copy with a fake dashboard; setup must not launch a browser.
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "RouteYard.ps1").write_bytes(LAUNCHER.read_bytes())
            (root / "launcherStartup.py").write_text(
                "import os,sys\nassert sys.argv[1:] == ['--setup']\nassert os.environ['ROUTE_STREAM_PASSTHROUGH'] == 'original'\n", encoding="utf-8")
            result = self.run_script("$env:ROUTE_STREAM_PASSTHROUGH = 'original'; "
                                     f"& '{root / 'RouteYard.ps1'}' -Setup -Stream")
            self.assertEqual(result.returncode, 0, result.stderr[-400:])

    def test_stream_switch_restores_a_previous_value(self):
        result = self.run_script(
            "$env:ROUTE_STREAM_PASSTHROUGH = 'keep-me'; "
            f"try {{ & '{LAUNCHER}' -Provider Local -CheckLocal -Stream }} catch {{ }}; "
            "$env:ROUTE_STREAM_PASSTHROUGH")
        self.assertEqual(result.returncode, 0, result.stderr[-400:])
        self.assertIn("keep-me", result.stdout)

    def test_default_run_leaves_the_variable_unset(self):
        result = self.run_script(
            f"try {{ & '{LAUNCHER}' -Provider Local -CheckLocal }} catch {{ }}; "
            "if ($env:ROUTE_STREAM_PASSTHROUGH) { 'SET' } else { 'clean' }")
        self.assertEqual(result.returncode, 0, result.stderr[-400:])
        self.assertIn("clean", result.stdout)


WATCHDOG_TASK = ROOT / "installWatchdogTask.ps1"
TASK_NAMESPACE = "http://schemas.microsoft.com/windows/2004/02/mit/task"


def parse_task_xml(text):
    """Parse a task definition; the XML declaration is dropped because a str cannot carry one."""
    body = text.strip()
    if body.startswith("<?xml"):
        body = body.partition("?>")[2]
    return ElementTree.fromstring(body)


def task_definition_from_script(script):
    """The task definition the installer builds, read out of its here-string."""
    start = script.index('@"\n') + 3
    end = script.index('\n"@', start)
    return parse_task_xml(script[start:end])


def task_definition_from_output(stdout):
    """The task definition printed by `-Action Install -DryRun`."""
    start = stdout.index("<?xml")
    end = stdout.index("</Task>") + len("</Task>")
    return parse_task_xml(stdout[start:end])


def run_installer(*arguments):
    return subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", str(WATCHDOG_TASK), *arguments],
        cwd=str(ROOT), capture_output=True, text=True, timeout=120,
        encoding="utf-8", errors="replace")


class WatchdogTaskInstallerTextTests(unittest.TestCase):
    """The scheduled-task installer is checked as text, so it runs on every OS."""

    def setUp(self):
        self.script = WATCHDOG_TASK.read_text(encoding="utf-8")

    def test_installer_exists_without_bom_or_carriage_returns(self):
        self.assertTrue(WATCHDOG_TASK.is_file(), "installWatchdogTask.ps1 is missing")
        self.assertFalse(WATCHDOG_TASK.read_bytes().startswith(b"\xef\xbb\xbf"),
                         "the installer must not start with a UTF-8 BOM")
        # .gitattributes checks .ps1 out with CRLF; text mode normalizes the newlines.
        self.assertNotIn("\r", self.script)

    def test_installer_mentions_the_watchdog_schtasks_and_dry_run(self):
        for token in ("watchdog.py", "--interval", "schtasks", "/Create", "/F", "DryRun"):
            with self.subTest(token=token):
                self.assertIn(token, self.script)

    def test_installer_wires_all_three_actions(self):
        self.assertIn("ValidateSet('Install', 'Uninstall', 'Status')", self.script)
        for action in ("'Install'", "'Uninstall'", "'Status'"):
            with self.subTest(action=action):
                self.assertIn(action, self.script)

    def test_installer_enforces_the_watchdog_interval_bounds(self):
        self.assertIn("$MinimumIntervalSeconds = 15", self.script)
        self.assertIn("$MaximumIntervalSeconds = 3600", self.script)
        self.assertIn("IntervalSeconds must be between", self.script)

    def test_uninstall_and_status_paths_use_schtasks_without_failing_absent(self):
        self.assertIn("/Delete", self.script)
        self.assertIn("/Query", self.script)
        self.assertIn("State: $State", self.script)
        self.assertIn("'absent'", self.script)
        self.assertIn("Nothing to remove.", self.script)

    def test_installer_has_no_hardcoded_user_path_or_secret(self):
        forbidden = ("C:\\Users\\", "C:/Users/", "$env:APPDATA", "$env:USERPROFILE",
                     "api_key", "api-key", "password", "secret")
        for number, line in enumerate(self.script.splitlines(), start=1):
            for token in forbidden:
                with self.subTest(line=number, token=token):
                    self.assertNotIn(token, line)

    def test_the_task_definition_is_well_formed_xml_on_every_platform(self):
        definition = task_definition_from_script(self.script)
        settings = definition.find(f"{{{TASK_NAMESPACE}}}Settings")
        self.assertIsNotNone(settings, "the task definition has no Settings element")

    def test_the_task_is_per_user_and_does_not_elevate(self):
        definition = task_definition_from_script(self.script)
        principal = definition.find(f"{{{TASK_NAMESPACE}}}Principals")
        self.assertEqual("LeastPrivilege",
                         principal.find(f"{{{TASK_NAMESPACE}}}Principal/"
                                        f"{{{TASK_NAMESPACE}}}RunLevel").text)
        self.assertEqual("InteractiveToken",
                         principal.find(f"{{{TASK_NAMESPACE}}}Principal/"
                                        f"{{{TASK_NAMESPACE}}}LogonType").text)
        trigger = definition.find(f"{{{TASK_NAMESPACE}}}Triggers/"
                                  f"{{{TASK_NAMESPACE}}}LogonTrigger")
        self.assertIsNotNone(trigger, "the task must start at logon")
        self.assertIsNotNone(trigger.find(f"{{{TASK_NAMESPACE}}}UserId"),
                             "the logon trigger must name the user it belongs to")

    def test_the_task_keeps_running_after_a_while_and_on_battery(self):
        definition = task_definition_from_script(self.script)
        settings = definition.find(f"{{{TASK_NAMESPACE}}}Settings")

        def value(name):
            return settings.find(f"{{{TASK_NAMESPACE}}}{name}")

        # schtasks /Create stops a task after 72 hours and refuses to start on battery.
        # Both defaults would end the clock this task exists to keep.
        self.assertEqual("PT0S", value("ExecutionTimeLimit").text)
        self.assertEqual("false", value("DisallowStartIfOnBatteries").text)
        self.assertEqual("false", value("StopIfGoingOnBatteries").text)
        self.assertEqual("IgnoreNew", value("MultipleInstancesPolicy").text)

    def test_the_action_runs_the_documented_console_form_in_the_checkout(self):
        definition = task_definition_from_script(self.script)
        action = definition.find(f"{{{TASK_NAMESPACE}}}Actions/"
                                 f"{{{TASK_NAMESPACE}}}Exec")
        self.assertEqual("$xmlCommand", action.find(f"{{{TASK_NAMESPACE}}}Command").text)
        self.assertEqual("$xmlArguments",
                         action.find(f"{{{TASK_NAMESPACE}}}Arguments").text)
        self.assertEqual("$xmlDirectory",
                         action.find(f"{{{TASK_NAMESPACE}}}WorkingDirectory").text)
        self.assertIn("-B watchdog.py --interval $Interval", self.script)


@unittest.skipUnless(os.name == "nt" and POWERSHELL, "Windows with PowerShell required")
class WatchdogTaskInstallerSmokeTests(unittest.TestCase):
    def test_status_dry_run_never_calls_schtasks_and_exits_cleanly(self):
        result = run_installer("-Action", "Status", "-DryRun")
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-600:])
        self.assertIn("State: unknown (dry run)", result.stdout)
        self.assertIn("DryRun: schtasks was not called.", result.stdout)

    def test_install_dry_run_prints_a_definition_that_parses(self):
        result = run_installer("-Action", "Install", "-IntervalSeconds", "120", "-DryRun")
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-600:])
        self.assertIn("DryRun: schtasks was not called", result.stdout)
        definition = task_definition_from_output(result.stdout)
        action = definition.find(f"{{{TASK_NAMESPACE}}}Actions/"
                                 f"{{{TASK_NAMESPACE}}}Exec")
        self.assertEqual("-B watchdog.py --interval 120",
                         action.find(f"{{{TASK_NAMESPACE}}}Arguments").text)
        self.assertEqual(str(ROOT),
                         action.find(f"{{{TASK_NAMESPACE}}}WorkingDirectory").text)

    def test_an_out_of_range_interval_fails_before_touching_the_task_scheduler(self):
        result = run_installer("-Action", "Install", "-IntervalSeconds", "5", "-DryRun")
        self.assertEqual(result.returncode, 1, (result.stdout + result.stderr)[-600:])
        self.assertIn("IntervalSeconds must be between 15 and 3600", result.stderr)


@unittest.skipUnless(os.name == "nt" and POWERSHELL and shutil.which("schtasks"),
                     "Windows with PowerShell and schtasks required")
@unittest.skipUnless(brandNames.env(os.environ, "ROUTEYARD_TASK_INSTALL") == "1",
                     "set ROUTEYARD_TASK_INSTALL=1 to register a real task")
class WatchdogTaskInstallerLifecycleTests(unittest.TestCase):
    """Registering a real per-user task. Opt in: it changes the machine's task list."""

    NAME = "RouteYardWatchdogSelfTest"

    def tearDown(self):
        run_installer("-Action", "Uninstall", "-TaskName", self.NAME)

    def test_install_status_and_uninstall_round_trip(self):
        installed = run_installer("-Action", "Install", "-TaskName", self.NAME)
        self.assertEqual(installed.returncode, 0, (installed.stdout + installed.stderr)[-600:])
        self.assertIn("State: present", installed.stdout)

        status = run_installer("-Action", "Status", "-TaskName", self.NAME)
        self.assertEqual(status.returncode, 0, status.stderr[-600:])
        self.assertIn("State: present", status.stdout)
        self.assertIn("watchdog.py", status.stdout)

        removed = run_installer("-Action", "Uninstall", "-TaskName", self.NAME)
        self.assertEqual(removed.returncode, 0, removed.stderr[-600:])
        self.assertIn("State: absent", removed.stdout)
        self.assertIn("Removed.", removed.stdout)

        # Removing it twice is success, not an error: the second call has nothing to do.
        again = run_installer("-Action", "Uninstall", "-TaskName", self.NAME)
        self.assertEqual(again.returncode, 0, again.stderr[-600:])
        self.assertIn("Nothing to remove.", again.stdout)


if __name__ == "__main__":
    unittest.main()
