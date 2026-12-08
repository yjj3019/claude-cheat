// SPDX-License-Identifier: MIT
// SSE framing rules the proxy must tolerate, taken from real provider behaviour.
// Each case is a frame shape seen from an OpenAI/Anthropic-compatible upstream:
// the proxy has to treat it as a normal control frame or a normal event rather
// than a protocol violation that burns the retry budget.
import assert from 'node:assert/strict';
import test from 'node:test';
import { listenSafe } from './listenSafe.mjs';
import { createProxy, DEEPSEEK } from '../claudeRouteProxy.mjs';

const KEY = 'test-openrouter-key';
const NONCE = 'test-local-nonce';
const META = { id: 'msg_fixture', role: 'assistant', usage: { input_tokens: 1, output_tokens: 1 } };
const requestBody = { model: DEEPSEEK, max_tokens: 64, messages: [{ role: 'user', content: 'fixture' }], stream: true };

const frame = (type, extra = {}) => `event: ${type}\ndata: ${JSON.stringify({ type,
  ...(type === 'message_start' ? { message: { ...META, model: DEEPSEEK } } : {}),
  ...(type === 'message_delta' ? { delta: { stop_reason: 'end_turn' } } : {}), ...extra })}\n\n`;

const complete = frame('message_start') +
  frame('content_block_start', { index: 0, content_block: { type: 'text', text: '' } }) +
  frame('content_block_delta', { index: 0, delta: { type: 'text_delta', text: 'fixture answer' } }) +
  frame('content_block_stop', { index: 0 }) + frame('message_delta') + frame('message_stop');

const sseResponse = parts => new Response(new ReadableStream({
  start(controller) {
    for (const part of parts) controller.enqueue(new TextEncoder().encode(part));
    controller.close();
  },
}), { headers: { 'content-type': 'text/event-stream' } });

async function run(t, parts) {
  const calls = [];
  const server = createProxy({ key: KEY, nonce: NONCE, openrouterModel: DEEPSEEK, retryDelayMs: 0,
    attemptTimeoutMs: 2000, fetchImpl: async (url, options) => {
      calls.push({ url, ...options });
      return sseResponse(parts);
    } });
  await listenSafe(server);
  t.after(async () => {
    const closed = new Promise((resolve, reject) => server.close(error => error ? reject(error) : resolve()));
    server.closeAllConnections();
    await closed;
  });
  const response = await fetch(`http://127.0.0.1:${server.address().port}/v1/messages`, {
    method: 'POST', headers: { 'content-type': 'application/json', 'x-local-route-token': NONCE },
    body: JSON.stringify(requestBody),
  });
  return { status: response.status, text: await response.text(), calls };
}

// A provider can deliver a burst of frames in one network chunk. Scanning the buffer with
// indexOf must keep every event; the earlier per-frame re-slice copied the tail each time.
test('one chunk carrying hundreds of frames keeps every event', async t => {
  const deltas = Array.from({ length: 400 }, (_, index) => frame('content_block_delta',
    { index: 0, delta: { type: 'text_delta', text: `chunk-${index};` } })).join('');
  const head = frame('message_start') +
    frame('content_block_start', { index: 0, content_block: { type: 'text', text: '' } });
  const tail = frame('content_block_stop', { index: 0 }) + frame('message_delta') + frame('message_stop');
  const { status, text, calls } = await run(t, [head + deltas + tail]);
  assert.equal(status, 200);
  assert.equal((text.match(/chunk-\d+;/g) || []).length, 400, 'every frame in the burst survives');
  assert.equal(calls.length, 1, 'a valid burst must not trigger a retry');
});

// A `[DONE]` sentinel can arrive as its own `data:` line after an empty one, which
// joins to "\n[DONE]". Comparing the joined payload literally rejected the frame.
test('a [DONE] sentinel split across data lines terminates cleanly', async t => {
  const { status, text, calls } = await run(t, [complete, 'data:\ndata: [DONE]\n\n']);
  assert.equal(status, 200);
  assert.match(text, /message_stop/);
  assert.equal(calls.length, 1);
});

// Providers emit `event:` with no value on keepalive frames, and the SSE spec
// lets the last `event:` line win when a frame carries more than one.
test('an empty event line does not override the payload type', async t => {
  const start = frame('message_start');
  const emptyNamed = 'event:\n' + start.split('\n').slice(1).join('\n');
  const { status, text, calls } = await run(t, [emptyNamed + complete.split(frame('message_start'))[1]]);
  assert.equal(status, 200);
  assert.match(text, /message_start/);
  assert.equal(calls.length, 1);
});

test('the last event line of a frame wins', async t => {
  const start = frame('message_start');
  const second = 'event: ping\n' + start;
  const { status, text, calls } = await run(t, [second + complete.split(frame('message_start'))[1]]);
  assert.equal(status, 200);
  assert.match(text, /message_start/);
  assert.equal(calls.length, 1);
});

// A frame whose only content is an empty `data:` field carries no event and must
// be forwarded as-is instead of failing JSON parsing.
test('a data line with an empty payload is a control frame', async t => {
  const { status, text, calls } = await run(t, [frame('message_start'), 'data:\n\n', complete.split(frame('message_start'))[1]]);
  assert.equal(status, 200);
  assert.match(text, /message_stop/);
  assert.equal(calls.length, 1);
});
