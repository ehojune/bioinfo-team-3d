# labhq v2.0

[![패치노트: changelog](https://img.shields.io/static/v1?label=%ED%8C%A8%EC%B9%98%EB%85%B8%ED%8A%B8&message=changelog&color=5B5BD6)](patch_notes/README.md)

[English](README.en.md) · 이전 멀티에이전트 플랫폼과 웹 UI는 [v1-multiagent-archive](https://github.com/ehojune/bioinfo-team-3d/tree/v1-multiagent-archive)에 보관했습니다.

Codex Desktop에서 직접 관리하던 보고서 작성, 새 세션 검토, 수정과 기록을 한 명령으로 반복합니다.
같은 모델이 다시 검토하므로 사실 확인은 여전히 필요합니다.

## 첫 실행

Python 3.10 이상과 Codex CLI를 준비합니다. 저장소 루트에서 실행하세요.

```sh
python -m pip install -e .
codex login
labhq init --yes
labhq doctor
labhq run "Review the evidence for batch effects" --topic bulk_rna_seq --dry-run
labhq run "Review the evidence for batch effects" --topic bulk_rna_seq --json
labhq audit RUN_DIR
labhq verify RUN_DIR
```

`RUN_DIR`에는 실행 결과의 `workdir`을 넣습니다. `audit`은 Markdown 파일도 받습니다.
기본 설정은 `~/.labhq/labhq.yaml`입니다. [예시](config/labhq.example.yaml)를 참고하세요.
다른 파일은 `labhq -c FILE …` 또는 `LABHQ_CONFIG`로 지정합니다.

- 연구 세션이 `outputs/RESULT.md`를 씁니다. 새 읽기 전용 세션이 근거를 확인합니다.
- 수정이 필요하면 원래 세션을 재개합니다. 기본 1회이며 `--max-repairs 0…3` 또는 `--no-audit`로 조절합니다.
- 수정 전 본문은 `outputs/revisions/RESULT.0.md`부터 순서대로 보관하고, 수정 응답은 `outputs/fix_log.md`에 남깁니다.
- 수정본이 그대로이거나 파일이 없거나 비어 있거나 UTF-8로 읽을 수 없으면 이전 본문과 `repair` 판정을 유지하고 `report_unchanged`로 멈춥니다.
- Windows에서는 별도 Codex CLI를 시작할 때 Desktop의 프로세스 식별 표시인 `CODEX_WINDOWS_REGISTERED_CORE`를 상속하지 않습니다. 작성과 검토의 샌드박스 권한은 그대로입니다.
- `harness_meta.json`에는 질문과 세션 정보가 남습니다. 공유 전에 내용을 확인하세요.
- `verify`는 manifest와 출력 파일의 SHA-256, 선택적 wiki 조회 기록 형식을 확인합니다. 서명이나 사실 검증 기능은 없습니다.
- 예산은 0 또는 null이면 무제한입니다. 양수 한도가 있으면 누적 비용이 한도에 닿거나 비용을 알 수 없을 때 다음 호출을 멈춥니다. 첫 호출도 과금될 수 있습니다.

## 로컬 llm-wiki

`VAULT`에는 신뢰하는 wiki 폴더 경로를 넣습니다.

```sh
labhq wiki connect VAULT
labhq wiki connect VAULT --apply
labhq wiki status
labhq wiki reindex
labhq wiki search "batch effects"
labhq wiki export RUN_DIR --title "Batch effects" --tags methods,rna
labhq wiki disconnect
```

- `--apply`는 설정을 저장하고 색인을 만듭니다. 모델에 노트 내용을 제공하려면 연결할 때 `--allow-model`을 추가합니다.
- MCP는 검색·읽기·상태 확인만 제공합니다. 인용 전 원문을 확인하세요.
- `run --export-wiki`는 감사 통과 후에만 내보냅니다. 직접 내보내면 `wiki/notes/`에 노트를 쓰고 기존 `index.md`를 갱신합니다.
- `--force`는 labhq 노트에만 적용합니다. `--refresh-interests`는 wiki의 `scan_interests.py`를 실행합니다.
- `disconnect`는 색인만 삭제합니다. 연결을 끄려면 설정에서 `wiki.enabled: false`로 바꾸세요.
- 경로 검사는 운영체제의 접근 제어를 대신하지 않습니다. 민감한 자료는 별도 계정으로 격리하세요.
