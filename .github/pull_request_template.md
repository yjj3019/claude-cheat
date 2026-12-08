## 요약

<!-- 이 PR이 무엇을 바꾸는지 1~3줄 -->

## 영향 범위

<!-- 해당하는 항목을 체크하고, 해당 없음은 지웁니다 -->

- [ ] Python (`routeDashboard.py`, `routeConfig.py`, `openrouterAdvisor.py`, `cliBackend.py` 등)
- [ ] Node / 프록시 (`claudeRouteProxy.mjs`, `tests/*.mjs`)
- [ ] PowerShell / 실행기 (`*.ps1`, `*.cmd`)
- [ ] 설정 스키마 / 환경 변수
- [ ] 문서만
- [ ] CI·도구 설정

## 검증

`CONTRIBUTING.md`의 [검증 계약](../CONTRIBUTING.md#검증-계약)에서 고른 검사를 실행하고,
**명령과 결과를 그대로** 붙여 주세요.

```
$ python -B -m unittest discover -s tests -p "test_*.py"
...
```

- 실행한 검사:
- 실행하지 못한 검사와 이유:
- 새로 추가한 테스트(있다면):

## 체크리스트

- [ ] 동작 변경에 테스트를 함께 넣었다 (버그 수정이면 실패를 재현하는 테스트 포함)
- [ ] diff에 키·토큰·개인 경로·실사용 로그가 없다
- [ ] 로그·산출물 파일을 커밋하지 않았다
- [ ] 문서의 버전·수치가 실제와 일치한다 (`VERSION` 변경 시 README 2곳 포함)
