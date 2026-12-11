// SPDX-License-Identifier: MIT
import assert from 'node:assert/strict';
import { once } from 'node:events';
import test from 'node:test';
import { listenSafe } from './listenSafe.mjs';
import { createProxy, checkConnection } from '../claudeRouteProxy.mjs';

const MODEL = 'fixture-vendor/fixture-model', KEY = 'sk-or-synthetic-key', NONCE = 'synthetic-route-token';
const URL = 'https://openrouter.ai/api/v1/messages';
const reply = (extra = {}) => Response.json({ id: 'fixture-message', type: 'message', role: 'assistant', model: MODEL,
  content: [{ type: 'text', text: 'OK' }], stop_reason: 'end_turn', usage: { input_tokens: 1, output_tokens: 1 }, ...extra });
async function session(t, upstream = () => reply(), options = {}) {
  const calls = [];
  const server = createProxy({ provider: 'openrouter', openrouterCompat: true, key: KEY, nonce: NONCE,
    openrouterModel: MODEL, ...options, fetchImpl: async (url, request) => {
      calls.push({ url, ...request, parsed: JSON.parse(request.body) }); return upstream(url, request);
    } });
  await listenSafe(server);
  t.after(() => { server.closeAllConnections(); server.close(); });
  return { calls, send: (extra = {}, path = '', beta = 'interleaved-thinking-2025-05-14,effort-2025-11-24', signal) => fetch(
    `http://127.0.0.1:${server.address().port}/v1/messages${path}`, { method: 'POST', signal,
      headers: { 'content-type': 'application/json', 'x-local-route-token': NONCE,
        authorization: 'Bearer sk-ant-oat-synthetic-plan-token', 'anthropic-beta': beta },
      body: JSON.stringify({ model: 'claude-sonnet-5-5', max_tokens: 8192, messages: [{ role: 'user', content: 'fixture' }], ...extra }) }) };
}

for (const model of ['sonnet', 'opus', 'haiku', 'fable', 'claude-sonnet-5-5', 'claude-opus-5-5', 'claude-haiku-5-5', 'claude-fable-5-1']) {
  test(`OpenRouter compatibility maps ${model} to the selected model without Plan authentication`, async t => {
    const s = await session(t); const r = await s.send({ model, thinking: { type: 'adaptive' }, output_config: { effort: 'high' }, stream: true });
    assert.equal(r.status, 200); assert.match(await r.text(), /message_stop/);
    assert.equal(s.calls.length, 1); const c = s.calls[0]; assert.equal(c.url, URL);
    assert.equal(c.headers.authorization, `Bearer ${KEY}`); assert.equal(c.headers['x-local-route-token'], undefined);
    assert.equal(c.headers['x-api-key'], undefined); assert.match(c.headers['anthropic-beta'], /interleaved-thinking/);
    assert.equal(c.parsed.model, MODEL); assert.equal(c.parsed.stream, false);
    assert.deepEqual(c.parsed.provider, { allow_fallbacks: false });
    assert.deepEqual(c.parsed.thinking, { type: 'adaptive' }); assert.deepEqual(c.parsed.output_config, { effort: 'high' });
  });
}
test('OpenRouter compatibility and connection diagnostic honor an explicit upstream provider', async t => {
  const slug = 'open-inference/fp4';
  const s = await session(t, () => reply(), { openrouterUpstreamProvider: slug });
  assert.equal((await s.send()).status, 200);
  assert.deepEqual(s.calls[0].parsed.provider, { only: [slug], allow_fallbacks: false });
  const calls = [];
  const result = await checkConnection({ provider: 'openrouter', key: KEY, openrouterModel: MODEL, openrouterUpstreamProvider: slug,
    fetchImpl: async (_url, request) => { calls.push(JSON.parse(request.body)); return reply({ content: [{ type: 'text', text: 'LOCAL_DIAGNOSTIC_OK' }] }); } });
  assert.equal(result.connection_check, true);
  assert.deepEqual(calls[0].provider, { only: [slug], allow_fallbacks: false });
  await assert.rejects(checkConnection({ provider: 'openrouter', key: KEY, openrouterModel: MODEL, openrouterUpstreamProvider: 'invalid slug' }), /Invalid OpenRouter upstream provider/);
});

