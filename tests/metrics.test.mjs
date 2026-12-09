// SPDX-License-Identifier: MIT
// Metrics endpoint and counters: the dashboard reads these to show routing load.
import assert from 'node:assert/strict';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { createProxy } from '../claudeRouteProxy.mjs';
import { listenSafe } from './listenSafe.mjs';

const NONCE = 'metrics-nonce';
const MODEL = 'claude-sonnet-5-5';
const BETA = 'oauth-2025-04-20';
const OAUTH = 'Bearer sk-ant-oat-metrics';

function message(model) {
  return { id: 'msg_metrics', type: 'message', role: 'assistant', model,
    content: [{ type: 'text', text: 'ok' }], stop_reason: 'end_turn',
    usage: { input_tokens: 5, output_tokens: 2 } };
}

function sse(model) {
  return [
    `event: message_start\ndata: ${JSON.stringify({ type: 'message_start',
      message: { id: 'msg_metrics', type: 'message', role: 'assistant', model,
        usage: { input_tokens: 5, output_tokens: 2 } } })}\n\n`,
    `event: content_block_start\ndata: ${JSON.stringify({ type: 'content_block_start', index: 0,
      content_block: { type: 'text', text: '' } })}\n\n`,
    `event: content_block_delta\ndata: ${JSON.stringify({ type: 'content_block_delta', index: 0,
      delta: { type: 'text_delta', text: 'ok' } })}\n\n`,
    `event: content_block_stop\ndata: ${JSON.stringify({ type: 'content_block_stop', index: 0 })}\n\n`,
    `event: message_delta\ndata: ${JSON.stringify({ type: 'message_delta',
      delta: { stop_reason: 'end_turn' } })}\n\n`,
    `event: message_stop\ndata: ${JSON.stringify({ type: 'message_stop' })}\n\n`,
  ].join('');
}

async function start(options = {}) {
  const failures = new Set();
  const server = createProxy({
    key: 'sk-or-metrics', nonce: NONCE, openrouterModel: 'metrics/model', retryDelayMs: 0,
    attemptTimeoutMs: 4000, cooldownMs: 0,
    fetchImpl: async (url, request) => {
      const body = JSON.parse(request.body);
      if (options.failAlways && url.includes('openrouter.ai')) {
        return new Response('down', { status: 503 });
      }
      if (options.failOnce && url.includes('openrouter.ai') && body.messages?.[0]?.content === 'retry-me') {
        if (!failures.has('retry-me')) {
          failures.add('retry-me');
          return new Response('busy', { status: 500 });
        }
      }
      if (body.stream === true) {
        return new Response(sse(body.model), { headers: { 'content-type': 'text/event-stream' } });
      }
      return new Response(JSON.stringify(message(body.model)),
        { headers: { 'content-type': 'application/json' } });
    },
    ...options,
  });
  await listenSafe(server);
  const port = server.address().port;
  return { server, port, base: `http://127.0.0.1:${port}/v1/messages`,
    metrics: `http://127.0.0.1:${port}/api/metrics` };
}

async function send(base, { beta = BETA, model = MODEL, content = 'hello', stream = false } = {}) {
  const response = await fetch(base, { method: 'POST',
    headers: { 'content-type': 'application/json', 'x-local-route-token': NONCE,
      authorization: OAUTH, 'anthropic-beta': beta },
    body: JSON.stringify({ model, max_tokens: 32, stream, messages: [{ role: 'user', content }] }) });
  await response.text();
  return response.status;
}

test('metrics endpoint requires the session token', async () => {
  const { server, metrics } = await start();
  try {
    const denied = await fetch(metrics);
    assert.equal(denied.status, 403);
    await denied.text();
    const allowed = await fetch(metrics, { headers: { 'x-local-route-token': NONCE } });
    assert.equal(allowed.status, 200);
    const payload = await allowed.json();
    assert.equal(payload.requests, 0);
    assert.equal(payload.inflightRequests, 0);
    assert.deepEqual(payload.routes, { external: 0, plan: 0 });
  } finally {
    server.closeAllConnections();
    server.close();
  }
});

test('failed requests retain bounded correlated timings without prompt or credential content', async () => {
  const {server, base, metrics} = await start({failAlways:true});
  try {
    for (let i=0; i<23; i++) await send(base, {content:'private-prompt-canary'});
    const data=await (await fetch(metrics,{headers:{'x-local-route-token':NONCE}})).json();
    assert.equal(data.recentRequests.length,20);
    assert.equal(new Set(data.recentRequests.map(row=>row.traceId)).size,20);
    assert.ok(data.recentRequests.every(row=>row.outcome==='failed' && row.phasesMs.total>=0));
    assert.doesNotMatch(JSON.stringify(data.recentRequests),/private-prompt-canary|sk-or-metrics|sk-ant-oat/);
  } finally {server.closeAllConnections();await new Promise(resolve=>server.close(resolve));}
});

