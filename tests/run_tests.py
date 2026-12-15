# SPDX-License-Identifier: MIT
"""Run the unittest suite in shards, and fail when a shard does not finish.

``unittest`` returns zero when a suite is interrupted in ways the test process cannot
report: a test calling ``os._exit(0)``, an interpreter crash, or a watchdog killing a
hung test. The run then looks green while a whole shard never executed.

This runner starts each shard in a child process that writes a JSON report only after
the runner returns. A missing, partial, or mismatched report is treated as an incomplete
suite (exit 3), which is a different failure from a failing test (exit 1). That
distinction is what lets CI tell "the code is broken" from "the harness lost tests".

Usage:
    python tests/run_tests.py                        # one shard, whole suite
    python tests/run_tests.py --shards 3 --shard-index 2
    python tests/run_tests.py --pattern 'test_local*.py' --verbose
"""
import argparse
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_INCOMPLETE = 3


def child_env(tests_dir=TESTS):
    env = dict(os.environ)
    parts = [str(ROOT), str(tests_dir)]
    existing = env.get("PYTHONPATH")
    if existing:
        parts.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    return env


def discover(directory, pattern):
    return sorted(path.stem for path in Path(directory).glob(pattern) if path.is_file())


def shard_of(modules, index, count):
    """Contiguous shards: stable order keeps a rerun of the same shard identical."""
    return [name for position, name in enumerate(modules) if position % count == index - 1]


def run_child(modules, report_path, verbose, tests_dir=TESTS):
    """Load and run the named modules in this process, then write the completion report."""
    for path in (str(ROOT), str(tests_dir)):
        if path not in sys.path:
            sys.path.insert(0, path)
    # Before any project module is imported: some resolve their paths at import.
    import isolation
    isolation.start()
    opened = isolation.watch()
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for name in modules:
        suite.addTests(loader.loadTestsFromName(name))
    runner = unittest.TextTestRunner(verbosity=2 if verbose else 1)
    started = time.monotonic()
    result = runner.run(suite)
    for name, test in sorted(set(opened)):
        print(f"user file opened at the repository root: {name} by {test}", file=sys.stderr)
    report = {
        "completed": True,
        "modules": modules,
        "tests": result.testsRun,
        "failures": len(result.failures),
        "errors": len(result.errors) + len(set(opened)),
        "skipped": len(result.skipped),
        "expected_failures": len(getattr(result, "expectedFailures", [])),
        "unexpected_successes": len(getattr(result, "unexpectedSuccesses", [])),
        "duration_s": round(time.monotonic() - started, 3),
    }
    # Written last on purpose: an aborted child never reaches this line.
    Path(report_path).write_text(json.dumps(report), encoding="utf-8")
    return EXIT_OK if result.wasSuccessful() and not opened else EXIT_FAILED


def read_report(report_path, expected_modules):
    path = Path(report_path)
    if not path.is_file():
        return None, "the shard produced no report (interpreter exited before the runner returned)"
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return None, f"the shard report is unreadable: {error}"
    if not report.get("completed"):
        return None, "the shard report is marked incomplete"
    if report.get("modules") != expected_modules:
        return None, (f"the shard ran {report.get('modules')!r} but the parent requested "
                      f"{expected_modules!r}")
    return report, None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--shards", type=int, default=1)
    parser.add_argument("--shard-index", type=int, default=1)
    parser.add_argument("--pattern", default="test_*.py")
    parser.add_argument("--tests-dir", default=str(TESTS),
                        help="directory to discover modules in (used by the runner's own tests)")
    parser.add_argument("--timeout-seconds", type=float, default=1800.0,
                        help="deadline for the child; a deadline hit counts as incomplete")
    parser.add_argument("--report", help="path the child writes its report to (internal)")
    parser.add_argument("--modules", nargs="*", help="module names the child runs (internal)")
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args(argv)

    tests_dir = Path(args.tests_dir).resolve()
    if args.report is not None:
        return run_child(list(args.modules or []), args.report, args.verbose, tests_dir)

    if args.shards < 1 or not 1 <= args.shard_index <= args.shards:
        print(f"--shard-index must be between 1 and --shards ({args.shards})", file=sys.stderr)
        return EXIT_USAGE

    modules = discover(tests_dir, args.pattern)
    if not modules:
        print(f"no test modules matched {args.pattern!r} in {tests_dir}", file=sys.stderr)
        return EXIT_USAGE
    selected = shard_of(modules, args.shard_index, args.shards)
    label = f"{args.shard_index}/{args.shards}"
    if not selected:
        print(f"shard {label}: nothing to run ({len(modules)} module(s) in the suite)")
        return EXIT_OK
    print(f"shard {label}: {len(selected)} of {len(modules)} module(s): {', '.join(selected)}",
          flush=True)

    report_path = tests_dir / f".shard-{args.shard_index}-of-{args.shards}.json"
    report_path.unlink(missing_ok=True)
    command = [sys.executable, "-B", str(Path(__file__).resolve()), "--report", str(report_path),
               "--tests-dir", str(tests_dir), "--modules", *selected]
    if args.verbose:
        command.append("--verbose")
    started = time.monotonic()
    try:
        completed = subprocess.run(command, cwd=str(ROOT), env=child_env(tests_dir),
                                   timeout=args.timeout_seconds)
        child_code = completed.returncode
    except subprocess.TimeoutExpired:
        print(f"shard {label}: deadline of {args.timeout_seconds:.0f}s reached; killing the child",
              file=sys.stderr)
        report_path.unlink(missing_ok=True)
        return EXIT_INCOMPLETE

    report, problem = read_report(report_path, selected)
    report_path.unlink(missing_ok=True)
    if report is None:
        print(f"shard {label}: INCOMPLETE — {problem}", file=sys.stderr)
        return EXIT_INCOMPLETE
    elapsed = time.monotonic() - started
    print(f"shard {label}: ran {report['tests']} test(s) in {report['duration_s']:.1f}s "
          f"(wall {elapsed:.1f}s), failures={report['failures']}, errors={report['errors']}, "
          f"skipped={report['skipped']}")
    if child_code == EXIT_OK:
        return EXIT_OK
    # A child that failed but reported a complete run is a test failure, not a lost shard.
    return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
