/* ---------- settings ---------- */
function fieldValue(provider, name) {
  const fields = (CONFIG && CONFIG[provider] && CONFIG[provider].fields) || {};
  return fields[name] || {value:'', set:false, preview:'', secret:false};
}

function settingsNotice(provider) {
  const entry = (CONFIG && CONFIG[provider]) || {};
  if (entry.error) {
    const where = entry.error.line ? ` (줄 ${entry.error.line})` : '';
    return `<div class="notice"><b>설정 파일 오류:</b> ${esc(entry.error.code)}${where}. 파일을 열어 고친 뒤 새로고침하세요.</div>`;
  }
  if (entry.source === 'legacy') {
    return `<div class="notice"><b>기존 .env 파일에서 읽는 중입니다.</b> 저장하면 값이 routeyard.config.yaml로 옮겨지고 기존 파일은 그대로 남습니다.</div>`;
  }
  return '';
}

let CLI_DETECT = null;

function cliTable() {
  const rows = (CLI_DETECT || []).map(row => {
    const state = row.found ? '<span class="pill pill-ok">감지됨</span>'
      : `<span class="pill pill-warn">${esc(TEST_TEXT[row.reason] || row.reason || '없음')}</span>`;
    const where = row.dir ? `${row.dir} › ${row.name || ''}` : '—';
    return `<tr><td>${esc(row.kind)}</td><td>${state}</td><td class="id">${esc(row.version || '—')}</td><td class="id">${esc(where)}</td></tr>`;
  }).join('');
  return `<table><thead><tr><th>CLI</th><th>상태</th><th>버전</th><th>위치</th></tr></thead><tbody>${
    rows || '<tr><td colspan="4" class="empty">감지 정보를 불러오는 중…</td></tr>'}</tbody></table>`;
}

function cliExtra(provider) {
  if (provider !== 'cli') return '';
  return `<div class="notice"><b>Claude Code에서 CLI 모델 백엔드를 사용할 수 있습니다.</b> 설치 여부와 검증된 버전·로그인 상태를 확인하세요. Grok은 도구 격리가 검증되기 전까지 실행할 수 없습니다.
    <b>연결 테스트</b>는 <code>Reply with exactly OK</code> 한 줄을 선택한 CLI로 보내며, 그 CLI의 외부 서비스를 실제로 호출합니다.</div>
    <div id="cli-detect">${cliTable()}</div>
    <p class="hint"><button class="btn" type="button" onclick="autoDetectCli()">CLI 자동 검색</button> <span id="cli-detect-status"></span></p>`;
}

async function loadCli() {
  try {
    const response = await fetch('/api/cli', {headers: {'x-dashboard-token': TOKEN}, cache: 'no-store'});
    if (!response.ok) {
      CLI_DETECT = [];
      const box = document.getElementById('cli-detect');
      if (box) box.innerHTML = response.status === 403
        ? '<div class="empty">CLI 감지를 보려면 쓰기 토큰이 필요합니다. 런처가 출력한 #token=… 주소로 다시 접속하세요.</div>'
        : '<div class="empty">CLI 감지 정보를 읽지 못했습니다.</div>';
      return;
    }
    const data = await response.json();
    CLI_DETECT = Array.isArray(data.kinds) ? data.kinds : [];
  } catch (error) { CLI_DETECT = []; }
  const box = document.getElementById('cli-detect');
  if (box) box.innerHTML = cliTable();
}

async function autoDetectCli() {
  await loadCli();
  const rows = (CLI_DETECT || []).filter(row => row.found);
  const status = document.getElementById('cli-detect-status');
  if (!rows.length) {
    if (status) status.textContent = '감지된 CLI가 없습니다. 설치와 PATH를 확인하세요.';
    toast('warn', '감지된 CLI가 없습니다.');
    return;
  }
  const kindSelect = document.getElementById('cfg-cli-CLI_KIND');
  const binaryInput = document.getElementById('cfg-cli-CLI_BINARY');
  const current = kindSelect ? kindSelect.value : '';
  const pick = rows.find(row => row.kind === current) || rows[0];
  if (kindSelect && pick.kind) {
    kindSelect.value = pick.kind;
    kindSelect.dispatchEvent(new Event('change', {bubbles: true}));
  }
  const detectedPath = pick.dir && pick.name ? (pick.dir + (pick.dir.endsWith(String.fromCharCode(92)) || pick.dir.endsWith('/') ? '' : String.fromCharCode(92)) + pick.name) : '';
  if (binaryInput && detectedPath && !binaryInput.value) {
    binaryInput.value = detectedPath;
    binaryInput.dispatchEvent(new Event('input', {bubbles: true}));
  }
  if (status) status.textContent = pick.kind + ' · ' + (pick.version || '버전 미확인') + (detectedPath ? ' · ' + detectedPath : '');
  toast('ok', pick.kind + ' CLI를 선택했습니다. 저장하세요.');
}
function testLabel(provider, mode) {
  if (provider === 'cli') return mode === 'inference' ? '연결 테스트' : '감지 확인';
  return mode === 'inference' ? '추론 테스트' : '모델 확인';
}

