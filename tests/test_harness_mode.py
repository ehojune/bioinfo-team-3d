import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from labhq import cli, harness_cli
from labhq.adapters import is_read_only_task
from labhq.gateway.server import RequestIn, _checkpoint_key
from labhq.models import AgentSpec, Task, TaskResult
from labhq.orchestrator.harness import run_harness
from labhq.settings import Settings
from tests.test_shutdown_interrupted import make_hub


def answer(task, verdict="pass"):
    audit = task.meta["harness_turn"].startswith("audit_")
    return TaskResult(task_id=task.id, agent_id=task.agent_id, ok=True, text=task.meta["harness_turn"],
                      cost_usd=0.02, workdir="work", session_id="audit" if audit else "original",
                      structured={"verdict": verdict, "feedback": "check totals"} if audit else None)


async def test_restart_replays_each_turn_only_once(tmp_path, monkeypatch):
    hub = make_hub(tmp_path)
    hub.requests["r"].update(status="running", cost_usd=0, cost_known=True, budget_usd=10)
    hub.set_roster("local", [{"id": "worker", "engine": "codex"}])
    hub.runners["local"] = AsyncMock()
    hub.runner_incarnations["local"] = "incarnation"
    sent = []

    async def send(runner_id, message):
        if message["type"] != "task.dispatch":
            return
        task = Task.model_validate(message["task"])
        sent.append(task)
        result = answer(task, "repair" if len(sent) == 2 else "pass")
        await hub.on_runner_message(runner_id, {"type": "task.result", "task_id": task.id, "request_id": "r",
                                               "data": result.model_dump(mode="json")})

    monkeypatch.setattr(hub, "send_runner", send)
    base = Task(request_id="r", agent_id="worker", prompt="check")

    async def interrupt(task):
        if task.meta["harness_turn"] == "repair_1":
            raise InterruptedError
        return await hub.dispatch(task)

    with pytest.raises(InterruptedError):
        await run_harness(base, interrupt, 1)
    hub.recovery_steps.add("r")
    hub.recovery_started["r"] = time.time() + 1
    assert hub.store.get("task", base.id)["harness_turn"] == "run"
    adopted = []

    async def recover(task):
        adopted.append(hub.recovery_task_id(task))
        return await hub.dispatch(task)

    result, turns, error = await run_harness(base.model_copy(update={"id": "new"}), recover, 1)
    assert not error and result.text == "repair_1"
    assert adopted == [sent[0].id, sent[1].id, None, None]
    assert list(turns) == [t.meta["harness_turn"] for t in sent] == ["run", "audit_1", "repair_1", "audit_2"]
    run, audit, repair, _ = sent
    assert run.meta["step_id"] == repair.meta["step_id"] == "harness"
    assert run.meta["revision"] == repair.meta["revision"] == 0
    assert repair.resume_session_id == "original" and repair.meta["workdir"] == "work"
    assert not audit.resume_session_id and is_read_only_task(audit.meta)
    assert not hub._matches_recovery(repair, hub.store.get("task", run.id))
    assert hub.requests["r"]["cost_usd"] == pytest.approx(0.08)
    for task in sent:
        hub.store.delete("task", task.id)
    for task in sent:
        assert hub.recovery_task_id(task) == task.id
        assert (await hub.dispatch(task)).task_id == task.id
    assert len(sent) == 4
    assert _checkpoint_key("r", "direct", {}) == "r:direct"
    assert _checkpoint_key("r", "s1", {}) == "r:s1"


@pytest.mark.parametrize("options", [{}, {"route": "team"}, {"mode": "plan_only"}, {"mode": "direct"},
                                     {"work_kind": "research"}, {"run_where": "wsl"}])
async def test_route_frozen_in_both_creation_paths(tmp_path, monkeypatch, options):
    hub = make_hub(tmp_path)
    assert not hub.s.harness.enabled
    hub.s.harness.enabled = True
    monkeypatch.setattr(hub, "track_request", lambda rid, coro: coro.close())
    body = RequestIn(text="question", **options)
    for rid in [hub.create_request(body), await hub.acreate_request(body)]:
        assert ("harness" in hub.requests[rid]) == (not options)
        if not options:
            assert hub._resume_agents(rid) == {"researcher"}


@pytest.mark.parametrize("verdict", ["repair", "invalid"])
async def test_audit_fails_closed(verdict):
    calls = []

    async def dispatch(task):
        calls.append(task)
        return answer(task, verdict)

    _, _, error = await run_harness(Task(agent_id="worker", prompt="check"), dispatch, 0)
    assert error and len(calls) == 2


