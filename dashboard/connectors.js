
// The connector page lists the local MCP servers this machine may hand to an agent.
// Everything it renders comes from /api/mcp, which returns definitions without
// environment values or argument text: the page can edit a connector but cannot show a
// forwarded secret back to the browser.
const MCP_TEXT = {
  manifest_invalid: '커넥터 정의가 올바르지 않습니다', manifest_unreadable: '커넥터 파일을 읽지 못했습니다',
  manifest_too_large: '커넥터 파일이 너무 큽니다', manifest_busy: '다른 편집이 진행 중입니다. 잠시 후 다시 시도하세요',
  server_exists: '같은 이름의 커넥터가 이미 있습니다', server_not_found: '커넥터를 찾지 못했습니다',
  server_disabled: '사용 중지된 커넥터입니다. 먼저 사용으로 바꾸세요',
  command_not_found: '실행 파일을 찾지 못했습니다. PATH나 절대 경로를 확인하세요',
  command_quoting_unsupported: '인수에 cmd가 해석하는 문자(& | < > ^ %)가 있습니다',
  env_missing: '전달할 환경 변수가 이 대시보드 환경에 없습니다',
  mcp_spawn_failed: '서버를 시작하지 못했습니다', mcp_timeout: '시간 초과 — 서버가 응답하지 않습니다',
  mcp_protocol_error: 'MCP 응답 형식이 올바르지 않습니다', mcp_output_too_large: '서버 응답이 너무 큽니다',
  mcp_exited: '서버가 응답 전에 종료되었습니다', mcp_rpc_error: '서버가 오류를 반환했습니다',
  mcp_tool_not_found: '서버가 광고하지 않은 도구입니다', mcp_tool_invalid: '도구 이름 형식이 올바르지 않습니다',
  mcp_arguments_invalid: '인수는 JSON 객체여야 합니다', mcp_arguments_too_large: '인수가 너무 큽니다',
  mcp_message_too_large: '요청이 너무 큽니다', mcp_busy: '다른 검사가 실행 중입니다. 잠시 후 다시 시도하세요',
  mcp_failed: '커넥터 작업에 실패했습니다', rate_limited: '요청이 너무 많습니다. 잠시 후 다시 시도하세요',
  token_required: '쓰기 토큰이 없습니다. 런처가 출력한 #token=… 주소로 접속하세요',
  unknown_action: '알 수 없는 요청입니다', invalid_payload: '요청 형식 오류',
};
const MCP_DETAIL_TEXT = {
  json: 'JSON 형식', root: '최상위 형식', version: 'version 값', servers: 'servers 목록',
  name: '이름', command: '명령', enabled: '사용 여부', timeout_s: '제한 시간', env_name: '환경 변수 이름',
  apply_to_sessions: '세션 전달 값', json: 'JSON 형식', root: '최상위 형식', version: 'version 값',
  servers: 'servers 목록',
};

let CONNECTORS = [], EDITING = null, PROBING = false;

function mcpError(result) {
  const code = (result && result.error) || 'mcp_failed';
  const text = MCP_TEXT[code] || code;
  const detail = result && result.detail ? ' · ' + (MCP_DETAIL_TEXT[result.detail] || result.detail) : '';
  return text + detail;
}
function mcpStatusText(id, text, isError) {
  const node = document.getElementById(id);
  if (!node) return;
  node.textContent = text;
  node.classList.toggle('error', isError === true);
}
function mcpValue(id) {
  const node = document.getElementById(id);
  return node ? String(node.value || '') : '';
}
async function mcpRequest(body) {
  try {
    const response = await fetch('/api/mcp', {method: 'POST', cache: 'no-store',
      headers: {'content-type': 'application/json', 'x-dashboard-token': TOKEN},
      body: JSON.stringify(body)});
    let data = {};
    try { data = await response.json(); } catch (error) {}
    if (!response.ok && !data.error) data.error = response.status === 429 ? 'rate_limited' : 'mcp_failed';
    return data;
  } catch (error) {
    return {error: 'mcp_failed'};
  }
}