function renderSettings(force) {
  if (!CONFIG) return;
  const host = document.getElementById('settings');
  if (!force && host.contains(document.activeElement)) return;
  const drafts = [];
  for (const [provider, spec] of Object.entries(PROVIDERS)) {
    for (const [name, , type] of spec.fields) {
      if (!DIRTY.has(provider + ':' + name)) continue;
      const id = 'cfg-' + provider + '-' + name;
      const input = document.getElementById(id);
      if (input) drafts.push({id, type, value: type === 'switch' ? input.checked : input.value});
    }
  }
  host.innerHTML = Object.entries(PROVIDERS).map(([provider, spec]) => {
    const rows = spec.fields.map(([name, label, type, placeholder, hint, badge, options]) => {
      const field = fieldValue(provider, name);
      const id = `cfg-${provider}-${name}`;
      const dirty = DIRTY.has(`${provider}:${name}`);
      if (type === 'switch') {
        return `<div class="field"><label>${esc(label)}<span class="req">${esc(badge)}</span></label>
          <label class="switch"><input type="checkbox" id="${id}" data-provider="${provider}" data-name="${name}"
            ${field.value === 'true' ? 'checked' : ''}><span class="track"></span>
            <span>${field.value === 'true' ? '허용' : '허용 안 함'}</span></label>
          <p class="hint">${esc(hint)}</p></div>`;
      }
      if (type === 'select') {
        const current = field.value || '';
        const choices = ['<option value="">선택하세요</option>'].concat((options || []).map(option =>
          `<option value="${esc(option)}"${option === current ? ' selected' : ''}>${option === 'grok' ? 'grok (1.0.77 검증 · 격리 제한)' : esc(option)}</option>`)).join('');
        return `<div class="field${dirty ? ' invalid' : ''}" data-field="${provider}:${name}">
          <label for="${id}">${esc(label)}<span class="req">${esc(badge)}</span></label>
          <div class="input-group"><select class="input" id="${id}" data-provider="${provider}" data-name="${name}" data-secret="0">${choices}</select></div>
          <p class="hint">${esc(hint)}</p></div>`;
      }
      const value = field.secret ? '' : esc(field.value || '');
      const effectivePlaceholder = field.secret && field.set
        ? `저장됨 (${field.preview}) — 변경할 때만 입력` : placeholder;
      const picker = name.endsWith('_MODEL')
        ? `<button class="btn btn-sm btn-ghost" type="button" data-picker="${provider}" data-picker-field="${name}">목록</button>` : '';
      const reveal = field.secret && type === 'password'
        ? `<button class="btn btn-sm btn-ghost" type="button" data-reveal="${id}">보기</button>` : '';
      const cleared = CLEAR.has(`${provider}:${name}`);
      const eraser = field.clearable && (field.set || cleared)
        ? `<button class="btn btn-sm btn-ghost" type="button" data-clear="${provider}:${name}">${cleared ? '취소' : '지우기'}</button>` : '';
      return `<div class="field${dirty ? ' invalid' : ''}" data-field="${provider}:${name}">
        <label for="${id}">${esc(label)}<span class="req">${esc(badge)}</span></label>
        <div class="input-group"><input class="input" id="${id}" type="${type}" value="${value}"
          placeholder="${esc(effectivePlaceholder)}" data-provider="${provider}" data-name="${name}"
          data-secret="${field.secret ? '1' : '0'}" autocomplete="off" spellcheck="false"${cleared ? ' disabled' : ''}>${reveal}${picker}${eraser}</div>
        <p class="hint">${esc(hint)}</p></div>`;
    }).join('');
    const dirtyCount = spec.fields.filter(([name]) => DIRTY.has(`${provider}:${name}`)).length;
    const stored = spec.fields.map(([name, label]) => {
      const field = fieldValue(provider, name);
      if (field.secret) {
        return kv(label, field.set ? `<span class="mono">${esc(field.preview)}</span>`
                                   : '<span class="empty">설정 안 됨</span>');
      }
      return kv(label, field.value ? esc(field.value) : '<span class="empty">설정 안 됨</span>');
    }).join('');
    return `<section class="card col-12" id="card-${provider}">
      <header class="card-h">
        <div><h2>${esc(spec.title)}</h2><p class="sub">${esc(spec.file)}</p></div>
        <span class="save-state ${dirtyCount ? 'dirty' : ''}" id="state-${provider}">
          ${dirtyCount ? `저장되지 않은 변경 ${dirtyCount}` : '저장됨'}</span>
      </header>
      <div class="card-b">
        ${settingsNotice(provider)}
        ${cliExtra(provider)}
        ${localExtra(provider)}
        ${providerReady(provider) ? '' : `<div class="notice"><b>아직 설정이 없습니다.</b>
          값을 입력하고 <b>모델 확인</b>으로 검증한 뒤 <b>저장</b>하세요. 모델 확인은 저장 전 값으로도 실행됩니다.</div>`}
        <div class="setting-form">${rows}</div><p class="hint" id="impact-${provider}" role="status" aria-live="polite"></p>
        <div class="actions">
          <button class="btn btn-primary" data-busy-key="${provider}" onclick="saveSettings('${provider}')">저장</button>
          <button class="btn" data-busy-key="${provider}:metadata" onclick="runTest('${provider}','metadata')">${testLabel(provider, 'metadata')}</button>
          <button class="btn" data-busy-key="${provider}:inference" onclick="runTest('${provider}','inference')">${testLabel(provider, 'inference')}${provider === 'cli' ? ' (외부 호출)' : ''}</button>
          <button class="btn" type="button" data-busy-key="${provider}:tool_roundtrip" onclick="runToolRoundtrip('${provider}')">도구 왕복 검사</button>
        </div>
        ${provider !== 'cli' ? `<details class="stored"><summary class="stored-title">인증 정보 삭제 · 서비스 초기화</summary>
          <p class="hint">삭제는 되돌릴 수 없습니다. 현재 설정, 정해진 백업과 구형 설정의 관리 대상 항목만 지웁니다. 별도 주석과 외부 복사본은 남을 수 있습니다.</p>
          <p class="hint">다른 서비스와 기본 선택, 실행 중인 세션, 환경변수, 외부 백업과 제공자 키는 변경되지 않습니다. 세션을 종료하고 다시 실행하세요.</p>
          <div class="actions"><button class="btn btn-sm" type="button" data-busy-key="${provider}:reset" onclick="resetProvider('${provider}','credential')">인증 정보 삭제</button>
          <button class="btn btn-sm" type="button" data-busy-key="${provider}:reset" onclick="resetProvider('${provider}','service')">서비스 설정 초기화</button></div></details>` : ''}
        <div class="result" id="res-${provider}"></div>
        <div class="hairline"></div>
        <details class="stored"><summary class="stored-title">저장된 값 자세히 보기</summary>${stored}</details>
      </div></section>`;
  }).join('');
  for (const draft of drafts) {
    const input = document.getElementById(draft.id);
    if (!input) continue;
    if (draft.type === 'switch') {
      input.checked = draft.value;
      const label = input.parentElement?.querySelector('span:last-child');
      if (label) label.textContent = draft.value ? '허용' : '허용 안 함';
    } else {
      input.value = draft.value;
    }
  }
  wireSettings();
  renderPicker();
  renderSessionImpact();
  Object.keys(PROVIDERS).forEach(provider => renderResult(provider));
}

let SELECTED = null;

function initialProvider() {
  let saved = null;
  try { saved = localStorage.getItem('routeyard.provider') || localStorage.getItem('openclaude.provider'); } catch (error) { saved = null; }
  if (saved && PROVIDERS[saved]) return saved;
  const pending = Object.keys(PROVIDERS).filter(provider => provider !== 'cli').find(provider => !providerReady(provider));
  return pending || 'openrouter';
}

function applyVisibility() {
  Object.keys(PROVIDERS).forEach(provider => {
    const card = document.getElementById(`card-${provider}`);
    if (card) card.hidden = provider !== SELECTED;
  });
}

function renderPicker() {
  const select = document.getElementById('provider-select');
  if (!select) return;
  if (!SELECTED) SELECTED = initialProvider();
  select.innerHTML = Object.entries(PROVIDERS).map(([provider, spec]) =>
    `<option value="${provider}"${provider === SELECTED ? ' selected' : ''}>${esc(spec.title)} · ${providerReady(provider) ? '설정됨' : '설정 필요'}</option>`).join('');
  applyVisibility();
}

function autoFillLocalHttpException(input) {
  if (input.dataset.provider !== 'local' || input.dataset.name !== 'LOCAL_LLM_URL') return;
  const url = (input.value || '').trim();
  let loopback = true;
  try { const host = new URL(url).hostname; loopback = host === '127.0.0.1' || host === '::1'; } catch (error) { loopback = true; }
  if (!url.startsWith('http://') || loopback) return;
  const exception = document.getElementById('cfg-local-LOCAL_LLM_HTTP_URL');
  if (exception && !exception.disabled && exception.value === '') {
    exception.value = url;
    exception.dispatchEvent(new Event('input', {bubbles: true}));
  }
}