test('external timeouts distinguish deadline, ceiling and observed response stage', async () => {
  for (const stage of ['headers', 'body', 'stream', 'ceiling']) {
    const { server, base, metrics } = await start({
      attemptTimeoutMs: stage === 'ceiling' ? 200 : 30,
      attemptCeilingMs: stage === 'ceiling' ? 30 : 1000,
      fetchImpl: async (url, request) => {
        const body = JSON.parse(request.body);
        if (!url.includes('openrouter.ai')) return new Response(JSON.stringify(message(body.model)),
          { headers: { 'content-type': 'application/json' } });
        if (stage === 'headers') return new Promise(() => {});
        return new Response(new ReadableStream({
          start(controller) { if (stage === 'stream') controller.enqueue(new TextEncoder().encode('{')); },
        }), { headers: { 'content-type': 'application/json' } });
      },
    });
    try {
      await send(base);
      const payload = await (await fetch(metrics, { headers: { 'x-local-route-token': NONCE } })).json();
      assert.equal(payload.externalTimeouts.kinds[stage === 'ceiling' ? 'ceiling' : 'deadline'], 4);
      assert.equal(payload.externalTimeouts.stages[stage === 'ceiling' ? 'body' : stage], 4);
      assert.equal(payload.routingTimingMs.externalTimeout.count, 4);
      assert.equal(payload.routingTimingMs.externalHeaders.count, stage === 'headers' ? 0 : 4);
      assert.equal(payload.routingTimingMs.externalFirstBody.count, stage === 'stream' ? 4 : 0);
    } finally {
      server.closeAllConnections();
      server.close();
    }
  }
});

test('local-only timeout keeps its fixed deadline after body progress', async () => {
  let timer;
  const { server, base, metrics } = await start({ provider: 'local', localOnly: true,
    localUrl: 'http://127.0.0.1:11434/v1/messages', localModel: 'local/model', attemptTimeoutMs: 50,
    fetchImpl: async () => new Response(new ReadableStream({
      start(controller) {
        timer = setInterval(() => controller.enqueue(new TextEncoder().encode(' ')), 10);
      },
      cancel() { clearInterval(timer); },
    }), { headers: { 'content-type': 'application/json' } }),
  });
  try {
    await send(base);
    const payload = await (await fetch(metrics, { headers: { 'x-local-route-token': NONCE } })).json();
    assert.equal(payload.externalTimeouts.kinds.deadline, 1);
    assert.equal(payload.externalTimeouts.stages.stream, 1);
    assert.equal(payload.routingTimingMs.externalTimeout.count, 1);
  } finally {
    clearInterval(timer);
    server.closeAllConnections();
    server.close();
  }
});

test('concurrent attempts keep timeout measurements separate after a retry succeeds', async () => {
  let slowAttempts = 0;
  const { server, base, metrics } = await start({ attemptTimeoutMs: 40,
    fetchImpl: async (_url, request) => {
      const body = JSON.parse(request.body);
      if (body.messages[0].content === 'slow' && slowAttempts++ === 0) return new Promise(() => {});
      return new Response(JSON.stringify(message(body.model)), { headers: { 'content-type': 'application/json' } });
    },
  });
  try {
    assert.deepEqual(await Promise.all([send(base, { content: 'slow' }), send(base, { content: 'fast' })]), [200, 200]);
    const payload = await (await fetch(metrics, { headers: { 'x-local-route-token': NONCE } })).json();
    assert.deepEqual(payload.externalTimeouts.kinds, { deadline: 1, ceiling: 0 });
    assert.deepEqual(payload.externalTimeouts.stages, { headers: 1, body: 0, stream: 0 });
    assert.equal(payload.routingTimingMs.externalHeaders.count, 2);
    assert.equal(payload.routingTimingMs.externalFirstBody.count, 2);
  } finally {
    server.closeAllConnections();
    server.close();
  }
});

