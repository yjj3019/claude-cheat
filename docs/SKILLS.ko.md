# 스킬 (`SKILL.md`) 사용법

대시보드 **스킬** 화면과 `skillRegistry.py`가 다루는 범위를 정리합니다. 스킬은 실행되는
프로그램이 아니라 **지시문**입니다. 그래서 위험은 코드 실행이 아니라 컨텍스트와 잘못된
안내입니다.

## 1. 폴더 형식

한 스킬은 디렉터리 하나와 그 안의 `SKILL.md`입니다.

```
<프로젝트>/.openclaude/skills/code-review/SKILL.md
<프로젝트>/.claude/skills/rhel-cve/SKILL.md
```

`SKILL.md`는 YAML 머리말과 본문으로 나뉩니다. 머리말은 이 저장소가 지원하는 **고정된
부분집합**만 읽습니다: `key: value`, 인용 문자열, `[a, b]` 인라인 목록, `- 항목` 목록(들여쓰기
유무 모두), `|`·`>` 블록 스칼라. `description`과 `when_to_use`는 들여쓴 다음 줄로 이어 쓸 수
있습니다. 아래 표의 키에 그 밖의 구조(중첩 매핑 등)가 오면 추측하지 않고 거부합니다.

```markdown
---
name: code-review
description: 변경이 요청 범위에 맞는지 근거로 확인한다
when_to_use: 사용자가 리뷰를 요청할 때
allowed-tools: [Read, Grep]
paths: [src/**]
version: 1.2.0
model: inherit
argument-hint: <path>
user-invocable: true
disable-model-invocation: false
---
# code-review
본문 지시문…
```

| 필드 | 필수 | 규칙 |
| --- | --- | --- |
| `name` | 아니오 | 없으면 폴더 이름. `[A-Za-z0-9][A-Za-z0-9_-]{0,63}` |
| `description` | 사실상 | 없으면 본문 첫 문단. 최대 4,096자 |
| `when_to_use` | 아니오 | 최대 512자. 색인에 `(when: …)`으로 표시 |
| `allowed-tools` | 아니오 | 최대 32개, 각 `[A-Za-z0-9_:*.-]` 128자 |
| `paths` | 아니오 | 최대 32개, 각 256자. 색인에 표시만 하고 자동 활성화하지 않음 |
| `version` / `model` / `argument-hint` | 아니오 | 길이 상한만 검사 |
| `user-invocable` / `disable-model-invocation` | 아니오 | `true/false/yes/no/on/off/1/0` |

알 수 없는 머리말 키는 값의 모양과 관계없이(중첩 블록 포함) **무시**합니다. 여러 호스트가 같은
`SKILL.md`를 공유하므로 모르는 키를 거부하면 생태계 파일을 읽을 수 없게 됩니다. 대신 이
저장소가 해석하는 키만 위 표에 있습니다. 그 키가 두 번 나오면 뒤의 값이 앞의 값을 조용히
덮게 되므로 `frontmatter_duplicate_key`로 거부합니다.

## 2. 검색 경로와 우선순위

1. `<프로젝트>/.openclaude/skills`
2. `<프로젝트>/.claude/skills`
3. 환경 변수 `OPENCLAUDE_SKILL_PATH`(경로 구분자로 여러 개)

앞 경로가 이깁니다. 같은 이름이 뒤 경로에 또 있으면 그 항목은 **가려짐(shadowed)** 으로
표시하고 세션 안내에서 제외합니다. 한 디렉터리 안에 `SKILL.md`가 없으면 스킬이 아닙니다.
중첩 디렉터리는 스캔하지 않습니다(한 단계).

`OPENCLAUDE_SKILL_PATH`는 사용자 홈 디렉터리를 읽는 **유일한** 경로입니다. 테스트와
대시보드가 명시적 경로를 넘기면 홈 디렉터리는 읽지 않습니다.

## 3. 검증과 오류 코드

`SKILL.md`가 잘못되면 그 스킬만 오류로 남고 나머지는 계속 보입니다.

