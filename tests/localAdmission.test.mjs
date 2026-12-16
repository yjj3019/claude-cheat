// SPDX-License-Identifier: MIT
import assert from 'node:assert/strict';
import test from 'node:test';
import { createProxy, requestShape } from '../claudeRouteProxy.mjs';
import { listenSafe } from './listenSafe.mjs';

const MODEL = 'shared-local';
const LOCAL = 'http://127.0.0.1:11434/v1/messages';
const PLAN = 'https://api.anthropic.com/v1/messages';
const headers = { 'content-type': 'application/json', 'x-local-route-token': 'admission-test',
  authorization: 'Bearer sk-ant-oat-admission-test', 'anthropic-beta': 'oauth-2025-04-20' };
const body = { model: 'claude-sonnet-5-5', max_tokens: 321, messages: [{ role: 'user', content: 'preserve this' }] };
const response = options => Response.json({ id: 'msg_test', type: 'message', role: 'assistant',
  model: JSON.parse(options.body).model, content: [{ type: 'text', text: 'ok' }], stop_reason: 'end_turn',
  usage: { input_tokens: 5, output_tokens: 1 } });
const deferred = () => { let resolve; const promise = new Promise(r => { resolve = r; }); return { promise, resolve }; };
async function waitFor(predicate) {
  const deadline = Date.now() + 3000;
  while (!await predicate()) {
    assert.ok(Date.now() < deadline, 'condition should become true');
    await new Promise(r => setTimeout(r, 5));
  }
}
async function fixture(t, fetchImpl, options = {}) {
  const server = createProxy({ nonce: 'admission-test', provider: 'local', localUrl: LOCAL,
    localModel: MODEL, retryDelayMs: 0, attemptTimeoutMs: 2000, localConcurrency: 1,
    localQueueLimit: 1, localQueueWaitMs: 1000, ...options, fetchImpl });
  await listenSafe(server);
  t.after(async () => { server.closeAllConnections(); await new Promise(r => server.close(r)); });
  const base = `http://127.0.0.1:${server.address().port}`;
  return {
    send: signal => fetch(base + '/v1/messages', { method: 'POST', headers, body: JSON.stringify(body), signal }),
    post: payload => fetch(base + '/v1/messages', { method: 'POST', headers, body: JSON.stringify(payload) }),
    metrics: async () => (await fetch(base + '/api/metrics', { headers })).json(),
  };
}

for (const count of [4, 8]) {
  test(`${count} parallel Local turns keep two slots and complete without Plan fallback`, async t => {
    const gate = deferred(); let active = 0, peak = 0, calls = 0;
    const { send, metrics } = await fixture(t, async (url, options) => {
      assert.equal(url, LOCAL);
      calls++; active++; peak = Math.max(peak, active);
      await gate.promise;
      active--;
      return response(options);
    }, { localConcurrency: 2, localQueueLimit: 8, localQueueWaitMs: 60000, attemptTimeoutMs: 15000 });
    const pending = Array.from({ length: count }, () => send());
    try {
      await waitFor(async () => (await metrics()).localAdmission.queued === count - 2);
      if (count === 8) await new Promise(resolve => setTimeout(resolve, 1500));
      const waiting = await metrics();
      assert.equal(waiting.localAdmission.active, 2);
      assert.equal(waiting.localAdmission.queued, count - 2);
      assert.equal(waiting.routes.plan, 0);
    } finally { gate.resolve(); }
    for (const answer of await Promise.all(pending)) { assert.equal(answer.status, 200); await answer.text(); }
    const final = await metrics();
    assert.equal(calls, count); assert.equal(peak, 2);
    assert.equal(final.routes.external, count); assert.equal(final.routes.plan, 0);
    assert.equal(final.localAdmission.active, 0); assert.equal(final.localAdmission.queued, 0);
  });
}

