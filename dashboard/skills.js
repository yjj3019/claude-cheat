
// The skills page lists the SKILL.md folders discovery found. It shows descriptions and
// paths only: the body is fetched per skill, and the server resolves a skill *name* to the
// file discovery already found, so this page cannot ask for an arbitrary path.
const SKILL_TEXT = {
  manifest_invalid: '스킬 설정 파일이 올바르지 않습니다', manifest_unreadable: '스킬 설정 파일을 읽지 못했습니다',
  manifest_too_large: '스킬 설정 파일이 너무 큽니다', manifest_busy: '다른 편집이 진행 중입니다. 잠시 후 다시 시도하세요',
  skill_not_found: '스킬을 찾지 못했습니다', skill_unreadable: 'SKILL.md를 읽지 못했습니다',
  skill_invalid: 'SKILL.md 형식이 올바르지 않습니다', skill_too_large: 'SKILL.md가 너무 큽니다',
  skills_failed: '스킬 작업에 실패했습니다', rate_limited: '요청이 너무 많습니다. 잠시 후 다시 시도하세요',
  token_required: '쓰기 토큰이 없습니다. 런처가 출력한 #token=… 주소로 접속하세요',
  unknown_action: '알 수 없는 요청입니다', invalid_payload: '요청 형식 오류',
};
const SKILL_DETAIL_TEXT = {
  name: '이름', description: '설명', description_empty: '설명', description_too_long: '설명 길이',
  when_to_use: '사용 시점', allowed_tools_item: 'allowed-tools 항목', paths_item_too_long: 'paths 길이',
  frontmatter_line: '머리말 형식', frontmatter_indent: '머리말 들여쓰기', frontmatter_duplicate_key: '머리말 중복 키',
  frontmatter_unterminated: '머리말 종료 구분선', frontmatter_too_large: '머리말 크기',
  encoding: 'UTF-8 인코딩', control_character: '제어 문자', pinned_item: '고정 이름',
  pinned_duplicate: '중복된 고정', pinned_too_many: '고정 개수', apply_to_sessions: '세션 전달 값',
  root: '최상위 형식', version: 'version 값', json: 'JSON 형식',
};

let PINNED = new Set(), SKILL_BODY_NAME = '', SKILLS = [], SKILL_USAGE = {};

// Evidence, not a score: the proxy records a skill name when a session read its SKILL.md or
// called the Skill tool. A skill with no row is "no evidence yet", never "unused".
function skillUsageChip(name) {
  const row = SKILL_USAGE[String(name).toLowerCase()];
  if (!row) return '<p class="hint">사용 증거 없음</p>';
  const when = row.last_at ? new Date(row.last_at).toLocaleString() : '—';
  const via = row.via === 'skill' ? '호출' : '읽음';
  return `<p class="hint">사용 증거: ${Number(row.count) || 0}회 · ${via} · 마지막 ${esc(when)}</p>`;
}

// Same codes the session block reports: the page names the pattern instead of the text, so
// the reason a skill is withheld is visible without printing the payload into the DOM.
const SKILL_AUDIT_TEXT = {
  ignore_instructions: '지시 무시 문구', role_override: '역할 교체 문구', shell_pipe: '파이프 실행',
  encoded_command: '인코딩된 명령', credential: '자격증명 패턴', bidi_control: '양방향 제어 문자',
  zero_width: '보이지 않는 문자', control_character: '제어 문자',
};
function skillAuditNames(codes) {
  return (codes || []).map(code => SKILL_AUDIT_TEXT[code] || code).join(', ');
}

function skillError(result) {
  const code = (result && result.error) || 'skills_failed';
  const detail = result && result.detail ? ' · ' + (SKILL_DETAIL_TEXT[result.detail] || result.detail) : '';
  return (SKILL_TEXT[code] || code) + detail;
}
function skillStatus(id, text, isError) {
  const node = document.getElementById(id);
  if (!node) return;
  node.textContent = text;
  node.classList.toggle('error', isError === true);
}
async function skillRequest(body) {
  try {
    const response = await fetch('/api/skills', {method: 'POST', cache: 'no-store',
      headers: {'content-type': 'application/json', 'x-dashboard-token': TOKEN},
      body: JSON.stringify(body)});
    let data = {};
    try { data = await response.json(); } catch (error) {}
    if (!response.ok && !data.error) data.error = response.status === 429 ? 'rate_limited' : 'skills_failed';
    return data;
  } catch (error) {
    return {error: 'skills_failed'};
  }
}

