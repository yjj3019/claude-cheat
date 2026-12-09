
// The trigger page schedules work that runs while nobody is watching. Everything it shows
// comes from /api/triggers: the schedules, the run ledger counts, and the queue the next
// session will receive. The page never starts a session itself; "지금 틱 실행" only asks the
// scheduler which slots are due.
const TRIGGER_TEXT = {
  manifest_invalid: '트리거 정의가 올바르지 않습니다', manifest_unreadable: '트리거 파일을 읽지 못했습니다',
  manifest_too_large: '트리거 파일이 너무 큽니다', manifest_busy: '다른 편집이 진행 중입니다. 잠시 후 다시 시도하세요',
  trigger_invalid: '트리거 값이 올바르지 않습니다', trigger_exists: '같은 이름의 트리거가 이미 있습니다',
  trigger_not_found: '트리거를 찾지 못했습니다', inbox_unreadable: '대기열 파일을 읽지 못했습니다',
  ledger_unavailable: '발화 기록을 열지 못했습니다', scheduler_failed: '틱을 실행하지 못했습니다',
  storage_unavailable: '발화 기록 파일을 열지 못했습니다', closed: '발화 기록이 닫혔습니다',
  rate_limited: '요청이 너무 많습니다. 잠시 후 다시 시도하세요',
  token_required: '쓰기 토큰이 없습니다. 런처가 출력한 #token=… 주소로 접속하세요',
  unknown_action: '알 수 없는 요청입니다', invalid_payload: '요청 형식 오류',
};
const TRIGGER_DETAIL_TEXT = {
  name: '이름', kind: '종류', at: '시각', days: '요일', every_minutes: '간격',
  enabled: '사용 여부', action: '작업', prompt: '작업 지시', prompt_empty: '작업 지시',
  author: '작성자', last_slot: '마지막 슬롯', version: 'version 값', json: 'JSON 형식',
  root: '최상위 형식', triggers: '트리거 목록', created_at: '생성 시각',
};

let TRIGGERS = [], EDITING_TRIGGER = null;

function triggerError(result) {
  const code = (result && result.error) || 'scheduler_failed';
  const detail = result && result.detail ? ' · ' + (TRIGGER_DETAIL_TEXT[result.detail] || result.detail) : '';
  return (TRIGGER_TEXT[code] || code) + detail;
}
function triggerStatus(id, text, isError) {
  const node = document.getElementById(id);
  if (!node) return;
  node.textContent = text;
  node.classList.toggle('error', isError === true);
}
function triggerValue(id) {
  const node = document.getElementById(id);
  return node ? String(node.value || '') : '';
}
async function triggerRequest(body) {
  try {
    const response = await fetch('/api/triggers', {method: 'POST', cache: 'no-store',
      headers: {'content-type': 'application/json', 'x-dashboard-token': TOKEN},
      body: JSON.stringify(body)});
    let data = {};
    try { data = await response.json(); } catch (error) {}
    if (!response.ok && !data.error) data.error = response.status === 429 ? 'rate_limited' : 'scheduler_failed';
    return data;
  } catch (error) {
    return {error: 'scheduler_failed'};
  }
}

function triggerBadges(trigger) {
  const badges = [trigger.enabled ? '<span class="pill pill-ok">사용</span>' : '<span class="pill pill-mute">중지</span>'];
  badges.push(`<span class="pill pill-mute">${esc(trigger.schedule)}</span>`);
  return badges.join(' ');
}

function triggerCard(trigger) {
  const next = trigger.next_slot ? new Date(trigger.next_slot).toLocaleString() : '중지됨';
  return `<article class="connector-card">
    <header class="connector-head"><div><h3>${esc(trigger.name)}</h3>${triggerBadges(trigger)}</div>
      <div class="connector-actions">
        <button class="btn btn-sm btn-ghost" type="button" onclick="toggleTrigger('${esc(trigger.name)}', ${trigger.enabled ? 'false' : 'true'})">${trigger.enabled ? '중지' : '사용'}</button>
        <button class="btn btn-sm btn-ghost" type="button" onclick="editTrigger('${esc(trigger.name)}')">편집</button>
        <button class="btn btn-sm btn-ghost" type="button" onclick="removeTrigger('${esc(trigger.name)}')">삭제</button>
      </div></header>
    <p class="hint">${esc(trigger.action.title || trigger.name)} · 다음 슬롯 ${esc(next)}</p>
    ${trigger.description ? `<p class="hint">${esc(trigger.description)}</p>` : ''}
    <p class="hint">${esc(trigger.action.prompt)}</p>
  </article>`;
}

