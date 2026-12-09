# 웹훅: 외부 이벤트로 대기열 깨우기

트리거(`docs/TRIGGERS.ko.md`)는 시간이, 오토파일럿(`docs/AUTOPILOT.ko.md`)은 실행이
주제입니다. 웹훅은 **깨우는 쪽**입니다. CI 실패, 다른 컴퓨터의 스크립트, 외부 서비스의
이벤트가 이 컴퓨터의 대기열에 작업 하나를 넣을 수 있게 합니다. 넣는 순간부터는 기존
경로(대기열 → 세션 전달, 또는 오토파일럿 승인 후 실행)를 그대로 씁니다.

수신기는 **loopback에서만** 듣고, 요청은 **서명(HMAC-SHA256)** 으로 증명해야 합니다. 이
컴퓨터의 다른 프로세스만 접근할 수 있는 주소이지만, 그 프로세스가 무엇이든 될 수 있으므로
비밀 값을 아는 쪽만 작업을 넣을 수 있게 했습니다.

## 1. 구성 요소

| 파일 | 역할 |
| --- | --- |
| `webhookRegistry.py` | 훅 정의·검증, HMAC 검증, 훅별 분당 창, 대기열 투입 |
| `scheduler.py` | 대기열(JSONL). 웹훅은 자기 JSONL을 만들지 않고 같은 대기열에 넣습니다 |
| `dashboard/webhooks.*` | `/webhooks` 페이지 |
| `openclaude.webhooks.json` | 훅 정의(git 무시, 비밀 값 포함) |
| `.openclaude-webhook-state.json` | 누적 카운터와 레이트 창(git 무시) |

## 2. 훅 정의

```json
{
  "version": 1,
  "enabled": true,
  "hooks": [
    {
      "id": "ci-failure",
      "secret": "여기에-16자-이상-비밀-값",
      "trigger": "nightly",
      "task": "CI 실패 원인을 요약하고 수정안을 제안해줘",
      "max_requests_per_minute": 10,
      "enabled": true,
      "created_at": "2026-12-09T08:00:00+09:00"
    }
  ]
}
```

| 필드 | 규칙 |
| --- | --- |
| `id` | 소문자 슬러그, 고유. 수신 주소 `/hooks/<id>`가 됩니다 |
| `secret` | 16자 이상. 저장 후 어떤 경로로도 다시 보여주지 않습니다 |
| `trigger` | 기존 트리거 이름(선택). 대기열 항목의 출처 표시에 쓰입니다 |
| `task` | 대기열에 넣을 작업 문장 |
| `template` | (선택) 본문에서 값을 뽑아 작업 문장을 만드는 템플릿. 비우면 `task`를 그대로 씁니다 |
| `max_requests_per_minute` | 1~120, 기본 10. 훅별 슬라이딩 60초 창 |
| `enabled` | (선택) 훅별 사용 여부, 기본 `true`. `false`면 그 훅의 요청은 본문 상한·레이트 창·HMAC 전에 거절됩니다 |

- 문서는 최대 32개 훅, 256 KiB까지입니다.
- 모르는 키는 거부합니다. 오타로 `enabled`를 잘못 적으면 조용히 꺼진 채로 남기 때문입니다.
- 최상위 `enabled`는 문서 전체 스위치입니다. **꺼져 있으면 서명 검증 전에** 거절하므로,
  꺼진 수신기는 HMAC 연산조차 하지 않습니다.
- 훅의 `enabled`는 그 훅만 끄는 스위치입니다. 꺼진 훅의 요청은 **본문 상한·레이트 창·HMAC
  검증 전에** `webhook_hook_disabled`로 거절됩니다. 창을 소모하지 않으므로 다시 켠 직후의
  정상 요청이 이전 거절 때문에 한도에 막히지 않습니다. 키가 없는 예전 정의는 켜진 것으로
  읽습니다.

### 2.1 본문 템플릿

