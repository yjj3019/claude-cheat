# 오토파일럿: 사람 없이 실행하기

트리거(`docs/TRIGGERS.ko.md`)는 작업을 대기열에 넣기만 하고, 실행은 늘 사람이 세션을 열어야
시작됩니다. 오토파일럿은 그 마지막 한 칸입니다. 대기열의 작업을 **사람 없이** 실행하되, "실수로
돈이 나가지 않는 것"을 기능보다 먼저 만족하도록 설계했습니다.

핵심은 **문 두 개**입니다. 정책 파일이 켜져 있고 예산 안이며 **그리고** 환경 변수가 무장되어
있어야 실행됩니다. 어느 하나만으로는 아무것도 시작되지 않습니다.

## 1. 구성 요소

| 파일 | 역할 |
| --- | --- |
| `autopilot.py` | 정책 검증·예산 예약·승인 게이트·실행기·결과 기록 |
| `scheduler.py` | 실행 대상이 되는 대기열(JSONL) |
| `runLedger.py` | 같은 SQLite 파일의 발화 기록. `UNKNOWN` 어휘와 확인 절차를 공유 |
| `dashboard/autopilot.*` | `/autopilot` 페이지 |
| `openclaude.autopilot.json` | 정책(git 무시) |
| `.openclaude-autopilot-approvals.json` | 승인 목록(git 무시) |

오토파일럿은 원장 데이터베이스에 자기 테이블(`autopilot_runs`)만 추가합니다. `runLedger`의
`runs` 테이블과 `PRAGMA user_version`은 건드리지 않으므로, 두 모듈이 같은 파일을 써도 서로의
스키마를 깨지 않습니다.

## 2. 정책 파일

```json
{
  "version": 1,
  "enabled": true,
  "max_runs_per_day": 3,
  "min_minutes_between_runs": 60,
  "max_tasks_per_tick": 1,
  "timeout_seconds": 600,
  "max_output_chars": 20000,
  "allowed_triggers": ["nightly"],
  "require_approval": true
}
```

| 키 | 범위 | 기본값 | 의미 |
| --- | --- | --- | --- |
| `enabled` | bool | `false` | 정책 스위치. 파일이 없으면 `false`와 같음 |
| `max_runs_per_day` | 0~50 | 0 | 지역 날짜 기준 하루 실행 상한 |
| `min_minutes_between_runs` | 0~1440 | 60 | 가장 최근 수락된 실행과의 최소 간격(분) |
| `max_tasks_per_tick` | 1~5 | 1 | 한 번의 계획에서 수락할 최대 작업 수 |
| `timeout_seconds` | 30~3600 | 600 | 실행기 제한 시간 |
| `max_output_chars` | 1000~200000 | 20000 | 돌려줄 출력 상한(초과분은 잘림) |
| `allowed_triggers` | 문자열 목록 | `[]` | 비어 있으면 전부 허용 |
| `require_approval` | bool | `true` | 작업별 사람 승인 필요 여부 |

- 모르는 키는 **거부**합니다. 오타로 만든 키가 조용히 무시되면 "3회로 걸어 뒀는데 왜 30회
  돌았는지"를 추적할 수 없습니다.
- 모든 상한은 범위로 검증합니다. 정책을 고쳐 상한을 넓히는 것 말고는 우회로가 없습니다.
- 정책과 승인 파일은 `manifestStore`를 거쳐 읽고 씁니다. 원자적 교체와 프로세스 간 잠금을
  그대로 물려받습니다.

## 3. 문 두 개

```
정책 enabled?          아니면 autopilot_disabled
OPENCLAUDE_AUTOPILOT=1? 아니면 autopilot_not_armed
허용된 트리거?          아니면 autopilot_trigger_not_allowed
오늘 예산 남음?         아니면 autopilot_budget_exhausted
최소 간격 지남?         아니면 autopilot_too_soon
승인 있음?             아니면 autopilot_approval_required / _stale
```

- 환경 변수는 정확히 문자열 `"1"`일 때만 무장으로 봅니다. `true`, `yes`, 빈 값은 무장이
  아닙니다.
- 게이트 순서는 "사람에게 물을 수 있는 것"을 마지막에 둡니다. 예산으로 못 도는 실행을 승인
  받으려고 사람을 부르지 않습니다.

## 4. 예산은 기억을 믿지 않습니다

수락된 실행은 메모리가 아니라 SQLite 행으로 세므로, 크래시가 실행 횟수를 환불하지 않습니다.
한 번의 실행은 `BEGIN IMMEDIATE` 트랜잭션 하나에서 예약되고, 그 삽입은 `(날짜, 순번)` 고유
인덱스도 만족해야 합니다. 두 프로세스가 그날 마지막 한 칸을 동시에 노리면 **실행 하나와 거절
하나**가 나옵니다.

`min_minutes_between_runs`는 가장 최근 수락 시각에서 계산하므로, 짧은 간격으로 몰아 실행하는
것으로 간격 제한을 우회할 수 없습니다.

## 5. 승인은 한 번만, 그리고 만료됩니다

- `approve(task_id, by=...)`는 작업 하나에 대한 1회용 레코드를 남깁니다. 기본 만료는 60분,
  최대 7일입니다.
- 쓴 승인은 지우지 않고 `used_at`을 적습니다. 그래야 재실행 시도가 "승인이 없음"이 아니라
  `autopilot_approval_stale`로 돌아와, 왜 막혔는지가 화면에 남습니다.