test('OpenRouter reasoning is opt-in, mapped to the API shape, and off leaves the body untouched', async t => {
  // Unset: the request body must be exactly as before (no reasoning key at all).
  const plain = await session(t, () => reply(), { openrouterReasoning: '' });
  assert.equal((await plain.send()).status, 200);
  assert.equal('reasoning' in plain.calls[0].parsed, false);

  for (const [option, expected] of [
    ['8192', { max_tokens: 8192 }], ['high', { effort: 'high' }], ['max', { effort: 'max' }],
    ['minimal', { effort: 'minimal' }], ['xhigh', { effort: 'xhigh' }]]) {
    const s = await session(t, () => reply(), { openrouterReasoning: option });
    const r = await s.send();
    assert.equal(r.status, 200); await r.text();
    assert.deepEqual(s.calls[0].parsed.reasoning, expected, `option ${option}`);
  }
  // A response carrying reasoning_details must pass validation untouched.
  const detailed = await session(t, () => reply({ reasoning_details: [{ type: 'reasoning.text', text: 'fixture', format: 'anthropic-claude' }] }),
    { openrouterReasoning: 'high' });
  const answer = await detailed.send({ stream: false });
  assert.equal(answer.status, 200);
  const body = await answer.text();
  assert.match(body, /reasoning_details/);

  await assert.rejects(() => session(t, () => reply(), { openrouterReasoning: 'sometimes' }),
    /Invalid OpenRouter reasoning option/);
  await assert.rejects(() => session(t, () => reply(), { openrouterReasoning: '0' }),
    /Invalid OpenRouter reasoning option/);
});

test('OpenRouter compatibility keeps extensions and opaque metadata while dropping signed reasoning', async t => {
  const s = await session(t);
  const fields = { context_management: { edits: [{ type: 'clear_thinking_20251015', keep: 'all' }] },
    thinking: { type: 'adaptive', display: 'updates' }, output_config: { effort: 'low' },
    tools: [{ name: 'mcp__fixture__echo', input_schema: { type: 'object' }, defer_loading: true }],
    messages: [{ role: 'assistant', content: [{ type: 'thinking', thinking: 'fixture', signature: 'opaque-signature' },
      { type: 'tool_use', id: 'fixture-tool', name: 'mcp__fixture__echo', input: {}, provider_specific_fields: { state: 'opaque' } }] },
    { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'fixture-tool', content: [{ type: 'tool_reference', tool_name: 'mcp__fixture__echo' }] }] },
    { role: 'system', content: [{ type: 'text', text: 'fixture' }], output_config: { effort: 'low' } }] };
  assert.equal((await s.send(fields)).status, 200);
  for (const field of ['context_management', 'thinking', 'output_config', 'tools'])
    assert.deepEqual(s.calls[0].parsed[field], fields[field]);
  const messages = s.calls[0].parsed.messages;
  assert.deepEqual(messages[0].content, [fields.messages[0].content[1]]);
  assert.deepEqual(messages[1], fields.messages[1]);
  assert.equal(messages[2].role, 'system');
  assert.deepEqual(messages[2].output_config, { effort: 'low' });
  assert.equal(JSON.stringify(s.calls[0].parsed).includes('opaque-signature'), false);
});
test('OpenRouter compatibility accepts provider citation fields on text blocks', async t => {
  const s = await session(t, () => reply({ content: [{ type: 'text', text: 'OK', citations: [{ cited_text: 'fixture' }] }] }));
  const r = await s.send({ stream: true });
  assert.equal(r.status, 200);
  const text = await r.text();
  assert.match(text, /message_stop/);
  assert.match(text, /citations/);
});
test('unsupported features and token counting never call OpenRouter or Plan', async t => {
  const s = await session(t);
  assert.equal((await s.send({}, '/count_tokens')).status, 400);
  assert.equal((await s.send({ unknown_feature: true })).status, 400);
  assert.equal((await s.send({}, '', 'unknown-feature-2099-01-01')).status, 400);
  assert.equal(s.calls.length, 0);
});
for (const [kind, failure, code] of [
  ['authentication', () => new Response('private-body', { status: 401 }), 'openrouter_authentication_failed'],
  ['upstream', () => new Response('private-body', { status: 503 }), 'openrouter_upstream_error'],
  ['empty', () => reply({ content: [] }), 'openrouter_empty_response'],
  ['wrong model', () => reply({ model: 'wrong-model' }), 'openrouter_upstream_error'],
  ['timeout', () => new Promise(() => {}), 'openrouter_timeout'],
]) {
  test(`OpenRouter ${kind} fails once, stays off Plan during cooldown and recovers`, async t => {
    let healthy = false, time = 1000;
    const s = await session(t, () => healthy ? reply() : failure(), { attemptTimeoutMs: 300, cooldownMs: 1000, now: () => time });
    const r = await s.send(); const body = await r.text(); assert.equal(r.status, 400); assert.match(body, new RegExp(code));
    assert.doesNotMatch(body, /private-body|sk-or-synthetic-key/); assert.equal(s.calls.length, 1);
    assert.equal((await s.send()).status, 400); assert.equal(s.calls.length, 1);
    time += 1001; healthy = true;
    assert.equal((await s.send()).status, 200); assert.equal(s.calls.length, 2);
    assert.ok(s.calls.every(call => call.url === URL));
  });
}
// A spent quota is a billing failure, not a rate limit: no wait hint and no retry, and the
// provider's own text never reaches the client or the log.
test('OpenRouter 429 saying the credits are gone is reported as payment_required without a wait or retry', async t => {
  const log = t.mock.method(console, 'error', () => {});
  const s = await session(t, () => new Response(JSON.stringify({ error: { message: 'Insufficient credits PRIVATE_MARKER sk-or-synthetic-key' } }),
    { status: 429, headers: { 'retry-after': '30', 'content-type': 'application/json' } }), { cooldownMs: 1000 });
  const r = await s.send(); const body = await r.text();
  assert.equal(r.status, 400); assert.match(body, /openrouter_payment_required/);
  assert.equal(r.headers.get('retry-after'), null, 'waiting does not restore credits');
  assert.doesNotMatch(body, /PRIVATE_MARKER|sk-or-synthetic-key/);
  assert.equal(s.calls.length, 1);
  const lines = log.mock.calls.map(call => String(call.arguments[0]));
  assert.ok(lines.some(line => line.includes('quota_exhausted')));
  assert.ok(lines.every(line => !line.includes('PRIVATE_MARKER') && !line.includes('sk-or-synthetic-key')));
});