test('Local queue wait defaults to 60 seconds and honors a bounded environment override', async t => {
  const previous = process.env.ROUTE_LOCAL_QUEUE_WAIT_MS;
  t.after(() => { if (previous === undefined) delete process.env.ROUTE_LOCAL_QUEUE_WAIT_MS;
    else process.env.ROUTE_LOCAL_QUEUE_WAIT_MS = previous; });
  delete process.env.ROUTE_LOCAL_QUEUE_WAIT_MS;
  const base = await fixture(t, async (_url, options) => response(options), { localQueueWaitMs: undefined });
  assert.equal((await base.metrics()).localAdmission.queueWaitMs, 60000);
  process.env.ROUTE_LOCAL_QUEUE_WAIT_MS = '15000';
  const custom = await fixture(t, async (_url, options) => response(options), { localQueueWaitMs: undefined });
  assert.equal((await custom.metrics()).localAdmission.queueWaitMs, 15000);
  for (const invalid of ['invalid', '-1', '600001', 'Infinity', '²', '６５', '1.5', '']) {
    process.env.ROUTE_LOCAL_QUEUE_WAIT_MS = invalid;
    assert.throws(() => createProxy({ nonce: 'admission-test', provider: 'local', localUrl: LOCAL,
      localModel: MODEL }), /Invalid Local admission limits/);
  }
});

test('Local queue bounds concurrency, rejects overflow without Plan and preserves token payload', async t => {
  const gate = deferred(); let localCalls = 0, planCalls = 0;
  const { send, metrics } = await fixture(t, async (url, options) => {
    if (url === PLAN) { planCalls++; return response(options); }
    localCalls++;
    assert.equal(JSON.parse(options.body).max_tokens, 321);
    assert.deepEqual(JSON.parse(options.body).messages, body.messages);
    if (localCalls === 1) await gate.promise;
    return response(options);
  });
  const first = send(); await waitFor(() => localCalls === 1);
  const second = send(); await waitFor(async () => (await metrics()).localAdmission.queued === 1);
  assert.equal((await send()).status, 503);
  assert.equal(planCalls, 0); assert.equal(localCalls, 1);
  gate.resolve(); await (await first).text(); await (await second).text();
  const m = await metrics();
  assert.deepEqual(m.localAdmission, { active: 0, queued: 0, rejected: 1, scope: 'session', concurrency: 1, queueLimit: 1, queueWaitMs: 1000 });
  assert.equal(m.circuitOpens, 0); assert.equal(localCalls, 2);
});

test('Local queued cancellation removes its entry and releases active permits', async t => {
  const gate = deferred(); let calls = 0;
  const { send, metrics } = await fixture(t, async (_url, options) => {
    if (++calls === 1) await gate.promise;
    return response(options);
  });
  const first = send(); await waitFor(() => calls === 1);
  const controller = new AbortController();
  const cancelled = send(controller.signal).catch(error => error);
  await waitFor(async () => (await metrics()).localAdmission.queued === 1);
  controller.abort(); await cancelled;
  await waitFor(async () => (await metrics()).localAdmission.queued === 0);
  gate.resolve(); await (await first).text(); await (await send()).text();
  const m = await metrics(); assert.equal(calls, 2); assert.equal(m.localAdmission.active, 0);
  assert.equal(m.localAdmission.rejected, 0);
});

test('Local-only expired queue returns 503 without Plan or circuit changes', async t => {
  const gate = deferred(); let calls = 0;
  const { send, metrics } = await fixture(t, async (url, options) => {
    assert.equal(url, LOCAL); calls++; await gate.promise; return response(options);
  }, { localOnly: true, localQueueWaitMs: 20 });
  const first = send(); await waitFor(() => calls === 1);
  const busy = await send(); assert.equal(busy.status, 503);
  assert.equal(busy.headers.get('retry-after'), '1'); assert.match(await busy.text(), /local_busy/);
  const m = await metrics(); assert.equal(m.externalAttempts, 1); assert.equal(m.circuitOpens, 0);
  gate.resolve(); await (await first).text();
});

for (const status of [429, 503, 529]) {
  test(`Local ${status} long Retry-After skips early retries and keeps cooldown`, async t => {
    let calls = 0, plan = 0;
    const { send, metrics } = await fixture(t, async (url, options) => {
      if (url === PLAN) { plan++; return response(options); }
      calls++; return new Response('busy', { status, headers: { 'retry-after': '120' } });
    }, { retryMaxWaitMs: 10, cooldownMs: 1 });
    await (await send()).text(); await (await send()).text();
    assert.equal(calls, 1); assert.equal(plan, 0);
    const m = await metrics(); assert.equal(m.retries, 0);
    assert.equal(m.localAdmission.active, 0); assert.equal(m.rateLimit.retryAfterMs, 120000);
  });
}

