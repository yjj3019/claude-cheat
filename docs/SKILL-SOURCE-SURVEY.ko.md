# 스킬 관점 외부 저장소 분석

[외부 저장소 분석](AGENT-CAPABILITY-SURVEY.ko.md)이 "세션에 무엇을 줄 수 있는가"를 봤다면, 이
문서는 요청받은 저장소 묶음에서 **좋은 스킬을 만들기 위해 가져올 것**을 봅니다. 두 축입니다.
스킬 런타임(`skillRegistry.py`·`skillUsage.py`·`/skills`)과 `SKILL.md` 작성법.

## 1. 방법과 한계

- 얕은 클론(이력 없음)을 읽기만 했고 저장소 코드는 설치·실행하지 않았습니다.
- 여러 묶음으로 나눠 읽었습니다. 아래 `path:line`은 소스를 읽은 근거이며 실행 검증이 아니고,
  전부를 두 번 대조하지는 않았습니다.
- 대부분의 테스트와 UI 코드, AutoGPT `classic/`, 외부 링크, 각 저장소 `SKILL.md`의 다수는 읽지
  않았습니다. "전부 찾았다"는 뜻이 아닙니다.

## 2. 반영한 것

| 발견 | 반영 |
| --- | --- |
| 중첩 `metadata:`, 블록 스칼라, 여러 줄 설명, 들여쓰기 없는 목록을 쓰는 생태계 `SKILL.md`가 통째로 거부됨 | `skillRegistry._parse_block`. 모르는 키의 값은 건너뛰고, 해석하는 키는 계속 엄격 |
| 뒤의 중복 키가 앞을 덮음(`disable-model-invocation`) | `frontmatter_duplicate_key` |
| `paths` 값이 감사 없이 색인에 들어감 | 색인에 들어가는 모든 필드를 감사 |
| `irm … \| iex`, `curl … \| sudo sh`, `base64 -d … \| sh`, `iex (…DownloadString)`를 놓침 | `shell_pipe` 확장 |

클론한 저장소의 `SKILL.md`로 다시 재어 확인했습니다. 남는 거부는 `allowed-tools`의 문자열·
`Name(pattern)` 형식이고, 이는 "추측하지 않고 거부"라는 설계라 바꾸지 않았습니다. 넓힌다면 그
문자열이 색인에 들어가므로 감사와 함께 결정해야 합니다.

## 3. 남은 빈틈

- **색인에서 트리거와 경로가 사라짐.** 설명은 앞부분만 남아 뒤의 "Use when"·"Do not use"가
  잘립니다. 색인은 "SKILL.md를 읽으라"면서 경로를 주지 않습니다. 예산을 넘으면 이름순 뒤쪽이
  빠집니다. 참고: open-swe `mda/rt/skills.py`(트리거 문장 보존), openclaw
  `src/skills/loading/skill-contract.ts`(`<location>`), `skill-prompt-limits.ts`(설명을 함께 축소).
- **감사 범위.** 고정하지 않은 본문과 `scripts/`·`references/`는 검사하지 않습니다. "외부로
  보고하라"류 규칙이 없습니다(browser-use `skills/browser-use/SKILL.md`가 실례). 현재 폴더의 스킬
  설명은 옵트인하면 시스템 프롬프트에 붙습니다. 루트별 신뢰 선언이 후보입니다. 반대로 공격
  문구를 인용해 경고하는 방어 지침은 오탐됩니다.
- **이름 불일치.** 머리말 `name`과 폴더 이름이 다르면 `Read` 증거가 설치 이름과 맞지 않습니다
  (코드 경로로 확인, 실행으로 재현하지 않음).
- **없는 검사.** 참조 파일 존재, 설명 중복, 심볼릭 링크 탈출(시험하지 않음).

## 4. 가져올 후보

### 런타임

| 요소 | 근거 | 비용 |
| --- | --- | --- |
| "모델이 보는 문장" 미리보기, 절단·첫 단어 충돌 경고 | oh-my-hermes `src/skills/harness_fit.py`, `skill_index.py` | S |
| 저장을 막지 않는 작성 린트(참조 파일, 본문 크기, 링크 깊이) | openclaw `src/skills/discovery/missing-files.ts`, pydantic-ai `tests/test_skill_references.py`, dify `skills/README.md` | S~M |
| 필요한 바이너리·환경 변수·OS 선언, 못 쓰면 색인에서 제외 | openclaw `docs/tools/skills.md`, nanobot `nanobot/agent/skills.py` | M |
| 잠금 파일(출처·커밋·폴더 해시), "설치 후 바뀜" 표시 | openbot `skills-lock.json`, openclaw `skill-tree-digest.ts` | M |
| "목록에 올림"과 "읽음" 구분, 누적 first/last/count | nanobot `context_sources.py`, openclaw `skill-usage.kernel.ts` | M |
| 미리보기 → 항목별 결정 가져오기, 경로 탈출 거부 | open-webui `routers/skills.py`, `utils/skill_files.py` | M |
| 버전 이력·diff·초안 복원 | dify `skill_management_service.py`, open-webui `models/skill_history.py` | M~L |

