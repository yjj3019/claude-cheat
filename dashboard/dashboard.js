/* ---------- dashboard ---------- */
function renderHeader(data) {
  const routing = data.routing || {};
  const state = routing.state || 'unknown';
  const pill = document.getElementById('live-pill');
  const active = Boolean(data.active_session && data.proxy_metrics && !data.proxy_metrics.stale);
  const lastProvider = routing.last?.provider;
  const currentWarning = active && (data.proxy_stale === true ||
    (data.alerts || []).some(alert => ['snapshot_refresh_failed', 'snapshot_stale'].includes(alert.code)));
  let signal = 'neutral';
  let description = state === 'idle' && active ? '유휴' : '상태 미확인';
  if (active && state === 'plan' && lastProvider === 'plan') {
    signal = 'red'; description = 'Plan 우회 중';
  } else if (currentWarning) {
    signal = 'warn'; description = data.proxy_stale ? '실행기 갱신 필요' : '상태 갱신 경고';
  } else if (active && state === 'external' && ['local', 'openrouter', 'cli'].includes(lastProvider)) {
    signal = 'green'; description = routingStateText(routing) || '외부 서비스 사용 중';
  }
  pill.className = 'pill signal-' + signal;
  pill.setAttribute('aria-label', '라우팅 상태: ' + description);
  document.getElementById('live-text').textContent = description;
  const age = routing.last && routing.last.age_seconds;
  const ageText = age === null || age === undefined ? '기록 없음'
    : age < 60 ? `${Math.round(age)}초 전` : `${Math.round(age / 60)}분 전`;
  const stamp = document.getElementById('stamp');
  const segments = (Array.isArray(data.summary_parts) && data.summary_parts.length ? data.summary_parts : (data.summary || '').split(' · '));
  stamp.innerHTML = segments.filter(Boolean).map((part, index) => `${index ? '<span class="sep" aria-hidden="true">·</span>' : ''}<span class="seg">${esc(part)}</span>`).join('');
  stamp.title = (data.summary ? data.summary + ' · ' : '') + `${data.model || '모델 미설정'} · 마지막 결정 ${ageText} · 갱신 ${new Date(data.generated_at).toLocaleTimeString('ko-KR')}` +
    (data.snapshot_age_seconds === null || data.snapshot_age_seconds === undefined ? '' : ` · 서버 스냅샷 ${Math.round(data.snapshot_age_seconds)}초 전${data.snapshot_error ? ' · 갱신 실패' : ''}`);
}


function renderAlerts(data) {
  const host = document.getElementById('alerts');
  const alerts = data.alerts || [];
  const guide = data.configured ? '' :
    `<div class="alert info"><span class="icon">i</span><div><b>처음 설정하기</b>
      <span class="txt">아래 설정에서 모델과 키를 입력하고 <b>모델 확인</b> → <b>저장</b>을 누른 뒤
      <code>RouteYard.ps1</code>로 세션을 시작하세요. 저장한 값은 새 세션부터 적용됩니다.</span></div></div>`;
  // An insight with the same code already explains the banner in place, so show it once.
  const explained = new Set((data.insights || []).map(item => item.code));
  const shown = alerts.filter(alert => alert.code !== 'plan_state' && !explained.has(alert.code));
  host.innerHTML = guide + shown.map(alert => {
    const icon = alert.level === 'critical' ? '!' : alert.level === 'warn' ? '!' : 'i';
    const action = alert.command
      ? `<button class="btn btn-sm btn-ghost" style="margin-top:9px" data-copy="${esc(alert.command)}">명령 복사</button>`
      : '';
    return `<div class="alert ${esc(alert.level)}"><span class="icon">${icon}</span>
      <div><b>${esc(alert.title)}</b><span class="txt">${esc(alert.detail)}</span>${action}</div></div>`;
  }).join('');
}

