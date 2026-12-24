# labhq v2.0

[![패치노트: changelog](https://img.shields.io/static/v1?label=%ED%8C%A8%EC%B9%98%EB%85%B8%ED%8A%B8&message=changelog&color=5B5BD6)](patch_notes/README.md)

[한국어](README.md) · The former multi-agent platform and web UI are archived at [v1-multiagent-archive](https://github.com/ehojune/bioinfo-team-3d/tree/v1-multiagent-archive).

A single command repeats steps you would manage by hand in Codex Desktop.
It saves a report, opens a fresh review session, requests revisions and records the outputs.
The same model can repeat a mistake, so check important claims yourself.

## First run

Install Python 3.10+ and the Codex CLI. From the repository root, run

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

Replace `RUN_DIR` with the returned `workdir`. Audit also accepts a Markdown file.
Settings default to `~/.labhq/labhq.yaml`. See the [example](config/labhq.example.yaml).
Select another file with `labhq -c FILE …` or `LABHQ_CONFIG`.

- The researcher writes `outputs/RESULT.md`. A fresh read-only session checks the evidence.
- Repairs resume the writer once by default. Use `--max-repairs 0…3` or `--no-audit`.
- Before each repair, labhq keeps the current report in `outputs/revisions/`, starting with `RESULT.0.md`. It logs repair messages in `outputs/fix_log.md`.
- If the repaired file is unchanged, missing, blank or invalid UTF-8, labhq keeps the previous report and its `repair` verdict and stops with `report_unchanged`.
- On Windows, the standalone Codex CLI no longer inherits Desktop's process marker `CODEX_WINDOWS_REGISTERED_CORE`. Writer and auditor sandbox permissions are unchanged.
- Review `harness_meta.json` before sharing. It includes your prompt and session IDs.
- Verify checks output SHA-256 hashes against the manifest and validates optional wiki logs. It cannot authenticate the manifest or establish factual accuracy.
- Budget limits of zero or null are unlimited. A positive limit stops the next turn when cumulative cost reaches it or cost is unavailable. The first turn may already incur charges.

## Local llm-wiki

Replace `VAULT` with a trusted wiki folder.

```sh
labhq wiki connect VAULT
labhq wiki connect VAULT --apply
labhq wiki status
labhq wiki reindex
labhq wiki search "batch effects"
labhq wiki export RUN_DIR --title "Batch effects" --tags methods,rna
labhq wiki disconnect
```

- Connect with `--apply` to save settings and index notes. Add `--allow-model` to share notes with the model.
- MCP exposes search, read and status only. Check primary sources before citing.
- `run --export-wiki` requires a passing audit. Manual export writes under `wiki/notes/` and updates an existing `index.md`.
- `--force` applies only to labhq notes. `--refresh-interests` runs the vault’s `scan_interests.py`.
- Disconnect removes only the index. Set `wiki.enabled: false` to disable the connection.
- Path checks cannot enforce OS permissions. Isolate sensitive data under separate accounts.
