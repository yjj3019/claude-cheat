# SPDX-License-Identifier: MIT
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import atomicReplace


def sharing_error(winerror=32):
    error = PermissionError(13, "Access is denied", "target")
    error.winerror = winerror
    return error


class ReplaceTests(unittest.TestCase):
    def test_a_transient_sharing_error_is_retried_then_the_file_is_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, target = root / "candidate", root / "store"
            source.write_text("payload", encoding="utf-8")
            real, calls = os.replace, []

            def contended(prepared, destination):
                calls.append(destination)
                if len(calls) < 3:
                    raise sharing_error(32)  # ERROR_SHARING_VIOLATION
                real(prepared, destination)

            with mock.patch("os.replace", side_effect=contended):
                atomicReplace.replace(source, target)
            self.assertEqual(len(calls), 3)
            self.assertEqual(target.read_text(encoding="utf-8"), "payload")
            self.assertFalse(source.exists(), "the temporary file must be the one that moved")

    def test_a_permanent_failure_raises_after_the_budget(self):
        calls = []

        def denied(prepared, destination):
            calls.append(destination)
            raise sharing_error(5)  # ERROR_ACCESS_DENIED

        with mock.patch("os.replace", side_effect=denied):
            with self.assertRaises(PermissionError):
                atomicReplace.replace("candidate", "store")
        self.assertEqual(len(calls), atomicReplace.ATTEMPTS)

    def test_an_error_that_is_not_sharing_contention_is_not_retried(self):
        calls = []

        def missing(prepared, destination):
            calls.append(destination)
            error = FileNotFoundError(2, "No such file or directory", str(prepared))
            error.winerror = 2
            raise error

        with mock.patch("os.replace", side_effect=missing):
            with self.assertRaises(FileNotFoundError):
                atomicReplace.replace("candidate", "store")
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