// The proxy keeps at most 60 observed minute buckets. Missing minutes are gaps, not invented samples.
let gatewayLast = null;
let flowMotionOverride = true; // This page only; never changes the operating system preference.
function flowMotionAllowed() {
  const reduced = typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  return flowMotionOverride === null ? !reduced : flowMotionOverride;
}
document.addEventListener('click', event => {
  if (!event.target.closest?.('[data-flow-motion]')) return;
  flowMotionOverride = !flowMotionAllowed();
  if (SNAP) renderGrid(SNAP);
  document.getElementById('flow-motion-toggle')?.focus?.({preventScroll:true});
});
function historyLine(rows, key, unit, color) {
  const points = rows.map((row, index) => ({index, value:key(row), time:row.minute})).filter(p => p.value !== null && Number.isFinite(p.value) && p.value >= 0);
  if (!points.length) return '<p class="empty">측정된 데이터가 없습니다.</p>';
  const peak = Math.max(0, ...points.map(p => p.value));
  const max = Math.max(1, peak);
  const first = Date.parse(rows[0].minute), last = Date.parse(rows[rows.length - 1].minute);
  const span = Math.max(60000, last - first);
  const coords = points.map(p => ({...p, x: 12 + (Date.parse(p.time) - first) / span * 476, y: 92 - p.value / max * 76}));
  const segments = [];
  for (let i = 1; i < coords.length; i++) if (Date.parse(coords[i].time) - Date.parse(coords[i-1].time) === 60000)
    segments.push(`<line x1="${coords[i-1].x.toFixed(2)}" y1="${coords[i-1].y.toFixed(2)}" x2="${coords[i].x.toFixed(2)}" y2="${coords[i].y.toFixed(2)}"/>`);
  const dots = coords.map(p => `<circle cx="${p.x.toFixed(2)}" cy="${p.y.toFixed(2)}" r="3"><title>${esc(p.time)}: ${p.value.toFixed(2)} ${unit}</title></circle>`).join('');
  return `<div class="trend-scale">${peak > 0 ? '최대 ' + peak.toFixed(2) + ' ' + unit : '관측값 없음(0)'}</div><svg class="trend-svg" viewBox="0 0 500 100" preserveAspectRatio="none" role="img" aria-label="${esc(unit)} 관측 추이, ${points.length}개 구간. 상세 표 참조"><path class="trend-grid" d="M12 16 H488 M12 54 H488 M12 92 H488"/><g class="trend-line ${color}">${segments.join('')}${dots}</g></svg><div class="trend-axis"><span>${esc(rows[0].minute.slice(11,16))} UTC</span><span>${esc(rows[rows.length-1].minute.slice(11,16))} UTC</span></div>`;
}
function renderGrid(data) {
  const chartDetailsOpen = document.getElementById('chart-details')?.open === true;
  const focusedDisclosure = document.activeElement?.id;
  const detailOpen = id => document.getElementById(id)?.open === true ? ' open' : '';
  const disclosure = (id, title, subtitle, content) => `<details id="${id}" class="dashboard-details col-12"${detailOpen(id)}><summary id="${id}-toggle"><span>${title}</span><small>${subtitle}</small></summary><div class="grid diagnostic-grid">${content}</div></details>`;
  const routing = data.routing || {}, usage = data.usage || {}, account = data.account || {};
  const last = routing.last || {};
  const liveConfig = data.active_session && data.proxy_metrics && !data.proxy_metrics.stale ? (data.proxy_metrics.configuration || {}) : {};
  const counts = routing.counts || {external:0, plan:0};
  const short = routing.short || {minutes:10, counts:{external:0, plan:0}};
  const total = (counts.external || 0) + (counts.plan || 0);
  const share = total ? Math.round((counts.external || 0) / total * 100) : 0;

  const statusCard = card('지금 상태', '마지막 라우팅 결정',
    `<div class="metric"><span class="k">경로</span>
       <span class="v" style="font-size:19px">${esc(routingStateText(routing) || routing.state || '—')}</span></div>
     <div class="metric-list">
       ${kv('사유', esc([last.reason, last.detail].filter(Boolean).join(' / ') || '—'), true)}
       ${kv('실행 서비스', esc(data.active_session ? ({local:'Local LLM',openrouter:'OpenRouter',cli:'CLI'}[data.active_session.provider] || '보고되지 않음') : '세션 없음'))}
       ${data.active_session?.provider === 'cli' ? kv('CLI 엔진', esc(({claude:'Claude Code',codex:'Codex',grok:'Grok'})[liveConfig?.cliKind] || '보고되지 않음')) + kv('요청 모델', esc(liveConfig?.requestedModel || 'CLI 기본값')) : ''}
       ${kv('로드 모델', `<span class="mono">${esc(liveConfig.model || (data.active_session ? '보고되지 않음' : '세션 없음'))}</span>`)}
       ${kv('최근 처리 모델', `<span class="mono">${esc(last.model || '보고되지 않음')}</span>`)}
       ${kv('프록시 시작', esc(routing.proxy_started_at ? new Date(routing.proxy_started_at).toLocaleString('ko-KR') : '—'))}
       ${kv('프록시 코드', esc(routing.proxy_code ? new Date(routing.proxy_code).toLocaleString('ko-KR') : '—'))}
       ${kv('소스 수정', esc(data.proxy_modified_at ? new Date(data.proxy_modified_at).toLocaleString('ko-KR') : '—'))}
       ${data.proxy_stale ? '<div class="row-kv"><span class="k">프록시</span><span class="v" style="color:var(--warn)">코드보다 오래됨 · 재시작 필요</span></div>' : ''}
     </div>`, 'col-3');

  const splitCard = card(`최근 ${routing.window_minutes || 60}분 경로 비율`, '라우팅 로그 · 요청 건수',
    !total ? '<p class="empty">최근 구간의 라우팅 로그가 없습니다. 이 기간에는 경로 비율을 표시할 수 없습니다.</p>' : `<div class="route-chart" role="img" aria-label="외부 모델 ${num(counts.external)}건 ${share}%, Plan ${num(counts.plan)}건 ${100-share}%">
       <span class="route-external" style="width:${share}%"></span><span class="route-plan" style="width:${100-share}%"></span></div>
     <div class="route-legend"><span><i class="key-external"></i>외부 모델 <b>${num(counts.external)}건 · ${share}%</b></span>
       <span><i class="key-plan"></i>Plan <b>${num(counts.plan)}건 · ${100-share}%</b></span></div>
     <div class="metric-list">
       ${kv('전체', num(total) + '건')}
       ${kv(`최근 ${short.minutes}분`, `외부 모델 ${num(short.counts.external)} / Plan ${num(short.counts.plan)}`)}
       ${kv('회로 차단', num(routing.circuit_opens) + '회')}
     </div>`, 'col-4');

  const limit = account.limit_usd, spent = account.spent_usd, remaining = account.remaining_usd;
  const used = limit && spent !== null && spent !== undefined ? Math.min(100, Math.round(spent / limit * 100)) : 0;
  const creditCard = card('크레딧', account.error === 'not_applicable' ? '현재 서비스에는 적용되지 않음' : 'OpenRouter 키 한도',
    account.error === 'not_applicable' ? '<p class="hint">현재 서비스는 OpenRouter 크레딧·단가 조회 대상이 아닙니다.</p>' : account.ok ? `<div class="metric"><span class="k">남은 금액</span><span class="v">${usd(remaining)}</span></div>
      <div class="bar"><i style="width:${used}%"></i></div>
      <div class="metric-list">
        ${kv('이번 달 사용', usd(spent))}
        ${kv('한도', usd(limit))}
        ${kv('리셋', esc(account.reset || '—') + (account.resets_at ? ' · ' + new Date(account.resets_at).toLocaleDateString('ko-KR') : ''))}
      </div>`
    : `<div class="metric"><span class="k">상태</span><span class="v" style="font-size:18px;color:var(--fg-3)">확인 불가</span></div>
       <div class="metric-list">${kv('사유', esc(account.error || 'unknown'), true)}</div>`, 'col-3');

  const today = usage.today || {external:[0,0,0,0], plan:[0,0,0,0]};
  const cliUsageNote = (data.provider === 'cli' || data.active_session?.provider === 'cli')
    ? '<p class="hint">CLI 응답의 토큰은 CLI가 보고한 경우에만 세션 기록에 남습니다. 미보고 값은 0으로 추정하지 않으며, CLI 비용은 표시하지 않습니다.</p>' : '';
  const tokensCard = card('오늘 사용량', '토큰과 추정 비용',
    `<div class="metric"><span class="k">외부·Local·CLI 토큰</span><span class="v">${num(tokens(today.external))}</span></div>
     <div class="metric-list">
       ${kv('Plan 토큰', num(tokens(today.plan)))}
       ${kv('입력 / 출력', `${num(today.external[0])} / ${num(today.external[1])}`)}
       ${kv('캐시 읽기 / 생성', `${num(today.external[2])} / ${num(today.external[3])}`)}
       ${kv('캐시 1h 생성', num((usage.today_cache_write_1h || {}).external || 0))}
       ${kv('캐시 적중률', Number.isFinite(usage.today_external_cache_hit_percent) ? `${usage.today_external_cache_hit_percent.toFixed(1)}%` : '측정 불가')}
       ${kv('추정 비용(오늘)', `<span style="color:var(--ok)" title="${esc(costProvenanceTip(usage.cost))}">${usd(usage.today_cost_usd ?? usage.cost_usd)}${costStatusSuffix(usage.cost && usage.cost.status)}</span>`)}
     </div>${cliUsageNote}`, 'col-3');

  const pm = data.proxy_metrics;
  const strip = list => `<div class="metrics-strip">${list.map(([key, value]) =>
    `<div class="m"><span class="k">${esc(key)}</span><span class="v">${value}</span></div>`).join('')}</div>`;
  const metricNumber = value => typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : null;
  const metricValue = value => metricNumber(value) === null ? '—' : num(value);
  const metricLatency = value => {
    const p50 = metricNumber(value?.p50), p95 = metricNumber(value?.p95), count = metricNumber(value?.count);
    return p50 === null || p95 === null ? '—' : `${p50} / ${p95} ms${count === null ? '' : ` (${num(count)}건)`}`;
  };
  const requestCount = metricNumber(pm?.requests), successCount = metricNumber(pm?.ok), failureCount = metricNumber(pm?.failed);
  const abortedCount = metricNumber(pm?.aborted);
  const completedFailureCount = failureCount === null ? null : Math.max(0, failureCount - (abortedCount || 0));
  const completed = successCount === null || completedFailureCount === null ? null : successCount + completedFailureCount;
  const uptime = metricNumber(pm?.uptimeMs);
  const startedAt = Date.parse(pm?.startedAt), measuredAt = Date.parse(data.generated_at);
  const validStart = Number.isFinite(startedAt) && Number.isFinite(measuredAt) && startedAt <= measuredAt;
  const rate = requestCount === null || uptime === null || uptime === 0 || !validStart ? '—' : `${(requestCount * 60000 / uptime).toFixed(2)} 건/분`;
  const providerPerformance = pm?.modelPerformance?.[pm?.configuration?.provider];
  const samples = metricNumber(providerPerformance?.samples), outputTokens = metricNumber(providerPerformance?.outputTokens), elapsedMs = metricNumber(providerPerformance?.elapsedMs);
  const tokenRate = samples !== null && Number.isInteger(samples) && samples > 0 && outputTokens !== null && Number.isInteger(outputTokens) && elapsedMs !== null && elapsedMs > 0
    ? `${(outputTokens * 1000 / elapsedMs).toFixed(2)} 토큰/초 (${num(samples)}건)` : '미측정';
  const errorRate = completed === null || completed === 0 ? '—' : `${(completedFailureCount * 100 / completed).toFixed(1)}% (${num(completedFailureCount)} / ${num(completed)}건 완료)`;
  const currentMetrics = data.active_session && pm && !pm.stale ? pm : null;
  const overviewRoute = currentMetrics ? (routingStateText(routing) || '라우팅 대기') : data.active_session ? '현재 상태 미확인' : '실행 중인 세션 없음';
  const planActive = currentMetrics && routing.state === 'plan' && last.provider === 'plan';
  const overviewDetail = planActive ? `마지막 Plan 경로 사유 · ${[last.reason,last.detail].filter(Boolean).join(' / ') || '미보고'}` : `로드된 외부 모델 · ${data.active_session ? (liveConfig.model || '모델 보고되지 않음') : '세션을 시작하면 모델이 표시됩니다'}`;
  const overviewLatency = currentMetrics ? metricNumber(currentMetrics.latencyMs?.external?.p95) : null;
  const overviewCompleted = completed === null ? '—' : num(completed) + '건';
  const overviewInflight = metricNumber(pm?.inflightRequests) === null ? '—' : num(pm.inflightRequests) + '건';
  const overviewItems = [
    ['요청', currentMetrics ? metricValue(requestCount) + '건' : '—', `완료 ${overviewCompleted} · 진행 ${overviewInflight}`],
    ['실패율', currentMetrics ? errorRate : '—', '완료 응답 기준 · 취소 제외'],
    ['관측 출력 속도', currentMetrics ? tokenRate : '미측정', '출력 토큰 / 전체 요청 시간'],
    ['외부 모델 p95', overviewLatency === null ? '—' : (overviewLatency / 1000).toFixed(2) + '초', '최근 외부 요청 기준'],
  ];
  const overviewCard = `<section class="card overview col-12" aria-label="현재 상태와 핵심 지표">
    <header class="card-h"><div><h2>한눈에 보기</h2><p class="sub">${currentMetrics ? '현재 프록시 세션 · 요청이 완료될 때 갱신' : '현재 세션 데이터 없음'}</p></div></header>
    <div class="card-b"><div class="overview-top"><div><div class="overview-state" role="status" aria-live="polite">${esc(overviewRoute)}</div>
    <div class="overview-model" title="${esc(overviewDetail)}">${esc(overviewDetail)}</div></div></div>
    <div class="overview-grid">${overviewItems.map(([label,value,context]) => `<div class="overview-tile"><span class="label">${esc(label)}</span><span class="value">${esc(value)}</span><span class="context">${esc(context)}</span></div>`).join('')}</div>
    <p class="hint">관측 속도에는 대기·네트워크·재시도가 포함됩니다. Plan·실패·취소·사용량 미보고 응답은 제외됩니다.</p></div></section>`;
  const historyDetailsOpen = document.getElementById('monitor-history-details')?.open === true;
  const rawHistory = Array.isArray(currentMetrics?.monitoringHistory) ? currentMetrics.monitoringHistory : [];
  const history = rawHistory.filter(row => row && typeof row.minute === 'string' && Number.isFinite(Date.parse(row.minute)) &&
    ['completed','ok','failed','aborted','latencyMsSum','tokenSamples','outputTokens','tokenElapsedMs'].every(k => metricNumber(row[k]) !== null))
    .slice(-60).sort((a,b) => Date.parse(a.minute) - Date.parse(b.minute));
  const sampleCount = row => row.completed > 0 ? row.completed : null;
  const sampleLatency = row => row.completed > 0 ? row.latencyMsSum / row.completed : null;
  const sampleErrors = row => row.ok + row.failed > 0 ? row.failed * 100 / (row.ok + row.failed) : null;
  const sampleTokenRate = row => row.tokenSamples > 0 && row.tokenElapsedMs > 0 ? row.outputTokens * 1000 / row.tokenElapsedMs : null;
  const historyBody = !history.length ? '<p class="empty">아직 시계열 측정값이 없습니다. 새 프록시에서 요청이 완료되면 표시됩니다.</p>' :
    `<div class="trend-panels">
      <div class="trend-panel"><h3>완료 요청</h3><p>분당 완료 · 취소 포함</p>${historyLine(history,sampleCount,'건/분','line-cyan')}</div>
      <div class="trend-panel"><h3>평균 응답 시간</h3><p>완료·실패·취소 포함</p>${historyLine(history,sampleLatency,'ms','line-violet')}</div>
      <div class="trend-panel"><h3>실패율</h3><p>성공·실패 기준 · 취소 제외</p>${historyLine(history,sampleErrors,'%','line-coral')}</div>
      <div class="trend-panel"><h3>관측 출력 속도</h3><p>보고된 토큰 / 전체 요청 시간</p>${historyLine(history,sampleTokenRate,'토큰/초','line-amber')}</div>
    </div><details id="trend-notes" class="measurement-notes"${detailOpen('trend-notes')}><summary id="trend-notes-toggle">측정 범위와 누락 구간</summary><p class="hint">요청 완료 시점의 분 단위 관측값입니다. 출력 속도는 사용량이 보고된 성공 응답만 포함하며 대기·네트워크·재시도 시간이 포함됩니다. 빈 구간은 선을 연결하지 않습니다. 프록시 재시작 시 초기화됩니다.</p></details>
    <details id="monitor-history-details"${historyDetailsOpen ? ' open' : ''}><summary>분별 측정값 보기</summary><div class="chart-table"><table>
      <thead><tr><th scope="col">시간 (UTC)</th><th scope="col">완료</th><th scope="col">성공</th><th scope="col">실패</th><th scope="col">취소</th><th scope="col">평균 응답 ms</th></tr></thead>
      <tbody>${history.map(row => `<tr><td>${esc(row.minute)}</td><td>${num(row.completed)}</td><td>${num(row.ok)}</td><td>${num(row.failed)}</td><td>${num(row.aborted)}</td><td>${row.completed ? (row.latencyMsSum/row.completed).toFixed(1) : '—'}</td></tr>`).join('')}</tbody></table></div></details>`;
  const historyCard = card('최근 요청 추이', '최대 60분 · 실제 완료 요청 기준', historyBody, 'col-12');
  const motionTarget = document.getElementById('gateway-motion');
  const bounds = motionTarget?.getBoundingClientRect?.();
  const visible = bounds && bounds.bottom > 0 && bounds.top < (window.innerHeight || 0);
  const reduceMotion = typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const flowProvider = currentMetrics?.configuration?.provider;
  const providers = ['local','openrouter','cli'];
  const providerNames = {local:'Local LLM',openrouter:'OpenRouter',cli:'CLI'};
  const counter = value => Number.isSafeInteger(value) && value >= 0 ? value : null;
  const takeFlow = item => {
    if (!item || typeof item !== 'object') return null;
    const keys = ['responses','inputSamples','inputTokens','outputSamples','outputTokens'];
    const values = Object.fromEntries(keys.map(key => [key,counter(item[key])]));
    return keys.every(key => values[key] !== null) ? values : null;
  };
  const observedFlow = Object.fromEntries(providers.map(provider => [provider,takeFlow(currentMetrics?.tokenFlow?.[provider])]));
  const currentCounter = currentMetrics && counter(currentMetrics.requests) !== null && typeof currentMetrics.startedAt === 'string'
    ? {started:currentMetrics.startedAt, requests:currentMetrics.requests, flow:observedFlow} : null;
  const sameSession = currentCounter && gatewayLast && currentCounter.started === gatewayLast.started && currentCounter.requests >= gatewayLast.requests;
  const newRequests = sameSession ? currentCounter.requests - gatewayLast.requests : 0;
  const flowDeltas = Object.fromEntries(providers.map(provider => {
    const current = currentCounter?.flow[provider], previous = gatewayLast?.flow[provider];
    const comparable = sameSession && current && previous && Object.keys(current).every(key => current[key] >= previous[key]);
    return [provider, comparable ? Object.fromEntries(Object.keys(current).map(key => [key,current[key] - previous[key]])) : null];
  }));
  const availableDeltas = Object.values(flowDeltas).filter(Boolean);
  const flowDelta = availableDeltas.length ? Object.fromEntries(['responses','inputSamples','inputTokens','outputSamples','outputTokens'].map(key => [key,availableDeltas.reduce((sum, row) => sum + row[key], 0)])) : null;
  gatewayLast = currentCounter;
  const motionEnabled = flowMotionAllowed();
  const animate = !document.hidden && visible && motionEnabled;
  // Usage arrives on successful completion: these are observed batches, not live token generation.
  const batchDuration = Math.max(1000, Math.min(15000, Number(data.refresh_ms) || 5000));
  const tokenParticles = amount => animate && amount > 0 ? Math.min(24, Math.ceil(Math.log2(amount + 1) * 2)) : 0;
  const particleCount = tokenParticles(flowDelta?.inputSamples > 0 ? flowDelta.inputTokens : 0);
  const outputCount = tokenParticles(flowDelta?.outputSamples > 0 ? flowDelta.outputTokens : 0);
  // A visual sequence for one completed-usage batch; it is not per-request timing.
  const pulseLevel = Math.ceil(Math.max(particleCount, outputCount) / 8);
  const flight = Math.round(batchDuration * .16);
  const pulseDelay = particleCount ? Math.round(batchDuration * .32) : 0;
  const pulseDuration = Math.round(batchDuration * .18);
  const responseStart = pulseDelay + pulseDuration;
  const particleMarkup = (count, response) => Array.from({length:count},(_,i) => {
    const start = response ? responseStart : 0;
    const spread = response ? batchDuration - responseStart - flight : batchDuration * .16;
    const delay = Math.round(start + i * Math.max(0, spread) / Math.max(1,count - 1));
    return `<i class="flow-particle${response ? ' flow-response' : ''}" style="--lane:${i % 5};--delay:${delay}ms;--flight:${flight}ms"></i>`;
  }).join('');
  const particles = particleMarkup(particleCount, false);
  const responses = particleMarkup(outputCount, true);
  const admission = flowProvider === 'local' ? currentMetrics?.localAdmission : flowProvider === 'cli' ? currentMetrics?.cliActivity : null;
  const activeSlots = counter(admission?.active), queuedSlots = counter(admission?.queued);
  const slotLimit = counter(flowProvider === 'cli' ? admission?.limit : admission?.concurrency);
  const lastFlowProvider = providers.includes(routing.last?.provider) ? routing.last.provider : null;
  const providerLabel = providerNames[lastFlowProvider || flowProvider] || '외부 서비스';
  const inflight = counter(currentMetrics?.inflightRequests);
  const turbinePhase = inflight === null ? 'unknown' : inflight > 0 ? 'active' : 'idle';
  const turbineSpinning = animate && (inflight > 0 || pulseLevel > 0);
  const turbineSpeed = 3600;
  const turbineOffset = -(Date.now() % turbineSpeed);
  const flowState = !currentMetrics ? '\uD604\uC7AC \uAD00\uCE21 \uC5C6\uC74C'
    : newRequests ? `${num(newRequests)}\uAC74 \uC694\uCCAD \uAC10\uC9C0` : inflight > 0 ? '\uD504\uB85D\uC2DC \uC694\uCCAD \uC9C4\uD589 \uC911'
    : activeSlots > 0 || queuedSlots > 0 ? `${flowProvider === 'cli' ? 'CLI' : 'Local'} \uC791\uC5C5 \uC9C4\uD589 \uC911`
    : !sameSession ? '\uCCAB \uAD00\uCE21 \u00B7 \uB2E4\uC74C \uAC31\uC2E0\uBD80\uD130 \uBE44\uAD50'
    : flowDelta?.responses > 0 ? '\uC644\uB8CC \uC751\uB2F5 \uC0AC\uC6A9\uB7C9 \uAD00\uCE21' : '\uC0C8 \uC694\uCCAD \uC5C6\uC74C';
  const activityText = activeSlots === null ? '' : flowProvider === 'cli' ? `CLI 프록시 진행 ${num(activeSlots)}건 · 백엔드 동시 한도 ${slotLimit === null ? '미보고' : num(slotLimit)}` : `Local 실행 슬롯 ${num(activeSlots)} / ${slotLimit === null ? '—' : num(slotLimit)}`;
  const queueText = queuedSlots === null ? '' : flowProvider === 'cli' ? 'CLI 별도 대기열 없음 · 한도 초과 시 거절' : `Local 대기 ${num(queuedSlots)}건`;
  const flowAmount = (kind, label) => {
    const samples = flowDelta && flowDelta[kind + 'Samples'];
    const amount = flowDelta && flowDelta[kind + 'Tokens'];
    const text = !Object.values(observedFlow).some(Boolean) ? '미확인' : !flowDelta ? '첫 관측 · 다음 갱신 대기' : samples > 0 ? `${num(amount)} 토큰 · ${num(samples)}건 보고` : flowDelta.responses > 0 ? '미보고' : '새 응답 없음';
    const width = samples > 0 ? Math.min(100, amount / 10000 * 100) : 0;
    return `<div class="flow-amount"><span>${label}</span><strong>${text}</strong><div class="flow-meter" aria-hidden="true"><i style="width:${width}%"></i></div></div>`;
  };
  const flowContributions = providers.map(provider => {
    const delta = flowDeltas[provider];
    const value = kind => !observedFlow[provider] ? '미확인' : !delta ? '비교 대기' : delta[kind + 'Samples'] > 0 ? `${num(delta[kind + 'Tokens'])} 토큰` : delta.responses > 0 ? '미보고' : '새 응답 없음';
    return `<span>${providerNames[provider]} · 입력 ${value('input')} / 출력 ${value('output')}</span>`;
  }).join(' · ');
  const partialFlow = providers.some(provider => !flowDeltas[provider]);
  const flowCard = `<section class="card flow-card col-12${motionEnabled ? ' flow-motion-enabled' : ''}" aria-label="관측 요청 흐름"><header class="card-h"><div><h2>요청 흐름</h2><p class="sub">토큰 유입 · 처리 영역 · 응답 반환</p></div><div class="flow-controls"><span class="flow-count">${flowState}</span><button type="button" class="btn btn-sm" id="flow-motion-toggle" data-flow-motion aria-pressed="${motionEnabled}" title="이 페이지에서만 적용됩니다">${motionEnabled ? '움직임 끄기' : '움직임 켜기'}</button>${!motionEnabled ? `<small>${reduceMotion && flowMotionOverride === null ? '움직임 줄이기 적용 중' : '움직임 꺼짐'}</small>` : ''}</div></header>
    <div class="card-b"><div class="gateway-scene" id="gateway-motion">
      <svg class="flow-illustration" viewBox="0 0 1000 210" preserveAspectRatio="none" aria-hidden="true" focusable="false">
        <g class="flow-svg-icons" fill="#193342" stroke="#426176" vector-effect="non-scaling-stroke"><rect x="24" y="36" width="40" height="30" rx="10"/><rect x="936" y="36" width="40" height="30" rx="10"/></g>
        <g class="flow-svg-icons" fill="none" stroke="#b8d9d5" stroke-width="1.5" vector-effect="non-scaling-stroke"><path d="M 34 43 h 20 v 16 h -20 z M 38 47 l 4 4 -4 4 M 45 55 h 5"/><rect x="946" y="43" width="20" height="6" rx="2"/><rect x="946" y="52" width="20" height="6" rx="2"/></g>
        <g class="flow-svg-wide" fill="none" stroke-width="1.5"><path d="M 220 92 H 320 M 680 92 H 780" stroke="#69cdb0" stroke-opacity=".65" vector-effect="non-scaling-stroke"/><path d="M 220 118 H 320 M 680 118 H 780" stroke="#aba8e1" stroke-opacity=".65" vector-effect="non-scaling-stroke"/><path d="M 310 87 l 8 5 -8 5 M 690 113 l -8 5 8 5" stroke="#a7c5c6" vector-effect="non-scaling-stroke"/></g>
        <g class="flow-svg-compact" fill="none" stroke-width="1.5"><path d="M 250 92 H 315 M 685 92 H 750" stroke="#69cdb0" stroke-opacity=".65" vector-effect="non-scaling-stroke"/><path d="M 250 118 H 315 M 685 118 H 750" stroke="#aba8e1" stroke-opacity=".65" vector-effect="non-scaling-stroke"/><path d="M 305 87 l 8 5 -8 5 M 695 113 l -8 5 8 5" stroke="#a7c5c6" vector-effect="non-scaling-stroke"/></g>
      </svg>
      <div class="flow-endpoint"><span class="flow-step">요청</span><b>Claude Code</b><small>요청 → · ← 응답</small></div>
      <div class="flow-track${animate && inflight > 0 ? " flow-live" : ""}" aria-hidden="true"><span class="flow-rail"></span>${particles}</div>
      <div class="flow-proxy${pulseLevel ? ` flow-reacting flow-intensity-${pulseLevel}` : ''}"${pulseLevel ? ` style="--pulse-delay:${pulseDelay}ms;--pulse-duration:${pulseDuration}ms"` : ''}><b>RouteYard 프록시</b><span>${esc(flowState)}</span><div class="flow-turbine ${turbinePhase}${turbineSpinning ? ' spinning' : ''}${animate && newRequests > 0 ? ' request-pulse' : ''}${pulseLevel ? ` batch-${pulseLevel}` : ''}${animate && Math.max(flowDelta?.inputSamples > 0 ? flowDelta.inputTokens : 0, flowDelta?.outputSamples > 0 ? flowDelta.outputTokens : 0) >= 10000 ? ' batch-heat' : ''}" style="--turbine-speed:${turbineSpeed}ms;--turbine-offset:${turbineOffset}ms;--turbine-delay:${pulseDelay}ms;--turbine-duration:${pulseDuration}ms;--turbine-turns:${pulseLevel}turn" aria-hidden="true"><div class="flow-core-bars"><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i></div></div><strong class="flow-active">프록시 진행 요청 ${inflight === null ? '미보고' : `${num(inflight)}건`}</strong>${activityText ? `<span class="flow-queue">${activityText}</span>` : ''}${queueText ? `<span class="flow-queue${queuedSlots > 0 ? ' waiting' : ''}">${queueText}</span>` : ''}</div>
      <div class="flow-track flow-return-track${animate && flowDelta?.responses > 0 ? " flow-completed" : ""}" style="--response-delay:${responseStart}ms" aria-hidden="true"><span class="flow-rail"></span>${responses}</div>
      <div class="flow-endpoint flow-destinations"><span class="flow-step">모델 서비스</span><b class="flow-provider${routing.state === 'external' && lastFlowProvider ? ' selected' : ''}">${esc(providerLabel)}</b><b class="flow-plan${routing.state === 'plan' ? ' selected' : ''}">Claude Plan</b><small>마지막 경로 · ${esc(routingStateText(routing) || '미확인')}</small></div></div>
    <div class="flow-direction"><span><i class="flow-key flow-key-input"></i>입력 토큰 → 프록시</span><span><i class="flow-key flow-key-output"></i>모델 응답 → 프록시</span><span>진행 요청 · 외부 완료 응답 표시 / 토큰 입자는 완료 응답 기준</span></div>
    <div class="flow-window"><span>최근 갱신 사이 성공한 외부 응답</span><strong>${!Object.values(observedFlow).some(Boolean) ? '미보고' : !flowDelta ? '비교 대기' : `${num(flowDelta.responses)}건`}</strong><small>${partialFlow && flowDelta ? '일부 제공자만 관측' : '프록시 관측 기준'} · 누적 실패(취소 제외) ${counter(currentMetrics?.failed) === null ? '미보고' : `${num(Math.max(0, currentMetrics.failed - (counter(currentMetrics.aborted) || 0)))}건`}</small></div><div class="flow-amounts">${flowAmount('input','관측 입력 토큰')}${flowAmount('output','관측 출력 토큰')}</div>
    <p class="hint">${flowContributions}${partialFlow && flowDelta ? ' · 비교 가능한 제공자만 합산' : ''}</p><details id="flow-notes" class="measurement-notes"${detailOpen('flow-notes')}><summary id="flow-notes-toggle">토큰·애니메이션 집계 기준</summary><p class="hint">토큰은 각 외부 제공자의 성공 응답에서 보고된 갱신 간 증가분의 합계입니다. 제공자별 비교가 불가능하면 해당 값은 합산하지 않습니다. 입력은 별도 캐시 토큰을 더하지 않습니다. Plan·실패·취소 및 사용량 미보고 응답은 제외합니다. 입자 수는 토큰 양에 따라 로그 비례로 증가하며 방향별 최대 24개입니다. 입력 → 중앙 반응 → 응답 순서는 완료된 사용량 묶음의 시각화이며 실제 개별 요청의 시간 순서나 실시간 생성 토큰을 뜻하지 않습니다. 값이 보고되지 않은 방향은 표시하지 않습니다. 처리 바는 진행 요청과 완료 응답의 보고 토큰 묶음에 반응합니다. 진행 요청 표시와 외부 완료 응답 표시는 토큰 입자와 별도입니다. 열광 효과는 갱신 구간의 입력 또는 출력 토큰이 10,000 이상일 때 나타나며 실제 온도나 서버 과열을 뜻하지 않습니다. 바의 움직임은 실시간 토큰 생성 속도가 아닙니다. Local 실행 슬롯 수에는 재시도 대기가 포함되고 CLI 진행 수에는 백엔드 진입 전 요청이 포함됩니다. CLI에는 별도 대기열이 없습니다. 전체 서비스 처리 중 수나 GPU 부하가 아닙니다. 막대는 10,000토큰을 최대 기준으로 표시하며 정확한 양은 숫자를 확인하세요. 숨긴 탭에서는 입자를 표시하지 않습니다. 움직임은 기본적으로 켜져 있으며 버튼은 이 페이지에만 적용됩니다.</p></details></div></section>`;
  const connectionLabels = {local: 'Local', openrouter: 'OpenRouter', cli: 'CLI', plan: 'Plan'};
  const connectionSummary = routing => {
    const rows = (routing && routing.providers) || {};
    if (!Object.keys(rows).length) return '최근 60분 이벤트 없음';
    return Object.keys(connectionLabels).map(name => {
      const row = rows[name] || {};
      const failures = metricNumber(row.failures) || 0;
      const lastModel = typeof row.last_model === 'string' && row.last_model ? ` ${esc(row.last_model)}` : '';
      return `${connectionLabels[name]} ${num(row.requests || 0)}건${failures ? `(시도 실패 ${num(failures)})` : ''}${lastModel}`;
    }).join(' · ');
  };
  const proxyCard = card('프록시 처리량', pm ? (pm.stale ? `지난 실행 기록 · ${metricValue(pm.age_seconds)}초 전` : '현재 세션 누적 · 세션 시작부터 평균') : '기록 없음',
    pm ? strip([
      ['세션 요청', metricValue(requestCount)],
      ['평균 요청 처리량', rate],
      ['관측 출력 토큰/초 · 전체 요청 시간', tokenRate],
      ['실패율 · 완료 응답 기준(취소 제외)', errorRate],
      ['중단 요청', metricValue(pm.aborted)],
      ['외부 모델 / Plan 경로', `${metricValue(pm.routes?.external)} / ${metricValue(pm.routes?.plan)}`],
      ['연결점별 결정 · 최근 60분', connectionSummary(data.routing)],
      ['이벤트 창', data.routing?.truncated ? '상한 도달 · 일부만 집계' : '전체 표시'],
      ['스냅샷 갱신', data.snapshot_age_seconds === null || data.snapshot_age_seconds === undefined ? '첫 계산 중' : `${Math.round(data.snapshot_age_seconds)}초 전${data.snapshot_error ? ' · 갱신 실패' : ''}`],
      ['외부 모델 p50 / p95', metricLatency(pm.latencyMs?.external)],
      ['Plan 최종 경로 p50 / p95', metricLatency(pm.latencyMs?.plan)],
      ['첫 바이트 p50 / p95', metricLatency(pm.latencyMs?.ttfb)],
      ['외부 모델 초기 진입', metricValue(pm.externalAttempts)],
      ['외부 모델 실제 시도', metricValue(pm.attemptCounts?.external)],
      ['Plan 실제 시도', metricValue(pm.attemptCounts?.plan)],
      ['재시도', metricValue(pm.retries)],
      ['스트림', metricValue(pm.streams)],
      ['회로', metricValue(pm.circuitOpens)],
      ['송신 / 수신', `${((pm.bytesIn || 0) / 1048576).toFixed(1)} / ${((pm.bytesOut || 0) / 1048576).toFixed(1)} MB`],
    ]) + (currentMetrics?.configuration?.provider === 'cli' ? strip([['CLI 프록시 진행 요청', metricValue(currentMetrics.cliActivity?.active)], ['CLI 백엔드 동시 실행 한도', metricValue(currentMetrics.cliActivity?.limit)], ['CLI 별도 대기열', currentMetrics.cliActivity ? '없음 · 초과 시 거절' : '미보고'], ['CLI HTTP 429 · 누적', metricValue(currentMetrics.cliActivity?.rejected)]]) + '<p class="hint">CLI 진행 수는 백엔드 진입 전을 포함한 프록시 요청 수이며, 실제 CLI 프로세스나 GPU 부하가 아닙니다.</p>' : '') + `<div class="hairline"></div><div class="metric-list"><b>라우팅 단계별 시간 · p50 / p95 / 최대</b>${[
      ['Local 슬롯 대기', pm.routingTimingMs?.queueWait], ['외부 시도 · 응답 검증 포함', pm.routingTimingMs?.externalAttempt],
      ['재시도 대기', pm.routingTimingMs?.retryWait], ['Plan 시도', pm.routingTimingMs?.plan], ['전체 처리', pm.routingTimingMs?.total],
      ...(currentMetrics?.configuration?.provider === 'cli' ? [['CLI 프로세스 실행 · 성공 응답만', currentMetrics.cliProcessMs]] : [])
    ].map(([label, row]) => {
      const count = metricNumber(row?.count), p50 = metricNumber(row?.p50), p95 = metricNumber(row?.p95), max = metricNumber(row?.max);
      return kv(label, count === null ? '미보고' : count === 0 ? '측정 없음 (0건)' : p50 === null || p95 === null || max === null ? '미보고' : `${p50} / ${p95} / ${max} ms (${num(count)}건)`);
    }).join('')}</div><p class="hint">단계별 최근 최대 512개 표본이며 취소된 작업 시간도 포함합니다. CLI 프로세스 실행은 성공한 유효 응답만 측정하며, CLI 준비·통신 시간이 포함되어 순수 모델 추론 시간이 아닙니다. 백분위는 단계별로 계산하므로 합산할 수 없습니다. 전체 처리 시간에는 입력 업로드가 포함되지 않습니다. 외부·Plan 최종 경로 지연은 해당 경로로 끝난 요청 전체 시간으로 순수 상위 서비스 시간과 다릅니다. 외부 초기 진입은 실제 시도 횟수와 다르며 실제 시도에는 재시도가 포함됩니다.</p>` + (pm.localAdmission && !pm.stale ? strip([
      ['Local 실행 슬롯 · 이 프록시', `${metricValue(pm.localAdmission.active)} / ${metricValue(pm.localAdmission.concurrency)}`],
      ['Local 대기 요청', `${metricValue(pm.localAdmission.queued)} / ${metricValue(pm.localAdmission.queueLimit)}`],
      ['Local 대기 한도 초과 · 누적', metricValue(pm.localAdmission.rejected)],
      ['Local 최대 대기', `${metricValue(pm.localAdmission.queueWaitMs)} ms`],
    ]) + '<p class="hint">Local 실행 슬롯은 재시도 대기를 포함합니다. 이 프록시에서 보내는 요청만 집계하며 공유 서버 전체 부하·GPU 사용률을 뜻하지 않습니다. 대기 한도 초과는 일반 모드에서 Plan으로 우회하며 서버 장애로 집계하지 않습니다.</p>' : '') + '<p class="hint">요청 수는 프록시 전체 기준이며 외부·Plan 경로가 함께 포함됩니다. 실패율은 완료된 성공·실패 응답 기준이며 취소는 제외하고 따로 표시합니다. 지연 시간은 최근 최대 512건이며 첫 바이트는 첫 토큰과 다릅니다. 관측 토큰 속도는 선택 제공자의 응답 사용량을 전체 요청 시간으로 나눈 값이며 여러 모델이 섞일 수 있습니다. Plan·스트리밍·사용량 미보고 응답은 제외합니다. GPU·서버 이용률은 측정되지 않습니다.</p>' : '<p class="empty">이 세션에서 프록시 기록이 아직 없습니다. 실행기를 시작하면 채워집니다. 생성 토큰 속도와 GPU·서버 이용률은 현재 측정되지 않습니다.</p>', 'col-12');
  const insights = data.insights || [];
  const insightRow = item => `<div class="insight ${esc(item.level)}">
      <div class="insight-head"><span class="dot"></span><b>${esc(item.title)}</b>
        ${item.action ? `<button class="btn btn-sm btn-ghost" data-copy="${esc(item.action)}">복사</button>` : ''}</div>
      <p>${esc(item.detail)}</p>
      ${item.evidence && item.evidence.length
        ? `<div class="chips">${item.evidence.map(entry => `<span class="chip">${esc(entry)}</span>`).join('')}</div>`
        : ''}</div>`;
  const insightsCard = card('인사이트', insights.length ? `${insights.length}개 · 우선순위순` : '조치할 항목 없음',
    insights.length ? `<div class="insights">${insights.map(insightRow).join('')}</div>`
      : '<p class="empty">측정값이 정상 범위입니다. 상태 카드의 수치가 기준입니다.</p>', 'col-12');
  const reasons = (routing.plan_reasons || []).length
    ? routing.plan_reasons.map(([code, count]) => {
        const help = ((data.help || {}).reasons || {})[code];
        return `<div style="padding:9px 0;border-bottom:1px dashed rgba(255,255,255,.05)">
          <div class="row-kv"><span class="mono">${esc(code)}</span><span class="v">${num(count)}</span></div>
          ${help ? `<p class="hint" style="margin-top:4px"><b>${esc(help[0])}</b> — ${esc(help[1])}</p>` : ''}</div>`;
      }).join('')
    : (data.active_session && total === 0 ? '<p class="empty">최근 구간의 우회 사유 로그가 없습니다.</p>' : '<p class="empty">Plan 우회 없음</p>');
  const failures = (routing.failures || []).length
    ? routing.failures.map(([code, count]) => kv(code, num(count), true)).join('')
    : kv('외부 시도 실패(재시도 포함)', '없음');
  const reasonsCard = card('Plan 우회 사유', '최근 60분',
    reasons + '<div class="hairline"></div>' + failures + (data.active_session?.provider === 'cli' ? `<div class="hairline"></div><b>CLI 시도 실패 · 세션 누적</b>${[['프록시 시간 초과','timeout'],['CLI HTTP 429','status429'],['요청 오류 (4xx)','status4xx'],['서버 오류 (5xx)','status5xx'],['프록시 응답 검증 실패','validation'],['연결 오류','connection']].map(([label,key]) => kv(label, metricNumber(currentMetrics?.cliFailures?.[key]) === null ? '미보고' : num(currentMetrics.cliFailures[key]) + '회')).join('')}<p class="hint">CLI 시도 실패 횟수이며 Plan 우회 요청 수와 다릅니다. 백엔드 내부 제한 시간 초과와 검증 오류는 4xx에 포함될 수 있습니다. 429의 세부 원인은 확인되지 않습니다. 네이티브 기능으로 Plan을 사용하는 경우는 오류가 아닙니다.</p>` : ''), 'col-4');

  const timeline = Array.isArray(usage.timeline) ? usage.timeline : [];
  const series = timeline.map(hour => ({hour: String(hour.hour || ''),
    external: tokens(hour.external?.tokens || []), plan: tokens(hour.plan?.tokens || [])}));
  const peak = Math.max(0, ...series.map(hour => hour.external + hour.plan));
  const totalExternal = series.reduce((sum, hour) => sum + hour.external, 0);
  const totalPlan = series.reduce((sum, hour) => sum + hour.plan, 0);
  const unavailableCli = data.active_session?.provider === 'cli';
  // CLI usage is per live session; do not merge it into separate 24-hour cost history.
  const cliRows = history.filter(row => ['cliExternalSuccess','cliInputSamples','cliOutputSamples','cliInputTokens','cliOutputTokens'].every(key => Number.isSafeInteger(row[key]) && row[key] >= 0) && row.cliInputSamples <= row.cliExternalSuccess && row.cliOutputSamples <= row.cliExternalSuccess);
  const cliUsage = currentMetrics?.cliUsage;
  const cliFields = ['responses','inputSamples','inputTokens','outputSamples','outputTokens'];
  const cliUsageValid = cliUsage && cliFields.every(key => Number.isSafeInteger(cliUsage[key]) && cliUsage[key] >= 0) && cliUsage.inputSamples <= cliUsage.responses && cliUsage.outputSamples <= cliUsage.responses;
  const cliCoverage = key => !cliUsageValid ? '미보고' : cliUsage.responses === 0 ? '성공 요청 없음' : `${num(cliUsage[key])} / ${num(cliUsage.responses)}건 (${(cliUsage[key] * 100 / cliUsage.responses).toFixed(1)}%)`;
  const cliChart = `<div class="chart-summary"><span>입력 사용량 보고 <b>${cliCoverage('inputSamples')}</b></span><span>출력 사용량 보고 <b>${cliCoverage('outputSamples')}</b></span></div>` + (!cliRows.length ? '<p class="empty">CLI 토큰 시계열 미보고 · 새 프록시에서 요청이 완료되면 표시됩니다.</p>' :
    `<div class="trend-panels"><div class="trend-panel"><h3>관측 입력 토큰</h3><p>보고된 성공 응답 · 분별</p>${historyLine(cliRows, row => row.cliInputSamples > 0 ? row.cliInputTokens : null,'토큰','line-cyan')}</div>
     <div class="trend-panel"><h3>관측 출력 토큰</h3><p>보고된 성공 응답 · 분별</p>${historyLine(cliRows, row => row.cliOutputSamples > 0 ? row.cliOutputTokens : null,'토큰','line-amber')}</div></div>
     <p class="hint">현재 세션 최근 60분, 요청 완료 시점 기준입니다. 미보고 구간은 0으로 표시하지 않습니다. 보고율은 현재 세션의 CLI 성공 응답 기준입니다. Plan·비용·캐시 토큰은 합산하지 않습니다.</p>
     <details id="chart-details" class="chart-details"${chartDetailsOpen ? ' open' : ''}><summary>분별 상세 보기</summary><div class="chart-table"><table><thead><tr><th>시간 (UTC)</th><th>CLI 성공</th><th>입력 토큰 · 보고</th><th>출력 토큰 · 보고</th></tr></thead><tbody>${cliRows.map(row => `<tr><td>${esc(row.minute)}</td><td>${num(row.cliExternalSuccess)}</td><td>${row.cliInputSamples ? num(row.cliInputTokens) + ' · ' + num(row.cliInputSamples) + '건' : '미보고'}</td><td>${row.cliOutputSamples ? num(row.cliOutputTokens) + ' · ' + num(row.cliOutputSamples) + '건' : '미보고'}</td></tr>`).join('')}</tbody></table></div></details>`);
  const chartBody = unavailableCli ? cliChart : !series.length || !peak ?
    '<p class="empty">최근 24시간에 표시할 토큰 사용 기록이 없습니다.</p>' :
    `<div class="chart-summary"><span><i class="key-external"></i>외부 <b>${num(totalExternal)}</b> 토큰</span>
       <span><i class="key-plan"></i>Plan <b>${num(totalPlan)}</b> 토큰</span></div>
     <div class="chart-axis">시간당 최대 ${num(peak)} 토큰</div>
     <div class="timeline" role="img" aria-label="최근 24시간 시간별 토큰 사용량. 외부 ${num(totalExternal)} 토큰, Plan ${num(totalPlan)} 토큰. 시간별 상세는 아래 표에서 확인하세요.">
       ${series.map(hour => `<div class="tl-col" title="${esc(hour.hour)} · 외부 ${num(hour.external)} 토큰 · Plan ${num(hour.plan)} 토큰">
         <div class="tl-plan" style="height:${(hour.plan / peak * 100).toFixed(2)}%"></div>
         <div class="tl-ext" style="height:${(hour.external / peak * 100).toFixed(2)}%"></div></div>`).join('')}</div>
     <div class="tl-labels" aria-hidden="true">${series.map((hour,index) => `<span>${index % 3 === 0 ? esc(hour.hour.slice(11)) + '시' : ''}</span>`).join('')}</div>
     <details id="chart-details" class="chart-details"${chartDetailsOpen ? ' open' : ''}><summary>시간별 상세 보기</summary><div class="chart-table"><table>
       <thead><tr><th scope="col">시간</th><th scope="col">외부 토큰</th><th scope="col">Plan 토큰</th></tr></thead><tbody>
       ${series.map(hour => `<tr><td>${esc(hour.hour)}</td><td>${num(hour.external)}</td><td>${num(hour.plan)}</td></tr>`).join('')}
       </tbody></table></div></details>`;
  const timelineCard = card(unavailableCli ? 'CLI 토큰 사용량 추이' : '시간대별 토큰 사용량', unavailableCli ? '현재 세션 · 최근 최대 60분' : '최근 24시간 · 시간별 합계', chartBody, 'col-8');

  const transitions = (routing.transitions || []).slice().reverse().map(entry => {
    const duration = entry.ongoing ? '<span class="pill pill-ok" style="height:22px">진행 중</span>'
      : entry.seconds === null || entry.seconds === undefined ? '—'
      : entry.seconds < 90 ? `${Math.round(entry.seconds)}초` : `${Math.round(entry.seconds / 60)}분`;
    return `<tr>
      <td class="id">${new Date(entry.first_ts).toLocaleTimeString('ko-KR')}</td>
      <td><span class="pill ${entry.state === 'external' ? 'pill-ok' : 'pill-warn'}" style="height:24px">
        ${esc(stateText[entry.state] || entry.state)}</span></td>
      <td class="id">${esc([entry.reason, entry.detail].filter(Boolean).join(' / ') || '—')}</td>
      <td class="id">${esc(entry.model || '—')}</td>
      <td class="num">${num(entry.count)}</td><td class="num">${duration}</td></tr>`;
  }).join('');
  const transitionsCard = card('라우팅 전환 기록', '최근 12회',
    (routing.transitions || []).length
      ? `<table><thead><tr><th>시작</th><th>경로</th><th>사유</th><th>모델</th><th class="num">건수</th><th class="num">지속</th></tr></thead><tbody>${transitions}</tbody></table>`
      : '<p class="empty">아직 전환 기록이 없습니다. 실행기 세션에서 메시지를 보내면 쌓입니다.</p>');

  const sessions = (usage.sessions || []).map(row => `<tr>
      <td>${esc(row.project)}</td><td class="id">${esc(row.session)}</td>
      <td class="num">${num(row.turns)}</td><td class="num">${num(row.external)}</td><td class="num">${num(row.plan)}</td>
      <td class="num">${num(tokens(row.tokens.external))}</td><td class="num">${usd(row.cost_usd, 4)}${costStatusSuffix(row.cost_status)}</td>
      <td class="id">${esc((row.models[0] || ['—'])[0])}</td></tr>`).join('');
  const sessionsCard = card('세션별 사용', `${num(usage.session_count)}개 세션 · 최근 활동순${(usage.cost && usage.cost.status === 'unknown') ? ' · 단가 미확인' : ''}`,
    (usage.sessions || []).length
      ? `<table><thead><tr><th>프로젝트</th><th>세션</th><th class="num">턴</th><th class="num">외부</th>
         <th class="num">Plan</th><th class="num">외부 토큰</th><th class="num">비용</th><th>모델</th></tr></thead>
         <tbody>${sessions}</tbody></table>`
      : '<p class="empty">세션 기록 없음</p>');

  const recent = (routing.recent || []).slice().reverse().map(event => `<tr>
      <td class="id">${new Date(event.ts).toLocaleTimeString('ko-KR')}</td>
      <td class="id">${esc(event.event || '—')}</td>
      <td>${esc(event.provider || '—')}</td>
      <td class="id">${esc([event.reason, event.detail, event.backend_code].filter(Boolean).join(' / ') || '—')}</td>
      <td class="num">${esc(event.status ?? '')}</td></tr>`).join('');
  const recentCard = card('최근 라우팅 이벤트', '최대 15건',
    (routing.recent || []).length
      ? `<table><thead><tr><th>시각</th><th>이벤트</th><th>경로</th><th>사유</th><th class="num">HTTP</th></tr></thead><tbody>${recent}</tbody></table>`
      : '<p class="empty">아직 기록이 없습니다.</p>');

  const shapes = routing.shapes || {total: 0, by_family: {}, text_only: {}};
  const familyNames = {sonnet:'Sonnet', opus:'Opus', haiku:'Haiku', fable:'Fable', other:'기타'};
  const shapeRows = Object.keys(familyNames).filter(name => shapes.by_family && shapes.by_family[name]).map(name => {
    const row = shapes.by_family[name];
    return `<tr><td>${esc(familyNames[name])}</td><td class="num">${num(row.no_tools)}</td><td class="num">${num(row.tools)}</td>
      <td class="num">${num((shapes.text_only || {})[name] || 0)}</td></tr>`;
  }).join('');
  const textOnly = shapes.text_only || {};
  const shapesCard = card('요청 구성 (CLI 후보)', `${routing.window_minutes || 60}분 · ${num(shapes.total)}건`,
    shapes.total
      ? `<table><thead><tr><th>모델 계열</th><th class="num">도구 없음</th><th class="num">도구 있음</th><th class="num">텍스트만</th></tr></thead><tbody>${shapeRows}</tbody></table>
         <p class="hint">텍스트만 = 도구·tool_result·이미지가 없는 요청으로, 텍스트 전용 CLI가 처리할 수 있는 후보입니다. 텍스트만 Sonnet ${num(textOnly.sonnet || 0)}건, 텍스트만 Haiku ${num(textOnly.haiku || 0)}건 (Haiku는 지금 항상 Plan으로 갑니다).</p>`
      : '<p class="empty">데이터 없음. 새 Local·OpenRouter 세션에서 요청이 오가면 기록됩니다.</p>');

  document.getElementById('grid').innerHTML =
    [overviewCard, flowCard, historyCard,
      `<div class="dashboard-section col-12"><h2>사용량과 경로</h2><span>시간대별 사용량 · 최근 라우팅 비율</span></div>`,
      timelineCard, splitCard, insightsCard,
      disclosure('runtime-details', '실행 상태와 진단', '모델 · 처리량 · Plan 우회 사유', statusCard + proxyCard + reasonsCard),
      disclosure('activity-details', '사용량과 활동 기록', '일일 사용량 · 크레딧 · 요청 구성 · 세션 · 이벤트', tokensCard + creditCard + shapesCard + transitionsCard + sessionsCard + recentCard + attentionHistory(data))].join('');
  if (['runtime-details-toggle','activity-details-toggle','flow-notes-toggle','trend-notes-toggle','flow-motion-toggle'].includes(focusedDisclosure))
    document.getElementById(focusedDisclosure)?.focus?.({preventScroll:true});
}

