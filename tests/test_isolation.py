# SPDX-License-Identifier: MIT
"""The suite never reads or writes the user's settings and state at the repository root."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import brandNames
import isolation
import routeConfig

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.environ.get(isolation.MARKER), "needs tests/run_tests.py")
class RedirectTests(unittest.TestCase):
    def test_user_files_resolve_outside_the_checkout(self):
        for path in (brandNames.data_path(ROOT, "routeyard.config.yaml"), routeConfig.CONFIG_PATH):
            self.assertNotEqual(path.parent, ROOT)

    def test_other_folders_resolve_as_before(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.assertEqual(brandNames.data_path(folder, "routeyard.mcp.json"), folder / "routeyard.mcp.json")

    def test_python_programs_started_by_a_test_are_redirected_too(self):
        code = "import routeConfig; print(routeConfig.CONFIG_PATH.parent)"
        result = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, capture_output=True,
                                text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(Path(result.stdout.strip()), ROOT)


class ProductTests(unittest.TestCase):
    def test_tests_on_the_path_alone_move_nothing(self):
        environment = {key: value for key, value in os.environ.items() if key != isolation.MARKER}
        environment["PYTHONPATH"] = os.pathsep.join([str(ROOT), str(ROOT / "tests")])
        code = "import brandNames; print(brandNames.data_path('.', 'routeyard.none.json').parent); " \
               "print(getattr(brandNames, 'redirected_root', None))"
        result = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, env=environment,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), [".", "None"])


class GuardTests(unittest.TestCase):
    def test_opening_a_user_file_is_recorded_with_the_test(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        seen = isolation.watch(folder)
        for name in ("routeyard.config.yaml", ".openclaude-trigger-inbox.jsonl", ".env.local-llm",
                     "routeyard.config.example.yaml", "RouteYard.ps1", "notes.txt"):
            (folder / name).write_text("", encoding="utf-8")
        self.assertEqual([name for name, _ in seen],
                         ["routeyard.config.yaml", ".openclaude-trigger-inbox.jsonl", ".env.local-llm"])
        self.assertTrue(all(test.endswith("test_opening_a_user_file_is_recorded_with_the_test") for _, test in seen))


if __name__ == "__main__":
    unittest.main()
