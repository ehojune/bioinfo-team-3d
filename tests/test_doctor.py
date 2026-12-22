import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace
import pytest
from labhq import doctor
from labhq.adapters import codex as codex_mod
from labhq.settings import DataZone, Settings
from labhq.registry import Registry
from tests.support.time_proxy import RuntimeProxy


@pytest.fixture(autouse=True)
def _ready_paper2agent(monkeypatch):
    # These tests isolate the other doctor checks; real install/fix/visibility is covered in
    # test_paper2agent_required.py with a temporary staff home and the actual collect() path.
    monkeypatch.setattr(doctor, "_paper2agent_row", lambda *a, **kw: doctor._row(
        "staff", "paper2agent", "ok", "test installation ready", ""))


def _settings(tmp_path):
    agents = tmp_path / "agents" / "core"
    agents.mkdir(parents=True)
    (agents / "worker.yaml").write_text("id: worker\nname: Worker\nrole: test\nengine: claude_code\n", encoding="utf-8")
    return Settings.model_validate({"runner": {"state_dir": str(tmp_path / "state"),
                                               "workspace_root": str(tmp_path / "runs"),
                                               "agents_dir": str(agents.parent)},
                                    "gateway": {"state_dir": str(tmp_path / "gateway")},
                                    "hpc": {"scheduler": "none"}})


@pytest.mark.parametrize("code,output,status", [(0, "DENY", "warn"), (0, "CLEAR", "ok"),
                                                 (1, "error", "warn"), (None, "", "warn")])
def test_workspace_acl_check_is_read_only_and_reports_unknown(tmp_path, monkeypatch, code, output, status):
    settings = _settings(tmp_path)
    root = settings.path(settings.runner.workspace_root)
    root.mkdir()
    monkeypatch.setattr(doctor, "os", RuntimeProxy(doctor.os, name="nt"))
    calls = []
    def probe(argv, env):
        calls.append((argv, env))
        return code, output
    monkeypatch.setattr(doctor, "_probe", probe)
    row = doctor._workspace_sandbox_acl_row(settings)
    assert row["status"] == status
    assert calls[0][1]["LABHQ_ACL_CHECK_PATH"] == str(root)
    assert "Get-Acl" in calls[0][0][-1] and "Set-Acl" not in calls[0][0][-1]
    assert str(root) not in str(row)
    if output == "DENY":
        assert "runner.workspace_root" in row["hint"]


@pytest.mark.parametrize("network,dry_run", [(False, False), (True, True)])
def test_inbox_doctor_skips_network_without_opt_in(tmp_path, monkeypatch, network, dry_run):
    import httpx
    monkeypatch.setattr(httpx, "Client", lambda **kw: pytest.fail("unexpected connection"))
    assert doctor._runner_inbox_rows(_settings(tmp_path), network=network, dry_run=dry_run)[0]["status"] == "skip"


@pytest.mark.parametrize("outcome", ["empty", "held", "unreachable", "old_server", "malformed"])
def test_inbox_doctor_only_reads_and_never_exposes_credentials(tmp_path, monkeypatch, outcome):
    import httpx
    s = _settings(tmp_path)
    s.gateway.client_token = "PRIVATE_CLIENT_TOKEN"
    requests = []
    def handle(request):
        requests.append(request)
        assert request.method == "GET" and request.url.path == "/api/runner-inbox"
        assert request.headers["Authorization"] == "Bearer PRIVATE_CLIENT_TOKEN"
        if outcome == "unreachable":
            raise httpx.ConnectError("PRIVATE_CLIENT_TOKEN", request=request)
        rows = [{"runner_id": "runner", "incarnation": "new", "seq": 3, "state": "failed",
                 "error": "storage_interrupted", "action": "retry", "current_generation": True,
                 "recovery_path": "/api/runner-inbox/3/retry?runner_id=runner&incarnation=new"},
                {"runner_id": "runner", "incarnation": "old", "seq": 2, "state": "blocked",
                 "error": "ask_start_unknown", "action": None, "current_generation": False}]
        return httpx.Response(404 if outcome == "old_server" else 200,
                              json={} if outcome == "malformed" else rows if outcome == "held" else [])
    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    result = doctor._runner_inbox_rows(s, network=True, dry_run=False)
    assert len(requests) == 1
    assert "PRIVATE_CLIENT_TOKEN" not in json.dumps(result)
    if outcome == "held":
        assert "curl -X POST" in result[0]["hint"] and "/3/retry?runner_id=runner&incarnation=new" in result[0]["hint"]
        assert "old generation" in result[1]["detail"] and "curl" not in result[1]["hint"]
    else:
        assert result[0]["status"] == ("ok" if outcome == "empty" else "warn")


@pytest.mark.parametrize("url", ["ws://192.0.2.1:8787", "ws://gateway.example:8787"])
def test_inbox_doctor_never_sends_client_token_over_remote_plaintext(tmp_path, monkeypatch, url):
    import httpx
    s = _settings(tmp_path)
    s.gateway.url = url
    monkeypatch.setattr(httpx, "Client", lambda **kw: pytest.fail("client token would leave loopback without TLS"))
    rows = doctor._runner_inbox_rows(s, network=True, dry_run=False)
    assert rows[0]["status"] == "warn" and "wss://" in rows[0]["hint"]


@pytest.mark.parametrize("path", ["/api/runner-inbox/1/retry?runner_id=$(touch%20bad)&legacy=true",
                                  "/api/runner-inbox/1/retry?runner_id=`id`&legacy=true"])
