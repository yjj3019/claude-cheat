// SPDX-License-Identifier: MIT
import { isDeepStrictEqual } from 'node:util';
import { chatFetch } from './claudeChatAdapter.mjs';
import http from 'node:http';
import http2 from 'node:http2';
import { once } from 'node:events';
import { createHash, randomBytes, timingSafeEqual } from 'node:crypto';
import { appendFile, appendFileSync, readFileSync, rename, renameSync, statSync, unlink, unlinkSync, writeFile, writeFileSync } from 'node:fs';
import { monitorEventLoopDelay, PerformanceObserver } from 'node:perf_hooks';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { acquireShared, endpointKey, sharedStatus } from './localAdmission.mjs';
import { createLaneObserver } from './laneObserver.mjs';

// Monitoring: event-loop delay samples separate the proxy's own work from upstream latency.
// The histogram's timer is unref'ed, so it never keeps the process alive.
const loopLag = monitorEventLoopDelay({ resolution: 10 });
loopLag.enable();
// Keep the time of the largest recent scheduling delays. The histogram exposes a max but
// not when it happened; timestamps let the dashboard correlate a spike with a snapshot/GC.
const loopLagSpikes = [];
let lagDeadline = performance.now() + 100;
const lagSampler = setInterval(() => {
  const now = performance.now();
  const late = Math.max(0, now - lagDeadline);
  lagDeadline = now + 100;
  if (late >= 100) {
    loopLagSpikes.push({ at: new Date().toISOString(), ms: Number(late.toFixed(1)) });
    if (loopLagSpikes.length > 5) loopLagSpikes.shift();
  }
}, 100);
lagSampler.unref?.();

// Diagnostics leave the process through one redaction pass: an upstream error body echoed
// into a log line or an error response must never carry a credential. The tags stay stable
// and greppable; model names, status codes and trace ids never match any rule.
const REDACTED_BEARER = '[redacted:bearer-token]';
const REDACTED_API_KEY = '[redacted:api-key]';
const REDACTED_PROVIDER_KEY = '[redacted:provider-key]';
// A provider error body is relayed only up to this many bytes after scrubbing.
const MAX_ERROR_BODY = 64 * 1024;
// An SSE frame ends with a blank line: LF or CRLF, never a bare CR (the documented
// contract). Returns {index:-1} while the buffer does not yet hold a complete frame.
function nextFrameBoundary(text, from = 0) {
  const crlf = text.indexOf('\r\n\r\n', from);
  const lf = text.indexOf('\n\n', from);
  if (crlf !== -1 && (lf === -1 || crlf < lf)) return { index: crlf, length: 4 };
  return lf === -1 ? { index: -1, length: 0 } : { index: lf, length: 2 };
}
// Headers that describe one hop and must never be relayed to the client: the proxy owns
// framing, so an upstream keep-alive or upgrade hint would contradict the local response.
const HOP_BY_HOP_RESPONSE = new Set(['connection', 'keep-alive', 'proxy-authenticate',
  'proxy-authorization', 'te', 'trailer', 'transfer-encoding', 'upgrade', 'content-length',
  'content-encoding']);
