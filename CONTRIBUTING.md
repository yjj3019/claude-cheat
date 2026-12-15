# 기여 가이드

RouteYard(이전 이름 OpenClaude)는 Claude Code 앞에 서는 로컬 라우팅 프록시입니다. Windows가
지원 플랫폼이고, 제품 자체는 **표준 라이브러리만** 사용합니다. 빌드 단계는 없습니다.

이 문서의 [검증 계약](#검증-계약)이 유일한 기준입니다. `AGENTS.md`, PR 템플릿, CI는
모두 이 절을 가리키며 같은 내용을 복사하지 않습니다.

## 빠른 시작

```powershell
git clone https://github.com/yjj3019/routeyard
cd routeyard
.\RouteYard.ps1                 # 세션 시작
.\RouteYardDashboard.ps1        # 상태 화면
```

설정 파일은 `routeyard.config.yaml`(예제: `routeyard.config.example.yaml`)이며
`.gitignore`에 들어 있습니다. 실제 키가 담긴 파일을 커밋하지 마세요.

## 검증 계약

변경한 표면에 따라 필요한 검사를 고릅니다. **CI는 이 표의 전부를 실행합니다.**
로컬에서 돌릴 때는 아래 명령을 저장소 루트에서 실행하세요.

| 변경한 표면 | 필수 로컬 검증 |
| --- | --- |
| 문서(`*.md`)만 | 없음. 링크와 명령이 실제와 맞는지만 확인 |
| Python(`*.py`) | `python -B tests/run_tests.py` |
| Node/프록시(`*.mjs`, `*.js`) | `node tests/run_node_tests.mjs` |
| 대시보드 UI(`dashboard/`) | `python -B -m unittest test_route_dashboard test_dashboard_assets` + `node --test tests/dashboard_dom.test.mjs` |
| PowerShell(`*.ps1`, `*.cmd`) | 아래 정적 검사 + `python -B -m unittest test_install_launcher` |
| CI·도구 설정 | 위 전부 + 정적 검사 |

테스트 러너는 저장소 루트에서 실행합니다. Python 테스트는 저장소 루트를 import 경로에 넣어야
하므로 러너가 직접 설정합니다.

```powershell
python -B tests/run_tests.py                    # 전체
python -B tests/run_tests.py --shards 3 --shard-index 2
node tests/run_node_tests.mjs                   # 전체
node tests/run_node_tests.mjs --shards 2 --shard-index 1
```

두 러너는 **테스트가 사라진 경우를 실패로 처리**합니다. 종료 코드는 `0` 통과, `1` 테스트
실패, `2` 사용법 오류, `3` 미완료(러너가 완료 보고를 남기지 못함)입니다. 3번은 조용히
초록으로 넘어가던 경우를 잡기 위한 것이므로, 원인을 확인하기 전에 무시하지 마세요.

Python 러너는 저장소 루트의 사용자 설정·상태 파일 경로를 임시 폴더로 돌리고, 그래도 루트의
파일을 여는 테스트가 있으면 실패로 처리합니다(`tests/isolation.py`). 이 격리는 러너로 돌릴 때만
적용되며, `python -m unittest`로 직접 돌리면 루트의 실제 파일을 읽을 수 있습니다.

전체 스위트 규모는 2026-12 측정 기준 **Python 987개(샤딩 3개, 10개 skip, 약 15분)**, **Node 907개(샤딩 2개, 약 2분)** 입니다.
네트워크·모델·키가 필요한 검사는 `ROUTEYARD_LIVE=1`을 설정할 때만 실행되며, 기본값은
건너뜁니다. 그 플래그를 켜면 실제 토큰이 과금될 수 있으니 PR 검증에는 쓰지 마세요.

### 지원 리포트

무엇이 깨졌는지 사용자에게 물어볼 때는 `python doctor.py --report`를 요청하세요. 이 명령은
세션을 시작하지 않고 설정·프록시·실행기 설치 상태만 읽어서, 홈 경로·사용자명·호스트·IP·
토큰을 지운 붙여넣기용 보고서를 출력합니다.

### 정적 검사

```powershell
python -m ruff check --select E9,F63,F7,F82 .        # 구문 오류·미정의 이름만
git ls-files '*.mjs','*.js' | ForEach-Object { node --check $_ }
```

스타일·포매팅 규칙은 없습니다. 새 스타일 규칙을 도입하려면 저장소 전체를 한 번에
정리하는 별도 PR로 제출하세요. 부분 적용은 리뷰 비용만 늘립니다.

### 특정 영역만 빠르게

```powershell
python -B -m unittest test_route_dashboard -v         # 대시보드·설정 API
python -B -m unittest test_local_config -v            # Local 설정·환경 변수
node --test tests/claudeRouteProxy.test.mjs           # 프록시 본체
node --test tests/sseFraming.test.mjs                 # SSE 프레임 규칙
```

## PR 규칙

- **작고 하나의 목적**으로 유지하세요. 동작 변경과 포매팅 변경을 섞지 마세요.
- 동작을 바꾸면 **테스트를 함께** 넣으세요. 버그 수정 PR은 실패를 재현하는 테스트를
  먼저 포함해야 합니다.
- PR 본문에 **무엇을 검증했는지** 적으세요. 명령과 결과를 그대로 붙여 주세요. 검사를
  돌리지 못했다면 그 이유도 적습니다.
- 키·토큰·개인 경로·실사용 로그를 diff에 넣지 마세요. 로그와 산출물은 `.gitignore`
  대상이며, 커밋된 산출물은 리뷰에서 제거를 요청합니다.
- 대형 파일을 새로 넣기 전에 한 번 더 생각하세요. 이 저장소의 부채는 대부분 단일 파일
  비대화(`routeDashboard.py` 약 7.2k 줄)에서 왔습니다. 새 기능은 기존 파일을 키우기보다
  분리 가능한 경계를 먼저 찾으세요.

## 버전과 릴리스

- `VERSION`이 릴리스 이름의 **유일한 소스**입니다.
- `README.md`, `README.en.md`의 "현재 버전" 문구는 `VERSION`과 같아야 합니다.
  `tests/test_release_consistency.py`가 두 문서를 검사합니다.
- 릴리스 이력은 `docs/HISTORY.ko.md`에 날짜·커밋과 함께 기록합니다.

## 커밋 메시지

동작을 설명하는 한 줄과, 왜 그렇게 했는지 한 문단이면 충분합니다. 이 저장소의 기존
이력은 `Merge pull request #N ...` 형태의 PR 머지가 대부분이므로 별도 규칙을 강제하지
않습니다.
