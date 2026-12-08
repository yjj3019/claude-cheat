
const MAX_USAGE_INSTANCES=1024, MAX_USAGE_CANDIDATES=4096;
let usageSequence = 0;
let lastUsagePeriod = null;
let lastUsageFetched = null;
let usageInstance = '';
const usageProviders = {plan:'Claude Plan',local:'Local LLM',openrouter:'OpenRouter',cli:'CLI',unknown:'제공자 미확인'};
function usageNumber(value) { return Number.isSafeInteger(value) && value >= 0 ? num(value) : '미보고'; }
function usageDuration(value) { return typeof value === 'number' && Number.isFinite(value) && value >= 0 ? `${num(Math.round(value))} ms` : '미보고'; }
function usageChart(rows, period) {
  const periods = new Map();
  for (const row of rows) {
    if (!row || typeof row.bucket !== 'string' || !/^\d{4}-\d{2}(?:-\d{2})?$/.test(row.bucket)) continue;
    const point = periods.get(row.bucket) || {bucket:row.bucket,input:0,output:0,inputSamples:0,outputSamples:0};
    if (Number.isSafeInteger(row.input_tokens) && row.input_tokens >= 0 && Number.isSafeInteger(row.input_samples) && row.input_samples > 0) { point.input += row.input_tokens; point.inputSamples += row.input_samples; }
    if (Number.isSafeInteger(row.output_tokens) && row.output_tokens >= 0 && Number.isSafeInteger(row.output_samples) && row.output_samples > 0) { point.output += row.output_tokens; point.outputSamples += row.output_samples; }
    periods.set(row.bucket,point);
  }
  const points = [...periods.values()].sort((a,b)=>a.bucket.localeCompare(b.bucket)).map(point=>{
    const [year,month,day] = point.bucket.split('-').map(Number);
    const stamp = Date.UTC(year,month-1,day || 1);
    const date = new Date(stamp);
    const valid = date.getUTCFullYear() === year && date.getUTCMonth() === month-1 && date.getUTCDate() === (day || 1);
    return {...point, position:valid ? (period === 'month' ? year*12+month-1 : stamp/86400000) : NaN};
  }).filter(point=>Number.isFinite(point.position));
  if (!points.length) return '<p class="empty">수집된 사용량이 없습니다. 새 실행기에서 요청을 완료하면 표시됩니다.</p>';
  const high = Math.max(1,...points.flatMap(p=>[p.inputSamples ? p.input : 0,p.outputSamples ? p.output : 0]));
  const first=points[0].position, last=points.at(-1).position;
  const coordinate = point => points.length === 1 ? 50 : 3 + 94*(point.position-first)/(last-first || 1);
  const step=period === 'week' ? 7 : 1;
  const path = (name,samples) => {
    let previous=null;
    return points.map(point=>{
      if (!point[samples]) {previous=null;return '';}
      const x=coordinate(point), y=45-40*point[name]/high;
      const part = `${previous !== null && point.position-previous === step ? 'L':'M'}${x.toFixed(2)} ${y.toFixed(2)}`;
      previous=point.position;return part;
    }).filter(Boolean).join(' ');
  };
  const dots=(name,samples,color)=>points.filter(point=>point[samples]).map(point=>`<circle cx="${coordinate(point).toFixed(2)}" cy="${(45-40*point[name]/high).toFixed(2)}" r=".8" fill="${color}"/>`).join('');
  const inputs=path('input','inputSamples'), outputs=path('output','outputSamples');
  if (!inputs && !outputs) return '<p class="empty">토큰 사용량을 보고한 응답이 없습니다. 미보고는 0으로 표시하지 않습니다.</p>';
  return `<div class="usage-plot"><svg viewBox="0 0 100 50" role="img" aria-label="보고된 입력 및 출력 토큰 추이"><path d="${inputs}" fill="none" stroke="#5b9dff" stroke-width="1.2" vector-effect="non-scaling-stroke"/><path d="${outputs}" fill="none" stroke="#43d9a3" stroke-width="1.2" vector-effect="non-scaling-stroke"/>${dots('input','inputSamples','#5b9dff')}${dots('output','outputSamples','#43d9a3')}</svg></div><p class="hint">입력 ● 파랑 · 출력 ● 녹색 · 최대 ${num(high)} 토큰 · ${esc(points[0].bucket)} ~ ${esc(points.at(-1).bucket)}. 값은 보고된 표본의 합이며 미보고 구간은 이어 그리지 않습니다.</p>`;
}
function renderUsage(payload) {
  const status=document.getElementById('usage-status'), grid=document.getElementById('usage-grid');
  if (!payload) {status.textContent='모니터링 정보를 불러오지 못했습니다.';grid.innerHTML='';return;}
  const reportBuilding = payload.status === 'building';
  const report=payload.report || {}, allRows=Array.isArray(report.rows)?report.rows:[], sessions=Array.isArray(payload.sessions)?payload.sessions:[];
  const available = new Set(allRows.map(row=>row.instance_id).filter(id=>typeof id==='string' && /^[a-f0-9]{32}$/i.test(id)));
  if (usageInstance) available.add(usageInstance);
  const ids = [...available].sort();
  const rows=usageInstance ? allRows.filter(row=>row.instance_id===usageInstance) : allRows;
  const recordingWarning = sessions.some(s => s.status !== 'active' || !s.recording || s.recording.enabled !== true || [s.recording.dropped,s.recording.errors,s.recording.pending].some(value => !Number.isSafeInteger(value) || value !== 0));
  const partial=recordingWarning || payload.error || payload.sessions_error || payload.sessions_partial || payload.collection?.pending || (payload.collection?.errors||[]).length || report.coverage==='partial' || report.truncated;
  status.textContent=reportBuilding?'사용량 ledger 수집 대기 중입니다. host 자원과 인증된 proxy 상태는 별도 수집분으로 표시합니다.':partial?'일부 수집이 지연되거나 누락됐습니다. 표시된 수치는 확인된 범위만 포함합니다.':
    (report.collection_started ? '첫 관측: '+report.collection_started+' · 수집된 범위만 표시' : allRows.length ? '첫 관측 시각 미보고 · 수집된 범위만 표시' : '아직 수집된 요청이 없습니다.');
  if (Number.isSafeInteger(report.model_provenance_unverified) && report.model_provenance_unverified > 0) status.textContent += ` 이전 수집 형식 ${usageNumber(report.model_provenance_unverified)}건의 실제 모델 출처 미확인: 보고 모델 미보고로 표시.`;
  const recordingText = s => { const r=s.recording; if (s.status !== 'active' || !r || r.enabled === null) return '기록 상태 미보고'; if (!r.enabled) return '기록 꺼짐'; return `누락 ${usageNumber(r.dropped)} · 오류 ${usageNumber(r.errors)} · 대기 ${usageNumber(r.pending)}`; };
  const blockerText=counts=>counts==null?'미보고':Object.entries(counts).sort((a,b)=>b[1]-a[1]).map(([k,n])=>(k==='other'?'기타':esc(k))+' '+usageNumber(n)).join(' · ')||'0건';
  const buildName=s=>[s.proxy_version||'버전 미보고',s.proxy_hash||'빌드 미보고'].join(' / ');
  const builds=new Map();
  for(const s of sessions){
    const key=buildName(s);
    if(!builds.has(key))builds.set(key,{sessions:0,reported:0,counts:{},detailReported:0,details:{}});
    const group=builds.get(key);
    group.sessions++;
    if(s.status!=='active'||s.plan_blockers==null)continue;
    group.reported++;
    if(s.plan_blocker_details!=null){
      group.detailReported++;
      for(const [reason,n] of Object.entries(s.plan_blocker_details))group.details[reason]=(group.details[reason]||0)+n;
    }
    for(const [reason,n] of Object.entries(s.plan_blockers))group.counts[reason]=(group.counts[reason]||0)+n;
  }
  const buildRows=Array.from(builds,([name,g])=>`<tr><td>${esc(name)}</td><td>${g.reported} / ${g.sessions}</td><td>${blockerText(g.reported?g.counts:null)}</td><td>${blockerText(g.detailReported?g.details:null)} (${g.detailReported}/${g.sessions})</td></tr>`).join('');
  const buildCard=card('버전별 Plan 전환 사유','실행기 시작 후 누적 · 현재 수집된 세션 중 보고분 합계',buildRows?`<table><tr><th>버전 / 빌드</th><th>보고 / 관측</th><th>사유별 건수</th><th>도구 변경 상세 (보고/관측)</th></tr>${buildRows}</table>`:'관측 세션 없음');
  const sessionRows=sessions.map(s=>`<tr><td class="mono">${esc((s.instance_id||'').slice(0,8))}<br><small>${esc(buildName(s))}<br>${blockerText(s.plan_blockers)}<br>도구 변경 상세: ${blockerText(s.plan_blocker_details)}</small></td><td>${esc(usageProviders[s.provider]||'제공자 미확인')}</td><td>${s.status==='active'?'인증 확인':'상태 미확인'}<br><small>${recordingText(s)}</small></td><td class="num">${usageNumber(s.inflight)}</td><td class="num">${usageNumber(s.queued)}</td><td class="num">${usageNumber(s.requests)}<br><small>추론 요청 / 전송 / 재전송: ${usageNumber(s.logical_messages)} / ${usageNumber(s.upstream_calls)} / ${usageNumber(s.repeat_calls)}<br>재전송 관측 토큰: ${usageNumber(s.repeat_tokens)}<br>캐시 읽기 / 쓰기: ${usageNumber(s.cache_read)} / ${usageNumber(s.cache_write)}<br>대화별 Plan 후 Local 첫 시도 성공 / 최종 복귀 / 적격: ${usageNumber(s.first_local_returns)} / ${usageNumber(s.local_returns)} / ${usageNumber(s.eligible_after_plan)}<br>대화 미식별 실행기 후속: ${usageNumber(s.instance_followups)}</small></td><td class="num">${usageNumber(s.route_external)} / ${usageNumber(s.route_plan)}</td><td class="num">${usageNumber(s.failed)}</td><td class="num">${usageDuration(s.p95_ms)}</td></tr>`).join('');
  const host=payload.host_resources||{}, aggregate=payload.aggregate_sessions||{};
  const hostAge=host.sampled_at?Math.max(0,Math.round((Date.now()-Date.parse(host.sampled_at))/1000)):null;
  const hostErrors=[host.cpu_error?'CPU 미측정':null,host.memory_error?'메모리 미측정':null].filter(Boolean).join(' · ');
  const hostStatus=hostErrors?`${hostErrors} · OS API 미지원 또는 표본 실패`:host.error==='cpu_warming_up'?'CPU 첫 표본입니다. 다음 수집부터 사용률이 계산됩니다.':hostAge!==null?`host 표본 ${hostAge}초 전 · ${host.source||'출처 미보고'}`:'host 자원 표본 대기 중';
   const providerTotals=Object.entries(aggregate.by_provider||{}).filter(([,v])=>v&&Object.values(v).some(n=>Number.isSafeInteger(n))).map(([p,v])=>`${usageProviders[p]||p}: ${usageNumber(v.rss_bytes)} B RSS`).join(' · ')||'제공자별 RSS 미보고';
  const coverage=aggregate.metric_coverage||{};
  const coverageText=Object.entries(coverage).map(([k,v])=>`${({requests:'요청',failed:'실패',inflight:'진행',rss_bytes:'RSS',route_external:'외부 경로',route_plan:'Plan 경로',admission_active:'슬롯',admission_max:'동시 한도',admission_inflight_bytes:'본문 메모리',admission_max_bytes:'본문 예산',admission_rejected_concurrency:'동시 거부',admission_rejected_bytes:'본문 거부',local_rejected:'Local 대기 거부',cli_rejected:'CLI 429'})[k]||k} ${usageNumber(v?.reported)}/${usageNumber(v?.active)}`).join(' · ');
  const val=(key)=>aggregate[key]===null||aggregate[key]===undefined?'미보고':usageNumber(aggregate[key]);
  const requestLimits=`요청 동시 ${val('admission_active')}/${val('admission_max')} · 본문 메모리 ${val('admission_inflight_bytes')}/${val('admission_max_bytes')} B`;
  const rejectTotals=`거부 누적: 동시 429 ${val('admission_rejected_concurrency')} · 본문 예산 503 ${val('admission_rejected_bytes')} · Local 대기 ${val('local_rejected')} · CLI 429 ${val('cli_rejected')}`;
  const aggregateStatus=aggregate.partial?`수집 범위 일부 미확인 · 주기당 ${MAX_USAGE_INSTANCES}개, 후보 최대 ${MAX_USAGE_CANDIDATES}개를 순환 조회합니다. 후보 상한 초과는 포함되지 않습니다.`:`인증 세션 ${usageNumber(aggregate.observed_instances)}개`;
  const telemetryCard=card('호스트 · 실행기 자원',`${usageNumber(aggregate.active_instances)}개 인증 실행기${aggregate.partial?' · 일부 인스턴스 미확인':''}`,
    `<div class="metrics-strip"><div class="m"><span class="k">호스트 CPU</span><span class="v">${typeof host.cpu_percent==='number'?num(host.cpu_percent)+'%':'미보고'}</span></div>`+
    `<div class="m"><span class="k">호스트 메모리</span><span class="v">${typeof host.memory_percent==='number'?num(host.memory_percent)+'%':'미보고'}</span></div>`+
    `<div class="m"><span class="k">호스트 사용 / 가용</span><span class="v">${usageNumber(host.memory_used_bytes)} / ${usageNumber(host.memory_available_bytes)} B</span></div>`+
    `<div class="m"><span class="k">활성 실행기 합계 RSS</span><span class="v">${usageNumber(aggregate.rss_bytes)} B</span></div>`+
    `<div class="m"><span class="k">활성 실행기 요청 · 진행</span><span class="v">${usageNumber(aggregate.requests)} · ${usageNumber(aggregate.inflight)}</span></div></div>`+
    `<p class="hint">추론 요청 / 전송 / 재전송: ${val('logical_messages')} / ${val('upstream_calls')} / ${val('repeat_calls')} · 첫 전송 성공: ${val('first_call_success')} · 사용량 보고 전송: ${val('measured_calls')} · 관측 입력 / 출력: ${val('observed_input')} / ${val('observed_output')} · 캐시 읽기 / 쓰기: ${val('cache_read')} / ${val('cache_write')} · 대화별 Plan 후 Local 첫 시도 성공 / 최종 복귀 / 적격: ${val('first_local_returns')} / ${val('local_returns')} / ${val('eligible_after_plan')} · 대화 미식별 실행기 후속: ${val('instance_followups')} · 재전송 관측 토큰: ${val('repeat_tokens')} · 경로 선택 합계 외부 / Plan: ${val('route_external')} / ${val('route_plan')} · ${esc(requestLimits)} · ${esc(rejectTotals)}</p><p class="hint">${esc(hostStatus)} · ${esc(aggregateStatus)} · 표본 ${esc(coverageText||'미보고')} · ${esc(providerTotals)}. 합계는 인증된 활성 세션의 필드가 모두 보고될 때만 표시합니다. 최대 ${MAX_USAGE_INSTANCES}개 인스턴스를 조회하며 초과 세션은 순환 수집합니다. OS host 메모리와 proxy RSS는 별도 지표입니다. GPU 메모리는 측정하지 않습니다.</p>`);
  const details=rows.map(row=>`<tr><td>${esc(row.bucket||'—')}</td><td>${esc(usageProviders[row.provider]||'제공자 미확인')}</td><td class="mono">${esc(row.requested_model||'미보고')}</td><td class="mono">${esc(row.reported_model||'미보고')}</td><td class="mono">${esc((row.instance_id||'').slice(0,8))}</td><td class="num">${usageNumber(row.requests)}</td><td class="num">${usageNumber(row.failed)}</td><td class="num">${usageNumber(row.input_tokens)} <small>(${usageNumber(row.input_samples)}/${usageNumber(row.requests)})</small></td><td class="num">${usageNumber(row.output_tokens)} <small>(${usageNumber(row.output_samples)}/${usageNumber(row.requests)})</small></td><td class="num">${usageDuration(row.mean_elapsed_ms)}</td></tr>`).join('');
  const requestTotal = rows.reduce((total, row) => total + row.requests, 0);
  function cacheMetric(label, tokenKey, sampleKey) {
    let tokens = 0, samples = 0;
    for (const row of rows) {
      if (Number.isSafeInteger(row[tokenKey]) && row[tokenKey] >= 0 && Number.isSafeInteger(row[sampleKey]) && row[sampleKey] > 0) {
        tokens += row[tokenKey];
        samples += row[sampleKey];
      }
    }
    return `<div><dt>${label}</dt><dd>${samples ? num(tokens) + ' 토큰' : '미보고'}<small>${num(samples)} / ${num(requestTotal)}건 보고</small></dd></div>`;
  }
  const cacheSummary = rows.length ? '<dl class="usage-cache">'
    + cacheMetric('캐시 읽기', 'cache_read_tokens', 'cache_read_samples')
    + cacheMetric('캐시 쓰기', 'cache_creation_tokens', 'cache_creation_samples') + '</dl>' : '';
  const filterFocused = document.activeElement?.id === 'usage-instance';
  const selector=`<label for="usage-instance">사용량 범위</label> <select id="usage-instance" class="input"><option value="">전체 수집 실행기</option>${ids.map(id=>`<option value="${esc(id)}"${id===usageInstance?' selected':''}>${esc(id.slice(0,8))}</option>`).join('')}</select><p class="hint">캐시 읽기·쓰기, 토큰 추이와 상세 표에 적용됩니다.</p>`;
  const emptyUsage = reportBuilding ? '선택한 범위의 사용량을 수집하고 있습니다.'
    : usageInstance ? '조회 기간에 선택한 실행기의 기록이 없습니다.' : '조회 기간에 수집된 사용량이 없습니다.';
  const emptyUsageHtml = `<p class="empty">${emptyUsage}</p>`;
  const chart = rows.length ? usageChart(rows,report.period || document.getElementById('usage-period').value || 'day') : emptyUsageHtml;
  grid.innerHTML=card('기간별 사용량','선택한 기간과 실행기의 보고값',selector + cacheSummary + chart) +
    card('실행기별 현재 상태','수집 시점 기준 · 경로는 실행기 시작 후 선택 건수 · 직접 Sonnet은 미관측', sessionRows ? `<div class="table-scroll"><table><thead><tr><th>실행기</th><th>서비스</th><th>상태</th><th>진행</th><th>대기</th><th>요청</th><th>외부 / Plan</th><th>실패</th><th>p95</th></tr></thead><tbody>${sessionRows}</tbody></table></div>` : '<p class="empty">인증된 실행기 기록이 없습니다. 기존 실행기와 직접 Sonnet은 표시되지 않을 수 있습니다.</p>') +
    card('기간 · 모델 · 실행기별','괄호는 토큰을 보고한 응답 수 / 전체 요청 수', details ? `<div class="table-scroll"><table><thead><tr><th>기간</th><th>서비스</th><th>요청 모델</th><th>보고 모델</th><th>실행기</th><th>요청</th><th>실패</th><th>입력 토큰</th><th>출력 토큰</th><th>평균 시간</th></tr></thead><tbody>${details}</tbody></table></div>` : emptyUsageHtml) + telemetryCard + buildCard;
  if (filterFocused) document.getElementById('usage-instance')?.focus?.({preventScroll:true});
  document.getElementById('usage-instance')?.addEventListener('change', event=>{usageInstance=event.target.value;renderUsage(payload);});
}
async function loadUsage() {
  const period=document.getElementById('usage-period').value || 'day';
  const sequence=++usageSequence;
  try {
    const response=await fetch('/api/usage-stats?period='+encodeURIComponent(period),{headers:{'x-dashboard-token':TOKEN},cache:'no-store'});
    if (!response.ok) throw new Error('unavailable');
    const data=await response.json(); if(sequence===usageSequence) {
      renderUsage(data);
      if (data && data.status === 'ready') {
        lastUsagePeriod = period;
        lastUsageFetched = new Date().toLocaleTimeString();
        document.getElementById('usage-status').textContent += ' · 조회 시각 ' + lastUsageFetched + ' (수집 완료 시각 아님)';
      } else { lastUsagePeriod = null; lastUsageFetched = null; }
    }
  } catch (_) { if(sequence===usageSequence) {
    const status=document.getElementById('usage-status'), grid=document.getElementById('usage-grid');
    if (lastUsagePeriod === period && lastUsageFetched) status.textContent='새 조회 실패 · 마지막 조회 '+lastUsageFetched+'의 결과를 표시합니다. 수집 완료 시각은 아닙니다.';
    else { status.textContent='사용량을 불러오지 못했습니다.'; grid.innerHTML=''; }
  } }
}
let usageTimer = null, usagePollGeneration = 0;
async function pollUsage() {
  const generation = ++usagePollGeneration;
  clearTimeout(usageTimer);
  if (document.hidden) return;
  await loadUsage();
  if (generation === usagePollGeneration && !document.hidden) usageTimer = setTimeout(pollUsage, 30000);
}
document.addEventListener('visibilitychange', () => {
  clearTimeout(usageTimer);
  ++usagePollGeneration;
  if (!document.hidden) pollUsage();
});
document.getElementById('stamp').textContent='수집된 사용량 · 실행기별 관측 상태';
document.getElementById('usage-period').addEventListener('change',loadUsage);
pollUsage();
