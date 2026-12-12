# 외부 저장소 7곳 소스 분석과 이 저장소에 반영한 것

목표는 **능동형 AI Agent**입니다. 그러려면 세션에 무엇을 줄 수 있는지(커넥터·스킬·도구)를
열거할 수 있어야 하고, 사람이 없을 때 무엇이 실행됐는지 증명할 수 있어야 합니다. 이 문서는
지정된 7개 저장소를 그 기준으로 읽고, **무엇을 가져왔고 무엇을 가져오지 않았는지**를 근거와
함께 남깁니다.

## 1. 방법과 한계

- 각 저장소를 `%TEMP%\repo-eval\`에 클론해 구조·진입점·핵심 모듈을 직접 읽었습니다
  (n8n은 `packages/{cli,core,workflow}`만 sparse checkout).
- `path:line` 근거는 실제로 열어 확인한 줄입니다. 인용한 주장은 별도 검증 단계에서 다시
  대조했고, 틀린 앵커는 고쳤습니다. 아래 표의 "확인 깊이"가 저장소마다 다른 이유입니다.
- 라이선스는 확인했지만 코드를 복사하지 않았습니다. 옮긴 것은 **규칙과 실패 처리**이고,
  구현은 이 저장소의 표준 라이브러리·`unittest` 제약에 맞춰 새로 썼습니다.

| 저장소 | 정체 | 이 저장소와의 관계 | 확인 깊이 | 판정 |
| --- | --- | --- | --- | --- |
| `openclaude` (Twigpine) | TypeScript/Bun 에이전트 런타임 | 스킬 로딩 규칙이 직접 해당 | 핵심 모듈 정독 | **적용** |
| `skill-myway` | `SKILL.md` 팩과 검증 도구 | 스킬 형식·검증 규율 | 주장별 검증 완료 | **적용** |
| `AI-Harness` | 에이전트 검증 하네스 + `toolbroker` | 실행 원장·승인·감사 | 주장별 검증 완료 | **적용**(원장·승인) |
| `open-webui` | FastAPI 기반 채팅 서비스 | 자동화(트리거) 데이터 모델 | 진입점·모델 확인 | **적용**(트리거) |
| `n8n` | 워크플로 자동화 엔진 | webhook·사람 대기(HITL) 의미론 | 디렉터리·파일 단위 확인 | **부분 적용**(webhook) |
| `claude-code-local` | MLX 로컬 추론 서버 + 실행 키트 | 겹치지 않음(모델 서버 계층) | 진입점·크기 확인 | 참고만 |
| `dsh-tui` | DSH용 터미널 UI 번들 | 겹치지 않음(렌더링 계층) | 구조 확인 | 참고만 |

## 2. 저장소별 판단

### 2.1 `openclaude` — 스킬 로딩 규칙을 그대로 배울 수 있는 유일한 곳

`src/skills/loadSkillsDir.ts`(1,232줄)가 사실상 이 생태계의 스킬 로딩 명세입니다.

- 검색 경로와 우선순위: `getSkillsPath`(87), `getProjectSkillsPaths`(105). **깊은 경로가
  이기고**, 같은 깊이면 `.openclaude`가 `.claude`보다 앞섭니다(`compareSkillDirPrecedence`, 115-121).
- **프로그레시브 디스클로저**: 컨텍스트에는 `name`·`description`·`when_to_use`만 올리고 본문은
  호출 시점에 읽습니다(`estimateSkillFrontmatterTokens`, 127-132).
- 머리말 필드 집합: `allowed-tools`, `paths`(조건부 활성화), `argument-hint`, `model`,
  `disable-model-invocation`, `context: fork`, `agent`, `hooks`, `shell`(230-310).
- `paths` 머리말이 있는 스킬은 세션이 그 경로를 건드릴 때만 활성화됩니다
  (`activateConditionalSkillsForPaths`, 1262).

**가져온 것**: 경로 순서와 가려짐(shadowed) 판정, 색인/본문 분리, 머리말 필드 이름과 의미.
이번 라운드의 `skillRegistry.py`가 이 세 가지를 그대로 따릅니다. 스킬 1개를 세션에 넣는
비용을 `tokens`(약 4자/토큰)로 미리 보여주는 것도 같은 아이디어입니다.

**가져오지 않은 것**: 조건부 `paths` 활성화(세션 프롬프트에 이미 색인을 넣으므로 이득이 작고,
경로 감시 스레드가 필요합니다), `context: fork`·`hooks` 같은 실행 의미론(이 저장소는 세션을
대신 실행하지 않습니다).

참고로 `src/proactive/index.ts`(65줄)는 "능동"이라는 이름과 달리 **상태 플래그와 리스너**
뿐입니다(`activateProactive`/`pauseProactive`/`setContextBlocked`). 스케줄러는 없습니다. 이름에
끌려 기능이 있다고 가정하면 안 된다는 사례로 남깁니다.

#### 2.1.1 프록시 선로 관점의 재분석 (2026-12, `bd27cfb` 기준, shallow)

2.1절은 스킬 로딩만 다뤘습니다. 이번에는 "Local·OpenRouter·CLI로 Claude Code를 쓸 때 성능·지능·호환"
관점에서 `runtimeMetadata.ts`, `autoCompact.ts`, `reactiveCompact.ts`, `withRetry.ts`,
`smartModelRouting.ts`, `xmlToolCallParsing.ts`, `doomLoop.ts`, `thinkTagSanitizer.ts`,
`promptCacheBreakDetection.ts`를 전체 정독했습니다. `compact.ts`, `utils/context.ts`,
`openaiContextWindows.ts`, `rawToolCallParsing.ts`, `streamConversion.ts`는 미열람입니다.
openclaude는 루프를 직접 소유하므로 **동작은 참고용**이고, 이 프록시에서 구현 가능한 것은 선로 위의 일뿐입니다.

| openclaude의 것 | 판정 | 반영 |
| --- | --- | --- |
| 컨텍스트 초과 분류(`openaiErrorClassification.ts`) | 가져옴 | `contextOverflowOf`: Anthropic 표준 문구로 번역, 5xx/422 포함, 재시도·회로 제외 |
| `<tool_call>`·`<function=>` 텍스트 호출(`xmlToolCallParsing.ts`) | 감지만 | 1회 재생성 후 422. 텍스트를 도구 호출로 바꾸지 않음(거절 우선) |
| 선행 think 처리(`thinkTagSanitizer.ts`) | 감지에만 | 닫힌 선두 블록만 떼고 판단. 본문 제거는 응답 변형이라 하지 않음 |
| 반복 호출 `doomLoop.ts` | 신호만 | 결과까지 같을 때만 계수(openclaude에 없는 폴링 오탐 방어). 차단은 입력 변형이라 하지 않음 |
| 스트리밍(`streamingOptimizer.ts`) | 가져옴 | `-Stream`을 Local 전용·호환 세션까지 확장 |
| 한도 소진 문구의 즉시 종결(`withRetry.ts`) | 가져옴 | OpenRouter 429·403·400 본문의 분명한 잔액 소진 문구만 402처럼 처리(재시도·대기 없음). 인증 문구가 우선이고 "quota exhausted"처럼 분당 한도일 수 있는 표현은 재시도 유지 |
| 프롬프트 캐시 깨짐 원인 분류(`promptCacheBreakDetection.ts`) | 관측만 | `laneObserver.mjs`: 세션 ID와 시스템 프롬프트 앞 두 블록의 해시로 대화 줄을 나눠 `cache_break`(원인 분류)와 `context_regression`(절단 의심)을 센다. 서브에이전트 분리와 `context_regression`의 오탐 여부는 실서버로 미확인 |
| 난이도별 모델 라우팅(`smartModelRouting.ts`) | **측정만 가능** | 전환은 "자동 전환 없음"과 충돌. 판정 키워드가 영어 전용이라 한국어 사용에 부적합 |
| 컨텍스트 창 선언·한도 표(`runtimeMetadata.ts`) | 가져옴(범위 한정) | `local.context_window` → `CLAUDE_CODE_AUTO_COMPACT_WINDOW`. 2.1.341 실측: 80000은 반영, 70000은 무시(75000 부근은 미측정). `local_cli_command`가 만든 실제 명령으로도 120000에서 압축 확인 |
| max_tokens 자동 축소(402·overflow), 529 후 fallback 모델, 무인 무한 재시도, `model_context_window_exceeded` 합성 | **채택 안 함** | 출력 예산 불변, 자동 전환 없음, 재시도 예산, 응답 조작 금지와 충돌 |

참고: 이 스냅샷의 `reactiveCompact.ts`는 스텁이라 openclaude로는 "prompt is too long"의 압축 반응을 알 수 없습니다. Claude Code 2.1.341은 직접 실측했습니다. 표준 형식의 초과 오류를 받으면 대화를 줄여 스스로 재시도하고 세션이 이어지며, 이전 형식(`api_error`)에서는 같은 요청을 반복하다 오류로 끝났습니다.

### 2.2 `skill-myway` — 검증 규율을 가져왔다

- `scripts/validate_repo.py:485` `check_skills`: 이름이 디렉터리와 같아야 하고(501),
  `[a-z0-9-]{1,64}`(503), 설명 1,024자 상한(21, 517), **긍정 트리거 문구 정규식**(519).
  본문이 언급한 `references/…`·`scripts/…` 파일이 실제로 있는지도 확인합니다(523-531).
- `scripts/simulate_eval.py:177` `route_checks`: 스킬 설명끼리 문자 트라이그램 Dice 유사도로
  **중복 후보를 걸러냅니다**(0.75 차단, 0.5 경고, 186-189).
- `scripts/activation_check.py:200` `classify_activation`: 실제 로딩 여부를 **이벤트 로그로만**
  판정하고 모델 자기보고를 증거로 쓰지 않습니다.
- `scripts/windows_job.py:31`·`:43`: stdin 한 바이트를 게이트로 삼아 **Job Object에 넣은 뒤에**
  자식이 exec 되게 합니다(`KILL_ON_JOB_CLOSE` 75, `AssignProcessToJobObject` 83).
- `scripts/install_skills.py:26`·`:55`: 옆 디렉터리에 스테이징 → 배타적 rename → 이전 트리를
  백업으로 옮기고 실패하면 복구합니다.

**가져온 것**: "스캔해서 검증한다"는 태도. 설명이 비었거나 이름이 규칙에 맞지 않으면(참조
파일 존재 검사는 아직 없음) **그 항목만** 오류로 남기고 나머지는 계속 보여줍니다(`discover`). 트리거 문구
요구는 완화했습니다(설명이 없으면 본문 첫 문단으로 대체, 오류 코드로 노출).
`install_skills`의 원자성 아이디어는 이번에 `manifestStore.py`로 두 레지스트리가 공유하는
쓰기 경로에 반영했습니다(고유 임시 이름 → replace 재시도).

**가져오지 않은 것**: 12개 도메인 스킬 본문(Office 의존성 `openpyxl`·`python-pptx`·`docx`가
필요해 "표준 라이브러리만" 제약을 깹니다), LLM 평가 하네스(실제 유료 CLI 실행이 전제),
3개 호스트용 매니페스트 버전 동기화.

### 2.3 `AI-Harness` — 다음 단계의 안전 코어

`toolbroker/`만 제품 코드이고 나머지는 문서·CLI 게이트입니다. 그 `toolbroker`가 정확히
**능동형 에이전트에 빠진 조각**입니다.

- `toolbroker/broker.py:189` `execute`: 승인 검증 → `BEGIN IMMEDIATE` → 이미 완료면 재생 →
  전송 **전에** `IN_FLIGHT` 기록 → 응답을 확정할 수 없으면 durable `UNKNOWN`(252-260).
- `broker.py:350` `reconcile(operator=…)`: 사람이 이름을 남겨야만 확정되고 **재전송하지 않습니다**.
- `toolbroker/server.py:19`·`:165`: 동시 처리 상한과 503 백프레셔, 상수 시간 토큰 비교,
  요청 본문을 로그에 남기지 않음.
- `.claude/workflows/phase-gate.js:183` 락 디렉터리(`owner.json`), `:762` 해시 체인 검증,
  `scripts/task-graph.js:13` 준비 상태 계산(EXTERNAL 효과는 조정 전 차단, 145).
- `scripts/skill-audit.js:19` `REJECT`: 프롬프트 인젝션 문구·`curl | sh`·숨은 제어문자·인라인
  자격증명 패턴.

**가져온 것(이번)**: 스킬을 프롬프트에 넣기 **전에** 거부 기준이 필요하다는 원칙. 3.2절의
최소선(제어 문자 거부, UTF-8 강제, 크기 상한, `disable-model-invocation` 존중, 이름으로만
본문 접근)에 3.7절의 패턴 목록 감사를 더했습니다. 감사는 거부가 아니라 **프롬프트에서의
제외**입니다 — 걸린 스킬도 설치·열람은 그대로이고, 세션 블록에만 들어가지 않습니다.

**다음 단계**: 트리거 실행 원장. 근거는 위 `broker.py:189`·`:350`입니다. 스케줄은 60줄이면
되지만, **사람이 없을 때 부작용이 중복·유실되지 않는다**는 보장이 없으면 예약 실행을 켤 수
없습니다.

**가져오지 않은 것**: Ed25519 증명 서명(로컬 단일 사용자에겐 HMAC 비밀 파일로 충분), bash 훅
가드(Claude Code 세션에서만 동작해 CLI 백엔드·프록시 트래픽을 못 막습니다), `npx`로 받아
실행하는 MCP 예제(네트워크·서드파티 실행).

### 2.4 `open-webui` — 트리거 데이터 모델의 참조

`backend/open_webui/models/automations.py`(609줄)가 자동화 스키마입니다.

- `Automation` 테이블: `data`에 `{triggers, action}`, 실행 사이 상태 `state`,
  `last_run_at`·`next_run_at`·`expires_at`, `ix_automation_next_run` 인덱스(30-51).
- `backend/open_webui/tools/builtin.py`는 "네이티브 함수 호출이 켜지면 자동 제공되는 도구"로,
  FastAPI·SQLAlchemy에 강하게 결합돼 있습니다.

**가져올 것(다음)**: `next_run_at` 인덱스 + `expires_at` + `state` 3종 세트. 이 저장소의
사용량 원장(`usage_ledger.py`)이 이미 SQLite를 쓰므로 같은 방식으로 옮길 수 있습니다.

**가져오지 않은 것**: 도구 런타임 자체. 채팅 서버의 도구는 세션 CLI의 도구와 다른 문제이고,
이 저장소는 이미 MCP로 도구를 받습니다.

### 2.5 `n8n` — webhook과 사람 대기

`packages/cli/src/webhooks/`에 `engine-v2-webhooks.ts`, `hitl-interaction-webhooks.ts`,
`waiting-webhooks.ts`, `streaming-webhook-response-*.ts`가 있습니다. 트리거를 **이벤트 수신**과
**사람이 응답할 때까지 대기**로 나눠 구현한 구조입니다.

**가져올 것(다음)**: "대기"를 1급 상태로 두는 것. 예약 실행이 승인 대기 중이면 그 사실이
대시보드에 남아야 하고, 타임아웃되면 조용히 사라지지 않고 실패로 기록돼야 합니다.

**가져오지 않은 것**: 워크플로 DSL·노드 생태계. 이 저장소에는 그 실행기가 없고, 필요하지도
않습니다.

### 2.6 `claude-code-local` — 계층이 다르다

`proxy/server.py`(2,492줄)는 Apple Silicon MLX에서 **Anthropic Messages API를 흉내내는 단일
파일 서버**입니다(도구 호출 형식 변환 포함, 파일 머리말 2-16). `smart-router/router.py`(255줄),
`agent/agent.py`(956줄), `install.ps1`/`install.sh`, `launchers/`, `portable/`가 함께 옵니다.
README의 "keep going"은 사용 한도에 걸렸을 때 로컬 모델로 이어가는 사용법입니다.

**가져오지 않은 것**: 이 저장소의 프록시는 이미 로컬 LLM·OpenRouter·CLI 백엔드를 라우팅하므로
모델 서버를 새로 품을 이유가 없습니다. MLX는 Windows에서 동작하지 않습니다.

**배운 것**: "한 파일 서버 + 얇은 실행 키트"라는 배포 형태는 이 저장소의 `openrouterAdvisor.py`
+ `claudeRouteProxy.mjs` 구조와 같습니다. 즉 이 부분은 이미 같은 해법을 쓰고 있습니다.

### 2.7 `dsh-tui` — 겹치지 않는다

`src/`는 `tui/`·`render.ts`·`markdown.ts`·`promptHistory.ts`·`sanitize.ts`·`sessionId.ts`·
`startup.ts`·`updateCheck.ts`로 구성된 **DSH 프로필용 번들**입니다(`cordis.patch.yml`,
`presets/`). 터미널 렌더링·입력 기록이 관심사이고, 커넥터·스킬·트리거 계층은 없습니다.

**가져오지 않은 것**: 전부. 다만 `sanitize.ts`가 있는 위치(렌더 경계에서 이스케이프)는
대시보드가 스킬 본문을 `textContent`로만 넣는 이유와 같은 원칙입니다.

## 3. 이번에 구현한 것

### 3.1 MCP 커넥터 (PR #24)

`mcpRegistry.py`(신규) + 대시보드 `/connectors` + `-LocalMode` 세션 전달(기본 꺼짐).
근거는 2.3절의 "도구는 열거 가능해야 한다"와, 이 저장소가 모든 세션에
`--mcp-config {"mcpServers":{}}`를 넘겨 **설치한 커넥터가 보이지 않던** 상태였기 때문입니다.

### 3.2 스킬 (PR #25)

`skillRegistry.py`(신규) + `manifestStore.py`(레지스트리 공용 JSON 쓰기·잠금) +
대시보드 `/skills` + `-LocalMode` 세션 색인 전달(기본 꺼짐, 상한 있음).

- 검색 경로·우선순위·가려짐: 2.1절 규칙.
- 색인/본문 분리와 `tokens` 추정: 2.1절 프로그레시브 디스클로저.
- 잘못된 파일은 그 항목만 오류로: 2.2절 검증 규율.
- 프롬프트 삽입 전 최소 방어: 2.3절 감사 원칙의 축소판.

### 3.3 트리거 + 실행 원장 (PR #26)

`triggerRegistry.py` + `runLedger.py` + `scheduler.py` + 대시보드 `/triggers`.

- `next_slot`·`slot_id`: 2.4절 데이터 모델(정의/발화 분리).
- 슬롯 선점·펜스·`UNKNOWN`·사람 확인: 2.3절 `toolbroker`의 원장·승인 개념.
- 놓친 슬롯은 최근 1개만, `UNKNOWN`은 자동 재시도 금지: 2.5절 재시도 의미론의 축소판.

### 3.4 무인 실행 (PR #27)

`autopilot.py` + 대시보드 `/autopilot`. 정책 파일과 환경 변수 **두 문**이 모두 열려야 하고,
예산은 SQLite 행으로 세며, 승인은 1회용·만료입니다. 2.3절의 "실행 전 승인 + 기록"을
대기열 실행에 그대로 적용한 형태입니다.

### 3.5 외부 이벤트 수신 (PR #28)

`webhookRegistry.py` + `POST /hooks/<id>` + 대시보드 `/webhooks`. 2.5절 n8n의 webhook 수신을
HMAC 서명·재생 창·훅별 분당 창으로 축소해 옮겼습니다. 수락된 이벤트는 기존 대기열에
들어가므로 전달·실행 경로가 하나로 유지됩니다.

### 3.6 자동 틱 (PR #29)

`watchdog.py` + `/triggers`의 "자동 틱" 배너. 대시보드가 떠 있는 동안 `--watchdog-seconds`
(기본 60초)마다 `scheduler.tick` → 대기열 → 오토파일럿 `plan`/`run_task`를 돕니다. 3.3~3.5에서
만든 발화·실행 경로를 사람이 버튼을 누르지 않아도 돌게 만드는 마지막 연결입니다.

- 시작 직후 즉시 1회 틱하고 `Event.wait`로 간격을 기다리므로 `stop()`이 즉시 깨어납니다.
- 틱이 예외로 죽어도 스레드는 다음 간격에 계속 돌고, `last_error`에는 코드와 예외 클래스
  이름만 남깁니다(프롬프트·출력·비밀 값 없음).
- 거절은 뒤집지 않습니다. 실행 여부는 여전히 오토파일럿의 두 문·예산·승인이 결정합니다.
- `stop()`이 시간 안에 끝나지 않아도 등록은 해제합니다. 등록을 남기면 이후 `start`가 모두
  `already_failed`로 거절되어 "아무것도 발화하지 않는 대시보드"가 조용히 됩니다.

### 3.7 스킬 인젝션 감사 (PR #30)

`skillRegistry.audit_text()` + `/skills`의 `세션 제외` 배지. 2.3절 `skill-audit.js`의 `REJECT`
목록을 로컬 `SKILL.md`에 필요한 만큼 줄여 옮겼습니다: 지시 무시·역할 교체 문구, `curl | sh`,
`powershell -enc`, 비밀 값 형태, 양방향/폭 0 문자, 제어 문자.

- 거부가 아니라 **제외**입니다. 걸린 스킬은 설치·열람 그대로, 세션 블록에만 들어가지 않고
  `(n skill(s) were withheld …)`로 몇 개가 빠졌는지 알립니다. 조용한 누락이 없습니다.
- 감사는 두 지점입니다. 색인에 실리는 필드(설명·사용 시점·`paths`·`allowed-tools`)는 발견할 때(`index()`에 코드가 실림), 본문은 고정
  본문으로 붙이는 순간(`session_text`).
- 화면에는 코드 이름만 보여줍니다(`SKILL_AUDIT_TEXT`). 본문 보기는 내용을 그대로 보여주되
  감사 결과를 함께 표시합니다 — 감사가 막는 것은 프롬프트로 가는 길 하나입니다.

### 3.8 독립 워치독 프로세스 (PR #31)

`python watchdog.py` / `--once` / `--path`. 3.6절의 루프는 대시보드 스레드라서, 대시보드를
닫아 두는 컴퓨터에서는 예약이 여전히 발화하지 않았습니다. 같은 루프에 콘솔 진입점을 붙여
"시계는 대시보드의 부산물"이 아니라 그 자체로 돌 수 있는 것이 되게 했습니다.

- 출력은 한 줄에 JSON 하나(시작 줄·종료 줄·`--once`의 한 회차). 읽는 쪽은 감독자·작업
  스케줄러이므로 사람용 문장보다 기계가 읽는 형식을 택했습니다.
- 종료 코드가 의미를 나릅니다: 정상 종료 `0`, 시작 실패·깨진 정의·스레드가 스스로 죽음 `1`.
  "끝났다"와 "죽었다"를 로그 문장 파싱 없이 구분해야 감독자가 재시작을 결정할 수 있습니다.
- `--path`는 폴더 하나를 자기완결적으로 만듭니다(정의·대기열·원장·정책). 3.4절의 두 문은
  그대로라서, 독립 프로세스가 무인 실행의 우회로가 되지 않습니다.

### 3.9 webhook 본문 템플릿 (PR #32)

`webhookRegistry.render_template()` + `/webhooks`의 "본문 템플릿" 입력. 3.5절의 수신기는 서명
검증에는 본문을 썼지만 작업 문장에는 쓰지 않았습니다. 같은 훅으로 여러 이벤트가 들어오면
어느 건인지 알 수 없으므로, 2.5절 n8n의 "이벤트 → 작업" 변환을 최소 형태로 옮겼습니다.

- 자리표시자는 스칼라만: `{{body.a.b}}`(숫자 인덱스 포함), `{{hook}}`, `{{trigger}}`,
  `{{received_at}}`. `{{body}}`와 `{{header.*}}`는 **저장 시 거부**합니다. 이 문장은 무인
  실행의 프롬프트가 되므로, 문서를 통째로 넘기는 통로를 만들지 않았습니다.
- 값 200자·렌더 4,000자 상한, 제어 문자 제거, 없는 경로는 빈 문자열. 렌더 결과가 비면
  `task`로 되돌아가 빈 프롬프트가 대기열에 들어가지 않습니다.
- 본문이 JSON이 아니어도 서명 검증은 원문 바이트로 그대로입니다. 템플릿은 인증 이후의
  표현 단계일 뿐입니다.
- HITL은 새로 만들지 않았습니다. 3.4절의 `require_approval`이 이미 이 작업에도 걸리므로,
  외부 이벤트로 프롬프트가 만들어지는 경로에서 무인 실행을 켤 때는 승인을 함께 켜라고
  문서가 안내합니다.

### 3.10 훅별 활성/중지 (PR #33)

3.5절 수신기에는 문서 전체 스위치 하나뿐이라, 훅이 여럿일 때 시끄러운 하나를 끄려면 그 훅을
지우거나 수신기를 통째로 꺼야 했습니다. 2.5절 n8n의 노드별 활성화와 같은 자리를 훅 단위
`enabled`(기본 참, 기존 정의 파일 호환)로 채웠습니다.

- 판정 순서가 계약입니다: 문서 `enabled` → 훅 `enabled`(`webhook_hook_disabled`, 404) →
  본문 상한 → 훅별 분당 윈도 → HMAC → 대기열. 이미 거절하기로 한 요청이 레이트 슬롯을 쓰거나
  서명을 계산하지 않는다는 3.5절 규칙을 훅 수준까지 내렸습니다.
- 끈 훅은 목록에서 사라지지 않습니다. 정의·이력은 남고 수신만 거절되므로, 다시 켜면 그대로
  동작합니다.

### 3.11 스킬 사용 증거 (PR #34)

2.2절 `activation_check`의 질문 — "제공한 스킬 중 무엇이 실제로 읽혔는가" — 에 답합니다.
설치 목록과 세션 색인은 **제공한 것**이고, 사용 여부는 세션이 다음 요청에 실어 보내는 대화
기록에만 남습니다.

- 증거는 두 가지입니다: `Skill` 도구 호출(`via: skill`), 그리고 `Read`의 `file_path`가
  `…/SKILL.md`인 경우(`via: read`, 폴더 이름이 스킬 이름). 그 밖의 도구 호출과 다른 파일은
  증거가 아닙니다.
- 4절에 "스트리밍 경로를 건드리지 않는 설계가 먼저 필요하다"고 적어 두었던 지점의 답이
  이것입니다. 프록시는 라우팅하면서 **이미 파싱한** 요청 본문을 그대로 다시 훑을 뿐이고,
  응답·SSE 경로는 손대지 않습니다. 요청당 8개 이름·4,000블록 상한, 같은 이름은 한 요청에 한
  번, 사용량 이벤트와 같은 큐 규율(상한 있는 메모리 큐 + `setImmediate` + `appendFile`,
  `0600`)을 씁니다.
- 기록은 `.usage-stats/instances/<세션>/skills.jsonl`의 **이름 한 줄**입니다. 경로·프롬프트·
  본문·출력은 넣지 않고, 이름은 slug 규칙을 통과해야 합니다. 이 파일은 세션 뒤에도 남고
  대시보드가 읽으므로, 트랜스크립트가 될 수 있는 것을 남기지 않는 편이 맞습니다.
- 리더(`skillUsage.py`)는 파일을 신뢰하지 않습니다: 스키마·인스턴스·이름·`via`·시각을 검증하고
  30일·인스턴스 32개·파일 512 KiB·이벤트 2만 개·이름 200개 상한 안에서 **설치된 이름만**
  집계합니다.
- `/skills`는 카드마다 "사용 증거: N회 · 호출/읽음 · 마지막 …"을 보여 줍니다. 증거 없음은
  "안 썼다"가 아니라 "아직 관찰되지 않았다"입니다(계측 이전 세션, 마지막 턴에서만 쓴 세션).
  증거가 **다음 요청**에 실린다는 점과 함께 `docs/SKILLS.ko.md`에 적었습니다.

### 3.12 로그온 워치독 작업 (PR #35)

3.6·3.8절의 시계는 대시보드가 열려 있거나 터미널이 살아 있어야 했습니다. `installWatchdogTask.ps1`이
같은 콘솔 루프를 **사용자별** 작업 스케줄러 작업으로 등록해, 둘 다 닫아 둔 PC에서도 슬롯이
깨어나게 합니다.

- `schtasks /Create` 스위치가 아니라 XML로 등록합니다. 스위치의 기본값 세 개가 목적을 조용히
  무너뜨립니다: 실행 제한 `PT72H`(사흘 뒤 정지), 배터리 사용 중 시작 금지·전원 분리 시 중단,
  작업 디렉터리 지정 불가. XML은 `PT0S`·배터리 허용·`WorkingDirectory`를 명시하고, 덕분에
  `cmd.exe /d /s /c "cd /d ..."` 래퍼가 사라졌습니다.
- `LeastPrivilege` + `InteractiveToken`: 관리자 권한·서비스·`SYSTEM` 계정을 쓰지 않습니다.
  없는 작업의 `Uninstall`·`Status`는 오류가 아니라 `State: absent`(종료 코드 0)입니다.
- 프로세스 감시와 재시작은 하지 않습니다(다음 로그온에 다시 시작). 로그도 남기지 않습니다.

## 4. 다음 순서 (구현 예정)

1. **서비스 형태 실행**: 로그오프 상태나 부팅 직후에도 도는 워치독. 3.12절 작업은 로그온한
   세션에만 살고, 자격 증명 관리와 세션 0 동작이라는 결정이 남아 있습니다.
2. **경로 기반 스킬 활성화**: `paths` 필드를 실제 조건부 활성화로([SKILLS 8절](SKILLS.ko.md)).
3. **대기열 항목의 개별 취소·재시도 UI**([TRIGGERS 8절](TRIGGERS.ko.md)).
4. **사용 증거의 즉시성**: 지금은 증거가 다음 요청에 실립니다. 세션 종료 시점을 알아야
   마지막 턴의 사용까지 그 세션에 붙일 수 있습니다.
5. **사용 증거의 단위**: 집계는 이름 단위입니다. 세션·기간별 추이를 보려면 원장처럼 별도
   롤업이 필요합니다.

## 5. 검증

```sh
python -B tests/run_tests.py
node tests/run_node_tests.mjs
python tests/run_feature_soak.py --check
```

표면별 고정 파일: 커넥터 `tests/test_mcp_registry.py`·`test_mcp_dashboard.py`, 스킬
`test_skill_registry.py`·`test_skill_dashboard.py`·`test_skill_usage.py`·`skill_evidence.test.mjs`·
`test_local_config.py::SessionSkillsTest`,
트리거 `test_trigger_schedule.py`·`test_run_ledger.py`·`test_scheduler.py`·`test_trigger_dashboard.py`,
오토파일럿 `test_autopilot.py`·`test_autopilot_dashboard.py`,
웹훅 `test_webhook_registry.py`·`test_webhook_dashboard.py`,
자동 틱 `test_watchdog.py`·`test_watchdog_dashboard.py`,
로그온 작업 `test_launcher_scripts.py`.

## 6. 참고 링크

- [스킬 관점의 후속 저장소 분석](SKILL-SOURCE-SURVEY.ko.md)

- [MCP 커넥터 사용법](MCP-CONNECTORS.ko.md)
- [스킬 형식과 세션 전달](SKILLS.ko.md)
