// SPDX-License-Identifier: MIT
// Skill usage evidence: the proxy records which skill a request's history shows was used.
// The read side is tests/test_skill_usage.py; here the observable is the file on disk.
import assert from 'node:assert/strict';
import test from 'node:test';
import { randomUUID } from 'node:crypto';
import { mkdtemp, readFile, rm, stat } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createProxy } from '../claudeRouteProxy.mjs';
import { listenSafe } from './listenSafe.mjs';

const model = 'fixture-model';
const headers = { 'content-type': 'application/json', 'x-local-route-token': 'nonce-fixture',
  authorization: 'Bearer sk-ant-oat-fixture', 'anthropic-beta': 'oauth-2025-04-20' };
const answer = { id: 'msg_fixture', type: 'message', role: 'assistant', model,
  content: [{ type: 'text', text: 'PRIVATE-REPLY' }], stop_reason: 'end_turn',
  usage: { input_tokens: 5, output_tokens: 2 } };

// A valid client history: an assistant tool call and its result, which is exactly where a
// session's evidence lives. The prompt and the tool output must never reach the evidence file.
const readCall = (path, id = 'toolu_read') => ({ role: 'assistant',
  content: [{ type: 'tool_use', id, name: 'Read', input: { file_path: path } }] });
const readResult = (id = 'toolu_read') => ({ role: 'user',
  content: [{ type: 'tool_result', tool_use_id: id, content: 'PRIVATE-SKILL-BODY' }] });
const skillCall = (skill, id = 'toolu_skill') => ({ role: 'assistant',
  content: [{ type: 'tool_use', id, name: 'Skill', input: { skill } }] });
const skillResult = (id = 'toolu_skill') => ({ role: 'user',
  content: [{ type: 'tool_result', tool_use_id: id, content: 'PRIVATE-SKILL-OUTPUT' }] });
const body = (...messages) => ({ model: 'claude-sonnet-5-5', max_tokens: 32,
  messages: [{ role: 'user', content: 'PRIVATE-PROMPT' }, ...messages] });

async function waitRows(path, count) {
  const until = Date.now() + 4000;
  while (Date.now() < until) {
    try {
      const rows = (await readFile(path, 'utf8')).trim().split('\n').filter(Boolean).map(JSON.parse);
      if (rows.length >= count) return rows;
    } catch (error) { if (error.code !== 'ENOENT') throw error; }
    await new Promise(resolve => setTimeout(resolve, 10));
  }
  throw new Error('timed out awaiting skill evidence');
}

async function setup(t, options = {}) {
  const dir = await mkdtemp(join(tmpdir(), 'claude-cheat-skill-'));
  const skills = join(dir, 'skills.jsonl'), instanceId = randomUUID();
  const server = createProxy({ nonce: 'nonce-fixture', provider: 'local',
    localUrl: 'http://127.0.0.1:11434/v1/messages', localModel: model, retryDelayMs: 1,
    cooldownMs: 0, attemptTimeoutMs: 1000, instanceId, skillEventsPath: skills,
    instanceMetricsPath: join(dir, 'metrics.json'),
    fetchImpl: async () => Response.json(answer), ...options });
  await listenSafe(server);
  t.after(async () => {
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
    await rm(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 50 });
  });
  const url = `http://127.0.0.1:${server.address().port}`;
  return { skills, instanceId,
    send: payload => fetch(url + '/v1/messages', { method: 'POST', headers,
      body: JSON.stringify(payload) }) };
}

test('a read of a SKILL.md is recorded as a skill name, never as a path', async t => {
  const f = await setup(t);
  const response = await f.send(body(readCall('C:\\work\\.openclaude\\skills\\demo\\SKILL.md'),
    readResult()));
  assert.equal(response.status, 200);
  const rows = await waitRows(f.skills, 1);
  assert.equal(rows.length, 1);
  assert.deepEqual(Object.keys(rows[0]).sort(),
    ['at', 'event_seq', 'instance_id', 'name', 'schema_version', 'via']);
  assert.equal(rows[0].schema_version, 1);
  assert.equal(rows[0].instance_id, f.instanceId);
  assert.equal(rows[0].event_seq, 1);
  assert.equal(rows[0].name, 'demo');
  assert.equal(rows[0].via, 'read');
  assert.match(rows[0].at, /^\d{4}-\d{2}-\d{2}T/);
  assert.doesNotMatch(JSON.stringify(rows), /PRIVATE|openclaude\\skills|sk-ant|nonce-fixture/);
});

