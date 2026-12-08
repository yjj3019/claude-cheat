
function renderBlackbox(data) {
  const node = document.getElementById('blackbox-status');
  if (!node) return;
  const active = data && data.active === true;
  const detailState = ({waiting:'새 세션 연결 대기 · 오래 지속되면 기록을 종료하고 다시 시작한 뒤 새 세션을 실행하세요', connected:'새 세션 연결됨',
    unavailable:'상세 수집 불가 · 세션/파일 확인 필요', not_requested:'상세 기록 미선택'})[data?.detail_status] || '상세 연결 상태 미보고';
  node.textContent = active ? '기록 중 · ' + (data.mode === 'detailed' ? '상세' : '진단 정보') +
    ' · 문제 표시 ' + (Number.isSafeInteger(data.incidents) ? data.incidents : 0) + '건' +
    (data.mode === 'detailed' ? ' · ' + detailState + (data.details_available === true ? ' · 상세 내용 저장됨' : ' · 상세 내용 아직 없음') : '') + (data.started_at ? ' · 시작 ' + new Date(data.started_at).toLocaleString('ko-KR') : '') + (Number.isSafeInteger(data.discarded) && data.discarded > 0 ? ' · 폐기 ' + data.discarded + '건' : '') : '기록 꺼짐';
  for (const [id, disabled] of [['blackbox-start',active],['blackbox-mark',!active],['blackbox-stop',!active]]) {
    const button = document.getElementById(id); if (button) button.disabled = disabled;
  }
}
async function loadBlackbox() {
  try {
    const response = await fetch('/api/blackbox', {headers:{'x-dashboard-token':TOKEN},cache:'no-store'});
    if (!response.ok) throw new Error('unavailable');
    renderBlackbox(await response.json());
  } catch (_) {
    const node = document.getElementById('blackbox-status');
    if (node) node.textContent = '블랙박스 상태를 확인하지 못했습니다.';
  }
}
async function blackboxAction(action) {
  const detailed = document.getElementById('blackbox-detailed')?.checked === true;
  if (action === 'start' && detailed && !window.confirm('상세 기록은 민감한 대화와 도구 입출력을 포함할 수 있습니다. 기록을 시작하시겠습니까?')) return;
  try {
    const response = await fetch('/api/blackbox', {method:'POST',headers:{'content-type':'application/json','x-dashboard-token':TOKEN},
      body:JSON.stringify(action === 'start' ? {action,mode:detailed?'detailed':'metadata'} : {action})});
    if (!response.ok) throw new Error('failed');
    renderBlackbox(await response.json());
  } catch (_) {
    const node = document.getElementById('blackbox-status');
    if (node) node.textContent = '기록 요청에 실패했습니다. 저장 상태를 확인해 주세요.';
  }
}
if (document.getElementById('blackbox-status')) loadBlackbox();
document.getElementById('stamp').textContent = '기록 상태와 문제 시점을 관리합니다';
