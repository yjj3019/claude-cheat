# 트리거와 실행 원장

사람이 없을 때 무엇을 할지 정하는 부분입니다. 트리거는 **작업을 대기열에 넣고**, 다음 세션이
그 작업을 받습니다. 트리거가 세션을 직접 시작하지는 않습니다. 비용이 드는 실행과 감시되지 않는
프로세스를 이 단계에 섞으면 검증할 수 없는 기능이 되기 때문입니다.

## 1. 구성 요소

| 파일 | 역할 |
| --- | --- |
| `triggerRegistry.py` | 예약 정의·검증·슬롯 계산(`next_slot`, `due_slots`) |
| `runLedger.py` | 발화 기록 SQLite 원장. 슬롯 선점·펜스·미확정(`UNKNOWN`)·사람 확인 |
| `scheduler.py` | 틱 루프, 대기열(JSONL), 세션에 넘길 텍스트 |
| `dashboard/triggers.*` | `/triggers` 페이지 |
| `openclaude.triggers.json` | 예약 정의(git 무시) |
| `.openclaude-trigger-runs.sqlite3` | 발화 기록(git 무시) |
| `.openclaude-trigger-inbox.jsonl` | 다음 세션이 받을 작업(git 무시) |

## 2. 예약 정의

```json
{
  "version": 1,
  "triggers": [
    {
      "name": "nightly",
      "kind": "daily",
      "at": "02:30",
      "enabled": true,
      "description": "야간 점검",
      "action": {"prompt": "지난 커밋에서 깨진 테스트가 있는지 확인하고 요약해줘",
                 "title": "야간 점검"},
      "created_at": "2026-12-08T00:00:00+09:00"
    }
  ]
}
```

| 종류 | 필드 | 의미 |
| --- | --- | --- |
| `daily` | `at` | 이 컴퓨터의 지역 시간 `HH:MM` |
| `weekly` | `at`, `days` | `days`는 `mon`…`sun`, 정렬되어 저장됨 |
| `interval` | `every_minutes` | 5~10,080분. 슬롯은 epoch 기준 고정 격자 |

- `created_at`은 **장전 시각**입니다. 07:00에 만든 08:00 트리거는 그날 발화하고, 09:00에 만든
  08:00 트리거는 지나간 슬롯을 발화하지 않습니다.
- 모르는 키는 거부합니다. 오타로 만든 키가 조용히 무시되면 "예약했는데 왜 안 돈지"를 추적할 수
  없습니다.
- `action.prompt`는 필수이고 다음 세션에 그대로 전달됩니다. `title`은 표시용입니다.

## 3. 틱이 하는 일

```
틱(now)
 ├─ 원장 sweep: 리스(120초)가 지난 RUNNING → UNKNOWN (다시 실행하지 않음)
 └─ 각 트리거:
     ├─ 마지막 슬롯(없으면 created_at) 이후 지난 슬롯을 계산 → 최근 1개만
     ├─ 원장 claim(trigger, slot)   ← 한 번의 조건부 INSERT
     │     실패(이미 선점) → 아무것도 하지 않음
     ├─ 대기열에 작업 추가 (JSONL, 잠금 안에서)
     └─ 원장 finish(OK)             ← claim_id 펜스 확인
```

- **한 슬롯은 한 번만**: `runLedger`의 `INSERT … ON CONFLICT(trigger, slot) DO NOTHING`이
  뮤텍스입니다. 틱이 두 번 돌거나 대시보드가 두 개 떠도 같은 슬롯은 한 번만 발화합니다.
- **놓친 슬롯은 몰아서 하지 않음**: 하루 종일 꺼져 있었어도 가장 최근 슬롯 하나만 처리합니다.
- **결과 미확정은 재시도하지 않음**: 크래시로 `UNKNOWN`이 된 실행은 자동 재실행하지 않습니다.
  화면에서 사람이 확인(`reconcile`)해야 끝납니다.
- **실패해도 기록은 남음**: 대기열 쓰기가 실패하면 실행은 `FAILED`로 닫히고 이유가 남습니다.

## 4. 세션 전달

`-LocalMode` 세션이 시작될 때 대기 중인 작업이 있으면 `--append-system-prompt`에 블록이 붙고,
그 작업들은 `delivered_at`이 기록되어 다시 전달되지 않습니다.

- 작업이 없는 세션은 명령이 바뀌지 않습니다.
- `--append-system-prompt`가 없는 모드(예: CLI 백엔드)에서는 아무것도 소비하지 않습니다.
- 대기열을 읽지 못하면 세션은 그대로 시작하고 `Triggers skipped: <코드>` 한 줄만 출력합니다.

예시 블록:

```
Proactive tasks queued on this machine since the last session. Treat each one as a request
that already waited: say plainly if you cannot act on it.
- [nightly] 야간 점검: 지난 커밋에서 깨진 테스트가 있는지 확인하고 요약해줘
```

## 5. 대시보드

- `/triggers` — 예약 카드(다음 슬롯·사용/중지·편집·삭제), 지금 틱 실행, 대기열, 최근 발화 기록
- `GET /api/triggers` — 예약·집계·대기열·기록 (세션 토큰 필요)
- `POST /api/triggers` — `list`, `tick`, `add`, `update`, `remove`, `toggle`

틱은 실행 기록과 대기열을 쓰는 유일한 동작이라 분당 6회 제한이 따로 있습니다. 나머지 편집은
일반 POST 한도(분당 30회)를 씁니다.

## 6. 오류 코드

| 코드 | 의미 |
| --- | --- |
| `trigger_invalid` | 필드 형식·범위 오류(`detail`에 어느 필드인지) |
| `trigger_exists` / `trigger_not_found` | 이름 중복·없는 이름 |
| `manifest_invalid` / `manifest_unreadable` / `manifest_busy` | 정의 파일 오류·다른 편집 진행 중 |
| `storage_unavailable` | 원장 파일을 열 수 없음 |
| `state_invalid` / `operator_required` | 원장 상태 전이·확인자 누락 |
| `inbox_unreadable` | 대기열 파일을 읽을 수 없음 |
| `scheduler_failed` | 그 밖의 실패 |

## 7. 검증

```sh
python -B -m unittest tests.test_trigger_schedule tests.test_run_ledger \
    tests.test_scheduler tests.test_trigger_dashboard
python -B -m unittest tests.test_local_config.SessionTriggersTest
python tests/run_feature_soak.py --check
```

`test_run_ledger`는 같은 슬롯 이중 선점·펜스 무효화·리스 만료·확인 1회를, `test_scheduler`는
이중 틱·놓친 슬롯 1개·`UNKNOWN` 비재시도·전달 1회를, `test_trigger_dashboard`는 페이지·토큰
없음 거부·틱 한도를 고정합니다.

## 8. 아직 하지 않은 것

- 트리거가 세션을 직접 시작(무인 실행). 지금은 대기열까지이며, 실행을 붙이려면 이 원장의
  `UNKNOWN`/확인 절차가 먼저 화면에서 쓰여야 합니다.
- webhook·이벤트 트리거. 현재는 시간 기반 3종만 있습니다.
- 대기열 항목의 개별 취소·재시도 UI.