export function redactDiagnostic(text, secrets = []) {
  if (typeof text !== 'string' || !text) return text;
  let output = text;
  // The configured credential is the most specific secret: replace it verbatim first so a
  // provider key can never be split by the generic patterns.
  for (const secret of secrets) {
    if (typeof secret === 'string' && secret.length >= 4 && output.includes(secret))
      output = output.split(secret).join(REDACTED_PROVIDER_KEY);
  }
  output = output.replace(/Bearer[ \t]+(?!\[redacted:)[^\s"',}\]]+/gi, `Bearer ${REDACTED_BEARER}`);
  output = output.replace(/\bsk-(?:ant-|or-|proj-|admin-)?[A-Za-z0-9._-]{4,}/gi, REDACTED_API_KEY);
  output = output.replace(/\b(?:ghp_|github_pat_|xai-|AKIA)[A-Za-z0-9_-]{8,}/g, REDACTED_API_KEY);
  output = output.replace(/("x-api-key"\s*:\s*")(?!\[redacted:)[^"]*(")/gi, `$1${REDACTED_API_KEY}$2`);
  output = output.replace(/(x-api-key\s*[:=]\s*)(?!\[redacted:)[^\s"',}]+/gi, `$1${REDACTED_API_KEY}`);
  // Providers and gateways echo credentials in shapes the rules above do not name: a query
  // string, a generic JSON key, or a local gateway's own token. Catch those before the text
  // reaches the log mirror or a relayed error body.
  output = output.replace(/([?&](?:key|api[_-]?key|token|access[_-]?token|auth|signature)=)(?!\[redacted:)[^&\s"'<>]+/gi,
    `$1${REDACTED_PROVIDER_KEY}`);
  output = output.replace(/("?(?:authorization|proxy-authorization|api[_-]?key|access[_-]?token|secret|password|token)"?\s*[:=]\s*"?(?:(?:basic|bearer)\s+)?)(?!\[redacted:)(?!(?:basic|bearer)\s+\[redacted:)[^\s"',}]+/gi,
    `$1${REDACTED_PROVIDER_KEY}`);
  return output;
}
// The one logging sink: every structured line of this proxy goes through it.
function emitDiagnostic(text, secrets = []) {
  console.error(redactDiagnostic(text, secrets));
}
// Reads at most `limit` bytes from a web stream and cancels the rest, so an oversized
// provider error body is never fully buffered. One extra byte is read to detect truncation.
async function readBoundedBody(body, limit, signal, onProgress) {
  const reader = body.getReader();
  const chunks = [];
  let total = 0, truncated = false;
  try {
    while (total <= limit) {
      const { done, value } = await abortable(reader.read(), signal);
      if (done) break;
      onProgress?.();
      const allowed = limit + 1 - total;
      if (value.byteLength >= allowed) {
        if (allowed > 0) chunks.push(value.subarray(0, allowed));
        total += Math.max(0, allowed);
        truncated = true;
        break;
      }
      chunks.push(value);
      total += value.byteLength;
    }
  } finally {
    // The source may never settle cancellation; do not let cleanup defeat the deadline.
    reader.cancel().catch(() => {});
    reader.releaseLock();
  }
  return { text: Buffer.concat(chunks).subarray(0, limit).toString('utf8'), truncated };
}

// Observe lifecycle events without rewriting native SSE or retaining large content deltas.
function planStreamObserver() {
  const decoder = new TextDecoder();
  let line = '', skipLine = false, afterCR = false, previousCRLF = false;
  let event = '', data = '', hasData = false, stopped = false, failed = false;
  const endLine = () => {
    if (!line && !skipLine) {
      let type = event;
      if (!type && data) {
        try { type = JSON.parse(data).type; } catch { /* Non-lifecycle payload. */ }
      }
      if (hasData && type === 'error') failed = true;
      if (hasData && type === 'message_stop') stopped = true;
      event = ''; data = ''; hasData = false;
    } else if (line.startsWith('event:')) {
      event = skipLine ? '' : line.slice(6).trim();
    } else if (line === 'data' || line.startsWith('data:')) {
      hasData = true;
      if (!event && !skipLine && data.length + line.length < 8192) data += line.slice(5) + '\n';
    }
    line = ''; skipLine = false;
  };
  return {
    write(bytes) {
      const text = decoder.decode(bytes, {stream:true});
      for (const part of text.split(/(\r|\n)/)) {
        if (!part) continue;
        if (part === '\n' && afterCR) { afterCR = false; previousCRLF = true; continue; }
        if (afterCR || part === '\n') previousCRLF = false;
        afterCR = part === '\r';
        if (afterCR || part === '\n') endLine();
        else if (!skipLine) {
          const room = 8192 - line.length;
          line += part.slice(0, room);
          skipLine = part.length > room;
        }
      }
    },
    // A CRLF delimiter may straddle two reads. Forward its LF before cancelling upstream.
    get terminalFrameSent() { return (failed || stopped) && !(afterCR && previousCRLF); },
    get failed() { return failed; },
    get stopped() { return stopped; },
  };
}

// Anthropic accepts only ^[a-zA-Z0-9_-]{1,64}$ tool ids. Third-party providers mint ids like
// `Bash:0#abc`; when such history meets the native Plan route it is rejected, so only the
// non-conforming ids are remapped (conforming ids stay byte-identical for prompt caching).
const PLAN_TOOL_ID = /^[a-zA-Z0-9_-]{1,64}$/;
function normalizeToolCallIds(body) {
  if (!Array.isArray(body?.messages)) return { body, changed: false, count: 0, empty: false };
  const reserved = new Set();
  const nonConforming = new Set();
  for (const message of body.messages) {
    if (!Array.isArray(message?.content)) continue;
    for (const block of message.content) {
      const id = block?.type === 'tool_use' ? block.id : block?.type === 'tool_result' ? block.tool_use_id : undefined;
      if (id === undefined) continue;
      // An empty id has no representable form on the native contract: reject the request.
      if (typeof id !== 'string' || id.length === 0) return { body, changed: false, count: 0, empty: true };
      if (PLAN_TOOL_ID.test(id)) reserved.add(id);
      else nonConforming.add(id);
    }
  }
  if (!nonConforming.size) return { body, changed: false, count: 0, empty: false };
  // Deterministic per-request allocator: encounter order and a counter skipping every id the
  // history already reserves, so generated ids are collision-free and stable across retries.
  const replacements = new Map();
  let counter = 0;
  for (const id of nonConforming) {
    let candidate;
    do { counter += 1; candidate = `toolu_${counter.toString(36)}`; } while (reserved.has(candidate));
    reserved.add(candidate);
    replacements.set(id, candidate);
  }
  const messages = body.messages.map(message => {
    if (!Array.isArray(message?.content)) return message;
    let touched = false;
    const content = message.content.map(block => {
      if (block?.type === 'tool_use' && replacements.has(block.id)) {
        touched = true;
        return { ...block, id: replacements.get(block.id) };
      }
      if (block?.type === 'tool_result' && replacements.has(block.tool_use_id)) {
        touched = true;
        return { ...block, tool_use_id: replacements.get(block.tool_use_id) };
      }
      return block;
    });
    return touched ? { ...message, content } : message;
  });
  return { body: { ...body, messages }, changed: true, count: replacements.size, empty: false };
}

// Opt-in external-path stabilization: the CLI appends a volatile token-count footer to the
// last system text block, which invalidates the provider's prefix cache. ROUTE_STABILIZE_PROMPT_CACHE=1
// peels only that unfenced, very-last fragment; every other byte stays identical. Off by default.
const PROMPT_CACHE_FOOTER = /<total_tokens>\d+ tokens left<\/total_tokens>$/;
function peelPromptCacheFooter(text) {
  const match = PROMPT_CACHE_FOOTER.exec(text);
  if (!match || match.index + match[0].length !== text.length) return text;
  // Only a standalone tracker line is metadata. Preserve inline examples and fenced instructions.
  if (match.index > 0 && text[match.index - 1] !== '\n') return text;
  let fence = '';
  for (const delimiter of text.slice(0, match.index).matchAll(/^ {0,3}(`{3,}|~{3,})([^\r\n]*)/gm)) {
    const [, run, tail] = delimiter;
    if (!fence) {
      if (run[0] !== '`' || !tail.includes('`')) fence = run;
    } else if (run.startsWith(fence) && !tail.trim()) {
      fence = '';
    }
  }
  if (fence) return text;
  return text.slice(0, match.index);
}
function stabilizeSystem(system) {
  if (typeof system === 'string') return peelPromptCacheFooter(system);
  if (!Array.isArray(system)) return system;
  // Only the last text block may change; earlier blocks (and their cache_control markers)
  // stay identical, and user/assistant content is never touched.
  let index = -1;
  for (let position = system.length - 1; position >= 0; position -= 1) {
    if (system[position]?.type === 'text' && typeof system[position].text === 'string') { index = position; break; }
  }
  if (index < 0) return system;
  const text = system[index].text;
  const stripped = peelPromptCacheFooter(text);
  if (stripped === text) return system;
  const blocks = system.slice();
  // A standalone tracker must not leave a blank text block or orphan a client breakpoint.
  if (!stripped.trim() && Object.keys(system[index]).every(key => key === 'type' || key === 'text')) {
    blocks.splice(index, 1);
  } else {
    blocks[index] = { ...system[index], text: stripped.trim() ? stripped : '<total_tokens/>' };
  }
  return blocks;
}

function hasPromptCacheDirective(body) {
  const marked = block => block != null && Object.hasOwn(block, 'cache_control');
  const markedBlocks = blocks => Array.isArray(blocks) && blocks.some(marked);
  return marked(body) || markedBlocks(body.tools) || markedBlocks(body.system) ||
    body.messages.some(message => Array.isArray(message.content) && message.content.some(block =>
      marked(block) || (block?.type === 'tool_result' && markedBlocks(block.content))));
}

// Diagnostic mirror: routing events also land in a file so a session can be explained afterwards.
// The writer is a bounded write-behind queue: request handling never waits for disk I/O, and a
// failing or slow disk can only drop diagnostic lines instead of stalling the event loop. A failed
// batch is pushed back and retried with bounded backoff (an outbox) before it is ever dropped.
const routeLogPath = process.env.ROUTE_LOG_PATH;
const ROUTE_LOG_LIMIT = 8 * 1024 * 1024;
const ROUTE_LOG_QUEUE_LINES = 4096;
const ROUTE_LOG_QUEUE_BYTES = 2 * 1024 * 1024;
const ROUTE_LOG_RETRY_MAX = 3;
const ROUTE_LOG_RETRY_BASE_MS = 25;
const ROUTE_LOG_RETRY_MAX_MS = 200;
const routeInstanceId = typeof process.env.ROUTE_INSTANCE_ID === 'string' &&
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(process.env.ROUTE_INSTANCE_ID)
  ? process.env.ROUTE_INSTANCE_ID : null;
const codeHash = (() => {
    try {
      return createHash('sha256').update(readFileSync(fileURLToPath(import.meta.url))).digest('hex').slice(0, 12);
    } catch { return null; }
  })();
const releaseVersion = (() => {
  try {
    const value = readFileSync(new URL('./VERSION', import.meta.url), 'utf8').trim();
    return /^\d+\.\d+\.\d+$/.test(value) ? value : null;
  } catch { return null; }
})();
let routeMirror = null;
if (routeLogPath) {
  delete process.env.ROUTE_LOG_PATH;
  const emit = console.error.bind(console);
  const codeStamp = (() => {
    try { return statSync(fileURLToPath(import.meta.url)).mtime.toISOString(); } catch { return null; }
  })();
  const startLine = continued => `${new Date().toISOString()} --- proxy start` +
    `${continued ? ' continued=1' : ''}${routeInstanceId ? ` instance=${routeInstanceId}` : ''}` +
    `${codeStamp ? ` code=${codeStamp}` : ''}${codeHash ? ` hash=${codeHash}` : ''} ---\n`;
  const bootMarker = startLine(false);
  const stats = { written: 0, dropped: 0, errors: 0, retries: 0, rotations: 0, batches: 0,
    writeMsTotal: 0, writeMsMax: 0, maxQueuedBytes: 0 };
  let queue = [bootMarker];
  let queuedBytes = Buffer.byteLength(bootMarker);
  let writing = false, scheduled = false, consecutiveFailures = 0;

  const rotateIfNeeded = () => {
    try {
      if (statSync(routeLogPath).size < ROUTE_LOG_LIMIT) return;
      renameSync(routeLogPath, `${routeLogPath}.1`);
      stats.rotations += 1;
      if (queue[0] === bootMarker) {
        queue.shift();
        queuedBytes -= Buffer.byteLength(bootMarker);
      }
      const marker = startLine(true);
      queue.unshift(marker);
      queuedBytes += Buffer.byteLength(marker);
    } catch {}
  };

  const drain = () => {
    if (writing || !queue.length) return;
    if (stats.written % 200 === 0) rotateIfNeeded();
    writing = true;
    const batch = queue.splice(0, 64);
    const bytes = batch.reduce((sum, line) => sum + Buffer.byteLength(line), 0);
    const started = performance.now();
    appendFile(routeLogPath, batch.join(''), { encoding: 'utf8', mode: 0o600 }, error => {
      const elapsed = performance.now() - started;
      stats.writeMsTotal += elapsed;
      stats.writeMsMax = Math.max(stats.writeMsMax, elapsed);
      stats.batches += 1;
      queuedBytes = Math.max(0, queuedBytes - bytes);
      if (error) {
        stats.errors += 1;
        consecutiveFailures += 1;
        if (consecutiveFailures <= ROUTE_LOG_RETRY_MAX) {
          // Outbox retry: keep the batch (still within the queue bounds) and push it back with
          // backoff instead of losing diagnostic lines to one transient I/O error.
          if (queue.length + batch.length <= ROUTE_LOG_QUEUE_LINES) {
            stats.retries += 1;
            queue.unshift(...batch);
            queuedBytes += bytes;
            writing = false;
            schedule(Math.min(ROUTE_LOG_RETRY_BASE_MS * (2 ** (consecutiveFailures - 1)), ROUTE_LOG_RETRY_MAX_MS));
            return;
          }
        }
        stats.dropped += batch.length;
      } else {
        stats.written += batch.length;
        consecutiveFailures = 0;
      }
      writing = false;
      if (queue.length) schedule();
    });
  };

  const schedule = (delayMs = 10) => {
    if (scheduled || writing) return;
    scheduled = true;
    const timer = setTimeout(() => { scheduled = false; drain(); }, delayMs);
    timer.unref?.();
  };

  const enqueue = (...args) => {
    try {
      const line = redactDiagnostic(args.join(' ')).replace(/[\r\n]+/g, ' ');
      const entry = `${new Date().toISOString()} ${line}\n`;
      const bytes = Buffer.byteLength(entry);
      if (queue.length >= ROUTE_LOG_QUEUE_LINES || queuedBytes + bytes > ROUTE_LOG_QUEUE_BYTES) {
        stats.dropped += 1;
        return;
      }
      queue.push(entry);
      queuedBytes += bytes;
      stats.maxQueuedBytes = Math.max(stats.maxQueuedBytes, queuedBytes);
      schedule();
    } catch {
      stats.errors += 1;
    }
  };

  const flushSync = () => {
    if (!queue.length) return;
    try {
      let text = queue.join('');
      let info = null;
      try { info = statSync(routeLogPath); } catch {}
      if (info && info.size >= ROUTE_LOG_LIMIT) {
        try {
          renameSync(routeLogPath, `${routeLogPath}.1`);
          stats.rotations += 1;
          if (queue[0] === bootMarker) queue.shift();
          text = startLine(true) + queue.join('');
        } catch {}
      }
      appendFileSync(routeLogPath, text, { mode: 0o600 });
      stats.written += queue.length;
      queue = [];
      queuedBytes = 0;
    } catch {
      stats.errors += 1;
    }
  };

  process.once('exit', flushSync);
  routeMirror = {
    enqueue,
    stats: () => ({ enabled: true, written: stats.written, dropped: stats.dropped,
      errors: stats.errors, retries: stats.retries, rotations: stats.rotations, queuedLines: queue.length,
      queuedBytes, maxQueuedBytes: stats.maxQueuedBytes, batches: stats.batches,
      writeMsMax: Number(stats.writeMsMax.toFixed(2)),
      writeMsAvg: stats.batches ? Number((stats.writeMsTotal / stats.batches).toFixed(2)) : 0 }),
  };
  console.error = (...args) => {
    timeSync('diagnostics', () => {
      emit(...args);
      routeMirror.enqueue(...args);
    });
  };
  schedule();
}

// Synchronous-work accounting: event-loop spikes are attributed to the phase that spent
// the time, instead of guessing from timestamps alone. Keep the map tiny and bounded.
const blockingPhases = new Map();
function timeSync(name, operation) {
  const started = performance.now();
  try {
    return operation();
  } finally {
    const elapsed = performance.now() - started;
    const current = blockingPhases.get(name);
    if (current === undefined) blockingPhases.set(name, { count: 1, maxMs: elapsed, totalMs: elapsed });
    else {
      current.count += 1;
      current.totalMs += elapsed;
      if (elapsed > current.maxMs) current.maxMs = elapsed;
    }
  }
}
function blockingSummary() {
  return [...blockingPhases.entries()]
    .sort((left, right) => right[1].maxMs - left[1].maxMs)
    .slice(0, 6)
    .map(([name, value]) => ({ name, count: value.count, maxMs: Number(value.maxMs.toFixed(2)),
      avgMs: Number((value.totalMs / value.count).toFixed(2)) }));
}

const gcStats = { count: 0, maxMs: 0, totalMs: 0, recent: [] };
try {
  const observer = new PerformanceObserver(list => {
    for (const entry of list.getEntries()) {
      if (entry.entryType !== 'gc') continue;
      const elapsed = Number(entry.duration) || 0;
      gcStats.count += 1;
      gcStats.totalMs += elapsed;
      if (elapsed > gcStats.maxMs) gcStats.maxMs = elapsed;
      gcStats.recent.push({ at: new Date(performance.timeOrigin + entry.startTime).toISOString(),
        ms: Number(elapsed.toFixed(2)), kind: entry.detail?.kind ?? null });
      if (gcStats.recent.length > 5) gcStats.recent.shift();
    }
  });
  observer.observe({ entryTypes: ['gc'] });
} catch {
  // GC entries are optional; the rest of process health remains available.
}
function gcSummary() {
  return { count: gcStats.count, maxMs: Number(gcStats.maxMs.toFixed(2)),
    avgMs: gcStats.count ? Number((gcStats.totalMs / gcStats.count).toFixed(2)) : 0,
    recent: gcStats.recent.slice() };
}

// Historical client alias only; the upstream model must be configured explicitly.
export const DEEPSEEK = 'deepseek/deepseek-v4.1-flash-1017';
const isPro = model => typeof model === 'string' && /^claude-(opus|haiku|fable)-[0-9][a-zA-Z0-9.-]*$/.test(model);
const isSonnet = model => typeof model === 'string' && /^claude-sonnet-[0-9][a-zA-Z0-9.-]*$/.test(model);
// Measurement only: coarse request shape (booleans/enums, never content or identifiers).
const modelFamily = model => isSonnet(model) ? 'sonnet' : isPro(model) ? model.split('-')[1] : 'other';
export function requestShape(body) {
  let tool_blocks = false, media = false;
  for (const message of body.messages) {
    if (!Array.isArray(message && message.content)) continue;
    for (const block of message.content) {
      const type = block && block.type;
      if (type === 'tool_use' || type === 'tool_result') {
        tool_blocks = true;
        // A tool result carries its own content, and a read image arrives nested inside it.
        if (type === 'tool_result' && Array.isArray(block.content) &&
            block.content.some(item => item && item.type === 'image')) media = true;
      } else if (type !== 'text' && type !== 'thinking' && type !== 'redacted_thinking') media = true;
      if (tool_blocks && media) return { tool_blocks, media };
    }
  }
  return { tool_blocks, media };
}
const validOpenRouterModel = model => typeof model === 'string' && /^[A-Za-z0-9~@][A-Za-z0-9._:/@+~-]{0,255}$/.test(model) && !/^(REPLACE_WITH_|YOUR_)/.test(model);
const validUpstreamProvider = value => typeof value === 'string' && value.length <= 128 &&
  (value === '' || (/^[A-Za-z0-9_.-]+(?:\/[A-Za-z0-9_.-]+)*(?![\s\S])/.test(value) &&
    value.split('/').every(segment => segment !== '.' && segment !== '..')));
const openrouterProvider = slug => slug ? { only: [slug], allow_fallbacks: false } : { allow_fallbacks: false };
// OpenRouter reasoning: enabled requests reasoning_tokens (Anthropic-compatible upstreams
// answer with reasoning_details). Off keeps the body untouched, matching the previous wire format.
const openrouterReasoning = effort => {
  if (effort === 'off' || effort === '' || effort === null || effort === undefined) return null;
  if (effort === 'max') return { effort: 'max' };
  if (effort === 'xhigh' || effort === 'high' || effort === 'medium' || effort === 'low' || effort === 'minimal') return { effort };
  const tokens = Number(effort);
  return Number.isSafeInteger(tokens) && tokens > 0 ? { max_tokens: tokens } : null;
};
const SEGMENT = String.raw`(?:[A-Za-z0-9_\-~:@+][A-Za-z0-9_\-.~:@+]{0,199}|\.[A-Za-z0-9_\-~:@+][A-Za-z0-9_\-.~:@+]{0,198}|\.\.[A-Za-z0-9_\-.~:@+]{1,198})`;
const PATTERNS = new Map([
  [String.raw`^(?!\.\.?(?:\/|$))[A-Za-z0-9_\-.~:@+]{1,200}$`, `^${SEGMENT}$`],
  [String.raw`^(?!\.\.?(?:\/|$))[A-Za-z0-9_\-.~:@+]{1,200}(?:\/(?!\.\.?(?:\/|$))[A-Za-z0-9_\-.~:@+]{1,200}){0,14}$`, `^${SEGMENT}(?:/${SEGMENT}){0,14}$`],
]);
const SCHEMA_MAPS = new Set(['properties', 'patternProperties', '$defs', 'definitions', 'dependentSchemas']);
const SCHEMA_ARRAYS = new Set(['allOf', 'anyOf', 'oneOf', 'prefixItems']);
const SCHEMA_NODES = new Set(['additionalProperties', 'unevaluatedProperties', 'propertyNames', 'items',
  'additionalItems', 'unevaluatedItems', 'contains', 'if', 'then', 'else', 'not', 'contentSchema']);

// A model's own runtime restrictions do not describe the Claude Code tool host.
// Keep all host/user policies authoritative; this guidance never grants permissions.
const HOST_TOOL_ACCESS_GUIDANCE = 'Host tool access: Determine workspace access from the host-provided environment, applicable system and project instructions, and actual tool results. Do not infer that the host workspace is read-only merely from a separate model runtime or sandbox. Respect any explicit read-only restriction and all host permission decisions; do not bypass them. If appropriate tools are available, use them within those limits. Report an access restriction only when supported by the host instructions, environment, or tool results.';
function withHostToolAccessGuidance(system, guidance = HOST_TOOL_ACCESS_GUIDANCE) {
  if (system === undefined) return guidance;
  if (typeof system === 'string') return system + '\n\n' + guidance;
  // Preserve every original block and cache marker; the added text is never cached by itself.
  return [...system, { type: 'text', text: guidance }];
}

function compatibleSchema(schema) {
  if (!schema || typeof schema !== 'object' || Array.isArray(schema)) return schema;
  return Object.fromEntries(Object.entries(schema).map(([name, value]) => {
    if (name === 'pattern' && PATTERNS.has(value)) value = PATTERNS.get(value);
    else if (SCHEMA_MAPS.has(name) && value && typeof value === 'object' && !Array.isArray(value))
      value = Object.fromEntries(Object.entries(value).map(([key, child]) => [key, compatibleSchema(child)]));
    else if ((SCHEMA_ARRAYS.has(name) || name === 'items') && Array.isArray(value)) value = value.map(compatibleSchema);
    else if (SCHEMA_NODES.has(name)) value = compatibleSchema(value);
    return [name, value];
  }));
}

const STOP_REASONS = new Set(['end_turn', 'max_tokens', 'stop_sequence', 'tool_use', 'refusal', 'model_context_window_exceeded']);
const CONTROL_STOPS = new Set(['refusal', 'model_context_window_exceeded']);
const DIAGNOSTIC_BLOCK_TYPES = ['text', 'tool_use', 'thinking', 'redacted_thinking'];
const DIAGNOSTIC_USAGE_FIELDS = ['input_tokens', 'output_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens'];
// Accept only known, non-sensitive codes from the authenticated loopback CLI bridge.
const CLI_ERROR_CODES = new Set(['invalid_request', 'unsupported_request', 'wrong_model', 'not_logged_in',
  'cli_failed', 'cli_process_failed', 'cli_turn_failed', 'cli_empty_output', 'cli_reported_rate_limit',
  'cli_reported_context_limit', 'backend_version_unverified', 'invalid_response', 'invalid_tool_call', 'invalid_tool_choice',
  'invalid_usage', 'incomplete_response', 'native_tool_execution_detected', 'spawn_failed',
  'process_tracking_unavailable', 'timeout', 'cancelled', 'request_too_large', 'output_too_large', 'backend_busy', 'cli_storage_failed']);
// Keep diagnostics separate from throwable provider objects: an upstream cannot inject
// arbitrary error properties into the log. Only bounded enums/counts leave this boundary.
const emptyResponseDiagnostics = new WeakMap();
const MAX_USAGE_TOKENS = 2 ** 31 - 1; // SQLite usage-ledger event contract.
function validUsageCount(n) {
  return Number.isSafeInteger(n) && n >= 0 && n <= MAX_USAGE_TOKENS;
}
class InvalidCacheUsage extends Error {
  constructor() { super('[invalid_usage] Provider returned invalid cache token counts.'); }
}

function validCacheUsage(usage) {
  if (!usage) return true;
  const read = usage.cache_read_input_tokens, write = usage.cache_creation_input_tokens;
  const split = usage.cache_creation;
  if (read == null && write == null && split == null) return true;
  const short = split?.ephemeral_5m_input_tokens, long = split?.ephemeral_1h_input_tokens;
  for (const count of [read, write, short, long]) {
    if (count != null && !validUsageCount(count)) return false;
  }
  if (split != null && (typeof split !== 'object' || Array.isArray(split))) return false;
  const subtotal = (short ?? 0) + (long ?? 0);
  const completeSplit = short != null && long != null && Object.keys(split).length === 2;
  if (write != null && (subtotal > write || (completeSplit && subtotal !== write))) return false;
  // Some Messages adapters also report inclusive prompt usage. Compare only provided evidence.
  const details = usage.prompt_tokens_details;
  if (details != null && (typeof details !== 'object' || Array.isArray(details))) return false;
  const cached = details?.cached_tokens;
  if (cached != null && (!validUsageCount(cached) || (read != null && cached !== read))) return false;
  const total = usage.prompt_tokens, fresh = usage.input_tokens;
  if (total != null) {
    if (!validUsageCount(total) || (fresh != null && !validUsageCount(fresh))) return false;
    const knownRead = read ?? cached;
    const known = (fresh ?? 0) + (knownRead ?? 0) + (write ?? subtotal);
    const complete = fresh != null && knownRead != null && (write != null || completeSplit);
    if (known > total || (complete && known !== total)) return false;
  }
  return true;
}
function safeResponseUsage(usage, fields = DIAGNOSTIC_USAGE_FIELDS) {
  // Failed or empty answers may still contribute diagnostics. Never add contradicted cache counts.
  const cacheValid = validCacheUsage(usage);
  return Object.fromEntries(fields.filter(name => validUsageCount(usage?.[name]) &&
    (cacheValid || name === 'input_tokens' || name === 'output_tokens')).map(name => [name, usage[name]]));
}
function emptyResponseError(detail, format, stopReason, counts = {}, usage = {}) {
  const error = Object.assign(new Error('Empty message response'), { validationDetail: detail });
  const blockTypes = Object.fromEntries(DIAGNOSTIC_BLOCK_TYPES.filter(type => counts[type] > 0)
    .map(type => [type, Math.min(65535, counts[type])]));
  emptyResponseDiagnostics.set(error, {
    format, stop_reason: STOP_REASONS.has(stopReason) ? stopReason : null,
    block_count: Math.min(65535, Object.values(blockTypes).reduce((sum, count) => sum + count, 0)),
    block_types: blockTypes, usage: safeResponseUsage(usage),
  });
  return error;
}
function usableContent(block) {
  return block.type === 'text' ? block.text.trim().length > 0 :
    block.type === 'tool_use' && block.id.trim().length > 0 && block.name.trim().length > 0;
}
function validContentBlock(block) {
  if (!block || typeof block !== 'object') return false;
  if (block.type === 'text') return typeof block.text === 'string';
  if (block.type === 'thinking') return typeof block.thinking === 'string';
  if (block.type === 'redacted_thinking') return typeof block.data === 'string';
  if (block.type === 'tool_use') return typeof block.id === 'string' && block.id.trim().length > 0 &&
    typeof block.name === 'string' && block.name.trim().length > 0 && block.input !== null && typeof block.input === 'object' && !Array.isArray(block.input);
  return false;
}
// A tool call with an id and a name but unusable arguments is the model's mistake. The mark lets
// a Local answer be rejected without opening the circuit; other providers keep their handling.
const badToolInput = block => block?.type === 'tool_use' && !validContentBlock(block) && validContentBlock({ ...block, input: {} });
const markToolInput = error => Object.assign(error, { badToolInput: true });

const MAX_RESPONSE = 32 * 1024 * 1024;
// Token counting carries a model and a prompt, not a full turn; a smaller per-request cap
// keeps a burst of count_tokens calls from consuming the shared in-flight byte budget.
const COUNT_TOKENS_MAX_RESPONSE = 4 * 1024 * 1024;
// Every reject path and the two diagnostic endpoints answer with the same browser-hardening
// headers. A routed response is never cacheable.
const SECURITY_HEADERS = {
  'cache-control': 'no-store',
  'x-content-type-options': 'nosniff',
  'referrer-policy': 'no-referrer',
  'x-frame-options': 'DENY',
};
const KEEP_ALIVE_TIMEOUT_MS = 5000;
// One background HEAD per upstream origin, once per process, so the first real external/Plan
// call reuses a warm DNS/TLS/connection instead of paying the handshake inside request latency.
// It carries no credentials and never reaches a request handler; every failure is swallowed.
// Disable with ROUTE_PREWARM=0; a custom fetchImpl (tests, bench) opts out by construction.
const PREWARMED_ORIGINS = new Set();
function prewarmOrigin(origin, impl = fetch) {
  if (process.env.ROUTE_PREWARM === '0' || PREWARMED_ORIGINS.has(origin)) return;
  PREWARMED_ORIGINS.add(origin);
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 3000);
  timer.unref?.();
  impl(origin, { method: 'HEAD', redirect: 'error', signal: controller.signal })
    .then(() => { }).catch(() => { })
    .finally(() => { clearTimeout(timer); controller.abort(); });
}
// ROUTE_UPSTREAM_H2=1 opts the default upstream client into per-origin HTTP/2 sessions
// (h2 for https, h2c for plaintext), so concurrent external/Plan calls multiplex over one
// connection with no HTTP/1.1 head-of-line blocking. Sessions are created lazily, evicted
// after any session-level failure, and every outgoing call stays Response-compatible with
// the http/1.1 path (redirect: errors reject, aborting the signal resets the stream).
const H2_SESSIONS = new Map();
const H2_FORBIDDEN = new Set(['connection', 'keep-alive', 'transfer-encoding', 'upgrade', 'proxy-connection', 'te', 'host']);
function http2UpstreamFetch(input, options = {}) {
  const url = typeof input === 'string' ? new URL(input) : input;
  const entry = H2_SESSIONS.get(url.origin);
  let session = entry;
  if (!entry || entry.closed || entry.destroyed) {
    session = http2.connect(url.origin);
    const evict = () => { if (H2_SESSIONS.get(url.origin) === session) H2_SESSIONS.delete(url.origin); };
    session.on('error', evict);
    session.on('close', evict);
    session.setTimeout(30000, () => { if (!session._routeStreams) session.destroy(); });
    session._routeStreams = 0;
    session.unref();
    H2_SESSIONS.set(url.origin, session);
  }
  return new Promise((resolve, reject) => {
    if (options.signal?.aborted) { reject(new Error('This operation was aborted')); return; }
    const headers = { ':method': options.method || 'GET', ':path': url.pathname + url.search };
    const source = options.headers;
    for (const [name, value] of source?.entries ? [...source.entries()] : Object.entries(source || {})) {
      const lower = String(name).toLowerCase();
      if (!H2_FORBIDDEN.has(lower) && !lower.startsWith(':') && value !== undefined) headers[lower] = String(value);
    }
    const request = session.request(headers);
    session._routeStreams++; session.ref();
    // Active requests already have their own deadlines; only reap idle sessions.
    session.setTimeout(0);
    const abort = () => request.destroy(new Error('This operation was aborted'));
    options.signal?.addEventListener('abort', abort, { once: true });
    let settled = false;
    request.once('close', () => {
      options.signal?.removeEventListener('abort', abort);
      session._routeStreams--;
      if (!session._routeStreams) {
        if (!session.destroyed) session.setTimeout(30000);
        session.unref();
      }
      if (!settled) { settled = true; reject(new Error('Upstream stream closed before headers')); }
    });
    request.on('response', responseHeaders => {
      const status = Number(responseHeaders[':status']);
      if (status >= 300 && status < 400) { settled = true; request.destroy(); reject(new Error('URL redirect not supported')); return; }
      const body = {}; for (const [name, value] of Object.entries(responseHeaders)) { if (!name.startsWith(':')) body[name] = value; }
      settled = true;
      resolve(new Response(request, { status, headers: body }));
    });
    request.on('error', error => { if (!settled) reject(error); });
    const payload = options.body;
    if (payload) request.write(payload);
    request.end();
  });
}
const BASIC_FIELDS = new Set(['model', 'messages', 'max_tokens', 'system', 'stream', 'temperature',
  'top_p', 'top_k', 'stop_sequences', 'tools', 'tool_choice', 'metadata', 'thinking', 'output_config', 'safeguards', 'cache_control']);
const CONTENT_FIELDS = {
  // citations is emitted by providers and echoed back in history by the CLI, so it must be accepted.
  text: new Set(['type', 'text', 'cache_control', 'citations']),
  image: new Set(['type', 'source', 'cache_control']),
  tool_use: new Set(['type', 'id', 'name', 'input', 'cache_control', 'caller']),
  tool_result: new Set(['type', 'tool_use_id', 'content', 'is_error', 'cache_control']),
};
// Fields only a provider may add to a response block; citations is also a request field today.
const RESPONSE_FIELDS = {};
const responseBlockField = (type, name) => Boolean(CONTENT_FIELDS[type]?.has(name) || RESPONSE_FIELDS[type]?.has(name));
// Native reasoning stays on the subscription route: another provider cannot verify the Anthropic
// signature, and forwarding it would ship the Plan model's internal reasoning to a third party.
// Dropping it from the external copy also keeps a session routable after one Plan fallback.
const NATIVE_THINKING = new Set(['thinking', 'redacted_thinking']);
const OMITTED_REASONING = '(reasoning omitted)';
const isNativeThinking = block => NATIVE_THINKING.has(block?.type);
const nativeThinkingOK = block => block.type === 'thinking' ? typeof block.thinking === 'string' :
  typeof block.data === 'string';
const withoutNativeThinking = messages => messages.map(message => {
  if (!Array.isArray(message.content)) return message;
  const content = message.content.filter(block => !isNativeThinking(block));
  if (content.length === message.content.length) return message;
  // A turn that held only reasoning keeps its place so the conversation keeps valid turn order.
  return { ...message, content: content.length ? content : [{ type: 'text', text: OMITTED_REASONING }] };
});
// Scanning first avoids rebuilding (and re-allocating) a long history on every turn; most
// sessions never carry signed reasoning because ordinary mode disables it upstream.
const hasNativeThinking = messages => messages.some(message =>
  Array.isArray(message.content) && message.content.some(isNativeThinking));
const COMPAT_BETAS = new Set(['interleaved-thinking-2025-05-14', 'redact-thinking-2026-02-12',
  'context-management-2025-06-27', 'prompt-caching-scope-2026-01-05', 'per-turn-control-2026-07-01',
  'mid-conversation-tool-changes-2026-07-01', 'inline-tools-2026-09-15', 'advisor-tool-2026-03-01',
  'advanced-tool-use-2025-11-20', 'effort-2025-11-24', 'structured-outputs-2025-12-15',
  'dangerous-tool-use-2026-09-03', 'thinking-display-updates-2026-08-18', 'afk-mode-2026-01-31',
  'extended-cache-ttl-2025-04-11', 'fallback-credit-2026-06-01', 'thinking-token-count-2026-05-13']);
function withoutNullToolMetadata(body) {
  if (!Array.isArray(body.messages)) return body;
  let messages = body.messages;
  for (let i = 0; i < body.messages.length; i++) {
    const message = body.messages[i];
    if (!Array.isArray(message?.content)) continue;
    let content = message.content;
    for (let j = 0; j < message.content.length; j++) {
      const block = message.content[j];
      if (block?.type !== 'tool_use' || block.provider_specific_fields !== null) continue;
      if (content === message.content) content = message.content.slice();
      const copy = { ...block }; delete copy.provider_specific_fields;
      content[j] = copy;
    }
    if (content !== message.content) {
      if (messages === body.messages) messages = body.messages.slice();
      messages[i] = { ...message, content };
    }
  }
  return messages === body.messages ? body : { ...body, messages };
}

// A transformed conversation must not orphan or duplicate client tool results.
// Unknown/server tool blocks are checked by the existing shape validator.
function completeClientToolHistory(messages) {
  let pending = new Set();
  for (const message of messages) {
    const blocks = Array.isArray(message?.content) ? message.content : [];
    const calls = blocks.filter(block => block?.type === 'tool_use');
    const results = blocks.filter(block => block?.type === 'tool_result');
    if (pending.size) {
      if (message?.role !== 'user' || results.length !== pending.size) return false;
      for (const result of results) {
        if (typeof result.tool_use_id !== 'string' || !pending.delete(result.tool_use_id)) return false;
      }
      if (pending.size) return false;
    } else if (results.length) return false;
    if (calls.length) {
      if (message?.role !== 'assistant') return false;
      for (const call of calls) {
        if (typeof call.id !== 'string' || !call.id || pending.has(call.id)) return false;
        pending.add(call.id);
      }
    }
  }
  return pending.size === 0;
}

function unexpectedInlineFields(tool) {
  const payload = tool.type === 'tool_reference' ? 'name' : 'definition';
  return Object.keys(tool).some(key => key !== 'type' && key !== payload);
}

// Only accept the schema subset that the response gate below fully checks.
// Without an instance, walk every subschema to decide whether a new tool can be admitted.
const schemaOnly = Symbol('schema only');
const numericBounds = ['minimum', 'maximum', 'exclusiveMinimum', 'exclusiveMaximum'];
const schemaKeys = new Set(['type', 'description', 'title', 'enum', 'const', 'properties', 'required',
  'additionalProperties', 'items', 'minItems', 'maxItems', ...numericBounds]);
const schemaTypes = new Set(['object', 'array', 'integer', 'number', 'boolean', 'null', 'string']);
const record = value => value !== null && typeof value === 'object' && !Array.isArray(value);

function matchesActiveSchema(schema, value = schemaOnly, depth = 0) {
  const checking = value === schemaOnly;
  if (typeof schema === 'boolean') return checking || schema;
  if (depth > 32 || !record(schema) || Object.keys(schema).some(k => !schemaKeys.has(k)) ||
      (Object.hasOwn(schema, 'type') && !schemaTypes.has(schema.type)) ||
      (Object.hasOwn(schema, 'enum') && (!Array.isArray(schema.enum) || !schema.enum.length)) ||
      (Object.hasOwn(schema, 'properties') && !record(schema.properties)) ||
      (Object.hasOwn(schema, 'required') && (!Array.isArray(schema.required) ||
        !schema.required.every(k => typeof k === 'string'))) ||
      numericBounds.some(k => Object.hasOwn(schema, k) && !Number.isFinite(schema[k])) ||
      ['minItems', 'maxItems'].some(k => Object.hasOwn(schema, k) &&
        (!Number.isSafeInteger(schema[k]) || schema[k] < 0))) throw new Error('Unsupported tool schema');

  const props = schema.properties ?? {};
  if (checking) {
    const children = Object.values(props);
    for (const key of ['additionalProperties', 'items']) if (Object.hasOwn(schema, key)) children.push(schema[key]);
    return children.every(child => matchesActiveSchema(child, schemaOnly, depth + 1));
  }
  const type = value === null ? 'null' : Array.isArray(value) ? 'array' : typeof value;
  if (schema.type === 'integer' ? !Number.isSafeInteger(value) : schema.type && schema.type !== type) return false;
  if (schema.enum && !schema.enum.some(item => isDeepStrictEqual(item, value))) return false;
  if (Object.hasOwn(schema, 'const') && !isDeepStrictEqual(schema.const, value)) return false;
  if (type === 'number') return !(value < schema.minimum || value > schema.maximum ||
    value <= schema.exclusiveMinimum || value >= schema.exclusiveMaximum);
  if (type === 'array') return !(value.length < schema.minItems || value.length > schema.maxItems) &&
    (!Object.hasOwn(schema, 'items') || value.every(item => matchesActiveSchema(schema.items, item, depth + 1)));
  if (type !== 'object') return true;
  if (schema.required?.some(k => !Object.hasOwn(value, k))) return false;
  return Object.entries(value).every(([key, item]) => {
    const child = Object.hasOwn(props, key) ? props[key] : schema.additionalProperties;
    return child === undefined || matchesActiveSchema(child, item, depth + 1);
  });
}

function callableTools(body) {
  const loaded = new Set();
  let searchCalls = new Set();
  const searchNames = new Set((body.tools || []).filter(tool =>
    tool.name === 'ToolSearch' || tool.type?.startsWith('tool_search_tool_')).map(tool => tool.name));
  for (const message of body.messages) {
    const preceding = searchCalls;
    searchCalls = new Set();
    if (message.role === 'assistant' && Array.isArray(message.content)) {
      for (const call of message.content) {
        if (call?.type === 'tool_use' && searchNames.has(call.name)) searchCalls.add(call.id);
      }
    }
    if (message.role !== 'user' || !Array.isArray(message.content)) continue;
    for (const block of message.content) {
      if (block?.type !== 'tool_result' || !preceding.has(block.tool_use_id) || block.is_error || !Array.isArray(block.content)) continue;
      for (const item of block.content) if (item?.type === 'tool_reference') loaded.add(item.tool_name);
    }
  }
  return new Set((body.tools || []).filter(t => !t.defer_loading || loaded.has(t.name)).map(t => t.name));
}

// Wording that local servers use when the prompt does not fit. Only the shape of the
// answer is used: the provider text itself is never echoed to the client.
const CONTEXT_OVERFLOW = new RegExp([
  'maximum context length', 'context[_ ]length[_ ]exceeded', 'exceeds? the (?:available )?context (?:size|window|length)',
  'prompt is too long', 'too many tokens', 'context window (?:is )?(?:full|exceeded)', 'input (?:is )?too long',
  'request too large', 'payload too large', 'exceed(?:s)? context limit',
].join('|'), 'i');
// A server that reports an overflow with a 5xx or 422 still describes the request, not an outage.
const OVERFLOW_STATUSES = new Set([400, 413, 422, 500, 502]);
// A spent quota or balance never recovers by waiting, so retrying it only wastes time. Only
// OpenRouter is read for this, and wording about credentials always wins so a bad key is not
// reported as a spent quota. Wording that could also describe a per-minute limit (a bare
// "quota exhausted") stays a retryable rate limit. The body is matched, never forwarded.
const QUOTA_STATUSES = new Set([400, 403, 429]);
const ERROR_BODY_DEADLINE_MS = 1500;
const QUOTA_EXHAUSTED = /insufficient[_ ]quota|exceeded your current quota|insufficient (?:credits?|funds|balance)|out of credits?|credit balance (?:is )?too low|key limit exceeded|(?:total|spend|billing) limit (?:exceeded|reached)|billing hard limit/i;
const QUOTA_AUTH_WORDING = /invalid[_ ](?:api[_ ])?key|incorrect api key|unauthori[sz]ed|authentication|no auth credentials|user not found/i;
function quotaExhaustedOf(status, text) {
  return QUOTA_STATUSES.has(status) && typeof text === 'string' && QUOTA_EXHAUSTED.test(text) && !QUOTA_AUTH_WORDING.test(text);
}
function contextOverflowOf(status, text) {
  if (!OVERFLOW_STATUSES.has(status) || typeof text !== 'string' || !CONTEXT_OVERFLOW.test(text)) return null;
  const number = value => { const n = Number(String(value).replace(/,/g, '')); return Number.isSafeInteger(n) && n > 0 ? n : null; };
  let match;
  if ((match = /(\d[\d,]*)\s*\+\s*(\d[\d,]*)\s*>\s*(\d[\d,]*)/.exec(text))) {
    const input = number(match[1]), output = number(match[2]);
    return { tokens: input !== null && output !== null ? input + output : null, limit: number(match[3]), input };
  }
  if ((match = /(\d[\d,]*)\s*tokens?\s*>\s*(\d[\d,]*)/i.exec(text))) return { tokens: number(match[1]), limit: number(match[2]) };
  if ((match = /\((\d[\d,]*) tokens\)\s*exceeds[^()]*\((\d[\d,]*) tokens\)/i.exec(text))) return { tokens: number(match[1]), limit: number(match[2]) };
  if ((match = /maximum context length is (\d[\d,]*) tokens[\s\S]{0,80}?(?:requested|resulted in) (\d[\d,]*) tokens/i.exec(text))) return { tokens: number(match[2]), limit: number(match[1]) };
  return { tokens: null, limit: null };
}

// Names why a Local server rejected a request with one fixed word, so a bare HTTP 400 can be told
// apart in the log. Only the label leaves this function: the server's wording is matched, never kept.
const REJECTION_KINDS = [
  ['context', CONTEXT_OVERFLOW],
  ['model', /model[^.]{0,60}(?:not found|not loaded|does not exist|unknown)|unknown model|no such model/i],
  ['media', /image|vision|multi-?modal|media|audio|video/i],
  ['tool_schema', /\btools?\b|function|schema|grammar|tool_choice|parameters/i],
  ['template', /chat template|jinja|template|alternat|\brole\b/i],
  ['parse', /json|parse|malformed|unexpected token|invalid body/i],
];
function rejectionKindOf(text) {
  if (typeof text !== 'string' || !text) return 'other';
  for (const [kind, pattern] of REJECTION_KINDS) if (pattern.test(text)) return kind;
  return 'other';
}

// A Local model that refuses image input fails the same way on every later turn, because the image
// stays in the history. The images become one short text note so the rest of the turn still runs.
const IMAGE_OMITTED_NOTE = '[image omitted: the Local model rejected image input]';
function withoutImages(messages) {
  let removed = 0;
  const note = () => { removed++; return { type: 'text', text: IMAGE_OMITTED_NOTE }; };
  const swap = block => block && block.type === 'image' ? note() : block;
  const next = (Array.isArray(messages) ? messages : []).map(message => {
    if (!Array.isArray(message?.content)) return message;
    return { ...message, content: message.content.map(block => {
      if (block?.type === 'tool_result' && Array.isArray(block.content))
        return { ...block, content: block.content.map(swap) };
      return swap(block);
    }) };
  });
  return { messages: next, removed };
}

// Repairs a local model's tool call from the request's own tool definitions, never from
// a guess: a name that differs only in case (when exactly one tool matches), and an
// argument sent as a string where the schema declares one plain scalar/array/object type.
const REPAIRABLE_TYPES = new Set(['boolean', 'integer', 'number', 'array', 'object']);
function toolRepairTable(body) {
  const schemas = new Map(), lower = new Map();
  for (const tool of Array.isArray(body?.tools) ? body.tools : []) {
    if (typeof tool?.name !== 'string') continue;
    schemas.set(tool.name, tool.input_schema);
    const key = tool.name.toLowerCase();
    lower.set(key, lower.has(key) ? null : tool.name);
  }
  return { schemas, lower, counts: { name: 0, argument: 0 } };
}
function coerceArgument(value, type) {
  const text = value.trim();
  switch (type) {
    case 'boolean': return /^true$/i.test(text) ? true : /^false$/i.test(text) ? false : undefined;
    case 'integer': return /^-?\d{1,15}$/.test(text) ? Number(text) : undefined;
    case 'number': return /^-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?$/.test(text) && Number.isFinite(Number(text)) ? Number(text) : undefined;
    case 'array': case 'object': {
      if (text[0] !== (type === 'array' ? '[' : '{')) return undefined;
      try {
        const parsed = JSON.parse(text);
        return Array.isArray(parsed) === (type === 'array') && parsed && typeof parsed === 'object' ? parsed : undefined;
      } catch { return undefined; }
    }
  }
  return undefined;
}
function repairableSchema(schema) {
  const properties = schema?.properties;
  return !!properties && typeof properties === 'object' &&
    Object.values(properties).some(property => REPAIRABLE_TYPES.has(property?.type));
}
function repairToolName(name, table, allowed) {
  if (!table || typeof name !== 'string' || allowed?.has(name)) return name;
  const match = table.lower.get(name.toLowerCase());
  if (!match || !allowed?.has(match)) return name;
  table.counts.name += 1;
  return match;
}
function repairToolInput(name, input, table) {
  const properties = table?.schemas.get(name)?.properties;
  if (!properties || !input || typeof input !== 'object' || Array.isArray(input)) return input;
  let repaired = input;
  for (const [key, value] of Object.entries(input)) {
    const type = properties[key]?.type;
    if (typeof value !== 'string' || !REPAIRABLE_TYPES.has(type)) continue;
    const fixed = coerceArgument(value, type);
    if (fixed === undefined) continue;
    if (repaired === input) repaired = { ...input };
    repaired[key] = fixed;
    table.counts.argument += 1;
  }
  return repaired;
}

// A reply that is nothing but a tool call written as text (a weak model that did not use
// the structured call). The tag forms are unmistakable; the JSON form must also name a
// declared tool, so an example the user asked for is not mistaken for a call.
function looksLikeTextToolCall(text, allowed) {
  if (typeof text !== 'string' || text.length > 20000) return false;
  let body = text.trim();
  // Reasoning written inline before the call is not part of the answer. Only a closed block
  // at the very start is set aside; one that never closes hides nothing it could be judged by.
  const lead = /^<(think|thinking|reasoning|thought|reasoning_scratchpad)(?:\s[^>]*)?>/i.exec(body);
  if (lead) {
    const close = new RegExp(`</${lead[1]}\\s*>`, 'i').exec(body.slice(lead[0].length));
    if (!close) return false;
    body = body.slice(lead[0].length + close.index + close[0].length).trim();
  }
  if (/^<tool_call>/i.test(body) || /^<function=[\w.-]+>/i.test(body) || /^<function_calls>/i.test(body)) return true;
  const fence = /^```(?:json)?\s*([\s\S]*?)\s*```$/i.exec(body);
  if (fence) body = fence[1];
  if (body[0] !== '{') return false;
  try {
    const call = JSON.parse(body);
    if (!call || typeof call !== 'object' || Array.isArray(call) || typeof call.name !== 'string') return false;
    const keys = Object.keys(call);
    if (!keys.every(key => ['name', 'arguments', 'parameters', 'input', 'id', 'type'].includes(key))) return false;
    if (!keys.some(key => ['arguments', 'parameters', 'input'].includes(key))) return false;
    return [...(allowed || [])].some(name => name.toLowerCase() === call.name.toLowerCase());
  } catch { return false; }
}
function textOnlyToolCall(content, allowed, repair) {
  if (!repair?.textCalls || !allowed?.size || !Array.isArray(content)) return false;
  if (content.some(block => block.type === 'tool_use')) return false;
  const texts = content.filter(block => block.type === 'text' && block.text.trim());
  return texts.length === 1 && looksLikeTextToolCall(texts[0].text, allowed);
}

// How many times the newest tool call was already made, identically, back to back. Only the
// shape is used (tool name plus its arguments with sorted keys); arguments are never logged.
const REPEAT_SIGNAL_MIN = 3;
function canonicalJson(value) {
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(',')}]`;
  // An explicit null and an omitted argument are the same call.
  if (value && typeof value === 'object') return `{${Object.keys(value).filter(key => value[key] !== null).sort().map(key => `${JSON.stringify(key)}:${canonicalJson(value[key])}`).join(',')}}`;
  return JSON.stringify(value) ?? 'null';
}
// A call counts as repeated only when its result is the same too: polling a status the
// same way while its answer changes is progress, not a loop.
function trailingRepeatedToolCall(messages) {
  if (!Array.isArray(messages)) return null;
  const results = new Map();
  for (const message of messages) {
    if (message?.role !== 'user' || !Array.isArray(message.content)) continue;
    for (const block of message.content) {
      if (block?.type === 'tool_result' && typeof block.tool_use_id === 'string') results.set(block.tool_use_id, canonicalJson(block.content ?? null));
    }
  }
  const calls = [];
  for (let i = messages.length - 1; i >= 0 && calls.length < 40; i--) {
    const message = messages[i];
    if (message?.role !== 'assistant' || !Array.isArray(message.content)) continue;
    for (let j = message.content.length - 1; j >= 0 && calls.length < 40; j--) {
      const block = message.content[j];
      if (block?.type === 'tool_use' && typeof block.name === 'string') {
        calls.push({ name: block.name, signature: block.name + '\0' + canonicalJson(block.input) + '\0' + (results.get(block.id) ?? '') });
      }
    }
  }
  if (!calls.length) return null;
  let count = 1;
  while (count < calls.length && calls[count].signature === calls[0].signature) count++;
  return { count, name: calls[0].name };
}

function checkToolIdentity(call, allowed, seen) {
  if (seen.has(call.id)) throw new Error('Duplicate tool call id');
  if (!allowed?.has(call.name)) {
    const error = new Error('Undeclared tool call');
    error.toolKind = ['Read','Write','Edit','Bash','ToolSearch','TodoWrite','Agent','Skill','Grep','Glob'].includes(call.name)
      ? call.name : call.name.startsWith('mcp__') ? 'mcp' : 'other';
    throw error;
  }
  seen.add(call.id);
}

function validToolSelection(choice, calls) {
  if (!choice) return true;
  if (choice.disable_parallel_tool_use === true && calls.length > 1) return false;
  switch (choice.type) {
    case 'auto': return true;
    case 'none': return calls.length === 0;
    case 'any': return calls.length > 0;
    case 'tool': return calls.length > 0 && calls.every(call => call.name === choice.name);
    default: return false;
  }
}

function localInlineTools(body, diagnosis = {}, allowSingleAddition = false) {
  const rejectShape = reason => { diagnosis.reason = reason; return null; };
  body = withoutNullToolMetadata(body);
  if (!Array.isArray(body.messages) || (body.tools !== undefined && !Array.isArray(body.tools))) return null;
  if (!completeClientToolHistory(body.messages)) return rejectShape('incomplete_tool_history');
  const tools = [...(body.tools || [])], messages = [];
  const sameDefinition = (first, second) => {
    const a = { ...first }, b = { ...second };
    delete a.cache_control; delete b.cache_control;
    return isDeepStrictEqual(a, b);
  };
  let sawAssistant = false;
  for (const [messageIndex, message] of body.messages.entries()) {
    if (message?.role === 'assistant') sawAssistant = true;
    if (!message || typeof message !== 'object') return null;
    if (!Array.isArray(message.content)) { messages.push(message); continue; }
    const content = [];
    let repeatedDeclaration = false;
    for (const block of message.content) {
      if (block?.type !== 'tool_addition') { content.push(block); continue; }
      if (!['user', 'system'].includes(message.role) || Object.keys(block).some(key => !['type', 'tool', 'cache_control'].includes(key)) ||
          !block.tool || typeof block.tool !== 'object' || Array.isArray(block.tool)) return null;
      if (block.tool.type === 'tool_reference') {
        // Resolve only a final system addition against one uniquely declared tool.
        // Earlier additions can change the meaning of prior turns and stay on Plan.
        if (message.role !== 'system' || messageIndex !== body.messages.length - 1 ||
            sawAssistant ||
            unexpectedInlineFields(block.tool) ||
            typeof block.tool.name !== 'string') return null;
        const matches = tools.map((tool, index) => tool?.name === block.tool.name ? index : -1).filter(index => index >= 0);
        if (matches.length !== 1) return rejectShape('unresolved_tool_reference');
        const index = matches[0], existing = tools[index];
        const cache = block.cache_control;
        if (cache !== undefined && (!cache || cache.type !== 'ephemeral' ||
            Object.keys(cache).some(key => !['type', 'ttl'].includes(key)) ||
            (cache.ttl !== undefined && !['5m', '1h'].includes(cache.ttl)) ||
            (existing.cache_control !== undefined && !isDeepStrictEqual(existing.cache_control, cache)))) return null;
        tools[index] = { ...existing, ...(existing.defer_loading === true ? {defer_loading:false} : {}),
          ...(cache !== undefined ? {cache_control:cache} : {}) };
        continue;
      }
      if (block.tool.type !== 'tool_definition' || unexpectedInlineFields(block.tool)) return null;
      // A top-level tool applies to the whole conversation. Moving a later
      // declaration there would retroactively expose or replace it in earlier
      // assistant turns, so retain the native route in that case.
      const definition = block.tool.definition;
      if (!definition || typeof definition !== 'object' || Array.isArray(definition) || typeof definition.name !== 'string') return null;
      const matches = tools.filter(previous => previous?.name === definition.name);
      const hasCacheBoundary = Object.hasOwn(block, 'cache_control') || Object.hasOwn(definition, 'cache_control');
      for (const owner of [block, definition]) {
        if (!Object.hasOwn(owner, 'cache_control')) continue;
        const cache = owner.cache_control;
        if (!cache || cache.type !== 'ephemeral' || Object.keys(cache).some(k => !['type', 'ttl'].includes(k)) ||
            (cache.ttl !== undefined && !['5m', '1h'].includes(cache.ttl))) return rejectShape('cache_conflict');
      }
      if (!hasCacheBoundary && matches.length === 1 && !matches[0].defer_loading &&
          isDeepStrictEqual(matches[0], definition)) {
        repeatedDeclaration = true;
        continue;
      }
      if (sawAssistant) {
        const blockChange = detail => {
          diagnosis.detail = detail;
          return rejectShape('mid_history_tool_change');
        };
        if (hasCacheBoundary) return blockChange('cache_boundary');
        if (!allowSingleAddition || matches.length || !/^mcp__[A-Za-z0-9_-]+__[A-Za-z0-9_-]+$/.test(definition.name) ||
            definition.name.length > 128) return blockChange('declaration_conflict');
        if (definition.defer_loading) return blockChange('new_deferred_tool');
        try { matchesActiveSchema(definition.input_schema); }
        catch (error) {
          if (error.message === 'Unsupported tool schema') return blockChange('new_schema');
          throw error;
        }
        if (diagnosis.addedTool || body.messages.some(m => Array.isArray(m?.content) && m.content.some(b =>
            b?.type === 'tool_removal'))) return blockChange('multiple_changes');
        if (messages.some(m => Array.isArray(m.content) && m.content.some(b => b?.type === 'tool_use' &&
            b.name === definition.name))) return blockChange('previous_use');
        diagnosis.addedTool = definition.name;
        content.push({type:'text', text:'Tool availability update: ' + definition.name + ' became available at this turn.'});

      }
      const tool = { ...definition };
      if (block.cache_control !== undefined) {
        if (tool.cache_control !== undefined && !isDeepStrictEqual(tool.cache_control, block.cache_control))
          return rejectShape('cache_conflict');
        tool.cache_control = block.cache_control;
      }
      const index = tools.findIndex(previous => previous?.name === tool.name);
      if (index < 0) tools.push(tool);
      else {
        const existing = tools[index];
        if (existing.defer_loading !== true && !sameDefinition(existing, tool)) return null;
        if (existing.cache_control !== undefined) {
          if (tool.cache_control !== undefined && !isDeepStrictEqual(existing.cache_control, tool.cache_control)) return rejectShape('cache_conflict');
          tool.cache_control = existing.cache_control;
        }
        tools[index] = tool;
      }
    }
    if (!content.length && repeatedDeclaration) {
      content.push({type:'text', text:'Previously declared tools remain available.'});
    }
    if (!content.length) return null;
    messages.push({ ...message, content });
  }
  if (!messages.length) return null;
  const cacheCount = tools.filter(tool => tool?.cache_control).length +
    messages.reduce((count, message) => count + (Array.isArray(message.content) ? message.content.filter(block => block?.cache_control).length : 0), 0) +
    (Array.isArray(body.system) ? body.system.filter(block => block?.cache_control).length : 0);
  if (cacheCount > 4) return null;
  return { ...body, tools, messages };
}

function compatExclusion(body, beta) {
  // Check extensions separately; the original request, not this validation copy, is forwarded.
  if (!Array.isArray(body.messages)) return 'unsupported_message_shape';
  if (unsupportedBetas(beta, true).length) return 'unsupported_beta';
  if (body.messages.some(message => !message || typeof message !== 'object')) return 'unsupported_message_shape';
  const copy = { ...body, messages: body.messages.map(message => {
    const result = { ...message, content: Array.isArray(message.content) ? message.content.filter(block =>
      !['thinking', 'redacted_thinking'].includes(block?.type)) : message.content };
    if (message.role === 'system') result.role = 'user';
    if (message.output_config !== undefined) delete result.output_config;
    return result;
  }) };
  for (const output of [body.output_config, ...body.messages.map(message => message.output_config)].filter(value => value !== undefined)) {
    if (!output || typeof output !== 'object' || Array.isArray(output) ||
        Object.keys(output).some(name => !['effort', 'format'].includes(name)) ||
        (output.effort !== undefined && !['low', 'medium', 'high', 'max', 'xhigh'].includes(output.effort)) ||
        (output.format !== undefined && (!output.format || output.format.type !== 'json_schema' ||
          Object.keys(output.format).some(name => !['type', 'schema'].includes(name)) ||
          !output.format.schema || typeof output.format.schema !== 'object' || Array.isArray(output.format.schema)))) return 'unsupported_output_config';
  }
  if (copy.output_config) copy.output_config = {};
  if (Array.isArray(body.tools)) {
    for (const tool of body.tools) for (const name of ['defer_loading', 'strict', 'eager_input_streaming'])
      if (tool?.[name] !== undefined && typeof tool[name] !== 'boolean') return 'unsupported_tool_definition';
    copy.tools = body.tools.map(tool => {
      if (!tool || typeof tool !== 'object') return tool;
      const result = { ...tool };
      for (const name of ['defer_loading', 'strict', 'eager_input_streaming']) delete result[name];
      return result;
    });
  }
  if (body.context_management !== undefined) {
    if (!body.context_management || typeof body.context_management !== 'object' || Array.isArray(body.context_management))
      return 'unsupported_context_management';
    delete copy.context_management;
  }
  if (body.thinking?.display !== undefined) {
    if (!['updates', 'omitted', 'summarized'].includes(body.thinking.display)) return 'unsupported_thinking_config';
    copy.thinking = { ...body.thinking }; delete copy.thinking.display;
  }
  return externalExclusion(copy, '', true, true);
}
// Claude Code sends these on every request, even with experimental betas disabled. They only
// steer reasoning hints or the client's context budget, so a name alone must not divert traffic to Plan.
// context-1m only raises the client budget: it adds no request field and providers ignore the header.
// fallback-credit is client bookkeeping for the Plan fallback model; it changes no request field either.
const BASELINE_BETAS = new Set(['interleaved-thinking-2025-05-14', 'effort-2025-11-24',
  'context-1m-2025-08-07', 'fallback-credit-2026-06-01']);
function unsupportedBetas(beta, localCompat = false) {
  return (beta || '').split(',').map(x => x.trim()).filter(x => x &&
    !BASELINE_BETAS.has(x) && !(localCompat && COMPAT_BETAS.has(x)) &&
    !/^oauth-\d{4}-\d{2}-\d{2}$/.test(x) && !['claude-code-20250219', 'prompt-caching-2024-07-31'].includes(x));
}
// These headers enable tool changes inside messages. A request that contains no
// such blocks has no tool-change operation to translate. All other beta names
// remain conservative: their absence of visible fields does not prove equivalence.
function unusedToolChangeBetas(body, beta) {
  const betas = unsupportedBetas(beta);
  if (!betas.length || betas.some(name => !['inline-tools-2026-09-15',
      'mid-conversation-tool-changes-2026-07-01'].includes(name))) return false;
  if (!Array.isArray(body.messages) || !completeClientToolHistory(body.messages)) return false;
  return !body.messages.some(message => Array.isArray(message?.content) &&
    message.content.some(block => ['tool_addition', 'tool_removal'].includes(block?.type)));
}
// Opt-in diagnostic: emit only fixed names and structural counts, never request
// text, tool names, schemas, opaque fields, or unknown header values.
function localBetaDiagnostic(body, beta) {
  const supported = new Set([...COMPAT_BETAS, 'thinking-token-count-2026-05-13']);
  const names = unsupportedBetas(beta);
  const candidate = localInlineTools(body);
  const fields = ['context_management', 'thinking', 'output_config', 'tool_choice'];
  const blockTypes = new Set(['tool_use', 'tool_result', 'tool_reference', 'tool_addition', 'tool_removal', 'thinking', 'redacted_thinking']);
  const blocks = Object.fromEntries([...blockTypes].map(type => [type, 0]));
  const additions = [];
  for (const message of Array.isArray(body.messages) ? body.messages : []) {
    for (const block of Array.isArray(message?.content) ? message.content : []) {
      if (blockTypes.has(block?.type)) blocks[block.type] = Math.min(65535, blocks[block.type] + 1);
      if (block?.type === 'tool_addition' && additions.length < 32) {
        const tool = block.tool, definition = tool?.definition;
        const kind = ['tool_definition', 'tool_reference'].includes(tool?.type) ? tool.type : 'other';
        const definitionKind = definition?.type === undefined ? 'unspecified' :
          ['custom', 'mcp_toolset'].includes(definition?.type) ? definition.type : 'other';
        additions.push({ role: ['user', 'assistant', 'system'].includes(message?.role) ? message.role : 'other',
          kind, definition_kind: definitionKind,
          final_message: message === body.messages[body.messages.length - 1],
          definition_has_name: typeof definition?.name === 'string',
          definition_has_schema: Boolean(definition?.input_schema),
          reference_uses_name: typeof tool?.name === 'string',
          reference_uses_tool_name: typeof tool?.tool_name === 'string',
          reference_matches_declared: Boolean(Array.isArray(body.tools) && body.tools.some(item => item?.name === (tool?.name || tool?.tool_name))),
          has_cache_control: Object.hasOwn(block, 'cache_control'),
          extra_block_fields: Object.keys(block).some(key => !['type','tool','cache_control'].includes(key)),
          extra_tool_fields: Boolean(tool && unexpectedInlineFields(tool)) });
      }
      if (block?.type === 'tool_result' && Array.isArray(block.content)) {
        for (const nested of block.content) if (nested?.type === 'tool_reference')
          blocks.tool_reference = Math.min(65535, blocks.tool_reference + 1);
      }
    }
  }
  return { known_betas: [...new Set(names.filter(name => supported.has(name)))].sort(),
    unknown_beta_count: names.filter(name => !supported.has(name)).length,
    tool_count: Math.min(65535, Array.isArray(body.tools) ? body.tools.length : 0),
    deferred_count: Math.min(65535, Array.isArray(body.tools) ? body.tools.filter(tool => tool?.defer_loading === true).length : 0),
    fields: fields.filter(name => Object.hasOwn(body, name)), blocks, additions,
    tool_shapes: candidate && Array.isArray(candidate.tools) ? candidate.tools.map(tool => ({
      kind: tool?.type === undefined || tool?.type === 'custom' ? 'custom' :
        tool?.type === 'advisor_20260301' ? 'advisor' :
        /^tool_search_tool_(regex|bm25)_\d{8}$/.test(tool?.type || '') ? 'tool_search' : 'other',
      has_schema: Boolean(tool?.input_schema),
      has_extra_fields: Boolean(tool && Object.keys(tool).some(key => !['name','description','input_schema','cache_control','type','defer_loading','strict','eager_input_streaming'].includes(key)))
    })).slice(0, 64) : [],
    compat_exclusion: compatExclusion(body, ''),
    transformed_exclusion: candidate ? compatExclusion(candidate, '') : 'not_transformable' };
}
function externalExclusion(body, beta, localOnly = false, localCompat = false) {
  // Unknown betas/fields belong to the subscription API and are never stripped; native reasoning is
  // the one exception, dropped from the external copy because no other provider can verify it.
  if (unsupportedBetas(beta).length) return 'unsupported_beta';
  if (Object.keys(body).some(name => !BASIC_FIELDS.has(name))) return 'unsupported_request_field';
  // Claude Code sends a context turn with role "system" in messages; it carries text only.
  const systemContentOK = content => typeof content === 'string' ? content.trim().length > 0 :
    Array.isArray(content) && content.length > 0 && content.every(block => block?.type === 'text');
  if (!Array.isArray(body.messages) || body.messages.some(message => !message ||
      !['user', 'assistant', 'system'].includes(message.role) ||
      (message.role === 'system' && !systemContentOK(message.content)) ||
      Object.keys(message).some(name => !['role', 'content'].includes(name)))) return 'unsupported_message_shape';
  if (body.thinking && (!['enabled', 'disabled', 'adaptive'].includes(body.thinking.type) || Object.keys(body.thinking).some(name => !['type', 'budget_tokens'].includes(name)))) return 'unsupported_thinking_config';
  if (body.output_config && Object.keys(body.output_config).some(name => name !== 'effort')) return 'unsupported_output_config';
  if (body.tool_choice && Object.keys(body.tool_choice).some(name => !['type', 'name', 'disable_parallel_tool_use'].includes(name))) return 'unsupported_tool_choice';
  let contentDetail = 'unsupported_content';
  const contentOK = (content, toolResult = false) => typeof content === 'string' || (Array.isArray(content) && content.every(block => {
    const fields = localCompat && toolResult && block?.type === 'tool_reference' ? new Set(['type', 'tool_name', 'cache_control']) : CONTENT_FIELDS[block?.type];
    if (isNativeThinking(block)) return nativeThinkingOK(block);
    if (!block || !fields) {
      contentDetail = 'unsupported_content_block';
      return false;
    }
    if ((block.type === 'tool_reference' && (typeof block.tool_name !== 'string' ||
        !Array.isArray(body.tools) || !body.tools.some(tool => tool?.name === block.tool_name))) || Object.keys(block).some(key => !fields.has(key) &&
        !(localOnly && block.type === 'tool_use' && key === 'provider_specific_fields')) ||
        (localOnly && Object.hasOwn(block, 'provider_specific_fields') && block.provider_specific_fields !== null &&
          (typeof block.provider_specific_fields !== 'object' || Array.isArray(block.provider_specific_fields)))) {
      contentDetail = 'unsupported_content_field';
      return false;
    }
    if (block.type === 'tool_use' && Object.hasOwn(block, 'caller') &&
        (!block.caller || typeof block.caller !== 'object' || Array.isArray(block.caller) ||
          block.caller.type !== 'direct' || Object.keys(block.caller).length !== 1)) {
      contentDetail = 'unsupported_tool_caller';
      return false;
    }
    // Anthropic permits an omitted tool_result content; preserve that distinction
    // rather than rewriting it to an empty string or routing it as an unknown block.
    return block.type !== 'tool_result' || !Object.hasOwn(block, 'content') || contentOK(block.content, true);
  }));
  if (!body.messages.every(message => contentOK(message.content)) ||
      (body.system !== undefined && !contentOK(body.system))) return contentDetail;
  if (body.tools !== undefined && (!Array.isArray(body.tools) || body.tools.some(tool =>
    !tool || typeof tool.name !== 'string' || !/^[a-zA-Z0-9_-]+$/.test(tool.name) ||
    !tool.input_schema || typeof tool.input_schema !== 'object' || Array.isArray(tool.input_schema) ||
    Object.keys(tool).some(name => !['name', 'description', 'input_schema', 'cache_control', 'type'].includes(name)) ||
    (tool.type !== undefined && tool.type !== 'custom')))) return 'unsupported_tool_definition';
  return null;
}

function localEndpoint(value, allowRemote, httpUrl) {
  if (typeof value !== 'string' || /[\x00-\x20\x7f]/.test(value)) throw new Error('Invalid Local Messages URL');
  // Check the original authority and path before WHATWG URL normalization can
  // erase userinfo or turn alternate addresses and dot segments into accepted forms.
  const raw = /^(https?):\/\/([^/?#]+)(\/[^?#]*)(?:\?[^#]*)?(?:#.*)?$/i.exec(value);
  if (!raw || raw[2].includes('@') || raw[2].includes('\\') || raw[3] !== '/v1/messages')
    throw new Error('Invalid Local Messages URL');
  const host = raw[2].startsWith('[') ? raw[2].slice(0, raw[2].indexOf(']') + 1) : raw[2].split(':')[0];
  let url;
  try { url = new URL(value); } catch { throw new Error('Local Messages URL required'); }
  const loopback = ['127.0.0.1', '[::1]'].includes(host.toLowerCase());
  const internalHttp = url.protocol === 'http:' && value === httpUrl;
  if (!['http:', 'https:'].includes(url.protocol) || url.port === '0' || (!loopback && !internalHttp && (!allowRemote || url.protocol !== 'https:')) ||
      url.username || url.password || url.search || url.hash || url.pathname !== '/v1/messages')
    throw new Error('Local Messages URL requires loopback, approved internal HTTP, or explicitly allowed remote HTTPS');
  return url.href;
}

// Verified live against OpenRouter: every message carries id, role=assistant and token usage.
const validMessageMeta = message => typeof message?.id === 'string' && message.id && message.role === 'assistant' &&
  Number.isSafeInteger(message.usage?.input_tokens) && message.usage.input_tokens >= 0 &&
  Number.isSafeInteger(message.usage?.output_tokens) && message.usage.output_tokens >= 0;

// Frames a provider may send once a message has started.
const STREAM_USAGE_FIELDS = [...DIAGNOSTIC_USAGE_FIELDS, 'prompt_tokens', 'prompt_tokens_details', 'cache_creation'];
const STREAM_EVENTS = new Set(['message_start', 'content_block_start', 'content_block_delta',
  'content_block_stop', 'message_delta', 'message_stop', 'ping']);

// Validates one SSE frame and returns the text to forward. Throws on anything the
// client could not accept, which is what keeps a bad reply from reaching the session.
function streamValidator(model, clientModel, strictMeta, rejectThinking = false, choice = null, allowedTools = null, repair = null) {
  let started = false, delta = false, stopped = false, usable = false, stopReason;
  // Frames may only leave the proxy once the reply provably has usable content: until
  // then a failure must stay recoverable by the selected provider's retry policy.
  let publishable = false, sawThinking = false, reportedModel = null;
  const blocks = new Map();
  const indices = new Set();
  const diagnosticCounts = {};
  const reportedUsage = {};
  let diagnosticUsage = {};
  function updateReportedUsage(update) {
    for (const field of STREAM_USAGE_FIELDS) {
      if (Object.hasOwn(update ?? {}, field)) reportedUsage[field] = update[field];
    }
    if (!validCacheUsage(reportedUsage)) throw new InvalidCacheUsage();
    diagnosticUsage = safeResponseUsage(reportedUsage);
  }
  let measuredInput = null, measuredOutput = null;
  const chosenCalls = [];
  const seenIds = new Set();
  let leakedText = '';
  const thinking = block => ['thinking', 'redacted_thinking'].includes(block?.type);
  // One pass over the frame's lines replaces three split(/\r?\n/) arrays per frame: the
  // joined `data:` payload and the event name the previous code built twice.
  // The rules are: every `data:` line is trimmed and joined with \n, the last non-empty
  // `event:` name wins (that is what the SSE spec says when a frame repeats the field),
  // and an empty `event:` value is not a name at all, so it cannot shadow the payload.
  const parseFrame = frame => {
    let data = '', named, lines = null, sawData = false;
    for (let start = 0; start <= frame.length;) {
      let end = frame.indexOf('\n', start);
      if (end === -1) end = frame.length;
      let line = frame.slice(start, end);
      if (line.endsWith('\r')) line = line.slice(0, -1);
      if (line.startsWith('data:')) {
        if (lines === null) lines = [];
        lines.push(line.slice(5).trim());
        sawData = true;
      } else if (line.startsWith('event:')) {
        const candidate = line.slice(6).trim();
        if (candidate) named = candidate;
      }
      if (end === frame.length) break;
      start = end + 1;
    }
    if (sawData) data = lines.join('\n');
    return { data, named };
  };
  return {
    get started() { return started; },
    get stopped() { return stopped; },
    get publishable() { return publishable && started; },
    get reportedModel() { return reportedModel; },
    get usage() { return { ...diagnosticUsage, input_tokens: measuredInput, output_tokens: measuredOutput }; },
    validate(frame) {
      const { data, named } = parseFrame(frame);
      // A frame whose only data field is empty carries no event; forward it untouched
      // instead of handing the parser a payload it cannot classify.
      if (!data.trim()) return frame + '\n\n';
      if (data.trim() === '[DONE]') { if (!stopped) throw new Error('Premature stream terminator'); return ''; }
      const event = JSON.parse(data);
      let rewritten = null;
      const eventName = named ?? (typeof event.type === 'string' ? event.type : undefined);
      if (eventName !== undefined && eventName !== event.type) throw new Error('Unexpected stream event');
      if (!STREAM_EVENTS.has(event.type)) throw new Error('Unexpected stream event');
      if (stopped) { if (event.type === 'ping') return ''; throw new Error('Event after message stop'); }
      if (event.type === 'message_start') {
        if (started || event.message?.model !== model) throw new Error('Wrong response model');
        updateReportedUsage(event.message.usage);
        if (strictMeta && !validMessageMeta(event.message)) throw new Error('Invalid stream metadata');
        if (event.message.content !== undefined && (!Array.isArray(event.message.content) || event.message.content.length))
          throw new Error('Nonempty stream start content');
        reportedModel = event.message.model;
        started = true;
        measuredInput = diagnosticUsage.input_tokens ?? null;
        event.message.model = clientModel;
      } else if (event.type !== 'ping' && !started) throw new Error('Missing start');
      if (event.type === 'content_block_start') {
        if (!Number.isInteger(event.index) || event.index < 0 || indices.has(event.index) || delta) throw new Error('Invalid content block');
        if (!validContentBlock(event.content_block)) {
          const error = new Error('Invalid content block');
          throw badToolInput(event.content_block) ? markToolInput(error) : error;
        }
        // Ordinary mode never accepts reasoning blocks from the external provider; the
        // buffered path caught these with a text scan, which a stream cannot rely on.
        if (thinking(event.content_block)) {
          if (rejectThinking) throw new Error('Thinking response in ordinary mode');
          sawThinking = true;
        }
        indices.add(event.index);
        const type = event.content_block.type;
        let hold = false;
        if (type === 'tool_use') {
          const fixedName = repairToolName(event.content_block.name, repair, allowedTools);
          if (fixedName !== event.content_block.name) {
            event.content_block.name = fixedName;
            rewritten = `${named ? `event: ${named}\n` : ''}data: ${JSON.stringify(event)}\n\n`;
          }
          checkToolIdentity(event.content_block, allowedTools, seenIds);
          // The arguments of a repairable tool are held and sent once, after the repair.
          hold = !!repair && repairableSchema(repair.schemas.get(event.content_block.name));
        }
        if (choice && type === 'tool_use') chosenCalls.push({name:event.content_block.name});
        if (DIAGNOSTIC_BLOCK_TYPES.includes(type)) diagnosticCounts[type] = Math.min(65535, (diagnosticCounts[type] || 0) + 1);
        usable ||= usableContent(event.content_block);
        blocks.set(event.index, { type: event.content_block.type, json: '', hasJson: false, name: event.content_block.name, hold });
      }
      if (event.type === 'content_block_delta') {
        const block = blocks.get(event.index);
        if (!block || !event.delta) throw new Error('Unknown content block');
        if (['thinking_delta', 'signature_delta'].includes(event.delta.type)) {
          if (rejectThinking) throw new Error('Thinking response in ordinary mode');
          sawThinking = true;
        }
        if (event.delta.type === 'input_json_delta' && block.type === 'tool_use' && typeof event.delta.partial_json === 'string') {
          block.hasJson = true;
          block.json += event.delta.partial_json;
          if (block.hold) rewritten = '';
        } else if (!((event.delta.type === 'text_delta' && block.type === 'text' && typeof event.delta.text === 'string') ||
            (event.delta.type === 'thinking_delta' && block.type === 'thinking' && typeof event.delta.thinking === 'string') ||
            (event.delta.type === 'signature_delta' && block.type === 'thinking' && typeof event.delta.signature === 'string')))
          throw new Error('Invalid content delta');
        if (event.delta.type === 'text_delta' && repair?.textCalls && leakedText.length <= 20000) leakedText += event.delta.text;
        if (event.delta.type === 'text_delta' && event.delta.text.trim().length > 0) { usable = true; publishable = true; }
      }
      if (event.type === 'content_block_stop') {
        const block = blocks.get(event.index);
        if (!block) throw new Error('Unknown content block');
        if (block.type === 'tool_use' && !block.hasJson) publishable = true;
        if (block.hasJson && block.json.trim()) {
          let input;
          try { input = JSON.parse(block.json); } catch (error) { throw block.type === 'tool_use' ? markToolInput(error) : error; }
          if (!input || typeof input !== 'object' || Array.isArray(input)) throw new Error('Invalid tool input');
          if (block.type === 'tool_use') publishable = true;
          if (block.hold) {
            const fixed = repairToolInput(block.name, input, repair);
            const delta = { type: 'content_block_delta', index: event.index, delta: { type: 'input_json_delta', partial_json: JSON.stringify(fixed) } };
            rewritten = `event: content_block_delta\ndata: ${JSON.stringify(delta)}\n\n${frame}\n\n`;
          }
        }
        blocks.delete(event.index);
      }
      if (event.type === 'message_delta') {
        if (blocks.size || !STOP_REASONS.has(event.delta?.stop_reason) ||
            (event.delta.stop_reason === 'tool_use' && !diagnosticCounts.tool_use) ||
            (event.delta.stop_reason === 'end_turn' && diagnosticCounts.tool_use)) throw new Error('Incomplete message');
        if (strictMeta && event.usage !== undefined && (!event.usage || typeof event.usage !== 'object' || Array.isArray(event.usage) ||
            ['input_tokens', 'output_tokens'].some(name => Object.hasOwn(event.usage, name) &&
              (!Number.isSafeInteger(event.usage[name]) || event.usage[name] < 0)))) throw new Error('Invalid stream metadata');
        delta = true;
        stopReason = event.delta.stop_reason;
        const deltaUsage = safeResponseUsage(event.usage);
        updateReportedUsage(event.usage);
        measuredInput = diagnosticUsage.input_tokens ?? null;
        measuredOutput = deltaUsage.output_tokens ?? null;
      }
      if (event.type === 'message_stop') {
        if (!started || !delta || blocks.size) throw new Error('Missing start or delta');
        stopped = true;
      }
      if (rewritten !== null) return rewritten;
      return model === clientModel || event.type !== 'message_start' ? frame + '\n\n' :
        frame.split(/\r?\n/).filter(line => !line.startsWith('data:')).concat(`data: ${JSON.stringify(event)}`).join('\n') + '\n\n';
    },
    finish() {
      if (!started || !stopped) throw new Error('Truncated stream');
      if (choice && !(CONTROL_STOPS.has(stopReason) && !chosenCalls.length) && !validToolSelection(choice, chosenCalls)) throw new Error('Invalid tool selection');
      if (!usable && !CONTROL_STOPS.has(stopReason)) throw emptyResponseError(
        'stream_without_usable_content', 'sse', stopReason, diagnosticCounts, diagnosticUsage);
      if (rejectThinking && sawThinking) throw new Error('Thinking response in ordinary mode');
      if (repair?.textCalls && allowedTools?.size && !diagnosticCounts.tool_use && looksLikeTextToolCall(leakedText, allowedTools)) throw new Error('Text tool call');
    },
  };
}

async function bufferedResponse(upstream, model, clientModel, stream, signal, onProgress, strictMeta = false, onFrame = null, rejectThinking = false, onDrain = null, onChunk = null, choice = null, allowedTools = null, observeUsage = null, repair = null) {
  if (!upstream.ok) throw new Error('External request failed');
  const sse = (upstream.headers.get('content-type') || '').includes('text/event-stream');
  if (!upstream.body) throw emptyResponseError('missing_body', sse ? 'sse' : 'json');
  if (stream === true && !sse) throw new Error('Invalid response');
  if (stream !== true && sse) throw new Error('Unexpected SSE response');
  const reader = upstream.body.getReader();
  const chunks = [];
  const output = [];
  let size = 0, eventPending = '', forwarded = false, lastChunkAtMs = null;
  const eventDecoder = new TextDecoder();
  const validator = sse ? streamValidator(model, clientModel, strictMeta, rejectThinking, choice, allowedTools, repair) : null;
  if (validator && observeUsage) observeUsage(() => validator.usage);
  const cancel = () => { reader.cancel().catch(() => {}); };
  signal.addEventListener('abort', cancel, { once: true });
  const drainIfNeeded = async () => {
    if (!backpressured) return;
    backpressured = false;
    if (onDrain) await onDrain();
  };
  // A frame is forwarded as soon as it validates, so the client sees tokens while the
  // provider is still generating. An invalid frame after that point can no longer fall
  // back, so it is reported with `streamed` for the caller to close the response.
  const pending = [];
  let committed = false;
  let backpressured = false;
  const forward = text => {
    if (!onFrame || !text) return;
    try {
      // write() === false means the socket buffer is full; the caller must wait for drain.
      backpressured = onFrame(text) === false;
      forwarded = true;
    } catch { /* client went away; the close handler aborts */ }
  };
  const emit = text => {
    if (!onFrame || !text) return;
    if (committed) { forward(text); return; }
    pending.push(text);
    if (!validator.publishable) return;
    committed = true;
    for (const item of pending.splice(0)) forward(item);
  };
  const guarded = operation => {
    try { return operation(); } catch (error) {
      if (forwarded) Object.assign(error, { streamed: true });
      throw error;
    }
  };
  try {
    while (true) {
      signal.throwIfAborted();
      const { done, value } = await reader.read();
      signal.throwIfAborted();
      if (done) break;
      onProgress?.();
      if (onChunk) {
        const now = performance.now();
        if (lastChunkAtMs !== null) onChunk(now - lastChunkAtMs);
        lastChunkAtMs = now;
      }
      size += value.byteLength;
      if (size > MAX_RESPONSE) throw new Error('Response too large');
      if (!sse) chunks.push(Buffer.from(value));
      await drainIfNeeded();
      if (sse) {
        eventPending += eventDecoder.decode(value, { stream: true });
        let terminal = false;
        let start = 0;
        let boundary = nextFrameBoundary(eventPending, start);
        // Advance with indexOf instead of re-slicing the remainder per frame: a chunk that
        // carried N frames used to copy the whole tail N times (O(n²) in the chunk size).
        while (boundary.index !== -1) {
          const frame = eventPending.slice(start, boundary.index);
          start = boundary.index + boundary.length;
          const text = guarded(() => validator.validate(frame));
          if (onFrame) emit(text); else if (text) output.push(text);
          // Keep draining buffered frames after the stop so a trailing protocol error is
          // still caught, then stop reading; the provider may leave the stream open.
          if (validator.stopped) terminal = true;
          boundary = nextFrameBoundary(eventPending, start);
        }
        if (start) eventPending = eventPending.slice(start);
        if (terminal) break;
      }
    }
  } finally {
    signal.removeEventListener('abort', cancel);
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
  if (!sse) {
    const text = (chunks.length === 1 ? chunks[0] : Buffer.concat(chunks)).toString('utf8');
    if (!text.trim()) throw emptyResponseError('empty_body', 'json');
    const response = JSON.parse(text);
    if (observeUsage) {
      const reported = safeResponseUsage(response?.usage);
      observeUsage(() => reported, response?.usage);
    }
    if (response.type !== 'message' || response.model !== model || !Array.isArray(response.content) ||
        !response.content.every(block => validContentBlock(block) || badToolInput(block)) || !STOP_REASONS.has(response.stop_reason) ||
        (response.stop_reason === 'tool_use' && !response.content.some(block => block.type === 'tool_use')) ||
        (response.stop_reason === 'end_turn' && response.content.some(block => block.type === 'tool_use'))) throw new Error('Invalid message response');
    if (strictMeta && !validMessageMeta(response)) {
      if (!validCacheUsage(response.usage)) throw new InvalidCacheUsage();
      throw new Error('Invalid message response');
    }
    if (rejectThinking && response.content.some(block => ['thinking', 'redacted_thinking'].includes(block.type)))
      throw new Error('Thinking response in ordinary mode');
    if (!response.content.some(usableContent) && !CONTROL_STOPS.has(response.stop_reason)) {
      const counts = {};
      for (const block of response.content) counts[block.type] = Math.min(65535, (counts[block.type] || 0) + 1);
      throw emptyResponseError(response.content.length ? 'content_without_usable_output' : 'empty_content',
        'json', response.stop_reason, counts, response.usage);
    }
    if (!validCacheUsage(response.usage)) throw new InvalidCacheUsage();
    if (response.content.some(badToolInput)) throw markToolInput(new Error('Invalid message response'));
    const seenIds = new Set();
    for (const block of response.content) {
      if (block.type !== 'tool_use') continue;
      block.name = repairToolName(block.name, repair, allowedTools);
      block.input = repairToolInput(block.name, block.input, repair);
      checkToolIdentity(block, allowedTools, seenIds);
    }
    if (textOnlyToolCall(response.content, allowedTools, repair)) throw new Error('Text tool call');
    if (choice) {
      const calls = response.content.filter(block => block.type === 'tool_use');
      if (!(CONTROL_STOPS.has(response.stop_reason) && !calls.length) && !validToolSelection(choice, calls))
        throw new Error('Invalid tool selection');
    }
    const reportedModel = response.model;
    response.model = clientModel;
    return { reportedModel, contentType: 'application/json', text: JSON.stringify(response), streamed: false };
  }
  const tail = eventPending;
  // A split [DONE] or ping after message_stop must not turn a valid answer into a retry,
  // while a truncated real event still does.
  const tailText = tail.trim();
  const benignTail = !tailText || tailText === 'event: ping' || /^data:\s*\[D?O?N?E?\]?$/.test(tailText);
  if (!benignTail) throw guarded(() => { throw new Error('Trailing incomplete event'); });
  guarded(() => validator.finish());
  if (onFrame) return { reportedModel: validator.reportedModel, usage: validator.usage, contentType: 'text/event-stream', text: committed ? '' : pending.join(''), streamed: forwarded };
  return { reportedModel: validator.reportedModel, usage: validator.usage, contentType: 'text/event-stream', text: output.join(''), streamed: false };
}

function jsonMessageStream(text, requireMeta = true) {
  const message = JSON.parse(text);
  // Local compatibility servers return Messages-shaped bodies without OpenRouter metadata;
  // local-only (and OpenRouter) still require it.
  if (requireMeta && !validMessageMeta(message)) throw new Error('Invalid stream metadata');
  if (!message || typeof message !== 'object' || !Array.isArray(message.content))
    throw new Error('Invalid message response');
  const frame = (type, fields = {}) => `event: ${type}\ndata: ${JSON.stringify({ type, ...fields })}\n\n`;
  // Provider-only top-level fields such as OpenRouter reasoning_details must survive the
  // JSON→SSE reassembly, or a client that requested reasoning over a forced-JSON turn
  // silently loses the very payload it asked for.
  const passthrough = {};
  if (Array.isArray(message.reasoning_details)) passthrough.reasoning_details = message.reasoning_details;
  let output = frame('message_start', { message: { ...message, ...passthrough, content: [], stop_reason: null, stop_sequence: null,
    usage: { ...message.usage, output_tokens: 0 } } });
  message.content.forEach((block, index) => {
    const initial = block.type === 'text' ? { ...block, text: '' } : block.type === 'thinking' ?
      { ...block, thinking: '', ...(block.signature !== undefined ? { signature: '' } : {}) } : block.type === 'tool_use' ? { ...block, input: {} } : block;
    output += frame('content_block_start', { index, content_block: initial });
    if (block.type === 'text') output += frame('content_block_delta', { index, delta: { type: 'text_delta', text: block.text } });
    if (block.type === 'tool_use') output += frame('content_block_delta', { index, delta: { type: 'input_json_delta', partial_json: JSON.stringify(block.input) } });
    if (block.type === 'thinking') {
      output += frame('content_block_delta', { index, delta: { type: 'thinking_delta', thinking: block.thinking } });
      if (block.signature) output += frame('content_block_delta', { index, delta: { type: 'signature_delta', signature: block.signature } });
    }
    output += frame('content_block_stop', { index });
  });
  output += frame('message_delta', { delta: { stop_reason: message.stop_reason, stop_sequence: message.stop_sequence ?? null }, usage: message.usage });
  output += frame('message_stop');
  return { contentType: 'text/event-stream', text: output };
}

function abortable(promise, signal) {
  return new Promise((resolve, reject) => {
    const abort = () => reject(new Error('Request aborted'));
    if (signal.aborted) return abort();
    signal.addEventListener('abort', abort, { once: true });
    Promise.resolve(promise).then(resolve, reject).finally(() => signal.removeEventListener('abort', abort));
  });
}

export async function diagnoseLocal({ localUrl, localModel, localKey, localHttpUrl,
  localAllowRemote = false, fetchImpl = fetch, timeoutMs = 60000 }) {
  const url = localEndpoint(localUrl, localAllowRemote, localHttpUrl);
  if (typeof localAllowRemote !== 'boolean' || typeof localModel !== 'string' || !localModel.trim() ||
      !Number.isFinite(timeoutMs) || timeoutMs <= 0 || timeoutMs > 60000)
    throw new Error('Invalid Local diagnostic configuration');
  if (localKey !== undefined && (typeof localKey !== 'string' || /[\x00-\x1f\x7f]/.test(localKey)))
    throw new Error('Invalid Local credential');
  return diagnoseEndpoint({ url, model: localModel, key: localKey, fetchImpl, timeoutMs });
}

// Refused because no trusted CA signed the certificate: ca_file fixes these, a retry does not.
const TLS_TRUST_ERRORS = new Set(['UNABLE_TO_VERIFY_LEAF_SIGNATURE', 'DEPTH_ZERO_SELF_SIGNED_CERT',
  'SELF_SIGNED_CERT_IN_CHAIN', 'UNABLE_TO_GET_ISSUER_CERT_LOCALLY', 'UNABLE_TO_GET_ISSUER_CERT']);

// Observed reasoning models need 70-120 tokens for a one-word answer; this leaves real room.
const LOCAL_RETRY_OUTPUT_TOKENS = 2048;

async function diagnoseEndpoint({ url, model, key, fetchImpl, timeoutMs, openrouter = false, openrouterUpstreamProvider = '' }) {
  if (!Number.isFinite(timeoutMs) || timeoutMs <= 0 || timeoutMs > 60000) throw new Error('Invalid diagnostic timeout');
  const headers = { 'content-type': 'application/json', 'anthropic-version': '2023-06-01' };
  if (key) headers.authorization = `Bearer ${key}`;
  const controller = new AbortController();
  const { signal } = controller;
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  let received = false;
  try {
    const options = { method: 'POST', headers, redirect: 'error', signal,
      body: JSON.stringify({ model, max_tokens: 512, stream: false, ...(openrouter ? { provider: openrouterProvider(openrouterUpstreamProvider) } : {}),
        messages: [{ role: 'user', content: 'Reply with exactly LOCAL_DIAGNOSTIC_OK. Do not use tools.' }] }) };
    let response = await abortable(fetchImpl(url, options), signal);
    if (response.status === 404 && !openrouter) {
      await response.body?.cancel();
      response = await abortable(chatFetch(fetchImpl, url, options), signal);
    }
    received = true;
    if (!response.ok) {
      await response.body?.cancel();
      return { local_diagnostic: false, inference_checked: true, reason: 'http_error', status: response.status };
    }
    const validated = await abortable(bufferedResponse(response, model, model, false, signal), signal);
    if (validated.contentType !== 'application/json') throw new Error('Expected JSON diagnostic response');
    const message = JSON.parse(validated.text);
    const reply = message.content.filter(block => block.type === 'text').map(block => block.text).join('').trim();
    const passed = reply === 'LOCAL_DIAGNOSTIC_OK' && message.stop_reason === 'end_turn';
    return { local_diagnostic: passed, inference_checked: true, model_confirmed: true, reply_confirmed: passed,
      reason: message.stop_reason !== 'end_turn' ? 'incomplete_response' : passed ? 'ready_inference_only' : 'reply_mismatch' };
  } catch (error) {
    // Only the code is read: the message can carry the server's address.
    const untrusted = TLS_TRUST_ERRORS.has(error?.cause?.code);
    return { local_diagnostic: false, inference_checked: true,
      reason: signal.aborted ? 'timeout' : received ? 'invalid_response' : untrusted ? 'tls_untrusted' : 'connection_failed' };
  } finally {
    clearTimeout(timer);
  }
}

export async function checkConnection({ provider, key, openrouterModel, openrouterUpstreamProvider = '', fetchImpl = fetch, timeoutMs = 15000, ...config }) {
  if (!validUpstreamProvider(openrouterUpstreamProvider)) throw new Error('Invalid OpenRouter upstream provider');
  if (!['local', 'openrouter'].includes(provider)) throw new Error('Unsupported connection provider');
  if (provider === 'openrouter' && (!validOpenRouterModel(openrouterModel) || typeof key !== 'string' || !/^sk-or-[A-Za-z0-9_-]+$/.test(key)))
    throw new Error('Invalid OpenRouter connection configuration');
  const result = await (provider === 'local' ? diagnoseLocal({ ...config, timeoutMs, fetchImpl }) :
    diagnoseEndpoint({ url: 'https://openrouter.ai/api/v1/messages', model: openrouterModel, key, fetchImpl, timeoutMs, openrouter: true, openrouterUpstreamProvider }));
  return { connection_check: result.local_diagnostic, provider, inference_checked: result.inference_checked,
    model_confirmed: result.model_confirmed === true, reply_confirmed: result.reply_confirmed === true,
    reason: result.local_diagnostic ? 'ready' : [401, 403].includes(result.status) ? 'authentication_failed' : result.reason,
    ...(Number.isInteger(result.status) ? { status: result.status } : {}) };
}

// Retry-After is delta-seconds or an HTTP-date (RFC 7231); the proxy works in milliseconds.
// A value beyond 10 minutes is clamped: a client may be told to wait, but the proxy never
// trusts an unbounded number from a provider.
const RETRY_AFTER_MAX_MS = 10 * 60 * 1000;
// A 429 may name its own recovery window; the breaker trusts it only up to the same cap.
const RATE_LIMIT_COOLDOWN_MAX_MS = 10 * 60 * 1000;
// Date.parse is lenient enough to read arbitrary text as a year, so dates are shape-checked
// first against the three HTTP-date forms (IMF-fixdate, RFC 850, asctime).
const MONTH = 'Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec';
const SHORT_DAY = 'Mon|Tue|Wed|Thu|Fri|Sat|Sun';
const LONG_DAY = 'Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday';
const HTTP_DATE = new RegExp(`^(?:(?:${SHORT_DAY}), \\d{2} (?:${MONTH}) \\d{4} \\d{2}:\\d{2}:\\d{2} GMT|` +
  `(?:${LONG_DAY}), \\d{2}-(?:${MONTH})-\\d{2} \\d{2}:\\d{2}:\\d{2} GMT|` +
  `(?:${SHORT_DAY}) (?:${MONTH}) [ \\d]\\d \\d{2}:\\d{2}:\\d{2} \\d{4})$`);
export function parseRetryAfter(value, nowMs = Date.now()) {
  if (typeof value !== 'string') return null;
  const text = value.trim();
  if (!text) return null;
  // Tolerate fractional seconds: providers send them even though the RFC does not.
  if (/^\d+(?:\.\d+)?$/.test(text)) return Math.min(Number(text) * 1000, RETRY_AFTER_MAX_MS);
  if (!HTTP_DATE.test(text)) return null;
  // The asctime form carries no zone marker but is defined as GMT; Date.parse would read it
  // as local time and turn a future wait into a past date outside a UTC host.
  const at = Date.parse(/ GMT$/.test(text) ? text : `${text} GMT`);
  if (!Number.isFinite(at)) return null;
  const reference = Number.isFinite(nowMs) ? nowMs : Date.now();
  return Math.min(Math.max(at - reference, 0), RETRY_AFTER_MAX_MS);
}

// Local admission env knobs shared by the createProxy defaults and the CLI decode: ASCII
// digits only, inside the documented bounds for that knob. A set-but-invalid value fails
// startup loudly (the launcher filters these first, so reaching this error means a direct
// proxy run with a malformed value).
const localAdmissionEnv = (name, fallback, min, max) => {
  const raw = process.env[name];
  if (raw === undefined) return fallback;
  if (!/^[0-9]+$/.test(raw)) throw new Error('Invalid Local admission limits');
  const value = Number(raw);
  if (value < min || value > max) throw new Error('Invalid Local admission limits');
  return value;
};

export function createProxy({ key, nonce, fetchImpl = process.env.ROUTE_UPSTREAM_H2 === '1' ? http2UpstreamFetch : fetch, provider = 'openrouter', openrouterModel, openrouterUpstreamProvider = '', localUrl,
  localModel, localKey, localAllowRemote = false, localHttpUrl, cliKind = null, cliRequestedModel = null, localOnly = false, localCompat = false, openrouterCompat = false, fallbackModel = 'claude-sonnet-5-5', retryDelayMs = 1000,
  cooldownMs = Number.isFinite(Number(process.env.ROUTE_COOLDOWN_MS))
    ? Math.min(600000, Math.max(0, Number(process.env.ROUTE_COOLDOWN_MS))) : 30000,
  // Local/compat sessions keep a fixed total per-attempt limit; slow local reasoning models
  // can need more. ROUTE_LOCAL_ATTEMPT_TIMEOUT_MS raises it (bounded to 30s..15min). Ordinary
  // mode keeps its 30s silence window by design.
  attemptTimeoutMs = localOnly || openrouterCompat
    ? localAdmissionEnv('ROUTE_LOCAL_ATTEMPT_TIMEOUT_MS', 120000, 30000, 900000) : 30000,
  localFirstByteTimeoutMs = attemptTimeoutMs,
  // A reply this proxy refused to stream arrives only when generation ends, so its wait covers all of it.
  localBufferedTimeoutMs = localFirstByteTimeoutMs, planHeaderMs = 120000, planIdleMs = 300000, attemptCeilingMs = 300000, now = Date.now,
  // P1 step budget: the aggregate retry wait (backoff plus honored Retry-After hints) across one
  // request must not exceed this; 0 disables the cap. Per-wait retryMaxWaitMs still applies.
  retryBudgetMs = Number.isFinite(Number(process.env.ROUTE_RETRY_BUDGET_MS))
    ? Math.min(600000, Math.max(0, Number(process.env.ROUTE_RETRY_BUDGET_MS))) : 60000,
  // Whole-request budget: queue wait, every external attempt and every retry wait together.
  // 0 (default) keeps today's per-stage limits only, so existing sessions are unchanged.
  // When enabled, an exhausted budget stops the request before another attempt or wait
  // starts; an answer already forwarded to the client is never replaced.
  requestBudgetMs = Number.isFinite(Number(process.env.ROUTE_REQUEST_BUDGET_MS))
    ? Math.min(1800000, Math.max(0, Number(process.env.ROUTE_REQUEST_BUDGET_MS))) : 0,
  metricsPath = process.env.ROUTE_METRICS_PATH,
  instanceId = process.env.ROUTE_INSTANCE_ID,
  instanceMetricsPath = process.env.ROUTE_INSTANCE_METRICS_PATH,
  usageEventsPath = process.env.ROUTE_USAGE_EVENTS_PATH,
  // Skill usage evidence: which installed skill a session actually read or invoked. Names
  // only - never a path, a prompt or an output - and bounded, because this rides the request.
  skillEventsPath = process.env.ROUTE_SKILL_EVENTS_PATH,
  streamPassthrough = process.env.ROUTE_STREAM_PASSTHROUGH, localStream = process.env.ROUTE_LOCAL_STREAM,
  // Idle, not total: a client may send for minutes as long as it keeps sending. 0 disables it.
  requestIdleTimeoutMs = Number.isFinite(Number(process.env.ROUTE_REQUEST_IDLE_TIMEOUT_MS))
    ? Number(process.env.ROUTE_REQUEST_IDLE_TIMEOUT_MS) : 30000,
  // Absolute cap on a request body upload. The idle timer bounds a stalled peer; this bounds
  // a peer that keeps trickling bytes and would otherwise pin a turn indefinitely. It stays
  // below the 120s handover cap so a trickling upload cannot cause a handover revert.
  requestTotalTimeoutMs = Number.isFinite(Number(process.env.ROUTE_REQUEST_TOTAL_TIMEOUT_MS))
    ? Number(process.env.ROUTE_REQUEST_TOTAL_TIMEOUT_MS) : 60000,
  // Bounded admission before any message body is buffered: the semaphore bounds concurrent
  // turns and the byte budget bounds their aggregate bodies.
  maxConcurrentRequests = Number.isFinite(Number(process.env.ROUTE_MAX_CONCURRENT_REQUESTS))
    ? Number(process.env.ROUTE_MAX_CONCURRENT_REQUESTS) : 32,
  maxInflightBytes = Number.isFinite(Number(process.env.ROUTE_MAX_INFLIGHT_BYTES))
    ? Number(process.env.ROUTE_MAX_INFLIGHT_BYTES) : 64 * 1024 * 1024,
  maxConnections = Number.isFinite(Number(process.env.ROUTE_MAX_CONNECTIONS))
    ? Number(process.env.ROUTE_MAX_CONNECTIONS) : 64,
  // A provider may ask for a long wait, but a CLI turn must not freeze for minutes: retries
  // wait at most this long and the full hint reaches the client as Retry-After instead.
  retryMaxWaitMs = Number.isFinite(Number(process.env.ROUTE_RETRY_MAX_WAIT_MS))
    ? Number(process.env.ROUTE_RETRY_MAX_WAIT_MS) : 10000,
  // Handover drain cap: the client must not outlive the proxy's drain, so any positive value
  // above 10 minutes is clamped and a missing/broken/zero/negative value keeps 120s.
  handoverTimeoutMs = process.env.ROUTE_HANDOVER_TIMEOUT_MS === undefined ? 120000
    : (() => { const value = Number(process.env.ROUTE_HANDOVER_TIMEOUT_MS);
      return Number.isFinite(value) && value > 0 ? Math.min(600000, value) : 120000; })(),
  // Local admission: how many local upstream turns run in parallel, how many may wait, and how
  // long a queued turn may wait. Agent Teams sends several teammates at once, so these are
  // env-tunable. Like the pre-existing ROUTE_LOCAL_QUEUE_WAIT_MS, a set-but-invalid value
  // fails startup loudly instead of silently changing admission behavior.
  localConcurrency = localAdmissionEnv('ROUTE_LOCAL_CONCURRENCY', 2, 1, 64),
  localQueueLimit = localAdmissionEnv('ROUTE_LOCAL_QUEUE_LIMIT', 8, 0, 256),
  localQueueWaitMs = localAdmissionEnv('ROUTE_LOCAL_QUEUE_WAIT_MS', 60000, 0, 600000),
  sharedAdmission = false,
  // Opt-in: peel the CLI's trailing token-count footer from system text before the external
  // request so the provider's prefix cache survives between turns. Documented in the README.
  stabilizePromptCache = process.env.ROUTE_STABILIZE_PROMPT_CACHE === undefined
    ? undefined : process.env.ROUTE_STABILIZE_PROMPT_CACHE === '1',
  openrouterPromptCache = process.env.ROUTE_OPENROUTER_PROMPT_CACHE === '1',
  localPromptCache = process.env.ROUTE_LOCAL_PROMPT_CACHE === '1',
  onHandover = null,
  // Optional second provider for ordinary sessions: a request whose model equals altAlias
  // goes to that provider instead of the session's primary one. Absent = single provider.
  altProvider = null, altModel, altUrl, altKey, altAllowRemote = false, altHttpUrl = '', altAlias, altReasoning = '',
  // Audit-safe OpenRouter reasoning knob: '' (unset) keeps the previous wire format; the
  // launcher forwards a validated value from OPENROUTER_REASONING only in ordinary mode.
  openrouterReasoning: openrouterReasoningOption = '' }) {
  if (!validUpstreamProvider(openrouterUpstreamProvider)) throw new Error('Invalid OpenRouter upstream provider');
  if (openrouterReasoningOption !== '' && openrouterReasoning(openrouterReasoningOption) === null)
    throw new Error('Invalid OpenRouter reasoning option');
  if (typeof localOnly !== 'boolean' || (localOnly && provider !== 'local')) throw new Error('Local-only mode requires local provider');
  if (typeof localCompat !== 'boolean' || (localCompat && (!localOnly || provider !== 'local')))
    throw new Error('Local compatibility requires Local-only mode');
  if (typeof openrouterCompat !== 'boolean' || (openrouterCompat && (provider !== 'openrouter' || localOnly || localCompat)))
    throw new Error('OpenRouter compatibility requires the OpenRouter provider');
  const noPlan = localOnly || openrouterCompat, compatProfile = localCompat || openrouterCompat;
  if (!nonce || (provider === 'openrouter' && !key)) throw new Error('Proxy credentials required');
  const nonceDigest = createHash('sha256').update(nonce).digest();
  const tokenMatches = value => typeof value === 'string' && timingSafeEqual(createHash('sha256').update(value).digest(), nonceDigest);
  if (!['openrouter', 'local', 'cli'].includes(provider)) throw new Error('Unsupported Sonnet provider');
  if (provider === 'cli' && (!['claude', 'codex', 'grok'].includes(cliKind) || localModel !== 'cli/' + cliKind || altProvider !== null)) throw new Error('Invalid CLI backend');
  if (provider === 'openrouter' && !validOpenRouterModel(openrouterModel))
    throw new Error('OpenRouter model required; no default model is selected');
  if (typeof localAllowRemote !== 'boolean') throw new Error('Remote Local setting must be boolean');
  if (localKey !== undefined && (typeof localKey !== 'string' || /[\x00-\x1f\x7f]/.test(localKey))) throw new Error('Invalid Local credential');
  const externalUrl = provider !== 'openrouter' ? localEndpoint(localUrl, provider === 'cli' ? false : localAllowRemote, provider === 'cli' ? '' : localHttpUrl) : 'https://openrouter.ai/api/v1/messages';
  if (provider !== 'openrouter' && (typeof localModel !== 'string' || !localModel.trim())) throw new Error('Local model required');
  // Dual provider is an ordinary-session feature only: local-only and compatibility modes
  // rewrite requests and disable Plan fallback, so a second provider there would bypass
  // those guarantees. The alias is the exact model id the CLI must send to select it.
  let altExternalUrl = null, altUpstreamProvider = '';
  if (altProvider !== null) {
    if (localOnly || localCompat || openrouterCompat) throw new Error('Alternate provider requires an ordinary session');
    // A second Local model shares the primary's provider name; anything else must differ.
    if (!['openrouter', 'local'].includes(altProvider) || (altProvider === provider && (provider !== 'local' || altModel === localModel)))
      throw new Error('Invalid alternate provider');
    if (typeof altAlias !== 'string' || !/^[A-Za-z0-9_-]{1,64}$/.test(altAlias)) throw new Error('Invalid alternate model alias');
    if (altAlias === openrouterModel || altAlias === localModel || isPro(altAlias) || isSonnet(altAlias))
      throw new Error('Alternate model alias collides with a routed model');
    if (typeof altAllowRemote !== 'boolean') throw new Error('Remote Local setting must be boolean');
    if (altProvider === 'openrouter') {
      if (!validOpenRouterModel(altModel) || typeof altKey !== 'string' || !/^sk-or-[A-Za-z0-9_-]+$/.test(altKey))
        throw new Error('Alternate OpenRouter configuration required');
      if (altReasoning !== '' && openrouterReasoning(altReasoning) === null)
        throw new Error('Invalid alternate OpenRouter reasoning option');
      altExternalUrl = 'https://openrouter.ai/api/v1/messages';
    } else {
      if (typeof altModel !== 'string' || !altModel.trim()) throw new Error('Alternate Local model required');
      if (altKey !== undefined && (typeof altKey !== 'string' || /[\x00-\x1f\x7f]/.test(altKey)))
        throw new Error('Invalid Local credential');
      altExternalUrl = localEndpoint(altUrl, altAllowRemote, altHttpUrl);
    }
  }
  if (!isSonnet(fallbackModel)) throw new Error('Fallback must be a native Sonnet model');
  for (const value of [retryDelayMs, cooldownMs, attemptTimeoutMs, localFirstByteTimeoutMs, planHeaderMs, planIdleMs, attemptCeilingMs, retryBudgetMs])
    if (!Number.isFinite(value) || value < 0) throw new Error('Invalid routing timeout');
  if (!Number.isFinite(requestIdleTimeoutMs) || requestIdleTimeoutMs < 0) throw new Error('Invalid request idle timeout');
  if (!Number.isFinite(retryMaxWaitMs) || retryMaxWaitMs < 0) throw new Error('Invalid retry wait');
  // Env values are clamped so a typo cannot disable the limiter or exhaust the host. The
  // upper bounds are deliberately generous: they are safety rails, not routing policy.
  const boundedLimit = (value, min, max, name) => {
    const number = Number(value);
    if (!Number.isFinite(number)) throw new Error(`Invalid ${name}`);
    return Math.min(Math.max(Math.trunc(number), min), max);
  };
  requestTotalTimeoutMs = boundedLimit(requestTotalTimeoutMs, 0, 10 * 60 * 1000, 'request total timeout');
  requestBudgetMs = boundedLimit(requestBudgetMs, 0, 30 * 60 * 1000, 'request budget');
  maxConcurrentRequests = boundedLimit(maxConcurrentRequests, 1, 64, 'request concurrency limit');
  maxInflightBytes = boundedLimit(maxInflightBytes, 1, 1024 * 1024 * 1024, 'in-flight byte limit');
  maxConnections = boundedLimit(maxConnections, 1, 1024, 'connection limit');
  if (!Number.isSafeInteger(localConcurrency) || localConcurrency < 1 || localConcurrency > 64 ||
      !Number.isSafeInteger(localQueueLimit) || localQueueLimit < 0 || localQueueLimit > 256 ||
      !Number.isFinite(localQueueWaitMs) || localQueueWaitMs < 0 || localQueueWaitMs > 600000)
    throw new Error('Invalid Local admission limits');
  // This bounds this proxy's contribution, not other users of the shared server.
  const localQueue = [];
  let localActive = 0, localQueueRejected = 0;
  const sharedState = { scope: 'host_endpoint', enabled: sharedAdmission && (provider === 'local' || altProvider === 'local'), active: 0, queued: 0,
    concurrency: localConcurrency, queueLimit: localQueueLimit };
  const sharedUrl = provider === 'local' ? externalUrl : altProvider === 'local' ? altExternalUrl : null;
  const sharedTimer = sharedAdmission && sharedUrl ? setInterval(async () => {
    try {
      const state = await sharedStatus({url:sharedUrl, concurrency:localConcurrency, queueLimit:localQueueLimit});
      Object.assign(sharedState, state, {endpoint:endpointKey(sharedUrl), stale:false, observedAt:new Date().toISOString()});
      scheduleMetricsFlush();
    } catch { sharedState.stale = true; }
  }, 2000) : null;
  sharedTimer?.unref();
  const localPermit = () => {
    localActive++;
    let released = false;
    return () => {
      if (released) return;
      released = true;
      localActive--;
      localQueue[0]?.(true);
    };
  };
  const acquireLocal = signal => {
    signal.throwIfAborted();
    if (localActive < localConcurrency) return Promise.resolve(localPermit());
    if (localQueue.length >= localQueueLimit || localQueueWaitMs === 0) {
      localQueueRejected++;
      return Promise.resolve(null);
    }
    return new Promise((resolve, reject) => {
      const finish = admitted => {
        clearTimeout(timer);
        signal.removeEventListener('abort', cancel);
        const index = localQueue.indexOf(finish);
        if (index < 0) return;
        localQueue.splice(index, 1);
        if (signal.aborted) return reject(new Error('Request aborted'));
        if (!admitted) localQueueRejected++;
        resolve(admitted ? localPermit() : null);
      };
      const cancel = () => finish(false);
      const timer = setTimeout(() => finish(false), localQueueWaitMs);
      localQueue.push(finish);
      signal.addEventListener('abort', cancel, { once: true });
    });
  };
  // Breaker state is per provider: one failing provider must not make the other look down.
  const newCircuit = () => ({ openUntil: 0, probing: false, generation: 0, lastFailure: 'upstream_error' });
  const circuits = { openrouter: newCircuit(), local: newCircuit(), localAlt: newCircuit(), cli: newCircuit() };
  // Local models the server answers only on chat/completions, learned from a 404 on Messages.
  const chatOnlyModels = new Set();
  // Local models seen to spend a tiny output budget without answering: later ones start larger.
  const reasoningModels = new Set();
  // Local models that answered an image with a refusal; later requests send a text note instead.
  const imageRefusingModels = new Set();
  const primaryCircuit = circuits[provider];
  let cliReportedModel = null, cliUsageMeasured = false;
  // Proxy-side in-flight requests, not the CLI process count. The bridge rejects
  // over-capacity requests immediately; it does not provide a waiting queue.
  const cliActivity = { active: 0, limit: 4, queued: 0, rejected: 0 };
  const cliFailures = { timeout: 0, status429: 0, status4xx: 0, status5xx: 0, validation: 0, connection: 0 };
  // The last rate-limit answer a provider gave; kept for exposure and the breaker decision.
  let lastRateLimit = null;
  // Breaker classification. Transport/timeout, 5xx and unusable 2xx answers mean the provider
  // itself is unhealthy; 401/402/403 are provider-wide configuration failures that keep their
  // existing cooldown; a 429 names its own wait. A request-level 4xx answer must never open the
  // breaker: the request was wrong, the provider was not.
  const failureClassOf = (status, timedOut) => {
    if (timedOut || !Number.isInteger(status)) return 'transient';
    if (status === 429) return 'rate_limit';
    if (status === 401 || status === 402 || status === 403) return 'provider';
    if (status >= 500 || status === 408) return 'transient';
    if (status >= 200 && status < 300) return 'transient';
    return 'request';
  };
  // Diagnostics are redacted once, at the sink: the configured credentials are the most
  // specific secrets and the generic rules catch any provider text that echoed a token.
  // The route token is a credential too, so a header echo cannot publish loopback access.
  const secrets = [nonce, key, localKey, altKey].filter(secret => typeof secret === 'string' && secret.length >= 4);
  const diagnostics = text => emitDiagnostic(text, secrets);
  // Counters stay in memory and are written to a small file at most once a second, so the
  // dashboard can read routing load without talking to this process.
  const metrics = { startedAt: Date.now(), requests: 0, ok: 0, failed: 0, streams: 0, attempts: 0,
    retries: 0, retryBudgetExceeded: 0, externalAttempts: 0, aborted: 0, bytesIn: 0, bytesOut: 0, circuitOpens: 0,
    routes: { external: 0, plan: 0 },
    reasons: {}, latency: { external: [], plan: [] }, ttfb: [], last: null };
  // Usage rows are tiny, contain no message content, and are buffered independently of
  // response delivery. Each instance has one writer and monotonically increasing IDs.
  const usageId = typeof instanceId === 'string' && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(instanceId) ? instanceId : null;
  const usageState = { enabled: Boolean(usageId && usageEventsPath), written: 0, dropped: 0, errors: 0 };
  let usageSeq = 0, usageQueue = [], usageWriting = false, usageScheduled = false, usageBatchSize = 0;
  const scheduleUsage = () => {
    if (!usageScheduled && !usageWriting && usageQueue.length) {
      usageScheduled = true;
      setImmediate(() => { usageScheduled = false; flushUsage(); });
    }
  };
  const flushUsage = () => {
    if (usageWriting || !usageQueue.length || !usageState.enabled) return;
    const batch = usageQueue.splice(0, 128);
    usageWriting = true;
    usageBatchSize = batch.length;
    appendFile(usageEventsPath, batch.join(''), { encoding: 'utf8', mode: 0o600 }, error => {
      usageWriting = false;
      usageBatchSize = 0;
      if (error) { usageState.errors++; usageState.dropped += batch.length; }
      else usageState.written += batch.length;
      scheduleMetricsFlush();
      scheduleUsage();
    });
  };
  const appendUsage = row => {
    if (!usageState.enabled) return;
    usageSeq++;
    if (usageQueue.length >= 1024) { usageState.dropped++; return; }
    usageQueue.push(JSON.stringify({ schema_version: 2, instance_id: usageId, event_seq: usageSeq, ...row }) + '\n');
    scheduleUsage();
  };
  // Skill evidence: a session that read a SKILL.md, or invoked the Skill tool, leaves that
  // name in the history it sends with its next request. The scan is bounded and records the
  // skill name only, so the evidence file cannot become a transcript.
  const skillState = { enabled: Boolean(usageId && skillEventsPath), written: 0, dropped: 0, errors: 0 };
  const SKILL_NAME = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/;
  const SKILL_EVENT_LIMIT = 8, SKILL_BLOCK_LIMIT = 4000;
  let skillSeq = 0, skillQueue = [], skillWriting = false, skillScheduled = false;
  const scheduleSkill = () => {
    if (!skillScheduled && !skillWriting && skillQueue.length) {
      skillScheduled = true;
      setImmediate(() => { skillScheduled = false; flushSkill(); });
    }
  };
  const flushSkill = () => {
    if (skillWriting || !skillQueue.length || !skillState.enabled) return;
    const batch = skillQueue.splice(0, 64);
    skillWriting = true;
    appendFile(skillEventsPath, batch.join(''), { encoding: 'utf8', mode: 0o600 }, error => {
      skillWriting = false;
      if (error) { skillState.errors++; skillState.dropped += batch.length; }
      else skillState.written += batch.length;
      scheduleSkill();
    });
  };
  const appendSkill = (name, via) => {
    if (!skillState.enabled) return;
    skillSeq++;
    if (skillQueue.length >= 256) { skillState.dropped++; return; }
    skillQueue.push(JSON.stringify({ schema_version: 1, instance_id: usageId, event_seq: skillSeq,
      at: new Date(now()).toISOString(), name, via }) + '\n');
    scheduleSkill();
  };
  // Only two call shapes are evidence: the Skill tool names a skill, and a Read whose file is
  // a SKILL.md names the folder that holds it. Any other tool call, and any other file, is not.
  const skillCall = block => {
    if (block?.type !== 'tool_use' || typeof block.name !== 'string') return null;
    const input = block.input;
    if (!input || typeof input !== 'object') return null;
    if (block.name === 'Skill') {
      const name = typeof input.skill === 'string' ? input.skill : input.name;
      return typeof name === 'string' && SKILL_NAME.test(name) ? { name, via: 'skill' } : null;
    }
    if (block.name === 'Read') {
      const target = typeof input.file_path === 'string' ? input.file_path : null;
      if (!target || !/(?:^|[\\/])SKILL\.md$/i.test(target)) return null;
      const parts = target.split(/[\\/]/).filter(Boolean);
      const folder = parts.length > 1 ? parts[parts.length - 2] : '';
      return SKILL_NAME.test(folder) ? { name: folder, via: 'read' } : null;
    }
    return null;
  };
  const recordSkillEvidence = body => {
    if (!skillState.enabled || !Array.isArray(body?.messages)) return;
    const seen = new Set();
    let blocks = 0;
    for (const message of body.messages) {
      if (!Array.isArray(message?.content)) continue;
      for (const block of message.content) {
        if (++blocks > SKILL_BLOCK_LIMIT) return;
        const found = skillCall(block);
        if (!found || seen.has(found.name)) continue;
        seen.add(found.name);
        appendSkill(found.name, found.via);
        if (seen.size >= SKILL_EVENT_LIMIT) return;
      }
    }
  };
  // Bounded lifetime aggregates for validated, usage-reporting external JSON responses.
  const modelPerformance = Object.fromEntries(['local', 'openrouter', 'cli'].map(name =>
    [name, { samples: 0, outputTokens: 0, elapsedMs: 0 }]));
  // Observed provider usage only; response count lets clients distinguish missing usage from zero.
  const tokenFlow = Object.fromEntries(['local', 'openrouter', 'cli'].map(name =>
    [name, { responses: 0, inputSamples: 0, inputTokens: 0, outputSamples: 0, outputTokens: 0 }]));
  // Only completed request aggregates, never content or individual request records.
  const monitoringHistory = new Map();
  const recentRequests = [];
  let sharedWaiting = 0;
  const currentMinute = () => Math.floor(now() / 60000);
  const pruneHistory = minute => {
    for (const key of monitoringHistory.keys()) {
      if (key < minute - 59 || key > minute) monitoringHistory.delete(key);
    }
  };
  const historySnapshot = () => {
    pruneHistory(currentMinute());
    return [...monitoringHistory.entries()].sort(([a], [b]) => a - b)
      .map(([minute, counts]) => ({ minute: new Date(minute * 60000).toISOString(), ...counts }));
  };
  const LATENCY_WINDOW = 512;
  // Inter-arrival gaps between upstream chunks (SSE frames), a direct stream cadence signal.
  const chunkCadence = [];
  const cliProcessTiming = [];
  const routingTiming = { queueWait: [], externalAttempt: [], externalHeaders: [], externalFirstBody: [],
    externalTimeout: [], retryWait: [], plan: [], total: [] };
  const timeoutKinds = { deadline: 0, ceiling: 0 };
  const timeoutStages = { headers: 0, body: 0, stream: 0 };
  const localAttemptBuckets = Object.fromEntries(
    ['small_solo', 'small_shared', 'medium_solo', 'medium_shared', 'large_solo', 'large_shared']
      .map(name => [name, { attempts: 0, timeouts: 0 }]));
  const planBlockers = Object.create(null);
  const planBlockerDetails = Object.create(null);
  const efficiency = { logical_messages: 0, upstream_calls: 0, repeat_calls: 0, measured_calls: 0,
    observed_input: 0, observed_output: 0, cache_read: 0, cache_write: 0, repeat_tokens: 0, repeated_tool_calls: 0, cache_breaks: 0, context_regressions: 0, first_call_success: 0, eligible_after_plan: 0, first_local_returns: 0, local_returns: 0, instance_followups: 0 };
  const pendingReturns = new Map();
  const laneObserver = createLaneObserver();
  let unknownPlan = false;
  let preferLocalJsonUntil = 0;
  const attemptCounts = { external: 0, plan: 0 };
  const recordTiming = (phase, elapsed) => {
    const samples = routingTiming[phase];
    samples.push(Math.max(0, elapsed));
    if (samples.length > LATENCY_WINDOW) samples.shift();
  };
  const latencySummary = values => {
    if (!values.length) return { count: 0, p50: null, p95: null, max: null };
    const sorted = [...values].sort((a, b) => a - b);
    const at = fraction => Number(sorted[Math.min(sorted.length - 1, Math.floor(sorted.length * fraction))].toFixed(2));
    return { count: sorted.length, p50: at(0.5), p95: at(0.95), max: at(1) };
  };
  const loopLagSummary = () => {
    if (!loopLag.count) return { samples: 0, p50Ms: null, p95Ms: null, maxMs: null };
    const ms = value => Number((value / 1e6).toFixed(2));
    return { samples: loopLag.count, p50Ms: ms(loopLag.percentile(50)),
      p95Ms: ms(loopLag.percentile(95)), maxMs: ms(loopLag.max) };
  };
  // Process health is measured, never inferred: RSS/heap and event-loop delay explain latency
  // that upstream timings cannot (e.g. a blocked event loop during body parsing or logging).
  const processSnapshot = () => {
    const memory = process.memoryUsage();
    return { pid: process.pid, rssBytes: memory.rss, heapUsedBytes: memory.heapUsed,
      heapTotalBytes: memory.heapTotal, eventLoopLagMs: loopLagSummary(),
      eventLoopSpikes: loopLagSpikes.slice() };
  };
  const publicMetricModel = value => validOpenRouterModel(value) &&
    !/^(?:sk-|xai-|bearer)/i.test(value) &&
    !/(?:^|\/)(?:gsk_[A-Za-z0-9_-]{20,}|AIza[A-Za-z0-9_-]{30,})(?:$|\/)/i.test(value) &&
    !/^[A-Za-z]:|:\/\/|\\/.test(value) &&
    ![nonce, key, localKey, altKey].some(secret => typeof secret === 'string' && secret.length > 0 && value.includes(secret)) ? value : null;
  const usageModel = value => {
    const safe = publicMetricModel(value);
    return safe && !/^(?:ghp_|github_pat_)/i.test(safe) ? safe : null;
  };
  const metricsSnapshot = () => ({
    configuration: {
      provider,
      model: provider === 'cli' ? cliReportedModel : publicMetricModel(provider === 'local' ? localModel : openrouterModel),
      modelRedacted: provider === 'cli' ? false : publicMetricModel(provider === 'local' ? localModel : openrouterModel) === null,
      ...(provider === 'cli' ? {cliKind, requestedModel: publicMetricModel(cliRequestedModel), usageMeasured: cliUsageMeasured} : {}),
      alternate: altExternalUrl === null ? null : {
        provider: altProvider, model: publicMetricModel(altModel), modelRedacted: publicMetricModel(altModel) === null,
      },
      planFallback: false,
    },
    startedAt: new Date(metrics.startedAt).toISOString(),
    ...(usageId ? { instanceId: usageId, usageRecording: { ...usageState, enqueued: usageSeq,
      pending: usageQueue.length + usageBatchSize } } : {}),
    uptimeMs: Date.now() - metrics.startedAt,
    process: processSnapshot(),
    routeLog: routeMirror ? routeMirror.stats() : { enabled: false },
    blocking: blockingSummary(), gc: gcSummary(),
    requests: metrics.requests, ok: metrics.ok, failed: metrics.failed,
    // Accepted message requests (including body upload), excluding diagnostics/metrics.
    inflightRequests: inflight,
    requestAdmission: { active: requestActive, max: maxConcurrentRequests, inflightBytes,
      maxInflightBytes, rejected: requestAdmissionRejected,
      rejectedConcurrency: requestAdmissionRejectedConcurrency,
      rejectedBytes: requestAdmissionRejectedBytes },
    streams: metrics.streams, attempts: metrics.attempts, retries: metrics.retries,
    retryBudgetExceeded: metrics.retryBudgetExceeded,
    routes: { ...metrics.routes }, externalAttempts: metrics.externalAttempts, aborted: metrics.aborted,
    reasons: { ...metrics.reasons },
    bytesIn: metrics.bytesIn, bytesOut: metrics.bytesOut, circuitOpens: metrics.circuitOpens,
    latencyMs: { external: latencySummary(metrics.latency.external), plan: latencySummary(metrics.latency.plan),
      ttfb: latencySummary(metrics.ttfb), chunkCadenceMs: latencySummary(chunkCadence) },
    // Independent phase distributions, not additive percentiles. Total excludes inbound body parsing.
    routingTimingMs: Object.fromEntries(Object.entries(routingTiming).map(([name, values]) => [name, latencySummary(values)])),
    externalTimeouts: { kinds: { ...timeoutKinds }, stages: { ...timeoutStages },
      localAttempts: Object.fromEntries(Object.entries(localAttemptBuckets).map(([name, row]) => [name, { ...row }])) },
    attemptCounts: { ...attemptCounts }, efficiency: { ...efficiency }, planBlockers: { ...planBlockers }, planBlockerDetails: { ...planBlockerDetails }, proxyBuild: { version: releaseVersion, hash: codeHash },
    ...(provider === 'cli' ? { cliActivity: { ...cliActivity }, cliFailures: { ...cliFailures },
      cliUsage: { ...tokenFlow.cli }, cliProcessMs: latencySummary(cliProcessTiming) } : {}),
    modelPerformance: Object.fromEntries(Object.entries(modelPerformance).map(([name, value]) => [name, { ...value }])),
    tokenFlow: Object.fromEntries(Object.entries(tokenFlow).map(([name, value]) => [name, { ...value }])),
    monitoringHistory: historySnapshot(),
    localAdmission: { active: localActive, queued: localQueue.length + sharedWaiting, rejected: localQueueRejected,
      scope: 'session', concurrency: localConcurrency, queueLimit: localQueueLimit, queueWaitMs: localQueueWaitMs },
    sharedAdmission: { ...sharedState },
    recentRequests: recentRequests.slice(),
    last: metrics.last,
    rateLimit: lastRateLimit ? { ...lastRateLimit } : null,
  });
  let flushTimer = null, lastFlushAt = 0, metricsDirty = false, flushInFlight = false, flushSeq = 0;
  // A closed proxy writes nothing more: a request that finishes after close would otherwise
  // schedule a flush whose write recreates the snapshot file (or its temp) after the caller
  // already removed the directory.
  let closed = false;
  // Persisted metrics are a convenience snapshot, so periodic flushes use async I/O: a
  // writeFileSync + renameSync every second would block request handling for no benefit.
  const writeSnapshot = (path, payload, sync, seq) => {
    // Unique temp names prevent different sessions from racing on a shared legacy path.
    const temporary = `${path}.${process.pid}.${randomBytes(4).toString('hex')}.tmp`;
    if (sync) {
      try { writeFileSync(temporary, payload, { mode: 0o600 }); renameSync(temporary, path); }
      catch { try { unlinkSync(temporary); } catch {} }
      return Promise.resolve();
    }
    return new Promise(resolve => {
      writeFile(temporary, payload, { mode: 0o600 }, error => {
        if (error) return unlink(temporary, () => resolve());
        // A newer snapshot replaced this one while writing; discarding prevents stale data
        // from landing after a fresh flush (for example during server close).
        if (seq !== flushSeq) return unlink(temporary, () => resolve());
        rename(temporary, path, renameError => {
          if (renameError) unlink(temporary, () => resolve()); else resolve();
        });
      });
    });
  };
  const flushMetrics = (sync = false) => {
    flushTimer = null;
    if (closed && !sync) return;
    lastFlushAt = Date.now();
    if (!metricsDirty || (!metricsPath && !instanceMetricsPath)) return;
    if (!sync && flushInFlight) return;
    metricsDirty = false;
    // The minute history is live-session only; keep disk snapshots compact.
    const { monitoringHistory: _liveHistory, tokenFlow: _liveTokenFlow, ...persisted } =
      timeSync('metrics_serialize', () => metricsSnapshot());
    const payload = timeSync('metrics_json', () => JSON.stringify(persisted));
    const seq = ++flushSeq;
    const paths = [metricsPath, instanceMetricsPath].filter(Boolean);
    if (sync) {
      for (const path of paths) writeSnapshot(path, payload, true, seq);
      return;
    }
    flushInFlight = true;
    Promise.all(paths.map(path => writeSnapshot(path, payload, false, seq))).finally(() => {
      flushInFlight = false;
      if (metricsDirty) scheduleMetricsFlush();
    });
  };
  const scheduleMetricsFlush = () => {
    metricsDirty = true;
    if (closed || (!metricsPath && !instanceMetricsPath) || flushTimer) return;
    flushTimer = setTimeout(flushMetrics, Math.max(0, 1000 - (Date.now() - lastFlushAt)));
    flushTimer.unref?.();
  };
  const flushOnExit = () => flushMetrics(true);
  if (metricsPath || instanceMetricsPath) process.once('exit', flushOnExit);
  let inflight = 0;
  // Admission is claimed before a message body is buffered: the semaphore bounds turns that
  // are concurrently parsing/routing, and the byte budget bounds their combined bodies.
  let requestActive = 0, inflightBytes = 0, requestAdmissionRejected = 0;
  let requestAdmissionRejectedConcurrency = 0, requestAdmissionRejectedBytes = 0;
  const acquireRequestAdmission = () => {
    if (requestActive >= maxConcurrentRequests) {
      requestAdmissionRejected += 1;
      requestAdmissionRejectedConcurrency += 1;
      return null;
    }
    requestActive += 1;
    let bytes = 0, released = false;
    return {
      wouldExceed: amount => inflightBytes + amount > maxInflightBytes,
      reserve: amount => {
        if (inflightBytes + amount > maxInflightBytes) return false;
        bytes += amount;
        inflightBytes += amount;
        return true;
      },
      release: () => {
        if (released) return;
        released = true;
        requestActive -= 1;
        inflightBytes -= bytes;
        if (inflightBytes < 0) inflightBytes = 0;
      },
    };
  };
  let drainState = 'serving'; // 'serving' → 'draining' → 'closed', or back to 'serving' on a revert
  let handoverRun = null;
  // Drain in-flight turns, then close the listener so a fresh proxy can bind the same
  // port. If the cap expires with turns still active, revert instead of cutting them:
  // resuming service costs the operator a retry, while killing the process would drop
  // every CLI mid-turn and leave nothing listening until a replacement starts.
  const runHandover = async () => {
    if (drainState === 'closed') {
      return { status: 503, report: { type: 'error', error: { type: 'api_error', message: 'Proxy is handing over' } } };
    }
    drainState = 'draining';
    const started = Date.now();
    const deadline = started + handoverTimeoutMs;
    while (inflight > 0 && Date.now() < deadline) await new Promise(resolve => setTimeout(resolve, 50));
    if (inflight > 0) {
      drainState = 'serving';
      return { status: 409, report: { drained: false, reverted: true, inflight,
                                      waitedMs: Date.now() - started, forced: false,
                                      reason: 'drain_timeout' } };
    }
    // server.close() on Windows tears down sockets that are still streaming, which would
    // truncate a reply the client is reading right now; draining first prevents that.
    drainState = 'closed';
    server.close();
    const report = { drained: true, inflight: 0, waitedMs: Date.now() - started, forced: false };
    // The exit side effect belongs to the drain, not to a caller: concurrent POSTs join
    // one run and must not stack exit timers or callbacks.
    if (typeof onHandover === 'function') {
      onHandover();
      return { status: 200, report };
    }
    // Report first, leave second: a launcher that reads the 200 must not see a reset because
    // the process exited before its body was on the wire. The caller invokes `reported()`
    // once the handover response has flushed; the linger bounds a write that never does.
    let exited = false, reportFlushed = false;
    const exitLater = () => {
      if (exited) return;
      exited = true;
      setTimeout(() => process.exit(0), 50);
    };
    const linger = setTimeout(() => { if (!reportFlushed) exitLater(); }, 250);
    linger.unref?.();
    return { status: 200, report,
      reported: () => {
        if (reportFlushed) return;
        reportFlushed = true;
        clearTimeout(linger);
        exitLater();
      } };
  };
  const server = http.createServer(async (req, res) => {
    let releaseAdmission = null;
    const reject = (status, message, headers, errorType) => {
      // Every reject path returns the admission permit, including a body-budget rejection.
      releaseAdmission?.();
      if (res.destroyed) return;
      if (res.headersSent) return res.destroy();
      res.writeHead(status, { ...SECURITY_HEADERS, 'content-type': 'application/json', ...headers });
      // Keep Anthropic's error vocabulary: a rate limit is not a generic API failure.
      const type = errorType || (status === 429 ? 'rate_limit_error' : status === 529 ? 'overloaded_error' : 'api_error');
      // A message assembled from upstream text passes the same redaction as the logs.
      res.end(JSON.stringify({ type: 'error', error: { type, message: redactDiagnostic(String(message), secrets) } }));
    };
    if (!tokenMatches(req.headers['x-local-route-token'])) return reject(403, 'Local authorization required');
    if (req.method === 'HEAD' && req.url === '/api/hello') { res.writeHead(200, SECURITY_HEADERS); res.end(); return; }
    if (req.method === 'POST' && req.url === '/api/handover') {
      // Older launchers do not preserve isolated-session flags. Never let them replace
      // a no-Plan proxy with an ordinary proxy that could route to Plan.
      if (noPlan) return reject(409, 'Isolated session cannot be taken over; restart the session');
      // One drain run serves every concurrent request: a duplicate POST joins the same
      // wait instead of starting a second countdown. A run that hit the cap reverts, so
      // the next POST may try again while the proxy keeps serving.
      if (!handoverRun) handoverRun = runHandover();
      const outcome = await handoverRun.finally(() => { handoverRun = null; });
      if (res.destroyed) return;
      res.writeHead(outcome.status, { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' });
      res.end(JSON.stringify(outcome.report));
      if (outcome.reported) {
        // Exit only once this very response (or its socket) has flushed; the drain keeps its
        // own bounded linger, so a write that never completes still cannot pin the process.
        const reported = () => {
          res.off('finish', reported);
          res.off('close', reported);
          outcome.reported();
        };
        res.once('finish', reported);
        res.once('close', reported);
        if (res.writableFinished || res.destroyed) reported();
      }
      return;
    }
    if (drainState !== 'serving') {
      // Tell the client to retry shortly: the replacement proxy is binding the same port,
      // or a drain is still waiting for an active turn to finish.
      res.writeHead(503, { 'content-type': 'application/json', 'retry-after': '1', 'cache-control': 'no-store' });
      return res.end(JSON.stringify({ type: 'error', error: { type: 'api_error', message: 'Proxy is handing over' } }));
    }
    if (req.method === 'GET' && /^\/api\/metrics(?:\?.*)?$/.test(req.url)) {
      // A ?fields=a,b filter shrinks the payload to the requested top-level keys; unknown keys
      // are dropped, and no filter means the full snapshot.
      let filtered = metricsSnapshot();
      const fields = new URL(req.url, 'http://proxy').searchParams.get('fields');
      if (fields) {
        const keys = fields.split(',').map(name => name.trim()).filter(Boolean);
        filtered = Object.fromEntries(keys
          .filter(name => Object.prototype.hasOwnProperty.call(filtered, name))
          .map(name => [name, filtered[name]]));
      }
      res.writeHead(200, { ...SECURITY_HEADERS, 'content-type': 'application/json; charset=utf-8' });
      res.end(JSON.stringify(filtered));
      return;
    }
    if (req.method !== 'POST' || !/^\/v1\/messages(?:\/count_tokens)?(?:\?beta=true)?$/.test(req.url)) return reject(403, 'Endpoint blocked');
    // Claim admission before a single body byte is buffered. Diagnostics and handover above
    // stay outside the limiter so a full route cannot hide the proxy's own health endpoints.
    const admission = acquireRequestAdmission();
    if (!admission) {
      return reject(429, '[route_busy] Proxy request concurrency limit reached. Retry shortly.', { 'retry-after': '1' });
    }
    releaseAdmission = admission.release;
    const countTokens = req.url.startsWith('/v1/messages/count_tokens');
    const bodyCap = countTokens ? COUNT_TOKENS_MAX_RESPONSE : MAX_RESPONSE;
    const client = new AbortController();
    let budgetTimer;
    let recordRequest = () => {}, responseFailed = false, planNonStream = false;
    // A request owns one inflight slot until it is released. An early rejection (bad JSON,
    // oversized body) never reaches recordRequest, and a client that vanishes mid-body never
    // finishes its response, so release on 'close' too: a leaked slot makes every later
    // handover wait out its cap and revert instead of draining.
    let ownsTurn = false, released = false;
    const releaseTurn = () => {
      if (!ownsTurn || released) return;
      released = true;
      if (inflight > 0) inflight -= 1;
    };
    res.on('close', () => {
      releaseAdmission?.();
      if (!res.writableFinished) {
        recordRequest(true);
        client.abort('client_close');
      }
      releaseTurn();
    });
    req.on('aborted', () => client.abort('client_close'));
    // A failed external attempt can still decide the client-facing result: if the route
    // downstream fails too, the provider's own status and wait are more useful than a 502.
    let failureStatus = null, retryAfterHintMs = null, cliBackendError = null;
    inflight += 1;
    ownsTurn = true;
    // A short correlation id ties every diagnostic line of this turn together. It is an
    // additive correlation key, not request data, so logs stay parseable and greppable.
    const traceId = randomBytes(4).toString('hex');
    const logEvent = fields => diagnostics(JSON.stringify({ traceId,
      ...(routeInstanceId ? { instanceId: routeInstanceId } : {}), ...fields }));
    try {
      const chunks = [];
      let size = 0;
      // A client that stalls mid-body must not hold its turn: Node's default requestTimeout
      // (300s) is longer than the handover cap, so a drain could never finish. The idle timer
      // is re-armed per chunk, so a slow but live upload is never cut short.
      let idleTimer = null, totalTimer = null, bodyTimedOut = false;
      const clearIdle = () => { if (idleTimer) { clearTimeout(idleTimer); idleTimer = null; } };
      const clearTotal = () => { if (totalTimer) { clearTimeout(totalTimer); totalTimer = null; } };
      const armIdle = () => {
        if (!requestIdleTimeoutMs) return;
        clearTimeout(idleTimer);
        idleTimer = setTimeout(() => {
          idleTimer = null;
          clearTotal();
          bodyTimedOut = true;
          // A self-timeout is not peer interference, so it gets its own event and is
          // counted as an aborted request instead of vanishing with the socket.
          metrics.aborted += 1;
          metrics.failed += 1;
          scheduleMetricsFlush();
          logEvent({ event: 'client_body_timeout', provider, idle_ms: requestIdleTimeoutMs });
          client.abort('client_body_timeout');
          req.destroy();
        }, requestIdleTimeoutMs);
        idleTimer.unref?.();
      };
      // The idle timer alone lets a peer trickle one byte before every deadline and pin the
      // turn forever. This absolute deadline bounds the whole upload regardless of progress.
      const armTotal = () => {
        if (!requestTotalTimeoutMs) return;
        totalTimer = setTimeout(() => {
          totalTimer = null;
          clearIdle();
          bodyTimedOut = true;
          metrics.aborted += 1;
          metrics.failed += 1;
          scheduleMetricsFlush();
          logEvent({ event: 'client_body_total_timeout', provider, total_ms: requestTotalTimeoutMs });
          client.abort('client_body_total_timeout');
          req.destroy();
        }, requestTotalTimeoutMs);
        totalTimer.unref?.();
      };
      armIdle();
      armTotal();
      try {
        const declaredLength = Number(req.headers['content-length']);
        // Reject an oversized declaration before reading a byte; the per-chunk checks below
        // remain the authority for chunked bodies and for a lying Content-Length.
        if (Number.isFinite(declaredLength) && declaredLength > bodyCap) return reject(413, 'Request too large');
        if (Number.isFinite(declaredLength) && declaredLength > 0 && admission.wouldExceed(declaredLength)) {
          requestAdmissionRejected += 1;
          requestAdmissionRejectedBytes += 1;
          return reject(503, '[inflight_budget] Proxy in-flight request byte budget is exhausted. Retry shortly.',
            { 'retry-after': '1' });
        }
        for await (const chunk of req) {
          armIdle();
          size += chunk.length;
          if (size > bodyCap) return reject(413, 'Request too large');
          if (!admission.reserve(chunk.length)) {
            requestAdmissionRejected += 1;
            requestAdmissionRejectedBytes += 1;
            return reject(503, '[inflight_budget] Proxy in-flight request byte budget is exhausted. Retry shortly.',
              { 'retry-after': '1' });
          }
          chunks.push(chunk);
        }
      } finally {
        clearIdle();
        clearTotal();
      }
      // A destroyed request may still end the iterator cleanly; never route a partial body.
      if (bodyTimedOut) return;
      const raw = chunks.length === 1 ? chunks[0] : Buffer.concat(chunks);
      let body;
      try { body = timeSync('body_parse', () => JSON.parse(raw.toString('utf8'))); } catch { return reject(400, 'Invalid JSON'); }
      if (!body || typeof body !== 'object' || Array.isArray(body)) return reject(403, 'Unsupported request fields');
      recordSkillEvidence(body);
      const model = body.model;
      // Opt-in correlation aid only: this does not identify or reroute a classifier.
      // No request content, tool names, headers, or client identifiers are recorded.
      if (process.env.ROUTE_AUTO_DIAGNOSTICS === '1') {
        logEvent({ event: 'auto_request_diagnostic', at: new Date().toISOString(),
          family: modelFamily(model), stream: body.stream === true,
          max_tokens: Number.isSafeInteger(body.max_tokens) && body.max_tokens > 0 && body.max_tokens <= 10000000 ? body.max_tokens : null,
          message_count: Math.min(Array.isArray(body.messages) ? body.messages.length : 0, 65535),
          tool_count: Math.min(Array.isArray(body.tools) ? body.tools.length : 0, 65535) });
      }
      // Only sessions with a route log record the shape; it is a measurement, not routing input.
      if (routeLogPath) {
        try {
          logEvent({ event: 'request_shape', family: modelFamily(model), tools: Array.isArray(body.tools) && body.tools.length > 0,
            ...requestShape(body), stream: body.stream === true });
        } catch {}
      }
      // Everything from here to the response is a routed request; count it once.
      const startedAt = performance.now();
      // Whole-request budget (0 = off). It bounds queue wait plus every attempt and retry
      // wait together. A committed stream reports expiry in-band.
      const budgetDeadline = requestBudgetMs > 0 ? startedAt + requestBudgetMs : null;
      const expireBudget = () => {
        if (client.signal.aborted) return;
        logEvent({ event: 'request_budget_exhausted' });
        client.abort('request_budget');
      };
      const checkBudget = () => {
        if (budgetDeadline !== null && performance.now() >= budgetDeadline) expireBudget();
        client.signal.throwIfAborted();
      };
      if (budgetDeadline !== null) budgetTimer = setTimeout(expireBudget, requestBudgetMs);
      let firstByteMs = null;
      const noteFirstByte = () => { if (firstByteMs === null) firstByteMs = performance.now() - startedAt; };
      metrics.requests += 1;
      metrics.bytesIn += raw.length;
      if (body.stream === true) metrics.streams += 1;
      // Which provider this request is aimed at; the alias check below may switch it.
      let circuitState = primaryCircuit;
      const originalWrite = res.write.bind(res), originalEnd = res.end.bind(res);
      res.write = chunk => {
        if (chunk) metrics.bytesOut += Buffer.byteLength(chunk);
        return originalWrite(chunk);
      };
      res.end = (chunk, encoding, callback) => {
        if (chunk) metrics.bytesOut += Buffer.byteLength(chunk);
        return originalEnd(chunk, encoding, callback);
      };
      let localRoutePendingLog = false;
      let routeKind = null, routeReason = null, fallbackFailure = null, recorded = false, performanceSample = null;
      const sessionHeader = req.headers['x-claude-code-session-id'];
      const conversationKey = typeof sessionHeader === 'string' &&
        /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(sessionHeader) ? sessionHeader.toLowerCase() : null;
      let returnCandidate, firstLocalAttempt = false;
      let callNumber = 0;
      function beginCall(name) {
        if (countTokens) return;
        if (++callNumber > 1) efficiency.repeat_calls++;
        efficiency.upstream_calls++;
        if (routeLogPath) logEvent({ event: 'inference_attempt', provider: name, attempt: callNumber });
      }
      function recordCallUsage(name, usage) {
        if (countTokens) return;
        const fields = safeResponseUsage(usage);
        if (!Object.keys(fields).length) return;
        efficiency.measured_calls++;
        efficiency.observed_input += fields.input_tokens || 0;
        efficiency.observed_output += fields.output_tokens || 0;
        efficiency.cache_read += fields.cache_read_input_tokens || 0;
        efficiency.cache_write += fields.cache_creation_input_tokens || 0;
        if (callNumber > 1) efficiency.repeat_tokens += Object.values(fields).reduce((a,b) => a+b, 0);
        if (routeLogPath) logEvent({ event: 'inference_usage', provider: name, attempt: callNumber, usage: fields });
      }
      let usageProvider = 'unknown', usageRequestedModel = null, usageReportedModel = null;
      const openPhases = new Set();
      const phaseMs = {};
      const startPhase = phase => {
        const start = performance.now();
        const finish = (end = performance.now()) => {
          if (!openPhases.delete(finish)) return;
          recordTiming(phase, end - start);
          phaseMs[phase] = Number(((phaseMs[phase] || 0) + end - start).toFixed(2));
        };
        openPhases.add(finish);
        return finish;
      };
      const noteRoute = (kind, reason) => {
        if (routeKind) return;
        routeKind = kind;
        routeReason = reason;
        metrics.routes[kind] += 1;
        metrics.reasons[reason] = (metrics.reasons[reason] || 0) + 1;
      };
      recordRequest = aborted => {
        if (recorded) return;
        if (localRoutePendingLog) logEvent({event:'route_selected',provider:'local',reason:'replacement'});
        recorded = true;
        releaseTurn();
        const completedAt = performance.now();
        // finish/close can run before an attempt's finally, especially on client cancellation.
        // Close active timers now; later finally calls become no-ops.
        for (const finish of openPhases) finish(completedAt);
        recordTiming('total', completedAt - startedAt);
        const elapsed = Number((completedAt - startedAt).toFixed(2));
        if (aborted) { metrics.aborted += 1; metrics.failed += 1; }
        else if (!responseFailed && res.statusCode < 400) metrics.ok += 1;
        else metrics.failed += 1;
        const minute = currentMinute();
        pruneHistory(minute);
        let history = monitoringHistory.get(minute);
        if (!history) {
          history = { completed: 0, ok: 0, failed: 0, aborted: 0, external: 0, plan: 0,
            latencyMsSum: 0, tokenSamples: 0, outputTokens: 0, tokenElapsedMs: 0,
            cliExternalSuccess: 0, cliInputSamples: 0, cliOutputSamples: 0, cliInputTokens: 0, cliOutputTokens: 0 };
          monitoringHistory.set(minute, history);
        }
        history.completed += 1;
        if (aborted) history.aborted += 1;
        else if (!responseFailed && res.statusCode < 400) history.ok += 1;
        else history.failed += 1;
        if (routeKind) history[routeKind] += 1;
        history.latencyMsSum += elapsed;
        if (!aborted && !responseFailed && res.statusCode < 400 && routeKind === 'external' && performanceSample) {
          const flow = tokenFlow[performanceSample.provider];
          flow.responses += 1;
          if (performanceSample.inputTokens !== null) {
            flow.inputSamples += 1;
            flow.inputTokens += performanceSample.inputTokens;
          }
          if (performanceSample.outputTokens !== null) {
            flow.outputSamples += 1;
            flow.outputTokens += performanceSample.outputTokens;
          }
          if (performanceSample.provider === 'cli') {
            if (performanceSample.cliProcessMs !== null) {
              cliProcessTiming.push(performanceSample.cliProcessMs);
              if (cliProcessTiming.length > LATENCY_WINDOW) cliProcessTiming.shift();
            }
            history.cliExternalSuccess += 1;
            if (performanceSample.inputTokens !== null) {
              history.cliInputSamples += 1;
              history.cliInputTokens += performanceSample.inputTokens;
            }
            if (performanceSample.outputTokens !== null) {
              history.cliOutputSamples += 1;
              history.cliOutputTokens += performanceSample.outputTokens;
            }
          }
        }
        if (!aborted && !responseFailed && res.statusCode < 400 && routeKind === 'external' &&
            performanceSample && performanceSample.outputTokens !== null && elapsed > 0) {
          const aggregate = modelPerformance[performanceSample.provider];
          aggregate.samples += 1;
          aggregate.outputTokens += performanceSample.outputTokens;
          aggregate.elapsedMs += elapsed;
          history.tokenSamples += 1;
          history.outputTokens += performanceSample.outputTokens;
          history.tokenElapsedMs += elapsed;
        }
        if (routeKind && !localRoutePendingLog) {
          const bucket = metrics.latency[routeKind];
          bucket.push(elapsed);
          if (bucket.length > LATENCY_WINDOW) bucket.shift();
        }
        if (firstByteMs !== null) {
          metrics.ttfb.push(Number(firstByteMs.toFixed(2)));
          if (metrics.ttfb.length > LATENCY_WINDOW) metrics.ttfb.shift();
        }
        metrics.last = { ts: new Date().toISOString(), traceId, route: routeKind || 'none', reason: routeReason,
          status: aborted ? 499 : res.statusCode, ms: elapsed,
          outcome: aborted ? 'aborted' : responseFailed || res.statusCode >= 400 ? 'failed' : 'ok',
          // Exposed so a rate-limit answer stays visible to the dashboard (and to the circuit
          // work that will consume it); null means no usable Retry-After was seen.
          retryAfterMs: retryAfterHintMs, fallbackFailure };
        if (aborted || responseFailed || res.statusCode >= 400 || elapsed >= 5000) {
          const observation = { ...metrics.last, instanceId: routeInstanceId || null,
            phasesMs: { ...phaseMs, total: elapsed } };
          recentRequests.push(observation);
          if (recentRequests.length > 20) recentRequests.shift();
          logEvent({ event: 'request_completed', ...observation });
        }
        // Count logical messages only; token counting is a different API operation.
        if (!req.url.startsWith('/v1/messages/count_tokens')) {
          efficiency.logical_messages++;
          if (!aborted && !responseFailed && res.statusCode < 400) {
            if (callNumber === 1) efficiency.first_call_success++;
            if (routeKind === 'plan') {
              if (!conversationKey) unknownPlan = true;
              else {
                pendingReturns.delete(conversationKey);
                pendingReturns.set(conversationKey, { attempted: false, completed: false });
                if (pendingReturns.size > 1024) pendingReturns.delete(pendingReturns.keys().next().value);
              }
            }
            if (returnCandidate && routeKind === 'external' && usageProvider === 'local') {
              if (firstLocalAttempt) efficiency.first_local_returns++;
              if (!returnCandidate.completed) {
                returnCandidate.completed = true;
                efficiency.local_returns++;
                if (pendingReturns.get(conversationKey) === returnCandidate) pendingReturns.delete(conversationKey);
              }
            }
          }
          const ok = !aborted && !responseFailed && res.statusCode < 400;
          const validTokens = n => validUsageCount(n) ? n : null;
          const inputTokens = ok && routeKind === 'external' ? validTokens(performanceSample?.inputTokens) : null;
          const outputTokens = ok && routeKind === 'external' ? validTokens(performanceSample?.outputTokens) : null;
          const measured = inputTokens !== null || outputTokens !== null;
          // Prompt-cache accounting: these decide whether prefix-cache work pays off, so
          // they ride along only when this response actually reported them (schema v3).
          const cacheRead = ok && routeKind === 'external' ? validTokens(performanceSample?.cacheReadTokens) : null;
          const cacheWrite = ok && routeKind === 'external' ? validTokens(performanceSample?.cacheCreationTokens) : null;
          const measuredCache = cacheRead !== null || cacheWrite !== null;
          appendUsage({ timestamp: new Date().toISOString(), provider: usageProvider,
            requested_model: usageModel(usageRequestedModel),
            reported_model: ok ? usageModel(usageReportedModel) : null,
            usage_measured: Boolean(measured),
            input_tokens: inputTokens,
            output_tokens: outputTokens,
            ...(measuredCache || measured ? { cache_read_tokens: cacheRead, cache_creation_tokens: cacheWrite } : {}),
            status: aborted ? 'aborted' : ok ? 'ok' : 'failed', elapsed_ms: elapsed });
        }
        scheduleMetricsFlush();
      };
      res.on('finish', () => { releaseAdmission?.(); recordRequest(false); });
      const compatAlias = compatProfile && ['sonnet', 'opus', 'haiku', 'fable'].includes(model);
      const configuredAlias = provider === 'openrouter' && model === openrouterModel;
      const altRequested = altExternalUrl !== null && model === altAlias;
      // A model id is forwarded upstream and written to the route log; an unbounded one
      // would cost a megabyte per request in the body, the log line and the metrics sample.
      if (typeof model === 'string' && model.length > 256) return reject(400, 'Model id too long');
      if (!compatAlias && !configuredAlias && !altRequested && !isPro(model) && !isSonnet(model) && model !== DEEPSEEK) return reject(403, 'Model blocked');
      const oauthOK = /^Bearer\s+sk-ant-oat/.test(req.headers.authorization || '') && !req.headers['x-api-key'] &&
        (req.headers['anthropic-beta'] || '').includes('oauth-');
      let planBlocker = null, blockerDetail = null, contextOverflow = null, rejectionKind = null;
      const sendPro = async (reason = 'native_feature', detail) => {
        const selectedProvider = altRequested ? altProvider : provider;
        const providerFailureOnly = !noPlan && reason !== 'native_feature';
        let overflowType;
        const errorPrefix = selectedProvider;
        const label = { local: 'Local', openrouter: 'OpenRouter', cli: 'CLI' }[selectedProvider];
        const betas = detail === 'unsupported_beta' ? unsupportedBetas(req.headers['anthropic-beta'], compatProfile) : [];
        const betaFeatures = betas.slice(0, 16).map(value =>
          /^[a-z][a-z0-9-]{0,63}-20\d{2}-[01]\d-[0-3]\d$/.test(value) &&
          !/(?:^|-)(?:sk|key|token|secret|password|bearer)(?:-|$)/.test(value) ? value : '[redacted]');
        if (noPlan || providerFailureOnly) {
          if (reason === 'local_busy') {
            logEvent({ event: 'local_mode_rejected', provider: 'local', reason, code: 'local_busy' });
            return reject(503, '[local_busy] Local request queue is full or its wait expired. Retry shortly. Plan fallback disabled.',
              { 'retry-after': '1' });
          }
          let message = `${label}-only mode cannot route this request; Plan fallback disabled`;
          let code, retryAfterSeconds, previousErrorCode;
          if (reason === 'fallback' || reason === 'circuit_open') {
            const remaining = Math.max(0, Math.ceil((circuitState.openUntil - now()) / 1000));
            const recoveryInProgress = reason === 'circuit_open' && circuitState.probing && remaining === 0;
            const descriptions = {
              timeout: [`${errorPrefix}_timeout`, `${label} request timed out.`],
              authentication_failed: [`${errorPrefix}_authentication_failed`, `${label} server authentication failed. Check the ${label} API key and access permissions; restart the ${label} session after changing credentials.`],
              payment_required: [`${errorPrefix}_payment_required`, `${label} server rejected the request for billing or credit reasons. Check the ${label} account balance and limits; restart the ${label} session after changing them.`],
              invalid_request: [`${errorPrefix}_invalid_request`, selectedProvider === 'cli'
                ? 'CLI bridge returned HTTP 400; see any diagnostic code for the reported stage.'
                : `${label} server rejected the request.`],
              context_limit: [`${errorPrefix}_context_limit`, `${label} context limit exceeded. Reduce the output token budget or conversation size; tool definitions also consume context.`],
              empty_response: [`${errorPrefix}_empty_response`, `${label} server returned an empty response.`],
              output_limit: [`${errorPrefix}_empty_response`, `${label} server reached max_tokens before returning usable content.`],
              upstream_error: [`${errorPrefix}_upstream_error`, `${label} server request failed. Check the ${errorPrefix} routing log.`],
            };
            let description;
            [code, description] = reason === 'fallback' ? descriptions[detail] || descriptions.upstream_error :
              recoveryInProgress ? [`${errorPrefix}_recovery_in_progress`, `${label} recovery check is in progress. Wait for it to finish before sending a new request.`] :
                [`${errorPrefix}_cooldown`, `${label} retry cooldown is active. Previous failure: ${(descriptions[circuitState.lastFailure] || descriptions.upstream_error)[1]}`];
            if (reason === 'circuit_open') previousErrorCode = (descriptions[circuitState.lastFailure] || descriptions.upstream_error)[0];
            if (!recoveryInProgress) retryAfterSeconds = remaining;
            const retryHint = recoveryInProgress || (reason === 'fallback' && ['invalid_request', 'context_limit', 'output_limit'].includes(detail)) ? '' : remaining > 0 ?
              ` Wait ${remaining} second${remaining === 1 ? '' : 's'} before a new request.` :
              ` Send a new request to check ${label} recovery.`;
            const cliDiagnostic = selectedProvider === 'cli' && cliBackendError && reason === 'fallback'
              ? ` CLI diagnostic: ${cliBackendError}.` : '';
            // A gateway can list a model and serve chat/completions for it yet answer 404 here.
            if (selectedProvider === 'local' && reason === 'fallback' && failureStatus === 404) {
              description = 'Local server returned HTTP 404 for /v1/messages, and /v1/chat/completions did not serve it either. Check the URL and the model name.';
            }
            message = `[${code}] ${description}${cliDiagnostic}${retryHint} Plan fallback disabled.`;
            // Claude Code recognises Anthropic's own overflow wording and reacts to it; the
            // numbers come from the provider's answer, never its free text.
            if (reason === 'fallback' && detail === 'context_limit') {
              const known = contextOverflow?.tokens && contextOverflow?.limit;
              message = `prompt is too long${known ? `: ${contextOverflow.tokens} tokens > ${contextOverflow.limit} maximum` : ''} ${message}`;
              // The input alone fits, so the reserved output is what overflowed: say how much room it had.
              const room = known && contextOverflow.input && contextOverflow.limit > contextOverflow.input
                ? contextOverflow.limit - contextOverflow.input : null;
              if (room) message += ` Room for output: ${room} tokens (the reservation is CLAUDE_CODE_MAX_OUTPUT_TOKENS).`;
              overflowType = 'invalid_request_error';
            }
          }
          logEvent({ event: `${errorPrefix}_mode_rejected`, provider: selectedProvider, reason, ...(detail ? { detail } : {}),
            ...(selectedProvider === 'cli' && cliBackendError && reason === 'fallback' ? { backend_code: cliBackendError } : {}),
            ...(code ? { code } : {}), ...(retryAfterSeconds !== undefined ? { retry_after_seconds: retryAfterSeconds } : {}),
            ...(previousErrorCode ? { previous_error_code: previousErrorCode } : {}),
            ...(betas.length ? { beta_features: betaFeatures, unsupported_beta_count: betas.length } : {}) });
          const status = providerFailureOnly && reason === 'fallback' && [429, 529].includes(failureStatus) ? failureStatus :
            providerFailureOnly && ['fallback', 'circuit_open'].includes(reason)
            ? ({ [`${errorPrefix}_authentication_failed`]: 403, [`${errorPrefix}_payment_required`]: 402,
              [`${errorPrefix}_invalid_request`]: 400, [`${errorPrefix}_context_limit`]: 400 }[code] || 503) : 400;
          const waitSeconds = reason === 'fallback' && retryAfterHintMs !== null
            ? Math.ceil(retryAfterHintMs / 1000) : retryAfterSeconds;
          return reject(status, message,
            providerFailureOnly && waitSeconds > 0 ? { 'retry-after': String(waitSeconds) } : undefined, overflowType);
        }
        if (!oauthOK) return reject(403, 'Saved subscription OAuth required');
        client.signal.throwIfAborted();
        // Native Plan has a stricter tool-id contract than third-party providers. Normalize
        // only unrepresentable ids here; the external route is never rewritten (it translates
        // its own ids), and conforming ids stay byte-identical for the prompt cache.
        const planInput = provider !== 'openrouter' ? withoutNullToolMetadata(body) : body;
        const normalizedIds = normalizeToolCallIds(planInput);
        if (normalizedIds.empty) return reject(400, 'Invalid tool call id');
        if (normalizedIds.changed) logEvent({ event: 'tool_ids_normalized', provider: 'plan', count: normalizedIds.count });
        // The model that actually serves a Plan request may differ from the client alias.
        const planModel = model === DEEPSEEK || altRequested
          || (configuredAlias && !isPro(model) && !isSonnet(model)) ? fallbackModel : model;
        usageProvider = 'plan'; usageRequestedModel = planModel; usageReportedModel = null;
        noteRoute('plan', reason);
        if (blockerDetail) planBlockerDetails[blockerDetail] = (planBlockerDetails[blockerDetail] || 0) + 1;
        if (planBlocker) planBlockers[planBlocker] = (planBlockers[planBlocker] || 0) + 1;
        logEvent({ event: 'route_selected', provider: 'plan', reason, ...(detail ? { detail } : {}),
          model: planModel, ...(planBlocker ? { blocker: planBlocker } : {}), ...(blockerDetail ? { blocker_detail: blockerDetail } : {}),
          ...(betas.length ? { beta_features: betaFeatures, unsupported_beta_count: betas.length } : {}) });
        const headers = {};
        for (const [name, value] of Object.entries(req.headers))
          if (typeof value === 'string' && !['host', 'content-length', 'accept-encoding', 'connection',
            'transfer-encoding', 'x-local-route-token', 'x-api-key'].includes(name)) headers[name] = value;
        const planBody = normalizedIds.changed ? normalizedIds.body : planInput;
        const proBody = planModel === model && planInput === body && !normalizedIds.changed ? raw
          : JSON.stringify({ ...planBody, model: planModel });
        // Bound a stalled Plan upstream; user cancellation still flows through client.signal.
        const plan = new AbortController();
        const cancelPlan = () => plan.abort('client_close');
        client.signal.addEventListener('abort', cancelPlan, { once: true });
        let stall;
        const arm = ms => { clearTimeout(stall); stall = setTimeout(() => plan.abort('plan_timeout'), ms); };
        arm(planHeaderMs);
        const finishPlan = startPhase('plan');
        try {
        metrics.attempts += 1;
        checkBudget();
        beginCall('plan');
        attemptCounts.plan += 1;
        const upstream = await abortable(fetchImpl('https://api.anthropic.com' + req.url,
          { method: 'POST', headers, body: proBody, redirect: 'error', signal: plan.signal }), plan.signal);
        const responseHeaders = {};
        for (const [name, value] of upstream.headers)
          if (!HOP_BY_HOP_RESPONSE.has(name)) responseHeaders[name] = value;
        // Claude's retry contract expects seconds, even when an upstream supplies a date.
        const retryHint = responseHeaders['retry-after'];
        if (retryHint && !/^\d+(?:\.\d+)?$/.test(retryHint.trim())) {
          const retryAt = Date.parse(retryHint);
          if (Number.isFinite(retryAt)) responseHeaders['retry-after'] = String(Math.max(0, Math.ceil((retryAt - now()) / 1000)));
        }
        // An upstream error body is relayed only after the same redaction pass used for
        // logs; a successful response stays a stream so latency and framing are unchanged.
        // This is the one path where provider error text reaches the client verbatim.
        if (upstream.status >= 400 && upstream.body) {
          // The body is read with a hard cap: an error page cannot be buffered in full just
          // to relay a diagnostic excerpt, and the remainder is cancelled.
          arm(planIdleMs);
          const { text: errorBody, truncated } = await readBoundedBody(upstream.body, MAX_ERROR_BODY, plan.signal, () => arm(planIdleMs));
          const scrubbed = redactDiagnostic(errorBody, secrets);
          const redacted = scrubbed !== errorBody;
          if (truncated || redacted) {
            // Only size metadata is logged: the provider body never reaches the sink, even
            // after scrubbing, so a future redaction gap cannot leak upstream text.
            logEvent({ event: truncated ? 'upstream_error_truncated' : 'upstream_error_redacted',
              provider: 'plan', status: upstream.status,
              ...(truncated ? { truncated: true, bytes: MAX_ERROR_BODY } : { bytes: Buffer.byteLength(errorBody) }) });
          }
          res.writeHead(upstream.status, responseHeaders);
          res.end(scrubbed);
          return;
        }
        const mediaType = (upstream.headers.get('content-type') || '').split(';')[0].trim().toLowerCase();
        planNonStream = mediaType !== 'text/event-stream';
        if (upstream.ok && (mediaType === 'application/json' || mediaType.endsWith('+json'))) {
          arm(planIdleMs);
          const result = await readBoundedBody(upstream.body, MAX_RESPONSE, plan.signal, () => arm(planIdleMs));
          if (result.truncated) throw new Error('Plan JSON response too large');
          checkBudget();
          if (JSON.parse(result.text)?.type === 'error') responseFailed = true;
          res.writeHead(upstream.status, responseHeaders);
          res.end(result.text);
          return;
        }
        const observer = mediaType === 'text/event-stream' ? planStreamObserver() : null;
        res.writeHead(upstream.status, responseHeaders);
        if (upstream.body) {
          const reader = upstream.body.getReader();
          const cancel = () => { reader.cancel().catch(() => {}); };
          client.signal.addEventListener('abort', cancel, { once: true });
          try {
            while (true) {
              arm(planIdleMs);
              const { done, value } = await abortable(reader.read(), plan.signal);
              client.signal.throwIfAborted();
              if (done) break;
              observer?.write(value);
              if (!res.write(value)) {
                try {
                  await once(res, 'drain', { signal: plan.signal });
                } catch (error) {
                  if (plan.signal.aborted && client.signal.reason !== 'request_budget') res.destroy();
                  throw error;
                }
              }
              if (observer?.terminalFrameSent) break;
            }
          } finally {
            client.signal.removeEventListener('abort', cancel);
            reader.cancel().catch(() => {});
            reader.releaseLock();
          }
        }
        if (observer && (observer.failed || !observer.stopped)) responseFailed = true;
        res.end();
        } finally {
          finishPlan();
          clearTimeout(stall);
          client.signal.removeEventListener('abort', cancelPlan);
        }
      };
      let nativeDetail = req.url.startsWith('/v1/messages/count_tokens') ? 'token_count' : compatProfile ?
        compatExclusion(body, req.headers['anthropic-beta']) : isPro(model) ? 'plan_model' : externalExclusion(body, req.headers['anthropic-beta'], localOnly);
      // Re-evaluate the entire body before omitting an unused tool-change header.
      // Restrict this to ordinary Local: compatibility modes have their own contract.
      if (nativeDetail === 'unsupported_beta' && provider === 'local' && !altRequested && !noPlan &&
          unusedToolChangeBetas(body, req.headers['anthropic-beta'])) {
        nativeDetail = externalExclusion(body, '', localOnly);
      }
      // Preserve MCP/tool-search request shapes without disabling client integrations.
      // Ordinary thinking stays disabled so Local signatures never contaminate Plan fallback.
      // Eligible requests already use the original body; only build a compatibility copy
      // when it could rescue a native-feature exclusion.
      const localCompatTarget = altRequested ? altProvider === 'local' : provider !== 'openrouter';
      const shapeDiagnosis = {};
      const localBody = localCompatTarget && !localOnly &&
        nativeDetail && !['token_count', 'plan_model'].includes(nativeDetail) ? localInlineTools(body, shapeDiagnosis, (altRequested ? altProvider : provider) === 'local') : null;
      const localRequestCompat = localBody &&
        nativeDetail && !['token_count', 'plan_model'].includes(nativeDetail) &&
        !body.messages.some(message => Array.isArray(message.content) && message.content.some(block =>
          block?.type === 'tool_use' && Object.hasOwn(block, 'provider_specific_fields') && block.provider_specific_fields !== null)) &&
        !compatExclusion(localBody, req.headers['anthropic-beta']);
      const openrouterBody = !noPlan && (altRequested ? altProvider : provider) === 'openrouter' &&
        ['unsupported_beta', 'unsupported_content_block'].includes(nativeDetail) &&
        unsupportedBetas(req.headers['anthropic-beta']).every(beta => beta === 'inline-tools-2026-09-15') &&
        Array.isArray(body.messages) && body.messages.some(message => Array.isArray(message?.content) &&
          message.content.some(block => block?.type === 'tool_addition')) ? localInlineTools(body) : null;
      const openrouterRequestCompat = openrouterBody && !externalExclusion(openrouterBody, '');
      if (localRequestCompat || openrouterRequestCompat) nativeDetail = null;
      if (process.env.ROUTE_BETA_DIAGNOSTICS === '1' && provider === 'local' &&
          nativeDetail === 'unsupported_beta') {
        logEvent({ event: 'local_beta_diagnostic', ...localBetaDiagnostic(body, req.headers['anthropic-beta']) });
      }
      if (nativeDetail && (altRequested ? altProvider : provider) === 'local') {
        if (nativeDetail === 'unsupported_beta' && unsupportedBetas(req.headers['anthropic-beta'], true).length)
          planBlocker = 'unknown_beta';
        else if (localBody && compatExclusion(localBody, '') === 'unsupported_tool_definition' &&
            localBody.tools?.some(tool => tool?.type === 'advisor_20260301')) planBlocker = 'native_advisor_declared';
        else planBlocker = shapeDiagnosis.reason || (localBody && compatExclusion(localBody, '')) ||
          (nativeDetail === 'unsupported_beta' && !localBody ? 'unconverted_request' : nativeDetail);
      }
      if (planBlocker === 'mid_history_tool_change') blockerDetail = shapeDiagnosis.detail;
      if (nativeDetail) return await sendPro('native_feature', nativeDetail);
      let forceJson = noPlan || localRequestCompat || openrouterRequestCompat || provider === 'cli';
      // The alternate model id selects the second provider; anything else keeps the session's
      // primary provider, so a single-provider session behaves exactly as before.
      const target = altRequested
        ? { name: altProvider, model: altModel, url: altExternalUrl, key: altKey, openrouter: altProvider === 'openrouter' }
        : { name: provider, model: provider !== 'openrouter' ? localModel : openrouterModel, url: externalUrl,
            key: provider !== 'openrouter' ? localKey : key, openrouter: provider === 'openrouter' };
      if (target.name === 'local' && !countTokens && !conversationKey && unknownPlan) {
        unknownPlan = false;
        efficiency.instance_followups++;
      }
      if (target.name === 'local' && !countTokens && conversationKey) {
        returnCandidate = pendingReturns.get(conversationKey);
        if (returnCandidate && !returnCandidate.attempted) {
          returnCandidate.attempted = true;
          firstLocalAttempt = true;
          efficiency.eligible_after_plan++;
        }
      }
      let retryingWrongStream = false;
      if (target.name === 'local' && body.stream === true && now() < preferLocalJsonUntil) forceJson = true;
      // Opt-in: a Local-only/compat session may stream too. The reply is still validated frame
      // by frame and nothing is sent before the first usable content; requests that need the
      // whole body (a tool_choice, an inlined-tool schema check) keep the buffered path.
      let localStreaming = false;
      if (forceJson && localStream === '1' && noPlan && target.name === 'local' && !localRequestCompat &&
          !openrouterRequestCompat && body.stream === true && !body.tool_choice && now() >= preferLocalJsonUntil) {
        forceJson = false;
        localStreaming = true;
      }
      let useChat = target.name === 'local' && !countTokens && chatOnlyModels.has(target.model);
      if (useChat) { forceJson = true; localStreaming = false; }
      const streamsLive = () => localStreaming && !forceJson;
      usageProvider = target.name;
      if (!countTokens) {
        const repeated = trailingRepeatedToolCall(body.messages);
        if (repeated && repeated.count >= REPEAT_SIGNAL_MIN) {
          efficiency.repeated_tool_calls++;
          logEvent({ event: 'repeated_tool_call', provider: target.name, count: Math.min(repeated.count, 40),
            tool_kind: ['Read', 'Write', 'Edit', 'Bash', 'ToolSearch', 'TodoWrite', 'Agent', 'Skill', 'Grep', 'Glob'].includes(repeated.name)
              ? repeated.name : repeated.name.startsWith('mcp__') ? 'mcp' : 'other' });
        }
      }
      usageRequestedModel = target.name === 'cli' ? cliRequestedModel : target.model;
      // One broken Local model must not fence the other one.
      circuitState = circuits[altRequested && altProvider === provider ? 'localAlt' : target.name];
      // Native-only requests never consume Local capacity. Queued turns recheck the breaker
      // after admission, then claim the single recovery probe without an intervening await.
      if (circuitState.openUntil && (now() < circuitState.openUntil || circuitState.probing)) return await sendPro('circuit_open');
      let releaseLocal = () => {};
      if (target.name === 'local') {
        const finishQueue = startPhase('queueWait');
        try {
          if (!sharedAdmission) releaseLocal = await acquireLocal(client.signal);
          else {
            sharedWaiting++;
            try {
              const releaseShared = await acquireShared({ url: target.url, concurrency: localConcurrency,
                queueLimit: localQueueLimit, waitMs: localQueueWaitMs, signal: client.signal,
                onState: state => { Object.assign(sharedState, state, { endpoint: endpointKey(target.url), observedAt: new Date().toISOString() }); scheduleMetricsFlush(); },
                onLost: () => client.abort('shared_admission_lost') });
              if (!releaseShared) { localQueueRejected++; releaseLocal = null; }
              else {
                const releaseSession = localPermit();
                releaseLocal = () => { releaseShared(); releaseSession(); };
              }
            } catch (error) {
              client.signal.throwIfAborted();
              const code = error.code === 'shared_limit_mismatch' ? error.code : 'admission_unavailable';
              fallbackFailure = code;
              logEvent({ event: 'shared_admission_failed', code });
              return reject(503, code);
            } finally { sharedWaiting--; }
          }
        }
        finally { finishQueue(); }
      }
      if (!releaseLocal) {
        checkBudget();
        logEvent({ event: 'local_admission_rejected', provider: 'local', reason: 'local_busy' });
        return await sendPro('local_busy');
      }
      // An expired breaker admits exactly one half-open probe: the first request takes the
      // lease synchronously; other requests report recovery in progress until it settles.
      // The generation snapshot fences late completions.
      if (circuitState.openUntil && (now() < circuitState.openUntil || circuitState.probing)) {
        releaseLocal();
        return await sendPro('circuit_open');
      }
      const probe = Boolean(circuitState.openUntil);
      if (probe) circuitState.probing = true;
      const claimedGeneration = circuitState.generation;
      let succeeded = false, providerFailure = 'upstream_error', failureClass = null;
      try {
        const externalModel = target.model;
        const externalBody = { ...(localRequestCompat ? localBody : openrouterRequestCompat ? openrouterBody : body), model: externalModel };
        if (Array.isArray(externalBody.messages) && hasNativeThinking(externalBody.messages)) {
          externalBody.messages = withoutNativeThinking(externalBody.messages);
        }
        delete externalBody.metadata; // client account/session identifiers stay off third-party providers
        if (target.name === 'local' && !countTokens && reasoningModels.has(target.model) &&
            externalBody.max_tokens < LOCAL_RETRY_OUTPUT_TOKENS) externalBody.max_tokens = LOCAL_RETRY_OUTPUT_TOKENS;
        if (forceJson) {
          externalBody.stream = false;
        }
        // Ordinary mode: external thinking blocks would pin the next turn to Plan (unsigned history), so never request them.
        if (!compatProfile) externalBody.thinking = { type: 'disabled' };
        if (externalBody.tools) externalBody.tools = externalBody.tools.map(tool => ({ ...tool, input_schema: compatibleSchema(tool.input_schema) }));
        if (target.openrouter) {
          // The alt OpenRouter path inherits the session's pin/reasoning unless it carries
          // its own (matching how the launcher always fills the alt upstream value).
          externalBody.provider = openrouterProvider(altRequested ? (altUpstreamProvider || openrouterUpstreamProvider) : openrouterUpstreamProvider);
          // Reasoning stays opt-in: an unset option leaves the request exactly as before.
          const reasoning = openrouterReasoning(altRequested ? (altReasoning || openrouterReasoningOption) : openrouterReasoningOption);
          if (reasoning) externalBody.reasoning = reasoning;
        }
        const requestAutoCache = (target.name === 'local' && localPromptCache) ||
          (target.openrouter && openrouterPromptCache && externalModel.startsWith('anthropic/claude-'));
        if (requestAutoCache && !countTokens && !hasPromptCacheDirective(externalBody)) {
          externalBody.cache_control = { type: 'ephemeral' };
        }
        // Opt-in prefix-cache stabilization: only the very last system text block may lose a
        // trailing, unfenced token-count footer. User/assistant content is never touched.
        if ((stabilizePromptCache ?? requestAutoCache) && externalBody.system !== undefined) {
          externalBody.system = stabilizeSystem(externalBody.system);
        }
        // CLI backends receive equivalent guidance in their adapter; do not duplicate it.
        const allowedTools = callableTools(externalBody);
        const toolRepair = target.name === 'local' ? toolRepairTable(externalBody) : null;
        let localToolGuidance = '';
        if (target.name === 'local') {
          const names = [...allowedTools];
          localToolGuidance = ' Use only callable tools explicitly declared for this request, with their exact names. ' +
            'For a conversational reply or remembering something within this conversation, respond in text unless a tool is required.';
          if (names.length <= 16) localToolGuidance += ' Callable tools: ' + (names.join(', ') || '(none)') + '.';
        }
        if (target.name === 'local' || target.name === 'openrouter') {
          externalBody.system = withHostToolAccessGuidance(externalBody.system, HOST_TOOL_ACCESS_GUIDANCE + localToolGuidance);
        }
        // Keep client account/session identifiers off third-party providers: the count_tokens
        // request body is assembled from the client message, and its metadata carries no
        // upstream meaning (audit A2).
        if (req.url.startsWith('/v1/messages/count_tokens')) delete externalBody.metadata;
        // Serialize once: the retry loop reuses the same payload, and a large history would
        // otherwise be stringified up to four times.
        let externalPayload = JSON.stringify(externalBody);
        let mediaStripped = false;
        const stripImages = () => {
          const result = withoutImages(externalBody.messages);
          if (!result.removed) return 0;
          externalBody.messages = result.messages;
          externalPayload = JSON.stringify(externalBody);
          mediaStripped = true;
          return result.removed;
        };
        if (target.name === 'local' && imageRefusingModels.has(target.model)) {
          const images = stripImages();
          if (images) logEvent({ event: 'local_media_stripped', provider: 'local', images });
        }
        if (process.env.ROUTE_SIZE_DIAGNOSTICS === '1') {
          const bytes = value => value === undefined ? 0 : Buffer.byteLength(JSON.stringify(value));
          logEvent({ event: 'payload_size', provider: target.name, tools_bytes: bytes(externalBody.tools),
            system_bytes: bytes(externalBody.system), messages_bytes: bytes(externalBody.messages) });
        }
        let routeLogged = false;
        const logReplacement = () => {
          if (routeLogged) return;
          routeLogged = true;
          localRoutePendingLog = false;
          usageProvider = target.name;
          usageRequestedModel = target.name === 'cli' ? cliRequestedModel : target.model;
          logEvent({ event: 'route_selected', provider: target.name, reason: 'replacement', model: provider === 'cli' ? cliReportedModel : externalModel });
          noteRoute('external', 'replacement');
        };
        const headers = { 'content-type': 'application/json', 'anthropic-version': req.headers['anthropic-version'] || '2023-06-01' };
        if ((compatProfile || localRequestCompat) && req.headers['anthropic-beta']) headers['anthropic-beta'] = req.headers['anthropic-beta'];
        const credential = target.key;
        if (credential) headers.authorization = `Bearer ${credential}`;
        let attempts = noPlan || provider === 'cli' ? 1 : 4;
        // Permanent 4xx will not change on retry; request-level ones must not open the provider-wide circuit.
        let correctedToolRequest = false, correctedTextCall = false;
        let requestRejected = false, outputBudgetExhausted = false, retryBudgetLeft = retryBudgetMs;
        // ``adapting``: the next attempt changes how to ask, so it is not a retry of a failure.
        let consecutiveLocalOutputLimits = 0, enlargedBudget = false, adapting = false;
        for (let attempt = 0; attempt < attempts; attempt++) {
          checkBudget();
          failureStatus = null; retryAfterHintMs = null;
          metrics.attempts += 1;
          if (attempt === 0) metrics.externalAttempts += 1;
          if (attempt > 0 && !adapting) metrics.retries += 1;
          adapting = false;
          client.signal.throwIfAborted();
          const controller = new AbortController();
          const cancel = () => {
            controller.abort(client.signal.reason);
            if (client.signal.reason === 'request_budget') return;
            // Observation only: the client went away while an upstream attempt was open.
            // This says nothing about whether the provider kept computing the answer.
            logEvent({ event: 'client_cancelled_during_attempt', provider: target.name,
              attempt: attempt + 1, received_headers: receivedHeaders });
          };
          client.signal.addEventListener('abort', cancel, { once: true });
          // Ordinary mode: attemptTimeoutMs bounds silence (headers and gaps between chunks), so long but live
          // generations survive; attemptCeilingMs bounds the total. Local/compat modes keep the fixed total limit.
          let timer, timeoutKind = null, receivedHeaders = false, receivedBody = false;
          const attemptStarted = performance.now();
          const localBucket = target.name === 'local'
            ? `${raw.length <= 65536 ? 'small' : raw.length <= 262144 ? 'medium' : 'large'}_${localActive <= 1 ? 'solo' : 'shared'}`
            : null;
          const timeout = kind => {
            if (controller.signal.aborted) return;
            timeoutKind = kind;
            controller.abort('attempt_timeout');
          };
          const wholeReply = target.name === 'local' && body.stream === true && externalBody.stream === false;
          const arm = () => {
            const wait = wholeReply && !receivedBody ? localBufferedTimeoutMs :
              target.name === 'local' && (!noPlan || streamsLive()) && !receivedBody ? localFirstByteTimeoutMs : attemptTimeoutMs;
            clearTimeout(timer);
            timer = setTimeout(() => timeout('deadline'), wait);
          };
          arm();
          const ceiling = noPlan && !streamsLive() ? undefined : setTimeout(() => timeout('ceiling'), attemptCeilingMs);
          let readAttemptUsage;
          let usageFields = DIAGNOSTIC_USAGE_FIELDS;
          let status, retryAfterMs = 0, congested = false;
          const finishAttempt = startPhase('externalAttempt');
          let finishCli = () => {};
          if (target.name === 'cli') {
            cliActivity.active += 1;
            finishCli = () => {
              if (!openPhases.delete(finishCli)) return;
              cliActivity.active -= 1;
            };
            openPhases.add(finishCli);
            scheduleMetricsFlush();
          }
          try {
            const operation = (async () => {
              if (target.name === 'local' && !routeKind) {
                noteRoute('external', 'replacement');
                localRoutePendingLog = true;
              }
              beginCall(target.name);
              attemptCounts.external += 1;
              const options = { method: 'POST', headers, body: externalPayload, redirect: 'error', signal: controller.signal };
              const response = useChat ? await chatFetch(fetchImpl, target.url, options, allowedTools) : await fetchImpl(target.url, options);
              if (useChat && response.ok) chatOnlyModels.add(target.model);
              if (controller.signal.aborted) {
                response.body?.cancel().catch(() => {});
                controller.signal.throwIfAborted();
              }
              receivedHeaders = true;
              recordTiming('externalHeaders', performance.now() - attemptStarted);
              phaseMs.externalHeaders = Number((performance.now() - attemptStarted).toFixed(2));
              status = response.status;
              rejectionKind = null;
              if (target.name === 'cli') {
                const reported = response.headers.get('x-cli-usage-fields');
                if (reported !== null) {
                  const names = new Set(reported.split(',').map(name => name.trim()));
                  usageFields = DIAGNOSTIC_USAGE_FIELDS.filter(name => names.has(name));
                } else if (response.headers.get('x-cli-usage-measured') !== 'true') {
                  usageFields = [];
                }
              }
              if (target.name === 'cli' && status === 429) cliActivity.rejected += 1;
              if (!response.ok && target.name === 'cli') {
                const reported = response.headers.get('x-cli-error-code');
                cliBackendError = CLI_ERROR_CODES.has(reported) ? reported : null;
              }
              if (!response.ok) {
                // Only a failed answer carries a wait for the client; a Retry-After on a
                // successful response is not part of the result and must not taint metrics.
                const hint = parseRetryAfter(response.headers.get('retry-after'), now());
                if (hint !== null) retryAfterHintMs = hint;
                // Only a rate-limit answer changes the retry delay, as before; other failures
                // keep their fixed delay even when the provider sends a Retry-After.
                const rateLimitBefore = lastRateLimit;
                if ([429, 503, 529].includes(status)) {
                  if (hint !== null) retryAfterMs = hint;
                  // Fence the exposed observation: a stale request must not overwrite the
                  // rate-limit state a newer generation already established.
                  if (claimedGeneration === circuitState.generation) {
                    lastRateLimit = { status, retryAfterMs: hint, at: new Date().toISOString() };
                  }
                }
                // The error body is read once, for the two checks that need its wording. Its own short
                // deadline means a body that never arrives cannot turn a plain 429 into a timeout.
                let errorText = null;
                const readsOverflow = target.name !== 'cli' && OVERFLOW_STATUSES.has(status);
                const readsQuota = target.name === 'openrouter' && QUOTA_STATUSES.has(status);
                if ((readsOverflow || readsQuota) && response.body) {
                  try {
                    const diagnostic = await readBoundedBody(response.body, MAX_ERROR_BODY,
                      AbortSignal.any([controller.signal, AbortSignal.timeout(ERROR_BODY_DEADLINE_MS)]));
                    if (!diagnostic.truncated) {
                      errorText = diagnostic.text;
                      try {
                        const parsed = JSON.parse(diagnostic.text);
                        errorText = [parsed?.error?.message, parsed?.error?.code, parsed?.message]
                          .filter(value => typeof value === 'string').join(' ');
                      } catch { /* a plain-text error body is matched as is */ }
                    }
                  } catch (error) {
                    controller.signal.throwIfAborted(); // the attempt itself ended; anything else is just an unread body
                  }
                } else await response.body?.cancel();
                if (readsOverflow) contextOverflow = contextOverflowOf(status, errorText);
                if (readsOverflow && target.name === 'local') rejectionKind = rejectionKindOf(errorText);
                if (readsQuota && quotaExhaustedOf(status, errorText)) {
                  logEvent({ event: 'quota_exhausted', provider: target.name, status });
                  // Billing failure: no retry and no wait, and not a rate limit, exactly like a 402.
                  status = 402;
                  retryAfterHintMs = null;
                  retryAfterMs = 0;
                  lastRateLimit = rateLimitBefore;
                }
                throw new Error('External request failed');
              }
              // Ordinary-mode streams are forwarded frame by frame; anything that needs a
              // whole body (compat/local modes, non-stream clients) keeps the buffered path.
              let streamStarted = false;
              const onFrame = text => {
                if (!res.headersSent) {
                  res.writeHead(200, { 'content-type': 'text/event-stream', 'cache-control': 'no-store' });
                  logReplacement();
                }
                return res.write(text);
              };
              // A slow client must slow the upstream read instead of buffering the reply here.
              const onDrain = () => new Promise(resolve => {
                const done = () => { res.off('drain', done); res.off('close', done); resolve(); };
                res.once('drain', done);
                res.once('close', done);
              });
              const passthroughEnabled = streamPassthrough === true || streamPassthrough === '1' || streamPassthrough === '2';
              const streaming = (passthroughEnabled || localStreaming) && !forceJson && body.stream === true && !body.tool_choice;
              // Frames already sent cannot be regenerated, so a streamed reply is not checked for leaked calls.
              if (toolRepair) toolRepair.textCalls = !streaming;
              const validated = await bufferedResponse(response, externalModel, model, forceJson ? false : body.stream,
                controller.signal, () => {
                  if (!receivedBody && !controller.signal.aborted) {
                    receivedBody = true;
                    recordTiming('externalFirstBody', performance.now() - attemptStarted);
                    phaseMs.externalFirstBody = Number((performance.now() - attemptStarted).toFixed(2));
                  }
                  noteFirstByte(); if (!noPlan || streamsLive()) arm();
                }, target.openrouter,
                streaming ? onFrame : null, !compatProfile && !localOnly, streaming ? onDrain : null,
                gap => {
                  chunkCadence.push(Number(gap.toFixed(2)));
                  if (chunkCadence.length > LATENCY_WINDOW) chunkCadence.shift();
                }, body.tool_choice, allowedTools,
                usageFields.length ? (read, usage) => {
                  if (target.name === 'cli' && usageFields.some(name => Object.hasOwn(usage ?? {}, name) && !validUsageCount(usage[name]))) {
                    cliBackendError = 'invalid_usage';
                    throw new Error('Invalid message response');
                  }
                  readAttemptUsage = read;
                } : null, toolRepair);
              if (toolRepair && (toolRepair.counts.name || toolRepair.counts.argument)) {
                logEvent({ event: 'local_tool_repaired', provider: target.name, names: toolRepair.counts.name, arguments: toolRepair.counts.argument });
                toolRepair.counts.name = toolRepair.counts.argument = 0;
              }
              if (localRequestCompat && shapeDiagnosis.addedTool) {
                const calls = JSON.parse(validated.text).content.filter(block => block.type === 'tool_use');
                for (const block of calls) {
                  const matches = localBody.tools.filter(t => t.name === block.name);
                  if (matches.length !== 1 || !allowedTools.has(block.name))
                    throw new Error('Invalid content block');
                  const schema = matches[0].input_schema;
                  if (!matchesActiveSchema(schema, block.input)) throw new Error('Invalid tool input');
                }
              }
              if (compatProfile) {
                const content = JSON.parse(validated.text).content;
                if (content.some(block => Object.keys(block).some(name =>
                    !(responseBlockField(block.type, name) ||
                      (['thinking', 'redacted_thinking'].includes(block.type) && ['type', 'thinking', 'signature', 'data', 'cache_control'].includes(name)) ||
                      (['thinking', 'redacted_thinking', 'tool_use'].includes(block.type) && name === 'provider_specific_fields'))) ||
                    (block.signature !== undefined && typeof block.signature !== 'string') ||
                    (block.provider_specific_fields !== undefined && block.provider_specific_fields !== null &&
                      (typeof block.provider_specific_fields !== 'object' || Array.isArray(block.provider_specific_fields)))))
                  throw new Error('Unsupported Local response fields');
              }
              if (localOnly && !localCompat) {
                if (validated.contentType !== 'application/json') throw new Error('Expected JSON Local response');
                const content = JSON.parse(validated.text).content;
                if (content.some(block => ['thinking', 'redacted_thinking'].includes(block.type)))
                  throw new Error('Local thinking response disabled');
                if (content.some(block => !['text', 'tool_use'].includes(block.type)))
                  throw new Error('Unsupported Local response content');
                const extraFields = content.flatMap(block => Object.keys(block).filter(name => !responseBlockField(block.type, name) &&
                  !(block.type === 'tool_use' && name === 'provider_specific_fields')));
                if (content.some(block => Object.hasOwn(block, 'provider_specific_fields') && block.provider_specific_fields !== null &&
                    (typeof block.provider_specific_fields !== 'object' || Array.isArray(block.provider_specific_fields))))
                  throw new Error('Unsupported Local response fields');
                if (extraFields.length) {
                  logEvent({ event: 'local_response_unsupported_fields', fields: extraFields.slice(0, 8).map(name =>
                    ['signature', 'thought_signature', 'extra_content', 'provider_specific_fields', 'index'].includes(name) ? name : '[redacted]') });
                  throw new Error('Unsupported Local response fields');
                }
              }
              // SSE usage is available only after the complete stream validates. CLI bridge
              // placeholders are never measurements unless the bridge confirms them.
              const reportedUsage = validated.contentType === 'application/json' ? JSON.parse(validated.text).usage : validated.usage;
              const usage = safeResponseUsage(reportedUsage, usageFields);
              const result = forceJson && body.stream === true ? jsonMessageStream(validated.text, !compatProfile) : validated;
              result.reportedModel = validated.reportedModel;
              result.outputTokens = usage.output_tokens ?? null;
              result.inputTokens = usage.input_tokens ?? null;
              result.cacheReadTokens = usage.cache_read_input_tokens ?? null;
              result.cacheCreationTokens = usage.cache_creation_input_tokens ?? null;
              if (provider === 'cli') {
                result.cliReportedModel = response.headers.get('x-cli-reported-model');
                result.cliUsageMeasured = response.headers.get('x-cli-usage-measured') === 'true';
                const reportedMs = response.headers.get('x-cli-process-ms');
                const duration = typeof reportedMs === 'string' && /^\d{1,6}(?:\.\d{1,2})?$/.test(reportedMs) ? Number(reportedMs) : NaN;
                result.cliProcessMs = Number.isFinite(duration) && duration <= 180000 ? duration : null;
              }
              return result;
            })();
            const response = await abortable(operation, controller.signal);
            checkBudget();
            if (retryingWrongStream) preferLocalJsonUntil = now() + 60000;
            recordCallUsage(target.name, { input_tokens: response.inputTokens, output_tokens: response.outputTokens,
              cache_read_input_tokens: response.cacheReadTokens, cache_creation_input_tokens: response.cacheCreationTokens });
            succeeded = true;
            if (!countTokens && conversationKey && target.name !== 'cli') {
              for (const found of laneObserver.observe({ session: conversationKey, system: body.system, tools: body.tools,
                model: target.model, messages: Array.isArray(body.messages) ? body.messages.length : null,
                usage: { input_tokens: response.inputTokens, cache_read_input_tokens: response.cacheReadTokens,
                  cache_creation_input_tokens: response.cacheCreationTokens } })) {
                efficiency[found.kind === 'cache_break' ? 'cache_breaks' : 'context_regressions']++;
                logEvent({ event: found.kind, provider: target.name, ...found.fields });
              }
            }
            if (claimedGeneration === circuitState.generation) {
              if (circuitState.openUntil) logEvent({ event: 'circuit_recovered', provider: target.name });
              circuitState.openUntil = 0;
            }
            if (provider === 'cli') {
              cliReportedModel = publicMetricModel(response.cliReportedModel);
              cliUsageMeasured = response.cliUsageMeasured === true;
            }
            usageReportedModel = target.name === 'cli' ? response.cliReportedModel : response.reportedModel;
            logReplacement();
            performanceSample = { provider: target.name, inputTokens: response.inputTokens ?? null,
              outputTokens: response.outputTokens ?? null,
              cacheReadTokens: response.cacheReadTokens ?? null,
              cacheCreationTokens: response.cacheCreationTokens ?? null,
              cliProcessMs: response.cliProcessMs ?? null };
            if (response.streamed) { res.end(); return; }
            res.writeHead(200, { 'content-type': response.contentType, 'cache-control': 'no-store' });
            res.end(response.text);
            return;
          } catch (error) {
            const diagnostic = emptyResponseDiagnostics.get(error);
            if (diagnostic && target.name === 'cli') diagnostic.usage = safeResponseUsage(diagnostic.usage, usageFields);
            const badCacheUsage = error instanceof InvalidCacheUsage;
            if (!succeeded && !badCacheUsage) {
              const observed = safeResponseUsage(readAttemptUsage ? readAttemptUsage() : diagnostic?.usage, usageFields);
              recordCallUsage(target.name, observed);
            }
            client.signal.throwIfAborted();
            if (badCacheUsage && !res.headersSent) {
              logEvent({event: 'external_attempt_failed', provider: target.name, attempt: attempt + 1, validation: 'invalid_usage'});
              return reject(502, error.message);
            }
            const toolErrors = new Map([['Unsupported tool schema','unsupported_tool_schema'], ['Invalid tool input','invalid_tool_input'],
              ['Duplicate tool call id','duplicate_tool_id'], ['Undeclared tool call','undeclared_tool'], ['Invalid tool selection','invalid_tool_selection'], ['Text tool call','text_tool_call']]);
            const toolError = toolErrors.get(error?.badToolInput && target.name === 'local' ? 'Invalid tool input' : error?.message);
            if (toolError) requestRejected = true;
            // Headers on the wire means the client already has part of the answer: retrying
            // would duplicate it and falling back is impossible, so finish the stream. The
            // failure is still a provider failure: record it in the circuit so repeated
            // mid-stream breaks fence the provider instead of being retried every request.
            if (error?.streamed || res.headersSent) {
              responseFailed = true;
              if (!requestRejected && claimedGeneration === circuitState.generation) {
                providerFailure = controller.signal.reason === 'attempt_timeout' ? 'timeout' : 'upstream_error';
                failureClass = failureClassOf(status, controller.signal.reason === 'attempt_timeout');
                circuitState.generation++;
                circuitState.lastFailure = providerFailure;
                circuitState.openUntil = now() + cooldownMs;
                metrics.circuitOpens += 1;
                logEvent({ event: 'circuit_open', provider: target.name, failure: failureClass });
              }
              logEvent({ event: 'stream_broken', provider: target.name, category: badCacheUsage || toolError ? 'validation' : 'upstream',
                ...((badCacheUsage || toolError) && { validation: badCacheUsage ? 'invalid_usage' : toolError }) });
              try {
                res.write(`event: error\ndata: ${JSON.stringify({ type: 'error',
                  error: { type: 'api_error', message: badCacheUsage ? error.message : 'upstream stream failed' } })}\n\n`);
              } catch {}
              res.end();
              return;
            }
            const validation = toolError || { 'Wrong response model': 'wrong_model', 'Invalid content block': 'invalid_content_block',
              'Incomplete message': 'incomplete_message', 'Invalid response': 'expected_sse', 'Unexpected SSE response': 'unexpected_sse',
              'Invalid content delta': 'invalid_delta', 'Truncated stream': 'truncated_stream',
              'Empty message response': 'empty_response', 'Invalid message response': 'invalid_message',
              'Invalid stream metadata': 'invalid_stream_metadata', 'Expected JSON Local response': 'expected_json', 'Unsupported Local response content': 'unsupported_local_content',
              'Local thinking response disabled': 'thinking_response', 'Thinking response in ordinary mode': 'thinking_response', 'Unsupported Local response fields': 'unsupported_content_fields' }[error?.message];
            // Exhausting this request's output budget does not establish a provider outage.
            const emptyDiagnostic = emptyResponseDiagnostics.get(error);
            outputBudgetExhausted = validation === 'empty_response' && emptyDiagnostic?.stop_reason === 'max_tokens';
            consecutiveLocalOutputLimits = target.name === 'local' && outputBudgetExhausted &&
              Number.isSafeInteger(externalBody.max_tokens) && externalBody.max_tokens > 0 &&
              emptyDiagnostic.usage.output_tokens === externalBody.max_tokens
              ? consecutiveLocalOutputLimits + 1 : 0;
            if (target.name === 'cli') {
              const category = controller.signal.reason === 'attempt_timeout' ? 'timeout' :
                status === 429 ? 'status429' : status >= 400 && status < 500 ? 'status4xx' :
                status >= 500 ? 'status5xx' : Number.isInteger(status) && status >= 200 && status < 300 ? 'validation' : 'connection';
              cliFailures[category] += 1;
            }
            providerFailure = controller.signal.reason === 'attempt_timeout' ? 'timeout' :
              status === 401 || status === 403 ? 'authentication_failed' : status === 402 ? 'payment_required' :
              contextOverflow ? 'context_limit' :
              target.name === 'local' && outputBudgetExhausted ? 'output_limit' :
              !noPlan && [400, 404, 405, 413, 415, 422].includes(status) ? 'invalid_request' : validation === 'empty_response' ? 'empty_response' : 'upstream_error';
            if (Number.isInteger(status)) failureStatus = status;
            failureClass = toolError || contextOverflow ? 'request' : failureClassOf(status, controller.signal.reason === 'attempt_timeout');
            congested = target.name === 'local' &&
              ([429, 503, 529].includes(status) || controller.signal.reason === 'attempt_timeout');
            logEvent({ event: 'external_attempt_failed', provider: target.name, attempt: attempt + 1,
              ...(target.name === 'cli' ? { request_diagnostic: {
                request_bytes: Buffer.byteLength(externalPayload),
                message_count: Math.min(Array.isArray(externalBody.messages) ? externalBody.messages.length : 0, 65535),
                tool_count: Math.min(Array.isArray(externalBody.tools) ? externalBody.tools.length : 0, 65535),
                effort: ['low', 'medium', 'high'].includes(externalBody.output_config?.effort)
                  ? externalBody.output_config.effort : null,
              } } : {}),
              ...(Number.isInteger(status) ? { status } : {}), ...(rejectionKind ? { rejection_kind: rejectionKind } : {}),
              ...(validation ? { validation } : {}),
              ...(toolError === 'undeclared_tool' ? { tool_kind: error.toolKind, callable_count: allowedTools.size } : {}),
              ...(timeoutKind ? { timeout_stage: receivedBody ? 'stream' : receivedHeaders ? 'body' : 'headers' } : {}),
              ...(['missing_body', 'empty_body', 'empty_content', 'content_without_usable_output',
                'stream_without_usable_content'].includes(error?.validationDetail) ? { validation_detail: error.validationDetail } : {}),
              ...(emptyResponseDiagnostics.has(error) ? { response_diagnostic: emptyResponseDiagnostics.get(error) } : {}),
              ...(retryAfterMs ? { retry_after_ms: retryAfterMs } : {}),
              failure: failureClass,
              category: controller.signal.reason === 'attempt_timeout' ? 'timeout' : 'upstream' });
            // Some Local servers label SSE with a different model id while their JSON
            // endpoint reports the requested id. Retry once in JSON before publishing
            // anything, and keep the normal exact-model validation on the retry.
            if (target.name === 'local' && validation === 'wrong_model' && !forceJson &&
                body.stream === true && (attempt + 1 < attempts || localStreaming)) {
              attempts = Math.max(attempts, attempt + 2);
              retryingWrongStream = true;
              forceJson = true;
              externalBody.stream = false;
              externalPayload = JSON.stringify(externalBody);
              logEvent({ event: 'local_stream_json_retry', provider: 'local', reason: 'wrong_model' });
            }
            if (toolError === 'undeclared_tool' && target.name === 'local' && !noPlan) {
              const auto = !body.tool_choice || body.tool_choice.type === 'auto';
              if (auto && !shapeDiagnosis.addedTool && allowedTools.size && !correctedToolRequest && attempt + 1 < attempts) {
                correctedToolRequest = true;
                requestRejected = false;
                externalBody.system = withHostToolAccessGuidance(externalBody.system,
                  'The previous generation selected an unavailable tool. Generate a fresh response. Use plain text when possible, or an exact callable tool name from the supplied definitions.');
                externalPayload = JSON.stringify(externalBody);
              } else {
                return reject(422, '[local_undeclared_tool] Local model requested a tool unavailable in this request.');
              }
            }
            if (toolError === 'text_tool_call') {
              const auto = !body.tool_choice || body.tool_choice.type === 'auto';
              if (auto && !correctedTextCall && provider !== 'cli') {
                correctedTextCall = true;
                // A session without retries still gets this one fresh generation.
                attempts = Math.max(attempts, attempt + 2);
                requestRejected = false;
                externalBody.system = withHostToolAccessGuidance(externalBody.system,
                  'The previous generation wrote a tool call as plain text. Generate a fresh response. Call a tool only through the structured tool-call mechanism with an exact callable tool name, or answer in plain text.');
                externalPayload = JSON.stringify(externalBody);
                logEvent({ event: 'local_text_tool_call_retry', provider: 'local' });
              } else {
                return reject(422, '[local_text_tool_call] Local model wrote a tool call as plain text instead of calling the tool.');
              }
            }
            controller.abort('attempt_failed');
            // This attempt is discarded, so its first byte is not the response's.
            firstByteMs = null;
            // A Local model that refuses image input would refuse the same history again. Ask once
            // more with the images replaced by a text note, and remember it for later requests.
            if (target.name === 'local' && rejectionKind === 'media' && !mediaStripped && !countTokens) {
              const images = stripImages();
              if (images) {
                imageRefusingModels.add(target.model);
                attempts = Math.max(attempts, attempt + 2);
                adapting = true;
                logEvent({ event: 'local_media_retry', provider: 'local', images });
                continue;
              }
            }
            // A gateway can serve a model on chat/completions while Messages answers 404.
            if (target.name === 'local' && status === 404 && !useChat && !countTokens) {
              useChat = adapting = true;
              forceJson = true;
              externalBody.stream = false;
              externalPayload = JSON.stringify(externalBody);
              attempts = Math.max(attempts, attempt + 2);
              logEvent({ event: 'local_chat_fallback', provider: 'local' });
              continue;
            }
            // A reasoning model can spend a tiny budget before its first word; the same
            // request would fail the same way, so ask once more with room to answer.
            if (consecutiveLocalOutputLimits > 0 && !enlargedBudget && !countTokens &&
                externalBody.max_tokens < LOCAL_RETRY_OUTPUT_TOKENS) {
              enlargedBudget = adapting = true;
              reasoningModels.add(target.model);
              consecutiveLocalOutputLimits = 0;
              externalBody.max_tokens = LOCAL_RETRY_OUTPUT_TOKENS;
              externalPayload = JSON.stringify(externalBody);
              attempts = Math.max(attempts, attempt + 2);
              logEvent({ event: 'local_output_budget_retry', provider: 'local', max_tokens: LOCAL_RETRY_OUTPUT_TOKENS });
              continue;
            }
            // 404 is request-level too: a renamed model must not open the provider circuit.
            if (error?.message === 'Invalid tool selection' || contextOverflow || [400, 404, 413, 422].includes(status) || error?.message === 'Thinking response in ordinary mode') requestRejected = true;
            // The enlarged budget was the one extra chance.
            if (enlargedBudget && outputBudgetExhausted) break;
            // A second empty generation at the same caller-supplied limit is enough.
            if (consecutiveLocalOutputLimits >= 2 || requestRejected || [401, 402, 403, 404, 405, 415].includes(status)) break;
            // Sending the same whole generation again only repeats the wait and loads the server twice.
            if (wholeReply && timeoutKind && !receivedHeaders) break;
          } finally {
            if (localBucket) {
              localAttemptBuckets[localBucket].attempts += 1;
              if (timeoutKind) localAttemptBuckets[localBucket].timeouts += 1;
            }
            if (timeoutKind) {
              timeoutKinds[timeoutKind] += 1;
              timeoutStages[receivedBody ? 'stream' : receivedHeaders ? 'body' : 'headers'] += 1;
              recordTiming('externalTimeout', performance.now() - attemptStarted);
            }
            finishCli();
            finishAttempt();
            clearTimeout(timer);
            clearTimeout(ceiling);
            client.signal.removeEventListener('abort', cancel);
          }
          // Do not hammer a shared Local server before its recovery hint expires. Long
          // waits go directly to the existing breaker/fallback instead of freezing a turn.
          if (target.name === 'local' && retryAfterMs > retryMaxWaitMs) break;
          // P1 step budget: cap the aggregate retry wait (backoff plus honored hints) so a
          // repeatedly failing provider cannot pin a turn for minutes; the failure below is
          // reported with the last status and the circuit still opens.
          let budgetExhausted = false;
          if (attempt + 1 < attempts && retryBudgetMs > 0 && retryBudgetLeft <= 0) budgetExhausted = true;
          // Whole-request budget: once the remaining time cannot cover the next wait and
          // attempt, report the existing failure instead of starting more work.
          checkBudget();
          if (budgetExhausted) {
            metrics.retryBudgetExceeded += 1;
            logEvent({ event: 'retry_budget_exhausted', provider: target.name, status: failureStatus ?? null });
            break;
          }
          if (attempt + 1 < attempts) {
            const backoff = congested ? retryDelayMs * (2 ** attempt) * (1 + Math.random() * 0.25) : retryDelayMs;
            const waitMs = Math.min(Math.max(backoff, retryAfterMs), retryMaxWaitMs);
            // The whole-request budget also caps this wait: waiting past the deadline would
            // only delay a failure the next attempt check would refuse anyway.
            const remainingMs = budgetDeadline === null ? Infinity : Math.max(0, budgetDeadline - performance.now());
            const allowed = Math.min(retryBudgetMs > 0 ? Math.min(waitMs, retryBudgetLeft) : waitMs, remainingMs);
            if (allowed >= 0) retryBudgetLeft -= allowed;
            const finishWait = startPhase('retryWait');
            try {
              await abortable(new Promise(resolve => {
                const done = () => { clearTimeout(timeout); client.signal.removeEventListener('abort', done); resolve(); };
                const timeout = setTimeout(done, Math.max(0, allowed));
                client.signal.addEventListener('abort', done, { once: true });
              }), client.signal);
            } finally { finishWait(); }
          }
        }
        if (!requestRejected && !outputBudgetExhausted && failureClass !== 'request' && claimedGeneration === circuitState.generation) {
          circuitState.generation++;
          circuitState.lastFailure = providerFailure;
          // A 429 states its own recovery window: honor the parsed Retry-After (bounded)
          // instead of the generic cooldown, so the provider is not hammered while it asked
          // to be left alone. Without a hint, the operator's cooldown still applies.
          const cooldown = (failureClass === 'rate_limit' || [503, 529].includes(failureStatus)) && retryAfterHintMs !== null
            ? Math.min(RATE_LIMIT_COOLDOWN_MAX_MS, retryAfterHintMs)
            : cooldownMs;
          circuitState.openUntil = now() + cooldown;
          metrics.circuitOpens += 1;
          logEvent({ event: 'circuit_open', provider: target.name, failure: failureClass,
            ...(failureClass === 'rate_limit' || [503, 529].includes(failureStatus)
              ? { retry_after_ms: retryAfterHintMs, cooldown_ms: cooldown } : {}) });
        }
      } finally {
        if (probe) circuitState.probing = false;
        releaseLocal();
      }
      if (!succeeded) {
        if (!noPlan && ['request', 'provider', 'rate_limit', 'transient'].includes(failureClass))
          fallbackFailure = failureClass;
        await sendPro('fallback', providerFailure);
      }
    } catch {
      const budgetExpired = client.signal.reason === 'request_budget';
      if (budgetExpired || !client.signal.aborted) {
        responseFailed = true;
        logEvent({ event: 'route_failed', category: budgetExpired ? 'request_budget' : 'upstream' });
        if (res.headersSent && planNonStream) {
          res.destroy();
        } else if (res.headersSent) {
          // Part of the answer is already on the wire: report the failure inside the stream.
          try {
            res.write(`event: error\ndata: ${JSON.stringify({ type: 'error',
              error: { type: 'api_error', message: budgetExpired ? '[request_budget_exhausted] Request deadline exceeded.' : 'upstream stream failed' } })}\n\n`);
          } catch {}
          res.end();
        } else if (budgetExpired) {
          reject(504, '[request_budget_exhausted] Request deadline exceeded.');
        } else if (failureStatus === 429 || failureStatus === 529) {
          // The provider already explained the refusal. A generic 502 would hide both the
          // cause and the wait the client has to observe, so surface its status and hint.
          const headers = retryAfterHintMs === null ? {}
            : { 'retry-after': String(Math.ceil(retryAfterHintMs / 1000)) };
          reject(failureStatus, failureStatus === 429 ? 'Upstream rate limited' : 'Upstream overloaded', headers);
        } else {
          reject(502, 'Upstream request failed');
        }
      }
    } finally {
      clearTimeout(budgetTimer);
    }
  });
  // Bound the listener itself: one client cannot open an unbounded number of sockets, and
  // idle keep-alive sockets are reclaimed quickly so a handover can close the listener and a
  // replacement bind the same port. Node drops sockets beyond maxConnections before they
  // reach the request handler, so an over-cap connection is torn down rather than queued.
  server.maxConnections = maxConnections;
  server.once('close', () => { if (sharedTimer) clearInterval(sharedTimer); });
  server.keepAliveTimeout = KEEP_ALIVE_TIMEOUT_MS;
  // A stalled header never reaches the request handler, so it is bounded by the server's
  // own header timeout; Node checks it on a coarse interval, which must shrink with the cap.
  if (requestIdleTimeoutMs > 0) {
    server.headersTimeout = requestIdleTimeoutMs;
    server.connectionsCheckingInterval = Math.min(requestIdleTimeoutMs, 1000);
  }
  // Low-latency TCP posture (bench-perf round 2): Nagle off so small JSON/SSE frames are not
  // held for the delayed-ACK window, and an OS-level keep-alive so a silently dead peer is
  // detected before the first write to it stalls. Both are per-socket and change no semantics.
  server.on('connection', socket => {
    socket.setNoDelay?.(true);
    socket.setKeepAlive?.(true, 15000);
  });
  // Bounds the whole request-receipt phase (body included) against Node's 300s default so a
  // stalled client cannot pin a worker beyond the handover cap.
  server.requestTimeout = Math.max(15000, (requestTotalTimeoutMs || 60000) + 5000);
  if (fetchImpl === fetch || fetchImpl === http2UpstreamFetch) {
    prewarmOrigin(new URL(externalUrl).origin, fetchImpl);
    prewarmOrigin('https://api.anthropic.com', fetchImpl);
  }
  if (metricsPath || instanceMetricsPath) server.once('close', () => {
    closed = true;
    if (flushTimer) clearTimeout(flushTimer);
    // The close callback must leave a complete snapshot on disk for the dashboard, so this
    // one flush stays synchronous; a pending async flush is invalidated by the sequence check.
    flushMetrics(true);
    process.off('exit', flushOnExit);
  });
  // Exclude module import and server bootstrap from request-latency health. The histogram
  // starts before this module finishes loading, so its first max is not request handling.
  server.once('listening', () => { loopLag.reset(); loopLagSpikes.length = 0; });
  return server;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  // Startup failures expose only a fixed code, never a stack or configuration value.
  const startupFailure = error => {
    const message = String(error?.message || '');
    const code = error?.code === 'EADDRINUSE' ? 'port_in_use' : error?.code === 'EACCES' ? 'bind_denied'
      : /Local.*URL|Local.*credential|Local.*model|Local.*setting|Local admission|Proxy credentials|OpenRouter model/i.test(message)
        ? 'configuration_invalid' : 'proxy_boot_failed';
    process.stderr.write(JSON.stringify({ event: 'proxy_start_failed', code, stage: code.startsWith('port_') || code === 'bind_denied' ? 'bind' : 'configuration' }) + '\n');
    process.exitCode = 1;
    setImmediate(() => process.exit(1));
  };
  process.once('uncaughtException', startupFailure);
  const config = { key: process.env.OPENROUTER_API_KEY, openrouterModel: process.env.OPENROUTER_MODEL,
    openrouterUpstreamProvider: process.env.SONNET_PROVIDER === 'local' && process.env.ROUTE_ALT_PROVIDER === 'openrouter'
      ? process.env.ROUTE_ALT_UPSTREAM_PROVIDER : process.env.OPENROUTER_UPSTREAM_PROVIDER,
    openrouterReasoning: process.env.OPENROUTER_REASONING || '', nonce: process.env.LOCAL_ROUTE_TOKEN,
    provider: process.env.SONNET_PROVIDER || 'openrouter', localUrl: process.env.LOCAL_LLM_URL,
    localModel: process.env.LOCAL_LLM_MODEL, localKey: process.env.LOCAL_LLM_API_KEY,
    cliKind: process.env.CLI_KIND, cliRequestedModel: process.env.CLI_MODEL,
    localFirstByteTimeoutMs: localAdmissionEnv('ROUTE_LOCAL_ATTEMPT_TIMEOUT_MS', 120000, 30000, 900000),
    localBufferedTimeoutMs: localAdmissionEnv('ROUTE_LOCAL_ATTEMPT_TIMEOUT_MS', 300000, 30000, 900000),
    attemptTimeoutMs: process.env.SONNET_PROVIDER === 'cli' ? (Number(process.env.CLI_TIMEOUT_S) || 60) * 1000
      : process.env.ROUTE_LOCAL_ATTEMPT_TIMEOUT_MS === undefined ? undefined
        : localAdmissionEnv('ROUTE_LOCAL_ATTEMPT_TIMEOUT_MS', 120000, 30000, 900000),
    localOnly: process.env.LOCAL_ROUTE_ONLY === '1', localCompat: process.env.LOCAL_ROUTE_COMPAT === '1', openrouterCompat: process.env.OPENROUTER_ROUTE_COMPAT === '1', localHttpUrl: process.env.LOCAL_LLM_HTTP_URL, localAllowRemote: process.env.LOCAL_LLM_ALLOW_REMOTE === 'true',
    metricsPath: process.env.ROUTE_METRICS_PATH,
    instanceId: process.env.ROUTE_INSTANCE_ID,
    instanceMetricsPath: process.env.ROUTE_INSTANCE_METRICS_PATH,
    usageEventsPath: process.env.ROUTE_USAGE_EVENTS_PATH,
    maxConcurrentRequests: process.env.ROUTE_MAX_CONCURRENT_REQUESTS || undefined,
    maxInflightBytes: process.env.ROUTE_MAX_INFLIGHT_BYTES || undefined,
    requestTotalTimeoutMs: process.env.ROUTE_REQUEST_TOTAL_TIMEOUT_MS || undefined,
    maxConnections: process.env.ROUTE_MAX_CONNECTIONS || undefined,
    localConcurrency: process.env.ROUTE_LOCAL_CONCURRENCY === undefined ? undefined
      : localAdmissionEnv('ROUTE_LOCAL_CONCURRENCY', 2, 1, 64),
    localQueueLimit: process.env.ROUTE_LOCAL_QUEUE_LIMIT === undefined ? undefined
      : localAdmissionEnv('ROUTE_LOCAL_QUEUE_LIMIT', 8, 0, 256),
    localQueueWaitMs: process.env.ROUTE_LOCAL_QUEUE_WAIT_MS === undefined ? undefined
      : localAdmissionEnv('ROUTE_LOCAL_QUEUE_WAIT_MS', 60000, 0, 600000),
    altProvider: process.env.ROUTE_ALT_PROVIDER || null, altModel: process.env.ROUTE_ALT_MODEL, altUrl: process.env.ROUTE_ALT_URL,
    altKey: process.env.ROUTE_ALT_KEY, altAllowRemote: process.env.ROUTE_ALT_ALLOW_REMOTE === 'true', altHttpUrl: process.env.ROUTE_ALT_HTTP_URL,
    altReasoning: process.env.ROUTE_ALT_REASONING || '',
    altAlias: process.env.ROUTE_ALT_ALIAS };
  for (const name of ['OPENROUTER_API_KEY', 'OPENROUTER_MODEL', 'OPENROUTER_UPSTREAM_PROVIDER', 'OPENROUTER_REASONING', 'LOCAL_ROUTE_TOKEN', 'LOCAL_ROUTE_ONLY', 'LOCAL_ROUTE_COMPAT', 'OPENROUTER_ROUTE_COMPAT', 'SONNET_PROVIDER', 'LOCAL_LLM_URL',
    'LOCAL_LLM_MODEL', 'LOCAL_LLM_API_KEY', 'LOCAL_LLM_ALLOW_REMOTE', 'LOCAL_LLM_HTTP_URL', 'LOCAL_LLM_MODELS_URL', 'ROUTE_METRICS_PATH', 'ROUTE_INSTANCE_ID', 'ROUTE_INSTANCE_METRICS_PATH', 'ROUTE_USAGE_EVENTS_PATH', 'ROUTE_ALT_PROVIDER', 'ROUTE_ALT_MODEL', 'ROUTE_ALT_URL',
    'ROUTE_ALT_KEY', 'ROUTE_ALT_ALLOW_REMOTE', 'ROUTE_ALT_HTTP_URL', 'ROUTE_ALT_ALIAS', 'ROUTE_ALT_UPSTREAM_PROVIDER', 'ROUTE_ALT_REASONING', 'CLI_KIND', 'CLI_MODEL', 'CLI_TIMEOUT_S',
    'ROUTE_MAX_CONCURRENT_REQUESTS', 'ROUTE_MAX_INFLIGHT_BYTES', 'ROUTE_REQUEST_TOTAL_TIMEOUT_MS', 'ROUTE_MAX_CONNECTIONS',
    'ROUTE_LOCAL_CONCURRENCY', 'ROUTE_LOCAL_QUEUE_LIMIT', 'ROUTE_LOCAL_QUEUE_WAIT_MS', 'ROUTE_LOCAL_ATTEMPT_TIMEOUT_MS', 'ROUTE_HANDOVER_TIMEOUT_MS']) delete process.env[name];
  if (process.argv.slice(2).includes('--check-connection')) {
    try {
      const result = await checkConnection(config);
      process.stdout.write(JSON.stringify(result) + '\n');
      process.exitCode = result.connection_check ? 0 : 1;
    } catch {
      process.stdout.write(JSON.stringify({ connection_check: false, provider: ['local', 'openrouter'].includes(config.provider) ? config.provider : 'unknown',
        inference_checked: false, model_confirmed: false, reply_confirmed: false, reason: 'invalid_configuration' }) + '\n');
      process.exitCode = 1;
    }
  } else if (process.argv.slice(2).includes('--diagnose-local')) {
    try {
      const result = await diagnoseLocal(config);
      process.stdout.write(JSON.stringify(result) + '\n');
      process.exitCode = result.local_diagnostic ? 0 : 1;
    } catch {
      process.stdout.write(JSON.stringify({ local_diagnostic: false, inference_checked: false, reason: 'invalid_configuration' }) + '\n');
      process.exitCode = 1;
    }
  } else {
    const server = createProxy({ ...config, sharedAdmission: true });
    if (process.argv.slice(2).includes('--parent-pipe')) {
      const parentClosed = () => {
        emitDiagnostic(JSON.stringify({ event: config.openrouterCompat ? 'openrouter_parent_disconnected' : config.localOnly ? 'local_parent_disconnected' : 'parent_disconnected', provider: config.provider }));
        process.exit(0);
      };
      process.stdin.once('end', parentClosed);
      process.stdin.once('error', parentClosed);
      process.stdin.once('close', parentClosed);
      process.stdin.resume();
    }
    const portArg = process.argv.indexOf('--port');
    const requestedPort = portArg > 0 ? Number(process.argv[portArg + 1]) : 0;
    server.listen(Number.isInteger(requestedPort) ? requestedPort : 0, '127.0.0.1',
      () => { process.removeListener('uncaughtException', startupFailure); process.stdout.write(JSON.stringify({ port: server.address().port }) + '\n'); });
  }
}
