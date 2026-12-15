// SPDX-License-Identifier: MIT
// A gateway can serve a model on chat/completions only and answer 404 on /v1/messages.
import assert from 'node:assert/strict';
import http from 'node:http';
import test from 'node:test';
import { listenSafe } from './listenSafe.mjs';
import { createProxy, diagnoseLocal } from '../claudeRouteProxy.mjs';
import { toChatRequest, fromChatReply } from '../claudeChatAdapter.mjs';

const SONNET = 'claude-sonnet-4-6', QWEN = 'messages-model', SEEK = 'chat-only-model', ALIAS = 'claude-route-local';
const READ = { name: 'Read', description: 'read', input_schema: { type: 'object', properties: { file_path: { type: 'string' } } } };
const send = (res, status, value) => { res.writeHead(status, { 'content-type': 'application/json' }); res.end(JSON.stringify(value)); };
const messagesReply = (model, extra) => ({ id: 'msg_1', type: 'message', role: 'assistant', model,
  content: [{ type: 'text', text: 'from messages' }], stop_reason: 'end_turn', usage: { input_tokens: 3, output_tokens: 2 }, ...extra });
const chatReply = (model, message = { content: 'from chat' }, finish = 'stop') => ({ id: 'chatcmpl-1', model,
  choices: [{ index: 0, finish_reason: finish, message: { role: 'assistant', ...message } }],
  usage: { prompt_tokens: 30, completion_tokens: 5, prompt_tokens_details: { cached_tokens: 10 } } });
// The default gateway: QWEN speaks Messages, SEEK only chat completions.
const gateway = (req, res, body) => {
  if (req.url === '/v1/chat/completions') return send(res, 200, chatReply(body.model));
  return body.model === SEEK ? send(res, 404, { error: { message: 'Not Found' } }) : send(res, 200, messagesReply(body.model));
};

async function listen(t, server) {
  t.after(() => { server.closeAllConnections(); server.close(); });
  await listenSafe(server);
  return `http://127.0.0.1:${server.address().port}`;
}

async function fixture(t, handler = gateway, config = {}) {
  const calls = [], pro = [];
  const upstream = http.createServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const body = JSON.parse(Buffer.concat(chunks).toString('utf8'));
    calls.push({ path: req.url, body, headers: req.headers });
    handler(req, res, body);
  });
  const localUrl = await listen(t, upstream) + '/v1/messages';
  const proxy = createProxy({ provider: 'local', localUrl, localModel: SEEK, localKey: 'synthetic-key',
    nonce: 'n', retryDelayMs: 0, attemptTimeoutMs: 2000, ...config,
    ...(config.altProvider && { altUrl: localUrl }),
    fetchImpl: (url, options) => {
      if (url.startsWith('https://api.anthropic.com/')) {
        pro.push(url);
        return Promise.resolve(new Response(JSON.stringify(messagesReply(SONNET)), { headers: { 'content-type': 'application/json' } }));
      }
      return fetch(url, options);
    } });
  const proxyUrl = await listen(t, proxy) + '/v1/messages';
  const request = extra => fetch(proxyUrl, { method: 'POST',
    headers: { 'content-type': 'application/json', 'x-local-route-token': 'n', authorization: 'Bearer sk-ant-oat-fixture', 'anthropic-beta': 'oauth-2025-04-20' },
    body: JSON.stringify({ model: SONNET, max_tokens: 4096, messages: [{ role: 'user', content: 'hi' }], ...extra }) });
  const metrics = async () => (await fetch(proxyUrl.replace('/v1/messages', '/api/metrics'),
    { headers: { 'x-local-route-token': 'n' } })).json();
  return { calls, pro, request, metrics, paths: () => calls.map(call => call.path) };
}

test('a model without the Messages API is served through chat completions, then asked there directly', async t => {
  const f = await fixture(t);
  const first = await f.request();
  assert.equal(first.status, 200);
  const reply = await first.json();
  assert.deepEqual(reply.content, [{ type: 'text', text: 'from chat' }]);
  assert.equal(reply.stop_reason, 'end_turn');
  assert.deepEqual(reply.usage, { input_tokens: 20, output_tokens: 5, cache_read_input_tokens: 10 });
  assert.equal((await f.request()).status, 200);
  assert.deepEqual(f.paths(), ['/v1/messages', '/v1/chat/completions', '/v1/chat/completions']);
  assert.equal(f.calls[1].headers.authorization, 'Bearer synthetic-key');
  assert.equal(f.pro.length, 0);
});

