# SPDX-License-Identifier: MIT
"""Release identity consistency.

``VERSION`` is the release name; the dashboard, the updater and both READMEs repeat it.
Nothing checked those copies, and release notes have drifted from the code before, so
the cheap gate is a test: one version string, one format, every declared copy equal.
"""
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import routeVersion as version  # noqa: E402

SEMVER = re.compile(r"\d+\.\d+\.\d+")


def read(name):
    return (ROOT / name).read_text(encoding="utf-8")


class ReleaseIdentityTest(unittest.TestCase):
    def test_version_file_is_semver(self):
        declared = read("VERSION").strip()
        self.assertRegex(declared, SEMVER)

    def test_module_reports_the_version_file(self):
        self.assertEqual(version.declared_version(), read("VERSION").strip())

    def test_readmes_declare_the_current_version(self):
        cases = (("README.md", r"현재 버전:\s*(\d+\.\d+\.\d+)"),
                 ("README.en.md", r"Current version:\s*(\d+\.\d+\.\d+)"))
        declared = read("VERSION").strip()
        for name, pattern in cases:
            with self.subTest(document=name):
                match = re.search(pattern, read(name))
                self.assertIsNotNone(match, f"{name} does not state a current version")
                self.assertEqual(match.group(1), declared, f"{name} states another version")


if __name__ == "__main__":
    unittest.main()