같은 훅으로 여러 이벤트가 들어오면 고정 문장만으로는 어느 건인지 알 수 없습니다.
`template`은 본문에서 **스칼라 값만** 뽑아 작업 문장을 만듭니다.

```json
{
  "id": "ci-failure",
  "task": "CI 실패 원인을 요약하고 수정안을 제안해줘",
  "template": "이슈 {{body.issue.title}} (#{{body.issue.number}}) 의 CI 실패를 요약해줘 ({{hook}})"
}
```

| 자리표시자 | 값 |
| --- | --- |
| `{{body.a.b}}` | JSON 본문의 점 경로에 있는 **스칼라**(문자열·숫자·불리언). 배열은 숫자 인덱스 |
| `{{hook}}` | 훅 ID |
| `{{trigger}}` | 대상 트리거 이름(없으면 `webhook`) |
| `{{received_at}}` | 수신 시각(로컬 ISO-8601) |

- **본문 전체와 헤더는 넣을 수 없습니다**(`{{body}}`, `{{header.x-event}}`는 저장 시 거부).
  이 문장은 무인 실행의 프롬프트가 되므로, 템플릿은 "문서를 그대로 넘기는 곳"이 아니라
  "이벤트에서 값을 하나 지목하는 곳"입니다.
- 값 하나는 200자, 렌더 결과는 작업 상한(4,000자)으로 잘립니다. 제어 문자는 제거됩니다.
- 없는 경로는 빈 문자열이 됩니다. 렌더 결과가 비면 `task`로 되돌아가므로 빈 프롬프트가
  대기열에 들어가지 않습니다.
- 본문이 JSON이 아니면 `{{body.*}}`는 모두 빈 문자열입니다. 서명 검증은 템플릿과 무관하게
  원문 바이트로 그대로 수행합니다.
- 승인 게이트는 그대로입니다. 오토파일럿 정책의 `require_approval`이 켜져 있으면 이 작업도
  사람이 승인할 때까지 실행되지 않습니다(→ [오토파일럿](AUTOPILOT.ko.md)). 외부 이벤트로
  프롬프트가 만들어지는 경로이므로, 무인 실행을 켤 때는 승인을 함께 켜는 편이 안전합니다.

## 3. 요청 형식

```
POST /hooks/<id>
content-type: application/json
x-openclaude-signature: sha256=<hex>
x-openclaude-timestamp: 1765234800

{"event":"ci","status":"failed"}
```

- 서명은 **원문 바이트**에 대한 HMAC-SHA256입니다. JSON을 다시 직렬화한 값이 아니라 받은
  그대로를 서명하므로, 보내는 쪽과 받는 쪽의 공백·키 순서가 달라도 검증됩니다.
- 헤더는 `x-openclaude-signature`를 우선하고, `x-hub-signature-256`·`x-webhook-signature`도
  받습니다.
- 서명 형식은 세 가지를 받습니다: `<hex>`, `sha256=<hex>`, `t=<unix>,sha256=<hex>`.
- `t=`(또는 `x-openclaude-timestamp`)가 있으면 현재 시각과 **±300초** 안이어야 합니다.
  서명 재생을 막기 위한 창입니다. 없으면 창은 적용되지 않습니다.
- 본문 상한은 64 KiB입니다. 선언된 길이가 넘으면 **읽지 않고** 413으로 거절합니다.

PowerShell로 보내는 예:

```powershell
$body = '{"event":"ci","status":"failed"}'
$secret = '여기에-16자-이상-비밀-값'
$hmac = [System.Security.Cryptography.HMACSHA256]::new([Text.Encoding]::UTF8.GetBytes($secret))
$hex = -join ($hmac.ComputeHash([Text.Encoding]::UTF8.GetBytes($body)) | ForEach-Object { $_.ToString('x2') })
Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:<포트>/hooks/ci-failure' `
  -ContentType 'application/json' -Body $body -Headers @{ 'x-openclaude-signature' = "sha256=$hex" }