function wireSettings() {
  document.querySelectorAll('#settings .input').forEach(input => {
    input.addEventListener('input', () => {
      const key = `${input.dataset.provider}:${input.dataset.name}`;
      const original = fieldValue(input.dataset.provider, input.dataset.name);
      const current = input.dataset.secret === '1' ? input.value : input.value;
      const changed = input.dataset.secret === '1' ? current !== '' : current !== (original.value || '');
      if (changed) DIRTY.add(key); else DIRTY.delete(key);
      const field = input.closest('.field');
      if (field) field.classList.toggle('invalid', false);
      autoFillLocalHttpException(input);
      updateSaveState(input.dataset.provider);
      renderSessionImpact();
    });
  });
  document.querySelectorAll('#settings .switch input').forEach(input => {
    input.addEventListener('change', () => {
      const key = input.dataset.provider + ':' + input.dataset.name;
      const original = fieldValue(input.dataset.provider, input.dataset.name);
      if (input.checked === (original.value === 'true')) DIRTY.delete(key); else DIRTY.add(key);
      const label = input.parentElement.querySelector('span:last-child');
      if (label) label.textContent = input.checked ? '허용' : '허용 안 함';
      updateSaveState(input.dataset.provider);
      renderSessionImpact();
    });
  });
  document.querySelectorAll('#settings [data-picker]').forEach(button => {
    button.addEventListener('click', () => openModelPicker(button.dataset.picker, button.dataset.pickerField));
  });
  document.querySelectorAll('#settings select.input').forEach(select => {
    select.addEventListener('change', () => select.dispatchEvent(new Event('input', {bubbles: true})));
  });
  document.querySelectorAll('#settings [data-clear]').forEach(button => {
    button.addEventListener('click', () => {
      const key = button.dataset.clear;
      const [provider, name] = key.split(':');
      const input = document.getElementById(`cfg-${provider}-${name}`);
      const cleared = !CLEAR.has(key);
      if (cleared) { CLEAR.add(key); DIRTY.add(key); }
      else { CLEAR.delete(key); if (!input || input.value === '') DIRTY.delete(key); }
      if (input) { input.disabled = cleared; if (cleared) input.value = ''; }
      button.textContent = cleared ? '취소' : '지우기';
      updateSaveState(provider);
    });
  });
  document.querySelectorAll('#settings [data-reveal]').forEach(button => {
    button.addEventListener('click', () => {
      const input = document.getElementById(button.dataset.reveal);
      if (!input) return;
      const reveal = input.type === 'password';
      input.type = reveal ? 'text' : 'password';
      button.textContent = reveal ? '숨기기' : '보기';
    });
  });
}

function updateSaveState(provider) {
  const spec = PROVIDERS[provider];
  const count = spec.fields.filter(([name]) => DIRTY.has(`${provider}:${name}`)).length;
  const node = document.getElementById(`state-${provider}`);
  if (!node) return;
  node.textContent = count ? `저장되지 않은 변경 ${count}` : '저장됨';
  node.classList.toggle('dirty', count > 0);
}

function setBusy(key, flag) {
  if (flag) BUSY.add(key); else BUSY.delete(key);
  document.querySelectorAll(`[data-busy-key="${key}"]`).forEach(button => {
    button.disabled = flag;
    button.classList.toggle('loading', flag);
  });
}

function collect(provider) {
  const values = {};
  for (const [name, , type] of PROVIDERS[provider].fields) {
    const element = document.getElementById(`cfg-${provider}-${name}`);
    if (!element) continue;
    values[name] = type === 'switch' ? (element.checked ? 'true' : 'false') : element.value;
  }
  return values;
}

function clearList(provider) {
  return PROVIDERS[provider].fields.map(([name]) => name).filter(name => CLEAR.has(`${provider}:${name}`));
}

async function post(path, payload) {
  const response = await fetch(path, {method:'POST',
    headers:{'content-type':'application/json', 'x-dashboard-token':TOKEN},
    body: JSON.stringify(payload)});
  return response.json();
}

async function saveSettings(provider) {
  if (BUSY.has(provider)) return;
  setBusy(provider, true);
  let result;
  const values = collect(provider), clear = clearList(provider);
  const changes = Object.fromEntries(Object.entries(values).filter(([name]) =>
    DIRTY.has(provider + ':' + name) && !clear.includes(name)));
  try { result = await post('/api/config', {provider, values: changes, clear}); }
  catch (error) { result = {saved:false, error:'connection_failed'}; }
  setBusy(provider, false);
  if (result.saved) {
    const current = collect(provider);
    PROVIDERS[provider].fields.forEach(([name]) => {
      const key = provider + ':' + name;
      if (values[name] === current[name] && clear.includes(name) === CLEAR.has(key)) {
        DIRTY.delete(key);
        CLEAR.delete(key);
      } else {
        DIRTY.add(key);
      }
    });
    CONFIG = {...CONFIG, ...result.config};
    RESULTS[provider] = {ok:true, reason:'saved'};
    renderSettings(true);
    renderResult(provider, '저장했습니다. 새 세션부터 적용됩니다.');
    toast('ok', `${PROVIDERS[provider].title} 설정을 저장했습니다`);
  } else {
    RESULTS[provider] = {error: result.error, detail: result.detail, line: result.line};
    renderSettings(true);
    renderResult(provider);
    toast('bad', (ERROR_TEXT[result.error] || '저장에 실패했습니다') + (result.detail ? ` [${result.detail}${result.line ? ' 줄 ' + result.line : ''}]` : ''));
  }
}

async function resetProvider(provider, scope) {
  if (!['openrouter', 'local'].includes(provider) || !['credential', 'service'].includes(scope)) return;
  if (DIRTY.size || CLEAR.size) {
    toast('warn', '저장되지 않은 변경을 먼저 저장하거나 페이지를 새로고침하세요.');
    return;
  }
  const title = PROVIDERS[provider].title;
  const what = scope === 'credential' ? '인증 정보만 삭제' : '서비스 설정 전체 초기화';
  if (!window.confirm(`${title}: ${what}하시겠습니까?\n\n설정 파일·기존 백업·구형 설정의 해당 관리 항목이 삭제되며 되돌릴 수 없습니다. 별도 주석·외부 복사본은 남을 수 있습니다. 다른 서비스와 기본 선택, 실행 중 세션·환경변수·제공자 키는 변경되지 않습니다. 현재 세션을 종료하고 다시 실행해야 반영됩니다.`)) return;
  setBusy(`${provider}:reset`, true);
  let result;
  try { result = await post('/api/config-reset', {provider, scope}); }
  catch (error) { result = {error: 'connection_failed'}; }
  try {
    const response = await fetch('/api/config', {cache:'no-store', headers:{'x-dashboard-token':TOKEN}});
    if (!response.ok) throw new Error('reload_failed');
    CONFIG = await response.json();
    renderSettings(true);
  } catch (error) {
    setBusy(`${provider}:reset`, false);
    toast('bad', '결과를 확인할 수 없습니다. 페이지를 새로고침해 설정 상태를 확인하세요.');
    return;
  }
  setBusy(`${provider}:reset`, false);
  if (result.reset) {
    RESULTS[provider] = null;
    renderResult(provider, `${what} 완료. 새 세션부터 적용됩니다.`);
    toast('ok', `${title} ${what} 완료`);
  } else {
    renderResult(provider, '삭제가 완료되지 않았습니다. 일부 파일만 변경됐을 수 있으니 설정 상태를 확인하세요.');
    toast('bad', '삭제 실패: 일부 파일에 정보가 남아 있을 수 있습니다.');
  }
}

