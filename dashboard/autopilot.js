
// The autopilot page decides whether a queued trigger task may run without a human.
// Everything it shows comes from /api/autopilot: the two gates, the durable daily budget,
// the queue and the single-use approvals. "계획" never runs anything; "실행" starts a paid
// CLI and is only enabled when both gates are open and the plan says allowed.
const AUTOPILOT_TEXT = {
  autopilot_disabled: '정책이 사용 중지되어 있습니다',
  autopilot_not_armed: '환경 변수 OPENCLAUDE_AUTOPILOT=1 이 없습니다',
  autopilot_budget_exhausted: '오늘 실행 한도를 다 썼습니다',
  autopilot_too_soon: '마지막 실행에서 최소 간격이 지나지 않았습니다',
  autopilot_trigger_not_allowed: '허용 목록에 없는 트리거입니다',
  autopilot_approval_required: '승인이 필요합니다',
  autopilot_approval_stale: '승인이 만료되었거나 이미 사용되었습니다',
  autopilot_timeout: '제한 시간을 넘겨 결과를 확정할 수 없습니다',
  autopilot_failed: '실행이 실패했습니다',
  autopilot_task_active: '이 작업은 이미 실행 기록이 있어 다시 실행하지 않습니다',
  autopilot_runner_unavailable: 'claude 실행 파일을 찾지 못했습니다. 작업과 승인은 그대로 남아 있습니다',
  autopilot_inbox_unavailable: '대기열 파일을 갱신하지 못해 실행하지 않았습니다',
  autopilot_plan_missing: '계획을 아직 계산하지 않았습니다',
  policy_invalid: '정책 값이 올바르지 않습니다', manifest_invalid: '정책 파일이 올바르지 않습니다',
  manifest_unreadable: '정책 파일을 읽지 못했습니다', manifest_too_large: '정책 파일이 너무 큽니다',
  manifest_busy: '다른 편집이 진행 중입니다. 잠시 후 다시 시도하세요',
  approval_invalid: '승인 값이 올바르지 않습니다', task_invalid: '대기열 작업이 올바르지 않습니다',
  task_not_found: '대기열에서 작업을 찾지 못했습니다', storage_unavailable: '실행 기록 파일을 열지 못했습니다',
  runner_unavailable: '실행기를 시작하지 못했습니다', runner_invalid: '실행기 결과 형식이 올바르지 않습니다',
  rate_limited: '실행 요청이 너무 많습니다. 잠시 후 다시 시도하세요',
  token_required: '쓰기 토큰이 없습니다. 런처가 출력한 #token=… 주소로 접속하세요',
  unknown_action: '알 수 없는 요청입니다', invalid_payload: '요청 형식 오류',
};
const AUTOPILOT_DETAIL_TEXT = {
  task_id: '작업 ID', by: '승인자', minutes: '승인 유효 시간', policy: '정책',
  enabled: '사용 여부', max_runs_per_day: '하루 최대 실행', min_minutes_between_runs: '최소 간격',
  max_tasks_per_tick: '한 번에 최대 작업', timeout_seconds: '제한 시간', max_output_chars: '출력 길이',
  allowed_triggers: '허용 트리거', require_approval: '승인 필요', version: 'version 값',
  by_type: '승인자', by_empty: '승인자', by_invalid: '승인자', minutes_type: '승인 유효 시간',
  minutes_range: '승인 유효 시간',
};

let AUTOPILOT_DATA = null, AUTOPILOT_PLAN = null;

function autopilotCodeText(code) {
  return code ? (AUTOPILOT_TEXT[code] || code) : '';
}
function autopilotError(result) {
  const code = (result && (result.error || result.code)) || 'autopilot_failed';
  const detail = result && result.detail
    ? ' · ' + (AUTOPILOT_DETAIL_TEXT[result.detail] || result.detail) : '';
  return (AUTOPILOT_TEXT[code] || code) + detail;
}
function autopilotStatus(id, text, isError) {
  const node = document.getElementById(id);
  if (!node) return;
  node.textContent = text;
  node.classList.toggle('error', isError === true);
}
function autopilotValue(id) {
  const node = document.getElementById(id);
  return node ? String(node.value || '') : '';
}
function autopilotChecked(id) {
  const node = document.getElementById(id);
  return node ? node.checked === true : false;
}
async function autopilotRequest(body) {
  try {
    const response = await fetch('/api/autopilot', {method: 'POST', cache: 'no-store',
      headers: {'content-type': 'application/json', 'x-dashboard-token': TOKEN},
      body: JSON.stringify(body)});
    let data = {};
    try { data = await response.json(); } catch (error) {}
    if (!response.ok && !data.error) data.error = response.status === 429 ? 'rate_limited' : 'autopilot_failed';
    return data;
  } catch (error) {
    return {error: 'autopilot_failed'};
  }
}

