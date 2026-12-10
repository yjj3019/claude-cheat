
// The webhook page administers the external-event receiver. Everything comes from
// /api/webhooks: the listener switch, the hook rows and their counters. The secret is
// shown once as [redacted]; the receiver is the only place that ever reads it.
const WEBHOOK_TEXT = {
  webhook_disabled: '수신기가 꺼져 있습니다',
  webhook_hook_disabled: '중지된 훅입니다',
  webhook_unknown_hook: '등록되지 않은 훅입니다',
  webhook_unauthorized: '서명이 맞지 않습니다',
  webhook_stale: '서명 시각이 허용 범위를 벗어났습니다',
  webhook_invalid: '요청 형식이 올바르지 않습니다',
  webhook_too_large: '본문이 너무 큽니다(최대 64KiB)',
  webhook_rate_limited: '분당 요청 한도를 넘었습니다',
  webhook_replayed: '이미 받은 서명입니다(재전송)',
  manifest_missing: '훅 정의 파일이 없습니다',
  manifest_invalid: '훅 정의 파일이 올바르지 않습니다',
  manifest_too_large: '훅 정의 파일이 너무 큽니다',
  manifest_unreadable: '훅 정의 파일을 읽지 못했습니다',
  manifest_busy: '다른 편집이 진행 중입니다. 잠시 후 다시 시도하세요',
  storage_unavailable: '수신 상태 파일을 열지 못했습니다',
  token_required: '쓰기 토큰이 없습니다. 런처가 출력한 #token=… 주소로 접속하세요',
  rate_limited: '요청이 너무 많습니다. 잠시 후 다시 시도하세요',
  unknown_action: '알 수 없는 요청입니다',
  invalid_payload: '요청 형식 오류',
};
const WEBHOOK_DETAIL_TEXT = {
  id: '훅 ID', secret: '비밀 값', trigger: '대상 트리거', task: '작업', max_requests_per_minute: '분당 한도',
  template: '본문 템플릿', template_placeholder: '템플릿 자리표시자', enabled: '사용 여부',
  require_timestamp: '재전송 보호',
  entry: '훅 정의', hooks: '훅 목록',
};

let WEBHOOK_DATA = null;

function webhookCodeText(code) {
  return code ? (WEBHOOK_TEXT[code] || code) : '';
}
function webhookError(result) {
  const code = (result && (result.error || result.code)) || 'webhook_invalid';
  const detail = result && result.detail
    ? ' · ' + (WEBHOOK_DETAIL_TEXT[result.detail] || result.detail) : '';
  return (WEBHOOK_TEXT[code] || code) + detail;
}
function webhookStatus(id, text, isError) {
  const node = document.getElementById(id);
  if (!node) return;
  node.textContent = text;
  node.classList.toggle('error', isError === true);
}
function webhookValue(id) {
  const node = document.getElementById(id);
  return node ? String(node.value || '') : '';
}
function webhookSet(id, text) {
  const node = document.getElementById(id);
  if (node) node.textContent = text;
}
async function webhookRequest(body) {
  try {
    const response = await fetch('/api/webhooks', {method: 'POST', cache: 'no-store',
      headers: {'content-type': 'application/json', 'x-dashboard-token': TOKEN},
      body: JSON.stringify(body)});
    let data = {};
    try { data = await response.json(); } catch (error) {}
    if (!response.ok && !data.error) data.error = response.status === 429 ? 'rate_limited' : 'webhook_invalid';
    return data;
  } catch (error) {
    return {error: 'webhook_invalid'};
  }
}

function webhookMoment(value) {
  if (!value) return '—';
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? new Date(parsed).toLocaleString() : String(value);
}

