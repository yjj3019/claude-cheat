# AGENTS.md

이 파일은 이 저장소에서 코드를 고치는 AI 에이전트를 위한 안내입니다. 사람을 위한
정책과 검증 명령의 **단일 기준은 [CONTRIBUTING.md](CONTRIBUTING.md)** 이며, 특히
[검증 계약](CONTRIBUTING.md#검증-계약) 절이 기준입니다. 이 파일은 그 내용을 복사하지
않고 가리키기만 합니다.

## 프로젝트 한 줄 요약

Claude Code 앞에 서서 요청을 OpenRouter·Local LLM·CLI 백엔드로 라우팅하는 Windows용
로컬 프록시와 그 대시보드. 제품 코드는 표준 라이브러리만 쓰고 빌드 단계가 없습니다.

## 지도

| 경로 | 역할 |
| --- | --- |
| `RouteYard.ps1`, `RouteYard.cmd` | 세션 진입점(정책 우회 실행) |
| `installLauncher.ps1` | 전역 실행기 설치·PATH 등록 |
| `openrouterAdvisor.py` | 세션 오케스트레이션·프로바이더 선택·env 구성 |
| `claudeRouteProxy.mjs` | HTTP 프록시: 모델별 라우팅, 검증, 재시도, SSE |
| `claudeChatAdapter.mjs` | `/v1/messages`가 404인 Local 모델용 chat/completions 변환 |
| `brandNames.py` | 옛 이름(OpenClaude) 설정 파일·환경 변수를 그대로 읽는 호환 규칙 |
| `routeConfig.py` | 설정 읽기·검증·원자적 저장 |
| `routeDashboard.py` | 대시보드·설정/사용량 API |
| `mcpRegistry.py` | MCP 커넥터 정의·검증·stdio 클라이언트·세션 설정 생성 |
| `skillRegistry.py` | 로컬 SKILL.md 발견·검증·고정 목록·세션 안내 생성 |
| `skillUsage.py` | 세션 사용 증거 읽기·검증·이름별 집계(경로·본문 없음) |
| `triggerRegistry.py` | 예약 정의·검증·슬롯 계산 |
| `runLedger.py` | 발화 기록 SQLite 원장(선점·펜스·미확정·확인) |
| `scheduler.py` | 틱 루프·대기열·세션 전달 텍스트 |
| `autopilot.py` | 대기열 무인 실행 정책·일일 예산·승인 게이트·실행기 |
| `webhookRegistry.py` | 웹훅 정의·HMAC 서명 검증·레이트리밋·대기열 투입 |
| `watchdog.py` | 주기 틱 스레드: 슬롯 발화 → 대기열 → 오토파일럿 인계 |
| `installWatchdogTask.ps1` | 로그온 워치독 작업 스케줄러 등록·조회·해제(사용자별) |
| `manifestStore.py` | 레지스트리 공용 JSON 매니페스트 읽기·원자적 쓰기·잠금 |
| `dashboard/` | 대시보드 UI 자산: `*.css`, `*.js`, `*.html` (모듈이 읽어서 조립) |
| `doctor.py` | 세션 없이 설치 상태를 점검하고 리다크션된 보고서를 출력 |
| `cliBackend.py` | Claude Code·Codex·Grok CLI 백엔드 |
| `localProcessTree.py` | Windows Job 객체 기반 프로세스 트리 종료 |
| `usage_ledger.py` | SQLite 사용량 원장 |
| `routeVersion.py` | 버전·업데이트 확인 |
| `tests/` | Python `unittest` 30여 개 + Node `node:test` 30여 개 |
| `tests/run_tests.py`, `tests/run_node_tests.mjs` | 샤딩 러너. 테스트가 사라진 실행을 실패(exit 3)로 처리 |

## 작업 방식

1. **먼저 재현하세요.** 버그 수정이면 실패하는 테스트를 먼저 쓰고, 고치고, 테스트가
   통과하는 것을 확인합니다. 이 저장소의 회귀 테스트는 대부분 "실제로 났던 실패"를
   고정한 것입니다.
2. **표면을 좁게 유지하세요.** 프록시 검증 규칙, 설정 스키마, 사용량 회계는 서로
   맞물려 있습니다. 한 곳을 바꾸면 관련 테스트를 함께 보세요.
3. **돈이 드는 경로를 기본값으로 두지 마세요.** 실 CLI·실 제공자 호출은
   `CLAUDE_CHEAT_LIVE=1` 같은 명시적 플래그 뒤에 둡니다.
4. **문서 수치를 손으로 적지 마세요.** 테스트 개수·줄 수 같은 값은 시간이 지나면
   틀립니다. 필요하면 측정 명령을 적으세요.

## SSE·스트리밍을 건드릴 때

프로토콜 프레임은 제공자마다 다르게 옵니다. `tests/sseFraming.test.mjs`가 고정한
규칙을 깨지 마세요.

- 프레임은 `\n\n`으로 자르고 남은 조각은 버퍼에 보관합니다.
- `data:` 줄은 각각 trim해서 `\n`으로 이어 붙입니다.
- `event:` 줄이 여러 개면 **마지막 비어 있지 않은 값**이 이름입니다.
- `[DONE]`은 주변 공백을 무시하고 비교합니다(`\n[DONE]`도 종료 신호).
- 데이터가 비어 있는 프레임은 이벤트가 아니라 제어 프레임입니다.

## 피해야 할 것

- **사용자 설정을 테스트에서 건드리지 마세요.** `%APPDATA%`, `~/.claude`, 실제
  `routeyard.config.yaml`을 읽거나 쓰는 테스트는 임시 디렉터리로 리디렉션해야 합니다.
- **소유를 증명하지 않은 프로세스를 죽이지 마세요.** 포트를 잡고 있는 프로세스가 우리
  것인지 확인한 뒤에만 종료합니다.
- **비밀을 로그에 남기지 마세요.** 요청·응답·에러 문자열은 기존 redaction 경로를
  통과시킵니다.
- **대시보드 UI는 `dashboard/`에서 고치세요.** `routeDashboard.py`는 자산을 읽어 조립할 뿐이므로,
  HTML/CSS/JS를 파이썬 문자열로 되돌려 넣지 마세요. UI를 바꾸면 `tests/test_dashboard_assets.py`,
  `test_route_dashboard`, `dashboard_dom.test.mjs`를 함께 돌립니다.
- **로그·산출물을 커밋하지 마세요.** `*.log`, `.*-test-output.txt`, `.usage-stats/`,
  `.analysis/`는 무시 대상입니다.
- **반복되는 리뷰 지적을 국소 패치로 덮지 마세요.** 같은 지적이 두 번 나오면 설계
  문제일 가능성이 큽니다.

## 검증

명령과 표면별 필수 검사는 [CONTRIBUTING.md의 검증 계약](CONTRIBUTING.md#검증-계약)을
그대로 따릅니다. CI(`.github/workflows/ci.yml`)는 정적 검사, Python 전체 스위트, Node
전체 스위트를 실행하고 마지막에 `CI required` 한 개로 집계합니다.