test('Queued Local request rechecks a newly opened breaker', async t => {
  const gate = deferred(); let calls = 0;
  const { send, metrics } = await fixture(t, async (url, options) => {
    if (url === PLAN) return response(options);
    calls++; await gate.promise;
    return new Response('busy', { status: 503, headers: { 'retry-after': '120' } });
  }, { retryMaxWaitMs: 10 });
  const first = send(); await waitFor(() => calls === 1);
  const second = send(); await waitFor(async () => (await metrics()).localAdmission.queued === 1);
  gate.resolve(); await (await first).text(); await (await second).text();
  assert.equal(calls, 1); assert.equal((await metrics()).localAdmission.active, 0);
  assert.equal((await metrics()).circuitOpens, 1);
});

test('Local congestion retries back off while successful replies release capacity', async t => {
  const stamps = [];
  const { send, metrics } = await fixture(t, async (_url, options) => {
    stamps.push(Date.now());
    return stamps.length < 4 ? new Response('busy', { status: 503 }) : response(options);
  }, { retryDelayMs: 30, retryMaxWaitMs: 1000 });
  await (await send()).text();
  assert.equal(stamps.length, 4);
  for (let i = 1; i < stamps.length; i++) assert.ok(stamps[i] - stamps[i - 1] >= 30 * (2 ** (i - 1)) - 5);
  assert.equal((await metrics()).localAdmission.active, 0);
});

test('Local admission concurrency and queue limit honor bounded environment overrides', async t => {
  const names = ['ROUTE_LOCAL_CONCURRENCY', 'ROUTE_LOCAL_QUEUE_LIMIT'];
  const previous = Object.fromEntries(names.map(name => [name, process.env[name]]));
  t.after(() => { for (const name of names) {
    if (previous[name] === undefined) delete process.env[name]; else process.env[name] = previous[name]; } });
  for (const name of names) delete process.env[name];
  const defaults = await fixture(t, async (_url, options) => response(options),
    { localConcurrency: undefined, localQueueLimit: undefined });
  assert.equal((await defaults.metrics()).localAdmission.concurrency, 2);
  assert.equal((await defaults.metrics()).localAdmission.queueLimit, 8);
  process.env.ROUTE_LOCAL_CONCURRENCY = '4';
  process.env.ROUTE_LOCAL_QUEUE_LIMIT = '16';
  const tuned = await fixture(t, async (_url, options) => response(options),
    { localConcurrency: undefined, localQueueLimit: undefined });
  const admission = (await tuned.metrics()).localAdmission;
  assert.equal(admission.concurrency, 4);
  assert.equal(admission.queueLimit, 16);
  for (const [name, invalid] of [['ROUTE_LOCAL_CONCURRENCY', '0'], ['ROUTE_LOCAL_CONCURRENCY', '65'],
    ['ROUTE_LOCAL_CONCURRENCY', 'invalid'], ['ROUTE_LOCAL_CONCURRENCY', '²'], ['ROUTE_LOCAL_CONCURRENCY', '６５'],
    ['ROUTE_LOCAL_QUEUE_LIMIT', '-1'],
    ['ROUTE_LOCAL_QUEUE_LIMIT', '257'], ['ROUTE_LOCAL_QUEUE_LIMIT', 'Infinity']]) {
    process.env[name] = invalid;
    assert.throws(() => createProxy({ nonce: 'admission-test', provider: 'local', localUrl: LOCAL, localModel: MODEL }),
      /Invalid Local admission limits/);
    delete process.env[name];
  }
});

test('ROUTE_LOCAL_CONCURRENCY admits that many parallel Local turns without queuing', async t => {
  const previous = process.env.ROUTE_LOCAL_CONCURRENCY;
  t.after(() => { if (previous === undefined) delete process.env.ROUTE_LOCAL_CONCURRENCY;
    else process.env.ROUTE_LOCAL_CONCURRENCY = previous; });
  process.env.ROUTE_LOCAL_CONCURRENCY = '4';
  const gate = deferred(); let active = 0, peak = 0;
  const { send } = await fixture(t, async (url, options) => {
    active++; peak = Math.max(peak, active);
    await gate.promise;
    active--;
    return response(options);
  }, { localConcurrency: undefined, localQueueLimit: undefined });
  const pending = Array.from({ length: 4 }, () => send());
  try { await waitFor(() => peak === 4); } finally { gate.resolve(); }
  for (const answer of await Promise.all(pending)) { assert.equal(answer.status, 200); await answer.text(); }
  assert.equal(peak, 4);
});