async function runTest(provider, mode) {
  const key = `${provider}:${mode}`;
  setBusy(key, true);
  renderResult(provider, provider === 'cli' ? (mode === 'inference' ? 'CLI 연결을 확인하는 중… (최대 제한 시간까지 걸립니다)' : 'CLI를 감지하는 중…') : (mode === 'inference' ? '추론을 확인하는 중…' : '모델 목록을 확인하는 중…'));
  let result;
  try { result = await post('/api/test', {provider, mode, values: collect(provider)}); }
  catch (error) { result = {ok:false, reason:'connection_failed', mode}; }
  setBusy(key, false);
  RESULTS[provider] = {...result, mode};
  renderResult(provider);
  if (provider === 'cli') loadCli();
  toast(result.ok ? 'ok' : 'warn',
    `${PROVIDERS[provider].title} ${testLabel(provider, mode)} ${result.ok ? '성공' : '실패'}`);
}

function renderResult(provider, pending) {
  const box = document.getElementById(`res-${provider}`);
  if (!box) return;
  if (pending) { box.innerHTML = `<p class="empty">${esc(pending)}</p>`; return; }
  const result = RESULTS[provider];
  if (!result) { box.innerHTML = '<p class="empty">아직 테스트하지 않았습니다. 변경 사항은 새 세션부터 적용됩니다.</p>'; return; }
  if (result.reason === 'saved') {
    box.innerHTML = '<div class="result-line ok"><span class="dot"></span>저장 완료 · 새 세션부터 적용됩니다</div>';
    return;
  }
  if (result.error) {
    box.innerHTML = `<div class="result-line bad"><span class="dot"></span>${esc(ERROR_TEXT[result.error] || result.error)}${result.detail ? esc(` [${result.detail}${result.line ? ' 줄 ' + result.line : ''}]`) : ''}</div>`;
    return;
  }
  const label = testLabel(provider, result.mode);
  const text = TEST_TEXT[result.reason] || result.reason || '알 수 없는 결과';
  const chips = [
    result.model ? `<span class="chip">${esc(result.model)}</span>` : '',
    result.status ? `<span class="chip">HTTP ${esc(result.status)}</span>` : '',
    result.model_count !== undefined ? `<span class="chip">모델 ${num(result.model_count)}개</span>` : '',
    result.version ? `<span class="chip">v${esc(result.version)}</span>` : '',
    (result.exit_code !== undefined && result.exit_code !== null) ? `<span class="chip">종료 코드 ${esc(result.exit_code)}</span>` : '',
    result.elapsed_ms ? `<span class="chip">${num(Math.round(result.elapsed_ms / 100) / 10)}초</span>` : '',
  ].filter(Boolean).join('');
  box.innerHTML = `<div class="result-line ${result.ok ? 'ok' : 'bad'}"><span class="dot"></span>${esc(label)} · ${esc(text)}</div>
    ${chips ? `<div class="result-meta">${chips}</div>` : ''}`;
}

const providerSelect = document.getElementById('provider-select');
if (providerSelect) providerSelect.addEventListener('change', () => {
  if (!PROVIDERS[providerSelect.value]) return;
  SELECTED = providerSelect.value;
  try { localStorage.setItem('routeyard.provider', SELECTED); } catch (error) { /* a per-viewer convenience only */ }
  applyVisibility();
});

loadConfig();
loadCli();

const GUIDE = `<section class="card col-12"><header class="card-h">
  <div><h2>저장한 설정 적용하기</h2><p class="sub">설정은 새 세션부터 적용됩니다</p></div></header>
  <div class="card-b">
    <ol class="steps">
      <li>위에서 <b>사용할 서비스</b>를 고르고, 값을 입력한 뒤 <b>모델 확인</b>으로 검증하고 <b>저장</b>합니다.</li>
      <li>진행 중인 요청을 마치고 세션을 종료한 뒤 <code>RouteYard.ps1</code>을 다시 실행합니다.</li>
      <li>대시보드에서 현재 세션과 최근 경로를 확인합니다. 연결 테스트에는 외부 호출과 비용이 발생할 수 있습니다.</li>
    </ol>
    <div class="hairline"></div>
    <div class="meta-line"><span class="k">보안</span><span>키는 브라우저로 다시 전송되지 않고, 저장에는 세션 토큰이 필요합니다.</span></div>
    <div class="meta-line"><span class="k">백업</span><span>저장 전 내용은 <span class="mono">routeyard.config.yaml.bak</span>에 남습니다.</span></div>
    <div class="actions"><a class="btn" href="/">대시보드로 이동</a></div>
  </div></section>`;