test('a streaming client receives SSE from a chat-only model', async t => {
  const f = await fixture(t);
  for (const expected of [2, 1]) {
    const before = f.calls.length;
    const response = await f.request({ stream: true });
    assert.equal(response.status, 200);
    assert.match(response.headers.get('content-type'), /event-stream/);
    const text = await response.text();
    assert.match(text, /from chat/);
    assert.match(text, /event: message_stop/);
    assert.equal(f.calls.length - before, expected);
    assert.equal(f.calls.at(-1).body.stream, false);
  }
});

test('tool calls and tool results cross the format in both directions', async t => {
  const f = await fixture(t, (req, res, body) => req.url === '/v1/chat/completions'
    ? send(res, 200, chatReply(body.model, { content: null, reasoning_content: 'hidden',
      tool_calls: [{ id: 'call_2', type: 'function', function: { name: 'Read', arguments: '{"file_path":"b.txt"}' } }] }, 'tool_calls'))
    : send(res, 404, {}));
  const response = await f.request({ tools: [READ], tool_choice: { type: 'auto' }, system: [{ type: 'text', text: 'be brief' }], messages: [
    { role: 'user', content: 'read a' },
    { role: 'assistant', content: [{ type: 'text', text: 'reading' }, { type: 'tool_use', id: 'call_1', name: 'Read', input: { file_path: 'a.txt' } }] },
    { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'call_1', content: [{ type: 'text', text: 'A' }] }, { type: 'text', text: 'now b' }] }] });
  assert.equal(response.status, 200);
  const reply = await response.json();
  assert.equal(reply.stop_reason, 'tool_use');
  assert.deepEqual(reply.content, [{ type: 'tool_use', id: 'call_2', name: 'Read', input: { file_path: 'b.txt' } }]);
  const sent = f.calls.at(-1).body;
  assert.deepEqual(sent.messages.map(m => m.role), ['system', 'user', 'assistant', 'tool', 'user']);
  assert.match(sent.messages[0].content, /be brief/);
  assert.deepEqual(sent.messages[2].tool_calls, [{ id: 'call_1', type: 'function', function: { name: 'Read', arguments: '{"file_path":"a.txt"}' } }]);
  assert.deepEqual(sent.messages[3], { role: 'tool', tool_call_id: 'call_1', content: 'A' });
  assert.equal(sent.tools[0].function.name, 'Read');
  assert.equal(sent.tool_choice, 'auto');
  assert.equal(sent.thinking, undefined);
});

test('404 on both APIs keeps the Messages API explanation and does not remember the model as chat', async t => {
  const f = await fixture(t, (req, res) => send(res, 404, {}), { localOnly: true });
  for (let i = 0; i < 2; i++) assert.match(JSON.stringify(await (await f.request()).json()), /HTTP 404/);
  assert.deepEqual(f.paths(), ['/v1/messages', '/v1/chat/completions', '/v1/messages', '/v1/chat/completions']);
});

test('a chat context overflow reaches the client as one, so Claude Code compacts', async t => {
  const f = await fixture(t, (req, res) => req.url === '/v1/chat/completions'
    ? send(res, 400, { error: { message: "This model's maximum context length is 1000 tokens. However, you requested 2000 tokens." } })
    : send(res, 404, {}));
  const response = await f.request();
  assert.equal(response.status, 400);
  assert.match(JSON.stringify(await response.json()), /prompt is too long/);
});

for (const [name, extra] of [['ordinary', {}], ['Local-only', { localOnly: true }]])
  test(`${name}: a small output budget spent without an answer is retried once with a larger one`, async t => {
    const f = await fixture(t, (req, res, body) => send(res, 200, body.max_tokens < 2048
      ? messagesReply(body.model, { content: [], stop_reason: 'max_tokens', usage: { input_tokens: 3, output_tokens: body.max_tokens } })
      : messagesReply(body.model)), { localModel: QWEN, ...extra });
    assert.equal((await f.request({ max_tokens: 64 })).status, 200);
    assert.deepEqual(f.calls.map(call => call.body.max_tokens), [64, 2048]);
    assert.equal(f.pro.length, 0);
  });

test('a large output budget spent without an answer is not enlarged', async t => {
  const f = await fixture(t, (req, res, body) => send(res, 200,
    messagesReply(body.model, { content: [], stop_reason: 'max_tokens', usage: { input_tokens: 3, output_tokens: body.max_tokens } })),
  { localModel: QWEN, localOnly: true });
  await f.request({ max_tokens: 8192 });
  assert.ok(f.calls.every(call => call.body.max_tokens === 8192));
});