test('ROUTE_LOCAL_ATTEMPT_TIMEOUT_MS is accepted inside and rejected outside its bounds', async t => {
  const name = 'ROUTE_LOCAL_ATTEMPT_TIMEOUT_MS';
  const previous = process.env[name];
  t.after(() => { if (previous === undefined) delete process.env[name]; else process.env[name] = previous; });
  // Values inside 30s..15min start the proxy; below, above, or malformed (including unicode
  // digits) fails startup loudly instead of silently changing the timeout.
  for (const value of ['30000', '120000', '900000']) {
    process.env[name] = value;
    assert.doesNotThrow(() => createProxy({ nonce: 'admission-test', provider: 'local', localOnly: true,
      localUrl: LOCAL, localModel: MODEL }));
  }
  for (const value of ['1000', '29999', '900001', '3600000', 'not-a-number', '²', '６５', '0', '']) {
    process.env[name] = value;
    assert.throws(() => createProxy({ nonce: 'admission-test', provider: 'local', localOnly: true,
      localUrl: LOCAL, localModel: MODEL }), /Invalid Local admission limits/);
  }
  delete process.env[name];
  assert.doesNotThrow(() => createProxy({ nonce: 'admission-test', provider: 'local', localOnly: true,
    localUrl: LOCAL, localModel: MODEL }));
});

test('Aborting an active Local turn releases capacity to the queued turn', async t => {
  let calls = 0;
  const { send, metrics } = await fixture(t, async (_url, options) => {
    if (++calls === 1) return new Promise((_resolve, reject) => {
      options.signal.addEventListener('abort', () => reject(new Error('cancelled')), { once: true });
    });
    return response(options);
  });
  const controller = new AbortController();
  const first = send(controller.signal).catch(error => error);
  await waitFor(() => calls === 1);
  const second = send(); await waitFor(async () => (await metrics()).localAdmission.queued === 1);
  controller.abort(); await first;
  assert.equal((await second).status, 200);
  await waitFor(async () => (await metrics()).localAdmission.active === 0);
  assert.equal(calls, 2); assert.equal((await metrics()).circuitOpens, 0);
});

test('Empty Local responses retain validation retry policy without congestion jitter', async t => {
  let randomCalls = 0;
  t.mock.method(Math, 'random', () => { randomCalls++; return 0; });
  let calls = 0;
  const { send, metrics } = await fixture(t, async (url, options) => {
    if (url === PLAN) return response(options);
    calls++; return Response.json({ id: 'msg_empty', type: 'message', role: 'assistant', model: MODEL,
      content: [], stop_reason: 'end_turn', usage: { input_tokens: 1, output_tokens: 0 } });
  });
  await (await send()).text();
  assert.equal(calls, 4); assert.equal(randomCalls, 0); assert.equal((await metrics()).localAdmission.active, 0);
});

test('an empty max-token response does not block later Local requests', async t => {
  let calls = 0, planCalls = 0;
  let empty = true;
  const { send, metrics } = await fixture(t, async (url, options) => {
    if (url === PLAN) { planCalls++; return response(options); }
    calls++;
    if (empty) return Response.json({ id: 'msg_empty', type: 'message', role: 'assistant', model: MODEL,
      content: [], stop_reason: 'max_tokens', usage: { input_tokens: 1, output_tokens: 321 } });
    return response(options);
  });
  assert.equal((await send()).status, 503);
  assert.equal(calls, 2);
  assert.equal((await metrics()).circuitOpens, 0);
  empty = false;
  assert.equal((await send()).status, 200);
  assert.equal(calls, 3);
  assert.equal(planCalls, 0);
});