let pickerSequence = 0;
function cliCatalogNote(data, count) {
  const source = {codex_local_cache:'Codex \ub85c\uceec \uce90\uc2dc'}[data.source] || '\ucd9c\ucc98 \ubbf8\ud655\uc778';
  const age = Number.isFinite(data.age_seconds) && data.age_seconds >= 0 ? ` \u00b7 ${Math.round(data.age_seconds)}\ucd08 \uc804 \uac31\uc2e0` : '';
  return `${count}\uac1c \ubaa8\ub378 \u00b7 ${source}${age} \u00b7 \ud604\uc7ac \uacc4\uc815 \uc0ac\uc6a9 \uac00\ub2a5 \uc5ec\ubd80\uc640 \ucd5c\uc2e0\uc131\uc740 \ud655\uc778\ub418\uc9c0 \uc54a\uc558\uc2b5\ub2c8\ub2e4`;
}
function cliCatalogError(code) {
  return ({not_supported:'\uc774 CLI\ub294 \ubaa8\ub378 \ubaa9\ub85d \uc870\ud68c\ub97c \uc9c0\uc6d0\ud558\uc9c0 \uc54a\uc2b5\ub2c8\ub2e4.',
    cache_unavailable:'Codex \ubaa8\ub378 \uce90\uc2dc\uac00 \uc5c6\uc2b5\ub2c8\ub2e4.', cache_invalid:'Codex \uce90\uc2dc \ud615\uc2dd\uc774 \uc62c\ubc14\ub974\uc9c0 \uc54a\uc2b5\ub2c8\ub2e4.',
    empty_catalog:'\ud45c\uc2dc\ud560 \ubaa8\ub378\uc774 \uc5c6\uc2b5\ub2c8\ub2e4.', invalid_cli_kind:'CLI \uc885\ub958\ub97c \uba3c\uc800 \uc120\ud0dd\ud558\uc138\uc694.'})[code] || '\ubaa9\ub85d\uc744 \uac00\uc838\uc624\uc9c0 \ubabb\ud588\uc2b5\ub2c8\ub2e4.';
}
async function openModelPicker(provider, fieldName) {
  const spec = PROVIDERS[provider];
  const cliKind = provider === 'cli' ? document.getElementById('cfg-cli-CLI_KIND')?.value : null;
  const sequence = ++pickerSequence;
  // The pressed button names its own field: a provider can have more than one model.
  const modelField = fieldName || spec.fields.find(([name]) => name.endsWith('_MODEL'))?.[0];
  const target = modelField ? document.getElementById(`cfg-${provider}-${modelField}`) : null;
  const modal = document.createElement('div');
  modal.className = 'modal-backdrop';
  modal.innerHTML = `<div class="modal" role="dialog" aria-modal="true" aria-label="${esc(spec.title)} 모델 목록">
    <header class="modal-h">
      <div><h3>${esc(spec.title)} 모델</h3><p class="hint" id="picker-note">불러오는 중…</p></div>
      <button class="btn btn-sm btn-ghost" type="button" data-close>닫기</button>
    </header>
    <div class="modal-b">
      <input class="input" id="picker-search" placeholder="모델 검색…" autocomplete="off" spellcheck="false">
      <div class="model-list" id="picker-list"><p class="empty">불러오는 중…</p></div>
    </div></div>`;
  document.body.appendChild(modal);
  let closed = false;
  const close = () => { closed = true; modal.remove(); document.removeEventListener('keydown', onKey); };
  modal.addEventListener('click', event => {
    if (event.target === modal || event.target.closest('[data-close]')) close();
  });
  const onKey = event => {
    if (event.key === 'Escape') { close(); document.removeEventListener('keydown', onKey); }
  };
  document.addEventListener('keydown', onKey);

  let models = [];
  let data = null;
  // The saved address and key never reach the page (their inputs stay empty), so an untouched
  // connection is listed by the server from what it stored. An edited one needs the key typed again: it is never sent to a new address.
  const savedConnection = provider === 'local'
    && !document.getElementById('cfg-local-LOCAL_LLM_API_KEY')?.value
    && !['URL', 'HTTP_URL', 'MODELS_URL', 'CA_FILE', 'ALLOW_REMOTE'].some(name => DIRTY.has(`local:LOCAL_LLM_${name}`))
    && !CLEAR.has('local:LOCAL_LLM_API_KEY')
    && !!fieldValue('local', 'LOCAL_LLM_URL').set
    && (document.getElementById('cfg-local-LOCAL_LLM_URL')?.value || '') === (fieldValue('local', 'LOCAL_LLM_URL').value || '');
  if (provider === 'local' && !savedConnection) {
    const endpoint = document.getElementById('cfg-local-LOCAL_LLM_URL')?.value || '';
    const secret = document.getElementById('cfg-local-LOCAL_LLM_API_KEY')?.value || '';
    if (!endpoint || !secret) {
      document.getElementById('picker-note').textContent = '저장하지 않은 주소나 연결 설정은 API 키를 다시 입력해야 목록을 불러옵니다. 저장하면 저장된 키로 조회합니다. 키가 필요 없는 서버면 아무 값이나 입력해도 됩니다.';
    } else {
      try { data = await post('/api/models-search', {provider:'local', url: endpoint, key: secret, allow_remote: !!(document.getElementById('cfg-local-LOCAL_LLM_ALLOW_REMOTE')?.checked), http_url: (document.getElementById('cfg-local-LOCAL_LLM_HTTP_URL')?.value || '').trim(), ca_file: (document.getElementById('cfg-local-LOCAL_LLM_CA_FILE')?.value || '').trim()}); }
      catch (error) { data = null; }
    }
  } else {
    const response = await fetch(`/api/models?provider=${encodeURIComponent(provider)}` + (provider === 'cli' ? `&kind=${encodeURIComponent(cliKind || '')}` : '') + (savedConnection ? '&refresh=1' : ''), { headers: { 'x-dashboard-token': TOKEN } });
    try { data = await response.json(); } catch (error) { data = null; }
  }
  if (closed || sequence !== pickerSequence || (provider === 'cli' && document.getElementById('cfg-cli-CLI_KIND')?.value !== cliKind)) { close(); return; }
  if (!data) {
    if (provider === 'local') { document.getElementById('picker-list').innerHTML = '<p class="empty">입력한 주소와 키를 확인한 뒤 다시 시도하세요</p>'; return; }
    close(); return;
  }
  models = Array.isArray(data.models) ? data.models.filter(model => model && typeof model.id === 'string' && typeof model.name === 'string') : [];
  try {
    document.getElementById('picker-note').textContent = provider === 'cli' ?
      (data.ok ? cliCatalogNote(data, models.length) + (cliKind === 'grok' ? ' \u00b7 Grok 1.0.77 \uac80\uc99d\ub428' : '') : cliCatalogError(data.error) + ' \ubaa8\ub378 ID\ub97c \uc9c1\uc811 \uc785\ub825\ud560 \uc218 \uc788\uc2b5\ub2c8\ub2e4.') : data.ok
      ? `${models.length}개 모델${data.cached ? ' · 캐시' : ''}` +
        (data.age_seconds ? ` · ${Math.round(data.age_seconds)}초 전` : '')
      : (provider === 'local' && data.error === 'invalid_local_url'
        ? 'Messages URL을 확인하세요 — http(s)://호스트:포트 또는 …/v1까지만 입력하면 /v1/messages가 자동 적용됩니다. /chat/completions 같은 다른 경로는 이 서비스로 라우팅할 수 없습니다.'
        : (ERROR_TEXT[data.error] || data.error || '목록을 가져오지 못했습니다'));
  } catch (error) {
    if (closed || sequence !== pickerSequence || (provider === 'cli' && document.getElementById('cfg-cli-CLI_KIND')?.value !== cliKind)) { close(); return; }
    document.getElementById('picker-note').textContent = '목록을 가져오지 못했습니다';
  }

  const list = document.getElementById('picker-list');
  const renderRows = filter => {
    const needle = (filter || '').toLowerCase();
    const rows = models.filter(model => !needle ||
      model.id.toLowerCase().includes(needle) || model.name.toLowerCase().includes(needle));
    list.innerHTML = rows.length ? rows.slice(0, 400).map(model => {
      const meta = [model.context_length ? num(model.context_length) + ' ctx' : '',
        model.prompt_usd_per_m != null ? '$' + model.prompt_usd_per_m + '/M' : ''].filter(Boolean).join(' · ');
      return `<button type="button" class="model-row" data-id="${esc(model.id)}">
        <span class="mono">${esc(model.id)}</span><span class="meta">${esc(meta)}</span></button>`;
    }).join('') : '<p class="empty">일치하는 모델이 없습니다</p>';
  };
  renderRows('');
  document.getElementById('picker-search').addEventListener('input', event =>
    renderRows(event.target.value.trim()));
  list.addEventListener('click', event => {
    const row = event.target.closest('.model-row');
    if (!row || !target || closed || sequence !== pickerSequence || (provider === 'cli' && document.getElementById('cfg-cli-CLI_KIND')?.value !== cliKind)) { close(); return; }
    target.value = row.dataset.id;
    target.dispatchEvent(new Event('input', { bubbles: true }));
    close();
    document.removeEventListener('keydown', onKey);
    toast('ok', row.dataset.id + ' 선택 · 저장을 눌러 적용');
  });
}

