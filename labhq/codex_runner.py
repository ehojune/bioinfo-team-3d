"""Codex exec transport. Only the last agent message is a report."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
from typing import Literal

from .wiki.briefing import model_allowed

WINDOWS = os.name == "nt"


class Audit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    verdict: Literal["pass", "repair"]
    feedback: str


def discover_codex(binary="auto"):
    if binary == "mock":
        return binary
    if binary == "auto":
        local = os.getenv("LOCALAPPDATA")
        if WINDOWS and local:
            folder = Path(local) / "OpenAI/Codex/bin"
            versions = [p for p in folder.glob("*/codex.exe") if p.is_file()]
            if versions:
                return str(max(versions, key=lambda p: p.stat().st_mtime_ns))
        binary = "codex"
    found = shutil.which(os.path.expandvars(os.path.expanduser(binary)))
    if not found or (WINDOWS and Path(found).suffix.lower() != ".exe"):
        raise FileNotFoundError("Install Codex or set codex.bin to the executable")
    return str(Path(found).resolve())


def environment(settings):
    env = os.environ.copy()
    if WINDOWS:
        # Desktop's registered Core identity belongs to its process, not the standalone CLI.
        env.pop("CODEX_WINDOWS_REGISTERED_CORE", None)
    env.update({k: os.path.expandvars(v) for k, v in settings.codex.env.items()})
    return env


def wiki_args(config, workdir):
    fields = {
        "command": sys.executable,
        "args": ["-m", "labhq.tools.wiki_mcp"],
        "env.LABHQ_CONFIG": str(config),
        "env.LABHQ_WORKDIR": str(workdir),
        "default_tools_approval_mode": "approve",
    }
    return [arg for k, v in fields.items()
            for arg in ("-c", f"mcp_servers.labhq_wiki.{k}={json.dumps(v, ensure_ascii=False)}")]


def command(settings, workdir, *, model=None, resume=None, schema=None, binary=None, config=None):
    cfg = settings.codex
    # Extra CLI flags must not change the audit boundary or detach a repair from its writer.
    controlled = {"--add-dir", "--sandbox", "-s", "--cd", "-C", "--output-schema",
                  "--dangerously-bypass-approvals-and-sandbox", "--yolo", "--full-auto",
                  "--output-last-message", "-o", "--ephemeral", "--worktree"}
    for arg in cfg.extra_args:
        if (arg.split("=", 1)[0] in controlled or arg.startswith(("-s", "-C", "-o"))
                or "mcp_servers.labhq_wiki" in arg or "sandbox_mode=" in arg):
            raise ValueError(f"Harness controls {arg.split('=', 1)[0]}")
    cmd = [binary or discover_codex(cfg.bin), "exec", "--sandbox",
           "read-only" if schema else "workspace-write"]
    if resume:
        if schema or resume.startswith("-"):
            raise ValueError("Invalid resume session")
        cmd += ["resume", resume]
    cmd += ["--json", "--skip-git-repo-check"]
    if model or cfg.model:
        cmd += ["--model", model or cfg.model]
    if cfg.effort:
        cmd += ["-c", "model_reasoning_effort=" + json.dumps(cfg.effort)]
    if WINDOWS and not any("windows.sandbox" in a for a in cfg.extra_args):
        cmd += ["-c", 'windows.sandbox="unelevated"']
    if schema:
        cmd += ["--output-schema", str(schema)]
    elif model_allowed(settings):
        cmd += wiki_args(config or settings.config_path or "<wiki-config.json>", workdir)
    return cmd + cfg.extra_args + ["-"]


def parse_events(stdout):
    session = message = cost = None
    completed = False
    usage = {}
    for line in stdout.splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        if not isinstance(event, dict):
            raise ValueError("Invalid Codex JSON event")
        kind = event.get("type")
        if kind in ("turn.failed", "error"):
            raise RuntimeError("Codex reported a failed turn")
        session = event.get("thread_id") or event.get("session_id") or session
        item = event.get("item") or {}
        if kind == "item.completed" and item.get("type") == "agent_message":
            message = item.get("text")
        if kind == "turn.completed":
            completed = True
            usage = event.get("usage") or {}
            for source in (event, usage):
                amount = source.get("cost_usd", source.get("total_cost_usd"))
                if amount is not None:
                    cost = float(amount)
                    if not math.isfinite(cost) or cost < 0:
                        raise ValueError("Invalid Codex cost")
                    break
    if not completed:
        raise RuntimeError("Incomplete Codex turn")
    if not isinstance(message, str) or not message.strip():
        raise RuntimeError("No final Codex message")
    return dict(session_id=session, text=message, usage=usage, cost_usd=cost)


def execute(settings, workdir, prompt, *, model=None, resume=None, audit=False,
            run_exec=None, dry_run=False):
    """Inject a subprocess.run-compatible callable for offline tests."""
    try:
        binary = discover_codex(settings.codex.bin)
    except FileNotFoundError:
        if not (dry_run or run_exec):
            raise
        binary = "codex" if settings.codex.bin == "auto" else settings.codex.bin
    options = dict(model=model, resume=resume, binary=binary)
    if dry_run:
        return command(settings, workdir, schema="<audit.schema.json>" if audit else None, **options)
    if binary == "mock" and run_exec is None:
        text = '{"verdict":"pass","feedback":"Mock only"}' if audit else "# Mock report\n\n" + prompt
        return dict(session_id=resume or "mock-" + uuid4().hex, text=text, usage={}, cost_usd=0)
    with TemporaryDirectory() as temp:
        schema = None
        if audit:
            schema = Path(temp) / "audit.schema.json"
            schema.write_text(json.dumps(Audit.model_json_schema()), encoding="utf-8")
        elif not settings.config_path and model_allowed(settings):
            # API callers may build Settings in memory. Share only the fields the wiki needs.
            config = Path(temp) / "wiki-config.json"
            data = settings.model_dump(include={"wiki", "runner", "policy"})
            data["wiki"]["root"] = str(settings.path(settings.wiki.root))
            for key in ("workspace_root", "state_dir"):
                data["runner"][key] = str(settings.path(getattr(settings.runner, key)))
            data["runner"]["reference_roots"] = [
                str(settings.path(p)) for p in settings.runner.reference_roots if p
            ]
            for zone in data["policy"]["data_zones"]:
                zone["path"] = str(settings.path(zone["path"]))
            if settings.policy.private_paths is not None:
                data["policy"]["private_paths"] = [
                    str(settings.path(p)) for p in settings.policy.private_paths if p
                ]
            config.write_text(json.dumps(data), encoding="utf-8")
            options["config"] = config
        cmd = command(settings, workdir, schema=schema, **options)
        proc = (run_exec or subprocess.run)(
            cmd, cwd=workdir, input=prompt, capture_output=True, encoding="utf-8",
            env=environment(settings), timeout=settings.codex.timeout_s,
        )
        if proc.returncode:
            raise RuntimeError(f"Codex exited with status {proc.returncode}: {proc.stderr[-500:]}")
        return parse_events(proc.stdout)