test('a Skill tool call is the stronger evidence and keeps its own event', async t => {
  const f = await setup(t);
  await (await f.send(body(skillCall('release-notes'), skillResult()))).text();
  const rows = await waitRows(f.skills, 1);
  assert.equal(rows[0].name, 'release-notes');
  assert.equal(rows[0].via, 'skill');
});

test('both shapes in one request are recorded in the order they appear', async t => {
  const f = await setup(t);
  await (await f.send(body(
    readCall('/repo/.claude/skills/audit/SKILL.md', 'toolu_a'), readResult('toolu_a'),
    skillCall('release-notes', 'toolu_b'), skillResult('toolu_b')))).text();
  const rows = await waitRows(f.skills, 2);
  assert.deepEqual(rows.map(row => [row.event_seq, row.name, row.via]),
    [[1, 'audit', 'read'], [2, 'release-notes', 'skill']]);
});

test('a name seen twice in one request is recorded once', async t => {
  const f = await setup(t);
  await (await f.send(body(
    readCall('/a/skills/demo/SKILL.md', 'toolu_a'), readResult('toolu_a'),
    readCall('/b/skills/demo/SKILL.md', 'toolu_b'), readResult('toolu_b')))).text();
  const rows = await waitRows(f.skills, 1);
  await new Promise(resolve => setTimeout(resolve, 50));
  assert.equal((await readFile(f.skills, 'utf8')).trim().split('\n').length, 1);
  assert.equal(rows[0].name, 'demo');
});

test('ordinary tools and files are not evidence', async t => {
  const f = await setup(t);
  await (await f.send(body(
    readCall('/repo/README.md', 'toolu_a'), readResult('toolu_a'),
    readCall('/repo/skills/not a slug/SKILL.md', 'toolu_b'), readResult('toolu_b'),
    { role: 'assistant', content: [{ type: 'tool_use', id: 'toolu_c', name: 'Grep',
      input: { pattern: 'x', file_path: '/repo/skills/demo/SKILL.md' } }] },
    { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'toolu_c', content: 'ok' }] },
  ))).text();
  // The evidence file only appears when something was recorded; a short wait proves absence.
  await new Promise(resolve => setTimeout(resolve, 150));
  await assert.rejects(stat(f.skills), error => error.code === 'ENOENT');
});

test('the scan is bounded per request', async t => {
  const f = await setup(t);
  const messages = [];
  for (let index = 0; index < 20; index += 1) {
    messages.push(skillCall(`skill-${index}`, `toolu_${index}`), skillResult(`toolu_${index}`));
  }
  await (await f.send(body(...messages))).text();
  const rows = await waitRows(f.skills, 8);
  await new Promise(resolve => setTimeout(resolve, 50));
  const written = (await readFile(f.skills, 'utf8')).trim().split('\n');
  assert.equal(written.length, 8);
  assert.deepEqual(rows.map(row => row.name), Array.from({ length: 8 }, (_v, i) => `skill-${i}`));
});

test('without an evidence path nothing is written and the request still routes', async t => {
  const f = await setup(t, { skillEventsPath: undefined });
  const response = await f.send(body(skillCall('demo'), skillResult()));
  assert.equal(response.status, 200);
  await assert.rejects(stat(f.skills), error => error.code === 'ENOENT');
});

test('a malformed history is ignored instead of breaking the request', async t => {
  const f = await setup(t);
  const response = await f.send({ model: 'claude-sonnet-5-5', max_tokens: 32,
    messages: [{ role: 'user', content: 'PRIVATE-PROMPT' },
      { role: 'assistant', content: null },
      { role: 'user', content: [null, { type: 'tool_use' }, { type: 'tool_use', name: 'Read' },
        { type: 'tool_use', name: 'Read', input: { file_path: 42 } },
        { type: 'tool_use', name: 'Read', input: { file_path: '/s/demo/SKILL.md', extra: 'x' } }] },
    ] });
  assert.equal(response.status, 200);
  const rows = await waitRows(f.skills, 1);
  assert.equal(rows[0].name, 'demo');
});