document.getElementById('guide').innerHTML = GUIDE;
document.getElementById('stamp').textContent = '모델·키 설정과 연결 확인 · 저장은 새 세션부터 적용';
// loadConfig() already ran above; a second call in the same tick only duplicates the request.

// Mark the service a live routed session is using, so a dual-install is visible here.
const _renderPickerBase = renderPicker;
renderPicker = function () {
  _renderPickerBase();
  const select = document.getElementById('provider-select');
  if (!select || !select.options) return;
  const active = CONFIG && CONFIG.active_session && CONFIG.active_session.provider;
  for (const option of select.options) {
    if (active && option.value === active) option.textContent += ' · 현재 세션';
  }
  select.title = '편집할 서비스의 설정입니다. 기본 실행 서비스는 별도 영역에서 저장하세요.';
};

function renderDefaultCli() {
  const options = document.getElementById('default-cli-options');
  if (options) options.hidden = document.getElementById('default-provider').value !== 'cli';
}

function renderDefaultProvider() {
  const select = document.getElementById('default-provider');
  const status = document.getElementById('default-provider-status');
  if (!select || !status) return;
  const error = CONFIG && CONFIG.default_provider_error;
  const provider = CONFIG && CONFIG.default_provider;
  if (error) {
    select.value = '';
    status.textContent = '기본값을 읽지 못했습니다. 설정 파일을 확인하거나 올바른 기본값을 다시 저장하세요.';
    return;
  }
  select.value = ['auto', 'openrouter', 'local', 'cli', 'sonnet'].includes(provider) ? provider : 'auto';
  const dualToggle = document.getElementById('dual-provider');
  if (dualToggle) dualToggle.checked = CONFIG.dual_provider === true;
  const titles = {auto:'자동 선택', openrouter:'OpenRouter', local:'Local LLM', cli:'CLI', sonnet:'원본 Claude Sonnet'};
  renderDefaultCli();
  const active = CONFIG && CONFIG.active_session && CONFIG.active_session.provider;
  status.textContent = '저장된 기본값: ' + titles[select.value] +
    (active ? ' · 현재 세션: ' + (titles[active] || active) : '') +
    ' · 실행 명령: .\\RouteYard.ps1';
}
const renderPickerWithSettings = renderPicker;
renderPicker = function () {
  renderPickerWithSettings();
  renderDefaultProvider();
};
async function saveDualProvider(enabled) {
  const status = document.getElementById('default-provider-status');
  try {
    const result = await post('/api/default-provider', {provider: document.getElementById('default-provider').value, dual_provider: enabled});
    if (result.saved) {
      CONFIG.dual_provider = enabled;
      if (status) status.textContent = enabled
        ? '이중 공급자 별칭을 켰습니다. 다음 새 세션의 /model에서 Local↔OpenRouter를 전환할 수 있습니다.'
        : '이중 공급자 별칭을 껐습니다. 다음 새 세션부터 단일 공급자로 실행됩니다.';
    }
  } catch (error) {
    if (status) status.textContent = '대시보드 연결이 끊겼습니다. 서버 실행 상태를 확인하세요.';
  }
}

async function saveDefaultProvider() {
  const select = document.getElementById('default-provider');
  const button = document.getElementById('save-default-provider');
  const status = document.getElementById('default-provider-status');
  if (!CONFIG) {
    status.textContent = '설정을 먼저 읽어야 합니다. 페이지를 새로고침하세요.';
    return;
  }
  const provider = select.value;
  if (!['auto', 'openrouter', 'local', 'cli', 'sonnet'].includes(provider)) {
    status.textContent = '자동 선택, OpenRouter, Local LLM 또는 CLI를 선택하세요.';
    return;
  }
  button.disabled = true;
  try {
    const result = await post('/api/default-provider', {provider});
    if (!result.saved) {
      const messages = {
        default_provider_not_configured:'선택한 서비스의 필수 설정을 먼저 저장하세요.',
        invalid_default_provider:'기본 실행 서비스로 지정할 수 없는 항목입니다.',
        config_invalid:'설정 파일의 형식 또는 항목을 확인하세요.',
        write_failed:'설정을 저장하지 못했습니다. 파일 쓰기 권한을 확인하세요.',
        token_required:'페이지를 새로고침한 뒤 다시 저장하세요.',
        origin_rejected:'대시보드 주소로 직접 접속한 뒤 다시 저장하세요.',
        rate_limited:'저장 요청이 많습니다. 잠시 후 다시 시도하세요.'
      };
      status.textContent = messages[result.error] || '선택한 서비스의 설정과 모델 ID를 확인한 뒤 다시 저장하세요.';
      return;
    }
    CONFIG.default_provider = result.default_provider;
    CONFIG.default_provider_error = null;
    renderDefaultProvider();
    status.textContent += ' · 저장 완료. 다음 새 세션부터 적용됩니다.';
  } catch (error) {
    status.textContent = '대시보드 연결이 끊겼습니다. 서버 실행 상태를 확인하세요.';
  } finally {
    button.disabled = false;
  }
}