// The two gates are independent; the first closed one explains why nothing can run.
function autopilotGateReason(data) {
  if (!data || data.enabled !== true) return 'autopilot_disabled';
  if (data.armed !== true) return 'autopilot_not_armed';
  if (Number(data.remaining_today) <= 0) return 'autopilot_budget_exhausted';
  const earliest = data.next_earliest ? Date.parse(data.next_earliest) : NaN;
  if (Number.isFinite(earliest) && earliest > Date.now() + 1000) return 'autopilot_too_soon';
  return null;
}

function autopilotPlanRow(taskId) {
  const rows = (AUTOPILOT_PLAN && AUTOPILOT_PLAN.tasks) || [];
  return rows.find(row => row.task_id === taskId) || null;
}
// The refusal code a disabled 실행 button states in its title, or null when it may run.
// The plan is the authority on everything beyond the two gates, so the browser never
// re-derives the budget and cannot disagree with the server about it.
function autopilotRunState(taskId) {
  if (!AUTOPILOT_DATA || AUTOPILOT_DATA.enabled !== true) return 'autopilot_disabled';
  if (AUTOPILOT_DATA.armed !== true) return 'autopilot_not_armed';
  const row = autopilotPlanRow(taskId);
  if (!row) return 'autopilot_plan_missing';
  return row.allowed === true ? null : (row.code || 'autopilot_failed');
}

function renderAutopilotGate(data) {
  const reason = autopilotGateReason(data);
  const pill = document.getElementById('autopilot-gate-pill');
  if (pill) {
    pill.textContent = reason ? '실행 불가' : '실행 가능';
    pill.className = 'pill ' + (reason ? 'pill-warn' : 'pill-ok');
  }
  const text = document.getElementById('autopilot-gate-text');
  if (text) {
    const parts = ['정책 ' + (data && data.enabled === true ? '사용' : '중지'),
                   'OPENCLAUDE_AUTOPILOT ' + (data && data.armed === true ? '설정됨' : '설정 안 됨')];
    if (reason) parts.push(autopilotCodeText(reason) + ' (' + reason + ')');
    text.textContent = parts.join(' · ');
    text.classList.toggle('error', Boolean(reason));
  }
}

function renderAutopilotBudget(data) {
  const set = (id, value) => {
    const node = document.getElementById(id);
    if (node) node.textContent = value;
  };
  set('autopilot-used', num(data && data.used_today));
  set('autopilot-remaining', num(data && data.remaining_today));
  const next = data && data.next_earliest ? new Date(data.next_earliest).toLocaleString() : '—';
  set('autopilot-next', next);
}

function renderAutopilotQueue(tasks) {
  const list = document.getElementById('autopilot-queue');
  if (!list) return;
  const rows = Array.isArray(tasks) ? tasks : [];
  list.innerHTML = rows.length ? rows.map(autopilotTaskCard).join('')
    : '<p class="hint">대기 중인 작업이 없습니다.</p>';
}

function autopilotTaskCard(task) {
  const blocked = autopilotRunState(task.id);
  const row = autopilotPlanRow(task.id);
  const plan = row
    ? `<span class="pill ${row.allowed === true ? 'pill-ok' : 'pill-warn'}" title="${esc(row.code || '')}">${row.allowed === true ? '계획 허용' : esc(autopilotCodeText(row.code))}</span>`
    : '<span class="pill pill-mute">계획 없음</span>';
  const disabled = blocked
    ? ` disabled title="${esc(autopilotCodeText(blocked) + ' (' + blocked + ')')}"` : '';
  return `<article class="connector" data-autopilot-task="${esc(task.id)}">
    <header class="connector-h"><div><h3>${esc(task.title || task.trigger || task.id)}</h3>
      <span class="pill pill-mute">${esc(task.trigger || '?')}</span> ${plan}</div></header>
    <div class="connector-meta">
      ${kv('작업 ID', esc(task.id), true)}
      ${kv('슬롯', esc(task.slot || '—'))}
      ${kv('지시 미리보기', esc(task.prompt || '—'))}
    </div>
    <div class="connector-actions">
      <button class="btn btn-sm btn-ghost" type="button" onclick="planAutopilotTask('${esc(task.id)}')">계획</button>
      <button class="btn btn-sm" type="button" onclick="runAutopilotTask('${esc(task.id)}')"${disabled}>실행</button>
    </div>
  </article>`;
}