function renderConnectors(data) {
  CONNECTORS = Array.isArray(data && data.servers) ? data.servers : [];
  const enabled = CONNECTORS.filter(server => server.enabled).length;
  mcpStatusText('connectors-status', CONNECTORS.length
    ? CONNECTORS.length + '개 · 사용 ' + enabled + '개 · ' + (data.manifest || 'openclaude.mcp.json')
    : '등록된 커넥터가 없습니다. 아래에서 추가하세요.');
  const list = document.getElementById('connectors-list');
  if (list) list.innerHTML = CONNECTORS.map(connectorCard).join('');
  const apply = document.getElementById('connectors-apply');
  if (apply) apply.checked = data.apply_to_sessions === true;
  const picker = document.getElementById('connector-tools-server');
  if (picker) {
    const previous = picker.value;
    picker.innerHTML = '<option value="">선택하세요</option>' + CONNECTORS.map(server =>
      `<option value="${esc(server.name)}"${server.name === previous ? ' selected' : ''}>${esc(server.name)}${server.enabled ? '' : ' (중지)'}</option>`).join('');
  }
  const call = document.getElementById('connector-call');
  if (call) call.disabled = CONNECTORS.length === 0;
}

function connectorCard(server) {
  const tone = !server.resolved ? '<span class="pill pill-bad">실행 파일 없음</span>'
    : server.enabled ? '<span class="pill pill-ok">사용</span>' : '<span class="pill pill-mute">중지</span>';
  const env = server.env_names && server.env_names.length ? ' · 환경 ' + server.env_names.map(esc).join(', ') : '';
  return `<article class="connector" data-name="${esc(server.name)}">
    <header class="connector-h"><h3>${esc(server.name)}</h3>${tone}</header>
    ${server.description ? `<p class="hint">${esc(server.description)}</p>` : ''}
    <div class="connector-meta">
      ${kv('명령', esc(server.command), true)}
      ${kv('인수·환경', '인수 ' + Number(server.arg_count || 0) + '개' + env)}
      ${server.error ? kv('확인', esc(MCP_TEXT[server.error] || server.error)) : ''}
    </div>
    <div class="connector-actions">
      <button class="btn btn-sm" type="button" data-act="probe">도구 보기</button>
      <button class="btn btn-sm btn-ghost" type="button" data-act="edit">편집</button>
      <button class="btn btn-sm btn-ghost" type="button" data-act="toggle">${server.enabled ? '사용 중지' : '사용'}</button>
      <button class="btn btn-sm btn-ghost" type="button" data-act="remove">삭제</button>
    </div>
  </article>`;
}

async function loadConnectors(refresh) {
  const status = document.getElementById('connectors-status');
  if (status && refresh) status.textContent = '다시 불러오는 중…';
  try {
    const response = await fetch('/api/mcp', {cache: 'no-store', headers: {'x-dashboard-token': TOKEN}});
    const data = await response.json().catch(() => ({}));
    if (!response.ok || data.error) { mcpStatusText('connectors-status', mcpError(data), true); return; }
    renderConnectors(data);
  } catch (error) {
    mcpStatusText('connectors-status', '대시보드 연결을 확인한 뒤 새로고침하세요.', true);
  }
}

function resetConnectorForm() {
  EDITING = null;
  for (const [id, value] of [['connector-name', ''], ['connector-command', ''], ['connector-args', ''],
                             ['connector-env', ''], ['connector-description', ''], ['connector-timeout', '20']]) {
    const node = document.getElementById(id);
    if (node) node.value = value;
  }
  const enabled = document.getElementById('connector-enabled');
  if (enabled) enabled.checked = true;
  const title = document.getElementById('connector-form-title');
  if (title) title.textContent = '커넥터 추가·편집';
  const hint = document.getElementById('connector-args-hint');
  if (hint) hint.textContent = '편집 중 비워 두면 기존 인수를 유지합니다.';
  mcpStatusText('connector-form-status', '');
}

