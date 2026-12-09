# 로그온 워치독 작업

`installWatchdogTask.ps1`은 `watchdog.py`를 **현재 사용자 계정의** Windows 작업 스케줄러에
등록합니다. 대시보드도, 열어 둔 터미널도 없이 로그온 직후부터 예약 슬롯을 틱하게 하는
것이 목적입니다.

## 무엇을 등록하나

작업 하나를 만들고, 같은 이름이 있으면 `/F`로 교체합니다.

| 항목 | 값 |
| --- | --- |
| 트리거 | `ONLOGON` — 현재 사용자(작업 XML의 `UserId`가 그 사용자의 SID) |
| 실행 수준 | `LeastPrivilege` — 관리자 토큰이 아닌 보통 사용자 권한 |
| 로그온 유형 | `InteractiveToken` — 그 사용자가 로그온해 있을 때만 |
| 동작 | `<python> -B watchdog.py --interval <N>` (콘솔에서 쓰는 것과 같은 형태) |
| 작업 디렉터리 | 저장소 루트 |
| 실행 시간 제한 | 없음(`PT0S`) |
| 배터리 | 사용 중에도 시작하고, 전원이 빠져도 중단하지 않음 |

## 왜 `schtasks /Create` 스위치가 아니라 XML인가

`schtasks.exe /Create`에는 이 루프에 필요한 세 가지를 표현할 방법이 없습니다. 그 기본값이
그대로 적용되면 작업은 **조용히** 목적을 잃습니다.

| 기본값 | 결과 |
| --- | --- |
| 실행 시간 제한 72시간(`PT72H`) | 사흘 넘게 켜 둔 PC에서 워치독이 종료되고, 다시 로그온할 때까지 슬롯이 밀립니다. |
| 배터리 사용 중 시작 금지·전원 분리 시 중단 | 노트북에서는 로그온해도 시작하지 않고, 전원을 뽑으면 멈춥니다. |
| 작업 디렉터리 지정 불가 | 프로세스의 현재 디렉터리가 `system32`가 됩니다. `watchdog.py`는 자기 옆의 매니페스트를 찾으므로 동작은 하지만, 문서화된 형태와 달라집니다. |

그래서 설치 스크립트는 작업 정의를 XML로 만들어 `schtasks /Create /XML`로 등록하고, 위 세
값을 명시합니다. `-DryRun`은 이 XML을 그대로 출력하므로, 등록 전에 무엇이 들어가는지 눈으로
확인하고 저장소를 여러 개 쓸 때 비교할 수 있습니다.

## 관리자 권한이 필요 없는 이유

이 설치는 **사용자별 작업**입니다. `/RU`로 다른 계정을 지정하지 않고, 서비스나 `SYSTEM`
계정을 만들지 않으며, `HKLM`이나 시스템 PATH를 건드리지 않습니다. 그래서 관리자 권한 없이
실행할 수 있고, 그 사용자가 로그온할 때만 동작합니다.

## 정확한 명령

```powershell
# 등록 또는 갱신 (간격 300초)
pwsh -NoProfile -File .\installWatchdogTask.ps1 -Action Install

# 간격을 바꾸려면 같은 명령에 -IntervalSeconds를 준다 (15~3600, 워치독과 같은 범위)
pwsh -NoProfile -File .\installWatchdogTask.ps1 -Action Install -IntervalSeconds 600

# 상태 확인: 있으면 State: present, 없으면 State: absent (없어도 종료 코드 0)
pwsh -NoProfile -File .\installWatchdogTask.ps1 -Action Status

# 제거: 없으면 "Nothing to remove."로 끝나고 종료 코드 0
pwsh -NoProfile -File .\installWatchdogTask.ps1 -Action Uninstall

# 실제로 바꾸지 않고 해석된 명령과 작업 XML만 확인
pwsh -NoProfile -File .\installWatchdogTask.ps1 -Action Install -DryRun
```

