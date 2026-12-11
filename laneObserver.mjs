// Observation only: watches the token figures a provider reports for one conversation and
// names two things that otherwise look like "the model got worse" or "it got slow":
//   cache_break        the cached prefix shrank, with the likeliest cause
//   context_regression a longer conversation was billed as fewer prompt tokens, which is what
//                      a server that silently drops the start of the prompt looks like
// It never changes a request or a response, keeps hashes and counts instead of text, and
// treats a figure the provider did not report as unknown, never as zero.
import { createHash } from 'node:crypto';

const CACHE_DROP_RATIO = 0.05;
const CACHE_DROP_FLOOR = 2000;
const CACHE_TTL_MS = 5 * 60 * 1000;
const REGRESSION_RATIO = 0.8;
const REGRESSION_FLOOR = 2000;
const SESSION_ID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

const hash = value => createHash('sha256').update(JSON.stringify(value ?? null)).digest('hex').slice(0, 16);
const count = value => (Number.isSafeInteger(value) && value >= 0 ? value : null);

// Claude Code starts `system` with a metadata block (`x-anthropic-billing-header: ...`) that is
// not part of the prompt and can differ per request, so neither the lane nor the "did the system
// prompt change" check may look at it.
const BILLING_HEADER = /^\s*x-anthropic-billing-header\b/i;
const blockText = block => (typeof block === 'string' ? block : typeof block?.text === 'string' ? block.text : '');
function promptBlocks(system) {
  return (Array.isArray(system) ? system : [system]).map(blockText).filter(text => text && !BILLING_HEADER.test(text));
}
// The first two prompt blocks (identity and role) tell a main agent from a subagent.
const laneSignature = system => promptBlocks(system).slice(0, 2).map(text => text.slice(0, 200));

export function createLaneObserver({ maxLanes = 64, ttlMs = 60 * 60 * 1000, now = Date.now } = {}) {
  const lanes = new Map();

  function prune(time) {
    for (const [key, lane] of lanes) if (time - lane.at > ttlMs) lanes.delete(key);
    while (lanes.size > maxLanes) lanes.delete(lanes.keys().next().value);
  }

  function observe({ session, system, tools, model, messages, usage }) {
    if (typeof session !== 'string' || !SESSION_ID.test(session)) return [];
    const time = now();
    prune(time);
    // A subagent shares the session id but is expected to start with a different prompt, so the
    // pair keeps each agent's cache history apart.
    const key = `${session.toLowerCase()}|${hash(laneSignature(system))}`;
    const input = count(usage?.input_tokens);
    const read = count(usage?.cache_read_input_tokens);
    const write = count(usage?.cache_creation_input_tokens);
    const total = input === null ? null : input + (read ?? 0) + (write ?? 0);
    const count_ = Number.isSafeInteger(messages) ? messages : null;
    const now_ = { systemHash: hash(promptBlocks(system)), toolsHash: hash(tools), model: typeof model === 'string' ? model : null };
    const before = lanes.get(key);
    const events = [];
    if (before) {
      const compacted = count_ !== null && before.messages !== null && count_ < before.messages;
      if (!compacted && read !== null && before.cacheRead !== null) {
        const drop = before.cacheRead - read;
        if (drop >= CACHE_DROP_FLOOR && drop > before.cacheRead * CACHE_DROP_RATIO) {
          const cause = before.toolsHash !== now_.toolsHash ? 'tools_changed'
            : before.systemHash !== now_.systemHash ? 'system_changed'
            : before.model !== now_.model ? 'model_changed'
            : time - before.at > CACHE_TTL_MS ? 'ttl' : 'unknown';
          events.push({ kind: 'cache_break', fields: { cause, previous_tokens: before.cacheRead, tokens: read } });
        }
      }
      if (!compacted && count_ !== null && before.messages !== null && count_ > before.messages
          && total !== null && before.total !== null
          && total < before.total * REGRESSION_RATIO && before.total - total >= REGRESSION_FLOOR) {
        events.push({ kind: 'context_regression', fields: { previous_tokens: before.total, tokens: total,
          messages_before: before.messages, messages: count_ } });
      }
    }
    lanes.delete(key); // re-insert so the oldest lane is the first to go
    lanes.set(key, { ...now_, messages: count_, at: time,
      total: total ?? (before && !(count_ !== null && before.messages !== null && count_ < before.messages) ? before.total : null),
      cacheRead: read ?? (before ? before.cacheRead : null) });
    prune(time);
    return events;
  }

  return { observe, size: () => lanes.size };
}