function renderAutopilotApprovals(view) {
  const list = document.getElementById('autopilot-approvals');
  if (!list) return;
  const records = view && Array.isArray(view.pending_approvals) ? view.pending_approvals : [];
  list.innerHTML = records.length ? records.map(autopilotApprovalCard).join('')
    : '<p class="hint">대기 중인 승인이 없습니다.</p>';
  const status = document.getElementById('autopilot-approval-status');
  if (status) {
    status.textContent = records.length ? '사용 대기 승인 ' + records.length + '건' : '';
    status.classList.remove('error');
  }
}

function autopilotApprovalCard(record) {
  const expires = record.expires_at ? new Date(Number(record.expires_at) * 1000).toLocaleString() : '—';
  return `<article class="connector" data-approval-task="${esc(record.task_id)}">
    <header class="connector-h"><h3>${esc(record.task_id)}</h3>
      <span class="pill pill-ok">승인됨</span></header>
    <div class="connector-meta">
      ${kv('승인자', esc(record.by || '—'))}
      ${kv('만료', esc(expires))}
    </div>
    <div class="connector-actions">
      <button class="btn btn-sm btn-ghost" type="button" onclick="revokeAutopilot('${esc(record.task_id)}')">승인 취소</button>
    </div>
  </article>`;
}

function renderAutopilotPolicy(policy) {
  const document_ = policy || {};
  const set = (id, value) => {
    const node = document.getElementById(id);
    if (node) node.value = value === null || value === undefined ? '' : String(value);
  };
  const check = (id, value) => {
    const node = document.getElementById(id);
    if (node) node.checked = value === true;
  };
  check('ap-enabled', document_.enabled);
  set('ap-max-runs', document_.max_runs_per_day);
  set('ap-interval', document_.min_minutes_between_runs);
  set('ap-tasks', document_.max_tasks_per_tick);
  set('ap-timeout', document_.timeout_seconds);
  check('ap-require-approval', document_.require_approval);
  set('ap-allowed-triggers', Array.isArray(document_.allowed_triggers)
    ? document_.allowed_triggers.join(', ') : '');
}

function renderAutopilot(data) {
  if (!data || data.error) {
    autopilotStatus('autopilot-status', autopilotError(data), true);
    return;
  }
  AUTOPILOT_DATA = data;
  renderAutopilotGate(data);
  renderAutopilotBudget(data);
  renderAutopilotPolicy(data.policy);
  renderAutopilotApprovals(data);
  renderAutopilotQueue(data.queue);
  const queue = Array.isArray(data.queue) ? data.queue : [];
  autopilotStatus('autopilot-queue-status', queue.length
    ? '대기 ' + queue.length + '개 · 계획 계산 중…' : '대기 중인 작업이 없습니다.');
}

async function loadAutopilot(verbose) {
  autopilotStatus('autopilot-status', '불러오는 중…');
  try {
    const response = await fetch('/api/autopilot', {cache: 'no-store',
      headers: {'x-dashboard-token': TOKEN}});
    const data = await response.json().catch(() => ({}));
    if (!response.ok || data.error) {
      autopilotStatus('autopilot-status', autopilotError(data), true);
      return data;
    }
    AUTOPILOT_PLAN = null;
    renderAutopilot(data);
    await planAutopilot(false);
    if (verbose) toast('ok', '오토파일럿 상태를 새로 읽었습니다');
    return data;
  } catch (error) {
    autopilotStatus('autopilot-status', '대시보드 연결을 확인한 뒤 새로고침하세요.', true);
  }
}

async function planAutopilot(verbose) {
  const data = await autopilotRequest({action: 'plan'});
  if (data.error) {
    autopilotStatus('autopilot-queue-status', autopilotError(data), true);
    return data;
  }
  AUTOPILOT_PLAN = data;
  if (data.queue) renderAutopilotQueue(data.queue);
  const tasks = Array.isArray(data.tasks) ? data.tasks : [];
  const allowed = tasks.filter(row => row.allowed === true).length;
  autopilotStatus('autopilot-queue-status', tasks.length
    ? '대기 ' + tasks.length + '개 · 실행 가능 ' + allowed + '개 · 거부 ' + (tasks.length - allowed) + '개'
    : '대기 중인 작업이 없습니다.');
  if (verbose) toast('ok', allowed ? allowed + '개 작업이 실행 가능합니다' : '지금 실행 가능한 작업이 없습니다');
  return data;
}

