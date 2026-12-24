import hashlib
import json
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from labhq import cli
from labhq.harness import audit_report, run_research
from labhq.settings import Settings
from labhq.verify import verify_run


@pytest.fixture
def settings(tmp_path):
    return Settings(codex={"bin": "mock"}, harness={"workspace_root": str(tmp_path / "runs")})


class Turns:
    def __init__(self, *messages, cost=1):
        self.calls = []
        self.messages = iter(messages)
        self.cost = cost

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        message = next(self.messages)
        if callable(message):
            message = message(kw["cwd"])
        if "--output-schema" in cmd:
            schema = Path(cmd[cmd.index("--output-schema") + 1])
            assert json.loads(schema.read_text())["additionalProperties"] is False
            assert "resume" not in cmd and "read-only" in cmd
            assert "--add-dir" not in cmd
        else:
            assert "workspace-write" in cmd
        events = [
            dict(type="thread.started", thread_id=f"id{len(self.calls)}"),
            dict(type="item.completed", item=dict(type="agent_message", text=message)),
            dict(type="turn.completed", usage=dict(input_tokens=4), cost_usd=self.cost),
        ]
        return CompletedProcess(cmd, 0, "\n".join(map(json.dumps, events)), "")


PASS = '{"verdict":"pass","feedback":"verified"}'
REPAIR = '{"verdict":"repair","feedback":"cite a source"}'


def revise(run):
    (run / "outputs/RESULT.md").write_bytes(b"revised")
    return "updated the report"


def test_repair_resume_and_independent_audits(settings):
    def write(run):
        (run / "outputs/RESULT.md").write_bytes(b"draft\r\n")
        (run / "outputs/data").mkdir()
        (run / "outputs/data/table").write_bytes(b"\x00\xff")
        return "done"

    turns = Turns(write, REPAIR, revise, PASS)
    result = run_research(settings, "question", topic="bulk_rna_seq", model="custom", run_exec=turns)
    run = Path(result["workdir"])
    assert all(kw["cwd"] == run and "custom" in cmd for cmd, kw in turns.calls)
    assert "Topic Checklist" in turns.calls[0][1]["input"]
    assert "draft" in turns.calls[1][1]["input"]
    cmd, kw = turns.calls[2]
    assert cmd[cmd.index("resume") + 1] == "id1" and "cite a source" in kw["input"]
    assert result["verdict"] == "pass" and result["repairs_done"] == 1
    assert json.loads((run / "harness_meta.json").read_text()) == result
    out = run / "outputs"
    assert "cite a source" in (out / "fix_log.md").read_text()
    assert (out / "RESULT.md").read_bytes() == b"revised"
    assert (out / "revisions/RESULT.0.md").read_bytes() == b"draft\r\n"
    assert json.loads((out / "audit.json").read_text())["sha256"] == hashlib.sha256(b"revised").hexdigest()
    assert verify_run(run)["files"] == 5
    (out / "data/table").write_bytes(b"changed")
    with pytest.raises(ValueError, match="SHA"):
        verify_run(run)


@pytest.mark.parametrize("cap,cost,count", [(0, 2, 4), (1, 1, 1), (2, 1, 2), (3, 1, 3), (2, None, 1)])
def test_budget_preserves_completed_report(settings, cap, cost, count):
    settings.policy.budget.per_request_usd = cap
    turns = Turns("draft", REPAIR, revise, PASS, cost=cost)
    result = run_research(settings, "question", run_exec=turns)
    assert len(turns.calls) == count
    report = Path(result["workdir"]) / "outputs/RESULT.md"
    assert report.read_text() == ("draft" if count < 3 else "revised")
    assert ("stop" in result) == bool(cap)
    assert verify_run(report.parents[1])["ok"]