def test_inbox_doctor_rejects_shell_substitution_in_recovery_path(tmp_path, monkeypatch, path):
    import httpx
    client = httpx.Client
    def handle(request):
        return httpx.Response(200, json=[{"runner_id": "runner", "incarnation": "new", "seq": 1,
            "state": "failed", "action": "retry", "current_generation": True, "recovery_path": path}])
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    rows = doctor._runner_inbox_rows(_settings(tmp_path), network=True, dry_run=False)
    assert "curl" not in rows[0]["hint"]


@pytest.mark.parametrize("url", ["ws://127.0.0.2:8787", "ws://localhost:8787", "ws://[::1]:8787",
                                 "wss://gateway.example:8787"])
def test_inbox_doctor_accepts_loopback_or_tls_without_following_redirects(tmp_path, monkeypatch, url):
    import httpx
    s = _settings(tmp_path)
    s.gateway.url = url
    s.gateway.client_token = "PRIVATE_CLIENT_TOKEN"
    requests = []
    def handle(request):
        requests.append(request)
        assert request.url.scheme == ("https" if url.startswith("wss:") else "http")
        return httpx.Response(302, headers={"Location": "http://untrusted.example/api/runner-inbox"})
    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    rows = doctor._runner_inbox_rows(s, network=True, dry_run=False)
    assert len(requests) == 1 and rows[0]["status"] == "warn"
    assert "PRIVATE_CLIENT_TOKEN" not in json.dumps(rows)


def test_doctor_reads_custom_contract_roster(tmp_path):
    settings = _settings(tmp_path)
    settings.runner.contract_dir = str(tmp_path / "instance-contracts")
    folder = tmp_path / "instance-contracts"
    folder.mkdir()
    (folder / "facilities.yaml").write_text(
        "id: facilities\nname: Facilities\nrole: test\nengine: mock\n"
        "employment: contract\ncontract:\n  hired_at: 1\n  expires_at: 9999999999\n  status: active\n",
        encoding="utf-8",
    )
    assert {a.id for a in doctor._roster(settings)} == {"worker", "facilities"}


@pytest.mark.parametrize("content", ["not: [valid", "id: invalid\nengine: unsupported\n"])
def test_doctor_custom_contract_preserves_yaml_errors(tmp_path, content):
    import yaml

    settings = _settings(tmp_path)
    settings.runner.contract_dir = str(tmp_path / "contracts")
    folder = tmp_path / "contracts"
    folder.mkdir()
    path = folder / "invalid.yaml"
    path.write_text(content, encoding="utf-8")
    before = path.read_bytes(), path.stat().st_mtime_ns
    with pytest.raises((ValueError, yaml.YAMLError)):
        doctor._roster(settings)
    with pytest.raises((ValueError, yaml.YAMLError)):
        Registry(tmp_path / "agents", tmp_path / "talent", folder).load()
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert not (tmp_path / "talent").exists()


def test_doctor_missing_custom_directory_does_not_fall_back_or_create_it(tmp_path):
    settings = _settings(tmp_path)
    settings.runner.contract_dir = str(tmp_path / "missing")
    _write_roster_agent(tmp_path / "agents" / "contract", "ignored.yaml", "ignored", expires_at=9999999999)
    assert [a.id for a in doctor._roster(settings)] == ["worker"]
    assert not (tmp_path / "missing").exists()


def _write_roster_agent(folder, filename, agent_id, *, employment="contract", status="active", expires_at=200,
                        name=None, contract=True):
    import yaml

    folder.mkdir(parents=True, exist_ok=True)
    data = {"id": agent_id, "name": name or agent_id, "role": "synthetic", "engine": "mock",
            "employment": employment}
    if contract:
        data["contract"] = {"hired_at": 1, "expires_at": expires_at, "status": status}
    (folder / filename).write_text(yaml.safe_dump(data), encoding="utf-8")