function skillBadges(skill) {
  const badges = [];
  if (skill.error) badges.push('<span class="pill pill-bad">형식 오류</span>');
  else if (skill.shadowed_by) badges.push(`<span class="pill pill-mute">가려짐 · ${esc(skill.shadowed_by)}</span>`);
  else badges.push('<span class="pill pill-ok">사용 가능</span>');
  if (skill.disable_model_invocation) badges.push('<span class="pill pill-warn">모델 비노출</span>');
  if (skill.injection && skill.injection.length) badges.push(
    `<span class="pill pill-bad">세션 제외 · ${esc(skillAuditNames(skill.injection))}</span>`);
  if (skill.user_invocable === false) badges.push('<span class="pill pill-mute">직접 호출 전용</span>');
  if (skill.tokens) badges.push(`<span class="pill pill-mute">~${esc(skill.tokens)} 토큰</span>`);
  return badges.join(' ');
}

function skillCard(skill) {
  const pinned = PINNED.has(skill.name);
  const tools = (skill.allowed_tools || []).join(', ');
  const paths = (skill.paths || []).join(', ');
  const detail = skill.error ? esc(skillError(skill)) : esc(skill.description || '설명 없음');
  return `<article class="connector-card">
    <header class="connector-head"><div><h3>${esc(skill.name)}</h3>${skillBadges(skill)}</div>
      <div class="connector-actions">
        ${skill.usable === false ? '' : `<button class="btn btn-sm${pinned ? ' btn-primary' : ' btn-ghost'}" type="button"
          onclick="pinSkill('${esc(skill.name)}', ${pinned ? 'false' : 'true'})">${pinned ? '고정 해제' : '세션에 고정'}</button>`}
        ${skill.error ? '' : `<button class="btn btn-sm btn-ghost" type="button" onclick="showSkillBody('${esc(skill.name)}')">본문</button>`}
      </div></header>
    <p class="hint">${detail}</p>
    ${skill.when_to_use ? `<p class="hint">사용 시점: ${esc(skill.when_to_use)}</p>` : ''}
    ${tools ? `<p class="hint">도구: ${esc(tools)}</p>` : ''}
    ${paths ? `<p class="hint">경로: ${esc(paths)}</p>` : ''}
    <p class="hint">${esc(skill.path || '')}</p>
    ${skillUsageChip(skill.name)}
  </article>`;
}

function renderSkills(data) {
  const entries = Array.isArray(data && data.skills) ? data.skills : [];
  SKILLS = entries;
  PINNED = new Set(Array.isArray(data && data.pinned) ? data.pinned : []);
  const usable = entries.filter(skill => skill.usable).length;
  const broken = entries.filter(skill => skill.error).length;
  const flagged = entries.filter(skill => skill.injection && skill.injection.length).length;
  skillStatus('skills-status', entries.length
    ? `${entries.length}개 · 사용 가능 ${usable}개${broken ? ` · 형식 오류 ${broken}개` : ''}`
      + `${flagged ? ` · 세션 제외 ${flagged}개` : ''}${PINNED.size ? ` · 고정 ${PINNED.size}개` : ''}`
    : '스킬을 찾지 못했습니다. 프로젝트의 .openclaude/skills/<이름>/SKILL.md에 추가하세요.',
    broken > 0 || flagged > 0);
  const list = document.getElementById('skills-list');
  if (list) list.innerHTML = entries.map(skillCard).join('');
  const apply = document.getElementById('skills-apply');
  if (apply) apply.checked = data.apply_to_sessions === true;
  const picker = document.getElementById('skill-body-name');
  if (picker) {
    const previous = picker.value || SKILL_BODY_NAME;
    picker.innerHTML = '<option value="">선택하세요</option>' + entries.filter(skill => !skill.error).map(skill =>
      `<option value="${esc(skill.name)}"${skill.name === previous ? ' selected' : ''}>${esc(skill.name)}</option>`).join('');
  }
}

