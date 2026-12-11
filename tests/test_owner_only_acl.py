# SPDX-License-Identifier: MIT
"""Secrets written next to the project must not be readable by other local accounts.

On Windows a 0o600 mode does not narrow the ACL: the file keeps whatever the parent folder
grants (Users, Authenticated Users, ...). Everything here runs in a temporary directory.
"""
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import manifestStore

WINDOWS = os.name == "nt"


def _whoami():
    return subprocess.run(["whoami"], capture_output=True, text=True, encoding="mbcs",
                          errors="replace", check=True).stdout.strip()


def _aces(path):
    """The ACE entries icacls prints for a file, each as (principal, rights)."""
    out = subprocess.run(["icacls", str(path)], capture_output=True, text=True,
                         encoding="mbcs", errors="replace", check=True).stdout
    aces = []
    for line in out.splitlines():
        match = re.search(r"(\S+):(\(.*\))\s*$", line)
        if match and line.strip() and "Successfully processed" not in line:
            aces.append((match.group(1), match.group(2)))
    return aces


@unittest.skipUnless(WINDOWS, "Windows ACL behaviour")
class WindowsOwnerOnlyTests(unittest.TestCase):
    def assertOwnerOnly(self, path):
        aces = _aces(path)
        self.assertEqual(len(aces), 1, f"unexpected ACEs: {aces}")
        principal, rights = aces[0]
        self.assertEqual(principal.lower(), _whoami().lower())
        self.assertNotIn("(I)", rights, "inheritance must be cut")

    def test_private_write_is_owner_only_and_readable_by_the_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "secret.json"
            manifestStore.write_json(target, {"k": "v"}, private=True)
            self.assertOwnerOnly(target)
            self.assertEqual(manifestStore.read_json(target), {"k": "v"})
            self.assertEqual(manifestStore.last_restrict_error, None)

    def test_second_write_to_same_path_stays_owner_only(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "secret.json"
            manifestStore.write_json(target, {"n": 1}, private=True)
            manifestStore.write_json(target, {"n": 2}, private=True)
            self.assertOwnerOnly(target)
            self.assertEqual(manifestStore.read_json(target), {"n": 2})

    def test_restrict_to_owner_narrows_an_existing_loose_file(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "loose.txt"
            target.write_text("token", encoding="utf-8")
            self.assertTrue(manifestStore.restrict_to_owner(target))
            self.assertOwnerOnly(target)
            self.assertEqual(target.read_text(encoding="utf-8"), "token")

    def test_restrict_to_owner_reports_failure_for_a_missing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertFalse(manifestStore.restrict_to_owner(Path(directory) / "absent"))

    def test_acl_failure_does_not_block_the_write_and_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "secret.json"
            with mock.patch.object(manifestStore, "_owner_descriptor", return_value=None):
                manifestStore.write_json(target, {"k": 1}, private=True)
            self.assertEqual(manifestStore.read_json(target), {"k": 1})
            self.assertIsNotNone(manifestStore.last_restrict_error)

    def test_non_private_write_keeps_the_inherited_acl(self):
        # A plain write must not narrow the file: it keeps every principal its folder grants.
        # Whether icacls tags those ACEs "(I)" depends on how the runner creates files, so the
        # check compares who is granted access, not the tag.
        with tempfile.TemporaryDirectory() as directory:
            granted = {principal for principal, rights in _aces(directory)
                       if "(OI)" in rights}
            if not granted:
                self.skipTest("the temporary folder passes no ACEs down to files, so there is nothing to inherit")
            target = Path(directory) / "plain.json"
            manifestStore.write_json(target, {"k": 1})
            self.assertEqual({principal for principal, _ in _aces(target)}, granted)

    def test_open_private_exclusive_refuses_an_existing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "tok"
            os.close(manifestStore.open_private(target, exclusive=True))
            with self.assertRaises(FileExistsError):
                manifestStore.open_private(target, exclusive=True)
            self.assertOwnerOnly(target)

    def test_dashboard_token_is_created_owner_only_and_a_loose_one_is_narrowed(self):
        import routeDashboard
        with tempfile.TemporaryDirectory() as directory:
            fresh = Path(directory) / "fresh.token"
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("DASHBOARD_TOKEN", None)
                token = routeDashboard._load_or_create_token(fresh)
            self.assertOwnerOnly(fresh)
            self.assertEqual(fresh.read_text(encoding="ascii").strip(), token)

            loose = Path(directory) / "loose.token"
            loose.write_text("A" * 32 + "\n", encoding="ascii")
            os.environ.pop("DASHBOARD_TOKEN", None)
            self.assertEqual(routeDashboard._load_or_create_token(loose), "A" * 32)
            self.assertOwnerOnly(loose)
            self.assertEqual(loose.read_text(encoding="ascii").strip(), "A" * 32)

    def test_webhook_manifest_is_saved_owner_only(self):
        import webhookRegistry
        source = Path(webhookRegistry.__file__).read_text(encoding="utf-8")
        self.assertRegex(source, r"write_json\(manifest_path\(path\), stored, private=True\)")


class PortableTests(unittest.TestCase):
    def test_non_private_write_never_touches_acl_code(self):
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(manifestStore, "_owner_descriptor") as owner:
                manifestStore.write_json(Path(directory) / "a.json", {"k": 1})
                manifestStore.write_text(Path(directory) / "b.txt", "x")
            owner.assert_not_called()

    @unittest.skipIf(WINDOWS, "POSIX mode bits")
    def test_posix_private_write_is_mode_600(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "s.json"
            manifestStore.write_json(target, {"k": 1}, private=True)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertTrue(manifestStore.restrict_to_owner(target))


if __name__ == "__main__":
    unittest.main()