// The watchdog is the process that turns a schedule into a fire. A page that only showed
// the next slot could not tell "nothing is due" from "nothing is ticking", so the loop's
// own counters are drawn here.
function renderWatchdog(state) {
  const pill = document.getElementById('trigger-watchdog-pill');
  const text = document.getElementById('trigger-watchdog-text');
  const seconds = Number(state && state.interval_seconds);
  const running = Boolean(state && state.running === true);
  if (pill) {
    pill.className = 'pill ' + (state && state.last_error ? 'pill-bad' : running ? 'pill-ok' : 'pill-mute');
    pill.textContent = running ? seconds + '초마다' : '꺼짐';
  }
  if (!text) return;
  if (!state) {
    text.textContent = '이 대시보드에서는 자동 틱이 시작되지 않았습니다.';
    return;
  }
  const parts = [];
  if (state.last_tick_at) parts.push('마지막 틱 ' + new Date(state.last_tick_at).toLocaleTimeString());
  parts.push('틱 ' + (Number(state.ticks) || 0) + '회 · 발화 ' + (Number(state.fired) || 0)
    + ' · 실행 ' + (Number(state.executed) || 0) + ' · 거절 ' + (Number(state.refused) || 0));
  if (state.last_error) parts.push('오류 ' + state.last_error);
  text.textContent = running
    ? parts.join(' · ')
    : '자동 틱이 멈춰 있습니다. 대시보드를 --watchdog-seconds 60 으로 다시 시작하세요.';
}

function renderTriggers(data) {
  TRIGGERS = Array.isArray(data && data.triggers) ? data.triggers : [];
  const counts = (data && data.counts) || {};
  triggerStatus('triggers-status', TRIGGERS.length
    ? `${TRIGGERS.length}개 · 발화 OK ${counts.OK || 0} · 실패 ${counts.FAILED || 0} · 미확정 ${counts.UNKNOWN || 0} · 대기 ${data.pending || 0}`
    : '등록된 트리거가 없습니다. 아래에서 추가하세요.');
  const list = document.getElementById('triggers-list');
  if (list) list.innerHTML = TRIGGERS.map(triggerCard).join('');
  renderWatchdog(data && data.watchdog);
  renderInbox(data);
  renderRuns(data);
}

function renderInbox(data) {
  const entries = Array.isArray(data && data.inbox) ? data.inbox : [];
  const outstanding = entries.filter(entry => !entry.delivered_at);
  triggerStatus('trigger-queue-status', entries.length
    ? `대기 ${outstanding.length} · 기록 ${entries.length}`
    : '대기 중인 작업이 없습니다.');
  const queue = document.getElementById('trigger-queue');
  if (queue) {
    queue.innerHTML = entries.length ? entries.slice().reverse().map(entry => `<article class="connector-card">
      <header class="connector-head"><div><h3>${esc(entry.title || entry.trigger)}</h3>
        <span class="pill ${entry.delivered_at ? 'pill-mute' : 'pill-warn'}">${entry.delivered_at ? '전달됨' : '대기'}</span></div></header>
      <p class="hint">${esc(entry.trigger)} · ${esc(entry.slot || '')}</p>
      <p class="hint">${esc(entry.prompt || '')}</p></article>`).join('') : '<p class="hint">비어 있습니다.</p>';
  }
}

function renderRuns(data) {
  const runs = Array.isArray(data && data.runs) ? data.runs : [];
  const node = document.getElementById('trigger-runs');
  if (!node) return;
  node.innerHTML = runs.length ? runs.map(run => `<article class="connector-card">
    <header class="connector-head"><div><h3>${esc(run.trigger)}</h3>
      <span class="pill ${run.state === 'OK' ? 'pill-ok' : run.state === 'UNKNOWN' ? 'pill-warn' : 'pill-bad'}">${esc(run.state)}</span></div></header>
    <p class="hint">슬롯 ${esc(run.slot)}${run.reason ? ` · ${esc(run.reason)}` : ''}${run.reconciled_by ? ` · 확인 ${esc(run.reconciled_by)}` : ''}</p></article>`).join('')
    : '<p class="hint">아직 발화 기록이 없습니다.</p>';
}

async function loadTriggers(verbose) {
  triggerStatus('triggers-status', '불러오는 중…');
  const data = await triggerRequest({action: 'list'});
  if (data.error) {
    triggerStatus('triggers-status', triggerError(data), true);
    return data;
  }
  renderTriggers(data);
  if (verbose) toast('ok', '트리거 목록을 새로 읽었습니다');
  return data;
}

function syncTriggerKind() {
  const kind = triggerValue('trigger-kind');
  const at = document.getElementById('trigger-at-field');
  const days = document.getElementById('trigger-days-field');
  const every = document.getElementById('trigger-every-field');
  if (at) at.hidden = kind === 'interval';
  if (days) days.hidden = kind !== 'weekly';
  if (every) every.hidden = kind !== 'interval';
}

