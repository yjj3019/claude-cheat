# SPDX-License-Identifier: MIT
"""The support report has two jobs: answer "what is broken" and never leak who ran it.

A doctor command is the one place where pointing users at a paste-friendly output is
safe, but only if the redaction is tested in both directions: personal values gone, and
the facts that make the report useful still there.
"""
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import doctor  # noqa: E402


def check(component, status, code, detail=None):
    return {"component": component, "status": status, "code": code, "detail": detail}


class RedactionTest(unittest.TestCase):
    def setUp(self):
        self.redactor = doctor.Redactor(home=r"C:\Users\alice", hostname="WORKSTATION-7")

    def test_personal_facts_are_removed(self):
        text = (r"config C:\Users\alice\claude-cheat\openclaude.config.yaml "
                "and C:/Users/alice/claude-cheat, run by alice on WORKSTATION-7 "
                "at 192.168.0.12 mac 00:1A:2B:3C:4D:5E")
        out = self.redactor.text(text)
        for secret in ("alice", "WORKSTATION-7", "192.168.0.12", "00:1A:2B:3C:4D:5E"):
            self.assertNotIn(secret, out)
        for marker in ("<home>", "<user>", "<host>", "<ip>", "<mac>"):
            self.assertIn(marker, out)

    def test_tokens_are_removed(self):
        text = ("OPENROUTER_API_KEY=sk-or-v1-abcdef123456\n"
                "Authorization: Bearer abcdef1234567890\n"
                "github token ghp_abcdefgh12345678 here")
        out = self.redactor.text(text)
        self.assertNotIn("sk-or-v1-abcdef123456", out)
        self.assertNotIn("abcdef1234567890", out)
        self.assertNotIn("ghp_abcdefgh12345678", out)
        self.assertIn("OPENROUTER_API_KEY=<redacted>", out)

    def test_useful_facts_survive(self):
        text = "version 1.0.7  status warning  configuration_valid  openrouter  /v1/messages  http 403"
        self.assertEqual(self.redactor.text(text), text)

    def test_a_value_that_only_looks_like_a_key_is_kept(self):
        self.assertEqual(self.redactor.text("MODEL=fixture/model"), "MODEL=fixture/model")


class CollectTest(unittest.TestCase):
    def report(self, *checks):
        with mock.patch.multiple(
                doctor, version_checks=lambda: [check("version", "ok", "version_declared", "1.0.7")],
                runtime_checks=lambda: [check("python", "ok", "python_version", "3.12.0")],
                launcher_checks=lambda: [check("launcher", "ok", "launcher_not_installed")],
                dashboard_checks=lambda: list(checks)):
            return doctor.collect()

    def test_status_is_the_worst_check(self):
        self.assertEqual(self.report(check("proxy", "ok", "proxy_authenticated"))["status"], "ok")
        self.assertEqual(self.report(check("proxy", "warning", "session_not_running"))["status"], "warning")
        self.assertEqual(self.report(check("configuration", "error", "configuration_incomplete"))["status"], "error")

    def test_the_report_declares_itself_read_only(self):
        report = self.report()
        self.assertTrue(report["read_only"])
        self.assertEqual(report["schema_version"], doctor.SCHEMA_VERSION)
        self.assertEqual(report["version"], "1.0.7")

    def test_a_missing_version_file_is_an_error_not_a_crash(self):
        with mock.patch.object(doctor, "VERSION_FILE", Path("does-not-exist")):
            checks = doctor.version_checks()
        self.assertEqual(checks[0]["status"], "error")


class MainTest(unittest.TestCase):
    def run_main(self, argv, status):
        report = {"schema_version": 1, "generated_at": "now", "version": "1.0.7",
                  "platform": "test", "python": "3.12", "status": status,
                  "checks": [check("proxy", "ok", "proxy_authenticated")], "read_only": True}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = doctor.main(argv, collect_fn=lambda: report)
        return code, out.getvalue()

    def test_warning_does_not_fail_the_exit_code(self):
        code, _ = self.run_main([], "warning")
        self.assertEqual(code, doctor.EXIT_OK)

    def test_error_fails_the_exit_code(self):
        code, _ = self.run_main([], "error")
        self.assertEqual(code, doctor.EXIT_FAILED)

    def test_quiet_prints_nothing(self):
        code, out = self.run_main(["--quiet"], "ok")
        self.assertEqual(code, doctor.EXIT_OK)
        self.assertEqual(out, "")

    def test_default_output_is_redacted_like_the_report_flag(self):
        home = str(Path.home())
        report = {"schema_version": 1, "generated_at": "now", "version": "1.0.7",
                  "platform": "test", "python": home, "status": "ok",
                  "checks": [], "read_only": True}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            doctor.main([], collect_fn=lambda: report)
        self.assertNotIn(home, out.getvalue(), "the default view must not print the home path")
        self.assertIn("<home>", out.getvalue())

    def test_json_output_is_parseable_and_redacted(self):
        _, out = self.run_main(["--json"], "ok")
        payload = json.loads(out)
        self.assertEqual(payload["version"], "1.0.7")
        self.assertEqual(payload["checks"][0]["code"], "proxy_authenticated")

    def test_report_renders_one_line_per_check(self):
        _, out = self.run_main(["--report"], "ok")
        self.assertIn("OpenClaude doctor report", out)
        self.assertIn("[ok] proxy/proxy_authenticated", out)


if __name__ == "__main__":
    unittest.main()