test('Local attempt buckets use input byte boundaries and the slot count at attempt start', async () => {
  const { server, base, metrics } = await start({ provider: 'local', localOnly: true,
    localUrl: 'http://127.0.0.1:11434/v1/messages', localModel: 'local/model', attemptTimeoutMs: 200,
    fetchImpl: async (_url, request) => {
      const body = JSON.parse(request.body);
      if (body.messages[0].content.startsWith('wait')) return new Promise(() => {});
      return new Response(JSON.stringify(message(body.model)), { headers: { 'content-type': 'application/json' } });
    },
  });
  const sendSized = async size => {
    const empty = { model: MODEL, max_tokens: 32, stream: false, messages: [{ role: 'user', content: '' }] };
    const overhead = Buffer.byteLength(JSON.stringify(empty));
    return send(base, { content: 'x'.repeat(size - overhead) });
  };
  try {
    for (const size of [65535, 65536, 65537, 262143, 262144, 262145]) {
      assert.equal(await sendSized(size), 200);
    }
    await Promise.all([send(base, { content: 'wait1' }), send(base, { content: 'wait2' })]);
    const payload = await (await fetch(metrics, { headers: { 'x-local-route-token': NONCE } })).json();
    assert.deepEqual(payload.externalTimeouts.localAttempts, {
      small_solo: { attempts: 3, timeouts: 1 }, small_shared: { attempts: 1, timeouts: 1 },
      medium_solo: { attempts: 3, timeouts: 0 }, medium_shared: { attempts: 0, timeouts: 0 },
      large_solo: { attempts: 1, timeouts: 0 }, large_shared: { attempts: 0, timeouts: 0 },
    });
  } finally {
    server.closeAllConnections();
    server.close();
  }
});

test('Local retry is counted as a separate completed attempt', async () => {
  let calls = 0;
  const { server, base, metrics } = await start({ provider: 'local', localUrl: 'http://127.0.0.1:11434/v1/messages',
    localModel: 'local/model', attemptTimeoutMs: 50,
    fetchImpl: async (_url, request) => {
      if (calls++ === 0) return new Promise(() => {});
      const body = JSON.parse(request.body);
      return new Response(JSON.stringify(message(body.model)), { headers: { 'content-type': 'application/json' } });
    },
  });
  try {
    assert.equal(await send(base), 200);
    const payload = await (await fetch(metrics, { headers: { 'x-local-route-token': NONCE } })).json();
    assert.deepEqual(payload.externalTimeouts.localAttempts.small_solo, { attempts: 2, timeouts: 1 });
  } finally {
    server.closeAllConnections();
    server.close();
  }
});

test('metrics expose measured process health and event-loop delay', async () => {
  const { server, metrics } = await start();
  try {
    const response = await fetch(metrics, { headers: { 'x-local-route-token': NONCE } });
    assert.equal(response.status, 200);
    const payload = await response.json();
    assert.ok(Number.isInteger(payload.process.pid) && payload.process.pid > 0);
    assert.ok(payload.process.rssBytes > 0);
    assert.ok(payload.process.heapUsedBytes > 0);
    assert.ok(payload.process.heapTotalBytes >= payload.process.heapUsedBytes);
    const lag = payload.process.eventLoopLagMs;
    assert.ok(Number.isInteger(lag.samples) && lag.samples >= 0);
    if (lag.samples > 0) {
      assert.ok(lag.p50Ms >= 0 && lag.p95Ms >= lag.p50Ms && lag.maxMs >= lag.p95Ms);
    }
    assert.ok(Array.isArray(payload.process.eventLoopSpikes));
    assert.ok(payload.process.eventLoopSpikes.length <= 5);
    assert.equal(payload.routeLog.enabled, false, 'no route log is configured for this fixture');
    assert.ok(Array.isArray(payload.blocking));
    assert.ok(payload.gc && Number.isInteger(payload.gc.count));
    for (const spike of payload.process.eventLoopSpikes) {
      assert.ok(Number.isFinite(Date.parse(spike.at)));
      assert.ok(spike.ms >= 100);
    }
  } finally {
    server.closeAllConnections();
    server.close();
  }
});

test('periodic metrics persistence is asynchronous yet keeps the final snapshot', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'claude-cheat-metrics-async-'));
  const path = join(dir, 'metrics.json');
  const { server, base } = await start({ metricsPath: path });
  try {
    assert.equal(await send(base), 200);
    // The flush interval is one second; wait past it to prove the async write completes.
    await new Promise(resolve => setTimeout(resolve, 1400));
    const snapshot = JSON.parse(await readFile(path, 'utf8'));
    assert.equal(snapshot.requests, 1);
    assert.equal(snapshot.ok, 1);
    assert.ok(snapshot.process.rssBytes > 0);
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
    // Closing still flushes synchronously so the dashboard never sees a truncated file.
    const finalSnapshot = JSON.parse(await readFile(path, 'utf8'));
    assert.equal(finalSnapshot.requests, 1);
  } finally {
    server.closeAllConnections();
    if (server.listening) await new Promise(resolve => server.close(resolve));
    await rm(dir, { recursive: true, force: true });
  }
});