@pytest.mark.parametrize("new", [None, "delete", b"", b" \n", b"\xff", b"\xef\xbb\xbf\r\n"])
def test_incomplete_repair_keeps_audited_report(settings, new):
    original = "Results and evidence\r\nData table\n".encode()

    def draft(run):
        (run / "outputs/RESULT.md").write_bytes(original)
        return "ready"

    def failed_save(run):
        report = run / "outputs/RESULT.md"
        if new == "delete":
            report.unlink()
        elif new is not None:
            report.write_bytes(new)
        return "Failed to save. Supplemental checks only."

    turns = Turns(draft, REPAIR, failed_save, PASS)
    result = run_research(settings, "question", max_repairs=2, run_exec=turns, export_wiki=True)
    run = Path(result["workdir"])
    out = run / "outputs"
    assert (out / "RESULT.md").read_bytes() == original
    assert (out / "revisions/RESULT.0.md").read_bytes() == original
    assert "Supplemental checks" in (out / "fix_log.md").read_text()
    assert json.loads((out / "audit.json").read_text())["verdict"] == "repair"
    assert result["verdict"] == "repair" and result["stop"] == "report_unchanged"
    assert result["repairs_done"] == 1 and "exported" not in result
    assert len(turns.calls) == 3
    assert verify_run(run)["ok"]


def test_repair_crash_restores_latest_revision(settings):
    def crash(run):
        (run / "outputs/RESULT.md").write_bytes(b"partial")
        raise RuntimeError("writer failed")

    turns = Turns("draft", REPAIR, revise, REPAIR, crash)
    with pytest.raises(RuntimeError, match="writer failed"):
        run_research(settings, "question", max_repairs=2, run_exec=turns)
    run = turns.calls[0][1]["cwd"]
    out = run / "outputs"
    assert (out / "RESULT.md").read_bytes() == b"revised"
    assert (out / "revisions/RESULT.0.md").read_bytes() == b"draft"
    assert (out / "revisions/RESULT.1.md").read_bytes() == b"revised"
    assert verify_run(run)["ok"]


def test_archives_survive_writer_changes_and_are_verified(settings):
    def rewrite(run):
        out = run / "outputs"
        (out / "revisions/RESULT.0.md").unlink()
        (out / "revisions/RESULT.1.md").write_bytes(b"overwritten")
        (out / "RESULT.md").write_bytes(b"complete")
        return "saved"

    turns = Turns("draft", REPAIR, revise, REPAIR, rewrite, PASS)
    result = run_research(settings, "question", max_repairs=2, run_exec=turns)
    run = Path(result["workdir"])
    out = run / "outputs"
    assert result["verdict"] == "pass" and result["repairs_done"] == 2
    assert (out / "RESULT.md").read_bytes() == b"complete"
    assert (out / "revisions/RESULT.0.md").read_bytes() == b"draft"
    assert (out / "revisions/RESULT.1.md").read_bytes() == b"revised"
    assert verify_run(run)["ok"]
    (out / "revisions/RESULT.0.md").write_bytes(b"changed later")
    with pytest.raises(ValueError, match="SHA"):
        verify_run(run)


@pytest.mark.parametrize("name", ["RESULT.0.md", "result.0.md"])
def test_repair_does_not_replace_unrelated_file(settings, tmp_path, name):
    if name != "RESULT.0.md":
        (tmp_path / name).touch()
        if not (tmp_path / "RESULT.0.md").exists():
            pytest.skip("case-sensitive filesystem")

    def draft(run):
        (run / "outputs/revisions").mkdir()
        (run / "outputs/revisions" / name).write_bytes(b"data")
        return "draft"

    turns = Turns(draft, REPAIR)
    with pytest.raises(ValueError, match="archive already exists"):
        run_research(settings, "question", run_exec=turns)
    run = turns.calls[0][1]["cwd"]
    assert (run / "outputs/revisions" / name).read_bytes() == b"data"
    assert verify_run(run)["ok"]


def test_archive_manifest_uses_actual_directory_name(settings):
    def draft(run):
        (run / "outputs/Revisions").mkdir()
        return "draft"

    turns = Turns(draft, REPAIR, revise, PASS)
    result = run_research(settings, "question", run_exec=turns)
    assert verify_run(result["workdir"])["ok"]