`pwsh`가 없는 환경에서는 `powershell.exe -NoProfile -File .\installWatchdogTask.ps1 ...`로
같은 인자를 씁니다. `python`이 PATH에 없거나 가상 환경을 등록하려면 `-PythonPath
<인터프리터 경로>`를 주고, 저장소를 여러 개 쓰면 `-TaskName`으로 작업 이름을 구분합니다.
`-DryRun`은 작업 스케줄러를 호출하지 않으므로 Windows가 아닌 호스트에서도 명령을 확인하는
데 쓸 수 있습니다(이때 사용자 SID는 자리표시자입니다).

## 등록 결과 확인

```powershell
schtasks /Query /TN OpenClaudeWatchdog
schtasks /Query /TN OpenClaudeWatchdog /XML

# 요약해서 보려면 (PowerShell 5.1 이상)
(Get-ScheduledTask -TaskName OpenClaudeWatchdog).Settings |
    Select-Object ExecutionTimeLimit, DisallowStartIfOnBatteries, StopIfGoingOnBatteries
(Get-ScheduledTask -TaskName OpenClaudeWatchdog).Actions | Format-List Execute, Arguments, WorkingDirectory
```

기대값은 위 표와 같습니다. 특히 `ExecutionTimeLimit`이 `PT0S`(제한 없음), 배터리 두 값이
`False`, `WorkingDirectory`가 저장소 루트인지 확인하세요.

## 하지 않는 것

- **서비스가 아닙니다.** 로그오프 상태나 부팅 직후에는 돌지 않습니다. 로그온한 세션에만
  삽니다.
- **권한 상승을 하지 않습니다.** `LeastPrivilege` 작업이므로 관리자 권한이 필요한 경로나
  명령은 이 작업에서 실행되지 않습니다.
- **프로세스를 감시하지 않습니다.** `watchdog.py`가 예외나 강제 종료로 죽어도 작업
  스케줄러가 곧바로 다시 띄우지는 않습니다(`RestartOnFailure` 없음). **다음 로그온에서 다시
  시작**합니다.
- **설치 시점에 워치독을 시작하지 않습니다.** `Install`은 작업만 등록하고, 실제 실행은
  다음 로그온부터입니다. 바로 한 번 돌려 보려면 `schtasks /Run /TN OpenClaudeWatchdog`를
  쓰세요(끝내려면 `/End`).
- **로그를 모으지 않습니다.** 작업 스케줄러가 띄운 프로세스에는 콘솔이 없어서
  `watchdog.py`의 JSON 한 줄 출력은 저장되지 않습니다. 출력을 보려면 터미널에서
  `python -B watchdog.py`를 직접 돌리거나 대시보드의 `/triggers` 화면을 봅니다.
- **대시보드의 워치독 스레드를 끄지 않습니다.** 둘이 같이 돌아도 같은 슬롯은 실행 원장이
  한 번만 선점하므로 중복 발화로 이어지지 않습니다.
- **작업 스케줄러 GUI에서 고친 값을 지켜 주지 않습니다.** `Install`을 다시 실행하면 이
  스크립트가 정의한 값으로 되돌아갑니다. 값을 바꾸려면 스크립트 인자를 쓰세요.

## 검증 방법

```sh
python -B -m unittest tests.test_launcher_scripts          # 스크립트 텍스트·XML·dry run
python -B tests/run_feature_soak.py --check                # 기능 맵에 테스트가 있는지
```

`tests/test_launcher_scripts.py`는 같은 파일에서 세 층을 확인합니다. 스크립트의 here-string에
있는 작업 XML을 **XML로 파싱**해 실행 수준·로그온 트리거·세 가지 설정·동작을 검사하고(모든
OS에서 실행), Windows에서는 `-Action Install -DryRun`의 출력을 다시 파싱해 인자와 작업
디렉터리가 해석된 값인지 확인합니다.

실제 등록·조회·삭제까지 확인하려면 옵트인 테스트를 씁니다. 이 테스트는 그 PC의 작업 목록을
바꾸므로 기본값으로는 건너뜁니다(`OpenClaudeWatchdogSelfTest`를 만들고 지웁니다).

```powershell
$env:CLAUDE_CHEAT_TASK_INSTALL = '1'
python -B -m unittest tests.test_launcher_scripts.WatchdogTaskInstallerLifecycleTests
```