let lastHelpSignature = null;
function renderHelp(data) {
  const help = data.help || {};
  const signature = JSON.stringify(help);
  if (signature === lastHelpSignature) return;
  const commands = (help.commands || []).map(([command, description]) =>
    `${command.padEnd(52)}# ${description}`).join('\n');
  const rows = list => (list || []).map(([left, right]) =>
    `<div class="row-kv"><span class="k mono">${esc(left)}</span><span class="v">${esc(right)}</span></div>`).join('');
  const reasons = Object.entries(help.reasons || {}).map(([code, values]) =>
    `<tr><td class="id">${esc(code)}</td><td>${esc(values[0])}</td><td>${esc(values[1])}</td></tr>`).join('');
  const body = `<details open><summary>터미널 명령</summary>
      <pre class="code">${esc(commands)}</pre></details>
    <details><summary>HTTP API</summary><div class="card-b">${rows(help.endpoints)}</div></details>
    <details><summary>라우팅 사유 코드 ${Object.keys(help.reasons || {}).length}개</summary>
      <table><thead><tr><th>코드</th><th>의미</th><th>조치</th></tr></thead><tbody>${reasons}</tbody></table></details>
    <details><summary>상태 · 종료 코드 · 데이터 출처</summary>
      <div class="card-b">
        <div class="row-kv" style="color:var(--fg-4)"><span class="k">상태</span><span class="v">의미</span></div>
        ${rows(help.states)}<div class="hairline"></div>
        <div class="row-kv" style="color:var(--fg-4)"><span class="k">종료 코드</span><span class="v">의미</span></div>
        ${rows(help.exit_codes)}<div class="hairline"></div>
        <div class="row-kv" style="color:var(--fg-4)"><span class="k">데이터</span><span class="v">출처</span></div>
        ${rows(help.sources)}
      </div></details>`;
  lastHelpSignature = signature;
  document.getElementById('help').innerHTML =
    `<section class="card col-12" id="help-card"><header class="card-h">
      <div><h2>도움말 — 화면 읽는 법</h2><p class="sub">상태 배지 · 사유 코드 · CLI · API</p></div></header>
      <div class="card-b">${body}</div></section>`;
}

