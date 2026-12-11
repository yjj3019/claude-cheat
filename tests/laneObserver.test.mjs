import test from 'node:test';
import assert from 'node:assert/strict';
import { createLaneObserver } from '../laneObserver.mjs';

const SESSION = '0f3b1c2e-4d5a-4b6c-8d7e-9f0a1b2c3d4e';
const base = { session: SESSION, system: [{ type: 'text', text: 'You are Claude Code' }, { type: 'text', text: 'Role and rules' }], tools: [{ name: 'Read' }],
  model: 'local-a', messages: 4 };
const usage = (input, read = null, write = null) => ({ input_tokens: input, cache_read_input_tokens: read, cache_creation_input_tokens: write });
const kinds = events => events.map(event => event.kind);

test('the first request of a lane only sets the baseline', () => {
  const lanes = createLaneObserver();
  assert.deepEqual(lanes.observe({ ...base, usage: usage(10, 9000) }), []);
});

test('a cache read that falls is classified by what changed', () => {
  for (const [label, change, kind] of [
    ['tools', { tools: [{ name: 'Read' }, { name: 'Bash' }] }, 'tools_changed'],
    ['system', { system: [{ type: 'text', text: 'You are Claude Code' }, { type: 'text', text: 'Role and rules' }, { type: 'text', text: 'extra' }] }, 'system_changed'],
    ['model', { model: 'local-b' }, 'model_changed'],
    ['nothing', {}, 'unknown'],
  ]) {
    const lanes = createLaneObserver();
    lanes.observe({ ...base, usage: usage(10, 9000) });
    const events = lanes.observe({ ...base, messages: 6, ...change, usage: usage(8010, 1000) });
    assert.deepEqual(kinds(events), ['cache_break'], label);
    assert.equal(events[0].fields.cause, kind, label);
  }
});

test('a pause longer than the cache lifetime is a ttl break', () => {
  let time = 1000;
  const lanes = createLaneObserver({ now: () => time });
  lanes.observe({ ...base, usage: usage(10, 9000) });
  time += 6 * 60 * 1000;
  const events = lanes.observe({ ...base, messages: 6, usage: usage(8910, 100) });
  assert.equal(events[0].fields.cause, 'ttl');
});

test('small or unreported drops are not breaks, and a missing figure is never read as zero', () => {
  const lanes = createLaneObserver();
  lanes.observe({ ...base, usage: usage(10, 9000) });
  assert.deepEqual(lanes.observe({ ...base, messages: 6, usage: usage(310, 8700) }), [], 'a 3% drop is noise');
  assert.deepEqual(lanes.observe({ ...base, messages: 8, usage: usage(8700, null) }), [], 'unreported is not zero');
  assert.deepEqual(kinds(lanes.observe({ ...base, messages: 10, usage: usage(8500, 1500) })), ['cache_break'], 'the earlier figure was kept, not reset');
  const small = createLaneObserver();
  small.observe({ ...base, usage: usage(10, 1500) });
  assert.deepEqual(small.observe({ ...base, messages: 6, usage: usage(1410, 100) }), [], 'under the 2000-token floor');
});

test('a shorter conversation is a compaction, not a cache break', () => {
  const lanes = createLaneObserver();
  lanes.observe({ ...base, messages: 40, usage: usage(10, 90000) });
  assert.deepEqual(lanes.observe({ ...base, messages: 6, usage: usage(10, 500) }), []);
});

test('fewer reported tokens for a longer conversation is flagged as suspected truncation', () => {
  const lanes = createLaneObserver();
  lanes.observe({ ...base, messages: 10, usage: usage(30000) });
  const events = lanes.observe({ ...base, messages: 12, usage: usage(12000) });
  assert.deepEqual(kinds(events), ['context_regression']);
  assert.deepEqual(events[0].fields, { previous_tokens: 30000, tokens: 12000, messages_before: 10, messages: 12 });
});

test('regression needs a real drop, growth in messages and reported figures', () => {
  const lanes = createLaneObserver();
  lanes.observe({ ...base, messages: 10, usage: usage(30000) });
  assert.deepEqual(lanes.observe({ ...base, messages: 12, usage: usage(27000) }), [], 'a 10% drop is noise');
  assert.deepEqual(lanes.observe({ ...base, messages: 12, usage: usage(5000) }), [], 'same message count');
  assert.deepEqual(lanes.observe({ ...base, messages: 14, usage: { input_tokens: null } }), [], 'unreported');
});