function renderWebhookGate(data) {
  const pill = document.getElementById('webhook-state-pill');
  const text = document.getElementById('webhook-state-text');
  const enabled = Boolean(data && data.enabled === true);
  const present = Boolean(data && data.present === true);
  if (pill) {
    pill.className = 'pill ' + (data && data.ok === false ? 'pill-bad' : enabled ? 'pill-ok' : 'pill-mute');
    pill.textContent = data && data.ok === false ? '오류' : enabled ? '수신 중' : '꺼짐';
  }
  if (text) {
    if (data && data.ok === false) text.textContent = webhookCodeText(data.code);
    else if (!present) text.textContent = '아직 훅 정의 파일이 없습니다. 훅을 추가하면 만들어집니다.';
    else if (!enabled) text.textContent = '수신기가 꺼져 있어 서명을 확인하기 전에 모든 요청을 거절합니다.';
    else text.textContent = '/hooks/<id> 로 들어온 서명된 요청을 대기열에 넣습니다.';
  }
  const toggle = document.getElementById('webhook-enabled');
  if (toggle) toggle.checked = enabled;
  webhookSet('webhook-hook-count', String(Number(data && data.hook_count) || 0));
  const rows = (data && Array.isArray(data.hooks)) ? data.hooks : [];
  const accepted = rows.map(row => row.last_used_at).filter(Boolean).sort().pop();
  webhookSet('webhook-last-accepted', webhookMoment(accepted));
  const refused = rows.map(row => row.last_refused_code).filter(Boolean)[0];
  webhookSet('webhook-last-refused', refused ? webhookCodeText(refused) : '—');
}

function webhookRow(row) {
  const id = String(row.id || '');
  const enabled = row.enabled !== false;
  const counters = `수락 ${Number(row.accepted) || 0} · 거절 ${Number(row.refused) || 0}`;
  const count = Number(row.max_requests_per_minute) || 0;
  const state = enabled
    ? '<span class="pill pill-ok">사용 중</span>'
    : '<span class="pill pill-mute">중지됨</span>';
  const toggle = enabled
    ? `<button class="btn btn-sm btn-ghost" type="button" onclick="toggleWebhookHook('${esc(id)}', false)">중지</button>`
    : `<button class="btn btn-sm btn-ghost" type="button" onclick="toggleWebhookHook('${esc(id)}', true)">사용</button>`;
  // A hook stored before replay protection existed reads as off; say so instead of
  // letting "enabled" look like "protected".
  const guarded = row.require_timestamp === true;
  const guard = guarded
    ? '<span class="pill pill-ok">재전송 보호 켜짐</span>'
    : '<span class="pill pill-bad">재전송 보호 꺼짐</span>';
  const guardToggle = guarded
    ? `<button class="btn btn-sm btn-ghost" type="button" onclick="toggleWebhookGuard('${esc(id)}', false)">재전송 보호 끄기</button>`
    : `<button class="btn btn-sm btn-ghost" type="button" onclick="toggleWebhookGuard('${esc(id)}', true)">재전송 보호 켜기</button>`;
  return `<article class="connector" data-webhook-id="${esc(id)}">
    <header class="connector-h"><div><h3>${esc(id)}</h3>
      ${state}
      ${guard}
      <span class="pill pill-mute">분당 ${esc(count)}회</span>
      <span class="pill pill-mute">${esc(row.trigger || '트리거 없음')}</span></div></header>
    <div class="connector-meta">
      ${kv('수신 주소', esc('/hooks/' + id))}
      ${kv('작업', esc(row.task || '—'))}
      ${row.template ? kv('본문 템플릿', esc(row.template)) : ''}
      ${kv('비밀 값', esc(row.secret || '[redacted]'))}
      ${kv('마지막 사용', esc(webhookMoment(row.last_used_at)))}
      ${kv('누적', esc(counters))}
    </div>
    <div class="connector-actions">
      ${toggle}
      ${guardToggle}
      <button class="btn btn-sm btn-ghost" type="button" onclick="removeWebhookHook('${esc(id)}')">삭제</button>
    </div>
  </article>`;
}

function renderWebhooks(data) {
  WEBHOOK_DATA = data || null;
  renderWebhookGate(data);
  const list = document.getElementById('webhook-list');
  if (!list) return;
  if (data && data.ok === false) {
    list.innerHTML = '<p class="hint error">' + esc(webhookCodeText(data.code)) + '</p>';
    webhookStatus('webhook-list-status', '');
    return;
  }
  const rows = (data && Array.isArray(data.hooks)) ? data.hooks : [];
  webhookStatus('webhook-list-status', rows.length ? '' : '등록된 훅이 없습니다.');
  list.innerHTML = rows.map(webhookRow).join('');
}

