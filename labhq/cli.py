"""labhq command line."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import subprocess

import yaml

from . import wiki
from .doctor import doctor
from .harness import audit_report, run_research
from .settings import DEFAULT_CONFIG, Settings
from .test_guard import guard_test_path
from .verify import verify_run


def export_flags(parser):
    parser.add_argument("--subdir", default="notes")
    parser.add_argument("--tags", nargs="+", default=[])
    parser.add_argument("--refresh-interests", action="store_true")


def arguments():
    parser = argparse.ArgumentParser(prog="labhq")
    parser.add_argument("-c", "--config", default=os.getenv("LABHQ_CONFIG"))
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("prompt")
    run.add_argument("--topic")
    run.add_argument("--no-audit", action="store_true")
    run.add_argument("--max-repairs", type=int, choices=range(4))
    run.add_argument("--export-wiki", action="store_true")
    export_flags(run)
    audit = commands.add_parser("audit")
    audit.add_argument("report_or_dir")
    audit.add_argument("--prompt", default="Check the report and its citations.")
    for p in (run, audit):
        p.add_argument("--model")
        p.add_argument("--dry-run", action="store_true")
        p.add_argument("--json", action="store_true")
    commands.add_parser("verify").add_argument("run_dir")
    commands.add_parser("doctor").add_argument("--json", action="store_true")
    init = commands.add_parser("init")
    init.add_argument("--yes", action="store_true")
    init.add_argument("--dry-run", action="store_true")
    actions = commands.add_parser("wiki").add_subparsers(dest="action", required=True)
    connect = actions.add_parser("connect")
    connect.add_argument("target")
    connect.add_argument("--apply", action="store_true")
    connect.add_argument("--allow-model", action="store_true")
    actions.add_parser("search").add_argument("target")
    export = actions.add_parser("export")
    export.add_argument("target")
    export.add_argument("--title")
    export.add_argument("--force", action="store_true")
    export_flags(export)
    for action in ("status", "reindex", "disconnect"):
        actions.add_parser(action)
    return parser


def init(args):
    path = Path(args.config or DEFAULT_CONFIG).expanduser()
    guard_test_path(path)
    example = Path(__file__).parent / "config/labhq.example.yaml"
    text = example.read_text(encoding="utf-8")
    if args.dry_run:
        print(path, text, sep="\n")
        return
    if not args.yes and input(f"Create {path}? [y/N] ").lower() not in ("y", "yes"):
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as f:
        f.write(text)
    print(path)


def main(argv=None):
    parser = arguments()
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            return init(args)
        if args.command == "verify":
            print(verify_run(args.run_dir))
            return
        settings = Settings.load(args.config)
        if args.command == "wiki":
            parser.exit(wiki.cli_main(settings, args.action, getattr(args, "target", None), parser, args))
        if args.command == "doctor":
            result = doctor(settings)
            failed = any(row["status"] == "error" for row in result.values())
        else:
            options = {k: v for k, v in vars(args).items() if k not in ("config", "command", "json")}
            result = (run_research if args.command == "run" else audit_report)(settings, **options)
            failed = result.get("verdict") == "repair" or bool(result.get("stop"))
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            for key, value in result.items():
                if key not in {"turns", "session_ids", "prompt"}:
                    print(f"{key}  {value}")
        if failed:
            parser.exit(1)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError, sqlite3.Error, yaml.YAMLError) as exc:
        parser.error(str(exc))
