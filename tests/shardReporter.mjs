// SPDX-License-Identifier: MIT
// A node:test reporter that records what a shard actually ran, as JSON.
//
// The shard runner has to know two things that `node --test`'s own reporters cannot
// answer on every supported runtime:
//
//   * which files finished a run, so a file that vanished is visible;
//   * which files "passed" without running a single test, because the process ended
//     early (node reports that as one passing test named after the file).
//
// The JUnit reporter carries the file in a `file` attribute only from Node 23 on, and CI
// runs Node 22, where every <testcase> is just `name`/`classname`/`time`. The reporter
// API is the same on both versions and sets `data.file` on every event, so the runner
// reads this report instead of JUnit.
import { writeFileSync } from 'node:fs';

const TOTALS = /^(tests|pass|fail|cancelled|skipped|todo) (\d+)$/;

function normalize(path) {
  return typeof path === 'string' ? path.replace(/\\/g, '/') : null;
}

export default async function* shardReporter(source) {
  const finished = new Set();
  const tested = new Set();
  const passedAsFile = new Set();
  const totals = {};

  for await (const event of source) {
    const data = event.data ?? {};
    const file = normalize(data.file);
    if (event.type === 'test:diagnostic') {
      // node prints the run totals once, after every file has reported. They are the
      // authoritative counts; the per-event counters below are only a fallback.
      const match = TOTALS.exec(String(data.message ?? '').trim());
      if (match) totals[match[1]] = Number(match[2]);
      continue;
    }
    if (!file) continue;
    // Every finished file emits its own summary, on Node 22 and 26 alike.
    if (event.type === 'test:summary') {
      finished.add(file);
      continue;
    }
    if (event.type === 'test:complete') {
      if (normalize(data.name) === file) finished.add(file);
      continue;
    }
    if (event.type !== 'test:pass' && event.type !== 'test:fail') continue;
    // A file-level event is named after the file itself; a test is named after the test.
    if (normalize(data.name) === file) {
      // node marks the whole file as passing when the process ended before the file
      // reported, so a file-level pass with no test-level event of its own means the
      // shard lost that file's tests while still exiting zero.
      if (event.type === 'test:pass') passedAsFile.add(file);
      else finished.add(file);
      continue;
    }
    tested.add(file);
  }

  const placeholders = [...passedAsFile].filter(file => !tested.has(file)).sort();
  writeFileSync(process.env.NODE_SHARD_REPORT, JSON.stringify({
    tests: totals.tests ?? 0,
    failures: totals.fail ?? 0,
    cancelled: totals.cancelled ?? 0,
    files: [...finished].sort(),
    placeholders,
  }));
}