@pytest.mark.parametrize("cmd", ["run", "audit"])
def test_local_cli_uses_no_server(tmp_path, monkeypatch, cmd, capsys):
    s = Settings()
    s.runner.agents_dir = str(Path(__file__).resolve().parents[1] / "agents")
    s.runner.workspace_root = str(tmp_path / "runs")
    monkeypatch.setattr(Settings, "load", lambda path: s)
    monkeypatch.setattr(cli, "_api", lambda *a, **kw: pytest.fail("gateway call"))
    calls = []

    async def run(self, task):
        assert not self.registry.get(task.agent_id).builtin_mcp
        calls.append(task)
        return answer(task)

    monkeypatch.setattr(harness_cli.LocalRunner, "run_task", run)
    report = tmp_path / "report.md"
    report.write_text("evidence", encoding="utf-8")
    cli.main([cmd, str(report) if cmd == "audit" else "question", "--json"])
    assert '"ok": true' in capsys.readouterr().out
    assert len(calls) == (2 if cmd == "run" else 1)
    assert is_read_only_task(calls[-1].meta)
    if cmd == "audit":
        assert "evidence" in calls[-1].prompt


@pytest.mark.parametrize("reserve", [True, False])
@pytest.mark.parametrize("limit, caps, blocked, report", [
    (0.02, [0.02], "audit_1", "run"),
    (0.04, [0.03, 0.02], "repair_1", "run"),
    (0.06, [0.03, 0.03, 0.02], "audit_2", "repair_1"),
])
def test_local_budget_preserves_last_report(tmp_path, monkeypatch, capsys, reserve, limit, caps, blocked, report):
    s = Settings()
    s.runner.agents_dir = str(Path(__file__).resolve().parents[1] / "agents")
    s.runner.workspace_root = str(tmp_path / "runs")
    s.policy.budget.per_task_usd = 0.03
    s.policy.budget.per_request_usd = limit
    s.policy.budget.reserve_before_dispatch = reserve
    monkeypatch.setattr(Settings, "load", lambda path: s)
    calls = []

    async def run(self, task):
        calls.append(task.budget_usd)
        return answer(task, "repair")

    monkeypatch.setattr(harness_cli.LocalRunner, "run_task", run)
    with pytest.raises(SystemExit) as exc:
        cli.main(["run", "check"])
    output = capsys.readouterr()
    assert exc.value.code == 1 and calls == caps
    assert output.out.strip() == report and "work" in output.err.splitlines()
    assert f"budget exhausted before {blocked}" in output.err


async def test_local_unknown_cost_holds_turn_cap():
    budget = Settings().policy.budget
    budget.per_request_usd = 0.035
    agent = AgentSpec(id="researcher", name="Researcher", role="research", engine="codex")
    runner = AsyncMock()
    runner.run_task.return_value = TaskResult(task_id="run", agent_id="researcher", ok=True, text="report")
    dispatch = harness_cli._local_dispatch(runner, agent, budget)
    result, _, error = await run_harness(Task(agent_id="researcher", prompt="check"), dispatch, 1)
    assert result.text == "report" and "budget exhausted" in error
    runner.run_task.assert_awaited_once()
    assert runner.run_task.await_args.args[0].budget_usd == 0.03


@pytest.mark.parametrize("repair", [False, True])
async def test_harness_followup_resumes_report_session(tmp_path, monkeypatch, repair):
    hub = make_hub(tmp_path)
    hub.set_roster("local", [{"id": "researcher", "engine": "codex"}])
    hub.requests["r"].update(status="running", harness={"agent_id": "researcher", "max_repairs": 1})
    calls = []

    async def step(task):
        calls.append(task)
        turn = task.meta.get("harness_turn")
        if not turn:
            return TaskResult(task_id=task.id, agent_id=task.agent_id, ok=True, text="answer")
        result = answer(task, "repair" if repair and turn == "audit_1" else "pass")
        return result.model_copy(update={"session_id": turn, "workdir": f"work-{turn}"})

    orch = hub.orchestrator
    monkeypatch.setattr(orch, "run_step", step)
    await orch.run_request("r")
    assert hub.requests["r"]["status"] == "done"
    assert calls[-1].meta["harness_turn"].startswith("audit_")
    finished = asyncio.Event()
    followup = orch.run_followup

    async def wait_for_answer(rid, fid):
        await followup(rid, fid)
        finished.set()

    monkeypatch.setattr(orch, "run_followup", wait_for_answer)
    entry = await hub.astart_followup("r", "why?") if repair else hub.start_followup("r", "why?")
    await asyncio.wait_for(finished.wait(), 5)
    expected = "repair_1" if repair else "run"
    assert entry["status"] == "done" and entry["agent_id"] == calls[-1].agent_id == "researcher"
    assert calls[-1].resume_session_id == expected
    assert calls[-1].meta["source_workdir"] == f"work-{expected}"