test('OpenRouter 429 whose body never arrives is still a rate limit, not a timeout', async t => {
  const stalled = new ReadableStream({ start() {} });
  const s = await session(t, () => new Response(stalled, { status: 429, headers: { 'retry-after': '30' } }), { attemptTimeoutMs: 8000 });
  const started = Date.now();
  const r = await s.send(); const body = await r.text();
  assert.doesNotMatch(body, /openrouter_timeout/);
  assert.match(body, /openrouter_upstream_error/);
  assert.ok(Date.now() - started < 5000, 'the body read has its own short deadline');
  assert.equal(s.calls.length, 1);
});

test('client cancellation stops a pending OpenRouter request without retry or Plan', async t => {
  let enter, upstreamSignal; const entered = new Promise(resolve => { enter = resolve; });
  const s = await session(t, (_url, request) => { upstreamSignal = request.signal; enter(); return new Promise(() => {}); });
  const client = new AbortController(); const pending = s.send({}, '', '', client.signal);
  await entered; client.abort(); await assert.rejects(pending);
  await new Promise(resolve => setTimeout(resolve, 20));
  assert.equal(upstreamSignal.aborted, true); assert.equal(s.calls.length, 1); assert.equal(s.calls[0].url, URL);
});
test('OpenRouter compatibility rejects incompatible provider options', () => {
  for (const extra of [{ provider: 'local' }, { localOnly: true }, { localCompat: true }, { openrouterCompat: 'true' }])
    assert.throws(() => createProxy({ provider: 'openrouter', openrouterCompat: true, key: KEY, nonce: NONCE, openrouterModel: MODEL, ...extra }));
});

for (const provider of ['openrouter', 'local']) {
  test(`${provider} connection check confirms inference and outputs only safe fields`, async () => {
    const calls = [];
    const result = await checkConnection({ provider, key: KEY, openrouterModel: MODEL,
      localUrl: 'http://127.0.0.1:11434/v1/messages', localModel: MODEL, localKey: KEY,
      fetchImpl: async (url, request) => { calls.push({ url, ...request }); return reply({ content: [{ type: 'text', text: 'LOCAL_DIAGNOSTIC_OK' }] }); } });
    assert.deepEqual(result, { connection_check: true, provider, inference_checked: true, model_confirmed: true, reply_confirmed: true, reason: 'ready' });
    assert.equal(calls.length, 1); assert.equal(calls[0].url, provider === 'openrouter' ? URL : 'http://127.0.0.1:11434/v1/messages');
    assert.equal(calls[0].headers.authorization, `Bearer ${KEY}`);
    assert.doesNotMatch(JSON.stringify(result), /fixture-vendor|sk-or|127\.0/);
  });
}
for (const [failure, reason] of [[() => new Response('private-body', { status: 401 }), 'authentication_failed'],
  [() => reply({ content: [{ type: 'text', text: 'extra reply' }] }), 'reply_mismatch'],
  [() => new Promise(() => {}), 'timeout']]) {
  test(`connection check reports ${reason} without retries or Plan calls`, async () => {
    const calls = []; const r = await checkConnection({ provider: 'openrouter', key: KEY, openrouterModel: MODEL, timeoutMs: 20,
      fetchImpl: async url => { calls.push(url); return failure(); } });
    assert.equal(r.connection_check, false); assert.equal(r.reason, reason); assert.deepEqual(calls, [URL]);
    assert.doesNotMatch(JSON.stringify(r), /private-body|extra reply|sk-or/);
  });
}