test('a later Local transport failure still opens the circuit after an empty max-token response', async t => {
  let calls = 0;
  const { send, metrics } = await fixture(t, async (url, options) => {
    if (url === PLAN) return response(options);
    if (++calls === 1) return Response.json({ id: 'msg_empty', type: 'message', role: 'assistant', model: MODEL,
      content: [], stop_reason: 'max_tokens', usage: { input_tokens: 1, output_tokens: 321 } });
    throw new Error('transport failure');
  });
  assert.equal((await send()).status, 503);
  assert.equal((await metrics()).circuitOpens, 1);
});

for (const [upstreamStatus, expectedStatus, code] of [[400, 400, 'local_invalid_request'],
  [401, 403, 'local_authentication_failed'], [402, 402, 'local_payment_required']]) {
  test(`Local HTTP ${upstreamStatus} is reported without a Plan request`, async t => {
    let planCalls = 0;
    const { send } = await fixture(t, async url => {
      if (url === PLAN) { planCalls++; throw new Error('unexpected Plan'); }
      return new Response('private upstream error', { status: upstreamStatus });
    });
    const result = await send();
    assert.equal(result.status, expectedStatus);
    const text = await result.text();
    assert.match(text, new RegExp(code));
    assert.doesNotMatch(text, /private upstream error/);
    assert.equal(planCalls, 0);
  });
}

for (const [detail, upstream] of [
  ['missing_body', () => new Response(null)],
  ['empty_body', () => new Response('   ', { headers: { 'content-type': 'application/json' } })],
  ['empty_content', () => Response.json({ type: 'message', model: MODEL, content: [], stop_reason: 'end_turn' })],
  ['content_without_usable_output', () => Response.json({ type: 'message', model: MODEL,
    content: [{ type: 'text', text: '   ' }], stop_reason: 'end_turn' })],
]) {
  test(`Empty Local diagnostic distinguishes ${detail} without exposing a body`, async t => {
    const logs = t.mock.method(console, 'error', () => {});
    const { send } = await fixture(t, async (url, options) => url === PLAN ? response(options) : upstream());
    await (await send()).text();
    const failures = logs.mock.calls.map(call => JSON.parse(call.arguments[0]))
      .filter(entry => entry.event === 'external_attempt_failed');
    assert.equal(failures.length, 4);
    for (const failure of failures) {
      assert.equal(failure.validation, 'empty_response');
      assert.equal(failure.validation_detail, detail);
      assert.equal(failure.body, undefined);
      assert.equal(failure.content, undefined);
    }
  });
}

test('A later transport failure does not reuse an earlier Local Retry-After hint', async t => {
  let calls = 0, clock = 100000;
  const { send, metrics } = await fixture(t, async (url, options) => {
    if (url === PLAN) return response(options);
    if (++calls === 1) return new Response('busy', { status: 503, headers: { 'retry-after': '0.05' } });
    throw new Error('transport');
  }, { retryMaxWaitMs: 100, cooldownMs: 10, now: () => clock });
  await (await send()).text();
  assert.equal((await metrics()).last.retryAfterMs, null);
  clock += 20;
  await (await send()).text();
  assert.equal(calls, 8, 'short generic cooldown expired; earlier 50ms hint must not be reused');
});

for (const [kind, upstreamBody] of [
  ['media', 'image input is not supported by this model'],
  ['tool_schema', 'invalid schema for tools[3].input_schema'],
  ['context', 'maximum context length is 8192 tokens, however you requested 9000 tokens'],
  ['model', 'model "shared-local" not found'],
  ['other', 'zzq private diagnostic wording'],
]) {
  test(`A Local HTTP 400 is logged as ${kind} without exposing the upstream body`, async t => {
    const logs = t.mock.method(console, 'error', () => {});
    const { send } = await fixture(t, async url => {
      if (url === PLAN) throw new Error('unexpected Plan');
      return Response.json({ error: { message: upstreamBody, code: 'bad_request' } }, { status: 400 });
    });
    const result = await send();
    assert.equal(result.status, 400);
    const text = await result.text();
    assert.doesNotMatch(text, new RegExp(upstreamBody.slice(0, 12)));
    const lines = logs.mock.calls.map(call => String(call.arguments[0]));
    const failures = lines.map(line => JSON.parse(line)).filter(entry => entry.event === 'external_attempt_failed');
    assert.ok(failures.length >= 1);
    for (const failure of failures) { assert.equal(failure.status, 400); assert.equal(failure.rejection_kind, kind); }
    assert.ok(!lines.some(line => line.includes(upstreamBody.slice(0, 12))), 'the upstream wording is never logged');
  });
}

