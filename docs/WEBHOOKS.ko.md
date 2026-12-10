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
      "require_timestamp": true,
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
| `require_timestamp` | (선택) `true`면 타임스탬프 필수 + 서명이 `"<t>.<본문>"`을 덮고 같은 서명은 허용 창 안에서 한 번만 받습니다(재전송 보호). **키가 없는 저장된 훅은 `false`(레거시)로 읽고, 대시보드/`add`로 새로 만드는 훅은 기본 `true`입니다** |

- 문서는 최대 32개 훅, 256 KiB까지입니다.
- 모르는 키는 거부합니다. 오타로 `enabled`를 잘못 적으면 조용히 꺼진 채로 남기 때문입니다.
- 최상위 `enabled`는 문서 전체 스위치입니다. **꺼져 있으면 서명 검증 전에** 거절하므로,
  꺼진 수신기는 HMAC 연산조차 하지 않습니다.
- 훅의 `enabled`는 그 훅만 끄는 스위치입니다. 꺼진 훅의 요청은 **본문 상한·레이트 창·HMAC
  검증 전에** `webhook_hook_disabled`로 거절됩니다. 창을 소모하지 않으므로 다시 켠 직후의
  정상 요청이 이전 거절 때문에 한도에 막히지 않습니다. 키가 없는 예전 정의는 켜진 것으로
  읽습니다.

### 2.0 재전송 보호(`require_timestamp`)

예전 계약은 HMAC이 본문만 덮고 타임스탬프는 선택이자 서명 밖이었습니다. 그래서 가로챈
요청은 30일 뒤에 타임스탬프 없이 보내거나 현재 시각을 붙여 보내도 통과했습니다.
`require_timestamp: true`인 훅은 다음을 요구합니다.

- `t=<유닉스 초>`(또는 `x-openclaude-timestamp`)가 **반드시** 있어야 합니다.
- 서명은 `HMAC-SHA256(secret, "<t>.<본문>")`입니다. `<t>`는 보낸 헤더의 문자열 그대로입니다.
  본문만 서명한 값은 타임스탬프가 있어도 거절됩니다(그것이 구멍이었습니다).
- `t`는 현재 시각과 ±300초 안이어야 하고, **같은 서명은 그 창 안에서 한 번만** 받습니다.
  두 번째부터는 `webhook_replayed`로 거절하며, 재전송은 훅의 분당 슬롯을 쓰지 않습니다.
- 받은 서명의 앞 16 hex만 훅별로 상태 파일에 60초 구간 단위로 보관하고, 창이 지나면
  지웁니다. 훅당 최대 64개이고, 가득 차면 오래된 것을 잊지 않고 새 요청을 `webhook_rate_limited`로
  거절합니다(상태 파일 128 KiB 상한 안에서 훅 32개가 모두 가득 차도 약 115 KiB). 결과적으로
  재전송 보호를 켠 훅의 지속 처리량은 약 5분에 64건(분당 약 12건)이 상한입니다. 이보다 많이
  받아야 하는 훅은 분당 한도를 올려도 이 상한이 먼저 걸립니다.

GitHub의 `x-hub-signature-256`처럼 **본문만 서명하고 시각을 못 보내는** 발신자는 이 옵션을
끈(`false`) 훅에만 쓸 수 있고, 그 훅은 재전송 보호가 없습니다. 대시보드는 이런 훅(키 없는
예전 훅 포함)을 **재전송 보호 꺼짐**으로 표시합니다. 켜는 순간 기존 발신자가 깨지므로 자동으로
바꾸지 않습니다.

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
- 본문에서 뽑은 값은 `«…»`로 감쌉니다(`이슈 «Loop hangs» …`). 외부 발신자가 보낸 **데이터이며
  지시가 아니라는** 표시이고, 값 안의 `«` `»`는 제거해 값이 구분자를 닫지 못합니다. `{{hook}}`
  `{{trigger}}` `{{received_at}}`은 우리 값이라 감싸지 않습니다.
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
x-openclaude-signature: t=1765234800,sha256=<hex>