async function loadSkills(verbose) {
  skillStatus('skills-status', '불러오는 중…');
  const data = await skillRequest({action: 'list'});
  if (data.error) {
    skillStatus('skills-status', skillError(data), true);
    return data;
  }
  renderSkills(data);
  await loadSkillUsage();
  if (verbose) toast('ok', '스킬 목록을 새로 읽었습니다');
  return data;
}

// A session's evidence arrives with its next request, so this is a separate read: the list
// must stay fast even when the instance folders have grown.
async function loadSkillUsage() {
  const pill = document.getElementById('skill-usage-pill');
  const text = document.getElementById('skill-usage-text');
  const data = await skillRequest({action: 'usage'});
  if (data.error) {
    if (pill) { pill.className = 'pill pill-bad'; pill.textContent = '오류'; }
    if (text) text.textContent = skillError(data);
    return data;
  }
  const rows = (data && data.skills) || {};
  SKILL_USAGE = {};
  Object.keys(rows).forEach(name => { SKILL_USAGE[name.toLowerCase()] = rows[name]; });
  const events = Number(data.events) || 0;
  const names = Object.keys(rows);
  const last = names.map(name => rows[name].last_at).filter(Boolean).sort().pop();
  if (pill) {
    pill.className = 'pill ' + (events ? 'pill-ok' : 'pill-mute');
    pill.textContent = events ? events + '건' : '없음';
  }
  if (text) {
    text.textContent = events
      ? `${names.length}개 스킬이 세션에서 확인되었습니다 · 마지막 ${new Date(last).toLocaleString()}`
        + (data.truncated ? ' · 최근 것만 집계' : '')
      : '아직 증거가 없습니다. 세션이 SKILL.md를 읽거나 Skill 도구를 호출하면 다음 요청에서 기록됩니다.';
  }
  const list = document.getElementById('skills-list');
  if (list && SKILLS.length) list.innerHTML = SKILLS.map(skillCard).join('');
  return data;
}

async function pinSkill(name, pinned) {
  const data = await skillRequest({action: pinned ? 'pin' : 'unpin', name});
  if (data.error) {
    skillStatus('skills-status', skillError(data), true);
    return data;
  }
  renderSkills(data);
  toast('ok', pinned ? name + ' 스킬을 세션에 고정했습니다' : name + ' 고정을 해제했습니다');
  return data;
}

async function setSessionSkills(enabled) {
  const data = await skillRequest({action: 'session', enabled: enabled === true});
  if (data.error) {
    skillStatus('skills-status', skillError(data), true);
    return data;
  }
  renderSkills(data);
  toast('ok', enabled ? '다음 로컬 세션에 스킬 안내를 전달합니다' : '세션에 스킬 안내를 전달하지 않습니다');
  return data;
}

async function showSkillBody(name) {
  const picker = document.getElementById('skill-body-name');
  if (picker && name) picker.value = name;
  return loadSkillBody(name);
}

async function loadSkillBody(name) {
  const view = document.getElementById('skill-body-text');
  if (!name) {
    if (view) { view.hidden = true; view.textContent = ''; }
    skillStatus('skill-body-status', '스킬을 선택하세요.');
    return;
  }
  SKILL_BODY_NAME = name;
  skillStatus('skill-body-status', '불러오는 중…');
  const data = await skillRequest({action: 'body', name});
  if (data.error) {
    skillStatus('skill-body-status', skillError(data), true);
    if (view) view.hidden = true;
    return;
  }
  const flagged = Array.isArray(data.injection) ? data.injection : [];
  skillStatus('skill-body-status',
    `${data.name} · ${data.path} · ~${data.tokens} 토큰`
      + (flagged.length ? ` · 세션에 넣지 않음 (${skillAuditNames(flagged)})` : ''),
    flagged.length > 0);
  if (view) {
    view.textContent = data.body || '(본문이 비어 있습니다)';
    view.hidden = false;
  }
}

document.addEventListener('DOMContentLoaded', () => { loadSkills(false); });