@pytest.mark.parametrize("custom", [False, True])
def test_doctor_roster_matches_registry_without_archiving(tmp_path, monkeypatch, custom):
    import labhq.doctor as doctor_module
    import labhq.registry as registry_module

    for module in (doctor_module, registry_module):
        monkeypatch.setattr(module, "time", RuntimeProxy(module.time, time=lambda: 100))
    settings = _settings(tmp_path)
    base = tmp_path / "agents"
    folder = tmp_path / "custom" if custom else base / "contract"
    if custom:
        settings.runner.contract_dir = str(folder)
        _write_roster_agent(base / "contract", "ignored.yaml", "ignored")
    _write_roster_agent(base / "core", "a.yaml", "duplicate", name="core")
    _write_roster_agent(folder, "a.yaml", "duplicate", name="first contract")
    _write_roster_agent(folder, "z.yaml", "duplicate", name="last contract")
    _write_roster_agent(folder, "expired-duplicate.yaml", "worker", expires_at=99)
    _write_roster_agent(folder, "active.yaml", "active")
    _write_roster_agent(folder, "probation.yaml", "probation", status="probation")
    _write_roster_agent(folder, "boundary.yaml", "boundary", expires_at=100)
    _write_roster_agent(folder, "expired.yaml", "expired", expires_at=99)
    _write_roster_agent(folder, "status-expired.yaml", "status_expired", status="expired")
    _write_roster_agent(folder, "archived.yaml", "archived", status="archived")
    _write_roster_agent(folder, "missing.yaml", "missing", contract=False)
    # Runner treats employment as authoritative, even if a core agent has stale contract metadata.
    _write_roster_agent(base / "core", "core-meta.yaml", "core_meta", employment="core", expires_at=1)
    (folder / "_disabled.yaml").write_text("not: [valid", encoding="utf-8")

    def snapshot(root):
        return {str(p.relative_to(root)): (p.is_dir(), p.stat().st_mtime_ns,
                                          p.read_bytes() if p.is_file() else None)
                for p in root.rglob("*")}

    before = snapshot(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(Registry, "load", lambda *a: pytest.fail("doctor must not call Registry.load"))
        patch.setattr(Registry, "_archive", lambda *a: pytest.fail("doctor must not archive"))
        actual = doctor._roster(settings)
    assert snapshot(tmp_path) == before
    assert {a.id for a in actual} == {"duplicate", "active", "probation", "boundary", "core_meta"}
    assert next(a.name for a in actual if a.id == "duplicate") == "last contract"

    # Compare against the real lifecycle loader on a disposable copy, leaving doctor inputs intact.
    shutil.copytree(base, tmp_path / "runner-agents")
    runner_contract = None
    if custom:
        runner_contract = tmp_path / "runner-contracts"
        shutil.copytree(folder, runner_contract)
    reg = Registry(tmp_path / "runner-agents", tmp_path / "talent", runner_contract)
    reg.load()
    assert [a.model_dump() for a in actual] == [a.model_dump() for a in reg.agents.values()]
    assert any((tmp_path / "talent").glob("*/contract.yaml"))


@pytest.mark.parametrize("force_engine", [None, "mock"])
def test_doctor_checks_custom_contract_effective_engine_readonly(tmp_path, monkeypatch, force_engine):
    from labhq.runner import daemon

    settings = _settings(tmp_path)
    settings.runner.force_engine = force_engine
    settings.runner.contract_dir = str(tmp_path / "custom")
    (tmp_path / "agents" / "core" / "worker.yaml").unlink()
    _write_roster_agent(tmp_path / "custom", "facilities.yaml", "facilities", expires_at=9999999999)
    path = tmp_path / "custom" / "facilities.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("engine: mock", "engine: codex"), encoding="utf-8")
    before = {p.relative_to(tmp_path): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
              for p in tmp_path.rglob("*")}
    # Resolve to an existing fixture file; no executable or real CLI probe is run.
    executable = path
    monkeypatch.setattr(doctor, "_resolve_command", lambda *a: [str(executable)])
    monkeypatch.setattr(doctor.shutil, "which", lambda *a, **kw: None)
    monkeypatch.setattr(doctor, "_probe", lambda *a, **kw: pytest.fail("real CLI probe forbidden"))
    monkeypatch.setattr(doctor.subprocess, "Popen", lambda *a, **kw: pytest.fail("subprocess forbidden"))
    monkeypatch.setattr(doctor, "_network_check", lambda *a: pytest.fail("network forbidden"))
    for name in ("_memory_limit_row", "_research_row", "_bioinfo_row", "_github_token_row",
                 "_private_paths_row", "_alphagenome_row", "_paper2agent_row"):
        monkeypatch.setattr(doctor, name, lambda *a, **kw: doctor._row("fixture", "mock", "ok", "", ""))
    for name in ("_semantic_device_rows", "_instance_rows", "_disk_rows", "_sandbox_homes_row", "_sandbox_version_rows"):
        monkeypatch.setattr(doctor, name, lambda *a, **kw: [])
    monkeypatch.setattr(doctor, "_claude_staff_row", lambda *a: None)
    monkeypatch.setattr(doctor, "_python3_alias_row", lambda: None)
    checked = []
    monkeypatch.setattr(doctor, "_adapter_check", lambda s, a: checked.append((a.id, a.engine.value)))
    from labhq.knowledge import recall
    monkeypatch.setattr(recall, "health", lambda s: {"available": True, "count": 0, "last_success": None,
                                                   "fallback": None})
    report = doctor.collect(settings, dry_run=True, require_roster=True)
    assert checked == [("facilities", force_engine or "codex")]
    assert any(r["group"] == "staff" and r["name"] == "facilities" for r in report["checks"])
    assert {p.relative_to(tmp_path): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for p in tmp_path.rglob("*")} == before

    reg = Registry(tmp_path / "agents", tmp_path / "talent", tmp_path / "custom")
    reg.load()
    monkeypatch.setattr(daemon, "adapter_preflight_error", lambda *a: None)
    runner = SimpleNamespace(registry=reg, s=settings, ws_root=tmp_path / "runs")
    assert [(a["id"], a["engine"]) for a in daemon.Runner.roster(runner)] == checked






@pytest.mark.parametrize("empty_roster", [False, True])
def test_invalid_force_engine_is_failure_and_doctor_finishes(tmp_path, monkeypatch, empty_roster):
    settings = _settings(tmp_path)
    settings.runner.force_engine = "mok"
    if empty_roster:
        (tmp_path / "agents" / "core" / "worker.yaml").unlink()
    monkeypatch.setattr(doctor.shutil, "which", lambda *a, **kw: None)
    result = doctor.collect(settings)
    row = next(r for r in result["checks"] if r["name"] == "runner.force_engine")
    assert row["status"] == "fail"
    assert any(r["group"] == "data" for r in result["checks"])
    assert doctor.save(result, settings).is_file()


def test_doctor_offline_missing_tools_and_manifest(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    monkeypatch.setattr(doctor, "_network_check", lambda url: (_ for _ in ()).throw(AssertionError("network")))
    monkeypatch.setattr(doctor, "_resolve_command", lambda cmd, env, engine: cmd)
    monkeypatch.setattr(doctor.shutil, "which", lambda *a, **kw: None)
    result = doctor.collect(settings)
    assert result["summary"]["fail"] == 0
    data_rows = [row for row in result["checks"] if row["group"] == "data"]
    assert len(data_rows) == 1 and data_rows[0]["status"] == "skip"
    assert any(row["name"] == "worker" and row["status"] == "warn" for row in result["checks"])
    path = doctor.save(result, settings)
    assert path == tmp_path / "state" / "capabilities.json"
    assert json.loads(path.read_text(encoding="utf-8")) == result
    assert "worker" in doctor.render(result)


@pytest.mark.parametrize("same_account,expected", [
    (True, "warn"),
    (False, "skip"),  # an owner mismatch alone is not proof of isolation (#304 review)
    (None, "skip"),
])
def test_doctor_compares_runner_with_config_owner(tmp_path, monkeypatch, same_account, expected):
    settings = _settings(tmp_path)
    config = tmp_path / "labhq.yaml"
    config.write_text("gateway: {}\n", encoding="utf-8")
    settings.config_path = str(config)
    monkeypatch.setattr(doctor, "_config_owner_is_current_user", lambda path: same_account)
    monkeypatch.setattr(doctor.shutil, "which", lambda *a, **kw: None)

    result = doctor.collect(settings)

    row = next(r for r in result["checks"] if r["name"] == "runner account isolation")
    assert row["status"] == expected
    assert "docs/runner-account.md" in row["hint"]
    assert result["summary"]["fail"] == 0


def test_doctor_warns_about_parent_session_markers_and_pi_skills(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    for key in [k for k in os.environ if k.upper().startswith(("CLAUDE_", "CLAUDECODE"))]:
        monkeypatch.delenv(key)  # an agent session already carries its own markers; count only the two below
    monkeypatch.setenv("CLAUDE_CODE_CHILD_SESSION", "1")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "not-reported")
    monkeypatch.setattr(doctor.shutil, "which", lambda *a, **kw: None)
    result = doctor.collect(settings)
    checks = {row["name"]: row for row in result["checks"]}
    assert checks["claude_parent_session_env"]["status"] == "warn"
    assert "2" in checks["claude_parent_session_env"]["detail"]
    assert "not-reported" not in json.dumps(result)
    assert checks["codex_user_skills_leak"]["status"] == "ok"
    assert checks["codex_user_skills_leak"]["detail"] == "직원 세션이 PI 개인 skill·규칙을 읽을 수 있음"


def test_doctor_checks_only_roster_engines_and_prints_readiness(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    executable = tmp_path / "claude.exe"
    executable.touch()
    resolved = []

    def resolve(command, env, engine):
        resolved.append(engine)
        return [str(executable)]

    monkeypatch.setattr(doctor, "_resolve_command", resolve)
    monkeypatch.setattr(doctor, "_probe", lambda argv, env: (0, "version 2.1.289"))
    monkeypatch.setattr(doctor.shutil, "which", lambda *a, **kw: None)

    result = doctor.collect(settings)

    assert resolved == ["claude_code"]
    assert {row["name"] for row in result["checks"] if row["group"] == "engine"} == {"claude_code"}
    network_rows = [row for row in result["checks"] if row["group"] == "data"]
    assert len(network_rows) == 1 and network_rows[0]["status"] == "skip"
    assert doctor.render(result).endswith("실행 준비: 예")


def test_doctor_readiness_rejects_an_empty_roster(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    (tmp_path / "agents" / "core" / "worker.yaml").unlink()
    monkeypatch.setattr(doctor.shutil, "which", lambda *a, **kw: None)

    lines = doctor.render(doctor.collect(settings)).splitlines()

    assert lines[-2] == "실행 준비: 아니오"
    assert lines[-1] == "이유: 활성 직원 0명"


def test_doctor_readiness_rejects_a_missing_roster_engine_executable(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    monkeypatch.setattr(doctor, "_resolve_command", lambda command, env, engine: [str(tmp_path / "missing.exe")])
    monkeypatch.setattr(doctor.shutil, "which", lambda *a, **kw: None)

    lines = doctor.render(doctor.collect(settings)).splitlines()

    assert lines[-2] == "실행 준비: 아니오"
    assert lines[-1] == "이유: roster engine 실행 파일 없음: claude_code"


def test_doctor_readiness_refuses_a_cli_command_the_runner_cannot_resolve(tmp_path, monkeypatch):
    """#501 review: a .cmd shim on PATH that _resolve_command refuses must not read as ready."""
    settings = _settings(tmp_path)
    (tmp_path / "agents" / "core" / "worker.yaml").write_text(
        "id: worker\nname: Worker\nrole: test\nengine: cli\ncli:\n  command: [lab-agent, run]\n", encoding="utf-8")
    monkeypatch.setattr(doctor.shutil, "which", lambda *a, **kw: "C:/tools/lab-agent.cmd")

    def refuse(command, env, engine):
        raise ValueError("not a standard npm shim")

    monkeypatch.setattr(doctor, "_resolve_command", refuse)
    assert doctor.collect(settings)["readiness"]["ready"] is False


def test_doctor_readiness_accepts_cli_command_on_configured_path(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    (tmp_path / "agents" / "core" / "worker.yaml").write_text(
        "id: worker\nname: Worker\nrole: test\nengine: cli\n"
        "cli:\n  command: [lab-agent, run]\n  env:\n    PATH: /configured/bin\n",
        encoding="utf-8",
    )
    seen = []

    def which(name, path=None):
        seen.append((name, path))
        return "/configured/bin/lab-agent" if name == "lab-agent" and path == "/configured/bin" else None

    monkeypatch.setattr(doctor.shutil, "which", which)

    result = doctor.collect(settings)

    assert ("lab-agent", "/configured/bin") in seen
    assert result["readiness"] == {"ready": True, "reasons": []}
    assert doctor.render(result).endswith("실행 준비: 예")


def test_doctor_dry_run_summarizes_login_skips_once(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    executable = tmp_path / "claude.exe"
    executable.touch()
    monkeypatch.setattr(doctor, "_resolve_command", lambda command, env, engine: [str(executable)])
    monkeypatch.setattr(doctor.shutil, "which", lambda *a, **kw: None)

    result = doctor.collect(settings, dry_run=True)

    login_rows = [row for row in result["checks"] if row["group"] == "login"]
    assert len(login_rows) == 1
    assert login_rows[0]["status"] == "skip" and "dry-run" in login_rows[0]["detail"]


def test_doctor_readiness_summary_counts_failures():
    manifest = {"checks": [{"group": "config", "name": "file", "status": "fail",
                             "detail": "missing", "hint": "set it"}],
                "summary": {"ok": 0, "warn": 0, "fail": 1, "skip": 0}}
    assert doctor.render(manifest).endswith("실행 준비: 아니오(fail 1건)")


def test_doctor_uses_runner_resolution_and_prefix_args(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    settings.engines.claude_code.bin = "node"
    settings.engines.claude_code.prefix_args = ["cli.js"]
    calls = []

    def resolve(cmd, env, engine):
        calls.append((engine, cmd))
        return [str(tmp_path / "node.exe"), *cmd[1:]]

    (tmp_path / "node.exe").touch()
    monkeypatch.setattr(doctor, "_resolve_command", resolve)
    monkeypatch.setattr(doctor, "_probe", lambda argv, env: (0, "version 2.1.289"))
    monkeypatch.setattr(doctor.shutil, "which", lambda *a, **kw: None)
    doctor.collect(settings)
    assert ("claude_code", ["node", "cli.js"]) in calls


def test_doctor_reuses_plugin_preflight_and_detects_windows_refusal(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    agent = tmp_path / "agents" / "core" / "worker.yaml"
    agent.write_text("id: worker\nname: Worker\nrole: test\nengine: claude_code\n"
                     "plugin_dirs: ['${TEST_PLUGIN_DIR}']\nallow_skills: true\n"
                     "required_skills: ['bioinfo:run']\n", encoding="utf-8")
    settings.policy.data_zones = [DataZone(path="/restricted", level="restricted")]
    from types import SimpleNamespace
    from labhq.runner import daemon
    monkeypatch.setattr(daemon, "os", SimpleNamespace(name="nt"))
    monkeypatch.delenv("TEST_PLUGIN_DIR", raising=False)
    monkeypatch.setattr(doctor.shutil, "which", lambda *a, **kw: None)
    result = doctor.collect(settings)
    checks = {(r["group"], r["name"]): r for r in result["checks"]}
    assert checks["config", "restricted data zones"]["status"] == "fail"
    assert "TEST_PLUGIN_DIR is not set" == checks["plugin", "worker"]["detail"]
    assert result["summary"]["fail"] == 1


def test_network_only_when_requested(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    called = []
    monkeypatch.setattr(doctor, "_network_check", lambda url: called.append(url) or True)
    monkeypatch.setattr(doctor.shutil, "which", lambda *a, **kw: None)
    monkeypatch.setattr(doctor, "_runner_inbox_rows", lambda *a, **kw: [])
    result = doctor.collect(settings, network=True)
    assert called == list(doctor.SOURCES.values())
    assert all(r["status"] == "ok" for r in result["checks"] if r["group"] == "data")


def test_inaccessible_shim_and_home_path_do_not_crash_or_leak(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    monkeypatch.setattr(doctor, "_resolve_command", lambda *a: (_ for _ in ()).throw(PermissionError()))
    monkeypatch.setattr(doctor.shutil, "which", lambda *a, **kw: None)
    result = doctor.collect(settings)
    assert result["summary"]["fail"] == 0
    assert all(r["status"] == "warn" for r in result["checks"] if r["group"] == "engine")
    shown = doctor._safe_path(doctor.Path.home() / f"folder-{doctor.Path.home().name}" / "config.yaml")
    assert doctor.Path.home().name not in shown
    assert shown.startswith("~/")


def test_manifest_refuses_repository_state_dir(tmp_path):
    settings = _settings(tmp_path)
    settings.runner.state_dir = str(doctor.Path(__file__).resolve().parents[1] / "state")
    with pytest.raises(OSError, match="outside the repository"):
        doctor.save({"checks": []}, settings)


@pytest.mark.parametrize("case,expected", [
    ("readable", "fail"), ("traversable", "fail"), ("unc", "fail"),
    ("override", "warn"), ("denied", "ok"), ("absent", "ok"),
])
def test_doctor_reuses_posix_data_guard(tmp_path, monkeypatch, case, expected):
    import os
    from types import SimpleNamespace
    from labhq.runner import daemon

    settings = _settings(tmp_path)
    zone = tmp_path / "restricted"
    zone.mkdir()
    settings.policy.data_zones = [DataZone(path="//test-host/share" if case == "unc" else str(zone))]
    settings.policy.allow_runner_read_restricted = case == "override"
    guard_os = SimpleNamespace(name="posix", R_OK=os.R_OK, X_OK=os.X_OK,
                               path=SimpleNamespace(exists=lambda p: case != "absent", isdir=lambda p: True),
                               access=lambda p, mode: case in ("readable", "override") or
                               (case == "traversable" and mode == os.X_OK))

    def listdir(path):
        raise PermissionError()

    guard_os.listdir = listdir
    # Patch only the guard module's view, keeping pathlib on the host OS.
    monkeypatch.setattr(daemon, "os", guard_os)
    monkeypatch.setattr(doctor.shutil, "which", lambda *a, **kw: None)
    result = doctor.collect(settings)
    row = next(r for r in result["checks"] if r["name"] == "restricted data zones")
    assert row["status"] == expected
    assert str(zone) not in json.dumps(result)
    assert not list((tmp_path / "state").glob("*.sqlite3"))


def test_doctor_runs_staff_adapter_preflight_with_engine_environment(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    (tmp_path / "agents" / "core" / "worker.yaml").write_text(
        "id: worker\nname: Worker\nrole: test\nengine: codex\n", encoding="utf-8")
    config = tmp_path / "staff-config"
    config.mkdir()
    (config / "AGENTS.md").write_text("global instructions", encoding="utf-8")
    settings.engines.codex.env = {"CODEX_HOME": str(config)}
    monkeypatch.setattr(doctor.shutil, "which", lambda *a, **kw: "available")
    monkeypatch.setattr(doctor, "_resolve_command", lambda cmd, env, engine: cmd)
    monkeypatch.setattr(doctor, "_probe", lambda argv, env: (0, "version 1.2.3"))
    result = doctor.collect(settings)
    row = next(r for r in result["checks"] if r["group"] == "staff" and r["name"] == "worker")
    assert row["status"] == "fail" and "AGENTS.md" in row["detail"]
    assert "CODEX_HOME" in row["hint"] and "codex login" in row["hint"]
    assert str(config) not in json.dumps(result)
    settings.engines.codex.allow_global_agents_md = True
    result = doctor.collect(settings)
    assert next(r for r in result["checks"] if r["group"] == "staff" and r["name"] == "worker")["status"] == "ok"


def test_doctor_names_missing_codex_elevated_setup_without_starting_it(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_mod, "_is_windows", lambda: True)
    settings = _settings(tmp_path)
    (tmp_path / "agents" / "core" / "worker.yaml").write_text(
        "id: worker\nname: Worker\nrole: test\nengine: codex\n", encoding="utf-8")
    staff_home = tmp_path / "codex-staff"
    staff_home.mkdir()
    (staff_home / "auth.json").write_text("{}", encoding="utf-8")
    settings.engines.codex.env = {"CODEX_HOME": str(staff_home)}
    monkeypatch.setattr(doctor.shutil, "which", lambda *a, **kw: "available")
    monkeypatch.setattr(doctor, "_resolve_command", lambda cmd, env, engine: cmd)
    monkeypatch.setattr(doctor, "_probe", lambda argv, env: (0, "version 1.2.3"))

    result = doctor.collect(settings)

    row = next(r for r in result["checks"] if r["group"] == "staff" and r["name"] == "worker")
    assert row["status"] == "fail"
    assert "elevated sandbox setup" in row["detail"] and "setup_marker.json" in row["detail"]
    assert "대화형" in row["hint"] and "elevated sandbox setup" in row["hint"]


def test_doctor_shows_enabled_dev_log_target_and_exit_conditions(tmp_path, monkeypatch):
    import httpx

    settings = _settings(tmp_path)
    settings.dev_log.repo = "records/private"
    monkeypatch.setenv(settings.github.token_env, "test-token")
    monkeypatch.setattr(doctor.shutil, "which", lambda *a, **kw: None)
    result = doctor.collect(settings, github_transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"private": True})))
    row = next(r for r in result["checks"] if r["name"] == "dev log")
    assert row["status"] == "ok"
    assert "records/private" in row["detail"]
    assert "v1.0" in row["detail"] and "20" in row["detail"] and "#69" in row["detail"]


@pytest.mark.parametrize("case", ["group_missing", "runner_group", "user_missing", "user_group"])
def test_doctor_reuses_submit_prefix_account_guard(tmp_path, monkeypatch, case):
    import sys
    from types import SimpleNamespace
    from labhq.runner import daemon

    settings = _settings(tmp_path)
    settings.hpc.submit_prefix = ["sudo"]
    settings.hpc.job_group, settings.hpc.user = "test-group", "test-user"

    def group(name):
        if case == "group_missing":
            raise KeyError(name)
        return SimpleNamespace(gr_gid=42)

    def user(name):
        if case == "user_missing":
            raise KeyError(name)
        return SimpleNamespace(pw_gid=42)

    monkeypatch.setitem(sys.modules, "grp", SimpleNamespace(getgrnam=group))
    monkeypatch.setitem(sys.modules, "pwd", SimpleNamespace(getpwnam=user))
    monkeypatch.setattr(daemon, "os", SimpleNamespace(name="posix", getgid=lambda: 7 if case == "runner_group" else 42,
                        getgroups=lambda: [], getgrouplist=lambda *a: [] if case == "user_group" else [42]))
    monkeypatch.setattr(doctor.shutil, "which", lambda *a, **kw: None)
    result = doctor.collect(settings)
    row = next(r for r in result["checks"] if r["name"] == "HPC job group")
    assert row["status"] == "fail"
    assert "test-user" not in json.dumps(result) and "test-group" not in json.dumps(result)
    assert not list((tmp_path / "state").glob("*.sqlite3"))


@pytest.mark.parametrize("missing,status", [(None, "ok"), ("sacct", "warn"), ("scancel", "warn")])
def test_doctor_checks_slurm_commands(tmp_path, monkeypatch, missing, status):
    settings = _settings(tmp_path)
    settings.hpc.scheduler = "slurm"
    tools = {"sbatch", "squeue", "sacct", "scancel"} - {missing}
    monkeypatch.setattr(doctor.shutil, "which", lambda name, **kw: name if name in tools else None)
    result = doctor.collect(settings)
    row = next(r for r in result["checks"] if r["name"] == "scheduler")
    assert row["status"] == status
    assert row["detail"].startswith("slurm; local sbatch/squeue/sacct/scancel ")
    assert result["runner_capabilities"]["scheduler"] == "slurm" and result["runner_capabilities"]["hpc_tools"]


@pytest.mark.parametrize("current,expected", [
    ("labhq-runner", "ok"), (r"PC\labhq-runner", "ok"), (r"OTHERPC\labhq-runner", "warn"), ("pi", "warn"), (None, "skip"),
])
def test_doctor_checks_the_named_runner_account(tmp_path, monkeypatch, current, expected):
    settings = _settings(tmp_path)
    settings.runner.os_account = "labhq-runner"
    monkeypatch.setenv("COMPUTERNAME", "PC")
    monkeypatch.setattr(doctor, "_current_os_account", lambda: current)
    monkeypatch.setattr(doctor.shutil, "which", lambda *a, **kw: None)
    row = next(r for r in doctor.collect(settings)["checks"] if r["name"] == "runner account isolation")
    assert row["status"] == expected


def test_doctor_warns_when_the_runner_config_holds_the_client_token(tmp_path, monkeypatch):
    """#304 review: staff run as the runner account; a client token there lets them approve as the PI."""
    settings = _settings(tmp_path)
    settings.runner.os_account = "labhq-runner"
    monkeypatch.setattr(doctor, "_current_os_account", lambda: "labhq-runner")
    monkeypatch.setattr(doctor.shutil, "which", lambda *a, **kw: None)
    settings.gateway.client_token = "a-real-token"
    names = [r["name"] for r in doctor.collect(settings)["checks"]]
    assert "runner config holds client token" in names
    settings.gateway.client_token = "change-me-client"
    names = [r["name"] for r in doctor.collect(settings)["checks"]]
    assert "runner config holds client token" not in names
    # #304 review: the default is a working token whenever the gateway still uses it, on any account.
    assert "default client token" in names
    monkeypatch.setattr(doctor, "_current_os_account", lambda: "pi")
    assert "default client token" in [r["name"] for r in doctor.collect(settings)["checks"]]
    monkeypatch.setattr(doctor, "_current_os_account", lambda: "labhq-runner")
    settings.gateway.client_token = ""
    names = [r["name"] for r in doctor.collect(settings)["checks"]]
    assert "runner config holds client token" not in names and "default client token" not in names


@pytest.mark.parametrize("rscript,python", [
    (r"C:\Program Files\R\bin\Rscript.exe", r"C:\Users\private-user\venv\Scripts\python.exe"),
    ("/opt/R/bin/Rscript", "/home/private-user/venv/bin/python"),
])
def test_local_software_summary_is_platform_neutral_and_does_not_expose_paths(monkeypatch, rscript, python):
    commands = {"Rscript": rscript, "docker": "/tools/docker", "java": "/tools/java"}
    monkeypatch.setattr(doctor.shutil, "which", lambda name: commands.get(name))

    def probe(argv, env, timeout=5):
        assert timeout <= 5
        if argv == [rscript, "--version"]:
            return 0, "Rscript (R) version 4.4.1"
        if argv == [python, "--version"]:
            return 0, "Python 3.12.7"
        return (1, "") if "gseapy" in argv[-1] else (0, "")

    monkeypatch.setattr(doctor, "_probe", probe)
    summary = doctor.local_software_summary(python)

    assert summary == {
        "r": {"available": True, "version": "4.4.1"},
        "python": {"version": "3.12.7", "packages": {
            "pandas": True, "numpy": True, "scipy": True, "matplotlib": True,
            "statsmodels": True, "scikit-learn": True, "gseapy": False, "pydeseq2": True,
        }},
        "tools": {"docker": True, "nextflow": False, "java": True, "wsl": False},
    }
    assert "private-user" not in json.dumps(summary)


def test_an_interpreter_that_does_not_answer_its_version_gets_no_package_probes(monkeypatch):
    """2026-10-08: the Store `python3` alias hung every call; eight import probes after a failed `--version` would
    cost their full timeouts before the runner connects (PR #486 review)."""
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    calls = []

    def probe(argv, env, timeout=5):
        calls.append(argv)
        return None, ""

    monkeypatch.setattr(doctor, "_probe", probe)
    summary = doctor.local_software_summary("/alias/python3")

    assert calls == [["/alias/python3", "--version"]]
    assert summary["python"] == {"version": "unreported",
                                 "packages": {name: False for name in doctor.LOCAL_PYTHON_PACKAGES}}


def test_staff_python_is_the_path_interpreter_not_labhqs_own(monkeypatch):
    """2026-10-04 T3 rerun: the runner summarized labhq's venv (no pandas) and the CSO asked to install pandas,
    while staff shells ran the PATH Python 3.12 that has it."""
    found = {"python": "/usr/local/bin/python"}
    seen = []

    def which(name, path=None):
        seen.append((name, path))
        return found.get(name)

    monkeypatch.setattr(doctor.shutil, "which", which)
    assert doctor.staff_python({"PATH": "/usr/local/bin"}) == "/usr/local/bin/python"
    assert seen[0] == ("python3", "/usr/local/bin")  # python3 is tried first, on the staff PATH given
    found.clear()
    assert doctor.staff_python({"PATH": "/nowhere"}) == doctor.sys.executable


def test_runner_probes_the_staff_python(monkeypatch):
    from labhq.runner import daemon

    from pathlib import Path

    src = Path(daemon.__file__).read_text(encoding="utf-8")
    # Since PR #381 the runner probes every PATH interpreter (staff_python_summary), not one staff_python().
    assert "asyncio.to_thread(staff_python_summary)" in src and "local_software_summary, sys.executable" not in src



def test_staff_python_summary_picks_the_interpreter_with_the_analysis_packages(monkeypatch):
    """The PI's PC: `python3` is a 3.14 with no analysis packages, `python` is the 3.12 with pandas (2026-10-04)."""
    paths = {"python3": "/apps/python3", "python": "/py312/python"}
    monkeypatch.setattr(doctor.shutil, "which", lambda name, path=None: paths.get(name))

    def summary(executable):
        has = executable == "/py312/python"
        return {"r": {"available": False, "version": None},
                "python": {"version": "3.12.10" if has else "3.14.7",
                           "packages": {"pandas": has, "numpy": has, "gseapy": False}},
                "tools": {}}

    monkeypatch.setattr(doctor, "local_software_summary", summary)
    picked = doctor.staff_python_summary({"PATH": "/x"})
    assert picked["python"]["command"] == "python" and picked["python"]["version"] == "3.12.10"
    paths.pop("python")
    assert doctor.staff_python_summary({"PATH": "/x"})["python"]["command"] == "python3"  # the only one left
    paths.clear()
    assert doctor.staff_python_summary({"PATH": "/x"})["python"]["command"] is None  # labhq's own, no command


def test_cso_capabilities_name_the_python_command():
    from labhq.orchestrator.cso import _format_local_software

    line = _format_local_software({"r": {"available": False}, "python": {"version": "3.12.10", "command": "python",
                                                                          "packages": {"pandas": True}}, "tools": {}})
    assert "Python=3.12.10 run as `python`" in line and "R=missing" in line
    odd = _format_local_software({"python": {"version": "3.12.10", "command": "rm -rf /", "packages": {}}})
    assert "rm -rf" not in odd  # only the three known command names are shown


@pytest.mark.parametrize(("research", "status", "phrase"), [
    ({}, "ok", "일반 lane"),
    ({"enabled": True}, "warn", "CP1 승인 뒤 단계를 실행하지 않고"),
    ({"enabled": True, "evidence_checkpoint": True, "active_packs": ["bulk_tumor_normal@3"]}, "ok",
     "bulk_tumor_normal@3"),
])
def test_doctor_says_whether_the_research_lane_runs_end_to_end(research, status, phrase):
    """Readiness R1 (2026-10-08): the PI config had no research block, and `enabled` alone stops after CP1."""
    from labhq.settings import Settings

    settings = Settings.model_validate({"research": research})
    row = doctor._research_row(settings)
    assert (row["name"], row["status"]) == ("research lane", status) and phrase in row["detail"]


def test_doctor_fails_the_research_row_on_a_pack_the_gateway_would_refuse():
    """#492 review: a retired or misspelled `id@version` passed as ok while the gateway refuses to start."""
    from labhq.settings import Settings

    settings = Settings.model_validate({"research": {"enabled": True, "evidence_checkpoint": True,
                                                     "active_packs": ["bulk_tumor_normal@99"]}})
    row = doctor._research_row(settings)
    assert row["status"] == "fail" and "bulk_tumor_normal@99" in row["detail"]


def test_a_misspelled_research_key_is_an_error_not_a_silent_default():
    from pydantic import ValidationError

    from labhq.settings import Settings

    with pytest.raises(ValidationError, match="evidence_checkpiont"):
        Settings.model_validate({"research": {"enabled": True, "evidence_checkpiont": True}})


@pytest.mark.parametrize("found,status", [("2.0.0", "ok"), ("2.3.1", "ok"), ("1.30.0", "warn"), ("1.28.1", "warn"),
                                          ("0.9.1", "warn")])
def test_doctor_warns_when_mcp_is_below_the_floor(monkeypatch, found, status):
    monkeypatch.setattr(doctor.importlib.metadata, "version", lambda name: found)
    row = doctor._mcp_row()
    assert row["name"] == "mcp" and row["status"] == status
    assert (found in row["detail"]) and ("pip install" in row["hint"] if status == "warn" else row["hint"] == "")


def test_doctor_warns_when_mcp_is_missing(monkeypatch):
    def missing(name):
        raise doctor.importlib.metadata.PackageNotFoundError(name)
    monkeypatch.setattr(doctor.importlib.metadata, "version", missing)
    assert doctor._mcp_row()["status"] == "warn"


def test_the_mcp_floor_matches_pyproject():
    project = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert f'"mcp>={doctor.MCP_FLOOR[0]}.{doctor.MCP_FLOOR[1]}"' in project


def test_collect_reports_mcp_and_alphagenome_atlas_rows(tmp_path):
    names = [row["name"] for row in doctor.collect(_settings(tmp_path), dry_run=True)["checks"]]
    assert names.count("mcp") == 1
    assert names.count("AlphaGenome Atlas") == 1


def test_harness_checks_only_researcher_without_claude(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    settings.harness.enabled = True
    folder = Path(settings.runner.agents_dir) / "core"
    (folder / "researcher.yaml").write_text(
        "id: researcher\nname: Researcher\nrole: test\nengine: codex\n", encoding="utf-8")
    monkeypatch.setattr(doctor, "_adapter_check", lambda settings, agent: None)
    rows = doctor.collect(settings, dry_run=True)["checks"]
    assert {row["name"] for row in rows if row["group"] == "engine"} == {"codex"}
    assert any(row["name"] == "researcher" and row["group"] == "staff" for row in rows)
    settings.harness.agent_id = "missing"
    assert any(row["name"] == "harness" and row["status"] == "fail"
               for row in doctor.collect(settings, dry_run=True)["checks"])
