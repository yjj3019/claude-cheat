# SPDX-License-Identifier: MIT
"""The shard runner must tell three failures apart.

A passing shard, a failing test, and a shard that lost tests are different outcomes: the
first is green, the second is a bug, and the third is a harness problem that used to look
green. These tests build throwaway suites and assert the exit code for each case.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "tests" / "run_tests.py"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_INCOMPLETE = 3


class SuiteRunnerTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.tests_dir = Path(self.dir.name)

    def write(self, name, source):
        (self.tests_dir / name).write_text(source, encoding="utf-8")

    def run_runner(self, *args):
        environment = dict(os.environ)
        environment.pop("PYTHONPATH", None)
        # Decode explicitly: text mode defaults to the console code page, and a shard that
        # prints a byte that code page rejects would crash the reader thread, leaving
        # stdout/stderr as None instead of reporting the outcome this test asserts.
        return subprocess.run([sys.executable, "-B", str(RUNNER), "--tests-dir", str(self.tests_dir), *args],
                              cwd=str(ROOT), env=environment, capture_output=True,
                              encoding="utf-8", errors="replace", timeout=120)

    def test_passing_shard_exits_zero(self):
        self.write("test_ok.py", "import unittest\n\nclass T(unittest.TestCase):\n"
                                "    def test_a(self):\n        self.assertEqual(2, 2)\n")
        done = self.run_runner()
        self.assertEqual(done.returncode, EXIT_OK, done.stderr)
        self.assertIn("ran 1 test(s)", done.stdout)

    def test_failing_test_exits_one_and_still_reports(self):
        self.write("test_bad.py", "import unittest\n\nclass T(unittest.TestCase):\n"
                                 "    def test_bad(self):\n        self.assertEqual(1, 2)\n")
        done = self.run_runner()
        self.assertEqual(done.returncode, EXIT_FAILED, done.stderr)
        self.assertIn("failures=1", done.stdout)

    def test_a_shard_that_never_reports_is_incomplete(self):
        # os._exit skips unittest's reporting entirely; without the runner's completion
        # report this looks exactly like a green run with a suspiciously low test count.
        self.write("test_exit.py", "import os, unittest\n\nclass T(unittest.TestCase):\n"
                                  "    def test_die(self):\n        os._exit(0)\n")
        done = self.run_runner()
        self.assertEqual(done.returncode, EXIT_INCOMPLETE, (done.stdout or "") + (done.stderr or ""))
        self.assertIn("INCOMPLETE", done.stderr)

    def test_output_the_console_cannot_decode_does_not_hide_the_exit_code(self):
        # A CLI backend prints whatever bytes it likes, and every code page refuses some of
        # them (0x81 is undefined in cp1252 and a lead byte without a trail in cp949).
        # Reading the shard output as text used to raise inside the reader thread, so the
        # captured streams came back as None and the outcome could not be reported.
        self.write("test_noise.py", "import sys, unittest\n\nclass T(unittest.TestCase):\n"
                                    "    def test_noise(self):\n"
                                    "        sys.stdout.buffer.write(b'\\x81\\n')\n"
                                    "        sys.stdout.flush()\n")
        done = self.run_runner()
        self.assertEqual(done.returncode, EXIT_OK, (done.stdout or "") + (done.stderr or ""))
        self.assertIn("ran 1 test(s)", done.stdout)

    def test_shard_index_out_of_range_is_a_usage_error(self):
        self.write("test_ok.py", "import unittest\n\nclass T(unittest.TestCase):\n"
                                "    def test_a(self):\n        pass\n")
        done = self.run_runner("--shards", "3", "--shard-index", "4")
        self.assertEqual(done.returncode, EXIT_USAGE)

    def test_shard_split_is_stable_and_disjoint(self):
        for index in range(4):
            self.write(f"test_m{index}.py", "import unittest\n\nclass T(unittest.TestCase):\n"
                                           f"    def test_{index}(self):\n        pass\n")
        def modules_of(stdout):
            header = next(line for line in stdout.splitlines() if "module(s): " in line)
            return set(header.split("module(s): ", 1)[1].strip().split(", "))

        seen = []
        for index in (1, 2):
            done = self.run_runner("--shards", "2", "--shard-index", str(index))
            self.assertEqual(done.returncode, EXIT_OK, done.stderr)
            seen.append(modules_of(done.stdout))
        self.assertEqual(seen[0] & seen[1], set(), "shards must not overlap")
        self.assertEqual(seen[0] | seen[1], {f"test_m{index}" for index in range(4)},
                         "shards must cover every module")


if __name__ == "__main__":
    unittest.main()