function render(data) {
  SNAP = data;
  renderAttention(data);
  maybeNotify(data);
  renderHeader(data);
  renderAlerts(data);
  renderGrid(data);
  renderHelp(data);
  // The badge must follow the snapshot data: a one-shot loadVersion() pins the
  // commit the dashboard process started on and never sees a later one.
  if (data.version) renderVersion(data.version);
}

let tickFailures = 0;
async function tick(force) {
  try {
    const headers = SNAP && SNAP.etag ? {'if-none-match': SNAP.etag} : {};
    // A hung response must not silence the poll: without a deadline the loop never reaches
    // its own setTimeout and the page keeps showing stale numbers as if nothing were wrong.
    const signal = typeof AbortSignal !== 'undefined' && AbortSignal.timeout
      ? AbortSignal.timeout(10000) : undefined;
    const response = await fetch('/api/snapshot', {cache:'no-store', headers, signal});
    if (response.status === 304 && SNAP) {
      if (force) toast('ok', '새로고침했습니다');
      return SNAP;
    }
    const data = await response.json();
    render(data);
    if (tickFailures) { tickFailures = 0; toast('ok', '대시보드 연결이 복구되었습니다'); }
    if (force) toast('ok', '새로고침했습니다');
    return data;
  } catch (error) {
    tickFailures += 1;
    gatewayLast = null; // Recovery establishes a fresh baseline instead of replaying missed requests.
    document.getElementById('live-text').textContent = '대시보드 연결 끊김';
    document.getElementById('live-pill').className = 'pill signal-warn';
    document.getElementById('live-pill').setAttribute('aria-label', '라우팅 상태: 대시보드 연결 끊김');
    return null;
  }
}
loadConfig();
let pollTimer = null;
// One owner per tick: a visibility restore starts a fresh chain while the previous fetch may
// still be in flight, and both chains used to reschedule themselves forever (double traffic
// and a double full re-render after every tab switch).
let pollGeneration = 0;
async function poll() {
  const generation = ++pollGeneration;
  clearTimeout(pollTimer);
  const data = await tick();
  if (generation !== pollGeneration) return;
  const base = tickFailures
    ? Math.min(30000, 1000 * Math.pow(2, Math.min(tickFailures, 4)))
    : (document.hidden ? 15000 : (data && data.refresh_ms ? data.refresh_ms : 5000));
  pollTimer = setTimeout(poll, Math.max(1000, base));
}
document.addEventListener('visibilitychange', () => {
  clearTimeout(pollTimer);
  pollGeneration += 1; // the paused chain must not reschedule when its fetch returns
  gatewayLast = null; // Hidden intervals are not replayed as live arrivals.
  if (!document.hidden) poll();
});
poll();

