
const TOKEN_KEY = 'routeyard-write-token';
const OLD_TOKEN_KEY = 'claude-cheat-write-token';
const TOKEN = (() => {
  const match = /[#&]token=([A-Za-z0-9_-]+)/.exec(location.hash || '');
  let token = '';
  try {
    if (match) {
      token = match[1];
      sessionStorage.setItem(TOKEN_KEY, token);
      history.replaceState(null, '', location.pathname + location.search);
    } else {
      token = sessionStorage.getItem(TOKEN_KEY) || sessionStorage.getItem(OLD_TOKEN_KEY) || '';
    }
  } catch (error) {
    token = match ? match[1] : token;
  }
  return token;
})();
let tokenNoticeShown = false;
function showTokenNotice() {
  if (tokenNoticeShown) return;
  const show = () => {
    if (tokenNoticeShown) return;
    tokenNoticeShown = true;
    const notice = document.createElement('div');
    notice.className = 'token-notice';
    notice.setAttribute('role', 'status');
    notice.textContent = '쓰기 토큰이 없습니다. 런처가 출력한 #token=… 주소로 접속하세요.';
    try { document.body.prepend(notice); } catch (error) {}
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', show);
  else show();
}
if (!TOKEN) showTokenNotice();
// A token kept from an earlier dashboard process no longer matches, and every write answers
// 403 token_required. Drop the stale value and explain how to get a fresh write_url instead of
// leaving a page that looks authenticated but cannot save anything.
const nativeFetch = globalThis.fetch.bind(globalThis);
globalThis.fetch = async (...args) => {
  const response = await nativeFetch(...args);
  if (response && response.status === 403) {
    try {
      const body = await response.clone().json();
      if (body && body.error === 'token_required') {
        try { sessionStorage.removeItem(TOKEN_KEY); sessionStorage.removeItem(OLD_TOKEN_KEY); } catch (error) {}
        showTokenNotice();
      }
    } catch (error) {}
  }
  return response;
};
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const num = value => value === null || value === undefined || value === '' ? '—' : Number(value).toLocaleString('ko-KR');
const usd = (value, digits = 3) => value === null || value === undefined ? '—' : '$' + Number(value).toFixed(digits);
const tokens = row => row ? row.reduce((sum, value) => sum + value, 0) : 0;
const stateText = {external:'외부 모델 사용 중', plan:'Plan 우회 중', idle:'유휴', unknown:'기록 없음'};
const statePill = {external:'pill-ok', plan:'pill-warn', idle:'pill-mute', unknown:'pill-mute'};
const PROVIDERS = {
  openrouter: {title:'OpenRouter', file:'routeyard.config.yaml › openrouter', fields:[
    ['OPENROUTER_MODEL','모델 ID','text','vendor/model','OpenRouter 모델 목록의 정확한 ID','필수'],
    ['OPENROUTER_UPSTREAM_PROVIDER','OpenRouter 상류 공급자','provider_endpoint','Auto','선택한 모델의 지원 공급자를 고르세요. Auto는 OpenRouter 자동 선택입니다. 직접 입력도 가능하며, 지정하면 다른 공급자로 자동 전환하지 않습니다. 다음 세션부터 적용됩니다.','선택'],
    ['OPENROUTER_REASONING','Reasoning','text','off','off(기본값). 토큰 예산(예: 8192)이나 low|medium|high 같은 effort를 입력하세요. 일반 OpenRouter 세션에서만 적용합니다.','선택'],
    ['ANTHROPIC_AUTH_TOKEN','API 키','password','sk-or-...','비워 두면 저장된 키를 유지합니다','필수']]},
  local: {title:'Local LLM', file:'routeyard.config.yaml › local', fields:[
    ['LOCAL_LLM_URL','Messages URL','text','http://127.0.0.1:11434','Anthropic 호환 주소 — 호스트:포트(예: http://127.0.0.1:11434)나 …/v1까지만 입력해도 /v1/messages가 자동 적용됩니다. 저장된 주소는 일부만 표시됩니다','필수'],
    ['LOCAL_LLM_API_KEY','서버 키','password','선택 사항','필요 시 입력하고 저장 시 비면 기존 키를 유지합니다','선택'],
    ['LOCAL_LLM_MODEL','모델 ID','text','설치된 모델 ID','서버에 실제로 있는 모델 이름. 옆 목록 버튼은 저장된 주소·키로 검색하며, 주소나 연결 설정을 바꿨다면 키를 다시 입력해야 합니다','필수'],
    ['LOCAL_LLM_ALLOW_REMOTE','원격 HTTPS 허용','switch','','루프백이 아닌 HTTPS 서버를 허용합니다','선택'],
    ['LOCAL_LLM_HTTP_URL','내부 HTTP 예외','text','http://host/v1/messages','사내 서버용 예외 주소 (선택). 저장된 주소는 일부만 표시됩니다','선택'],
    ['LOCAL_LLM_MODELS_URL','모델 목록 URL','text','기본: /v1/models','모델 확인에 사용할 같은 출처 주소 (선택). 저장된 주소는 일부만 표시됩니다','선택'],
    ['LOCAL_LLM_ALT_MODEL','보조 모델 ID','text','비워 두면 모델 하나만 사용','같은 서버·키의 두 번째 모델. 일반 Local 세션의 /model 목록에 추가됩니다. 새 세션부터 적용 (선택)','선택'],
    ['LOCAL_LLM_CONTEXT_WINDOW','컨텍스트 창(토큰)','text','비워 두면 기본값','서버가 실제로 올린 컨텍스트 크기. 80000 이상일 때만 Claude Code가 더 일찍 압축합니다 (Local 전용·호환 세션, 선택)','선택'],
    ['LOCAL_LLM_CA_FILE','사설 CA 인증서(PEM)','text','비워 두면 기본 신뢰 목록','https 서버가 사설 CA나 자체 서명 인증서를 쓸 때 그 PEM 파일의 절대 경로. 검증은 유지하고 신뢰 목록에 더합니다 (선택)','선택']]},
  cli: {title:'CLI 모델 백엔드', file:'routeyard.config.yaml › cli', fields:[
    ['CLI_KIND','CLI 종류','select','','Claude Code가 호출할 모델 백엔드. 설치·버전 지원 여부를 확인하세요','필수',['codex','grok','claude']],
    ['CLI_MODEL','모델','text','비워 두면 CLI 기본값','CLI에 넘길 모델 이름 (선택)','선택'],
    ['CLI_BINARY','실행 파일 경로','text','자동 감지','절대 경로로 고정하려면 입력합니다. 파일 이름이 CLI 종류와 정확히 같아야 합니다 (선택)','선택'],
    ['CLI_TIMEOUT_S','제한 시간(초)','text','60','모델 응답 제한 시간 10~120 (선택)','선택']]},
};
const ERROR_TEXT = {
  rate_limited:'저장 요청이 많습니다. 잠시 후 다시 시도하세요.',
  unknown_provider:'알 수 없는 제공자', invalid_values:'입력 형식 오류', invalid_value:'값 형식 오류',
  invalid_openrouter_provider:'공급자 slug는 영문자, 숫자, _, -, ., /로 입력하세요 (128자 이하).',
  invalid_model:'모델 ID 형식이 올바르지 않습니다', invalid_key:'API 키 형식이 올바르지 않습니다 (sk-or-...)',
  missing_anthropic_auth_token:'API 키가 필요합니다', missing_openrouter_model:'모델 ID가 필요합니다',
  missing_local_llm_url:'Messages URL이 필요합니다', missing_local_llm_model:'모델 ID가 필요합니다',
  invalid_local_url:'Local URL 규칙 위반 (http(s), /v1/messages, 루프백 또는 허용된 HTTPS)',
  invalid_local_context_window:'컨텍스트 창은 1~10000000 사이의 정수로 입력하세요',
  invalid_local_ca_file:'CA 인증서는 읽을 수 있는 PEM 파일의 절대 경로여야 합니다',
  tls_untrusted:'서버 인증서를 신뢰할 수 없습니다. 사설 CA 인증서(PEM) 항목을 설정하세요',
  invalid_local_model:'모델 ID가 비어 있거나 잘못되었습니다', invalid_local_key:'서버 키에 제어 문자가 있습니다',
  invalid_allow_remote:'원격 허용 값은 true/false여야 합니다', invalid_models_url:'모델 목록 URL이 올바르지 않습니다',
  invalid_configuration:'설정이 올바르지 않습니다', invalid_clear:'지울 수 없는 항목입니다', invalid_cli_kind:'지원하지 않는 CLI 종류입니다', invalid_cli_model:'모델 이름 형식이 올바르지 않습니다', invalid_cli_binary:'실행 파일 경로가 올바르지 않습니다 (절대 경로, 존재하는 파일, 이름이 CLI 종류와 같아야 합니다)', invalid_cli_timeout:'제한 시간은 10~120초여야 합니다', missing_cli_kind:'CLI 종류가 필요합니다', config_invalid:'설정 파일을 읽거나 옮길 수 없습니다. 파일 형식을 확인하세요', write_failed:'파일을 쓰지 못했습니다',
  token_required:'세션 토큰이 없습니다 (페이지 새로고침 후 다시 시도)', origin_rejected:'다른 출처의 요청입니다',
  request_too_large:'요청이 너무 큽니다', invalid_json:'JSON 형식 오류', invalid_payload:'요청 형식 오류',
  invalid_mode:'알 수 없는 테스트 모드',
  empty_catalog:'모델 목록이 비어 있습니다', http_error:'HTTP 오류',
  models_failed:'목록을 가져오지 못했습니다', invalid_length:'요청 길이 오류',
};
const TEST_TEXT = {
  ready:'연결과 추론이 정상입니다', model_found:'모델을 찾았습니다', model_not_found:'설정한 모델이 목록에 없습니다',
  wrong_model:'다른 모델이 응답했습니다', empty_reply:'응답 본문이 비어 있습니다', http_error:'HTTP 오류',
  connection_failed:'연결 실패', tls_untrusted:'서버 인증서를 신뢰할 수 없습니다. Local 설정의 사설 CA 인증서(PEM)를 확인하세요', invalid_response:'응답 형식 오류', configuration_missing:'설정이 먼저 필요합니다', detected:'설치되어 있습니다', not_found:'설치된 CLI를 찾지 못했습니다', unsupported_shim:'인식할 수 없는 실행 래퍼입니다. 실행 파일 경로를 직접 지정하세요', node_not_found:'Node.js를 찾지 못했습니다', binary_not_found:'지정한 실행 파일이 없습니다', binary_not_absolute:'절대 경로가 아닙니다', binary_name_mismatch:'파일 이름이 CLI 종류와 다릅니다', version_failed:'버전을 확인하지 못했습니다', spawn_failed:'CLI를 시작하지 못했습니다', timeout:'시간 초과 — 방화벽·프록시가 CLI의 외부 통신을 막고 있을 수 있습니다', unsupported_flag:'이 버전의 CLI가 옵션을 거부했습니다 (버전을 확인하세요)', not_logged_in:'로그인이 필요해 보입니다 (CLI에서 먼저 로그인하세요)', nonzero_exit:'CLI가 오류로 종료했습니다', unexpected_reply:'응답이 예상과 다릅니다', busy:'다른 연결 테스트가 실행 중입니다', invalid_model:'모델 이름 형식이 올바르지 않습니다', invalid_kind:'지원하지 않는 CLI 종류입니다', cli_module_missing:'CLI 모듈을 찾지 못했습니다',
  invalid_configuration:'저장된 설정이 올바르지 않습니다',
  backend_version_unverified:'CLI 버전이 검증 목록에 없어 실행할 수 없습니다 (다른 버전을 설치하거나 검증 후 사용하세요)',
  backend_protocol_error:'CLI 응답 형식이 예상과 다릅니다', backend_failed:'CLI 백엔드가 실패했습니다',
  backend_timeout:'CLI 응답 시간 초과', backend_cancelled:'CLI 호출이 취소되었습니다', backend_not_found:'CLI 백엔드를 찾지 못했습니다',
  cli_not_found:'CLI를 찾지 못했습니다', cli_timeout:'CLI 시간 초과', cli_failed:'CLI 실행 실패', cancelled:'요청이 취소되었습니다',
  incomplete_response:'응답이 중간에 끊겼습니다', invalid_tool_call:'도구 호출 형식 오류', invalid_tool_choice:'도구 선택 형식 오류',
  invalid_usage:'사용량 보고 형식 오류', unsupported_request:'이 CLI가 지원하지 않는 요청입니다',
  process_tracking_unavailable:'자식 프로세스 추적을 사용할 수 없습니다', output_too_large:'CLI 출력이 너무 큽니다',
  native_tool_execution_detected:'CLI가 도구를 직접 실행하려 했습니다 (안전하게 중단됨)', unexpected_response:'응답이 예상과 다릅니다',
  cli_backend_failed:'CLI 백엔드 오류', authentication_failed:'인증에 실패했습니다', invalid_provider:'알 수 없는 제공자입니다',
  probe_busy:'다른 검사가 실행 중입니다', probe_failed:'검사에 실패했습니다', probe_timeout:'검사 시간 초과', no_record:'기록이 없습니다', stale_record:'기록이 오래되었습니다',
};

let CONFIG = null, SNAP = null;
const DIRTY = new Set(), BUSY = new Set(), CLEAR = new Set(), RESULTS = {};

function toast(kind, text) {
  const host = document.getElementById('toasts');
  const node = document.createElement('div');
  node.className = 'toast ' + kind;
  node.innerHTML = `<span class="dot"></span><span>${esc(text)}</span>`;
  host.appendChild(node);
  setTimeout(() => { node.classList.add('out'); setTimeout(() => node.remove(), 260); }, 3400);
}

function card(title, subtitle, body, span) {
  return `<section class="card ${span || 'col-12'}">
    <header class="card-h"><div><h2>${esc(title)}</h2>${subtitle ? `<p class="sub">${esc(subtitle)}</p>` : ''}</div></header>
    <div class="card-b">${body}</div></section>`;
}

function kv(label, value, mono) {
  return `<div class="row-kv"><span class="k">${esc(label)}</span><span class="v${mono ? ' mono' : ''}">${value}</span></div>`;
}

function providerReady(provider) {
  const fields = (CONFIG && CONFIG[provider] && CONFIG[provider].fields) || {};
  return PROVIDERS[provider].fields
    .filter(([, , , , , badge]) => badge === '필수')
    .every(([name]) => {
      const field = fields[name] || {};
      return field.set || field.value;
    });
}

window.addEventListener('error', event => {
  const stamp = document.getElementById('stamp');
  if (stamp) stamp.textContent = '스크립트 오류: ' + (event.message || 'unknown');
});

document.addEventListener('click', event => {
  const button = event.target.closest('[data-copy]');
  if (!button) return;
  const text = button.dataset.copy;
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(() => toast('ok', '복사했습니다: ' + text))
      .catch(() => toast('warn', '복사할 수 없습니다: ' + text));
  } else {
    toast('warn', '복사할 수 없습니다: ' + text);
  }
});

// Cost provenance labels: never leave an unpriced model looking like $0.
const COST_STATUS_TEXT = {estimated:'추정', included:'Plan 포함', unknown:'단가 미확인'};
function costStatusSuffix(status) { return status && status !== 'estimated' ? ` (${COST_STATUS_TEXT[status] || 'unknown'})` : ''; }
function costProvenanceTip(cost) { if (!cost) return ''; const parts = []; if (cost.normalized_model) parts.push(cost.normalized_model); if (cost.pricing_version) parts.push('pricing ' + cost.pricing_version); if (cost.fetched_at) parts.push('fetched ' + cost.fetched_at); if (cost.cache_write_1h_rate) parts.push('cache 1h ' + cost.cache_write_1h_rate); return parts.join(' / '); }

// Settings are session-scoped (even masked), so the config request carries the page token.
async function loadConfig() {
  try {
    const response = await fetch('/api/config', {cache: 'no-store', headers: {'x-dashboard-token': TOKEN}});
    if (!response.ok) {
      const status = document.getElementById('default-provider-status');
      if (status) status.textContent = response.status === 403
        ? '쓰기 토큰이 없거나 만료되었습니다. 런처가 출력한 #token=… 주소(write_url)로 다시 접속하세요.'
        : '설정을 읽지 못했습니다. 페이지를 새로고침한 뒤 다시 시도하세요.';
      return;
    }
    CONFIG = await response.json();
    if (typeof renderSettings === 'function') renderSettings(true);
  } catch (error) {
    const status = document.getElementById('default-provider-status');
    if (status) status.textContent = '대시보드 연결을 확인한 뒤 페이지를 새로고침하세요.';
  }
}
Object.assign(TEST_TEXT, {
  binary_unc_refused: 'UNC 경로 실행 파일은 허용하지 않습니다',
  binary_symlink_refused: '심볼릭 링크 실행 파일은 허용하지 않습니다',
  temp_failed: '임시 폴더를 만들 수 없습니다',
});

function routingStateText(routing) {
  const state = routing.state || 'unknown';
  if (state === 'external') return ({local:'Local LLM',openrouter:'OpenRouter',cli:'CLI'}[(routing.last || {}).provider] || '외부 서비스') + ' 사용 중';
  return stateText[state] || state;
}

// Version badge: which build is running, and whether the remote has newer commits.
// /api/version answers without waiting for git or the network, so a first poll may say
// 확인 중 and fill in the real answer a moment later.
const VERSION_STATE = {current:'최신', behind:'업데이트 있음', ahead:'로컬이 앞섬',
  diverged:'로컬/원격 분기', different:'원격과 다름', checking:'확인 중',
  disabled:'확인 꺼짐', unknown:'확인 불가'};
function versionTone(state) {
  if (state === 'current') return 'pill-ok';
  if (state === 'behind' || state === 'diverged' || state === 'different') return 'pill-warn';
  return 'pill-mute';
}
function versionTitle(version) {
  const local = (version || {}).local || {};
  const update = (version || {}).update || {};
  const parts = [];
  if (local.label) parts.push(local.label);
  if (local.branch) parts.push(local.branch);
  if (local.commit_date) parts.push('커밋 ' + local.commit_date.slice(0, 16).replace('T', ' '));
  if (local.dirty) parts.push('커밋되지 않은 변경 있음');
  parts.push('업데이트: ' + (VERSION_STATE[update.state] || update.state || '시작 시 확인'));
  if (update.behind_by) parts.push(update.behind_by + '개 커밋 뒤짐 → git pull');
  if (update.ahead_by) parts.push(update.ahead_by + '개 커밋 앞섬 → git push');
  if (update.checked_at) parts.push('확인 ' + update.checked_at.slice(0, 16).replace('T', ' '));
  if (update.error) parts.push('사유: ' + update.error);
  return parts.join(' · ');
}
function renderVersion(version) {
  const pill = document.getElementById('version-pill');
  if (!pill) return;
  const local = (version || {}).local || {};
  const update = (version || {}).update || {};
  const state = update.state || (local.pending ? 'checking' : 'disabled');
  const suffix = state === 'behind' ? ' · 업데이트'
    : state === 'ahead' ? ' · 앞섬'
    : (state === 'diverged' || state === 'different') ? ' · 확인' : '';
  pill.textContent = (local.label || 'v?') + suffix;
  pill.className = 'pill ' + versionTone(state);
  pill.dataset.state = state;
  const title = versionTitle(version);
  pill.title = title;
  pill.setAttribute('aria-label', '버전 ' + (local.label || '?') + ' — ' + title);
}
async function loadVersion() {
  try {
    const response = await fetch('/api/version', {cache: 'no-store'});
    if (!response.ok) return;
    const version = await response.json();
    renderVersion(version);
    // The background checkout read and remote check land a moment after the first poll.
    if (((version || {}).local || {}).pending || ['checking', 'unknown'].includes(((version || {}).update || {}).state)) {
      setTimeout(loadVersion, 15000);
    }
  } catch (error) { /* offline: keep the last text instead of a broken badge */ }
}
async function checkVersionNow() {
  const pill = document.getElementById('version-pill');
  if (pill) { pill.textContent = '확인 중…'; pill.className = 'pill pill-mute'; }
  try {
    // Re-arming the check is a state change, so it carries the page token like other writes.
    const response = await fetch('/api/version?refresh=1',
      {cache: 'no-store', headers: {'x-dashboard-token': TOKEN}});
    if (response.status === 403) {
      if (pill) {
        pill.textContent = '토큰 필요';
        pill.title = '업데이트 확인은 쓰기 토큰이 필요합니다. 런처가 출력한 #token=… 주소로 다시 접속하세요.';
      }
      return;
    }
    if (response.ok) renderVersion(await response.json());
    setTimeout(loadVersion, 1500);
    setTimeout(loadVersion, 6000);
  } catch (error) {
    if (pill) { pill.textContent = '확인 실패'; pill.title = '버전을 확인하지 못했습니다'; }
  }
}
document.addEventListener('DOMContentLoaded', () => { loadVersion(); });