let SESSION_DIAGNOSTICS = null;
function renderSessionImpact() {
  const labels = {local:'Local LLM',openrouter:'OpenRouter',cli:'CLI',sonnet:'원본 Claude Sonnet',auto:'자동 선택'};
  const active = SESSION_DIAGNOSTICS?.session?.active === true ? SESSION_DIAGNOSTICS.session : null;
  const knownProvider = active && labels[active.provider] ? labels[active.provider] : null;
  const model = active?.requested_model ? `요청 모델 ${active.requested_model}` : '요청 모델 미보고';
  const reported = active?.loaded_model ? `실제 보고 모델 ${active.loaded_model}` : '실제 모델 미보고';
  const current = knownProvider ? `조회 당시 프록시 세션: ${knownProvider} · ${model} · ${reported}. `
    : '현재 프록시 세션을 확인하지 못했습니다. 직접 실행한 Sonnet은 여기에서 확인되지 않습니다. ';
  const effect = '저장해도 실행 중인 세션의 모델은 바뀌지 않고 다음 새 세션부터 적용됩니다. 진행 중인 작업을 마친 뒤 재실행하세요. 기존 대화를 이어가면 모델별 도구·문맥 해석이 달라질 수 있습니다.';
  const selected = document.getElementById('default-provider')?.value;
  const defaultImpact = document.getElementById('default-session-impact');
  if (defaultImpact) defaultImpact.textContent = current + (labels[selected] ? `선택한 다음 실행: ${labels[selected]}. ` : '') + effect;
  for (const provider of Object.keys(PROVIDERS)) {
    const node = document.getElementById(`impact-${provider}`);
    if (!node) continue;
    const modelKey = PROVIDERS[provider].fields.find(([name]) => name.endsWith('_MODEL'))?.[0];
    const editingModel = modelKey && DIRTY.has(`${provider}:${modelKey}`);
    const editingKind = provider === 'cli' && DIRTY.has('cli:CLI_KIND');
    node.textContent = (editingModel || editingKind ? '모델 또는 CLI 종류 변경을 저장하기 전입니다. ' : '') + current + effect;
  }
}
async function loadSessionDiagnostics() {
  try {
    const response = await fetch('/api/diagnostics', {cache:'no-store'});
    SESSION_DIAGNOSTICS = response.ok ? await response.json() : null;
  } catch (_) { SESSION_DIAGNOSTICS = null; }
  renderSessionImpact();
}
document.getElementById('default-provider')?.addEventListener('change', renderSessionImpact);
loadSessionDiagnostics();

async function runToolRoundtrip(provider) {
  if (!PROVIDERS[provider] || BUSY.has(`${provider}:tool_roundtrip`)) return;
  const hasChanges = PROVIDERS[provider].fields.some(([name]) => DIRTY.has(`${provider}:${name}`) || CLEAR.has(`${provider}:${name}`));
  if (hasChanges) { renderResult(provider, '변경한 설정을 저장한 뒤 검사해 주세요.'); return; }
  const key = `${provider}:tool_roundtrip`;
  setBusy(key, true);
  renderResult(provider, '도구 왕복 검사 중 · 저장 설정으로 최대 세 번 추론합니다.');
  let result;
  try { result = await post('/api/test', {provider, mode:'tool_roundtrip'}); }
  catch (_) { result = {ok:false, reason:'probe_failed'}; }
  setBusy(key, false);
  RESULTS[provider] = {...result, mode:'tool_roundtrip'};
  renderResult(provider);
}
const renderResultBeforeToolProbe = renderResult;
renderResult = function(provider, pending) {
  const result = RESULTS[provider];
  if (pending || !result || result.mode !== 'tool_roundtrip') return renderResultBeforeToolProbe(provider, pending);
  const reasons = {passed:'도구 왕복 통과', invalid_tool_proposal:'도구 호출 또는 인자 검증 실패',
    continuation_failed:'도구 결과에 대한 응답 검증 실패', probe_busy:'다른 도구 검사가 진행 중입니다',
    probe_timeout:'검사 시간 초과', probe_failed:'검사를 완료하지 못했습니다'};
  const model = value => value === true ? '일치' : value === false ? '불일치' : '미확인';
  const usage = value => value === true ? '입출력 보고' : '전체 사용량 미보고';
  const thinking = result.thinking === 'present' ? '발견됨' : result.thinking === 'absent' ? '발생 없음(평문 응답)' :
    result.thinking === 'invalid' ? '형식 오류' : result.thinking === 'error' ? '검사 실패' : '미확인';
  const box = document.getElementById(`res-${provider}`);
  if (!box) return;
  const status = reasons[result.reason] || '검사를 완료하지 못했습니다';
  const modelMismatch = result.first_model_matches_requested === false || result.second_model_matches_requested === false;
  const modelUnknown = result.first_model_matches_requested !== true || (result.tool_proposal_valid === true && result.second_model_matches_requested !== true);
  const tone = !result.ok ? 'bad' : modelMismatch || modelUnknown ? 'warn' : 'ok';
  box.innerHTML = `<div class="result-line ${tone}"><span class="dot"></span>도구 왕복 검사 · ${esc(status)}</div>
    <p class="hint">검사 시작 시 저장된 설정의 백엔드 직접 검사입니다. 현재 Claude Code 세션과 원본 Sonnet 동등성은 검증하지 않습니다.</p>
    <p class="hint">보고 모델 일치: 첫 응답 ${model(result.first_model_matches_requested)} · 두 번째 응답 ${model(result.second_model_matches_requested)}. 사용량: 첫 응답 ${usage(result.first_usage_reported)} · 두 번째 응답 ${usage(result.second_usage_reported)}.</p>
    <p class="hint">추론(thinking) 블록: ${esc(thinking)}. 발생하면 --local-compat 세션에서 추론 내역이 표시됩니다.</p>`;
};
function localExtra(provider) {
  if (provider !== 'local') return '';
  return `<div class="notice"><b>Agent Teams·추론(thinking)</b>을 로컬 모델로 사용할 때는 <code>--local-compat</code> 세션으로 실행하세요. 일반 로컬 세션은 thinking 요청을 비활성화하며(서버가 thinking 블록을 반환하면 그 턴이 실패) 로컬 병렬은 기본 2턴으로 제한됩니다(환경 변수 <code>ROUTE_LOCAL_CONCURRENCY</code>로 조정). <b>도구 왕복 검사</b>의 "추론(thinking) 블록" 결과가 이 서버의 추론 능력을 알려 줍니다.</div>`;
}

let configHistoryToken = '';
async function loadConfigHistory() {
  const box = document.getElementById('config-history');
  try {
    const response = await fetch('/api/config-history', {cache:'no-store', headers:{'x-dashboard-token':TOKEN}});
    if (!response.ok) throw new Error('조회 실패');
    const data = await response.json();
    configHistoryToken = data.token;
    const previous = {};
    const rows = data.entries.map(entry => {
      const old = previous[entry.provider];
      previous[entry.provider] = entry.values;
      const changes = Object.keys(entry.values).filter(key => !old || old[key] !== entry.values[key])
        .map(key => `${esc(key)}: ${esc(old ? old[key] : '')} → ${esc(entry.values[key])}`).join(', ');
      return `<li><b>#${entry.id} ${esc(entry.provider)}</b> ${changes || '변경 없음'} ` +
        `<button type="button" class="btn btn-sm" data-revision="${entry.id}" data-provider="${esc(entry.provider)}">복원</button></li>`;
    });
    box.innerHTML = rows.length ? '<ol>' + rows.reverse().join('') + '</ol>' : '<p>기록된 이력이 없습니다.</p>';
  } catch (_) { box.textContent = '이력을 불러오지 못했습니다.'; }
}
document.getElementById('history-refresh').addEventListener('click', loadConfigHistory);
document.getElementById('config-history').addEventListener('click', async event => {
  const button = event.target.closest('button[data-revision]');
  if (!button || !confirm('이 revision의 기록된 설정만 복원합니까? 인증정보와 주소는 유지됩니다.')) return;
  try {
    const response = await fetch('/api/config-history-restore', {method:'POST',
      headers:{'content-type':'application/json','x-dashboard-token':TOKEN},
      body:JSON.stringify({provider:button.dataset.provider, revision:Number(button.dataset.revision), token:configHistoryToken})});
    if (!response.ok) { const result = await response.json(); throw new Error(result.error); }
    await loadConfig(true); await loadConfigHistory();
  } catch (error) { document.getElementById('config-history').textContent = '복원 실패: ' + error.message + ' (이력을 다시 조회하세요)'; }
});