async function loadWebhooks(refresh) {
  webhookStatus('webhook-status', refresh ? '다시 불러오는 중…' : '불러오는 중…');
  const data = await webhookRequest({action: 'list'});
  renderWebhooks(data);
  webhookStatus('webhook-status', data && data.error ? webhookError(data) : '', Boolean(data && data.error));
  return data;
}

async function saveWebhookEnabled() {
  const node = document.getElementById('webhook-enabled');
  const data = await webhookRequest({action: 'enable', enabled: Boolean(node && node.checked)});
  if (data.error) {
    webhookStatus('webhook-status', webhookError(data), true);
    return data;
  }
  renderWebhooks(data);
  webhookStatus('webhook-status', '수신 상태를 저장했습니다.');
  return data;
}

async function addWebhookHook() {
  const entry = {
    id: webhookValue('webhook-id').trim(),
    secret: webhookValue('webhook-secret'),
    trigger: webhookValue('webhook-trigger').trim(),
    task: webhookValue('webhook-task').trim(),
    template: webhookValue('webhook-template').trim(),
    max_requests_per_minute: Number(webhookValue('webhook-rpm') || 10),
    require_timestamp: Boolean(document.getElementById('webhook-require-timestamp')
      && document.getElementById('webhook-require-timestamp').checked),
  };
  webhookStatus('webhook-add-status', '추가하는 중…');
  const data = await webhookRequest({action: 'add', entry});
  if (data.error) {
    webhookStatus('webhook-add-status', webhookError(data), true);
    return data;
  }
  // The secret is never echoed back, so the field is cleared rather than re-shown.
  ['webhook-id', 'webhook-secret', 'webhook-trigger', 'webhook-task', 'webhook-template',
    'webhook-rpm'].forEach(id => {
    const node = document.getElementById(id);
    if (node) node.value = '';
  });
  renderWebhooks(data);
  webhookStatus('webhook-add-status', '훅을 추가했습니다. 비밀 값은 다시 표시되지 않습니다.');
  return data;
}

async function toggleWebhookHook(id, enabled) {
  webhookStatus('webhook-list-status', enabled ? '사용으로 바꾸는 중…' : '중지하는 중…');
  const data = await webhookRequest({action: 'update', id,
    entry: {enabled: Boolean(enabled)}});
  if (data.error) {
    webhookStatus('webhook-list-status', webhookError(data), true);
    return data;
  }
  renderWebhooks(data);
  webhookStatus('webhook-list-status',
    enabled ? '훅을 사용하도록 설정했습니다.' : '훅을 중지했습니다.');
  return data;
}

async function toggleWebhookGuard(id, on) {
  webhookStatus('webhook-list-status', on ? '재전송 보호를 켜는 중…' : '재전송 보호를 끄는 중…');
  const data = await webhookRequest({action: 'update', id,
    entry: {require_timestamp: Boolean(on)}});
  if (data.error) {
    webhookStatus('webhook-list-status', webhookError(data), true);
    return data;
  }
  renderWebhooks(data);
  webhookStatus('webhook-list-status', on
    ? '재전송 보호를 켰습니다. 발신자는 타임스탬프가 들어간 서명을 보내야 합니다.'
    : '재전송 보호를 껐습니다. 가로챈 요청을 다시 보내도 막지 못합니다.');
  return data;
}

async function removeWebhookHook(id) {
  const data = await webhookRequest({action: 'remove', id});
  if (data.error) {
    webhookStatus('webhook-list-status', webhookError(data), true);
    return data;
  }
  renderWebhooks(data);
  webhookStatus('webhook-list-status', '훅을 삭제했습니다.');
  return data;
}

document.addEventListener('DOMContentLoaded', () => { loadWebhooks(false); });