function fillConnectorForm(server) {
  EDITING = server.name;
  const values = {name: server.name, command: server.command, args: '', env: '',
                  description: server.description || '', timeout: String(server.timeout_s || 20)};
  for (const [field, value] of Object.entries(values)) {
    const node = document.getElementById('connector-' + field);
    if (node) node.value = value;
  }
  const enabled = document.getElementById('connector-enabled');
  if (enabled) enabled.checked = server.enabled === true;
  const title = document.getElementById('connector-form-title');
  if (title) title.textContent = server.name + ' 편집';
  const hint = document.getElementById('connector-args-hint');
  if (hint) hint.textContent = '인수 ' + Number(server.arg_count || 0) + '개를 유지하려면 비워 두세요.';
  const status = document.getElementById('connector-form-status');
  if (status) status.textContent = '';
  const target = document.getElementById('connector-form-title');
  if (target && target.scrollIntoView) target.scrollIntoView({behavior: 'smooth', block: 'start'});
}

function parseEnv(text) {
  const values = {};
  for (const line of text.split(/\r?\n/)) {
    if (!line.trim()) continue;
    const at = line.indexOf('=');
    if (at <= 0) throw new Error('환경 변수는 KEY=VALUE 형식이어야 합니다: ' + line.trim());
    values[line.slice(0, at).trim()] = line.slice(at + 1).trim();
  }
  return values;
}

async function saveConnector() {
  const name = mcpValue('connector-name').trim();
  const command = mcpValue('connector-command').trim();
  const timeout = Number(mcpValue('connector-timeout').trim() || '20');
  const entry = {name, command, description: mcpValue('connector-description').trim(), timeout_s: timeout};
  const args = mcpValue('connector-args').split(/\r?\n/).map(line => line.trim()).filter(Boolean);
  if (args.length || !EDITING) entry.args = args;
  const envText = mcpValue('connector-env');
  if (envText.trim()) {
    try { entry.env = parseEnv(envText); } catch (error) {
      mcpStatusText('connector-form-status', error.message, true);
      return;
    }
  } else if (!EDITING) {
    entry.env = {};
  }
  const enabled = document.getElementById('connector-enabled');
  entry.enabled = enabled ? enabled.checked === true : true;
  const result = await mcpRequest(EDITING ? {action: 'update', name: EDITING, entry} : {action: 'add', entry});
  if (result.error) { mcpStatusText('connector-form-status', mcpError(result), true); return; }
  toast('ok', (EDITING ? '커넥터를 수정했습니다: ' : '커넥터를 추가했습니다: ') + name);
  resetConnectorForm();
  renderConnectors(result);
}

async function setSessionConnectors(enabled) {
  const box = document.getElementById('connectors-apply');
  const result = await mcpRequest({action: 'session', enabled: enabled === true});
  if (result.error) {
    if (box) box.checked = !box.checked;
    toast('warn', mcpError(result));
    return;
  }
  renderConnectors(result);
  toast('ok', enabled ? '새 세션에 커넥터를 전달합니다' : '세션에서 커넥터를 사용하지 않습니다');
}

async function connectorAction(name, act) {
  const server = CONNECTORS.find(item => item.name === name);
  if (!server) return;
  if (act === 'remove' && !window.confirm('커넥터 정의를 삭제할까요? 서버 프로그램 자체는 지우지 않습니다.')) return;
  const result = act === 'toggle'
    ? await mcpRequest({action: 'toggle', name, enabled: !server.enabled})
    : await mcpRequest({action: 'remove', name});
  if (result.error) { toast('warn', mcpError(result)); return; }
  toast('ok', act === 'toggle' ? (server.enabled ? '사용 중지했습니다: ' : '사용으로 바꿨습니다: ') + name
                               : '삭제했습니다: ' + name);
  if (act === 'remove' && EDITING === name) resetConnectorForm();
  renderConnectors(result);
}