async def test_orchestrator_runs_only_researcher_and_finishes_revised_report():
    from labhq.orchestrator.cso import Orchestrator
    from tests.test_cso import FakeHub

    async def reply(task):
        return answer(task, "repair" if task.meta["harness_turn"] == "audit_1" else "pass")

    hub = FakeHub(reply)
    hub.requests["r"].update(mode="orchestrate", harness={"agent_id": "worker", "max_repairs": 1})
    hub.supports_resume = lambda agent: True
    orchestrator = Orchestrator(hub)
    orchestrator._session_origin = lambda *args: "original-runner"
    await orchestrator.run_request("r")
    assert hub.calls[2].meta["session_runner"] == "original-runner"
    assert [t.meta["harness_turn"] for t in hub.calls] == ["run", "audit_1", "repair_1", "audit_2"]
    assert hub.requests["r"]["status"] == "done"
    assert "repair_1" in hub.requests["r"]["report"]
    assert hub.requests["r"]["cost_usd"] == pytest.approx(0.08)


async def test_whole_hpc_audit_reads_collected_outputs_without_submitting(monkeypatch):
    from labhq.orchestrator.cso import Orchestrator
    from tests.test_cso import FakeHub

    async def reply(task):
        return answer(task).model_copy(update={"workdir": "/runs/source", "outputs": ["outputs/table.csv"]})

    hub = FakeHub(reply)
    hub.requests["r"]["execution_location"] = {"mode": "hpc", "source": "PI", "runner_id": "local"}
    hub.agents["worker"].update(runner_id="local", hpc_tools=True, whole_request_hpc=True, builtin_mcp=["hpc"])
    orchestrator = Orchestrator(hub)
    gate = AsyncMock(return_value=True)
    monkeypatch.setattr(orchestrator, "_hpc_input_gate", gate)
    _, _, error = await run_harness(Task(request_id="r", agent_id="worker", prompt="check"),
                                    orchestrator.run_step, 0)
    assert not error
    run, audit = hub.calls
    gate.assert_awaited_once_with("r")
    assert run.meta["execution_location"]["mode"] == "hpc"
    assert "execution_location" not in audit.meta
    assert is_read_only_task(audit.meta) and not audit.resume_session_id and "workdir" not in audit.meta
    assert audit.meta["upstream_dirs"] == ["/runs/source"]
    assert "/runs/source" in audit.prompt and "outputs/table.csv" in audit.prompt


async def test_local_runner_preserves_workspace_and_read_only_audit(tmp_path, monkeypatch):
    from argparse import Namespace
    from labhq.runner import structured_output

    settings = Settings()
    settings.runner.agents_dir = str(Path(__file__).resolve().parents[1] / "agents")
    settings.runner.workspace_root = str(tmp_path / "runs")
    settings.gateway.state_dir = str(tmp_path / "gateway")
    settings.runner.force_engine = "mock"
    seen = []

    async def fake(adapter, ctx):
        assert ctx.mcp_servers == []
        if ctx.read_only:
            source = seen[-1][1]
            assert source != ctx.workdir and not ctx.task.resume_session_id
            assert ctx.task.meta["upstream_dirs"] == [str(source)]
            assert "outputs/table.csv" in ctx.task.prompt
            assert (source / "outputs/table.csv").read_text() == "total\n42\n"
        else:
            (ctx.workdir / "outputs/table.csv").write_text("total\n42\n")
        seen.append((ctx.task, ctx.workdir, ctx.read_only))
        return answer(ctx.task, "repair" if len(seen) == 2 else "pass").model_copy(
            update={"workdir": str(ctx.workdir), "outputs": [] if ctx.read_only else ["outputs/table.csv"]})

    monkeypatch.setattr(structured_output, "run_with_json_retries", fake)
    assert await harness_cli.execute(settings, Namespace(cmd="run", prompt="check", json=False)) == 0
    assert [row[2] for row in seen] == [False, True, False, True]
    assert seen[0][1] == seen[2][1] != seen[1][1]


async def test_audit_refuses_private_report_before_runner(tmp_path):
    from argparse import Namespace

    report = tmp_path / "private" / "report.md"
    report.parent.mkdir()
    report.write_text("private", encoding="utf-8")
    settings = Settings()
    settings.policy.private_paths = [str(report.parent)]
    with pytest.raises(ValueError, match="private"):
        await harness_cli.execute(settings, Namespace(cmd="audit", prompt="check", report=report))