test('a second Local model on the same server is selected by the alias and fails on its own', async t => {
  let seekBroken = false;
  const f = await fixture(t, (req, res, body) => seekBroken && body.model === SEEK ? send(res, 500, {}) : gateway(req, res, body),
    { localModel: QWEN, altProvider: 'local', altModel: SEEK, altAlias: ALIAS });
  const first = await f.request({ model: ALIAS });
  assert.equal(first.status, 200);
  assert.equal((await first.json()).model, ALIAS);
  assert.equal((await (await f.request()).json()).content[0].text, 'from messages');
  seekBroken = true;
  await f.request({ model: ALIAS });
  const primary = await f.request();
  assert.equal(primary.status, 200);
  assert.equal(f.calls.at(-1).body.model, QWEN);
});

test('the alternate Local model must differ from the primary one', () => {
  assert.throws(() => createProxy({ provider: 'local', localUrl: 'http://127.0.0.1:9/v1/messages', localModel: QWEN, nonce: 'n',
    altProvider: 'local', altUrl: 'http://127.0.0.1:9/v1/messages', altModel: QWEN, altAlias: ALIAS }), /Invalid alternate provider/);
});

test('translation refuses what chat completions cannot carry instead of dropping it', () => {
  assert.throws(() => toChatRequest({ model: SEEK, max_tokens: 1, messages: [{ role: 'user', content: [{ type: 'document', source: { type: 'base64', data: 'x' } }] }] }),
    /document/);
  const image = toChatRequest({ model: SEEK, max_tokens: 1, stop_sequences: ['x'], tool_choice: { type: 'tool', name: 'Read' }, tools: [READ],
    messages: [{ role: 'user', content: [{ type: 'image', source: { type: 'base64', media_type: 'image/png', data: 'AAA' } }] }] });
  assert.deepEqual(image.messages[0].content, [{ type: 'image_url', image_url: { url: 'data:image/png;base64,AAA' } }]);
  assert.deepEqual(image.stop, ['x']);
  assert.deepEqual(image.tool_choice, { type: 'function', function: { name: 'Read' } });
});

test('the startup check accepts a chat-only model', async t => {
  const upstream = http.createServer((req, res) => req.url === '/v1/chat/completions'
    ? send(res, 200, chatReply(SEEK, { content: 'LOCAL_DIAGNOSTIC_OK' })) : send(res, 404, {}));
  const result = await diagnoseLocal({ localUrl: await listen(t, upstream) + '/v1/messages', localModel: SEEK });
  assert.equal(result.reason, 'ready_inference_only');
});

test('a chat failure does not pin the model to chat completions', async t => {
  const f = await fixture(t, (req, res) => req.url === '/v1/chat/completions'
    ? send(res, 400, { error: { message: 'Invalid model name' } }) : send(res, 404, {}), { localOnly: true });
  await (await f.request()).text();
  await (await f.request()).text();
  assert.deepEqual(f.paths(), ['/v1/messages', '/v1/chat/completions', '/v1/messages', '/v1/chat/completions']);
});

test('a model that spent a tiny budget gets room from the start, without counting as a retry', async t => {
  const f = await fixture(t, (req, res, body) => send(res, 200, body.max_tokens < 2048
    ? messagesReply(body.model, { content: [], stop_reason: 'max_tokens', usage: { input_tokens: 3, output_tokens: body.max_tokens } })
    : messagesReply(body.model)), { localModel: QWEN });
  for (let i = 0; i < 3; i++) assert.equal((await f.request({ max_tokens: 64 })).status, 200);
  assert.deepEqual(f.calls.map(call => call.body.max_tokens), [64, 2048, 2048, 2048]);
  assert.equal((await f.metrics()).retries, 0);
});

test('learning that a model is chat-only does not count as a retry', async t => {
  const f = await fixture(t);
  assert.equal((await f.request()).status, 200);
  assert.equal((await f.metrics()).retries, 0);
});

test('a reply cut off by the output limit reports max_tokens and runs no tool', () => {
  for (const args of ['{"file_path":"a', '', '{"file_path":"a.txt"}']) {
    const reply = fromChatReply(chatReply(SEEK, { content: 'partial', tool_calls: [{ id: 'c', type: 'function', function: { name: 'Read', arguments: args } }] }, 'length'));
    assert.equal(reply.stop_reason, 'max_tokens', args);
    assert.deepEqual(reply.content, [{ type: 'text', text: 'partial' }], args);
  }
});