| 코드 | 의미 |
| --- | --- |
| `skill_invalid` + `name` | 이름이 규칙에 맞지 않음 |
| `skill_invalid` + `description_empty` | 머리말·본문 모두 설명이 없음 |
| `skill_invalid` + `description_too_long` | 설명이 4,096자 초과 |
| `skill_invalid` + `frontmatter_line` | `key: value`도 목록 항목도 아닌 줄 |
| `skill_invalid` + `frontmatter_indent` | 해석하는 키 아래의 지원하지 않는 들여쓴 구조 |
| `skill_invalid` + `frontmatter_duplicate_key` | 해석하는 키가 두 번 나옴 |
| `skill_invalid` + `frontmatter_unterminated` | 닫는 `---`가 없음 |
| `skill_invalid` + `frontmatter_too_large` | 머리말이 8 KiB 초과 |
| `skill_invalid` + `allowed_tools_item` | 도구 이름 형식 오류 |
| `skill_invalid` + `paths_too_many` / `paths_item_too_long` | 경로 개수·길이 초과 |
| `skill_invalid` + `encoding` | UTF-8이 아님 |
| `skill_too_large` | 파일이 256 KiB 초과 |
| `skill_unreadable` | 파일을 읽을 수 없음 |

설정 파일 `openclaude.skills.json`의 오류는 `manifest_invalid`, `manifest_unreadable`,
`manifest_too_large`, `manifest_busy`로 구분합니다. `manifest_busy`는 다른 대시보드가 같은
파일을 편집 중이라는 뜻이며, 잠금은 `manifestStore.py`가 프로세스 사이에서 처리합니다.

### 3.1 프롬프트 인젝션 감사

`SKILL.md`의 설명·사용 시점·`paths`·`allowed-tools`는 세션 프롬프트에 들어갑니다. 그 텍스트가
모델에게 지시를 바꾸라고 말할 수 있으므로 `skillRegistry.audit_text()`가 **넣기 전에**
검사합니다. 색인은 줄바꿈을 공백으로 접으므로 접은 모양도 함께 검사합니다.

| 코드 | 잡는 것 |
| --- | --- |
| `ignore_instructions` | "ignore previous instructions" 류 |
| `role_override` | "you are now …", "system prompt:" |
| `shell_pipe` | `curl … \| sh`, `irm … \| iex`, `base64 -d … \| sh`처럼 받거나 푼 것을 곧바로 실행(`sudo` 포함), `iex`에 다운로드 결과를 넘기는 형태 |
| `encoded_command` | `powershell -enc` 같은 인코딩 실행 |
| `credential` | `sk-…`, `ghp_…`, `AKIA…`, `xox…` 형태의 비밀 값 |
| `bidi_control` / `zero_width` | 눈에 보이지 않는 방향·폭 문자 |
| `control_character` | NUL 말고도 탭·개행을 뺀 제어 문자 |

- 감사는 **거부가 아니라 제외**입니다. 걸린 스킬은 설치된 채로 `/skills`에 남고 화면에는
  `세션 제외 · <이유>` 배지가 붙습니다. 세션 블록에는 그 스킬의 이름조차 들어가지 않고,
  `(n skill(s) were withheld from this index …)` 한 줄로 몇 개가 빠졌는지만 알립니다.
- 고정한 스킬의 본문도 읽는 시점에 같은 검사를 통과해야 붙습니다. 걸리면
  `(n pinned skill body was withheld …)`가 대신 붙습니다.
- 사람이 본문을 읽는 경로는 감사 결과만 함께 보여주고 내용은 그대로 보여줍니다. 감사가
  막는 것은 **프롬프트로 가는 길** 하나입니다.
- 패턴은 [AI-Harness의 `skill-audit.js`](AGENT-CAPABILITY-SURVEY.ko.md) `REJECT` 목록을
  로컬 `SKILL.md`에 필요한 만큼만 줄인 것입니다. 새 코드를 넣으면
  `tests/test_skill_registry.py::InjectionAuditTest`의 표와 `/skills`의 라벨을 함께 고칩니다.

### 3.2 사용 증거

설치된 목록과 세션에 전달한 목록은 알 수 있어도, **실제로 쓰였는지**는 알 수 없었습니다.
프록시(`claudeRouteProxy.mjs`)가 라우팅하는 요청의 대화 기록에서 두 가지만 증거로 읽습니다.

| 증거 | 조건 | `via` |
| --- | --- | --- |
| 스킬 호출 | `Skill` 도구 호출의 `input.skill`(또는 `input.name`)이 이름 규칙에 맞음 | `skill` |
| 본문 읽기 | `Read` 도구의 `file_path`가 `…/SKILL.md`이고 그 폴더 이름이 이름 규칙에 맞음 | `read` |

- 기록은 `.usage-stats/instances/<세션>/skills.jsonl`에 한 줄씩 남습니다
  (`ROUTE_SKILL_EVENTS_PATH`). 행에는 **스킬 이름만** 들어가고 경로·프롬프트·본문·출력은
  들어가지 않습니다.
