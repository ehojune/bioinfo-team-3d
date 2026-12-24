import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from pydantic import ValidationError

from labhq import cli, codex_runner as runner
from labhq.adapters.owned import write_owned
from labhq.doctor import doctor
from labhq.path_guard import check_reference_path, scan_reference_dir
from labhq.private_paths import credential_path, mentioned_private_path, resolve_private_paths
from labhq.settings import Settings
from labhq.test_guard import _ORIGINAL_HOME


def test_init_legacy_and_isolation(tmp_path, capsys):
    cli.main(["init", "--dry-run"])
    config = Path.home() / ".labhq/labhq.yaml"
    assert not config.exists()
    cli.main(["init", "--yes"])
    assert "claude" not in config.read_text().lower()
    assert Settings.load().config_path == str(config.resolve())
    with pytest.raises(SystemExit):
        cli.main(["init", "--yes"])
    config.write_text("gateway: {}\nrunner: {state_dir: local, id: old}\nengines: {}\n")
    s = Settings.load()
    assert s.path(s.harness.state_dir) == config.parent / "local"
    assert s.codex.timeout_s == 7200 and s.policy.budget.per_request_usd is None
    with pytest.raises(RuntimeError, match="operator"):
        s.path(str(_ORIGINAL_HOME / ".labhq/forbidden"))
    with pytest.raises(ValidationError):
        Settings(harness=dict(max_repairs=4))


def test_discovery_and_shim_refusal(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "WINDOWS", True)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(runner.shutil, "which", lambda name: "codex.cmd")
    with pytest.raises(FileNotFoundError):
        runner.discover_codex()
    for i in (1, 2):
        exe = tmp_path / f"OpenAI/Codex/bin/{3-i}/codex.exe"
        exe.parent.mkdir(parents=True)
        exe.touch()
        os.utime(exe, (i, i))
    assert runner.discover_codex() == str(exe)


@pytest.mark.parametrize("windows", [True, False])
def test_registered_core_identity_is_local_to_windows_parent(monkeypatch, windows):
    monkeypatch.setattr(runner, "WINDOWS", windows)
    marker = "CODEX_WINDOWS_REGISTERED_CORE"
    monkeypatch.setenv(marker, "1")
    monkeypatch.setenv("CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY", "family")
    monkeypatch.setenv("LABHQ_TEST_VAR", "example")
    settings = Settings(codex={"env": {"LABEL": "$LABHQ_TEST_VAR"}})
    child = runner.environment(settings)
    assert (marker in child) == (not windows)
    assert os.environ[marker] == "1"
    assert child["CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY"] == "family"
    assert child["LABEL"] == "example"
    settings.codex.env[marker] = "explicit"
    assert runner.environment(settings)[marker] == "explicit"


def test_mcp_config_and_stdin(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "WINDOWS", True)
    root = tmp_path / "wiki"
    root.mkdir()
    config = tmp_path / "settings with spaces.yaml"
    s = Settings(codex=dict(bin="mock", effort="high", env=dict(EXAMPLE="set")),
                 runner=dict(reference_roots=[str(root)]),
                 wiki=dict(enabled=True, root=str(root), external_model_allowed=True))
    config.write_text(s.model_dump_json())
    s = Settings.load(config)
    prompt = "research\n" * 20000

    def fake(cmd, **kw):
        assert kw["input"] == prompt and kw["env"]["EXAMPLE"] == "set"
        assert prompt not in cmd and cmd[-1] == "-"
        assert 'windows.sandbox="unelevated"' in cmd
        assert 'model_reasoning_effort="high"' in cmd
        overrides = dict(arg.split("=", 1) for arg in cmd if arg.startswith("mcp_servers."))
        fields = {k.removeprefix("mcp_servers.labhq_wiki."): json.loads(v) for k, v in overrides.items()}
        assert fields == {"command": sys.executable, "args": ["-m", "labhq.tools.wiki_mcp"],
                          "env.LABHQ_CONFIG": str(config), "env.LABHQ_WORKDIR": str(tmp_path),
                          "default_tools_approval_mode": "approve"}
        events = [
            {"session_id": "session"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "intermediate"}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "final"}},
            {"type": "turn.completed", "usage": {"output_tokens": 5, "cost_usd": 0.25}},
        ]
        return subprocess.CompletedProcess(cmd, 0, "\n".join(map(json.dumps, events)))

    turn = runner.execute(s, tmp_path, prompt, run_exec=fake)
    assert turn["text"] == "final" and turn["session_id"] == "session"
    assert turn["usage"]["output_tokens"] == 5 and turn["cost_usd"] == 0.25
    assert "labhq_wiki" not in str(runner.command(s, tmp_path, schema="schema"))
    s.wiki.external_model_allowed = False
    assert "labhq_wiki" not in str(runner.command(s, tmp_path))
    s.wiki.external_model_allowed = True
    s.policy.data_zones = [{"path": str(root)}]
    assert "labhq_wiki" not in str(runner.command(s, tmp_path))


def test_doctor(monkeypatch, capsys):
    monkeypatch.setattr(runner.shutil, "which", lambda name: str(Path.home() / "codex.exe"))

    def fake(cmd, **kwargs):
        assert cmd[1:] == ["login", "status"]
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake)
    cli.main(["doctor", "--json"])
    assert json.loads(capsys.readouterr().out)["login"]["status"] == "ok"
    monkeypatch.setattr(runner.shutil, "which", lambda name: None)
    assert doctor(Settings())["codex"]["status"] == "error"


def test_private_and_zone_guards(tmp_path):
    s = Settings(runner=dict(reference_roots=[str(tmp_path)]))
    assert credential_path("project/.ssh/id") and credential_path("credentials.md")
    assert mentioned_private_path("see ~/.ssh/id", resolve_private_paths(s).paths)
    s.policy.data_zones = [dict(path=str(tmp_path / "raw"))]
    with pytest.raises(ValueError, match="restricted"):
        check_reference_path(str(tmp_path), s)
    with pytest.raises(ValueError, match="outside"):
        check_reference_path(str(tmp_path.parent), s)
    folder = tmp_path / "refs"
    (folder / "sub").mkdir(parents=True)
    assert scan_reference_dir(folder, [], 1, 0)
    assert scan_reference_dir(folder, [], 0, 1)
    assert not scan_reference_dir(folder, [], 1, 1)


def test_hard_link_is_not_written_through(tmp_path):
    original = tmp_path / "original"
    original.write_text("secret")
    target = tmp_path / "report"
    os.link(original, target)
    write_owned(tmp_path, "report", "new")
    assert original.read_text() == "secret"
    assert target.read_text() == "new"


def test_legacy_secret_paths_are_still_private(tmp_path):
    config = tmp_path / "old.yaml"
    config.write_text("gateway: {state_dir: old-state}\ngithub: {token_file: secret-key}\n")
    paths = resolve_private_paths(Settings.load(config)).paths
    assert str(tmp_path / "old-state") in paths
    assert str(tmp_path / "secret-key") in paths


@pytest.mark.parametrize("flag", ["--yolo", "--add-dir", "--sandbox=workspace-write", "-C"])
def test_extra_args_cannot_change_audit_boundary(flag, tmp_path):
    settings = Settings(codex=dict(bin="mock", extra_args=[flag]))
    with pytest.raises(ValueError):
        runner.command(settings, tmp_path, schema="schema")


def test_reject_partial_stream():
    with pytest.raises(RuntimeError, match="Incomplete"):
        runner.parse_events('{"type":"item.completed","item":{"type":"agent_message","text":"partial"}}')