const BASE_TITLE = document.title;
const NOTIFY_KEY = 'routeyard-notify';
let notifyEnabled = false;
try { notifyEnabled = (localStorage.getItem(NOTIFY_KEY) ?? localStorage.getItem('claude-cheat-notify')) === '1'; } catch (error) {}
let notifySeen = new Set();
function attentionCounts(data) {
  const items = [...(data.alerts || []), ...(data.insights || [])];
  const counts = {critical: 0, warn: 0};
  for (const item of items) {
    if (item.level === 'critical') counts.critical += 1;
    else if (item.level === 'warn') counts.warn += 1;
  }
  return counts;
}
function renderAttention(data) {
  const counts = attentionCounts(data);
  const base = BASE_TITLE || 'RouteYard 라우팅 콘솔';
  if (counts.critical) document.title = '⛔ ' + counts.critical + ' · ' + base;
  else if (counts.warn) document.title = '⚠ ' + counts.warn + ' · ' + base;
  else document.title = base;
  const pill = document.getElementById('attention-pill');
  if (!pill) return;
  pill.hidden = !counts.critical && !counts.warn;
  pill.className = 'pill ' + (counts.critical ? 'signal-red' : 'signal-warn');
  pill.textContent = counts.critical ? ('확인 필요 ' + counts.critical) : ('주의 ' + counts.warn);
}
function updateNotifyButton() {
  const button = document.getElementById('notify-toggle');
  if (!button) return;
  if (!window.Notification) { button.hidden = true; return; }
  button.hidden = false;
  button.textContent = notifyEnabled ? '알림 켜짐' : '알림';
  button.setAttribute('aria-pressed', notifyEnabled ? 'true' : 'false');
}
async function toggleNotify() {
  if (!window.Notification) return;
  if (!notifyEnabled) {
    let permission = window.Notification.permission;
    if (permission !== 'granted') permission = await window.Notification.requestPermission();
    if (permission !== 'granted') { toast('warn', '브라우저 알림이 차단되어 있습니다'); return; }
    notifyEnabled = true;
  } else {
    notifyEnabled = false;
  }
  try { localStorage.setItem(NOTIFY_KEY, notifyEnabled ? '1' : '0'); } catch (error) {}
  updateNotifyButton();
}
function maybeNotify(data) {
  if (!notifyEnabled || !window.Notification || window.Notification.permission !== 'granted') return;
  const current = new Set();
  for (const item of [...(data.alerts || []), ...(data.insights || [])]) {
    if (item.level !== 'critical') continue;
    const code = item.code || item.title;
    current.add(code);
    if (notifySeen.has(code)) continue;
    try {
      const notice = new window.Notification('RouteYard: ' + item.title, {body: item.detail || '', tag: code});
      notice.onclick = () => { window.focus(); notice.close(); };
    } catch (error) {}
  }
  notifySeen = current;
}
if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', updateNotifyButton);
else updateNotifyButton();