- 요청당 최대 8개, 블록 4,000개까지 봅니다. 같은 이름은 한 요청에 한 번만 기록합니다.
- 증거는 **다음 요청**에 실려 옵니다. 마지막 턴에서 읽은 스킬은 그 세션이 한 번 더 요청할
  때 나타납니다.
- `/skills` 화면은 "사용 증거: N회 · 호출/읽음 · 마지막 …"을 카드마다 보여주고, 상단
  배너에 전체 건수를 표시합니다. 증거가 없는 스킬은 "사용 증거 없음"이며, 이는 **안 썼다는
  뜻이 아니라 아직 관찰되지 않았다**는 뜻입니다.
- 리더(`skillUsage.py`)는 파일을 신뢰하지 않습니다: 이름 패턴·`via`·시각·스키마를 모두
  검증하고, 30일이 지난 행과 앞으로의 시각은 버리며, 인스턴스 32개·파일 512 KiB·이벤트
  2만 개·이름 200개 상한을 둡니다. 화면에는 집계만 나갑니다.

## 4. 설정 파일

```json
{
  "version": 1,
  "apply_to_sessions": false,
  "pinned": []
}
```

| 키 | 의미 |
| --- | --- |
| `version` | 항상 `1` |
| `apply_to_sessions` | 다음 `-LocalMode` 세션에 스킬 색인을 전달할지 |
| `pinned` | 본문까지 전달할 스킬 이름(최대 8개, 대소문자 무시 중복 금지) |

모르는 키는 거부합니다(`<키>_unknown`). 오타로 만든 키가 조용히 무시되면 화면에서 켠
설정이 적용되지 않은 이유를 찾을 수 없기 때문입니다. `openclaude.skills.json`은
git 무시 대상이며, [예제](../openclaude.skills.example.json)는 모두 꺼진 상태로 배포됩니다.

## 5. 세션 전달

`apply_to_sessions`가 켜져 있을 때만 동작합니다.

1. 스킬을 스캔하고 이름·설명·사용 시점으로 **색인**을 만듭니다(색인 상한 4,000자, 초과분은
   `(n more skills are installed…)` 한 줄로 대체).
2. 고정한 스킬의 본문을 뒤에 붙입니다(스킬당 4,000자, 합계 8,000자, 잘리면 `[truncated]`).
3. `--append-system-prompt`의 기존 작업 공간 안내 뒤에 이 블록을 붙입니다. 플래그는 하나만
   쓰므로 CLI가 시스템 프롬프트를 두 번 받지 않습니다.
4. 스캔·설정 읽기가 실패하면 세션은 그대로 시작하고 `Skills skipped: <코드>` 한 줄만
   출력합니다. 커넥터 전달과 같은 원칙입니다.

제외되는 항목: 가려진 중복, 형식 오류, `disable-model-invocation: true`. 모델이 실행할 수
없는 이름을 프롬프트에 넣지 않기 위해서입니다.

`paths`는 색인에 표시만 합니다. 경로 기반 자동 활성화는 아직 구현하지 않았습니다(아래 8절).

## 6. 대시보드

- `/skills` — 스킬 카드, 사용 가능/가려짐/형식 오류 배지, 토큰 추정치, 고정 토글, 본문 보기
- `GET /api/skills` — 현재 목록과 설정(세션 토큰 필요)
- `POST /api/skills` — `list`, `body`, `pin`, `unpin`, `session`

`body`는 **이름**을 받고, 발견된 파일만 읽습니다. 이름으로 경로를 넘길 수 없으므로 이
API가 임의 파일 읽기가 되지 않습니다. 편집 동작은 `openclaude.skills.json` 잠금 안에서
읽고-고치고-쓰기를 수행합니다.

## 7. 검증 방법

```sh
python -B tests/run_tests.py            # 전체
python -B -m unittest tests.test_skill_registry tests.test_skill_dashboard
python tests/run_feature_soak.py --check
```

`tests/test_skill_registry.py`는 머리말 파싱·검증·우선순위·상한을, `tests/test_skill_dashboard.py`는
디스패처·페이지·토큰 없음 거부를 고정합니다. `tests/test_local_config.py`의 `SessionSkillsTest`는
세션 명령이 어떻게 바뀌고 어떻게 바뀌지 않는지를 확인합니다.

## 8. 아직 하지 않은 것

- 경로 기반 조건부 활성화(`paths`로 세션 중 자동 활성화)
- 원격 카탈로그·다운로드. 스킬은 로컬 파일만 읽습니다.