test('closing a proxy flushes pending metrics and removes its exit listener', async () => {
  const dir=await mkdtemp(join(tmpdir(),'claude-cheat-metrics-close-'));
  const path=join(dir,'metrics.json'), baseline=process.listenerCount('exit');
  const {server,base}=await start({metricsPath:path});
  try {
    assert.equal(process.listenerCount('exit'),baseline+1);
    assert.equal(await send(base),200);
    // The counter lands on the response's finish event, which can trail the client's read by
    // a tick. Closing before it lands made this test depend on which of the two won, and the
    // snapshot then either missed the request or was written after the directory was removed.
    const deadline=Date.now()+2000;
    let snapshot=null;
    while (Date.now()<deadline) {
      try { snapshot=JSON.parse(await readFile(path,'utf8')); } catch { snapshot=null; }
      if (snapshot?.requests===1) break;
      await new Promise(resolve=>setTimeout(resolve,10));
    }
    assert.equal(snapshot?.requests,1,'the proxy must write its snapshot without waiting for close');
    assert.equal(snapshot.ok,1);
    server.closeAllConnections();await new Promise(resolve=>server.close(resolve));
    assert.equal(process.listenerCount('exit'),baseline);
    // Closing still leaves a complete snapshot on disk for the dashboard.
    const finalSnapshot=JSON.parse(await readFile(path,'utf8'));
    assert.equal(finalSnapshot.requests,1);assert.equal(finalSnapshot.ok,1);
  } finally {
    server.closeAllConnections();if (server.listening) await new Promise(resolve=>server.close(resolve));
    await rm(dir,{recursive:true,force:true});
  }
});

test('inflight counts only message requests and releases once after client cancellation', async () => {
  let upstreamStarted;
  const started = new Promise(resolve => { upstreamStarted = resolve; });
  const { server, base, metrics } = await start({ fetchImpl: async (_url, request) => {
    upstreamStarted();
    return await new Promise((resolve, reject) => {
      if (request.signal.aborted) return reject(new Error('aborted'));
      request.signal.addEventListener('abort', () => reject(new Error('aborted')), { once: true });
    });
  } });
  const controller = new AbortController();
  const pending = fetch(base, { method: 'POST', signal: controller.signal,
    headers: { 'content-type': 'application/json', 'x-local-route-token': NONCE,
      authorization: OAUTH, 'anthropic-beta': BETA },
    body: JSON.stringify({ model: MODEL, max_tokens: 32, messages: [{ role: 'user', content: 'fixture' }] }) }).catch(() => null);
  const snapshot = async () => (await fetch(metrics, { headers: { 'x-local-route-token': NONCE } })).json();
  try {
    await started;
    assert.equal((await snapshot()).inflightRequests, 1);
    assert.equal((await snapshot()).inflightRequests, 1);
    controller.abort();
    await pending;
    const deadline = Date.now() + 3000;
    while ((await snapshot()).inflightRequests !== 0) {
      assert.ok(Date.now() < deadline, 'cancelled request should release its slot');
      await new Promise(resolve => setTimeout(resolve, 5));
    }
    const afterCancel = await snapshot();
    assert.equal(afterCancel.inflightRequests, 0);
    assert.deepEqual(afterCancel.externalTimeouts.kinds, { deadline: 0, ceiling: 0 });
  } finally {
    controller.abort();
    server.closeAllConnections();
    server.close();
  }
});

test('metrics identify the loaded routing configuration without credentials', async () => {
  const { server, metrics } = await start();
  try {
    const response = await fetch(metrics, { headers: { 'x-local-route-token': NONCE } });
    const payload = await response.json();
    assert.deepEqual(payload.configuration, { provider: 'openrouter', model: 'metrics/model',
      modelRedacted: false, alternate: null, planFallback: false });
    assert.equal(payload.requests, 0, 'reading diagnostics must not perform inference');
    assert.doesNotMatch(JSON.stringify(payload), /metrics-nonce|sk-or-metrics|sk-ant-oat/);
  } finally {
    server.closeAllConnections();
    server.close();
  }
});