function renderProcessHealth(data) {
  const pm = data.proxy_metrics;
  if (!pm || pm.stale || !pm.process) return;
  const grid = document.getElementById('grid');
  if (!grid || typeof grid.insertAdjacentHTML !== 'function') return;
  const health = pm.process, lag = health.eventLoopLagMs || {};
  const spikes = Array.isArray(health.eventLoopSpikes) ? health.eventLoopSpikes : [];
  const spikeLine = spikes.length
    ? `<p class="hint">최근 100ms 이상 지연: ${spikes.slice(-3).map(s => new Date(s.at).toLocaleTimeString('ko-KR') + ' · ' + Number(s.ms).toFixed(0) + 'ms').join(' / ')}</p>`
    : '';
  const mb = bytes => typeof bytes === 'number' && bytes >= 0 ? (bytes / 1048576).toFixed(1) + ' MB' : '—';
  const ms = value => typeof value === 'number' && value >= 0 ? value.toFixed(1) + ' ms' : '—';
  const routeLog = pm.routeLog || {};
  const logLine = routeLog.enabled === true
    ? `<p class="hint">라우트 로그는 비동기 배치입니다: 큐 ${num(routeLog.queuedLines)}줄 · 누적 ${num(routeLog.written)}줄 · 드롭 ${num(routeLog.dropped)} · 재시도 ${num(routeLog.retries)} · 쓰기 ${ms(routeLog.writeMsMax)}</p>`
    : '';
  const gc = pm.gc || {};
  const blocking = Array.isArray(pm.blocking) ? pm.blocking : [];
  const topBlocking = blocking.slice(0, 2).map(item => `${esc(item.name)} ${ms(item.maxMs)}`).join(' · ');
  const perfLine = (gc.count !== undefined || blocking.length)
    ? `<p class="hint">GC ${num(gc.count)}회 · max ${ms(gc.maxMs)}${topBlocking ? ' · 동기 블로킹 ' + topBlocking : ''}</p>`
    : '';
  grid.insertAdjacentHTML('beforeend', `<section class="card col-12"><header class="card-h">`
    + `<div><h2>프로세스 상태</h2><p class="sub">프록시 자체 부하 · 이벤트 루프 지연</p></div></header><div class="card-b">`
    + `<div class="metrics-strip">`
    + `<div class="m"><span class="k">RSS</span><span class="v">${mb(health.rssBytes)}</span></div>`
    + `<div class="m"><span class="k">힙 사용</span><span class="v">${mb(health.heapUsedBytes)}</span></div>`
    + `<div class="m"><span class="k">이벤트 루프 지연 p95</span><span class="v">${ms(lag.p95Ms)}</span></div>`
    + `<div class="m"><span class="k">이벤트 루프 지연 max</span><span class="v">${ms(lag.maxMs)}</span></div>`
    + (routeLog.enabled === true ? `<div class="m"><span class="k">라우트 로그 쓰기 max</span><span class="v">${ms(routeLog.writeMsMax)}</span></div>`
      + `<div class="m"><span class="k">라우트 로그 큐 · 드롭</span><span class="v">${num(routeLog.queuedLines)} · ${num(routeLog.dropped)}</span></div>` : '')
    + `</div><p class="hint">이벤트 루프 지연은 타이머가 예정보다 늦게 실행된 시간입니다. 값이 크면 본문 파싱·검증·로그 같은 프록시 자체 작업이 요청 처리를 막고 있을 수 있으며, 업스트림 지연과는 별개입니다.</p>${logLine}${perfLine}${spikeLine}</div></section>`);
}
const renderGridWithProcess = renderGrid;
renderGrid = function (data) {
  renderGridWithProcess(data);
  renderProcessHealth(data);
};

