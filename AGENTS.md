# labhq v2 개발 안내

- 제품은 Codex 단일 연구 세션과 독립 감사, 로컬 wiki CLI입니다.
- 현재 동작은 [README](README.md)와 [영문판](README.en.md)에 함께 반영합니다.
- 이전 플랫폼과 개발 기록은 [v1-multiagent-archive](https://github.com/ehojune/bioinfo-team-3d/tree/v1-multiagent-archive)에 있습니다.
- 브랜치에서 작업하고 CI 통과 후 PR로 병합합니다. main에 직접 push하지 않습니다.
- 설치는 `python -m pip install -e ".[dev]"`, 검사는 `python -m pytest -q`로 합니다.
- 테스트는 임시 HOME·state·wiki와 가짜 Codex를 씁니다. 사용자 설정이나 실데이터에 접근하지 않습니다.
- 기존 테스트와 경로 보호를 약화하지 않습니다. MCP는 읽기 전용입니다. 모델 제공과 내보내기는 각각 명시적으로 선택합니다.
- 공개 저장소입니다. 실제 설정·토큰·개인 경로·통제 자료·로컬 기록을 커밋하지 않습니다.
- 커밋 전 `bash scripts/check_public.sh`와 `git diff --check`를 실행합니다.
- 기록 전용 커밋을 제외하고 커밋마다 `patch_notes/entries/<branch>.yaml`에 한 줄을 남깁니다. 브랜치의 /는 --로 바꿉니다.
- [작성 기준](patch_notes/STYLE.md)에 따라 작성하고 `python scripts/patch_notes.py check`로 확인합니다.
- 단계 보고는 PR 본문과 `docs/status/YYYY-MM-DD-HHMM-branch.md`에 씁니다. `python scripts/notes_index.py --validate`로 검사합니다.
- 자동 생성 파일인 STATUS.md와 patch_notes/README.md는 직접 고치지 않습니다.