function triggerDays() {
  return Array.from(document.querySelectorAll('.trigger-days input[type="checkbox"]'))
    .filter(node => node.checked).map(node => node.value);
}

function resetTriggerForm() {
  EDITING_TRIGGER = null;
  triggerValue('trigger-name');
  for (const id of ['trigger-name', 'trigger-at', 'trigger-every', 'trigger-prompt',
                    'trigger-title', 'trigger-description']) {
    const node = document.getElementById(id);
    if (node) node.value = '';
  }
  const kind = document.getElementById('trigger-kind');
  if (kind) kind.value = 'daily';
  document.querySelectorAll('.trigger-days input[type="checkbox"]').forEach(node => { node.checked = false; });
  const enabled = document.getElementById('trigger-enabled');
  if (enabled) enabled.checked = true;
  syncTriggerKind();
  triggerStatus('trigger-form-status', '');
}

function editTrigger(name) {
  const trigger = TRIGGERS.find(entry => entry.name === name);
  if (!trigger) return;
  EDITING_TRIGGER = name;
  for (const [id, value] of [['trigger-name', trigger.name], ['trigger-at', trigger.at || ''],
                             ['trigger-every', trigger.every_minutes || ''],
                             ['trigger-prompt', trigger.action.prompt],
                             ['trigger-title', trigger.action.title || ''],
                             ['trigger-description', trigger.description || '']]) {
    const node = document.getElementById(id);
    if (node) node.value = value;
  }
  const kind = document.getElementById('trigger-kind');
  if (kind) kind.value = trigger.kind;
  const wanted = new Set(trigger.days || []);
  document.querySelectorAll('.trigger-days input[type="checkbox"]').forEach(node => {
    node.checked = wanted.has(node.value);
  });
  const enabled = document.getElementById('trigger-enabled');
  if (enabled) enabled.checked = trigger.enabled !== false;
  syncTriggerKind();
  triggerStatus('trigger-form-status', name + ' 편집 중 — 이름은 바꿀 수 없습니다.');
}

async function saveTrigger() {
  const kind = triggerValue('trigger-kind');
  const entry = {kind, enabled: document.getElementById('trigger-enabled').checked,
                 description: triggerValue('trigger-description'),
                 action: {prompt: triggerValue('trigger-prompt'), title: triggerValue('trigger-title')}};
  if (kind === 'interval') entry.every_minutes = Number(triggerValue('trigger-every'));
  else {
    entry.at = triggerValue('trigger-at');
    if (kind === 'weekly') entry.days = triggerDays();
  }
  triggerStatus('trigger-form-status', '저장 중…');
  const payload = EDITING_TRIGGER
    ? {action: 'update', name: EDITING_TRIGGER, entry}
    : {action: 'add', entry: {...entry, name: triggerValue('trigger-name')}};
  const data = await triggerRequest(payload);
  if (data.error) {
    triggerStatus('trigger-form-status', triggerError(data), true);
    return data;
  }
  renderTriggers(data);
  triggerStatus('trigger-form-status', '저장했습니다.');
  toast('ok', EDITING_TRIGGER ? '트리거를 수정했습니다' : '트리거를 추가했습니다');
  resetTriggerForm();
  return data;
}

async function toggleTrigger(name, enabled) {
  const data = await triggerRequest({action: 'toggle', name, enabled});
  if (data.error) { triggerStatus('triggers-status', triggerError(data), true); return data; }
  renderTriggers(data);
  toast('ok', enabled ? name + ' 트리거를 사용합니다' : name + ' 트리거를 중지했습니다');
  return data;
}

async function removeTrigger(name) {
  if (!window.confirm(name + ' 트리거를 삭제할까요? 발화 기록은 남습니다.')) return;
  const data = await triggerRequest({action: 'remove', name});
  if (data.error) { triggerStatus('triggers-status', triggerError(data), true); return data; }
  renderTriggers(data);
  toast('ok', '트리거를 삭제했습니다');
  return data;
}

async function tickTriggers() {
  triggerStatus('triggers-status', '틱 실행 중…');
  const data = await triggerRequest({action: 'tick'});
  if (data.error) { triggerStatus('triggers-status', triggerError(data), true); return data; }
  renderTriggers(data);
  const fired = (data.tick && data.tick.fired) || [];
  toast('ok', fired.length ? fired.length + '개 슬롯을 대기열에 넣었습니다' : '지금 발화할 슬롯이 없습니다');
  return data;
}

document.addEventListener('DOMContentLoaded', () => { syncTriggerKind(); loadTriggers(false); });
