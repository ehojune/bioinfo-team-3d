## PR 2 · LLM-wiki 연결과 보고서 내보내기

- 기준은 #1542 병합본 `242fee12`이며 제품 코드는 순증 250줄입니다.
- `wiki connect --apply`로 설정과 색인을 갱신합니다. 모델 접근은 `--allow-model`로 따로 허용합니다.
- 연구원에게 출처와 위치를 안내합니다. MCP는 읽기 전용이며 조회 기록 v1을 유지합니다.
- `audit`에 보고서 폴더를 읽기 전용으로 전달합니다.
- `wiki export`와 감사에 통과한 `run --export-wiki`가 노트와 기존 목차를 갱신합니다.
- `--force`도 다른 출처의 노트를 덮어쓰지 않습니다. `--refresh-interests`는 신뢰하는 스크립트에만 쓰세요.

## 확인

- Windows에서 wiki·harness·CI·annot·integrations·doctor 관련 테스트 484건 통과, 링크 권한과 POSIX 조건으로 8건 건너뜀.
- `scripts/integrations.py --check`, `scripts/check_public.sh`, `git diff --check` 통과.
- 임시 vault와 mock으로 확인했습니다. 실제 vault, 모델 호출, 사용자 스크립트 실행은 제외했습니다.
