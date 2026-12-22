"""Local harness with no gateway, broker listener or persistent runner queue."""

import json
import math
import sys
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from .costs import task_cost_item
from .models import Task, TaskResult, new_id
from .orchestrator.harness import audit_task, run_harness, valid_verdict
from .runner.daemon import Runner
from .wiki.briefing import build_wiki_briefing, model_allowed
from .wiki.export import check_report_dir, export_to_wiki, report_path


def add_commands(sub):
    run = sub.add_parser("run", help="run a local researcher and audit its answer without daemons")
    run.add_argument("prompt")
    run.add_argument("--export-wiki", action="store_true")
    audit = sub.add_parser("audit", help="independently review a UTF-8 report without daemons")
    audit.add_argument("report", type=Path)
    audit.add_argument("--prompt", default="Check the report for unsupported conclusions and errors.")
    for command in (run, audit):
        command.add_argument("--json", action="store_true")


class LocalRunner(Runner):
    def _mcp_servers(self, agent, env, allow_ask=True, **kwargs):
        if not allow_ask or "wiki" not in agent.builtin_mcp or not model_allowed(self.s):
            return []
        local = {k: env[k] for k in ("LABHQ_CONFIG", "LABHQ_WORKDIR") if env.get(k)}
        if len(local) != 2:
            return []
        wiki = agent.model_copy(update={"builtin_mcp": ["wiki"], "mcp": []})
        return super()._mcp_servers(wiki, local, allow_ask=False, wiki_bound=True)

    async def _on_approval(self, req):
        self.broker.resolve(req.id, False, "No approval channel in local mode")


def _local_dispatch(runner, agent, budget):
    limits = (budget.per_request_usd, budget.per_task_usd, agent.max_budget_usd)
    if any(v is not None and (not math.isfinite(v) or v < 0) for v in limits):
        raise ValueError("Invalid local budget")
    remaining = Decimal(str(budget.per_request_usd)) if budget.per_request_usd else None
    per_turn = min((v for v in limits[1:] if v), default=None)

    async def dispatch(task):
        nonlocal remaining
        cap = per_turn
        if remaining is not None:
            # Turns are serial. With reservations enabled only whole cents can be held.
            available = min(remaining, Decimal(str(cap))) if cap else remaining
            cap = int(available * 100) / 100 if budget.reserve_before_dispatch else float(available)
            if cap <= 0:
                return TaskResult(task_id=task.id, agent_id=task.agent_id, ok=False, cost_usd=0,
                                  error_kind="budget", error="Request budget exhausted before "
                                  + task.meta["harness_turn"])
        result = await runner.run_task(task.model_copy(update={"budget_usd": cap}))
        if remaining is not None:
            cost = task_cost_item(result, {"engine": agent.engine.value, "model": agent.model})["usd"]
            remaining -= Decimal(str(cap if cost is None else cost))
        return result

    return dispatch


async def execute(settings, args):
    if not args.prompt.strip():
        raise ValueError("Empty request")
    config = settings.harness
    base = Task(agent_id=config.agent_id, request_id=new_id("req"), prompt=args.prompt)
    original = settings
    settings = settings.model_copy(deep=True)
    report = None
    if args.cmd == "audit":
        path = report_path(settings, args.report)
        root = path.parent
        if root.name == "outputs":
            root = root.parent
            check_report_dir(settings, root)
        workdir = str(root)
        settings.runner.reference_roots.append(workdir)
        base.meta.update(source_workdir=workdir, upstream_dirs=[workdir], reference_dirs=[workdir])
        base.prompt += "\nRead-only artifacts. Resolve citations relative to workdir.\n" + json.dumps(
            {"report": str(path), "workdir": workdir, "outputs": [path.relative_to(root).as_posix()]},
            ensure_ascii=False)
        report = path.read_text(encoding="utf-8")
        if not report.strip():
            raise ValueError("Empty report")
    tools = ["wiki"] if report is None and model_allowed(original) else []
    with TemporaryDirectory(prefix="labhq-local-") as state:
        settings.runner.state_dir = state
        runner = LocalRunner(settings)
        try:
            runner._check_job_group()
            runner._check_data_boundary()
            runner.registry.load()
            agent = runner.registry.get(config.agent_id)
            if (settings.runner.force_engine or agent.engine.value) not in ("codex", "mock"):
                raise ValueError("Local harness requires a Codex researcher")
            runner.registry.agents[agent.id] = agent.model_copy(update={"builtin_mcp": tools, "mcp": []})
            dispatch = _local_dispatch(runner, agent, settings.policy.budget)
            if report is None:
                result, turns, error = await run_harness(
                    base, dispatch, config.max_repairs, briefing=build_wiki_briefing(original, args.prompt))
            else:
                result = await dispatch(audit_task(base, report))
                turns = {"audit_1": result.model_dump(mode="json")}
                error = result.error or "Audit failed"
                if result.ok and valid_verdict(result.structured) and result.structured["verdict"] == "pass":
                    error = None
        finally:
            runner.store.close()
    if not error and report is None and getattr(args, "export_wiki", False):
        print(export_to_wiki(original, result.workdir, question=args.prompt, verdict="pass",
                             expected=result.text), file=sys.stderr)
    if args.json:
        print(json.dumps({"ok": not error, "turns": turns, "error": error}, ensure_ascii=False))
    else:
        print(result.text or json.dumps(result.structured, ensure_ascii=False))
        if result.workdir:
            print(result.workdir, file=sys.stderr)
        if error:
            print(error, file=sys.stderr)
    return int(bool(error))
