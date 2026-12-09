# MCP 커넥터

이 문서는 Claude-Cheat가 로컬 MCP 서버를 어떻게 등록·검사하고 세션에 전달하는지, 그
보안 경계가 어디인지 정리합니다. 구현은 `mcpRegistry.py`, 대시보드 화면은
`dashboard/connectors.html`·`connectors.js`, API는 `routeDashboard.py`의
`GET·POST /api/mcp`입니다.

## 1. 무엇이 바뀌었나

이전에는 세션을 시작할 때마다 빈 MCP 설정을 넘기고 `mcp__*` 도구를 차단했습니다.
기본값은 그대로입니다. 대신 대시보드에 **커넥터** 화면을 추가해, 사용자가 직접 등록한
로컬 서버만 골라 새 로컬 세션에 전달할 수 있게 했습니다.

- 정의 파일: 저장소 폴더의 `openclaude.mcp.json` (git 무시)
- 예제: [`openclaude.mcp.example.json`](../openclaude.mcp.example.json) — 모든 커넥터와
  세션 전달이 **꺼진 상태**로 배포
- 세션 산출물: `.mcp-session.json` (git 무시, 세션 시작 때마다 다시 생성)
- 적용 대상: `-LocalMode`의 격리 Local 실행만. 일반 실행은 원본 Claude Code의 MCP 설정을
  그대로 쓰고, 호환 모드(`-LocalCompat`·`-OpenRouterCompat`)와 CLI 백엔드 경로는 기존
  격리 정책을 유지합니다.

## 2. 사용법

1. 대시보드에서 **커넥터**를 엽니다.
2. 이름·명령·인수·환경 변수를 입력하고 저장합니다. 명령은 절대 경로이거나 `PATH`의
   실행 파일 이름이면 됩니다(`npx` 같은 `.cmd` 래퍼 포함).
3. **도구 보기**로 서버를 실제로 시작해 도구 목록을 확인하고, **도구 호출**로 하나를
   실행해 봅니다. 호출 결과 텍스트는 화면에만 남고 저장하지 않습니다.
4. **새 세션에 커넥터 전달**을 켭니다. 다음 로컬 세션부터 적용됩니다.

`api_key` 같은 값을 정의에 직접 쓰지 말고 `${GITHUB_TOKEN}`처럼 환경 변수 이름으로
적으세요. 값은 대시보드 프로세스의 환경에서 읽어 실행 시점에 채우고, 화면으로는
이름만 돌려보냅니다.

## 3. 구현

### 정의 검증

`version`(1)·`servers`·`apply_to_sessions`만 최상위 키로 허용하고, 모르는 키는
거부합니다(오타를 조용히 무시하지 않기 위해). 각 서버는 다음 규칙을 지킵니다.

| 필드 | 규칙 |
| --- | --- |
| `name` | 소문자로 시작하는 `[a-z0-9_-]{1,32}`, 대소문자 무시 중복 금지 |
| `command` | 1~512자, 제어 문자 금지, 절대 경로 또는 `PATH` 이름 |
| `args` | 최대 64개, 항목 4,096자, 합계 8,192자 |
| `env` | 이름 `[A-Za-z_][A-Za-z0-9_]{0,63}`, 값 8,192자, `${NAME}`은 값 전체일 때만 허용 |
| `enabled` | 불리언, 기본 `true` |
| `description` | 200자 이하 |
| `timeout_s` | 1~120초, 기본 20초 |

`apply_to_sessions`는 기본 `false`이며, 세션 전달을 켠 뒤 서버를 추가·삭제해도 유지됩니다.

### stdio 클라이언트

MCP stdio 전송을 직접 구현했습니다(표준 라이브러리만 사용).

- 줄 단위 JSON-RPC 2.0. `initialize` → `notifications/initialized` → `tools/list`
  (`nextCursor` 최대 5페이지, 도구 500개) → `tools/call`.
- 서버가 보내는 요청에는 `ping`만 응답하고 나머지는 `-32601`로 거절합니다. 응답하지
  않으면 서버가 영원히 기다리기 때문입니다.
- 서버가 보내는 알림은 무시하고, 요청 ID가 다른 응답도 무시합니다.
- 한 줄 1MiB, 결과 텍스트 64KiB, 인수 64KiB로 상한을 둡니다. 초과하면 그 자식만
  중단합니다.
- 자식은 콘솔 창 없이 시작하고, Windows에서는 kill-on-close Job 객체에 넣은 뒤
  시간 초과·종료 시 트리째 정리합니다(`localProcessTree.py` 재사용).
- 대시보드의 검사는 30초 캐시를 쓰고, 동시에 두 개까지만 자식을 띄웁니다.

### 세션 전달

`openrouterAdvisor.apply_session_mcp()`가 `apply_to_sessions`가 켜진 경우에만:

1. 사용 중(`enabled`)인 서버의 명령·인수·환경을 해석해 `.mcp-session.json`을 원자적으로
   씁니다(0600, 임시 이름은 writer마다 고유).
2. `--mcp-config` 값을 그 파일 경로로 바꾸고, `--disallowedTools mcp__*` 한 쌍을 지웁니다.
3. 해석에 실패하면(실행 파일 없음·전달 변수 없음·깨진 정의) 세션은 기존의 MCP 없는
   설정으로 시작하고 `MCP connectors skipped: <코드>` 한 줄만 출력합니다.