test('metrics redact paths and URLs even when they were configured as model ids', async () => {
  const { server, metrics } = await start({ provider: 'local', localModel: 'C:/private/model.gguf',
    localUrl: 'http://127.0.0.1:11434/v1/messages', localKey: 'local-private-key',
    altProvider: 'openrouter', altModel: 'https://private.example/model', altKey: 'sk-or-alt-private',
    altAlias: 'claude-route-openrouter' });
  try {
    const response = await fetch(metrics, { headers: { 'x-local-route-token': NONCE } });
    const payload = await response.json();
    assert.equal(payload.configuration.model, null);
    assert.equal(payload.configuration.modelRedacted, true);
    assert.deepEqual(payload.configuration.alternate, { provider: 'openrouter', model: null, modelRedacted: true });
    assert.doesNotMatch(JSON.stringify(payload), /private|127\.0\.0\.1|11434|https:|sk-or-|metrics-nonce/);
  } finally {
    server.closeAllConnections();
    server.close();
  }
});

test('a session token accidentally used as a model is not exposed in metrics', async () => {
  const { server, metrics } = await start({ provider: 'local', localModel: NONCE,
    localUrl: 'http://127.0.0.1:11434/v1/messages' });
  try {
    const response = await fetch(metrics, { headers: { 'x-local-route-token': NONCE } });
    const payload = await response.json();
    assert.equal(payload.configuration.model, null);
    assert.equal(payload.configuration.modelRedacted, true);
    assert.ok(!JSON.stringify(payload).includes(NONCE));
  } finally {
    server.closeAllConnections();
    server.close();
  }
});

test('counters follow the routes the proxy takes', async () => {
  const { server, base, metrics } = await start({ failOnce: true });
  try {
    assert.equal(await send(base, { content: 'retry-me' }), 200);
    assert.equal(await send(base, { content: 'second', stream: true }), 200);
    // An unknown native beta keeps this turn on Plan.
    assert.equal(await send(base, { content: 'third', beta: `${BETA},future-native-2099-01-01` }), 200);
    const payload = await (await fetch(metrics, { headers: { 'x-local-route-token': NONCE } })).json();
    assert.equal(payload.requests, 3);
    assert.equal(payload.ok, 3);
    assert.equal(payload.inflightRequests, 0);
    assert.equal(payload.routes.external, 2);
    assert.equal(payload.routes.plan, 1);
    assert.ok(payload.reasons.replacement >= 2);
    assert.equal(payload.attempts, 4); // retry (2) + stream (1) + Plan (1)
    assert.equal(payload.retries, 1);
    assert.equal(payload.streams, 1);
    assert.ok(payload.bytesIn > 0 && payload.bytesOut > 0);
    assert.equal(payload.latencyMs.external.count, 2);
    assert.ok(payload.latencyMs.ttfb.count >= 2, 'first-byte timing missing');
    assert.ok(payload.latencyMs.ttfb.p95 >= 0);
    assert.equal(payload.last.route, 'plan');
    assert.equal(payload.last.status, 200);
    assert.ok(payload.uptimeMs >= 0);
  } finally {
    server.closeAllConnections();
    server.close();
  }
});

test('a failed provider request still shows the external attempt without Plan or a first byte', async () => {
  const { server, base, metrics } = await start({ failAlways: true });
  try {
    assert.equal(await send(base, { content: 'fallback' }), 503);
    const payload = await (await fetch(metrics, { headers: { 'x-local-route-token': NONCE } })).json();
    assert.equal(payload.routes.external, 0, 'no successful provider response');
    assert.equal(payload.routes.plan, 0);
    assert.equal(payload.externalAttempts, 1, 'the OpenRouter attempt must be visible');
    assert.equal(payload.latencyMs.ttfb.count, 0, 'a discarded attempt must not report a first byte');
  } finally {
    server.closeAllConnections();
    server.close();
  }
});

test('a metrics file is written for the dashboard', async () => {
  const directory = await mkdtemp(join(tmpdir(), 'route-metrics-'));
  const path = join(directory, 'metrics.json');
  const { server, base } = await start({ metricsPath: path });
  try {
    assert.equal(await send(base, { content: 'file' }), 200);
    let snapshot = null;
    for (let attempt = 0; attempt < 40 && !snapshot; attempt++) {
      await new Promise(resolve => setTimeout(resolve, 100));
      try { snapshot = JSON.parse(await readFile(path, 'utf8')); } catch { /* not flushed yet */ }
    }
    assert.ok(snapshot, 'metrics file was not written');
    assert.equal(snapshot.requests, 1);
    assert.equal(snapshot.routes.external, 1);
    assert.ok(snapshot.startedAt);
  } finally {
    server.closeAllConnections();
    server.close();
    await rm(directory, { recursive: true, force: true });
  }
});
