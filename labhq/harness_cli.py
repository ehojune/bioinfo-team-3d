"""Local harness with no gateway, broker listener or persistent runner queue."""

import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from .intake import overlaps_restricted
from .models import Task, new_id
from .private_paths import resolve_private_paths
from .test_guard import guard_test_path
from .orchestrator.harness import audit_task, run_harness, valid_verdict
from .runner.daemon import Runner


def add_commands(sub):
    run = sub.add_parser("run", help="run a local researcher and audit its answer without daemons")
    run.add_argument("prompt")
    audit = sub.add_parser("audit", help="independently review a UTF-8 report without daemons")
    audit.add_argument("report", type=Path)
    audit.add_argument("--prompt", default="Check the report for unsupported conclusions and errors.")
    for command in (run, audit):
        command.add_argument("--json", action="store_true")


class LocalRunner(Runner):
    def _mcp_servers(self, *args, **kwargs):
        return []  # standalone runs cannot ask a gateway or use a broker

    async def _on_approval(self, req):
        self.broker.resolve(req.id, False, "No approval channel in local mode")


async def execute(settings, args):
    if not args.prompt.strip():
        raise ValueError("Empty request")
    config = settings.harness
    base = Task(agent_id=config.agent_id, request_id=new_id("req"), prompt=args.prompt)
    report = None
    if args.cmd == "audit":
        path = args.report.resolve(strict=True)
        guard_test_path(path)
        if (not path.is_file() or overlaps_restricted(str(path), settings)
                or any(path.is_relative_to(Path(root)) for root in resolve_private_paths(settings).paths)):
            raise ValueError("Report must be a regular file outside private and restricted paths")
        report = path.read_text(encoding="utf-8")
        if not report.strip():
            raise ValueError("Empty report")
    settings = settings.model_copy(deep=True)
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
            runner.registry.agents[agent.id] = agent.model_copy(update={"builtin_mcp": [], "mcp": []})
            if report is None:
                result, turns, error = await run_harness(base, runner.run_task, config.max_repairs)
            else:
                result = await runner.run_task(audit_task(base, report))
                turns = {"audit_1": result.model_dump(mode="json")}
                error = result.error or "Audit failed"
                if result.ok and valid_verdict(result.structured) and result.structured["verdict"] == "pass":
                    error = None
        finally:
            runner.store.close()
    if args.json:
        print(json.dumps({"ok": not error, "turns": turns, "error": error}, ensure_ascii=False))
    else:
        print(result.text or json.dumps(result.structured, ensure_ascii=False))
        if result.workdir:
            print(result.workdir, file=sys.stderr)
        if error:
            print(error, file=sys.stderr)
    return int(bool(error))