정의가 `apply_to_sessions`를 끄면 다음 세션은 다시 빈 MCP 설정으로 시작합니다. 이전
세션이 만든 `.mcp-session.json`은 남을 수 있으므로, 비밀 값을 정의에 직접 쓰지 말고
환경 변수 전달을 쓰는 편이 안전합니다.

## 4. 보안 경계

- **깨끗한 환경**: 자식에게는 `PATH`·`SYSTEMROOT`·`TEMP` 같은 런타임 변수만 상속합니다.
  프록시가 들고 있는 `ANTHROPIC_AUTH_TOKEN`·`OPENROUTER_*`는 전달되지 않습니다. 정의에
  `${이름}`으로 적은 변수만 명시적으로 전달됩니다(없으면 실패, 빈 값으로 대체하지 않음).
- **화면에 값 없음**: 목록 응답은 환경 변수 이름과 인수 개수만 보냅니다. 편집 화면도
  기존 인수·환경 값을 다시 채우지 않으며, 비워 두면 저장된 값을 유지합니다.
- **토큰 필요**: `GET·POST /api/mcp`는 다른 설정 API와 같이 세션 쓰기 토큰을 요구합니다.
  POST는 출처·Host·크기 제한을 그대로 적용하고, 검사(probe)는 분당 6회, 나머지는 분당
  30회로 제한합니다.
- **셸 최소화**: `.cmd`/`.bat` 래퍼는 `cmd.exe /d /s /c`로 실행하되, cmd가 해석하는
  문자(`& | < > ^ %`)가 인수에 있으면 거부합니다.
- **로그**: 서버의 stderr 원문은 응답에 넣지 않습니다. 오류는 고정 코드와 선택적
  상세 필드만 돌려줍니다.
- **한계**: 커넥터는 사용자가 등록한 로컬 프로그램입니다. 그 프로그램의 파일·네트워크
  접근과 부작용은 이 저장소가 통제하지 않습니다. 신뢰할 수 있는 서버만 등록하세요.

## 5. 오류 코드

| 코드 | 의미 |
| --- | --- |
| `manifest_invalid` | 정의 형식 오류. `detail`에 필드 이름(`json`, `name`, `env.K` 등) |
| `manifest_unreadable` / `manifest_too_large` | 파일을 읽을 수 없거나 256KiB 초과 |
| `manifest_busy` | 다른 대시보드가 편집 중(파일 잠금 10초 초과) |
| `server_exists` / `server_not_found` | 이름 중복·대상 없음 |
| `server_disabled` | 중지된 커넥터 호출 시도(검사는 허용) |
| `command_not_found` | 실행 파일을 찾지 못함 |
| `command_quoting_unsupported` | `.cmd` 인수에 cmd 메타 문자가 있음 |
| `env_missing` | `${NAME}`이 대시보드 환경에 없음 |
| `mcp_spawn_failed` / `mcp_exited` | 시작 실패 / 응답 전 종료 |
| `mcp_timeout` | 제한 시간 초과 |
| `mcp_protocol_error` / `mcp_output_too_large` | JSON-RPC 형식 오류 / 상한 초과 |
| `mcp_rpc_error` | 서버가 JSON-RPC 오류 반환 |
| `mcp_tool_not_found` / `mcp_tool_invalid` | 광고되지 않은 도구 / 이름 형식 오류 |
| `mcp_arguments_invalid` / `mcp_arguments_too_large` | 인수가 객체가 아님 / 64KiB 초과 |
| `mcp_busy` | 동시 검사 2개 초과 |
| `no_servers` | 세션 설정을 만들 서버가 없음 |

## 6. 검증

```powershell
python -B -m unittest tests.test_mcp_registry tests.test_mcp_dashboard tests.test_local_config
node --check dashboard/connectors.js
python -B tests/run_feature_soak.py --check
python -B tests/run_feature_soak.py --feature agent-connectors --iterations 10
```

- `tests/test_mcp_registry.py`: 정의 검증·원자적 저장·교차 프로세스 잠금·환경 격리·
  실제 자식 프로세스와의 JSON-RPC(정상·충돌·무응답·거대 응답·페이지네이션·서버 요청).
- `tests/test_mcp_dashboard.py`: 대시보드 액션·토큰 요구·세션 전달 저장·페이지 구성.
- `tests/test_local_config.py`: 세션 전달이 꺼져 있을 때 명령이 그대로인지, 켰을 때만
  `--mcp-config`가 바뀌는지, 실패가 세션을 막지 않는지.

## 7. 남은 범위

- 스킬(로컬 `SKILL.md` 발견·요약 주입)과 이벤트/스케줄 트리거는 다음 단계입니다.
- 커넥터 실행 권한을 도구별로 허용/거절하는 정책은 아직 없습니다. 현재는 세션의 기본
  권한 확인(`default`)과 사용자·프로젝트 deny/ask 규칙을 그대로 따릅니다.
- 세션 중 커넥터 변경은 새 세션부터 적용됩니다(Claude Code가 시작 시 설정을 읽음).
