# SPDX-License-Identifier: MIT
"""Repeat every feature's exercise N times and report what breaks.

The suite proves a feature works once. A feature that fails once in ten runs is still
broken for the user who hits that run, so this runner repeats one feature at a time and
reports the failing test names, not just an exit code.

Usage:
    python -B tests/run_feature_soak.py --iterations 10
    python -B tests/run_feature_soak.py --feature dashboard-server --iterations 3
    python -B tests/run_feature_soak.py --list
    python -B tests/run_feature_soak.py --check

Exit codes: 0 every iteration passed, 1 a test failed, 2 usage, 3 an iteration timed out
(the run is incomplete, which is a different problem from a failing test).
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_INCOMPLETE = 3

# One entry per user-facing feature. A feature is exercised through its simulation (when
# one exists) and its tests, because the simulation catches behaviour that assertions
# describe only indirectly.
FEATURES = {
    "proxy-routing-streaming": {
        "note": "model routing, streaming frames, request lifecycle, retry and circuit breaker",
        # The soak phase asserts resident-memory drift and the latency ring under sustained
        # mixed traffic; the plain run already checks session growth once.
        "simulation": ["tests/simulate.mjs", "--soak", "600"],
        "node": [
            "tests/claudeRouteProxy.test.mjs", "tests/claudeRouteShape.test.mjs",
            "tests/sseFraming.test.mjs", "tests/streaming.test.mjs",
            "tests/stream_ownership.test.mjs", "tests/request_lifecycle.test.mjs",
            "tests/retry_policy.test.mjs", "tests/request_rewrite.test.mjs",
            "tests/circuit_fencing.test.mjs", "tests/routingObservability.test.mjs",
            # The simulator's own smoke test: a mixed load must route as expected.
            "tests/simulation.test.mjs",
        ],
    },
    "local-routing": {
        "note": "local LLM routing, admission control, URL safety and the dual-provider split",
        "node": [
            "tests/localAdmission.test.mjs", "tests/localCompat.test.mjs",
            "tests/localLlmIntegration.test.mjs", "tests/localUrlSafety.test.mjs",
            "tests/sharedAdmission.test.mjs", "tests/dualProvider.test.mjs",
            "tests/laneObserver.test.mjs", "tests/chatAdapter.test.mjs",
        ],
    },
    "openrouter-gateway": {
        "note": "OpenRouter compatibility, gateway, h2 and monitoring/observability",
        "node": [
            "tests/openrouterCompat.test.mjs", "tests/gateway_real.test.mjs",
            "tests/h2_upstream.test.mjs", "tests/providerMonitoringSimulation.test.mjs",
            "tests/monitoringHistory.test.mjs", "tests/observability.test.mjs",
            "tests/metrics.test.mjs", "tests/logging.test.mjs",
            "tests/modelPerformance.test.mjs",
        ],
    },
    "cli-handover": {
        "note": "CLI backends, smoke path, handover and budget accounting",
        "node": [
            "tests/cliBackendProxy.test.mjs", "tests/cli_smoke.test.mjs",
            "tests/handover.test.mjs", "tests/live_budget.test.mjs",
            "tests/bench_harness.test.mjs",
        ],
    },
    "prompt-cache-usage": {
        "note": "prompt-cache accounting and usage instrumentation",
        "node": ["tests/prompt_cache_reference.test.mjs", "tests/usage_instrument.test.mjs"],
    },
    "dashboard-ui": {
        "note": "dashboard DOM behaviour and browser presence",
        "node": ["tests/dashboard_dom.test.mjs", "tests/browserPresence.test.mjs"],
    },
    "dashboard-server": {
        "note": "dashboard HTTP surface, assets, concurrency, lifecycle and fuzzing",
        "python": [
            "tests.test_route_dashboard", "tests.test_dashboard_assets",
            "tests.test_dashboard_concurrency", "tests.test_dashboard_lifecycle",
            "tests.test_fuzz_dashboard",
        ],
    },
    "settings-config": {
        "note": "settings schema, history, local/OpenRouter config and gateway monitoring",
        "python": [
            "tests.test_brand_names", "tests.test_route_config", "tests.test_config_history", "tests.test_local_config",
            "tests.test_private_ca",
            "tests.test_openrouter_config", "tests.test_gateway_monitoring",
        ],
    },
    "usage-ledger": {
        "note": "usage ledger, session accounting and the end-to-end usage path",
        "python": [
            "tests.test_usage_ledger", "tests.test_usage_sessions", "tests.test_usage_end_to_end",
        ],
    },
    "blackbox-diagnostics": {
        "note": "black box recording, doctor report, version check and quality probe",
        "python": [
            "tests.test_blackbox", "tests.test_doctor", "tests.test_route_version",
            "tests.test_model_quality_probe",
        ],
    },
    "launcher-install": {
        "note": "installer, launcher arguments/scripts, startup and Windows runtime",
        "python": [
            "tests.test_install_launcher", "tests.test_launcher_arguments",
            "tests.test_launcher_scripts", "tests.test_launcher_startup", "tests.test_windows_runtime",
        ],
    },
    "cli-provider": {
        "note": "CLI backends, handover contract, provider choice and local lifecycle",
        "python": [
            "tests.test_cli_backend", "tests.test_cli_integration", "tests.test_handover",
            "tests.test_handover_contract", "tests.test_dual_provider", "tests.test_provider_choice",
            "tests.test_route_cli", "tests.test_local_lifecycle", "tests.test_local_admission_env",
            # The opt-in live smoke entrypoint must refuse to run without its flag.
            "tests.test_live_cli_smoke",
        ],
    },
    "meta-release": {
        "note": "suite runner, release consistency, requirements and audit regressions",
        "node": [
            # The node shard runner must tell a lost shard apart from a green one.
            "tests/suite_runner.test.mjs",
        ],
        "python": [
            "tests.test_suite_runner", "tests.test_isolation", "tests.test_release_consistency",
            "tests.test_user_requirements", "tests.test_audit_regressions",
            "tests.test_atomic_replace", "tests.test_owner_only_acl",
        ],
    },
    "agent-connectors": {
        "note": "MCP connector manifest, stdio client and the dashboard connector surface",
        "python": [
            "tests.test_mcp_registry", "tests.test_mcp_dashboard",
        ],
    },
    "agent-skills": {
        "note": "skill discovery, the pin manifest, the injection audit and the evidence surface",
        "python": [
            "tests.test_skill_registry", "tests.test_skill_dashboard",
            "tests.test_skill_usage",
        ],
        "node": ["tests/skill_evidence.test.mjs"],
    },
    "agent-triggers": {
        "note": "trigger schedules, the fire ledger, the task inbox and the dashboard surface",
        "python": [
            "tests.test_trigger_schedule", "tests.test_run_ledger",
            "tests.test_scheduler", "tests.test_trigger_dashboard",
        ],
    },
    "agent-autopilot": {
        "note": "unattended policy, durable budget, approvals and the dashboard surface",
        "python": [
            "tests.test_autopilot", "tests.test_autopilot_dashboard",
        ],
    },
    "agent-webhooks": {
        "note": "HMAC receiving, the per-hook rate window and the dashboard surface",
        "python": [
            "tests.test_webhook_registry", "tests.test_webhook_dashboard",
        ],
    },
    "agent-watchdog": {
        "note": "the interval loop that turns due slots into fires and runs queued tasks",
        "python": [
            "tests.test_watchdog", "tests.test_watchdog_dashboard",
            "tests.test_review_regressions",
        ],
    },
}

FAILURE_LINE = re.compile(r"^(?:FAIL|ERROR): \S+ \((.+?)\)", re.MULTILINE)
NODE_FAILURE = re.compile(r"^not ok \d+ - (.+?)$", re.MULTILINE)
RAN_TESTS = re.compile(r"^Ran (\d+) tests? in", re.MULTILINE)
NODE_PASS = re.compile(r"^# pass (\d+)$", re.MULTILINE)


def _as_path(entry):
    """Spell a map entry as the file it names, whichever way the runner invokes it."""
    if entry.endswith(".mjs"):
        return entry
    return entry.replace(".", "/", 1) + ".py"


def test_files():
    """Every file the two suites would run, discovered the same way the runners do."""
    directory = ROOT / "tests"
    node = sorted(path.relative_to(ROOT).as_posix()
                  for path in directory.glob("*.test.mjs") if path.is_file())
    python = sorted(f"tests/{path.stem}.py"
                    for path in directory.glob("test_*.py") if path.is_file())
    return node + python


def coverage_problems():
    """Say which test files the map forgets, so a soak cannot claim coverage it lacks.

    The feature map is hand-written, and a forgotten file never runs: the sweep reports
    every iteration green while a whole file's behaviour goes untested. This check turns
    that silence into a refusal before the first iteration starts.
    """
    owners = {}
    for feature, group in FEATURES.items():
        for entry in list(group.get("node") or []) + list(group.get("python") or []):
            owners.setdefault(_as_path(entry), []).append(feature)
    problems = []
    for path in test_files():
        assigned = owners.get(path) or []
        if not assigned:
            problems.append(f"unassigned: {path}")
        elif len(assigned) > 1:
            problems.append(f"owned twice ({', '.join(assigned)}): {path}")
    problems += [f"not a file: {path}" for path in owners if not (ROOT / path).is_file()]
    return problems


def child_env():
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join([str(ROOT), str(ROOT / "tests")])
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    # Live providers cost money; the soak never opts in.
    environment.pop("ROUTEYARD_LIVE", None)
    environment.pop("CLAUDE_CHEAT_LIVE", None)
    # The console variant that found the code-page decoding bug: with this set, children
    # write UTF-8 to a pipeline instead of the code page their parent decodes with.
    if (os.environ.get("SOAK_UTF8_CONSOLE") or "").lower() in ("1", "true", "yes"):
        environment["PYTHONIOENCODING"] = "utf-8"
    return environment


def commands(feature):
    group = FEATURES[feature]
    steps = []
    if group.get("simulation"):
        steps.append(["node", *group["simulation"]])
    if group.get("node"):
        steps.append(["node", "--test", *group["node"]])
    if group.get("python"):
        steps.append([sys.executable, "-B", "-m", "unittest", *group["python"]])
    return steps


def decode(raw):
    return raw.decode("utf-8", "replace")


def run_step(command, timeout):
    started = time.monotonic()
    try:
        completed = subprocess.run(command, cwd=str(ROOT), env=child_env(), timeout=timeout,
                                   capture_output=True)
    except subprocess.TimeoutExpired as error:
        output = decode(error.stdout or b"") + decode(error.stderr or b"")
        return EXIT_INCOMPLETE, output + f"\nTIMEOUT after {timeout}s\n", time.monotonic() - started
    except OSError as error:
        # A missing runtime is an incomplete run, not a passing one.
        return EXIT_INCOMPLETE, f"{command[0]}: {error}\n", time.monotonic() - started
    output = decode(completed.stdout) + decode(completed.stderr)
    return completed.returncode, output, time.monotonic() - started


def failures_in(output):
    found = {match.group(1) for match in FAILURE_LINE.finditer(output)}
    found |= {f"node: {match.group(1).strip()}" for match in NODE_FAILURE.finditer(output)}
    return found


def step_label(command):
    """Name the step in a failure, so a soak failure says which exercise broke.

    A node step runs every file of the feature in one invocation, so naming the first file
    points the reader at the wrong place when another one fails; the count says what ran
    without promising where the failure was.
    """
    if command[1:2] == ["--test"]:
        return f"node tests ({_counted(len(command) - 2, 'file')})"
    modules = [part for part in command if part.startswith("tests.")]
    if modules:
        return f"python tests ({_counted(len(modules), 'module')})"
    for part in command[1:]:
        if part.endswith((".mjs", ".py")):
            return Path(part).name
    return Path(command[0]).name


def _counted(number, word):
    return f"{number} {word}" if number == 1 else f"{number} {word}s"


EXCERPT_MARKER = re.compile(r"^\s*(?:not ok \d+ - |(?:FAIL|ERROR): )")


def excerpt(output, limit=60):
    """The lines that explain a failure: from its first marker, not the tail of the run."""
    lines = output.rstrip().splitlines()
    start = next((index for index, line in enumerate(lines) if EXCERPT_MARKER.match(line)), None)
    if start is None:
        return lines[-limit:]
    return lines[start:start + limit]


def tests_in(output):
    ran = sum(int(value) for value in RAN_TESTS.findall(output))
    ran += sum(int(value) for value in NODE_PASS.findall(output))
    return ran


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--iterations", type=int, default=10)
    parser.add_argument("--feature", action="append", help="repeat only this feature (may repeat)")
    parser.add_argument("--timeout", type=float, default=1800.0, help="deadline per command")
    parser.add_argument("--report", help="write a JSON report to this path")
    parser.add_argument("--list", action="store_true", help="print the feature names and exit")
    parser.add_argument("--check", action="store_true",
                        help="fail when a test file belongs to no feature, then exit")
    args = parser.parse_args(argv)

    if args.list:
        for name, group in FEATURES.items():
            print(f"{name:<24} {group['note']}")
        return EXIT_OK
    problems = coverage_problems()
    if args.check:
        for problem in problems:
            print(problem, file=sys.stderr)
        checked = len(test_files())
        print(f"{checked} test files, {len(problems)} coverage problem(s)")
        return EXIT_USAGE if problems else EXIT_OK
    if args.iterations < 1:
        print("--iterations must be at least 1", file=sys.stderr)
        return EXIT_USAGE
    selected = args.feature or list(FEATURES)
    unknown = [name for name in selected if name not in FEATURES]
    if unknown:
        print(f"unknown feature(s): {', '.join(unknown)}", file=sys.stderr)
        print(f"known: {', '.join(FEATURES)}", file=sys.stderr)
        return EXIT_USAGE
    if problems:
        # A forgotten file never runs, so every iteration would look green without it.
        # Refuse instead of reporting coverage the run does not have.
        for problem in problems:
            print(problem, file=sys.stderr)
        print("add the file above to a feature in FEATURES", file=sys.stderr)
        return EXIT_USAGE

    report = {"iterations": args.iterations, "features": {}}
    code = EXIT_OK
    for feature in selected:
        rows = []
        group = FEATURES[feature]
        print(f"=== {feature}: {group['note']}", flush=True)
        for iteration in range(1, args.iterations + 1):
            step_codes, found, ran = [], set(), 0
            started = time.monotonic()
            for command in commands(feature):
                label = step_label(command)
                step_code, output, _seconds = run_step(command, args.timeout)
                step_codes.append(step_code)
                named = failures_in(output)
                found |= {f"{label}: {item}" for item in sorted(named)}
                ran += tests_in(output)
                if step_code != 0 and not named:
                    # A step that fails without naming a test (crash, timeout, missing
                    # runtime, lost shard) must not be reported as a clean run.
                    tail = " | ".join(output.strip().splitlines()[-3:])[:400]
                    found.add(f"{label}: exit {step_code}: {tail or 'no output'}")
                if step_code != 0 or named:
                    # The test name alone does not say why it failed, and a repeated failure
                    # is only diagnosable from its traceback. Keep the failing block in the log.
                    print(f"    --- {label} exit {step_code}:", flush=True)
                    for line in excerpt(output):
                        print(f"    | {line[:300]}", flush=True)
            elapsed = time.monotonic() - started
            row = {"iteration": iteration, "exit": max(step_codes, default=0),
                   "seconds": round(elapsed, 1), "tests": ran, "failures": sorted(found)}
            rows.append(row)
            status = "ok  " if row["exit"] == 0 and not found else "FAIL"
            print(f"{status} iteration {iteration:>2}/{args.iterations} {elapsed:>7.1f}s "
                  f"tests={ran}" + (f" :: {'; '.join(row['failures'][:3])}" if found else ""), flush=True)
            if row["exit"] != 0:
                code = max(code, row["exit"])
            elif found:
                code = max(code, EXIT_FAILED)
        report["features"][feature] = rows
        failed = [row for row in rows if row["failures"] or row["exit"] != 0]
        print(f"--- {feature}: {len(rows) - len(failed)}/{len(rows)} clean iterations", flush=True)

    if args.report:
        Path(args.report).write_text(json.dumps(report, indent=2), encoding="utf-8")
    if code != EXIT_OK:
        print("\nFAILED: see the failing iterations above", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
