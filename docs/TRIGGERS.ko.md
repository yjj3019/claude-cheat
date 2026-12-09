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

### 자동 틱(워치독)

`watchdog.py`는 대시보드가 떠 있는 동안 `--watchdog-seconds`(기본 60초, 15~3600,
`0`이면 끔)마다 위의 틱을 돕니다. 예약이 실제로 발화하려면 이 루프가 돌아야 합니다.

- 시작하자마자 한 번 틱하고, 이후 간격을 지킵니다. 그래서 서버를 다시 띄운 직후 지난
  슬롯이 바로 처리됩니다.
- 한 번의 틱은 `scheduler.tick` → 대기열 → 오토파일럿 `plan`/`run_task` 순서입니다. 실행
  여부는 전적으로 오토파일럿의 두 문·예산·승인이 결정하고, 워치독은 거절을 뒤집지
  않습니다.
- 한 단계가 예외로 죽어도 스레드는 다음 간격에 계속 돕니다. `last_error`에는 코드와 예외
  클래스 이름만 남고 프롬프트·출력·비밀 값은 들어가지 않습니다.
- `stop()`은 대기 중인 간격을 기다리지 않고 즉시 깨어납니다(`Event.wait`). 종료 시
  `serve`의 `finally`가 반드시 부릅니다. `join`이 제한 시간 안에 끝나지 않으면
  `stop_timeout`을 올리지만, 등록은 그대로 해제합니다. 정지 이벤트가 이미 서 있어서
  그 스레드는 다시 틱할 수 없고, 등록을 남기면 이후 모든 `start`가 `already_failed`로
  거절되어 "아무것도 발화하지 않는 대시보드"가 조용히 됩니다.
- 기본값은 실행 경로에 따라 다릅니다. 실행기가 띄우는 `routeDashboard.py`(= `main`)는
  인자가 없어도 60초로 돌고, `serve()`를 직접 부르는 임베딩 호출자(테스트·감독자)는
  기본이 꺼짐(`watchdog_seconds=0`)입니다. 끄려면 `--watchdog-seconds 0`을 줍니다.
- 대시보드의 `/triggers` 화면은 "자동 틱: 60초마다 · 마지막 틱 …"을 보여줍니다. 스케줄이
  도는데도 발화가 없다면 이 배너가 먼저 확인할 지점입니다.
- 대시보드를 열지 않아도 됩니다. `python watchdog.py`가 같은 루프를 콘솔 프로세스로 돌고,
  `--once`는 한 번만 틱하고 끝납니다. 한 줄에 JSON 하나만 출력하므로 작업 스케줄러나
  감독자가 그대로 읽을 수 있습니다.
- 로그온할 때마다 자동으로 띄우려면 [로그온 워치독 작업](WATCHDOG-TASK.ko.md)을 참고하세요.

  ```sh
  python -B watchdog.py                    # 60초마다 틱, Ctrl+C로 종료
  python -B watchdog.py --interval 300     # 5분마다
  python -B watchdog.py --once             # 한 번만 (cron/작업 스케줄러용)
  python -B watchdog.py --path <폴더>/openclaude.triggers.json   # 다른 폴더의 정의를 사용
  ```

  `--path`를 주면 대기열·원장·오토파일럿 정책도 그 폴더에서 찾으므로 폴더 하나가
  자기완결적입니다. 종료 코드는 시작 실패나 스레드가 스스로 죽으면 `1`입니다. 어느 경로든
  실행 여부는 오토파일럿의 두 문·예산·승인이 그대로 결정합니다 — 독립 프로세스가 그 문을
  우회하지 않습니다.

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
python -B -m unittest tests.test_watchdog tests.test_watchdog_dashboard
python -B -m unittest tests.test_local_config.SessionTriggersTest
python tests/run_feature_soak.py --check
```

`test_run_ledger`는 같은 슬롯 이중 선점·펜스 무효화·리스 만료·확인 1회를, `test_scheduler`는
이중 틱·놓친 슬롯 1개·`UNKNOWN` 비재시도·전달 1회를, `test_trigger_dashboard`는 페이지·토큰
없음 거부·틱 한도를 고정합니다.

## 8. 아직 하지 않은 것

- 대기열 항목의 개별 취소·재시도 UI.
- 워치독을 Windows 서비스로 등록하는 옵션(로그오프 상태에서도 실행). 로그온 작업은
  [로그온 워치독 작업](WATCHDOG-TASK.ko.md)으로 등록할 수 있지만, 서비스는 아직 없습니다.