test('a cut-off tool call does not count as a server outage', async t => {
  const f = await fixture(t, (req, res, body) => req.url === '/v1/chat/completions'
    ? send(res, 200, chatReply(body.model, { content: 'partial', tool_calls: [{ id: 'c', type: 'function', function: { name: 'Read', arguments: '{"file' } }] }, 'length'))
    : send(res, 404, {}), { localOnly: true });
  for (let i = 0; i < 2; i++) {
    const response = await f.request({ tools: [READ] });
    assert.equal(response.status, 200);
    assert.equal((await response.json()).stop_reason, 'max_tokens');
  }
});

test('a chat-only model is offered only the tools that are loaded', async t => {
  const f = await fixture(t);
  const later = { ...READ, name: 'Deferred', defer_loading: true };
  const search = { name: 'ToolSearch', description: 'search', input_schema: { type: 'object' } };
  await f.request({ tools: [search, later] });
  assert.deepEqual(f.calls.at(-1).body.tools.map(tool => tool.function.name), ['ToolSearch']);
  await f.request({ tools: [search, later], messages: [
    { role: 'user', content: 'find it' },
    { role: 'assistant', content: [{ type: 'tool_use', id: 's1', name: 'ToolSearch', input: {} }] },
    { role: 'user', content: [{ type: 'tool_result', tool_use_id: 's1', content: [{ type: 'tool_reference', tool_name: 'Deferred' }] }] }] });
  assert.deepEqual(f.calls.at(-1).body.tools.map(tool => tool.function.name), ['ToolSearch', 'Deferred']);
});

for (const [name, extra] of [['ordinary', {}], ['Local-only', { localOnly: true }]])
  test(`${name}: a cut-off call with no text does not open the Local circuit`, async t => {
    let cut = true;
    const f = await fixture(t, (req, res, body) => req.url !== '/v1/chat/completions' ? send(res, 404, {})
      : send(res, 200, cut ? chatReply(body.model, { content: null, tool_calls: [{ id: 'c', type: 'function', function: { name: 'Read', arguments: '{"file' } }] }, 'length')
        : chatReply(body.model)), extra);
    const first = await f.request({ tools: [READ] });
    // The same answer a Messages model gives: the output limit, not an outage.
    assert.match(await first.text(), /local_empty_response.*max_tokens/);
    assert.equal(f.pro.length, 0);
    cut = false;
    const text = await (await f.request({ tools: [READ] })).text();
    assert.doesNotMatch(text, /local_cooldown/);
    assert.match(text, /from chat/);
  });

const BAD_CALLS = {
  'arguments that are not JSON': { id: 'c', function: { name: 'Read', arguments: '{bad' } },
  'arguments that are a list': { id: 'c', function: { name: 'Read', arguments: '["a.txt"]' } },
  'arguments that are a number': { id: 'c', function: { name: 'Read', arguments: '7' } },
  'arguments that are null': { id: 'c', function: { name: 'Read', arguments: 'null' } },
  'no function': { id: 'c' },
  'no name': { id: 'c', function: { arguments: '{}' } },
  'no id': { function: { name: 'Read', arguments: '{}' } },
};

test('a malformed tool call is reported as invalid tool input and never becomes a call', () => {
  for (const [label, call] of Object.entries(BAD_CALLS))
    assert.throws(() => fromChatReply(chatReply(SEEK, { content: null, tool_calls: [call] })), { message: 'Invalid tool input' }, label);
});

test('arguments already sent as an object are accepted', () => {
  const reply = fromChatReply(chatReply(SEEK, { content: null,
    tool_calls: [{ id: 'c', function: { name: 'Read', arguments: { file_path: 'a.txt' } } }] }, 'tool_calls'));
  assert.deepEqual(reply.content, [{ type: 'tool_use', id: 'c', name: 'Read', input: { file_path: 'a.txt' } }]);
});

for (const [name, extra, status] of [['ordinary', {}, 503], ['Local-only', { localOnly: true }, 400]])
  test(`${name}: a malformed tool call does not open the Local circuit`, async t => {
    let bad = true;
    const f = await fixture(t, (req, res, body) => req.url !== '/v1/chat/completions' ? send(res, 404, {})
      : send(res, 200, bad ? chatReply(body.model, { content: null, tool_calls: [BAD_CALLS['arguments that are not JSON']] }, 'tool_calls')
        : chatReply(body.model)), extra);
    const first = await f.request({ tools: [READ] });
    assert.equal(first.status, status);
    const failure = await first.text();
    assert.match(failure, /local_upstream_error/);
    assert.doesNotMatch(failure, /"tool_use"|Wait \d+ seconds/);
    bad = false;
    const second = await f.request({ tools: [READ] });
    assert.equal(second.status, 200);
    assert.match(await second.text(), /from chat/);
    assert.equal((await f.metrics()).circuitOpens, 0);
    assert.equal(f.pro.length, 0);
  });