function renderToolList(probe) {
  const host = document.getElementById('connector-tools');
  if (!host) return;
  const tools = (probe && probe.tools) || [];
  host.innerHTML = tools.length
    ? tools.map(tool => `<span class="pill pill-mute" title="${esc(tool.description || '')}">${esc(tool.name)}</span>`).join('')
    : '<p class="hint">서버가 광고한 도구가 없습니다.</p>';
  const select = document.getElementById('connector-tool');
  if (select) select.innerHTML = tools.map(tool => `<option value="${esc(tool.name)}">${esc(tool.name)}</option>`).join('');
  const call = document.getElementById('connector-call');
  if (call) call.disabled = tools.length === 0;
}

async function probeConnector(name, refresh) {
  if (!name || PROBING) return;
  PROBING = true;
  const picker = document.getElementById('connector-tools-server');
  if (picker && picker.value !== name) picker.value = name;
  mcpStatusText('connector-tools-status', '서버를 시작해 도구 목록을 확인하는 중…');
  renderToolList({tools: []});
  try {
    const result = await mcpRequest({action: 'probe', name, refresh: refresh === true});
    const probe = result.probe || {};
    if (!result.ok) {
      mcpStatusText('connector-tools-status', mcpError({error: probe.error, detail: probe.detail}), true);
      renderToolList({tools: []});
      return;
    }
    const server = probe.server || {};
    mcpStatusText('connector-tools-status',
      (server.name ? server.name + (server.version ? ' ' + server.version : '') + ' · ' : '') +
      '도구 ' + (probe.tools || []).length + '개 · ' + Number(probe.elapsed_ms || 0) + 'ms' +
      (probe.cached ? ' · 캐시된 결과 (다시 확인으로 갱신)' : ''));
    renderToolList(probe);
  } finally {
    PROBING = false;
  }
}

async function callConnectorTool() {
  const name = mcpValue('connector-tools-server');
  const tool = mcpValue('connector-tool');
  if (!name || !tool) { mcpStatusText('connector-call-status', '커넥터와 도구를 선택하세요.', true); return; }
  let args;
  try {
    args = JSON.parse(mcpValue('connector-arguments') || '{}');
  } catch (error) {
    mcpStatusText('connector-call-status', '인수가 JSON 형식이 아닙니다.', true);
    return;
  }
  if (!args || typeof args !== 'object' || Array.isArray(args)) {
    mcpStatusText('connector-call-status', '인수는 JSON 객체여야 합니다.', true);
    return;
  }
  const output = document.getElementById('connector-call-result');
  mcpStatusText('connector-call-status', '호출 중…');
  const result = await mcpRequest({action: 'call', name, tool, arguments: args});
  if (!result.ok) {
    mcpStatusText('connector-call-status', mcpError(result), true);
    if (output) output.hidden = true;
    return;
  }
  const call = result.call || {};
  mcpStatusText('connector-call-status', call.isError
    ? '도구가 오류를 반환했습니다' : '도구 호출 완료' + (call.truncated ? ' · 결과가 잘렸습니다' : ''));
  if (output) {
    output.textContent = call.text || '(텍스트 결과 없음)';
    output.hidden = false;
    output.classList.toggle('error', call.isError === true);
  }
}

document.addEventListener('click', event => {
  const button = event.target.closest('#connectors-list [data-act]');
  if (!button) return;
  const card = button.closest('[data-name]');
  const name = card && card.dataset.name;
  const act = button.dataset.act;
  if (act === 'edit') {
    const server = CONNECTORS.find(item => item.name === name);
    if (server) fillConnectorForm(server);
  } else if (act === 'probe') {
    probeConnector(name);
  } else {
    connectorAction(name, act);
  }
});
if (document.getElementById('connectors-status')) loadConnectors();
const connectorStamp = document.getElementById('stamp');
if (connectorStamp) connectorStamp.textContent = 'MCP 커넥터 정의와 도구를 관리합니다';
