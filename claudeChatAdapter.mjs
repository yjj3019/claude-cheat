// SPDX-License-Identifier: MIT
// Messages <-> chat/completions, for a Local server that serves a model on chat/completions only.
// Replies are requested whole (stream: false), so the proxy validates them like any Messages reply.

const textOf = content => typeof content === 'string' ? content
  : (content ?? []).filter(block => block?.type === 'text').map(block => block.text).join('\n');

function part(block) {
  if (block.type === 'text') return { type: 'text', text: block.text };
  if (block.type === 'image' && block.source?.type === 'base64')
    return { type: 'image_url', image_url: { url: `data:${block.source.media_type};base64,${block.source.data}` } };
  if (block.type === 'image' && block.source?.type === 'url') return { type: 'image_url', image_url: { url: block.source.url } };
  if (block.type === 'document' && block.source?.type === 'text') return { type: 'text', text: block.source.data };
  throw new Error(`chat/completions cannot carry this ${block.type} block`);
}

// Text alone stays a plain string: some chat templates accept nothing else.
const joined = parts => parts.every(item => item.type === 'text') ? parts.map(item => item.text).join('\n') : parts;

function chatMessages(message) {
  const blocks = typeof message.content === 'string' ? [{ type: 'text', text: message.content }] : message.content;
  if (message.role === 'system') return [{ role: 'system', content: textOf(blocks) }];
  if (message.role === 'assistant') {
    const calls = blocks.filter(block => block.type === 'tool_use').map(block => ({ id: block.id, type: 'function',
      function: { name: block.name, arguments: JSON.stringify(block.input ?? {}) } }));
    const text = textOf(blocks);
    return text || calls.length ? [{ role: 'assistant', content: text || null, ...(calls.length && { tool_calls: calls }) }] : [];
  }
  // Tool answers must directly follow the calls, so they go before the rest of the user turn.
  const results = [], rest = [];
  for (const block of blocks) {
    if (block.type !== 'tool_result') { rest.push(part(block)); continue; }
    const inner = typeof block.content === 'string' ? [{ type: 'text', text: block.content }] : (block.content ?? []);
    const text = inner.map(item => item.type === 'text' ? item.text : item.type === 'tool_reference' ? item.tool_name : '').filter(Boolean).join('\n');
    results.push({ role: 'tool', tool_call_id: block.tool_use_id, content: block.is_error ? `Error: ${text}` : text });
    // A tool message carries text only; its images follow in the user turn.
    rest.push(...inner.filter(item => item.type === 'image' || item.type === 'document').map(part));
  }
  return rest.length ? [...results, { role: 'user', content: joined(rest) }] : results;
}

// ``callable`` names the tools loaded so far; a deferred tool is not offered before that.
export function toChatRequest(body, callable) {
  const system = textOf(body.system);
  const offered = (body.tools ?? []).filter(tool => callable ? callable.has(tool.name) : !tool.defer_loading);
  const tools = offered.map(tool => ({ type: 'function', function: { name: tool.name,
    ...(tool.description && { description: tool.description }), parameters: tool.input_schema ?? { type: 'object' } } }));
  const choice = body.tool_choice;
  return { model: body.model, max_tokens: body.max_tokens, stream: false,
    messages: [...(system ? [{ role: 'system', content: system }] : []), ...body.messages.flatMap(chatMessages)],
    ...(body.temperature !== undefined && { temperature: body.temperature }),
    ...(body.top_p !== undefined && { top_p: body.top_p }),
    ...(body.stop_sequences?.length && { stop: body.stop_sequences }),
    ...(tools.length && { tools }),
    ...(tools.length && choice && { tool_choice: choice.type === 'tool' ? { type: 'function', function: { name: choice.name } }
      : choice.type === 'any' ? 'required' : choice.type }),
    ...(tools.length && choice?.disable_parallel_tool_use && { parallel_tool_calls: false }) };
}

const STOP = { stop: 'end_turn', length: 'max_tokens', tool_calls: 'tool_use', content_filter: 'refusal' };

// The model's mistake, not the server's: the proxy treats this wording as a rejected request,
// so the Local circuit stays closed.
const BAD_CALL = 'Invalid tool input';
const named = value => typeof value === 'string' && value.trim() !== '';

function toolUse(call) {
  let input = call?.function?.arguments || {};
  if (typeof input === 'string') {
    try { input = JSON.parse(input); }
    catch { throw new Error(BAD_CALL); }
  }
  if (!named(call?.id) || !named(call.function?.name) || !input || typeof input !== 'object' || Array.isArray(input))
    throw new Error(BAD_CALL);
  return { type: 'tool_use', id: call.id, name: call.function.name, input };
}

export function fromChatReply(reply) {
  const choice = reply?.choices?.[0], message = choice?.message;
  if (!message) throw new Error('chat/completions reply has no message');
  const text = textOf(message.content);
  const content = text ? [{ type: 'text', text }] : [];
  // A reply cut off by the output limit may hold half a call, and a half call must not run.
  const calls = choice.finish_reason === 'length' ? [] : message.tool_calls ?? [];
  content.push(...calls.map(toolUse));
  const cached = reply.usage?.prompt_tokens_details?.cached_tokens ?? 0;
  return { id: String(reply.id ?? 'msg_chat'), type: 'message', role: 'assistant', model: reply.model, content,
    stop_reason: calls.length ? 'tool_use' : STOP[choice.finish_reason] ?? 'end_turn', stop_sequence: null,
    usage: { input_tokens: (reply.usage?.prompt_tokens ?? 0) - cached, output_tokens: reply.usage?.completion_tokens ?? 0,
      ...(cached && { cache_read_input_tokens: cached }) } };
}

export const chatUrlOf = messagesUrl => messagesUrl.replace(/\/messages$/, '/chat/completions');

/** fetch for a chat-only model: takes a serialized Messages request, answers with a Messages reply. */
export async function chatFetch(fetchImpl, messagesUrl, options, callable) {
  const refuse = (status, message) => new Response(JSON.stringify({ type: 'error', error: { type: 'api_error', message } }),
    { status, headers: { 'content-type': 'application/json' } });
  let request;
  try { request = toChatRequest(JSON.parse(options.body), callable); }
  catch (error) { return refuse(422, error.message); }
  const headers = { ...options.headers };
  delete headers['anthropic-version'];
  delete headers['anthropic-beta'];
  const response = await fetchImpl(chatUrlOf(messagesUrl), { ...options, headers, body: JSON.stringify(request) });
  // Errors pass through: their status and wording drive the proxy's retry and overflow handling.
  if (!response.ok) return response;
  try {
    return new Response(JSON.stringify(fromChatReply(await response.json())), { headers: { 'content-type': 'application/json' } });
  } catch (error) {
    options.signal?.throwIfAborted();
    if (error.message === BAD_CALL) throw error;
    return refuse(502, error.message);
  }
}