async function planAutopilotTask(taskId) {
  const data = await planAutopilot(false);
  if (data.error) return data;
  const row = autopilotPlanRow(taskId);
  if (!row) { toast('warn', '대기열에서 작업을 찾지 못했습니다'); return data; }
  toast(row.allowed === true ? 'ok' : 'warn',
        row.allowed === true ? taskId + ' 실행을 허용합니다' : taskId + ' · ' + autopilotCodeText(row.code));
  return data;
}

async function runAutopilotTask(taskId) {
  if (!window.confirm(taskId + ' 작업을 지금 실행할까요? 실제 과금이 발생할 수 있습니다.')) return;
  autopilotStatus('autopilot-status', '실행 중…');
  const data = await autopilotRequest({action: 'run', task_id: taskId});
  if (data.error) {
    autopilotStatus('autopilot-status', autopilotError(data), true);
    toast('warn', autopilotError(data));
    return data;
  }
  if (data.allowed !== true) {
    autopilotStatus('autopilot-status', autopilotError(data), true);
    toast('warn', autopilotError(data));
  } else if (data.state === 'OK') {
    toast('ok', '실행했습니다: ' + taskId);
  } else {
    toast('warn', '실행 결과 ' + data.state + ' · ' + autopilotError(data));
  }
  await loadAutopilot(false);
  return data;
}

async function approveAutopilot() {
  const taskId = autopilotValue('autopilot-approve-id').trim();
  const by = autopilotValue('autopilot-approver').trim();
  if (!taskId || !by) {
    autopilotStatus('autopilot-approval-status', '작업 ID와 승인자를 입력하세요.', true);
    return;
  }
  const data = await autopilotRequest({action: 'approve', task_id: taskId, by});
  if (data.error) {
    autopilotStatus('autopilot-approval-status', autopilotError(data), true);
    return data;
  }
  const id = document.getElementById('autopilot-approve-id');
  if (id) id.value = '';
  AUTOPILOT_PLAN = null;
  renderAutopilot(data);
  autopilotStatus('autopilot-approval-status', taskId + ' 승인을 기록했습니다.');
  toast('ok', taskId + ' 승인을 기록했습니다');
  await planAutopilot(false);
  return data;
}

async function revokeAutopilot(taskId) {
  if (!window.confirm(taskId + ' 승인을 취소할까요?')) return;
  const data = await autopilotRequest({action: 'revoke', task_id: taskId});
  if (data.error) {
    autopilotStatus('autopilot-approval-status', autopilotError(data), true);
    return data;
  }
  AUTOPILOT_PLAN = null;
  renderAutopilot(data);
  autopilotStatus('autopilot-approval-status',
                  data.revoked ? taskId + ' 승인을 취소했습니다.' : taskId + ' 승인이 없었습니다.');
  await planAutopilot(false);
  return data;
}

async function saveAutopilotPolicy() {
  const policy = {
    enabled: autopilotChecked('ap-enabled'),
    max_runs_per_day: Number(autopilotValue('ap-max-runs') || 0),
    min_minutes_between_runs: Number(autopilotValue('ap-interval') || 0),
    max_tasks_per_tick: Number(autopilotValue('ap-tasks') || 0),
    timeout_seconds: Number(autopilotValue('ap-timeout') || 0),
    require_approval: autopilotChecked('ap-require-approval'),
    allowed_triggers: autopilotValue('ap-allowed-triggers')
      .split(',').map(name => name.trim()).filter(Boolean),
  };
  autopilotStatus('autopilot-policy-status', '저장 중…');
  const data = await autopilotRequest({action: 'policy', policy});
  if (data.error) {
    autopilotStatus('autopilot-policy-status', autopilotError(data), true);
    return data;
  }
  AUTOPILOT_PLAN = null;
  renderAutopilot(data);
  autopilotStatus('autopilot-policy-status', '저장했습니다.');
  toast('ok', '오토파일럿 정책을 저장했습니다');
  await planAutopilot(false);
  return data;
}

document.addEventListener('DOMContentLoaded', () => { loadAutopilot(false); });