const renderHeaderWithSessionPicker = renderHeader;
renderHeader = function (data) {
  renderHeaderWithSessionPicker(data);
  const picker = document.getElementById('session-picker');
  if (!picker) return;
  const sessions = Array.isArray(data.sessions) ? data.sessions : [];
  if (sessions.length < 2) { picker.hidden = true; picker.innerHTML = ''; return; }
  const options = sessions.map(session => {
    const provider = ({openrouter:'OpenRouter', local:'Local', cli:'CLI'}[session.provider] || session.provider || '?');
    const label = session.project || provider;
    return `<option value="${esc(session.instance_id)}"${session.instance_id === data.selected_instance ? ' selected' : ''}>`
      + `${esc(label)} · ${num(session.requests)}건${session.port ? ' · :' + esc(session.port) : ''}</option>`;
  }).join('');
  if (picker.innerHTML !== options) picker.innerHTML = options;
  picker.hidden = false;
  picker.title = `${sessions.length}개 세션 중 표시 중`;
};
async function selectSession(instance) {
  try {
    const response = await fetch('/api/select-session', {method:'POST', headers:{'content-type':'application/json','x-dashboard-token':TOKEN}, body: JSON.stringify({instance_id: instance})});
    if (!response.ok) throw new Error('select failed');
    await tick(true);
  } catch (error) {
    toast('warn', '세션을 선택하지 못했습니다');
  }
}

function renderSessionMonitor(data) {
  const grid = document.getElementById('grid');
  if (!grid || typeof grid.insertAdjacentHTML !== 'function') return;
  const sessions = Array.isArray(data.sessions) ? data.sessions : [];
  if (!sessions.length) return;
  const scalar = value => typeof value === 'number' && Number.isFinite(value) ? value : null;
  const count = value => scalar(value) === null ? '—' : num(value);
  const rate = value => scalar(value) === null ? '—' : value.toFixed(1) + '/분';
  const seconds = value => scalar(value) === null ? '—' : (value / 1000).toFixed(2) + '초';
  const tokens = value => scalar(value) === null ? '—' : num(value);
  const mb = value => scalar(value) === null ? '—' : (value / 1048576).toFixed(1) + ' MB';
  const busy = session => (scalar(session.inflight) || 0) > 0 || (scalar(session.admission_queued) || 0) > 0 || (scalar(session.loop_p95_ms) || 0) >= 250;
  const age = timestamp => {
    const parsed = Date.parse(timestamp), now = Date.parse(data.generated_at);
    if (!Number.isFinite(parsed) || !Number.isFinite(now)) return '—';
    const elapsed = Math.max(0, (now - parsed) / 1000);
    return elapsed < 60 ? Math.round(elapsed) + '초 전' : Math.round(elapsed / 60) + '분 전';
  };
  const names = {openrouter: 'OpenRouter', local: 'Local', cli: 'CLI'};
  const rows = sessions.map(session => {
    const routes = session.routes || {};
    const selected = session.selected === true;
    const process = mb(session.rss_bytes) + ' · ' + (scalar(session.loop_p95_ms) === null ? '—' : session.loop_p95_ms.toFixed(1) + 'ms');
    const outputRate = scalar(session.output_tokens_per_second) === null ? '—' : session.output_tokens_per_second.toFixed(1) + ' 토큰/초';
    const progress = count(session.inflight)
      + (scalar(session.admission_active) === null ? '' : ' · 실행 ' + count(session.admission_active))
      + (scalar(session.admission_queued) === null ? '' : ' · 대기 ' + count(session.admission_queued));
    // Evidence-based state: each label names what the proxy actually reported. A number
    // that the proxy did not send stays unknown instead of implying a running turn.
    const queued = scalar(session.admission_queued);
    const active = scalar(session.inflight);
    const retryState = session.retry_health && session.retry_health.state;
    const stateLabel = session.status !== 'active' ? { text: '상태 확인 불가', tone: 'chip-warn' }
      : retryState === 'rate_limited' ? { text: '제공자 속도 제한', tone: 'chip-warn' }
      : queued !== null && queued > 0 ? { text: `대기 중 ${count(queued)}`, tone: 'chip-warn' }
      : active !== null && active > 0 ? { text: `모델 응답 대기 중 ${count(active)}`, tone: '' }
      : retryState === 'failing' ? { text: '연속 실패', tone: 'chip-warn' }
      : active === null ? { text: '진행 상태 미보고', tone: '' }
      : { text: '유휴', tone: '' };
    return `<tr class="${selected ? 'session-selected' : ''}">
      <td><span class="session-dot"></span><strong>${esc(session.project || '정보 없음')}</strong>
        <span class="chip ${stateLabel.tone}" title="프록시가 보고한 값만 사용합니다. 연결 종료는 서버 계산 중단을 뜻하지 않습니다.">${esc(stateLabel.text)}</span>
        ${session.project_source === 'inferred' ? '<span class="chip">추정</span>' : ''}
        ${session.branch ? `<span class="chip">${esc(session.branch)}</span>` : ''}
        ${session.retry_health && session.retry_health.state === 'failing' ? `<span class="chip chip-warn">연속 실패 ${num(session.retry_health.retries)}회</span>` : ''}
        ${session.retry_health && session.retry_health.state === 'retried' ? `<span class="chip">재시도 이력 ${num(session.retry_health.retries)}</span>` : ''}
        ${selected ? '<span class="chip chip-selected">표시 중</span>' : `<button type="button" class="btn btn-sm btn-ghost" data-session-select="${esc(session.instance_id)}">표시</button>`}
        <div class="session-path mono" title="${esc(session.cwd || '')}">${esc(session.cwd || '경로 미보고')}</div>
        <div class="session-service">${esc(names[session.provider] || session.provider || '?')} · :${esc(session.port)}</div></td>
      <td>${count(session.requests)}건 <small>${rate(session.rate_per_min)}</small></td>
      <td>외부 ${count(routes.external)} · Plan ${count(routes.plan)}</td>
      <td>${count(session.failed)} / ${count(session.aborted)}</td>
      <td>${progress}</td>
      <td>${seconds(session.latency_p95_ms)}</td>
      <td>${outputRate}</td>
      <td>${tokens(session.input_tokens)} / ${tokens(session.output_tokens)}</td>
      <td>${process}</td>
      <td>${age(session.last_ts)}${busy(session) ? ' <span class="chip chip-load">부하</span>' : ''}</td>
    </tr>`;
  }).join('');
  const card = `<section class="card col-12 session-monitor" id="session-monitor" tabindex="-1"><header class="card-h"><div><h2>세션별 모니터링</h2><p class="sub">세션별 요청·토큰·지연·프로세스 부하 · ${sessions.length}개 세션</p></div></header><div class="card-b"><div class="table-scroll"><table><thead><tr><th>세션 · 작업</th><th>요청</th><th>경로</th><th>실패/취소</th><th>진행</th><th>p95</th><th>출력</th><th>입력/출력 토큰</th><th>프로세스</th><th>마지막</th></tr></thead><tbody>${rows}</tbody></table></div><p class="hint">요청·토큰은 각 세션 프록시가 보고한 값입니다. 부하는 진행·대기 요청이 있거나 이벤트 루프 p95가 250ms 이상일 때 표시합니다. 표시 버튼을 누르면 위 상세 카드가 해당 세션 기준으로 전환됩니다.</p></div></section>`;
  const historyCard = Array.from(grid.children).find(node => node.textContent.includes('최근 요청 추이'));
  if (historyCard) historyCard.insertAdjacentHTML('afterend', card);
  else grid.insertAdjacentHTML('beforeend', card);
}
const renderGridWithSessionMonitor = renderGrid;
renderGrid = function (data) {
  renderGridWithSessionMonitor(data);
  renderSessionMonitor(data);
};
document.addEventListener('click', event => {
  const button = event.target.closest?.('[data-session-select]');
  if (!button) return;
  selectSession(button.dataset.sessionSelect);
});

