// SPDX-License-Identifier: MIT
// Run the node:test files in shards, and fail when a shard does not finish.
//
// `node --test` exits zero when the process ends before the runner reports, for example
// when a test calls process.exit(0) or a worker is killed by a watchdog. The shard then
// looks green while its files never ran. This runner writes a JUnit report and requires
// that report to be complete: a missing or truncated report is exit 3 (incomplete), which
// is distinct from a failing test (exit 1).
//
// Usage:
//   node tests/run_node_tests.mjs
//   node tests/run_node_tests.mjs --shards 2 --shard-index 1
//   node tests/run_node_tests.mjs --tests-dir <dir>   (used by the runner's own tests)
import { spawnSync } from 'node:child_process';
import { existsSync, mkdtempSync, readFileSync, readdirSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(HERE, '..');

export const EXIT_OK = 0;
export const EXIT_FAILED = 1;
export const EXIT_USAGE = 2;
export const EXIT_INCOMPLETE = 3;

export function parseArgs(argv) {
  const options = { shards: 1, shardIndex: 1, testsDir: HERE, timeoutSeconds: 1800, verbose: false };
  for (let index = 0; index < argv.length; index++) {
    const flag = argv[index];
    const take = () => {
      const value = argv[++index];
      if (value === undefined) throw new UsageError(`${flag} needs a value`);
      return value;
    };
    if (flag === '--shards') options.shards = Number(take());
    else if (flag === '--shard-index') options.shardIndex = Number(take());
    else if (flag === '--tests-dir') options.testsDir = resolve(take());
    else if (flag === '--timeout-seconds') options.timeoutSeconds = Number(take());
    else if (flag === '--verbose' || flag === '-v') options.verbose = true;
    else if (flag === '--help' || flag === '-h') throw new UsageError('');
    else throw new UsageError(`unknown argument: ${flag}`);
  }
  if (!Number.isInteger(options.shards) || options.shards < 1) throw new UsageError('--shards must be a positive integer');
  if (!Number.isInteger(options.shardIndex) || options.shardIndex < 1 || options.shardIndex > options.shards) {
    throw new UsageError(`--shard-index must be between 1 and ${options.shards}`);
  }
  if (!Number.isFinite(options.timeoutSeconds) || options.timeoutSeconds <= 0) {
    throw new UsageError('--timeout-seconds must be positive');
  }
  return options;
}

export class UsageError extends Error {}

export function discover(testsDir) {
  return readdirSync(testsDir)
    .filter(name => name.endsWith('.test.mjs'))
    .sort();
}

// Contiguous shards: the same index always runs the same files, so a rerun is comparable.
export function shardOf(files, index, count) {
  return files.filter((_, position) => position % count === index - 1);
}

export function readReport(path, selectedFiles) {
  if (!existsSync(path)) {
    return { problem: 'the shard produced no JUnit report (node exited before the runner reported)' };
  }
  const report = readFileSync(path, 'utf8');
  if (!report.trimEnd().endsWith('</testsuites>')) {
    return { problem: 'the JUnit report is truncated' };
  }
  const count = label => {
    const match = new RegExp(`<!--\\s*${label}\\s+(\\d+)\\s*-->`).exec(report);
    return match ? Number(match[1]) : null;
  };
  const tests = count('tests');
  if (tests === null) return { problem: 'the JUnit report has no test count' };
  const failures = count('fail') ?? 0;
  const cancelled = count('cancelled') ?? 0;

  // node writes a single testcase named after the file when the file never reported
  // from inside: a bare placeholder means the process ended early (still exit 0), while
  // one carrying a failure is an ordinary import error.
  const cases = [];
  const pattern = /<testcase\b([^>]*?)(\/>|>([\s\S]*?)<\/testcase>)/g;
  for (let match = pattern.exec(report); match; match = pattern.exec(report)) {
    const attrs = match[1];
    const body = match[3] ?? '';
    const attribute = name => new RegExp(`\\b${name}="([^"]*)"`).exec(attrs)?.[1];
    cases.push({
      name: attribute('name'),
      file: attribute('file'),
      failed: /failure=|error=|<failure\b|<error\b/.test(attrs + body),
    });
  }
  const silent = cases.filter(entry => {
    if (!entry.file || entry.failed) return false;
    const name = entry.file.replace(/\\/g, '/').split('/').pop();
    // node uses the relative file name when the shard runs from the tests directory and
    // the absolute one otherwise; either way a placeholder is the file, not a test.
    return entry.name === entry.file || entry.name === name;
  }).map(entry => entry.file);
  const covered = new Set(cases.map(entry => entry.file && entry.file.replace(/\\/g, '/').split('/').pop()));
  const missing = selectedFiles.filter(name => !covered.has(name));
  if (silent.length) {
    return { problem: `these file(s) ended before the runner reported: ${silent.join(', ')}` };
  }
  if (missing.length) {
    return { problem: `the report has no result for: ${missing.join(', ')}` };
  }
  if (cancelled > 0) {
    return { problem: `${cancelled} test(s) were cancelled, so the shard did not finish` };
  }
  return { tests, failures, errors: 0 };
}

export function main(argv = process.argv.slice(2)) {
  let options;
  try {
    options = parseArgs(argv);
  } catch (error) {
    if (error instanceof UsageError) {
      if (error.message) console.error(error.message);
      console.error('usage: node tests/run_node_tests.mjs [--shards N] [--shard-index K] [--tests-dir DIR]');
      return EXIT_USAGE;
    }
    throw error;
  }

  const all = discover(options.testsDir);
  if (all.length === 0) {
    console.error(`no *.test.mjs files in ${options.testsDir}`);
    return EXIT_USAGE;
  }
  const selected = shardOf(all, options.shardIndex, options.shards);
  const label = `${options.shardIndex}/${options.shards}`;
  if (selected.length === 0) {
    console.log(`shard ${label}: nothing to run (${all.length} file(s) in the suite)`);
    return EXIT_OK;
  }
  console.log(`shard ${label}: ${selected.length} of ${all.length} file(s): ${selected.join(', ')}`);

  const work = mkdtempSync(join(tmpdir(), 'node-shard-'));
  const reportPath = join(work, 'junit.xml');
  const started = Date.now();
  // Run from the repository root with absolute paths: several test files spawn
  // `node tests/simulate.mjs`, which only resolves when the working directory is the root.
  // Passing absolute files keeps a custom --tests-dir working with the same rule.
  const files = selected.map(name => join(options.testsDir, name));
  const command = ['--test', '--test-reporter=spec', '--test-reporter-destination=stdout',
    '--test-reporter=junit', `--test-reporter-destination=${reportPath}`, ...files];
  const run = spawnSync(process.execPath, command, {
    cwd: ROOT, stdio: 'inherit', timeout: options.timeoutSeconds * 1000, env: process.env,
  });
  const timedOut = run.error?.code === 'ETIMEDOUT' || run.signal === 'SIGTERM';
  if (timedOut) {
    console.error(`shard ${label}: deadline of ${options.timeoutSeconds}s reached; the shard is incomplete`);
    rmSync(work, { recursive: true, force: true });
    return EXIT_INCOMPLETE;
  }

  const summary = readReport(reportPath, selected);
  rmSync(work, { recursive: true, force: true });
  if (summary.problem) {
    console.error(`shard ${label}: INCOMPLETE — ${summary.problem}`);
    return EXIT_INCOMPLETE;
  }
  const seconds = ((Date.now() - started) / 1000).toFixed(1);
  console.log(`shard ${label}: ran ${summary.tests} test(s) in ${seconds}s, failures=${summary.failures}, errors=${summary.errors}`);
  return summary.failures === 0 && summary.errors === 0 ? EXIT_OK : EXIT_FAILED;
}

if (process.argv[1] && resolve(process.argv[1]) === resolve(fileURLToPath(import.meta.url))) {
  process.exit(main());
}