```

## 4. 응답

| 상태 | 코드 | 의미 |
| --- | --- | --- |
| 202 | `accepted` | 대기열에 넣었고 `task_id`를 돌려줍니다 |
| 401 | `webhook_unauthorized` | 서명 없음/불일치 |
| 400 | `webhook_stale` | 서명 시각이 ±300초를 벗어남 |
| 400 | `webhook_invalid` | 형식 오류(본문 타입, 서명 형식) |
| 404 | `webhook_disabled` / `webhook_hook_disabled` / `webhook_unknown_hook` / `manifest_missing` | 수신기가 꺼짐·훅이 중지됨·없는 훅·정의 파일 없음 |
| 413 | `webhook_too_large` | 본문 64 KiB 초과 |
| 429 | `webhook_rate_limited` | 훅별 분당 창 초과, 또는 클라이언트 분당 60회 초과 |
| 503 | `manifest_invalid` / `storage_unavailable` | 정의 파일 오류·상태 파일 쓰기 실패 |

- 응답에는 **비밀 값도, 훅 id도, 본문도** 되돌아가지 않습니다. 보낸 쪽이 알아야 하는 것은
  성공 여부와 `task_id`뿐입니다.
- `Origin` 헤더가 있는 요청은 서명이 맞아도 403으로 거절합니다. 웹훅을 보내는 것은
  스크립트이고 브라우저는 항상 이 헤더를 붙이므로, 이 한 줄이 "웹 페이지가 이 컴퓨터의
  수신기를 두드리는" 경로를 닫습니다.

## 5. 레이트리밋

두 겹입니다.

1. **클라이언트당 분당 60회** — HTTP 계층에서 막습니다. 폭주하는 스크립트가 훅별 창까지
   도달하지 못하게 하는 앞단입니다.
2. **훅별 분당 N회** — 슬라이딩 60초 창입니다. 상태 파일에 시각만 저장하고 60초가 지난
   값은 매번 잘라내며, 훅당 최대 120개까지만 보관합니다. 프로세스가 다시 떠도 창이
   유지됩니다.

- 한도에 걸린 요청은 **창에 기록되지 않습니다.** 그래서 폭주가 스스로 잠금 시간을 늘리지
  못합니다.
- 반대로 서명이 틀린 요청은 창에 기록됩니다. 검증 전에 창을 통과해야 하는 순서이기
  때문이며, 이 순서 덕분에 서명 계산 횟수도 한도로 묶입니다.
- 상태 파일이 깨졌으면 빈 상태로 시작합니다. 카운터는 텔레메트리이고, 이미 대기열에 든
  작업을 되돌리지는 않습니다.

## 6. 대시보드와 API

- `/webhooks` — 수신 스위치, 훅 추가, 훅별 카운터·마지막 사용·삭제. 비밀 값은 항상
  `[redacted]`로만 보입니다.
- `GET /api/webhooks` — 리다크션된 목록 (세션 토큰 필요)
- `POST /api/webhooks` — `list`, `add`, `update`, `remove`, `enable`

관리 API는 세션 토큰이 필요하고, 수신 경로(`/hooks/<id>`)는 토큰을 쓰지 않습니다. 두
표면의 인증 방식이 다르다는 점이 이 기능의 핵심입니다.

## 7. 검증

```sh
python -B -m unittest tests.test_webhook_registry tests.test_webhook_dashboard
python -B -m unittest tests.test_scheduler tests.test_trigger_schedule
python tests/run_feature_soak.py --check
```

`test_webhook_registry`는 정의 검증·서명 형식·재생 창·분당 창·비밀 값 비노출·동시 투입을,
`test_webhook_dashboard`는 페이지·토큰 없음 거부·`Origin` 거절·413·429·202와 대기열 투입을
고정합니다.

## 8. 아직 하지 않은 것

- 전달 실패 재시도(수신 측이 503을 받았을 때 보내는 쪽이 다시 시도하는 것은 가능하지만,
  수신기는 중복 요청을 구분하지 않습니다).
- TLS. loopback 전용이라 평문 HTTP만 받습니다.