function renderOverviewHero(data) {
  const card = document.querySelector?.('#grid .overview');
  const body = card?.querySelector('.card-b');
  if (!body) return;
  const current = data.active_session && !data.proxy_metrics?.stale ? data.proxy_metrics : null;
  const sessions = Array.isArray(data.sessions) ? data.sessions : [];
  const selected = sessions.find(session => session.selected);
  const number = value => Number.isFinite(value) && value >= 0 ? value : null;
  const count = value => value == null ? '—' : num(value);
  const routing = data.routing || {};
  const external = number(routing.counts?.external), plan = number(routing.counts?.plan);
  const total = external === null || plan === null ? null : external + plan;
  const share = total ? Math.round(100 * external / total) : null;
  const requests = number(current?.requests), ok = number(current?.ok);
  const failed = number(current?.failed), aborted = number(current?.aborted);
  const errors = failed !== null && (aborted ?? 0) <= failed ? failed - (aborted ?? 0) : null;
  const ended = ok !== null && failed !== null ? ok + failed : null;
  const nonCancelled = ok !== null && errors !== null ? ok + errors : null;
  const failureRate = nonCancelled ? (100 * errors / nonCancelled).toFixed(1) : null;
  const performance = current?.modelPerformance?.[current.configuration?.provider];
  const rate = number(performance?.outputTokens) !== null && number(performance?.elapsedMs)
    ? (1000 * performance.outputTokens / performance.elapsedMs).toFixed(1) : null;
  const p95 = number(current?.latencyMs?.external?.p95);
  const tokens = values => Array.isArray(values) && values.length && values.every(n => number(n) !== null)
    ? values.reduce((sum, n) => sum + n, 0) : null;
  const externalTokens = tokens(data.usage?.today?.external), planTokens = tokens(data.usage?.today?.plan);
  const todayTokens = externalTokens !== null && planTokens !== null ? externalTokens + planTokens : null;
  const todayCost = number(data.usage?.today_cost_usd), remaining = number(data.account?.remaining_usd);
  const age = number(routing.last?.age_seconds);
  const ageText = age === null ? '기록 없음' : age < 60 ? `${Math.round(age)}초 전` : `${Math.round(age / 60)}분 전`;
  const state = current ? routing.state : null;
  const led = state === 'plan' ? 'red' : state === 'external' ? 'green' : state === 'idle' ? 'amber' : '';
  const stateText = current ? routingStateText(routing) || '상태 확인'
    : data.active_session ? '세션 지표 확인 중' : '활성 세션 없음';
  const model = current?.configuration?.model || data.model || selected?.model || '모델 미설정';
  const repoLine = [selected?.repo !== selected?.project ? selected?.repo : '', selected?.branch, selected?.port ? ':' + selected.port : ''].filter(Boolean).join(' · ');
  const tile = (label, value, unit, detail) => `<div class="ov-tile"><div class="k">${esc(label)}</div>`
    + `<div class="v">${value === null ? '—' : `${esc(value)}<small>${esc(unit)}</small>`}</div><div class="c">${esc(detail)}</div></div>`;
  body.innerHTML = `<div class="ov-top"><div class="ov-state"><h3 class="ov-title" id="overview-state" tabindex="-1"><i class="ov-led ${led}" aria-hidden="true"></i>${esc(stateText)}</h3>`
    + `<span class="ov-sub">${esc(model)} · 마지막 결정 ${esc(ageText)}</span></div>`
    + `<div class="ov-route"><div class="ov-route-head"><b>최근 ${esc(routing.window_minutes || 60)}분 경로</b><span>${total === null ? '기록 없음' : count(total) + '건'}</span></div>`
    + `<div class="ov-bar${share === null ? '' : ' measured'}" aria-hidden="true"><i style="width:${share ?? 0}%"></i></div>`
    + `<div class="ov-route-foot"><span>외부 ${count(external)}건${share === null ? '' : ` · ${share}%`}</span><span>Plan ${count(plan)}건${share === null ? '' : ` · ${100-share}%`}</span></div></div></div>`
    + `<div class="ov-tiles">${tile('요청', requests === null ? null : count(requests), '건', current ? `종료 ${count(ended)} · 취소 ${count(aborted)} · 진행 ${count(number(current.inflightRequests))}` : '현재 세션 데이터 없음')}`
    + `${tile('실패율', failureRate, '%', `실패 ${count(errors)} · 취소 ${count(aborted)} 제외`)}`
    + `${tile('관측 속도', rate, '토큰/초', '출력 토큰 / 전체 요청 시간')}`
    + `${tile('외부 p95', p95 === null ? null : (p95 / 1000).toFixed(2), '초', '최근 외부 요청 기준')}</div>`
    + `<div class="ov-context"><div class="ov-ctx"><span>표시 세션</span><b>${esc(selected?.project || '정보 없음')}</b>`
    + (selected ? `<small>${esc([repoLine, selected.project_source === 'inferred' ? '추정' : '실행기 보고'].filter(Boolean).join(' · '))}</small>` : '') + `</div>`
    + `<div class="ov-ctx"><span>활성 세션</span><b>${sessions.length ? `<a id="overview-sessions" href="#session-monitor">${sessions.length}개 · 세션 보기</a>` : '0개'}</b></div>`
    + `<div class="ov-ctx"><span>오늘 사용</span><b><a id="overview-usage" href="/usage">${todayTokens === null ? '사용량 보기' : `${count(todayTokens)} 토큰`}</a></b>`
    + `<small>${esc([todayCost !== null ? '오늘 $' + todayCost.toFixed(3) : '', remaining !== null ? '잔액 $' + remaining.toFixed(2) : ''].filter(Boolean).join(' · '))}</small></div></div>`;
}
const renderGridWithOverviewHero = renderGrid;
renderGrid = function (data) {
  renderGridWithOverviewHero(data);
  renderOverviewHero(data);
};

// Attention-first queue: a person's next action comes before any metric. The
// badge/notification functions above remain the proactive signal; this queue
// persists acknowledgment, snooze and resolution state on the server.
function attentionAge(item) {
  const age = Number(item.age_seconds);
  if (!Number.isFinite(age)) return '';
  if (age < 60) return Math.round(age) + '초 전';
  if (age < 3600) return Math.round(age / 60) + '분 전';
  return Math.round(age / 3600) + '시간 전';
}
function attentionButtons(item) {
  if (item.state === 'acknowledged' || item.state === 'snoozed') {
    return `<button class="btn btn-sm btn-ghost" data-attention-action="reopen" data-attention-id="${esc(item.id)}">다시 열기</button>`;
  }
  return `<button class="btn btn-sm" data-attention-action="ack" data-attention-id="${esc(item.id)}">확인</button>`
    + `<button class="btn btn-sm btn-ghost" data-attention-action="snooze" data-attention-minutes="60" data-attention-id="${esc(item.id)}">1시간 미루기</button>`
    + `<button class="btn btn-sm btn-ghost" data-attention-action="resolve" data-attention-id="${esc(item.id)}">해결</button>`;
}
function attentionItem(item) {
  const level = item.level === 'critical' ? 'critical' : 'warn';
  const state = item.state === 'snoozed' ? ` · ${esc(item.snooze_until || '')}까지 미룸`
    : item.state === 'acknowledged' ? ' · 확인함' : '';
  const project = item.project ? ` · ${esc(item.project)}` : '';
  return `<article class="attention-item ${level}" data-attention-row="${esc(item.id)}">
    <span class="attention-dot" aria-hidden="true"></span>
    <div class="attention-body"><b>${esc(item.title)}</b><p>${esc(item.detail || '')}</p>
    <small>${esc(attentionAge(item))}${project}${state}</small></div>
    <div class="attention-actions">${attentionButtons(item)}</div></article>`;
}
function renderAttentionQueue(data) {
  const host = document.getElementById('alerts');
  if (!host) return;
  const attention = data.attention || {};
  const counts = attention.counts || {};
  const open = Array.isArray(attention.items) ? attention.items : [];
  const guide = data.configured ? '' : '<div class="attention-guide"><b>처음 설정이 필요합니다.</b> 설정에서 서비스와 모델을 저장한 뒤 새 세션을 시작하세요. <a class="btn btn-sm" href="/settings">설정 열기</a></div>';
  if (!open.length && !guide) {
    host.innerHTML = '';
    return;
  }
  host.innerHTML = `<section class="attention" aria-labelledby="attention-title">
    <header class="attention-head"><div><h2 id="attention-title" tabindex="-1">지금 필요한 것</h2>
    <p class="sub">${counts.critical ? '치명 ' + counts.critical + ' · ' : ''}조치 ${open.length}건</p></div>
    <span class="pill ${counts.critical ? 'signal-red' : 'signal-warn'}">${counts.critical ? '확인 필요' : '주의'}</span></header>
    <div class="card-b">${guide}<div class="attention-list">${open.map(attentionItem).join('')}</div></div></section>`;
}
function attentionHistory(data) {
  const attention = data.attention || {};
  const pending = [...(attention.acknowledged || []), ...(attention.snoozed || [])];
  const history = attention.history || [];
  if (!pending.length && !history.length) return '';
  return `<div class="card col-12"><div class="card-h"><h3>주의 항목 이력</h3></div><div class="card-b">
    ${pending.map(attentionItem).join('')}
    ${history.map(item => `<div class="attention-body"><b>${esc(item.title)}</b><p>${esc(item.detail || '')}</p><small>${esc(attentionAge(item))}${item.project ? ' · ' + esc(item.project) : ''} · 해결</small></div>`).join('')}
  </div></div>`;
}
// Alerts and the session table are both replaced during a snapshot refresh.
const renderBeforeFocusRestore = render;
function controlOffset(control, viewport) {
  const rect = control.getBoundingClientRect();
  const bounds = viewport.getBoundingClientRect();
  return {x:rect.left - bounds.left, y:rect.top - bounds.top};
}
render = function(data) {
  const focused = document.activeElement;
  const key = focused?.dataset;
  const viewport = (key?.attentionAction || key?.sessionSelect) && focused.closest('.attention-list, .table-scroll');
  const offset = viewport && controlOffset(focused, viewport);
  renderBeforeFocusRestore(data);
  let next;
  if (key?.attentionAction) {
    next = Array.from(document.querySelectorAll('[data-attention-action]')).find(button =>
      button.dataset.attentionId === key.attentionId && button.dataset.attentionAction === key.attentionAction)
      || document.getElementById('attention-title');
  } else if (key?.sessionSelect) {
    next = Array.from(document.querySelectorAll('[data-session-select]')).find(button =>
      button.dataset.sessionSelect === key.sessionSelect) || document.getElementById('session-monitor');
  } else if (['overview-sessions','overview-usage','session-monitor','attention-title','overview-state'].includes(focused?.id)) {
    next = document.getElementById(focused.id);
  } else return;
  const newViewport = offset && next?.closest('.attention-list, .table-scroll');
  if (newViewport) {
    const position = controlOffset(next, newViewport);
    newViewport.scrollBy(position.x - offset.x, position.y - offset.y);
  }
  (next || document.getElementById('overview-state'))?.focus({preventScroll:true});
};
const renderAlertsLegacy = renderAlerts;
renderAlerts = function (data) {
  if (!data || !data.attention) return renderAlertsLegacy(data);
  renderAttentionQueue(data);
};
function attentionCounts(data) {
  const counts = data && data.attention && data.attention.counts;
  if (counts) return {critical: counts.critical || 0, warn: counts.warn || 0};
  const items = [...(data?.alerts || []), ...(data?.insights || [])];
  const fallback = {critical: 0, warn: 0};
  for (const item of items) {
    if (item.level === 'critical') fallback.critical += 1;
    else if (item.level === 'warn') fallback.warn += 1;
  }
  return fallback;
}
async function attentionAction(id, action, minutes) {
  const response = await fetch('/api/attention', {method: 'POST',
    headers: {'content-type': 'application/json', 'x-dashboard-token': TOKEN},
    body: JSON.stringify({id, action, minutes})});
  let result = {};
  try { result = await response.json(); } catch (error) {}
  if (!response.ok || !result.updated) {
    toast('bad', result.error === 'attention_not_found' ? '이미 정리된 항목입니다' : '주의 항목을 변경하지 못했습니다');
    return;
  }
  if (action === 'ack') toast('ok', '확인으로 표시했습니다');
  else if (action === 'snooze') toast('ok', '1시간 미뤘습니다');
  else if (action === 'resolve') toast('ok', '해결로 표시했습니다');
  else toast('ok', '다시 열었습니다');
  await tick(true);
}
document.addEventListener('click', event => {
  const button = event.target.closest('[data-attention-action]');
  if (!button) return;
  attentionAction(button.dataset.attentionId, button.dataset.attentionAction,
    Number(button.dataset.attentionMinutes || 0) || undefined);
});
