"""Read-only installation checks."""
import os
import subprocess
import sys

from .codex_runner import discover_codex, environment
from .wiki import index


def _wiki_row(settings):
    if not settings.wiki.enabled:
        return dict(status="skip")
    info = index.status(settings)
    if info["root_problem"]:
        return dict(status="warn", detail="wiki root problem", hint="Check wiki status")
    if not info["available"]:
        return dict(status="warn", hint="Run labhq wiki reindex")
    return dict(status="ok", detail=f"docs={info['docs']}")


def doctor(settings):
    root = settings.path(settings.harness.workspace_root)
    parent = next((p for p in (root, *root.parents) if p.exists()), root)
    checks = {
        "python": dict(status="ok" if sys.version_info >= (3, 10) else "error", detail=sys.version.split()[0]),
        "workspace_root": dict(status="ok" if parent.is_dir() and os.access(parent, os.W_OK) else "error",
                               detail=str(root)),
        "wiki": _wiki_row(settings),
    }
    try:
        exe = discover_codex("auto" if settings.codex.bin == "mock" else settings.codex.bin)
        checks["codex"] = dict(status="ok", detail=exe)
        result = subprocess.run([exe, "login", "status"], env=environment(settings), timeout=15,
                                capture_output=True)
        checks["login"] = dict(status="ok" if result.returncode == 0 else "error")
    except (OSError, subprocess.SubprocessError) as exc:
        checks["login" if "codex" in checks else "codex"] = dict(status="error", detail=str(exc))
    return checks