test('cached tokens count toward the prompt size so caching alone never looks like truncation', () => {
  const lanes = createLaneObserver();
  lanes.observe({ ...base, messages: 10, usage: usage(30000, 0, 0) });
  assert.deepEqual(lanes.observe({ ...base, messages: 12, usage: usage(500, 31000, 0) }), []);
});

test('lanes are separated by session and by the start of the system prompt', () => {
  const lanes = createLaneObserver();
  lanes.observe({ ...base, usage: usage(10, 9000) });
  const subagent = { ...base, system: [{ type: 'text', text: 'You are a code search subagent' }] };
  assert.deepEqual(lanes.observe({ ...subagent, usage: usage(10, 100) }), [], 'a subagent has its own baseline');
  assert.deepEqual(lanes.observe({ ...base, session: '1f3b1c2e-4d5a-4b6c-8d7e-9f0a1b2c3d4e', usage: usage(10, 100) }), []);
});

// Real Claude Code requests start with a metadata block that is not prompt text.
const realSystem = (header, ...rest) => [{ type: 'text', text: `x-anthropic-billing-header: cc_version=2.1.345.863; ${header}` },
  { type: 'text', text: "You are Claude Code, Anthropic's official CLI for Claude." }, { type: 'text', text: 'Long instructions ' + 'x'.repeat(500) }, ...rest];

test('a metadata block that changes on every request neither splits the lane nor reads as a system change', () => {
  const lanes = createLaneObserver();
  lanes.observe({ ...base, system: realSystem('cch=aaaa1'), usage: usage(10, 9000) });
  const events = lanes.observe({ ...base, system: realSystem('cch=bbbb2'), messages: 6, usage: usage(8010, 1000) });
  assert.deepEqual(events.map(event => event.fields.cause), ['unknown'], 'same lane, and the header is not the cause');
});

test('a real system change after the metadata block is still named', () => {
  const lanes = createLaneObserver();
  lanes.observe({ ...base, system: realSystem('cch=aaaa1'), usage: usage(10, 9000) });
  const events = lanes.observe({ ...base, system: realSystem('cch=aaaa1', { type: 'text', text: 'new rule' }), messages: 6, usage: usage(8010, 1000) });
  assert.deepEqual(events.map(event => event.fields.cause), ['system_changed']);
});

test('a subagent with a different identity block has its own lane', () => {
  const lanes = createLaneObserver();
  lanes.observe({ ...base, system: realSystem('cch=aaaa1'), usage: usage(10, 9000) });
  const subagent = [realSystem('cch=aaaa1')[0], { type: 'text', text: 'You are an agent for Claude Code. Search the code.' }];
  assert.deepEqual(lanes.observe({ ...base, system: subagent, messages: 2, usage: usage(10, 100) }), []);
});

test('without a session id nothing is observed or remembered', () => {
  const lanes = createLaneObserver();
  lanes.observe({ ...base, session: null, usage: usage(10, 9000) });
  assert.deepEqual(lanes.observe({ ...base, session: null, messages: 6, usage: usage(10, 100) }), []);
  assert.equal(lanes.size(), 0);
});

test('the lane table is bounded and expires idle lanes', () => {
  let time = 0;
  const lanes = createLaneObserver({ maxLanes: 3, ttlMs: 1000, now: () => time });
  for (let i = 0; i < 10; i++) lanes.observe({ ...base, session: `${i}f3b1c2e-4d5a-4b6c-8d7e-9f0a1b2c3d4e`, usage: usage(10, 9000) });
  assert.ok(lanes.size() <= 3);
  time += 5000;
  lanes.observe({ ...base, usage: usage(10, 9000) });
  assert.equal(lanes.size(), 1);
});

test('events carry counts and a cause only, never prompt text', () => {
  const lanes = createLaneObserver();
  const secret = 'SECRET_PROMPT_TEXT';
  lanes.observe({ ...base, system: [{ type: 'text', text: secret }], usage: usage(10, 9000) });
  const events = lanes.observe({ ...base, system: [{ type: 'text', text: secret + '2' }], messages: 6, usage: usage(10, 100) });
  assert.doesNotMatch(JSON.stringify(events), /SECRET/);
});
