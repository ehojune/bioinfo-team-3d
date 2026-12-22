## 단계
Windows 실전 스모크 테스트 결함 수정

## 한 일
- `labhq_wiki` stdio MCP 설정에 `default_tools_approval_mode="approve"`를 추가해 비대화형 `codex exec`에서 읽기 전용 위키 조회가 자동 거절되지 않게 했다.
- Windows에서 `mkdir(mode=0o700)`가 상위 ACL 상속을 끊는 문제를 막기 위해 `0o700`은 POSIX에서만 적용한다.
- `tests/test_harness.py`에 MCP 자동 승인 회귀 테스트를 추가했다.

## 테스트 결과
- 로컬 `pytest -q` 통과.
- 병합 후 실제 Codex + `C:\Users\admin\llm-wiki` E2E 재검증 예정.