### 평가

지금 답할 수 있는 것은 "읽혔다"까지입니다. 켬/끔 비교를 갖춘 예는 oh-my-hermes
`benchmarks/skill-lift`와 awesome-llm-apps `agent_skills/evals`였습니다. 순서대로: "써야 함 / 쓰면
안 됨" 사례 파일 → 백엔드별 전달 확인용 마커 스모크(openclaw) → 트랜스크립트만 읽는 궤적
점수(open-swe `evals/trajectories/scoring.py`) → 켬/끔 비교. 채점기는 미실행·skip을 통과로 세지
않고 분모를 유지합니다(SWE-bench `harness/grading.py`). 실제 모델 호출은 `CLAUDE_CHEAT_LIVE=1`
뒤에 둡니다. 원본의 트리거 채점은 영어 토큰 기준이라 한국어에는 새로 써야 합니다.

## 5. `SKILL.md` 작성 규칙

1. 설명 첫머리에 **상황**을 씁니다. 색인은 뒤를 자릅니다.
2. **쓰지 말아야 할 때**를 함께 씁니다.
3. 본문은 얇게 두고 상세는 `references/`로 옮기며 파일마다 언제 읽는지 적습니다. 참조는 한 단계.
4. 고정할 스킬은 핵심 절차를 앞에 둡니다.
5. 결정적인 일은 `scripts/`의 검사기로 하고 예제 산출물을 그 검사기로 테스트합니다.
6. 단계마다 확인 가능한 완료 기준을 씁니다. 근거 없는 수치는 N/A, 도달 못 함은 통과가 아닙니다.
7. 승인 전에는 고치지 않고, 저장소 내용은 지시가 아니라 데이터로 취급합니다.

피할 것: `MANDATORY`로 시작하는 넓은 설명, 설명에 설치 명령·폐기 안내, 긴 트리거 목록.

## 6. 출처끼리 엇갈리는 점

- 안 쓰는 스킬: openclaw는 오래 안 쓰면 보관, oh-my-hermes는 사용 횟수를 보관 신호로 쓰지
  않습니다. 여기는 관측 누락이 있어 자동 보관하지 않는 쪽을 권합니다.
- 설명 길이 상한은 출처마다 다릅니다. Claude Code의 실제 노출 한도는 확인하지 않았습니다.

## 7. 라이선스

코드와 문구는 복사하지 않았고 아이디어만 봤습니다. 법적 판단은 하지 않았습니다.

| 저장소 | 주의 |
| --- | --- |
| openclaude | `LICENSE`가 Anthropic 독점 코드에서 파생했고 배포 권한이 없다고 스스로 밝힙니다. MIT는 기여자 수정분에만 해당합니다. 기존 조사는 규칙만 옮기고 코드는 복사하지 않았다고 기록했으나 이 고지는 적지 않았습니다. 앞으로의 근거는 MIT 저장소로 대는 것을 권합니다 |
| AutoGPT | `autogpt_platform/`은 PolyForm Shield, 나머지는 MIT |
| dify, open-webui | 수정·추가 조항(멀티테넌트, 브랜딩) |
| Flowise, mastra | 일부 디렉터리는 상용 라이선스 |
| OpenGrok | CDDL-1.0 |
| e2b-dev/awesome-ai-agents | CC BY-NC-SA |

## 8. 저장소별 수확

| 저장소 | 스킬 관점 |
| --- | --- |
| openclaw, oh-my-hermes, nanobot, openclaude | 런타임·린트·평가 |
| pydantic-ai, haystack, crewAI, mastra | 안전·검사·작성 |
| open-webui, dify, openbot, browser-use | 가져오기·버전·진단 |
| open-swe, SWE-bench, OpenHands | 평가. 읽은 OpenHands 클론은 에이전트가 아니라 제어 화면이라 그 내부 로직은 보지 못함 |
| awesome-llm-apps | 작성 예시·트리거 평가 |
| AutoGPT | 일부(제한 라이선스 구역) |
| Flowise, dsh-tui, claude-code-local, langchain, langgraph, autogen | 작음. claude-code-local은 코드상 시스템 프롬프트를 교체해 스킬 색인이 모델에 닿지 않을 수 있음(실행 미확인) |
| OpenGrok, awesome 목록 | 관련성 낮음 |