@pytest.mark.parametrize("no_audit", [True, False])
def test_no_export_without_pass(settings, no_audit):
    result = run_research(settings, "x", max_repairs=0, no_audit=no_audit,
                          export_wiki=True, run_exec=Turns("draft", REPAIR))
    assert result["verdict"] == ("unaudited" if no_audit else "repair")
    assert "exported" not in result


def test_dry_run_and_unknown_topic(settings):
    result = run_research(settings, "question", dry_run=True, run_exec=Turns())
    assert result["command"][-1] == "-" and not result["wiki"]
    assert not Path(result["workdir"]).parent.exists()
    with pytest.raises(ValueError):
        run_research(settings, "x", topic="unknown", run_exec=Turns())


@pytest.mark.parametrize("relative,base", [("outputs/RESULT.md", "."), ("outputs/other.md", "."),
                                            ("ordinary/paper.md", "ordinary")])
def test_audit_citation_base(settings, tmp_path, relative, base):
    run = tmp_path / "analysis"
    file = run / relative
    file.parent.mkdir(parents=True)
    file.write_text("report")
    for target in [file, run] if file.name == "RESULT.md" else [file]:
        turns = Turns(PASS)
        assert audit_report(settings, target, run_exec=turns)["verdict"] == "pass"
        assert turns.calls[0][1]["cwd"] == run / base
        assert not (file.parent / "audit.json").exists()


@pytest.mark.parametrize("zone", [True, False])
def test_reject_protected_sibling(settings, tmp_path, zone):
    (tmp_path / "outputs").mkdir()
    report = tmp_path / "outputs/RESULT.md"
    report.write_text("safe")
    sibling = str(tmp_path / "sensitive")
    if zone:
        settings.policy.data_zones = [dict(path=sibling)]
    else:
        settings.policy.private_paths = [sibling]
    with pytest.raises(ValueError, match="private"):
        audit_report(settings, report, run_exec=Turns())


def test_invalid_audit_fails_closed(settings):
    with pytest.raises(ValueError):
        run_research(settings, "question", run_exec=Turns("draft", '{"verdict":"pass"}'), export_wiki=True)


def test_cli_mock_and_malformed_log(settings, tmp_path, capsys):
    config = tmp_path / "settings.yaml"
    config.write_text(settings.model_dump_json())
    cli.main(["-c", str(config), "run", "test", "--json"])
    run = Path(json.loads(capsys.readouterr().out)["workdir"])
    cli.main(["verify", str(run)])
    cli.main(["-c", str(config), "audit", str(run), "--dry-run", "--json"])
    out = run / "outputs"
    log = out / "wiki_queries.jsonl"
    log.write_bytes(b'{"v":1}\n')
    data = json.loads((out / "manifest.json").read_text())
    data["sha256"][log.name] = hashlib.sha256(log.read_bytes()).hexdigest()
    (out / "manifest.json").write_text(json.dumps(data))
    with pytest.raises(ValueError):
        verify_run(run)


def test_verify_rejects_stale_audit_even_if_manifest_refreshed(settings):
    from labhq.verify import inventory

    run = Path(run_research(settings, "question")["workdir"])
    (run / "outputs/RESULT.md").write_text("changed")
    (run / "outputs/manifest.json").write_text(json.dumps({"sha256": inventory(run)}))
    with pytest.raises(ValueError, match="different report"):
        verify_run(run)


def test_audit_fails_if_report_changes_in_flight(settings, tmp_path):
    folder = tmp_path / "analysis"
    folder.mkdir()
    report = folder / "file.md"
    report.write_text("draft")

    def change(base):
        report.write_text("new draft")
        return PASS

    with pytest.raises(ValueError, match="changed"):
        audit_report(settings, report, run_exec=Turns(change))


def test_wiki_args_auto_approves_read_only_mcp():
    from labhq.codex_runner import wiki_args

    args = wiki_args("C:/cfg.yaml", "C:/run")
    assert 'mcp_servers.labhq_wiki.default_tools_approval_mode="approve"' in args