- `revoke(task_id)`는 레코드를 지웁니다. 취소한 작업은 다시 `autopilot_approval_required`가
  됩니다.
- 승인은 실행을 **허가**할 뿐, 예산·간격 게이트를 건너뛰게 하지 않습니다.

## 6. 실행기

- 기본 실행기는 `claude -p`를 **인자 목록**으로 띄우고 프롬프트는 표준 입력으로 보냅니다.
  `shell=True`를 쓰지 않으므로 셸 주입 표면이 없고, 명령줄 길이 제한도 받지 않습니다.
- 자식 파이프는 UTF-8로 고정 디코딩합니다(오류 바이트는 대체). 콘솔 코드 페이지가 무엇이든
  요약이 깨지지 않습니다.
- 제한 시간을 넘기면 소유가 확인된 프로세스 트리를 종료합니다(`localProcessTree`).
- 출력은 `max_output_chars`로 잘립니다. 잘렸다는 사실은 결과에 `truncated`로 남습니다.
- 실행기는 주입 가능합니다. 테스트는 가짜 실행기를 넣어 실제 CLI를 절대 띄우지 않습니다.
- `OPENCLAUDE_AUTOPILOT_CLI`로 실행 파일 경로만 바꿀 수 있습니다. 이것은 프로그램 선택이며
  무장과는 무관합니다.

## 7. 결과는 추측하지 않습니다

| 결과 | 의미 |
| --- | --- |
| `OK` | 실행기가 0으로 끝남 |
| `FAILED` | 0이 아닌 종료 코드, 또는 실행기를 띄우지 못함 |
| `UNKNOWN` | 제한 시간 초과 등으로 실제 수행 여부를 알 수 없음 |

`UNKNOWN`은 **자동 재시도하지 않습니다.** 작업은 소비되어 다음 세션이 다시 받지 않고, 다시
돌리려면 사람이 새로 승인해야 합니다. 이것이 프로세스가 죽고 다시 떠도 "한 번만" 규칙을
유지하는 방법입니다.

원장 결과에는 프롬프트나 출력 본문을 넣지 않습니다. 남기는 것은 `task_id`, 트리거, 슬롯,
종료 코드, 출력 길이, 잘림 여부뿐입니다. 프롬프트에는 비밀이 섞일 수 있습니다.

## 8. 오류 코드

| 코드 | 의미 |
| --- | --- |
| `autopilot_disabled` | 정책이 없거나 `enabled`가 아님 |
| `autopilot_not_armed` | `OPENCLAUDE_AUTOPILOT`이 `"1"`이 아님 |
| `autopilot_trigger_not_allowed` | `allowed_triggers`에 없는 트리거 |
| `autopilot_budget_exhausted` | 하루 상한 도달, 또는 한 틱의 작업 수 초과 |
| `autopilot_too_soon` | 최소 간격 미충족 |
| `autopilot_approval_required` | 승인 없음 |
| `autopilot_approval_stale` | 이미 쓴 승인, 또는 만료 |
| `autopilot_timeout` / `autopilot_failed` | 실행 결과(거절이 아니라 결과) |
| `storage_unavailable` | 원장·정책 파일을 열 수 없음 |
| `policy_invalid` / `approval_invalid` / `task_invalid` | 입력이 스키마를 벗어남 |

거절은 **예외가 아니라 반환값**입니다. 호출자는 계속 돌아야 하는 틱 루프이기 때문입니다.
어휘 밖의 사고(저장소 장애, 검증 불가능한 정책)만 `AutopilotError`로 올라옵니다.

## 9. 대시보드와 API

- `/autopilot` — 무장·활성 상태 배너, 오늘 예산 타일, 대기열의 작업별 `계획`(모의 실행)과
  `실행`, 승인 목록과 승인·취소
- `GET /api/autopilot` — 상태·대기열·정책·승인 (세션 토큰 필요)
- `POST /api/autopilot` — `list`, `plan`, `run`, `approve`, `revoke`, `policy`

`실행`은 실제 비용이 나가는 유일한 동작이라 분당 3회 제한이 따로 있습니다. 거절된 실행은
예약을 소비하지 않습니다. `계획`은 실행기를 절대 호출하지 않으므로, 화면에서 먼저 "지금
돌면 허용인가"를 확인할 수 있습니다.

대기열 작업의 프롬프트는 화면에서 잘려서 보입니다. 사적인 내용이 섞일 수 있기 때문입니다.

## 10. 검증

```sh
python -B -m unittest tests.test_autopilot tests.test_autopilot_dashboard
python -B -m unittest tests.test_scheduler tests.test_run_ledger
python tests/run_feature_soak.py --check
```

`test_autopilot`은 문 두 개·일일 상한·최소 간격·승인 단일 사용·`UNKNOWN` 비재시도·출력
잘림·정책 왕복·동시 예약(스레드)을 고정합니다. `test_autopilot_dashboard`는 페이지·토큰 없음
거부·무장 안 됨 거부에서 실행기가 호출되지 않음·분당 실행 한도를 고정합니다.

## 11. 아직 하지 않은 것

- 실행 결과의 대화형 후속 처리. 지금은 결과 요약만 남기고 세션을 이어받지 않습니다.
- 웹훅 본문을 실행 프롬프트로 조립하는 템플릿. 지금은 수신 이벤트를 요약해 대기열에 넣습니다.
- 실행 취소(시작한 실행을 중간에 멈추는 것). 제한 시간 종료만 있습니다.