{"event":"ci","status":"failed"}
```

- 서명은 **원문 바이트**에 대한 HMAC-SHA256입니다. JSON을 다시 직렬화한 값이 아니라 받은
  그대로를 서명하므로, 보내는 쪽과 받는 쪽의 공백·키 순서가 달라도 검증됩니다.
  재전송 보호가 켜진 훅(`require_timestamp: true`, 새 훅의 기본값)은 `"<t>.<원문 바이트>"`를
  서명합니다(2.0절). 아래 예제는 이 방식이며, 레거시 훅은 `<t>.` 없이 본문만 서명합니다.
- 헤더는 `x-openclaude-signature`를 우선하고, `x-hub-signature-256`·`x-webhook-signature`도
  받습니다.
- 서명 형식은 세 가지를 받습니다: `<hex>`, `sha256=<hex>`, `t=<unix>,sha256=<hex>`.
- `t=`(또는 `x-openclaude-timestamp`)가 있으면 현재 시각과 **±300초** 안이어야 합니다.
  재전송 보호 훅은 `t`가 필수이고 서명이 시각을 덮습니다. 레거시 훅은 `t`가 없으면 창을
  적용하지 않고, 있어도 서명 밖의 값이라 재생을 막지 못합니다.
- 본문 상한은 64 KiB입니다. 선언된 길이가 넘으면 **읽지 않고** 413으로 거절합니다.

PowerShell로 보내는 예:

```powershell
$body = '{"event":"ci","status":"failed"}'
$secret = '여기에-16자-이상-비밀-값'
$t = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
$hmac = [System.Security.Cryptography.HMACSHA256]::new([Text.Encoding]::UTF8.GetBytes($secret))
$hex = -join ($hmac.ComputeHash([Text.Encoding]::UTF8.GetBytes("$t.$body")) | ForEach-Object { $_.ToString('x2') })
Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:<포트>/hooks/ci-failure' `
  -ContentType 'application/json' -Body $body -Headers @{ 'x-openclaude-signature' = "t=$t,sha256=$hex" }
```

## 4. 응답

| 상태 | 코드 | 의미 |
| --- | --- | --- |
| 202 | `accepted` | 대기열에 넣었고 `task_id`를 돌려줍니다 |
| 401 | `webhook_unauthorized` | 없는 훅 · 중지된 훅 · 서명 없음/불일치 · 시각 범위 밖 · 이미 받은 서명 · 서명 형식 오류. **밖에서는 모두 같은 응답**이라 어떤 훅 id가 있는지 알 수 없습니다 |
| 404 | `webhook_disabled` / `manifest_missing` | 수신기 전체가 꺼짐·정의 파일 없음(훅과 무관한 상태) |
| 413 | `webhook_too_large` | 본문 64 KiB 초과 |
| 429 | `webhook_rate_limited` | 훅별 분당 창 초과, 또는 클라이언트 분당 60회 초과 |
| 503 | `manifest_invalid` / `storage_unavailable` | 정의 파일 오류·상태 파일 쓰기 실패 |

- 정확한 사유(`webhook_stale`, `webhook_replayed`, `webhook_hook_disabled`, `webhook_unknown_hook` 등)는
  HTTP 응답이 아니라 대시보드 카운터(`last_refused_code`)에만 남습니다. 429는 서명이 맞은
  뒤에만 나옵니다.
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
   유지됩니다. **서명 검증이 통과한 요청만** 이 창을 소비합니다.

- 한도에 걸린 요청은 **창에 기록되지 않습니다.** 그래서 폭주가 스스로 잠금 시간을 늘리지
  못합니다.
- 서명이 틀린 요청은 창을 소비하지 않습니다. 예전에는 창을 먼저 소비해서, 훅 id만 아는
  비인증 요청이 틀린 서명으로 창을 채워 정당한 발신자를 `webhook_rate_limited`로 잠글 수
  있었습니다. 대신 비인증 실패는 별도 실패 카운터로만 셉니다. 훅별로 분당 30건까지만 상태
  파일에 기록(fsync)하고, 그 이상은 계속 401을 주되 더 쓰지 않습니다. 서명 계산 횟수는
  클라이언트당 분당 60회 앞단이 묶습니다.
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
  재전송 보호가 켜진 훅은 같은 서명을 두 번 받지 않으므로 재시도마다 새 `t`로 다시 서명해야
  합니다. 레거시 훅은 중복 요청을 구분하지 않습니다).
- TLS. loopback 전용이라 평문 HTTP만 받습니다.