const providerEndpointSequences = new WeakMap();
function initOpenRouterProviderPicker() {
  const field = document.getElementById('cfg-openrouter-OPENROUTER_UPSTREAM_PROVIDER');
  const model = document.getElementById('cfg-openrouter-OPENROUTER_MODEL');
  if (!field || !model || field.dataset.endpointPicker === '1') return;
  const wrap = field.closest('.field');
  if (!wrap) return;
  const id = field.id, original = fieldValue('openrouter', 'OPENROUTER_UPSTREAM_PROVIDER');
  field.dataset.endpointPicker = '1'; field.type = 'hidden';
  const label = wrap.querySelector(`label[for="${id}"]`);
  const picker = document.createElement('select');
  picker.className = 'input'; picker.id = id + '-select';
  picker.setAttribute('aria-label', 'OpenRouter 모델별 상류 공급자');
  if (label) label.htmlFor = picker.id;
  const manualWrap = document.createElement('div');
  manualWrap.className = 'provider-endpoint-manual'; manualWrap.hidden = true;
  const manualLabel = document.createElement('label'); manualLabel.htmlFor = id + '-manual';
  manualLabel.textContent = '공급자 slug 직접 입력';
  const manual = document.createElement('input');
  manual.className = 'input'; manual.id = id + '-manual'; manual.type = 'text';
  manual.dataset.provider = 'openrouter'; manual.dataset.name = 'OPENROUTER_UPSTREAM_PROVIDER'; manual.dataset.secret = '0';
  manual.setAttribute('aria-label', '공급자 slug 직접 입력');
  manual.placeholder = 'provider/variant'; manual.autocomplete = 'off'; manual.spellcheck = false;
  manualWrap.append(manualLabel, manual);
  const status = document.createElement('p'); status.className = 'hint';
  status.id = id + '-status'; status.setAttribute('role', 'status'); status.setAttribute('aria-live', 'polite');
  status.textContent = '모델을 선택하면 해당 모델의 지원 공급자 목록을 불러옵니다.';
  field.insertAdjacentElement('afterend', picker);
  picker.insertAdjacentElement('afterend', manualWrap);
  manualWrap.insertAdjacentElement('afterend', status);
  let endpoints = [];
  const setValue = value => {
    field.value = value;
    field.dispatchEvent(new Event('input', {bubbles:true}));
  };
  const renderChoices = (rows, saved) => {
    endpoints = Array.isArray(rows) ? rows : [];
    const found = endpoints.some(row => row.slug === saved);
    picker.innerHTML = '<option value="">Auto · OpenRouter 자동 선택</option>' +
      endpoints.map(row => {
        const suffix = [row.variant, Number.isSafeInteger(row.context_length) ? num(row.context_length) + ' ctx' : null,
          typeof row.prompt_usd_per_m === 'number' ? '$' + row.prompt_usd_per_m + '/M in' : null].filter(Boolean).join(' · ');
        return `<option value="${esc(row.slug)}">${esc(row.name)} · ${esc(row.slug)}${suffix ? ' · ' + esc(suffix) : ''}</option>`;
      }).join('') +
      (!found && saved ? `<option value="__saved_manual__">현재 저장값 · ${esc(saved)}</option>` : '') +
      '<option value="__manual__">직접 입력…</option>';
    if (saved && found) { picker.value = saved; manual.value = saved; manualWrap.hidden = true; }
    else if (saved) { picker.value = '__saved_manual__'; manual.value = saved; manualWrap.hidden = false; }
    else { picker.value = ''; manual.value = ''; manualWrap.hidden = true; }
  };
  const load = async () => {
    const sequence = (providerEndpointSequences.get(field) || 0) + 1;
    providerEndpointSequences.set(field, sequence);
    const modelId = model.value.trim();
    if (!modelId) { renderChoices([], field.value); status.textContent = '모델 ID를 입력하면 지원 공급자를 불러옵니다.'; return; }
    status.textContent = '선택한 모델의 공급자를 불러오는 중…';
    try {
      const response = await fetch('/api/provider-endpoints?model=' + encodeURIComponent(modelId),
        {headers:{'x-dashboard-token':TOKEN},cache:'no-store'});
      const data = await response.json();
      if (!response.ok) throw new Error(response.status === 429 ? '목록 요청이 많습니다. 잠시 뒤 모델을 다시 선택하세요.' : '공급자 목록을 불러오지 못했습니다.');
      if (providerEndpointSequences.get(field) !== sequence || model.value.trim() !== modelId) return;
      if (!data.ok) throw new Error(data.error === 'empty_catalog' ? '이 모델의 공개 endpoint 목록이 비어 있습니다.' : '공급자 목록을 불러오지 못했습니다.');
      renderChoices(data.endpoints, field.value);
      const savedMissing = field.value && !endpoints.some(row => row.slug === field.value);
      const listNote = data.truncated ? ' · 일부만 표시' : '';
      status.textContent = savedMissing
        ? `현재 저장 slug는 목록에 없습니다. 기존 값을 유지했습니다. · ${data.endpoints.length}개 endpoint${listNote} · ${modelId}`
        : `${data.endpoints.length}개 endpoint${listNote} · ${modelId} 기준 · 목록은 바뀔 수 있습니다.`;
    } catch (error) {
      if (providerEndpointSequences.get(field) !== sequence) return;
      renderChoices([], field.value);
      status.textContent = (error && error.message) || '공급자 목록을 불러오지 못했습니다. 직접 입력할 수 있습니다.';
    }
  };
  picker.addEventListener('change', () => {
    if (picker.value === '__manual__' || picker.value === '__saved_manual__') {
      manualWrap.hidden = false; manual.value = field.value; manual.focus(); return;
    }
    manualWrap.hidden = true; manual.value = picker.value; setValue(picker.value);
  });
  manual.addEventListener('input', () => setValue(manual.value.trim()));
  let timer;
  const refresh = () => { clearTimeout(timer); timer = setTimeout(load, 400); };
  model.addEventListener('input', refresh);
  model.addEventListener('change', refresh);
  load();
}
const renderSettingsWithProviderEndpointPicker = renderSettings;
renderSettings = function(force) {
  renderSettingsWithProviderEndpointPicker(force);
  initOpenRouterProviderPicker();
};