const PNG = { type: 'image', source: { type: 'base64', media_type: 'image/png', data: 'iVBORw0KGgo=' } };
const withImage = { ...body, messages: [{ role: 'user', content: [{ type: 'text', text: 'look at this' }, PNG] }] };
const nestedImage = { ...body, tools: [{ name: 'Read', description: 'read', input_schema: { type: 'object', properties: {} } }],
  messages: [{ role: 'user', content: 'open it' },
    { role: 'assistant', content: [{ type: 'tool_use', id: 'toolu_1', name: 'Read', input: {} }] },
    { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'toolu_1', content: [PNG] }] }] };
const imageRefusal = () => Response.json({ error: { message: 'image input is not supported by this model' } }, { status: 400 });
const hasImage = payload => JSON.stringify(payload).includes('"type":"image"');

test('request_shape counts an image nested in a tool result as media', () => {
  assert.equal(requestShape(nestedImage).media, true);
  assert.equal(requestShape(nestedImage).tool_blocks, true);
  assert.equal(requestShape(body).media, false);
  const textOnly = { messages: [{ role: 'user', content: [{ type: 'tool_result', tool_use_id: 'x', content: [{ type: 'text', text: 'ok' }] }] }] };
  assert.equal(requestShape(textOnly).media, false);
});

test('A Local image refusal is retried once with the images replaced by a text note', async t => {
  const sent = [];
  const { post } = await fixture(t, async (url, options) => {
    if (url === PLAN) throw new Error('unexpected Plan');
    const payload = JSON.parse(options.body); sent.push(payload);
    return hasImage(payload) ? imageRefusal() : response(options);
  });
  const result = await post(withImage);
  assert.equal(result.status, 200);
  await result.text();
  assert.equal(sent.length, 2);
  assert.ok(hasImage(sent[0]));
  assert.ok(!hasImage(sent[1]));
  assert.match(JSON.stringify(sent[1]), /image omitted/);
  assert.match(JSON.stringify(sent[1]), /look at this/, 'the surrounding text is kept');
});

test('An image nested in a tool result is also replaced on the retry', async t => {
  const sent = [];
  const { post } = await fixture(t, async (url, options) => {
    if (url === PLAN) throw new Error('unexpected Plan');
    const payload = JSON.parse(options.body); sent.push(payload);
    return hasImage(payload) ? imageRefusal() : response(options);
  });
  assert.equal((await post(nestedImage)).status, 200);
  assert.equal(sent.length, 2);
  assert.ok(!hasImage(sent[1]));
  const result = sent[1].messages.at(-1).content[0];
  assert.equal(result.type, 'tool_result');
  assert.equal(result.tool_use_id, 'toolu_1');
});

test('After an image refusal later requests drop the images without a failed first try', async t => {
  const sent = [];
  const { post } = await fixture(t, async (url, options) => {
    if (url === PLAN) throw new Error('unexpected Plan');
    const payload = JSON.parse(options.body); sent.push(payload);
    return hasImage(payload) ? imageRefusal() : response(options);
  });
  assert.equal((await post(withImage)).status, 200);
  const before = sent.length;
  assert.equal((await post(withImage)).status, 200);
  assert.equal(sent.length - before, 1, 'the second request needs one attempt');
  assert.ok(!hasImage(sent.at(-1)));
});

test('A 400 about images with no image in the request is not retried', async t => {
  let calls = 0;
  const { post } = await fixture(t, async url => {
    if (url === PLAN) throw new Error('unexpected Plan');
    calls++;
    return imageRefusal();
  });
  assert.equal((await post(body)).status, 400);
  assert.equal(calls, 1);
});

test('The original request body is not changed by the image replacement', async t => {
  const { post } = await fixture(t, async (url, options) =>
    hasImage(JSON.parse(options.body)) ? imageRefusal() : response(options));
  const original = JSON.stringify(withImage);
  await (await post(withImage)).text();
  assert.equal(JSON.stringify(withImage), original);
});
