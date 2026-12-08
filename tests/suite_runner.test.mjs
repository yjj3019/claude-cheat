// SPDX-License-Identifier: MIT
// The node shard runner must tell a passing shard, a failing test, and a shard that lost
// tests apart. It used to be impossible to see the third case: `node --test` exits zero
// when a file ends early, so a whole file could disappear while CI stayed green.
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const HERE = dirname(fileURLToPath(import.meta.url));
const RUNNER = resolve(HERE, 'run_node_tests.mjs');

const EXIT_OK = 0;
const EXIT_FAILED = 1;
const EXIT_USAGE = 2;
const EXIT_INCOMPLETE = 3;

function fixture(t, files) {
  const dir = mkdtempSync(join(tmpdir(), 'node-runner-test-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  for (const [name, source] of Object.entries(files)) writeFileSync(join(dir, name), source);
  return dir;
}

function run(testsDir, ...args) {
  // NODE_TEST_CONTEXT marks "this process is a child of a test run"; leaving it set makes
  // node refuse to run the nested files, which would turn every case into a harness error.
  const environment = { ...process.env };
  delete environment.NODE_TEST_CONTEXT;
  return spawnSync(process.execPath, [RUNNER, '--tests-dir', testsDir, ...args],
    { cwd: HERE, env: environment, encoding: 'utf8', timeout: 120000, stdio: ['ignore', 'pipe', 'pipe'] });
}

test('a passing shard exits zero', t => {
  const dir = fixture(t, { 'a.test.mjs': "import test from 'node:test';\ntest('fine', () => {});\n" });
  const done = run(dir);
  assert.equal(done.status, EXIT_OK, done.stderr);
  assert.match(done.stdout, /ran 1 test/);
});

test('a failing test exits one', t => {
  const dir = fixture(t, {
    'a.test.mjs': "import test from 'node:test';\nimport assert from 'node:assert/strict';\n"
      + "test('bad', () => assert.equal(1, 2));\n",
  });
  const done = run(dir);
  assert.equal(done.status, EXIT_FAILED, done.stdout + done.stderr);
});

test('a file that ends before the runner reports is incomplete, not passing', t => {
  // node reports such a file as a single passing testcase named after the file itself.
  const dir = fixture(t, {
    'a.test.mjs': "import test from 'node:test';\ntest('dies', () => { process.exit(0); });\n"
      + "test('never', () => {});\n",
  });
  const done = run(dir);
  assert.equal(done.status, EXIT_INCOMPLETE, done.stdout + done.stderr);
  assert.match(done.stderr, /ended before the runner reported/);
});

test('an out-of-range shard index is a usage error', t => {
  const dir = fixture(t, { 'a.test.mjs': "import test from 'node:test';\ntest('fine', () => {});\n" });
  const done = run(dir, '--shards', '2', '--shard-index', '3');
  assert.equal(done.status, EXIT_USAGE);
});

test('shards are stable and disjoint', t => {
  const files = {};
  for (let index = 0; index < 4; index++) {
    files[`m${index}.test.mjs`] = `import test from 'node:test';\ntest('t${index}', () => {});\n`;
  }
  const dir = fixture(t, files);
  const first = run(dir, '--shards', '2', '--shard-index', '1');
  const second = run(dir, '--shards', '2', '--shard-index', '2');
  assert.equal(first.status, EXIT_OK, first.stderr);
  assert.equal(second.status, EXIT_OK, second.stderr);
  const filesOf = output => new Set(/file\(s\): (.+)$/m.exec(output)?.[1].split(', ') ?? []);
  const left = filesOf(first.stdout);
  const right = filesOf(second.stdout);
  assert.equal([...left].filter(name => right.has(name)).length, 0, 'shards must not overlap');
  assert.equal(left.size + right.size, 4, 'shards must cover every file');
});
